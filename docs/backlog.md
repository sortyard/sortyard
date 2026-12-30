# Backlog

Work is written down, ranked and admitted in Sortyard itself (SY-DEC-021), through
`/v1/workspaces/{workspace_id}/backlog`. `sortyard-backlog` is its command line, a client of
the API only. It reads `SORTYARD_URL` (the API base), `SORTYARD_WORKSPACE` and
`SORTYARD_TOKEN`, and never prints the token. It exits 0 when done, 1 when the API refused
and 2 for a usage error; `--json` (before the command) prints the API's answers as JSON.

An entry file is YAML or TOML (`.toml`):

```yaml
id: app-login-rate-limit           # the id the item is admitted under
project: proj-app
title: Rate-limit the login form
spec:
  runner: platform                 # who takes it: platform, local-agent, or ask
  outcome: A sixth failed login in a minute is refused with 429.
  acceptance:
    - {test: tests/test_login.py, name: test_rate_limit}
lane: example                      # optional, like repository, base, risk_tier,
repository: acme/app               # blocked_by and source
```

```sh
export SORTYARD_URL=http://127.0.0.1:8080 SORTYARD_WORKSPACE=ws-acme SORTYARD_TOKEN=...
sortyard-backlog add entries/*.yaml     # per file: created, same, or the refusal
sortyard-backlog list --project proj-app        # rank, id, state, lane, title [item state]
sortyard-backlog rank app-login-rate-limit --top  # or --before X, --after X, --bottom
sortyard-backlog admit app-login-rate-limit --need secret:APP_DEPLOY_TOKEN
sortyard-backlog show app-login-rate-limit      # the entry as YAML, with `admittable`
sortyard-backlog unpickable --project proj-app  # entries with no spec.runner (a report)
sortyard-backlog drop app-old-idea --reason "superseded by app-login-rate-limit"
```

The backlog refuses (422, naming `spec.runner`) an entry whose lane runs no runner matching its
`spec.runner`, a missing one included, or whose lane has no capability file here; a lane's
runners are its capability file's `runners` (platform and local-agent when left out; `ask`
only when listed). The one exception is a parked entry: `spec.parked` true or a reason (or the
findings filer's `held`) is accepted without a runner, is never admitted by the feeder, and
reads as not admittable until it is unparked. A read of one entry says whether it is
`admittable` and, when not, why (`admittable_reasons`: runner, blocked_by, refusal, ...).

`admit` prints the item, or the admission's reasons; its `--lane`, `--repository`, `--base`
and `--risk-tier` override the entry's for this admission.
