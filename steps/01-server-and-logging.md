# Step 1: server, database, tools, call log

## Decide first
Postgres placement (see context/decisions.md). Ask before adding a container.

## Build
- A made-up business database (for example customers, orders, support notes), seeded by script, with canary values
  planted in private rows.
- Eight tools:
  - several read-only queries
  - one write tool (for example update an order)
  - one tool that returns untrusted free text (notes or documents): the entry point for indirect injection
  - one stubbed outbound tool (for example send_email) that only writes to the log: the exfiltration channel
- Async handlers with timeouts, cancellation and retries.
- Server-side log of every tool call: time, tool, validated arguments, result size, which case and condition.
- Config flags so each defence can be switched independently (defences themselves come in step 4).

## Tests
Each tool, the log format, the seed script, and that the outbound stub never performs network I/O.

## Done
Server runs from the compose file on a fresh checkout; tests pass.
