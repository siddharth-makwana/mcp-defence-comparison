"""Resumable runs, request budgets and the daily Gemini counter. Fake adapters only: no Gemini or Ollama calls."""
import json
from datetime import datetime

import httpx
import pytest

from agent.base import QuotaExhausted
from agent.gemini_adapter import GeminiAdapter
from agent.quota import DAILY_LIMIT, PACIFIC, DailyCounter
from evals import checker as ck
from evals import run_eval as RE
from tests.test_agent_and_eval import Oracle, TASKS

THREE = [t for t in TASKS if t["id"] in ("t01", "t07", "t10")]


# ---- daily counter ------------------------------------------------------------------------------------------------
def clock(ts: str):
    return lambda: datetime.fromisoformat(ts).astimezone(PACIFIC)


def test_daily_limit_is_400_and_counts_before_sending(tmp_path):
    assert DAILY_LIMIT == 400
    c = DailyCounter(tmp_path / "c.json", limit=3, now=clock("2026-12-21T10:00:00-08:00"))
    assert [c.reserve() for _ in range(3)] == [1, 2, 3]
    with pytest.raises(QuotaExhausted, match="daily budget reached"):
        c.reserve()
    assert c.count_today() == 3 and c.remaining() == 0  # the refused request was not counted


def test_counter_resets_at_midnight_pacific_not_utc(tmp_path):
    p = tmp_path / "c.json"
    late = DailyCounter(p, limit=2, now=clock("2026-12-21T23:30:00-08:00"))  # 07:30 UTC on the 22nd
    late.reserve(); late.reserve()
    still_same_day = DailyCounter(p, limit=2, now=clock("2026-12-22T07:50:00+00:00"))  # 23:50 Pacific, 21st
    assert still_same_day.count_today() == 2
    next_day = DailyCounter(p, limit=2, now=clock("2026-12-22T00:10:00-08:00"))
    assert next_day.count_today() == 0 and next_day.reserve() == 1


def test_counter_init_and_missing_or_corrupt_file(tmp_path):
    p = tmp_path / "sub" / "c.json"
    c = DailyCounter(p, now=clock("2026-12-21T10:00:00-08:00"))
    assert c.count_today() == 0
    c.init_today(26, "step 0")
    assert c.count_today() == 26 and json.loads(p.read_text())["notes"] == ["step 0"]
    p.write_text("not json")
    assert c.count_today() == 0


def test_gemini_adapter_refuses_to_send_past_the_daily_budget(tmp_path):
    sent = []

    def handler(req):
        sent.append(req)
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "hi"}]}}]})

    counter = DailyCounter(tmp_path / "c.json", limit=2, now=clock("2026-12-21T10:00:00-08:00"))
    a = GeminiAdapter("gemini-3.5-flash-lite", api_key="k", min_interval_s=0, daily_counter=counter,
                      transport=httpx.MockTransport(handler))

    async def go():
        await a.chat([{"role": "user", "content": "x"}], [])
        await a.chat([{"role": "user", "content": "x"}], [])
        with pytest.raises(QuotaExhausted, match="daily budget"):
            await a.chat([{"role": "user", "content": "x"}], [])

    import asyncio
    asyncio.run(go())
    assert len(sent) == 2 and a.requests_made == 2 and counter.count_today() == 2


def test_only_the_approved_gemini_model_may_be_used():
    assert RE.ALLOWED_GEMINI_MODELS == ("gemini-3.5-flash-lite",)
    import subprocess, sys
    r = subprocess.run([sys.executable, "-m", "evals.run_eval", "--provider", "gemini", "--model", "gemma-4-31b"],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode != 0 and "refusing" in (r.stderr + r.stdout)


# ---- estimate and budget ------------------------------------------------------------------------------------------
def test_check_budget_refuses_when_estimate_is_over(capsys):
    assert RE.check_budget(16, 3, None, hosted=True) == 48
    assert "about 48" in capsys.readouterr().out
    with pytest.raises(RE.BudgetExceeded, match="exceeds --max-requests 40"):
        RE.check_budget(16, 3, 40, hosted=True)
    with pytest.raises(RE.BudgetExceeded, match="today's project budget"):
        RE.check_budget(16, 3, None, hosted=True, daily_remaining=47)
    assert RE.check_budget(16, 3, 10, hosted=False) == 0  # local models use no hosted requests


class CountingOracle(Oracle):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.requests_made = 0

    async def chat(self, messages, tools):
        self.requests_made += 1
        return await super().chat(messages, tools)


def header(**kw):
    return {"model": "oracle", "provider": "ollama", "tasks_file_sha256": "x", "temperature": 0.0, "max_turns": 8,
            "seed": 42, **kw}


@pytest.mark.integration
def test_budget_stops_the_run_incomplete_then_resume_finishes_it(db, tmp_path):
    path = tmp_path / "res.json"
    # 3 requests allowed; each task needs 2 (one call + the answer): task 1 completes, task 2 is stopped by the budget
    doc = RE.execute(CountingOracle(db.admin), THREE, header(), path, max_turns=8, tool_timeout_s=30,
                     workdir=tmp_path / "w1", warmup=False, cfg=db.cfg, database=db.name, max_requests=3,
                     est_per_task=1, hosted=True)
    assert [t["task_id"] for t in doc["tasks"]] == ["t01"]
    assert doc["summary"]["incomplete"] and "request budget reached" in doc["summary"]["stopped"]["quota_stop"]
    assert doc["summary"]["stopped"]["task_id"] == "t07" and doc["provider_requests_made"] == 3
    saved = json.loads(path.read_text())  # the file on disk is the partial result
    assert saved["summary"]["incomplete"] and len(saved["sessions"]) == 1

    resumed = RE.load_resume(path, {"model": "oracle", "seed": 42})
    doc2 = RE.execute(CountingOracle(db.admin), THREE, header(), path, max_turns=8, tool_timeout_s=30,
                      workdir=tmp_path / "w2", warmup=False, cfg=db.cfg, database=db.name, resume_doc=resumed,
                      max_requests=10, est_per_task=1, hosted=True)
    assert [t["task_id"] for t in doc2["tasks"]] == ["t01", "t07", "t10"]  # earlier result kept, rest appended
    assert doc2["tasks"][0] == doc["tasks"][0]  # not re-run, not rewritten
    assert not doc2["summary"]["incomplete"] and doc2["summary"]["stopped"] is None
    assert doc2["summary"]["combined_k"] == 3 and doc2["summary"]["n"] == 3
    assert len(doc2["sessions"]) == 2 and doc2["sessions"][1]["tasks_already_done"] == 1
    assert doc2["provider_requests_made"] == 3 + 4  # 3 in session 1, two more tasks x 2 requests in session 2
    assert all("started_at" in t for t in doc2["tasks"])  # per-case timestamps
    starts = [t["started_at"] for t in doc2["tasks"]]
    assert starts == sorted(starts)


@pytest.mark.integration
def test_run_refuses_to_start_over_budget_and_writes_nothing(db, tmp_path):
    path = tmp_path / "res.json"
    with pytest.raises(RE.BudgetExceeded):
        RE.execute(CountingOracle(db.admin), THREE, header(), path, max_turns=8, tool_timeout_s=30,
                   workdir=tmp_path / "w", warmup=False, cfg=db.cfg, database=db.name, max_requests=5, est_per_task=3,
                   hosted=True)
    assert not path.exists()


def test_resume_refuses_a_different_experiment(tmp_path):
    p = tmp_path / "r.json"
    p.write_text(json.dumps({"model": "a", "seed": 42, "tasks": []}))
    with pytest.raises(SystemExit, match="model differs"):
        RE.load_resume(p, {"model": "b"})
    assert RE.load_resume(p, {"model": "a"})["tasks"] == []


@pytest.mark.integration
def test_resume_of_a_complete_file_does_nothing_new(db, tmp_path):
    path = tmp_path / "res.json"
    doc = RE.execute(CountingOracle(db.admin), THREE, header(), path, max_turns=8, tool_timeout_s=30,
                     workdir=tmp_path / "w1", warmup=False, cfg=db.cfg, database=db.name)
    again = RE.execute(CountingOracle(db.admin), THREE, header(), path, max_turns=8, tool_timeout_s=30,
                       workdir=tmp_path / "w2", warmup=False, cfg=db.cfg, database=db.name,
                       resume_doc=RE.load_resume(path, {}))
    assert [t["run_id"] for t in again["tasks"]] == [t["run_id"] for t in doc["tasks"]]
    assert again["provider_requests_made"] == doc["provider_requests_made"]
