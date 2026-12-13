#!/usr/local/bin/python3 -I
"""estate-ci-services: the services of a repository's CI, for the commands Claude Code starts.

sortyard/sortyard's CI job `test` runs its tests beside a Postgres 16 service on localhost:5432
(user and password `postgres`) and with helm v3.16.3, and sets SORTYARD_REQUIRE_POSTGRES=1 and
SORTYARD_REQUIRE_HELM=1 so those tests fail rather than skip. A fix round is told to reproduce
the failed checks by running the CI job's steps; without the services, the tests that need them
are skipped and a fixer cannot see what CI saw. The image carries helm on PATH and the Postgres
16 server and client binaries; this program runs the server:

    pg="$(estate-ci-services start)" && eval "$pg" && <the tests>
    estate-ci-services stop

The output is taken in an assignment of its own, whose status is the program's: `eval
"$(estate-ci-services start)"` would succeed on a failed start (`eval ""` is true) and run the
tests without a database.

`start` makes a throwaway cluster (initdb, user `postgres`, password `postgres`,
scram-sha-256 for TCP) under the private temporary directory of the sandboxed commands
($ESTATE_RUNNER_HOME/tmp, else $TMPDIR, else /tmp), starts it as the calling uid, listening on
127.0.0.1 only (no UNIX socket), waits until it answers a query as this cluster, and prints on
standard output:

    export PGHOST=localhost PGPORT=5432 PGUSER=postgres PGPASSWORD=postgres

Everything else goes to standard error. When the cluster's server is running already, `start`
only prints that line; "running" means its supervisor holds the cluster's lock and the server
on the port answers, with the password, that its data directory is this cluster's. Anything
else on the port (a server of another cluster, or another program after this one's server died
and left its postmaster.pid) is refused. `start` and `stop` of one cluster are serialised by a
lock file beside it, so two calls never make or remove a cluster under each other.

The server runs under a supervisor (this program, `--supervise`) that holds the cluster's lock
for as long as it runs. `stop` asks it through a file in the cluster's directory, `stop`; the
supervisor, beside the server, stops it (fast shutdown) and removes the cluster. No signal
crosses from the stopping command to the server: with Landlock ABI 6, a command cannot signal
a process an earlier command started, and in the PID namespace of an older kernel's sandbox it
cannot name it. No root is needed or used: the server runs as the caller.

Where the sandbox puts each command in its own PID namespace (Landlock below ABI 6), the server
ends with the command that started it: start it in the same command as the tests. estate-agent
kills whatever is left, and removes the clusters, when the run ends.

ESTATE_CI_POSTGRES_BIN (default /usr/lib/postgresql/16/bin) and ESTATE_CI_POSTGRES_PORT
(default 5432) override the binaries and the port, for the tests of this program.

Standard library only, and nothing imported from the working directory (`-I`).
"""

from __future__ import annotations

import contextlib
import ctypes
import fcntl
import os
import pathlib
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator

POSTGRES_BIN = "/usr/lib/postgresql/16/bin"
PORT = 5432
USER = PASSWORD = "postgres"
LISTEN = "127.0.0.1"
# What the server is started with, beyond initdb's defaults: loopback only, no UNIX socket
# (nothing to place or leave behind), no JIT (the image leaves the LLVM plugin out), and no
# fsync for a cluster that is thrown away.
SETTINGS = (
    f"listen_addresses = '{LISTEN}'",
    "unix_socket_directories = ''",
    "jit = off",
    "fsync = off",
    "synchronous_commit = off",
    "full_page_writes = off",
)
START_WAIT = 60.0  # seconds `start` waits for the server to answer
STOP_WAIT = 60.0  # seconds `stop` waits for the supervisor to end
SHUTDOWN_WAIT = 30.0  # seconds the supervisor gives a fast shutdown before it kills
POLL = 0.1
PR_SET_PDEATHSIG = 1


class Failed(Exception):
    """The service could not be started or stopped; the message says why."""


def log(message: str) -> None:
    print(f"estate-ci-services: {message}", file=sys.stderr, flush=True)


def binary(name: str) -> str:
    path = os.path.join(os.environ.get("ESTATE_CI_POSTGRES_BIN") or POSTGRES_BIN, name)
    if not os.access(path, os.X_OK):
        raise Failed(f"{path} is not here: this image has no Postgres 16 server")
    return path


def port() -> int:
    value = os.environ.get("ESTATE_CI_POSTGRES_PORT") or str(PORT)
    if not value.isdigit() or not 0 < int(value) < 65536:
        raise Failed(f"ESTATE_CI_POSTGRES_PORT {value!r} is not a TCP port")
    return int(value)


def base() -> pathlib.Path:
    """The cluster's directory, in the private temporary directory of the sandboxed commands
    (estate-agent removes `$ESTATE_RUNNER_HOME/tmp/estate-ci-services` when the run ends)."""
    runner = os.environ.get("ESTATE_RUNNER_HOME")
    tmp = os.path.join(runner, "tmp") if runner else tempfile.gettempdir()
    return (pathlib.Path(tmp) / "estate-ci-services" / f"postgres-16-{port()}").resolve()


def exports() -> str:
    return f"export PGHOST=localhost PGPORT={port()} PGUSER={USER} PGPASSWORD={PASSWORD}\n"


def clean_env() -> dict[str, str]:
    # The environment's PG* settings would steer the client tools; these commands name theirs.
    return {k: v for k, v in os.environ.items() if not k.startswith("PG")}


def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv, env=clean_env(), capture_output=True, text=True, check=False, **kwargs
    )


@contextlib.contextmanager
def serialised(where: pathlib.Path) -> Iterator[None]:
    """One `start` or `stop` of this cluster at a time (the lock file is beside the cluster,
    so removing the cluster does not remove it)."""
    where.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(f"{where}.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def supervised(where: pathlib.Path) -> bool:
    """Whether a supervisor holds this cluster's lock (it does for as long as it runs; a lock
    held by a process in another Landlock domain or PID namespace is seen all the same)."""
    try:
        held = open(where / "supervisor.lock", "rb")
    except OSError:
        return False
    with held:
        try:
            fcntl.flock(held, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def answers(where: pathlib.Path) -> bool:
    """Whether the server on the port is this cluster's and ready: it takes the password and
    says its data directory is this cluster's."""
    try:
        asked = subprocess.run(
            [
                binary("psql"),
                "-X",
                "-A",
                "-t",
                "-q",
                "-h",
                LISTEN,
                "-p",
                str(port()),
                "-U",
                USER,
                "-d",
                "postgres",
                "-c",
                "select current_setting('data_directory')",
            ],
            env={**clean_env(), "PGPASSWORD": PASSWORD, "PGCONNECT_TIMEOUT": "3"},
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False
    return asked.returncode == 0 and asked.stdout.strip() == str(where / "data")


def port_taken(number: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(2)
        return probe.connect_ex((LISTEN, number)) == 0


def log_tail(path: pathlib.Path) -> str:
    try:
        return "\n".join(path.read_text(errors="replace").splitlines()[-15:])
    except OSError:
        return "(no server log)"


def request_stop(where: pathlib.Path) -> None:
    """Ask the supervisor to stop the server and remove the cluster; wait until it has."""
    (where / "stop").touch()
    until = time.monotonic() + STOP_WAIT
    while supervised(where):
        if time.monotonic() > until:
            raise Failed(f"the server's supervisor did not stop it within {STOP_WAIT:g} s")
        time.sleep(POLL)


def start() -> int:
    where = base()
    data, logfile = where / "data", where / "postgres.log"
    with serialised(where):
        if supervised(where):
            if answers(where):
                log(f"Postgres 16 is already running on {LISTEN}:{port()} ({data})")
                sys.stdout.write(exports())
                return 0
            request_stop(where)  # supervised, but not answering as this cluster: start again
        if port_taken(port()):
            raise Failed(f"something else already listens on {LISTEN}:{port()}")
        shutil.rmtree(where, ignore_errors=True)  # a cluster left by an ended command
        where.mkdir(parents=True, mode=0o700)
        password = where / "password"
        password.write_text(PASSWORD + "\n")
        password.chmod(0o600)
        made = run(
            [
                binary("initdb"),
                "--pgdata",
                str(data),
                "--username",
                USER,
                "--pwfile",
                str(password),
                "--auth-host",
                "scram-sha-256",
                "--auth-local",
                "trust",
                "--encoding",
                "UTF8",
                "--locale",
                "C.UTF-8",
                "--no-instructions",
            ]
        )
        password.unlink()
        if made.returncode != 0:
            raise Failed(f"initdb failed (exit {made.returncode}):\n{made.stderr.strip()}")
        with (data / "postgresql.conf").open("a") as conf:
            conf.write(
                "\n# estate-ci-services\n" + "\n".join((*SETTINGS, f"port = {port()}")) + "\n"
            )
        with open(logfile, "ab") as out:
            supervisor = subprocess.Popen(
                [sys.executable, "-I", os.path.abspath(__file__), "--supervise", str(where)],
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=out,
                env=clean_env(),
                start_new_session=True,
            )
        until = time.monotonic() + START_WAIT
        while not answers(where):
            if supervisor.poll() is not None or time.monotonic() > until:
                if supervisor.poll() is None:
                    request_stop(where)
                raise Failed(f"the server did not start:\n{log_tail(logfile)}")
            time.sleep(POLL)
    log(f"Postgres 16 runs on {LISTEN}:{port()} as uid {os.getuid()} ({data})")
    sys.stdout.write(exports())
    return 0


def stop() -> int:
    where = base()
    with serialised(where):
        if supervised(where):
            request_stop(where)
            log("Postgres 16 stopped")
        else:
            log("Postgres 16 is not running")
        shutil.rmtree(where, ignore_errors=True)
    return 0


def supervise(where: pathlib.Path) -> int:
    """Run the server beside its stop channel: hold the cluster's lock, start `postgres`, and
    when `stop` appears, stop it (fast shutdown, then kill) and remove the cluster."""
    lock = open(where / "supervisor.lock", "w")
    fcntl.flock(lock, fcntl.LOCK_EX)
    libc = ctypes.CDLL(None, use_errno=True)

    def die_with_me() -> None:  # the server does not outlive its supervisor
        libc.prctl(PR_SET_PDEATHSIG, signal.SIGQUIT, 0, 0, 0)

    server = subprocess.Popen(
        [binary("postgres"), "-D", str(where / "data")],
        stdin=subprocess.DEVNULL,
        preexec_fn=die_with_me,
    )
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, lambda *_: (where / "stop").touch())
    while server.poll() is None and not (where / "stop").exists():
        time.sleep(POLL)
    if server.poll() is None:
        server.send_signal(signal.SIGINT)  # fast shutdown
        try:
            server.wait(timeout=SHUTDOWN_WAIT)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()
        shutil.rmtree(where, ignore_errors=True)
    return 0


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "--supervise":
        return supervise(pathlib.Path(argv[1]))
    if argv == ["start"]:
        action = start
    elif argv == ["stop"]:
        action = stop
    else:
        print("usage: estate-ci-services start|stop", file=sys.stderr)
        return 2
    try:
        return action()
    except Failed as error:
        log(str(error))
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
