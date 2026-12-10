"""Acceptance (SY-DEC-028 (4).2, build entry 7, sy-standing-start-authorization): standing start
authorization and run-binding enforcement.

Proves, on a fresh migrated Postgres (tests/pg.py):

- an unattended dispatch of a system-admitted item binds the run to the covering authorization's
  principal, and the dispatched run is written enforced and carries the authorization id;
- without a covering authorization a system-admitted item **waits** (held at the scheduler gate),
  it is not dispatched on widened rights;
- an identity cannot create an authorization broader than its own rights (narrowing-only
  intersection), and an owner or admin cannot name another principal;
- personal credentials are covered only with ``allow_personal_credentials``;
- an automatic transition of an enforced run carries the authorization and is **held** when the
  bound identity is revoked or its rights narrow, and when the authorization is revoked;
- a machine action with no run binding is refused (and a pre-run or bootstrap one is not);
- **the legacy boundary**: a legacy/grandfathered unbound run (``enforced = false``) is not
  halted — the proof that merging enforcement does not stop the world.

This whole file fails on origin/main (no `sortyard.standing_start`, no migration 0034, no
scheduler start gate, no run-binding enforcement) and passes on the branch.
"""

from __future__ import annotations

import datetime as dt
import functools
from typing import Any

import psycopg
import pytest

from sortyard import credential_precedence as cp
from sortyard import principals as p
from sortyard import standing_start as ss
from sortyard.api import store
from sortyard.api.store import Conn
from sortyard.kernel.scheduler import Scheduler
from sortyard.principals import Member
from tests.pg import requires_postgres
from tests.test_credential_precedence import WS, join, put
from tests.test_credential_precedence import conn as _cp_conn

NOW = dt.datetime(2026, 12, 10, 12, 0, tzinfo=dt.UTC)
SYSTEM = {"kind": "system", "id": "system"}

# Reuse the credential-precedence fixture (a fresh migrated database with the workspace and
# installation seeded, and `_DB` set for `put`'s FakeSecrets) under this module's own name.
conn = pytest.fixture(_cp_conn.__wrapped__)  # type: ignore[attr-defined]


# --- helpers -------------------------------------------------------------------------------


def _admit(
    conn: psycopg.Connection[Any],
    item: str,
    *,
    by: Member | None,
    project: str = "proj-a",
    lane: str | None = None,
) -> None:
    """Admit an item: by a person (``by``) or, with ``by`` None, by the workspace's system
    principal (a pre-run machine action). ``lane`` writes an item_spec for the cover rule and
    the scheduler."""
    conn.execute(
        "INSERT INTO sortyard.item (workspace_id, id, project_id, title, risk_tier)"
        " VALUES (%s, %s, %s, 't', 'medium')",
        [WS, item, project],
    )
    actor = SYSTEM if by is None else {"kind": "operator", "id": by.principal_id}
    store.audit(conn, WS, actor, "create", "item", item, None, {"id": item})
    if lane is not None:
        conn.execute(
            "INSERT INTO sortyard.item_spec (workspace_id, item_id, lane, repository, base, needs,"
            " spec) VALUES (%s, %s, %s, 'o/r', 'main', '[]'::jsonb, '{}'::jsonb)",
            [WS, item, lane],
        )


def _identity(conn: psycopg.Connection[Any], actor: Member, *rights: str) -> str:
    made = p.create_identity(conn, actor, "agent", f"twin-{len(rights)}-{rights[:1]}", rights)
    return made.id


def _dispatch(
    conn: psycopg.Connection[Any], item: str, *, stage: str = "build", dispatch: int = 1
) -> cp.Run | None:
    return ss.dispatch_binding(conn, workspace_id=WS, item_id=item, stage=stage, dispatch=dispatch)


def _run_row(conn: psycopg.Connection[Any], run_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT principal_id, acting_identity_id, authorization_id, enforced, allow_personal,"
        " bound_by FROM sortyard.run_binding WHERE id = %s",
        [run_id],
    ).fetchone()
    assert row is not None, f"no run {run_id}"
    keys = (
        "principal_id",
        "acting_identity_id",
        "authorization_id",
        "enforced",
        "allow_personal",
        "bound_by",
    )
    return dict(zip(keys, row, strict=True))


class refused:
    """Expect the block to be refused with ``reason`` (the ApiError reason_code)."""

    def __init__(self, reason: str) -> None:
        self.reason = reason

    def __enter__(self) -> None:
        return None

    def __exit__(self, kind: Any, error: Any, tb: Any) -> bool:
        from sortyard.api.store import ApiError

        assert isinstance(error, ApiError), f"expected a refusal {self.reason!r}, got {error!r}"
        assert error.reason_code == self.reason, (error.reason_code, error.detail)
        return True


# --- create: narrowing-only, never names another ------------------------------------------


@requires_postgres
def test_an_identity_cannot_create_a_broader_authorization_than_its_rights(
    conn: psycopg.Connection[Any],
) -> None:
    """The effective rights are the narrowing intersection principal ∩ creating identity ∩ named
    identity: a creating identity that holds only `view` and `stage.start` yields an
    authorization with no `credential.shared.write`, whatever the owner principal holds."""
    owner = join(conn, "olivia", "owner")
    # The creating identity itself needs `standing.manage` to request one; what it delegates is
    # narrowed to the rights it carries (here: no `credential.shared.write`).
    narrow = _identity(conn, owner, p.STANDING_MANAGE, p.VIEW, p.START_STAGE)
    auth = ss.create_authorization(
        conn, owner, p.get_identity(conn, WS, narrow), covers={"lane": "walwarden"}
    )
    assert auth.rights == frozenset({p.STANDING_MANAGE, p.VIEW, p.START_STAGE})
    assert p.SHARED_CREDENTIAL_WRITE not in auth.rights  # never wider than the creating identity
    # The named identity narrows again: naming an even narrower identity drops `stage.start` too.
    viewer_only = _identity(conn, owner, p.VIEW)
    auth2 = ss.create_authorization(conn, owner, None, named_identity_id=viewer_only)
    assert auth2.rights == frozenset({p.VIEW})
    # The result is never wider than what the owner could act with directly.
    assert auth.rights <= p.effective_rights(owner, None)


@requires_postgres
def test_owner_or_admin_cannot_name_another_principal(conn: psycopg.Connection[Any]) -> None:
    """An owner or admin requests a standing authorization for their own principal only; a named
    identity must be one of the creator's own (never another principal's)."""
    owner = join(conn, "olivia", "owner")
    bob = join(conn, "bob", "member")
    bobs = _identity(conn, bob, p.START_STAGE)
    with refused("names_another"):
        ss.create_authorization(conn, owner, None, named_identity_id=bobs)
    # The authorization it does create names the owner, as creator and as principal.
    auth = ss.create_authorization(conn, owner, None)
    assert auth.created_by == auth.principal_id == owner.principal_id


@requires_postgres
def test_a_member_may_not_request_a_standing_authorization(conn: psycopg.Connection[Any]) -> None:
    """Only an owner or admin holds `standing.manage` (SY-DEC-028 (2).4)."""
    member = join(conn, "mandy", "member")
    with refused("role"):
        ss.create_authorization(conn, member, None)


# --- the scheduler gate: dispatch binds; without one the item waits -------------------------


@requires_postgres
def test_unattended_dispatch_binds_to_the_authorization_principal(
    conn: psycopg.Connection[Any],
) -> None:
    owner = join(conn, "olivia", "owner")
    twin = _identity(conn, owner, p.START_STAGE, p.VIEW)
    auth = ss.create_authorization(
        conn, owner, None, named_identity_id=twin, covers={"lane": "walwarden"}
    )
    _admit(conn, "it-1", by=None, lane="walwarden")
    run = _dispatch(conn, "it-1")
    assert run is not None
    row = _run_row(conn, run.id)
    assert row["principal_id"] == owner.principal_id
    assert row["acting_identity_id"] == twin
    assert row["authorization_id"] == auth.id
    assert row["enforced"] is True  # new work is enforced
    # The system principal never becomes the run's principal.
    assert row["principal_id"] != "system"


@requires_postgres
def test_without_an_authorization_the_item_waits_held_not_widened(
    conn: psycopg.Connection[Any],
) -> None:
    """A system-admitted item no authorization covers is held: no run is bound, and the
    scheduler gate refuses to dispatch it (it never widens)."""
    join(conn, "olivia", "owner")
    _admit(conn, "it-nostanding", by=None, lane="walwarden")
    assert _dispatch(conn, "it-nostanding") is None
    assert ss.held_for_start(conn, WS, "it-nostanding", "build", 1) is True
    assert ss.may_dispatch(conn, WS, "it-nostanding") is False
    # No run was bound: the item was not dispatched on widened rights.
    run_id = cp.run_id_of(WS, "it-nostanding", "build", 1)
    assert cp.get_run(conn, run_id) is None


@requires_postgres
def test_a_lane_authorization_does_not_cover_another_lane(conn: psycopg.Connection[Any]) -> None:
    owner = join(conn, "olivia", "owner")
    ss.create_authorization(conn, owner, None, covers={"lane": "walwarden"})
    _admit(conn, "it-other", by=None, lane="rove")
    assert ss.may_dispatch(conn, WS, "it-other") is False  # a narrower rule does not widen
    _admit(conn, "it-wal", by=None, lane="walwarden")
    assert ss.may_dispatch(conn, WS, "it-wal") is True


@requires_postgres
def test_a_person_admitted_item_dispatches_without_a_standing_authorization(
    conn: psycopg.Connection[Any],
) -> None:
    """A human start needs no standing authorization: an item a person admitted may dispatch."""
    owner = join(conn, "olivia", "owner")
    _admit(conn, "it-human", by=owner, lane="walwarden")
    assert ss.may_dispatch(conn, WS, "it-human") is True


@requires_postgres
def test_the_scheduler_start_gate_holds_a_system_item(conn: psycopg.Connection[Any]) -> None:
    """The gate wired into the Scheduler: with it on, a system-admitted item with no covering
    authorization is not granted a slot; with it off (the legacy boundary) it is."""
    import dataclasses

    from tests.worker_harness import LANE

    join(conn, "olivia", "owner")
    _admit(conn, "it-sched", by=None, lane="walwarden")
    connect = functools.partial(psycopg.connect, dbname=conn.info.dbname, autocommit=True)
    lane = dataclasses.replace(LANE, slots=2)
    call: dict[str, Any] = {"tenant": WS, "item": "it-sched", "state": "queued", "dispatch": 1}

    def gate(c: Conn, tenant: str, item: str) -> bool:
        return ss.may_dispatch(c, tenant, item)

    gated = Scheduler(connect, {"walwarden": lane}, start_gate=gate)
    assert gated(call) is None  # held
    with connect() as c:
        assert (
            c.execute("SELECT 1 FROM sortyard.item_slot WHERE item_id = 'it-sched'").fetchone()
            is None
        )
    # Off (default): the legacy boundary — it dispatches as before.
    ungated = Scheduler(connect, {"walwarden": lane})
    assert ungated(call) == {"outcome": "dispatched", "detail": {}}


# --- personal credentials only with allow_personal_credentials ------------------------------


@requires_postgres
def test_personal_credentials_covered_only_with_the_flag(conn: psycopg.Connection[Any]) -> None:
    owner = join(conn, "olivia", "owner")
    _admit(conn, "it-nopersonal", by=None, lane="walwarden")
    _admit(conn, "it-personal", by=None, lane="walwarden")
    plain = ss.create_authorization(conn, owner, None, covers={"lane": "walwarden"})
    assert plain.allow_personal_credentials is False
    run = _dispatch(conn, "it-nopersonal")
    assert run is not None and _run_row(conn, run.id)["allow_personal"] is False
    ss.revoke_authorization(conn, owner, None, plain.id)
    opted = ss.create_authorization(
        conn, owner, None, covers={"lane": "walwarden"}, allow_personal_credentials=True
    )
    assert opted.allow_personal_credentials is True
    run2 = _dispatch(conn, "it-personal")
    assert run2 is not None and _run_row(conn, run2.id)["allow_personal"] is True


@requires_postgres
def test_resolution_withholds_a_personal_credential_without_consent(
    conn: psycopg.Connection[Any],
) -> None:
    """A dispatched run that carries no personal-credential consent resolves to the workspace
    credential (never a personal one), and a personal pin on it stops the stage with
    `pin_unauthorized`: it does not fall through."""
    owner = join(conn, "olivia", "owner")
    put(conn, owner, scope="workspace", provider="claude", kind="subscription", name="team")
    personal, _ = put(conn, owner, scope="personal", provider="claude", kind="subscription",
                      name="mine")  # fmt: skip
    ss.create_authorization(conn, owner, None, covers={})  # allow_personal_credentials False
    _admit(conn, "it-withhold", by=None, lane="walwarden")
    run = _dispatch(conn, "it-withhold")
    assert run is not None
    got = cp.resolve_run(conn, run.id)
    assert got.step == "workspace"  # not the personal step, though a personal credential exists
    # A personal pin stops the stage; no fall through to the workspace credential.
    cp.put_setting(conn, WS, "item", "it-withhold", cp.Setting(credential_pin=personal.id),
                   actor=SYSTEM)  # fmt: skip
    stopped = cp.resolve_run(conn, run.id)
    assert (stopped.reason, stopped.step) == ("pin_unauthorized", "item_pin")


# --- enforcement: held on revocation / narrowing --------------------------------------------


@requires_postgres
def test_an_enforced_transition_is_held_when_the_identity_is_revoked(
    conn: psycopg.Connection[Any],
) -> None:
    """An automatic transition of an enforced run re-reads its binding and is held when the
    bound acting identity is revoked. The hold is audited; the run is not rebound."""
    owner = join(conn, "olivia", "owner")
    twin = _identity(conn, owner, p.START_STAGE, p.VIEW)
    ss.create_authorization(conn, owner, None, named_identity_id=twin, covers={"lane": "walwarden"})
    _admit(conn, "it-held", by=None, lane="walwarden")
    run = _dispatch(conn, "it-held")
    assert run is not None
    ss.check_transition(conn, run.id)  # still fine
    p.revoke_identity(conn, owner, twin)
    with pytest.raises(ss.Held) as held:
        ss.check_transition(conn, run.id)
    assert held.value.reason == "identity_revoked"
    audited = conn.execute(
        "SELECT 1 FROM sortyard.audit_log WHERE action = 'hold' AND doc ->> 'run_id' = %s",
        [run.id],
    ).fetchone()
    assert audited is not None  # the hold is audited; the system never rebinds


@requires_postgres
def test_an_enforced_transition_is_held_when_rights_narrow(conn: psycopg.Connection[Any]) -> None:
    """The principal's later loss of a right narrows every identity at once: an owner demoted to
    viewer no longer holds `stage.start`, so the enforced run is held before its next transition."""
    owner = join(conn, "olivia", "owner")
    other = join(conn, "oscar", "owner")  # keep a last owner so olivia can be demoted
    twin = _identity(conn, owner, p.START_STAGE)
    ss.create_authorization(conn, owner, None, named_identity_id=twin, covers={})
    _admit(conn, "it-narrow", by=None, lane="walwarden")
    run = _dispatch(conn, "it-narrow")
    assert run is not None
    p.change_role(conn, other, None, owner.principal_id, p.VIEWER)
    with pytest.raises(ss.Held) as held:
        ss.check_transition(conn, run.id)
    assert held.value.reason == "rights_narrowed"


@requires_postgres
def test_an_enforced_transition_is_held_when_the_authorization_is_revoked(
    conn: psycopg.Connection[Any],
) -> None:
    owner = join(conn, "olivia", "owner")
    auth = ss.create_authorization(conn, owner, None, covers={})
    _admit(conn, "it-revauth", by=None, lane="walwarden")
    run = _dispatch(conn, "it-revauth")
    assert run is not None
    ss.revoke_authorization(conn, owner, None, auth.id)
    with pytest.raises(ss.Held) as held:
        ss.check_transition(conn, run.id)
    assert held.value.reason == "authorization_revoked"


@requires_postgres
def test_record_stage_run_holds_an_enforced_run_on_revocation(
    conn: psycopg.Connection[Any],
) -> None:
    """The production run path (`credential_precedence.record_stage_run`) enforces: an automatic
    transition of an enforced run whose identity was revoked raises `Held`, replacing the old
    "resolved, not enforced" stub."""
    owner = join(conn, "olivia", "owner")
    twin = _identity(conn, owner, p.START_STAGE, p.VIEW)
    ss.create_authorization(conn, owner, None, named_identity_id=twin, covers={})
    _admit(conn, "it-path", by=None, lane="walwarden")
    run = _dispatch(conn, "it-path")
    assert run is not None
    p.revoke_identity(conn, owner, twin)
    with pytest.raises(ss.Held):
        cp.record_stage_run(conn, workspace_id=WS, item_id="it-path", stage="build", dispatch=1)


# --- a machine action with no binding is refused --------------------------------------------


@requires_postgres
def test_a_machine_action_with_no_binding_is_refused(conn: psycopg.Connection[Any]) -> None:
    join(conn, "olivia", "owner")
    worker = {"kind": "agent", "id": "sortyard-worker"}
    with refused("no_run_binding"):
        ss.guard_machine_action(conn, actor=worker, run_id=None, enforced=True)
    # A missing (unknown) run binding is likewise refused.
    with refused("no_run_binding"):
        ss.guard_machine_action(conn, actor=worker, run_id="run-missing", enforced=True)


@requires_postgres
def test_a_pre_run_or_bootstrap_machine_action_is_allowed_without_a_binding(
    conn: psycopg.Connection[Any],
) -> None:
    join(conn, "olivia", "owner")
    for actor in (
        {"kind": "agent", "id": "sensor"},
        {"kind": "agent", "id": "grooming"},
        {"kind": "system", "id": "admission"},
        {"kind": "operator", "id": "break_glass"},  # bootstrap/break-glass
    ):
        ss.guard_machine_action(conn, actor=actor, run_id=None, enforced=True)  # no refusal


# --- the legacy boundary: a grandfathered unbound run is NOT halted -------------------------


@requires_postgres
def test_a_legacy_unbound_run_is_not_halted(conn: psycopg.Connection[Any]) -> None:
    """The boundary that keeps merging from halting the world. A run bound the old way
    (``enforced = false``: every run that existed when enforcement started, and every binding
    `record_stage_run` makes without opting in) is grandfathered: `check_transition` lets it
    through, and a machine action on it is allowed. A revoked identity does not halt it."""
    owner = join(conn, "olivia", "owner")
    twin = _identity(conn, owner, p.START_STAGE, p.VIEW)
    # A legacy run: bound by the old path (bind_run), enforced = false by default.
    legacy = cp.bind_run(
        conn,
        workspace_id=WS,
        item_id="it-legacy",
        stage="build",
        principal_id=owner.principal_id,
        acting_identity_id=twin,
        action="start",
    )
    assert _run_row(conn, legacy.id)["enforced"] is False
    p.revoke_identity(conn, owner, twin)
    ss.check_transition(conn, legacy.id)  # NOT halted: no Held raised
    # And a machine action with ``enforced=False`` (pre-enforcement caller) is grandfathered too.
    worker = {"kind": "agent", "id": "sortyard-worker"}
    ss.guard_machine_action(conn, actor=worker, run_id=None, enforced=False)  # no refusal


@requires_postgres
def test_a_legacy_run_record_stage_run_does_not_enforce(conn: psycopg.Connection[Any]) -> None:
    """`record_stage_run` on a legacy (unenforced) run resolves as before, never held, even with
    a revoked identity: the "resolved, not enforced" behaviour is preserved for old work."""
    owner = join(conn, "olivia", "owner")
    put(conn, owner, scope="workspace", provider="claude", kind="subscription", name="team")
    twin = _identity(conn, owner, p.START_STAGE, p.VIEW)
    cp.bind_run(
        conn,
        workspace_id=WS,
        item_id="it-legacy2",
        stage="build",
        principal_id=owner.principal_id,
        acting_identity_id=twin,
        action="start",
        run_id=cp.run_id_of(WS, "it-legacy2", "build", 1),
    )
    p.revoke_identity(conn, owner, twin)
    got = cp.record_stage_run(
        conn, workspace_id=WS, item_id="it-legacy2", stage="build", dispatch=1
    )
    assert got is not None  # resolved, not held
