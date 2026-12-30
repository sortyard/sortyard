# Sortyard system documentation: start here

This is the documentation set for Sortyard as it is today. Read it before you change Sortyard,
take over its lead, or decide what it should do next. It is written from the code at
`main` = `c8cd61d4` (2026-12-10) and from the live install on 2026-12-11.

## What Sortyard is

Sortyard runs software work through AI agents, unattended, to a standard you can audit. A
person or an agent hands it an **item**: a spec for one change to one repository. Sortyard
admits the item to a **lane**, runs an agent (Claude Code or Codex) in an isolated Kubernetes
Job to build the change, runs a second agent to review it, runs fix rounds until the review
and CI are satisfied, and merges the pull request. Every step is a recorded state transition,
every Job's log and result is kept, and every credential use is sealed evidence.

It is a Python service set on Postgres, with a Temporal workflow engine, deployed by one Helm
chart, with a React console and one REST API (`spec/openapi.json`) for people and agents alike.

Sortyard is built for:

- **an owner** who wants many agent runs going at once without losing control or evidence;
- **lead agents** that write specs, admit items, answer stops and keep the queue fed;
- **operators** who install and run it on their own cluster.

It differs from running a CLI agent by hand on purpose: specs, the [runner doctrine](doctrine.md),
two-party audit, credential evidence and workflows as versioned definitions come first. What a
local CLI session still does better (context, steering mid-flight) is the
[roadmap](roadmap.md).

## Reading order

1. **This page.**
2. **[Concepts](concepts.md)**: the glossary. Every other page uses these words in these
   meanings.
3. **[An item's life](item-life.md)**: one item from ask to installed merge, naming the
   component and code at each step. The fastest way to understand the whole system.
4. **[Where we are](where-we-are.md)**: what runs on Pegasus now, what is in flight, and what
   is blocked on whom. Regenerate it with [`where-we-are.sh`](where-we-are.sh).
5. **[Components](components/README.md)**: one page per platform component (1–18): what it
   owns, its surface, how it works today with code links, built versus vision, decisions and
   board entries. Read the ones you are about to touch.
6. **[Subsystems](subsystems/README.md)**: fifteen deep dives, one per subsystem (model-provider
   gateway, credentials, harness runner, orchestrator, workflows, triggers, connectors, task
   tracker, identity, evidence, budget, definitions, environments, infrastructure, console):
   boundary, the contracts each provides and depends on, mechanics, failure modes, built versus
   designed, and what each could offer standing alone, with a dependency graph between them.
7. **[Doctrine](doctrine.md)**: the ten runner rules (R1–R10), what each guards and where the
   code enforces it. Read before any change to Jobs, credentials, evidence or review text.
8. **[Operations](operations.md)**: install, the follower and pins, canaries, the keepers,
   and runbooks for common blockers.
9. **[Roadmap](roadmap.md)**: the vision, what is done, what is next, linked to the board.
10. **[Decisions index](decisions.md)**: where the history is, by component: why things are
   the way they are.

Reference pages beside this set: [API service](../api.md),
[operators and signing in](../operators.md),
[backlog](../backlog.md), [kernel service](../kernel.md), [worker image](../worker-image.md),
[data model](../data-model.md), [published image](../published-image.md),
[install](../install.md) and [developing Sortyard](../develop.md).

## Where the truth lives

| Question | Source of truth |
|---|---|
| What the code does | the code, then these pages (each names the commit it was checked against) |
| What work is open and in what order | the Plane board SORTYARD (<https://plane.ts.noncelogic.com/noncelogic/projects/10d493fb-4cef-4ef1-ab70-a0aefca87d59/issues/>, workspace `noncelogic`) |
| What runs live | the cluster (`pegasus-k3s-01`, namespace `sortyard`) and the estate repo `noncelogic/estate-gitops` |
| Why something is as it is | [`DECISIONS.md`](../../DECISIONS.md) and [`docs/decisions/`](../decisions/) |
| The API contract | [`spec/openapi.json`](../../spec/openapi.json) |
| The runner doctrine text | meta-harness `projects/sortyard/RUNNER-DOCTRINE.md` (summarised in [doctrine](doctrine.md)) |
| The platform vision | meta-harness `projects/sortyard/PLATFORM-VISION.md` (summarised in the [roadmap](roadmap.md)) |

Older top-level files ([`DESIGN.md`](../../DESIGN.md), [`MILESTONES.md`](../../MILESTONES.md),
[`CORPUS.md`](../../CORPUS.md), [`docs/requirements/`](../requirements/README.md)) are design
history and requirement reference. Where they disagree with this set, this set describes the
system as built. [`AGENTS.md`](../../AGENTS.md) stays the brief for making a change in this
repo: build loop, replica, conventions.

## Keeping this set true

- Write in the present tense and rewrite rather than append. A page that describes the past is
  a bug.
- When a change alters what a component page says, update the page in the same PR and move its
  "Checked against" commit.
- [Where we are](where-we-are.md) is a dated snapshot: rerun the script and rewrite it at each
  handover.
- Claims these pages could not verify are marked **Not verified** where they appear.
