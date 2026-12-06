"""The built-in item view (DESIGN §6.0, src/sortyard/console/views/item.json): it validates as a
saved view, and every binding it names resolves for a viewer against an item with runs."""

from __future__ import annotations

import functools
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest

from sortyard.api import permissions
from sortyard.console import views
from sortyard.kernel.ledger import Ledger
from sortyard.kernel.states import shipped
from tests.api_harness import WS, Api, running_api
from tests.pg import requires_postgres


def item_view() -> dict[str, Any]:
    (f,) = [f for f in views.builtin_files() if f.name == "item.json"]
    doc: dict[str, Any] = json.loads(f.read_text())
    return doc


def pointer(doc: Any, path: str) -> Any:
    for part in path.lstrip("/").split("/"):
        doc = doc[part.replace("~1", "/").replace("~0", "~")]
    return doc


def test_the_item_view_validates_at_the_item_route() -> None:
    doc = item_view()
    assert doc["id"] == "item"
    assert doc["spec"]["route"] == "/items/{item_id}"
    assert views.errors(doc["spec"]) == []
    operations = {b["operation"] for b in doc["spec"]["bindings"]}
    assert {"getItem", "listItemRuns"} <= operations


@pytest.fixture
def api() -> Iterator[Api]:
    yield from running_api()


@requires_postgres
def test_the_item_views_bindings_resolve_for_a_viewer_against_an_item_with_runs(api: Api) -> None:
    ledger = Ledger(functools.partial(psycopg.connect, api.conninfo))
    ledger.create_item(tenant=WS, item="R", project="proj-a", title="Runs")
    start = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    built = {
        "branch": "sortyard/r",
        "pull_request": 12,
        "checks": ["ci"],
        "checks_configured": True,
    }
    reviewed = {"verdict": "changes", "findings": [{"kind": "security"}]}
    stays: list[tuple[str, str | None, dict[str, Any]]] = [
        ("admitted", None, {}),
        ("building", "admitted", built),
        ("reviewing", "building", reviewed),
    ]
    for sequence, (state, came_from, detail) in enumerate(stays, 1):
        declared = shipped().state(state)
        ledger.record(
            {
                "item": "R",
                "tenant": WS,
                "sequence": sequence,
                "state": state,
                "state_kind": declared.kind,
                "lifecycle": declared.lifecycle,
                "owner": declared.owner,
                "limit": declared.limit.text if declared.limit else None,
                "reason": declared.reason,
                "entered_at": (start + timedelta(hours=sequence)).isoformat(),
                "from_state": came_from,
                "from_kind": None if came_from is None else shipped().state(came_from).kind,
                "cause": "start" if sequence == 1 else "outcome",
                "detail": detail,
            }
        )

    model: dict[str, Any] = {}
    prefix = "/v1/workspaces/{workspace_id}"
    for binding in item_view()["spec"]["bindings"]:
        op = permissions.OPERATIONS[binding["operation"]]
        assert op.method == "GET" and "viewer" in op.roles, binding
        assert op.path.startswith(prefix), op.path
        params = {k: v.replace("{item_id}", "R") for k, v in binding.get("params", {}).items()}
        rest = op.path[len(prefix) :].format(**params)
        reply = api.ws("GET", rest, "viewer")
        assert reply.status == 200, (binding, reply.body)
        model[binding["path"].lstrip("/")] = reply.body

    assert pointer(model, "/item/title") == "Runs"
    runs = pointer(model, "/runs/items")
    assert [run["state"] for run in runs] == ["admitted", "building", "reviewing"]
    # The PR, checks and review verdict the chain shows are in each stay's detail for a viewer.
    assert runs[1]["detail"]["pull_request"] == 12
    assert runs[1]["detail"]["checks"] == ["ci"]
    assert runs[2]["detail"]["verdict"] == "changes"
    assert runs[2]["detail"]["findings"] == [{"kind": "security"}]
