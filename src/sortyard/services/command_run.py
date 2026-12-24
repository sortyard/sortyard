"""The worker entry point's steps for a command item (sy-command-runs): `clone`, `command`, `push`.

A command Job is a worker Job with no agent (`sortyard.lane.worker.command_manifest`):

- `clone` checks out the commit the item recorded, detached, in the workspace, and makes the
  branch the results will go to (`_start_branch`): created at that commit, then updated with one
  empty commit, "Run started", of this try alone. Unless git reports that it did both, the
  command is never started.
- `command` runs the spec's argv there, with no shell, in place of the agent. Its container
  mounts no brief: it reads `SORTYARD_COMMAND` (the argv, the limit in seconds and the names of
  its secrets, as JSON) and hands the command its environment, the named secrets in it, less this
  worker's own variables.
- `push` waits for that end, commits the results folder on top of "Run started", and pushes it to
  that branch, whatever the exit code, or, when the branch is not there any more as `clone` left
  it, to one new branch, the same name with `-r` added. With both refused a person decides, told
  that the results were not kept.

The branch is this try's alone, `sortyard-results-<item>-<8 random hex digits>`, and is never
deleted, also not after a run that left no results: it is then still at "Run started".

The limit is the Job's own deadline, counted from its start, so the command is stopped a little
before it (SIGTERM to its process group, then SIGKILL). The time is counted from `clone`: the pod
cannot tell how long it waited for a node and its images, so the Job's deadline can come first.
That sends every container SIGTERM: `command` kills the command at once, with no grace beyond the
limit, and `push` goes on, in the time the pod has to end in. A command stopped so has not
completed, whatever its exit code, also when it ended by itself between that notice and the next
look at it. How the command ended is sealed in the sentinel as an agent's end is.

The secrets are kept out of what leaves the pod by their very values: `command` replaces them in
the output before any of it is printed or kept (`_Redactor`). `push` is given the same secrets, by
the same references, for this alone, under fixed names of ours (`CHECK_ENV`), so that a lane's name
(PYTHONPATH, say) changes nothing in it: it takes them out of its environment before anything else,
so no program it starts has them, and no step writes them to a file. A result holding one of them,
or text shaped like a credential, is left out (R5: the check runs in push, outside the command's
reach, before anything is pushed). The folder is read as data, never through a link: regular files
only, at most `RESULTS_LIMIT` bytes in all, the smallest first so the most files are kept.
Every file left out for its size is named in the commit's message, and the first ones in the
result. Those names are the command's words: each text they leave in (the message, the log, the
result) is checked whole, as it is written, and a name that has a part in a credential there is
said in ours (`_cleared`).

The kept log stops at a cap (sortyard.kernel.store.LOG_CAP), and one read of a container's log
stops at another (sortyard.lane.joblog.READ_CAP), which counts the time Kubernetes puts before
every line: a command that prints more would lose its end. Its output is turned into the text the
log keeps (UTF-8, each byte that is not replaced) and counted with those times (`_cost`):
`command` prints the first `LOG_HEAD` bytes as they come, keeps the last `LOG_TAIL` in its own
memory, and prints those once the command has ended. A container killed whole (out of memory, say)
cannot: `push`, which sees its lock let go with nothing sealed, prints them for it, from files in
the memory-backed volume, and reports the command killed. The command could write to those files,
so each piece in them is sealed, already less its secrets, and `push` prints no other (R10).
"""

from __future__ import annotations

import base64
import bisect
import codecs
import collections
import contextlib
import ctypes
import fcntl
import hashlib
import hmac
import itertools
import json
import os
import pathlib
import re
import secrets
import signal
import stat
import subprocess
import sys
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any

from sortyard.redaction import MASK, credential_spans, holds_credential
from sortyard.services import worker as entry
from sortyard.services.worker import WorkerError, git

MODE = "command"
#: What the launcher tells the command's container (sortyard.lane.worker gives it the same name).
COMMAND_ENV = "SORTYARD_COMMAND"
#: What `push` reads the named secrets under, with 0, 1 and so on in their order added
#: (sortyard.lane.worker gives them the same names).
CHECK_ENV = "SORTYARD_CHECK_SECRET_"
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
#: The most bytes of results pushed in all (50 MB); of one command's output printed as it comes,
#: of its end, and of the files left out as `push` prints them, each counted as `_cost` does.
#: Together the last three stay well under the kept log's cap, which counts the text after the
#: collector has masked it (a mask can be longer than what it hides).
RESULTS_LIMIT, LOG_HEAD, LOG_TAIL, LOG_LEFT = 50_000_000, 768 * 1024, 512 * 1024, 64 * 1024
#: What one line costs beside its text: the time Kubernetes gives before it (30 bytes), a space
#: and what a line takes where it is kept. The pieces the end is dropped by, and the bytes after
#: which the other of the two files holding it is written.
STAMP, PIECE, TAIL_FILE = 32, 8 * 1024, 2 * 1024 * 1024
#: In the workspace: the file `command` holds a lock on while it lives. In the memory-backed
#: volume (`_sealed_dir`): its output's end, and when `clone` began. In the state volume,
#: which the command's container does not mount: the branch `clone` made and its tip.
LOCK, TAILS = "command-lock", ("command-log-0", "command-log-1")
BEGAN, BRANCH = "command-began", "command-branch"
#: The seconds between two looks at the command, and the least bytes of a part of a secret
#: value that is one (a whole value, encoded or not, counts whatever its length).
LOOK_SECONDS, TELLING = 0.1, 8
SHORTENED = "sortyard-worker: log shortened: the command's last output follows"
#: Exit codes as a shell gives them: not found, not executable, killed (128 + the signal).
NOT_FOUND, NOT_RUN, KILLED = 127, 126, 128 + signal.SIGKILL
#: The files left out the result names, and the bytes of each; the names the commit's message
#: lists of files left out for another reason than their size (of those it lists every one).
NAMED, NAME_BYTES, LISTED = 5, 240, 5000
#: What is said for the name of a file left out that cannot be shown.
WITHHELD = "a file whose name holds a credential"
#: What this worker's own lines in the log start with; why the results were not kept, and what is
#: said when that cannot be.
OURS, NOT_KEPT = "sortyard-worker: ", "the results were not kept: "
UNSAID = f"{NOT_KEPT}why holds a credential"
#: How often a text is looked through for credentials before every name in it is withheld.
PASSES = 3
_COMMIT = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")


def clone(brief: Mapping[str, Any], work: pathlib.Path, state: pathlib.Path) -> dict[str, Any]:
    """Make the bare clone and the workspace at the recorded commit, by its id when it is on no
    branch now, leave the key as an agent's clone does, and make the results' branch: the last
    step, and one the Job does not go on without."""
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
    item = re.sub(r"[^A-Za-z0-9_-]", "-", str(brief["item"]))
    branch = f"sortyard-results-{item}-{secrets.token_hex(4)}"  # this try's alone
    tip = _start_branch(url, origin, commit, branch, int(brief["dispatch"]))
    (state / BRANCH).write_text(f"{branch} {tip}")
    return {"outcome": "cloned", "head": commit}


def _on_term(handler: Callable[[int, Any], Any]) -> None:
    signal.signal(signal.SIGTERM, handler)


def _end_clone(number: int, frame: Any) -> None:
    raise WorkerError("the Job was ended before the command could start")


def _sealed_dir(work: pathlib.Path) -> pathlib.Path:
    """The memory-backed volume the Job's containers share (R10)."""
    return pathlib.Path(os.environ.get(entry.SEAL_DIR_ENV) or work)


def _forms(values: Iterable[bytes]) -> list[bytes]:
    """The secret `values` as a text could hold them: whole, as they are or encoded (base64, hex,
    URL, JSON), whatever their length; and, where that is long enough to tell, in part: what
    base64 of a longer text shows of a value, at any offset, and each line of several."""
    found: set[bytes] = set()
    for value in values:
        for raw in {value, value.strip()} - {b""}:
            found.add(raw)
            text = raw.decode("utf-8", "surrogateescape")
            found |= {raw.hex().encode(), raw.hex().upper().encode()}
            for whole in (base64.b64encode(raw), base64.urlsafe_b64encode(raw)):
                found |= {whole, whole.rstrip(b"=")}
            for safe in ("/", ""):
                found.add(urllib.parse.quote_from_bytes(raw, safe=safe).encode())
            for ascii_only in (True, False):
                said = json.dumps(text, ensure_ascii=ascii_only)[1:-1]
                found.add(said.encode("utf-8", "surrogateescape"))
            parts: set[bytes] = set()
            for offset in range(3):  # the characters every encoding around it shares
                whole = base64.b64encode(b"\0" * offset + raw)
                bits = 8 * (offset + len(raw))
                part = whole[(8 * offset + 5) // 6 : bits // 6]
                parts |= {part, part.replace(b"+", b"-").replace(b"/", b"_")}
            lines = raw.splitlines()
            parts |= {line.strip() for line in lines if len(lines) > 1}
            found |= {each for each in parts if len(each) >= TELLING}
    return sorted(found, key=len, reverse=True)


class _Redactor:
    """The command's output with every secret value in it (`_forms`) replaced, however the output
    was cut into reads: an end that may be the start of a value is held until it is known."""

    def __init__(self, forms: list[bytes]) -> None:
        self._forms = forms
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


def _cost(data: bytes) -> int:
    """The bytes `data` takes of a read of the container's log."""
    return len(data) + STAMP * data.count(b"\n")


def _within(data: bytes, room: int) -> int:
    """How many of the first bytes of `data` cost at most `room`."""
    at = 0
    while at < len(data):
        end = data.find(b"\n", at)
        text = (len(data) if end < 0 else end) - at
        if end < 0 or text + 1 + STAMP > room:
            return at + max(0, min(text, room))
        room -= text + 1 + STAMP
        at = end + 1
    return at


class _Tail:
    """The last `LOG_TAIL` of what is added to it, in memory."""

    def __init__(self) -> None:
        self._pieces: collections.deque[bytes] = collections.deque()
        self._size = 0

    def add(self, data: bytes) -> None:
        while data:
            size = _within(data, PIECE)
            self._pieces.append(data[:size])
            self._size += _cost(data[:size])
            data = data[size:]
            while self._size > LOG_TAIL:
                self._size -= _cost(self._pieces.popleft())

    def show(self) -> str:
        """Print it, when there is any, from the start of a line; what was printed."""
        if not (data := b"".join(self._pieces)):
            return ""
        text = (data.partition(b"\n")[2] or data).decode("utf-8", "ignore").rstrip("\n")
        sys.stdout.buffer.write(f"\n{SHORTENED}\n{text}\n".encode())
        sys.stdout.buffer.flush()
        return text


class _Log:
    """The command's output on its way to the container's log, less its secrets and as the text
    the log keeps: its first bytes as they come, its last ones at the end (`close`), from this
    process's own memory, which the command cannot read or write. They are also kept, each piece
    sealed, in two files written in turn, for `push` to print if this process is killed."""

    def __init__(self, work: pathlib.Path, key: str, forms: list[bytes]) -> None:
        self._work, self._key, self._tail = work, key, _Tail()
        self._printed = self._number = self._turn = self._size = 0
        self._file: Any = None
        self._redactor = _Redactor(forms)
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def write(self, data: bytes, last: bool = False) -> None:
        text = self._decoder.decode(self._redactor.feed(data, last), last)
        self._write(text.replace("\0", "\ufffd").encode())  # Postgres keeps no NUL

    def _write(self, data: bytes) -> None:
        room = _within(data, max(0, LOG_HEAD - self._printed))
        while 0 < room < len(data) and data[room] & 0xC0 == 0x80:
            room -= 1  # never within a character
        if now := data[:room]:
            sys.stdout.buffer.write(now)
            sys.stdout.buffer.flush()
            self._printed += _cost(now)
        if rest := data[room:]:
            self._printed = LOG_HEAD  # what follows the first bytes left out is never printed
            self._tail.add(rest)
            with contextlib.suppress(OSError):  # a full volume never ends the command
                self._keep(rest)

    def _keep(self, data: bytes) -> None:
        if self._file is None or self._size >= TAIL_FILE:
            if self._file is not None:
                self._file.close()
                self._turn = 1 - self._turn
            path = _sealed_dir(self._work) / TAILS[self._turn]
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            self._file, self._size = os.fdopen(os.open(path, flags, 0o600), "wb", 0), 0
        self._number += 1
        said = base64.b64encode(data)
        # On a line of its own whatever is before it: a piece a full volume cut, say.
        seal = _piece_seal(self._key, self._number, said)
        record = b"\n%d %s %s\n" % (self._number, seal, said)
        self._size += len(record)
        self._file.write(record)

    def close(self) -> None:
        self.write(b"", last=True)
        self._tail.show()


def _piece_seal(key: str, number: int, said: bytes) -> bytes:
    """The seal of one piece of the output's end, with a key made of the Job's for these alone:
    no piece, whose text is the command's, can stand for another sealed record."""
    own = entry._digest(key, TAILS[0], "").encode()
    return hmac.new(own, b"%d %s" % (number, said), hashlib.sha256).hexdigest().encode()


def print_end(work: pathlib.Path, key: str) -> str:
    """Print the end of the output of a command whose container was killed, from the pieces its
    entry point sealed: anything else in those files, which the command could write, is passed
    over. What was printed."""
    pieces: dict[int, bytes] = {}
    for name in TAILS:
        with contextlib.suppress(OSError):
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(_sealed_dir(work) / name, flags), "rb") as file:
                if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                    continue
                lines = file.read(2 * TAIL_FILE).split(b"\n")
            for line in lines:
                found = re.fullmatch(rb"([0-9]{1,18}) ([0-9a-f]{64}) ([A-Za-z0-9+/]+=*)", line)
                if found is None:
                    continue
                number, seal, said = int(found[1]), found[2], found[3]
                if hmac.compare_digest(seal, _piece_seal(key, number, said)):
                    pieces[number] = base64.b64decode(said)
    tail = _Tail()
    for number in sorted(pieces):
        tail.add(pieces[number])
    return tail.show()


def _given(names: Iterable[str]) -> list[bytes]:
    """The values this container was given under the variables `names`."""
    held = {name: os.environb.get(name.encode()) for name in names}
    if missing := sorted(name for name, value in held.items() if value is None):
        raise WorkerError(f"this container was not given {missing}")
    return [value for value in held.values() if value]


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
    log, began, code = _Log(work, key, _forms(values)), time.monotonic(), NOT_RUN
    limited = stopped = False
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
                if limited:  # its grace is within the limit, and ends with it (`told`)
                    _signal(child, signal.SIGTERM)
                    until = time.monotonic() + grace
                    while child.poll() is None and not told and time.monotonic() < until:
                        time.sleep(LOOK_SECONDS)
                _signal(child, signal.SIGKILL)
                child.wait()
                break
            time.sleep(LOOK_SECONDS)
        # Read once the end is seen, not where the command is killed: one that ended by itself
        # after the notice, before the next look, did not complete within the limit either.
        stopped = bool(told) and not limited
        code = child.returncode if child.returncode >= 0 else 128 - child.returncode
        entry._kill_descendants()  # what it left holds the results folder, and the pipe
        relaying.join(timeout=entry.REAP_SECONDS)
        log.close()
    ran = round(time.monotonic() - began)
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


def _tells(texts: Iterable[str], ours: Iterable[str], hidden: list[bytes]) -> bool:
    """Whether one of `texts`, each as it leaves the pod, holds a credential. A value that is in
    `ours`, the same texts in our own words alone, is not told by them."""
    plain = [text.encode("utf-8", "replace") for text in ours]
    others = [value for value in hidden if not any(value in text for text in plain)]
    return any(_secret(text.encode("utf-8", "replace"), others) for text in texts)


def _written(text: str, before: str = "- ") -> tuple[str, ...]:
    """`text` as a line of the log or of the commit's message, after `before`, and as the
    result's JSON writes it, its quotes included."""
    return (before + text, *(json.dumps(text, ensure_ascii=each) for each in (True, False)))


def _spans(data: bytes, values: list[bytes]) -> Iterator[tuple[int, int]]:
    """Where `data` holds a credential, as `_secret` finds one."""
    yield from credential_spans(data.decode("latin-1"))
    for value in values:
        at = data.find(value)
        while at >= 0:
            yield at, at + len(value)
            at = data.find(value, at + 1)


def _cleared(lines: list[str], plain: list[str], hidden: list[bytes]) -> list[str]:
    """`lines`, which leave the pod as one text, less the credentials that text holds: each line
    a value reaches into, itself clean or not, is said as `plain` says it. `plain` is the same
    lines in our own words alone, so a value in that text is not told by it."""

    def encoded(each: list[str]) -> list[bytes]:
        return [line.encode("utf-8", "replace") + b"\n" for line in each]

    ours = b"".join(encoded(plain))
    others = [value for value in hidden if value not in ours]
    for _ in range(PASSES):  # our words can complete a value in their turn
        data = encoded(lines)
        starts = [0, *itertools.accumulate(map(len, data))]
        told = {
            n
            for start, end in _spans(b"".join(data), others)
            for n in range(bisect.bisect_right(starts, start) - 1, bisect.bisect_left(starts, end))
            if lines[n] != plain[n]
        }
        if not told:
            return lines
        lines = [plain[n] if n in told else line for n, line in enumerate(lines)]
    return plain


def _left(path: tuple[str, ...], why: str, hidden: list[bytes], size: str = "") -> tuple[str, str]:
    """The file `path` left out, and why (after its `size`, when that is why), as every place
    names it; and the same in our own words alone, for a place where the first would complete a
    credential with what is around it (`_cleared`). Its name is text no other path has: a
    backslash is doubled, and each byte of what is not printable, or not UTF-8, is `\\xNN`. One
    that holds a credential is not shown, nor one that would as it is written: escaping, quotes
    or the words around it can spell a value the name itself does not hold. Nor is such a size,
    which is the command's too."""
    raw = os.fsencode("/".join(path))
    text = raw.decode("utf-8", "surrogateescape").replace("\\", "\\\\")
    shown = "".join(char if char.isprintable() else _escaped(char) for char in text)
    names = [WITHHELD] if _secret(raw + b"\n" + shown.encode(), hidden) else [shown, WITHHELD]
    plain = f"{WITHHELD} ({why})"
    sized = why.replace("size: ", f"size: {size}, ", 1) if size else why
    for said in (f"{name} ({reason})" for name in names for reason in (sized, why)):
        if not _tells(_written(said), _written(plain), hidden):
            return said, plain
    return plain, plain


def _escaped(char: str) -> str:
    return "".join(f"\\x{byte:02x}" for byte in char.encode("utf-8", "surrogateescape"))


def _short(name: str, plain: str, hidden: list[bytes]) -> str:
    """`name`, one of `_left`, cut to what the result has room for."""
    text = name
    while len(json.dumps(text)) > NAME_BYTES:  # its end says which file it is
        text = "..." + text[len(text) // 8 + 4 :]
    # The cut can spell a value too.
    return plain if _tells(_written(text), _written(plain), hidden) else text


def _why(error: Exception, hidden: list[bytes]) -> str:
    """Why the results were not kept, on one line. An `OSError` names a file by its raw or
    escaped name, so only what went wrong is said of it."""
    said = (error.strerror or type(error).__name__) if isinstance(error, OSError) else str(error)
    reason = " ".join(f"{NOT_KEPT}{said}".split())
    told = _tells(_written(reason, OURS), _written(NOT_KEPT, OURS), hidden)
    return UNSAID if told else reason


def _quoted(path: tuple[str, ...]) -> bytes:
    """`path` as `git fast-import` reads any name: every byte of it escaped."""
    return b'"' + b"".join(b"\\%03o" % byte for byte in os.fsencode("/".join(path))) + b'"'


def _commit(
    origin: pathlib.Path,
    workspace: pathlib.Path,
    tip: str,
    folder: str,
    item: str,
    said: str,
    hidden: list[bytes],
) -> tuple[str | None, list[tuple[str, str]]]:
    """Commit the results folder on top of `tip` in the bare clone: the new commit (None when
    the folder is missing or empty) and every file left out, with why (`_left`), those left out
    for their size first. The folder in the commit is what the command left there and nothing
    else, ignored files included. No file holding one of `hidden` (`_forms`) is in it."""
    left, large = list[tuple[str, str]](), list[tuple[str, str]]()
    wanted = list[tuple[int, tuple[str, ...]]]()
    parts = tuple(folder.split("/"))
    ref = "refs/sortyard/results"
    root = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    env = {**entry._without_token(), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    try:
        for path, size, why in _files(root, parts):
            if why:
                left.append(_left(path, why, hidden))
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
                if total + size > RESULTS_LIMIT:
                    why = "size: over the 50 MB in all"
                    large.append(_left(path, why, hidden, f"{size} bytes"))
                    continue
                try:
                    with os.fdopen(_below(root, path, os.O_RDONLY), "rb") as file:
                        mode = os.fstat(file.fileno()).st_mode
                        data = file.read(size)
                except OSError:
                    left.append(_left(path, "it cannot be read", hidden))
                    continue
                if not stat.S_ISREG(mode):
                    left.append(_left(path, "not a regular file", hidden))
                elif _secret(data, hidden) or _secret(os.fsencode("/".join(path)), hidden):
                    left.append(_left(path, "it holds a credential", hidden))
                else:
                    total += len(data)
                    kept.append((_quoted(path), 0o755 if mode & 0o100 else 0o644, len(kept) + 1))
                    stream.write(b"blob\nmark :%d\ndata %d\n" % (len(kept), len(data)))
                    stream.write(data + b"\n")
            lines = plain = [f"Results of {item}", "", said]
            if large or left:
                named = [*large, *left[:LISTED]]  # every one of a size too large (the spec)
                more = [f"- and {len(left) - LISTED} more"] if len(left) > LISTED else []
                head = [*lines, "", f"Left out ({len(large) + len(left)}):"]
                lines = [*head, *(f"- {name}" for name, _ in named), *more]
                plain = [*head, *(f"- {name}" for _, name in named), *more]
            message = "\n".join(_cleared(lines, plain, hidden)).encode("utf-8", "replace") + b"\n"
            stream.write(b"commit %s\n" % ref.encode())
            who = b"sortyard-worker <worker@sortyard.invalid> %d +0000\n" % int(time.time())
            stream.write(b"committer " + who + b"data %d\n" % len(message) + message)
            stream.write(b"from %s\nD %s\n" % (tip.encode(), _quoted(parts)))
            for name, mode, mark in kept:
                stream.write(b"M 100%o :%d %s\n" % (mode, mark, name))
            stream.write(b"\ndone\n")
        if to_git.wait():
            tail = (origin / "results-import.log").read_text(errors="replace").strip()[-300:]
            raise WorkerError(f"the results could not be committed: {tail}")
    finally:
        os.close(root)
    return git("rev-parse", "--verify", f"{ref}^{{commit}}", cwd=origin), [*large, *left]


def _pushed(url: str, origin: pathlib.Path, head: str, branch: str, tip: str) -> None:
    """Move `branch` on the remote from `tip` (none: create it) to `head`. Git takes a branch
    already at `head` for a push that worked, whatever the lease says (`=`): only its word that
    this push created the branch (`*`), or moved it on (a space), counts."""
    ref = f"refs/heads/{branch}"
    lease = f"--force-with-lease={ref}:{tip}"
    said = git("push", "--porcelain", lease, url, f"{head}:{ref}", cwd=origin, url=url)
    done = f"{' ' if tip else '*'}\t{head}:{ref}\t"
    if not any(line.startswith(done) for line in said.splitlines()):
        raise WorkerError(f"git did not {'update' if tip else 'create'} the branch {branch}")


def _start_branch(url: str, origin: pathlib.Path, commit: str, branch: str, dispatch: int) -> str:
    """Create `branch` at `commit`, then push one empty commit to it: both that the results need
    are proven before the command starts. The commit names this try and a random value, so no
    other writer has it. The branch's tip."""
    _pushed(url, origin, commit, branch, "")
    who = ("-c", "user.name=sortyard-worker", "-c", "user.email=worker@sortyard.invalid")
    said = f"Run started\n\nTry: {branch}, dispatch {dispatch}\nNonce: {secrets.token_hex(16)}"
    tip = git(*who, "commit-tree", "-p", commit, "-m", said, f"{commit}^{{tree}}", cwd=origin)
    _pushed(url, origin, tip, branch, commit)
    return tip


def _publish(url: str, origin: pathlib.Path, head: str, branch: str, tip: str) -> str:
    """Push the results `head` to the `branch` that `clone` left at `tip` or, when that is
    refused, to one new branch beside it; the branch they are on."""
    try:
        _pushed(url, origin, head, branch, tip)
        return branch
    except WorkerError as refused:
        try:
            _pushed(url, origin, head, f"{branch}-r", "")
        except WorkerError as error:
            raise WorkerError(f"{branch}: {refused}; {branch}-r: {error}") from error
        return f"{branch}-r"


def _reported(
    result: dict[str, Any], left: list[tuple[str, str]], before: list[str], hidden: list[bytes]
) -> dict[str, Any]:
    """Print what was `left` out and why the results were not kept, and give the `result` to
    report: each clean as the whole text it leaves the pod in. The log is one text with what this
    container printed `before`, and with the result, which is printed after it."""
    plain = dict(result)
    if left:
        named = left[:NAMED]
        result = {**result, "left_out": [_short(*each, hidden) for each in named]}
        plain["left_out"] = [own for _, own in named]
    if "reason" in result:
        plain["reason"] = UNSAID

    def said(each: dict[str, Any]) -> list[str]:
        forms = itertools.product((True, False), ((",", ":"), (", ", ": ")))
        return [json.dumps(each, ensure_ascii=ascii, separators=apart) for ascii, apart in forms]

    if _tells(said(result), said(plain), hidden):
        result = plain
    lines, own, room = list(before), list(before), LOG_LEFT
    if left:
        lines.append(f"{OURS}left out of the results:")
        own.append(lines[-1])
    for name, other in left:
        room -= max(len(name.encode()), len(other)) + 3 + STAMP
        if room < 0:
            lines.append(f"- and more, {len(left)} in all: the results commit's message names them")
            own.append(lines[-1])
            break
        lines.append(f"- {name}")
        own.append(f"- {other}")
    if "reason" in result:
        lines.append(OURS + result["reason"])
        own.append(OURS + UNSAID)
    last = said(result)[0]  # as the entry point prints it
    *shown, end = _cleared([*lines, last], [*own, said(plain)[0]], hidden)
    if shown := shown[len(before) :]:
        print(*shown, sep="\n", flush=True)
    return result if end == last else plain


def push(brief: Mapping[str, Any], work: pathlib.Path, state: pathlib.Path) -> dict[str, Any]:
    """Wait for the command to end, push its results whatever its exit code, and report."""
    told: list[int] = []  # the Job's deadline tells the pod to end: the results are pushed yet
    _on_term(lambda number, frame: told.append(number))
    asked = json.loads(os.environ[COMMAND_ENV])["secrets"]
    names = [f"{CHECK_ENV}{number}" for number in range(len(asked))]
    hidden: list[bytes] = []
    unchecked: WorkerError | None = None  # a secret is missing: no result can be checked
    try:
        hidden = _forms(_given(names))
    except WorkerError as error:
        unchecked = error
    for name in names:  # no program started from here on has them
        os.environ.pop(name, None)
    origin = state / entry.ORIGIN
    commit, item = str(brief["commit"]), str(brief["item"])
    key = entry.held_key(json.loads((state / entry.RECORD).read_text()))
    before, left = list[str](), list[tuple[str, str]]()
    if _killed(work, told):
        print("sortyard-worker: the command's container was killed", flush=True)
        before.append(print_end(work, key))
        ended: dict[str, Any] = {"exit_code": KILLED, "limit": False, "seconds": None}
    else:
        ended = json.loads(entry._sealed(brief, work, key)[1])
    code, seconds = int(ended["exit_code"]), ended["seconds"]
    failed = code or ended.get("stopped")  # stopped, it did not complete, whatever its code
    outcome = "command-limit" if ended["limit"] else "command-failed" if failed else "completed"
    result: dict[str, Any] = {"outcome": outcome, "head": commit, "exit_code": code}
    if seconds is not None:
        result["seconds"] = seconds
    if ended.get("stopped"):  # by the Job's deadline or not, the launcher knows
        result["stopped"] = True
    took = f" after {seconds} s" if seconds is not None else ""
    limit = " at its limit" if ended["limit"] else ""
    said = f"The command ended{limit} with exit code {code}{took}, run at {commit}."
    try:
        if unchecked is not None:
            raise unchecked
        branch, tip = (state / BRANCH).read_text().split()
        head, left = _commit(
            origin, work / entry.CLONE_DIR, tip, str(brief["results"]), item, said, hidden
        )
        if left:
            result["left_out_count"] = len(left)
        if head is not None:
            url = str(brief["clone_url"])
            result["results_branch"] = _publish(url, origin, head, branch, tip)
            result["results_commit"] = head
    except (WorkerError, OSError) as error:
        # Never a delivery without its results: a person decides, told why (R5).
        if outcome == "completed":
            result["outcome"] = "command-failed"
        result["reason"] = _why(error, hidden)[:500]
    return _reported(result, left, before, hidden)
