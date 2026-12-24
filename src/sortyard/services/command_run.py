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
  that the results were not kept. While it waits it saves the folder to the same branch every
  `SNAPSHOT_SECONDS`, by the same code (`_Results`): a snapshot that fails or finds nothing new is
  skipped, and never touches the command.

A restarted item's try goes on from the one before it (sy-command-restart-from-results): the brief
names that try's results branch and commit (`earlier`), and `clone` puts the results folder it finds
there into the checkout and into this try's own "Run started" commit, so a try that dies before
its first snapshot hands on what it was given. When they cannot be read the command never starts.

The branch is this try's alone, `sortyard-results-<item>-<8 random hex digits>`, and is never
deleted, also not after a run that left no results: it is then still at "Run started", or at its
last snapshot with the folder taken out.

The limit is the Job's own deadline, counted from its start, so the command is stopped a little
before it (SIGTERM to its process group, then SIGKILL). The deadline comes first when the pod waited
long to start: it sends every container SIGTERM, `command` kills the command at once, and `push`
goes on, in the time the pod has to end in. A command whose end was not seen before that was stopped
by it, whatever its exit code. How the command ended is sealed in the sentinel as an agent's end is.

The secrets are kept out of what leaves the pod by their very values: `command` replaces them in
the output before any of it is printed or kept (`_Redactor`). `push` is given the same secrets, by
the same references, for this alone, under fixed names of ours (`CHECK_ENV`), so that a lane's name
(PYTHONPATH, say) changes nothing in it: it takes them out of its environment before anything else,
so no program it starts has them, and no step writes them to a file. A result holding one of them,
or text shaped like a credential, is left out (R5: the check runs in push, outside the command's
reach, before anything is pushed). The folder is read as data, never through a link: regular files
only, at most `RESULTS_LIMIT` bytes in all, the smallest first so the most files are kept.
What `push` says and reports is fixed words of ours, numbers, the branch and the commit: no file's
name and no error's text. The files left out are named in the results commit's message alone.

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
import codecs
import collections
import contextlib
import ctypes
import fcntl
import hashlib
import hmac
import json
import os
import pathlib
import re
import secrets
import shutil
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
#: The most bytes of results pushed in all (50 MB); of the output printed as it comes and of its
#: end, as `_cost` counts them: together well under the kept log's cap, which counts the text after
#: the collector has masked it (a mask can be longer than what it hides).
RESULTS_LIMIT, LOG_HEAD, LOG_TAIL = 50_000_000, 768 * 1024, 512 * 1024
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
#: The seconds between two snapshots of the results folder, and those a snapshot's push may go on
#: with next to nothing sent before it is given up.
SNAPSHOT_SECONDS, STALLED_SECONDS = 900, 120
SHORTENED = "sortyard-worker: log shortened: the command's last output follows"
#: Exit codes as a shell gives them: not found, not executable, killed (128 + the signal).
NOT_FOUND, NOT_RUN, KILLED = 127, 126, 128 + signal.SIGKILL
#: Why a file is left out, and the names the commit's message lists of files left out for another
#: reason than their size (of those it lists every one).
SIZE, CREDENTIAL, LISTED = "size", "credential", 5000
IRREGULAR, UNREADABLE = "not a regular file", "cannot be read"
#: Why the results were not kept.
UNCHECKED = "a secret to check them for was not given"
UNCOMMITTED = "they could not be read and committed"
REFUSED = "neither their branch nor the one beside it took the push"
_Left = list[tuple[tuple[str, ...], str]]  # the files left out, each with why
_COMMIT = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")
_RESULTS_BRANCH = re.compile(r"sortyard-results-[A-Za-z0-9_-]+")
#: What git may do to a file's bytes as it writes a checkout, all of it off: results are data.
_AS_IS = "* -text -eol -ident -filter -working-tree-encoding\n"


class EarlierUnread(WorkerError):
    """The results this try was to go on from cannot be read: the command is not started, and
    the launcher tells a person so (`entry.main` marks the report)."""

    earlier_unread = True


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
    tree, since = f"{commit}^{{tree}}", ""
    if (earlier := brief.get("earlier")) is not None:
        try:
            found = _earlier(url, origin, earlier)
            tree = _restore(origin, workspace, commit, found, str(brief["results"])) or tree
        except (WorkerError, OSError, KeyError, TypeError) as error:
            print(f"sortyard-worker: {type(error).__name__}: {error}", flush=True)
            raise EarlierUnread(
                "the results of the try before this one could not be read"
            ) from None
        since = f"{earlier['branch']} {found}"
        print("sortyard-worker: the command goes on from the results of the try before it")
    item = re.sub(r"[^A-Za-z0-9_-]", "-", str(brief["item"]))
    branch = f"sortyard-results-{item}-{secrets.token_hex(4)}"  # this try's alone
    tip = _start_branch(url, origin, commit, branch, int(brief["dispatch"]), tree, since)
    (state / BRANCH).write_text(f"{branch} {tip}")
    # Its termination message: how the launcher finds the branch of a try that never reports.
    return {"outcome": "cloned", "head": commit, "results_branch": branch, "results_commit": tip}


def _earlier(url: str, origin: pathlib.Path, earlier: Mapping[str, Any]) -> str:
    """The commit whose results this try goes on from: the one the try before it reported or,
    when it never did (`tip`), the last on the branch its `clone` made. Read from that branch on
    the remote now, which must still hold the commit recorded."""
    branch, commit = str(earlier["branch"]), str(earlier["commit"])
    if not _RESULTS_BRANCH.fullmatch(branch) or not _COMMIT.fullmatch(commit):
        raise WorkerError("the brief names no results branch and commit")
    ref = "refs/sortyard/earlier"
    git("fetch", "--quiet", "--no-tags", url, f"+refs/heads/{branch}:{ref}", cwd=origin, url=url)
    git("merge-base", "--is-ancestor", commit, ref, cwd=origin)
    return (
        git("rev-parse", "--verify", f"{ref}^{{commit}}", cwd=origin) if earlier["tip"] else commit
    )


def _restore(
    origin: pathlib.Path, workspace: pathlib.Path, commit: str, found: str, folder: str
) -> str | None:
    """Put the results folder of the commit `found` into the workspace, in place of the one the
    checkout has, each file byte for byte; the tree of `commit` with that folder in it. None, and
    nothing done, when `found` has no such folder."""
    parts = tuple(folder.split("/"))
    listed = git("--literal-pathspecs", "ls-tree", "-d", found, "--", folder, cwd=origin)
    if not listed:
        return None
    (origin / "info").mkdir(exist_ok=True)
    (origin / "info" / "attributes").write_text(_AS_IS)
    root = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:  # what the checkout has there, never through a link; git replaces a link or file above
        with contextlib.suppress(FileNotFoundError, NotADirectoryError):
            os.close(_below(root, parts, os.O_RDONLY | os.O_DIRECTORY))
            shutil.rmtree(workspace.joinpath(*parts))
    finally:
        os.close(root)
    # In the bare clone's own index, which nothing else uses, with the workspace as its work tree.
    here = (f"--git-dir={origin}", f"--work-tree={workspace}", "--literal-pathspecs")
    given = ("read-tree", f"--prefix={folder}/", f"{found}:{folder}")
    gone = ("rm", "-r", "--quiet", "--cached", "--force", "--ignore-unmatch", "--", folder)
    git(*here, "read-tree", "--empty", cwd=workspace)
    git(*here, *given, cwd=workspace)
    git(*here, "checkout-index", "--all", "--force", "--quiet", cwd=workspace)
    git(*here, "read-tree", commit, cwd=workspace)
    git(*here, *gone, cwd=workspace)
    git(*here, *given, cwd=workspace)
    return git(*here, "write-tree", cwd=workspace)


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

    def show(self) -> None:
        """Print it, when there is any, from the start of a line."""
        if not (data := b"".join(self._pieces)):
            return
        text = (data.partition(b"\n")[2] or data).decode("utf-8", "ignore").rstrip("\n")
        sys.stdout.buffer.write(f"\n{SHORTENED}\n{text}\n".encode())
        sys.stdout.buffer.flush()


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


def print_end(work: pathlib.Path, key: str) -> None:
    """Print the end of the output of a command whose container was killed, from the pieces its
    entry point sealed: anything else in those files, which the command could write, is passed
    over."""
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
    tail.show()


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

        def tell(number: int, frame: Any) -> None:
            if child.returncode is None:  # an end seen before the notice stands
                told.append(number)

        _on_term(tell)

        def relay() -> None:
            assert child.stdout is not None
            while data := os.read(child.stdout.fileno(), 65536):
                log.write(data)

        relaying = threading.Thread(target=relay, daemon=True)
        relaying.start()
        while child.poll() is None:
            gone = time.monotonic() - began
            if told or gone >= seconds + grace:
                _signal(child, signal.SIGKILL)
                child.wait()
                break
            if gone >= seconds and not limited:
                limited = True
                _signal(child, signal.SIGTERM)
            time.sleep(LOOK_SECONDS)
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


def _killed(work: pathlib.Path, told: list[int], look: Callable[[], None]) -> bool:
    """Wait until the command's container has said how the command ended, or is gone; whether it
    is gone with nothing said. `told`: this pod was told to end; until it is, `look` is called
    between two looks."""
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
        if not told:
            look()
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
            yield path, 0, UNREADABLE
            continue
        try:
            for name in sorted(os.listdir(at)):
                try:
                    seen, inner = os.stat(name, dir_fd=at, follow_symlinks=False), (*path, name)
                except FileNotFoundError:  # the command, still running, took it away
                    continue
                # What git, or a file system that folds names, takes for a repository's own.
                plain = "".join(char for char in name if char.isascii()).lower().rstrip(". ")
                if re.fullmatch(r"\.git|git~[0-9]+", plain):
                    yield inner, 0, IRREGULAR
                elif stat.S_ISDIR(seen.st_mode):
                    todo.append(inner)
                elif stat.S_ISREG(seen.st_mode):
                    yield inner, seen.st_size, ""
                else:
                    yield inner, 0, IRREGULAR
        finally:
            os.close(at)


def _secret(data: bytes, hidden: list[bytes]) -> bool:
    return any(value in data for value in hidden) or holds_credential(data.decode("latin-1"))


def _cut_short(data: bytes, hidden: list[bytes]) -> bool:
    """Whether `data`, perhaps a file half written, ends in the first part of a secret, as long
    as the log would hide (`_Redactor.feed`)."""
    return len(data) - _Redactor(hidden)._open(data) >= TELLING // 2


def _saved(origin: pathlib.Path, tip: str, folder: str) -> bool:
    """Whether the results folder at `tip` is another than the one of the commit the command
    runs at: a snapshot's, or one handed on by the try before."""
    base = git("rev-list", "--first-parent", "--grep=^Run started$", "-1", tip, cwd=origin)
    trees = [
        git("--literal-pathspecs", "ls-tree", at, "--", folder, cwd=origin)
        for at in (tip, f"{base}^")
    ]
    return trees[0] != trees[1]


def _message(head: str, large: _Left, left: _Left, hidden: list[bytes]) -> bytes:
    """The results commit's message: `head` and the files left out, each by a name no other has
    (JSON's). It is checked whole: when it would hold a credential it names no file, and when
    it still would, it is empty."""

    def named(path: tuple[str, ...], why: str) -> str:
        secret = _secret(os.fsencode("/".join(path)), hidden)
        name = "a file whose name holds a credential" if secret else json.dumps("/".join(path))
        return f"- {name} ({why})\n"

    if large or left:
        head += f"\nLeft out: {len(large) + len(left)}\n"
    lines = [named(path, why) for path, why in [*large, *left[:LISTED]]]
    if len(left) > LISTED:
        lines.append(f"- and {len(left) - LISTED} more\n")
    texts = (text.encode("utf-8", "replace") for text in ("".join([head, *lines]), head))
    return next((text for text in texts if not _secret(text, hidden)), b"")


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
    live: bool = False,
) -> tuple[str | None, dict[str, int]]:
    """Commit the results folder on top of `tip` in the bare clone: the new commit (None when
    the folder is missing or empty, and `tip` has none that was saved or handed on) and how many
    files were left out, by why. `live`: the command still runs. No file to keep is then no
    commit, and a file that ends in the first part of a secret is left out as one that holds it.
    The folder in the commit is what the command left there and nothing else, ignored files
    included. No file holding one of `hidden` (`_forms`) is in it."""
    left, large, wanted = _Left(), _Left(), list[tuple[int, tuple[str, ...]]]()
    parts = tuple(folder.split("/"))
    ref = "refs/sortyard/results"
    root = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    env = {**entry._without_token(), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    try:
        for path, size, why in _files(root, parts):
            if why:
                left.append((path, why))
            else:
                wanted.append((size, path))
        if not wanted and (live or (not left and not _saved(origin, tip, folder))):
            return None, {}
        to_git = subprocess.Popen(
            ["git", "fast-import", "--quiet", "--force"],
            cwd=origin,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        assert to_git.stdin is not None
        total, kept = 0, list[tuple[bytes, int, int]]()
        with contextlib.suppress(BrokenPipeError), to_git.stdin as stream:
            for size, path in sorted(wanted):
                if total + size > RESULTS_LIMIT:
                    large.append((path, f"{SIZE}: {size} bytes, over the 50 MB in all"))
                    continue
                try:
                    with os.fdopen(_below(root, path, os.O_RDONLY), "rb") as file:
                        mode = os.fstat(file.fileno()).st_mode
                        data = file.read(size)
                except OSError:
                    left.append((path, UNREADABLE))
                    continue
                if not stat.S_ISREG(mode):
                    left.append((path, IRREGULAR))
                elif (
                    _secret(data, hidden)
                    or _secret(os.fsencode("/".join(path)), hidden)
                    or (live and _cut_short(data, hidden))
                ):
                    left.append((path, CREDENTIAL))
                else:
                    total += len(data)
                    kept.append((_quoted(path), 0o755 if mode & 0o100 else 0o644, len(kept) + 1))
                    stream.write(b"blob\nmark :%d\ndata %d\n" % (len(kept), len(data)))
                    stream.write(data + b"\n")
            message = _message(f"Results of {item}\n\n{said}\n", large, left, hidden)
            stream.write(b"commit %s\n" % ref.encode())
            who = b"sortyard-worker <worker@sortyard.invalid> %d +0000\n" % int(time.time())
            stream.write(b"committer " + who + b"data %d\n" % len(message) + message)
            stream.write(b"from %s\nD %s\n" % (tip.encode(), _quoted(parts)))
            for name, mode, mark in kept:
                stream.write(b"M 100%o :%d %s\n" % (mode, mark, name))
            stream.write(b"\ndone\n")
        if to_git.wait():
            raise WorkerError("the results could not be committed")
        if live and not kept:
            return None, {}
    finally:
        os.close(root)
    counts = collections.Counter([SIZE] * len(large) + [why for _, why in left])
    return git("rev-parse", "--verify", f"{ref}^{{commit}}", cwd=origin), dict(counts)


def _pushed(url: str, origin: pathlib.Path, head: str, branch: str, tip: str, *bounds: str) -> None:
    """Move `branch` on the remote from `tip` (none: create it) to `head`. Git takes a branch
    already at `head` for a push that worked, whatever the lease says (`=`): only its word that
    this push created the branch (`*`), or moved it on (a space), counts. `bounds`: options of
    git's own."""
    ref = f"refs/heads/{branch}"
    lease = f"--force-with-lease={ref}:{tip}"
    said = git(*bounds, "push", "--porcelain", lease, url, f"{head}:{ref}", cwd=origin, url=url)
    done = f"{' ' if tip else '*'}\t{head}:{ref}\t"
    if not any(line.startswith(done) for line in said.splitlines()):
        raise WorkerError(f"git did not {'update' if tip else 'create'} the branch {branch}")


def _start_branch(
    url: str, origin: pathlib.Path, commit: str, branch: str, dispatch: int, tree: str, since: str
) -> str:
    """Create `branch` at `commit`, then push one commit to it: both that the results need are
    proven before the command starts. Its `tree` is that of `commit`, with the results folder this
    try goes on from, if any, whose branch and commit `since` names. The commit names this try and
    a random value, so no other writer has it. The branch's tip."""
    _pushed(url, origin, commit, branch, "")
    who = ("-c", "user.name=sortyard-worker", "-c", "user.email=worker@sortyard.invalid")
    said = f"Run started\n\nTry: {branch}, dispatch {dispatch}\nNonce: {secrets.token_hex(16)}"
    said += f"\nGoes on from: {since}" if since else ""
    tip = git(*who, "commit-tree", "-p", commit, "-m", said, tree, cwd=origin)
    _pushed(url, origin, tip, branch, commit)
    return tip


def _publish(url: str, origin: pathlib.Path, head: str, branch: str, tip: str) -> str:
    """Push the results `head` to the `branch` that `clone` left at `tip` or, when that is
    refused, to one new branch beside it; the branch they are on."""
    try:
        _pushed(url, origin, head, branch, tip)
        return branch
    except WorkerError:
        _pushed(url, origin, head, f"{branch}-r", "")
        return f"{branch}-r"


class _Results:
    """This try's results branch as `push` moves it on: by a snapshot every `SNAPSHOT_SECONDS`
    while the command runs (`look`), and once more at its end (`keep`)."""

    def __init__(
        self, brief: Mapping[str, Any], work: pathlib.Path, state: pathlib.Path, hidden: list[bytes]
    ) -> None:
        self._origin, self._workspace = state / entry.ORIGIN, work / entry.CLONE_DIR
        self._url, self._item = str(brief["clone_url"]), str(brief["item"])
        self._commit, self._folder = str(brief["commit"]), str(brief["results"])
        self._hidden = hidden
        self.branch, self._tip = (state / BRANCH).read_text().split()
        self._unsure: list[str] = []  # pushed, with no word from git that they arrived
        self._due = time.monotonic() + SNAPSHOT_SECONDS

    def _made(self, said: str, live: bool = False) -> tuple[str | None, dict[str, int]]:
        if self._unsure:  # one of those may be the branch's tip all the same
            ref = f"refs/heads/{self.branch}"
            with contextlib.suppress(WorkerError):
                now = git("ls-remote", self._url, ref, cwd=self._origin, url=self._url).split()
                self._tip = now[0] if now and now[0] in self._unsure else self._tip
                self._unsure.clear()
        return _commit(
            self._origin,
            self._workspace,
            self._tip,
            self._folder,
            self._item,
            said,
            self._hidden,
            live,
        )

    def look(self) -> None:
        """Save the folder when a snapshot is due. Nothing that goes wrong in it is more than a
        line in the log: the next one, or the end, saves what this one did not."""
        if time.monotonic() < self._due:
            return
        try:
            said = self._snapshot()
        except Exception:  # its text could name a file or hold a secret
            said = "a snapshot of the results failed and was skipped"
        print(f"sortyard-worker: {said}", flush=True)
        self._due = time.monotonic() + SNAPSHOT_SECONDS

    def _snapshot(self) -> str:
        head, left = self._made(f"The command was running, at {self._commit}.", live=True)
        trees = {
            git("rev-parse", f"{at}^{{tree}}", cwd=self._origin) for at in (head, self._tip) if at
        }
        if head is None or len(trees) == 1:
            return "a snapshot of the results found nothing new and was skipped"
        slow = (f"http.lowSpeedTime={STALLED_SECONDS}", "http.lowSpeedLimit=1000")
        self._unsure.append(head)
        _pushed(self._url, self._origin, head, self.branch, self._tip, "-c", slow[0], "-c", slow[1])
        self._tip = head
        self._unsure.clear()
        said = ", ".join(f"{number} ({why})" for why, number in left.items())
        return "a snapshot of the results was saved" + (f"; left out: {said}" if said else "")

    def keep(self, said: str) -> tuple[str | None, dict[str, int]]:
        """The commit of the folder as the command left it, and the files left out by why."""
        return self._made(said)

    def publish(self, head: str) -> str:
        return _publish(self._url, self._origin, head, self.branch, self._tip)


def push(brief: Mapping[str, Any], work: pathlib.Path, state: pathlib.Path) -> dict[str, Any]:
    """Wait for the command to end, saving its results as it runs, push them whatever its exit
    code, and report."""
    told: list[int] = []  # the Job's deadline tells the pod to end: the results are pushed yet
    _on_term(lambda number, frame: told.append(number))
    asked = json.loads(os.environ[COMMAND_ENV])["secrets"]
    names = [f"{CHECK_ENV}{number}" for number in range(len(asked))]
    hidden: list[bytes] = []
    why = UNCOMMITTED
    try:
        hidden = _forms(_given(names))
    except WorkerError:  # a secret is missing: no result can be checked
        why = UNCHECKED
    for name in names:  # no program started from here on has them
        os.environ.pop(name, None)
    commit, results = str(brief["commit"]), _Results(brief, work, state, hidden)
    key = entry.held_key(json.loads((state / entry.RECORD).read_text()))
    # Nothing that cannot be checked is saved, while the command runs or after.
    if _killed(work, told, results.look if why != UNCHECKED else lambda: None):
        ended: dict[str, Any] = {"exit_code": KILLED, "limit": False, "stopped": bool(told)}
        print("sortyard-worker: the command's container was killed", flush=True)
        print_end(work, key)
    else:
        ended = json.loads(entry._sealed(brief, work, key)[1])
    code, seconds = int(ended["exit_code"]), ended.get("seconds")
    failed = code or ended.get("stopped")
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
        if why == UNCHECKED:
            raise WorkerError(why)
        head, left = results.keep(said)
        if left:
            each = [f"{number} ({reason})" for reason, number in left.items()]
            result.update(left_out_count=sum(left.values()), left_out=each)
            print(f"sortyard-worker: left out of the results: {', '.join(each)}", flush=True)
        if head is not None:
            why = REFUSED
            result["results_branch"] = results.publish(head)
            result["results_commit"] = head
    except Exception:  # its text could name a file or hold a secret: only `why` is said
        # Never a delivery without its results: a person decides, told why (R5).
        if outcome == "completed":
            result["outcome"] = "command-failed"
        result["reason"] = f"the results were not kept: {why}"
        print(f"sortyard-worker: {result['reason']}", flush=True)
    return result
