"""Acceptance (SY-CONSOLE-VIEW-BOARD): DESIGN §6 view 1, the board, ships as a built-in view.

- src/sortyard/console/views/board.json keeps the saved-view rules (`views.errors`): only the
  Sortyard catalog, and bindings to GET operations a viewer may call.
- Every binding resolves against the API harness for a viewer token: the request the console
  sends for /board/proj-a answers 200, and every data-model path a component reads is in the
  answer (the counts of the picked project, and its queue with state, owner, age, reason,
  blocked_by and ended_blockers).
"""

from __future__ import annotations

import json
import pathlib
import urllib.parse
from collections.abc import Iterator
from typing import Any

import pytest

from sortyard.api import permissions
from sortyard.console import views
from tests.api_harness import ITEM, Api, running_api
from tests.pg import requires_postgres

BOARD = pathlib.Path(views.__file__).parent / "views" / "board.json"
ROUTE_PARAMS = {"project_id": "proj-a"}


@pytest.fixture
def api() -> Iterator[Api]:
    yield from running_api()


def board() -> dict[str, Any]:
    doc: dict[str, Any] = json.loads(BOARD.read_text())
    return doc


def components() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = board()["spec"]["a2ui"][1]["updateComponents"]["components"]
    return out


def paths(value: Any) -> Iterator[str]:
    """Every data-model path a component reads."""
    if isinstance(value, dict):
        if set(value) == {"@path"}:
            yield value["@path"]
        for v in value.values():
            yield from paths(v)
    elif isinstance(value, list):
        for v in value:
            yield from paths(v)


def request_of(binding: dict[str, Any]) -> str:
    """The path under the workspace the console reads for a binding (console/src/views/runtime.ts
    bindingUrl): route parameters filled in, a parameter the path does not take as a query."""
    op = permissions.OPERATIONS[binding["operation"]]
    values = {
        k: ROUTE_PARAMS[v[1:-1]] if isinstance(v, str) and v.startswith("{") else str(v)
        for k, v in binding.get("params", {}).items()
    }
    path = op.path.split("/{workspace_id}", 1)[1]
    query = {}
    for k, v in values.items():
        if "{" + k + "}" in path:
            path = path.replace("{" + k + "}", urllib.parse.quote(v, safe=""))
        else:
            query[k] = v
    return path + ("?" + urllib.parse.urlencode(query) if query else "")


def resolve(model: dict[str, Any], pointer: str) -> Any:
    value: Any = model
    for part in pointer.strip("/").split("/"):
        value = value[int(part)] if isinstance(value, list) else value[part]
    return value


def test_the_board_is_a_valid_builtin_view_at_its_route() -> None:
    doc = board()
    assert doc["id"] == "board" and doc["spec"]["route"] == "/board/{project_id}"
    assert views.errors(doc["spec"]) == []
    assert not any("board.json" in e for e in views.builtin_errors())
    assert views.builtin_views()["board"]["route"] == "/board/{project_id}"
    kinds = {c["component"] for c in components()}
    assert {"Stat", "Board"} <= kinds
    (queue,) = (c for c in components() if c["component"] == "Board")
    assert queue["group_by"] == "state" and queue["route"] == "/items/{id}"
    ops = {b["operation"] for b in doc["spec"]["bindings"]}
    assert ops == {"listItemProjects", "getProjectQueue"}
    for name in ops:
        assert permissions.OPERATIONS[name].method == "GET"
        assert "viewer" in permissions.OPERATIONS[name].roles


def test_a_board_item_s_ended_blockers_may_be_a_binding_or_a_map() -> None:
    # {"@path": ...} is the PathBinding only, never also a one-entry map (oneOf, exactly one).
    for ended in ({"@path": "/queue/ended_blockers"}, {"b-1": "withdrawn"}, None):
        spec = json.loads(json.dumps(board()["spec"]))
        (queue,) = (
            c
            for m in spec["a2ui"]
            for c in m.get("updateComponents", {}).get("components", [])
            if c["component"] == "Board"
        )
        queue["items"] = [{"id": "i-1", "title": "t", "state": "queued", "ended_blockers": ended}]
        assert views.errors(spec) == [], ended


@requires_postgres
def test_every_binding_resolves_against_the_api_for_a_viewer(api: Api) -> None:
    model: dict[str, Any] = {}
    for binding in board()["spec"]["bindings"]:
        reply = api.ws("GET", request_of(binding), "viewer")
        assert reply.status == 200, (binding, reply.body)
        model[binding["path"].strip("/")] = reply.body
    for pointer in set(paths(components())):
        resolve(model, pointer)
    # The tiles count the picked project's items only.
    assert [p["project_id"] for p in model["counts"]["items"]] == ["proj-a"]
    (card,) = (i for i in model["queue"]["items"] if i["id"] == ITEM)
    for key in ("state", "owner", "age_seconds", "reason", "blocked_by", "ended_blockers"):
        assert key in card


@requires_postgres
def test_the_project_counts_read_keeps_only_the_asked_project(api: Api) -> None:
    every = api.ws("GET", "/item-projects", "viewer").body["items"]
    assert "proj-a" in [p["project_id"] for p in every]
    one = api.ws("GET", "/item-projects?project_id=proj-a", "viewer").body["items"]
    assert one == [p for p in every if p["project_id"] == "proj-a"]
    # A project with no items is listed with zero counts, so the board's tiles show 0, not blank.
    empty = api.ws("GET", "/item-projects?project_id=no-such", "viewer").body
    zeros = dict.fromkeys(("queue", "work", "need", "decision", "terminal"), 0)
    assert empty == {"items": [{"project_id": "no-such", "counts": zeros}]}
    # A project-confined token asking for another project sees none.
    confined = api.ws("GET", "/item-projects?project_id=proj-b", "grooming-agent")
    assert confined.status == 200 and confined.body == {"items": []}
    # An empty filter names no project: refused, not read as omitted (which counts every project,
    # so a board URL with an empty project segment would show another project's counts).
    blank = api.ws("GET", "/item-projects?project_id=", "viewer")
    assert blank.status == 400
    # A NUL is no text Postgres stores: refused as malformed, not passed to the driver (a 500).
    nul = api.ws("GET", "/item-projects?project_id=proj%00a", "viewer")
    assert nul.status == 400
