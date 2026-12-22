"""From an HTTP request to an operation's answer: route, authenticate, authorize, run.

The order is the contract's: an unknown route is 404; a missing or unknown token is 401 (a
bearer token, or a person's session: a ``sys_`` bearer or the console's session cookie,
`sortyard.api.signin`; a non-GET by the cookie without the console's header is 403); a
role outside the operation's ``x-sortyard-roles`` (permissions.OPERATIONS), or a token of
another workspace, is 403 — all before any object is read or the body is looked at. Then the
body is parsed (400 if malformed) and the handler runs inside one transaction; its refusals
are RFC 9457 problems.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, unquote

import psycopg

from sortyard.api import auth, credentials, events, handlers, permissions, signin, store
from sortyard.api import budgets as _budgets  # noqa: F401  (registers its handlers)
from sortyard.api import connections as _connections  # noqa: F401  (registers its handlers)
from sortyard.api import definitions as _definitions  # noqa: F401  (registers its handlers)
from sortyard.api import drain as _drain  # noqa: F401  (registers its handlers)
from sortyard.api import evals as _evals  # noqa: F401  (registers its handlers)
from sortyard.api import members as _members  # noqa: F401  (registers its handlers)
from sortyard.api import model_credentials as _model_credentials  # noqa: F401  (registers its handlers)
from sortyard.api import notify as _notify  # noqa: F401  (registers its handlers)
from sortyard.api import requests as _requests  # noqa: F401  (registers its handlers)
from sortyard.api import subscriptions as _subscriptions  # noqa: F401  (registers its handlers)
from sortyard.api import tokens as _tokens  # noqa: F401  (registers its handlers)
from sortyard.api import usage as _usage  # noqa: F401  (registers its handlers)
from sortyard.api import view_requests as _view_requests  # noqa: F401  (registers its handlers)
from sortyard.api import views as _views  # noqa: F401  (registers its handlers)
from sortyard.api.store import ApiError, Conn

log = logging.getLogger("sortyard.api")

PROBLEM = "application/problem+json"
#: Operations whose handlers see a query parameter given with an empty value (`?since=`) as
#: given, so they refuse it as malformed (400) instead of reading it as absent.
KEEPS_BLANK = frozenset({"listRuns", "getItemThroughput", "getProjectHandActions", "getUsage"})
JSON = "application/json"
BODY_TYPES = {"application/json", "application/merge-patch+json"}


@dataclass(frozen=True)
class Answer:
    status: int
    body: Any = None
    content_type: str = JSON


def match(method: str, path: str) -> tuple[permissions.Operation, dict[str, str]] | None:
    for op in permissions.OPERATIONS.values():
        if op.method != method:
            continue
        found = op.pattern.match(path)
        if found:
            return op, {k: unquote(v) for k, v in found.groupdict().items()}
    return None


def problem(error: ApiError) -> Answer:
    return Answer(error.status, error.problem(), PROBLEM)


def header(headers: Mapping[str, str], name: str) -> str | None:
    """A request header by name, in any casing (HTTP header names are case-insensitive)."""
    wanted = name.lower()
    return next((value for key, value in headers.items() if key.lower() == wanted), None)


def bearer(headers: Mapping[str, str]) -> str | None:
    value = headers.get("Authorization") or headers.get("authorization") or ""
    scheme, _, token = value.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def parse_body(raw: bytes, content_type: str | None) -> Any:
    if not raw:
        return None
    media = (content_type or JSON).split(";", 1)[0].strip().lower()
    if media not in BODY_TYPES:
        raise ApiError(400, "Bad Request", f"unsupported Content-Type {media!r}", "malformed")
    try:
        return json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ApiError(400, "Bad Request", f"body is not JSON: {exc}", "malformed") from None


def dispatch(
    method: str,
    target: str,
    headers: Mapping[str, str],
    raw_body: bytes,
    connect: Callable[[], Conn],
    token_ttl_seconds: int = auth.DEFAULT_TTL_SECONDS,
    signal_item: handlers.SignalItem | None = None,
    kernel: handlers.Kernel | None = None,
    credential_store: credentials.Credentials | None = None,
    step_up_provider: Any = None,
) -> Answer | None:
    """The answer to one request, or None when no operation has this route."""
    path, _, query_string = target.partition("?")
    routed = match(method, path)
    if routed is None:
        return None
    op, params = routed
    token = bearer(headers)
    # A person signed in through the console holds the session as a cookie (signin.py); the
    # console names, in its header, whose session it believes it holds.
    console: str | None = None
    if token is None:
        token = signin.session_token(headers)
        if token is not None:
            console = signin.console_header(headers)
            if method != "GET" and not console:
                return problem(
                    ApiError(
                        403,
                        "Forbidden",
                        f"a request authenticated by the session cookie needs the "
                        f"{signin.CSRF_HEADER} header",
                        "csrf",
                    )
                )
    if token is None:
        return problem(
            ApiError(401, "Unauthorized", "a bearer token is required", "unauthenticated")
        )
    try:
        conn = connect()
    except psycopg.Error as exc:
        log.warning("database unavailable: %s", exc)
        return problem(ApiError(503, "Service Unavailable", "database unavailable", "database"))
    try:
        with conn:
            return _authorized(
                conn,
                op,
                params,
                query_string,
                token,
                headers,
                raw_body,
                token_ttl_seconds,
                signal_item,
                kernel,
                credential_store,
                console,
                connect,
                step_up_provider,
            )
    except psycopg.Error as exc:
        log.exception("database error in %s", op.operation_id)
        return problem(ApiError(500, "Internal Server Error", type(exc).__name__, "database"))


def _caller(
    conn: Conn,
    op: permissions.Operation,
    workspace_id: str | None,
    token: str,
    headers: Mapping[str, str],
    console: str | None,
) -> auth.Principal:
    """The principal a request is made as, refused (ApiError) as the §7 matrix refuses it: an
    unknown or expired token, a session cookie not the one the console checked, an acting
    identity not the caller's, a role the operation does not permit, another workspace's."""
    principal = auth.authenticate(conn, token)
    if principal is None:
        raise ApiError(401, "Unauthorized", "unknown or expired token", "unauthenticated")
    if console is not None:
        # By the cookie: a write must name the session's own principal, and no request may
        # name another one (the tab checked one person's session; the cookie now holds
        # another's). `1` is the console before it knows whose session it holds: reads only.
        named = console == principal.actor.get("id")
        if not named and (op.method != "GET" or console != "1"):
            raise ApiError(
                401,
                "Unauthorized",
                "the session cookie is not the session this console checked",
                "session_changed",
            )
    identity_id = header(headers, auth.ACTING_IDENTITY_HEADER)
    if identity_id:
        principal = auth.act_as(conn, principal, identity_id)
    if principal.role not in op.roles:
        raise ApiError(
            403,
            "Forbidden",
            f"role {principal.role!r} may not {op.operation_id} "
            f"(permitted: {', '.join(sorted(op.roles))})",
            "role",
        )
    # Operations outside /v1/workspaces/{workspace_id} (getSession) take it from the token.
    if principal.workspace_id != (workspace_id or principal.workspace_id):
        raise ApiError(403, "Forbidden", "the token belongs to another workspace", "workspace")
    return principal


def _authorized(
    conn: Conn,
    op: permissions.Operation,
    params: dict[str, str],
    query_string: str,
    token: str,
    headers: Mapping[str, str],
    raw_body: bytes,
    token_ttl_seconds: int,
    signal_item: handlers.SignalItem | None,
    kernel: handlers.Kernel | None,
    credential_store: credentials.Credentials | None = None,
    console: str | None = None,
    connect: Callable[[], Conn] | None = None,
    step_up_provider: Any = None,
) -> Answer:
    try:
        principal = _caller(conn, op, params.get("workspace_id"), token, headers, console)
    except ApiError as error:
        return problem(error)
    workspace_id = params.pop("workspace_id", principal.workspace_id)
    try:
        body = parse_body(raw_body, headers.get("Content-Type") or headers.get("content-type"))
        request = handlers.Request(
            conn=conn,
            principal=principal,
            workspace_id=workspace_id,
            params=params,
            query=dict(parse_qsl(query_string, keep_blank_values=op.operation_id in KEEPS_BLANK)),
            blank=frozenset(k for k, v in parse_qsl(query_string, keep_blank_values=True) if not v),
            body=body,
            raw_body=raw_body,
            token_ttl_seconds=token_ttl_seconds,
            signal_item=signal_item,
            kernel=kernel,
            credentials=credential_store,
            connect=connect,
            step_up_provider=step_up_provider,
            headers=headers,
        )
        if body is None and method_takes_body(op):
            raise ApiError(400, "Bad Request", "a JSON body is required", "malformed")
        with (
            conn.transaction(),
            store.caller(
                principal.actor, auth.on_behalf_of(conn, principal), principal.break_glass
            ),
        ):
            reply = handlers.HANDLERS[op.operation_id](request)
            read = PROTECTED_READS.get(op.operation_id)
            if read is not None and 200 <= reply.status < 300:
                kind, param = read
                oid = params.get(param) if param else workspace_id
                store.audit_read(conn, workspace_id, principal.actor, kind, oid or workspace_id)
        if request.after_commit:
            conn.commit()  # what the handler wrote is seen before what waited for it is done
            for then in request.after_commit:
                then()
    except ApiError as error:
        return problem(error)
    if isinstance(reply.body, events.EventStream):
        # Written by the service once this request's transaction has ended (streamEvents). It
        # goes on only while its caller may still read: the token (or session) is checked
        # again as this request's was, with its role, workspace and project scope, and its
        # actor is the one the stream opened for.
        actor = principal.actor

        def authorized(again: Conn) -> float | None:
            try:
                now = _caller(again, op, workspace_id, token, headers, console)
                handlers.workspace_wide(now, "the Event Ledger")
            except ApiError:
                return None
            if now.actor != actor:
                return None
            # When the token expires (as time.time() counts): no write may outlast it.
            return now.expires_at.timestamp() if now.expires_at is not None else math.inf

        reply.body.authorized = authorized
        return Answer(reply.status, reply.body, events.EVENT_STREAM)
    return Answer(reply.status, reply.body, JSON)


#: The reads of protected resources (SY-DEC-028 (4)): each answered one writes an AuditLog
#: entry, action ``read``, naming the resource kind and id (the path parameter named here, or
#: the workspace for a workspace-wide resource) and both parties, never the content.
PROTECTED_READS: dict[str, tuple[str, str | None]] = {
    "getItem": ("item", "item_id"),
    "getItemLog": ("item_log", "item_id"),
    "getView": ("view", "view_id"),
    "listCredentials": ("credentials", None),
}


# The largest body an operation reads, where it is capped: the service refuses a longer one
# (413) before reading it.
BODY_LIMITS = {"setCredential": credentials.MAX_BODY}


def body_limit(method: str, path: str) -> int | None:
    routed = match(method, path.partition("?")[0])
    return BODY_LIMITS.get(routed[0].operation_id) if routed else None


# Operations whose request body the spec marks required.
def method_takes_body(op: permissions.Operation) -> bool:
    return op.operation_id in _BODY_REQUIRED


_BODY_REQUIRED = {
    "createTask", "updateTask", "claimTask", "advanceTask", "handBackTask", "blockTask",
    "unblockTask", "cancelTask", "requeueTask", "createLane", "updateLane", "createPolicy",
    "proposePolicyVersion", "createDecision", "answerDecision", "submitStageRunResult",
    "createAlert", "instructIntegrator", "createRoleBinding", "issueServiceAccountToken",
    "issueOperatorToken",
    "requestItemChange", "amendItem", "admitItem", "createBacklogEntry", "updateBacklogEntry",
    "createAdhocJob",
    "rankBacklogEntry", "dropBacklogEntry", "updateProviderConfig", "setCredential",
    "submitClaudeSignIn", "adoptDefinitionVersion", "checkDefinition", "setPersonalCredential",
    "updateStageCredentialSetting", "updateItemCredentialSetting", "startDrain", "resumeDrain",
    "createEval", "proposeEvalVersion", "createEvalRun", "saveView", "putConnection",
    "putBudget", "changeMemberRole", "createViewRequest",
    "startAddressBinding", "setNotifyPreferences", "recordDeliveryOutcome",
    "submitNotificationAnswer",
}  # fmt: skip
