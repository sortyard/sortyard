# Analysis: red runs per command class, and the fixer's whole-suite run (SORTYARD-315, `sy-fix-red-run-policy`)

- **Status:** measurement/analysis of record for review (local-agent, I120). This is a
  MEASUREMENT deliverable, not a code change: it reports what the data shows and recommends a
  policy for the fix brief's test step. No brief, worker or table change is made by this pass.
- **Component:** PLATFORM-VISION #4 Synthetics ("per-command-class time and failures") and #16
  Evals (the Harness² tuning loop: change a parameter per job class only on a measured outcome).
- **Source:** FIX-CHECKLIST line 63 (Measurement) — "Red runs per command class across about 10
  fixes, to decide whether the fixer still runs the whole suite."
- **Problem evidence:** ANALYSIS-2026-12-09 §4 "What actually slows us down", the "Fix time by
  command class" table and the line "Whether dropping the fixer's whole-suite run pays off waits
  on red-run counts from about 10 fixes; the failure counts are now recorded." The lead's run
  ledger `~/sortyard-lead/STATUS.md` (12-08 21:46 ET through 12-09, the command-class and
  failure-count install) carries the per-fix numbers.

## What "the fixer runs the whole suite" means in the code

The fix brief is assembled in `src/sortyard/lane/worker.py`. A `fixing` (or `fixing-checks`)
stage is told `FIX_STEPS`, whose step 2 is `LOCAL_TESTS`:

> "run the project's tests here (never a deployed environment; … docker is not available). That
> is your own practice, not the evidence."

and separately (the `else` branch of `brief`, lines ~1080-1086, for every non-review mode):

> "Before committing, run the steps of the repository's CI workflow (.github/workflows) that
> your work can affect, starting with its install step; commit only when they pass …"

So "the fixer runs the whole suite" is **the agent's own practice**, invited by the brief, not a
gate the kernel enforces. The real evidence of a fix is the repository's CI on the pull request
(owner intent I123; `ACCEPTANCE`, `PUSH` in the same file). The question this ticket asks is
narrow and real: the brief currently nudges the fixer to run the project's whole test suite once
per round as "practice"; is that run earning its cost, or should the brief tell the fixer to run
only the affected command class / changed-area tests and leave the full suite to CI?

"Trim the suite" therefore means **a brief-text change** (`LOCAL_TESTS` / `FIX_STEPS` wording),
reachable as one worker rebuild under the I123 flow — not a change to any gate. CI stays the
evidence either way, so trimming never removes a gate; it only removes a local practice run.

## The data found, with provenance per number

All numbers below come from `~/sortyard-lead/STATUS.md` on the lead host (the live run ledger,
ET-stamped). The per-class instrumentation history matters for reading them:

- **Command class on the progress line** (`tool Bash pytest-all`, per-class calls and seconds)
  was built, reviewed, merged and installed on 12-08 evening: estate-gitops#285 merged
  02:02:20Z, Helm rev 142 at 02:15:25Z, worker `d99efb04` (STATUS 9:15 PM ET line). Verified
  working on the real path 9:31 PM ET (sy-api-runs / sy-api-throughput fix dispatch 6 logging
  `tool Bash git` / `tool Bash other`).
- **Per-class failure counts** (`cmd_<class>_failed`, the thing this ticket needs) were a
  *separate, later* build: sortyard#298 (STATS `cmd_<class>_failed`) + estate-gitops#288 (counts
  Bash `tool_result` `is_error`), both merged ~03:19Z, worker `2606c8b4` INSTALLED at Helm rev
  147 (STATUS 11:05 PM / 11:17 PM ET lines). **This instrument landed at the very end of the
  recorded window.**

### Per-class fix *time* (seconds), 3 fixes — the data that exists

STATUS "9:46 PM ET Per-class seconds, first 3 fixes after the command-class install", worker
`d99efb04`, dispatch 6 of each item. Format `calls / seconds`:

| fix | agent s | pytest_all | pytest_files | build | lint | git | other | Bash s | not-Bash |
|---|---|---|---|---|---|---|---|---|---|
| sy-api-runs | 402 | 1 / 270 | 3 / 15 | 1 / 15 | 1 / 8 | 2 / 0 | 11 / 2 | 310 | 92 |
| sy-api-throughput | 608 | 1 / 314 | 6 / 58 | – | 1 / 9 | 4 / 0 | 23 / 30 | 411 | 197 |
| sy-api-pickup-preview | 622 | 1 / 0 | 5 / 93 | 1 / 15 | 5 / 2 | 4 / 3 | 35 / 17 | 130 | 492 |
| **total** | **1632** | **3 / 584 (36%)** | **14 / 166 (10%)** | 30 | 19 | 3 | 49 | **851 (52%)** | **781 (48%)** |

Provenance: STATUS.md line 690-695 (the table is copied verbatim; percentages are the ledger's).

Two more fixes carry a partial `pytest_all` figure in the same session:

- **sy-console-view-throughput** (fix dispatch 6, worker `d99efb04`): "pytest_all 1 call 196 s;
  pytest_files 4 calls 13 s; build 2 calls 60 s; other 27 calls 48 s; 500 s total" — STATUS
  10:56 PM ET line.
- **sy-console-view-pickup** (fix dispatch 8, worker `2606c8b4`): "54 s, git 1 call, other 7
  calls, all with cmd_*_failed 0" — STATUS 11:05 PM ET line. **No `pytest_all` call at all** this
  round, and it is the one and only fix whose `cmd_<class>_failed` counts are recorded (all zero).

### Per-class *red-run* (failure) counts — the data this ticket actually asks for

This is the measure the FIX-CHECKLIST line names. It is **almost entirely absent**, and the
absence is the finding:

- **N = 1** fix has a recorded `cmd_<class>_failed` count: sy-console-view-pickup (STATUS 11:05 PM
  ET), where every class' failure count was **0** — and that round ran **no** whole-suite pytest,
  so it says nothing about whether the whole-suite run catches reds.
- The instrument that produces these counts (sortyard#298 / estate#288, worker `2606c8b4`) was
  installed at Helm rev 147 at the very end of the ledger. STATUS states plainly: "#288 verified
  working waits on the first fix's stats showing cmd_*_failed" (11:05 PM ET) and the lead's
  standing instruction "Revisit the brief after ~10 fixes have red-run counts" (9:50 PM ET).
- The ledger (`~/sortyard-lead/STATUS.md`) ends 2026-12-09 12:17. The ~10-fix collection window
  the checklist calls for **had not elapsed** when the ledger stops.

### Related evidence that is NOT the per-class failure count (used for the cost side only)

"Red-after-fix" fixes — a fix round followed by red CI, i.e. the cost a missed local red would
incur — appear a handful of times, but as item-level events, not per-class:

- sy-red-carries-failure C1 (#217): "one review, one fix round, **one red-after-fix fix**"
  (STATUS 12-07 10:31 AM ET, line 66).
- sy-checking-limit-from-history C2 (#220): "one fix, **a red-after-fix fix**, merge" (STATUS
  12-07 11:25 AM ET, line 71).
- sy-adopt-someone-to-ask-2: "**2 from red CI after a fix**" among its 4 fix rounds (STATUS
  12-08, line 204).

These tell us red-after-fix *happens* and costs a checking stay + another fix round, but they do
**not** tell us the whole-suite local run would have caught them, nor which command class went
red. They are the cost side of the trade, not the measurement the ticket asks for.

## Coverage and gaps (honest statement)

- **Red-run-per-class counts: N = 1 usable fix, target ~10.** The dataset the FIX-CHECKLIST line
  requires does not yet exist. The instrument to collect it is live (as of Helm rev 147) but the
  collection window is empty in the ledger I can reach.
- **Per-class *time*: N = 3 full + 2 partial fixes.** This is solid and consistent (whole-suite
  pytest = ~36% of fix agent time across the 3, 196 s and 0 s respectively in the 2 partials).
- **SigNoz (per-command-class time/failures live):** reachable at
  `https://signoz.ts.noncelogic.com` (root returns 200) but the query API returns
  `{"type":"unauthenticated"}` — I have no SigNoz API key or session on this box, so I **could
  not** pull failure spans from traces to back-fill the red-run counts. All numbers here are from
  the STATUS ledger, which is the lead's own transcription of those stats and spans.
- **Why the counts are thin, not hidden:** this is a sequencing fact, not a lost record. The
  `cmd_<class>_failed` field was only just installed; the lead deliberately left the brief
  unchanged pending ~10 fixes of it (STATUS 9:50 PM ET). The data is in flight, not missing.

## Analysis

**Which classes are red-prone?** Unknown from the data. The one fix with recorded per-class
failure counts had all-zero counts and ran no whole-suite pytest. With N = 1 there is no basis to
name a red-prone class. (A prior, finer measurement would be needed to say "`pytest_all` goes red
X% of rounds while `lint`/`build` almost never do".)

**Cost of the whole-suite run (well-established):** the fixer's one whole-suite pytest run costs
270-314 s in 2 of 3 timed fixes — about **36% of fix agent time** across the three, ~5 min each
(STATUS 9:46 PM ET). Targeted files cost ~10%; everything else in Bash is under 3%; model time
between commands is ~48%. So the whole-suite run is the single largest *shell* cost of a fix.

**Cost of trimming it (the trade):** if the fixer stops running the whole suite and the change
breaks a test the targeted run didn't cover, CI catches it later. That costs a checking stay plus
another fix round. The ledger's own worked example: run-binding-3 spent checking-after-fix 21.0
min over its rounds (STATUS 9:46 PM ET). Red-after-fix is not hypothetical — C1, C2 and
adopt-ask-2 each had one. **But** CI is already the evidence (I123), so these reds would still be
caught; the question is only *when* (local, ~5 min, same round) vs *in CI* (later, +1 round).

**The decision rule the lead set, and why it binds here:** "Dropping the one final full-suite run
would save ~5 min in 2 of 3 fixes (≈36% of fix agent time). The trade is a CI red found later …
By the 'divergence must be better' rule this needs a measured win first" (STATUS 9:46 PM ET). The
measured win is exactly "how often was the fixer's own whole-suite run red, i.e. caught something
CI would have caught?" If that is almost never, trim; if it is often, keep. **That measurement is
N = 1 today.** So the data does not yet support trimming — and, symmetrically, does not refute
it. The honest position is: not enough red-run data to change the policy.

## Recommendation (one policy, grounded in the data)

**Keep the fixer's whole-suite run in the brief for now; do not trim it this pass.** Trimming is
a divergence from the current practice, and the doctrine (and the lead's standing rule) require a
*measured* win before diverging. The win hinges on the red-run-per-class count, which stands at
N = 1. Changing the brief now would be a guess dressed as a decision.

Concretely:

1. **No change to `LOCAL_TESTS` / `FIX_STEPS` in `lane/worker.py` in this pass.** The brief keeps
   telling the fixer to run the project's tests locally as practice. CI remains the evidence.
2. **This deliverable is a measurement build, not a policy flip.** It specifies the decision rule
   and the exact data to collect, so the ~10-fix threshold the FIX-CHECKLIST names can actually
   be reached and read. The named measurement is below.
3. **The decision rule, written down so it is mechanical, not a later judgement call:** over the
   next ~10 fixes that run a whole-suite pytest, record per fix (a) whether `pytest_all` exited
   red (`cmd_pytest_all_failed > 0`), and (b) whether the subsequent CI run on that head was red.
   Then:
   - If the fixer's whole-suite run is red in **< ~15%** of rounds AND those reds are ones a
     changed-area/targeted run would also have surfaced, **trim**: change the fix brief's step 2
     to "run the tests your change can affect (the changed command class / changed-area files)
     here; the repository's CI runs the full suite", leaving the full suite to CI. Ship it as one
     worker rebuild under the I123 flow, one review.
   - If the whole-suite run is red meaningfully often (catches reds a targeted run misses),
     **keep** the whole-suite run and record that it is earning its ~5 min.
   The 15% figure is a starting threshold, not doctrine: it is the point at which ~5 min saved per
   clean round outweighs the occasional +1 CI round; it should be revisited once the real
   distribution is in hand.

This recommendation honours:

- **"Divergence must be better" / advance-only-on-observed-state (INTENDED-USE, I108):** the
  policy advances only on the observed red-run rate, never on a hunch that the suite is wasteful.
  With N = 1 the observed state does not license trimming, so we do not trim.
- **R5 — work is never discarded:** keeping the whole-suite run cannot discard work; and crucially
  **the trim option would not discard work either**, because CI is still the evidence and still
  gates the merge. A local red missed by a trimmed run surfaces in CI and starts another fix
  round from the pushed commits (the next round continues from them, `worker.py` PUSH text). So
  trimming does not create an R5 risk — it shifts a red's discovery from local to CI, never drops
  it. This is the key reason trimming is *safe to consider*, even though the data doesn't yet
  justify it.
- **FIX-CHECKLIST Class-1 "done = tests pass, then stop":** the whole-suite run is part of how a
  fixer knows it is done; `STOP_WHEN_DONE[FIX]` already says done = every finding addressed AND
  acceptance tests pass, then stop. Trimming the *local* suite must not weaken that stop — hence
  the recommendation keeps CI as the done-signal of record and only ever moves the full suite from
  "local practice" to "CI", never removing it.

## Doctrine review

- **One rule in one place:** the test-policy for a fix lives in one place — the `FIX_STEPS` /
  `LOCAL_TESTS` text in `lane/worker.py`. This analysis adds no second definition; it only says
  whether and when to edit that one place. ✓
- **Advance only on observed state (I108):** the recommendation is a function of the recorded
  red-run rate, which is N = 1, so the function returns "keep / collect more", not "trim". ✓
- **R5 work never discarded:** addressed above — neither keeping nor trimming discards work,
  because CI remains the gate and pushed commits carry forward. ✓
- **R9 no finding dropped:** untouched; the whole-suite-vs-targeted choice is about *local
  practice runs*, not about review findings, which are handled by the fix-diff / verify path. ✓
- **I123 (CI is the evidence):** preserved and relied on; the whole point is that CI already
  catches what a trimmed local run would miss, which is what makes trimming thinkable at all. ✓

## What this pass builds vs. what remains

**Builds (a measurement deliverable, named as such):** the decision framework above — the exact
per-fix signals to record (`cmd_pytest_all_failed`, CI-red-on-head), the threshold rule, and the
concrete brief edit to make *if and when* the data clears the bar. This is the honest output,
because the data the FIX-CHECKLIST line asks for (red runs per command class across ~10 fixes)
**does not yet exist** — it is N = 1.

**Remains (the data collection, which this pass cannot fabricate):**

1. Collect `cmd_<class>_failed` on the next ~10 fixes that run a whole-suite pytest. The
   instrument is live (worker `2606c8b4`, Helm rev 147); it just needs the runs. The ledger stops
   before any accumulated.
2. Pair each with the CI-red/green outcome on that head, to answer "did the local run catch
   something CI would have caught?" — the lead's exact phrasing (STATUS 9:46 PM ET).
3. Then apply the decision rule above and, only if it says trim, ship the one-line brief edit as a
   worker rebuild (I123 flow, one review). Until then: keep the brief.

A SigNoz query (per-command-class failure spans) could in principle back-fill the counts faster
than waiting for 10 live fixes, but it needs a SigNoz API credential this box does not hold; noted
as the fastest path if someone with that credential runs it.

---

## Self-adversarial review (substituting for Codex)

**Objection 1 — "Are the numbers real and sourced, or is N=10 implied?"** The time table (36%
whole-suite share) is real and copied verbatim from STATUS.md line 690-695, three fixes, plus two
partials. But the headline measure the ticket names — *red runs per command class across ~10
fixes* — is **N = 1**, and the first draft risked letting the solid time data stand in for the
missing failure data, which would be a bait-and-switch. The doc must not let a reader think the
red-run question was answered; it was not.

**Objection 2 — "Is 'keep the suite' actually supported, or is it just the lead's prior quoted
back?"** The recommendation leans heavily on the lead's 9:46/9:50 PM ET decision. That is a real
decision in the ledger, but a reader could fairly ask whether this analysis independently supports
it or merely echoes it. The support is the doctrine (advance only on observed state + divergence
must be better) applied to N = 1 — which genuinely yields "don't trim yet" regardless of who said
it first. That reasoning should be explicit, not implicit in a quote.

**Objection 3 — "Does trimming risk R5 / missed regressions?"** The first draft gestured at R5 but
did not close it. If a trimmed local run misses a red, is work discarded? No — CI still gates and
pushed commits carry to the next round. But the doc must *say* that plainly, because "trim the
suite" sounds like "weaken the safety net" and a careless reader (or a careless future edit) could
turn the recommendation into an actual gate removal. The R5/I123 invariant — CI stays the
evidence, trimming only moves *discovery* from local to CI — is load-bearing and must be stated,
not assumed.

### One fix round applied

Addressing Objection 1 (the load-bearing one: the deliverable must not overclaim), I sharpened the
**coverage statement and the recommendation** so the N = 1 red-run reality is stated at the top of
the data section and again in the recommendation, and relabelled the output a **measurement build**
rather than a policy flip. The "data found" section now opens by separating the *time* data (which
exists, N = 3+2) from the *red-run-per-class* data (which is N = 1 and is the thing actually
requested), so no reader can mistake the one for the other. Objections 2 and 3 were folded into the
same pass by making the doctrine reasoning explicit in the Recommendation (not just a quote) and by
adding the R5/I123 "trimming shifts discovery, never discards work" statement to both the
recommendation and the doctrine review — but Objection 1's relabelling is the single substantive
fix, since it is what keeps the deliverable honest about what it does and does not answer.
