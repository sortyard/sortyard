"""Review findings an item merged with open are filed in the backlog (sy-review-findings-filed).

Under the I118 rule an item merges with findings still open: an earlier finding the review of
the fix's diff re-raised (rule fix-diff-review, sortyard#261: its `fix_diff` record's
`unanswered`, places in the findings sent to the item's fix), and findings a review noticed
outside the item's scope (plan item X1: a review's `noticed`, a verify report's `outside`). They
were only recorded on the item, so nobody picked them up. Now a loop beside the observer files
each one as an open entry of the item's project's backlog, linked to the item and its pull
request: lane, repository and base the item's, so it can be admitted as it is; the default rank
(the bottom); the source `finding:<item-id>:<finding key>`.

Filing is idempotent on (item, review run, index): an item is done once the filer's own ledger
Event (`findings-filed` of kind `item_findings` and the item's id, by `ACTOR`) is recorded, in
the same transaction as every entry filed from it, under a lock of the item, so a second pass, a
restart or two kernels at once never make a second entry. Nothing a caller of the API can write
marks an item done. A finding recorded both ways (re-raised and noticed) is one finding; one the
review of a later fix's diff answered is not open. A pass that cannot write files nothing for
that item and leaves it to the next pass. Each entry's creation is recorded as the API's is (an
AuditLog entry and a `create` ledger Event).

An entry holds NO text the reviewer wrote (lead decision 12-08 12:42 PM ET, after the review of
sy-review-findings-filed-2): no key, no file anchor, no title or outcome built from them. It
holds only references: the source item, the review run (the reviewing stay's sequence), the
finding's index in that review's `findings` or `noticed` (as GET /items/{id}/findings lists
them), its kind as that path serves it (a blocking kind or none), and the item's pull request;
its title and outcome are fixed text built from those. An item admitted from such an entry reads
the finding through the source item's redacted findings path, in the same project only
(`source_finding`), and its worker gets it in the brief's findings-as-data section.

The pass is the kernel service's, beside `sortyard.lane.withdrawn`; it is not a counted kernel
package (SY-DEC-010): it reads the records the kernel keeps and writes the backlog of the API.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from sortyard.api import handlers, store
from sortyard.kernel import scope as scopes
from sortyard.kernel import store as kstore
from sortyard.kernel.admission import ref_safe

BLOCKING = handlers.BLOCKING

log = logging.getLogger(__name__)

#: Who files the entries, on their AuditLog entries and ledger Events.
ACTOR = handlers.FINDING_FILER
#: The ledger Event that records an item's findings filed (its object: this kind, the item's id,
#: so the item's own history is untouched): the only proof an item is done.
MARK, FILED = "item_findings", "findings-filed"
#: The step between ranks: a filed entry goes to the bottom, as one the API creates.
RANK_STEP = 1024.0
TITLE_LIMIT = 200

Connect = Callable[[], Any]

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
    """What makes two records of a finding one (its key, else its text): compared, never kept."""
    key = finding.get("key")
    return str(key) if key is not None and str(key).strip() else str(finding.get("text") or "")


def _sequence(stay: Mapping[str, Any] | None) -> int | None:
    value = None if stay is None else stay.get("sequence")
    return value if type(value) is int else None


def _noticed_before(report: Mapping[str, Any]) -> int:
    """How many of a review round's `noticed` (as GET /items/{id}/findings lists them) come
    before the outcome's own: a verify report's in-scope notes."""
    return len(_findings(report.get("noticed"))) if "fixed" in report else 0


def open_findings(
    stays: Iterable[Mapping[str, Any]], scope: Any = None, repository: str = ""
) -> tuple[list[Mapping[str, Any]], int | None]:
    """The findings an item's stays (in order) recorded as left open, one per key, in the
    order first recorded, each with how it was recorded (`recorded`: `unanswered`, a place in
    the review round's `findings`, or `noticed`, one in its `noticed`), the review round's run
    (`run`: the reviewing stay's sequence, as GET /items/{id}/findings gives a round's) and its
    `index` there; and the item's pull request number, the last one its stays name.

    A held review of a fix's diff a person's closing answer named (`closed.held`: waived,
    deferred, accepted) left nothing open: the item records what it held as closed. The
    `noticed` of a review of a fix's diff holds its new in-scope notes too (rule
    fix-diff-review): only those anchored outside the item's `scope` are filed."""
    stays = list(stays)
    handed: list[Mapping[str, Any]] = []  # the findings sent to the item's latest fix
    handed_run: int | None = None  # the review round that sent them
    found: dict[str, dict[str, Any]] = {}
    pull: int | None = None
    area = scopes.of(scope, repository)
    closed = {
        held
        for stay in stays
        if type(held := _mapping(_mapping(stay.get("detail")).get("closed")).get("held")) is int
    }

    def add(finding: Mapping[str, Any], how: str, run: int | None, index: int) -> None:
        key = _key(finding)
        if key and key not in found:
            found[key] = {**finding, "recorded": how, "run": run, "index": index}
        elif key:  # recorded again: what the first record left out (a kind) is added
            found[key] = {**finding, **found[key]}

    for n, stay in enumerate(stays):
        detail = _mapping(stay.get("detail"))
        before = stays[n - 1] if n else None
        after = stays[n + 1] if n + 1 < len(stays) else None
        review = before if before is not None and before.get("state") == "reviewing" else None
        if type(detail.get("pull")) is int:
            pull = detail["pull"]
        if stay.get("state") == "fixing" and stay.get("from_state") == "reviewing":
            handed = _findings(detail.get("findings"))
            handed_run = _sequence(review) if review is not None else _sequence(stay)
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
                add(handed[place], "unanswered", handed_run, place)
        # A verify report keeps its in-scope notes as `noticed` and what is outside the scope
        # as `outside`: only the latter is filed. A full review's `noticed` is outside it. Its
        # place is the one GET /items/{id}/findings gives it in the round's `noticed`.
        verify = any(k in detail for k in ("fixed", "new", "outside"))
        if verify and stay.get("state") == "reviewing":  # the round's own report
            run = _sequence(stay)
            offset = _noticed_before(detail)
            offset += len(_findings(_mapping(_mapping(after).get("detail")).get("noticed")))
        else:
            run = _sequence(review) if review is not None else _sequence(stay)
            offset = _noticed_before(_mapping(review.get("detail"))) if review else 0
        for i, finding in enumerate(_findings(detail.get("outside" if verify else "noticed"))):
            if record and scopes.inside(area, repository, finding):
                continue  # a fix-diff review's new in-scope note: not outside the scope
            add(finding, "noticed", run, offset + i)
    return list(found.values()), pull


def kind_of(finding: Mapping[str, Any]) -> str | None:
    """A finding's kind as the findings path serves it: a blocking kind, or none."""
    kind = finding.get("kind")
    return kind if kind in BLOCKING else None


def entry_id(item: str, finding: Mapping[str, Any]) -> str:
    """The backlog entry id of (item, review run, place): the same for the same, always."""
    place = f"{item}\0{finding.get('run')}\0{finding.get('recorded')}\0{finding.get('index')}"
    digest = hashlib.sha256(place.encode()).hexdigest()[:16]
    candidate = f"{item[:150].rstrip('.')}-finding-{digest}"
    return candidate if ref_safe(candidate) else f"finding-{digest}"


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

    def __init__(self, connect: Connect, web: str = "https://github.com") -> None:
        self._connect, self._web = connect, web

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
        # References only (lead decision 12-08 on backlog-exposes-reviewer-secrets): no key,
        # anchor or text the reviewer wrote, which can hold a credential of any shape. The
        # finding stays on the source item, read through its redacted findings.
        ref = {
            "item_id": item,
            "review_run": finding["run"],
            "recorded": finding["recorded"],
            "index": finding["index"],
            "kind": kind_of(finding),
            "pull_request": url,
        }
        outcome = (
            f"Review finding {ref['index']} ({ref['recorded']}) of review run"
            f" {ref['review_run']} of item {item}, which merged with it open (pull request"
            f" {url or 'unknown'}; kind {ref['kind'] or 'none'}), is answered. The finding is"
            f" the source item's: GET /items/{item}/findings."
        )
        spec = {
            "outcome": outcome,
            "acceptance": [
                {
                    "name": f"review finding {ref['index']} of item {item} no longer holds",
                    "test": "named when groomed",
                }
            ],
            "finding": ref,
        }
        title = f"Review finding {ref['index']} of item {item} (run {ref['review_run']})"
        title = title[:TITLE_LIMIT]
        source = f"finding:{item}:{ref['review_run']}:{ref['recorded']}:{ref['index']}"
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
            facts={"filed_from": {**ref, "project_id": project}},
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
    " AND doc->'actor' = %s ORDER BY seq LIMIT 1"
)
_PROJECT = "SELECT project_id FROM sortyard.item WHERE workspace_id = %s AND id = %s"


def filed_from(conn: Any, tenant: str, entry: str) -> Mapping[str, Any] | None:
    """The references the filer recorded when it made entry `entry` (its own `create` Event,
    which no caller of the API writes), or None for an entry it did not make."""
    row = conn.execute(_FILED_FROM, (tenant, entry, Jsonb(ACTOR))).fetchone()
    found = _mapping(row[0] if row else None)
    return found if isinstance(found.get("item_id"), str) else None


def source_finding(connect: Connect) -> Callable[[str, str], Mapping[str, Any] | None]:
    """What an item admitted from an entry the filer made reads of its finding: (tenant, item)
    to the filer's references and the finding as the source item's redacted findings path
    (GET /items/{id}/findings) serves it, or None for an item not admitted from such an entry
    or one in another project than its source item."""

    def lookup(tenant: str, item: str) -> Mapping[str, Any] | None:
        with connect() as conn:
            ref = filed_from(conn, tenant, item)
            if ref is None:
                return None
            source = ref["item_id"]
            mine = conn.execute(_PROJECT, (tenant, item)).fetchone()
            theirs = conn.execute(_PROJECT, (tenant, source)).fetchone()
            if mine is None or theirs is None or mine[0] != theirs[0]:
                return None  # the same project only
            with conn.cursor(row_factory=dict_row) as cursor:
                rows = cursor.execute(handlers.FINDING_RUNS, (tenant, source)).fetchall()
        rounds = handlers.finding_rounds(
            [{**row, "detail": handlers.redacted(row["detail"])} for row in rows]
        )
        listed = "findings" if ref.get("recorded") == "unanswered" else "noticed"
        served = None
        for each in rounds:
            if each.get("sequence") == ref.get("review_run") and each.get("kind") != "fix":
                places = each.get(listed) or []
                index = ref.get("index")
                if type(index) is int and 0 <= index < len(places):  # its place in the list
                    served = {"round": each.get("round"), "list": listed, **places[index]}
        keys = ("item_id", "review_run", "recorded", "index", "kind", "pull_request")
        return {**{k: ref.get(k) for k in keys}, "served": served}

    return lookup
