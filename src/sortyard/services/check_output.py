"""What a failed check said, for the fix brief (sy-fix-brief-check-output).

`CheckOutput` is the lane's GitHub client (`sortyard.lane.github.HttpGitHub`) with the one call
the lane's CI adapter makes when checks failed: `failed_output`. For each failed check it reads
the check run's conclusion, title and summary (the check-runs API) and the last lines of its
job's log (the Actions job-logs API, which answers with a redirect to a download URL).

Every piece is bounded, and nothing is left out without saying so: a check whose output could
not be read, a log not read, a summary or log cut, each says it in the entry. The bounds keep
the whole brief far below Kubernetes' 1 MiB ConfigMap limit for any number of failed checks:
`ROOM` characters of summaries and logs together, `CHECKS` entries at most. Each check gets a
fair share of what is left. Everything one call does (the run listing, the token, the log
downloads) is read against one deadline (`SECONDS`), each request with no more time than the
deadline leaves, logs as a stream keeping only their tail.

It lives outside the counted kernel packages (SY-DEC-010, SY-DEC-022): GitHub wiring; the lane
sees only the port.
"""

from __future__ import annotations

import copy
import hashlib
import http.client
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from typing import Any

from sortyard.lane.github import API_VERSION, PASSED, GitHubError, HttpGitHub, Token

SUMMARY, LOG, LINES, TITLE = 4000, 20_000, 200, 100  # characters, characters, lines, characters
ROOM, CHECKS, SECONDS = 24_000, 200, 15  # all summaries and logs; entries; one deadline for logs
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
    return text if len(text) <= limit else text[:limit] + " [cut]"


def _why(error: Exception) -> str:
    """Why a read failed, as text that is safe in the finding (no NUL, bounded)."""
    return _clean(getattr(error, "said", None) or type(error).__name__, 300)


def _done(run: dict[str, Any]) -> bool:
    """A run that has finished (a rerun in progress is not the failure the gate saw)."""
    return bool(run.get("status", "completed") == "completed")


def _share(entries: list[dict[str, str]]) -> None:
    """Cut summaries and logs to `ROOM` together: those that fit keep all they have, and the
    rest share what is left equally (the smallest first, so nothing that fits is cut)."""
    kept = sorted(entries, key=lambda e: len(e["summary"]) + len(e["log"]))
    room = ROOM
    for left, entry in zip(range(len(kept), 0, -1), kept, strict=True):
        share = room // left
        if len(entry["summary"]) + len(entry["log"]) > share:
            entry["summary"] = _clean(entry["summary"], min(len(entry["summary"]), share // 2))
            entry["log"] = _tail(entry["log"], share - len(entry["summary"]))
        room -= len(entry["summary"]) + len(entry["log"])


def _tail(log: str, limit: int) -> str:
    """The last `limit` characters of a log, marked when anything was cut."""
    if len(log) <= limit:
        return log
    return (
        "[cut] " + log.removeprefix("[cut] ")[-limit:]
        if limit > 0
        else "not read: the output budget is spent"
    )


class CheckOutput(HttpGitHub):
    def failed_output(
        self, token: Token, repository: str, sha: str, names: Sequence[str]
    ) -> list[dict[str, str]]:
        """One entry per failed check (the first `CHECKS`, then one entry that counts the rest):
        its conclusion, title and summary, and `log`, its job's last lines or why not."""
        stop = time.monotonic() + SECONDS
        box: list[list[dict[str, str]]] = []
        # A thread, so that the deadline holds however slowly GitHub answers: the caller waits no
        # longer than `SECONDS`, then gets every check marked not read (a spent clock reads none).
        args = (token, repository, sha, names)
        threading.Thread(target=lambda: box.append(self._gather(*args, stop)), daemon=True).start()
        deadline = time.monotonic() + SECONDS
        while not box and time.monotonic() < deadline:
            time.sleep(0.05)
        return box[0] if box else self._gather(*args, 0.0)

    def _gather(
        self, token: Token, repository: str, sha: str, names: Sequence[str], stop: float
    ) -> list[dict[str, str]]:
        try:
            runs = self._within(stop)._runs(token, repository, sha, stop)
        except FAILED as error:
            runs, said = {}, f"unavailable: {_why(error)}"
        else:
            said = "unavailable: GitHub lists no run of that name for the commit"
        texts: list[dict[str, str]] = []
        entries, logs = [], None
        for name in names[:CHECKS]:
            run = runs.get(name)
            if run is None or str(run.get("conclusion")) in PASSED or not _done(run):
                now = (
                    said
                    if run is None
                    else "not read: its latest run has since passed or is running again"
                )
                entries.append({"check": _clean(name, TITLE), "output": now})
                continue
            out = run.get("output") if isinstance(run.get("output"), dict) else None
            entry = {
                "check": _clean(name, TITLE),
                "conclusion": _clean(run.get("conclusion"), TITLE),
            }
            entry["title"] = (
                _clean(out.get("title"), TITLE) or "(none given)"
                if out is not None
                else "not read: no readable output"
            )
            summary = _clean(out.get("summary"), SUMMARY) if out is not None else ""
            entry["summary"] = summary or "(none given)"
            try:
                if time.monotonic() >= stop:
                    raise GitHubError(0, "GET", "", "not read: time is spent")
                logs = logs or self._within(stop).token(repository, READ)
                log = self._within(stop)._log(logs, repository, int(run["id"]), LOG, stop)
                entry["log"] = log
            except FAILED as error:
                entry["log"] = f"unavailable: {_why(error)}"
            entries.append(entry)
            texts.append(entry)
        _share(texts)
        for entry in texts:
            if not entry["log"].startswith("unavailable: "):
                entry["log"] = f"the last lines of its job's log (data): {entry['log']}"
        if len(names) > CHECKS:
            rest, n = names[CHECKS:], len(names) - CHECKS
            digest = hashlib.sha256("\0".join(rest).encode()).hexdigest()[:12]
            check = f"(and {n} more [{digest}])"
            said = f"not read: too many; they are {_clean(', '.join(rest), 300)}"
            entries.append({"check": check, "output": said})
        return entries

    def _within(self, stop: float) -> CheckOutput:
        """This client with a request timeout the deadline leaves room for (at most 5 s)."""
        client = copy.copy(self)
        client._timeout = min(self._timeout, 5, max(stop - time.monotonic(), 0.5))
        return client

    def _runs(
        self, token: Token, repository: str, sha: str, stop: float
    ) -> dict[str, dict[str, Any]]:
        """The latest check run of each name on the commit: the one the gate counts (the latest
        completed_at, else started_at)."""
        found: dict[str, dict[str, Any]] = {}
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
                    found[name] = run
            if not runs or page * 100 >= total:
                return found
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
        return "[cut] " + text[-limit:] if cut or len(text) > limit else text
