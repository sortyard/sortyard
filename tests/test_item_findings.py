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
import re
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
from sortyard.lane.jobs import result_line
from tests.api_harness import ITEM, WS, Api, running_api
from tests.kernel_harness import Owners, until
from tests.old_tables import before_rounds
from tests.pg import requires_postgres
from tests.runtime_harness import Service, drive, spec, world
from tests.test_design_stage import DESIGN, MEMO, NONCODE, RISKY, said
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


MARKER = "say why ten, not eleven"  # what the reviewer wrote


@requires_postgres
@pytest.mark.parametrize(
    ("workflow", "spec", "revision", "review", "made"),
    [
        ("noncode-stage", NONCODE, "draft", "delivery-review", {"deliverable": MEMO}),
        ("design-stage", RISKY, "design", "design-review", {"design": DESIGN}),
    ],
)
def test_no_role_reads_a_reviews_reason_from_any_operation_and_its_revision_gets_it(
    tmp_path: pathlib.Path,
    workflow: str,
    spec: dict[str, Any],
    revision: str,
    review: str,
    made: dict[str, Any],
) -> None:
    """CASE 1: a delivery review (and a design review, which goes back the same way) asks for a
    change with a marker in its reason. The revision Job is briefed with the marker and repeats
    it in what it prints; no role reads it from any operation, that Job's log included."""
    repeats = f"The review said: {MARKER}\n{json.dumps(made)}"
    actions = {
        revision: "say-each:" + json.dumps([json.dumps(made), repeats]),
        review: said({review: "revise", "reason": MARKER}),
    }

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, actions=actions) as w:
            body = {"follow": workflow, "reason": "its work is reviewed before it goes on"}
            reply = w.api.ws("POST", "/definitions/state-table/versions", "operator", body)
            assert reply.status == 201, reply.body
            assert w.admit("ASKED-1", spec=spec).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get("ASKED-1") == "escalated", "asked")
                await service.collect_pass()
            finally:
                await service.kill()
            assert [b["mode"] for b in w.ran] == [revision, review] * 2
            assert MARKER not in w.ran[0]["text"] and MARKER in w.ran[2]["text"]
            again = w.ran[2]["dispatch"]
            with w.connect() as conn:  # the revision did repeat it: its kept log has it
                kept = conn.execute(
                    "SELECT count(*) FROM sortyard.job_log_line WHERE item_id = 'ASKED-1'"
                    " AND dispatch = %s AND container = 'agent' AND text LIKE %s",
                    (again, f"%{MARKER}%"),
                ).fetchone()
            assert kept == (1,), kept
            # Every read of the item, its project or the workspace, and each dispatch's log.
            spec_file = pathlib.Path(__file__).resolve().parents[1] / "spec/openapi.json"
            scope = {"workspace_id": WS, "project_id": "proj-a", "item_id": "ASKED-1"}
            reads = [
                path.format(**scope)
                for path, methods in json.loads(spec_file.read_text())["paths"].items()
                if "get" in methods and set(re.findall(r"{(\w+)}", path)) <= set(scope)
            ]
            log = f"/v1/workspaces/{WS}/items/ASKED-1/log"
            assert log in reads
            reads += [f"{log}?dispatch={b['dispatch']}" for b in w.ran]
            for role in w.api.tokens:
                for path in reads:
                    served = json.dumps(w.api.call("GET", path, role).body)
                    assert MARKER not in served, (role, path)
            shown = w.api.call("GET", f"{log}?dispatch={again}", "viewer").body["lines"]
            assert any(line["text"].startswith("[withheld: ") for line in shown), shown

    asyncio.run(scenario())


@requires_postgres
def test_a_change_not_through_review_in_two_rounds_is_closed_and_one_press_starts_it_over(
    tmp_path: pathlib.Path,
) -> None:
    """sy-two-rounds-then-out, for new items on a table adopted before it. CASE 1: each review of
    ITEM-1 finds a new security problem; after the review of the second fix the item is withdrawn,
    its pull request closed, the next item admitted, and one entry stands in the Inbox. ITEM-2's
    last report left findings out: a person is asked. CASE 2: Start over files the spec anew from
    the base, with what the person changed there (the console's part is board-view.test.tsx) and
    nothing a review wrote. ITEM-4's table would record a withdrawal as a merge: that is no way
    out, and a person is asked. CASE 3: the new item, on the shipped table, is answered within two
    rounds, and merges."""
    actions = {"fix": "commit:repair.txt", "review": "review-new-security"}
    wrote = {"findings": [{"index": 0, "key": "leak-0123456789ab", "text": "REVIEWER-WROTE"}]}

    def cut(brief: Any, text: str, status: int, agent: Any) -> tuple[str, int, Any]:
        """ITEM-2's last review as a worker from before the count of findings left out has it."""
        if brief["item"] == "ITEM-2" and '"approved"' in result_line(text):
            said = {k: v for k, v in json.loads(result_line(text)).items() if k != "checked"}
            nit = {"finding": "nit", "findings": [{"key": "nit", "text": "A nit."}], "dropped": 2}
            text = text.replace(result_line(text), json.dumps(said | {"outcome": "findings"} | nit))
        return text, status, agent

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, actions=actions) as w:

            def adopt(table: dict[str, str]) -> None:
                path, body = "/definitions/state-table/versions", {**table, "reason": "a table"}
                assert w.api.ws("POST", path, "operator", body).status == 201

            def asks() -> list[dict[str, Any]]:
                found = w.api.ws("GET", "/projects/proj-a/asks", "operator").body["asks"]
                return [ask for ask in found if ask["item_id"] == "ITEM-1"]

            adopt({"text": before_rounds()})
            w.ends, w.held = cut, {"ITEM-2", "ITEM-3"}  # held: the lane has two slots
            assert w.admit("ITEM-1", spec={**spec(), "finding": wrote}).status == 201
            assert [w.admit(item).status for item in ("ITEM-2", "ITEM-3")] == [201, 201]
            service = Service(w)
            try:
                ended = ("withdrawn", "escalated", "merged")
                await drive(w, service, lambda: w.states()["ITEM-1"] in ended, "ITEM-1 ended")
                assert w.states()["ITEM-1"] == "withdrawn", w.path("ITEM-1")
                assert w.path("ITEM-1").count("fixing") == 2
                await drive(w, service, lambda: w.states()["ITEM-3"] == "building", "the next one")
                pull = w.repo.pull_of(w.branch("ITEM-1"))
                await drive(w, service, lambda: not pull.open, "its pull request closed")
                # Beside the comment of its reviews (sortyard.services.review_comment).
                closing = [c for c in pull.comments if "**Sortyard reviewed" not in c]
                assert not pull.merged and closing == [
                    "Sortyard closed this pull request: the change did not get through review in"
                    " its fix rounds. The branch is kept."
                ]
                assert w.repo.refs.get(f"refs/heads/{w.branch('ITEM-1')}")  # the branch is kept
                old = w.api.ws("GET", "/items/ITEM-1", "viewer").body
                stay: dict[str, Any] = dict.fromkeys(("owner", "limit", "reason", "action"))
                stay |= {"item": "ITEM-1", "tenant": WS, "state": "withdrawn", "sequence": 99}
                stay |= {"kind": "terminal", "entered_at": old["entered_at"], "cause": "outcome"}
                stay |= {"from_state": "decision", "from_kind": "decision", "detail": {}}
                stay |= {"dispatch": 99, "attempt": 1, "deadline": None}
                Ledger(w.connect).escalate(stay, {"job_cleanup_refused": "forbidden"})
                (ask,) = asks()  # one entry, a refused cleanup of its Job or not
                assert ask["answers"] == ["start-over"]

                merging = before_rounds().replace(
                    'withdraw = "withdrawn"', 'withdraw = "merged", abandon = "withdrawn"'
                )
                adopt({"text": merging})
                assert w.admit("ITEM-4").status == 201
                adopt({"follow": "default"})
                body = {"answer": "start-over", "reason": "Start over.", "outcome": "Do less."}
                body["stay_entered_at"] = ask["stay_entered_at"]
                begun = w.api.ws("POST", "/items/ITEM-1/requests", "operator", body)
                assert begun.status == 202, begun.body
                new = begun.body["follow_up"]
                again = w.api.ws("POST", "/items/ITEM-1/requests", "operator", body)
                assert again.status == 409 and new not in json.dumps(again.body)  # one press
                item = w.api.ws("GET", f"/items/{new}", "viewer").body
                kept = {k: v for k, v in old["spec"].items() if k != "finding"}
                assert new != "ITEM-1" and item["spec"] == {**kept, "outcome": "Do less."}
                w.held = set()
                rest = ("ITEM-2", "ITEM-4", new)
                await drive(w, service, lambda: all(w.states()[i] in ended for i in rest), "rest")
            finally:
                await service.kill()
            assert [w.states()[i] for i in rest] == ["escalated", "escalated", "merged"]
            assert [w.path(i).count("fixing") for i in rest] == [2, 1, 2]
            build = next(b for b in w.ran if b["item"] == new)
            assert build["mode"] == "build" and build["base"] == "main"
            for served in (pull.comments, ask, item, build):
                assert not re.search("REVIEWER-WROTE|leak-[0-9a-f]{12}", json.dumps(served))

    asyncio.run(scenario())
