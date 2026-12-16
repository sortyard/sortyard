"""Acceptance (SY-DEC-042 (5), Build entry 3, second slice): the sortyard-notify service.

CASE 1-8 against the strict fake API (tests/fake_kernel_api.py, served over HTTP, held to
spec/openapi.json) and the strict fake channel (tests/fake_notify_channel.py): the dispatcher
run in-process (`Dispatcher`) and as the `sortyard-notify` entry point (`main`, and the
installed script for the refusals that need no fake channel).
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from typing import Any, ClassVar

import pytest

from sortyard.notify import dispatcher as dispatching
from sortyard.notify import inbound
from sortyard.notify.dispatcher import Dispatcher, NotifierApi
from sortyard.notify.loader import Channels, load_channels
from sortyard.notify.ports import Address, DeliveryRef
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
    # A row of a channel this dispatcher has not loaded (fake2): given back, never sent here.
    other = api.bind("fake2", "carol")
    assert run.tick() == {waiting.delivery: "sent", other.delivery: "released"}
    assert [r.address.value for r in fake.log] == ["bob"]
    assert api.deliveries[other.delivery].state == "pending"
    assert "not loaded" in (api.deliveries[other.delivery].last_error or "")
    assert not Fake2.made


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
