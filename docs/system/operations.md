# Operations

How Sortyard is installed, kept current and kept running. Checked 2026-12-11 against sortyard
`c8cd61d4`, estate-gitops `origin/main` `a45ec8b`, and the live install on `pegasus-k3s-01`.

There are two installs to know about:

- **Your own install**, from this repo: [`docs/install.md`](../install.md) is the full guide
  (prerequisites, Secrets, `helm install`, smoke test, upgrade and removal). It is not repeated
  here.
- **The estate install on Pegasus**, which runs Sortyard's own work and the estate's lanes. It
  is defined in the estate repo `noncelogic/estate-gitops`, directory `sortyard-onprem/`, whose
  `README.md` is the runbook of record for that install. This page is the map into it.

## What runs on Pegasus

Namespace `sortyard` on kube context `pegasus-k3s-01`:

| Workload | Kind | What it is |
|---|---|---|
| `sortyard-api` | Deployment | The [API](components/09-api-control-plane.md) and console |
| `sortyard-kernel` | Deployment | The kernel: engine worker plus observer ([orchestration](components/02-orchestration.md)) |
| `sortyard-engine` | Deployment | Temporal server (`temporalio/server:1.32.2`) on the same Postgres |
| `sortyard-red-main` | Deployment | The red-main observer ([synthetics](components/04-synthetics.md)) |
| `sortyard-feeder` | Deployment | Admits a fed lane's next backlog entry when it has a free slot (I127) |
| `sortyard-postgres` | StatefulSet | Postgres 16, schema `sortyard` |
| `sortyard-tailnet`, `sortyard-api-tailnet` | Deployments | Tailscale nodes; the API is reachable on the tailnet |
| `sortyard-follower` | CronJob, `*/15 * * * *` | Follows sortyard main and installs it (below) |
| `sortyard-codex-keeper` | CronJob, `17 */6 * * *` | Rotates the Codex login the reviews run on |
| `sortyard-agent-filer-keeper` | CronJob, `43 */6 * * *` | Keeps the tokens outside agents use to file into Sortyard |
| `sortyard-migrate` | Job (Helm hook) | Applies `charts/sortyard/migrations/*.sql` |
| `sy-<item>-<n>` | Jobs | One worker Job per dispatch ([job runner](components/01-job-runner.md)) |

Lanes are declared in the estate `sortyard-onprem/values.yaml` and mounted as ConfigMap
`sortyard-lanes`. The lanes there are `sortyard`, `walwarden`, `rove`, the Fidemra pickup lanes
and `canary`.

## The follower and pins

The follower is how a merge to sortyard `main` becomes an install, with no hand step in the
normal case. It is the CronJob `sortyard-follower`, defined in estate
`sortyard-onprem/follower.yaml`, with its logic in `follower.py` and its RBAC in
`follower-rbac.yaml`. It is not Flux or Argo. Full text: estate README, "Following main".

**The pin.** `sortyard-onprem/source.yaml` holds what is installed, one key per line:
`repository`, `commit`, `publish_run`, `image` (by digest), `worker`, `smoke`,
`replica_worker`, and `doctrine` (the meta-harness commit whose `RUNNER-DOCTRINE.md` is copied to
`sortyard-onprem/doctrine.md` and passed to the chart as `kernel.worker.doctrine`). The same
digests are mirrored into `values.yaml` `image.digest`, the lane files' worker image, and the
keeper and follower manifests. Every pin moves together.

**One run of the follower:**

1. **Install** whatever estate `main` last changed under `sortyard-onprem/` (README aside), if
   it is not installed yet: policies, then `helm upgrade --atomic`, then the kernel rollout, then
   the smoke checks (`/readyz` answers `ready`; `check-codex-sandbox.sh` when the worker image
   changed). Then the keepers and the follower itself.
2. **Propose.** Find the newest successful `publish.yml` run on sortyard `main` whose commit
   descends from the pinned one. Read both image digests from ghcr.io by commit tag, check the
   revision label and an anonymous pull, and open or rebuild the pin PR on branch
   `sortyard-follow/<commit>` in estate-gitops. Older follower PRs close as superseded.
3. **Worker image.** If `src/sortyard/services/worker.py` changed between the pinned and the new
   commit, dispatch `.github/workflows/worker-image.yml` (SY-DEC-044) and pin its image when it
   succeeds. Until it does, the PR title carries `[hold: worker image]` and is never merged.
4. **Review.** When the estate `test` check passes on the PR head, run exactly one Codex review
   of that head. Only the App's own newest review of that exact head counts.
5. **Land.** Re-read GitHub; squash-merge only if the PR is not held, `test` is green and the
   review approves. Never as admin. Then install (step 1).

Only one run merges or installs at a time (Lease `sortyard-follower`; a Lease not renewed for 180
minutes is taken over). The result is written to ConfigMap `sortyard-follower-status`:
`sortyard_commit`, `estate_commit`, `helm_revision`, `good_revision`, `installed_at`, and on
failure `failed_estate_commit`. A failed install rolls back to `good_revision`, comments on the
PR and files a backlog entry `follower-install-<commit>`. It is not retried by itself.

**Read the follower's state:**

```bash
kubectl --context pegasus-k3s-01 -n sortyard get configmap sortyard-follower-status -o jsonpath='{.data}'
```

```bash
gh pr list -R noncelogic/estate-gitops --search 'sortyard-follow in:head'
```

## The worker image

Worker Jobs on Pegasus run the **estate worker image**, which is the Sortyard image plus the
estate agent wrapper and CLIs (estate `sortyard-worker/`). SY-DEC-044 (2026-12-10) moved it to
`ghcr.io/noncelogic/walwarden-worker`, built by estate `.github/workflows/worker-image.yml` on the
ARC runners (`runs-on: onprem`) with the run's own `GITHUB_TOKEN`, tagged
`<sortyard commit>-<estate commit>`. The workflow ends by checking that the image pulls with no
credential, because the cluster pulls anonymously. The live lanes still pin the earlier image
`ghcr.io/sortyard/walwarden-worker@sha256:e52744e6…` until a pin carries the new one.

## Canaries

- **The canary lane.** Lane `canary` works on `noncelogic/sortyard-canary` (SORTYARD-187).
  `sortyard-kernel/canary.sh` (estate repo) admits one small item and passes only if it is new,
  ends merged, no transition came from a request, and it entered `reviewing` once and left on
  `approved`. It is meant to run after every change to the release. **Not verified: any
  schedule.** There is no canary CronJob and no host cron; the last canary item was created
  2026-12-09. Treat it as run by hand.
- **The red-main observer** watches the canary repo's default branch every 30 s and answers a
  red run with one triage item ([synthetics](components/04-synthetics.md)).
- **Probes without admitting:** `sortyard-kernel/lane-probe.py` runs a lane's preflight probes;
  `check-images.sh` checks every pinned image pulls anonymously; `replica/replica.sh` in this
  repo runs the smoke replica ([`docs/install.md`](../install.md), "Smoke test").

## The 4-hourly report

The owner is meant to get a short report every 4 hours: what landed (deployed and verified)
first, then speed fixes, numbers (merged, escalated, median minutes per state, queue merges per
lane against hand merges), exceptions (items escalated, in decision, or more than 2 hours in one
working state), and the biggest drag.

It lives outside this repo, on the lead's host:

- `/home/muse/sortyard-lead/four-hourly-report.sh` runs a headless `claude -p` turn that reads
  `sy-throughput 4` (a ledger report through the Postgres pod), the merged PRs of
  sortyard/sortyard, estate-gitops and rove, the live deployments and the lead log, writes
  `reports/report-<time>.md`, and appends it to the owner's message bridge outbox.
- `sy-throughput [HOURS]` (in `~/.local/bin`) reports outcomes, merged items, minutes per state
  (median, p90), fix rounds and check runs per finished item, and open item counts.

**It is not running.** The newest report is `report-20261209T1215Z.md`. No crontab entry or
scheduled task for it exists on 2026-12-11. It ran from a lead session's cron (meta-harness
`operations/handoff-2026-12-03-sortyard.md` §5: "the old session's cron dies with it; recreate
it"). A new lead recreates it. Moving it into the platform is the work of SORTYARD-300
`sy-hand-actions-metric` and SORTYARD-314 `sy-lane-hour-rate`.

## Filing and admitting work

- The **task list of record** is the Plane board SORTYARD (owner intent I125, 2026-12-09).
  The estate README's "Work intake" and "Sortyard's own work" sections still describe the
  on-prem backlog as the registry (I94); that is out of date: the board was made the registry
  again on 2026-12-09, and the on-prem backlog is not the source of truth.
- An item reaches the kernel through the API: `admitItem`, or a backlog entry admitted with
  `admitBacklogEntry` (`sortyard-backlog admit`). Admission needs `spec.outcome` and at least
  one `spec.acceptance` test; see [planner](components/12-planner.md) for every refusal.
- Command shapes (run inside the API pod; tokens are short-lived and never printed): estate
  README, "Sortyard's own work".

## Runbooks for common blockers

**A pin PR is held: `[hold: worker image]`.** The worker image for that commit failed to
build or does not pull anonymously. Read the newest run:

```bash
gh run list -R noncelogic/estate-gitops -w worker-image.yml -L 5
```

Fix the build or the package, then **dispatch a new build yourself** with the same inputs and
check that it succeeds:

```bash
gh workflow run worker-image.yml -R noncelogic/estate-gitops -f base=<the pin's sortyard image by digest> -f sortyard_commit=<the full sortyard commit>
```

The follower does not do this for you: it dispatches a build only when no run named
`worker image for sortyard <commit> on <base>` exists, and when the newest such run has failed it
reports that failure again. A new dispatch gets the same name and a higher run id, so it becomes
the newest; it builds from estate `main` as it is now (re-running the old run would reuse the
old workflow commit). Once it succeeds, the next follower run pins its image and lifts the
hold.

**A ghcr.io package is private.** The cluster pulls with no credential, so a new package must be
public. GHCR has no API to change container visibility: an org admin sets it once in the
package settings. Check with:

```bash
gh api /orgs/noncelogic/packages/container/walwarden-worker --jq .visibility
```

**A model credential is out of capacity.** A Job that reports `capacity` is rerun at once on the
next usable credential (`<job>-f1`, `-f2`). When every credential is out, the item waits on the
need `model-capacity` until the reported reset plus 5 minutes (1 hour if no reset was given, at
most 7 days), then preflights again. Writing a fresh credential ends the wait. Settings › API keys
in the console shows which are out and until when. See
[budget and capacity](components/15-budget-and-capacity.md).

**A Job is not deleted (R4).** A Job is deleted only after its push report, result and log are
collected. Do not clear finalizers or delete worker Jobs by hand: that breaks
[R4](doctrine.md#r4-collect-before-delete). Jobs from kernels before 34caa697 have no witness;
#324 (installed at rev 167) counts those as collected.

**A follower install failed.** It is rolled back and not retried. After fixing the cause, clear
the marker so the next run retries:

```bash
kubectl --context pegasus-k3s-01 -n sortyard patch configmap sortyard-follower-status --type=json -p '[{"op":"remove","path":"/data/failed_estate_commit"}]'
```

**The follower's RBAC must change.** A change to estate `follower-rbac.yaml` (for example a new
namespace or verb) needs a cluster admin to apply it before the install that needs it.

**Break-glass: the install is down.** Roll back with Helm, then suspend the follower so it does
not reinstall:

```bash
helm --kube-context pegasus-k3s-01 -n sortyard rollback sortyard <revision> --wait
```

```bash
kubectl --context pegasus-k3s-01 -n sortyard patch cronjob sortyard-follower -p '{"spec":{"suspend":true}}'
```

Rollback floors (revisions below which a rollback breaks credentials, R4 collection or the state
table) are listed in the estate README, "Rollback". If Sortyard cannot take its own fix, file a
GitHub issue labelled `sortyard-down` (in sortyard/sortyard for a Sortyard fault, in
estate-gitops for an install fault).

**A check never reports.** Lane checks must run on `runs-on: onprem` (ARC runners in estate
`arc-onprem/`). A check pinned to another pool never reports and the item waits on it.

**A worker Job paired with the other release's worker.** If the kernel restarts between Helm's
ConfigMap update and its Deployment update, a Job can start with the other release's worker
image. This is a known window, tracked as SORTYARD-291 `sy-worker-from-kernel-release`.

## Onboarding a new repository

Follow [`docs/onboarding-checklist.md`](../onboarding-checklist.md) before the first real item
on a new lane: CI runs the user-flow tests on every change, a fail-on-base guard that fits the
repo's layout, and the project agent layer (`AGENTS.md` and conventions in the repo).
