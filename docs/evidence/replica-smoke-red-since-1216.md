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

## Bisect results, 6370c644..500ecbed (finding 1)

`kind` and `docker` aren't available in the build sandbox, so the full `replica/replica.sh up`
(a kind cluster) couldn't run here. What makes the smoke red is one step of it: after the lane
merges an item, `merged_on_github ITEM` asks the fake GitHub for that item's pull request. The
bisect runs exactly that step, at each commit, with nothing from a later commit:

1. that commit's product names the branch a newly admitted item (admission 7) pushes to, through
   `sortyard.lane.github.branch_of(item, admission, pushed)`, the call `lane/runtime.py` makes
   (`branch_of(item)` where the commit's `branch_of` takes no admission);
2. that commit's real worker entry point (`tests/worker_harness.run_worker`, the replica's scripted
   agent) pushes the item's commit to that branch on that commit's fake GitHub, and the real
   GitHub client (`CheckOutput`) opens and squash-merges its pull request;
3. that commit's own `replica/replica.sh` `merged_on_github` function (with `admission_branch`
   where the commit has it) runs against the fake, as the smoke runs it, with the database's
   answers stubbed as the replica's would give them after that push.

The harness is `docs/evidence/replica-smoke-red-since-1216-bisect.txt`. For each commit it was
appended to that commit's `tests/test_replica.py` in a fresh `git worktree` and run there with
`PYTHONPATH=<worktree>/src:<worktree> python -m pytest tests/test_replica.py -k bisect -s` on
Postgres 16 (2026-12-21; each run imported `sortyard` from its own worktree). Every first-parent
commit of main from `6370c644` to `500ecbed`:

| Commit | Branch the product pushes | Branch the smoke looks up | Smoke step |
|---|---|---|---|
| `6370c644` (#394) | `sortyard/replica-1-a` | `sortyard/replica-1-a` | green |
| `430e70a9` (#395) | `sortyard/replica-1-a` | `sortyard/replica-1-a` | green |
| `6df8edca` (#396) | `sortyard/replica-1-a` | `sortyard/replica-1-a` | green |
| `28cbb25e` (#397) | `sortyard/replica-1-a` | `sortyard/replica-1-a` | green |
| `da69e90f` (#398) | `sortyard/replica-1-a` | `sortyard/replica-1-a` | **green** |
| `0bfd6edb` (#387) | `sy/replica-1-a@a7` | `sortyard/replica-1-a` | **red**: 404, `fake GitHub: GET /_fake/pull?repository=replica/app&branch=sortyard/replica-1-a failed` |
| `adafc333` (#393) | `sy/replica-1-a@a7` | `sortyard/replica-1-a` | red: the same 404 |
| `cfe951b7` (#400) | `sy/replica-1-a@a7` | `sortyard/replica-1-a` | red: the same 404 |
| `5d017edf` (#401) | `sy/replica-1-a@a7` | `sortyard/replica-1-a` | red: the same 404 |
| `2e2eaeef` (#399) | `sy/replica-1-a@a7` | `sortyard/replica-1-a` | red: the same 404 |
| `db3ab120` (#402) | `sy/replica-1-a@a7` | `sortyard/replica-1-a` | red: the same 404 |
| `0e7da19f` (#403) | `sy/replica-1-a@a7` | `sortyard/replica-1-a` | red: the same 404 |
| `7d8d6310` (#404) | `sy/replica-1-a@a7` | `sortyard/replica-1-a` | red: the same 404 |
| `5b217710` (#406) | `sy/replica-1-a@a7` | `sortyard/replica-1-a` | red: the same 404 |
| `d7286802` (#405) | `sy/replica-1-a@a7` | `sortyard/replica-1-a` | red: the same 404 |
| `f0ee41f4` (#409) | `sy/replica-1-a@a7` | `sortyard/replica-1-a` | red: the same 404 |
| `5e61861b` (#410) | `sy/replica-1-a@a7` | `sortyard/replica-1-a` | red: the same 404 |
| `070f716c` (#408) | `sy/replica-1-a@a7` | `sortyard/replica-1-a` | red: the same 404 |
| `dd1c05d3` (#407) | `sy/replica-1-a@a7` | `sortyard/replica-1-a` | red: the same 404 |
| `c676d032` (#413) | `sy/replica-1-a@a7` | `sortyard/replica-1-a` | red: the same 404 |
| `500ecbed` (#411) | `sy/replica-1-a@a7` | `sortyard/replica-1-a` | red: the same 404 |

The regression boundary is `da69e90f` (green) to `0bfd6edb` (red). `0bfd6edb` changed only the
product's branch; its `replica/replica.sh` is the same as `da69e90f`'s. The same harness on #500's
own commits:

| Commit | Branch the product pushes | Branch the smoke looks up | Smoke step |
|---|---|---|---|
| `6787f85d` (parent of #500's first commit) | `sy/replica-1-a@a7` | `sortyard/replica-1-a` | red: the same 404 |
| `281fcb8b` (#500 round 1) | `sy/replica-1-a@a7` | `sy/replica-1-a@a7` (`admission_branch`) | green |
| `d660ed6f` (#500 fix head, squashed as `33509f46`) | `sy/replica-1-a@a7` | `sy/replica-1-a@a7` (`admission_branch`) | green |

`281fcb8b` is green here because the harness's push record names the branch, as the product's
records do after a push. Its slow run failed later, on the round-1 check of a push record that
names no branch (`item replica-1-a's latest push record names branch '', not its admission's
sy/replica-1-a@a7`); `d660ed6f` answered that, and `tests/test_replica.py`
(`test_the_smoke_finds_the_pull_request_of_the_admissions_branch`) covers both cases on main.

## The slow run on `281fcb8b` (finding 0)

This finding doesn't hold as stated. `281fcb8b` was round 1 of #500, not the fix head. Its slow
run got past the branch lookup and then failed on the push-record check that round had added. The
`d660ed6f` commit message records this; the bisect above shows `281fcb8b` passing the branch
lookup itself, and main's `test_the_smoke_finds_the_pull_request_of_the_admissions_branch`
reproduces the push-record failure it then hit (a record naming branch `''`).
No green slow run on `281fcb8b` can exist. The fix head of #500 is `d660ed6f`, which merged as
`33509f46`. The slow workflow (`.github/workflows/slow.yml`) runs nightly on `main` and on
`workflow_dispatch`, so main's nightly run after `33509f46` is the run that shows the fix. A build
sandbox has no GitHub access and can't dispatch the workflow or read its run list. The run link
has to come from a person, or from the next nightly run.

## The regression boundary, re-run (#527's review run 6, finding 0)

Review run 6 of #527 says the bisect table tests later script snapshots, fails first on a missing
helper, and never runs the old-branch lookup on `0bfd6edb` or its parent `da69e90f`. That
describes #527's first round. Its second round, the table above, runs each commit's own product
and its own `replica/replica.sh`. To check that the merged table holds, the two boundary rows were
run again on 2026-12-21. Each ran in a fresh `git worktree` at the commit, with the harness
appended to that commit's `tests/test_replica.py`, under
`PYTHONPATH=<worktree>/src:<worktree> python -m pytest tests/test_replica.py -k bisect -s`
on Postgres 16:

    == da69e90f
    BISECT pushed=sortyard/replica-1-a lookup=['branch=sortyard/$1'] rc=0 stderr=''
    1 passed, 20 deselected
    == 0bfd6edb
    E  replica: fake GitHub: GET /_fake/pull?repository=replica/app&branch=sortyard/replica-1-a failed
    1 failed, 20 deselected

Both runs use the old-branch lookup (`branch=sortyard/$1`, from each commit's own
`merged_on_github`). Neither fails on a missing helper. `git diff --stat da69e90f 0bfd6edb --
replica/ tests/test_replica.py` prints nothing, so the smoke script didn't change across the
boundary. Only the product's branch moved, from `sortyard/replica-1-a` to `sy/replica-1-a@a7`.
The boundary is `da69e90f` (green) to `0bfd6edb` (red). #500's body is a merged pull request's and
can't be edited from a build, so this record holds the root cause and the bisect in its place.

## Text for #500's Bisect section (pasted by the lead)

The lead pasted the section below into #500's body on 2026-12-21, from `af086bbb`. #500's live
Bisect section now carries the `da69e90f`/`0bfd6edb` boundary and the link to the full table.

#527's review asks for the boundary results and the full table in #500's own body. A build has no
GitHub access and #500 is merged, so only a person can edit that body. This is the replacement
for its Bisect section, as it should read:

> **Bisect, 6370c644..500ecbed.** Each first-parent commit of main was run with its own product
> and its own `replica/replica.sh` `merged_on_github` against the fake GitHub (harness:
> `docs/evidence/replica-smoke-red-since-1216-bisect.txt`). The boundary:
>
> | Commit | Branch the product pushes | Branch the smoke looks up | Smoke step |
> |---|---|---|---|
> | `da69e90f` (#398) | `sortyard/replica-1-a` | `sortyard/replica-1-a` | green |
> | `0bfd6edb` (#387) | `sy/replica-1-a@a7` | `sortyard/replica-1-a` | red: 404, `GET /_fake/pull?repository=replica/app&branch=sortyard/replica-1-a failed` |
>
> `replica/` and `tests/test_replica.py` are identical across the boundary; only the product's
> branch name moved. Every commit from `6370c644` to `da69e90f` is green, every commit from
> `0bfd6edb` to `500ecbed` is red with the same 404. Full table:
> `docs/evidence/replica-smoke-red-since-1216.md` ("Bisect results, 6370c644..500ecbed").
