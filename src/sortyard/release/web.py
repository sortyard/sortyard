"""The prober's HTTP port: one GET, and what came back or that nothing did.

`Site` is the port; `HttpSite` is the real client on the standard library. It only reads: GET,
no body, no credentials, no cookies, and it never follows a redirect (a 301 is the answer, as
in walwarden's verifyLiveSites, `redirect: 'manual'`). It asks caches not to answer for the
origin (`Cache-Control: no-cache`). Any status is an answer; no answer, a broken one or a
timeout is `NoAnswer`, never an exception, so the prober records it as a failed assertion.

Tests run `HttpSite` against `tests/fake_site.py` over real HTTP (`tests/test_release_contract.py`).
"""

from __future__ import annotations

import http.client
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from email.message import Message
from typing import Any, Protocol

USER_AGENT = "sortyard-release-prober"
# More than any page the contracts name; a larger body is read up to here.
MAX_BODY = 5 * 1024 * 1024


@dataclass(frozen=True)
class Answer:
    status: int
    # Header names in lower case; a repeated header keeps its last value.
    headers: Mapping[str, str]
    body: str


@dataclass(frozen=True)
class NoAnswer:
    reason: str


class Site(Protocol):
    def get(self, url: str) -> Answer | NoAnswer: ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _headers(message: Message) -> dict[str, str]:
    return {name.lower(): value for name, value in message.items()}


class HttpSite:
    def __init__(self, *, timeout: float = 15.0) -> None:
        self._timeout = timeout
        self._opener = urllib.request.build_opener(_NoRedirect)

    def get(self, url: str) -> Answer | NoAnswer:
        if not url.startswith(("https://", "http://")):
            return NoAnswer(f"not an http(s) URL: {url!r}")
        request = urllib.request.Request(
            url,
            method="GET",
            headers={"User-Agent": USER_AGENT, "Cache-Control": "no-cache", "Accept": "*/*"},
        )
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                raw = response.read(MAX_BODY)
                return Answer(response.status, _headers(response.headers), _text(raw))
        except urllib.error.HTTPError as error:  # an answer with a status that is not 2xx
            try:
                raw = error.read(MAX_BODY)
            except (OSError, http.client.HTTPException):
                raw = b""
            return Answer(error.code, _headers(error.headers), _text(raw))
        except (OSError, http.client.HTTPException, ValueError) as error:
            # Refused, reset, timed out, TLS failed, or not HTTP at all.
            reason = getattr(error, "reason", None) or error
            return NoAnswer(f"no answer ({type(error).__name__}: {reason})"[:300])


def _text(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace")
