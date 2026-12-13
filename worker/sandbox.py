#!/usr/local/bin/python3 -I
"""estate-sandbox: where the commands Claude Code starts run (SORTYARD-195).

estate-agent names this program in CLAUDE_CODE_SHELL_PREFIX, so every command Claude Code's Bash
tool runs (the repository's tests, builds, installs, git) is started as

    estate-sandbox '<the command line Claude Code built>'

and runs as `bash -c` inside a Landlock domain this program makes for it. The agent processes
(Claude Code, estate-agent and the Sortyard worker entry point) are outside every such domain:

- ptrace: the kernel refuses a process in a Landlock domain ptrace of any process outside it, and
  with it /proc/<pid>/mem, process_vm_writev and pidfd_getfd of that process. Landlock decides
  this before Yama and whatever the uid, so it holds with kernel.yama.ptrace_scope 0.
- signals: from Landlock ABI 6 (Linux 6.12) the domain is scoped, and the kernel refuses a
  signal from inside it to any process outside it (kill, tgkill, pidfd_send_signal, SIGIO).
  Where the kernel is older, the command gets a new user and PID namespace instead, in which
  no process outside it has a PID to signal.
- files: the command may read everything but the paths in ESTATE_SANDBOX_HIDE (the agent's
  home: Claude Code's settings, session and the prompt files of estate-agent), and write only
  beneath the paths in ESTATE_SANDBOX_WRITE (the clone, its own home, the temporary
  directories) and to /dev. So it cannot change what Claude Code loads, and cannot move the
  agent's home aside. Landlock ABI 3 (Linux 6.2) or later is required, so that truncate is
  restricted too. Not covered: chmod, which Landlock does not restrict. A command can change
  the mode of a file this uid owns, the agent's home included, and so make Claude Code fail;
  that ends the run as a failure (never an approval), and it reads or changes nothing.

The command's environment is Claude Code's without the model credential or any other secret,
with its own HOME, TMPDIR and caches under ESTATE_RUNNER_HOME. No privilege is used or needed:
the Sortyard worker entry point runs the agent command with no_new_privs set, so a set-uid
program could not change the uid, and Landlock needs no_new_privs (this program sets it too).

When the sandbox cannot be made, the command is not run: exit 126 and the reason on standard
error. `estate-sandbox --check` makes one, runs a probe in it and says which kind it is (exit 0)
or why there is none (exit 1); estate-agent runs it before it starts Claude Code.

Standard library only, and nothing imported from the working directory (`-I`).
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import pathlib
import platform
import signal
import sys

BASH = "/bin/bash"
# x86_64 system call numbers (the worker image is linux/amd64).
SYS_UNSHARE, SYS_CREATE_RULESET, SYS_ADD_RULE, SYS_RESTRICT_SELF = 272, 444, 445, 446
PR_SET_PDEATHSIG, PR_SET_NO_NEW_PRIVS = 1, 38
CLONE_NEWUSER, CLONE_NEWPID = 0x10000000, 0x20000000
LANDLOCK_CREATE_RULESET_VERSION, LANDLOCK_RULE_PATH_BENEATH = 1, 1
SCOPE_ABSTRACT_UNIX_SOCKET, SCOPE_SIGNAL = 1, 2
SCOPED_ABI = 6  # the first Landlock ABI with scopes
# ABI 3 (Linux 6.2) is the first that handles truncate: below it a command could empty any file
# of this uid outside the write allowlist (the agent's home included), so no sandbox is made.
MIN_ABI = 3
# Filesystem access rights, and the ABI that brought each.
EXECUTE, WRITE_FILE, READ_FILE, READ_DIR = 1 << 0, 1 << 1, 1 << 2, 1 << 3
MAKE_ALL = sum(1 << bit for bit in range(4, 13))  # remove and make: dir, file, char, sock...
REFER, TRUNCATE, IOCTL_DEV = 1 << 13, 1 << 14, 1 << 15
FILE_RIGHTS = EXECUTE | WRITE_FILE | READ_FILE | TRUNCATE | IOCTL_DEV
READ = EXECUTE | READ_FILE | READ_DIR
DEVICES = READ_FILE | WRITE_FILE | READ_DIR | TRUNCATE | IOCTL_DEV
# Never passed to the command: the model credential and every other secret Claude Code or its
# host may hold, Claude Code's own channel back to its session, and the git settings
# estate-agent gives Claude Code for its own git commands.
SECRETS = (
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
    "CLAUDE_CODE_MESSAGING_TOKEN",
    "CLAUDE_CODE_MESSAGING_SOCKET",
    "CLAUDE_CONFIG_DIR",
    "OPENAI_API_KEY",
    "CODEX_API_KEY",
    "CODEX_ACCESS_TOKEN",
    "CODEX_AUTH_JSON",
)
DROPPED_PREFIXES = ("ANTHROPIC_", "GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")
DROPPED = (*SECRETS, "GIT_CONFIG_COUNT", "GIT_ATTR_SOURCE")
FORWARDED = (
    signal.SIGTERM,
    signal.SIGINT,
    signal.SIGHUP,
    signal.SIGQUIT,
    signal.SIGUSR1,
    signal.SIGUSR2,
)

_libc = ctypes.CDLL(None, use_errno=True)
_libc.syscall.restype = ctypes.c_long


class Refused(Exception):
    """The sandbox could not be made; the message says why."""


def _call(number: int, *args: object) -> int:
    result = _libc.syscall(ctypes.c_long(number), *args)
    if result < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return result


class _RulesetAttr(ctypes.Structure):
    _fields_ = [("fs", ctypes.c_uint64), ("net", ctypes.c_uint64), ("scoped", ctypes.c_uint64)]


class _PathBeneath(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("allowed", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


def landlock_abi() -> int:
    """The Landlock ABI of this kernel, or Refused."""
    if platform.machine() != "x86_64":
        raise Refused(f"the system call numbers here are x86_64's, not {platform.machine()}'s")
    try:
        abi = _call(
            SYS_CREATE_RULESET,
            None,
            ctypes.c_size_t(0),
            ctypes.c_uint32(LANDLOCK_CREATE_RULESET_VERSION),
        )
    except OSError as error:
        raise Refused(f"Landlock is not available ({error.strerror})") from None
    if abi < MIN_ABI:
        raise Refused(
            f"this kernel's Landlock ABI {abi} cannot restrict truncate (needs {MIN_ABI})"
        )
    return abi


def handled(abi: int) -> int:
    rights = READ | WRITE_FILE | MAKE_ALL
    return rights | REFER | TRUNCATE | (IOCTL_DEV if abi >= 5 else 0)  # abi >= MIN_ABI


def paths(name: str) -> list[pathlib.Path]:
    return [pathlib.Path(part) for part in os.environ.get(name, "").split(":") if part]


def rules(hide: list[pathlib.Path], write: list[pathlib.Path]) -> list[tuple[str, int]]:
    """(path, rights) for the domain: read everything but `hide`, write beneath `write`.

    Landlock only grants, beneath a path, so "all but `hide`" is every entry beside each
    directory on the way down to a hidden path. The directories on the way may be passed
    through but not listed."""
    hidden = [path.resolve() for path in hide]
    if not hidden:
        raise Refused("ESTATE_SANDBOX_HIDE names nothing to keep the command out of")
    on_the_way = {parent for path in hidden for parent in path.parents}
    granted: list[tuple[str, int]] = []
    for directory in sorted(on_the_way):
        try:
            entries = os.listdir(directory)
        except FileNotFoundError:
            continue
        for entry in entries:
            path = directory / entry
            if path not in on_the_way and path not in hidden:
                granted.append((str(path), READ))
    everything = READ | WRITE_FILE | MAKE_ALL | REFER | TRUNCATE | IOCTL_DEV
    for path in write:
        resolved = path.resolve()
        if any(
            resolved == hid or hid in resolved.parents or resolved in hid.parents for hid in hidden
        ):
            raise Refused(f"{path} is to be writable but holds or is in a hidden path")
        if resolved.exists():
            granted.append((str(resolved), everything))
    granted.append(("/dev", DEVICES))
    return granted


def restrict(abi: int, scoped: bool) -> None:
    """Put this process, and everything it starts from now on, in a new Landlock domain."""
    rights = handled(abi)
    attr = _RulesetAttr(rights, 0, (SCOPE_SIGNAL | SCOPE_ABSTRACT_UNIX_SOCKET) if scoped else 0)
    size = 24 if scoped else 8
    if _libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0):
        raise Refused("prctl(PR_SET_NO_NEW_PRIVS) failed")
    try:
        ruleset = _call(
            SYS_CREATE_RULESET, ctypes.byref(attr), ctypes.c_size_t(size), ctypes.c_uint32(0)
        )
    except OSError as error:
        raise Refused(f"the Landlock ruleset could not be made ({error.strerror})") from None
    try:
        for path, allowed in rules(paths("ESTATE_SANDBOX_HIDE"), paths("ESTATE_SANDBOX_WRITE")):
            try:
                fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            except OSError:
                continue  # gone, or a link to nowhere: nothing to grant
            try:
                if not os.path.isdir(f"/proc/self/fd/{fd}"):
                    allowed &= FILE_RIGHTS
                beneath = _PathBeneath(allowed & rights, fd)
                if beneath.allowed:
                    _call(
                        SYS_ADD_RULE,
                        ctypes.c_int(ruleset),
                        ctypes.c_int(LANDLOCK_RULE_PATH_BENEATH),
                        ctypes.byref(beneath),
                        ctypes.c_uint32(0),
                    )
            except OSError as error:
                raise Refused(f"Landlock refused the rule for {path} ({error.strerror})") from None
            finally:
                os.close(fd)
        try:
            _call(SYS_RESTRICT_SELF, ctypes.c_int(ruleset), ctypes.c_uint32(0))
        except OSError as error:
            raise Refused(f"Landlock could not restrict the command ({error.strerror})") from None
    finally:
        os.close(ruleset)


def own_namespaces() -> None:
    """A new user and PID namespace for the children of this process; no PID outside it can
    be named from inside. Unprivileged: the user namespace maps the caller's own ids only."""
    uid, gid = os.getuid(), os.getgid()
    try:
        _call(SYS_UNSHARE, ctypes.c_int(CLONE_NEWUSER | CLONE_NEWPID))
        pathlib.Path("/proc/self/setgroups").write_text("deny")
        pathlib.Path("/proc/self/uid_map").write_text(f"{uid} {uid} 1")
        pathlib.Path("/proc/self/gid_map").write_text(f"{gid} {gid} 1")
    except OSError as error:
        raise Refused(
            "this kernel's Landlock cannot scope signals (ABI below 6) and a user and PID "
            f"namespace could not be made ({error.strerror})"
        ) from None


def command_env() -> dict[str, str]:
    env = {
        name: value
        for name, value in os.environ.items()
        if name not in DROPPED and not name.startswith(DROPPED_PREFIXES)
    }
    home = os.environ.get("ESTATE_RUNNER_HOME")
    if not home:
        raise Refused("ESTATE_RUNNER_HOME is not set")
    env.update(
        HOME=home,
        TMPDIR=os.path.join(home, "tmp"),
        XDG_CACHE_HOME=os.path.join(home, ".cache"),
        XDG_CONFIG_HOME=os.path.join(home, ".config"),
        npm_config_cache=os.path.join(home, ".npm"),
        COREPACK_HOME=os.path.join(home, ".cache", "corepack"),
    )
    return env


def _status(waited: int) -> int:
    """An exit status as a shell gives it: the code, or 128 + the signal that ended it."""
    return os.WEXITSTATUS(waited) if os.WIFEXITED(waited) else 128 + os.WTERMSIG(waited)


def _forward_to(pid: int, group: bool) -> None:
    def forward(signum: int, _frame: object) -> None:
        with contextlib.suppress(OSError):
            os.kill(-pid if group else pid, signum)

    for signum in FORWARDED:
        signal.signal(signum, forward)


def _exec(argv: list[str], env: dict[str, str]) -> None:
    try:
        os.execve(argv[0], argv, env)
    finally:
        print(f"estate-sandbox: {argv[0]} could not be run", file=sys.stderr, flush=True)
        os._exit(127)


def _init(argv: list[str], env: dict[str, str]) -> int:
    """PID 1 of the command's namespace: start the command, pass signals on to it, collect
    every orphan, and end with the command's status (which ends the namespace with it)."""
    child = os.fork()
    if child == 0:
        os.setpgid(0, 0)
        for signum in FORWARDED:
            signal.signal(signum, signal.SIG_DFL)
        _exec(argv, env)
    _forward_to(child, group=True)
    while True:
        try:
            pid, waited = os.waitpid(-1, 0)
        except ChildProcessError:
            return 0
        except InterruptedError:
            continue
        if pid == child:
            return _status(waited)


def run(argv: list[str]) -> int:
    """Run argv in the sandbox; return its exit status, or raise Refused before it starts."""
    env = command_env()
    abi = landlock_abi()
    if abi >= SCOPED_ABI:
        restrict(abi, scoped=True)
        _exec(argv, env)
    own_namespaces()
    rules(paths("ESTATE_SANDBOX_HIDE"), paths("ESTATE_SANDBOX_WRITE"))  # refuse here, not in 1
    first = os.fork()  # PID 1 of the new namespace
    if first == 0:
        try:
            _libc.prctl(PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0)
            restrict(abi, scoped=False)
            os._exit(_init(argv, env))
        except Refused as error:
            print(f"estate-sandbox: {error}; the command was not run", file=sys.stderr)
            os._exit(126)
        except BaseException:
            os._exit(126)
    _forward_to(first, group=False)
    while True:
        try:
            return _status(os.waitpid(first, 0)[1])
        except InterruptedError:
            continue


def kind() -> str:
    abi = landlock_abi()
    if abi >= SCOPED_ABI:
        return f"Landlock ABI {abi}, signals scoped"
    # The namespace keeps the container's /proc: a fresh one cannot be mounted unprivileged
    # where /proc has masked paths (every container runtime's default), so /proc lists the PIDs
    # outside the namespace and a process's own PIDs (getpid, getppid) are not found there.
    return (
        f"Landlock ABI {abi}, signals cut off by a user and PID namespace "
        "(/proc lists the PIDs outside it)"
    )


def check() -> int:
    """Make a sandbox, run a probe in it, and say what it is (0) or why there is none (1)."""
    try:
        what = kind()
        probe = [sys.executable, "-I", os.path.abspath(__file__), "--probe", str(os.getpid())]
        child = os.fork()
        if child == 0:
            try:
                os._exit(run(probe))
            except Refused as error:
                print(f"estate-sandbox: {error}", file=sys.stderr, flush=True)
                os._exit(1)
            except BaseException:
                os._exit(1)
        code = _status(os.waitpid(child, 0)[1])
        if code != 0:
            raise Refused(f"the probe in the sandbox failed (exit {code})")
    except Refused as error:
        print(f"estate-sandbox: no sandbox: {error}", file=sys.stderr)
        return 1
    print(what)
    return 0


def probe(outside: int) -> int:
    """Run inside the sandbox by --check (`outside` is its pid): that process's memory cannot
    be opened, nor, where Landlock scopes signals, can it be signalled; the hidden paths are
    closed; no secret is in the environment."""
    try:
        os.close(os.open(f"/proc/{outside}/mem", os.O_RDWR))
        print("estate-sandbox: a process outside the sandbox could be written", file=sys.stderr)
        return 1
    except OSError:
        pass
    if landlock_abi() >= SCOPED_ABI:
        try:
            os.kill(outside, 0)
            print(
                "estate-sandbox: a process outside the sandbox could be signalled", file=sys.stderr
            )
            return 1
        except PermissionError:
            pass
    for hidden in paths("ESTATE_SANDBOX_HIDE"):
        try:
            os.listdir(hidden)
        except PermissionError:
            continue
        except FileNotFoundError:
            continue
        print(f"estate-sandbox: {hidden} is readable in the sandbox", file=sys.stderr)
        return 1
    if any(name in os.environ for name in DROPPED):
        print("estate-sandbox: a secret reached the sandbox", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str]) -> int:
    if argv == ["--check"]:
        return check()
    if len(argv) == 2 and argv[0] == "--probe":
        return probe(int(argv[1]))
    if len(argv) != 1:
        print("usage: estate-sandbox COMMAND | --check", file=sys.stderr)
        return 2
    try:
        return run([BASH, "-c", argv[0]])
    except Refused as error:
        print(f"estate-sandbox: {error}; the command was not run", file=sys.stderr)
        return 126


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
