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
import re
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
# RFC 7518 3.3 and 3.5: an RSA key of 2048 bits or more for RS* and PS*.
MIN_RSA_BITS = 2048
# The longest compact JWS read, in characters: refused by length before it is split or any part
# decoded, so a credential of any size costs no more than this to refuse. A provider's token,
# even one listing many groups, is a few kilobytes; HTTP servers cap a whole header near 8-16 KiB.
MAX_TOKEN_LENGTH = 16384
_B64URL = re.compile(r"[A-Za-z0-9_-]*")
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
    """Strict unpadded base64url: only the alphabet, and only the canonical encoding (no
    characters discarded, no stray bits in the last one)."""
    if not isinstance(text, str) or not _B64URL.fullmatch(text) or len(text) % 4 == 1:
        raise ValueError("not base64url")
    try:
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError) as error:
        raise ValueError("not base64url") from error
    if base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii") != text:
        raise ValueError("not base64url")
    return raw


def _no_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


def _json_object(raw: bytes, what: str) -> dict[str, Any]:
    try:
        value = json.loads(raw, parse_constant=_no_constant)
    except (ValueError, RecursionError) as error:  # not JSON, NaN, too deep, too long a number
        raise AuthRefused("malformed", f"the {what} is not JSON") from error
    if not isinstance(value, dict):
        raise AuthRefused("malformed", f"the {what} is not a JSON object")
    return value


def parse(token: str) -> Token:
    """Split and decode a compact JWS; verifies nothing. A token longer than
    `MAX_TOKEN_LENGTH`, or of other than three parts, is refused before any part is decoded."""
    if not isinstance(token, str):
        raise AuthRefused("malformed", "not a compact JWS (three dot-separated parts)")
    if len(token) > MAX_TOKEN_LENGTH:
        raise AuthRefused("malformed", f"the token is longer than {MAX_TOKEN_LENGTH} characters")
    parts = token.split(".", 3)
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
    name this one; a key whose `use` is not `sig`, or whose `key_ops` does not list `verify`,
    verifies nothing; an RSA key under 2048 bits verifies nothing.
    """
    if alg not in SUPPORTED:
        raise AuthRefused("algorithm_not_allowed", f"alg {alg!r}")
    if "alg" in jwk and jwk["alg"] != alg:
        raise AuthRefused("bad_signature", f"the key is for {jwk['alg']!r}, the token is {alg!r}")
    if jwk.get("use", "sig") != "sig":
        raise AuthRefused("bad_signature", "the key is not a signing key")
    if "key_ops" in jwk:
        ops = jwk["key_ops"]
        if not isinstance(ops, list) or "verify" not in ops:
            raise AuthRefused("bad_signature", "the key's key_ops does not include verify")
    kty = jwk.get("kty")
    data, signature = token.signing_input, token.signature
    try:
        if alg[:2] in {"RS", "PS"}:
            if kty != "RSA":
                raise AuthRefused("bad_signature", f"{alg} needs an RSA key, not {kty!r}")
            modulus = _int(jwk, "n")
            if modulus.bit_length() < MIN_RSA_BITS:
                raise AuthRefused("bad_signature", f"the RSA key is under {MIN_RSA_BITS} bits")
            public = rsa.RSAPublicNumbers(_int(jwk, "e"), modulus).public_key()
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
