"""Acceptance (sy-definitions-follow-default): a scope that adopted a copy of a table or policy
can go back to following the image's shipped default, so a later release's default reaches it
with no re-adoption.

- A project that adopted a copy and then adopts `{"follow": "default"}` gets the shipped default
  at its next admission; another project's adoption is untouched.
- A workspace that follows the default, with a project that holds its own version, resolves the
  project's version for that project and the default for the rest.
- The version list shows the follow-default version with who adopted it and why; adopting a text
  again later works as before.
- Items already admitted keep the record they were pinned to.

A new release's default is stood in for by the image's text changing under the running service
(`definitions.image_text`): what follows it gets the new one, a copy keeps the old.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest

from sortyard import definitions as d
from sortyard.api import handlers
from sortyard.kernel import states
from tests.api_harness import WS, Api, FakeStarts, running_api
from tests.fake_kernel_api import Contract
from tests.kernel_db import SPEC
from tests.pg import requires_postgres
from tests.worker_harness import LANE

CONTRACT = Contract()
TABLE = states.shipped_text()
CHECKING = '[states.checking]\nowner = "ci-adapter"\nprobe = true\nlimit = '
assert CHECKING + '"10m"' in TABLE
THIRTY = TABLE.replace(CHECKING + '"10m"', CHECKING + '"30m"', 1)
#: The next release's shipped table, as the running service will read it.
NEXT = TABLE.replace(CHECKING + '"10m"', CHECKING + '"20m"', 1)
BASE = "/definitions/state-table"
FOLLOW = {"follow": "default"}


@pytest.fixture
def starts() -> FakeStarts:
    return FakeStarts()


@pytest.fixture
def api(starts: FakeStarts) -> Iterator[Api]:
    kernel = handlers.Kernel({LANE.name: LANE}, starts)
    yield from running_api(kernel=kernel)


@pytest.fixture
def release(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Ship `NEXT` as the image's table from now on: the next release, installed."""
    shipped = d.image_text

    def ship() -> None:
        monkeypatch.setattr(
            d, "image_text", lambda kind: NEXT if kind == d.STATE_TABLE else shipped(kind)
        )

    return ship


def admit(api: Api, item: str, project: str = "proj-a") -> None:
    asked = {
        "id": item,
        "project_id": project,
        "title": item,
        "lane": LANE.name,
        "repository": "walwarden/app",
        "spec": SPEC,
    }
    reply = api.ws("POST", "/items", "operator", asked)
    assert reply.status == 201, reply.body


def adopt(api: Api, asked: dict[str, Any], project: str | None = None, status: int = 201) -> Any:
    body = {**asked, **({"project_id": project} if project else {})}
    reply = api.ws("POST", f"{BASE}/versions", "operator", body)
    assert reply.status == status, reply.body
    found = CONTRACT.find("POST", f"/v1/workspaces/{WS}{BASE}/versions")
    assert found is not None
    errors = CONTRACT.response_errors(found[0], reply.status, "application/json", reply.body)
    assert errors == [], errors
    return reply.body


def read(api: Api, path: str, operation: str) -> Any:
    reply = api.ws("GET", path, "viewer")
    assert reply.status == 200, reply.body
    found = CONTRACT.find("GET", f"/v1/workspaces/{WS}{path.split('?')[0]}")
    assert found is not None and found[0].id == operation, path
    errors = CONTRACT.response_errors(found[0], 200, "application/json", reply.body)
    assert errors == [], errors
    return reply.body


def checking(starts: FakeStarts, item: str) -> timedelta | None:
    limit = starts.tables[item].states["checking"].limit
    assert limit is not None
    return limit.duration


def pin(api: Api, item: str) -> dict[str, Any]:
    found: dict[str, Any] = read(api, f"/items/{item}/timeline", "getItemTimeline")
    table: dict[str, Any] = found["definitions"]["state-table"]
    return table


@requires_postgres
def test_a_project_that_follows_the_default_gets_the_next_release_and_another_keeps_its_copy(
    api: Api, starts: FakeStarts, release: Any
) -> None:
    adopt(api, {"text": THIRTY}, project="proj-a")
    adopt(api, {"text": THIRTY}, project="proj-b")
    admit(api, "ITEM-A1")
    assert checking(starts, "ITEM-A1") == timedelta(minutes=30)
    followed = adopt(api, {**FOLLOW, "reason": "back to the shipped table"}, project="proj-a")
    assert followed["version"] == 2 and followed["follow"] == "default"
    assert followed["scope"] == "project" and followed["text"] == ""
    # The same request again adopts nothing.
    again = adopt(api, {**FOLLOW, "reason": "back to the shipped table"}, "proj-a", status=200)
    assert again["version"] == 2
    admit(api, "ITEM-A2")
    assert checking(starts, "ITEM-A2") == timedelta(minutes=10)
    assert states.to_record(starts.tables["ITEM-A2"]) == states.to_record(states.shipped())
    assert pin(api, "ITEM-A2") == {
        "kind": "state-table",
        "scope": "default",
        "project_id": None,
        "version": None,
    }
    # The next release ships another table: the follower gets it with no adoption.
    release()
    admit(api, "ITEM-A3")
    assert checking(starts, "ITEM-A3") == timedelta(minutes=20)
    effective = read(api, f"{BASE}?project_id=proj-a", "getEffectiveDefinition")
    assert effective["scope"] == "default" and effective["text"] == NEXT
    assert effective["followed_by"]["version"] == 2
    assert effective["followed_by"]["reason"] == "back to the shipped table"
    # Another project's adoption is untouched.
    admit(api, "ITEM-B1", project="proj-b")
    assert checking(starts, "ITEM-B1") == timedelta(minutes=30)
    assert pin(api, "ITEM-B1")["scope"] == "project"
    # Items already admitted keep the record they were pinned to.
    assert pin(api, "ITEM-A1") == {
        "kind": "state-table",
        "scope": "project",
        "project_id": "proj-a",
        "version": 1,
    }
    # Its workflow started on the record it was pinned to, and the A2 item on the old default.
    assert checking(starts, "ITEM-A1") == timedelta(minutes=30)
    assert states.to_record(starts.tables["ITEM-A2"]) == states.to_record(states.shipped())


@requires_postgres
def test_a_following_workspace_with_a_project_of_its_own(
    api: Api, starts: FakeStarts, release: Any
) -> None:
    adopt(api, {"text": THIRTY})
    adopt(api, FOLLOW)
    adopt(api, {"text": THIRTY}, project="proj-a")
    release()
    admit(api, "ITEM-A")
    admit(api, "ITEM-B", project="proj-b")
    assert checking(starts, "ITEM-A") == timedelta(minutes=30)
    assert checking(starts, "ITEM-B") == timedelta(minutes=20)
    assert pin(api, "ITEM-A")["scope"] == "project"
    assert pin(api, "ITEM-B")["scope"] == "default"
    workspace = read(api, BASE, "getEffectiveDefinition")
    assert workspace["text"] == NEXT
    assert workspace["followed_by"]["scope"] == "workspace"
    assert workspace["followed_by"]["version"] == 2
    project_b = read(api, f"{BASE}?project_id=proj-b", "getEffectiveDefinition")
    assert project_b["text"] == NEXT and project_b["followed_by"]["scope"] == "workspace"
    project_a = read(api, f"{BASE}?project_id=proj-a", "getEffectiveDefinition")
    assert project_a["text"] == THIRTY and project_a["followed_by"] is None


@requires_postgres
def test_the_version_list_shows_who_followed_and_why_and_a_text_adopts_again(
    api: Api, starts: FakeStarts
) -> None:
    adopt(api, {"text": THIRTY}, project="proj-a")
    adopt(api, {**FOLLOW, "reason": "track the release"}, project="proj-a")
    listed = read(api, f"{BASE}/versions?project_id=proj-a", "listDefinitionVersions")["items"]
    assert [v["version"] for v in listed] == [2, 1]
    follow = listed[0]
    assert follow["follow"] == "default" and follow["text"] == ""
    assert follow["adopted_by"] == {"kind": "operator", "id": "op-operator"}
    assert follow["reason"] == "track the release" and follow["adopted_at"]
    assert listed[1]["follow"] is None and listed[1]["text"] == THIRTY
    one = read(api, f"{BASE}/versions/2?project_id=proj-a", "getDefinitionVersion")
    assert one["follow"] == "default"
    # Its audit entry and ledger Event, as for any adoption.
    with api.db() as conn:
        for table in ("audit_log", "event"):
            count = conn.execute(
                f"SELECT count(*) FROM sortyard.{table} WHERE doc -> 'object' ->> 'id' = %s",
                ("state-table/project/proj-a",),
            ).fetchone()
            assert count == (2,), table
        facts = conn.execute(
            "SELECT doc FROM sortyard.event WHERE doc -> 'object' ->> 'id' = %s"
            " ORDER BY doc ->> 'sequence' DESC",
            ("state-table/project/proj-a",),
        ).fetchall()
    assert any("default" in str(doc) and "follow" in str(doc) for (doc,) in facts)
    # Adopting a text later works as before.
    back = adopt(api, {"text": THIRTY}, project="proj-a")
    assert back["version"] == 3 and back["follow"] is None and back["text"] == THIRTY
    admit(api, "ITEM-A")
    assert checking(starts, "ITEM-A") == timedelta(minutes=30)
    assert pin(api, "ITEM-A")["version"] == 3


@requires_postgres
def test_follow_and_text_together_or_neither_are_refused(api: Api) -> None:
    for asked in ({**FOLLOW, "text": THIRTY}, {}, {"follow": "workspace"}, {"follow": None}):
        reply = api.ws("POST", f"{BASE}/versions", "operator", asked)
        assert reply.status in (400, 422), (asked, reply.body)
    with api.db() as conn:
        assert conn.execute("SELECT count(*) FROM sortyard.workflow").fetchone() == (0,)


@requires_postgres
def test_a_decision_policy_follows_the_default_too(api: Api) -> None:
    policy = d.image_text(d.DECISION_POLICY)
    reply = api.ws("POST", "/definitions/decision-policy/versions", "operator", {"text": policy})
    assert reply.status == 201, reply.body
    reply = api.ws("POST", "/definitions/decision-policy/versions", "operator", FOLLOW)
    assert reply.status == 201 and reply.body["follow"] == "default", reply.body
    effective = read(api, "/definitions/decision-policy", "getEffectiveDefinition")
    assert effective["scope"] == "default" and effective["followed_by"]["version"] == 2


@requires_postgres
def test_a_release_before_follow_reads_a_followed_scope_as_a_copy_of_the_default(
    api: Api, release: Any
) -> None:
    """A rollout's older replica, or the release before after a rollback, ignores `follow`: it
    reads the row's text and record, which are the default's as it was when followed (not an
    empty text it refuses at admission). This release reads the default as it is now."""
    adopt(api, {"text": THIRTY})
    adopt(api, FOLLOW)
    with api.db() as conn:
        row = conn.execute(
            "SELECT doc FROM sortyard.workflow WHERE doc ->> 'version' = '2'"
        ).fetchone()
    assert row is not None
    doc = row[0]
    assert doc["follow"] == "default" and doc["text"] == TABLE
    assert doc["record"] == states.to_record(states.shipped())
    assert d.check(d.STATE_TABLE, doc["text"], d.READ) == ([], doc["record"])
    release()
    with api.db() as conn:
        assert d.resolve(conn, WS, d.STATE_TABLE, "proj-a").text == NEXT


@requires_postgres
def test_a_dependency_set_does_not_follow_and_requests_hold_a_text(api: Api) -> None:
    reply = api.ws("POST", "/definitions/dependency-set/versions", "operator", FOLLOW)
    assert reply.status == 422, reply.body
    for path in (f"{BASE}/versions", f"{BASE}/check"):
        found = CONTRACT.find("POST", f"/v1/workspaces/{WS}{path}")
        assert found is not None
        assert CONTRACT.request_errors(found[0], {"text": ""}), path
