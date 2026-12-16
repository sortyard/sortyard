"""Acceptance (SY-DEC-042 Build entry 8): the Web Push channel adapter, CASE 1-9.

The adapter (`sortyard.notify.adapters.webpush`) sends through its resolver and connector seams
to the strict fake push service (tests/fake_push.py), a TLS server on 127.0.0.1 that verifies
the VAPID JWT and decrypts the body with the test subscription's private key. The test resolver
maps the push-service host to a public address and the test connector records each connection
(the address, host and port it was asked for) and connects that address to the fake. The
encryption and the fake's VAPID verifier are held to the RFC vectors in tests/contracts/webpush/.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from sortyard.notify import loader
from sortyard.notify.adapters import webpush
from sortyard.notify.adapters.webpush import (
    PinnedHTTPSConnection,
    WebPush,
    b64url,
    decrypt,
    encrypt,
    unb64url,
    vapid_jwt,
)
from sortyard.notify.ports import (
    CONTENT_FREE_TEXT,
    Address,
    AnswerOption,
    DeliveryFailed,
    DeliveryRef,
    InboundRequest,
    Notification,
    NotificationItem,
    NotificationUpdate,
    NotInteractive,
)
from tests.fake_push import Answer, FakePushService, Subscription, VapidRefused, verify_vapid

VECTORS = Path(__file__).parent / "contracts" / "webpush"
HOST = "fcm.googleapis.com"
PUBLIC = "142.250.180.10"
EXPIRES = dt.datetime(2026, 12, 20, tzinfo=dt.UTC)


def pem(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def point(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )


class Resolver:
    """The test resolver: a fixed map of host to addresses, counting every resolution."""

    def __init__(self, addresses: dict[str, list[str]]) -> None:
        self.addresses = addresses
        self.calls: list[str] = []

    def __call__(self, host: str, port: int) -> list[str]:
        self.calls.append(host)
        return self.addresses.get(host, [])


class Connector:
    """The test connector: records every connection and connects it to the fake."""

    def __init__(self, fake: FakePushService) -> None:
        self.fake = fake
        self.connections: list[tuple[str, str, int]] = []

    def __call__(self, address: str, host: str, port: int) -> PinnedHTTPSConnection:
        self.connections.append((address, host, port))
        return PinnedHTTPSConnection(
            "127.0.0.1", host, self.fake.port, context=self.fake.client_context()
        )


@dataclasses.dataclass
class World:
    fake: FakePushService
    key: ec.EllipticCurvePrivateKey
    resolver: Resolver
    connector: Connector
    subscription: Subscription
    make: Callable[..., WebPush]

    @property
    def adapter(self) -> WebPush:
        return self.make()

    def address(self, endpoint: str | None = None) -> Address:
        return Address(
            "webpush", endpoint or self.subscription.endpoint, self.subscription.material
        )

    def payloads(self) -> list[dict[str, object]]:
        return [json.loads(r.payload) for r in self.fake.received if r.payload is not None]


@pytest.fixture
def world() -> Iterator[World]:
    key = ec.generate_private_key(ec.SECP256R1())
    fake = FakePushService(server_key=point(key), host=HOST)
    resolver = Resolver({HOST: [PUBLIC]})
    connector = Connector(fake)

    def make(settings: dict[str, str] | None = None, **kw: object) -> WebPush:
        given = {"SUBJECT": "mailto:ops@sortyard.example", "TTL": "3600", **(settings or {})}
        return WebPush(
            given,
            lambda name: pem(key) if name == "vapid_private_key" else b"",
            resolver=kw.get("resolver", resolver),  # type: ignore[arg-type]
            connector=kw.get("connector", connector),  # type: ignore[arg-type]
        )

    try:
        yield World(fake, key, resolver, connector, fake.subscribe(), make)
    finally:
        fake.close()


def notification(**item: str) -> Notification:
    return Notification(
        id="n-1",
        kind="item",
        item=NotificationItem(workspace="acme", **item),
        question="",
        answers=(
            AnswerOption("retry", "Retry", "one_tap"),
            AnswerOption("stop", "Stop", "console"),
        ),
        link="https://sortyard.example/console/notify/n-1",
        expires=EXPIRES,
    )


# CASE 1


def test_case1_send_delivers_the_payload_the_fake_decrypts(world: World) -> None:
    location = f"https://{HOST}/m/message-1"
    world.fake.answer = Answer(201, location)

    ref = world.adapter.send(world.address(), notification())

    [received] = world.fake.received
    assert received.status == 201, received.refused
    assert ref == DeliveryRef("webpush", location)
    assert world.payloads() == [
        {
            "text": CONTENT_FREE_TEXT,
            "workspace": "acme",
            "actions": [
                {
                    "label": "Retry",
                    "link": "https://sortyard.example/console/notify/n-1?answer=retry",
                },
                {
                    "label": "Stop",
                    "link": "https://sortyard.example/console/notify/n-1?answer=stop",
                },
            ],
        }
    ]
    assert received.headers["Content-Encoding"] == "aes128gcm"
    assert received.headers["TTL"] == "3600"
    assert received.headers["Host"] == f"{HOST}:{world.fake.port}"
    assert world.connector.connections == [(PUBLIC, HOST, 443)]


def test_case1_topic_is_the_same_on_a_resend(world: World) -> None:
    world.adapter.send(world.address(), notification())
    world.adapter.send(world.address(), notification())
    first, second = world.fake.received
    assert first.headers["Topic"] == second.headers["Topic"]
    assert first.payload == second.payload  # same plaintext; the bodies differ (fresh salt)


def test_the_entry_point_loads_webpush_by_name(world: World) -> None:
    environ = {
        "SORTYARD_NOTIFY_CHANNELS": "webpush",
        "SORTYARD_NOTIFY_WEBPUSH_SUBJECT": "https://sortyard.example",
    }
    channels = loader.load_channels(environ, lambda name: lambda secret: pem(world.key))
    adapter = channels.enabled["webpush"]
    assert isinstance(adapter, WebPush)
    assert adapter.subject == "https://sortyard.example"
    assert adapter.services == (
        "fcm.googleapis.com",
        "updates.push.services.mozilla.com",
        "web.push.apple.com",
        "*.notify.windows.com",
    )


# CASE 2


def test_case2_encryption_produces_the_rfc8291_ciphertext() -> None:
    v = json.loads((VECTORS / "rfc8291-appendix-a.json").read_text())
    as_private = ec.derive_private_key(
        int.from_bytes(unb64url(v["as_private"]), "big"), ec.SECP256R1()
    )
    ua_private = ec.derive_private_key(
        int.from_bytes(unb64url(v["ua_private"]), "big"), ec.SECP256R1()
    )
    assert b64url(point(as_private)) == v["as_public"]
    assert b64url(point(ua_private)) == v["ua_public"]

    body = encrypt(
        unb64url(v["plaintext"]),
        unb64url(v["ua_public"]),
        unb64url(v["auth_secret"]),
        as_private=as_private,
        salt=unb64url(v["salt"]),
    )

    assert b64url(body) == v["body"]
    # The fake's side: the RFC's body decrypts to the RFC's plaintext.
    assert decrypt(unb64url(v["body"]), ua_private, unb64url(v["auth_secret"])) == unb64url(
        v["plaintext"]
    )


def test_case2_the_fake_verifier_holds_the_rfc8292_example() -> None:
    v = json.loads((VECTORS / "rfc8292-example.json").read_text())
    authorization = f"vapid t={v['t']}, k={v['k']}"
    claims = verify_vapid(
        authorization,
        server_key=unb64url(v["k"]),
        audience=v["claims"]["aud"],
        now=v["claims"]["exp"] - 3600,
    )
    assert claims == v["claims"]
    tampered = v["t"][:-2] + ("AA" if not v["t"].endswith("AA") else "BB")
    with pytest.raises(VapidRefused):
        verify_vapid(
            f"vapid t={tampered}, k={v['k']}",
            server_key=unb64url(v["k"]),
            audience=v["claims"]["aud"],
            now=v["claims"]["exp"] - 3600,
        )


# CASE 3


@pytest.mark.parametrize(
    "material",
    [{}, {"p256dh": "", "auth": ""}, {"auth": "x"}, {"p256dh": "BCVx"}],
)
def test_case3_empty_material_fails_permanently_without_a_request(
    world: World, material: dict[str, str]
) -> None:
    address = Address("webpush", world.subscription.endpoint, material)
    with pytest.raises(DeliveryFailed) as failed:
        world.adapter.send(address, notification())
    assert failed.value.retryable is False
    assert world.connector.connections == []
    assert world.resolver.calls == []
    assert world.fake.received == []


# CASE 4


def _post(world: World, authorization: str) -> int:
    body = encrypt(
        b'{"text":"x"}', unb64url(world.subscription.p256dh), world.subscription.auth_secret
    )
    connection = PinnedHTTPSConnection(
        "127.0.0.1", HOST, world.fake.port, context=world.fake.client_context()
    )
    path = world.subscription.endpoint.removeprefix(f"https://{HOST}")
    connection.request(
        "POST",
        path,
        body=body,
        headers={"Authorization": authorization, "Content-Encoding": "aes128gcm", "TTL": "60"},
    )
    status = connection.getresponse().status
    connection.close()
    return status


def test_case4_the_fake_refuses_a_jwt_of_another_key_or_too_far_ahead(world: World) -> None:
    k = b64url(point(world.key))
    other = ec.generate_private_key(ec.SECP256R1())
    origin = f"https://{HOST}"
    now = int(time.time())

    signed_by_other = vapid_jwt(other, origin, "mailto:a@b.example", now + 3600)
    assert _post(world, f"vapid t={signed_by_other}, k={k}") == 401
    # The other key named as k too: not the key the subscription was made with.
    assert _post(world, f"vapid t={signed_by_other}, k={b64url(point(other))}") == 401
    too_far = vapid_jwt(world.key, origin, "mailto:a@b.example", now + 25 * 3600)
    assert _post(world, f"vapid t={too_far}, k={k}") == 401
    assert _post(world, "") == 401
    good = vapid_jwt(world.key, origin, "mailto:a@b.example", now + 3600)
    assert _post(world, f"vapid t={good}, k={k}") == 201


def test_case4_the_adapters_jwt_is_accepted_with_the_endpoints_origin(world: World) -> None:
    world.adapter.send(world.address(), notification())
    [received] = world.fake.received
    assert received.status == 201
    authorization = received.headers["Authorization"]
    claims = verify_vapid(
        authorization, server_key=point(world.key), audience=f"https://{HOST}", now=time.time()
    )
    assert claims["aud"] == f"https://{HOST}"
    assert claims["sub"] == "mailto:ops@sortyard.example"
    assert time.time() < claims["exp"] <= time.time() + 12 * 3600 + 5


# CASE 5


@pytest.mark.parametrize(("status", "retryable"), [(410, False), (404, False), (429, True)])
def test_case5_gone_and_rate_limited(world: World, status: int, retryable: bool) -> None:
    world.fake.answer = Answer(status)
    with pytest.raises(DeliveryFailed) as failed:
        world.adapter.send(world.address(), notification())
    assert failed.value.retryable is retryable
    assert [r.status for r in world.fake.received] == [status]


def test_case5_an_unknown_subscription_is_the_fakes_404(world: World) -> None:
    with pytest.raises(DeliveryFailed) as failed:
        world.adapter.send(world.address(f"https://{HOST}/fcm/send/none"), notification())
    assert failed.value.retryable is False
    assert [r.status for r in world.fake.received] == [404]


# CASE 6


def test_case6_the_payload_carries_no_item_content(world: World) -> None:
    given = dataclasses.replace(
        notification(
            project="web",
            item_id="it-7",
            title="Ship the thing",
            state="escalated",
            reason="tests went red",
        ),
        question="Retry the deploy?",
    )
    world.adapter.send(world.address(), given)
    [received] = world.fake.received
    assert received.payload is not None
    text = received.payload.decode()
    for secret in ("Ship the thing", "tests went red", "Retry the deploy?", "it-7", "escalated"):
        assert secret not in text
    decoded = json.loads(text)
    assert set(decoded) == {"text", "workspace", "actions"}
    assert decoded["text"] == CONTENT_FREE_TEXT
    assert all(set(action) == {"label", "link"} for action in decoded["actions"])


# CASE 7


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://push.evil.example/fcm/send/x",
        f"http://{HOST}/fcm/send/x",
        f"https://{HOST}:8443/fcm/send/x",
        f"https://user:pw@{HOST}/fcm/send/x",
        f"https://user@{HOST}/fcm/send/x",
    ],
)
def test_case7_endpoints_outside_the_rules_are_refused(world: World, endpoint: str) -> None:
    with pytest.raises(DeliveryFailed) as failed:
        world.adapter.send(world.address(endpoint), notification())
    assert failed.value.retryable is False
    assert world.connector.connections == []


@pytest.mark.parametrize(
    "resolved",
    [
        ["127.0.0.1"],
        ["10.0.0.5"],
        ["169.254.169.254"],
        [PUBLIC, "10.0.0.5"],
        ["::ffff:127.0.0.1"],
        # Admitted by Python 3.11's is_global: multicast, IPv6 site-local, IPv4-compatible.
        ["224.0.0.1"],
        ["239.255.255.250"],
        ["ff0e::1"],
        ["ff05::2"],
        ["fec0::1"],
        ["::10.0.0.5"],
        # IPv4 behind a relay or translator: 6to4, Teredo, NAT64; and the others outside 2000::/3.
        ["2002:a00:5::1"],
        ["2001:0:a00:5::1"],
        ["64:ff9b::a00:5"],
        ["fd00:ec2::254"],
        ["fc00::1"],
        ["fe80::1"],
        ["::1"],
        ["100.64.0.1"],
        ["not-an-address"],
    ],
)
def test_case7_an_allowed_host_resolving_to_a_private_address_is_refused(
    world: World, resolved: list[str]
) -> None:
    world.resolver.addresses[HOST] = resolved
    with pytest.raises(DeliveryFailed) as failed:
        world.adapter.send(world.address(), notification())
    assert failed.value.retryable is False
    assert world.connector.connections == []
    assert world.fake.received == []


def test_case7_a_public_ipv6_address_is_connected_to(world: World) -> None:
    world.resolver.addresses[HOST] = ["2a00:1450:4001:80b::200a"]
    world.adapter.send(world.address(), notification())
    assert world.connector.connections == [("2a00:1450:4001:80b::200a", HOST, 443)]


@pytest.mark.parametrize(
    "endpoint",
    [
        f"https://{HOST}/fcm/send/a b",
        f"https://{HOST}/fcm/send/\u00e9",
        f'https://{HOST}/fcm/send/x?a="b"',
        f"https://{HOST}/fcm/send/x%zz",
        f"https://{HOST}/fcm/send/x\x00",
        f"https://{HOST}/fcm/send/<x>",
        "https://\u00e9.notify.windows.com/w/x",
        "https://a_b.notify.windows.com/w/x",
    ],
)
def test_case7_a_malformed_request_target_is_refused_permanently(
    world: World, endpoint: str
) -> None:
    with pytest.raises(DeliveryFailed) as failed:
        world.adapter.send(world.address(endpoint), notification())
    assert failed.value.retryable is False
    assert world.connector.connections == []
    assert world.fake.received == []


def test_case1_the_one_record_is_strictly_shorter_than_rs(world: World) -> None:
    # RFC 8291 section 4: rs greater than plaintext + delimiter + tag.
    ua = ec.generate_private_key(ec.SECP256R1())
    auth = b"\x01" * 16
    largest = b"x" * webpush.MAX_PLAINTEXT
    body = encrypt(largest, point(ua), auth)
    rs = int.from_bytes(body[16:20], "big")
    assert len(body) - 86 < rs
    assert decrypt(body, ua, auth) == largest
    with pytest.raises(ValueError):
        encrypt(largest + b"x", point(ua), auth)


def test_case1_a_message_over_one_record_fails_permanently_without_a_request(
    world: World,
) -> None:
    many = tuple(AnswerOption(f"a{i}", "L" * 200, "one_tap") for i in range(40))
    with pytest.raises(DeliveryFailed) as failed:
        world.adapter.send(world.address(), dataclasses.replace(notification(), answers=many))
    assert failed.value.retryable is False
    assert world.connector.connections == []
    assert world.fake.received == []


def test_case7_a_wildcard_service_takes_subdomains_only(world: World) -> None:
    adapter = world.make({"PUSH_SERVICES": "*.notify.windows.com"})
    for endpoint in ("https://notify.windows.com/x", f"https://{HOST}/x"):
        with pytest.raises(DeliveryFailed):
            adapter.send(world.address(endpoint), notification())
    assert world.connector.connections == []
    world.resolver.addresses["wns2-par02p.notify.windows.com"] = ["10.1.1.1"]
    with pytest.raises(DeliveryFailed, match="non-public"):
        adapter.send(
            world.address("https://wns2-par02p.notify.windows.com/w/?token=1"), notification()
        )


# CASE 8


def test_case8_a_redirect_is_not_followed(world: World) -> None:
    world.fake.answer = Answer(301, f"https://{HOST}/elsewhere")
    with pytest.raises(DeliveryFailed) as failed:
        world.adapter.send(world.address(), notification())
    assert failed.value.retryable is False
    assert world.connector.connections == [(PUBLIC, HOST, 443)]
    assert world.resolver.calls == [HOST]
    assert [r.path for r in world.fake.received] == [
        world.subscription.endpoint.removeprefix(f"https://{HOST}")
    ]


# CASE 9


def test_case9_no_inbound_and_no_edit(world: World) -> None:
    assert WebPush.capabilities.inbound is False
    assert WebPush.capabilities.edit is False
    adapter = world.adapter
    with pytest.raises(NotInteractive):
        adapter.receive(InboundRequest({}, b"{}", dt.datetime.now(dt.UTC)))
    with pytest.raises(DeliveryFailed) as failed:
        adapter.edit(DeliveryRef("webpush", "x"), NotificationUpdate("n-1", "https://x"))
    assert failed.value.retryable is False


def test_module_uses_no_vendor_sdk() -> None:
    source = Path(webpush.__file__).read_text()
    assert "pywebpush" not in source and "py_vapid" not in source
