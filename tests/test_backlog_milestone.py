"""Acceptance: a backlog entry carries a milestone (sy-backlog-milestones, owner intent I137).

A milestone is a short label (a slug: a-z, 0-9 and -, 1 to 64 characters) a person sets when
filing an entry or later and filters the backlog by, so a project's backlog is grouped into
milestones inside Sortyard; an admitted entry's item carries the same milestone.

CASE 1-6 run through the API against real Postgres (tests/api_harness.py).
"""

from __future__ import annotations

import pathlib
import shutil
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest

from sortyard.api import handlers
from sortyard.kernel import capabilities
from tests.api_harness import WS, Api, FakeStarts, running_api
from tests.pg import MIGRATIONS, Database, fresh_database, requires_postgres

LANE = capabilities.load(capabilities.example_text())
STARTS = FakeStarts()
ROOT = pathlib.Path(__file__).resolve().parent.parent
MIGRATION = "0046_backlog_entry_milestone.sql"

SPEC = {
    "outcome": "the backlog groups entries into milestones",
    "acceptance": [{"test": "tests/test_backlog_milestone.py", "name": "it is grouped"}],
}


def entry(eid: str, project: str = "proj-a", **extra: Any) -> dict[str, Any]:
    return {"id": eid, "project_id": project, "title": f"Entry {eid}", "spec": SPEC, **extra}


@pytest.fixture(scope="module")
def api() -> Iterator[Api]:
    yield from running_api(kernel=handlers.Kernel({LANE.name: LANE}, STARTS))


def create(api: Api, body: dict[str, Any]) -> Any:
    r = api.ws("POST", "/backlog", "operator", body)
    assert r.status == 201, r.body
    return r.body


def listed(api: Api, project: str, query: str = "") -> list[dict[str, Any]]:
    r = api.ws("GET", f"/projects/{project}/backlog{query}", "viewer")
    assert r.status == 200, r.body
    items: list[dict[str, Any]] = r.body["items"]
    return items


def audits(api: Api, eid: str) -> list[dict[str, Any]]:
    with api.db() as conn:
        rows = conn.execute(
            "SELECT doc FROM sortyard.audit_log"
            " WHERE doc -> 'object' ->> 'kind' = 'backlog_entry' AND doc -> 'object' ->> 'id' = %s"
            " ORDER BY doc ->> 'ts'",
            [eid],
        ).fetchall()
    return [row[0] for row in rows]


@requires_postgres
def test_case_1_create_stores_the_milestone_and_reads_return_it(api: Api) -> None:
    made = create(api, entry("ms-1-with", "proj-b", milestone="factory-stops"))
    assert made["milestone"] == "factory-stops"
    got = api.ws("GET", "/backlog/ms-1-with", "viewer")
    assert got.status == 200 and got.body["milestone"] == "factory-stops"
    without = create(api, entry("ms-1-without", "proj-b"))
    assert without["milestone"] is None
    assert api.ws("GET", "/backlog/ms-1-without", "viewer").body["milestone"] is None
    by_id = {each["id"]: each["milestone"] for each in listed(api, "proj-b")}
    assert by_id["ms-1-with"] == "factory-stops"
    assert by_id["ms-1-without"] is None
    # The same body again is the same entry; another milestone is another body.
    again = api.ws(
        "POST", "/backlog", "operator", entry("ms-1-with", "proj-b", milestone="factory-stops")
    )
    assert again.status == 200, again.body
    other = api.ws("POST", "/backlog", "operator", entry("ms-1-with", "proj-b", milestone="other"))
    assert other.status == 409, other.body


@requires_postgres
def test_case_2_update_changes_and_clears_it_with_one_audit_entry_each(api: Api) -> None:
    made = create(api, entry("ms-2", milestone="factory-stops", lane="example"))
    changed = api.ws("PATCH", "/backlog/ms-2", "operator", {"milestone": "safe-merges"})
    assert changed.status == 200, changed.body
    assert changed.body["milestone"] == "safe-merges"
    for key in ("rank", "state", "spec", "title", "lane"):
        assert changed.body[key] == made[key], key
    updates = [doc for doc in audits(api, "ms-2") if doc["action"] == "update"]
    assert len(updates) == 1
    (update,) = updates
    assert update["actor"]
    assert update["before"]["milestone"] == "factory-stops"
    assert update["after"]["milestone"] == "safe-merges"
    cleared = api.ws("PATCH", "/backlog/ms-2", "operator", {"milestone": None})
    assert cleared.status == 200, cleared.body
    assert cleared.body["milestone"] is None
    for key in ("rank", "state", "spec"):
        assert cleared.body[key] == made[key], key
    updates = [doc for doc in audits(api, "ms-2") if doc["action"] == "update"]
    assert len(updates) == 2
    assert updates[1]["before"]["milestone"] == "safe-merges"
    assert updates[1]["after"]["milestone"] is None
    assert api.ws("GET", "/backlog/ms-2", "viewer").body["milestone"] is None


@requires_postgres
def test_case_3_list_filters_by_milestone_in_rank_order_with_state(api: Api) -> None:
    project = "proj-c"
    with api.db() as conn:
        conn.execute(
            "INSERT INTO sortyard.project (doc) SELECT jsonb_set(doc, '{id}', %s::jsonb)"
            " FROM sortyard.project WHERE workspace_id = %s AND id = 'proj-a'"
            " ON CONFLICT DO NOTHING",
            ['"proj-c"', WS],
        )
    create(api, entry("ms-3-a", project, milestone="safe-merges"))
    create(api, entry("ms-3-b", project, milestone="factory-stops"))
    create(api, entry("ms-3-c", project, milestone="safe-merges"))
    create(api, entry("ms-3-d", project))
    create(api, entry("ms-3-e", project, milestone="safe-merges"))
    create(api, entry("ms-3-other", "proj-b", milestone="safe-merges"))
    top = api.ws("POST", "/backlog/ms-3-e/rank", "operator", {"to": "top"})
    assert top.status == 200, top.body
    dropped = api.ws("POST", "/backlog/ms-3-c/drop", "operator", {"reason": "not needed"})
    assert dropped.status == 200, dropped.body
    ids = [each["id"] for each in listed(api, project, "?milestone=safe-merges")]
    assert ids == ["ms-3-e", "ms-3-a", "ms-3-c"]
    open_ids = [each["id"] for each in listed(api, project, "?milestone=safe-merges&state=open")]
    assert open_ids == ["ms-3-e", "ms-3-a"]
    gone = [each["id"] for each in listed(api, project, "?state=dropped&milestone=safe-merges")]
    assert gone == ["ms-3-c"]
    assert listed(api, project, "?milestone=nothing-here") == []
    everything = [each["id"] for each in listed(api, project)]
    assert everything == ["ms-3-e", "ms-3-a", "ms-3-b", "ms-3-d", "ms-3-c"]
    bad = api.ws("GET", f"/projects/{project}/backlog?milestone=Not_A_Slug", "viewer")
    assert bad.status == 400, bad.body


@requires_postgres
def test_case_4_a_milestone_that_is_not_a_slug_is_refused_and_nothing_is_stored(
    api: Api,
) -> None:
    create(api, entry("ms-4-kept", milestone="kept"))
    for value in ("", "x" * 65, "Safe-Merges", "safe_merges", "safe merges", "née", 7, ["a"]):
        r = api.ws("POST", "/backlog", "operator", entry("ms-4-bad", milestone=value))
        assert r.status == 422, (value, r.body)
        assert "milestone" in r.body["detail"], r.body
        u = api.ws("PATCH", "/backlog/ms-4-kept", "operator", {"milestone": value})
        assert u.status == 422, (value, u.body)
        assert "milestone" in u.body["detail"], u.body
    assert api.ws("GET", "/backlog/ms-4-bad", "viewer").status == 404
    assert api.ws("GET", "/backlog/ms-4-kept", "viewer").body["milestone"] == "kept"
    assert [doc["action"] for doc in audits(api, "ms-4-kept")] == ["create"]
    longest = create(api, entry("ms-4-longest", milestone="a-" * 31 + "z9"))
    assert len(longest["milestone"]) == 64


@requires_postgres
def test_case_5_admission_gives_the_item_the_entry_milestone(api: Api) -> None:
    create(
        api, entry("ms-5-with", lane="example", repository="example/app", milestone="safe-merges")
    )
    r = api.ws("POST", "/backlog/ms-5-with/admit", "operator", None)
    assert r.status == 201, r.body
    assert r.body["entry"]["milestone"] == "safe-merges"
    item = api.ws("GET", "/items/ms-5-with", "viewer")
    assert item.status == 200, item.body
    assert item.body["milestone_id"] == "safe-merges"
    with api.db() as conn:
        stored = conn.execute(
            "SELECT milestone_id FROM sortyard.item WHERE workspace_id = %s AND id = %s",
            [WS, "ms-5-with"],
        ).fetchone()
    assert stored == ("safe-merges",)
    again = api.ws("POST", "/backlog/ms-5-with/admit", "operator", None)
    assert again.status == 200, again.body

    create(api, entry("ms-5-without", lane="example", repository="example/app"))
    r = api.ws("POST", "/backlog/ms-5-without/admit", "operator", None)
    assert r.status == 201, r.body
    item = api.ws("GET", "/items/ms-5-without", "viewer")
    assert item.status == 200 and item.body["milestone_id"] is None


@pytest.fixture
def empty_db() -> Iterator[Database]:
    yield from fresh_database()


@requires_postgres
def test_case_6_the_migration_applies_and_reverses(
    empty_db: Database, tmp_path: pathlib.Path
) -> None:
    names = sorted(p.name for p in MIGRATIONS.glob("*.sql"))
    # Applied after the latest migration before it (later ones, e.g. 0047, come after).
    assert MIGRATION in names
    upto = tmp_path / "migrations"
    upto.mkdir()
    shutil.copy(MIGRATIONS / "migrate.sh", upto)
    for name in names[: names.index(MIGRATION)]:
        shutil.copy(MIGRATIONS / name, upto)
    assert empty_db.migrate(upto).returncode == 0
    column = (
        "SELECT count(*) FROM information_schema.columns WHERE table_schema = 'sortyard'"
        " AND table_name = 'backlog_entry' AND column_name = 'milestone'"
    )
    assert empty_db.value(column) == "0"
    shutil.copy(MIGRATIONS / MIGRATION, upto)
    applied = empty_db.migrate(upto)
    assert applied.returncode == 0, applied.stderr
    assert empty_db.value(column) == "1"
    with psycopg.connect(dbname=empty_db.name, autocommit=True) as conn:
        nullable = conn.execute(
            "SELECT is_nullable FROM information_schema.columns WHERE table_schema = 'sortyard'"
            " AND table_name = 'backlog_entry' AND column_name = 'milestone'"
        ).fetchone()
        assert nullable == ("YES",)
        # The reverse the migration names in its header takes it out again.
        text = (MIGRATIONS / MIGRATION).read_text()
        reverse = [
            line.removeprefix("--").strip()
            for line in text.splitlines()
            if line.startswith("--   ")
        ]
        assert reverse, "the migration names how it reverses"
        for statement in reverse:
            conn.execute(statement)
    assert empty_db.value(column) == "0"


def test_case_6_the_field_and_the_query_parameter_are_in_the_spec_and_contract_test() -> None:
    import json

    spec = json.loads((ROOT / "spec" / "openapi.json").read_text())
    assert "milestone" in spec["components"]["schemas"]["BacklogEntry"]["properties"]
    path = spec["paths"]["/v1/workspaces/{workspace_id}/projects/{project_id}/backlog"]["get"]
    assert "milestone" in {p.get("name") for p in path["parameters"]}
    contract = (ROOT / "tests" / "test_api_contract.py").read_text()
    assert "test_a_backlog_entry_milestone_is_in_the_spec" in contract
