# Finding — declaring noncelogic/walwarden and noncelogic/meta-harness on a lane

**Item:** sy-lane-declare-walwarden-metaharness. **Date:** 2026-12-07.

## What was found

The kernel's lane registry is not held in this repository. Every lane the kernel and the API
serve is a capability file mounted from the deployment's chart values, `kernel.lanes.<name>`
(`charts/sortyard/templates/_helpers.tpl` `sortyard.lanes.data`, read by
`sortyard.services.api.load_lanes`); the chart ships `kernel.lanes: {}`. The deployed `sortyard`
and `rove` lane files, whose declarations refused `repository:noncelogic/walwarden`, live in the
deployment's values, outside sortyard/sortyard. No change in this repository can add a
declaration to them, and shipping a lane file here would need the deployment's worker image
digest, runner pool and resolver, which this repository does not know.

The code needs no change: a lane that declares a repository admits an item needing it, its
worker is handed a checkout of the item's repository, and an undeclared repository stays
refused (`tests/test_admission.py`, `tests/test_lane_runtime.py`). Shown with the shipped
example lane, extended additively:

    before   repository:noncelogic/walwarden   refused: undeclared-need
    extended repository:noncelogic/walwarden   admitted
    extended repository:noncelogic/meta-harness admitted
    extended repository:example/app            admitted (unchanged)
    extended repository:noncelogic/elsewhere   refused: undeclared-need (unchanged)

## What to do (in the deployment, by its operator)

Pick one; both are additive.

1. **A new lane** `fidemra-spec` in the deployment's values, a copy of the `sortyard` lane's
   images, runner pool, resolver and secrets, with only these repositories:

       [[repositories]]
       name = "noncelogic/walwarden"
       checks = []

       [[repositories]]
       name = "noncelogic/meta-harness"
       checks = []

   (`checks = []`: a specification job opens no pull request that must pass checks; drop it if
   the lane's items will push code there.) The `sortyard` and `rove` lanes are untouched.

2. **Extended declarations** on the `sortyard` lane: the same two `[[repositories]]` entries
   appended to `kernel.lanes.sortyard`. Its existing repositories and defaults stay as they are.

Either way the deployment's GitHub App (`kernel.github`, `github_apps.py` routing) must be
installed on both noncelogic repositories, or the repository probe fails preflight and the item
waits on a capability-gap item instead of building. A project that has adopted a dependency set
(`dependency-set` definition) must add the two repositories to that set too, since an adopted
set replaces the lane file's repositories whole.
