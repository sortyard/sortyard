# 4. Synthetics

**Checked against:** sortyard `c8cd61d4` (2026-12-10); estate-gitops `a45ec8b`. **State:**
partial.

## What it owns

Seeing what happened: one trace per item with a span per stay and per Job, the kept Job logs,
per-command-class stats, check-run durations and failed-check reads, the red-main observer, and
the phase-1 exit report. Canaries and the 4-hourly report live outside this repo.

## Surface

- **Config:** `OTEL_EXPORTER_OTLP_ENDPOINT` (or `…_TRACES_ENDPOINT`), `OTEL_EXPORTER_OTLP_HEADERS`,
  `SORTYARD_OTLP_PROXY`; chart `observability.otlpEndpoint`, `observability.otlpProxy`. The estate
  sends to SigNoz (`https://signoz.ts.noncelogic.com`) through the tailnet proxy.
- **Spans:** root `sortyard.item`, `stay <state>`, `job <mode>`; resource
  `service.name=sortyard-kernel`. Attributes `sortyard.item.*`, `sortyard.stay.*`,
  `sortyard.job.*`, `sortyard.harness.*` (provider, model, effort, limits) and
  `sortyard.agent.*` (the stats) ([`lane/traces.py`](../../../src/sortyard/lane/traces.py)).
- **Tables:** `trace_job`, `trace_sent`, `trace_part_sent`, `job_log`, `check_run_duration`,
  `check_run_read`.
- **API:** `getItemLog`; `getItem` returns `trace_id`. `listEvents`, `getEvent` and
  `streamEvents` are in the spec but not served.
- **CLIs:** `sortyard-exit-report`, `sortyard-red-main`, `sortyard logs`.

## How it works today

- **Trace ids are derived**: the trace id is a hash of workspace and item, span ids likewise,
  so any component can compute them. The trace id is also kept on each Job log
  (`job_log.trace_id`, migration 0027) so a log links to its trace ([`kernel/trace_ids.py`](../../../src/sortyard/kernel/trace_ids.py)).
- **Exporter** ([`telemetry.py`](../../../src/sortyard/telemetry.py)): standard library only, OTLP/HTTP JSON, a bounded outbox of
  4096 spans sent in batches every 5 s; failed batches are requeued. Attributes are names,
  numbers and booleans only; a string is kept only if the redaction leaves it unchanged. No
  endpoint, no spans.
- **What is recorded:** [`lane/traces.py`](../../../src/sortyard/lane/traces.py) inserts a `trace_job` row when a Job is created and
  its end (outcome, finding counts, stats) from the termination message; `TraceExporter` sends
  each finished stay and Job span while the item runs, and the root when it ends.
- **Live progress and per-command-class numbers** come from the estate agent in the worker
  image (one progress line per tool call; calls, seconds and failures per class `pytest_all`,
  `pytest_files`, `git`, `build`, `lint`, `other`). Sortyard receives and exports them.
- **Job logs:** masked and kept per dispatch ([1 Job runner](01-job-runner.md)).
- **Check output** ([`services/check_output.py`](../../../src/sortyard/services/check_output.py)): the failed checks' conclusion, summary and
  log tail (up to 5 checks, 100 KB) for the fix brief, cached in `check_run_read`.
  `check_run_duration` (per repository) sets the checking limit.
- **Red-main observer** ([`services/red_main.py`](../../../src/sortyard/services/red_main.py)): outside the kernel, an API client. For each
  watched lane repository it reads the newest finished default-branch run of each workflow; a red
  one is answered by one triage item (`admitItem`), a later red is added as evidence, a green
  before merge withdraws the item. It keeps no state; item ids derive from the run. The estate
  runs it for lane `canary` every 30 s.
- **Exit report** ([`report/exit_report.py`](../../../src/sortyard/report/exit_report.py)): for one project and window, the longest run of
  merged items with no request and no operator action (the phase-1 exit measure).
- **Canaries** and **the 4-hourly report**: see [Operations](../operations.md#canaries).

## Built versus vision

Built: traces per stay and Job in SigNoz, live progress lines, per-command-class time and
failures, kept logs, red-main. Not built or not running:

- **metrics, first slice only**: OTLP metrics beside the traces (`telemetry.Meter`:
  `sortyard.stay.duration`, `sortyard.job.count`, `sortyard.agent.tokens`,
  `sortyard.item.ended`); no Prometheus endpoint, and admission refusals, escalations, fix
  rounds and hand-backs are not metrics yet (later slices of SY-DEC-036 item 13; SORTYARD-330);
- **no exception reports** (SY-DEC-032's error-source port is a design);
- **no event read API** (`listEvents`/`streamEvents` unserved);
- the canary is run by hand; **the 4-hourly report has not run since 2026-12-09**;
- hand actions per merged item and merges per lane-hour are not measured (SORTYARD-300, 314).
- **Not verified:** that SigNoz is receiving spans today.

## Doctrine

R4 (a Job attempt is recorded before failover or cleanup can delete it; logs drained or marked
incomplete), R9 (full result in the kept log). Secret masking of logs and trace attributes is
the one redaction ([`redaction.py`](../../../src/sortyard/redaction.py)).

## Decisions and board

- SY-DEC-014 (red-main outside the kernel), SY-DEC-018 and SY-DEC-020 (Walwarden release
  canaries), SY-DEC-032 (product errors, design),
  [`red-run-policy.md`](../../decisions/red-run-policy.md) (SORTYARD-315, analysis).
- Board: SORTYARD-330, SORTYARD-300 `sy-hand-actions-metric`, SORTYARD-314 `sy-lane-hour-rate`.
