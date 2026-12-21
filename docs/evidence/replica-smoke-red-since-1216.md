# The nightly replica smoke, red from 2026-12-16 to its fix in #500 (sy-replica-smoke-red-since-1216)

This record answers the two open findings from review run 6 of `sy-replica-smoke-red-since-1216`
(pull request #500, merged as `33509f46`). Finding 0 asks for a green slow run on `281fcb8b`.
Finding 1 asks the pull request to name the commit that broke the smoke, explain why, and give the
bisect results. A merged pull request's body can't be edited from a build, so the root cause and
the bisect are recorded here, in the repository. They match #500's own commit messages
(`281fcb8b`, `d660ed6f`, and the squash `33509f46`).

## Breaking commit and why (finding 1)

The breaking commit is **`0bfd6edb` (#387, "A build never pushes to a branch whose pull request
already merged")**, merged 2026-12-16 01:47 UTC. That commit changed `lane.github.branch_of` so
an admission pushes to `sy/<item>@a<admission>`
(`return legacy_branch(item) if admission is None else f"sy/{item}@a{admission}"`). Before it,
every item used `sortyard/<item>`. `git log -S'f"sy/' -- src/sortyard` names only `0bfd6edb`.

The replica smoke wasn't updated. Its `merged_on_github` (in `replica/replica.sh`, as of
`6787f85d`, the parent of `281fcb8b`) still asked the fake GitHub for the old name:

    pull=$(github_get "/_fake/pull?repository=$LANE_REPOSITORY&branch=sortyard/$1")

The item merged in Sortyard and on the fake GitHub, but on `sy/<item>@a<n>`. The lookup by the
old name returned 404, so the smoke failed every night from 12-16 on. The product was right. The
smoke's check was out of date.

## Bisect results

`kind` and `docker` aren't available in the build sandbox, so the full `replica/replica.sh up`
couldn't run here. The bisect below runs the smoke's own shell functions against Postgres and
the fake GitHub, through the cluster-free tests in `tests/test_replica.py`. For each row,
`replica/replica.sh` was taken from the named commit, and the tests were run with
`python -m pytest tests/test_replica.py` on Postgres 16 (2026-12-21):

| `replica/replica.sh` from | Result |
|---|---|
| `6787f85d` (before the fix; smoke looks up `sortyard/<item>`) | red: no `admission_branch`, because the smoke has no notion of the admission's branch |
| `281fcb8b` (round 1 of the fix) | red: `item replica-1-a's latest push record names branch '', not its admission's sy/replica-1-a@a7` (the same message the slow run on `281fcb8b` failed with) |
| `d660ed6f` / `33509f46` / main | green: 21 passed, 1 skipped (the kind-cluster test, which needs a booted replica) |

In history, the branch name changes between `da69e90f` (the parent of `0bfd6edb`, still
`sortyard/<item>`) and `0bfd6edb` (`sy/<item>@a<n>`). The smoke went red the same day, 12-16.

## The slow run on `281fcb8b` (finding 0)

This finding doesn't hold as stated. `281fcb8b` was round 1 of #500, not the fix head. Its slow
run got past the branch lookup and then failed on the push-record check that round had added. The
`d660ed6f` commit message records this, and the `281fcb8b` row of the bisect above reproduces it.
No green slow run on `281fcb8b` can exist. The fix head of #500 is `d660ed6f`, which merged as
`33509f46`. The slow workflow (`.github/workflows/slow.yml`) runs nightly on `main` and on
`workflow_dispatch`, so main's nightly run after `33509f46` is the run that shows the fix. A build
sandbox has no GitHub access and can't dispatch the workflow or read its run list. The run link
has to come from a person, or from the next nightly run.
