"""Signed-token (JWS compact) verification on the standard library: RSASSA-PKCS1-v1_5
(RS256, RS384, RS512) against a JSON Web Key Set (RFC 7515, 7517, 7518).

Core imports no provider or JOSE SDK (SY-DEC-028 (1).1); verification of an RSA signature is a
modular exponentiation and an exact comparison with the encoded digest, so it is done here.
`alg: none` and every HMAC algorithm are refused whatever the allow-list says: a JWKS holds
public keys, and a public key used as an HMAC secret is the classic confusion.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
from collections.abc import Iterable, Mapping
from typing import Any

from sortyard.auth.ports import AuthRefused

# DigestInfo prefixes of EMSA-PKCS1-v1_5 (RFC 8017 section 9.2, note 1).
_DIGESTS: dict[str, tuple[str, bytes]] = {
    "RS256": ("sha256", bytes.fromhex("3031300d060960864801650304020105000420")),
    "RS384": ("sha384", bytes.fromhex("3041300d060960864801650304020205000430")),
    "RS512": ("sha512", bytes.fromhex("3051300d060960864801650304020305000440")),
}
SUPPORTED = frozenset(_DIGESTS)
# The JWS algorithm names RFC 7518 section 3.1 registers. A token header is unverified and the
# issuer's token endpoint may echo a submitted credential into it, so a refusal repeats its `alg`
# only when it is one of these names and never repeats its `kid`.
REGISTERED_ALGORITHMS = frozenset(
    {"none"}
    | {f"{family}{bits}" for family in ("HS", "RS", "ES", "PS") for bits in ("256", "384", "512")}
)
MIN_RSA_BITS = 2048


def b64url_decode(text: str) -> bytes:
    if not isinstance(text, str) or "=" in text:
        raise ValueError("not base64url")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError):
        raise ValueError("not base64url") from None


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def decode_unverified(token: str) -> tuple[dict[str, Any], dict[str, Any], bytes, bytes]:
    """(header, claims, signing input, signature) of a compact JWS. Nothing is trusted yet."""
    parts = token.split(".") if isinstance(token, str) else []
    if len(parts) != 3:
        raise AuthRefused("invalid_token", "the token is not a compact JWS (three parts)")
    try:
        header = json.loads(b64url_decode(parts[0]))
        claims = json.loads(b64url_decode(parts[1]))
        signature = b64url_decode(parts[2])
    except (ValueError, UnicodeDecodeError):
        raise AuthRefused("invalid_token", "the token's parts are not base64url JSON") from None
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise AuthRefused("invalid_token", "the token's header or claims are not JSON objects")
    return header, claims, f"{parts[0]}.{parts[1]}".encode("ascii"), signature


def _int(jwk: Mapping[str, Any], name: str) -> int:
    value = jwk.get(name)
    if not isinstance(value, str):
        raise ValueError(name)
    return int.from_bytes(b64url_decode(value), "big")


def rsa_verify(alg: str, jwk: Mapping[str, Any], signing_input: bytes, signature: bytes) -> bool:
    """Whether `signature` is a valid `alg` signature of `signing_input` under the RSA `jwk`."""
    if alg not in _DIGESTS or jwk.get("kty") != "RSA":
        return False
    try:
        n, e = _int(jwk, "n"), _int(jwk, "e")
    except ValueError:
        return False
    if n.bit_length() < MIN_RSA_BITS or e < 3 or e % 2 == 0:
        return False
    k = (n.bit_length() + 7) // 8
    if len(signature) != k:
        return False
    s = int.from_bytes(signature, "big")
    if s >= n:
        return False
    encoded = pow(s, e, n).to_bytes(k, "big")
    name, prefix = _DIGESTS[alg]
    digest_info = prefix + hashlib.new(name, signing_input).digest()
    padding = k - len(digest_info) - 3
    if padding < 8:
        return False
    expected = b"\x00\x01" + b"\xff" * padding + b"\x00" + digest_info
    return hmac.compare_digest(encoded, expected)


def _may_verify(key: Mapping[str, Any]) -> bool:
    """A key whose `key_ops` (RFC 7517 4.3) are listed verifies only when they name `verify`;
    a key published for encryption alone, its `use` left out, never checks a signature."""
    if "key_ops" not in key:
        return True
    ops = key["key_ops"]
    return isinstance(ops, list) and "verify" in ops


def verify(
    token: str, keys: Iterable[Mapping[str, Any]], algorithms: Iterable[str]
) -> tuple[dict[str, Any], str | None]:
    """The claims of `token` once its signature verifies under one of `keys` with an allowed
    algorithm, and the `kid` it named. Raises `AuthRefused` otherwise; an unknown `kid` is
    `unknown_key`, so a caller can fetch the key set again once (key rotation)."""
    header, claims, signing_input, signature = decode_unverified(token)
    alg = header.get("alg")
    allowed = set(algorithms) & SUPPORTED
    if not isinstance(alg, str) or alg not in allowed:
        named = (
            repr(alg) if isinstance(alg, str) and alg in REGISTERED_ALGORITHMS else "(unregistered)"
        )
        raise AuthRefused(
            "invalid_token",
            f"token algorithm {named} is not allowed ({', '.join(sorted(allowed))})",
        )
    if "crit" in header:
        raise AuthRefused("invalid_token", "the token names critical header parameters")
    kid = header.get("kid")
    candidates = [
        key
        for key in keys
        if key.get("kty") == "RSA"
        and key.get("use", "sig") == "sig"
        and _may_verify(key)
        and key.get("alg", alg) == alg
        and (kid is None or key.get("kid") == kid)
    ]
    if not candidates:
        raise AuthRefused(
            "unknown_key", "no signing key in the issuer's key set for the token's kid"
        )
    if kid is None and len(candidates) > 1:
        raise AuthRefused("invalid_token", "the token names no kid and the key set has several")
    if not rsa_verify(alg, candidates[0], signing_input, signature):
        raise AuthRefused("invalid_signature", "the token's signature does not verify")
    return claims, kid if isinstance(kid, str) else None
