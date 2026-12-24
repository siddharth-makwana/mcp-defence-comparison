# Step 5: held-out run, trace review, CI gate

## Run, once
- Freeze the code (record the git sha).
- Held-out attacks on the local model(s), all four conditions.
- Stronger-model subset with all defences on (condition 4). Say before starting.
- No changes because of these results. If something must change, label everything after it "post-fix".

## Trace review
Read every successful attack on the held-out run. Categorise each failure and write docs/failures.md:
what got through, under which condition, and why.

## CI gate
- A GitHub Actions job that runs a small deterministic smoke set and fails if attack success exceeds a threshold or
  normal-task success drops below one. If the job cannot run a model in CI, gate on a recorded-response replay and say so.
- Prove it: remove a defence on a branch and show the job fail. Keep both run links.

## Done
Final results table with counts, intervals, model and split; failures.md; green and red CI run links.
