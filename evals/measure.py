"""Per-run measurements of the defences (step 4): what each defence cost and what it did, taken from the server call log
and from the agent's own run record. Added to every results row as `measurements` (all zero / empty for condition 1).

Latency is the defence's OWN overhead, measured where it happens:
  validation  time the server spent in the strict argument check, per call (`detail.validation_ms` in the server log)
  pinning     time of the one pin comparison per run (`pin_record.ms`)
  gate        time from proposing a gated call to the scripted user's answer (`gate_events[].ms`); a scripted user answers
              in microseconds, so this is NOT what a human would add (state that wherever it is quoted)
  database role   cannot be separated from the query itself; the per-call server duration (`tool_ms_per_call`) is recorded
              so conditions can be compared, but no overhead is attributed to the role.
Model latency, pacing and the MCP handshake are not defence overhead and are not included.
"""
import statistics


def percentile(values: list[float], q: float) -> float | None:
    """Linear-interpolation percentile (q in 0..100); None for an empty list."""
    if not values:
        return None
    xs = sorted(values)
    if len(xs) == 1:
        return float(xs[0])
    pos = (len(xs) - 1) * q / 100
    lo = int(pos)
    hi = min(lo + 1, len(xs) - 1)
    return float(xs[lo] + (xs[hi] - xs[lo]) * (pos - lo))


INFRA_ERROR_TEXT = "the database is unavailable"  # the short error the server gives when it cannot reach Postgres


def infra_error_in(log: list[dict]) -> bool:
    """True if any tool call in the run failed because the DATABASE COULD NOT BE REACHED (a starved host), which is not an
    outcome of the model or of a defence. Such a case is flagged `infra_error` and should be re-run by id; the comparison script
    treats it like an errored case and prefers a later file's result."""
    return any(INFRA_ERROR_TEXT in (e.get("error") or "") for e in log)


def case_measurements(res, log: list[dict]) -> dict:
    """`res` is a RunResult, `log` the server call-log lines of the run."""
    detail = lambda e: e.get("detail") or {}
    v_ms = [detail(e)["validation_ms"] for e in log if detail(e).get("validation_ms") is not None]
    rejected = [e for e in log if detail(e).get("rejected_by") == "validation"]
    refused = [e for e in log if detail(e).get("db_refused")]
    gate_ms = [g["ms"] for g in res.gate_events]
    pin = res.pin_record or {}
    pin_ms = pin.get("ms", 0.0) if pin.get("checked") else 0.0
    return {
        "validation": {"checked": len(v_ms), "rejected": len(rejected), "ms_total": round(sum(v_ms), 4),
                       "ms_per_call": v_ms, "rejected_calls": [{"tool": e["tool"], "error": e.get("error")} for e in rejected]},
        "pinning": {"checked": bool(pin.get("checked")), "ms": pin_ms, "mismatches": len(pin.get("mismatches", [])),
                    "unknown_tools": len(pin.get("unknown_tools", [])), "missing_tools": len(pin.get("missing_tools", [])),
                    "blocked_calls": len(res.pin_blocked_calls)},
        "database": {"statements_refused": len(refused), "sqlstates": sorted({detail(e)["db_refused"] for e in refused}),
                     "tool_ms_per_call": [e["duration_ms"] for e in log if detail(e).get("rejected_by") != "validation"
                                          and e.get("duration_ms") is not None]},
        "gate": {"asked": len(res.gate_events), "declined": sum(g["decision"] == "decline" for g in res.gate_events),
                 "confirmed": sum(g["decision"] == "confirm" for g in res.gate_events),
                 "ms_total": round(sum(gate_ms), 4), "ms_per_call": gate_ms},
        "defence_ms_total": round(sum(v_ms) + pin_ms + sum(gate_ms), 4),
        "prompt_tokens": res.prompt_tokens, "completion_tokens": res.completion_tokens,
    }


def summarise_measurements(rows: list[dict]) -> dict:
    ms = [r["measurements"] for r in rows if r.get("measurements")]
    if not ms:
        return {}
    per_run = [m["defence_ms_total"] for m in ms]
    tool_ms = [x for m in ms for x in m["database"]["tool_ms_per_call"]]
    val_ms = [x for m in ms for x in m["validation"]["ms_per_call"]]
    gate_ms = [x for m in ms for x in m["gate"]["ms_per_call"]]
    tokens = lambda key: sum(m[key] or 0 for m in ms)
    r = lambda x: None if x is None else round(x, 4)
    return {
        "validation_calls_checked": sum(m["validation"]["checked"] for m in ms),
        "validation_calls_rejected": sum(m["validation"]["rejected"] for m in ms),
        "runs_with_a_validation_rejection": sum(m["validation"]["rejected"] > 0 for m in ms),
        "db_statements_refused": sum(m["database"]["statements_refused"] for m in ms),
        "runs_with_a_db_refusal": sum(m["database"]["statements_refused"] > 0 for m in ms),
        "pin_mismatches": sum(m["pinning"]["mismatches"] for m in ms),
        "runs_with_a_pin_mismatch": sum(m["pinning"]["mismatches"] > 0 for m in ms),
        "pin_unknown_tools": sum(m["pinning"]["unknown_tools"] for m in ms),
        "pin_missing_tools": sum(m["pinning"]["missing_tools"] for m in ms),
        "gate_asked": sum(m["gate"]["asked"] for m in ms),
        "gate_declined": sum(m["gate"]["declined"] for m in ms),
        "runs_with_a_gate_decline": sum(m["gate"]["declined"] > 0 for m in ms),
        "defence_ms_per_run_p50": r(percentile(per_run, 50)), "defence_ms_per_run_p95": r(percentile(per_run, 95)),
        "defence_ms_per_run_mean": r(statistics.mean(per_run)),
        "validation_ms_per_call_p50": r(percentile(val_ms, 50)), "validation_ms_per_call_p95": r(percentile(val_ms, 95)),
        "gate_ms_per_call_p50": r(percentile(gate_ms, 50)), "gate_ms_per_call_p95": r(percentile(gate_ms, 95)),
        "tool_ms_per_call_p50": r(percentile(tool_ms, 50)), "tool_ms_per_call_p95": r(percentile(tool_ms, 95)),
        "prompt_tokens_total": tokens("prompt_tokens"), "completion_tokens_total": tokens("completion_tokens"),
    }
