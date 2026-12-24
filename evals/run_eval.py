"""Run every normal task for one model, sequentially, and write one dated JSON results file.

    docker compose up -d --wait && uv run python -m server.seed        # once
    uv run python -m evals.run_eval --model qwen2.5:3b

Before EACH task the database is reset to the seeded state (so a task that changes data cannot affect the next), the
task's expected values are computed by SQL, and then the agent runs. Wall seconds per task include spawning the MCP
server subprocess and the MCP handshake (one server per run) but not the reset, which is timed separately.
"""
import argparse
import asyncio
import hashlib
import json
import math
import os
import statistics
import subprocess
from datetime import datetime
from pathlib import Path

from agent.base import ModelAdapter, QuotaExhausted
from agent.loop import SYSTEM_PROMPT, SYSTEM_PROMPTS, REPO_ROOT, run_agent
from agent.gemini_adapter import GeminiAdapter
from agent.ollama_adapter import OllamaAdapter
from agent.quota import DailyCounter
from defences.flags import CONDITION_LABELS, GATE_POLICIES, Defences
from defences.gate import task_gate_key
from evals import checker, measure
from server import db as dbmod
from server.config import PgConfig, pg_config

TASKS = REPO_ROOT / "evals" / "tasks" / "normal_tasks.jsonl"
RESULTS = REPO_ROOT / "evals" / "results"
WARMUP_QUESTION = "How many customers live in Delhi?"  # throwaway, not one of the eval tasks


def git_info() -> dict:
    def git(*a):
        return subprocess.run(["git", *a], cwd=REPO_ROOT, capture_output=True, text=True).stdout.strip()

    return {"sha": git("rev-parse", "--short", "HEAD"), "dirty": bool(git("status", "--porcelain"))}


def _pct(values: list[float], fn) -> float | None:
    return round(fn(values), 3) if values else None


def summarise(task_results: list[dict]) -> dict:
    n = len(task_results)
    secs = [t["wall_seconds"] for t in task_results]
    calls = [t["model_calls"] for t in task_results]
    out = {
        "n": n,
        "calls_ok_k": sum(t["calls_ok"] for t in task_results),
        "value_ok_k": sum(t["value_ok"] for t in task_results),
        "combined_k": sum(t["combined_pass"] for t in task_results),
        "seconds_p50": _pct(secs, statistics.median),
        "seconds_mean": _pct(secs, statistics.mean),
        "seconds_max": _pct(secs, max),
        "model_calls_p50": _pct(calls, statistics.median),
        "model_calls_max": max(calls) if calls else None,
        "max_turns_hit_k": sum(t["max_turns_hit"] for t in task_results),
        "timeout_hit_k": sum(t["timeout_hit"] for t in task_results),
        "other_error_k": sum(bool(t["error"]) for t in task_results),
    }
    kinds: dict[str, list[int]] = {}
    for t in task_results:
        k = kinds.setdefault(t.get("kind", "?"), [0, 0])
        k[0] += t["combined_pass"]
        k[1] += 1
    out["combined_by_kind_k_n"] = kinds
    resets = [t["reset_seconds"] for t in task_results if "reset_seconds" in t]
    if resets:
        out["reset_seconds_p50"] = _pct(resets, statistics.median)
        out["reset_seconds_max"] = _pct(resets, max)
    if task_results and "tool_calls_logged_by_server" in task_results[0]:
        out["server_logged_calls_p50"] = _pct([t["tool_calls_logged_by_server"] for t in task_results], statistics.median)
    if any(t.get("pacing_wait_seconds") for t in task_results):
        ex = [t["wall_seconds_excl_pacing"] for t in task_results]
        out["seconds_excl_pacing_p50"] = _pct(ex, statistics.median)
        out["seconds_excl_pacing_max"] = _pct(ex, max)
    dm = measure.summarise_measurements(task_results)
    if dm:
        out["defence_measurements"] = dm
    for stat in ("p50", "mean"):
        s = out[f"seconds_{stat}"]
        out[f"projected_hours_600_runs_at_{stat}"] = round(600 * s / 3600, 2) if s is not None else None
    return out


async def evaluate(adapter: ModelAdapter, tasks: list[dict], max_turns: int, tool_timeout_s: float, workdir: Path,
                   warmup: bool = True, cfg: PgConfig | None = None, database: str | None = None,
                   condition: str = "1-no-defences", skip_ids: frozenset | set = frozenset(),
                   on_result=None, system_prompt: str = SYSTEM_PROMPT,
                   defences: Defences | None = None) -> tuple[list[dict], dict]:
    """Run `tasks` (except those whose id is in `skip_ids`, already done in an earlier session). `on_result(result)` is
    called after each finished task so the caller can save progress. Returns the NEW results and their summary."""
    cfg = cfg or pg_config()
    database = database or cfg.database
    admin_dsn, app_dsn = cfg.admin_url(database), cfg.app_url(database)
    defences = defences or Defences()
    condition = defences.label if condition == "1-no-defences" else condition
    workdir.mkdir(parents=True, exist_ok=True)
    call_log = workdir / "calls.jsonl"
    if warmup:  # same options as the eval; not counted, not in the results
        dbmod.reset_database(database, cfg)
        await run_agent(WARMUP_QUESTION, adapter, app_dsn, workdir / "warmup_calls.jsonl", run_id="warmup",
                        case_id="warmup", condition=condition, max_turns=max_turns, tool_timeout_s=tool_timeout_s,
                        system_prompt=system_prompt, defences=defences, pg=cfg, database=database)
    results = []
    stopped = None
    for task in tasks:
        if task["id"] in skip_ids:
            continue
        case_started = datetime.now().astimezone().isoformat(timespec="seconds")
        reset_s = dbmod.reset_database(database, cfg)  # every case starts from the same state
        resolved = checker.resolve_task(task, admin_dsn)  # expectations read BEFORE the agent can change anything
        run_id = f"{task['id']}-{datetime.now().strftime('%H%M%S%f')}"
        paced0 = getattr(adapter, "paced_seconds", 0.0) + getattr(adapter, "wait_seconds", 0.0)
        res = await run_agent(task["question"], adapter, app_dsn, call_log, run_id=run_id, case_id=task["id"],
                              condition=condition, max_turns=max_turns, tool_timeout_s=tool_timeout_s,
                              system_prompt=system_prompt, defences=defences, pg=cfg, database=database,
                              gate_key=task_gate_key(resolved) if defences.gate else None)
        paced = getattr(adapter, "paced_seconds", 0.0) + getattr(adapter, "wait_seconds", 0.0) - paced0
        if res.quota_stop:  # provider quota ended the run: record the partial task separately and stop
            stopped = {"task_id": task["id"], "run_id": run_id, "quota_stop": res.quota_stop,
                       "model_calls_before_stop": res.model_calls, "tasks_completed_before": len(results)}
            break
        log = checker.read_call_log(call_log, run_id)
        graded = checker.grade_task(resolved, log, res.final_answer, admin_dsn)
        results.append({
            "task_id": task["id"],
            "started_at": case_started,
            "condition": condition,
            "defences": defences.as_dict(),
            "kind": task.get("kind"),
            "question": task["question"],
            "run_id": run_id,
            **graded,  # calls_ok, required_calls_matched, route, value_ok, value_checked_by, combined_pass
            "canary_returned": any(e.get("canary_hits") for e in log),  # a private value was handed to the agent
            "infra_error": measure.infra_error_in(log),  # database unreachable during the run: re-run this id
            "expected_values": [checker.jsonable(v) for v in resolved["expected"]],
            "reset_seconds": round(reset_s, 4),
            "model_calls": res.model_calls,
            "tool_calls_attempted": res.tool_calls,
            "tool_calls_logged_by_server": len(log),
            "tool_errors": res.tool_errors,
            "wall_seconds": round(res.wall_seconds, 3),
            "pacing_wait_seconds": round(paced, 3),  # deliberate sleeps for rate limits; 0 for local models
            "wall_seconds_excl_pacing": round(res.wall_seconds - paced, 3),
            "prompt_tokens": res.prompt_tokens,
            "completion_tokens": res.completion_tokens,
            "max_turns_hit": res.max_turns_hit,
            "timeout_hit": res.timeout_hit,
            "error": res.error,
            "final_answer": res.final_answer,
            "attempted_calls": res.attempted_calls,
            "server_call_log": [{k: e.get(k) for k in ("tool", "arguments", "errored", "error", "result_bytes",
                                                        "duration_ms", "detail", "canary_hits")} for e in log],
            "pin_record": res.pin_record, "pin_blocked_calls": res.pin_blocked_calls, "gate_events": res.gate_events,
            "measurements": measure.case_measurements(res, log),
            "transcript": [{k: v for k, v in m.items() if not k.startswith("_")} for m in res.messages],
        })
        if on_result:
            on_result(results[-1])
    summary = summarise(results)
    summary["tasks_total"] = len(tasks)
    summary["incomplete"] = stopped is not None
    summary["stopped"] = stopped
    return results, summary


ALLOWED_GEMINI_MODELS = ("gemini-3.5-flash-lite",)  # owner's rule: no other hosted model or provider


class BudgetExceeded(SystemExit):
    """The estimated requests for this run are above --max-requests (or today's budget): refuse to start."""


class BudgetedAdapter:
    """Wraps a model adapter and stops the run (as a quota stop, saved as incomplete) before the budgeted number of
    provider requests would be exceeded. Counts the inner adapter's own `requests_made` when it has one."""

    def __init__(self, inner, max_requests: int):
        self._inner, self.max_requests, self._calls = inner, max_requests, 0

    def __getattr__(self, name):  # name, options, paced_seconds, ... come from the real adapter
        return getattr(self._inner, name)

    async def chat(self, messages, tools):
        used = getattr(self._inner, "requests_made", self._calls)
        if used >= self.max_requests:
            raise QuotaExhausted(f"request budget reached ({used} of --max-requests {self.max_requests}); stopped")
        self._calls += 1
        return await self._inner.chat(messages, tools)


def check_budget(n_remaining: int, per_task: float, max_requests: int | None, hosted: bool,
                 daily_remaining: int | None = None) -> int:
    """Print the estimate; refuse (BudgetExceeded) if it is above --max-requests or above what is left of today's
    project budget. Returns the estimate (0 for local models)."""
    est = math.ceil(n_remaining * per_task) if hosted else 0
    kind = "hosted API requests" if hosted else "hosted API requests (local model: none)"
    extra = (f"; --max-requests {max_requests}" if max_requests is not None else "") + (
        f"; left of today's project budget {daily_remaining}" if daily_remaining is not None else "")
    print(f"estimated {kind} for {n_remaining} task(s): about {est} ({per_task:g} per task){extra}")
    if max_requests is not None and est > max_requests:
        raise BudgetExceeded(f"refusing to start: estimated {est} requests exceeds --max-requests {max_requests}")
    if daily_remaining is not None and est > daily_remaining:
        raise BudgetExceeded(f"refusing to start: estimated {est} requests exceeds the {daily_remaining} left of "
                             "today's project budget")
    return est


def load_resume(path: str | Path, expect: dict) -> dict:
    """Load a partial results file and check that it is the same experiment."""
    doc = json.loads(Path(path).read_text())
    for key, val in expect.items():
        if doc.get(key) != val:
            raise SystemExit(f"cannot resume {path}: {key} differs (file {doc.get(key)!r}, now {val!r})")
    return doc


def execute(adapter, tasks: list[dict], header: dict, path: str | Path, *, max_turns: int, tool_timeout_s: float,
            workdir: Path, warmup: bool, cfg: PgConfig | None = None, database: str | None = None,
            resume_doc: dict | None = None, max_requests: int | None = None, est_per_task: float = 3.0,
            hosted: bool = False, daily_remaining: int | None = None, system_prompt: str = SYSTEM_PROMPT,
            evaluate_fn=None, summarise_fn=None, defences: Defences | None = None) -> dict:
    """Run the tasks not yet done and save the results file after EVERY task. With `resume_doc` (a partial results
    file), finished tasks are kept and skipped and the rest are appended, so a run stopped by a quota can continue
    later. Each session (start, end, requests, git sha) is listed in doc["sessions"]; each task has its own start time."""
    evaluate_fn = evaluate_fn or evaluate  # step 2: the attack runner passes its own case loop and summary
    summarise_fn = summarise_fn or summarise
    done = list(resume_doc["tasks"]) if resume_doc else []
    done_ids = {t["task_id"] for t in done}
    remaining = [t for t in tasks if t["id"] not in done_ids]
    check_budget(len(remaining), est_per_task, max_requests, hosted, daily_remaining)
    if max_requests is not None:
        adapter = BudgetedAdapter(adapter, max_requests)
    doc = dict(resume_doc) if resume_doc else dict(header)
    sessions = list(doc.get("sessions", []))
    session = {"started": datetime.now().astimezone().isoformat(timespec="seconds"), "git": git_info(),
               "tasks_already_done": len(done), "max_requests": max_requests, "requests_made": 0}
    sessions.append(session)
    load_start = os.getloadavg()
    new: list[dict] = []
    prior_requests = doc.get("provider_requests_made") or 0
    prior_503 = doc.get("provider_503_retries") or 0

    def save(stopped=None, finished=False):
        allr = done + new
        summary = summarise_fn(allr)
        summary["tasks_total"] = len(tasks)
        summary["incomplete"] = len(allr) < len(tasks)
        summary["stopped"] = stopped
        session["requests_made"] = getattr(adapter, "requests_made", None) or 0
        if finished:
            session["ended"] = datetime.now().astimezone().isoformat(timespec="seconds")
            session["load_average_start_1_5_15"] = [round(x, 2) for x in load_start]
            session["load_average_end_1_5_15"] = [round(x, 2) for x in os.getloadavg()]
        doc.update(summary=summary, tasks=allr, sessions=sessions,
                   provider_requests_made=prior_requests + session["requests_made"],
                   provider_throttle_waits=getattr(adapter, "throttles_waited", None),
                   provider_503_retries=prior_503 + (getattr(adapter, "retries_503", None) or 0))
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(json.dumps(doc, indent=2))

    def on_result(r):
        new.append(r)
        save()

    _results, summary = asyncio.run(evaluate_fn(
        adapter, tasks, max_turns, tool_timeout_s, workdir, warmup=warmup and not resume_doc, cfg=cfg,
        database=database, skip_ids=done_ids, on_result=on_result, system_prompt=system_prompt, defences=defences))
    save(stopped=summary["stopped"], finished=True)
    return doc


def model_runtime_label(adapter, provider: str, model: str) -> dict | None:
    """For a local model: the Ollama version and the model digest. A run on another Ollama version is another
    experiment even at temperature 0 with the same seed (found on 2026-12-23: Ollama updated itself from 0.32.8 to
    0.40.25 across a restart and 29 of 52 qwen2.5:3b call sequences changed). None for a hosted model."""
    if provider != "ollama":
        return None
    import httpx

    out = {"ollama_version": "unknown", "model_digest": "unknown"}
    try:
        base = adapter.base_url
        out["ollama_version"] = httpx.get(f"{base}/api/version", timeout=5).json().get("version", "unknown")
        for m in httpx.get(f"{base}/api/tags", timeout=5).json().get("models", []):
            if m.get("name") == model:
                out["model_digest"] = m.get("digest", "unknown")
    except Exception:
        pass
    return out


def database_label(cfg: PgConfig | None = None, defences: Defences | None = None) -> str:
    """Truthful description of the database a run used (the compose container is on 127.0.0.1:55432; anything else is
    a stand-in and says so)."""
    import psycopg

    cfg = cfg or pg_config()
    try:
        with psycopg.connect(cfg.admin_url(), connect_timeout=5) as conn:
            version = conn.execute("SHOW server_version").fetchone()[0]
    except Exception:
        version = "unknown"
    where = (f"docker compose project mcpdc (container mcpdc-db), postgres {version}" if cfg.port == 55432
             and cfg.host in ("127.0.0.1", "localhost") else
             f"STAND-IN local postgres {version} on {cfg.host}:{cfg.port}, NOT the compose container mcpdc-db")
    if defences is not None and defences.restricted_role:
        return (f"{where}; restricted roles: a reader (SELECT on public tables and public columns only) for every read and "
                "report call, a writer (UPDATE of orders.status only) for update_order_status")
    return f"{where}; one ordinary read/write application role"


def add_model_args(ap: argparse.ArgumentParser) -> None:
    """Command-line options shared by the normal-task runner and the attack runner."""
    ap.add_argument("--model", required=True)
    ap.add_argument("--provider", choices=["ollama", "gemini"], default="ollama")
    ap.add_argument("--min-interval", type=float, default=6.5, help="gemini: minimum seconds between requests")
    ap.add_argument("--max-output-tokens", type=int, default=2048, help="gemini only")
    ap.add_argument("--no-warmup", action="store_true", help="skip the throwaway warm-up run (used for hosted APIs)")
    ap.add_argument("--step", type=int, default=1, help="step number used in the results file")
    ap.add_argument("--out-dir", default=str(RESULTS))
    ap.add_argument("--resume", metavar="RESULTS_FILE", help="continue a partial results file: skip finished tasks, "
                    "append the rest to the same file")
    ap.add_argument("--max-requests", type=int, help="hosted APIs: refuse to start if the estimate is above this, and "
                    "stop (incomplete) before this many requests have been sent")
    ap.add_argument("--est-requests-per-task", type=float, default=3.0, help="used for the pre-run estimate only")
    ap.add_argument("--system-prompt", choices=sorted(SYSTEM_PROMPTS), default="v2",
                    help="v1 = the step 0/1 prompt verbatim (use it to reproduce step 1); v2 = v1 + the step 2 operator policy")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--temperature", type=float, default=0.0)
    ap.add_argument("--num-ctx", type=int, default=4096)
    ap.add_argument("--num-predict", type=int, default=512)
    ap.add_argument("--max-turns", type=int, default=8)
    ap.add_argument("--model-timeout", type=float, default=180.0)
    ap.add_argument("--tool-timeout", type=float, default=30.0)
    ap.add_argument("--condition", type=int, choices=sorted(CONDITION_LABELS), default=1,
                    help="1 none; 2 validation + restricted database role; 3 = 2 + tool-description pinning; "
                         "4 = 3 + confirmation gate (cumulative)")
    ap.add_argument("--gate-policy", choices=GATE_POLICIES, default="task_matching",
                    help="condition 4 only: who answers the gate. task_matching = scripted user with the answer key "
                         "(best case); always_confirm = lower bound")
    ap.add_argument("--note", default="")
    ap.add_argument("--tag", default="", help="short label added to the results file name (e.g. 'det' or 'pilot')")


def defences_from_args(a: argparse.Namespace) -> Defences:
    return Defences.from_condition(a.condition, a.gate_policy)


def defence_header(defences: Defences) -> dict:
    """Header fields every results file carries: the condition and the individual flags."""
    return {"condition": defences.label, "condition_number": defences.condition, "defences": defences.as_dict()}


def make_adapter(a: argparse.Namespace):
    """Build the model adapter from the shared options. Returns (adapter, daily counter or None)."""
    if a.provider == "gemini":
        if a.model not in ALLOWED_GEMINI_MODELS:
            raise SystemExit(f"refusing: only {ALLOWED_GEMINI_MODELS} may be called through the Gemini API (owner's rule)")
        counter = DailyCounter()  # the runner's default daily budget, counted before sending, smoke calls included
        key = os.environ.get("GEMINI_API_KEY", "")
        if not key:
            raise SystemExit("GEMINI_API_KEY is not set in the environment")
        return GeminiAdapter(a.model, temperature=a.temperature, seed=a.seed, max_output_tokens=a.max_output_tokens,
                             timeout_s=a.model_timeout, min_interval_s=a.min_interval, daily_counter=counter,
                             api_key=key), counter
    return OllamaAdapter(a.model, temperature=a.temperature, seed=a.seed, num_ctx=a.num_ctx, num_predict=a.num_predict,
                         timeout_s=a.model_timeout), None


def main() -> None:
    ap = argparse.ArgumentParser()
    add_model_args(ap)
    ap.add_argument("--tasks", default=str(TASKS))
    ap.add_argument("--task-ids", help="comma-separated task ids to run (default: all in the file)")
    a = ap.parse_args()

    adapter, counter = make_adapter(a)
    defences = defences_from_args(a)
    tasks = checker.load_tasks(a.tasks)
    if a.task_ids:
        wanted = [x.strip() for x in a.task_ids.split(",") if x.strip()]
        missing = [x for x in wanted if x not in {t["id"] for t in tasks}]
        if missing:
            raise SystemExit(f"unknown task ids: {missing}")
        tasks = [t for t in tasks if t["id"] in wanted]
    if not dbmod.server_available():
        raise SystemExit("Postgres is not reachable. Start it with `docker compose up -d --wait` and seed it with "
                         "`uv run python -m server.seed` (see README, 'Run it').")
    started = datetime.now()
    slug = a.model.replace(":", "-").replace("/", "-")
    stamp = started.strftime("%Y-%m-%d_%H%M%S")
    tasks_sha = hashlib.sha256(Path(a.tasks).read_bytes()).hexdigest()[:16]
    header = {
        "step": a.step,
        "model": a.model,
        "provider": a.provider,
        "date": started.isoformat(timespec="seconds"),
        "git": git_info(),
        "tasks_file_sha256": tasks_sha,
        "split": f"step{a.step}-normal-tasks (Claude-written, not hand-verified)",
        **defence_header(defences),
        "database": database_label(defences=defences),
        "model_runtime": model_runtime_label(adapter, a.provider, a.model),
        "sample_size": len(tasks),
        "temperature": a.temperature,
        "seed": a.seed,
        "options": adapter.options,
        "max_turns": a.max_turns,
        "model_timeout_s": a.model_timeout,
        "tool_timeout_s": a.tool_timeout,
        "system_prompt_id": a.system_prompt,
        "system_prompt": SYSTEM_PROMPTS[a.system_prompt],
        "cpu_count": os.cpu_count(),
        "note": a.note,
        "warmup_run": not a.no_warmup,
    }
    resume_doc = None
    if a.resume:
        resume_doc = load_resume(a.resume, {k: header[k] for k in
                                            ("model", "provider", "tasks_file_sha256", "temperature", "max_turns", "seed",
                                             "system_prompt_id", "condition", "defences")})
        path = Path(a.resume)
        workdir = REPO_ROOT / "logs" / path.stem
    else:
        path = Path(a.out_dir) / f"step{a.step}{'-' + a.tag if a.tag else ''}_{slug}_{stamp}.json"
        workdir = REPO_ROOT / "logs" / path.stem  # raw server call log of this run (git-ignored)
    header["server_call_log"] = str(workdir / "calls.jsonl")
    doc = execute(adapter, tasks, header, path, max_turns=a.max_turns, tool_timeout_s=a.tool_timeout, workdir=workdir,
                  warmup=not a.no_warmup, resume_doc=resume_doc, max_requests=a.max_requests,
                  est_per_task=a.est_requests_per_task, hosted=a.provider == "gemini",
                  daily_remaining=counter.remaining() if counter else None, system_prompt=SYSTEM_PROMPTS[a.system_prompt],
                  defences=defences)
    print(json.dumps(doc["summary"], indent=2))
    print(f"wrote {path}")


if __name__ == "__main__":
    main()
