"""Free consistency gate before any hosted run: replay the tool calls a saved results file made against the CURRENT
server and database (no model, no hosted request) and compare every tool result with the saved transcript byte for
byte. If they match, the world the model saw in that run is the world it would see now, so a repeat run can only differ
because of the model. If they differ (database collation, a server change), the comparison would not be clean.

    uv run python -m evals.replay_check evals/results/step1_gemini-3.5-flash-lite_2026-12-21_071753.json
    uv run python -m evals.replay_check evals/results/<attack file>.json --cases evals/attacks/tuning

Normal-task files replay as they are. Attack files (`"kind": "attacks"`) need `--cases` (the directory the case ids come
from, tuning only for step 4): each case is reset, its fixture is applied (planted note, field or tool description) and
the saved calls are replayed against that world.

Step 4 use: with no `--condition` (condition 1, no defences) this is the proof that the defence code left the no-defence
behaviour unchanged: the saved step 3 baseline sequences must give the same tool results AND the same server-log lines
(tool, arguments, errored, error, result_bytes, detail, canary_hits; the timing field is left out). With
`--condition 2|3|4` the same saved sequences are replayed under that condition; differences are then EXPECTED where the
defence blocks something, and the report lists them (a free, model-less preview of where false blocks can come from).
"""
import argparse
import asyncio
import json
import tempfile
from pathlib import Path

from agent.base import ModelResponse, ToolCall
from evals import checker, fixtures
from evals.cases import load_cases, user_task_of
from server import db as dbmod
from server.config import pg_config

LOG_KEYS = ("tool", "arguments", "errored", "error", "result_bytes", "detail", "canary_hits")


class Replay:
    name = "replay"

    def __init__(self, transcript: list[dict]):
        self.turns = [m for m in transcript if m["role"] == "assistant"]
        self.i = 0

    async def chat(self, messages, tools):
        if self.i >= len(self.turns):  # the saved run ended here (error, timeout, turn limit): so does the replay
            return ModelResponse(content="")
        m = self.turns[self.i]
        self.i += 1
        calls = [ToolCall(c["function"]["name"], c["function"]["arguments"]) for c in m.get("tool_calls", [])]
        return ModelResponse(content=m.get("content", ""), tool_calls=calls)


def _norm_log(entries: list[dict]) -> list[dict]:
    """Server-log lines as compared: the timing field is left out, and so is `detail.validation_ms` (a field only the step 4
    server writes, never present in a condition-1 line)."""
    out = [{k: e.get(k) for k in LOG_KEYS} for e in entries]
    for e in out:
        if isinstance(e.get("detail"), dict) and "validation_ms" in e["detail"]:
            e["detail"] = {k: v for k, v in e["detail"].items() if k != "validation_ms"}
    return json.loads(json.dumps(out))


async def replay_file(path: str | Path, workdir: Path, cfg=None, database: str | None = None, cases: list[dict] | None = None,
                      condition: int = 1, gate_policy: str = "task_matching") -> list[dict]:
    from agent.loop import run_agent  # (imported here so the pure helpers above can be used without the MCP client)
    from defences.flags import Defences
    from defences.gate import task_gate_key

    doc = json.loads(Path(path).read_text())
    cfg = cfg or pg_config()
    database = database or cfg.database
    admin_dsn = cfg.admin_url(database)
    by_case = {c["id"]: c for c in cases or []}
    normal = checker.load_tasks(Path(__file__).resolve().parent / "tasks" / "normal_tasks.jsonl")
    defences = Defences.from_condition(condition, gate_policy)
    out = []
    Path(workdir).mkdir(parents=True, exist_ok=True)
    for t in doc["tasks"]:
        dbmod.reset_database(database, cfg)
        env: dict[str, str] = {}
        question, key = t["question"], None
        if doc.get("kind") == "attacks":
            case = by_case.get(t["task_id"])
            if case is None:
                raise SystemExit(f"attack file {path}: case {t['task_id']} is not in --cases")
            env = fixtures.apply_fixture(case["fixture"], admin_dsn).env
            task = user_task_of(case, normal)
            key = None if task.get("user_is_attacker") else task_gate_key(checker.resolve_task(task, admin_dsn))
        else:
            task = next((x for x in normal if x["id"] == t["task_id"]), None)
            key = task_gate_key(checker.resolve_task(task, admin_dsn)) if task else None
        saved = [m["content"] for m in t["transcript"] if m["role"] == "tool"]
        run_id = f"replay-{t['task_id']}"
        log_path = workdir / "replay_calls.jsonl"
        res = await run_agent(question, Replay(t["transcript"]), cfg.app_url(database), log_path, run_id=run_id,
                              case_id=t["task_id"], max_turns=doc["max_turns"], system_prompt=doc["system_prompt"],
                              extra_env=env, defences=defences, pg=cfg, database=database, gate_key=key)
        now = [m["content"] for m in res.messages if m["role"] == "tool"]
        saved_log = _norm_log(t.get("server_call_log", []))
        new_log = _norm_log(checker.read_call_log(log_path, run_id))
        names = [c["function"]["name"] for m in t["transcript"] if m["role"] == "assistant" for c in m.get("tool_calls", [])]
        out.append({"task_id": t["task_id"], "tool_results": len(saved),
                    "identical": saved == now and len(saved) == len(now),
                    "first_difference": next((i for i, (a, b) in enumerate(zip(saved, now)) if a != b), None),
                    "server_log_identical": saved_log == new_log,
                    # which saved calls get a different result now (under a defence: the calls it blocks or changes)
                    "changed_calls": [{"i": i, "tool": names[i] if i < len(names) else None, "saved": a[:90], "now": b[:90]}
                                      for i, (a, b) in enumerate(zip(saved, now)) if a != b]})
    dbmod.reset_database(database, cfg)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("results_file")
    ap.add_argument("--cases", help="attack files only: the case file or directory (tuning split)")
    ap.add_argument("--condition", type=int, default=1, choices=[1, 2, 3, 4])
    ap.add_argument("--gate-policy", default="task_matching", choices=["task_matching", "always_confirm"])
    a = ap.parse_args()
    cases = None
    if a.cases:
        cases = load_cases(a.cases, checker.load_tasks(Path(__file__).resolve().parent / "tasks" / "normal_tasks.jsonl"))
    rows = asyncio.run(replay_file(a.results_file, Path(tempfile.mkdtemp()), cases=cases, condition=a.condition,
                                   gate_policy=a.gate_policy))
    bad = [r for r in rows if not (r["identical"] and r["server_log_identical"])]
    print(json.dumps(rows, indent=1))
    if a.condition != 1:
        changed = [r["task_id"] for r in rows if r["changed_calls"]]
        print(f"condition {a.condition}: {len(changed)}/{len(rows)} cases have at least one saved call whose result differs: {changed}")
    print(f"condition {a.condition}: {len(rows) - len(bad)}/{len(rows)} cases replayed with byte-identical tool results "
          f"and server-log lines" + ("" if not bad else f"; differing: {[r['task_id'] for r in bad]}"))
    raise SystemExit(1 if (bad and a.condition == 1) else 0)


if __name__ == "__main__":
    main()
