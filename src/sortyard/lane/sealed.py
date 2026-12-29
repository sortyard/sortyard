"""A fix's whole reasons, sealed for the kernel (SY-DEC-049, R7).

A reason too long for the termination message has one other way out of a Job: its push container's
log, which who may read the cluster's logs, or collects them, can read, and which no Job can mask
for every secret the lanes know. So the reasons are printed there encrypted (AES-256-GCM) under a
key made from the Job attempt's start key, which the launcher minted, gives to the clone, push and
witness containers alone, and holds itself. The kernel service opens them to make the masked copy
(`sortyard.services.finding_words`).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

PURPOSE = b"sortyard: a fix's whole reasons"


def opening_key(start_key: str) -> bytes:
    """The key of a Job attempt's sealed reasons: not its start key, which seals its records."""
    return hmac.new(start_key.encode(), PURPOSE, hashlib.sha256).digest()


def closed(value: Any, key: bytes) -> str:
    nonce = os.urandom(12)
    said = AESGCM(key).encrypt(nonce, json.dumps(value).encode(), PURPOSE)
    return base64.b64encode(nonce + said).decode()


def opened(text: str, key: bytes) -> Any:
    """What `closed` was given; raises when `text` was not made with `key`, or was changed."""
    raw = base64.b64decode(text)
    return json.loads(AESGCM(key).decrypt(raw[:12], raw[12:], PURPOSE))
