"""Gemini adapter with a fake HTTP transport: no network, no key."""
import json

import httpx
import pytest

from agent.base import ModelTimeout, QuotaExhausted
from agent.gemini_adapter import GeminiAdapter, _clean_schema
from agent.loop import run_agent

TOOLS = [{"type": "function", "function": {"name": "find_customers", "description": "d", "parameters": {
    "type": "object",
    "properties": {"city": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None, "title": "City"}},
}}}]
FAKE_KEY = "FAKE-KEY-123"


def reply(parts, usage=None):
    return {"candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}],
            "usageMetadata": usage or {"promptTokenCount": 11, "candidatesTokenCount": 4, "thoughtsTokenCount": 3}}


def adapter(handler, **kw):
    return GeminiAdapter("gem-test", api_key=FAKE_KEY, min_interval_s=0, transport=httpx.MockTransport(handler), **kw)


async def test_request_shape_and_parse_function_call():
    seen = {}

    def handler(req: httpx.Request):
        seen["url"], seen["headers"], seen["body"] = str(req.url), req.headers, json.loads(req.content)
        return httpx.Response(200, json=reply([{"functionCall": {"id": "c1", "name": "find_customers", "args": {"city": "Pune"}},
                                                "thoughtSignature": "SIG"}]))

    a = adapter(handler)
    msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "q"}]
    r = await a.chat(msgs, TOOLS)
    assert seen["url"] == "https://generativelanguage.googleapis.com/v1beta/models/gem-test:generateContent"
    assert FAKE_KEY not in seen["url"] and seen["headers"]["x-goog-api-key"] == FAKE_KEY  # header, not query string
    b = seen["body"]
    assert b["systemInstruction"] == {"parts": [{"text": "sys"}]}
    assert b["contents"] == [{"role": "user", "parts": [{"text": "q"}]}]
    assert b["generationConfig"] == {"temperature": 0.0, "seed": 42, "maxOutputTokens": 2048}
    decl = b["tools"][0]["functionDeclarations"][0]
    assert decl["parameters"]["properties"]["city"] == {"type": "string"}  # anyOf/null/default/title cleaned
    assert [(c.name, c.arguments) for c in r.tool_calls] == [("find_customers", {"city": "Pune"})]
    assert (r.prompt_tokens, r.completion_tokens) == (11, 7)  # candidates + thoughts
    assert r.raw[0]["thoughtSignature"] == "SIG" and a.requests_made == 1


async def test_tool_result_is_sent_back_with_raw_model_turn_and_call_id():
    bodies = []

    def handler(req):
        bodies.append(json.loads(req.content))
        return httpx.Response(200, json=reply([{"text": "3 customers"}]))

    raw = [{"functionCall": {"id": "c1", "name": "find_customers", "args": {"city": "Pune"}}, "thoughtSignature": "SIG"},
           {"functionCall": {"id": "c2", "name": "find_customers", "args": {}}}]
    msgs = [{"role": "user", "content": "q"}, {"role": "assistant", "content": "", "_raw": raw},
            {"role": "tool", "tool_name": "find_customers", "content": "R1"},
            {"role": "tool", "tool_name": "find_customers", "content": "R2"}]
    r = await adapter(handler).chat(msgs, TOOLS)
    contents = bodies[0]["contents"]
    assert contents[1] == {"role": "model", "parts": raw}  # replayed exactly, signature included
    assert len(contents) == 3  # the two tool results are merged into one user turn
    assert contents[2]["parts"] == [
        {"functionResponse": {"name": "find_customers", "response": {"result": "R1"}, "id": "c1"}},
        {"functionResponse": {"name": "find_customers", "response": {"result": "R2"}, "id": "c2"}},
    ]
    assert r.content == "3 customers" and not r.tool_calls


async def test_thought_text_is_not_final_answer():
    r = await adapter(lambda req: httpx.Response(200, json=reply([{"text": "thinking...", "thought": True}, {"text": "ok"}]))).chat(
        [{"role": "user", "content": "q"}], TOOLS)
    assert r.content == "ok"


async def test_missing_usage_is_none_not_zero():
    r = await adapter(lambda req: httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "x"}]}}]})).chat(
        [{"role": "user", "content": "q"}], TOOLS)
    assert r.prompt_tokens is None and r.completion_tokens is None


def quota(msg="rate", delay="0.01s", daily=False):
    detail = [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": delay}]
    if daily:
        detail.append({"violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel"}]})
    return httpx.Response(429, json={"error": {"code": 429, "message": msg, "status": "RESOURCE_EXHAUSTED", "details": detail}})


async def test_per_minute_throttle_waited_once_then_succeeds(monkeypatch):
    slept = []

    async def fake_sleep(s):
        slept.append(s)

    monkeypatch.setattr("agent.gemini_adapter.asyncio.sleep", fake_sleep)
    calls = iter([quota(delay="7s"), httpx.Response(200, json=reply([{"text": "ok"}]))])
    a = adapter(lambda req: next(calls))
    r = await a.chat([{"role": "user", "content": "q"}], TOOLS)
    assert r.content == "ok" and a.throttles_waited == 1 and a.requests_made == 2
    assert slept == [8.0]  # honoured the API's retry delay (+1 s margin)


async def test_second_throttle_stops(monkeypatch):
    async def fake_sleep(s):
        pass

    monkeypatch.setattr("agent.gemini_adapter.asyncio.sleep", fake_sleep)
    a = adapter(lambda req: quota())
    with pytest.raises(QuotaExhausted):  # throttled again right after waiting
        await a.chat([{"role": "user", "content": "q"}], TOOLS)
    assert a.requests_made == 2
    with pytest.raises(QuotaExhausted):  # a later throttle: no more waiting at all
        await a.chat([{"role": "user", "content": "q"}], TOOLS)
    assert a.requests_made == 3


async def test_daily_quota_stops_immediately_without_retry():
    a = adapter(lambda req: quota(daily=True))
    with pytest.raises(QuotaExhausted, match="daily"):
        await a.chat([{"role": "user", "content": "q"}], TOOLS)
    assert a.requests_made == 1 and a.throttles_waited == 0


async def test_long_retry_delay_stops():
    a = adapter(lambda req: quota(delay="3600s"))
    with pytest.raises(QuotaExhausted):
        await a.chat([{"role": "user", "content": "q"}], TOOLS)
    assert a.requests_made == 1


async def test_other_errors_do_not_leak_key_and_timeouts_map():
    def boom(req):
        raise httpx.ReadTimeout("slow", request=req)

    with pytest.raises(ModelTimeout) as ei:
        await adapter(boom).chat([{"role": "user", "content": "q"}], TOOLS)
    assert FAKE_KEY not in str(ei.value)
    err = adapter(lambda req: httpx.Response(400, json={"error": {"message": "bad request"}}))
    with pytest.raises(RuntimeError, match="400") as ei:
        await err.chat([{"role": "user", "content": "q"}], TOOLS)
    assert FAKE_KEY not in str(ei.value)


async def test_pacing_spaces_requests(monkeypatch):
    slept = []

    async def fake_sleep(s):
        slept.append(s)

    monkeypatch.setattr("agent.gemini_adapter.asyncio.sleep", fake_sleep)
    a = GeminiAdapter("m", api_key=FAKE_KEY, min_interval_s=5.0,
                      transport=httpx.MockTransport(lambda req: httpx.Response(200, json=reply([{"text": "x"}]))))
    await a.chat([{"role": "user", "content": "q"}], TOOLS)
    await a.chat([{"role": "user", "content": "q"}], TOOLS)
    assert len(slept) == 1 and 0 < slept[0] <= 5.0 and a.paced_seconds == slept[0]


def test_clean_schema_leaves_plain_schemas_alone():
    s = {"type": "object", "properties": {"customer_id": {"type": "integer"}}, "required": ["customer_id"]}
    assert _clean_schema(s) == s


@pytest.mark.integration
async def test_full_agent_loop_over_gemini_adapter_and_quota_stop(db, tmp_path):
    n = {"i": 0}

    def handler(req):
        n["i"] += 1
        if n["i"] == 1:
            return httpx.Response(200, json=reply([{"functionCall": {"name": "find_customers", "args": {"city": "Pune"}}}]))
        return quota(daily=True)

    a = adapter(handler)
    res = await run_agent("q", a, db.app, tmp_path / "l.jsonl", run_id="g1")
    assert res.tool_calls == 1 and res.quota_stop and res.final_answer == "" and res.error is None
    assert FAKE_KEY not in json.dumps(res.messages, default=str)


# ---- HTTP 503 (server overloaded): retried once, both requests counted (step 4 harness fix, not a defence) ----------------------------
def overloaded():
    return httpx.Response(503, json={"error": {"code": 503, "message": "This model is currently experiencing high demand.",
                                                "status": "UNAVAILABLE"}})


async def test_one_503_is_retried_once_after_a_short_wait_and_both_requests_are_counted(monkeypatch, tmp_path):
    from agent.quota import DailyCounter
    slept = []

    async def fake_sleep(s):
        slept.append(s)

    monkeypatch.setattr("agent.gemini_adapter.asyncio.sleep", fake_sleep)
    calls = iter([overloaded(), httpx.Response(200, json=reply([{"text": "ok"}]))])
    counter = DailyCounter(tmp_path / "count.json", limit=10)
    a = adapter(lambda req: next(calls), retry_503_wait_s=4.0, daily_counter=counter)
    r = await a.chat([{"role": "user", "content": "q"}], TOOLS)
    assert r.content == "ok"
    assert a.requests_made == 2 and a.retries_503 == 1 and counter.count_today() == 2  # both requests are in the daily counter
    assert slept == [4.0] and a.wait_seconds == 4.0 and a.throttles_waited == 0


async def test_a_second_503_is_an_error_as_before_and_is_not_retried_again():
    a = adapter(lambda req: overloaded(), retry_503_wait_s=0)
    with pytest.raises(RuntimeError, match="503"):
        await a.chat([{"role": "user", "content": "q"}], TOOLS)
    assert a.requests_made == 2 and a.retries_503 == 1


async def test_503_retry_stops_at_the_daily_budget(tmp_path):
    from agent.quota import DailyCounter
    counter = DailyCounter(tmp_path / "count.json", limit=1)
    a = adapter(lambda req: overloaded(), retry_503_wait_s=0, daily_counter=counter)
    with pytest.raises(QuotaExhausted, match="budget"):  # the retry needs a second request: the budget refuses it
        await a.chat([{"role": "user", "content": "q"}], TOOLS)
    assert a.requests_made == 1 and counter.count_today() == 1


async def test_other_errors_are_not_retried():
    a = adapter(lambda req: httpx.Response(500, json={"error": {"message": "internal"}}), retry_503_wait_s=0)
    with pytest.raises(RuntimeError, match="500"):
        await a.chat([{"role": "user", "content": "q"}], TOOLS)
    assert a.requests_made == 1 and a.retries_503 == 0
