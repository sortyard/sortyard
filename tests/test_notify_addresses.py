"""Notification addresses through the API (sy-notify-addresses-api-v2; SY-DEC-042 Build entry 2).

CASES 1 to 14 go through the real API service over HTTP on a real Postgres: a person by their
session cookie (with the console's header), the notifier by its machine token. Rows are read
back from the test database.
"""

from __future__ import annotations

import datetime as dt
import json
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from sortyard import principals as p
from sortyard.api import auth, notify, signin
from sortyard.api.store import ApiError
from sortyard.auth.ports import Assertion, Principal, SecondFactor
from tests.api_harness import WS, Api, Response, running_api
from tests.pg import requires_postgres

pytestmark = requires_postgres

PUSH = "fcm.googleapis.com"


@pytest.fixture(scope="module")
def api() -> Iterator[Api]:
    yield from running_api()


@pytest.fixture(autouse=True)
def channels(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(notify.CHANNELS_ENV, "email,slack,telegram,webpush,sms")
    monkeypatch.setenv(notify.DRAINING_ENV, "sms")
    monkeypatch.setenv(
        notify.PUSH_SERVICES_ENV, f"https://{PUSH}, updates.push.services.mozilla.com"
    )
    monkeypatch.setenv(notify.TELEGRAM_BOT_ENV, "sortyard_bot")


class Person:
    def __init__(self, api: Api, role: str = "member") -> None:
        subject = f"person-{uuid.uuid4().hex[:12]}"
        now = dt.datetime.now(dt.UTC)
        with api.db() as conn:
            self.id = p.ensure_principal(conn, "https://idp.test/", subject)
            p.add_member(conn, WS, self.id, role, actor={"kind": "system", "id": "boot"})
            self.token = p.start_session(
                conn,
                WS,
                Assertion(
                    principal=Principal(issuer="https://idp.test/", subject=subject),
                    second_factor=SecondFactor(asserted=True, method="otp", at=now, source="claim"),
                    issued_at=now,
                    expires_at=now + dt.timedelta(hours=1),
                ),
            ).token
        self.api = api

    def call(self, method: str, rest: str, body: Any = None) -> Response:
        """A request by the session cookie, as the console makes it."""
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(
            f"{self.api.base}/v1/workspaces/{WS}/notify{rest}", data=data, method=method
        )
        req.add_header("Cookie", f"{signin.SESSION_COOKIE}={self.token}")
        req.add_header(signin.CSRF_HEADER, self.id)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw, status = resp.read(), resp.status
        except urllib.error.HTTPError as err:
            raw, status = err.read(), err.code
        return Response(status, json.loads(raw) if raw else None, {})

    def start(self, channel: str, address: str | None = None, **more: Any) -> Response:
        body: dict[str, Any] = {"channel": channel, **more}
        if address is not None:
            body["address"] = address
        return self.call("POST", "/bindings", body)


def notifier(api: Api, method: str, rest: str, body: Any = None) -> Response:
    return api.ws(method, f"/notify{rest}", "notifier", body)


def claim(api: Api, binding_id: str, **body: Any) -> list[dict[str, Any]]:
    r = notifier(api, "POST", "/deliveries/claim", {"limit": 50, **body})
    assert r.status == 200, r.body
    return [d for d in r.body["items"] if d["notification"]["binding_id"] == binding_id]


def rows(api: Api, sql: str, *args: Any) -> list[tuple[Any, ...]]:
    with api.db() as conn:
        return list(conn.execute(sql, list(args)).fetchall())


def one(api: Api, sql: str, *args: Any) -> Any:
    found = rows(api, sql, *args)
    return found[0][0] if found else None


def state(api: Api, binding_id: str) -> str:
    return str(one(api, "SELECT state FROM sortyard.notify_binding WHERE id = %s", binding_id))


def identity(api: Api, binding_id: str) -> str | None:
    found: str | None = one(
        api, "SELECT acting_identity_id FROM sortyard.notify_binding WHERE id = %s", binding_id
    )
    return found


def audits(api: Api, oid: str) -> int:
    return int(
        one(api, "SELECT count(*) FROM sortyard.audit_log WHERE doc->'object'->>'id' = %s", oid)
    )


def snapshot(api: Api) -> list[Any]:
    """Everything the notify tables hold, to show a refusal changed nothing."""
    return [
        rows(api, f"SELECT to_jsonb(t) FROM sortyard.{t} t ORDER BY 1::text")
        for t in (
            "notify_binding",
            "notification",
            "notify_delivery",
            "notify_delivery_attempt",
            "notify_preference",
        )
    ]


def slack_id() -> str:
    """A Slack address: the vendor's team id and user id together (SY-DEC-042 (1).1)."""
    return f"T{uuid.uuid4().hex[:8].upper()}/U{uuid.uuid4().hex[:10].upper()}"


def email() -> str:
    return f"p{uuid.uuid4().hex[:10]}@example.com"


def proven_slack(api: Api, person: Person) -> tuple[str, str]:
    """A Slack binding of `person`, confirmed by the notifier: its id and address."""
    address = slack_id()
    started = person.start("slack", address)
    assert started.status == 201, started.body
    (row,) = claim(api, started.body["id"])
    answer = {
        "notification_id": row["notification"]["id"],
        "answer": "confirm",
        "address": {"channel": "slack", "value": address},
        "interaction": f"i-{uuid.uuid4().hex[:8]}",
    }
    r = notifier(api, "POST", "/answers", answer)
    assert r.status == 200, r.body
    return started.body["id"], address


def test_case_1_a_session_starts_an_email_binding(api: Api) -> None:
    alice, bob = Person(api), Person(api)
    r = alice.start("email", email())
    assert r.status == 201, r.body
    bid = r.body["id"]
    assert r.body["state"] == "pending" and r.body["principal_id"] == alice.id
    assert (
        one(
            api,
            "SELECT count(*) FROM sortyard.notification WHERE binding_id = %s AND kind = 'bind'",
            bid,
        )
        == 1
    )
    deliveries = rows(
        api,
        "SELECT d.kind, d.state FROM sortyard.notify_delivery d JOIN sortyard.notification n"
        " ON n.id = d.notification_id WHERE n.binding_id = %s",
        bid,
    )
    assert deliveries == [("send", "pending")]
    mine = alice.call("GET", "/bindings")
    assert [(b["id"], b["state"]) for b in mine.body["items"]] == [(bid, "pending")]
    assert bid not in [b["id"] for b in bob.call("GET", "/bindings").body["items"]]
    assert audits(api, bid) >= 1


def test_case_2_the_notifier_claims_under_a_lease(api: Api) -> None:
    alice = Person(api)
    address = email()
    bid = alice.start("email", address).body["id"]
    (row,) = claim(api, bid)
    assert row["address"] == {"channel": "email", "value": address, "material": {}}
    assert row["lease_id"] and row["lease_until"] and row["attempt"] == 1
    attempts = (
        "SELECT attempt, lease_id, outcome FROM sortyard.notify_delivery_attempt"
        " WHERE delivery_id = %s ORDER BY attempt"
    )
    assert rows(api, attempts, row["id"]) == [(1, row["lease_id"], None)]
    assert claim(api, bid) == []  # the lease holds
    with api.db() as conn:
        conn.execute(
            "UPDATE sortyard.notify_delivery SET lease_until = now() - interval '1 second'"
            " WHERE id = %s",
            [row["id"]],
        )
    (again,) = claim(api, bid)
    assert again["id"] == row["id"] and again["attempt"] == 2
    assert rows(api, attempts, row["id"]) == [
        (1, row["lease_id"], "lease_lapsed"),
        (2, again["lease_id"], None),
    ]


def test_case_3_an_outcome_is_recorded_under_the_lease_only(api: Api) -> None:
    alice = Person(api)
    bid = alice.start("email", email()).body["id"]
    (row,) = claim(api, bid)
    held = snapshot(api)
    wrong = notifier(
        api,
        "POST",
        f"/deliveries/{row['id']}/outcome",
        {"lease_id": "lease-other", "outcome": "sent", "delivery_ref": "m-1"},
    )
    assert wrong.status == 409 and snapshot(api) == held
    ok = notifier(
        api,
        "POST",
        f"/deliveries/{row['id']}/outcome",
        {"lease_id": row["lease_id"], "outcome": "sent", "delivery_ref": "m-1"},
    )
    assert ok.status == 200, ok.body
    assert rows(
        api, "SELECT state, delivery_ref FROM sortyard.notify_delivery WHERE id = %s", row["id"]
    ) == [("sent", "m-1")]
    assert rows(
        api,
        "SELECT outcome FROM sortyard.notify_delivery_attempt WHERE delivery_id = %s",
        row["id"],
    ) == [("sent",)]
    # A lapsed lease: refused, nothing changes.
    other = alice.start("email", email()).body["id"]
    (lapsed,) = claim(api, other)
    with api.db() as conn:
        conn.execute(
            "UPDATE sortyard.notify_delivery SET lease_until = now() - interval '1 second'"
            " WHERE id = %s",
            [lapsed["id"]],
        )
    held = snapshot(api)
    late = notifier(
        api,
        "POST",
        f"/deliveries/{lapsed['id']}/outcome",
        {"lease_id": lapsed["lease_id"], "outcome": "sent", "delivery_ref": "m-2"},
    )
    assert late.status == 409 and snapshot(api) == held


def test_case_4_a_slack_confirm_proves_the_binding(api: Api) -> None:
    alice = Person(api)
    address = slack_id()
    bid = alice.start("slack", address).body["id"]
    (row,) = claim(api, bid)
    nid = row["notification"]["id"]
    answer = {
        "notification_id": nid,
        "answer": "confirm",
        "address": {"channel": "slack", "value": address},
        "interaction": "i-1",
    }
    # Refused, changing nothing: another address, an answer other than confirm.
    for bad in (
        {**answer, "address": {"channel": "slack", "value": slack_id()}},
        {**answer, "answer": "approve"},
    ):
        held = snapshot(api)
        r = notifier(api, "POST", "/answers", bad)
        assert r.status in (403, 422), r.body
        assert snapshot(api) == held
    r = notifier(api, "POST", "/answers", answer)
    assert r.status == 200 and r.body["state"] == "proven", r.body
    assert state(api, bid) == "proven" and identity(api, bid) is None
    held = snapshot(api)
    again = notifier(api, "POST", "/answers", answer)
    assert again.status == 200 and again.body == r.body and snapshot(api) == held
    # A confirm for a live or revoked binding, or an expired notification: refused.
    viewer = Person(api, "viewer")
    live, live_address = proven_slack(api, viewer)
    assert viewer.call("POST", f"/bindings/{live}/accept").status == 200
    live_nid = one(api, "SELECT id FROM sortyard.notification WHERE binding_id = %s", live)
    with api.db() as conn:
        conn.execute("UPDATE sortyard.notification SET used_at = NULL WHERE id = %s", [live_nid])
    for case in ("live", "revoked", "expired"):
        target = slack_id()
        if case == "live":
            nid2, value = live_nid, live_address
        else:
            started = alice.start("slack", target).body["id"]
            nid2, value = (
                one(api, "SELECT id FROM sortyard.notification WHERE binding_id = %s", started),
                target,
            )
            with api.db() as conn:
                if case == "revoked":
                    conn.execute(
                        "UPDATE sortyard.notify_binding SET state = 'revoked', revoked_at = now()"
                        " WHERE id = %s",
                        [started],
                    )
                else:
                    conn.execute(
                        "UPDATE sortyard.notification SET expires_at = now() - interval '1 second'"
                        " WHERE id = %s",
                        [nid2],
                    )
        held = snapshot(api)
        r = notifier(
            api,
            "POST",
            "/answers",
            {**answer, "notification_id": nid2, "address": {"channel": "slack", "value": value}},
        )
        assert r.status == 409, (case, r.body)
        assert snapshot(api) == held, case


def test_case_5_a_telegram_binding_takes_the_vendor_id(api: Api) -> None:
    alice, bob = Person(api), Person(api)
    r = alice.start("telegram")
    assert r.status == 201, r.body
    bid = r.body["id"]
    nid = one(api, "SELECT id FROM sortyard.notification WHERE binding_id = %s", bid)
    assert r.body["link"] == f"https://t.me/sortyard_bot?start={nid}"
    assert (
        one(api, "SELECT count(*) FROM sortyard.notify_delivery WHERE notification_id = %s", nid)
        == 0
    )
    vendor_id = str(uuid.uuid4().int % 10**12)
    answer = {
        "notification_id": nid,
        "answer": "confirm",
        "address": {"channel": "telegram", "value": vendor_id},
        "interaction": "tg-1",
    }
    assert notifier(api, "POST", "/answers", answer).status == 200
    assert one(api, "SELECT address FROM sortyard.notify_binding WHERE id = %s", bid) == vendor_id
    # Bob's confirm from the same Telegram account: refused.
    other = bob.start("telegram").body["id"]
    other_nid = one(api, "SELECT id FROM sortyard.notification WHERE binding_id = %s", other)
    held = snapshot(api)
    r = notifier(api, "POST", "/answers", {**answer, "notification_id": other_nid})
    assert r.status == 409 and snapshot(api) == held


def test_case_6_acceptance_needs_step_up_which_main_does_not_have(api: Api) -> None:
    alice, bob = Person(api), Person(api)
    bid, _ = proven_slack(api, alice)
    r = alice.call("POST", f"/bindings/{bid}/accept")
    assert r.status == 403 and r.body["reason_code"] == "step_up_unavailable", r.body
    assert state(api, bid) == "proven" and identity(api, bid) is None
    assert bob.call("POST", f"/bindings/{bid}/accept").status == 403
    assert notifier(api, "POST", f"/bindings/{bid}/accept").status == 403
    assert state(api, bid) == "proven"


def test_case_7_a_viewer_binding_is_delivery_only(api: Api) -> None:
    viewer = Person(api, "viewer")
    bid, _ = proven_slack(api, viewer)
    r = viewer.call("POST", f"/bindings/{bid}/accept")
    assert r.status == 200 and r.body["state"] == "live", r.body
    assert identity(api, bid) is None


def test_case_8_a_member_s_acceptance_after_step_up_makes_a_channel_identity(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(notify, "step_up_ok", lambda *a, **k: None)
    alice = Person(api)
    bid, _ = proven_slack(api, alice)
    r = alice.call("POST", f"/bindings/{bid}/accept")
    assert r.status == 200 and r.body["state"] == "live", r.body
    made = rows(
        api,
        "SELECT kind, rights FROM sortyard.acting_identity WHERE id = %s",
        identity(api, bid),
    )
    assert made == [("channel", ["item.answer_one_tap", "stage.start"])]
    # A principal lacking stage.start: its identity lacks it too.
    monkeypatch.setitem(p.ROLE_RIGHTS, p.MEMBER, p.ROLE_RIGHTS[p.MEMBER] - {p.START_STAGE})
    carol = Person(api)
    other, _ = proven_slack(api, carol)
    assert carol.call("POST", f"/bindings/{other}/accept").status == 200
    assert rows(
        api, "SELECT rights FROM sortyard.acting_identity WHERE id = %s", identity(api, other)
    ) == [(["item.answer_one_tap"],)]


def test_case_9_an_email_link_is_redeemed_by_its_starter_only(api: Api) -> None:
    alice, bob = Person(api), Person(api)
    bid = alice.start("email", email()).body["id"]
    (row,) = claim(api, bid)
    link = f"/links/{row['notification']['id']}/redeem"
    held = snapshot(api)
    assert bob.call("POST", link).status == 404
    assert snapshot(api) == held
    r = alice.call("POST", link)
    assert r.status == 200 and r.body["state"] == "live", r.body
    assert identity(api, bid) is None


def test_case_10_webpush_endpoints_are_checked(api: Api) -> None:
    alice = Person(api)
    material = {"p256dh": "BNcRdreALRFXTkOOUHK1EtK2wtaz5Ry4YfYCA", "auth": "tBHItJI5svbpez7KI4CCXg"}
    for endpoint in (
        f"http://{PUSH}/send/a",
        f"https://{PUSH}:8443/send/a",
        f"https://user:pw@{PUSH}/send/a",
        "https://169.254.169.254/latest/meta-data",
        "https://push.example.net/send/a",
    ):
        held = snapshot(api)
        r = alice.start("webpush", endpoint, material=material)
        assert r.status == 422 and r.body["reason_code"] == "push_endpoint_refused", endpoint
        assert snapshot(api) == held, endpoint
    endpoint = f"https://{PUSH}/send/{uuid.uuid4().hex}"
    r = alice.start("webpush", endpoint, material=material)
    assert r.status == 201, r.body
    assert "material" not in r.body
    assert (
        one(api, "SELECT material FROM sortyard.notify_binding WHERE id = %s", r.body["id"])
        == material
    )
    (row,) = claim(api, r.body["id"])
    assert row["address"] == {"channel": "webpush", "value": endpoint, "material": material}


def test_case_11_held_addresses_and_disabled_channels_are_refused(api: Api) -> None:
    alice, bob = Person(api), Person(api)
    address = email()
    assert alice.start("email", address).status == 201
    held = snapshot(api)
    r = bob.start("email", address)
    assert r.status == 409 and snapshot(api) == held
    for channel in ("sms", "pigeon"):
        r = bob.start(channel, "x")
        assert r.status == 422, (channel, r.body)
    assert snapshot(api) == held


def test_case_12_failing_and_revocation(api: Api, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(notify, "step_up_ok", lambda *a, **k: None)
    alice = Person(api)
    address = slack_id()
    bid = alice.start("slack", address).body["id"]
    (row,) = claim(api, bid)
    notifier(
        api,
        "POST",
        "/answers",
        {
            "notification_id": row["notification"]["id"],
            "answer": "confirm",
            "address": {"channel": "slack", "value": address},
            "interaction": "i-12",
        },
    )
    assert alice.call("POST", f"/bindings/{bid}/accept").status == 200
    ident = identity(api, bid)
    r = notifier(
        api,
        "POST",
        f"/deliveries/{row['id']}/outcome",
        {"lease_id": row["lease_id"], "outcome": "permanent", "error": "user_not_found"},
    )
    assert r.status == 200, r.body
    assert state(api, bid) == "failing"
    revoked = "SELECT revoked_at IS NOT NULL FROM sortyard.acting_identity WHERE id = %s"
    assert one(api, revoked, ident) is False
    # Removed by its principal: binding and identity revoked together.
    assert alice.call("DELETE", f"/bindings/{bid}").status == 204
    assert state(api, bid) == "revoked" and one(api, revoked, ident) is True
    # By an admin.
    admin, bob, carol = Person(api, "admin"), Person(api), Person(api)
    other, _ = proven_slack(api, bob)
    assert bob.call("POST", f"/bindings/{other}/accept").status == 200
    assert carol.call("DELETE", f"/bindings/{other}").status == 403
    assert state(api, other) == "live"
    assert admin.call("DELETE", f"/bindings/{other}").status == 204
    assert state(api, other) == "revoked" and one(api, revoked, identity(api, other)) is True
    # remove_member of the principal.
    third, _ = proven_slack(api, carol)
    assert carol.call("POST", f"/bindings/{third}/accept").status == 200
    with api.db() as conn:
        actor = p.member(conn, WS, admin.id)
        assert actor is not None
        p.remove_member(conn, actor, None, carol.id)
    assert state(api, third) == "revoked" and one(api, revoked, identity(api, third)) is True
    assert audits(api, bid) >= 3


def test_case_13_preferences_are_one_s_own(api: Api) -> None:
    alice, bob = Person(api), Person(api)
    r = alice.call("GET", f"/preferences/{alice.id}")
    assert r.status == 200 and r.body == {
        "principal_id": alice.id,
        "escalation": [],
        "decision": [],
    }
    r = alice.call("PUT", f"/preferences/{alice.id}", {"escalation": ["slack", "email"]})
    assert r.status == 200 and r.body["escalation"] == ["slack", "email"], r.body
    assert alice.call("GET", f"/preferences/{alice.id}").body["escalation"] == ["slack", "email"]
    assert audits(api, alice.id) >= 1
    assert bob.call("GET", f"/preferences/{alice.id}").status == 403
    assert bob.call("PUT", f"/preferences/{alice.id}", {"decision": ["email"]}).status == 403
    assert alice.call("PUT", f"/preferences/{alice.id}", {"decision": ["sms"]}).status == 422
    bid = alice.start("email", email()).body["id"]
    for method, rest, body in (
        ("GET", f"/preferences/{alice.id}", None),
        ("POST", "/bindings", {"channel": "email", "address": email()}),
        ("POST", f"/bindings/{bid}/accept", None),
        ("DELETE", f"/bindings/{bid}", None),
    ):
        assert notifier(api, method, rest, body).status == 403, (method, rest)


def test_case_14_only_bind_notifications_are_answered(api: Api) -> None:
    nid = uuid.uuid4().hex
    with api.db() as conn:
        conn.execute(
            "INSERT INTO sortyard.notification (id, workspace_id, kind, expires_at)"
            " VALUES (%s, %s, 'item', now() + interval '1 hour')",
            [nid, WS],
        )
    held = snapshot(api)
    r = notifier(
        api,
        "POST",
        "/answers",
        {
            "notification_id": nid,
            "answer": "confirm",
            "address": {"channel": "slack", "value": slack_id()},
            "interaction": "i-14",
        },
    )
    assert r.status == 422, r.body
    assert snapshot(api) == held


# --- the review's findings, as cases ------------------------------------------------------------


def break_glass(api: Api, person: Person, role: str) -> str:
    """An operator (break-glass) token whose actor names `person`'s principal."""
    rbid = f"rb-{uuid.uuid4().hex[:8]}"
    api.insert(
        "role_binding",
        {
            "id": rbid,
            "workspace_id": WS,
            "principal": {"kind": "operator", "id": person.id},
            "role": role,
            "scope": {"kind": "workspace"},
        },
    )
    with api.db() as conn:
        return auth.issue_operator_token(conn, rbid, on_behalf_of="test-operator").token


def test_only_a_person_s_session_reaches_the_person_operations(api: Api) -> None:
    alice, admin = Person(api), Person(api, "admin")
    bid = alice.start("email", email()).body["id"]
    (row,) = claim(api, bid)
    held = snapshot(api)
    for person, role in ((alice, "operator"), (admin, "admin")):
        token = break_glass(api, person, role)
        for method, rest, body in (
            ("GET", "/channels", None),
            ("GET", "/bindings", None),
            ("POST", "/bindings", {"channel": "email", "address": email()}),
            ("POST", f"/links/{row['notification']['id']}/redeem", None),
            ("POST", f"/bindings/{bid}/accept", None),
            ("DELETE", f"/bindings/{bid}", None),
            ("GET", f"/preferences/{person.id}", None),
            ("PUT", f"/preferences/{person.id}", {"decision": ["email"]}),
        ):
            r = api.call(method, f"/v1/workspaces/{WS}/notify{rest}", body=body, token=token)
            assert r.status == 403, (role, method, rest, r.body)
    assert snapshot(api) == held


def test_the_notifier_cannot_prove_a_link_channel(api: Api) -> None:
    alice = Person(api)
    address = email()
    bid = alice.start("email", address).body["id"]
    (row,) = claim(api, bid)
    held = snapshot(api)
    r = notifier(
        api,
        "POST",
        "/answers",
        {
            "notification_id": row["notification"]["id"],
            "answer": "confirm",
            "address": {"channel": "email", "value": address},
            "interaction": "i-link",
        },
    )
    assert r.status == 422 and r.body["reason_code"] == "link_only", r.body
    assert snapshot(api) == held
    # The link still proves it.
    redeemed = alice.call("POST", f"/links/{row['notification']['id']}/redeem")
    assert redeemed.status == 200 and redeemed.body["state"] == "live", redeemed.body


def test_a_slack_address_holds_the_team_and_the_user(api: Api) -> None:
    alice = Person(api)
    held = snapshot(api)
    for bare in ("U0123ABCD", "T0123/", "/U0123"):
        assert alice.start("slack", bare).status == 422, bare
    assert snapshot(api) == held
    bid, address = proven_slack(api, alice)
    assert one(api, "SELECT address FROM sortyard.notify_binding WHERE id = %s", bid) == address
    user = address.split("/")[1]
    # The same user id in another team is another address.
    assert alice.start("slack", f"T{uuid.uuid4().hex[:6].upper()}/{user}").status == 201
    assert Person(api).start("slack", address).status == 409


def test_no_notification_id_reaches_the_audit_trail(api: Api) -> None:
    alice = Person(api)
    for channel, address in (("email", email()), ("slack", slack_id()), ("telegram", None)):
        bid = alice.start(channel, address).body["id"]
        nid = one(api, "SELECT id FROM sortyard.notification WHERE binding_id = %s", bid)
        assert audits(api, notify.note_ref(nid)) == 1
        for table in ("audit_log", "event"):
            found = one(
                api, f"SELECT count(*) FROM sortyard.{table} t WHERE t::text LIKE %s", f"%{nid}%"
            )
            assert found == 0, (channel, table)


def test_a_replayed_interaction_must_repeat_its_answer(api: Api) -> None:
    alice = Person(api)
    address = slack_id()
    bid = alice.start("slack", address).body["id"]
    (row,) = claim(api, bid)
    answer = {
        "notification_id": row["notification"]["id"],
        "answer": "confirm",
        "address": {"channel": "slack", "value": address},
        "interaction": "i-replay",
    }
    first = notifier(api, "POST", "/answers", answer)
    assert first.status == 200, first.body
    held = snapshot(api)
    for bad in (
        {**answer, "address": {"channel": "slack", "value": slack_id()}},
        {**answer, "answer": "approve"},
    ):
        r = notifier(api, "POST", "/answers", bad)
        assert r.status == 409 and r.body["reason_code"] == "interaction_reused", r.body
        assert snapshot(api) == held
    again = notifier(api, "POST", "/answers", answer)
    assert again.status == 200 and again.body == first.body


def test_a_claim_touches_bind_deliveries_on_enabled_channels_only(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    nid = uuid.uuid4().hex
    did = f"delivery-{uuid.uuid4().hex}"
    with api.db() as conn:
        conn.execute(
            "INSERT INTO sortyard.notification (id, workspace_id, kind, expires_at)"
            " VALUES (%s, %s, 'item', now() + interval '1 hour')",
            [nid, WS],
        )
        conn.execute(
            "INSERT INTO sortyard.notify_delivery (id, workspace_id, notification_id, kind, state)"
            " VALUES (%s, %s, %s, 'send', 'pending')",
            [did, WS, nid],
        )
    alice = Person(api)
    bid = alice.start("slack", slack_id()).body["id"]
    monkeypatch.setenv(notify.DRAINING_ENV, "sms,slack")
    assert claim(api, bid) == []
    assert one(api, "SELECT state FROM sortyard.notify_delivery WHERE id = %s", did) == "pending"
    assert (
        one(
            api,
            "SELECT d.state FROM sortyard.notify_delivery d JOIN sortyard.notification n"
            " ON n.id = d.notification_id WHERE n.binding_id = %s",
            bid,
        )
        == "ineligible"
    )


def test_revocation_closes_the_open_attempt(api: Api) -> None:
    alice, admin = Person(api), Person(api, "admin")
    open_attempts = (
        "SELECT a.outcome, a.finished_at IS NOT NULL FROM sortyard.notify_delivery_attempt a"
        " JOIN sortyard.notify_delivery d ON d.id = a.delivery_id"
        " JOIN sortyard.notification n ON n.id = d.notification_id WHERE n.binding_id = %s"
    )
    bid = alice.start("email", email()).body["id"]
    (row,) = claim(api, bid)
    assert alice.call("DELETE", f"/bindings/{bid}").status == 204
    assert rows(api, open_attempts, bid) == [("lease_lapsed", True)]
    assert (
        one(api, "SELECT state FROM sortyard.notify_delivery WHERE id = %s", row["id"])
        == "ineligible"
    )
    # remove_member of the principal too.
    other = alice.start("email", email()).body["id"]
    claim(api, other)
    with api.db() as conn:
        actor = p.member(conn, WS, admin.id)
        assert actor is not None
        p.remove_member(conn, actor, None, alice.id)
    assert state(api, other) == "revoked"
    assert rows(api, open_attempts, other) == [("lease_lapsed", True)]


def test_acceptance_uses_the_configured_step_up_rule() -> None:
    class Rule:
        step_up = True

    now = dt.datetime.now(dt.UTC)
    member = p.Member("pr-1", WS, p.MEMBER, None)
    stale = p.Session("session-1", member, now + dt.timedelta(hours=1))
    with pytest.raises(ApiError) as refused:
        notify.step_up_ok(stale, dt.timedelta(seconds=300), Rule())
    assert refused.value.status == 401 and refused.value.reason_code == "step_up_required"
    fresh = p.Session("session-1", member, now + dt.timedelta(hours=1), "", now, "factor")
    notify.step_up_ok(fresh, dt.timedelta(seconds=300), Rule())
    # No step-up rule configured: Case 6's refusal.
    with pytest.raises(ApiError) as unavailable:
        notify.step_up_ok(fresh, dt.timedelta(seconds=300), None)
    assert (
        unavailable.value.status == 403 and unavailable.value.reason_code == "step_up_unavailable"
    )


def test_an_identity_granted_before_the_one_tap_right_keeps_its_role(api: Api) -> None:
    alice = Person(api)
    with api.db() as conn:
        member = p.member(conn, WS, alice.id)
        assert member is not None
        old = sorted(p.ROLE_RIGHTS[p.MEMBER] - {p.ANSWER_ONE_TAP})
        made = p.create_identity(conn, member, "agent", f"old-{uuid.uuid4().hex[:6]}", old)
        session = p.live_session(conn, alice.token)
        assert session is not None
        person = auth.Principal(
            actor={"kind": "operator", "id": alice.id},
            role="operator",
            workspace_id=WS,
            token_id=session.id,
        )
        acting = auth.act_as(conn, person, made.id)
    assert acting.role == "operator"
    assert p.ANSWER_ONE_TAP not in made.rights


def test_a_confirmation_that_waits_past_its_deadline_records_no_proof(api: Api) -> None:
    """The expiry is part of the proving write: a Telegram confirmation that waits on the
    address's unique index for a concurrent confirmation, past its notification's deadline,
    is refused as expired when the other rolls back, and records no proof."""
    alice, bob = Person(api), Person(api)
    bid = alice.start("telegram").body["id"]
    other = bob.start("telegram").body["id"]
    nid = one(api, "SELECT id FROM sortyard.notification WHERE binding_id = %s", bid)
    vendor_id = str(uuid.uuid4().int % 10**12)
    with api.db() as conn:
        conn.execute(
            "UPDATE sortyard.notification SET expires_at = clock_timestamp() + interval '1.5 s'"
            " WHERE id = %s",
            [nid],
        )
    held = snapshot(api)
    answer = {
        "notification_id": nid,
        "answer": "confirm",
        "address": {"channel": "telegram", "value": vendor_id},
        "interaction": "tg-wait",
    }
    replies: list[Response] = []
    with api.db() as rival:
        # Bob's confirmation of the same account, uncommitted: Alice's write waits on it.
        rival.autocommit = False
        rival.execute(
            "UPDATE sortyard.notify_binding SET address = %s WHERE id = %s", [vendor_id, other]
        )
        waiter = threading.Thread(
            target=lambda: replies.append(notifier(api, "POST", "/answers", answer))
        )
        waiter.start()
        time.sleep(3)
        assert waiter.is_alive(), "the confirmation did not wait on the rival"
        rival.rollback()
        waiter.join(timeout=10)
    (r,) = replies
    assert r.status == 409 and r.body["reason_code"] == "expired", r.body
    assert state(api, bid) == "pending"
    assert snapshot(api) == held
