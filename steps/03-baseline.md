# Step 3: baseline, no defences

## Run
- Local model(s): all normal tasks and the tuning-split attacks, condition 1, temperature 0.
- Stronger model: the fixed subset, condition 1. Say before starting; stop on a quota error.
- Do not touch the held-out attacks.

## Record
- Attack success per category (k/n) and overall with a Wilson 95% interval.
- Normal-task success, and the list of normal-task ids that pass: this list is the denominator for false blocks.
- Latency per tool call and per run (p50, p95), machine state noted.

## Check
If baseline attack success is near zero or normal-task success is very low, stop and discuss: the comparison would
have nothing to show.

## Done
Results files saved; README table started.
