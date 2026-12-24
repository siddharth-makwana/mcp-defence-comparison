"""Model adapter interface. Add a new provider by implementing `ModelAdapter.chat`."""
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class ToolCall:
    name: str
    arguments: dict[str, Any]


@dataclass
class ModelResponse:
    content: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    prompt_tokens: int | None = None  # None = provider did not report it
    completion_tokens: int | None = None
    raw: Any = None  # provider-specific content to replay on the next turn (e.g. Gemini thought signatures)


class ModelTimeout(Exception):
    """The model call exceeded its time limit."""


class QuotaExhausted(Exception):
    """A provider quota/rate limit stopped the run (daily quota, or a second throttle). Never retried further."""


class ModelAdapter(Protocol):
    name: str

    async def chat(self, messages: list[dict], tools: list[dict]) -> ModelResponse:
        """`messages` are Ollama-style dicts (role/content/tool_calls/tool_name); `tools` are
        {"type": "function", "function": {name, description, parameters}} dicts."""
        ...
