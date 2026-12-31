"""Acceptance: SQL migrations create the §3 object tables and the append-only event ledger.

The static half needs nothing. The database half runs the chart's own migration script
(charts/sortyard/migrations/migrate.sh, the command of the migration Job) against a brand-new
empty Postgres database, then round-trips every §3 example through its generated model and its
table. See tests/pg.py for how a database is provided.
"""

from __future__ import annotations

import copy
import json
import pathlib
import re
import shutil
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from sortyard import models
from tests.pg import MIGRATIONS, Database, fresh_database, migrated_database, requires_postgres

ROOT = pathlib.Path(__file__).resolve().parent.parent
SPEC = ROOT / "spec"
# Embedded value objects with no identity: stored inside their owner's document, no table.
EMBEDDED = {"resource-envelope"}
# Streams that only ever grow: UPDATE, DELETE and TRUNCATE are refused.
APPEND_ONLY = {"event", "decision_log", "audit_log"}
# Rows other rows point at, so they go in first.
FIRST = ["installation", "workspace"]
# Tables that hold no §3 object: the API's tokens, the workflow kernel's projection (items,
# runs and links, typed columns written by the item workflow; migration 0003), and what the
# lane runtime keeps (specs, lane slots, capability-gap items, probe results; migration 0004),
# the backlog of entries not yet admitted (migration 0006), saved console views and their
# version history (migration 0007), the provider configuration per
# stage (migration 0009), subscription sign-in flows and credential status (migration 0012),
# which stored credentials are out of capacity (migration 0014), each failed check run's
# read (migration 0016), and principals, their memberships, acting identities, invites and
# sessions (migration 0017), and browser sign-ins and first-owner claims (migration 0018),
# and a queued item's amended input
# versions (migration 0022), what each item's trace is built from (migration 0027), and the
# pull request a withdrawn item left open, closed with the reason (migration 0028), and model
# credentials, their settings per stage and item, and run bindings (migration 0029), and each
# credential slot's write revision and value pointer, and the values written (migration
# 0032), and why the feeder is not admitting a backlog entry (migration 0035),
# and the operator drain (migration 0036; taken out, its table kept for the release before:
# AGENTS.md, Known gaps), and held eval run requests (migration 0042),
# and the cancelled check runs the CI adapter re-ran (migration 0043), and the parts of an
# item the kernel's meter has counted (migration 0044), and the notification outbox
# (migration 0045), and the connector registry's connections (migration 0047), and budgets
# (migration 0050), and requests for a console view (migration 0051).
INFRASTRUCTURE = {
    "api_token",
    "item",
    "item_run",
    "item_link",
    "item_spec",
    "item_pin",
    "item_input",
    "item_slot",
    "capability_gap",
    "capability_gap_item",
    "probe_result",
    "backlog_entry",
    "console_view",
    "console_view_version",
    "console_view_request",
    "provider_config",
    "sign_in_flow",
    "credential_slot",
    "credential_value",
    "credential_status",
    "credential_capacity",
    "check_run_read",
    "check_run_duration",
    "check_rerun",
    "flake_registry",
    "principal",
    "workspace_member",
    "acting_identity",
    "identity_token",
    "workspace_invite",
    "principal_session",
    "browser_sign_in",
    "owner_claim",
    "job_log",
    "job_log_line",
    "job_log_cursor",
    "trace_job",
    "trace_sent",
    "trace_part_sent",
    "metric_part_counted",
    "withdrawn_pull",
    "review_comment",
    "model_credential",
    "credential_setting",
    "run_binding",
    "backlog_admit_refusal",
    "drain",
    "eval_request",
    "notify_outbox",
    "connection",
    "budget",
    "notify_binding",
    "notify_preference",
    "notification",
    "notify_delivery",
    "notify_delivery_attempt",
}


def schema(kind: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((SPEC / f"{kind}.schema.json").read_text())
    return data


def table(kind: str) -> str:
    return kind.replace("-", "_")


def migration_files() -> list[pathlib.Path]:
    return sorted(MIGRATIONS.glob("*.sql"))


def created_tables() -> set[str]:
    """The tables the migrations leave: those created and not dropped again."""
    sql = "\n".join(p.read_text() for p in migration_files())
    dropped = re.findall(r"^\s*DROP TABLE sortyard\.(\w+);", sql, re.M)
    return set(re.findall(r"CREATE TABLE sortyard\.(\w+)", sql)) - set(dropped)


def ordered_examples() -> list[tuple[str, dict[str, Any]]]:
    kinds = FIRST + sorted(set(models.MODELS) - set(FIRST) - EMBEDDED)
    return [(kind, example) for kind in kinds for example in schema(kind)["examples"]]


# --- static -------------------------------------------------------------------------------


def test_migrations_are_ordered_sql_files() -> None:
    names = [p.name for p in migration_files()]
    assert names, "no migrations"
    assert all(re.fullmatch(r"\d{4}_[a-z0-9_]+\.sql", n) for n in names), names
    assert len({n[:4] for n in names}) == len(names), "duplicate migration number"


def test_migrations_do_not_manage_their_own_transactions() -> None:
    # migrate.sh applies each file in one transaction together with its bookkeeping row.
    for p in migration_files():
        assert not re.search(r"^\s*(BEGIN|COMMIT|ROLLBACK)\s*;", p.read_text(), re.I | re.M), p


def test_every_section_3_object_has_a_table() -> None:
    expected = {table(kind) for kind in models.MODELS if kind not in EMBEDDED}
    assert created_tables() == expected | INFRASTRUCTURE


def test_generated_columns_name_real_schema_properties() -> None:
    """Indexed columns are projections of the document (doc->>'x'), never a second copy that
    could drift; each one must name a property the schema actually has."""
    sql = "\n".join(p.read_text() for p in migration_files())
    blocks = re.findall(r"CREATE TABLE sortyard\.(\w+) \((.*?)\n\);", sql, re.S)
    assert blocks
    kinds = {table(k): k for k in models.MODELS}
    for name, body in blocks:
        if name in INFRASTRUCTURE or name not in created_tables():
            continue
        props = set(models.MODELS[kinds[name]].json_fields())
        for key in re.findall(r"GENERATED ALWAYS AS \(doc ->> '(\w+)'\)", body):
            assert key in props, f"{name}: {key}"


# --- database -----------------------------------------------------------------------------


@pytest.fixture
def empty_db() -> Iterator[Database]:
    yield from fresh_database()


@pytest.fixture
def migrated_db() -> Iterator[Database]:
    """A fresh database of its own, migrated and holding no rows."""
    yield from migrated_database()


@pytest.fixture
def db(migrated_db: Database) -> Database:
    """A fresh migrated database seeded with the installation and workspace that every
    workspace-scoped row points at, so each test stands alone in any order."""
    seed(migrated_db)
    return migrated_db


def insert(db: Database, kind: str, doc: dict[str, Any]) -> dict[str, Any]:
    """Store a document; return it as the database now holds it."""
    if kind == "event":
        # The ledger, not the writer, assigns an event's position.
        unpositioned = {k: v for k, v in doc.items() if k != "seq"}
        seq = db.value(
            "SELECT sortyard.append_event(:'doc'::jsonb)", {"doc": json.dumps(unpositioned)}
        )
        return {**unpositioned, "seq": int(seq)}
    db.run(
        f"INSERT INTO sortyard.{table(kind)} (doc) VALUES (:'doc'::jsonb)", {"doc": json.dumps(doc)}
    )
    return doc


def seed(db: Database) -> None:
    """Insert the prerequisite rows (the §3 installation and workspace examples)."""
    for kind in FIRST:
        for example in schema(kind)["examples"]:
            insert(db, kind, models.MODELS[kind].from_dict(copy.deepcopy(example)).to_dict())


@requires_postgres
def test_clean_install_on_an_empty_database(empty_db: Database) -> None:
    proc = empty_db.migrate()
    assert proc.returncode == 0, proc.stderr
    applied = empty_db.value(
        "SELECT string_agg(version, ',' ORDER BY version) FROM sortyard.schema_migration"
    )
    assert applied.split(",") == [p.stem for p in migration_files()]
    tables = empty_db.value(
        "SELECT string_agg(table_name, ',') FROM information_schema.tables "
        "WHERE table_schema = 'sortyard' AND table_type = 'BASE TABLE'"
    )
    assert set(tables.split(",")) == created_tables() | {"schema_migration"}


# The next three start from a copy of a database the script already migrated (tests/pg.py):
# the state the second run of the migration Job meets.


@requires_postgres
def test_migrating_twice_is_a_no_op(migrated_db: Database) -> None:
    again = migrated_db.migrate()
    assert again.returncode == 0, again.stderr
    assert "already applied" in again.stdout
    assert migrated_db.value("SELECT count(*) FROM sortyard.schema_migration") == str(
        len(migration_files())
    )


@requires_postgres
def test_an_applied_migration_that_changed_is_refused(
    migrated_db: Database, tmp_path: pathlib.Path
) -> None:
    edited = tmp_path / "migrations"
    shutil.copytree(MIGRATIONS, edited)
    first = sorted(edited.glob("*.sql"))[0]
    first.write_text(first.read_text() + "\n-- edited after release\n")
    proc = migrated_db.migrate(edited)
    assert proc.returncode != 0
    assert "changed after it was applied" in proc.stderr


@requires_postgres
def test_a_failing_migration_leaves_no_trace(migrated_db: Database, tmp_path: pathlib.Path) -> None:
    broken = tmp_path / "migrations"
    shutil.copytree(MIGRATIONS, broken)
    (broken / "9999_broken.sql").write_text(
        "CREATE TABLE sortyard.half_done (x int);\nSELECT 1/0;\n"
    )
    proc = migrated_db.migrate(broken)
    assert proc.returncode != 0
    assert migrated_db.value("SELECT to_regclass('sortyard.half_done') IS NULL") == "t"
    assert (
        migrated_db.value(
            "SELECT count(*) FROM sortyard.schema_migration WHERE version = '9999_broken'"
        )
        == "0"
    )


@requires_postgres
def test_the_pending_migrations_land_together_or_not_at_all(
    migrated_db: Database, tmp_path: pathlib.Path
) -> None:
    """Every pending migration runs in one transaction: when a later one fails, an earlier one
    of the same run is not left applied (0033 alone, before the 0034 that makes it safe for the
    release before, is never the schema)."""
    pending = tmp_path / "pending: migrations"  # DIR may hold any path: a space, a colon
    shutil.copytree(MIGRATIONS, pending)
    (pending / "9998_first.sql").write_text("CREATE TABLE sortyard.first_of_two (x int);\n")
    (pending / "9999_second.sql").write_text("SELECT 1/0;\n")
    proc = migrated_db.migrate(pending)
    assert proc.returncode != 0
    assert migrated_db.value("SELECT to_regclass('sortyard.first_of_two') IS NULL") == "t"
    assert (
        migrated_db.value(
            "SELECT count(*) FROM sortyard.schema_migration WHERE version LIKE '999%'"
        )
        == "0"
    )
    (pending / "9999_second.sql").write_text("SELECT 1;\n")
    proc = migrated_db.migrate(pending)
    assert proc.returncode == 0, proc.stderr
    assert "applying 9998_first" in proc.stdout and "applying 9999_second" in proc.stdout
    assert migrated_db.value("SELECT to_regclass('sortyard.first_of_two') IS NOT NULL") == "t"


@requires_postgres
def test_every_section_3_example_round_trips_through_postgres(migrated_db: Database) -> None:
    # One session for every example (a psql process per statement was most of the time).
    with psycopg.connect(dbname=migrated_db.name, autocommit=True) as conn:
        # Unseeded: this test inserts the prerequisites itself, in dependency order.
        assert conn.execute("SELECT count(*) FROM sortyard.workspace").fetchone() == (0,)
        for kind, example in ordered_examples():
            model = models.MODELS[kind]
            expected = model.from_dict(copy.deepcopy(example)).to_dict()
            if kind == "event":  # the ledger, not the writer, assigns an event's position
                expected = {k: v for k, v in expected.items() if k != "seq"}
                (seq,) = conn.execute(
                    "SELECT sortyard.append_event(%s)", [Jsonb(expected)]
                ).fetchone() or (None,)
                expected = {**expected, "seq": int(seq)}
            else:
                conn.execute(
                    f"INSERT INTO sortyard.{table(kind)} (doc) VALUES (%s)", [Jsonb(expected)]
                )
            (stored,) = conn.execute(
                f"SELECT doc FROM sortyard.{table(kind)} WHERE id = %s", [example["id"]]
            ).fetchone() or (None,)
            assert model.from_dict(stored).to_dict() == expected, kind
            assert {k: v for k, v in expected.items() if k != "seq"} == {
                k: v for k, v in example.items() if k != "seq"
            }, kind


@requires_postgres
def test_rows_are_scoped_to_an_existing_workspace(db: Database) -> None:
    task = copy.deepcopy(schema("task")["examples"][0])
    task.update(id="task-orphan", workspace_id="ws-nowhere")
    err = db.error(
        "INSERT INTO sortyard.task (doc) VALUES (:'doc'::jsonb)", {"doc": json.dumps(task)}
    )
    assert "foreign key" in err


@requires_postgres
def test_documents_without_an_id_are_refused(db: Database) -> None:
    err = db.error('INSERT INTO sortyard.task (doc) VALUES (\'{"workspace_id": "ws-noncelogic"}\')')
    assert "null value" in err


@requires_postgres
def test_definition_versions_are_immutable(db: Database) -> None:
    policy = copy.deepcopy(schema("policy")["examples"][0])
    policy["id"] = "pol-immutable"
    insert(db, "policy", policy)
    err = db.error(
        "UPDATE sortyard.policy SET doc = doc || '{\"name\": \"x\"}' WHERE id = 'pol-immutable'"
    )
    assert "immutable" in err
    # A change is a new version, not an edit.
    insert(db, "policy", {**policy, "version": "1.0.1"})
    assert db.value("SELECT count(*) FROM sortyard.policy WHERE id = 'pol-immutable'") == "2"
    err = db.error(
        "INSERT INTO sortyard.policy (doc) VALUES (:'doc'::jsonb)", {"doc": json.dumps(policy)}
    )
    assert "duplicate key" in err


@requires_postgres
def test_state_objects_are_updated_in_place(db: Database) -> None:
    task = copy.deepcopy(schema("task")["examples"][0])
    task["id"] = "task-mutable"
    insert(db, "task", task)
    db.run(
        "UPDATE sortyard.task SET doc = jsonb_set(doc, '{state}', '\"claimed\"') "
        "WHERE id = 'task-mutable'"
    )
    assert db.value("SELECT state FROM sortyard.task WHERE id = 'task-mutable'") == "claimed"


# --- the event ledger ---------------------------------------------------------------------


def event(event_id: str, object_id: str = "task-ledger", name: str = "claim") -> dict[str, Any]:
    doc: dict[str, Any] = copy.deepcopy(schema("event")["examples"][0])
    del doc["seq"]
    doc.update(id=event_id, object={"kind": "task", "id": object_id})
    doc["transition"] = {"name": name, "from": None, "to": "claimed"}
    return doc


def append(db: Database, doc: dict[str, Any]) -> int:
    return int(db.value("SELECT sortyard.append_event(:'doc'::jsonb)", {"doc": json.dumps(doc)}))


@requires_postgres
def test_the_ledger_assigns_monotonic_positions(db: Database) -> None:
    first = append(db, event("evt-mono-1"))
    second = append(db, event("evt-mono-2"))
    assert second > first
    stored = db.json("SELECT doc FROM sortyard.event WHERE id = 'evt-mono-2'")
    assert stored["seq"] == second
    assert models.Event.from_dict(stored).seq == second


@requires_postgres
def test_append_is_idempotent(db: Database) -> None:
    seq = append(db, event("evt-idem"))
    assert append(db, event("evt-idem")) == seq
    assert db.value("SELECT count(*) FROM sortyard.event WHERE id = 'evt-idem'") == "1"


@requires_postgres
def test_reusing_an_event_id_for_different_content_is_refused(db: Database) -> None:
    append(db, event("evt-reuse"))
    err = db.error(
        "SELECT sortyard.append_event(:'doc'::jsonb)",
        {"doc": json.dumps(event("evt-reuse", name="release"))},
    )
    assert "different content" in err


@requires_postgres
def test_writers_do_not_choose_ledger_positions(db: Database) -> None:
    err = db.error(
        "SELECT sortyard.append_event(:'doc'::jsonb)",
        {"doc": json.dumps({**event("evt-seq"), "seq": 1})},
    )
    assert "assigns seq" in err


@requires_postgres
@pytest.mark.parametrize("name", sorted(APPEND_ONLY))
def test_streams_are_append_only(db: Database, name: str) -> None:
    for statement in (
        f"UPDATE sortyard.{name} SET doc = doc",
        f"DELETE FROM sortyard.{name}",
        f"TRUNCATE sortyard.{name}",
    ):
        assert "append-only" in db.error(statement), statement


@requires_postgres
def test_0007_applies_on_top_of_0006_and_view_history_only_grows(
    empty_db: Database, tmp_path: pathlib.Path
) -> None:
    upto = tmp_path / "migrations"
    upto.mkdir()
    shutil.copy(MIGRATIONS / "migrate.sh", upto)
    for p in migration_files():
        if p.name < "0007":
            shutil.copy(p, upto)
    first = empty_db.migrate(upto)
    assert first.returncode == 0, first.stderr
    assert empty_db.value("SELECT to_regclass('sortyard.console_view') IS NULL") == "t"
    shutil.copy(MIGRATIONS / "0007_console_views.sql", upto)
    second = empty_db.migrate(upto)
    assert second.returncode == 0, second.stderr
    assert "applying 0007_console_views" in second.stdout
    seed(empty_db)
    spec = json.dumps({"route": "/board", "a2ui": [], "bindings": []})
    empty_db.run(
        "INSERT INTO sortyard.console_view (workspace_id, id, title, route, spec, version,"
        " created_by) VALUES ('ws-noncelogic', 'board', 'Board', '/board', :'spec'::jsonb, 1,"
        " '{}');"
        "INSERT INTO sortyard.console_view_version (workspace_id, view_id, version, title, route,"
        " spec, written_by) VALUES ('ws-noncelogic', 'board', 1, 'Board', '/board',"
        " :'spec'::jsonb, '{}')",
        {"spec": spec},
    )
    for statement in (
        "DELETE FROM sortyard.console_view_version",
        "UPDATE sortyard.console_view_version SET title = 'x'",
        "TRUNCATE sortyard.console_view_version",
    ):
        assert "append-only" in empty_db.error(statement), statement
    assert empty_db.value("SELECT count(*) FROM sortyard.console_view_version") == "1"
    # A view's route column is its spec's route.
    assert (
        "check" in empty_db.error("UPDATE sortyard.console_view SET route = '/elsewhere'").lower()
    )
    # A spec with no route, or a JSON null one, is refused too (not let through as NULL).
    for missing in ("spec - 'route'", "jsonb_set(spec, '{route}', 'null')"):
        refused = empty_db.error(f"UPDATE sortyard.console_view SET spec = {missing}")
        assert "check" in refused.lower(), missing
        refused = empty_db.error(
            "INSERT INTO sortyard.console_view_version (workspace_id, view_id, version, title,"
            f" route, spec, written_by) SELECT workspace_id, id, 2, title, route, {missing}, '{{}}'"
            " FROM sortyard.console_view"
        )
        assert "check" in refused.lower(), missing


@requires_postgres
def test_object_history_is_the_ordered_ledger_of_one_object(db: Database) -> None:
    for i, name in enumerate(["create", "claim", "start"]):
        append(db, event(f"evt-hist-{i}", object_id="task-hist", name=name))
    append(db, event("evt-other", object_id="task-other"))
    history = db.json("SELECT json_agg(h) FROM sortyard.object_history('task', 'task-hist') AS h")
    assert [h["transition"]["name"] for h in history] == ["create", "claim", "start"]
    assert [h["seq"] for h in history] == sorted(h["seq"] for h in history)
    for h in history:
        models.Event.from_dict(h)


@requires_postgres
def test_0038_keeps_an_operator_token_written_before_0033(
    empty_db: Database, tmp_path: pathlib.Path
) -> None:
    """0038 re-adds `operator_token_names_a_human` NOT VALID: a database holding an operator
    row the release before 0033 wrote (no on_behalf_of, not break-glass) migrates with exit 0,
    the row is not rewritten (the session cutover, SY-DEC-028 build entry 8, refuses it at
    authentication instead); a new row like it is refused."""
    from sortyard.api import auth

    upto = tmp_path / "migrations"
    upto.mkdir()
    shutil.copy(MIGRATIONS / "migrate.sh", upto)
    for p in migration_files():
        if p.name < "0038":
            shutil.copy(p, upto)
    first = empty_db.migrate(upto)
    assert first.returncode == 0, first.stderr
    seed(empty_db)
    workspace = schema("workspace")["examples"][0]["id"]
    principal = {"kind": "operator", "id": "op-legacy"}
    binding = {
        "id": "rb-legacy",
        "workspace_id": workspace,
        "principal": principal,
        "role": "operator",
        "scope": {"kind": "workspace"},
    }
    token = auth.TOKEN_PREFIX + "legacy-operator-token"
    # The release before 0033's INSERT: neither on_behalf_of nor break_glass.
    old_row = (
        "INSERT INTO sortyard.api_token (id, token_sha256, workspace_id, role_binding_id,"
        " principal, role, capabilities, expires_at) VALUES (%s, %s, %s, 'rb-legacy', %s,"
        " 'operator', '{}', now() + interval '1 hour')"
    )
    with psycopg.connect(dbname=empty_db.name, autocommit=True) as conn:
        conn.execute("INSERT INTO sortyard.role_binding (doc) VALUES (%s)", [Jsonb(binding)])
        conn.execute(old_row, ["tok-legacy", auth.hash_token(token), workspace, Jsonb(principal)])
        before = conn.execute(
            "SELECT to_jsonb(t) FROM sortyard.api_token AS t WHERE id = 'tok-legacy'"
        ).fetchone()

    shutil.copy(MIGRATIONS / "0038_operator_token_names_a_human_again.sql", upto)
    second = empty_db.migrate(upto)
    assert second.returncode == 0, second.stderr
    assert "applying 0038_operator_token_names_a_human_again" in second.stdout

    with psycopg.connect(dbname=empty_db.name, autocommit=True) as conn:
        after = conn.execute(
            "SELECT to_jsonb(t) FROM sortyard.api_token AS t WHERE id = 'tok-legacy'"
        ).fetchone()
        assert after == before  # not rewritten
        # Spared by the migration, but refused since the session cutover (SY-DEC-028 build
        # entry 8): a human token that is not break-glass and names no one authenticates as no one.
        assert auth.authenticate(conn, token) is None
        # Every new row holds the rule again.
        with pytest.raises(psycopg.errors.CheckViolation, match="operator_token_names_a_human"):
            conn.execute(
                old_row,
                ["tok-new", auth.hash_token(token + "-new"), workspace, Jsonb(principal)],
            )
        assert conn.execute(
            "SELECT count(*) FROM sortyard.api_token WHERE id = 'tok-new'"
        ).fetchone() == (0,)


@requires_postgres
def test_0039_widens_the_workflow_kind_check_to_flake_signatures(
    empty_db: Database, tmp_path: pathlib.Path
) -> None:
    """0039 (sy-concierge-routine-stops): a database before it refuses a workflow row of kind
    flake-signatures; after it, it accepts one, and every state-table, decision-policy and
    dependency-set row stored before still passes the check."""
    upto = tmp_path / "migrations"
    upto.mkdir()
    shutil.copy(MIGRATIONS / "migrate.sh", upto)
    for p in migration_files():
        if p.name < "0039":
            shutil.copy(p, upto)
    first = empty_db.migrate(upto)
    assert first.returncode == 0, first.stderr
    seed(empty_db)
    example = schema("workflow")["examples"][0]
    workspace = example["workspace_id"]

    def row(kind: str, version: int = 1) -> dict[str, Any]:
        doc = {k: v for k, v in example.items() if k != "project_id"}
        return {**doc, "kind": kind, "id": f"{kind}/workspace/{workspace}", "version": str(version)}

    with psycopg.connect(dbname=empty_db.name, autocommit=True) as conn:
        for kind in ("state-table", "decision-policy", "dependency-set"):
            conn.execute("INSERT INTO sortyard.workflow (doc) VALUES (%s)", [Jsonb(row(kind))])
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "INSERT INTO sortyard.workflow (doc) VALUES (%s)", [Jsonb(row("flake-signatures"))]
            )

    shutil.copy(MIGRATIONS / "0039_flake_signatures.sql", upto)
    second = empty_db.migrate(upto)
    assert second.returncode == 0, second.stderr
    assert "applying 0039_flake_signatures" in second.stdout

    with psycopg.connect(dbname=empty_db.name, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO sortyard.workflow (doc) VALUES (%s)", [Jsonb(row("flake-signatures"))]
        )
        # The constraint was added validated: every row before passes it, checked again here.
        conn.execute("ALTER TABLE sortyard.workflow VALIDATE CONSTRAINT workflow_registry_document")
        kinds = conn.execute(
            "SELECT doc ->> 'kind' FROM sortyard.workflow ORDER BY doc ->> 'kind'"
        ).fetchall()
        assert [k for (k,) in kinds] == [
            "decision-policy",
            "dependency-set",
            "flake-signatures",
            "state-table",
        ]
        for kind in ("state-table", "decision-policy", "dependency-set", "flake-signatures"):
            conn.execute(
                "INSERT INTO sortyard.workflow (doc) VALUES (%s)", [Jsonb(row(kind, version=2))]
            )
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("INSERT INTO sortyard.workflow (doc) VALUES (%s)", [Jsonb(row("other"))])


@requires_postgres
def test_0040_widens_the_registry_check_to_the_environment(
    empty_db: Database, tmp_path: pathlib.Path
) -> None:
    """CASE 6 (sy-environments-per-job-class): on a database migrated through 0039, 0040 applies,
    and the widened `workflow_registry_document` CHECK accepts an `environment` row and still
    refuses an otherwise identical row of an unknown kind, with its id and version checks kept."""
    upto = tmp_path / "migrations"
    upto.mkdir()
    shutil.copy(MIGRATIONS / "migrate.sh", upto)
    for p in migration_files():
        if p.name < "0040":
            shutil.copy(p, upto)
    first = empty_db.migrate(upto)
    assert first.returncode == 0, first.stderr
    seed(empty_db)
    workspace = schema("workspace")["examples"][0]["id"]

    def row(kind: str, version: str = "1", ident: str | None = None) -> dict[str, Any]:
        return {
            "id": ident or f"{kind}/workspace/{workspace}",
            "workspace_id": workspace,
            "version": version,
            "source": "db",
            "kind": kind,
            "name": "item",
            "text": "toolchain = []\n",
            "record": {"toolchain": []},
            "adopted_by": {"kind": "operator", "id": "op-1"},
        }

    insert = "INSERT INTO sortyard.workflow (doc) VALUES (%s)"
    with (
        psycopg.connect(dbname=empty_db.name, autocommit=True) as conn,
        pytest.raises(psycopg.errors.CheckViolation),  # before 0040: not a kind yet
    ):
        conn.execute(insert, [Jsonb(row("environment"))])

    shutil.copy(MIGRATIONS / "0040_environments.sql", upto)
    second = empty_db.migrate(upto)
    assert second.returncode == 0, second.stderr
    assert "applying 0040_environments" in second.stdout

    with psycopg.connect(dbname=empty_db.name, autocommit=True) as conn:
        conn.execute(insert, [Jsonb(row("environment"))])
        for refused in (
            row("toolbox", ident=f"toolbox/workspace/{workspace}"),  # an unknown kind
            row("environment", version="0", ident=f"environment/workspace/{workspace}x"),
            row("environment", version="2", ident=f"environment/project/{workspace}"),
        ):
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(insert, [Jsonb(refused)])


#: The kinds the registry check took before 0041.
BEFORE_0041 = (
    "state-table",
    "decision-policy",
    "dependency-set",
    "flake-signatures",
    "environment",
)


def _registry_doc(workspace: str, kind: str, project: str | None = None) -> dict[str, Any]:
    """A definition-registry row's document (migration 0020's shape) of `kind`."""
    ident = f"{kind}/project/{project}" if project else f"{kind}/workspace/{workspace}"
    return {
        "id": ident,
        "workspace_id": workspace,
        "version": "1",
        "source": "db",
        "kind": kind,
        "name": "item",
        **({"project_id": project} if project else {}),
        "text": "version = 1\n",
        "record": {},
        "adopted_by": {"kind": "operator", "id": "op-1"},
    }


@requires_postgres
def test_0041_lets_a_layer_stack_be_stored(empty_db: Database, tmp_path: pathlib.Path) -> None:
    """CASE 8. 0041 applied after the latest migration before it lets a sortyard.workflow row of
    kind layer-stack be inserted, still refuses an unknown kind, and leaves the rows of the
    five kinds before it valid."""
    upto = tmp_path / "migrations"
    upto.mkdir()
    shutil.copy(MIGRATIONS / "migrate.sh", upto)
    for p in migration_files():
        if p.name < "0041":
            shutil.copy(p, upto)
    first = empty_db.migrate(upto)
    assert first.returncode == 0, first.stderr
    seed(empty_db)
    workspace = schema("workspace")["examples"][0]["id"]
    insert_row = "INSERT INTO sortyard.workflow (doc) VALUES (%s)"
    with psycopg.connect(dbname=empty_db.name, autocommit=True) as conn:
        for kind in BEFORE_0041:
            conn.execute(insert_row, [Jsonb(_registry_doc(workspace, kind))])
        with pytest.raises(psycopg.errors.CheckViolation):  # before 0041: not yet a kind
            conn.execute(insert_row, [Jsonb(_registry_doc(workspace, "layer-stack"))])

    shutil.copy(MIGRATIONS / "0041_layer_stacks.sql", upto)
    second = empty_db.migrate(upto)
    assert second.returncode == 0, second.stderr
    assert "applying 0041_layer_stacks" in second.stdout

    with psycopg.connect(dbname=empty_db.name, autocommit=True) as conn:
        conn.execute(insert_row, [Jsonb(_registry_doc(workspace, "layer-stack"))])
        conn.execute(insert_row, [Jsonb(_registry_doc(workspace, "layer-stack", "proj-a"))])
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(insert_row, [Jsonb(_registry_doc(workspace, "agent-memory"))])
        # The constraint holds on every row already there (it was added, not NOT VALID).
        kinds = conn.execute(
            "SELECT doc ->> 'kind' FROM sortyard.workflow ORDER BY doc ->> 'kind', id"
        ).fetchall()
        assert [k for (k,) in kinds] == [
            "decision-policy",
            "dependency-set",
            "environment",
            "flake-signatures",
            "layer-stack",
            "layer-stack",
            "state-table",
        ]
        valid = conn.execute(
            "SELECT convalidated FROM pg_constraint WHERE conname = 'workflow_registry_document'"
        ).fetchone()
        assert valid == (True,)


@requires_postgres
def test_0042_adds_eval_request_after_the_latest(
    empty_db: Database, tmp_path: pathlib.Path
) -> None:
    """sy-eval-runner-v2: 0042 is the migration after the latest before it, and on a database
    migrated through 0041 it adds sortyard.eval_request, which holds a request only for an
    eval version that exists."""
    names = [p.name for p in migration_files()]
    at = names.index("0042_eval_requests.sql")
    assert names[at - 1].startswith("0041_")
    upto = tmp_path / "migrations"
    upto.mkdir()
    shutil.copy(MIGRATIONS / "migrate.sh", upto)
    for p in migration_files():
        if p.name < "0042":
            shutil.copy(p, upto)
    first = empty_db.migrate(upto)
    assert first.returncode == 0, first.stderr
    seed(empty_db)
    with psycopg.connect(dbname=empty_db.name, autocommit=True) as conn:
        (before,) = conn.execute("SELECT to_regclass('sortyard.eval_request')").fetchone()  # type: ignore[misc]
    assert before is None

    shutil.copy(MIGRATIONS / "0042_eval_requests.sql", upto)
    second = empty_db.migrate(upto)
    assert second.returncode == 0, second.stderr
    assert "applying 0042_eval_requests" in second.stdout

    evaluation = schema("eval")["examples"][0]
    insert(empty_db, "eval", models.Eval.from_dict(copy.deepcopy(evaluation)).to_dict())
    held = (
        "INSERT INTO sortyard.eval_request (workspace_id, id, eval_id, eval_version, subject_ref)"
        " VALUES (%s, %s, %s, %s, %s)"
    )
    with psycopg.connect(dbname=empty_db.name, autocommit=True) as conn:
        conn.execute(
            held,
            [evaluation["workspace_id"], "er-1", evaluation["id"], evaluation["version"], "it-1"],
        )
        with pytest.raises(psycopg.errors.ForeignKeyViolation):  # no such eval version
            conn.execute(
                held, [evaluation["workspace_id"], "er-2", evaluation["id"], "9.9.9", "it-1"]
            )


@requires_postgres
def test_0047_the_connection_migration_applies_and_reverses(
    empty_db: Database, tmp_path: pathlib.Path
) -> None:
    """sy-connector-registry CASE 7: 0047 follows 0046, adds sortyard.connection (a connection
    is the workspace's or one project's, never both), and the reverse its header names takes it
    out again, so a later migrate applies it anew."""
    names = [p.name for p in migration_files()]
    at = names.index("0047_connection.sql")
    assert names[at - 1].startswith("0046_")
    upto = tmp_path / "migrations"
    upto.mkdir()
    shutil.copy(MIGRATIONS / "migrate.sh", upto)
    for p in migration_files():
        if p.name < "0047":
            shutil.copy(p, upto)
    first = empty_db.migrate(upto)
    assert first.returncode == 0, first.stderr
    seed(empty_db)
    exists = "SELECT to_regclass('sortyard.connection') IS NOT NULL"
    assert empty_db.value(exists) == "f"

    shutil.copy(MIGRATIONS / "0047_connection.sql", upto)
    second = empty_db.migrate(upto)
    assert second.returncode == 0, second.stderr
    assert "applying 0047_connection" in second.stdout
    assert empty_db.value(exists) == "t"
    workspace = schema("workspace")["examples"][0]["id"]
    row = (
        "INSERT INTO sortyard.connection (workspace_id, id, direction, connector, owner, scope,"
        " project_id, settings, secrets, revision, updated_by)"
        " VALUES (%s, %s, 'out', 'fake', %s, %s, %s, '{}', '[]', 1, %s)"
    )
    actor = '{"kind": "operator", "id": "op-1"}'
    with psycopg.connect(dbname=empty_db.name, autocommit=True) as conn:
        conn.execute(row, [workspace, "c-ws", actor, "workspace", None, actor])
        conn.execute(row, [workspace, "c-proj", actor, "project", "proj-a", actor])
        with pytest.raises(psycopg.errors.CheckViolation):  # workspace scope names no project
            conn.execute(row, [workspace, "c-both", actor, "workspace", "proj-a", actor])
        with pytest.raises(psycopg.errors.CheckViolation):  # project scope names its project
            conn.execute(row, [workspace, "c-none", actor, "project", None, actor])
        text = (MIGRATIONS / "0047_connection.sql").read_text()
        reverse = [
            line.removeprefix("--").strip()
            for line in text.splitlines()
            if line.startswith("--   ")
        ]
        assert reverse, "the migration names how it reverses"
        for statement in reverse:
            conn.execute(statement)
    assert empty_db.value(exists) == "f"
    again = empty_db.migrate(upto)
    assert again.returncode == 0, again.stderr
    assert "applying 0047_connection" in again.stdout
    assert empty_db.value(exists) == "t"


@requires_postgres
def test_0050_the_budget_migration_applies_and_reverses(
    empty_db: Database, tmp_path: pathlib.Path
) -> None:
    """sy-budget-api-v2 CASE 7: 0050 follows 0049, adds sortyard.budget (a limit in money or in
    tokens, never both; period month only), and the reverse its header names takes it out again,
    so a later migrate applies it anew."""
    names = [p.name for p in migration_files()]
    at = names.index("0050_budget.sql")
    assert names[at - 1].startswith("0049_")
    upto = tmp_path / "migrations"
    upto.mkdir()
    shutil.copy(MIGRATIONS / "migrate.sh", upto)
    for p in migration_files():
        if p.name < "0050":
            shutil.copy(p, upto)
    first = empty_db.migrate(upto)
    assert first.returncode == 0, first.stderr
    seed(empty_db)
    exists = "SELECT to_regclass('sortyard.budget') IS NOT NULL"
    assert empty_db.value(exists) == "f"

    shutil.copy(MIGRATIONS / "0050_budget.sql", upto)
    second = empty_db.migrate(upto)
    assert second.returncode == 0, second.stderr
    assert "applying 0050_budget" in second.stdout
    assert empty_db.value(exists) == "t"
    workspace = schema("workspace")["examples"][0]["id"]
    row = (
        "INSERT INTO sortyard.budget (workspace_id, id, scope, scope_id, period, limit_amount,"
        " limit_currency, limit_tokens, limit_revision, updated_by)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 1, %s)"
    )
    actor = '{"kind": "operator", "id": "op-1"}'
    with psycopg.connect(dbname=empty_db.name, autocommit=True) as conn:
        conn.execute(row, [workspace, "b-money", "workspace", workspace, "month", 100, "USD",
                           None, actor])  # fmt: skip
        conn.execute(row, [workspace, "b-tokens", "project", "proj-a", "month", None, None,
                           2_000_000, actor])  # fmt: skip
        for bad in (
            ["b-both", "workspace", workspace, "month", 1, "USD", 5, actor],
            ["b-none", "workspace", workspace, "month", None, None, None, actor],
            ["b-zero", "workspace", workspace, "month", None, None, 0, actor],
            ["b-week", "workspace", workspace, "week", None, None, 5, actor],
            ["b-ai", "acting_identity", "ai-1", "month", None, None, 5, actor],
        ):
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(row, [workspace, *bad])
        text = (MIGRATIONS / "0050_budget.sql").read_text()
        reverse = [
            line.removeprefix("--").strip()
            for line in text.splitlines()
            if line.startswith("--   ")
        ]
        assert reverse, "the migration names how it reverses"
        for statement in reverse:
            conn.execute(statement)
    assert empty_db.value(exists) == "f"
    again = empty_db.migrate(upto)
    assert again.returncode == 0, again.stderr
    assert "applying 0050_budget" in again.stdout
    assert empty_db.value(exists) == "t"
