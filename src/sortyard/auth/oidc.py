"""The generic OIDC adapter (SY-DEC-028 (1).4): discovery document, authorization-code flow
with PKCE (S256), ID-token validation against the issuer's JWKS, and the issuer's
second-factor evidence rule (`sortyard.auth.evidence`).

Okta, Keycloak, Entra (v2.0) and Google go through it; the deployer configures the rule
(there is none by default, so an adapter without one refuses to start). It talks HTTP on the
standard library, as the GitHub and Kubernetes clients do, and keeps no state between `begin`
and `complete`: the caller keeps the `AuthRequest` server side and hands it back.

Configuration (`from_environ`):

- `SORTYARD_AUTH_OIDC_ISSUER`: the issuer URL, exactly as its discovery document states it
  (https; plain http only for a loopback host, for local test issuers). The endpoints its
  discovery document names are https whenever the issuer is.
- `SORTYARD_AUTH_OIDC_CLIENT_ID`, and `SORTYARD_AUTH_OIDC_CLIENT_SECRET` for a confidential
  client (unset: a public client, PKCE alone). The secret goes as the issuer advertises
  (`token_endpoint_auth_methods_supported`, default `client_secret_basic`): HTTP Basic when
  offered, else `client_secret_post`.
- `SORTYARD_AUTH_OIDC_CLIENT_SECRET_REQUIRED` (`true`): the client is confidential and its
  secret has not been provided while it is unset (the chart sets it with a Secret reference):
  the adapter is then not configured (`AuthNotConfigured`), never opened without it.
- `SORTYARD_AUTH_OIDC_TRUSTED_AUDIENCES`: audiences besides the client id an ID token may also
  name (space separated; default none: a token naming any other audience is refused).
- `SORTYARD_AUTH_OIDC_EVIDENCE`: the second-factor evidence rule, JSON
  (`{"rule": "amr_mfa", "provider": "entra", "source": "<issuer documentation URL>"}`). An
  Entra, Google or WorkOS issuer (`issuer_profile`, by its host, and `document_profiles`, by
  the endpoints and members of its discovery document) is accepted only with a rule naming
  that provider; a WorkOS rule refuses every token (WorkOS asserts no second factor). The rule's
  optional `accept_without_second_factor` (a reason) accepts a token with no second-factor
  evidence as no second factor (`sortyard.auth.evidence`; owner intent I114).
- `SORTYARD_AUTH_OIDC_SCOPES` (default `openid email profile`),
  `SORTYARD_AUTH_OIDC_ALGORITHMS` (default `RS256`), and `SORTYARD_AUTH_OIDC_CLAIMS`: a JSON
  `claims` request parameter (Google: request `amr` this way).
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import http.client
import ipaddress
import json
import math
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import IO, Any

from sortyard.auth import jws
from sortyard.auth.evidence import EvidenceRule, timestamp
from sortyard.auth.ports import (
    Assertion,
    AuthConfigError,
    AuthNotConfigured,
    AuthRefused,
    AuthRequest,
    Callback,
    Capabilities,
    Principal,
    Reauth,
)

ENV_PREFIX = "SORTYARD_AUTH_OIDC_"
TIMEOUT = 10.0
# How long a begun sign-in may wait for its callback, and the clock skew allowed on tokens.
REQUEST_TTL = dt.timedelta(minutes=10)
LEEWAY = 60
MAX_BODY = 1 << 20
# How long fetched signing keys are trusted before the JWKS is fetched again, so a key the
# issuer removed stops verifying tokens.
JWKS_TTL = 3600.0
# The same for the discovery document, so an issuer that moves its JWKS (or another endpoint)
# is followed, not left at a URL it no longer controls. A key refresh (an unknown `kid`)
# fetches the discovery document again too.
DISCOVERY_TTL = JWKS_TTL


def _is_loopback(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


def _check_url(url: str, what: str) -> str:
    # urllib's ValueError for a malformed authority (a bracketed host that is no IP address,
    # a netloc NFKC changes) carries the URL's own text; it is refused here as an AuthConfigError,
    # raised outside the handler, which callers on issuer text refuse without repeating.
    try:
        parsed = urllib.parse.urlsplit(url)
        host = parsed.hostname
        malformed = False
    except ValueError:
        parsed, host, malformed = None, None, True
    if malformed or parsed is None:
        raise AuthConfigError(f"{what} {url!r} is a malformed URL")
    secure = parsed.scheme == "https" or (parsed.scheme == "http" and _is_loopback(host))
    if secure and host:
        return url
    raise AuthConfigError(f"{what} {url!r} must be an https URL (http only on a loopback host)")


def _check_endpoint(issuer: str, url: str, what: str) -> str:
    """A discovered endpoint: checked as the issuer is, and https whenever the issuer is (an
    https issuer's document cannot send the code, client secret or key fetch over plain http,
    loopback included)."""
    _check_url(url, what)
    if (
        urllib.parse.urlsplit(issuer).scheme == "https"
        and urllib.parse.urlsplit(url).scheme != "https"
    ):
        raise AuthConfigError(f"{what} {url!r} is not https, as the issuer {issuer!r} is")
    return url


# Issuer hosts whose provider's table row (SY-DEC-028 (1).4) binds the evidence rule: such an
# issuer is accepted only with a rule naming that provider, so its mandatory refusals cannot be
# left out by the rule's label.
_ENTRA_HOSTS = frozenset(
    {
        "login.microsoftonline.com",
        "login.microsoftonline.us",
        "login.microsoft.com",
        "login.windows.net",
        "sts.windows.net",
        "login.chinacloudapi.cn",
        "login.partner.microsoftonline.cn",
    }
)
_ENTRA_HOST_SUFFIXES = (".ciamlogin.com",)
_GOOGLE_HOSTS = frozenset({"accounts.google.com"})
# WorkOS: its API host and AuthKit domains. A custom domain in front of any of these is bound
# by its discovery document (`document_profiles`), whose endpoints name the provider's hosts.
_WORKOS_HOSTS = frozenset({"workos.com"})
_WORKOS_HOST_SUFFIXES = (".workos.com", ".authkit.app")
# Discovery members only Entra's documents carry, whatever the issuer's host (a custom URL
# domain in front of Entra External ID included).
_ENTRA_DOCUMENT_MEMBERS = ("cloud_instance_name", "msgraph_host", "tenant_region_scope")
# Discovery members that name an endpoint URL, each of whose hosts binds the profile.
_ENDPOINT_MEMBERS = (
    "authorization_endpoint",
    "token_endpoint",
    "jwks_uri",
    "userinfo_endpoint",
    "end_session_endpoint",
    "registration_endpoint",
    "revocation_endpoint",
    "introspection_endpoint",
    "device_authorization_endpoint",
)


def issuer_profile(issuer: str) -> str | None:
    """The provider whose refusals an issuer's tokens must meet, from its URL; None when the
    issuer is no provider with a table row of its own."""
    parsed = urllib.parse.urlsplit(issuer if "://" in issuer else "https://" + issuer)
    host = (parsed.hostname or "").rstrip(".").lower()
    if host in _ENTRA_HOSTS or host.endswith(_ENTRA_HOST_SUFFIXES):
        return "entra"
    if host in _GOOGLE_HOSTS:
        return "google"
    if host in _WORKOS_HOSTS or host.endswith(_WORKOS_HOST_SUFFIXES):
        return "workos"
    return None


def document_profiles(document: Mapping[str, Any]) -> set[str]:
    """The providers a discovery document shows the issuer to be, whatever its own host: the
    hosts of the endpoints it names, and members only Entra's documents carry."""
    profiles: set[str] = set()
    for name in _ENDPOINT_MEMBERS:
        value = document.get(name)
        if isinstance(value, str):
            try:
                profile = issuer_profile(value)
                malformed = False
            except ValueError:
                profile, malformed = None, True
            if malformed:  # outside the handler: urllib's error repeats the URL's text
                raise AuthRefused(
                    "issuer_error", f"the discovery document's {name} is a malformed URL"
                )
            if profile is not None:
                profiles.add(profile)
    if any(name in document for name in _ENTRA_DOCUMENT_MEMBERS):
        profiles.add("entra")
    return profiles


class _SecureRedirects(urllib.request.HTTPRedirectHandler):
    """Every redirect target is checked as the starting URL was, and never downgrades https.
    A request carrying a body or credentials (the token request) is never redirected: urllib
    would carry its Authorization header to whatever host the redirect names. A followed
    redirect never carries a proxy's credentials, and the redirect's own body is never read.
    No refusal repeats a URL: after a redirect the request's URL is the issuer's choice, and the
    target always is; an issuer may fill either with an echoed credential."""

    def http_error_302(
        self, req: urllib.request.Request, fp: IO[bytes], code: int, msg: str, headers: Any
    ) -> Any:
        # Before urllib reads the Location at all: a token request is refused whatever its
        # target, and a target urllib cannot parse is refused by its kind. urllib's ValueError
        # would carry the target's own text (and the response as context), which a token
        # endpoint may fill with an echoed credential.
        if req.data is not None or req.has_header("Authorization"):
            raise AuthRefused(
                "issuer_error", "the issuer redirected a token request; it is not followed"
            )
        target = headers.get("location", headers.get("uri")) if headers is not None else None
        if target is not None:
            try:
                parsed = urllib.parse.urlunparse(urllib.parse.urlparse(target))
                urllib.parse.urljoin(req.full_url, parsed)
                malformed = False
            except ValueError:
                malformed = True
            if malformed:  # raised outside the handler: the ValueError is not even its context
                raise AuthRefused("issuer_error", "the issuer redirected to a malformed URL")
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        if req.data is not None or req.has_header("Authorization"):
            raise AuthRefused(
                "issuer_error", "the issuer redirected a token request; it is not followed"
            )
        try:
            _check_url(newurl, "redirect target")
            insecure = False
        except AuthConfigError:
            insecure = True
        if insecure:  # raised outside the handler: the error naming the target is not context
            raise AuthRefused(
                "issuer_error",
                "the issuer redirected to a URL that is not https (http only on a loopback host)",
            )
        if req.type == "https" and urllib.parse.urlsplit(newurl).scheme != "https":
            raise AuthRefused("issuer_error", "the issuer redirected from https to plain http")
        followed = super().redirect_request(req, fp, code, msg, headers, newurl)
        if followed is not None:
            # urllib's ProxyHandler puts an authenticated proxy's credentials among the
            # request's ordinary headers, and a redirect copies those headers: a target reached
            # without that proxy (one NO_PROXY names) would receive them. The redirected request
            # starts with none; ProxyHandler adds them again only if it goes through the proxy.
            for held in (followed.headers, followed.unredirected_hdrs):
                for name in [name for name in held if name.lower() == "proxy-authorization"]:
                    del held[name]
            # urllib reads the redirect's whole body (unbounded, past MAX_BODY) before it
            # follows; closed here, that read finds nothing. Its body is never used.
            fp.close()
        return followed


def _proxies() -> dict[str, str]:
    """The environment's proxies an issuer request may use: only the https one. An https
    request is tunnelled (CONNECT) with TLS end to end, so a proxy sees no secret. Plain http (a
    loopback issuer) is never handed to a proxy, which would read its code, verifier and client
    secret in the clear and could answer for the issuer. Read per request, so the environment
    in force is the one used.

    The proxy itself must be named by an http:// URL (or none). urllib cannot speak TLS to a
    proxy: for an https:// (or any other) proxy URL it opens a plain connection and sends the
    CONNECT, its Basic Proxy-Authorization included, in the clear while the URL promises TLS.
    Such a proxy is refused, not silently used or bypassed; the refusal never repeats the URL,
    which may carry the proxy's credentials."""
    proxies = {
        scheme: url
        for scheme, url in urllib.request.getproxies().items()
        if scheme.lower() == "https"
    }
    for url in proxies.values():
        try:
            proxy_scheme = urllib.request._parse_proxy(url)[0]  # type: ignore[attr-defined]
            malformed = False
        except ValueError:
            proxy_scheme, malformed = None, True
        if malformed:
            raise AuthRefused(
                "issuer_unreachable", "the environment's https proxy URL is malformed"
            )
        if proxy_scheme is not None and proxy_scheme.lower() != "http":
            raise AuthRefused(
                "issuer_unreachable",
                "the environment's https proxy is not an http:// URL; urllib cannot reach a "
                "proxy over TLS and would send its credentials in the clear",
            )
    return proxies


def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler(_proxies()), _SecureRedirects)


# The token endpoint's registered error codes (RFC 6749 5.2, RFC 8628 3.5, RFC 8707 2): the only
# values of an error response's `error` a refusal repeats.
_TOKEN_ERROR_CODES = frozenset(
    {
        "invalid_request", "invalid_client", "invalid_grant", "unauthorized_client",
        "unsupported_grant_type", "invalid_scope", "invalid_target", "invalid_dpop_proof",
        "use_dpop_nonce", "authorization_pending", "slow_down", "access_denied",
        "expired_token", "server_error", "temporarily_unavailable",
    }
)  # fmt: skip

# The token endpoint's registered client authentication methods (OAuth Token Endpoint
# Authentication Methods registry): the only values of a discovery document's
# `token_endpoint_auth_methods_supported` a refusal repeats.
_TOKEN_AUTH_METHODS = frozenset(
    {
        "none", "client_secret_post", "client_secret_basic", "client_secret_jwt",
        "private_key_jwt", "tls_client_auth", "self_signed_tls_client_auth",
    }
)  # fmt: skip

# The authorization endpoint's registered error codes (RFC 6749 4.1.2.1, OIDC Core 3.1.2.6,
# RFC 9126 2.3, RFC 8707 2): the only values of a callback's `error` a refusal repeats. The
# callback is the browser's, so its `error` is anyone's text, a pasted code or credential included.
_CALLBACK_ERROR_CODES = frozenset(
    {
        "invalid_request", "unauthorized_client", "access_denied", "unsupported_response_type",
        "invalid_scope", "server_error", "temporarily_unavailable", "interaction_required",
        "login_required", "account_selection_required", "consent_required",
        "invalid_request_uri", "invalid_request_object", "request_not_supported",
        "request_uri_not_supported", "registration_not_supported", "invalid_target",
    }
)  # fmt: skip


def _http_json(
    url: str,
    data: Mapping[str, str] | None = None,
    headers: Mapping[str, str] | None = None,
    *,
    what: str = "the issuer",
) -> Any:
    """The JSON an issuer URL answers. A refusal names the request by `what`, never by its URL:
    a discovered endpoint's URL is the issuer's text, and discovery may be re-read after a code
    was redeemed, so an issuer could fill it with the code or another echoed credential."""
    try:
        _check_url(url, "issuer URL")
        insecure = False
    except AuthConfigError:
        insecure = True
    if insecure:
        raise AuthRefused(
            "issuer_error", f"{what} is not an https URL (http only on a loopback host)"
        )
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    request = urllib.request.Request(url, data=body, headers={"Accept": "application/json"})
    for name, value in (headers or {}).items():
        # Unredirected: never copied onto a redirected request, whatever its target.
        request.add_unredirected_header(name, value)
    opener = _opener()  # outside the try: a refused proxy is refused as itself
    try:
        with opener.open(request, timeout=TIMEOUT) as response:
            raw = response.read(MAX_BODY + 1)
    except urllib.error.HTTPError as error:
        detail = ""
        try:
            payload = json.loads(error.read(4096))
            # Only a registered error code is repeated: the field is the issuer's text, and an
            # issuer that echoes a submitted credential there must not put it in the refusal.
            code = payload.get("error") if isinstance(payload, dict) else None
            # A string first: an array or object is unhashable, and the membership test would
            # raise a TypeError carrying the HTTPError (its URL and headers) as context.
            if isinstance(code, str) and code in _TOKEN_ERROR_CODES:
                detail = f" ({code})"
        except (ValueError, RecursionError, OSError, http.client.HTTPException):
            # RecursionError: deeply nested JSON exhausts the decoder within the 4096 bytes.
            pass
        raise AuthRefused("issuer_error", f"{what} answered {error.code}{detail}") from None
    except http.client.HTTPException as error:
        # Not an OSError, and its text is the response's own (BadStatusLine carries the raw
        # status line, which an issuer may fill with an echoed credential): only its kind is
        # repeated.
        raise AuthRefused(
            "issuer_error", f"{what} answered malformed HTTP ({type(error).__name__})"
        ) from None
    except (urllib.error.URLError, OSError) as error:
        # Only the failure's kind is repeated: its text can be the network's own (a proxy's
        # refused CONNECT carries the proxy's raw reason phrase, which may echo a credential).
        cause = error.reason if isinstance(error, urllib.error.URLError) else error
        kind = type(cause).__name__ if isinstance(cause, BaseException) else type(error).__name__
        raise AuthRefused("issuer_unreachable", f"{what} could not be reached ({kind})") from None
    if len(raw) > MAX_BODY:
        raise AuthRefused("issuer_error", f"{what} answered more than {MAX_BODY} bytes")
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        raise AuthRefused("issuer_error", f"{what} did not answer JSON") from None


@dataclass
class OidcProvider:
    """One OIDC issuer and client. `evidence` is required: without a rule nothing is
    accepted, so construction refuses."""

    issuer: str
    client_id: str
    evidence: EvidenceRule | None
    client_secret: str | None = field(default=None, repr=False)
    scopes: tuple[str, ...] = ("openid", "email", "profile")
    algorithms: tuple[str, ...] = ("RS256",)
    claims_request: Mapping[str, Any] | None = None
    trusted_audiences: tuple[str, ...] = ()
    clock: Callable[[], float] = time.time
    _discovery: dict[str, Any] | None = field(default=None, init=False, repr=False)
    _discovery_at: float = field(default=0.0, init=False, repr=False)
    _keys: list[dict[str, Any]] | None = field(default=None, init=False, repr=False)
    _keys_at: float = field(default=0.0, init=False, repr=False)
    _keys_uri: str | None = field(default=None, init=False, repr=False)
    # Discovery and the key cache change together under this lock, fetches included, so a
    # key fetch that read a jwks_uri cannot install its keys after discovery has named another.
    _lock: threading.RLock = field(
        default_factory=threading.RLock, init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        if self.evidence is None:
            raise AuthConfigError(
                f"no second-factor evidence rule is configured for issuer {self.issuer!r}; "
                "there is no default rule (SY-DEC-028 (1).4)"
            )
        _check_url(self.issuer, "issuer")
        # A tenant-qualified principal's issuer is `<issuer>#<tenant>` (the token adapter's):
        # an issuer holding a `#` would give its principals another issuer's tenant (OpenID
        # Discovery 1.0, 3: an issuer has no fragment).
        if "#" in self.issuer:
            raise AuthConfigError("issuer: an issuer identifier may not contain '#'")
        profile = issuer_profile(self.issuer)
        if profile is not None and self.evidence.provider != profile:
            raise AuthConfigError(
                f"issuer {self.issuer!r} is {profile}: its evidence rule must name provider "
                f"{profile!r} (not {self.evidence.provider!r}), so {profile}'s refusals hold "
                "(SY-DEC-028 (1).4)"
            )
        if not self.client_id:
            raise AuthConfigError("the OIDC client id is not configured")
        if "openid" not in self.scopes:
            raise AuthConfigError("the OIDC scopes must include openid")
        bad = set(self.algorithms) - jws.SUPPORTED
        if not self.algorithms or bad:
            raise AuthConfigError(
                f"OIDC algorithms {sorted(bad) or '(none)'} are not supported; "
                f"allowed: {', '.join(sorted(jws.SUPPORTED))}"
            )

    @property
    def capabilities(self) -> Capabilities:
        return Capabilities(second_factor=True, interactive=True)

    # Discovery and keys.

    def discovery(self, refresh: bool = False) -> dict[str, Any]:
        with self._lock:
            return self._discovery_locked(refresh)

    def _discovery_locked(self, refresh: bool) -> dict[str, Any]:
        stale = abs(self.clock() - self._discovery_at) >= DISCOVERY_TTL
        if self._discovery is None or refresh or stale:
            url = self.issuer.rstrip("/") + "/.well-known/openid-configuration"
            # No refusal here repeats the document's values (its issuer, endpoints or
            # methods): discovery is re-read after a code is redeemed (an unknown kid), so an
            # issuer could fill them with that code or another echoed credential. Only the
            # configured issuer and the member's name are repeated.
            document = _http_json(url, what=f"the discovery document of {self.issuer!r}")
            if not isinstance(document, dict) or document.get("issuer") != self.issuer:
                raise AuthRefused(
                    "issuer_mismatch", f"the discovery document's issuer is not {self.issuer!r}"
                )
            for name in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
                value = document.get(name)
                if not isinstance(value, str):
                    raise AuthRefused("issuer_error", f"discovery document has no {name}")
                try:
                    _check_endpoint(self.issuer, value, name)
                    insecure = False
                except AuthConfigError:
                    insecure = True
                if insecure:  # outside the handler: the error naming the URL is not context
                    raise AuthRefused(
                        "issuer_error",
                        f"the discovery document's {name} is not an https URL (http only on "
                        "a loopback host, and only for an http issuer)",
                    )
            methods = document.get("code_challenge_methods_supported")
            if isinstance(methods, list) and "S256" not in methods:
                raise AuthRefused("issuer_error", "the issuer does not support PKCE S256")
            assert self.evidence is not None
            profiles = document_profiles(document) - {self.evidence.provider}
            if profiles:
                raise AuthRefused(
                    "issuer_profile_mismatch",
                    f"issuer {self.issuer!r}'s discovery document shows it is "
                    f"{' and '.join(sorted(profiles))}: its evidence rule must name that "
                    f"provider (not {self.evidence.provider!r}), so its refusals hold "
                    "(SY-DEC-028 (1).4)",
                )
            if document["jwks_uri"] != self._keys_uri:
                # The keys fetched from a superseded jwks_uri are not this issuer's any more.
                self._keys = None
                self._keys_uri = None
            self._discovery = document
            self._discovery_at = self.clock()
        return self._discovery

    def _jwks(self, refresh: bool = False) -> list[dict[str, Any]]:
        # Discovery first: a re-read that names another jwks_uri drops the cached keys, so
        # keys from the superseded URI never verify a token after the move. Both under the
        # lock: no discovery update can land between reading jwks_uri and installing its keys.
        with self._lock:
            uri = str(self._discovery_locked(refresh)["jwks_uri"])
            stale = abs(self.clock() - self._keys_at) >= JWKS_TTL
            if self._keys is None or refresh or stale or uri != self._keys_uri:
                self._keys = None
                self._keys_uri = None
                document = _http_json(uri, what="the issuer's JWKS endpoint")
                keys = document.get("keys") if isinstance(document, dict) else None
                if not isinstance(keys, list):
                    raise AuthRefused("issuer_error", "the issuer's JWKS has no keys")
                self._keys = [key for key in keys if isinstance(key, dict)]
                self._keys_uri = uri
                self._keys_at = self.clock()
            return list(self._keys)

    # The port.

    @property
    def step_up(self) -> bool:
        """Whether the evidence rule carries a step-up rule (SY-DEC-042 (4).5)."""
        return self.evidence is not None and self.evidence.step_up

    def begin(self, redirect_uri: str, state: str, reauth: Reauth | None = None) -> AuthRequest:
        """The authorization URL; with `reauth`, a step-up re-authentication: `prompt=login`,
        `max_age` (seconds) and `acr_values` (the step-up rule's acr). A step-up asked of an
        adapter with no step-up rule is `AuthRefused` `step_up_unavailable`."""
        if not state or len(state) < 16:
            raise ValueError("state must be an unguessable value of at least 16 characters")
        _check_url(redirect_uri, "redirect_uri")
        verifier = secrets.token_urlsafe(48)
        challenge = jws.b64url_encode(hashlib.sha256(verifier.encode("ascii")).digest())
        nonce = secrets.token_urlsafe(24)
        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": redirect_uri,
            "scope": " ".join(self.scopes),
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        if self.claims_request:
            params["claims"] = json.dumps(self.claims_request, separators=(",", ":"))
        if reauth is not None:
            if self.evidence is None or self.evidence.step_up_acr is None:
                raise AuthRefused(
                    "step_up_unavailable", "the evidence rule configures no step-up rule"
                )
            params["prompt"] = "login"
            params["max_age"] = str(max(0, int(reauth.max_age.total_seconds())))
            params["acr_values"] = self.evidence.step_up_acr
        endpoint = str(self.discovery()["authorization_endpoint"])
        joiner = "&" if urllib.parse.urlsplit(endpoint).query else "?"
        return AuthRequest(
            url=endpoint + joiner + urllib.parse.urlencode(params),
            redirect_uri=redirect_uri,
            state=state,
            nonce=nonce,
            code_verifier=verifier,
            created_at=dt.datetime.fromtimestamp(self.clock(), dt.UTC),
        )

    def complete(self, response: Callback | str) -> Assertion:
        if not isinstance(response, Callback):
            raise AuthRefused(
                "not_supported",
                "the OIDC adapter completes a browser sign-in only; a bearer token is for the "
                "token-verifying adapter",
            )
        request = response.request
        if not hmac.compare_digest(response.state.encode(), request.state.encode()):
            raise AuthRefused("state_mismatch", "the callback's state is not this sign-in's")
        now = dt.datetime.fromtimestamp(self.clock(), dt.UTC)
        if now - request.created_at > REQUEST_TTL:
            raise AuthRefused("expired", "the sign-in waited too long for its callback")
        if response.error:
            code = response.error if response.error in _CALLBACK_ERROR_CODES else None
            raise AuthRefused(
                "issuer_refused",
                f"the issuer answered {code}" if code else "the issuer answered an error",
            )
        if not response.code:
            raise AuthRefused("invalid_callback", "the callback carries no code")
        form = {
            "grant_type": "authorization_code",
            "code": response.code,
            "redirect_uri": request.redirect_uri,
            "code_verifier": request.code_verifier,
            "client_id": self.client_id,
        }
        headers: dict[str, str] = {}
        if self.client_secret:
            methods = self.discovery().get("token_endpoint_auth_methods_supported")
            if not isinstance(methods, list):
                methods = ["client_secret_basic"]  # the OIDC default (Discovery 1.0, 3)
            if "client_secret_basic" in methods:
                # RFC 6749 2.3.1: each part form-urlencoded before the Basic encoding.
                pair = ":".join(
                    urllib.parse.quote_plus(part) for part in (self.client_id, self.client_secret)
                )
                headers["Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode()
            elif "client_secret_post" in methods:
                form["client_secret"] = self.client_secret
            else:
                # Only registered method names are repeated: the list is the issuer's text.
                offered = sorted(
                    {m for m in methods if isinstance(m, str) and m in _TOKEN_AUTH_METHODS}
                )
                raise AuthRefused(
                    "issuer_error",
                    "the issuer offers no client-secret authentication this adapter speaks "
                    f"(token_endpoint_auth_methods_supported: {offered})",
                )
        tokens = _http_json(
            str(self.discovery()["token_endpoint"]),
            data=form,
            headers=headers,
            what="the issuer's token endpoint",
        )
        id_token = tokens.get("id_token") if isinstance(tokens, dict) else None
        if not isinstance(id_token, str):
            raise AuthRefused("invalid_token", "the token endpoint answered no id_token")
        return self.verify_id_token(id_token, nonce=request.nonce)

    def verify_id_token(self, token: str, nonce: str) -> Assertion:
        """The assertion of a verified ID token: signature, issuer, audience, expiry, nonce,
        then the evidence rule. Anything else raises `AuthRefused`."""
        # The whole verification, from the key read to the assertion, holds the cache lock: a
        # discovery update or key refresh that retires a key waits until a verification in
        # flight has returned or refused, and one that lands first leaves the retired key out of
        # the keys checked. No assertion is returned on a key retired while it was being made.
        with self._lock:
            return self._verify_id_token_locked(token, nonce)

    def _verify_id_token_locked(self, token: str, nonce: str) -> Assertion:
        try:
            claims, _ = jws.verify(token, self._jwks(), self.algorithms)
        except AuthRefused as refused:
            if refused.code != "unknown_key":
                raise
            claims, _ = jws.verify(token, self._jwks(refresh=True), self.algorithms)
        now = self.clock()
        if claims.get("iss") != self.issuer:
            # Neither the token's issuer nor its other audiences are repeated: the claims are
            # the issuer's to fill, and one that echoes a submitted credential into them would
            # put it in the refusal and every log that records it.
            raise AuthRefused("issuer_mismatch", f"the token's issuer is not {self.issuer!r}")
        audience = claims.get("aud")
        audiences = audience if isinstance(audience, list) else [audience]
        if self.client_id not in audiences:
            raise AuthRefused("audience_mismatch", "the token is not for this client")
        untrusted = [
            a for a in audiences if a != self.client_id and a not in self.trusted_audiences
        ]
        if untrusted:
            raise AuthRefused(
                "audience_mismatch",
                f"the token also names {len(untrusted)} audience(s) this client does not trust",
            )
        if len(audiences) > 1 and claims.get("azp") != self.client_id:
            raise AuthRefused("audience_mismatch", "a token for several audiences names no azp")
        if "azp" in claims and claims.get("azp") != self.client_id:
            raise AuthRefused("audience_mismatch", "the token's azp is another client")
        exp, iat = _number(claims.get("exp")), _number(claims.get("iat"))
        if exp is None or iat is None:
            raise AuthRefused("invalid_token", "the token lacks a numeric exp or iat")
        if exp <= now - LEEWAY:
            raise AuthRefused("expired", "the token has expired")
        if iat > now + LEEWAY:
            raise AuthRefused("invalid_token", "the token is issued in the future")
        if "nbf" in claims:
            nbf = _number(claims["nbf"])
            if nbf is None:
                raise AuthRefused("invalid_token", "the token's nbf is not a numeric time")
            if nbf > now + LEEWAY:
                raise AuthRefused("invalid_token", "the token is not valid yet (nbf)")
        issued_at, expires_at = timestamp(iat, "iat"), timestamp(exp, "exp")
        token_nonce = claims.get("nonce")
        if not isinstance(token_nonce, str) or not hmac.compare_digest(
            token_nonce.encode(), nonce.encode()
        ):
            raise AuthRefused("nonce_mismatch", "the token's nonce is not this sign-in's")
        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject:
            raise AuthRefused("invalid_token", "the token names no subject")
        assert self.evidence is not None
        factor = self.evidence.evaluate(claims)
        email = claims.get("email")
        verified = claims.get("email_verified")
        name = claims.get("name")
        return Assertion(
            principal=Principal(
                issuer=self.issuer,
                subject=subject,
                display_name=name if isinstance(name, str) else None,
                email=email if isinstance(email, str) else None,
                email_verified=verified if isinstance(verified, bool) else None,
            ),
            second_factor=factor,
            issued_at=issued_at,
            expires_at=expires_at,
        )


def _number(value: Any) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        try:
            number = float(value)
        except OverflowError:  # an int too large for a float
            return None
        return number if math.isfinite(number) else None
    return None


def from_environ(environ: Mapping[str, str] = os.environ) -> OidcProvider:
    """The adapter the `oidc` entry point opens, from `SORTYARD_AUTH_OIDC_*`."""

    def get(name: str) -> str:
        return environ.get(ENV_PREFIX + name, "").strip()

    claims: Any = None
    if get("CLAIMS"):
        try:
            claims = json.loads(get("CLAIMS"))
        except ValueError:
            raise AuthConfigError(f"{ENV_PREFIX}CLAIMS is not JSON") from None
        if not isinstance(claims, dict):
            raise AuthConfigError(f"{ENV_PREFIX}CLAIMS must be a JSON object")
    if not get("ISSUER"):
        raise AuthNotConfigured(f"{ENV_PREFIX}ISSUER is not set")
    if not get("CLIENT_ID"):
        raise AuthNotConfigured(f"{ENV_PREFIX}CLIENT_ID is not set")
    if get("CLIENT_SECRET_REQUIRED").lower() == "true" and not get("CLIENT_SECRET"):
        # A confidential client whose secret has not been provided yet (the chart's Secret
        # reference is unresolved): sign-in stays off rather than failing at every exchange.
        raise AuthNotConfigured(f"{ENV_PREFIX}CLIENT_SECRET is not set (the client needs one)")
    return OidcProvider(
        issuer=get("ISSUER"),
        client_id=get("CLIENT_ID"),
        client_secret=get("CLIENT_SECRET") or None,
        evidence=EvidenceRule.parse(get("EVIDENCE") or None),
        scopes=tuple(get("SCOPES").split()) or ("openid", "email", "profile"),
        algorithms=tuple(get("ALGORITHMS").replace(",", " ").split()) or ("RS256",),
        claims_request=claims,
        trusted_audiences=tuple(get("TRUSTED_AUDIENCES").split()),
    )
