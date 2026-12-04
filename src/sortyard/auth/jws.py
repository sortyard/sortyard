"""Compact JWS: parsing, and signature verification against a JSON Web Key (RFC 7515, 7517,
7518, 8037), on `cryptography` alone.

Only asymmetric algorithms exist here. `none` and the HMAC family are not algorithms this module
knows: a key set is public, so a token "signed" with it as an HMAC secret proves nothing, and an
unsigned token proves less.
"""

from __future__ import annotations

import base64
import binascii
import json
from dataclasses import dataclass
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from sortyard.auth.ports import AuthRefused

_HASHES: dict[str, type[hashes.HashAlgorithm]] = {
    "256": hashes.SHA256,
    "384": hashes.SHA384,
    "512": hashes.SHA512,
}
_CURVES: dict[str, tuple[str, ec.EllipticCurve, int]] = {
    "ES256": ("P-256", ec.SECP256R1(), 32),
    "ES384": ("P-384", ec.SECP384R1(), 48),
    "ES512": ("P-521", ec.SECP521R1(), 66),
}
SUPPORTED = frozenset(
    {"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"}
)


@dataclass(frozen=True)
class Token:
    header: dict[str, Any]
    claims: dict[str, Any]
    signing_input: bytes
    signature: bytes


def b64url_decode(text: str) -> bytes:
    if not isinstance(text, str) or any(c in text for c in "=+/ \n"):
        raise ValueError("not base64url")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError) as error:
        raise ValueError("not base64url") from error


def _json_object(raw: bytes, what: str) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise AuthRefused("malformed", f"the {what} is not JSON") from error
    if not isinstance(value, dict):
        raise AuthRefused("malformed", f"the {what} is not a JSON object")
    return value


def parse(token: str) -> Token:
    """Split and decode a compact JWS; verifies nothing."""
    parts = token.split(".") if isinstance(token, str) else []
    if len(parts) != 3:
        raise AuthRefused("malformed", "not a compact JWS (three dot-separated parts)")
    try:
        header_raw, claims_raw, signature = (b64url_decode(part) for part in parts)
    except ValueError as error:
        raise AuthRefused("malformed", "a part is not base64url") from error
    return Token(
        header=_json_object(header_raw, "header"),
        claims=_json_object(claims_raw, "payload"),
        signing_input=f"{parts[0]}.{parts[1]}".encode("ascii"),
        signature=signature,
    )


def _int(jwk: dict[str, Any], name: str) -> int:
    return int.from_bytes(b64url_decode(jwk[name]), "big")


def verify(token: Token, alg: str, jwk: dict[str, Any]) -> None:
    """Verify `token`'s signature with `jwk` under `alg`; raises `AuthRefused("bad_signature")`.

    The key must be of the algorithm's type (and curve); a key that names its own `alg` must
    name this one, and a key whose `use` is not `sig` signs nothing.
    """
    if alg not in SUPPORTED:
        raise AuthRefused("algorithm_not_allowed", f"alg {alg!r}")
    if "alg" in jwk and jwk["alg"] != alg:
        raise AuthRefused("bad_signature", f"the key is for {jwk['alg']!r}, the token is {alg!r}")
    if jwk.get("use", "sig") != "sig":
        raise AuthRefused("bad_signature", "the key is not a signing key")
    kty = jwk.get("kty")
    data, signature = token.signing_input, token.signature
    try:
        if alg[:2] in {"RS", "PS"}:
            if kty != "RSA":
                raise AuthRefused("bad_signature", f"{alg} needs an RSA key, not {kty!r}")
            public = rsa.RSAPublicNumbers(_int(jwk, "e"), _int(jwk, "n")).public_key()
            digest = _HASHES[alg[2:]]()
            pad: padding.AsymmetricPadding = (
                padding.PKCS1v15()
                if alg[:2] == "RS"
                else padding.PSS(mgf=padding.MGF1(digest), salt_length=digest.digest_size)
            )
            public.verify(signature, data, pad, digest)
        elif alg in _CURVES:
            crv, curve, size = _CURVES[alg]
            if kty != "EC" or jwk.get("crv") != crv:
                raise AuthRefused("bad_signature", f"{alg} needs an EC {crv} key")
            numbers = ec.EllipticCurvePublicNumbers(_int(jwk, "x"), _int(jwk, "y"), curve)
            if len(signature) != 2 * size:
                raise AuthRefused("bad_signature", "the signature has the wrong length")
            der = encode_dss_signature(
                int.from_bytes(signature[:size], "big"), int.from_bytes(signature[size:], "big")
            )
            numbers.public_key().verify(der, data, ec.ECDSA(_HASHES[alg[2:]]()))
        else:  # EdDSA
            if kty != "OKP" or jwk.get("crv") != "Ed25519":
                raise AuthRefused("bad_signature", "EdDSA needs an OKP Ed25519 key")
            raw = b64url_decode(jwk["x"])
            ed25519.Ed25519PublicKey.from_public_bytes(raw).verify(signature, data)
    except InvalidSignature as error:
        raise AuthRefused("bad_signature", "the signature does not verify") from error
    except (KeyError, TypeError, ValueError) as error:
        raise AuthRefused("bad_signature", "the key is malformed") from error
