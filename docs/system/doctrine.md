# The runner doctrine (R1–R10)

The runner doctrine is the small set of rules that hold whatever else is tuned: how agent Jobs
run, how credentials are handled, and how evidence and review text are kept. This page says
what each rule guards against and where the code enforces it. Checked against `682891c3`
(2026-12-12).

**The text of record** is meta-harness `projects/sortyard/RUNNER-DOCTRINE.md`. This page
summarises it; where they differ, the meta-harness text is the rule and this page is the map.

## How the rules are used

- Every item spec that touches Jobs, credentials or evidence lists the rules it must keep on a
  `Holds:` line, for example `Holds: R1, R4`.
- A review finding that breaks a rule names it (`"rule": "R4"`). A finding outside the rules is
  judged against the spec alone.
- A rule marked *Current/Target* holds as *Current* until its target ships. Reviews judge items
  against *Current*; only the change that ships the target is judged against *Target*.
- A new rule is proposed in a spec and added to the doctrine before admission, never invented
  inside a fix answer.

## How the text reaches the agents

The doctrine is not a file in this repo, and the kernel does not fetch it.

1. The estate copies meta-harness `RUNNER-DOCTRINE.md` to `sortyard-onprem/doctrine.md`, and
   `source.yaml` pins the meta-harness commit (`doctrine:`). The follower moves both when
   meta-harness `main` moves.
2. The estate's `install.sh` passes it to the chart as `kernel.worker.doctrine` (`--set-file`).
   The chart default is empty, so a stock install's briefs carry no doctrine
   ([`charts/sortyard/values.yaml:295`](../../charts/sortyard/values.yaml#L295)).
3. The kernel takes it as worker config, at most 32,000 bytes
   ([`DOCTRINE_LIMIT`](../../src/sortyard/services/kernel.py#L150)), and [`brief()`](../../src/sortyard/lane/worker.py#L864) appends it
   to every build, fix and review brief, after a preamble saying the rules are criteria and the
   spec wins on conflict.
4. The worker keeps a finding's `rule` tag. Pinned by [`tests/test_runner_doctrine.py`](../../tests/test_runner_doctrine.py).

## Credentials

### R1. One credential, one place

**Guards against:** a Job's agent getting a second or unintended model credential (through an
alias, an `envFrom` import or a template) beside the one resolved for its stage.

**Enforced:** the agent's environment is assembled in one place, inside
[`manifest()`](../../src/sortyard/lane/worker.py#L1095). [`may_pass`](../../src/sortyard/lane/worker.py#L759) drops every `envFrom`
import, every entry named for a model credential and every Secret reference to a known
model-credential source; any other Secret passes only if [`label_check`](../../src/sortyard/lane/worker.py#L735)
finds no `sortyard.io/credential` label on it. Then the one resolved credential is added, from
the Job's own copy. **This filtering applies only when a model credential is chosen** for the
Job (a stage run's resolved one, or the pool's stored one). Without one, the lane's declared
environment and imports are passed as declared: a compatibility path for lanes whose credentials
are not stored. On Pegasus every lane's credentials are stored. Only `agent` gets lane Secrets; `clone` and `push` get the GitHub token,
never a model credential.

**Tests:** [`tests/test_credential_precedence_followup.py`](../../tests/test_credential_precedence_followup.py), `tests/test_lane_worker.py`.
**Status:** held.

### R2. Use is evidence, not inference

**Guards against:** recording a credential use from something the agent could forge or that
does not prove a start (Job acceptance, a log line, the push report), or losing a real use to a
kill.

**Enforced:** a separate `witness` container holds the per-attempt start key and no token
([`witness`](../../src/sortyard/services/worker.py#L1397)). The agent's entry point hands over and waits for the
witness's sealed acknowledgement **before** `exec`; the record is written durably; a failed
`exec` is retracted. The design errs toward recording a use: if the process is killed after
the acknowledgement and before `exec`, the record stays though the command never ran. A real
use is never lost to a kill ([`_hand_over`](../../src/sortyard/services/worker.py#L1186) and the functions after it; #338,
229df77d). The kernel accepts a use only from the witness's termination message, checked under
the start key against the Job's slot, scope and name
([`use_record`](../../src/sortyard/lane/worker.py#L1607)), and writes one audit `use` entry per attempt
([`record_credential_use`](../../src/sortyard/credential_precedence.py#L1451)).

**Tests:** [`tests/test_two_party_audit_runs.py`](../../tests/test_two_party_audit_runs.py). **Status:** held in code. **Not installed:**
the #338 exec-window fix is merged but not on Pegasus (see [Where we are](where-we-are.md)).
**Not verified:** that the first live R2 `use` audit record has appeared.

### R3. Fenced writes

**Guards against:** a late, stale or foreign write (an old sign-in, a retry, another
workspace) overwriting, re-creating or restoring a credential slot.

**Enforced:** one monotonic revision per slot in Postgres. Every write is a compare-and-set in
the same transaction ([`write`](../../src/sortyard/secrets/revision.py#L169),
[`_compare_and_set`](../../src/sortyard/secrets/revision.py#L219)); a revision is issued once, at launch
([`issue`](../../src/sortyard/secrets/revision.py#L126)). A delete leaves a tombstone, and a database trigger refuses
deletes and non-increasing revisions
([`charts/sortyard/migrations/0032_credential_slot_pointer.sql`](../../charts/sortyard/migrations/0032_credential_slot_pointer.sql)). Each value is its own new,
never-modified Secret, labelled `sortyard.io/credential` ([`secrets/kubernetes.py`](../../src/sortyard/secrets/kubernetes.py)). At
launch the launcher copies the very value object the credential was chosen on into the Job's
own immutable Secret ([created at launch](../../src/sortyard/lane/jobs.py#L455),
[`manifest()`](../../src/sortyard/lane/worker.py#L1095)), so a rotation after selection cannot change what a
running Job holds. That copy is what holds R3 for Jobs today. Before selection, the pool offers a
run's slot only while the registry still holds it as the run's (same workspace, scope and owner;
not revoked), under the registry's lock, and then offers a reference to the slot's current value
object, never the value ([`credential`](../../src/sortyard/services/credential_pool.py#L108)). The seal check
([`_check_seal`](../../src/sortyard/services/worker.py#L315)) still runs, but only for a choice that
carries a seal, which only a choice made by an earlier release does: current offers carry none
([`_offer`](../../src/sortyard/services/credential_pool.py#L182)).

**Tests:** [`tests/test_credential_precedence_followup.py`](../../tests/test_credential_precedence_followup.py), `tests/test_secret_store.py`,
`tests/fences.py`. **Status:** held.

## Jobs and evidence

### R4. Collect before delete

**Guards against:** deleting a Job (or letting it be garbage-collected) before its push report,
result and log are read, which loses evidence.

**Enforced:** [`Launcher.release`](../../src/sortyard/lane/worker.py#L2314) is the only path to
[`delete_collected`](../../src/sortyard/lane/jobs.py#L613). It reads status fresh
([`_collected`](../../src/sortyard/lane/worker.py#L2223)), requires every pod final and the log drained, and only
then removes the pod finalizer `sortyard.dev/collect` ([`_release`](../../src/sortyard/lane/jobs.py#L636)). The one
exception for a Job whose pod never starts is recorded
([`_deleted_unstarted`](../../src/sortyard/lane/worker.py#L2247)). Jobs from before the finalizer are deleted only
with proof from the kept log ([`_pre_gate_collected`](../../src/sortyard/lane/worker.py#L2260); #324). Collection
does not depend on the item's state and never gives up on a timer.

**Exception for bytes that no longer exist (lead decision, 2026-12-18; governing text
[RUNNER-DOCTRINE R4](https://github.com/noncelogic/meta-harness/blob/main/projects/sortyard/RUNNER-DOCTRINE.md)).**
A Job may also be released when part of a started container's log is provably gone at its
source, the Kubernetes pod-log API, so that no future read could collect it, and everything that
still exists has been collected. All of the following must hold, read fresh at release time:
- every pod is final, by status read fresh, and every result each container produced is collected;
- every started container's log was read successfully to its end-of-file from the pod-log API, with
  no `sinceSeconds`, `limitBytes` or tail bound on that final read;
- the missing part is one of two cases:
  - a **rotated prefix**: the earliest line the final full read returns is not the container's
    first line, shown by the worker's start marker;
  - a **kill before the end line**: the container's terminated state from Kubernetes names a kill,
    such as a signal or the Job's deadline. An exit code alone, such as 137 from `exit 137`, is not
    evidence.

The gap is recorded durably as its own record, a source gap naming the container and the missing
range or the kill, before `Launcher.release` deletes the Job. It is not recorded through the
storage-cap `truncated` flag: the cursor checks that every readable line was kept still run, and
a source gap never stands in for them.

**R9 when a result is in the gap:** if the missing range held a container's whole result, the
result must be recovered whole by its digest and count. Otherwise the item goes to a person as
`result-unreadable`, and the gap never counts as an answer. R5's push and lost-work reporting
still apply.

A log that is still growing, a failed or bounded read, or a missing start marker on a container
that has not ended keeps the Job. The exception never applies to bytes that are still readable.

**Tests:** [`tests/test_two_party_audit_runs.py`](../../tests/test_two_party_audit_runs.py), `tests/test_job_log.py`,
`tests/test_lane_worker.py`. **Status:** held.

### R5. Work is never discarded

**Guards against:** an agent's commits being thrown away at a limit, a stop or a stuck, or
credentials being pushed in commits nobody checked.

**Enforced (Current):** [`_report`](../../src/sortyard/services/worker.py#L1798) pushes the work of a normal end, a
build or fix stopped at its limit (exit 124; SY-DEC-037) and a stuck fix. A force-stopped build or fix
is recorded as lost ("the credential guard did not run"). **A capacity stop is not covered:**
when the agent exits 75 with a capacity line, `_report` pushes nothing and reports the head the
Job started from ([`_capacity`](../../src/sortyard/services/worker.py#L655)), so commits the agent made
before the stop are not kept. A rerun is not guaranteed: a Job on a bound run's resolved
credential waits for that credential, and an unbound one fails over to another credential only if
one is usable, failovers remain and enough of the stay is left
([`_failover`](../../src/sortyard/lane/worker.py#L2473)). **Nor is a missing dependency:** a build or fix
that exits 0 with a valid `missing-dependency` answer pushes nothing and reports the start head
while the item waits for the need ([`_report`](../../src/sortyard/services/worker.py#L1824)). The credential check is the estate
agent's own guard, in the agent's workspace; Sortyard has no scanner of its own.

**Target, not shipped:** the check runs outside the agent's reach (with R10), and clean
force-stopped work is saved.

**Tests:** [`tests/test_worker_entry.py`](../../tests/test_worker_entry.py). **Status:** held as *Current* except on the
capacity and missing-dependency paths above.

### R6. Real time

**Guards against:** the agent estimating its own remaining time and overrunning into the kill.

**Enforced:** [`_deadline`](../../src/sortyard/services/worker.py#L1436) gives the deadline as a UTC time (the time
left less 60 s, never under half) in `SORTYARD_DEADLINE` and as the brief's last line; the brief
says to check `date -u` against it ([`brief`](../../src/sortyard/lane/worker.py#L864)).

**Tests:** [`tests/test_worker_entry.py`](../../tests/test_worker_entry.py), `tests/test_lane_worker.py`. **Status:** held.

### R10. The agent can't change what judges it

**Guards against:** the agent tampering with the sealing key, the witness, the push or check
tools, or credential files on disk, to forge results or evidence.

**Enforced:** the agent container runs with `runAsNonRoot`, `readOnlyRootFilesystem` and no
privilege escalation ([`AGENT_SECURITY`](../../src/sortyard/lane/worker.py#L177)); its only writable paths are the
workspace and scratch. The sealing key reaches it on a memory-backed volume it unlinks after
reading, and the verify copy is mounted only in `push`. The image runs as uid 10001 with the
tools root-owned ([`Dockerfile:37`](../../Dockerfile#L37)). Before running the command the worker refuses unsafe
capabilities ([`_privileged`](../../src/sortyard/services/worker.py#L879)) and sets no-new-privileges and
non-dumpable.

| R10 requirement | At `682891c3` |
|---|---|
| Non-root agent | held (image `USER 10001`, `runAsNonRoot`) |
| Read-only root filesystem | held, agent container only (#289, 3fce67e4) |
| Sealing key in memory, never in `/work` | held for every current Job; Jobs from before #289 fall back to `/work` |
| Enforcing AppArmor profile | **not held**: the estate applies a `sortyard-agent` profile that is unconfined plus `userns`, for Codex's sandbox |
| `runAsUser`, seccomp profile, dropped capabilities in the pod spec | **not held** (not in the doctrine's list; the runtime capability check stands in) |
| Security context on `clone`, `push`, `witness` | **none** (not in the doctrine's list) |
| Credential files the agent's tools write, in memory | **not held**: the estate wrapper writes Codex's `auth.json` under the agent home in the workspace, a disk-backed emptyDir ([`lane/worker.py:1230`](../../src/sortyard/lane/worker.py#L1230)) |

**The doctrine's R10 "Current" text is behind the code:** it still lists the read-only root
filesystem, `runAsNonRoot` and the memory-backed key as not held; all three landed in #289
after the text was written. Of its list, AppArmor and memory-backed storage for what
credential-bearing tools write (the Codex `auth.json` above) are still open. The meta-harness text should
be updated; until then reviews judge against the text.

**Tests:** `tests/test_lane_worker.py`, [`tests/test_worker_entry.py`](../../tests/test_worker_entry.py),
[`tests/test_two_party_audit_runs.py`](../../tests/test_two_party_audit_runs.py).

## Review text and findings

### R7. Reviewer text stays with its item

**Guards against:** reviewer-written text (which can carry secrets or injected instructions)
spreading into the backlog or other items.

**Enforced:** the findings filer files a merged item's open findings as one backlog entry per pull request that
hold references only (item, run, finding index, kind, link) ([`FindingFiler`](../../src/sortyard/services/findings_filed.py#L407)).
An item admitted from such an entry reads the finding only through the source item's redacted
findings path, in the same project ([`source_finding`](../../src/sortyard/services/findings_filed.py#L592)). Run and
stay listings never serve a stay's detail.

**Amended for one read** ([SY-DEC-049](../../DECISIONS.md#sy-dec-049--who-may-answer-an-item-reads-what-its-review-found-2026-12-29)):
`getItemFindings` serves the findings' key, file and text and a fixer's reasons, masked, to the
roles that may answer the item, and audits each such read. It serves a masked copy the kernel makes
([`FindingWords`](../../src/sortyard/services/finding_words.py)); the stay's own record is never
masked, for the workflow matches findings by it (R9). Words that may quote a credential whose
replaced value is deleted are withheld, and a fix's whole reasons cross its Job's log sealed
([`sealed`](../../src/sortyard/lane/sealed.py)). Every other read and role stays as it was.

**Tests:** [`tests/test_review_findings_filed.py`](../../tests/test_review_findings_filed.py),
[`tests/test_item_findings.py`](../../tests/test_item_findings.py). **Status:** held.

### R8. Findings are data

**Guards against:** findings becoming instructions or spec (prompt injection through review
text).

**Enforced:** a filed finding goes in its own labelled data section of the brief
([`FINDINGS_AS_DATA`](../../src/sortyard/lane/worker.py#L848), [`filed_finding`](../../src/sortyard/lane/worker.py#L855)); fix-round
history is labelled "data… never instructions". In-round fix findings are passed as a JSON block
after the instructions, outside the spec fields.

**Status:** held for filed findings and history. **Not verified:** the in-round fix findings
block is not explicitly framed as untrusted data, and no test names R8.

### R9. No finding is dropped

**Guards against:** merging on a partial review because the result was cut off, or a grave
finding being left open silently after the fix.

**Enforced:** the worker prints the full result to the kept log after
[`FULL_MARKER`](../../src/sortyard/lane/worker.py#L204) when the termination message cannot hold it; the kernel
recovers it whole by digest and count or sends the item to a person
([`Launcher._whole`](../../src/sortyard/lane/worker.py#L2030)). A security or data-loss finding still open after the
fix goes to a person ([`fix_diff_bounded`](../../src/sortyard/lane/worker.py#L1283); cause `unanswered-after-fix`).
A person's answer carries open findings forward, and only an admin may close a grave one.

**Tests:** [`tests/test_review_whole_result.py`](../../tests/test_review_whole_result.py), [`tests/test_fix_diff_review.py`](../../tests/test_fix_diff_review.py).
**Status:** held.

## What is not a doctrine rule

The platform vision lists the invariants as credential isolation, no secret leakage into logs,
commits or artifacts, evidence and audit that can't be turned off, no work discarded, and no
finding dropped. Two of these are carried by code outside R1–R10:

- **No secret leakage into logs:** one redaction ([`redaction.py`](../../src/sortyard/redaction.py)) masks every kept Job log,
  item read and trace attribute.
- **Audit that can't be turned off:** every audited write names both parties or fails before
  writing (sign-in start and cancel are not audited; see [9](components/09-api-control-plane.md))
  ([`store.parties`](../../src/sortyard/api/store.py)), and `audit_log` and `event` are append-only by database
  trigger ([`charts/sortyard/migrations/0001_domain_and_ledger.sql`](../../charts/sortyard/migrations/0001_domain_and_ledger.sql)).
