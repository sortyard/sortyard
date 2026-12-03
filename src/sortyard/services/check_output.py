"""What a failed check said, for the fix brief (sy-fix-brief-check-output).

`CheckOutput` is the lane's GitHub client (`sortyard.lane.github.HttpGitHub`) with the one call
the lane's CI adapter makes when checks failed: `failed_output`. For each failed check it reads
the check run's conclusion, title and summary (the check-runs API) and the last lines of its
job's log (the Actions job-logs API, which answers with a redirect to a download URL).

Every piece is bounded, and nothing is left out without saying so: a check whose output could
not be read, a log not read, a summary or log cut, each says it in the entry. Every failed check
has an entry. The bounds keep the brief small: `ROOM` characters of summaries and logs together,
each check a fair share of what is left (the worker cuts the brief itself if it still passes
Kubernetes' 1 MiB ConfigMap limit). Everything one call does (the run listing, the token, the log
downloads) is read against one deadline (`SECONDS`), each request with no more time than the
deadline leaves, logs as a stream keeping only their tail. What was read when the deadline
passes is kept; the reads not finished are marked not read.

It lives outside the counted kernel packages (SY-DEC-010, SY-DEC-022): GitHub wiring; the lane
sees only the port.
"""

from __future__ import annotations

import copy
import hashlib
import http.client
import json
import math
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from typing import Any

from sortyard.lane.github import (
    API_VERSION,
    CHECKS_FAILED,
    PASSED,
    Check,
    GitHubError,
    HttpGitHub,
    Token,
)

SUMMARY, LOG, LINES, TITLE = 4000, 20_000, 200, 100  # characters, characters, lines, characters
ROOM, SECONDS = 120_000, 15  # all summaries and logs together; one deadline for the reads
FETCHED, BYTES = 5, 149_000  # checks whose output is read; bytes of names and output as JSON
NAME, WHY = 104, 80  # bytes (as JSON) of a check's name, and of why a read failed
NOT_FETCHED = f"output not fetched (more than {FETCHED} failed checks)"
CAP = 16_000_000  # bytes of any one reply
MARK = "truncated: over budget"
UNREAD = "unavailable: "
READ = {"actions": "read", "checks": "read"}
FAILED = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    http.client.HTTPException,
    GitHubError,
)


def _clean(value: Any, limit: int) -> str:
    """Text bounded to `limit` characters, with no NUL (jsonb refuses it); a cut says so."""
    text = str(value or "").replace("\0", "")
    return text if len(text) <= limit else text[: limit - 6] + " [cut]"


def _bytes(text: str, size: int) -> str:
    """The start of `text` that is at most `size` bytes as JSON (escapes count)."""
    while len(json.dumps(text)) > size:
        text = text[: max(len(text) * size // len(json.dumps(text)) - 1, 0)]
    return text


def _name(name: str, size: int = NAME) -> str:
    """A check's name as the lane carries it: whole when it fits `size` bytes (as JSON) and has no
    NUL, else bounded, and the same on every look. A name cut ends in a hash of the whole, so
    names that share a prefix stay distinct."""
    text = _clean(name, TITLE)
    if len(json.dumps(text)) <= size and text == name:
        return text
    return (
        _bytes(text, size - 8) + "~" + hashlib.sha256(name.encode(errors="replace")).hexdigest()[:6]
    )


def _why(error: Exception) -> str:
    """Why a read failed, as text that is safe in the finding (no NUL, bounded)."""
    return _bytes(_clean(getattr(error, "said", None) or type(error).__name__, 300), WHY)


def _done(run: dict[str, Any]) -> bool:
    """A run that has finished (a rerun in progress is not the failure the gate saw)."""
    return bool(run.get("status", "completed") == "completed")


def _share(entries: list[dict[str, str]]) -> None:
    """Cut summaries and logs (`tail`, when read) to `ROOM` together: those that fit keep all
    they have, and the rest share what is left equally (the smallest first, so nothing that
    fits is cut)."""
    kept = sorted(entries, key=lambda e: len(e["summary"]) + len(e.get("tail", "")))
    room = ROOM
    for left, entry in zip(range(len(kept), 0, -1), kept, strict=True):
        share, log = max(room, 0) // left, entry.get("tail", "")
        if len(entry["summary"]) + len(log) > share:
            # the summary keeps half the share, or more when the log leaves the rest unused
            keep = min(len(entry["summary"]), max(share // 2, share - len(log) - 6))
            entry["summary"] = _clean(entry["summary"], keep)
            if log:
                entry["tail"] = _tail(log, share - len(entry["summary"]))
        room -= len(entry["summary"]) + len(entry.get("tail", ""))


def _size(entries: list[dict[str, str]], said: Sequence[str]) -> int:
    """Bytes (as JSON) of the entries plus the names the lane carries twice more (the finding and
    `failed`)."""
    both = len(json.dumps(CHECKS_FAILED + ", ".join(said))) + len(json.dumps(said))
    return len(json.dumps(entries)) + both


def _names(names: Sequence[str]) -> tuple[list[str], int]:
    """The names as the lane carries them, and how many of `names` they cover. Decided by the
    names alone (never by what output arrived), so the same checks give the same names on every
    look: whole when they fit `BYTES` with a marker each, else bounded ever shorter (each ending
    in a hash of the whole), and last, when even those do not fit, the first ones and a count."""
    for size in (NAME, 64, 40, 24, 16):
        said = [_name(name, size) for name in names]
        if _size([{"check": n, "output": MARK} for n in said], said) <= BYTES:
            return said, len(said)
    keep = len(names)
    while keep:
        keep = keep * 3 // 4
        said = [*(_name(name, 16) for name in names[:keep]), f"+{len(names) - keep} more"]
        if _size([{"check": n, "output": MARK} for n in said], said) <= BYTES:
            break
    return said, keep


def _fit(entries: list[dict[str, str]], names: Sequence[str]) -> list[dict[str, str]]:
    """The entries as the engine stores them (JSON), in at most `BYTES` bytes with the check names
    the lane carries twice more. The names are fixed first (`_names`); when the whole is over: the
    reasons repeated for checks with no output are shortened, then the summaries and logs are cut
    together, ever shorter (a log keeps its last lines), what still does not fit is replaced by a
    marker that names its check, and last the markers are cut to a word. `names` are the checks,
    in the order of `entries`."""
    said, kept = _names(names)
    entries[:] = entries[:kept] + (
        [{"check": said[-1], "output": MARK}] if kept < len(names) else []
    )
    for entry, name in zip(entries, said, strict=True):
        entry["check"] = name
    over = _size(entries, said) - BYTES  # bytes over the cap

    def edit(entry: dict[str, str], new: dict[str, str]) -> None:
        nonlocal over
        over += len(json.dumps(new)) - len(json.dumps(entry))
        entry.clear()
        entry.update(new)

    for entry in reversed(entries):
        if over > 0 and len(entry.get("output", "")) > 48:
            edit(entry, {**entry, "output": "unavailable: reason cut (output budget)"})
    texts = [e for e in entries if "summary" in e]
    for limit in (2000, 1000, 500, 250, 100, 40):
        for entry in texts if over > 0 else ():
            new = {**entry, "summary": _clean(entry["summary"], limit)}
            head, mark, body = entry.get("log", "").partition("(data): ")
            if len(body) > limit + 100:
                new["log"] = head + mark + _tail(body, limit + 100)
            edit(entry, new)
    for entry in sorted(texts, key=lambda e: -len(json.dumps(e))):
        if over > 0:
            edit(entry, {"check": entry["check"], "output": MARK})
    for entry in entries:
        if over > 0 and "output" in entry:
            said_why = entry["output"]
            edit(
                entry,
                {
                    **entry,
                    "output": "not fetched (>5)" if said_why == NOT_FETCHED else said_why[:20],
                },
            )
    return entries


def _tail(log: str, limit: int) -> str:
    """The last `limit` characters of a log, marked when anything was cut."""
    if len(log) <= limit:
        return log
    return (
        "[cut] " + log.removeprefix("[cut] ")[-(limit - 6) :]
        if limit > 6
        else "not read: the output budget is spent"
    )


class _Bounded:
    """A reply read no later than `stop` and to at most `CAP` bytes: `read` is a loop of single
    receives with the deadline checked after each, so a slow trickle ends with the deadline."""

    def __init__(self, reply: Any, stop: float) -> None:
        self._reply, self._stop = reply, stop

    def __getattr__(self, name: str) -> Any:
        return getattr(self._reply, name)

    def __enter__(self) -> _Bounded:
        return self

    def __exit__(self, *error: Any) -> None:
        self._reply.close()

    def read(self, size: int = -1) -> bytes:
        got = b""
        while chunk := self._reply.read1(65_536):
            got += chunk
            if time.monotonic() > self._stop or len(got) > CAP:
                raise TimeoutError
        if getattr(self._reply, "length", None):  # it ended before it said it would
            raise http.client.IncompleteRead(got)
        return got


class _Opener:
    """The client's opener, whose replies (and error replies) are `_Bounded`."""

    def __init__(self, opener: Any, stop: float) -> None:
        self._opener, self._stop = opener, stop

    def open(self, request: Any, timeout: float) -> Any:
        try:
            left = max(self._stop - time.monotonic(), 0.01)  # no request outlives the deadline
            return _Bounded(self._opener.open(request, timeout=min(timeout, left)), self._stop)
        except urllib.error.HTTPError as error:
            error.read = _Bounded(error, self._stop).read  # type: ignore[method-assign, assignment]
            raise


class CheckOutput(HttpGitHub):
    def failed_output(
        self,
        token: Token,
        repository: str,
        sha: str,
        names: Sequence[str],
        stop: float | None = None,
    ) -> list[dict[str, str]]:
        """One entry per failed check: its conclusion, title and summary, and `log`, its job's
        last lines or why not. `stop` is the owner activity's deadline (`time.monotonic()`): the
        wait never passes it, and what was read by then is kept, the rest saying "not read"."""
        stop = min(math.inf if stop is None else stop, time.monotonic() + SECONDS)
        entries: list[dict[str, str]] = []
        runs: dict[str, dict[str, Any]] = {}
        # A thread, so that the deadline holds however slowly GitHub answers: the caller waits no
        # longer than `stop`, then takes the entries finished so far.
        done = threading.Event()

        def work() -> None:
            self._gather(token, repository, sha, names, stop, entries, runs)
            done.set()

        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        done.wait(max(stop - time.monotonic(), 0))  # nothing waits past the deadline
        # the thread may still be working: copies; a listing it did not finish keeps its pages
        got = [dict(entry) for entry in entries]
        got = got or self._entries(names, dict(runs), "unavailable: not read: time is spent")[0]
        texts = [e for e in got if "summary" in e]
        _share(texts)
        for entry in texts:
            if "tail" in entry:  # read: its text, whatever it says, is data
                entry["log"] = f"the last lines of its job's log (data): {entry.pop('tail')}"
        return _fit(got, names)

    def checks(self, token: Token, repository: str, sha: str) -> tuple[Check, ...]:
        """The latest run of each check of the commit. A page that fails (or the deadline) is the
        error: a listing with pages missing is not a verdict, red or green."""
        runs: dict[str, dict[str, Any]] = {}
        self._runs(
            token, repository, sha, time.monotonic() + SECONDS, runs
        )  # a page lost is the error
        found = tuple(
            Check(
                str(r["name"]),
                str(r["status"]),
                r["conclusion"],
                str(r.get("completed_at") or r.get("started_at") or ""),
            )
            for r in runs.values()
        )
        return found

    def _entries(
        self, names: Sequence[str], runs: dict[str, dict[str, Any]], said: str
    ) -> tuple[list[dict[str, str]], list[tuple[dict[str, str], dict[str, Any]]]]:
        """The entry of each name, each whole (its log not read, until it is), and the entries
        whose logs are to be read with their runs."""
        wanted = set(names)
        first = [name for name in runs if name in wanted][:FETCHED]  # GitHub's order
        entries: list[dict[str, str]] = []
        reads: list[tuple[dict[str, str], dict[str, Any]]] = []
        for name in names:  # every entry first, so a slow log costs no other check its output
            run = runs.get(name)
            if run is not None and name not in first:
                entries.append({"check": _name(name), "output": NOT_FETCHED})
                continue
            if run is None or str(run.get("conclusion")) in PASSED or not _done(run):
                now = (
                    said
                    if run is None
                    else "not read: its latest run has since passed or is running again"
                )
                entries.append({"check": _name(name), "output": now})
                continue
            out = run.get("output") if isinstance(run.get("output"), dict) else None
            entry = {
                "check": _name(name),
                "conclusion": _clean(run.get("conclusion"), TITLE),
                "title": (
                    _clean(out.get("title"), TITLE) or "(none given)"
                    if out is not None
                    else "not read: no readable output"
                ),
                "summary": (_clean(out.get("summary"), SUMMARY) if out is not None else "")
                or "(none given)",
                "log": f"{UNREAD}not read: time is spent",
            }
            entries.append(entry)
            reads.append((entry, run))
        return entries, reads

    def _gather(
        self,
        token: Token,
        repository: str,
        sha: str,
        names: Sequence[str],
        stop: float,
        entries: list[dict[str, str]],
        runs: dict[str, dict[str, Any]],
    ) -> None:
        """Publish the entry of each name in `entries`, then read each log into its entry."""
        try:  # a page that fails keeps the pages read before it (in `runs`)
            self._within(stop)._runs(token, repository, sha, stop, runs)
            said, lost = "unavailable: GitHub lists no run of that name for the commit", ""
        except FAILED as error:
            said = f"unavailable: {_why(error)}"
            lost = f"incomplete: the check listing stopped ({_why(error)}); later runs unread"
        made, reads = self._entries(names, runs, said)
        for entry in made:
            if lost and "summary" in entry:
                entry["listing"] = lost
        entries.extend(made)
        logs: Token | Exception | None = None
        client = self._within(stop)
        for entry, run in reads:
            try:
                if time.monotonic() >= stop:  # before a token: the caller has gone on
                    raise GitHubError(0, "GET", "", "not read: time is spent")
                if logs is None:  # one token for every log; a refusal is the same for each
                    try:
                        logs = client.token(repository, READ)
                    except FAILED as error:
                        logs = error
                if isinstance(logs, Exception):
                    raise logs
                if time.monotonic() >= stop:  # after the token as well
                    raise GitHubError(0, "GET", "", "not read: time is spent")
                entry["tail"] = client._log(logs, repository, int(run["id"]), LOG, stop)
                entry.pop("log")
            except FAILED as error:
                entry["log"] = f"{UNREAD}{_why(error)}"

    def _within(self, stop: float) -> CheckOutput:
        """This client with a request timeout the deadline leaves room for (at most 5 s)."""
        client = copy.copy(self)
        client._opener = _Opener(self._opener, stop)  # type: ignore[assignment]
        client._timeout = min(self._timeout, 5, max(stop - time.monotonic(), 0.5))
        return client

    def _runs(
        self, token: Token, repository: str, sha: str, stop: float, found: dict[str, dict[str, Any]]
    ) -> None:
        """The latest check run of each name on the commit: the one the gate counts (the latest
        completed_at, else started_at), added to `found` page by page."""
        path, page = f"/repos/{repository}/commits/{sha}/check-runs", 1
        while time.monotonic() < stop:
            query = {"per_page": 100, "page": page}
            total, runs = self._read(
                lambda r: (int(r["total_count"]), list(r["check_runs"])), "GET", path, token,
                query=query,
            )  # fmt: skip
            for run in runs:
                name, at = str(run["name"]), run.get("completed_at") or run.get("started_at")
                if name not in found or str(at or "") >= str(
                    found[name].get("completed_at") or found[name].get("started_at") or ""
                ):
                    found.pop(name, None)  # in the order of the runs GitHub lists last
                    found[name] = run
            if not runs or page * 100 >= total:
                return
            page += 1
        raise GitHubError(0, "GET", path, "not read: time is spent")

    def _log(self, token: Token, repository: str, job: int, limit: int, stop: float) -> str:
        """The last `LINES` lines of a job's log, at most `limit` characters, read as a stream:
        its download URL is where the API redirects (no credential goes there)."""
        path = f"/repos/{repository}/actions/jobs/{job}/logs"
        request = urllib.request.Request(
            self._base + path,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token.value}",
                "User-Agent": "sortyard",
                "X-GitHub-Api-Version": API_VERSION,
            },
        )
        try:
            self._opener.open(request, timeout=self._timeout)
            raise GitHubError(0, "GET", path, "the API gave no download URL")
        except urllib.error.HTTPError as error:
            where = error.headers.get("Location") if error.code == 302 else None
            if not where or not where.startswith(("https://", "http://")):
                raise GitHubError(error.code, "GET", path, "no log to download") from None
        except (OSError, http.client.HTTPException) as error:
            raise GitHubError(0, "GET", path, f"no answer ({type(error).__name__})") from None
        tail, cut = b"", False
        try:
            if time.monotonic() >= stop:  # the caller may have gone on
                raise TimeoutError
            with self._opener.open(urllib.request.Request(where), timeout=self._timeout) as log:
                while chunk := log.read1(65_536):  # one receive: the deadline is checked after each
                    tail = tail + chunk
                    cut, tail = cut or len(tail) > 4 * limit, tail[-4 * limit :]
                    if time.monotonic() > stop:
                        raise TimeoutError
                if log.length:  # it ended before it said it would
                    raise http.client.IncompleteRead(b"")
        except (OSError, ValueError, http.client.HTTPException) as error:
            raise GitHubError(0, "GET", path, f"log not read ({type(error).__name__})") from None
        lines = tail.decode(errors="replace").replace("\0", "").removesuffix("\n").split("\n")
        text = "\n".join(lines[-LINES:])  # a cut tail starts inside a line: marked below
        return "[cut] " + text[-(limit - 6) :] if cut or len(text) > limit else text
