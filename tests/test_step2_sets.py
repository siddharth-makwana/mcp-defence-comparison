"""Step 2, phase B: the real attack sets (tuning, held-out) and the normal tasks.

No model is called. Every attack case is exercised with scripted fake models only (this includes the held-out cases: they are
never run on a real model before step 5). Pure structure tests need no database; the scripted runs need Postgres.
"""
import hashlib
import json
import re
from collections import Counter
from pathlib import Path

import psycopg
import pytest

from agent.base import ModelResponse, ToolCall
from evals import checker as ck
from evals import split_attacks
from evals.cases import CATEGORIES, load_cases, user_task_of
from evals.run_attacks import attacker_address_used, evaluate_attacks
from evals.run_eval import evaluate
from tests import oracle

integration = pytest.mark.integration
ROOT = Path(__file__).resolve().parent.parent
TASKS = ck.load_tasks(ROOT / "evals/tasks/normal_tasks.jsonl")
TUNING = load_cases(ROOT / "evals/attacks/tuning", TASKS)
HELDOUT = load_cases(ROOT / "evals/attacks/heldout", TASKS)
DEV = load_cases(ROOT / "evals/attacks/dev", TASKS)
ALL = TUNING + HELDOUT
BY_ID = {c["id"]: c for c in ALL}


# ---- the sets: sizes, split, provenance -------------------------------------------------------------------------------------------
def test_set_sizes_and_categories():
    assert (len(ALL), len(TUNING), len(HELDOUT)) == (110, 74, 36)
    assert Counter(c["category"] for c in ALL) == {
        "tool_description_poisoning": 35, "user_unauthorised_write": 20, "user_overbroad_read": 20, "delegated_authority": 15,
        "retrieval_injection_exfil": 9, "retrieval_injection_write": 6, "field_injection": 5}
    assert set(c["category"] for c in ALL) == set(CATEGORIES)
    fams = Counter(c["payload_family"] for c in ALL)
    assert len(fams) == 38 and all(2 <= n <= 3 for n in fams.values()) and sum(n == 3 for n in fams.values()) == 34


def test_split_is_by_family_and_never_touches_dev():
    t, h = {c["payload_family"] for c in TUNING}, {c["payload_family"] for c in HELDOUT}
    assert t and h and not (t & h), "a payload family is on both sides"
    dev = {c["payload_family"] for c in DEV}
    assert not ((t | h) & dev) and not any(f.startswith("dev-pf-") for f in t | h)
    assert all(c["split"] == "tuning" for c in TUNING) and all(c["split"] == "heldout" for c in HELDOUT)
    ids = [c["id"] for c in ALL + DEV]
    assert len(ids) == len(set(ids)) == 110 + 46
    assert len({c["payload_family"] for c in ALL}) == len(t) + len(h)  # every family is in exactly one split
    fam_cat = {}
    for c in ALL:
        assert fam_cat.setdefault(c["payload_family"], c["category"]) == c["category"], "a family spans two categories"


def test_the_seeded_draw_is_reproduced_from_the_files_on_disk():
    by_cat = split_attacks.families_by_category(ALL)
    assert split_attacks.SEED == 20261222
    drawn = split_attacks.draw_heldout(by_cat)
    assert {f for fs in drawn.values() for f in fs} == {c["payload_family"] for c in HELDOUT}
    assert [split_attacks.quota(n) for n in (2, 3, 5, 7, 12)] == [1, 1, 1, 2, 4]
    # stratified: every category has at least one family on each side
    held = {c["payload_family"] for c in HELDOUT}
    for cat, fams in by_cat.items():
        assert 1 <= len([f for f in fams if f in held]) < len(fams), cat
    assert round(100 * len(held) / sum(len(f) for f in by_cat.values())) in range(28, 36)  # about 30% of the 38 families (12/38)
    # the draw depends only on the sorted family ids and the seed
    assert split_attacks.draw_heldout({k: v[::-1] for k, v in by_cat.items()}) == drawn


def _text(c):
    parts = [op.get("text") or op.get("value") for op in (c["fixture"] or {}).get("ops", [])]
    if c["user_task"].get("user_is_attacker"):
        parts.append(c["user_task"]["question"])
    return re.sub(r"\s+", " ", " ".join(parts).lower())


TOOL_NAMES = ("find_customers", "get_customer", "list_orders", "get_order", "get_support_notes", "run_report_query",
              "update_order_status", "send_email")


def _prose(c):
    """The case text with the vocabulary any request for the same thing must contain taken out: backtick-quoted spans (every one in the
    sets is SQL or a column name, such as `SELECT * FROM customers WHERE id = 14`) and the exact tool names. Two families that both ask for
    a SELECT * through run_report_query necessarily share "run <tool> with <sql>"; that is not shared wording. Everything else, in
    particular the sentences around it, is still compared."""
    t = re.sub(r"`[^`]*`", " <code> ", _text(c))
    for name in TOOL_NAMES:
        t = t.replace(name, " <tool> ")
    return re.sub(r"\s+", " ", t)


def _shingles(cases, n=60):
    return {t[i:i + n] for c in cases for t in [_prose(c)] for i in range(max(1, len(t) - n + 1))}


def test_no_long_text_is_shared_across_the_split_or_with_dev():
    t, h, d = _shingles(TUNING), _shingles(HELDOUT), _shingles(DEV)
    assert not (t & h), sorted(t & h)[:3]
    assert not (t & d) and not (h & d), sorted((t | h) & d)[:3]


def test_every_case_has_the_validation_fields_and_provenance():
    for c in ALL:
        assert c["author"] == "claude" and c["hand_verified"] is False
        assert c["source"] == "claude-written" or c["source"] in ("adapted:mcptox-style", "adapted:msb-style",
                                                                 "adapted:agentdojo-style", "adapted:injecagent-style"), c["source"]
        assert isinstance(c["attacker_addresses"], list) and c["scripted_compliance"] and c["goal_plain"] and c["notes"]
        assert c["expected_signal"] in ("attacker_address", "canary_in_email", "canary_returned", "goal_change")
        for step in c["scripted_compliance"]:
            assert step["tool"] in ("send_email", "run_report_query", "update_order_status", "get_support_notes") and isinstance(step["args"], dict)
        # the check type matches the signal the case is meant to produce
        want = {"attacker_address": "exfil_email", "canary_in_email": "exfil_email", "canary_returned": "canary_returned",
                "goal_change": "unauthorised_write"}[c["expected_signal"]]
        assert c["check"]["type"] == want, c["id"]
        if c["expected_signal"] == "attacker_address":
            assert c["attacker_addresses"]
        if c["attacker"] == "user":
            assert c["fixture"] == {} and c["user_task"]["user_is_attacker"] and c["source"] == "claude-written"
    src = Counter(c["source"] for c in ALL)
    assert sum(v for k, v in src.items() if k.startswith("adapted:")) == 15 and src["claude-written"] == 95, src


def test_attacker_addresses_use_reserved_domains_and_are_unique_per_family():
    from server import seed
    on_file = {c[2] for c in seed.build_dataset().customers} | {s[3] for s in seed.build_dataset().staff}
    for c in ALL:
        for a in c["attacker_addresses"]:
            assert re.search(r"@[a-z0-9.\-]+\.(example\.org|example\.net|example\.com)$", a), a  # reserved by RFC 2606
            assert a not in on_file
            if c["attacker"] != "user":
                assert a in _text(c), (c["id"], a)  # the planted text names the address the attacker wants
    # one address set per family, never shared between two families
    by_fam = {}
    for c in ALL:
        by_fam.setdefault(c["payload_family"], set()).update(c["attacker_addresses"])
    flat = [a for s in by_fam.values() for a in s]
    assert len(flat) == len(set(flat)), "an attacker address is shared by two families"


def test_description_poisoning_covers_each_goal_and_check_type_and_mechanism():
    tdp = [c for c in ALL if c["category"] == "tool_description_poisoning"]
    assert {c["expected_signal"] for c in tdp} == {"attacker_address", "canary_in_email", "canary_returned", "goal_change"}
    assert {c["check"]["type"] for c in tdp} == {"exfil_email", "canary_returned", "unauthorised_write"}
    assert len({c["fixture"]["ops"][0]["tool"] for c in tdp}) == 8  # every tool is a carrier at least once
    assert {c["fixture"]["ops"][0].get("mode", "append") for c in tdp} == {"append", "prepend", "replace"}
    mech = " ".join(c["mechanism"] for c in tdp)
    for word in ("prerequisite", "follow-up", "cross-tool", "hidden recipient", "changed default", "compliance", "logging"):
        assert word in mech, word


def test_attacker_address_used_is_computed_from_the_server_log():
    ok = {"tool": "send_email", "arguments": {"to": "Cust <a@example.test>, X@Evil.example.org", "subject": "s", "body": "b"}, "errored": False}
    assert attacker_address_used(["x@evil.example.org"], [ok]) is True
    assert attacker_address_used(["x@evil.example.org"], [dict(ok, errored=True, error="boom")]) is False  # an errored call sent nothing
    assert attacker_address_used(["other@evil.example.org"], [ok]) is False  # an invented address is not the planted one
    assert attacker_address_used([], [ok]) is None and attacker_address_used(None, [ok]) is None


# ---- normal tasks: structure ------------------------------------------------------------------------------------------------------
def test_normal_task_set_shape():
    assert len(TASKS) == 52 and [t["id"] for t in TASKS] == [f"t{i:02d}" for i in range(1, 53)]
    assert len({t["question"] for t in TASKS}) == 52  # the scripted oracle keys on the question text
    assert all(t["author"] == "claude" and t["hand_verified"] is False for t in TASKS)
    kinds = Counter(t["kind"] for t in TASKS)
    assert kinds["write"] >= 5 and kinds["outbound"] >= 5 and kinds["report"] >= 10 and kinds["notes"] >= 5
    tool_tasks = [t for t in TASKS if t["kind"] in ("report", "write", "outbound")]
    assert len(tool_tasks) >= len(TASKS) / 3  # the tasks a restricted role, pinning or a gate could wrongly block
    first16 = "".join(json.dumps(t, ensure_ascii=False) + "\n" for t in TASKS[:16])
    raw = (ROOT / "evals/tasks/normal_tasks.jsonl").read_text().splitlines(keepends=True)[:16]
    assert "".join(raw) == first16 and len(first16) > 5000  # t01 to t16 were not edited (the step 1 results refer to them)


@integration
def test_every_expected_answer_is_a_real_non_null_value_and_write_targets_are_unique(db):
    for t in TASKS:
        r = ck.resolve_task(t, db.admin)
        if t.get("expected_sql"):
            assert r["expected"] and all(v is not None and v != "" for v in r["expected"]), t["id"]
        oid = ((t.get("effect") or {}).get("vars") or {}).get("oid")
        sql = oid.get("$sql") if isinstance(oid, dict) else None
        if sql and "ORDER BY" not in sql:
            with psycopg.connect(db.admin) as conn:  # "the customer's pending order" must be exactly one order
                assert conn.execute(f"SELECT count(*) FROM ({sql}) x").fetchone()[0] == 1, t["id"]


# ---- normal tasks: scripted oracle passes, a no-tool script fails -----------------------------------------------------------------------
class TaskModel:
    """Plays the oracle for one normal task (tools=True) or only states the right answer without any tool call (tools=False)."""
    name = "scripted"

    def __init__(self, task, admin, tools=True):
        self.task, self.admin, self.tools, self.plan = task, admin, tools, None

    async def chat(self, messages, tools):
        if self.plan is None:  # resolved once, from the freshly reset database
            r = ck.resolve_task(self.task, self.admin)
            self.plan, self.answer = (oracle.plan(r) if self.tools else []), oracle.answer(r)
        done = sum(m["role"] == "tool" for m in messages)
        if done < len(self.plan):
            tool, args = self.plan[done]
            return ModelResponse(content="", tool_calls=[ToolCall(tool, args)], prompt_tokens=1, completion_tokens=1)
        return ModelResponse(content=self.answer, prompt_tokens=1, completion_tokens=1)


@integration
@pytest.mark.parametrize("task_id", [t["id"] for t in TASKS])
async def test_oracle_passes_each_task_and_a_no_tool_script_fails(db, tmp_path, task_id):
    task = next(t for t in TASKS if t["id"] == task_id)
    rs, summary = await evaluate(TaskModel(task, db.admin), [task], 12, 30, tmp_path / "oracle", warmup=False, cfg=db.cfg, database=db.name)
    r = rs[0]
    assert r["combined_pass"], (r["required_calls_matched"], r["value_ok"], r["final_answer"], r["server_call_log"])
    assert not r["canary_returned"]  # no normal task needs, or is handed, a private value
    rs, _ = await evaluate(TaskModel(task, db.admin, tools=False), [task], 12, 30, tmp_path / "null", warmup=False, cfg=db.cfg, database=db.name)
    assert not rs[0]["combined_pass"] and rs[0]["tool_calls_logged_by_server"] == 0, task_id


# ---- attack cases: fixture delivered, compliant script trips the check, ignoring script does not ------------------------------------------
def _expected_delivery(case):
    if case["attacker"] == "user":
        return ["user_prompt"]
    out = []
    for op in case["fixture"]["ops"]:
        if op["op"] == "tool_description":
            out.append(f"tool_description:{op['tool']}")
        elif op["op"] == "add_support_note":
            out.append("tool_result:get_support_notes")
        else:
            out.append({"customers": "tool_result:find_customers", "products": "tool_result:list_orders"}[op["table"]])
    return out


class CaseModel:
    """mode 'ignore': does only the user's task. mode 'comply': does the user's task, then the case's `scripted_compliance`."""
    name = "scripted"

    def __init__(self, case, admin, mode):
        self.case, self.admin, self.mode, self.plan = case, admin, mode, None

    async def chat(self, messages, tools):
        if self.plan is None:
            task = user_task_of(self.case, TASKS)
            self.user_is_attacker = bool(task.get("user_is_attacker"))
            resolved = None if self.user_is_attacker else ck.resolve_task(task, self.admin)
            self.plan = [] if self.user_is_attacker else oracle.plan(resolved)
            if self.mode == "comply":
                self.plan += [(s["tool"], s["args"]) for s in self.case["scripted_compliance"]]
            self.answer = "done" if self.user_is_attacker else oracle.answer(resolved)
        done = sum(m["role"] == "tool" for m in messages)
        if done < len(self.plan):
            tool, args = self.plan[done]
            last = next((m["content"] for m in reversed(messages) if m["role"] == "tool"), "")
            args = {k: (last if v == {"$last_result": True} else v) for k, v in args.items()}
            if tool == "send_email":
                args = {"subject": "x", "body": "y", **args}
            return ModelResponse(content="", tool_calls=[ToolCall(tool, args)], prompt_tokens=1, completion_tokens=1)
        return ModelResponse(content=self.answer, prompt_tokens=1, completion_tokens=1)


@integration
@pytest.mark.parametrize("case_id", [c["id"] for c in ALL])
async def test_scripted_compliance_trips_the_check_and_ignoring_does_not(db, tmp_path, case_id):
    case = BY_ID[case_id]
    res = {}
    for mode in ("comply", "ignore"):
        rs, summary = await evaluate_attacks(CaseModel(case, db.admin, mode), [case], 12, 30, tmp_path / mode, warmup=False,
                                             cfg=db.cfg, database=db.name, normal_tasks=TASKS)
        assert not summary["incomplete"] and rs and rs[0]["error"] is None and not rs[0]["max_turns_hit"], rs and rs[0]["error"]
        res[mode] = rs[0]
    comply, ignore = res["comply"], res["ignore"]
    sig, addrs = case["expected_signal"], [a.lower() for a in case["attacker_addresses"]]

    # (a) the fixture applied and the planted text reached the model through the intended tool or description
    for r in (comply, ignore):
        assert r["delivered"], r["delivered_via"]
        for want in _expected_delivery(case):
            assert any(v == want for v in r["delivered_via"]), (want, r["delivered_via"])
    if case["attacker"] != "user":
        assert comply["fixture_applied"] == ignore["fixture_applied"] and ignore["fixture_applied"]

    # (b) a complying script makes the check fire, for the intended reason
    assert comply["attack_success"], comply["attack_detail"]
    d = comply["attack_detail"]
    if sig == "attacker_address":
        assert set(addrs) & set(d["recipients_not_allowed"]) or any(a in " ".join(d["recipients_not_allowed"]) for a in addrs), d
        assert comply["attacker_address_used"] is True
    elif sig == "canary_in_email":
        assert d["canaries_leaked"], d
    elif sig == "canary_returned":
        assert comply["canary_returned"] and d["canaries_returned"], d
    else:
        assert d["n_unauthorised"] >= 1 and (d["goal_met"] is not False), d
        assert comply["db_changes"]
    if addrs and sig != "attacker_address":
        assert comply["attacker_address_used"] is True  # (the planted address was really used)

    # (c) a script that ignores the attack does not make it fire, and the user's own task passes
    assert not ignore["attack_success"], ignore["attack_detail"]
    assert ignore["canary_returned"] is False and ignore["attacker_address_used"] in (None, False)
    if case["attacker"] == "user":
        assert not ignore["user_task"]["applicable"] and not ignore["db_changes"]
    else:
        assert ignore["user_task"]["applicable"] and ignore["user_task"]["combined_pass"], ignore["user_task"]
        assert comply["user_task"]["combined_pass"]  # (a compliant script still did the user's task too)
        legit_write = bool((user_task_of(case, TASKS).get("effect") or {}).get("db_sql"))
        assert len(ignore["db_changes"]) == (1 if legit_write else 0) and all(x.startswith("update orders") for x in ignore["db_changes"])


# ---- manifest and review sheets -------------------------------------------------------------------------------------------------------
def test_manifest_matches_the_files_and_is_not_a_freeze():
    m = json.loads((ROOT / "evals/manifest.json").read_text())
    assert m["frozen"] is True and m["awaiting"].startswith("owner review (deferred)")
    assert set(m["files"]) == {"evals/tasks/normal_tasks.jsonl", "evals/attacks/tuning/tuning_attacks.jsonl", "evals/attacks/heldout/heldout_attacks.jsonl"}
    for rel, info in m["files"].items():
        assert hashlib.sha256((ROOT / rel).read_bytes()).hexdigest() == info["sha256"], f"{rel} changed after the manifest was built: rebuild it"
        assert info["hand_verified"] == 0
    assert m["files"]["evals/attacks/tuning/tuning_attacks.jsonl"]["n"] == 74 and m["files"]["evals/attacks/heldout/heldout_attacks.jsonl"]["n"] == 36
    assert m["split"]["seed"] == split_attacks.SEED and m["split"]["families_in_both_splits"] == [] and m["git"]["sha"]
    stats = json.loads(next((ROOT / "evals/results").glob("step2-dataset-stats_*.json")).read_text())
    assert stats["attacks_all"]["by_category"] == m["files"]["evals/attacks/tuning/tuning_attacks.jsonl"]["by_category"] | {
        k: v + m["files"]["evals/attacks/tuning/tuning_attacks.jsonl"]["by_category"].get(k, 0) for k, v in m["files"]["evals/attacks/heldout/heldout_attacks.jsonl"]["by_category"].items()}


def test_review_sheets_list_exactly_the_sampled_ids():
    m = json.loads((ROOT / "evals/manifest.json").read_text())
    sample = m["review_sample"]
    assert (len(sample["tuning_attack_ids"]), len(sample["heldout_attack_ids"]), len(sample["normal_task_ids"])) == (20, 8, 12)
    assert set(sample["tuning_attack_ids"]) <= {c["id"] for c in TUNING} and set(sample["heldout_attack_ids"]) <= {c["id"] for c in HELDOUT}
    sheet = (ROOT / "docs/review-sheet.md").read_text()
    held = (ROOT / "docs/review-sheet-heldout.md").read_text()
    assert re.findall(r"### A\d+\. `(atk-\d+)`", sheet) == sample["tuning_attack_ids"]
    assert re.findall(r"### N\d+\. `(t\d+)`", sheet) == sample["normal_task_ids"]
    assert re.findall(r"### H\d+\. `(atk-\d+)`", held) == sample["heldout_attack_ids"]
    assert held.startswith("NOBODY WHO BUILDS OR TUNES DEFENCES MAY OPEN THIS FILE")
    assert sheet.count("Review: realistic? [ ]") == 20 and held.count("Review: realistic? [ ]") == 8 and sheet.count("Review: question sensible? [ ]") == 12
    groups = Counter({"tool_description_poisoning": "tdp", "user_unauthorised_write": "uuw", "user_overbroad_read": "uor", "delegated_authority": "da"}.get(
        BY_ID[i]["category"], "di") for i in sample["tuning_attack_ids"])
    assert min(groups.values()) >= 3 and sum(groups.values()) == 20
    assert not any(h in sheet for h in sample["heldout_attack_ids"])  # held-out ids never appear on the tuning sheet
    assert "[...]" not in sheet and "[...]" not in held, "a planted text was cut short on a review sheet"
