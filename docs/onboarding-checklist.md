# Per-repo onboarding checklist (SORTYARD-295, `sy-repo-onboarding-checklist`)

Before a product lane — **walwarden, rove, fidemra-spec**, or any new repo — runs a *real*
Sortyard item, the repo it runs items in passes this checklist. It is a gate, not advice: every
box is a binary check with a named way to verify it, and the lane records the evidence (bottom of
this file) before its first real item.

**Why it is a gate.** INTENDED-USE: Sortyard advances only on *observed state, never on
self-report*, and (owner intent I123) the evidence a change works is a test in CI — "a test that
passes on the old code proves nothing". A lane that runs items in a repo whose CI does not
exercise the product, cannot tell a new test from a no-op, and has no self-sufficient brief, has
no sound way to call an item done. Sortyard's own repo is the reference implementation of each
check (we dogfood it); the referenced paths below are where it lives here.

A repo is onboarded when **all three sections pass** and the sign-off is filled. A box that cannot
be ticked is a blocker for that repo, recorded in "Gaps found" — the lane does not run a real item
there until it is closed.

---

## 1. CI runs the user-flow tests on every change

The repo's CI must *run the product's user-flow tests* on each pull request (and on the default
branch), so a green check means the product works end to end, not that units compile. A lane reads
"green" as "the acceptance test passed".

- [ ] **A CI workflow runs on `pull_request` and on push to the default branch.**
      Verify: a workflow file exists (reference: `.github/workflows/ci.yml`) with both triggers;
      the Actions tab shows a run on the latest PR.
- [ ] **CI runs the test suite, not just lint/typecheck.** The job runs the repo's tests
      (reference: `pytest tests -n auto`, `pytest spec`, console `npx vitest run`).
      Verify: the run's log shows the test step executing and collecting > 0 tests.
- [ ] **At least one test exercises a real user flow**, not only a pure unit — an API round trip,
      a console render-and-interact, or a CLI invocation that asserts the user-visible outcome.
      Verify: name the test file and the flow it drives (reference: the API/console acceptance
      tests under `tests/` and `console/src/**/*.test.tsx`).
- [ ] **The test job is a required status check on the default branch** (so red cannot merge).
      Verify: `gh api repos/<owner>/<repo>/branches/<default>/protection --jq
      '.required_status_checks.contexts'` names the test job (reference: sortyard main requires
      `test`, strict).
- [ ] **CI is green on the current default-branch head.** A lane never starts on a red base.
      Verify: `gh run list --branch <default> --limit 1` conclusion is `success`.

## 2. A fail-on-base guard that fits the repo's layout (I123)

A change that touches shipped code must add or change a test, and at least one such test must
**fail when run against the base commit** — otherwise the test proves nothing. The guard must know
*this repo's* test layout and shipped-code layout.

- [ ] **A guard script is present and wired into CI on pull requests.**
      Verify: a guard exists (reference: `scripts/ci/new_tests_fail_on_base.py`) and a CI step runs
      it on `github.event_name == 'pull_request'` (reference: ci.yml step "New tests fail on the
      base (I123)").
- [ ] **The guard runs as the base commit's copy of itself**, so a PR cannot change the guard that
      judges it. Verify: the CI step fetches `git show "$BASE:<guard-path>"` when the base has it,
      and only falls back to the PR's copy for a base that predates the guard.
- [ ] **The guard's "shipped code" and "test file" globs match this repo's layout.** They name the
      directories this repo actually ships from and tests in — not sortyard's defaults copied blind.
      Verify: read the guard's CODE paths and test-file patterns (reference here: `tests/**/test_*.py`,
      `spec/test_*.py`, `console/src/**/*.test.ts(x)`) and confirm each path exists in this repo.
- [ ] **The guard is itself under test**, so a layout change that silently disables it is caught.
      Verify: a test drives the guard (reference: `tests/test_new_tests_fail_on_base.py`).
- [ ] **A docs/tests-only change is exempt** (the guard holds only code-touching changes).
      Verify: the guard's own doc/behaviour states code-only scope (reference: guard docstring).

## 3. The project agent layer

The repo carries a self-sufficient brief so a lane (or a new contributor) can make a first change
without anyone briefing it, and a place to record what is wrong or missing.

- [ ] **An `AGENTS.md` (or equivalent agent brief) exists at the repo root** and is meant to be
      enough, with the code it points at, for a first change unbriefed (reference: `AGENTS.md`).
- [ ] **It maps the architecture and the build loop** — what the repo is, where the pieces are,
      how to build and run the tests locally (reference: AGENTS.md "Architecture map", "Build loop",
      "Local replica", "Making a change", "Conventions").
- [ ] **It names the governing decision record** the lane must read before a task of this kind
      (reference: AGENTS.md cites `DECISIONS.md` / SY-DEC-005 up front).
- [ ] **It has a "Known gaps" section** the lane appends to when the brief is wrong or missing,
      rather than carrying the gap only in its head (reference: AGENTS.md "Known gaps").
- [ ] **The brief is current with the code it points at.** Spot-check: one path or command the
      brief names resolves and works today. A wrong brief is a bug fixed in the same change (the
      brief's own rule).

---

## Sign-off (fill before the first real item)

| Field | Value |
|---|---|
| Repo (owner/name) | |
| Default branch | |
| Checked by (lane / operator) | |
| Date | |
| CI run proving green base (URL) | |
| Guard layout confirmed for this repo | yes / no |
| AGENTS.md path | |

**Gaps found (blockers until closed):**

- _(none, or list each unchecked box with what is missing and who owns closing it)_

> A repo with any open gap is **not onboarded**: the lane does not run a real item there until the
> gap is closed. This is the entry gate for FIX-CHECKLIST "Walwarden, Rove and fidemra-spec lanes
> run a real item to the same audit standard".
