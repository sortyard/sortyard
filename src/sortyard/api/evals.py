"""Evals and their runs through the API (§3.8; sy-eval-runner-v2, roadmap component 16).

An eval is a versioned definition (spec/eval.schema.json) on sortyard.eval: createEval writes
its first version and refuses an id that exists (409); proposeEvalVersion writes another and
refuses an id and version that exist (409) or an unknown id (404). A deterministic eval names
the check the runner runs (`check`), and a check the runner does not ship is refused (422).
Each version's write has its AuditLog entry and ledger Event in the same transaction.

createEvalRun holds a request in sortyard.eval_request and answers 202 with the request's
ledger Event, whose object is the run to be (`eval_run`, its id). The run itself, an
sortyard.eval_run row and an eval-verdict Event, is recorded by the Eval Runner
(`sortyard.services.eval_runner.run_once`), never here: until then getEvalRun is 404.
"""

from __future__ import annotations

from psycopg.errors import UniqueViolation

from sortyard import models
from sortyard.api import store
from sortyard.api.auth import Principal
from sortyard.api.handlers import (
    Reply,
    Request,
    closed,
    found,
    handles,
    in_policy_scope,
    in_project_scope,
    listing,
    materialise,
    object_body,
)
from sortyard.api.store import Conn, conflict, not_found, unprocessable
from sortyard.services.eval_runner import CHECK_SUBJECTS, CHECKS

_TABLE = "eval"


def _checked(body: object) -> None:
    """A deterministic eval must name a check the runner ships (the schema requires one), on
    the subject that check reads its subject_ref as."""
    if not isinstance(body, dict) or body.get("method") != "deterministic":
        return
    check = body.get("check")
    if not isinstance(check, str) or not check:
        return  # the schema refuses it
    if check not in CHECKS:
        raise unprocessable(
            f"check {check!r} is not one the Eval Runner ships: {sorted(CHECKS)}", "unknown_check"
        )
    if body.get("subject") != CHECK_SUBJECTS[check]:
        raise unprocessable(
            f"check {check!r} reads subject {CHECK_SUBJECTS[check]!r}, not {body.get('subject')!r}",
            "check_subject",
        )


def _locked(conn: Conn, eid: str) -> None:
    """Serialise every version write of one eval id, from its existence checks to its insert:
    a transaction-scoped advisory lock. The (id, version) key is global, so the lock is too."""
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", [f"eval:{eid}"])


def _authorized(req: Request) -> None:
    """Authorize the definition write before anything is looked up: an eval is workspace-wide
    (it names no project), so a project-confined token may not write one. Run first, so such a
    caller is refused 403 whatever ids or versions exist, here or in another workspace."""
    in_policy_scope(req.principal, object_body(req))


def _create(req: Request, eid: str) -> Reply:
    body = object_body(req)
    _checked(body)
    version = body.get("version")
    if isinstance(version, str) and store.get_definition(
        req.conn, _TABLE, req.workspace_id, eid, version
    ):
        raise conflict(f"eval {eid}@{version} exists; versions are immutable", "exists")
    try:
        doc = materialise(req, models.Eval, _TABLE)
    except UniqueViolation:
        # The (id, version) key is global: a pair another workspace holds is refused by the
        # insert's uniqueness, only ever after this caller is authorized to write evals here.
        raise conflict(f"eval {eid}@{version} exists; versions are immutable", "exists") from None
    return Reply(201, doc)


@handles("createEval")
def create_eval(req: Request) -> Reply:
    _authorized(req)
    body = object_body(req)
    eid = str(body.get("id"))
    _locked(req.conn, eid)
    if store.get_definition(req.conn, _TABLE, req.workspace_id, eid):
        raise conflict(f"eval {eid!r} exists; propose a new version", "exists")
    return _create(req, eid)


@handles("proposeEvalVersion")
def propose_eval_version(req: Request) -> Reply:
    _authorized(req)
    body = object_body(req)
    eid = req.params["eval_id"]
    if body.get("id") != eid:
        raise unprocessable("the version's id must be the eval in the path")
    _locked(req.conn, eid)
    found(store.get_definition(req.conn, _TABLE, req.workspace_id, eid), "eval", eid)
    return _create(req, eid)


@handles("listEvals")
def list_evals(req: Request) -> Reply:
    return listing(req, _TABLE, {}, latest_definitions=True)


@handles("getEval")
def get_eval(req: Request) -> Reply:
    eid = req.params["eval_id"]
    return Reply(
        200, found(store.get_definition(req.conn, _TABLE, req.workspace_id, eid), "eval", eid)
    )


@handles("listEvalVersions")
def list_eval_versions(req: Request) -> Reply:
    eid = req.params["eval_id"]
    if store.get_definition(req.conn, _TABLE, req.workspace_id, eid) is None:
        raise not_found("eval", eid)
    return listing(req, _TABLE, {"id": eid}, order="recorded_at, version")


@handles("getEvalVersion")
def get_eval_version(req: Request) -> Reply:
    eid, version = req.params["eval_id"], req.params["version"]
    doc = store.get_definition(req.conn, _TABLE, req.workspace_id, eid, version)
    return Reply(200, found(doc, "eval version", f"{eid}@{version}"))


def _subject_in_scope(conn: Conn, principal: Principal, workspace_id: str, subject: str) -> None:
    """A run's subject is an item (the only subject a shipped check reads): a project-confined
    caller requests and reads runs only of its own project's items, as getItemTimeline serves
    their Events. A subject naming no item is no project's, so out of such a caller's reach."""
    if principal.project_id is None:
        return
    row = conn.execute(
        "SELECT project_id FROM sortyard.item WHERE workspace_id = %s AND id = %s",
        [workspace_id, subject],
    ).fetchone()
    in_project_scope(principal, None if row is None else row[0])


#: For a project-confined caller, the runs whose subject is an item of its project.
_PROJECT_RUNS = (
    "subject_ref IN (SELECT id FROM sortyard.item WHERE workspace_id = %s AND project_id = %s)"
)


@handles("createEvalRun")
def create_eval_run(req: Request) -> Reply:
    body = object_body(req)
    closed(body, {"subject_ref"}, ("subject_ref",))
    store.check_id(body["subject_ref"], "subject_ref is not a valid id")
    _subject_in_scope(req.conn, req.principal, req.workspace_id, body["subject_ref"])
    eid = req.params["eval_id"]
    current = found(store.get_definition(req.conn, _TABLE, req.workspace_id, eid), "eval", eid)
    run_id = store.new_id("er")
    req.conn.execute(
        "INSERT INTO sortyard.eval_request (workspace_id, id, eval_id, eval_version, subject_ref)"
        " VALUES (%s, %s, %s, %s, %s)",
        [req.workspace_id, run_id, eid, current["version"], body["subject_ref"]],
    )
    event = store.record(
        req.conn,
        req.workspace_id,
        req.actor,
        "eval_run",
        run_id,
        action="create",
        transition="requested",
        before=None,
        after=None,
        facts={
            "run_id": run_id,
            "eval": {"id": eid, "version": current["version"]},
            "subject_ref": body["subject_ref"],
        },
    )
    return Reply(202, event)


@handles("listEvalRuns")
def list_eval_runs(req: Request) -> Reply:
    verdict = req.query.get("verdict")
    if verdict is not None and verdict not in ("pass", "fail", "absent"):
        raise store.bad_request(f"unknown verdict {verdict!r}")
    filters = {"subject_ref": req.query.get("subject_ref"), "verdict": verdict}
    project = req.principal.project_id
    extra = None if project is None else (_PROJECT_RUNS, [req.workspace_id, project])
    return listing(req, "eval_run", filters, order="recorded_at, id", extra=extra)


@handles("getEvalRun")
def get_eval_run(req: Request) -> Reply:
    rid = req.params["eval_run_id"]
    run = found(store.get(req.conn, "eval_run", req.workspace_id, rid), "eval run", rid)
    _subject_in_scope(req.conn, req.principal, req.workspace_id, str(run.get("subject_ref")))
    return Reply(200, run)
