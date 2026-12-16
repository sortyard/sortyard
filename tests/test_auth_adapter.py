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

import contextlib
import dataclasses
import datetime as dt
import hashlib
import hmac
import io
import json
import threading
import time
import urllib.request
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
    Reauth,
    SecondFactor,
    accept,
    accept_step_up,
    discovery,
    jws,
    oidc,
    open_provider,
    require_capable,
    resolve,
    sign_in,
)
from sortyard.auth import session as auth_session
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
    callback = Callback(
        request=request, state=STATE, code=fake.authorize(request, "bob", factor="hwk")
    )
    assert sign_in(fake, callback).principal.subject == "bob"


def test_fake_adapter_binds_a_callback_code_to_its_request() -> None:
    fake = FakeProvider()
    request = fake.begin(REDIRECT, STATE)
    other = fake.begin(REDIRECT, STATE)
    for code in (
        fake.issue("bob", factor="hwk"),  # a valid bearer token is not a callback code
        fake.authorize(other, "bob", factor="hwk"),  # another sign-in's code
    ):
        with pytest.raises(AuthRefused) as caught:
            fake.complete(Callback(request=request, state=STATE, code=code))
        assert caught.value.code == "nonce_mismatch"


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

    def begin(self, redirect_uri: str, state: str, reauth: Any = None) -> Any:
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
        assert "acr" in error.reason and acr not in error.reason  # a rejected value: not repeated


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


def test_oidc_workos_refuses_every_token_under_every_rule(issuer: Issuer) -> None:
    # No claim a WorkOS token carries is evidence: not an identity claim named in a claim
    # rule, and not an amr or acr either.
    tokens = (
        {"email_verified": True, "amr": ["pwd", "otp"], "acr": "urn:example:mfa"},
        {"amr": ["mfa"], "org_id": "org_01HXYZ", "acme_mfa": "true"},
    )
    for rule in (
        MFA,
        KINDS,
        ACR,
        {"rule": "claim", "claim": "acme_mfa", "values": ["true"]},
    ):
        for claims in (*tokens, {"amr": "not a list"}):
            error = refused(adapter(issuer, {**rule, "provider": "workos"}), issuer, claims)
            assert error.code == "second_factor_missing"
            assert "WorkOS" in error.reason


@pytest.mark.parametrize(
    "name",
    [
        "email_verified", "email", "sub", "phone_number_verified", "address.country", "amr",
        "org_id", "role", "permissions",
    ],
)  # fmt: skip
@pytest.mark.parametrize("provider", ["workos", "generic", "okta"])
def test_a_claim_rule_cannot_name_an_ordinary_identity_claim(name: str, provider: str) -> None:
    # A WorkOS Connect ID token carries identity claims only; under any provider label (a
    # WorkOS issuer behind a custom domain the adapter cannot recognise included) none of them
    # is configurable as second-factor evidence.
    rule = {"rule": "claim", "claim": name, "values": ["true"], "provider": provider}
    with pytest.raises(AuthConfigError, match="ordinary identity or token claim"):
        EvidenceRule.parse(rule)


@pytest.mark.parametrize(
    "ids",
    [
        {"sub": "user_01HXYZ0123456789ABCDEFGHJK"},
        {"sid": "session_01HXYZ0123456789ABCDEFGHJK"},
        {"org_id": "org_01HXYZ0123456789ABCDEFGHJK"},
    ],
)
@pytest.mark.parametrize("provider", ["generic", "okta", "keycloak"])
def test_oidc_refuses_a_token_carrying_workos_ids_under_every_provider_label(
    issuer: Issuer, ids: dict[str, str], provider: str
) -> None:
    # A WorkOS issuer behind a custom domain whose discovery document names only that domain:
    # its tokens still carry WorkOS's own ids, and no rule accepts them.
    claims = {"amr": ["pwd", "otp", "mfa"], "acr": "urn:example:mfa", "acme_mfa": "true", **ids}
    claim = {"rule": "claim", "claim": "acme_mfa", "values": ["true"]}
    for rule in (MFA, KINDS, ACR, claim):
        error = refused(adapter(issuer, {**rule, "provider": provider}), issuer, claims)
        assert error.code == "second_factor_missing"
        assert "WorkOS" in error.reason


@pytest.mark.parametrize(
    "name",
    ["Email_Verified", "acme.email_verified", "raw_attributes.amr", "first_name", "metadata.mfa"],
)
def test_a_claim_rule_cannot_name_an_identity_claim_in_any_segment_or_case(name: str) -> None:
    with pytest.raises(AuthConfigError, match="ordinary identity or token claim"):
        EvidenceRule.parse({"rule": "claim", "claim": name, "values": ["true"]})


@pytest.mark.parametrize(
    "url", ["https://api.workos.com/sso/client_01HXYZ", "https://example.authkit.app"]
)
def test_oidc_binds_a_workos_issuer_to_the_workos_refusal(url: str) -> None:
    assert oidc.issuer_profile(url) == "workos"
    claim = {"rule": "claim", "claim": "acme_mfa", "values": ["true"]}
    for rule in (MFA, KINDS, ACR, claim, {**claim, "provider": "okta"}):
        with pytest.raises(AuthConfigError, match="must name provider 'workos'"):
            OidcProvider(issuer=url, client_id=CLIENT_ID, evidence=EvidenceRule.parse(rule))
    assert oidc.issuer_profile("https://workos.com.evil.example") is None


@pytest.mark.parametrize(
    ("member", "profile"),
    [
        ({"jwks_uri": "https://api.workos.com/sso/jwks/client_01HXYZ"}, "workos"),
        ({"token_endpoint": "https://example.authkit.app/oauth2/token"}, "workos"),
        ({"jwks_uri": "https://login.microsoftonline.com/tid/discovery/v2.0/keys"}, "entra"),
        ({"cloud_instance_name": "microsoftonline.com"}, "entra"),
        ({"msgraph_host": "graph.microsoft.com"}, "entra"),
        ({"authorization_endpoint": "https://accounts.google.com/o/oauth2/v2/auth"}, "google"),
    ],
)
def test_oidc_binds_a_custom_domain_issuer_by_its_discovery_document(
    monkeypatch: pytest.MonkeyPatch, member: dict[str, str], profile: str
) -> None:
    # A custom domain in front of a provider: the host binds nothing, the document does.
    custom = "https://login.corp.example"
    document = {
        "issuer": custom,
        "authorization_endpoint": f"{custom}/authorize",
        "token_endpoint": f"{custom}/token",
        "jwks_uri": f"{custom}/jwks",
        **member,
    }
    monkeypatch.setattr(oidc, "_http_json", lambda url, *a, **k: dict(document))
    assert oidc.issuer_profile(custom) is None
    claim = {"rule": "claim", "claim": "acme_mfa", "values": ["true"]}
    for rule in (MFA, KINDS, claim, {**KINDS, "provider": "okta"}):
        provider = OidcProvider(
            issuer=custom, client_id=CLIENT_ID, evidence=EvidenceRule.parse(rule)
        )
        with pytest.raises(AuthRefused) as caught:
            provider.begin(REDIRECT, STATE)
        assert caught.value.code == "issuer_profile_mismatch"
        assert profile in caught.value.reason
    bound = OidcProvider(
        issuer=custom,
        client_id=CLIENT_ID,
        evidence=EvidenceRule.parse({**MFA, "provider": profile}),
    )
    assert bound.begin(REDIRECT, STATE).url.startswith(document["authorization_endpoint"])


def test_oidc_entra_refuses_mfa_without_a_first_factor(issuer: Issuer) -> None:
    entra = {**MFA, "provider": "entra"}
    # A Temporary Access Pass: Entra emits mfa alone, or otp with mfa.
    for amr in (["mfa"], ["otp", "mfa"]):
        error = refused(adapter(issuer, entra), issuer, {"amr": amr})
        assert error.code == "second_factor_insufficient"
        assert "Temporary Access Pass" in error.reason
    for amr in (["pwd", "otp", "mfa"], ["fpt", "mfa"]):
        assert flow(adapter(issuer, entra), issuer, {"amr": amr}).second_factor.asserted
    assert flow(adapter(issuer, entra), issuer, {"amr": ["pwd", "mfa"]}).second_factor.asserted
    with pytest.raises(AuthConfigError):
        EvidenceRule.parse({**ACR, "provider": "entra"})


def test_oidc_named_provider_refusals_hold_under_every_rule(issuer: Issuer) -> None:
    claim = {"rule": "claim", "claim": "ext.mfa", "values": ["yes"]}
    tap = {"amr": ["otp", "mfa"], "ext": {"mfa": "yes"}, "acr": "urn:example:mfa"}
    for provider, rule, claims, code in (
        # Entra: a claim rule or rule (b) does not drop the amr requirements.
        ("entra", claim, {"ext": {"mfa": "yes"}}, "second_factor_missing"),
        ("entra", claim, {"amr": ["pwd"], "ext": {"mfa": "yes"}}, "second_factor_insufficient"),
        ("entra", claim, tap, "second_factor_insufficient"),
        ("entra", KINDS, {"amr": ["pwd", "otp"]}, "second_factor_insufficient"),
        # Google: amr with mfa whatever the rule.
        ("google", ACR, {"acr": "urn:example:mfa"}, "second_factor_missing"),
        ("google", ACR, {"acr": "urn:example:mfa", "amr": ["pwd"]}, "second_factor_insufficient"),
        ("google", KINDS, {"amr": ["pwd", "otp"]}, "second_factor_insufficient"),
        ("google", claim, {"ext": {"mfa": "yes"}}, "second_factor_missing"),
    ):
        error = refused(adapter(issuer, {**rule, "provider": provider}), issuer, claims)
        assert error.code == code, (provider, rule, claims)
    google_acr = {**ACR, "provider": "google"}
    claims = {"acr": "urn:example:mfa", "amr": ["mfa"]}
    assert flow(adapter(issuer, google_acr), issuer, claims).second_factor.asserted
    entra_claim = {**claim, "provider": "entra"}
    claims = {"amr": ["pwd", "mfa"], "ext": {"mfa": "yes"}}
    assert flow(adapter(issuer, entra_claim), issuer, claims).second_factor.asserted


GOOGLE = {"rule": "amr_mfa", "provider": "google", "source": DOCS}
WAIVER = "I114: until the app brand is verified"


def test_google_without_amr_is_refused_by_default(issuer: Issuer) -> None:
    assert refused(adapter(issuer, GOOGLE), issuer, {}).code == "second_factor_missing"
    error = refused(adapter(issuer, GOOGLE), issuer, {"amr": ["pwd"]})
    assert error.code == "second_factor_insufficient"


def test_the_deployer_waiver_accepts_google_without_amr_as_no_second_factor(
    issuer: Issuer,
) -> None:
    """Owner intent I114: with `accept_without_second_factor` set, a Google token with no
    `amr` signs in, recorded as no second factor (never as one); a token that evidences one is
    still recorded as asserted; the token's other checks still hold."""
    waived = adapter(issuer, {**GOOGLE, "accept_without_second_factor": WAIVER})
    for claims in ({}, {"amr": ["pwd"]}):
        factor = flow(waived, issuer, claims).second_factor
        assert factor == SecondFactor(False, None, factor.at, "claim", waived=WAIVER)
    factor = flow(waived, issuer, {"amr": ["pwd", "mfa"]}).second_factor
    assert factor.asserted and factor.waived is None and factor.method == "pwd+mfa"
    assert refused(waived, issuer, {"nonce": "another"}).code == "nonce_mismatch"
    assert refused(waived, issuer, {"aud": "another-client"}).code == "audience_mismatch"
    # The waiver covers absent evidence, not a token a provider refusal distrusts.
    entra = adapter(issuer, {**MFA, "provider": "entra", "accept_without_second_factor": WAIVER})
    assert refused(entra, issuer, {"amr": ["otp", "mfa"]}).code == "second_factor_insufficient"
    assert not flow(entra, issuer, {}).second_factor.asserted
    workos = {"sub": "user_01HZ3Q8V9K2M4N6P8R0T2V4X6Y"}
    assert refused(waived, issuer, workos).code == "second_factor_missing"
    assert refused(waived, issuer, {"amr": "mfa"}).code == "second_factor_insufficient"


def test_core_takes_no_second_factor_only_with_the_configured_waiver() -> None:
    """An adapter cannot waive the factor itself: core accepts an assertion of no second
    factor only when the caller passes the deployer's waiver and the reasons match."""
    reasoned = SecondFactor(False, None, None, "claim", waived=WAIVER)
    bare = an_assertion(False)
    waived = dataclasses.replace(bare, second_factor=reasoned)
    blank = dataclasses.replace(bare, second_factor=dataclasses.replace(reasoned, waived=" "))
    for assertion, waiver in (
        (waived, None),
        (waived, "another reason"),
        (bare, WAIVER),
        (blank, " "),
    ):
        with pytest.raises(AuthRefused) as caught:
            accept(assertion, waiver=waiver)
        assert caught.value.code == "second_factor_missing"
    assert accept(waived, waiver=WAIVER).second_factor == reasoned
    with pytest.raises(AuthRefused):  # a lax adapter's say-so is not the deployer's waiver
        sign_in(LaxAdapter(waived), "token")


@pytest.mark.parametrize("waiver", ["", "  ", True, 1])
def test_the_waiver_must_state_its_reason(waiver: Any) -> None:
    with pytest.raises(AuthConfigError, match="accept_without_second_factor"):
        EvidenceRule.parse({**GOOGLE, "accept_without_second_factor": waiver})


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
        # azp names this client, but the other audience is not trusted.
        ({**good, "aud": [CLIENT_ID, "other"], "azp": CLIENT_ID}, "audience_mismatch"),
        ({**good, "nbf": int(time.time()) + 3600}, "invalid_token"),
        ({**good, "nbf": "soon"}, "invalid_token"),
    ):
        assert refused(provider, issuer, claims).code == code
    # A rejected issuer or audience is not repeated: it may echo a submitted credential.
    secret = "client-SECRET-1234"
    for claims in ({**good, "iss": secret}, {**good, "aud": [CLIENT_ID, secret], "azp": CLIENT_ID}):
        error = refused(provider, issuer, claims)
        assert secret not in error.reason and secret not in str(error)
    issuer.signing_key = OTHER_KEY  # signed by a key not in the JWKS under the same kid
    assert refused(provider, issuer, good).code == "invalid_signature"
    issuer.signing_kid = "k9"  # a kid not in the JWKS, even after fetching it again
    assert refused(provider, issuer, good).code == "unknown_key"


@pytest.mark.parametrize("ops", [["encrypt", "wrapKey"], [], "verify", None])
def test_oidc_refuses_a_key_whose_key_ops_do_not_name_verify(issuer: Issuer, ops: Any) -> None:
    # The JWKS key carries the signing key's material with no `use`, its key_ops naming
    # encryption only (or malformed): it never verifies an ID token's signature.
    key: dict[str, Any] = {
        k: v for k, v in oidc_issuer.jwk(oidc_issuer.KEY, "k1").items() if k != "use"
    }
    key["key_ops"] = ops
    issuer.keys[:] = [key]
    assert refused(adapter(issuer, MFA), issuer, {"amr": ["mfa"]}).code == "unknown_key"
    issuer.keys[:] = [{**key, "key_ops": ["verify"]}]
    assert flow(adapter(issuer, MFA), issuer, {"amr": ["mfa"]}).second_factor.asserted


def test_oidc_refusal_never_repeats_an_unregistered_token_error(issuer: Issuer) -> None:
    secret = "s3cret-client-secret"
    provider = adapter(issuer, MFA, client_secret=secret)
    issuer.client_secret = secret
    issuer.token_answer = (400, {"error": f"bad credential {secret}"})
    error = refused(provider, issuer, {"amr": ["mfa"]})
    assert error.code == "issuer_error"
    assert secret not in error.reason and secret not in str(error)
    assert "bad credential" not in error.reason
    issuer.token_answer = (400, {"error": "invalid_grant"})
    assert "(invalid_grant)" in refused(provider, issuer, {"amr": ["mfa"]}).reason


@pytest.mark.parametrize("value", [["x"], {"a": 1}, 7, None])
def test_oidc_refusal_for_a_non_string_token_error_is_plain(issuer: Issuer, value: Any) -> None:
    # An array or object `error` is unhashable: it is refused as an ordinary issuer_error, the
    # HTTP error (its URL and headers) never attached as cause or context.
    provider = adapter(issuer, MFA)
    issuer.token_answer = (400, {"error": value})
    error = refused(provider, issuer, {"amr": ["mfa"]})
    assert error.code == "issuer_error" and error.reason.endswith("answered 400")
    assert error.__cause__ is None and error.__suppress_context__


def test_oidc_refusal_never_repeats_a_proxy_connect_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An https proxy that refuses the CONNECT with a reason phrase echoing a credential: the
    # refusal names the failure's kind, never the phrase.
    import socket

    secret = "s3cret-proxy-echo"
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)

    def answer() -> None:
        connection, _ = server.accept()
        with connection:
            connection.recv(65536)
            connection.sendall(f"HTTP/1.1 407 {secret}\r\nContent-Length: 0\r\n\r\n".encode())

    thread = threading.Thread(target=answer, daemon=True)
    thread.start()
    proxy = f"http://127.0.0.1:{server.getsockname()[1]}"
    for name in ("HTTPS_PROXY", "https_proxy"):
        monkeypatch.setenv(name, proxy)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    try:
        with pytest.raises(AuthRefused) as caught:
            oidc._http_json("https://issuer.example/token", {"code": secret})
    finally:
        thread.join(5)
        server.close()
    error = caught.value
    assert error.code == "issuer_unreachable"
    assert secret not in error.reason and secret not in str(error)
    assert error.__cause__ is None and error.__suppress_context__


def test_oidc_refusal_never_repeats_a_malformed_http_response(issuer: Issuer) -> None:
    secret = "s3cret-client-secret"
    provider = adapter(issuer, MFA, client_secret=secret)
    issuer.client_secret = secret
    # A status line echoing the credential (http.client.BadStatusLine carries it), and a body
    # cut short of its Content-Length (IncompleteRead): each an issuer_error naming neither.
    for raw in (
        f"HTTP/1.1 {secret}\r\n\r\n".encode(),
        f"{secret}\r\n\r\n".encode(),
        b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n{",
        f"HTTP/1.1 400 Bad\r\nContent-Length: 100\r\n\r\n{secret}".encode(),
    ):
        issuer.token_raw = raw
        error = refused(provider, issuer, {"amr": ["mfa"]})
        assert error.code == "issuer_error"
        assert secret not in error.reason and secret not in str(error)
        assert error.__cause__ is None and error.__suppress_context__


def test_oidc_refuses_deeply_nested_json_plainly(issuer: Issuer) -> None:
    # Nesting deep enough to exhaust the decoder, inside the error body's 4096 bytes and in a
    # successful answer: each an issuer_error, the RecursionError and HTTP error never attached.
    provider = adapter(issuer, MFA)
    nested = b"[" * 4000
    for status in ("400 Bad", "200 OK"):
        issuer.token_raw = (
            f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(nested)}\r\n\r\n"
        ).encode() + nested
        error = refused(provider, issuer, {"amr": ["mfa"]})
        assert error.code == "issuer_error"
        assert error.__cause__ is None and error.__suppress_context__


@pytest.mark.parametrize("target", ["https://[s3cret-client-secret/", "//[s3cret-client-secret"])
def test_oidc_refuses_a_malformed_redirect_target_plainly(issuer: Issuer, target: str) -> None:
    # urllib's parse of a malformed authority raises a ValueError; the refusal names neither the
    # target nor carries the response, for the token request and for a followed GET alike.
    secret = "s3cret-client-secret"
    issuer.client_secret = secret
    issuer.token_redirect = target
    error = refused(adapter(issuer, MFA, client_secret=secret), issuer, {"amr": ["mfa"]})
    assert error.code == "issuer_error" and "redirected a token request" in error.reason
    assert secret not in str(error) and error.__context__ is None
    issuer.token_redirect, issuer.client_secret = None, None
    issuer.jwks_redirect = target
    error = refused(adapter(issuer, MFA), issuer, {"amr": ["mfa"]})
    assert error.code == "issuer_error" and "malformed URL" in error.reason
    assert secret not in str(error) and error.__context__ is None


def test_oidc_refuses_alg_none_and_hmac(issuer: Issuer) -> None:
    provider = adapter(issuer, MFA)
    now = int(time.time())
    claims = {"iss": issuer.url, "aud": CLIENT_ID, "sub": "u", "iat": now, "exp": now + 60}
    claims |= {"nonce": "n", "amr": ["mfa"]}
    unsigned = oidc_issuer.sign(claims, alg="none")
    # HS256 keyed with the issuer's public key: the classic algorithm confusion.
    header = oidc_issuer.b64(json.dumps({"alg": "HS256", "kid": "k1", "typ": "JWT"}).encode())
    body = oidc_issuer.b64(json.dumps(claims).encode())
    secret = oidc_issuer.jwk(oidc_issuer.KEY, "k1")["n"].encode()
    mac = hmac.new(secret, f"{header}.{body}".encode(), hashlib.sha256).digest()
    hs256 = f"{header}.{body}.{oidc_issuer.b64(mac)}"
    for alg, token in (("none", unsigned), ("HS256", hs256)):
        assert jws.decode_unverified(token)[0]["alg"] == alg  # a well-formed header
        with pytest.raises(AuthRefused) as caught:
            provider.verify_id_token(token, nonce="n")
        assert caught.value.code == "invalid_token"
        assert f"token algorithm {alg!r} is not allowed" in caught.value.reason


def test_oidc_refuses_unusable_timestamps(issuer: Issuer) -> None:
    provider = adapter(issuer, MFA)
    now = int(time.time())
    base = {"iss": issuer.url, "aud": CLIENT_ID, "sub": "u", "iat": now, "exp": now + 60}
    base |= {"nonce": "n", "amr": ["mfa"]}
    for override in (
        {"exp": float("inf")},
        {"exp": 10**400},
        {"exp": 10**30},
        {"iat": float("-inf")},
        {"nbf": float("nan")},
        {"auth_time": 10**30},
        {"auth_time": float("inf")},
    ):
        token = oidc_issuer.sign({**base, **override})
        with pytest.raises(AuthRefused) as caught:
            provider.verify_id_token(token, nonce="n")
        assert caught.value.code == "invalid_token", override


def test_oidc_trusts_only_configured_additional_audiences(issuer: Issuer) -> None:
    claims = {"amr": ["mfa"], "aud": [CLIENT_ID, "api.example"], "azp": CLIENT_ID}
    assert refused(adapter(issuer, MFA), issuer, claims).code == "audience_mismatch"
    trusting = adapter(issuer, MFA, trusted_audiences=("api.example",))
    assert flow(trusting, issuer, claims).second_factor.asserted
    environ = {
        "SORTYARD_AUTH_OIDC_ISSUER": issuer.url,
        "SORTYARD_AUTH_OIDC_CLIENT_ID": CLIENT_ID,
        "SORTYARD_AUTH_OIDC_EVIDENCE": json.dumps(MFA),
        "SORTYARD_AUTH_OIDC_TRUSTED_AUDIENCES": "api.example other.example",
    }
    assert from_environ(environ).trusted_audiences == ("api.example", "other.example")


def test_oidc_drops_signing_keys_the_issuer_removed(issuer: Issuer) -> None:
    offset = [0.0]
    provider = adapter(issuer, MFA, clock=lambda: time.time() + offset[0])
    now = int(time.time())
    claims = {"iss": issuer.url, "aud": CLIENT_ID, "sub": "u", "iat": now}
    claims |= {"exp": now + 3 * int(oidc.JWKS_TTL), "nonce": "n", "amr": ["mfa"]}
    token = oidc_issuer.sign(claims)
    assert provider.verify_id_token(token, nonce="n").second_factor.asserted
    issuer.keys[:] = [oidc_issuer.jwk(OTHER_KEY, "k2")]  # the issuer retires k1
    offset[0] = oidc.JWKS_TTL - 60
    assert provider.verify_id_token(token, nonce="n").second_factor.asserted  # still cached
    offset[0] = oidc.JWKS_TTL + 1
    with pytest.raises(AuthRefused) as caught:
        provider.verify_id_token(token, nonce="n")
    assert caught.value.code == "unknown_key"


def test_oidc_follows_an_issuer_that_moves_its_jwks(issuer: Issuer) -> None:
    offset = [0.0]
    provider = adapter(issuer, MFA, clock=lambda: time.time() + offset[0])
    now = int(time.time())
    claims = {"iss": issuer.url, "aud": CLIENT_ID, "sub": "u", "iat": now}
    claims |= {"exp": now + 3 * int(oidc.JWKS_TTL), "nonce": "n", "amr": ["mfa"]}
    old = oidc_issuer.sign(claims)
    assert provider.verify_id_token(old, nonce="n").second_factor.asserted
    # The issuer moves its JWKS and retires k1; the old URL still serves k1.
    issuer.jwks_moved_to = "/keys/v2"
    issuer.keys[:] = [oidc_issuer.jwk(OTHER_KEY, "k2")]
    # A token under the new key: the key refresh reads discovery again, so finds the new URL.
    new = oidc_issuer.sign(claims, OTHER_KEY, "k2")
    assert provider.verify_id_token(new, nonce="n").second_factor.asserted
    assert ("GET", "/keys/v2", None) in issuer.hits
    # Past the TTL, the old URL is never read again: k1 no longer verifies.
    offset[0] = max(oidc.JWKS_TTL, oidc.DISCOVERY_TTL) + 1
    issuer.hits.clear()
    with pytest.raises(AuthRefused) as caught:
        provider.verify_id_token(old, nonce="n")
    assert caught.value.code == "unknown_key"
    assert ("GET", "/jwks", None) not in issuer.hits


def test_oidc_drops_cached_keys_when_discovery_names_another_jwks_uri(issuer: Issuer) -> None:
    provider = adapter(issuer, MFA)
    now = int(time.time())
    claims = {"iss": issuer.url, "aud": CLIENT_ID, "sub": "u", "iat": now}
    claims |= {"exp": now + 600, "nonce": "n", "amr": ["mfa"]}
    old = oidc_issuer.sign(claims)
    assert provider.verify_id_token(old, nonce="n").second_factor.asserted  # k1 cached
    # The issuer moves its JWKS and retires k1; the old URL still serves k1.
    issuer.jwks_moved_to = "/keys/v2"
    issuer.keys[:] = [oidc_issuer.jwk(OTHER_KEY, "k2")]
    # Discovery is re-read (a sign-in's begin past its TTL, say) before the keys' TTL ends:
    # the keys fetched from the superseded URI no longer verify anything.
    assert provider.discovery(refresh=True)["jwks_uri"] == f"{issuer.url}/keys/v2"
    issuer.hits.clear()
    with pytest.raises(AuthRefused) as caught:
        provider.verify_id_token(old, nonce="n")
    assert caught.value.code == "unknown_key"
    assert ("GET", "/keys/v2", None) in issuer.hits
    assert ("GET", "/jwks", None) not in issuer.hits


def test_oidc_key_fetch_in_flight_cannot_outlive_a_jwks_uri_change(
    issuer: Issuer, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = adapter(issuer, MFA)
    now = int(time.time())
    claims = {"iss": issuer.url, "aud": CLIENT_ID, "sub": "u", "iat": now}
    claims |= {"exp": now + 600, "nonce": "n", "amr": ["mfa"]}
    old = oidc_issuer.sign(claims)
    fetch = oidc._http_json
    mover: list[threading.Thread] = []

    def racing(url: str, *args: Any, **kwargs: Any) -> Any:
        answer = fetch(url, *args, **kwargs)
        if url.endswith("/jwks") and not mover:
            # The old keys are fetched; before they are installed, the issuer moves its JWKS
            # and another sign-in re-reads discovery. That update waits for the fetch in
            # flight, so it lands after the old keys, never before them.
            issuer.jwks_moved_to = "/keys/v2"
            issuer.keys[:] = [oidc_issuer.jwk(OTHER_KEY, "k2")]
            mover.append(threading.Thread(target=provider.discovery, kwargs={"refresh": True}))
            mover[0].start()
            mover[0].join(timeout=0.5)
            assert mover[0].is_alive(), "discovery changed while a key fetch was in flight"
        return answer

    monkeypatch.setattr(oidc, "_http_json", racing)
    assert provider.verify_id_token(old, nonce="n").second_factor.asserted  # fetched pre-move
    mover[0].join(timeout=10)
    assert not mover[0].is_alive()
    # The move landed after the old keys did, and dropped them: k1 verifies nothing now.
    assert provider._keys is None and provider._keys_uri is None
    issuer.hits.clear()
    with pytest.raises(AuthRefused) as caught:
        provider.verify_id_token(old, nonce="n")
    assert caught.value.code == "unknown_key"
    assert ("GET", "/jwks", None) not in issuer.hits


def test_oidc_signature_check_in_flight_cannot_outlive_a_key_retirement(
    issuer: Issuer, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = adapter(issuer, MFA)
    now = int(time.time())
    claims = {"iss": issuer.url, "aud": CLIENT_ID, "sub": "u", "iat": now}
    claims |= {"exp": now + 600, "nonce": "n", "amr": ["mfa"]}
    old = oidc_issuer.sign(claims)
    verify = jws.verify
    mover: list[threading.Thread] = []

    def racing(*args: Any, **kwargs: Any) -> Any:
        if not mover:
            # The keys are read; before the signature is checked, the issuer moves its JWKS
            # and another sign-in re-reads discovery, retiring k1. That update waits for the
            # check in flight: k1 was current for the whole of it.
            issuer.jwks_moved_to = "/keys/v2"
            issuer.keys[:] = [oidc_issuer.jwk(OTHER_KEY, "k2")]
            mover.append(threading.Thread(target=provider.discovery, kwargs={"refresh": True}))
            mover[0].start()
            mover[0].join(timeout=0.5)
            assert mover[0].is_alive(), "a key was retired during a signature check"
        return verify(*args, **kwargs)

    monkeypatch.setattr(jws, "verify", racing)
    assert provider.verify_id_token(old, nonce="n").second_factor.asserted
    mover[0].join(timeout=10)
    assert not mover[0].is_alive()
    assert provider._keys is None and provider._keys_uri is None
    with pytest.raises(AuthRefused) as caught:
        provider.verify_id_token(old, nonce="n")
    assert caught.value.code == "unknown_key"


def test_oidc_assertion_in_flight_cannot_outlive_a_key_retirement(
    issuer: Issuer, monkeypatch: pytest.MonkeyPatch
) -> None:
    checked: list[bool] = []
    mover: list[threading.Thread] = []
    provider: oidc.OidcProvider

    def clock() -> float:
        if checked and not mover:
            # The signature is checked; before the claims are, the issuer moves its JWKS and
            # another sign-in re-reads discovery, retiring k1. That update waits until the
            # assertion is made: k1 was current until it was returned.
            issuer.jwks_moved_to = "/keys/v2"
            issuer.keys[:] = [oidc_issuer.jwk(OTHER_KEY, "k2")]
            mover.append(threading.Thread(target=provider.discovery, kwargs={"refresh": True}))
            mover[0].start()
            mover[0].join(timeout=0.5)
            assert mover[0].is_alive(), "a key was retired while its assertion was being made"
        return time.time()

    provider = adapter(issuer, MFA, clock=clock)
    now = int(time.time())
    claims = {"iss": issuer.url, "aud": CLIENT_ID, "sub": "u", "iat": now}
    claims |= {"exp": now + 600, "nonce": "n", "amr": ["mfa"]}
    old = oidc_issuer.sign(claims)
    verify = jws.verify

    def verified(*args: Any, **kwargs: Any) -> Any:
        answer = verify(*args, **kwargs)
        checked.append(True)
        return answer

    monkeypatch.setattr(jws, "verify", verified)
    assert provider.verify_id_token(old, nonce="n").second_factor.asserted
    mover[0].join(timeout=10)
    assert not mover[0].is_alive()
    assert provider._keys is None and provider._keys_uri is None
    with pytest.raises(AuthRefused) as caught:
        provider.verify_id_token(old, nonce="n")
    assert caught.value.code == "unknown_key"


def test_oidc_rereads_discovery_after_its_ttl(issuer: Issuer) -> None:
    offset = [0.0]
    provider = adapter(issuer, MFA, clock=lambda: time.time() + offset[0])
    assert provider.discovery()["jwks_uri"] == f"{issuer.url}/jwks"
    issuer.jwks_moved_to = "/keys/v2"
    offset[0] = oidc.DISCOVERY_TTL - 60
    assert provider.discovery()["jwks_uri"] == f"{issuer.url}/jwks"  # still cached
    offset[0] = oidc.DISCOVERY_TTL + 1
    assert provider.discovery()["jwks_uri"] == f"{issuer.url}/keys/v2"


def test_oidc_refuses_an_insecure_redirect(issuer: Issuer) -> None:
    handler = oidc._SecureRedirects()
    for start, target in (
        ("https://idp.example/jwks", "http://idp.example/jwks"),
        ("https://idp.example/jwks", "http://127.0.0.1/jwks"),  # loopback, still a downgrade
        ("http://127.0.0.1/jwks", "http://idp.example/jwks"),
        ("https://idp.example/jwks", "ftp://idp.example/jwks"),
    ):
        request = urllib.request.Request(start)
        with pytest.raises(AuthRefused) as caught:
            handler.redirect_request(request, io.BytesIO(), 302, "Found", {}, target)
        assert caught.value.code == "issuer_error"
    request = urllib.request.Request("https://idp.example/jwks")
    followed = handler.redirect_request(
        request, io.BytesIO(), 302, "Found", {}, "https://keys.example/"
    )
    assert followed is not None and followed.full_url == "https://keys.example/"
    # Through the adapter: the local issuer's JWKS redirects to plain http off loopback.
    issuer.jwks_redirect = "http://keys.example/jwks"
    error = refused(adapter(issuer, MFA), issuer, {"amr": ["mfa"]})
    assert error.code == "issuer_error" and "redirect" in error.reason


@pytest.mark.parametrize(
    ("advertised", "how"),
    [
        (None, "basic"),  # not advertised: the OIDC default, client_secret_basic
        (["client_secret_basic", "client_secret_post"], "basic"),
        (["client_secret_post"], "post"),
    ],
)
def test_oidc_authenticates_a_confidential_client_as_advertised(
    issuer: Issuer, advertised: list[str] | None, how: str
) -> None:
    secret = "s3cret:with&odd=chars"
    issuer.client_secret, issuer.auth_methods = secret, advertised
    provider = adapter(issuer, MFA, client_secret=secret)
    assert flow(provider, issuer, {"amr": ["mfa"]}).second_factor.asserted
    sent = issuer.token_requests[-1]
    if how == "basic":
        assert sent["authorization"].startswith("Basic ") and "client_secret" not in sent
    else:
        assert sent["client_secret"] == secret and not sent["authorization"]


def test_oidc_never_sends_plain_http_through_a_proxy(
    issuer: Issuer, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An environment proxy (here a second local issuer, recording every request) must see none
    # of a plain-http loopback flow: not its discovery, keys, code, verifier or client secret.
    with oidc_issuer.serve() as proxy:
        for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
            monkeypatch.setenv(name, proxy.url)
        for name in ("NO_PROXY", "no_proxy"):
            monkeypatch.delenv(name, raising=False)
        issuer.client_secret = "s3cret"
        provider = adapter(issuer, MFA, client_secret="s3cret")
        assert flow(provider, issuer, {"amr": ["mfa"]}).second_factor.asserted
        assert proxy.hits == []
    # An https proxy, a CONNECT tunnel with TLS end to end, is still honoured for https.
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    monkeypatch.setenv("https_proxy", "http://proxy.example:3128")
    assert oidc._proxies() == {"https": "http://proxy.example:3128"}


def test_oidc_redirect_never_carries_proxy_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An authenticated https proxy: urllib adds its credentials to the request's headers. A
    # redirect to a host NO_PROXY names goes direct, and must not carry them there.
    monkeypatch.setenv("NO_PROXY", "keys.example")
    monkeypatch.setenv("no_proxy", "keys.example")
    proxied = urllib.request.ProxyHandler({"https": "http://user:pass@proxy.example:3128"})
    request = urllib.request.Request("https://idp.example/jwks")
    proxied.proxy_open(request, "http://user:pass@proxy.example:3128", "https")
    assert request.has_header("Proxy-authorization")
    followed = oidc._SecureRedirects().redirect_request(
        request, io.BytesIO(), 302, "Found", {}, "https://keys.example/jwks"
    )
    assert followed is not None
    assert not any(name.lower() == "proxy-authorization" for name, _ in followed.header_items())
    # A redirect that goes through the proxy again is authenticated to it afresh.
    onward = oidc._SecureRedirects().redirect_request(
        request, io.BytesIO(), 302, "Found", {}, "https://idp.example/v2/jwks"
    )
    assert onward is not None
    proxied.proxy_open(onward, "http://user:pass@proxy.example:3128", "https")
    assert onward.has_header("Proxy-authorization")


@pytest.mark.parametrize("scheme", ["https", "HTTPS", "socks5"])
def test_oidc_refuses_a_proxy_url_urllib_cannot_reach_securely(
    scheme: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # urllib speaks to a proxy only in plain http: an https:// proxy URL would get a plaintext
    # CONNECT carrying its Basic credentials. It is refused before any connection is made, and
    # the refusal repeats neither the URL nor its credentials.
    import socket

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    server.setblocking(False)
    proxy = f"{scheme}://user:s3cret-proxy@127.0.0.1:{server.getsockname()[1]}"
    for name in ("HTTPS_PROXY", "https_proxy"):
        monkeypatch.setenv(name, proxy)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    try:
        with pytest.raises(AuthRefused) as refused:
            oidc._http_json("https://idp.example/.well-known/openid-configuration")
        assert refused.value.code == "issuer_unreachable"
        assert "s3cret-proxy" not in str(refused.value) and "user" not in str(refused.value)
        assert refused.value.__cause__ is None and refused.value.__context__ is None
        with pytest.raises(BlockingIOError):
            server.accept()
    finally:
        server.close()
    # A plain http:// proxy URL, or one with no scheme, is used as before.
    for url in ("http://user:pw@proxy.example:3128", "proxy.example:3128"):
        monkeypatch.setenv("HTTPS_PROXY", url)
        monkeypatch.setenv("https_proxy", url)
        assert oidc._proxies() == {"https": url}


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_oidc_never_follows_a_token_endpoint_redirect(issuer: Issuer, status: int) -> None:
    # Another origin (here a second local issuer, another port) must see no client secret.
    with oidc_issuer.serve() as elsewhere:
        issuer.client_secret = "s3cret"
        issuer.token_redirect, issuer.token_redirect_status = f"{elsewhere.url}/token", status
        error = refused(adapter(issuer, MFA, client_secret="s3cret"), issuer, {"amr": ["mfa"]})
        assert error.code == "issuer_error"
        assert elsewhere.hits == []
    handler = oidc._SecureRedirects()
    request = urllib.request.Request("https://idp.example/token")
    request.add_unredirected_header("Authorization", "Basic eDp5")
    with pytest.raises(AuthRefused):
        handler.redirect_request(request, io.BytesIO(), 302, "Found", {}, "https://other.example/")


def test_oidc_refuses_plain_http_endpoints_from_an_https_issuer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    https_issuer = "https://idp.example"
    good = {
        "issuer": https_issuer,
        "authorization_endpoint": f"{https_issuer}/authorize",
        "token_endpoint": f"{https_issuer}/token",
        "jwks_uri": f"{https_issuer}/jwks",
    }
    for name in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
        document = {**good, name: "http://127.0.0.1:8080/" + name}
        monkeypatch.setattr(oidc, "_http_json", lambda url, *a, d=document, **k: d)
        provider = OidcProvider(
            issuer=https_issuer, client_id=CLIENT_ID, evidence=EvidenceRule.parse(MFA)
        )
        with pytest.raises(AuthRefused) as caught:
            provider.discovery()
        assert caught.value.code == "issuer_error" and name in caught.value.reason
    monkeypatch.setattr(oidc, "_http_json", lambda url, *a, **k: dict(good))
    provider = OidcProvider(
        issuer=https_issuer, client_id=CLIENT_ID, evidence=EvidenceRule.parse(MFA)
    )
    assert provider.discovery()["token_endpoint"] == good["token_endpoint"]


@pytest.mark.parametrize(
    ("url", "profile"),
    [
        ("https://login.microsoftonline.com/tenant-id/v2.0", "entra"),
        ("https://login.microsoftonline.us/tenant-id/v2.0", "entra"),
        ("https://sts.windows.net/tenant-id/", "entra"),
        ("https://contoso.ciamlogin.com/tenant-id/v2.0", "entra"),
        ("https://LOGIN.MicrosoftOnline.com./tenant-id/v2.0", "entra"),
        ("https://accounts.google.com", "google"),
    ],
)
def test_oidc_binds_entra_and_google_issuers_to_their_provider(url: str, profile: str) -> None:
    assert oidc.issuer_profile(url) == profile
    for rule in (
        MFA,
        KINDS,
        FIREBASE,
        {**MFA, "provider": "generic"},
        {**KINDS, "provider": "okta"},
    ):
        with pytest.raises(AuthConfigError, match=f"must name provider '{profile}'"):
            OidcProvider(issuer=url, client_id=CLIENT_ID, evidence=EvidenceRule.parse(rule))
    bound = OidcProvider(
        issuer=url,
        client_id=CLIENT_ID,
        evidence=EvidenceRule.parse({**MFA, "provider": profile}),
    )
    assert bound.evidence is not None and bound.evidence.provider == profile
    assert oidc.issuer_profile("https://idp.example") is None
    assert oidc.issuer_profile("https://login.microsoftonline.com.evil.example") is None


def test_oidc_refuses_a_client_authentication_it_cannot_speak(issuer: Issuer) -> None:
    issuer.client_secret, issuer.auth_methods = "s3cret", ["private_key_jwt"]
    error = refused(adapter(issuer, MFA, client_secret="s3cret"), issuer, {"amr": ["mfa"]})
    assert error.code == "issuer_error" and "private_key_jwt" in error.reason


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


def test_oidc_refusal_never_repeats_an_unregistered_callback_error(issuer: Issuer) -> None:
    provider = adapter(issuer, MFA)
    request = provider.begin(REDIRECT, STATE)
    code = issuer.authorize(request.url, {"amr": ["mfa"]})
    for text in (f"code={code}", f"bad {code}", code):
        with pytest.raises(AuthRefused) as caught:
            provider.complete(Callback(request=request, state=STATE, error=text))
        assert caught.value.code == "issuer_refused"
        assert code not in caught.value.reason and code not in str(caught.value)
    with pytest.raises(AuthRefused) as caught:
        provider.complete(Callback(request=request, state=STATE, error="access_denied"))
    assert "access_denied" in caught.value.reason


def test_a_claim_rule_cannot_name_a_registered_token_claim() -> None:
    for claim in ("act", "act.sub", "scope", "client_id", "cnf", "may_act", "typ"):
        with pytest.raises(AuthConfigError):
            EvidenceRule.parse(
                {"rule": "claim", "provider": "workos", "claim": claim, "values": ["x"]}
            )


def test_oidc_refusal_never_repeats_an_unverified_header_secret(issuer: Issuer) -> None:
    # A token endpoint may echo a submitted credential into the ID token's header: neither an
    # unregistered alg nor any kid is repeated in the refusal.
    provider = adapter(issuer, MFA)
    now = int(time.time())
    claims = {"iss": issuer.url, "aud": CLIENT_ID, "sub": "u", "iat": now, "exp": now + 60}
    claims |= {"nonce": "n", "amr": ["mfa"]}
    secret = "auth-code-SECRET-1234"
    body = oidc_issuer.b64(json.dumps(claims).encode())
    for header in ({"alg": secret, "kid": "k1"}, {"alg": "RS256", "kid": secret}):
        encoded = oidc_issuer.b64(json.dumps(header).encode())
        with pytest.raises(AuthRefused) as caught:
            provider.verify_id_token(f"{encoded}.{body}.{oidc_issuer.b64(b'x')}", nonce="n")
        assert secret not in caught.value.reason
        assert secret not in str(caught.value)


def test_an_evidence_refusal_never_repeats_a_rejected_claim_value() -> None:
    # A signed amr, acr or custom claim may echo a submitted credential: a refusal names only
    # registered amr methods and never the rejected acr or claim value.
    secret = "client-SECRET-1234"
    src = "https://example.test/docs"
    cases: list[tuple[dict[str, Any], dict[str, Any]]] = [
        ({"rule": "amr_mfa", "source": src}, {"amr": ["pwd", secret]}),
        ({"rule": "amr_factor_kinds"}, {"amr": ["otp", secret]}),
        ({"rule": "amr_mfa", "provider": "google", "source": src}, {"amr": [secret]}),
        ({"rule": "amr_mfa", "provider": "entra", "source": src}, {"amr": ["mfa", secret]}),
        ({"rule": "acr", "source": src, "values": ["phr"]}, {"acr": secret}),
        ({"rule": "claim", "claim": "ext.mfa", "values": ["yes"]}, {"ext": {"mfa": secret}}),
        ({"rule": "claim", "claim": "ext.mfa", "values": ["yes"]}, {"ext": {"mfa": [secret]}}),
    ]
    for rule, claims in cases:
        with pytest.raises(AuthRefused) as caught:
            EvidenceRule.parse(rule).evaluate(claims)
        assert secret not in caught.value.reason and secret not in str(caught.value)
    with pytest.raises(AuthRefused) as caught:
        EvidenceRule.parse({"rule": "amr_mfa", "source": src}).evaluate({"amr": ["pwd", secret]})
    assert "['pwd'] (and 1 unregistered method(s))" in caught.value.reason


def test_oidc_refusal_never_repeats_discovery_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    # Discovery is re-read after a code is redeemed (an unknown kid): an issuer could fill its
    # issuer, endpoints or auth methods with that code. No refusal repeats any of them.
    secret = "s3cret-redeemed-code"
    https_issuer = "https://idp.example"
    good: dict[str, Any] = {
        "issuer": https_issuer,
        "authorization_endpoint": f"{https_issuer}/authorize",
        "token_endpoint": f"{https_issuer}/token",
        "jwks_uri": f"{https_issuer}/jwks",
    }
    documents = [
        {**good, "issuer": f"https://{secret}.example"},
        {**good, "token_endpoint": f"http://{secret}.example/token"},
        {**good, "jwks_uri": f"ftp://{secret}/jwks"},
        {**good, "authorization_endpoint": f"http://127.0.0.1/{secret}"},
        # Authorities urllib cannot parse: its ValueError would repeat the URL's text.
        {**good, "jwks_uri": f"https://[{secret}]/jwks"},
        {**good, "token_endpoint": f"https://[{secret}]/token"},
        {**good, "userinfo_endpoint": f"https://[{secret}]/userinfo"},
        {**good, "end_session_endpoint": f"https://idp\uff03{secret}.example/"},
    ]
    for document in documents:
        monkeypatch.setattr(oidc, "_http_json", lambda url, *a, d=document, **k: d)
        provider = OidcProvider(
            issuer=https_issuer, client_id=CLIENT_ID, evidence=EvidenceRule.parse(MFA)
        )
        with pytest.raises(AuthRefused) as caught:
            provider.discovery()
        assert secret not in str(caught.value)
        assert caught.value.__cause__ is None and caught.value.__context__ is None
    # Auth methods the adapter cannot speak: refused without listing them.
    document = {**good, "token_endpoint_auth_methods_supported": [secret]}
    monkeypatch.setattr(oidc, "_http_json", lambda url, *a, **k: dict(document))
    provider = OidcProvider(
        issuer=https_issuer, client_id=CLIENT_ID, evidence=EvidenceRule.parse(MFA),
        client_secret="cs",
    )  # fmt: skip
    request = provider.begin(REDIRECT, STATE)
    with pytest.raises(AuthRefused) as caught:
        provider.complete(Callback(request=request, state=STATE, code="c"))
    assert caught.value.code == "issuer_error" and secret not in str(caught.value)
    # An issuer URL (or a redirect target) urllib cannot parse is refused without its text.
    monkeypatch.undo()
    for url in (f"https://[{secret}]/jwks", f"https://idp\uff03{secret}.example/"):
        with pytest.raises(AuthRefused) as caught:
            oidc._http_json(url)
        assert secret not in str(caught.value)
        assert caught.value.__cause__ is None and caught.value.__context__ is None
        with pytest.raises(AuthRefused) as caught:
            oidc._SecureRedirects().redirect_request(
                urllib.request.Request(f"{https_issuer}/jwks"), io.BytesIO(), 302, "Found", {}, url
            )
        assert secret not in str(caught.value)
        assert caught.value.__cause__ is None and caught.value.__context__ is None


def test_oidc_refusal_never_repeats_a_discovered_endpoint_url(issuer: Issuer) -> None:
    # A discovered endpoint that fails (here the JWKS, after the code was redeemed) is named by
    # its role, never its URL, which the issuer could fill with the redeemed code.
    secret = "s3cret-redeemed-code"
    issuer.jwks_moved_to = f"/gone?{secret}"  # answers 404: no route has that path
    error = refused(adapter(issuer, MFA), issuer, {"amr": ["mfa"]})
    assert error.code == "issuer_error" and "JWKS" in error.reason
    assert secret not in str(error)


def test_oidc_redirect_body_is_never_read(monkeypatch: pytest.MonkeyPatch) -> None:
    # A redirect announcing a body far past MAX_BODY, and never finishing it: the redirect is
    # followed without reading that body, so the fetch neither stalls nor buffers it.
    import socket

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(4)
    server.settimeout(0.05)  # the accept loop looks at `done` between waits
    port = server.getsockname()[1]
    done = threading.Event()
    seen: list[str] = []  # the path of each request, in the order they came
    held: list[socket.socket] = []  # every connection accepted, shut at the end
    threads: list[threading.Thread] = []

    def request_path(connection: socket.socket) -> str:
        """The path of the request on `connection`, read up to the end of its head."""
        head = b""
        while b"\r\n\r\n" not in head and len(head) < 65536:
            chunk = connection.recv(65536)
            if not chunk:
                break
            head += chunk
        line = head.split(b"\r\n", 1)[0].decode(errors="replace").split(" ")
        return line[1] if len(line) == 3 and line[0] == "GET" else f"unreadable: {line}"

    def redirect(connection: socket.socket) -> None:
        # Sent from its own thread: a client that rightly leaves the body unread lets the
        # socket buffers fill, and this send then blocks until the connection is shut.
        with contextlib.suppress(OSError):
            connection.sendall(
                (
                    f"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:{port}/second\r\n"
                    f"Content-Length: {100 * oidc.MAX_BODY}\r\n\r\n"
                ).encode()
                + b"x" * (oidc.MAX_BODY + 1)
            )

    def answer() -> None:
        while not done.is_set():
            try:
                connection, _ = server.accept()
            except TimeoutError:
                continue
            except OSError:
                return  # the listening socket was closed
            connection.settimeout(None)
            held.append(connection)
            with contextlib.suppress(OSError):
                path = request_path(connection)
                seen.append(path)
                if path == "/first":
                    sender = threading.Thread(target=redirect, args=(connection,), daemon=True)
                    threads.append(sender)
                    sender.start()  # the rest of the body never comes
                elif path == "/second":
                    body = b'{"keys": []}'
                    connection.sendall(
                        f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body
                    )
                else:
                    connection.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")

    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(oidc, "TIMEOUT", 3.0)
    thread = threading.Thread(target=answer, daemon=True)
    thread.start()
    try:
        assert oidc._http_json(f"http://127.0.0.1:{port}/first") == {"keys": []}
        assert seen == ["/first", "/second"]  # the redirect was followed, once
    finally:
        done.set()
        thread.join(5)
        for connection in held:
            with contextlib.suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)
            connection.close()
        for sender in threads:
            sender.join(5)
        server.close()
    # Nothing of the fake outlives the test, whatever the fetch did.
    assert not thread.is_alive() and not any(sender.is_alive() for sender in threads)


# Step-up (sy-step-up-signin; SY-DEC-042 (4).5): Reauth, at_source and accept_step_up.

STEP_UP_ACR = "urn:example:step-up"
STEP_UP_POLICY = "https://issuer.example/policies/step-up"
MFA_STEP_UP = {**MFA, "step_up": {"acr": STEP_UP_ACR, "policy": STEP_UP_POLICY}}


def stepped(fake: FakeProvider, reauth: Reauth, subject: str = "alice") -> Assertion:
    request = fake.begin(REDIRECT, STATE, reauth)
    code = fake.authorize(request, subject, factor="totp")
    return sign_in(fake, Callback(request=request, state=STATE, code=code))


def test_case_1_the_fake_honours_reauth_with_a_fresh_factor() -> None:
    fake = FakeProvider()
    requested = dt.datetime.now(dt.UTC).replace(microsecond=0)
    reauth = Reauth(dt.timedelta(minutes=5), requested)
    request = fake.begin(REDIRECT, STATE, reauth)
    query = parse_qs(urlsplit(request.url).query)
    assert query["prompt"] == ["login"] and query["max_age"] == ["300"]
    assertion = stepped(fake, reauth)
    factor = assertion.second_factor
    assert factor.at is not None and factor.at >= requested
    assert factor.at_source == "factor"
    assert accept_step_up(assertion, reauth) is assertion


def test_case_2_a_fake_ignoring_reauth_is_refused_as_step_up_but_signs_in() -> None:
    fake = FakeProvider(ignore_reauth=True)
    reauth = Reauth(dt.timedelta(minutes=5), dt.datetime.now(dt.UTC))
    request = fake.begin(REDIRECT, STATE, reauth)
    code = fake.authorize(request, "alice", factor="totp")
    assertion = sign_in(fake, Callback(request=request, state=STATE, code=code))
    assert assertion.second_factor.at is not None
    assert assertion.second_factor.at < reauth.requested_at
    with pytest.raises(AuthRefused) as caught:
        accept_step_up(assertion, reauth)
    assert caught.value.code == "step_up_refused"
    # The same assertion still starts an ordinary sign-in.
    assert auth_session.accept(assertion) is assertion


def test_the_fake_omitting_auth_time_or_on_a_remembered_device_is_no_step_up() -> None:
    reauth = Reauth(dt.timedelta(minutes=5), dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1))
    for fake, source in (
        (FakeProvider(omit_auth_time=True), "issued_at"),
        (FakeProvider(remembered_device=True), "auth_time"),
    ):
        assertion = stepped(fake, reauth)
        assert assertion.second_factor.at_source == source
        with pytest.raises(AuthRefused) as caught:
            accept_step_up(assertion, reauth)
        assert caught.value.code == "step_up_refused"
    # An ordinary sign-in is not step-up evidence either.
    fake = FakeProvider()
    ordinary = sign_in(fake, fake.issue("alice", factor="totp"))
    assert ordinary.second_factor.at_source == "auth_time"
    # Nor can a fake with no step-up rule begin one.
    with pytest.raises(AuthRefused) as unavailable:
        FakeProvider(step_up=False).begin(REDIRECT, STATE, reauth)
    assert unavailable.value.code == "step_up_unavailable"


def test_case_3_oidc_begin_with_reauth_asks_for_a_fresh_step_up(issuer: Issuer) -> None:
    provider = adapter(issuer, MFA_STEP_UP)
    plain = parse_qs(urlsplit(provider.begin(REDIRECT, STATE).url).query)
    for name in ("prompt", "max_age", "acr_values"):
        assert name not in plain
    reauth = Reauth(dt.timedelta(minutes=5), dt.datetime.now(dt.UTC))
    stepping = parse_qs(urlsplit(provider.begin(REDIRECT, STATE, reauth).url).query)
    assert stepping["prompt"] == ["login"]
    assert stepping["max_age"] == ["300"]
    assert stepping["acr_values"] == [STEP_UP_ACR]
    # Everything else as without reauth.
    same = {k for k in plain if k not in ("state", "nonce", "code_challenge")}
    assert {k: plain[k] for k in same} == {k: stepping[k] for k in same}


def oidc_step_up(
    provider: OidcProvider, issuer: Issuer, claims: Mapping[str, Any], reauth: Reauth
) -> Assertion:
    request = provider.begin(REDIRECT, STATE, reauth)
    code = issuer.authorize(request.url, claims)
    return sign_in(provider, Callback(request=request, state=STATE, code=code))


def test_case_4_an_id_token_without_auth_time_is_issued_at_and_no_step_up(
    issuer: Issuer,
) -> None:
    provider = adapter(issuer, MFA_STEP_UP)
    reauth = Reauth(dt.timedelta(minutes=5), dt.datetime.now(dt.UTC) - dt.timedelta(seconds=5))
    # The test issuer emits no auth_time unless told to: a fresh iat alone.
    assertion = oidc_step_up(provider, issuer, {"amr": ["pwd", "mfa"], "acr": STEP_UP_ACR}, reauth)
    assert assertion.second_factor.asserted is True
    assert assertion.second_factor.at_source == "issued_at"
    with pytest.raises(AuthRefused) as caught:
        accept_step_up(assertion, reauth)
    assert caught.value.code == "step_up_refused"


def test_case_5_only_the_step_up_acr_makes_a_fresh_auth_time_a_factor(issuer: Issuer) -> None:
    provider = adapter(issuer, MFA_STEP_UP)
    reauth = Reauth(dt.timedelta(minutes=5), dt.datetime.now(dt.UTC) - dt.timedelta(seconds=5))
    fresh = int(time.time())
    remembered = oidc_step_up(provider, issuer, {"amr": ["pwd", "mfa"], "auth_time": fresh}, reauth)
    assert remembered.second_factor.at_source == "auth_time"
    with pytest.raises(AuthRefused) as caught:
        accept_step_up(remembered, reauth)
    assert caught.value.code == "step_up_refused"
    other_acr = oidc_step_up(
        provider,
        issuer,
        {"amr": ["pwd", "mfa"], "auth_time": fresh, "acr": STEP_UP_ACR + ":not"},
        reauth,
    )
    assert other_acr.second_factor.at_source == "auth_time"
    exact = oidc_step_up(
        provider, issuer, {"amr": ["pwd", "mfa"], "auth_time": fresh, "acr": STEP_UP_ACR}, reauth
    )
    assert exact.second_factor.at_source == "factor"
    assert accept_step_up(exact, reauth) is exact
    # Without a step-up rule configured, the same token is never `factor`.
    plain = flow(
        adapter(issuer, MFA),
        issuer,
        {"amr": ["pwd", "mfa"], "auth_time": fresh, "acr": STEP_UP_ACR},
    )
    assert plain.second_factor.at_source == "auth_time"


def test_case_6_a_step_up_rule_needs_its_policy_and_a_provider_that_offers_one() -> None:
    with pytest.raises(AuthConfigError, match="policy"):
        EvidenceRule.parse({**MFA, "step_up": {"acr": STEP_UP_ACR}})
    with pytest.raises(AuthConfigError, match="policy"):
        EvidenceRule.parse({**MFA, "step_up": {"acr": STEP_UP_ACR, "policy": "http://x.example"}})
    with pytest.raises(AuthConfigError, match="acr"):
        EvidenceRule.parse({**MFA, "step_up": {"policy": STEP_UP_POLICY}})
    for provider in ("entra", "google", "workos"):
        with pytest.raises(AuthConfigError, match=f"not offered for provider '{provider}'"):
            EvidenceRule.parse({**MFA_STEP_UP, "provider": provider})
    rule = EvidenceRule.parse(MFA_STEP_UP)
    assert rule.step_up and rule.step_up_acr == STEP_UP_ACR
    assert not EvidenceRule.parse(MFA).step_up


def test_oidc_without_a_step_up_rule_cannot_begin_one(issuer: Issuer) -> None:
    provider = adapter(issuer, MFA)
    assert provider.step_up is False
    with pytest.raises(AuthRefused) as caught:
        provider.begin(REDIRECT, STATE, Reauth(dt.timedelta(minutes=5), dt.datetime.now(dt.UTC)))
    assert caught.value.code == "step_up_unavailable"


def test_a_factor_before_the_request_in_the_same_second_is_no_step_up() -> None:
    requested = dt.datetime.now(dt.UTC).replace(microsecond=700000)
    reauth = Reauth(dt.timedelta(minutes=5), requested)
    base = an_assertion(True)
    # Judged a second after the request: no factor here lies after that clock.
    clock = requested + dt.timedelta(seconds=1)

    def at(moment: dt.datetime) -> Assertion:
        factor = dataclasses.replace(base.second_factor, at=moment, at_source="factor")
        return dataclasses.replace(base, second_factor=factor)

    for before in (requested.replace(microsecond=0), requested - dt.timedelta(microseconds=1)):
        with pytest.raises(AuthRefused) as caught:
            accept_step_up(at(before), reauth, clock)
        assert caught.value.code == "step_up_refused"
    assert accept_step_up(at(requested), reauth, clock).second_factor.at == requested
    # The fake's factor time keeps the clock's precision.
    fake = FakeProvider(clock=lambda: requested.timestamp() + 0.1)
    stepped_up = stepped(fake, reauth)
    assert stepped_up.second_factor.at == requested + dt.timedelta(milliseconds=100)
    accept_step_up(stepped_up, reauth, clock)


def test_a_token_whose_claims_name_a_provider_without_step_up_is_no_factor() -> None:
    rule = EvidenceRule.parse(MFA_STEP_UP)
    fresh = int(time.time())
    base = {"amr": ["pwd", "mfa"], "auth_time": fresh, "acr": STEP_UP_ACR}
    assert rule.evaluate(base).at_source == "factor"
    for named in (
        {"tid": "72f988bf-86f1-41af-91ab-2d7cd011db47"},
        {"azp": "123-abc.apps.googleusercontent.com"},
        {"aud": ["x", "123-abc.apps.googleusercontent.com"]},
    ):
        factor = rule.evaluate({**base, **named})
        assert factor.asserted is True
        assert factor.at_source == "auth_time", named


def test_a_malformed_step_up_policy_reference_is_a_named_configuration_error() -> None:
    for bad in (
        "https://x y.example/policy",
        "https://issuer.example:port/policy",
        "https://[issuer.example/policy",
        "https:///policy",
        "https://localhost/policy",
        "https://user@issuer.example/policy",
    ):
        with pytest.raises(AuthConfigError, match="policy"):
            EvidenceRule.parse({**MFA, "step_up": {"acr": STEP_UP_ACR, "policy": bad}})


def test_a_step_up_policy_with_an_invalid_percent_escape_is_refused() -> None:
    """One parser (`policy_reference`) judges every policy reference: the evidence rule's and
    the token adapter's. An invalid percent escape is refused through the policy error."""
    from sortyard.auth.evidence import policy_reference
    from sortyard.auth.token import ConfigError, TokenConfig

    for bad in (
        "https://issuer.example/policies/%GG",
        "https://issuer.example/policies/%4",
        "https://issuer.example/policies/%",
        "https://issuer%zz.example/step-up",
    ):
        assert policy_reference(bad) is False
        with pytest.raises(AuthConfigError, match="policy"):
            EvidenceRule.parse({**MFA, "step_up": {"acr": STEP_UP_ACR, "policy": bad}})
        with pytest.raises(ConfigError, match="step_up_policy"):
            TokenConfig(
                issuer="https://auth.example.test",
                audience="app",
                jwks_url="https://auth.example.test/jwks",
                algorithms=("RS256",),
                second_factor_claim="factor",
                second_factor_values=("otp",),
                step_up_acr=STEP_UP_ACR,
                step_up_policy=bad,
            )
    assert policy_reference("https://issuer.example/policies/step%2Dup")
