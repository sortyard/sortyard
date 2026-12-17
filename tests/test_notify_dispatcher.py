"""Acceptance (SY-DEC-042 (5), Build entry 3, second slice): the sortyard-notify service.

CASE 1-8 against the strict fake API (tests/fake_kernel_api.py, served over HTTP, held to
spec/openapi.json) and the strict fake channel (tests/fake_notify_channel.py): the dispatcher
run in-process (`Dispatcher`) and as the `sortyard-notify` entry point (`main`, and the
installed script for the refusals that need no fake channel).
"""

from __future__ import annotations

import contextlib
import http.server
import json
import os
import pathlib
import re
import shutil
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from typing import Any, ClassVar

import pytest

from sortyard.notify import dispatcher as dispatching
from sortyard.notify import inbound
from sortyard.notify.dispatcher import Dispatcher, NotifierApi, console_link
from sortyard.notify.loader import Channels, NotifyConfigError, load_channels
from sortyard.notify.ports import Address, Answer, DeliveryRef
from sortyard.services import notify as service
from tests.fake_kernel_api import FakeKernelApi, serving
from tests.fake_notify_channel import SIGNATURE_HEADER, FakeChannel, FakeChannel2, install

WORKSPACE = "ws-notify"
KEY = b"fake-signing-key"


class Fake(FakeChannel):
    """The fake channel, its instances kept so a test reaches the one the service built."""

    made: ClassVar[list[FakeChannel]] = []

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        Fake.made.append(self)


class Fake2(FakeChannel2):
    made: ClassVar[list[FakeChannel]] = []

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        Fake2.made.append(self)


@pytest.fixture
def api() -> Iterator[FakeKernelApi]:
    fake = FakeKernelApi(WORKSPACE, {})
    fake.notify_channels = {"fake", "fake2"}
    with serving(fake):
        yield fake
    # Across every test: no item change was asked, and nothing broke the contract.
    assert not fake.seen("requestItemChange")
    fake.verify()


@pytest.fixture(autouse=True)
def adapters(monkeypatch: pytest.MonkeyPatch) -> None:
    Fake.made, Fake2.made = [], []
    install(monkeypatch, {"fake": Fake, "fake2": Fake2})


def secrets(_channel: str) -> Any:
    return lambda _name: KEY


def channels(names: str = "fake") -> Channels:
    return load_channels({"SORTYARD_NOTIFY_CHANNELS": names}, secrets)


def client(api: FakeKernelApi) -> NotifierApi:
    token = api.token("notifier")
    return NotifierApi(api.url, WORKSPACE, lambda: token)


def dispatcher(api: FakeKernelApi, loaded: Channels, **kwargs: Any) -> Dispatcher:
    return Dispatcher(client(api), loaded, link="https://sortyard.test/console/", **kwargs)


def pending(api: FakeKernelApi, channel: FakeChannel | None, value: str, **material: str) -> Any:
    row = api.bind(channel.channel if channel else "fake", value, material)
    if channel is not None:
        channel.mark(Address(channel.channel, value), "pending")
    return row


# CASE 1


def test_a_pending_bind_row_is_sent_once_and_recorded_sent(api: FakeKernelApi) -> None:
    loaded = channels()
    fake = loaded.enabled["fake"]
    assert isinstance(fake, FakeChannel)
    row = pending(api, fake, "alice", token="t-1")
    assert dispatcher(api, loaded).tick() == {row.delivery: "sent"}
    (sent,) = fake.log
    assert sent.op == "send" and sent.address == Address("fake", "alice", {"token": "t-1"})
    assert sent.notification_id == row.notification
    # The console link names this notification (redeemBindingLink takes its id): no two bind
    # notifications share one. The id is in the fragment, never in a request target.
    assert sent.shown.link == (
        f"https://sortyard.test/console/workspaces/{WORKSPACE}/notify/links#{row.notification}"
    )
    delivery = api.deliveries[row.delivery]
    assert delivery.state == "sent" and delivery.delivery_ref == sent.ref.ref
    assert [a.outcome for a in api.attempts_of(row.delivery)] == ["sent"]


def test_the_entry_point_sends_a_pending_row(
    api: FakeKernelApi, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = tmp_path / "token"
    token.write_text(api.token("notifier") + "\n")
    (tmp_path / "secrets" / "fake").mkdir(parents=True)
    (tmp_path / "secrets" / "fake" / "signing").write_bytes(KEY)
    for name, value in {
        "SORTYARD_API_URL": api.url,
        "SORTYARD_WORKSPACE": WORKSPACE,
        "SORTYARD_NOTIFY_TOKEN_FILE": str(token),
        "SORTYARD_NOTIFY_CHANNELS": "fake",
        "SORTYARD_NOTIFY_SECRETS_DIR": str(tmp_path / "secrets"),
    }.items():
        monkeypatch.setenv(name, value)
    row = api.bind("fake", "alice", {"token": "t-1"})
    real_init = Fake.__init__

    def marked(self: Fake, *args: Any) -> None:
        real_init(self, *args)
        self.mark(Address("fake", "alice"), "pending")

    monkeypatch.setattr(Fake, "__init__", marked)
    assert service.main(["--once"]) == 0
    (fake,) = Fake.made
    (sent,) = fake.log
    assert sent.address == Address("fake", "alice", {"token": "t-1"})
    assert api.deliveries[row.delivery].state == "sent"
    assert len(api.attempts_of(row.delivery)) == 1


# CASE 2


def test_a_retryable_failure_is_recorded_and_sent_again(api: FakeKernelApi) -> None:
    loaded = channels()
    fake = loaded.enabled["fake"]
    assert isinstance(fake, FakeChannel)
    row = pending(api, fake, "alice")
    fake.fail_next("send", "retryable")
    run = dispatcher(api, loaded)
    assert run.tick() == {row.delivery: "retryable"}
    assert api.deliveries[row.delivery].state == "pending"
    assert run.tick() == {row.delivery: "sent"}
    assert api.deliveries[row.delivery].state == "sent"
    assert [a.outcome for a in api.attempts_of(row.delivery)] == ["retryable", "sent"]


# CASE 3


def test_a_permanent_failure_is_recorded_once_and_marks_the_binding_failing(
    api: FakeKernelApi,
) -> None:
    loaded = channels()
    fake = loaded.enabled["fake"]
    assert isinstance(fake, FakeChannel)
    row = pending(api, fake, "alice")
    fake.fail_next("send", "permanent")
    run = dispatcher(api, loaded)
    (claimed,) = run.claim()
    # The binding went live while the row was held (its owner confirmed by another route): a
    # permanent outcome marks a live binding failing (recordDeliveryOutcome).
    api.bindings[row.binding].state = "live"
    assert run.deliver(claimed) == "permanent"
    assert api.bindings[row.binding].state == "failing"
    assert api.deliveries[row.delivery].state == "failed"
    api.advance(3600)
    assert run.tick() == {}
    assert [a.outcome for a in api.attempts_of(row.delivery)] == ["permanent"]
    assert len(api.seen("recordDeliveryOutcome")) == 1


# CASE 4


def test_an_ambiguous_failure_records_nothing_and_is_resent_after_the_lease(
    api: FakeKernelApi,
) -> None:
    loaded = channels()
    fake = loaded.enabled["fake"]
    assert isinstance(fake, FakeChannel)
    row = pending(api, fake, "alice")
    fake.fail_next("send", "ambiguous")
    run = dispatcher(api, loaded)
    assert run.tick() == {row.delivery: "ambiguous"}
    assert not api.seen("recordDeliveryOutcome")
    assert run.tick() == {}  # still held under the first lease
    api.advance(61)
    assert run.tick() == {row.delivery: "sent"}
    assert [r.notification_id for r in fake.log] == [row.notification, row.notification]
    assert [a.outcome for a in api.attempts_of(row.delivery)] == ["lease_lapsed", "sent"]


# CASE 5


def test_two_dispatchers_send_each_row_exactly_once(api: FakeKernelApi) -> None:
    loaded = channels()
    fake = loaded.enabled["fake"]
    assert isinstance(fake, FakeChannel)
    rows = [pending(api, fake, f"user{n}") for n in range(5)]
    holding: dict[str, str] = {}
    overlaps: list[str] = []
    lock = threading.Lock()
    real_send = fake.send

    def slow_send(address: Address, notification: Any) -> DeliveryRef:
        with lock:
            if notification.id in holding:
                overlaps.append(notification.id)
            holding[notification.id] = threading.current_thread().name
        time.sleep(0.02)
        try:
            return real_send(address, notification)
        finally:
            with lock:
                holding.pop(notification.id, None)

    fake.send = slow_send  # type: ignore[method-assign]
    one, two = dispatcher(api, loaded, limit=2), dispatcher(api, loaded, limit=2)
    done: list[dict[str, str]] = []

    def drain(run: Dispatcher) -> None:
        for _ in range(5):
            done.append(run.tick())

    workers = [threading.Thread(target=drain, args=(run,)) for run in (one, two)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    assert not overlaps
    sent = sorted(r.notification_id for r in fake.log)
    assert sent == sorted(row.notification for row in rows)
    for row in rows:
        assert api.deliveries[row.delivery].state == "sent"
        assert len(api.attempts_of(row.delivery)) == 1
    claimed = [d for tick in done for d in tick]
    assert sorted(claimed) == sorted(row.delivery for row in rows)


# CASE 6


def test_no_send_without_an_eligible_claimed_row_of_a_loaded_channel(api: FakeKernelApi) -> None:
    loaded = channels()
    fake = loaded.enabled["fake"]
    assert isinstance(fake, FakeChannel)
    run = dispatcher(api, loaded)
    # Closed ineligible at claim: its binding is no longer pending.
    gone = pending(api, fake, "alice")
    api.bindings[gone.binding].state = "revoked"
    assert run.tick() == {}
    assert api.deliveries[gone.delivery].state == "ineligible"
    # A claim that returns no row.
    waiting = pending(api, fake, "bob")
    api.claim_nothing = True
    assert run.tick() == {}
    api.claim_nothing = False
    assert fake.log == []
    # A row of a channel this dispatcher has not loaded (fake2): held, never sent here; no
    # outcome is recorded, and it is claimed again once its lease lapses.
    other = api.bind("fake2", "carol")
    assert run.tick() == {waiting.delivery: "sent", other.delivery: "held"}
    assert [r.address.value for r in fake.log] == ["bob"]
    assert api.deliveries[other.delivery].state == "claimed"
    assert len(api.seen("recordDeliveryOutcome")) == 1
    api.advance(61)
    assert run.tick() == {other.delivery: "held"}
    assert [a.outcome for a in api.attempts_of(other.delivery)] == ["lease_lapsed", None]
    assert [r.address.value for r in fake.log] == ["bob"]
    assert not Fake2.made


def test_rows_of_an_unloaded_channel_do_not_starve_the_rows_behind_them(
    api: FakeKernelApi,
) -> None:
    """Ten older fake2 rows fill a claim of ten; the loaded fake row behind them is still sent:
    the held rows stay claimed, so the next claim reaches it."""
    loaded = channels()
    fake = loaded.enabled["fake"]
    assert isinstance(fake, FakeChannel)
    others = [api.bind("fake2", f"user{n}") for n in range(10)]
    behind = pending(api, fake, "alice")
    run = dispatcher(api, loaded, limit=10)
    assert run.tick() == {row.delivery: "held" for row in others}
    assert run.tick() == {behind.delivery: "sent"}
    assert api.deliveries[behind.delivery].state == "sent"
    assert [r.notification_id for r in fake.log] == [behind.notification]
    # And `run` gets there by itself: a claim of held rows only is followed at once by the next.
    api.advance(61)
    later = pending(api, fake, "bob")
    stop = threading.Event()
    real_tick, ticks = run.tick, []

    def tick() -> dict[str, str]:
        done = real_tick()
        ticks.append(done)
        if later.delivery in done:
            stop.set()
        return done

    run.tick = tick  # type: ignore[method-assign]
    worker = threading.Thread(target=run.run, args=(stop, 30.0))
    worker.start()
    worker.join(10)
    stop.set()
    assert not worker.is_alive()
    assert api.deliveries[later.delivery].state == "sent"
    assert len(ticks) == 2


# CASE 7


def post(url: str, body: bytes, headers: dict[str, str]) -> tuple[int, Any]:
    request = urllib.request.Request(url, data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=10) as reply:
            return reply.status, json.loads(reply.read())
    except urllib.error.HTTPError as error:
        with error:
            return error.code, json.loads(error.read() or b"null")


def test_the_inbound_endpoint_submits_only_verified_answers(
    api: FakeKernelApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(monkeypatch, {"fake": Fake, "fake2": FakeChannel2.configured(inbound=False)})
    loaded = channels("fake,fake2")
    fake = loaded.enabled["fake"]
    assert isinstance(fake, FakeChannel)
    row = pending(api, fake, "alice")
    made = inbound.server(loaded, client(api), "127.0.0.1", 0)
    inbound.serve_in_background(made)
    base = f"http://127.0.0.1:{made.server_address[1]}"
    try:
        with urllib.request.urlopen(base + "/healthz", timeout=10) as reply:
            assert reply.status == 200
        # A bad signature: 401, nothing submitted.
        press = fake.press(Address("fake", "alice"), row.notification, "confirm")
        bad = dict(press.headers, **{SIGNATURE_HEADER: "0" * 64})
        assert post(base + "/notify/fake", press.body, bad)[0] == 401
        assert not api.seen("submitNotificationAnswer")
        # Signed but not a press: 200, nothing submitted.
        other = fake.request(b'{"type": "hello"}')
        assert post(base + "/notify/fake", other.body, dict(other.headers))[0] == 200
        assert not api.seen("submitNotificationAnswer")
        # A channel whose adapter has no inbound: no endpoint.
        assert post(base + "/notify/fake2", press.body, dict(press.headers))[0] == 404
        assert post(base + "/notify/nothing", press.body, dict(press.headers))[0] == 404
        # The signed press: exactly one submit, carrying the Answer receive built.
        assert post(base + "/notify/fake", press.body, dict(press.headers))[0] == 200
        (submitted,) = api.seen("submitNotificationAnswer")
        answer = fake.receive(press)
        assert submitted.body == {
            "notification_id": answer.notification_id,
            "answer": answer.answer,
            "address": {"channel": "fake", "value": "alice"},
            "interaction": answer.interaction,
        }
        assert api.bindings[row.binding].state == "proven"
    finally:
        made.shutdown()
        made.server_close()


# CASE 8


def refused(capsys: pytest.CaptureFixture[str]) -> str:
    return capsys.readouterr().err


@pytest.fixture
def started_env(
    api: FakeKernelApi, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> pathlib.Path:
    token = tmp_path / "token"
    token.write_text(api.token("notifier"))
    for name, value in {
        "SORTYARD_API_URL": api.url,
        "SORTYARD_WORKSPACE": WORKSPACE,
        "SORTYARD_NOTIFY_TOKEN_FILE": str(token),
        "SORTYARD_NOTIFY_CHANNELS": "fake",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(service, "_secret_reader", lambda _dir: secrets)
    api.bind("fake", "alice")
    return token


def test_the_entry_point_refuses_to_start_naming_the_cause(
    api: FakeKernelApi,
    started_env: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # No token file.
    monkeypatch.setenv("SORTYARD_NOTIFY_TOKEN_FILE", str(started_env.parent / "missing"))
    assert service.main(["--once"]) != 0
    assert "SORTYARD_NOTIFY_TOKEN_FILE" in refused(capsys)
    monkeypatch.delenv("SORTYARD_NOTIFY_TOKEN_FILE")
    assert service.main(["--once"]) != 0
    assert "SORTYARD_NOTIFY_TOKEN_FILE" in refused(capsys)
    monkeypatch.setenv("SORTYARD_NOTIFY_TOKEN_FILE", str(started_env))
    # An unknown channel name.
    monkeypatch.setenv("SORTYARD_NOTIFY_CHANNELS", "fake,nosuch")
    assert service.main(["--once"]) != 0
    assert "'nosuch' names no notify channel" in refused(capsys)
    monkeypatch.setenv("SORTYARD_NOTIFY_CHANNELS", "fake")

    # The boot clock unreadable.
    def unreadable() -> float:
        raise OSError(22, "Invalid argument")

    monkeypatch.setattr(dispatching, "boot_clock", unreadable)
    assert service.main(["--once"]) != 0
    assert "boot clock (CLOCK_BOOTTIME)" in refused(capsys)
    assert not api.seen("claimDeliveries")
    assert not Fake.made


def test_the_installed_script_refuses_without_a_token_or_with_an_unknown_channel(
    api: FakeKernelApi, tmp_path: pathlib.Path
) -> None:
    script = shutil.which("sortyard-notify") or str(
        pathlib.Path(sys.executable).with_name("sortyard-notify")
    )
    env = {
        **os.environ,
        "SORTYARD_API_URL": api.url,
        "SORTYARD_WORKSPACE": WORKSPACE,
        "SORTYARD_NOTIFY_TOKEN_FILE": str(tmp_path / "missing"),
        "SORTYARD_NOTIFY_CHANNELS": "",
    }
    api.bind("fake", "alice")
    done = subprocess.run([script, "--once"], env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode != 0 and "SORTYARD_NOTIFY_TOKEN_FILE" in done.stderr
    token = tmp_path / "token"
    token.write_text(api.token("notifier"))
    env.update(SORTYARD_NOTIFY_TOKEN_FILE=str(token), SORTYARD_NOTIFY_CHANNELS="nosuch")
    done = subprocess.run([script, "--once"], env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode != 0 and "'nosuch' names no notify channel" in done.stderr
    assert not api.seen("claimDeliveries")


# The notifier's calls to the API: no redirect followed, every incomplete answer a transport
# failure.


class Raw:
    """A TCP server answering every connection with the same raw bytes, keeping what it got."""

    def __init__(self, answer: Callable[[bytes], bytes]) -> None:
        self.answer = answer
        self.got: list[bytes] = []
        made = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                self.request.settimeout(5)
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = self.request.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                made.got.append(data)
                self.request.sendall(made.answer(data))

        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def test_the_notifier_token_never_follows_a_redirect() -> None:
    elsewhere = Raw(lambda _: b'HTTP/1.1 200 OK\r\nContent-Length: 13\r\n\r\n{"items": []}')
    for status in (301, 302, 303, 307, 308):
        moved = (
            f"HTTP/1.1 {status} Moved\r\nLocation: {elsewhere.url}/v1/x\r\n"
            "Content-Length: 0\r\n\r\n"
        ).encode()
        redirector = Raw(lambda _, moved=moved: moved)  # type: ignore[misc]
        try:
            api = NotifierApi(redirector.url, WORKSPACE, lambda: "sy_notifier_secret")
            with pytest.raises(dispatching.ApiError) as raised:
                api.claim(1, 60)
            assert raised.value.status == status
            # Every call goes the same way: the outcome and the answer too.
            assert api.record("dlv-1", "lease-1", "sent", delivery_ref="r")[0] == status
            assert redirector.got and all(b"sy_notifier_secret" in got for got in redirector.got)
        finally:
            redirector.close()
    assert elsewhere.got == []
    elsewhere.close()


def test_a_truncated_answer_from_the_api_is_a_transport_failure_and_the_loop_goes_on(
    api: FakeKernelApi,
) -> None:
    for answer in (
        b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n{"it',
        b'HTTP/1.1 500 Oops\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n{"de',
    ):
        truncated = Raw(lambda _, answer=answer: answer)  # type: ignore[misc]
        try:
            notifier = NotifierApi(truncated.url, WORKSPACE, lambda: "t")
            with pytest.raises(dispatching.ApiError):
                notifier.claim(1, 60)
            with pytest.raises(dispatching.ApiError) as raised:
                notifier.record("dlv-1", "lease-1", "sent", delivery_ref="r")
            assert raised.value.status == 0
        finally:
            truncated.close()
    # Dispatcher.run outlives a truncated claim and claims again.
    truncated = Raw(lambda _: b"HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\n{")
    try:
        run = Dispatcher(
            NotifierApi(truncated.url, WORKSPACE, lambda: "t"), channels(), link="https://c/"
        )
        stop = threading.Event()
        worker = threading.Thread(target=run.run, args=(stop, 0.01))
        worker.start()
        deadline = time.monotonic() + 10
        while len(truncated.got) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert worker.is_alive()
        stop.set()
        worker.join(10)
        assert len(truncated.got) >= 3
    finally:
        truncated.close()


# The service's own settings never reach an adapter.


@pytest.mark.parametrize("name", ["token", "secrets", "interval", "bind", "outbox", "step"])
def test_a_channel_name_whose_prefix_reads_a_service_setting_is_refused(
    name: str, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    install(monkeypatch, {"fake": Fake, name: Fake2})
    env = {"SORTYARD_NOTIFY_CHANNELS": f"fake,{name}", "SORTYARD_NOTIFY_TOKEN_FILE": "/t"}
    with pytest.raises(NotifyConfigError, match=f"{name!r}.*SORTYARD_NOTIFY_"):
        load_channels(env, secrets)
    assert not Fake2.made


# The inbound endpoint: an answer not stored is never acknowledged; the body is read only for
# an endpoint that exists, only whole, bounded and under a deadline.


@pytest.fixture
def endpoint(api: FakeKernelApi) -> Iterator[tuple[str, FakeChannel, Any]]:
    loaded = channels()
    fake = loaded.enabled["fake"]
    assert isinstance(fake, FakeChannel)
    token = {"value": "not-the-notifier-token"}
    notifier = NotifierApi(api.url, WORKSPACE, lambda: token["value"])
    made = inbound.server(loaded, notifier, "127.0.0.1", 0)
    inbound.serve_in_background(made)
    try:
        yield f"http://127.0.0.1:{made.server_address[1]}", fake, token
    finally:
        made.shutdown()
        made.server_close()


def test_an_answer_the_api_did_not_store_is_not_acknowledged(
    api: FakeKernelApi, endpoint: tuple[str, FakeChannel, Any]
) -> None:
    base, fake, token = endpoint
    row = pending(api, fake, "alice")
    press = fake.press(Address("fake", "alice"), row.notification, "confirm")
    # The notifier's credential refused (401): 502, so the vendor sends it again.
    assert post(base + "/notify/fake", press.body, dict(press.headers))[0] == 502
    assert api.bindings[row.binding].state == "pending"
    # Credentials recovered: the vendor's retry of the same interaction is stored.
    token["value"] = api.token("notifier")
    assert post(base + "/notify/fake", press.body, dict(press.headers))[0] == 200
    assert api.bindings[row.binding].state == "proven"
    # A refusal of the answer itself (already answered, here by another interaction) is final.
    again = fake.press(Address("fake", "alice"), row.notification, "confirm")
    assert again.body != press.body
    assert post(base + "/notify/fake", again.body, dict(again.headers))[0] == 200


@pytest.mark.parametrize(
    ("status", "problem", "answered"),
    [
        (401, {}, 502),
        (403, {"reason_code": "not_a_member"}, 502),
        (400, {}, 502),
        (429, {}, 502),
        (500, {}, 502),
        (307, {}, 502),
        (403, {"reason_code": "wrong_address"}, 200),
        (404, {}, 200),
        (409, {"reason_code": "used"}, 200),
        (422, {}, 200),
    ],
)
def test_only_a_final_refusal_of_the_answer_is_acknowledged(
    status: int, problem: dict[str, str], answered: int
) -> None:
    class Api:
        def submit_answer(self, _answer: Any) -> tuple[int, Any]:
            return status, {"detail": "x", **problem}

    loaded = channels()
    fake = loaded.enabled["fake"]
    assert isinstance(fake, FakeChannel)
    press = fake.press(Address("fake", "alice"), "note-1", "confirm")
    got, _ = inbound.handle(loaded, Api(), "fake", press.headers, press.body)  # type: ignore[arg-type]
    assert got == answered


def raw_post(base: str, head: bytes, body: bytes = b"", wait: float = 10) -> int:
    port = int(base.rsplit(":", 1)[1])
    with socket.create_connection(("127.0.0.1", port), timeout=wait) as sock:
        sock.sendall(head + b"\r\n" + body)
        data = b""
        while b"\r\n" not in data:
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
    return int(data.split(b" ", 2)[1])


def test_the_webhook_reads_a_bounded_body_only_for_an_endpoint_that_exists(
    api: FakeKernelApi,
    endpoint: tuple[str, FakeChannel, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base, fake, _ = endpoint
    row = pending(api, fake, "alice")
    press = fake.press(Address("fake", "alice"), row.notification, "confirm")
    signed = "".join(f"{k}: {v}\r\n" for k, v in press.headers.items() if k != "Content-Length")

    def head(path: str, *lines: str) -> bytes:
        return (f"POST {path} HTTP/1.1\r\nHost: x\r\n{signed}" + "".join(lines)).encode()

    # No endpoint: 404 before a byte of the body is read (none is ever sent here).
    assert raw_post(base, head("/notify/fake2", "Content-Length: 1000\r\n"), wait=5) == 404
    assert raw_post(base, head("/notify/nothing", "Content-Length: 99999999\r\n"), wait=5) == 404
    # Lengths that are not one bounded count of digits.
    assert raw_post(base, head("/notify/fake")) == 411
    assert raw_post(base, head("/notify/fake", "Transfer-Encoding: chunked\r\n")) == 411
    for bad in ("-1", "+5", "1e3", " ", "0x10", "1, 1"):
        assert raw_post(base, head("/notify/fake", f"Content-Length: {bad}\r\n")) == 400, bad
    two = head("/notify/fake", "Content-Length: 5\r\n", "Content-Length: 5\r\n")
    assert raw_post(base, two, b"12345") == 400
    big = f"Content-Length: {inbound.MAX_BODY + 1}\r\n"
    assert raw_post(base, head("/notify/fake", big)) == 413
    # A body that stalls: cut off at the deadline, nothing handed on.
    monkeypatch.setattr(inbound._Handler, "read_seconds", 0.5)
    began = time.monotonic()
    stalled = head("/notify/fake", f"Content-Length: {len(press.body)}\r\n")
    assert raw_post(base, stalled, press.body[:5]) == 408
    assert time.monotonic() - began < 5
    assert not api.seen("submitNotificationAnswer")
    assert api.bindings[row.binding].state == "pending"


def test_a_client_that_trickles_its_request_is_cut_off_at_one_deadline_from_accept(
    api: FakeKernelApi,
    endpoint: tuple[str, FakeChannel, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base, fake, _ = endpoint
    row = pending(api, fake, "alice")
    press = fake.press(Address("fake", "alice"), row.notification, "confirm")
    signed = "".join(f"{k}: {v}\r\n" for k, v in press.headers.items() if k != "Content-Length")
    monkeypatch.setattr(inbound._Handler, "read_seconds", 1.0)
    port = int(base.rsplit(":", 1)[1])
    head = (
        f"POST /notify/fake HTTP/1.1\r\nHost: x\r\n{signed}"
        f"Content-Length: {len(press.body)}\r\n\r\n"
    ).encode()

    def trickle(data: bytes) -> tuple[bytes, float]:
        """Send `data` a byte every 0.05 s (each read makes progress); what came back, when."""
        began = time.monotonic()
        with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
            try:
                for byte in data:
                    sock.sendall(bytes([byte]))
                    time.sleep(0.05)
                    if time.monotonic() - began > 6:
                        break
            except OSError:
                pass  # cut off
            got = b""
            with contextlib.suppress(OSError):
                while chunk := sock.recv(4096):
                    got += chunk
        return got, time.monotonic() - began

    # Headers trickled: dropped at the deadline, unanswered.
    got, took = trickle(head + press.body)
    assert got == b"" and took < 4
    # Headers whole, the body trickled: 408 at the deadline from accept, nothing handed on.
    began = time.monotonic()
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        sock.sendall(head)
        answered = b""
        with contextlib.suppress(OSError):
            for byte in press.body * 100:
                sock.sendall(bytes([byte]))
                time.sleep(0.05)
                if time.monotonic() - began > 6:
                    break
        with contextlib.suppress(OSError):
            while chunk := sock.recv(4096):
                answered += chunk
    assert answered.startswith(b"HTTP/1.0 408") or answered.startswith(b"HTTP/1.1 408")
    assert time.monotonic() - began < 4
    assert not api.seen("submitNotificationAnswer")
    assert api.bindings[row.binding].state == "pending"


def test_opening_a_bind_link_puts_no_notification_id_in_the_request_target(
    api: FakeKernelApi,
) -> None:
    lines: list[str] = []

    class Console(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            lines.append(format % args)

    console = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Console)
    threading.Thread(target=console.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{console.server_address[1]}/console/"
        loaded = channels()
        fake = loaded.enabled["fake"]
        assert isinstance(fake, FakeChannel)
        row = pending(api, fake, "alice")
        run = Dispatcher(client(api), loaded, link=url)
        assert run.tick() == {row.delivery: "sent"}
        (sent,) = fake.log
        link = sent.shown.link
        assert row.notification in urllib.parse.urlsplit(link).fragment
        with urllib.request.urlopen(link, timeout=10) as reply:
            assert reply.status == 200
        # The access log of opening the link: the request line holds no id.
        assert lines and all(row.notification not in line for line in lines)
        assert any(f"/workspaces/{WORKSPACE}/notify/links " in line for line in lines)
    finally:
        console.shutdown()
        console.server_close()


@pytest.mark.parametrize(
    "console",
    [
        "https://sortyard.test/console/?tenant=a&x=1",
        "https://sortyard.test/console?tenant=a",
        "https://sortyard.test/console/",
        "https://sortyard.test/console",
        "https://sortyard.test/console/?tenant=a#/board",
    ],
)
def test_a_bind_link_appends_the_reserved_path_to_the_console_path_not_its_query(
    api: FakeKernelApi, console: str
) -> None:
    # SORTYARD_NOTIFY_LINK with a query string, with a trailing slash and without: the bind path
    # is the link's path (so the console's bind-link guard sees it), its query is the console's
    # own and holds no id, and the id is the fragment alone.
    loaded = channels()
    fake = loaded.enabled["fake"]
    assert isinstance(fake, FakeChannel)
    row = pending(api, fake, "alice")
    run = Dispatcher(client(api), loaded, link=console)
    assert run.tick() == {row.delivery: "sent"}
    (sent,) = fake.log
    base, link = urllib.parse.urlsplit(console), urllib.parse.urlsplit(sent.shown.link)
    assert (link.scheme, link.netloc) == (base.scheme, base.netloc)
    assert link.path == f"/console/workspaces/{WORKSPACE}/notify/links"
    assert re.search(r"/workspaces/[^/]+/notify/links/?$", link.path)  # runtime.ts isBindLink
    assert link.query == base.query
    assert row.notification not in link.query and "notify" not in link.query
    assert link.fragment == row.notification


@pytest.mark.parametrize(
    ("api_url", "expected"),
    [
        ("https://k.test", "https://k.test/console/"),
        ("https://k.test/", "https://k.test/console/"),
        ("https://k.test/api?x=1", "https://k.test/api/console/?x=1"),
    ],
)
def test_the_default_console_link_appends_console_to_the_api_path(
    api_url: str, expected: str
) -> None:
    assert console_link(api_url) == expected


def test_an_answer_whose_refusal_arrived_truncated_is_not_acknowledged(
    api: FakeKernelApi,
) -> None:
    # A final refusal's status (404), its body cut short: not a whole answer, so not trusted
    # to say the answer was refused; the vendor is answered 502 and sends it again.
    for status in (404, 409, 422, 403):
        cut = Raw(
            lambda _, status=status: (  # type: ignore[misc]
                f"HTTP/1.1 {status} No\r\nContent-Type: application/json\r\n"
                'Content-Length: 100\r\n\r\n{"reason_code": "wrong_address"'
            ).encode()
        )
        try:
            loaded = channels()
            fake = loaded.enabled["fake"]
            assert isinstance(fake, FakeChannel)
            notifier = NotifierApi(cut.url, WORKSPACE, lambda: "t")
            with pytest.raises(dispatching.ApiError) as raised:
                notifier.submit_answer(Answer("note-1", "confirm", Address("fake", "alice"), "i-1"))
            assert raised.value.status == 0
            press = fake.press(Address("fake", "alice"), "note-1", "confirm")
            made = inbound.server(loaded, notifier, "127.0.0.1", 0)
            inbound.serve_in_background(made)
            try:
                got = post(
                    f"http://127.0.0.1:{made.server_address[1]}/notify/fake",
                    press.body,
                    dict(press.headers),
                )
                assert got[0] == 502
            finally:
                made.shutdown()
                made.server_close()
        finally:
            cut.close()
