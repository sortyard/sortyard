# 1. Job runner

**Checked against:** sortyard `c8cd61d4` (2026-12-10). **State:** built.

## What it owns

Running one build, fix or review to completion in isolation, as one Kubernetes Job: start it,
stop it at its limit, collect its results and log, and delete it only after that. It also mints,
refreshes and revokes each Job's GitHub token, and starts failover Jobs when a credential runs
out of capacity.

## Surface

- **In:** a dispatch from the workflow (item, stage, spec, dispatch number, limit), plus the
  lane and the worker config (`kernel.worker.*`, `kernel.workers.*` in
  [`charts/sortyard/values.yaml`](../../../charts/sortyard/values.yaml)).
- **Out:** an outcome to the workflow, the push report and the sealed use record (from
  termination messages), audit entries `push`, `report`, `use`, `delete`, the kept log
  (`job_log`, `job_log_line`), and the Job's trace facts (`trace_job`).
- **Kubernetes objects per Job:** the Job (`backoffLimit: 0`, `activeDeadlineSeconds` = the
  stay's limit, no TTL), a brief ConfigMap, a token Secret, an immutable copy of the chosen
  credential labelled `sortyard.io/credential`, all owned by the Job; a pod finalizer
  `sortyard.dev/collect`. Named `sy-<hash>-<dispatch>`, failovers `-f1` … `-f16`.
- **Containers:** `clone` (init; holds the token), `agent` (no token; the agent command),
  `push` (holds the token; pushes and reports), `witness` (holds the start key; seals use).
- **Kernel RBAC:** create, get, list, patch, delete on Jobs; list and patch on pods; get on
  pod logs; create and delete on ConfigMaps; create, get, patch, delete on Secrets
  ([`charts/sortyard/templates/kernel.yaml:87`](../../../charts/sortyard/templates/kernel.yaml#L87)).
- **Read:** `getItemLog`, CLI `sortyard logs ITEM`.

## How it works today

1. **Launch.** [`Launcher._start`](../../../src/sortyard/lane/worker.py#L1947) mints a per-attempt start key, builds the
   brief and the manifest ([`manifest`](../../../src/sortyard/lane/worker.py#L1095)) and calls
   [`KubeJobs.launch`](../../../src/sortyard/lane/jobs.py#L417), which creates the Job (a 409 means it already exists),
   then its ConfigMap, token Secret and credential copy.
2. **clone** ([`clone`](../../../src/sortyard/services/worker.py#L675)) clones into a bare `state` clone and a separate
   workspace, checks out the item's branch when it holds earlier work (SY-DEC-037) or the base,
   and writes the sealing key to the memory volumes for `agent` and `push`.
3. **agent** runs the command (see [3 Runtime harness](03-runtime-harness.md)) and seals its
   exit status and answer in the `agent-done` sentinel with the per-Job key.
4. **witness** ([`witness`](../../../src/sortyard/services/worker.py#L1397)) writes the sealed credential-use record to
   its own termination message before the agent starts (R2).
5. **push** ([`push`](../../../src/sortyard/services/worker.py#L1777), [`_report`](../../../src/sortyard/services/worker.py#L1798)) acts only
   on a sentinel with the right digest: exit 75 is a capacity outcome; a force-stopped run's
   work is recorded lost; exit 124 (stopped at the limit with work committed) is pushed and
   reported failed; a review's verdict is read; otherwise the work is fetched into the clean
   clone and pushed with `--force-with-lease`. The result goes to the termination message
   (the full result to the log too, R9).
6. **Observe.** [`Launcher.observe`](../../../src/sortyard/lane/worker.py#L2096) refreshes the token while the Job runs;
   when it ends it revokes the token, audits `acted` (push) and `used` (witness), and maps the
   result to an outcome. A capacity outcome fails over ([`_failover`](../../../src/sortyard/lane/worker.py#L2473)).
7. **Log.** [`LogCollector`](../../../src/sortyard/lane/joblog.py#L165) reads each container's log from its cursor,
   masks it with the one redaction, holds back lines that may continue a secret, and marks the
   Job drained once read to its end (2 MiB cap per dispatch). A vanished pod leaves the log
   `incomplete`.
8. **Delete (R4).** [`Launcher.release`](../../../src/sortyard/lane/worker.py#L2314) reads results fresh, requires
   every pod final and the log drained, then removes the finalizer from the pod versions it read
   ([`_release`](../../../src/sortyard/lane/jobs.py#L636)) and deletes. Unstarted Jobs are recorded; pre-finalizer Jobs
   need proof from the kept log.

Probe Jobs ([`probe_manifest`](../../../src/sortyard/lane/worker.py#L2705)) have no TTL and hold their pods with the
finalizer, as every Job does: a probe's step may stop waiting while its pod runs on, so it is
collected before delete like any other Job (its log read to its end, and its termination result
kept on its dispatch's log). Every observer pass also sweeps the lane, keyed on Jobs and not items
(`Launcher.sweep_lane`): each Job with the item label whose stay is closed or missing in PostgreSQL
is released under R4 when it is suspended with no pod ever counted (never started: audited, then
deleted with its brief and credential copy) or is a finished probe (collected first; one still running is kept until it ends). An ended or queued item, or an
item's end whose own sweep returned before a late create landed, is covered the same way.

## Built versus vision

The vision's row is met: Jobs with clone, agent, push and witness containers, collect before
delete, a kept log. What is not there:

- the job spec is assembled inside the kernel from worker config and the lane; there is no
  external, versioned job-spec object (that is SORTYARD-334, job definitions);
- no container resource requests or limits, and no NetworkPolicy, on worker Jobs;
- no stop or pause call: a Job ends by finishing, its limit, or deletion under R4.

Stale text elsewhere: [`charts/sortyard/values.yaml:286`](../../../charts/sortyard/values.yaml#L286) says `ttlSeconds` is how long a
finished Job is kept; no Job uses it. Two docstrings ([`lane/jobs.py:233`](../../../src/sortyard/lane/jobs.py#L233),
[`lane/worker.py:1611`](../../../src/sortyard/lane/worker.py#L1611)) still say the use record is the first line of push's message; it comes
from the witness.

## Doctrine

R1 (environment built in `manifest`), R2 (witness), R3 (immutable copy, seal check), R4
(release), R5 (`_report`), R9 (full result in the log). See [Doctrine](../doctrine.md).

## Decisions and board

- SY-DEC-012 (sealed sentinel, per-Job key), SY-DEC-028 (4).1 (use evidence), SY-DEC-031
  (stored credentials, failover), SY-DEC-037 (a stopped build keeps its work), SY-DEC-040 (the
  job as primitive), SY-DEC-044 (estate worker image). See the [decisions index](../decisions.md).
- Board: SORTYARD-282 (R4 pre-gate Jobs, done, #324), SORTYARD-285 (exec window, #338, merged,
  not installed), SORTYARD-291 `sy-worker-from-kernel-release`, SORTYARD-334
  `sy-job-definitions-triggers`.
