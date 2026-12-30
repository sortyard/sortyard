"""Acceptance (the plan's R1, reduced; owner's I117 addendum): an item's findings and answers,
round by round, with the findings open after each round (getItemFindings). The convergence
signal: open findings should fall round on round to zero.

The item workflow, the engine (its test server), the ledger, the database and the API service
are real; only the owners are scripted, with replies in the shapes the worker gives them.
"""

from __future__ import annotations

import asyncio
import functools
import json
import pathlib
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest

from sortyard.api import handlers
from sortyard.engine import Registry
from sortyard.engine.testing import time_skipping_engine
from sortyard.kernel.item import register, start_item
from sortyard.kernel.ledger import Ledger
from sortyard.kernel.states import StateTable, load, one_pass_text
from sortyard.services.findings_filed import open_findings, stays_of
from tests.api_harness import ITEM, WS, Api, running_api
from tests.kernel_harness import Owners, until
from tests.pg import requires_postgres
from tests.runtime_harness import REPO, Service, drive, spec, world
from tests.verify_table import verify_table

A, B, C, D = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)
SECRET = "ghp_" + "Z" * 36  # what a reviewer or fixer could repeat from a check's output


def found(key: str, kind: str | None = None) -> dict[str, str]:
    return {"key": f"{key}-{SECRET}", "text": f"{key}: the log prints {SECRET}"} | (
        {"kind": kind} if kind else {}
    )


def green(head: str) -> dict[str, Any]:
    return {"outcome": "green", "detail": {"head": head}}


def review(head: str, *findings: dict[str, Any]) -> dict[str, Any]:
    detail = {"head": head, "finding": findings[0]["key"], "findings": list(findings), "dropped": 0}
    return {"outcome": "findings", "detail": detail}


def merged_run(table: StateTable, script: dict[str, list[Any]]) -> dict[str, Any]:
    """Run the item on `table` with the owners' `script` until it is merged; then read it
    through getItemFindings and listItemRuns, as a viewer."""
    owners = Owners(script=script)

    def state(api: Api) -> Any:
        with psycopg.connect(api.conninfo) as conn:
            row = conn.execute("SELECT state FROM sortyard.item WHERE id = %s", (ITEM,)).fetchone()
        return row[0] if row else None

    async def scenario() -> dict[str, Any]:
        async with time_skipping_engine() as skipping:
            serving = running_api()
            api = next(serving)
            try:
                registry = Registry()
                by_owner = {s.owner: owners.owner for s in table.states.values() if s.owner}
                record = Ledger(functools.partial(psycopg.connect, api.conninfo)).record
                register(
                    registry, owners=by_owner, decide=owners.decide, record=record, table=table
                )
                worker = asyncio.create_task(skipping.engine.run_worker(registry))
                try:
                    await start_item(skipping.engine, ITEM, tenant=WS, table=table)

                    async def read() -> Any:
                        return await asyncio.to_thread(state, api)

                    await until(read, lambda s: s in ("merged", "escalated"), "the item merged")
                finally:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
                findings = await asyncio.to_thread(
                    api.ws, "GET", f"/items/{ITEM}/findings", "viewer"
                )
                runs = await asyncio.to_thread(api.ws, "GET", f"/items/{ITEM}/runs", "viewer")
                assert (findings.status, runs.status) == (200, 200), (findings.body, runs.body)
                return {"state": await read(), "findings": findings.body, "runs": runs.body}
            finally:
                next(serving, None)

    return asyncio.run(scenario())


@pytest.fixture
def api() -> Iterator[Api]:
    yield from running_api()


@requires_postgres
def test_one_pass_findings_answered_in_one_fix_round_show_the_open_count_falling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SY-DEC-043: three findings (one security) to one fix round that answers each; the round
    leaves open only the finding the fixer disagreed with, and the item merges."""
    monkeypatch.setenv("SORTYARD_MERGE_GATE_ROUTES", "true")  # the merge gate's routes (R9)
    answers = {"codes": "f,d,c0", "reasons": {"1": f"not so: {SECRET}", "2": "undoes 0"}}
    ran = merged_run(
        load(one_pass_text()),
        {
            "checking": [green(A)],
            "reviewing": [review(A, found("leak", "security"), found("naming"), found("dup"))],
            "fixing": [{"outcome": "fixed", "detail": {"head": B, "answers": answers}}],
            "checking-after-fix": [green(B)],
        },
    )
    assert ran["state"] == "merged"
    body = ran["findings"]
    rounds = body["rounds"]
    assert [(r["round"], r["kind"], r["open"]) for r in rounds] == [
        (1, "review", 3),
        (2, "fix", 2),
        (3, "review", 0),  # the fix's head reviewed before it merges (R9)
    ]
    review_round, fix, _ = rounds
    assert review_round["verdict"] == "findings" and review_round["head"] == A
    assert review_round["findings"] == [
        {"index": 0, "kind": "security"},
        {"index": 1, "kind": None},
        {"index": 2, "kind": None},
    ]
    assert (fix["head"], fix["committed"], fix["to"]) == (B, True, "checking-after-fix")
    assert fix["findings"] == [
        {"index": 0, "kind": "security", "answer": "fixed"},
        {"index": 1, "kind": None, "answer": "disagree"},
        {"index": 2, "kind": None, "answer": "conflicts-with", "with": 0},
    ]
    # The fix's head was reviewed and approved before it merged (R9): nothing is left open.
    assert body["open"] == 0 and body["item_id"] == ITEM
    # Never a finding's key or text, nor a fixer's reason: here or in the item's stays.
    for served in (body, ran["runs"]):
        assert SECRET not in json.dumps(served), served
        assert "undoes 0" not in json.dumps(served)


@requires_postgres
def test_verify_rounds_of_the_table_before_one_pass_count_what_stays_open_until_none_does() -> None:
    """On a table before SY-DEC-043 a fix gives no answers: its open count is the next verify
    round's. Two findings, one fixed by the first fix, the other by the second: 2, 1, 0."""
    ran = merged_run(
        verify_table(),
        {
            "checking": [green(A), green(B), green(C)],
            "reviewing": [
                review(A, found("one"), found("two", "data-loss")),
                {"outcome": "findings", "detail": {"head": B, "fixed": "10", "new": []}},
                {"outcome": "approved", "detail": {"head": C, "fixed": "11", "new": [found("x")]}},
            ],
            "fixing": [
                {"outcome": "fixed", "detail": {"head": B}},
                {"outcome": "fixed", "detail": {"head": C}},
            ],
        },
    )
    assert ran["state"] == "merged", ran
    rounds = ran["findings"]["rounds"]
    assert [(r["kind"], r["open"]) for r in rounds] == [
        ("review", 2),
        ("fix", None),
        ("verify", 1),
        ("fix", None),
        ("verify", 0),
    ]
    assert rounds[2]["recorded"] == [
        {"index": 0, "kind": None, "fixed": True},
        {"index": 1, "kind": "data-loss", "fixed": False},
    ]
    assert rounds[2]["findings"] == [{"index": 0, "kind": "data-loss"}]
    assert rounds[4]["noticed"] == [{"index": 0, "kind": None}]  # does not block
    assert rounds[4]["verdict"] == "approved" and rounds[4]["findings"] == []
    # A fix that gave no answers still names what it was handed.
    assert rounds[1]["findings"] == [{"index": 0, "kind": None}, {"index": 1, "kind": "data-loss"}]
    assert [r["committed"] for r in rounds if r["kind"] == "fix"] == [True, True]
    assert ran["findings"]["open"] == 0
    assert SECRET not in json.dumps(ran["findings"])


@requires_postgres
def test_an_item_with_no_review_yet_has_no_rounds_and_no_open_count(api: Api) -> None:
    reply = api.ws("GET", f"/items/{ITEM}/findings", "viewer")
    assert reply.status == 200, reply.body
    assert reply.body == {"item_id": ITEM, "open": None, "rounds": []}
    assert api.ws("GET", "/items/no-such-item/findings", "viewer").status == 404


def stay(
    sequence: int, state: str, cause: str, dispatch: int, detail: dict[str, Any] | None = None
) -> dict[str, Any]:
    return {
        "sequence": sequence,
        "state": state,
        "cause": cause,
        "dispatch": dispatch,
        "left_at": None,
        "detail": detail or {},
    }


REVIEWED = [
    stay(1, "checking", "outcome", 1),
    stay(2, "reviewing", "outcome", 2, {"head": A}),
]
HANDED = {"head": A, "findings": [found("one"), found("two", "security")]}


def test_a_fix_interrupted_by_a_request_and_resumed_keeps_its_round_and_its_answers() -> None:
    """A person's request closes the fixing stay; resume carries the same work on in a new
    stay of the same dispatch. The fix ends with the stay its outcome leads to."""
    rows = [
        *REVIEWED,
        stay(3, "fixing", "outcome", 3, HANDED),
        stay(4, "decision", "request", 4, {"head": A}),
        stay(5, "fixing", "decision", 3, HANDED),
        stay(6, "checking-after-fix", "outcome", 5, {"head": B, "answers": {"codes": "f,f"}}),
        stay(7, "merging", "outcome", 6, {"head": B}),
    ]
    rounds = handlers.finding_rounds(rows)
    assert [(r["kind"], r["open"]) for r in rounds] == [("review", 2), ("fix", 0)]
    assert rounds[1]["to"] == "checking-after-fix" and rounds[1]["committed"] is True


def test_a_review_stopped_as_no_progress_is_a_round_with_no_fix_after_it() -> None:
    rows = [*REVIEWED, stay(3, "decision", "no-progress", 3, {**HANDED, "reason": "x"})]
    rounds = handlers.finding_rounds(rows)
    assert [(r["kind"], r["verdict"], r["open"]) for r in rounds] == [("review", "findings", 2)]


def test_a_fix_that_ran_out_of_time_lists_what_it_was_handed_with_no_open_count() -> None:
    rows = [*REVIEWED, stay(3, "fixing", "outcome", 3, HANDED), stay(4, "decision", "limit", 4)]
    fix = handlers.finding_rounds(rows)[-1]
    assert (fix["kind"], fix["to"], fix["open"]) == ("fix", "decision", None)
    assert fix["findings"] == [{"index": 0, "kind": None}, {"index": 1, "kind": "security"}]


@pytest.mark.parametrize("codes", [f"see {SECRET}", "f,,d", "x", "c", "f, d"])
def test_answer_codes_not_in_the_workers_grammar_are_never_served(codes: str) -> None:
    rows = [
        *REVIEWED,
        stay(3, "fixing", "outcome", 3, HANDED),
        stay(4, "checking-after-fix", "outcome", 4, {"head": B, "answers": {"codes": codes}}),
    ]
    fix = handlers.finding_rounds(rows)[-1]
    assert fix["open"] is None and all("answer" not in f for f in fix["findings"])
    assert handlers._evidence({"answers": {"codes": codes}}) == {"answers": {}}


@requires_postgres
def test_the_item_view_reads_each_stays_pull_request_checks_and_review_verdict_as_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """sy-console-view-chain-v2 CASE 2: the pull request and checks a checking stay recorded (in
    the GitHub adapter's shape: `pull`, `checks`, `checks_configured`), and each review's verdict
    (which the worker reports as the stay's outcome, not in its detail), are served by
    listItemRuns where the built-in item view's Timeline reads them, agreeing with
    getItemFindings; and the reply is the read's contract."""
    from sortyard.console import views
    from tests.fake_kernel_api import Contract

    monkeypatch.setenv("SORTYARD_MERGE_GATE_ROUTES", "true")

    def checked(head: str, pull: int) -> dict[str, Any]:
        named = {"checks_configured": True, "checks": ["test", "lint"]}
        return {"outcome": "green", "detail": {"pull": pull, "head": head, **named}}

    ran = merged_run(
        load(one_pass_text()),
        {
            "checking": [checked(A, 12)],
            "reviewing": [review(A, found("leak", "security"))],
            "fixing": [{"outcome": "fixed", "detail": {"head": B, "answers": {"codes": "f"}}}],
            "checking-after-fix": [checked(B, 12)],
        },
    )
    assert ran["state"] == "merged", ran
    contract = Contract()
    assert (
        contract.response_errors(
            contract.operation("listItemRuns"), 200, "application/json", ran["runs"]
        )
        == []
    )
    stays = ran["runs"]["items"]
    # The view's Timeline fields, read off each served stay as the console reads them.
    spec = views.builtin_views()["item"]["spec"]
    chain = next(
        c
        for message in spec["a2ui"]
        for c in message.get("updateComponents", {}).get("components", [])
        if c["id"] == "chain"
    )
    keys = {f["label"]: f["key"].split("/") for f in chain["row"]["fields"]}

    def shown(stay: dict[str, Any], label: str) -> Any:
        value: Any = stay
        for step in keys[label]:
            value = value.get(step) if isinstance(value, dict) else None
        return value

    # A check's outcome is recorded on the stay it leads to (here, the review of that head).
    pulled = [s for s in stays if "pull" in s["detail"]]
    assert pulled and all(shown(s, "Pull request") == 12 for s in pulled), stays
    assert all(shown(s, "Checks") == ["test", "lint"] for s in pulled), pulled
    verdicts = {r["sequence"]: r["verdict"] for r in ran["findings"]["rounds"] if "verdict" in r}
    assert sorted(verdicts.values()) == ["approved", "findings"], ran["findings"]
    for s in stays:
        assert shown(s, "Verdict") == verdicts.get(s["sequence"]), s
    assert all(s["state"] == "reviewing" for s in stays if s["verdict"] is not None)


@requires_postgres
@pytest.mark.parametrize(
    ("answer", "before", "cut"),
    [
        ("direct", False, False),
        ("change-spec", False, False),
        ("change-spec", True, False),
        ("change-spec", True, True),
        ("relink", False, False),
    ],
)
def test_a_persons_answer_to_a_held_review_hands_the_fix_every_held_finding(
    tmp_path: pathlib.Path, answer: str, before: bool, cut: bool
) -> None:
    """sy-change-spec-keeps-findings: a review of a fix's diff holds a security finding. A
    change-spec or a relink hands it to the next fix exactly as a direct does, its reply says how
    many findings go with it, and the review of that fix checks them: also on a table from
    `before` unanswered-after-fix, which takes the hold as unrunnable, and wherever the table
    sends a relink. When the held review's report was `cut`, so that it cannot say whether the
    first review's security finding was answered, the next review checks that one too: raised
    again, by whatever kind, it holds for a person and is the finding left open (R9)."""
    # The shipped table, which lists no relink for a held review, as a project that adds it and
    # sends it back to where the decision came from.
    listed = 'unanswered-after-fix = ["direct", '
    assert one_pass_text().count(listed) == 1
    table = one_pass_text().replace(listed, listed + '"relink", ')
    assert table.count('relink = "@asked"') == 1
    table = table.replace('relink = "@asked"', 'relink = "@origin"')
    if before:
        for named in (', unanswered-after-fix = "decision"', ', "unanswered-after-fix"'):
            assert named in table
            table = table.replace(named, "")
    brings: dict[str, dict[str, Any]] = {
        "change-spec": {"spec": spec("it counts to eleven")},
        "relink": {"blocked_by": []},
    }
    actions = {
        "build": "commit:feature.txt",
        "fix": "commit:fix.txt",
        "review": "review-introduce-security",
    }

    async def scenario() -> None:
        async with world(tmp_path, adopted=table, actions=actions) as w:
            first = {"key": "keep-me", "text": "The change opens a port."}
            reviewed: list[str] = []

            def ends(brief: Any, text: str, status: int, agent: Any) -> tuple[str, int, Any]:
                """The reviews' results, the second as a worker that only counted what it cut."""
                if not cut or brief["mode"] != "review":
                    return text, status, agent
                reviewed.append(text)
                said = json.loads(text)
                if len(reviewed) == 2:
                    return json.dumps({**said, "dropped": 1}), status, agent
                kind = "security" if len(reviewed) == 1 else "other"
                again = {"finding": "keep-me", "findings": [{**first, "kind": kind}]}
                return json.dumps({**said, **again}), status, agent

            w.ends = ends
            admitted = w.admit("HELD-1", needs=["secret:MODEL_API_KEY"])
            assert admitted.status == 201, admitted.body

            def briefs(mode: str) -> list[dict[str, Any]]:
                return [b for b in w.ran if b["mode"] == mode]

            service = Service(w)
            try:
                await drive(w, service, lambda: w.path("HELD-1")[-1:] == ["escalated"], "the hold")
                sent = {"answer": answer, "reason": "Go on.", **brings.get(answer, {})}
                reply = w.api.ws("POST", "/items/HELD-1/requests", "operator", sent)
                assert reply.status == 202, reply.body
                assert reply.body["held_findings"] == 1, reply.body
                await drive(w, service, lambda: len(briefs("review")) == 3, "the next review")
                if cut:
                    ended = ("merged", "escalated")
                    await drive(
                        w, service, lambda: w.path("HELD-1")[-1] in ended, "the next verdict"
                    )
            finally:
                await service.kill()
            fix = briefs("fix")[1]
            (leak,) = fix["finding"]["findings"]
            assert (leak["key"], leak["kind"]) == ("leak", "security"), leak
            assert leak["text"] == "The fix logs a token."
            assert fix["answers"] == [{"key": "leak", "kind": "security"}]
            assert fix["finding"]["direction"] == "Go on."
            assert '"key": "leak"' in briefs("review")[2]["text"]
            if cut:
                assert '"key": "keep-me"' in briefs("review")[2]["text"]
                assert w.path("HELD-1")[-1] == "escalated", w.path("HELD-1")
                with w.connect() as conn:
                    stays = stays_of(conn, WS, "HELD-1")
                left, _ = open_findings(stays, None, REPO)
                since = next(s["sequence"] for s in stays if s["state"] == "reviewing")
                assert [(f["key"], f["kind"], f["run"], f["index"]) for f in left] == [
                    ("keep-me", "security", since, 0)
                ]

    asyncio.run(scenario())
