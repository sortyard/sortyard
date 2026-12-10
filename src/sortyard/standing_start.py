"""Standing start authorization and run-binding enforcement (SY-DEC-028 (4).2; build entry 7,
sy-standing-start-authorization). Migration 0034.

**Built, not merged.** This module enforces what `sortyard.credential_precedence` only resolved
(its ``resolve_run``/``record_stage_run`` "resolved, not enforced" stub). The moment enforcement
is live, an unbound in-flight or legacy run would be held or refused; so it is gated behind the
automation principal landing (entry shared with 4 and 5) and a live replica proof, and ships
behind the ``enforced`` flag of a run (the legacy boundary below). Nothing here holds or refuses
a run that was queued or in flight when enforcement started.

**Standing start authorization.** A pre-run machine action (a sensor, grooming, the red-main or
error-group observer) may admit an item but never start a stage (SY-DEC-028 (4).2): it records
``admitted_by`` = the workspace's system principal. Such an item is dispatched only (a) under a
**standing start authorization** — the named principal's own consent, created in their own
session, for a workspace rule on which admitted items it covers — or (b) by a person's explicit
start action. Without either the item **waits** (held in the queue), it is never dispatched on
widened rights.

- An authorization **never widens its creator**: its effective ``rights`` are the narrowing
  intersection ``principal ∩ creating identity ∩ named identity`` at creation
  (`_intersect`), frozen on the row and re-checked against the principal's live rights before
  each automatic transition. An owner or admin may request or revoke one (`principals.can`'s
  ``standing.manage`` right) **but never name another principal**: the named principal is always
  the creator (`create_authorization` takes the actor's own principal).
- **Personal credentials** are covered only when ``allow_personal_credentials`` is set (default
  false). A covered run's binding then carries that consent (`run_binding.allow_personal`); a
  personal pin on a covered item whose authorization withholds it stops the stage with
  ``pin_unauthorized``, enforced where the credential resolver reads the binding's consent.

**The scheduler gate** (`dispatch_binding`). An item the scheduler would dispatch unattended
(the system admitted it, no person started it, no run bound yet) is bound only if a covering
authorization is active now; the dispatched run is bound to that authorization's principal,
acting identity and rights, written ``enforced = true`` and ``authorization_id`` set. With no
covering authorization the item is not bound and the scheduler **holds** it (`held_for_start`),
never widening. A person's explicit start binds the run itself (`credential_precedence.bind_run`
with a binding action), covered here as the already-bound case.

**Run-binding enforcement** (`check_transition`). Before each automatic transition of an
enforced run the effective rights are recomputed now: if the bound acting identity is revoked,
or its effective rights have narrowed below what the stage needs, or the principal is gone or
lost the right, the run is **held** (`Held`) for an authorized restart and the hold is audited;
the system never rebinds it. A standing authorization the run was dispatched under that is
revoked or expired holds the run the same way.

**A machine action with no binding** (`guard_machine_action`) is refused unless it is a pre-run
action or on the bootstrap list (SY-DEC-028 (4).1): it is not recorded with an empty party.

**The legacy boundary** (the open point shared with entries 4 and 5). Enforcement applies only
to runs written ``enforced = true`` — runs created once enforcement is live. Every run that
existed when migration 0034 landed is ``enforced = false`` by the column default, and
`record_stage_run` binds without the flag unless the caller opts in, so a queued, in-flight or
otherwise legacy run with no binding (or a binding whose identity has since been revoked) is
**grandfathered**: `check_transition` and `guard_machine_action` let it through untouched.
Merging this enforcement therefore does not halt the world; new work is bound and enforced,
old work runs to its end. Lifting the boundary (enforcing legacy runs too) is a later,
deliberate step, not a side effect of merging.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from psycopg.types.json import Jsonb

from sortyard import credential_precedence as cp
from sortyard import principals as p
from sortyard.api import store
from sortyard.api.store import Conn
from sortyard.credential_precedence import Binding, Run
from sortyard.principals import ActingIdentity, Member, Resource, can, effective_rights

AUDIT_KIND = "standing_start_authorization"
#: The reserved system principal never becomes a run's principal (SY-DEC-028 (4).2).
SYSTEM_KINDS = ("system", "legacy_operator")
#: The match-rule keys a `covers` object may carry; both AND-ed, each narrowing. A wider rule
#: than lane and project is an open point and is never written.
COVER_KEYS = ("lane", "project_id")
#: Machine actors whose actions may be recorded before any run exists (SY-DEC-028 (4).2): a
#: pre-run action records the system principal, never an empty party.
PRE_RUN_ACTORS = frozenset({"sensor", "grooming", "grooming-agent", "admission", "housekeeping"})
#: The bootstrap list (SY-DEC-028 (4).1): actors whose actions carry no run and are allowed
#: without one (bootstrap and break-glass are operator tokens, named for a human elsewhere).
BOOTSTRAP_ACTORS = frozenset({"bootstrap", "break_glass"})


# --- the model ----------------------------------------------------------------------------


@dataclass(frozen=True)
class StandingAuthorization:
    """A named principal's standing consent to unattended dispatch of the admitted items a rule
    covers (SY-DEC-028 (4).2). ``rights`` is the frozen narrowing intersection; ``covers`` the
    match rule; ``created_by`` is always the same human as ``principal_id``."""

    id: str
    workspace_id: str
    created_by: str
    principal_id: str
    acting_identity_id: str | None
    rights: frozenset[str]
    covers: Mapping[str, Any]
    allow_personal_credentials: bool = False
    expires_at: dt.datetime | None = None
    revoked_at: dt.datetime | None = None

    def active(self, now: dt.datetime) -> bool:
        return self.revoked_at is None and (self.expires_at is None or self.expires_at > now)

    def body(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "workspace_id": self.workspace_id,
            "created_by": self.created_by,
            "principal_id": self.principal_id,
            "acting_identity_id": self.acting_identity_id,
            "rights": sorted(self.rights),
            "covers": dict(self.covers),
            "allow_personal_credentials": self.allow_personal_credentials,
            "expires_at": p._iso(self.expires_at),
            "revoked_at": p._iso(self.revoked_at),
        }


class Held(Exception):
    """An enforced run held before a transition: its acting identity is revoked or narrowed,
    its principal is gone or lost the right, or its standing authorization is no longer active.
    The run is held for an authorized restart (the hold is audited); the system never rebinds."""

    def __init__(self, run_id: str, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.run_id, self.reason, self.detail = run_id, reason, detail


_COLUMNS = (
    "id, workspace_id, created_by, principal_id, acting_identity_id, rights, covers,"
    " allow_personal_credentials, expires_at, revoked_at"
)


def _row(row: Any) -> StandingAuthorization:
    return StandingAuthorization(
        row[0], row[1], row[2], row[3], row[4], frozenset(row[5]), row[6], row[7], row[8], row[9]
    )


# --- narrowing-only rights -----------------------------------------------------------------


def _intersect(
    member: Member,
    creating: ActingIdentity | None,
    named: ActingIdentity | None,
) -> frozenset[str]:
    """The effective rights a standing authorization carries: ``principal ∩ creating identity ∩
    named identity``. Each factor only narrows (`principals.effective_rights`): a right the
    principal does not hold, or that the creating or named identity does not carry, is dropped.
    The result is never wider than the creator may act with, so an authorization can never
    escalate (the creator cannot name an identity, its own or the principal's, with a right the
    principal lacks: `principals.create_identity` refused that identity at creation)."""
    rights = effective_rights(member, creating)  # principal ∩ creating identity
    if named is not None:
        # The named identity narrows again. It belongs to the same principal, so its own
        # effective rights are principal ∩ named; intersecting keeps only what all three hold.
        rights = rights & effective_rights(member, named)
    return rights


def _identity(conn: Conn, workspace_id: str, identity_id: str | None) -> ActingIdentity | None:
    """The acting identity as stored now, refused if revoked or another principal's is the
    caller's to check: here it is read for its live rights (a revoked one grants nothing)."""
    if identity_id is None:
        return None
    found = p.get_identity(conn, workspace_id, identity_id)
    if found is None:
        raise store.not_found("acting_identity", identity_id)
    return found


# --- create and revoke ---------------------------------------------------------------------


def create_authorization(
    conn: Conn,
    actor: Member,
    identity: ActingIdentity | None,
    *,
    covers: Mapping[str, Any] | None = None,
    named_identity_id: str | None = None,
    allow_personal_credentials: bool = False,
    expires_at: dt.datetime | None = None,
) -> StandingAuthorization:
    """Create a standing start authorization for ``actor``'s own principal (SY-DEC-028 (4).2).
    The owner or admin requests it in their own session (``standing.manage``); it never names
    another principal — the named principal is always the actor. ``named_identity_id`` is one of
    the actor's own acting identities the covered runs act through (its rights narrow the
    authorization); ``covers`` is the match rule (lane and/or project, or empty for every
    admitted item of the workspace). The effective ``rights`` are frozen as the narrowing
    intersection ``principal ∩ creating identity ∩ named identity`` at creation."""
    actor = p._current(conn, actor)
    identity = p._stored_identity(conn, actor, identity)
    # owner_id carries the named principal for the authorization rule: always the actor's own.
    can(
        actor,
        identity,
        p.STANDING_MANAGE,
        Resource("standing_start_authorization", actor.workspace_id, owner_id=actor.principal_id),
    ).require()
    rule = _checked_covers(covers)
    named = _identity(conn, actor.workspace_id, named_identity_id)
    if named is not None and named.principal_id != actor.principal_id:
        raise store.forbidden(
            "a standing start authorization names only the creator's own acting identity",
            "names_another",
        )
    rights = _intersect(actor, identity, named)
    made = StandingAuthorization(
        f"standing-{uuid.uuid4().hex}",
        actor.workspace_id,
        actor.principal_id,
        actor.principal_id,
        named_identity_id,
        rights,
        rule,
        allow_personal_credentials,
        expires_at,
    )
    conn.execute(
        "INSERT INTO sortyard.standing_start_authorization"
        " (id, workspace_id, created_by, principal_id, acting_identity_id, rights, covers,"
        " allow_personal_credentials, expires_at)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        [
            made.id,
            made.workspace_id,
            made.created_by,
            made.principal_id,
            made.acting_identity_id,
            sorted(rights),
            Jsonb(rule),
            allow_personal_credentials,
            expires_at,
        ],
    )
    store.record(
        conn,
        actor.workspace_id,
        p._actor(actor.principal_id),
        AUDIT_KIND,
        made.id,
        action="create",
        transition="standing.authorized",
        before=None,
        after=made.body(),
    )
    return made


def _checked_covers(covers: Mapping[str, Any] | None) -> dict[str, Any]:
    """A match rule narrowed to the keys that exist (lane, project); a wider one is refused.
    An empty rule covers every admitted item of the workspace."""
    if covers is None:
        return {}
    if not isinstance(covers, Mapping):
        raise store.unprocessable("a standing authorization's `covers` is an object")
    unknown = sorted(set(covers) - set(COVER_KEYS))
    if unknown:
        raise store.unprocessable(f"a standing authorization cannot cover by: {', '.join(unknown)}")
    rule = {k: covers[k] for k in COVER_KEYS if k in covers}
    if any(not isinstance(v, str) or not v for v in rule.values()):
        raise store.unprocessable("a standing authorization's `covers` values are non-empty names")
    return rule


def revoke_authorization(
    conn: Conn, actor: Member, identity: ActingIdentity | None, authorization_id: str
) -> StandingAuthorization:
    """Revoke a standing authorization: an owner's or admin's, for their own principal only
    (``standing.manage``, never another principal's). Already-revoked is returned as it is.
    Dispatch stops covering new items at once; a run already bound under it is held before its
    next transition (`check_transition`)."""
    actor = p._current(conn, actor)
    identity = p._stored_identity(conn, actor, identity)
    row = conn.execute(
        f"SELECT {_COLUMNS} FROM sortyard.standing_start_authorization"
        " WHERE workspace_id = %s AND id = %s FOR UPDATE",
        [actor.workspace_id, authorization_id],
    ).fetchone()
    if row is None:
        raise store.not_found("standing_start_authorization", authorization_id)
    found = _row(row)
    can(
        actor,
        identity,
        p.STANDING_MANAGE,
        Resource("standing_start_authorization", actor.workspace_id, owner_id=found.principal_id),
    ).require()
    if found.revoked_at is not None:
        return found
    revoked = conn.execute(
        "UPDATE sortyard.standing_start_authorization SET revoked_at = now()"
        " WHERE id = %s RETURNING revoked_at",
        [authorization_id],
    ).fetchone()
    assert revoked is not None
    after = StandingAuthorization(
        found.id,
        found.workspace_id,
        found.created_by,
        found.principal_id,
        found.acting_identity_id,
        found.rights,
        found.covers,
        found.allow_personal_credentials,
        found.expires_at,
        revoked[0],
    )
    store.record(
        conn,
        actor.workspace_id,
        p._actor(actor.principal_id),
        AUDIT_KIND,
        found.id,
        action="update",
        transition="standing.revoked",
        before=found.body(),
        after=after.body(),
    )
    return after


def get_authorization(conn: Conn, authorization_id: str) -> StandingAuthorization | None:
    row = conn.execute(
        f"SELECT {_COLUMNS} FROM sortyard.standing_start_authorization WHERE id = %s",
        [authorization_id],
    ).fetchone()
    return None if row is None else _row(row)


def authorizations(conn: Conn, workspace_id: str, principal_id: str) -> list[StandingAuthorization]:
    rows = conn.execute(
        f"SELECT {_COLUMNS} FROM sortyard.standing_start_authorization"
        " WHERE workspace_id = %s AND principal_id = %s ORDER BY created_at, id",
        [workspace_id, principal_id],
    ).fetchall()
    return [_row(r) for r in rows]


# --- the scheduler gate --------------------------------------------------------------------


def _item(conn: Conn, workspace_id: str, item_id: str) -> tuple[str | None, str | None]:
    """The item's (lane, project), for the cover-rule match. (None, None) when not admitted."""
    row = conn.execute(
        "SELECT s.lane, i.project_id FROM sortyard.item AS i"
        " LEFT JOIN sortyard.item_spec AS s ON (s.workspace_id, s.item_id) = (i.workspace_id, i.id)"
        " WHERE i.workspace_id = %s AND i.id = %s",
        [workspace_id, item_id],
    ).fetchone()
    return (None, None) if row is None else (row[0], row[1])


def _covers(auth: StandingAuthorization, lane: str | None, project_id: str | None) -> bool:
    """Whether ``auth``'s rule covers an item of ``lane`` and ``project_id``. An empty rule
    covers every item; each key AND-ed, each a narrowing match."""
    rule = auth.covers
    if "lane" in rule and rule["lane"] != lane:
        return False
    return not ("project_id" in rule and rule["project_id"] != project_id)


def covering_authorization(
    conn: Conn, workspace_id: str, item_id: str, *, now: dt.datetime | None = None
) -> StandingAuthorization | None:
    """The active standing authorization that covers an admitted item, or None. Among several
    covering it the most specific rule wins (more matched keys first), then the oldest; the
    selection among several is an open point, settled here as most-specific-then-oldest so the
    choice is deterministic and a narrower consent is preferred. A principal whose live rights
    no longer hold `stage.start` yields no covering authorization (it could not start a stage
    itself), so the item is not dispatched on stale consent."""
    now = now or dt.datetime.now(dt.UTC)
    lane, project_id = _item(conn, workspace_id, item_id)
    rows = conn.execute(
        f"SELECT {_COLUMNS} FROM sortyard.standing_start_authorization"
        " WHERE workspace_id = %s AND revoked_at IS NULL ORDER BY created_at, id",
        [workspace_id],
    ).fetchall()
    covering = [
        auth for auth in map(_row, rows) if auth.active(now) and _covers(auth, lane, project_id)
    ]
    for auth in sorted(covering, key=lambda a: -len(a.covers)):
        member = p.member(conn, workspace_id, auth.principal_id)
        if member is not None and p.START_STAGE in effective_rights(member, None):
            return auth
    return None


def dispatch_binding(
    conn: Conn,
    *,
    workspace_id: str,
    item_id: str,
    stage: str,
    dispatch: int,
    now: dt.datetime | None = None,
) -> Run | None:
    """Bind an unattended dispatch of an admitted item under a covering standing authorization
    (SY-DEC-028 (4).2), or None when none covers it (the scheduler then **holds** the item: it
    is not dispatched). The run is bound to the authorization's principal and acting identity,
    written ``enforced = true`` and carrying the authorization id and its personal-credential
    consent. An item a run is already bound for (a person started it, or an earlier dispatch
    bound it) keeps that binding. The system principal never becomes a run's principal."""
    run_id = cp.run_id_of(workspace_id, item_id, stage, dispatch)
    existing = cp.get_run(conn, run_id)
    if existing is not None:
        return existing
    auth = covering_authorization(conn, workspace_id, item_id, now=now)
    if auth is None:
        return None
    binding = Binding(workspace_id, auth.principal_id, auth.acting_identity_id)
    run = Run(run_id, workspace_id, item_id, stage, binding, "start")
    _insert_enforced(
        conn, run, authorization_id=auth.id, allow_personal=auth.allow_personal_credentials
    )
    return run


def held_for_start(conn: Conn, workspace_id: str, item_id: str, stage: str, dispatch: int) -> bool:
    """Whether a system-admitted item with no human start is **held** (waits) at the scheduler
    gate: no run binds because no covering authorization exists. The scheduler never widens — it
    holds the item until a covering authorization is created or a person starts it."""
    return (
        dispatch_binding(
            conn, workspace_id=workspace_id, item_id=item_id, stage=stage, dispatch=dispatch
        )
        is None
    )


def _admitted_by_system(conn: Conn, workspace_id: str, item_id: str) -> bool:
    """Whether the item was admitted by the workspace's system principal (a pre-run machine
    action: a sensor, grooming, the red-main or error-group observer), not a person. Such an
    item has no human start, so it is dispatched only under a covering standing authorization
    (SY-DEC-028 (4).2). An item a person admitted (an operator token, a session) was started by
    a human and is dispatched as before."""
    actor = cp._admitted_by(conn, workspace_id, item_id)
    return (
        cp._principal(conn, workspace_id, actor) is None
        and isinstance(actor, Mapping)
        and str(actor.get("kind") or "") in SYSTEM_KINDS
    )


def _human_run(conn: Conn, workspace_id: str, item_id: str) -> bool:
    """Whether a person already started a stage of the item (a run bound by a start, fix, retry
    or review-start action, not an unattended dispatch's). A started item is not held."""
    row = conn.execute(
        "SELECT 1 FROM sortyard.run_binding WHERE (workspace_id, item_id) = (%s, %s)"
        " AND authorization_id IS NULL AND bound_by <> 'inherit' LIMIT 1",
        [workspace_id, item_id],
    ).fetchone()
    return row is not None


def may_dispatch(
    conn: Conn, workspace_id: str, item_id: str, *, now: dt.datetime | None = None
) -> bool:
    """The scheduler's standing-start gate (SY-DEC-028 (4).2): whether an admitted item may be
    dispatched unattended. An item a person admitted or started may (a human start). A
    system-admitted item may only under a covering standing authorization; without one it is
    **held** (the scheduler waits, never widens). The gate is opt-in on the scheduler
    (built-not-merged): off, every item dispatches as before (the legacy boundary); on, only a
    covered or human-started item does."""
    if not _admitted_by_system(conn, workspace_id, item_id) or _human_run(
        conn, workspace_id, item_id
    ):
        return True
    return covering_authorization(conn, workspace_id, item_id, now=now) is not None


def _insert_enforced(
    conn: Conn, run: Run, *, authorization_id: str | None, allow_personal: bool
) -> None:
    """Insert a run written ``enforced = true`` (new work, enforced), with its authorization id
    and personal-credential consent. The legacy boundary: only runs written here are enforced."""
    conn.execute(
        "INSERT INTO sortyard.run_binding (id, workspace_id, item_id, stage, principal_id,"
        " acting_identity_id, bound_by, authorization_id, enforced, allow_personal)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, true, %s)",
        [
            run.id,
            run.workspace_id,
            run.item_id,
            run.stage,
            run.binding.principal_id,
            run.binding.acting_identity_id,
            run.bound_by,
            authorization_id,
            allow_personal,
        ],
    )


# --- run-binding enforcement ---------------------------------------------------------------


@dataclass(frozen=True)
class RunState:
    """An enforced run's binding read for a transition, with its enforcement flags."""

    run: Run
    enforced: bool
    authorization_id: str | None
    allow_personal: bool


def run_state(conn: Conn, run_id: str) -> RunState | None:
    run = cp.get_run(conn, run_id)
    if run is None:
        return None
    row = conn.execute(
        "SELECT enforced, authorization_id, coalesce(allow_personal, true)"
        " FROM sortyard.run_binding WHERE id = %s",
        [run_id],
    ).fetchone()
    assert row is not None
    return RunState(run, bool(row[0]), row[1], bool(row[2]))


def check_transition(
    conn: Conn,
    run_id: str,
    *,
    needs: frozenset[str] = frozenset({p.START_STAGE}),
    now: dt.datetime | None = None,
) -> None:
    """Enforce a run's binding before an automatic transition (SY-DEC-028 (3).4, (4).2). The
    effective rights are recomputed now: a run whose bound acting identity is revoked, whose
    effective rights have narrowed below ``needs`` (default `stage.start`), whose principal is
    gone or lost the right, or whose standing authorization is no longer active, is **held**
    (`Held`) and the hold audited; the system never rebinds it.

    **The legacy boundary.** A run not written ``enforced = true`` (every run that existed when
    enforcement started, and every binding `record_stage_run` makes without opting in) is
    grandfathered: it is never held, so merging this enforcement does not halt queued, in-flight
    or legacy runs with no binding under the old rules. ``needs`` is the rights the stage
    requires."""
    state = run_state(conn, run_id)
    if state is None or not state.enforced:  # the legacy boundary: unenforced runs run on
        return
    now = now or dt.datetime.now(dt.UTC)
    binding = state.run.binding
    if state.authorization_id is not None:
        auth = get_authorization(conn, state.authorization_id)
        if auth is None or not auth.active(now):
            _hold(conn, state.run, "authorization_revoked",
                  "the run's standing start authorization is no longer active")  # fmt: skip
    member = p.member(conn, binding.workspace_id, binding.principal_id)
    if member is None:
        _hold(conn, state.run, "principal_gone", "the bound principal is no longer a member")
    assert member is not None
    identity = None
    if binding.acting_identity_id is not None:
        identity = p.get_identity(conn, binding.workspace_id, binding.acting_identity_id)
        if identity is None or identity.revoked_at is not None:
            _hold(conn, state.run, "identity_revoked",
                  "the run's bound acting identity is revoked")  # fmt: skip
    rights = effective_rights(member, identity)
    missing = sorted(needs - rights)
    if missing:
        _hold(
            conn,
            state.run,
            "rights_narrowed",
            f"the run's effective rights narrowed below the stage: missing {', '.join(missing)}",
        )


def _hold(conn: Conn, run: Run, reason: str, detail: str) -> None:
    """Audit the hold (the system never rebinds) and raise `Held`."""
    store.record(
        conn,
        run.workspace_id,
        dict(cp.WORKER),
        "run_binding",
        run.id,
        action="hold",
        transition="run.held",
        before=None,
        after={"run_id": run.id, "stage": run.stage, "reason": reason},
        channel="system",
        **cp.run_parties(run),
    )
    raise Held(run.id, reason, detail)


# --- a machine action with no binding ------------------------------------------------------


def guard_machine_action(
    conn: Conn, *, actor: Mapping[str, Any], run_id: str | None, enforced: bool = True
) -> None:
    """Refuse a machine action whose run has no binding and is neither a pre-run action nor on
    the bootstrap list (SY-DEC-028 (4).1): it is not recorded with an empty party. A machine
    actor is one whose kind is not a human principal's; a pre-run actor (sensor, grooming,
    admission, housekeeping) and a bootstrap or break-glass actor are allowed without a run.

    **The legacy boundary.** With ``enforced`` false (enforcement not yet live for this caller,
    the default for callers that have not opted in), a missing binding is let through: a legacy
    machine action is grandfathered. Only once a caller enforces is the refusal raised."""
    kind = str(actor.get("kind") or "")
    oid = str(actor.get("id") or "")
    if kind in ("operator", "identity", "principal"):
        return  # a human principal's action carries its own party, not a run's
    if run_id is not None and cp.get_run(conn, run_id) is not None:
        return  # bound to a run: its stored binding names the party
    if oid in PRE_RUN_ACTORS or oid in BOOTSTRAP_ACTORS:
        return  # a pre-run or bootstrap action records the system principal or a named human
    if not enforced:
        return  # the legacy boundary: a pre-enforcement machine action is grandfathered
    raise store.forbidden(
        f"a machine action by {actor!r} has no run binding and is not a pre-run or bootstrap"
        " action: it cannot be recorded with an empty party",
        "no_run_binding",
    )
