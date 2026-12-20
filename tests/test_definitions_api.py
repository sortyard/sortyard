"""Acceptance (SY-DEC-040 first slice entry 2, sy-definitions-registry-api): read, check and
adopt the item state table and the decision policy through the API, with roles in the
permission matrix.

- An operator adopts a table for a project and reads it back at each version, with who adopted
  it; a role without the permission is refused.
- A check-only request returns every broken rule and writes nothing.
- The image's default is readable through the API and cannot be written through it.
- Re-adopting an earlier version's text makes a new version with that content (the way back).
- A project-confined token adopts for its own project only, never for the workspace.
"""

from __future__ import annotations

from collections.abc import Iterator

import psycopg
import pytest

from sortyard.api import auth
from sortyard.kernel import policy, states
from tests.api_harness import WS, Api, running_api
from tests.pg import requires_postgres
from tests.test_api_scope import project_binding

TABLE = states.shipped_text()
SLOW = TABLE.replace('probe = true\nlimit = "10m"', 'probe = true\nlimit = "30m"', 1)
BASE = "/definitions/state-table"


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
        rb = project_binding("rb-a-operator", "op-a-operator", "operator", "proj-a")
        handle.insert("role_binding", rb)
        with handle.db() as conn:
            handle.tokens["a-operator"] = auth.issue_operator_token(
                conn, rb["id"], on_behalf_of="test-operator"
            ).token
        yield handle


def rows(api: Api) -> int:
    with api.db() as conn:
        found = conn.execute("SELECT count(*) FROM sortyard.workflow").fetchone()
    assert found is not None
    return int(found[0])


@requires_postgres
def test_an_operator_adopts_for_a_project_and_reads_each_version_back(api: Api) -> None:
    first = api.ws("POST", f"{BASE}/versions", "operator", {"text": TABLE, "project_id": "proj-b"})
    assert first.status == 201, first.body
    second = api.ws(
        "POST",
        f"{BASE}/versions",
        "operator",
        {"text": SLOW, "project_id": "proj-b", "reason": "CI takes 25 minutes"},
    )
    assert second.status == 201, second.body
    assert (first.body["version"], second.body["version"]) == (1, 2)
    for number, text in ((1, TABLE), (2, SLOW)):
        got = api.ws("GET", f"{BASE}/versions/{number}?project_id=proj-b", "viewer")
        assert got.status == 200, got.body
        assert got.body["text"] == text and got.body["scope"] == "project"
        assert got.body["adopted_by"] == {"kind": "operator", "id": "op-operator"}
        assert got.body["adopted_at"]
    listed = api.ws("GET", f"{BASE}/versions?project_id=proj-b", "viewer")
    assert [v["version"] for v in listed.body["items"]] == [2, 1]
    effective = api.ws("GET", f"{BASE}?project_id=proj-b", "viewer")
    assert effective.body["version"] == 2 and effective.body["reason"] == "CI takes 25 minutes"
    # The way back: the first text again is a third version with that content.
    back = api.ws("POST", f"{BASE}/versions", "operator", {"text": TABLE, "project_id": "proj-b"})
    assert back.status == 201 and back.body["version"] == 3 and back.body["text"] == TABLE
    # A role without the permission is refused, and writes nothing.
    held = rows(api)
    for role in ("viewer", "filer", "conductor"):
        refused = api.ws("POST", f"{BASE}/versions", role, {"text": SLOW, "project_id": "proj-b"})
        assert refused.status == 403, (role, refused.body)
    assert rows(api) == held


@requires_postgres
def test_a_check_returns_every_broken_rule_and_writes_nothing(api: Api) -> None:
    bad = TABLE.replace('owner = "ci-adapter"', 'owner = "executor"', 1)
    bad = bad.replace('owner = "merge-adapter"', 'owner = "deployer"', 1)
    held = rows(api)
    r = api.ws("POST", f"{BASE}/check", "operator", {"text": bad})
    assert r.status == 200 and r.body["ok"] is False
    assert any("'checking'" in e for e in r.body["errors"]), r.body
    assert any("'deployer'" in e for e in r.body["errors"]), r.body
    good = api.ws("POST", f"{BASE}/check", "operator", {"text": SLOW})
    assert good.body == {"ok": True, "errors": []}
    # Adopting the same text is refused with the same errors, and nothing is written.
    refused = api.ws("POST", f"{BASE}/versions", "operator", {"text": bad})
    assert refused.status == 422 and refused.body["reason_code"] == "definition", refused.body
    assert rows(api) == held


@requires_postgres
def test_the_default_is_readable_and_has_no_write(api: Api) -> None:
    for kind, text in (("state-table", TABLE), ("decision-policy", policy.shipped_text())):
        r = api.ws("GET", f"/definitions/{kind}/default", "viewer")
        assert r.status == 200 and r.body["text"] == text and r.body["scope"] == "default"
        assert r.body["version"] is None and r.body["adopted_by"] is None
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        r = api.ws(method, f"{BASE}/default", "admin", {"text": TABLE})
        assert r.status in (404, 405), (method, r.status)
    # A workspace with nothing adopted resolves to it.
    r = api.ws("GET", "/definitions/decision-policy?project_id=proj-a", "viewer")
    assert r.body["scope"] == "default"
    assert api.ws("GET", "/definitions/no-such-kind", "viewer").status == 404


@requires_postgres
def test_a_project_token_adopts_for_its_own_project_only(api: Api) -> None:
    body = {"text": SLOW, "project_id": "proj-a"}
    assert api.ws("POST", f"{BASE}/versions", "a-operator", body).status == 201
    other = api.ws("POST", f"{BASE}/versions", "a-operator", {**body, "project_id": "proj-b"})
    assert other.status == 403
    workspace = api.ws("POST", f"{BASE}/versions", "a-operator", {"text": SLOW})
    assert workspace.status == 403 and workspace.body["reason_code"] == "project_scope"
    assert api.ws("GET", f"{BASE}?project_id=proj-b", "a-operator").status == 403
    # A workspace-wide operator adopts the workspace's own; an unknown project is not found.
    assert api.ws("POST", f"{BASE}/versions", "operator", {"text": SLOW}).status == 201
    unknown = api.ws("POST", f"{BASE}/versions", "operator", {**body, "project_id": "proj-zz"})
    assert unknown.status == 404


@requires_postgres
def test_a_check_reports_each_broken_state_and_rule_and_what_cannot_be_stored(api: Api) -> None:
    both = TABLE.replace('probe = true\nlimit = "10m"', 'probe = true\nlimit = "10x"', 1).replace(
        'limit = "30m"', 'limit = "30x"', 1
    )
    r = api.ws("POST", f"{BASE}/check", "operator", {"text": both})
    assert any("'checking'" in e for e in r.body["errors"]), r.body
    assert any("'reviewing'" in e for e in r.body["errors"]), r.body
    rules = (
        'version = 1\n[[rules]]\ncause = "limit"\nanswer = "wait"\n'
        '[[rules]]\ncause = "limit"\nanswer = "wait"\nreverse = ""\n'
    )
    r = api.ws("POST", "/definitions/decision-policy/check", "operator", {"text": rules})
    assert len(r.body["errors"]) == 2, r.body
    nul = 'version = 1\n[[rules]]\ncause = "limit"\nanswer = "wait"\nreverse = "a\\u0000b"\n'
    r = api.ws("POST", "/definitions/decision-policy/check", "operator", {"text": nul})
    assert r.body["ok"] is False, r.body
    held = rows(api)
    r = api.ws("POST", "/definitions/decision-policy/versions", "operator", {"text": nul})
    assert r.status == 422 and rows(api) == held


@requires_postgres
def test_malformed_scopes_and_versions_are_refused(api: Api) -> None:
    held = rows(api)
    r = api.ws("POST", f"{BASE}/versions", "operator", {"text": SLOW, "project_id": None})
    assert r.status == 422 and rows(api) == held
    assert api.ws("GET", f"{BASE}/versions/%C2%B2", "viewer").status in (404, 422)


@requires_postgres
def test_a_project_follows_the_noncode_stage_and_an_item_admitted_after_pins_it() -> None:
    """sy-noncode-route, CASE 2: adoptDefinitionVersion with follow noncode-stage for a project,
    getEffectiveDefinition for it gives a table with drafting, and an item admitted afterwards
    starts on and pins that table."""
    from sortyard.api import handlers
    from tests.api_harness import FakeStarts
    from tests.kernel_db import SPEC
    from tests.worker_harness import LANE

    starts = FakeStarts()
    # As the API service builds it: with a connection of its own, which keeps the item's pin.
    conninfo: list[str] = []
    door = handlers.Kernel({LANE.name: LANE}, starts, lambda: psycopg.connect(conninfo[0]))
    for handle in running_api(kernel=door):
        conninfo.append(handle.conninfo)
        made = handle.ws(
            "POST",
            f"{BASE}/versions",
            "operator",
            {"follow": "noncode-stage", "project_id": "proj-a", "reason": "non-code work"},
        )
        assert made.status == 201, made.body
        assert made.body["follow"] == "noncode-stage"
        effective = handle.ws("GET", f"{BASE}?project_id=proj-a", "viewer")
        assert effective.status == 200, effective.body
        table = states.load(effective.body["text"])
        assert table.states["drafting"].owner == "author"
        assert table.states["admitted"].next == {"dispatched": "drafting"}
        admitted = handle.ws(
            "POST",
            "/items",
            "operator",
            {
                "id": "ITEM-N",
                "project_id": "proj-a",
                "title": "a non-code item",
                "lane": LANE.name,
                "repository": "walwarden/app",
                "spec": SPEC,
            },
        )
        assert admitted.status == 201, admitted.body
        assert "drafting" in starts.tables["ITEM-N"].states
        # The item pins the table the project's version resolves to: the non-code workflow's.
        pinned = starts.tables["ITEM-N"]
        assert states.noncode_route(pinned) is not None
        assert set(pinned.states) == set(table.states)
        # The pin kept in the ledger is the one later reads (getItem, the launcher) go by.
        with psycopg.connect(handle.conninfo) as conn:
            row = conn.execute(
                "SELECT table_record FROM sortyard.item_pin WHERE item_id = %s", ("ITEM-N",)
            ).fetchone()
        assert row is not None
        kept = states.from_record(row[0])
        assert states.noncode_route(kept) is not None and "delivered" in kept.states
        # A marked item admitted under it is admitted, and pins it too.
        marked = handle.ws(
            "POST",
            "/items",
            "operator",
            {
                "id": "ITEM-M",
                "project_id": "proj-a",
                "title": "a marked non-code item",
                "lane": LANE.name,
                "repository": "walwarden/app",
                "spec": {**SPEC, "workflow": "noncode"},
            },
        )
        assert marked.status == 201, marked.body
        assert states.noncode_route(starts.tables["ITEM-M"]) is not None
