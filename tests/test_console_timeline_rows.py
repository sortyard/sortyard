"""A Timeline bound to a data-model list (sy-console-timeline-rows-v2, CASE 3).

The view check saveView and the built-in check use (console/views.py errors and
view_fields.unbound_values) refuses a bound Timeline that names a row field not in its bound
read's 200 response, and accepts one whose fields all are. The console's rendering of it is
console/src/catalog/timeline.test.tsx."""

from __future__ import annotations

import copy
from collections.abc import Iterator
from typing import Any

import pytest

from sortyard.console import view_fields, views
from tests.api_harness import Api, running_api
from tests.pg import requires_postgres

ROW: dict[str, Any] = {
    "title": "state",
    "started_at": "entered_at",
    "ended_at": "left_at",
    "fields": [{"label": "Owner", "key": "owner"}, {"label": "Kind", "key": "state_kind"}],
}


def chain_spec(**timeline: Any) -> dict[str, Any]:
    """A view that binds an item's stays (listItemRuns) and draws them on a bound Timeline."""
    rows = {"@path": "/runs/items"}
    stays: dict[str, Any] = {"id": "stays", "component": "Timeline", "rows": rows}
    stays.update(timeline or {"row": copy.deepcopy(ROW)})
    return {
        "route": "/chain/{item_id}",
        "a2ui": [
            {
                "version": "1.0",
                "createSurface": {"surfaceId": "chain", "catalogId": views.CATALOG_ID},
            },
            {
                "version": "1.0",
                "updateComponents": {
                    "surfaceId": "chain",
                    "components": [
                        {"id": "root", "component": "Column", "children": ["stays"]},
                        stays,
                    ],
                },
            },
        ],
        "bindings": [
            {"path": "/runs", "operation": "listItemRuns", "params": {"item_id": "{item_id}"}}
        ],
    }


def test_a_bound_timeline_whose_row_fields_are_all_in_the_response_is_accepted() -> None:
    doc = chain_spec()
    assert views.errors(doc) == []
    assert view_fields.unbound_values(doc) == []


@pytest.mark.parametrize(
    ("where", "change"),
    [
        ("stays/row/title", lambda row: row.update(title="colour")),
        ("stays/row/started_at", lambda row: row.update(started_at="begun")),
        ("stays/row/ended_at", lambda row: row.update(ended_at="finished")),
        ("stays/row/fields/1/key", lambda row: row["fields"][1].update(key="colour")),
        ("stays/row/fields/0/key", lambda row: row["fields"][0].update(key="owner/name")),
    ],
)
def test_a_bound_timeline_naming_a_row_field_not_in_the_response_is_refused(
    where: str, change: Any
) -> None:
    row = copy.deepcopy(ROW)
    change(row)
    doc = chain_spec(row=row)
    assert views.errors(doc) == []
    problems = view_fields.unbound_values(doc)
    assert problems and all(p.startswith(where + ":") for p in problems), problems
    assert any("listItemRuns" in p and "/runs/items/0/" in p for p in problems), problems


def test_a_bound_timeline_on_a_value_that_is_not_a_list_is_refused() -> None:
    doc = chain_spec(row=copy.deepcopy(ROW))
    doc["a2ui"][1]["updateComponents"]["components"][1]["rows"] = {"@path": "/runs"}
    assert any("is not a list" in p for p in view_fields.unbound_values(doc))


@pytest.mark.parametrize(
    "timeline",
    [
        {"row": ROW, "entries": []},
        {"row": {"title": "state"}},
        {"row": {**ROW, "colour": "state"}},
        {"row": {**ROW, "fields": [{"label": "Owner"}]}},
    ],
)
def test_the_catalog_refuses_a_malformed_bound_timeline(timeline: dict[str, Any]) -> None:
    assert views.errors(chain_spec(**copy.deepcopy(timeline)))


def test_a_bound_timeline_without_its_row_fields_is_refused() -> None:
    doc = chain_spec()
    del doc["a2ui"][1]["updateComponents"]["components"][1]["row"]
    assert views.errors(doc)


def test_a_literal_timeline_still_keeps_the_rules() -> None:
    doc = chain_spec()
    comps = doc["a2ui"][1]["updateComponents"]["components"]
    entries = [{"title": "t", "status": "done"}]
    comps[1] = {"id": "stays", "component": "Timeline", "entries": entries}
    assert views.errors(doc) == [] and view_fields.unbound_values(doc) == []


@pytest.fixture(scope="module")
def save_api() -> Iterator[Api]:
    yield from running_api()


@requires_postgres
def test_save_view_refuses_an_unbound_timeline_row_field_and_stores_a_bound_one(
    save_api: Api,
) -> None:
    bad_row = copy.deepcopy(ROW)
    bad_row["fields"][0]["key"] = "colour"
    bad = save_api.ws(
        "PUT", "/views/chain-bad", "operator", {"title": "Chain", "spec": chain_spec(row=bad_row)}
    )
    assert bad.status == 422, bad.body
    assert "stays/row/fields/0/key" in bad.body["detail"], bad.body
    assert "/runs/items/0/colour" in bad.body["detail"], bad.body
    assert save_api.ws("GET", "/views/chain-bad", "viewer").status == 404

    doc = chain_spec()
    good = save_api.ws("PUT", "/views/chain-good", "operator", {"title": "Chain", "spec": doc})
    assert good.status == 201, good.body
    got = save_api.ws("GET", "/views/chain-good", "viewer")
    assert got.status == 200 and got.body["spec"] == doc, got.body
