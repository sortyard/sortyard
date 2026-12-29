"""Acceptance (the plan's R1, reduced; owner's I117 addendum): an item's findings and answers,
round by round, with the findings open after each round (getItemFindings). The convergence
signal: open findings should fall round on round to zero. Who may answer the item reads what the
reviewer and the fixer wrote as well, masked; nobody else does (SY-DEC-049).

The item workflow, the engine (its test server), the ledger, the database and the API service
are real; only the owners are scripted, with replies in the shapes the worker gives them.
"""

from __future__ import annotations

import asyncio
import functools
import json
import pathlib
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest

from sortyard.api import handlers
from sortyard.engine import Registry
from sortyard.engine.testing import time_skipping_engine
from sortyard.kernel.item import register, start_item
from sortyard.kernel.ledger import Ledger
from sortyard.kernel.states import StateTable, load, one_pass_text
from sortyard.secrets import revision
from sortyard.secrets.revision import Slots
from tests import test_one_redaction
from tests.api_harness import ITEM, WS, Api, running_api
from tests.fake_kernel_api import Contract
from tests.kernel_harness import Owners, until
from tests.pg import requires_postgres
from tests.runtime_harness import LANE as LANE_TEXT
from tests.runtime_harness import Service, World, drive, world
from tests.test_secret_store import store_for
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
    assert reply.body == {"item_id": ITEM, "open": None, "words": "withheld", "rounds": []}
    assert api.ws("GET", "/items/no-such-item/findings", "viewer").status == 404


LANE_SECRET = "the-lane-secret-value"  # what the harness's lane gives its Jobs, in no known shape
LOGIN = "opaque-refresh-9f8e7d6c"  # inside a login document of another lane, given to no Job here
USER = "opaque-user-5b4a3c2d"  # the user of a URL in that document, which has a password too
REPLACED = "opaque-replaced-1f2e3d4c"  # a stored credential removed since, not yet collected
SHAPED = "sk-" + "q" * 24  # a token whose shape a key's slug keeps
OTHER_LANE = (
    LANE_TEXT.replace('lane = "walwarden"', 'lane = "other"')
    .replace("walwarden/app", "other/app")
    .replace("walwarden/infra", "other/infra")
    .replace("MODEL_API_KEY", "LOGIN_FILE")
)


@requires_postgres
def test_who_may_answer_reads_the_words_of_the_findings_and_nobody_else_does(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CASE 1-3 of sy-decider-reads-findings (SY-DEC-049), as deployed: the launcher's review and
    one-pass fix Jobs, the kernel service that masks a copy of their words, and the API."""
    why = [f"no: {LANE_SECRET} is a test's. {'y' * 3000} {LOGIN}", "in the code", "a caller"]
    findings = [
        {"key": "lost write", "file": "src/queue.py", "text": "the retry drops the last write"},
        # Too long for the message: the workflow reads the whole result, by the same key.
        {
            "key": f"leak {LANE_SECRET} {SHAPED}",
            "text": f"prints {LANE_SECRET}, {LOGIN}, {USER}, {REPLACED}, {SECRET} " + "z" * 3000,
        },
        {"key": f"password={SECRET}", "text": LOGIN, "kind": "security"},
    ]
    keys = ["password-" + SECRET.lower().replace("_", "-"), "lost-write"]
    keys.append(f"leak-{LANE_SECRET}-{SHAPED}")
    answers = [
        {"key": key, "answer": answer, "reason": reason}
        for key, answer, reason in zip(keys, ("disagree", "stale", "disagree"), why, strict=True)
    ]
    actions = {
        "build": "commit:feature.txt",
        "review": "say:" + json.dumps({"verdict": "findings", "findings": findings}),
        "fix": "say:" + json.dumps({"answers": answers}),
    }
    # Stopped before this release: their stays are as an earlier worker reported them.
    old, late = "OLD-1", "OLD-2"
    handed = [
        {"key": "old-one", "text": f"the log prints {LANE_SECRET} " + "x" * 5000},
        # An earlier worker's slug, of `password=<value>`: what it hides cannot be told any more.
        {"key": "password-opaque-legacy-value", "text": "an old key"},
    ]
    stays = [("reviewing", {"head": A}), ("fixing", {"head": A, "findings": handed})]
    again = {"key": "another", "text": "a later round found this"}
    monkeypatch.setattr(test_one_redaction, "STAYS", stays)

    def rounds(w: World, item: str, role: str = "operator") -> list[dict[str, Any]]:
        reply = w.api.ws("GET", f"/items/{item}/findings", role)
        assert reply.status == 200, reply.body
        assert reply.body["words"] == ("served" if role in ("admin", "operator") else "withheld")
        errors = Contract().response_errors(
            Contract().operation("getItemFindings"), 200, "application/json", reply.body
        )
        assert errors == []
        found: list[dict[str, Any]] = reply.body["rounds"]
        return found

    def unknown(w: World) -> bool:
        said = [f["text"] for f in rounds(w, late)[0]["findings"]]
        assert set(said) <= {handlers.WORDS_UNCLEARED, handlers.WORDS_UNKNOWN}
        return handlers.WORDS_UNKNOWN in said

    def served(w: World) -> bool:
        """Nothing of what was found waits to be checked."""
        return handlers.WORDS_UNCLEARED not in json.dumps([rounds(w, "ITEM-1"), rounds(w, old)])

    def rotated(w: World) -> bool:
        """A later round of the same item, by a Job that began after the value was gone, is served;
        what the earlier one wrote stays withheld, also where the later stay carries it."""
        found = rounds(w, late)
        assert found[0]["findings"][0]["text"] == handlers.WORDS_UNKNOWN
        said = [f["text"] for f in found[-1]["findings"]]
        assert set(said) <= {again["text"], handlers.WORDS_UNCLEARED, handlers.WORDS_UNKNOWN}
        return said == [again["text"], handlers.WORDS_UNKNOWN]

    async def scenario() -> None:
        lanes = {"other": OTHER_LANE}
        async with world(tmp_path, adopted=None, actions=actions, more_lanes=lanes) as w:
            w.env["SORTYARD_OBSERVER_INTERVAL_SECONDS"] = "0.2"
            url = f"https://{USER}:pw@mirror.invalid/simple"
            document = json.dumps({"login": {"refresh": LOGIN, "expires": 1}, "index": url})
            w.cluster.add_secret("login-file", {"LOGIN_FILE": document})
            slots = Slots(store_for(w.cluster), w.connect)
            slot, value = "byok/openai/replaced", {"OPENAI_API_KEY": REPLACED.encode()}
            slots.write(slot, WS, slots.write(slot, WS, None, value), None)
            test_one_redaction.record(Ledger(w.connect), old)
            assert rounds(w, old)[0]["findings"][0]["text"] == handlers.WORDS_UNCLEARED
            assert w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"]).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states()["ITEM-1"] == "escalated", "the stop")
                await drive(w, service, lambda: served(w), "the words served", 30)
                # The replaced value is deleted: what is read of an item it may be quoted in is
                # withheld from then on, and what was cleared while it was known stays served.
                assert revision.collect(w.connect, slots.store, grace=0) == 1
                test_one_redaction.record(Ledger(w.connect), late)
                await drive(w, service, lambda: unknown(w), "the words withheld", 30)
                stays.append(("reviewing", {"head": B}))
                stays.append(("fixing", {"head": B, "findings": [again, handed[0]]}))
                test_one_redaction.record(Ledger(w.connect), late, datetime.now(UTC), had=2)
                await drive(w, service, lambda: rotated(w), "the later round served", 30)
            finally:
                await service.kill()
            check(w)

    def check(w: World) -> None:
        words = [
            {"key": "password-***", "text": handlers.WORDS_EMPTY},
            {
                "key": "lost-write",
                "file": "src/queue.py",
                "text": "the retry drops the last write",
            },
            {"key": "leak-***-***", "text": "prints ***, ***, ***, ***, *** " + "z" * 3000},
        ]
        for role in ("admin", "operator"):
            review_round, fix = rounds(w, "ITEM-1", role)[:2]
            kept = [
                {k: f[k] for k in f if k not in ("index", "kind")} for f in review_round["findings"]
            ]
            assert kept == words
            assert [f["text"] for f in fix["findings"]] == [f["text"] for f in words]
            # Every finding was matched to its answer by the key the reviewer gave it.
            assert [f["answer"] for f in fix["findings"]] == ["disagree", "stale", "disagree"]
            said = why[0][:600].replace(LANE_SECRET, "***")  # cut as the stay holds it
            assert [f["reason"] for f in fix["findings"]] == [said, *why[1:]]
            before, legacy = rounds(w, old, role)[0]["findings"]
            assert before["text"] == ("the log prints *** " + "x" * 5000)[:4000]
            assert (legacy["key"], legacy["text"]) == (handlers.WORDS_EMPTY, "an old key")
        quoted = ("last write", "lost-write", "queue.py", "in the code", "yyyy", "xxxx", "prints")
        for role in ("viewer", "filer", "grooming-agent", "conductor"):
            found = rounds(w, "ITEM-1", role)
            assert found[0]["findings"] == [
                {"index": 0, "kind": "security"},
                {"index": 1, "kind": None},
                {"index": 2, "kind": None},
            ]
            assert not any(word in json.dumps(found) for word in quoted), (role, found)
        # The other reads, for who may answer (the timeline is the item's Events as served); then
        # the audit log, and the Events the reads of the findings left.
        for part in ("", "/timeline", "/runs"):
            reply = w.api.ws("GET", f"/items/ITEM-1{part}", "operator")
            assert reply.status == 200, reply.body
            assert not any(word in json.dumps(reply.body) for word in quoted), (part, reply.body)
        with w.connect() as conn:
            audited = [doc for (doc,) in conn.execute("SELECT doc FROM sortyard.audit_log")]
            of_reads = "SELECT doc FROM sortyard.event WHERE object_kind = 'protected_read'"
            events = [doc for (doc,) in conn.execute(of_reads)]
            copies = conn.execute("SELECT words FROM sortyard.finding_words").fetchall()
        assert events and not any(word in json.dumps([audited, events]) for word in quoted)
        secrets = [LANE_SECRET, LOGIN, USER, REPLACED, SHAPED, SECRET]
        secrets.append(SECRET.lower().replace("_", "-"))
        assert not any(secret in json.dumps(copies) for secret in secrets)
        reads = [e for e in audited if e["object"] == {"kind": "item_findings", "id": "ITEM-1"}]
        assert {(e["action"], e["actor"]["id"]) for e in reads} == {
            ("read", "op-admin"),
            ("read", "op-operator"),
        }

    asyncio.run(scenario())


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
