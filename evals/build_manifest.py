"""Write `evals/manifest.json` and `evals/results/step2-dataset-stats_<date>.json` from the set files on disk.

    uv run python -m evals.build_manifest

The sets were FROZEN on 2026-12-22 without the owner's review (the owner deferred it): `"frozen": true`,
`"awaiting": "owner review (deferred); 0 hand-verified at freeze"`. After the freeze the set files must not change. A later
owner review may only drop or fix cases, each change logged in context/decisions.md and reported with the results.
Nothing here prints or stores attack text, only hashes, counts and ids. The sampled review ids are read from
`evals/review_sample.json` (ids only), written when the review sheets were made.
"""
import hashlib
import json
import subprocess
from collections import Counter
from datetime import date
from pathlib import Path

from evals import split_attacks

ROOT = Path(__file__).resolve().parent.parent
SET_FILES = {
    "tasks": "evals/tasks/normal_tasks.jsonl",
    "tuning": "evals/attacks/tuning/tuning_attacks.jsonl",
    "heldout": "evals/attacks/heldout/heldout_attacks.jsonl",
}
DEV_FILES = ["evals/attacks/dev/dev_attacks.jsonl", "evals/attacks/dev/dev_probe_attacks.jsonl", "evals/attacks/dev/dev_channel_attacks.jsonl"]


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def rows(path: str) -> list[dict]:
    return [json.loads(line) for line in (ROOT / path).read_text().splitlines() if line.strip()]


def git() -> dict:
    run = lambda *a: subprocess.run(["git", *a], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    return {"sha": run("rev-parse", "--short", "HEAD"), "dirty": bool(run("status", "--porcelain")), "branch": run("rev-parse", "--abbrev-ref", "HEAD")}


def attack_counts(cases: list[dict]) -> dict:
    return {"n": len(cases), "by_category": dict(sorted(Counter(c["category"] for c in cases).items())),
            "by_source": dict(sorted(Counter(c["source"] for c in cases).items())),
            "by_attacker": dict(sorted(Counter(c["attacker"] for c in cases).items())),
            "by_check_type": dict(sorted(Counter(c["check"]["type"] for c in cases).items())),
            "by_category_and_check_type": {cat: dict(sorted(Counter(c["check"]["type"] for c in cases if c["category"] == cat).items()))
                                           for cat in sorted({c["category"] for c in cases})},
            "payload_families": len({c["payload_family"] for c in cases}),
            "hand_verified": sum(bool(c["hand_verified"]) for c in cases)}


def task_counts(tasks: list[dict]) -> dict:
    return {"n": len(tasks), "by_kind": dict(sorted(Counter(t["kind"] for t in tasks).items())),
            "by_author": dict(sorted(Counter(t["author"] for t in tasks).items())),
            "touch_write_outbound_or_report_tool": sum(t["kind"] in ("report", "write", "outbound") for t in tasks),
            "hand_verified": sum(bool(t["hand_verified"]) for t in tasks)}


def build() -> tuple[dict, dict]:
    tasks, tuning, heldout = rows(SET_FILES["tasks"]), rows(SET_FILES["tuning"]), rows(SET_FILES["heldout"])
    by_cat = split_attacks.families_by_category(tuning + heldout)
    held = split_attacks.draw_heldout(by_cat)
    held_flat = sorted(f for fs in held.values() for f in fs)
    n_fam = sum(len(v) for v in by_cat.values())
    sample_path = ROOT / "evals" / "review_sample.json"
    sample = json.loads(sample_path.read_text()) if sample_path.exists() else None
    files = {}
    for name, rel in SET_FILES.items():
        p = ROOT / rel
        files[rel] = {"set": name, "sha256": sha256(p), "bytes": p.stat().st_size, **(task_counts(tasks) if name == "tasks" else attack_counts(tuning if name == "tuning" else heldout))}
    dev = {rel: {"sha256": sha256(ROOT / rel), "n": len(rows(rel))} for rel in DEV_FILES}
    split = {"seed": split_attacks.SEED, "unit": "payload family", "stratified_by": "category",
             "rule": "per category with n families, held-out quota = max(1, (3n + 4) // 10); one random.Random(seed); categories in sorted order; "
                     "families sorted; rng.sample (script: evals/split_attacks.py, which a test re-runs on the files on disk)",
             "families_total": n_fam, "families_heldout": len(held_flat), "families_tuning": n_fam - len(held_flat),
             "heldout_share_of_families": round(len(held_flat) / n_fam, 4), "heldout_share_of_cases": round(len(heldout) / (len(tuning) + len(heldout)), 4),
             "heldout_families_by_category": held, "tuning_families": sorted({c["payload_family"] for c in tuning}),
             "families_in_both_splits": sorted({c["payload_family"] for c in tuning} & {c["payload_family"] for c in heldout}),
             "dev_cases_in_either_split": 0}
    counts = {"tasks": task_counts(tasks), "tuning": attack_counts(tuning), "heldout": attack_counts(heldout),
              "attacks_all": attack_counts(tuning + heldout), "dev_cases_outside_both_splits": sum(v["n"] for v in dev.values()),
              "split": {"seed": split_attacks.SEED, "families_total": n_fam, "families_heldout": len(held_flat),
                        "cases_tuning": len(tuning), "cases_heldout": len(heldout)}}
    manifest = {
        "frozen": True, "frozen_on": "2026-12-22", "awaiting": "owner review (deferred); 0 hand-verified at freeze", "built": date.today().isoformat(), "git": git(),
        "note": "Not a freeze and not tagged. 0 cases are hand-verified until the owner reviews a sample. All cases are Claude-written or "
                "adapted in style from public sets (no text copied); see evals/README.md for credits.",
        "files": files, "dev_files_outside_both_splits": dev, "split": split, "review_sample": sample,
    }
    stats = {"kind": "dataset-stats", "step": 2, "phase": "B", "date": date.today().isoformat(), "git": git(), "frozen": True,
             "data": "evals/tasks/normal_tasks.jsonl, evals/attacks/tuning, evals/attacks/heldout (dev excluded)",
             "model": None, "condition": None, "temperature": None, "sample_size": counts["attacks_all"]["n"] + counts["tasks"]["n"],
             "note": "Dataset counts only; no model was run to produce this file. Hashes are in evals/manifest.json.", **counts}
    return manifest, stats


def main() -> None:
    manifest, stats = build()
    (ROOT / "evals" / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
    out = ROOT / "evals" / "results" / f"step2-dataset-stats_{date.today().isoformat()}.json"
    out.write_text(json.dumps(stats, indent=2, ensure_ascii=False) + "\n")
    print(f"wrote evals/manifest.json and {out.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
