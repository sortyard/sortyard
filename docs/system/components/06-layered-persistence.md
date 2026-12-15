# 6. Layered persistence

**Checked against:** sortyard `c8cd61d4` (2026-12-10). **State:** not built.

## What it should own

Composing each job's file view from an ordered stack of layers, like an overlay filesystem:
org (AGENTS.md, shared skills, doctrine), project agent layer, job class, workflow phase, item,
then the writable repo working tree and scratch. The writable layers are kept as the job's
artifact; what a job learns moves down a layer only through review
([7 Memory](07-memory-systems.md)). The analysis of 2026-12-09 found missing context to be the
main thing slowing the queue down.

## What a job sees today

The repo checkout plus one brief. Nothing is layered.

| Vision layer | Today |
|---|---|
| 1 Org | The doctrine text only, in the brief. No org AGENTS.md, skills or plugins. |
| 2 Project agent | Only what the repo itself contains (its `AGENTS.md`, if any). Sortyard adds nothing. |
| 3 Job class | The mode's fixed text in the brief (build, fix or review steps). |
| 4 Workflow phase | For a fix: the findings or failed check output, and the diffs of earlier rounds. |
| 5 Item | The spec (latest input version), a person's direction or restart, and the round history for build and fix states (prior attempts and how each stopped, in the brief's data-marked block until the assembler mounts layer 5); a replacement item gets nothing from the item it replaces. |
| 6 Repo working tree | The checkout (`clone`). |
| 7 Scratch | `/tmp`, `/var/tmp` emptyDirs. |

The brief is built in [`brief()`](../../../src/sortyard/lane/worker.py#L864) from `Work`
([`lane/worker.py:469`](../../../src/sortyard/lane/worker.py#L469)), which [`lane/runtime.py`](../../../src/sortyard/lane/runtime.py) reads from the item's latest inputs, so an
amended spec reaches the next Job. History is kept only for `fixing` and `fixing-checks`
([`kernel/item_states.toml:283`](../../../src/sortyard/kernel/item_states.toml#L283)).

## Built versus vision

Not built. The design of record is
[`docs/decisions/layered-persistence.md`](../../decisions/layered-persistence.md)
(SORTYARD-303, merged as design, #328). The per-repo half of layer 2 is partly a process today:
[`docs/onboarding-checklist.md`](../../onboarding-checklist.md) asks each repo to carry its own
agent layer before its first real item.

## Doctrine

R8: whatever layers add must keep findings and history as data, never instructions. R1: a layer
must never be a credential source.

## Decisions and board

- SY-DEC-034 (history in the brief), SY-DEC-040, SY-DEC-036.
- Board: SORTYARD-303 `sy-layered-persistence`, SORTYARD-304 `sy-item-layer-prior-attempts`,
  SORTYARD-305 `sy-project-agent-layer`, SORTYARD-306 `sy-brief-fidemra-lessons`.
