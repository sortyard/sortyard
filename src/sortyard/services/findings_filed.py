"""Review findings an item merged with open are filed in the backlog (sy-review-findings-filed).

Under the I118 rule an item merges with findings still open: an earlier finding the review of
the fix's diff re-raised (rule fix-diff-review, sortyard#261: its `fix_diff` record's
`unanswered`, places in the findings sent to the item's fix), and findings a review noticed
outside the item's scope (plan item X1: a review's `noticed`, a verify report's `outside`). They
were only recorded on the item, so nobody picked them up. Now a loop beside the observer files
each one as an open entry of the item's project's backlog, linked to the item and its pull
request: lane, repository and base the item's, so it can be admitted as it is; the default rank
(the bottom); the source `finding:<item-id>:<finding key>`.

Filing is idempotent on (item, finding): an entry's id is derived from them (`entry_id`) and
written with an insert that does nothing on conflict, so a second pass, a restart or two kernels
at once never make a second entry. A finding recorded both ways (re-raised and noticed) is one
finding, by its key. A pass that cannot write (the database away, an insert refused) files
nothing for that item and leaves it to the next pass: an item is done once an entry filed from
it exists, and the pass writes all of an item's entries in one transaction. Each entry's
creation is recorded as the API's is (an AuditLog entry and a `create` ledger Event).

The pass is the kernel service's, beside `sortyard.lane.withdrawn`; it is not a counted kernel
package (SY-DEC-010): it reads the records the kernel keeps and writes the backlog of the API.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import Any

from psycopg.types.json import Jsonb

from sortyard.api import store
from sortyard.kernel.admission import ref_safe

log = logging.getLogger(__name__)

#: Who files the entries, on their AuditLog entries and ledger Events.
ACTOR = {"kind": "system", "id": "review-findings-filer"}
#: The step between ranks: a filed entry goes to the bottom, as one the API creates.
RANK_STEP = 1024.0
TITLE_LIMIT = 200

Connect = Callable[[], Any]
#: The one redaction (sortyard.redaction.masked), handed in by the service.
Mask = Callable[[Any], Any]

# A stay that holds a finding left open: a fix-diff record with an unanswered place, findings
# noticed outside the scope, or a verify report's findings outside it.
_OPEN = (
    "(r.detail @? 'strict $.fix_diff.unanswered[0]' OR r.detail @? 'strict $.noticed[0]'"
    " OR r.detail @? 'strict $.outside[0]')"
)
# The merged items with a finding left open and no entry filed from them yet, oldest first. No
# limit: once filed an item is no longer one, so what is left is what failed or is new.
_TO_FILE = (
    "SELECT i.workspace_id, i.id, i.project_id"
    " FROM sortyard.item AS i"
    " WHERE i.state = 'merged'"
    "   AND EXISTS (SELECT 1 FROM sortyard.item_run AS r"
    "     WHERE (r.workspace_id, r.item_id) = (i.workspace_id, i.id) AND " + _OPEN + ")"
    "   AND NOT EXISTS (SELECT 1 FROM sortyard.backlog_entry AS b"
    "     WHERE b.workspace_id = i.workspace_id AND b.spec->'finding'->>'item_id' = i.id)"
    " ORDER BY i.entered_at, i.id"
)
_STAYS = (
    "SELECT state, from_state, detail FROM sortyard.item_run"
    " WHERE (workspace_id, item_id) = (%s, %s) ORDER BY sequence"
)
_SPEC = (
    "SELECT lane, repository, base FROM sortyard.item_spec WHERE (workspace_id, item_id) = (%s, %s)"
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


def open_findings(stays: Iterable[Mapping[str, Any]]) -> tuple[list[Mapping[str, Any]], int | None]:
    """The findings an item's stays (in order) recorded as left open, one per key, in the
    order first recorded, each with how it was recorded (`unanswered` or `noticed`); and the
    item's pull request number, the last one its stays name."""
    handed: list[Mapping[str, Any]] = []  # the findings sent to the item's latest fix
    found: dict[str, dict[str, Any]] = {}
    pull: int | None = None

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
        record = _mapping(detail.get("fix_diff"))
        for place in record.get("unanswered") or []:
            if type(place) is int and 0 <= place < len(handed):
                add(handed[place], "unanswered")
        for finding in [*_findings(detail.get("noticed")), *_findings(detail.get("outside"))]:
            add(finding, "noticed")
    return list(found.values()), pull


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
                rows = conn.execute(_TO_FILE).fetchall()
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
            columns = ("state", "from_state", "detail")
            stays = [
                dict(zip(columns, row, strict=True)) for row in conn.execute(_STAYS, (tenant, item))
            ]
            findings, number = open_findings(stays)
            spec_row = conn.execute(_SPEC, (tenant, item)).fetchone()
            if not findings or spec_row is None:
                return 0
            lane, repository, base = spec_row
            url = pull_url(self._web, repository, number)
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))", (f"backlog:{tenant}:{project}",)
            )
            (bottom,) = conn.execute(
                "SELECT max(rank) FROM sortyard.backlog_entry"
                " WHERE workspace_id = %s AND project_id = %s AND state = 'open'",
                (tenant, project),
            ).fetchone()
            rank = (bottom or 0.0) + RANK_STEP
            filed = 0
            for finding in findings:
                if self._insert(
                    conn, tenant, item, project, finding, url, rank, (lane, repository, base)
                ):
                    filed += 1
                    rank += RANK_STEP
            return filed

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
    ) -> bool:
        oid = entry_id(item, finding)
        taken = conn.execute(
            "SELECT 1 FROM sortyard.item WHERE workspace_id = %s AND id = %s", (tenant, oid)
        ).fetchone()
        if taken is not None:  # never: the id is derived; an item of it would refuse admission
            log.warning("the finding entry %s of %s not filed: an item has its id", oid, item)
            return False
        lane, repository, base = where
        key = str(self._mask(_key(finding)))
        text = str(self._mask(str(finding.get("text") or key)))
        kind = finding.get("kind") if isinstance(finding.get("kind"), str) else None
        anchor = self._mask(anchor_of(finding))
        said = f"; anchored at {anchor}" if anchor else ""
        outcome = (
            f"A review finding item {item} merged with open"
            f" ({finding['recorded']}; pull request {url or 'unknown'}) is answered:"
            f" {text}\n\nKind: {kind or 'none'}{said}."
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
                "text": text,
                "kind": kind,
                "anchor": anchor,
                "recorded": finding["recorded"],
            },
        }
        first = text.splitlines()[0] if text.strip() else key
        title = f"Review finding of {item}: {first}"[:TITLE_LIMIT]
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
        if row is None:  # filed already, by another pass
            return False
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
            facts={"filed_from": {"item_id": item, "pull_request": url}},
            channel="system",
        )
        return True
