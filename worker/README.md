# Sortyard's agent worker image

A Sortyard lane names its worker image by digest, and a worker image is the Sortyard image plus
an agent command (README, "Worker image"). This directory is Sortyard's own: the Claude Code and
Codex agent command, the sandbox the agent's commands run in, and the Postgres 16 helper a fix
round uses to reproduce CI. It came from estate-gitops `sortyard-worker/` (SORTYARD-186), where it
was the noncelogic estate's add-on; nothing in it is specific to one estate, so it lives with
Sortyard and is published with it.

| File | What it is |
|---|---|
| `Dockerfile` | `ARG BASE` (the published Sortyard image, by digest), one layer with the toolchain, the Claude Code CLI (build, fix) and the Codex CLI (review), Chromium's system libraries (no browser: a repository's own `playwright install` downloads that as uid 10001; test `BrowserInTheImage`), then the agent command as `/usr/local/bin/estate-agent`. Runs as uid 10001. No credential in any layer. |
| `tools/package.json`, `tools/package-lock.json` | Claude Code, Codex (with its linux-x64 binary package) and pnpm at exact versions, with the integrity hash of every package. The image installs them with `npm ci`, which refuses a package that does not match its hash. |
| `agent.py` | The agent command. Standard library Python, plus `AttestedOutput` of the Sortyard worker entry point (in the base image), through which it reads Claude Code's and Codex's answers. |
| `sandbox.py` | `/usr/local/bin/estate-sandbox`: every command Claude Code starts runs through it, in a sandbox the agent processes are outside of (below, "Sandbox"). Standard library Python. |
| `ci_services.py` | `/usr/local/bin/estate-ci-services`: starts and stops the Postgres 16 server a repository's CI runs beside, for a fix round to reproduce CI (below, "CI's services"). Standard library Python. |

The installed command names keep their `estate-` prefix: lane capability files name them
(`estate-agent build`), and the move changed no lane.

Tests: `pytest worker/tests` (`.github/workflows/ci.yml` runs them). They run the real command
in a real temporary clone against a strict stand-in `claude` (`tests/worker_agent_fake_claude.py`;
run as `codex`, the same file is a strict stand-in for the review's `codex exec`), which runs
commands the way Claude Code's Bash tool does, through the real sandbox when the machine's
kernel can make one (else the sandbox tests are skipped with the reason). `JobShapedContainer`
and `CiServicesInTheImage` run in the built image named by `ESTATE_WORKER_TEST_IMAGE`:
`publish.yml` builds the image and runs them on it before it pushes. The review answers the
worker entry point accepts are held in `tests/worker_agent_contract.json`; the tests also run
`_verdict` itself from `SORTYARD_SRC` (this checkout, in CI) or the installed `sortyard` package.

## The published image

`.github/workflows/publish.yml` builds this directory on the Sortyard image it has just pushed
and pulled back by digest, for every commit on main, and pushes it as a tag of the same public
package:

    ghcr.io/<owner>/sortyard:worker-<full commit sha>

The tag is for finding it; a lane names it by digest. It is labelled with the base image's
digest (`org.opencontainers.image.base.digest`) and the commit
(`org.opencontainers.image.revision`). Publish pulls it back by digest with no credential, as a
cluster pulls it, so every published worker can be pulled anonymously.

```yaml
kernel:
  worker:
    agents:
      build:  ["estate-agent", "build"]
      fix:    ["estate-agent", "fix"]
      review: ["estate-agent", "review"]
```

## The agent command

`sortyard-worker agent` runs it in the item's clone with the brief text on standard input:

```
estate-agent build|fix|review [--limit SECONDS] [--model MODEL]
```

- **build, fix**: runs `claude -p --output-format stream-json --verbose
  --dangerously-skip-permissions --setting-sources user --strict-mcp-config` on the brief (the
  legacy estate worker's invocation, k3s-harness `control-plane/mh_worker.py`, with no settings
  and no MCP server from the repository; see "Sandbox"). While Claude Code runs, each tool call
  and each compaction is one line on standard error, which the worker's kept log shows as it
  comes: `estate-agent: progress +<seconds>s turn <n> tool <name>` (a name of other characters
  shows as `other`; a Bash call adds the class of its command: `pytest-all`, `pytest-files`,
  `git`, `build`, `lint` or `other`) or `... compaction <n>`, and an `ended:` line with the
  counts; no text of the work, and no command, is shown. However the run ends, its turns, tool calls, compactions, peak context,
  tokens and its Bash commands' calls, seconds and non-zero exits by class
  (`cmd_<class>_calls`, `cmd_<class>_seconds`, and `cmd_<class>_failed` from the sortyard
  release that keeps it, sortyard#298; an older one drops it) go to `SORTYARD_STATS_FILE` when the worker sets it, for the job's
  span. The tokens are those of the whole run: Claude Code goes on after its answer when a
  background command ends, and then writes another `result` event, whose `usage` covers only
  the part since the one before, so the `usage` of all of them is added up (and the messages'
  own, for messages no `result` event covers). They are counted from Claude Code's attested
  output as it is read, so a run stopped at its limit or by the worker, or one that wrote more
  than the 32 MiB kept for the answer, counts every `result` event it wrote. The answer is
  the last `result` event of Claude Code's own output. Then it
  commits whatever the agent left uncommitted on the checked-out branch. That commit leaves out
  new files under `node_modules`, `.pnpm-store`, `.turbo`, `__pycache__`, `.pytest_cache` and
  `.venv` at any depth (installed dependencies and tool caches, which a repository with no
  `.gitignore` would otherwise have committed whole); a change to a file under one of them that
  is tracked already is committed. It never pushes. Exit 0
  with a commit; exit 0 and the word `no-change` when a build or a fix changed nothing (the
  worker then reports `no-change`; for a fix the kernel looks at the checks again, SORTYARD-240),
  except a fix whose brief carries its rounds (`history`) and whose answer ends with
  `{"outcome":"stuck","reason":"..."}`: the worker reports `stuck` (sortyard SY-DEC-034). Claude
  Code's answer is printed after this command's own notices, so its last line is the answer's;
  a stopped run prints no answer;
  exit 1 with the reason when Claude Code fails (exit 75 when it fails for model capacity, below), when the agent left another branch checked out, or
  when a commit holds the model credential. An agent that rewrote the branch (dropped the commit it
  started at, by a rebase or an amend) has its work kept, not refused: one more commit holding its
  tree, whose parents are the commit it started at and what it left, so the push is still a
  fast-forward; the credential check runs on it as on any other commit. When a commit holds the
  model credential the branch is also reset to where
  it started and the commits are pruned, so nothing holding the credential stays in the
  workspace. Files that are not valid UTF-8 are handled as bytes; they break none of this.
- **review** (on Codex, owner intent I74: every review runs on Codex gpt-6.2-sol at reasoning
  effort high, never on a Claude agent): runs `codex exec --json -m gpt-6.2-sol -c
  model_reasoning_effort=high -s read-only --skip-git-repo-check --ephemeral
  --ignore-user-config --ignore-rules --color never -c project_doc_max_bytes=0 -` (`CODEX_ARGS`)
  with the prompt on standard input: the brief, how to see the change (`git diff origin/<base>...HEAD`;
  the checkout is detached at the head) and the diff itself (the first 150,000 characters). The
  repository's own Codex configuration (`.codex/`, an untrusted project's) and its `AGENTS.md` are
  not loaded (checked with a real run of 0.172.0 on 2026-12-01, a repository whose both said to
  answer otherwise). The answer is the last `agent_message` of a turn that completed; a
  `turn.failed`, or no completed turn, is a failed review. An approve gets one more evidence
  entry, `reviewer: codex gpt-6.2-sol effort high`, appended by this command, never taken from
  the model. `--model` and `ESTATE_AGENT_MODEL` name a Claude model and do not reach Codex. The answer is printed
  only when its last line is one JSON object the worker accepts, `{"verdict":"approve"}` or
  `{"verdict":"findings","findings":[{"key":"...","text":"..."}]}`. A verify round (sortyard
  SY-DEC-024: the brief the worker mounts at `SORTYARD_BRIEF` names the recorded findings' keys in
  `recorded`, which is how the worker itself tells it) asks Codex instead for
  `{"verdict":"verify","fixed":{"<key>":true|false},"new":[{"key","text","kind"}],"evidence":[...]}`
  and prints only that shape, held to the worker's `_verdict` with the recorded keys and to more
  (`fixed` only true or false, a kind only security, data-loss or other; cases in
  `tests/worker_agent_contract.json`, `verify_cases`); it gets the same reviewer evidence entry.
  Any other answer is exit 1 with nothing on standard output, so it is never read as an approval. A reviewer that moved
  HEAD or changed a tracked file is exit 1 too. Its answer is read
  through `AttestedOutput` of the Sortyard worker entry point: Claude Code's standard output is a
  socket, and only what Claude Code's own process wrote there is read (SORTYARD-194). It is never
  a file or a pipe, which the tests Claude Code runs could replace or open again through
  `/proc/<pid>/fd` and so forge an approval. The command is not dumpable, and it takes its
  working directory (the clone) off the import path before it imports anything from Sortyard.
  Its own git commands in the clone, which run after Claude Code has ended, run with
  `core.fsmonitor` off and no hooks, whatever code Claude Code ran left in `.git/config`.
- **Model capacity** (SORTYARD-258, SY-V3-MODEL-CAPACITY-WAIT): when Claude Code fails with its
  own one-line limit message (`You've hit your weekly limit · resets 12am (UTC)`, `5-hour limit
  reached ∙ resets 3pm`, `Claude AI usage limit reached|<unix time>`, `API Error: 429 ...`; the
  pattern is `CAPACITY` in `agent.py`: one of the account's own limit kinds, the whole opening
  of a message of one line and at most 300 characters, read only from Claude Code's attested
  result or standard output, never its standard error), the command exits 75 and its last line of standard output is
  `{"capacity":{"reset":"<ISO 8601, UTC>"}}`: the next time the message names by the Job's
  clock, as an instant (a wall time a change of clocks gives twice is whichever instant comes
  first; a time with no zone is read as UTC; a zone named but unreadable gives no time), an
  epoch of any size passed on for the kernel to bound, or `null` when it names none that can be
  read. The
  worker entry point (sortyard/sortyard `src/sortyard/services/worker.py`, from the release that
  carries SORTYARD-258) reports that as the outcome `capacity`, and the kernel parks the item on
  the need `model-capacity` until the reset (an hour when none is given, never more than 7 days),
  then dispatches it again. Nothing is committed for a run that ends this way. Every other
  failure is exit 1, as before; a run that succeeds is a success whatever its answer says.
- **Time limit**: `--limit`, else `ESTATE_AGENT_LIMIT` (either above 0 and at most 1500;
  anything else is a usage error), else the seconds the worker gives the agent
  (`SORTYARD_LIMIT_SECONDS`, when it is the brief's `agent_seconds`) less `COMMIT_MARGIN` (60 s;
  half the figure when it is shorter), else 1500 s. There is no way to run without a limit.
  The Job's deadline is the limit of the state the item is in (sortyard
  `src/sortyard/kernel/item_states.toml`: reviewing 30 minutes; building and fixing 30
  minutes, 1 hour or 2 hours by tier); the worker gives the agent 300 s
  less (sortyard SY-DEC-037) for the clone and the push, and stops it there with SIGTERM.
  A build or fix stopped at its limit, or by SIGTERM, keeps its work: what Claude Code left
  uncommitted is committed as `wip(<mode>): ...` with every guard (branch, history, credential),
  then the command exits 124, also when Claude Code fails or answers as the stop comes; a stop
  that comes after Claude Code ended is held until that commit is done. The worker pushes a stopped run's commits for that status only, and the
  item's next build continues from them. A review is given the worker's figure whole.
  The limit covers everything Claude Code starts. The command adopts the orphans of that tree
  (it makes itself their parent), so a process that left Claude Code's session or process group
  is still found. Past the limit, when Claude Code ends, and when the command itself gets
  SIGTERM or SIGINT, every process left of the tree is killed, and the command does not wait
  for output a leftover process holds open. Exit 124 past the limit, 128 + the signal number
  when stopped.
- **Credential**: build and fix use the lane secret `CLAUDE_CODE_OAUTH_TOKEN`, from the
  environment, passed to Claude Code in the environment only. The review uses the lane secret
  `CODEX_AUTH_JSON`, a ChatGPT login of the Codex CLI (its `auth.json`; Secret
  `sortyard-worker-codex`): the command writes it, mode 0600, as `auth.json` into a Codex home
  made for the one run (`agent-home/codex-home-*`, mode 0700), gives Codex that `CODEX_HOME`
  and an environment without `CODEX_AUTH_JSON` or `CLAUDE_CODE_OAUTH_TOKEN`, and deletes the
  home when the run ends (after an answer, a failure, the time limit or a stop). A token Codex
  refreshed during the run is read from that home once, to be cut from the output, and kept
  nowhere; the Codex keeper (`../sortyard-onprem/codex-keeper.yaml`) refreshes the login every
  3 days, well inside the CLI's own refresh interval, so a run does not need to. Claude Code
  never gets `CODEX_AUTH_JSON`, nor do the commands it starts. `ANTHROPIC_API_KEY`,
  `OPENAI_API_KEY`, `CODEX_API_KEY` and `CODEX_ACCESS_TOKEN` are passed to neither.
  - *What is cut from the output.* Everything the command prints is first cleared of the exact
    credential (the Claude token, and the Codex login's text and each of its tokens) and of
    their base64 forms (standard and URL-safe alphabet, at each of the three
    positions it can start at inside encoded text), and only then shortened. This is an exact
    match: a credential that was reversed, split over lines, hex-encoded, encrypted or
    otherwise transformed is not recognised and is printed.
  - *What is refused in a commit.* The objects the new commits add are read as bytes: file
    contents (binary files and files marked `-diff` included), file names, and each commit's
    author, committer and message. The same forms are looked for, with the same limit: a
    determined encoding is not caught.
  - *What this does not protect against.* Claude Code runs with all permissions in a container
    that holds the credential and has network access. A hostile brief or repository can make it
    read `CLAUDE_CODE_OAUTH_TOKEN` and send it to any address; nothing here limits that. The
    container holds no GitHub token.
- **Writable paths**: the Job's agent container mounts the brief (read-only) and the workspace
  volume `/work`, nothing else (sortyard `src/sortyard/lane/worker.py`, `manifest`). `HOME`,
  `CLAUDE_CONFIG_DIR`, the XDG cache and configuration directories, the npm cache and `TMPDIR`
  are all put under `$SORTYARD_WORKDIR/agent-home` (beside the clone, never in it; mode 0700),
  so the command works with a read-only root filesystem and no `/tmp`. Beside it are
  `runner-home` (`HOME`, `TMPDIR` and caches of the sandboxed commands) and `shell-tmp`
  (Claude Code's `CLAUDE_CODE_TMPDIR`, where each command writes its working directory and a
  background command its output, for Claude Code to read).

## Sandbox (SORTYARD-195)

This section is about build and fix (Claude Code). The review's commands run in Codex's own
sandbox instead (below, "The review's sandbox").

Claude Code's Bash tool starts the repository's own code: its tests, builds and install scripts.
That code must not be able to attach to Claude Code or to this command, signal them, or write
their memory, so that it cannot change what the agent answers or commits, whatever the node's
`kernel.yama.ptrace_scope` (on `k3s-azure-01`, the one node that runs worker Jobs, it reads 1;
at 0 any process of the same uid could attach).

**Design.** `estate-agent` sets `CLAUDE_CODE_SHELL_PREFIX=/usr/local/bin/estate-sandbox` for
Claude Code. Claude Code 2.1.354 then runs every Bash command as
`bash -c -l "estate-sandbox '<command line>'"` (`-l` left out once its shell snapshot is taken;
read from that version's own behaviour, with a prefix and a shell that recorded their arguments,
2026-12-22: 2.1.331 did the same, and 2.1.354 only adds to the command line's own preamble before
the command's `eval`; Claude Code's own `env` probe of the shell runs without the prefix, and
runs nothing of the model's): the command line, its children and everything they start
run inside what `estate-sandbox` makes, and Claude Code (and everything above it) is outside.

- **A Landlock domain** around the command (Linux 5.13 and later; no privilege). The kernel
  refuses a process in a domain `ptrace` of any process outside it, and with it
  `/proc/<pid>/mem`, `/proc/<pid>/environ`, `process_vm_writev` and `pidfd_getfd` of that
  process. This is decided by the Landlock module, not by Yama and not by the uid, so it holds
  with `ptrace_scope` 0.
- **Signals.** With Landlock ABI 6 (Linux 6.12 and later) the domain is
  scoped: the kernel refuses `kill`, `tgkill`, `pidfd_send_signal` and SIGIO from inside it to
  any process outside it, and connections to abstract UNIX sockets made outside it. On an older
  kernel the command gets a new user and PID namespace instead (no privilege either, where the
  runtime allows unprivileged user namespaces), in which no process outside it has a PID;
  there the namespace's first process passes Claude Code's signals on to the command, and when
  the command ends, whatever it left in the background ends with it.
- **Files.** The command reads everything except the agent home (`ESTATE_SANDBOX_HIDE`) and
  writes only beneath the clone, `runner-home`, `shell-tmp`, `/tmp`, `/var/tmp` and `/dev/shm`
  (`ESTATE_SANDBOX_WRITE`), plus device files under `/dev`. So it can neither read Claude Code's
  session and the prompt files, nor change Claude Code's settings (hooks, MCP servers,
  environment), nor move the agent home aside. Claude Code loads no settings and no MCP server
  from the repository (`--setting-sources user --strict-mcp-config`, every mode): it would start
  those programs itself, outside the sandbox. Its own git commands in the clone run with
  `core.fsmonitor=false` and `core.hooksPath=/dev/null`.
- **Environment.** Claude Code's, without `CLAUDE_CODE_OAUTH_TOKEN` or any other credential or
  Claude Code's channel back to its session (`CLAUDE_CODE_MESSAGING_*`), with `HOME`, `TMPDIR`
  and the caches in `runner-home`.

**Why not another uid.** The ticket allows either "a uid other than the agent command" or "a
sandbox the agent process is outside of". A second uid needs a privilege at the moment of the
switch, and there is none to use: the Sortyard worker entry point sets `no_new_privs` before it
runs the agent command (so a set-uid or file-capability helper does nothing) and refuses to run
an agent container that holds any capability (sortyard `src/sortyard/services/worker.py`,
`agent`, `_privileged`). Landlock needs `no_new_privs` instead of a privilege.

**What the Job needs.** Nothing new, and no kernel change: the live Job's agent container (no
`securityContext`; seccomp unconfined, as the node's kubelet sets no `seccompDefault`) can make
the sandbox; the image declares it (`estate-sandbox` and the `COPY` in the `Dockerfile`). A
seccomp profile that denied the Landlock system calls, or a kernel without Landlock, would stop
every run before Claude Code starts, with the reason (fail closed, never unsandboxed).

**Checked at every run.** Before it starts Claude Code, `estate-agent` runs
`estate-sandbox --check`, which makes the sandbox, runs a probe in it (the agent home cannot be
listed, the memory of a process outside cannot be opened, and where signals are scoped such a
process cannot be signalled; no secret is in the environment) and prints which sandbox it is;
`estate-agent` says it on standard error (`the commands Claude Code starts run sandboxed:
Landlock ABI 4, signals cut off by a user and PID namespace (/proc lists the PIDs outside it)`
on the node). Without a sandbox it exits 1 and Claude Code never runs.

**What a command can no longer do.** List `/`, `/work` or the other directories on the way to
the agent home (it can open what is in them); write outside the paths above, `/proc` included;
signal a process started by an earlier Bash command (each command is its own domain), or, where
a PID namespace is used, leave a process running in the background after its command ends.
Code the repository starts keeps the uid, so it can still use what that uid reaches outside the
filesystem: the network, and Claude Code's own `shell-tmp` files.

**Which path the node takes.** The worker node, pegasus-k3s-01, runs Linux 6.8 (Landlock ABI
4), so worker Jobs take the user and PID namespace path: the fix Jobs of 2026-12-01 logged
`the commands Claude Code starts run sandboxed: Landlock ABI 4, signals cut off by a user and
PID namespace`. That namespace keeps the container's `/proc`, which lists the PIDs outside it:
a command's own PIDs (`getpid`, `getppid`) are other processes there, or none. A fresh `/proc`
for the namespace cannot be mounted unprivileged where the container's `/proc` has masked
paths, as every container runtime's default does (seen in Docker on 2026-12-01, uid 10001,
seccomp and AppArmor unconfined: `mount -t proc` in a new user, mount and PID namespace is
`permission denied`; with `--security-opt systempaths=unconfined` it mounts). So tests that look
a process up in `/proc` by its PID fail inside the sandbox on every branch and pass in CI:
sortyard/sortyard `tests/test_worker_entry.py`
`test_an_approval_written_into_the_workspace_by_code_the_reviewer_ran_is_not_read_as_the_verdict[background]`,
`[setsid]` and `test_the_agent_command_cannot_read_the_key_the_sentinel_is_sealed_with`
(reproduced on this kind of sandbox: `FileNotFoundError` for `/proc/<ppid>/environ`, and the
entry point's `/proc` scan does not find the process it must kill). `estate-sandbox --check`
says so in its kind (`(/proc lists the PIDs outside it)`), and a fix's prompt then names those
tests as CI's to verify (`PROC_NOTE` in `agent.py`). A pod with `procMount: Unmasked` (which needs
a user-namespaced pod, `hostUsers: false`) would let the sandbox mount its own `/proc`; that is a
cluster change, not made here.

**Network.** The sandbox handles no Landlock network right (its ruleset's `handled_access_net`
is 0, as before), so a command may bind and connect any TCP port, loopback or not, as the
container's network allows. Landlock's network rules (ABI 4) name ports only, never addresses,
so "loopback port 5432 only" is not something they can say; estate-ci-services binds Postgres to
127.0.0.1 itself. Nothing in the sandbox was changed for CI's services.

## CI's services (dv-worker-ci-services)

A fix round reproduces the failed checks by running the CI job's steps (sortyard/sortyard#95).
sortyard/sortyard's `.github/workflows/ci.yml` job `test` runs beside a Postgres 16 service on
localhost:5432 (`PGUSER`/`PGPASSWORD` `postgres`) and with helm v3.16.3, and sets
`SORTYARD_REQUIRE_POSTGRES=1` and `SORTYARD_REQUIRE_HELM=1`; without them those tests skip, and
a fixer that ran everything it could found nothing while CI failed on six Postgres-backed tests.

- **helm** v3.16.3, the release's static binary, checked against its pinned sha256
  (`HELM_SHA256`), on PATH.
- **Postgres 16** server and client binaries from PGDG (Debian 13 has only 17), at the pinned
  `POSTGRES_VERSION`, fetched through apt from PGDG's archive repository (`trixie-pgdg-archive`
  on apt-archive.postgresql.org, which keeps every version; the live `trixie-pgdg` keeps about
  three, so a pin there would stop building), its Release signed by the PGDG key, which is
  checked against `PGDG_ASC_SHA256`; then unpacked with `dpkg-deb -x`, not installed: no package script
  runs, so no cluster, no running server, no `postgres` user, no init script, no
  postgresql-common and no snakeoil key. The JIT plugin and its LLVM bitcode are left out. The
  libraries the binaries load (libpq5, libicu76, libxml2, libxslt1.1) come from Debian, and the
  build fails if any ELF file under `/usr/lib/postgresql/16` cannot load (`ldd` fails or names
  a library "not found"; a Python check that exits non-zero, not a negated pipeline, which
  `set -e` ignores). A `postgres` user appearing fails it the same way. `psql`, `pg_isready`, `pg_dump`, `pg_restore`,
  `createdb` and `dropdb` are on PATH. The PGDG source and key are removed in the same layer.
- **`estate-ci-services start`** makes a throwaway cluster (initdb, user `postgres`, password
  `postgres`, scram-sha-256 over TCP) in `$ESTATE_RUNNER_HOME/tmp/estate-ci-services/`, the
  sandboxed commands' private temporary directory, starts it as the calling uid (10001) on
  127.0.0.1:5432 only, with no UNIX socket, waits until the server answers a query as this
  cluster, and prints `export PGHOST=localhost PGPORT=5432 PGUSER=postgres PGPASSWORD=postgres`.
  Run again, it only prints that line, but only when the cluster's supervisor is alive (it holds
  a lock on `supervisor.lock`) and the server on the port takes the password and says its
  `data_directory` is this cluster's. A stale `postmaster.pid` with another program, or another
  cluster's server, on the port is refused ("something else already listens"). `start` and
  `stop` of one cluster are serialised by a lock file beside it.
- **Stopping without a signal.** The server runs under a supervisor (`estate-ci-services
  --supervise`, started by `start`), which holds the lock above. **`stop`** writes `stop` into
  the cluster's directory and waits for the lock to be released; the supervisor, beside the
  server, gives it a fast shutdown and removes the cluster. No signal goes from the stopping
  command to the server, so `stop` works from a later command, whose Landlock domain (ABI 6)
  cannot signal the server or whose PID namespace (ABI 4) cannot name it. Tested: a server
  started outside the sandbox, which a sandboxed `kill -0` cannot reach, is stopped by a
  sandboxed `stop`. The server gets SIGQUIT if its supervisor dies. No root.
- **The fix prompt** (fix only) gets `CI_SERVICES_NOTE`: the services are here, how to start
  them, and to set `SORTYARD_REQUIRE_POSTGRES=1 SORTYARD_REQUIRE_HELM=1` as CI does. On the PID
  namespace path a background server ends with the command that started it, so the note says to
  start it in the same command as the tests, and to go on only when it started:
  `pg="$(estate-ci-services start)" && eval "$pg" && ...` (`CI_SERVICES_START`). Not
  `eval "$(estate-ci-services start)" && ...`: that is true when the helper failed and printed
  nothing (`eval ""`), and the tests would run without a database.
  A review does not get it: Codex runs its commands with a read-only filesystem and no network,
  where no cluster can be written or reached.
- **Cleanup.** When Claude Code's run ends, however it ends, the agent kills every process it
  left (the server included, as before) and then removes `runner-home/tmp/estate-ci-services`.

### The review's sandbox (Codex)

Codex has no shell prefix, so `estate-sandbox` cannot wrap what it runs. `-s read-only` puts
every command Codex runs in Codex 0.172.0's Linux sandbox, bubblewrap (bundled with the CLI,
`codex-resources/bwrap`). Seen with `codex sandbox` of that version on 2026-12-01: the command
runs with a read-only filesystem, no network (`socket: Operation not permitted`), and its own
PID namespace (it is PID 2 and sees 4 processes), so it can neither attach to, signal nor read
the memory of Codex, this command or the entry point. Codex's older Landlock-only sandbox
(`features.use_legacy_landlock`) refuses read-only runs in this version ("filesystem-restricted
execution requires bubblewrap"). What differs from build and fix:

- **It needs unprivileged user namespaces and mounts** in the agent container (bubblewrap makes
  a namespace and bind-mounts the filesystem; no privilege, no set-uid). Where the runtime
  refuses them, the commands Codex runs fail, closed: Codex still answers, but without having
  run the tests. In Docker on this machine (uid 10001, seccomp unconfined) bubblewrap ran under
  `--security-opt apparmor=unconfined` and failed under Docker's default AppArmor profile
  (`bwrap: Failed to make / slave: Permission denied`); whether the node's container runtime
  applies an AppArmor profile to the Job is not yet seen.
- **The commands cannot read the Codex login.** The read-only sandbox reads everything except
  the paths Codex's system requirements deny. The image installs `codex-requirements.toml` as
  `/etc/codex/requirements.toml`, the system requirements layer Codex 0.172.0 loads at every
  start ([config/src/loader/mod.rs](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/config/src/loader/mod.rs#L111-L121);
  path from [config/src/state.rs](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/config/src/state.rs#L83)),
  with `permissions.filesystem.deny_read = ["/work/agent-home/codex-home-*/auth.json"]`. Codex
  adds a managed deny_read to the sandbox policy of every non-full-access mode
  ([core/src/config/mod.rs](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/core/src/config/mod.rs#L4639-L4651)),
  which no flag or config can loosen. Seen with `codex sandbox -c sandbox_mode=read-only` of
  0.172.0 in Docker on 2026-12-01: with that file, `cat .../codex-home-abc/auth.json` is
  `Permission denied`; without it, the login is printed. Denying the whole agent home is not
  possible: Codex keeps its helper programs in its home (`tmp/arg0-linux`) and refuses a
  policy that denies them. `estate-agent` reads the same file before it starts Codex and
  refuses to start it when no pattern matches the login's path (a workspace other than
  `/work`, a missing file). Other options in 0.172.0 were read and are not usable: the
  `CODEX_ACCESS_TOKEN` variable takes a personal access token or an agent identity, not a
  ChatGPT login
  ([login/src/auth/manager.rs](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/login/src/auth/manager.rs#L1662-L1694)),
  and ephemeral (in-memory) auth is set only through the app server, never by `codex exec`.
- **A script run's draft executes code** (`draft` with `script` in the brief, sortyard
  sy-adhoc-script-runs): `-s workspace-write` with `sandbox_workspace_write.network_access=true`
  and `sandbox_workspace_write.exclude_slash_tmp=true` (`CODEX_SCRIPT_ARGS`) in place of
  `-s read-only`, so its commands may write the clone and `$TMPDIR` (in the agent home) and reach
  the network the Job may. It is the same sandbox otherwise, and
  the managed deny_read of the login applies to it as to every non-full-access mode. Every other
  mode, the delivery review of a script run included, stays read-only.
- **A script run's output is this command's evidence, not the model's word** (`run_script`). The
  model delivers an answer and a script. Once Codex has ended and everything it started is gone,
  `estate-agent` puts the clone back as it was (`fresh_clone`: no file the draft left), makes a new
  home, and runs that exact text once in `estate-sandbox`, with no model credential. It reads
  standard output and error as one, keeping only the start (`SCRIPT_CAPTURE`) however much is
  printed, and adds `output` (at most 32768 bytes), `run` (`script_sha256`, `output_sha256`,
  `output_bytes`, `exit`) and `altered` to the deliverable. Up to 300 s of the limit
  (`SCRIPT_RESERVE`) are kept for this; a script still running then is stopped, with `exit` null
  and what it printed kept. The kernel refuses a script run's report without this evidence.
- **The script as written is on no disk once the run has ended.** It may hold a value the report
  masks. It is run from `SORTYARD_SCRIPT_DIR`, a memory-backed volume (`medium: Memory`) that only
  the agent container of a script run's draft mounts, and is removed however the run ends
  (`staged`); with no such directory (it must be tmpfs, and not `noexec`) nothing is run, the model
  neither. The answer, which the entry point seals on `/work` and copies to the log, is printed
  masked (`masked_run`) with nothing else the model said, and errors are masked too. The script may
  write the clone, its new home and `/dev/shm`, not `/tmp` or `/var/tmp`. When the agent command has
  ended, killed too, the entry point removes all of `/work` but its own sentinel and socket
  (`_erase_run`): the clone, and the homes the draft and the script wrote copies in.
- **The process tree, the time limit, the attested output** (`AttestedOutput`) and the checks
  after the run (HEAD and tracked files unchanged, the clone's git configuration sealed) are the
  same as Claude Code's. The `codex` on PATH is the npm package's `bin/codex.js`, which execs the
  native binary in the same process (Node 24 `process.execve`), so the attested writer is Codex.

### Following the state's limit

The worker tells the agent how long it has (`SORTYARD_LIMIT_SECONDS`: the state's limit less
300 s, sortyard SY-DEC-037), and `estate-agent` stops Claude Code `COMMIT_MARGIN` before that,
so a build on a 1 hour tier runs about 54 minutes, not 25 (SORTYARD-193). Until 2026-12-06 it
stopped at 1500 s and exited 124 with nothing committed, and the worker pushed nothing: four
one-hour builds of sy-credential-precedence were lost that way.

## Building it by hand

```sh
docker build --build-arg BASE=ghcr.io/sortyard/sortyard@sha256:<digest> -t worker-test worker
ESTATE_WORKER_TEST_IMAGE=worker-test SORTYARD_SRC=$PWD pytest worker/tests
```

`BASE` must name the Sortyard image by digest.

## The toolchain, and where it was read from

Read on 2026-11-24 from the two repositories of the Walwarden lane.

| Installed | Version | Why |
|---|---|---|
| Node.js | 24.22.3 (nodejs.org, sha256 pinned) | noncelogic/walwarden `.nvmrc` and `.node-version` say 24, `engines.node` is `>=24 <25`, `deploy.yml` uses 24. noncelogic/walwarden-context has no engines field; its `ci.yml` uses Node 22 and its packages take `@types/node` 24. One Node serves both: 24. |
| npm | 11.19.1 (the one in that Node) | walwarden: `package-lock.json`, `npm ci`, `engines.npm` `>=10`. Its `packageManager` field says `npm@10.9.7`; the bundled npm 11 satisfies the engines range and ran `npm ci` (below). |
| pnpm | 10.28.2 | walwarden-context: `packageManager` `pnpm@10.28.2`, `pnpm-lock.yaml`, and `ci.yml` installs that version. Installed from `tools/package-lock.json` with `npm ci`, not through corepack, so nothing is downloaded at run time. |
| Claude Code | 2.1.354 (`@anthropic-ai/claude-code`, exact, from `tools/package-lock.json`) | The agent of build and fix. It resolves the alias `opus`, which build and fix pass as `--model`, to `claude-opus-5-6` (2.1.331 resolved it to `claude-opus-5-5`); no model id is named here. npm 11 does not run the package's postinstall script under `npm ci`; `claude --version` is checked in the build. The real runs of 2026-11-24 below used the install this one replaced, 2.1.331; what was checked against 2.1.354 is under "Checked against Claude Code 2.1.354" below. |
| Codex CLI | 0.172.0 (`@openai/codex`, exact; its native binary is the optional dependency `@openai/codex-linux-x64`, `0.172.0-linux-x64`, locked with its own integrity hash) | The review's agent (I74). The newest stable release on 2026-12-01 (published 2026-11-24). `codex --version` is checked in the build. |
| git, Python 3.11, CA certificates | from the Sortyard image | The worker entry point and the agent command. |

Left out, and why:

- **Docker.** walwarden-context `packages/hosted/src/store/postgres-store.test.ts` starts
  `postgres:17-alpine` with the Docker CLI ("Docker is required; without it the tests fail").
  A worker Job's agent container has no Docker daemon, and a CLI in the image would not give it
  one. That suite fails in the agent container; the lane's CI runs it.
- **Postgres 17 or 18.** The image carries Postgres 16 for sortyard/sortyard's CI (above, "CI's
  services"). walwarden's `test:integration` lanes and `Dockerfile.worker` name other versions;
  they are not wired to estate-ci-services.
- **A browser binary.** The image carries Chromium's system libraries (Playwright's Debian 13
  `install-deps chromium` list), so a repository's own `playwright install` (no root) downloads a
  headless Chromium that launches as uid 10001, directly and under estate-sandbox
  (`BrowserInTheImage`). The browser itself is not in the image (several hundred MB); the
  legacy image `mh-worker:node24-chromium` carried one.
- **turbo, typescript, vitest, tsx, nx.** Development dependencies of the repositories,
  installed by `pnpm install` / `npm ci` in the clone.
- **gh.** The agent container holds no GitHub token.

## Checked against Claude Code 2.1.354 (2026-12-22)

The pin moved from 2.1.331 to 2.1.354 (sy-worker-claude-code-opus-5-6), so that the alias `opus`
build and fix pass resolves to `claude-opus-5-6`. The runs under "Checked by running (2026-11-24)"
are of 2.1.331 and were not repeated with the real model. 2.1.354 was checked against a local
stand-in of the Messages API (no real model, no network), beside 2.1.331:

- `--model opus` asks the API for `claude-opus-5-6` on every turn (2.1.331 asked for
  `claude-opus-5-5`); the worker names no model id.
- The Bash tool runs the model's command only through `CLAUDE_CODE_SHELL_PREFIX`, as one argument
  (see "Design" above); the stream-json events `agent.py` reads, the result text of a
  subscription's limit, and the shape of `setup-token`'s output are as in 2.1.331. No code changed.
- In CI, `JobShapedContainer` runs the image's own `estate-agent` and `claude` in a container
  shaped like the Job, against that stand-in (`tests/worker_agent_messages_mock.py`), for a build
  and a fix with `--model opus`: it asserts the model asked for is `claude-opus-5-6` and that the
  model's Bash call wrote in the workspace and was refused beside it, through `estate-sandbox`.
- A background Bash command that ends after the answer makes Claude Code go on and write another
  `result` event. Run by hand against a stand-in that gave each message its own token counts,
  with two and with three `result` events: each event's `usage` was the sum of the messages since
  the event before it, and only `modelUsage` and `total_cost_usd` covered the run so far. An
  `assistant` event carries the usage its message started with, so its output tokens are too few;
  for the part after the last `result` event, a run stopped at its limit has only those, and
  reports too few output tokens.

## Checked by running (2026-11-24)

Image built locally on the Sortyard image built from sortyard/sortyard `125e827` (the worker
entry point, the launcher and the Dockerfile are the same files as at `3fa402a`)
(`docker build`), 1.35 GB on disk (359 MB compressed; the Sortyard image is 458 MB / 108 MB).

One real run of each mode with the real model, in containers shaped like the Job's (uid 10001,
`--read-only`, only the brief and `/work` mounted in the agent container, no GitHub token, the
credential by environment), with the real `sortyard-worker clone`, `agent` and `push` around the
agent and a scratch repository as the remote:

| Mode | What the agent did | Worker result |
|---|---|---|
| build | Claude Code added `farewell()` and its test and committed `f154437` on `sortyard/SCRATCH-1` | `{"outcome":"built","head":"f1544374..."}` |
| review | Ran the tests, answered ending `{"verdict":"approve"}` | `{"outcome":"approved","head":"f1544374..."}` |
| fix | Fixed the given finding and committed `ce75953` | `{"outcome":"fixed","head":"ce759533..."}` |
| review of a wrong change | Answered ending `{"verdict":"findings","findings":[{"key":"farewell-wrong-format",...}]}` | `{"outcome":"findings","finding":"farewell-wrong-format",...}` |

These are the runs of the code in this directory, with the command lines above (no `--limit`).
The credential appeared in none of the four logs, in no file of the four workspaces (clone and
agent home), and not in `docker history` or the image configuration. Claude Code committed its
own work each time; the command's commit of work left uncommitted, and its removal of a commit
that holds the credential, are covered by the tests only. Three earlier rounds of the same four
runs (earlier copies of the command, on Sortyard `3fa402a` and `125e827`) gave the same four
outcomes.

The lane's own commands in the image, as uid 10001 with a read-only root and `/tmp` writable
(run on the image built on `3fa402a`; the toolchain layer is unchanged since):

- walwarden-context: `pnpm install --frozen-lockfile`, `pnpm build`, `pnpm verify:gate1` pass;
  `pnpm test` passes in every package but `@walwarden/hosted`, where the one Docker-backed suite
  above fails (13 of its 14 files pass). These need `/tmp` writable: turbo does not pass
  `TMPDIR` to its tasks, and vitest then writes under `/tmp`.
- walwarden: `npm ci --no-audit --no-fund` and `npm run typecheck` pass. `npm test` ran 3769
  tests: 3760 pass, 7 skipped, 2 fail. One failure is an assertion about the text of
  `.github/workflows/deploy.yml` (the repository's own state). The other is
  `packages/ui/test/navigationClientContract.test.ts`, a happy-dom test whose 9 subtests pass
  and whose file is then reported failed after 73 s, alone as well as in the full run; its
  output names no missing tool, and the cause was not traced. npm 11 printed that it did not
  run the install scripts of esbuild, nx, prisma and sharp (`npm install-scripts`); the lane's
  `deploy.yml` uses the npm bundled with Node 24 as well.

## Gaps

- **The Codex review has not run in a Job yet**: the image with Codex is not built, and whether
  bubblewrap can make its namespaces in the agent container on the node is unproven (above).
- **The scrub and the commit check are exact-match** on the credential and its base64 forms
  (above), and nothing stops an agent that is told to send the credential elsewhere.
- **`/tmp`.** The manifest gives the agent container no `/tmp` volume and sets no read-only
  root, so `/tmp` is the container's own writable layer today. The agent command does not need
  it. The Walwarden test runners do (above): if the cluster ever enforces a read-only root, the
  manifest needs an `emptyDir` at `/tmp`.
- **Tests that need Docker** do not run in the agent container (above); a Postgres 16 one
  does, through estate-ci-services, and a headless-browser one does once the repository has
  downloaded its browser.
- **The scoped-signal path of the sandbox is proven only where the kernel has Landlock ABI 6.**
  The test machine and the node (both Linux 6.8, ABI 4) run the PID-namespace path, with the
  `/proc` gap above. `estate-sandbox --check` proves on every run, on the node itself, that a
  process outside cannot be signalled before Claude Code starts.
- **Claude Code's own git commands** in the clone read the clone's configuration, which the
  sandboxed commands can write. `core.fsmonitor` and hooks are switched off for them; a
  `diff.external` or textconv driver named there is not. Which git commands Claude Code runs
  itself, and when, was not traced.
- **A review answer whose verdict is in a code fence, or followed by more text, fails the
  review**; the command does not ask again. The real model complied in every real review run.
- **The kill of the process tree relies on Linux** (`/proc` and the child-subreaper setting).
  Processes are found by parentage: one that Claude Code handed to another service to start
  (there is none in the image) would not be found.
