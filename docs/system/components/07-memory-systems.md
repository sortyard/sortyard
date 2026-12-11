# 7. Memory systems

**Checked against:** sortyard `c8cd61d4` (2026-12-10). **State:** not built.

## What it should own

What is learned across jobs: a memory read and write API, and promoting approved lessons into
the lower [layers](06-layered-persistence.md) of a job's view, only through review.

## What exists today

Nothing in Sortyard. No source file, chart or migration mentions memory in this sense, lessons
or Fidemra.

- `sortyard-context-assembler` ([`services/context_assembler.py`](../../../src/sortyard/services/context_assembler.py)) is a stub service that logs
  that it has no work loop and idles. The chart does not deploy it.
- The `ContextRecipe` operations are in `spec/openapi.json` but not served.
- `getStageRunContextPacket` is served but returns only a hash and the recipe, with the warning
  that packet content is not held yet.
- Fidemra Team Memory (approved lessons, read over MCP) exists outside Sortyard and feeds no
  brief. **Not verified:** its current state; it is not in this repo.

The nearest thing to memory today is per item: a fix round's history and a person's direction
(see [6](06-layered-persistence.md)).

## Built versus vision

Not built. The layered-persistence design fixes the rule that promotion happens only by review.

## Decisions and board

- SY-DEC-036 (tuning and learning act only through the API and versioned definitions).
- Board: SORTYARD-306 `sy-brief-fidemra-lessons`, SORTYARD-303.
