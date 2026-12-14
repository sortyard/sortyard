"""Acceptance (sy-dep-retry-github): GitHub calls survive short network drops.

`HttpGitHub` against the strict fake of `tests/fake_github.py`, served over real HTTP; the fake
drops connections or answers chosen statuses for the next requests (`fail_next`). The sleep and
the clock are injected: no test waits.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass

import pytest

from sortyard.lane.github import GitHubError, HttpGitHub, Token, _redacted
from tests.fake_github import APP_ID, DROP, KEY, PEM, FakeGitHub, FakeRepo, Fault, serving

REPO = "walwarden/app"
BRANCH = "sortyard/ITEM-1"
PULLS_GET = "pulls/get"
MINT = "apps/create-installation-access-token"


@dataclass
class World:
    fake: FakeGitHub
    port: HttpGitHub
    repo: FakeRepo
    token: Token
    number: int
    sleeps: list[float]
    now: list[float]

    def calls(self, operation: str) -> int:
        return len(self.fake.seen(operation))


@pytest.fixture
def w() -> Iterator[World]:
    now = [time.time()]
    fake = FakeGitHub(APP_ID, KEY.public_key(), clock=lambda: now[0])
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    with serving(fake) as url:
        port = HttpGitHub(APP_ID, PEM, base_url=url, sleep=sleep, clock=lambda: now[0])
        repo = fake.repo(REPO)
        fake.push(repo, BRANCH)
        token = port.token(REPO, {"pull_requests": "write", "contents": "write"})
        pull = port.open_pull(token, REPO, branch=BRANCH, base="main", title="ITEM-1")
        yield World(fake, port, repo, token, pull.number, sleeps, now)
        fake.verify()


def failing(what: Callable[[], object]) -> GitHubError:
    with pytest.raises(GitHubError) as caught:
        what()
    return caught.value


def test_case1_dropped_connections_then_the_pull(w: World) -> None:
    w.fake.fail_next(DROP, DROP)
    pull = w.port.pull(w.token, REPO, w.number)
    assert pull.number == w.number and pull.head == w.repo.refs[f"refs/heads/{BRANCH}"]
    assert w.calls(PULLS_GET) == 3 and w.fake.faulted() == 0
    assert len(w.sleeps) == 2 and 0 < w.sleeps[0] < w.sleeps[1]


def test_case2_server_errors_and_retry_after(w: World) -> None:
    w.fake.fail_next(Fault(502), Fault(502))
    assert w.port.pull(w.token, REPO, w.number).number == w.number
    assert w.calls(PULLS_GET) == 3 and len(w.sleeps) == 2

    w.sleeps.clear()
    w.fake.fail_next(Fault(503, {"Retry-After": "7"}))
    assert w.port.pull(w.token, REPO, w.number).number == w.number
    assert w.sleeps == [7.0] and w.calls(PULLS_GET) == 5


def test_case3_rate_limit_waits_for_the_reset(w: World) -> None:
    reset = int(w.now[0]) + 30
    limited = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(reset)}
    w.fake.fail_next(Fault(429, limited))
    assert w.port.pull(w.token, REPO, w.number).number == w.number
    assert len(w.sleeps) == 1 and w.now[0] == pytest.approx(reset)
    assert w.calls(PULLS_GET) == 2

    # A 403 that says the rate limit is spent is waited out too.
    w.sleeps.clear()
    w.fake.fail_next(Fault(403, {**limited, "x-ratelimit-reset": str(int(w.now[0]) + 12)}))
    assert w.port.pull(w.token, REPO, w.number).number == w.number
    assert w.sleeps and 11 <= w.sleeps[0] <= 12 and w.calls(PULLS_GET) == 4


@pytest.mark.parametrize("status", [404, 422, 403])
def test_case4_refusals_are_not_retried(w: World, status: int) -> None:
    w.fake.fail_next(Fault(status))
    error = failing(lambda: w.port.pull(w.token, REPO, w.number))
    path = f"/repos/{REPO}/pulls/{w.number}"
    assert (error.status, error.said) == (status, "Injected by the test")
    assert str(error) == f"GitHub answered {status} to GET {path}: Injected by the test"
    assert w.calls(PULLS_GET) == 1 and w.sleeps == []
    # GitHub's own 404, for a pull that is not there.
    missing = failing(lambda: w.port.pull(w.token, REPO, 999))
    assert missing.status == 404 and w.calls(PULLS_GET) == 2 and w.sleeps == []


def test_case5_writes_are_sent_once(w: World) -> None:
    head = w.repo.refs[f"refs/heads/{BRANCH}"]
    w.fake.fail_next(DROP)
    merge = failing(lambda: w.port.merge(w.token, REPO, w.number, head, "squash"))
    assert merge.status == 0 and str(merge).startswith(
        f"GitHub answered 0 to PUT /repos/{REPO}/pulls/{w.number}/merge: no answer"
    )
    assert w.calls("pulls/merge") == 1

    w.fake.fail_next(Fault(502))
    assert failing(lambda: w.port.merge(w.token, REPO, w.number, head, "squash")).status == 502
    assert w.calls("pulls/merge") == 2

    w.fake.fail_next(DROP)
    comment = failing(lambda: w.port.comment(w.token, REPO, w.number, "hello"))
    assert comment.status == 0 and w.calls("issues/create-comment") == 1
    assert w.sleeps == []


def test_case6_the_token_mint_is_retried_and_kept_secret(
    w: World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    before = w.calls(MINT)
    w.fake.fail_next(DROP, operation=MINT)
    token = w.port.token(REPO, {"contents": "read"})
    assert token.value in w.fake.minted() and w.calls(MINT) == before + 2
    assert len(w.sleeps) == 1 and caplog.records

    w.fake.fail_next(*[Fault(502)] * 5, operation=MINT)
    error = failing(lambda: w.port.token(REPO, {"contents": "read"}))
    assert error.status == 502 and w.calls(MINT) == before + 7
    w.fake.fail_next(*[DROP] * 5, operation=MINT)
    lost = failing(lambda: w.port.token(REPO, {"contents": "read"}))
    assert lost.status == 0

    said = [record.getMessage() for record in caplog.records] + [str(error), str(lost)]
    for minted in w.fake.minted():
        assert all(minted not in line for line in said)


def test_case7_a_read_that_keeps_failing(w: World) -> None:
    w.fake.fail_next(*[DROP] * 6)
    error = failing(lambda: w.port.pull(w.token, REPO, w.number))
    path = f"/repos/{REPO}/pulls/{w.number}"
    assert error.status == 0 and str(error).startswith(
        f"GitHub answered 0 to GET {path}: no answer"
    )
    assert w.calls(PULLS_GET) == 5 and len(w.sleeps) == 4
    assert w.sleeps == sorted(w.sleeps) and sum(w.sleeps) <= 120
    w.fake.fail_next()  # the sixth fault is still due; the next read takes it and goes on
    assert w.fake.faulted() == 1
    assert w.port.pull(w.token, REPO, w.number).number == w.number


def test_case6_a_reply_that_echoes_a_minted_token_is_redacted(
    w: World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    leaked = w.token.value  # minted before; the mint's own bearer is the App's JWT
    echo = Fault(502, message=f"token {leaked} is bad")
    w.fake.fail_next(*[echo] * 5, operation=MINT)
    error = failing(lambda: w.port.token(REPO, {"contents": "read"}))
    assert error.status == 502 and "[credential]" in error.said
    w.fake.fail_next(*[echo] * 5)  # a read's reply too
    read = failing(lambda: w.port.pull(w.token, REPO, w.number))
    said = [record.getMessage() for record in caplog.records] + [str(error), str(read)]
    assert all(leaked not in line for line in said)


def test_case6_a_mint_echo_of_stateless_and_embedded_tokens_is_redacted(
    w: World, caplog: pytest.LogCaptureFixture
) -> None:
    """No part of a token reaches the retry log or the error: a stateless token (`ghs_`, the
    App's id and a dotted web token) whole or only its signature, a legacy token right after
    `_` or any other character, and a token of no known shape this port minted; those it never
    saw by their shape."""
    caplog.set_level(logging.DEBUG)
    legacy = w.token.value  # minted before, legacy-shaped
    w.fake.token_shape = "stateless"
    stateless = w.port.token(REPO, {"contents": "read"}).value
    assert stateless.startswith(f"ghs_{APP_ID}_eyJ") and stateless.count(".") == 2
    w.fake.token_shape = "opaque"
    opaque = w.port.token(REPO, {"contents": "read"}).value  # only the port knows it
    # Tokens this port never minted: only their shape gives them away.
    other_stateless = f"ghs_{APP_ID}_eyJhbGciOiJSUzI1NiJ9.eyJpaWQiOjQyfQ.c2lnbmF0dXJlLWJ5dGVz"
    other_legacy = "ghs_" + "0123456789abcdef" * 2 + "0123"
    signature = stateless.rsplit(".", 1)[1]
    echoes = [
        f"token {stateless} is bad",
        f"signature {signature} is bad",
        f"token id_{legacy}, x{legacy} and {legacy}.",
        f"token {opaque} is bad",
        f"tokens {other_stateless}; key_{other_legacy}|a{other_legacy}",
    ]
    secret = {
        part
        for token in (legacy, stateless, opaque, other_stateless, other_legacy)
        for part in (token, *token.split("."))
    }
    for echo in echoes:
        caplog.clear()
        w.fake.fail_next(*[Fault(502, message=echo)] * 5, operation=MINT)
        error = failing(lambda: w.port.token(REPO, {"contents": "read"}))
        assert error.status == 502 and "[credential]" in error.said
        retried = [record.getMessage() for record in caplog.records if "try " in record.message]
        assert len(retried) == 4, echo
        said = [*retried, str(error), error.said]
        assert [part for part in secret for line in said if part in line] == [], echo
    # A path that carries a token (a caller's mistake) names it redacted, in the log and error.
    caplog.clear()
    w.fake.fail_next(*[Fault(502)] * 5)
    error = failing(lambda: w.port.checks(w.token, REPO, opaque))
    retried = [record.getMessage() for record in caplog.records if "try " in record.message]
    said = [*retried, str(error)]
    assert len(retried) == 4 and all(opaque not in line for line in said)
    assert all("[credential]" in line for line in said)


def test_case6_a_token_sharing_parts_with_a_minted_one_is_redacted_whole(
    w: World, caplog: pytest.LogCaptureFixture
) -> None:
    """Two stateless tokens of one App and installation share their header and claims and
    differ in their signature. A mint echo of the one minted through another client is taken
    out whole: masking the parts shared with the one this port minted first must not leave the
    other's signature visible, in any retry line or the error."""
    caplog.set_level(logging.DEBUG)
    w.fake.token_shape = "stateless"
    mine = w.port.token(REPO, {"contents": "read"}).value
    other_client = HttpGitHub(
        APP_ID, PEM, base_url=w.fake.url, sleep=w.port._sleep, clock=w.port._clock
    )
    theirs = other_client.token(REPO, {"contents": "read"}).value
    shared, signature = theirs.rsplit(".", 1)
    assert mine.rsplit(".", 1)[0] == shared and mine.rsplit(".", 1)[1] != signature
    for echo in (f"token {theirs} is bad", f"token x_{theirs}, and {theirs}."):
        caplog.clear()
        w.fake.fail_next(*[Fault(502, message=echo)] * 5, operation=MINT)
        error = failing(lambda: w.port.token(REPO, {"contents": "read"}))
        assert error.status == 502 and "[credential]" in error.said
        retried = [record.getMessage() for record in caplog.records if "try " in record.message]
        assert len(retried) == 4, echo
        for line in [*retried, str(error), error.said]:
            assert signature not in line and theirs not in line, line
            assert not any(part in line for part in theirs.split(".")), line


def test_case6_a_signature_holding_a_token_prefix_is_redacted_whole() -> None:
    """A known stateless token's signature echoed alone, with a GitHub token prefix inside it:
    the pattern's match inside it does not hide the signature from its exact match, whichever
    is found first, so no fragment of it is left."""
    signature = "AbC9xYz_ghp_Q1w2E3r4T5y6U7i8O9p0-LkJh"
    token = f"ghs_{APP_ID}_eyJhbGciOiJSUzI1NiJ9.eyJpaWQiOjQyfQ.{signature}"
    for echo in (f"signature {signature} is bad", f"sig={signature}.", f"{signature}"):
        said = _redacted(echo, [token])
        assert "[credential]" in said
        assert not any(signature[i : i + 6] in said for i in range(len(signature) - 5)), said


def test_case6_another_clients_token_in_part_or_opaque_is_redacted(
    w: World, caplog: pytest.LogCaptureFixture
) -> None:
    """Tokens minted through another client, which this port never saw: a stateless one's
    signature echoed alone, and an opaque one whole. Neither has a prefix the pattern knows;
    neither reaches a retry line or the error."""
    caplog.set_level(logging.DEBUG)
    other_client = HttpGitHub(
        APP_ID, PEM, base_url=w.fake.url, sleep=w.port._sleep, clock=w.port._clock
    )
    w.fake.token_shape = "stateless"
    signature = other_client.token(REPO, {"contents": "read"}).value.rsplit(".", 1)[1]
    w.fake.token_shape = "opaque"
    opaque = other_client.token(REPO, {"contents": "read"}).value
    for echo, secret in ((f"signature {signature} is bad", signature), (f"token {opaque}", opaque)):
        caplog.clear()
        w.fake.fail_next(*[Fault(502, message=echo)] * 5, operation=MINT)
        error = failing(lambda: w.port.token(REPO, {"contents": "read"}))
        retried = [record.getMessage() for record in caplog.records if "try " in record.message]
        assert len(retried) == 4 and "[credential]" in error.said, echo
        assert all(secret not in line for line in [*retried, str(error), error.said]), echo
    # A commit's SHA in GitHub's words is kept: it is no secret.
    sha = "0123456789abcdef0123456789abcdef01234567"
    w.fake.fail_next(Fault(422, message=f"No commit found for SHA: {sha}"))
    kept = failing(lambda: w.port.comment(w.token, REPO, w.number, "hello"))
    assert kept.said == f"No commit found for SHA: {sha}"


def test_case6_a_known_token_past_a_long_path_is_redacted_whole(
    w: World, caplog: pytest.LogCaptureFixture
) -> None:
    """A path is redacted whole, however long: a minted token that crosses 2000 characters of
    it leaves no fragment in a retry line or the error."""
    caplog.set_level(logging.DEBUG)
    w.fake.token_shape = "opaque"
    opaque = w.port.token(REPO, {"contents": "read"}).value
    ref = "a" * (1990 - len(f"/repos/{REPO}/commits/")) + opaque
    w.fake.fail_next(*[Fault(502)] * 5)
    error = failing(lambda: w.port.checks(w.token, REPO, ref))
    retried = [record.getMessage() for record in caplog.records if "try " in record.message]
    assert len(retried) == 4
    for line in [*retried, str(error)]:
        assert "[credential]" in line
        assert not any(opaque[i : i + 6] in line for i in range(len(opaque) - 5)), line


def test_case6_the_fallback_keeps_ordinary_words(w: World) -> None:
    """The pattern takes out GitHub's token prefixes only: `height_limit` stays as it is."""
    w.fake.fail_next(Fault(422, message="height_limit and weight_class exceeded"))
    error = failing(lambda: w.port.comment(w.token, REPO, w.number, "hello"))
    assert error.said == "height_limit and weight_class exceeded"


def test_case7_no_try_starts_past_the_budget(w: World) -> None:
    late = w.port._sleep

    def oversleep(seconds: float) -> None:
        late(seconds + 1.0)

    w.port._sleep = oversleep
    began = w.now[0]
    w.fake.fail_next(Fault(503, {"Retry-After": "300"}))
    assert failing(lambda: w.port.pull(w.token, REPO, w.number)).status == 503
    assert w.calls(PULLS_GET) == 1 and w.now[0] == began  # a wait past the budget is not slept
    w.fake.fail_next(*[Fault(503, {"Retry-After": "119"})] * 2)
    assert failing(lambda: w.port.pull(w.token, REPO, w.number)).status == 503
    assert w.calls(PULLS_GET) == 2 and w.fake.faulted() == 1  # woke late: no second try
    w.fake.fail_next()


def test_case3_secondary_limits_and_the_longer_wait(w: World) -> None:
    # A 403 with Retry-After (GitHub's secondary limit) is waited out; a plain 403 is not.
    w.fake.fail_next(Fault(403, {"Retry-After": "7", "x-ratelimit-remaining": "40"}))
    assert w.port.pull(w.token, REPO, w.number).number == w.number
    assert w.sleeps == [7.0] and w.calls(PULLS_GET) == 2
    # With the limit spent, the longer of the reset and Retry-After is waited.
    w.sleeps.clear()
    limited = {
        "x-ratelimit-remaining": "0",
        "x-ratelimit-reset": str(int(w.now[0]) + 10),
        "Retry-After": "45",
    }
    w.fake.fail_next(Fault(429, limited))
    assert w.port.pull(w.token, REPO, w.number).number == w.number
    assert w.sleeps == [45.0] and w.calls(PULLS_GET) == 4


@pytest.mark.parametrize(
    "headers",
    [
        {"Retry-After": "NaN"},
        {"Retry-After": "inf"},
        {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "nan"},
    ],
)
def test_case2_a_wait_that_is_no_number_is_the_backoff(w: World, headers: dict[str, str]) -> None:
    w.fake.fail_next(Fault(429 if "x-ratelimit-reset" in headers else 503, headers))
    assert w.port.pull(w.token, REPO, w.number).number == w.number
    assert len(w.sleeps) == 1 and 0 < w.sleeps[0] <= 5 and w.calls(PULLS_GET) == 2
