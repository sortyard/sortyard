# Where we are

**As of 2026-12-18, about 12:50 UTC.** This page is a dated snapshot, written by hand from the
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

Pegasus runs sortyard `37b8da5` at Helm revision 245, current with `main`. The follower caught
up during this write: it installed `26382789` (revision 244) and then `37b8da53` (revision 245)
in the same hour each merged, with no failed install recorded. Nothing on `main` is merged but
uninstalled. The old blocker — the worker image was a private `noncelogic/walwarden-worker`
package — is gone: every lane now runs the **public** `ghcr.io/sortyard/sortyard` image, and
both it and `ghcr.io/sortyard/sortyard-replica-worker` pull with no credential (checked below).
The yard is running its own backlog: 210 of its 787 items are merged, four are in flight right
now, and it merged 36 items on its busiest recent day. The open work is a short review queue
(#459, #455) and two local-agent items built but held for owner calls (#343, #339). Two honest
gaps are open and filed: the console's DecisionLog explorer has an empty table to draw on the
live install, and `sortyard-agent-filer-keeper` is failing every run.

## What runs on Pegasus

| What | Value | How it was read |
|---|---|---|
| Helm release `sortyard` | revision **245**, deployed 2026-12-18, chart `sortyard-0.1.0` | `helm history`; ConfigMap `sortyard-follower-status` `helm_revision`/`good_revision` |
| Installed sortyard commit | **`37b8da53`** (#462, 2026-12-18) — equal to `main` | `sortyard-follower-status` `sortyard_commit`; estate `source.yaml` `commit` |
| Image (api, feeder, kernel, red-main) | `ghcr.io/sortyard/sortyard@sha256:b1ea9360…` at read time (the image of `26382789`); revision 245 rolled to the `37b8da53` image | Deployments; `source.yaml` `image`; `gh api …/packages/container/sortyard/versions` maps digest→tag |
| Engine | `temporalio/server:1.32.2` | Deployment `sortyard-engine` |
| Worker image (all lanes) | `ghcr.io/sortyard/sortyard@sha256:9ad65b33…`, **public** | ConfigMap `sortyard-lanes`; `source.yaml` `worker` |
| Image packages public | `ghcr.io/sortyard/sortyard` and `…/sortyard-replica-worker` both `public`; `sortyard:<commit>` pulls with no credential | `gh api …/packages/container/{sortyard,sortyard-replica-worker}`; `docker buildx imagetools inspect` with no login |
| Installed estate commit | `af66eb99` (the follower reconciled to `main`; no pin PR open for sortyard) | `sortyard-follower-status` `estate_commit` |
| Doctrine | meta-harness `1c069a85` | `source.yaml` `doctrine` |
| Pods | api, feeder, kernel, engine, postgres, red-main, otlp-forwarder and two tailnet pods Running 1/1; item-worker pods (`sy-*`) Running mid-item | `kubectl get pods` |
| Console | served by the API at `/console/`; `GET /console/` → 200 (built SPA), `/healthz` → 200 | port-forward to `svc/sortyard-api:8080` |
| Backlog (its own items) | 787 total — 210 merged, 573 withdrawn, 4 in flight; merged span 2026-11-30 → 2026-12-18 | `item` table on `sortyard-postgres-0` |

## Merged, not installed

Nothing. `main` is `37b8da53` and Pegasus is at `37b8da53`. The follower keeps the install equal
to the pin; when a merge touches the worker it rebuilds the worker image first, and both the
service and worker packages are public, so the install no longer waits on a human to flip a
package's visibility.

## In flight

Open pull requests on `sortyard/sortyard` and where each stands:

| Entry | State | Where it stands | Waiting on |
|---|---|---|---|
| #459 review-before-CI ordering | open | A table can put the first review before the first CI run; a rebuilt head is reviewed whole | a review, then merge |
| #455 fix-diff finding returns to its fixer | open | A finding the fix-diff review holds goes back to its fixer once before a person is asked | a review, then merge |
| SORTYARD-280 `sy-route-risky-to-local` (#343) | In Review | PR open; a declared doctrine hold needs the local-agent runner (fail closed) | a review, then merge |
| SORTYARD-318 `sy-standing-start-authorization` (#339) | In Progress | Built, deliberately not merged (`[built-not-merged]`) | an owner call on standing-start authorization + run-binding enforcement |
| SORTYARD-285 / SORTYARD-317 | In Progress on the board | Both merged and installed (#338, #337) | the board entries to close as drift (SORTYARD-350) |

## Blocked on whom

| Blocker | Who | Effect |
|---|---|---|
| PR #459, #455 unreviewed | Lead/reviewer | the review queue does not drain itself |
| Standing-start authorization: merge #339 or not | **Owner** decision | SORTYARD-318 stays unmerged |
| Board drift: merged items left open (SORTYARD-350) | Lead | SORTYARD-285/317 and others read as in-progress when they shipped |

## Live problems seen while writing this

- **`sortyard-agent-filer-keeper` fails every run** (Error on 2026-12-18 00:43 and 06:43 and the
  12:43 run). The keeper binds outside agents' filing tokens; a lapse there means outside filers
  lose their tokens. **Cause not investigated here — filed as a gap.**
- **The DecisionLog explorer (console) has nothing to draw on the live install.** PR #462 added
  the view and #453 the built-in; the `decision_log` table on `sortyard-postgres-0` is empty (0
  rows). The view ships and is reachable, but shows no data on Pegasus. **Filed as a gap** —
  merged is not usable here.
- `sortyard-codex-keeper` and `sortyard-follower` show intermittent Error/Unknown pods among
  completed runs; several old follower pods sit in `Init:Unknown`. The latest scheduled runs
  complete.
- The `where-we-are.sh` "Worker image package visibility" line reads the deprecated
  `noncelogic/walwarden-worker` package (still `private`) by default; it is **not** the image any
  lane uses now. Treat that line as legacy until the script's `WORKER_PACKAGE` default is moved.

## The board, by the numbers

350 entries: 156 Done, 131 Cancelled (mostly the 2026-12-09 reset), 51 Backlog, 8 Todo, 3 In
Progress, 1 In Review. The open entries by component are on the [roadmap](roadmap.md).

<!-- Checked against: 37b8da53 (2026-12-18) -->
