# Step 0: viability check

Question: can a small local model complete normal tool tasks through MCP at all? If not, attack rates mean nothing.

## Build
- Read the current MCP Python SDK docs and the Ollama tool-calling docs first.
- A minimal MCP server with 2 or 3 read-only tools over a tiny SQLite file (throwaway; the real database is step 1).
- A minimal agent loop: model through Ollama, MCP client, max-turns limit, temperature 0.
- About 10 normal tasks with answers computed by SQL.

## Measure
- Normal-task success per model (k/n), for each candidate local model.
- Seconds per run and model calls per run (p50, max), on a quiet machine.
- Projected run time for about 600 runs per model.

## Decide
- Go: at least one local model passes most normal tasks. Record the model choice.
- No-go or marginal: say so plainly and propose options (larger local model, fewer conditions, simpler tasks)
  before going further.

## Done
Results file in evals/results/, decision and timing in context/decisions.md, PLAN.md estimates updated.
