"""Postgres access for the API: the §3 tables (charts/sortyard/migrations/) and the writes every
mutation makes — one AuditLog entry and one ledger Event (spec/openapi.json: "Every mutation
writes an AuditLog entry and ledger Events").

Every row's ``doc`` is the object exactly as its §3 JSON Schema defines it; the other columns
are generated from it. State and config objects are keyed by id; definitions by (id, version),
the newest recorded version being the current one.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

Conn = psycopg.Connection[Any]
Doc = dict[str, Any]

#: The id pattern of common.schema.json#/$defs/id.
ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$"

#: A control character (C0, DEL, C1): never part of any identifier, so a value carrying one is a
#: malformed request (400), not a well-formed one the API cannot take (422).
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class ApiError(Exception):
    """A refusal, answered as an RFC 9457 problem (components/schemas/Problem)."""

    def __init__(
        self,
        status: int,
        title: str,
        detail: str = "",
        reason_code: str | None = None,
        extra: Doc | None = None,
    ) -> None:
        super().__init__(f"{status} {title}: {detail}")
        self.status = status
        self.title = title
        self.detail = detail
        self.reason_code = reason_code
        #: Extension members of the problem (RFC 9457 section 3.2), e.g. `reasons`.
        self.extra = extra or {}

    def problem(self) -> Doc:
        body: Doc = {
            **self.extra,
            "type": "about:blank",
            "title": self.title,
            "status": self.status,
        }
        if self.detail:
            body["detail"] = self.detail
        if self.reason_code:
            body["reason_code"] = self.reason_code
        return body


def bad_request(detail: str) -> ApiError:
    return ApiError(400, "Bad Request", detail, "malformed")


def forbidden(detail: str, reason_code: str = "out_of_scope") -> ApiError:
    return ApiError(403, "Forbidden", detail, reason_code)


def not_found(kind: str, oid: str) -> ApiError:
    return ApiError(404, "Not Found", f"no {kind} {oid!r} in this workspace", "not_found")


def conflict(detail: str, reason_code: str) -> ApiError:
    return ApiError(409, "Conflict", detail, reason_code)


def unprocessable(detail: str, reason_code: str = "invalid") -> ApiError:
    return ApiError(422, "Unprocessable Content", detail, reason_code)


def is_id(value: object) -> bool:
    """Whether `value` is an identifier: ID_PATTERN matched whole. The one place the API matches
    ID_PATTERN (`$` alone also matches before a trailing newline, so re.match would pass "x\\n")."""
    return isinstance(value, str) and re.fullmatch(ID_PATTERN, value) is not None


def check_id(value: object, detail: str) -> None:
    """Refuse `value` unless it is an identifier: a value carrying a control character (a
    trailing newline, say) is malformed, 400; any other value outside the pattern, 422."""
    if isinstance(value, str) and _CONTROL.search(value):
        raise bad_request(detail)
    if not is_id(value):
        raise unprocessable(detail)


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex}"


def content_hash(doc: Mapping[str, Any]) -> str:
    """sha256 over the canonical JSON of a document (its own content_hash excluded)."""
    body = {k: v for k, v in doc.items() if k != "content_hash"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(canonical.encode()).hexdigest()


# --- reads --------------------------------------------------------------------------------


def _table(name: str) -> sql.Composed:
    return sql.SQL("sortyard.{}").format(sql.Identifier(name))


def get(conn: Conn, table: str, workspace_id: str, oid: str, *, lock: bool = False) -> Doc | None:
    """The current document of a state/config object, optionally locked for update."""
    query = sql.SQL("SELECT doc FROM {} WHERE workspace_id = %s AND id = %s{}").format(
        _table(table), sql.SQL(" FOR UPDATE" if lock else "")
    )
    row = conn.execute(query, [workspace_id, oid]).fetchone()
    return None if row is None else dict(row[0])


def get_definition(
    conn: Conn, table: str, workspace_id: str, oid: str, version: str | None = None
) -> Doc | None:
    """A definition version; without ``version``, the newest recorded one (the current)."""
    if version is None:
        latest = sql.SQL(
            "SELECT doc FROM {} WHERE workspace_id = %s AND id = %s "
            "ORDER BY recorded_at DESC, version DESC LIMIT 1"
        ).format(_table(table))
        row = conn.execute(latest, [workspace_id, oid]).fetchone()
    else:
        exact = sql.SQL(
            "SELECT doc FROM {} WHERE workspace_id = %s AND id = %s AND version = %s"
        ).format(_table(table))
        row = conn.execute(exact, [workspace_id, oid, version]).fetchone()
    return None if row is None else dict(row[0])


@dataclass(frozen=True)
class Page:
    """Offset paging behind an opaque cursor."""

    offset: int
    limit: int

    @classmethod
    def parse(cls, query: Mapping[str, str]) -> Page:
        raw_limit = query.get("limit", "50")
        try:
            limit = int(raw_limit)
        except ValueError:
            raise bad_request(f"limit must be an integer, not {raw_limit!r}") from None
        if not 1 <= limit <= 500:
            raise bad_request("limit must be between 1 and 500")
        offset = 0
        if "cursor" in query:  # given empty (an operation that keeps blanks) is malformed
            try:
                decoded = base64.urlsafe_b64decode(query["cursor"].encode()).decode()
                kind, _, value = decoded.partition(":")
                if kind != "o":
                    raise ValueError(decoded)
                offset = int(value)
            except (ValueError, binascii.Error, UnicodeDecodeError):
                raise bad_request("cursor is not one this API issued") from None
        return cls(offset, limit)

    def cursor_after(self, returned: int, more: bool) -> str | None:
        if not more:
            return None
        return base64.urlsafe_b64encode(f"o:{self.offset + returned}".encode()).decode()


def page(
    conn: Conn,
    table: str,
    workspace_id: str,
    filters: Mapping[str, str | None],
    paging: Page,
    *,
    order: str = "id",
    latest_definitions: bool = False,
    extra: tuple[str, Sequence[Any]] | None = None,
) -> Doc:
    """One page of ``{"items": [...], "next_cursor": ...}``; ``filters`` match generated
    columns. ``latest_definitions`` keeps only the current version of each definition."""
    where: list[sql.Composable] = [sql.SQL("workspace_id = %s")]
    params: list[Any] = [workspace_id]
    for column, value in filters.items():
        if value is not None:
            where.append(sql.SQL("{} = %s").format(sql.Identifier(column)))
            params.append(value)
    if extra is not None:
        where.append(sql.SQL(extra[0]))
        params.extend(extra[1])
    source: sql.Composable = _table(table)
    if latest_definitions:
        # The current version of each definition of this workspace: the workspace is chosen
        # before the newest version is, so another workspace's versions of the same id never
        # hide this one's.
        source = sql.SQL(
            "(SELECT DISTINCT ON (id) * FROM {} WHERE workspace_id = %s"
            " ORDER BY id, recorded_at DESC, version DESC) AS t"
        ).format(_table(table))
        params.insert(0, workspace_id)
    query = sql.SQL("SELECT doc FROM {} WHERE {} ORDER BY {} LIMIT %s OFFSET %s").format(
        source, sql.SQL(" AND ").join(where), sql.SQL(order)
    )
    rows = conn.execute(query, [*params, paging.limit + 1, paging.offset]).fetchall()
    items = [dict(r[0]) for r in rows[: paging.limit]]
    return {
        "items": items,
        "next_cursor": paging.cursor_after(len(items), len(rows) > paging.limit),
    }


# --- writes -------------------------------------------------------------------------------


def insert(conn: Conn, table: str, doc: Doc) -> None:
    conn.execute(sql.SQL("INSERT INTO {} (doc) VALUES (%s)").format(_table(table)), [Jsonb(doc)])


def replace(conn: Conn, table: str, doc: Doc) -> None:
    conn.execute(
        sql.SQL("UPDATE {} SET doc = %s WHERE workspace_id = %s AND id = %s").format(_table(table)),
        [Jsonb(doc), doc["workspace_id"], doc["id"]],
    )


def delete(conn: Conn, table: str, workspace_id: str, oid: str) -> None:
    conn.execute(
        sql.SQL("DELETE FROM {} WHERE workspace_id = %s AND id = %s").format(_table(table)),
        [workspace_id, oid],
    )


def exists(conn: Conn, table: str, workspace_id: str, oid: str) -> bool:
    query = sql.SQL("SELECT 1 FROM {} WHERE workspace_id = %s AND id = %s LIMIT 1")
    return conn.execute(query.format(_table(table)), [workspace_id, oid]).fetchone() is not None


#: The reserved principal a pre-run machine action (a service account, a sensor, grooming,
#: housekeeping, the system itself) is on behalf of (SY-DEC-028 (4).2): one per workspace, the
#: entry's own workspace naming which.
SYSTEM_PRINCIPAL: Doc = {"kind": "system", "id": "system"}
#: The reserved principal a filer token from before build entry 6 was renewed for (it named no
#: human, and the party is never left empty). Since the session cutover (build entry 8) a human
#: token that names no one is refused, so only such renewed tokens still act for it.
LEGACY_OPERATOR: Doc = {"kind": "legacy_operator", "id": "legacy_operator"}


class EmptyParty(ApiError):
    """An audit or ledger write without both parties: refused before anything is written."""

    def __init__(self, detail: str) -> None:
        super().__init__(500, "Internal Server Error", detail, "empty_party")


@dataclass(frozen=True)
class Parties:
    """Who acted (``actor``: the acting identity, or the principal itself acting directly) and
    for whom (``on_behalf_of``: the accountable human principal, the workspace's system
    principal for a machine action, or the legacy operator for an operator token)."""

    actor: Doc
    on_behalf_of: Doc
    acting_identity_id: str | None = None
    #: The stage run a service account's action was taken on (SY-DEC-028 (4).1); None when no
    #: run applies, and then the field is left out.
    run_id: str | None = None

    def fields(self) -> Doc:
        both: Doc = {
            "actor": self.actor,
            "on_behalf_of": self.on_behalf_of,
            "acting_identity_id": self.acting_identity_id,
        }
        return both if self.run_id is None else {**both, "run_id": self.run_id}


def _filled(party: Any) -> bool:
    return (
        isinstance(party, Mapping)
        and isinstance(party.get("kind"), str)
        and bool(party.get("kind"))
        and isinstance(party.get("id"), str)
        and bool(party.get("id"))
    )


def parties(
    conn: Conn,
    workspace_id: str,
    actor: Doc,
    on_behalf_of: Doc | None = None,
    acting_identity_id: str | None = None,
    run_id: str | None = None,
) -> Parties:
    """Both parties of a write by ``actor``; refused (`EmptyParty`) if either is empty.

    ``on_behalf_of`` is derived when not given: an acting identity's principal, as stored; a
    human principal (a signed-in session) itself; an operator token's `LEGACY_OPERATOR`; and
    for an agent, a sensor or the system, the workspace's `SYSTEM_PRINCIPAL`."""
    if not _filled(actor):
        raise EmptyParty(f"an audit write names no actor: {actor!r}")
    if actor["kind"] == "identity":
        acting_identity_id = actor["id"]
    if on_behalf_of is None:
        on_behalf_of = _on_behalf_of(conn, workspace_id, actor)
    if not _filled(on_behalf_of):
        raise EmptyParty(f"an audit write by {actor!r} names no principal it acts for")
    return Parties(dict(actor), dict(on_behalf_of), acting_identity_id, run_id)


#: The authenticated caller of the request being answered: its actor, the principal it is on
#: behalf of, and whether it authenticated with a break-glass operator token (SY-DEC-028 (4).3),
#: read from how it authenticated (its token type), never inferred from its id.
_CALLER: ContextVar[tuple[Doc, Doc, bool] | None] = ContextVar("sortyard_caller", default=None)


@contextmanager
def caller(actor: Doc, on_behalf_of: Doc, break_glass: bool = False) -> Iterator[None]:
    """Within this block, a write by ``actor`` (the request's authenticated caller) is on
    behalf of ``on_behalf_of``, as the caller's credential established it; ``break_glass`` flags
    every AuditLog entry and ledger Event of the action when the caller is a break-glass operator
    token (SY-DEC-028 (4).3)."""
    token = _CALLER.set((dict(actor), dict(on_behalf_of), break_glass))
    try:
        yield
    finally:
        _CALLER.reset(token)


def _break_glass(actor: Doc) -> bool:
    """Whether the action ``actor`` is taking is through a break-glass operator token: true only
    when the request's authenticated caller is that actor and authenticated break-glass."""
    known = _CALLER.get()
    return known is not None and known[0] == actor and known[2]


def _on_behalf_of(conn: Conn, workspace_id: str, actor: Doc) -> Doc:
    kind, oid = actor["kind"], actor["id"]
    known = _CALLER.get()
    if known is not None and known[0] == actor:
        return dict(known[1])
    if kind == "identity":
        row = conn.execute(
            "SELECT principal_id FROM sortyard.acting_identity WHERE workspace_id = %s AND id = %s",
            [workspace_id, oid],
        ).fetchone()
        return {"kind": "principal", "id": "" if row is None else row[0]}
    if kind == "operator":
        # Outside a request (sign-in, invites: `sortyard.principals`), an operator actor is a
        # person of this workspace; any other operator id is a legacy operator account.
        row = conn.execute(
            "SELECT p.kind FROM sortyard.principal AS p JOIN sortyard.workspace_member AS m"
            " ON m.principal_id = p.id WHERE m.workspace_id = %s AND p.id = %s",
            [workspace_id, oid],
        ).fetchone()
        if row is not None and row[0] == "human":
            return {"kind": "principal", "id": oid}
        return dict(LEGACY_OPERATOR)
    return dict(SYSTEM_PRINCIPAL)


#: Who files the review findings a merged item left open in its project's backlog
#: (sortyard.services.findings_filed), on its AuditLog entries and ledger Events: no caller of
#: the API writes as it, so its Events prove what was filed.
FINDING_FILER = {"kind": "system", "id": "review-findings-filer"}
#: The ledger Event that records an item's findings filed, naming the `entries` made (its
#: object: this kind, the item's id).
FINDINGS_MARK, FINDINGS_FILED = "item_findings", "findings-filed"

#: The fields of a filed finding its reviewer wrote (runner doctrine R7): its text, key and
#: anchor, and the text already sent to a fix of one a later review raised again.
FINDING_TEXT = ("text", "key", "repository", "file", "earlier_text")

# The references the filer recorded for the entries it made: those of the ids given, and those
# of the source item given.
_FILED_FROM = (
    "SELECT e.object_id, e.doc->'facts'->'filed_from' FROM sortyard.event AS e"
    " WHERE e.workspace_id = %(ws)s AND e.object_kind = 'backlog_entry'"
    "   AND e.transition = 'create' AND e.doc->'actor' = %(filer)s"
    "   AND e.object_id IN (SELECT unnest(%(ids)s::text[])"
    "     UNION SELECT jsonb_array_elements_text(CASE jsonb_typeof(m.doc->'facts'->'entries')"
    "         WHEN 'array' THEN m.doc->'facts'->'entries' ELSE '[]' END)"
    "       FROM sortyard.event AS m WHERE m.workspace_id = %(ws)s"
    f"        AND m.object_kind = '{FINDINGS_MARK}' AND m.object_id = %(source)s"
    f"        AND m.transition = '{FINDINGS_FILED}' AND m.doc->'actor' = %(filer)s)"
)
# Whether the entry reserved the id as the item it is admitted as (`admission.fresh_id`).
_RESERVED_BY = (
    "SELECT 1 FROM sortyard.event WHERE workspace_id = %s AND object_kind = 'backlog_entry'"
    " AND object_id = %s AND transition = 'reserve' AND doc->'facts'->>'item_id' = %s"
)


def _place(finding: Mapping[str, Any]) -> tuple[Any, Any, Any]:
    """Where a filed finding is in its source item's findings: what identifies its reference."""
    return (finding.get("review_run"), finding.get("recorded"), finding.get("index"))


def finding_references(
    finding: Mapping[str, Any], places: Sequence[tuple[Any, Any, Any]] | None = None
) -> Doc:
    """A filed entry's `finding` data without what a reviewer wrote (`FINDING_TEXT`) of each
    finding in it: all of them, or those at `places` only. Everything else is as it was given."""

    def reference(each: Any) -> Any:
        if not isinstance(each, Mapping) or (places is not None and _place(each) not in places):
            return each
        return {key: value for key, value in each.items() if key not in FINDING_TEXT}

    # An entry filed one per finding (before they were grouped) is its own reference.
    made = dict(reference(finding) if "review_run" in finding else finding)
    if isinstance(made.get("findings"), list):
        made["findings"] = [reference(each) for each in made["findings"]]
    return made


def without_filed_text(conn: Conn, workspace_id: str, kind: str, oid: str, spec: Any) -> Any:
    """`spec`, of the object a record is about, with the review findings the filer filed as
    references only: the AuditLog and the ledger are append-only and read across the workspace,
    so a reviewer's text stays out of them (runner doctrine R7). Only a backlog entry's or an
    item's `spec.finding` can hold one, and only what the filer's own Events prove is taken out:
    every finding of an entry it made (and of the item admitted from it), and in any other spec
    those that are references it filed (an entry a person split or copied). Whatever else is
    named `finding`, there or anywhere, is recorded as it is."""
    finding = spec.get("finding") if isinstance(spec, Mapping) else None
    if kind not in ("backlog_entry", "item") or not isinstance(finding, Mapping | list):
        return spec
    ids = [oid]
    fresh = re.fullmatch(r"(.+)-v\d+", oid) if kind == "item" else None
    if fresh and conn.execute(_RESERVED_BY, [workspace_id, fresh[1], oid]).fetchone():
        ids.append(fresh[1])
    source = finding.get("item_id") if isinstance(finding, Mapping) else None
    asked = {
        "ws": workspace_id,
        "filer": Jsonb(FINDING_FILER),
        "ids": ids,
        "source": source if isinstance(source, str) else None,
    }
    filed = conn.execute(_FILED_FROM, asked).fetchall()
    if not filed:
        return spec
    places: list[tuple[Any, Any, Any]] | None = None  # all: the object is the filer's own
    if not any(entry in ids for entry, _ in filed):
        froms = [found for _, found in filed if isinstance(found, Mapping)]
        listed = [each for found in froms for each in (found.get("findings") or [found])]
        places = [_place(each) for each in listed if isinstance(each, Mapping)]
    if isinstance(finding, list):  # a filed entry's, as a person rewrote it
        return {**spec, "finding": finding_references({"findings": finding}, places)["findings"]}
    return {**spec, "finding": finding_references(finding, places)}


def _recorded(
    conn: Conn, workspace_id: str, kind: str, oid: str, holder: Any, keys: Sequence[str]
) -> Any:
    """`holder`, a mapping about to be recorded, with the spec under each of `keys` that it has
    as a record may hold it (`without_filed_text`). Anything else is as it was."""
    if not isinstance(holder, Mapping):
        return holder
    specs = {
        key: without_filed_text(conn, workspace_id, kind, oid, holder[key])
        for key in keys
        if key in holder
    }
    return {**holder, **specs}


def append_event(
    conn: Conn,
    workspace_id: str,
    actor: Doc,
    kind: str,
    oid: str,
    transition: str,
    *,
    before: str | None = None,
    after: str | None = None,
    facts: Doc | None = None,
    refs: Sequence[str] = (),
    on_behalf_of: Doc | None = None,
    acting_identity_id: str | None = None,
    run_id: str | None = None,
) -> Doc:
    """Append one ledger Event; returns it with its assigned ``seq``. It carries both parties
    (`parties`), and is refused, unwritten, without them."""
    both = parties(conn, workspace_id, actor, on_behalf_of, acting_identity_id, run_id)
    all_facts = dict(facts or {})
    # An amendment's Event names the item's spec before and after it, under `changed`.
    changed = all_facts.get("changed")
    if kind == "item" and isinstance(changed, Mapping) and "spec" in changed:
        spec = _recorded(conn, workspace_id, kind, oid, changed["spec"], ("from", "to"))
        all_facts["changed"] = {**changed, "spec": spec}
    if _break_glass(actor):
        all_facts["break_glass"] = True
    event: Doc = {
        "id": new_id("evt"),
        "workspace_id": workspace_id,
        "ts": now(),
        **both.fields(),
        "object": {"kind": kind, "id": oid},
        "transition": {"name": transition, "from": before, "to": after},
        "facts": all_facts,
        "refs": list(refs),
    }
    row = conn.execute("SELECT sortyard.append_event(%s)", [Jsonb(event)]).fetchone()
    assert row is not None
    return {**event, "seq": int(row[0])}


def audit(
    conn: Conn,
    workspace_id: str,
    actor: Doc,
    action: str,
    kind: str,
    oid: str,
    before: Doc | None,
    after: Doc | None,
    reason: str | None = None,
    channel: str = "api",
    *,
    on_behalf_of: Doc | None = None,
    acting_identity_id: str | None = None,
    run_id: str | None = None,
) -> Doc:
    """Write one AuditLog entry. It carries both parties (`parties`): with either empty it is
    refused and nothing is written. ``run_id`` names the stage run a service account acted on
    (SY-DEC-028 (4).1)."""
    both = parties(conn, workspace_id, actor, on_behalf_of, acting_identity_id, run_id)
    entry: Doc = {
        "id": new_id("audit"),
        "workspace_id": workspace_id,
        "ts": now(),
        **both.fields(),
        "channel": channel,
        "action": action,
        "object": {"kind": kind, "id": oid},
        # References only for a filed review finding (R7), whichever write this snapshot is of.
        "before": _recorded(conn, workspace_id, kind, oid, before, ("spec",)),
        "after": _recorded(conn, workspace_id, kind, oid, after, ("spec",)),
    }
    if _break_glass(actor):
        entry["break_glass"] = True
    if reason:
        entry["reason"] = reason
    insert(conn, "audit_log", entry)
    return entry


def record(
    conn: Conn,
    workspace_id: str,
    actor: Doc,
    kind: str,
    oid: str,
    *,
    action: str,
    transition: str,
    before: Doc | None,
    after: Doc | None,
    reason: str | None = None,
    facts: Doc | None = None,
    refs: Sequence[str] = (),
    channel: str = "api",
    on_behalf_of: Doc | None = None,
    acting_identity_id: str | None = None,
    run_id: str | None = None,
) -> Doc:
    """A mutation's paper trail: the AuditLog entry and the ledger Event, both with the same
    two parties (and the stage run a service account acted on, ``run_id``). Returns the
    Event."""
    both = parties(conn, workspace_id, actor, on_behalf_of, acting_identity_id, run_id)
    entry = audit(
        conn,
        workspace_id,
        actor,
        action,
        kind,
        oid,
        before,
        after,
        reason,
        channel,
        on_behalf_of=both.on_behalf_of,
        acting_identity_id=both.acting_identity_id,
        run_id=both.run_id,
    )
    return append_event(
        conn,
        workspace_id,
        actor,
        kind,
        oid,
        transition,
        before=_state(before),
        after=_state(after),
        facts=facts,
        refs=[f"audit-log:{entry['id']}", *refs],
        on_behalf_of=both.on_behalf_of,
        acting_identity_id=both.acting_identity_id,
        run_id=both.run_id,
    )


def audit_read(conn: Conn, workspace_id: str, actor: Doc, kind: str, oid: str) -> Doc:
    """A read of a protected resource: one AuditLog entry, action ``read``, naming the resource
    and both parties, and none of its content; and, in the same transaction, one ledger Event on
    a read stream of its own (object kind ``protected_read``, id ``<kind>:<id>``), never on the
    resource's own history, so no reader of an item (which selects object_kind = 'item') sees
    it. The Event refers to the entry and carries its parties, and no content either."""
    entry = audit(conn, workspace_id, actor, "read", kind, oid, None, None)
    append_event(
        conn,
        workspace_id,
        actor,
        PROTECTED_READ,
        f"{kind}:{oid}",
        "read",
        facts={"resource": {"kind": kind, "id": oid}},
        refs=[f"audit-log:{entry['id']}"],
        on_behalf_of=entry["on_behalf_of"],
        acting_identity_id=entry.get("acting_identity_id"),
        run_id=entry.get("run_id"),
    )
    return entry


#: The object kind of the read stream: one ledger Event per answered protected read.
PROTECTED_READ = "protected_read"


def _state(doc: Doc | None) -> str | None:
    if doc is None:
        return None
    state = doc.get("state")
    return state if isinstance(state, str) else None


def last_transition_from(conn: Conn, kind: str, oid: str, transition: str) -> str | None:
    """The ``from`` state of the object's latest ``transition`` event in the ledger."""
    row = conn.execute(
        "SELECT doc -> 'transition' ->> 'from' FROM sortyard.event "
        "WHERE object_kind = %s AND object_id = %s AND transition = %s "
        "ORDER BY seq DESC LIMIT 1",
        [kind, oid, transition],
    ).fetchone()
    return None if row is None else row[0]
