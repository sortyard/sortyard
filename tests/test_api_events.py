"""Acceptance (sy-notify-answer-api-v2): the Event Ledger read through the API service over HTTP,
on Postgres — listEvents and streamEvents (SY-DEC-042 (5).2).

- CASE 1: listEvents answers the workspace's Events in ascending seq, each valid against
  event.schema.json; a page of two carries a next_cursor that yields the following Events and
  no repeats.
- CASE 2: after_seq, object_kind with object_id, and transition filter; another workspace's
  Events never appear.
- CASE 3: streamEvents with Last-Event-ID sends every Event above it as frames (id: seq, data:
  the Event), then a transition recorded afterwards on the same open stream; a reconnection
  with the last id received sends nothing twice and misses nothing.
- CASE 4: Last-Event-ID wins over after_seq; with neither the stream sends only Events
  committed after it opened; an idle stream sends a keep-alive comment within the interval.
- CASE 5: notifier and conductor tokens read both routes; a filer token, a build-worker token
  and a project-confined member are refused (403, role or project_scope).
"""

from __future__ import annotations

import functools
import http.client
import itertools
import json
import pathlib
import queue
import socket
import threading
import time
from collections.abc import Iterator
from typing import Any

import jsonschema  # type: ignore[import-untyped]
import psycopg
import pytest
from referencing import Registry
from referencing.jsonschema import DRAFT202012

from sortyard.api import auth, events, permissions, store
from sortyard.console import views
from sortyard.kernel.ledger import Ledger
from sortyard.secrets import slots
from sortyard.services import api as api_service
from tests.api_harness import (
    ITEM,
    OTHER_WS,
    WS,
    Api,
    role_binding,
    running_api,
)
from tests.kernel_db import enter
from tests.pg import requires_postgres

pytestmark = requires_postgres

ROOT = pathlib.Path(__file__).resolve().parent.parent
SPEC = ROOT / "spec"
EVENTS = f"/v1/workspaces/{WS}/events"
STREAM = f"{EVENTS}/stream"


def _registry() -> Registry[Any]:
    docs = [json.loads(p.read_text()) for p in sorted(SPEC.glob("*.schema.json"))]
    return Registry().with_resources((doc["$id"], DRAFT202012.create_resource(doc)) for doc in docs)


EVENT_SCHEMA = jsonschema.Draft202012Validator(
    {"$ref": "https://sortyard.ai/spec/event.schema.json"}, registry=_registry()
)


@pytest.fixture(scope="module")
def api() -> Iterator[Api]:
    for handle in running_api():
        connect = functools.partial(psycopg.connect, handle.conninfo)
        ledger = Ledger(connect)
        # Item Events in both workspaces; the other workspace's must never be served.
        ledger.create_item(tenant=WS, item="item-2", project="proj-a", title="Another")
        ledger.create_item(tenant=OTHER_WS, item="item-b", project="proj-x", title="Elsewhere")
        for item in (ITEM, "item-2"):
            enter(connect, item, "admitted")
        enter(connect, "item-b", "admitted", tenant=OTHER_WS)
        # A project-confined viewer.
        handle.insert(
            "operator",
            {
                "id": "op-a-viewer",
                "workspace_id": WS,
                "subject": "oidc|a-viewer",
                "display_name": "a-viewer",
                "state": "active",
            },
        )
        rb = role_binding("rb-a-viewer", "operator", "op-a-viewer", "viewer")
        rb["scope"] = {"kind": "project", "ref": "proj-a"}
        handle.insert("role_binding", rb)
        with handle.db() as conn:
            handle.tokens["a-viewer"] = auth.issue_operator_token(
                conn, rb["id"], on_behalf_of="test-operator"
            ).token
        yield handle


def connect_of(api: Api) -> Any:
    return functools.partial(psycopg.connect, api.conninfo)


def ledger_of(api: Api, workspace: str = WS) -> list[dict[str, Any]]:
    with api.db() as conn:
        rows = conn.execute(
            "SELECT doc FROM sortyard.event WHERE workspace_id = %s ORDER BY seq", [workspace]
        ).fetchall()
    return [dict(r[0]) for r in rows]


def list_all(api: Api, query: str, role: str = "admin") -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []
    cursor = ""
    while True:
        r = api.call("GET", f"{EVENTS}?{query}{cursor}", role)
        assert r.status == 200, r.body
        seen += r.body["items"]
        if r.body.get("next_cursor") is None:
            return seen
        cursor = f"&cursor={r.body['next_cursor']}"


EPISODES = (f"episode-{n}" for n in itertools.count())


def escalate(api: Api, item: str) -> None:
    """An escalation Event of `item`, as the item workflow appends one."""
    connect = connect_of(api)
    with connect() as conn:
        row = conn.execute(
            "SELECT sequence, state, state_kind FROM sortyard.item WHERE id = %s", [item]
        ).fetchone()
    assert row is not None
    Ledger(connect).escalate(
        {
            "item": item,
            "tenant": WS,
            "sequence": row[0],
            "state": row[1],
            "state_kind": row[2],
            "entered_at": "2026-12-16T00:00:00+00:00",
            "cause": "outcome",
            "reason": None,
        },
        {"why": "test"},
        next(EPISODES),
    )


class Stream:
    """An open streamEvents response, read line by line on a thread of its own."""

    def __init__(self, api: Api, query: str = "", role: str = "admin", **headers: str) -> None:
        host, port = api.base.removeprefix("http://").split(":")
        self.conn = http.client.HTTPConnection(host, int(port), timeout=30)
        self.conn.request(
            "GET",
            STREAM + (f"?{query}" if query else ""),
            headers={"Authorization": f"Bearer {api.tokens[role]}", **headers},
        )
        self.response = self.conn.getresponse()
        self.lines: queue.Queue[str | None] = queue.Queue()
        if self.response.status == 200:
            threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        try:
            for raw in self.response:
                self.lines.put(raw.decode().rstrip("\n"))
        except (OSError, ValueError):
            pass
        self.lines.put(None)

    def frame(self, timeout: float = 10.0) -> tuple[str, Any] | None:
        """The next frame: ("event", (id, data)) or ("comment", text); None at timeout."""
        deadline = time.monotonic() + timeout
        fields: dict[str, str] = {}
        while True:
            try:
                line = self.lines.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                return None
            assert line is not None, "the stream ended"
            if line.startswith(":"):
                return ("comment", line[1:].strip())
            if line == "":
                if fields:
                    return ("event", (fields["id"], json.loads(fields["data"])))
                continue
            name, _, value = line.partition(":")
            fields[name] = value.removeprefix(" ")

    def events(self, count: int, timeout: float = 10.0) -> list[tuple[int, dict[str, Any]]]:
        out: list[tuple[int, dict[str, Any]]] = []
        deadline = time.monotonic() + timeout
        while len(out) < count:
            got = self.frame(max(0.0, deadline - time.monotonic()))
            assert got is not None, f"{len(out)} of {count} Events arrived"
            if got[0] == "event":
                ident, data = got[1]
                out.append((int(ident), data))
        return out

    def no_event(self, within: float) -> None:
        deadline = time.monotonic() + within
        while (left := deadline - time.monotonic()) > 0:
            got = self.frame(left)
            assert got is None or got[0] == "comment", f"unexpected {got}"

    def ended(self, within: float) -> None:
        """The stream ends within `within` seconds, sending no Event."""
        deadline = time.monotonic() + within
        while (left := deadline - time.monotonic()) > 0:
            try:
                line = self.lines.get(timeout=left)
            except queue.Empty:
                break
            if line is None:
                return
            assert not line.startswith(("id:", "data:")), f"sent {line!r}"
        raise AssertionError("the stream did not end")

    def close(self) -> None:
        self.conn.close()


@pytest.fixture
def streams() -> Iterator[list[Stream]]:
    opened: list[Stream] = []
    yield opened
    for s in opened:
        s.close()


# --- CASE 1 -----------------------------------------------------------------------------------


def test_list_events_pages_in_ascending_seq(api: Api) -> None:
    stored = ledger_of(api)
    assert len(stored) >= 4
    r = api.call("GET", EVENTS, "admin")
    assert r.status == 200 and r.headers["Content-Type"] == "application/json"
    items = r.body["items"]
    assert [e["seq"] for e in items] == [e["seq"] for e in stored][:50]
    assert items == stored[:50]
    for event in items:
        EVENT_SCHEMA.validate(event)
    first = api.call("GET", f"{EVENTS}?limit=2", "admin").body
    assert [e["seq"] for e in first["items"]] == [e["seq"] for e in stored[:2]]
    assert first["next_cursor"]
    second = api.call("GET", f"{EVENTS}?limit=2&cursor={first['next_cursor']}", "admin").body
    assert [e["seq"] for e in second["items"]] == [e["seq"] for e in stored[2:4]]
    paged = list_all(api, "limit=2")
    assert [e["seq"] for e in paged] == [e["seq"] for e in ledger_of(api)]
    assert api.call("GET", f"{EVENTS}?cursor=bm9wZQ==", "admin").status == 400
    assert api.call("GET", f"{EVENTS}?limit=0", "admin").status == 400


# --- CASE 2 -----------------------------------------------------------------------------------


def test_list_events_filters_and_stays_in_its_workspace(api: Api) -> None:
    escalate(api, ITEM)
    stored = ledger_of(api)
    middle = stored[len(stored) // 2]["seq"]
    after = list_all(api, f"after_seq={middle}")
    assert after and all(e["seq"] > middle for e in after)
    assert [e["seq"] for e in after] == [e["seq"] for e in stored if e["seq"] > middle]
    mine = list_all(api, f"object_kind=item&object_id={ITEM}")
    assert mine and {(e["object"]["kind"], e["object"]["id"]) for e in mine} == {("item", ITEM)}
    assert len(mine) == sum(1 for e in stored if e["object"] == {"kind": "item", "id": ITEM})
    escalations = list_all(api, "transition=escalation")
    assert escalations and {e["transition"]["name"] for e in escalations} == {"escalation"}
    actor = stored[-1]["actor"]["id"]
    assert all(e["actor"]["id"] == actor for e in list_all(api, f"actor_id={actor}"))
    other = {e["id"] for e in ledger_of(api, OTHER_WS)}
    assert other, "the other workspace has Events"
    assert not other & {e["id"] for e in list_all(api, "")}
    assert not list_all(api, "object_id=item-b")
    assert api.call("GET", f"{EVENTS}?after_seq=-1", "admin").status == 400


# --- CASE 3 -----------------------------------------------------------------------------------


def test_stream_resumes_from_last_event_id_and_follows(api: Api, streams: list[Stream]) -> None:
    stored = ledger_of(api)
    start = stored[1]["seq"]
    want = [e for e in stored if e["seq"] > start]
    s = Stream(api, **{"Last-Event-ID": str(start)})
    streams.append(s)
    assert s.response.status == 200
    assert s.response.getheader("Content-Type") == "text/event-stream"
    got = s.events(len(want))
    assert [seq for seq, _ in got] == [e["seq"] for e in want]
    assert [data for _, data in got] == want
    for _, data in got:
        EVENT_SCHEMA.validate(data)
    # A transition recorded now arrives on the open stream.
    enter(connect_of(api), "item-2", "building")
    ((seq, data),) = s.events(1)
    assert data["object"] == {"kind": "item", "id": "item-2"} and data["seq"] == seq
    last = seq
    s.close()
    # Recorded while disconnected; the reconnection sends exactly those.
    enter(connect_of(api), ITEM, "building")
    escalate(api, "item-2")
    missed = [e for e in ledger_of(api) if e["seq"] > last]
    assert len(missed) == 2
    again = Stream(api, **{"Last-Event-ID": str(last)})
    streams.append(again)
    assert [d for _, d in again.events(2)] == missed
    again.no_event(1.0)


# --- CASE 4 -----------------------------------------------------------------------------------


def test_header_wins_and_a_fresh_stream_starts_at_the_end(
    api: Api, streams: list[Stream], monkeypatch: pytest.MonkeyPatch
) -> None:
    stored = ledger_of(api)
    header_at, query_at = stored[-2]["seq"], stored[0]["seq"]
    s = Stream(api, f"after_seq={query_at}", **{"Last-Event-ID": str(header_at)})
    streams.append(s)
    ((seq, _),) = s.events(1)
    assert seq == stored[-1]["seq"]
    s.no_event(1.0)
    by_query = Stream(api, f"after_seq={header_at}")
    streams.append(by_query)
    assert [q for q, _ in by_query.events(1)] == [stored[-1]["seq"]]
    # With neither: only what commits after the stream opened.
    monkeypatch.setattr(events, "KEEPALIVE_SECONDS", 0.5)
    fresh = Stream(api)
    streams.append(fresh)
    kind, text = fresh.frame(5.0) or ("none", None)
    assert (kind, text) == ("comment", "keep-alive"), "an idle stream keeps alive"
    escalate(api, "item-2")
    newest = ledger_of(api)[-1]
    got = fresh.events(1)
    assert got == [(newest["seq"], newest)]
    # A filtered stream sends only what its filters keep.
    only = Stream(api, f"transition=escalation&after_seq={query_at}")
    streams.append(only)
    want = [e for e in ledger_of(api) if e["transition"]["name"] == "escalation"]
    assert [d for _, d in only.events(len(want))] == [e for e in want if e["seq"] > query_at]
    bad = Stream(api, **{"Last-Event-ID": "abc"})
    assert bad.response.status == 400
    bad.close()


# --- CASE 5 -----------------------------------------------------------------------------------


def test_who_may_read_the_ledger(api: Api, streams: list[Stream]) -> None:
    for role in ("notifier", "conductor", "operator", "viewer"):
        assert api.call("GET", EVENTS, role).status == 200, role
        s = Stream(api, "after_seq=0", role=role)
        streams.append(s)
        assert s.response.status == 200, role
        s.events(1)
    refused = (("filer", "role"), ("build-worker", "role"), ("a-viewer", "project_scope"))
    for role, reason in refused:
        r = api.call("GET", EVENTS, role)
        assert (r.status, r.body["reason_code"]) == (403, reason), role
        s = Stream(api, role=role)
        assert s.response.status == 403, role
        assert json.loads(s.response.read())["reason_code"] == reason
        s.close()


# --- Review round 1: what the ledger may serve, and to whom, for how long ---------------------


def append(api: Api, kind: str, oid: str, transition: str, facts: dict[str, Any]) -> int:
    with api.db() as conn:
        return int(store.append_event(conn, WS, ACTOR, kind, oid, transition, facts=facts)["seq"])


ACTOR = {"kind": "system", "id": "item-workflow"}
REVIEWER_TEXT = "the reviewer wrote this about the branch"
CHECK_OUTPUT = "raw check output the job printed"


def test_reviewer_text_and_check_output_are_served_as_the_timeline_serves_them(
    api: Api, streams: list[Stream]
) -> None:
    """R7: an escalation's facts carry the stay's detail (findings, raw output); both routes
    serve every Event as getItemTimeline does, so none of it is read through the ledger, nor
    from a question's detail on any other Event."""
    detail = {
        "findings": [{"kind": "bug", "key": "k", "text": REVIEWER_TEXT}],
        "output": CHECK_OUTPUT,
        "reason": REVIEWER_TEXT,
    }
    before = ledger_of(api)[-1]["seq"]
    connect = connect_of(api)
    with connect() as conn:
        row = conn.execute(
            "SELECT sequence, state, state_kind FROM sortyard.item WHERE id = %s", [ITEM]
        ).fetchone()
    assert row is not None
    Ledger(connect).escalate(
        {
            "item": ITEM,
            "tenant": WS,
            "sequence": row[0],
            "state": row[1],
            "state_kind": row[2],
            "entered_at": "2026-12-16T00:00:00+00:00",
            "cause": "outcome",
            "reason": None,
        },
        detail,
        next(EPISODES),
    )
    append(api, "item", ITEM, "decide", {"question": {"detail": detail}})
    stored = [e for e in ledger_of(api) if e["seq"] > before]
    assert len(stored) == 2 and REVIEWER_TEXT in json.dumps(stored)
    timeline = {
        e["id"]: e
        for e in api.call("GET", f"/v1/workspaces/{WS}/items/{ITEM}/timeline", "admin").body[
            "items"
        ]
    }
    for role in ("viewer", "notifier"):
        listed = list_all(api, f"after_seq={before}", role)
        s = Stream(api, f"after_seq={before}", role=role)
        streams.append(s)
        streamed = [d for _, d in s.events(2)]
        for served in (listed, streamed):
            text = json.dumps(served)
            assert REVIEWER_TEXT not in text and CHECK_OUTPUT not in text, role
            assert [timeline[e["id"]] for e in served] == served
            assert served[0]["facts"]["findings"] == [{}]


def personal(workspace: str, owner: str, name: str) -> str:
    return f"byos/claude/{slots.personal_name(workspace, owner, name)}"


def register(api: Api, owner: str, name: str) -> str:
    """`owner`'s personal credential `name` in WS, as the registry records one: its id."""
    slot = personal(WS, owner, name)
    with api.db() as conn:
        conn.execute(
            "INSERT INTO sortyard.principal (id, issuer, subject) VALUES (%s, %s, %s)"
            " ON CONFLICT DO NOTHING",
            [owner, "https://issuer.test", owner],
        )
        conn.execute(
            "INSERT INTO sortyard.model_credential"
            " (id, workspace_id, scope, owner_id, provider, kind, name, slot)"
            " VALUES (%s, %s, 'personal', %s, 'claude', 'subscription', %s, %s)",
            [slot, WS, owner, name, slot],
        )
    return slot


def test_a_personal_credential_id_is_its_owners_alone(api: Api, streams: list[Stream]) -> None:
    """A personal credential's id (in an add's object.id, a use's facts, or any text) is
    withheld from every caller but its owner, on both routes."""
    with api.db() as conn:
        admin = auth.authenticate(conn, api.tokens["admin"])
    assert admin is not None
    theirs = register(api, "someone-else", "mine")
    own = register(api, str(admin.actor["id"]), "mine")
    before = ledger_of(api)[-1]["seq"]
    for slot in (theirs, own):
        append(api, "credential", slot, "add", {})
        append(
            api,
            "credential",
            slot,
            "use",
            {"credential_id": slot, "credential_scope": "personal", "note": f"pin {slot!r}"},
        )
    for role in ("viewer", "notifier", "conductor", "admin"):
        listed = list_all(api, f"after_seq={before}", role)
        s = Stream(api, f"after_seq={before}", role=role)
        streams.append(s)
        streamed = [d for _, d in s.events(4)]
        for served in (listed, streamed):
            assert len(served) == 4
            text = json.dumps(served)
            assert "p-" + theirs.split("/p-")[1].split("-")[0] not in text, role
            assert served[0]["object"]["id"] == events.WITHHELD_ID
            for event in served:
                EVENT_SCHEMA.validate(event)
            # A credential's id under its own key is masked for everyone, as in every read.
            assert served[1]["facts"]["credential_id"] in ("***", "a personal credential")
            assert served[1]["facts"]["note"] == "pin a personal credential"
            if role == "admin":  # the owner sees their own
                assert served[2]["object"]["id"] == own
                assert served[3]["facts"]["note"] == f"pin {own!r}"
            else:
                assert own not in text, role


def test_a_stream_ends_when_its_caller_may_no_longer_read(
    api: Api, streams: list[Stream], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stream checks its caller again, as the request was checked, before it sends an Event
    and while idle: a revoked token, an expired one, or a member confined to a project ends it."""
    monkeypatch.setattr(events, "RECHECK_SECONDS", 0.2)
    api.insert(
        "operator",
        {
            "id": "op-late-viewer",
            "workspace_id": WS,
            "subject": "oidc|late-viewer",
            "display_name": "late-viewer",
            "state": "active",
        },
    )
    rb = role_binding("rb-late-viewer", "operator", "op-late-viewer", "viewer")
    api.insert("role_binding", rb)
    with api.db() as conn:
        tokens = {
            name: auth.issue_operator_token(conn, rb["id"], on_behalf_of="test-operator").token
            for name in ("revoked", "expired", "confined")
        }
    api.tokens.update(tokens)
    ends = {
        "revoked": "UPDATE sortyard.api_token SET revoked_at = now() WHERE token_sha256 = %s",
        "expired": "UPDATE sortyard.api_token SET expires_at = now() WHERE token_sha256 = %s",
        "confined": "UPDATE sortyard.api_token SET project_id = 'proj-a' WHERE token_sha256 = %s",
    }
    for name, sql in ends.items():
        s = Stream(api, role=name)
        streams.append(s)
        assert s.response.status == 200, name
        with api.db() as conn:
            conn.execute(sql, [auth.hash_token(tokens[name])])
        escalate(api, ITEM)
        s.ended(5.0)


def test_a_lower_seq_committed_late_is_never_skipped(api: Api, streams: list[Stream]) -> None:
    """A lower position that commits after a higher one is sent, in order, to a stream that
    resumes below it and to one opened at the ledger's end above it; an aborted one is passed."""
    late = psycopg.connect(api.conninfo)
    try:
        last = ledger_of(api)[-1]["seq"]
        # A position held by an open transaction (11), then a higher one committed (12).
        low = int(store.append_event(late, WS, ACTOR, "item", "item-2", "hold", facts={})["seq"])
        high = append(api, "item", "item-2", "after", {})
        assert low < high
        resumed = Stream(api, **{"Last-Event-ID": str(last)})
        fresh = Stream(api)
        streams.extend([resumed, fresh])
        resumed.no_event(1.5)
        fresh.no_event(0.5)
        late.commit()
        assert [q for q, _ in resumed.events(2)] == [low, high]
        assert [q for q, _ in fresh.events(1)] == [low]
        # An aborted position is passed once nothing that could hold it is in progress.
        store.append_event(late, WS, ACTOR, "item", "item-2", "aborted", facts={})
        after = append(api, "item", "item-2", "after-abort", {})
        late.rollback()
        assert [q for q, _ in resumed.events(1)] == [after]
        assert [q for q, _ in fresh.events(1)] == [after]
    finally:
        late.close()


def test_last_event_id_is_any_digit_string(api: Api, streams: list[Stream]) -> None:
    """The spec declares Last-Event-ID (and after_seq) as ASCII digits: `0012` is 12."""
    stored = ledger_of(api)
    start = stored[-2]["seq"]
    s = Stream(api, **{"Last-Event-ID": str(start).zfill(8)})
    streams.append(s)
    assert [q for q, _ in s.events(1)] == [stored[-1]["seq"]]
    r = api.call("GET", f"{EVENTS}?after_seq={str(start).zfill(8)}", "admin")
    assert [e["seq"] for e in r.body["items"]] == [stored[-1]["seq"]]
    for bad in ("+12", "1 2", "1e3", "-1", "0x1"):
        b = Stream(api, **{"Last-Event-ID": bad})
        assert b.response.status == 400, bad
        b.close()


def test_a_stream_is_never_a_views_json_binding() -> None:
    """A saved view reads each binding whole as JSON: streamEvents is neither in the console's
    allowlist nor accepted by the server's validator; listEvents is both."""
    allowed = json.loads((ROOT / "console/src/views/get-operations.json").read_text())
    assert "streamEvents" not in allowed and "listEvents" in allowed
    for name in permissions.STREAMING:
        binding = {"path": "/d", "operation": name, "params": {}}
        assert views._binding_errors(0, binding, set()), name
    assert views._binding_errors(0, {"path": "/d", "operation": "listEvents"}, set()) == []


# --- Fix round 3: one test per finding --------------------------------------------------------


def test_ownership_is_the_ids_owner_field_and_a_hidden_id_filters_like_an_unknown_one(
    api: Api, streams: list[Stream]
) -> None:
    """personal-credential-identifiers-exposed: a foreign personal credential whose name holds
    the caller's own owner marker stays withheld (ownership is the id's owner field), and a
    filter naming a hidden id (object_id, actor_id) keeps nothing, as an unknown id does; the
    owner's own id filters as any id."""
    with api.db() as conn:
        admin = auth.authenticate(conn, api.tokens["admin"])
    assert admin is not None
    own = register(api, str(admin.actor["id"]), "own")
    marker = own.split("/")[-1].split("-")[1]
    theirs = register(api, "someone-else", f"p-{marker}-x")
    assert theirs.split("/")[-1].split("-")[1] != marker and f"p-{marker}-" in theirs
    before = ledger_of(api)[-1]["seq"]
    append(api, "credential", theirs, "add", {"note": f"pin {theirs}"})
    append(api, "credential", own, "add", {})
    served = list_all(api, f"after_seq={before}")
    assert [e["object"]["id"] for e in served] == [events.WITHHELD_ID, own]
    assert theirs not in json.dumps(served) and marker + "-x" not in json.dumps(served)
    s = Stream(api, f"after_seq={before}")
    streams.append(s)
    assert [d["object"]["id"] for _, d in s.events(2)] == [events.WITHHELD_ID, own]
    for name in ("object_id", "actor_id"):
        for hidden in (theirs, "byos/claude/p-0123abcd-unknown"):
            q = f"after_seq={before}&{name}={hidden}"
            assert list_all(api, q) == [], (name, hidden)
    assert list_all(api, f"after_seq={before}&object_id={theirs}") == list_all(
        api, f"after_seq={before}&object_id=byos/claude/p-0123abcd-unknown"
    )
    filtered = Stream(api, f"after_seq={before - 1}&object_id={theirs}")
    streams.append(filtered)
    filtered.no_event(1.0)
    assert [e["object"]["id"] for e in list_all(api, f"object_id={own}")] == [own]


def viewer_token(api: Api, operator_id: str) -> str:
    """A viewer token of a new operator `operator_id` of WS."""
    api.insert(
        "operator",
        {
            "id": operator_id,
            "workspace_id": WS,
            "subject": f"oidc|{operator_id}",
            "display_name": operator_id,
            "state": "active",
        },
    )
    rb = role_binding(f"rb-{operator_id}", "operator", operator_id, "viewer")
    api.insert("role_binding", rb)
    with api.db() as conn:
        return auth.issue_operator_token(conn, rb["id"], on_behalf_of="test-operator").token


#: How a stream's caller loses its authorization while a frame is being written.
LOSSES = {
    "revoked": "UPDATE sortyard.api_token SET revoked_at = now() WHERE token_sha256 = %s",
    "expired": "UPDATE sortyard.api_token SET expires_at = now() WHERE token_sha256 = %s",
    "confined": "UPDATE sortyard.api_token SET project_id = 'proj-a' WHERE token_sha256 = %s",
}


def test_a_slow_reader_is_sent_no_chunk_after_authorization_is_lost(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    """stream-outlives-authorization: a reader that stops reading blocks a frame's write; the
    frame is written in chunks, each with a deadline of at most a second, and the caller is
    checked again before every chunk. Revoking the token, ending it or confining it to a
    project while the frame is blocked ends the stream at the next check (within about a
    second, long before the frame's own deadline), and the rest of the frame is never sent."""
    monkeypatch.setattr(events, "WRITE_SECONDS", 120.0)
    assert events.CHUNK_SECONDS <= 1.0
    before = ledger_of(api)[-1]["seq"]
    count, size = 40, 1024 * 1024
    with api.db() as conn:
        for n in range(count):
            store.append_event(
                conn, WS, ACTOR, "item", "item-2", "bulk", facts={"note": f"{n}:" + "x" * size}
            )
    host, port = api.base.removeprefix("http://").split(":")
    for loss, sql in LOSSES.items():
        token = viewer_token(api, f"op-slow-{loss}")
        sock = socket.socket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        serving = {t for t in threading.enumerate() if "process_request" in t.name}
        sock.connect((host, int(port)))
        try:
            sock.sendall(
                f"GET {STREAM}?after_seq={before} HTTP/1.1\r\nHost: x\r\n"
                f"Authorization: Bearer {token}\r\n\r\n".encode()
            )
            sock.settimeout(60)
            got = b""
            while b"data: " not in got:  # the stream is writing; then it is never read
                got += sock.recv(4096)
            time.sleep(1.5)  # the first frame (a megabyte) is blocked in its write
            with api.db() as conn:
                conn.execute(sql, [auth.hash_token(token)])
            lost = time.monotonic()
            # Never reading: the stream ends at the next check, not at the frame's deadline.
            while {t for t in threading.enumerate() if "process_request" in t.name} - serving:
                assert time.monotonic() - lost < 5.0, f"{loss}: a chunk was sent after the check"
                time.sleep(0.1)
            sock.settimeout(20)
            while chunk := sock.recv(1 << 20):
                got += chunk
        finally:
            sock.close()
        assert got.split(b"\r\n")[0].endswith(b" 200 OK"), got[:300]
        body = got.split(b"\r\n\r\n", 1)[1]
        # The first frame was cut where its authorization was lost: the rest never sent.
        assert body.count(b"data: ") < count, loss
        assert not body.endswith(b"\n\n") and len(body) < count * size, (loss, len(body))


def test_ownership_is_the_full_principal_id_the_registry_records(
    api: Api, streams: list[Stream]
) -> None:
    """personal-credential-identifiers-exposed: two principals whose personal credential ids
    share the 8-hex owner prefix (a SHA-256 prefix collision) cannot see each other's ids on
    either route, by full id or by store name alone, nor confirm one through object_id; each
    sees its own. An id the registry does not record as the caller's (removed, or never
    registered) is withheld from it too."""
    prefixes: dict[str, str] = {}
    for n in itertools.count():
        pid = f"op-prefix-{n}"
        prefix = personal(WS, pid, "x").split("/p-")[1][:8]
        if prefix in prefixes:
            first, second = prefixes[prefix], pid
            break
        prefixes[prefix] = pid
    tokens = {pid: viewer_token(api, pid) for pid in (first, second)}
    ids = {first: register(api, first, "shared-a"), second: register(api, second, "shared-b")}
    unregistered = personal(WS, first, "gone")
    assert ids[first].split("/p-")[1][:8] == ids[second].split("/p-")[1][:8]
    before = ledger_of(api)[-1]["seq"]
    for pid in (first, second):
        slot = ids[pid]
        append(api, "credential", slot, "add", {"note": f"pin {slot.split('/')[-1]!r}"})
    append(api, "credential", unregistered, "add", {})
    for me, other in ((first, second), (second, first)):
        api.tokens[me] = tokens[me]
        listed = list_all(api, f"after_seq={before}", me)
        s = Stream(api, f"after_seq={before}", role=me)
        streams.append(s)
        streamed = [d for _, d in s.events(3)]
        for served in (listed, streamed):
            mine, theirs = (served[0], served[1]) if me == first else (served[1], served[0])
            assert mine["object"]["id"] == ids[me]
            assert mine["facts"]["note"] == f"pin {ids[me].split('/')[-1]!r}"
            assert theirs["object"]["id"] == events.WITHHELD_ID
            assert theirs["facts"]["note"] == "pin a personal credential"
            assert served[2]["object"]["id"] == events.WITHHELD_ID
            text = json.dumps(served)
            assert ids[other].split("/")[-1] not in text and "gone" not in text, me
        for hidden in (ids[other], ids[other].split("/")[-1], unregistered):
            assert list_all(api, f"after_seq={before}&object_id={hidden}", me) == [], hidden
            filtered = Stream(api, f"after_seq={before}&object_id={hidden}", role=me)
            streams.append(filtered)
            filtered.no_event(0.5)
        assert [
            e["object"]["id"] for e in list_all(api, f"after_seq={before}&object_id={ids[me]}", me)
        ] == [ids[me]]


def test_a_stream_is_refused_where_postgres_allows_prepared_transactions(
    api: Api, monkeypatch: pytest.MonkeyPatch, streams: list[Stream]
) -> None:
    """resume-skips-late-commits, fresh-stream-skips-late-commits: a prepared transaction holds
    no virtual transaction lock, so the stream refuses (503) to start on a Postgres whose
    max_prepared_transactions is not 0; on Sortyard's (0, as here) it serves."""
    with api.db() as conn:
        found = conn.execute("SHOW max_prepared_transactions").fetchone()
    assert found is not None and found[0] == "0"
    ok = Stream(api)
    streams.append(ok)
    assert ok.response.status == 200
    monkeypatch.setattr(events, "PREPARED_SETTING", "SELECT '10'")
    for headers in ({}, {"Last-Event-ID": "1"}):
        refused = Stream(api, **headers)
        streams.append(refused)
        assert refused.response.status == 503, headers
        problem = json.loads(refused.response.read())
        assert problem["reason_code"] == "prepared_transactions"
        assert "max_prepared_transactions = 0" in problem["detail"]


def test_last_event_id_is_at_most_19_digits(api: Api, streams: list[Stream]) -> None:
    """last-event-id-pattern-mismatch: the spec's pattern is 1 to 19 digits; a longer one (and
    after_seq or a cursor past it) is refused 400."""
    ok = Stream(api, **{"Last-Event-ID": "9" * 19})
    streams.append(ok)
    assert ok.response.status == 200
    for bad in ("1" * 20, "0" * 20, "9" * 40):
        b = Stream(api, **{"Last-Event-ID": bad})
        streams.append(b)
        assert b.response.status == 400, bad
        assert api.call("GET", f"{EVENTS}?after_seq={bad}", "admin").status == 400
        assert Stream(api, f"after_seq={bad}").response.status == 400
    assert api.call("GET", f"{EVENTS}?after_seq={'9' * 19}", "admin").status == 200


def test_a_revocation_during_the_writability_wait_sends_nothing_more(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    """stream-outlives-authorization: a reader that stops reading leaves the stream waiting for
    its socket to take bytes; the token is revoked, expired or confined to a project during
    that one wait, then the reader drains the socket so it is writable again. Authorization is
    read again after the wait and before the nonblocking send: not one byte more is sent."""
    monkeypatch.setattr(events, "WRITE_SECONDS", 600.0)
    monkeypatch.setattr(events, "CHUNK_SECONDS", 300.0)  # one wait outlasts the loss
    sent: dict[int, int] = {}
    lock = threading.Lock()
    send = socket.socket.send
    # Only this test's own connection is counted and held (streams other tests left open
    # follow the workspace too).
    client: list[Any] = [None]

    def ours(sock: socket.socket) -> bool:
        try:
            return bool(sock.getpeername() == client[0])
        except OSError:
            return False

    def counted(self: socket.socket, data: Any, *flags: int) -> int:
        n = send(self, data, *flags)
        if ours(self):
            with lock:
                sent[0] = sent.get(0, 0) + n
        return n

    monkeypatch.setattr(socket.socket, "send", counted)
    waiting, resume = threading.Event(), threading.Event()
    wait = api_service.writable

    def watched(sock: socket.socket, timeout: float) -> bool:
        if wait(sock, 0):
            return True
        if ours(sock) and not waiting.is_set():
            # The socket takes no more bytes: the stream is held inside this one wait until
            # the test has taken its authorization away, then waits for real.
            waiting.set()
            assert resume.wait(60)
        return wait(sock, timeout)

    monkeypatch.setattr(api_service, "writable", watched)
    before = ledger_of(api)[-1]["seq"]
    with api.db() as conn:
        for n in range(20):
            store.append_event(
                conn, WS, ACTOR, "item", "item-2", "bulk", facts={"note": f"{n}:" + "y" * (1 << 20)}
            )
    host, port = api.base.removeprefix("http://").split(":")
    for loss, sql in LOSSES.items():
        token = viewer_token(api, f"op-wait-{loss}")
        sock = socket.socket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        serving = {t for t in threading.enumerate() if "process_request" in t.name}
        waiting.clear()
        resume.clear()
        with lock:
            sent.clear()
        sock.connect((host, int(port)))
        client[0] = sock.getsockname()
        try:
            sock.sendall(
                f"GET {STREAM}?after_seq={before} HTTP/1.1\r\nHost: x\r\n"
                f"Authorization: Bearer {token}\r\n\r\n".encode()
            )
            assert waiting.wait(30), loss  # blocked: the socket takes no more bytes
            with lock:
                at_loss = sum(sent.values())
            with api.db() as conn:
                conn.execute(sql, [auth.hash_token(token)])
            resume.set()
            # Now writable again: the reader drains everything the server will ever send.
            sock.settimeout(20)
            got = b""
            while chunk := sock.recv(1 << 20):
                got += chunk
            deadline = time.monotonic() + 10
            while {t for t in threading.enumerate() if "process_request" in t.name} - serving:
                assert time.monotonic() < deadline, loss
                time.sleep(0.1)
        finally:
            sock.close()
        with lock:
            total = sum(sent.values())
        assert total == at_loss, (loss, total - at_loss)
        head, _, body = got.partition(b"\r\n\r\n")
        assert head.split(b"\r\n")[0].endswith(b" 200 OK"), got[:300]
        # What reached the reader is exactly what was sent before the loss: the rest never.
        assert len(body) == at_loss and body.count(b"data: ") < 20, loss


def test_a_reclaimed_slot_keeps_each_events_recorded_owner(api: Api, streams: list[Stream]) -> None:
    """personal-credential-identifiers-exposed: one principal's personal slot is removed and
    claimed again, under the very same id, by another principal whose owner prefix is the
    same. Each Event shows the id only to the principal that owned it when the Event was
    recorded (full id, never the registry as it is now): neither sees the other's identifiers
    on old or new Events, nor confirms them through object_id, and a stream opened before the
    reclaim applies this to each Event it is sent."""
    prefixes: dict[str, str] = {}
    for n in itertools.count():
        pid = f"op-reclaim-{n}"
        prefix = personal(WS, pid, "x").split("/p-")[1][:8]
        if prefix in prefixes:
            first, second = prefixes[prefix], pid
            break
        prefixes[prefix] = pid
    for pid in (first, second):
        api.tokens[pid] = viewer_token(api, pid)
    slot = register(api, first, "reused")
    assert personal(WS, second, "reused") == slot
    before = ledger_of(api)[-1]["seq"]
    old = append(api, "credential", slot, "add", {"note": f"pin {slot.split('/')[-1]!r}"})
    watching = {pid: Stream(api, f"after_seq={before}", role=pid) for pid in (first, second)}
    streams.extend(watching.values())
    filtered = {
        pid: Stream(api, f"after_seq={before}&object_id={slot}", role=pid)
        for pid in (first, second)
    }
    streams.extend(filtered.values())
    with api.db() as conn:  # removed: the Event recorded while the row stands
        store.append_event(conn, WS, ACTOR, "credential", slot, "credential.removed", facts={})
        conn.execute("DELETE FROM sortyard.model_credential WHERE id = %s", [slot])
    removed = old + 1
    assert register(api, second, "reused") == slot
    new = append(api, "credential", slot, "add", {"note": f"pin {slot.split('/')[-1]!r}"})
    owner_of = {old: first, removed: first, new: second}
    for me in (first, second):
        listed = list_all(api, f"after_seq={before}", me)
        streamed = [d for _, d in watching[me].events(3)]
        for served in (listed, streamed):
            assert [e["seq"] for e in served] == [old, removed, new]
            for event in served:
                if owner_of[event["seq"]] == me:
                    assert event["object"]["id"] == slot, (me, event["seq"])
                else:
                    assert event["object"]["id"] == events.WITHHELD_ID, (me, event["seq"])
                    assert slot.split("/")[-1] not in json.dumps(event), (me, event["seq"])
        mine = [s for s, o in owner_of.items() if o == me]
        for hidden in (slot, slot.split("/")[-1]):
            got = [e["seq"] for e in list_all(api, f"after_seq={before}&object_id={hidden}", me)]
            assert got == (mine if hidden == slot else []), (me, hidden)
        assert [s for s, _ in filtered[me].events(len(mine))] == mine
        filtered[me].no_event(0.5)
