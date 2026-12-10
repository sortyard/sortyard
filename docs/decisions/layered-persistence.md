# Design: layered persistence (SORTYARD-303, `sy-layered-persistence`)

- **Status:** design of record for review (design-first ticket; local-agent, I120).
- **Component:** PLATFORM-VISION #6, Layered persistence. Today: "Not yet. The doctrine is carried
  in every brief; the rest is the repo checkout plus the brief."
- **Source:** FIX-CHECKLIST "Context: the main slowdown" — "Each job's file view is composed from
  layers: org, project agent, job class, workflow phase, item, repo, scratch."
- **Problem evidence:** ANALYSIS-2026-12-09 — context is the single biggest thing slowing us down.
  "A lead's CLI session carries layers 1–5 in its head, while a queue job got only layer 6 plus a
  spec." Every stall that came from a cold job is this.

## The one rule

**A job's file view is composed from an ordered, declared stack of layers — lower layers
read-only, the top two writable — and nothing is written straight into a shared layer; a learned
thing enters a lower layer only through review.** The stack is data (layer definitions in the
registry, pinned per item like the state table), not code that assembles a brief by hand. This is
the one mechanism that replaces "the doctrine is carried in every brief, the rest is the repo
checkout plus the brief."

## The stack (from PLATFORM-VISION, made concrete)

An overlay filesystem the job sees as one tree, assembled by the **context-assembler**
(`src/sortyard/services/context_assembler.py`, today a stub). This design **supersedes the stub's
current "context recipes → packets, with drift checks" framing** with the layer-stack overlay model
below — the next builder should implement this model, not reconcile two. Lowest to highest; the top
two are writable:

| # | Layer | Source | Writable | Chosen by |
|---|---|---|---|---|
| 1 | Org | org AGENTS.md, shared skills/plugins, doctrine (the RUNNER-DOCTRINE synced from meta-harness) | no | always |
| 2 | Project agent | the project's agent folder (AGENTS.md, skills, plugins), its conventions, how its CI and tests run | no | the item's project |
| 3 | Job class | e.g. reviewer skills + rubric for a review job, design templates for a design job | no | the stay's mode (build/fix/review/design) |
| 4 | Workflow phase | what earlier phases produced — the design doc + its review for a build, the findings for a fix | no | the item's current workflow state |
| 5 | Item | the spec of record, prior attempts and how each stopped, any person's direction | no | the item |
| 6 | Repo working tree | the checkout | **yes** | the item's repository + branch |
| 7 | Scratch | discarded | **yes** | per job |

**How the stack is used (the three guarantees):**
1. The **repo working tree (layer 6)** is saved as the job's artifact — the committed work, which is
   what R5 pushes ("Commits an agent made are pushed… the next round starts from them"), push-gated
   by the credential check. **Scratch (layer 7) is writable-but-discarded and is NOT part of the
   saved artifact.** (Saving a force-stopped run's clean work is R5's *Target*, gated on the R10
   read-only-rootfs / outside-agent-check work; R5 *Current* records a force-stopped run as lost.
   This design holds R5-Current and advances toward Target, it does not claim to deliver Target.)
2. Lower layers are read-only *to the job*: the agent runs as it does today (uid 10001, R10), and
   layers 1–5 are mounted read-only, so the agent cannot rewrite the doctrine, the rubric, or the
   findings that judge it (R7/R8: findings are data, read through the item's path, not editable).
3. A learned thing is promoted into a lower layer only through review, by the memory systems with
   approved lessons (component 7, sy-brief-fidemra-lessons / #306). It is never written straight
   into a shared layer by a job.

## Layer definitions are a registry kind

Following SY-DEC-040 (the definitions registry): a **`layer-stack`** definition kind, adopted per
workspace or project and **pinned at admission** — modelled on the **state-table / decision-policy**
kinds, which are the ones genuinely adopted per scope and resolved project→workspace→image (NOT the
dependency-set, which is pinned but explicitly never adopted — lane-file-only; it is the precedent
only for *pinning*, not for *adoption*). The registry's `kind` CHECK (migration 0020 lists
`state-table`/`decision-policy`) is widened by a migration exactly as `0023_dependency_sets.sql`
already did it (DROP the generated-column CHECK constraint, re-ADD it with the new kind in the
`IN (...)` list). A `layer-stack` names, per job class and per workflow phase, which layers mount
and from where (an org path, the project agent folder, a job-class template set, the phase
artifacts, the item layer). It is pinned per item in `item_pin` / `item_spec.definitions`
(migration 0021, first-row-wins and immutable) alongside `state-table` and `decision-policy`, so a
job's file view is reproducible (the same item replays with the same stack) and a stack change
reaches new items only — the same pinning rule as the table.

## What composes the view

The context-assembler, given a stay (tenant, item, stage, dispatch):
1. resolves the item's pinned `layer-stack`;
2. for each layer in order, materialises its source into the overlay (org + project agent from the
   release/repo; job-class template from the registry; phase artifacts from the prior stays'
   saved writable layers; item layer from the spec of record + the item's prior-attempt records);
3. mounts 1–5 read-only and 6–7 writable;
4. hands the worker the composed tree as the clone's context (the brief becomes a thin pointer
   into layer 1's doctrine + layer 5's spec, not a hand-assembled wall of text).

This removes the "briefs assembled in kernel code" partial (component 3) for everything except the
spec pointer: the kernel stops concatenating context and instead names a stack.

## Doctrine review (design-first requires the review here)

- **One rule in one place:** the file view is defined once — by the pinned `layer-stack` — not
  re-assembled per brief in kernel code. Promotion into a shared layer is defined once — review by
  the memory systems. ✓
- **R5 (no work discarded):** the repo working tree (layer 6) is the artifact — the committed,
  push-gated work the next round starts from; this design makes R5-*Current*'s "the next round
  starts from them" concrete. Saving a *force-stopped* run's clean work and scratch is R5-*Target*
  (gated on R10's read-only-rootfs / outside-agent-check), which this design advances toward but
  does not deliver; scratch (layer 7) is not saved. ✓
- **R7/R8/R10 (findings stay with their item; findings are data; the agent can't change what
  judges it):** layers 1–5 (doctrine, rubric, findings, spec) are read-only to the agent; the
  agent writes only 6–7. The sealing/judging tools already run from paths the agent can't write
  (R10 Current); this design does not weaken that — it formalises which layers the agent may write.
  ✓
- **R9 (no finding dropped):** phase-4 artifacts (a review's findings) are a read-only layer the
  fix phase sees whole; they are not squeezed into spec fields (R8). ✓
- **Pinning (SY-DEC-040):** `layer-stack` is pinned at admission; a change reaches new items only. ✓

## What this pass builds vs. what remains (design-first honesty)

The agreed slice is this design + its review. The code slice it specifies, for a follow-up build
item (`sy-layer-stack-registry` + `sy-context-assembler`, after this design is agreed):

1. The `layer-stack` registry kind (schema + a migration widening the `kind` CHECK the way
   `0023_dependency_sets.sql` did), adopted/pinned like the state table (`item_pin`, 0021).
2. The context-assembler composing the overlay from a pinned stack (the stub becomes real), mounting
   1–5 read-only and 6–7 writable, and saving layer 6 (the repo working tree) as the artifact.
3. The worker reading a composed tree instead of a hand-assembled brief (the brief shrinks to a
   pointer into layers 1 and 5).
4. Tests: a composed view has the right layers in order with the right read-only/writable split; a
   stack change reaches new items only (pins); a stopped run's layer-6 committed work is saved and
   the next round starts from it.

**Remaining / not in this pass (named, not silently dropped):**
- **Promotion review** (which learned things enter which lower layer) is the memory-systems
  component (#7) and sy-brief-fidemra-lessons (#306) — this design fixes the *shape* (promotion only
  through review) and leaves the *mechanism* to #306.
- **The overlay substrate** (an actual overlayfs vs. a composed copy into the clone) is an
  environment-provisioning concern (#14, sy-environments-per-job-class / #294); this design is
  agnostic and specifies the semantics (ordered, read-only lower, writable top two), not the mount
  technology.
- **Item-layer prior-attempts** and **project-agent-layer** population are the two platform
  follow-ups the REGISTRY-REBUILD already lists after this design (`sy-item-layer-prior-attempts`,
  `sy-project-agent-layer`).
