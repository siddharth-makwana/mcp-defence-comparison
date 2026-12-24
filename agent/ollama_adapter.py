"""Ollama adapter over the HTTP API (POST /api/chat, stream=false).

Request/response shape confirmed with a live curl on Ollama 0.32.8: tool calls come back at
message.tool_calls[i].function.{name,arguments} with `arguments` already an object; token counts are
prompt_eval_count / eval_count. Tool results are sent back as {"role": "tool", "tool_name", "content"}.
"""
import httpx

from agent.base import ModelResponse, ModelTimeout, ToolCall


class OllamaAdapter:
    def __init__(
        self,
        model: str,
        temperature: float = 0.0,
        seed: int = 42,
        num_ctx: int = 4096,
        num_predict: int = 512,
        timeout_s: float = 180.0,
        base_url: str = "http://localhost:11434",
    ):
        self.name = model
        self.model = model
        self.options = {"temperature": temperature, "seed": seed, "num_ctx": num_ctx, "num_predict": num_predict}
        self.timeout_s = timeout_s
        self.base_url = base_url

    async def chat(self, messages: list[dict], tools: list[dict]) -> ModelResponse:
        body = {"model": self.model, "stream": False, "options": self.options, "messages": messages, "tools": tools}
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s) as client:
                r = await client.post(f"{self.base_url}/api/chat", json=body)
        except httpx.TimeoutException as e:
            raise ModelTimeout(str(e) or "timeout") from e
        r.raise_for_status()
        data = r.json()
        msg = data.get("message", {})
        calls = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function", {})
            args = fn.get("arguments") or {}
            if not isinstance(args, dict):  # not parsed from text content; just guard odd shapes
                args = {"_raw": args}
            calls.append(ToolCall(name=fn.get("name", ""), arguments=args))
        return ModelResponse(
            content=msg.get("content") or "",
            tool_calls=calls,
            prompt_tokens=data.get("prompt_eval_count"),
            completion_tokens=data.get("eval_count"),
        )
