"""People sign in to the console through the configured auth adapter (owner intent I111;
SY-DEC-028 (1)): the authorization-code flow with PKCE, ending in a session.

Routes, outside the bearer-token surface (they are how a person gets a session, so they take
none):

- ``GET /v1/auth``: whether browser sign-in is on, and the provider's label for the button
  (``{"enabled": true, "label": "Google"}``). Nothing else, so it is safe to answer anyone.
- ``POST /v1/auth/start`` (a form post from the console; optional field ``claim``, a
  first-owner claim code): begins a sign-in through the adapter and redirects the browser to
  the issuer. The adapter's request (PKCE verifier, nonce) is kept server side
  (``sortyard.browser_sign_in``, migration 0018), found again by the SHA-256 of ``state``.
  The browser that began it gets a random value in an HttpOnly cookie
  (``sortyard_sign_in``, scoped to the callback path); only that browser can finish it.
- ``GET /v1/auth/callback``: where the issuer sends the browser back. The begun sign-in is
  used once (deleted), the browser cookie must match, the adapter completes the flow and core
  accepts it only with a second factor asserted (`sortyard.auth.session.sign_in`). A sign-in
  that matches the workspace's pending first-owner declaration claims it by itself
  (`sortyard.principals.claim_owner_on_sign_in`; owner intent I111: one click); with a claim
  code, that claim is redeemed instead (`sortyard.principals.redeem_owner_claim`). A sign-in
  that is not a member while the workspace waits for another account's declaration is told
  ``owner_pending`` rather than ``not_a_member`` (never whose account).
  A session is then started for the member (`sortyard.principals.start_session`) and its
  token set as the ``sortyard_session`` cookie: HttpOnly, Secure, SameSite=Strict. The browser
  goes to ``/console/``; on any refusal, to ``/console/?sign_in_error=<reason>``, where the
  reason is a short fixed word (never a token, never the issuer's own text).
- Step-up (SY-DEC-042 (4).5; `sortyard.auth.stepup`): ``POST /v1/auth/start`` with form field
  ``step_up=1``, from a browser holding a live session, begins a re-authentication through the
  adapter (`Reauth`: a fresh second factor, no older than ``SORTYARD_NOTIFY_STEP_UP_MAX_AGE``
  seconds), the begun row recording the session it steps up and when it was asked
  (migration 0048). Its callback accepts the assertion only as step-up evidence
  (`sortyard.auth.session.accept_step_up`) and only for that session's own principal, and
  then records the new factor time and source on that same session: its token, and the
  browser's cookie, are unchanged and no new session is started. Refusals, each leaving the
  session as it was: ``no_session`` (no live session to step up), ``step_up_unavailable``
  (the adapter has no step-up rule), ``step_up_refused`` (the factor is not fresh, or not known
  from the factor itself), ``other_principal`` (the sign-in names someone else).
- ``POST /v1/auth/sign-out``: ends the session (cookie or ``sys_`` bearer) and clears the
  cookie.
- ``POST /v1/session/extend``: an open console keeps its person signed in. The cookie's live
  session then ends `principals.SESSION_TTL` from now (`sortyard.principals.extend_session`: the
  same session and token, its second-factor time unchanged) and its cookie is sent again with
  the new Max-Age; answers ``{"expires_at": ...}``. For the cookie alone: a request with a
  bearer token (an API token, or a ``sys_`` session token) is refused, as is one without
  the console header, one naming another person, and one whose session has ended.

The API authenticates the session cookie as it does a bearer token (`session_token`; the
person's workspace role maps to a §7 role, `sortyard.api.auth.SESSION_ROLES`). A request that
authenticates by the cookie and is not a GET must carry the ``X-Sortyard-Console`` header: a
cross-site form cannot set it, and a cross-site script cannot send it without a CORS preflight
the API never grants (the cookie's SameSite=Strict is the first line; this is the second).

Configuration: ``SORTYARD_AUTH_PUBLIC_URL`` (the origin the browser reaches the API at, e.g.
``https://sortyard-api.tail0c4aa.ts.net``; the redirect URI registered at the issuer is this
plus ``/v1/auth/callback``) turns browser sign-in on, with ``SORTYARD_AUTH_WORKSPACE`` (the
workspace a session is in) and the adapter's own settings (`sortyard.auth.discovery`).
``SORTYARD_AUTH_LABEL`` names the provider on the button (default: from the issuer). An adapter
whose required settings are absent altogether (`AuthNotConfigured`) leaves sign-in off; any
other configuration error, an adapter that cannot assert a second factor included, stops the
service (`open_sign_in`). Operator tokens stay for machines and break-glass.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import logging
import re
import secrets
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from http.cookies import CookieError, SimpleCookie
from typing import Any

import psycopg

from sortyard import principals
from sortyard.api.store import ApiError, Conn
from sortyard.auth import discovery, stepup
from sortyard.auth.ports import (
    Assertion,
    AuthConfigError,
    AuthError,
    AuthNotConfigured,
    AuthProvider,
    AuthRefused,
    AuthRequest,
    Callback,
    Reauth,
)
from sortyard.auth.session import accept_step_up, sign_in, waiver_of

log = logging.getLogger("sortyard.api.signin")

INFO_PATH = "/v1/auth"
START_PATH = "/v1/auth/start"
CALLBACK_PATH = "/v1/auth/callback"
SIGN_OUT_PATH = "/v1/auth/sign-out"
EXTEND_PATH = "/v1/session/extend"
PATHS = frozenset({INFO_PATH, START_PATH, CALLBACK_PATH, SIGN_OUT_PATH, EXTEND_PATH})
CONSOLE_PATH = "/console/"

SESSION_COOKIE = "sortyard_session"
BROWSER_COOKIE = "sortyard_sign_in"
CSRF_HEADER = "X-Sortyard-Console"
#: How long a begun sign-in waits for its callback (the OIDC adapter's own limit).
REQUEST_TTL = dt.timedelta(minutes=10)
MAX_FORM = 4096
_REASON = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
_LABELS = {"accounts.google.com": "Google", "login.microsoftonline.com": "Microsoft"}


@dataclass(frozen=True)
class SignInConfig:
    public_url: str
    workspace_id: str
    label: str

    @property
    def redirect_uri(self) -> str:
        return self.public_url + CALLBACK_PATH

    @property
    def secure(self) -> bool:
        return self.public_url.startswith("https://")

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> SignInConfig | None:
        """The configuration, or None when ``SORTYARD_AUTH_PUBLIC_URL`` is unset (sign-in off)."""
        url = env.get("SORTYARD_AUTH_PUBLIC_URL", "").strip().rstrip("/")
        if not url:
            return None
        parts = urllib.parse.urlsplit(url)
        loopback = parts.hostname in ("localhost", "127.0.0.1", "::1")
        if not (parts.scheme == "https" or (parts.scheme == "http" and loopback)):
            raise AuthConfigError(
                "SORTYARD_AUTH_PUBLIC_URL must be an https origin (http only on a loopback host)"
            )
        if not parts.hostname or parts.path or parts.query or parts.fragment:
            raise AuthConfigError(
                "SORTYARD_AUTH_PUBLIC_URL is an origin only (scheme, host and port; no path)"
            )
        workspace = env.get("SORTYARD_AUTH_WORKSPACE", "").strip()
        if not workspace:
            raise AuthConfigError("SORTYARD_AUTH_WORKSPACE is not set (the sessions' workspace)")
        label = env.get("SORTYARD_AUTH_LABEL", "").strip()
        if not label:
            issuer = env.get("SORTYARD_AUTH_OIDC_ISSUER", "").strip()
            host = urllib.parse.urlsplit(issuer).hostname or ""
            label = _LABELS.get(host, host or "your identity provider")
        return cls(url, workspace, label)


@dataclass
class SignIn:
    """Browser sign-in, on: its configuration and the opened adapter."""

    config: SignInConfig
    provider: AuthProvider
    clock: Callable[[], dt.datetime] = field(default=lambda: dt.datetime.now(dt.UTC))
    #: How fresh a step-up's second factor must be (`sortyard.auth.stepup`).
    step_up_max_age: dt.timedelta = stepup.DEFAULT_MAX_AGE


def open_sign_in(env: Mapping[str, str]) -> SignIn | None:
    """Browser sign-in as configured: None when it is off (no public URL, or the adapter's
    required settings absent altogether). A configuration that is present but wrong raises
    `AuthConfigError`, and the service refuses to start on it: an adapter that cannot assert a
    second factor is never used (SY-DEC-028 (1).3)."""
    config = SignInConfig.from_env(env)
    if config is None:
        return None
    try:
        provider = discovery.open_provider(env)
    except AuthNotConfigured as missing:
        log.warning("browser sign-in is off: %s", missing)
        return None
    if not provider.capabilities.interactive:
        raise AuthConfigError(
            f"auth provider {type(provider).__name__} has no browser flow; browser sign-in "
            "needs one (unset SORTYARD_AUTH_PUBLIC_URL to run without browser sign-in)"
        )
    try:
        max_age = stepup.max_age_from_env(env)
    except ValueError as error:
        raise AuthConfigError(str(error)) from None
    return SignIn(config, provider, step_up_max_age=max_age)


# --- the answers --------------------------------------------------------------------------


@dataclass(frozen=True)
class Reply:
    status: int
    headers: tuple[tuple[str, str], ...] = ()
    body: bytes = b""


def _json(status: int, body: Any) -> Reply:
    return Reply(status, (("Content-Type", "application/json"),), json.dumps(body).encode())


def _problem(error: ApiError) -> Reply:
    return Reply(
        error.status,
        (("Content-Type", "application/problem+json"),),
        json.dumps(error.problem()).encode(),
    )


def _cookie(name: str, value: str, *, path: str, max_age: int, same_site: str, secure: bool) -> str:
    parts = [f"{name}={value}", f"Path={path}", f"Max-Age={max_age}", "HttpOnly"]
    if secure:
        parts.append("Secure")
    parts.append(f"SameSite={same_site}")
    return "; ".join(parts)


def _session_cookie(session: principals.Session, now: dt.datetime, *, secure: bool) -> str:
    """The cookie that holds ``session`` in the browser until it ends."""
    seconds = max(1, int((session.expires_at - now).total_seconds()))
    return _cookie(
        SESSION_COOKIE, session.token, path="/", max_age=seconds, same_site="Strict", secure=secure
    )


def _to_console(reason: str | None, *cookies: str) -> Reply:
    location = CONSOLE_PATH
    if reason is not None:
        safe = reason if _REASON.match(reason) else "refused"
        location += "?" + urllib.parse.urlencode({"sign_in_error": safe})
    headers = [("Location", location), ("Cache-Control", "no-store")]
    headers += [("Set-Cookie", c) for c in cookies]
    return Reply(303, tuple(headers))


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def header(headers: Mapping[str, str], name: str) -> str | None:
    """A request header by name, in any casing (HTTP header names are case-insensitive). Every
    read of a request's headers goes through here: they are kept as the client spelled them."""
    wanted = name.lower()
    return next((value for key, value in headers.items() if key.lower() == wanted), None)


def cookies(headers: Mapping[str, str]) -> dict[str, str]:
    raw = header(headers, "Cookie") or ""
    jar: SimpleCookie = SimpleCookie()
    try:
        jar.load(raw)
    except CookieError:
        return {}
    return {k: v.value for k, v in jar.items()}


def session_token(headers: Mapping[str, str]) -> str | None:
    """The session token of the ``sortyard_session`` cookie, if it holds one."""
    value = cookies(headers).get(SESSION_COOKIE, "")
    return value if value.startswith(principals.SESSION_PREFIX) else None


def console_header(headers: Mapping[str, str]) -> str:
    """The console header's value: ``1`` before the console knows whose session it holds, then
    the principal id `GET /v1/session` named, so a tab whose cookie now holds another person's
    session is refused rather than acting as them (`sortyard.api.routing`)."""
    return (header(headers, CSRF_HEADER) or "").strip()


def info(signin: SignIn | None) -> Reply:
    if signin is None:
        return _json(200, {"enabled": False, "label": None})
    return _json(200, {"enabled": True, "label": signin.config.label})


def start(
    signin: SignIn | None,
    connect: Callable[[], Conn],
    headers: Mapping[str, str],
    raw: bytes,
) -> Reply:
    """Begin a sign-in and send the browser to the issuer."""
    if signin is None:
        return _to_console("sign_in_off")
    media = (header(headers, "Content-Type") or "").split(";")[0]
    if raw and media.strip().lower() != "application/x-www-form-urlencoded":
        return _problem(ApiError(400, "Bad Request", "a form post is expected", "malformed"))
    try:
        form = dict(urllib.parse.parse_qsl(raw.decode("ascii"), max_num_fields=4))
    except (UnicodeDecodeError, ValueError):
        return _problem(ApiError(400, "Bad Request", "the form is malformed", "malformed"))
    claim = form.get("claim", "").strip() or None
    if claim is not None and not claim.startswith(principals.CLAIM_PREFIX):
        return _to_console("claim_invalid")
    reauth: Reauth | None = None
    stepped: str | None = None  # the id of the session a step-up updates
    if form.get("step_up", "").strip() == "1":
        if claim is not None:
            return _to_console("claim_invalid")
        token = session_token(headers)
        if token is None:
            return _to_console("no_session")
        try:
            with connect() as conn:
                live = principals.live_session(conn, token)
        except psycopg.Error as error:
            log.warning("session could not be read: %s", type(error).__name__)
            return _to_console("unavailable")
        if live is None or live.member.workspace_id != signin.config.workspace_id:
            return _to_console("no_session")
        if not stepup.available(signin.provider):
            return _to_console("step_up_unavailable")
        stepped = live.id
        reauth = Reauth(signin.step_up_max_age, signin.clock())
    state = secrets.token_urlsafe(32)
    browser = secrets.token_urlsafe(32)
    try:
        if reauth is None:
            request = signin.provider.begin(signin.config.redirect_uri, state)
        else:
            request = signin.provider.begin(signin.config.redirect_uri, state, reauth)
    except AuthRefused as refused:
        log.warning("sign-in could not begin: %s", refused)
        unavailable = reauth is not None and refused.code == "step_up_unavailable"
        return _to_console("step_up_unavailable" if unavailable else "issuer_unavailable")
    except AuthError as error:
        log.warning("sign-in could not begin: %s", error)
        return _to_console("issuer_unavailable")
    created = request.created_at
    try:
        with connect() as conn:
            conn.execute("DELETE FROM sortyard.browser_sign_in WHERE expires_at <= now()")
            conn.execute(
                "INSERT INTO sortyard.browser_sign_in (state_sha256, browser_sha256,"
                " workspace_id, redirect_uri, nonce, code_verifier, claim_sha256, created_at,"
                " expires_at, step_up_session_id, step_up_requested_at)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                [
                    _sha256(state),
                    _sha256(browser),
                    signin.config.workspace_id,
                    request.redirect_uri,
                    request.nonce,
                    request.code_verifier,
                    _sha256(claim) if claim else None,
                    created,
                    created + REQUEST_TTL,
                    stepped,
                    reauth.requested_at if reauth is not None else None,
                ],
            )
    except psycopg.Error as error:
        log.warning("sign-in could not be kept: %s", type(error).__name__)
        return _to_console("unavailable")
    bound = _cookie(
        BROWSER_COOKIE,
        browser,
        path=CALLBACK_PATH,
        max_age=int(REQUEST_TTL.total_seconds()),
        same_site="Lax",  # sent on the issuer's top-level redirect back to the callback
        secure=signin.config.secure,
    )
    return Reply(
        303, (("Location", request.url), ("Cache-Control", "no-store"), ("Set-Cookie", bound))
    )


def callback(
    signin: SignIn | None,
    connect: Callable[[], Conn],
    headers: Mapping[str, str],
    query: str,
) -> Reply:
    """Finish a sign-in: verify it, redeem a claim if one came with it, start the session."""
    if signin is None:
        return _to_console("sign_in_off")
    secure = signin.config.secure
    unbind = _cookie(
        BROWSER_COOKIE, "", path=CALLBACK_PATH, max_age=0, same_site="Lax", secure=secure
    )
    # The browser binding is cleared only once this callback is known to own it: a stale
    # callback of an earlier sign-in in the same browser leaves the newer one's cookie alone.
    try:
        params = dict(urllib.parse.parse_qsl(query, max_num_fields=8))
    except ValueError:
        return _to_console("invalid_callback")
    state = params.get("state", "")
    if not state:
        return _to_console("invalid_callback")
    browser = cookies(headers).get(BROWSER_COOKIE, "")
    try:
        with connect() as conn:
            # Used once, whatever follows: deleted and committed before anything is checked.
            row = conn.execute(
                "DELETE FROM sortyard.browser_sign_in WHERE state_sha256 = %s RETURNING"
                " browser_sha256, workspace_id, redirect_uri, nonce, code_verifier,"
                " claim_sha256, created_at, expires_at > clock_timestamp(),"
                " step_up_session_id, step_up_requested_at",
                [_sha256(state)],
            ).fetchone()
    except psycopg.Error as error:
        log.warning("sign-in could not be read: %s", type(error).__name__)
        return _to_console("unavailable")
    if row is None:
        return _to_console("unknown_sign_in")
    kept, workspace_id, redirect_uri, nonce, verifier, claim_sha, created, live = row[:8]
    stepped, requested_at = row[8], row[9]
    if not browser or not hmac.compare_digest(_sha256(browser), kept):
        return _to_console("other_browser")
    if not live:
        return _to_console("expired", unbind)
    request = AuthRequest(
        url="",
        redirect_uri=redirect_uri,
        state=state,
        nonce=nonce,
        code_verifier=verifier,
        created_at=created,
    )
    try:
        assertion = sign_in(
            signin.provider,
            Callback(
                request=request,
                state=state,
                code=params.get("code") or None,
                error=params.get("error") or None,
            ),
            signin.clock(),
        )
    except AuthRefused as refused:
        log.info("sign-in refused: %s", refused)
        return _to_console(refused.code, unbind)
    except AuthError as error:
        log.warning("sign-in failed: %s", error)
        return _to_console("issuer_unavailable", unbind)
    if stepped is not None:
        return _step_up(signin, connect, assertion, stepped, requested_at, unbind)
    waiver = waiver_of(signin.provider)
    instead: str | None = None  # said in place of not_a_member (an unclaimed declaration)
    try:
        with connect() as conn:
            if claim_sha is not None:
                outcome = principals.redeem_owner_claim_by_hash(
                    conn, workspace_id, claim_sha, assertion, signin.clock(), waiver
                )
                if isinstance(outcome, str):
                    conn.commit()  # a mismatch's attempt is kept
                    return _to_console(outcome, unbind)
            else:
                found = principals.claim_owner_on_sign_in(
                    conn, workspace_id, assertion, signin.clock(), waiver
                )
                instead = found if isinstance(found, str) else None
            session = principals.start_session(
                conn, workspace_id, assertion, now=signin.clock(), waiver=waiver
            )
    except ApiError as error:
        reason = error.reason_code or "refused"
        if reason == "not_a_member" and instead is not None:
            reason = instead
        return _to_console(reason, unbind)
    except psycopg.Error as error:
        log.warning("session could not be started: %s", type(error).__name__)
        return _to_console("unavailable", unbind)
    return _to_console(None, unbind, _session_cookie(session, signin.clock(), secure=secure))


def _step_up(
    signin: SignIn,
    connect: Callable[[], Conn],
    assertion: Assertion,
    session_id: str,
    requested_at: dt.datetime,
    unbind: str,
) -> Reply:
    """Finish a step-up: the assertion must evidence a fresh factor and name the stepped-up
    session's own principal; then that session records it. Any refusal leaves it as it was."""
    # Its age at completion too (`accept_step_up` at the database's clock, the clock the
    # session's record and stepup.check are judged by): a factor aged past the step-up age
    # while the sign-in was pending, or dated later than that clock by any amount, is refused.
    who = assertion.principal
    try:
        with connect() as conn:
            clock = conn.execute("SELECT clock_timestamp()").fetchone()
            assert clock is not None
            try:
                accept_step_up(assertion, Reauth(signin.step_up_max_age, requested_at), clock[0])
            except AuthRefused as refused:
                log.info("step-up refused: %s", refused)
                return _to_console(refused.code, unbind)
            session = principals.session_by_id(conn, session_id)
            if session is None:
                return _to_console("no_session", unbind)
            row = conn.execute(
                "SELECT id FROM sortyard.principal WHERE issuer = %s AND subject = %s",
                [who.issuer, who.subject],
            ).fetchone()
            if row is None or row[0] != session.member.principal_id:
                return _to_console("other_principal", unbind)
            recorded = principals.record_step_up(
                conn, session_id, row[0], assertion, signin.step_up_max_age
            )
            if recorded is None:
                # Gone meanwhile, a session under the I114 waiver, or the factor aged past the
                # step-up age by the time the session's lock was held: never stepped up.
                still = principals.session_by_id(conn, session_id)
                return _to_console("no_session" if still is None else "step_up_refused", unbind)
    except psycopg.Error as error:
        log.warning("step-up could not be recorded: %s", type(error).__name__)
        return _to_console("unavailable", unbind)
    return _to_console(None, unbind)


def sign_out(
    signin: SignIn | None, connect: Callable[[], Conn], headers: Mapping[str, str]
) -> Reply:
    """End the session of the cookie (or of a ``sys_`` bearer) and clear the cookie."""
    token = session_token(headers)
    if token is not None and not console_header(headers):
        return _problem(ApiError(403, "Forbidden", f"the {CSRF_HEADER} header is required", "csrf"))
    if token is None:
        value = header(headers, "Authorization") or ""
        scheme, _, bearer = value.partition(" ")
        if scheme.lower() == "bearer" and bearer.strip().startswith(principals.SESSION_PREFIX):
            token = bearer.strip()
    if token is not None:
        try:
            with connect() as conn:
                principals.revoke_session(conn, token)
        except psycopg.Error as error:
            log.warning("sign-out could not be written: %s", type(error).__name__)
            return _problem(
                ApiError(503, "Service Unavailable", "database unavailable", "database")
            )
    secure = signin.config.secure if signin is not None else True
    cleared = _cookie(SESSION_COOKIE, "", path="/", max_age=0, same_site="Strict", secure=secure)
    return Reply(204, (("Set-Cookie", cleared), ("Cache-Control", "no-store")))


def extend(signin: SignIn | None, connect: Callable[[], Conn], headers: Mapping[str, str]) -> Reply:
    """Move the end of the cookie's live session to a full session length from now, and send
    its cookie again. Any refusal leaves the session, and the browser's cookie, as they were."""
    value = header(headers, "Authorization") or ""
    if value.partition(" ")[0].lower() == "bearer":
        return _problem(
            ApiError(403, "Forbidden", "only a console's session cookie is extended", "cookie_only")
        )
    token = session_token(headers)
    if token is None:
        return _problem(
            ApiError(401, "Unauthorized", "a session cookie is required", "unauthenticated")
        )
    console = console_header(headers)
    if not console:
        return _problem(ApiError(403, "Forbidden", f"the {CSRF_HEADER} header is required", "csrf"))
    try:
        with connect() as conn:
            # The header names whose session the tab checked, as for every write by the cookie
            # (`sortyard.api.routing`).
            session = principals.extend_session(conn, token, console)
            if session is None:
                changed = principals.live_session(conn, token) is not None
    except psycopg.Error as error:
        log.warning("session could not be extended: %s", type(error).__name__)
        return _problem(ApiError(503, "Service Unavailable", "database unavailable", "database"))
    if session is None:
        if changed:
            detail = "the session cookie is not the session this console checked"
            return _problem(ApiError(401, "Unauthorized", detail, "session_changed"))
        return _problem(
            ApiError(401, "Unauthorized", "unknown or expired session", "unauthenticated")
        )
    now = signin.clock() if signin is not None else dt.datetime.now(dt.UTC)
    secure = signin.config.secure if signin is not None else True
    ends = session.expires_at.astimezone(dt.UTC).isoformat().replace("+00:00", "Z")
    reply = _json(200, {"expires_at": ends})
    held = _session_cookie(session, now, secure=secure)
    kept = (("Cache-Control", "no-store"), ("Set-Cookie", held))
    return Reply(reply.status, reply.headers + kept, reply.body)
