# Where we are

**As of 2026-12-11, about 02:30 UTC.** This page is a dated snapshot, written by hand from the
cluster, GitHub, the estate repo and the board. It goes stale the moment anything merges.
Regenerate the facts with:

```bash
docs/system/where-we-are.sh
```

The script is read-only and never reads Secrets. It prints the Helm history, the follower's
install status, the deployments, the lane worker images, the keeper and follower runs, unhealthy
pods, the ledger counts (through `sy-throughput`, a lead tool, when it is on `PATH`), sortyard
`main` and its pull requests, the estate pins, pin PRs, worker image builds and package
visibility, and the board's totals and open entries. It needs `kubectl` and `helm` with the
`pegasus-k3s-01` context, `gh`, and the Plane API key at `~/.config/conductor/plane-api-key`;
a section it cannot read says "unavailable" and why. Its output carries titles and digests, so
read it before pasting it anywhere public.

The script regenerates every table on this page. The paragraph summary, "Blocked on whom" and
any cause of a failure are written by hand from its output. Rewrite this page at every
handover.

## In one paragraph

Pegasus runs sortyard `6a41661` at Helm revision 178, healthy and idle: no open items on the
ledger. Three later merges (#337 first owner and break-glass tokens, #338 the credential-use exec
window, and SY-DEC-044 the estate worker image) are **merged but not installed**. Their pin,
estate-gitops#340, is held because `ghcr.io/noncelogic/walwarden-worker` is a private package
and the cluster pulls anonymously; **making it public is a one-time click by a noncelogic org
admin (the owner).** Nothing else blocks that install. The shortlist fixes merged on 12-09/12-10
are installed but none has yet been seen on a real run. The next work on the board is
SORTYARD-278 and SORTYARD-280, then the 2026-12-11 roadmap entries.

## What runs on Pegasus

| What | Value | How it was read |
|---|---|---|
| Helm release `sortyard` | revision **178**, deployed 2026-12-10 22:15 UTC, chart `sortyard-0.1.0` | `helm history` |
| Installed sortyard commit | **`6a416617`** (#336, 2026-12-10) | ConfigMap `sortyard-follower-status` `sortyard_commit`; estate `source.yaml` `commit` |
| Image (api, kernel, red-main) | `ghcr.io/sortyard/sortyard@sha256:88cfad92…` (the image of `6a41661`) | Deployments; `source.yaml` `image` |
| Engine | `temporalio/server:1.32.2` | Deployment `sortyard-engine` |
| Worker image (all lanes) | `ghcr.io/sortyard/walwarden-worker@sha256:e52744e6…`, the old-org image built by hand | ConfigMap `sortyard-lanes` |
| Installed estate commit | `5e2fecb` (estate `main` is `a45ec8b`; later commits touch only files the follower does not install) | `sortyard-follower-status` |
| Doctrine | meta-harness `1c069a85` | `source.yaml` `doctrine` |
| Pods | api, kernel, engine, postgres, red-main and two tailnet pods Running 1/1 | `kubectl get pods` |
| Ledger | no open items; last 24 h: 4 merged, 1 escalated | `sy-throughput 24` |

Revision 178 changed only the follower and policies; the API and kernel pods were last
restarted by an earlier revision on 12-10.

## Merged, not installed

sortyard `main` is `c8cd61d4`, one pin ahead of Pegasus:

| Commit | What |
|---|---|
| `229df77d` (#338) | SORTYARD-285: close the credential-use exec window (R2, R10) |
| `eecb3634` (#337) | SORTYARD-317: bootstrap first owner, `--on-behalf-of`, `break_glass`, `auth whoami`; migration 0033 |
| `c8cd61d4` | SY-DEC-044: the estate worker image is built for every worker-touching pin |

The follower opened estate-gitops#340 for `c8cd61d`. Because `services/worker.py` changed, it
dispatched `worker-image.yml` (run 48663051505), which failed while building. Estate fixes to
the build followed (estate-gitops #341 to #344); the newest build (run 48680569837, from a push
to estate `main`) now succeeds and pushes `ghcr.io/noncelogic/walwarden-worker`, then fails its
last step, "Pulls with no credential", because the package is private (verified: `gh api /orgs/noncelogic/packages/container/walwarden-worker`
answers `private`). The PR is titled `[hold: worker image]` and the follower will not merge it.

**To unblock:** an admin of the `noncelogic` org sets the `walwarden-worker` package public
(GitHub package settings; there is no API for it). Then someone dispatches a new worker image
build for `c8cd61d` and checks that it succeeds. The follower will not re-dispatch by itself: it
finds its failed run for that commit (48663051505) and reports it again. The command:

```bash
gh workflow run worker-image.yml -R noncelogic/estate-gitops -f base=ghcr.io/sortyard/sortyard@sha256:e62b696656809d550d64ec654d4f9fca3b80da0888fd9a70fd18153abb19e481 -f sortyard_commit=c8cd61d4aa8ab3d677fccbb5db96d8ebda047686
```
 Once the run
succeeds, the follower pins its image and has estate-gitops#340 reviewed,
merges it and installs it. After the install, check that the first live R2 credential-use audit
record appears.

## In flight

| Entry | State | Where it stands | Waiting on |
|---|---|---|---|
| SORTYARD-278 `sy-spec-check-consistency` | Todo (shortlist) | Half shipped in #325 (no named cases / no out-of-scope); the contradiction check is not built | a builder |
| SORTYARD-280 `sy-route-risky-to-local` | In Review (shortlist) | PR sortyard#326 open, CI green, no review | a review, then merge |
| SORTYARD-285 `sy-use-evidence-exec-window` | In Progress | #338 merged | the install (estate-gitops#340), then a live R2 proof |
| SORTYARD-317 `sy-bootstrap-first-owner` | In Progress | #337 merged | the install (estate-gitops#340) |
| SORTYARD-318 `sy-standing-start-authorization` | In Progress | PR sortyard#339, built and deliberately not merged | SORTYARD-307 and a live R2 proof; an owner call on whether a separate machine principal (SORTYARD-307) is still wanted after #337 |
| SORTYARD-333 | Todo | Board notice: the board is the registry again (I125) | — |

## Blocked on whom

| Blocker | Who | Effect |
|---|---|---|
| `walwarden-worker` package is private | **Owner** (noncelogic org admin), one click | #337, #338, SY-DEC-044 not installed |
| Machine principal still wanted? (SORTYARD-307 vs #337) | **Owner** decision | SORTYARD-318 / PR #339 stays unmerged |
| PR #326 unreviewed | Lead | SORTYARD-280 |
| The 4-hourly report is not running (last 2026-12-09 12:15Z) | Lead: recreate the cron | The owner gets no report |
| The canary has no schedule (last run 2026-12-09) | Lead | No end-to-end proof after installs |

## Live problems seen while writing this

- **`sortyard-agent-filer-keeper` has failed every run since 2026-12-10 12:43 UTC** (three in a
  row; no success since 12-06). Each run logs `failed` for the role bindings
  `rb-sortyard-agent-filer`, `rb-rove-agent-filer` and `rb-walwarden-agent-filer`. Outside
  agents' filing tokens may lapse. **Cause not investigated.**
- `sortyard-codex-keeper` fails intermittently (3 of its retained runs failed, the latest ran
  clean on 12-11 00:17).
- A follower pod from 12-03 sits in `Init:Unknown`; five old follower runs failed (12-03 to
  12-09); the latest runs complete.
- **Not verified:** whether SigNoz is receiving spans now.

## The board, by the numbers

339 entries: 153 Done, 130 Cancelled (mostly the 12-09 reset), 50 Backlog, 3 In Progress, 2
Todo, 1 In Review. The open entries by component are on the [roadmap](roadmap.md).
