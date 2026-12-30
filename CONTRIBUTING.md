# Contributing to Sortyard

Sortyard runs its own backlog. A contribution is an item like any other: a spec for one change
to one repository, built, reviewed and merged behind the same gate. This file is how you get a
change in.

## Run it first

`replica/replica.sh up` boots the whole system on a throwaway kind cluster and drives items to
merged against a fake GitHub, in about five minutes. `replica/replica.sh down` removes it. You
need Docker, kind, kubectl, Helm 3 and curl (versions in [`AGENTS.md`](AGENTS.md#local-replica)). Run it before you
change anything, so you know what working looks like.

## Where to start

Read [`AGENTS.md`](AGENTS.md). It is the repo brief: the architecture map, the build loop, the
conventions, and the known gaps. It is written to be enough, with the code it points at, to make
a first change without anyone briefing you. If something there is wrong or missing, that is a
bug: fix it in the same change, or file it.

## The merge gate

One CI job, `test`, is the only required check on `main`, strict (a pull request must be up to
date with `main` before it merges). Every check runs in that one job, so it is proven on the
pull request before merge. Red never merges. Keep `.github/workflows/ci.yml` to that one job; a
slow suite goes in `slow.yml`.

**Every change to shipped code must add or change a test that fails on the base.** A test that
passes on the old code proves nothing. The rule is enforced by
[`scripts/ci/new_tests_fail_on_base.py`](scripts/ci/new_tests_fail_on_base.py), run from the
base commit's copy of itself: when your change touches shipped code, at least one test file you
add or change, run against the base, must fail there. A change that touches no shipped code
(docs or tests alone) is not held to it. Write the failing test first, then make it pass; see
[`AGENTS.md`](AGENTS.md#making-a-change) for the worked example.

## How work flows

Work is written down, ranked and admitted in Sortyard itself. An item carries a spec (an outcome
and acceptance tests) and runs through a lane from admitted to merged. You do not need the live
tracker to contribute: open an issue or a pull request against `sortyard/sortyard` and the usual
GitHub flow applies. The project's own backlog is how the maintainer sequences platform work; a
good issue or proposal can become a backlog item.

To pick up a `good first issue`: comment on it to say you are taking it, open a pull request that
links back to the issue, and keep the change to that one item. One task per change. Leave
unrelated cleanups for their own change.

## Writing standard

Docs are held to the same plain-prose standard as the code they describe:

- Problem first. Say what a thing is for before how it works.
- Plain words. No filler, no marketing superlatives, no contrast-reversal padding.
- Present tense. A doc that describes the past is a bug; rewrite rather than append.
- Grounded. State what the code does, and name the commit a page was checked against. Mark a
  claim you could not verify as **Not verified**.
- Update the docs your change makes wrong in the same change: `README.md`, `docs/`, `AGENTS.md`, and the
  chart's `values.yaml` comments. Tests hold parts of them.

## Before you open a pull request

Run the build loop in [`AGENTS.md`](AGENTS.md#build-loop): codegen check, lint, strict typecheck,
tests. The pull request template lists what to include.

## Licence

By contributing you agree your contribution is licensed under the Apache License, Version 2.0,
the same as the project (see [`LICENSE`](LICENSE)).
