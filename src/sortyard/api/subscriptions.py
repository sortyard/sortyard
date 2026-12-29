"""Subscription sign-in and status (owner intents I96, I98, I106): what Settings > Subscriptions
calls.

Codex signs in by device code (`startCodexSignIn`, `pollCodexSignIn`, `cancelCodexSignIn`): the
API asks the issuer for a user code, the person enters it at the verification URL, and a poll
that finds the grant approved exchanges it for the Codex CLI's tokens and writes them, as the
CLI's `auth.json`, to the named credential `byos/codex/<name>` in the credential store. A flow
lives in `sortyard.sign_in_flow` so any API replica can poll it; a poll holds the flow's row
lock, so two polls never exchange one grant twice. No answer, problem, audit entry or log line
carries a token: the flow answers pending, complete, failed or expired, with a reason.

`listSubscriptions` answers each subscription credential's state from the store's metadata
and `sortyard.credential_status` (what the sign-in learned, and what a keeper reports): valid,
expiring, refresh-failed, expired, or unknown (set some other way, so nothing is known of it).
A provider with no credential is missing, by having none listed.

Workspace-level credentials only (I98): every sign-in is the workspace's, and only a
workspace-wide admin or operator starts, polls, submits or cancels one (SY-DEC-033). A
sign-in never writes a personal credential (SY-DEC-028 (3)): its name may not be one's slot nor,
for a new credential, a personal name's shape; a completed one is registered as the
workspace's shared credential for the resolver (`sortyard.credential_precedence`). Personal
credentials are not listed here: they are their owners' alone.
"""

from __future__ import annotations

import base64
import contextlib
import json
import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from sortyard import credential_precedence
from sortyard.api import credentials, permissions, store
from sortyard.api.handlers import Reply, Request, closed, handles, workspace_wide
from sortyard.api.store import ApiError, Doc, conflict, not_found, unprocessable
from sortyard.api.subscription_ports import (
    ClaudeChannel,
    CodexError,
    CodexIssuer,
    DeviceCodeOff,
    Grant,
)
from sortyard.secrets import CredentialStoreError, Unconfirmed, slots
from sortyard.secrets import revision as slot_revision
from sortyard.secrets.capacity import marked
from sortyard.secrets.revision import Slots

FLOW_MINUTES = 15
#: A Codex access token this close to its expiry, not refreshed for as long, is expiring (the
#: legacy keeper's rule: refresh under 5 days left; warn under 3 days and not refreshed).
CODEX_EXPIRING = timedelta(days=3)
#: A Claude long-lived token this close to its expiry is expiring.
CLAUDE_EXPIRING = timedelta(days=30)
PROVIDERS = {"claude": "byos/claude", "codex": "byos/codex"}
#: The roles that sign a subscription in, and so may see a pending sign-in (SY-DEC-033).
SIGNS_IN = permissions.OPERATIONS["startCodexSignIn"].roles

_FLOW = (
    "SELECT flow_id, provider, name, state, reason, device_auth_id, user_code,"
    " authorization_code, code_verifier, interval_seconds, expires_at, revision, created_by,"
    " account,"
    " expires_at <= clock_timestamp() AS lapsed"
    " FROM sortyard.sign_in_flow WHERE workspace_id = %s"
)
#: How long an ended flow is kept, as the answer to a later poll.
ENDED_KEPT = "1 hour"


class _Ports(NamedTuple):
    store: Slots
    codex: CodexIssuer
    claude: ClaudeChannel | None


def _credentials(req: Request) -> _Ports:
    """The store and the issuer, reached as the credential operations reach the store
    (credentials.py): in the installation's credential workspace only (unset: 503
    credential_workspace; another workspace: 404), the store opened once (else 503
    credential_store)."""
    access = credentials.credential_access(req)
    store_ = credentials.slots_of(req, access)
    if access.codex is None:
        raise ApiError(
            503,
            "Service Unavailable",
            "this API service has no Codex issuer configured",
            "credential_store",
        )
    return _Ports(store_, access.codex, access.claude)


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z") if value else None


def _view(row: Doc, issuer_url: str) -> Doc:
    """A flow as the API answers it: the user code and where to enter it only while pending."""
    view: Doc = {
        "flow_id": row["flow_id"],
        "provider": row["provider"],
        "name": row["name"],
        "state": row["state"],
        "reason": row["reason"],
        "expires_at": _iso(row["expires_at"]),
    }
    if row["state"] == "pending" and row["provider"] == "codex":
        view["user_code"] = row["user_code"]
        view["verification_url"] = issuer_url
        view["interval_seconds"] = row["interval_seconds"]
    return view


def _end(req: Request, flow_id: str, state: str, reason: str) -> Doc:
    """End a flow: its state and reason are kept, for an hour, as the answer to a later poll;
    what the issuer gave for the grant is not."""
    with req.conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            "UPDATE sortyard.sign_in_flow SET state = %s, reason = %s"
            + _CLEARED
            + " WHERE workspace_id = %s AND flow_id = %s",
            (state, reason, req.workspace_id, flow_id),
        )
        row = cursor.execute(_FLOW + " AND flow_id = %s", (req.workspace_id, flow_id)).fetchone()
    assert row is not None
    return row


_CLEARED = (
    ", device_auth_id = NULL, user_code = NULL, authorization_code = NULL,"
    " code_verifier = NULL, ended_at = clock_timestamp()"
)


def _expire_lapsed(req: Request, store_: Slots) -> None:
    """End the flows whose window has passed, and delete those that ended over an hour ago,
    but a flow whose write the store still holds (the store's revision of its slot is the
    flow's id): that flow is the record of whose the value is (`credential_precedence.
    recorded_writers`), and without it a value stored before the registry would be taken for
    the workspace's with the newest audit entry. When the store does not answer, none is
    deleted (the next sweep tries again)."""
    req.conn.execute(
        "UPDATE sortyard.sign_in_flow SET state = 'expired', reason = %s"
        + _CLEARED
        + " WHERE workspace_id = %s AND state = 'pending' AND expires_at <= clock_timestamp()",
        (_EXPIRED, req.workspace_id),
    )
    try:
        revisions = credential_precedence.stored_revisions(store_)
    except CredentialStoreError:
        return
    held = sorted((slot, rev) for slot, rev in revisions.items() if rev is not None)
    req.conn.execute(
        "DELETE FROM sortyard.sign_in_flow f WHERE f.ended_at < clock_timestamp() - %s::interval"
        " AND NOT EXISTS (SELECT 1 FROM unnest(%s::text[], %s::text[]) AS s (slot, revision)"
        " WHERE s.revision = f.flow_id AND s.slot = 'byos/' || f.provider || '/' || f.name)",
        (ENDED_KEPT, [h[0] for h in held], [h[1] for h in held]),
    )


_EXPIRED = f"the {FLOW_MINUTES}-minute approval window passed without approval"


def _locked_flow(req: Request, provider: str) -> Doc:
    flow_id = req.params["flow_id"]
    with req.conn.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(
            _FLOW + " AND flow_id = %s AND provider = %s FOR UPDATE",
            (req.workspace_id, flow_id, provider),
        ).fetchone()
    if row is None:
        raise not_found("sign-in flow", flow_id)
    return row


def _shared_only(req: Request, store_: Slots, slot: str) -> None:
    """A sign-in signs the workspace in: it never writes a personal credential's slot, nor a
    new one under a personal name's shape (SY-DEC-028 (3); credential_precedence). The early
    answer: the reservation (`reserve_shared`) decides again, under the slot's lock."""
    try:
        found = store_.describe(slot)
    except CredentialStoreError as error:
        raise ApiError(503, "Service Unavailable", str(error), "credential_store") from None
    revision = found.get("revision") or None
    credential_precedence.check_shared_slot(
        req.conn, req.workspace_id, slot, stored=bool(found.get("set")), revision=revision
    )


def _typed_name(body: Doc) -> str:
    """The credential name a sign-in writes: what the person typed, slugified.

    A name is typed by a person, not picked from a list, so it is normalized
    (slots.slugify), never refused for its shape but in two cases: a name with no
    letter or digit in it, which has no slug to store under, and a name with a personal
    credential's shape (slots.is_reserved, SY-DEC-028 (3)): a sign-in signs the workspace
    in, and every personal credential's slot has that shape, so a sign-in never reaches one.
    """
    name = body.get("name", slots.DEFAULT)
    if not isinstance(name, str):
        raise unprocessable("name must be a string")
    slug = slots.slugify(name)
    if not slug:
        raise unprocessable("that name has no letters or digits: type a name with at least one")
    if slots.is_reserved(slug):
        raise unprocessable(
            f"{slug!r} has the shape reserved for personal credentials: type another name",
            "credential_slot",
        )
    return slug


def _not_shared(req: Request, store_: Slots, slot: str) -> str | None:
    """Why a sign-in may not complete at ``slot`` (a personal credential's, another
    workspace's, or a personal name's shape), under the slot's write lock until the request's
    transaction ends; None when it may. Whose the slot is is decided by the store's revision
    of the value there as read now, under that lock (`foreign_slot`), never one read before."""
    credential_precedence.lock_for_write(req.conn)
    req.conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"credential:{slot}",))
    if slots.is_reserved(slot.rpartition("/")[2]):
        return f"{slot!r} has the shape reserved for personal credentials"
    revision = credential_precedence.locked_revision(store_, slot)
    return credential_precedence.foreign_slot(req.conn, req.workspace_id, slot, revision)


# --- Codex by device code ---------------------------------------------------------------------


@handles("startCodexSignIn")
def start_codex_sign_in(req: Request) -> Reply:
    workspace_wide(req.principal, "the workspace's subscriptions")
    # A sign-in writes a workspace-shared credential: a session's workspace role decides, as
    # for the credential API (role=member and viewer refused, SY-DEC-028 (2).4).
    credentials.shared_write(req)
    creds = _credentials(req)
    body = req.body if req.body is not None else {}
    if not isinstance(body, dict):
        raise unprocessable("the body must be a JSON object")
    closed(body, {"name"})
    name = _typed_name(body)
    _shared_only(req, creds.store, f"byos/codex/{name}")
    # One live flow per credential name: concurrent starts queue on this lock.
    req.conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext(%s))",
        (f"sign_in:{req.workspace_id}:codex:{name}",),
    )
    _expire_lapsed(req, creds.store)
    with req.conn.cursor(row_factory=dict_row) as cursor:
        live = cursor.execute(
            _FLOW + " AND provider = 'codex' AND name = %s AND state = 'pending'",
            (req.workspace_id, name),
        ).fetchone()
    if live is not None:
        raise conflict(
            f"a Codex sign-in for credential {name!r} is pending (flow {live['flow_id']}): "
            "finish or cancel it first",
            "sign_in_pending",
        )
    try:
        code = creds.codex.user_code()
    except DeviceCodeOff:
        raise unprocessable(
            "device-code login is not enabled for this ChatGPT account: turn on ChatGPT, "
            'Settings, Security, "Allow device code login", then start again',
            "device_code_off",
        ) from None
    except CodexError as error:
        raise ApiError(503, "Service Unavailable", str(error), "provider") from None
    flow_id = "codex-" + secrets.token_hex(12)
    # The locks every credential write takes, in their one order (the registry's, shared; the
    # slot's advisory lock; then the slot's revision row), before the revision row is locked
    # here: a rotation or a removal takes them in this order too, so neither waits on the other
    # holding the next one.
    credential_precedence.lock_for_write(req.conn)
    req.conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext(%s))", (f"credential:byos/codex/{name}",)
    )
    # The flow's revision of its slot, given once, here (R3): its store is a compare-and-set
    # against it, refused once anything else wrote or removed the slot since.
    given = _issue(req, f"byos/codex/{name}")
    with req.conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            "INSERT INTO sortyard.sign_in_flow (workspace_id, flow_id, provider, name, state,"
            " device_auth_id, user_code, interval_seconds, expires_at, created_by, revision)"
            " VALUES (%s, %s, 'codex', %s, 'pending', %s, %s, %s,"
            " clock_timestamp() + make_interval(mins => %s), %s, %s)",
            (
                req.workspace_id,
                flow_id,
                name,
                code.device_auth_id,
                code.user_code,
                code.interval_seconds,
                FLOW_MINUTES,
                Jsonb(req.actor),
                given,
            ),
        )
        row = cursor.execute(_FLOW + " AND flow_id = %s", (req.workspace_id, flow_id)).fetchone()
    assert row is not None
    # Committed with the flow, before any poll writes the store: the value a poll writes lands
    # under a committed row saying it is the workspace's, whatever becomes of that poll's own
    # transaction (SY-DEC-028 (3)).
    credential_precedence.reserve_shared(
        req.conn, req.workspace_id, f"byos/codex/{name}", creds.store
    )
    return Reply(201, _view(row, creds.codex.verification_url))


@handles("pollCodexSignIn")
def poll_codex_sign_in(req: Request) -> Reply:
    workspace_wide(req.principal, "the workspace's subscriptions")
    # A sign-in writes a workspace-shared credential: a session's workspace role decides, as
    # for the credential API (role=member and viewer refused, SY-DEC-028 (2).4).
    credentials.shared_write(req)
    creds = _credentials(req)
    row = _locked_flow(req, "codex")
    url = creds.codex.verification_url
    if row["state"] != "pending":
        return Reply(200, _view(row, url))
    if row["lapsed"]:
        return Reply(200, _view(_end(req, row["flow_id"], "expired", _EXPIRED), url))
    flow, slot = row["flow_id"], f"byos/codex/{row['name']}"
    try:
        written = creds.store.describe(slot).get("revision") == flow
    except CredentialStoreError as error:
        raise ApiError(503, "Service Unavailable", str(error), "credential_store") from None
    if written:
        # An earlier poll wrote this flow's credential and failed before its records were
        # committed: finish them, without asking the issuer again (the code is single-use).
        if (taken := _not_shared(req, creds.store, slot)) is not None:
            reason = f"signed in, but the credential is not the workspace's: {taken}"
            return Reply(200, _view(_end(req, flow, "failed", reason), url))
        # Read again under the slot's lock: a removal or rotation since leaves nothing.
        try:
            still = creds.store.describe(slot).get("revision") == flow
        except CredentialStoreError as error:
            raise ApiError(503, "Service Unavailable", str(error), "credential_store") from None
        if not still or not _holds_flow_write(req, slot, row):
            reason = "the credential was removed or written again before this sign-in finished"
            return Reply(200, _view(_end(req, flow, "failed", reason), url))
        return Reply(200, _view(_complete(req, row, slot, None), url))
    try:
        if row["authorization_code"] is None:
            grant = creds.codex.poll(row["device_auth_id"], row["user_code"])
            if grant is None:
                return Reply(200, _view(row, url))
            # Kept, so a poll whose exchange gets no answer is followed by one that tries it
            # again rather than asking for the grant anew.
            req.conn.execute(
                "UPDATE sortyard.sign_in_flow SET authorization_code = %s, code_verifier = %s"
                " WHERE workspace_id = %s AND flow_id = %s",
                (grant.authorization_code, grant.code_verifier, req.workspace_id, flow),
            )
        else:
            grant = Grant(row["authorization_code"], row["code_verifier"])
        tokens = creds.codex.exchange(grant)
    except CodexError as error:
        if error.transient:
            return Reply(200, {**_view(row, url), "reason": f"{error}; still waiting"})
        return Reply(200, _view(_end(req, flow, "failed", str(error)), url))
    document, claims = codex_auth_json(tokens)
    if (taken := _not_shared(req, creds.store, slot)) is not None:
        reason = f"signed in, but the credential is not the workspace's to write: {taken}"
        return Reply(200, _view(_end(req, flow, "failed", reason), url))
    if not credential_precedence.claimed(req.conn, req.workspace_id, slot):
        # The flow's reservation is gone (the credential was removed meanwhile): nothing is
        # written that no committed row says is the workspace's.
        reason = "signed in, but the credential's slot was released meanwhile: start again"
        return Reply(200, _view(_end(req, flow, "failed", reason), url))
    try:
        # The write names the flow, so a retry can tell that it happened. A compare-and-set on
        # the revision the flow was given at its start (R3), committed on a connection of its
        # own before this flow's records: a poll whose records then fail is finished by the
        # next, which finds the slot at this flow's write (the code is single-use). Refused, or
        # failed in the store, it moves nothing.
        with req.conn.transaction():
            creds.store.write(
                slot,
                req.workspace_id,
                row["revision"] or 0,  # a flow given none holds no revision: refused
                {"auth.json": document},
                writer=flow,
            )
    except slot_revision.Refused as refused:
        reason = f"signed in, but the credential was not written: {refused}"
        return Reply(200, _view(_end(req, flow, "failed", reason), url))
    except (CredentialStoreError, ValueError) as error:
        reason = f"signed in, but the credential store refused the write: {error}"
        return Reply(200, _view(_end(req, flow, "failed", reason), url))
    return Reply(200, _view(_complete(req, row, slot, claims), url))


def _holds_flow_write(req: Request, slot: str, row: Doc) -> bool:
    """Whether the slot's revision in the database is still the one this flow's own write
    moved it to (the revision it was given, plus one) and not a tombstone: nothing wrote or
    removed the slot since (R3). Read under the slot's lock."""
    found = slot_revision.current(req.conn, slot)
    given = row.get("revision")
    return (
        found is not None
        and given is not None
        and not found.deleted
        and found.revision == given + 1
        and found.workspace_id == req.workspace_id
    )


def _issue(req: Request, slot: str) -> int:
    """A new sign-in's revision of ``slot`` (`sortyard.secrets.revision.issue`): 409 when
    another workspace holds the slot."""
    try:
        return slot_revision.issue(req.conn, slot, req.workspace_id)
    except slot_revision.Refused as refused:
        raise conflict(str(refused), refused.code) from None


def _complete(req: Request, row: Doc, slot: str, claims: Doc | None) -> Doc:
    """The records of a credential this flow wrote: its status, the audit entry, the flow's
    end. `claims` is None when a retry finishes them: who signed in and the token's expiry were
    known only to the poll that wrote it, so the status says the expiry is not known."""
    claims = claims or {}
    who = claims.get("email") or claims.get("account_id")
    credential_precedence.register_shared(req.conn, req.workspace_id, slot)
    record_status(
        req, slot, revision=row["flow_id"], signed_in_as=who, access_expires_at=claims.get("exp")
    )
    store.record(
        req.conn,
        req.workspace_id,
        req.actor,
        "credential",
        slot,
        action="update",
        transition="sign_in",
        before=None,
        after={"slot": slot, "keys": ["auth.json"], "by": "codex device-code sign-in"},
    )
    return _end(req, row["flow_id"], "complete", f"signed in as {who}" if who else "signed in")


@handles("cancelCodexSignIn")
def cancel_codex_sign_in(req: Request) -> Reply:
    workspace_wide(req.principal, "the workspace's subscriptions")
    # A sign-in writes a workspace-shared credential: a session's workspace role decides, as
    # for the credential API (role=member and viewer refused, SY-DEC-028 (2).4).
    credentials.shared_write(req)
    creds = _credentials(req)
    row = _locked_flow(req, "codex")
    if row["state"] == "pending":
        who = req.actor.get("id") or "an admin or operator"
        row = _end(req, row["flow_id"], "failed", f"cancelled by {who}")
    return Reply(200, _view(row, creds.codex.verification_url))


# --- Claude Code by authorize URL and code ----------------------------------------------------
#
# Claude Code has no device code: `claude setup-token` prints an authorize URL, the person signs
# in and pastes back a code, and the CLI prints a long-lived token. The CLI is not in the API's
# image, and the API holds no rights on Jobs: the API records the flow and asks for it on the
# channel Secret, the kernel service starts the sign-in Job (services/sign_in_launcher.py), and
# the Job (services/claude_signin.py) reports the URL there, takes the code from there, and
# stages the token, which the kernel service stores under the slot's revision (R3). The token
# never passes through the API. One
# Claude flow at a time in a release, since there is one channel.

#: A setup-token is valid for a year (the legacy record of what the CLI mints).
CLAUDE_TOKEN_LIFETIME = timedelta(days=365)
#: Each step of a pending sign-in, by the channel's state, as `reason` answers it. The console
#: words each one (console/src/words.ts, SIGN_IN_STEPS).
_CLAUDE_PENDING = {
    "requested": "the sign-in is requested",
    "admitting": "preparing the sign-in",
    "starting": "starting the sign-in",
    "awaiting_code": "open the authorize link, sign in, and paste the code shown",
    "verifying": "verifying the code with Claude",
    "storing": "storing the credential",
    # The Job is done and the kernel service has not stored its token yet.
    "complete": "storing the credential",
}


def _channel(req: Request) -> ClaudeChannel:
    """The Claude channel, in the credential workspace only (credentials.py's 503 and 404
    first), and 503 sign_in_unavailable when no sign-in image is configured: no store is
    opened to say so."""
    access = credentials.credential_access(req)
    if access.claude is None:
        raise ApiError(
            503,
            "Service Unavailable",
            "Claude sign-in is not configured for this deployment (kernel.signIn.image names "
            "the image that holds the claude CLI)",
            "sign_in_unavailable",
        )
    return access.claude


def _store_unavailable(error: Exception) -> ApiError:
    return ApiError(503, "Service Unavailable", str(error), "credential_store")


def _channel_failed(error: CredentialStoreError) -> ApiError:
    """A submit's or a cancel's write to the channel failed: 503 `credential_store` when it was
    not made, `outcome_unknown` when it may have been (a poll then says how the sign-in goes)."""
    if isinstance(error, Unconfirmed):
        return ApiError(503, "Service Unavailable", str(error), "outcome_unknown")
    return _store_unavailable(error)


def _claude_view(row: Doc, notes: dict[str, str] | None = None) -> Doc:
    """A Claude flow as the API answers it. While pending its `reason` is the step the channel
    says it is at, and null when the channel says nothing of it: never a step guessed."""
    view = _view(row, "")
    if row["state"] == "pending":
        notes = notes if notes and notes.get("flow") == row["flow_id"] else {}
        view["reason"] = _CLAUDE_PENDING.get(notes.get("state", ""))
        if notes.get("state") == "awaiting_code" and notes.get("authorize-url"):
            view["authorize_url"] = notes["authorize-url"]
    return view


_BUSY = "a Claude sign-in is running or stopping: one runs at a time; finish or cancel it first"


@handles("startClaudeSignIn")
def start_claude_sign_in(req: Request) -> Reply:
    workspace_wide(req.principal, "the workspace's subscriptions")
    # A sign-in writes a workspace-shared credential: a session's workspace role decides, as
    # for the credential API (role=member and viewer refused, SY-DEC-028 (2).4).
    credentials.shared_write(req)
    channel = _channel(req)
    body = req.body if req.body is not None else {}
    if not isinstance(body, dict):
        raise unprocessable("the body must be a JSON object")
    closed(body, {"name"})
    name = _typed_name(body)
    claude_store = credentials.slots_of(req, credentials.credential_access(req))
    _shared_only(req, claude_store, f"byos/claude/{name}")
    req.conn.execute("SELECT pg_advisory_xact_lock(hashtext('sign_in:claude'))")
    req.conn.execute(
        "UPDATE sortyard.sign_in_flow SET state = 'expired', reason = %s,"
        " ended_at = clock_timestamp() WHERE provider = 'claude' AND state = 'pending'"
        " AND expires_at <= clock_timestamp()",
        (_EXPIRED,),
    )
    live = req.conn.execute(
        "SELECT workspace_id, flow_id FROM sortyard.sign_in_flow"
        " WHERE provider = 'claude' AND state = 'pending'"
    ).fetchone()
    if live is not None:
        mine = live[0] == req.workspace_id
        raise conflict(
            f"a Claude sign-in is pending{f' (flow {live[1]})' if mine else ''}: one runs at a "
            "time; finish or cancel it first",
            "sign_in_pending",
        )
    flow_id = "claude-" + secrets.token_hex(12)
    with req.conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            "INSERT INTO sortyard.sign_in_flow (workspace_id, flow_id, provider, name, state,"
            " reason, expires_at, created_by) VALUES (%s, %s, 'claude', %s, 'pending', %s,"
            " clock_timestamp() + make_interval(mins => %s), %s)",
            (
                req.workspace_id,
                flow_id,
                name,
                _CLAUDE_PENDING["requested"],
                FLOW_MINUTES,
                Jsonb(req.actor),
            ),
        )
        row = cursor.execute(_FLOW + " AND flow_id = %s", (req.workspace_id, flow_id)).fetchone()
    assert row is not None
    # The kernel service stores the Job's token later: the slot is the workspace's from now on,
    # so no other workspace takes it before that write lands (SY-DEC-028 (3)).
    credential_precedence.reserve_shared(
        req.conn, req.workspace_id, f"byos/claude/{name}", claude_store
    )
    # The slot's revision this start is accepted against, read under the slot's lock (R3): the
    # kernel service issues the flow its revision only while the slot is still at it, so a
    # removal, rotation or other write that lands before the launch refuses the flow's launch.
    req.conn.execute(
        "UPDATE sortyard.sign_in_flow SET start_revision = %s WHERE flow_id = %s",
        (slot_revision.observe(req.conn, f"byos/claude/{name}"), flow_id),
    )
    try:
        # The channel is taken only while no Job serves it: a cancelled flow's Job holds it
        # until the kernel service has stopped that Job.
        free = channel.request(flow_id, name)
    except CredentialStoreError as error:
        raise _store_unavailable(error) from None
    if not free:
        raise conflict(_BUSY, "sign_in_pending")
    return Reply(201, _claude_view(row, {"flow": flow_id, "state": "requested"}))


def _claude_store(req: Request) -> Slots:
    return credentials.slots_of(req, credentials.credential_access(req))


def _stored_at(req: Request, slot: str, flow_id: str) -> datetime | None:
    """When the Job wrote this flow's token to the store (its write names the flow), or None
    when it has not."""
    try:
        found = _claude_store(req).describe(slot)
    except CredentialStoreError as error:
        raise _store_unavailable(error) from None
    if found.get("revision") != flow_id or not found.get("updated_at"):
        return None
    return datetime.fromisoformat(str(found["updated_at"]).replace("Z", "+00:00"))


@handles("pollClaudeSignIn")
def poll_claude_sign_in(req: Request) -> Reply:
    workspace_wide(req.principal, "the workspace's subscriptions")
    # A sign-in writes a workspace-shared credential: a session's workspace role decides, as
    # for the credential API (role=member and viewer refused, SY-DEC-028 (2).4).
    credentials.shared_write(req)
    channel = _channel(req)
    row = _locked_flow(req, "claude")
    if row["state"] != "pending":
        return Reply(200, _claude_view(row))
    slot = f"byos/claude/{row['name']}"
    # The store is the record of success: a token written for this flow completes it, even
    # when the Job's own report was lost or the poll comes after the flow's deadline.
    stored = _stored_at(req, slot, row["flow_id"])
    if stored is not None:
        if (taken := _not_shared(req, _claude_store(req), slot)) is not None:
            reason = f"signed in, but the credential is not the workspace's: {taken}"
            return Reply(200, _claude_view(_end(req, row["flow_id"], "failed", reason)))
        # Read again under the slot's lock (`_not_shared` took it): a removal or a rotation
        # that committed since the read above leaves nothing of this flow's to complete.
        stored = _stored_at(req, slot, row["flow_id"])
        if stored is None or not _holds_flow_write(req, slot, row):
            reason = "the credential was removed or written again before this sign-in finished"
            return Reply(200, _claude_view(_end(req, row["flow_id"], "failed", reason)))
        credential_precedence.register_shared(req.conn, req.workspace_id, slot)
        record_status(
            req,
            slot,
            revision=row["flow_id"],
            # `claude setup-token` neither prints nor keeps whose account it signed in, and its
            # token (scope user:inference) may not read the profile: it is the account the person
            # gave with the code, or none.
            signed_in_as=row["account"],
            access_expires_at=stored + CLAUDE_TOKEN_LIFETIME,
        )
        store.record(
            req.conn,
            req.workspace_id,
            req.actor,
            "credential",
            slot,
            action="update",
            transition="sign_in",
            before=None,
            after={"slot": slot, "keys": ["CLAUDE_CODE_OAUTH_TOKEN"], "by": "claude sign-in"},
        )
        reason = "signed in: the token is stored, valid for about a year"
        return Reply(200, _claude_view(_end(req, row["flow_id"], "complete", reason)))
    try:
        # A lapsed flow ends, unless its Job is already storing the token: the next poll
        # finds the write.
        if row["lapsed"] and channel.cancel(row["flow_id"]):
            return Reply(200, _claude_view(_end(req, row["flow_id"], "expired", _EXPIRED)))
        notes = channel.notes()
    except CredentialStoreError as error:
        raise _store_unavailable(error) from None
    if notes.get("flow") != row["flow_id"]:
        # The channel no longer serves this flow (it is missing, or was recreated without
        # it): the flow is not ended here; its token, if its Job stages one, is stored only
        # while the revision it was given is the slot's (R3), and the poll above completes it.
        return Reply(200, _claude_view(row))
    state = notes.get("state", "")
    if state in _CLAUDE_PENDING:
        # complete with no write for this flow in the store yet: the next poll finds it.
        return Reply(200, _claude_view(row, notes))
    reason = notes.get("reason") or (
        "cancelled" if state in ("cancelled", "stopped") else "it ended"
    )
    return Reply(200, _claude_view(_end(req, row["flow_id"], "failed", reason)))


#: An e-mail address, by its shape alone: neither an authorize code nor a token has it, so one
#: pasted into the wrong field is refused, never kept.
_EMAIL = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")


def _account(value: Any) -> str:
    """The Claude account the person says they signed in with. Refused without quoting it."""
    account = value.strip() if isinstance(value, str) else ""
    if len(account) > 254 or not account.isprintable() or not _EMAIL.fullmatch(account):
        raise unprocessable("account must be the e-mail address of the Claude account")
    return account


@handles("submitClaudeSignIn")
def submit_claude_sign_in(req: Request) -> Reply:
    workspace_wide(req.principal, "the workspace's subscriptions")
    # A sign-in writes a workspace-shared credential: a session's workspace role decides, as
    # for the credential API (role=member and viewer refused, SY-DEC-028 (2).4).
    credentials.shared_write(req)
    channel = _channel(req)
    body = req.body
    # Refused without quoting the body: a code pasted into the wrong place stays unshown.
    if not isinstance(body, dict) or not {"code"} <= set(body) <= {"code", "account"}:
        raise unprocessable(
            'the body must be {"code": <the authorize code>, "account": <the e-mail address of'
            " the Claude account, optional>}"
        )
    account = _account(body["account"]) if "account" in body else None
    code = body["code"].strip() if isinstance(body["code"], str) else ""
    if not 4 <= len(code) <= 512 or any(ord(c) < 33 or ord(c) == 127 for c in code):
        raise unprocessable("code must be the authorize code Claude showed, 4-512 characters")
    row = _locked_flow(req, "claude")
    if row["state"] != "pending" or row["lapsed"]:
        raise conflict("this sign-in is not waiting for a code", "not_awaiting_code")
    # Whose account this code signs in, kept only with a code that was, or may have been, taken:
    # any other refusal below takes it back.
    req.conn.execute(
        "UPDATE sortyard.sign_in_flow SET account = %s WHERE workspace_id = %s AND flow_id = %s",
        (account, req.workspace_id, row["flow_id"]),
    )
    try:
        taken = channel.send_code(row["flow_id"], code)
    except Unconfirmed as error:
        failed = _channel_failed(error)

        def answer() -> None:
            raise failed

        # The Job may have the code and finish with it, so the account is committed before the
        # caller is told that the outcome is not known.
        req.after_commit.append(answer)
        return Reply(503, None)
    except CredentialStoreError as error:
        raise _channel_failed(error) from None
    if not taken:
        raise conflict("this sign-in is not waiting for a code now", "not_awaiting_code")
    # The write that handed the code over is what moved the flow to `verifying`. Nothing is read
    # after it: a read that failed would report a code the Job has as one not taken.
    return Reply(200, _claude_view(row, {"flow": row["flow_id"], "state": "verifying"}))


@handles("cancelClaudeSignIn")
def cancel_claude_sign_in(req: Request) -> Reply:
    workspace_wide(req.principal, "the workspace's subscriptions")
    # A sign-in writes a workspace-shared credential: a session's workspace role decides, as
    # for the credential API (role=member and viewer refused, SY-DEC-028 (2).4).
    credentials.shared_write(req)
    channel = _channel(req)
    row = _locked_flow(req, "claude")
    if row["state"] == "pending":
        try:
            stopped = channel.cancel(row["flow_id"])
        except CredentialStoreError as error:
            raise _channel_failed(error) from None
        if not stopped:
            raise conflict(
                "too late to cancel: the sign-in may be storing the credential (or the channel"
                " no longer serves it); poll it to its end",
                "sign_in_storing",
            )
        who = req.actor.get("id") or "an admin or operator"
        row = _end(req, row["flow_id"], "failed", f"cancelled by {who}")
    return Reply(200, _claude_view(row))


def codex_auth_json(tokens: Doc) -> tuple[bytes, Doc]:
    """The Codex CLI's auth.json for these tokens, and what the API may keep of them: the
    signed-in e-mail, the ChatGPT account id and the access token's expiry (never a token)."""
    id_claims = _jwt_claims(tokens.get("id_token"))
    access_claims = _jwt_claims(tokens.get("access_token"))
    namespace = id_claims.get("https://api.openai.com/auth")
    account_id = namespace.get("chatgpt_account_id") if isinstance(namespace, dict) else None
    document = {
        "auth_mode": "chatgpt",
        "OPENAI_API_KEY": None,
        "tokens": {
            "id_token": tokens.get("id_token"),
            "access_token": tokens.get("access_token"),
            "refresh_token": tokens.get("refresh_token"),
            "account_id": account_id,
        },
        "last_refresh": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    exp = access_claims.get("exp")
    claims: Doc = {
        "email": id_claims.get("email") if isinstance(id_claims.get("email"), str) else None,
        "account_id": account_id if isinstance(account_id, str) else None,
        "exp": (
            datetime.fromtimestamp(exp, UTC)
            if isinstance(exp, int | float) and not isinstance(exp, bool) and 0 < exp < 2**33
            else None
        ),
    }
    return json.dumps(document, indent=2).encode(), claims


def _jwt_claims(token: Any) -> Doc:
    """A JWT's payload, unverified (the API only reads an expiry and an e-mail from it)."""
    if not isinstance(token, str) or token.count(".") != 2:
        return {}
    payload = token.split(".")[1]
    try:
        decoded = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (ValueError, UnicodeDecodeError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


def record_status(
    req: Request,
    slot: str,
    *,
    revision: str,
    signed_in_as: str | None,
    access_expires_at: datetime | None,
) -> None:
    """A sign-in wrote `slot`: what is known of it now (a keeper later records its refreshes)."""
    req.conn.execute(
        "INSERT INTO sortyard.credential_status (workspace_id, slot, revision, signed_in_as,"
        " outcome, reason, last_success, access_expires_at, updated_by)"
        " VALUES (%s, %s, %s, %s, 'ok', NULL, clock_timestamp(), %s, %s)"
        " ON CONFLICT (workspace_id, slot) DO UPDATE SET revision = excluded.revision,"
        "  signed_in_as = excluded.signed_in_as,"
        "  outcome = 'ok', reason = NULL, last_success = excluded.last_success,"
        "  access_expires_at = excluded.access_expires_at, updated_by = excluded.updated_by,"
        "  updated_at = clock_timestamp()",
        (req.workspace_id, slot, revision, signed_in_as, access_expires_at, Jsonb(req.actor)),
    )


# --- status -----------------------------------------------------------------------------------


@handles("listSubscriptions")
def list_subscriptions(req: Request) -> Reply:
    creds = _credentials(req)
    with req.conn.cursor(row_factory=dict_row) as cursor:
        rows = {
            r["slot"]: r
            for r in cursor.execute(
                "SELECT slot, revision, signed_in_as, outcome, reason, last_success,"
                " access_expires_at FROM sortyard.credential_status WHERE workspace_id = %s",
                (req.workspace_id,),
            )
        }
        # Of a sign-in whose token was stored but that no poll completed (the page was closed),
        # the flow still says whose account it is: it is kept while the store holds its write.
        accounts = {
            r["flow_id"]: r["account"]
            for r in cursor.execute(
                "SELECT flow_id, account FROM sortyard.sign_in_flow"
                " WHERE workspace_id = %s AND account IS NOT NULL",
                (req.workspace_id,),
            )
        }
        clock = cursor.execute("SELECT clock_timestamp() AS now").fetchone()
    assert clock is not None
    now: datetime = clock["now"]
    # Neither a personal credential nor another workspace's is this workspace's to see; the
    # registry lock, held until the request ends, keeps every credential write out from here
    # until after the store is listed, so the registry read says whose each listed value is.
    credential_precedence.lock_for_read(req.conn)
    items = []
    for provider, kind in PROVIDERS.items():
        try:
            listed = creds.store.list(kind)
        except CredentialStoreError as error:
            raise ApiError(503, "Service Unavailable", str(error), "credential_store") from None
        stored = {f"{kind}/{found['name']}": found for found in listed}
        # One the registry does not hold that another workspace last wrote is not this one's,
        # and the store's revision naming a sign-in flow decides over the registry's row.
        foreign = credential_precedence.foreign_slots(req.conn, req.workspace_id, stored)
        slots_of = {
            f"{kind}/{found['name']}": found
            for found in listed
            if f"{kind}/{found['name']}" not in foreign
        }
        out = marked(req.conn, slots_of, now.timestamp())  # out of quota (SY-DEC-031)
        named = [
            {
                **_subscription(kind, found, rows.get(slot), now, accounts),
                "capacity": credentials.capacity_of(out.get(slot)),
            }
            for slot, found in slots_of.items()
        ]
        items.append({"provider": provider, "kind": kind, "credentials": named})
    body: Doc = {"items": items}
    # A pending sign-in can be resumed by whoever may finish it: its user code (or authorize
    # link) signs in the account installed as the workspace's shared credential, so only a
    # caller who may write that credential sees it: a workspace-wide admin or operator token,
    # and of sessions an owner or admin, never role=member or a viewer (SY-DEC-028 (2).4).
    if may_see_codes(req):
        _expire_lapsed(req, creds.store)
        with req.conn.cursor(row_factory=dict_row) as cursor:
            pending = cursor.execute(
                _FLOW + " AND state = 'pending' ORDER BY created_at", (req.workspace_id,)
            ).fetchall()
        url = creds.codex.verification_url
        notes: dict[str, str] = {}
        if creds.claude is not None and any(r["provider"] == "claude" for r in pending):
            # Where the Claude sign-in is. The list answers without it: a poll says it next.
            with contextlib.suppress(CredentialStoreError):
                notes = creds.claude.notes()
        body["pending_sign_ins"] = [
            {
                **(_view(r, url) if r["provider"] == "codex" else _claude_view(r, notes)),
                "started_by": {key: r["created_by"][key] for key in ("kind", "id")},
            }
            for r in pending
        ]
    return Reply(200, body)


def may_see_codes(req: Request) -> bool:
    """Whether the caller may be shown a pending sign-in's device code or authorize link:
    whoever may take each of its steps (`SIGNS_IN`, workspace-wide, and the shared-write right
    a session's workspace role gives: `credentials.shared_write`). Every read that answers a
    pending flow's code asks this, or refuses first."""
    if req.principal.role not in SIGNS_IN or req.principal.project_id is not None:
        return False
    try:
        credentials.shared_write(req)
    except ApiError:
        return False
    return True


def _subscription(
    kind: str, found: Doc, status: Doc | None, now: datetime, accounts: dict[str, str]
) -> Doc:
    # A status describes the write of its revision: after any other write (a rotation, a
    # sign-in that did not finish its records) it describes an earlier credential.
    if status is not None and status["revision"] != found.get("revision"):
        status = None
    state, reason = credential_state(kind, status, now)
    return {
        "name": found["name"],
        "updated_at": found.get("updated_at"),
        "state": state,
        "reason": reason,
        "signed_in_as": (
            status["signed_in_as"] if status else accounts.get(found.get("revision") or "")
        ),
        "last_success": _iso(status["last_success"]) if status else None,
        "access_expires_at": _iso(status["access_expires_at"]) if status else None,
        # The slot's revision (R3): what a removal or a rotation of this value gives back.
        "revision": found.get("slot_revision"),
    }


def credential_state(kind: str, status: Doc | None, now: datetime) -> tuple[str, str | None]:
    """valid, expiring, refresh-failed, expired or unknown, with a reason when not valid."""
    if status is None:
        return "unknown", "set without a sign-in here: nothing is known of its expiry"
    if status["outcome"] == "failed":
        return "refresh-failed", status["reason"] or "the last refresh failed"
    expires = status["access_expires_at"]
    if expires is None:
        return "unknown", "signed in, but the token's expiry was not recorded"
    if expires <= now:
        return "expired", "the access token has expired: sign in again"
    if kind == "byos/codex":
        # Codex refreshes its access token with the refresh token it holds: only a token near
        # its end that nothing has refreshed lately is a warning.
        last = status["last_success"]
        if expires - now < CODEX_EXPIRING and (last is None or now - last > CODEX_EXPIRING):
            days = max(0, (expires - now).days)
            return "expiring", f"the access token expires in {days} days and was not refreshed"
        return "valid", None
    if expires - now < CLAUDE_EXPIRING:
        return "expiring", f"the token expires in {(expires - now).days} days: sign in again"
    return "valid", None
