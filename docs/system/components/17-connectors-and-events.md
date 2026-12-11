# 17. Connectors and events

**Checked against:** sortyard `c8cd61d4` (2026-12-10). **State:** partial; polling, no event bus.

## What it owns

Talking to the outside: GitHub and CI, and in the vision every event source jobs react to,
outbound actions and notifications, and the MCP tools jobs may use, in one registry.

## Surface

- **GitHub:** the lane adapter [`lane/github.py`](../../../src/sortyard/lane/github.py): the `GitHub` port, an HTTP client signing
  GitHub App tokens (SY-DEC-008), and the owners `ci-adapter` ([`CiAdapter`](../../../src/sortyard/lane/github.py#L730))
  and `merge-adapter` ([`MergeAdapter`](../../../src/sortyard/lane/github.py#L1000)), plus
  [`RepositoryProbe`](../../../src/sortyard/lane/github.py#L1154) for needs.
- **Several Apps** ([`services/github_apps.py`](../../../src/sortyard/services/github_apps.py), SY-DEC-022): `SORTYARD_GITHUB_APP_ID`,
  `SORTYARD_GITHUB_APP_KEY_FILE`, and `SORTYARD_GITHUB_APPS` (a list of
  `{name, app-id, key-file, repositories}`). Each repository's calls are made as the App that
  names it; an exact repository name beats an `owner/*` pattern; ambiguity is refused at start.
- **CI provider status:** [`services/ci_status.py`](../../../src/sortyard/services/ci_status.py) reads githubstatus.com for Actions, so an
  outage parks items in `waiting-on-ci` instead of failing them.
- **Check output:** [`services/check_output.py`](../../../src/sortyard/services/check_output.py) ([4](04-synthetics.md)).
- **Findings filed:** [`services/findings_filed.py`](../../../src/sortyard/services/findings_filed.py) files each finding a merged item left open
  as a backlog entry holding references only (R7), idempotent through a `findings-filed` ledger
  event.
- **Red-main** ([4](04-synthetics.md)) and **OTLP export** ([4](04-synthetics.md)).
- **Not present:** a webhook receiver, an event bus, `listEvents`/`streamEvents` (spec only),
  notification channels, a connector registry, MCP tool access for jobs.

## How it works today

Everything is polled. The kernel's observer asks each open stay's owner every 15 s; the CI
adapter reads the pull request's checks; the merge adapter merges only the reviewed commit, and
three GitHub refusals of one head in a row become a finding; red-main polls default branches every 30 s on the estate. The
code says it plainly: "There is no webhook receiver, so everything is poll-shaped."

## Built versus vision

Built: GitHub and CI through the lane adapter, several Apps, OTLP export. Not built:

- an event bus and webhooks (events in);
- notifications (events out): SY-DEC-042 designs a channel port outside the kernel with one-tap
  answers; nothing of it is in the code (SORTYARD-320 to 329);
- one connector registry for events in, actions out and tools into jobs, with credentials
  resolved per job like model credentials (SORTYARD-335, from the 2026-12-11 roadmap);
- triggers that start jobs from events and schedules (SORTYARD-334).

**Not verified:** which Apps and repositories the estate configures.

## Doctrine

R7 (filed findings hold references only), R8 and R9 via the brief and the kept log.

## Decisions and board

- SY-DEC-008, SY-DEC-010, SY-DEC-014, SY-DEC-022, SY-DEC-040 (event-driven lifecycle),
  SY-DEC-042 (notifications, not built).
- Board: SORTYARD-335, SORTYARD-334, SORTYARD-320 to 329.
