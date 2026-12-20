"""Acceptance (sy-api-pickup-preview-finding-bff82608843c55d7): every ID the API checks against
store.ID_PATTERN is matched whole.

ID_PATTERN is anchored with `^…$`, and in Python `$` also matches before a trailing newline, so
`re.match(ID_PATTERN, "x\\n")` passes. Through the API, each write that takes an ID refuses the
ID with a trailing newline with 400 (a malformed request: no identifier carries a control
character) and takes the same ID without it: a document's id and workspace_id (the generic
store's check), admitItem's id and its blocked_by links, amendItem's blocked_by links, and a
backlog entry's id and links on create, update and admit. getPickupPreview's project_id is
tests/test_api_pickup_preview.py's.

And ID_PATTERN is matched in one place in src/sortyard/api (store.is_id, with re.fullmatch), so a
new site can't bring the gap back.
"""

from __future__ import annotations

import ast
import pathlib
from collections.abc import Iterator
from typing import Any

import pytest

from sortyard.api import handlers, store
from tests.api_harness import WS, Api, FakeStarts, running_api, task
from tests.kernel_db import SPEC
from tests.pg import requires_postgres
from tests.worker_harness import LANE

API_SRC = pathlib.Path(__file__).resolve().parent.parent / "src" / "sortyard" / "api"

#: The API's refusal of a malformed request: an ID ending in a newline.
REFUSED = 400


@pytest.fixture(scope="module")
def api() -> Iterator[Api]:
    yield from running_api(kernel=handlers.Kernel({LANE.name: LANE}, FakeStarts()))


def item(item_id: str, **more: Any) -> dict[str, Any]:
    return {
        "id": item_id,
        "project_id": "proj-a",
        "title": item_id,
        "lane": LANE.name,
        "repository": "walwarden/app",
        "spec": SPEC,
        **more,
    }


def entry(entry_id: str, **more: Any) -> dict[str, Any]:
    return {
        "id": entry_id,
        "project_id": "proj-a",
        "title": entry_id,
        "spec": {**SPEC, "runner": "local-agent"},
        **more,
    }


@requires_postgres
def test_a_document_id_with_a_trailing_newline_is_refused(api: Api) -> None:
    r = api.ws("POST", "/tasks", "operator", task("task-ids\n", state="backlog"))
    assert (r.status, r.body["reason_code"]) == (REFUSED, "malformed"), r.body
    assert api.ws("GET", "/tasks/task-ids", "viewer").status == 404
    r = api.ws(
        "POST", "/tasks", "operator", task("task-ids", state="backlog", workspace_id=WS + "\n")
    )
    assert (r.status, r.body["reason_code"]) == (REFUSED, "malformed"), r.body
    assert api.ws("GET", "/tasks/task-ids", "viewer").status == 404
    r = api.ws("POST", "/tasks", "operator", task("task-ids", state="backlog"))
    assert r.status == 201, r.body


@requires_postgres
def test_admit_item_refuses_an_id_or_link_with_a_trailing_newline(api: Api) -> None:
    r = api.ws("POST", "/items", "operator", item("ids-a\n"))
    assert (r.status, r.body["reason_code"]) == (REFUSED, "malformed"), r.body
    r = api.ws("POST", "/items", "operator", item("ids-a"))
    assert r.status == 201, r.body
    r = api.ws("POST", "/items", "operator", item("ids-b", blocked_by=["ids-a\n"]))
    assert (r.status, r.body["reason_code"]) == (REFUSED, "malformed"), r.body
    r = api.ws("POST", "/items", "operator", item("ids-b", blocked_by=["ids-a"]))
    assert r.status == 201, r.body
    assert r.body["blocked_by"] == ["ids-a"]


@requires_postgres
def test_amend_item_refuses_a_link_with_a_trailing_newline(api: Api) -> None:
    for each in ("ids-c", "ids-d"):
        assert api.ws("POST", "/items", "operator", item(each)).status == 201
    body = {"reason": "it waits on ids-c", "blocked_by": ["ids-c\n"]}
    r = api.ws("POST", "/items/ids-d/inputs", "operator", body)
    assert (r.status, r.body["reason_code"]) == (REFUSED, "malformed"), r.body
    assert api.ws("GET", "/items/ids-d", "viewer").body["blocked_by"] == []
    body["blocked_by"] = ["ids-c"]
    r = api.ws("POST", "/items/ids-d/inputs", "operator", body)
    assert r.status in (200, 201), r.body
    assert api.ws("GET", "/items/ids-d", "viewer").body["blocked_by"] == ["ids-c"]


@requires_postgres
def test_a_backlog_entry_refuses_an_id_or_link_with_a_trailing_newline(api: Api) -> None:
    # The entry's link, as an item of its own (this test's, so it holds run alone).
    assert api.ws("POST", "/items", "operator", item("ids-e")).status == 201
    for body in (entry("bl-ids\n"), entry("bl-ids", blocked_by=["ids-e\n"])):
        r = api.ws("POST", "/backlog", "operator", body)
        assert (r.status, r.body["reason_code"]) == (REFUSED, "malformed"), (body, r.body)
    assert api.ws("GET", "/backlog/bl-ids", "viewer").status == 404
    r = api.ws("POST", "/backlog", "operator", entry("bl-ids", lane=LANE.name))
    assert r.status == 201, r.body
    r = api.ws("PATCH", "/backlog/bl-ids", "operator", {"blocked_by": ["ids-e\n"]})
    assert (r.status, r.body["reason_code"]) == (REFUSED, "malformed"), r.body
    assert api.ws("GET", "/backlog/bl-ids", "viewer").body["blocked_by"] == []
    r = api.ws("PATCH", "/backlog/bl-ids", "operator", {"blocked_by": ["ids-e"]})
    assert r.status == 200, r.body
    assert r.body["blocked_by"] == ["ids-e"]
    # Admitted, as the item of the same id; the entry's id is the item's.
    r = api.ws("POST", "/backlog/bl-ids%0A/admit", "operator", {"repository": "walwarden/app"})
    assert (r.status, r.body["reason_code"]) == (REFUSED, "malformed"), r.body
    assert api.ws("GET", "/items/bl-ids", "viewer").status == 404
    r = api.ws("POST", "/backlog/bl-ids/admit", "operator", {"repository": "walwarden/app"})
    assert r.status == 201, r.body
    assert (r.body["item"]["id"], r.body["item"]["blocked_by"]) == ("bl-ids", ["ids-e"])


@requires_postgres
def test_an_id_outside_the_pattern_without_a_control_character_is_still_422(api: Api) -> None:
    r = api.ws("POST", "/items", "operator", item("not an id"))
    assert (r.status, r.body["reason_code"]) == (422, "invalid"), r.body


def _id_pattern_uses(path: pathlib.Path) -> list[str]:
    """Every use of ID_PATTERN in `path` (by name, attribute, import, string or its literal),
    outside the one place allowed: store.py's definition and store.is_id."""
    text = path.read_text()
    tree = ast.parse(text, str(path))
    allowed: set[int] = set()
    if path.name == "store.py":
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "ID_PATTERN" for t in node.targets
            ):
                allowed.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))
            if isinstance(node, ast.FunctionDef) and node.name == "is_id":
                allowed.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))
    literal = store.ID_PATTERN.strip("^$")
    found = []
    for number, line in enumerate(text.splitlines(), 1):
        if number not in allowed and ("ID_PATTERN" in line or literal in line):
            found.append(f"{path.relative_to(API_SRC)}:{number}")
    return found


def test_id_pattern_is_matched_whole_in_one_place() -> None:
    sources = sorted(API_SRC.rglob("*.py"))
    assert sources
    found = [use for path in sources for use in _id_pattern_uses(path)]
    assert not found, f"check IDs with store.is_id / store.check_id, not ID_PATTERN: {found}"
    # The one place matches whole: a trailing newline, or any character outside, is not an id.
    assert store.is_id("proj-a")
    for bad in ("proj-a\n", "proj-a\r\n", "\nproj-a", "proj a", "", None):
        assert not store.is_id(bad), bad
    is_id = next(
        node
        for node in ast.walk(ast.parse((API_SRC / "store.py").read_text()))
        if isinstance(node, ast.FunctionDef) and node.name == "is_id"
    )
    assert "re.fullmatch(ID_PATTERN" in ast.unparse(is_id)
