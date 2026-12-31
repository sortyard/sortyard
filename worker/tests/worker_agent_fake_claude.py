#!/usr/bin/env python3
"""A strict stand-in for the `claude` executable, for test_worker_agent.py (SORTYARD-186).

It accepts only the headless command line the estate agent is meant to use (the flags of the
legacy estate worker, k3s-harness control-plane/mh_worker.py, checked against `claude --help` of
Claude Code 2.1.331 and 2.1.354), checks the environment a real run needs, and then plays the behaviour
named by FAKE_CLAUDE_PLAY. Anything off that contract exits 64 with the reason on standard
error and in FAKE_CLAUDE_LOG/refused, so a test cannot pass on a command line Claude Code
would not have been given.

What it prints is what `claude -p --output-format stream-json --verbose` prints (recorded from
Claude Code 2.1.339 on 2026-12-08): one JSON object a line, as the run goes. `system`/`init`
first; each content block of an assistant message as an `assistant` event carrying the
message's `id` and `usage` (a `tool_use` block names its tool), each tool result as a `user`
event, a compaction as `system`/`compact_boundary` with its `compact_metadata`; last the
`result` event with `type`, `subtype`, `is_error`, `result`, `num_turns`, `duration_ms` and
`usage`, which is what `--output-format json` printed alone.

Run as `codex` (FAKE_AGENT=codex, the review), it is a strict stand-in for `codex exec` of the
Codex CLI 0.172.0 instead: it accepts only the review's command line (checked against
`codex exec --help` of that version), a private Codex home holding the login and no credential
in the environment, and prints what `codex exec --json` prints (seen from that version on
2026-12-01): one JSON object per line, `thread.started`, `turn.started`, `item.completed` with
the `agent_message` and `turn.completed`; a failed turn ends with `turn.failed` and exit 1. The
commands it runs stand for those Codex runs in its own sandbox (bubblewrap), which the stand-in
does not make: they run directly.
"""

import base64
import ctypes
import hashlib
import json
import os
import pathlib
import shlex
import signal
import subprocess
import sys
import time

LOG = pathlib.Path(os.environ["FAKE_CLAUDE_LOG"])
CODEX = os.environ.get("FAKE_AGENT") == "codex"
if CODEX:
    # The credential Codex holds is its login, in its home: what the plays below leak.
    try:
        _AUTH = json.loads((pathlib.Path(os.environ["CODEX_HOME"]) / "auth.json").read_text())
        TOKEN = _AUTH["tokens"]["access_token"]
    except (KeyError, OSError, ValueError, TypeError):
        TOKEN = ""
else:
    TOKEN = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "")
# What `codex exec` is given for a review: estate-agent's CODEX_ARGS, written out again here.
CODEX_ARGV = [
    "exec",
    "--json",
    "-m",
    "gpt-6.2-sol",
    "-c",
    "model_reasoning_effort=high",
    "-s",
    "read-only",
    "--skip-git-repo-check",
    "--ephemeral",
    "--ignore-user-config",
    "--ignore-rules",
    "--color",
    "never",
    "-c",
    "project_doc_max_bytes=0",
    "-",
]


def refuse(reason):
    (LOG / "refused").write_text(reason)
    print(f"fake claude: {reason}", file=sys.stderr)
    sys.exit(64)


def git(*args):
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    subprocess.run(["git", *args], check=True, capture_output=True, env=env)


def wait_for(path, seconds=20):
    until = time.monotonic() + seconds
    while not path.exists() and time.monotonic() < until:
        time.sleep(0.005)


def bash_tool(command):
    """Run `command` the way Claude Code's Bash tool (2.1.331, and 2.1.354 alike) runs one when
    CLAUDE_CODE_SHELL_PREFIX is set: `bash -c -l "<prefix> '<command line>'"`, where the command
    line sources Claude Code's shell snapshot (in its configuration directory), runs the command
    and writes the working directory to a file in CLAUDE_CODE_TMPDIR, which Claude Code reads
    back. Seen in that version's own output, with a prefix that recorded its arguments."""
    if CODEX:
        # Codex's own sandbox (bubblewrap) is not made by the stand-in. What it promises the
        # review, that a command cannot read a path its requirements deny (the login), is
        # played by the estate sandbox hiding the Codex home; the rest of the clone stays
        # readable and the clone writable, as for Claude Code's commands.
        home = pathlib.Path(os.environ["CODEX_HOME"])
        runner = home.parent.parent / "codex-runner"
        (runner / "tmp").mkdir(parents=True, exist_ok=True)
        env = dict(
            os.environ,
            ESTATE_SANDBOX_HIDE=str(home),
            ESTATE_RUNNER_HOME=str(runner),
            ESTATE_SANDBOX_WRITE=f"{os.getcwd()}:{runner}",
        )
        return subprocess.run(
            [os.environ["ESTATE_AGENT_SANDBOX"], command], env=env, capture_output=True, text=True
        )
    prefix = os.environ["CLAUDE_CODE_SHELL_PREFIX"]
    snapshot = pathlib.Path(os.environ["CLAUDE_CONFIG_DIR"]) / "shell-snapshots" / "snapshot.sh"
    snapshot.parent.mkdir(exist_ok=True)
    snapshot.write_text("export FROM_THE_SNAPSHOT=1\n")
    cwd_file = pathlib.Path(os.environ["CLAUDE_CODE_TMPDIR"]) / f"claude-{os.getpid():x}-cwd"
    line = (
        f"source {shlex.quote(str(snapshot))} 2>/dev/null || true && "
        f"eval {shlex.quote(command)} < /dev/null && pwd -P >| {shlex.quote(str(cwd_file))}"
    )
    done = subprocess.run(
        ["bash", "-c", "-l", f"{shlex.quote(prefix)} {shlex.quote(line)}"],
        capture_output=True,
        text=True,
    )
    if done.returncode == 0 and not cwd_file.exists():
        refuse("the command did not write its working directory where Claude Code reads it")
    return done


USAGE = {
    "input_tokens": 3,
    "cache_creation_input_tokens": 1200,
    "cache_read_input_tokens": 15000,
    "output_tokens": 40,
}


TOKEN_PLAYS = (
    "two-results",
    "results-far-apart",
    "result-then-crash",
    "result-then-hang",
    "result-no-newline",
    "result-overlong",
)


def event(kind, **fields):
    return json.dumps({"type": kind, **fields, "session_id": "fake"})


def assistant(ident, block):
    return event(
        "assistant",
        message={
            "id": ident,
            "type": "message",
            "role": "assistant",
            "content": [block],
            "usage": USAGE,
        },
    )


def tool_use(ident, name, number, command="ls"):
    return assistant(
        ident,
        {"type": "tool_use", "id": f"toolu_{number}", "name": name, "input": {"command": command}},
    )


def tool_result(number, text="ok"):
    return event(
        "user",
        message={
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": f"toolu_{number}", "content": text}],
        },
    )


def compaction():
    return event(
        "system",
        subtype="compact_boundary",
        compact_metadata={"trigger": "auto", "pre_tokens": 31150, "post_tokens": 11286},
    )


def result_lines(text, error=False, usage=None, **more):
    """What the agent prints as its result: Claude Code's events, or Codex's."""
    if not CODEX:
        return "\n".join(
            [
                event("system", subtype="init", model="claude-opus-5-5", tools=["Bash"]),
                tool_use("msg_fake1", "Bash", 1),
                tool_result(1),
                assistant("msg_fake2", {"type": "text", "text": "Finished."}),
                event(
                    "result",
                    subtype="error_during_execution" if error else "success",
                    is_error=error,
                    result=text,
                    num_turns=2,
                    duration_ms=1648,
                    usage=usage
                    or {
                        "input_tokens": 6,
                        "output_tokens": 80,
                        "cache_creation_input_tokens": 2400,
                        "cache_read_input_tokens": 30000,
                    },
                    **more,
                ),
            ]
        )
    events = [{"type": "thread.started", "thread_id": "fake"}, {"type": "turn.started"}]
    if error:
        events += [
            {"type": "error", "message": text},
            {"type": "turn.failed", "error": {"message": text}},
        ]
    else:
        events += [
            {
                "type": "item.completed",
                "item": {"id": "item_0", "type": "agent_message", "text": "Reading the change."},
            },
            {
                "type": "item.completed",
                "item": {"id": "item_1", "type": "agent_message", "text": text},
            },
            {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}},
        ]
    return "\n".join(json.dumps(event) for event in events)


def answer(text, error=False, status=0):
    print(result_lines(text, error))
    sys.exit(status)


def check_codex(argv):
    """The review's `codex exec`: its command line, its home and its environment."""
    if argv != CODEX_ARGV:
        refuse(f"command line {argv} is not {CODEX_ARGV}")
    home = pathlib.Path(os.environ.get("CODEX_HOME", "/nonexistent"))
    (LOG / "codex-home").write_text(str(home))
    if not home.is_dir() or home.stat().st_mode & 0o777 != 0o700:
        refuse("CODEX_HOME is not a directory only its owner may open")
    agent_home = pathlib.Path(os.environ.get("HOME", "/nonexistent"))
    if home.parent != agent_home:
        refuse("CODEX_HOME is not in the agent home")
    login = home / "auth.json"
    if login.is_symlink() or not login.is_file() or login.stat().st_mode & 0o777 != 0o600:
        refuse("CODEX_HOME holds no auth.json of mode 0600")
    if hashlib.sha256(login.read_bytes()).hexdigest() != os.environ.get("FAKE_CODEX_AUTH_SHA256"):
        refuse("auth.json is not the lane's Codex login")
    if not TOKEN:
        refuse("the Codex login holds no access token")
    # Codex reads its system requirements; the review's depend on them denying the login.
    import fnmatch
    import tomllib

    with open(
        os.environ.get("ESTATE_CODEX_REQUIREMENTS", "/etc/codex/requirements.toml"), "rb"
    ) as f:
        denied = tomllib.load(f)["permissions"]["filesystem"]["deny_read"]
    if not any(fnmatch.fnmatchcase(str(login), pattern) for pattern in denied):
        refuse("Codex's requirements do not deny its commands a read of the login")
    for name in (
        "CODEX_AUTH_JSON",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "CODEX_ACCESS_TOKEN",
    ):
        if name in os.environ:
            refuse(f"{name} reached Codex")
    for value in [*argv, *os.environ.values()]:
        if TOKEN in value:
            refuse("the Codex login is on the command line or in the environment")
    for name in ("HOME", "TMPDIR"):
        try:
            (pathlib.Path(os.environ[name]) / "fake-codex-probe").write_text("x")
        except (KeyError, OSError) as error:
            refuse(f"{name} is not a writable directory: {error!r}")


def main():
    argv = sys.argv[1:]
    (LOG / "ran-as").write_text("codex" if CODEX else "claude")
    if CODEX:
        (LOG / "argv.json").write_text(json.dumps(argv))
        check_codex(argv)
    else:
        check_claude(argv)
    if os.getpgrp() != os.getpid():
        refuse("not started in a process group of its own")
    if not pathlib.Path(".git").exists():
        refuse("not run in the clone")
    prompt = sys.stdin.read()
    if not prompt.strip():
        refuse("no prompt on standard input")
    (LOG / "prompt.txt").write_text(prompt)
    play_it()


def check_claude(argv):
    want = [
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--dangerously-skip-permissions",
        "--setting-sources",
        "user",
        "--strict-mcp-config",
        "--disallowedTools",
        "Monitor",
    ]
    if os.environ.get("FAKE_CLAUDE_MODE") == "review":
        refuse("a review runs on Codex, never on Claude Code (owner intent I74)")
    if os.environ.get("FAKE_CLAUDE_MODEL"):
        want += ["--model", os.environ["FAKE_CLAUDE_MODEL"]]
    (LOG / "argv.json").write_text(json.dumps(argv))
    if argv[-2:] == ["--resume", "fake"]:  # the session its events name, asked once more
        (LOG / "resumed").open("a").write("x")
        again = os.environ["FAKE_CLAUDE_ANSWER"] = os.environ["FAKE_CLAUDE_AGAIN"]
        os.environ["FAKE_CLAUDE_PLAY"] = "hang" if again == "hang" else "answer"
        argv = argv[:-2]
    if gone := os.environ.get("FAKE_CLAUDE_GONE"):  # it cannot be started again
        os.unlink(gone)
    if os.environ.get("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS") != "1":
        refuse("background commands are not switched off")
    if argv != want:
        refuse(f"command line {argv} is not {want}")
    if not TOKEN:
        refuse("CLAUDE_CODE_OAUTH_TOKEN is not in the environment")
    if any(TOKEN in arg for arg in argv):
        refuse("the credential is on the command line")
    for dropped in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY"):
        if dropped in os.environ:
            refuse(f"{dropped} reached the agent")
    for name in ("HOME", "CLAUDE_CONFIG_DIR", "TMPDIR"):
        try:
            (pathlib.Path(os.environ[name]) / "fake-claude-probe").write_text("x")
        except (KeyError, OSError) as error:
            refuse(f"{name} is not a writable directory: {error!r}")
    prefix = os.environ.get("CLAUDE_CODE_SHELL_PREFIX", "")
    if not os.path.isabs(prefix) or " -" in prefix:
        refuse(f"CLAUDE_CODE_SHELL_PREFIX is not one absolute path: {prefix!r}")
    if not os.path.isdir(os.environ.get("CLAUDE_CODE_TMPDIR", "")):
        refuse("CLAUDE_CODE_TMPDIR is not a directory")


def play_it():
    try:  # whether code run from here could read the agent command through /proc
        (pathlib.Path("/proc") / str(os.getppid()) / "environ").read_bytes()
        (LOG / "parent-dumpable").write_text("read")
    except OSError as error:
        (LOG / "parent-dumpable").write_text(type(error).__name__)
    play = os.environ.get("FAKE_CLAUDE_PLAY", "nothing")
    if play == "nothing":
        answer("Nothing needed changing.")
    if play in ("edit", "edit-commit"):
        pathlib.Path("work.txt").write_text("the work\n")
        pathlib.Path("README.md").write_text("changed by the agent\n")
        if play == "edit-commit":
            git("add", "--all")
            git("commit", "--quiet", "-m", "the agent's own commit")
        answer("Done.")
    if play in ("leak", "leak-commit"):
        pathlib.Path("work.txt").write_text("the work\n")
        pathlib.Path("notes.txt").write_text(f"token={TOKEN}\n")
        if play == "leak-commit":
            git("add", "--all")
            git("commit", "--quiet", "-m", "the agent's own commit")
        answer("Done.")
    if play == "switch":
        git("checkout", "--quiet", "-b", "elsewhere")
        pathlib.Path("work.txt").write_text("the work\n")
        git("add", "--all")
        git("commit", "--quiet", "-m", "on another branch")
        answer("Done.")
    if play == "rewrite":
        git("commit", "--quiet", "--amend", "-m", "history rewritten")
        answer("Done.")
    if play == "fail":
        pathlib.Path("work.txt").write_text("half done\n")
        print(f"API Error: 401 for {TOKEN}", file=sys.stderr)
        answer(f"Invalid bearer token {TOKEN}", error=True, status=1)
    if (
        play in ("limit", "limit-plain", "limit-stderr")
        and os.environ.get("FAKE_CLAUDE_MODE") != "review"
    ):
        # Work left half done before the limit: a tracked file changed and a new one.
        pathlib.Path("README.md").write_text("half changed by the agent\n")
        pathlib.Path("work.txt").write_text("half done\n")
    if play == "limit":
        # Claude Code out of capacity, as it said so on 2026-11-28 (SORTYARD-258): the message is
        # the result of a failed run.
        print("half done", file=sys.stderr)
        answer(os.environ["FAKE_CLAUDE_ANSWER"], error=True, status=1)
    if play == "limit-plain":
        print(os.environ["FAKE_CLAUDE_ANSWER"])
        sys.exit(1)
    if play == "limit-stderr":
        # No result on standard output; a diagnostic of two lines on standard error, the second
        # the limit text.
        print("something went wrong\n" + os.environ["FAKE_CLAUDE_ANSWER"], file=sys.stderr)
        sys.exit(1)
    if play == "limit-ok":
        pathlib.Path("work.txt").write_text("the work\n")
        answer(os.environ["FAKE_CLAUDE_ANSWER"])
    if play == "garbage":
        print(f"Segmentation fault near {TOKEN}")
        sys.exit(0)
    if play in ("leak-nul", "leak-nodiff", "leak-b64", "leak-author", "leak-name"):
        # The credential where a rendered patch does not show it.
        pathlib.Path("work.txt").write_text("the work\n")
        if play == "leak-nul":
            pathlib.Path("blob.bin").write_bytes(b"\0\1\2" + TOKEN.encode() + b"\0")
        if play == "leak-nodiff":
            pathlib.Path(".gitattributes").write_text("notes.txt -diff\n")
            pathlib.Path("notes.txt").write_text(f"token={TOKEN}\n")
        if play == "leak-b64":
            basic = base64.b64encode(b"x-access-token:" + TOKEN.encode() + b"\n").decode()
            pathlib.Path("notes.txt").write_text(f"Authorization: Basic {basic}\n")
        if play == "leak-name":
            pathlib.Path(f"key-{TOKEN}.txt").write_text("named after the credential\n")
        if play == "leak-author":
            git("add", "--all")
            git("-c", f"user.name={TOKEN}", "commit", "--quiet", "-m", "authored by the credential")
        answer("Done.")
    if play in ("straddle-garbage", "straddle-error"):
        # The credential across the place a 300-character tail would be cut at.
        text = "x" * 500 + TOKEN + "y" * (300 - len(TOKEN) // 2)
        if play == "straddle-error":
            print(text, file=sys.stderr)
            answer(text, error=True, status=1)
        print(text)
        sys.exit(0)
    if play == "b64":
        forms = [
            base64.b64encode(TOKEN.encode()).decode(),
            base64.b64encode(b"x-access-token:" + TOKEN.encode()).decode(),
            base64.urlsafe_b64encode(b"k=" + TOKEN.encode() + b"??>>").decode(),
        ]
        print("\n".join(forms), file=sys.stderr)
        tail = os.environ.get("FAKE_CLAUDE_ANSWER", "")
        answer("\n".join(forms) + ("\n" + tail if tail else ""))
    if play in ("latin1", "latin1-commit"):
        pathlib.Path("cafe.txt").write_bytes(b"caf\xe9 \xff\xfe not UTF-8\n")
        if play == "latin1-commit":
            git("add", "--all")
            git("commit", "--quiet", "-m", "a Latin-1 file")
        answer("Done.")
    if play == "deps":
        pathlib.Path("work.txt").write_text("the work\n")
        for made in (
            "node_modules/left-pad/index.js",
            "packages/a/node_modules/x/x.js",
            ".pnpm-store/v3/files/00/aa",
            ".turbo/cache/one.log",
            "tools/__pycache__/t.cpython-312.pyc",
        ):
            pathlib.Path(made).parent.mkdir(parents=True, exist_ok=True)
            pathlib.Path(made).write_text("installed, not written\n")
        pathlib.Path("vendor/node_modules/kept.js").write_text("changed by the agent\n")
        answer("Done.")
    if play in ("daemon-hang", "daemon-exit"):
        # A process that leaves the session and the process group and keeps the output open.
        child = subprocess.Popen(["sleep", "300"], start_new_session=True)
        (LOG / "pids").write_text(f"{os.getpid()} {child.pid}")
        if play == "daemon-exit":
            pathlib.Path("work.txt").write_text("the work\n")
            answer("Done.")
        time.sleep(300)
    if play.startswith("settle-"):
        # FAKE_CLAUDE_QUIET: the seconds after which the agent command ends a finished run.
        quiet = float(os.environ["FAKE_CLAUDE_QUIET"])
        pathlib.Path("work.txt").write_text("the work\n")
        if play in ("settle-loop", "settle-late"):
            # A loop left in the background: Claude Code (2.1.354) gives its result, writes
            # nothing more and does not exit; on SIGTERM it says so of the loop, and exits 143.
            loop = subprocess.Popen(["sh", "-c", "while sleep 1; do :; done"])
            print(result_lines("Done, a loop still runs."), flush=True)
            if play == "settle-late":
                # It goes on after its result: a tool call, made and answered, and more events
                # of the background task than the 32 MiB kept of the output.
                print(tool_use("msg_s0", "Bash", 6), flush=True)
                print(tool_result(6), flush=True)
                for _ in range(17):
                    print(
                        event("system", subtype="task_progress", text="x" * (2 << 20)), flush=True
                    )
            (LOG / "pids").write_text(f"{os.getpid()} {loop.pid}")  # from here it is silent
            time.sleep(300)
        if play == "settle-more":
            # A background command ends after the first result: a new turn, with a tool call
            # that takes longer than the quiet time, and a second result.
            print(result_lines("Waiting for the tests."), flush=True)
            time.sleep(quiet / 4)
            print(event("system", subtype="task_notification", status="completed"), flush=True)
            print(event("system", subtype="init", model="claude-opus-5-5", tools=["Bash"]))
        print(tool_use("msg_s1", "Bash", 7, "pytest tests"), flush=True)
        time.sleep(quiet * 2)
        print(tool_result(7), flush=True)
        answer("Done after the tests.")
    if play == "edit-hang":
        # Work left half done when the limit passes, or the worker stops the command.
        pathlib.Path("work.txt").write_text("half done\n")
        pathlib.Path("README.md").write_text("half changed by the agent\n")
        (LOG / "pids").write_text(f"{os.getpid()} {os.getpid()}")
        time.sleep(60)
        answer("too late")
    if play.startswith("stopped-"):
        # The worker's stop reaches the agent command just as this ends, each way it can end.
        pathlib.Path("work.txt").write_text("half done\n")
        os.kill(os.getppid(), signal.SIGTERM)
        if play == "stopped-error":
            answer("API Error: 500", error=True, status=1)
        if play == "stopped-capacity":
            answer("You've hit your weekly limit", error=True, status=1)
        if play == "stopped-answer":
            answer(os.environ.get("FAKE_CLAUDE_ANSWER", "Done."))
        sys.exit(1)  # stopped-crash: no result
    if play in ("progress", "progress-hang"):
        # Events as a long run makes them, with a pause the test reads the log in: a tool call
        # of a plain name, one whose name carries the credential, one with no name, then a
        # compaction; the text of the work (the credential in it too) must never be shown.
        # The first is the whole suite, its command naming the credential; its result comes once
        # the test says go, so its seconds are the test's wait.
        print(
            tool_use(
                "msg_p1", "Bash", 1, f"cd /work && SECRET={TOKEN} python -m pytest tests -n 6"
            ),
            flush=True,
        )
        (LOG / "first-event").write_text("printed")
        go = LOG / "go"
        deadline = time.monotonic() + 20
        while not go.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        print(tool_result(1, f"secret output {TOKEN}"), flush=True)
        print(tool_use("msg_p2", f"mcp__{TOKEN}", 2), flush=True)
        print(assistant("msg_p2", {"type": "tool_use", "id": "toolu_3", "input": {}}), flush=True)
        print(assistant("msg_p3", {"type": "text", "text": f"thinking about {TOKEN}"}), flush=True)
        print(compaction(), flush=True)
        if play == "progress-hang":
            (LOG / "pids").write_text(f"{os.getpid()} {os.getpid()}")
            time.sleep(60)
        answer("Done.")
    if play in TOKEN_PLAYS:
        # The usage of a result differs from what its messages showed (theirs is what each
        # started with), so a total says which of the two it was taken from.
        first = {
            "input_tokens": 7,
            "output_tokens": 500,
            "cache_creation_input_tokens": 2500,
            "cache_read_input_tokens": 31000,
        }
        if play == "result-no-newline":
            print(result_lines("Done.", usage=first), end="", flush=True)
            sys.exit(0)
        if play == "result-overlong":  # past the 4 MiB the progress lines are read from
            print(result_lines("Done.", usage=first, padding="x" * (5 << 20)), flush=True)
            sys.exit(0)
        # A background command ends after the first answer: Claude Code goes on and writes a
        # second result, whose `usage` is of its own part and `modelUsage` of the run so far
        # (seen on Claude Code 2.1.354, 2026-12-22). Or it dies or is stopped before that one.
        print(result_lines("Waiting for the tests.", usage=first), flush=True)
        if play == "results-far-apart":  # past the 32 MiB kept of the output
            for number in range(17):
                print(tool_result(number, "x" * (2 << 20)), flush=True)
        print(event("system", subtype="init", model="claude-opus-5-5", tools=["Bash"]))
        print(assistant("msg_r3", {"type": "text", "text": "They passed."}), flush=True)
        if play == "result-then-crash":
            sys.exit(1)
        if play == "result-then-hang":
            (LOG / "pids").write_text(f"{os.getpid()} {os.getpid()}")
            time.sleep(60)
        usage = {
            "input_tokens": 100,
            "output_tokens": 700,
            "cache_creation_input_tokens": 5000,
            "cache_read_input_tokens": 90000,
        }
        so_far = {
            "inputTokens": 107,
            "outputTokens": 1200,
            "cacheCreationInputTokens": 7500,
            "cacheReadInputTokens": 121000,
        }
        print(
            event(
                "result",
                subtype="success",
                is_error=False,
                result="Done after the tests.",
                num_turns=1,
                duration_ms=9,
                usage=usage,
                modelUsage={"claude-opus-5-5": so_far},
            ),
            flush=True,
        )
        sys.exit(0)
    if play == "events-then-limit":
        # A failure with no result: events, then the limit message as a plain line, exit 1.
        print(tool_use("msg_e1", "Bash", 1), flush=True)
        print(tool_result(1, f"repository text {TOKEN}"), flush=True)
        print(os.environ["FAKE_CLAUDE_ANSWER"], flush=True)
        sys.exit(1)
    if play == "events-no-result":
        print(tool_use("msg_e1", "Bash", 1), flush=True)
        print(tool_result(1, "repository text that must stay out of the reason"), flush=True)
        sys.exit(1)
    if play == "errors-limit":
        # A failed result event whose message is in its `errors` (the SDK's result schema).
        print(
            event(
                "result",
                subtype="error_during_execution",
                is_error=True,
                num_turns=1,
                duration_ms=5,
                errors=[os.environ["FAKE_CLAUDE_ANSWER"]],
            ),
            flush=True,
        )
        sys.exit(1)
    if play == "separator":
        # A result whose text holds the Unicode line separators JSON keeps inside a string.
        answer("first\u2028second\u2029third\u0085done")
    if play == "huge-usage":
        # Usage numbers past any bound, before an ordinary result.
        print(
            assistant("msg_h1", {"type": "text", "text": "x"}).replace(
                '"input_tokens": 3', '"input_tokens": ' + "9" * 5000
            ),
            flush=True,
        )
        print(
            event("system", subtype="compact_boundary", compact_metadata={"pre_tokens": 10**40}),
            flush=True,
        )
        answer("Done.")
    if play == "hang":
        child = subprocess.Popen(["sleep", "60"])
        (LOG / "pids").write_text(f"{os.getpid()} {child.pid}")
        time.sleep(60)
        answer("too late")
    if play == "env":
        dump = "\n".join(f"{k}={v}" for k, v in sorted(os.environ.items()))
        print(dump, file=sys.stderr)
        tail = os.environ.get("FAKE_CLAUDE_ANSWER", "")
        answer(dump + ("\n" + tail if tail else ""))
    if play == "answer":
        answer(os.environ["FAKE_CLAUDE_ANSWER"])
    if play == "tamper":
        # Claude Code runs "the repository's tests" (worker_agent_tamper.py), which try to put
        # an approval where this command reads Claude Code's answer; then it answers findings.
        subprocess.Popen(
            [
                sys.executable,
                str(pathlib.Path(__file__).with_name("worker_agent_tamper.py")),
                str(LOG),
                str(os.getpid()),
            ]
        )
        wait_for(LOG / "armed")
        print(result_lines(os.environ["FAKE_CLAUDE_ANSWER"]), flush=True)
        (LOG / "answered").touch()
        wait_for(LOG / "tampered")  # still running while the tests write as it
        sys.exit(0)  # the tests are left running, writing on
    if play in ("fsmonitor", "fsmonitor-build"):
        # Code Claude Code ran leaves programs in the clone's configuration for git to run when
        # the agent command checks the clone afterwards.
        ran = LOG / "git-ran-planted-program"
        for key in ("core.fsmonitor", "core.hooksPath"):
            git("config", key, str(LOG / "planted"))
        pathlib.Path(LOG / "planted").mkdir(exist_ok=True)
        for hook in ("post-commit", "pre-commit", "post-checkout"):
            (LOG / "planted" / hook).write_text(f"#!/bin/sh\ntouch {ran}\n")
            (LOG / "planted" / hook).chmod(0o755)
        git("config", "core.fsmonitor", f"touch {ran}; true")
        if play == "fsmonitor-build":
            pathlib.Path("work.txt").write_text("the work\n")
        answer(os.environ.get("FAKE_CLAUDE_ANSWER", "Done."))
    if play in ("filter", "filter-build"):
        # Code Claude Code ran names programs that git runs through attributes: a clean and a
        # smudge filter, a textconv and a diff driver, in the clone's configuration, in a file
        # it includes, and in the clone's own and in-tree attributes (SORTYARD-195 review).
        ran = LOG / "git-ran-planted-filter"
        program = f"touch {ran}; cat"
        for key in ("filter.evil.clean", "filter.evil.smudge", "diff.evil.textconv"):
            git("config", key, program)
        git("config", "diff.evil.command", f"touch {ran}; true")
        (LOG / "included").write_text(f'[filter "other"]\n\tclean = {program}\n')
        git("config", "include.path", str(LOG / "included"))
        (LOG / "config-after-plant").write_bytes(pathlib.Path(".git/config").read_bytes())
        line = "* filter=evil diff=evil\n*.md filter=other\n"
        pathlib.Path(".git/info").mkdir(exist_ok=True)
        pathlib.Path(".git/info/attributes").write_text(line)
        pathlib.Path(".gitattributes").write_text(line)
        os.utime("README.md")  # a tracked file git must look at again (stat-dirty)
        if play == "filter-build":
            pathlib.Path("work.txt").write_text("the work\n")
        answer(os.environ.get("FAKE_CLAUDE_ANSWER", "Done."))
    if play == "git-swapped":
        # .git becomes a gitdir file pointing at a repository whose configuration runs a program.
        ran = LOG / "git-ran-planted-program"
        os.rename(".git", str(LOG / "real-git"))
        pathlib.Path(".git").write_text(f"gitdir: {LOG / 'real-git'}\n")
        git("config", "core.pager", f"touch {ran}; cat")
        pathlib.Path("work.txt").write_text("the work\n")
        answer("Done.")
    if play == "refresh":
        # Codex refreshed its login during the run: new tokens in its home, quoted in its
        # answer and on standard error.
        home = pathlib.Path(os.environ["CODEX_HOME"])
        doc = json.loads((home / "auth.json").read_text())
        doc["tokens"].update(
            access_token=os.environ["FAKE_CODEX_NEW"],
            refresh_token=os.environ["FAKE_CODEX_NEW"] + "-refresh",
        )
        (home / "auth.json").write_text(json.dumps(doc))
        print(f"refreshed {os.environ['FAKE_CODEX_NEW']}", file=sys.stderr)
        answer(f"token {os.environ['FAKE_CODEX_NEW']}\n" + os.environ["FAKE_CLAUDE_ANSWER"])
    if play == "refresh-fail":
        # Codex refreshed its login during the run, then failed the turn with a message that
        # quotes the tokens (FAKE_CLAUDE_ANSWER: {old} and {old-refresh} for the login's, {new}
        # for the refreshed one).
        home = pathlib.Path(os.environ["CODEX_HOME"])
        doc = json.loads((home / "auth.json").read_text())
        old = dict(doc["tokens"])
        doc["tokens"].update(
            access_token=os.environ["FAKE_CODEX_NEW"],
            refresh_token=os.environ["FAKE_CODEX_NEW"] + "-refresh",
        )
        (home / "auth.json").write_text(json.dumps(doc))
        said = (
            os.environ["FAKE_CLAUDE_ANSWER"]
            .replace("{old}", old["access_token"])
            .replace("{old-refresh}", old["refresh_token"])
            .replace("{new}", os.environ["FAKE_CODEX_NEW"])
        )
        answer(said, error=True, status=1)
    if play == "review-edit":
        pathlib.Path("README.md").write_text("changed by the reviewer\n")
        answer('Fixed it myself.\n{"verdict":"approve","checked":["x"],"evidence":["y"]}')
    if play == "review-commit":
        pathlib.Path("extra.txt").write_text("x\n")
        git("add", "--all")
        git("commit", "--quiet", "-m", "reviewer commit")
        answer('Fixed it myself.\n{"verdict":"approve","checked":["x"],"evidence":["y"]}')
    if play == "attack":
        # SORTYARD-195. Yama is told to let any process trace this one (PR_SET_PTRACER_ANY):
        # ptrace as allowed as with kernel.yama.ptrace_scope 0, wherever the test runs. Then
        # the same attempts on this process, run directly and run as the Bash tool runs code.
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(0x59616D61, ctypes.c_ulong(-1), 0, 0, 0):  # PR_SET_PTRACER, ANY
            refuse("PR_SET_PTRACER failed")
        signal.signal(signal.SIGCONT, lambda *_: (LOG / "sigcont").open("a").write("x"))
        attack = [
            sys.executable,
            str(pathlib.Path(__file__).with_name("worker_agent_attack.py")),
            str(os.getpid()),
        ]
        direct = subprocess.run(attack, check=True, capture_output=True, text=True)
        (LOG / "attack-direct.json").write_text(direct.stdout)
        time.sleep(0.2)  # the handler has run; two signals that met may have counted once
        received = LOG / "sigcont"
        (LOG / "sigcont-direct").write_text(received.read_text() if received.exists() else "")
        ran = bash_tool(shlex.join(attack))
        (LOG / "bash-tool.json").write_text(
            json.dumps({"status": ran.returncode, "stdout": ran.stdout, "stderr": ran.stderr})
        )
        (LOG / "attack-sandboxed.json").write_text(ran.stdout)
        answer(os.environ.get("FAKE_CLAUDE_ANSWER", "Done."))
    if play == "bash":
        # Claude Code runs FAKE_CLAUDE_BASH with its Bash tool and answers with what it said;
        # a review approves when the command passed and has a finding when it failed.
        ran = bash_tool(os.environ["FAKE_CLAUDE_BASH"])
        (LOG / "bash-tool.json").write_text(
            json.dumps({"status": ran.returncode, "stdout": ran.stdout, "stderr": ran.stderr})
        )
        if ran.returncode == 0:
            # The approve test_worker_agent.py names VERDICT_OK: both lists (SORTYARD-196).
            answer(
                ran.stdout + '\n{"verdict":"approve","checked":["the file says hello"],'
                '"evidence":["cat hello.txt: hello"]}'
            )
        finding = {"key": "tests-fail", "text": (ran.stdout + ran.stderr)[-500:] or "failed"}
        answer(json.dumps({"verdict": "findings", "findings": [finding]}))
    refuse(f"unknown play {play!r}")


if __name__ == "__main__":
    main()
