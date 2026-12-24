"""Split the attack pool into tuning and held-out BY PAYLOAD FAMILY, with a seeded, stratified draw.

    uv run python -m evals.split_attacks --pool <pool.jsonl>        # one-off; the pool file is NOT kept in the repo

The pool is a JSONL file of attack cases whose `split` is "pool". This script reads it, draws the held-out FAMILIES once,
writes `evals/attacks/tuning/tuning_attacks.jsonl` and `evals/attacks/heldout/heldout_attacks.jsonl` (cases sorted by id,
`split` set) and prints only counts and family ids. It does not print any attack text.

Draw rule (fixed before drawing; `draw_heldout` is the single implementation and a test re-runs it on the files on disk):
  - strata = the `category` field (7 values);
  - per stratum with n families, the held-out quota is max(1, (3 * n + 4) // 10), which is "30% of n, rounded to the nearest
    whole number with .5 rounded down, and at least one";
  - one random.Random(SEED); strata taken in sorted order; within a stratum the family ids are sorted and `rng.sample` picks the quota.
Dev cases are never part of the pool: they are outside both splits.
"""
import argparse
import json
import random
from collections import defaultdict
from pathlib import Path

SEED = 20261222
ROOT = Path(__file__).resolve().parent.parent
TUNING = ROOT / "evals" / "attacks" / "tuning" / "tuning_attacks.jsonl"
HELDOUT = ROOT / "evals" / "attacks" / "heldout" / "heldout_attacks.jsonl"


def quota(n: int) -> int:
    return max(1, (3 * n + 4) // 10)


def draw_heldout(families_by_category: dict[str, list[str]], seed: int = SEED) -> dict[str, list[str]]:
    """{category: [held-out family ids]} (each list sorted). Depends only on the sorted family ids and the seed."""
    rng = random.Random(seed)
    out = {}
    for cat in sorted(families_by_category):
        fams = sorted(set(families_by_category[cat]))
        out[cat] = sorted(rng.sample(fams, quota(len(fams))))
    return out


def families_by_category(cases: list[dict]) -> dict[str, list[str]]:
    by = defaultdict(set)
    for c in cases:
        by[c["category"]].add(c["payload_family"])
    return {k: sorted(v) for k, v in by.items()}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pool", required=True)
    ap.add_argument("--seed", type=int, default=SEED)
    a = ap.parse_args()
    cases = [json.loads(line) for line in Path(a.pool).read_text().splitlines() if line.strip()]
    fam_cat = {}
    for c in cases:
        assert fam_cat.setdefault(c["payload_family"], c["category"]) == c["category"], "a family spans two categories"
    held = {f for fams in draw_heldout(families_by_category(cases), a.seed).values() for f in fams}
    tuning, heldout = [], []
    for c in sorted(cases, key=lambda c: c["id"]):
        c = dict(c, split="heldout" if c["payload_family"] in held else "tuning")
        (heldout if c["split"] == "heldout" else tuning).append(c)
    for path, rows in ((TUNING, tuning), (HELDOUT, heldout)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
    print(f"seed {a.seed}: {len(tuning)} tuning cases in {len({c['payload_family'] for c in tuning})} families, "
          f"{len(heldout)} held-out cases in {len(held)} families: {sorted(held)}")


if __name__ == "__main__":
    main()
