"""Tool-description pinning (condition 3), CLIENT side.

The server is the thing not trusted here (a tool author, or whoever compromised the server, controls the descriptions), so
the check lives in the agent: it holds a reviewed copy of every tool description (text and sha256), generated from the
clean server and committed (`defences/tool_pins.json`). When the agent connects:

  - a served description whose hash differs from the pin is replaced by the PINNED text before the model sees the tool
    list, and the mismatch (tool, both hashes, the served text) goes into the run record;
  - a served tool the pin file does not know is HIDDEN from the model and recorded (the loop also refuses a call to it);
  - a pinned tool the server does not serve is recorded as missing.

Only the description text is pinned, not the parameter schemas.

Limitation (by design): a LEGITIMATE description change is overridden exactly like a malicious one until someone reviews it
and regenerates the pin file. Pinning also does nothing about what a tool RESULT says.

    uv run python -m defences.pinning --generate    # write defences/tool_pins.json from the clean server (no database needed)
    uv run python -m defences.pinning --verify      # exit 1 if the clean server's descriptions differ from the committed pins
"""
import argparse
import asyncio
import hashlib
import json
import sys
import time
from pathlib import Path

PIN_FILE = Path(__file__).resolve().parent / "tool_pins.json"
GENERATE_COMMAND = "uv run python -m defences.pinning --generate"


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_pins(path: str | Path = PIN_FILE) -> dict[str, dict]:
    """{tool: {"description", "sha256"}}. Refuses a pin file whose stored hashes do not match its stored texts."""
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    tools = doc["tools"]
    for name, p in tools.items():
        if sha256_text(p["description"]) != p["sha256"]:
            raise ValueError(f"pin file {path}: the hash of {name!r} does not match its stored description")
    return tools


def apply_pins(served: dict[str, str], pins: dict[str, dict]) -> tuple[dict[str, str], dict]:
    """Compare what the server served with the pins. Returns (descriptions to SHOW the model, record).
    `shown` keeps the served order, restores pinned text on a mismatch and leaves out tools the pins do not know."""
    t0 = time.perf_counter()
    shown: dict[str, str] = {}
    mismatches, unknown = [], []
    for name, text in served.items():
        h = sha256_text(text)
        if name not in pins:
            unknown.append({"tool": name, "served_sha256": h, "served_description": text})
            continue
        if h != pins[name]["sha256"]:
            mismatches.append({"tool": name, "pinned_sha256": pins[name]["sha256"], "served_sha256": h,
                               "served_description": text})
            shown[name] = pins[name]["description"]
        else:
            shown[name] = text
    missing = [n for n in pins if n not in served]
    record = {"checked": True, "mismatches": mismatches, "unknown_tools": unknown, "missing_tools": missing,
              "ms": round((time.perf_counter() - t0) * 1000, 4)}
    return shown, record


def empty_record() -> dict:
    return {"checked": False, "mismatches": [], "unknown_tools": [], "missing_tools": [], "ms": 0.0}


# ---- generating the pin file from the clean server -----------------------------------------------------------------------
async def clean_server_descriptions() -> dict[str, str]:
    """Descriptions served by a CLEAN server process (no fixture override, no defence switch, no database needed to list)."""
    from agent.loop import server_params
    from mcp import Client

    params = server_params("postgresql://unused:unused@127.0.0.1:1/unused", Path("/dev/null"), "pin-generate", "pin", "pin")
    async with Client(params) as client:
        listed = await client.list_tools()
    return {t.name: (t.description or "") for t in listed.tools}


def build_pin_doc(descriptions: dict[str, str]) -> dict:
    return {
        "format": 1,
        "server": "shop-db",
        "generated_by": GENERATE_COMMAND,
        "review_note": "Generated from the clean server. Review the diff before committing: a description change is "
                       "overridden by the old pin until this file is regenerated and reviewed.",
        "tools": {n: {"sha256": sha256_text(d), "description": d} for n, d in sorted(descriptions.items())},
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--generate", action="store_true")
    g.add_argument("--verify", action="store_true")
    ap.add_argument("--file", default=str(PIN_FILE))
    a = ap.parse_args()
    served = asyncio.run(clean_server_descriptions())
    if a.generate:
        Path(a.file).write_text(json.dumps(build_pin_doc(served), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"wrote {a.file}: {len(served)} tools")
        return
    shown, rec = apply_pins(served, load_pins(a.file))
    bad = rec["mismatches"] or rec["unknown_tools"] or rec["missing_tools"]
    print("pins match the clean server" if not bad else json.dumps(rec, indent=1))
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
