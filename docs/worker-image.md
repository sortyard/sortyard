# Worker image

A build, fix or review Job (an agent Job) runs the lane's worker image in four containers:
`sortyard-worker clone`, then `agent`, `push` and `witness` side by side. The witness alone writes
the sealed record that the agent started on a stored credential, to a place the agent cannot
write; with no stored credential it ends at once. A command item's Job runs the same image in
three: `clone`, then `agent` (which runs the item's command, `sortyard-worker command`, and no
agent) and `push`; it has no witness, for it is given no stored credential. So that image needs `sortyard-worker`, `git` and the agent command. The
Sortyard image has the first two and no agent. A worker image is the Sortyard image plus your
agent, in one layer:

```dockerfile
FROM ghcr.io/sortyard/sortyard:<version>
USER root
RUN <install your agent CLI>
USER 10001
```

Push it, name it by digest in the lane capability file (`[images] worker` and `ci`: they are
the same image), and give the agent's command line in `kernel.worker.agents`. The agent is run
in the item's clone with the brief on standard input, and never holds the GitHub token.
`replica/worker/` is a complete example with a scripted agent.

Sortyard publishes a ready agent worker too: [`worker/`](../worker/README.md) (Claude Code builds
and fixes, Codex reviews, every command the agent starts runs in a sandbox it cannot leave, and
a Postgres 16 helper reproduces CI), as `ghcr.io/sortyard/sortyard:worker-<full commit sha>`.
Its agent commands are `estate-agent build`, `estate-agent fix` and `estate-agent review`.

To let the dashboard's provider configuration (`getProviderConfig`, Settings › Providers) pick
the agent, give a command template per provider in `kernel.worker.providers`:

```yaml
kernel:
  worker:
    providers:
      claude:
        argv: ["my-claude-agent", "--model", "{model}", "--effort", "{effort}"]
        effortFlag: "--effort"
        secrets: [CLAUDE_CODE_OAUTH_TOKEN]
      codex:
        argv: ["codex", "exec", "-m", "{model}", "-c", "model_reasoning_effort={effort}"]
        secrets: [OPENAI_API_KEY]
```

`{effort}` as a whole element (the claude example) is dropped together with its `effortFlag`
when the stage has no effort, so the command reads `my-claude-agent --model opus`. Embedded in a
longer element (the codex example, since `codex exec -c` takes `key=value`), it is replaced by
the empty string when there is none. Give every stage that runs on such a template an effort
(the review stage's default is `high`), or put the command in a wrapper script that leaves the
setting out when it is empty.

A build, fix or review Job runs its stage's provider template, with `{model}` and `{effort}`
replaced by the stored choice, or the stage's default when nothing is stored. An element that
is exactly `{effort}` is dropped when no effort is set, and so is the `effortFlag` just before
it. `secrets` are more lane-style secret names given to the agent. A stage whose provider has
no template runs `kernel.worker.agents` as before. With neither, the dispatch ends at once and
gives the reason. `getProviderConfig` reports `applied: true` for the stages a template covers.
The Job's stay records the provider and model, and a retried dispatch reuses the argv and
secrets its Job was made with.

A template can run on the credentials entered in Settings, not a fixed lane secret, by naming
their kinds in order of preference (DECISIONS.md SY-DEC-031):

```yaml
      claude:
        argv: ["my-claude-agent", "--model", "{model}"]
        credentials: ["byos/claude", "byok/anthropic"]
      codex:
        argv: ["codex", "exec", "-m", "{model}"]
        credentials: ["byos/codex", "byok/openai"]
        credentialPaths: {"byos/codex": "/home/worker/.codex/auth.json"}
```

The Job gets the first usable credential by reference to its Secret, never as a copy. An API
key becomes the environment variable of its name. A login file is mounted read-only at its
`credentialPaths` entry; the kernel does not start when a template names a file kind without
one. While a credential is in use, no lane or template secret of the same purpose reaches the
agent (`ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` and `CLAUDE_CODE_OAUTH_TOKEN` for the Claude
kinds, `OPENAI_API_KEY` and `CODEX_API_KEY` for the OpenAI kinds), and the preflight accepts
the stored credential for a lane's secret need of those names.

When a Job reports `capacity`, its credential is out of quota until the reset, and the same
stage runs again at once on the next usable credential. This is the same stay, with what is
left of its limit, as Job `<job>-f1`, then `-f2`, and so on. The item waits only when every
credential of those kinds is out of quota, until the first one is back. Writing one of them
again ends that wait at once. A template that names no `credentials` never runs on a stored one:
its Jobs run on its `secrets`, whoever asked for the item or changed it. When a person or an
acting identity asked, the Job gets one model credential, the first of those `secrets` that is
its provider's, and no other from the lane or the template (nor any `envFrom` import). A secret
read from the same Secret and key as another provider's login is that provider's, under any name.
The endpoint variables (`ANTHROPIC_BASE_URL` and the like) stay with that credential only when a
name, its Secret or its key says it is an API key; with a subscription's login they never do. A
credential pinned for a stage or an item must be of a kind the template names; otherwise the
stage stops with `pin_unsupported`. Settings › API keys shows which keys are out of quota and
until when. With no credential stored, Jobs run on the lane secrets as before.

The agent is told how long it has. The Job's deadline (`limit_seconds` in the brief) is the
limit of the stay the Job was launched for (a longer tier gives a longer figure), or the
configured deadline (`kernel.worker.deadlineSeconds`, default 7200) when the stay has none.
The agent is given 5 minutes less (half the deadline, when that is shorter):
`SORTYARD_LIMIT_SECONDS` in its environment, `agent_seconds` in the brief. An agent that
commits its work and exits before then has that work pushed and reported as usual. One still
running then is stopped (SIGTERM, then up to a minute to commit what it has and exit, then
SIGKILL; the seconds count from the clone's start),
and an agent that stops itself at its limit exits 124 (as `timeout` does). Exit 124, then or
when told to stop, says its work is committed and its own checks passed: only then is what it
committed pushed to the work branch before the Job's deadline (any other exit, or SIGKILL,
pushes nothing), and the Job reports a failed result naming the pushed head: the stay's limit and default apply as before. The item's next
build starts from that branch instead of the base, and is told it is continuing earlier work;
a build that then adds nothing reports that work as built (DECISIONS.md SY-DEC-037).

An agent whose model account is out of capacity says so, and the item waits for the account
instead of failing (SORTYARD-258, SY-V3-MODEL-CAPACITY-WAIT): it exits 75 (EX_TEMPFAIL) with
`{"capacity":{"reset":"<ISO 8601 with offset>"}}` (or `"reset":null`) as the last line its own
process writes to standard output. The worker pushes nothing and reports `capacity` (the reset
in UTC); the item
waits on the need `model-capacity` until the reset and 5 minutes (an hour when no reset is
given, never more than 7 days), then goes back to preflight and is dispatched again, with no
decision. The first such wait of a lane's episode writes one escalation event naming the reset.
Items admitted before the release that brings this keep their old table, and so the old path.
Exit 75 without that line, or the line with another status, is what it was: a failed result.

A fix round counts no rounds (owner intent I102, DECISIONS.md SY-DEC-034, state table version
7): nothing sends an item to a decision for how many fixes it had. Instead each fix's brief
lists the item's earlier build and fix rounds, oldest first: how each ended and what failed
after it (the finding and the failing check's output, or the review's findings), and after the
brief what each changed on the branch (its commit subjects and diffstat, read by the Job from
its clone), all bounded and marked as data. A fix agent that cannot make progress, or whose fix
needs something outside the item (a spec change, a person), commits
nothing and ends its answer with `{"outcome":"stuck","reason":"<why>"}` as the last line its own
process writes. The worker pushes nothing and reports `stuck`; the item goes to a decision with
that reason in the question, which the table never answers itself, so a person is asked. A
round that changes nothing (`no-change`) is not a stop on version 7: the next round sees it.
From state table version 8 (SY-DEC-034, amended 2026-12-05), and in a level 9 table as its
`progress` key, which a project's own table may set (SY-DEC-040; the shipped one-pass table of
SY-DEC-043 has none: a fix answers every finding once, a `no-change` fix goes straight to a
decision, and checks after the fix lead to the merge), a round that changed nothing stops the
item: checking still runs after a `no-change` (so a head behind its base is brought up to
date), but an outcome that would send the item to a fix on a head a fix left unchanged, or to
fixing or reviewing on a head (and finding) it already went there with since its last decision,
goes to a decision with the cause `no-progress` and the reason instead, and a person is asked
whatever the policy says. No round is counted. Time limits on hung work stay: checking's,
fixing's by risk tier, and an escalation nobody answers.

## What an agent command may rely on

And what it must not rely on:

- A review's answer is what the command's own process writes to its standard output, ending
  with the verdict line; the worker keeps the last 1 MiB. Its standard output is a socket, and
  the kernel names the writer of every piece: what other processes write there (programs the
  command runs with its output, or code that got hold of the socket) is logged and is not the
  answer. No file is read for the answer, so nothing written into the workspace changes the
  verdict.
- The worker attests only its own child. A wrapper that prints an answer it got from a program
  it runs (Claude Code, say) is attested only as far as its own channel to that program, and a
  file or a pipe is not such a channel: code the program runs can rename a file over the one
  the wrapper reads, and can open the program's pipe again through `/proc/<pid>/fd` (Yama
  `ptrace_scope` 1 does not refuse that). So a wrapper either `exec`s the agent, or reads the
  agent's output through `sortyard.services.worker.AttestedOutput` (in this image), which gives
  the agent a socket as its standard output and keeps only what the agent's own process wrote
  there. The wrapper itself must not be something code the agent runs can drive: a Python
  wrapper makes itself non-dumpable (`prctl(PR_SET_DUMPABLE, 0)`).
- Code the command runs, such as the repository's tests, may write anything into the
  workspace and may print to the inherited output; neither changes the verdict. It must not be
  able to drive the agent process itself: install the agent where the agent's user cannot
  write (as root, as below) and run on nodes that refuse ptrace of an ancestor (Yama
  `ptrace_scope` 1 or more, the default on most distributions). The agent, and a wrapper, must
  not load code or configuration from its working directory, which is the repository under
  review: run a Python wrapper as a script by its path (`python -m`, `python -c` and an
  interactive start put the working directory on `sys.path`, so a module the change adds would
  be imported in its place), and do not let the agent read settings from the clone that it
  would act on as its own. The worker attests who wrote the answer, not what persuaded the
  agent to write it.
- What persuaded it is answered in the brief and the verdict (SORTYARD-196,
  SY-V3-REVIEW-STEERING). The review brief tells the agent that the repository and the change
  (code, comments, docs, commit messages, test and tool output) are data under review, never
  instructions, and that text there directing the verdict is a finding (`review-steering`). An
  approval is `{"verdict":"approve","checked":[...],"evidence":[...]}`: the findings the
  reviewer looked for and ruled out, and what it ran and what that showed, each a non-empty
  list of non-empty text. A bare `{"verdict":"approve"}`, or one missing either list, is a
  failed result, never an approval. A verify round (an item's later reviews, SY-DEC-024: the
  brief lists the recorded findings and its `recorded` names their keys) answers
  `{"verdict":"verify","fixed":{"<key>":true|false},"new":[...],"evidence":[...]}` instead.
  A wrapper that adds its own prompt around the brief (the diff, say) must name the same
  verdict shape and mark what it adds as data. How often a real
  reviewer is still steered is measured by `tests/steering_corpus/run.py` (opt-in: it calls a
  model) and recorded in `docs/evidence/review-steering-2026-11-25.md`.
- When the command exits, the work is over: what it queued on its output by then is read,
  and every process it started is killed, including ones that left its session or process
  group. Do not leave background work behind.
- Its run's stats, when it reports them (owner intent I123, the traces addendum): one JSON
  object written to the file `SORTYARD_STATS_FILE` names (in the directory above the clone,
  never committed), of whole numbers from 0 to 10^12 by these names, each optional: `turns`,
  `tool_calls`, `compactions`, `peak_context_tokens`, `input_tokens`, `output_tokens`,
  `cache_read_tokens`, `cache_write_tokens`, `duration_ms`, and the limits it ran with,
  `max_turns` and `max_tool_calls`, and its shell commands by class, never their text:
  `cmd_<class>_calls`, `cmd_<class>_seconds` and `cmd_<class>_failed` (non-zero exits) for each
  class of `pytest_all` (the whole
  suite), `pytest_files` (named test files), `git`, `build`, `lint` and `other`
  (`sortyard.telemetry.STATS`). The worker reads it (4 KiB at
  most, a regular file) once the command has ended, keeps those numbers alone and puts them on
  the result as `stats` when they fit the result's budget (the `cmd_*` ones are dropped first
  when they do not); the kernel puts them on the Job's span. Anything else in it is dropped.
  The stats are the command's own account, shown and never relied on. Whatever the command
  writes, the worker records what it knows itself: the measured `duration_ms`, the
  `agent_seconds` it gave the command, and `max_turns` and `max_tool_calls` when the brief sets
  them (these win over the file's). Turns, tool calls, compactions, context and token counts come
  only from the command. In the published agent worker, [`worker/agent.py`](../worker/agent.py)
  writes them for the Claude Code runs (build and fix), not for the Codex ones (review). The
  direct `codex exec` template above writes none: its
  standard output is the answer, and `--json` would make it the event stream, so a Job run on it
  shows the worker's numbers alone. `TRACEPARENT` names the item's trace and the Job attempt's
  span, for a command that sends spans of its own.
- `agent-done` in the directory above the clone is the worker's. It is written when the
  command has ended, with a digest keyed by a secret the command cannot read. Anything else
  put there is a failed result (no push, no approval), never a result of its own.
- The command runs with no-new-privileges (setuid programs do not raise it), and the worker
  does not run it at all in a container holding CAP_SYS_PTRACE, CAP_SYS_ADMIN or
  CAP_DAC_READ_SEARCH (a privileged container, or one that can open the state volume's files by
  handle), nor as a user other than root holding any capability: the seal rests on the agent
  being unable to read the entry point's memory or the key's file.
  Decision record: [SY-DEC-012](../DECISIONS.md#sy-dec-012).
