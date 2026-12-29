"""Acceptance (SY-V3-API-SCOPE-AND-DISABLED): a project scope with no project named is never
read as the whole workspace, and a disabled operator holds no credential (design §7, §3.9).

- A RoleBinding whose scope is ``{"kind": "project"}`` with no ``ref`` is refused when it is
  created (422, nothing stored). One that already exists (written before the refusal, or
  directly) gets no token, operator or service-account, and a token already issued for it is
  refused (401) on every request: it is never treated as workspace-wide, so it cannot act on
  another project.
- A token whose operator is disabled is refused (401) on every operation, admitting and
  withdrawing an item included, and no operator token is issued for a disabled operator.
- A workspace-scoped binding still acts on every project of its workspace.

Every request goes through the real API service over HTTP, on a real Postgres.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import jsonschema  # type: ignore[import-untyped]
import psycopg
import pytest

from sortyard.api import auth
from tests.api_harness import ITEM, WS, Api, role_binding, running_api, stage_run
from tests.pg import requires_postgres
from tests.test_api_contract import REGISTRY, check_response

UNNAMED = {"kind": "project"}  # a project scope that names no project


def operator(oid: str) -> dict[str, Any]:
    return {
        "id": oid,
        "workspace_id": WS,
        "subject": f"oidc|{oid}",
        "display_name": oid,
        "state": "active",
    }


def decision(did: str, project_id: str) -> dict[str, Any]:
    return {
        "id": did,
        "workspace_id": WS,
        "project_id": project_id,
        "question": "Which way?",
        "options": ["left", "right"],
        "default": "left",
        "decide_by": "2026-12-01T00:00:00Z",
        "state": "open",
    }


def admission(iid: str) -> dict[str, Any]:
    return {
        "id": iid,
        "project_id": "proj-b",
        "title": "An item",
        "lane": "example",
        "repository": "example/app",
        "spec": {
            "outcome": "it is admitted",
            "runner": "platform",
            "acceptance": [{"test": "tests/test_api_auth.py", "name": "it is admitted"}],
        },
    }


def drop_ref(api: Api, rbid: str) -> None:
    """Make a stored binding's project scope name no project, as one written before creation
    refused it would be."""
    with api.db() as conn:
        conn.execute(
            "UPDATE sortyard.role_binding SET doc = doc #- '{scope,ref}' WHERE id = %s", [rbid]
        )


def set_state(api: Api, oid: str, state: str) -> None:
    """An operator's state, written as the store holds it (the API has no updateOperator
    handler yet; the bootstrap declaration can also create an operator disabled)."""
    with api.db() as conn:
        conn.execute(
            "UPDATE sortyard.operator SET doc = jsonb_set(doc, '{state}', to_jsonb(%s::text))"
            " WHERE id = %s",
            [state, oid],
        )


def answer(api: Api, did: str, token: str) -> Any:
    return api.call(
        "POST",
        f"/v1/workspaces/{WS}/decisions/{did}/answer",
        body={"resolution": "left"},
        token=token,
    )


def items(api: Api) -> set[str]:
    with psycopg.connect(api.conninfo) as conn:
        return {r[0] for r in conn.execute("SELECT id FROM sortyard.item").fetchall()}


@pytest.fixture(scope="module")
def api() -> Iterator[Api]:
    for handle in running_api():
        for did, project_id in (("dec-a", "proj-a"), ("dec-b", "proj-b"), ("dec-b2", "proj-b")):
            handle.insert("decision", decision(did, project_id))
        yield handle


@requires_postgres
def test_a_project_scope_with_no_project_named_is_refused_and_never_read_as_the_whole_workspace(
    api: Api,
) -> None:
    """A project scope with no project named is refused and never read as the whole
    workspace."""
    # Refused when it is created, for an operator and for a service account; nothing stored.
    api.insert("operator", operator("op-unnamed"))
    for rb in (
        {**role_binding("rb-new-op", "operator", "op-unnamed", "operator"), "scope": UNNAMED},
        {
            **role_binding("rb-new-sa", "agent", "sa-unnamed", "agent-service-account"),
            "scope": UNNAMED,
        },
    ):
        created = api.ws("POST", "/role-bindings", "admin", rb)
        assert created.status == 422, created.body
        assert api.doc("role_binding", rb["id"]) is None
    # A binding that names its project is created as before.
    named = {
        **role_binding("rb-named", "operator", "op-unnamed", "operator"),
        "scope": {"kind": "project", "ref": "proj-a"},
    }
    assert api.ws("POST", "/role-bindings", "admin", named).status == 201

    # One that already exists: an operator token issued while it named proj-a, then its ref
    # gone. The token is refused on every request; it never acts on another project.
    api.insert(
        "role_binding",
        {
            **role_binding("rb-old-op", "operator", "op-unnamed", "operator"),
            "scope": {"kind": "project", "ref": "proj-a"},
        },
    )
    with api.db() as conn:
        held = auth.issue_operator_token(conn, "rb-old-op", on_behalf_of="test-operator").token
    assert answer(api, "dec-a", held).status == 200  # confined to proj-a, it acts there
    assert answer(api, "dec-b", held).status == 403
    drop_ref(api, "rb-old-op")
    for method, path, body in (
        ("POST", f"/v1/workspaces/{WS}/decisions/dec-b/answer", {"resolution": "left"}),
        ("GET", f"/v1/workspaces/{WS}/decisions?project_id=proj-b", None),
        ("GET", f"/v1/workspaces/{WS}/decisions", None),
        ("POST", f"/v1/workspaces/{WS}/items", admission("item-unnamed")),
    ):
        reply = api.call(method, path, body=body, token=held)
        assert reply.status == 401, (method, path, reply.body)
    assert (api.doc("decision", "dec-b") or {})["state"] == "open"
    assert "item-unnamed" not in items(api)
    # And no operator token is issued for it.
    with api.db() as conn, pytest.raises(ValueError, match="names no project"):
        auth.issue_operator_token(conn, "rb-old-op", on_behalf_of="test-operator")

    # A service account bound to a project scope with no project named: no token is issued
    # (it would be workspace-wide), and one issued before is refused.
    api.insert(
        "role_binding",
        {
            **role_binding("rb-old-sa", "agent", "sa-unnamed", "agent-service-account"),
            "scope": UNNAMED,
        },
    )
    issued = api.issue("grooming-agent", "rb-old-sa")
    assert issued.status == 422, issued.body
    api.insert(
        "role_binding",
        {
            **role_binding("rb-old-sa2", "agent", "sa-unnamed2", "agent-service-account"),
            "scope": {"kind": "project", "ref": "proj-a"},
        },
    )
    issued = api.issue("grooming-agent", "rb-old-sa2")
    assert issued.status == 201, issued.body
    drop_ref(api, "rb-old-sa2")
    reply = api.call("GET", f"/v1/workspaces/{WS}/tasks", token=issued.body["token"])
    assert reply.status == 401, reply.body

    # A workspace-scoped binding acts on every project of its workspace.
    assert answer(api, "dec-b2", api.tokens["operator"]).status == 200
    listed = api.ws("GET", "/decisions", "viewer")
    assert listed.status == 200
    assert {"proj-a", "proj-b"} <= {d["project_id"] for d in listed.body["items"]}


@requires_postgres
def test_a_disabled_operators_token_is_refused_and_none_is_issued_for_it(api: Api) -> None:
    """A disabled operator's token is refused and none is issued for it."""
    api.insert("operator", operator("op-leaving"))
    rb = role_binding("rb-leaving", "operator", "op-leaving", "operator")
    assert api.ws("POST", "/role-bindings", "admin", rb).status == 201
    with api.db() as conn:
        token = auth.issue_operator_token(conn, "rb-leaving", on_behalf_of="test-operator").token
    # Active, it admits an item and may ask for the seeded one's withdrawal.
    admitted = api.call(
        "POST", f"/v1/workspaces/{WS}/items", body=admission("item-ok"), token=token
    )
    assert admitted.status == 201, admitted.body

    set_state(api, "op-leaving", "disabled")
    for method, path, body in (
        ("POST", f"/v1/workspaces/{WS}/items", admission("item-refused")),
        (
            "POST",
            f"/v1/workspaces/{WS}/items/{ITEM}/requests",
            {"answer": "withdraw", "reason": "a disabled operator asks"},
        ),
        ("GET", f"/v1/workspaces/{WS}/items/{ITEM}", None),
        ("GET", f"/v1/workspaces/{WS}/decisions", None),
    ):
        reply = api.call(method, path, body=body, token=token)
        assert reply.status == 401, (method, path, reply.body)
    assert "item-refused" not in items(api)
    with psycopg.connect(api.conninfo) as conn:
        asked = conn.execute(
            "SELECT count(*) FROM sortyard.audit_log WHERE doc -> 'object' ->> 'kind' ="
            " 'item_request'"
        ).fetchone()
    assert asked == (0,)

    # No token is issued for a disabled operator.
    with api.db() as conn, pytest.raises(ValueError, match="disabled"):
        auth.issue_operator_token(conn, "rb-leaving", on_behalf_of="test-operator")
    with api.db() as conn:
        held = conn.execute(
            "SELECT count(*) FROM sortyard.api_token WHERE role_binding_id = 'rb-leaving'"
        ).fetchone()
    assert held == (1,)

    # Enabled again, its token is honoured again.
    set_state(api, "op-leaving", "active")
    assert api.call("GET", f"/v1/workspaces/{WS}/decisions", token=token).status == 200


@requires_postgres
def test_get_session_reports_the_token_and_never_the_token(api: Api) -> None:
    """getSession: workspace, role, actor, scope and expiry for operator and project-scoped
    tokens; 401 for a revoked or unknown one."""
    admin = api.call("GET", "/v1/session", "admin")
    assert admin.status == 200, admin.body
    assert admin.body["workspace_id"] == WS
    assert admin.body["role"] == "admin"
    assert admin.body["actor"]["kind"] == "operator"
    assert admin.body["project_id"] is None
    assert admin.body["expires_at"]
    # A break-glass token's session names the person it was issued for (the console's banner).
    assert admin.body["on_behalf_of"]["kind"] == "human" and admin.body["on_behalf_of"]["id"]
    # Another token of the same binding has the same actor: its id tells the two sessions apart.
    with api.db() as conn:
        binding = "rb-admin"
        other = auth.issue_operator_token(conn, binding, on_behalf_of="test-operator")
    second = api.call("GET", "/v1/session", token=other.token).body
    assert second["actor"] == admin.body["actor"]
    assert second["token_id"] == other.token_id != admin.body["token_id"]
    assert api.tokens["admin"] not in str(admin.body)
    assert auth.hash_token(api.tokens["admin"]) not in str(admin.body)

    issued = api.issue("sensor", project_id="proj-a")
    assert issued.status == 201, issued.body
    scoped = api.call("GET", "/v1/session", token=issued.body["token"])
    assert scoped.status == 200, scoped.body
    assert scoped.body["role"] == "sensor"
    assert scoped.body["actor"]["kind"] == "agent"
    assert scoped.body["project_id"] == "proj-a"
    assert "on_behalf_of" not in scoped.body and "token_id" not in scoped.body

    assert api.call("GET", "/v1/session", token="sy_unknown").status == 401
    assert api.call("GET", "/v1/session").status == 401
    with api.db() as conn:
        conn.execute(
            "UPDATE sortyard.api_token SET revoked_at = now() WHERE token_sha256 = %s",
            [auth.hash_token(issued.body["token"])],
        )
    assert api.call("GET", "/v1/session", token=issued.body["token"]).status == 401


# --- access management: list role bindings, list a binding's tokens, revoke one (sy-api-tokens-v2)

TOKEN_FIELDS = {"id", "kind", "issued_at", "expires_at", "break_glass", "on_behalf_of"}


def tokens_of(api: Api, rbid: str, role: str | None = "admin", token: str | None = None) -> Any:
    return api.call("GET", f"/v1/workspaces/{WS}/role-bindings/{rbid}/tokens", role, token=token)


def revoke(
    api: Api, rbid: str, tid: str, role: str | None = "admin", token: str | None = None
) -> Any:
    return api.call(
        "DELETE", f"/v1/workspaces/{WS}/role-bindings/{rbid}/tokens/{tid}", role, token=token
    )


def token_id(api: Api, token: str) -> str:
    with api.db() as conn:
        row = conn.execute(
            "SELECT id FROM sortyard.api_token WHERE token_sha256 = %s", [auth.hash_token(token)]
        ).fetchone()
    assert row is not None
    return str(row[0])


def secrets_held(api: Api) -> set[str]:
    """Every token value the test knows of and every stored SHA-256."""
    with api.db() as conn:
        hashes = {r[0] for r in conn.execute("SELECT token_sha256 FROM sortyard.api_token")}
    return hashes | set(api.tokens.values())


def holds_no_secret(api: Api, body: Any, extra: tuple[str, ...] = ()) -> None:
    text = json.dumps(body)
    for secret in secrets_held(api) | set(extra) | {auth.hash_token(t) for t in extra}:
        assert secret not in text


def project_admin(api: Api, rbid: str, project_id: str, role: str = "admin") -> str:
    """A break-glass token of a person role (admin by default) confined to one project."""
    oid = f"op-{rbid}"
    api.insert("operator", operator(oid))
    api.insert(
        "role_binding",
        {
            **role_binding(rbid, "operator", oid, role),
            "scope": {"kind": "project", "ref": project_id},
        },
    )
    with api.db() as conn:
        return auth.issue_operator_token(conn, rbid, on_behalf_of="test-operator").token


@requires_postgres
def test_case_1_bindings_and_their_tokens_are_listed_and_no_response_holds_a_token(
    api: Api,
) -> None:
    """CASE 1: listRoleBindings is served to its spec roles; an admin lists a binding's tokens
    with id, issued, expires, break_glass and on_behalf_of, never a token or its SHA-256."""
    for role in ("admin", "operator", "viewer"):
        listed = api.ws("GET", "/role-bindings", role)
        assert listed.status == 200, (role, listed.body)
        assert {"rb-admin", "rb-groomer"} <= {b["id"] for b in listed.body["items"]}
        holds_no_secret(api, listed.body)
    for role in ("conductor", "sensor", "grooming-agent", "build-worker", "filer"):
        assert api.ws("GET", "/role-bindings", role).status == 403, role
    # Bad paging answers 400, as the operation declares.
    spec = json.loads((Path(__file__).parents[1] / "spec" / "openapi.json").read_text())
    declared = spec["paths"]["/v1/workspaces/{workspace_id}/role-bindings"]["get"]["responses"]
    for query in ("?limit=0", "?cursor=not-a-cursor"):
        bad = api.ws("GET", f"/role-bindings{query}", "admin")
        assert bad.status == 400 and "400" in declared, (query, bad.body)

    api.insert(
        "role_binding", role_binding("rb-sa-list", "agent", "sa-list", "agent-service-account")
    )
    one = api.issue("grooming-agent", "rb-sa-list", project_id="proj-a")
    two = api.issue("grooming-agent", "rb-sa-list", project_id="proj-b")
    assert one.status == two.status == 201
    listed = tokens_of(api, "rb-sa-list")
    assert listed.status == 200, listed.body
    items = listed.body["items"]
    assert {t["id"] for t in items} == {
        token_id(api, one.body["token"]),
        token_id(api, two.body["token"]),
    }
    for t in items:
        assert set(t) >= TOKEN_FIELDS, t
        assert t["kind"] == "service-account"
        assert t["break_glass"] is False and t["on_behalf_of"] is None
        assert t["issued_at"] and t["expires_at"]
    holds_no_secret(api, listed.body, (one.body["token"], two.body["token"]))

    # An operator token: break-glass, on whose behalf.
    ops = tokens_of(api, "rb-admin")
    assert ops.status == 200, ops.body
    mine = [t for t in ops.body["items"] if t["id"] == token_id(api, api.tokens["admin"])]
    assert len(mine) == 1
    assert mine[0]["kind"] == "operator" and mine[0]["break_glass"] is True
    assert mine[0]["on_behalf_of"]
    holds_no_secret(api, ops.body)

    assert tokens_of(api, "rb-nowhere").status == 404


@requires_postgres
def test_case_2_a_revoked_token_is_refused_the_others_work_and_the_revoke_is_audited(
    api: Api,
) -> None:
    """CASE 2: an admin revokes a token; its next request is 401, the binding's other tokens
    still work, the revoke is audited; an unknown or already revoked token changes nothing."""
    api.insert(
        "role_binding", role_binding("rb-sa-rev", "agent", "sa-rev", "agent-service-account")
    )
    gone = api.issue("grooming-agent", "rb-sa-rev", project_id="proj-a").body["token"]
    kept = api.issue("grooming-agent", "rb-sa-rev", project_id="proj-a").body["token"]
    gone_id = token_id(api, gone)
    tasks = f"/v1/workspaces/{WS}/tasks"
    assert api.call("GET", tasks, token=gone).status == 200

    revoked = revoke(api, "rb-sa-rev", gone_id)
    assert revoked.status == 200, revoked.body
    assert revoked.body["id"] == gone_id and revoked.body["revoked_at"]
    holds_no_secret(api, revoked.body, (gone, kept))
    assert api.call("GET", tasks, token=gone).status == 401
    assert api.call("GET", "/v1/session", token=gone).status == 401
    assert api.call("GET", tasks, token=kept).status == 200
    assert gone_id not in {t["id"] for t in tokens_of(api, "rb-sa-rev").body["items"]}
    with api.db() as conn:
        audited = conn.execute(
            "SELECT doc FROM sortyard.audit_log WHERE doc -> 'object' ->> 'kind' = 'api_token'"
            " AND doc -> 'object' ->> 'id' = %s AND doc ->> 'action' = 'update'",
            [gone_id],
        ).fetchall()
    assert len(audited) == 1
    entry = audited[0][0]
    assert entry["actor"]["id"] == "op-admin"
    assert entry["after"]["revoked_at"] and entry["before"]["revoked_at"] is None
    holds_no_secret(api, entry, (gone, kept))

    def state() -> Any:
        with api.db() as conn:
            return conn.execute(
                "SELECT id, revoked_at FROM sortyard.api_token ORDER BY id"
            ).fetchall(), conn.execute("SELECT count(*) FROM sortyard.audit_log").fetchone()

    before = state()
    again = revoke(api, "rb-sa-rev", gone_id)
    assert again.status == 409 and again.body["reason_code"] == "already_revoked", again.body
    unknown = revoke(api, "rb-sa-rev", "tok-unknown")
    assert unknown.status == 404 and unknown.body["reason_code"] == "not_found", unknown.body
    # A token or its SHA-256 pasted in place of an id is never echoed back.
    for pasted in (kept, auth.hash_token(kept)):
        for wrong in (revoke(api, "rb-sa-rev", pasted), revoke(api, pasted, gone_id)):
            assert wrong.status == 404, wrong.body
            holds_no_secret(api, wrong.body, (kept,))
            assert pasted not in json.dumps(wrong.body)
        listed = tokens_of(api, pasted)
        assert listed.status == 404 and pasted not in json.dumps(listed.body), listed.body
    # Another binding's token is unknown to this one.
    other = revoke(api, "rb-sa-rev", token_id(api, api.tokens["conductor"]))
    assert other.status == 404, other.body
    assert state() == before
    assert api.call("GET", tasks, token=kept).status == 200


@requires_postgres
def test_case_3_tokens_are_an_admins_and_a_project_admin_reaches_only_its_project(
    api: Api,
) -> None:
    """CASE 3: revoking is admin only (403 otherwise); an operator or viewer lists the tokens,
    read only (sy-console-access-v2); a project-scoped admin sees and revokes only its
    project's."""
    api.insert("role_binding", role_binding("rb-sa-p", "agent", "sa-p", "agent-service-account"))
    in_a = api.issue("grooming-agent", "rb-sa-p", project_id="proj-a").body["token"]
    in_b = api.issue("grooming-agent", "rb-sa-p", project_id="proj-b").body["token"]
    a_id, b_id = token_id(api, in_a), token_id(api, in_b)
    tasks = f"/v1/workspaces/{WS}/tasks"

    for role in ("filer", "conductor", "grooming-agent", "sensor"):
        assert tokens_of(api, "rb-sa-p", role).status == 403, role
    for role in ("operator", "viewer", "filer", "conductor", "grooming-agent", "sensor"):
        assert revoke(api, "rb-sa-p", a_id, role).status == 403, role
    for role in ("operator", "viewer"):
        read = tokens_of(api, "rb-sa-p", role)
        assert read.status == 200, (role, read.body)
        assert {t["id"] for t in read.body["items"]} == {a_id, b_id}
        holds_no_secret(api, read.body, (in_a, in_b))
    assert api.call("GET", tasks, token=in_a).status == 200

    # A project-scoped admin: proj-a's bindings and tokens only.
    padmin = project_admin(api, "rb-padmin", "proj-a")
    api.insert(
        "role_binding",
        {
            **role_binding("rb-sa-only-b", "agent", "sa-only-b", "agent-service-account"),
            "scope": {"kind": "project", "ref": "proj-b"},
        },
    )
    only_b = api.issue("grooming-agent", "rb-sa-only-b", project_id="proj-b").body["token"]
    listed = api.call("GET", f"/v1/workspaces/{WS}/role-bindings", token=padmin)
    assert listed.status == 200, listed.body
    ids = {b["id"] for b in listed.body["items"]}
    # rb-sa-p is workspace-wide but holds a proj-a token: listed, so the flow starts here.
    assert {"rb-padmin", "rb-sa-p"} <= ids
    assert not ids & {"rb-sa-only-b", "rb-admin"}

    seen = tokens_of(api, "rb-sa-p", None, padmin)
    assert seen.status == 200, seen.body
    assert {t["id"] for t in seen.body["items"]} == {a_id}
    # Out of its scope is the same 404 as a made-up id: it never learns the binding exists.
    assert tokens_of(api, "rb-sa-only-b", None, padmin).status == 404
    assert revoke(api, "rb-sa-only-b", token_id(api, only_b), None, padmin).status == 404
    assert revoke(api, "rb-sa-p", b_id, None, padmin).status == 404
    assert api.call("GET", tasks, token=only_b).status == 200
    assert api.call("GET", tasks, token=in_b).status == 200

    assert revoke(api, "rb-sa-p", a_id, None, padmin).status == 200
    assert api.call("GET", tasks, token=in_a).status == 401
    assert api.call("GET", tasks, token=in_b).status == 200

    # Build-worker tokens are confined by their stage run only: its task's project counts.
    api.insert("chain", {"id": "chain-tok-a", "workspace_id": WS, "task_id": "task-1"})
    api.insert("chain", {"id": "chain-tok-b", "workspace_id": WS, "task_id": "task-b"})
    for srid, chain in (("sr-tok-a", "chain-tok-a"), ("sr-tok-b", "chain-tok-b")):
        api.insert("stage_run", {**stage_run(srid), "chain_id": chain})
    api.insert("role_binding", role_binding("rb-bw", "agent", "sa-bw", "agent-service-account"))
    own = api.call(
        "POST",
        f"/v1/workspaces/{WS}/role-bindings/rb-bw/tokens",
        body={"agent_role": "build-worker", "stage_run_id": "sr-tok-a"},
        token=padmin,
    )
    assert own.status == 201, own.body
    foreign = api.issue("build-worker", "rb-bw", stage_run_id="sr-tok-b").body["token"]
    own_id, foreign_id = token_id(api, own.body["token"]), token_id(api, foreign)
    listed = api.call("GET", f"/v1/workspaces/{WS}/role-bindings", token=padmin)
    assert "rb-bw" in {b["id"] for b in listed.body["items"]}
    seen = tokens_of(api, "rb-bw", None, padmin)
    assert seen.status == 200, seen.body
    assert {t["id"] for t in seen.body["items"]} == {own_id}
    assert {t["id"] for t in tokens_of(api, "rb-bw").body["items"]} == {own_id, foreign_id}
    assert revoke(api, "rb-bw", foreign_id, None, padmin).status == 404
    assert api.call("GET", "/v1/session", token=foreign).status == 200
    assert revoke(api, "rb-bw", own_id, None, padmin).status == 200
    assert api.call("GET", "/v1/session", token=own.body["token"]).status == 401
    assert api.call("GET", "/v1/session", token=foreign).status == 200


@requires_postgres
def test_a_project_operator_or_viewer_learns_nothing_of_workspace_wide_bindings(
    api: Api,
) -> None:
    """Only a project-scoped admin sees the workspace-wide bindings holding a live token in its
    project; a project-scoped operator or viewer lists its own project's bindings alone."""
    api.insert("role_binding", role_binding("rb-sa-ww", "agent", "sa-ww", "agent-service-account"))
    assert api.issue("grooming-agent", "rb-sa-ww", project_id="proj-a").status == 201
    api.insert(
        "role_binding",
        {
            **role_binding("rb-sa-own-a", "agent", "sa-own-a", "agent-service-account"),
            "scope": {"kind": "project", "ref": "proj-a"},
        },
    )
    padmin = project_admin(api, "rb-p-admin", "proj-a")
    pop = project_admin(api, "rb-p-operator", "proj-a", "operator")
    pview = project_admin(api, "rb-p-viewer", "proj-a", "viewer")
    with api.db() as conn:
        rows = conn.execute(
            "SELECT id, doc -> 'scope' ->> 'kind', doc -> 'scope' ->> 'ref'"
            " FROM sortyard.role_binding WHERE workspace_id = %s",
            [WS],
        ).fetchall()
    wide = {r[0] for r in rows if r[1] != "project"}
    own = {r[0] for r in rows if r[1] == "project" and r[2] == "proj-a"}
    assert {"rb-sa-ww", "rb-admin"} <= wide
    assert {"rb-sa-own-a", "rb-p-admin", "rb-p-operator", "rb-p-viewer"} <= own

    def listed(token: str) -> set[str]:
        got = api.call("GET", f"/v1/workspaces/{WS}/role-bindings", token=token)
        assert got.status == 200, got.body
        holds_no_secret(api, got.body)
        return {b["id"] for b in got.body["items"]}

    for token in (pop, pview):
        ids = listed(token)
        assert ids == own, ids
        assert not ids & wide
        assert tokens_of(api, "rb-sa-ww", None, token).status == 404
        # Its own project's bindings' tokens it reads, without a value.
        own_tokens = tokens_of(api, "rb-sa-own-a", None, token)
        assert own_tokens.status == 200, own_tokens.body
        holds_no_secret(api, own_tokens.body)
        assert tokens_of(api, "rb-admin", None, token).status == 404
    # The project admin still finds the workspace-wide binding holding its project's token.
    ids = listed(padmin)
    assert "rb-sa-ww" in ids and "rb-admin" not in ids, ids
    assert own <= ids


@requires_postgres
def test_a_binding_hidden_from_a_project_caller_answers_as_a_made_up_id(api: Api) -> None:
    """sy-console-access-v2 (out-of-scope-binding-existence): for a project-scoped operator,
    viewer or admin, another project's binding and a workspace-wide binding its
    listRoleBindings hides each get exactly the response a made-up id gets (status and body):
    the token list never confirms that a binding hidden from it exists."""
    api.insert("role_binding", role_binding("rb-ww-x", "agent", "sa-ww-x", "agent-service-account"))
    assert api.issue("grooming-agent", "rb-ww-x", project_id="proj-b").status == 201
    api.insert(
        "role_binding",
        {
            **role_binding("rb-other-b", "agent", "sa-other-b", "agent-service-account"),
            "scope": {"kind": "project", "ref": "proj-b"},
        },
    )
    assert api.issue("grooming-agent", "rb-other-b").status == 201
    callers = {
        "operator": project_admin(api, "rb-h-operator", "proj-a", "operator"),
        "viewer": project_admin(api, "rb-h-viewer", "proj-a", "viewer"),
        "admin": project_admin(api, "rb-h-admin", "proj-a"),
    }
    for role, token in callers.items():
        listed = api.call("GET", f"/v1/workspaces/{WS}/role-bindings", token=token)
        assert listed.status == 200, listed.body
        assert not {b["id"] for b in listed.body["items"]} & {"rb-ww-x", "rb-other-b", "rb-admin"}
        made_up = tokens_of(api, "rb-made-up-0000", None, token)
        assert made_up.status == 404, (role, made_up.body)
        assert made_up.body["reason_code"] == "not_found", made_up.body
        for hidden in ("rb-other-b", "rb-ww-x", "rb-admin"):
            got = tokens_of(api, hidden, None, token)
            assert (got.status, got.body) == (made_up.status, made_up.body), (role, hidden)
    # A workspace-wide admin still reads them.
    for hidden in ("rb-other-b", "rb-ww-x", "rb-admin"):
        assert tokens_of(api, hidden).status == 200, hidden


class _Counting:
    """A connection that records every statement a handler sends the store."""

    def __init__(self, conn: Any) -> None:
        self.conn = conn
        self.statements: list[str] = []

    def execute(self, query: Any, params: Any = None) -> Any:
        self.statements.append(str(query))
        return self.conn.execute(query, params)


def _answer_of(handler: Any, conn: Any, principal: Any, params: dict[str, str]) -> Any:
    """What a handler answers, and the statements it sent to get there."""
    from sortyard.api.handlers import Request
    from sortyard.api.store import ApiError

    counting = _Counting(conn)
    req = Request(
        conn=counting,  # type: ignore[arg-type]
        principal=principal,
        workspace_id=WS,
        params=params,
        query={},
    )
    try:
        reply = handler(req)
        answer: Any = (reply.status, reply.body)
    except ApiError as refused:
        answer = (refused.status, refused.problem())
    return answer, counting.statements


@requires_postgres
def test_a_hidden_binding_and_a_made_up_id_take_one_identical_store_query(api: Api) -> None:
    """sy-console-access-v2 (out-of-scope-binding-existence, timing): for a project-scoped
    operator, viewer or admin, a made-up binding id and a binding hidden from it (another
    project's, a workspace-wide one) take the same path: one store query, the same statement,
    and the same 404 body, on the token list and on revoke. Nothing in the number of round
    trips tells the caller that the hidden binding exists."""
    from sortyard.api import tokens

    api.insert("role_binding", role_binding("rb-t-ww", "agent", "sa-t-ww", "agent-service-account"))
    assert api.issue("grooming-agent", "rb-t-ww", project_id="proj-b").status == 201
    api.insert(
        "role_binding",
        {
            **role_binding("rb-t-other", "agent", "sa-t-other", "agent-service-account"),
            "scope": {"kind": "project", "ref": "proj-b"},
        },
    )
    assert api.issue("grooming-agent", "rb-t-other").status == 201
    handlers = {
        "list": (tokens.list_role_binding_tokens, {}),
        "revoke": (tokens.revoke_token, {"token_id": "tok-made-up-0000"}),
    }
    with api.db() as conn:
        for role in ("operator", "viewer", "admin"):
            principal = auth.Principal(
                actor={"kind": "operator", "id": f"op-{role}"},
                role=role,
                workspace_id=WS,
                project_id="proj-a",
            )
            for name, (handler, extra) in handlers.items():
                made_up, made_up_sql = _answer_of(
                    handler, conn, principal, {"role_binding_id": "rb-made-up-0000", **extra}
                )
                assert made_up[0] == 404, (role, name, made_up)
                assert made_up[1]["reason_code"] == "not_found", made_up
                assert len(made_up_sql) == 1, (role, name, made_up_sql)
                for hidden in ("rb-t-other", "rb-t-ww", "rb-admin"):
                    got, got_sql = _answer_of(
                        handler, conn, principal, {"role_binding_id": hidden, **extra}
                    )
                    assert got == made_up, (role, name, hidden, got)
                    assert got_sql == made_up_sql, (role, name, hidden, got_sql)


@requires_postgres
def test_a_token_from_before_attribution_is_never_listed_and_its_revoke_changes_nothing(
    api: Api,
) -> None:
    """A row 0038 left unattributed (NOT VALID, checked on every UPDATE) is refused at sign-in,
    never listed as live, and revoking it answers 409 without a 500 or a change."""
    api.insert("role_binding", role_binding("rb-legacy", "operator", "op-legacy", "admin"))
    api.insert("operator", operator("op-legacy"))
    api.insert(
        "role_binding", role_binding("rb-sa-legacy", "agent", "sa-legacy", "agent-service-account")
    )
    with api.db() as conn:
        human = auth.issue_operator_token(conn, "rb-legacy", on_behalf_of="someone").token
    sa = api.issue("grooming-agent", "rb-sa-legacy", project_id="proj-a").body["token"]
    legacy = {"rb-legacy": token_id(api, human), "rb-sa-legacy": token_id(api, sa)}
    with api.db() as conn:
        # Written as a release before 0033 would, past the NOT VALID constraint.
        conn.execute("ALTER TABLE sortyard.api_token DROP CONSTRAINT operator_token_names_a_human")
        conn.execute(
            "UPDATE sortyard.api_token SET on_behalf_of = NULL, break_glass = false WHERE id = %s",
            [legacy["rb-legacy"]],
        )
        conn.execute(
            'UPDATE sortyard.api_token SET on_behalf_of = \'{"kind": "human", "id": "x"}\''
            " WHERE id = %s",
            [legacy["rb-sa-legacy"]],
        )
        conn.execute(
            "ALTER TABLE sortyard.api_token ADD CONSTRAINT operator_token_names_a_human CHECK ("
            " CASE WHEN role IN ('admin', 'operator', 'viewer', 'filer')"
            " THEN on_behalf_of IS NOT NULL AND break_glass"
            " ELSE on_behalf_of IS NULL AND NOT break_glass END) NOT VALID"
        )
    for rbid, tid in legacy.items():
        assert tid not in {t["id"] for t in tokens_of(api, rbid).body["items"]}
        answered = revoke(api, rbid, tid)
        assert answered.status == 409, answered.body
        assert answered.body["reason_code"] == "legacy_token"
    for token in (human, sa):
        assert api.call("GET", "/v1/session", token=token).status == 401
    with api.db() as conn:
        rows = conn.execute(
            "SELECT revoked_at FROM sortyard.api_token WHERE id = ANY(%s)", [list(legacy.values())]
        ).fetchall()
    assert rows == [(None,), (None,)]


# --- issueOperatorToken (sy-api-operator-token-issue-v2) -----------------------------------
#
# An admin issues a break-glass operator token for a role binding through the API, under the
# CLI's rules (`sortyard-api --issue-operator-token <binding> --on-behalf-of <human>`).


def issue_operator(api: Api, rbid: str, body: Any, role: str = "admin") -> Any:
    return api.ws("POST", f"/role-bindings/{rbid}/operator-tokens", role, body)


def token_count(api: Api, rbid: str) -> int:
    with api.db() as conn:
        row = conn.execute(
            "SELECT count(*) FROM sortyard.api_token WHERE role_binding_id = %s", [rbid]
        ).fetchone()
    assert row is not None
    return int(row[0])


def text_of(api: Api, table: str) -> str:
    with api.db() as conn:
        rows = conn.execute(f"SELECT t::text FROM sortyard.{table} AS t").fetchall()
    return "\n".join(r[0] for r in rows)


@requires_postgres
def test_case_1_an_admin_issues_a_break_glass_operator_token_shown_once(api: Api) -> None:
    """CASE 1. The response holds the token once; it authenticates with the binding's current
    role, and its actions are flagged break_glass and name the accountable human."""
    api.insert("operator", operator("op-glass"))
    api.insert("role_binding", role_binding("rb-glass", "operator", "op-glass", "operator"))
    api.insert("decision", decision("dec-glass", "proj-a"))

    issued = issue_operator(api, "rb-glass", {"on_behalf_of": "jo-oncall"})
    assert issued.status == 201, issued.body
    body = issued.body
    token = body["token"]
    assert token.startswith("sy_")
    assert body["role"] == "operator"
    assert body["role_binding_id"] == "rb-glass"
    assert body["break_glass"] is True
    assert body["on_behalf_of"] == {"kind": "human", "id": "jo-oncall"}
    assert body["expires_at"]

    # It authenticates as the binding's operator, with the binding's role.
    session = api.call("GET", "/v1/session", token=token)
    assert session.status == 200, session.body
    assert session.body["role"] == "operator"
    assert session.body["actor"] == {"kind": "operator", "id": "op-glass"}

    # Its action is flagged break_glass and names the human it was issued for.
    assert answer(api, "dec-glass", token).status == 200
    with api.db() as conn:
        row = conn.execute(
            "SELECT doc FROM sortyard.audit_log WHERE doc -> 'object' ->> 'id' = 'dec-glass'"
            " ORDER BY recorded_at DESC LIMIT 1"
        ).fetchone()
    assert row is not None
    assert row[0]["break_glass"] is True
    assert row[0]["on_behalf_of"] == {"kind": "human", "id": "jo-oncall"}

    # The binding's current role: changed to viewer, the same token now acts as a viewer.
    with api.db() as conn:
        conn.execute(
            "UPDATE sortyard.role_binding SET doc = jsonb_set(doc, '{role}', '\"viewer\"')"
            " WHERE id = 'rb-glass'"
        )
    session = api.call("GET", "/v1/session", token=token)
    assert session.status == 200, session.body
    assert session.body["role"] == "viewer"
    api.insert("decision", decision("dec-glass2", "proj-a"))
    assert answer(api, "dec-glass2", token).status == 403

    # The value is never readable again: only its hash is stored, and no record holds it.
    with api.db() as conn:
        stored = conn.execute(
            "SELECT token_sha256, break_glass, on_behalf_of FROM sortyard.api_token"
            " WHERE role_binding_id = 'rb-glass'"
        ).fetchall()
    assert stored == [(auth.hash_token(token), True, {"kind": "human", "id": "jo-oncall"})]
    for table in ("api_token", "audit_log", "event"):
        assert token not in text_of(api, table), table


@requires_postgres
def test_case_2_issuance_is_refused_without_a_human_for_a_disabled_operator_or_unnamed_project(
    api: Api,
) -> None:
    """CASE 2. No accountable human, a disabled operator, a project binding without its
    project: refused, and no token is stored."""
    api.insert("operator", operator("op-refused"))
    api.insert("role_binding", role_binding("rb-refused", "operator", "op-refused", "operator"))
    for body in ({}, {"on_behalf_of": ""}, {"on_behalf_of": "   "}, {"on_behalf_of": None}):
        reply = issue_operator(api, "rb-refused", body)
        assert reply.status == 422, (body, reply.body)
        assert "token" not in (reply.body or {})
    assert token_count(api, "rb-refused") == 0

    api.insert("operator", {**operator("op-off"), "state": "disabled"})
    api.insert("role_binding", role_binding("rb-off", "operator", "op-off", "operator"))
    reply = issue_operator(api, "rb-off", {"on_behalf_of": "jo-oncall"})
    assert reply.status == 422, reply.body
    assert "disabled" in reply.body["detail"]
    assert token_count(api, "rb-off") == 0

    api.insert(
        "role_binding",
        {**role_binding("rb-noproj", "operator", "op-refused", "operator"), "scope": UNNAMED},
    )
    reply = issue_operator(api, "rb-noproj", {"on_behalf_of": "jo-oncall"})
    assert reply.status == 422, reply.body
    assert "names no project" in reply.body["detail"]
    assert token_count(api, "rb-noproj") == 0

    # A service account's binding gets no operator token either.
    reply = issue_operator(api, "rb-sensor", {"on_behalf_of": "jo-oncall"})
    assert reply.status == 409, reply.body
    with api.db() as conn:
        row = conn.execute(
            "SELECT count(*) FROM sortyard.api_token WHERE role_binding_id = 'rb-sensor'"
            " AND break_glass"
        ).fetchone()
    assert row == (0,)


@requires_postgres
def test_case_3_a_non_admin_is_refused_and_the_issue_is_audited_without_the_token(
    api: Api,
) -> None:
    """CASE 3. A non-admin is 403; an admin's issue is audited, without the token's value."""
    api.insert("operator", operator("op-audit"))
    api.insert("role_binding", role_binding("rb-audit", "operator", "op-audit", "viewer"))
    for role in ("operator", "viewer", "filer", "conductor", "sensor"):
        reply = issue_operator(api, "rb-audit", {"on_behalf_of": "jo-oncall"}, role)
        assert reply.status == 403, (role, reply.body)
    assert token_count(api, "rb-audit") == 0

    issued = issue_operator(api, "rb-audit", {"on_behalf_of": "jo-oncall"})
    assert issued.status == 201, issued.body
    token, token_id = issued.body["token"], issued.body["token_id"]
    with api.db() as conn:
        rows = conn.execute(
            "SELECT doc FROM sortyard.audit_log WHERE doc -> 'object' ->> 'kind' = 'api_token'"
            " AND doc -> 'object' ->> 'id' = %s",
            [token_id],
        ).fetchall()
    assert len(rows) == 1
    entry = rows[0][0]
    assert entry["action"] == "create"
    assert entry["actor"] == {"kind": "operator", "id": "op-admin"}
    assert entry["after"]["role_binding_id"] == "rb-audit"
    assert entry["after"]["on_behalf_of"] == {"kind": "human", "id": "jo-oncall"}
    assert entry["after"]["break_glass"] is True
    assert token not in str(entry)
    assert auth.hash_token(token) not in str(entry)


#: Full names as a caller passes them: spaces, an apostrophe, non-ASCII letters, and the
#: longest name accepted (200 characters). Every one is the on_behalf_of.id of what the token does.
FULL_NAMES = ("Jo Smith", "Zoë Ødegård-O'Brien", "Łukasz 김민준", "A" + " b" * 99 + "c")


@requires_postgres
@pytest.mark.parametrize("name", FULL_NAMES)
def test_a_full_name_on_behalf_of_is_published_as_a_valid_event_and_audit_entry(
    api: Api, name: str
) -> None:
    """The accountable human is named as a person writes their name. The token's actions are
    read back through listEvents and streamEvents, and every Event and AuditLog entry naming
    the human matches its published schema (event.schema.json, audit-log.schema.json)."""
    assert len(FULL_NAMES[-1]) == auth.MAX_ON_BEHALF_OF
    n = FULL_NAMES.index(name)
    api.insert("operator", operator(f"op-named-{n}"))
    api.insert(
        "role_binding", role_binding(f"rb-named-{n}", "operator", f"op-named-{n}", "operator")
    )
    api.insert("decision", decision(f"dec-named-{n}", "proj-a"))
    issued = issue_operator(api, f"rb-named-{n}", {"on_behalf_of": name})
    assert issued.status == 201, issued.body
    check_response("issueOperatorToken", issued)
    party = {"kind": "human", "id": name}
    assert issued.body["on_behalf_of"] == party
    assert answer(api, f"dec-named-{n}", issued.body["token"]).status == 200

    def valid(stem: str, doc: Any) -> None:
        uri = f"https://sortyard.ai/spec/{stem}.schema.json"
        jsonschema.Draft202012Validator({"$ref": uri}, registry=REGISTRY).validate(doc)

    listed = api.call("GET", f"/v1/workspaces/{WS}/events?limit=500", "viewer")
    assert listed.status == 200, listed.body
    check_response("listEvents", listed)
    named = [e for e in listed.body["items"] if e.get("on_behalf_of") == party]
    assert named, listed.body
    assert all(e["facts"].get("break_glass") is True for e in named)

    streamed = api.call("GET", f"/v1/workspaces/{WS}/events/stream?after_seq=0", "notifier")
    assert streamed.status == 200
    check_response("streamEvents", streamed)
    frames = [
        json.loads(f.split("\n")[1].removeprefix("data: "))
        for f in streamed.body.split("\n\n")
        if f.startswith("id: ")
    ]
    in_stream = [e for e in frames if e.get("on_behalf_of") == party]
    assert in_stream
    for event in in_stream:
        valid("event", event)

    with api.db() as conn:
        audited = [
            r[0]
            for r in conn.execute(
                "SELECT doc FROM sortyard.audit_log WHERE doc -> 'on_behalf_of' ->> 'id' = %s",
                [name],
            ).fetchall()
        ]
    assert audited
    for entry in audited:
        valid("audit-log", entry)


@requires_postgres
@pytest.mark.parametrize("name", ["\t \n", "x" * (auth.MAX_ON_BEHALF_OF + 1)])
def test_a_blank_or_overlong_name_is_refused_by_the_api_and_the_cli_alike(
    api: Api, name: str
) -> None:
    """Every path that issues an operator token names its human under one rule: a blank or
    overlong name is refused (422 through the API, an error from the CLI's issuer) and no
    token is stored."""
    rb = f"rb-long-{len(name)}"
    api.insert("operator", operator(f"op-long-{len(name)}"))
    api.insert("role_binding", role_binding(rb, "operator", f"op-long-{len(name)}", "operator"))
    reply = issue_operator(api, rb, {"on_behalf_of": name})
    assert reply.status == 422, reply.body
    with api.db() as conn, pytest.raises(ValueError):
        auth.issue_operator_token(conn, rb, on_behalf_of=name)
    assert token_count(api, rb) == 0
