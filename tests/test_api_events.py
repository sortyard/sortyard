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


#: How long the test waits on an event the stream sets before it calls the stream stuck. A
#: bound on a hang, never the synchronisation: every step waits for the event that says the
#: stream reached it, however slowly the machine runs.
HANG_SECONDS = 600.0


@pytest.mark.parametrize("loss", list(LOSSES))
def test_a_slow_reader_is_sent_no_chunk_after_authorization_is_lost(
    api: Api, monkeypatch: pytest.MonkeyPatch, loss: str
) -> None:
    """stream-outlives-authorization: a reader that stops reading blocks a frame's write; the
    frame is written in chunks, each with a deadline, and the caller is checked again before
    every chunk. Revoking the token, ending it or confining it to a project while the frame is
    blocked mid-way ends the stream at the next check, once the chunk's deadline passes: the
    stream never goes on to wait for another chunk, and the rest of the frame is never sent,
    even once the reader drains its socket.

    Synchronised by events alone: the stream is parked inside the chunk's wait until the loss
    has committed; that wait then ends as a passed deadline does (nothing written), and the
    bytes are counted once the stream's handler has returned. No clock decides it."""
    monkeypatch.setattr(events, "WRITE_SECONDS", 3600.0)
    monkeypatch.setattr(events, "CHUNK_SECONDS", 3600.0)
    sent = bytearray()
    lock = threading.Lock()
    # Only this test's own connection is counted, held and watched (streams other tests left
    # open follow the workspace too).
    client: list[Any] = [None]

    def ours(sock: socket.socket) -> bool:
        try:
            return bool(sock.getpeername() == client[0])
        except OSError:
            return False

    send = socket.socket.send

    def counted(self: socket.socket, data: Any, *flags: int) -> int:
        n = send(self, data, *flags)
        if ours(self):
            with lock:
                sent.extend(bytes(data[:n]))
        return n

    monkeypatch.setattr(socket.socket, "send", counted)
    held, resume, ended = threading.Event(), threading.Event(), threading.Event()
    waited_after_loss: list[bool] = []
    wait = api_service.writable

    def watched(sock: socket.socket, timeout: float) -> bool:
        if not ours(sock):
            return wait(sock, timeout)
        if held.is_set():
            # The chunk's deadline passed after the loss, yet the stream waits for another.
            waited_after_loss.append(True)
            return wait(sock, timeout)
        if wait(sock, 0):
            return True
        # The socket takes no more bytes: the stream is parked inside this chunk's wait until
        # the test has taken its authorization away; then the wait ends as its deadline would,
        # with nothing written.
        held.set()
        resume.wait()
        return False

    monkeypatch.setattr(api_service, "writable", watched)
    stream = api_service.Handler._event_stream

    def finished(self: api_service.Handler, *args: Any) -> None:
        try:
            stream(self, *args)
        finally:
            if ours(self.connection):
                ended.set()

    monkeypatch.setattr(api_service.Handler, "_event_stream", finished)
    # One frame larger than any socket buffer: it blocks mid-frame.
    before = ledger_of(api)[-1]["seq"]
    with api.db() as conn:
        store.append_event(
            conn, WS, ACTOR, "item", "item-2", "bulk", facts={"note": "x" * (16 << 20)}
        )
    host, port = api.base.removeprefix("http://").split(":")
    token = viewer_token(api, f"op-slow-{loss}")
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    sock.connect((host, int(port)))
    client[0] = sock.getsockname()
    got = b""
    try:
        sock.sendall(
            f"GET {STREAM}?after_seq={before} HTTP/1.1\r\nHost: x\r\n"
            f"Authorization: Bearer {token}\r\n\r\n".encode()
        )
        # Never read: the stream fills the socket and is parked mid-frame in a chunk's wait.
        assert held.wait(HANG_SECONDS), "the stream never blocked in a chunk's wait"
        assert not ended.is_set()
        with lock:
            at_loss = len(sent)
            cut = bytes(sent)
        assert b"data: " in cut and not cut.endswith(b"\n\n"), "not blocked mid-frame"
        with api.db() as conn:
            conn.execute(LOSSES[loss], [auth.hash_token(token)])
        resume.set()
        # The reader drains everything the server sends until it closes the connection after
        # the stream's handler returns; the first byte past the count at the loss fails the
        # test there.
        sock.settimeout(HANG_SECONDS)
        while chunk := sock.recv(1 << 20):
            got += chunk
            with lock:
                total = len(sent)
            assert total == at_loss, (loss, "sent after the loss", total - at_loss)
            head, sep, body = got.partition(b"\r\n\r\n")
            assert not sep or len(body) <= at_loss, (loss, "read after the loss", len(body))
        assert ended.wait(HANG_SECONDS), "the stream never ended"
    finally:
        resume.set()  # never leave the server's thread parked
        sock.close()
    assert not waited_after_loss, (loss, "the stream went on to another chunk after the loss")
    with lock:
        total = len(sent)
    assert total == at_loss, (loss, total - at_loss)
    head, _, body = got.partition(b"\r\n\r\n")
    assert head.split(b"\r\n")[0].endswith(b" 200 OK"), got[:300]
    # The first frame was cut where its authorization was lost: the rest never sent.
    assert body == cut and not body.endswith(b"\n\n"), loss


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


@pytest.mark.parametrize("loss", list(LOSSES))
def test_a_revocation_during_the_writability_wait_sends_nothing_more(
    api: Api, monkeypatch: pytest.MonkeyPatch, loss: str
) -> None:
    """stream-outlives-authorization: a reader that stops reading leaves the stream waiting for
    its socket to take bytes; the token is revoked, expired or confined to a project during
    that one wait, then the reader drains the socket so it is writable again. Authorization is
    read again after the wait and before the nonblocking send: not one byte more is sent.

    Synchronised by events alone: the stream is parked inside the wait until the loss has
    committed, and the bytes are counted once the stream's handler has returned."""
    monkeypatch.setattr(events, "WRITE_SECONDS", 3600.0)
    monkeypatch.setattr(events, "CHUNK_SECONDS", 3600.0)  # one wait outlasts the loss
    sent = [0]
    lock = threading.Lock()
    # Only this test's own connection is counted, held and watched (streams other tests left
    # open follow the workspace too).
    client: list[Any] = [None]

    def ours(sock: socket.socket) -> bool:
        try:
            return bool(sock.getpeername() == client[0])
        except OSError:
            return False

    send = socket.socket.send

    def counted(self: socket.socket, data: Any, *flags: int) -> int:
        n = send(self, data, *flags)
        if ours(self):
            with lock:
                sent[0] += n
        return n

    monkeypatch.setattr(socket.socket, "send", counted)
    held, resume, ended = threading.Event(), threading.Event(), threading.Event()
    wait = api_service.writable

    def watched(sock: socket.socket, timeout: float) -> bool:
        if wait(sock, 0):
            return True
        if ours(sock) and not held.is_set():
            # The socket takes no more bytes: the stream is parked inside this one wait until
            # the test has taken its authorization away, then waits for real.
            held.set()
            resume.wait()
        return wait(sock, timeout)

    monkeypatch.setattr(api_service, "writable", watched)
    stream = api_service.Handler._event_stream

    def finished(self: api_service.Handler, *args: Any) -> None:
        try:
            stream(self, *args)
        finally:
            if ours(self.connection):
                ended.set()

    monkeypatch.setattr(api_service.Handler, "_event_stream", finished)
    before = ledger_of(api)[-1]["seq"]
    with api.db() as conn:
        for n in range(20):
            store.append_event(
                conn, WS, ACTOR, "item", "item-2", "bulk", facts={"note": f"{n}:" + "y" * (1 << 20)}
            )
    host, port = api.base.removeprefix("http://").split(":")
    token = viewer_token(api, f"op-wait-{loss}")
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    sock.connect((host, int(port)))
    client[0] = sock.getsockname()
    got = b""
    try:
        sock.sendall(
            f"GET {STREAM}?after_seq={before} HTTP/1.1\r\nHost: x\r\n"
            f"Authorization: Bearer {token}\r\n\r\n".encode()
        )
        # Never read: the stream fills the socket and is parked in the writability wait.
        assert held.wait(HANG_SECONDS), "the stream never blocked at the writability wait"
        assert not ended.is_set()
        with lock:
            at_loss = sent[0]
        with api.db() as conn:
            conn.execute(LOSSES[loss], [auth.hash_token(token)])
        resume.set()
        # Now writable again: the reader drains everything the server sends until it closes
        # the connection after the stream's handler returns. The first byte past the count at
        # the loss fails the test there, whether or not the stream would ever end (a stream
        # that kept sending keep-alives would otherwise hold this loop open for good).
        sock.settimeout(HANG_SECONDS)
        while chunk := sock.recv(1 << 20):
            got += chunk
            with lock:
                total = sent[0]
            assert total == at_loss, (loss, "sent after the loss", total - at_loss)
            head, sep, body = got.partition(b"\r\n\r\n")
            assert not sep or len(body) <= at_loss, (loss, "read after the loss", len(body))
        assert ended.wait(HANG_SECONDS), "the stream never ended"
    finally:
        resume.set()  # never leave the server's thread parked
        sock.close()
    with lock:
        total = sent[0]
    assert total == at_loss, (loss, total - at_loss)
    head, _, body = got.partition(b"\r\n\r\n")
    assert head.split(b"\r\n")[0].endswith(b" 200 OK"), got[:300]
    # What reached the reader is exactly what was sent before the loss: the rest never.
    assert len(body) == at_loss and body.count(b"data: ") < 20, loss


# --- Fix round 6: a personal credential's id is never served through the ledger -----------


def colliding(api: Api, stem: str) -> tuple[str, str]:
    """Two new principals of WS whose personal credential ids share the 8-hex owner prefix, each
    with a viewer token (`api.tokens[pid]`)."""
    prefixes: dict[str, str] = {}
    for n in itertools.count():
        pid = f"op-{stem}-{n}"
        prefix = personal(WS, pid, "x").split("/p-")[1][:8]
        if prefix in prefixes:
            first, second = prefixes[prefix], pid
            break
        prefixes[prefix] = pid
    for pid in (first, second):
        api.tokens[pid] = viewer_token(api, pid)
    return first, second


def served_both_ways(api: Api, streams: list[Stream], query: str, role: str, count: int) -> Any:
    """What listEvents and streamEvents serve `role` for `query`, `count` Events each."""
    listed = list_all(api, query, role)
    s = Stream(api, query, role=role)
    streams.append(s)
    return listed, [d for _, d in s.events(count)]


def assert_filters_nothing(
    api: Api, streams: list[Stream], before: int, role: str, ids: list[str]
) -> None:
    """A filter naming any of `ids` (personal credential ids, full or store name alone) keeps
    no Event on either route."""
    for hidden in ids:
        for name in ("object_id", "actor_id"):
            q = f"after_seq={before}&{name}={hidden}"
            assert list_all(api, q, role) == [], (role, name, hidden)
        filtered = Stream(api, f"after_seq={before}&object_id={hidden}", role=role)
        streams.append(filtered)
        filtered.no_event(0.5)


def test_a_personal_credential_id_is_withheld_from_everyone(
    api: Api, streams: list[Stream]
) -> None:
    """personal-credential-identifiers-exposed (lead decision): a personal credential's id, in
    an Event's envelope (object.id) or its facts, at any depth, is replaced by a fixed marker
    for every caller on both routes, its owner included, whatever its role; a workspace
    credential's id is served as stored."""
    with api.db() as conn:
        admin = auth.authenticate(conn, api.tokens["admin"])
    assert admin is not None
    theirs = register(api, "someone-else", "mine")
    own = register(api, str(admin.actor["id"]), "mine")
    shared = "byos/claude/team-key"
    before = ledger_of(api)[-1]["seq"]
    for slot in (theirs, own):
        append(api, "credential", slot, "add", {})
        append(
            api,
            "credential",
            slot,
            "use",
            {
                "credential_id": slot,
                "credential_scope": "personal",
                "note": f"pin {slot!r}",
                "nested": [{"named": slot.split("/")[-1]}],
            },
        )
    append(api, "credential", shared, "add", {"note": f"pin {shared}"})
    for role in ("viewer", "notifier", "conductor", "admin"):
        for served in served_both_ways(api, streams, f"after_seq={before}", role, 5):
            assert len(served) == 5
            text = json.dumps(served)
            for slot in (theirs, own):
                assert slot.split("/")[-1] not in text, role
            for event in served:
                EVENT_SCHEMA.validate(event)
            for at in (0, 2):
                assert served[at]["object"]["id"] == events.WITHHELD_ID, role
            for at in (1, 3):
                assert served[at]["facts"]["credential_id"] in ("***", "a personal credential")
                assert served[at]["facts"]["note"] == "pin a personal credential"
                assert served[at]["facts"]["nested"] == [{"named": "a personal credential"}]
            assert served[4]["object"]["id"] == shared
            assert served[4]["facts"]["note"] == f"pin {shared}"
    assert_filters_nothing(api, streams, before, "admin", [own, theirs, own.split("/")[-1]])
    assert [e["object"]["id"] for e in list_all(api, f"after_seq={before}&object_id={shared}")] == [
        shared
    ]


def test_a_personal_id_filters_like_an_unknown_one_for_its_owner_and_others(
    api: Api, streams: list[Stream]
) -> None:
    """personal-credential-identifiers-exposed: two principals whose personal credential ids
    share the 8-hex owner prefix each see the marker for their own id and the other's, and a
    filter naming either (or one never registered) keeps nothing for either of them."""
    first, second = colliding(api, "prefix")
    ids = {first: register(api, first, "shared-a"), second: register(api, second, "shared-b")}
    unregistered = personal(WS, first, "gone")
    before = ledger_of(api)[-1]["seq"]
    for slot in (*ids.values(), unregistered):
        append(api, "credential", slot, "add", {"note": f"pin {slot.split('/')[-1]!r}"})
    for me in (first, second):
        for served in served_both_ways(api, streams, f"after_seq={before}", me, 3):
            assert [e["object"]["id"] for e in served] == [events.WITHHELD_ID] * 3, me
            assert [e["facts"]["note"] for e in served] == ["pin a personal credential"] * 3
            text = json.dumps(served)
            assert "shared-" not in text and "gone" not in text, me
        hidden = [*ids.values(), unregistered, *(i.split("/")[-1] for i in ids.values())]
        assert_filters_nothing(api, streams, before, me, hidden)


def test_a_reclaimed_slot_is_withheld_on_old_and_new_events(
    api: Api, streams: list[Stream]
) -> None:
    """personal-credential-identifiers-exposed (lead decision): one principal's personal slot
    is removed and claimed again, under the very same id, by another principal; a sealed use
    of the first principal's is recorded after the reclaim. The former owner, the new owner and
    an admin all see the marker on every Event, old and new, on both routes, including a
    stream opened before the reclaim; object_id naming the slot keeps nothing on either route,
    an already-open filtered stream included."""
    first, second = colliding(api, "reclaim")
    slot = register(api, first, "reused")
    assert personal(WS, second, "reused") == slot
    before = ledger_of(api)[-1]["seq"]
    old = append(api, "credential", slot, "add", {"note": f"pin {slot.split('/')[-1]!r}"})
    readers = (first, second, "admin")
    watching = {r: Stream(api, f"after_seq={before}", role=r) for r in readers}
    filtered = {r: Stream(api, f"after_seq={before}&object_id={slot}", role=r) for r in readers}
    streams.extend([*watching.values(), *filtered.values()])
    with api.db() as conn:
        conn.execute("DELETE FROM sortyard.model_credential WHERE id = %s", [slot])
        store.append_event(conn, WS, ACTOR, "credential", slot, "credential.removed", facts={})
    assert register(api, second, "reused") == slot
    new = append(api, "credential", slot, "add", {"note": f"pin {slot.split('/')[-1]!r}"})
    late_use = append(
        api, "credential", slot, "use", {"credential_id": slot, "note": f"used {slot}"}
    )
    for r in readers:
        listed = list_all(api, f"after_seq={before}", r)
        streamed = [d for _, d in watching[r].events(4)]
        for served in (listed, streamed):
            assert [e["seq"] for e in served] == [old, old + 1, new, late_use], r
            assert [e["object"]["id"] for e in served] == [events.WITHHELD_ID] * 4, r
            assert slot.split("/")[-1] not in json.dumps(served), r
        filtered[r].no_event(0.5)
        assert_filters_nothing(api, streams, before, r, [slot, slot.split("/")[-1]])
