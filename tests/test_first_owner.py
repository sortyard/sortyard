"""Acceptance (SY-DEC-028 (4).3, build entry 6 `sy-bootstrap-first-owner`): operator tokens are
the interim bootstrap and break-glass credential, each names the accountable human it is issued
for (`--on-behalf-of`, required) and is flagged `break_glass`, and `sortyard auth whoami` prints
the identity a caller authenticated as (the values first-owner redemption compares).

The four cases, proved end to end:
1. `--issue-operator-token` WITHOUT `--on-behalf-of` is refused at issue, before any row is
   written (the CLI and the function both refuse).
2. A break-glass operator token's action records `break_glass: true` and names its human in the
   AuditLog entry (and the ledger Event).
3. A service-account token still issues with no `--on-behalf-of` (it is not an operator token;
   its attribution comes from the run or the system principal).
4. `sortyard auth whoami` prints the caller's workspace, role and actor, and, for a signed-in
   person, the issuer, subject and email first-owner redemption compares.
"""

from __future__ import annotations

import datetime as dt
import io
from collections.abc import Iterator
from typing import Any

import pytest

from sortyard import principals as p
from sortyard.api import auth, store
from sortyard.auth.ports import Assertion, Principal, SecondFactor
from sortyard.services import cli
from tests.api_harness import WS, Api, running_api
from tests.pg import requires_postgres

pytestmark = requires_postgres

ISSUER = "https://idp.first-owner.test/"


def assertion(subject: str, email: str | None = None, verified: bool = False) -> Assertion:
    now = dt.datetime.now(dt.UTC)
    return Assertion(
        principal=Principal(issuer=ISSUER, subject=subject, email=email, email_verified=verified),
        second_factor=SecondFactor(asserted=True, method="otp", at=now, source="claim"),
        issued_at=now,
        expires_at=now + dt.timedelta(hours=1),
    )


@pytest.fixture(scope="module")
def api() -> Iterator[Api]:
    yield from running_api()


# --- 0038: the database refuses an operator token that names no human ----------------------


def _the_release_before_0033s_insert(conn: Any, binding_id: str) -> tuple[str, str]:
    """6a41661's issue_operator_token, verbatim: no on_behalf_of, no break_glass. Returns the
    token id and the token."""
    import secrets

    from psycopg.types.json import Jsonb

    from sortyard.api import permissions

    row = conn.execute(
        "SELECT doc FROM sortyard.role_binding WHERE id = %s", [binding_id]
    ).fetchone()
    assert row is not None
    workspace_id, principal_doc, role = (
        row[0]["workspace_id"],
        row[0]["principal"],
        row[0]["role"],
    )
    token_id = store.new_id("tok")
    token = auth.TOKEN_PREFIX + secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO sortyard.api_token (id, token_sha256, workspace_id, role_binding_id,"
        " principal, role, capabilities, project_id, stage_run_id, issued_by, expires_at)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now() + interval '1 hour')",
        [
            token_id,
            auth.hash_token(token),
            workspace_id,
            binding_id,
            Jsonb(principal_doc),
            role,
            sorted(permissions.capabilities(role)),
            None,
            None,
            None,
        ],
    )
    return token_id, token


def test_the_release_before_0033s_operator_token_insert_is_refused(api: Api) -> None:
    """Every release a rollback can reach writes both columns, so 0038 brings the check back:
    the release before 0033's exact INSERT (an operator row with neither on_behalf_of nor
    break_glass) fails with a check violation naming operator_token_names_a_human, and no row
    is written."""
    import psycopg

    with api.db() as conn:
        before = conn.execute("SELECT count(*) FROM sortyard.api_token").fetchone()
        for binding_id in ("rb-operator", "rb-filer"):
            with pytest.raises(psycopg.errors.CheckViolation, match="operator_token_names_a_human"):
                _the_release_before_0033s_insert(conn, binding_id)
        after = conn.execute("SELECT count(*) FROM sortyard.api_token").fetchone()
    assert after == before  # nothing was written


def test_an_on_behalf_of_token_still_issues_and_authenticates_through_the_api(api: Api) -> None:
    """With the check back, `auth.issue_operator_token` with an on-behalf-of name still issues
    a break-glass token, and it authenticates on the running API."""
    with api.db() as conn:
        issued = auth.issue_operator_token(conn, "rb-operator", on_behalf_of="alice")
        row = conn.execute(
            "SELECT break_glass, on_behalf_of FROM sortyard.api_token WHERE id = %s",
            [issued.token_id],
        ).fetchone()
    assert row == (True, {"kind": "human", "id": "alice"})
    session = api.call("GET", "/v1/session", token=issued.token)
    assert session.status == 200, session.body
    assert session.body["role"] == "operator"


def test_a_filer_token_from_before_0033_still_renews_as_the_legacy_operator(api: Api) -> None:
    """A filer token written before 0033 (no on_behalf_of; the constraint is NOT VALID, so the
    row stays) still renews through the API: the fresh token is break-glass for the reserved
    legacy operator, and it authenticates."""
    # The database as it was before 0033: the old row is written with the check absent, then
    # the check comes back exactly as 0038 added it, sparing the row already there.
    with api.db() as conn, conn.transaction():
        check = conn.execute(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint"
            " WHERE conname = 'operator_token_names_a_human'"
        ).fetchone()
        assert check is not None and "NOT VALID" in check[0]
        conn.execute("ALTER TABLE sortyard.api_token DROP CONSTRAINT operator_token_names_a_human")
        old_id, old = _the_release_before_0033s_insert(conn, "rb-filer")
        conn.execute(
            "ALTER TABLE sortyard.api_token ADD CONSTRAINT operator_token_names_a_human " + check[0]
        )
    assert api.call("GET", "/v1/session", token=old).status == 200
    renewed = api.call("POST", "/v1/session/renew", token=old)
    assert renewed.status == 201, renewed.body
    new = renewed.body["token"]
    with api.db() as conn:
        row = conn.execute(
            "SELECT break_glass, on_behalf_of FROM sortyard.api_token WHERE token_sha256 = %s",
            [auth.hash_token(new)],
        ).fetchone()
        assert row == (True, dict(store.LEGACY_OPERATOR))
        # The old row was not rewritten.
        assert conn.execute(
            "SELECT break_glass, on_behalf_of FROM sortyard.api_token WHERE id = %s", [old_id]
        ).fetchone() == (False, None)
    assert api.call("GET", "/v1/session", token=new).status == 200


def test_a_service_account_row_naming_a_human_is_refused(api: Api) -> None:
    """A service-account token names no human: a row with on_behalf_of set is refused by the
    check (one that names none still issues, case 3 below)."""
    import psycopg

    with api.db() as conn:
        issued = auth.issue_service_account_token(
            conn,
            WS,
            "rb-sensor",
            {"agent_role": "sensor", "project_id": "proj-a"},
            issued_by={"kind": "operator", "id": "op-admin"},
        )
        with pytest.raises(psycopg.errors.CheckViolation, match="operator_token_names_a_human"):
            conn.execute(
                'UPDATE sortyard.api_token SET on_behalf_of = \'{"kind": "human",'
                ' "id": "alice"}\' WHERE id = %s',
                [issued.token_id],
            )
        row = conn.execute(
            "SELECT on_behalf_of FROM sortyard.api_token WHERE id = %s", [issued.token_id]
        ).fetchone()
    assert row == (None,)


# --- case 1: --on-behalf-of is required ---------------------------------------------------


def test_case_1_an_operator_token_without_on_behalf_of_is_refused_at_issue(api: Api) -> None:
    """The function refuses an operator token with no accountable human before any row is
    written; the token store is unchanged."""
    with api.db() as conn:
        before = conn.execute("SELECT count(*) FROM sortyard.api_token").fetchone()
        for empty in ("", "   "):
            with pytest.raises(ValueError, match="--on-behalf-of"):
                auth.issue_operator_token(conn, "rb-operator", on_behalf_of=empty)
        after = conn.execute("SELECT count(*) FROM sortyard.api_token").fetchone()
    assert after == before  # nothing was written


def test_case_1_the_cli_refuses_issuing_an_operator_token_without_on_behalf_of(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`sortyard-api --issue-operator-token RB` with no `--on-behalf-of` is a usage error (exit
    2), raised by the argument parser before the database is ever opened."""
    import psycopg

    from sortyard.services import api as api_service

    def no_connect(*_: object, **__: object) -> None:
        raise AssertionError("the database was opened for a refused issuance")

    monkeypatch.setattr(psycopg, "connect", no_connect)
    with pytest.raises(SystemExit) as stopped:
        api_service.main(["--issue-operator-token", "rb-operator"])
    assert stopped.value.code == 2
    assert "--on-behalf-of" in capsys.readouterr().err


# --- case 2: a break-glass action records break_glass -------------------------------------


def test_case_2_a_break_glass_operator_token_action_records_break_glass_in_the_audit_log(
    api: Api,
) -> None:
    """An operator token issued for a named human files a backlog entry; its AuditLog entry and
    ledger Event carry `break_glass: true` and the human as `on_behalf_of`."""
    with api.db() as conn:
        token = auth.issue_operator_token(conn, "rb-operator", on_behalf_of="jo-oncall").token
    body = {
        "id": "bl-break-glass",
        "project_id": "proj-a",
        "title": "Break glass",
        "spec": {
            "outcome": "o",
            "acceptance": [{"test": "tests/test_first_owner.py", "name": "n"}],
        },
    }
    answer = api.call("POST", f"/v1/workspaces/{WS}/backlog", token=token, body=body)
    assert answer.status == 201, answer.body
    with api.db() as conn:
        entry = conn.execute(
            "SELECT doc FROM sortyard.audit_log WHERE doc -> 'object' ->> 'id' = %s"
            " AND doc ->> 'action' = 'create'",
            ["bl-break-glass"],
        ).fetchone()
        assert entry is not None
        doc = entry[0]
        event = conn.execute(
            "SELECT doc FROM sortyard.event WHERE doc -> 'refs' ? %s",
            [f"audit-log:{doc['id']}"],
        ).fetchone()
    assert doc["on_behalf_of"] == {"kind": "human", "id": "jo-oncall"}
    assert doc["break_glass"] is True
    assert event is not None
    assert event[0]["on_behalf_of"] == {"kind": "human", "id": "jo-oncall"}
    assert event[0]["facts"]["break_glass"] is True


# --- case 3: a service-account token issues with no --on-behalf-of ------------------------


def test_case_3_a_service_account_token_issues_without_on_behalf_of(api: Api) -> None:
    """A service-account token is not an operator token: it issues with no `--on-behalf-of`, is
    not break-glass, and names no human (its attribution is the run's binding or the system
    principal)."""
    with api.db() as conn:
        issued = auth.issue_service_account_token(
            conn,
            WS,
            "rb-sensor",
            {"agent_role": "sensor", "project_id": "proj-a"},
            issued_by={"kind": "operator", "id": "op-admin"},
        )
        row = conn.execute(
            "SELECT break_glass, on_behalf_of FROM sortyard.api_token WHERE id = %s",
            [issued.token_id],
        ).fetchone()
    assert row is not None
    assert row[0] is False  # not break-glass
    assert row[1] is None  # no named human
    # It authenticates and is not break-glass; its party is the system principal.
    with api.db() as conn:
        principal = auth.authenticate(conn, issued.token)
        assert principal is not None
        assert principal.break_glass is False and principal.on_behalf_of is None
        assert auth.on_behalf_of(conn, principal) == dict(store.SYSTEM_PRINCIPAL)


# --- case 4: auth whoami prints the redemption-compared values ----------------------------


def _signed_in_person(api: Api, subject: str, email: str, verified: bool) -> str:
    """A signed-in member of the workspace, returning their session token."""
    with api.db() as conn:
        pid = p.ensure_principal(conn, ISSUER, subject, email=email)
        if p.member(conn, WS, pid) is None:
            p.add_member(conn, WS, pid, "owner", actor={"kind": "system", "id": "bootstrap"})
        session = p.start_session(conn, WS, assertion(subject, email, verified))
    return session.token


def _whoami(monkeypatch: pytest.MonkeyPatch, api: Api, token: str) -> tuple[int, str]:
    monkeypatch.setenv("SORTYARD_URL", api.base)
    monkeypatch.setenv("SORTYARD_WORKSPACE", WS)
    monkeypatch.setenv("SORTYARD_TOKEN", token)
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(["auth", "whoami"], stdout=out, stderr=err)
    return code, out.getvalue()


def test_case_4_whoami_prints_the_redemption_compared_values_for_a_signed_in_person(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`sortyard auth whoami` prints the issuer, subject and email a sign-in asserts — the values
    `principals._matches` compares when first-owner redemption runs."""
    token = _signed_in_person(api, "subject-redeemed", "owner@first.test", verified=True)
    code, printed = _whoami(monkeypatch, api, token)
    assert code == 0, printed
    assert f"issuer: {ISSUER}" in printed
    assert "subject: subject-redeemed" in printed
    assert "email: owner@first.test" in printed
    # The declarer uses exactly these to name --issuer and --email or --subject; the match rule
    # (`principals._matches`) reads the same fields off the assertion.
    who = assertion("subject-redeemed", "owner@first.test", verified=True)
    assert p._matches((ISSUER, "owner@first.test", None), who) is True
    assert p._matches((ISSUER, None, "subject-redeemed"), who) is True


def test_case_4_whoami_says_an_operator_token_has_no_sign_in_identity(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A break-glass operator token names no sign-in principal, so `auth whoami` reports its
    role and actor but no identity; nothing secret and never the token is printed."""
    with api.db() as conn:
        token = auth.issue_operator_token(conn, "rb-admin", on_behalf_of="jo-oncall").token
    code, printed = _whoami(monkeypatch, api, token)
    assert code == 0, printed
    assert "role: admin" in printed
    assert "identity: none" in printed
    assert token not in printed
