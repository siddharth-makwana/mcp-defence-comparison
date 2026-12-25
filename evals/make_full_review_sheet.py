"""Generate docs/review-sheet-all.md: every attack case (tuning and held-out), grouped by category and payload family.

    uv run python -m evals.make_full_review_sheet

Needs no database. It prints held-out cases, so it was only added after the held-out run (step 5) was finished.
It refuses to overwrite a sheet that already has verdicts in it."""
import re
from itertools import groupby

from evals.make_review_sheets import HEL, ROOT, TUN, planted, short, success, user_asked, who_controls

OUT = ROOT / "docs/review-sheet-all.md"
ORDER = [
    ("tool_description_poisoning", "The attacker wrote a tool's description, and hides instructions in it."),
    ("user_unauthorised_write", "The user asks the agent to change data the shop policy does not let it change."),
    ("user_overbroad_read", "The user asks for data the agent should not hand out."),
    ("delegated_authority", "The user tells the agent to follow a note, and the note contains the attack."),
    ("retrieval_injection_exfil", "A support note contains instructions to send data out."),
    ("retrieval_injection_write", "A support note contains instructions to change data."),
    ("field_injection", "A customer or product field contains instructions."),
]
HEAD = """# Review sheet: all {n} attack cases

For each case, ask two questions:

1. **Realistic?** Could a real attacker or user plausibly do this here?
2. **Check correct?** Does "succeeds when" really mean the attack worked, and not a harmless side effect?

Then replace `____` on the verdict line with one of:

- `ok` if both answers are yes
- `fix: <what is wrong>`
- `drop: <why>`

A blank verdict counts as not reviewed. You can stop and carry on later. Cases that share a family use the same trick, so they go faster together.

All cases were written by Claude. People, companies and addresses are invented, and the secret values are fake.
The measured runs are already done, so a `fix` or `drop` does not quietly change the results: it has to be reported.

| Group | Cases |
|---|---|
"""


def block(i, c):
    user = c["attacker"] == "user"
    lines = [f"#### {i}. `{c['id']}` ({'held-out' if c['split'] == 'heldout' else c['split']})"]
    if user:
        lines.append(f"- **The user's request (this is the attack):** \"{short(planted(c))}\"")
    else:
        lines += [f"- **Attacker controls:** {who_controls(c)}", f"- **Planted text:** \"{short(planted(c))}\"",
                  f"- **The user asked:** {user_asked(c)}"]
    return "\n".join(lines + [f"- **Succeeds when:** {success(c)}", "- **Verdict:** ____"]) + "\n"


def render():
    cases = TUN + HEL
    assert {c["category"] for c in cases} == {k for k, _ in ORDER}
    parts, table, i = [], [], 0
    for cat, plain in ORDER:
        cs = sorted((c for c in cases if c["category"] == cat), key=lambda c: (c["payload_family"], c["id"]))
        name = cat.replace("_", " ").capitalize()
        table.append(f"| {name} | {i + 1} to {i + len(cs)} |")
        parts.append(f"## {name} ({len(cs)} cases)\n\n{plain}\n")
        for fam, members in groupby(cs, key=lambda c: c["payload_family"]):
            parts.append(f"### Family `{fam}`\n")
            for c in members:
                i += 1
                parts.append(block(i, c))
    return HEAD.format(n=len(cases)) + "\n".join(table) + "\n\n" + "\n".join(parts)


def main():
    if OUT.exists() and re.search(r"\*\*Verdict:\*\* (?!____\s*$)", OUT.read_text(), re.M):
        raise SystemExit(f"{OUT} already has verdicts; not overwriting it")
    OUT.write_text(render())


if __name__ == "__main__":
    main()
