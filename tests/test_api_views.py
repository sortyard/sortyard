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
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from sortyard.api import auth, permissions
from sortyard.console import views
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
        api.tokens[name] = auth.issue_operator_token(conn, rb["id"]).token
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
                handle.tokens[name] = auth.issue_operator_token(conn, rb["id"]).token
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
