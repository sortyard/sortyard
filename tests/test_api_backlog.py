"""Acceptance: the backlog (SORTYARD-273, SY-DEC-021). Work is written down, ranked and read in
Sortyard before it is admitted, with no outside tracker.

- An entry is created open, at the bottom of its project's backlog, with `source` `native`
  unless the caller names one. Creating the same id again with the same body answers 200 with
  the same entry and writes nothing; with another body, 409. An id an item already has is
  refused.
- listBacklog lists a project's entries open first, in rank order, a page at a time, and keeps
  one state when asked.
- rankBacklogEntry moves an open entry before or after another open entry of its project, or to
  the top or the bottom; a run of moves into one gap renumbers and keeps one order.
- updateBacklogEntry changes an open entry's fields, never its id, project, source, rank or
  state. dropBacklogEntry needs a reason and keeps it; a dropped entry is neither changed nor
  ranked again.
- A token confined to a project (a grooming agent, a project-scoped operator) creates and acts
  in its own project only; a viewer reads and never writes; a grooming agent creates but does
  not rank, change or drop.
- Every write is in the audit log and on the ledger.
- admitBacklogEntry (SORTYARD-274) admits an open entry through admitItem's admission, as the
  item of the same id, and starts its workflow; the body may override lane, repository, base,
  risk tier and needs. A refusal answers the kernel's reasons and leaves the entry open; a
  second admit answers the same item; a dropped entry is not admitted. The backlog shows an
  admitted entry with its item's current state.
"""

from __future__ import annotations

import functools
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest

from sortyard.api import auth, handlers
from sortyard.kernel import capabilities
from sortyard.kernel.item import workflow_id
from sortyard.kernel.ledger import Ledger
from tests.api_harness import WS, Api, FakeStarts, role_binding, running_api
from tests.pg import requires_postgres
from tests.test_tracker_view import enter

LANE = capabilities.load(capabilities.example_text())
#: Every item workflow the service under test started (tenant, item, risk tier).
STARTS = FakeStarts()

SPEC = {
    "outcome": "the backlog holds an entry",
    "runner": "local-agent",
    "acceptance": [{"test": "tests/test_api_backlog.py", "name": "it is created"}],
}


def entry(eid: str, project: str = "proj-a", **extra: Any) -> dict[str, Any]:
    return {"id": eid, "project_id": project, "title": f"Entry {eid}", "spec": SPEC, **extra}


@pytest.fixture(scope="module")
def api() -> Iterator[Api]:
    for handle in running_api(kernel=handlers.Kernel({LANE.name: LANE}, STARTS)):
        handle.insert(
            "operator",
            {
                "id": "op-a-operator",
                "workspace_id": WS,
                "subject": "oidc|a-operator",
                "display_name": "a-operator",
                "state": "active",
            },
        )
        rb = role_binding("rb-a-operator", "operator", "op-a-operator", "operator")
        rb["scope"] = {"kind": "project", "ref": "proj-a"}
        handle.insert("role_binding", rb)
        with handle.db() as conn:
            handle.tokens["a-operator"] = auth.issue_operator_token(
                conn, rb["id"], on_behalf_of="test-operator"
            ).token
        yield handle


def create(api: Api, body: dict[str, Any], role: str = "operator") -> Any:
    r = api.ws("POST", "/backlog", role, body)
    assert r.status == 201, r.body
    return r.body


def order(api: Api, project: str, **query: str) -> list[str]:
    q = "&".join(f"{k}={v}" for k, v in {"state": "open", **query}.items())
    r = api.ws("GET", f"/projects/{project}/backlog?{q}", "viewer")
    assert r.status == 200, r.body
    return [each["id"] for each in r.body["items"]]


def rank(api: Api, eid: str, body: dict[str, str], role: str = "operator") -> Any:
    return api.ws("POST", f"/backlog/{eid}/rank", role, body)


def trail(api: Api, eid: str) -> tuple[list[str], list[str]]:
    """The audit-log actions and the ledger transitions recorded for an entry, oldest first."""
    with api.db() as conn:
        audits = conn.execute(
            "SELECT doc ->> 'action' FROM sortyard.audit_log"
            " WHERE doc -> 'object' ->> 'kind' = 'backlog_entry' AND doc -> 'object' ->> 'id' = %s"
            " ORDER BY doc ->> 'ts'",
            [eid],
        ).fetchall()
        events = conn.execute(
            "SELECT transition FROM sortyard.event"
            " WHERE object_kind = 'backlog_entry' AND object_id = %s ORDER BY seq",
            [eid],
        ).fetchall()
    return [row[0] for row in audits], [row[0] for row in events]


@requires_postgres
def test_create_puts_an_open_entry_at_the_bottom(api: Api) -> None:
    first = create(api, entry("bl-create-1", "proj-b"))
    assert first["state"] == "open"
    assert first["source"] == "native"
    assert first["drop_reason"] is None
    assert first["lane"] is None and first["blocked_by"] == []
    second = create(
        api,
        entry(
            "bl-create-2",
            "proj-b",
            source="plane:WALWARDEN-12",
            lane="example",
            repository="example/app",
            base="main",
            risk_tier="low",
            blocked_by=["bl-create-1", "item-1", "bl-create-1"],
        ),
    )
    assert second["source"] == "plane:WALWARDEN-12"
    assert second["blocked_by"] == ["bl-create-1", "item-1"]
    assert second["rank"] > first["rank"]
    assert order(api, "proj-b") == ["bl-create-1", "bl-create-2"]
    got = api.ws("GET", "/backlog/bl-create-2", "viewer")
    assert got.status == 200 and got.body == second
    assert trail(api, "bl-create-2") == (["create"], ["create"])


@requires_postgres
def test_create_refuses_bad_bodies(api: Api) -> None:
    for body, status in (
        ({"id": "bl-bad", "project_id": "proj-a", "title": "x"}, 422),  # no spec
        (entry("bl-bad", spec="not an object"), 422),
        (entry("bl-bad", lane=""), 422),
        (entry("bl-bad", blocked_by=["bl-bad"]), 422),
        (entry("bl-bad", state="admitted"), 422),
        (entry("bl-bad", rank=1), 422),
        (entry("bad..id"), 422),  # not a branch name
        (entry("bl-bad", "proj-missing"), 422),
        (entry("item-1"), 409),  # an item has the id
    ):
        r = api.ws("POST", "/backlog", "operator", body)
        assert r.status == status, (body, r.body)
    assert api.ws("GET", "/backlog/bl-bad", "viewer").status == 404


@requires_postgres
def test_create_again_is_idempotent_and_a_different_body_conflicts(api: Api) -> None:
    body = entry("bl-idem", lane="example")
    first = create(api, body)
    again = api.ws("POST", "/backlog", "grooming-agent", body)
    assert again.status == 200, again.body
    assert again.body == first
    # Ranked meanwhile: the same body still answers the entry as it now is.
    create(api, entry("bl-idem-next"))
    assert rank(api, "bl-idem", {"to": "bottom"}).status == 200
    moved = api.ws("POST", "/backlog", "operator", body)
    assert moved.status == 200 and moved.body["rank"] != first["rank"]
    for different in (
        {**body, "title": "Another title"},
        {**body, "lane": None},
        {**body, "source": "plane:X-1"},
        {k: v for k, v in body.items() if k != "lane"},
    ):
        r = api.ws("POST", "/backlog", "operator", different)
        assert r.status == 409, (different, r.body)
        assert r.body["reason_code"] == "different"
    assert trail(api, "bl-idem")[1] == ["create", "rank"]


@requires_postgres
def test_create_again_is_compared_with_the_body_it_was_created_with(api: Api) -> None:
    body = entry("bl-edited", title="Original", lane="example")
    create(api, body)
    changed = api.ws("PATCH", "/backlog/bl-edited", "operator", {"title": "Renamed", "lane": None})
    assert changed.status == 200, changed.body
    retry = api.ws("POST", "/backlog", "operator", body)
    assert retry.status == 200, retry.body
    assert retry.body == changed.body, "the retry answers the entry as it is now"
    as_now = api.ws("POST", "/backlog", "operator", {**body, "title": "Renamed", "lane": None})
    assert as_now.status == 409, as_now.body
    assert as_now.body["reason_code"] == "different"
    assert trail(api, "bl-edited")[1] == ["create", "update"]


@requires_postgres
def test_list_is_open_entries_in_rank_order_paged_and_filtered(api: Api) -> None:
    ids = [f"bl-list-{n}" for n in range(5)]
    for eid in ids:
        create(api, entry(eid, "proj-b", title=eid))
    assert api.ws("POST", "/backlog/bl-list-0/drop", "operator", {"reason": "gone"}).status == 200
    listed = api.ws("GET", "/projects/proj-b/backlog?limit=2", "viewer")
    assert listed.status == 200
    seen = [each["id"] for each in listed.body["items"]]
    cursor = listed.body["next_cursor"]
    while cursor:
        page = api.ws("GET", f"/projects/proj-b/backlog?limit=2&cursor={cursor}", "viewer")
        seen += [each["id"] for each in page.body["items"]]
        cursor = page.body["next_cursor"]
    mine = [each for each in seen if each.startswith("bl-list-")]
    assert mine == [*ids[1:], "bl-list-0"], "open entries first, in rank order; dropped after"
    assert seen.index("bl-list-0") > max(seen.index(each) for each in ids[1:])
    assert order(api, "proj-b", state="dropped") == ["bl-list-0"]
    assert api.ws("GET", "/projects/proj-b/backlog?state=nonsense", "viewer").status == 400
    assert api.ws("GET", "/projects/proj-none/backlog", "viewer").body["items"] == []


@requires_postgres
def test_rank_before_after_top_and_bottom(api: Api) -> None:
    for eid in ("rk-a", "rk-b", "rk-c", "rk-d"):
        create(api, entry(eid, "proj-b"))
    base = [each for each in order(api, "proj-b") if not each.startswith("rk-")]

    def mine() -> list[str]:
        return [each for each in order(api, "proj-b") if each.startswith("rk-")]

    assert mine() == ["rk-a", "rk-b", "rk-c", "rk-d"]
    r = rank(api, "rk-d", {"before": "rk-b"})
    assert r.status == 200, r.body
    assert mine() == ["rk-a", "rk-d", "rk-b", "rk-c"]
    assert rank(api, "rk-a", {"after": "rk-c"}).status == 200
    assert mine() == ["rk-d", "rk-b", "rk-c", "rk-a"]
    assert rank(api, "rk-c", {"to": "top"}).status == 200
    assert order(api, "proj-b")[0] == "rk-c"
    assert rank(api, "rk-c", {"to": "bottom"}).status == 200
    assert order(api, "proj-b")[-1] == "rk-c"
    assert mine() == ["rk-d", "rk-b", "rk-a", "rk-c"]
    assert [each for each in order(api, "proj-b") if not each.startswith("rk-")] == base
    # Refusals: no anchor, itself, another project's entry, a dropped one, bad bodies.
    for body in ({"before": "rk-missing"}, {"before": "rk-d"}):
        r = rank(api, "rk-d", body)
        assert r.status == 409 and r.body["reason_code"] == "anchor", r.body
    create(api, entry("rk-gone", "proj-b"))
    assert api.ws("POST", "/backlog/rk-gone/drop", "operator", {"reason": "gone"}).status == 200
    for body in ({"before": "rk-gone"}, {"after": "rk-gone"}):
        r = rank(api, "rk-d", body)
        assert r.status == 409 and r.body["reason_code"] == "anchor", r.body
    assert mine() == ["rk-d", "rk-b", "rk-a", "rk-c"]
    create(api, entry("rk-other", "proj-a"))
    assert rank(api, "rk-d", {"before": "rk-other"}).body["reason_code"] == "anchor"
    for body in ({}, {"to": "middle"}, {"before": "rk-b", "after": "rk-a"}, {"over": "x"}):
        assert rank(api, "rk-d", body).status == 422, body
    assert mine() == ["rk-d", "rk-b", "rk-a", "rk-c"]
    events = trail(api, "rk-c")[1]
    assert events == ["create", "rank", "rank"]


@requires_postgres
def test_moves_into_one_gap_renumber_and_keep_one_order(api: Api) -> None:
    create(api, entry("gap-low", "proj-b"))
    create(api, entry("gap-high", "proj-b"))
    # The gap is closed to less than a midpoint's room, as a long run of moves into it leaves it
    # (each halves it): the next move into it renumbers first.
    with api.db() as conn:
        conn.execute(
            "UPDATE sortyard.backlog_entry SET rank = (SELECT rank FROM sortyard.backlog_entry"
            " WHERE id = 'gap-low') + %s WHERE id = 'gap-high'",
            [handlers.RANK_MIN_GAP / 2],
        )
    expected = ["gap-low", "gap-high"]
    for n in range(3):
        eid = f"gap-m{n}"
        create(api, entry(eid, "proj-b"))
        assert rank(api, eid, {"after": "gap-low"}).status == 200
        expected.insert(1, eid)
    assert [each for each in order(api, "proj-b", limit="500") if each.startswith("gap-")] == (
        expected
    )
    with api.db() as conn:
        renumbered = conn.execute(
            "SELECT count(*) FROM sortyard.event WHERE object_kind = 'backlog_entry'"
            " AND transition = 'rank' AND doc -> 'facts' ? 'renumbered'"
        ).fetchone()
    assert renumbered is not None and renumbered[0] >= 1


@requires_postgres
def test_concurrent_moves_keep_one_total_order(api: Api) -> None:
    ids = [f"cc-{n}" for n in range(8)]
    for eid in ids:
        create(api, entry(eid, "proj-b"))
    errors: list[Any] = []

    def move(eid: str) -> None:
        r = rank(api, eid, {"to": "top"})
        if r.status != 200:
            errors.append(r.body)

    threads = [threading.Thread(target=move, args=(eid,)) for eid in ids]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    with api.db() as conn:
        ranks = conn.execute(
            "SELECT rank FROM sortyard.backlog_entry WHERE id = ANY(%s)", [ids]
        ).fetchall()
    assert len({row[0] for row in ranks}) == len(ids), "every move took its own place"
    assert sorted(each for each in order(api, "proj-b")[: len(ids)]) == sorted(ids)


@requires_postgres
def test_update_changes_an_open_entry_only(api: Api) -> None:
    create(api, entry("up-1", lane="example", blocked_by=["item-1"]))
    r = api.ws(
        "PATCH",
        "/backlog/up-1",
        "operator",
        {"title": "Renamed", "lane": None, "repository": "example/app", "blocked_by": []},
    )
    assert r.status == 200, r.body
    assert r.body["title"] == "Renamed"
    assert r.body["lane"] is None and r.body["repository"] == "example/app"
    assert r.body["blocked_by"] == []
    assert r.body["updated_at"] >= r.body["created_at"]
    managed: list[dict[str, Any]] = [{"state": "dropped"}, {"rank": 1}, {"project_id": "b"}]
    for patch in [*managed, {"source": "x"}]:
        refused = api.ws("PATCH", "/backlog/up-1", "operator", patch)
        assert refused.status == 409, (patch, refused.body)
        assert refused.body["reason_code"] == "managed_field"
    malformed: list[dict[str, Any]] = [{}, {"title": ""}, {"spec": []}, {"blocked_by": ["up-1"]}]
    for patch in malformed:
        assert api.ws("PATCH", "/backlog/up-1", "operator", patch).status == 422, patch
    assert api.ws("PATCH", "/backlog/up-missing", "operator", {"title": "x"}).status == 404
    assert api.ws("POST", "/backlog/up-1/drop", "operator", {"reason": "done"}).status == 200
    late = api.ws("PATCH", "/backlog/up-1", "operator", {"title": "Too late"})
    assert late.status == 409 and late.body["reason_code"] == "state"
    assert trail(api, "up-1") == (["create", "update", "update"], ["create", "update", "drop"])


@requires_postgres
def test_drop_needs_a_reason_and_keeps_it(api: Api) -> None:
    create(api, entry("dr-1"))
    for body in ({}, {"reason": ""}, {"reason": "x", "extra": 1}):
        assert api.ws("POST", "/backlog/dr-1/drop", "operator", body).status == 422, body
    r = api.ws("POST", "/backlog/dr-1/drop", "admin", {"reason": "duplicate of dr-0"})
    assert r.status == 200, r.body
    assert r.body["state"] == "dropped"
    assert r.body["drop_reason"] == "duplicate of dr-0"
    again = api.ws("POST", "/backlog/dr-1/drop", "operator", {"reason": "again"})
    assert again.status == 409 and again.body["reason_code"] == "state"
    assert rank(api, "dr-1", {"to": "top"}).status == 409
    assert "dr-1" not in order(api, "proj-a")
    with api.db() as conn:
        row = conn.execute(
            "SELECT doc ->> 'reason' FROM sortyard.audit_log"
            " WHERE doc -> 'object' ->> 'id' = 'dr-1' AND doc ->> 'action' = 'update'"
        ).fetchone()
        event = conn.execute(
            "SELECT doc -> 'transition', doc -> 'facts' FROM sortyard.event"
            " WHERE object_kind = 'backlog_entry' AND object_id = 'dr-1' AND transition = 'drop'"
        ).fetchone()
    assert row is not None and row[0] == "duplicate of dr-0"
    assert event is not None and event[0] == {"name": "drop", "from": "open", "to": "dropped"}
    # The admin token is a break-glass operator token (SY-DEC-028 (4).3): its Event carries the
    # flag beside the drop's own facts.
    assert event[1] == {"reason": "duplicate of dr-0", "break_glass": True}


@requires_postgres
def test_writes_are_refused_outside_the_token_scope(api: Api) -> None:
    create(api, entry("sc-b", "proj-b"))
    create(api, entry("sc-a", "proj-a"))
    # A grooming agent and a project-scoped operator act in proj-a only.
    for role in ("grooming-agent", "a-operator"):
        r = api.ws("POST", "/backlog", role, entry(f"sc-{role}", "proj-b"))
        assert r.status == 403, (role, r.body)
        assert r.body["reason_code"] == "project_scope"
        assert api.ws("GET", "/backlog/sc-b", role).status == 403
        assert api.ws("GET", "/projects/proj-b/backlog", role).status == 403
        assert api.ws("GET", "/backlog/sc-a", role).status == 200
    assert api.ws("POST", "/backlog", "grooming-agent", entry("sc-groom")).status == 201
    # A grooming token confined to no project creates nowhere.
    wide = api.issue("grooming-agent")
    assert wide.status == 201, wide.body
    for project in ("proj-a", "proj-b"):
        r = api.call(
            "POST",
            f"/v1/workspaces/{WS}/backlog",
            body=entry(f"sc-wide-{project}", project),
            token=wide.body["token"],
        )
        assert r.status == 403, (project, r.body)
        assert r.body["reason_code"] == "project_scope"
    assert api.ws("GET", "/backlog/sc-wide-proj-a", "viewer").status == 404
    scoped = api.call("POST", f"/v1/workspaces/{WS}/backlog/sc-b/rank", "a-operator", {"to": "top"})
    assert scoped.status == 403
    assert api.ws("POST", "/backlog/sc-b/drop", "a-operator", {"reason": "x"}).status == 403
    assert api.ws("PATCH", "/backlog/sc-b", "a-operator", {"title": "x"}).status == 403
    assert rank(api, "sc-a", {"to": "top"}, "a-operator").status == 200
    # A grooming agent creates; it does not rank, change or drop. A viewer only reads.
    assert rank(api, "sc-a", {"to": "top"}, "grooming-agent").status == 403
    assert api.ws("PATCH", "/backlog/sc-a", "grooming-agent", {"title": "x"}).status == 403
    assert api.ws("POST", "/backlog/sc-a/drop", "grooming-agent", {"reason": "x"}).status == 403
    assert api.ws("POST", "/backlog", "viewer", entry("sc-viewer")).status == 403
    assert rank(api, "sc-a", {"to": "top"}, "viewer").status == 403
    # Another workspace's token never reaches this one.
    other = api.call("GET", "/v1/workspaces/ws-b/backlog/sc-a", "viewer")
    assert other.status == 403
    assert api.ws("GET", "/backlog/sc-b", "viewer").body["state"] == "open"


def admit(api: Api, eid: str, body: Any = None, role: str = "operator") -> Any:
    return api.ws("POST", f"/backlog/{eid}/admit", role, body)


@requires_postgres
def test_admit_creates_the_item_and_starts_its_workflow(api: Api) -> None:
    create(api, entry("ad-1", lane="example", blocked_by=["item-1"], risk_tier="low"))
    r = admit(api, "ad-1", {"repository": "example/app", "needs": ["secret:EXAMPLE_DEPLOY_TOKEN"]})
    assert r.status == 201, r.body
    assert r.body["item"] == {
        "id": "ad-1",
        "project_id": "proj-a",
        "lane": "example",
        "repository": "example/app",
        "base": "main",
        "needs": ["secret:EXAMPLE_DEPLOY_TOKEN"],
        "blocked_by": ["item-1"],
        "workflow_id": workflow_id(WS, "ad-1"),
    }
    assert r.body["entry"]["state"] == "admitted"
    assert r.body["entry"]["item_id"] == "ad-1"
    assert (WS, "ad-1", "low") in STARTS.started
    item = api.ws("GET", "/items/ad-1", "viewer")
    assert item.status == 200 and item.body["spec"] == SPEC
    assert trail(api, "ad-1") == (["create", "update"], ["create", "admit"])
    with api.db() as conn:
        facts = conn.execute(
            "SELECT doc -> 'facts' FROM sortyard.event"
            " WHERE object_kind = 'backlog_entry' AND object_id = 'ad-1' AND transition = 'admit'"
        ).fetchone()
        entry_audit = conn.execute(
            "SELECT doc -> 'before' ->> 'state', doc -> 'after' ->> 'state' FROM sortyard.audit_log"
            " WHERE doc -> 'object' ->> 'kind' = 'backlog_entry'"
            "   AND doc -> 'object' ->> 'id' = 'ad-1' AND doc ->> 'action' = 'update'"
        ).fetchone()
    # The admitting token is a break-glass operator token (SY-DEC-028 (4).3): the Event carries
    # the flag beside the admission's own facts.
    assert facts is not None and facts[0] == {
        "item_id": "ad-1",
        "item": r.body["item"],
        "warnings": [],  # what admission warned of (sy-admission-checks-warn): nothing here
        "break_glass": True,
    }
    assert entry_audit == ("open", "admitted")
    with api.db() as conn:
        audited = conn.execute(
            "SELECT count(*) FROM sortyard.audit_log"
            ' WHERE doc -> \'object\' = \'{"kind": "item", "id": "ad-1"}\'::jsonb'
            " AND doc ->> 'action' <> 'read'"  # the getItem above is audited as a read
        ).fetchone()
    assert audited is not None and audited[0] == 1
    # Admitted: neither changed, ranked nor dropped any more.
    assert api.ws("PATCH", "/backlog/ad-1", "operator", {"title": "x"}).status == 409
    assert api.ws("POST", "/backlog/ad-1/drop", "operator", {"reason": "x"}).status == 409


@requires_postgres
def test_a_refused_admission_keeps_the_entry_open(api: Api) -> None:
    create(api, entry("ad-refused", lane="example", blocked_by=["no-such-item"]))
    before = api.ws("GET", "/backlog/ad-refused", "viewer").body
    r = admit(api, "ad-refused", {"repository": "example/app", "lane": "no-such-lane"})
    assert r.status == 422, r.body
    assert r.body["reason_code"] == "admission" and len(r.body["reasons"]) >= 2
    missing = admit(api, "ad-refused", {"lane": "example"})  # no repository anywhere
    assert missing.status == 422, missing.body
    assert admit(api, "ad-refused", {"title": "not overridable"}).status == 422
    for nulled in ({"risk_tier": None}, {"base": None}, {"lane": ""}, {"needs": [1]}):
        r = admit(api, "ad-refused", {"repository": "example/app", **nulled})
        assert r.status == 422 and r.body["reason_code"] == "invalid", (nulled, r.body)
    assert api.ws("GET", "/backlog/ad-refused", "viewer").body == before
    assert api.ws("GET", "/items/ad-refused", "viewer").status == 404
    assert not [s for s in STARTS.started if s[1] == "ad-refused"]
    assert trail(api, "ad-refused")[1] == ["create"]


@requires_postgres
def test_a_second_admit_answers_the_same_item(api: Api) -> None:
    create(api, entry("ad-twice", lane="example", repository="example/app", blocked_by=["item-1"]))
    # Asked with the repository need spelled out: admission stores it once; the answer keeps
    # what was asked, on the first call and on a retry alike.
    needs = ["repository:example/app", "secret:EXAMPLE_DEPLOY_TOKEN"]
    first = admit(api, "ad-twice", {"needs": needs})
    assert first.status == 201, first.body
    assert first.body["item"]["needs"] == needs
    assert first.body["item"]["blocked_by"] == ["item-1"]
    again = admit(api, "ad-twice", {"base": "ignored"})
    assert again.status == 200, again.body
    assert again.body["item"] == first.body["item"]
    assert again.body["entry"]["state"] == "admitted"
    assert [s for s in STARTS.started if s[1] == "ad-twice"] == [(WS, "ad-twice", "medium")]
    assert trail(api, "ad-twice")[1] == ["create", "admit"]


@requires_postgres
def test_an_entry_whose_item_was_admitted_already_moves_to_admitted(api: Api) -> None:
    create(api, entry("ad-pre", lane="example", repository="example/app"))
    same = {
        "id": "ad-pre",
        "project_id": "proj-a",
        "title": "Entry ad-pre",
        "lane": "example",
        "repository": "example/app",
        "spec": SPEC,
    }
    assert api.ws("POST", "/items", "operator", same).status == 201
    r = admit(api, "ad-pre")
    assert r.status == 201, r.body
    assert r.body["entry"]["state"] == "admitted"
    assert admit(api, "ad-pre").status == 200


@requires_postgres
def test_a_dropped_entry_is_not_admitted(api: Api) -> None:
    create(api, entry("ad-dropped", lane="example", repository="example/app"))
    assert api.ws("POST", "/backlog/ad-dropped/drop", "operator", {"reason": "no"}).status == 200
    r = admit(api, "ad-dropped")
    assert r.status == 409 and r.body["reason_code"] == "state", r.body
    assert api.ws("GET", "/items/ad-dropped", "viewer").status == 404
    # Only admin and operator admit, in their scope.
    create(api, entry("ad-scope", "proj-b", lane="example", repository="example/app"))
    for role in ("viewer", "grooming-agent", "conductor", "a-operator"):
        assert admit(api, "ad-scope", role=role).status == 403, role
    assert api.ws("GET", "/backlog/ad-scope", "viewer").body["state"] == "open"


@requires_postgres
def test_the_backlog_shows_an_admitted_entry_with_its_item_state(api: Api) -> None:
    create(api, entry("ad-state", "proj-b", lane="example", repository="example/app"))
    create(api, entry("ad-open", "proj-b"))
    assert admit(api, "ad-state").status == 201
    shown = api.ws("GET", "/backlog/ad-state", "viewer").body
    assert (shown["item_id"], shown["item_state"], shown["item_state_kind"]) == (
        "ad-state",
        None,
        None,
    ), "no state before the workflow records one"
    ledger = Ledger(functools.partial(psycopg.connect, api.conninfo))
    enter(ledger, "ad-state", 1, "admitted", datetime.now(UTC))
    listed = api.ws("GET", "/projects/proj-b/backlog?state=admitted", "viewer").body["items"]
    (row,) = [each for each in listed if each["id"] == "ad-state"]
    assert (row["item_id"], row["item_state"], row["item_state_kind"]) == (
        "ad-state",
        "admitted",
        "queue",
    )
    still_open = api.ws("GET", "/backlog/ad-open", "viewer").body
    assert (still_open["item_id"], still_open["item_state"]) == (None, None)


@requires_postgres
def test_an_entry_keeps_its_declared_needs_and_a_plain_admit_lists_them(api: Api) -> None:
    """estate-gitops#389 review: an entry keeps the needs its item declares (as declared,
    without repeats), an update replaces them, and an admission with no body lists them, as an
    admission whose body names them does; a body's `needs` still takes their place."""
    needs = ["secret:EXAMPLE_DEPLOY_TOKEN", "service:cluster-api"]
    made = create(
        api,
        entry("nd-1", lane="example", repository="example/app", needs=[*needs, needs[0]]),
    )
    assert made["needs"] == needs
    assert api.ws("GET", "/backlog/nd-1", "viewer").body["needs"] == needs
    for bad in ([1], [""], "service:cluster-api"):
        r = api.ws("PATCH", "/backlog/nd-1", "operator", {"needs": bad})
        assert r.status == 422, (bad, r.body)
    plain = admit(api, "nd-1")
    assert plain.status == 201, plain.body
    assert plain.body["item"]["needs"] == needs
    create(api, entry("nd-2", lane="example", repository="example/app", needs=needs))
    changed = api.ws("PATCH", "/backlog/nd-2", "operator", {"needs": ["service:artifact-store"]})
    assert changed.status == 200 and changed.body["needs"] == ["service:artifact-store"]
    named = admit(api, "nd-2", {"needs": ["secret:EXAMPLE_REGISTRY_PASSWORD"]})
    assert named.status == 201, named.body
    assert named.body["item"]["needs"] == ["secret:EXAMPLE_REGISTRY_PASSWORD"]


@requires_postgres
def test_a_create_from_before_entries_kept_needs_still_compares_equal(api: Api) -> None:
    """Needs count in the create's comparison only when there are some: a filer that files the
    same body as before (no needs) gets the entry it made, and one with needs is another body."""
    body = entry("nd-old", lane="example")
    first = create(api, body)
    assert first["needs"] == []
    assert api.ws("POST", "/backlog", "operator", {**body, "needs": []}).status == 200
    other = api.ws("POST", "/backlog", "operator", {**body, "needs": ["service:cluster-api"]})
    assert other.status == 409 and other.body["reason_code"] == "different", other.body


@requires_postgres
def test_an_entry_from_before_0037_is_re_filed_as_the_same_body(api: Api) -> None:
    """Migration 0037 gave entries made before it an empty `needs`; their stored hash is the one
    the release before computed (no `needs` key), so the same body filed again answers 200."""
    from sortyard.api import store

    body = entry("nd-legacy", lane="example")
    asked = {
        "project_id": "proj-a",
        "source": "native",
        "blocked_by": [],
        "lane": "example",
        "repository": None,
        "base": None,
        "risk_tier": None,
        "title": body["title"],
        "spec": body["spec"],
    }
    legacy_hash = store.content_hash({"id": "nd-legacy", **asked})
    with api.db() as conn:  # as the release before 0037 inserted it: no needs column named
        conn.execute(
            "INSERT INTO sortyard.backlog_entry (workspace_id, id, project_id, title, spec, lane,"
            " repository, base, risk_tier, blocked_by, rank, source, created_hash)"
            " VALUES (%s, 'nd-legacy', 'proj-a', %s, %s, 'example', NULL, NULL, NULL, '{}',"
            " 99999, 'native', %s)",
            [WS, body["title"], psycopg.types.json.Jsonb(body["spec"]), legacy_hash],
        )
    again = api.ws("POST", "/backlog", "operator", body)
    assert again.status == 200, again.body
    assert again.body["needs"] == []
