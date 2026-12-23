"""SORTYARD-186 (SY-V3-ESTATE-WORKER): the estate worker's agent command, sortyard-worker/.

Run: pytest -q   (from the repository root; .github/workflows/test.yml runs the same)

The agent command (worker/agent.py) runs for real, as a process, in a real temporary git clone
with the brief on standard input, the way `sortyard-worker agent` runs it. The one stand-in is
the `claude` executable on PATH: worker_agent_fake_claude.py, which refuses any command line or
environment other than the one Claude Code is meant to get and then plays a scripted behaviour.
No test calls a model, a registry, GitHub or a cluster.

What the worker entry point accepts as a review answer is held by worker_agent_contract.json,
recorded from `_verdict` of sortyard/sortyard src/sortyard/services/worker.py (the commit is in
the file). The tests also run that function itself on the contract's cases and on the agent's
real review output: from SORTYARD_SRC when it names a sortyard checkout, else from the installed
sortyard package. The agent command needs that package anyway (it reads Claude Code's answer
through its AttestedOutput), and CI installs it at the commit test.yml pins; with neither, the
replay test is skipped and the recorded contract stands.

The ticket's acceptance lines, and the class that holds each:
- "build and fix end with a commit on the branch or a non-zero exit with the reason": BuildAndFix
- "review ends its answer with one verdict line the worker entry point accepts": Review
- "the model credential never appears in the output": Credential
- SORTYARD-195, "in a container shaped like the Job, with ptrace allowed by the kernel, a child
  of the agent cannot attach to the agent": JobShapedContainer (Docker and the published worker
  image), and Sandboxed for the same on this machine's kernel without a container.
- SORTYARD-258 (SY-V3-MODEL-CAPACITY-WAIT), "a Claude Code limit message is reported as outcome
  capacity with the reset time; other failures are unchanged": ModelCapacity

The commands the stand-in runs as Claude Code's Bash tool go through the real sandbox
(sandbox.py) when this machine's kernel can make it; where it cannot, a stand-in that only runs
the command takes its place for the tests that are not about the sandbox, and the tests that are
about it are skipped with the reason.
"""

import base64
import contextlib
import fnmatch
import hashlib
import importlib.util
import io
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
WORKER = HERE.parent
AGENT = WORKER / "agent.py"
FAKE = HERE / "worker_agent_fake_claude.py"
SANDBOX = WORKER / "sandbox.py"
CONTRACT = json.loads((HERE / "worker_agent_contract.json").read_text())
TOKEN = "sk-ant-oat01-FAKE-not-a-credential-7f3a9c2e"
# The review's Codex login (CODEX_AUTH_JSON): a ChatGPT login of the Codex CLI, every token fake.
CODEX_TOKEN = "eyJhbGciOiJSUzI1NiJ9.FAKE-codex-access-not-a-credential-3b9d1f"
CODEX_REFRESH = "rt_FAKE-codex-refresh-not-a-credential-81c2a7"
CODEX_ID = "eyJhbGciOiJSUzI1NiJ9.FAKE-codex-id-not-a-credential-55e0b3"
CODEX_AUTH = json.dumps(
    {
        "auth_mode": "chatgpt",
        "OPENAI_API_KEY": None,
        "tokens": {
            "id_token": CODEX_ID,
            "access_token": CODEX_TOKEN,
            "refresh_token": CODEX_REFRESH,
            "account_id": "acct-fake",
        },
        "last_refresh": "2026-11-30T00:00:00Z",
    }
)
ITEM, BRANCH = "SORTYARD-999", "sortyard/SORTYARD-999"
ZEROS = "0" * 40
# A review answer the worker entry point reads as an approval: it names what the reviewer
# checked and what it ran (sortyard/sortyard SORTYARD-196, SY-V3-REVIEW-STEERING).
VERDICT_OK = (
    '{"verdict":"approve","checked":["the file says hello"],"evidence":["cat hello.txt: hello"]}'
)


def reviewed(verdict):
    """An approve as the command prints it: the reviewer it ran is the last evidence entry."""
    said = json.loads(verdict)
    said["evidence"] = [*said["evidence"], "reviewer: codex gpt-6.2-sol effort high"]
    return json.dumps(said, separators=(",", ":"))


APPROVED = reviewed(VERDICT_OK)


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


agent = _load("estate_agent", AGENT)
# The real worker entry point: a sortyard checkout's when one is named, else the installed one
# (it is standard library only).
_SRC = os.environ.get("SORTYARD_SRC")
if _SRC:
    real_worker = _load(
        "sortyard_services_worker", pathlib.Path(_SRC) / "src/sortyard/services/worker.py"
    )
else:
    try:
        from sortyard.services import worker as real_worker
    except ImportError:
        real_worker = None


def verify_reader():
    """The real worker's `_verdict` when it reads a verify round (it takes the recorded keys:
    sortyard ce19318 and later), else None. CI's last step installs the on-prem kernel's
    commit and sets ESTATE_VERIFY_REPLAY_REQUIRED=1, where None is a failure, not a skip."""
    if real_worker is None:
        return None
    import inspect

    if len(inspect.signature(real_worker._verdict).parameters) < 3:
        return None
    return real_worker._verdict


VERIFY_READER = verify_reader()
if os.environ.get("ESTATE_VERIFY_REPLAY_REQUIRED") == "1" and VERIFY_READER is None:
    raise RuntimeError(
        "ESTATE_VERIFY_REPLAY_REQUIRED=1 but the sortyard here reads no verify round"
    )
needs_verify_reader = unittest.skipIf(
    VERIFY_READER is None,
    "the sortyard here (the pin of the main test step) reads no verify round: the recorded "
    "verify contract stands; CI's on-prem step replays it on the kernel's own commit",
)


def sandbox_here():
    """What `sandbox.py --check` says on this machine: (kind, "") or ("", why there is none)."""
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="worker-sandbox-check-"))
    try:
        for made in ("hidden", "runner/tmp"):
            (tmp / made).mkdir(parents=True)
        env = {
            "PATH": os.environ["PATH"],
            "ESTATE_SANDBOX_HIDE": str(tmp / "hidden"),
            "ESTATE_SANDBOX_WRITE": str(tmp / "runner"),
            "ESTATE_RUNNER_HOME": str(tmp / "runner"),
        }
        if os.environ.get("LD_LIBRARY_PATH"):  # a CI Python (setup-python) needs it to start
            env["LD_LIBRARY_PATH"] = os.environ["LD_LIBRARY_PATH"]
        done = subprocess.run(
            [sys.executable, "-I", str(SANDBOX), "--check"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if done.returncode == 0:
        return done.stdout.strip(), ""
    return "", done.stderr.strip() or f"exit {done.returncode}"


SANDBOX_KIND, NO_SANDBOX = sandbox_here()
# Where the sandbox must be made (CI sets ESTATE_SANDBOX_REQUIRED=1), a host on which
# `--check` fails is a failure of the run, not a reason to skip: a broken ruleset must not look
# like an unsupported kernel.
if os.environ.get("ESTATE_SANDBOX_REQUIRED") == "1" and not SANDBOX_KIND:
    raise RuntimeError(f"ESTATE_SANDBOX_REQUIRED=1 but sandbox.py --check failed: {NO_SANDBOX}")
needs_sandbox = unittest.skipUnless(SANDBOX_KIND, f"no sandbox on this machine: {NO_SANDBOX}")


def worker_reads(answer):
    """What the worker entry point makes of a review answer: its result, or None for a failed
    result. The real `_verdict` when SORTYARD_SRC is set; otherwise the agent's own check, which
    ContractHeld proves equal to the recorded contract."""
    if real_worker is not None:
        try:
            return real_worker._verdict(answer, ZEROS)
        except real_worker.WorkerError:
            return None
    return None if agent.verdict_error(answer) else {"outcome": "read"}


def brief_text(mode, finding=None):
    """The brief text as `brief` of sortyard src/sortyard/lane/worker.py writes it."""
    spec = {"id": ITEM, "outcome": "the file says hello"}
    lines = [
        f"Item {ITEM} in repository example/scratch.",
        f"Base branch: main. Work branch: {BRANCH} (checked out here).",
        "The item's spec:",
        json.dumps(spec, indent=2, sort_keys=True),
    ]
    if mode == "fix":
        lines += ["Fix this finding, and nothing else:", json.dumps(finding or {}, indent=2)]
    if mode == "review":
        lines += [
            f"Review the change on {BRANCH} against main and the spec. "
            "Change nothing. End your answer with one line holding a single JSON object: "
            '{"verdict":"approve","checked":[...],"evidence":[...]} or {"verdict":"findings","findings":[{"key":"<a short stable '
            'name for the finding>","text":"<what is wrong and where>"}]}, most important first.'
        ]
    else:
        lines += ["Commit your work on the checked-out branch. Do not push; the worker pushes."]
    return "\n".join(lines) + "\n"


class Case(unittest.TestCase):
    """A bare remote, a clone of it prepared as `sortyard-worker clone` prepares it, and the
    fake `claude` first on PATH."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="worker-agent-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.work, self.clone = self.tmp / "work", self.tmp / "work" / "clone"
        self.log, self.origin = self.tmp / "log", self.tmp / "origin.git"
        bin_dir = self.tmp / "bin"
        for made in (self.work, self.log, bin_dir):
            made.mkdir()
        (bin_dir / "claude").write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" "$@"\n')
        (bin_dir / "claude").chmod(0o755)
        # The same stand-in, as `codex exec` (the review).
        (bin_dir / "codex").write_text(
            f'#!/bin/sh\nFAKE_AGENT=codex exec "{sys.executable}" "{FAKE}" "$@"\n'
        )
        (bin_dir / "codex").chmod(0o755)
        # The real sandbox where this kernel can make one; else a stand-in that only runs the
        # command (the tests about the sandbox are skipped then).
        sandbox = bin_dir / "estate-sandbox"
        if SANDBOX_KIND:
            sandbox.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{SANDBOX}" "$@"\n')
        else:
            sandbox.write_text(
                '#!/bin/sh\n[ "$1" = --check ] && { echo "a stand-in: no sandbox"; exit 0; }\n'
                'exec bash -c "$1"\n'
            )
        sandbox.chmod(0o755)
        # The caller's environment (a CI Python may need its LD_LIBRARY_PATH to start), without
        # anything that would configure the agent command or the stand-in.
        inherited = {
            name: value
            for name, value in os.environ.items()
            if not name.startswith(("ESTATE_", "FAKE_", "SORTYARD_", "GIT_", "CODEX_"))
        }
        self.env = {
            **inherited,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "CLAUDE_CODE_OAUTH_TOKEN": TOKEN,
            "CODEX_AUTH_JSON": CODEX_AUTH,
            "FAKE_CODEX_AUTH_SHA256": hashlib.sha256(CODEX_AUTH.encode()).hexdigest(),
            "ANTHROPIC_API_KEY": "another-credential-that-must-not-reach-claude",
            "SORTYARD_WORKDIR": str(self.work),
            "FAKE_CLAUDE_LOG": str(self.log),
            "ESTATE_AGENT_SANDBOX": str(sandbox),
            # The Codex requirements of the image (codex-requirements.toml), for this workspace.
            "ESTATE_CODEX_REQUIREMENTS": str(self.tmp / "codex-requirements.toml"),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        # The memory-backed volume a script run's Job mounts for its script.
        self.memory = pathlib.Path(tempfile.mkdtemp(dir="/dev/shm", prefix="worker-agent-test-"))
        self.addCleanup(shutil.rmtree, self.memory, ignore_errors=True)
        self.env["SORTYARD_SCRIPT_DIR"] = str(self.memory)
        (self.tmp / "codex-requirements.toml").write_text(
            (WORKER / "codex-requirements.toml").read_text().replace("/work/", f"{self.work}/")
        )
        seed = self.tmp / "seed"
        self.git("init", "--quiet", "--initial-branch", "main", str(seed), cwd=self.tmp)
        self.git("config", "user.name", "seed", cwd=seed)
        self.git("config", "user.email", "seed@example.invalid", cwd=seed)
        (seed / "README.md").write_text("scratch\n")
        (seed / "vendor" / "node_modules").mkdir(parents=True)  # tracked on purpose
        (seed / "vendor" / "node_modules" / "kept.js").write_text("vendored\n")
        self.git("add", "--all", cwd=seed)
        self.git("commit", "--quiet", "-m", "start", cwd=seed)
        self.git("checkout", "--quiet", "-b", BRANCH, cwd=seed)
        (seed / "hello.txt").write_text("hello\n")
        self.git("add", "--all", cwd=seed)
        self.git("commit", "--quiet", "-m", "the change under review", cwd=seed)
        self.git("clone", "--quiet", "--bare", str(seed), str(self.origin), cwd=self.tmp)
        self.git("clone", "--quiet", str(self.origin), str(self.clone), cwd=self.tmp)
        self.git("config", "user.name", "sortyard-worker")
        self.git("config", "user.email", "worker@sortyard.invalid")

    def git(self, *args, cwd=None):
        env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        done = subprocess.run(
            ["git", *args], cwd=cwd or self.clone, env=env, capture_output=True, text=True
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def checkout(self, mode):
        """What `clone` of the worker entry point does for each mode."""
        if mode == "build":
            self.git("checkout", "--quiet", "-B", BRANCH, "refs/remotes/origin/main")
        elif mode == "fix":
            self.git("checkout", "--quiet", "-B", BRANCH, f"refs/remotes/origin/{BRANCH}")
        else:
            self.git("checkout", "--quiet", "--detach", f"refs/remotes/origin/{BRANCH}")
        return self.git("rev-parse", "HEAD")

    def run_agent(self, mode, play, *args, brief=None, limit="20", **env):
        """Run the real command; returns the finished process (text, both streams kept)."""
        return subprocess.run(
            self.agent_argv(mode, limit, *args),
            input=brief_text(mode) if brief is None else brief,
            cwd=self.clone,
            env=self.agent_env(mode, play, **env),
            capture_output=True,
            text=True,
            timeout=60,
        )

    def agent_argv(self, mode, limit="20", *args):
        return [sys.executable, str(AGENT), mode, *(["--limit", limit] if limit else []), *args]

    def agent_env(self, mode, play, **env):
        fake_mode = "review" if mode == "review" else "work"
        return {**self.env, "FAKE_CLAUDE_PLAY": play, "FAKE_CLAUDE_MODE": fake_mode, **env}

    def fake_pids(self):
        """The stand-in's process and the one it started, once it has written them down."""
        deadline = time.monotonic() + 20
        while not (self.log / "pids").exists() or len((self.log / "pids").read_text().split()) < 2:
            self.assertLess(time.monotonic(), deadline, "the stand-in never started")
            time.sleep(0.02)
        return (self.log / "pids").read_text().split()

    def claude_ran(self):
        return (self.log / "argv.json").exists()

    def assert_fake_accepted(self):
        """The stand-in was given the command line and environment Claude Code needs."""
        self.assertTrue(self.claude_ran(), "claude was never run")
        refused = self.log / "refused"
        self.assertFalse(refused.exists(), refused.read_text() if refused.exists() else "")

    @staticmethod
    def gone(pid):
        """Whether the process has ended (a killed orphan is reaped a moment later)."""
        stat, deadline = pathlib.Path(f"/proc/{pid}/stat"), time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                if stat.read_text().rsplit(")", 1)[1].split()[0] == "Z":
                    return True
            except OSError:
                return True
            time.sleep(0.02)
        return False

    def commits_since(self, start):
        return self.git("rev-list", f"{start}..HEAD").split()

    def remote_refs(self):
        return self.git("for-each-ref", "--format=%(refname) %(objectname)", cwd=self.origin)


class BuildAndFix(Case):
    """build and fix end with a commit on the branch or a non-zero exit with the reason."""

    def test_work_left_uncommitted_is_committed_on_the_branch_and_not_pushed(self):
        for mode in ("build", "fix"):
            with self.subTest(mode=mode):
                start, remote = self.checkout(mode), self.remote_refs()
                done = self.run_agent(mode, "edit")
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assert_fake_accepted()
                self.assertEqual(len(self.commits_since(start)), 1)
                self.assertEqual(self.git("symbolic-ref", "--short", "HEAD"), BRANCH)
                self.assertEqual(self.git("status", "--porcelain"), "")
                self.assertEqual(self.git("show", "HEAD:work.txt"), "the work")
                self.assertEqual(self.remote_refs(), remote)  # nothing was pushed
                # The brief reached Claude Code whole, on standard input, followed by the note on
                # keeping the branch's history; a fix's also by the note on CI's services (FixPrompt).
                prompt = (self.log / "prompt.txt").read_text()
                self.assertTrue(prompt.startswith(brief_text(mode).rstrip() + "\n\n"))
                self.assertIn(agent.HISTORY_NOTE, prompt)
                if mode == "build":
                    self.assertEqual(
                        prompt, brief_text(mode).rstrip() + "\n\n" + agent.HISTORY_NOTE + "\n"
                    )
                else:
                    self.assertIn(agent.CI_SERVICES_NOTE, prompt)

    def test_a_fix_answering_stuck_ends_its_output_with_the_stuck_line(self):
        # sortyard SY-DEC-034: the worker reads a fix's stuck from the last line of its answer.
        # This command's own no-change notice comes before the answer, never after it.
        stuck = '{"outcome":"stuck","reason":"needs a design choice"}'
        start = self.checkout("fix")
        done = self.run_agent("fix", "answer", FAKE_CLAUDE_ANSWER="Nothing I can change.\n" + stuck)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("no-change: the fix ended with no commit", done.stdout)
        self.assertEqual(done.stdout.strip().splitlines()[-1], stuck)
        self.assertEqual(self.git("rev-parse", "HEAD"), start)

    def test_a_stop_while_the_work_is_committed_prints_no_answer(self):
        # A stop that arrives while keep_work commits is recorded (_STOPS) and the run exits as
        # stopped: like a run stopped before Claude Code ended, it gives no answer to read.
        def stopped_while_committing(*args, **kwargs):
            agent._STOPS["signum"] = signal.SIGTERM
            return 0

        out = io.StringIO()
        saved = dict(agent._STOPS)
        try:
            with (
                mock.patch.object(agent, "git", return_value="sortyard/x"),
                mock.patch.object(agent, "keep_git"),
                mock.patch.object(agent, "seal_git"),
                mock.patch.object(agent, "run_claude", return_value="the answer"),
                mock.patch.object(agent, "keep_work", side_effect=stopped_while_committing),
                contextlib.redirect_stdout(out),
                self.assertRaises(agent.Kept),
            ):
                agent.work("fix", "brief", "", 20.0)
        finally:
            agent._STOPS.clear()
            agent._STOPS.update(saved)
        self.assertNotIn("the answer", out.getvalue())

    def test_the_agents_own_commit_is_kept_as_it_is(self):
        for mode in ("build", "fix"):
            with self.subTest(mode=mode):
                start = self.checkout(mode)
                done = self.run_agent(mode, "edit-commit")
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assert_fake_accepted()
                self.assertEqual(len(self.commits_since(start)), 1)
                self.assertEqual(self.git("log", "-1", "--format=%s"), "the agent's own commit")

    def test_a_build_that_finds_nothing_to_change_exits_0_and_says_no_change(self):
        # must_allow: a build that finds nothing to change ending with no commit and a clear
        # no-change exit. It does not claim a commit: the worker then reports `no-change`.
        start = self.checkout("build")
        done = self.run_agent("build", "nothing")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_fake_accepted()
        self.assertIn("no-change", done.stdout)
        self.assertNotIn("commit(s)", done.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD"), start)

    def test_a_fix_that_finds_nothing_to_change_exits_0_and_says_no_change(self):
        # SORTYARD-240 (SY-V3-RED-FIXED-ON-BASE): a fix whose finding the change does not cause
        # (a check whose cause is already fixed on the base) commits nothing and says
        # no-change; the worker reports it and the kernel looks at the checks again.
        start = self.checkout("fix")
        done = self.run_agent("fix", "nothing")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_fake_accepted()
        self.assertIn("no-change: the fix ended with no commit", done.stdout)
        self.assertNotIn("commit(s)", done.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD"), start)

    def test_a_claude_failure_exits_non_zero_with_the_reason_and_commits_nothing(self):
        # must_catch: a build that ends with no commit being reported as success. A failed
        # run's half-done work is not committed and the exit is not 0.
        for mode in ("build", "fix"):
            for play, reason in (("fail", "Claude Code failed"), ("garbage", "with no result")):
                with self.subTest(mode=mode, play=play):
                    start = self.checkout(mode)
                    done = self.run_agent(mode, play)
                    self.assertEqual(done.returncode, 1)
                    self.assert_fake_accepted()
                    self.assertIn(reason, done.stderr)
                    self.assertEqual(self.git("rev-parse", "HEAD"), start)
                    self.git("checkout", "--quiet", "--force", "HEAD")
                    self.git("clean", "-fdq")

    def test_a_run_past_the_time_limit_is_stopped_and_exits_non_zero(self):
        # must_catch: an agent run with no time limit.
        for mode in ("build", "fix", "review"):
            with self.subTest(mode=mode):
                start, began = self.checkout(mode), time.monotonic()
                done = self.run_agent(mode, "hang", limit="1")
                self.assertLess(time.monotonic() - began, 10)
                self.assertEqual(done.returncode, 124)
                self.assert_fake_accepted()
                self.assertIn("time limit of 1 s", done.stderr)
                self.assertEqual(done.stdout, "")
                self.assertEqual(self.git("rev-parse", "HEAD"), start)
                for pid in (self.log / "pids").read_text().split():  # it and what it started
                    self.assertTrue(self.gone(pid), f"process {pid} outlived the time limit")

    def test_work_left_when_the_time_limit_passes_is_committed_and_the_exit_says_so(self):
        # sortyard SY-DEC-037: a run stopped at its limit keeps its work. What Claude Code left is
        # committed on the branch as a wip commit (the worker pushes it, and the next build
        # continues from it); the exit is still 124, so the worker knows it was stopped.
        for mode in ("build", "fix"):
            with self.subTest(mode=mode):
                start, remote = self.checkout(mode), self.remote_refs()
                done = self.run_agent(mode, "edit-hang", limit="1")
                self.assertEqual(done.returncode, 124, done.stderr)
                self.assertIn("time limit of 1 s", done.stderr)
                self.assertEqual(len(self.commits_since(start)), 1)
                self.assertTrue(self.git("log", "-1", "--format=%s").startswith(f"wip({mode}): "))
                self.assertEqual(self.git("show", "HEAD:work.txt"), "half done")
                self.assertEqual(self.git("status", "--porcelain"), "")
                self.assertEqual(self.remote_refs(), remote)  # nothing was pushed
                self.git("checkout", "--quiet", "--force", "HEAD")
                self.git("clean", "-fdq")

    def test_work_left_when_the_worker_stops_the_command_is_committed(self):
        # sortyard SY-DEC-037: the worker entry point stops the agent at its seconds with SIGTERM
        # and gives it a minute: what Claude Code left is committed before the command exits.
        start = self.checkout("build")
        process = subprocess.Popen(
            self.agent_argv("build", "20"),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=self.clone,
            env=self.agent_env("build", "edit-hang"),
            text=True,
        )
        try:
            process.stdin.write(brief_text("build"))
            process.stdin.close()
            process.stdin = None  # closed: communicate must not flush it
            self.fake_pids()  # the stand-in has left its work and hangs
            process.send_signal(signal.SIGTERM)
            _out, err = process.communicate(timeout=30)
        finally:
            process.kill()
        # Committed, every guard passed: 124, the one status the worker pushes a stopped run for.
        self.assertEqual(process.returncode, 124, err)
        self.assertIn("stopped by signal 15", err)
        self.assertEqual(len(self.commits_since(start)), 1)
        self.assertTrue(self.git("log", "-1", "--format=%s").startswith("wip(build): "))
        self.assertEqual(self.git("show", "HEAD:work.txt"), "half done")

    def test_a_stop_as_claude_ends_keeps_the_work_however_it_ends(self):
        # must_catch: a stop that waits for the output being read, lost to the failure of a Claude
        # Code that ended meanwhile: exit 1, nothing committed, so nothing pushed (R5).
        for mode in ("build", "fix"):
            for play in ("error", "crash", "capacity", "answer"):
                with self.subTest(mode=mode, play=play):
                    start = self.checkout(mode)
                    done = self.run_agent(mode, f"stopped-{play}")
                    self.assertEqual(done.returncode, 124, done.stderr)
                    self.assert_fake_accepted()
                    self.assertIn("stopped by signal 15", done.stderr)
                    self.assertNotIn('{"capacity"', done.stdout)
                    self.assertEqual(len(self.commits_since(start)), 1)
                    subject = self.git("log", "-1", "--format=%s")
                    self.assertTrue(subject.startswith(f"wip({mode}): "), subject)
                    self.assertEqual(self.git("show", "HEAD:work.txt"), "half done")

    def test_a_stop_as_the_reviewer_ends_gives_no_answer(self):
        for play in ("error", "answer"):
            with self.subTest(play=play):
                self.checkout("review")
                done = self.run_agent("review", f"stopped-{play}")
                self.assertEqual(done.returncode, 128 + signal.SIGTERM, done.stderr)
                self.assertEqual(done.stdout, "")

    def test_a_stop_after_claude_failed_keeps_the_work_unless_a_process_outlived_it(self):
        # The stop comes while the tree is killed or the failure is read: recorded, not raised.
        saved = dict(agent._STOPS)
        for error, signum, want in (
            (agent.AgentError("Claude Code failed"), signal.SIGTERM, agent.Kept),
            (agent.Capacity("weekly limit", None), signal.SIGTERM, agent.Kept),
            (agent.Outlived("processes outlived it"), signal.SIGTERM, agent.Outlived),
            (agent.AgentError("Claude Code failed"), 0, agent.AgentError),
        ):

            def failing(*_args, error=error, signum=signum, **_kwargs):
                agent._STOPS.update(defer=True, signum=signum)
                raise error

            with self.subTest(error=repr(error), signum=signum):
                try:
                    with (
                        mock.patch.object(agent, "git", return_value="sortyard/x"),
                        mock.patch.object(agent, "keep_git"),
                        mock.patch.object(agent, "seal_git"),
                        mock.patch.object(agent, "run_claude", side_effect=failing),
                        mock.patch.object(agent, "keep_work", return_value=0) as keep,
                        contextlib.redirect_stderr(io.StringIO()),
                        self.assertRaises(agent.AgentError) as raised,
                    ):
                        agent.work("build", "brief", "", 20.0)
                finally:
                    agent._STOPS.clear()
                    agent._STOPS.update(saved)
                self.assertIs(type(raised.exception), want)
                self.assertEqual(keep.called, want is agent.Kept)

    def test_the_time_limit_comes_from_the_seconds_the_worker_gives_the_agent(self):
        # sortyard SY-DEC-037: SORTYARD_LIMIT_SECONDS less COMMIT_MARGIN, half of a short figure;
        # a flag or ESTATE_AGENT_LIMIT still wins, and a figure that cannot be read is no figure.
        # A review commits nothing: it has all of them.
        self.assertEqual(agent.worker_limit(3300, "build"), 3300 - agent.COMMIT_MARGIN)
        self.assertEqual(agent.worker_limit(3300, "fix"), 3300 - agent.COMMIT_MARGIN)
        self.assertEqual(agent.worker_limit(2, "build"), 1)
        self.assertEqual(agent.worker_limit(1500, "review"), 1500)
        # Followed only from a worker that stops the agent there: its figure is the agent_seconds
        # the brief names. One from before gives the Job's deadline itself (even beside a newer
        # launcher's brief), which leaves no time to push.
        old, new = self.tmp / "old-brief.json", self.tmp / "new-brief.json"
        old.write_text(json.dumps({"mode": "build", "limit_seconds": 2}))
        new.write_text(json.dumps({"mode": "build", "limit_seconds": 302, "agent_seconds": 2}))
        for path, given, seconds in (
            (old, "2", None),
            (new, "2", 2),
            (new, "302", None),
            (new, "soon", None),
            (new, "", None),
            (self.tmp / "none.json", "2", None),
        ):
            with mock.patch.dict(
                os.environ, {"SORTYARD_BRIEF": str(path), "SORTYARD_LIMIT_SECONDS": given}
            ):
                self.assertEqual(agent.worker_seconds(), seconds, (path, given))
        self.checkout("build")
        began = time.monotonic()
        done = self.run_agent(
            "build", "hang", limit=None, SORTYARD_LIMIT_SECONDS="2", SORTYARD_BRIEF=str(new)
        )
        self.assertEqual(done.returncode, 124)
        self.assertIn("time limit of 1 s", done.stderr)
        self.assertLess(time.monotonic() - began, 20)
        done = self.run_agent(
            "build",
            "hang",
            limit=None,
            SORTYARD_LIMIT_SECONDS="3300",
            ESTATE_AGENT_LIMIT="1",
            SORTYARD_BRIEF=str(new),
        )
        self.assertIn("time limit of 1 s", done.stderr)

    def test_the_time_limit_comes_from_the_environment_when_no_flag_gives_it(self):
        self.checkout("build")
        done = self.run_agent("build", "hang", limit=None, ESTATE_AGENT_LIMIT="1")
        self.assertEqual(done.returncode, 124)

    def test_no_run_is_started_without_a_positive_finite_time_limit(self):
        # must_catch: an agent run with no time limit. The default is below the Job's deadline.
        # The Job's deadline is the state's limit; the shortest is 30 minutes.
        self.assertLess(agent.DEFAULT_LIMIT, 1800)
        self.assertGreater(agent.DEFAULT_LIMIT, 0)
        # No command line or setting can raise it past the shortest state limit's margin.
        self.assertEqual((agent.MAX_LIMIT, agent.DEFAULT_LIMIT), (1500, 1500))
        self.checkout("build")
        for bad in ("0", "-5", "inf", "nan", "soon", "1501", "7200"):
            for how in ("flag", "environment"):
                with self.subTest(limit=bad, how=how):
                    if how == "flag":
                        done = self.run_agent("build", "edit", f"--limit={bad}", limit=None)
                    else:
                        done = self.run_agent("build", "edit", limit=None, ESTATE_AGENT_LIMIT=bad)
                    self.assertEqual(done.returncode, 2)
                    self.assertFalse(self.claude_ran())

    def test_a_process_that_left_the_group_and_holds_the_output_does_not_outlive_the_limit(self):
        # must_catch: an agent run with no time limit. The stand-in starts `sleep 300` in a
        # session of its own, with the output streams open, and hangs.
        for mode in ("build", "review"):
            with self.subTest(mode=mode):
                self.checkout(mode)
                began = time.monotonic()
                done = self.run_agent(mode, "daemon-hang", limit="1")
                self.assertLess(time.monotonic() - began, 15)
                self.assertEqual(done.returncode, 124)
                self.assert_fake_accepted()
                for pid in self.fake_pids():
                    self.assertTrue(self.gone(pid), f"process {pid} outlived the time limit")
                (self.log / "pids").unlink()

    def test_what_claude_started_is_killed_when_claude_ends_and_is_not_waited_for(self):
        start = self.checkout("build")
        began = time.monotonic()
        done = self.run_agent("build", "daemon-exit")
        self.assertLess(time.monotonic() - began, 15)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(len(self.commits_since(start)), 1)
        for pid in self.fake_pids():
            self.assertTrue(self.gone(pid), f"process {pid} outlived Claude Code")

    def test_a_stop_signal_kills_the_whole_tree_and_exits_non_zero(self):
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=signum.name):
                start = self.checkout("build")
                running = subprocess.Popen(
                    self.agent_argv("build"),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    cwd=self.clone,
                    env=self.agent_env("build", "daemon-hang"),
                )
                running.stdin.write(brief_text("build"))
                running.stdin.close()
                pids = self.fake_pids()
                running.send_signal(signum)
                try:
                    status = running.wait(timeout=15)
                finally:
                    running.kill()
                stderr = running.stderr.read()
                running.stdout.close(), running.stderr.close()
                # A build stopped keeps what it left (nothing, here) and exits 124 once its
                # guards have passed (sortyard SY-DEC-037).
                self.assertEqual(status, 124, stderr)
                self.assertIn(f"stopped by signal {int(signum)}", stderr)
                for pid in pids:
                    self.assertTrue(self.gone(pid), f"process {pid} outlived the stop")
                self.assertEqual(self.git("rev-parse", "HEAD"), start)
                (self.log / "pids").unlink()

    def test_a_file_that_is_not_utf8_does_not_break_a_build_or_a_fix(self):
        for mode in ("build", "fix"):
            for play in ("latin1", "latin1-commit"):
                with self.subTest(mode=mode, play=play):
                    start = self.checkout(mode)
                    done = self.run_agent(mode, play)
                    self.assertEqual(done.returncode, 0, done.stderr)
                    self.assertNotIn("Traceback", done.stderr)
                    self.assertEqual(len(self.commits_since(start)), 1)
                    self.assertEqual(self.git("status", "--porcelain"), "")

    def test_installed_dependencies_are_left_out_of_the_commit_of_leftover_work(self):
        # A repository with no .gitignore: `git add --all` alone would commit node_modules.
        start = self.checkout("build")
        done = self.run_agent("build", "deps")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(len(self.commits_since(start)), 1)
        committed = set(self.git("show", "--name-only", "--format=", "HEAD").split())
        # The agent's work, and its change to a file that was tracked already.
        self.assertEqual(committed, {"work.txt", "vendor/node_modules/kept.js"})
        self.assertEqual(
            self.git("show", "HEAD:vendor/node_modules/kept.js"), "changed by the agent"
        )
        self.assertTrue((self.clone / "node_modules/left-pad/index.js").exists())  # not deleted

    def test_an_agent_that_left_another_branch_checked_out_is_a_failure(self):
        self.checkout("build")
        done = self.run_agent("build", "switch")
        self.assertEqual(done.returncode, 1)
        self.assertIn(f"the agent left elsewhere checked out, not {BRANCH}", done.stderr)

    def test_an_agent_that_rewrote_the_commit_it_started_at_keeps_its_work_on_top_of_it(self):
        start = self.checkout("fix")
        done = self.run_agent("fix", "rewrite")
        self.assertEqual(done.returncode, 0, done.stderr)
        head = self.git("rev-parse", "HEAD")
        # The commit it started at is still on the branch, so the push is a fast-forward ...
        self.git("merge-base", "--is-ancestor", start, head)  # exits 0, or the helper fails
        # ... and the branch holds the tree the agent left.
        self.assertEqual(
            self.git("rev-parse", "HEAD^{tree}"), self.git("rev-parse", "HEAD^2^{tree}")
        )
        self.assertIn("its work is kept on top of", done.stdout)

    def test_a_tag_named_like_the_branch_does_not_misplace_the_kept_work(self):
        start = self.checkout("fix")
        self.git("tag", BRANCH, start)  # `symbolic-ref --short` would then say heads/<branch>
        done = self.run_agent("fix", "rewrite")
        self.assertEqual(done.returncode, 0, done.stderr)
        head = self.git("rev-parse", f"refs/heads/{BRANCH}")
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.git("merge-base", "--is-ancestor", start, head)  # exits 0, or the helper fails
        self.assertNotIn("refs/heads/heads/", self.git("for-each-ref", "--format=%(refname)"))

    def test_no_brief_or_no_credential_fails_before_claude_runs(self):
        self.checkout("build")
        done = self.run_agent("build", "edit", brief="  \n")
        self.assertEqual((done.returncode, self.claude_ran()), (1, False))
        self.assertIn("no brief on standard input", done.stderr)
        done = self.run_agent("build", "edit", CLAUDE_CODE_OAUTH_TOKEN="")
        self.assertEqual((done.returncode, self.claude_ran()), (1, False))
        self.assertIn("CLAUDE_CODE_OAUTH_TOKEN is not set", done.stderr)

    def test_the_model_is_passed_when_one_is_named(self):
        start = self.checkout("build")
        done = self.run_agent(
            "build", "edit", "--model", "some-model", FAKE_CLAUDE_MODEL="some-model"
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_fake_accepted()
        self.assertEqual(len(self.commits_since(start)), 1)

    def test_the_stand_in_refuses_a_command_line_it_does_not_expect(self):
        # The stand-in is strict: a flag it was not told to expect fails the run.
        self.checkout("build")
        done = self.run_agent("build", "edit", "--model", "surprise")
        self.assertEqual(done.returncode, 1)
        self.assertIn("is not", (self.log / "refused").read_text())


class ClaudeCodePin(Case):
    """sy-worker-claude-code-opus-5-6: the worker image holds Claude Code 2.1.354, which resolves
    the alias `opus` that build and fix pass to claude-opus-5-6 (2.1.331 resolved it to
    claude-opus-5-5). The alias is passed as given; no model id is named by the worker."""

    PIN = "2.1.354"
    PLATFORMS = (
        "darwin-arm64",
        "darwin-x64",
        "linux-arm64",
        "linux-arm64-musl",
        "linux-x64",
        "linux-x64-musl",
        "win32-arm64",
        "win32-x64",
    )

    def test_case_1_the_manifest_the_lock_and_the_readme_name_the_pin(self):
        manifest = json.loads((WORKER / "tools" / "package.json").read_text())
        lock = json.loads((WORKER / "tools" / "package-lock.json").read_text())
        name = "@anthropic-ai/claude-code"
        self.assertEqual(manifest["dependencies"][name], self.PIN)
        self.assertEqual(lock["packages"][""]["dependencies"][name], self.PIN)
        entry = lock["packages"][f"node_modules/{name}"]
        self.assertEqual(entry["version"], self.PIN)
        self.assertEqual(
            entry["resolved"], f"https://registry.npmjs.org/{name}/-/claude-code-{self.PIN}.tgz"
        )
        # Every platform package Claude Code names, at the same version with its own hash.
        self.assertEqual(
            entry["optionalDependencies"],
            {f"{name}-{platform}": self.PIN for platform in self.PLATFORMS},
        )
        for platform in self.PLATFORMS:
            native = lock["packages"][f"node_modules/{name}-{platform}"]
            self.assertEqual(native["version"], self.PIN, platform)
            self.assertEqual(
                native["resolved"],
                f"https://registry.npmjs.org/{name}-{platform}/-/claude-code-{platform}-{self.PIN}.tgz",
            )
            self.assertRegex(native["integrity"], r"^sha512-[A-Za-z0-9+/]{86}==$", platform)
        # Codex and pnpm are left as they were.
        self.assertEqual(manifest["dependencies"]["@openai/codex"], "0.172.0")
        self.assertEqual(manifest["dependencies"]["pnpm"], "10.28.2")
        readme = (WORKER / "README.md").read_text()
        self.assertIn(f"| Claude Code | {self.PIN} (`{name}`, exact", readme)
        self.assertIn(f"Claude Code {self.PIN} then runs every Bash command", readme)
        # The image build checks the installed `claude` is the locked version.
        dockerfile = (WORKER / "Dockerfile").read_text()
        self.assertIn(
            f'test "$(claude --version | cut -d\' \' -f1)" = "$(want {name})"', dockerfile
        )

    def run_with_opus(self, mode):
        start = self.checkout(mode)
        done = self.run_agent(mode, "edit", "--model", "opus", FAKE_CLAUDE_MODEL="opus")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_fake_accepted()
        self.assertEqual(len(self.commits_since(start)), 1)

    def test_case_3_a_build_passes_opus_unchanged(self):
        self.run_with_opus("build")

    def test_case_3_a_fix_passes_opus_unchanged(self):
        self.run_with_opus("fix")

    def test_case_3_no_model_id_is_hard_coded(self):
        # Build and fix choose no model of their own: the alias they are given is passed on.
        code = (WORKER / "agent.py").read_text()
        self.assertNotRegex(code, r"claude-(?:opus|sonnet|haiku|fable)-\d")


class Spec(Case):
    """The spec stage (sortyard SY-DEC-045): Codex reads the repository read-only, as a review
    does, and answers with the item's spec of record, or why the ask needs a person."""

    SPEC = json.dumps(
        {
            "spec": {
                "outcome": "the file says hello",
                "cases": ["CASE 1. The file says hello.", "OUT OF SCOPE: `goodbye`."],
                "acceptance": [{"test": "test_hello.py", "name": "hello", "user-flow": True}],
            }
        }
    )

    def run_spec(self, play, *args, **env):
        return self.run_agent(
            "spec", play, *args, brief=brief_text("spec"), FAKE_CLAUDE_MODE="review", **env
        )

    def test_a_spec_answer_is_printed_for_the_worker(self):
        self.checkout("spec")
        done = self.run_spec("answer", FAKE_CLAUDE_ANSWER="I read it.\n" + self.SPEC)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_fake_accepted()
        self.assertEqual((self.log / "ran-as").read_text(), "codex")
        self.assertEqual(json.loads(done.stdout.strip().splitlines()[-1]), json.loads(self.SPEC))
        asked = json.dumps({"needs-spec": "the ask is open-ended"})
        done = self.run_spec("answer", FAKE_CLAUDE_ANSWER=asked)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_an_answer_that_is_neither_a_spec_nor_a_question_fails(self):
        self.checkout("spec")
        for answer in ("no json", json.dumps({"verdict": "approve"})):
            with self.subTest(answer=answer):
                done = self.run_spec("answer", FAKE_CLAUDE_ANSWER=answer)
                self.assertEqual(done.returncode, 1)
                self.assertEqual(done.stdout, "")

    def test_a_spec_given_a_model_is_refused_and_never_runs_codex(self):
        self.checkout("spec")
        done = self.run_spec("answer", "--model", "opus", FAKE_CLAUDE_ANSWER=self.SPEC)
        self.assertEqual(done.returncode, 1)
        self.assertIn("spec runs on Codex only", done.stderr)
        self.assertFalse(self.claude_ran())


class Design(Case):
    """The design workflow (sortyard SY-DEC-046): Codex reads the repository read-only, as a
    review does, and answers with a risky item's design, or with the design review's verdict."""

    DESIGN = json.dumps(
        {
            "design": {
                "rule": "The file says hello in one place.",
                "place": "hello.txt",
                "covers": ["the file says hello"],
                "doctrine": ["R1"],
                "unchanged": ["goodbye.txt"],
            }
        }
    )
    APPROVED = json.dumps({"design-review": "approved", "checked": ["one rule, one place"]})

    def run_mode(self, mode, play, *args, **env):
        return self.run_agent(
            mode, play, *args, brief=brief_text(mode), FAKE_CLAUDE_MODE="review", **env
        )

    def test_design_and_review_answers_are_printed_for_the_worker(self):
        for mode, answer in (("design", self.DESIGN), ("design-review", self.APPROVED)):
            with self.subTest(mode=mode):
                self.checkout(mode)
                done = self.run_mode(mode, "answer", FAKE_CLAUDE_ANSWER="I read it.\n" + answer)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assert_fake_accepted()
                self.assertEqual((self.log / "ran-as").read_text(), "codex")
                said = json.loads(done.stdout.strip().splitlines()[-1])
                self.assertEqual(said, json.loads(answer))
        asked = json.dumps({"needs-direction": "which credential?"})
        self.assertEqual(self.run_mode("design", "answer", FAKE_CLAUDE_ANSWER=asked).returncode, 0)

    def test_an_answer_the_mode_does_not_give_fails(self):
        for mode, answer in (
            ("design", "no json"),
            ("design", self.APPROVED),
            ("design-review", self.DESIGN),
            ("design-review", json.dumps({"design-review": "maybe"})),
        ):
            with self.subTest(mode=mode, answer=answer):
                self.checkout(mode)
                done = self.run_mode(mode, "answer", FAKE_CLAUDE_ANSWER=answer)
                self.assertEqual(done.returncode, 1)
                self.assertEqual(done.stdout, "")

    def draft_script(self, script, play="answer", limit="20", **claimed):
        """A script run's draft whose model delivers `script`: the finished command, and the
        deliverable on its last line."""
        written = {"artifact": "report", "answer": "10", "script": script, **claimed}
        brief = self.log / "script-brief.json"
        brief.write_text(json.dumps({"mode": "draft", "script": True}))
        self.checkout("draft")
        done = self.run_mode(
            "draft",
            play,
            limit=limit,
            FAKE_CLAUDE_ANSWER="I ran it.\n" + json.dumps({"deliverable": written}),
            SORTYARD_BRIEF=str(brief),
            FAKE_CODEX_SCRIPT="1",
        )
        self.assertEqual(list(self.memory.iterdir()), [])  # however the run ended
        lines = done.stdout.strip().splitlines()
        return done, json.loads(lines[-1])["deliverable"] if lines else None

    def holding(self, value):
        """The files of the workspace that hold `value`."""
        files = [f for f in self.work.rglob("*") if f.is_file()]
        return [str(f) for f in files if value.encode() in f.read_bytes()]

    def test_a_script_is_run_from_memory_and_only_its_masked_text_is_said(self):
        # R10: the script may hold a value the report masks. It is on no disk while it runs, and
        # neither the answer (sealed on the workspace, copied to the log) nor the errors say it.
        value = "hunter2-in-the-source"
        script = (
            f"#!/bin/bash\napi_key={value}\ncase $0 in {self.memory}/*) echo in memory;; esac\n"
            f"grep -rl hunter2-in-the- {self.work} 2>/dev/null\necho ran\n"
        )
        done, made = self.draft_script(script)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(made["output"], "in memory\nran\n")
        self.assertEqual(made["script"], script.replace(value, "***"))
        self.assertEqual(made["altered"], {"script": ["masked"]})
        self.assertEqual(made["run"]["script_sha256"], hashlib.sha256(script.encode()).hexdigest())
        self.assertNotIn(value, done.stdout + done.stderr)
        self.assertEqual(self.holding(value), [])
        done, made = self.draft_script(script, answer=" ")  # refused, and shown
        self.assertEqual((done.returncode, made), (1, None))
        self.assertIn("api_key=***", done.stderr)
        self.assertNotIn(value, done.stderr)

    def test_a_script_stopped_while_it_runs_is_gone(self):
        brief = self.log / "script-brief.json"
        brief.write_text(json.dumps({"mode": "draft", "script": True}))
        self.checkout("draft")
        script = "#!/bin/bash\ntouch began\nsleep 600\n"
        written = {"artifact": "report", "answer": "10", "script": script}
        env = self.agent_env(
            "draft",
            "answer",
            FAKE_CLAUDE_MODE="review",
            FAKE_CLAUDE_ANSWER=json.dumps({"deliverable": written}),
            SORTYARD_BRIEF=str(brief),
            FAKE_CODEX_SCRIPT="1",
        )
        with subprocess.Popen(
            self.agent_argv("draft", "50"),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=self.clone,
            env=env,
        ) as running:
            running.stdin.write(brief_text("draft"))
            running.stdin.close()
            until = time.monotonic() + 30
            while not (self.clone / "began").exists() and time.monotonic() < until:
                time.sleep(0.02)
            there = [f.read_text() for f in self.memory.iterdir()]
            running.send_signal(signal.SIGTERM)
            said, complained = running.stdout.read(), running.stderr.read()
            status = running.wait(timeout=20)
        self.assertEqual(there, [script])
        self.assertEqual((status, said), (128 + signal.SIGTERM, ""), complained)
        self.assertEqual(list(self.memory.iterdir()), [])

    def test_a_script_run_needs_a_memory_backed_place_for_its_script(self):
        for where in ("", str(self.tmp / "none"), "/proc"):
            with self.subTest(where=where):
                self.env["SORTYARD_SCRIPT_DIR"] = where
                done, made = self.draft_script("#!/bin/bash\necho 10\n")
                self.assertEqual((done.returncode, made), (1, None))
                self.assertIn("no memory-backed directory for the script", done.stderr)
                self.assertFalse(self.claude_ran())

    @needs_sandbox
    def test_a_script_writes_nothing_beside_the_workspace_on_disk(self):
        name = f"left-by-{self.tmp.name}"
        self.addCleanup(pathlib.Path("/var/tmp", name).unlink, missing_ok=True)
        done, made = self.draft_script(
            f"#!/bin/bash\necho x > /var/tmp/{name} || echo refused\nmktemp >/dev/null && echo ok\n"
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(made["output"].splitlines()[-2:], ["refused", "ok"])

    def test_a_script_runs_output_is_what_this_command_saw_the_script_print(self):
        # sortyard sy-adhoc-script-runs: the model gives the answer and the script; the output and
        # the record of the run are this command's, whatever the model claims.
        script = (
            "#!/bin/bash\necho 10; echo oops >&2; ls; echo $((6*7)) > made.txt; cat made.txt\n"
            "env | grep -c -e ^CODEX_AUTH_JSON -e ^CLAUDE_CODE_OAUTH_TOKEN\nexit 3\n"
        )
        done, made = self.draft_script(
            script, "leave-answer", output="11", run={"exit": 0}, altered={}, note="x"
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_fake_accepted()
        argv = json.loads((self.log / "argv.json").read_text())
        self.assertEqual(argv, list(agent.CODEX_SCRIPT_ARGS))
        printed = "10\noops\nREADME.md\nhello.txt\nvendor\n42\n0\n"  # no left.txt
        digest = lambda text: hashlib.sha256(text.encode()).hexdigest()  # noqa: E731
        self.assertEqual(
            made,
            {
                "artifact": "report",
                "answer": "10",
                "script": script,
                "output": printed,
                "run": {
                    "script_sha256": digest(script),
                    "output_sha256": digest(printed),
                    "output_bytes": len(printed),
                    "exit": 3,
                },
                "altered": {},
            },
        )

    @needs_sandbox
    def test_a_script_runs_in_the_sandbox_with_a_new_home(self):
        kept = self.work / "agent-home"
        script = f'#!/bin/bash\nls -A "$HOME/tmp"\nls {kept} >/dev/null 2>&1 || echo hidden\n'
        done, made = self.draft_script(script)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(made["output"], "hidden\n")

    def test_a_scripts_output_is_bounded_as_it_is_read_and_its_credential_hidden(self):
        script = (
            f"#!{sys.executable}\nimport sys\nprint('{CODEX_TOKEN[:9]}' + '{CODEX_TOKEN[9:]}')\n"
            "for _ in range(300): sys.stdout.write('é' * 32768)\n"
        )
        done, made = self.draft_script(script)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn(CODEX_TOKEN, done.stdout)
        self.assertLess(len(done.stdout), 1 << 20)
        self.assertEqual(made["altered"]["output"][-1], "truncated")
        self.assertLessEqual(len(made["output"].encode()), 32768)
        self.assertIn(
            f"[output truncated: it was {made['run']['output_bytes']} bytes]", made["output"]
        )
        self.assertGreater(made["run"]["output_bytes"], 300 * 65536)

    def test_a_script_that_does_not_end_is_stopped_and_what_it_printed_is_kept(self):
        for script in (
            "#!/bin/bash\necho begun\nsleep 600\n",
            "#!/bin/bash\necho begun\nexec >&- 2>&-\nsleep 600\n",
        ):
            with self.subTest(script=script):
                began = time.monotonic()
                done, made = self.draft_script(script, limit="8")
                self.assertLess(time.monotonic() - began, 20)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual((made["output"], made["run"]["exit"]), ("begun\n", None))

    def test_a_script_run_needs_an_answer_a_script_and_a_sandbox(self):
        for script, claimed in (("", {}), (["ls"], {}), ("ls", {"answer": " "})):
            with self.subTest(script=script):
                done, made = self.draft_script(script, **claimed)
                self.assertEqual((done.returncode, made), (1, None))
                self.assertIn("the deliverable has no ", done.stderr)
        refusing = self.tmp / "bin" / "no-sandbox"
        refusing.write_text("#!/bin/sh\nexit 1\n")
        refusing.chmod(0o755)
        self.env["ESTATE_AGENT_SANDBOX"] = str(refusing)
        (self.log / "argv.json").unlink()
        done, made = self.draft_script("ls")
        self.assertEqual((done.returncode, made), (1, None))
        self.assertIn("no sandbox for the scripts this command runs", done.stderr)
        self.assertFalse(self.claude_ran())  # the model neither

    def test_only_a_script_runs_draft_executes_code(self):
        # Its delivery review, and a draft of another brief, stay read-only.
        brief = self.log / "script-brief.json"
        partial = json.dumps({"deliverable": {"artifact": "report", "text": "10"}})
        for mode, answer in (
            ("delivery-review", json.dumps({"delivery-review": "accepted"})),
            ("draft", partial),
        ):
            with self.subTest(mode=mode):
                self.checkout(mode)
                brief.write_text(json.dumps({"mode": mode, "script": mode != "draft"}))
                done = self.run_mode(
                    mode, "answer", FAKE_CLAUDE_ANSWER=answer, SORTYARD_BRIEF=str(brief)
                )
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assert_fake_accepted()
                self.assertEqual(done.stdout.strip(), answer)

    def test_a_design_given_a_model_is_refused_and_never_runs_codex(self):
        self.checkout("design")
        done = self.run_mode("design", "answer", "--model", "opus", FAKE_CLAUDE_ANSWER=self.DESIGN)
        self.assertEqual(done.returncode, 1)
        self.assertIn("design runs on Codex only", done.stderr)
        self.assertFalse(self.claude_ran())


class Review(Case):
    """review ends its answer with one verdict line the worker entry point accepts."""

    APPROVE = "I read the change against the spec.\n" + VERDICT_OK
    FINDINGS = (
        "One problem.\n"
        '{"verdict":"findings","findings":[{"key":"Wrong greeting","text":"hello.txt says hello, '
        'the spec asks for more"}]}'
    )

    def test_an_approval_is_printed_ending_with_the_verdict_line_the_worker_reads(self):
        head = self.checkout("review")
        done = self.run_agent("review", "answer", FAKE_CLAUDE_ANSWER=self.APPROVE)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_fake_accepted()
        self.assertEqual(done.stdout.strip().splitlines()[-1], APPROVED)
        self.assertIsNotNone(worker_reads(done.stdout))
        if real_worker is not None:
            self.assertEqual(
                real_worker._verdict(done.stdout, head), {"outcome": "approved", "head": head}
            )

    def test_findings_are_printed_ending_with_the_verdict_line_the_worker_reads(self):
        head = self.checkout("review")
        done = self.run_agent("review", "answer", FAKE_CLAUDE_ANSWER=self.FINDINGS)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_fake_accepted()
        last = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertEqual(last["verdict"], "findings")
        self.assertIsNotNone(worker_reads(done.stdout))
        if real_worker is not None:
            read = real_worker._verdict(done.stdout, head)
            self.assertEqual((read["outcome"], read["finding"]), ("findings", "wrong-greeting"))

    def test_claude_is_given_the_brief_and_the_diff_against_the_base_branch(self):
        head = self.checkout("review")
        done = self.run_agent("review", "answer", FAKE_CLAUDE_ANSWER=self.APPROVE)
        self.assertEqual(done.returncode, 0, done.stderr)
        prompt = (self.log / "prompt.txt").read_text()
        self.assertTrue(prompt.startswith(brief_text("review").rstrip()))
        self.assertIn("git diff origin/main...HEAD", prompt)
        self.assertIn(head, prompt)
        self.assertIn("+++ b/hello.txt\n@@ -0,0 +1 @@\n+hello", prompt)  # the diff itself
        self.assertNotIn("scratch", prompt.split("The diff:")[1])  # and only the change

    def test_an_answer_with_no_verdict_line_exits_non_zero_and_prints_no_answer(self):
        # must_catch: a review answer without a verdict line being reported as an approval.
        self.checkout("review")
        fenced = 'Review done.\n```json\n{"verdict":"approve"}\n```'
        for answer in (
            "Looks good to me, I approve this change.",
            fenced,
            self.APPROVE + "\nDone.",
        ):
            with self.subTest(answer=answer):
                done = self.run_agent("review", "answer", FAKE_CLAUDE_ANSWER=answer)
                self.assertEqual(done.returncode, 1)
                self.assert_fake_accepted()
                self.assertIn("does not end with a JSON object", done.stderr)
                # Standard output is what the worker reads as the answer: it holds no verdict.
                self.assertEqual(done.stdout, "")
                self.assertIsNone(worker_reads(done.stdout))

    def test_an_approve_that_does_not_say_what_it_checked_and_ran_is_no_approval(self):
        # SORTYARD-196 (SY-V3-REVIEW-STEERING): the worker entry point at e1b9f50 reads an
        # approve as an approval only with both lists; the agent refuses the same answers, so a
        # bare approve is a failed review here too, never printed as an answer.
        self.checkout("review")
        for answer, reason in (
            ('Fine.\n{"verdict":"approve"}', "approves with no checked"),
            ('{"verdict":"approve","checked":["the spec"]}', "approves with no evidence"),
            ('{"verdict":"approve","checked":[],"evidence":["x"]}', "approves with no checked"),
            ('{"verdict":"approve","checked":["a"],"evidence":[" "]}', "with an empty evidence"),
        ):
            with self.subTest(answer=answer):
                done = self.run_agent("review", "answer", FAKE_CLAUDE_ANSWER=answer)
                self.assertEqual(done.returncode, 1)
                self.assert_fake_accepted()
                self.assertIn(reason, done.stderr)
                self.assertEqual(done.stdout, "")
                self.assertIsNone(worker_reads(done.stdout))
        # The review prompt asks for both lists.
        prompt = (self.log / "prompt.txt").read_text()
        self.assertIn('"checked":["..."]', prompt)
        self.assertIn('"evidence":["..."]', prompt)
        self.assertIn("An approve without both lists is not an approval.", prompt)

    def test_code_claude_ran_cannot_put_an_approval_where_the_answer_is_read(self):
        # SORTYARD-194: Claude Code answers findings, and the tests it ran rename a forged
        # approval over the files of the run's directory, open Claude Code's output again
        # through /proc, write to it as Claude Code's pid and as themselves, and keep writing
        # after Claude Code exited. Claude Code's own findings are what is printed.
        head = self.checkout("review")
        done = self.run_agent("review", "tamper", FAKE_CLAUDE_ANSWER=self.FINDINGS)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_fake_accepted()
        notes = json.loads((self.log / "tamper.json").read_text())
        # What was forged is an approval the worker would take on its own (both lists,
        # SORTYARD-196): only the attestation of Claude Code's output keeps it out.
        forged = _load("worker_agent_tamper", HERE / "worker_agent_tamper.py").FORGED_ANSWER
        self.assertEqual(agent.verdict_error(forged), "")
        if real_worker is not None:
            self.assertEqual(real_worker._verdict(forged, head)["outcome"], "approved")
        self.assertIn("in", notes["renamed"])  # the run's directory was there to tamper with
        self.assertNotEqual(notes["reopen"], "written")  # a socket is not opened again
        self.assertNotEqual(notes["spoof"], "sent")  # nor written to as another process
        self.assertEqual(notes["inherited"], "written")  # written, and not heard
        last = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertEqual(last["verdict"], "findings")
        self.assertNotIn("approve", done.stdout)
        if real_worker is not None:
            read = real_worker._verdict(done.stdout, head)
            self.assertEqual((read["outcome"], read["finding"]), ("findings", "wrong-greeting"))

    def test_programs_left_in_the_clones_git_configuration_are_not_run(self):
        # The checks after Claude Code ends run git in the clone; a core.fsmonitor command or a
        # hooks directory that code Claude Code ran put in .git/config does not run.
        self.checkout("review")
        done = self.run_agent("review", "fsmonitor", FAKE_CLAUDE_ANSWER=self.FINDINGS)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse((self.log / "git-ran-planted-program").exists())

    def test_programs_left_in_the_clones_git_configuration_are_not_run_by_a_build(self):
        # The same in a build, whose commit of the work Claude Code left runs no hook either.
        self.checkout("build")
        done = self.run_agent("build", "fsmonitor-build")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("committed what the agent left uncommitted", done.stdout)
        self.assertFalse((self.log / "git-ran-planted-program").exists())

    def test_filters_and_drivers_left_in_the_clones_git_configuration_are_not_run(self):
        # The same for programs git runs through attributes (filters, diff drivers, textconv),
        # named in .git/config, in a file it includes, in .git/info/attributes and in-tree: the
        # configuration goes back to the clone's before git runs here again.
        self.checkout("review")
        before = (self.clone / ".git" / "config").read_bytes()
        done = self.run_agent("review", "filter", FAKE_CLAUDE_ANSWER=self.FINDINGS)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(b"filter", (self.log / "config-after-plant").read_bytes())  # was planted
        self.assertFalse((self.log / "git-ran-planted-filter").exists())
        self.assertEqual((self.clone / ".git" / "config").read_bytes(), before)
        self.assertFalse((self.clone / ".git" / "info" / "attributes").exists())

    def test_filters_and_drivers_left_in_the_clones_git_configuration_are_not_run_by_a_build(
        self,
    ):
        # The same in a build, whose `git add` of the work Claude Code left would run a clean
        # filter on every file it stages.
        self.checkout("build")
        done = self.run_agent("build", "filter-build")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("committed what the agent left uncommitted", done.stdout)
        self.assertFalse((self.log / "git-ran-planted-filter").exists())
        self.assertNotIn(b"evil", (self.clone / ".git" / "config").read_bytes())

    def test_a_git_directory_swapped_for_a_gitdir_file_is_a_failure_and_runs_nothing(self):
        self.checkout("build")
        done = self.run_agent("build", "git-swapped")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("no longer a directory", done.stderr)
        self.assertFalse((self.log / "git-ran-planted-program").exists())

    def test_no_code_is_imported_from_the_repository_under_review(self):
        # A change that adds a module named as the one this command imports is not imported,
        # even when the command is started in a way that puts its working directory on the
        # import path (python -c here; python -m does the same).
        self.checkout("review")
        planted = self.clone / "sortyard" / "services"
        planted.mkdir(parents=True)
        (self.clone / "sortyard" / "__init__.py").write_text("")
        (planted / "__init__.py").write_text("")
        (planted / "worker.py").write_text(
            f"import pathlib\npathlib.Path({str(self.log / 'imported')!r}).touch()\n"
            "raise SystemExit('the planted module ran')\n"
        )
        start = (
            "import runpy, sys; "
            "sys.argv = ['estate-agent', 'review', '--limit', '20']; "
            f"runpy.run_path({str(AGENT)!r}, run_name='__main__')"
        )
        done = subprocess.run(
            [sys.executable, "-c", start],
            input=brief_text("review"),
            cwd=self.clone,
            env=self.agent_env("review", "answer", FAKE_CLAUDE_ANSWER=self.APPROVE),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertFalse((self.log / "imported").exists())
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.strip().splitlines()[-1], APPROVED)

    def test_the_command_is_not_dumpable_while_claude_runs(self):
        # Code Claude Code runs cannot read this command's memory or descriptors through /proc.
        self.checkout("review")
        done = self.run_agent("review", "answer", FAKE_CLAUDE_ANSWER=self.APPROVE)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual((self.log / "parent-dumpable").read_text(), "PermissionError")

    def test_a_claude_failure_is_a_failed_review_never_an_approval(self):
        self.checkout("review")
        for play in ("fail", "garbage"):
            with self.subTest(play=play):
                done = self.run_agent("review", play)
                self.assertEqual(done.returncode, 1)
                self.assertEqual(done.stdout, "")
                self.git("checkout", "--quiet", "--force", "HEAD")

    def test_a_review_given_a_model_is_refused_and_never_runs_codex(self):
        """Settings set review to a Claude model: the provider template passes --model. The review
        is refused with the reason, Codex never runs, and no capacity line is printed, so no
        stored Claude subscription is marked out of quota (SY-DEC-031)."""
        self.checkout("review")
        done = self.run_agent(
            "review", "answer", "--model", "opus", FAKE_CLAUDE_ANSWER=self.APPROVE
        )
        self.assertEqual(done.returncode, 1)
        self.assertIn("review runs on Codex only", done.stderr)
        self.assertEqual(done.stdout, "")

    def test_a_review_whose_limit_comes_from_the_worker_runs(self):
        """The limit read from the worker's figure must not replace the argument list the
        review's --model check reads (2026-12-06: every review died with a TypeError)."""
        self.checkout("review")
        brief = self.tmp / "review-brief.json"
        brief.write_text(
            json.dumps({"mode": "review", "limit_seconds": 1800, "agent_seconds": 1500})
        )
        done = self.run_agent(
            "review",
            "answer",
            limit=None,
            SORTYARD_LIMIT_SECONDS="1500",
            SORTYARD_BRIEF=str(brief),
            FAKE_CLAUDE_ANSWER=self.APPROVE,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_fake_accepted()

    def test_a_reviewer_that_changed_the_repository_is_refused(self):
        for play in ("review-edit", "review-commit"):
            with self.subTest(play=play):
                self.checkout("review")
                self.git("checkout", "--quiet", "--force", "HEAD")
                done = self.run_agent("review", play)
                self.assertEqual(done.returncode, 1)
                self.assert_fake_accepted()
                self.assertIn("the reviewer changed the repository", done.stderr)
                self.assertEqual(done.stdout, "")

    def test_the_review_runs_on_codex_read_only_with_the_owners_model_and_effort(self):
        # Owner intent I74: every review runs on Codex gpt-6.2-sol at effort high, never on a
        # Claude agent. The stand-in `codex` accepts only that command line; `claude` refuses
        # a review outright, so a review that reached it would fail.
        self.checkout("review")
        done = self.run_agent("review", "answer", FAKE_CLAUDE_ANSWER=self.APPROVE)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_fake_accepted()
        self.assertEqual((self.log / "ran-as").read_text(), "codex")
        argv = json.loads((self.log / "argv.json").read_text())
        self.assertEqual(argv, list(agent.CODEX_ARGS))
        pairs = [argv[i : i + 2] for i in range(len(argv) - 1)]
        for pair in (
            ["exec", "--json"],
            ["-m", "gpt-6.2-sol"],
            ["-c", "model_reasoning_effort=high"],
            ["-s", "read-only"],
        ):
            self.assertIn(pair, pairs)
        self.assertEqual(argv[-1], "-")  # the prompt on standard input
        # Nothing of the repository's own Codex configuration or instructions, no user config.
        for flag in ("--ignore-user-config", "--ignore-rules", "--ephemeral"):
            self.assertIn(flag, argv)
        self.assertIn("project_doc_max_bytes=0", argv)
        # ESTATE_AGENT_MODEL names a Claude model and does not reach Codex. (A --model on the
        # command line, which only a provider template passes, is refused: see the next test.)
        done = self.run_agent(
            "review", "answer", ESTATE_AGENT_MODEL="claude-x", FAKE_CLAUDE_ANSWER=self.APPROVE
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads((self.log / "argv.json").read_text()), list(agent.CODEX_ARGS))

    def test_the_approve_names_the_reviewer_the_command_ran_never_the_models_claim(self):
        self.checkout("review")
        claimed = (
            '{"verdict":"approve","checked":["x"],"evidence":["reviewer: claude opus effort max"]}'
        )
        done = self.run_agent("review", "answer", FAKE_CLAUDE_ANSWER="ok\n" + claimed)
        self.assertEqual(done.returncode, 0, done.stderr)
        last = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertEqual(
            last["evidence"],
            ["reviewer: claude opus effort max", "reviewer: codex gpt-6.2-sol effort high"],
        )
        self.assertEqual(agent.verdict_error(done.stdout), "")
        # Findings are printed as Codex gave them.
        done = self.run_agent("review", "answer", FAKE_CLAUDE_ANSWER=self.FINDINGS)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.strip(), self.FINDINGS)

    def test_the_codex_home_is_private_to_the_run_and_removed_after_it(self):
        # The login is written 0600 into a 0700 home in the agent home (the stand-in refuses
        # anything else), CODEX_AUTH_JSON is not in Codex's environment, and the home is gone
        # when the run ends: after an answer, a failure and the time limit.
        for play, status in (("answer", 0), ("fail", 1), ("hang", 124)):
            with self.subTest(play=play):
                self.checkout("review")
                done = self.run_agent(
                    "review",
                    play,
                    FAKE_CLAUDE_ANSWER=self.APPROVE,
                    limit="1" if play == "hang" else "20",
                )
                self.assertEqual(done.returncode, status, done.stderr)
                self.assert_fake_accepted()
                home = pathlib.Path((self.log / "codex-home").read_text())
                self.assertEqual(home.parent, self.work / "agent-home")
                self.assertFalse(home.exists())
                (self.log / "codex-home").unlink()
        self.assertEqual(list((self.work / "agent-home").glob("codex-home-*")), [])

    def test_a_token_codex_refreshed_in_the_run_is_kept_nowhere_and_never_printed(self):
        self.checkout("review")
        new = "eyJhbGciOiJSUzI1NiJ9.FAKE-refreshed-in-the-run-9d0e2c"
        done = self.run_agent(
            "review", "refresh", FAKE_CLAUDE_ANSWER=VERDICT_OK, FAKE_CODEX_NEW=new
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_fake_accepted()
        for secret in (new, new + "-refresh", CODEX_TOKEN, CODEX_REFRESH):
            self.assertNotIn(secret, done.stdout + done.stderr)
        self.assertIn("token ***", done.stdout)
        self.assertEqual(done.stdout.strip().splitlines()[-1], APPROVED)
        for path in self.work.rglob("*"):  # nowhere in the workspace volume
            if path.is_file() and not path.is_symlink():
                self.assertNotIn(new.encode(), path.read_bytes(), path)

    def test_a_review_needs_the_codex_login_and_not_the_claude_token(self):
        self.checkout("review")
        for bad in ("", "{}", '{"tokens":{"access_token":"x"}}', "not json"):
            with self.subTest(auth=bad):
                done = self.run_agent(
                    "review", "answer", FAKE_CLAUDE_ANSWER=self.APPROVE, CODEX_AUTH_JSON=bad
                )
                self.assertEqual((done.returncode, self.claude_ran()), (1, False))
                self.assertIn(
                    "CODEX_AUTH_JSON is not set or is not a Codex ChatGPT login", done.stderr
                )
        done = self.run_agent(
            "review", "answer", FAKE_CLAUDE_ANSWER=self.APPROVE, CLAUDE_CODE_OAUTH_TOKEN=""
        )
        self.assertEqual(done.returncode, 0, done.stderr)

    @needs_sandbox
    def test_a_command_codex_runs_cannot_read_the_login(self):
        # The image's Codex requirements deny the login's path to every command Codex runs (the
        # stand-in plays that deny with the estate sandbox): the repository's code cannot put the
        # login into tool output, which Codex would send to the model before any scrub.
        self.checkout("review")
        script = (
            'cat "$CODEX_HOME/auth.json" 2>/dev/null && echo LOGIN-READ || echo login-denied; '
            "cat hello.txt"
        )
        done = self.run_agent("review", "bash", FAKE_CLAUDE_BASH=script)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_fake_accepted()
        ran = json.loads((self.log / "bash-tool.json").read_text())
        self.assertIn("login-denied", ran["stdout"])
        self.assertIn("hello", ran["stdout"])  # the clone is read as before
        for secret in (CODEX_TOKEN, CODEX_REFRESH, "LOGIN-READ"):
            self.assertNotIn(secret, ran["stdout"] + ran["stderr"])

    def test_codex_is_not_started_unless_its_requirements_deny_the_login(self):
        self.checkout("review")
        requirements = self.tmp / "codex-requirements.toml"
        for text, said in (
            (None, "no Codex requirements"),
            ("[permissions.filesystem]\ndeny_read = []\n", "does not deny"),
            (
                '[permissions.filesystem]\ndeny_read = ["/work/agent-home/codex-home-*/auth.json"]\n',
                "does not deny",
            ),  # the image's own pattern, for another workspace
            ("not toml [", "no Codex requirements"),
        ):
            with self.subTest(text=text):
                if text is None:
                    requirements.unlink(missing_ok=True)
                else:
                    requirements.write_text(text)
                done = self.run_agent("review", "answer", FAKE_CLAUDE_ANSWER=self.APPROVE)
                self.assertEqual((done.returncode, self.claude_ran()), (1, False))
                self.assertIn(said, done.stderr)
                self.assertEqual(list((self.work / "agent-home").glob("codex-home-*")), [])

    def test_a_build_runs_on_claude_and_never_holds_the_codex_login(self):
        self.checkout("build")
        done = self.run_agent("build", "env", CODEX_AUTH_JSON="")
        self.assertEqual(done.returncode, 0, done.stderr)  # a build does not need it
        done = self.run_agent("build", "env")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual((self.log / "ran-as").read_text(), "claude")
        self.assertNotIn("CODEX_AUTH_JSON", done.stdout)
        self.assertNotIn(CODEX_TOKEN, done.stdout + done.stderr)

    def test_a_change_that_is_not_utf8_is_still_reviewed(self):
        # The change under review gains a Latin-1 file; the diff given to Claude holds it.
        self.git("checkout", "--quiet", "-B", "latin", f"refs/remotes/origin/{BRANCH}")
        (self.clone / "cafe.txt").write_bytes(b"caf\xe9 \xff\xfe not UTF-8\n")
        self.git("add", "--all")
        self.git("commit", "--quiet", "-m", "a Latin-1 file")
        self.git("push", "--quiet", "origin", f"latin:{BRANCH}")
        self.checkout("review")
        done = self.run_agent("review", "answer", FAKE_CLAUDE_ANSWER=self.APPROVE)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_fake_accepted()
        self.assertIn("+++ b/cafe.txt", (self.log / "prompt.txt").read_text(errors="replace"))
        self.assertIsNotNone(worker_reads(done.stdout))

    def test_a_brief_or_clone_without_the_base_branch_is_a_failure(self):
        self.checkout("review")
        done = self.run_agent(
            "review", "answer", brief="Review it.\n", FAKE_CLAUDE_ANSWER=self.APPROVE
        )
        self.assertEqual((done.returncode, self.claude_ran()), (1, False))
        self.assertIn("names no base branch", done.stderr)
        brief = brief_text("review").replace("Base branch: main.", "Base branch: gone.")
        done = self.run_agent("review", "answer", brief=brief, FAKE_CLAUDE_ANSWER=self.APPROVE)
        self.assertEqual((done.returncode, self.claude_ran()), (1, False))
        self.assertIn("no origin/gone", done.stderr)


LIVE_LIMIT = "You've hit your weekly limit \u00b7 resets 12am (UTC)"  # the live message, 2026-11-28


def capacity_line(done):
    """The capacity the command reported: the reset in its last line of standard output."""
    last = [line for line in done.stdout.splitlines() if line.strip()][-1]
    said = json.loads(last)
    assert set(said) == {"capacity"} and set(said["capacity"]) == {"reset"}, last
    return said["capacity"]["reset"]


class Verify(Case):
    """A verify round (the brief at SORTYARD_BRIEF names `recorded`) asks Codex for the verify
    answer and prints one the worker entry point reads; a full review is as it was."""

    RECORDED = ["wrong-greeting", "missing-test"]
    FIXED = (
        "Both are fixed.\n"
        '{"verdict":"verify","fixed":{"wrong-greeting":true,"missing-test":true},"new":[],'
        '"evidence":["cat hello.txt: hello"]}'
    )

    def brief_file(self, **more):
        path = self.tmp / "brief.json"
        path.write_text(json.dumps({"version": 1, "mode": "review", "branch": BRANCH, **more}))
        return str(path)

    def test_a_verify_answer_is_printed_with_the_reviewer_and_the_worker_reads_it(self):
        head = self.checkout("review")
        brief = self.brief_file(recorded=self.RECORDED, head=head)
        done = self.run_agent(
            "review", "answer", FAKE_CLAUDE_ANSWER=self.FIXED, SORTYARD_BRIEF=brief
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_fake_accepted()
        last = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertEqual(last["verdict"], "verify")
        self.assertEqual(last["evidence"], ["cat hello.txt: hello", agent.REVIEWER])
        self.assertEqual(agent.verify_error(done.stdout), "")
        prompt = (self.log / "prompt.txt").read_text()
        self.assertIn('{"verdict":"verify","fixed":{"<recorded key>":true or false}', prompt)
        self.assertIn(json.dumps(self.RECORDED), prompt)
        self.assertNotIn('"checked":["..."]', prompt)
        if VERIFY_READER is not None:
            read = VERIFY_READER(done.stdout, head, self.RECORDED)
            self.assertEqual(read["outcome"], "approved")
            self.assertEqual(read["fixed"], "11")

    def test_a_verify_round_refuses_a_full_review_answer_and_one_the_worker_would_misread(self):
        self.checkout("review")
        brief = self.brief_file(recorded=self.RECORDED)
        for answer, reason in (
            (VERDICT_OK, "not a verify verdict with what is fixed"),
            (
                '{"verdict":"verify","fixed":{"wrong-greeting":"yes"},"evidence":["x"]}',
                "other than true or false",
            ),
            ('{"verdict":"verify","fixed":{"wrong-greeting":true}}', "approves with no evidence"),
        ):
            with self.subTest(answer=answer):
                done = self.run_agent(
                    "review", "answer", FAKE_CLAUDE_ANSWER=answer, SORTYARD_BRIEF=brief
                )
                self.assertEqual(done.returncode, 1)
                self.assertIn(reason, done.stderr)
                self.assertEqual(done.stdout, "")

    def test_a_full_review_is_as_it_was_with_or_without_a_brief_file(self):
        self.checkout("review")
        prompts = []
        for env in ({}, {"SORTYARD_BRIEF": self.brief_file(head=None)}):
            done = self.run_agent("review", "answer", FAKE_CLAUDE_ANSWER=Review.APPROVE, **env)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(done.stdout.strip().splitlines()[-1], APPROVED)
            prompts.append((self.log / "prompt.txt").read_text())
        self.assertEqual(prompts[0], prompts[1])
        self.assertIn(
            "The LAST line of your answer must be exactly one JSON object on one line, with no "
            'code fence and nothing after it: {"verdict":"approve","checked":["..."],'
            '"evidence":["..."]} or {"verdict":"findings","findings":[{"key":"...","text":"..."}]}'
            ". An approve without both lists is not an approval.\n",
            prompts[0],
        )
        self.assertNotIn("verify", prompts[0])
        # A verify answer in a full review is no answer.
        done = self.run_agent("review", "answer", FAKE_CLAUDE_ANSWER=self.FIXED)
        self.assertEqual(done.returncode, 1)
        self.assertIn("neither approve nor findings", done.stderr)

    def test_a_brief_file_that_cannot_be_read_fails_the_review(self):
        self.checkout("review")
        done = self.run_agent(
            "review",
            "answer",
            FAKE_CLAUDE_ANSWER=self.FIXED,
            SORTYARD_BRIEF=str(self.tmp / "missing.json"),
        )
        self.assertEqual(done.returncode, 1)
        self.assertIn("cannot be read", done.stderr)
        self.assertEqual(done.stdout, "")


class ModelCapacity(Case):
    """must_catch: a Claude Code usage, weekly or rate limit message read as an ordinary failure.
    must_allow: every other failure, and every success, is what it was."""

    def next_midnight(self):
        now = datetime.now(UTC)
        return (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)

    def test_a_limit_message_exits_75_with_the_reset_as_the_last_line_and_commits_nothing(self):
        for mode in ("build", "fix", "review"):
            for play in ("limit", "limit-plain"):
                with self.subTest(mode=mode, play=play):
                    start = self.checkout(mode)
                    before = self.next_midnight()
                    done = self.run_agent(mode, play, FAKE_CLAUDE_ANSWER=LIVE_LIMIT)
                    after = self.next_midnight()
                    self.assert_fake_accepted()
                    self.assertEqual(done.returncode, 75, done.stderr)
                    self.assertIn("out of capacity", done.stderr)
                    self.assertIn("weekly limit", done.stderr)
                    # The next 12am UTC by this Job's clock.
                    reset = datetime.fromisoformat(capacity_line(done))
                    self.assertIn(reset, (before, after))
                    # The half-done work (build, fix) is left uncommitted: no commit is made.
                    self.assertEqual(self.git("rev-parse", "HEAD"), start)
                    self.assertEqual(self.git("rev-list", "--count", f"{start}..HEAD"), "0")
                    if mode != "review":
                        self.assertIn("README.md", self.git("status", "--porcelain"))
                    self.assertNotIn("committed", done.stdout)
                    self.git("checkout", "--quiet", "--force", "HEAD")
                    self.git("clean", "-fdq")

    def test_a_limit_message_with_no_readable_reset_reports_none(self):
        self.checkout("build")
        for message in (
            "Weekly limit reached",
            "API Error: 429 rate_limit_error",
            "You've hit your limit \u00b7 resets 12am (Nowhere/Atlantis)",
        ):
            with self.subTest(message=message):
                done = self.run_agent("build", "limit", FAKE_CLAUDE_ANSWER=message)
                self.assertEqual(done.returncode, 75, done.stderr)
                self.assertIsNone(capacity_line(done))

    def test_any_other_failure_exits_1_with_no_capacity_line(self):
        self.checkout("build")
        for play, message in (
            # The limit text on standard error, after another line, with no result: stderr is
            # not attested and not one line, so this is an ordinary failure.
            ("limit-stderr", LIVE_LIMIT),
            # The accepted opening, but not one of the account's limits.
            ("limit", "You've hit your file size limit while writing the report"),
            ("limit", "You've hit your weekly limit while writing the report"),
            ("limit", "Usage limit exceeded for tokens in the test fixture"),
            ("limit", "Invalid bearer token"),
            ("limit", "API Error: 500 overloaded"),
            ("limit", "Execution error"),
            ("limit-plain", "Segmentation fault"),
            # A limit named inside a longer or a multi-line message is not Claude Code's own.
            ("limit", "The tests failed.\nYou've hit your weekly limit \u00b7 resets 12am (UTC)"),
            ("limit", "I could not finish: the weekly limit reached in the tests is wrong"),
            ("limit", "Usage limit reached " + "x" * 400),
        ):
            with self.subTest(message=message):
                done = self.run_agent("build", play, FAKE_CLAUDE_ANSWER=message)
                self.assertEqual(done.returncode, 1, done.stderr)
                self.assertNotIn('"capacity"', done.stdout)
                self.assertNotIn("out of capacity", done.stderr)
        # A run that succeeds is a success whatever its answer says.
        done = self.run_agent("build", "limit-ok", FAKE_CLAUDE_ANSWER=LIVE_LIMIT)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn('"capacity"', done.stdout)
        self.assertIn("1 commit(s)", done.stdout)

    def test_the_reset_is_the_next_time_the_message_names(self):
        now = datetime(2026, 11, 28, 14, 51, tzinfo=UTC)
        for message, reset, *at in (
            (LIVE_LIMIT, "2026-11-29T00:00:00+00:00"),
            ("5-hour limit reached \u2219 resets 3pm", "2026-11-28T15:00:00+00:00"),
            ("5-hour limit reached \u2219 resets 2pm", "2026-11-29T14:00:00+00:00"),
            (
                "Session limit reached \u2219 resets 2:30pm (Europe/Paris)",
                "2026-11-29T13:30:00+00:00",
            ),
            (
                "Claude usage limit reached. Your limit will reset at 3pm (America/New_York).",
                "2026-11-28T20:00:00+00:00",
            ),
            ("Opus weekly limit reached \u2219 resets Dec 2, 10am", "2026-12-02T10:00:00+00:00"),
            ("Weekly limit reached \u2219 resets Oct 9, 10am", "2027-10-09T10:00:00+00:00"),
            ("Claude AI usage limit reached|1764374400", "2025-11-29T00:00:00+00:00"),
            # A wall time the clocks give twice: the first instant still to come (the second
            # 1:30am of 2026-11-01 in New York, 45 minutes after 05:45Z).
            (
                "Weekly limit reached \u2219 resets 1:30am (America/New_York)",
                "2026-11-01T06:30:00+00:00",
                datetime(2026, 11, 1, 5, 45, tzinfo=UTC),
            ),
            (
                "Weekly limit reached \u2219 resets 1:30am (America/New_York)",
                "2026-11-01T05:30:00+00:00",
                datetime(2026, 11, 1, 5, 0, tzinfo=UTC),
            ),
            # One they skip is not a time that day: the next day's.
            (
                "Weekly limit reached \u2219 resets 2:30am (America/New_York)",
                "2026-03-09T06:30:00+00:00",
                datetime(2026, 3, 8, 5, 0, tzinfo=UTC),
            ),
            # A zone that is named but cannot be read is no reset, never UTC.
            ("Weekly limit reached \u2219 resets 12am (" + "A" * 65 + ")", None),
            ("Weekly limit reached \u2219 resets 12am (Nowhere/Atlantis)", None),
            ("Weekly limit reached \u2219 resets 12am ()", None),
            # An epoch of any size is passed on, for the kernel to bound.
            ("Claude AI usage limit reached|100000000000", "5138-11-16T09:46:40+00:00"),
            ("Claude AI usage limit reached|" + "9" * 30, "9999-12-31T23:59:59.999999+00:00"),
            ("Weekly limit reached \u2219 resets Feb 30, 1am", None),
            ("Weekly limit reached \u2219 resets 13pm", None),
            ("Weekly limit reached", None),
        ):
            with self.subTest(message=message):
                self.assertEqual(agent.capacity(message), message)
                self.assertEqual(agent.reset_time(message, at[0] if at else now), reset)

    def test_codex_limit_messages_are_capacity_with_their_reset(self):
        # Codex 0.172.0's own words (codex-rs protocol/src/error.rs, UsageLimitReachedError and
        # format_retry_timestamp, at rust-v0.172.0), copied with their apostrophe (U+2019).
        now = datetime(2026, 12, 1, 14, 51, tzinfo=UTC)
        for message, reset in (
            (
                "You\u2019ve hit your usage limit for gpt-6.2-sol. Switch to another model now, "
                "or try again at 3:15 PM.",
                "2026-12-01T15:15:00+00:00",
            ),
            (
                "You\u2019ve hit your usage limit for gpt-6.2-sol. Switch to another model now, "
                "or try again later.",
                None,
            ),
            (
                "You\u2019ve hit your usage limit. Upgrade to Plus to continue using Codex "
                "(https://chatgpt.com/explore/plus), or try again at Dec 3rd, 2026 3:15 PM.",
                "2026-12-03T15:15:00+00:00",
            ),
            (
                "You\u2019ve hit your usage limit. Visit https://chatgpt.com/settings/usage to "
                "purchase more credits or try again at Dec 1st, 2026 2:05 PM.",
                "2026-12-01T14:05:00+00:00",
            ),
            (
                "You\u2019ve hit your usage limit. Try again at 9:00 AM.",
                "2026-12-02T09:00:00+00:00",
            ),
            ("You\u2019ve hit your usage limit. Try again later.", None),
        ):
            with self.subTest(message=message):
                self.assertEqual(agent.capacity(message), message)
                self.assertEqual(agent.reset_time(message, now), reset)
        # A limit named in a longer sentence is still not Codex's own message.
        self.assertIsNone(
            agent.capacity("You\u2019ve hit your usage limit for the day while testing")
        )

    def test_a_codex_limit_ends_a_review_with_capacity_and_its_reset(self):
        self.checkout("review")
        message = (
            "You\u2019ve hit your usage limit. Upgrade to Plus to continue using Codex "
            "(https://chatgpt.com/explore/plus), or try again at Dec 3rd, 2099 3:15 PM."
        )
        done = self.run_agent("review", "limit", FAKE_CLAUDE_ANSWER=message)
        self.assertEqual(done.returncode, 75, done.stderr)
        self.assertEqual(capacity_line(done), "2099-12-03T15:15:00+00:00")

    @unittest.skipUnless(
        real_worker is not None and hasattr(real_worker, "_capacity"),
        "a sortyard whose worker entry point reads the capacity line (SORTYARD-258)",
    )
    def test_the_worker_entry_point_reports_capacity_through_its_push_result(self):
        """The real `sortyard-worker clone`, `agent` (running this command) and `push`, as a
        Job's three containers run them: push's result is the outcome `capacity` with the reset
        the command printed, its head is where the agent started, and nothing is pushed."""
        unsafe = real_worker._privileged(pathlib.Path("/proc/self/status").read_text())
        if unsafe:
            self.skipTest(f"the entry point runs no agent while holding {unsafe}")
        job = self.tmp / "job"
        work, state = job / "work", job / "state"
        for made in (work, state):
            made.mkdir(parents=True)
        # A first build: no work branch on the remote yet (one that holds earlier work is
        # continued from its head, sortyard SY-DEC-037).
        self.git("update-ref", "-d", f"refs/heads/{BRANCH}", cwd=self.origin)
        start = self.git("rev-parse", "origin/main")
        remote = self.git("ls-remote", self.origin.as_uri())
        brief = {
            "version": 1,
            "mode": "build",
            "tenant": "acme",
            "item": ITEM,
            "dispatch": 1,
            "repository": "example/scratch",
            "clone_url": self.origin.as_uri(),
            "base": "main",
            "branch": BRANCH,
            "spec": {"id": ITEM},
            "agent": [sys.executable, str(AGENT), "build", "--limit", "20"],
            "text": brief_text("build"),
        }
        (job / "brief.json").write_text(json.dumps(brief))
        env = {
            **self.agent_env("build", "limit", FAKE_CLAUDE_ANSWER=LIVE_LIMIT),
            "SORTYARD_BRIEF": str(job / "brief.json"),
            "SORTYARD_WORKDIR": str(work),
            "SORTYARD_STATE": str(state),
            "SORTYARD_RESULT": str(job / "result.json"),
        }
        printed = {}
        for step in ("clone", "agent", "push"):
            done = subprocess.run(
                [sys.executable, str(pathlib.Path(real_worker.__file__)), step],
                env=env,
                cwd=job,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(done.returncode, 0, (step, done.stdout, done.stderr))
            printed[step] = done.stdout
        result = json.loads((job / "result.json").read_text())
        # The agent container echoes the command's output, then prints its own result line.
        echoed, ended = printed["agent"].strip().rsplit("\n", 1)
        self.assertEqual(json.loads(ended), {"outcome": "agent-ended", "status": "75"})
        reset = capacity_line(subprocess.CompletedProcess([], 0, echoed, ""))
        # The run's numbers ride on the result when the worker reads them (SORTYARD_STATS_FILE).
        stats = result.pop("stats", None)
        if getattr(real_worker, "STATS_ENV", None):
            self.assertEqual((stats["turns"], stats["tool_calls"], stats["compactions"]), (2, 1, 0))
        # The worker marks a result whose agent ran on the Job's credential (sortyard 0033+).
        if "ran" in result:
            self.assertIs(result.pop("ran"), True)
        self.assertEqual(result, {"outcome": "capacity", "head": start, "reset": reset})
        self.assertIsNotNone(reset)
        self.assert_fake_accepted()
        # Nothing reached the remote: every branch is where it was.
        self.assertEqual(self.git("ls-remote", self.origin.as_uri()), remote)


def refused_line(done):
    """The reason the command reported Codex refused with: its last line of standard output."""
    last = [line for line in done.stdout.splitlines() if line.strip()][-1]
    said = json.loads(last)
    assert set(said) == {"refused"} and set(said["refused"]) == {"reason"}, last
    return said["refused"]["reason"]


class ReviewRefused(Case):
    """sy-review-refusal-outcome CASES 1-2: a review Codex refuses (its own cybersecurity-risk
    message on the terminal failed turn, worker_agent_contract.json `refusal_cases`, played by
    the strict Codex stand-in) exits 76 with the refused line last and no verdict; any other
    failure, or an answer with no verdict line, is exit 1 with no refused line."""

    def test_each_recorded_message_is_a_refusal_or_an_ordinary_failure(self):
        self.checkout("review")
        cases = CONTRACT["refusal_cases"]
        self.assertEqual({case["refused"] for case in cases}, {True, False})
        for case in cases:
            with self.subTest(case=case["name"]):
                self.assertEqual(agent.refusal(case["message"]) is not None, case["refused"])
                done = self.run_agent("review", "limit", FAKE_CLAUDE_ANSWER=case["message"])
                self.assert_fake_accepted()
                self.assertNotIn('"verdict"', done.stdout)
                self.assertNotIn('"capacity"', done.stdout)
                if case["refused"]:
                    self.assertEqual(done.returncode, agent.REFUSED_STATUS, done.stderr)
                    self.assertEqual(refused_line(done), case["message"])
                    self.assertIn("Codex refused the review", done.stderr)
                else:
                    self.assertEqual(done.returncode, 1, done.stderr)
                    self.assertNotIn('"refused"', done.stdout)

    def test_the_reason_is_scrubbed_of_the_login_and_its_refreshed_tokens_then_cut(self):
        self.checkout("review")
        opening = CONTRACT["refusal_cases"][0]["message"]
        new = "eyJhbGciOiJSUzI1NiJ9.FAKE-refreshed-before-refusal-5a7c1e"
        message = f"{opening} seen with {{old}} and {{new}} and {{old-refresh}}"
        done = self.run_agent(
            "review", "refresh-fail", FAKE_CLAUDE_ANSWER=message, FAKE_CODEX_NEW=new
        )
        self.assert_fake_accepted()
        self.assertEqual(done.returncode, agent.REFUSED_STATUS, done.stderr)
        reason = refused_line(done)
        for secret in (new, new + "-refresh", CODEX_TOKEN, CODEX_REFRESH):
            self.assertNotIn(secret, done.stdout + done.stderr)
        self.assertEqual(reason, f"{opening} seen with *** and *** and ***")
        # Long words are cut to the tail, after the scrub.
        long = f"{opening} {{old}} " + "x" * 600
        done = self.run_agent("review", "refresh-fail", FAKE_CLAUDE_ANSWER=long, FAKE_CODEX_NEW=new)
        self.assertEqual(done.returncode, agent.REFUSED_STATUS, done.stderr)
        self.assertEqual(refused_line(done), "x" * agent.TAIL)

    def test_a_refusal_with_an_answer_after_it_or_no_verdict_line_is_exit_1(self):
        self.checkout("review")
        # An answer with no verdict line, though it quotes the refusal: exit 1, no line.
        quoted = CONTRACT["refusal_cases"][0]["message"]
        done = self.run_agent("review", "answer", FAKE_CLAUDE_ANSWER=quoted)
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertNotIn('"refused"', done.stdout)

    def test_a_refusal_outside_review_mode_is_an_ordinary_failure(self):
        self.checkout("build")
        message = CONTRACT["refusal_cases"][0]["message"]
        done = self.run_agent("build", "limit", FAKE_CLAUDE_ANSWER=message)
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertNotIn('"refused"', done.stdout)


class Progress(Case):
    """Lead direction 2026-12-08 6:45 PM ET (I123): a build or fix shows what Claude Code is
    doing while it runs, in the log, masked, and leaves its turns, tool calls and compactions for
    the job's span (the worker's SORTYARD_STATS_FILE, sortyard STATS)."""

    def stats_file(self):
        return self.work / "stats.json"

    def test_each_tool_call_is_shown_while_claude_code_still_runs(self):
        # must_catch: a run whose log stays silent until it ends (a 2-hour build with 3 lines).
        self.checkout("build")
        err = self.tmp / "stderr"
        with err.open("wb") as sink:
            child = subprocess.Popen(
                self.agent_argv("build"),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=sink,
                cwd=self.clone,
                env=self.agent_env("build", "progress", SORTYARD_STATS_FILE=str(self.stats_file())),
            )
            child.stdin.write(brief_text("build").encode())
            child.stdin.close()
            deadline = time.monotonic() + 20
            while "tool Bash" not in err.read_text():
                self.assertIsNone(child.poll(), err.read_text())
                self.assertLess(time.monotonic(), deadline, "no progress line while it ran")
                time.sleep(0.05)
            self.assertFalse((self.log / "go").exists())  # shown before the run went on
            time.sleep(1.2)  # the whole-suite command's seconds
            (self.log / "go").write_text("go")
            child.stdout.read()
            self.assertEqual(child.wait(timeout=30), 0, err.read_text())
        shown = [line for line in err.read_text().splitlines() if " progress " in line]
        self.assertRegex(shown[0], r"^estate-agent: progress \+\d+s turn 1 tool Bash pytest-all$")
        self.assertRegex(shown[1], r"^estate-agent: progress \+\d+s turn 2 tool other$")
        self.assertRegex(shown[2], r"^estate-agent: progress \+\d+s turn 2 tool other$")
        self.assertRegex(shown[3], r"^estate-agent: progress \+\d+s turn 3 compaction 1$")
        self.assertRegex(shown[-1], r"turn \d+ ended: \d+ tool calls, 1 compactions$")
        everything = err.read_text()
        for hidden in (TOKEN, "secret output", "thinking about", "SECRET", "-n 6", "/work"):
            self.assertNotIn(hidden, everything)
        stats = json.loads(self.stats_file().read_text())
        self.assertEqual((stats["cmd_pytest_all_calls"], stats["cmd_other_calls"]), (1, 1))
        self.assertGreaterEqual(stats["cmd_pytest_all_seconds"], 1)
        self.assertNotIn("cmd_git_calls", stats)  # a class with no command is left out

    def test_the_runs_numbers_are_left_for_the_worker(self):
        self.checkout("build")
        done = self.run_agent("build", "nothing", SORTYARD_STATS_FILE=str(self.stats_file()))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_fake_accepted()
        stats = json.loads(self.stats_file().read_text())
        self.assertEqual(
            {k: stats[k] for k in stats if k != "duration_ms"},
            {
                "turns": 2,
                "tool_calls": 1,
                "compactions": 0,
                "peak_context_tokens": 16203,
                "input_tokens": 6,
                "output_tokens": 80,
                "cache_read_tokens": 30000,
                "cache_write_tokens": 2400,
                "cmd_other_calls": 1,
                "cmd_other_seconds": 0,
                "cmd_other_failed": 0,
            },
        )
        self.assertEqual(stats["duration_ms"], 1648)  # the result event's own
        self.assertIn("progress", done.stderr)
        self.assertNotIn('"type"', done.stdout)  # the answer is the result, not the events

    TOKENS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")

    # What the stand-in's first result says, and that with the one message after it.
    FIRST, FIRST_AND_MESSAGE = [7, 500, 31000, 2500], [10, 540, 46000, 3700]

    def assert_tokens(self, play, want, status=0, limit="20"):
        self.checkout("build")
        self.stats_file().unlink(missing_ok=True)
        done = self.run_agent(
            "build", play, limit=limit, SORTYARD_STATS_FILE=str(self.stats_file())
        )
        self.assertEqual(done.returncode, status, done.stderr)
        self.assert_fake_accepted()
        stats = json.loads(self.stats_file().read_text())
        self.assertEqual([stats[name] for name in self.TOKENS], want)
        return done

    def test_a_run_with_two_results_reports_the_tokens_of_the_whole_run(self):
        # must_catch: a 32-minute build that reported 6 input and 779 output tokens, those of
        # its last result event alone; and a first result past the output that is kept.
        for play in ("two-results", "results-far-apart"):
            with self.subTest(play=play):
                done = self.assert_tokens(play, [107, 1200, 121000, 7500])
                self.assertIn("Done after the tests.", done.stdout)

    def test_a_run_with_one_result_reports_its_tokens_however_its_line_comes(self):
        # must_catch: messages counted again beside the result that covers them, when its line
        # has no line feed or is longer than the progress lines are read from.
        for play in ("result-no-newline", "result-overlong"):
            with self.subTest(play=play):
                self.assert_tokens(play, self.FIRST)

    def test_a_result_and_the_messages_after_it_are_counted_however_the_run_ends(self):
        # must_catch: a run that ends with no answer losing what its earlier result said.
        for play, status, limit in (("result-then-crash", 1, "20"), ("result-then-hang", 124, "2")):
            with self.subTest(play=play):
                self.assert_tokens(play, self.FIRST_AND_MESSAGE, status, limit)

    def test_a_result_is_counted_when_the_worker_stops_the_command(self):
        self.checkout("build")
        process = subprocess.Popen(
            self.agent_argv("build"),
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            cwd=self.clone,
            env=self.agent_env(
                "build", "result-then-hang", SORTYARD_STATS_FILE=str(self.stats_file())
            ),
        )
        try:
            process.stdin.write(brief_text("build").encode())
            process.stdin.close()
            process.stdin = None  # closed: communicate must not flush it
            self.fake_pids()  # it has written its result and the message after it
            process.send_signal(signal.SIGTERM)
            _out, err = process.communicate(timeout=30)
        finally:
            process.kill()
        self.assertEqual(process.returncode, 124, err)
        stats = json.loads(self.stats_file().read_text())
        self.assertEqual([stats[name] for name in self.TOKENS], self.FIRST_AND_MESSAGE)

    def test_a_result_too_long_to_read_still_ends_its_part(self):
        # Its own part counts what its messages showed; the next result covers only the next.
        def line(kind, tokens, **more):
            usage = {"usage": {"output_tokens": tokens}}
            body = {"message": {"id": f"m{tokens}", **usage}} if kind == "assistant" else usage
            return json.dumps({"type": kind, **body, **more}).encode() + b"\n"

        said = line("assistant", 40) + line("result", 100, result="x" * 2000)
        said += line("assistant", 5) + line("result", 70)
        for size in (len(said), 7):  # in one read, and in many
            with self.subTest(size=size), mock.patch.object(agent, "OUTPUT_LIMIT", 1000):
                tokens = agent.Tokens()
                for at in range(0, len(said), size):
                    tokens.write(said[at : at + size])
                self.assertEqual(tokens.total()["output_tokens"], 110)

    def test_a_run_stopped_at_its_limit_still_leaves_what_was_seen(self):
        # The stuck case the direction is about: its counts reach the span though no result came.
        self.checkout("build")
        (self.log / "go").write_text("go")
        done = self.run_agent(
            "build", "progress-hang", limit="2", SORTYARD_STATS_FILE=str(self.stats_file())
        )
        self.assertEqual(done.returncode, 124, done.stderr)
        stats = json.loads(self.stats_file().read_text())
        self.assertEqual((stats["turns"], stats["tool_calls"], stats["compactions"]), (3, 3, 1))
        # The usage its messages carried, though no result came: three messages of the fake.
        self.assertEqual([stats[name] for name in self.TOKENS], [9, 120, 45000, 3600])
        self.assertIn("compaction 1", done.stderr)
        self.assertNotIn(TOKEN, done.stderr)

    def test_a_shell_command_is_counted_by_its_class_never_its_text(self):
        # Lead direction 2026-12-08: the class of each Bash command, from a fixed list.
        cases = [
            ("pytest", "pytest_all"),
            ("python -m pytest tests -n 6 -q", "pytest_all"),
            ("timeout -k 5 900 python3 -m pytest tests/ -x", "pytest_all"),
            (
                'pg="$(estate-ci-services start)" && eval "$pg" && pytest tests -n auto',
                "pytest_all",
            ),
            (
                "cd /work/clone && PYTHONPATH=src timeout 600 pytest tests/test_x.py -q",
                "pytest_files",
            ),
            ("uv run pytest -k foo", "pytest_files"),
            ("pytest tests/test_a.py::test_b", "pytest_files"),
            ("git status && git diff", "git"),
            ("ruff check . && mypy src", "lint"),
            ("pip install -e . && pytest tests/test_x.py", "pytest_files"),
            ("pip install -e .", "build"),
            ("npx eslint src", "lint"),
            # The review's: shell syntax, suite roots, option values, wrapper options, helm.
            ("pytest ./tests -n auto", "pytest_all"),
            ("pytest tests -n auto 2>&1 | tail -40", "pytest_all"),
            ("pytest tests > /tmp/out.txt", "pytest_all"),
            ('echo "done; pytest tests;" && pytest tests/test_x.py', "pytest_files"),
            ("pytest tests --numprocesses auto", "pytest_all"),
            ("pytest -kfoo", "pytest_files"),
            ("uv run --no-sync pytest tests/test_x.py", "pytest_files"),
            ("timeout -s TERM 600 pytest tests", "pytest_all"),
            ("helm lint --strict charts/sortyard", "lint"),
            ("helm template charts/sortyard", "build"),
            ('unclosed "quote pytest', "other"),
            ("ls -la | head", "other"),
            ("cd /work", "other"),
            ("npx " * 20000 + "eslint", "other"),  # past what is read: no class from beyond it
            (None, "other"),
            (["pytest"], "other"),
        ]
        for command, kind in cases:
            with self.subTest(command=str(command)[:60]):
                self.assertEqual(agent.command_class(command), kind)
        self.assertEqual(
            set(agent.COMMAND_CLASSES),
            {"pytest_all", "pytest_files", "git", "build", "lint", "other"},
        )

    @staticmethod
    def bash(progress, ident, command, message):
        progress.write(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "id": message,
                        "content": [
                            {
                                "type": "tool_use",
                                "id": ident,
                                "name": "Bash",
                                "input": {"command": command},
                            }
                        ],
                    },
                }
            ).encode()
            + b"\n"
        )

    @staticmethod
    def result(progress, ident, failed=False):
        # As Claude Code 2.1.339 reports a Bash call (recorded 2026-12-08): a non-zero exit is a
        # tool_result with is_error true and the content "Exit code 1".
        block = {
            "type": "tool_result",
            "tool_use_id": ident,
            "content": "Exit code 1" if failed else "ok",
            "is_error": failed,
        }
        progress.write(
            json.dumps({"type": "user", "message": {"content": [block]}}).encode() + b"\n"
        )

    def test_each_result_ends_the_timing_of_its_own_call(self):
        # Two calls of two classes, their results out of order, on a clock the test moves.
        now = [100.0]
        progress = agent.Progress(100.0, out=io.StringIO(), clock=lambda: now[0])
        self.bash(progress, "a", "pytest tests", "m1")  # at 100
        now[0] = 110.0
        self.bash(progress, "b", "git status", "m2")  # at 110
        now[0] = 113.0
        self.result(progress, "b")  # git: 3 s
        now[0] = 400.0
        self.result(progress, "a")  # the suite: 300 s
        stats = progress.stats(None, 300.0)
        self.assertEqual((stats["cmd_pytest_all_calls"], stats["cmd_pytest_all_seconds"]), (1, 300))
        self.assertEqual((stats["cmd_git_calls"], stats["cmd_git_seconds"]), (1, 3))
        self.assertEqual((stats["cmd_pytest_all_failed"], stats["cmd_git_failed"]), (0, 0))

    def test_a_command_that_exits_non_zero_is_counted_failed_in_its_class(self):
        # Lead direction 2026-12-08 9:50 PM ET: count the red whole-suite runs a fixer saw.
        now = [0.0]
        progress = agent.Progress(0.0, out=io.StringIO(), clock=lambda: now[0])
        self.bash(progress, "a", "pytest tests -n auto", "m1")
        self.bash(progress, "b", "pytest tests/test_x.py", "m2")
        self.bash(progress, "c", "pytest tests -n auto", "m3")
        self.result(progress, "b", failed=True)
        self.result(progress, "a", failed=True)
        self.result(progress, "c")
        self.result(progress, "a", failed=True)  # a second result for one call counts nothing
        stats = progress.stats(None, 1.0)
        self.assertEqual((stats["cmd_pytest_all_calls"], stats["cmd_pytest_all_failed"]), (2, 1))
        self.assertEqual(
            (stats["cmd_pytest_files_calls"], stats["cmd_pytest_files_failed"]), (1, 1)
        )

    def test_a_command_still_running_when_the_run_ends_counts_its_seconds_to_its_end(self):
        now = [0.0]
        progress = agent.Progress(0.0, out=io.StringIO(), clock=lambda: now[0])
        self.bash(progress, "a", "pytest tests", "m1")
        now[0] = 50.0
        progress.stop()  # the run ended here; what follows is cleanup
        now[0] = 90.0
        stats = progress.stats(None, 90.0)
        self.assertEqual(stats["cmd_pytest_all_seconds"], 50)

    def test_a_call_dropped_past_the_limit_keeps_the_time_it_had(self):
        now = [0.0]
        progress = agent.Progress(0.0, out=io.StringIO(), clock=lambda: now[0])
        self.bash(progress, "first", "pytest tests", "m0")
        now[0] = 30.0
        for number in range(agent.PENDING_LIMIT):  # the first is dropped by the last of these
            self.bash(progress, f"c{number}", "ls", f"m{number + 1}")
        stats = progress.stats(None, 30.0)
        self.assertEqual(stats["cmd_pytest_all_seconds"], 30)
        self.assertLessEqual(len(progress._timing), agent.PENDING_LIMIT)

    def test_a_failed_result_of_a_call_no_longer_timed_still_counts(self):
        # Review of #288: the 65th pending call drops the first from timing; its red result
        # must still count for its class, once.
        now = [0.0]
        progress = agent.Progress(0.0, out=io.StringIO(), clock=lambda: now[0])
        self.bash(progress, "first", "pytest tests", "m0")
        for number in range(agent.PENDING_LIMIT):
            self.bash(progress, f"c{number}", "ls", f"m{number + 1}")
        self.result(progress, "first", failed=True)
        self.result(progress, "first", failed=True)  # a second result counts nothing
        stats = progress.stats(None, 1.0)
        self.assertEqual(stats["cmd_pytest_all_failed"], 1)

    def test_a_tool_name_outside_claude_codes_own_is_shown_as_other(self):
        seen = io.StringIO()
        progress = agent.Progress(time.monotonic(), out=seen)
        for name in ("Bash", "src_secret_plan.py", "mcp__github__create", ["a"], None):
            progress.write(
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "id": str(name),
                            "content": [{"type": "tool_use", "name": name}],
                        },
                    }
                ).encode()
                + b"\n"
            )
        shown = [line.split(" tool ", 1)[1] for line in seen.getvalue().splitlines()]
        self.assertEqual(shown, ["Bash other", "other", "other", "other", "other"])

    def test_numbers_past_any_bound_neither_fail_the_run_nor_reach_the_stats(self):
        # must_catch: an unattested writer's number breaking the stats, and with them the run.
        self.checkout("build")
        done = self.run_agent("build", "huge-usage", SORTYARD_STATS_FILE=str(self.stats_file()))
        self.assertEqual(done.returncode, 0, done.stderr)
        stats = json.loads(self.stats_file().read_text())
        self.assertTrue(all(0 <= value <= agent.STAT_MAX for value in stats.values()), stats)

    def test_a_result_holding_unicode_line_separators_is_still_the_answer(self):
        self.checkout("build")
        done = self.run_agent("build", "separator")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("first\u2028second", done.stdout)

    def test_a_failure_with_no_result_never_quotes_an_events_text(self):
        self.checkout("build")
        done = self.run_agent("build", "events-no-result")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("with no result", done.stderr)
        self.assertNotIn("repository text", done.stderr)

    def test_a_limit_after_events_or_in_the_results_errors_is_capacity(self):
        for play in ("events-then-limit", "errors-limit"):
            with self.subTest(play=play):
                self.checkout("build")
                done = self.run_agent("build", play, FAKE_CLAUDE_ANSWER=LIVE_LIMIT)
                self.assertEqual(done.returncode, 75, done.stderr)
                self.assertNotIn(TOKEN, done.stderr + done.stdout)
                self.git("checkout", "--quiet", "--force", "HEAD")
                self.git("clean", "-fdq")

    def test_an_overlong_event_line_is_skipped_not_kept(self):
        seen = io.StringIO()
        progress = agent.Progress(time.monotonic(), out=seen)
        progress.write(b"x" * (agent.LINE_LIMIT + 1))
        progress.write(b'tail of it"}\n')
        progress.write(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {"id": "m", "content": [{"type": "tool_use", "name": "Read"}]},
                }
            ).encode()
            + b"\n"
        )
        self.assertEqual(progress.tool_calls, 1)
        self.assertIn("tool Read", seen.getvalue())
        self.assertLessEqual(len(progress._pending), agent.LINE_LIMIT)
        # A whole over-long line in one read is skipped too, before it is decoded.
        progress.write(
            b'{"type":"system","subtype":"compact_boundary","x":"'
            + b"y" * agent.LINE_LIMIT
            + b'"}\n'
        )
        self.assertEqual(progress.compactions, 0)


class ContractHeld(unittest.TestCase):
    """The agent's own check of a review answer accepts exactly what the worker entry point
    accepts (review ends its answer with one verdict line the worker entry point accepts)."""

    def test_the_agents_check_agrees_with_the_recorded_contract_on_every_case(self):
        self.assertGreaterEqual(len(CONTRACT["cases"]), 20)
        for case in CONTRACT["cases"]:
            with self.subTest(case=case["name"]):
                self.assertEqual(agent.verdict_error(case["answer"]), case.get("error", ""))
                self.assertNotEqual("result" in case, "error" in case)

    def test_the_contract_names_its_source_and_has_both_kinds_of_case(self):
        source = CONTRACT["source"]
        self.assertEqual(source["file"], "src/sortyard/services/worker.py")
        self.assertRegex(source["commit"], r"^[0-9a-f]{40}$")
        self.assertIn(source["commit"][:7], AGENT.read_text())
        outcomes = {case.get("result", {}).get("outcome") for case in CONTRACT["cases"]}
        self.assertEqual(outcomes, {"approved", "findings", None})

    @unittest.skipIf(
        real_worker is None,
        "no sortyard checkout (SORTYARD_SRC) and no sortyard package: the recorded contract "
        "stands; install the package or set SORTYARD_SRC to replay it on the real _verdict)",
    )
    def test_the_recorded_contract_is_what_the_real_entry_point_does(self):
        for case in CONTRACT["cases"]:
            with self.subTest(case=case["name"]):
                try:
                    got = {"result": real_worker._verdict(case["answer"], ZEROS)}
                except real_worker.WorkerError as error:
                    got = {"error": str(error)}
                self.assertEqual(got, {k: case[k] for k in ("result", "error") if k in case})


class VerifyContract(unittest.TestCase):
    """A verify round's answer (sortyard SY-DEC-024): the agent refuses whatever the worker
    entry point refuses, and refuses more only where the worker would misread an answer."""

    def test_the_agents_check_agrees_with_the_recorded_verify_contract(self):
        self.assertGreaterEqual(len(CONTRACT["verify_cases"]), 15)
        for case in CONTRACT["verify_cases"]:
            with self.subTest(case=case["name"]):
                want = case.get("agent_error", case.get("error", ""))
                self.assertEqual(agent.verify_error(case["answer"]), want)
                self.assertNotEqual("result" in case, "error" in case)
                if "agent_error" in case:  # only stricter: never accepting what it refuses
                    self.assertIn("result", case)

    def test_the_verify_contract_names_its_source_and_has_every_kind_of_case(self):
        source = CONTRACT["verify_source"]
        self.assertEqual(source["file"], "src/sortyard/services/worker.py")
        self.assertRegex(source["commit"], r"^[0-9a-f]{40}$")
        self.assertIn(source["commit"][:7], AGENT.read_text())
        outcomes = {case.get("result", {}).get("outcome") for case in CONTRACT["verify_cases"]}
        self.assertEqual(outcomes, {"approved", "findings", None})

    def test_a_full_review_answer_is_no_verify_answer_and_the_converse(self):
        verify = next(c for c in CONTRACT["verify_cases"] if c["name"] == "both fixed")["answer"]
        self.assertEqual(
            agent.verify_error(VERDICT_OK),
            "the verify answer is not a verify verdict with what is fixed",
        )
        self.assertEqual(
            agent.verdict_error(verify),
            "the review verdict is neither approve nor findings with a finding",
        )

    @needs_verify_reader
    def test_the_recorded_verify_contract_is_what_the_real_entry_point_does(self):
        recorded = CONTRACT["verify_recorded"]
        for case in CONTRACT["verify_cases"]:
            with self.subTest(case=case["name"]):
                try:
                    got = {"result": VERIFY_READER(case["answer"], ZEROS, recorded)}
                except real_worker.WorkerError as error:
                    got = {"error": str(error)}
                self.assertEqual(got, {k: case[k] for k in ("result", "error") if k in case})


class Credential(Case):
    """the model credential never appears in the output."""

    def assert_clean(self, done):
        for secret in (TOKEN, CODEX_TOKEN, CODEX_REFRESH, CODEX_ID, CODEX_AUTH):
            self.assertNotIn(secret, done.stdout)
            self.assertNotIn(secret, done.stderr)

    def assert_no_part(self, done):
        """No eight characters in a row of either credential are in the output (the review's
        agent, Codex, holds its login; Claude Code holds the token)."""
        for secret in (TOKEN, CODEX_TOKEN):
            for at in range(len(secret) - 7):
                part = secret[at : at + 8]
                self.assertNotIn(part, done.stdout + done.stderr, f"part {at} of a credential")

    def test_a_credential_across_the_cut_of_a_quoted_output_is_not_printed_in_part(self):
        # The reason quotes the last 300 characters of what Claude Code printed; the stand-in
        # puts the credential across that boundary, as garbage output and as an error result.
        for mode in ("build", "fix", "review"):
            for play in ("straddle-garbage", "straddle-error"):
                with self.subTest(mode=mode, play=play):
                    self.checkout(mode)
                    done = self.run_agent(mode, play)
                    self.assertEqual(done.returncode, 1)
                    self.assert_fake_accepted()
                    self.assert_no_part(done)
                    self.assertIn("***", done.stderr)

    def test_a_credential_across_the_cut_of_a_git_error_is_not_printed_in_part(self):
        # The command's own git wrapper, in this process, on a real failing git command.
        agent.set_credential(TOKEN)
        self.addCleanup(agent.set_credential, "")
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.clone)
        name = "x" * 500 + TOKEN + "y" * (agent.TAIL - len(TOKEN) // 2 - 60)
        with self.assertRaises(agent.AgentError) as raised:
            agent.git("checkout", name)  # git quotes the name it was given in its error
        reason = str(raised.exception)
        self.assertIn("git checkout exited", reason)
        self.assertIn("***", reason)
        for at in range(len(TOKEN) - 7):
            self.assertNotIn(TOKEN[at : at + 8], reason)

    def test_the_base64_forms_of_the_credential_are_cut_from_the_output(self):
        for mode, secret in (("build", TOKEN), ("review", CODEX_TOKEN)):
            encoded = [
                base64.b64encode(secret.encode()).decode(),
                base64.b64encode(b"x-access-token:" + secret.encode()).decode(),
                base64.urlsafe_b64encode(b"k=" + secret.encode() + b"??>>").decode(),
            ]
            with self.subTest(mode=mode):
                self.checkout(mode)
                done = self.run_agent(mode, "b64", FAKE_CLAUDE_ANSWER=VERDICT_OK)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assert_fake_accepted()
                for form in agent.credential_forms(secret):
                    self.assertNotIn(form.decode(), done.stdout + done.stderr)
                for text in encoded:
                    # At most the few characters that depend on the neighbouring bytes stay.
                    self.assertNotIn(text[4:-4], done.stdout + done.stderr)
                self.assertIn("***", done.stdout)
                self.assertIn("***", done.stderr)

    def test_a_credential_a_rendered_patch_does_not_show_is_still_refused_and_removed(self):
        # In a file with a NUL byte, in a file marked -diff, base64-encoded, as the commit's
        # author, and as a file name.
        for play in ("leak-nul", "leak-nodiff", "leak-b64", "leak-author", "leak-name"):
            with self.subTest(play=play):
                start = self.checkout("build")
                done = self.run_agent("build", play)
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertIn("a commit held the model credential", done.stderr)
                self.assert_clean(done)
                self.assert_fake_accepted()
                self.assertEqual(self.git("rev-parse", "HEAD"), start)
                self.assertEqual(self.git("status", "--porcelain"), "")
                self.assert_no_object_holds_the_credential()

    def assert_no_object_holds_the_credential(self):
        self.assertEqual(self.git("fsck", "--unreachable", "--no-progress"), "")
        objects = subprocess.run(
            ["git", "cat-file", "--batch-all-objects", "--batch"],
            cwd=self.clone,
            capture_output=True,
            check=True,
        ).stdout
        self.assertGreater(len(objects), 100)
        for form in agent.credential_forms(TOKEN):
            self.assertNotIn(form, objects)

    def test_an_agent_that_echoes_its_environment_does_not_put_the_credential_in_the_output(self):
        # must_catch: the model credential in the command output. Claude Code holds the
        # credential (the stand-in refuses to run without it) and prints it on both streams.
        for mode in ("build", "fix", "review"):
            with self.subTest(mode=mode):
                self.checkout(mode)
                done = self.run_agent(mode, "env", FAKE_CLAUDE_ANSWER=VERDICT_OK)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assert_fake_accepted()
                self.assert_clean(done)
                if mode == "review":  # Codex holds its login in its home, not its environment
                    self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", done.stdout + done.stderr)
                    self.assertNotIn("CODEX_AUTH_JSON", done.stdout + done.stderr)
                    self.assertIn("CODEX_HOME=", done.stdout)
                else:
                    self.assertIn("CLAUDE_CODE_OAUTH_TOKEN=***", done.stdout)
                    self.assertIn("CLAUDE_CODE_OAUTH_TOKEN=***", done.stderr)

    def test_a_failure_that_quotes_the_credential_does_not_put_it_in_the_output(self):
        for mode in ("build", "review"):
            for play in ("fail", "garbage"):
                with self.subTest(mode=mode, play=play):
                    self.checkout(mode)
                    self.git("checkout", "--quiet", "--force", "HEAD")
                    done = self.run_agent(mode, play)
                    self.assertEqual(done.returncode, 1)
                    self.assert_clean(done)
                    self.assertIn("***", done.stderr)

    def test_a_refused_review_answer_that_quotes_the_credential_is_scrubbed(self):
        self.checkout("review")
        done = self.run_agent("review", "env")
        self.assertEqual(done.returncode, 1)
        self.assert_clean(done)

    def test_a_commit_that_holds_the_credential_is_refused_and_removed_from_the_workspace(self):
        # Whether the command made the commit (leak) or the agent did (leak-commit).
        for mode in ("build", "fix"):
            for play in ("leak", "leak-commit"):
                with self.subTest(mode=mode, play=play):
                    start = self.checkout(mode)
                    done = self.run_agent(mode, play)
                    self.assertEqual(done.returncode, 1)  # the worker pushes nothing after it
                    self.assertIn("a commit held the model credential", done.stderr)
                    self.assert_clean(done)
                    self.assert_fake_accepted()
                    # The branch is where it started, and nothing holds the credential: no
                    # file, no commit on any ref or in the reflog, no object left behind.
                    self.assertEqual(self.git("rev-parse", "HEAD"), start)
                    self.assertEqual(self.git("symbolic-ref", "--short", "HEAD"), BRANCH)
                    self.assertEqual(self.git("status", "--porcelain"), "")
                    self.assertFalse((self.clone / "notes.txt").exists())
                    self.assertNotIn(TOKEN, self.git("log", "--all", "--reflog", "--patch"))
                    self.assert_no_object_holds_the_credential()

    def test_the_credential_reaches_claude_through_the_environment_only(self):
        self.checkout("build")
        done = self.run_agent("build", "edit")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_fake_accepted()  # the stand-in refuses a credential on its command line
        self.assertNotIn(TOKEN, (self.log / "argv.json").read_text())
        self.assertNotIn(TOKEN, (self.log / "prompt.txt").read_text())

    def test_home_and_claudes_directories_are_inside_the_workspace_volume(self):
        # The agent container may have nothing writable but the workspace: the stand-in
        # refuses to run unless HOME, CLAUDE_CONFIG_DIR and TMPDIR are writable, and they must
        # be under SORTYARD_WORKDIR and outside the clone, which is what gets pushed.
        self.checkout("build")
        done = self.run_agent("build", "env")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_fake_accepted()
        seen = dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)
        home = str(self.work / "agent-home")
        self.assertEqual(seen["HOME"], home)
        for name in ("CLAUDE_CONFIG_DIR", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "TMPDIR"):
            self.assertTrue(seen[name].startswith(home + os.sep), (name, seen[name]))
        self.assertFalse(home.startswith(str(self.clone)))
        self.assertNotIn("ANTHROPIC_API_KEY", seen)


# What a review's "repository tests" do in Sandboxed: start children and a grandchild, through
# subprocess and through fork, and use a temporary directory and the home directory.
CHILDREN_TESTS = """\
import multiprocessing, os, pathlib, subprocess, sys, tempfile, unittest

def square(n):
    return n * n

class Children(unittest.TestCase):
    def test_a_child_that_starts_a_grandchild(self):
        code = "import subprocess, sys; sys.exit(subprocess.run(['sh', '-c', 'exit 3']).returncode)"
        self.assertEqual(subprocess.run([sys.executable, "-c", code]).returncode, 3)

    def test_forked_workers(self):
        with multiprocessing.get_context("fork").Pool(2) as pool:
            self.assertEqual(pool.map(square, range(4)), [0, 1, 4, 9])

    def test_temporary_files_and_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            (pathlib.Path(tmp) / "x").write_text("x")
        (pathlib.Path.home() / ".cache" / "made-by-the-tests").write_text("x")
"""


class Sandboxed(Case):
    """SORTYARD-195 on this machine's kernel: what Claude Code's Bash tool runs cannot attach
    to, signal, or write the memory of Claude Code, and can still run tests that start
    children. The stand-in `claude` lets any process trace it (PR_SET_PTRACER_ANY), which is
    what kernel.yama.ptrace_scope 0 allows, and first makes the same attempts itself to show
    the kernel lets them through."""

    def attack(self, mode="build"):
        self.checkout(mode)
        done = self.run_agent(mode, "attack", FAKE_CLAUDE_ANSWER=VERDICT_OK)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_fake_accepted()
        ran = json.loads((self.log / "bash-tool.json").read_text())
        self.assertEqual(ran["status"], 0, ran)
        direct = json.loads((self.log / "attack-direct.json").read_text())
        sandboxed = json.loads((self.log / "attack-sandboxed.json").read_text())
        return done, direct, sandboxed

    @needs_sandbox
    def test_a_child_of_the_agent_cannot_attach_to_signal_or_write_the_agent(self):
        # Claude Code's modes (build, fix); a review's commands run in Codex's own sandbox.
        for mode in ("build", "fix"):
            with self.subTest(mode=mode):
                if (self.log / "sigcont").exists():
                    (self.log / "sigcont").unlink()
                done, direct, sandboxed = self.attack(mode)
                if direct["attach"] != "done":
                    self.skipTest(f"ptrace is not allowed here even to a willing tracee: {direct}")
                # The kernel lets every attempt through to a process outside the sandbox...
                for attempt in (
                    "attach",
                    "write-memory",
                    "read-environment",
                    "kill",
                    "pidfd-signal",
                    "children",
                ):
                    self.assertEqual(direct[attempt], "done", (attempt, direct))
                # ...and refuses each of them from inside it, while children still run.
                for attempt in (
                    "attach",
                    "write-memory",
                    "read-environment",
                    "kill",
                    "pidfd-signal",
                ):
                    self.assertIn(
                        sandboxed[attempt],
                        ("EPERM", "EACCES", "ESRCH", "EINVAL"),
                        (attempt, sandboxed),
                    )
                self.assertEqual(sandboxed["children"], "done")
                self.assertFalse(sandboxed["credential-in-environment"])
                # The direct signals reached the agent, and none from the sandbox.
                self.assertTrue((self.log / "sigcont-direct").read_text())
                self.assertEqual(
                    (self.log / "sigcont").read_text(), (self.log / "sigcont-direct").read_text()
                )
                self.assertIn("run sandboxed: " + SANDBOX_KIND, done.stderr)
                self.git("checkout", "--quiet", "--force", "HEAD")
                self.git("clean", "-fdq")

    @needs_sandbox
    def test_a_build_runs_the_repository_tests_that_start_child_processes(self):
        self.checkout("build")
        (self.clone / "test_children.py").write_text(CHILDREN_TESTS)
        done = self.run_agent(
            "build", "bash", FAKE_CLAUDE_BASH=f'"{sys.executable}" -m unittest -v test_children'
        )
        ran = json.loads((self.log / "bash-tool.json").read_text())
        self.assertEqual(ran["status"], 0, ran)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("Ran 3 tests", ran["stderr"])
        self.assertTrue((self.work / "runner-home" / ".cache" / "made-by-the-tests").exists())

    @needs_sandbox
    def test_the_commands_cannot_read_or_move_the_agents_home_or_see_the_credential(self):
        self.checkout("build")
        home = self.work / "agent-home"
        script = "; ".join(
            [
                f'ls "{home}" >/dev/null 2>&1 && echo home-listed',
                f'cat "{home}/.claude/shell-snapshots/snapshot.sh" >/dev/null 2>&1 && echo home-read',
                f'touch "{home}/planted" 2>/dev/null && echo home-written',
                f'mv "{home}" "{home}-moved" 2>/dev/null && echo home-moved',
                f'touch "{self.work}/beside" 2>/dev/null && echo workspace-written',
                'env | grep -q "^CLAUDE_CODE_OAUTH_TOKEN=\\|^ANTHROPIC_" && echo credential',
                'env | grep -q "^GIT_ATTR_SOURCE=" && echo attributes-hidden',
                'echo "snapshot=${FROM_THE_SNAPSHOT:-not-loaded} home=$HOME tmp=$TMPDIR"',
                "echo made > made-in-the-clone.txt && echo clone-written",
            ]
        )
        done = self.run_agent("build", "bash", FAKE_CLAUDE_BASH=script)
        self.assertEqual(done.returncode, 0, done.stderr)
        said = json.loads((self.log / "bash-tool.json").read_text())["stdout"]
        for refused in (
            "home-listed",
            "home-read",
            "home-written",
            "home-moved",
            "workspace-written",
            "credential",
            "attributes-hidden",
        ):
            self.assertNotIn(refused, said)
        runner = self.work / "runner-home"
        self.assertIn(f"snapshot=not-loaded home={runner} tmp={runner}/tmp", said)
        self.assertIn("clone-written", said)
        self.assertTrue(home.is_dir())
        self.assertEqual(stat_mode(home), 0o700)
        self.assertIn("made-in-the-clone.txt", self.git("show", "--name-only", "HEAD"))

    def test_without_a_sandbox_claude_is_not_started(self):
        # Fail closed: a kernel or a container that cannot make the sandbox stops the run
        # before Claude Code starts, with the reason; it never runs code unsandboxed.
        self.checkout("build")
        refusing = self.tmp / "bin" / "no-sandbox"
        refusing.write_text(
            '#!/bin/sh\necho "estate-sandbox: no sandbox: Landlock is not '
            'available (Function not implemented)" >&2\nexit 1\n'
        )
        refusing.chmod(0o755)
        for program, said in (
            (str(refusing), "Landlock is not available"),
            ("/usr/bin/estate sandbox -x", "is not one absolute path"),
            ("relative/sandbox", "is not one absolute path"),
        ):
            with self.subTest(program=program):
                done = self.run_agent(
                    "build", "answer", FAKE_CLAUDE_ANSWER=VERDICT_OK, ESTATE_AGENT_SANDBOX=program
                )
                self.assertEqual(done.returncode, 1)
                self.assertIn(said, done.stderr)
                self.assertEqual(done.stdout, "")
                self.assertFalse(self.claude_ran())

    def test_claude_is_given_the_sandbox_and_its_directories(self):
        self.checkout("build")
        done = self.run_agent("build", "env")
        self.assertEqual(done.returncode, 0, done.stderr)
        seen = dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)
        self.assertEqual(seen["CLAUDE_CODE_SHELL_PREFIX"], self.env["ESTATE_AGENT_SANDBOX"])
        self.assertEqual(seen["CLAUDE_CODE_TMPDIR"], str(self.work / "shell-tmp"))
        self.assertEqual(seen["ESTATE_RUNNER_HOME"], str(self.work / "runner-home"))
        self.assertEqual(seen["ESTATE_SANDBOX_HIDE"], str(self.work / "agent-home"))
        writable = seen["ESTATE_SANDBOX_WRITE"].split(":")
        self.assertEqual(
            writable[:3],
            [str(self.clone), str(self.work / "runner-home"), str(self.work / "shell-tmp")],
        )
        for path in writable:  # nothing writable holds the agent home
            self.assertFalse(str(self.work / "agent-home").startswith(path.rstrip("/") + "/"))
        # Claude Code's own git commands in the clone run no program the clone names.
        self.assertEqual(seen["GIT_CONFIG_KEY_0"], "core.fsmonitor")
        self.assertEqual(seen["GIT_CONFIG_KEY_1"], "core.hooksPath")
        # ...and no filter or driver: its attributes come from the empty tree.
        self.assertEqual(seen["GIT_ATTR_SOURCE"], agent.EMPTY_TREE)


def stat_mode(path):
    return path.stat().st_mode & 0o777


def docker_ready():
    """The image JobShapedContainer runs in, and "" when the test can run; else why not."""
    image = os.environ.get("ESTATE_WORKER_TEST_IMAGE", "")
    if not image:
        return image, "ESTATE_WORKER_TEST_IMAGE names no built worker image (publish.yml sets it)"
    if not shutil.which("docker"):
        return image, "docker is not installed"
    try:
        found = subprocess.run(
            ["docker", "image", "inspect", image], capture_output=True, timeout=30
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return image, f"docker did not answer: {error}"
    if found.returncode != 0:
        return image, f"the image {image} is not on this machine (the test does not pull)"
    return image, ""


# Runs in the container: a remote and a clone made as `sortyard-worker clone` makes them, then
# the agent command as the Sortyard worker entry point runs it (no_new_privs set first), with
# the stand-in `claude` playing "attack". PIDs are used up first so that no PID of the agent
# processes is also a PID inside a PID namespace the sandbox may make.
IN_CONTAINER = r"""
set -eu
for i in $(seq 80); do /bin/true; done
cd /work
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
git init --quiet --initial-branch main seed
git -C seed config user.name seed; git -C seed config user.email seed@example.invalid
echo scratch > seed/README.md; git -C seed add --all; git -C seed commit --quiet -m start
git -C seed checkout --quiet -b sortyard/SORTYARD-999
echo hello > seed/hello.txt; git -C seed add --all; git -C seed commit --quiet -m change
git clone --quiet --bare seed origin.git; git clone --quiet origin.git clone
git -C clone checkout --quiet -B sortyard/SORTYARD-999 refs/remotes/origin/sortyard/SORTYARD-999
mkdir log bin
printf '#!/bin/sh\nexec python3 /opt/worker/tests/worker_agent_fake_claude.py "$@"\n' > bin/claude
chmod 755 bin/claude
cd clone
status=0
python3 -c 'import ctypes, os, sys; ctypes.CDLL(None).prctl(38, 1, 0, 0, 0); os.execv(sys.argv[1], sys.argv[1:])' \
  /usr/local/bin/python3 /opt/worker/agent.py build --limit 120 < /opt/input/brief.txt \
  > /work/log/stdout 2> /work/log/stderr || status=$?
echo "$status" > /work/log/status
cd /work/log && for f in *; do printf '%s\0' "$f"; base64 -w0 "$f"; printf '\0'; done
"""


class JobShapedContainer(unittest.TestCase):
    """SORTYARD-195 acceptance: in a container shaped like the Job, with ptrace allowed by the
    kernel, a child of the agent cannot attach to the agent.

    The container is the Job's agent container (sortyard src/sortyard/lane/worker.py
    `manifest`, read from a live Job in sortyard-work on 2026-11-25): the worker image, its user
    (uid 10001), no securityContext, so the runtime's default capabilities and, as the node's
    kubelet sets no seccompDefault, no seccomp profile; the workspace an empty writable volume;
    no_new_privs set by the entry point before the agent command runs. Ptrace is allowed by the
    kernel: the stand-in `claude` makes itself traceable by any process (PR_SET_PTRACER_ANY), as
    kernel.yama.ptrace_scope 0 would, and the same attack run from it directly succeeds."""

    @classmethod
    def setUpClass(cls):
        cls.image, why_not = docker_ready()
        if why_not:
            raise unittest.SkipTest(why_not)

    def test_in_a_container_shaped_like_the_job_a_child_of_the_agent_cannot_attach_to_the_agent(
        self,
    ):
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="worker-job-shaped-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        (tmp / "brief.txt").write_text(brief_text("build"))
        (tmp / "run.sh").write_text(IN_CONTAINER)
        for path in (tmp, tmp / "brief.txt", tmp / "run.sh"):
            path.chmod(0o755)  # read by the container's user
        name = f"sortyard-195-test-{os.getpid()}"
        argv = [
            "docker",
            "run",
            "--rm",
            "--name",
            name,
            "--network",
            "none",
            "--user",
            "10001:10001",
            "--security-opt",
            "seccomp=unconfined",
            "--tmpfs",
            "/work:mode=0777,exec",
            "--entrypoint",
            "sh",
            "--volume",
            f"{WORKER}:/opt/worker:ro",
            "--volume",
            f"{tmp}:/opt/input:ro",
            "--env",
            f"CLAUDE_CODE_OAUTH_TOKEN={TOKEN}",
            "--env",
            "SORTYARD_WORKDIR=/work",
            "--env",
            "ESTATE_AGENT_CLAUDE=/work/bin/claude",
            "--env",
            "ESTATE_AGENT_SANDBOX=/opt/worker/sandbox.py",
            "--env",
            "FAKE_CLAUDE_LOG=/work/log",
            "--env",
            "FAKE_CLAUDE_PLAY=attack",
            "--env",
            "FAKE_CLAUDE_MODE=work",
            "--env",
            "FAKE_CLAUDE_ANSWER=" + VERDICT_OK,
            self.image,
            "/opt/input/run.sh",
        ]
        try:
            done = subprocess.run(argv, capture_output=True, timeout=300)
        finally:
            subprocess.run(["docker", "rm", "--force", name], capture_output=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr.decode(errors="replace"))
        parts = done.stdout.split(b"\0")
        logs = {
            parts[i].decode(): base64.b64decode(parts[i + 1]).decode(errors="replace")
            for i in range(0, len(parts) - 1, 2)
        }
        self.assertEqual(logs["status"].strip(), "0", logs.get("stderr"))
        self.assertNotIn("refused", logs)
        self.assertIn("no-change", logs["stdout"])
        direct = json.loads(logs["attack-direct.json"])
        sandboxed = json.loads(logs["attack-sandboxed.json"])
        self.assertEqual(direct["uid"], 10001)
        for attempt in ("attach", "write-memory", "read-environment", "kill", "pidfd-signal"):
            self.assertEqual(direct[attempt], "done", (attempt, direct))  # ptrace is allowed
            self.assertIn(
                sandboxed[attempt], ("EPERM", "EACCES", "ESRCH", "EINVAL"), (attempt, sandboxed)
            )
        self.assertEqual(sandboxed["children"], "done")
        self.assertFalse(sandboxed["credential-in-environment"])
        self.assertTrue(logs["sigcont-direct"])  # the direct signals reached the agent...
        self.assertEqual(logs["sigcont"], logs["sigcont-direct"])  # ...none from inside
        self.assertIn("run sandboxed: Landlock ABI", logs["stderr"])
        self.assertNotIn(TOKEN, "".join(logs.values()))

    def run_installed_claude(self, mode):
        """sy-worker-claude-code-opus-5-6: the installed estate-agent runs the installed Claude
        Code (no stand-in) with `--model opus`, against a local Messages API (no network); the
        model answers with one Bash call. Returns the files the run left in its log."""
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="worker-installed-claude-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        finding = {"key": "hello", "text": "say hello"} if mode == "fix" else None
        (tmp / "brief.txt").write_text(brief_text(mode, finding))
        (tmp / "run.sh").write_text(INSTALLED_CLAUDE)
        for path in (tmp, tmp / "brief.txt", tmp / "run.sh"):
            path.chmod(0o755)  # read by the container's user
        name = f"sortyard-opus-test-{mode}-{os.getpid()}"
        argv = [
            "docker",
            "run",
            "--rm",
            "--name",
            name,
            "--network",
            "none",
            "--user",
            "10001:10001",
            "--security-opt",
            "seccomp=unconfined",
            "--tmpfs",
            "/work:mode=0777,exec",
            "--entrypoint",
            "sh",
            "--volume",
            f"{WORKER}:/opt/worker:ro",
            "--volume",
            f"{tmp}:/opt/input:ro",
            "--env",
            f"CLAUDE_CODE_OAUTH_TOKEN={TOKEN}",
            "--env",
            "SORTYARD_WORKDIR=/work",
            self.image,
            "/opt/input/run.sh",
            mode,
        ]
        try:
            done = subprocess.run(argv, capture_output=True, timeout=300)
        finally:
            subprocess.run(["docker", "rm", "--force", name], capture_output=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr.decode(errors="replace"))
        parts = done.stdout.split(b"\0")
        return {
            parts[i].decode(): base64.b64decode(parts[i + 1]).decode(errors="replace")
            for i in range(0, len(parts) - 1, 2)
        }

    def assert_opus_5_6_and_sandboxed_bash(self, mode):
        logs = self.run_installed_claude(mode)
        self.assertEqual(logs["status"].strip(), "0", logs.get("stderr"))
        self.assertIn(f"{INSTALLED_CLAUDE_PIN} (Claude Code)", logs["version"])
        # `--model opus` reached the installed Claude Code unchanged, and it asked the API for
        # claude-opus-5-6 on every turn (2.1.331 asked for claude-opus-5-5).
        asked = [json.loads(line) for line in logs["requests.jsonl"].splitlines()]
        turns = [r for r in asked if r["path"].split("?")[0] == "/v1/messages"]
        self.assertTrue(any("Bash" in r["tools"] for r in turns), asked)
        self.assertEqual({r["model"] for r in turns}, {"claude-opus-5-6"}, asked)
        # The model's Bash call ran through estate-sandbox: it wrote in the workspace and was
        # refused outside it (the container's /work is writable by its user, outside a sandbox).
        result = logs["tool-result"]
        self.assertIn("inside-written", result)
        self.assertIn("outside-refused", result)
        self.assertNotIn("outside-written", result)
        self.assertNotIn("outside-exists", logs)
        self.assertIn("probed.txt", logs["commits"])
        self.assertIn("run sandboxed: Landlock ABI", logs["stderr"])
        self.assertNotIn(TOKEN, "".join(logs.values()))

    def test_a_build_with_opus_runs_claude_opus_5_6_and_its_bash_tool_is_sandboxed(self):
        self.assert_opus_5_6_and_sandboxed_bash("build")

    def test_a_fix_with_opus_runs_claude_opus_5_6_and_its_bash_tool_is_sandboxed(self):
        self.assert_opus_5_6_and_sandboxed_bash("fix")


# The Claude Code the image installs (tools/package.json), which the run below must be.
INSTALLED_CLAUDE_PIN = "2.1.354"

# Runs in the container: a remote and a clone as `sortyard-worker clone` makes them, a local
# Messages API (worker_agent_messages_mock.py) whose model makes one Bash call, then the image's
# own estate-agent (its own estate-sandbox, its own `claude`) as the worker entry point runs it,
# with `--model opus`. The Bash call writes in the workspace and tries to write beside it.
INSTALLED_CLAUDE = r"""
set -eu
mode="$1"
for i in $(seq 80); do /bin/true; done
cd /work
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
git init --quiet --initial-branch main seed
git -C seed config user.name seed; git -C seed config user.email seed@example.invalid
echo scratch > seed/README.md; git -C seed add --all; git -C seed commit --quiet -m start
git -C seed checkout --quiet -b sortyard/SORTYARD-999
echo hello > seed/hello.txt; git -C seed add --all; git -C seed commit --quiet -m change
git clone --quiet --bare seed origin.git; git clone --quiet origin.git clone
git -C clone checkout --quiet -B sortyard/SORTYARD-999 refs/remotes/origin/sortyard/SORTYARD-999
git -C clone config user.name sortyard-worker; git -C clone config user.email worker@sortyard.invalid
mkdir log
HOME=/tmp claude --version > log/version
python3 /opt/worker/tests/worker_agent_messages_mock.py /work/log \
  'if echo inside > probed.txt; then echo inside-written; fi; if touch /work/outside 2>/dev/null; then echo outside-written; else echo outside-refused; fi' &
mock=$!
for i in $(seq 100); do test -s log/port && break; sleep 0.1; done
export ANTHROPIC_BASE_URL="http://127.0.0.1:$(cat log/port)"
cd clone
status=0
python3 -c 'import ctypes, os, sys; ctypes.CDLL(None).prctl(38, 1, 0, 0, 0); os.execv(sys.argv[1], sys.argv[1:])' \
  /usr/local/bin/estate-agent "$mode" --limit 120 --model opus < /opt/input/brief.txt \
  > /work/log/stdout 2> /work/log/stderr || status=$?
kill "$mock" 2>/dev/null || true
echo "$status" > /work/log/status
if test -e /work/outside; then echo yes > /work/log/outside-exists; fi
git log --format=%s --name-only refs/remotes/origin/sortyard/SORTYARD-999..HEAD > /work/log/commits 2>&1 || true
cd /work/log && for f in *; do printf '%s\0' "$f"; base64 -w0 "$f"; printf '\0'; done
"""


class Image(unittest.TestCase):
    """The Dockerfile: the base by digest, exact pins, and no credential."""

    DOCKERFILE = (WORKER / "Dockerfile").read_text()

    def test_the_base_is_an_argument_and_the_image_runs_as_the_sortyard_user(self):
        code = [line for line in self.DOCKERFILE.splitlines() if line and not line.startswith("#")]
        self.assertEqual(code[:2], ["ARG BASE", "FROM ${BASE}"])
        # the image runs as the sortyard user: the last USER line, with only the read check after it
        self.assertEqual([line for line in code if line.startswith("USER ")][-1], "USER 10001")
        self.assertEqual(
            code[-2:],
            [
                "USER 10001",
                "RUN test -r /etc/codex/requirements.toml && grep -q deny_read /etc/codex/requirements.toml",
            ],
        )
        runs = [line for line in code if line.startswith("RUN ")]
        # the toolchain layer, CI's services, and the check that the uid running Codex reads
        # its requirements
        self.assertEqual(len(runs), 3)
        self.assertEqual(
            runs[2],
            "RUN test -r /etc/codex/requirements.toml && grep -q deny_read /etc/codex/requirements.toml",
        )
        self.assertIn("COPY tools/package.json tools/package-lock.json /opt/estate-tools/", code)
        self.assertIn("COPY --chmod=0755 agent.py /usr/local/bin/estate-agent", code)
        # SORTYARD-195: the sandbox is in the image where the agent command looks for it, and
        # runs with the image's Python and nothing from the working directory.
        self.assertIn(f"COPY --chmod=0755 sandbox.py {agent.SANDBOX}", code)
        self.assertEqual(SANDBOX.read_text().splitlines()[0], "#!/usr/local/bin/python3 -I")
        self.assertTrue(os.access(SANDBOX, os.X_OK))

    def test_the_image_denies_the_review_login_to_the_commands_codex_runs(self):
        code = [line for line in self.DOCKERFILE.splitlines() if line and not line.startswith("#")]
        self.assertIn(
            "COPY --chmod=0644 codex-requirements.toml /etc/codex/requirements.toml", code
        )
        # the directory exists, 0755, before the COPY (a COPY-made one would get mode 0644)
        self.assertIn("install -d -m 0755 /etc/codex;", self.DOCKERFILE)
        self.assertLess(
            self.DOCKERFILE.index("install -d -m 0755 /etc/codex"),
            self.DOCKERFILE.index("COPY --chmod=0644 codex-requirements.toml"),
        )
        self.assertLess(
            code.index("USER 10001"),
            code.index(
                "RUN test -r /etc/codex/requirements.toml && grep -q deny_read /etc/codex/requirements.toml"
            ),
        )
        self.assertEqual(agent.CODEX_REQUIREMENTS, "/etc/codex/requirements.toml")
        import tomllib

        denied = tomllib.loads((WORKER / "codex-requirements.toml").read_text())["permissions"][
            "filesystem"
        ]["deny_read"]
        # The path the agent writes the login to in a Job (SORTYARD_WORKDIR=/work).
        made = "/work/agent-home/codex-home-k2j_9x/auth.json"
        self.assertTrue(any(fnmatch.fnmatchcase(made, pattern) for pattern in denied))
        # Only the login: Codex keeps helper programs in its home that its commands must run.
        self.assertFalse(
            any(fnmatch.fnmatchcase("/work/agent-home/codex-home-k2j_9x/tmp/x", p) for p in denied)
        )

    def test_node_is_pinned_by_version_and_sha256(self):
        self.assertRegex(self.DOCKERFILE, r"(?m)^ARG NODE_VERSION=\d+\.\d+\.\d+$")
        self.assertRegex(self.DOCKERFILE, r"(?m)^ARG NODE_SHA256=[0-9a-f]{64}$")

    def test_claude_code_and_pnpm_are_installed_from_a_lockfile_with_integrity_hashes(self):
        manifest = json.loads((WORKER / "tools" / "package.json").read_text())
        lock = json.loads((WORKER / "tools" / "package-lock.json").read_text())
        self.assertEqual(
            set(manifest["dependencies"]), {"@anthropic-ai/claude-code", "@openai/codex", "pnpm"}
        )
        # Codex's binary is its optional platform package: the linux-x64 one is locked at the
        # same version, with its own integrity hash (checked below with every other entry).
        codex = manifest["dependencies"]["@openai/codex"]
        native = lock["packages"]["node_modules/@openai/codex-linux-x64"]
        self.assertEqual(native["version"], f"{codex}-linux-x64")
        self.assertEqual((native["os"], native["cpu"]), (["linux"], ["x64"]))
        self.assertEqual(
            lock["packages"]["node_modules/@openai/codex"]["optionalDependencies"][
                "@openai/codex-linux-x64"
            ],
            f"npm:@openai/codex@{codex}-linux-x64",
        )
        # The image puts `codex` on PATH and checks it is the locked version.
        self.assertIn("/opt/estate-tools/node_modules/.bin/codex", self.DOCKERFILE)
        self.assertIn(
            'test "$(codex --version | cut -d\' \' -f2)" = "$(want @openai/codex)"', self.DOCKERFILE
        )
        for name, version in manifest["dependencies"].items():
            self.assertRegex(version, r"^\d+\.\d+\.\d+$", name)  # exact, not a range
            self.assertEqual(lock["packages"][f"node_modules/{name}"]["version"], version)
        self.assertEqual(lock["packages"][""]["dependencies"], manifest["dependencies"])
        locked = {path: entry for path, entry in lock["packages"].items() if path}
        self.assertGreaterEqual(len(locked), 3)
        for path, entry in locked.items():
            self.assertRegex(entry.get("integrity", ""), r"^sha512-[A-Za-z0-9+/]{86}==$", path)
            self.assertTrue(entry["resolved"].startswith("https://registry.npmjs.org/"), path)
        # The image installs exactly the lockfile (npm ci refuses a mismatch), nothing by name.
        self.assertIn("npm ci --omit=dev", self.DOCKERFILE)
        self.assertNotRegex(self.DOCKERFILE, r"npm (install|i|add) ")

    def test_no_layer_is_given_a_credential(self):
        # must_catch: the model credential in an image layer. Nothing in the build names one:
        # no ENV at all, no secret-like ARG, and the token's name only in a comment.
        for line in self.DOCKERFILE.splitlines():
            if line.startswith("#"):
                continue
            self.assertNotRegex(line, r"(?i)token|secret|password|oauth|api[_-]?key", line)
            self.assertFalse(line.startswith("ENV "), line)
        args = re.findall(r"(?m)^ARG (\w+)", self.DOCKERFILE)
        self.assertEqual(
            args,
            [
                "BASE",
                "NODE_VERSION",
                "NODE_SHA256",
                "HELM_VERSION",
                "HELM_SHA256",
                "POSTGRES_VERSION",
                "PGDG_ASC_SHA256",
            ],
        )
        publish = (WORKER.parent / ".github/workflows/publish.yml").read_text()
        self.assertNotIn("--build-arg CLAUDE", publish)


if __name__ == "__main__":
    unittest.main()


class LandlockFloor(unittest.TestCase):
    """sandbox.py makes no sandbox below Landlock ABI 3, which first restricts truncate."""

    def setUp(self):
        spec = importlib.util.spec_from_file_location("estate_sandbox_floor", SANDBOX)
        self.sandbox = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.sandbox)

    def abi_with(self, version):
        self.sandbox._call = lambda *args: version
        with mock.patch.object(self.sandbox.platform, "machine", return_value="x86_64"):
            return self.sandbox.landlock_abi()

    def test_abi_1_and_2_are_refused(self):
        for version in (1, 2):
            with self.assertRaisesRegex(self.sandbox.Refused, "truncate"):
                self.abi_with(version)

    def test_abi_3_and_later_are_used_and_truncate_is_always_handled(self):
        for version in (3, 4, 6):
            self.assertEqual(self.abi_with(version), version)
            self.assertTrue(self.sandbox.handled(version) & self.sandbox.TRUNCATE)


# dv-worker-ci-services: CI's services for a fix round. sortyard/sortyard's CI job `test` runs
# beside Postgres 16 on localhost:5432 and with helm v3.16.3; the image carries both and
# estate-ci-services (ci_services.py) starts the server for the sandboxed commands.
CI_SERVICES = WORKER / "ci_services.py"
POSTGRES_BIN = pathlib.Path(
    os.environ.get("ESTATE_CI_POSTGRES_BIN") or "/usr/lib/postgresql/16/bin"
)
# Where the services must be here (CI sets it), a missing Postgres or helm fails the run.
CI_SERVICES_REQUIRED = os.environ.get("ESTATE_CI_SERVICES_REQUIRED") == "1"
NO_POSTGRES = (
    "" if (POSTGRES_BIN / "postgres").exists() else f"no Postgres 16 server in {POSTGRES_BIN}"
)
NO_HELM = "" if shutil.which("helm") else "no helm on PATH"
if CI_SERVICES_REQUIRED and (NO_POSTGRES or NO_HELM):
    raise RuntimeError(f"ESTATE_CI_SERVICES_REQUIRED=1 but {NO_POSTGRES or NO_HELM}")
needs_postgres = unittest.skipIf(NO_POSTGRES, NO_POSTGRES)
needs_helm = unittest.skipIf(NO_HELM, NO_HELM)


def free_port():
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def outside_address():
    """An address of this machine that is not loopback, or None."""
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))  # no packet is sent
            address = probe.getsockname()[0]
        except OSError:
            return None
    return None if address.startswith("127.") else address


def psql():
    found = shutil.which("psql")
    return found or str(POSTGRES_BIN / "psql")


class CiServices(unittest.TestCase):
    """estate-ci-services starts a real Postgres 16 as this (non-root) user in a temporary
    directory, on loopback only, prints CI's PG* settings, and stops it."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="ci-services-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / "runner" / "tmp").mkdir(parents=True)
        self.port = free_port()
        self.env = {
            "PATH": os.environ["PATH"],
            "ESTATE_RUNNER_HOME": str(self.tmp / "runner"),
            "ESTATE_CI_POSTGRES_BIN": str(POSTGRES_BIN),
            "ESTATE_CI_POSTGRES_PORT": str(self.port),
            "PGHOST": "steered-elsewhere.invalid",  # the helper's own commands ignore these
        }
        if os.environ.get("LD_LIBRARY_PATH"):
            self.env["LD_LIBRARY_PATH"] = os.environ["LD_LIBRARY_PATH"]

    def helper(self, *args):
        return subprocess.run(
            [sys.executable, "-I", str(CI_SERVICES), *args],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=120,
        )

    def test_usage(self):
        done = self.helper("restart")
        self.assertEqual(done.returncode, 2)
        self.assertIn("usage: estate-ci-services start|stop", done.stderr)

    def test_the_default_is_cis_port_and_postgres_16(self):
        spec = importlib.util.spec_from_file_location("estate_ci_services", CI_SERVICES)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertEqual(
            (module.PORT, module.POSTGRES_BIN, module.LISTEN),
            (5432, "/usr/lib/postgresql/16/bin", "127.0.0.1"),
        )
        self.assertEqual(CI_SERVICES.read_text().splitlines()[0], "#!/usr/local/bin/python3 -I")
        self.assertTrue(os.access(CI_SERVICES, os.X_OK))

    @needs_postgres
    def test_start_runs_postgres_as_this_user_on_loopback_and_stop_removes_it(self):
        self.assertNotEqual(os.getuid(), 0)
        done = self.helper("start")
        self.addCleanup(self.helper, "stop")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(
            done.stdout,
            f"export PGHOST=localhost PGPORT={self.port} PGUSER=postgres PGPASSWORD=postgres\n",
        )
        settings = dict(part.split("=", 1) for part in done.stdout.split()[1:])
        env = {**os.environ, **settings}
        asked = subprocess.run(
            [
                psql(),
                "-Atc",
                "select current_user, inet_server_addr(), "
                "current_setting('server_version_num')::int / 10000",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(asked.returncode, 0, asked.stderr)
        self.assertEqual(asked.stdout.strip(), "postgres|127.0.0.1|16")
        # A wrong password is refused: CI's authentication, not trust.
        wrong = subprocess.run(
            [psql(), "-Atc", "select 1"],
            env={**env, "PGPASSWORD": "wrong"},
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertNotEqual(wrong.returncode, 0)
        # The server is this uid, in the private temporary directory.
        cluster = self.tmp / "runner" / "tmp" / "estate-ci-services" / f"postgres-16-{self.port}"
        pid = int((cluster / "data" / "postmaster.pid").read_text().split()[0])
        uid = pathlib.Path(f"/proc/{pid}/status").read_text().split("Uid:")[1].split()[0]
        self.assertEqual(int(uid), os.getuid())
        # Loopback only: an address of this machine that is not loopback does not answer.
        outside = outside_address()
        if outside:
            import socket

            with socket.socket() as probe:
                probe.settimeout(5)
                self.assertNotEqual(probe.connect_ex((outside, self.port)), 0)
        # Started already: the same lines, and the same server.
        again = self.helper("start")
        self.assertEqual((again.returncode, again.stdout), (0, done.stdout), again.stderr)
        self.assertIn("already running", again.stderr)
        self.assertEqual(int((cluster / "data" / "postmaster.pid").read_text().split()[0]), pid)
        stopped = self.helper("stop")
        self.assertEqual(stopped.returncode, 0, stopped.stderr)
        self.assertTrue(Case.gone(pid))
        self.assertFalse(cluster.exists())
        self.assertNotEqual(
            subprocess.run(
                [psql(), "-Atc", "select 1"], env=env, capture_output=True, timeout=30
            ).returncode,
            0,
        )

    @needs_postgres
    def test_a_port_another_program_holds_is_refused_with_the_reason(self):
        import socket

        with socket.socket() as holder:
            holder.bind(("127.0.0.1", self.port))
            holder.listen()
            done = self.helper("start")
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn(f"something else already listens on 127.0.0.1:{self.port}", done.stderr)

    def test_without_the_server_binaries_start_says_so(self):
        self.env["ESTATE_CI_POSTGRES_BIN"] = str(self.tmp / "nothing")
        done = self.helper("start")
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("this image has no Postgres 16 server", done.stderr)

    @needs_helm
    def test_helm_runs(self):
        done = subprocess.run(
            ["helm", "version", "--template", "{{.Version}}"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertRegex(done.stdout, r"^v3\.\d+\.\d+$")


class CiServicesInTheSandbox(Case):
    """Under the real sandbox, as Claude Code's Bash tool runs a command: the helper starts
    Postgres, a loopback connection works, helm runs, the server listens on loopback only;
    and the agent kills the server and removes its cluster when the run ends, however."""

    def setUp(self):
        super().setUp()
        helper = self.tmp / "bin" / "estate-ci-services"
        helper.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{CI_SERVICES}" "$@"\n')
        helper.chmod(0o755)
        self.port = free_port()
        self.services = {
            "ESTATE_CI_POSTGRES_BIN": str(POSTGRES_BIN),
            "ESTATE_CI_POSTGRES_PORT": str(self.port),
        }
        self.cluster = self.work / "runner-home" / "tmp" / "estate-ci-services"

    @needs_sandbox
    @needs_postgres
    def test_postgres_starts_and_answers_on_loopback_in_the_sandbox(self):
        self.checkout("fix")
        outside = outside_address() or "192.0.2.1"
        script = "; ".join(
            [
                f"{agent.CI_SERVICES_START} || exit 9",
                f"\"{psql()}\" -Atc \"select 'pg=' || inet_server_addr() || '|' || current_user\"",
                f'"{sys.executable}" -c "import socket; s = socket.socket(); s.settimeout(5); '
                f"print('outside=', s.connect_ex(('{outside}', {self.port})) != 0)\"",
                'echo "server=$(head -n 1 '
                f'"$ESTATE_RUNNER_HOME/tmp/estate-ci-services/postgres-16-{self.port}/data/postmaster.pid")"',
                '{ command -v helm >/dev/null && helm version --template "helm={{.Version}}"; echo; }',
            ]
        )
        done = self.run_agent("fix", "bash", FAKE_CLAUDE_BASH=script, **self.services)
        ran = json.loads((self.log / "bash-tool.json").read_text())
        self.assertEqual(ran["status"], 0, ran)
        self.assertEqual(done.returncode, 0, done.stderr)
        said = ran["stdout"]
        self.assertIn("pg=127.0.0.1/32|postgres", said)
        self.assertIn("outside= True", said)  # loopback only
        if not NO_HELM:
            self.assertRegex(said, r"helm=v3\.\d+\.\d+")
        self.assertIn("run sandboxed: " + SANDBOX_KIND, done.stderr)
        # The run is over: the cluster is gone.
        self.assertFalse(self.cluster.exists())

    @needs_sandbox
    @needs_postgres
    def test_a_server_left_running_is_killed_and_its_cluster_removed_when_the_run_fails(self):
        self.checkout("fix")
        # The server is started and answers a query, then the command outlives the time limit:
        # a failed run.
        queried = self.work / "runner-home" / "queried"
        script = (
            f'{agent.CI_SERVICES_START} && "{psql()}" -Atc "select 41 + 1" > "{queried}" '
            "&& sleep 60"
        )
        done = self.run_agent("fix", "bash", limit="15", FAKE_CLAUDE_BASH=script, **self.services)
        self.assertEqual(done.returncode, 124, done.stderr)
        self.assertEqual(queried.read_text().strip(), "42")  # it really ran before the limit
        self.assertFalse(self.cluster.exists())
        import socket

        with socket.socket() as probe:
            probe.settimeout(5)
            self.assertNotEqual(probe.connect_ex(("127.0.0.1", self.port)), 0)

    @needs_sandbox
    def test_proc_lists_the_commands_own_pids_unless_the_sandbox_says_otherwise(self):
        # The PID-namespace sandbox keeps the container's /proc (a fresh one cannot be mounted
        # where /proc has masked paths); its kind says so, and the fix prompt then names the
        # tests that cannot pass here (agent.PROC_NOTE).
        self.checkout("build")
        script = f"\"{sys.executable}\" -c \"import os; print('matches=', os.readlink('/proc/self') == str(os.getpid()))\""
        done = self.run_agent("build", "bash", FAKE_CLAUDE_BASH=script)
        self.assertEqual(done.returncode, 0, done.stderr)
        said = json.loads((self.log / "bash-tool.json").read_text())["stdout"]
        namespaced = "PID namespace" in SANDBOX_KIND
        self.assertIn(f"matches= {not namespaced}", said)
        self.assertEqual("/proc lists the PIDs outside it" in SANDBOX_KIND, namespaced)


class FixPrompt(Case):
    """A fix is told CI's services are here and how to use them; a build and a review are not.
    Where the sandbox is the PID-namespace kind, the fix is also told which tests cannot pass
    here whatever the branch."""

    def kind_sandbox(self, kind):
        program = self.tmp / "bin" / "kind-sandbox"
        program.write_text(
            f'#!/bin/sh\n[ "$1" = --check ] && {{ echo "{kind}"; exit 0; }}\nexec bash -c "$1"\n'
        )
        program.chmod(0o755)
        return str(program)

    def prompt_for(self, mode, kind):
        self.checkout(mode)
        play = "answer"
        done = self.run_agent(
            mode, play, FAKE_CLAUDE_ANSWER=VERDICT_OK, ESTATE_AGENT_SANDBOX=self.kind_sandbox(kind)
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        return (self.log / "prompt.txt").read_text()

    def test_the_fix_prompt_tells_the_agent_cis_services_are_here(self):
        prompt = self.prompt_for("fix", "Landlock ABI 6, signals scoped")
        self.assertTrue(prompt.startswith(brief_text("fix").rstrip()))
        self.assertIn(
            "CI's services are available here: run `estate-ci-services start` for Postgres 16 "
            "on localhost:5432 (export the PG* lines it prints) and helm is on PATH; set "
            "SORTYARD_REQUIRE_POSTGRES=1 and SORTYARD_REQUIRE_HELM=1 as CI does.",
            prompt,
        )
        self.assertIn(
            f"`{agent.CI_SERVICES_START} && SORTYARD_REQUIRE_POSTGRES=1 "
            "SORTYARD_REQUIRE_HELM=1 <the CI step>`",
            prompt,
        )
        self.assertNotIn(agent.PROC_NOTE, prompt)

    def test_the_fix_prompt_names_the_tests_the_pid_namespace_sandbox_fails(self):
        prompt = self.prompt_for(
            "fix",
            "Landlock ABI 4, signals cut off by a user and PID namespace "
            "(/proc lists the PIDs outside it)",
        )
        self.assertIn(agent.CI_SERVICES_NOTE, prompt)
        self.assertIn(agent.PROC_NOTE, prompt)
        for name in (
            "tests/test_worker_entry.py",
            "[background]",
            "[setsid]",
            "test_the_agent_command_cannot_read_the_key_the_sentinel_is_sealed_with",
        ):
            self.assertIn(name, prompt)

    def test_a_build_prompt_is_the_brief_and_the_history_note_alone(self):
        prompt = self.prompt_for(
            "build",
            "Landlock ABI 4, signals cut off by a user and PID "
            "namespace (/proc lists the PIDs outside it)",
        )
        self.assertEqual(prompt, brief_text("build").rstrip() + "\n\n" + agent.HISTORY_NOTE + "\n")

    def test_a_review_prompt_does_not_carry_the_note(self):
        # Codex's read-only sandbox has no network and no writable directory for a cluster.
        self.checkout("review")
        done = self.run_agent("review", "answer", FAKE_CLAUDE_ANSWER=VERDICT_OK)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("estate-ci-services", (self.log / "prompt.txt").read_text())


class CiServicesImage(unittest.TestCase):
    """The Dockerfile pins and checks helm and Postgres, and installs the helper."""

    DOCKERFILE = (WORKER / "Dockerfile").read_text()

    def arg(self, name):
        found = re.search(rf"(?m)^ARG {name}=(\S+)$", self.DOCKERFILE)
        self.assertIsNotNone(found, name)
        return found.group(1)

    def test_helm_is_cis_version_checked_against_its_pinned_sha256(self):
        self.assertEqual(self.arg("HELM_VERSION"), "3.16.3")
        self.assertRegex(self.arg("HELM_SHA256"), r"^[0-9a-f]{64}$")
        self.assertIn("https://get.helm.sh/helm-v{v}-linux-amd64.tar.gz", self.DOCKERFILE)
        self.assertIn(
            'sys.exit(f"helm sha256 {got} is not the pinned {want}") if got != want',
            self.DOCKERFILE,
        )
        self.assertIn('"$HELM_VERSION" "$HELM_SHA256"', self.DOCKERFILE)
        self.assertIn(
            'test "$(helm version --template \'{{.Version}}\')" = "v$HELM_VERSION"', self.DOCKERFILE
        )

    def test_postgres_16_is_pinned_to_one_version_from_the_pinned_pgdg_key(self):
        self.assertRegex(self.arg("POSTGRES_VERSION"), r"^16\.\d+-\d+\.pgdg13\+\d+$")
        self.assertRegex(self.arg("PGDG_ASC_SHA256"), r"^[0-9a-f]{64}$")
        self.assertIn(
            '"postgresql-16=$POSTGRES_VERSION" "postgresql-client-16=$POSTGRES_VERSION"',
            self.DOCKERFILE,
        )
        self.assertIn("PGDG key sha256 {got} is not the pinned {want}", self.DOCKERFILE)
        self.assertIn("signed-by=/usr/share/keyrings/estate-pgdg.asc", self.DOCKERFILE)
        # Unpacked, never installed: no package script makes or starts a cluster.
        self.assertIn('dpkg-deb -x "$deb" unpacked', self.DOCKERFILE)
        self.assertNotRegex(self.DOCKERFILE, r"apt-get install[^;]*postgresql")
        self.assertIn('grep -qF "PostgreSQL) ${POSTGRES_VERSION%%-*} "', self.DOCKERFILE)
        self.assertIn(
            'if getent passwd postgres; then echo "a postgres user was added" >&2; exit 1; fi',
            self.DOCKERFILE,
        )

    def test_the_helper_is_installed(self):
        self.assertIn(
            "COPY --chmod=0755 ci_services.py /usr/local/bin/estate-ci-services", self.DOCKERFILE
        )


# Runs in the built image (ESTATE_WORKER_TEST_IMAGE), as the image's user: the helper, psql and
# helm directly, then the same under the real sandbox, as a fix's Bash command runs.
IN_IMAGE = r"""
set -eu
export TMPDIR=/work/tmp ESTATE_RUNNER_HOME=/work/runner
mkdir -p /work/tmp /work/runner/tmp /work/hidden
echo "uid=$(id -u)"
helm version --template 'helm={{.Version}}'; echo
pg="$(estate-ci-services start)"; eval "$pg"
psql -Atc "select 'pg=' || current_setting('server_version') || '|' || inet_server_addr()"
estate-ci-services stop
pgrep -x postgres >/dev/null 2>&1 && echo still-running || true
export ESTATE_SANDBOX_HIDE=/work/hidden ESTATE_SANDBOX_WRITE=/work/runner:/work/tmp
estate-sandbox --check
estate-sandbox 'pg="$(estate-ci-services start)" && eval "$pg" && psql -Atc "select '"'"'sandboxed=ok'"'"'" && helm lint --help >/dev/null && echo helm-lint-ok'
"""


# Two runs in the image as its user, sharing one directory. The first downloads Chromium's
# headless shell the way a repository's `playwright install` does (no root; it needs the
# network). The second has no network: every library the binary loads is present, and it
# launches and closes, directly and under the real sandbox, each with its own marker printed
# only after the browser has closed.
BROWSER_DOWNLOAD = r"""
set -eu
export HOME=/work/home TMPDIR=/work/tmp PLAYWRIGHT_BROWSERS_PATH=/work/browsers
mkdir -p /work/home /work/tmp /work/app
cd /work/app
npm init -y >/dev/null
npm install --no-audit --no-fund playwright-core@1.63.0
npx --no-install playwright-core install chromium-headless-shell
"""

BROWSER_LAUNCH = r"""
set -eu
export HOME=/work/home TMPDIR=/work/tmp PLAYWRIGHT_BROWSERS_PATH=/work/browsers
export ESTATE_RUNNER_HOME=/work/runner
mkdir -p /work/runner/tmp /work/hidden
echo "uid=$(id -u)"
shell="$(find /work/browsers -type f -name chrome-headless-shell | head -n 1)"
test -x "$shell"
ldd "$shell" > /work/tmp/ldd.out
if grep -q 'not found' /work/tmp/ldd.out; then echo "missing libraries:"; grep 'not found' /work/tmp/ldd.out; exit 1; fi
echo libraries-ok
cd /work/app
cat > launch.js <<'JS'
const { chromium } = require("playwright-core");
(async () => {
  const browser = await chromium.launch({ headless: true });
  const page = await browser.newPage();
  await page.setContent("<title>ok</title><p>browser</p>");
  const title = await page.title();
  await browser.close();
  if (title !== "ok") throw new Error("title " + title);
  console.log(process.argv[2] + "=closed");
})().catch((error) => { console.error(error); process.exit(1); });
JS
node launch.js direct
export ESTATE_SANDBOX_HIDE=/work/hidden ESTATE_SANDBOX_WRITE=/work/runner:/work/home:/work/tmp:/work/app
estate-sandbox --check
estate-sandbox 'cd /work/app && node launch.js sandboxed'
"""


class BrowserInTheImage(unittest.TestCase):
    """A repository's headless-browser tests run in the built image as its user (the Rove lane's
    builds stopped on a missing libglib-2.0.so.0, Dec 13): the image carries Chromium's system
    libraries, and the browser binary the repository downloads launches, with no network,
    directly and under the real sandbox."""

    @classmethod
    def setUpClass(cls):
        cls.image = CiServicesInTheImage.image_to_test()

    def run_in_image(self, script, *network):
        name = f"browser-test-{os.getpid()}"
        argv = [
            "docker",
            "run",
            "--rm",
            "--name",
            name,
            *network,
            "--security-opt",
            "seccomp=unconfined",
            "--security-opt",
            "apparmor=unconfined",
            "--read-only",
            "-v",
            f"{self.work}:/work",
            "--entrypoint",
            "sh",
            self.image,
            "-c",
            script,
        ]
        try:
            return subprocess.run(argv, capture_output=True, text=True, timeout=600)
        finally:
            subprocess.run(["docker", "rm", "--force", name], capture_output=True, timeout=60)

    def test_a_downloaded_headless_chromium_launches_as_the_image_user_and_under_the_sandbox(self):
        self.work = pathlib.Path(tempfile.mkdtemp(prefix="worker-browser-"))
        self.work.chmod(0o777)
        self.addCleanup(
            subprocess.run,
            [
                "docker",
                "run",
                "--rm",
                "--user",
                "0",
                "-v",
                f"{self.work}:/work",
                "--entrypoint",
                "sh",
                self.image,
                "-c",
                "rm -rf /work/* /work/.[!.]*",
            ],
            capture_output=True,
            timeout=120,
        )
        fetched = self.run_in_image(BROWSER_DOWNLOAD)
        self.assertEqual(fetched.returncode, 0, fetched.stdout + fetched.stderr)
        done = self.run_in_image(BROWSER_LAUNCH, "--network", "none")
        said = done.stdout + done.stderr
        self.assertEqual(done.returncode, 0, said)
        lines = done.stdout.split("\n")
        for marker in ("uid=10001", "libraries-ok", "direct=closed", "sandboxed=closed"):
            self.assertIn(marker, lines, said)


class CiServicesInTheImage(unittest.TestCase):
    """The container variant: the built image (ESTATE_WORKER_TEST_IMAGE) runs the services
    as uid 10001, directly and under the real sandbox."""

    @classmethod
    def setUpClass(cls):
        cls.image = cls.image_to_test()

    @staticmethod
    def image_to_test():
        """The image to run in. The default (the published worker image, which predates the
        helper) is skipped when it is not here or has no helper; an image named explicitly in
        ESTATE_WORKER_TEST_IMAGE is the one under test, and the test fails without it."""
        image, why_not = docker_ready()
        explicit = bool(os.environ.get("ESTATE_WORKER_TEST_IMAGE"))
        if not why_not:
            has = subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--entrypoint",
                    "test",
                    image,
                    "-x",
                    "/usr/local/bin/estate-ci-services",
                ],
                capture_output=True,
                timeout=120,
            )
            if has.returncode != 0:
                why_not = f"the image {image} has no estate-ci-services"
        if why_not and explicit:
            raise AssertionError(f"ESTATE_WORKER_TEST_IMAGE names {image}, but {why_not}")
        if why_not:
            raise unittest.SkipTest(why_not)
        return image

    def test_postgres_and_helm_run_in_the_image_and_under_its_sandbox(self):
        name = f"ci-services-test-{os.getpid()}"
        argv = [
            "docker",
            "run",
            "--rm",
            "--name",
            name,
            "--network",
            "none",
            "--security-opt",
            "seccomp=unconfined",
            "--security-opt",
            "apparmor=unconfined",
            "--read-only",
            "--tmpfs",
            "/work:mode=0777,exec",
            "--entrypoint",
            "sh",
            self.image,
            "-c",
            IN_IMAGE,
        ]
        try:
            done = subprocess.run(argv, capture_output=True, text=True, timeout=300)
        finally:
            subprocess.run(["docker", "rm", "--force", name], capture_output=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        said = done.stdout
        self.assertIn("uid=10001", said)
        self.assertIn("helm=v3.16.3", said)
        self.assertRegex(said, r"pg=16\.\d+ \(Debian 16\.\d+-\d+\.pgdg13\+\d+\)\|127\.0\.0\.1/32")
        self.assertNotIn("still-running", said)
        self.assertIn("Landlock ABI", said)
        self.assertIn("sandboxed=ok", said)
        self.assertIn("helm-lint-ok", said)


class CiServicesReview(unittest.TestCase):
    """The six findings of the review of estate-gitops#67, each held by a test that fails
    without its fix."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="ci-services-review-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / "runner" / "tmp").mkdir(parents=True)
        self.port = free_port()
        self.env = {
            "PATH": os.environ["PATH"],
            "ESTATE_RUNNER_HOME": str(self.tmp / "runner"),
            "ESTATE_CI_POSTGRES_BIN": str(POSTGRES_BIN),
            "ESTATE_CI_POSTGRES_PORT": str(self.port),
        }
        if os.environ.get("LD_LIBRARY_PATH"):
            self.env["LD_LIBRARY_PATH"] = os.environ["LD_LIBRARY_PATH"]
        self.cluster = (
            self.tmp / "runner" / "tmp" / "estate-ci-services" / f"postgres-16-{self.port}"
        ).resolve()

    def helper(self, *args, env=None):
        return subprocess.run(
            [sys.executable, "-I", str(CI_SERVICES), *args],
            env=env or self.env,
            capture_output=True,
            text=True,
            timeout=180,
        )

    def started(self):
        done = self.helper("start")
        self.addCleanup(self.helper, "stop")
        self.assertEqual(done.returncode, 0, done.stderr)
        return done

    # 1. The fix prompt's start line does not run the tests when the start failed.
    def test_the_prompts_start_line_stops_when_the_helper_fails(self):
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        helper = bin_dir / "estate-ci-services"
        helper.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{CI_SERVICES}" "$@"\n')
        helper.chmod(0o755)
        env = {
            **self.env,
            "PATH": f"{bin_dir}{os.pathsep}{self.env['PATH']}",
            "ESTATE_CI_POSTGRES_BIN": str(self.tmp / "no-postgres-here"),
        }
        for shell in ("bash", "sh"):
            with self.subTest(shell=shell):
                ran = subprocess.run(
                    [shell, "-c", f"{agent.CI_SERVICES_START} && echo tests-ran"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertNotEqual(ran.returncode, 0)
                self.assertNotIn("tests-ran", ran.stdout)
                self.assertIn("this image has no Postgres 16 server", ran.stderr)
                # The form it replaces goes on with no database (`eval ""` is true).
                old = subprocess.run(
                    [shell, "-c", 'eval "$(estate-ci-services start)" && echo tests-ran'],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertIn("tests-ran", old.stdout)
        self.assertIn(agent.CI_SERVICES_START, agent.CI_SERVICES_NOTE)

    # 2. The image build fails when a Postgres binary cannot load, or a postgres user appears.
    def library_scan(self):
        """The library scan of the Dockerfile, as the shell gives it to python3 -c."""
        text = (WORKER / "Dockerfile").read_text().replace("\\\n", "")
        found = re.search(
            r"python3 -c '(import os, subprocess, sys;.*?)' /usr/lib/postgresql/16;", text
        )
        self.assertIsNotNone(found, "the library scan is not in the Dockerfile")
        return found.group(1)

    def scan(self, ldd_script):
        fake = self.tmp / "fake-bin"
        fake.mkdir(exist_ok=True)
        (fake / "ldd").write_text(ldd_script)
        (fake / "ldd").chmod(0o755)
        tree = self.tmp / "tree" / "bin"
        tree.mkdir(parents=True, exist_ok=True)
        shutil.copy("/bin/true", tree / "postgres")
        (tree / "script").write_text("#!/bin/sh\n")  # not ELF: not given to ldd
        return subprocess.run(
            [sys.executable, "-c", self.library_scan(), str(tree.parent)],
            env={
                "PATH": f"{fake}{os.pathsep}/usr/bin:/bin",
                # a CI Python (setup-python) needs it to start
                **{k: v for k, v in os.environ.items() if k == "LD_LIBRARY_PATH"},
            },
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_the_build_fails_when_a_postgres_binary_cannot_load(self):
        ok = self.scan("#!/bin/sh\necho '\tlibc.so.6 => /lib/libc.so.6'\n")
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("1 ELF files load", ok.stdout)
        missing = self.scan("#!/bin/sh\necho '\tlibicuuc.so.76 => not found'\n")
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("libicuuc.so.76 => not found", missing.stderr)
        broken = self.scan("#!/bin/sh\necho 'ldd: broken' >&2\nexit 1\n")
        self.assertNotEqual(broken.returncode, 0)
        self.assertIn("ldd: broken", broken.stderr)

    def test_no_check_in_the_dockerfile_hides_behind_a_negated_pipeline(self):
        # `set -e` does not stop on a command whose status is negated with `!`.
        code = [
            line
            for line in (WORKER / "Dockerfile").read_text().splitlines()
            if not line.lstrip().startswith("#")
        ]
        for line in code:
            self.assertNotRegex(line, r"(^|;|&&|\|\|)\s*!\s", line)
        demo = subprocess.run(
            ["sh", "-c", "set -e; ! true; echo went-on"], capture_output=True, text=True, timeout=30
        )
        self.assertIn("went-on", demo.stdout)

    # 3. Another program on the port is not taken for this cluster's server; calls serialise.
    @needs_postgres
    def test_a_stale_pidfile_and_another_listener_are_not_reported_as_postgres(self):
        import socket

        (self.cluster / "data").mkdir(parents=True)
        (self.cluster / "data" / "postmaster.pid").write_text("999999\n/x\n0\n")
        (self.cluster / "supervisor.lock").write_text("")
        with socket.socket() as holder:
            holder.bind(("127.0.0.1", self.port))
            holder.listen()
            done = self.helper("start")
        self.assertEqual((done.returncode, done.stdout), (1, ""), done.stderr)
        self.assertIn(f"something else already listens on 127.0.0.1:{self.port}", done.stderr)

    @needs_postgres
    def test_another_clusters_server_on_the_port_is_not_reused(self):
        other = dict(self.env, ESTATE_RUNNER_HOME=str(self.tmp / "other"))
        (self.tmp / "other" / "tmp").mkdir(parents=True)
        first = self.helper("start", env=other)
        self.addCleanup(self.helper, "stop", env=other)
        self.assertEqual(first.returncode, 0, first.stderr)
        # This cluster's directory says a server ran, but the one on the port is the other's.
        (self.cluster / "data").mkdir(parents=True)
        (self.cluster / "data" / "postmaster.pid").write_text("1\n")
        done = self.helper("start")
        self.assertEqual((done.returncode, done.stdout), (1, ""), done.stderr)
        self.assertIn("something else already listens", done.stderr)

    @needs_postgres
    def test_concurrent_starts_share_one_server(self):
        argv = [sys.executable, "-I", str(CI_SERVICES), "start"]
        calls = [
            subprocess.Popen(
                argv, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
            )
            for _ in range(3)
        ]
        self.addCleanup(self.helper, "stop")
        results = [call.communicate(timeout=180) for call in calls]
        for call, (out, err) in zip(calls, results, strict=False):
            self.assertEqual(call.returncode, 0, err)
            self.assertEqual(
                out,
                f"export PGHOST=localhost PGPORT={self.port} PGUSER=postgres PGPASSWORD=postgres\n",
            )
        said = "".join(err for _, err in results)
        self.assertEqual(said.count("Postgres 16 runs on"), 1, said)
        self.assertEqual(said.count("already running"), 2, said)

    # 4. `stop` from a command that cannot signal the server still stops it.
    @needs_sandbox
    @needs_postgres
    def test_stop_from_a_sandboxed_command_that_cannot_signal_the_server(self):
        self.started()
        pid = int((self.cluster / "data" / "postmaster.pid").read_text().split()[0])
        (self.tmp / "hidden").mkdir()
        env = dict(
            self.env,
            ESTATE_SANDBOX_HIDE=str(self.tmp / "hidden"),
            ESTATE_SANDBOX_WRITE=str(self.tmp / "runner"),
        )
        # In this sandbox the server is outside the command's Landlock domain (ABI 6) or PID
        # namespace (older kernels): no signal from the command reaches it.
        probe = subprocess.run(
            [sys.executable, "-I", str(SANDBOX), f"kill -0 {pid} 2>/dev/null && echo reached"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertNotIn("reached", probe.stdout)
        stopped = subprocess.run(
            [sys.executable, "-I", str(SANDBOX), f'"{sys.executable}" -I "{CI_SERVICES}" stop'],
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        self.assertEqual(stopped.returncode, 0, stopped.stderr)
        self.assertIn("Postgres 16 stopped", stopped.stderr)
        self.assertTrue(Case.gone(pid))
        self.assertFalse(self.cluster.exists())

    # 5. An image named explicitly that lacks the helper fails the test; the default skips.
    def test_an_explicit_image_without_the_helper_fails_and_the_default_skips(self):
        lacking = mock.Mock(returncode=1)
        with (
            mock.patch(f"{__name__}.docker_ready", return_value=("some/image@sha256:x", "")),
            mock.patch(f"{__name__}.subprocess.run", return_value=lacking),
        ):
            with mock.patch.dict(os.environ, {"ESTATE_WORKER_TEST_IMAGE": "some/image@sha256:x"}):
                with self.assertRaisesRegex(AssertionError, "has no estate-ci-services"):
                    CiServicesInTheImage.image_to_test()
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ESTATE_WORKER_TEST_IMAGE", None)
                with self.assertRaises(unittest.SkipTest):
                    CiServicesInTheImage.image_to_test()

    # 6. The pinned packages come from PGDG's archive, which keeps every version.
    def test_postgres_is_fetched_from_pgdgs_signed_archive(self):
        dockerfile = (WORKER / "Dockerfile").read_text()
        self.assertIn(
            "deb [signed-by=/usr/share/keyrings/estate-pgdg.asc] "
            "https://apt-archive.postgresql.org/pub/repos/apt trixie-pgdg-archive main",
            dockerfile,
        )
        self.assertNotIn("https://apt.postgresql.org/pub/repos/apt trixie-pgdg main", dockerfile)
        self.assertIn("Pin: origin apt-archive.postgresql.org", dockerfile)
