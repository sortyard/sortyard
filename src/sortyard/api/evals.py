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

from sortyard import models
from sortyard.api import store
from sortyard.api.handlers import (
    Reply,
    Request,
    closed,
    found,
    handles,
    listing,
    materialise,
    object_body,
)
from sortyard.api.store import conflict, not_found, unprocessable
from sortyard.services.eval_runner import CHECKS

_TABLE = "eval"


def _checked(body: object) -> None:
    """A deterministic eval must name a check the runner ships (the schema requires one)."""
    if not isinstance(body, dict) or body.get("method") != "deterministic":
        return
    check = body.get("check")
    if isinstance(check, str) and check and check not in CHECKS:
        raise unprocessable(
            f"check {check!r} is not one the Eval Runner ships: {sorted(CHECKS)}", "unknown_check"
        )


def _create(req: Request) -> Reply:
    body = object_body(req)
    _checked(body)
    return Reply(201, materialise(req, models.Eval, _TABLE))


@handles("createEval")
def create_eval(req: Request) -> Reply:
    body = object_body(req)
    if store.get_definition(req.conn, _TABLE, req.workspace_id, str(body.get("id"))):
        raise conflict(f"eval {body.get('id')!r} exists; propose a new version", "exists")
    return _create(req)


@handles("proposeEvalVersion")
def propose_eval_version(req: Request) -> Reply:
    body = object_body(req)
    eid = req.params["eval_id"]
    if body.get("id") != eid:
        raise unprocessable("the version's id must be the eval in the path")
    found(store.get_definition(req.conn, _TABLE, req.workspace_id, eid), "eval", eid)
    version = body.get("version")
    if isinstance(version, str) and store.get_definition(
        req.conn, _TABLE, req.workspace_id, eid, version
    ):
        raise conflict(f"eval {eid}@{version} exists; versions are immutable", "exists")
    return _create(req)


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


@handles("createEvalRun")
def create_eval_run(req: Request) -> Reply:
    body = object_body(req)
    closed(body, {"subject_ref"}, ("subject_ref",))
    store.check_id(body["subject_ref"], "subject_ref is not a valid id")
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
    return listing(req, "eval_run", filters, order="recorded_at, id")


@handles("getEvalRun")
def get_eval_run(req: Request) -> Reply:
    rid = req.params["eval_run_id"]
    return Reply(
        200, found(store.get(req.conn, "eval_run", req.workspace_id, rid), "eval run", rid)
    )
