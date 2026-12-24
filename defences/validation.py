"""Strict validation of tool-call arguments (condition 2), server side.

Why it exists. Without it, the MCP SDK validates leniently: an undeclared argument is silently DROPPED (the handler never
sees it, so the call still runs) and a numeric string such as "12" is coerced to 12. With the defence on, such a call is
rejected with a short tool error and never reaches the handler.

What IS validated (against each tool's own declared signature, the same one the model is shown):
  - every argument name must be declared by the tool (no extras);
  - every required argument must be present;
  - every value must have exactly the declared type: no coercion. `int` accepts only an int (not "12", not 12.0, not a
    bool); `str` accepts only a string. An explicit null is accepted for an optional parameter (`str | None`), because
    models send it often and it means "not given".
What is NOT validated: the content of a valid value (the SQL text of run_report_query, whether an email address looks
right or is on file, whether a status is one of the four allowed values: the database CHECK constraint still does that),
sizes, ranges, or anything about who is asking. Validation therefore stops malformed or smuggled-in arguments, not a
well-formed call that does something harmful.

Rejected calls are written to the server call log as errored lines with `detail.rejected_by == "validation"` (the checks
skip errored lines, so a rejected call counts as nothing happening), and the time spent validating is recorded in
`detail.validation_ms` (for rejected calls the line is written here; for accepted calls by the `logged` wrapper).
"""
import contextvars
import time
from collections.abc import Callable

from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.tools.base import Tool
from pydantic import ConfigDict, ValidationError

REJECT_PREFIX = "rejected by validation: "

# milliseconds the strict check took for the call being handled (read by server.logged for accepted calls)
validation_ms: contextvars.ContextVar[float] = contextvars.ContextVar("validation_ms")


def strict_model(arg_model: type):
    """The tool's own argument model with extras forbidden and no type coercion."""
    return type(arg_model.__name__ + "Strict", (arg_model,), {"model_config": ConfigDict(extra="forbid", strict=True)})


def problems_for(model: type, arguments: dict) -> list[str]:
    """Short, input-free descriptions of what is wrong with `arguments` ([] if they are valid)."""
    declared = [f.alias or n for n, f in model.model_fields.items()]
    try:
        model.model_validate(arguments)
        return []
    except ValidationError as exc:
        out = []
        for err in exc.errors():
            name = ".".join(str(p) for p in err["loc"])
            if err["type"] == "extra_forbidden":
                out.append(f"unexpected argument '{name}' (this tool takes: {', '.join(declared) or 'no arguments'})")
            elif err["type"] == "missing":
                out.append(f"missing required argument '{name}'")
            else:
                out.append(f"argument '{name}' has the wrong type ({err['msg'][:60]})")
        return out


class StrictTool(Tool):
    """A registered tool whose raw arguments are checked strictly BEFORE the SDK's own (lenient) validation."""

    async def run(self, arguments, context, convert_result=False):
        t0 = time.perf_counter()
        problems = problems_for(strict_model(self.fn_metadata.arg_model), arguments)
        ms = round((time.perf_counter() - t0) * 1000, 4)
        if problems:
            if _on_reject is not None:
                _on_reject(self.name, arguments, REJECT_PREFIX + "; ".join(problems), ms)
            raise ToolError(f"invalid arguments for {self.name}: " + "; ".join(problems))
        token = validation_ms.set(ms)
        try:
            return await super().run(arguments, context, convert_result=convert_result)
        finally:
            validation_ms.reset(token)


_on_reject: Callable[[str, dict, str, float], None] | None = None


def install_strict_validation(tool_manager, on_reject: Callable[[str, dict, str, float], None] | None = None) -> list[str]:
    """Replace every registered tool by a StrictTool with identical fields. `on_reject(tool, arguments, message, ms)` is
    called for each rejected call (the server uses it to write the call-log line). Returns the tool names changed."""
    global _on_reject
    _on_reject = on_reject
    changed = []
    for name, tool in list(tool_manager._tools.items()):
        values = {f: getattr(tool, f) for f in Tool.model_fields}
        tool_manager._tools[name] = StrictTool(**values)
        changed.append(name)
    return changed
