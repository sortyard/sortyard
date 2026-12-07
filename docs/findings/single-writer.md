# X2 (P11): who moved the branch in the 39 discarded reviews (SY-DEC-040, question 3)

For the pull request of item sy-single-writer.

## Finding

The production ledger and `sortyard.item_run` cannot be reached from the build sandbox (no
database credentials or cluster access, and no deployed environment may be used), so the 39
rows themselves were not read here. What this change gives instead is the reading, from those
records alone: `python -m sortyard.report.branch_movers --database <conninfo>` charges each
review discarded as `moved` (a `reviewing` run followed by a run with `from_state = reviewing`
and `cause = moved`) to:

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
