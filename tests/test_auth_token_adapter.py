"""The token-verifying auth adapter (SY-DEC-028 (1).4, build entry 2: sy-auth-token-adapter).

A local issuer signs tokens with keys it publishes as a JWKS, served to the adapter through an
injected fetch; the clock is injected too. A valid token with its second factor is accepted;
wrong issuer, wrong audience, `alg: none`, expired, unknown `kid` and a missing factor are each
refused with their reason. Firebase: a session-cookie token and an untrusted tenant are
refused, and the same `sub` in two tenants is two principals.
"""

from __future__ import annotations

import base64
import datetime as dt
import email.utils
import hmac
import json
import math
import threading
import time
from importlib import metadata
from typing import Any

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from sortyard import principals
from sortyard.api.store import ApiError
from sortyard.auth import AuthConfigError, AuthRefused, NotInteractive, Reauth, signature, stepup
from sortyard.auth.token import (
    EXPIRED,
    FIREBASE_JWKS_URL,
    FIREBASE_SECOND_FACTORS,
    ConfigError,
    Fetched,
    TokenConfig,
    TokenVerifyingProvider,
    config_from_settings,
    firebase,
    response_freshness,
    response_lifetime,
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
        firebase(PROJECT, tenants, **overrides), fetch=issuer.fetch, clock=clock, monotonic=clock
    )


def refused(provider: TokenVerifyingProvider, token: str) -> str:
    with pytest.raises(AuthRefused) as caught:
        provider.complete(token)
    return caught.value.code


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
    assert caught.value.code == "no_second_factor"
    assert "firebase.sign_in_second_factor is absent" in caught.value.reason
    other = claims(firebase={"sign_in_second_factor": "email"})
    with pytest.raises(AuthRefused) as caught:
        provider.complete(issuer.sign(other))
    assert caught.value.code == "no_second_factor"
    assert "is not an accepted value" in caught.value.reason
    assert "email" not in caught.value.reason  # the token's value is not echoed


def test_a_refusal_never_echoes_the_token_s_values(issuer: Issuer, clock: Clock) -> None:
    provider = adapter(issuer, clock)
    marker = "secret-looking-value"
    tokens = (
        issuer.sign(claims(iss=f"https://{marker}.example")),
        issuer.sign(claims(aud=marker)),
        issuer.sign(claims(firebase={"sign_in_second_factor": marker})),
        issuer.sign(claims(firebase={"sign_in_second_factor": "totp", "tenant": marker})),
    )
    _, _, rest = issuer.sign(claims()).partition(".")
    # An unverified header's alg and kid: an alg off the allow-list, a kid in no key set.
    headers = ({"alg": marker, "kid": "k1"}, {"alg": "RS256", "kid": marker})
    forged = tuple(f"{b64(json.dumps(h).encode())}.{rest}" for h in headers)
    for token in (*tokens, *forged):
        with pytest.raises(AuthRefused) as caught:
            provider.complete(token)
        assert marker not in str(caught.value), caught.value


def test_a_key_retired_while_its_token_was_checked_vouches_for_nothing(
    issuer: Issuer, clock: Clock
) -> None:
    provider = adapter(issuer, clock)
    token = issuer.sign(claims())
    assert provider.complete(token).principal.key == (ISSUER, "user-1")
    keys = provider._keys
    looked_up = keys.get

    def get_then_retire(kid: str, accepted: Any = None) -> Any:
        # The lookup finds k1 fresh; then, before the token is checked, another lookup's
        # unknown kid fetches the set again, k1 rotated out of it.
        key = looked_up(kid, accepted)
        issuer.add("k2")
        issuer.published.remove("k1")
        assert looked_up("k2") is not None
        return key

    keys.get = get_then_retire  # type: ignore[method-assign]
    assert refused(provider, token) == "unknown_kid"


def test_the_algorithm_must_be_on_the_allow_list(issuer: Issuer, clock: Clock) -> None:
    issuer.add("ec1", kind="ec")
    token = issuer.sign(claims(), kid="ec1", alg="ES256")
    assert refused(adapter(issuer, clock), token) == "algorithm_not_allowed"
    # Firebase's ID tokens are RS256 only; a generic issuer may allow ES256.
    with pytest.raises(ConfigError):
        firebase(PROJECT, algorithms=("RS256", "ES256"))
    with pytest.raises(ConfigError):
        firebase(PROJECT, algorithms=("ES256",))
    generic = "https://issuer.example"
    allowed = TokenVerifyingProvider(
        TokenConfig(
            issuer=generic,
            audience=PROJECT,
            jwks_url=FIREBASE_JWKS_URL,
            algorithms=("RS256", "ES256"),
            second_factor_claim="firebase.sign_in_second_factor",
            second_factor_values=("totp",),
        ),
        fetch=issuer.fetch,
        clock=Clock(),
        monotonic=Clock(),
    )
    token = issuer.sign(claims(iss=generic), kid="ec1", alg="ES256")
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


def test_a_firebase_factor_allow_list_set_empty_allows_no_preset() -> None:
    settings = {
        "SORTYARD_AUTH_TOKEN_PRESET": "firebase",
        "SORTYARD_AUTH_FIREBASE_PROJECT": PROJECT,
        "SORTYARD_AUTH_TOKEN_TRUSTED_TENANTS": '[""]',
    }
    # Set but naming nothing: refused, never read as unset (both preset factors).
    for empty in ("", ",", " , ,"):
        with pytest.raises(ConfigError):
            config_from_settings({**settings, "SORTYARD_AUTH_TOKEN_SECOND_FACTOR_VALUES": empty})
    totp = config_from_settings({**settings, "SORTYARD_AUTH_TOKEN_SECOND_FACTOR_VALUES": "totp"})
    assert totp.second_factor_values == ("totp",)
    assert config_from_settings(settings).second_factor_values == FIREBASE_SECOND_FACTORS


def test_timing_settings_are_finite_seconds_within_bounds() -> None:
    for name in ("leeway_seconds", "jwks_max_age_seconds", "jwks_min_refetch_seconds"):
        bads: tuple[Any, ...] = (math.inf, -math.inf, math.nan, -1, 10**9, True, "60", None)
        for bad in bads:
            override: dict[str, Any] = {name: bad}
            with pytest.raises(ConfigError):
                firebase(PROJECT, **override)
    with pytest.raises(ConfigError):
        firebase(PROJECT, jwks_max_age_seconds=0)
    with pytest.raises(ConfigError):
        firebase(PROJECT, jwks_max_age_seconds=60, jwks_min_refetch_seconds=120)
    config = firebase(
        PROJECT, leeway_seconds=0, jwks_max_age_seconds=600, jwks_min_refetch_seconds=0
    )
    assert config.leeway_seconds == 0
    assert firebase(PROJECT, leeway_seconds=30.5).leeway_seconds == 30.5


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


def test_a_firebase_issuer_is_held_to_firebase_rules_however_configured() -> None:
    generic = {
        "SORTYARD_AUTH_TOKEN_ISSUER": ISSUER,
        "SORTYARD_AUTH_TOKEN_AUDIENCE": PROJECT,
        "SORTYARD_AUTH_TOKEN_JWKS_URL": FIREBASE_JWKS_URL,
        "SORTYARD_AUTH_TOKEN_ALGORITHMS": "RS256",
        "SORTYARD_AUTH_TOKEN_SECOND_FACTOR_CLAIM": "firebase.sign_in_second_factor",
        "SORTYARD_AUTH_TOKEN_SECOND_FACTOR_VALUES": "totp",
    }
    # Without the tenant claim, untrusted tenants would pass and tenants would merge.
    with pytest.raises(ConfigError):
        config_from_settings(generic)
    with pytest.raises(ConfigError):
        config_from_settings(
            {
                **generic,
                "SORTYARD_AUTH_TOKEN_TENANT_CLAIM": "firebase.tenant",
                "SORTYARD_AUTH_TOKEN_TRUSTED_TENANTS": '[""]',
            }
        )  # still no session-cookie refusal: use the preset
    cookie = f"https://session.firebase.google.com/{PROJECT}"
    with pytest.raises(ConfigError):
        config_from_settings({**generic, "SORTYARD_AUTH_TOKEN_ISSUER": cookie})
    with pytest.raises(ConfigError):
        firebase(PROJECT, issuer=cookie)
    with pytest.raises(ConfigError):
        firebase(PROJECT, tenant_claim=None, trusted_tenants=())
    with pytest.raises(ConfigError):
        firebase(PROJECT, refused_issuers={})
    with pytest.raises(ConfigError):
        firebase(PROJECT, audience="other")
    with pytest.raises(ConfigError):
        firebase(PROJECT, jwks_url="https://keys.example/jwks")


def test_firebase_s_second_factor_claim_cannot_be_replaced(issuer: Issuer, clock: Clock) -> None:
    # `firebase.sign_in_provider` says how the first factor was proved: never a second factor.
    with pytest.raises(ConfigError):
        firebase(
            PROJECT,
            second_factor_claim="firebase.sign_in_provider",
            second_factor_values=("password",),
        )
    with pytest.raises(ConfigError):
        firebase(PROJECT, second_factor_values=("password",))
    generic = {
        "SORTYARD_AUTH_TOKEN_ISSUER": f"https://securetoken.google.com/{PROJECT}",
        "SORTYARD_AUTH_TOKEN_AUDIENCE": PROJECT,
        "SORTYARD_AUTH_TOKEN_JWKS_URL": FIREBASE_JWKS_URL,
        "SORTYARD_AUTH_TOKEN_ALGORITHMS": "RS256",
        "SORTYARD_AUTH_TOKEN_SECOND_FACTOR_CLAIM": "firebase.sign_in_provider",
        "SORTYARD_AUTH_TOKEN_SECOND_FACTOR_VALUES": "password",
        "SORTYARD_AUTH_TOKEN_TENANT_CLAIM": "firebase.tenant",
        "SORTYARD_AUTH_TOKEN_TRUSTED_TENANTS": '[""]',
    }
    with pytest.raises(ConfigError):
        config_from_settings(generic)
    with pytest.raises(ConfigError):
        config_from_settings(
            {
                "SORTYARD_AUTH_TOKEN_PRESET": "firebase",
                "SORTYARD_AUTH_FIREBASE_PROJECT": PROJECT,
                "SORTYARD_AUTH_TOKEN_TRUSTED_TENANTS": '[""]',
                "SORTYARD_AUTH_TOKEN_SECOND_FACTOR_VALUES": "password",
            }
        )


def test_firebase_requires_a_string_audience_iat_and_auth_time(
    issuer: Issuer, clock: Clock
) -> None:
    provider = adapter(issuer, clock)
    assert refused(provider, issuer.sign(claims(aud=[PROJECT]))) == "wrong_audience"
    assert refused(provider, issuer.sign(claims(iat=None))) == "missing_claim"
    assert refused(provider, issuer.sign(claims(auth_time=None))) == "missing_claim"


def test_firebase_s_auth_time_is_checked_whatever_the_factor_time_claim(
    issuer: Issuer, clock: Clock
) -> None:
    # The factor's time is Firebase's auth_time and nothing else.
    with pytest.raises(ConfigError):
        firebase(PROJECT, second_factor_at_claim="iat")
    with pytest.raises(ConfigError):
        firebase(PROJECT, second_factor_at_claim=None)
    provider = adapter(issuer, clock)
    assert refused(provider, issuer.sign(claims(auth_time=NOW + 3600))) == "not_yet_valid"
    assert refused(provider, issuer.sign(claims(auth_time="soon"))) == "malformed"


def test_a_key_set_fetch_is_all_or_nothing(issuer: Issuer, clock: Clock) -> None:
    # A huge max-age is no error (taken as 2**31 s, then capped by the configured hour), and
    # headers that cannot be read leave neither keys nor a reset time behind.
    headers: dict[str, Any] = {"Cache-Control": "max-age=" + "9" * 400}

    def fetch(url: str) -> Fetched:
        return Fetched(issuer.fetch(url), headers)

    provider = TokenVerifyingProvider(firebase(PROJECT), fetch=fetch, clock=clock, monotonic=clock)

    def fresh(kid: str = "k1") -> str:
        return issuer.sign(
            claims(iat=clock.now - 60, exp=clock.now + 3000, auth_time=clock.now - 120), kid=kid
        )

    assert provider.complete(fresh()).principal.subject == "user-1"
    clock.now += 3599
    assert provider.complete(fresh()).principal.subject == "user-1"
    assert issuer.fetches == 1
    clock.now += 1
    issuer.add("k2")
    issuer.published = ["k2"]
    headers = {"Cache-Control": object()}  # unreadable: its age unknown, not used at all
    assert refused(provider, fresh("k2")) == "unknown_kid"
    assert issuer.fetches == 2
    assert refused(provider, fresh("k2")) == "unknown_kid"
    assert refused(provider, fresh()) == "unknown_kid"


def test_keys_that_may_not_be_cached_serve_only_the_lookup_that_fetched_them(
    issuer: Issuer, clock: Clock
) -> None:
    def fetch(url: str) -> Fetched:
        return Fetched(issuer.fetch(url), {"Cache-Control": "no-store"})

    provider = TokenVerifyingProvider(firebase(PROJECT), fetch=fetch, clock=clock, monotonic=clock)
    token = issuer.sign(claims())
    assert provider.complete(token).principal.subject == "user-1"
    assert issuer.fetches == 1
    # A second lookup at the same clock reading does not reuse them: it fetches its own.
    assert provider.complete(token).principal.subject == "user-1"
    assert issuer.fetches == 2


def test_a_redirect_s_freshness_bounds_the_keys_reached_through_it(
    issuer: Issuer, clock: Clock
) -> None:
    final = {"Cache-Control": "max-age=3600"}
    hops: list[tuple[int, dict[str, str]]] = []

    def fetch(url: str) -> Fetched:
        return Fetched(issuer.fetch(url), dict(final), tuple(hops))

    provider = TokenVerifyingProvider(firebase(PROJECT), fetch=fetch, clock=clock, monotonic=clock)

    def fresh() -> str:
        return issuer.sign(
            claims(iat=clock.now - 60, exp=clock.now + 3000, auth_time=clock.now - 120)
        )

    # A no-store redirect: its keys serve the lookup that fetched them, and are not kept.
    hops = [(301, {"Cache-Control": "no-store"})]
    assert provider.complete(fresh()).principal.subject == "user-1"
    assert provider.complete(fresh()).principal.subject == "user-1"
    assert issuer.fetches == 2
    # A temporary redirect naming no freshness of its own is followed anew each time.
    hops = [(302, {})]
    assert provider.complete(fresh()).principal.subject == "user-1"
    assert provider.complete(fresh()).principal.subject == "user-1"
    assert issuer.fetches == 4
    # A redirect fresh for a minute: the keys for a minute, not the final response's hour.
    hops = [(308, {}), (307, {"Cache-Control": "max-age=60"})]
    assert provider.complete(fresh()).principal.subject == "user-1"
    clock.now += 59
    assert provider.complete(fresh()).principal.subject == "user-1"
    assert issuer.fetches == 5
    clock.now += 1
    assert provider.complete(fresh()).principal.subject == "user-1"
    assert issuer.fetches == 6
    # A redirect stale when received, or unreadable: its keys serve no lookup at all.
    for stale in ({"Cache-Control": "max-age=60", "Age": "600"}, {"Age": "ten"}):
        hops = [(301, stale)]
        clock.now += 3600
        assert refused(provider, fresh()) == "unknown_kid"
    # A permanent redirect naming nothing: the final response's freshness, capped.
    hops = [(301, {})]
    clock.now += 3600
    assert provider.complete(fresh()).principal.subject == "user-1"
    fetches = issuer.fetches
    clock.now += 3000
    assert provider.complete(fresh()).principal.subject == "user-1"
    assert issuer.fetches == fetches


def test_malformed_tokens_are_refused_not_raised(issuer: Issuer, clock: Clock) -> None:
    provider = adapter(issuer, clock)
    deep = b64(b"[" * 100_000 + b"]" * 100_000)
    head = b64(json.dumps({"alg": "RS256", "kid": "k1"}).encode())
    assert refused(provider, f"{head}.{deep}.AAAA") == "malformed"
    assert refused(provider, f"{deep}.{head}.AAAA") == "malformed"
    nan = b64(b'{"exp": NaN}')
    assert refused(provider, f"{head}.{nan}.AAAA") == "malformed"
    for exp in (10**400, 1e300, -1e300):
        assert refused(provider, issuer.sign(claims(exp=exp))) == "malformed"
    assert refused(provider, issuer.sign(claims(auth_time=1e300))) == "malformed"
    # Nested past the JSON parser's depth, yet short enough to be read: still refused.
    shallow = b64(b"[" * 5_000 + b"]" * 5_000)
    assert len(f"{head}.{shallow}.AAAA") <= signature.MAX_TOKEN_LENGTH
    assert refused(provider, f"{head}.{shallow}.AAAA") == "malformed"


def test_an_oversized_credential_is_refused_before_it_is_split_or_decoded(
    issuer: Issuer, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = adapter(issuer, clock)
    token = issuer.sign(claims())
    decoded: list[str] = []
    real = signature.b64url_decode

    def counting(text: str) -> bytes:
        decoded.append(text)
        return real(text)

    monkeypatch.setattr(signature, "b64url_decode", counting)
    head, body, sig = token.split(".")
    for big in (
        f"{head}.{body}{'A' * signature.MAX_TOKEN_LENGTH}.{sig}",
        "." * (signature.MAX_TOKEN_LENGTH + 1),
        "Bearer " + " " * (signature.MAX_TOKEN_LENGTH * 4) + token,
    ):
        assert refused(provider, big) == "malformed"
    assert decoded == []
    with pytest.raises(AuthRefused):
        signature.parse("A" * (signature.MAX_TOKEN_LENGTH + 1))
    assert decoded == []
    assert provider.complete(token).principal.subject == "user-1"


def test_the_signature_segment_is_strict_base64url(issuer: Issuer, clock: Clock) -> None:
    provider = adapter(issuer, clock)
    token = issuer.sign(claims())
    head, body, signature = token.split(".")
    # Characters a permissive decoder would discard; four keep the length's padding right.
    for bad in (signature + "!!!!", signature[:10] + "*~*~" + signature[10:], signature + "=="):
        assert refused(provider, f"{head}.{body}.{bad}") == "malformed"
    assert provider.complete(token).principal.subject == "user-1"


class Published(Issuer):
    """An issuer whose published JWKs can be altered."""

    def __init__(self, **extra: Any) -> None:
        self.extra = extra
        super().__init__()

    def jwk(self, kid: str) -> dict[str, Any]:
        return {key: value for key, value in {**super().jwk(kid), **self.extra}.items() if value}


def test_a_key_not_for_verifying_verifies_nothing(clock: Clock) -> None:
    encryption = Published(use=None, key_ops=["encrypt", "wrapKey"])
    provider = adapter(encryption, clock)
    assert refused(provider, encryption.sign(claims())) == "bad_signature"
    verifying = Published(use=None, key_ops=["verify"])
    assert adapter(verifying, clock).complete(verifying.sign(claims())).principal.subject


def test_an_rsa_key_under_2048_bits_verifies_nothing(issuer: Issuer, clock: Clock) -> None:
    issuer.keys["small"] = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    issuer.published.append("small")
    with pytest.raises(AuthRefused) as caught:
        adapter(issuer, clock).complete(issuer.sign(claims(), kid="small"))
    assert caught.value.code == "bad_signature"
    assert "2048" in caught.value.reason


def test_keys_are_not_trusted_past_their_age_when_refresh_fails(
    issuer: Issuer, clock: Clock
) -> None:
    down = False

    def fetch(url: str) -> bytes:
        if down:  # a key set that is not one: a maintenance page
            issuer.fetches += 1
            return b"<html>maintenance</html>"
        return issuer.fetch(url)

    provider = TokenVerifyingProvider(firebase(PROJECT), fetch=fetch, clock=clock, monotonic=clock)

    def fresh() -> dict[str, Any]:
        return claims(iat=clock.now - 60, exp=clock.now + 3000, auth_time=clock.now - 120)

    assert provider.complete(issuer.sign(fresh())).principal.subject == "user-1"
    down = True
    for _ in range(5):
        clock.now += 3600
        assert refused(provider, issuer.sign(fresh())) == "unknown_kid"
    # Failed fetches are throttled too.
    fetches = issuer.fetches
    refused(provider, issuer.sign(fresh()))
    assert issuer.fetches == fetches
    down = False
    clock.now += 60
    assert provider.complete(issuer.sign(fresh())).principal.subject == "user-1"


def test_the_key_set_is_not_fetched_over_a_redirect_away_from_https(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import urllib.error
    import urllib.request
    from http.client import HTTPMessage

    from sortyard.auth import token as module

    # urllib follows no redirect: it would copy the request's headers, Proxy-Authorization
    # included, to the next host, and read the redirect's whole body first.
    handler = module._NoRedirects()
    request = urllib.request.Request(FIREBASE_JWKS_URL)
    request.add_header("Proxy-authorization", "Basic c2VjcmV0")
    headers = HTTPMessage()
    assert (
        handler.redirect_request(
            request, io.BytesIO(), 302, "Found", headers, "https://keys.example/jwks"
        )
        is None
    )

    class Body(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            raise AssertionError("a redirect's body is never read")

    class Response(io.BytesIO):
        def __init__(self, body: bytes) -> None:
            super().__init__(body)
            self.headers = HTTPMessage()
            self.headers["Cache-Control"] = "max-age=60"

    class Opener:
        def __init__(self, hops: list[str], body: bytes = b'{"keys": []}') -> None:
            self.hops, self.body = hops, body
            self.seen: list[tuple[str, dict[str, str]]] = []

        def open(self, request: urllib.request.Request, timeout: float) -> Response:
            self.seen.append((request.full_url, dict(request.header_items())))
            if self.hops:
                found = HTTPMessage()
                found["Location"] = self.hops.pop(0)
                raise urllib.error.HTTPError(request.full_url, 302, "Found", found, Body())
            return Response(self.body)

    # Each hop a request of its own, carrying none of the last one's headers.
    opener = Opener(["https://cdn.example/jwks", "/keys"])
    monkeypatch.setattr(module, "_OPENER", opener)
    fetched = module._fetch("https://keys.example/jwks")
    assert fetched.body == b'{"keys": []}' and fetched.headers == {"Cache-Control": "max-age=60"}
    # Each redirect's cache headers kept with its status: they bound the keys' freshness.
    assert fetched.redirects == ((302, {}), (302, {}))
    assert [url for url, _ in opener.seen] == [
        "https://keys.example/jwks",
        "https://cdn.example/jwks",
        "https://cdn.example/keys",
    ]
    assert all(set(sent) == {"User-agent"} for _, sent in opener.seen)
    # Away from https, or past the redirect limit: refused.
    monkeypatch.setattr(module, "_OPENER", Opener(["http://keys.example/jwks"]))
    with pytest.raises(ValueError):
        module._fetch("https://keys.example/jwks")
    monkeypatch.setattr(module, "_OPENER", Opener(["https://keys.example/jwks"] * 10))
    with pytest.raises(ValueError):
        module._fetch("https://keys.example/jwks")
    with pytest.raises(ValueError):
        module._fetch("http://keys.example/jwks")
    # A body past the limit is refused, never read whole.
    monkeypatch.setattr(module, "_OPENER", Opener([], b"x" * (module._MAX_BODY + 1)))
    with pytest.raises(ValueError):
        module._fetch("https://keys.example/jwks")


def test_the_key_set_is_never_fetched_through_a_proxy_urllib_reaches_in_the_clear() -> None:
    import urllib.error
    import urllib.request

    from sortyard.auth import token as module

    # urllib reaches a proxy without TLS whatever its scheme: an https:// proxy, which the
    # deployer configured for TLS, would see its credentials and CONNECT in the clear.
    for proxy in ("https://user:secret@proxy.example:443", "socks5://proxy.example:1080"):
        handler = module._PlainProxies({"https": proxy})
        request = urllib.request.Request(FIREBASE_JWKS_URL)
        with pytest.raises(urllib.error.URLError):
            handler.proxy_open(request, proxy, "https")
        assert not request.has_header("Proxy-authorization")
    # An http:// proxy (or one named without a scheme) is used as urllib uses it.
    for proxy in ("http://proxy.example:3128", "proxy.example:3128"):
        handler = module._PlainProxies({"https": proxy})
        request = urllib.request.Request(FIREBASE_JWKS_URL)
        assert handler.proxy_open(request, proxy, "https") is None
        assert request.host == "proxy.example:3128"


def test_a_wall_clock_set_back_does_not_keep_a_retired_key(issuer: Issuer, clock: Clock) -> None:
    # The default: the key set's age is on a monotonic clock, not the token clock.
    wall = Clock()
    ticks = Clock()
    provider = TokenVerifyingProvider(
        firebase(PROJECT), fetch=issuer.fetch, clock=wall, monotonic=ticks
    )

    def fresh() -> dict[str, Any]:
        return claims(iat=wall.now - 60, exp=wall.now + 3000, auth_time=wall.now - 120)

    assert provider.complete(issuer.sign(fresh())).principal.subject == "user-1"
    issuer.add("k2")
    issuer.published = ["k2"]
    # An hour passes while the wall clock is set back a day: the set is still an hour old.
    ticks.now += 3600
    wall.now -= 86400
    assert refused(provider, issuer.sign(fresh())) == "unknown_kid"
    assert provider.complete(issuer.sign(fresh(), kid="k2")).principal.subject == "user-1"


def test_a_key_set_clock_that_goes_back_drops_the_keys(issuer: Issuer, clock: Clock) -> None:
    provider = adapter(issuer, clock)

    def fresh() -> dict[str, Any]:
        return claims(iat=clock.now - 60, exp=clock.now + 3000, auth_time=clock.now - 120)

    assert provider.complete(issuer.sign(fresh())).principal.subject == "user-1"
    issuer.add("k2")
    issuer.published = ["k2"]
    clock.now -= 7200
    assert refused(provider, issuer.sign(fresh())) == "unknown_kid"
    assert issuer.fetches == 2


def test_an_issuer_cannot_name_another_issuer_s_tenant() -> None:
    # A tenant-qualified principal's issuer is `<issuer>#<tenant>`: an issuer with a `#` in it
    # would give its own principals that issuer, so it is refused, however configured.
    generic = {
        "SORTYARD_AUTH_TOKEN_ISSUER": "https://issuer.example#tenant-a",
        "SORTYARD_AUTH_TOKEN_AUDIENCE": "sortyard",
        "SORTYARD_AUTH_TOKEN_JWKS_URL": "https://issuer.example/jwks",
        "SORTYARD_AUTH_TOKEN_ALGORITHMS": "RS256",
        "SORTYARD_AUTH_TOKEN_SECOND_FACTOR_CLAIM": "mfa_method",
        "SORTYARD_AUTH_TOKEN_SECOND_FACTOR_VALUES": "otp",
    }
    with pytest.raises(ConfigError, match="#"):
        config_from_settings(generic)
    with pytest.raises(ConfigError):
        TokenConfig(
            issuer=f"{ISSUER}#tenant-a",
            audience=PROJECT,
            jwks_url="https://issuer.example/jwks",
            algorithms=("RS256",),
            second_factor_claim="mfa_method",
            second_factor_values=("otp",),
        )
    with pytest.raises(ConfigError):
        firebase(f"{PROJECT}#tenant-a")


def test_a_trust_list_given_as_one_string_is_refused() -> None:
    # A bare string would be matched by substring: `"" in "tenant-a"` would trust the project
    # pool, `"a" in "tenant-a"` a tenant never named. Each list is names, matched whole.
    base: dict[str, Any] = {
        "issuer": "https://issuer.example",
        "audience": "sortyard",
        "jwks_url": "https://issuer.example/jwks",
        "algorithms": ("RS256",),
        "second_factor_claim": "mfa_method",
        "second_factor_values": ("otp",),
    }
    for name, value in (
        ("trusted_tenants", "tenant-a"),
        ("trusted_audiences", "partner-app"),
        ("algorithms", "RS256"),
        ("second_factor_values", "otp,hwk"),
        ("trusted_tenants", b"tenant-a"),
        ("trusted_tenants", {"tenant-a": 1}),
        ("trusted_audiences", ("partner-app", 1)),
    ):
        extra = {"tenant_claim": "tid"} if name == "trusted_tenants" else {}
        with pytest.raises(ConfigError, match=name):
            TokenConfig(**{**base, **extra, name: value})
    with pytest.raises(ConfigError, match="refused_issuers"):
        TokenConfig(**base, refused_issuers="https://issuer.example")  # type: ignore[arg-type]
    # A list is taken, and kept as a tuple of its names.
    config = TokenConfig(**{**base, "tenant_claim": "tid", "trusted_tenants": ["tenant-a"]})
    assert config.trusted_tenants == ("tenant-a",)


def test_a_tenant_named_by_part_of_a_trusted_one_is_refused(issuer: Issuer, clock: Clock) -> None:
    provider = adapter(issuer, clock, tenants=("tenant-a",))
    for tenant in ("tenant", "a", "-"):
        token = issuer.sign(claims(firebase={"sign_in_second_factor": "phone", "tenant": tenant}))
        assert refused(provider, token) == "untrusted_tenant"


def test_the_key_set_response_s_cache_lifetime_is_honoured(issuer: Issuer, clock: Clock) -> None:
    headers: dict[str, str] = {"Cache-Control": "public, max-age=600, must-revalidate"}

    def fetch(url: str) -> Fetched:
        return Fetched(issuer.fetch(url), dict(headers))

    provider = TokenVerifyingProvider(firebase(PROJECT), fetch=fetch, clock=clock, monotonic=clock)

    def fresh(kid: str = "k1") -> str:
        return issuer.sign(
            claims(iat=clock.now - 60, exp=clock.now + 3000, auth_time=clock.now - 120), kid=kid
        )

    assert provider.complete(fresh()).principal.subject == "user-1"
    issuer.add("k2")
    issuer.published = ["k2"]
    # Ten minutes is all the issuer allowed, under the configured hour: k1 is retired then.
    clock.now += 600
    assert refused(provider, fresh()) == "unknown_kid"
    assert issuer.fetches == 2
    # An issuer that says not to cache: the keys serve the verification they were fetched for,
    # and none after: each verification fetches its own.
    headers = {"Cache-Control": "no-cache"}
    clock.now += 600
    assert provider.complete(fresh("k2")).principal.subject == "user-1"
    clock.now += 1
    assert provider.complete(fresh("k2")).principal.subject == "user-1"
    assert issuer.fetches == 4


def test_cache_headers_only_ever_shorten_the_lifetime() -> None:
    assert response_lifetime({}) is None
    assert response_lifetime({"cache-control": "public, max-age=600"}) == 600
    assert response_lifetime({"Cache-Control": "max-age=600", "Age": "100"}) == 500
    assert response_lifetime({"Cache-Control": "max-age=60", "Age": "100"}) == EXPIRED
    assert response_lifetime({"Cache-Control": "no-store"}) == 0
    assert response_lifetime({"Cache-Control": "max-age=600, no-cache"}) == 0
    assert response_lifetime({"Cache-Control": "max-age=ten"}) == EXPIRED
    assert response_lifetime({"Cache-Control": "max-age=-1"}) == EXPIRED
    assert response_lifetime({"Cache-Control": "max-age=0"}) == 0
    date = "Wed, 01 Jan 2031 00:00:00 GMT"
    assert response_lifetime({"Date": date, "Expires": "Wed, 01 Jan 2031 00:05:00 GMT"}) == 300
    assert response_lifetime({"Expires": "Wed, 01 Jan 2031 00:05:00 GMT"}) == EXPIRED  # no Date
    assert response_lifetime({"Date": date, "Expires": "0"}) == EXPIRED
    assert response_lifetime({"Date": date, "Expires": date}) == 0
    # A cap: the lifetime when the headers name none, and the most any may have.
    assert response_lifetime({}, cap=3600) == 3600
    assert response_lifetime({"Cache-Control": "max-age=999999"}, cap=3600) == 3600
    assert response_lifetime({"Cache-Control": "max-age=600"}, cap=3600) == 600
    # The configured lifetime caps a longer one (checked in KeySet: min of the two).
    assert response_lifetime({"Cache-Control": "max-age=999999"}) == 999999
    assert response_lifetime({"Cache-Control": "max-age=" + "9" * 400}) == 2**31
    assert response_lifetime({"Cache-Control": "max-age=999999", "Age": "9" * 400}) == EXPIRED
    # A directive given twice with different values is unreadable: expired.
    assert response_lifetime({"Cache-Control": "max-age=999999, max-age=60"}) == EXPIRED
    assert response_lifetime({"Cache-Control": "max-age=60, max-age=60"}) == 60


def test_a_response_s_age_counts_the_time_since_its_date_and_an_unreadable_age_expires_it() -> None:
    date = "Wed, 01 Jan 2031 00:00:00 GMT"
    at = email.utils.parsedate_to_datetime(date).timestamp()
    # Received six minutes after its Date, with no Age: six minutes of ten are gone.
    assert response_lifetime({"Cache-Control": "max-age=600", "Date": date}, at + 360) == 240
    assert response_lifetime({"Cache-Control": "max-age=600", "Date": date}, at + 900) == EXPIRED
    assert response_lifetime({"Cache-Control": "max-age=600", "Date": date}, at + 600) == EXPIRED
    assert (
        response_lifetime({"Date": date, "Expires": "Wed, 01 Jan 2031 00:10:00 GMT"}, at + 360)
        == 240
    )
    # The larger of the two ages: Age plus the request's delay, or the time since Date.
    headers = {"Cache-Control": "max-age=600", "Date": date, "Age": "100"}
    assert response_lifetime(headers, at + 60) == 500
    assert response_lifetime(headers, at + 60, delay=50) == 450
    assert response_lifetime(headers, at + 300, delay=50) == 300
    # A clock behind the Date does not make the response younger than its Age.
    assert response_lifetime(headers, at - 3600) == 500
    # An Age or Date that cannot be read, or Ages that disagree: the response is not used.
    assert response_lifetime({"Cache-Control": "max-age=600", "Age": "ten"}) == EXPIRED
    assert response_lifetime({"Cache-Control": "max-age=600", "Age": "-1"}) == EXPIRED
    assert response_lifetime({"Cache-Control": "max-age=600", "Age": "100, 0"}) == EXPIRED
    assert response_lifetime({"Cache-Control": "max-age=600", "Age": "100, 100"}) == 500
    assert response_lifetime({"Cache-Control": "max-age=600", "Date": "yesterday"}) == EXPIRED
    # Not told when it was received: now, so its Date still ages it (never Age alone).
    past = email.utils.formatdate(time.time() - 360, usegmt=True)
    assert response_lifetime({"Cache-Control": "max-age=300", "Date": past}) == EXPIRED
    remaining = response_lifetime({"Cache-Control": "max-age=600", "Date": past})
    assert remaining is not None and 230 <= remaining <= 240


def test_dates_given_twice_or_padded_are_read_strictly(monkeypatch: pytest.MonkeyPatch) -> None:
    from http.client import HTTPMessage

    from sortyard.auth import token as module

    date = "Wed, 01 Jan 2031 00:00:00 GMT"
    later = "Wed, 01 Jan 2031 00:10:00 GMT"
    at = email.utils.parsedate_to_datetime(date).timestamp()
    # Two Dates joined, the first padded: no first-date reading makes the response younger.
    for joined in (f"{date} , {later}", f"{date}\t, {later}", f"{date}, {later}"):
        assert response_lifetime({"Cache-Control": "max-age=600", "Date": joined}, at) == EXPIRED
        assert response_lifetime({"Date": date, "Expires": joined}, at) == EXPIRED
        assert response_lifetime({"Date": joined, "Expires": later}, at) == EXPIRED
    # Anything around a date, or a date out of HTTP's three formats, is no date.
    for odd in (f"{date} x", "Wed, 01 Jan 2031 00:00:00 +0000", "Wed, 32 Jan 2031 00:00:00 GMT"):
        assert response_lifetime({"Cache-Control": "max-age=600", "Date": odd}, at) == EXPIRED
    # The obsolete formats are still dates (RFC 9110 §5.6.7).
    for same in ("Wednesday, 01-Jan-31 00:00:00 GMT", "Wed Jan  1 00:00:00 2031", f" {date} "):
        assert response_lifetime({"Cache-Control": "max-age=600", "Date": same}, at + 60) == 540

    # The fetch keeps a repeated date as one when the copies agree, never merges differing ones.
    class Response:
        def __init__(self, fields: list[tuple[str, str]]) -> None:
            self.headers = HTTPMessage()
            for name, value in fields:
                self.headers[name] = value

        def read(self, size: int) -> bytes:
            return b"{}"

        def __enter__(self) -> Response:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

    class Opener:
        def __init__(self) -> None:
            self.fields: list[tuple[str, str]] = []

        def open(self, request: Any, timeout: float) -> Response:
            return Response(self.fields)

    opener = Opener()
    monkeypatch.setattr(module, "_OPENER", opener)
    opener.fields = [("Date", f"{date} "), ("Date", date), ("Cache-Control", "max-age=600")]
    fetched = module._fetch("https://keys.example/jwks")
    assert fetched.headers["Date"] == date
    assert response_lifetime(fetched.headers, at + 60) == 540
    opener.fields = [("Date", f"{date} "), ("Date", later), ("Cache-Control", "max-age=600")]
    fetched = module._fetch("https://keys.example/jwks")
    assert response_lifetime(fetched.headers, at + 60) == EXPIRED
    opener.fields = [("Date", date), ("Expires", f"{later} "), ("Expires", date)]
    assert response_lifetime(module._fetch("https://keys.example/jwks").headers, at) == EXPIRED


def test_a_key_set_stale_when_received_serves_not_even_the_lookup_that_fetched_it(
    issuer: Issuer, clock: Clock
) -> None:
    headers = {"Cache-Control": "max-age=60", "Age": "600"}

    def fetch(url: str) -> Fetched:
        return Fetched(issuer.fetch(url), dict(headers))

    provider = TokenVerifyingProvider(firebase(PROJECT), fetch=fetch, clock=clock, monotonic=clock)
    token = issuer.sign(claims())
    assert refused(provider, token) == "unknown_kid"
    assert issuer.fetches == 1
    # Unreadable ages are no better.
    for unreadable in (
        {"Cache-Control": "max-age=600", "Age": "ten"},
        {"Cache-Control": "max-age=600", "Age": "100, 0"},
    ):
        headers = unreadable
        clock.now += 31
        assert refused(provider, token) == "unknown_kid"
    # A fresh response that says not to cache serves the lookup that fetched it.
    headers = {"Cache-Control": "no-cache"}
    clock.now += 31
    assert provider.complete(token).principal.subject == "user-1"
    assert issuer.fetches == 4


def test_the_key_set_is_aged_by_its_response_s_date(issuer: Issuer, clock: Clock) -> None:
    received = clock.now

    def fetch(url: str) -> Fetched:
        date = email.utils.formatdate(received - 360, usegmt=True)
        return Fetched(issuer.fetch(url), {"Cache-Control": "max-age=600", "Date": date})

    provider = TokenVerifyingProvider(firebase(PROJECT), fetch=fetch, clock=clock, monotonic=clock)

    def fresh(kid: str = "k1") -> str:
        return issuer.sign(
            claims(iat=clock.now - 60, exp=clock.now + 3000, auth_time=clock.now - 120), kid=kid
        )

    assert provider.complete(fresh()).principal.subject == "user-1"
    issuer.add("k2")
    issuer.published = ["k2"]
    # Six minutes old when received: four minutes on, k1 is retired.
    clock.now += 240
    received = clock.now
    assert refused(provider, fresh()) == "unknown_kid"
    assert issuer.fetches == 2


def test_a_response_stale_on_arrival_is_expired_whatever_else_it_says() -> None:
    date = "Wed, 01 Jan 2031 00:00:00 GMT"
    at = email.utils.parsedate_to_datetime(date).timestamp()
    # Not to be cached, and also stale when received: expired, not a zero lifetime.
    for directive in ("no-cache", "no-store"):
        assert response_lifetime({"Cache-Control": f"{directive}, max-age=60", "Age": "600"}) == (
            EXPIRED
        )
        assert response_lifetime({"Cache-Control": f"{directive}, max-age=600", "Age": "60"}) == 0
        assert response_lifetime({"Cache-Control": directive, "Age": "ten"}) == EXPIRED
        assert response_lifetime({"Cache-Control": directive, "Age": "1, 2"}) == EXPIRED
        assert response_lifetime({"Cache-Control": directive, "Date": "yesterday"}) == EXPIRED
        assert response_lifetime({"Cache-Control": directive, "Age": "600"}, cap=60) == EXPIRED
        assert response_lifetime({"Cache-Control": directive, "Age": "6"}, cap=60) == 0
    # A zero freshness lifetime is usable once only when made for this very request.
    assert response_lifetime({"Cache-Control": "max-age=0", "Age": "600"}) == EXPIRED
    assert response_lifetime({"Cache-Control": "max-age=0", "Date": date}, at + 360) == EXPIRED
    assert response_lifetime({"Cache-Control": "max-age=0", "Date": date}, at + 0.5) == 0
    assert response_lifetime({"Cache-Control": "max-age=0", "Date": date}, at + 3, 2.5) == 0


def test_a_key_set_without_cache_headers_is_aged_too() -> None:
    date = "Wed, 01 Jan 2031 00:00:00 GMT"
    at = email.utils.parsedate_to_datetime(date).timestamp()
    # The configured lifetime is the freshness; the response's age is taken from it.
    assert response_lifetime({"Date": date}, at + 360, cap=3600) == 3240
    assert response_lifetime({"Age": "600"}, cap=3600) == 3000
    assert response_lifetime({"Age": "600"}, delay=5, cap=3600) == 2995
    assert response_lifetime({"Age": "3600"}, cap=3600) == EXPIRED
    assert response_lifetime({"Age": "ten"}, cap=3600) == EXPIRED
    assert response_lifetime({"Age": "100, 0"}, cap=3600) == EXPIRED


def test_unknown_kids_cannot_spend_a_valid_lookup_s_fetch(issuer: Issuer, clock: Clock) -> None:
    issuer.add("forged")
    issuer.published.remove("forged")  # a key the issuer never published
    for cache_control in ("no-store", "no-cache", "max-age=60"):
        issuer.fetches = 0

        def fetch(url: str, cache_control: str = cache_control) -> Fetched:
            return Fetched(issuer.fetch(url), {"Cache-Control": cache_control})

        provider = TokenVerifyingProvider(
            firebase(PROJECT), fetch=fetch, clock=clock, monotonic=clock
        )

        def fresh(kid: str = "k1") -> str:
            return issuer.sign(
                claims(iat=clock.now - 60, exp=clock.now + 3000, auth_time=clock.now - 120),
                kid=kid,
            )

        assert provider.complete(fresh()).principal.subject == "user-1"
        clock.now += 61
        # Unauthenticated tokens naming kids the set does not: one fetch in the interval.
        assert refused(provider, fresh("forged")) == "unknown_kid"
        fetches = issuer.fetches
        for _ in range(5):
            assert refused(provider, fresh("forged")) == "unknown_kid"
        assert issuer.fetches == fetches
        # A valid token right after is verified all the same.
        assert provider.complete(fresh()).principal.subject == "user-1"
        assert provider.complete(fresh()).principal.subject == "user-1"
        clock.now += 61


def test_a_rotated_kid_is_fetched_once_per_interval_while_the_set_is_fresh(
    issuer: Issuer, clock: Clock
) -> None:
    issuer.add("nope")
    issuer.published.remove("nope")
    provider = adapter(issuer, clock)
    assert provider.complete(issuer.sign(claims())).principal.subject == "user-1"
    assert refused(provider, issuer.sign(claims(), kid="nope")) == "unknown_kid"
    assert issuer.fetches == 2
    issuer.add("k2")
    # The unknown kid's budget is spent; k2 waits for the next interval, k1 is unaffected.
    assert refused(provider, issuer.sign(claims(), kid="k2")) == "unknown_kid"
    assert provider.complete(issuer.sign(claims())).principal.subject == "user-1"
    clock.now += 30
    assert provider.complete(issuer.sign(claims(), kid="k2")).principal.subject == "user-1"
    assert issuer.fetches == 3


class GatedFetch:
    """Serves the issuer's set with `cache_control`; while `gated`, each fetch waits to be let
    through, and how many are in flight at once is recorded."""

    def __init__(self, issuer: Issuer, cache_control: str) -> None:
        self.issuer, self.cache_control, self.gated = issuer, cache_control, True
        self.started = threading.Semaphore(0)
        self.release = threading.Semaphore(0)
        self.in_flight = self.most_in_flight = 0
        self._count = threading.Lock()

    def __call__(self, url: str) -> Fetched:
        with self._count:
            self.in_flight += 1
            self.most_in_flight = max(self.most_in_flight, self.in_flight)
        try:
            if self.gated:
                self.started.release()
                assert self.release.acquire(timeout=10)
            return Fetched(self.issuer.fetch(url), {"Cache-Control": self.cache_control})
        finally:
            with self._count:
                self.in_flight -= 1


def waiting(keys: Any, count: int) -> None:
    """Return once `count` lookups wait on the key set's fetch in flight (a sleep would not
    do: a loaded runner may start the threads later than any fixed pause)."""
    deadline = time.monotonic() + 10
    while len(keys._done_cv._waiters) < count:
        assert time.monotonic() < deadline, "the lookups never waited on the fetch"
        time.sleep(0.01)


def forge(token: str) -> str:
    head, body, _ = token.split(".")
    return f"{head}.{body}.{b64(bytes(256))}"


def test_unverified_lookups_share_one_fetch_at_a_time_never_holding_the_cache(
    issuer: Issuer, clock: Clock
) -> None:
    gate = GatedFetch(issuer, "no-store")
    provider = TokenVerifyingProvider(firebase(PROJECT), fetch=gate, clock=clock, monotonic=clock)
    token = issuer.sign(claims())
    results: dict[str, list[str]] = {"accepted": [], "refused": []}

    def verify(presented: str) -> None:
        try:
            provider.complete(presented)
            results["accepted"].append(presented)
        except AuthRefused as refusal:
            results["refused"].append(refusal.code)

    first = threading.Thread(target=verify, args=(token,))
    first.start()
    assert gate.started.acquire(timeout=10)  # fetch 1 in flight, for `first`
    # Forged tokens naming the set's own kid, and one valid token, arrive meanwhile.
    later = [threading.Thread(target=verify, args=(forge(token),)) for _ in range(20)]
    later.append(threading.Thread(target=verify, args=(token,)))
    for thread in later:
        thread.start()
    waiting(provider._keys, len(later))
    assert issuer.fetches == 0 and gate.in_flight == 1
    gate.release.release()  # fetch 1 ends; the lookups that came later share fetch 2
    assert gate.started.acquire(timeout=10)
    gate.release.release()
    for thread in [first, *later]:
        thread.join(timeout=10)
    assert issuer.fetches == 2 and gate.most_in_flight == 1
    assert len(results["accepted"]) == 2
    # Admitted again once fetch 1 named the kid: a forged token is held to the unknown kids'
    # budget then (refused at once), or is served by fetch 2 if it waited for it.
    assert len(results["refused"]) == 20
    assert set(results["refused"]) <= {"bad_signature", "unknown_kid"}
    # Fetched before it arrived, neither fetch serves a lookup that comes after: it fetches.
    gate.gated = False
    assert provider.complete(token).principal.subject == "user-1"
    assert issuer.fetches == 3


def test_a_fresh_key_is_served_while_a_fetch_is_in_flight(issuer: Issuer, clock: Clock) -> None:
    gate = GatedFetch(issuer, "max-age=600")
    gate.gated = False
    provider = TokenVerifyingProvider(firebase(PROJECT), fetch=gate, clock=clock, monotonic=clock)
    token = issuer.sign(claims())
    assert provider.complete(token).principal.subject == "user-1"
    issuer.add("k2")
    gate.gated = True
    rotated = threading.Thread(target=provider.complete, args=(issuer.sign(claims(), kid="k2"),))
    rotated.start()
    assert gate.started.acquire(timeout=10)  # k2's fetch is in flight
    started = time.monotonic()
    assert provider.complete(token).principal.subject == "user-1"
    assert time.monotonic() - started < 5
    gate.release.release()
    rotated.join(timeout=10)
    assert issuer.fetches == 2


class Scripted(Clock):
    """A clock that reads `script`'s values in turn, then the last of them from then on."""

    def __init__(self) -> None:
        super().__init__()
        self.script: list[float] = []

    def __call__(self) -> float:
        if self.script:
            self.now = self.script.pop(0)
        return self.now


def test_a_fetch_s_keys_serve_no_lookup_that_resumes_past_their_lifetime(
    issuer: Issuer,
) -> None:
    clock = Scripted()

    def fetch(url: str) -> Fetched:
        # Received at once (wall, then delay 0); the lookup resumes two minutes on.
        clock.script = [clock.now, clock.now, clock.now + 120]
        return Fetched(issuer.fetch(url), {"Cache-Control": "max-age=60"})

    provider = TokenVerifyingProvider(firebase(PROJECT), fetch=fetch, clock=clock, monotonic=clock)
    assert refused(provider, issuer.sign(claims())) == "unknown_kid"
    assert issuer.fetches == 1
    # A lookup that resumes in time is served.
    clock.now = NOW

    def prompt(url: str) -> Fetched:
        clock.script = [clock.now, clock.now, clock.now + 30]
        return Fetched(issuer.fetch(url), {"Cache-Control": "max-age=60"})

    provider = TokenVerifyingProvider(firebase(PROJECT), fetch=prompt, clock=clock, monotonic=clock)
    assert provider.complete(issuer.sign(claims())).principal.subject == "user-1"


def test_an_empty_key_set_leaves_unknown_kids_on_their_budget(issuer: Issuer, clock: Clock) -> None:
    published = list(issuer.published)
    issuer.published.clear()

    def fetch(url: str) -> Fetched:
        return Fetched(issuer.fetch(url), {"Cache-Control": "max-age=600"})

    provider = TokenVerifyingProvider(firebase(PROJECT), fetch=fetch, clock=clock, monotonic=clock)
    token = issuer.sign(claims())
    assert refused(provider, token) == "unknown_kid"  # the first fetch: an empty set
    assert issuer.fetches == 1
    for _ in range(5):
        assert refused(provider, forge(token)) == "unknown_kid"
    assert issuer.fetches == 2  # one fetch for kids the set does not name, per interval
    issuer.published.extend(published)
    clock.now += 30
    assert provider.complete(token).principal.subject == "user-1"
    assert issuer.fetches == 3


def test_a_stored_response_of_no_freshness_is_stale_and_one_not_to_cache_keeps_its_own() -> None:
    # max-age=0 from a cache (an Age above 0) was stale on arrival: not used even once.
    assert response_lifetime({"Cache-Control": "max-age=0", "Age": "1"}) == EXPIRED
    assert response_freshness({"Cache-Control": "max-age=0", "Age": "1"}) == (EXPIRED, False)
    assert response_freshness({"Cache-Control": "max-age=0"}) == (0, False)
    # Not to be cached, but fresh for so long: that bound is kept, not collapsed to 0.
    assert response_freshness({"Cache-Control": "no-cache, max-age=600", "Age": "60"}) == (
        540,
        False,
    )
    assert response_freshness({"Cache-Control": "no-store"}, cap=3600) == (3600, False)
    assert response_freshness({"Cache-Control": "max-age=600"}) == (600, True)


def resuming_after(issuer: Issuer, cache_control: str, delay: float) -> TokenVerifyingProvider:
    """A provider whose fetch is received at once and whose lookup resumes `delay` s later."""
    clock = Scripted()

    def fetch(url: str) -> Fetched:
        clock.script = [clock.now, clock.now, clock.now + delay]
        return Fetched(issuer.fetch(url), {"Cache-Control": cache_control})

    return TokenVerifyingProvider(firebase(PROJECT), fetch=fetch, clock=clock, monotonic=clock)


def test_keys_not_to_be_cached_serve_no_waiter_past_their_freshness(issuer: Issuer) -> None:
    for cache_control in ("no-cache, max-age=60", "no-store, max-age=60"):
        assert refused(resuming_after(issuer, cache_control, 120), issuer.sign(claims())) == (
            "unknown_kid"
        )
        provider = resuming_after(issuer, cache_control, 30)
        assert provider.complete(issuer.sign(claims())).principal.subject == "user-1"


def test_forged_tokens_naming_a_known_kid_do_not_fetch_freely(issuer: Issuer, clock: Clock) -> None:
    for cache_control in ("no-store", "no-cache"):
        issuer.fetches = 0

        def fetch(url: str, cache_control: str = cache_control) -> Fetched:
            return Fetched(issuer.fetch(url), {"Cache-Control": cache_control})

        provider = TokenVerifyingProvider(
            firebase(PROJECT), fetch=fetch, clock=clock, monotonic=clock
        )
        token = issuer.sign(claims())
        assert provider.complete(token).principal.subject == "user-1"
        assert issuer.fetches == 1
        # Signatures that do not verify under the key the set gave k1: one fetch per interval.
        for _ in range(10):
            assert refused(provider, forge(token)) in {"unknown_kid", "bad_signature"}
        assert issuer.fetches == 2
        # A token signed by that key still fetches its own, whatever the forgeries spent.
        assert provider.complete(token).principal.subject == "user-1"
        assert provider.complete(token).principal.subject == "user-1"
        assert issuer.fetches == 4
        # Even a key replaced under its kid is fetched, on the unknown kids' budget.
        issuer.add("k1")
        clock.now += 30
        assert provider.complete(issuer.sign(claims())).principal.subject == "user-1"
        assert issuer.fetches == 5
        clock.now += 30


def test_keys_of_no_freshness_serve_no_waiter_that_resumes_later(issuer: Issuer) -> None:
    for cache_control in ("max-age=0", "no-store, max-age=0", "no-cache, max-age=0"):
        assert refused(resuming_after(issuer, cache_control, 120), issuer.sign(claims())) == (
            "unknown_kid"
        )
        assert refused(resuming_after(issuer, cache_control, 2), issuer.sign(claims())) == (
            "unknown_kid"
        )
        provider = resuming_after(issuer, cache_control, 0)
        assert provider.complete(issuer.sign(claims())).principal.subject == "user-1"


def test_well_signed_tokens_refused_for_their_claims_do_not_fetch_freely(
    issuer: Issuer, clock: Clock
) -> None:
    rejected = {
        "expired": claims(exp=NOW - 600),
        "wrong_audience": claims(aud="another-project"),
        "wrong_issuer": claims(iss="https://securetoken.google.com/another-project"),
        "no_second_factor": claims(firebase={"sign_in_provider": "password"}),
    }
    for cache_control in ("no-store", "no-cache"):
        for reason, replayed in rejected.items():
            issuer.fetches = 0

            def fetch(url: str, cache_control: str = cache_control) -> Fetched:
                return Fetched(issuer.fetch(url), {"Cache-Control": cache_control})

            provider = TokenVerifyingProvider(
                firebase(PROJECT), fetch=fetch, clock=clock, monotonic=clock
            )
            token = issuer.sign(claims())
            assert provider.complete(token).principal.subject == "user-1"
            assert issuer.fetches == 1
            # One replayed token, signed by the key the set named: one fetch per interval.
            token = issuer.sign(replayed)
            for _ in range(10):
                assert refused(provider, token) in {reason, "unknown_kid"}
            assert issuer.fetches == 2
            # A token that would be accepted still fetches its own.
            assert provider.complete(issuer.sign(claims())).principal.subject == "user-1"
            assert issuer.fetches == 3
            clock.now += 30


def test_a_quoted_cache_control_value_is_one_directive_whatever_it_holds() -> None:
    lifetime = response_freshness({"Cache-Control": 'ext="a, max-age=99999", max-age=5'})
    assert lifetime == (5.0, True)
    # Text like max-age inside a quoted value names no directive: the cap applies.
    assert response_freshness({"Cache-Control": 'ext="x, max-age=99999"'}, cap=60.0) == (
        60.0,
        True,
    )
    assert response_freshness({"Cache-Control": 'ext="x\\", no-store=1", max-age=5'}) == (
        5.0,
        True,
    )
    # A header that cannot be read (an unterminated or misplaced quote) is no freshness.
    for header in ('ext="x, max-age=5', 'max-age=5"', 'ext="x"y, max-age=5'):
        assert response_freshness({"Cache-Control": header}, cap=60.0) == (EXPIRED, False)


def test_lookups_waiting_on_a_fetch_are_admitted_again_when_it_ends(
    issuer: Issuer, clock: Clock
) -> None:
    gate = GatedFetch(issuer, "max-age=600")
    provider = TokenVerifyingProvider(firebase(PROJECT), fetch=gate, clock=clock, monotonic=clock)
    token = issuer.sign(claims())
    accepted: list[str] = []
    threads = [
        threading.Thread(target=lambda: accepted.append(provider.complete(token).principal.subject))
        for _ in range(10)
    ]
    threads[0].start()
    assert gate.started.acquire(timeout=10)  # fetch 1 in flight
    for thread in threads[1:]:
        thread.start()
    waiting(provider._keys, len(threads) - 1)
    gate.gated = False
    gate.release.release()
    for thread in threads:
        thread.join(timeout=10)
    # Fetch 1's keys are fresh when the others resume: they are served from them, no fetch 2.
    assert accepted == ["user-1"] * 10 and issuer.fetches == 1


def test_lookups_waiting_on_a_failed_fetch_keep_its_cooldown(issuer: Issuer, clock: Clock) -> None:
    started, release = threading.Semaphore(0), threading.Semaphore(0)
    calls: list[int] = []

    def failing(url: str) -> Fetched:
        calls.append(1)
        if len(calls) == 1:
            started.release()
            assert release.acquire(timeout=10)
        raise OSError("unreachable")

    provider = TokenVerifyingProvider(
        firebase(PROJECT), fetch=failing, clock=clock, monotonic=clock
    )
    token = issuer.sign(claims())
    reasons: list[str] = []

    def verify() -> None:
        try:
            provider.complete(token)
        except AuthRefused as refusal:
            reasons.append(refusal.code)

    threads = [threading.Thread(target=verify) for _ in range(10)]
    threads[0].start()
    assert started.acquire(timeout=10)
    for thread in threads[1:]:
        thread.start()
    waiting(provider._keys, len(threads) - 1)
    release.release()
    for thread in threads:
        thread.join(timeout=10)
    # The fetch failed while they waited: none of them fetches again before the cooldown.
    assert reasons == ["unknown_kid"] * 10 and len(calls) == 1


ENTRA = "https://login.microsoftonline.com/11111111-2222-3333-4444-555555555555/v2.0"


def amr_adapter(
    issuer: Issuer, clock: Clock, iss: str = ENTRA, **overrides: Any
) -> TokenVerifyingProvider:
    settings: dict[str, Any] = {
        "issuer": iss,
        "audience": "app",
        "jwks_url": FIREBASE_JWKS_URL,  # the local issuer's set, whatever its URL
        "algorithms": ("RS256",),
        "second_factor_claim": "amr",
        "second_factor_values": ("mfa",),
        "second_factor_at_claim": None,
    }
    config = TokenConfig(**{**settings, **overrides})
    return TokenVerifyingProvider(config, fetch=issuer.fetch, clock=clock, monotonic=clock)


def test_named_providers_refusals_hold_however_configured(issuer: Issuer, clock: Clock) -> None:
    # A generic rule naming another claim or value cannot be configured for Entra or Google.
    for iss in (ENTRA, "https://sts.windows.net/t/", "https://accounts.google.com"):
        for claim, values in (("acrs", ("c1",)), ("acr", ("1",)), ("amr", ("pwd", "mfa"))):
            with pytest.raises(ConfigError, match="amr"):
                amr_adapter(
                    issuer, clock, iss, second_factor_claim=claim, second_factor_values=values
                )
    for iss in (
        "https://api.workos.com/user_management/c",
        "https://token.actions.githubusercontent.com",
    ):
        with pytest.raises(ConfigError, match="refused"):
            amr_adapter(issuer, clock, iss)

    entra = amr_adapter(issuer, clock)

    def token(**changes: Any) -> str:
        return issuer.sign(claims(iss=ENTRA, aud="app", firebase=None, **changes))

    accepted = entra.complete(token(amr=["pwd", "mfa"]))
    assert accepted.second_factor.method == "mfa"
    # `mfa` alone (the Temporary Access Pass shape), a scalar, or no `mfa`: refused.
    for amr in (["mfa"], "mfa", ["pwd"], ["pwd", "otp"], None):
        assert refused(entra, token(amr=amr)) == "no_second_factor"
    # Google: `amr` holding `mfa`.
    google = amr_adapter(issuer, clock, "https://accounts.google.com")
    signed = issuer.sign(
        claims(iss="https://accounts.google.com", aud="app", firebase=None, amr=["mfa"])
    )
    assert google.complete(signed).second_factor.method == "mfa"
    signed = issuer.sign(
        claims(iss="https://accounts.google.com", aud="app", firebase=None, amr=["pwd"])
    )
    assert refused(google, signed) == "no_second_factor"


def test_an_untrusted_token_s_signature_is_never_checked_under_the_cache_lock(
    issuer: Issuer, clock: Clock
) -> None:
    def fetch(url: str) -> Fetched:
        return Fetched(issuer.fetch(url), {"Cache-Control": "no-store"})

    provider = TokenVerifyingProvider(firebase(PROJECT), fetch=fetch, clock=clock, monotonic=clock)
    token = issuer.sign(claims())
    assert provider.complete(token).principal.subject == "user-1"
    keys = provider._keys
    seen: list[bool] = []

    def accepted(candidate: dict[str, Any]) -> bool:
        # While one lookup's token is tried, another lookup takes the lock, fetches and is
        # answered.
        seen.append(keys._lock.locked())
        if len(seen) == 1:
            other = threading.Thread(target=keys.get, args=("k1",))
            other.start()
            other.join(timeout=5)
            seen.append(other.is_alive())
        return False

    # The other lookup's fetch began after this one arrived and ended while its token was
    # tried: it serves this lookup, as it would one that waited on it; no fetch of its own.
    assert keys.get("k1", accepted) is not None
    assert seen == [False, False]
    assert issuer.fetches == 2
    # A forgery under the same kid is tried outside the lock too, and fetches on the unknown
    # kids' budget; the next one is refused on it.
    clock.now += 1
    assert refused(provider, forge(token)) == "bad_signature"
    assert issuer.fetches == 3
    clock.now += 1
    assert refused(provider, forge(token)) == "unknown_kid"
    assert issuer.fetches == 3


def test_a_workos_issuer_on_an_authkit_domain_is_refused(issuer: Issuer, clock: Clock) -> None:
    # WorkOS Connect and AuthKit advertise issuers on AuthKit domains; an issuer on a domain
    # of its own whose keys WorkOS serves is WorkOS's too.
    for iss, jwks_url in (
        ("https://example.authkit.app", "https://example.authkit.app/oauth2/jwks"),
        ("https://Example.AuthKit.app/", FIREBASE_JWKS_URL),
        ("https://auth.example.test", "https://example.authkit.app/oauth2/jwks"),
        ("https://auth.example.test", "https://api.workos.com/sso/jwks/client_1"),
    ):
        with pytest.raises(ConfigError, match=r"WorkOS.*refused"):
            amr_adapter(issuer, clock, iss, jwks_url=jwks_url)


WORKOS_CLIENT = "client_01HXYZ0ABCDEFGHJKMNPQRSTVW"


def test_a_workos_issuer_on_a_custom_authkit_domain_is_refused(
    issuer: Issuer, clock: Clock
) -> None:
    # A custom AuthKit domain is any hostname: WorkOS is known by its paths and client id.
    custom = "https://auth.example.test"
    for overrides in (
        {"jwks_url": f"{custom}/sso/jwks/{WORKOS_CLIENT}"},
        {"jwks_url": f"{custom}/SSO/JWKS"},
        {"audience": WORKOS_CLIENT, "jwks_url": f"{custom}/oauth2/jwks"},
    ):
        with pytest.raises(ConfigError, match=r"WorkOS.*refused"):
            amr_adapter(issuer, clock, custom, **overrides)
    with pytest.raises(ConfigError, match=r"WorkOS.*refused"):
        amr_adapter(issuer, clock, f"{custom}/user_management/{WORKOS_CLIENT}")

    # Configured as a generic issuer nonetheless: its tokens carry WorkOS's ids, and are
    # refused by them, however their factor claim reads.
    provider = amr_adapter(
        issuer,
        clock,
        custom,  # its keys from the local issuer's set, as the other generic tests'
        second_factor_claim="mfa_method",
        second_factor_values=("totp",),
    )

    def token(**changes: Any) -> str:
        base: dict[str, Any] = {"iss": custom, "aud": "app", "firebase": None}
        return issuer.sign(claims(mfa_method="totp", **{**base, **changes}))

    assert provider.complete(token()).principal.subject == "user-1"
    for changes in (
        {"aud": ["app", WORKOS_CLIENT]},
        {"azp": WORKOS_CLIENT},
        {"client_id": WORKOS_CLIENT.lower()},
        {"sid": "session_01HXYZ0ABCDEFGHJKMNPQRSTVW"},
        {"org_id": "org_01HXYZ0ABCDEFGHJKMNPQRSTVW"},
        {"sub": "user_01HXYZ0ABCDEFGHJKMNPQRSTVW"},
    ):
        # A token refused for its claims spends the unknown kids' budget: one per interval.
        clock.now += 31
        assert refused(provider, token(**changes)) == "refused_issuer"
    clock.now += 31
    # Ids of another shape, or of another kind in that claim, are not WorkOS's.
    assert provider.complete(token(sub="user_1", sid="client_x")).principal.subject == "user_1"


def test_waiting_on_a_fetch_spends_no_unknown_kid_budget(issuer: Issuer, clock: Clock) -> None:
    gate = GatedFetch(issuer, "max-age=600")
    gate.gated = False
    provider = TokenVerifyingProvider(firebase(PROJECT), fetch=gate, clock=clock, monotonic=clock)
    keys = provider._keys
    assert keys.get("k1") is not None and issuer.fetches == 1
    gate.gated = True
    first = threading.Thread(target=keys.get, args=("x1",))
    first.start()
    assert gate.started.acquire(timeout=10)  # an unknown kid's fetch, slow
    clock.now += 40  # past the interval while it is in flight
    second = threading.Thread(target=keys.get, args=("x2",))
    second.start()
    waiting(keys, 1)  # waiting on the fetch in flight
    clock.now += 20
    gate.gated = False
    gate.release.release()
    first.join(timeout=10)
    second.join(timeout=10)
    # The budget runs from when that fetch ended: the waiter does not fetch straight after it.
    assert issuer.fetches == 2
    clock.now += 29
    assert keys.get("x3") is None and issuer.fetches == 2
    clock.now += 1
    assert keys.get("x3") is None and issuer.fetches == 3


def test_a_slow_failed_fetch_leaves_its_full_cooldown(issuer: Issuer, clock: Clock) -> None:
    calls: list[int] = []

    def failing(url: str) -> Fetched:
        calls.append(1)
        clock.now += 60  # slower than the cooldown
        raise OSError("unreachable")

    provider = TokenVerifyingProvider(
        firebase(PROJECT), fetch=failing, clock=clock, monotonic=clock
    )
    token = issuer.sign(claims())
    assert refused(provider, token) == "unknown_kid" and len(calls) == 1
    clock.now += 29
    assert refused(provider, token) == "unknown_kid" and len(calls) == 1
    clock.now += 1
    assert refused(provider, token) == "unknown_kid" and len(calls) == 2


def test_entra_and_google_on_a_domain_of_their_own_are_held_to_amr(
    issuer: Issuer, clock: Clock
) -> None:
    # Known by the key set: an issuer of any name whose keys are Entra's or Google's.
    custom = "https://login.example.test/tenant/v2.0"
    for jwks_url in (
        "https://login.microsoftonline.com/common/discovery/v2.0/keys",
        "https://login.example.test/tenant/discovery/v2.0/keys",
        "https://login.example.test/tenant/discovery/keys",
        "https://contoso.b2clogin.com/contoso.onmicrosoft.com/p/discovery/v2.0/keys",
        "https://www.googleapis.com/oauth2/v3/certs",
    ):
        with pytest.raises(ConfigError, match="amr"):
            amr_adapter(
                issuer,
                clock,
                custom,
                jwks_url=jwks_url,
                second_factor_claim="acrs",
                second_factor_values=("c1",),
            )
    for iss in ("https://sts.chinacloudapi.cn/t/", "https://login.windows.net/t/"):
        with pytest.raises(ConfigError, match="amr"):
            amr_adapter(issuer, clock, iss, second_factor_claim="acr", second_factor_values=("1",))

    # Known by its claims: a generic rule naming a scalar claim does not stand in for `amr`.
    provider = amr_adapter(
        issuer,
        clock,
        custom,
        second_factor_claim="acrs",
        second_factor_values=("c1",),
        trusted_audiences=("123-abc.apps.googleusercontent.com",),
    )

    def token(**changes: Any) -> str:
        base: dict[str, Any] = {"iss": custom, "aud": "app", "firebase": None, "acrs": "c1"}
        return issuer.sign(claims(**{**base, **changes}))

    assert provider.complete(token()).principal.subject == "user-1"
    entra = {"tid": "11111111-2222-3333-4444-555555555555"}
    google = {"aud": ["app", "123-abc.apps.googleusercontent.com"], "azp": "app"}
    for changes in (
        {**entra, "amr": ["mfa"]},
        {**entra, "amr": ["pwd"]},
        entra,
        google,
        {**google, "amr": ["pwd"]},
    ):
        assert refused(provider, token(**changes)) == "no_second_factor"
    # The provider's rule and the deployer's both hold: then accepted.
    assert provider.complete(token(**entra, amr=["pwd", "mfa"])).principal.subject == "user-1"
    assert provider.complete(token(**google, amr=["mfa"])).principal.subject == "user-1"
    assert refused(provider, token(**entra, amr=["pwd", "mfa"], acrs="c2")) == "no_second_factor"

    # A generic `amr` rule on a domain of Entra's own: its tokens held to Entra's `amr` rule.
    docs = "https://login.example.test/docs/amr"
    amr = amr_adapter(issuer, clock, custom, second_factor_documentation=docs)
    assert amr.complete(token(**entra, amr=["pwd", "mfa"])).second_factor.method == "mfa"
    assert refused(amr, token(**entra, amr=["mfa"])) == "no_second_factor"


def test_a_token_signed_by_a_workos_key_is_refused(issuer: Issuer, clock: Clock) -> None:
    custom = "https://auth.example.test"
    provider = amr_adapter(
        issuer, clock, custom, second_factor_claim="mfa_method", second_factor_values=("totp",)
    )
    signed = issuer.sign(claims(iss=custom, aud="app", firebase=None, mfa_method="totp"))
    assert provider.complete(signed).principal.subject == "user-1"
    _, body, signature = signed.split(".")
    for kid in (
        "sso_oidc_key_pair_01HXYZ0ABCDEFGHJKMNPQRSTVW",
        "SSO_OIDC_KEY_PAIR_01HXYZ0ABCDEFGHJKMNPQRSTVW",
    ):
        head = b64(json.dumps({"alg": "RS256", "kid": kid, "typ": "JWT"}).encode())
        assert refused(provider, f"{head}.{body}.{signature}") == "refused_issuer"
    # A WorkOS machine client's token: its subject is the client id.
    signed = issuer.sign(
        claims(iss=custom, aud="app", firebase=None, mfa_method="totp", sub=WORKOS_CLIENT)
    )
    assert refused(provider, signed) == "refused_issuer"


def test_a_github_enterprise_actions_issuer_is_refused(issuer: Issuer, clock: Clock) -> None:
    # GitHub Enterprise Server issues Actions tokens on the enterprise's own host, GitHub
    # Enterprise Cloud with data residency on ghe.com: refused however configured.
    ghes = "https://github.example.test/_services/token"
    for iss, jwks_url in (
        (ghes, f"{ghes}/.well-known/jwks"),
        (ghes, FIREBASE_JWKS_URL),
        ("https://auth.example.test", f"{ghes}/.well-known/jwks"),
        ("https://token.actions.acme.ghe.com", FIREBASE_JWKS_URL),
        ("https://auth.example.test", "https://token.actions.acme.ghe.com/.well-known/jwks"),
    ):
        with pytest.raises(ConfigError, match=r"GitHub.*refused"):
            amr_adapter(issuer, clock, iss, jwks_url=jwks_url)

    # Configured as a generic issuer nonetheless: an Actions token is refused by its claims.
    custom = "https://auth.example.test"
    provider = amr_adapter(
        issuer, clock, custom, second_factor_claim="mfa_method", second_factor_values=("totp",)
    )

    def token(**changes: Any) -> str:
        base: dict[str, Any] = {"iss": custom, "aud": "app", "firebase": None}
        return issuer.sign(claims(mfa_method="totp", **{**base, **changes}))

    assert provider.complete(token()).principal.subject == "user-1"
    for changes in (
        {"job_workflow_ref": "acme/repo/.github/workflows/ci.yml@refs/heads/main"},
        {"workflow_ref": "acme/repo/.github/workflows/ci.yml@refs/heads/main"},
        {"runner_environment": "self-hosted"},
    ):
        clock.now += 31
        assert refused(provider, token(**changes)) == "refused_issuer"


def test_a_generic_amr_mapping_needs_a_list_of_two_factors(issuer: Issuer, clock: Clock) -> None:
    custom = "https://auth.example.test"
    docs = "https://auth.example.test/docs/amr"
    provider = amr_adapter(
        issuer, clock, custom, second_factor_values=("otp", "mfa"), second_factor_documentation=docs
    )

    def token(amr: Any) -> str:
        return issuer.sign(claims(iss=custom, aud="app", firebase=None, amr=amr))

    assert provider.complete(token(["pwd", "otp"])).second_factor.method == "otp"
    assert provider.complete(token(["mfa"])).second_factor.method == "mfa"
    # A scalar, a lone method other than mfa, no accepted value, or no amr: refused.
    for amr in ("otp", "mfa", ["otp"], ["otp", "otp"], ["pwd", "hwk"], [1, "otp"], None):
        clock.now += 31
        assert refused(provider, token(amr)) == "no_second_factor"


def test_a_generic_amr_mfa_counts_only_as_the_issuer_documents_it(
    issuer: Issuer, clock: Clock
) -> None:
    custom = "https://auth.example.test"
    # Accepting mfa needs the issuer's documentation that it means two factors.
    for documentation in (None, ""):
        with pytest.raises(ConfigError, match="second_factor_documentation"):
            amr_adapter(
                issuer,
                clock,
                custom,
                second_factor_values=("otp", "mfa"),
                second_factor_documentation=documentation,
            )
    # Without it, mfa beside one method is that method's factor alone.
    provider = amr_adapter(issuer, clock, custom, second_factor_values=("otp",))

    def token(amr: Any) -> str:
        return issuer.sign(claims(iss=custom, aud="app", firebase=None, amr=amr))

    assert provider.complete(token(["pwd", "otp"])).second_factor.method == "otp"
    for amr in (["mfa", "otp"], ["mfa", "hwk", "otp"]):
        clock.now += 31
        assert refused(provider, token(amr)) == "no_second_factor"


def test_documentation_vouches_for_mfa_only_when_mfa_is_accepted(
    issuer: Issuer, clock: Clock
) -> None:
    custom = "https://auth.example.test"
    # An otp-only mapping whose documentation is of otp: mfa beside otp is still one factor.
    provider = amr_adapter(
        issuer,
        clock,
        custom,
        second_factor_values=("otp",),
        second_factor_documentation="https://auth.example.test/docs/otp",
    )

    def token(amr: Any) -> str:
        return issuer.sign(claims(iss=custom, aud="app", firebase=None, amr=amr))

    assert provider.complete(token(["pwd", "otp"])).second_factor.method == "otp"
    for amr in (["mfa", "otp"], ["otp", "mfa"]):
        clock.now += 31
        assert refused(provider, token(amr)) == "no_second_factor"


def test_a_path_into_amr_or_acr_is_no_claim_to_map(issuer: Issuer, clock: Clock) -> None:
    custom = "https://auth.example.test"
    docs = "https://auth.example.test/docs"
    for path in ("amr.method", "acr.level", "amr.0", "acr.x.y"):
        with pytest.raises(ConfigError, match="second_factor_claim"):
            amr_adapter(
                issuer,
                clock,
                custom,
                second_factor_claim=path,
                second_factor_values=("otp",),
                second_factor_documentation=docs,
            )
    # A claim merely named like them is the deployer's own.
    provider = amr_adapter(
        issuer, clock, custom, second_factor_claim="amr_level", second_factor_values=("otp",)
    )
    signed = issuer.sign(claims(iss=custom, aud="app", firebase=None, amr_level="otp"))
    assert provider.complete(signed).second_factor.method == "otp"


def test_a_generic_amr_mapping_counts_factor_kinds_not_methods(
    issuer: Issuer, clock: Clock
) -> None:
    custom = "https://auth.example.test"
    provider = amr_adapter(issuer, clock, custom, second_factor_values=("hwk", "swk", "otp"))

    def token(amr: Any) -> str:
        return issuer.sign(claims(iss=custom, aud="app", firebase=None, amr=amr))

    assert provider.complete(token(["pwd", "hwk"])).second_factor.method == "hwk"
    assert provider.complete(token(["fpt", "swk"])).second_factor.method == "swk"
    # Two keys held, a key and a code sent to a phone held, or methods of no factor kind:
    # one factor, or none, however many methods.
    for amr in (["hwk", "swk"], ["swk", "otp"], ["sms", "otp"], ["otp", "mca"], ["hwk", "geo"]):
        clock.now += 31
        assert refused(provider, token(amr)) == "no_second_factor"


def test_a_generic_acr_mapping_records_the_issuer_s_documentation(
    issuer: Issuer, clock: Clock
) -> None:
    custom = "https://auth.example.test"
    acr = {"second_factor_claim": "acr", "second_factor_values": ("urn:example:mfa",)}
    for documentation in (
        None,
        "",
        "http://auth.example.test/docs/acr",
        "https://",
        "https:///docs/acr",
        "https://localhost/docs",
        "https://x y.example/docs",
        "https://user@auth.example.test/docs",
        "https://auth.example.test:port/docs",
        "https://-bad-.example/docs",
        "https:auth.example.test/docs",
    ):
        with pytest.raises(ConfigError, match="second_factor_documentation"):
            amr_adapter(issuer, clock, custom, second_factor_documentation=documentation, **acr)
    docs = "https://auth.example.test/docs/acr"
    provider = amr_adapter(issuer, clock, custom, second_factor_documentation=docs, **acr)
    assert provider.config.second_factor_documentation == docs
    signed = issuer.sign(claims(iss=custom, aud="app", firebase=None, acr="urn:example:mfa"))
    assert provider.complete(signed).second_factor.method == "urn:example:mfa"
    # From the settings too.
    generic = {
        "SORTYARD_AUTH_TOKEN_ISSUER": custom,
        "SORTYARD_AUTH_TOKEN_AUDIENCE": "app",
        "SORTYARD_AUTH_TOKEN_JWKS_URL": "https://auth.example.test/jwks",
        "SORTYARD_AUTH_TOKEN_ALGORITHMS": "RS256",
        "SORTYARD_AUTH_TOKEN_SECOND_FACTOR_CLAIM": "acr",
        "SORTYARD_AUTH_TOKEN_SECOND_FACTOR_VALUES": "urn:example:mfa",
    }
    with pytest.raises(ConfigError, match="second_factor_documentation"):
        config_from_settings(generic)
    config = config_from_settings(
        {**generic, "SORTYARD_AUTH_TOKEN_SECOND_FACTOR_DOCUMENTATION": docs}
    )
    assert config.second_factor_documentation == docs


def test_a_header_given_twice_under_differing_case_is_unreadable() -> None:
    date = "Wed, 01 Jan 2031 00:00:00 GMT"
    at = email.utils.parsedate_to_datetime(date).timestamp()
    # The same field under names differing in case, with differing values: age unknown.
    headers = {"Cache-Control": "max-age=600", "Age": "0", "age": "400"}
    assert response_lifetime(headers, at) == EXPIRED
    later = "Thu, 01 Jan 2032 00:00:00 GMT"
    headers = {"Cache-Control": "max-age=600", "Date": date, "date": later}
    assert response_lifetime(headers, at + 360) == EXPIRED
    assert response_freshness({"Age": "1", "AGE": "1"}, at, cap=60) == (59, True)


def test_a_response_stale_on_arrival_is_told_from_one_not_to_cache() -> None:
    # Stale when received: EXPIRED, unusable even once; fresh but not to be cached: 0.
    assert response_lifetime({"Cache-Control": "no-store, max-age=60", "Age": "61"}) == EXPIRED
    assert response_lifetime({"Cache-Control": "no-store, max-age=60", "Age": "1"}) == 0
    assert response_lifetime({"Cache-Control": "max-age=60", "Age": "60"}) == EXPIRED
    assert EXPIRED < 0


def test_a_claim_every_token_carries_is_no_second_factor(issuer: Issuer, clock: Clock) -> None:
    custom = "https://auth.example.test"
    # `iss` mapped to the issuer, `aud` to the audience: every valid token would assert one.
    for path, value in (
        ("iss", custom),
        ("aud", "app"),
        ("sub", "u"),
        ("jti", "j"),
        ("iss.x", "v"),
    ):
        with pytest.raises(ConfigError, match="second_factor_claim"):
            amr_adapter(
                issuer, clock, custom, second_factor_claim=path, second_factor_values=(value,)
            )
    # Nor the tenant claim, nor a path into it.
    for path in ("org", "org.id"):
        with pytest.raises(ConfigError, match="second_factor_claim"):
            amr_adapter(
                issuer,
                clock,
                custom,
                second_factor_claim=path,
                second_factor_values=("t1",),
                tenant_claim="org",
                trusted_tenants=("t1",),
            )
    # Nor the claim that is the factor's time.
    with pytest.raises(ConfigError, match="second_factor_at_claim"):
        amr_adapter(
            issuer,
            clock,
            custom,
            second_factor_claim="factor",
            second_factor_values=("otp",),
            second_factor_at_claim="factor",
        )
    # Nor a provider's identity claim (Entra's app id, Google's hosted domain).
    for path in ("appid", "hd", "upn"):
        with pytest.raises(ConfigError, match="second_factor_claim"):
            amr_adapter(
                issuer, clock, custom, second_factor_claim=path, second_factor_values=("v",)
            )
    # Nor, under any claim, a value the configuration names the token by: an issuer copying
    # its own id, the audience or a tenant into a claim of its own copies it into every token.
    for value in (custom, "app", "t1"):
        with pytest.raises(ConfigError, match="second_factor_values"):
            amr_adapter(
                issuer,
                clock,
                custom,
                second_factor_claim="factor",
                second_factor_values=("otp", value),
                tenant_claim="org",
                trusted_tenants=("t1",),
            )


def test_a_sender_constrained_token_is_not_taken_as_a_bearer_token(
    issuer: Issuer, clock: Clock
) -> None:
    provider = adapter(issuer, clock)
    # DPoP-bound (`jkt`), certificate-bound (`x5t#S256`), or any confirmation at all: the
    # adapter checks no proof of possession, so a copied token is refused.
    for cnf in ({"jkt": "0ZcOCORZNYy-DWpqq30jZyJGHTN0d2HglBV3uiguA4I"}, {"x5t#S256": "bwcK0"}, {}):
        assert refused(provider, issuer.sign(claims(cnf=cnf))) == "sender_constrained"
    assert provider.complete(issuer.sign(claims())).second_factor.asserted is True


def test_a_tenant_present_as_null_is_not_the_project_pool(issuer: Issuer, clock: Clock) -> None:
    provider = adapter(issuer, clock, tenants=("",))
    absent = claims(firebase={"sign_in_second_factor": "phone"})
    assert provider.complete(issuer.sign(absent)).principal.key[0] == ISSUER
    tenants: tuple[Any, ...] = (None, "", 0, False, [], {})
    for tenant in tenants:
        clock.now += 31
        present = claims(firebase={"sign_in_second_factor": "phone", "tenant": tenant})
        assert refused(provider, issuer.sign(present)) == "untrusted_tenant"


def test_a_tenant_path_through_a_non_object_is_not_the_project_pool(
    issuer: Issuer, clock: Clock
) -> None:
    provider = amr_adapter(
        issuer,
        clock,
        "https://id.example.test",
        second_factor_claim="factor",
        second_factor_values=("otp",),
        tenant_claim="org.id",
        trusted_tenants=("", "t1"),
    )
    base = claims(iss="https://id.example.test", aud="app", factor="otp")
    assert provider.complete(issuer.sign(base)).principal.key[0] == "https://id.example.test"
    assert provider.complete(issuer.sign({**base, "org": {}})).principal.key[0] == (
        "https://id.example.test"
    )
    in_t1 = provider.complete(issuer.sign({**base, "org": {"id": "t1"}}))
    assert in_t1.principal.key[0] == "https://id.example.test#t1"
    containers: tuple[Any, ...] = (None, "", "t1", 0, False, [], ["t1"])
    for org in containers:
        clock.now += 31
        assert refused(provider, issuer.sign({**base, "org": org})) == "untrusted_tenant"


def test_a_token_for_several_audiences_must_be_authorized_for_ours(
    issuer: Issuer, clock: Clock
) -> None:
    # OpenID Connect Core 1.0, 3.1.3.7: a token naming several audiences was issued to the
    # party its `azp` names; one issued to another client that lists ours too is refused.
    iss = "https://login.example.test"
    provider = amr_adapter(
        issuer,
        clock,
        iss,
        second_factor_claim="mfa_method",
        second_factor_values=("totp",),
        trusted_audiences=("other",),
    )

    def token(**changes: Any) -> str:
        base: dict[str, Any] = {"iss": iss, "aud": "app", "firebase": None}
        return issuer.sign(claims(mfa_method="totp", **{**base, **changes}))

    assert provider.complete(token()).principal.subject == "user-1"
    assert provider.complete(token(aud=["app"])).principal.subject == "user-1"
    assert provider.complete(token(aud=["other", "app"], azp="app")).principal.subject == "user-1"
    for changes in ({"aud": ["other", "app"]}, {"aud": ["other", "app"], "azp": "other"}):
        clock.now += 31
        assert refused(provider, token(**changes)) == "wrong_audience"
    # A token whose sole audience is ours but issued to another party (`azp`) is that
    # party's, never ours.
    assert provider.complete(token(azp="app")).principal.subject == "user-1"
    sole: tuple[dict[str, Any], ...] = (
        {"azp": "other"},
        {"aud": ["app"], "azp": "other"},
        {"aud": ["app", "app"], "azp": "other"},
        {"azp": ["app"]},
        {"azp": ""},
    )
    for changes in sole:
        clock.now += 31
        assert refused(provider, token(**changes)) == "wrong_audience"


def test_a_token_naming_an_audience_not_trusted_beside_ours_is_refused(
    issuer: Issuer, clock: Clock
) -> None:
    # OpenID Connect Core 1.0, 3.1.3.7: an ID token that also names an audience the client
    # does not trust is refused, even when `azp` names ours.
    iss = "https://login.example.test"
    settings: dict[str, Any] = {
        "second_factor_claim": "mfa_method",
        "second_factor_values": ("totp",),
    }
    untrusted = amr_adapter(issuer, clock, iss, **settings)
    trusting = amr_adapter(issuer, clock, iss, trusted_audiences=("api",), **settings)

    def token(**changes: Any) -> str:
        base: dict[str, Any] = {"iss": iss, "aud": "app", "firebase": None}
        return issuer.sign(claims(mfa_method="totp", **{**base, **changes}))

    assert refused(untrusted, token(aud=["api", "app"], azp="app")) == "wrong_audience"
    assert untrusted.complete(token(aud=["app", "app"], azp="app")).principal.subject == "user-1"
    assert trusting.complete(token(aud=["api", "app"], azp="app")).principal.subject == "user-1"
    for changes in (
        {"aud": ["api", "app", "evil"], "azp": "app"},
        {"aud": ["api", "app", 7], "azp": "app"},
        {"aud": ["api", "app"]},
    ):
        clock.now += 31
        assert refused(trusting, token(**changes)) == "wrong_audience"
    with pytest.raises(ConfigError, match="trusted_audiences"):
        amr_adapter(issuer, clock, iss, trusted_audiences=("app",), **settings)
    with pytest.raises(ConfigError, match="trusted_audiences"):
        amr_adapter(issuer, clock, iss, trusted_audiences=("",), **settings)
    with pytest.raises(ConfigError, match="trusted_audiences"):
        firebase("project-1", trusted_audiences=("api",))


def test_an_oidc_issuer_cannot_name_another_issuer_s_tenant() -> None:
    # The token adapter's tenant principals are `<issuer>#<tenant>`: the OIDC adapter's issuer
    # may hold no `#` either, or its principals could be another issuer's tenant's.
    from sortyard.auth.evidence import EvidenceRule
    from sortyard.auth.oidc import OidcProvider
    from sortyard.auth.ports import AuthConfigError

    rule, iss = EvidenceRule.parse({"rule": "amr_factor_kinds"}), "https://login.example.test"
    for named in (f"{iss}#tenant-a", f"{iss}/#", f"{iss}/t#"):
        with pytest.raises(AuthConfigError, match="#"):
            OidcProvider(issuer=named, client_id="client", evidence=rule)
    assert OidcProvider(issuer=iss, client_id="client", evidence=rule).issuer == iss


# Step-up (sy-step-up-signin; SY-DEC-042 (4).5): the token adapter's step-up rule.

STEP_UP_ACR = "urn:example:step-up"
STEP_UP_POLICY = "https://auth.example.test/policies/step-up"


def step_up_adapter(issuer: Issuer, clock: Clock, **overrides: Any) -> TokenVerifyingProvider:
    return adapter(
        issuer, clock, step_up_acr=STEP_UP_ACR, step_up_policy=STEP_UP_POLICY, **overrides
    )


def test_case_6_the_token_adapter_refuses_iat_as_the_factor_time_and_a_bare_step_up() -> None:
    settings: dict[str, Any] = {
        "issuer": "https://auth.example.test",
        "audience": "app",
        "jwks_url": "https://auth.example.test/jwks",
        "algorithms": ("RS256",),
        "second_factor_claim": "factor",
        "second_factor_values": ("otp",),
    }
    TokenConfig(**settings)
    with pytest.raises(ConfigError, match="second_factor_at_claim: iat"):
        TokenConfig(**settings, second_factor_at_claim="iat")
    with pytest.raises(ConfigError, match="step_up_policy"):
        TokenConfig(**settings, step_up_acr=STEP_UP_ACR)
    with pytest.raises(ConfigError, match="step_up_policy"):
        TokenConfig(**settings, step_up_acr=STEP_UP_ACR, step_up_policy="not a reference")
    with pytest.raises(ConfigError, match="step_up_acr"):
        TokenConfig(**settings, step_up_policy=STEP_UP_POLICY)
    assert TokenConfig(**settings, step_up_acr=STEP_UP_ACR, step_up_policy=STEP_UP_POLICY).step_up
    # Entra and Google offer no step-up rule in this slice.
    with pytest.raises(ConfigError, match="not offered for entra"):
        TokenConfig(
            issuer=ENTRA,
            audience="app",
            jwks_url=FIREBASE_JWKS_URL,
            algorithms=("RS256",),
            second_factor_claim="amr",
            second_factor_values=("mfa",),
            step_up_acr=STEP_UP_ACR,
            step_up_policy=STEP_UP_POLICY,
        )
    # From the settings, too.
    env = {
        "SORTYARD_AUTH_TOKEN_ISSUER": "https://auth.example.test",
        "SORTYARD_AUTH_TOKEN_AUDIENCE": "app",
        "SORTYARD_AUTH_TOKEN_JWKS_URL": "https://auth.example.test/jwks",
        "SORTYARD_AUTH_TOKEN_ALGORITHMS": "RS256",
        "SORTYARD_AUTH_TOKEN_SECOND_FACTOR_CLAIM": "factor",
        "SORTYARD_AUTH_TOKEN_SECOND_FACTOR_VALUES": "otp",
        "SORTYARD_AUTH_TOKEN_STEP_UP_ACR": STEP_UP_ACR,
    }
    with pytest.raises(ConfigError, match="step_up_policy"):
        config_from_settings(env)
    env["SORTYARD_AUTH_TOKEN_STEP_UP_POLICY"] = STEP_UP_POLICY
    assert config_from_settings(env).step_up_acr == STEP_UP_ACR


def session_of(assertion: Any) -> principals.Session:
    factor = assertion.second_factor
    return principals.Session(
        "ses_x",
        principals.Member("p", "ws", principals.VIEWER),
        assertion.expires_at,
        "",
        factor.at,
        factor.at_source,
    )


def test_case_7_the_token_adapter_s_step_up_rule(issuer: Issuer, clock: Clock) -> None:
    provider = step_up_adapter(issuer, clock)
    assert provider.step_up is True
    reauth = Reauth(dt.timedelta(minutes=5), dt.datetime.fromtimestamp(NOW - 30, dt.UTC))
    with pytest.raises(NotInteractive):
        provider.begin("https://sortyard.example/callback", "state", reauth)
    now = dt.datetime.fromtimestamp(NOW, dt.UTC)
    max_age = dt.timedelta(minutes=5)
    # A fresh auth_time and the step-up acr: the factor itself.
    fresh = provider.complete(issuer.sign(claims(auth_time=NOW - 10, acr=STEP_UP_ACR)))
    assert fresh.second_factor.at_source == "factor"
    stepup.check(session_of(fresh), provider, max_age, now)
    # Another acr, or none: the authentication time only.
    for acr in (None, STEP_UP_ACR + ":not"):
        seen = provider.complete(issuer.sign(claims(auth_time=NOW - 10, acr=acr)))
        assert seen.second_factor.at_source == "auth_time"
        with pytest.raises(ApiError) as required:
            stepup.check(session_of(seen), provider, max_age, now)
        assert (required.value.status, required.value.reason_code) == (401, "step_up_required")
    # Reissued: a new iat over its old auth_time is not fresh.
    reissued = provider.complete(
        issuer.sign(claims(iat=NOW - 5, auth_time=NOW - 3600, acr=STEP_UP_ACR))
    )
    assert reissued.issued_at.timestamp() == NOW - 5
    assert reissued.second_factor.at is not None
    assert reissued.second_factor.at.timestamp() == NOW - 3600
    with pytest.raises(ApiError) as stale:
        stepup.check(session_of(reissued), provider, max_age, now)
    assert (stale.value.status, stale.value.reason_code) == (401, "step_up_required")
    # Without a step-up rule the same token is never `factor`, and no check can pass.
    plain = adapter(issuer, clock)
    same = plain.complete(issuer.sign(claims(auth_time=NOW - 10, acr=STEP_UP_ACR)))
    assert same.second_factor.at_source == "auth_time"
    with pytest.raises(ApiError) as unavailable:
        stepup.check(session_of(fresh), plain, max_age, now)
    assert (unavailable.value.status, unavailable.value.reason_code) == (
        403,
        "step_up_unavailable",
    )


def test_a_token_whose_claims_name_entra_is_no_step_up_but_signs_in(
    issuer: Issuer, clock: Clock
) -> None:
    provider = step_up_adapter(issuer, clock)
    for named in ({"tid": "72f988bf-86f1-41af-91ab-2d7cd011db47"},):
        signed = provider.complete(
            issuer.sign(
                {
                    **claims(auth_time=NOW - 10, acr=STEP_UP_ACR),
                    "amr": ["pwd", "mfa"],
                    **named,
                }
            )
        )
        assert signed.second_factor.asserted is True
        assert signed.second_factor.at_source == "auth_time", named


def test_step_up_configuration_errors_are_auth_config_errors() -> None:
    settings: dict[str, Any] = {
        "issuer": "https://auth.example.test",
        "audience": "app",
        "jwks_url": "https://auth.example.test/jwks",
        "algorithms": ("RS256",),
        "second_factor_claim": "factor",
        "second_factor_values": ("otp",),
    }
    with pytest.raises(AuthConfigError, match="step_up_policy"):
        TokenConfig(**settings, step_up_acr=STEP_UP_ACR)
    with pytest.raises(AuthConfigError, match="second_factor_at_claim: iat"):
        TokenConfig(**settings, second_factor_at_claim="iat")
    for bad in (
        "https://x y.example/policy",
        "https://auth.example.test:port/policy",
        "https://[auth.example.test/policy",
        "https://auth.example.test /policy",
        "https:///policy",
    ):
        with pytest.raises(AuthConfigError, match="step_up_policy"):
            TokenConfig(**settings, step_up_acr=STEP_UP_ACR, step_up_policy=bad)
