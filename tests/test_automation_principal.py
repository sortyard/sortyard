"""Acceptance (sy-automation-principal; lead decision 2026-12-09): automation has its own machine
principal, declared in the workspace's bootstrap file; its token acts on its own behalf, the runs
of the items it admits are bound to it, and their credential use, push and report are audited
under it.

One test per CASE of the spec. The workspace is declared as a deployment declares it
(`sortyard-api --bootstrap FILE`, then `--issue-operator-token` for the machine principal's
binding), every call goes through the API service over HTTP, admissions reach a real engine
(tests/test_bootstrap.py), and CASE 3 runs its item through the kernel service on the strict
GitHub, cluster and engine fakes of tests/runtime_harness.py (tests/test_two_party_audit_runs.py).
"""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import pathlib
from collections.abc import Callable, Iterator
from typing import Any
from urllib.parse import urlsplit

import pytest

from sortyard import principals as p
from sortyard.api import auth, bootstrap, handlers
from sortyard.engine.blocking import BlockingEngine
from sortyard.engine.testing import local_engine
from sortyard.kernel.item import start_item
from sortyard.kernel.states import StateTable
from tests.api_harness import Api
from tests.pg import migrated_database, requires_postgres
from tests.test_bootstrap import (
    WORKSPACE,
    WS,
    Deployment,
    binding,
    item,
    operator,
    project,
)
from tests.test_credential_precedence import _signed_in
from tests.worker_harness import LANE

MACHINE = "principal:sortyard-automation"
MACHINE_BINDING = "rb-sortyard-automation"
MACHINE_DECLARED = f"""
[[machine_principals]]
id = "{MACHINE}"
display_name = "Sortyard automation"
role_binding = "{MACHINE_BINDING}"
"""
#: A workspace with a project, an admin operator, a plain operator, and the machine principal.
DECLARED = (
    WORKSPACE
    + project()
    + operator("op-admin")
    + operator("op-plain")
    + binding("rb-admin", "op-admin", "admin")
    + binding("rb-plain", "op-plain", "operator")
    + MACHINE_DECLARED
)
ON_ITS_OWN_BEHALF = {"kind": "principal", "id": MACHINE}
LEGACY = {"kind": "legacy_operator", "id": "legacy_operator"}
IDENTITY_HEADER = "X-Sortyard-Acting-Identity"


@pytest.fixture
def deployment(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Iterator[Deployment]:
    """A migrated, empty database and `sortyard-api` configured for it (tests/test_bootstrap.py)."""
    for database in migrated_database():
        for name, value in {
            "SORTYARD_DATABASE_HOST": os.environ["PGHOST"],
            "SORTYARD_DATABASE_PORT": os.environ.get("PGPORT", "5432"),
            "SORTYARD_DATABASE_NAME": database.name,
        }.items():
            monkeypatch.setenv(name, value)
        yield Deployment(database.name, tmp_path, capsys)


def _declared(deployment: Deployment) -> str:
    """The workspace bootstrapped from DECLARED, and the machine principal's token."""
    code, _, err = deployment.bootstrap(DECLARED)
    assert code == 0, err
    return deployment.token(MACHINE_BINDING)


def _with_kernel(deployment: Deployment, body: Callable[[Api], None]) -> None:
    """``body`` against the API service on the deployment, its admissions started on a real
    engine (its development server)."""

    async def scenario() -> None:
        async with local_engine() as local:
            blocking = BlockingEngine(local.target)

            def start(tenant: str, iid: str, risk_tier: str, table: StateTable) -> None:
                blocking.call(
                    lambda e: start_item(e, iid, tenant=tenant, risk_tier=risk_tier, table=table)
                )

            try:
                with deployment.serving(handlers.Kernel({LANE.name: LANE}, start)) as api:
                    body(api)
            finally:
                blocking.close()

    asyncio.run(scenario())


def _audit(deployment: Deployment, **match: Any) -> list[dict[str, Any]]:
    """The workspace's AuditLog entries whose fields hold ``match`` (JSON containment)."""
    with deployment.connect() as conn:
        rows = conn.execute(
            "SELECT doc FROM sortyard.audit_log WHERE workspace_id = %s AND doc @> %s::jsonb"
            " ORDER BY recorded_at, id",
            [WS, json.dumps(match)],
        ).fetchall()
    return [row[0] for row in rows]


def _call(api: Api, method: str, path: str, token: str, headers: dict[str, str]) -> Any:
    """One request with extra headers (an acting identity's)."""
    url = urlsplit(f"{api.base}{path}")
    conn = http.client.HTTPConnection(url.hostname or "localhost", url.port, timeout=10)
    try:
        conn.request(
            method,
            url.path,
            body=json.dumps(item("ITEM-AS")).encode() if method == "POST" else None,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                **headers,
            },
        )
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read() or b"null")
    finally:
        conn.close()


@requires_postgres
def test_case_1_bootstrap_declares_the_machine_principal_once_and_the_api_lists_it(
    deployment: Deployment,
) -> None:
    """CASE 1: bootstrapping a workspace that declares a machine principal creates it once
    (principal kind machine; member, role member); bootstrapping again changes nothing; the
    API lists it as a member, distinct from every human principal."""
    code, lines, err = deployment.bootstrap(DECLARED)
    assert code == 0, err
    assert {
        f"created principal {MACHINE} (machine)",
        f"created workspace_member {MACHINE} (member)",
        f"created role_binding {MACHINE_BINDING} (operator for operator {MACHINE},"
        " scope workspace)",
    } <= set(lines)

    def stored() -> tuple[Any, ...]:
        with deployment.connect() as conn:
            return (
                conn.execute(
                    "SELECT to_jsonb(t)::text FROM sortyard.principal AS t ORDER BY 1"
                ).fetchall(),
                conn.execute(
                    "SELECT to_jsonb(t)::text FROM sortyard.workspace_member AS t ORDER BY 1"
                ).fetchall(),
                deployment.rows(),
            )

    with deployment.connect() as conn:
        kind = conn.execute(
            "SELECT p.kind, m.principal_kind, m.role, m.project_scope FROM sortyard.principal p"
            " JOIN sortyard.workspace_member m ON m.principal_id = p.id WHERE p.id = %s",
            [MACHINE],
        ).fetchall()
    assert kind == [("machine", "machine", "member", None)]
    before = stored()

    # Again: nothing is created, nothing changes.
    code, again, err = deployment.bootstrap(DECLARED)
    assert code == 0, err
    assert again and all(line.startswith("unchanged ") for line in again), again
    assert {f"unchanged principal {MACHINE}", f"unchanged workspace_member {MACHINE}"} <= set(again)
    assert stored() == before

    # A person of the workspace, signed in; the machine principal's token lists both members.
    olivia, _ = _signed_in(deployment, "olivia", "owner", WS)
    token = deployment.token(MACHINE_BINDING)
    with deployment.serving() as api:
        listed = api.call("GET", f"/v1/workspaces/{WS}/members", token=token)
    assert listed.status == 200, listed.body
    assert {m["principal_id"]: (m["principal_kind"], m["role"]) for m in listed.body["items"]} == {
        MACHINE: ("machine", "member"),
        olivia: ("human", "owner"),
    }

    settled = stored()
    # What it is declared as is never overwritten, and a person's principal is never taken
    # over as a machine one (so no token of a person is reached this way).
    renamed = DECLARED.replace('"Sortyard automation"', '"Someone else"')
    code, _, err = deployment.bootstrap(renamed)
    assert code == 1 and f"principal {MACHINE} exists with different content" in err, err
    code, _, err = deployment.bootstrap(DECLARED.replace(MACHINE, olivia))
    assert code == 1 and f"principal {olivia} exists with different content" in err, err
    assert "differs in: display_name, issuer, kind, subject" in err, err
    # Its binding is its entry's alone: no [[role_bindings]] entry grants it anything else.
    widened = DECLARED + binding("rb-wider", MACHINE, "admin")
    code, _, err = deployment.bootstrap(widened)
    assert code == 1 and "a machine principal's binding is its" in err, err
    assert stored() == settled


@requires_postgres
def test_case_2_a_machine_token_admission_is_on_the_machine_principals_own_behalf(
    deployment: Deployment,
) -> None:
    """CASE 2: through the API with the machine principal's token, an admission's AuditLog
    entry names the machine principal as actor and as on_behalf_of; no call with that token is
    recorded on behalf of a person or the legacy operator."""
    token = _declared(deployment)
    _signed_in(deployment, "olivia", "owner", WS)

    def body(api: Api) -> None:
        session = api.call("GET", "/v1/session", token=token)
        assert session.status == 200, session.body
        assert (session.body["actor"], session.body["role"]) == (
            {"kind": "operator", "id": MACHINE},
            "operator",
        )
        items = f"/v1/workspaces/{WS}/items"
        admitted = api.call("POST", items, body=item("ITEM-M"), token=token)
        assert admitted.status == 201, admitted.body
        # A protected read is audited too, with both parties.
        assert api.call("GET", f"{items}/ITEM-M", token=token).status == 200

    _with_kernel(deployment, body)
    actor = {"kind": "operator", "id": MACHINE}
    (admission,) = _audit(deployment, action="create", object={"kind": "item", "id": "ITEM-M"})
    assert (admission["actor"], admission["on_behalf_of"]) == (actor, ON_ITS_OWN_BEHALF)
    assert admission.get("acting_identity_id") is None
    by_it = _audit(deployment, actor=actor)
    assert {entry["action"] for entry in by_it} >= {"create", "read"}
    assert all(entry["on_behalf_of"] == ON_ITS_OWN_BEHALF for entry in by_it), by_it


@requires_postgres
def test_case_3_its_items_runs_bind_to_it_and_their_credential_use_is_audited_under_it(
    tmp_path: Any,
) -> None:
    """CASE 3: an item the machine principal admits, run through the real kernel and the strict
    cluster fake: its build run is bound to the machine principal, its Job gets the credential
    the run resolved to (no personal one: the workspace's shared one), and the AuditLog holds
    its `use` entry (by id and scope, never the value) and the push and report entries, each on
    behalf of the machine principal."""
    from tests.test_credential_precedence import _admit, _first, _flow, _people, _shared
    from tests.test_two_party_audit_runs import (
        WORKFLOW,
        _moves,
        _parties,
        _principal,
        _used,
        _worker_did,
    )

    tokens: dict[str, str] = {}

    def flow(w: Any) -> list[str]:
        olivia = _people(w, ("olivia", "owner"))["olivia"][1]
        _shared(w, olivia, "claude", "subscription", "team")
        _shared(w, olivia, "codex", "subscription", "team")
        with w.connect() as conn:
            stored = conn.execute(
                "SELECT doc FROM sortyard.workspace WHERE id = %s", ["ws-a"]
            ).fetchone()
            assert stored is not None
            declared = "[workspace]\n" + "".join(
                f"{key} = {json.dumps(value)}\n" for key, value in stored[0].items()
            )
            parsed = bootstrap.parse(declared + MACHINE_DECLARED, stored[0]["installation_id"])
            bootstrap.apply(conn, parsed, {})
            tokens["machine"] = auth.issue_operator_token(conn, MACHINE_BINDING).token
            conn.commit()
        return [_admit(w, tokens["machine"], "AUTO-1")]

    def check(w: Any) -> None:
        token = tokens["machine"]
        build = _first(w, token, "AUTO-1")
        assert (build["principal_id"], build["acting_identity_id"]) == (MACHINE, None)
        assert build["bound_by"] == "start"
        assert (build["credential_id"], build["credential_scope"]) == (
            "byos/claude/team",
            "workspace",
        )
        push, report = _worker_did(w, "AUTO-1", MACHINE, None, build, pushed=True)
        assert push["after"]["head"] and report["after"]["outcome"] == "built"
        _used(w, "AUTO-1", MACHINE, None, build, "byos/claude/team")
        (entered,) = _moves(w, "AUTO-1", entered="building")
        assert _parties(entered) == (WORKFLOW, _principal(MACHINE), None, build["id"])

    _flow(tmp_path, [flow], check, until=("building", "reviewing"), stored=True)


@requires_postgres
def test_case_4_the_machine_principal_is_refused_admin_shared_credentials_identities_and_others(
    deployment: Deployment,
) -> None:
    """CASE 4: the machine principal is refused (403, naming the role or right it lacks) an
    admin operation, writing, rotating or removing a shared credential (and a subscription
    sign-in, which writes one), acting through any acting identity, and reading another
    principal's personal credentials."""
    token = _declared(deployment)
    alice, _ = _signed_in(deployment, "alice", "member", WS)
    with deployment.connect() as conn:
        member = p.member(conn, WS, alice)
        assert member is not None
        identity = p.create_identity(conn, member, "agent", "alice-agent", member.rights)
        conn.commit()
    ws = f"/v1/workspaces/{WS}"

    with deployment.serving() as api:

        def refused(method: str, rest: str, body: Any = None) -> dict[str, Any]:
            got = api.call(method, f"{ws}{rest}", body=body, token=token)
            assert got.status == 403, (rest, got.status, got.body)
            return dict(got.body)

        # An admin operation: the matrix refuses the role it acts with (its membership's).
        grant = {
            "id": "rb-grab",
            "workspace_id": WS,
            "principal": {"kind": "operator", "id": MACHINE},
            "role": "admin",
            "scope": {"kind": "workspace"},
        }
        said = refused("POST", "/role-bindings", grant)
        assert said["reason_code"] == "role" and "'operator'" in said["detail"], said
        # A shared credential: written (added), rotated, removed (a subscription and a key).
        files = {"files": {"CLAUDE_CODE_OAUTH_TOKEN": "x"}}
        for body in (files, {**files, "revision": 1}):
            said = refused("PUT", "/credentials/byos/claude/team", body)
            assert said["reason_code"] == "role", said
        said = refused("DELETE", "/credentials/byos/claude/team?revision=1")
        assert said["reason_code"] == "role", said
        assert "credential.shared.write" in said["detail"], said
        said = refused("DELETE", "/credentials/byok/anthropic/team?revision=1")
        assert said["reason_code"] == "role", said
        # A subscription sign-in writes a shared credential: refused by the same right.
        said = refused("POST", "/credentials/byos/codex/sign-in", {"name": "team"})
        assert said["reason_code"] == "role" and "credential.shared.write" in said["detail"]
        # Another principal's personal credentials.
        said = refused("GET", f"/principals/{alice}/credentials")
        assert said["reason_code"] == "not_owner", said

        # An acting identity: neither another principal's nor any at all.
        for named in (identity.id, "identity-none"):
            status, said = _call(api, "POST", f"{ws}/items", token, {IDENTITY_HEADER: named})
            assert status == 403 and said["reason_code"] == "identity", said

        # Nothing it was refused left a write behind.
        with deployment.connect() as conn:
            assert conn.execute(
                "SELECT count(*) FROM sortyard.role_binding WHERE id = 'rb-grab'"
            ).fetchone() == (0,)
        # Its own personal credentials are its own (a member's right), and its own alone.
        own = api.call("GET", f"{ws}/principals/{MACHINE}/credentials", token=token)
        assert own.status != 403, own.body
    # Every token it could be issued acts with role member's rights, never an admin's: a
    # binding that would widen it is refused at issuance and at each request.
    with deployment.connect() as conn:
        conn.execute(
            "UPDATE sortyard.role_binding SET doc = jsonb_set(doc, '{role}', '\"admin\"')"
            " WHERE id = %s",
            [MACHINE_BINDING],
        )
        conn.commit()
    code, _, err = deployment.run("--issue-operator-token", MACHINE_BINDING)
    assert code == 1 and "machine principal" in err, err
    with deployment.serving() as api:
        assert api.call("GET", "/v1/session", token=token).status == 401


@requires_postgres
def test_case_5_persons_and_plain_operator_tokens_behave_as_today(
    deployment: Deployment,
) -> None:
    """CASE 5: beside a machine principal, a person's session is on the person's behalf, an
    acting identity's on its principal's, and an operator token that does not name the machine
    principal on the legacy operator's, as today; an operator binding naming a person's
    principal id is never on that person's behalf."""
    _declared(deployment)
    alice, session = _signed_in(deployment, "alice", "member", WS)
    with deployment.connect() as conn:
        member = p.member(conn, WS, alice)
        assert member is not None
        identity = p.create_identity(conn, member, "agent", "alice-agent", member.rights)
        conn.commit()
    plain = deployment.token("rb-plain")
    admin = deployment.token("rb-admin")
    items = f"/v1/workspaces/{WS}/items"

    def body(api: Api) -> None:
        # An admin binds a person's principal id as an operator: a legacy operator token.
        grant = {
            "id": "rb-alice-id",
            "workspace_id": WS,
            "principal": {"kind": "operator", "id": alice},
            "role": "operator",
            "scope": {"kind": "workspace"},
        }
        made = api.call("POST", f"/v1/workspaces/{WS}/role-bindings", body=grant, token=admin)
        assert made.status == 201, made.body
        as_alice_id = deployment.token("rb-alice-id")
        for iid, token in (("ITEM-P", plain), ("ITEM-S", session), ("ITEM-B", as_alice_id)):
            admitted = api.call("POST", items, body=item(iid), token=token)
            assert admitted.status == 201, (iid, admitted.body)
        status, said = _call(api, "POST", items, session, {IDENTITY_HEADER: identity.id})
        assert status == 201, said

    _with_kernel(deployment, body)

    def admitted_by(iid: str) -> tuple[Any, Any]:
        (entry,) = _audit(deployment, action="create", object={"kind": "item", "id": iid})
        return entry["actor"], entry["on_behalf_of"]

    person = {"kind": "principal", "id": alice}
    assert admitted_by("ITEM-P") == ({"kind": "operator", "id": "op-plain"}, LEGACY)
    assert admitted_by("ITEM-S") == ({"kind": "operator", "id": alice}, person)
    assert admitted_by("ITEM-AS") == ({"kind": "identity", "id": identity.id}, person)
    assert admitted_by("ITEM-B") == ({"kind": "operator", "id": alice}, LEGACY)
    # Nothing but the machine principal's own token is on the machine principal's behalf.
    assert _audit(deployment, on_behalf_of=ON_ITS_OWN_BEHALF) == []
