"""The operator drain's API (sy-operator-drain; the kernel's side is `sortyard.kernel.drain`).

- **startDrain** (`POST /drain`, a reason): from now on the kernel makes no new worker Job in
  the workspace. Jobs already running finish and are collected as usual; items whose next
  stage would dispatch wait in their state, and admitting items is still allowed.
- **getDrain** (`GET /drain`): whether a drain is in force, who started it, when and why, and
  whether the workspace is quiet: no worker Job active and none still being collected, as the
  kernel last looked after the drain started. It names the Jobs that are not done yet.
- **resumeDrain** (`POST /drain/resume`, a reason): ends the drain; each item of the workspace
  is signalled so a held stay asks its owner again at once.

Starting and resuming each take a reason and a role the workspace's decision policy grants
(cause `drain`; the shipped policy grants an operator and an admin), and each writes an audit
entry with who, when and why. A drain ends only on resume: no limit, restart or install ends it.
"""

from __future__ import annotations

import os
from typing import Any

from psycopg.types.json import Jsonb

from sortyard import definitions
from sortyard.api import store
from sortyard.api.handlers import Reply, Request, closed, handles, object_body
from sortyard.api.store import ApiError, Doc, conflict, unprocessable
from sortyard.engine import EngineUnavailable, WorkflowNotFound
from sortyard.kernel import drain
from sortyard.kernel import policy as policies
from sortyard.kernel.item import workflow_id

#: The cause a drain's start and resume are put to the decision policy under, and the answers.
CAUSE, START, RESUME = "drain", "start-drain", "resume-drain"

_READ = (
    "SELECT started_at, started_by, reason, quiet, jobs, checked_at,"
    " checked_at IS NOT NULL AND checked_at >= started_at AS looked"
    " FROM sortyard.drain WHERE workspace_id = %s"
)
_OPEN_ITEMS = (
    "SELECT id FROM sortyard.item WHERE workspace_id = %s AND state_kind <> 'terminal' ORDER BY id"
)


def _reason(req: Request) -> str:
    body = object_body(req)
    closed(body, {"reason"})
    reason = body.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise unprocessable("reason says why: a drain is started and resumed with one", "reason")
    return reason


def _granted(req: Request, answer: str) -> None:
    """Refuse (403, `decision_policy`) a role the workspace's decision policy does not grant
    `answer` for a drain, naming the roles it does."""
    resolved = definitions.resolve(req.conn, req.workspace_id, definitions.DECISION_POLICY, None)
    policy = definitions.policy_of(resolved)
    asked: dict[str, Any] = {
        "state": None,
        "cause": CAUSE,
        "outcome": None,
        "action": None,
        "request": {},
    }
    role = req.principal.role
    if policies.grants(policy, asked, answer, role):
        return
    roles = [r for r in policies.ROLES if policies.grants(policy, asked, answer, r)]
    takes = f"it takes the role {' or '.join(roles)}" if roles else "no role is granted it"
    raise ApiError(
        403,
        "Forbidden",
        f"the decision policy does not grant the role {role} the answer {answer}: {takes}",
        "decision_policy",
        {"answer": answer, "role": role, "roles": roles},
    )


def _read(req: Request) -> Doc:
    row = req.conn.execute(_READ, (req.workspace_id,)).fetchone()
    if row is None:
        return {"drained": False, "quiet": None, "jobs": []}
    started_at, started_by, reason, quiet, jobs, checked_at, looked = row
    return {
        "drained": True,
        "started_at": started_at.isoformat(),
        "started_by": started_by,
        "reason": reason,
        # Quiet only as the kernel looked after the drain started; not looked yet: not quiet.
        "quiet": bool(looked and quiet),
        "checked_at": checked_at.isoformat() if looked and checked_at else None,
        "jobs": list(jobs or []) if looked else [],
    }


def _audit(req: Request, action: str, before: Doc | None, after: Doc | None, why: str) -> None:
    store.audit(
        req.conn, req.workspace_id, req.actor, action, "drain", req.workspace_id, before, after, why
    )


@handles("getDrain")
def get_drain(req: Request) -> Reply:
    return Reply(200, _read(req))


#: The installation turns the drain on (chart `drain.enabled`): until then startDrain is refused.
#: A held stay's history is one a kernel from before the drain cannot replay, and such a kernel
#: does not read `sortyard.drain` (tests/test_drain_rollback.py), so a drain is turned on only
#: once the release an automatic rollback would go back to has it too: a later install than the
#: first one with the drain (estate-gitops#392 review).
ENABLED_ENV = "SORTYARD_DRAIN_ENABLED"


def enabled() -> bool:
    return os.environ.get(ENABLED_ENV, "").strip().lower() == "true"


@handles("startDrain")
def start_drain(req: Request) -> Reply:
    if not enabled():
        raise conflict(
            "the operator drain is not turned on in this installation (chart drain.enabled):"
            " turn it on only once the release a rollback would go back to has the drain too",
            "drain_disabled",
        )
    reason = _reason(req)
    _granted(req, START)
    # Taken exclusively until commit: a Job creation that read no drain (`drain.gate`, shared)
    # has landed before this goes on, and one after it reads the drain.
    req.conn.execute(drain.LOCK, (drain.lock_key(req.workspace_id),))
    before = _read(req)
    if before["drained"]:
        raise conflict(
            f"a drain is in force since {before['started_at']} ({before['reason']}):"
            " resume it first",
            "drained",
        )
    by = {**req.actor, "role": req.principal.role}
    req.conn.execute(
        "INSERT INTO sortyard.drain (workspace_id, started_by, reason) VALUES (%s, %s, %s)",
        (req.workspace_id, Jsonb(by), reason),
    )
    after = _read(req)
    # The drain is created and, on resume, deleted: the audit contract's actions for it.
    _audit(
        req, "create", None, {k: after[k] for k in ("started_at", "started_by", "reason")}, reason
    )
    return Reply(201, after)


@handles("resumeDrain")
def resume_drain(req: Request) -> Reply:
    reason = _reason(req)
    _granted(req, RESUME)
    # Taken exclusively until commit: a Job creation that read no drain (`drain.gate`, shared)
    # has landed before this goes on, and one after it reads the drain.
    req.conn.execute(drain.LOCK, (drain.lock_key(req.workspace_id),))
    before = _read(req)
    if not before["drained"]:
        raise conflict("no drain is in force in the workspace", "not_drained")
    req.conn.execute("DELETE FROM sortyard.drain WHERE workspace_id = %s", (req.workspace_id,))
    kept = {k: before[k] for k in ("started_at", "started_by", "reason")}
    _audit(req, "delete", kept, None, reason)
    items = [str(r[0]) for r in req.conn.execute(_OPEN_ITEMS, (req.workspace_id,)).fetchall()]
    signal_item, workspace = req.signal_item, req.workspace_id

    def wake() -> None:
        # Once the resume is committed, each held stay is told so; one not told (a signal
        # lost, an engine down) asks its owner again within drain.LOOK_AGAIN all the same.
        if signal_item is None:
            return
        for item in items:
            try:
                signal_item(workflow_id(workspace, item), drain.RESUME_SIGNAL, {"kind": "resume"})
            except (WorkflowNotFound, EngineUnavailable, TimeoutError):
                continue
            except Exception:
                continue

    req.after_commit.append(wake)
    reply: dict[str, Any] = {"drained": False, "resumed": kept, "reason": reason}
    return Reply(200, reply)
