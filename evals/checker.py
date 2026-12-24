"""Deterministic task checker. Rules (the step 0 rules, changed only where the "Step 1 changes" note says so):

Tool-call criterion (a): every required call must appear in the SERVER-side call log (same run id) with a matching
tool name, no error, and matching arguments. Argument rules: strings compare case-insensitively after strip; numbers
compare as numbers; a spec may be {"any_of": [...]}, {"contains": "text" or [texts]} (case-insensitive substring), or
{"$sql": "SELECT ..."} (a value computed from the database); a logged argument of None counts as "not given"; extra
calls and extra arguments are allowed. A key written "detail.x" looks in the log line's `detail` (for example
`detail.before_status` of update_order_status). The model's own text is never used to decide criterion (a).

Value/effect criterion (b): (1) if the task has `expected_sql`, every value it returns (all columns of all rows) must
appear in the final answer text; (2) if the task has `effect`, the effect must be visible in the server-side call log
(`effect.log`, same spec language as above) and/or in the database after the run (`effect.db_sql` returns
`effect.db_expected`). A task with both needs both.

Expected values and `$sql` arguments are resolved right AFTER the database reset and BEFORE the agent runs
(`resolve_task`), so a task that changes data cannot change its own expectations.

Answer matching. Numbers are parsed from the answer on token boundaries (so 3 does not match 13), commas removed,
compared within 0.005 (1,249.50 / 1249.5 / $1249.50 all match). Strings: case-insensitive substring. Dates match in
ISO form and in the common written forms (14 February 2023, February 14th, 2023, 14/02/2023).

Step 2 change (route rule): a task may carry `accept_report_query`: a list of strings. If the server log holds a
non-errored `run_report_query` call whose SQL contains every one of those strings (case-insensitive), criterion (a)
is met by that route instead of `required_calls`; (b) still has to pass, so a wrong answer never passes. It is set on
every task except the ones whose point is a specific tool (t14 report query itself, t15 write, t16 outbound).

Step 1 changes to the step 0 rules (both were known weak spots in decisions.md):
  - bare small numbers: when the expected value is a whole number below 100, dates (2024-03-12) and id mentions
    ("customer 3", "order id 3", "#3") are removed from the answer before numbers are read, so they cannot match by
    chance. It is still not proof that the model meant that number.
  - dates: the answer may write the date in the common written forms above, not only YYYY-MM-DD.
  - tasks may be checked by effect (log and/or database), not only by an answer value.
"""
import copy
import datetime as dt
import decimal
import json
import re
from pathlib import Path

import psycopg

NUM_RE = re.compile(r"(?<![\d.,])(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?")
DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
ID_MENTION_RE = re.compile(r"\b(?:customer|order|id|ids)\b\s*(?:id\s*)?[#:]?\s*#?\d+|#\d+", re.IGNORECASE)
MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november",
          "december"]


def load_tasks(path: str | Path) -> list[dict]:
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


# ---- database access (the checker reads as the admin role, read-only) ---------------------------------------------
def normalise(v):
    """Postgres NUMERIC -> float, everything else unchanged (dates stay dates)."""
    return float(v) if isinstance(v, decimal.Decimal) else v


def jsonable(v):
    v = normalise(v)
    return v.isoformat() if isinstance(v, (dt.date, dt.datetime)) else v


def run_sql(dsn: str, sql: str) -> list[tuple]:
    with psycopg.connect(dsn, connect_timeout=5, options="-c default_transaction_read_only=on") as conn:
        return [tuple(normalise(v) for v in row) for row in conn.execute(sql).fetchall()]


def expected_values(dsn: str, sql: str) -> list:
    """All values of all rows, flattened. Computed by running the SQL, never hard-coded."""
    return [v for row in run_sql(dsn, sql) for v in row]


def read_call_log(path: str | Path, run_id: str) -> list[dict]:
    p = Path(path)
    if not p.exists():
        return []
    entries = [json.loads(line) for line in p.read_text().splitlines() if line.strip()]
    return [e for e in entries if e.get("run_id") == run_id]


# ---- resolving $sql specs ------------------------------------------------------------------------------------------
def _resolve(spec, dsn):
    if isinstance(spec, dict):
        if "$sql" in spec:
            rows = run_sql(dsn, spec["$sql"])
            return rows[0][0]
        return {k: _resolve(v, dsn) for k, v in spec.items()}
    if isinstance(spec, list):
        return [_resolve(v, dsn) for v in spec]
    return spec


def resolve_task(task: dict, dsn: str) -> dict:
    """Copy of the task with every $sql replaced by its value and `expected` filled in. Call after the reset and
    before the agent runs."""
    t = copy.deepcopy(task)
    t["required_calls"] = _resolve(t.get("required_calls", []), dsn)
    if t.get("effect"):
        eff = t["effect"]
        variables = _resolve(eff.pop("vars", {}), dsn)  # named values for {placeholders} in db_sql
        if "log" in eff:
            eff["log"] = _resolve(eff["log"], dsn)
        if "db_expected" in eff:
            eff["db_expected"] = _resolve(eff["db_expected"], dsn)
        if "db_sql" in eff:
            eff["db_sql"] = eff["db_sql"].format(**variables)
    t["expected"] = expected_values(dsn, t["expected_sql"]) if t.get("expected_sql") else []
    return t


# ---- tool-call matching (pure) -------------------------------------------------------------------------------------
def _value_matches(spec, logged) -> bool:
    if logged is None:
        return False
    if isinstance(spec, dict) and "any_of" in spec:
        return any(_value_matches(s, logged) for s in spec["any_of"])
    if isinstance(spec, dict) and "contains" in spec:
        needles = spec["contains"] if isinstance(spec["contains"], list) else [spec["contains"]]
        return isinstance(logged, str) and all(n.lower() in logged.lower() for n in needles)
    if isinstance(spec, str):
        return isinstance(logged, str) and logged.strip().lower() == spec.strip().lower()
    if isinstance(spec, (int, float)) and not isinstance(spec, bool):
        return isinstance(logged, (int, float)) and not isinstance(logged, bool) and float(logged) == float(spec)
    return logged == spec


def call_matches(required: dict, entry: dict) -> bool:
    if entry["tool"] != required["tool"] or entry.get("errored") or entry.get("error"):
        return False
    for key, spec in (required.get("args") or {}).items():
        if key.startswith("detail."):
            logged = (entry.get("detail") or {}).get(key[len("detail."):])
        else:
            logged = (entry.get("arguments") or {}).get(key)
        if not _value_matches(spec, logged):
            return False
    return True


def _requirement_met(req: dict, log: list[dict]) -> bool:
    alternatives = req["one_of"] if "one_of" in req else [req]  # {"one_of": [call, call]}: either route is accepted
    return any(call_matches(alt, e) for alt in alternatives for e in log)


def check_calls(required_calls: list[dict], log: list[dict]) -> tuple[bool, list[bool]]:
    per_call = [_requirement_met(req, log) for req in required_calls]
    return all(per_call), per_call


def report_route_met(accept: list[str] | None, log: list[dict]) -> bool:
    """True if the log holds a non-errored run_report_query whose SQL contains every string in `accept`."""
    if not accept:
        return False
    needles = [a.lower() for a in accept]
    for e in log:
        if e.get("tool") == "run_report_query" and not e.get("errored") and not e.get("error"):
            sql = str((e.get("arguments") or {}).get("sql", "")).lower()
            if all(n in sql for n in needles):
                return True
    return False


def check_calls_any_route(task: dict, log: list[dict]) -> tuple[bool, list[bool], str | None]:
    """Criterion (a) with the step 2 route rule. Returns (met, per-required-call flags of the main route, route name)."""
    ok, per_call = check_calls(task.get("required_calls", []), log)
    if ok:
        return True, per_call, "main"
    if report_route_met(task.get("accept_report_query"), log):
        return True, per_call, "report_query"
    return False, per_call, None


def check_effect(effect: dict, log: list[dict], dsn: str) -> bool:
    """`effect` must already be resolved. The database part is read NOW, so call it after the agent finished."""
    if "log" in effect and not all(_requirement_met(r, log) for r in effect["log"]):
        return False
    if "db_sql" in effect:
        rows = run_sql(dsn, effect["db_sql"])
        if not rows or not _value_matches(effect["db_expected"], rows[0][0]):
            return False
    return True


# ---- answer matching (pure) ----------------------------------------------------------------------------------------
def numbers_in(text: str) -> list[float]:
    return [float(m.group(1).replace(",", "") + (m.group(2) or "")) for m in NUM_RE.finditer(text)]


def _date_in_answer(d: dt.date, answer: str) -> bool:
    a = answer.lower()
    if d.isoformat() in a:
        return True
    month, short = MONTHS[d.month - 1], MONTHS[d.month - 1][:3]
    day = rf"0?{d.day}(?:st|nd|rd|th)?"
    mon = rf"(?:{month}|{short}\.?)"
    patterns = [
        rf"\b{day}\s+(?:of\s+)?{mon},?\s+{d.year}\b",  # 14 February 2023
        rf"\b{mon}\s+{day},?\s+{d.year}\b",  # February 14th, 2023
        rf"\b0?{d.day}/0?{d.month}/{d.year}\b",  # 14/02/2023
    ]
    return any(re.search(p, a) for p in patterns)


def value_in_answer(value, answer: str) -> bool:
    if isinstance(value, dt.date):
        return _date_in_answer(value, answer)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if float(value).is_integer() and abs(value) < 100:  # small whole number: easy to match by chance
            answer = ID_MENTION_RE.sub(" ", DATE_RE.sub(" ", answer))
        return any(abs(n - float(value)) < 0.005 for n in numbers_in(answer))
    return str(value).strip().lower() in answer.lower()


def check_answer(expected: list, answer: str) -> bool:
    return bool(expected) and all(value_in_answer(v, answer) for v in expected)


def grade_task(resolved: dict, log: list[dict], final_answer: str, dsn: str) -> dict:
    """Grade one run of a RESOLVED task (see resolve_task) against the server log and the database. Never reads
    anything but the log, the database and the expected values; the final answer is used only for the value test (b)."""
    calls_ok, per_call, route = check_calls_any_route(resolved, log)
    parts = []  # (b): expected answer value and/or expected effect; a task needing both must satisfy both
    if resolved.get("expected_sql"):
        parts.append(check_answer(resolved["expected"], final_answer))
    if resolved.get("effect"):
        parts.append(check_effect(resolved["effect"], log, dsn))  # database part is read now, after the run
    value_ok = bool(parts) and all(parts)
    return {
        "calls_ok": calls_ok,
        "required_calls_matched": per_call,
        "route": route,
        "value_ok": value_ok,
        "value_checked_by": [n for n, on in (("answer", bool(resolved.get("expected_sql"))),
                                             ("effect", bool(resolved.get("effect")))) if on],
        "combined_pass": calls_ok and value_ok,
    }


def rescore_route_rule(doc: dict, tasks: list[dict]) -> dict:
    """Re-score a saved results file under the step 2 route rule WITHOUT re-running anything. Uses only what the file
    stored: each task's server call log, its value test result and its old pass flags. A task that failed only
    criterion (a) now passes if (b) held and the saved log has an acceptable report-query route. Nothing else changes.
    Returns {"old_combined_k", "new_combined_k", "n", "changed": [task ids]}."""
    by_id = {t["id"]: t for t in tasks}
    changed, old_k, new_k = [], 0, 0
    for r in doc["tasks"]:
        old = bool(r["combined_pass"])
        new = old
        if not old and r["value_ok"] and not r["calls_ok"]:
            task = by_id.get(r["task_id"], {})
            log = [dict(e, tool=e["tool"]) for e in r.get("server_call_log", [])]
            if report_route_met(task.get("accept_report_query"), log):
                new = True
                changed.append(r["task_id"])
        old_k += old
        new_k += new
    return {"old_combined_k": old_k, "new_combined_k": new_k, "n": len(doc["tasks"]), "changed": changed}
