"""The read-only Fidemra Team Memory port (sy-brief-fidemra-lessons).

`Fidemra.list_approved(team, project, limit)` calls Fidemra's `listApprovedTeamMemory`
(`GET {base}/api/v1/teams/{teamSlug}/memory?project=..&limit=..`) with the `memory:read` bearer,
follows `nextCursor` (as `cursor`, with the same project and page size) for at most
`PAGE_CAP` pages, and gives the approved lessons as `Lesson` values. The contract is the
vendored fragment `tests/contracts/fidemra/fragment.json`.

Anything short of a complete, contract-valid read raises `MemoryUnavailable` before any lesson
is returned: an HTTP error (401, 503...), a dropped connection or a timeout, a body the
contract does not allow (a missing field, a kind outside the enum, a timestamp that does not
parse), a truncated page with no usable cursor, or a cursor still left at the page cap (the
pages run in `sourceUpdatedAt` order while a brief wants `publishedAt` order: an incomplete
read cannot say which lessons are newest). So does a lesson any of whose fields holds the
bearer token (R1): the check is here, where the token is, and covers every lesson read, not
only the ones a brief's budget takes.
"""

from __future__ import annotations

import http.client
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, fields
from datetime import datetime
from typing import Any

#: The most pages one read follows; a cursor left after them makes the read incomplete.
PAGE_CAP = 10
#: The page size asked for when none is given (the contract allows 1..100).
PAGE_SIZE = 50
#: The kinds the contract's `ApprovedTeamMemoryEntry.kind` allows.
KINDS = frozenset({"pitfall", "practice", "decision", "convention"})
_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
_PROJECT = re.compile(r"[a-z0-9][a-z0-9._-]{0,99}")
_TEXT = ("memoryId", "title", "lesson", "applicability")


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
    applicability: str
    published_at: str


Opener = Callable[..., Any]


def _timestamp(value: Any) -> str:
    if not isinstance(value, str):
        raise MemoryUnavailable("a lesson's timestamp is not text")
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        raise MemoryUnavailable("a lesson's timestamp is not a date-time") from None
    if when.tzinfo is None:
        raise MemoryUnavailable("a lesson's timestamp has no offset")
    return value


def _entry(raw: Any) -> Lesson:
    if not isinstance(raw, dict):
        raise MemoryUnavailable("a lesson is not an object")
    for name in (*_TEXT, "kind", "publishedAt", "sourceUpdatedAt"):
        if name not in raw:
            raise MemoryUnavailable(f"a lesson has no {name}")
    for name in _TEXT:
        if not isinstance(raw[name], str):
            raise MemoryUnavailable(f"a lesson's {name} is not text")
    for name in ("memoryId", "title", "lesson"):
        if not raw[name]:
            raise MemoryUnavailable(f"a lesson's {name} is empty")
    if raw["kind"] not in KINDS:
        raise MemoryUnavailable("a lesson's kind is not one the contract allows")
    if raw.get("project") is not None and not isinstance(raw["project"], str):
        raise MemoryUnavailable("a lesson's project is not text")
    _timestamp(raw["sourceUpdatedAt"])
    return Lesson(
        memory_id=raw["memoryId"],
        kind=raw["kind"],
        title=raw["title"],
        lesson=raw["lesson"],
        applicability=raw["applicability"],
        published_at=_timestamp(raw["publishedAt"]),
    )


def _page(body: Any) -> tuple[list[Lesson], str | None, bool]:
    if not isinstance(body, dict):
        raise MemoryUnavailable("the page is not an object")
    for name in ("entries", "nextCursor", "truncated"):
        if name not in body:
            raise MemoryUnavailable(f"the page has no {name}")
    entries, cursor, truncated = body["entries"], body["nextCursor"], body["truncated"]
    if not isinstance(entries, list):
        raise MemoryUnavailable("the page's entries are not a list")
    if cursor is not None and (not isinstance(cursor, str) or not 1 <= len(cursor) <= 512):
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
        opener: Opener = urllib.request.urlopen,
    ) -> None:
        self._base, self._token, self._timeout = base.rstrip("/"), token, timeout
        self._pages, self._open = pages, opener

    def list_approved(self, team: str, project: str, limit: int = PAGE_SIZE) -> list[Lesson]:
        """Every approved lesson of `team` for `project`, read whole, or `MemoryUnavailable`."""
        if not _SLUG.fullmatch(team) or not _PROJECT.fullmatch(project):
            raise MemoryUnavailable("the team or project is not a slug the contract allows")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise MemoryUnavailable("the page size is not one the contract allows")
        token = self._token()
        if not token:
            raise MemoryUnavailable("no memory:read token")
        found: list[Lesson] = []
        cursor: str | None = None
        seen: set[str] = set()
        for _ in range(self._pages):
            lessons, cursor, truncated = _page(self._get(team, project, limit, cursor, token))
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
            if any(token in str(getattr(lesson, f.name)) for f in fields(lesson)):
                raise MemoryUnavailable("a lesson holds the memory:read token")
        return found

    def _get(self, team: str, project: str, limit: int, cursor: str | None, token: str) -> Any:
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
            with self._open(request, timeout=self._timeout) as response:
                status = response.status
                raw = response.read()
                kind = response.headers.get("Content-Type", "")
        except urllib.error.HTTPError as error:
            raise MemoryUnavailable(f"Fidemra answered {error.code}") from None
        except (
            OSError,
            ValueError,
            http.client.HTTPException,
        ):  # refused, dropped, timed out, a broken reply
            raise MemoryUnavailable("Fidemra could not be read") from None
        if status != 200 or "json" not in kind:
            raise MemoryUnavailable(f"Fidemra answered {status} without the page")
        try:
            return json.loads(raw)
        except ValueError:
            raise MemoryUnavailable("Fidemra's page is not JSON") from None
