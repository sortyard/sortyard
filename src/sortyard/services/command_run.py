"""The worker entry point's steps for a command item (sy-command-runs): `clone`, `command`, `push`.

A command Job is a worker Job with no agent (`sortyard.lane.worker.command_manifest`):

- `clone` checks out the commit the item recorded, detached, in the workspace.
- `command` runs the spec's argv there, with no shell, in place of the agent. Its container
  mounts no brief: it reads `SORTYARD_COMMAND` (the argv and its seconds, as JSON) and hands the
  command its environment, the named secrets in it, less this worker's own variables. The command
  is stopped at its limit (SIGTERM to its process group, then SIGKILL), and how it ended is sealed
  in the sentinel as an agent's end is.
- `push` waits for that end, commits the results folder on top of the commit, and pushes it to a
  new branch, `results/<item>`, whatever the exit code. A branch already there (an earlier try's)
  is never replaced: the results go to `results/<item>@<dispatch>`.

The folder is read as data, never through a link: regular files only, at most `RESULTS_LIMIT`
bytes in all, the smallest first so the most files are kept. A file holding the value of a named
secret, or text shaped like a credential, is left out (R5: the check runs here, outside the
command's reach, before anything is pushed). Every file left out is named with the reason in the
commit's message, and the first ones in the result.

The kept log stops at a cap (sortyard.kernel.store.LOG_CAP), so a command that prints more would
lose its end. `command` prints the first `LOG_HEAD` bytes as they come, keeps the last
`2 * LOG_TAIL` in two files of the workspace, and prints those once the command has ended. A
container killed whole (out of memory, say) cannot: `push`, which sees its lock let go with
nothing sealed, prints them for it and reports the command killed.
"""

from __future__ import annotations

import base64
import contextlib
import ctypes
import fcntl
import json
import os
import pathlib
import re
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Mapping
from typing import Any

from sortyard.redaction import holds_credential
from sortyard.services import worker as entry
from sortyard.services.worker import WorkerError, git

MODE = "command"
#: What the launcher tells the command's container, and the named secrets as `push` holds them
#: (sortyard.lane.worker gives both the same names).
COMMAND_ENV, WITHHOLD_ENV = "SORTYARD_COMMAND", entry.WITHHOLD_ENV
#: This worker's own variables, which the command is not given.
OWN_ENV = frozenset(
    {
        COMMAND_ENV,
        entry.BRIEF_ENV,
        entry.RESULT_ENV,
        entry.WORK_ENV,
        entry.STATE_ENV,
        entry.SEAL_DIR_ENV,
        entry.VERIFY_DIR_ENV,
        entry.LIMIT_ENV,
        entry.DEADLINE_ENV,
    }
)
#: The most bytes of results pushed in all (50 MB), of one command's output printed as it comes,
#: and of each of the two files that hold its end.
RESULTS_LIMIT, LOG_HEAD, LOG_TAIL = 50_000_000, 1024 * 1024, 256 * 1024
#: In the workspace: the file `command` holds a lock on while it lives, and its output's end.
LOCK, TAILS = "command-lock", ("command-log-0", "command-log-1")
SHORTENED = "sortyard-worker: log shortened: the command's last output follows"
#: Exit codes as a shell gives them: not found, not executable, killed (128 + the signal).
NOT_FOUND, NOT_RUN, KILLED = 127, 126, 128 + signal.SIGKILL
#: How the results push is tried again, in seconds; the files left out the result names, and the
#: bytes of each; the names the commit's message lists.
RETRY, NAMED, NAME_BYTES, LISTED = (2.0, 10.0, 30.0), 5, 240, 5000
_COMMIT = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")


def clone(brief: Mapping[str, Any], work: pathlib.Path, state: pathlib.Path) -> dict[str, Any]:
    """Make the bare clone and the workspace at the recorded commit, by its id when it is on no
    branch now, and leave the key as an agent's clone does."""
    commit, url = str(brief["commit"]), str(brief["clone_url"])
    if not _COMMIT.fullmatch(commit):
        raise WorkerError("the brief names no commit to run at")
    origin, workspace = state / entry.ORIGIN, work / entry.CLONE_DIR
    git("clone", "--quiet", "--bare", url, str(origin), cwd=state, url=url)
    try:
        git("cat-file", "-e", f"{commit}^{{commit}}", cwd=origin)
    except WorkerError:
        git("fetch", "--quiet", "--no-tags", url, commit, cwd=origin, url=url)
    git(
        "clone", "--quiet", "--no-hardlinks", "--no-checkout", str(origin), str(workspace), cwd=work
    )
    git("remote", "set-url", "origin", url, cwd=workspace)
    git("checkout", "--quiet", "--detach", commit, cwd=workspace)
    entry.hand_key(work, state, {"before": commit})
    return {"outcome": "cloned", "head": commit}


class _Log:
    """The command's output on its way to the container's log: its first bytes as they come, its
    last ones kept in two files written in turn, and printed at the end (`close`)."""

    def __init__(self, work: pathlib.Path) -> None:
        self._work, self._printed, self._turn, self._size = work, 0, 0, 0
        self._file: Any = None

    def write(self, data: bytes) -> None:
        now = data[: max(0, LOG_HEAD - self._printed)]
        if now:
            sys.stdout.buffer.write(now)
            sys.stdout.buffer.flush()
            self._printed += len(now)
        if rest := data[len(now) :]:
            with contextlib.suppress(OSError):  # a full disk loses the end, never the command
                self._keep(rest)

    def _keep(self, data: bytes) -> None:
        if self._file is None or self._size >= LOG_TAIL:
            if self._file is not None:
                self._file.close()
                self._turn = 1 - self._turn
            path = self._work / TAILS[self._turn]
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            self._file, self._size = os.fdopen(os.open(path, flags, 0o600), "wb", 0), 0
        self._file.write(data)
        self._size += len(data)

    def close(self) -> None:
        if self._file is not None:
            with contextlib.suppress(OSError):
                self._file.close()
            print_end(self._work, self._turn)


def print_end(work: pathlib.Path, last: int | None = None) -> None:
    """Print the end of the command's output kept in the workspace, the file written last at the
    end (`last`, else by their times), from the start of a line."""
    parts: list[tuple[float, bytes]] = []
    for turn, name in enumerate(TAILS):
        with contextlib.suppress(OSError):
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(work / name, flags), "rb") as file:
                seen = os.fstat(file.fileno())
                if stat.S_ISREG(seen.st_mode):
                    order = seen.st_mtime if last is None else float(turn == last)
                    parts.append((order, file.read(2 * LOG_TAIL)))
    if not parts:
        return
    text = b"".join(data for _, data in sorted(parts, key=lambda part: part[0]))
    text = text.partition(b"\n")[2] or text
    sys.stdout.buffer.write(b"\n" + SHORTENED.encode() + b"\n" + text.rstrip(b"\n") + b"\n")
    sys.stdout.buffer.flush()


def _environment(deadline: str | None) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in OWN_ENV}
    return {**env, **({entry.DEADLINE_ENV: deadline} if deadline else {})}


def _signal(child: subprocess.Popen[bytes], number: int) -> None:
    with contextlib.suppress(OSError):
        os.killpg(child.pid, number)


def command(work: pathlib.Path) -> dict[str, Any]:
    """Run the command to its end or its limit, then seal how it ended. A program that cannot be
    run is a command that failed (127 or 126, as a shell says it), not a step that did."""
    if unsafe := entry._privileged(pathlib.Path(entry.PROC_STATUS).read_text()):
        raise WorkerError(f"the command's container holds {unsafe}: its end could not be sealed")
    asked = json.loads(os.environ[COMMAND_ENV])
    argv, seconds = [str(part) for part in asked["argv"]], float(asked["seconds"])
    key = entry._key_path(work).read_text()
    entry._key_path(work).unlink()
    libc = ctypes.CDLL(None, use_errno=True)
    for option in (
        entry.PR_SET_DUMPABLE,
        entry.PR_SET_NO_NEW_PRIVS,
        entry.PR_SET_CHILD_SUBREAPER,
    ):
        if libc.prctl(option, 0 if option == entry.PR_SET_DUMPABLE else 1, 0, 0, 0):
            raise WorkerError(f"prctl failed: {os.strerror(ctypes.get_errno())}")
    # Locked before it can be seen, and let go only by this process's end: `push` tells a
    # container killed whole by it.
    handle, partial = entry._partial(work / LOCK)
    fcntl.flock(handle, fcntl.LOCK_EX)
    os.replace(partial, work / LOCK)
    out, log, began, limited, code = sys.stdout, _Log(work), time.monotonic(), False, NOT_RUN
    out.flush()
    try:
        child = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            cwd=work / entry.CLONE_DIR,
            env=_environment(entry._deadline(seconds)),
            start_new_session=True,
        )
    except (OSError, ValueError) as error:
        print(f"sortyard-worker: the command could not be run: {error}", flush=True)
        code = NOT_FOUND if isinstance(error, FileNotFoundError) else NOT_RUN
    else:

        def relay() -> None:
            assert child.stdout is not None
            while data := os.read(child.stdout.fileno(), 65536):
                log.write(data)

        relaying = threading.Thread(target=relay, daemon=True)
        relaying.start()
        try:
            child.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            limited = True
            _signal(child, signal.SIGTERM)
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(timeout=entry.STOP_GRACE)
            _signal(child, signal.SIGKILL)
            child.wait()
        code = child.returncode if child.returncode >= 0 else 128 - child.returncode
        entry._kill_descendants()  # what it left holds the results folder, and the pipe
        relaying.join(timeout=entry.REAP_SECONDS)
        log.close()
    ran = round(time.monotonic() - began)
    ended = f"stopped at its limit of {seconds / 60:g} minutes" if limited else "ended"
    print(f"sortyard-worker: the command {ended}: exit code {code}, {ran} s", flush=True)
    answer = json.dumps({"exit_code": code, "limit": limited, "seconds": ran})
    digest = entry._digest(key, str(code), answer)
    sealed = {"status": str(code), "answer": answer, "digest": digest}
    entry._put(work / entry.SENTINEL, json.dumps(sealed))
    os.close(handle)
    return {"outcome": "command-ended", "exit_code": code}


def _killed(work: pathlib.Path) -> bool:
    """Wait until the command's container has said how the command ended, or is gone; whether it
    is gone with nothing said."""
    sentinel, lock = work / entry.SENTINEL, work / LOCK
    while not os.path.lexists(sentinel):
        with contextlib.suppress(OSError):  # no lock yet, or one still held
            flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
            handle = os.open(lock, flags)
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if not os.path.lexists(sentinel):  # sealed before it is let go
                    return True
            finally:
                os.close(handle)
        time.sleep(entry.POLL_SECONDS)  # the Job's deadline bounds this wait
    return False


def _below(root: int, parts: tuple[str, ...], flags: int) -> int:
    """Open `parts` below the directory `root`, no part of it through a link."""
    at = os.dup(root)
    try:
        for n, part in enumerate(parts):
            last = n == len(parts) - 1
            how = flags if last else os.O_RDONLY | os.O_DIRECTORY
            inner = os.open(part, how | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=at)
            os.close(at)
            at = inner
    except OSError:
        os.close(at)
        raise
    return at


def _files(root: int, folder: tuple[str, ...]) -> Iterator[tuple[tuple[str, ...], int, str]]:
    """Every entry of `folder` that is not a folder: its path, its size, and why it cannot be
    kept ("" for a regular file)."""
    todo = [folder]
    while todo:
        path = todo.pop()
        try:
            at = _below(root, path, os.O_RDONLY | os.O_DIRECTORY)
        except FileNotFoundError:
            continue
        except OSError:
            yield path, 0, "not a folder that can be read"
            continue
        try:
            for name in sorted(os.listdir(at)):
                seen, inner = os.stat(name, dir_fd=at, follow_symlinks=False), (*path, name)
                # What git, or a file system that folds names, takes for a repository's own.
                plain = "".join(char for char in name if char.isascii()).lower().rstrip(". ")
                if re.fullmatch(r"\.git|git~[0-9]+", plain):
                    yield inner, 0, "a repository's own data"
                elif stat.S_ISDIR(seen.st_mode):
                    todo.append(inner)
                elif stat.S_ISREG(seen.st_mode):
                    yield inner, seen.st_size, ""
                else:
                    yield inner, 0, "not a regular file"
        finally:
            os.close(at)


def _hidden() -> list[bytes]:
    """The named secrets' values, as a file could hold them: plain, in base64 or in JSON."""
    values: set[bytes] = set()
    for name, value in os.environ.items():
        if name.startswith(WITHHOLD_ENV) and len(value.strip()) >= 4:  # shorter: any file has it
            for text in (value, value.strip()):
                raw = text.encode("utf-8", "surrogateescape")
                values |= {raw, base64.b64encode(raw).rstrip(b"=")}
                values.add(json.dumps(text)[1:-1].encode())
    return sorted(values)


def _secret(data: bytes, hidden: list[bytes]) -> bool:
    return any(value in data for value in hidden) or holds_credential(data.decode("latin-1"))


def _shown(path: tuple[str, ...], hidden: list[bytes]) -> str:
    raw = os.fsencode("/".join(path))
    if _secret(raw, hidden):
        return "a file whose name holds a credential"
    text = raw.decode("utf-8", "replace")
    return "".join(char if char.isprintable() else "?" for char in text)


def _short(text: str) -> str:
    while len(json.dumps(text)) > NAME_BYTES:  # its end says which file it is
        text = "..." + text[len(text) // 8 + 4 :]
    return text


def _quoted(path: tuple[str, ...]) -> bytes:
    """`path` as `git fast-import` reads any name: every byte of it escaped."""
    return b'"' + b"".join(b"\\%03o" % byte for byte in os.fsencode("/".join(path))) + b'"'


def _commit(
    origin: pathlib.Path, workspace: pathlib.Path, commit: str, folder: str, item: str, said: str
) -> tuple[str | None, list[str]]:
    """Commit the results folder on top of `commit` in the bare clone: the new commit (None when
    the folder is missing or empty) and every file left out, with why. The folder in the commit
    is what the command left there and nothing else, ignored files included."""
    hidden, left, wanted = _hidden(), list[str](), list[tuple[int, tuple[str, ...]]]()
    parts = tuple(folder.split("/"))
    ref = "refs/sortyard/results"
    root = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    env = {**entry._without_token(), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    try:
        for path, size, why in _files(root, parts):
            if why:
                left.append(f"{_shown(path, hidden)} ({why})")
            else:
                wanted.append((size, path))
        if not wanted and not left:
            return None, []
        with (origin / "results-import.log").open("wb") as errors:
            to_git = subprocess.Popen(
                ["git", "fast-import", "--quiet", "--force"],
                cwd=origin,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=errors,
            )
        assert to_git.stdin is not None
        total, kept = 0, list[tuple[bytes, int, int]]()
        with contextlib.suppress(BrokenPipeError), to_git.stdin as stream:
            for size, path in sorted(wanted):
                shown = _shown(path, hidden)
                if total + size > RESULTS_LIMIT:
                    left.append(f"{shown} (size: {size} bytes, over the 50 MB in all)")
                    continue
                try:
                    with os.fdopen(_below(root, path, os.O_RDONLY), "rb") as file:
                        mode = os.fstat(file.fileno()).st_mode
                        data = file.read(size)
                except OSError:
                    left.append(f"{shown} (it cannot be read)")
                    continue
                if not stat.S_ISREG(mode):
                    left.append(f"{shown} (not a regular file)")
                elif _secret(data, hidden) or _secret(os.fsencode("/".join(path)), hidden):
                    left.append(f"{shown} (it holds a credential)")
                else:
                    total += len(data)
                    kept.append((_quoted(path), 0o755 if mode & 0o100 else 0o644, len(kept) + 1))
                    stream.write(b"blob\nmark :%d\ndata %d\n" % (len(kept), len(data)))
                    stream.write(data + b"\n")
            lines = [f"Results of {item}", "", said]
            if left:
                lines += ["", f"Left out ({len(left)}):", *(f"- {n}" for n in left[:LISTED])]
                if len(left) > LISTED:
                    lines.append(f"- and {len(left) - LISTED} more")
            message = "\n".join(lines).encode("utf-8", "replace") + b"\n"
            stream.write(b"commit %s\n" % ref.encode())
            who = b"sortyard-worker <worker@sortyard.invalid> %d +0000\n" % int(time.time())
            stream.write(b"committer " + who + b"data %d\n" % len(message) + message)
            stream.write(b"from %s\nD %s\n" % (commit.encode(), _quoted(parts)))
            for name, mode, mark in kept:
                stream.write(b"M 100%o :%d %s\n" % (mode, mark, name))
            stream.write(b"\ndone\n")
        if to_git.wait():
            tail = (origin / "results-import.log").read_text(errors="replace").strip()[-300:]
            raise WorkerError(f"the results could not be committed: {tail}")
    finally:
        os.close(root)
    return git("rev-parse", "--verify", f"{ref}^{{commit}}", cwd=origin), left


def _publish(url: str, origin: pathlib.Path, names: tuple[str, ...], head: str) -> str:
    """Push `head` to the first of the branches `names` that is not there, and never over one
    that is; the branch it is on. Tried again a few times: hours of work wait on it."""
    for pause in (*RETRY, None):
        try:
            for name in names:
                ref = f"refs/heads/{name}"
                tip = git("ls-remote", url, ref, cwd=origin, url=url).split()[:1]
                if not tip:
                    push = ("push", "--quiet", f"--force-with-lease={ref}:", url, f"{head}:{ref}")
                    git(*push, cwd=origin, url=url)
                if not tip or tip == [head]:  # a try before this one that did reach it
                    return name
            raise WorkerError(f"the branches {', '.join(names)} hold other results already")
        except WorkerError:
            if pause is None:
                raise
            time.sleep(pause)
    raise AssertionError("unreachable")


def push(brief: Mapping[str, Any], work: pathlib.Path, state: pathlib.Path) -> dict[str, Any]:
    """Wait for the command to end, push its results whatever its exit code, and report."""
    origin = state / entry.ORIGIN
    commit, item = str(brief["commit"]), str(brief["item"])
    if _killed(work):
        print("sortyard-worker: the command's container was killed", flush=True)
        print_end(work)
        ended: dict[str, Any] = {"exit_code": KILLED, "limit": False, "seconds": None}
    else:
        record = json.loads((state / entry.RECORD).read_text())
        ended = json.loads(entry._sealed(brief, work, entry.held_key(record))[1])
    code, seconds = int(ended["exit_code"]), ended["seconds"]
    outcome = "command-limit" if ended["limit"] else "command-failed" if code else "completed"
    result: dict[str, Any] = {"outcome": outcome, "head": commit, "exit_code": code}
    if seconds is not None:
        result["seconds"] = seconds
    took = f" after {seconds} s" if seconds is not None else ""
    limit = " at its limit" if ended["limit"] else ""
    said = f"The command ended{limit} with exit code {code}{took}, run at {commit}."
    branch = str(brief["results_branch"])
    try:
        head, left = _commit(
            origin, work / entry.CLONE_DIR, commit, str(brief["results"]), item, said
        )
        if left:
            result["left_out_count"] = len(left)
            result["left_out"] = [_short(name) for name in left[:NAMED]]
            print("sortyard-worker: left out of the results:", *left[:LISTED], sep="\n- ")
        if head is not None:
            names = (branch, f"{branch}@{int(brief['dispatch'])}")
            result["results_branch"] = _publish(str(brief["clone_url"]), origin, names, head)
            result["results_commit"] = head
    except (WorkerError, OSError) as error:
        # Never a delivery without its results: a person decides, told why (R5).
        if outcome == "completed":
            result["outcome"] = "command-failed"
        result["reason"] = f"the results were not pushed: {error}"[:500]
    return result
