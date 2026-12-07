# X2 (P11): who moved the branch in the 39 discarded reviews (SY-DEC-040, question 3)

For the pull request of item sy-single-writer.

## Finding

The production ledger and `sortyard.item_run` cannot be reached from the build sandbox (no
database credentials or cluster access, and no deployed environment may be used), so the 39
rows themselves were not read here. What this change gives instead is the reading, from those
records alone: `python -m sortyard.report.branch_movers --database <conninfo>` charges each
review discarded as `moved` (a `reviewing` run followed by a run with `from_state = reviewing`
whose transition's ledger Event records `facts.outcome = moved`; the run itself has
`cause = outcome`) to:

- `earlier-stay`, naming the stays: an earlier stay of the item whose owner writes the branch
  (`executor`: building, fixing, fixing-checks) and whose deadline (its Job's deadline is the
  stay's limit) had not passed when the review opened, so its pod could still push; or
- `outside-the-kernel`: no such stay. An item is in one state at a time, so no other kernel
  owner of the item holds the branch while it is reviewed; the mover is then a person, another
  tool with push rights, or GitHub (a base merged in).

The one judgement that can be made from the code alone: the only kernel actor that can push
while a review is open is a worker pod of an earlier executor stay, because launches delete the
earlier Jobs but a pod keeps running through its grace period and keeps the token it mounted.

## Refusal (implemented either way: it is cheap)

The per-job secret now holds `stay = open`. Launching a later dispatch of the item marks a
still-running earlier Job's secret `closed` and empties its token before deleting it; the
worker's `push` reads `stay` beside the token just before it pushes and refuses when it is not
`open` (a secret from before the key counts as open: running Jobs are unchanged). No workflow,
table or migration change.

Residual: the kubelet copies a changed Secret into a running pod at its next sync, and keeps a
deleted Secret's last content, so a pod that pushes within that window is not refused by the
file; the lease on the head `clone` saw still refuses a push over anything that moved. Revoking
the earlier Job's installation token at GitHub would close the window; not done (scope).

Open (left for a person, not closed by this change):

- The race above is real: a pod that read `stay = open` and a live token before the patch
  reaches its volume can push after the review started, the lease accepts it when the branch is
  still at the reviewed head, and the review ends `moved`. The test supplies `closed` before the
  push, so it does not cover the race. A synchronous fix: create the later stay's Job
  suspended (`spec.suspend`) while any pod of an earlier dispatch of the item still exists
  (pods would carry the item label), and resume it from `observe` once none does; a pod object
  is gone only after its containers stopped. It needs a Job PATCH vendored into
  `tests/contracts/kubernetes/openapi.json` and a fake that keeps a pod past its Job's delete.
- The actor in the 39 production reviews is still unnamed: the records were not read, and the
  report's deadline test names only a stay whose pod could have pushed, not one that did. A
  person with database access runs the report against production and puts its output in the
  pull request.
