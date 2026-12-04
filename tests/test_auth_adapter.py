"""Acceptance (SY-DEC-028 build entry 1, `sy-auth-adapter-boundary`): the auth adapter port.

The strict fake adapter is accepted with a second factor and refused without one. The generic
OIDC adapter, against a local test issuer (`tests/oidc_issuer.py`, real HTTP, the full code
flow with PKCE and an RS256 ID token checked against the issuer's JWKS), is accepted with `mfa`,
with two distinct factor kinds, or with an allow-listed `acr`; it is refused with a lone
`otp`/`hwk`/`swk`, an unlisted `acr`, a claim the rule does not name, or no configured rule; and
a WorkOS-shaped token (no `amr`, no `acr`) is refused with the missing-evidence reason. Core
refuses a session with no asserted second factor and an adapter that cannot assert one.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import time
from collections.abc import Iterator, Mapping
from importlib import metadata
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from sortyard.auth import (
    Assertion,
    AuthConfigError,
    AuthRefused,
    Callback,
    Capabilities,
    Principal,
    SecondFactor,
    accept,
    discovery,
    open_provider,
    require_capable,
    resolve,
    sign_in,
)
from sortyard.auth.evidence import EvidenceRule
from sortyard.auth.fake import FakeProvider
from sortyard.auth.oidc import OidcProvider, from_environ
from tests import oidc_issuer
from tests.oidc_issuer import CLIENT_ID, OTHER_KEY, Issuer

REDIRECT = "https://sortyard.example/auth/callback"
STATE = "state-0123456789abcdef"
DOCS = "https://issuer.example/docs/amr"

MFA = {"rule": "amr_mfa", "source": DOCS}
KINDS = {"rule": "amr_factor_kinds"}
ACR = {"rule": "acr", "values": ["urn:example:mfa"], "source": DOCS}
FIREBASE = {"rule": "claim", "claim": "firebase.sign_in_second_factor", "values": ["phone"]}


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def issuer() -> Iterator[Issuer]:
    with oidc_issuer.serve() as served:
        yield served


def adapter(issuer: Issuer, rule: Mapping[str, Any] | None, **kwargs: Any) -> OidcProvider:
    return OidcProvider(
        issuer=issuer.url,
        client_id=CLIENT_ID,
        evidence=EvidenceRule.parse(rule) if rule is not None else None,
        **kwargs,
    )


def flow(provider: OidcProvider, issuer: Issuer, claims: Mapping[str, Any]) -> Assertion:
    """One sign-in through the code flow: begin, the user at the issuer, the callback."""
    request = provider.begin(REDIRECT, STATE)
    code = issuer.authorize(request.url, claims)
    return sign_in(provider, Callback(request=request, state=STATE, code=code))


def refused(provider: OidcProvider, issuer: Issuer, claims: Mapping[str, Any]) -> AuthRefused:
    with pytest.raises(AuthRefused) as caught:
        flow(provider, issuer, claims)
    return caught.value


# The fake adapter.


def test_fake_adapter_accepts_a_sign_in_with_a_second_factor() -> None:
    fake = FakeProvider()
    assertion = sign_in(fake, fake.issue("alice", factor="totp", email="a@example.com"))
    assert assertion.principal.subject == "alice"
    assert assertion.principal.issuer == fake.issuer
    assert assertion.second_factor.asserted is True
    assert assertion.second_factor.method == "totp"
    # And through its browser flow.
    request = fake.begin(REDIRECT, STATE)
    callback = Callback(request=request, state=STATE, code=fake.issue("bob", factor="hwk"))
    assert sign_in(fake, callback).principal.subject == "bob"


def test_fake_adapter_refuses_a_sign_in_without_a_second_factor() -> None:
    fake = FakeProvider()
    with pytest.raises(AuthRefused) as caught:
        sign_in(fake, fake.issue("alice", factor=None))
    assert caught.value.code == "second_factor_missing"


def test_fake_adapter_refuses_what_it_cannot_verify() -> None:
    fake = FakeProvider()
    token = fake.issue("alice", factor="totp")
    head, body, _ = token.split(".")
    forged = FakeProvider(issuer=fake.issuer).issue("alice", factor="totp")
    for bad in (f"{head}.{body}.", f"{head}.{body}.AAAA", forged, "not-a-token", ""):
        with pytest.raises(AuthRefused):
            fake.complete(bad)
    expired = FakeProvider(key=fake.key, clock=lambda: time.time() - 3600).issue("a", factor="x")
    with pytest.raises(AuthRefused) as caught:
        fake.complete(expired)
    assert caught.value.code == "expired"
    request = fake.begin(REDIRECT, STATE)
    with pytest.raises(AuthRefused) as caught:
        fake.complete(Callback(request=request, state="another-state-value", code=token))
    assert caught.value.code == "state_mismatch"


# Core's own checks, whatever the adapter.


@dataclasses.dataclass
class LaxAdapter:
    """An adapter that answers whatever it is told: core must not trust it."""

    answer: Assertion
    capabilities: Capabilities = dataclasses.field(
        default_factory=lambda: Capabilities(second_factor=True, interactive=False)
    )

    def begin(self, redirect_uri: str, state: str) -> Any:
        raise NotImplementedError

    def complete(self, response: Callback | str) -> Assertion:
        return self.answer


def an_assertion(asserted: bool) -> Assertion:
    now = dt.datetime.now(dt.UTC)
    return Assertion(
        principal=Principal(issuer="https://idp.example", subject="s"),
        second_factor=SecondFactor(asserted, None if not asserted else "otp", now, "claim"),
        issued_at=now,
        expires_at=now + dt.timedelta(minutes=5),
    )


def test_core_refuses_a_session_without_an_asserted_second_factor() -> None:
    with pytest.raises(AuthRefused) as caught:
        sign_in(LaxAdapter(an_assertion(False)), "token")
    assert caught.value.code == "second_factor_missing"
    assert sign_in(LaxAdapter(an_assertion(True)), "token").second_factor.asserted
    with pytest.raises(AuthRefused):
        accept(an_assertion(True), now=dt.datetime.now(dt.UTC) + dt.timedelta(hours=1))


def test_core_refuses_an_adapter_that_cannot_assert_a_second_factor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unable = FakeProvider(second_factor=False)
    with pytest.raises(AuthConfigError, match="cannot assert a second factor"):
        require_capable(unable)
    with pytest.raises(AuthConfigError):
        sign_in(unable, unable.issue("alice", factor="totp"))

    # Selected by name through the entry point group, it is refused at open.
    def factory(environ: Mapping[str, str]) -> FakeProvider:
        return FakeProvider(second_factor=environ.get("ABLE") == "1")

    real = metadata.entry_points

    def entry_points(**kwargs: Any) -> Any:
        if kwargs.get("group") == discovery.GROUP:
            point = metadata.EntryPoint("lab", "tests.test_auth_adapter:x", discovery.GROUP)
            monkeypatch.setattr(metadata.EntryPoint, "load", lambda self: factory)
            return [point]
        return real(**kwargs)

    monkeypatch.setattr(metadata, "entry_points", entry_points)
    with pytest.raises(AuthConfigError, match="cannot assert"):
        open_provider({discovery.ENV: "lab"})
    assert isinstance(open_provider({discovery.ENV: "lab", "ABLE": "1"}), FakeProvider)
    with pytest.raises(AuthConfigError, match="names no auth provider"):
        open_provider({discovery.ENV: "nonesuch"})


def test_the_oidc_adapter_is_the_installed_default() -> None:
    names = {point.name for point in metadata.entry_points(group=discovery.GROUP)}
    assert "oidc" in names
    assert "fake" not in names  # the fake is never selectable in a deployment
    assert resolve({}) is from_environ


# The OIDC adapter against the local test issuer: accepted.


def test_oidc_accepts_amr_mfa(issuer: Issuer) -> None:
    assertion = flow(adapter(issuer, MFA), issuer, {"amr": ["mfa"], "email": "a@example.com"})
    assert assertion.principal == Principal(issuer.url, "user-1", None, "a@example.com", None)
    assert assertion.second_factor.asserted
    assert assertion.second_factor.source == "claim"
    assert assertion.second_factor.method == "mfa"
    # The code went back with its PKCE verifier, for this client and redirect URI.
    sent = issuer.token_requests[-1]
    assert sent["code_verifier"] and sent["client_id"] == CLIENT_ID
    assert sent["redirect_uri"] == REDIRECT


@pytest.mark.parametrize(
    "amr", [["pwd", "otp"], ["pwd", "hwk"], ["swk", "fpt"], ["pin", "hwk"], ["pwd", "sms"]]
)
def test_oidc_accepts_two_distinct_factor_kinds(issuer: Issuer, amr: list[str]) -> None:
    assertion = flow(adapter(issuer, KINDS), issuer, {"amr": amr})
    assert assertion.second_factor.method == "+".join(amr)


def test_oidc_accepts_an_allow_listed_acr(issuer: Issuer) -> None:
    assertion = flow(adapter(issuer, ACR), issuer, {"acr": "urn:example:mfa"})
    assert assertion.second_factor.method == "urn:example:mfa"


def test_oidc_accepts_a_named_issuer_claim(issuer: Issuer) -> None:
    claims = {"firebase": {"sign_in_second_factor": "phone"}}
    assert flow(adapter(issuer, FIREBASE), issuer, claims).second_factor.method == "phone"


# Refused.


@pytest.mark.parametrize("method", ["otp", "hwk", "swk"])
@pytest.mark.parametrize("rule", [MFA, KINDS])
def test_oidc_refuses_a_lone_method(issuer: Issuer, method: str, rule: dict[str, Any]) -> None:
    error = refused(adapter(issuer, rule), issuer, {"amr": [method]})
    assert error.code == "second_factor_insufficient"
    assert method in error.reason


def test_oidc_refuses_two_methods_of_one_kind(issuer: Issuer) -> None:
    error = refused(adapter(issuer, KINDS), issuer, {"amr": ["hwk", "swk"]})
    assert error.code == "second_factor_insufficient"


def test_oidc_refuses_an_unlisted_acr(issuer: Issuer) -> None:
    for acr in ("urn:example:mfa:strong", "urn:example:pwd", "2"):
        error = refused(adapter(issuer, ACR), issuer, {"acr": acr})
        assert error.code == "second_factor_insufficient"
        assert acr in error.reason


def test_oidc_refuses_an_unnamed_claim(issuer: Issuer) -> None:
    # Claims that look like evidence but are not the one the rule names count for nothing.
    claims = {"mfa_completed": True, "firebase": {"sign_in_provider": "phone"}, "acr": "mfa"}
    for rule in (MFA, KINDS, FIREBASE):
        error = refused(adapter(issuer, rule), issuer, claims)
        assert error.code == "second_factor_missing"


def test_oidc_refuses_with_no_configured_rule(issuer: Issuer) -> None:
    with pytest.raises(AuthConfigError, match="no second-factor evidence rule"):
        adapter(issuer, None)
    environ = {
        "SORTYARD_AUTH_OIDC_ISSUER": issuer.url,
        "SORTYARD_AUTH_OIDC_CLIENT_ID": CLIENT_ID,
    }
    with pytest.raises(AuthConfigError, match="no second-factor evidence rule"):
        open_provider(environ)
    # A rule that would accept on an undocumented claim is refused too.
    for bad in ({"rule": "amr_mfa"}, {"rule": "acr", "values": ["x"]}, {"rule": "any"}):
        with pytest.raises(AuthConfigError):
            EvidenceRule.parse(bad)


def test_oidc_refuses_a_workos_shaped_token_with_the_missing_evidence_reason(
    issuer: Issuer,
) -> None:
    # A WorkOS Connect ID token: identity claims, no amr and no acr.
    workos = {"sub": "user_01HXYZ", "email": "a@example.com", "email_verified": True}
    for rule in (MFA, KINDS, ACR):
        error = refused(adapter(issuer, rule), issuer, workos)
        assert error.code == "second_factor_missing"
        assert "no second factor is evidenced" in error.reason
        assert "second-factor claims seen: none" in error.reason


def test_oidc_entra_refuses_mfa_without_a_first_factor(issuer: Issuer) -> None:
    entra = {**MFA, "provider": "entra"}
    error = refused(adapter(issuer, entra), issuer, {"amr": ["mfa"]})
    assert "Temporary Access Pass" in error.reason
    assert flow(adapter(issuer, entra), issuer, {"amr": ["pwd", "mfa"]}).second_factor.asserted
    with pytest.raises(AuthConfigError):
        EvidenceRule.parse({**ACR, "provider": "entra"})


# The adapter verifies the token itself.


def test_oidc_refuses_a_token_it_cannot_verify(issuer: Issuer) -> None:
    provider = adapter(issuer, MFA)
    good = {"amr": ["mfa"]}
    for claims, code in (
        ({**good, "aud": "another-client"}, "audience_mismatch"),
        ({**good, "iss": "https://elsewhere.example"}, "issuer_mismatch"),
        ({**good, "exp": int(time.time()) - 3600}, "expired"),
        ({**good, "nonce": "replayed"}, "nonce_mismatch"),
        ({**good, "aud": [CLIENT_ID, "other"]}, "audience_mismatch"),
    ):
        assert refused(provider, issuer, claims).code == code
    issuer.signing_key = OTHER_KEY  # signed by a key not in the JWKS under the same kid
    assert refused(provider, issuer, good).code == "invalid_signature"
    issuer.signing_kid = "k9"  # a kid not in the JWKS, even after fetching it again
    assert refused(provider, issuer, good).code == "unknown_key"


def test_oidc_refuses_alg_none_and_hmac(issuer: Issuer) -> None:
    provider = adapter(issuer, MFA)
    now = int(time.time())
    claims = {"iss": issuer.url, "aud": CLIENT_ID, "sub": "u", "iat": now, "exp": now + 60}
    claims |= {"nonce": "n", "amr": ["mfa"]}
    for alg in ("none", "HS256"):
        token = oidc_issuer.sign(claims, alg="none").replace(
            oidc_issuer.b64(b'{"alg": "none"'), oidc_issuer.b64(f'{{"alg": "{alg}"'.encode())
        )
        with pytest.raises(AuthRefused) as caught:
            provider.verify_id_token(token, nonce="n")
        assert caught.value.code == "invalid_token"


def test_oidc_picks_up_a_rotated_key(issuer: Issuer) -> None:
    provider = adapter(issuer, MFA)
    assert flow(provider, issuer, {"amr": ["mfa"]}).second_factor.asserted
    issuer.keys.append(oidc_issuer.jwk(OTHER_KEY, "k2"))
    issuer.signing_key, issuer.signing_kid = OTHER_KEY, "k2"
    assert flow(provider, issuer, {"amr": ["mfa"]}).second_factor.asserted


def test_oidc_code_flow_is_bound_to_its_request(issuer: Issuer) -> None:
    provider = adapter(issuer, MFA, claims_request={"id_token": {"amr": None}})
    request = provider.begin(REDIRECT, STATE)
    query = {k: v[0] for k, v in parse_qs(urlsplit(request.url).query).items()}
    assert query["code_challenge_method"] == "S256"
    assert query["state"] == STATE and query["nonce"] == request.nonce
    assert query["claims"] == '{"id_token":{"amr":null}}'
    assert request.code_verifier not in request.url
    code = issuer.authorize(request.url, {"amr": ["mfa"]})
    with pytest.raises(AuthRefused) as caught:
        provider.complete(Callback(request=request, state="forged-state-value!", code=code))
    assert caught.value.code == "state_mismatch"
    # A request whose verifier is not the one the challenge was made from: the issuer refuses.
    other = dataclasses.replace(request, code_verifier="x" * 64)
    with pytest.raises(AuthRefused) as caught:
        provider.complete(Callback(request=other, state=STATE, code=code))
    assert caught.value.code == "issuer_error"
    # The code is single-use.
    with pytest.raises(AuthRefused):
        provider.complete(Callback(request=request, state=STATE, code=code))
    # A bearer token is not this adapter's.
    with pytest.raises(AuthRefused):
        provider.complete("eyJ.a.b")


def test_oidc_refuses_an_issuer_whose_discovery_names_another(issuer: Issuer) -> None:
    issuer.discovery_issuer = "https://impostor.example"
    with pytest.raises(AuthRefused) as caught:
        adapter(issuer, MFA).begin(REDIRECT, STATE)
    assert caught.value.code == "issuer_mismatch"


def test_oidc_from_environ(issuer: Issuer) -> None:
    import json

    provider = open_provider(
        {
            "SORTYARD_AUTH_OIDC_ISSUER": issuer.url,
            "SORTYARD_AUTH_OIDC_CLIENT_ID": CLIENT_ID,
            "SORTYARD_AUTH_OIDC_EVIDENCE": json.dumps(KINDS),
        }
    )
    assert isinstance(provider, OidcProvider)
    assert flow(provider, issuer, {"amr": ["pwd", "otp"]}).second_factor.asserted
    with pytest.raises(AuthConfigError):
        from_environ(
            {
                "SORTYARD_AUTH_OIDC_ISSUER": "http://idp.example",  # not https, not loopback
                "SORTYARD_AUTH_OIDC_CLIENT_ID": CLIENT_ID,
                "SORTYARD_AUTH_OIDC_EVIDENCE": json.dumps(KINDS),
            }
        )
