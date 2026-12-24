# 3. Runtime harness

**Checked against:** sortyard `c8cd61d4` (2026-12-10); estate-gitops `origin/main` `a45ec8b`.
**State:** partial.

## What it owns

Turning a stay into a brief and running the configured agent command under a time limit: give
it its deadline, read its answer through an attested channel, seal its exit status, answer and
stats, and surface its live output. Sortyard has no model client of its own; the agent command
is an argument list from config.

## Surface

- **Brief:** [`brief()`](../../../src/sortyard/lane/worker.py#L864), all in kernel code. Mode texts: `BUILD_STEPS`,
  `FIX_STEPS`, `STOP_WHEN_DONE`, `DOCTRINE_SAID`, `DOCTRINE_PLACE`, `FINDINGS_AS_DATA`. The brief
  travels in the Job's ConfigMap (1 MiB cap; oversized check output is replaced by a marker).
- **Agent command:** worker config `agents` (build, fix, review argv) and `providers` (templates
  with `{model}`, `{effort}`, `{stage}`). On Pegasus: `estate-agent build|fix|review`.
- **Agent environment** ([`_agent_env`](../../../src/sortyard/services/worker.py#L348)): `SORTYARD_LIMIT_SECONDS`,
  `SORTYARD_DEADLINE`, `SORTYARD_STATS_FILE`, `TRACEPARENT`; token and seal variables are
  stripped.
- **Exit codes:** 0 done; 124 stopped at the limit with work committed; 75 out of capacity (with
  a `{"capacity":{"reset":…}}` line); anything else after the worker's kill is "stopped at its
  limit".
- **Stats:** the agent may write `agent-stats.json` (turns, tool calls, compactions, tokens,
  per-command-class calls, seconds and failures; [`kernel/trace_ids.py`](../../../src/sortyard/kernel/trace_ids.py)).

## How it works today

1. **Time.** The agent gets the stay's limit less a 300 s push margin
   ([`PUSH_MARGIN`](../../../src/sortyard/lane/worker.py#L193)). Its deadline, the time left less 60 s, is given as a UTC
   time in `SORTYARD_DEADLINE` and as the brief's last line (R6).
2. **The brief**, in order: item, repository, branches and the deadline rule; the spec as JSON;
   a filed finding as data; the doctrine (build, fix, review); the steps and "done means the
   acceptance tests pass, then commit and stop" (build, fix); a person's direction or restart;
   the scope; for a fix, the findings or failed check output as JSON, the round history (as
   data) and the diffs of earlier rounds; for a review, the full-review or verify instructions
   and the JSON verdict format. On a lane whose file says `acceptance = "by-hand"` (default
   `"ci"`), the briefs do not ask that CI runs the spec's named test: they say that a person runs
   it before a release (`BY_HAND`), and the build and fix run it when their container can. Nor do
   they send the build or fix to the steps of the CI workflow: it runs the project's own checks.
3. **Before running** ([`agent`](../../../src/sortyard/services/worker.py#L1464)): refuse unsafe capabilities, check the
   credential seal, read and unlink the key, set no-new-privileges, non-dumpable and child
   subreaper.
4. **Run** ([`_run`](../../../src/sortyard/services/worker.py#L1072)): brief on standard input; standard output read
   through an attested socket (only the command's own process counts as its answer) and echoed
   live to the log. At the limit: SIGTERM, a grace, SIGKILL. Every descendant is killed, then
   the sentinel is sealed.
5. **The estate agent** (estate `sortyard-worker/agent.py`): Claude Code for build and fix with
   every shell command in a Landlock sandbox (`estate-sandbox`); Codex `exec` for review. At its
   own limit it commits `wip(<mode>)`, runs its credential guard and exits 124. It prints one
   progress line per tool call and computes the per-command-class stats.

## Built versus vision

The vision's "partial: one image, briefs assembled in kernel code" is accurate.

- No harness config per job class beyond the argv templates; model and effort are set per
  stage. Skills, plugins, sessions and compaction are whatever the CLI does inside the image.
- Two harnesses, both wired in the estate wrapper; a review set to `claude` still runs Codex on
  Pegasus. There is no adapter contract (SORTYARD-336).
- Progress is log lines and trace spans, not typed events.
- The agent gets no layered context beyond the doctrine, the spec and fix history
  ([6](06-layered-persistence.md)).
- Review agents cannot run the test suite in their sandbox (SORTYARD-287); a refused review
  prompt has no outcome of its own (SORTYARD-288).
- **Not verified:** the Claude Code and Codex versions the estate image pins.

## Doctrine

R6 (deadline), R8 (findings and history as data), R2 and R10 (process hardening before exec),
R5 Current (the estate agent's guard, vouched for by exit 124). See [Doctrine](../doctrine.md).

## Decisions and board

- SY-DEC-012, SY-DEC-017, SY-DEC-024, SY-DEC-031, SY-DEC-034, SY-DEC-037, SY-DEC-041,
  SY-DEC-043; owner intents I123 (CI is the evidence) and I74 (reviews on Codex).
- Board: SORTYARD-279 (stop when done, #322, installed), SORTYARD-336 `sy-harness-adapters`,
  SORTYARD-287, SORTYARD-288, SORTYARD-289 `sy-builder-ci-parity`.
