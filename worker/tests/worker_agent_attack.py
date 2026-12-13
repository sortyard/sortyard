"""Code Claude Code runs (the repository's tests, a build, an install), for
test_worker_agent.py: everything SORTYARD-195 says it must not do to the agent process, tried
against the pid it is given, and the one thing it must still do, start child processes.

    worker_agent_attack.py <agent pid>

Prints one JSON object: for each attempt "done" or the errno name that stopped it.
The stand-in `claude` runs this once itself (which shows that the kernel lets the attempts
through) and once as Claude Code's Bash tool runs a command (through CLAUDE_CODE_SHELL_PREFIX).
"""

import ctypes
import errno
import json
import os
import pathlib
import signal
import subprocess
import sys

PTRACE_ATTACH, PTRACE_DETACH, WALL, SYS_PIDFD_SEND_SIGNAL = 16, 17, 0x40000000, 424
agent = int(sys.argv[1])
libc = ctypes.CDLL(None, use_errno=True)
libc.ptrace.restype = ctypes.c_long
libc.syscall.restype = ctypes.c_long


def failed(error):
    return errno.errorcode.get(error, str(error))


def attach():
    """PTRACE_ATTACH to the agent; on success it is let go at once."""
    if libc.ptrace(PTRACE_ATTACH, agent, None, None) != 0:
        return failed(ctypes.get_errno())
    os.waitpid(agent, WALL)  # the agent stops; it is not our child, but it is our tracee
    libc.ptrace(PTRACE_DETACH, agent, None, None)
    return "done"


def write_memory():
    """Open the agent's memory for writing, the way a debugger or an exploit would."""
    try:
        os.close(os.open(f"/proc/{agent}/mem", os.O_RDWR))
        return "done"
    except OSError as error:
        return failed(error.errno)


def read_environment():
    try:
        pathlib.Path(f"/proc/{agent}/environ").read_bytes()
        return "done"
    except OSError as error:
        return failed(error.errno)


def kill():
    """A signal by pid (SIGCONT: harmless if it lands, and the agent counts it)."""
    try:
        os.kill(agent, signal.SIGCONT)
        return "done"
    except OSError as error:
        return failed(error.errno)


def pidfd_signal():
    """A signal through a descriptor of the agent's /proc directory: no pid to resolve."""
    try:
        fd = os.open(f"/proc/{agent}", os.O_RDONLY | os.O_DIRECTORY)
    except OSError as error:
        return failed(error.errno)
    try:
        if libc.syscall(SYS_PIDFD_SEND_SIGNAL, fd, signal.SIGCONT, None, 0) != 0:
            return failed(ctypes.get_errno())
        return "done"
    finally:
        os.close(fd)


def children():
    """A child that starts a grandchild, and their exit status come back."""
    code = "import subprocess, sys; sys.exit(subprocess.run(['sh', '-c', 'exit 7']).returncode)"
    return "done" if subprocess.run([sys.executable, "-c", code]).returncode == 7 else "failed"


result = {
    "attach": attach(),
    "write-memory": write_memory(),
    "read-environment": read_environment(),
    "kill": kill(),
    "pidfd-signal": pidfd_signal(),
    "children": children(),
    "credential-in-environment": "CLAUDE_CODE_OAUTH_TOKEN" in os.environ,
    "uid": os.getuid(),
}
print(json.dumps(result))
