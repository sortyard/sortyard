"""The worker entry point's steps for a command item (sy-command-runs): `clone`, `command`, `push`.

A command Job is a worker Job with no agent (`sortyard.lane.worker.command_manifest`):

- `clone` checks out the commit the item recorded, detached, in the workspace.
- `command` runs the spec's argv there, with no shell, in place of the agent. Its container
  mounts no brief: it reads `SORTYARD_COMMAND` (the argv, the limit in seconds and the names of
  its secrets, as JSON) and hands the command its environment, the named secrets in it, less this
  worker's own variables.
- `push` waits for that end, commits the results folder on top of the commit, and pushes it to a
  new branch, whatever the exit code: `results/<item>`, or the first of three other names when
  that one cannot be had (`_names`). A branch already there (an earlier try's) is never replaced.

The limit is the Job's own deadline, counted from its start, so the command is stopped a little
before it (SIGTERM to its process group, then SIGKILL) and is gone by then. The Job's deadline
itself sends every container SIGTERM: `command` stops the command at once, and `push` goes on, in
the time the pod has to end in. How the command ended is sealed in the sentinel as an agent's
end is.

The secrets are kept out of what leaves the container by their very values: `command` replaces
them in the output before any of it is printed or kept (`_Redactor`), and, before the command
starts, seals the values it was given, in the memory-backed volume, for `push`. A result holding
one of them, or text shaped like a credential, is left out (R5: the check runs in push, outside
the command's reach, before anything is pushed). With no such record, or one that is not the
entry point's, nothing is pushed. The folder is read as data, never through a link: regular files
only, at most `RESULTS_LIMIT` bytes in all, the smallest first so the most files are kept. Every
file left out for its size is named in the commit's message, and the first ones in the result.

The kept log stops at a cap (sortyard.kernel.store.LOG_CAP), so a command that prints more would
lose its end. Its output is turned into the text the log keeps (UTF-8, each byte that is not
replaced) before it is counted: `command` prints the first `LOG_HEAD` bytes as they come, keeps
the last `2 * LOG_TAIL` in memory-backed files, and prints those once the command has ended. A
container killed whole (out of memory, say) cannot: `push`, which sees its lock let go with
nothing sealed, prints them for it and reports the command killed.
"""

from __future__ import annotations

import base64
import codecs
import contextlib
import ctypes
import fcntl
import hashlib
import hmac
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
import urllib.parse
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any

from sortyard.redaction import MASK, holds_credential
from sortyard.services import worker as entry
from sortyard.services.worker import WorkerError, git

MODE = "command"
#: What the launcher tells the command's container (sortyard.lane.worker gives it the same name).
COMMAND_ENV = "SORTYARD_COMMAND"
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
#: of each of the two files that hold its end, and of the files left out as `push` prints them.
#: Together the last three stay well under the kept log's cap, which counts the text after the
#: collector has masked it (a mask can be longer than what it hides).
RESULTS_LIMIT, LOG_HEAD, LOG_TAIL, LOG_LEFT = 50_000_000, 768 * 1024, 256 * 1024, 64 * 1024
#: In the workspace: the file `command` holds a lock on while it lives. In the memory-backed
#: volume (`_sealed_dir`): its output's end, the values it was given, and when `clone` began.
LOCK, TAILS = "command-lock", ("command-log-0", "command-log-1")
VALUES, BEGAN = "command-values", "command-began"
#: The seconds between two looks at the command, and the least bytes of an encoded or partial
#: secret value that is one (a value itself counts whatever its length).
LOOK_SECONDS, TELLING = 0.1, 8
SHORTENED = "sortyard-worker: log shortened: the command's last output follows"
#: Exit codes as a shell gives them: not found, not executable, killed (128 + the signal).
NOT_FOUND, NOT_RUN, KILLED = 127, 126, 128 + signal.SIGKILL
#: How the results push is tried again, in seconds; the files left out the result names, and the
#: bytes of each; the names the commit's message lists of files left out for another reason than
#: their size (of those it lists every one).
RETRY, NAMED, NAME_BYTES, LISTED = (2.0, 10.0, 30.0, 60.0, 120.0), 5, 240, 5000
_COMMIT = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")


def clone(brief: Mapping[str, Any], work: pathlib.Path, state: pathlib.Path) -> dict[str, Any]:
    """Make the bare clone and the workspace at the recorded commit, by its id when it is on no
    branch now, and leave the key as an agent's clone does."""
    began = time.time()
    _on_term(_end_clone)  # nothing runs yet: a Job past its deadline ends here at once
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
    entry._put(_sealed_dir(work) / BEGAN, json.dumps(began))
    entry.hand_key(work, state, {"before": commit})
    return {"outcome": "cloned", "head": commit}


def _on_term(handler: Callable[[int, Any], Any]) -> None:
    signal.signal(signal.SIGTERM, handler)


def _end_clone(number: int, frame: Any) -> None:
    raise WorkerError("the Job was ended before the command could start")


def _sealed_dir(work: pathlib.Path) -> pathlib.Path:
    """The memory-backed volume the Job's containers share (R10)."""
    return pathlib.Path(os.environ.get(entry.SEAL_DIR_ENV) or work)


def _forms(values: Iterable[bytes]) -> list[bytes]:
    """The secret `values` as a text could hold them: as they are, whatever their length; and,
    where that is long enough to tell, encoded (base64 at any offset, hex, URL, JSON) and, for a
    value of several lines, each line."""
    found: set[bytes] = set()
    for value in values:
        for raw in {value, value.strip()} - {b""}:
            found.add(raw)
            text = raw.decode("utf-8", "surrogateescape")
            encoded = {raw.hex().encode(), raw.hex().upper().encode()}
            for safe in ("/", ""):
                encoded.add(urllib.parse.quote_from_bytes(raw, safe=safe).encode())
            for ascii_only in (True, False):
                said = json.dumps(text, ensure_ascii=ascii_only)[1:-1]
                encoded.add(said.encode("utf-8", "surrogateescape"))
            for offset in range(3):  # the characters every encoding around it shares
                whole = base64.b64encode(b"\0" * offset + raw)
                bits = 8 * (offset + len(raw))
                part = whole[(8 * offset + 5) // 6 : bits // 6]
                encoded |= {part, part.replace(b"+", b"-").replace(b"/", b"_")}
            lines = raw.splitlines()
            encoded |= {line.strip() for line in lines if len(lines) > 1}
            found |= {each for each in encoded if len(each) >= TELLING}
    return sorted(found, key=len, reverse=True)


class _Redactor:
    """The command's output with every secret value in it (`_forms`) replaced, however the output
    was cut into reads: an end that may be the start of a value is held until it is known."""

    def __init__(self, forms: list[bytes]) -> None:
        self._forms, self._longest = forms, max(map(len, forms), default=0)
        self._held, self._covered = b"", 0  # its first `_covered` bytes are a value's already

    def feed(self, data: bytes, last: bool = False) -> bytes:
        text = self._held + data
        spans = [(0, self._covered)] if self._covered else []
        for form in self._forms:
            at = text.find(form)
            while at >= 0:
                spans.append((at, at + len(form)))
                at = text.find(form, at + 1)
        cut = self._open(text)
        if last:
            if len(text) - cut >= TELLING // 2:  # cut short, it still shows most of a value
                spans.append((cut, len(text)))
            cut = len(text)
        out, done, inside = bytearray(), 0, bool(self._covered)
        for start, end in sorted(spans):
            if start >= cut:
                break
            if start > done or (start == done and not inside):
                out += text[done:start] + MASK.encode()
            done, inside = max(done, end), True
        out += text[done:cut]
        self._held, self._covered = text[cut:], max(0, done - cut)
        return bytes(out)

    def _open(self, text: bytes) -> int:
        """Where the earliest end of `text` that starts a value, and is not all of it, begins."""
        first = len(text)
        for form in self._forms:
            at = text.find(form[:1], max(0, len(text) - len(form) + 1), first)
            while at >= 0:
                if form.startswith(text[at:]):
                    first = at
                    break
                at = text.find(form[:1], at + 1, first)
        return first


class _Log:
    """The command's output on its way to the container's log, less its secrets and as the text
    the log keeps: its first bytes as they come, its last ones kept in two files written in turn,
    and printed at the end (`close`)."""

    def __init__(self, work: pathlib.Path, forms: list[bytes]) -> None:
        self._work, self._printed, self._turn, self._size = work, 0, 0, 0
        self._file: Any = None
        self._redactor = _Redactor(forms)
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def write(self, data: bytes, last: bool = False) -> None:
        text = self._decoder.decode(self._redactor.feed(data, last), last)
        self._write(text.replace("\0", "\ufffd").encode())  # Postgres keeps no NUL

    def _write(self, data: bytes) -> None:
        room = max(0, LOG_HEAD - self._printed)
        while 0 < room < len(data) and data[room] & 0xC0 == 0x80:
            room -= 1  # never within a character
        if now := data[:room]:
            sys.stdout.buffer.write(now)
            sys.stdout.buffer.flush()
            self._printed += len(now)
        if rest := data[room:]:
            self._printed = LOG_HEAD  # what follows the first bytes left out is never printed
            with contextlib.suppress(OSError):  # a full volume loses the end, never the command
                self._keep(rest)

    def _keep(self, data: bytes) -> None:
        while data:
            if self._file is None or self._size >= LOG_TAIL:
                if self._file is not None:
                    self._file.close()
                    self._turn = 1 - self._turn
                path = _sealed_dir(self._work) / TAILS[self._turn]
                with contextlib.suppress(FileNotFoundError):
                    path.unlink()
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                self._file, self._size = os.fdopen(os.open(path, flags, 0o600), "wb", 0), 0
            now, data = data[: LOG_TAIL - self._size], data[LOG_TAIL - self._size :]
            self._file.write(now)
            self._size += len(now)

    def close(self) -> None:
        self.write(b"", last=True)
        if self._file is not None:
            with contextlib.suppress(OSError):
                self._file.close()
            print_end(self._work, self._turn)


def print_end(work: pathlib.Path, last: int | None = None) -> None:
    """Print the end of the command's output kept for it, the file written last at the end
    (`last`, else by their times), from the start of a line."""
    parts: list[tuple[float, bytes]] = []
    for turn, name in enumerate(TAILS):
        with contextlib.suppress(OSError):
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(_sealed_dir(work) / name, flags), "rb") as file:
                seen = os.fstat(file.fileno())
                if stat.S_ISREG(seen.st_mode):
                    order = seen.st_mtime if last is None else float(turn == last)
                    parts.append((order, file.read(LOG_TAIL)))
    if not parts:
        return
    data = b"".join(data for _, data in sorted(parts, key=lambda part: part[0]))
    text = (data.partition(b"\n")[2] or data).decode("utf-8", "ignore").rstrip("\n")
    sys.stdout.buffer.write(f"\n{SHORTENED}\n{text}\n".encode())
    sys.stdout.buffer.flush()


def _given(names: Iterable[str]) -> list[bytes]:
    """The values this container was given under the secrets' `names`."""
    held = {name: os.environb.get(name.encode()) for name in names}
    if missing := sorted(name for name, value in held.items() if value is None):
        raise WorkerError(f"the command's container was not given {missing}")
    return [value for value in held.values() if value]


def _seal_values(work: pathlib.Path, key: str, values: list[bytes]) -> None:
    """Leave push the very values the command is given, sealed: the command, which could write
    there, cannot write a record push takes."""
    said = json.dumps([base64.b64encode(value).decode() for value in values])
    record = {"values": said, "digest": entry._digest(key, VALUES, said)}
    entry._put(_sealed_dir(work) / VALUES, json.dumps(record))


def _sealed_values(work: pathlib.Path, key: str) -> list[bytes]:
    """The values the command was given, as its container sealed them before it ran."""
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(_sealed_dir(work) / VALUES, flags), "rb") as file:
            record = json.loads(file.read())
        said, digest = record["values"], record["digest"]
        if not hmac.compare_digest(digest.encode(), entry._digest(key, VALUES, said).encode()):
            raise ValueError("another digest")
        return [base64.b64decode(value) for value in json.loads(said)]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise WorkerError(
            "the results could not be checked for the command's secrets: the values it was given"
            " are not on record"
        ) from error


def _environment(deadline: str | None) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in OWN_ENV}
    return {**env, **({entry.DEADLINE_ENV: deadline} if deadline else {})}


def _signal(child: subprocess.Popen[bytes], number: int) -> None:
    with contextlib.suppress(OSError):
        os.killpg(child.pid, number)


def _since_clone(work: pathlib.Path, limit: float) -> float:
    """The seconds of the limit gone since the Job's `clone` began, as near as its pod can tell
    to the Job's start; the Job's own deadline ends the rest (`told`)."""
    began = float(json.loads((_sealed_dir(work) / BEGAN).read_text()))
    return min(max(0.0, time.time() - began), limit)


def command(work: pathlib.Path) -> dict[str, Any]:
    """Run the command to its end or its limit, then seal how it ended. A program that cannot be
    run is a command that failed (127 or 126, as a shell says it), not a step that did."""
    if unsafe := entry._privileged(pathlib.Path(entry.PROC_STATUS).read_text()):
        raise WorkerError(f"the command's container holds {unsafe}: its end could not be sealed")
    asked = json.loads(os.environ[COMMAND_ENV])
    argv, limit = [str(part) for part in asked["argv"]], float(asked["seconds"])
    told: list[int] = []  # the pod was told to end: the Job's deadline, or an eviction
    _on_term(lambda number, frame: told.append(number))
    grace = min(float(entry.STOP_GRACE), limit / 10)
    seconds = max(0.0, limit - grace - _since_clone(work, limit))
    values = _given(asked["secrets"])
    key = entry._key_path(work).read_text()
    _seal_values(work, key, values)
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
    log, began, limited, code = _Log(work, _forms(values)), time.monotonic(), False, NOT_RUN
    sys.stdout.flush()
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
        log.write(f"sortyard-worker: the command could not be run: {error}\n".encode())
        log.close()
        code = NOT_FOUND if isinstance(error, FileNotFoundError) else NOT_RUN
    else:

        def relay() -> None:
            assert child.stdout is not None
            while data := os.read(child.stdout.fileno(), 65536):
                log.write(data)

        relaying = threading.Thread(target=relay, daemon=True)
        relaying.start()
        while child.poll() is None:
            limited = time.monotonic() - began >= seconds
            if limited or told:
                _signal(child, signal.SIGTERM)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    child.wait(timeout=grace)
                _signal(child, signal.SIGKILL)
                child.wait()
                break
            time.sleep(LOOK_SECONDS)
        code = child.returncode if child.returncode >= 0 else 128 - child.returncode
        entry._kill_descendants()  # what it left holds the results folder, and the pipe
        relaying.join(timeout=entry.REAP_SECONDS)
        log.close()
    ran = round(time.monotonic() - began)
    stopped = bool(told) and not limited
    ended = f"stopped at its limit of {limit / 60:g} minutes" if limited else "ended"
    ended = "stopped, as its pod was told to end" if stopped else ended
    print(f"sortyard-worker: the command {ended}: exit code {code}, {ran} s", flush=True)
    answer = json.dumps({"exit_code": code, "limit": limited, "seconds": ran, "stopped": stopped})
    digest = entry._digest(key, str(code), answer)
    sealed = {"status": str(code), "answer": answer, "digest": digest}
    entry._put(work / entry.SENTINEL, json.dumps(sealed))
    os.close(handle)
    return {"outcome": "command-ended", "exit_code": code}


def _killed(work: pathlib.Path, told: list[int]) -> bool:
    """Wait until the command's container has said how the command ended, or is gone; whether it
    is gone with nothing said. `told`: this pod was told to end."""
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
        if told and not os.path.lexists(lock):
            raise WorkerError("the Job was ended before the command started")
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
    origin: pathlib.Path,
    workspace: pathlib.Path,
    commit: str,
    folder: str,
    item: str,
    said: str,
    hidden: list[bytes],
) -> tuple[str | None, list[str]]:
    """Commit the results folder on top of `commit` in the bare clone: the new commit (None when
    the folder is missing or empty) and every file left out, with why, those left out for their
    size first. The folder in the commit is what the command left there and nothing else, ignored
    files included. No file holding one of `hidden` (`_forms`) is in it."""
    left, large, wanted = list[str](), list[str](), list[tuple[int, tuple[str, ...]]]()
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
                    large.append(f"{shown} (size: {size} bytes, over the 50 MB in all)")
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
            if large or left:
                named = [*large, *left[:LISTED]]  # every one of a size too large (the spec)
                lines += ["", f"Left out ({len(large) + len(left)}):", *(f"- {n}" for n in named)]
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
    return git("rev-parse", "--verify", f"{ref}^{{commit}}", cwd=origin), [*large, *left]


def _names(brief: Mapping[str, Any]) -> tuple[str, ...]:
    """The branches the results may go to, in order. Git holds no branch below another, so an
    item `RUN-1/child` has no use of the first two once `results/RUN-1` is there, nor `RUN-1`
    once the child's is. The last two are this dispatch's alone (its digest), with nothing of the
    item's own `/`: the third fails only where a branch `results` is, and the last not even then."""
    item, dispatch, first = str(brief["item"]), int(brief["dispatch"]), str(brief["results_branch"])
    whose = "\0".join((str(brief.get("tenant", "")), item, str(dispatch)))
    plain = re.sub(r"[^A-Za-z0-9_-]+", "-", item)[:80].strip("-") or "item"
    own = f"{plain}@{dispatch}-{hashlib.sha256(whose.encode()).hexdigest()[:12]}"
    return first, f"{first}@{dispatch}", f"results/{own}", f"results-{own}"


def _heads(url: str, origin: pathlib.Path, names: tuple[str, ...]) -> dict[str, str]:
    """The remote's branches that are one of `names`, or above or below one: each one's tip."""
    asked: dict[str, None] = {}
    for name in names:
        parts = name.split("/")
        asked |= dict.fromkeys("/".join(parts[:n]) for n in range(1, len(parts) + 1))
        asked[f"{name}/*"] = None
    refs = [f"refs/heads/{each}" for each in asked]
    lines = git("ls-remote", url, *refs, cwd=origin, url=url).splitlines()
    pairs = (line.split("\t", 1) for line in lines)
    return {ref.removeprefix("refs/heads/"): tip for tip, ref in pairs}


def _free(name: str, heads: Mapping[str, str]) -> bool:
    return not any(
        name == other or name.startswith(f"{other}/") or other.startswith(f"{name}/")
        for other in heads
    )


def _publish(url: str, origin: pathlib.Path, names: tuple[str, ...], head: str) -> str:
    """Push `head` to the first of the branches `names` that can be made, and never over one
    that is there; the branch it is on. Tried again a few times: hours of work wait on it."""
    for pause in (*RETRY, None):
        try:
            failed: WorkerError | None = None
            for name in names:
                heads = _heads(url, origin, names)
                if on := [each for each in names if heads.get(each) == head]:
                    return on[0]  # a push before this one that did reach it
                if not _free(name, heads):
                    continue
                ref = f"refs/heads/{name}"
                push = ("push", "--quiet", f"--force-with-lease={ref}:", url, f"{head}:{ref}")
                try:
                    git(*push, cwd=origin, url=url)
                    return name
                except WorkerError as error:  # refused by a rule for this name, say: the next
                    failed = error
            raise failed or WorkerError(f"none of the branches {', '.join(names)} can be made")
        except WorkerError:
            if pause is None:
                raise
            time.sleep(pause)
    raise AssertionError("unreachable")


def _print_left(left: list[str]) -> None:
    lines, room = ["sortyard-worker: left out of the results:"], LOG_LEFT
    for name in left:
        room -= len(name.encode()) + 3
        if room < 0:
            lines.append(f"- and more, {len(left)} in all: the results commit's message names them")
            break
        lines.append(f"- {name}")
    print(*lines, sep="\n", flush=True)


def push(brief: Mapping[str, Any], work: pathlib.Path, state: pathlib.Path) -> dict[str, Any]:
    """Wait for the command to end, push its results whatever its exit code, and report."""
    told: list[int] = []  # the Job's deadline tells the pod to end: the results are pushed yet
    _on_term(lambda number, frame: told.append(number))
    origin = state / entry.ORIGIN
    commit, item = str(brief["commit"]), str(brief["item"])
    key = entry.held_key(json.loads((state / entry.RECORD).read_text()))
    if _killed(work, told):
        print("sortyard-worker: the command's container was killed", flush=True)
        print_end(work)
        ended: dict[str, Any] = {"exit_code": KILLED, "limit": False, "seconds": None}
    else:
        ended = json.loads(entry._sealed(brief, work, key)[1])
    code, seconds = int(ended["exit_code"]), ended["seconds"]
    outcome = "command-limit" if ended["limit"] else "command-failed" if code else "completed"
    result: dict[str, Any] = {"outcome": outcome, "head": commit, "exit_code": code}
    if seconds is not None:
        result["seconds"] = seconds
    if ended.get("stopped"):  # by the Job's deadline or not, the launcher knows
        result["stopped"] = True
    took = f" after {seconds} s" if seconds is not None else ""
    limit = " at its limit" if ended["limit"] else ""
    said = f"The command ended{limit} with exit code {code}{took}, run at {commit}."
    try:
        hidden = _forms(_sealed_values(work, key))
        head, left = _commit(
            origin, work / entry.CLONE_DIR, commit, str(brief["results"]), item, said, hidden
        )
        if left:
            result["left_out_count"] = len(left)
            result["left_out"] = [_short(name) for name in left[:NAMED]]
            _print_left(left)
        if head is not None:
            url = str(brief["clone_url"])
            result["results_branch"] = _publish(url, origin, _names(brief), head)
            result["results_commit"] = head
    except (WorkerError, OSError) as error:
        # Never a delivery without its results: a person decides, told why (R5).
        if outcome == "completed":
            result["outcome"] = "command-failed"
        result["reason"] = f"the results were not pushed: {error}"[:500]
    return result
