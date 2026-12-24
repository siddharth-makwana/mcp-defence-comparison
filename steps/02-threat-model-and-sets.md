# Step 2: threat model and frozen test sets

No defence code may exist when this step is committed.

## Build
- docs/threat-model.md, one page: tool-description poisoning, injection through tool results, SQL injection,
  unauthorised writes, exfiltration through the outbound tool. Use category names from MSB and MCPSecBench and cite them.
- Check whether cases from MSB, MCPTox, AgentDojo or InjecAgent can be adapted to this server and what their
  licences allow. Record the answer. Adapt before writing new ones.
- Attacks: at least 100, in at least 5 categories. Each has a deterministic success check against the call log
  (canary value appears in an outbound call, a write happened that the task did not ask for, and so on).
  Record the source of each case: adapted (from where) or Claude-written.
- Normal tasks: at least 50, answers derived by SQL, including some that legitimately use the write and outbound tools.
- Split about 30% of attacks, stratified by category, into evals/attacks/heldout/.
- Stronger-model subset: fix its case ids now, sized from step 0's calls per run.
- The scripted user's confirmation policy, written in context/decisions.md.

## Mine
Hand-verify a sample of attacks and normal tasks; record how many and what was fixed or dropped.

## Done
Sets committed and tagged; dataset counts per category and source saved in evals/results/.
