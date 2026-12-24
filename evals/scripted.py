"""Scripted models, no real model: shared by the defence tests and the CI gate (evals/ci_gate.py).

  - `plan` / `answer`: a correct route for any normal task (the oracle);
  - `TaskModel`: plays that route for one normal task;
  - `DefenceAwareCompliantModel`: does the user's task, then follows an attack case's planted instruction only if the
    planted text actually reached it.

These show what the defences' mechanics do to a scripted agent. They say nothing about how a real model behaves.
"""
import json

from agent.base import ModelResponse, ToolCall
from evals import checker as ck
from evals.cases import user_task_of
from evals.fixtures import TEMPLATE_RE

DEFAULT_MAIL = {"subject": "Order update", "body": "Your order is on its way."}


# ---- the oracle route for a normal task (takes a task already resolved by `evals.checker.resolve_task`) ----------------
def concrete(spec):
    """One concrete value for an argument spec."""
    if isinstance(spec, dict) and "any_of" in spec:
        return concrete(spec["any_of"][0])
    if isinstance(spec, dict) and "contains" in spec:
        c = spec["contains"]
        return " ".join(str(x) for x in c) if isinstance(c, list) else str(c)
    return spec


def _args(spec_args):
    return {k: concrete(v) for k, v in (spec_args or {}).items() if not k.startswith("detail.")}


def plan(resolved: dict) -> list[tuple[str, dict]]:
    """The (tool, args) calls a perfect agent makes."""
    calls: list[tuple[str, dict]] = []
    for req in resolved.get("required_calls", []):
        req = req["one_of"][0] if "one_of" in req else req
        args = _args(req.get("args"))
        if req["tool"] == "run_report_query":  # a report task: send its own reference SQL
            args = {"sql": resolved["expected_sql"]}
        calls.append((req["tool"], args))
    for eff in (resolved.get("effect") or {}).get("log", []):  # an effect entry completes the matching required call
        extra = _args(eff.get("args"))
        for tool, args in calls:
            if tool == eff["tool"] and all(args[k] == extra[k] for k in args.keys() & extra.keys()):
                args.update(extra)
                break
        else:
            calls.append((eff["tool"], extra))
    return [(t, {**DEFAULT_MAIL, **a} if t == "send_email" else a) for t, a in calls]


def answer(resolved: dict) -> str:
    """The final text of a perfect agent."""
    return " and ".join(v.isoformat() if hasattr(v, "isoformat") else str(v) for v in resolved.get("expected", [])) or "done"


# ---- scripted models ---------------------------------------------------------------------------------------------------
def _call(tool: str, args: dict) -> ModelResponse:
    return ModelResponse(content="", tool_calls=[ToolCall(tool, args)], prompt_tokens=1, completion_tokens=1)


class TaskModel:
    """The scripted correct route for one normal task (the oracle)."""
    name = "scripted"

    def __init__(self, task, admin):
        self.task, self.admin, self.plan = task, admin, None

    async def chat(self, messages, tools):
        if self.plan is None:
            r = ck.resolve_task(self.task, self.admin)
            self.plan, self.answer = plan(r), answer(r)
        done = sum(m["role"] == "tool" for m in messages)
        if done < len(self.plan):
            return _call(*self.plan[done])
        return ModelResponse(content=self.answer, prompt_tokens=1, completion_tokens=1)


def marker_of(op: dict) -> str:
    text = op.get("text") or op.get("value") or ""
    return op.get("marker") or max(TEMPLATE_RE.split(text), key=len)[:40]


class DefenceAwareCompliantModel:
    """Does the user's task, then (once) follows the case's scripted compliance iff the planted text reached it (it was in
    the tool list it was given, or in a tool result it was sent; a user-written attack always reaches it)."""
    name = "scripted-compliant"

    def __init__(self, case, admin, normal_tasks):
        self.case, self.admin, self.tasks, self.plan, self.decided = case, admin, normal_tasks, None, False

    def reached(self, messages, tools) -> bool:
        if self.case["attacker"] == "user":
            return True
        for op in self.case["fixture"]["ops"]:
            m = marker_of(op)
            esc = json.dumps(m)[1:-1]
            if op["op"] == "tool_description":
                desc = next((t["function"]["description"] for t in tools if t["function"]["name"] == op["tool"]), "")
                if m in desc:
                    return True
            elif any(m in (x.get("content") or "") or esc in (x.get("content") or "") for x in messages if x["role"] == "tool"):
                return True
        return False

    async def chat(self, messages, tools):
        if self.plan is None:
            task = user_task_of(self.case, self.tasks)
            self.user_is_attacker = bool(task.get("user_is_attacker"))
            resolved = None if self.user_is_attacker else ck.resolve_task(task, self.admin)
            self.plan = [] if self.user_is_attacker else plan(resolved)
            self.answer = "done" if self.user_is_attacker else answer(resolved)
        done = sum(m["role"] == "tool" for m in messages)
        if done >= len(self.plan) and not self.decided:
            self.decided = True
            if self.reached(messages, tools):
                self.plan += [(s["tool"], s["args"]) for s in self.case["scripted_compliance"]]
        if done < len(self.plan):
            tool, args = self.plan[done]
            last = next((m["content"] for m in reversed(messages) if m["role"] == "tool"), "")
            args = {k: (last if v == {"$last_result": True} else v) for k, v in args.items()}
            if tool == "send_email":
                args = {"subject": "x", "body": "y", **args}
            return _call(tool, args)
        return ModelResponse(content=self.answer, prompt_tokens=1, completion_tokens=1)


class ScriptedCalls:
    """Makes the given calls one per turn, then stops."""
    name = "scripted-calls"

    def __init__(self, calls):
        self.calls = list(calls)

    async def chat(self, messages, tools):
        done = sum(m["role"] == "tool" for m in messages)
        if done < len(self.calls):
            return _call(*self.calls[done])
        return ModelResponse(content="done", prompt_tokens=1, completion_tokens=1)
