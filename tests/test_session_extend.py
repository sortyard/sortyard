"""Acceptance (sy-session-lives-with-window): a person signs in once and stays signed in for as
long as they keep the console open; a session ends 24 hours after a console window was last open.

CASES 1 to 4 go through the real API service over HTTP on a real Postgres, signed in through the
strict fake adapter. CASE 5 is the console itself (its App), run by Vitest.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from sortyard import principals as p
from sortyard.api import notify, signin
from sortyard.api.signin import SignIn, SignInConfig
from sortyard.auth import jws
from sortyard.auth.fake import FakeProvider
from tests.api_harness import WS, Api, running_api
from tests.pg import requires_postgres
from tests.test_browser_sign_in import (
    PUBLIC,
    Answer,
    begin,
    begin_step_up,
    callback,
    fake_sign_in,
    member,
    nonce,
    send,
    session_of,
    with_cookie,
)
from tests.test_notify_addresses import Person, proven_slack, state

EXTEND = "/v1/session/extend"
DAY = 24 * 3600
#: Room for a slow runner, in seconds.
SLACK = 60
CONSOLE = pathlib.Path(__file__).resolve().parent.parent / "console"


@pytest.fixture
def fake() -> FakeProvider:
    return FakeProvider()


@pytest.fixture
def api(fake: FakeProvider) -> Iterator[Api]:
    yield from running_api(sign_in=SignIn(SignInConfig(PUBLIC, WS, "Fake"), fake))


def stored(api: Api) -> list[tuple[Any, ...]]:
    """Every session as the database holds it, in full."""
    with api.db() as conn:
        return conn.execute("SELECT * FROM sortyard.principal_session ORDER BY id").fetchall()


def ends_in(api: Api, token: str) -> float:
    """The seconds the session has left."""
    with api.db() as conn:
        row = conn.execute(
            "SELECT extract(epoch FROM expires_at - clock_timestamp())"
            " FROM sortyard.principal_session WHERE token_sha256 = %s",
            [hashlib.sha256(token.encode()).hexdigest()],
        ).fetchone()
    assert row is not None
    return float(row[0])


def ending(api: Api, token: str, interval: str) -> None:
    """Time passes: the session now ends `interval` from now."""
    with api.db() as conn:
        conn.execute(
            "UPDATE sortyard.principal_session SET expires_at = now() + %s::interval"
            " WHERE token_sha256 = %s",
            [interval, hashlib.sha256(token.encode()).hexdigest()],
        )


def held(answer: Answer) -> tuple[str, int, str]:
    """The session cookie an answer sets: its value, its Max-Age, its other attributes."""
    found = answer.cookie(signin.SESSION_COOKIE)
    assert found is not None, (answer.status, answer.body)
    age = re.search(r"Max-Age=(\d+)", found[1])
    assert age is not None, found
    return found[0], int(age[1]), found[1].replace(age[0], "Max-Age=")


def extend(api: Api, token: str, console: str) -> Answer:
    return send(api, "POST", EXTEND, headers=with_cookie(token, console))


def held_past(api: Api, lock: str, ends: float, call: Callable[[], Answer]) -> Answer:
    """What ``call`` answers when ``lock``, taken by another transaction, keeps it waiting in the
    database from before ``ends`` (seconds since the epoch) until after it."""
    answers: list[Answer] = []
    thread = threading.Thread(target=lambda: answers.append(call()))
    with api.db() as watch, api.db() as hold, hold.transaction():
        hold.execute(lock)
        thread.start()
        waiting = (
            "SELECT count(*) FROM pg_stat_activity"
            " WHERE datname = current_database() AND wait_event_type = 'Lock'"
        )
        while watch.execute(waiting).fetchone() == (0,):
            assert thread.is_alive() and time.time() < ends, answers
            time.sleep(0.02)
        assert time.time() < ends, "it began to wait only after the end"
        time.sleep(ends - time.time() + 0.2)
        assert thread.is_alive(), answers
    thread.join(10)
    assert len(answers) == 1
    return answers[0]


class SignedIn(Person):
    """A person at the console, by the session their own browser sign-in gave them."""

    def __init__(self, api: Api, person: str, token: str) -> None:
        self.api, self.id, self.token = api, person, token


def about_a_day(seconds: float) -> bool:
    return DAY - SLACK < seconds <= DAY


@requires_postgres
def test_case_1_a_sign_in_with_a_one_hour_ticket_gives_a_24_hour_session(
    api: Api, fake: FakeProvider
) -> None:
    member(api, "alice", "owner")
    state, browser, _ = begin(api)
    code = fake.issue("alice", factor="otp", lifetime=3600, nonce=nonce(api, state))
    done = callback(api, {"state": state, "code": code}, browser)
    token, max_age, _ = held(done)
    assert about_a_day(max_age) and about_a_day(ends_in(api, token))
    who = send(api, "GET", "/v1/session", headers=with_cookie(token))
    left = dt.datetime.fromisoformat(json.loads(who.body)["expires_at"]) - dt.datetime.now(dt.UTC)
    assert about_a_day(left.total_seconds())


@requires_postgres
@pytest.mark.parametrize(
    "lock",
    [
        "LOCK TABLE sortyard.principal_session IN SHARE MODE",
        f"SELECT 1 FROM sortyard.workspace WHERE id = '{WS}' FOR UPDATE",
        "SELECT 1 FROM sortyard.workspace_member FOR UPDATE",
    ],
    ids=["the sessions", "the workspace", "the membership"],
)
def test_case_1_a_ticket_that_ends_before_its_session_is_written_gives_none(
    api: Api, fake: FakeProvider, lock: str
) -> None:
    member(api, "alice", "owner")
    started, browser, _ = begin(api)
    code = fake.issue("alice", factor="otp", nonce=nonce(api, started), lifetime=3)
    ends = json.loads(jws.b64url_decode(code.split(".")[1]))["exp"]
    done = held_past(
        api, lock, ends, lambda: callback(api, {"state": started, "code": code}, browser)
    )
    assert done.error == "expired", done.location
    assert done.cookie(signin.SESSION_COOKIE) is None and stored(api) == []


@requires_postgres
def test_case_2_extending_moves_the_same_sessions_end_and_sends_its_cookie(
    api: Api, fake: FakeProvider
) -> None:
    alice = member(api, "alice", "viewer")
    signed_in = fake_sign_in(api, fake, "alice")
    token, _, attributes = held(signed_in)
    ending(api, token, "5 minutes")
    before = stored(api)
    answer = extend(api, token, alice)
    assert answer.status == 200, answer.body
    again, max_age, same = held(answer)
    assert again == token and about_a_day(max_age) and same == attributes
    assert about_a_day(ends_in(api, token))
    assert len(stored(api)) == len(before) == 1  # the same session, and no other
    assert stored(api)[0][0] == before[0][0]
    ends = json.loads(answer.body)["expires_at"]
    who = send(api, "GET", "/v1/session", headers=with_cookie(token, alice))
    assert who.status == 200 and json.loads(who.body)["expires_at"] == ends
    # Header names count in any casing.
    ending(api, token, "5 minutes")
    spelled = {"COOKIE": f"{signin.SESSION_COOKIE}={token}", "x-sortyard-CONSOLE": alice}
    assert send(api, "POST", EXTEND, headers=spelled).status == 200
    assert about_a_day(ends_in(api, token))
    # It never shortens one.
    ending(api, token, "3 days")
    longer = stored(api)
    assert extend(api, token, alice).status == 200
    assert stored(api) == longer


@requires_postgres
def test_case_3_what_may_not_be_extended_is_refused_and_changes_nothing(
    api: Api, fake: FakeProvider
) -> None:
    people = {name: member(api, name, "member") for name in ("ended", "out", "removed", "live")}
    tokens = {name: session_of(fake_sign_in(api, fake, name)) for name in people}
    ending(api, tokens["ended"], "-1 second")
    signed_out = send(
        api, "POST", "/v1/auth/sign-out", headers=with_cookie(tokens["out"], people["out"])
    )
    assert signed_out.status == 204
    owner = member(api, "owner", "owner")
    with api.db() as conn:
        actor = p.member(conn, WS, owner)
        assert actor is not None
        p.remove_member(conn, actor, None, people["removed"])
    before = stored(api)

    live = tokens["live"]
    cookie = {"Cookie": f"{signin.SESSION_COOKIE}={live}"}
    refused = {
        name: extend(api, tokens[name], people[name]) for name in ("ended", "out", "removed")
    }
    refused["another person's tab"] = extend(api, live, people["out"])
    refused["no person named"] = extend(api, live, "1")
    refused["nothing"] = send(api, "POST", EXTEND)
    assert {name: a.status for name, a in refused.items()} == dict.fromkeys(refused, 401)
    bearers = {role: api.tokens[role] for role in ("admin", "filer", "conductor")}
    bearers["session as a bearer"] = live
    forbidden = {
        name: send(api, "POST", EXTEND, headers={"Authorization": f"Bearer {t}"})
        for name, t in bearers.items()
    }
    # A token beside a live cookie: the token is the caller, as everywhere, however the header's
    # name is spelled.
    beside = with_cookie(live, people["live"])
    for name in ("Authorization", "authorization", "AUTHORIZATION", "aUtHoRiZaTiOn"):
        both = {**beside, name: f"Bearer {api.tokens['admin']}"}
        forbidden[f"both, {name}"] = send(api, "POST", EXTEND, headers=both)
        unknown = {**beside, name: "Bearer unknown"}
        assert send(api, "GET", "/v1/session", headers=unknown).status == 401, name
    forbidden["no console header"] = send(api, "POST", EXTEND, headers=cookie)
    assert {name: a.status for name, a in forbidden.items()} == dict.fromkeys(forbidden, 403)
    for name, answer in {**refused, **forbidden}.items():
        assert answer.headers.get_all("Set-Cookie") is None, name
    assert stored(api) == before


@requires_postgres
@pytest.mark.parametrize(
    "lock",
    [
        "LOCK TABLE sortyard.principal_session IN SHARE MODE",
        "SELECT 1 FROM sortyard.principal_session FOR UPDATE",
        "SELECT 1 FROM sortyard.workspace_member FOR UPDATE",
    ],
    ids=["the write", "the session", "the membership"],
)
def test_case_3_a_session_that_ends_while_its_extension_waits_is_not_revived(
    api: Api, fake: FakeProvider, lock: str
) -> None:
    alice = member(api, "alice", "member")
    token = session_of(fake_sign_in(api, fake, "alice"))
    ending(api, token, "2 seconds")
    before, ends = stored(api), time.time() + ends_in(api, token)
    answer = held_past(api, lock, ends, lambda: extend(api, token, alice))
    assert answer.status == 401, answer.body
    assert answer.headers.get_all("Set-Cookie") is None and stored(api) == before


@requires_postgres
def test_case_4_extending_leaves_the_second_factor_time_as_it_is(
    api: Api, fake: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(notify.CHANNELS_ENV, "slack")
    alice = member(api, "alice", "member")
    token = session_of(fake_sign_in(api, fake, "alice"))
    console = SignedIn(api, alice, token)

    def accepts(binding: str) -> tuple[int, str | None, str]:
        """She accepts a proven address, which asks for a fresh second factor: the answer's
        status and reason, and the binding's state after it."""
        answer = console.call("POST", f"/bindings/{binding}/accept")
        return answer.status, answer.body.get("reason_code"), state(api, binding)

    asked = (401, "step_up_required", "proven")
    first, second = proven_slack(api, console)[0], proven_slack(api, console)[0]

    def factor() -> tuple[Any, ...] | None:
        with api.db() as conn:
            return conn.execute(
                "SELECT second_factor_at, second_factor_at_source, second_factor_asserted,"
                " second_factor_waiver FROM sortyard.principal_session"
            ).fetchone()

    signed_in = factor()
    assert extend(api, token, alice).status == 200
    assert factor() == signed_in and accepts(first) == asked

    started = begin_step_up(api, token)
    sent = re.search(r"[?&]state=([^&]+)", started.location)
    bound = started.cookie(signin.BROWSER_COOKIE)
    assert sent is not None and bound is not None, started.location
    code = fake.issue("alice", factor="otp", nonce=nonce(api, sent[1]))
    assert callback(api, {"state": sent[1], "code": code}, bound[0]).error is None
    stepped = factor()
    assert stepped != signed_in
    assert extend(api, token, alice).status == 200
    assert factor() == stepped and accepts(first) == (200, None, "live")
    # Once the factor is older than the step-up age, an extended session is asked again.
    with api.db() as conn:
        conn.execute(
            "UPDATE sortyard.principal_session"
            " SET second_factor_at = second_factor_at - interval '1 hour'"
        )
    assert extend(api, token, alice).status == 200
    assert accepts(second) == asked


def test_case_5_an_open_console_extends_at_start_and_every_30_minutes(
    tmp_path: pathlib.Path,
) -> None:
    if not (CONSOLE / "node_modules").is_dir():
        why = "the console is not installed: run `npm ci` in console/"
        if os.environ.get("SORTYARD_REQUIRE_CONSOLE") == "1":
            pytest.fail(f"{why}; SORTYARD_REQUIRE_CONSOLE=1 requires it")
        pytest.skip(why)
    report = tmp_path / "vitest.json"
    argv = ["npx", "vitest", "run", "src/shell/extend.test.tsx", "--reporter=json"]
    argv.append(f"--outputFile.json={report}")
    done = subprocess.run(argv, cwd=CONSOLE, capture_output=True, text=True, timeout=600)
    assert report.is_file(), done.stdout + done.stderr
    results = json.loads(report.read_text())["testResults"]
    shown = {t["title"]: t["status"] for suite in results for t in suite["assertionResults"]}
    assert done.returncode == 0, results
    cases = {title: status for title, status in shown.items() if title.startswith("CASE 5:")}
    assert len(cases) == 2 and set(cases.values()) == {"passed"}, shown
