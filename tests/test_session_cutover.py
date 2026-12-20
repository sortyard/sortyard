"""The session cutover (SY-DEC-028 build entry 8, as narrowed by entry 6 and the I114 amendment;
SORTYARD-319).

People reach protected API routes only through a signed-in session or a named break-glass
operator token:

- a session whose row has no second factor asserted and no waiver recorded is refused (401); one
  recorded under the I114 waiver is accepted; expired and revoked sessions stay refused;
- a human-role token row that is not break-glass, or names no ``on_behalf_of`` (an ordinary
  operator token from before entry 6), is refused (401) whatever its role;
- tokens from ``issue_operator_token`` and renewed through ``renewSession`` are break-glass and
  keep working; service-account tokens are unchanged; a signed-in member's project scope still
  confines it (SY-DEC-021).

CASES 1 to 9 go through the real API service over HTTP, on a real Postgres, with the token and
session rows written in the test database.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterator
from typing import Any

import pytest

from sortyard import principals as p
from sortyard.api import auth
from sortyard.auth.ports import Assertion, Principal, SecondFactor
from tests.api_harness import OPERATOR_BINDINGS, WS, Api, running_api
from tests.pg import requires_postgres

pytestmark = requires_postgres

SPEC = {
    "outcome": "the backlog holds an entry",
    "runner": "local-agent",
    "acceptance": [{"test": "tests/test_session_cutover.py", "name": "it is created"}],
}
LIST = f"/v1/workspaces/{WS}/projects/proj-a/backlog"


def assertion(subject: str) -> Assertion:
    now = dt.datetime.now(dt.UTC)
    return Assertion(
        principal=Principal(issuer="https://idp.test/", subject=subject),
        second_factor=SecondFactor(asserted=True, method="otp", at=now, source="claim"),
        issued_at=now,
        expires_at=now + dt.timedelta(hours=1),
    )


@pytest.fixture(scope="module")
def api() -> Iterator[Api]:
    yield from running_api()


def sign_in(api: Api, subject: str, role: str = "member", project: str | None = None) -> str:
    """A member of the workspace signed in with a second factor asserted: the session token."""
    with api.db() as conn:
        pid = p.ensure_principal(conn, "https://idp.test/", subject)
        p.add_member(
            conn, WS, pid, role, actor={"kind": "system", "id": "boot"}, project_scope=project
        )
        return p.start_session(conn, WS, assertion(subject)).token


def without_check(api: Api, table: str, constraint: str, update: str, args: list[Any]) -> None:
    """Rewrite a row as only the database's past (or a hand edit) can leave it: the check is
    dropped, the row rewritten, and the check put back as it was (NOT VALID, sparing the row)."""
    with api.db() as conn, conn.transaction():
        found = conn.execute(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = %s",
            [constraint],
        ).fetchone()
        assert found is not None
        conn.execute(f"ALTER TABLE sortyard.{table} DROP CONSTRAINT {constraint}")
        conn.execute(update, args)
        definition = found[0] if "NOT VALID" in found[0] else found[0] + " NOT VALID"
        conn.execute(f"ALTER TABLE sortyard.{table} ADD CONSTRAINT {constraint} {definition}")


def entry(eid: str, project_id: str = "proj-a") -> dict[str, Any]:
    return {"id": eid, "project_id": project_id, "title": f"Entry {eid}", "spec": SPEC}


def create(api: Api, token: str, eid: str, project_id: str = "proj-a") -> int:
    body = entry(eid, project_id)
    return api.call("POST", f"/v1/workspaces/{WS}/backlog", body=body, token=token).status


def test_case_1_a_session_with_a_second_factor_reaches_protected_routes(api: Api) -> None:
    token = sign_in(api, "case1")
    assert create(api, token, "bl-case1") == 201
    got = api.call("GET", f"/v1/workspaces/{WS}/backlog/bl-case1", token=token)
    assert got.status == 200, got.body
    listed = api.call("GET", LIST, token=token)
    assert listed.status == 200, listed.body


def test_case_2_a_session_with_no_second_factor_and_no_waiver_is_refused(api: Api) -> None:
    token = sign_in(api, "case2")
    assert api.call("GET", LIST, token=token).status == 200
    without_check(
        api,
        "principal_session",
        "principal_session_second_factor",
        "UPDATE sortyard.principal_session SET second_factor_asserted = false,"
        " second_factor_waiver = NULL WHERE token_sha256 = encode(sha256(%s::bytea), 'hex')",
        [token.encode()],
    )
    with api.db() as conn:
        row = conn.execute(
            "SELECT second_factor_asserted, second_factor_waiver FROM sortyard.principal_session"
            " s JOIN sortyard.workspace_member m USING (workspace_id, principal_id)"
            " WHERE s.token_sha256 = encode(sha256(%s::bytea), 'hex')",
            [token.encode()],
        ).fetchone()
    assert row == (False, None)
    assert api.call("GET", LIST, token=token).status == 401
    assert api.call("GET", f"/v1/workspaces/{WS}/backlog/bl-case1", token=token).status == 401
    assert create(api, token, "bl-case2") == 401


def test_case_3_a_session_under_the_i114_waiver_is_accepted(api: Api) -> None:
    token = sign_in(api, "case3")
    with api.db() as conn:
        conn.execute(
            "UPDATE sortyard.principal_session SET second_factor_asserted = false,"
            " second_factor_waiver = 'issuer cannot evidence a second factor (I114)'"
            " WHERE token_sha256 = encode(sha256(%s::bytea), 'hex')",
            [token.encode()],
        )
    assert api.call("GET", LIST, token=token).status == 200
    assert create(api, token, "bl-case3") == 201


def test_case_4_expired_and_revoked_sessions_are_refused(api: Api) -> None:
    expired = sign_in(api, "case4-expired")
    revoked = sign_in(api, "case4-revoked")
    for token in (expired, revoked):
        assert api.call("GET", LIST, token=token).status == 200
    with api.db() as conn:
        conn.execute(
            "UPDATE sortyard.principal_session SET expires_at = now() - interval '1 second'"
            " WHERE token_sha256 = encode(sha256(%s::bytea), 'hex')",
            [expired.encode()],
        )
        assert p.revoke_session(conn, revoked)
    for token in (expired, revoked):
        assert api.call("GET", LIST, token=token).status == 401


@pytest.mark.parametrize("role", ["admin", "operator", "viewer", "filer"])
def test_case_5_an_ordinary_human_token_from_before_entry_6_is_refused(api: Api, role: str) -> None:
    with api.db() as conn:
        issued = auth.issue_operator_token(conn, OPERATOR_BINDINGS[role]["id"], on_behalf_of="x")
    assert api.call("GET", LIST, token=issued.token).status == 200
    without_check(
        api,
        "api_token",
        "operator_token_names_a_human",
        "UPDATE sortyard.api_token SET break_glass = false, on_behalf_of = NULL WHERE id = %s",
        [issued.token_id],
    )
    with api.db() as conn:
        row = conn.execute(
            "SELECT role, break_glass, on_behalf_of FROM sortyard.api_token WHERE id = %s",
            [issued.token_id],
        ).fetchone()
    assert row == (role, False, None)
    assert api.call("GET", LIST, token=issued.token).status == 401
    assert api.call("GET", "/v1/session", token=issued.token).status == 401


def test_case_6_an_issued_operator_token_works_and_its_mutation_is_break_glass_and_named(
    api: Api,
) -> None:
    with api.db() as conn:
        token = auth.issue_operator_token(conn, "rb-operator", on_behalf_of="dana").token
    assert api.call("GET", LIST, token=token).status == 200
    assert create(api, token, "bl-case6") == 201
    with api.db() as conn:
        rows = conn.execute(
            "SELECT doc FROM sortyard.audit_log WHERE doc -> 'object' ->> 'kind' = 'backlog_entry'"
            " AND doc -> 'object' ->> 'id' = 'bl-case6' AND doc ->> 'action' = 'create'"
        ).fetchall()
    assert len(rows) == 1, rows
    audit = rows[0][0]
    assert audit.get("break_glass") is True
    assert audit.get("on_behalf_of") == {"kind": "human", "id": "dana"}


def test_case_7_a_renewed_filer_token_keeps_working(api: Api) -> None:
    with api.db() as conn:
        token = auth.issue_operator_token(conn, "rb-filer", on_behalf_of="fran").token
    renewed = api.call("POST", "/v1/session/renew", token=token)
    assert renewed.status == 201, renewed.body
    fresh = renewed.body["token"]
    assert api.call("GET", LIST, token=fresh).status == 200
    assert create(api, fresh, "bl-case7") == 201
    with api.db() as conn:
        row = conn.execute(
            "SELECT break_glass, on_behalf_of FROM sortyard.api_token WHERE token_sha256 = %s",
            [auth.hash_token(fresh)],
        ).fetchone()
    assert row == (True, {"kind": "human", "id": "fran"})


def test_case_8_service_account_tokens_still_reach_their_routes(api: Api) -> None:
    listed = api.call("GET", LIST, "conductor")
    assert listed.status == 200, listed.body
    alert = {
        "id": "alert-case8",
        "workspace_id": WS,
        "kind": "sensor_finding",
        "summary": "walk found a broken link",
        "subject": {"kind": "project", "ref": "proj-a"},
        "state": "open",
        "detected_at": "2026-12-14T00:00:00Z",
    }
    filed = api.ws("POST", "/alerts", "sensor", alert)
    assert filed.status == 201, filed.body


def test_case_9_a_member_scoped_to_project_a_cannot_create_in_project_b(api: Api) -> None:
    token = sign_in(api, "case9", project="proj-a")
    assert create(api, token, "bl-case9-a", "proj-a") == 201
    assert create(api, token, "bl-case9-b", "proj-b") == 403
    with api.db() as conn:
        assert (
            conn.execute("SELECT 1 FROM sortyard.backlog_entry WHERE id = 'bl-case9-b'").fetchone()
            is None
        )
