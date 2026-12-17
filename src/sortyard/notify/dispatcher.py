"""The delivery loop of `sortyard-notify` (SY-DEC-042 (5), Build entry 3, second slice).

The dispatcher claims pending delivery rows from the API with the `notifier` token
(`claimDeliveries`), each under a lease, hands each claimed row's `Address` (with its material)
and `Notification` to the loaded adapter's `send`, and records the outcome under the lease
(`recordDeliveryOutcome`):

- `sent`, with the `DeliveryRef` the adapter returned;
- `retryable` for `DeliveryFailed(retryable=True)`, `permanent` for `DeliveryFailed(retryable=
  False)` (the API marks a live binding failing);
- nothing for an ambiguous failure: any other exception (or a crash) once the vendor call began.
  The row is claimed again after its lease lapses and sent again with the same notification id.

One worker per channel: the rows of one claim are handed to their channel's worker, and a row
whose channel this dispatcher has not loaded (or loaded only as draining), or that is not a
bind send, is never sent by it: it is held, with no outcome recorded, until its lease lapses,
so the API (which hands out the oldest eligible rows first) hands the rows behind it to the
next claim instead of the same unsendable rows again, and a dispatcher that has the channel
claims it once the lease lapses. A claim whose rows were all held is followed by another at
once, until a claim returns no row or a row this dispatcher sends. A row whose
lease has run out by this dispatcher's own clock (the boot clock, which counts through a
suspend) before its send is not sent. The dispatcher holds no state of its own beyond the
leases in flight.

This slice delivers `bind` notifications only (the rows the API serves until
sy-notify-answer-api): the event-driven preparation and item rows are not here.
"""

from __future__ import annotations

import datetime as dt
import http.client
import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from sortyard.notify.loader import Channels
from sortyard.notify.ports import (
    Address,
    Answer,
    AnswerOption,
    DeliveryFailed,
    Notification,
    NotifyChannel,
)

log = logging.getLogger("sortyard.notify.dispatcher")

DEFAULT_LIMIT = 10
DEFAULT_LEASE_SECONDS = 60
# A send is not begun with less than this left of its lease.
LEASE_MARGIN_SECONDS = 1.0


def boot_clock() -> float:
    """Seconds on the boot clock (CLOCK_BOOTTIME): monotonic, and counting through a suspend.
    Raises `OSError` (or `AttributeError` off Linux) where it cannot be read."""
    return time.clock_gettime(time.CLOCK_BOOTTIME)


class ApiError(Exception):
    def __init__(self, status: int, method: str, path: str, said: str) -> None:
        super().__init__(f"the API answered {status} to {method} {path}: {said}")
        self.status = status


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuses every redirect: an authenticated call is answered by the URL it was sent to or
    not at all, so the notifier token never follows a redirect to another origin (or path)."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str):  # type: ignore[no-untyped-def]
        return None


#: The one opener every notifier call goes through: no redirects, no proxies from the
#: environment (the token reaches the API's URL only).
_OPENER = urllib.request.build_opener(_NoRedirect(), urllib.request.ProxyHandler({}))


class NotifierApi:
    """The notifier's operations of the public API (spec/openapi.json), as the `notifier`."""

    def __init__(
        self, base_url: str, workspace: str, token: Callable[[], str], timeout: float = 20.0
    ) -> None:
        self.workspace = workspace
        self._base = f"{base_url.rstrip('/')}/v1/workspaces/{urllib.parse.quote(workspace)}"
        self._token, self._timeout = token, timeout

    def _call(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        request = urllib.request.Request(
            self._base + path,
            data=None if body is None else json.dumps(body).encode(),
            method=method,
            headers={
                "Authorization": f"Bearer {self._token()}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        # Every way the API's answer can fail to arrive whole (a refused connection, a
        # timeout, a truncated body, a body that is not JSON) is one transport failure.
        unanswered = (OSError, ValueError, http.client.HTTPException)
        try:
            with _OPENER.open(request, timeout=self._timeout) as reply:
                return reply.status, json.loads(reply.read() or b"null")
        except urllib.error.HTTPError as error:
            with error:
                if 300 <= error.code < 400:
                    # A redirect, refused (not followed): the token stays with this origin.
                    return error.code, {"detail": "redirect refused"}
                try:
                    said_bytes = error.read()
                except (OSError, http.client.HTTPException) as cut:
                    # A refusal's body cut short is no more an answer than a success's: the
                    # status alone is not trusted to say what the API decided.
                    raise ApiError(
                        0, method, path, f"no whole answer ({type(cut).__name__})"
                    ) from None
                try:
                    problem = json.loads(said_bytes)
                except ValueError:
                    problem = None
            if not isinstance(problem, dict):
                problem = {}
            said = problem.get("detail", error.reason)
            reply = {"detail": str(said)[:300]}
            if isinstance(problem.get("reason_code"), str):
                reply["reason_code"] = problem["reason_code"]
            return error.code, reply
        except unanswered as error:
            raise ApiError(0, method, path, f"no answer ({type(error).__name__})") from None

    def claim(self, limit: int, lease_seconds: int) -> list[dict[str, Any]]:
        path = "/notify/deliveries/claim"
        status, reply = self._call("POST", path, {"limit": limit, "lease_seconds": lease_seconds})
        if status != 200:
            raise ApiError(status, "POST", path, str((reply or {}).get("detail", "")))
        return list(reply["items"])

    def record(
        self,
        delivery_id: str,
        lease_id: str,
        outcome: str,
        *,
        delivery_ref: str | None = None,
        error: str | None = None,
    ) -> tuple[int, Any]:
        body: dict[str, Any] = {"lease_id": lease_id, "outcome": outcome}
        if delivery_ref is not None:
            body["delivery_ref"] = delivery_ref
        if error is not None:
            body["error"] = error[:2000]
        path = f"/notify/deliveries/{urllib.parse.quote(delivery_id, safe='')}/outcome"
        return self._call("POST", path, body)

    def submit_answer(self, answer: Answer) -> tuple[int, Any]:
        body = {
            "notification_id": answer.notification_id,
            "answer": answer.answer,
            "address": {"channel": answer.address.channel, "value": answer.address.value},
            "interaction": answer.interaction,
        }
        return self._call("POST", "/notify/answers", body)


@dataclass(frozen=True)
class Claimed:
    """One delivery row this dispatcher holds under a lease."""

    id: str
    kind: str
    attempt: int
    lease_id: str
    #: The boot-clock time by which the lease has run out, as this dispatcher counts it.
    deadline: float
    notification_id: str
    notification_kind: str
    expires: dt.datetime
    address: Address


def _when(text: str) -> dt.datetime:
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00"))


def claimed_row(row: Mapping[str, Any], deadline: float) -> Claimed:
    note, address = row["notification"], row["address"]
    material = address.get("material") or {}
    return Claimed(
        id=row["id"],
        kind=row["kind"],
        attempt=row["attempt"],
        lease_id=row["lease_id"],
        deadline=deadline,
        notification_id=note["id"],
        notification_kind=note["kind"],
        expires=_when(note["expires_at"]),
        address=Address(
            address["channel"],
            address.get("value") or "",
            {str(k): str(v) for k, v in material.items()},
        ),
    )


def redemption_link(console: str, workspace: str, notification_id: str) -> str:
    """The console's page that redeems this one notification (`redeemBindingLink`, under the
    session of the principal that started the binding): it names the workspace and the
    notification, so no two notifications share a link. The notification id is secret: it is
    carried in the URL fragment, which a browser never sends, so it is in no request target
    and no access log of opening the link (the console's page reads it from the fragment).

    The console link is parsed, never concatenated onto: the reserved bind path is appended to
    its path (any query string it carries is kept as it is, so the path is never inside the
    query and the console's bind-link guard always sees it), then the fragment is set to the id
    (replacing any fragment the console link had)."""
    quote = urllib.parse.quote
    base = urllib.parse.urlsplit(console)
    path = f"{base.path.rstrip('/')}{bind_link_path(workspace)}"
    return urllib.parse.urlunsplit(
        base._replace(path=path, fragment=quote(notification_id, safe=""))
    )


def console_link(api_url: str) -> str:
    """The default console link: the API's `/console/`, appended to its parsed path (any query
    string kept as it is, no fragment), never concatenated onto the URL."""
    base = urllib.parse.urlsplit(api_url)
    return urllib.parse.urlunsplit(
        base._replace(path=f"{base.path.rstrip('/')}/console/", fragment="")
    )


def bind_link_path(workspace: str) -> str:
    """The reserved bind-link path, relative to the console's (console/src/views/runtime.ts
    isBindLink matches it)."""
    return f"/workspaces/{urllib.parse.quote(workspace, safe='')}/notify/links"


def bind_notification(
    claimed: Claimed, adapter: NotifyChannel, console: str, workspace: str
) -> Notification:
    """The bind notification of a claimed row: one `confirm` answer, one-tap where the channel
    can take a press back (buttons and inbound), else on the console, at the link that redeems
    this notification."""
    capabilities = adapter.capabilities
    one_tap = capabilities.buttons and capabilities.inbound
    return Notification(
        id=claimed.notification_id,
        kind="bind",
        item=None,
        question="",
        answers=(AnswerOption("confirm", "Confirm", "one_tap" if one_tap else "console"),),
        link=redemption_link(console, workspace, claimed.notification_id),
        expires=claimed.expires,
    )


class Dispatcher:
    """Claims delivery rows and sends each through its channel's adapter; see the module."""

    def __init__(
        self,
        api: NotifierApi,
        channels: Channels,
        *,
        link: str,
        limit: int = DEFAULT_LIMIT,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
        clock: Callable[[], float] = boot_clock,
    ) -> None:
        self.api, self.channels, self.link = api, channels, link
        self.limit, self.lease_seconds, self.clock = limit, lease_seconds, clock

    def claim(self) -> list[Claimed]:
        """Claim up to `limit` rows; each lease is counted from before the claim was asked."""
        began = self.clock()
        rows = self.api.claim(self.limit, self.lease_seconds)
        return [claimed_row(row, began + self.lease_seconds) for row in rows]

    def _hold(self, claimed: Claimed, why: str) -> str:
        """A row this dispatcher will not send: no outcome is recorded, so it stays claimed
        until its lease lapses (the next claim reaches the rows behind it), then is claimed by
        a dispatcher that has its channel."""
        log.warning("delivery %s not sent here, held until its lease lapses: %s", claimed.id, why)
        return "held"

    def _record(
        self, claimed: Claimed, outcome: str, *, ref: str | None = None, error: str | None = None
    ) -> None:
        status, reply = self.api.record(
            claimed.id, claimed.lease_id, outcome, delivery_ref=ref, error=error
        )
        if status != 200:
            # A lapsed lease (409): the row is another claim's now; nothing here to undo.
            log.warning(
                "delivery %s: outcome %s not recorded (%s: %s)",
                claimed.id,
                outcome,
                status,
                (reply or {}).get("detail", ""),
            )

    def deliver(self, claimed: Claimed) -> str:
        """Send one claimed row and record its outcome; returns what happened."""
        channel = claimed.address.channel
        adapter = self.channels.enabled.get(channel)
        if adapter is None:
            return self._hold(claimed, f"channel {channel!r} is not loaded by this notifier")
        if claimed.kind != "send" or claimed.notification_kind != "bind":
            return self._hold(
                claimed,
                f"a {claimed.kind} delivery of a {claimed.notification_kind} notification is not "
                "delivered by this notifier",
            )
        if self.clock() > claimed.deadline - LEASE_MARGIN_SECONDS:
            log.warning("delivery %s: its lease ran out before the send", claimed.id)
            return "lease_lapsed"
        notification = bind_notification(claimed, adapter, self.link, self.api.workspace)
        try:
            ref = adapter.send(claimed.address, notification)
        except DeliveryFailed as failed:
            outcome = "retryable" if failed.retryable else "permanent"
            self._record(claimed, outcome, error=failed.reason)
            return outcome
        except Exception as error:
            log.warning(
                "delivery %s: ambiguous failure (%s); left for its lease to lapse",
                claimed.id,
                type(error).__name__,
            )
            return "ambiguous"
        self._record(claimed, "sent", ref=ref.ref)
        return "sent"

    def tick(self) -> dict[str, str]:
        """One claim, its rows run by one worker per channel; the outcome of each row by id."""
        rows = self.claim()
        by_channel: dict[str, list[Claimed]] = {}
        for row in rows:
            by_channel.setdefault(row.address.channel, []).append(row)
        outcomes: dict[str, str] = {}

        def work(channel_rows: list[Claimed]) -> None:
            for row in channel_rows:
                try:
                    outcomes[row.id] = self.deliver(row)
                except ApiError as error:
                    # The outcome did not reach the API: the lease lapses and the row is
                    # claimed again, as after an ambiguous failure.
                    log.warning("delivery %s: outcome not recorded: %s", row.id, error)
                    outcomes[row.id] = "unrecorded"

        workers = [
            threading.Thread(target=work, args=(each,), name=f"notify-{channel}")
            for channel, each in by_channel.items()
        ]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        return outcomes

    def run(self, stop: threading.Event, interval: float) -> None:
        """Tick until `stop`; a claim the API does not answer is tried again next time."""
        while not stop.is_set():
            try:
                outcomes = self.tick()
            except ApiError as error:
                log.warning("claim failed: %s", error)
                outcomes = {}
            # A claim that returned rows (held ones included) is followed at once by the next,
            # which reaches the rows behind them; only an empty claim waits.
            if not outcomes:
                stop.wait(interval)
