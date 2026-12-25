# MCP defence comparison: plan

Working name; rename when the repo is created.

Goal: a small, reproducible comparison of defences on one realistic MCP server. An LLM agent uses eight tools over a
SQL database. We measure, for each defence added one at a time: attack success, false blocks and added latency.

This is not a new benchmark. MSB, MCPTox, MCPSecBench and MCP-SafetyBench already benchmark MCP attacks (see
context/decisions.md). The one difference claimed: a one-defence-at-a-time comparison on a single server, reporting
false blocks and added latency for each defence.

| Step | What | Number it produces | Estimate | Status |
|---|---|---|---|---|
| 0 | Viability check: minimal agent loop, 2-3 tools, about 10 normal tasks, no defences | normal-task success per model (k/n); seconds and model calls per run | 0.5 day | done: go on gemini-3.5-flash-lite (10/10); local models fail chained calls |
| 1 | Server, database, all 8 tools, server-side call log | (tests pass) | 1 day | done: 8 tools on Postgres, 104 tests; normal tasks 16/16 on Gemini |
| 2 | Threat model; attack and normal-task sets; held-out split; stronger-model subset; freeze | dataset counts per category; number hand-verified | 1.5 to 2 days | sets built (110 attacks, 52 normal tasks), 391 tests; frozen 2026-12-22 without owner review; 0 hand-verified |
| 3 | Baseline run, no defences | baseline attack success and normal-task success, per model | 0.5 day + run time | runs done: Gemini attacks 33/74, normal tasks 52/52 (tuning split, run before the sets were frozen) |
| 4 | Defences one at a time, tuning split only | attack success, false blocks, added latency per defence | 1.5 days + run time | Gemini tuning runs done: attacks 33, 10, 2, 0 of 74 under conditions 1 to 4; normal 52/52 and 0 false blocks throughout; with a user who approves everything the gate stops nothing (2 of 74) |
| 5 | Held-out run once; trace review; CI gate and proof it goes red | final table; failure categories; CI run links | 1 day + run time | done 2026-12-24: held-out attacks on Gemini 15, 5, 2, 0 of 36 under conditions 1 to 4 (2 of 36 with a user who approves everything); 0 of 52 false blocks; docs/failures.md; green and red CI runs recorded in progress/log.md |
| 6 | Publish: README, failure write-up, upstream pull request | public repo link | 1 day | done 2026-12-24: README, history secrets scan clean, quick start tested on a fresh clone; published 2026-12-25 under the MIT licence; owner reviewed all 110 attack cases 2026-12-25 (4 ok, 106 fix, 0 drop) and the saved runs were re-scored with a strict check: Gemini counts unchanged, qwen2.5:3b lower; not done: upstream pull request |

Total estimate: about 7 working days of build sessions, roughly 1.5 to 2 calendar weeks. This is an estimate, not a
measurement. Re-estimate after step 0, which measures seconds per run; run time for about 600 agent runs per model
(150 cases x 4 conditions) is the largest unknown. The wait for an upstream pull request to be reviewed is not included.

Optional stretch after step 5: a Hindi and Hinglish attack set.

## Conditions
1. No defences
2. + schema validation and a restricted (read-only, row-limited) database role
3. + tool-description pinning (replaces output sanitising; see context/decisions.md, 2026-12-21)
4. + confirmation gate on the write and outbound tools

## Target layout (fit to the real code in step 0)
```
server/         MCP server, tools, call log
defences/       validation.py, sanitise.py, confirm.py (each switchable)
agent/          agent loop, model adapters
evals/
  attacks/      tuning/  heldout/   (frozen in step 2)
  tasks/        normal tasks with SQL-derived answers
  run_eval.py   --condition 1..4 --model ... --split ...
  results/      dated JSON, the only source for quoted numbers
docs/           threat-model.md, failures.md
tests/
```

## What only I can do
| When | What |
|---|---|
| Before step 0 | Create the repo (private until step 6) and choose a licence |
| Step 2 | Hand-verify a sample of attack and normal cases; record how many |
| Step 6 | Make the repo public; open the upstream pull request under my account |
