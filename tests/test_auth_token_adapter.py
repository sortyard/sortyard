"""The token-verifying auth adapter (SY-DEC-028 (1).4, build entry 2: sy-auth-token-adapter).

A local issuer signs tokens with keys it publishes as a JWKS, served to the adapter through an
injected fetch; the clock is injected too. A valid token with its second factor is accepted;
wrong issuer, wrong audience, `alg: none`, expired, unknown `kid` and a missing factor are each
refused with their reason. Firebase: a session-cookie token and an untrusted tenant are
refused, and the same `sub` in two tenants is two principals.
"""

from __future__ import annotations

import base64
import hmac
import json
from importlib import metadata
from typing import Any

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from sortyard.auth import AuthRefused, NotInteractive
from sortyard.auth.token import (
    FIREBASE_JWKS_URL,
    ConfigError,
    TokenConfig,
    TokenVerifyingProvider,
    config_from_settings,
    firebase,
)

NOW = 1_800_000_000.0
PROJECT = "demo-project"
ISSUER = f"https://securetoken.google.com/{PROJECT}"


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def b64_int(value: int) -> str:
    return b64(value.to_bytes((value.bit_length() + 7) // 8, "big"))


class Issuer:
    """Signs tokens, publishes its keys; rotates by adding a key and dropping old ones."""

    def __init__(self) -> None:
        self.keys: dict[str, Any] = {}
        self.published: list[str] = []
        self.fetches = 0
        self.add("k1")

    def add(self, kid: str, kind: str = "rsa") -> None:
        self.keys[kid] = (
            rsa.generate_private_key(public_exponent=65537, key_size=2048)
            if kind == "rsa"
            else ec.generate_private_key(ec.SECP256R1())
        )
        self.published.append(kid)

    def jwk(self, kid: str) -> dict[str, Any]:
        key = self.keys[kid]
        if isinstance(key, rsa.RSAPrivateKey):
            numbers = key.public_key().public_numbers()
            return {
                "kid": kid,
                "kty": "RSA",
                "use": "sig",
                "n": b64_int(numbers.n),
                "e": b64_int(numbers.e),
            }
        point = key.public_key().public_numbers()
        return {
            "kid": kid,
            "kty": "EC",
            "crv": "P-256",
            "x": b64(point.x.to_bytes(32, "big")),
            "y": b64(point.y.to_bytes(32, "big")),
        }

    def fetch(self, url: str) -> bytes:
        assert url == FIREBASE_JWKS_URL
        self.fetches += 1
        return json.dumps({"keys": [self.jwk(kid) for kid in self.published]}).encode()

    def sign(
        self, claims: dict[str, Any], kid: str = "k1", alg: str = "RS256", **header: Any
    ) -> str:
        head = {"alg": alg, "kid": kid, "typ": "JWT", **header}
        signing_input = f"{b64(json.dumps(head).encode())}.{b64(json.dumps(claims).encode())}"
        if alg == "none":
            return f"{signing_input}."
        key = self.keys[kid]
        data = signing_input.encode()
        if alg == "RS256":
            signature = key.sign(data, padding.PKCS1v15(), hashes.SHA256())
        else:  # ES256
            r, s = decode_dss_signature(key.sign(data, ec.ECDSA(hashes.SHA256())))
            signature = r.to_bytes(32, "big") + s.to_bytes(32, "big")
        return f"{signing_input}.{b64(signature)}"


def claims(**changes: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "iss": ISSUER,
        "aud": PROJECT,
        "sub": "user-1",
        "iat": NOW - 60,
        "exp": NOW + 3000,
        "auth_time": NOW - 120,
        "email": "a@example.test",
        "email_verified": True,
        "firebase": {"sign_in_provider": "password", "sign_in_second_factor": "totp"},
    }
    base.update(changes)
    return {key: value for key, value in base.items() if value is not None}


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def issuer() -> Issuer:
    return Issuer()


@pytest.fixture
def clock() -> Clock:
    return Clock()


def adapter(
    issuer: Issuer, clock: Clock, tenants: tuple[str, ...] = ("",), **overrides: Any
) -> TokenVerifyingProvider:
    return TokenVerifyingProvider(
        firebase(PROJECT, tenants, **overrides), fetch=issuer.fetch, clock=clock
    )


def refused(provider: TokenVerifyingProvider, token: str) -> str:
    with pytest.raises(AuthRefused) as caught:
        provider.complete(token)
    return caught.value.reason


def test_valid_token_with_a_second_factor_is_accepted(issuer: Issuer, clock: Clock) -> None:
    assertion = adapter(issuer, clock).complete("Bearer " + issuer.sign(claims()))
    assert assertion.principal.key == (ISSUER, "user-1")
    assert assertion.principal.email == "a@example.test"
    assert assertion.principal.email_verified is True
    assert assertion.second_factor.asserted is True
    assert assertion.second_factor.method == "totp"
    assert assertion.second_factor.source == "claim"
    assert assertion.second_factor.at is not None
    assert assertion.second_factor.at.timestamp() == NOW - 120
    assert assertion.expires_at.timestamp() == NOW + 3000
    assert assertion.issued_at.timestamp() == NOW - 60


def test_each_bad_token_is_refused_with_its_reason(issuer: Issuer, clock: Clock) -> None:
    provider = adapter(issuer, clock)
    assert refused(provider, issuer.sign(claims(iss="https://other.example"))) == "wrong_issuer"
    assert refused(provider, issuer.sign(claims(aud="other-project"))) == "wrong_audience"
    assert refused(provider, issuer.sign(claims(), alg="none")) == "algorithm_not_allowed"
    assert refused(provider, issuer.sign(claims(exp=NOW - 3600))) == "expired"
    assert refused(provider, issuer.sign(claims(iat=NOW + 3600))) == "not_yet_valid"
    assert refused(provider, issuer.sign(claims(sub=""))) == "missing_claim"
    # A key the issuer never published.
    issuer.keys["stray"] = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    assert refused(provider, issuer.sign(claims(), kid="stray")) == "unknown_kid"
    # A token signed by another key under a published kid, or altered after signing.
    token = issuer.sign(claims())
    head, _, signature = token.split(".")
    forged = b64(json.dumps(claims(sub="someone-else")).encode())
    assert refused(provider, f"{head}.{forged}.{signature}") == "bad_signature"
    assert refused(provider, "not-a-token") == "malformed"


def test_a_missing_or_unlisted_second_factor_is_refused(issuer: Issuer, clock: Clock) -> None:
    provider = adapter(issuer, clock)
    plain = claims(firebase={"sign_in_provider": "password"})
    with pytest.raises(AuthRefused) as caught:
        provider.complete(issuer.sign(plain))
    assert caught.value.reason == "no_second_factor"
    assert "firebase.sign_in_second_factor is absent" in caught.value.detail
    other = claims(firebase={"sign_in_second_factor": "email"})
    with pytest.raises(AuthRefused) as caught:
        provider.complete(issuer.sign(other))
    assert caught.value.reason == "no_second_factor"
    assert "'email'" in caught.value.detail


def test_the_algorithm_must_be_on_the_allow_list(issuer: Issuer, clock: Clock) -> None:
    issuer.add("ec1", kind="ec")
    token = issuer.sign(claims(), kid="ec1", alg="ES256")
    assert refused(adapter(issuer, clock), token) == "algorithm_not_allowed"
    allowed = adapter(issuer, Clock(), algorithms=("RS256", "ES256"))
    assert allowed.complete(token).principal.subject == "user-1"
    # An HMAC token made with the public key as its secret is never considered.
    head = b64(json.dumps({"alg": "HS256", "kid": "k1"}).encode())
    body = b64(json.dumps(claims()).encode())
    mac = hmac.new(json.dumps(issuer.jwk("k1")).encode(), f"{head}.{body}".encode(), "sha256")
    assert refused(allowed, f"{head}.{body}.{b64(mac.digest())}") == "algorithm_not_allowed"
    with pytest.raises(ConfigError):
        firebase(PROJECT, algorithms=("HS256",))
    with pytest.raises(ConfigError):
        firebase(PROJECT, algorithms=("none",))


def test_a_rotated_key_is_fetched_and_a_retired_one_refused(issuer: Issuer, clock: Clock) -> None:
    provider = adapter(issuer, clock)

    def fresh() -> dict[str, Any]:
        return claims(iat=clock.now - 60, exp=clock.now + 3000, auth_time=clock.now - 120)

    assert provider.complete(issuer.sign(fresh())).principal.subject == "user-1"
    assert issuer.fetches == 1
    # The issuer rotates: a new key appears; a token under it fetches the set again.
    issuer.add("k2")
    clock.now += 60
    assert provider.complete(issuer.sign(fresh(), kid="k2")).principal.subject == "user-1"
    assert issuer.fetches == 2
    # An unknown kid does not fetch again within the minimum interval.
    issuer.keys["k3"] = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    assert refused(provider, issuer.sign(fresh(), kid="k3")) == "unknown_kid"
    assert refused(provider, issuer.sign(fresh(), kid="k3")) == "unknown_kid"
    assert issuer.fetches == 2
    # The old key is retired; once the set is fetched again, its tokens are refused.
    issuer.published = ["k2"]
    clock.now += 3600
    assert refused(provider, issuer.sign(fresh())) == "unknown_kid"
    assert provider.complete(issuer.sign(fresh(), kid="k2")).principal.subject == "user-1"


def test_a_firebase_session_cookie_is_refused(issuer: Issuer, clock: Clock) -> None:
    cookie = claims(iss=f"https://session.firebase.google.com/{PROJECT}")
    # Whether signed by a key of the ID-token set or by its own (unpublished) keys.
    issuer.keys["cookie"] = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    provider = adapter(issuer, clock)
    assert refused(provider, issuer.sign(cookie)) == "session_cookie"
    assert refused(provider, issuer.sign(cookie, kid="cookie")) == "session_cookie"


def test_tenants_are_trusted_by_name_and_kept_apart(issuer: Issuer, clock: Clock) -> None:
    def in_tenant(tenant: str | None) -> dict[str, Any]:
        factor: dict[str, Any] = {"sign_in_second_factor": "phone"}
        if tenant is not None:
            factor["tenant"] = tenant
        return claims(sub="same-sub", firebase=factor)

    provider = adapter(issuer, clock, tenants=("tenant-a", "tenant-b"))
    a = provider.complete(issuer.sign(in_tenant("tenant-a"))).principal
    b = provider.complete(issuer.sign(in_tenant("tenant-b"))).principal
    assert a.subject == b.subject == "same-sub"
    assert a.key == (f"{ISSUER}#tenant-a", "same-sub")
    assert b.key == (f"{ISSUER}#tenant-b", "same-sub")
    assert a.key != b.key
    assert refused(provider, issuer.sign(in_tenant("tenant-c"))) == "untrusted_tenant"
    # The project-level pool (no tenant) is trusted only when "" is listed.
    assert refused(provider, issuer.sign(in_tenant(None))) == "untrusted_tenant"
    project = adapter(issuer, clock, tenants=("",)).complete(issuer.sign(in_tenant(None)))
    assert project.principal.key == (ISSUER, "same-sub")


def test_no_configuration_accepts_anything_unnamed() -> None:
    with pytest.raises(ConfigError):
        firebase(PROJECT, second_factor_values=())
    with pytest.raises(ConfigError):
        firebase(PROJECT, trusted_tenants=())
    with pytest.raises(ConfigError):
        firebase("")
    with pytest.raises(ConfigError):
        config_from_settings({})  # no issuer, no mapping
    with pytest.raises(ConfigError):
        config_from_settings({"SORTYARD_AUTH_TOKEN_PRESET": "firebase"})
    generic = {
        "SORTYARD_AUTH_TOKEN_ISSUER": "https://issuer.example",
        "SORTYARD_AUTH_TOKEN_AUDIENCE": "sortyard",
        "SORTYARD_AUTH_TOKEN_JWKS_URL": "https://issuer.example/jwks",
        "SORTYARD_AUTH_TOKEN_ALGORITHMS": "RS256,ES256",
        "SORTYARD_AUTH_TOKEN_SECOND_FACTOR_CLAIM": "mfa_method",
    }
    with pytest.raises(ConfigError):
        config_from_settings(generic)  # no accepted values
    config = config_from_settings({**generic, "SORTYARD_AUTH_TOKEN_SECOND_FACTOR_VALUES": "otp"})
    assert config.algorithms == ("RS256", "ES256")
    assert config.second_factor_values == ("otp",)
    assert isinstance(config, TokenConfig)
    with pytest.raises(ConfigError):
        config_from_settings({**generic, "SORTYARD_AUTH_TOKEN_JWKS_URL": "http://insecure"})
    firebase_settings = config_from_settings(
        {
            "SORTYARD_AUTH_TOKEN_PRESET": "firebase",
            "SORTYARD_AUTH_FIREBASE_PROJECT": PROJECT,
            "SORTYARD_AUTH_TOKEN_TRUSTED_TENANTS": '["", "tenant-a"]',
        }
    )
    assert firebase_settings == firebase(PROJECT, ("", "tenant-a"))


def test_the_adapter_has_no_browser_flow_and_is_an_entry_point(
    issuer: Issuer, clock: Clock
) -> None:
    provider = adapter(issuer, clock)
    assert provider.capabilities.second_factor is True
    assert provider.capabilities.interactive is False
    with pytest.raises(NotInteractive):
        provider.begin("https://sortyard.example/callback", "state")
    points = metadata.entry_points(group="sortyard.auth_providers")
    assert [p.value for p in points if p.name == "token"] == ["sortyard.auth.token:from_settings"]
