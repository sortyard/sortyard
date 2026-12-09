"""Acceptance (sy-api-pickup-preview-finding-bff82608843c55d7): every ID the API checks against
store.ID_PATTERN is matched whole.

ID_PATTERN is anchored with `^…$`, and in Python `$` also matches before a trailing newline, so
`re.match(ID_PATTERN, "x\\n")` passes. Through the API, each write that takes an ID refuses the
ID with a trailing newline and takes the same ID without it: a document's id (the generic
store's check), admitItem's id and its blocked_by links, amendItem's blocked_by links, and a
backlog entry's id and links on create, update and admit. A body the API cannot take is refused
with 422 (Unprocessable Content), as every other bad ID in a body already is; a bad query
parameter (getPickupPreview's project_id, tests/test_api_pickup_preview.py) with 400.

And no ID check in src/sortyard/api uses re.match with ID_PATTERN, so a new site can't bring the
gap back.
"""

from __future__ import annotations

import ast
import pathlib
from collections.abc import Iterator
from typing import Any

import pytest

from sortyard.api import handlers
from tests.api_harness import Api, FakeStarts, running_api, task
from tests.kernel_db import SPEC
from tests.pg import requires_postgres
from tests.worker_harness import LANE

API_SRC = pathlib.Path(__file__).resolve().parent.parent / "src" / "sortyard" / "api"

#: The API's refusal of a body it cannot take.
REFUSED = 422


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
    return {"id": entry_id, "project_id": "proj-a", "title": entry_id, "spec": SPEC, **more}


@requires_postgres
def test_a_document_id_with_a_trailing_newline_is_refused(api: Api) -> None:
    r = api.ws("POST", "/tasks", "operator", task("task-ids\n", state="backlog"))
    assert r.status == REFUSED, r.body
    assert api.ws("GET", "/tasks/task-ids", "viewer").status == 404
    r = api.ws("POST", "/tasks", "operator", task("task-ids", state="backlog"))
    assert r.status == 201, r.body


@requires_postgres
def test_admit_item_refuses_an_id_or_link_with_a_trailing_newline(api: Api) -> None:
    r = api.ws("POST", "/items", "operator", item("ids-a\n"))
    assert (r.status, r.body["reason_code"]) == (REFUSED, "invalid"), r.body
    r = api.ws("POST", "/items", "operator", item("ids-a"))
    assert r.status == 201, r.body
    r = api.ws("POST", "/items", "operator", item("ids-b", blocked_by=["ids-a\n"]))
    assert (r.status, r.body["reason_code"]) == (REFUSED, "invalid"), r.body
    r = api.ws("POST", "/items", "operator", item("ids-b", blocked_by=["ids-a"]))
    assert r.status == 201, r.body
    assert r.body["blocked_by"] == ["ids-a"]


@requires_postgres
def test_amend_item_refuses_a_link_with_a_trailing_newline(api: Api) -> None:
    for each in ("ids-c", "ids-d"):
        assert api.ws("POST", "/items", "operator", item(each)).status == 201
    body = {"reason": "it waits on ids-c", "blocked_by": ["ids-c\n"]}
    r = api.ws("POST", "/items/ids-d/inputs", "operator", body)
    assert r.status == REFUSED, r.body
    assert api.ws("GET", "/items/ids-d", "viewer").body["blocked_by"] == []
    body["blocked_by"] = ["ids-c"]
    r = api.ws("POST", "/items/ids-d/inputs", "operator", body)
    assert r.status in (200, 201), r.body
    assert api.ws("GET", "/items/ids-d", "viewer").body["blocked_by"] == ["ids-c"]


@requires_postgres
def test_a_backlog_entry_refuses_an_id_or_link_with_a_trailing_newline(api: Api) -> None:
    for body in (entry("bl-ids\n"), entry("bl-ids", blocked_by=["ids-a\n"])):
        r = api.ws("POST", "/backlog", "operator", body)
        assert r.status == REFUSED, (body, r.body)
    assert api.ws("GET", "/backlog/bl-ids", "viewer").status == 404
    r = api.ws("POST", "/backlog", "operator", entry("bl-ids", lane=LANE.name))
    assert r.status == 201, r.body
    r = api.ws("PATCH", "/backlog/bl-ids", "operator", {"blocked_by": ["ids-a\n"]})
    assert r.status == REFUSED, r.body
    assert api.ws("GET", "/backlog/bl-ids", "viewer").body["blocked_by"] == []
    r = api.ws("PATCH", "/backlog/bl-ids", "operator", {"blocked_by": ["ids-a"]})
    assert r.status == 200, r.body
    assert r.body["blocked_by"] == ["ids-a"]
    # Admitted, as the item of the same id; the entry's id is the item's.
    r = api.ws("POST", "/backlog/bl-ids%0A/admit", "operator", {"repository": "walwarden/app"})
    assert r.status in (400, 404, REFUSED), r.body
    assert api.ws("GET", "/items/bl-ids", "viewer").status == 404
    r = api.ws("POST", "/backlog/bl-ids/admit", "operator", {"repository": "walwarden/app"})
    assert r.status == 201, r.body
    assert (r.body["item"]["id"], r.body["item"]["blocked_by"]) == ("bl-ids", ["ids-a"])


def _match_with_id_pattern(path: pathlib.Path) -> list[int]:
    """The lines of `path` that call re.match (or re.search) with ID_PATTERN as the pattern."""
    lines = []
    for node in ast.walk(ast.parse(path.read_text(), str(path))):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        if node.func.attr not in ("match", "search") or not node.args:
            continue
        if "ID_PATTERN" in ast.unparse(node.args[0]):
            lines.append(node.lineno)
    return lines


def test_no_id_check_in_the_api_uses_re_match_with_id_pattern() -> None:
    sources = sorted(API_SRC.rglob("*.py"))
    assert sources
    found = {
        f"{path.relative_to(API_SRC)}:{line}"
        for path in sources
        for line in _match_with_id_pattern(path)
    }
    assert not found, f"match ID_PATTERN whole (re.fullmatch), not with re.match: {found}"
    # And the checks are there to find: every one matches whole.
    handlers_src = (API_SRC / "handlers.py").read_text()
    assert handlers_src.count("re.fullmatch(store.ID_PATTERN,") >= 6
