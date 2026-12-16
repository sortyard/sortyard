"""Acceptance (owner intent I111): people sign in to the console through the auth adapter,
with the authorization-code flow and PKCE, ending in a session; and a workspace's first owner
is claimed by the declared human's sign-in alone, or with the optional single-use code
(SY-DEC-028 (4).3, build entry 6's claim, amended 2026-12-06 for I111's one-click sign-in).

Every request goes through the real API service over HTTP, on a real Postgres. The adapter is
the strict fake (`sortyard.auth.fake`), and the generic OIDC adapter against the local test
issuer (`tests/oidc_issuer.py`: real HTTP, PKCE, an RS256 ID token checked against its JWKS).

- ``POST /v1/auth/start`` sends the browser to the issuer and binds the sign-in to that
  browser; ``GET /v1/auth/callback`` verifies it, needs a second factor, and sets the session
  cookie (HttpOnly, Secure, SameSite=Strict); the API then authenticates the cookie, with the
  member's workspace role mapped to a §7 role and its project scope kept.
- A sign-in without a second factor, from another browser, replayed, expired, or by someone
  who is not a member gets no session, and the console is told why in a fixed word.
- A non-GET by the cookie without the console's header is refused (CSRF).
- Sign-out ends the session.
- First owner: declared with an issuer and a verified email or a subject; claimed by a
  matching, second-factor sign-in, with or without the code; another account, another issuer,
  an unverified email, an expired declaration, a used or over-attempted code, or a workspace
  that already has an owner each leave no new owner. Another account signing in while the
  declaration waits is told so (``owner_pending``), never whose account it waits for.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import http.client
import time
import urllib.parse
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest

from sortyard import principals as p
from sortyard.api import signin
from sortyard.api.signin import SignIn, SignInConfig
from sortyard.api.store import ApiError
from sortyard.auth import AuthConfigError, stepup
from sortyard.auth.evidence import EvidenceRule
from sortyard.auth.fake import ISSUER, STEP_UP_ACR, FakeProvider
from sortyard.auth.oidc import OidcProvider
from tests import oidc_issuer
from tests.api_harness import WS, Api, running_api
from tests.oidc_issuer import CLIENT_ID, Issuer
from tests.pg import requires_postgres

PUBLIC = "https://sortyard.example"
TEST_ACTOR = {"kind": "system", "id": "test"}


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)


@dataclass
class Answer:
    status: int
    headers: http.client.HTTPMessage
    body: bytes

    @property
    def location(self) -> str:
        return self.headers.get("Location", "")

    def cookie(self, name: str) -> tuple[str, str] | None:
        """The value and the attributes of the cookie ``name`` this answer sets."""
        for header in self.headers.get_all("Set-Cookie") or []:
            pair, _, attrs = header.partition(";")
            key, _, value = pair.partition("=")
            if key.strip() == name:
                return value.strip(), attrs
        return None

    @property
    def error(self) -> str | None:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.location).query)
        return query.get("sign_in_error", [None])[0]


def send(
    api: Api, method: str, path: str, body: bytes = b"", headers: dict[str, str] | None = None
) -> Answer:
    host, _, port = api.base.removeprefix("http://").partition(":")
    conn = http.client.HTTPConnection(host, int(port), timeout=10)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        return Answer(resp.status, resp.headers, resp.read())
    finally:
        conn.close()


def begin(api: Api, claim: str | None = None) -> tuple[str, str, Answer]:
    """A sign-in begun: its state, the browser's binding cookie, the answer."""
    body = urllib.parse.urlencode({"claim": claim}).encode() if claim else b""
    answer = send(
        api,
        "POST",
        "/v1/auth/start",
        body,
        {"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert answer.status == 303, answer.body
    state = urllib.parse.parse_qs(urllib.parse.urlsplit(answer.location).query)["state"][0]
    bound = answer.cookie(signin.BROWSER_COOKIE)
    assert bound is not None
    return state, bound[0], answer


def callback(api: Api, query: dict[str, str], browser: str | None) -> Answer:
    headers = {"Cookie": f"{signin.BROWSER_COOKIE}={browser}"} if browser else {}
    return send(api, "GET", "/v1/auth/callback?" + urllib.parse.urlencode(query), b"", headers)


def nonce(api: Api, state: str) -> str:
    with api.db() as conn:
        row = conn.execute(
            "SELECT nonce FROM sortyard.browser_sign_in WHERE state_sha256 = %s",
            [hashlib.sha256(state.encode()).hexdigest()],
        ).fetchone()
    assert row is not None
    return str(row[0])


def fake_sign_in(
    api: Api, fake: FakeProvider, subject: str, factor: str | None = "otp", claim: str | None = None
) -> Answer:
    state, browser, _ = begin(api, claim)
    code = fake.issue(subject, factor=factor, nonce=nonce(api, state))
    return callback(api, {"state": state, "code": code}, browser)


def session_of(answer: Answer) -> str:
    held = answer.cookie(signin.SESSION_COOKIE)
    assert held is not None and held[0], answer.headers
    return held[0]


def with_cookie(session: str, console: str = "1", **extra: str) -> dict[str, str]:
    """The session cookie, and the console header naming whose session the tab checked (`1`:
    not yet known, reads only)."""
    return {"Cookie": f"{signin.SESSION_COOKIE}={session}", signin.CSRF_HEADER: console, **extra}


def member(
    api: Api, subject: str, role: str, issuer: str = ISSUER, scope: str | None = None
) -> str:
    with api.db() as conn:
        pid = p.ensure_principal(conn, issuer, subject)
        p.add_member(conn, WS, pid, role, actor=TEST_ACTOR, project_scope=scope)
    return pid


def owners(api: Api) -> list[str]:
    with api.db() as conn:
        rows = conn.execute(
            "SELECT principal_id FROM sortyard.workspace_member"
            " WHERE workspace_id = %s AND role = 'owner'",
            [WS],
        ).fetchall()
    return [r[0] for r in rows]


@pytest.fixture
def fake() -> FakeProvider:
    return FakeProvider()


@pytest.fixture
def api(fake: FakeProvider) -> Iterator[Api]:
    yield from running_api(sign_in=SignIn(SignInConfig(PUBLIC, WS, "Fake"), fake))


# --- the configuration ----------------------------------------------------------------------


def test_sign_in_is_off_without_a_public_url() -> None:
    assert signin.open_sign_in({}) is None


def test_sign_in_is_off_while_the_adapter_is_not_configured_at_all() -> None:
    env = {"SORTYARD_AUTH_PUBLIC_URL": PUBLIC, "SORTYARD_AUTH_WORKSPACE": WS}
    assert signin.open_sign_in(env) is None
    env["SORTYARD_AUTH_OIDC_ISSUER"] = "https://accounts.google.com"
    assert signin.open_sign_in(env) is None  # no client id yet
    # A client id but the confidential client's secret not yet provided (the Secret is missing).
    env["SORTYARD_AUTH_OIDC_CLIENT_ID"] = "client.apps.googleusercontent.com"
    env["SORTYARD_AUTH_OIDC_CLIENT_SECRET_REQUIRED"] = "true"
    assert signin.open_sign_in(env) is None


def test_a_wrong_configuration_stops_the_service() -> None:
    base = {
        "SORTYARD_AUTH_PUBLIC_URL": PUBLIC,
        "SORTYARD_AUTH_WORKSPACE": WS,
        "SORTYARD_AUTH_OIDC_ISSUER": "https://accounts.google.com",
        "SORTYARD_AUTH_OIDC_CLIENT_ID": "client",
    }
    with pytest.raises(AuthConfigError, match="evidence rule"):
        signin.open_sign_in(base)  # no second-factor rule: never a default
    generic = '{"rule": "amr_mfa", "provider": "generic", "source": "https://x.example/d"}'
    with pytest.raises(AuthConfigError, match="google"):
        signin.open_sign_in({**base, "SORTYARD_AUTH_OIDC_EVIDENCE": generic})
    with pytest.raises(AuthConfigError, match="https"):
        signin.open_sign_in({**base, "SORTYARD_AUTH_PUBLIC_URL": "http://sortyard.example"})
    with pytest.raises(AuthConfigError, match="origin"):
        signin.open_sign_in({**base, "SORTYARD_AUTH_PUBLIC_URL": PUBLIC + "/console"})
    with pytest.raises(AuthConfigError, match="WORKSPACE"):
        signin.open_sign_in({**base, "SORTYARD_AUTH_WORKSPACE": ""})


def test_google_is_opened_with_its_amr_mfa_rule_and_named_on_the_button() -> None:
    env = {
        "SORTYARD_AUTH_PUBLIC_URL": "https://sortyard-api.tail0c4aa.ts.net/",
        "SORTYARD_AUTH_WORKSPACE": "ws-estate",
        "SORTYARD_AUTH_OIDC_ISSUER": "https://accounts.google.com",
        "SORTYARD_AUTH_OIDC_CLIENT_ID": "client.apps.googleusercontent.com",
        "SORTYARD_AUTH_OIDC_CLIENT_SECRET": "not-a-real-secret",
        "SORTYARD_AUTH_OIDC_EVIDENCE": '{"rule": "amr_mfa", "provider": "google", "source": '
        '"https://developers.google.com/identity/siwg/security-bundle"}',
        "SORTYARD_AUTH_OIDC_CLAIMS": '{"id_token": {"amr": {"essential": true}}}',
    }
    opened = signin.open_sign_in(env)
    assert opened is not None
    assert opened.config.label == "Google"
    assert opened.config.redirect_uri == "https://sortyard-api.tail0c4aa.ts.net/v1/auth/callback"


@requires_postgres
def test_the_console_learns_whether_sign_in_is_on(api: Api) -> None:
    answer = send(api, "GET", "/v1/auth")
    assert answer.status == 200
    assert answer.body == b'{"enabled": true, "label": "Fake"}'
    for off in running_api():
        assert send(off, "GET", "/v1/auth").body == b'{"enabled": false, "label": null}'
        started = send(off, "POST", "/v1/auth/start")
        assert started.status == 303 and started.error == "sign_in_off"


# --- signing in -------------------------------------------------------------------------------


@requires_postgres
def test_a_member_signs_in_and_the_api_takes_the_session_cookie(
    api: Api, fake: FakeProvider
) -> None:
    pid = member(api, "alice", "owner")
    state, browser, started = begin(api)
    assert started.location.startswith(ISSUER + "/authorize?")
    _, attrs = started.cookie(signin.BROWSER_COOKIE) or ("", "")
    assert "HttpOnly" in attrs and "Secure" in attrs and "SameSite=Lax" in attrs
    assert "Path=/v1/auth/callback" in attrs
    code = fake.issue("alice", factor="otp", nonce=nonce(api, state))
    done = callback(api, {"state": state, "code": code}, browser)
    assert done.status == 303 and done.location == "/console/", done.location
    token, attrs = done.cookie(signin.SESSION_COOKIE) or ("", "")
    assert token.startswith(p.SESSION_PREFIX)
    assert "HttpOnly" in attrs and "Secure" in attrs and "SameSite=Strict" in attrs
    assert "Path=/" in attrs
    who = send(api, "GET", "/v1/session", headers=with_cookie(token))
    assert who.status == 200, who.body
    body = who.body.decode()
    assert '"role": "admin"' in body and f'"id": "{pid}"' in body
    # The same session as a bearer token, for a client that keeps it itself.
    assert api.call("GET", "/v1/session", token=token).status == 200


@requires_postgres
@pytest.mark.parametrize(
    ("role", "kernel_role"),
    [("owner", "admin"), ("admin", "admin"), ("member", "operator"), ("viewer", "viewer")],
)
def test_a_workspace_role_acts_as_its_kernel_role(
    api: Api, fake: FakeProvider, role: str, kernel_role: str
) -> None:
    member(api, f"who-{role}", role)
    token = session_of(fake_sign_in(api, fake, f"who-{role}"))
    who = api.call("GET", "/v1/session", token=token)
    assert who.body["role"] == kernel_role
    assert who.body["project_id"] is None


@requires_postgres
def test_a_project_scoped_member_stays_confined(api: Api, fake: FakeProvider) -> None:
    member(api, "scoped", "admin", scope="proj-a")
    token = session_of(fake_sign_in(api, fake, "scoped"))
    assert api.call("GET", "/v1/session", token=token).body["project_id"] == "proj-a"
    other = api.call("GET", f"/v1/workspaces/{WS}/projects/proj-b/queue", token=token)
    assert other.status == 403 and other.body["reason_code"] == "project_scope", other.body


@requires_postgres
def test_no_session_without_a_second_factor(api: Api, fake: FakeProvider) -> None:
    member(api, "alice", "owner")
    answer = fake_sign_in(api, fake, "alice", factor=None)
    assert answer.status == 303 and answer.error == "second_factor_missing"
    assert answer.cookie(signin.SESSION_COOKIE) is None


@requires_postgres
def test_no_session_for_someone_who_is_not_a_member(api: Api, fake: FakeProvider) -> None:
    answer = fake_sign_in(api, fake, "stranger")
    assert answer.error == "not_a_member"
    assert answer.cookie(signin.SESSION_COOKIE) is None


@requires_postgres
def test_a_sign_in_finishes_only_in_its_own_browser_and_only_once(
    api: Api, fake: FakeProvider
) -> None:
    member(api, "alice", "owner")
    state, browser, _ = begin(api)
    code = fake.issue("alice", factor="otp", nonce=nonce(api, state))
    assert callback(api, {"state": state, "code": code}, "another-browser").error == (
        "other_browser"
    )
    # Used once: even its own browser cannot finish it now.
    assert callback(api, {"state": state, "code": code}, browser).error == "unknown_sign_in"
    state, browser, _ = begin(api)
    assert callback(api, {"state": state, "code": "x"}, None).error == "other_browser"
    assert callback(api, {"code": "x"}, browser).error == "invalid_callback"


@requires_postgres
def test_an_expired_sign_in_gets_no_session(api: Api, fake: FakeProvider) -> None:
    member(api, "alice", "owner")
    state, browser, _ = begin(api)
    code = fake.issue("alice", factor="otp", nonce=nonce(api, state))
    with api.db() as conn:
        conn.execute(
            "UPDATE sortyard.browser_sign_in SET created_at = now() - interval '1 hour',"
            " expires_at = now() - interval '1 minute'"
        )
    assert callback(api, {"state": state, "code": code}, browser).error == "expired"


@requires_postgres
def test_the_issuers_refusal_is_reported_as_a_fixed_word(api: Api, fake: FakeProvider) -> None:
    state, browser, _ = begin(api)
    answer = callback(api, {"state": state, "error": "access_denied <script>"}, browser)
    assert answer.error == "issuer_refused"


@requires_postgres
def test_a_write_by_the_cookie_names_the_sessions_own_principal(
    api: Api, fake: FakeProvider
) -> None:
    pid = member(api, "alice", "owner")
    token = session_of(fake_sign_in(api, fake, "alice"))
    path = f"/v1/workspaces/{WS}/items/no-such-item/requests"
    body = b'{"answer": "withdraw", "reason": "test"}'
    json_type = {"Content-Type": "application/json"}
    bare = {"Cookie": f"{signin.SESSION_COOKIE}={token}", **json_type}
    refused = send(api, "POST", path, body, bare)
    assert refused.status == 403 and b'"csrf"' in refused.body
    unknown = send(api, "POST", path, body, with_cookie(token, "1", **json_type))
    assert unknown.status == 401 and b'"session_changed"' in unknown.body
    allowed = send(api, "POST", path, body, with_cookie(token, pid, **json_type))
    assert allowed.status not in (401, 403), allowed.body
    # A read with no console header at all is not the console's either.
    assert send(api, "GET", "/v1/session", headers={"Cookie": bare["Cookie"]}).status == 401


@requires_postgres
def test_a_tab_whose_cookie_now_holds_another_persons_session_is_refused(
    api: Api, fake: FakeProvider
) -> None:
    alice = member(api, "alice", "owner")
    member(api, "bob", "viewer")
    bobs = session_of(fake_sign_in(api, fake, "bob"))
    # The tab checked Alice's session; the browser's cookie is now Bob's.
    for method in ("GET", "POST"):
        answer = send(
            api,
            method,
            "/v1/session" if method == "GET" else f"/v1/workspaces/{WS}/items/x/requests",
            b"" if method == "GET" else b'{"answer": "withdraw", "reason": "t"}',
            with_cookie(bobs, alice, **{"Content-Type": "application/json"}),
        )
        assert answer.status == 401 and b'"session_changed"' in answer.body, answer.body


@requires_postgres
def test_a_stale_callback_leaves_the_newer_sign_ins_binding(api: Api, fake: FakeProvider) -> None:
    member(api, "alice", "owner")
    old_state, _, _ = begin(api)
    new_state, new_browser, _ = begin(api)  # the same browser begins again: a new binding
    stale = callback(api, {"state": old_state, "code": "x"}, new_browser)
    assert stale.error == "other_browser"
    assert stale.cookie(signin.BROWSER_COOKIE) is None  # the newer binding is not cleared
    code = fake.issue("alice", factor="otp", nonce=nonce(api, new_state))
    assert callback(api, {"state": new_state, "code": code}, new_browser).location == "/console/"


@requires_postgres
def test_an_oversized_callback_query_is_an_invalid_callback(api: Api) -> None:
    query = "&".join(f"f{i}=x" for i in range(20))
    answer = send(api, "GET", "/v1/auth/callback?" + query)
    assert answer.status == 303 and answer.error == "invalid_callback"


@requires_postgres
def test_sign_out_ends_the_session(api: Api, fake: FakeProvider) -> None:
    member(api, "alice", "owner")
    token = session_of(fake_sign_in(api, fake, "alice"))
    bare = {"Cookie": f"{signin.SESSION_COOKIE}={token}"}
    assert send(api, "POST", "/v1/auth/sign-out", headers=bare).status == 403
    out = send(api, "POST", "/v1/auth/sign-out", headers=with_cookie(token))
    assert out.status == 204
    cleared = out.cookie(signin.SESSION_COOKIE)
    assert cleared is not None and cleared[0] == "" and "Max-Age=0" in cleared[1]
    assert send(api, "GET", "/v1/session", headers=with_cookie(token)).status == 401


@requires_postgres
def test_the_callback_query_is_never_logged(
    api: Api, fake: FakeProvider, caplog: pytest.LogCaptureFixture
) -> None:
    member(api, "alice", "owner")
    caplog.set_level("INFO", logger="sortyard.api")
    state, browser, _ = begin(api)
    code = fake.issue("alice", factor="otp", nonce=nonce(api, state))
    callback(api, {"state": state, "code": code}, browser)
    assert "/v1/auth/callback" in caplog.text
    assert state not in caplog.text and code not in caplog.text


# --- the generic OIDC adapter, end to end -----------------------------------------------------


@pytest.fixture
def issuer() -> Iterator[Issuer]:
    with oidc_issuer.serve() as served:
        yield served


@pytest.fixture
def oidc_api(issuer: Issuer) -> Iterator[Api]:
    provider = OidcProvider(
        issuer=issuer.url,
        client_id=CLIENT_ID,
        evidence=EvidenceRule.parse({"rule": "amr_mfa", "source": "https://issuer.example/amr"}),
    )
    yield from running_api(sign_in=SignIn(SignInConfig(PUBLIC, WS, "Test"), provider))


def oidc_sign_in(
    api: Api, issuer: Issuer, claims: dict[str, Any], claim: str | None = None
) -> Answer:
    state, browser, started = begin(api, claim)
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(started.location).query)
    assert query["redirect_uri"] == [PUBLIC + "/v1/auth/callback"]
    assert query["code_challenge_method"] == ["S256"]
    code = issuer.authorize(started.location, claims)
    return callback(api, {"state": state, "code": code}, browser)


@requires_postgres
def test_oidc_code_flow_with_pkce_ends_in_a_session(oidc_api: Api, issuer: Issuer) -> None:
    member(oidc_api, "user-1", "member", issuer=issuer.url)
    done = oidc_sign_in(oidc_api, issuer, {"amr": ["pwd", "mfa"]})
    assert done.location == "/console/", done.location
    token = session_of(done)
    assert oidc_api.call("GET", "/v1/session", token=token).body["role"] == "operator"
    verifier = issuer.token_requests[-1]["code_verifier"]
    assert verifier and verifier not in (done.location + str(done.headers))


@requires_postgres
def test_oidc_without_mfa_gets_no_session(oidc_api: Api, issuer: Issuer) -> None:
    member(oidc_api, "user-1", "member", issuer=issuer.url)
    done = oidc_sign_in(oidc_api, issuer, {"amr": ["pwd"]})
    assert done.error == "second_factor_insufficient", done.location
    assert done.cookie(signin.SESSION_COOKIE) is None


GOOGLE_RULE = {"rule": "amr_mfa", "provider": "google", "source": "https://issuer.example/amr"}
WAIVER = "I114: until the app brand is verified"


def google_api(issuer: Issuer, waiver: str | None) -> Iterator[Api]:
    rule = dict(GOOGLE_RULE)
    if waiver is not None:
        rule["accept_without_second_factor"] = waiver
    provider = OidcProvider(
        issuer=issuer.url, client_id=CLIENT_ID, evidence=EvidenceRule.parse(rule)
    )
    yield from running_api(sign_in=SignIn(SignInConfig(PUBLIC, WS, "Google"), provider))


@pytest.fixture
def strict(issuer: Issuer) -> Iterator[Api]:
    yield from google_api(issuer, None)


@pytest.fixture
def relaxed(issuer: Issuer) -> Iterator[Api]:
    yield from google_api(issuer, WAIVER)


def session_factor(api: Api) -> list[tuple[bool, str | None]]:
    with api.db() as conn:
        rows = conn.execute(
            "SELECT second_factor_asserted, second_factor_waiver FROM sortyard.principal_session"
            " ORDER BY created_at"
        ).fetchall()
    return [(r[0], r[1]) for r in rows]


@requires_postgres
def test_google_without_amr_gets_no_session_by_default(strict: Api, issuer: Issuer) -> None:
    member(strict, "user-1", "member", issuer=issuer.url)
    done = oidc_sign_in(strict, issuer, {})
    assert done.error == "second_factor_missing", done.location
    assert done.cookie(signin.SESSION_COOKIE) is None
    assert session_factor(strict) == []


@requires_postgres
def test_the_i114_waiver_signs_google_in_without_amr_recorded_as_no_second_factor(
    relaxed: Api, issuer: Issuer
) -> None:
    """Owner intent I114: with the evidence rule's waiver, a Google sign-in with no `amr`
    ends in a session recorded as no second factor, and claims the first owner; a sign-in
    that evidences one is still recorded as asserted; membership and the claim still hold."""
    assert oidc_sign_in(relaxed, issuer, {}).error == "not_a_member"
    claim = declare(relaxed, issuer=issuer.url, email="joe@example.com")
    unverified = {"email": "joe@example.com", "email_verified": False}
    assert oidc_sign_in(relaxed, issuer, unverified, claim.code).error == "claim_mismatch"
    good = {"email": "joe@example.com", "email_verified": True}
    done = oidc_sign_in(relaxed, issuer, good, claim.code)
    assert done.location == "/console/", done.location
    assert len(owners(relaxed)) == 1
    assert relaxed.call("GET", "/v1/session", token=session_of(done)).body["role"] == "admin"
    again = oidc_sign_in(relaxed, issuer, {"amr": ["pwd", "mfa"]})
    assert again.location == "/console/", again.location
    assert session_factor(relaxed) == [(False, WAIVER), (True, None)]


# --- the first owner --------------------------------------------------------------------------


def declare(api: Api, **kwargs: Any) -> p.OwnerClaim:
    with api.db() as conn:
        return p.declare_owner(conn, WS, kwargs.pop("issuer", ISSUER), **kwargs)


@requires_postgres
def test_the_declared_owner_claims_the_workspace_by_signing_in_with_the_code(
    api: Api, fake: FakeProvider
) -> None:
    claim = declare(api, subject="joe")
    assert claim.code.startswith(p.CLAIM_PREFIX)
    assert owners(api) == []  # nothing until the claim is redeemed
    done = fake_sign_in(api, fake, "joe", claim=claim.code)
    assert done.location == "/console/", done.location
    assert len(owners(api)) == 1
    assert claimed_via(api) == ["code"]
    assert api.call("GET", "/v1/session", token=session_of(done)).body["role"] == "admin"
    # Single use.
    again = fake_sign_in(api, fake, "joe", claim=claim.code)
    assert again.error == "claim_used"


def claimed_via(api: Api) -> list[str]:
    """How each first-owner claim was redeemed, from the audit log (``code`` or ``sign_in``)."""
    with api.db() as conn:
        rows = conn.execute(
            "SELECT doc -> 'after' ->> 'via' FROM sortyard.audit_log"
            " WHERE doc -> 'object' ->> 'kind' = 'owner_claim' AND action = 'update'"
            " ORDER BY recorded_at"
        ).fetchall()
    return [r[0] for r in rows]


def claim_row(api: Api) -> tuple[Any, int]:
    with api.db() as conn:
        row = conn.execute("SELECT redeemed_at, attempts FROM sortyard.owner_claim").fetchone()
    assert row is not None
    return row[0], row[1]


@requires_postgres
def test_the_declared_owner_claims_the_workspace_by_signing_in_alone(
    api: Api, fake: FakeProvider
) -> None:
    """Owner intent I111 (amended 2026-12-06): first-owner sign-in is one click, no code."""
    declare(api, subject="joe")
    # Someone else signing in first is told the workspace waits for another account; they get
    # nothing, and spend nothing of the declaration.
    other = fake_sign_in(api, fake, "stranger")
    assert other.error == "owner_pending", other.location
    assert other.cookie(signin.SESSION_COOKIE) is None
    assert owners(api) == [] and claim_row(api) == (None, 0)
    done = fake_sign_in(api, fake, "joe")
    assert done.location == "/console/", done.location
    assert len(owners(api)) == 1
    assert api.call("GET", "/v1/session", token=session_of(done)).body["role"] == "admin"
    assert claim_row(api)[0] is not None
    assert claimed_via(api) == ["sign_in"]  # audited as a code redemption is
    # The owner signs in again as a member; the claim is not redeemed twice.
    assert fake_sign_in(api, fake, "joe").location == "/console/"
    assert claimed_via(api) == ["sign_in"]
    # With an owner, others get the invite wording again.
    assert fake_sign_in(api, fake, "stranger").error == "not_a_member"
    assert len(owners(api)) == 1


@requires_postgres
def test_a_declared_owner_who_is_already_a_member_is_promoted_by_signing_in(
    api: Api, fake: FakeProvider
) -> None:
    pid = member(api, "joe", "viewer", scope="p1")
    declare(api, subject="joe")
    done = fake_sign_in(api, fake, "joe")
    assert done.location == "/console/", done.location
    assert owners(api) == [pid]
    assert api.call("GET", "/v1/session", token=session_of(done)).body["role"] == "admin"
    with api.db() as conn:
        row = conn.execute(
            "SELECT project_scope FROM sortyard.workspace_member WHERE principal_id = %s", [pid]
        ).fetchone()
    assert row == (None,)
    assert claimed_via(api) == ["sign_in"]


@requires_postgres
def test_no_automatic_claim_by_another_email_or_an_unverified_one(
    oidc_api: Api, issuer: Issuer
) -> None:
    declare(oidc_api, issuer=issuer.url, email="Joe@Example.com")
    mfa = {"amr": ["pwd", "mfa"], "sub": "google-123"}
    unverified = {**mfa, "email": "joe@example.com", "email_verified": False}
    other = {**mfa, "sub": "google-456", "email": "eve@example.com", "email_verified": True}
    for claims in (unverified, other):
        refused = oidc_sign_in(oidc_api, issuer, claims)
        assert refused.error == "owner_pending", refused.location
        assert b"joe" not in refused.location.encode().lower()
        assert refused.cookie(signin.SESSION_COOKIE) is None
    assert owners(oidc_api) == [] and claim_row(oidc_api) == (None, 0)
    good = {**mfa, "email": "joe@example.com", "email_verified": True}
    done = oidc_sign_in(oidc_api, issuer, good)
    assert done.location == "/console/", done.location
    assert len(owners(oidc_api)) == 1


@requires_postgres
def test_no_automatic_claim_of_an_expired_declaration(api: Api, fake: FakeProvider) -> None:
    declare(api, subject="joe")
    with api.db() as conn:
        conn.execute(
            "UPDATE sortyard.owner_claim SET created_at = now() - interval '2 days',"
            " expires_at = now() - interval '1 day'"
        )
    assert fake_sign_in(api, fake, "joe").error == "claim_expired"
    assert fake_sign_in(api, fake, "stranger").error == "not_a_member"  # nothing pending
    assert owners(api) == [] and claim_row(api)[0] is None


@requires_postgres
def test_no_automatic_claim_once_the_workspace_has_an_owner(api: Api, fake: FakeProvider) -> None:
    declare(api, subject="joe")
    member(api, "first", "owner")
    assert fake_sign_in(api, fake, "joe").error == "not_a_member"
    assert fake_sign_in(api, fake, "stranger").error == "not_a_member"
    assert len(owners(api)) == 1 and claim_row(api)[0] is None


@requires_postgres
def test_a_claim_needs_a_second_factor(api: Api, fake: FakeProvider) -> None:
    claim = declare(api, subject="joe")
    assert fake_sign_in(api, fake, "joe", factor=None, claim=claim.code).error == (
        "second_factor_missing"
    )
    assert fake_sign_in(api, fake, "joe", factor=None).error == "second_factor_missing"
    assert owners(api) == []


@requires_postgres
def test_another_account_cannot_claim_and_spends_attempts(api: Api, fake: FakeProvider) -> None:
    claim = declare(api, subject="joe")
    for _ in range(p.CLAIM_ATTEMPTS):
        assert fake_sign_in(api, fake, "mallory", claim=claim.code).error == "claim_mismatch"
    assert owners(api) == []
    # Spent: not even the declared human can use it now, with the code or without.
    assert fake_sign_in(api, fake, "joe", claim=claim.code).error == "claim_spent"
    assert fake_sign_in(api, fake, "joe").error == "claim_spent"
    assert owners(api) == []
    # Nor is anyone told the workspace waits for its owner any more: the invite wording.
    assert fake_sign_in(api, fake, "mallory").error == "not_a_member"


@requires_postgres
def test_an_expired_or_unknown_claim_is_refused(api: Api, fake: FakeProvider) -> None:
    claim = declare(api, subject="joe")
    with api.db() as conn:
        conn.execute(
            "UPDATE sortyard.owner_claim SET created_at = now() - interval '2 days',"
            " expires_at = now() - interval '1 day'"
        )
    assert fake_sign_in(api, fake, "joe", claim=claim.code).error == "claim_expired"
    assert fake_sign_in(api, fake, "joe", claim=p.CLAIM_PREFIX + "nope").error == "claim_invalid"
    assert owners(api) == []


@requires_postgres
def test_a_claim_is_matched_by_verified_email_and_issuer(oidc_api: Api, issuer: Issuer) -> None:
    claim = declare(oidc_api, issuer=issuer.url, email="Joe@Example.com")
    mfa = {"amr": ["pwd", "mfa"], "sub": "google-123"}
    unverified = {**mfa, "email": "joe@example.com", "email_verified": False}
    assert oidc_sign_in(oidc_api, issuer, unverified, claim.code).error == "claim_mismatch"
    other = {**mfa, "email": "eve@example.com", "email_verified": True}
    assert oidc_sign_in(oidc_api, issuer, other, claim.code).error == "claim_mismatch"
    assert owners(oidc_api) == []
    good = {**mfa, "email": "joe@example.com", "email_verified": True}
    done = oidc_sign_in(oidc_api, issuer, good, claim.code)
    assert done.location == "/console/", done.location
    assert len(owners(oidc_api)) == 1


@requires_postgres
def test_a_claim_from_another_issuer_is_refused(api: Api, fake: FakeProvider) -> None:
    claim = declare(api, issuer="https://other-issuer.example", subject="joe")
    assert fake_sign_in(api, fake, "joe", claim=claim.code).error == "claim_mismatch"
    assert owners(api) == []


@requires_postgres
def test_declaring_an_owner_is_refused_once_the_workspace_has_one(api: Api) -> None:
    from sortyard.api.store import ApiError

    with pytest.raises(ApiError, match="verified email or a subject"):
        declare(api)
    with pytest.raises(ApiError, match="at most"):
        declare(api, subject="joe", ttl=dt.timedelta(days=30))
    member(api, "first", "owner")
    with pytest.raises(ApiError) as caught:
        declare(api, subject="joe")
    assert caught.value.reason_code == "owner_exists"


@requires_postgres
def test_a_claim_is_refused_if_an_owner_appeared_meanwhile(api: Api, fake: FakeProvider) -> None:
    claim = declare(api, subject="joe")
    member(api, "first", "owner")
    assert fake_sign_in(api, fake, "joe", claim=claim.code).error == "owner_exists"
    assert len(owners(api)) == 1


# --- step-up (sy-step-up-signin; SY-DEC-042 (4).5) ------------------------------------------


def begin_step_up(api: Api, session: str | None) -> Answer:
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    if session is not None:
        headers["Cookie"] = f"{signin.SESSION_COOKIE}={session}"
    return send(api, "POST", "/v1/auth/start", b"step_up=1", headers)


def session_row(api: Api, token: str) -> tuple[Any, ...]:
    with api.db() as conn:
        row = conn.execute(
            "SELECT id, second_factor_at, second_factor_at_source, revoked_at"
            " FROM sortyard.principal_session WHERE token_sha256 = %s",
            [hashlib.sha256(token.encode()).hexdigest()],
        ).fetchone()
    assert row is not None
    return tuple(row)


def step_up_passes(api: Api, token: str) -> str | None:
    """None when the session passes stepup.check now, else the refusal's reason."""
    with api.db() as conn:
        live = p.live_session(conn, token)
    assert live is not None
    try:
        stepup.check(live, FakeProvider(), stepup.DEFAULT_MAX_AGE, dt.datetime.now(dt.UTC))
    except ApiError as error:
        return error.reason_code
    return None


@requires_postgres
def test_case_9_a_signed_in_member_steps_up_through_the_browser(
    api: Api, fake: FakeProvider
) -> None:
    member(api, "alice", "member")
    member(api, "bob", "member")
    session = session_of(fake_sign_in(api, fake, "alice"))
    before = session_row(api, session)
    assert before[2] == "auth_time"  # an ordinary sign-in: not fresh for step-up
    assert step_up_passes(api, session) == "step_up_required"

    # step_up=1 with the session: sent to the issuer with the reauth parameters.
    started = begin_step_up(api, session)
    assert started.status == 303, started.body
    assert started.location.startswith(ISSUER + "/authorize?")
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(started.location).query)
    assert query["prompt"] == ["login"]
    assert query["max_age"] == [str(int(stepup.DEFAULT_MAX_AGE.total_seconds()))]
    assert query["acr_values"] == [STEP_UP_ACR]
    state = query["state"][0]
    bound = started.cookie(signin.BROWSER_COOKIE)
    assert bound is not None
    code = fake.issue("alice", factor="otp", nonce=nonce(api, state))
    done = callback(api, {"state": state, "code": code}, bound[0])
    assert done.status == 303 and done.location == "/console/", done.location
    assert done.cookie(signin.SESSION_COOKIE) is None  # the same cookie stays
    after = session_row(api, session)
    assert after[0] == before[0] and after[2] == "factor" and after[3] is None
    assert after[1] >= before[1]
    assert step_up_passes(api, session) is None
    assert send(api, "GET", "/v1/session", headers=with_cookie(session)).status == 200
    with api.db() as conn:
        count = conn.execute("SELECT count(*) FROM sortyard.principal_session").fetchone()
    assert count is not None and count[0] == 1  # no new session

    # A callback naming another principal is refused, and the session left as it was.
    other = session_of(fake_sign_in(api, fake, "alice"))
    kept = session_row(api, other)
    started = begin_step_up(api, other)
    state = urllib.parse.parse_qs(urllib.parse.urlsplit(started.location).query)["state"][0]
    bound = started.cookie(signin.BROWSER_COOKIE)
    assert bound is not None
    code = fake.issue("bob", factor="otp", nonce=nonce(api, state))
    refused = callback(api, {"state": state, "code": code}, bound[0])
    assert refused.error == "other_principal", refused.location
    assert refused.cookie(signin.SESSION_COOKIE) is None
    assert session_row(api, other) == kept
    assert step_up_passes(api, other) == "step_up_required"

    # A stale factor (the issuer ignored reauth) is refused too, the session unchanged.
    fake.ignore_reauth = True
    started = begin_step_up(api, other)
    state = urllib.parse.parse_qs(urllib.parse.urlsplit(started.location).query)["state"][0]
    bound = started.cookie(signin.BROWSER_COOKIE)
    assert bound is not None
    code = fake.issue("alice", factor="otp", nonce=nonce(api, state))
    stale = callback(api, {"state": state, "code": code}, bound[0])
    assert stale.error == "step_up_refused", stale.location
    assert session_row(api, other) == kept

    # step_up=1 with no session, or a session no longer live, is refused.
    assert begin_step_up(api, None).error == "no_session"
    assert begin_step_up(api, p.SESSION_PREFIX + "unknown").error == "no_session"


@requires_postgres
def test_step_up_needs_an_adapter_with_a_step_up_rule(api: Api, fake: FakeProvider) -> None:
    member(api, "alice", "member")
    session = session_of(fake_sign_in(api, fake, "alice"))
    fake.step_up = False
    answer = begin_step_up(api, session)
    assert answer.error == "step_up_unavailable", answer.location


@pytest.fixture
def quick(fake: FakeProvider) -> Iterator[Api]:
    config = SignInConfig(PUBLIC, WS, "Fake")
    yield from running_api(sign_in=SignIn(config, fake, step_up_max_age=dt.timedelta(seconds=1)))


@requires_postgres
def test_a_step_up_whose_factor_aged_past_the_step_up_age_is_refused(
    quick: Api, fake: FakeProvider
) -> None:
    member(quick, "alice", "member")
    session = session_of(fake_sign_in(quick, fake, "alice"))
    kept = session_row(quick, session)
    started = begin_step_up(quick, session)
    state = urllib.parse.parse_qs(urllib.parse.urlsplit(started.location).query)["state"][0]
    bound = started.cookie(signin.BROWSER_COOKIE)
    assert bound is not None
    code = fake.issue("alice", factor="otp", nonce=nonce(quick, state))
    time.sleep(1.5)  # the factor, presented after the request, ages past the step-up age
    late = callback(quick, {"state": state, "code": code}, bound[0])
    assert late.error == "step_up_refused", late.location
    assert session_row(quick, session) == kept


@requires_postgres
def test_a_step_up_whose_factor_is_dated_ahead_is_refused(api: Api, fake: FakeProvider) -> None:
    """future-factor-passes-freshness: an issuer's factor time later than the database's clock,
    by as little as a second (no skew), is refused at the callback, and the session is left as
    it was (its time is never replaced by ours)."""
    member(api, "alice", "member")
    session = session_of(fake_sign_in(api, fake, "alice"))
    kept = session_row(api, session)
    started = begin_step_up(api, session)
    state = urllib.parse.parse_qs(urllib.parse.urlsplit(started.location).query)["state"][0]
    bound = started.cookie(signin.BROWSER_COOKIE)
    assert bound is not None
    fake.clock = lambda: time.time() + 1  # the issuer's clock, a second ahead
    code = fake.issue("alice", factor="otp", nonce=nonce(api, state))
    fake.clock = time.time
    ahead = callback(api, {"state": state, "code": code}, bound[0])
    assert ahead.error == "step_up_refused", ahead.location
    assert session_row(api, session) == kept
    assert step_up_passes(api, session) == "step_up_required"
