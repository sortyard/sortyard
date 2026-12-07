"""Acceptance (plan item G1, I116; sy-dependency-set-kind): what a lane capability file holds of
a lane's dependencies (defaults, repositories, secrets, services, check-limit) is a definition of
kind dependency-set in the registry (SY-DEC-040), adopted per workspace or project, versioned and
pinned at admission like the state table.

- The live lane files load as version 1 of each project's dependency set, and admission resolves
  the same needs as today: the set made from a lane file gives back that lane, needs and all, and
  an item admitted under it is admitted and refused exactly as under the file.
- Adopting a new version for one project changes that project's next item only: another
  project, and the project's item already admitted, keep what they had.
- The item's timeline names the dependency-set version it ran under.
- With no set adopted the lane file (the ConfigMap) is the set, so nothing changes at install.
"""

from __future__ import annotations

import functools
from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta
from typing import Any

import psycopg
import pytest

from sortyard import definitions as d
from sortyard.api import handlers
from sortyard.kernel import capabilities
from sortyard.kernel.capabilities import CapabilityError, load, set_record, set_text, with_set
from sortyard.lane.runtime import pinned_lane
from tests.api_harness import WS, Api, FakeStarts, running_api
from tests.kernel_db import SPEC
from tests.pg import requires_postgres
from tests.worker_harness import LANE

ACTOR = {"kind": "operator", "id": "op-a"}
SLOW_LANE = replace(LANE, name="slowlane", check_limit=timedelta(minutes=150))
#: Every lane file the repository runs: the worker tests' lane, the shipped example, and one with
#: a check-limit.
LIVE = (LANE, load(capabilities.example_text()), SLOW_LANE)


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
    kernel = handlers.Kernel({LANE.name: LANE, SLOW_LANE.name: SLOW_LANE}, starts)
    yield from running_api(kernel=kernel)


def adopt(api: Api, text: str, project: str | None = None) -> int:
    with api.db() as conn:
        adopted, _ = d.adopt(conn, WS, d.DEPENDENCY_SET, text, actor=ACTOR, project=project)
    assert adopted.version is not None
    return adopted.version


def timeline_set(api: Api, item: str) -> dict[str, Any]:
    reply = api.ws("GET", f"/items/{item}/timeline", "viewer")
    assert reply.status == 200, reply.body
    found: dict[str, Any] = reply.body["definitions"][d.DEPENDENCY_SET]
    return found


@pytest.mark.parametrize("lane", LIVE, ids=lambda lane: lane.name)
def test_a_lane_file_is_its_own_dependency_set(lane: capabilities.Lane) -> None:
    errors, record = d.check(d.DEPENDENCY_SET, set_text(lane))
    assert errors == [] and record is not None
    assert with_set(lane, record) == lane
    needs = ["secret:" + lane.secrets[0]] if lane.secrets else []
    assert with_set(lane, record).needs_for(needs) == lane.needs_for(needs)


def test_the_default_set_is_the_lane_file() -> None:
    default = d.default(d.DEPENDENCY_SET)
    assert default.ref() == {
        "kind": d.DEPENDENCY_SET,
        "scope": "default",
        "project_id": None,
        "version": None,
    }
    assert d.lane_of(LANE, default) is LANE


def test_a_set_is_checked_before_it_is_adopted() -> None:
    assert d.check(d.DEPENDENCY_SET, "version = 1\nimages = {}\n")[0][0].startswith("unknown-key")
    undeclared = 'version = 1\ndefaults = ["secret:NOPE"]\n'
    assert "undeclared-need" in d.check(d.DEPENDENCY_SET, undeclared)[0][0]
    optional = 'version = 1\n[[secrets]]\nname = "A"\noptional = true\n'
    assert "no-optional-credentials" in d.check(d.DEPENDENCY_SET, optional)[0][0]
    assert "check-limit" in d.check(d.DEPENDENCY_SET, "version = 1\ncheck-limit = 5\n")[0][0]
    with pytest.raises(CapabilityError):
        set_record("version = 2\n")


@requires_postgres
def test_live_lane_files_adopt_as_version_1_and_admit_the_same(api: Api) -> None:
    # Before any adoption: the lane file. An undeclared need is refused, a declared one taken.
    refused = api.ws("POST", "/items", "operator", body("BEFORE-X", needs=["secret:NEW_TOKEN"]))
    assert refused.status == 422 and "undeclared-need" in str(refused.body)
    assert api.ws("POST", "/items", "operator", body("BEFORE")).status == 201
    assert timeline_set(api, "BEFORE")["scope"] == "default"
    for project in ("proj-a", "proj-b"):
        assert adopt(api, set_text(LANE), project) == 1
    for project in ("proj-a", "proj-b"):
        item = f"AFTER-{project}"
        asked = body(item, project, needs=["secret:DEPLOY_TOKEN", "service:cluster-api"])
        assert api.ws("POST", "/items", "operator", asked).status == 201
        assert timeline_set(api, item) == {
            "kind": d.DEPENDENCY_SET,
            "scope": "project",
            "project_id": project,
            "version": 1,
        }
        connect = functools.partial(psycopg.connect, api.conninfo)
        assert pinned_lane(connect, WS, item, LANE) == LANE
        x = api.ws(
            "POST", "/items", "operator", body(f"{item}-X", project, needs=["secret:NEW_TOKEN"])
        )
        assert x.status == 422 and "undeclared-need" in str(x.body)


@requires_postgres
def test_a_new_version_changes_that_projects_next_item_only(api: Api, starts: FakeStarts) -> None:
    connect = functools.partial(psycopg.connect, api.conninfo)
    for project in ("proj-a", "proj-b"):
        adopt(api, set_text(LANE), project)
    assert api.ws("POST", "/items", "operator", body("A-1")).status == 201
    # Version 2 for proj-a: a new secret, and checking at 30 minutes.
    newer = set_text(replace(LANE, secrets=(*LANE.secrets, "NEW_TOKEN")))
    newer = newer.replace("defaults = []", 'defaults = []\ncheck-limit = "30m"')
    assert adopt(api, newer, "proj-a") == 2
    new_need = ["secret:NEW_TOKEN"]
    assert api.ws("POST", "/items", "operator", body("A-2", needs=new_need)).status == 201
    other = api.ws("POST", "/items", "operator", body("B-1", "proj-b", needs=new_need))
    assert other.status == 422 and "undeclared-need" in str(other.body)
    assert api.ws("POST", "/items", "operator", body("B-2", "proj-b")).status == 201
    # Each item runs on the set it pinned: A-1 and B-2 on version 1, A-2 on version 2.
    assert timeline_set(api, "A-1")["version"] == 1
    assert timeline_set(api, "A-2")["version"] == 2
    assert timeline_set(api, "B-2") == {
        "kind": d.DEPENDENCY_SET,
        "scope": "project",
        "project_id": "proj-b",
        "version": 1,
    }
    assert "NEW_TOKEN" not in pinned_lane(connect, WS, "A-1", LANE).secrets
    assert "NEW_TOKEN" in pinned_lane(connect, WS, "A-2", LANE).secrets
    assert "NEW_TOKEN" not in pinned_lane(connect, WS, "B-2", LANE).secrets
    limit = starts.tables["A-2"].states["checking"].limit
    assert limit is not None and limit.duration == timedelta(minutes=30)
    limit = starts.tables["A-1"].states["checking"].limit
    assert limit is not None and limit.duration == timedelta(minutes=10)


@requires_postgres
def test_a_workspace_set_applies_to_projects_without_their_own(api: Api) -> None:
    newer = set_text(replace(LANE, services=(*LANE.services, "artifact-store")))
    assert adopt(api, newer) == 1
    asked = body("W-1", "proj-b", needs=["service:artifact-store"])
    assert api.ws("POST", "/items", "operator", asked).status == 201
    assert timeline_set(api, "W-1") == {
        "kind": d.DEPENDENCY_SET,
        "scope": "workspace",
        "project_id": None,
        "version": 1,
    }
    connect = functools.partial(psycopg.connect, api.conninfo)
    assert "artifact-store" in pinned_lane(connect, WS, "W-1", LANE).services
