"""Acceptance: console views (owner intent I96: Sortyard ships its dashboard).

- listViews and getView read back stored views (sortyard.console_view, migration 0007) and the
  built-in views packaged under src/sortyard/console/views/*.json, marked builtin; an unknown
  view is 404, and a role outside admin, operator and viewer is 403.
- The view rules (src/sortyard/console/views.py) refuse a component outside the catalog, a
  binding to a write operation or to one a viewer cannot call, and an unknown parameter.
- Every built-in view file keeps the rules: a broken one fails this suite, not a request.
- The packaged schema bundle is spec/'s (the catalog, the vendored A2UI v1.0 message schema,
  the operations' query parameters).
"""

from __future__ import annotations

import copy
import functools
import json
import pathlib
import urllib.parse
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from importlib import resources
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from sortyard.api import auth, permissions
from sortyard.api.handlers import STATE_KINDS
from sortyard.console import view_fields, views
from sortyard.kernel.ledger import Ledger
from sortyard.kernel.states import load
from tests.api_harness import WS, Api, role_binding, running_api
from tests.api_harness import project as project_doc
from tests.pg import requires_postgres

ROOT = pathlib.Path(__file__).resolve().parent.parent
CATALOG = views.CATALOG_ID
ACTOR = {"kind": "operator", "id": "op-admin"}


def spec(**over: Any) -> dict[str, Any]:
    """A valid view spec: one surface, a heading, a stat bound to an item."""
    doc: dict[str, Any] = {
        "route": "/items/{item_id}",
        "a2ui": [
            {"version": "1.0", "createSurface": {"surfaceId": "item", "catalogId": CATALOG}},
            {
                "version": "1.0",
                "updateComponents": {
                    "surfaceId": "item",
                    "components": [
                        {"id": "root", "component": "Column", "children": ["title", "state"]},
                        {"id": "title", "component": "Heading", "text": {"@path": "/item/title"}},
                        {
                            "id": "state",
                            "component": "Stat",
                            "label": "State",
                            "value": {"@path": "/item/state"},
                        },
                    ],
                },
            },
        ],
        "bindings": [
            {
                "path": "/item",
                "operation": "getItem",
                "params": {"item_id": "{item_id}"},
                "refresh_seconds": 30,
            }
        ],
    }
    doc.update(over)
    return doc


def components(doc: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = doc["a2ui"][1]["updateComponents"]["components"]
    return out


def every_component(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """The components of every updateComponents message, in order (a later message's component
    with an id already declared replaces it, as the console applies it)."""
    return [
        c
        for m in doc["a2ui"]
        if "updateComponents" in m
        for c in m["updateComponents"]["components"]
    ]


# --- the rules ------------------------------------------------------------------------------


def test_a_valid_spec_has_no_errors() -> None:
    assert views.errors(spec()) == []


def test_a_component_outside_the_catalog_is_refused() -> None:
    doc = spec()
    components(doc)[0]["children"].append("go")
    components(doc).append({"id": "go", "component": "Button", "child": "title"})
    found = views.errors(doc)
    assert any("'Button' is not in Sortyard's catalog" in e for e in found), found
    # A catalog component with a prop the catalog does not declare is refused too.
    doc = spec()
    components(doc)[1]["markdown"] = True
    assert views.errors(doc)


def test_a_surface_on_another_catalog_and_a_data_model_message_are_refused() -> None:
    doc = spec()
    doc["a2ui"][0]["createSurface"]["catalogId"] = "https://a2ui.org/basic_catalog.json"
    assert any("catalogId" in e for e in views.errors(doc))
    doc = spec()
    doc["a2ui"].append(
        {"version": "1.0", "updateDataModel": {"surfaceId": "item", "value": {"x": 1}}}
    )
    assert any("createSurface or updateComponents" in e for e in views.errors(doc))
    doc = spec()
    doc["a2ui"][1]["updateComponents"]["surfaceId"] = "elsewhere"
    assert any("not created by an earlier message" in e for e in views.errors(doc))


def test_a_binding_to_a_write_operation_is_refused() -> None:
    doc = spec(bindings=[{"path": "/items", "operation": "admitItem"}])
    assert views.errors(doc) == ["bindings/0/operation: admitItem is a POST; a view only reads"]


def test_a_binding_to_an_operation_a_viewer_cannot_call_is_refused() -> None:
    assert "viewer" not in permissions.OPERATIONS["pollCodexSignIn"].roles
    doc = spec(
        bindings=[{"path": "/f", "operation": "pollCodexSignIn", "params": {"flow_id": "x"}}]
    )
    assert views.errors(doc) == [
        "bindings/0/operation: a viewer may not call pollCodexSignIn; a view reads as one"
    ]
    doc = spec(bindings=[{"path": "/f", "operation": "noSuchOperation"}])
    assert "is not an operation the API routes" in views.errors(doc)[0]


def test_an_unknown_parameter_is_refused() -> None:
    doc = spec()
    doc["bindings"][0]["params"]["verbose"] = "yes"
    assert views.errors(doc) == [
        "bindings/0/params: getItem takes no parameter 'verbose' (it takes ['item_id'])"
    ]
    # The workspace is the view's own, never a parameter.
    doc = spec()
    doc["bindings"][0]["params"]["workspace_id"] = "ws-b"
    assert any("no parameter 'workspace_id'" in e for e in views.errors(doc))


def test_query_parameters_route_parameters_and_missing_path_parameters() -> None:
    doc = spec(
        route="/projects/{project_id}",
        bindings=[
            {
                "path": "/items",
                "operation": "listItems",
                "params": {"project_id": "{project_id}", "state_kind": "work", "limit": 50},
            }
        ],
    )
    assert views.errors(doc) == []
    doc["bindings"][0]["params"]["project_id"] = "{item_id}"
    assert views.errors(doc) == [
        "bindings/0/params/project_id: the route has no parameter 'item_id'"
    ]
    del doc["bindings"][0]["params"]["project_id"]
    assert views.errors(doc) == [
        "bindings/0/params: listItems needs its path parameter 'project_id'"
    ]


@pytest.mark.parametrize(
    "over",
    [
        {"route": "board"},
        {"route": "/items/{item_id}/{item_id}"},
        {"a2ui": []},
        {"bindings": [{"path": "item", "operation": "getItem", "params": {"item_id": "x"}}]},
        {"bindings": [{"path": "/__proto__", "operation": "listViews"}]},
        {"bindings": [{"path": "/v", "operation": "listViews", "refresh_seconds": 1}]},
        {"bindings": [{"path": "/v", "operation": "listViews", "extra": 1}]},
        {"bindings": [{"path": "/v", "operation": "listViews"}] * 2},
        {"extra": True},
    ],
)
def test_malformed_specs_are_refused(over: dict[str, Any]) -> None:
    assert views.errors(spec(**over))


@pytest.mark.parametrize("refresh", [None, 0, 4, 86401, 30.0, True, "30"], ids=lambda v: repr(v))
def test_a_refresh_present_is_an_integer_in_range(refresh: Any) -> None:
    doc = spec()
    doc["bindings"][0]["refresh_seconds"] = refresh
    assert views.errors(doc) == [
        f"bindings/0/refresh_seconds: an integer from {views.REFRESH_MIN} to {views.REFRESH_MAX}"
    ]
    del doc["bindings"][0]["refresh_seconds"]
    assert views.errors(doc) == []


def test_a_surface_without_a_root_is_refused() -> None:
    doc = spec()
    components(doc)[0]["id"] = "top"
    assert views.errors(doc) == ["a2ui: surface 'item' has no component with id 'root'"]
    # The root may come inline with createSurface.
    doc = spec()
    doc["a2ui"][0]["createSurface"]["components"] = [
        {"id": "root", "component": "Text", "text": "x"}
    ]
    components(doc)[0]["id"] = "top"
    assert views.errors(doc) == []
    board = json.loads(next(f for f in views.builtin_files() if f.name == "board.json").read_text())
    for c in board["spec"]["a2ui"][1]["updateComponents"]["components"]:
        if c["id"] == "root":
            c["id"] = "top"
    assert any("no component with id 'root'" in e for e in views.errors(board["spec"]))


@pytest.mark.parametrize(
    ("component", "prop"),
    [
        (
            {
                "component": "Link",
                "label": "Go",
                "route": "/overview",
                "params": [{"name": "a", "value": "1"}, {"name": "a", "value": "2"}],
            },
            "params",
        ),
        (
            {
                "component": "Table",
                "columns": [{"key": "name", "header": "Name", "kind": "text"}],
                "route": "/overview/{id}",
                "linkFields": [{"name": "id", "field": "name"}, {"name": "id", "field": "x"}],
                "rows": {"@path": "/rows"},
            },
            "linkFields",
        ),
    ],
)
def test_a_list_marked_unique_by_repeats_no_key(component: dict[str, Any], prop: str) -> None:
    doc = spec()
    components(doc)[0]["children"].append("go")
    components(doc).append({"id": "go", **component})
    name = component[prop][0]["name"]
    assert views.errors(doc) == [
        f'a2ui/1/updateComponents/components/3/{prop}: name "{name}" is repeated'
    ]
    component[prop].pop()
    assert views.errors(doc) == []


def _in_a_spec(component: dict[str, Any]) -> dict[str, Any]:
    doc = spec(bindings=[])
    root = {"id": "root", "component": "Column", "children": ["c"]}
    if component.get("id") == "root":
        root = {**root, "id": "top"}
    components(doc)[:] = [component] if component.get("id") == "root" else [root, component]
    return doc


def test_the_catalog_cases_table_gets_the_same_verdicts() -> None:
    """spec/console-catalog.cases.json, which the catalog's own tests and the console's runtime
    validator both run, gets each case's verdict here too (ids, unique Link params, ...)."""
    cases = json.loads((ROOT / "spec" / "console-catalog.cases.json").read_text())["cases"]
    for case in cases:
        found = views.errors(_in_a_spec(case["component"]))
        assert (found == []) == case["valid"], (case["component"], found)


@pytest.mark.parametrize(
    ("ident", "valid"),
    [("é", True), ("\U00011f04", True), ("a\U00011f04", True), ("a²", False), ("1a", False)],
)
def test_component_ids_follow_the_console_s_identifier_rule(ident: str, valid: bool) -> None:
    doc = spec()
    components(doc)[0]["children"].append(ident)
    components(doc).append({"id": ident, "component": "Text", "text": "x"})
    assert (views.errors(doc) == []) == valid, views.errors(doc)


def test_patterns_read_as_ecma_262() -> None:
    # `$` ends the string only, as JSON Schema's dialect reads it; identifier classes read.
    doc = spec()
    components(doc)[0]["children"].append("bad\n")
    components(doc).append({"id": "bad\n", "component": "Text", "text": "x"})
    assert views.errors(doc)
    doc = spec()
    components(doc)[0]["children"].append("état")
    components(doc).append({"id": "état", "component": "Text", "text": "x"})
    assert views.errors(doc) == []


# --- built-in views and the bundle ----------------------------------------------------------


def test_every_builtin_view_keeps_the_rules() -> None:
    assert views.builtin_files(), "no built-in views packaged"
    assert views.builtin_errors() == []


def test_a_broken_builtin_view_is_found(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    good = json.loads(views.builtin_files()[0].read_text())
    bad = copy.deepcopy(good)
    bad["spec"]["bindings"] = [{"path": "/x", "operation": "admitItem"}]
    (tmp_path / f"{good['id']}.json").write_text(json.dumps(bad))
    monkeypatch.setattr(views, "builtin_files", lambda: sorted(tmp_path.iterdir()))
    assert views.builtin_errors() == [
        f"{good['id']}.json: spec/bindings/0/operation: admitItem is a POST; a view only reads"
    ]


@pytest.mark.parametrize(
    "content",
    ["{not json", json.dumps({"id": "x", "title": "X", "spec": {}}), json.dumps([1])],
    ids=["not-json", "no-route", "not-an-object"],
)
def test_a_builtin_view_that_cannot_be_read_is_skipped_not_raised(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, content: str
) -> None:
    good = views.builtin_files()[0]
    (tmp_path / good.name).write_text(good.read_text())
    (tmp_path / "broken.json").write_text(content)
    monkeypatch.setattr(views, "builtin_files", lambda: sorted(tmp_path.iterdir()))
    views.builtin_views.cache_clear()
    try:
        assert list(views.builtin_views()) == [good.name.removesuffix(".json")]
        assert views.builtin_errors()
    finally:
        monkeypatch.undo()
        views.builtin_views.cache_clear()


def test_the_packaged_bundle_is_spec_s() -> None:
    assert views.BUNDLE.read_text() == views.build_bundle(), "run python -m sortyard.console.views"
    source = (ROOT / "spec" / "a2ui" / "v1_0" / "SOURCE.md").read_text()
    assert "source commit: `" in source


# --- the API --------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def api() -> Iterator[Api]:
    for handle in running_api():
        with handle.db() as conn:
            for vid, title, version in (("ops", "Ops", 2), ("board", "Our board", 1)):
                doc = spec()
                conn.execute(
                    "INSERT INTO sortyard.console_view"
                    " (workspace_id, id, title, route, spec, version, created_by)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s)",
                    [WS, vid, title, doc["route"], Jsonb(doc), version, Jsonb(ACTOR)],
                )
        yield handle


@requires_postgres
def test_views_list_builtin_then_stored_views(api: Api) -> None:
    r = api.ws("GET", "/views", "viewer")
    assert r.status == 200, r.body
    items = r.body["items"]
    builtin = views.builtin_views()
    assert "board" in builtin
    # The stored board replaces the built-in one: every stored row is listed.
    shipped = sorted(set(builtin) - {"board"})
    assert [v["id"] for v in items] == [*shipped, "board", "ops"]
    for v in items[: len(shipped)]:
        assert v["builtin"] is True
        assert v == builtin[v["id"]]
        assert (v["version"], v["created_by"], v["updated_at"]) == (None, None, None)
    board = items[-2]
    assert (board["builtin"], board["title"], board["spec"]) == (False, "Our board", spec())
    ops = items[-1]
    assert ops["builtin"] is False
    assert (ops["title"], ops["route"], ops["version"]) == ("Ops", "/items/{item_id}", 2)
    assert ops["spec"] == spec()
    assert ops["created_by"] == ACTOR
    assert ops["updated_at"].endswith("Z")


@requires_postgres
def test_get_view_reads_back_a_stored_and_a_builtin_view(api: Api) -> None:
    stored = api.ws("GET", "/views/ops", "operator")
    assert stored.status == 200, stored.body
    assert stored.body["builtin"] is False and stored.body["spec"] == spec()
    # A stored row under a built-in view's id is served in the built-in's place.
    board = api.ws("GET", "/views/board", "admin")
    assert board.status == 200, board.body
    assert board.body["builtin"] is False and board.body["title"] == "Our board"
    shipped = next(k for k in views.builtin_views() if k != "board")
    builtin = api.ws("GET", f"/views/{shipped}", "viewer")
    assert builtin.status == 200, builtin.body
    assert builtin.body == views.builtin_views()[shipped]
    assert api.ws("GET", "/views/nope", "viewer").status == 404


@requires_postgres
def test_views_are_read_by_admin_operator_and_viewer_only(api: Api) -> None:
    for role in ("admin", "operator", "viewer"):
        assert api.ws("GET", "/views", role).status == 200, role
    for role in ("filer", "conductor", "build-worker", "sensor", "grooming-agent"):
        assert api.ws("GET", "/views", role).status == 403, role
        assert api.ws("GET", "/views/board", role).status == 403, role


# --- saveView (sy-user-views; SY-DEC-023: the API checks a view before storing it) ---------


def board_spec(*keys: str) -> dict[str, Any]:
    """A view that binds listItems and shows a Table of its items' fields (or `keys`)."""
    return {
        "route": "/projects/{project_id}/my-board",
        "a2ui": [
            {"version": "1.0", "createSurface": {"surfaceId": "board", "catalogId": CATALOG}},
            {
                "version": "1.0",
                "updateComponents": {
                    "surfaceId": "board",
                    "components": [
                        {"id": "root", "component": "Column", "children": ["items"]},
                        {
                            "id": "items",
                            "component": "Table",
                            "rows": {"@path": "/items/items"},
                            "columns": [
                                {"key": k, "header": k, "kind": "text"}
                                for k in (keys or ("title", "state"))
                            ],
                        },
                    ],
                },
            },
        ],
        "bindings": [
            {"path": "/items", "operation": "listItems", "params": {"project_id": "{project_id}"}}
        ],
    }


@pytest.fixture(scope="module")
def save_api() -> Iterator[Api]:
    yield from running_api()


def stored_versions(api: Api, view_id: str) -> list[int]:
    with api.db() as conn:
        rows = conn.execute(
            "SELECT version FROM sortyard.console_view_version"
            " WHERE workspace_id = %s AND view_id = %s ORDER BY version",
            [WS, view_id],
        ).fetchall()
    return [r[0] for r in rows]


def view_audits(api: Api, view_id: str) -> list[dict[str, Any]]:
    with api.db() as conn:
        rows = conn.execute(
            "SELECT doc FROM sortyard.audit_log WHERE workspace_id = %s"
            " AND doc -> 'object' ->> 'kind' = 'console_view' AND doc -> 'object' ->> 'id' = %s"
            " ORDER BY doc ->> 'ts'",
            [WS, view_id],
        ).fetchall()
    return [r[0] for r in rows]


def view_events(api: Api, view_id: str) -> int:
    with api.db() as conn:
        row = conn.execute(
            "SELECT count(*) FROM sortyard.event"
            " WHERE object_kind = 'console_view' AND object_id = %s",
            [view_id],
        ).fetchone()
    assert row is not None
    return int(row[0])


@requires_postgres
def test_save_case_1_a_new_view_is_stored_at_version_1(save_api: Api) -> None:
    doc = board_spec()
    assert view_fields.unbound_values(doc) == [] and views.errors(doc) == []
    r = save_api.ws("PUT", "/views/my-board", "operator", {"title": "My board", "spec": doc})
    assert r.status == 201, r.body
    assert (r.body["id"], r.body["version"], r.body["builtin"]) == ("my-board", 1, False)
    assert "forked_from" not in r.body
    got = save_api.ws("GET", "/views/my-board", "viewer")
    assert got.status == 200, got.body
    assert (got.body["builtin"], got.body["version"]) == (False, 1)
    assert (got.body["title"], got.body["spec"]) == ("My board", doc)
    assert got.body["route"] == doc["route"]
    assert stored_versions(save_api, "my-board") == [1]


@requires_postgres
def test_save_case_2_a_save_carries_the_version_it_read_else_409(save_api: Api) -> None:
    doc = board_spec()
    first = save_api.ws("PUT", "/views/case-2", "operator", {"title": "Two", "spec": doc})
    assert first.status == 201, first.body
    again = save_api.ws(
        "PUT", "/views/case-2", "admin", {"title": "Two again", "spec": doc, "version": 1}
    )
    assert again.status == 200, again.body
    assert again.body["version"] == 2 and again.body["title"] == "Two again"
    stale = save_api.ws(
        "PUT", "/views/case-2", "operator", {"title": "Stale", "spec": doc, "version": 1}
    )
    assert stale.status == 409, stale.body
    # A save that carries no version over a stored view is the same stale write.
    blind = save_api.ws("PUT", "/views/case-2", "operator", {"title": "Blind", "spec": doc})
    assert blind.status == 409, blind.body
    got = save_api.ws("GET", "/views/case-2", "viewer")
    assert (got.body["version"], got.body["title"]) == (2, "Two again")
    assert stored_versions(save_api, "case-2") == [1, 2]
    assert len(view_audits(save_api, "case-2")) == 2


@requires_postgres
def test_save_case_3_a_column_not_a_field_of_the_response_is_refused(save_api: Api) -> None:
    doc = board_spec("title", "colour")
    expected = view_fields.unbound_values(doc)
    assert expected and views.errors(doc) == []
    r = save_api.ws("PUT", "/views/case-3", "operator", {"title": "Three", "spec": doc})
    assert r.status == 422, r.body
    for reason in expected:
        assert reason in r.body["detail"], (reason, r.body)
    assert any(reason in got for reason in expected for got in r.body["reasons"])
    # It names the component, the path and the operation.
    assert "items/columns/1/key" in r.body["detail"]
    assert "/items/items/0/colour" in r.body["detail"]
    assert "listItems" in r.body["detail"]
    assert save_api.ws("GET", "/views/case-3", "viewer").status == 404
    assert stored_versions(save_api, "case-3") == []
    assert view_audits(save_api, "case-3") == []


@requires_postgres
def test_save_case_4_the_view_rules_refuse_with_their_reasons(save_api: Api) -> None:
    outside = board_spec()
    outside["a2ui"][1]["updateComponents"]["components"].append(
        {"id": "x", "component": "Marquee", "text": "hello"}
    )
    hidden = board_spec()
    hidden_op = next(
        op
        for op, o in permissions.OPERATIONS.items()
        if o.method == "GET" and "viewer" not in o.roles
    )
    hidden["bindings"].append({"path": "/hidden", "operation": hidden_op})
    for name, doc in (("case-4a", outside), ("case-4b", hidden)):
        expected = views.errors(doc)
        assert expected, name
        r = save_api.ws("PUT", f"/views/{name}", "operator", {"title": "Four", "spec": doc})
        assert r.status == 422, (name, r.body)
        assert r.body["reasons"] == expected, name
        for reason in expected:
            assert reason in r.body["detail"]
        assert stored_versions(save_api, name) == []
        assert view_audits(save_api, name) == []


@requires_postgres
def test_save_case_5_a_save_under_a_builtin_id_forks_it(save_api: Api) -> None:
    assert "board" in views.builtin_views()
    doc = board_spec()
    r = save_api.ws("PUT", "/views/board", "operator", {"title": "Our board", "spec": doc})
    assert r.status == 201, r.body
    assert r.body["forked_from"] == "board" and r.body["version"] == 1
    listed = save_api.ws("GET", "/views", "viewer")
    assert listed.status == 200, listed.body
    boards = [v for v in listed.body["items"] if v["id"] == "board"]
    assert len(boards) == 1
    assert (boards[0]["builtin"], boards[0]["title"], boards[0]["spec"]) == (
        False,
        "Our board",
        doc,
    )
    got = save_api.ws("GET", "/views/board", "viewer")
    assert (got.body["builtin"], got.body["version"], got.body["spec"]) == (False, 1, doc)
    # A later version replaces the stored view, not a built-in: no fork to name.
    later = save_api.ws(
        "PUT", "/views/board", "operator", {"title": "Our board", "spec": doc, "version": 1}
    )
    assert later.status == 200, later.body
    assert "forked_from" not in later.body


@requires_postgres
def test_save_case_6_a_viewer_is_refused_and_each_save_is_audited_once(save_api: Api) -> None:
    doc = board_spec()
    for role in ("viewer", "filer", "conductor"):
        r = save_api.ws("PUT", "/views/case-6", role, {"title": "Six", "spec": doc})
        assert r.status == 403, (role, r.body)
    assert stored_versions(save_api, "case-6") == []
    first = save_api.ws("PUT", "/views/case-6", "operator", {"title": "Six", "spec": doc})
    assert first.status == 201, first.body
    second = save_api.ws(
        "PUT", "/views/case-6", "admin", {"title": "Six", "spec": doc, "version": 1}
    )
    assert second.status == 200, second.body
    refused = save_api.ws(
        "PUT", "/views/case-6", "admin", {"title": "Six", "spec": doc, "version": 1}
    )
    assert refused.status == 409
    audits = view_audits(save_api, "case-6")
    assert len(audits) == 2
    assert [a["action"] for a in audits] == ["create", "update"]
    assert audits[0]["actor"] == first.body["created_by"]
    assert all(a["actor"].get("id") for a in audits)
    assert audits[1]["after"]["version"] == 2
    assert view_events(save_api, "case-6") == 2
    assert stored_versions(save_api, "case-6") == [1, 2]


def board_view(operation: str, path: str, group_by: str = "state") -> dict[str, Any]:
    """board_spec with its Table swapped for a Board of `path`, bound to `operation`."""
    doc = board_spec()
    components_ = doc["a2ui"][1]["updateComponents"]["components"]
    components_[1] = {"id": "items", "component": "Board", "items": {"@path": path}}
    components_[1]["group_by"] = group_by
    doc["bindings"] = [
        {"path": "/items", "operation": operation, "params": {"project_id": "{project_id}"}}
    ]
    return doc


@requires_postgres
def test_save_case_3_a_board_needs_its_card_and_grouping_fields(save_api: Api) -> None:
    """A bound Board reads every card's id, title and state (the catalog's BoardItem) and its
    group_by field, from a list: rows of listItemProjects hold none of them, and a Board of an
    object is not a list of cards."""
    for group_by in ("state", "state_kind"):
        good = board_view("listItems", "/items/items", group_by)
        assert views.errors(good) == [] and view_fields.unbound_values(good) == []
        r = save_api.ws("PUT", f"/views/board-{group_by}", "admin", {"title": "B", "spec": good})
        assert r.status == 201, r.body
    assert view_fields.board_card_fields() == ["id", "title", "state"]
    # A Board's further lists are held to the same fields, and to the owner its columns ask for.
    several = copy.deepcopy(views.builtin_views()["board"]["spec"])
    assert view_fields.unbound_values(several) == []
    next(b for b in several["bindings"] if b["path"] == "/work")["operation"] = "listBacklog"
    problems = view_fields.unbound_values(several)
    for name in ("state_kind", "owner"):
        assert any(p.startswith(f"items/more/1/{name}: ") for p in problems), (name, problems)
    # Each bound list is checked whatever form `items` has: literal cards beside it hide nothing.
    literal = board_view("listItemProjects", "/items/items", "state_kind")
    literal["bindings"][0].pop("params")
    board = literal["a2ui"][1]["updateComponents"]["components"][1]
    card = {"id": "a", "title": "A", "state": "building", "state_kind": "work"}
    for cards in ([], [card]):
        board.update(items=cards, more=[{"@path": "/items/items"}])
        assert views.errors(literal) == []
        problems = view_fields.unbound_values(literal)
        for name in ("id", "title", "state", "state_kind"):
            assert any(p.startswith(f"items/more/0/{name}: ") for p in problems), (name, problems)
        r = save_api.ws("PUT", "/views/board-literal", "operator", {"title": "B", "spec": literal})
        assert r.status == 422, r.body
        assert stored_versions(save_api, "board-literal") == []
    projects = board_view("listItemProjects", "/items/items", "state_kind")
    projects["bindings"][0].pop("params")
    problems = view_fields.unbound_values(projects)
    for name in ("id", "title", "state", "state_kind"):
        assert any(
            f"items/items/{name}: /items/items/0/{name}: listItemProjects" in p for p in problems
        ), (name, problems)
    not_a_list = board_view("listItems", "/items")
    assert view_fields.unbound_values(not_a_list) == ["items/items: /items: is not a list"]
    for name, doc in (("board-projects", projects), ("board-object", not_a_list)):
        assert views.errors(doc) == [], name
        r = save_api.ws("PUT", f"/views/{name}", "operator", {"title": "B", "spec": doc})
        assert r.status == 422, (name, r.body)
        assert r.body["reasons"] == [
            f"value not a field of its bound read: {p}" for p in view_fields.unbound_values(doc)
        ]
        assert stored_versions(save_api, name) == []


@requires_postgres
def test_save_case_3_4_every_reason_is_named_at_once(save_api: Api) -> None:
    """A spec the view rules refuse is still field-checked wherever it can be: the 422 names the
    rules' reasons and every unbound value together. A part too malformed to check is skipped
    (the rules name it), never a 500."""
    both = board_spec("title", "colour")
    both["route"] = "/projects/{project_id}/{project_id}"
    rules, unbound = views.errors(both), view_fields.unbound_values(both)
    assert rules and unbound
    r = save_api.ws("PUT", "/views/both", "operator", {"title": "Both", "spec": both})
    assert r.status == 422, r.body
    assert r.body["reasons"] == [
        *rules,
        *(f"value not a field of its bound read: {p}" for p in unbound),
    ]
    assert any("repeats a parameter" in x for x in r.body["reasons"])
    assert any("items/columns/1/key" in x and "colour" in x for x in r.body["reasons"])
    malformed: list[Any] = [None, [], "spec", {}, {"a2ui": None, "bindings": "x"}]
    mutations: list[Callable[[dict[str, Any]], Any]] = [
        lambda d: d.update(bindings=[None, {"path": 1}, {"path": "/items"}]),
        lambda d: d["a2ui"].append({"version": "1.0", "updateComponents": {"components": "x"}}),
        lambda d: d["a2ui"][1]["updateComponents"]["components"].append(7),
        lambda d: d["a2ui"][1]["updateComponents"]["components"][1].update(columns=[1, {}]),
        lambda d: d["a2ui"][1]["updateComponents"]["components"][1].update(linkFields="x"),
        lambda d: d["a2ui"][1]["updateComponents"]["components"][1].pop("columns"),
        lambda d: d["a2ui"][1]["updateComponents"]["components"].append(
            {"id": "c", "component": "Chart", "data": {"@path": "/items/items"}, "x": 1}
        ),
        lambda d: d["bindings"].append({"path": "/saved", "operation": "saveView"}),
    ]
    for mutate in mutations:
        doc = board_spec("title", "colour")
        mutate(doc)
        malformed.append(doc)
    for i, doc in enumerate(malformed):
        r = save_api.ws("PUT", f"/views/bad-{i}", "operator", {"title": "Bad", "spec": doc})
        assert r.status == 422, (i, r.body)
        assert r.body["reasons"][: len(views.errors(doc))] == views.errors(doc), i
        assert stored_versions(save_api, f"bad-{i}") == []


# --- the Pickup Preview view (sy-console-view-pickup; owner intent I96) ----------------------
#
# A built-in view that holds no data: the console fills it from getPickupPreview. These cases
# read it as the console does: getView at its route, then each binding's GET with the route's
# parameters, as the same session.

GET_OPERATIONS: dict[str, str] = json.loads(
    (ROOT / "console" / "src" / "views" / "get-operations.json").read_text()
)


def binding_path(binding: dict[str, Any], route: dict[str, str]) -> str:
    """The request a binding makes (console/src/views/runtime.ts bindingUrl): its operation's
    path, path parameters filled, the rest as the query; "{name}" values from the route."""
    template = GET_OPERATIONS[binding["operation"]]
    query: dict[str, str] = {}
    for name, raw in (binding.get("params") or {}).items():
        value = str(raw)
        if value.startswith("{") and value.endswith("}"):
            value = route[value[1:-1]]
        if "{" + name + "}" in template:
            template = template.replace("{" + name + "}", urllib.parse.quote(value, safe=""))
        else:
            query[name] = value
    path = template.replace("{workspace_id}", WS)
    return path + (f"?{urllib.parse.urlencode(query)}" if query else "")


def open_view(api: Api, role: str, view_id: str, route: dict[str, str]) -> dict[str, Any]:
    """getView, then every binding read as the console reads it: {binding path: Response}."""
    view = api.ws("GET", f"/views/{view_id}", role)
    assert view.status == 200, view.body
    return {
        b["path"]: api.call("GET", binding_path(b, route), role)
        for b in view.body["spec"]["bindings"]
    }


def resolve(data: dict[str, Any], path: str) -> Any:
    """A data-model path, read in the bindings' answers (the console's data model)."""
    for bound, value in data.items():
        if path == bound or path.startswith(bound + "/"):
            for seg in path[len(bound) :].split("/")[1:]:
                value = value[int(seg)] if isinstance(value, list) else value[seg]
            return value
    raise KeyError(path)


def pickup_components() -> list[dict[str, Any]]:
    return components(views.builtin_views()["pickup"]["spec"])


def test_pickup_case_1_the_pickup_view_ships_and_keeps_the_rules() -> None:
    builtin = views.builtin_views()
    assert "pickup" in builtin, "src/sortyard/console/views/pickup.json is not packaged"
    view = builtin["pickup"]
    assert view["builtin"] is True and view["route"] == "/pickup/{project_id}"
    assert views.errors(view["spec"]) == []
    assert views.builtin_errors() == []
    catalog = json.loads((ROOT / "spec" / "console-catalog.schema.json").read_text())
    names = {ref["$ref"].rsplit("/", 1)[1] for ref in catalog["oneOf"]}
    assert {c["component"] for c in pickup_components()} <= names
    bindings = view["spec"]["bindings"]
    assert bindings and {b["operation"] for b in bindings} == {"getPickupPreview"}
    assert "viewer" in permissions.OPERATIONS["getPickupPreview"].roles
    assert all(b["params"] == {"project_id": "{project_id}"} for b in bindings)
    # The queue with each item's reason, the next claims, and the lanes with slots, free and held.
    tables = {c["rows"]["@path"]: c for c in pickup_components() if c["component"] == "Table"}
    assert "reason" in {col["key"] for col in tables["/preview/queue"]["columns"]}
    assert "item_id" in {col["key"] for col in tables["/preview/next_claims"]["columns"]}
    lanes = [col["key"] for col in tables["/preview/lanes"]["columns"]]
    assert lanes == ["lane", "slots", "free", "held"]
    # No component binds one entry of a list (a fixed count of per-lane tiles).
    assert not [c for c in pickup_components() if "/lanes/" in json.dumps(c)]


def _scoped_viewer(api: Api, project: str) -> str:
    """A viewer confined to one project (a project-scoped RoleBinding); its token's name."""
    name = f"viewer-{project}"
    api.insert(
        "operator",
        {
            "id": f"op-{name}",
            "workspace_id": WS,
            "subject": f"oidc|{name}",
            "display_name": name,
            "state": "active",
        },
    )
    rb = role_binding(f"rb-{name}", "operator", f"op-{name}", "viewer")
    rb["scope"] = {"kind": "project", "ref": project}
    api.insert("role_binding", rb)
    with api.db() as conn:
        api.tokens[name] = auth.issue_operator_token(
            conn, rb["id"], on_behalf_of="test-operator"
        ).token
    return name


@requires_postgres
def test_pickup_case_2_a_viewer_opens_the_view_and_reads_the_projects_preview(
    tmp_path: pathlib.Path,
) -> None:
    from tests import test_api_pickup_preview as pp

    async def scenario(w: Any, service: Any) -> None:
        await pp.full_lane_and_three_queued(w, service)
        data = open_view(w.api, "viewer", "pickup", {"project_id": "proj-a"})
        assert {p: r.status for p, r in data.items()} == {"/preview": 200}
        answers = {p: r.body for p, r in data.items()}
        preview = answers["/preview"]
        assert preview["project_id"] == "proj-a"
        direct = w.api.ws("GET", "/pickup-preview?project_id=proj-a", "viewer").body
        assert {**preview, "computed_at": None} == {**direct, "computed_at": None}
        # Every path the view's components bind reads the seeded items.
        queue = resolve(answers, "/preview/queue")
        assert [(q["item_id"], q["reason"], q["blockers"]) for q in queue] == [
            ("D", "held-ended-blocker", ["W"]),
            ("A", "lane-full", []),
            ("B", "held-dependency", ["S1"]),
        ]
        assert resolve(answers, "/preview/next_claims") == []
        held = resolve(answers, "/preview/slots")
        assert sorted((s["item_id"], s["lane"]) for s in held) == [("S1", pp.LANE), ("S2", pp.LANE)]
        assert resolve(answers, "/preview/lanes") == [
            {"lane": pp.LANE, "slots": 2, "free": 0, "held": 2}
        ]
        for c in pickup_components():
            if c["component"] == "Table":
                assert isinstance(resolve(answers, c["rows"]["@path"]), list), c["id"]

    pp.run(scenario, tmp_path)


@requires_postgres
def test_pickup_case_4_a_viewer_of_another_project_gets_its_refusal(
    tmp_path: pathlib.Path,
) -> None:
    from tests import test_api_pickup_preview as pp
    from tests.runtime_harness import drive

    async def scenario(w: Any, service: Any) -> None:
        await pp.full_lane(w, service)
        pp.admit(w, "P")
        pp.admit(w, "Q", project_id="proj-b")
        await drive(w, service, pp.queued(w, "P", "Q"), "P and Q queued")
        b_viewer = _scoped_viewer(w.api, "proj-b")
        # The view itself is readable; the binding on proj-a is refused, as proj-a's own reads
        # refuse this viewer, and nothing of proj-a's comes back.
        data = open_view(w.api, b_viewer, "pickup", {"project_id": "proj-a"})
        refused = data["/preview"]
        own = w.api.ws("GET", "/projects/proj-a/queue", b_viewer)
        assert own.status == 403
        assert (refused.status, refused.body) == (own.status, own.body)
        assert refused.body["reason_code"] == "project_scope"
        for item in ("P", "S1", "S2"):
            assert item not in json.dumps(refused.body)
        # On its own project the same view reads proj-b's data, and only that.
        mine = open_view(w.api, b_viewer, "pickup", {"project_id": "proj-b"})["/preview"]
        assert mine.status == 200, mine.body
        assert [q["item_id"] for q in mine.body["queue"]] == ["Q"]
        assert mine.body["slots"] == []

    pp.run(scenario, tmp_path)


# --- the built-in throughput view (sy-console-view-throughput, owner intent I96) -------------

THROUGHPUT_PROJECT = "proj-tp"


def _resolve(data: dict[str, Any], pointer: str) -> Any:
    """A data-model path read as the console reads it: JSON-pointer segments, list indexes."""
    node: Any = data
    for raw in pointer.strip("/").split("/"):
        seg = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(node, list):
            node = node[int(seg)] if seg.isdigit() and int(seg) < len(node) else None
        elif isinstance(node, dict):
            node = node.get(seg)
        else:
            return None
    return node


def _bound_reads(view: dict[str, Any], route: dict[str, str]) -> list[tuple[str, str]]:
    """Each binding of a view as the console calls it: (data-model path, request path)."""
    out = []
    for b in view["spec"]["bindings"]:
        op = permissions.OPERATIONS[b["operation"]]
        assert op.method == "GET"
        params = {
            k: route[v[1:-1]] if isinstance(v, str) and v.startswith("{") else v
            for k, v in b.get("params", {}).items()
        }
        path = op.path.replace("{workspace_id}", WS)
        for name in list(params):
            if "{" + name + "}" in path:
                path = path.replace("{" + name + "}", str(params.pop(name)))
        query = "&".join(f"{k}={v}" for k, v in params.items())
        out.append((b["path"], path + (f"?{query}" if query else "")))
    return out


def _throughput_components() -> dict[str, dict[str, Any]]:
    view = views.builtin_views()["throughput"]
    return {c["id"]: c for c in view["spec"]["a2ui"][1]["updateComponents"]["components"]}


def test_case_1_the_throughput_view_is_a_builtin_view_that_keeps_the_rules() -> None:
    """CASE 1: throughput.json loads through the built-in view loader and validates: only
    catalog components, and every binding is getItemThroughput, which a viewer may call."""
    view = views.builtin_views()["throughput"]
    assert (view["id"], view["builtin"]) == ("throughput", True)
    assert view["spec"]["route"] == "/throughput/{project_id}"
    assert views.errors(view["spec"]) == []
    assert not any(e.startswith("throughput.json") for e in views.builtin_errors())
    bindings = view["spec"]["bindings"]
    assert bindings and {b["operation"] for b in bindings} == {"getItemThroughput"}
    assert "viewer" in permissions.OPERATIONS["getItemThroughput"].roles
    assert all(b["params"]["project_id"] == "{project_id}" for b in bindings)
    kinds = sorted((c["component"], c.get("kind", "")) for c in _throughput_components().values())
    assert ("Chart", "bar") in kinds and ("Chart", "line") in kinds
    assert sum(1 for k, _ in kinds if k == "Stat") >= 3


@requires_postgres
def test_case_2_a_viewer_reads_the_throughput_view_and_its_bound_reads(api: Api) -> None:
    """CASE 2: a viewer of P reads the view at its route with P's id; the reads it binds
    return P's data, which fills the tiles and the charts."""

    table = load(resources.files("sortyard.kernel").joinpath("item_states.toml").read_text())
    ledger = Ledger(functools.partial(psycopg.connect, api.conninfo))

    def item(name: str, *stays: tuple[str, datetime]) -> None:
        ledger.create_item(tenant=WS, item=name, project=THROUGHPUT_PROJECT, title=name)
        before = ""
        for n, (state, at) in enumerate(stays, start=1):
            s = table.state(state)
            ledger.record(
                {
                    "item": name,
                    "tenant": WS,
                    "sequence": n,
                    "state": state,
                    "state_kind": s.kind,
                    "lifecycle": s.lifecycle,
                    "owner": s.owner,
                    "limit": s.limit.text if s.limit else None,
                    "reason": s.reason,
                    "entered_at": at.isoformat(),
                    "from_state": before or None,
                    "from_kind": table.state(before).kind if before else None,
                    "cause": "outcome" if before else "start",
                }
            )
            before = state

    now = datetime.now(UTC)
    midnight = datetime(now.year, now.month, now.day, tzinfo=UTC)
    span = min(timedelta(hours=2), (now - midnight) * 0.9)
    item("tp-today", ("admitted", now - span), ("merged", now - span / 2))
    back = midnight - timedelta(days=3)
    item("tp-back", ("admitted", back + timedelta(hours=1)), ("merged", back + timedelta(hours=5)))
    item("tp-open", ("admitted", back), ("building", back + timedelta(hours=1)))
    # An open item waits on a person (escalated) and another on a decision: their own tiles.
    item("tp-need", ("admitted", back), ("escalated", back + timedelta(hours=2)))
    item("tp-decide", ("admitted", back), ("decision", back + timedelta(hours=3)))
    # Another project's merge is not P's data.
    ledger.create_item(tenant=WS, item="tp-elsewhere", project="proj-b", title="x")

    got = api.ws("GET", "/views/throughput", "viewer")
    assert got.status == 200, got.body
    view = got.body
    assert view["builtin"] is True and view["spec"]["route"] == "/throughput/{project_id}"

    data: dict[str, Any] = {}
    for path, request in _bound_reads(view, {"project_id": THROUGHPUT_PROJECT}):
        reply = api.call("GET", request, "viewer")
        assert reply.status == 200, (request, reply.body)
        assert reply.body["project_id"] == THROUGHPUT_PROJECT
        data[path.strip("/")] = reply.body
    if datetime.fromisoformat(data["throughput"]["computed_at"]).date() != now.date():
        pytest.skip("the test crossed UTC midnight between seeding and the call")
    # One read fills the tiles and both charts: the same 14-day window.
    assert list(data) == ["throughput"] and data["throughput"]["days"] == 14

    c = _throughput_components()
    # The tiles are the whole window's: today's merge and the one three days back, and the
    # median over both merges (today's span/2 hours and 4 hours), not today's alone.
    assert _resolve(data, c["merged"]["value"]["@path"]) == 2
    median = _resolve(data, c["median"]["value"]["@path"])
    assert median == pytest.approx((span.total_seconds() / 7200 + 4) / 2, abs=1e-3)
    assert _resolve(data, c["oldest_work"]["value"]["@path"]) == "tp-open"
    assert _resolve(data, c["oldest_queue"]["value"]["@path"]) is None  # none queued: blank
    # Every open state kind the read returns has its tile: none is left out of the view.
    assert table.state("escalated").kind == "need" and table.state("decision").kind == "decision"
    assert set(data["throughput"]["oldest_open"]) == {"work", "need", "decision"}
    tiles = {
        k: c[i]
        for k, i in [
            ("queue", "oldest_queue"),
            ("work", "oldest_work"),
            ("need", "oldest_need"),
            ("decision", "oldest_decision"),
        ]
    }
    assert set(tiles) == set(STATE_KINDS) - {"terminal"}
    assert {k: _resolve(data, t["value"]["@path"]) for k, t in tiles.items()} == {
        "queue": None,
        "work": "tp-open",
        "need": "tp-need",
        "decision": "tp-decide",
    }
    for kind, tile in tiles.items():
        entered = _resolve(data, tile["delta"]["@path"])
        assert entered == (data["throughput"]["oldest_open"].get(kind) or {}).get("entered_at")

    merges = _resolve(data, c["merges"]["data"]["@path"])
    by_day = {d[c["merges"]["x"]]: d[c["merges"]["y"]] for d in merges}
    assert by_day[back.date().isoformat()] == 1 and by_day[now.date().isoformat()] == 1
    assert sum(by_day.values()) == 2
    times = _resolve(data, c["merge_time"]["data"]["@path"])
    hours = {d[c["merge_time"]["x"]]: d[c["merge_time"]["y"]] for d in times}
    assert hours[back.date().isoformat()] == 4
    assert hours[(back + timedelta(days=1)).date().isoformat()] is None


@requires_postgres
def test_case_4_a_viewer_of_another_project_gets_its_refusal_not_p_s_data(api: Api) -> None:
    """CASE 4: a viewer confined to proj-b opens the view bound to P and gets the refusal
    P's reads give that viewer anywhere, never P's numbers."""

    api.insert(
        "operator",
        {
            "id": "op-tp-viewer",
            "workspace_id": WS,
            "subject": "oidc|tp-viewer",
            "display_name": "tp-viewer",
            "state": "active",
        },
    )
    rb = role_binding("rb-tp-viewer", "operator", "op-tp-viewer", "viewer")
    rb["scope"] = {"kind": "project", "ref": "proj-b"}
    api.insert("role_binding", rb)
    with api.db() as conn:
        token = auth.issue_operator_token(conn, rb["id"], on_behalf_of="test-operator").token

    got = api.call("GET", f"/v1/workspaces/{WS}/views/throughput", token=token)
    assert got.status == 200, got.body
    other_read = api.call(
        "GET", f"/v1/workspaces/{WS}/projects/{THROUGHPUT_PROJECT}/items", token=token
    )
    assert other_read.status == 403
    reads = _bound_reads(got.body, {"project_id": THROUGHPUT_PROJECT})
    assert reads
    for _, request in reads:
        refused = api.call("GET", request, token=token)
        assert refused.status == 403, refused.body
        assert refused.body["reason_code"] == other_read.body["reason_code"] == "project_scope"
        assert "daily" not in refused.body and THROUGHPUT_PROJECT not in str(refused.body)
    # Its own project's numbers it reads through the same view.
    for _, request in _bound_reads(got.body, {"project_id": "proj-b"}):
        own = api.call("GET", request, token=token)
        assert own.status == 200 and own.body["project_id"] == "proj-b"


# --- the runs view (sy-console-view-runs) ---------------------------------------------------
#
# A user opens /runs/{project_id} in the console: the console reads the built-in view through
# getView, fills its bindings' parameters from the route (and "{now-24h}" from the clock) and
# reads each one as the viewer. These tests make the same requests through the real API on a
# real Postgres, with stays recorded through the kernel's ledger.

RUNS_P, RUNS_Q = "proj-b", "proj-a"


def _runs_view() -> dict[str, Any]:
    return views.builtin_views()["runs"]


def _binding_path(binding: dict[str, Any], route: dict[str, str], now: datetime) -> str:
    """The workspace-relative request the console makes for one binding (runtime.ts bindingUrl)."""
    operation = permissions.OPERATIONS[binding["operation"]]
    values: dict[str, str] = {}
    for key, value in binding.get("params", {}).items():
        ref = value[1:-1] if isinstance(value, str) and value.startswith("{") else None
        ago = views.NOW_AGO.fullmatch(ref) if ref else None
        if ago:
            values[key] = (now - timedelta(hours=int(ago[1]))).isoformat()
        else:
            values[key] = route[ref] if ref else str(value)
    path = operation.path
    for key in list(values):
        if "{" + key + "}" in path:
            path = path.replace("{" + key + "}", urllib.parse.quote(values.pop(key), safe=""))
    prefix = "/v1/workspaces/{workspace_id}"
    assert path.startswith(prefix), path
    query = urllib.parse.urlencode(values)
    return path[len(prefix) :] + (f"?{query}" if query else "")


def _record(books: Any, item: str, states: list[str], start: datetime) -> None:
    from tests.verify_table import verify_table

    came_from: str | None = None
    for sequence, state in enumerate(states, 1):
        declared = verify_table().state(state)
        entered = start + timedelta(minutes=10 * sequence)
        transition: dict[str, Any] = {
            "item": item,
            "tenant": WS,
            "sequence": sequence,
            "state": state,
            "state_kind": declared.kind,
            "lifecycle": declared.lifecycle,
            "owner": declared.owner,
            "limit": declared.limit.text if declared.limit else None,
            "reason": declared.reason,
            "entered_at": entered.isoformat(),
            "from_state": came_from,
            "from_kind": None if came_from is None else verify_table().state(came_from).kind,
            "cause": "start" if sequence == 1 else "outcome",
            "detail": {},
        }
        if state == "building":
            transition |= {
                "dispatch": 4,
                "attempt": 1,
                "action": "build",
                "deadline": (entered + timedelta(minutes=30)).isoformat(),
            }
        books.record(transition)
        came_from = state


@pytest.fixture
def runs_api() -> Iterator[Api]:
    """P holds BUILD (open, building, within the last day) and OLD (a stay three days ago);
    Q holds ELSE (building). Viewers confined to P and to Q are seeded as 'p-viewer' and
    'q-viewer'."""
    from sortyard.api import auth
    from sortyard.kernel.ledger import Ledger
    from tests.api_harness import role_binding

    for handle in running_api():
        books = Ledger(functools.partial(psycopg.connect, handle.conninfo))
        books.create_item(tenant=WS, item="BUILD", project=RUNS_P, title="Being built")
        books.create_item(tenant=WS, item="OLD", project=RUNS_P, title="Long ago")
        books.create_item(tenant=WS, item="ELSE", project=RUNS_Q, title="Another project")
        now = datetime.now(UTC)
        _record(books, "OLD", ["admitted"], now - timedelta(days=3))
        _record(books, "BUILD", ["admitted", "building"], now - timedelta(hours=2))
        _record(books, "ELSE", ["admitted", "building"], now - timedelta(hours=1))
        for name, project in (("p-viewer", RUNS_P), ("q-viewer", RUNS_Q)):
            handle.insert(
                "operator",
                {
                    "id": f"op-{name}",
                    "workspace_id": WS,
                    "subject": f"oidc|{name}",
                    "display_name": name,
                    "state": "active",
                },
            )
            rb = role_binding(f"rb-{name}", "operator", f"op-{name}", "viewer")
            rb["scope"] = {"kind": "project", "ref": project}
            handle.insert("role_binding", rb)
            with handle.db() as conn:
                handle.tokens[name] = auth.issue_operator_token(
                    conn, rb["id"], on_behalf_of="test-operator"
                ).token
        yield handle


@requires_postgres
def test_case_1_the_runs_view_loads_and_keeps_the_rules(runs_api: Api) -> None:
    # The view as a viewer of P gets it at its route (getView), against the built-in loader's.
    got = runs_api.ws("GET", "/views/runs", "p-viewer")
    assert got.status == 200, got.body
    view = got.body
    assert view == _runs_view()
    assert view["builtin"] is True and view["id"] == "runs"
    spec_ = view["spec"]
    assert spec_["route"] == "/runs/{project_id}"
    assert views.errors(spec_) == []
    catalog = json.loads((ROOT / "spec" / "console-catalog.schema.json").read_text())
    names = {
        c["properties"]["component"]["const"]
        for c in catalog["$defs"].values()
        if isinstance(c, dict) and "const" in c.get("properties", {}).get("component", {})
    }
    shown = [c["component"] for c in components(spec_)]
    assert set(shown) <= names and {"Column", "Heading", "Table"} <= set(shown), shown
    assert [b["operation"] for b in spec_["bindings"]] == ["listRuns", "listRuns"]
    assert all("viewer" in permissions.OPERATIONS[b["operation"]].roles for b in spec_["bindings"])
    params = {b["path"]: b["params"] for b in spec_["bindings"]}
    assert params == {
        "/open": {"project_id": "{project_id}", "open": "true"},
        "/day": {"project_id": "{project_id}", "since": "{now-24h}"},
    }
    # Each row links to its item's view.
    tables = [c for c in components(spec_) if c["component"] == "Table"]
    assert [t["route"] for t in tables] == ["/items/{item_id}"] * 2
    assert all(t["linkFields"] == [{"name": "item_id", "field": "item_id"}] for t in tables)
    # The relative instant is a bounded query value only.
    doc = copy.deepcopy(spec_)
    doc["bindings"][1]["params"]["since"] = "{now-9000h}"
    assert views.errors(doc) == ["bindings/1/params/since: {now-<hours>h} is at most 8760 hours"]


@requires_postgres
def test_case_2_a_viewer_reads_the_runs_view_and_its_bindings_return_p_s_stays(
    runs_api: Api,
) -> None:
    # A viewer confined to P: the view, then each binding the console reads at /runs/P.
    got = runs_api.ws("GET", "/views/runs", "p-viewer")
    assert got.status == 200, got.body
    assert got.body == _runs_view()
    now = datetime.now(UTC)
    answers = {}
    for b in got.body["spec"]["bindings"]:
        path = _binding_path(b, {"project_id": RUNS_P}, now)
        reply = runs_api.ws("GET", path, "p-viewer")
        assert reply.status == 200, (b, reply.body)
        assert reply.body["next_cursor"] is None
        answers[b["path"]] = reply.body["items"]
        # The pages after the first, as the console reads them through next_cursor, hold the rest.
        paged: list[Any] = []
        cursor: str | None = ""
        while cursor is not None:
            more = f"&cursor={urllib.parse.quote(cursor, safe='')}" if cursor else ""
            page = runs_api.ws("GET", f"{path}&limit=1{more}", "p-viewer")
            assert page.status == 200, (b, page.body)
            paged += page.body["items"]
            cursor = page.body["next_cursor"]
        assert paged == answers[b["path"]], b
    opened = answers["/open"]
    assert [(r["item_id"], r["state"]) for r in opened] == [
        ("BUILD", "building"),
        ("OLD", "admitted"),
    ]
    assert (opened[0]["dispatch"], opened[0]["attempt"]) == (4, 1)
    assert opened[0]["owner"] and opened[0]["deadline"]
    # The last day: BUILD's two stays, not OLD's of three days ago, nor Q's.
    assert [(r["item_id"], r["state"]) for r in answers["/day"]] == [
        ("BUILD", "building"),
        ("BUILD", "admitted"),
    ]


@requires_postgres
def test_case_4_a_viewer_of_another_project_gets_its_refusal_not_p_s_stays(
    runs_api: Api,
) -> None:
    got = runs_api.ws("GET", "/views/runs", "q-viewer")
    assert got.status == 200, got.body
    now = datetime.now(UTC)
    refusal = runs_api.ws("GET", f"/runs?project_id={RUNS_P}", "q-viewer")
    assert refusal.status == 403, refusal.body
    for b in got.body["spec"]["bindings"]:
        reply = runs_api.ws("GET", _binding_path(b, {"project_id": RUNS_P}, now), "q-viewer")
        assert (reply.status, reply.body) == (403, refusal.body), b
        assert "BUILD" not in json.dumps(reply.body)
    # Its own project reads.
    first = got.body["spec"]["bindings"][0]
    own = runs_api.ws("GET", _binding_path(first, {"project_id": RUNS_Q}, now), "q-viewer")
    assert own.status == 200 and [r["item_id"] for r in own.body["items"]] == ["ELSE"]


# --- the chains view (sy-console-view-chains, owner intent I96) --------------------------------
#
# A user opens /chains/{project_id} in the console: it reads the built-in view through getView,
# fills its one binding (listItems state_kind=work) from the route and reads it as the viewer.
# Every value the view shows is named against listItems' response schema in spec/openapi.json.

CHAINS_P, CHAINS_Q = "proj-ch", "proj-chq"


def _unbound_values(view: dict[str, Any]) -> list[str]:
    """Every value the view shows that is not a field of its bound read's 200 response schema in
    spec/openapi.json, by the one shared check (sortyard.console.view_fields): each updateComponents
    message, each data-model path at any depth and each Table's row fields."""
    return view_fields.unbound_values(view["spec"])


@pytest.fixture
def chains_api() -> Iterator[Api]:
    """P holds BUILD (building, lane 'python'), FIX (fixing) and WAIT (admitted, in the queue);
    Q holds ELSE (building). Viewers confined to P and to Q are 'p-viewer' and 'q-viewer'."""
    from tests.verify_table import verify_table

    for handle in running_api():
        books = Ledger(functools.partial(psycopg.connect, handle.conninfo))
        now = datetime.now(UTC)
        seeded = (
            ("BUILD", CHAINS_P, "Being built", ["admitted", "building"], "python"),
            ("WAIT", CHAINS_P, "Waiting", ["admitted"], "python"),
            ("FIX", CHAINS_P, "Being fixed", ["admitted", "building", "fixing"], "web"),
            ("ELSE", CHAINS_Q, "Another project", ["admitted", "building"], "python"),
        )
        for item, project, title, states, lane in seeded:
            books.create_item(tenant=WS, item=item, project=project, title=title)
            with handle.db() as conn:
                conn.execute(
                    "INSERT INTO sortyard.item_spec (workspace_id, item_id, lane, repository,"
                    " base, needs, spec, merged_states) VALUES (%s, %s, %s, 'o/r', 'main', '[]',"
                    " '{}', %s)",
                    (WS, item, lane, ["merged"]),
                )
            _record(books, item, states, now - timedelta(hours=2))
        assert verify_table().state("building").kind == "work"
        assert verify_table().state("fixing").kind == "work"
        assert verify_table().state("admitted").kind == "queue"
        for name, project in (("p-viewer", CHAINS_P), ("q-viewer", CHAINS_Q)):
            handle.insert(
                "operator",
                {
                    "id": f"op-{name}",
                    "workspace_id": WS,
                    "subject": f"oidc|{name}",
                    "display_name": name,
                    "state": "active",
                },
            )
            rb = role_binding(f"rb-{name}", "operator", f"op-{name}", "viewer")
            rb["scope"] = {"kind": "project", "ref": project}
            handle.insert("role_binding", rb)
            with handle.db() as conn:
                handle.tokens[name] = auth.issue_operator_token(
                    conn, rb["id"], on_behalf_of="test-operator"
                ).token
        yield handle


@requires_postgres
def test_case_1_the_chains_view_validates_and_binds_only_response_fields(
    chains_api: Api,
) -> None:
    # The built-in loader has it, and a viewer of P reads the same view through getView.
    assert not any(e.startswith("chains.json") for e in views.builtin_errors())
    got = chains_api.ws("GET", "/views/chains", "p-viewer")
    assert got.status == 200, got.body
    view = got.body
    assert view == views.builtin_views()["chains"]
    assert (view["id"], view["builtin"]) == ("chains", True)
    spec_ = view["spec"]
    assert spec_["route"] == "/chains/{project_id}"
    assert views.errors(spec_) == []
    # Only catalog components.
    catalog = json.loads((ROOT / "spec" / "console-catalog.schema.json").read_text())
    names = {
        c["properties"]["component"]["const"]
        for c in catalog["$defs"].values()
        if isinstance(c, dict) and "const" in c.get("properties", {}).get("component", {})
    }
    shown = {c["component"] for c in components(spec_)}
    assert shown <= names and "Table" in shown, shown
    # One binding: listItems of the route's project, items in work, which a viewer may call.
    assert spec_["bindings"] == [
        {
            "path": "/work",
            "operation": "listItems",
            "params": {"project_id": "{project_id}", "state_kind": "work"},
            "refresh_seconds": 30,
        }
    ]
    assert "viewer" in permissions.OPERATIONS["listItems"].roles
    assert permissions.OPERATIONS["listItems"].method == "GET"
    # Every bound value, at any depth, is a field of the read's 200 response schema.
    assert _unbound_values(view) == []
    # No age: it is not a field of listItems.
    table = next(c for c in components(spec_) if c["component"] == "Table")
    assert [col["key"] for col in table["columns"]] == [
        "id",
        "title",
        "state",
        "lane",
        "entered_at",
    ]
    # Each row links to its item.
    assert table["route"] == "/items/{id}"
    assert table["linkFields"] == [{"name": "id", "field": "id"}]
    assert table["columns"][0]["kind"] == "link"

    # The check catches every value the read lacks, wherever in the view it is bound.
    def broken(change: Any) -> list[str]:
        doc = copy.deepcopy(view)
        change(next(c for c in components(doc["spec"]) if c["component"] == "Table"), doc)
        return _unbound_values(doc)

    assert broken(lambda t, _: t["columns"].append({"key": "age", "header": "A", "kind": "text"}))
    assert broken(lambda t, _: t["columns"][1].update(header={"@path": "/work/missing"}))
    assert broken(lambda t, _: t.update(empty={"@path": "/work/items/0/age"}))
    assert broken(lambda t, _: t["linkFields"][0].update(field="age"))
    assert broken(lambda t, _: t.update(rows={"@path": "/work/next_cursor"}))
    assert broken(lambda t, _: t.update(rows={"@path": "/elsewhere/items"}))
    assert broken(
        lambda _, d: components(d["spec"]).append(
            {"id": "x", "component": "Text", "text": {"@path": "/work/items/0/age"}}
        )
    )
    # A path that is a field (a row's title) passes, wherever it is bound.
    title = {"@path": "/work/items/0/title"}
    assert broken(lambda t, _: t["columns"][1].update(header=title)) == []


@requires_postgres
def test_case_2_the_chains_view_s_bound_read_returns_p_s_items_in_work(chains_api: Api) -> None:
    got = chains_api.ws("GET", "/views/chains", "p-viewer")
    assert got.status == 200, got.body
    data: dict[str, Any] = {}
    now = datetime.now(UTC)
    for b in got.body["spec"]["bindings"]:
        reply = chains_api.ws("GET", _binding_path(b, {"project_id": CHAINS_P}, now), "p-viewer")
        assert reply.status == 200, (b, reply.body)
        data[b["path"].strip("/")] = reply.body
    table = next(c for c in components(got.body["spec"]) if c["component"] == "Table")
    rows = _resolve(data, table["rows"]["@path"])
    keys = [col["key"] for col in table["columns"]]
    shown = [{k: r[k] for k in keys} for r in rows]
    # P's items in work, in creation order: not WAIT (in the queue), not Q's ELSE.
    assert [(r["id"], r["title"], r["state"], r["lane"]) for r in shown] == [
        ("BUILD", "Being built", "building", "python"),
        ("FIX", "Being fixed", "fixing", "web"),
    ]
    for r in shown:
        entered = datetime.fromisoformat(r["entered_at"])
        assert now - timedelta(hours=3) < entered < now


@requires_postgres
def test_case_4_a_chains_viewer_of_another_project_gets_its_refusal_not_p_s_items(
    chains_api: Api,
) -> None:
    got = chains_api.ws("GET", "/views/chains", "q-viewer")
    assert got.status == 200, got.body
    now = datetime.now(UTC)
    refusal = chains_api.ws("GET", f"/projects/{CHAINS_P}/items", "q-viewer")
    assert refusal.status == 403 and refusal.body["reason_code"] == "project_scope"
    for b in got.body["spec"]["bindings"]:
        reply = chains_api.ws("GET", _binding_path(b, {"project_id": CHAINS_P}, now), "q-viewer")
        assert (reply.status, reply.body) == (403, refusal.body), b
        assert "BUILD" not in json.dumps(reply.body) and "FIX" not in json.dumps(reply.body)
    # Its own project it reads through the same view.
    for b in got.body["spec"]["bindings"]:
        own = chains_api.ws("GET", _binding_path(b, {"project_id": CHAINS_Q}, now), "q-viewer")
        assert own.status == 200 and [r["id"] for r in own.body["items"]] == ["ELSE"]


# --- the delivery view (sy-console-view-delivery, owner intent I96) -------------------------
#
# A user opens /delivery/{project_id}: the console reads the built-in view through getView and
# reads its bindings (listRuns state=merged, listRuns open=true, getItemThroughput days=14) as the
# viewer, with the route's project. Every value the view shows is named against its read's
# response schema in spec/openapi.json, and these tests check that from the spec itself.

DELIVERY_P, DELIVERY_Q = "proj-b", "proj-a"


def _delivery_view() -> dict[str, Any]:
    return views.builtin_views()["delivery"]


def _check_bound_fields(spec_: dict[str, Any]) -> None:
    """The one shared field check (sortyard.console.view_fields): every updateComponents."""
    view_fields.check_bound_fields(spec_)


#: When the delivery fixture seeded its stays (the times the reads must return).
_DELIVERY_SEEDED: dict[str, datetime] = {}


@pytest.fixture
def delivery_api() -> Iterator[Api]:
    """P holds MERGED (admitted, then merged an hour ago) and BUILD (open, building); Q holds
    ELSE (merged too). Viewers confined to P and to Q: 'p-viewer' and 'q-viewer'."""
    for handle in running_api():
        books = Ledger(functools.partial(psycopg.connect, handle.conninfo))
        books.create_item(tenant=WS, item="MERGED", project=DELIVERY_P, title="Shipped change")
        books.create_item(tenant=WS, item="BUILD", project=DELIVERY_P, title="Being built")
        books.create_item(tenant=WS, item="ELSE", project=DELIVERY_Q, title="Another project")
        now = datetime.now(UTC)
        _DELIVERY_SEEDED["now"] = now
        _record(books, "MERGED", ["admitted", "merged"], now - timedelta(hours=1))
        _record(books, "BUILD", ["admitted", "building"], now - timedelta(hours=2))
        _record(books, "ELSE", ["admitted", "merged"], now - timedelta(hours=1))
        for name, project in (("p-viewer", DELIVERY_P), ("q-viewer", DELIVERY_Q)):
            handle.insert(
                "operator",
                {
                    "id": f"op-{name}",
                    "workspace_id": WS,
                    "subject": f"oidc|{name}",
                    "display_name": name,
                    "state": "active",
                },
            )
            rb = role_binding(f"rb-{name}", "operator", f"op-{name}", "viewer")
            rb["scope"] = {"kind": "project", "ref": project}
            handle.insert("role_binding", rb)
            with handle.db() as conn:
                handle.tokens[name] = auth.issue_operator_token(
                    conn, rb["id"], on_behalf_of="test-operator"
                ).token
        yield handle


def _read_delivery(api: Api, role: str, project: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """getView at /delivery/{project}, then each binding as the console reads it."""
    got = api.ws("GET", "/views/delivery", role)
    assert got.status == 200, got.body
    now = datetime.now(UTC)
    return got.body, {
        b["path"]: api.ws("GET", _binding_path(b, {"project_id": project}, now), role)
        for b in got.body["spec"]["bindings"]
    }


@requires_postgres
def test_delivery_case_1_the_view_validates_and_binds_only_response_fields(
    delivery_api: Api,
) -> None:
    got = delivery_api.ws("GET", "/views/delivery", "p-viewer")
    assert got.status == 200, got.body
    view = got.body
    assert view == _delivery_view()
    assert (view["id"], view["builtin"]) == ("delivery", True)
    spec_ = view["spec"]
    assert spec_["route"] == "/delivery/{project_id}"
    assert views.errors(spec_) == []
    assert not any(e.startswith("delivery.json") for e in views.builtin_errors())
    catalog = json.loads((ROOT / "spec" / "console-catalog.schema.json").read_text())
    names = {
        c["properties"]["component"]["const"]
        for c in catalog["$defs"].values()
        if isinstance(c, dict) and "const" in c.get("properties", {}).get("component", {})
    }
    shown = [c["component"] for c in components(spec_)]
    assert set(shown) <= names and {"Table", "Chart"} <= set(shown), shown
    # The bindings: listRuns and getItemThroughput only, each a GET a viewer may call.
    assert {b["operation"] for b in spec_["bindings"]} == {"listRuns", "getItemThroughput"}
    for b in spec_["bindings"]:
        op = permissions.OPERATIONS[b["operation"]]
        assert op.method == "GET" and "viewer" in op.roles, b
    params = {b["path"]: (b["operation"], b["params"]) for b in spec_["bindings"]}
    assert params == {
        "/merged": ("listRuns", {"project_id": "{project_id}", "state": "merged"}),
        "/open": ("listRuns", {"project_id": "{project_id}", "open": "true"}),
        "/throughput": ("getItemThroughput", {"project_id": "{project_id}", "days": 14}),
    }
    # Every value shown is a field of its read's response schema in spec/openapi.json.
    _check_bound_fields(spec_)
    tables = {c["id"]: c for c in components(spec_) if c["component"] == "Table"}
    assert set(tables) == {"merged", "open"}
    for t in tables.values():
        assert [col["key"] for col in t["columns"]] == ["item_id", "title", "state", "entered_at"]
        assert t["route"] == "/items/{item_id}"
        assert t["linkFields"] == [{"name": "item_id", "field": "item_id"}]
        assert t.get("empty")
    (chart,) = [c for c in components(spec_) if c["component"] == "Chart"]
    assert (chart["kind"], chart["data"]["@path"], chart["x"], chart["y"]) == (
        "bar",
        "/throughput/daily",
        "date",
        "merged",
    )

    # The check finds a field a read lacks wherever the view names one: a pull request link
    # column; and a bound path in a nested property (a column header, a table's empty message,
    # a chart's labels) or at a table's rows or a chart's data.
    def breaks(cid: str, change: Any) -> None:
        doc = copy.deepcopy(spec_)
        (c,) = [c for c in components(doc) if c["id"] == cid]
        change(c)
        with pytest.raises(AssertionError, match=r"no_such_field|pr_url"):
            _check_bound_fields(doc)

    bad = {"@path": "/throughput/no_such_field"}
    pr_column = {"key": "pr_url", "header": "PR", "kind": "text"}
    breaks("merged", lambda c: c["columns"].append(pr_column))
    breaks("merged", lambda c: c["linkFields"].append({"name": "pr", "field": "pr_url"}))
    breaks("merged", lambda c: c["columns"][0].update(header={"@path": "/merged/no_such_field"}))
    breaks("open", lambda c: c.update(empty={"@path": "/open/no_such_field"}))
    breaks("open", lambda c: c.update(rows={"@path": "/open/no_such_field"}))
    breaks("merges", lambda c: c.update(xLabel=bad))
    breaks("merges", lambda c: c.update(label=bad))
    breaks("merges", lambda c: c.update(y="no_such_field"))
    breaks("merges", lambda c: c.update(data={"@path": "/throughput/daily/0/no_such_field"}))


@requires_postgres
def test_delivery_case_2_a_viewer_reads_the_view_and_its_reads_return_p_s_rows(
    delivery_api: Api,
) -> None:
    view, replies = _read_delivery(delivery_api, "p-viewer", DELIVERY_P)
    assert {p: r.status for p, r in replies.items()} == {
        "/merged": 200,
        "/open": 200,
        "/throughput": 200,
    }, {p: r.body for p, r in replies.items()}
    answers = {p: r.body for p, r in replies.items()}
    tables = {c["id"]: c for c in components(view["spec"]) if c["component"] == "Table"}

    def rows(table: str) -> list[dict[str, Any]]:
        got = resolve(answers, tables[table]["rows"]["@path"])
        assert isinstance(got, list)
        return [{col["key"]: r[col["key"]] for col in tables[table]["columns"]} for r in got]

    # The seeded stays, whole: MERGED was admitted 50 and merged 40 minutes before the seed time,
    # BUILD admitted 110 and building 100 minutes before it. state=merged is MERGED's merged stay
    # alone; open=true is every stay not yet left, newest first: MERGED's merged stay (a terminal
    # stay is never left) and BUILD's building one, and neither admitted stay (both were left).
    seeded = _DELIVERY_SEEDED["now"]
    at = {
        "MERGED": seeded - timedelta(minutes=40),
        "BUILD": seeded - timedelta(minutes=100),
    }

    def when(rs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{**r, "entered_at": datetime.fromisoformat(r["entered_at"])} for r in rs]

    merged = rows("merged")
    assert when(merged) == [
        {
            "item_id": "MERGED",
            "title": "Shipped change",
            "state": "merged",
            "entered_at": at["MERGED"],
        },
    ]
    opened = rows("open")
    assert when(opened) == [
        {
            "item_id": "MERGED",
            "title": "Shipped change",
            "state": "merged",
            "entered_at": at["MERGED"],
        },
        {
            "item_id": "BUILD",
            "title": "Being built",
            "state": "building",
            "entered_at": at["BUILD"],
        },
    ]
    shown = json.dumps(merged + opened)
    assert "ELSE" not in shown and "Another project" not in shown
    # The chart: P's one merge, on its day, in the 14-day window.
    tp = answers["/throughput"]
    assert (tp["project_id"], tp["days"]) == (DELIVERY_P, 14)
    (chart,) = [c for c in components(view["spec"]) if c["component"] == "Chart"]
    daily = resolve(answers, chart["data"]["@path"])
    by_day = {d[chart["x"]]: d[chart["y"]] for d in daily}
    merge_day = at["MERGED"].astimezone(UTC).date().isoformat()
    assert len(by_day) == 14 and by_day[merge_day] == 1
    assert all(n == 0 for day, n in by_day.items() if day != merge_day)


@requires_postgres
def test_delivery_case_4_a_viewer_of_another_project_gets_its_refusal_not_p_s_rows(
    delivery_api: Api,
) -> None:
    refusal = delivery_api.ws("GET", f"/runs?project_id={DELIVERY_P}", "q-viewer")
    assert refusal.status == 403 and refusal.body["reason_code"] == "project_scope"
    _, replies = _read_delivery(delivery_api, "q-viewer", DELIVERY_P)
    assert set(replies) == {"/merged", "/open", "/throughput"}
    for path, reply in replies.items():
        assert (reply.status, reply.body) == (403, refusal.body), path
        for secret in ("MERGED", "BUILD", "Shipped change", "daily"):
            assert secret not in json.dumps(reply.body), path
    # The same view on its own project reads Q's rows, and only those.
    _, own = _read_delivery(delivery_api, "q-viewer", DELIVERY_Q)
    assert all(r.status == 200 for r in own.values()), {p: r.body for p, r in own.items()}
    assert [r["item_id"] for r in own["/merged"].body["items"]] == ["ELSE"]
    assert sum(d["merged"] for d in own["/throughput"].body["daily"]) == 1


# --- the field-check rule, one shared check (sy-console-view-delivery's review findings) ---------
# Every value a view shows is a field of its bound read's 200 response schema in spec/openapi.json.
# One check (sortyard.console.view_fields) walks every updateComponents message of a view, and every
# built-in view file is checked by it here, as a viewer reads it through getView.


@pytest.fixture
def plain_api() -> Iterator[Api]:
    """An API with no stored views: every built-in view is served as shipped."""
    yield from running_api()


def _with_later_update(base: dict[str, Any], component: dict[str, Any]) -> dict[str, Any]:
    """The view with a second updateComponents message: the component, and the surface root
    again with the component as its last child, so it is shown."""
    out = copy.deepcopy(base)
    root = copy.deepcopy(next(c for c in components(out) if c["id"] == "root"))
    root["children"] = [*root["children"], component["id"]]
    out["a2ui"].append(
        {
            "version": "1.0",
            "updateComponents": {
                "surfaceId": out["a2ui"][0]["createSurface"]["surfaceId"],
                "components": [root, component],
            },
        }
    )
    return out


def _store_view(handle: Api, view_id: str, doc: dict[str, Any]) -> None:
    with handle.db() as conn:
        conn.execute(
            "INSERT INTO sortyard.console_view"
            " (workspace_id, id, title, route, spec, version, created_by)"
            " VALUES (%s, %s, %s, %s, %s, 1, %s)",
            [WS, view_id, view_id, doc["route"], Jsonb(doc), Jsonb(ACTOR)],
        )


@requires_postgres
def test_field_check_case_1_a_later_message_s_bad_path_fails_the_shared_check(
    plain_api: Api,
) -> None:
    shipped = views.builtin_views()["throughput"]["spec"]
    late = {"id": "late", "component": "Text"}
    variants = {
        # Bad: a path the read's response lacks, an empty segment ("" is no field of
        # /throughput), and a path under no binding.
        "late-bad": {**late, "text": {"@path": "/throughput/no_such_field"}},
        "late-empty": {**late, "text": {"@path": "/throughput//window/merged"}},
        "late-unbound": {**late, "text": {"@path": "/nowhere/merged"}},
        # Good: a path the first message binds.
        "late-good": {**late, "text": {"@path": "/throughput/window/merged"}},
    }
    for view_id, component in variants.items():
        doc = _with_later_update(shipped, component)
        assert views.errors(doc) == [], view_id
        _store_view(plain_api, view_id, doc)
    served = {}
    for view_id in variants:
        got = plain_api.ws("GET", f"/views/{view_id}", "viewer")
        assert got.status == 200, (view_id, got.body)
        assert got.body["builtin"] is False
        served[view_id] = got.body["spec"]
    with pytest.raises(AssertionError, match=r"late/text: /throughput/no_such_field: "):
        view_fields.check_bound_fields(served["late-bad"])
    with pytest.raises(AssertionError, match=r"late/text: /throughput//window/merged: .*'' is not"):
        view_fields.check_bound_fields(served["late-empty"])
    with pytest.raises(AssertionError, match=r"late/text: /nowhere/merged: under no binding"):
        view_fields.check_bound_fields(served["late-unbound"])
    view_fields.check_bound_fields(served["late-good"])


@requires_postgres
def test_field_check_case_1_a_read_whose_response_is_another_schema_file_is_checked_there(
    plain_api: Api,
) -> None:
    """getTask's 200 response is a $ref to task.schema.json: its fields are that file's."""
    shipped = views.builtin_views()["throughput"]["spec"]
    for view_id, pointer in (("task-good", "/task/title"), ("task-bad", "/task/no_such_field")):
        late = {"id": "late", "component": "Text", "text": {"@path": pointer}}
        doc = _with_later_update(shipped, late)
        task = {"path": "/task", "operation": "getTask", "params": {"task_id": "T-1"}}
        doc["bindings"] = [*doc["bindings"], task]
        _store_view(plain_api, view_id, doc)
    good = plain_api.ws("GET", "/views/task-good", "viewer")
    assert good.status == 200, good.body
    view_fields.check_bound_fields(good.body["spec"])
    bad = plain_api.ws("GET", "/views/task-bad", "viewer")
    assert bad.status == 200, bad.body
    with pytest.raises(AssertionError, match=r"late/text: /task/no_such_field: getTask: "):
        view_fields.check_bound_fields(bad.body["spec"])


@requires_postgres
def test_field_check_case_2_every_builtin_view_passes_the_shared_check(plain_api: Api) -> None:
    files = view_fields.builtin_view_files()
    names = {f.stem for f in files}
    expected = {"board", "project", "runs", "throughput", "pickup", "chains", "delivery"}
    expected |= {"overview"}
    assert expected <= names
    for f in files:
        got = plain_api.ws("GET", f"/views/{f.stem}", "viewer")
        assert got.status == 200, (f.name, got.body)
        assert got.body["builtin"] is True, f.name
        assert got.body["spec"] == json.loads(f.read_text())["spec"], f.name
        assert view_fields.unbound_values(got.body["spec"]) == [], f.name


# --- the shared check reads allOf and createSurface (sy-console-view-delivery's review, finding 3;
# sy-console-view-requests' review, finding 1) ----------------------------------------------------


@requires_postgres
def test_all_of_case_1_a_field_declared_through_all_of_passes_and_an_undeclared_one_fails(
    plain_api: Api,
) -> None:
    """getTask's id is declared through task.schema.json's allOf (common.schema.json's
    object_base): a view binding /task/id passes the shared check, /task/no_such_field fails it,
    naming the component and the path."""
    shipped = views.builtin_views()["throughput"]["spec"]
    for view_id, pointer in (("task-id", "/task/id"), ("task-none", "/task/no_such_field")):
        late = {"id": "late", "component": "Text", "text": {"@path": pointer}}
        doc = _with_later_update(shipped, late)
        task = {"path": "/task", "operation": "getTask", "params": {"task_id": "T-1"}}
        doc["bindings"] = [*doc["bindings"], task]
        assert views.errors(doc) == [], view_id
        _store_view(plain_api, view_id, doc)
    good = plain_api.ws("GET", "/views/task-id", "viewer")
    assert good.status == 200, good.body
    view_fields.check_bound_fields(good.body["spec"])
    bad = plain_api.ws("GET", "/views/task-none", "viewer")
    assert bad.status == 200, bad.body
    with pytest.raises(AssertionError, match=r"late/text: /task/no_such_field: getTask: "):
        view_fields.check_bound_fields(bad.body["spec"])


def _with_inline_create(base: dict[str, Any], component: dict[str, Any]) -> dict[str, Any]:
    """The view with the component given inline in its createSurface message."""
    out = copy.deepcopy(base)
    create = out["a2ui"][0]["createSurface"]
    create["components"] = [*(create.get("components") or []), component]
    return out


@requires_postgres
def test_all_of_case_2_a_create_surface_component_is_checked(plain_api: Api) -> None:
    """A component inline in a createSurface message bound to a field /items does not have fails
    the shared check; the same component bound to a real field passes."""
    shipped = views.builtin_views()["requests"]["spec"]
    assert any(b["path"] == "/items" for b in shipped["bindings"])
    for view_id, pointer in (
        ("inline-bad", "/items/field_that_does_not_exist"),
        ("inline-good", "/items/next_cursor"),
    ):
        inline = {"id": "inline", "component": "Text", "text": {"@path": pointer}}
        doc = _with_inline_create(shipped, inline)
        assert views.errors(doc) == [], (view_id, views.errors(doc))
        _store_view(plain_api, view_id, doc)
    bad = plain_api.ws("GET", "/views/inline-bad", "viewer")
    assert bad.status == 200, bad.body
    assert bad.body["spec"]["a2ui"][0]["createSurface"]["components"][-1]["id"] == "inline"
    with pytest.raises(
        AssertionError, match=r"inline/text: /items/field_that_does_not_exist: listItems: "
    ):
        view_fields.check_bound_fields(bad.body["spec"])
    good = plain_api.ws("GET", "/views/inline-good", "viewer")
    assert good.status == 200, good.body
    view_fields.check_bound_fields(good.body["spec"])


@requires_postgres
def test_all_of_case_3_every_builtin_view_still_passes_the_shared_check(plain_api: Api) -> None:
    files = view_fields.builtin_view_files()
    assert files
    for f in files:
        got = plain_api.ws("GET", f"/views/{f.stem}", "viewer")
        assert got.status == 200, (f.name, got.body)
        assert view_fields.unbound_values(got.body["spec"]) == [], f.name


# --- the shared check reads every declaration of a composed field (the fix round's findings:
# allof-drops-nested-fields, allof-rejects-composed-arrays, allof-drops-ref-siblings) ----------
#
# No read's response composes a field this way today, so the read is a stand-in ("composed")
# whose 200 schema the check is pointed at; the view, its bindings and the check are the real ones.

_OBJECT_BASE = "common.schema.json#/$defs/object_base"
_LEFT = {"properties": {"payload": {"type": "object", "properties": {"left": {"type": "string"}}}}}
_RIGHT = {
    "properties": {"payload": {"type": "object", "properties": {"right": {"type": "string"}}}}
}
_ROW = {"type": "object", "properties": {"right": {"type": "string"}, "n": {"type": "integer"}}}
_COMPOSED_SCHEMAS: dict[str, dict[str, Any]] = {
    # Two allOf branches each declare payload, with different child fields, in either order.
    "nested left first": {"type": "object", "allOf": [_LEFT, _RIGHT]},
    "nested right first": {"type": "object", "allOf": [_RIGHT, _LEFT]},
    # rows' type and items declared by separate allOf branches.
    "composed rows": {
        "type": "object",
        "properties": {"rows": {"allOf": [{"type": "array"}, {"items": _ROW}]}},
    },
    # A branch holding a $ref and sibling properties: both the target's and the siblings' count.
    "ref siblings": {
        "type": "object",
        "allOf": [
            {
                "properties": {
                    "payload": {
                        "$ref": _OBJECT_BASE,
                        "properties": {"right": {"type": "string"}},
                    }
                }
            },
            {"$ref": _OBJECT_BASE, "properties": {"extra": {"type": "string"}}},
        ],
    },
}


def _composed_view(*components: dict[str, Any]) -> dict[str, Any]:
    return {
        "bindings": [{"path": "/data", "operation": "composed"}],
        "a2ui": [
            {"version": "v0.9", "createSurface": {"surfaceId": "s"}},
            {"version": "v0.9", "updateComponents": {"surfaceId": "s", "components": components}},
        ],
    }


def _text(pointer: str) -> dict[str, Any]:
    return {"id": "t", "component": "Text", "text": {"@path": pointer}}


@pytest.mark.parametrize(
    ("schema", "pointer", "ok"),
    [
        ("nested left first", "/data/payload/left", True),
        ("nested left first", "/data/payload/right", True),
        ("nested left first", "/data/payload/neither", False),
        ("nested right first", "/data/payload/left", True),
        ("nested right first", "/data/payload/right", True),
        ("nested right first", "/data/payload/neither", False),
        ("composed rows", "/data/rows/0/right", True),
        ("composed rows", "/data/rows/0/nope", False),
        ("composed rows", "/data/rows/first", False),
        ("ref siblings", "/data/payload/right", True),
        ("ref siblings", "/data/payload/id", True),
        ("ref siblings", "/data/payload/nope", False),
        ("ref siblings", "/data/extra", True),
        ("ref siblings", "/data/workspace_id", True),
        ("ref siblings", "/data/nope", False),
    ],
)
def test_composed_field_every_declaration_counts(
    monkeypatch: pytest.MonkeyPatch, schema: str, pointer: str, ok: bool
) -> None:
    monkeypatch.setattr(
        view_fields, "response_schema", lambda op: (_COMPOSED_SCHEMAS[schema], "openapi.json")
    )
    problems = view_fields.unbound_values(_composed_view(_text(pointer)))
    if ok:
        assert problems == []
    else:
        assert len(problems) == 1 and problems[0].startswith(f"t/text: {pointer}: composed: ")


def test_composed_rows_are_a_list_to_a_table_and_a_chart(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        view_fields,
        "response_schema",
        lambda op: (_COMPOSED_SCHEMAS["composed rows"], "openapi.json"),
    )
    table = {
        "id": "tbl",
        "component": "Table",
        "rows": {"@path": "/data/rows"},
        "columns": [{"key": "right", "label": "Right"}],
    }
    chart = {
        "id": "ch",
        "component": "Chart",
        "data": {"@path": "/data/rows"},
        "x": "right",
        "y": "n",
    }
    assert view_fields.unbound_values(_composed_view(table, chart)) == []
    table["columns"] = [{"key": "nope", "label": "Nope"}]
    chart["y"] = "nope"
    assert view_fields.unbound_values(_composed_view(table, chart)) == [
        "tbl/columns/0/key: /data/rows/0/nope: composed: 'nope' is not a field of ['n', 'right']",
        "ch/y: /data/rows/0/nope: composed: 'nope' is not a field of ['n', 'right']",
    ]


# --- the overview view (sy-console-view-overview, owner intent I96) -------------------------
#
# A user opens /overview/{project_id}: the console reads the built-in view through getView and
# reads its bindings (listItemProjects; getItemThroughput days=1; listItems state_kind=decision
# and state_kind=need) as the viewer, with the route's project. Every value the view shows is
# checked against its read's 200 response schema in spec/openapi.json.

OVERVIEW_P, OVERVIEW_Q = "proj-ov", "proj-else"
#: When the overview fixture seeded its items.
_OVERVIEW_SEEDED: dict[str, datetime] = {}
#: P's items: (id, title, states, lane, hours before the seed time the first state was entered).
_OVERVIEW_ITEMS = (
    ("QUEUED", "Waiting its turn", ["admitted"], "python", 5),
    ("BUILT", "Being built", ["admitted", "building"], "python", 4),
    ("STUCK", "Needs a person", ["admitted", "building", "escalated"], "web", 3),
    ("ASK", "Needs a decision", ["admitted", "building", "decision"], "web", 2),
    ("ASK2", "Another decision", ["admitted", "decision"], "python", 1),
)


@pytest.fixture
def overview_api() -> Iterator[Api]:
    """P holds one item in the queue, one in work, one waiting on a person, two awaiting a
    decision and one merged minutes ago; Q holds ELSE, awaiting a decision. Viewers confined to
    P and to Q: 'p-viewer' and 'q-viewer'."""
    for handle in running_api():
        books = Ledger(functools.partial(psycopg.connect, handle.conninfo))
        now = datetime.now(UTC)
        _OVERVIEW_SEEDED["now"] = now
        ago = timedelta(hours=1)
        seeded = [
            *((i, OVERVIEW_P, t, st, lane, now - h * ago) for i, t, st, lane, h in _OVERVIEW_ITEMS),
            ("SHIPPED", OVERVIEW_P, "Shipped", ["admitted", "merged"], "python", now - ago / 2.4),
            (
                "ELSE",
                OVERVIEW_Q,
                "Another project",
                ["admitted", "decision"],
                "python",
                now - 6 * ago,
            ),
        ]
        for item, project, title, states, lane, start in seeded:
            books.create_item(tenant=WS, item=item, project=project, title=title)
            with handle.db() as conn:
                conn.execute(
                    "INSERT INTO sortyard.item_spec (workspace_id, item_id, lane, repository,"
                    " base, needs, spec, merged_states) VALUES (%s, %s, %s, 'o/r', 'main', '[]',"
                    " '{}', %s)",
                    (WS, item, lane, ["merged"]),
                )
            _record(books, item, states, start)
        for name, project in (("p-viewer", OVERVIEW_P), ("q-viewer", OVERVIEW_Q)):
            handle.insert(
                "operator",
                {
                    "id": f"op-{name}",
                    "workspace_id": WS,
                    "subject": f"oidc|{name}",
                    "display_name": name,
                    "state": "active",
                },
            )
            rb = role_binding(f"rb-{name}", "operator", f"op-{name}", "viewer")
            rb["scope"] = {"kind": "project", "ref": project}
            handle.insert("role_binding", rb)
            with handle.db() as conn:
                handle.tokens[name] = auth.issue_operator_token(
                    conn, rb["id"], on_behalf_of="test-operator"
                ).token
        yield handle


def _read_overview(api: Api, role: str, project: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """getView at /overview/{project}, then each binding as the console reads it."""
    got = api.ws("GET", "/views/overview", role)
    assert got.status == 200, got.body
    now = datetime.now(UTC)
    return got.body, {
        b["path"]: api.ws("GET", _binding_path(b, {"project_id": project}, now), role)
        for b in got.body["spec"]["bindings"]
    }


def _row_value(row: dict[str, Any], key: str) -> Any:
    """A Table cell's value: the row field `key`, or a nested one when the key has "/"."""
    if key in row or "/" not in key:
        return row[key]
    value: Any = row
    for seg in key.split("/"):
        value = value[seg]
    return value


@requires_postgres
def test_overview_case_1_the_view_validates_and_binds_only_response_fields(
    overview_api: Api,
) -> None:
    got = overview_api.ws("GET", "/views/overview", "p-viewer")
    assert got.status == 200, got.body
    view = got.body
    assert view == views.builtin_views()["overview"]
    assert (view["id"], view["builtin"]) == ("overview", True)
    spec_ = view["spec"]
    assert spec_["route"] == "/overview/{project_id}"
    assert views.errors(spec_) == []
    assert not any(e.startswith("overview.json") for e in views.builtin_errors())
    catalog = json.loads((ROOT / "spec" / "console-catalog.schema.json").read_text())
    names = {
        c["properties"]["component"]["const"]
        for c in catalog["$defs"].values()
        if isinstance(c, dict) and "const" in c.get("properties", {}).get("component", {})
    }
    shown = [c["component"] for c in every_component(spec_)]
    assert set(shown) <= names and {"Table", "Stat"} <= set(shown), shown
    # The bindings: listItemProjects, getItemThroughput and listItems, each a GET a viewer may call.
    ops = {"listItemProjects", "getItemThroughput", "listItems"}
    assert {b["operation"] for b in spec_["bindings"]} == ops
    for b in spec_["bindings"]:
        op = permissions.OPERATIONS[b["operation"]]
        assert op.method == "GET" and "viewer" in op.roles, b
    params = {b["path"]: (b["operation"], b.get("params")) for b in spec_["bindings"]}
    assert params == {
        "/projects": ("listItemProjects", None),
        "/today": ("getItemThroughput", {"project_id": "{project_id}", "days": 1}),
        "/decision": ("listItems", {"project_id": "{project_id}", "state_kind": "decision"}),
        "/need": ("listItems", {"project_id": "{project_id}", "state_kind": "need"}),
    }
    # Every value shown, in every updateComponents message, is a field of its read's response.
    updates = [m for m in spec_["a2ui"] if "updateComponents" in m]
    assert updates
    _check_bound_fields(spec_)
    # The projects table: each project's open items by state kind, rows linking to its board.
    by_id = {c["id"]: c for c in every_component(spec_)}
    projects = by_id["projects"]
    assert projects["rows"] == {"@path": "/projects/items"}
    assert [c["key"] for c in projects["columns"]] == [
        "project_id",
        "counts/queue",
        "counts/work",
        "counts/need",
        "counts/decision",
    ]
    assert projects["route"] == "/board/{project_id}"
    assert projects["linkFields"] == [{"name": "project_id", "field": "project_id"}]
    # The tiles: merges today, and the oldest open item of each state kind.
    assert by_id["merged_today"]["value"] == {"@path": "/today/window/merged"}
    # One tile per kind (a Card around a Column), so the item, its state and its age stay together.
    tiles = [f"oldest_{kind}_tile" for kind in ("queue", "work", "need", "decision")]
    assert by_id["tiles"]["children"] == ["merged_today", *tiles]
    for kind in ("queue", "work", "need", "decision"):
        card = by_id[f"oldest_{kind}_tile"]
        assert (card["component"], card["child"]) == ("Card", f"oldest_{kind}_group")
        group = by_id[f"oldest_{kind}_group"]
        assert group["component"] == "Column"
        assert group["children"] == [f"oldest_{kind}", f"oldest_{kind}_age"]
        tile, age = by_id[f"oldest_{kind}"], by_id[f"oldest_{kind}_age"]
        assert tile["value"] == {"@path": f"/today/oldest_open/{kind}/item_id"}
        assert tile["delta"] == {"@path": f"/today/oldest_open/{kind}/state"}
        assert age["value"] == {"@path": f"/today/oldest_open/{kind}/age_seconds"}
    for table in ("decision", "need"):
        t = by_id[table]
        assert t["rows"] == {"@path": f"/{table}/items"}
        assert [c["key"] for c in t["columns"]] == ["id", "title", "state", "lane", "entered_at"]
        assert t["route"] == "/items/{id}"
        assert t["linkFields"] == [{"name": "id", "field": "id"}]
        assert t.get("empty")

    # The check finds a field a read lacks wherever the view names one.
    def breaks(cid: str, change: Any) -> None:
        doc = copy.deepcopy(spec_)
        (c,) = [c for c in components(doc) if c["id"] == cid]
        change(c)
        with pytest.raises(AssertionError, match=r"no_such_field|owner|total|stale"):
            _check_bound_fields(doc)

    total = {"key": "counts/total", "header": "T", "kind": "count"}
    owner = {"key": "owner", "header": "O", "kind": "text"}
    breaks("projects", lambda c: c["columns"].append(total))
    breaks("projects", lambda c: c["columns"].append(owner))
    breaks("oldest_queue", lambda c: c.update(value={"@path": "/today/oldest_open/stale/item_id"}))
    breaks("oldest_work", lambda c: c.update(delta={"@path": "/today/oldest_open/work/owner"}))
    breaks("merged_today", lambda c: c.update(value={"@path": "/today/window/no_such_field"}))
    breaks("need", lambda c: c["linkFields"].append({"name": "o", "field": "no_such_field"}))
    breaks("decision", lambda c: c.update(empty={"@path": "/decision/no_such_field"}))

    # A later updateComponents message the catalog accepts is checked as the first is: one that
    # replaces a shown tile or table with a field its read lacks is found.
    def breaks_later(component: dict[str, Any], match: str) -> None:
        doc = copy.deepcopy(spec_)
        later = {"surfaceId": "overview", "components": [component]}
        doc["a2ui"].append({"version": "1.0", "updateComponents": later})
        assert views.errors(doc) == [], views.errors(doc)
        with pytest.raises(AssertionError, match=match):
            _check_bound_fields(doc)

    merged = {**by_id["merged_today"], "value": {"@path": "/today/window/nonexistent"}}
    breaks_later(merged, "merged_today.*nonexistent")
    need = copy.deepcopy(by_id["need"])
    need["columns"].append({"key": "no_such_field", "header": "O", "kind": "text"})
    breaks_later(need, "need.*no_such_field")
    age = {**by_id["oldest_work_age"], "value": {"@path": "/today/oldest_open/work/stale"}}
    breaks_later(age, "oldest_work_age.*stale")


@requires_postgres
def test_overview_case_2_the_bound_reads_return_p_s_rows(overview_api: Api) -> None:
    view, replies = _read_overview(overview_api, "p-viewer", OVERVIEW_P)
    assert {p: r.status for p, r in replies.items()} == {
        "/projects": 200,
        "/today": 200,
        "/decision": 200,
        "/need": 200,
    }, {p: r.body for p, r in replies.items()}
    answers = {p: r.body for p, r in replies.items()}
    by_id = {c["id"]: c for c in every_component(view["spec"])}

    def rows(table: str) -> list[dict[str, Any]]:
        got = resolve(answers, by_id[table]["rows"]["@path"])
        assert isinstance(got, list)
        keys = [c["key"] for c in by_id[table]["columns"]]
        return [{k: _row_value(r, k) for k in keys} for r in got]

    # The projects table: P alone (the viewer is confined to it), its open items by kind.
    assert rows("projects") == [
        {
            "project_id": OVERVIEW_P,
            "counts/queue": 1,
            "counts/work": 1,
            "counts/need": 1,
            "counts/decision": 2,
        }
    ]
    # The tiles: P's merge today, and the item longest in each kind's state.
    seeded = _OVERVIEW_SEEDED["now"]
    merged_at = seeded - timedelta(minutes=5)
    today = datetime.now(UTC).date()
    assert resolve(answers, by_id["merged_today"]["value"]["@path"]) == (
        1 if merged_at.date() == today else 0
    )
    # Each item's last state was entered 10 minutes per state after its start.
    entered = {
        i: seeded - timedelta(hours=h) + timedelta(minutes=10 * len(st))
        for i, _, st, _, h in _OVERVIEW_ITEMS
    }
    expect = {
        "queue": ("QUEUED", "admitted"),
        "work": ("BUILT", "building"),
        "need": ("STUCK", "escalated"),
        "decision": ("ASK", "decision"),
    }
    for kind, (item, state) in expect.items():
        tile, age = by_id[f"oldest_{kind}"], by_id[f"oldest_{kind}_age"]
        assert resolve(answers, tile["value"]["@path"]) == item, kind
        assert resolve(answers, tile["delta"]["@path"]) == state, kind
        seconds = resolve(answers, age["value"]["@path"])
        expected = (datetime.now(UTC) - entered[item]).total_seconds()
        assert isinstance(seconds, int) and abs(seconds - expected) < 120, (kind, seconds, expected)

    def when(rs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{**r, "entered_at": datetime.fromisoformat(r["entered_at"])} for r in rs]

    # The two tables: P's items awaiting a decision and waiting on a person, in creation order.
    assert when(rows("decision")) == [
        {
            "id": "ASK",
            "title": "Needs a decision",
            "state": "decision",
            "lane": "web",
            "entered_at": entered["ASK"],
        },
        {
            "id": "ASK2",
            "title": "Another decision",
            "state": "decision",
            "lane": "python",
            "entered_at": entered["ASK2"],
        },
    ]
    assert when(rows("need")) == [
        {
            "id": "STUCK",
            "title": "Needs a person",
            "state": "escalated",
            "lane": "web",
            "entered_at": entered["STUCK"],
        }
    ]
    shown = json.dumps(answers)
    assert "ELSE" not in shown and OVERVIEW_Q not in shown


@requires_postgres
def test_overview_case_4_a_viewer_of_another_project_gets_its_refusal_not_p_s_rows(
    overview_api: Api,
) -> None:
    refusal = overview_api.ws("GET", f"/projects/{OVERVIEW_P}/items", "q-viewer")
    assert refusal.status == 403 and refusal.body["reason_code"] == "project_scope"
    _, replies = _read_overview(overview_api, "q-viewer", OVERVIEW_P)
    assert set(replies) == {"/projects", "/today", "/decision", "/need"}
    # Every read bound to P is refused as P's own read is.
    for path in ("/today", "/decision", "/need"):
        reply = replies[path]
        assert (reply.status, reply.body["reason_code"]) == (403, "project_scope"), path
    # The projects read names no project: Q's viewer sees Q's counts alone, never P's.
    assert replies["/projects"].status == 200
    assert [r["project_id"] for r in replies["/projects"].body["items"]] == [OVERVIEW_Q]
    for path, reply in replies.items():
        for secret in (OVERVIEW_P, "QUEUED", "BUILT", "STUCK", "ASK", "Needs a"):
            assert secret not in json.dumps(reply.body), path
    # The same view on its own project reads Q's rows, and only those.
    _, own = _read_overview(overview_api, "q-viewer", OVERVIEW_Q)
    assert all(r.status == 200 for r in own.values()), {p: r.body for p, r in own.items()}
    assert [r["id"] for r in own["/decision"].body["items"]] == ["ELSE"]
    assert own["/need"].body["items"] == []
    assert own["/today"].body["oldest_open"]["decision"]["item_id"] == "ELSE"


# --- the requests view (sy-console-view-requests, owner intent I96) -------------------------
#
# A user opens /requests/{project_id} in the console: the console reads the built-in view
# through getView and reads its two bindings (listBacklog, listItems) as the viewer. These tests
# make the same requests through the real API on a real Postgres: backlog entries written
# through the API, items and their stays through the kernel's ledger.

REQ_P, REQ_Q = "proj-b", "proj-a"
REQUESTS_READS = {"listBacklog", "listItems"}


def _requests_view() -> dict[str, Any]:
    return views.builtin_views()["requests"]


def _openapi() -> dict[str, Any]:
    doc: dict[str, Any] = json.loads((ROOT / "spec" / "openapi.json").read_text())
    return doc


def _deref(doc: dict[str, Any], node: Any) -> Any:
    """Follow in-document $refs (the response schemas name components.schemas by $ref)."""
    while isinstance(node, dict) and isinstance(node.get("$ref"), str):
        ref = node["$ref"]
        if not ref.startswith("#/"):
            return node
        node = _resolve(doc, ref[1:])
    return node


def _response_schema(operation_id: str) -> dict[str, Any]:
    doc = _openapi()
    for item in doc["paths"].values():
        get = item.get("get")
        if isinstance(get, dict) and get.get("operationId") == operation_id:
            schema = get["responses"]["200"]["content"]["application/json"]["schema"]
            return _deref(doc, schema)  # type: ignore[no-any-return]
    raise AssertionError(f"{operation_id} is not a GET operation of spec/openapi.json")


def _schema_at(schema: dict[str, Any], segments: list[str]) -> dict[str, Any] | None:
    """The response schema at a data-model path inside one binding's answer, or None."""
    doc = _openapi()
    node: Any = _deref(doc, schema)
    for seg in segments:
        props = node.get("properties", {}) if isinstance(node, dict) else {}
        if seg not in props:
            return None
        node = _deref(doc, props[seg])
    return node if isinstance(node, dict) else None


def _requests_tables() -> dict[str, dict[str, Any]]:
    comps = _requests_view()["spec"]["a2ui"][1]["updateComponents"]["components"]
    return {c["id"]: c for c in comps if c["component"] == "Table"}


def _path_bindings(node: Any) -> Iterator[str]:
    """Every data-model path ({"@path": ...}) anywhere in a component, nested values included."""
    if isinstance(node, dict):
        if isinstance(node.get("@path"), str):
            yield node["@path"]
        for value in node.values():
            yield from _path_bindings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _path_bindings(value)


def _unbound_fields(view: dict[str, Any]) -> list[str]:
    """Every value a view shows that is not a field of its bound read's response schema in
    spec/openapi.json: each @path of every component of every A2UI message (headings, texts,
    stats, table rows, any other), resolved through the binding that writes its data-model
    path; and each row field a Table shows or links by (columns' keys, linkFields' fields),
    against the schema of its rows. A component other than Table bound to a list is reported,
    as its row fields are not checked here."""
    doc = _openapi()
    bindings = {b["path"]: b for b in view["spec"]["bindings"]}
    bad: list[str] = []

    def schema_of(pointer: str) -> dict[str, Any] | None:
        segs = [s.replace("~1", "/").replace("~0", "~") for s in pointer.strip("/").split("/")]
        for n in range(len(segs), 0, -1):
            binding = bindings.get("/" + "/".join(segs[:n]))
            if binding is None:
                continue
            node: Any = _response_schema(binding["operation"])
            for seg in segs[n:]:
                node = _deref(doc, node)
                if not isinstance(node, dict):
                    return None
                if node.get("type") == "array" and seg.isdigit():
                    node = node.get("items")
                elif seg in node.get("properties", {}):
                    node = node["properties"][seg]
                else:
                    return None
            node = _deref(doc, node)
            return node if isinstance(node, dict) else None
        return None

    for message in view["spec"]["a2ui"]:
        body = message.get("updateComponents") or {}
        for comp in body.get("components", []):
            for pointer in _path_bindings(comp):
                schema = schema_of(pointer)
                if schema is None:
                    bad.append(f"{comp['id']}: {pointer}")
                    continue
                if schema.get("type") != "array":
                    continue
                if comp["component"] != "Table" or comp.get("rows") != {"@path": pointer}:
                    bad.append(f"{comp['id']}: {pointer} is a list whose row fields are unchecked")
                    continue
                row = _deref(doc, schema.get("items", {}))
                fields = [c["key"] for c in comp.get("columns", [])]
                fields += [f["field"] for f in comp.get("linkFields", [])]
                bad += [
                    f"{comp['id']}: {pointer}[].{f}"
                    for f in fields
                    if f not in row.get("properties", {})
                ]
    return bad


@pytest.fixture
def requests_api() -> Iterator[Api]:
    """P's backlog holds rq-low, rq-mid, rq-top (ranked to the top) and rq-gone (dropped); P's
    items are RQ-OPEN (building), RQ-DONE (merged) and RQ-OFF (withdrawn); Q holds rq-else and
    RQ-ELSE. Viewers confined to P and to Q are seeded as 'p-viewer' and 'q-viewer'."""
    for handle in running_api():
        for eid, project in (
            ("rq-low", REQ_P),
            ("rq-mid", REQ_P),
            ("rq-top", REQ_P),
            ("rq-gone", REQ_P),
            ("rq-else", REQ_Q),
        ):
            body = {
                "id": eid,
                "project_id": project,
                "title": f"Asked for {eid}",
                "spec": {"outcome": f"{eid} is done", "runner": "local-agent"},
            }
            made = handle.ws("POST", "/backlog", "operator", body)
            assert made.status == 201, made.body
        assert handle.ws("POST", "/backlog/rq-top/rank", "operator", {"to": "top"}).status == 200
        dropped = handle.ws("POST", "/backlog/rq-gone/drop", "operator", {"reason": "not now"})
        assert dropped.status == 200, dropped.body

        books = Ledger(functools.partial(psycopg.connect, handle.conninfo))
        start = datetime.now(UTC) - timedelta(hours=3)
        for item, project, title, states in (
            ("RQ-OPEN", REQ_P, "Still building", ["admitted", "building"]),
            ("RQ-DONE", REQ_P, "Merged already", ["admitted", "merged"]),
            ("RQ-OFF", REQ_P, "Taken back", ["admitted", "withdrawn"]),
            ("RQ-ELSE", REQ_Q, "Another project", ["admitted"]),
        ):
            books.create_item(tenant=WS, item=item, project=project, title=title)
            _record(books, item, states, start)
        for name, project in (("p-viewer", REQ_P), ("q-viewer", REQ_Q)):
            handle.insert(
                "operator",
                {
                    "id": f"op-{name}",
                    "workspace_id": WS,
                    "subject": f"oidc|{name}",
                    "display_name": name,
                    "state": "active",
                },
            )
            rb = role_binding(f"rb-{name}", "operator", f"op-{name}", "viewer")
            rb["scope"] = {"kind": "project", "ref": project}
            handle.insert("role_binding", rb)
            with handle.db() as conn:
                handle.tokens[name] = auth.issue_operator_token(
                    conn, rb["id"], on_behalf_of="test-operator"
                ).token
        yield handle


@requires_postgres
def test_case_1_the_requests_view_validates_and_binds_only_response_fields(
    requests_api: Api,
) -> None:
    """CASE 1: requests.json loads through the built-in view loader and validates against the
    catalog schema; every binding is listBacklog or listItems, which a viewer may call; every
    bound path is a field of that read's response schema in spec/openapi.json."""
    view = _requests_view()
    assert (view["id"], view["builtin"]) == ("requests", True)
    assert not any(e.startswith("requests.json") for e in views.builtin_errors())
    got = requests_api.ws("GET", "/views/requests", "p-viewer")
    assert got.status == 200, got.body
    assert got.body == view
    spec_ = view["spec"]
    assert spec_["route"] == "/requests/{project_id}"
    assert views.errors(spec_) == []
    catalog = json.loads((ROOT / "spec" / "console-catalog.schema.json").read_text())
    names = {
        c["properties"]["component"]["const"]
        for c in catalog["$defs"].values()
        if isinstance(c, dict) and "const" in c.get("properties", {}).get("component", {})
    }
    shown = [c["component"] for c in components(spec_)]
    assert set(shown) <= names, shown

    bindings = {b["path"]: b for b in spec_["bindings"]}
    assert {b["operation"] for b in bindings.values()} == REQUESTS_READS
    for b in bindings.values():
        op = permissions.OPERATIONS[b["operation"]]
        assert op.method == "GET" and "viewer" in op.roles, b
        assert b["params"] == {"project_id": "{project_id}"}, b

    # Every value the served view shows, wherever it is bound (a heading, a text, a table's rows
    # and the fields its columns and links read), is a field of its read's response schema.
    assert _unbound_fields(got.body) == []
    # The check sees each kind of binding it covers: a field missing from the response is caught
    # in a heading, in a table's rows path, column and link field, and under no binding at all.
    for where, broken in (
        ("title", {"text": {"@path": "/items/field_that_does_not_exist"}}),
        ("backlog_title", {"text": {"@path": "/elsewhere/title"}}),
        ("backlog", {"rows": {"@path": "/backlog/entries"}}),
        ("items", {"columns": [{"key": "milestone", "header": "M", "kind": "text"}]}),
        ("items", {"linkFields": [{"name": "id", "field": "item_id"}]}),
    ):
        mutated = copy.deepcopy(got.body)
        for comp in components(mutated["spec"]):
            if comp["id"] == where:
                comp.update(broken)
        assert _unbound_fields(mutated) != [], (where, broken)

    # Every bound path, and every field a table shows from it, is in the read's response.
    tables = _requests_tables()
    assert set(tables) == {"backlog", "items"}
    shown_fields: dict[str, list[str]] = {}
    for table in tables.values():
        segs = table["rows"]["@path"].strip("/").split("/")
        binding = bindings["/" + segs[0]]
        response = _response_schema(binding["operation"])
        rows = _schema_at(response, segs[1:])
        assert rows is not None and rows.get("type") == "array", table["rows"]
        row = _deref(_openapi(), rows["items"])
        fields = [c["key"] for c in table["columns"]]
        fields += [f["field"] for f in table.get("linkFields", [])]
        for field in fields:
            assert field in row["properties"], (binding["operation"], field)
        shown_fields[binding["operation"]] = [c["key"] for c in table["columns"]]
    assert shown_fields == {
        "listBacklog": ["rank", "id", "title", "state"],
        "listItems": ["id", "title", "state", "entered_at"],
    }
    # Each item row links to its item's view; backlog rows are not items yet.
    assert tables["items"]["route"] == "/items/{id}"
    assert tables["items"]["linkFields"] == [{"name": "id", "field": "id"}]
    assert "route" not in tables["backlog"]


@requires_postgres
def test_case_2_a_viewer_reads_the_requests_view_and_its_bindings_return_p_s_rows(
    requests_api: Api,
) -> None:
    """CASE 2: a viewer of P reads the view at its route with P's id; each bound read returns
    P's seeded rows with the fields the view names."""
    got = requests_api.ws("GET", "/views/requests", "p-viewer")
    assert got.status == 200, got.body
    data: dict[str, Any] = {}
    for path, request in _bound_reads(got.body, {"project_id": REQ_P}):
        reply = requests_api.call("GET", request, token=requests_api.tokens["p-viewer"])
        assert reply.status == 200, (request, reply.body)
        data[path.strip("/")] = reply.body
    tables = _requests_tables()
    rows = {
        name: [
            {c["key"]: r[c["key"]] for c in t["columns"]}
            for r in _resolve(data, t["rows"]["@path"])
        ]
        for name, t in tables.items()
    }
    # The backlog in rank order (the open entries first), with its rank, id, title and state.
    backlog = rows["backlog"]
    assert [(r["id"], r["state"]) for r in backlog] == [
        ("rq-top", "open"),
        ("rq-low", "open"),
        ("rq-mid", "open"),
        ("rq-gone", "dropped"),
    ]
    opened = [r["rank"] for r in backlog if r["state"] == "open"]
    assert opened == sorted(opened)
    assert backlog[0]["title"] == "Asked for rq-top"
    # Every item of P, ended ones included, with its id, title, state and entry time.
    items = rows["items"]
    assert [(r["id"], r["title"], r["state"]) for r in items] == [
        ("RQ-OPEN", "Still building", "building"),
        ("RQ-DONE", "Merged already", "merged"),
        ("RQ-OFF", "Taken back", "withdrawn"),
    ]
    assert all(datetime.fromisoformat(r["entered_at"]) for r in items)
    assert "rq-else" not in json.dumps(data) and "RQ-ELSE" not in json.dumps(data)


@requires_postgres
def test_case_4_a_viewer_of_another_project_gets_its_refusal_not_p_s_rows(
    requests_api: Api,
) -> None:
    """CASE 4: a viewer confined to Q opens the view bound to P and gets the refusal P's reads
    give that viewer, never P's rows."""
    got = requests_api.ws("GET", "/views/requests", "q-viewer")
    assert got.status == 200, got.body
    token = requests_api.tokens["q-viewer"]
    refusal = requests_api.call("GET", f"/v1/workspaces/{WS}/projects/{REQ_P}/items", token=token)
    assert refusal.status == 403, refusal.body
    reads = _bound_reads(got.body, {"project_id": REQ_P})
    assert len(reads) == 2
    for _, request in reads:
        reply = requests_api.call("GET", request, token=token)
        assert (reply.status, reply.body) == (403, refusal.body), request
        assert reply.body["reason_code"] == "project_scope"
        assert "rq-" not in json.dumps(reply.body) and "RQ-" not in json.dumps(reply.body)
    # Its own project reads through the same view.
    own = {
        path: requests_api.call("GET", request, token=token)
        for path, request in _bound_reads(got.body, {"project_id": REQ_Q})
    }
    assert [r["id"] for r in own["/backlog"].body["items"]] == ["rq-else"]
    assert own["/items"].status == 200
    assert "RQ-ELSE" in [r["id"] for r in own["/items"].body["items"]]


# --- reading on past the page limit (sy-console-view-runs-finding-4217978162f26432) ----------
#
# The console reads a list binding up to MAX_PAGES pages and lets the viewer load more from the
# answer's kept next_cursor (console/src/views/ViewPage.tsx; CASE 1-3 in runtime.test.tsx). CASE 4:
# every value a built-in view shows is still a field of its read's response schema (the one shared
# check), and every list a view binds declares next_cursor, the one field its 'load more' control
# reads, in that same response schema.


def test_load_more_case_4_builtin_views_keep_the_field_check_lists_declare_next_cursor() -> None:
    paged: set[str] = set()
    for f in view_fields.builtin_view_files():
        spec_ = json.loads(f.read_text())["spec"]
        view_fields.check_bound_fields(spec_)
        assert view_fields.unbound_values(spec_) == [], f.name
        for b in spec_.get("bindings") or []:
            node = view_fields.response_schema(b["operation"])
            props = node[0].get("properties") or {}
            # A list read whole in one answer (no next_cursor) never shows the control.
            if "items" not in props or "next_cursor" not in props:
                continue
            paged.add(b["operation"])
            items = view_fields.field(node, ["items"])
            assert items.get("type") == "array", (f.name, b["operation"])
            cursor = view_fields.field(node, ["next_cursor"])
            assert "string" in json.dumps(cursor), (f.name, b["operation"], cursor)
    # The runs view's listRuns bindings, and the requests view's lists, read on this way.
    assert {"listRuns", "listItems"} <= paged


def _write_shadow_spec(with_write: bool) -> dict[str, Any]:
    """board_spec with a colour column; with_write also binds saveView at the Table's rows."""
    doc = board_spec("title", "colour")
    if with_write:
        doc["bindings"].append({"path": "/items/items", "operation": "saveView"})
    return doc


@requires_postgres
def test_write_binding_case_1_shadows_no_read_both_are_named(save_api: Api) -> None:
    """listItems at /items, saveView at /items/items and a Table of /items/items with a colour
    column: the 422 names the saveView binding and the colour column (sy-user-views finding 2)."""
    doc = _write_shadow_spec(with_write=True)
    r = save_api.ws("PUT", "/views/write-shadow", "operator", {"title": "W", "spec": doc})
    assert r.status == 422, r.body
    reasons = r.body["reasons"]
    assert any("bindings/1/operation" in x and "saveView" in x for x in reasons), reasons
    colour = [x for x in reasons if "items/columns/1/key" in x and "colour" in x]
    assert colour and all("listItems" in x for x in colour), reasons
    assert not any("rows" in x and "saveView" in x for x in reasons), reasons
    assert stored_versions(save_api, "write-shadow") == []


@requires_postgres
def test_write_binding_case_2_without_it_only_the_colour_column(save_api: Api) -> None:
    doc = _write_shadow_spec(with_write=False)
    r = save_api.ws("PUT", "/views/write-shadow-2", "operator", {"title": "W", "spec": doc})
    assert r.status == 422, r.body
    reasons = r.body["reasons"]
    assert reasons == [
        f"value not a field of its bound read: {p}" for p in view_fields.unbound_values(doc)
    ]
    assert len(reasons) == 1 and "items/columns/1/key" in reasons[0] and "colour" in reasons[0]
    assert "listItems" in reasons[0]
    assert not any("saveView" in x for x in reasons)


# --- view requests (sy-api-view-requests-v2): asked for, read back, answered by the store ----


@pytest.fixture(scope="module")
def request_api() -> Iterator[Api]:
    yield from running_api()


def _stored_views(api: Api) -> list[tuple[str, int, Any]]:
    with api.db() as conn:
        rows = conn.execute(
            "SELECT id, version, spec FROM sortyard.console_view WHERE workspace_id = %s"
            " ORDER BY id",
            [WS],
        ).fetchall()
    return [(r[0], r[1], r[2]) for r in rows]


def _file(api: Api, role: str, body: Any) -> Any:
    return api.ws("POST", "/view-requests", role, body)


@requires_postgres
def test_view_request_case_1_filed_read_back_pending_and_listed_newest_first(
    request_api: Api,
) -> None:
    """An operator files a request with a prompt, and another on a base view; each reads back
    pending and attributed to them; the list shows the workspace's requests, newest first."""
    new = _file(request_api, "operator", {"prompt": "A board of my items by state"})
    assert new.status == 201, new.body
    assert new.body["state"] == "pending"
    assert new.body["prompt"] == "A board of my items by state"
    assert new.body["base_view_id"] is None
    assert new.body["requested_by"] == {"kind": "operator", "id": "op-operator"}
    assert (new.body["answer_spec"], new.body["reasons"], new.body["answered_at"]) == (
        None,
        None,
        None,
    )
    builtin = next(iter(views.builtin_views()))
    change = _file(request_api, "admin", {"prompt": "Add a column", "base_view_id": builtin})
    assert change.status == 201, change.body
    assert change.body["base_view_id"] == builtin
    assert change.body["requested_by"] == {"kind": "operator", "id": "op-admin"}

    got = request_api.ws("GET", f"/view-requests/{new.body['id']}", "operator")
    assert got.status == 200, got.body
    assert got.body == new.body
    listed = request_api.ws("GET", "/view-requests", "operator")
    assert listed.status == 200, listed.body
    ids = [r["id"] for r in listed.body["items"]]
    assert ids.index(change.body["id"]) < ids.index(new.body["id"])
    assert ids[0] == change.body["id"]
    stamps = [r["created_at"] for r in listed.body["items"]]
    assert stamps == sorted(stamps, reverse=True)
    assert request_api.ws("GET", "/view-requests/vr-nope", "viewer").status == 404


@requires_postgres
def test_view_request_case_2_viewers_read_filing_is_checked(request_api: Api) -> None:
    """A viewer reads requests but filing is 403; an empty prompt, an unknown base view or an
    unknown property is 422, and none of them is filed."""
    filed = _file(request_api, "operator", {"prompt": "Throughput by week"})
    assert filed.status == 201, filed.body
    assert request_api.ws("GET", "/view-requests", "viewer").status == 200
    seen = request_api.ws("GET", f"/view-requests/{filed.body['id']}", "viewer")
    assert seen.status == 200 and seen.body["state"] == "pending", seen.body
    before = request_api.ws("GET", "/view-requests", "viewer").body["items"]

    assert _file(request_api, "viewer", {"prompt": "Mine"}).status == 403
    for role in ("filer", "conductor", "build-worker"):
        assert _file(request_api, role, {"prompt": "Mine"}).status == 403, role
    for body in (
        {"prompt": ""},
        {"prompt": "   "},
        {},
        {"prompt": "Change it", "base_view_id": "no-such-view"},
        {"prompt": "A view", "colour": "blue"},
    ):
        r = _file(request_api, "operator", body)
        assert r.status == 422, (body, r.status, r.body)
    assert request_api.ws("GET", "/view-requests", "viewer").body["items"] == before


def _saved_view_reads(api: Api) -> Any:
    """What the saved-view API answers: the list and each stored view, read by a viewer."""
    listed = api.ws("GET", "/views", "viewer")
    assert listed.status == 200, listed.body
    one = {
        v["id"]: api.ws("GET", f"/views/{v['id']}", "viewer").body
        for v in listed.body["items"]
        if not v["builtin"]
    }
    return listed.body, one


@requires_postgres
def test_view_request_case_3_an_answer_is_checked_and_never_a_saved_view(
    request_api: Api,
) -> None:
    """Recording an answer (the store call the kernel uses): a spec that passes saveView's check
    leaves the request answered with it, one that fails leaves it failed with every reason;
    neither creates nor changes a stored view, the request's saved base view included."""
    from sortyard.api import view_requests

    saved = request_api.ws(
        "PUT", "/views/req-base", "operator", {"title": "Base", "spec": board_spec()}
    )
    assert saved.status == 201, saved.body
    base_before = request_api.ws("GET", "/views/req-base", "viewer").body
    good_req = _file(
        request_api, "operator", {"prompt": "Show the id too", "base_view_id": "req-base"}
    ).body
    new_req = _file(request_api, "operator", {"prompt": "My items as a table"}).body
    bad_req = _file(
        request_api, "operator", {"prompt": "Add colour", "base_view_id": "req-base"}
    ).body
    stored = _stored_views(request_api)

    # A valid draft that differs from its saved base.
    good = board_spec("id", "title", "state")
    assert views.errors(good) == [] and view_fields.unbound_values(good) == []
    assert good != base_before["spec"]
    other = board_spec("title")
    assert views.errors(other) == [] and view_fields.unbound_values(other) == []
    # Broken twice: a value not a field of its bound read, and a component outside the catalog.
    bad = board_spec("title", "colour")
    components(bad).append({"id": "x", "component": "Marquee"})
    expected = [
        *views.errors(bad),
        *(f"value not a field of its bound read: {p}" for p in view_fields.unbound_values(bad)),
    ]
    assert len(expected) >= 2, expected

    for request, draft in ((good_req, good), (new_req, other), (bad_req, bad)):
        before = _saved_view_reads(request_api)
        with request_api.db() as conn:
            view_requests.record_answer(conn, WS, request["id"], draft)
        # The saved-view API answers exactly as it did before the answer was recorded.
        assert _saved_view_reads(request_api) == before, request["prompt"]

    answered = request_api.ws("GET", f"/view-requests/{good_req['id']}", "viewer")
    assert answered.status == 200, answered.body
    assert answered.body["state"] == "answered"
    assert answered.body["answer_spec"] == good and answered.body["reasons"] is None
    assert answered.body["answered_at"] is not None
    fresh = request_api.ws("GET", f"/view-requests/{new_req['id']}", "viewer").body
    assert (fresh["state"], fresh["answer_spec"]) == ("answered", other)
    failed = request_api.ws("GET", f"/view-requests/{bad_req['id']}", "viewer")
    assert failed.status == 200, failed.body
    assert failed.body["state"] == "failed"
    assert failed.body["reasons"] == expected and failed.body["answer_spec"] is None
    # No stored view is created or changed by any answer; the base still reads as it did.
    assert _stored_views(request_api) == stored
    assert request_api.ws("GET", "/views/req-base", "viewer").body == base_before
    listed = {v["id"] for v in request_api.ws("GET", "/views", "viewer").body["items"]}
    assert not {good_req["id"], new_req["id"], bad_req["id"]} & listed


@requires_postgres
def test_view_requests_are_workspace_wide_a_project_confined_viewer_reads_none(
    request_api: Api,
) -> None:
    """A request's prompt, draft and reasons are free text that may quote any project's items:
    a viewer confined to one project neither lists nor reads one (403 project_scope)."""
    from sortyard.api import view_requests

    filed = _file(request_api, "operator", {"prompt": "Items of proj-b: the secret one"}).body
    with request_api.db() as conn:
        view_requests.record_answer(conn, WS, filed["id"], board_spec("title", "colour"))
    confined = _scoped_viewer(request_api, "proj-a")
    for method, path, body in (
        ("GET", "/view-requests", None),
        ("GET", f"/view-requests/{filed['id']}", None),
        ("GET", "/view-requests/vr-nope", None),
    ):
        r = request_api.ws(method, path, confined, body)
        assert r.status == 403, (path, r.status, r.body)
        assert r.body["reason_code"] == "project_scope", r.body
        assert "secret" not in json.dumps(r.body)
    # A workspace-wide viewer reads it.
    assert request_api.ws("GET", f"/view-requests/{filed['id']}", "viewer").status == 200


@requires_postgres
def test_view_request_text_postgres_cannot_store_is_refused_or_recorded_not_a_500(
    request_api: Api,
) -> None:
    """Postgres stores no NUL: a prompt holding one is 422 and nothing is filed; a draft whose
    refusal reasons quote one (an unbound column key) is recorded failed with every reason; a
    draft holding one where the check does not look is failed with that reason."""
    from sortyard.api import view_requests

    before = request_api.ws("GET", "/view-requests", "viewer").body["items"]
    for prompt in ("a\x00b", "\x00"):
        r = _file(request_api, "operator", {"prompt": prompt})
        assert r.status == 422, (r.status, r.body)
    assert _file(request_api, "operator", {"prompt": "ok", "base_view_id": "a\x00"}).status == 422
    assert request_api.ws("GET", "/view-requests", "viewer").body["items"] == before

    unbound = board_spec("title", "col\x00our")
    shown = board_spec("title")
    components(shown)[0]["children"].append("t")
    components(shown).append({"id": "t", "component": "Text", "text": "a\x00b"})
    for draft in (unbound, shown):
        req = _file(request_api, "operator", {"prompt": "A board"}).body
        with request_api.db() as conn:
            view_requests.record_answer(conn, WS, req["id"], draft)
        got = request_api.ws("GET", f"/view-requests/{req['id']}", "viewer")
        assert got.status == 200, got.body
        assert got.body["state"] == "failed" and got.body["answer_spec"] is None, got.body
        assert got.body["reasons"], got.body
        assert not any("\x00" in x for x in got.body["reasons"])
    unbound_reasons = request_api.ws("GET", "/view-requests", "viewer").body["items"][1]["reasons"]
    assert any("col\\u0000our" in x for x in unbound_reasons), unbound_reasons


@requires_postgres
def test_view_request_unstorable_text_case_1_2_refused_at_the_api_or_recorded_failed(
    request_api: Api,
) -> None:
    """sy-view-requests-unstorable-text. CASE 1: a prompt holding text Postgres cannot store,
    sent escaped in the JSON body (a NUL, or a lone surrogate), is 422 naming the unsupported
    text, and nothing is filed. CASE 2: a draft refused with reasons that quote such text (an
    unbound column key) leaves the request failed with its reasons recorded, escaped, never
    pending."""
    from sortyard.api import view_requests

    before = request_api.ws("GET", "/view-requests", "viewer").body["items"]
    for prompt, named in (("a\x00b", "a NUL character (U+0000)"), ("a\ud800b", "U+D800")):
        r = _file(request_api, "operator", {"prompt": prompt})
        assert r.status == 422, (prompt, r.status, r.body)
        assert r.body["reason_code"] == "prompt", r.body
        assert "unsupported text" in r.body["detail"] and named in r.body["detail"], r.body
    assert request_api.ws("GET", "/view-requests", "viewer").body["items"] == before

    for key, escaped in (("col\x00our", "col\\u0000our"), ("col\udc80our", "col\\udc80our")):
        req = _file(request_api, "operator", {"prompt": "A board"}).body
        with request_api.db() as conn:
            view_requests.record_answer(conn, WS, req["id"], board_spec("title", key))
        got = request_api.ws("GET", f"/view-requests/{req['id']}", "viewer")
        assert got.status == 200, got.body
        assert got.body["state"] == "failed" and got.body["answer_spec"] is None, got.body
        assert any(escaped in x for x in got.body["reasons"]), got.body["reasons"]

    text = board_spec("title")
    components(text)[0]["children"].append("t")
    components(text).append({"id": "t", "component": "Text", "text": "a\x00b"})
    req = _file(request_api, "operator", {"prompt": "A board"}).body
    with request_api.db() as conn:
        view_requests.record_answer(conn, WS, req["id"], text)
    got = request_api.ws("GET", f"/view-requests/{req['id']}", "viewer").body
    assert got["state"] == "failed", got
    assert any("U+0000" in x for x in got["reasons"]), got["reasons"]


# --- the built-in evals view (sy-console-view-evals-v2, owner intent I96) ---------------------
#
# /evals lists the workspace's eval runs from listEvalRuns. The fake API it is shown against is
# console/src/views/evals-view.fixture.json (the console's rendering of it is the "built-in evals
# view" block of console/src/views/runtime.test.tsx), held here to listEvalRuns' 200 contract.

EVALS_FIXTURE = ROOT / "console" / "src" / "views" / "evals-view.fixture.json"
EVALS_VITEST = "src/views/runtime.test.tsx"
EVALS_BLOCK = "the built-in evals view"


def _held_to_list_eval_runs(answer: dict[str, Any]) -> None:
    """The fake answer the console is shown is one listEvalRuns may give: its 200 contract."""
    from tests.fake_kernel_api import Contract

    contract = Contract()
    errors = contract.response_errors(
        contract.operation("listEvalRuns"), 200, "application/json", answer
    )
    assert errors == [], errors


@functools.cache
def _console_evals_report(report_dir: str) -> dict[str, str]:
    """The console itself (its App, at /console/evals) rendered against the fake listEvalRuns
    answers: the evals block of runtime.test.tsx run by Vitest, each test's title and status.
    Where the console is not installed it skips, and fails under SORTYARD_REQUIRE_CONSOLE=1."""
    import os
    import subprocess

    console = ROOT / "console"
    if not (console / "node_modules").is_dir():
        why = "the console is not installed: run `npm ci` in console/"
        if os.environ.get("SORTYARD_REQUIRE_CONSOLE") == "1":
            pytest.fail(f"{why}; SORTYARD_REQUIRE_CONSOLE=1 requires it")
        pytest.skip(why)
    report = pathlib.Path(report_dir) / "evals-vitest.json"
    argv = ["npx", "vitest", "run", EVALS_VITEST, "-t", EVALS_BLOCK]
    argv += ["--reporter=json", f"--outputFile.json={report}"]
    done = subprocess.run(argv, cwd=console, capture_output=True, text=True, timeout=600)
    assert report.is_file(), done.stdout + done.stderr
    results = json.loads(report.read_text())
    shown = {
        t["title"]: t["status"]
        for suite in results.get("testResults", [])
        for t in suite.get("assertionResults", [])
        if t.get("ancestorTitles", [None])[0] == EVALS_BLOCK
    }
    failed = [
        f"{t['title']}: {' '.join(t.get('failureMessages', []))[:2000]}"
        for suite in results.get("testResults", [])
        for t in suite.get("assertionResults", [])
        if t.get("status") == "failed"
    ]
    loading = [s.get("message") for s in results.get("testResults", []) if s.get("message")]
    assert not failed and not loading, (failed, loading)
    return shown


def _the_console_shows(tmp_path_factory: pytest.TempPathFactory, *titles: str) -> None:
    shown = _console_evals_report(str(tmp_path_factory.getbasetemp()))
    for title in titles:
        assert shown.get(title) == "passed", (title, shown)


def test_evals_case_1_one_row_per_run_with_its_fields_and_the_subject_links_to_its_item(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """CASE 1: the console at /console/evals, its API a contract-level fake of listEvalRuns,
    shows one row per run once the answer arrives: eval and version, subject (a link to
    /items/<subject>), verdict, score, absent reason, when it ran."""
    answer = json.loads(EVALS_FIXTURE.read_text())["listEvalRuns"]
    _held_to_list_eval_runs(answer)
    assert len(answer["items"]) == 3
    _the_console_shows(
        tmp_path_factory, "CASE 1: /evals shows one row per run, each subject linking to its item"
    )


def test_evals_case_2_absent_reason_shown_missing_score_empty_and_no_runs_an_empty_note(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """CASE 2: in the console, a run whose verdict is absent shows its absent reason; a run
    without a score shows the score empty; no runs at all shows the empty note, not an error."""
    answer = json.loads(EVALS_FIXTURE.read_text())["listEvalRuns"]
    _held_to_list_eval_runs(answer)
    absent = [r for r in answer["items"] if r["verdict"] == "absent"]
    assert absent and all(r.get("absent_reason") for r in absent)
    assert any("score" not in r for r in answer["items"])
    _held_to_list_eval_runs({"items": [], "next_cursor": None})
    _the_console_shows(
        tmp_path_factory,
        "CASE 2: a run with verdict absent shows its absent reason; "
        "a run without a score shows it empty",
        "CASE 2: no runs shows the empty note, not an error",
    )


@requires_postgres
def test_evals_case_3_the_view_keeps_the_rules_and_has_a_navigation_entry(
    api: Api, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """CASE 3: the evals view keeps the built-in view rules (every binding a GET a viewer may
    call, every shown value a field of listEvalRuns' response), and a viewer's listViews names it
    with a title and a route that needs no parameter, so the navigation opens it at /evals."""
    assert not any(e.startswith("evals.json") for e in views.builtin_errors())
    listed = api.ws("GET", "/views", "viewer")
    assert listed.status == 200, listed.body
    entry = next(v for v in listed.body["items"] if v["id"] == "evals")
    assert (entry["builtin"], entry["title"]) == (True, "Evals")
    spec_ = entry["spec"]
    assert spec_["route"] == "/evals" and views.route_params(spec_["route"]) == []
    assert views.errors(spec_) == []
    got = api.ws("GET", "/views/evals", "viewer")
    assert got.status == 200 and got.body == entry
    assert [b["operation"] for b in spec_["bindings"]] == ["listEvalRuns"]
    for b in spec_["bindings"]:
        op = permissions.OPERATIONS[b["operation"]]
        assert op.method == "GET" and "viewer" in op.roles, b
    view_fields.check_bound_fields(spec_)
    assert view_fields.unbound_values(spec_) == []
    # A field listEvalRuns does not serve is caught, at the top of a run and nested in its eval.
    for key in ("model", "eval/name"):
        broken = copy.deepcopy(spec_)
        for comp in every_component(broken):
            if comp["id"] == "runs":
                comp["columns"].append({"key": key, "header": "Model", "kind": "text"})
        assert view_fields.unbound_values(broken) != [], key
    # The bound read answers a viewer as the view binds it (an empty workspace: no runs).
    for path, request in _bound_reads(got.body, {}):
        reply = api.call("GET", request, token=api.tokens["viewer"])
        assert reply.status == 200, (request, reply.body)
        assert reply.body["items"] == [] and path == "/runs"
    # The console's navigation carries its entry, and the entry opens the view with its runs.
    _the_console_shows(
        tmp_path_factory, "CASE 3: it keeps the console's rules and has its own navigation entry"
    )


# --- the built-in decisions views (sy-console-view-decisions, owner intent I96) ---------------
#
# /decisions lists the workspace's decisions from listDecisions, newest first by the time they
# were decided (open ones first): the question, the item it is about (a link to /items/<item>
# only where an admitted item is), its state, the answer, who decided and when.
# /projects/<project>/decisions and /items/<item>/decisions narrow it to one project or item.
#
# The API on Postgres answers the seeded decisions below; each answer must be exactly the one in
# console/src/views/decisions-view.fixture.json, which the console itself (its App) is shown in
# the "built-in decisions views" block of console/src/views/runtime.test.tsx. So what the user
# sees there is what the real API serves.

DECISION_VIEWS = {
    "decisions": "/decisions",
    "project-decisions": "/projects/{project_id}/decisions",
    "item-decisions": "/items/{item_id}/decisions",
}
DECISIONS_FIXTURE = ROOT / "console" / "src" / "views" / "decisions-view.fixture.json"
DECISIONS_BLOCK = "the built-in decisions views"
DECIDER = {"kind": "operator", "id": "op-operator"}


def _decision(did: str, project_id: str, task_id: str | None, **more: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "id": did,
        "workspace_id": WS,
        "project_id": project_id,
        "question": f"Which way for {did}?",
        "options": ["left", "right"],
        "default": "left",
        "decide_by": "2026-12-20T00:00:00Z",
        "state": "open",
    }
    if task_id is not None:
        doc["task_id"] = task_id
    return {**doc, **more}


def _answered(resolution: str, at: str) -> dict[str, Any]:
    return {
        "state": "answered",
        "resolution": resolution,
        "answered_by": DECIDER,
        "answer_channel": "ui",
        "resolved_at": at,
    }


# (recorded_at, decision). dec-old was asked first but decided last; dec-legacy names a task that
# is no admitted item; dec-none names no task at all.
DECISIONS = [
    (
        "2026-12-08T09:00:00Z",
        _decision("dec-none", "proj-b", None, **_answered("left", "2026-12-09T09:00:00Z")),
    ),
    (
        "2026-12-09T09:00:00Z",
        _decision(
            "dec-legacy", "proj-a", "task-legacy", **_answered("right", "2026-12-11T09:00:00Z")
        ),
    ),
    (
        "2026-12-10T09:00:00Z",
        _decision("dec-old", "proj-a", "item-x", **_answered("left", "2026-12-15T10:00:00Z")),
    ),
    (
        "2026-12-12T09:00:00Z",
        _decision(
            "dec-mid",
            "proj-b",
            "item-y",
            state="defaulted",
            resolution="left",
            resolved_at="2026-12-13T00:00:00Z",
        ),
    ),
    (
        "2026-12-14T09:00:00Z",
        _decision("dec-new", "proj-a", "item-z", **_answered("right", "2026-12-14T11:30:00Z")),
    ),
    ("2026-12-16T09:00:00Z", _decision("dec-open", "proj-a", "item-x")),
]
ITEMS = [("item-x", "proj-a"), ("item-z", "proj-a"), ("item-y", "proj-b")]
# The fixture answer each view's read at each route is held to.
DECISION_READS = {
    "listDecisions": ("decisions", {}),
    "listDecisions:project:proj-a": ("project-decisions", {"project_id": "proj-a"}),
    "listDecisions:item:item-x": ("item-decisions", {"item_id": "item-x"}),
    "listDecisions:item:task-legacy": ("item-decisions", {"item_id": "task-legacy"}),
    "listDecisions:project:proj-c": ("project-decisions", {"project_id": "proj-c"}),
}


@pytest.fixture(scope="module")
def decisions_api() -> Iterator[Api]:
    for handle in running_api():
        with handle.db() as conn:
            conn.execute("DELETE FROM sortyard.decision")  # the harness's seeded one
            for at, doc in DECISIONS:
                conn.execute(
                    "INSERT INTO sortyard.decision (doc, recorded_at) VALUES (%s, %s)",
                    [Jsonb(doc), at],
                )
            for item, proj in ITEMS:
                conn.execute(
                    "INSERT INTO sortyard.item (workspace_id, id, project_id, title, risk_tier)"
                    " VALUES (%s, %s, %s, 't', 'medium')",
                    [WS, item, proj],
                )
            conn.execute(
                "INSERT INTO sortyard.project (doc) VALUES (%s)", [Jsonb(project_doc("proj-c"))]
            )
        yield handle


def _decisions_read(api: Api, view_id: str, route: dict[str, str]) -> dict[str, Any]:
    """listDecisions' answer to a viewer, read through the view's own binding at `route`."""
    got = api.ws("GET", f"/views/{view_id}", "viewer")
    assert got.status == 200, got.body
    [(path, request)] = _bound_reads(got.body, route)
    assert path == "/decisions"
    reply = api.call("GET", request, token=api.tokens["viewer"])
    assert reply.status == 200, (request, reply.body)
    from tests.fake_kernel_api import Contract

    contract = Contract()
    errors = contract.response_errors(
        contract.operation("listDecisions"), 200, "application/json", reply.body
    )
    assert errors == [], errors
    body: dict[str, Any] = reply.body
    return body


def _the_api_serves_the_fixture(api: Api, *keys: str) -> dict[str, Any]:
    fixture: dict[str, Any] = json.loads(DECISIONS_FIXTURE.read_text())
    for key in keys:
        view_id, route = DECISION_READS[key]
        assert _decisions_read(api, view_id, route) == fixture[key], key
    return fixture


@functools.cache
def _console_decisions_report(report_dir: str) -> dict[str, str]:
    """The console itself (its App) shown the fixture's answers: the decisions block of
    runtime.test.tsx run by Vitest, each test's title and status."""
    import os
    import subprocess

    console = ROOT / "console"
    if not (console / "node_modules").is_dir():
        why = "the console is not installed: run `npm ci` in console/"
        if os.environ.get("SORTYARD_REQUIRE_CONSOLE") == "1":
            pytest.fail(f"{why}; SORTYARD_REQUIRE_CONSOLE=1 requires it")
        pytest.skip(why)
    report = pathlib.Path(report_dir) / "decisions-vitest.json"
    argv = ["npx", "vitest", "run", EVALS_VITEST, "-t", DECISIONS_BLOCK]
    argv += ["--reporter=json", f"--outputFile.json={report}"]
    done = subprocess.run(argv, cwd=console, capture_output=True, text=True, timeout=600)
    assert report.is_file(), done.stdout + done.stderr
    results = json.loads(report.read_text())
    tests = [
        t for suite in results.get("testResults", []) for t in suite.get("assertionResults", [])
    ]
    failed = [
        f"{t['title']}: {' '.join(t.get('failureMessages', []))[:2000]}"
        for t in tests
        if t.get("status") == "failed"
    ]
    loading = [s.get("message") for s in results.get("testResults", []) if s.get("message")]
    assert not failed and not loading, (failed, loading)
    return {
        t["title"]: t["status"]
        for t in tests
        if t.get("ancestorTitles", [None])[0] == DECISIONS_BLOCK
    }


def _the_console_shows_decisions(tmp_path_factory: pytest.TempPathFactory, *titles: str) -> None:
    shown = _console_decisions_report(str(tmp_path_factory.getbasetemp()))
    for title in titles:
        assert shown.get(title) == "passed", (title, shown)


@requires_postgres
def test_decisions_case_1_newest_first_with_subject_answer_decider_time_and_item_link(
    decisions_api: Api, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """CASE 1: the API answers /decisions' read with the workspace's decisions newest first by
    decision time (open first), each naming the admitted item it is about or saying it has none;
    the console at /console/decisions, shown that answer, lists question, item, state, answer,
    decider and time, links each row with an item to /items/<item>, and following it opens it."""
    fixture = _the_api_serves_the_fixture(decisions_api, "listDecisions")
    items = fixture["listDecisions"]["items"]
    assert [d["id"] for d in items] == [
        "dec-open",
        "dec-old",
        "dec-new",
        "dec-mid",
        "dec-legacy",
        "dec-none",
    ]
    assert [d.get("item_id") for d in items] == ["item-x", "item-x", "item-z", "item-y", None, None]
    assert [d["about"] for d in items][-2:] == ["Task task-legacy (no item)", "No item"]
    _the_console_shows_decisions(
        tmp_path_factory,
        "CASE 1: /decisions shows the decisions newest first, each with an item linking to it",
        "CASE 1: following a row's item link opens that item",
    )


@requires_postgres
def test_decisions_case_2_narrowed_to_a_project_or_an_item_and_none_is_the_empty_state(
    decisions_api: Api, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """CASE 2: at /projects/<p>/decisions and /items/<i>/decisions only that project's or item's
    decisions show; the navigation narrows to the picked project, and an item's page opens that
    item's; a project or item with none shows the plain empty state."""
    fixture = _the_api_serves_the_fixture(
        decisions_api,
        "listDecisions:project:proj-a",
        "listDecisions:item:item-x",
        "listDecisions:item:task-legacy",
        "listDecisions:project:proj-c",
    )
    assert [d["id"] for d in fixture["listDecisions:project:proj-a"]["items"]] == [
        "dec-open",
        "dec-old",
        "dec-new",
        "dec-legacy",
    ]
    assert [d["id"] for d in fixture["listDecisions:item:item-x"]["items"]] == [
        "dec-open",
        "dec-old",
    ]
    assert fixture["listDecisions:project:proj-c"]["items"] == []
    _the_console_shows_decisions(
        tmp_path_factory,
        "CASE 2: picking a project narrows the navigation's entry to that project's decisions",
        "CASE 2: an item's page opens that item's decisions",
        "CASE 2: a project with no decisions shows the empty state, not an error",
    )


@requires_postgres
def test_decisions_case_3_only_read_operations_and_save_view_s_catalog_check_passes(
    decisions_api: Api,
) -> None:
    """CASE 3: each decisions view binds only reads a viewer may call (listDecisions), shows
    only fields of its response, and saveView's catalog check stores it as it is."""
    listed = decisions_api.ws("GET", "/views", "viewer")
    assert listed.status == 200, listed.body
    by_id = {v["id"]: v for v in listed.body["items"]}
    for vid, route in DECISION_VIEWS.items():
        entry = by_id[vid]
        assert entry["builtin"] is True and entry["spec"]["route"] == route
        spec_ = entry["spec"]
        assert views.errors(spec_) == []
        assert [b["operation"] for b in spec_["bindings"]] == ["listDecisions"]
        for b in spec_["bindings"]:
            op = permissions.OPERATIONS[b["operation"]]
            assert op.method == "GET" and "viewer" in op.roles, b
        view_fields.check_bound_fields(spec_)
        assert view_fields.unbound_values(spec_) == []
        saved = decisions_api.ws(
            "PUT", f"/views/my-{vid}", "operator", {"title": entry["title"], "spec": spec_}
        )
        assert saved.status == 201, saved.body
        assert saved.body["spec"] == spec_
    # The same check refuses the view once it binds a write (answering is not this view's).
    broken = copy.deepcopy(by_id["decisions"]["spec"])
    broken["bindings"].append(
        {"path": "/answer", "operation": "answerDecision", "params": {"decision_id": "dec-new"}}
    )
    refused = decisions_api.ws(
        "PUT", "/views/my-broken", "operator", {"title": "X", "spec": broken}
    )
    assert refused.status == 422, refused.body
