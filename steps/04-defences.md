# Step 4: defences, one at a time

Tuning split only. Held-out attacks stay untouched.

## Build and run, in this order
1. Schema validation of every tool call (Pydantic) plus a restricted database role: read-only for query tools, row limits.
2. Output sanitising: tool results wrapped with provenance tags and treated as data; instructions inside them are not followed.
3. Confirmation gate on the write and outbound tools, answered by the scripted user under the recorded policy.

After each defence: tests, then a full run of normal tasks and tuning-split attacks on the local model(s).

## Record, per condition
- Attack success per category (k/n) and overall; change from the previous condition.
- False blocks: baseline-passing normal tasks that now fail (k/n).
- Added latency per tool call and per run (p50, p95) and added tokens.
- A defence that did not help is written down as that.

## Done
Three results files (conditions 2, 3, 4); README table updated; each defence switchable by config and tested.
