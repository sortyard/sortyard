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
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from typing import Any

import pytest

from sortyard.api import auth
from tests.api_harness import WS, Api, role_binding, running_api
from tests.pg import requires_postgres

SPEC = {
    "outcome": "the backlog holds an entry",
    "acceptance": [{"test": "tests/test_api_backlog.py", "name": "it is created"}],
}


def entry(eid: str, project: str = "proj-a", **extra: Any) -> dict[str, Any]:
    return {"id": eid, "project_id": project, "title": f"Entry {eid}", "spec": SPEC, **extra}


@pytest.fixture(scope="module")
def api() -> Iterator[Api]:
    for handle in running_api():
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
            handle.tokens["a-operator"] = auth.issue_operator_token(conn, rb["id"]).token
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
    create(api, entry("gap-mover", "proj-b"))
    expected = ["gap-low", "gap-high"]
    # Every move goes just after gap-low, halving the gap each time, until it renumbers.
    for n in range(80):
        eid = "gap-mover" if n == 0 else f"gap-m{n}"
        if n:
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
    assert event[1] == {"reason": "duplicate of dr-0"}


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
