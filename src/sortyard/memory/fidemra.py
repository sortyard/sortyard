"""The read-only Fidemra Team Memory port (sy-brief-fidemra-lessons).

`Fidemra.list_approved(team, project, limit)` calls Fidemra's `listApprovedTeamMemory`
(`GET {base}/api/v1/teams/{teamSlug}/memory?project=..&limit=..`) with the `memory:read` bearer,
follows `nextCursor` (as `cursor`, with the same project and page size) for at most
`PAGE_CAP` pages, and gives the approved lessons as `Lesson` values. The contract is the
vendored fragment `tests/contracts/fidemra/fragment.json`.

Anything short of a complete, contract-valid read raises `MemoryUnavailable` before any lesson
is returned: an HTTP error (401, 503...), a dropped connection or a timeout, a body the
contract does not allow (a missing field, a kind outside the enum, a timestamp that does not
parse, a null `nextCursor`, `sourceRefs` that are not 1 to 8 structured references), a
truncated page with no usable cursor, a redirect (the bearer is never sent anywhere
but the configured endpoint), a lookup that outlasts `LOOKUP_SECONDS` whole (a launch waits on
it), or a cursor still left at the page cap (the
pages run in `sourceUpdatedAt` order while a brief wants `publishedAt` order: an incomplete
read cannot say which lessons are newest). So does a lesson any of whose fields holds the
bearer token (R1): the check is here, where the token is, and covers every lesson read, not
only the ones a brief's budget takes.
"""

from __future__ import annotations

import http.client
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, fields
from datetime import datetime
from typing import Any

#: The most pages one read follows; a cursor left after them makes the read incomplete.
PAGE_CAP = 10
#: The page size asked for when none is given (the contract allows 1..50).
PAGE_SIZE = 50
PAGE_MAX = 50
#: The longest cursor the contract allows.
CURSOR_MAX = 1024
#: The longest one whole lookup (every page) may take, so that a launch waiting on it still
#: has its time to go on without the lessons (an owner attempt's activity timeout is 60 s).
LOOKUP_SECONDS = 20.0
#: The most bytes of one page read (a page holds at most `PAGE_MAX` entries).
BODY_MAX = 8 * 1024 * 1024
#: The kinds the contract's `ApprovedTeamMemoryEntry.kind` allows.
KINDS = frozenset({"workflow", "correction", "debugging_pattern", "gotcha"})
#: How many source references an entry carries (`sourceRefs`, each a structured reference).
SOURCE_REFS = range(1, 9)
_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
_PROJECT = re.compile(r"[a-z0-9][a-z0-9._-]{0,99}")
_TEXT = ("memoryId", "title", "lesson", "sourceId")
#: RFC 3339 `date-time` (the contract's format), with any number of fractional digits.
_DATE_TIME = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})[Tt](\d{2}):(\d{2}):(\d{2})(?:\.\d+)?(?:[Zz]|[+-](\d{2}):(\d{2}))"
)


class MemoryUnavailable(Exception):
    """The approved lessons could not be read whole and as the contract says. The message is
    fixed text: never a body, a URL with its query, or the token."""


@dataclass(frozen=True)
class Lesson:
    """One approved Team Memory lesson, as a brief may carry it."""

    memory_id: str
    kind: str
    title: str
    lesson: str
    applicability: str | None
    published_at: str


Opener = Callable[..., Any]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuses every redirect: the bearer goes to the configured endpoint and nowhere else."""

    def redirect_request(
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> None:
        raise urllib.error.HTTPError(req.full_url, code, "redirect refused", headers, fp)


_OPENER = urllib.request.build_opener(_NoRedirect()).open


def _timestamp(value: Any) -> str:
    """`value` when it is an RFC 3339 date-time with an offset (all its fractional digits kept:
    the brief orders by them)."""
    if not isinstance(value, str):
        raise MemoryUnavailable("a lesson's timestamp is not text")
    found = _DATE_TIME.fullmatch(value)
    try:
        if found is None:
            raise ValueError
        year, month, day, hour, minute, second, *offset = (int(g or 0) for g in found.groups())
        datetime(year, month, day, hour, minute, min(second, 59))  # 60: a leap second
        if second > 60 or offset[0] > 23 or offset[1] > 59:
            raise ValueError
    except ValueError:
        raise MemoryUnavailable("a lesson's timestamp is not a date-time") from None
    return value


def _text(value: Any, name: str) -> str:
    """`value` when it is text that UTF-8 can hold (no lone surrogate)."""
    if not isinstance(value, str):
        raise MemoryUnavailable(f"a lesson's {name} is not text")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise MemoryUnavailable(f"a lesson's {name} is not text UTF-8 can hold") from None
    return value


def _entry(raw: Any) -> Lesson:
    if not isinstance(raw, dict):
        raise MemoryUnavailable("a lesson is not an object")
    for name in (*_TEXT, "kind", "applicability", "publishedAt", "sourceUpdatedAt", "sourceRefs"):
        if name not in raw:
            raise MemoryUnavailable(f"a lesson has no {name}")
    for name in _TEXT:
        if not _text(raw[name], name) and name != "sourceId":
            raise MemoryUnavailable(f"a lesson's {name} is empty")
    applicability = raw["applicability"]
    if applicability is not None:
        _text(applicability, "applicability")
    kind = raw["kind"]
    if not isinstance(kind, str) or kind not in KINDS:
        raise MemoryUnavailable("a lesson's kind is not one the contract allows")
    if raw.get("project") is not None:
        _text(raw["project"], "project")
    refs = raw["sourceRefs"]
    if not isinstance(refs, list) or len(refs) not in SOURCE_REFS:
        raise MemoryUnavailable("a lesson's sourceRefs are not 1 to 8 references")
    if not all(isinstance(ref, dict) and ref for ref in refs):
        raise MemoryUnavailable("a lesson's source reference is not a structured reference")
    _timestamp(raw["sourceUpdatedAt"])
    return Lesson(
        memory_id=raw["memoryId"],
        kind=kind,
        title=raw["title"],
        lesson=raw["lesson"],
        applicability=applicability,
        published_at=_timestamp(raw["publishedAt"]),
    )


def _page(body: Any) -> tuple[list[Lesson], str | None, bool]:
    """A page's lessons, its cursor (None on a terminal page, where it is left out) and
    whether it was truncated."""
    if not isinstance(body, dict):
        raise MemoryUnavailable("the page is not an object")
    for name in ("entries", "truncated"):
        if name not in body:
            raise MemoryUnavailable(f"the page has no {name}")
    entries, cursor, truncated = body["entries"], body.get("nextCursor"), body["truncated"]
    if not isinstance(entries, list) or len(entries) > PAGE_MAX:
        raise MemoryUnavailable("the page's entries are not a list of a page's size")
    given = "nextCursor" in body  # left out on a terminal page; null is not a cursor
    if given and (not isinstance(cursor, str) or not 1 <= len(cursor) <= CURSOR_MAX):
        raise MemoryUnavailable("the page's nextCursor is not a cursor")
    if not isinstance(truncated, bool):
        raise MemoryUnavailable("the page's truncated is not a boolean")
    return [_entry(e) for e in entries], cursor, truncated


class Fidemra:
    """The port. `token` gives the `memory:read` bearer (read by the kernel process only)."""

    def __init__(
        self,
        base: str,
        token: Callable[[], str],
        *,
        timeout: float = 10.0,
        pages: int = PAGE_CAP,
        within: float = LOOKUP_SECONDS,
        opener: Opener = _OPENER,
    ) -> None:
        self._base, self._token, self._timeout = base.rstrip("/"), token, timeout
        self._pages, self._open, self._within = pages, opener, within

    def list_approved(self, team: str, project: str, limit: int = PAGE_SIZE) -> list[Lesson]:
        """Every approved lesson of `team` for `project`, read whole within `within` seconds
        (every page together), or `MemoryUnavailable`."""
        done: list[list[Lesson] | BaseException] = []
        until = time.monotonic() + self._within

        def read() -> None:
            try:
                done.append(self._read(team, project, limit, until))
            except BaseException as error:  # handed to the caller below
                done.append(error)

        reader = threading.Thread(target=read, name="fidemra-lessons", daemon=True)
        reader.start()
        reader.join(self._within)
        if not done:  # still reading: left to its socket timeout, its result unread
            raise MemoryUnavailable("Fidemra was not read whole in time")
        if isinstance(done[0], BaseException):
            raise done[0]
        return done[0]

    def _read(self, team: str, project: str, limit: int, until: float) -> list[Lesson]:
        if not _SLUG.fullmatch(team) or not _PROJECT.fullmatch(project):
            raise MemoryUnavailable("the team or project is not a slug the contract allows")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= PAGE_MAX:
            raise MemoryUnavailable("the page size is not one the contract allows")
        token = self._token()
        if not token:
            raise MemoryUnavailable("no memory:read token")
        found: list[Lesson] = []
        cursor: str | None = None
        seen: set[str] = set()
        for _ in range(self._pages):
            left = until - time.monotonic()
            if left <= 0:
                raise MemoryUnavailable("Fidemra was not read whole in time")
            page = self._get(team, project, limit, cursor, token, min(self._timeout, left))
            lessons, cursor, truncated = _page(page)
            found += lessons
            if cursor is None:
                if truncated:  # cut short with no way on: not the whole list
                    raise MemoryUnavailable("a page was truncated with no cursor to follow")
                break
            if cursor in seen:
                raise MemoryUnavailable("a cursor came back again")
            seen.add(cursor)
        else:
            raise MemoryUnavailable("a cursor was left at the page cap: the read is incomplete")
        for lesson in found:  # R1: no field a brief may carry holds the bearer
            if any(token in str(getattr(lesson, f.name) or "") for f in fields(lesson)):
                raise MemoryUnavailable("a lesson holds the memory:read token")
        return found

    def _get(
        self, team: str, project: str, limit: int, cursor: str | None, token: str, timeout: float
    ) -> Any:
        query = {"project": project, "limit": str(limit)}
        if cursor is not None:
            query["cursor"] = cursor
        url = (
            f"{self._base}/api/v1/teams/{urllib.parse.quote(team, safe='')}/memory?"
            + urllib.parse.urlencode(query)
        )
        request = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        try:
            with self._open(request, timeout=timeout) as response:
                status = response.status
                raw = response.read(BODY_MAX + 1)
                kind = response.headers.get("Content-Type", "")
        except urllib.error.HTTPError as error:
            raise MemoryUnavailable(f"Fidemra answered {error.code}") from None
        except (
            OSError,
            ValueError,
            http.client.HTTPException,
        ):  # refused, dropped, timed out, a broken reply
            raise MemoryUnavailable("Fidemra could not be read") from None
        if status != 200 or "json" not in kind or len(raw) > BODY_MAX:
            raise MemoryUnavailable(f"Fidemra answered {status} without the page")
        try:
            return json.loads(raw)
        except ValueError:
            raise MemoryUnavailable("Fidemra's page is not JSON") from None
