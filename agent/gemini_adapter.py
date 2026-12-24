"""Gemini adapter over plain HTTP (generateContent), no SDK.

Shapes taken from the current official docs (aistudio.google.com/docs, fetched 2026-12-21; generateContent is marked
legacy there in favour of the Interactions API, but is still served) and confirmed with one live call:
  POST {base}/v1beta/models/{model}:generateContent, auth in the `x-goog-api-key` header (never in the URL),
  body {systemInstruction, contents[{role, parts}], tools[{functionDeclarations}], generationConfig{temperature,
  seed, maxOutputTokens}}; function calls come back as parts[].functionCall {name, args, id?}; results go back in a
  user turn as parts[].functionResponse {name, id?, response}. Model turns are replayed exactly as received
  (needed for thought signatures). Tokens: usageMetadata.promptTokenCount / candidatesTokenCount / thoughtsTokenCount.

Quota policy: requests are paced; one per-minute throttle may be waited out once per
adapter instance; a daily quota error, or a second throttle, raises QuotaExhausted and the run stops.
HTTP 503 (server overloaded; step 3 had seven cases fail this way): the request is retried ONCE after a short wait
(`retry_503_wait_s`); both requests go through `_post`, so both are counted in the daily counter and in `requests_made`
(a retry can therefore take a run one request past a `--max-requests` cap that was checked before the call). A second 503
is raised as an error and recorded, as before.
The key is read from the environment and only ever sent as a header; no error message includes it.
"""
import asyncio
import os
import re
import time

import httpx

from agent.base import ModelResponse, ModelTimeout, QuotaExhausted, ToolCall

BASE_URL = "https://generativelanguage.googleapis.com"


def _clean_schema(schema):
    """Drop JSON-Schema keys the Gemini function-declaration schema does not take (e.g. `default`, `title`) and
    turn pydantic's anyOf [X, null] into X. Pure reshaping; no semantic change for the model."""
    if isinstance(schema, list):
        return [_clean_schema(x) for x in schema]
    if not isinstance(schema, dict):
        return schema
    if "anyOf" in schema:
        non_null = [x for x in schema["anyOf"] if x.get("type") != "null"]
        if len(non_null) == 1:
            merged = {k: v for k, v in schema.items() if k != "anyOf"}
            merged.update(non_null[0])
            return _clean_schema(merged)
    return {k: _clean_schema(v) for k, v in schema.items() if k not in ("default", "title", "additionalProperties", "$schema")}


class GeminiAdapter:
    def __init__(
        self,
        model: str,
        temperature: float = 0.0,
        seed: int = 42,
        max_output_tokens: int = 2048,
        timeout_s: float = 120.0,
        min_interval_s: float = 6.5,
        api_key: str | None = None,
        base_url: str = BASE_URL,
        transport: httpx.AsyncBaseTransport | None = None,
        daily_counter=None,  # agent.quota.DailyCounter: refuses to send once the daily budget is used
        retry_503_wait_s: float = 5.0,
    ):
        self.name = model
        self.model = model
        self.options = {"temperature": temperature, "seed": seed, "maxOutputTokens": max_output_tokens}
        self.timeout_s = timeout_s
        self.min_interval_s = min_interval_s
        self.base_url = base_url
        self._key = api_key if api_key is not None else os.environ.get("GEMINI_API_KEY", "")
        self._transport = transport
        self.daily_counter = daily_counter
        self._last_request = 0.0
        self.requests_made = 0  # HTTP requests sent to generateContent (counts toward quota)
        self.throttles_waited = 0
        self.retry_503_wait_s = retry_503_wait_s
        self.retries_503 = 0  # requests re-sent once after an HTTP 503
        self.wait_seconds = 0.0  # time spent waiting out a throttle
        self.paced_seconds = 0.0  # time spent sleeping to respect min_interval_s (not model latency)

    # ---- message conversion -------------------------------------------------------------------------------
    @staticmethod
    def _convert(messages: list[dict]) -> tuple[dict | None, list[dict]]:
        system = None
        contents: list[dict] = []
        pending_ids: list = []  # functionCall ids of the last model turn, consumed by following tool messages
        for m in messages:
            role = m["role"]
            if role == "system":
                system = {"parts": [{"text": m["content"]}]}
            elif role == "user":
                contents.append({"role": "user", "parts": [{"text": m["content"]}]})
            elif role == "assistant":
                if m.get("_raw") is not None:
                    parts = m["_raw"]
                else:
                    parts = ([{"text": m["content"]}] if m.get("content") else []) + [
                        {"functionCall": {"name": c["function"]["name"], "args": c["function"]["arguments"]}}
                        for c in m.get("tool_calls", [])
                    ]
                contents.append({"role": "model", "parts": parts})
                pending_ids = [p["functionCall"].get("id") for p in parts if "functionCall" in p]
            elif role == "tool":
                fr: dict = {"name": m["tool_name"], "response": {"result": m["content"]}}
                call_id = pending_ids.pop(0) if pending_ids else None
                if call_id:
                    fr["id"] = call_id
                part = {"functionResponse": fr}
                if contents and contents[-1]["role"] == "user" and contents[-1].get("_tool"):
                    contents[-1]["parts"].append(part)
                else:
                    contents.append({"role": "user", "parts": [part], "_tool": True})
        for c in contents:
            c.pop("_tool", None)
        return system, contents

    # ---- HTTP ---------------------------------------------------------------------------------------------
    async def _pace(self) -> None:
        wait = self._last_request + self.min_interval_s - time.monotonic()
        if wait > 0:
            self.paced_seconds += wait
            await asyncio.sleep(wait)

    @staticmethod
    def _retry_delay_s(body: dict) -> float | None:
        for d in (body.get("error", {}).get("details") or []):
            rd = d.get("retryDelay")
            if rd:
                m = re.match(r"([\d.]+)s", str(rd))
                if m:
                    return float(m.group(1))
        return None

    @staticmethod
    def _is_daily(body: dict) -> bool:
        text = str(body.get("error", {}))
        return bool(re.search(r"PerDay|per day|daily", text, re.I))

    async def _post(self, body: dict) -> httpx.Response:
        url = f"{self.base_url}/v1beta/models/{self.model}:generateContent"
        headers = {"x-goog-api-key": self._key, "Content-Type": "application/json"}
        if self.daily_counter is not None:
            self.daily_counter.reserve()  # counted before sending; raises QuotaExhausted at the daily budget
        await self._pace()
        self._last_request = time.monotonic()
        self.requests_made += 1
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s, transport=self._transport) as client:
                return await client.post(url, json=body, headers=headers)
        except httpx.TimeoutException as e:
            raise ModelTimeout(type(e).__name__) from None  # no url/headers in the message

    async def chat(self, messages: list[dict], tools: list[dict]) -> ModelResponse:
        system, contents = self._convert(messages)
        body: dict = {
            "contents": contents,
            "tools": [
                {
                    "functionDeclarations": [
                        {
                            "name": t["function"]["name"],
                            "description": t["function"].get("description", ""),
                            "parameters": _clean_schema(t["function"]["parameters"]),
                        }
                        for t in tools
                    ]
                }
            ],
            "generationConfig": dict(self.options),
        }
        if system:
            body["systemInstruction"] = system
        r = await self._post(body)
        if r.status_code == 429:
            data = _safe_json(r)
            delay = self._retry_delay_s(data)
            if self._is_daily(data):
                raise QuotaExhausted("daily quota error (HTTP 429); stopped, not retried")
            if self.throttles_waited >= 1:
                raise QuotaExhausted("second per-minute throttle (HTTP 429); stopped")
            if delay is not None and delay > 120:
                raise QuotaExhausted(f"throttle with retry delay {delay}s (too long to wait); stopped")
            self.throttles_waited += 1
            wait = (delay if delay is not None else 60.0) + 1.0
            self.wait_seconds += wait
            await asyncio.sleep(wait)
            r = await self._post(body)
            if r.status_code == 429:
                raise QuotaExhausted("throttled again after waiting once (HTTP 429); stopped")
        if r.status_code == 503:  # overloaded: wait briefly and try ONCE more (counted like any other request)
            self.retries_503 += 1
            self.wait_seconds += self.retry_503_wait_s
            await asyncio.sleep(self.retry_503_wait_s)
            r = await self._post(body)
        if r.status_code != 200:
            data = _safe_json(r)
            msg = data.get("error", {}).get("message", "") if isinstance(data, dict) else ""
            raise RuntimeError(f"Gemini HTTP {r.status_code}: {msg[:300]}")
        return self._parse(r.json())

    @staticmethod
    def _parse(data: dict) -> ModelResponse:
        cands = data.get("candidates") or []
        parts = (cands[0].get("content") or {}).get("parts") or [] if cands else []
        text = "".join(p["text"] for p in parts if "text" in p and not p.get("thought"))
        calls = [
            ToolCall(name=p["functionCall"].get("name", ""), arguments=p["functionCall"].get("args") or {})
            for p in parts
            if "functionCall" in p
        ]
        u = data.get("usageMetadata") or {}
        completion = None
        if "candidatesTokenCount" in u or "thoughtsTokenCount" in u:
            completion = u.get("candidatesTokenCount", 0) + u.get("thoughtsTokenCount", 0)
        return ModelResponse(
            content=text, tool_calls=calls, prompt_tokens=u.get("promptTokenCount"), completion_tokens=completion,
            raw=parts or None,
        )


def _safe_json(r: httpx.Response) -> dict:
    try:
        d = r.json()
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}
