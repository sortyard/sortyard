"""Acceptance (audit of 2026-12-07, S2; reverses the API adoption of plan item G1 that #216
and its fix commit d5f3e845 added): a lane's dependencies (defaults, repositories, secrets,
services, check-limit) come from its lane capability file, and from nothing else.

- The registry API does not adopt a dependency set: adoptDefinitionVersion refuses one (422,
  naming the lane file as the only source) and writes nothing; the other definition operations
  do not serve the kind. The store refuses one too, whoever calls it.
- A set a release before stored (a row of the registry's) is never read: admission pins the
  default (the lane file), admits and refuses exactly as the file does, and the item's
  timeline names scope default.
- sortyard-red-main watches the lane file's repositories (tests/test_red_main.py).
"""

from __future__ import annotations

import pathlib
from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta
from typing import Any

import psycopg
import pytest

from sortyard import definitions as d
from sortyard.api import handlers
from sortyard.kernel import capabilities
from sortyard.kernel.capabilities import load, set_text
from tests.api_harness import WS, Api, FakeStarts, running_api
from tests.fake_kernel_api import Contract
from tests.kernel_db import SPEC
from tests.pg import requires_postgres
from tests.worker_harness import LANE

CONTRACT = Contract()
SLOW_LANE = replace(LANE, name="slowlane", check_limit=timedelta(minutes=150))
_DIGEST = "registry.example/w@sha256:" + "0" * 64
#: The replica's lane (replica/lane.toml), its image placeholder given a digest as replica.sh does.
REPLICA = load(
    (pathlib.Path(__file__).parent.parent / "replica" / "lane.toml")
    .read_text()
    .replace("__WORKER_IMAGE__", _DIGEST)
)
#: A lane whose names TOML must escape: a check named with a quote and a backslash.
QUOTED = replace(
    LANE,
    name="quoted",
    repositories={
        name: replace(repository, checks=('ci "unit"', "lint \\n tab\tbell\x07", "ü ✓"))
        for name, repository in LANE.repositories.items()
    },
)
#: Every lane file the repository runs: the worker tests' lane, the shipped example, the
#: replica's, one with a check-limit, and one with names TOML must escape.
LIVE = (LANE, load(capabilities.example_text()), REPLICA, SLOW_LANE, QUOTED)


def body(item: str, project: str = "proj-a", **over: Any) -> dict[str, Any]:
    return {
        "id": item,
        "project_id": project,
        "title": item,
        "lane": LANE.name,
        "repository": "walwarden/app",
        "spec": SPEC,
        **over,
    }


@pytest.fixture
def starts() -> FakeStarts:
    return FakeStarts()


@pytest.fixture
def api(starts: FakeStarts) -> Iterator[Api]:
    kernel = handlers.Kernel({lane.name: lane for lane in LIVE}, starts)
    yield from running_api(kernel=kernel)


def contract_errors(operation: str, path: str, reply: Any) -> list[str]:
    """What spec/openapi.json says is wrong with a reply of the real API."""
    found = CONTRACT.find("GET", f"/v1/workspaces/{WS}{path}")
    assert found is not None and found[0].id == operation, path
    return CONTRACT.response_errors(found[0], reply.status, "application/json", reply.body)


def timeline_set(api: Api, item: str) -> dict[str, Any]:
    reply = api.ws("GET", f"/items/{item}/timeline", "viewer")
    assert reply.status == 200, reply.body
    found: dict[str, Any] = reply.body["definitions"][d.DEPENDENCY_SET]
    return found


DEFAULT_REF = {"kind": d.DEPENDENCY_SET, "scope": "default", "project_id": None, "version": None}
ACTOR = {"kind": "user", "id": "earlier-release", "role": "admin"}


def stored_by_an_earlier_release(api: Api, text: str, project: str | None) -> None:
    """A dependency-set row as a release that adopted sets wrote it, bypassing today's refusal."""
    _, record = d.check(d.DEPENDENCY_SET, text)
    assert record is not None
    with psycopg.connect(api.conninfo, autocommit=True) as conn, conn.transaction():
        d._adopt(conn, WS, d.DEPENDENCY_SET, text, record, ACTOR, project, "before S2")
        stored = conn.execute(
            "SELECT count(*) FROM sortyard.workflow WHERE workspace_id = %s AND kind = %s",
            (WS, d.DEPENDENCY_SET),
        ).fetchone()
    assert stored is not None and stored[0] >= 1


def test_the_default_set_is_the_lane_file_and_the_only_one() -> None:
    assert d.default(d.DEPENDENCY_SET).ref() == DEFAULT_REF
    assert d.DEPENDENCY_SET not in d.KINDS  # not a kind the API serves or a scope adopts
    assert d.DEPENDENCY_SET in d.ALL_KINDS  # still pinned at admission, as the default


@requires_postgres
def test_the_store_refuses_to_adopt_a_dependency_set(api: Api) -> None:
    with psycopg.connect(api.conninfo, autocommit=True) as conn:
        for follow, text in ((None, set_text(LANE)), ("default", None)):
            with pytest.raises(d.Refused) as refused:
                d.adopt(conn, WS, d.DEPENDENCY_SET, text, actor=ACTOR, follow=follow)
            assert refused.value.errors == [d.LANE_FILE_ONLY]
        assert d.versions(conn, WS, d.DEPENDENCY_SET) == []


@requires_postgres
def test_the_registry_api_refuses_to_adopt_a_dependency_set(api: Api) -> None:
    base = f"/definitions/{d.DEPENDENCY_SET}"
    for role in ("operator", "admin"):
        for project in (None, "proj-a"):
            asked: dict[str, Any] = {"text": set_text(LANE)}
            asked |= {"project_id": project} if project else {}
            reply = api.ws("POST", f"{base}/versions", role, asked)
            assert reply.status == 422, reply.body
            assert reply.body["reason_code"] == "definition"
            assert reply.body["errors"] == [d.LANE_FILE_ONLY]
            assert "lane" in reply.body["detail"] and "only source" in reply.body["detail"]
    follow = api.ws("POST", f"{base}/versions", "admin", {"follow": "default"})
    assert follow.status == 422 and follow.body["errors"] == [d.LANE_FILE_ONLY]
    for path in (base, f"{base}/default", f"{base}/versions", f"{base}/versions/1"):
        assert api.ws("GET", path, "viewer").status == 404, path
    check = api.ws("POST", f"{base}/check", "operator", {"text": set_text(LANE)})
    assert check.status == 404
    with psycopg.connect(api.conninfo) as conn:
        assert d.versions(conn, WS, d.DEPENDENCY_SET) == []
    # The kinds the API serves still adopt.
    table = api.ws("GET", "/definitions/state-table/default", "viewer")
    assert table.status == 200, table.body


@requires_postgres
@pytest.mark.parametrize("lane", LIVE, ids=lambda lane: lane.name)
def test_a_set_stored_before_is_never_read_admission_runs_the_lane_file(
    api: Api, lane: capabilities.Lane
) -> None:
    """A set that would declare a new secret, service and repository, stored for proj-a and for
    the workspace by an earlier release: admission ignores it and decides by the lane file
    alone, for proj-a as for proj-b. A secret or service the lane file does not declare is the
    shipped table's planning question (G3), so that item is admitted on the lane file's set; a
    repository it does not declare is refused, for proj-a as for proj-b."""
    some = next(iter(lane.repositories.values()))
    other = replace(some, name="elsewhere/not-in-the-lane-file")
    wider = replace(
        lane,
        secrets=(*lane.secrets, "NEW_TOKEN"),
        services=(*lane.services, "x"),
        repositories={**lane.repositories, other.name: other},
    )
    stored_by_an_earlier_release(api, set_text(wider), "proj-a")
    stored_by_an_earlier_release(api, set_text(wider), None)
    declared = [f"secret:{name}" for name in lane.secrets]
    declared += [f"service:{name}" for name in lane.services]
    for n, repository in enumerate(lane.repositories):
        for k, needs in enumerate((declared, ["secret:NEW_TOKEN"], ["service:x"])):
            replies = {}
            for project in ("proj-a", "proj-b"):
                asked = body(f"{project}-{n}-{k}", project, lane=lane.name, needs=needs)
                reply = api.ws("POST", "/items", "operator", {**asked, "repository": repository})
                replies[project] = (reply.status, reply.body.get("needs"))
            assert replies["proj-a"] == replies["proj-b"], (repository, needs)
            assert replies["proj-a"] == (201, needs), replies
            for project in ("proj-a", "proj-b"):
                assert timeline_set(api, f"{project}-{n}-{k}") == DEFAULT_REF
    for project in ("proj-a", "proj-b"):
        asked = body(f"{project}-elsewhere", project, lane=lane.name, needs=declared)
        reply = api.ws("POST", "/items", "operator", {**asked, "repository": other.name})
        assert reply.status == 422, (project, reply.body)


@requires_postgres
def test_an_items_definitions_still_name_the_default_set_as_the_spec_documents(api: Api) -> None:
    stored_by_an_earlier_release(api, set_text(LANE), "proj-a")
    assert api.ws("POST", "/items", "operator", body("PIN-0")).status == 201
    for path, operation in (
        ("/items/PIN-0", "getItem"),
        ("/items/PIN-0/timeline", "getItemTimeline"),
    ):
        reply = api.ws("GET", path, "viewer")
        assert reply.body["definitions"][d.DEPENDENCY_SET] == DEFAULT_REF
        assert contract_errors(operation, path, reply) == []


@requires_postgres
def test_the_store_never_reads_a_stored_set(api: Api) -> None:
    stored_by_an_earlier_release(api, set_text(LANE), "proj-a")
    stored_by_an_earlier_release(api, set_text(LANE), None)
    with psycopg.connect(api.conninfo) as conn:
        for project in ("proj-a", None):
            assert d.versions(conn, WS, d.DEPENDENCY_SET, project) == []
            assert d.version(conn, WS, d.DEPENDENCY_SET, 1, project) is None
            assert d.latest(conn, WS, d.DEPENDENCY_SET, project) is None
            assert d.resolve(conn, WS, d.DEPENDENCY_SET, project).ref() == DEFAULT_REF
