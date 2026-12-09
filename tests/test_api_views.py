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
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from importlib import resources
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from sortyard.api import auth, permissions
from sortyard.console import views
from sortyard.kernel.ledger import Ledger
from sortyard.kernel.states import load
from tests.api_harness import WS, Api, role_binding, running_api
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
    if datetime.fromisoformat(data["today"]["computed_at"]).date() != now.date():
        pytest.skip("the test crossed UTC midnight between seeding and the call")

    c = _throughput_components()
    assert _resolve(data, c["merged"]["value"]["@path"]) == 1
    median = _resolve(data, c["median"]["value"]["@path"])
    assert median == pytest.approx(span.total_seconds() / 7200, abs=1e-3)
    assert _resolve(data, c["oldest_work"]["value"]["@path"]) == "tp-open"
    assert _resolve(data, c["oldest_queue"]["value"]["@path"]) is None  # none queued: blank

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
        token = auth.issue_operator_token(conn, rb["id"]).token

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
