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
import json
import pathlib
from collections.abc import Iterator
from typing import Any

import pytest
from psycopg.types.json import Jsonb

from sortyard.api import permissions
from sortyard.console import views
from tests.api_harness import WS, Api, running_api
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


def test_the_packaged_bundle_is_spec_s() -> None:
    assert views.BUNDLE.read_text() == views.build_bundle(), "run python -m sortyard.console.views"
    source = (ROOT / "spec" / "a2ui" / "v1_0" / "SOURCE.md").read_text()
    assert "source commit: `" in source


# --- the API --------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def api() -> Iterator[Api]:
    for handle in running_api():
        with handle.db() as conn:
            for vid, title, version in (("ops", "Ops", 2), ("board", "Shadowed", 1)):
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
    assert [v["id"] for v in items] == [*sorted(builtin), "ops"]
    for v in items[:-1]:
        assert v["builtin"] is True
        assert v == builtin[v["id"]]
        assert (v["version"], v["created_by"], v["updated_at"]) == (None, None, None)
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
    # A stored row under a built-in view's id is not served: the built-in is.
    board = api.ws("GET", "/views/board", "admin")
    assert board.status == 200, board.body
    assert board.body["builtin"] is True and board.body["title"] == "Board"
    assert api.ws("GET", "/views/nope", "viewer").status == 404


@requires_postgres
def test_views_are_read_by_admin_operator_and_viewer_only(api: Api) -> None:
    for role in ("admin", "operator", "viewer"):
        assert api.ws("GET", "/views", role).status == 200, role
    for role in ("filer", "conductor", "build-worker", "sensor", "grooming-agent"):
        assert api.ws("GET", "/views", role).status == 403, role
        assert api.ws("GET", "/views/board", role).status == 403, role
