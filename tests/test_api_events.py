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
import threading
import time
from collections.abc import Iterator
from typing import Any

import jsonschema  # type: ignore[import-untyped]
import psycopg
import pytest
from referencing import Registry
from referencing.jsonschema import DRAFT202012

from sortyard.api import auth, events
from sortyard.kernel.ledger import Ledger
from tests.api_harness import ITEM, OTHER_WS, WS, Api, role_binding, running_api
from tests.kernel_db import enter
from tests.pg import requires_postgres

pytestmark = requires_postgres

SPEC = pathlib.Path(__file__).resolve().parent.parent / "spec"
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
