# Evidence and doctrine

**Checked against:** sortyard `10397b99` (main, 2026-12-11). **Components:** cross-cutting (no single component; the rules land in [1](../components/01-job-runner.md), [3](../components/03-runtime-harness.md), [9](../components/09-api-control-plane.md), [10](../components/10-harness-provider-interface.md), [13](../components/13-policy-and-identity.md))
**State:** partial. R1–R4, R6, R7 and R9 are held in code; R10 holds its *Current* text with targets open; R5 holds its *Current* text except that a capacity stop or a `missing-dependency` answer pushes nothing; R8 holds for filed findings and round history, not explicitly for in-round fix findings; the R2 exec-window fix is merged but not installed.

This subsystem is how Sortyard knows what happened in a Job without trusting the agent: the
sealed sentinel and witness record a Job leaves, the whole review result in the kept log, the
append-only ledger and audit log those are written to, the one redaction every read passes
through, and the runner doctrine (R1–R10) that says which of these must hold. The rules
themselves, what each guards against and their status are on [Doctrine](../doctrine.md); the text
of record is meta-harness `projects/sortyard/RUNNER-DOCTRINE.md`. This page maps each rule to
code, to the evidence it leaves, and to where that evidence is read.

## Boundary

**Inside:**

- sealing in the worker entry point: the sentinel digest ([`_digest`](../../../src/sortyard/services/worker.py#L874),
  [`_sealed`](../../../src/sortyard/services/worker.py#L1562)), the credential-use handover and the `witness` container
  ([`_hand_over`](../../../src/sortyard/services/worker.py#L1186) to [`witness`](../../../src/sortyard/services/worker.py#L1397)), the whole result line
  ([`FULL_MARKER`](../../../src/sortyard/services/worker.py#L204), [`full_line`](../../../src/sortyard/services/worker.py#L221)), approval evidence
  ([`_evidenced`](../../../src/sortyard/services/worker.py#L517)), the finding's rule tag ([`RULE`](../../../src/sortyard/services/worker.py#L528));
- reading that evidence in the kernel: [`use_record`](../../../src/sortyard/lane/worker.py#L1607), [`Launcher._audit`](../../../src/sortyard/lane/worker.py#L2179),
  [`Launcher._whole`](../../../src/sortyard/lane/worker.py#L2030), [`fix_diff_bounded`](../../../src/sortyard/lane/worker.py#L1283);
- the doctrine text in briefs: [`DOCTRINE_SAID`](../../../src/sortyard/lane/worker.py#L292), [`brief`](../../../src/sortyard/lane/worker.py#L864), the
  findings-as-data section ([`FINDINGS_AS_DATA`](../../../src/sortyard/lane/worker.py#L848));
- the one redaction: [`redaction.py`](../../../src/sortyard/redaction.py).

**Outside:**

- the credential store, fences and the resolved credential: [Credential manager](02-credential-manager.md);
- building the Job and running its containers, collecting and deleting Jobs: [Harness runner](03-harness-runner.md);
- the append-only tables, two-party audit and sign-in (including second-factor evidence,
  [`auth/evidence.py`](../../../src/sortyard/auth/evidence.py)): [Identity, policy and audit](09-identity-policy-audit.md);
- routing an unreadable result or a grave finding to a person: [Workflow management](05-workflow-management.md);
- findings, the backlog and item reads: [Task tracker](08-task-tracker.md);
- delivering the doctrine text to the chart, pod security fields and the k8s API: [Infrastructure integrations](14-infrastructure-integrations.md).

## Abstractions it provides

| Contract | What it promises | Code and API |
|---|---|---|
| **Sealed agent result** | The exit status, answer and stats `push` reports were written by the agent container's entry point, not by agent code: an HMAC under a per-Job key the agent command cannot read. A sentinel without that digest is a failed result. | [`_digest`](../../../src/sortyard/services/worker.py#L874), [`agent`](../../../src/sortyard/services/worker.py#L1464), [`_sealed`](../../../src/sortyard/services/worker.py#L1562), [`push`](../../../src/sortyard/services/worker.py#L1777) |
| **Use evidence** | A credential use is one record the `witness` container writes to its own termination message, sealed under the attempt's start key, before the agent's program is executed; retracted if `exec` fails. The kernel accepts only that record, checked against the Job's slot, scope and name. One audit `use` entry per attempt. | [`_carry`](../../../src/sortyard/services/worker.py#L1313), [`witness`](../../../src/sortyard/services/worker.py#L1397), [`use_record`](../../../src/sortyard/lane/worker.py#L1607), [`record_credential_use`](../../../src/sortyard/credential_precedence.py#L1451) |
| **Worker acts** | A Job's push (`pushed` head), report and the deletion of a never-started Job are audit entries read from that Job's own result, per pod, once per attempt. | [`worker_acts`](../../../src/sortyard/lane/worker.py#L1583), [`record_worker_acts`](../../../src/sortyard/credential_precedence.py#L1518) |
| **Whole review result** | Every finding of a review reaches the kernel: from the termination message when it fits, else from the kept log by digest and count; failing both, the item goes to a person. | [`Launcher._whole`](../../../src/sortyard/lane/worker.py#L2030); read as [`getItemFindings`](../../../spec/openapi.json#L17914) |
| **Approval with evidence** | An approve that does not list what it checked and what it ran is not an approval (SORTYARD-196). | [`APPROVAL_EVIDENCE`](../../../src/sortyard/services/worker.py#L247), [`_evidenced`](../../../src/sortyard/services/worker.py#L517) |
| **Kept log** | Each Job's container logs, masked as they are read, kept in Postgres with a completeness marker. | [`joblog.py`](../../../src/sortyard/lane/joblog.py), [`0026_job_log.sql`](../../../charts/sortyard/migrations/0026_job_log.sql#L24); read as [`getItemLog`](../../../spec/openapi.json#L18276) |
| **One redaction** | Every item read, kept log and proof-command tail is masked by one function; trace attributes that it would change are left out. | [`masked`](../../../src/sortyard/redaction.py#L79), [`handlers.redacted`](../../../src/sortyard/api/handlers.py#L2031), [`telemetry.is_name`](../../../src/sortyard/telemetry.py#L64) |
| **Doctrine in every brief** | Build, fix and review briefs carry the deployment's doctrine text after a preamble that makes the rules criteria and the spec win on conflict; a review finding keeps its `rule` tag. | [`brief`](../../../src/sortyard/lane/worker.py#L905), [`DOCTRINE_PLACE`](../../../src/sortyard/lane/worker.py#L287), [`_finding`](../../../src/sortyard/services/worker.py#L546) |

## Abstractions it depends on

| Contract | Provided today by |
|---|---|
| Containers in one pod that do not share a writable path for the result, with per-container termination messages the kubelet keeps | [Infrastructure integrations](14-infrastructure-integrations.md) (Kubernetes), Job shape from [Harness runner](03-harness-runner.md) ([`manifest`](../../../src/sortyard/lane/worker.py#L1095)) |
| A per-attempt start key and a resolved credential with its seal | [Credential manager](02-credential-manager.md) (selection, [`_check_seal`](../../../src/sortyard/services/worker.py#L315)) and the launcher |
| Append-only audit and event tables, and two named parties per write | [Identity, policy and audit](09-identity-policy-audit.md): [`store.record`](../../../src/sortyard/api/store.py#L454), [`store.parties`](../../../src/sortyard/api/store.py#L303) |
| A place to stop and ask a person | [Workflow management](05-workflow-management.md) (`result-unreadable`, `unanswered-after-fix`, `fix-diff-review`) |
| The doctrine text, pinned to a meta-harness commit | the estate install, as chart value `kernel.worker.doctrine` ([`values.yaml:295`](../../../charts/sortyard/values.yaml#L295)), loaded at most 32,000 bytes ([`DOCTRINE_LIMIT`](../../../src/sortyard/services/kernel.py#L150)) |

## Mechanics

### Where evidence is stored

| Store | Migration | Evidence in it | Read by |
|---|---|---|---|
| `sortyard.audit_log` | [`0001:111`](../../../charts/sortyard/migrations/0001_domain_and_ledger.sql#L111), append-only trigger [line 122](../../../charts/sortyard/migrations/0001_domain_and_ledger.sql#L122) | `use`, `push`, `report`, `delete` by the worker's account on behalf of the run's principal; every API mutation | No served read: `listAuditLog`, `getAuditLogEntry` are (design, not served). `listCredentials` reads the last writer of each slot ([`credentials.py:146`](../../../src/sortyard/api/credentials.py#L146)). |
| `sortyard.event` | [`0001:658`](../../../charts/sortyard/migrations/0001_domain_and_ledger.sql#L658), append-only [line 671](../../../charts/sortyard/migrations/0001_domain_and_ledger.sql#L671) | one per transition (decision question and answer, `fix_diff` places: [`_fix_diff`](../../../src/sortyard/kernel/ledger.py#L97)); escalations (`job_collection_pending`, `job_cleanup_refused`, `person_must_answer`) | [`getItemTimeline`](../../../spec/openapi.json#L17394) for item events (worker evidence cut, details redacted: [`_served`](../../../src/sortyard/api/handlers.py#L2076)); [`listProjectAsks`](../../../spec/openapi.json#L16024). Credential events (object kind `credential`) have no served read: `listEvents`, `getEvent` are (design, not served). |
| `sortyard.job_log`, `job_log_line`, `job_log_cursor` | [`0026_job_log.sql:24`](../../../charts/sortyard/migrations/0026_job_log.sql#L24) | masked container logs, including the `FULL_MARKER` line; completeness | [`getItemLog`](../../../spec/openapi.json#L18276); the kernel's whole-result read; R4's drained and collected checks ([`kernel/store.py:736`](../../../src/sortyard/kernel/store.py#L736)) |
| `sortyard.item_run` detail | [`0003:43`](../../../charts/sortyard/migrations/0003_kernel_items.sql#L43) | findings, held review, noticed findings | [`getItemFindings`](../../../spec/openapi.json#L17914), [`listItemRuns`](../../../spec/openapi.json#L17495), both through `redacted` |
| `sortyard.finding_words` | [`0061_finding_words.sql`](../../../charts/sortyard/migrations/0061_finding_words.sql) | the masked copy of a stay's findings, reasons and delivery review's reason (SY-DEC-049), written by the kernel ([`finding_words`](../../../src/sortyard/services/finding_words.py)) | [`getItemFindings`](../../../spec/openapi.json#L17914), for who may answer the item |
| `sortyard.credential_gone` | [`0061_finding_words.sql`](../../../charts/sortyard/migrations/0061_finding_words.sql) | which replaced credential values are deleted, and when (never a value), written by the collector ([`collect`](../../../src/sortyard/secrets/revision.py)) | the kernel's copy of findings, to withhold what can no longer be cleared |
| Pod termination messages | Kubernetes, not Postgres | the sealed result (`push`), the use record (`witness`) | the kernel only, before R4 lets the Job go |
| `sortyard.principal_session` | [`0019_session_second_factor.sql`](../../../charts/sortyard/migrations/0019_session_second_factor.sql) | whether a second factor was asserted at sign-in, or the waiver | sign-in evidence; see [Identity, policy and audit](09-identity-policy-audit.md) |

### The Job's evidence containers

```mermaid
flowchart LR
    subgraph Pod
        C[clone: token, start key] -->|seal key, memory volume| A[agent: no token, no key file]
        C -->|verify key, memory volume| P[push: token]
        A -->|sentinel with HMAC in workspace| P
        A -->|socket: launched, aborted| Wt[witness: start key only]
        Wt -->|sealed ack| A
    end
    P -->|termination message: result| K[kernel Launcher]
    Wt -->|termination message: used record| K
    P -->|log line FULL_MARKER| L[kept log]
    L --> K
    K --> AL[audit_log and event]
```

### R2 handover, main path

```mermaid
sequenceDiagram
    participant EP as agent entry point
    participant WI as witness
    participant AG as agent program
    participant PU as push
    participant K as kernel
    EP->>EP: refuse unsafe capabilities, check credential seal
    EP->>EP: read key, unlink it, prctl not dumpable and no new privs
    EP->>WI: connect to use-socket before agent code exists
    EP->>WI: launched mark keyed by start key
    WI->>WI: write sealed used record to own termination message, fsync
    WI-->>EP: sealed mark keyed
    EP->>AG: exec
    AG-->>EP: exit status and answer on attested stdout
    EP->>EP: write sentinel with HMAC digest
    EP->>WI: close connection, record stands
    PU->>PU: verify sentinel digest, push or read verdict
    K->>K: use_record checks seal, slot, scope, job
    K->>K: record_credential_use: one audit use per attempt
```

If `exec` raises after the seal, the entry point sends a keyed `aborted` mark and waits for the
witness's keyed `retracted` ack; the witness overwrites its message with `no-use`
([`_aborted`](../../../src/sortyard/services/worker.py#L1265)). The design errs toward recording: a kill between the ack and
`exec` leaves a record for a command that never ran.

### Rule by rule

Line links are to `10397b99`. "Pages" are the subsystem pages that carry the rule.

| Rule | Enforced in code | Evidence produced | Stored | Read | Pages |
|---|---|---|---|---|---|
| [R1. One credential, one place](../doctrine.md#r1-one-credential-one-place) | Agent env assembled once in [`manifest`](../../../src/sortyard/lane/worker.py#L1095); [`may_pass`](../../../src/sortyard/lane/worker.py#L759) drops `envFrom`, model-credential names and sources; [`label_check`](../../../src/sortyard/lane/worker.py#L735) passes a Secret only without the `sortyard.io/credential` label ([`CREDENTIAL_LABEL`](../../../src/sortyard/lane/jobs.py#L147)). Applies only when a model credential is chosen. | The Job's choice annotation [`sortyard.io/chosen`](../../../src/sortyard/lane/worker.py#L189) (argv and secrets as made); provider and model on the stay ([runtime.py:523](../../../src/sortyard/lane/runtime.py#L523)) | Job annotation (gone with the Job); stay detail in `item` / `item_run` | Kernel ([`_kept`](../../../src/sortyard/lane/worker.py#L2584)); `getItem`, `listItemRuns` for provider and model | [02](02-credential-manager.md), [03](03-harness-runner.md), [14](14-infrastructure-integrations.md) |
| [R2. Use is evidence, not inference](../doctrine.md#r2-use-is-evidence-not-inference) | Witness writes and seals ([`_carry`](../../../src/sortyard/services/worker.py#L1313)); entry point waits for the ack before `exec` ([`_await_sealed`](../../../src/sortyard/services/worker.py#L1231)); kernel reads only the witness message ([`use_record`](../../../src/sortyard/lane/worker.py#L1607)) | `{"outcome":"agent-started","used":{credential_id, credential_scope, run_id, stage, dispatch, attempt, job, seal}}` | Witness termination message, then audit `use` and its event (object `credential`) | Kernel; no served API read (see table above) | [02](02-credential-manager.md), [03](03-harness-runner.md), [09](09-identity-policy-audit.md) |
| [R3. Fenced writes](../doctrine.md#r3-fenced-writes) | Revision issued once ([`issue`](../../../src/sortyard/secrets/revision.py#L126)); compare-and-set per write ([`write`](../../../src/sortyard/secrets/revision.py#L169), [`_compare_and_set`](../../../src/sortyard/secrets/revision.py#L219)); DB trigger refuses non-increasing revisions and deletes ([`0032:53`](../../../charts/sortyard/migrations/0032_credential_slot_pointer.sql#L53)); each Job runs on an immutable copy of the value chosen ([`manifest`](../../../src/sortyard/lane/worker.py#L1132)); a Job on an earlier release's choice, which carries seal fields, refuses a mismatched seal ([`_check_seal`](../../../src/sortyard/services/worker.py#L315)) | Slot revisions and tombstones; audit `create`/`update` on the slot; a refused Job's failed result | `credential_slot`, `credential_value` (0032), `audit_log` | `listCredentials` (last writer); kernel | [02](02-credential-manager.md) |
| [R4. Collect before delete](../doctrine.md#r4-collect-before-delete) | [`Launcher.release`](../../../src/sortyard/lane/worker.py#L2314) is the only caller of [`delete_collected`](../../../src/sortyard/lane/jobs.py#L613); fresh read ([`_collected`](../../../src/sortyard/lane/worker.py#L2223)); pod finalizer [`sortyard.dev/collect`](../../../src/sortyard/lane/jobs.py#L77); pre-gate proof ([`_pre_gate_collected`](../../../src/sortyard/lane/worker.py#L2260)); item end waits ([runtime.py:531](../../../src/sortyard/lane/runtime.py#L531)) | Kept log marked complete and drained; audit `delete` with "its pod never started"; escalation events `job_collection_pending`, `job_cleanup_refused` | `job_log*`, `audit_log`, `event` | `getItemLog`; `getItemTimeline` (escalations) | [03](03-harness-runner.md), [04](04-job-orchestrator.md), [14](14-infrastructure-integrations.md) |
| [R5. Work is never discarded](../doctrine.md#r5-work-is-never-discarded) | [`_report`](../../../src/sortyard/services/worker.py#L1798) pushes a normal end, a build or fix stopped at exit 124 and a stuck fix; a capacity stop (exit 75) and a `missing-dependency` answer push nothing and report the start head; a force-stopped build or fix raises "its work is lost: the credential guard did not run" | `pushed` head on the result; audit `push`; failed result reason | `audit_log`; stay detail | Kernel; where the lost-work reason is shown to a reader is **Not verified** | [03](03-harness-runner.md) |
| [R6. Real time](../doctrine.md#r6-real-time) | [`_deadline`](../../../src/sortyard/services/worker.py#L1436) sets `SORTYARD_DEADLINE` and the brief's last line ([`_deadline_said`](../../../src/sortyard/services/worker.py#L1447)); [`brief`](../../../src/sortyard/lane/worker.py#L864) says to check `date -u` | None stored: the deadline is computed in the pod at run time | — | — | [03](03-harness-runner.md) |
| [R7. Reviewer text stays with its item](../doctrine.md#r7-reviewer-text-stays-with-its-item) | [`FindingFiler`](../../../src/sortyard/services/findings_filed.py#L407) files references only; [`source_finding`](../../../src/sortyard/services/findings_filed.py#L592) reads through the redacted findings path, same project | Backlog entries holding item, run, finding index, kind, link | backlog entries and their events | [`listBacklog`](../../../spec/openapi.json#L16616), [`getItemFindings`](../../../spec/openapi.json#L17914) | [08](08-task-tracker.md), [09](09-identity-policy-audit.md) |
| [R8. Findings are data](../doctrine.md#r8-findings-are-data) | Filed finding in its own section ([`filed_finding`](../../../src/sortyard/lane/worker.py#L855)); round history marked "data ... never instructions" ([worker.py:1003](../../../src/sortyard/lane/worker.py#L1003)); review told repository content is data ([line 1062](../../../src/sortyard/lane/worker.py#L1062)) | The brief text | Brief ConfigMap of the Job; how long it is kept is **Not verified** | Tests: [`test_review_findings_filed.py:622`](../../../tests/test_review_findings_filed.py#L622) | [03](03-harness-runner.md), [08](08-task-tracker.md) |
| [R9. No finding is dropped](../doctrine.md#r9-no-finding-is-dropped) | Whole result printed after [`FULL_MARKER`](../../../src/sortyard/lane/worker.py#L204) and recovered by digest and count ([`_whole`](../../../src/sortyard/lane/worker.py#L2030)); [`fix_diff_bounded`](../../../src/sortyard/lane/worker.py#L1283); decision step escalates `fix-diff-review` ([runtime.py:657](../../../src/sortyard/lane/runtime.py#L657)); admin-only grave closing in the shipped decision policy | Base64 whole-result line; `full` digest on the result; `fix_diff` places in the event; outcome `result-unreadable` or `unanswered-after-fix` with reason | `job_log_line`, `item_run`, `event` | `getItemFindings`, `getItemLog`, `getItemTimeline`, `listProjectAsks` | [05](05-workflow-management.md), [03](03-harness-runner.md), [08](08-task-tracker.md) |
| [R10. The agent can't change what judges it](../doctrine.md#r10-the-agent-cant-change-what-judges-it) | [`AGENT_SECURITY`](../../../src/sortyard/lane/worker.py#L177) (`runAsNonRoot`, `readOnlyRootFilesystem`, no escalation); key on memory volumes ([`SEAL_DIR`](../../../src/sortyard/lane/worker.py#L172), [manifest volumes](../../../src/sortyard/lane/worker.py#L1232)); [`_privileged`](../../../src/sortyard/services/worker.py#L879) refuses unsafe capabilities; `prctl` in [`agent`](../../../src/sortyard/services/worker.py#L1486); image `USER 10001` ([`Dockerfile:37`](../../../Dockerfile#L37)) | Pod spec; a refused run's failed result ("the agent container holds ...") | Job spec (gone with the Job); stay detail | Kernel | [03](03-harness-runner.md), [14](14-infrastructure-integrations.md) |

### The doctrine text

The kernel does not fetch the doctrine. The estate copies meta-harness `RUNNER-DOCTRINE.md`,
passes it to the chart as `kernel.worker.doctrine`, and the kernel loads it as worker config
([`kernel.py:173`](../../../src/sortyard/services/kernel.py#L173)). A stock install's value is empty and its briefs carry no
doctrine ([`test_runner_doctrine.py:67`](../../../tests/test_runner_doctrine.py#L67)). Each mode gets its own lead-in
([`DOCTRINE_SAID`](../../../src/sortyard/lane/worker.py#L292)); a review is told to tag a finding with `"rule": "R<n>"`, and the
worker keeps a tag matching `R[0-9]{1,2}` ([`_finding`](../../../src/sortyard/services/worker.py#L531)).

### Outside R1–R10

- **No secret leakage into logs:** [`masked`](../../../src/sortyard/redaction.py#L79) over kept logs ([`joblog.py:127`](../../../src/sortyard/lane/joblog.py#L127)),
  item reads ([`redacted`](../../../src/sortyard/api/handlers.py#L2031)) and the worker's proof tail; worker token counts
  ([`TOKEN_COUNTS`](../../../src/sortyard/redaction.py#L43)) are kept as numbers.
- **Audit that can't be turned off:** [`store.parties`](../../../src/sortyard/api/store.py#L303) refuses a write with an empty
  party; `audit_log`, `event`, `item_run`, `workflow`, `item_pin`, `item_input` refuse UPDATE or
  DELETE by trigger ([`sortyard.refuse`](../../../charts/sortyard/migrations/0001_domain_and_ledger.sql#L26)).
- **Sign-in evidence:** a second factor must be evidenced by the issuer's token under a configured
  rule ([`EvidenceRule.evaluate`](../../../src/sortyard/auth/evidence.py#L255)); tokens are verified with asymmetric
  algorithms only ([`jws.verify`](../../../src/sortyard/auth/jws.py#L110), [`signature.verify`](../../../src/sortyard/auth/signature.py#L109)). Owned by
  [Identity, policy and audit](09-identity-policy-audit.md).

## Intended use

- **Reviewers and the lead** read findings, logs and timelines to judge an item, and cite a rule
  in a spec's `Holds:` line or a finding's `rule`.
- **Auditors and the owner** use audit `use` and `push` entries to answer "which credential did
  this Job use, for whom" (today by database query; no served read).
- **Agents** receive the doctrine in their briefs as criteria.
- **Other subsystems** rely on the seals: the workflow trusts an outcome only through them, the
  credential manager counts use only through the witness.

## Doctrine it carries

All of R1–R10: see the table above. This page is the map from each rule to code and evidence.

## Failure modes and how they show

| Failure | API | Console | Board |
|---|---|---|---|
| Sentinel missing or digest wrong | Failed result "the agent-ended sentinel was not written by the worker's entry point" ([`_sealed`](../../../src/sortyard/services/worker.py#L1562)), push exits 1; the observed failed Job ends the stay at once through [`@ended`](../../../src/sortyard/kernel/item.py#L384) on the table's failure route, not at the stay's limit ([Job observation](../../../src/sortyard/lane/worker.py#L2144)) | Timeline | none |
| Agent's entry point killed after the launch, in a Job with a witness, with no sentinel there when its connection to the witness ends | The witness leaves an unsealed sentinel: failed result "the agent ended without a result, probably killed"; the use record stands. A sentinel sealed before the kill is read as usual; without a witness, push waits until the Job's deadline | Timeline | none |
| Witness not listening or not acking | Agent does not start: "the witness did not seal the credential-use record: the agent never ran" ([`_await_sealed`](../../../src/sortyard/services/worker.py#L1231)) | Timeline | none |
| Use record with wrong seal, slot, scope or job | Ignored: no `use` audit entry ([`use_record`](../../../src/sortyard/lane/worker.py#L1607)) | none | none |
| Whole result unreadable (log cut, digest or count mismatch) | Outcome `result-unreadable` with the reason; decision, then a person | Asks, where a view reads them | none |
| Grave finding open after the fix | Outcome `unanswered-after-fix`; escalated | Asks | none |
| Approve without `checked` and `evidence` | Failed result "the review approves with no ..." ([`_evidenced`](../../../src/sortyard/services/worker.py#L517)) | Timeline | none |
| Agent container holds an unsafe capability | Failed result naming it ([`agent`](../../../src/sortyard/services/worker.py#L1471)) | Timeline | none |
| Force-stopped build or fix | Failed result "its work is lost: the credential guard did not run" ([`_report`](../../../src/sortyard/services/worker.py#L1819)) | Timeline | none |
| Job results not collected at the item's end | Record step retried; escalation event `job_collection_pending` past the limit ([runtime.py:608](../../../src/sortyard/lane/runtime.py#L608)) | Timeline | none |
| Doctrine text over 32,000 bytes | Kernel config refused at load ([`kernel.py:175`](../../../src/sortyard/services/kernel.py#L175)) | none | none |

## Built vs designed

**Built:** everything in the rule table, with the gaps it names. R4's pre-gate proof is
SORTYARD-282 **Done**. Review answer sealing is SORTYARD-194 **Done**.

**Merged, not installed:** the R2 exec-window fix (`_await_sealed`, `_aborted` with keyed
retraction; PR #338). The board item SORTYARD-285 is **In Progress**; meta-harness
`projects/sortyard/FIX-CHECKLIST.md` says the install is held. **Not verified:** that a live R2
`use` audit record has appeared.

**Designed only, or open:**

- R5 *Target*: a credential check outside the agent's reach, and clean force-stopped work saved.
- R10: an enforcing AppArmor profile; memory-backed storage for credential files the agent's
  tools write (the Codex `auth.json` under the workspace); security contexts on `clone`, `push`,
  `witness` (see the table under [R10](../doctrine.md#r10-the-agent-cant-change-what-judges-it)).
- Doctrine as a versioned definition, and a harness adapter contract that carries it:
  SORTYARD-336 **Backlog**.
- Asks that pin the content hash of their material, sealed like other evidence: SORTYARD-340 **Backlog**.
- Connector credentials resolved with sealed use evidence (R1, R2): SORTYARD-335 **Backlog**.
- A served read of the audit log and events: `listAuditLog`, `getAuditLogEntry`, `listEvents`,
  `getEvent` (design, not served).

## Standing alone

As a separate service this subsystem would offer: a sealing protocol for "an untrusted process
ran and said X" (a keyed sentinel, a witness that records a start before `exec`), a
whole-result transport with digest recovery from logs, one redaction function, and the rule
catalogue as text a harness puts in its prompts. It would need from outside: a runtime that
isolates containers and keeps per-container termination messages, a key per attempt that the
agent cannot read, an append-only store with two-party writes, and a workflow that can stop and
ask a person. The roadmap's harness adapter contract (SORTYARD-336) would be its natural
interface: a harness that meets it meets R2, R5 and R10.
