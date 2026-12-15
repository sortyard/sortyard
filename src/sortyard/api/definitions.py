"""The definition registry's API (SY-DEC-040 first slice entry 2, sy-definitions-registry-api).

A workspace or a project reads, checks and adopts its item state table (`state-table`) and its
decision policy (`decision-policy`) here; `sortyard.definitions` holds the rules and the store.
Every console action on a definition is one of these operations (SY-DEC-036 API-first rule 1).
A dependency set is not served: the lane's capability file is its only source, and an adoption
of one is refused (audit of 2026-12-07, S2).

Scope is the `project_id` query parameter on reads and the body's `project_id` on an adoption:
absent, the workspace's own definition. A project-confined token reads and adopts only for its
own project, and reads the workspace's and the image's (they apply to its project); adopting
for the workspace is refused to it. The image's definition (`/default`) is readable and has no
write: it changes only with a release; an adoption of `{"follow": "default"}` in place of a
text makes a scope follow it again (sy-definitions-follow-default).
"""

from __future__ import annotations

import re
from typing import Any

from sortyard import definitions
from sortyard.api import store
from sortyard.api.handlers import (
    Reply,
    Request,
    closed,
    handles,
    in_project_scope,
    object_body,
    workspace_wide,
)
from sortyard.api.store import ApiError, Doc, bad_request, not_found, unprocessable

_TEXT_LIMIT = 256 * 1024
_VERSION = re.compile(r"[1-9][0-9]{0,8}")


def _kind(req: Request) -> str:
    kind = req.params["kind"]
    if kind not in definitions.KINDS:
        raise not_found("definition kind", kind)
    return kind


def _project(req: Request, project: Any) -> str | None:
    """The scope a request names: a project of this workspace that the token may reach, or
    None for the workspace's own."""
    if project is None:
        return None
    if not isinstance(project, str) or not project:
        raise unprocessable("project_id must be a non-empty string")
    in_project_scope(req.principal, project)
    row = req.conn.execute(
        "SELECT 1 FROM sortyard.project WHERE workspace_id = %s AND id = %s",
        (req.workspace_id, project),
    ).fetchone()
    if row is None:
        raise not_found("project", project)
    return project


def _text(body: Doc) -> str:
    text = body.get("text")
    if not isinstance(text, str) or not text.strip():
        raise unprocessable("text is the definition's TOML, a non-empty string")
    try:
        size = len(text.encode())
    except UnicodeEncodeError:
        raise unprocessable("text is not valid Unicode (an unpaired surrogate)") from None
    if size > _TEXT_LIMIT:
        raise unprocessable(f"text is longer than {_TEXT_LIMIT} bytes")
    return text


@handles("getEffectiveDefinition")
def get_effective_definition(req: Request) -> Reply:
    kind = _kind(req)
    project = _project(req, req.query.get("project_id"))
    return Reply(200, definitions.resolve(req.conn, req.workspace_id, kind, project).doc())


@handles("getDefaultDefinition")
def get_default_definition(req: Request) -> Reply:
    return Reply(200, definitions.default(_kind(req)).doc())


@handles("listDefinitionVersions")
def list_definition_versions(req: Request) -> Reply:
    kind = _kind(req)
    project = _project(req, req.query.get("project_id"))
    found = definitions.versions(req.conn, req.workspace_id, kind, project)
    return Reply(200, {"items": [version.doc() for version in found]})


def _stored_version(req: Request) -> definitions.Definition:
    """The stored version the path names, in the scope the `project_id` query names."""
    kind = _kind(req)
    project = _project(req, req.query.get("project_id"))
    raw = req.params["version"]
    number = int(raw) if _VERSION.fullmatch(raw) else 0
    found = definitions.version(req.conn, req.workspace_id, kind, number, project)
    if found is None:
        raise not_found("definition version", raw)
    return found


@handles("getDefinitionVersion")
def get_definition_version(req: Request) -> Reply:
    return Reply(200, _stored_version(req).doc())


@handles("getDefinitionVersionOutcomes")
def get_definition_version_outcomes(req: Request) -> Reply:
    """The verdicts of one eval version over the items pinned to a stored version: each item's
    latest run counted pass, fail or absent, and the items with no run (sy-tuning-promotion-v2).
    What a proposer reads to compare a candidate with the version it would replace; nothing
    here compares or adopts. `items_project_id` counts one project's items only, so a reader can
    read a project's inherited workspace version beside that project's own candidate; a
    project-confined reader counts its own project's items only."""
    adopted = _stored_version(req)
    items = req.query.get("items_project_id")
    if items is not None:
        items = _project(req, items)
    items = items if items is not None else req.principal.project_id
    eval_id, eval_version = req.query.get("eval_id"), req.query.get("eval_version")
    for name, value in (("eval_id", eval_id), ("eval_version", eval_version)):
        if not isinstance(value, str) or not value:
            raise bad_request(f"{name} is required: the eval version whose runs are counted")
    assert isinstance(eval_id, str) and isinstance(eval_version, str)
    if store.get_definition(req.conn, "eval", req.workspace_id, eval_id) is None:
        raise not_found("eval", eval_id)
    if store.get_definition(req.conn, "eval", req.workspace_id, eval_id, eval_version) is None:
        raise not_found("eval version", f"{eval_id}@{eval_version}")
    counts = definitions.outcomes(req.conn, req.workspace_id, adopted, eval_id, eval_version, items)
    return Reply(
        200,
        {**adopted.ref(), "eval": {"id": eval_id, "version": eval_version}, **counts},
    )


@handles("checkDefinition")
def check_definition(req: Request) -> Reply:
    kind = _kind(req)
    body = object_body(req)
    closed(body, {"text"}, ("text",))
    errors, _ = definitions.check(kind, _text(body))
    return Reply(200, {"ok": not errors, "errors": errors})


@handles("adoptDefinitionVersion")
def adopt_definition_version(req: Request) -> Reply:
    if req.params["kind"] == definitions.DEPENDENCY_SET:  # the lane file only (audit S2)
        raise ApiError(
            422,
            "Unprocessable Content",
            definitions.LANE_FILE_ONLY,
            "definition",
            {"errors": [definitions.LANE_FILE_ONLY]},
        )
    kind = _kind(req)
    body = object_body(req)
    closed(body, {"text", "follow", "project_id", "reason", "evidence"}, ())
    follow = body.get("follow")
    if ("text" in body) == ("follow" in body):
        raise unprocessable(
            'a version holds either text (the definition\'s TOML) or follow: "default" (the '
            "scope follows the image's default), not both and not neither"
        )
    if follow is not None and follow not in definitions.FOLLOWS:
        raise unprocessable(f"follow is one of {list(definitions.FOLLOWS)}")
    if "project_id" in body and body["project_id"] is None:
        raise unprocessable("project_id names a project; leave it out for the workspace's own")
    project = _project(req, body.get("project_id"))
    if project is None:
        workspace_wide(req.principal, "the workspace's definition")
    reason = body.get("reason")
    if reason is not None and (not isinstance(reason, str) or not reason.strip()):
        raise unprocessable("reason must be a non-empty string")
    if "evidence" in body and body["evidence"] is None:  # present, it is a list (the schema's)
        errors = ["evidence is a list of eval run ids; leave it out to adopt without evidence"]
        raise ApiError(
            422, "Unprocessable Content", errors[0], definitions.EVIDENCE, {"errors": errors}
        )
    try:
        adopted, made = definitions.adopt(
            req.conn,
            req.workspace_id,
            kind,
            _text(body) if follow is None else None,
            actor=req.actor,
            project=project,
            reason=reason,
            follow=follow,
            evidence=body.get("evidence"),
            reader=req.principal.project_id,
        )
    except definitions.Refused as refused:
        raise ApiError(
            422,
            "Unprocessable Content",
            str(refused),
            refused.code,
            {"errors": refused.errors},
        ) from None
    return Reply(201 if made else 200, adopted.doc())
