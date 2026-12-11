# 16. Evals and tuning

**Checked against:** sortyard `c8cd61d4` (2026-12-10). **State:** data only.

## What it should own

The tuning loop: compare versions of a parameter per job class on outcomes, then promote the
better one as a new definition version.

## What exists today

- **Data:** each Job's harness facts (provider, model, effort, limits) and agent stats (tokens,
  turns, tool calls, per-command-class calls, seconds and failures) are kept in `trace_job` and
  exported on trace spans ([4](04-synthetics.md)). Item timelines are in the ledger.
- **The way a tuned value would ship exists:** adopting a new definition version through the API
  ([18](18-definitions-registry.md)) is audited and pinned per item, so outcomes can be
  attributed to the version an item ran under.
- **No runtime:** `sortyard-eval-runner` ([`services/eval_runner.py`](../../../src/sortyard/services/eval_runner.py)) is a stub that idles; no
  chart template deploys it. The eval schemas (`spec/eval.schema.json`,
  `spec/eval-run.schema.json`) and nine eval operations are in the spec, none served, and there
  are no eval runtime tables in use (the first migration created `eval` and `eval_run`,
  [`0001_domain_and_ledger.sql:252`](../../../charts/sortyard/migrations/0001_domain_and_ledger.sql#L252),
  but nothing writes them).
- **One measured change so far** was done by hand:
  [`red-run-policy.md`](../../decisions/red-run-policy.md) (SORTYARD-315, #336) counted red runs
  per command class to decide the fixer's whole-suite policy.

## Built versus vision

Matches the vision's "data only": no experiments, no promotion. SY-DEC-036 puts tuning outside
the runtime, acting only through the API and versioned definitions; in-runtime self-tuning is
ruled out.

## Decisions and board

- SY-DEC-036, SY-DEC-029, SY-DEC-040.
- Board: SORTYARD-331 `sy-eval-runner`, SORTYARD-332 `sy-tuning-promotion`, SORTYARD-316
  `sy-baseline-actions-compare`, SORTYARD-314 `sy-lane-hour-rate`.
