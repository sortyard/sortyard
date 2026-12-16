"""Notification addresses (SY-DEC-042 Build entry 2, sy-notify-addresses-api-v2): the first
slice of the answer path. Principals bind verified channel addresses and choose channels per
event kind; the `notifier` machine role delivers and confirms `bind` notifications.

Tables (migration 0049): `notify_binding`, `notify_preference`, `notification`,
`notify_delivery` and `notify_delivery_attempt`.

A person's operations (their signed-in session only: no operator or break-glass token reaches
them): startAddressBinding, redeemBindingLink, acceptAddressBinding, listAddressBindings,
removeAddressBinding, getNotifyPreferences, setNotifyPreferences, listNotifyChannels. The
notifier's: claimDeliveries, recordDeliveryOutcome, submitNotificationAnswer (its bind branch
only).

- A binding starts `pending` with its bind notification (expiring after
  SORTYARD_NOTIFY_BIND_TTL seconds, 900 by default) and one pending send delivery; telegram has
  no delivery, and its answer carries the deep link
  https://t.me/<SORTYARD_NOTIFY_TELEGRAM_BOT>?start=<notification id>.
- The notifier's verified Answer(confirm) from the claimed address makes a slack or telegram
  binding `proven` (never an email or webpush one); email and webpush are proven and
  accepted at once when the starting principal's session redeems the link it was sent.
- acceptAddressBinding (the starting principal) makes a proven binding `live`. For slack and
  telegram, a principal holding item.answer_one_tap or stage.start gets an acting identity of
  kind `channel` with those of the two rights it holds, behind step-up (`step_up_ok`); a
  principal with neither gets a delivery-only binding.
- A permanent delivery outcome marks a live binding `failing`; it never revokes it.
- Removing a binding (and `principals.remove_member`) revokes it and its acting identity in
  one transaction.

Every write leaves an AuditLog entry and a ledger Event through `store.record`. A
notification's id is a secret (the link an email or webpush binding is proven by, the
telegram deep link's start parameter): the audit trail names it only by `note_ref`.

Locks are taken in one order: a binding before its deliveries (and a notification before its
binding). Expiry and leases are judged by the database's clock read after the locks are held
(`clock_timestamp()`), never by the transaction's start time.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import ipaddress
import os
import re
import secrets
import uuid
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from sortyard import principals
from sortyard.api import store
from sortyard.api.handlers import Reply, Request, closed, handles, object_body
from sortyard.api.store import ApiError, Doc, conflict, forbidden, not_found, unprocessable
from sortyard.auth import stepup

CHANNELS_ENV = "SORTYARD_NOTIFY_CHANNELS"
DRAINING_ENV = "SORTYARD_NOTIFY_DRAINING_CHANNELS"
PUSH_SERVICES_ENV = "SORTYARD_NOTIFY_WEBPUSH_PUSH_SERVICES"
VAPID_ENV = "SORTYARD_NOTIFY_WEBPUSH_VAPID_PUBLIC_KEY"
TELEGRAM_BOT_ENV = "SORTYARD_NOTIFY_TELEGRAM_BOT"
BIND_TTL_ENV = "SORTYARD_NOTIFY_BIND_TTL"
DEFAULT_BIND_TTL = dt.timedelta(minutes=15)
DEFAULT_LEASE = dt.timedelta(seconds=60)
MAX_LEASE_SECONDS = 600
MAX_CLAIM = 50

#: The channels this slice binds.
KNOWN_CHANNELS = ("email", "slack", "telegram", "webpush")
#: The channels whose binding may carry an acting identity (one-tap answers).
IDENTITY_CHANNELS = frozenset({"slack", "telegram"})
#: The channels proven by a link the starting principal's session redeems.
LINK_CHANNELS = frozenset({"email", "webpush"})
#: The channels the notifier's verified Answer(confirm) proves (never a link channel).
ANSWER_CHANNELS = IDENTITY_CHANNELS
EVENT_KINDS = ("escalation", "decision")
OUTCOMES = ("sent", "retryable", "permanent")
#: The rights a channel acting identity may carry, intersected with its principal's.
CHANNEL_RIGHTS = frozenset({principals.ANSWER_ONE_TAP, principals.START_STAGE})

EMAIL = re.compile(r"[^@\s]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,63}")
#: A Slack address is the vendor's team id and user id together: `T…/U…` (SY-DEC-042 (1).1).
SLACK_ADDRESS = re.compile(r"T[A-Z0-9]{1,31}/[UW][A-Z0-9]{1,31}")
TELEGRAM_ID = re.compile(r"-?[0-9]{1,20}")
B64URL = re.compile(r"[A-Za-z0-9_-]{8,256}={0,2}")
INTERACTION = re.compile(r"[A-Za-z0-9._:-]{1,200}")


# --- configuration ---------------------------------------------------------------------------


def _names(raw: str) -> list[str]:
    return [n for n in (p.strip() for p in raw.split(",")) if n]


def channels(env: Mapping[str, str] = os.environ) -> tuple[list[str], list[str]]:
    """The enabled channels (named in SORTYARD_NOTIFY_CHANNELS and not draining) and the
    draining ones (SORTYARD_NOTIFY_DRAINING_CHANNELS)."""
    draining = _names(env.get(DRAINING_ENV, ""))
    enabled = [n for n in _names(env.get(CHANNELS_ENV, "")) if n not in draining]
    return enabled, draining


def bind_ttl(env: Mapping[str, str] = os.environ) -> dt.timedelta:
    raw = env.get(BIND_TTL_ENV, "").strip()
    if not raw:
        return DEFAULT_BIND_TTL
    if not raw.isdigit() or int(raw) <= 0:
        raise ValueError(f"{BIND_TTL_ENV} must be a positive whole number of seconds")
    return dt.timedelta(seconds=int(raw))


def _push_hosts(env: Mapping[str, str] = os.environ) -> set[str]:
    """The push services' hosts a webpush endpoint may name (entries are hosts or https
    origins)."""
    hosts = set()
    for entry in _names(env.get(PUSH_SERVICES_ENV, "")):
        host = urlsplit(entry).hostname if "://" in entry else entry.split("/")[0]
        if host:
            hosts.add(host.lower().rstrip("."))
    return hosts


def step_up_ok(
    session: principals.Session | None, max_age: dt.timedelta | None = None, provider: Any = None
) -> None:
    """The one step-up check of acceptAddressBinding: pass, or raise the API's refusal.
    Handlers reach no sign-in adapter with a step-up rule on main (SY-DEC-042 Build entry 10's
    re-authentication is not wired here), so this refuses 403 `step_up_unavailable`."""
    age = max_age if max_age is not None else stepup.max_age_from_env()
    if session is None and stepup.available(provider):
        raise ApiError(401, "Unauthorized", "step-up needs a signed-in session", "step_up_required")
    stepup.check(session, provider, age, dt.datetime.now(dt.UTC))


def note_ref(notification_id: str) -> str:
    """A notification as the audit trail names it: not its id, which redeems it."""
    return "note-" + hashlib.sha256(notification_id.encode()).hexdigest()[:32]


def _now(conn: Any) -> dt.datetime:
    """The database's clock now (not the transaction's start): read after the locks a check
    depends on are held."""
    row = conn.execute("SELECT clock_timestamp()").fetchone()
    assert row is not None
    now: dt.datetime = row[0]
    return now


# --- shapes ----------------------------------------------------------------------------------


def _iso(value: dt.datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(dt.UTC).isoformat().replace("+00:00", "Z")


_BINDING = (
    "SELECT id, workspace_id, principal_id, channel, address, material, state, vendor_name,"
    " acting_identity_id, started_at, proven_at, accepted_at, revoked_at"
    " FROM sortyard.notify_binding"
)


def _binding_doc(row: dict[str, Any]) -> Doc:
    """A binding as answered and audited: its material is never shown (the notifier reads it
    only for a delivery it claimed)."""
    return {
        "id": row["id"],
        "principal_id": row["principal_id"],
        "channel": row["channel"],
        "address": row["address"],
        "state": row["state"],
        "vendor_name": row["vendor_name"],
        "acting_identity_id": row["acting_identity_id"],
        "started_at": _iso(row["started_at"]),
        "proven_at": _iso(row["proven_at"]),
        "accepted_at": _iso(row["accepted_at"]),
        "revoked_at": _iso(row["revoked_at"]),
    }


def _binding(req: Request, binding_id: str, *, lock: bool = False) -> dict[str, Any] | None:
    sql = _BINDING + " WHERE workspace_id = %s AND id = %s" + (" FOR UPDATE" if lock else "")
    with req.conn.cursor(row_factory=dict_row) as cur:
        return cur.execute(sql, [req.workspace_id, binding_id]).fetchone()


def _record(
    req: Request, kind: str, oid: str, action: str, transition: str, before: Any, after: Any
) -> None:
    store.record(
        req.conn,
        req.workspace_id,
        req.actor,
        kind,
        oid,
        action=action,
        transition=transition,
        before=before,
        after=after,
    )


# --- the person ------------------------------------------------------------------------------


def _person(req: Request) -> principals.Member:
    """The member behind a person's request: a live session's own principal. An operator or
    break-glass token is refused (403 `session_required`), whatever member it names; the
    notifier and other machine roles never reach here (the matrix refuses them)."""
    actor = req.principal.actor
    session = _session(req)
    if (
        actor.get("kind") != "operator"
        or req.principal.break_glass
        or session is None
        or session.member.workspace_id != req.workspace_id
        or session.member.principal_id != str(actor.get("id") or "")
    ):
        raise forbidden(
            "only a person's signed-in session reaches its notification addresses",
            "session_required",
        )
    member = principals.member(req.conn, req.workspace_id, session.member.principal_id)
    if member is None:
        raise forbidden("the caller is not a member of this workspace", "not_a_member")
    return member


def _manager(member: principals.Member) -> bool:
    return member.role in (principals.OWNER, principals.ADMIN)


def _session(req: Request) -> principals.Session | None:
    if not req.principal.token_id.startswith(principals.SESSION_ID_PREFIX):
        return None
    return principals.session_by_id(req.conn, req.principal.token_id)


@handles("listNotifyChannels")
def list_notify_channels(req: Request) -> Reply:
    _person(req)
    enabled, draining = channels()
    body: Doc = {"enabled": enabled, "draining": draining}
    vapid = os.environ.get(VAPID_ENV, "").strip()
    if "webpush" in enabled or "webpush" in draining:
        body["webpush_vapid_public_key"] = vapid or None
    return Reply(200, body)


@handles("listAddressBindings")
def list_address_bindings(req: Request) -> Reply:
    member = _person(req)
    sql, args = _BINDING + " WHERE workspace_id = %s", [req.workspace_id]
    if not _manager(member):
        sql += " AND principal_id = %s"
        args.append(member.principal_id)
    with req.conn.cursor(row_factory=dict_row) as cur:
        rows = cur.execute(sql + " ORDER BY started_at, id", args).fetchall()
    return Reply(200, {"items": [_binding_doc(r) for r in rows]})


def _webpush_endpoint(endpoint: str) -> None:
    """Refuse (422 push_endpoint_refused) an endpoint that is not https on port 443 at a
    configured push service, or carries userinfo."""
    refused = unprocessable(
        "a webpush endpoint must be https on port 443, with no userinfo, at a push service "
        f"named in {PUSH_SERVICES_ENV}",
        "push_endpoint_refused",
    )
    try:
        parts = urlsplit(endpoint)
        port = parts.port
    except ValueError:
        raise refused from None
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme != "https" or port not in (None, 443) or "@" in parts.netloc or not host:
        raise refused
    try:
        ipaddress.ip_address(host)
        raise refused
    except ValueError:
        pass
    if host not in _push_hosts():
        raise refused


def _start_input(body: Doc) -> tuple[str, str | None, Doc]:
    closed(body, {"channel", "address", "material", "vendor_name"}, ["channel"])
    channel = body["channel"]
    if not isinstance(channel, str) or not channel:
        raise unprocessable("channel must be a channel name")
    enabled, draining = channels()
    if channel not in enabled:
        why = "draining" if channel in draining else "not enabled"
        raise unprocessable(f"channel {channel!r} is {why}", "channel_not_enabled")
    if channel not in KNOWN_CHANNELS:
        raise unprocessable(f"channel {channel!r} has no binding in this slice", "channel_unknown")
    address = body.get("address")
    material = body.get("material", {})
    if not isinstance(material, dict):
        raise unprocessable("material must be an object")
    if channel == "telegram":
        # The address is the numeric id the vendor reports with the confirm.
        if address is not None or material:
            raise unprocessable("a telegram binding names no address or material")
        return channel, None, {}
    if not isinstance(address, str) or not address:
        raise unprocessable("address is required")
    if channel == "email":
        if not EMAIL.fullmatch(address):
            raise unprocessable("address must be an email address")
        address = address.lower()
    elif channel == "slack" and not SLACK_ADDRESS.fullmatch(address):
        raise unprocessable("address must be a Slack team id and user id: <team_id>/<user_id>")
    if channel == "webpush":
        _webpush_endpoint(address)
        if set(material) != {"p256dh", "auth"} or not all(
            isinstance(material[k], str) and B64URL.fullmatch(material[k]) for k in material
        ):
            raise unprocessable(
                "a webpush binding's material is the subscription's p256dh and auth"
            )
        return channel, address, {"p256dh": material["p256dh"], "auth": material["auth"]}
    if material:
        raise unprocessable(f"a {channel} binding carries no material")
    return channel, address, {}


@handles("startAddressBinding")
def start_address_binding(req: Request) -> Reply:
    member = _person(req)
    body = object_body(req)
    channel, address, material = _start_input(body)
    vendor_name = body.get("vendor_name")
    if vendor_name is not None and (not isinstance(vendor_name, str) or len(vendor_name) > 200):
        raise unprocessable("vendor_name must be a short string")
    if address is not None:
        held = req.conn.execute(
            "SELECT principal_id FROM sortyard.notify_binding"
            " WHERE channel = %s AND address = %s AND state <> 'revoked' FOR UPDATE",
            [channel, address],
        ).fetchone()
        if held is not None:
            raise conflict(f"this {channel} address is already bound", "address_held")
    binding_id = f"binding-{uuid.uuid4().hex}"
    notification_id = secrets.token_hex(16)
    with req.conn.cursor(row_factory=dict_row) as cur:
        row = cur.execute(
            "INSERT INTO sortyard.notify_binding"
            " (id, workspace_id, principal_id, channel, address, material, state, vendor_name)"
            " VALUES (%s, %s, %s, %s, %s, %s, 'pending', %s)"
            " ON CONFLICT DO NOTHING RETURNING *",
            [
                binding_id,
                req.workspace_id,
                member.principal_id,
                channel,
                address,
                Jsonb(material),
                vendor_name,
            ],
        ).fetchone()
    if row is None:
        raise conflict(f"this {channel} address is already bound", "address_held")
    expires = req.conn.execute(
        "INSERT INTO sortyard.notification (id, workspace_id, kind, binding_id, expires_at)"
        " VALUES (%s, %s, 'bind', %s, clock_timestamp() + %s) RETURNING expires_at",
        [notification_id, req.workspace_id, binding_id, bind_ttl()],
    ).fetchone()
    assert expires is not None
    doc = _binding_doc(row)
    _record(req, "notify_binding", binding_id, "create", "binding.started", None, doc)
    _record(
        req,
        "notification",
        note_ref(notification_id),
        "create",
        "notification.created",
        None,
        {"kind": "bind", "binding_id": binding_id, "expires_at": _iso(expires[0])},
    )
    answer: Doc = {**doc, "expires_at": _iso(expires[0])}
    if channel == "telegram":
        bot = os.environ.get(TELEGRAM_BOT_ENV, "").strip()
        if not bot:
            raise unprocessable(f"{TELEGRAM_BOT_ENV} is not set", "channel_not_configured")
        answer["link"] = f"https://t.me/{bot}?start={notification_id}"
    else:
        delivery_id = f"delivery-{uuid.uuid4().hex}"
        req.conn.execute(
            "INSERT INTO sortyard.notify_delivery (id, workspace_id, notification_id, kind, state)"
            " VALUES (%s, %s, %s, 'send', 'pending')",
            [delivery_id, req.workspace_id, notification_id],
        )
        _record(
            req,
            "notify_delivery",
            delivery_id,
            "create",
            "delivery.created",
            None,
            {"notification": note_ref(notification_id), "kind": "send", "state": "pending"},
        )
    return Reply(201, answer)


def _set_binding(req: Request, binding_id: str, sets: str, args: list[Any]) -> dict[str, Any]:
    with req.conn.cursor(row_factory=dict_row) as cur:
        row = cur.execute(
            f"UPDATE sortyard.notify_binding SET {sets} WHERE id = %s RETURNING *",
            [*args, binding_id],
        ).fetchone()
    assert row is not None
    return row


@handles("acceptAddressBinding")
def accept_address_binding(req: Request) -> Reply:
    member = _person(req)
    binding_id = req.params["binding_id"]
    row = _binding(req, binding_id, lock=True)
    if row is None:
        raise not_found("binding", binding_id)
    if row["principal_id"] != member.principal_id:
        raise forbidden("only the principal that started a binding accepts it", "not_yours")
    if row["channel"] in LINK_CHANNELS:
        raise conflict(f"a {row['channel']} binding is accepted by redeeming its link", "link_only")
    if row["state"] != "proven":
        raise conflict(f"the binding is {row['state']}, not proven", "not_proven")
    rights = CHANNEL_RIGHTS & member.rights if row["channel"] in IDENTITY_CHANNELS else set()
    identity_id = None
    if rights:
        step_up_ok(_session(req), stepup.max_age_from_env(), req.step_up_provider)
        made = principals.create_identity(
            req.conn, member, "channel", f"notify-{binding_id}", sorted(rights)
        )
        identity_id = made.id
    after = _set_binding(
        req,
        binding_id,
        "state = 'live', accepted_at = now(), acting_identity_id = %s",
        [identity_id],
    )
    _record(
        req,
        "notify_binding",
        binding_id,
        "update",
        "binding.accepted",
        _binding_doc(row),
        _binding_doc(after),
    )
    return Reply(200, _binding_doc(after))


@handles("redeemBindingLink")
def redeem_binding_link(req: Request) -> Reply:
    member = _person(req)
    nid = req.params["notification_id"]
    note = req.conn.execute(
        "SELECT n.binding_id, n.expires_at, n.used_at IS NULL, b.principal_id, b.channel"
        " FROM sortyard.notification n JOIN sortyard.notify_binding b ON b.id = n.binding_id"
        " WHERE n.id = %s AND n.workspace_id = %s AND n.kind = 'bind' FOR UPDATE OF n, b",
        [nid, req.workspace_id],
    ).fetchone()
    # Another principal's link is not found: it reveals nothing of the binding.
    if note is None or note[3] != member.principal_id or note[4] not in LINK_CHANNELS:
        raise not_found("link", nid)
    binding_id, live, unused = note[0], note[1] > _now(req.conn), note[2]
    if not unused:
        raise conflict("this link was already used", "used")
    if not live:
        raise conflict("this link has expired", "expired")
    row = _binding(req, binding_id)
    assert row is not None
    if row["state"] != "pending":
        raise conflict(f"the binding is {row['state']}, not pending", "not_pending")
    try:
        with req.conn.transaction():
            after = _prove(
                req,
                binding_id,
                nid,
                "state = 'live', proven_at = clock_timestamp(), accepted_at = clock_timestamp()",
                [],
            )
    except _Expired:
        raise conflict("this link has expired", "expired") from None
    req.conn.execute(
        "UPDATE sortyard.notification SET used_at = clock_timestamp() WHERE id = %s", [nid]
    )
    _record(
        req,
        "notify_binding",
        binding_id,
        "update",
        "binding.redeemed",
        _binding_doc(row),
        _binding_doc(after),
    )
    return Reply(200, _binding_doc(after))


def retire_deliveries(conn: Any, binding_ids: list[str]) -> int:
    """Make the open deliveries of revoked bindings `ineligible`, closing each claimed one's
    open attempt (`lease_lapsed`, error `binding_revoked`) as its lease is retired. The caller
    holds the bindings' locks (a binding is locked before its deliveries)."""
    if not binding_ids:
        return 0
    rows = conn.execute(
        "SELECT d.id, d.lease_id FROM sortyard.notify_delivery d"
        " JOIN sortyard.notification n ON n.id = d.notification_id"
        " WHERE n.binding_id = ANY(%s) AND d.state IN ('pending', 'claimed')"
        " ORDER BY d.id FOR UPDATE OF d",
        [binding_ids],
    ).fetchall()
    for delivery_id, lease_id in rows:
        if lease_id is not None:
            conn.execute(
                "UPDATE sortyard.notify_delivery_attempt SET finished_at = clock_timestamp(),"
                " outcome = 'lease_lapsed', error = 'binding_revoked'"
                " WHERE delivery_id = %s AND lease_id = %s AND finished_at IS NULL",
                [delivery_id, lease_id],
            )
        conn.execute(
            "UPDATE sortyard.notify_delivery SET state = 'ineligible', lease_id = NULL,"
            " lease_until = NULL WHERE id = %s",
            [delivery_id],
        )
    return len(rows)


def revoke(req: Request, row: dict[str, Any]) -> dict[str, Any]:
    """Revoke a binding and its acting identity, in the request's transaction."""
    after = _set_binding(req, row["id"], "state = 'revoked', revoked_at = now()", [])
    if row["acting_identity_id"]:
        req.conn.execute(
            "UPDATE sortyard.acting_identity SET revoked_at = now()"
            " WHERE id = %s AND revoked_at IS NULL",
            [row["acting_identity_id"]],
        )
    retire_deliveries(req.conn, [row["id"]])
    return after


@handles("removeAddressBinding")
def remove_address_binding(req: Request) -> Reply:
    member = _person(req)
    binding_id = req.params["binding_id"]
    row = _binding(req, binding_id, lock=True)
    if row is None:
        raise not_found("binding", binding_id)
    if row["principal_id"] != member.principal_id and not _manager(member):
        raise forbidden("a member removes only their own bindings", "not_yours")
    if row["state"] == "revoked":
        return Reply(204)
    after = revoke(req, row)
    _record(
        req,
        "notify_binding",
        binding_id,
        "update",
        "binding.revoked",
        _binding_doc(row),
        _binding_doc(after),
    )
    return Reply(204)


def _own_preferences(req: Request) -> principals.Member:
    member = _person(req)
    if req.params["principal_id"] != member.principal_id:
        raise forbidden("a principal reads and sets only their own preferences", "not_yours")
    return member


def _preferences(req: Request, principal_id: str) -> Doc:
    rows = req.conn.execute(
        "SELECT event_kind, channels FROM sortyard.notify_preference"
        " WHERE workspace_id = %s AND principal_id = %s",
        [req.workspace_id, principal_id],
    ).fetchall()
    held = {k: list(v) for k, v in rows}
    return {"principal_id": principal_id, **{k: held.get(k, []) for k in EVENT_KINDS}}


@handles("getNotifyPreferences")
def get_notify_preferences(req: Request) -> Reply:
    member = _own_preferences(req)
    return Reply(200, _preferences(req, member.principal_id))


@handles("setNotifyPreferences")
def set_notify_preferences(req: Request) -> Reply:
    member = _own_preferences(req)
    body = object_body(req)
    closed(body, set(EVENT_KINDS))
    enabled, _ = channels()
    for kind, chosen in body.items():
        if not isinstance(chosen, list) or not all(isinstance(c, str) for c in chosen):
            raise unprocessable(f"{kind} must be a list of channel names")
        off = sorted(set(chosen) - set(enabled))
        if off:
            raise unprocessable(f"channels not enabled: {', '.join(off)}", "channel_not_enabled")
    before = _preferences(req, member.principal_id)
    for kind, chosen in body.items():
        req.conn.execute(
            "INSERT INTO sortyard.notify_preference (workspace_id, principal_id, event_kind,"
            " channels) VALUES (%s, %s, %s, %s) ON CONFLICT (workspace_id, principal_id,"
            " event_kind) DO UPDATE SET channels = EXCLUDED.channels, updated_at = now()",
            [req.workspace_id, member.principal_id, kind, list(dict.fromkeys(chosen))],
        )
    after = _preferences(req, member.principal_id)
    _record(
        req,
        "notify_preference",
        member.principal_id,
        "update",
        "preferences.set",
        before,
        after,
    )
    return Reply(200, after)


# --- the notifier ----------------------------------------------------------------------------


def _close_attempt(req: Request, delivery_id: str, lease_id: str, outcome: str, error: Any) -> None:
    req.conn.execute(
        "UPDATE sortyard.notify_delivery_attempt SET finished_at = clock_timestamp(),"
        " outcome = %s,"
        " error = %s WHERE delivery_id = %s AND lease_id = %s AND finished_at IS NULL",
        [outcome, error, delivery_id, lease_id],
    )


@handles("claimDeliveries")
def claim_deliveries(req: Request) -> Reply:
    body = req.body if req.body is not None else {}
    if not isinstance(body, dict):
        raise unprocessable("the body must be a JSON object")
    closed(body, {"limit", "lease_seconds"})
    limit = body.get("limit", 10)
    lease = body.get("lease_seconds", int(DEFAULT_LEASE.total_seconds()))
    for name, value, top in (
        ("limit", limit, MAX_CLAIM),
        ("lease_seconds", lease, MAX_LEASE_SECONDS),
    ):
        if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= top:
            raise unprocessable(f"{name} must be a whole number from 1 to {top}")
    with req.conn.cursor(row_factory=dict_row) as cur:
        candidates = cur.execute(
            "SELECT d.id, d.state, d.lease_id, d.attempts, d.notification_id, d.kind,"
            " n.kind AS notification_kind, n.expires_at,"
            " n.expires_at > clock_timestamp() AS unexpired,"
            " n.used_at, b.id AS binding_id, b.state AS binding_state, b.channel, b.address,"
            " b.material FROM sortyard.notify_delivery d"
            " JOIN sortyard.notification n ON n.id = d.notification_id"
            " JOIN sortyard.notify_binding b ON b.id = n.binding_id"
            " WHERE d.workspace_id = %s AND n.kind = 'bind' AND (d.state = 'pending'"
            " OR (d.state = 'claimed' AND d.lease_until <= clock_timestamp()))"
            " ORDER BY d.created_at, d.id FOR UPDATE OF d SKIP LOCKED",
            [req.workspace_id],
        ).fetchall()
    enabled, _ = channels()
    claimed: list[Doc] = []
    for c in candidates:
        if len(claimed) >= limit:
            break
        if c["state"] == "claimed":
            _close_attempt(req, c["id"], c["lease_id"], "lease_lapsed", None)
        # Eligibility, rechecked at claim: a bind notification still open for a pending binding
        # on a channel still enabled (not disabled, not draining).
        why = None
        if not c["unexpired"]:
            why = "expired"
        elif (
            c["used_at"] is not None
            or c["binding_state"] != "pending"
            or c["channel"] not in enabled
        ):
            why = "ineligible"
        if why is not None:
            req.conn.execute(
                "UPDATE sortyard.notify_delivery SET state = %s, lease_id = NULL,"
                " lease_until = NULL WHERE id = %s",
                [why, c["id"]],
            )
            _record(
                req,
                "notify_delivery",
                c["id"],
                "update",
                f"delivery.{why}",
                {"state": c["state"]},
                {"state": why},
            )
            continue
        lease_id = f"lease-{uuid.uuid4().hex}"
        attempt = c["attempts"] + 1
        until = req.conn.execute(
            "UPDATE sortyard.notify_delivery SET state = 'claimed', attempts = %s, lease_id = %s,"
            " lease_until = clock_timestamp() + %s WHERE id = %s RETURNING lease_until",
            [attempt, lease_id, dt.timedelta(seconds=lease), c["id"]],
        ).fetchone()
        assert until is not None
        req.conn.execute(
            "INSERT INTO sortyard.notify_delivery_attempt (delivery_id, attempt, lease_id)"
            " VALUES (%s, %s, %s)",
            [c["id"], attempt, lease_id],
        )
        _record(
            req,
            "notify_delivery",
            c["id"],
            "update",
            "delivery.claimed",
            {"state": c["state"], "attempts": c["attempts"]},
            {"state": "claimed", "attempts": attempt, "lease_until": _iso(until[0])},
        )
        claimed.append(
            {
                "id": c["id"],
                "kind": c["kind"],
                "attempt": attempt,
                "lease_id": lease_id,
                "lease_until": _iso(until[0]),
                "notification": {
                    "id": c["notification_id"],
                    "kind": c["notification_kind"],
                    "binding_id": c["binding_id"],
                    "expires_at": _iso(c["expires_at"]),
                },
                "address": {
                    "channel": c["channel"],
                    "value": c["address"],
                    "material": c["material"],
                },
            }
        )
    return Reply(200, {"items": claimed})


@handles("recordDeliveryOutcome")
def record_delivery_outcome(req: Request) -> Reply:
    body = object_body(req)
    closed(body, {"lease_id", "outcome", "delivery_ref", "error"}, ["lease_id", "outcome"])
    outcome, lease_id = body["outcome"], body["lease_id"]
    if outcome not in OUTCOMES:
        raise unprocessable(f"outcome must be one of {list(OUTCOMES)}")
    ref, error = body.get("delivery_ref"), body.get("error")
    for name, value in (("lease_id", lease_id), ("delivery_ref", ref), ("error", error)):
        if value is not None and (not isinstance(value, str) or len(value) > 2000):
            raise unprocessable(f"{name} must be a string")
    if outcome == "sent" and not ref:
        raise unprocessable("a sent outcome carries the delivery_ref")
    delivery_id = req.params["delivery_id"]
    # A binding is locked before its deliveries (as revocation does), then the delivery.
    target = req.conn.execute(
        "SELECT n.binding_id FROM sortyard.notify_delivery d JOIN sortyard.notification n"
        " ON n.id = d.notification_id WHERE d.workspace_id = %s AND d.id = %s",
        [req.workspace_id, delivery_id],
    ).fetchone()
    if target is None:
        raise not_found("delivery", delivery_id)
    binding = _binding(req, target[0], lock=True) if target[0] else None
    with req.conn.cursor(row_factory=dict_row) as cur:
        row = cur.execute(
            "SELECT d.*, n.binding_id"
            " FROM sortyard.notify_delivery d JOIN sortyard.notification n"
            " ON n.id = d.notification_id WHERE d.workspace_id = %s AND d.id = %s"
            " FOR UPDATE OF d",
            [req.workspace_id, delivery_id],
        ).fetchone()
    if row is None:
        raise not_found("delivery", delivery_id)
    leased = row["lease_until"] is not None and row["lease_until"] > _now(req.conn)
    if row["state"] != "claimed" or row["lease_id"] != lease_id or not leased:
        raise conflict("this delivery is not held under that lease", "lease_not_held")
    if outcome == "sent":
        sets = "state = 'sent', sent_at = clock_timestamp(), delivery_ref = %s, last_error = NULL"
        args: list[Any] = [ref]
    elif outcome == "retryable":
        sets, args = "state = 'pending', last_error = %s", [error]
    else:
        sets, args = "state = 'failed', last_error = %s", [error]
    req.conn.execute(
        f"UPDATE sortyard.notify_delivery SET {sets}, lease_id = NULL, lease_until = NULL"
        " WHERE id = %s",
        [*args, delivery_id],
    )
    _close_attempt(req, delivery_id, lease_id, outcome, error)
    after_state = {"sent": "sent", "retryable": "pending", "permanent": "failed"}[outcome]
    _record(
        req,
        "notify_delivery",
        delivery_id,
        "update",
        f"delivery.{outcome}",
        {"state": "claimed", "attempts": row["attempts"]},
        {"state": after_state, "delivery_ref": ref, "error": error},
    )
    if outcome == "permanent" and binding is not None and binding["state"] == "live":
        after = _set_binding(req, binding["id"], "state = 'failing'", [])
        _record(
            req,
            "notify_binding",
            binding["id"],
            "update",
            "binding.failing",
            _binding_doc(binding),
            _binding_doc(after),
        )
    return Reply(200, {"id": delivery_id, "state": after_state, "delivery_ref": ref})


class _Expired(Exception):
    """Raised inside the proving savepoint so the proof is rolled back as expired."""


def _prove(req: Request, binding_id: str, nid: str, sets: str, args: list[Any]) -> dict[str, Any]:
    """Write `sets` on a pending binding its bind notification proves, with the notification's
    expiry part of the write: the UPDATE matches only while the notification is unexpired by
    the clock (clock_timestamp(), not the transaction's start), and the clock is read again
    after the write, which may have waited on the address's unique index for a concurrent
    confirmation. Either finding the notification expired raises _Expired inside the caller's
    savepoint, rolling the write back."""
    with req.conn.cursor(row_factory=dict_row) as cur:
        row = cur.execute(
            f"UPDATE sortyard.notify_binding SET {sets}"
            " WHERE id = %s AND state = 'pending' AND EXISTS (SELECT 1 FROM"
            " sortyard.notification n WHERE n.id = %s AND n.binding_id = %s"
            " AND n.expires_at > clock_timestamp()) RETURNING *",
            [*args, binding_id, nid, binding_id],
        ).fetchone()
        if row is None:
            raise _Expired
        still = cur.execute(
            "SELECT expires_at > clock_timestamp() AS live FROM sortyard.notification"
            " WHERE id = %s",
            [nid],
        ).fetchone()
    if still is None or not still["live"]:
        raise _Expired
    return row


@handles("submitNotificationAnswer")
def submit_notification_answer(req: Request) -> Reply:
    """The verified Answer(notification_id, answer, address, interaction) of SY-DEC-042 (1).1,
    bind branch only: a confirm from the claimed address moves a pending binding to proven."""
    body = object_body(req)
    closed(
        body,
        {"notification_id", "answer", "address", "interaction", "vendor_name"},
        ["notification_id", "answer", "address", "interaction"],
    )
    nid, interaction, address = body["notification_id"], body["interaction"], body["address"]
    if not isinstance(nid, str) or not isinstance(interaction, str):
        raise unprocessable("notification_id and interaction are strings")
    if not INTERACTION.fullmatch(interaction):
        raise unprocessable("interaction must be a short key")
    if (
        not isinstance(address, dict)
        or set(address) != {"channel", "value"}
        or not all(isinstance(v, str) and v for v in address.values())
    ):
        raise unprocessable("address is {channel, value}")
    answer = body["answer"]
    if not isinstance(answer, str):
        raise unprocessable("answer must be a string")
    vendor = body.get("vendor_name")
    if vendor is not None and (not isinstance(vendor, str) or len(vendor) > 200):
        raise unprocessable("vendor_name must be a short string")
    # What a replay of this interaction must repeat to be answered with the stored result.
    asked = {
        "answer": answer,
        "address": {"channel": address["channel"], "value": address["value"]},
    }
    with req.conn.cursor(row_factory=dict_row) as cur:
        note = cur.execute(
            "SELECT id, kind, binding_id, expires_at, used_at, results"
            " FROM sortyard.notification WHERE workspace_id = %s AND id = %s FOR UPDATE",
            [req.workspace_id, nid],
        ).fetchone()
    if note is None:
        raise not_found("notification", nid)
    if note["kind"] != "bind":
        raise unprocessable(
            "only bind notifications are answered in this slice", "not_a_bind_notification"
        )
    stored = note["results"].get(interaction)
    if stored is not None:
        if stored.get("asked") != asked:
            raise conflict(
                "this interaction was answered with another answer or address",
                "interaction_reused",
            )
        return Reply(200, stored["result"])
    if answer != "confirm":
        raise unprocessable("a bind notification's answer is confirm", "not_confirm")
    binding = _binding(req, note["binding_id"], lock=True)
    assert binding is not None
    if binding["channel"] not in ANSWER_CHANNELS:
        raise unprocessable(
            f"a {binding['channel']} binding is proven only by redeeming its link", "link_only"
        )
    if note["used_at"] is not None:
        raise conflict("this notification was already answered", "used")
    if note["expires_at"] <= _now(req.conn):
        raise conflict("this notification has expired", "expired")
    if binding["state"] != "pending":
        raise conflict(f"the binding is {binding['state']}, not pending", "not_pending")
    if address["channel"] != binding["channel"]:
        raise forbidden("the answer came from another channel", "wrong_address")
    value = address["value"]
    held_refusal = conflict(f"this {binding['channel']} account is already bound", "address_held")
    if binding["channel"] == "telegram":
        if not TELEGRAM_ID.fullmatch(value):
            raise unprocessable("a telegram address is the vendor's numeric id")
        held = req.conn.execute(
            "SELECT principal_id FROM sortyard.notify_binding WHERE channel = 'telegram'"
            " AND address = %s AND state <> 'revoked' AND id <> %s",
            [value, binding["id"]],
        ).fetchone()
        if held is not None:
            raise held_refusal
    elif value != binding["address"]:
        raise forbidden("the answer came from another address", "wrong_address")
    try:
        # A concurrent confirm of the same address by another binding loses here, on the
        # unique index, rather than at the lookup above.
        with req.conn.transaction():
            after = _prove(
                req,
                binding["id"],
                nid,
                "state = 'proven', proven_at = clock_timestamp(), address = %s,"
                " vendor_name = coalesce(%s, vendor_name)",
                [value, vendor],
            )
    except psycopg.errors.UniqueViolation:
        raise held_refusal from None
    except _Expired:
        raise conflict("this notification has expired", "expired") from None
    result: Doc = {
        "notification_id": nid,
        "interaction": interaction,
        "binding_id": binding["id"],
        "state": "proven",
    }
    req.conn.execute(
        "UPDATE sortyard.notification SET used_at = clock_timestamp(), results = results || %s"
        " WHERE id = %s",
        [Jsonb({interaction: {"asked": asked, "result": result}}), nid],
    )
    _record(
        req,
        "notify_binding",
        binding["id"],
        "update",
        "binding.proven",
        _binding_doc(binding),
        _binding_doc(after),
    )
    return Reply(200, result)
