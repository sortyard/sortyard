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

While the command runs, `push` saves the results folder to the same branch every `SNAPSHOT_SECONDS`
(sy-command-snapshots), as it saves it at the end (`_commit`: the same checks and limits). Each
snapshot, and then the results, takes the place of the one before it: the branch is always "Run
started" with at most one commit on it, which is all a restart takes of a try that never reported,
and no snapshot's files stay in its history. One is made in a process of its own (`_Snapshots`), in
a repository removed after it, and stopped when the command ends: whatever becomes of it, it is
said in the log and nothing else waits for it. The command may be writing a file as it is read, so
that may be saved in part; one that ends in the beginning of a secret is left out.

A restarted item's try goes on from the one before it (sy-command-restart-from-results): the brief
names that try's results branch and commit (`earlier`), and `clone` puts the results folder it finds
there into the checkout and into this try's own "Run started" commit, so a try that dies without
pushing hands on what it was given. When they cannot be read the command never starts. The branch of
a try that never reported could have been moved by anyone who may push: of it, only the commit its
`clone` made or one child of that is taken, and only regular files (`_unreported`). Results of
any try that hold a credential are not taken: `clone` checks them as `push` does its own
(`_unpublishable`), before anything of them is on the new branch. When files were left out of those
results, the command is told how many (`LEFT_OUT_ENV`).

The branch is this try's alone, `sortyard-results-<item>-<8 random hex digits>`, and is never
deleted, also not after a run that left no results: it is then still at "Run started".

The limit is the Job's own deadline, counted from its start, so the command is stopped a little
before it (SIGTERM to its process group, then SIGKILL). The deadline comes first when the pod waited
long to start: it sends every container SIGTERM, `command` kills the command at once, and `push`
goes on, in the time the pod has to end in. A command that had not ended when that notice came was
stopped by it, whatever its exit code; one that had keeps its own end (`_Ends` tells which came
first). How the command ended is sealed in the sentinel as an agent's end is.

The secrets are kept out of what leaves the pod by their very values: `command` replaces them in
the output before any of it is printed or kept (`_Redactor`). `push` is given the same secrets, by
the same references, for this alone, under fixed names of ours (`CHECK_ENV`), so that a lane's name
(PYTHONPATH, say) changes nothing in it: it takes them out of its environment before anything else,
so no program it starts has them, and no step writes them to a file. `clone` is given them in the
same way, and does the same, when the try goes on from earlier results, and only then. A result
holding one of them, or text shaped like a credential, is left out (R5: the check runs in push,
outside the command's reach, before anything is pushed). The folder is read as data, never
through a link: regular files only, at most `RESULTS_LIMIT` bytes in all, the smallest first so the
most files are kept.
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
import functools
import hashlib
import hmac
import json
import os
import pathlib
import re
import secrets
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any

from sortyard.redaction import MASK, holds_credential
from sortyard.services import worker as entry
from sortyard.services.worker import GitError, WorkerError, git

MODE = "command"
#: What the launcher tells the command's container (sortyard.lane.worker gives it the same name).
COMMAND_ENV = "SORTYARD_COMMAND"
#: What `push` reads the named secrets under, with 0, 1 and so on in their order added
#: (sortyard.lane.worker gives them the same names).
CHECK_ENV = "SORTYARD_CHECK_SECRET_"
#: What the command reads, beside its deadline, when the results it goes on from are not whole: how
#: many files were left out of them.
LEFT_OUT_ENV = "SORTYARD_EARLIER_LEFT_OUT"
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
        LEFT_OUT_ENV,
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
#: volume (`_sealed_dir`): its output's end, when `clone` began, and how many files were left out
#: of the results the command goes on from (no file: none). In the state volume,
#: which the command's container does not mount: the branch `clone` made and its tip.
LOCK, TAILS = "command-lock", ("command-log-0", "command-log-1")
BEGAN, LEFT_OUT, BRANCH = "command-began", "command-left-out", "command-branch"
#: The least bytes of a part of a secret value that is one (a whole value, encoded or not,
#: counts whatever its length).
TELLING = 8
SHORTENED = "sortyard-worker: log shortened: the command's last output follows"
#: Exit codes as a shell gives them: not found, not executable, killed (128 + the signal).
NOT_FOUND, NOT_RUN, KILLED = 127, 126, 128 + signal.SIGKILL
#: Why a file is left out, and the names the commit's message lists of files left out for another
#: reason than their size (of those it lists every one).
SIZE, CREDENTIAL, LISTED = "size", "credential", 5000
IRREGULAR, UNREADABLE = "not a regular file", "cannot be read"
#: The seconds between two snapshots of the results, and the most one may take. In the state volume:
#: every commit a snapshot pushed, or may have, with its tree and what was left out of it.
SNAPSHOT_SECONDS, SNAPSHOTS = 15 * 60, "command-snapshots"
#: Why the results were not kept.
UNCHECKED = "a secret to check them for was not given"
UNCOMMITTED = "they could not be read and committed"
REFUSED = "neither their branch nor the one beside it took the push"
#: What the log says of a snapshot, by the exit status of the process that made it.
SAVED, NOTHING_NEW, NOT_CHECKED, NOT_COMMITTED, NOT_PUSHED = range(5)
SNAPSHOT_SAID = {
    SAVED: "the results so far were saved to their branch",
    NOTHING_NEW: "a snapshot of the results was skipped: nothing new in them",
    NOT_CHECKED: f"a snapshot of the results failed and was skipped: {UNCHECKED}",
    NOT_COMMITTED: f"a snapshot of the results failed and was skipped: {UNCOMMITTED}",
    NOT_PUSHED: "a snapshot of the results failed and was skipped: their branch did not take it",
}
_Left = list[tuple[tuple[str, ...], str]]  # the files left out, each with why
_COMMIT = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")
_RESULTS_BRANCH = re.compile(r"sortyard-results-[A-Za-z0-9_-]+")
#: The line of a commit's message that counts the files left out of its results.
_LEFT_OUT = re.compile(r"^Left out: ([0-9]{1,9})$", re.MULTILINE)
#: Git's modes of what a results folder may hold: folders and regular files.
_FOLDER, _REGULAR = "040000", frozenset({"100644", "100755"})
#: Why earlier results are not gone on from; the launcher has the words a person reads for each
#: (sortyard.lane.worker.EARLIER_WHY).
UNREAD, MOVED, NOT_FILES, HOLDS_CREDENTIAL = "unread", "moved", "not-files", "credential"
#: What git may do to a file's bytes as it writes a checkout, all of it off: results are data.
_AS_IS = "* -text -eol -ident -filter -working-tree-encoding\n"


class EarlierUnread(WorkerError):
    """The results this try was to go on from cannot be read, or are not taken (`why`): the
    command is not started, and the launcher tells a person so (`entry.main` marks the report)."""

    def __init__(self, text: str, why: str) -> None:
        super().__init__(text)
        self.earlier_unread = why


class CloneEnded(WorkerError):
    """The pod was told to end while `clone` was at work: said as that, whatever it was doing."""

    clone_ended = True


def clone(brief: Mapping[str, Any], work: pathlib.Path, state: pathlib.Path) -> dict[str, Any]:
    """Make the bare clone and the workspace at the recorded commit, by its id when it is on no
    branch now, leave the key as an agent's clone does, and make the results' branch: the last
    step, and one the Job does not go on without."""
    began = time.time()
    _on_term(_end_clone)  # nothing runs yet: a Job past its deadline ends here at once
    hidden = _hidden()  # before any program is started; None: earlier results cannot be checked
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
    tree, since, left = f"{commit}^{{tree}}", "", 0
    if (earlier := brief.get("earlier")) is not None:
        try:
            found, left = _earlier(url, origin, earlier, str(brief["results"]))
            if hidden is None:
                raise WorkerError(UNCHECKED)
            if _unpublishable(origin, commit, found, str(brief["results"]), hidden):
                raise EarlierUnread(
                    "the results of the try before this one hold a credential", HOLDS_CREDENTIAL
                )
            tree = _restore(origin, workspace, commit, found, str(brief["results"]))
        except (CloneEnded, EarlierUnread):
            raise
        except (WorkerError, OSError, KeyError, TypeError, ValueError) as error:
            print(f"sortyard-worker: {type(error).__name__}: {error}", flush=True)
            raise EarlierUnread(
                "the results of the try before this one could not be read", UNREAD
            ) from None
        since = f"{earlier['branch']} {found}"
        print("sortyard-worker: the command goes on from the results of the try before it")
        if left:
            print(f"sortyard-worker: they are not whole: files left out of them: {left}")
            entry._put(_sealed_dir(work) / LEFT_OUT, json.dumps(left))
    item = re.sub(r"[^A-Za-z0-9_-]", "-", str(brief["item"]))
    branch = f"sortyard-results-{item}-{secrets.token_hex(4)}"  # this try's alone
    tip = _start_branch(url, origin, commit, branch, int(brief["dispatch"]), tree, since, left)
    (state / BRANCH).write_text(f"{branch} {tip}")
    # Its termination message: how the launcher finds the branch of a try that never reports.
    return {"outcome": "cloned", "head": commit, "results_branch": branch, "results_commit": tip}


def _earlier(
    url: str, origin: pathlib.Path, earlier: Mapping[str, Any], folder: str
) -> tuple[str, int]:
    """The commit whose results this try goes on from, and how many files were left out of them:
    the one the try before it reported or, when it never did (`tip`), the last on the branch its
    `clone` made (`_unreported`). Read from that branch on the remote now, which must still hold
    the commit recorded."""
    branch, commit = str(earlier["branch"]), str(earlier["commit"])
    if not _RESULTS_BRANCH.fullmatch(branch) or not _COMMIT.fullmatch(commit):
        raise WorkerError("the brief names no results branch and commit")
    ref = "refs/sortyard/earlier"
    git("fetch", "--quiet", "--no-tags", url, f"+refs/heads/{branch}:{ref}", cwd=origin, url=url)
    if earlier["tip"]:
        return _unreported(origin, commit, ref, folder)
    git("merge-base", "--is-ancestor", commit, ref, cwd=origin)
    return commit, int(earlier.get("left_out") or 0)


def _unreported(origin: pathlib.Path, opened: str, ref: str, folder: str) -> tuple[str, int]:
    """What `_earlier` gives for a try that never reported, from its branch at `ref`: the commit
    `opened` by its `clone`, or the one commit its `push` puts on that. Nothing vouches for any
    other, nor for what one holds: a branch with more on it, or a results folder with anything in
    it but regular files (a link, say), is refused. The commit's own message counts what was left
    out."""
    found, *parents = git("rev-list", "--parents", "--max-count=1", ref, cwd=origin).split()
    if found != opened and parents != [opened]:
        raise EarlierUnread(
            "the branch of the try before this one, which never reported, is neither as it was"
            " opened nor one commit on from there",
            MOVED,
        )
    # Each line starts with the entry's mode; the name after it is never read.
    listing = ("--literal-pathspecs", "ls-tree")
    top = git(*listing, found, "--", folder, cwd=origin)
    inside = git(*listing, "-r", found, "--", folder, cwd=origin)
    if (top and top[:6] != _FOLDER) or {line[:6] for line in inside.splitlines()} - _REGULAR:
        raise EarlierUnread(
            "the results of the try before this one, which never reported, hold something other"
            " than regular files",
            NOT_FILES,
        )
    counted = _LEFT_OUT.search(git("log", "-1", "--format=%B", found, cwd=origin))
    return found, int(counted[1]) if counted else 0


def _entries(origin: pathlib.Path, at: str, folder: str) -> set[tuple[bytes, bytes]]:
    """Each file of `folder` in the commit `at`: its path, as git has its bytes, and its blob."""
    listing = ("git", "--literal-pathspecs", "ls-tree", "-r", "-z", at, "--", folder)
    done = subprocess.run(listing, cwd=origin, env=_git_env(), capture_output=True, check=False)
    if done.returncode:
        raise WorkerError(f"git ls-tree exited {done.returncode}")
    entries = (line.partition(b"\t") for line in done.stdout.split(b"\0") if line)
    return {(path, about.split()[2]) for about, _, path in entries}


def _unpublishable(
    origin: pathlib.Path, commit: str, found: str, folder: str, hidden: list[bytes]
) -> bool:
    """Whether the results folder of `found` holds a credential, in a file or in its path, as
    `push` judges its own (`_secret`). Every try's results are asked this before they are put on
    a new branch, those a report names too: a secret may have changed since they were checked. A
    file the commit the command runs at has too is passed: that commit is on the branch anyway."""
    entries = _entries(origin, found, folder) - _entries(origin, commit, folder)
    if any(_secret(path, hidden) for path, _ in entries):
        return True
    with subprocess.Popen(
        ["git", "cat-file", "--batch"],
        cwd=origin,
        env=_git_env(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as reading:
        assert reading.stdin is not None and reading.stdout is not None
        for blob in sorted({blob for _, blob in entries}):  # one at a time in memory
            reading.stdin.write(blob + b"\n")
            reading.stdin.flush()
            about = reading.stdout.readline().split()
            if len(about) != 3 or about[1] != b"blob":
                raise WorkerError("a file of the earlier results could not be read")
            size = int(about[2])
            data = reading.stdout.read(size + 1)  # and the newline after it
            if len(data) != size + 1:
                raise WorkerError("a file of the earlier results could not be read whole")
            if _secret(data[:size], hidden):
                return True
    return False


def _restore(
    origin: pathlib.Path, workspace: pathlib.Path, commit: str, found: str, folder: str
) -> str:
    """Put the results folder of the commit `found` into the workspace, in place of the one the
    checkout has, each file byte for byte; the tree of `commit` with that folder in it. With no
    such folder in `found` (its try left none), neither has one."""
    parts = tuple(folder.split("/"))
    listed = git("--literal-pathspecs", "ls-tree", "-d", found, "--", folder, cwd=origin)
    (origin / "info").mkdir(exist_ok=True)
    (origin / "info" / "attributes").write_text(_AS_IS)
    root = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:  # what the checkout has there, never through a link; git replaces a link or file above
        with contextlib.suppress(FileNotFoundError, NotADirectoryError):
            above = _below(root, parts[:-1], os.O_RDONLY | os.O_DIRECTORY)
            try:
                if stat.S_ISDIR(os.stat(parts[-1], dir_fd=above, follow_symlinks=False).st_mode):
                    shutil.rmtree(parts[-1], dir_fd=above)
                else:
                    os.unlink(parts[-1], dir_fd=above)
            finally:
                os.close(above)
    finally:
        os.close(root)
    # In the bare clone's own index, which nothing else uses, with the workspace as its work tree.
    here = (f"--git-dir={origin}", f"--work-tree={workspace}", "--literal-pathspecs")
    given = ("read-tree", f"--prefix={folder}/", f"{found}:{folder}")
    gone = ("rm", "-r", "--quiet", "--cached", "--force", "--ignore-unmatch", "--", folder)
    if listed:
        git(*here, "read-tree", "--empty", cwd=workspace)
        git(*here, *given, cwd=workspace)
        git(*here, "checkout-index", "--all", "--force", "--quiet", cwd=workspace)
    git(*here, "read-tree", commit, cwd=workspace)
    git(*here, *gone, cwd=workspace)
    if listed:
        git(*here, *given, cwd=workspace)
    return git(*here, "write-tree", cwd=workspace)


def _on_term(handler: Callable[[int, Any], Any]) -> None:
    signal.signal(signal.SIGTERM, handler)


def _end_clone(number: int, frame: Any) -> None:
    raise CloneEnded("the Job was ended before the command could start")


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


def _hidden() -> list[bytes] | None:
    """Every form (`_forms`) of the secrets this container is to check results for, taken out of
    its environment, so that no program started from here on has them; None when it was not told
    which they are, or was not given one: nothing can be checked."""
    told = os.environ.get(COMMAND_ENV)
    names = [f"{CHECK_ENV}{n}" for n in range(len(json.loads(told)["secrets"]))] if told else []
    try:
        return _forms(_given(names)) if told else None
    except WorkerError:
        return None
    finally:
        for name in names:
            os.environ.pop(name, None)


def _git_env() -> dict[str, str]:
    """The environment of a git started here for its bytes: no token, no configuration."""
    return {**entry._without_token(), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def _environment(work: pathlib.Path, deadline: str | None) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in OWN_ENV}
    if deadline:
        env[entry.DEADLINE_ENV] = deadline
    with contextlib.suppress(FileNotFoundError):
        env[LEFT_OUT_ENV] = str(int(json.loads((_sealed_dir(work) / LEFT_OUT).read_text())))
    return env


def _signal(child: subprocess.Popen[bytes], number: int) -> None:
    with contextlib.suppress(OSError):
        os.killpg(child.pid, number)


class _Ends:
    """What ends the wait for the command, in the order it happened: the pod's notice to end
    (SIGTERM) or the command's own end.

    The kernel keeps that order: an epoll lists what it watches as each becomes ready, however
    long this process takes to look. Signal handlers cannot tell it, as of two signals that wait
    together the lower number comes first. So the notice is blocked from here on, for good, and
    read as a file (signalfd(2)), and the command's end is its pidfd's. The command's process
    watches that itself before it becomes the command (`watched`), so none of it is missed.

    Any signal this process takes up lists the signalfd for a moment, so SIGCHLD keeps its
    default, which the kernel drops at once: a handler for it would blur the order. A pod is
    sent no other signal but the SIGKILL that ends all."""

    def __init__(self, libc: ctypes.CDLL) -> None:
        self._mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
        only = (ctypes.c_ulong * 16)(1 << (signal.SIGTERM - 1))  # a sigset_t
        self._notice = libc.signalfd(-1, only, os.O_CLOEXEC)
        if self._notice < 0:
            raise WorkerError(f"signalfd failed: {os.strerror(ctypes.get_errno())}")
        self._epoll = select.epoll()
        self._epoll.register(self._notice, select.EPOLLIN)
        self._held, self._hand = socket.socketpair()

    def watched(self) -> None:
        """In the command's process, before its program: watch its end, and give it the signals
        this process blocks. An epoll drops a file nobody has open, and the program's start
        closes this one, so it is sent to the worker, whose socket holds it unread."""
        own = os.pidfd_open(os.getpid())
        socket.send_fds(self._hand, [b"."], [own])
        self._epoll.register(own, select.EPOLLIN)
        signal.pthread_sigmask(signal.SIG_SETMASK, self._mask)

    def first(self, seconds: float) -> str | None:
        """Which came first, "notice" or "end"; None when neither has in `seconds`."""
        for file, _ in self._epoll.poll(max(0.0, seconds), 1):
            return "notice" if file == self._notice else "end"
        return None


def _since_clone(work: pathlib.Path, limit: float) -> float:
    """The seconds of the limit gone since the Job's `clone` began, as near as its pod can tell
    to the Job's start; the Job's own deadline ends the rest (`_Ends`)."""
    began = float(json.loads((_sealed_dir(work) / BEGAN).read_text()))
    return min(max(0.0, time.time() - began), limit)


def command(work: pathlib.Path) -> dict[str, Any]:
    """Run the command to its end or its limit, then seal how it ended. A program that cannot be
    run is a command that failed (127 or 126, as a shell says it), not a step that did."""
    if unsafe := entry._privileged(pathlib.Path(entry.PROC_STATUS).read_text()):
        raise WorkerError(f"the command's container holds {unsafe}: its end could not be sealed")
    asked = json.loads(os.environ[COMMAND_ENV])
    argv, limit = [str(part) for part in asked["argv"]], float(asked["seconds"])
    libc = ctypes.CDLL(None, use_errno=True)
    ends = _Ends(libc)  # first: a notice from here on is known
    grace = min(float(entry.STOP_GRACE), limit / 10)
    seconds = max(0.0, limit - grace - _since_clone(work, limit))
    values = _given(asked["secrets"])
    key = entry._key_path(work).read_text()
    entry._key_path(work).unlink()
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
            env=_environment(work, entry._deadline(seconds)),
            start_new_session=True,
            preexec_fn=ends.watched,  # safe: this process has no other thread yet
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
        until = began + seconds
        while (first := ends.first(until - time.monotonic())) is None and not limited:
            limited, until = True, until + grace  # it was still running past its limit
            _signal(child, signal.SIGTERM)
        if first != "end":
            _signal(child, signal.SIGKILL)
        child.wait()
        stopped = first == "notice" and not limited
        code = child.returncode if child.returncode >= 0 else 128 - child.returncode
        gone = entry._kill_descendants()  # what it left holds the results folder, and the pipe
        # With all of them gone the pipe ends, so its rest is read however slowly the log takes
        # it: a wait cut short would lose the output's end. The Job's deadline bounds it.
        relaying.join(timeout=None if gone else entry.REAP_SECONDS)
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


def _let_go(work: pathlib.Path) -> bool:
    """Whether the command's container is gone with nothing said: its lock is let go and nothing
    is sealed. The lock is only shared here, so two may ask at once (`push`'s signal handler)."""
    try:
        handle = os.open(work / LOCK, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:  # no lock yet
        return False
    try:
        fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return not os.path.lexists(work / entry.SENTINEL)  # sealed before it is let go
    except OSError:  # one still held
        return False
    finally:
        os.close(handle)


def _killed(work: pathlib.Path, told: list[int], meanwhile: Callable[[], None]) -> bool:
    """Wait until the command's container has said how the command ended, or is gone; whether it
    is gone with nothing said. `told`: this pod was told to end. Until then `meanwhile` is called
    again and again while the command runs."""
    while not os.path.lexists(work / entry.SENTINEL):
        if _let_go(work):
            return True
        started = os.path.lexists(work / LOCK)
        if told and not started:
            raise WorkerError("the Job was ended before the command started")
        if started and not told:
            meanwhile()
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
                except FileNotFoundError:  # removed since, by a command that still runs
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


def _breaks_off(data: bytes, hidden: list[bytes]) -> bool:
    """Whether `data`, a file that may still be written, ends in the beginning of a secret, long
    enough to tell (as `_Redactor` judges an output cut short)."""
    return len(data) - _Redactor(hidden)._open(data) >= TELLING // 2


def _holds(origin: pathlib.Path, tip: str, folder: str) -> bool:
    """Whether "Run started" (`tip`) has a results folder: the commit's own, or the one handed on
    by the try before."""
    return bool(git("--literal-pathspecs", "ls-tree", tip, "--", folder, cwd=origin))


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
    saved: bool,
    running: bool = False,
) -> tuple[str | None, dict[str, int]]:
    """Commit the results folder on top of `tip` in the bare clone: the new commit (None when
    the folder is missing or empty, and neither `tip` nor a snapshot (`saved`) has one: a folder
    the command removed is gone from its results too) and how many files were left out, by why.
    The folder in the commit is what the command left there and nothing else, ignored files
    included. No file holding one of `hidden` (`_forms`) is in it. With the command still
    `running` a file may be gone, longer or another one by the time it is read."""
    left, large, wanted = _Left(), _Left(), list[tuple[int, tuple[str, ...]]]()
    parts = tuple(folder.split("/"))
    ref = "refs/sortyard/results"
    root = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for path, size, why in _files(root, parts):
            if why:
                left.append((path, why))
            else:
                wanted.append((size, path))
        if not wanted and not left and not saved and not _holds(origin, tip, folder):
            return None, {}
        to_git = subprocess.Popen(
            ["git", "fast-import", "--quiet", "--force"],
            cwd=origin,
            env=_git_env(),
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
                        mode, now = (seen := os.fstat(file.fileno())).st_mode, seen.st_size
                        if total + now > RESULTS_LIMIT:  # it has grown since it was listed
                            large.append((path, f"{SIZE}: {now} bytes, over the 50 MB in all"))
                            continue
                        data = file.read(now)
                except FileNotFoundError:  # removed since it was listed
                    continue
                except OSError:
                    left.append((path, UNREADABLE))
                    continue
                if not stat.S_ISREG(mode):
                    left.append((path, IRREGULAR))
                elif (
                    _secret(data, hidden)
                    or _secret(os.fsencode("/".join(path)), hidden)
                    or (running and _breaks_off(data, hidden))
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
    finally:
        os.close(root)
    counts = collections.Counter([SIZE] * len(large) + [why for _, why in left])
    return git("rev-parse", "--verify", f"{ref}^{{commit}}", cwd=origin), dict(counts)


class _Refused(WorkerError):
    """The branch did not take the push, and never will: that was the answer to it."""


def _pushed(
    url: str, origin: pathlib.Path, head: str, branch: str, tip: str, *, dry: bool = False
) -> None:
    """Move `branch` on the remote from `tip` (none: create it) to `head`. Git takes a branch
    already at `head` for a push that worked, whatever the lease says (`=`): only its word that
    this push created the branch (`*`), moved it on (a space), or put `head` in the place of
    another commit, a snapshot, at `tip` (`+`), counts. `_Refused` when git was told no: after any
    other error the push may have been done, or be done yet. A `dry` one asks the remote whether
    it lets us push there at all, and sends nothing."""
    ref = f"refs/heads/{branch}"
    lease = f"--force-with-lease={ref}:{tip}"
    how = ("--porcelain", "--dry-run") if dry else ("--porcelain",)
    try:
        said = git("push", *how, lease, url, f"{head}:{ref}", cwd=origin, url=url)
    except GitError as error:
        # Not "[remote failure]": the remote was sent the push, and never said what became of it.
        no = tuple(f"!\t{head}:{ref}\t[{by}]" for by in ("rejected", "remote rejected"))
        if any(line.startswith(no) for line in error.said.splitlines()):
            raise _Refused(f"the branch {branch} did not take the push") from error
        raise
    done = tuple(f"{flag}\t{head}:{ref}\t" for flag in (" +" if tip else "*"))
    if not any(line.startswith(done) for line in said.splitlines()):
        raise WorkerError(f"git did not {'update' if tip else 'create'} the branch {branch}")


def _start_branch(
    url: str,
    origin: pathlib.Path,
    commit: str,
    branch: str,
    dispatch: int,
    tree: str,
    since: str,
    left: int,
) -> str:
    """Create `branch` at `commit`, then push one commit to it: both that the results need are
    proven before the command starts. Its `tree` is that of `commit`, with the results folder this
    try goes on from, if any, whose branch and commit `since` names; `left` files were left out of
    that. The commit names this try and a random value, so no other writer has it. The branch's
    tip."""
    _pushed(url, origin, commit, branch, "")
    who = ("-c", "user.name=sortyard-worker", "-c", "user.email=worker@sortyard.invalid")
    said = f"Run started\n\nTry: {branch}, dispatch {dispatch}\nNonce: {secrets.token_hex(16)}"
    said += f"\nGoes on from: {since}" if since else ""
    said += f"\nLeft out: {left}" if left else ""  # for the try after one that never reports
    tip = git(*who, "commit-tree", "-p", commit, "-m", said, tree, cwd=origin)
    _pushed(url, origin, tip, branch, commit)
    return tip


def _snapshots(state: pathlib.Path) -> dict[str, Any]:
    """Each commit a snapshot pushed, or may have (it was stopped, or never got an answer), with
    its tree and what was left out of it. None that the remote refused is among them."""
    try:
        made: dict[str, Any] = json.loads((state / SNAPSHOTS).read_text())
    except FileNotFoundError:
        return {}
    return made


def _at(url: str, origin: pathlib.Path, branch: str, tip: str, made: Mapping[str, Any]) -> str:
    """The commit `branch` is at: `tip`, where `clone` left it, or the snapshot (`made`) that took
    it from there. Asked of the remote, as a snapshot that was stopped may have been pushed or
    not; anything else there is not this Job's, and is not replaced."""
    if not made:
        return tip
    said = git("ls-remote", url, f"refs/heads/{branch}", cwd=origin, url=url).split()
    if len(said) != 2 or said[0] not in (tip, *made):
        raise WorkerError("the branch is not as this Job left it")
    return said[0]


def _snapshot(
    brief: Mapping[str, Any],
    work: pathlib.Path,
    state: pathlib.Path,
    hidden: list[bytes] | None,
    scratch: pathlib.Path,
) -> int:
    """Save the results folder as it is now to the branch, in place of the snapshot before: one of
    `SNAPSHOT_SAID`. Its objects go to a repository of its own, in `scratch`, so none of a long
    run's snapshots stays on the pod's disk."""
    if hidden is None:
        return NOT_CHECKED
    failed = NOT_PUSHED
    try:
        url, folder = str(brief["clone_url"]), str(brief["results"])
        origin, commit = state / entry.ORIGIN, str(brief["commit"])
        branch, tip = (state / BRANCH).read_text().split()
        made = _snapshots(state)
        at = _at(url, origin, branch, tip, made)
        failed = NOT_COMMITTED
        own = scratch / entry.ORIGIN
        git("clone", "--quiet", "--bare", "--shared", str(origin), str(own), cwd=state)
        said = f"Saved while the command was running, at {commit}."
        workspace, item = work / entry.CLONE_DIR, str(brief["item"])
        head, left = _commit(
            own, workspace, tip, folder, item, said, hidden, saved=at != tip, running=True
        )
        if head is None:
            return NOTHING_NEW
        tree = git("rev-parse", f"{head}^{{tree}}", cwd=own)
        was = made.get(at) or [git("rev-parse", f"{tip}^{{tree}}", cwd=own), {}]
        if [tree, left] == was:
            return NOTHING_NEW
        failed = NOT_PUSHED
        _pushed(url, own, head, branch, at, dry=True)  # a remote that is not there, or lets no one
        # Before the push: whether one that gets no answer was done is asked of the remote.
        entry._put(state / SNAPSHOTS, json.dumps({**made, head: [tree, left]}))
        try:
            _pushed(url, own, head, branch, at)
        except _Refused:  # it saved nothing, and never will
            entry._put(state / SNAPSHOTS, json.dumps(made))
            raise
        return SAVED
    except Exception:  # its text could name a file or hold a secret: never said
        return failed


class _Snapshots:
    """The snapshots of the results while the command runs, one at a time, each made by a process
    of its own with `make`, which is given an empty folder in `state` and returns one of
    `SNAPSHOT_SAID`. `push` never waits for one."""

    def __init__(self, state: pathlib.Path, make: Callable[[pathlib.Path], int]) -> None:
        self._state, self._make = state, make
        self._due: float | None = None
        self._child = 0
        self._scratch = state

    def turn(self) -> None:
        """Start the next one when it is time, or see to the one under way."""
        now = time.monotonic()
        if self._due is None:  # the command has just started
            self._due = now + SNAPSHOT_SECONDS
        if self._child:
            ended, status = os.waitpid(self._child, os.WNOHANG)
            if ended:
                self._child = 0
                shutil.rmtree(self._scratch, ignore_errors=True)
                code = os.waitstatus_to_exitcode(status)
                self._say(SNAPSHOT_SAID.get(code, SNAPSHOT_SAID[NOT_COMMITTED]))
            elif now >= self._due:
                self.stop("it took too long")
        if not self._child and now >= self._due:
            self._due = now + SNAPSHOT_SECONDS
            try:
                self._start()
            except OSError:  # no room for its folder, or for a process
                self._say(SNAPSHOT_SAID[NOT_COMMITTED])

    def stop(self, why: str) -> None:
        """Stop the one under way, if any, and git with it."""
        if not self._child:
            return
        with contextlib.suppress(OSError):
            os.killpg(self._child, signal.SIGKILL)
        os.waitpid(self._child, 0)
        self._child = 0
        shutil.rmtree(self._scratch, ignore_errors=True)
        self._say(f"a snapshot of the results was stopped and skipped: {why}")

    def _start(self) -> None:
        self._scratch = pathlib.Path(tempfile.mkdtemp(dir=self._state, prefix="snapshot-"))
        sys.stdout.flush()
        sys.stderr.flush()
        try:
            child = os.fork()  # safe: this process has no other thread
        except OSError:
            self._scratch.rmdir()
            raise
        if child == 0:
            code = NOT_COMMITTED
            try:
                os.setpgid(0, 0)
                signal.signal(signal.SIGTERM, signal.SIG_DFL)
                code = self._make(self._scratch)
            finally:
                os._exit(code)  # nothing of the process it was made from is run or said here
        with contextlib.suppress(OSError):  # done by the child already
            os.setpgid(child, child)
        self._child = child

    @staticmethod
    def _say(text: str) -> None:
        print(f"sortyard-worker: {text}", flush=True)


def _publish(
    url: str, origin: pathlib.Path, head: str, branch: str, tip: str, made: Mapping[str, Any]
) -> str:
    """Push the results `head` to the `branch` that `clone` left at `tip`, or a snapshot (`made`)
    after it, or, when that is refused, to one new branch beside it; the branch they are on."""
    try:
        _pushed(url, origin, head, branch, _at(url, origin, branch, tip, made))
        return branch
    except WorkerError:
        _pushed(url, origin, head, f"{branch}-r", "")
        return f"{branch}-r"


def push(brief: Mapping[str, Any], work: pathlib.Path, state: pathlib.Path) -> dict[str, Any]:
    """Wait for the command to end, saving its results as they are now and then, push them
    whatever its exit code, and report."""
    told: list[int] = []  # the Job's deadline tells the pod to end: the results are pushed yet

    def tell(number: int, frame: Any) -> None:
        if not _let_go(work):  # a container killed before the notice was not stopped by it
            told.append(number)

    _on_term(tell)
    hidden = _hidden()  # before any program is started
    why = UNCHECKED if hidden is None else UNCOMMITTED
    origin = state / entry.ORIGIN
    commit, item = str(brief["commit"]), str(brief["item"])
    key = entry.held_key(json.loads((state / entry.RECORD).read_text()))
    snapshots = _Snapshots(state, functools.partial(_snapshot, brief, work, state, hidden))
    try:
        killed = _killed(work, told, snapshots.turn)
    finally:
        snapshots.stop("the command has ended")
    if killed:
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
        if hidden is None:
            raise WorkerError(why)
        branch, tip = (state / BRANCH).read_text().split()
        made, workspace = _snapshots(state), work / entry.CLONE_DIR
        # One stopped as it was pushed may land yet: with any made, the results take its place.
        # One that was refused is not among them: a run with no results then needs no push.
        head, left = _commit(
            origin, workspace, tip, str(brief["results"]), item, said, hidden, saved=bool(made)
        )
        if left:
            each = [f"{number} ({reason})" for reason, number in left.items()]
            result.update(left_out_count=sum(left.values()), left_out=each)
            print(f"sortyard-worker: left out of the results: {', '.join(each)}", flush=True)
        if head is not None:
            why = REFUSED
            url = str(brief["clone_url"])
            result["results_branch"] = _publish(url, origin, head, branch, tip, made)
            result["results_commit"] = head
    except Exception:  # its text could name a file or hold a secret: only `why` is said
        # Never a delivery without its results: a person decides, told why (R5).
        if outcome == "completed":
            result["outcome"] = "command-failed"
        result["reason"] = f"the results were not kept: {why}"
        print(f"sortyard-worker: {result['reason']}", flush=True)
    return result
