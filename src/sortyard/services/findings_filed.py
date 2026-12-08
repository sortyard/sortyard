"""Review findings an item merged with open are filed in the backlog (sy-review-findings-filed).

Under the I118 rule an item merges with findings still open: an earlier finding the review of
the fix's diff re-raised (rule fix-diff-review, sortyard#261: its `fix_diff` record's
`unanswered`, places in the findings sent to the item's fix), and findings a review noticed
outside the item's scope (plan item X1: a review's `noticed`, a verify report's `outside`). They
were only recorded on the item, so nobody picked them up. Now a loop beside the observer files
each one as an open entry of the item's project's backlog, linked to the item and its pull
request: lane, repository and base the item's, so it can be admitted as it is; the default rank
(the bottom); the source `finding:<item-id>:<finding key>`.

Filing is idempotent on (item, finding): an item is done once the filer's own ledger Event
(`findings-filed` of kind `item_findings` and the item's id, by `ACTOR`) is recorded, in the
same transaction as every entry filed from it, under a lock of the item, so a second pass, a
restart or two kernels at once never make a second entry. Nothing a caller of the API can write
marks an item done: not a backlog entry's spec, not an entry made beforehand under the id the
filer derives (`entry_id`; the entry is then filed under another). A finding recorded both
ways (re-raised and noticed) is one finding, by its key; one the review of a later fix's diff
answered is not open. A pass that cannot write (the database away, an insert refused) files
nothing for that item and leaves it to the next pass. Each entry's creation is recorded as the
API's is (an AuditLog entry and a `create` ledger Event).

An entry carries the finding's key, kind and anchor (repository, file, line), the item's id and
its pull request's URL, and never the reviewer's text (lead decision 12-08 on
backlog-exposes-reviewer-secrets): a reviewer runs the branch's code, so the text can repeat a
credential of any shape, and no title, spec, audit entry or ledger Event of the filer holds it.
The key and the anchor go through the one redaction (which knows Sortyard's own tokens) and
`opaque_masked`, which masks any long run of mixed letters and digits. The text stays on the
source item, read through its findings; the worker brief of an item admitted from a filed entry
reads it from there (`source_finding`), as untrusted data.

The pass is the kernel service's, beside `sortyard.lane.withdrawn`; it is not a counted kernel
package (SY-DEC-010): it reads the records the kernel keeps and writes the backlog of the API.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import Any

from psycopg.types.json import Jsonb

from sortyard.api import store
from sortyard.kernel import scope as scopes
from sortyard.kernel import store as kstore
from sortyard.kernel.admission import ref_safe
from sortyard.redaction import MASK

log = logging.getLogger(__name__)

#: Who files the entries, on their AuditLog entries and ledger Events.
ACTOR = {"kind": "system", "id": "review-findings-filer"}
#: The ledger Event that records an item's findings filed (its object: this kind, the item's id,
#: so the item's own history is untouched): the only proof an item is done.
MARK, FILED = "item_findings", "findings-filed"
#: The step between ranks: a filed entry goes to the bottom, as one the API creates.
RANK_STEP = 1024.0
TITLE_LIMIT = 200

Connect = Callable[[], Any]
#: The one redaction (sortyard.redaction.masked), handed in by the service.
Mask = Callable[[Any], Any]

# A stay that may hold a finding left open: a fix-diff record with an unanswered place, findings
# noticed outside the scope, or a verify report's findings outside it (`open_findings` judges).
_OPEN = (
    "(r.detail @? 'strict $.fix_diff.unanswered[0]' OR r.detail @? 'strict $.noticed[0]'"
    " OR r.detail @? 'strict $.outside[0]')"
)
# The merged items with a finding left open and not yet filed by the filer, oldest first. No
# limit: once filed an item is no longer one, so what is left is what failed or is new.
_TO_FILE = (
    "SELECT i.workspace_id, i.id, i.project_id"
    " FROM sortyard.item AS i"
    " WHERE i.state = 'merged'"
    "   AND EXISTS (SELECT 1 FROM sortyard.item_run AS r"
    "     WHERE (r.workspace_id, r.item_id) = (i.workspace_id, i.id) AND " + _OPEN + ")"
    "   AND NOT EXISTS (SELECT 1 FROM sortyard.event AS e"
    f"     WHERE e.workspace_id = i.workspace_id AND e.object_kind = '{MARK}'"
    f"       AND e.object_id = i.id AND e.transition = '{FILED}' AND e.doc->'actor' = %s)"
    " ORDER BY i.entered_at, i.id"
)
_DONE = (
    f"SELECT 1 FROM sortyard.event WHERE workspace_id = %s AND object_kind = '{MARK}'"
    f" AND object_id = %s AND transition = '{FILED}' AND doc->'actor' = %s"
)
# Whether an entry of this id was created by the filer (and not by a caller of the API).
_OURS = (
    "SELECT 1 FROM sortyard.event WHERE workspace_id = %s AND object_kind = 'backlog_entry'"
    " AND object_id = %s AND transition = 'create' AND doc->'actor' = %s"
)
_STAYS = (
    "SELECT sequence, state, from_state, detail FROM sortyard.item_run"
    " WHERE (workspace_id, item_id) = (%s, %s) ORDER BY sequence"
)


def _spec_sql(conn: Any) -> str:
    """The item's lane, repository and base, and its scope of now (an amended one, if any)."""
    return (
        f"SELECT s.lane, s.repository, s.base, {kstore.scope_of('s', kstore.scope_ready(conn))}"
        " FROM sortyard.item_spec AS s"
        f"{kstore.latest_input('s', kstore.inputs_ready(conn))}"
        " WHERE (s.workspace_id, s.item_id) = (%s, %s)"
    )


_INSERT = (
    "INSERT INTO sortyard.backlog_entry (workspace_id, id, project_id, title, spec, lane,"
    " repository, base, rank, source, created_hash)"
    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
    " ON CONFLICT DO NOTHING RETURNING created_at, updated_at"
)


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _findings(value: Any) -> list[Mapping[str, Any]]:
    return [f for f in value if isinstance(f, Mapping)] if isinstance(value, list) else []


def _key(finding: Mapping[str, Any]) -> str:
    key = finding.get("key")
    return str(key) if key is not None and str(key).strip() else str(finding.get("text") or "")


def shown_key(finding: Mapping[str, Any], mask: Mask) -> str:
    """A finding's key as a backlog entry shows it: its key masked, or for one with no key a
    name derived from its text (never the text itself)."""
    key = finding.get("key")
    if key is not None and str(key).strip():
        return opaque_masked(str(mask(str(key))))
    return "unkeyed-" + hashlib.sha256(_key(finding).encode()).hexdigest()[:12]


def open_findings(
    stays: Iterable[Mapping[str, Any]], scope: Any = None, repository: str = ""
) -> tuple[list[Mapping[str, Any]], int | None]:
    """The findings an item's stays (in order) recorded as left open, one per key, in the
    order first recorded, each with how it was recorded (`unanswered` or `noticed`); and the
    item's pull request number, the last one its stays name.

    A held review of a fix's diff a person's closing answer named (`closed.held`: waived,
    deferred, accepted) left nothing open: the item records what it held as closed. The
    `noticed` of a review of a fix's diff holds its new in-scope notes too (rule
    fix-diff-review): only those anchored outside the item's `scope` are filed."""
    stays = list(stays)
    handed: list[Mapping[str, Any]] = []  # the findings sent to the item's latest fix
    found: dict[str, dict[str, Any]] = {}
    pull: int | None = None
    area = scopes.of(scope, repository)
    closed = {
        held
        for stay in stays
        if type(held := _mapping(_mapping(stay.get("detail")).get("closed")).get("held")) is int
    }

    def add(finding: Mapping[str, Any], how: str) -> None:
        key = _key(finding)
        if key and key not in found:
            found[key] = {**finding, "recorded": how}
        elif key:  # recorded again: what the first record left out (a kind, an anchor) is added
            found[key] = {**finding, **found[key]}

    for stay in stays:
        detail = _mapping(stay.get("detail"))
        if type(detail.get("pull")) is int:
            pull = detail["pull"]
        if stay.get("state") == "fixing" and stay.get("from_state") == "reviewing":
            handed = _findings(detail.get("findings"))
        if stay.get("sequence") in closed:  # a person closed what this held review recorded
            continue
        record = _mapping(detail.get("fix_diff"))
        # A finding a later review of a fix's diff answered is no longer open, whatever an
        # earlier one recorded of it.
        for place in record.get("answered") or []:
            if type(place) is int and 0 <= place < len(handed):
                found.pop(_key(handed[place]), None)
        for place in record.get("unanswered") or []:
            if type(place) is int and 0 <= place < len(handed):
                add(handed[place], "unanswered")
        # A verify report keeps its in-scope notes as `noticed` and what is outside the scope
        # as `outside`: only the latter is filed. A full review's `noticed` is outside it.
        verify = any(k in detail for k in ("fixed", "new", "outside"))
        for finding in _findings(detail.get("outside" if verify else "noticed")):
            if record and scopes.inside(area, repository, finding):
                continue  # a fix-diff review's new in-scope note: not outside the scope
            add(finding, "noticed")
    return list(found.values()), pull


# A run of token characters long enough to be a credential (base64 or URL-safe base64).
_RUN = re.compile(r"(?<![A-Za-z0-9_+/=-])[A-Za-z0-9_+/=-]{24,}+")


def opaque_masked(text: str) -> str:
    """`text` with each long run of token characters that mixes upper and lower case letters and
    digits (a token's shape, a commit id's or a path's not) replaced by the redaction's mask."""

    def mask(match: re.Match[str]) -> str:
        run = match.group(0)
        mixed = (
            any(c.isupper() for c in run)
            and any(c.islower() for c in run)
            and any(c.isdigit() for c in run)
        )
        return MASK if mixed else run

    return _RUN.sub(mask, text)


def anchor_masked(value: str) -> str:
    """An anchor (a repository, a file) masked as `opaque_masked`, one path segment at a time: a
    path's segments are its own (`src/APIv2/RequestRouterConfig.py` is kept), a long mixed run
    within one is masked."""
    return "/".join(opaque_masked(segment) for segment in value.split("/"))


def entry_id(item: str, finding: Mapping[str, Any]) -> str:
    """The backlog entry id of (item, finding): the same for the same pair, always."""
    digest = hashlib.sha256(f"{item}\0{_key(finding)}".encode()).hexdigest()[:16]
    candidate = f"{item[:150].rstrip('.')}-finding-{digest}"
    return candidate if ref_safe(candidate) else f"finding-{digest}"


def anchor_of(finding: Mapping[str, Any]) -> dict[str, Any]:
    return {k: finding[k] for k in ("repository", "file", "line") if finding.get(k) is not None}


def pull_url(web: str, repository: str, number: int | None) -> str | None:
    return None if number is None else f"{web.rstrip('/')}/{repository}/pull/{number}"


def web_of(api_url: str) -> str:
    """The web address of the GitHub an API address is of."""
    api_url = api_url.rstrip("/")
    if api_url == "https://api.github.com":
        return "https://github.com"
    return api_url.removesuffix("/api/v3")


class FindingFiler:
    """Files each finding a merged item left open as one backlog entry of its project."""

    def __init__(self, connect: Connect, mask: Mask, web: str = "https://github.com") -> None:
        self._connect, self._mask, self._web = connect, mask, web

    def run_pass(self) -> int:
        """One pass; how many entries were filed."""
        try:
            with self._connect() as conn:
                rows = conn.execute(_TO_FILE, (Jsonb(ACTOR),)).fetchall()
        except Exception as error:  # the database is away
            log.warning("finding filing pass failed: %s", type(error).__name__)
            return 0
        filed = 0
        for tenant, item, project in rows:
            try:
                filed += self.file(str(tenant), str(item), str(project))
            except Exception as error:  # left for a later pass
                log.warning("the findings of %s not filed: %s", item, type(error).__name__)
        return filed

    async def run(
        self, interval: float, sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep
    ) -> None:
        while True:
            await asyncio.to_thread(self.run_pass)
            await sleep(interval)

    def file(self, tenant: str, item: str, project: str) -> int:
        """File the item's open findings, all in one transaction; how many entries were new."""
        with self._connect() as conn:
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))", (f"findings:{tenant}:{item}",)
            )
            if conn.execute(_DONE, (tenant, item, Jsonb(ACTOR))).fetchone() is not None:
                return 0  # filed by another pass since this one looked
            columns = ("sequence", "state", "from_state", "detail")
            stays = [
                dict(zip(columns, row, strict=True)) for row in conn.execute(_STAYS, (tenant, item))
            ]
            spec_row = conn.execute(_spec_sql(conn), (tenant, item)).fetchone()
            if spec_row is None:
                return 0
            lane, repository, base, scope = spec_row
            findings, number = open_findings(stays, scope, repository)
            url = pull_url(self._web, repository, number)
            if not findings:  # nothing open after all (an in-scope note, a later answer)
                self._done(conn, tenant, item, project, url, [])
                return 0
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))", (f"backlog:{tenant}:{project}",)
            )
            (bottom,) = conn.execute(
                "SELECT max(rank) FROM sortyard.backlog_entry"
                " WHERE workspace_id = %s AND project_id = %s AND state = 'open'",
                (tenant, project),
            ).fetchone()
            rank = (bottom or 0.0) + RANK_STEP
            filed: list[str] = []
            for finding in findings:
                oid = self._insert(
                    conn, tenant, item, project, finding, url, rank, (lane, repository, base)
                )
                if oid is not None:
                    filed.append(oid)
                    rank += RANK_STEP
            self._done(conn, tenant, item, project, url, filed)
            return len(filed)

    @staticmethod
    def _done(
        conn: Any, tenant: str, item: str, project: str, url: str | None, filed: list[str]
    ) -> None:
        """Record the item's findings filed: the filer's own ledger Event on the item."""
        facts = {"project_id": project, "pull_request": url, "entries": filed}
        store.append_event(
            conn, tenant, ACTOR, MARK, item, FILED, before="merged", after="merged", facts=facts
        )

    def _insert(
        self,
        conn: Any,
        tenant: str,
        item: str,
        project: str,
        finding: Mapping[str, Any],
        url: str | None,
        rank: float,
        where: Sequence[str],
    ) -> str | None:
        """File one finding; the id of its entry, or None when an entry of the filer's own
        already has the id (filed before)."""
        oid = entry_id(item, finding)
        if conn.execute(_OURS, (tenant, oid, Jsonb(ACTOR))).fetchone() is not None:
            return None
        if self._taken(conn, tenant, oid):  # made by someone else: filed under another id
            oid = f"finding-{secrets.token_hex(8)}"
        lane, repository, base = where
        key = shown_key(finding, self._mask)
        kind = finding.get("kind") if isinstance(finding.get("kind"), str) else None
        anchor = {
            k: anchor_masked(v) if isinstance(v, str) else v
            for k, v in self._mask(anchor_of(finding)).items()
        }
        said = f"; anchored at {anchor}" if anchor else ""
        # The reviewer's text is not kept here (lead decision 12-08 on
        # backlog-exposes-reviewer-secrets): it can hold a credential of any shape, so it stays
        # on the source item, read through its findings, and the brief of an item admitted from
        # this entry reads it from there (`source_finding`).
        outcome = (
            f"A review finding item {item} merged with open"
            f" ({finding['recorded']}; pull request {url or 'unknown'}) is answered: the finding"
            f" {json.dumps(key)}, kind {kind or 'none'}{said}. Its text is the source item's"
            f" (GET /items/{item}/findings), not kept in the backlog."
        )
        spec = {
            "outcome": outcome,
            "acceptance": [
                {"name": f"the finding {key} no longer holds", "test": "named when groomed"}
            ],
            "finding": {
                "item_id": item,
                "pull_request": url,
                "key": key,
                "kind": kind,
                "anchor": anchor,
                "recorded": finding["recorded"],
            },
        }
        title = f"Review finding of {item}: {key}"[:TITLE_LIMIT]
        source = f"finding:{item}:{key}"
        asked: dict[str, Any] = {
            "project_id": project,
            "source": source,
            "blocked_by": [],
            "title": title,
            "spec": spec,
            "lane": lane,
            "repository": repository,
            "base": base,
            "risk_tier": None,
        }
        values = (tenant, oid, project, title, Jsonb(spec), lane, repository, base, rank, source)
        row = conn.execute(_INSERT, (*values, store.content_hash({"id": oid, **asked}))).fetchone()
        if row is None:  # never: the id was free under the item's lock and the project's
            raise RuntimeError(f"the finding entry {oid} of {item} was taken while filed")
        after = {
            "id": oid,
            **asked,
            "rank": rank,
            "state": "open",
            "drop_reason": None,
            "created_at": row[0].isoformat(),
            "updated_at": row[1].isoformat(),
        }
        store.record(
            conn,
            tenant,
            ACTOR,
            "backlog_entry",
            oid,
            action="create",
            transition="create",
            before=None,
            after=after,
            facts={"filed_from": {"item_id": item, "pull_request": url, "key": key}},
            channel="system",
        )
        return oid

    @staticmethod
    def _taken(conn: Any, tenant: str, oid: str) -> bool:
        """Whether a backlog entry or an item already has the id `oid`."""
        return (
            conn.execute(
                "SELECT 1 FROM sortyard.backlog_entry WHERE workspace_id = %s AND id = %s"
                " UNION ALL SELECT 1 FROM sortyard.item WHERE workspace_id = %s AND id = %s",
                (tenant, oid, tenant, oid),
            ).fetchone()
            is not None
        )


_FILED_FROM = (
    "SELECT doc->'facts'->'filed_from' FROM sortyard.event WHERE workspace_id = %s"
    " AND object_kind = 'backlog_entry' AND object_id = %s AND transition = 'create'"
    " AND doc->'actor' = %s ORDER BY 1 LIMIT 1"
)


def source_finding(connect: Connect, mask: Mask) -> Callable[[str, str], Mapping[str, Any] | None]:
    """What an item admitted from an entry the filer made reads of its finding from the source
    item: (tenant, item) to the finding (`item_id`, `key`, `kind`, `text` through the one
    redaction), or None for an item not admitted from such an entry. The source item and the
    key are the filer's own record of the entry's creation, which no caller of the API writes,
    never the entry's (editable) spec."""

    def lookup(tenant: str, item: str) -> Mapping[str, Any] | None:
        with connect() as conn:
            row = conn.execute(_FILED_FROM, (tenant, item, Jsonb(ACTOR))).fetchone()
            filed = _mapping(row[0] if row else None)
            source, key = filed.get("item_id"), filed.get("key")
            if not isinstance(source, str) or not isinstance(key, str):
                return None
            columns = ("sequence", "state", "from_state", "detail")
            stays = [
                dict(zip(columns, each, strict=True))
                for each in conn.execute(_STAYS, (tenant, source))
            ]
            spec_row = conn.execute(_spec_sql(conn), (tenant, source)).fetchone()
        _, repository, _, scope = spec_row if spec_row is not None else (None, "", None, None)
        for finding in open_findings(stays, scope, repository)[0]:
            if shown_key(finding, mask) == key:
                text = finding.get("text")
                return {
                    "item_id": source,
                    "key": key,
                    "kind": finding.get("kind") if isinstance(finding.get("kind"), str) else None,
                    "text": str(mask(text)) if isinstance(text, str) else None,
                }
        return None

    return lookup
