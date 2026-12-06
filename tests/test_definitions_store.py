"""Acceptance (SY-DEC-040 first slice entry 1, sy-definitions-registry-store): state tables and
decision policies as immutable versions in Postgres, in workspace and project scope, with the
image's files as the default.

The checks run on text alone; the store's half runs on a fresh migrated Postgres (tests/pg.py).
"""

from __future__ import annotations

import functools
import pathlib
import re
from collections.abc import Iterator
from typing import Any

import psycopg
import psycopg.conninfo
import pytest
from psycopg.types.json import Jsonb

from sortyard import definitions as d
from sortyard.api import store as api_store
from sortyard.kernel import policy, states
from tests.api_harness import INSTALLATION, project
from tests.pg import migrated_database, requires_postgres

WS, OTHER = "ws-a", "ws-b"
ACTOR = {"kind": "operator", "id": "op-a"}
TABLE = states.shipped_text()
V8 = (pathlib.Path(__file__).parent / "item_states_v8.toml").read_text()
V9 = (pathlib.Path(__file__).parent / "item_states_v9.toml").read_text()
POLICY = policy.shipped_text()


def edited(text: str, old: str, new: str) -> str:
    assert old in text, old
    return text.replace(old, new, 1)


# --- the checks, on text alone ----------------------------------------------------------------


def test_the_image_files_pass_every_check() -> None:
    assert d.check(d.STATE_TABLE, TABLE)[0] == []
    assert TABLE == V8  # this release ships level 8
    assert d.check(d.DECISION_POLICY, POLICY)[0] == []


def test_a_level_9_table_is_read_but_not_adopted_in_this_release() -> None:
    """The workflow reads level 9 (every path rule a table key), but the release before this
    one reads only level 8: a stored level 9 table would stop that project's admission there
    after a rollback, and an item pinned to one would not replay. So it is refused, by name,
    until no such release can be rolled back to."""
    errors, record = d.check(d.STATE_TABLE, V9)
    assert record is None and any("rules level 9" in e and "not yet adopted" in e for e in errors)
    assert len(errors) == 1, errors  # otherwise the table is sound
    assert d.check(d.STATE_TABLE, V9, d.READ) == ([], states.to_record(states.load(V9)))


def test_a_level_8_table_with_a_history_section_still_passes() -> None:
    """The releases before level 9 ignored top-level keys they did not read: a level 8 table
    stored with a [history] section there is still admitted, and the section means nothing."""
    text = V8 + '\n[history]\nnote = "project metadata"\n'
    errors, record = d.check(d.STATE_TABLE, text)
    assert errors == [] and record is not None and "history" not in record


def test_a_changed_limit_or_transition_or_an_added_state_is_the_users() -> None:
    text = edited(TABLE, 'limit = "10m"', 'limit = "30m"')
    text = edited(text, 'conflict = "fixing"', 'conflict = "decision"')
    errors, record = d.check(d.STATE_TABLE, text)
    assert errors == []
    assert record is not None and record["states"]["checking"]["limit"]["text"] == "30m"


@pytest.mark.parametrize(
    ("text", "names"),
    [
        # The loader's rules: a state with no exit.
        (edited(TABLE, 'next = { answered = "decision" }', "next = {}"), "state 'escalated'"),
        # At level 8, dropping a state the running workflow keys rules on.
        (
            re.sub(r"\[states\.reviewing\].*?\n\n", "", V8, flags=re.S),
            "state 'reviewing'",
        ),
        # A state the executor owns under a name that gives it no mode.
        (
            TABLE.replace("[states.fixing]", "[states.repairing]").replace(
                '"fixing"', '"repairing"'
            ),
            "state 'repairing'",
        ),
        # Re-owning one.
        (edited(TABLE, 'owner = "ci-adapter"', 'owner = "executor"'), "state 'checking'"),
        # A state the executor owns under a name that gives it no mode.
        (
            TABLE.replace("[states.building]", "[states.constructing]").replace(
                '"building"', '"constructing"'
            ),
            "state 'constructing'",
        ),
        # A merged change that ends nowhere: links would clear differently after a rollback.
        (edited(TABLE, 'lifecycle = "merged"\n', ""), "state 'merged'"),
        # An owner no worker registers.
        (edited(TABLE, 'owner = "merge-adapter"', 'owner = "deployer"'), "state 'merging'"),
        # A queue owned by the decision step, which no worker dispatches.
        (
            edited(TABLE, 'owner = "scheduler"', 'owner = "decision-service"'),
            "state 'admitted'",
        ),
        # A verify round's verdict the table no longer handles.
        (edited(TABLE, 'findings = "fixing", ', ""), "state 'reviewing'"),
        # Another rules level.
        (edited(TABLE, "version = 8", "version = 7"), "version"),
        # A rules level 9 key on a level 8 table.
        (
            edited(V8, 'owner = "ci-adapter"', 'owner = "ci-adapter"\nprobe = true'),
            "state 'checking'",
        ),
        # A checking limit a lane's check-limit cannot replace.
        (
            edited(TABLE, 'limit = "10m"', 'limit = { by = "risk-tier", low = "1m" }'),
            "state 'checking'",
        ),
    ],
)
def test_a_refused_table_names_the_state_and_the_rule(text: str, names: str) -> None:
    errors, record = d.check(d.STATE_TABLE, text)
    assert record is None
    assert any(names in error for error in errors), errors


def test_every_slice_rule_broken_is_reported() -> None:
    text = edited(TABLE, 'owner = "ci-adapter"', 'owner = "executor"')
    text = edited(text, 'owner = "merge-adapter"', 'owner = "deployer"')
    text = edited(text, "version = 8", "version = 7")
    errors, _ = d.check(d.STATE_TABLE, text)
    assert len(errors) >= 3, errors


def test_a_bad_policy_is_refused() -> None:
    errors, record = d.check(d.DECISION_POLICY, "version = 1\n[[rules]]\ncause = 'limit'\n")
    assert record is None and errors


# --- the store --------------------------------------------------------------------------------


@pytest.fixture
def conn() -> Iterator[psycopg.Connection[Any]]:
    for db in migrated_database():
        opener = functools.partial(psycopg.connect, psycopg.conninfo.make_conninfo(dbname=db.name))
        with opener(autocommit=True) as c:
            c.execute("INSERT INTO sortyard.installation (doc) VALUES (%s)", [Jsonb(INSTALLATION)])
            for ws in (WS, OTHER):
                doc = {"id": ws, "installation_id": "inst-test", "name": ws, "slug": ws}
                c.execute("INSERT INTO sortyard.workspace (doc) VALUES (%s)", [Jsonb(doc)])
            for pid in ("proj-a", "proj-b"):
                c.execute("INSERT INTO sortyard.project (doc) VALUES (%s)", [Jsonb(project(pid))])
        with opener() as c:
            yield c


@requires_postgres
def test_adopting_twice_gives_two_versions_readable_as_text_and_record(
    conn: psycopg.Connection[Any],
) -> None:
    first, made = d.adopt(conn, WS, d.STATE_TABLE, TABLE, actor=ACTOR, project="proj-a")
    assert made and first.version == 1 and first.scope == "project"
    changed = edited(TABLE, 'limit = "10m"', 'limit = "30m"')
    second, made = d.adopt(
        conn, WS, d.STATE_TABLE, changed, actor=ACTOR, project="proj-a", reason="slow CI"
    )
    assert made and second.version == 2
    both = d.versions(conn, WS, d.STATE_TABLE, "proj-a")
    assert [v.version for v in both] == [2, 1]
    assert both[0].text == changed and both[1].text == TABLE
    assert d.table_of(both[0]).states["checking"].limit.text == "30m"  # type: ignore[union-attr]
    assert both[0].adopted_by == ACTOR and both[0].reason == "slow CI"
    # The same request again adopts nothing; the same text from someone else is an adoption.
    again, made = d.adopt(
        conn, WS, d.STATE_TABLE, changed, actor=ACTOR, project="proj-a", reason="slow CI"
    )
    assert not made and again.version == 2
    other = {"kind": "operator", "id": "op-b"}
    theirs, made = d.adopt(conn, WS, d.STATE_TABLE, changed, actor=other, project="proj-a")
    assert made and theirs.version == 3 and theirs.adopted_by == other
    # Going back is a new version with the earlier text.
    back, made = d.adopt(conn, WS, d.STATE_TABLE, TABLE, actor=ACTOR, project="proj-a")
    assert made and back.version == 4 and back.text == TABLE


@requires_postgres
def test_an_edit_in_place_or_a_removal_is_refused(conn: psycopg.Connection[Any]) -> None:
    d.adopt(conn, WS, d.STATE_TABLE, TABLE, actor=ACTOR)
    conn.commit()
    for statement in (
        'UPDATE sortyard.workflow SET doc = doc || \'{"reason": "x"}\'',
        "DELETE FROM sortyard.workflow",
        "TRUNCATE sortyard.workflow",
    ):
        with pytest.raises(psycopg.errors.FeatureNotSupported):
            conn.execute(statement)
        conn.rollback()
    assert len(d.versions(conn, WS, d.STATE_TABLE)) == 1


@requires_postgres
def test_the_adoption_writes_its_audit_entry_and_event_in_its_transaction(
    conn: psycopg.Connection[Any],
) -> None:
    d.adopt(conn, WS, d.DECISION_POLICY, POLICY, actor=ACTOR, project="proj-b")
    ident = "decision-policy/project/proj-b"
    query = "SELECT count(*) FROM sortyard.{} WHERE doc -> 'object' ->> 'id' = %s"
    for table in ("audit_log", "event"):
        assert conn.execute(query.format(table), (ident,)).fetchone() == (1,)
    conn.rollback()  # all of it, or none
    assert d.versions(conn, WS, d.DECISION_POLICY, "proj-b") == []
    for table in ("audit_log", "event"):
        assert conn.execute(query.format(table), (ident,)).fetchone() == (0,)


@requires_postgres
def test_a_refused_text_leaves_no_row(conn: psycopg.Connection[Any]) -> None:
    bad = edited(TABLE, 'owner = "ci-adapter"', 'owner = "executor"')
    with pytest.raises(d.Refused) as refused:
        d.adopt(conn, WS, d.STATE_TABLE, bad, actor=ACTOR)
    assert any("state 'checking'" in error for error in refused.value.errors)
    assert conn.execute("SELECT count(*) FROM sortyard.workflow").fetchone() == (0,)
    assert conn.execute("SELECT count(*) FROM sortyard.audit_log").fetchone() == (0,)


@requires_postgres
def test_a_project_resolves_project_then_workspace_then_image(
    conn: psycopg.Connection[Any],
) -> None:
    # Nothing adopted: the image's file, byte for byte.
    for kind, text in ((d.STATE_TABLE, TABLE), (d.DECISION_POLICY, POLICY)):
        found = d.resolve(conn, WS, kind, "proj-a")
        assert found.scope == "default" and found.version is None and found.text == text
    workspace = edited(TABLE, 'limit = "10m"', 'limit = "20m"')
    d.adopt(conn, WS, d.STATE_TABLE, workspace, actor=ACTOR)
    project = edited(TABLE, 'limit = "10m"', 'limit = "30m"')
    d.adopt(conn, WS, d.STATE_TABLE, project, actor=ACTOR, project="proj-a")
    assert d.resolve(conn, WS, d.STATE_TABLE, "proj-a").text == project
    assert d.resolve(conn, WS, d.STATE_TABLE, "proj-b").text == workspace
    assert d.resolve(conn, WS, d.STATE_TABLE, "proj-b").scope == "workspace"
    # Another workspace sees none of it.
    assert d.resolve(conn, OTHER, d.STATE_TABLE, None).scope == "default"
    # The policy is resolved on its own.
    assert d.resolve(conn, WS, d.DECISION_POLICY, "proj-a").scope == "default"


@requires_postgres
def test_on_an_autocommit_connection_a_failed_event_leaves_no_version(
    conn: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    conn.commit()
    conn.autocommit = True

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("the ledger refused")

    monkeypatch.setattr(api_store, "append_event", broken)
    with pytest.raises(RuntimeError):
        d.adopt(conn, WS, d.STATE_TABLE, TABLE, actor=ACTOR)
    assert conn.execute("SELECT count(*) FROM sortyard.workflow").fetchone() == (0,)
    assert conn.execute("SELECT count(*) FROM sortyard.audit_log").fetchone() == (0,)
