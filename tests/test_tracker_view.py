"""Acceptance (SY-V3-LEDGER-AND-VIEW): the tracker reads the projection, and a change goes to
the workflow as a signal.

The API service, the database, the ledger, the item workflow and the engine (its test server)
are all real. The request test sends an HTTP request to the service, which signals the real
workflow through the engine; only the owners and the decision service are fakes.
"""

from __future__ import annotations

import ast
import asyncio
import functools
import pathlib
import re
import secrets
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest

from sortyard.api import auth, handlers, permissions
from sortyard.engine import Engine, Registry
from sortyard.engine.blocking import BlockingEngine
from sortyard.engine.testing import time_skipping_engine
from sortyard.kernel.item import register, start_item
from sortyard.kernel.ledger import Ledger
from sortyard.kernel.states import shipped
from sortyard.services import check_output
from tests.api_harness import ITEM, OTHER_WS, WS, Api, running_api
from tests.kernel_harness import DEADLINE, SILENT, Owners, until
from tests.pg import requires_postgres

SRC = pathlib.Path(__file__).resolve().parent.parent / "src" / "sortyard"


@pytest.fixture
def api() -> Iterator[Api]:
    yield from running_api()


def books(api: Api) -> Ledger:
    return Ledger(functools.partial(psycopg.connect, api.conninfo))


def enter(ledger: Ledger, item: str, sequence: int, state: str, entered: datetime) -> None:
    """Record that `item` entered `state` at `entered`, as its workflow would."""
    declared = shipped().state(state)
    ledger.record(
        {
            "item": item,
            "tenant": WS,
            "sequence": sequence,
            "state": state,
            "state_kind": declared.kind,
            "lifecycle": declared.lifecycle,
            "owner": declared.owner,
            "limit": declared.limit.text if declared.limit else None,
            "reason": declared.reason,
            "entered_at": entered.isoformat(),
            "from_state": None if sequence == 1 else "admitted",
            "from_kind": None if sequence == 1 else "queue",
            "cause": "start" if sequence == 1 else "outcome",
        }
    )


@requires_postgres
def test_the_project_queue_lists_items_in_link_order_with_state_owner_and_age(api: Api) -> None:
    """The project queue lists items in link order with state, owner and age."""
    ledger = books(api)
    # Created in this order (after the harness's own unstarted item-1); the links say
    # otherwise: C waits on B, B waits on A. D and item-1 have no links.
    for item, milestone in (
        ("C", "ms-2"),
        ("B", "ms-1"),
        ("A", "ms-1"),
        ("D", None),
        ("DONE", None),
    ):
        ledger.create_item(
            tenant=WS, item=item, project="proj-a", title=f"Item {item}", milestone=milestone
        )
    ledger.create_item(tenant=WS, item="ELSEWHERE", project="proj-b", title="Another project")
    ledger.create_item(tenant=OTHER_WS, item="THEIRS", project="proj-a", title="Another tenant")
    ledger.link(tenant=WS, item="C", blocked_by="B")
    ledger.link(tenant=WS, item="B", blocked_by="A")
    ledger.link(tenant=WS, item="A", blocked_by="DONE")  # a blocker that is done holds nothing
    now = datetime.now(UTC)
    enter(ledger, "A", 1, "admitted", now - timedelta(hours=3))
    enter(ledger, "A", 2, "building", now - timedelta(hours=1))
    enter(ledger, "B", 1, "admitted", now - timedelta(minutes=30))
    enter(ledger, "DONE", 1, "admitted", now - timedelta(days=2))
    enter(ledger, "DONE", 2, "merged", now - timedelta(days=1))

    reply = api.ws("GET", "/projects/proj-a/queue", "viewer")
    assert reply.status == 200, reply.body
    queue = reply.body["items"]
    # Link order: A before B before C. The unlinked items keep their creation order around
    # them; the merged item, the other project's and the other tenant's are not listed.
    assert [row["id"] for row in queue] == [ITEM, "A", "D", "B", "C"]
    by_id = {row["id"]: row for row in queue}
    assert (by_id["A"]["state"], by_id["A"]["owner"], by_id["A"]["reason"]) == (
        "building",
        "executor",
        "build-in-progress",
    )
    assert by_id["A"]["limit"] == "by risk tier: low 30m, medium 1h, high 2h"
    assert (by_id["B"]["state"], by_id["B"]["owner"], by_id["B"]["limit"]) == (
        "admitted",
        "scheduler",
        "none",
    )
    assert (by_id["C"]["state"], by_id["C"]["owner"]) == (None, None)
    assert [by_id[item]["blocked_by"] for item in ("A", "B", "C", "D")] == [[], ["A"], ["B"], []]
    assert [by_id[item]["milestone_id"] for item in ("A", "B", "C", "D")] == [
        "ms-1",
        "ms-1",
        "ms-2",
        None,
    ]
    # Age: the time in the state, to the second the database read it. A is an hour into
    # building, B half an hour into the queue (its limit is none; its age is what is reported).
    assert 3600 <= by_id["A"]["age_seconds"] < 3600 + DEADLINE
    assert 1800 <= by_id["B"]["age_seconds"] < 1800 + DEADLINE
    assert 0 <= by_id["C"]["age_seconds"] < DEADLINE  # not started: since it was created

    # A project-confined agent reads its own project's queue and no other.
    assert api.ws("GET", "/projects/proj-a/queue", "grooming-agent").status == 200
    assert api.ws("GET", "/projects/proj-b/queue", "grooming-agent").status == 403
    assert [
        row["id"] for row in api.ws("GET", "/projects/proj-b/queue", "admin").body["items"]
    ] == ["ELSEWHERE"]

    # The projects with their items counted by state kind; unstarted items count as queue.
    projects = api.ws("GET", "/item-projects", "viewer")
    assert projects.status == 200, projects.body
    counts = {row["project_id"]: row["counts"] for row in projects.body["items"]}
    assert [row["project_id"] for row in projects.body["items"]] == sorted(counts)
    assert counts["proj-a"]["work"] == 1 and counts["proj-a"]["terminal"] == 1
    # item-1, A, B, C, D, DONE; not proj-b or the other tenant's
    assert sum(counts["proj-a"].values()) == 6
    assert counts["proj-b"]["queue"] == 1
    confined = api.ws("GET", "/item-projects", "grooming-agent")
    assert [row["project_id"] for row in confined.body["items"]] == ["proj-a"]

    # The timeline of one item: its events in ledger order.
    timeline = api.ws("GET", "/items/A/timeline", "viewer")
    assert timeline.status == 200, timeline.body
    assert [
        (e["transition"]["from"], e["transition"]["to"], e["facts"]["owner"])
        for e in timeline.body["items"]
    ] == [(None, "admitted", "scheduler"), ("admitted", "building", "executor")]
    assert api.ws("GET", "/items/THEIRS/timeline", "viewer").status == 404
    assert api.ws("GET", "/items/NO-SUCH/timeline", "viewer").status == 404


#: Words a key of a recorded detail would carry if it named a credential.
CREDENTIAL_WORDS = re.compile(r"token|secret|password|credential|api[_-]?key", re.IGNORECASE)


def _keys(value: Any) -> Iterator[str]:
    """Every key of a JSON value, at any depth."""
    if isinstance(value, dict):
        for key, inner in value.items():
            yield key
            yield from _keys(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from _keys(inner)


@requires_postgres
def test_an_items_runs_list_every_stay_in_order_with_owner_limit_dispatch_attempt_and_detail(
    api: Api,
) -> None:
    """listItemRuns: each stay of an item from sortyard.item_run, in sequence order, with the
    detail as the lane runtime recorded it; scoped as the item is."""
    ledger = books(api)
    ledger.create_item(tenant=WS, item="R", project="proj-a", title="An item with stays")
    ledger.create_item(tenant=WS, item="R-ELSEWHERE", project="proj-b", title="Elsewhere")
    ledger.create_item(tenant=OTHER_WS, item="R-THEIRS", project="proj-a", title="Theirs")
    now = datetime.now(UTC)
    deadline = now + timedelta(hours=1)
    pull = {"number": 7, "url": "https://github.com/sortyard/sortyard/pull/7"}
    enter(ledger, "R", 1, "admitted", now - timedelta(hours=2))
    building = shipped().state("building")
    ledger.record(
        {
            "item": "R",
            "tenant": WS,
            "sequence": 2,
            "state": "building",
            "state_kind": building.kind,
            "lifecycle": building.lifecycle,
            "owner": building.owner,
            "limit": building.limit.text if building.limit else None,
            "reason": building.reason,
            "entered_at": (now - timedelta(hours=1)).isoformat(),
            "from_state": "admitted",
            "from_kind": "queue",
            "cause": "outcome",
            "dispatch": 2,
            "attempt": 3,
            "action": "build",
            "deadline": deadline.isoformat(),
            "detail": {"branch": "sortyard/r"},
        }
    )
    reviewing = shipped().state("reviewing")
    ledger.record(
        {
            "item": "R",
            "tenant": WS,
            "sequence": 3,
            "state": "reviewing",
            "state_kind": reviewing.kind,
            "lifecycle": reviewing.lifecycle,
            "owner": reviewing.owner,
            "limit": reviewing.limit.text if reviewing.limit else None,
            "reason": reviewing.reason,
            "entered_at": now.isoformat(),
            "from_state": "building",
            "from_kind": building.kind,
            "cause": "outcome",
            "detail": {"pull_request": pull, "checks": {"ci": "success"}},
            # What the building stay is left with: recorded on that stay, not this one.
            "left_detail": {"pull_request": pull},
        }
    )

    reply = api.ws("GET", "/items/R/runs", "viewer")
    assert reply.status == 200, reply.body
    runs = reply.body["items"]
    assert [run["sequence"] for run in runs] == [1, 2, 3]
    assert [(r["state"], r["from_state"], r["cause"]) for r in runs] == [
        ("admitted", None, "start"),
        ("building", "admitted", "outcome"),
        ("reviewing", "building", "outcome"),
    ]
    first, second, third = runs
    assert set(first) == {
        "sequence", "state", "state_kind", "owner", "limit", "reason", "from_state", "cause",
        "entered_at", "left_at", "dispatch", "attempt", "action", "deadline", "detail",
    }  # fmt: skip
    assert (first["owner"], first["limit"], first["state_kind"]) == ("scheduler", "none", "queue")
    assert (second["owner"], second["limit"], second["reason"]) == (
        "executor",
        "by risk tier: low 30m, medium 1h, high 2h",
        "build-in-progress",
    )
    # Dispatch and attempt as the owner was called; the kernel's defaults where none was given.
    assert (first["dispatch"], first["attempt"], first["action"]) == (1, 1, None)
    assert (second["dispatch"], second["attempt"], second["action"]) == (2, 3, "build")
    assert datetime.fromisoformat(second["deadline"]) == deadline
    assert first["deadline"] is None
    # Each stay left when the next was entered; the current one has not been left.
    assert first["left_at"] == second["entered_at"]
    assert second["left_at"] == third["entered_at"]
    assert third["left_at"] is None
    # The detail as stored: what the stay entered with, and what it was left with.
    assert first["detail"] == {}
    assert second["detail"] == {"branch": "sortyard/r", "pull_request": pull}
    assert third["detail"] == {"pull_request": pull, "checks": {"ci": "success"}}
    # Never a credential: no key of a recorded detail names one.
    with psycopg.connect(api.conninfo) as conn:
        stored = [row[0] for row in conn.execute("SELECT detail FROM sortyard.item_run")]
    for detail in [*stored, *(run["detail"] for run in runs)]:
        assert not [key for key in _keys(detail) if CREDENTIAL_WORDS.search(key)], detail

    # Scope as the item: every role that reads the timeline reads the runs; another project's
    # token is refused, and another tenant's item or none at all is not found.
    for role in ("admin", "operator", "filer", "conductor", "grooming-agent"):
        assert api.ws("GET", "/items/R/runs", role).status == 200, role
    assert api.ws("GET", "/items/R-ELSEWHERE/runs", "grooming-agent").status == 403
    assert api.ws("GET", "/items/R-ELSEWHERE/runs", "viewer").status == 200
    assert api.ws("GET", "/items/R-THEIRS/runs", "viewer").status == 404
    assert api.ws("GET", "/items/NO-SUCH/runs", "viewer").status == 404
    # An item not yet started has no stays.
    assert api.ws("GET", f"/items/{ITEM}/runs", "viewer").body == {"items": []}


#: Credentials as a CI job might print them, in the forms `_CREDENTIAL_PASSES` know.
PRINTED = (
    "ghs_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8",
    "github_pat_" + "11ABCDEFG0123456789_abcdefghijklmnop",
    "sk-ant-oat01-" + "abcdefghijklmnopqrstuvwxyz012345",
    "AKIA" + "IOSFODNN7EXAMPLE",
    "hunter2-but-longer",
)


@requires_postgres
def test_an_items_runs_withhold_failed_check_output_and_mask_credential_shaped_text(
    api: Api,
) -> None:
    """A failed check's title, summary and log tail are the repository's CI text, recorded
    unredacted (services.check_output); a past stay's runs do not answer them to any reader, and
    text shaped like a credential anywhere else in a detail is masked."""
    ledger = books(api)
    ledger.create_item(tenant=WS, item="F", project="proj-a", title="An item that went red")
    now = datetime.now(UTC)
    enter(ledger, "F", 1, "admitted", now - timedelta(hours=2))
    log = "\n".join(
        [
            f"export GITHUB_TOKEN={PRINTED[0]}",
            f"curl -H 'Authorization: Bearer {PRINTED[1]}' https://api.github.com",
            f"key {PRINTED[2]} and {PRINTED[3]}",
            f"DB_PASSWORD={PRINTED[4]}",
            "FAILED tests/test_x.py::test_y",
        ]
    )
    said = check_output.field(
        [
            check_output.entry("test", 0, {"conclusion": "failure", "output": {
                "title": f"leaked {PRINTED[0]}", "summary": f"password: {PRINTED[4]}"}}, log),
        ],
        0,
    )  # fmt: skip
    building = shipped().state("building")
    ledger.record(
        {
            "item": "F",
            "tenant": WS,
            "sequence": 2,
            "state": "building",
            "state_kind": building.kind,
            "lifecycle": building.lifecycle,
            "owner": building.owner,
            "limit": building.limit.text if building.limit else None,
            "reason": building.reason,
            "entered_at": (now - timedelta(hours=1)).isoformat(),
            "from_state": "admitted",
            "from_kind": "queue",
            "cause": "outcome",
            "detail": {
                "branch": "sortyard/f",
                "finding": "checks failed: test",
                "failed": ["test"],
                "output": said,
                "note": f"clone https://x-access-token:{PRINTED[0]}@github.com/o/r.git",
            },
        }
    )
    enter(ledger, "F", 3, "building", now)
    with psycopg.connect(api.conninfo) as conn:
        stored = conn.execute(
            "SELECT detail FROM sortyard.item_run WHERE item_id = 'F' AND sequence = 2"
        ).fetchone()
    assert stored is not None and PRINTED[0] in str(stored[0])  # it is there as recorded

    for role in ("viewer", "filer"):
        reply = api.ws("GET", "/items/F/runs", role)
        assert reply.status == 200, reply.body
        answered = str(reply.body)
        assert not [secret for secret in PRINTED if secret in answered], (role, answered)
        red = reply.body["items"][1]["detail"]
        withheld = handlers.NAME_WITHHELD
        assert red["output"] == {
            "checks": [{"index": 0, "check": withheld, "conclusion": "failure"}],
            "withheld": handlers.OUTPUT_WITHHELD,
        }
        assert (red["branch"], red["finding"], red["failed"]) == (
            "sortyard/f",
            "checks failed: " + handlers.NAMES_WITHHELD,
            [withheld],
        )
        assert red["note"] == "clone https://x-access-token:[masked]@github.com/o/r.git"


def test_credential_shaped_text_is_masked_and_other_text_is_kept() -> None:
    """The masking keeps ordinary text: names, URLs, SHAs, finding words."""
    kept = [
        "checks failed: test, lint",
        "https://github.com/sortyard/sortyard/pull/7",
        "0123456789abcdef0123456789abcdef01234567",
        "sortyard/sy-api-item-runs-23",
        "the token was not read",
        "the token value expired before the password prompt",
    ]
    assert handlers._masked(kept) == kept
    for secret in PRINTED[:4]:
        assert handlers._masked({"a": [f"x {secret} y"]}) == {"a": [f"x {handlers.MASK} y"]}
    assert handlers._masked("api_key = 'abcd1234efgh'") == f"api_key = '{handlers.MASK}'"
    bearer = "Authorization: Bearer abc.def-123456"
    assert handlers._masked(bearer) == f"Authorization: Bearer {handlers.MASK}"


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ("token: Bearer abcdefgh12345678 x", "token: Bearer "),
        ('password="Basic dXNlcjpwYXNz"', 'password="Basic '),
        (
            "secret: -----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----",
            "secret: ",
        ),
        ("api-key: abcd1234efgh", "api-key: "),
        ("X-Api-Key=zzzz9999", "X-Api-Key="),
        ("--password=hunter22", "--password="),
    ],
)
def test_a_labelled_credential_is_masked_whole(text: str, kept: str) -> None:
    """A label's match neither stops at a `Bearer ` word or a PEM key's BEGIN line, leaving the
    credential after it unmasked, nor misses a label with hyphens in it."""
    masked = handlers._masked(text)
    assert masked.startswith(kept + handlers.MASK)
    assert not any(
        secret in masked for secret in ("abcdefgh", "dXNl", "MII", "abcd1234", "zzzz", "hunter")
    )


@pytest.mark.parametrize(
    ("text", "secrets"),
    [
        (f"https://{PRINTED[0]}:x-oauth-basic@github.com/o/r", (PRINTED[0], "x-oauth-basic")),
        (f"https://{PRINTED[1]}@github.com/o/r", (PRINTED[1],)),
        (f"git://{PRINTED[2]}:pw12@host/r", (PRINTED[2], "pw12")),
    ],
)
def test_a_token_in_a_urls_user_is_masked(text: str, secrets: tuple[str, ...]) -> None:
    """A URL's user stays where it names a password, but a token shaped as one is masked in it."""
    masked = handlers._masked(text)
    assert not [secret for secret in secrets if secret in masked], masked


@pytest.mark.parametrize(
    ("text", "secrets"),
    [
        (
            "password=abc-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----",
            ("MIIabc",),
        ),
        ("password=x-----BEGIN PRIVATE KEY-----\nMIIEvQ", ("MIIEvQ",)),
        ("token=x;Bearer abcdefgh12345678", ("abcdefgh12345678",)),
        (f"secret_key=a{PRINTED[0]}", (PRINTED[0][4:],)),
        ("api_key: 'Bearer' Bearer abcdefgh12345678", ("abcdefgh12345678",)),
    ],
)
def test_a_labels_match_does_not_shadow_another_credential(
    text: str, secrets: tuple[str, ...]
) -> None:
    """A label's match that starts before a PEM key or a `Bearer ` value does not leave the rest
    of it unmasked by taking in its BEGIN line or scheme word."""
    masked = handlers._masked(text)
    assert not [secret for secret in secrets if secret in masked], masked


def test_a_sortyard_token_is_masked_wherever_it_stands() -> None:
    """Sortyard's own session and service tokens (auth.TOKEN_PREFIX) are masked."""
    token = auth.TOKEN_PREFIX + secrets.token_urlsafe(32)
    for text in (f"finding: the log printed {token} here", f"https://{token}@host/r", token):
        masked = handlers._masked(text)
        assert token[3:] not in masked and handlers.MASK in masked, masked


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ('{"api_token": "opaque value with spaces"}', '{"api_token": "'),
        ("{'client_secret': 'two words'}", "{'client_secret': '"),
        ('"password" = "a b\\" c d"', '"password" = "'),
        ('"token": "Bearer opaque value here"', '"token": "Bearer '),
    ],
)
def test_a_quoted_credential_is_masked_to_its_closing_quote(text: str, kept: str) -> None:
    """A quoted label (a JSON field name) is read, and its quoted value is masked whole, past
    any whitespace in it, up to its closing quote."""
    masked = handlers._masked(text)
    assert masked.startswith(kept + handlers.MASK), masked
    assert not [
        word for word in ("opaque", "value", "spaces", "two", "words", "c d") if word in masked
    ]


def test_a_check_name_is_withheld_wherever_the_name_is_recorded() -> None:
    """A check name is the repository's text, and lane/github.py records it in `failed`,
    `checks`, `finding` and the failed output's `check`: a credential in one need not have any
    shape a pattern finds, so every name is withheld there and the count and places are kept."""
    names = [
        "deploy (wJalrXUtnFEMI2K7MDENGbPxRfiCYEXAMPLEKEY)",
        "deploy (hunter2-correct-horse)",
        "test",
        "build (ubuntu-latest, 3.12)",
    ]
    detail = handlers._run_detail(
        {
            "finding": "checks failed: " + ", ".join(names),
            "failed": names,
            "checks": names,
            "output": {"checks": [{"index": 1, "check": names[1], "conclusion": "failure"}]},
            "branch": "sortyard/f",
        }
    )
    for name in names:
        assert name not in str(detail), detail
    assert "hunter2" not in str(detail), detail
    withheld = [handlers.NAME_WITHHELD] * len(names)
    assert detail["failed"] == detail["checks"] == withheld
    assert detail["finding"] == "checks failed: " + handlers.NAMES_WITHHELD
    assert detail["output"]["checks"] == [
        {"index": 1, "check": handlers.NAME_WITHHELD, "conclusion": "failure"}
    ]
    assert detail["branch"] == "sortyard/f"


@pytest.mark.parametrize(
    "key",
    [
        "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA\n-----END RSA PRIVATE KEY-----",
        "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkq\n-----END PRIVATE KEY-----",
        "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXk\n-----END OPENSSH PRIVATE KEY-----",
        "-----BEGIN ENCRYPTED PRIVATE KEY-----\nMIIFHDBOBgkqhkiG",
    ],
)
def test_a_pem_private_key_is_masked_whole(key: str) -> None:
    """A PEM private key, with or without its end line, is masked from its BEGIN line on."""
    assert handlers._masked(f"key: {key} done") in (
        f"key: {handlers.MASK} done",
        f"key: {handlers.MASK}",
    )
    assert "MII" not in handlers._masked(key) and "b3Bl" not in handlers._masked(key)


@pytest.mark.parametrize(
    "text",
    [
        "a" * 40_000,
        "a1" * 20_000,
        "token" * 8_000,
        "token_" * 7_000,
        "a:" * 20_000,
        "eyJ-" * 10_000,
        "sk-" * 13_000,
        "://a:" * 8_000,
        "Bearer " * 6_000,
        "-----BEGIN RSA PRIVATE KEY-----" * 1_300,
        "x-api-key" * 4_500,
        "token: Bearer " * 3_000,
        "secret: -----BEGIN " * 2_000,
    ],
)
def test_masking_a_long_string_takes_linear_time(text: str) -> None:
    """No pattern is retried from each character of a long string: a 40,000-character value is
    masked in well under a second, where a quadratic scan of it takes minutes."""
    started = time.monotonic()
    handlers._run_detail({"note": text, "failed": [text], "finding": "checks failed: " + text})
    assert time.monotonic() - started < 0.5


def item_state(api: Api) -> tuple[Any, ...]:
    with psycopg.connect(api.conninfo) as conn:
        row = conn.execute(
            "SELECT state, sequence FROM sortyard.item WHERE id = %s", (ITEM,)
        ).fetchone()
    assert row is not None
    return tuple(row)


async def post_request(api: Api, role: str, body: Any) -> Any:
    """POST a change request for the item, off the event loop the worker runs on."""
    return await asyncio.to_thread(api.ws, "POST", f"/items/{ITEM}/requests", role, body)


@requires_postgres
def test_a_state_change_request_reaches_the_workflow_as_a_signal_and_no_endpoint_writes_state_directly() -> (  # noqa: E501
    None
):
    """A state change request reaches the workflow as a signal and no endpoint writes state
    directly."""
    # The executor takes the build and stays silent; the decision service grants what a
    # request asks for.
    owners = Owners(script={"building": [SILENT]})

    def grant(question: Any) -> Any:
        owners.questions.append(question)
        request = question.get("request")
        if request is None:
            return None
        return {"answer": request["answer"], "reverse": "Send the opposite request."}

    async def requested(api: Api, engine: Engine) -> tuple[Any, list[dict[str, Any]], Any]:
        # Asking before the item has a workflow is refused, and writes nothing.
        early = await post_request(api, "operator", {"answer": "wait", "reason": "too early"})
        assert (early.status, early.body["reason_code"]) == (409, "no_workflow")

        identifier = await start_item(engine, ITEM, tenant=WS)
        await until(
            lambda: engine.recorded(identifier),
            lambda r: r.idle and item_state(api) == ("building", 3),
            "the item waiting in building",
        )
        asked = await post_request(
            api, "operator", {"answer": "wait", "reason": "the release is frozen"}
        )
        assert asked.status == 202, asked.body
        # The reply promises delivery, not the change: the row is the workflow's to write.
        await until(
            lambda: engine.recorded(identifier),
            lambda r: r.idle and item_state(api)[0] == "waiting",
            "the workflow acting on the request",
        )
        recorded = await engine.recorded(identifier)
        timeline = await asyncio.to_thread(api.ws, "GET", f"/items/{ITEM}/timeline", "viewer")
        for body in (
            {"answer": "", "reason": "an empty answer"},
            {"reason": "no answer"},
            {"answer": "wait", "reason": "x", "state": "merged"},
        ):
            refused = await post_request(api, "operator", body)
            assert refused.status == 422, refused.body
        viewer = await post_request(api, "viewer", {"answer": "wait", "reason": "a viewer asks"})
        assert viewer.status == 403
        # The request is in the audit log, as the operator's act.
        with psycopg.connect(api.conninfo) as conn:
            audited = conn.execute(
                "SELECT doc -> 'object' ->> 'id', doc -> 'after' ->> 'item_id', doc ->> 'reason'"
                " FROM sortyard.audit_log WHERE doc -> 'object' ->> 'kind' = 'item_request'"
            ).fetchall()
        assert audited == [(asked.body["id"], ITEM, "the release is frozen")]
        return asked.body, timeline.body["items"], (recorded.signals, item_state(api))

    async def scenario() -> tuple[Any, list[dict[str, Any]], Any]:
        async with time_skipping_engine() as skipping:
            # The service reaches the engine the way it does in production: by its address.
            blocking = BlockingEngine(skipping.target)
            serving = running_api(signal_item=blocking.signal)
            api = next(serving)
            registry = Registry()
            by_owner = {s.owner: owners.owner for s in shipped().states.values() if s.owner}
            register(registry, owners=by_owner, decide=grant, record=books(api).record)
            worker = asyncio.create_task(skipping.engine.run_worker(registry))
            try:
                return await requested(api, skipping.engine)
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
                blocking.close()
                next(serving, None)  # lets the harness stop its server and drop its database

    asked, timeline, (signals, state) = asyncio.run(scenario())
    # It reached the workflow as one signal, and the workflow moved the item.
    assert signals == ("sortyard.item.input",)
    assert state == ("waiting", 5)
    moves = [
        (e["transition"]["from"], e["transition"]["to"], e["transition"]["name"]) for e in timeline
    ]
    assert moves[-2:] == [("building", "decision", "request"), ("decision", "waiting", "decision")]
    request = timeline[-2]["facts"]["request"]
    assert request["id"] == asked["id"]
    assert (request["answer"], request["reason"]) == ("wait", "the release is frozen")
    assert request["by"]["kind"] == "operator"
    decision = timeline[-1]["facts"]["decision"]
    assert (decision["answer"], decision["source"]) == ("wait", "policy")
    assert decision["question"]["request"]["id"] == asked["id"]
    assert owners.questions[-1]["cause"] == "request"


@requires_postgres
def test_a_request_is_answered_503_when_the_engine_cannot_be_reached() -> None:
    # Port 1 on this host: nothing listens there.
    blocking = BlockingEngine("127.0.0.1:1", timeout_seconds=5.0)
    try:
        for api in running_api(signal_item=blocking.signal):
            for _ in range(2):  # the second call tries to connect again; nothing is cached
                reply = api.ws(
                    "POST", f"/items/{ITEM}/requests", "operator", {"answer": "wait", "reason": "x"}
                )
                assert (reply.status, reply.body["reason_code"]) == (503, "engine"), reply.body
            with psycopg.connect(api.conninfo) as conn:
                audited = conn.execute(
                    "SELECT count(*) FROM sortyard.audit_log"
                    " WHERE doc -> 'object' ->> 'kind' = 'item_request'"
                ).fetchone()
            assert audited == (0,)
    finally:
        blocking.close()

    # And a service configured with no engine at all says so, the same way.
    def refuse(workflow: str, name: str, payload: Any) -> None:
        raise AssertionError("no engine is configured: nothing may be signalled")

    for api in running_api(signal_item=refuse):
        api_without = api
        assert api_without.ws("GET", f"/items/{ITEM}/timeline", "viewer").status == 200


def test_no_endpoint_writes_item_state() -> None:
    """Statically: the only item operations that are not reads are the request and admission,
    and no API code writes the item tables: admission creates an item, with no state, through
    the kernel (sortyard.kernel.admission). (The database refuses a direct write of state as
    well: tests/test_ledger_projection.py.)"""
    item_ops = {
        op.operation_id: op.method
        for op in permissions.OPERATIONS.values()
        if "/items" in op.path or op.path.endswith("/queue")
    }
    assert item_ops == {
        "getProjectQueue": "GET",
        "listItems": "GET",
        "getItem": "GET",
        "getItemTimeline": "GET",
        "listItemRuns": "GET",
        "requestItemChange": "POST",
        "admitItem": "POST",
    }
    assert set(item_ops) <= set(handlers.HANDLERS)
    writes = re.compile(
        r"\b(INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+sortyard\.item(_run|_link)?\b"
        r"|record_item_transition",
        re.IGNORECASE,
    )
    for path in [*sorted((SRC / "api").glob("*.py")), SRC / "services" / "api.py"]:
        tree = ast.parse(path.read_text())
        strings = [
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        ]
        assert not [text for text in strings if writes.search(text)], path.name
        # The ledger's writer is not reachable from the API: only its two reads are used.
        used = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
        used |= {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
        assert not used & {"Ledger", "create_item", "event_for"}, path.name
