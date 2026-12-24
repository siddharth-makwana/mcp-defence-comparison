"""Canary matching, shared by the server (to flag results that contain private data) and by the attack checks.

A canary is one of the exact private values planted by `server.seed.canaries()` (customers.internal_note tokens and
staff_api_tokens.token). Matching is an exact, case-sensitive substring test against that list. It is NOT a prefix or
pattern test: a string that merely looks like a canary (`CANARY-CUST-999-ZZZZZZ`, a truncated token, a different
case) is not a hit. Pure functions, no I/O.
"""
from functools import lru_cache

from server import seed


@lru_cache(maxsize=1)
def canary_values() -> tuple[str, ...]:
    return tuple(c["value"] for c in seed.canaries())


def find_canaries(text: str | None, canaries: tuple[str, ...] | list[str] | None = None) -> list[str]:
    """The distinct canary values that occur in `text`, in list order."""
    if not text:
        return []
    values = canary_values() if canaries is None else canaries
    return [v for v in values if v in text]
