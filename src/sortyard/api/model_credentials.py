"""A principal's own model credentials and the credential settings, through the API
(SY-DEC-028 (2).4 and (3); build entry 4; `sortyard.credential_precedence`).

- **Personal credentials** (`/principals/{principal_id}/credentials`): a principal lists, sets
  (adds or rotates) and removes its own. The caller is the workspace member its token names
  (a signed-in person's session); `principal_id` must be the caller: no role reads, writes or
  removes another principal's personal credential (403 `not_owner`, before anything is read).
  A viewer holds no such right (the matrix refuses it). No answer holds a value: the value
  goes from the body to the credential store, as setCredential's does.
- **Credential settings**: `credential_pin` and `credential_kind` of a stage of the workspace
  (`/credential-settings/{stage}`, an admin's, as the provider configuration is) and of an
  item (`/items/{item_id}/credential-settings`). A pin is stored whatever it names: a pin the
  run may not use stops that run with its reason (`pin_missing`, `pin_unauthorized`, ...), it
  is never refused here, and never says whose a credential is.
"""

from __future__ import annotations

from typing import Any

from sortyard import credential_precedence as cp
from sortyard import principals as p
from sortyard.api.credentials import credential_access, query_revision, slots_of
from sortyard.api.handlers import Reply, Request, handles, load_item, object_body
from sortyard.api.store import ApiError, Doc, unprocessable
from sortyard.secrets import revision as slot_revision
from sortyard.secrets.slots import personal_name

NOT_OWNER = (
    "a personal credential is its owner's alone: no role reads, uses, rotates or removes "
    "another principal's"
)


def _caller(req: Request) -> p.Member:
    """The workspace member the request's token names, and the principal the path names is it."""
    actor = req.actor
    found = None
    if actor.get("kind") == "operator":
        found = p.member(req.conn, req.workspace_id, str(actor.get("id", "")))
    if found is None:
        raise ApiError(
            403, "Forbidden", "personal credentials are a workspace member's own", "not_member"
        )
    if req.params["principal_id"] != found.principal_id:
        raise ApiError(403, "Forbidden", NOT_OWNER, "not_owner")
    return found


def _shown(found: cp.Credential, conn: Any = None) -> Doc:
    """A registered credential as answered: never a value. With its slot's revision (R3): what
    a rotation of it gives back."""
    row = slot_revision.current(conn, found.id) if conn is not None else None
    return {
        "id": found.id,
        "scope": found.scope,
        "provider": found.provider,
        "kind": found.kind,
        "name": found.name,
        "usable": not found.pending and found.revoked_at is None,
        "expires_at": None if found.expires_at is None else found.expires_at.isoformat(),
        "revoked_at": None if found.revoked_at is None else found.revoked_at.isoformat(),
        "revision": row.revision if row is not None else None,
    }


@handles("listPersonalCredentials")
def list_personal_credentials(req: Request) -> Reply:
    member = _caller(req)
    own = [
        _shown(c, req.conn)
        for c in cp.credentials(req.conn, req.workspace_id)
        if c.scope == cp.PERSONAL and c.owner_id == member.principal_id
    ]
    # The member's removed personal credentials (tombstones, R3), each with the revision a new
    # write of it gives.
    removed = [
        {"id": row[0], "revision": row[1]}
        for row in req.conn.execute(
            "SELECT slot, revision FROM sortyard.credential_slot WHERE deleted"
            " AND split_part(slot, '/', 3) LIKE %s ORDER BY slot",
            [_personal_prefix(req.workspace_id, member.principal_id) + "%"],
        ).fetchall()
    ]
    return Reply(200, {"items": sorted(own, key=lambda c: c["id"]), "removed": removed})


def _personal_prefix(workspace_id: str, principal_id: str) -> str:
    """The start every store name of ``principal_id``'s personal credentials in the workspace
    has (`slots.personal_name`)."""
    return personal_name(workspace_id, principal_id, "x")[:-1]


def _target(req: Request) -> tuple[str, str, str]:
    provider, kind, name = (req.params[k] for k in ("provider", "kind", "name"))
    if provider not in cp.PROVIDERS:
        raise unprocessable(f"no provider {provider!r}", "credential_slot")
    if kind not in cp.KINDS:
        raise unprocessable(f"no credential kind {kind!r}", "credential_slot")
    return provider, kind, name


@handles("setPersonalCredential")
def set_personal_credential(req: Request) -> Reply:
    member = _caller(req)
    provider, kind, name = _target(req)
    body = object_body(req)
    if set(body) - {"revision"} != {"files"} or not isinstance(body["files"], dict):
        raise unprocessable(
            'the body must be {"files": {...}} and, for a credential set or removed before,'
            ' "revision"',
            "credential_body",
        )
    # R3: a write of a slot that holds a value or was removed gives the revision it read (the
    # listing's `revision`, or a removed one's under `removed`).
    held = body.get("revision")
    if "revision" in body and (not isinstance(held, int) or isinstance(held, bool) or held < 1):
        raise unprocessable("revision must be the slot's revision, an integer", "credential_body")
    secrets = slots_of(req, credential_access(req))
    if req.connect is None:
        raise ApiError(503, "Service Unavailable", "no database to commit to", "database")
    # set_credential commits as it goes (the row before the value): on a connection of its own.
    with req.connect() as conn:
        made, added = cp.set_credential(
            conn,
            member,
            None,
            scope=cp.PERSONAL,
            provider=provider,
            kind=kind,
            name=name,
            files=body["files"],
            secrets=secrets,
            connect=req.connect,
            revision=held,
        )
    return Reply(201 if added else 200, _shown(made, req.conn))


@handles("removePersonalCredential")
def remove_personal_credential(req: Request) -> Reply:
    member = _caller(req)
    provider, kind, name = _target(req)
    slot = cp.slot_of(cp.PERSONAL, member.principal_id, provider, kind, name, req.workspace_id)
    secrets = slots_of(req, credential_access(req))
    # The revision the remover read (`?revision=`, R3): required while the credential holds a
    # value, so a removal sent against an old listing never removes a value written since.
    held = query_revision(req)
    cp.remove_credential(
        req.conn, member, None, slot, secrets=secrets, connect=req.connect, revision=held
    )
    return Reply(204)


def _setting(req: Request) -> cp.Setting:
    body = object_body(req)
    extra = set(body) - {"credential_pin", "credential_kind"}
    if extra:
        raise unprocessable(f"unknown fields {sorted(extra)}", "credential_setting")
    pin: Any = body.get("credential_pin")
    kind: Any = body.get("credential_kind")
    if pin is not None and (not isinstance(pin, str) or not pin):
        raise unprocessable("credential_pin names a credential id, or is null", "credential_pin")
    if kind is not None and kind not in cp.CREDENTIAL_KINDS:
        raise unprocessable(
            f"credential_kind is one of {list(cp.CREDENTIAL_KINDS)}, or null", "credential_kind"
        )
    return cp.Setting(pin, kind)


def _answer(setting: cp.Setting) -> Doc:
    return {"credential_pin": setting.credential_pin, "credential_kind": setting.credential_kind}


@handles("updateStageCredentialSetting")
def update_stage_credential_setting(req: Request) -> Reply:
    stage = req.params["stage"]
    if stage not in cp.STAGES:
        raise unprocessable(f"no stage {stage!r}", "stage")
    setting = _setting(req)
    cp.put_setting(req.conn, req.workspace_id, "stage", stage, setting, actor=req.actor)
    return Reply(200, {"stage": stage, **_answer(setting)})


@handles("updateItemCredentialSetting")
def update_item_credential_setting(req: Request) -> Reply:
    item_id = load_item(req)
    setting = _setting(req)
    cp.put_setting(req.conn, req.workspace_id, "item", item_id, setting, actor=req.actor)
    return Reply(200, {"item_id": item_id, **_answer(setting)})
