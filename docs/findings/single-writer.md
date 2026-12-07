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

The kubelet copies a changed Secret into a running pod only at its next sync, so the file alone
would leave a window in which a pod that read `stay = open` and a live token pushes after the
review began (the lease accepts it while the branch is at the reviewed head). The launch closes
that window synchronously: after deleting the earlier Jobs it lists the item's pods (they carry
the item and dispatch labels), and while any pod of an earlier dispatch has not ended (a pod is
listed until its containers stop, a deleted one through its grace period) it makes no Job and
fails, and the engine retries the launch. So the review's Job exists only once no pod of an
earlier stay can push. Closing the secret retries a conflicting write (a token refresh in
between) and fails the launch when the conflict does not settle, so nothing is deleted or
launched after a close that did not happen. Both are covered with the strict fake cluster
(a pod that outlives its Job's delete; a patch answered 409).

Open (left for a person, not closed by this change):

- The actor in the 39 production reviews is still unnamed: the records were not read (no
  access from the build sandbox), and the report's deadline test names only a stay whose pod
  could have pushed, not one that did. A person with database access runs the report against
  production and puts its output in the pull request.
