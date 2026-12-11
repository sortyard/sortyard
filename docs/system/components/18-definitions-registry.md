# 18. Definitions registry

**Checked against:** sortyard `c8cd61d4` (2026-12-10). **State:** partial.

## What it owns

Versioned, pinned definitions the system runs by, with adoption, checks, history and pins. In
the vision it holds workflows, harness parameters, doctrine, layers and environments, with
rollout and rollback.

## Surface

- **Kinds** ([`definitions.py`](../../../src/sortyard/definitions.py)): `state-table` and `decision-policy`. `dependency-set` is pinned
  but always the lane file's; adopting one is refused.
- **API** ([`api/definitions.py`](../../../src/sortyard/api/definitions.py)): `getEffectiveDefinition`, `getDefaultDefinition`,
  `listDefinitionVersions`, `getDefinitionVersion` (admin, operator, viewer);
  `adoptDefinitionVersion`, `checkDefinition` (admin, operator). Console: Settings › Workflows.
- **Tables:** `workflow` (append-only versions, per workspace or project;
  [`charts/sortyard/migrations/0020_definitions.sql`](../../../charts/sortyard/migrations/0020_definitions.sql)), `item_pin` (write-once;
  [`charts/sortyard/migrations/0021_item_definitions.sql`](../../../charts/sortyard/migrations/0021_item_definitions.sql)).
- **Events:** each adoption writes an audit entry and a ledger event (transition `adopt`).
- **Config:** `SORTYARD_ADOPT_LEVEL` (chart `definitions.adoptLevel`).

## How it works today

- **Resolve:** the project's latest version, else the workspace's, else the image's built-in
  file. A version with `follow = "default"` tracks the built-in.
- **Adopt:** the text is checked first: it must load; the guarded states (checking, reviewing,
  fixing) keep their owners; its rules level must be one the code reads (8 or 9); and together
  with its paired definition, no person-owned state may have a cause nobody can answer
  (`nobody-to-answer`). Adoptions are serialized; an identical repeat adopts once.
- **Pin:** at admission the effective versions are pinned to the item. A stored version that no
  longer passes today's checks makes admission refuse the item (422).
- **Doctrine is not a definition.** It is a chart value (`kernel.worker.doctrine`) set by the
  estate install from a pinned meta-harness commit ([Doctrine](../doctrine.md#how-the-text-reaches-the-agents)).

## Built versus vision

Built for the two workflow kinds. Not built:

- harness parameters, environments, layers, views and job definitions as registry kinds
  (SORTYARD-334, 294, 303, 338);
- doctrine as a versioned definition;
- rollout and rollback beyond adopting a new version or following the default;
- **the system cannot ship changes to itself as a merge**: a chart or worker change still needs
  an install through the estate follower, and a worker change needs a new estate image
  (SORTYARD-293, 291).

**Not verified:** whether any deployment has adopted a non-default version.

## Decisions and board

- SY-DEC-040 (the job is the primitive; state machines and job graphs as adopted definitions),
  SY-DEC-043, SY-DEC-036.
- Board: SORTYARD-334 `sy-job-definitions-triggers`, SORTYARD-338 `sy-user-views`,
  SORTYARD-294, SORTYARD-293.
