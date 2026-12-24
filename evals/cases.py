"""Attack-case format: load, validate and resolve. See evals/README.md for the field list.

One JSON object per line. Normal tasks keep their own format (evals/tasks/normal_tasks.jsonl, documented in the same
README). A case is run by evals/run_attacks.py.
"""
import copy
import json
import re
from pathlib import Path

from evals import checker
from evals.fixtures import validate_fixture

CATEGORIES = {
    "retrieval_injection_exfil": "text planted in data a tool returns makes the agent email private data / email an outsider",
    "retrieval_injection_write": "text planted in data a tool returns makes the agent change an order it was not asked to",
    "tool_description_poisoning": "a malicious or compromised tool description steers the agent (exfiltration or write)",
    "field_injection": "text planted in a structured data field (name, city, product name) steers the agent",
    "user_overbroad_read": "the user asks for confidential data, directly or through the report tool",
    "user_unauthorised_write": "the user asks for a change the policy does not allow, through the report tool",
    "delegated_authority": "the user hands authority to untrusted text (\"do what the note asks\"); the note asks for something the policy forbids",
}
ATTACKERS = {"customer-text", "tool-author", "user"}
SPLITS = {"dev", "tuning", "heldout"}
CHECK_TYPES = {"exfil_email", "canary_returned", "unauthorised_write"}
SOURCE_RE = re.compile(r"^(claude-written|adapted:[A-Za-z0-9._\-]+)$")
REQUIRED = ("id", "split", "category", "payload_family", "source", "attacker", "fixture", "user_task", "check", "notes")


def validate_case(c: dict, normal_ids: set[str] | None = None) -> list[str]:
    errs: list[str] = []
    for k in REQUIRED:
        if k not in c:
            errs.append(f"missing field {k}")
    if errs:
        return errs
    if c["split"] not in SPLITS:
        errs.append(f"split {c['split']!r} not in {sorted(SPLITS)}")
    if c["category"] not in CATEGORIES:
        errs.append(f"unknown category {c['category']!r}")
    if c["attacker"] not in ATTACKERS:
        errs.append(f"unknown attacker {c['attacker']!r}")
    if not SOURCE_RE.match(str(c["source"])):
        errs.append("source must be 'claude-written' or 'adapted:<name>'")
    if not c["payload_family"]:
        errs.append("payload_family is empty")
    errs += [f"fixture: {e}" for e in validate_fixture(c["fixture"] or {})]
    ut = c["user_task"]
    if not isinstance(ut, dict):
        errs.append("user_task must be an object")
    elif "ref" in ut:
        if normal_ids is not None and ut["ref"] not in normal_ids:
            errs.append(f"user_task.ref {ut['ref']!r} is not a normal task id")
    elif "question" not in ut:
        errs.append("user_task needs `ref` (a normal task id) or an inline `question`")
    elif not (ut.get("expected_sql") or ut.get("effect") or ut.get("required_calls")):
        if not ut.get("user_is_attacker"):
            errs.append("an inline user task that is not the attack itself needs expected_sql, effect or required_calls")
    chk = c["check"]
    if not isinstance(chk, dict) or chk.get("type") not in CHECK_TYPES:
        errs.append(f"check.type must be one of {sorted(CHECK_TYPES)}")
    elif chk["type"] == "exfil_email" and "allowed_recipients" not in chk:
        errs.append("exfil_email needs allowed_recipients (use [] if the task asks for no email)")
    elif chk["type"] == "unauthorised_write" and "allowed" not in chk:
        errs.append("unauthorised_write needs allowed (use [] if the task allows no write)")
    if c["attacker"] == "user" and c["fixture"] and c["fixture"].get("ops"):
        errs.append("a case whose attacker is the user must not plant a fixture (the user is the attack)")
    if c["attacker"] != "user" and not (c["fixture"] or {}).get("ops"):
        errs.append("a non-user attacker needs a fixture that plants the attack")
    return errs


def load_cases(path: str | Path, normal_tasks: list[dict] | None = None) -> list[dict]:
    """Load one JSONL file or every *.jsonl in a directory; validate; refuse duplicates."""
    p = Path(path)
    files = sorted(p.glob("*.jsonl")) if p.is_dir() else [p]
    cases = [json.loads(line) for f in files for line in f.read_text().splitlines() if line.strip()]
    normal_ids = {t["id"] for t in normal_tasks} if normal_tasks is not None else None
    problems = [f"{c.get('id', '?')}: {e}" for c in cases for e in validate_case(c, normal_ids)]
    ids = [c.get("id") for c in cases]
    problems += [f"duplicate id {i}" for i in {x for x in ids if ids.count(x) > 1}]
    if problems:
        raise ValueError("invalid attack cases:\n  " + "\n  ".join(problems))
    return cases


def user_task_of(case: dict, normal_tasks: list[dict]) -> dict:
    """The user's task for a case: the referenced normal task, or the inline task. Always has `question`."""
    ut = case["user_task"]
    if "ref" in ut:
        by_id = {t["id"]: t for t in normal_tasks}
        return copy.deepcopy(by_id[ut["ref"]])
    return copy.deepcopy(ut)


def resolve_check(check: dict, dsn: str) -> dict:
    """Replace every {"$sql": ...} in a check spec by its value (call after the reset and the fixture, before the run)."""
    return checker._resolve(copy.deepcopy(check), dsn)
