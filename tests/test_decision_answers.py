"""Acceptance (sy-decision-answers; plan item D3, P5 of SY-DEC-040's I117 amendment): the answers
a person can give a decision are the set continue, choose, direct, waive, defer,
accept-out-of-scope, change-spec, re-scope, relink, restart, withdraw and wait.

- Each question offers only the answers that fit its cause (the shipped table's `answers` on its
  decision state), and requestItemChange refuses any other with 422.
- Who may give which is the decision policy's, by role: an operator's answer that would close a
  security or data-loss finding (waive, defer, accept-out-of-scope; audit of 2026-12-07, S4) is
  refused (403) naming the role it takes, admin.
- defer of an unresolved finding (a one-pass fix round) closes it, admits a linked follow-up item
  carrying it, and the item goes on to its checks and merges.
- change-spec on an item with a branch writes a new input version and sends the item to fixing
  on that branch; restart is the only answer that discards the branch.

The item workflow, the engine (its test server), the ledger, the database and the API service are
real; only the owners are scripted, with replies in the shapes the worker gives them.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import functools
import json
import pathlib
from collections.abc import Callable, Iterator, Mapping
from typing import Any

import psycopg
import pytest

from sortyard.api import handlers
from sortyard.engine import Registry
from sortyard.engine.testing import time_skipping_engine
from sortyard.kernel import policy as policies
from sortyard.kernel.item import register, start_item, workflow_id
from sortyard.kernel.ledger import Ledger
from sortyard.kernel.states import ASKED, FIX, ORIGIN, load, shipped, shipped_text
from tests.api_harness import WS, Api, FakeSignals, FakeStarts, running_api
from tests.kernel_db import SPEC, enter
from tests.kernel_harness import Owners, until
from tests.pg import requires_postgres
from tests.runtime_harness import Service, drive, world
from tests.worker_harness import LANE

A, B, C = ("a" * 40, "b" * 40, "c" * 40)
PERSON_ANSWERS = (
    "continue", "choose", "direct", "waive", "defer", "accept-out-of-scope", "change-spec",
    "re-scope", "relink", "restart", "withdraw", "wait",
)  # fmt: skip
CAUSES = (
    "unproven", "unresolved", "no-change", "stuck", "no-progress", "limit", "unanswered",
    "unrelated-failure",
    "unknown-need",  # the planning stage's question (G3): add-to-set, re-scope, proceed or withdraw
    "unanswered-after-fix",  # a review of a fix's diff held (rule fix-diff-review)
    "repeat-finding",  # a finding raised again after two fix rounds (sy-repeat-finding-redesign)
    "refused",  # a review Codex refused, again after the resume (sy-review-refusal-outcome)
)  # fmt: skip
NEW_SPEC = {
    "outcome": "the changed outcome",
    "acceptance": [{"name": "the changed test", "test": "tests/test_changed.py"}],
}


# --- the table and the policy -------------------------------------------------------------------


def test_each_cause_lists_the_answers_that_fit_it_and_every_answer_is_the_tables() -> None:
    decision = shipped().states["decision"]
    assert set(CAUSES) | {"request"} == set(decision.answers)
    listed = {answer for answers in decision.answers.values() for answer in answers}
    assert set(PERSON_ANSWERS) <= listed <= set(decision.next)
    # Closing a finding fits only a question with findings left open; a held review of a fix's
    # diff is closed by a waive alone (the head is accepted as reviewed).
    for closing in ("defer", "accept-out-of-scope"):
        assert [c for c in CAUSES if closing in decision.answers[c]] == ["unresolved"]
    held = [c for c in CAUSES if "waive" in decision.answers[c]]
    assert held == ["unresolved", "unanswered-after-fix"]
    assert decision.answers["unanswered"] == ("withdraw", "wait")
    # A question of no progress is not answered by doing the same work again.
    assert "continue" not in decision.answers["no-progress"]
    assert policies.offered(decision.answers, "unrunnable") == decision.answers["limit"]


def test_restart_is_the_only_answer_that_discards_the_branch() -> None:
    """Every answer but restart goes on from the item's branch: a fix on it, its checks, back to
    the question's state, a wait, or the end; restart alone goes to a build from the base."""
    table = shipped()
    decision = table.states["decision"]
    before_branch = {"admitted", "preflight", "building"}
    starts_over = [a for a in PERSON_ANSWERS if decision.next[a] in before_branch]
    assert starts_over == ["restart"]
    # A person's words for the work go to the fix after the review, the build before it.
    for words in ("choose", "direct", "change-spec", "re-scope"):
        assert decision.next[words] == FIX
    assert decision.next["continue"] == decision.next["relink"] == ASKED
    for closing in ("waive", "defer", "accept-out-of-scope"):
        assert decision.next[closing] == "checking-after-fix"


def test_the_loader_takes_answers_only_from_a_decision_state_and_only_its_own() -> None:
    text = shipped_text()
    bad = text.replace('unanswered = ["withdraw", "wait"]', 'unanswered = ["withdraw", "merge"]')
    with pytest.raises(ValueError, match="merge"):
        load(bad)
    moved = text.replace(
        'next = { merged = "merged", conflict = "fixing", moved = "checking-after-fix", '
        'no-progress = "decision", unreviewed = "reviewing" }',
        'next = { merged = "merged", conflict = "fixing", moved = "@asked" }',
    )
    with pytest.raises(ValueError, match="only a decision state"):
        load(moved)
    assert ORIGIN != ASKED


def question(kind: str | None, answer: str = "waive") -> dict[str, Any]:
    request = {"answer": answer, **({"kind": kind} if kind else {})}
    return {"state": "escalated", "cause": "request", "request": request}


def test_the_shipped_policy_keeps_closing_a_grave_finding_for_an_admin() -> None:
    shipped_policy = policies.shipped()
    for closing in policies.CLOSING:  # waive, defer, accept-out-of-scope (audit S4)
        for grave in ("security", "data-loss"):
            asked = question(grave, closing)
            assert not policies.grants(shipped_policy, asked, closing, "operator")
            assert policies.grants(shipped_policy, asked, closing, "admin")
        assert policies.grants(shipped_policy, question("other", closing), closing, "operator")
    for answer in PERSON_ANSWERS:
        if answer not in policies.CLOSING:
            assert policies.grants(shipped_policy, question(None, answer), answer, "operator")
        assert policies.grants(shipped_policy, question("security", answer), answer, "admin")
        for role in ("viewer", "conductor", "build-worker"):
            assert not policies.grants(shipped_policy, question(None, answer), answer, role)


# --- the API and a running item -----------------------------------------------------------------


def found(key: str, kind: str | None = None) -> dict[str, str]:
    return {"key": key, "text": f"{key}: what the reviewer saw"} | ({"kind": kind} if kind else {})


def review(head: str, *findings: dict[str, Any]) -> dict[str, Any]:
    detail = {"head": head, "finding": findings[0]["key"], "findings": list(findings), "dropped": 0}
    return {"outcome": "findings", "detail": detail}


def unresolved(head: str, *places: int) -> dict[str, Any]:
    """A one-pass fix that left findings without a settling answer (sortyard.services.worker)."""
    codes = ",".join("d" if n in places else "f" for n in range(max(places) + 1))
    answers = {"codes": codes, "reasons": {str(n): "not so" for n in places}}
    return {"outcome": "unresolved", "detail": {"head": head, "answers": answers,
                                                "unresolved": list(places)}}  # fmt: skip


ESCALATES = {
    "checking": [{"outcome": "green", "detail": {"head": A}}],
    "reviewing": [review(A, found("leak", "security"), found("naming"))],
    "fixing": [unresolved(B, 0, 1)],
}


class Running:
    """An API service whose admissions start real item workflows on the test engine, decided by
    the item's pinned policy as the lane runtime decides (sortyard.lane.runtime)."""

    def __init__(self, loop: asyncio.AbstractEventLoop, engine: Any) -> None:
        self.loop, self.engine = loop, engine
        self.conninfo = ""
        self.started: list[str] = []

    def connect(self) -> psycopg.Connection[Any]:
        return psycopg.connect(self.conninfo)

    def start(self, tenant: str, item: str, risk_tier: str, table: Any) -> None:
        self.started.append(item)
        run = start_item(self.engine, item, tenant=tenant, risk_tier=risk_tier, table=table)
        asyncio.run_coroutine_threadsafe(run, self.loop).result(30)

    def signal(self, workflow: str, name: str, payload: Any) -> None:
        sent = self.engine.signal(workflow, name, payload)
        asyncio.run_coroutine_threadsafe(sent, self.loop).result(30)

    def decide(self, question: Mapping[str, Any]) -> Any:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT decision_policy FROM sortyard.item_spec"
                " WHERE workspace_id = %s AND item_id = %s",
                (question["tenant"], question["item"]),
            ).fetchone()
        chosen = policies.from_record(row[0]) if row and row[0] else policies.shipped()
        reply = chosen.decide(question)
        if reply is None:
            return None
        extra = policies.detail(question, reply["answer"])
        return reply if extra is None else {**reply, "detail": extra}


def admit_body(item: str) -> dict[str, Any]:
    return {
        "id": item,
        "project_id": "proj-a",
        "title": item,
        "lane": LANE.name,
        "repository": "walwarden/app",
        "spec": SPEC,
    }


def runs_of(api: Api, item: str) -> list[tuple[str, Any]]:
    with psycopg.connect(api.conninfo) as conn:
        rows = conn.execute(
            "SELECT state, detail FROM sortyard.item_run WHERE workspace_id = %s AND item_id = %s"
            " ORDER BY sequence",
            (WS, item),
        ).fetchall()
    return [(row[0], row[1]) for row in rows]


def path_of(api: Api, item: str) -> list[str]:
    return [state for state, _ in runs_of(api, item)]


def answered(
    item: str, script: dict[str, list[Any]], ask: Callable[[Api], Any], until_state: str
) -> dict[str, Any]:
    """Admit `item` through the API, run it on the owners' `script` until it is escalated, send
    what `ask` sends, and run it until it is in `until_state`. What was answered, and the path."""
    owners = Owners(script={f"{item}/{state}": list(r) for state, r in script.items()})

    async def scenario() -> dict[str, Any]:
        async with time_skipping_engine() as skipping:
            running = Running(asyncio.get_running_loop(), skipping.engine)
            kernel = handlers.Kernel({LANE.name: LANE}, running.start, connect=running.connect)
            serving = running_api(signal_item=running.signal, kernel=kernel)
            api = await asyncio.to_thread(next, serving)
            running.conninfo = api.conninfo
            registry = Registry()
            by_owner = {s.owner: owners.owner for s in shipped().states.values() if s.owner}
            record = Ledger(functools.partial(psycopg.connect, api.conninfo)).record
            register(registry, owners=by_owner, decide=running.decide, record=record)
            worker = asyncio.create_task(skipping.engine.run_worker(registry))
            try:
                admitted = await asyncio.to_thread(api.ws, "POST", "/items", "operator",
                                                   admit_body(item))  # fmt: skip
                assert admitted.status == 201, admitted.body

                async def last() -> list[str]:
                    return await asyncio.to_thread(path_of, api, item)

                await until(last, lambda p: p[-1:] == ["escalated"], f"{item} escalated")
                got = await asyncio.to_thread(api.ws, "GET", f"/items/{item}", "viewer")
                asks = await asyncio.to_thread(api.ws, "GET", "/projects/proj-a/asks", "viewer")
                reply = await asyncio.to_thread(ask, api)
                if reply.status == 202:
                    await until(last, lambda p: p[-1:] == [until_state], f"{item} {until_state}")
                follow_up = reply.body.get("follow_up") if reply.status == 202 else None
                return {
                    "question": got.body["question"],
                    "reply": reply,
                    "path": await last(),
                    "runs": await asyncio.to_thread(runs_of, api, item),
                    "follow_up": follow_up
                    and (
                        await asyncio.to_thread(api.ws, "GET", f"/items/{follow_up}", "viewer")
                    ).body,
                    "started": running.started,
                    "calls": owners.calls,
                    "view": await asyncio.to_thread(api.ws, "GET", f"/items/{item}", "viewer"),
                    "asks": asks.body["asks"],
                    "findings": (
                        await asyncio.to_thread(api.ws, "GET", f"/items/{item}/findings", "viewer")
                    ).body,
                }
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
                await asyncio.to_thread(next, serving, None)

    return asyncio.run(scenario())


def send(item: str, answer: str, role: str = "operator", **body: Any) -> Callable[[Api], Any]:
    def ask(api: Api) -> Any:
        sent = {"answer": answer, "reason": f"a person answers {answer}", **body}
        return api.ws("POST", f"/items/{item}/requests", role, sent)

    return ask


@requires_postgres
def test_an_unresolved_finding_answered_defer_is_closed_followed_up_and_the_item_merges() -> None:
    # The findings include a security one: closing it takes an admin (S4).
    ran = answered("defer-a", ESCALATES, send("defer-a", "defer", "admin"), "merged")
    assert ran["question"]["cause"] == "unresolved" and "defer" in ran["question"]["answers"]
    reply = ran["reply"]
    assert reply.status == 202, reply.body
    follow_up = reply.body["follow_up"]
    assert follow_up == ran["started"][1]  # admitted like any item: its workflow was started
    path = ran["path"]
    after = path[path.index("escalated") + 1 :]
    # On to the checks after the fix and the merge: no second fix round, no second review.
    assert after == ["decision", "admitted", "checking-after-fix", "merging", "merged"]
    assert path.count("fixing") == 1 and path.count("reviewing") == 1
    (detail,) = [d for state, d in ran["runs"] if state == "checking-after-fix"]
    # The finding is closed on the item: what closed it, which, and where it went.
    assert detail["closed"] == {"answer": "defer", "findings": [0, 1], "follow_up": follow_up}
    assert detail["head"] == B
    # The follow-up carries the findings and waits for the item it came from.
    item = ran["follow_up"]
    assert item["blocked_by"] == ["defer-a"]
    assert (item["lane"], item["repository"], item["project_id"]) == (
        LANE.name, "walwarden/app", "proj-a",
    )  # fmt: skip
    deferred = item["spec"]["deferred"]
    assert deferred["from"] == "defer-a"
    # Carried by reference, by place and kind: never a reviewer's key or text, which the
    # follow-up's title, spec and pull request body would publish.
    assert deferred["findings"] == [
        {"index": 0, "kind": "security"}, {"index": 1, "kind": None},
    ]  # fmt: skip
    fixing_stay = next(n for n, (state, _) in enumerate(ran["runs"], 1) if state == "fixing")
    assert deferred["stay"] == fixing_stay
    published = repr([item["title"], item["spec"]["outcome"], item["spec"]["acceptance"]])
    assert "leak" not in published and "what the reviewer saw" not in published
    assert "what the reviewer saw" not in repr(item["spec"])
    first_test: Any = SPEC["acceptance"]
    assert item["spec"]["acceptance"][0]["test"] == first_test[0]["test"]
    # The findings a person closed are not open any more.
    findings = ran["findings"]
    assert findings["open"] == 0, findings
    fix_round = [r for r in findings["rounds"] if r["kind"] == "fix"][-1]
    assert [f.get("closed") for f in fix_round["findings"]] == ["defer", "defer"]
    # The console's open asks list the question and the answers it takes.
    (ask,) = ran["asks"]
    assert ask["cause"] == "unresolved" and ask["answers"] == ran["question"]["answers"]


@requires_postgres
def test_change_spec_writes_an_input_version_and_sends_the_item_to_fixing_on_its_branch() -> None:
    script = {
        **ESCALATES,
        "fixing": [unresolved(B, 1), {"outcome": "fixed", "detail": {"head": C}}],
    }
    ask = send("spec-a", "change-spec", spec=NEW_SPEC)
    ran = answered("spec-a", script, ask, "merged")
    reply = ran["reply"]
    assert reply.status == 202, reply.body
    assert reply.body["input_version"] == 2
    path = ran["path"]
    after = path[path.index("escalated") + 1 :]
    assert after == ["decision", "admitted", "fixing", "checking-after-fix", "merging", "merged"]
    assert "building" not in after  # the branch is kept: no build from the base
    view = ran["view"].body
    assert (view["spec"], view["input_version"]) == (NEW_SPEC, 2)
    fix = [c for c in ran["calls"] if c["state"] == "fixing"][-1]
    assert fix["detail"]["head"] == B  # on the head the first fix left
    assert fix["detail"]["input_version"] == 2
    assert fix["detail"]["finding"].startswith("change-spec: ")


@requires_postgres
def test_restart_sends_the_item_to_a_build_again() -> None:
    ran = answered("restart-a", ESCALATES, send("restart-a", "restart"), "merged")
    assert ran["reply"].status == 202, ran["reply"].body
    path = ran["path"]
    after = path[path.index("escalated") + 1 :]
    assert after[:3] == ["decision", "admitted", "building"]


def test_restart_builds_from_the_base_and_no_other_answer_does() -> None:
    """restart's build is told to start the branch again (the worker then checks out the base,
    not the work tip); a person's other answers carry no such word."""
    request = {"id": "req-1", "answer": "restart", "reason": "again", "via": policies.CHECKED}
    asked = {"state": "escalated", "cause": "request", "request": request, "detail": {}}
    assert policies.detail(asked, "restart") == {
        "answered": {"answer": "restart", "request": "req-1"}, "restart": True,
    }  # fmt: skip
    for answer in PERSON_ANSWERS:
        if answer != "restart":
            got = policies.detail({**asked, "request": {**request, "answer": answer}}, answer)
            assert not (got or {}).get("restart"), answer


@requires_postgres
def test_change_spec_before_the_review_goes_to_a_build_and_the_review_not_to_a_fix() -> None:
    """Before its review an item's new spec is built on its branch and goes through the checks
    and the review: never to a fix, whose checks would lead straight to the merge."""
    script = {
        "building": [
            {"outcome": "no-change", "detail": {"head": A}},
            {"outcome": "built", "detail": {"head": B}},
        ],
    }
    ran = answered("early-a", script, send("early-a", "change-spec", spec=NEW_SPEC), "merged")
    assert ran["reply"].status == 202, ran["reply"].body
    assert ran["question"]["cause"] == "no-change"
    path = ran["path"]
    after = path[path.index("escalated") + 1 :]
    assert "fixing" not in after and "checking-after-fix" not in after
    assert after[:3] == ["decision", "admitted", "building"]
    assert after.index("checking") < after.index("reviewing") < after.index("merging")
    build = [c for c in ran["calls"] if c["state"] == "building"][-1]
    assert build["detail"]["direction"].startswith("a person answers change-spec")
    assert not build["detail"].get("restart")


@requires_postgres
def test_direct_on_an_unresolved_question_carries_the_open_findings_to_the_fix() -> None:
    """A person's words do not drop the findings left open: the fix is handed them again, and
    asked for an answer to each."""
    script = {
        **ESCALATES,
        "fixing": [unresolved(B, 0, 1), {"outcome": "fixed", "detail": {"head": C}}],
    }
    ran = answered("direct-a", script, send("direct-a", "direct"), "merged")
    assert ran["reply"].status == 202, ran["reply"].body
    fix = [c for c in ran["calls"] if c["state"] == "fixing"][-1]
    assert [f["key"] for f in fix["detail"]["findings"]] == ["leak", "naming"]
    assert fix["detail"]["findings"][0]["kind"] == "security"
    assert fix["detail"]["direction"] == "a person answers direct"
    assert "carry" not in fix["detail"]


@requires_postgres
def test_a_long_direction_is_kept_whole_in_the_decision_record_and_handed_to_the_fix() -> None:
    """sy-direction-no-silent-cut: a direct with a 3000-character reason (past the 1000 it was
    cut at) is recorded whole, as the decision's finding and direction, and the fix is handed it
    whole; a short one is recorded as before (`test_direct_on_an_unresolved_question_...`)."""
    long = ("Point one of four, then two, three and four; " * 70)[:2995] + " END."
    assert len(long) == 3000
    script = {
        **ESCALATES,
        "fixing": [unresolved(B, 0, 1), {"outcome": "fixed", "detail": {"head": C}}],
    }
    ran = answered("direct-long", script, send("direct-long", "direct", reason=long), "merged")
    assert ran["reply"].status == 202, ran["reply"].body
    recorded = [d for _, d in ran["runs"] if isinstance(d, dict) and "direction" in d]
    assert recorded, ran["runs"]
    for detail in recorded:
        assert detail["direction"] == long
        assert detail["finding"] == f"direct: {long}"
    fix = [c for c in ran["calls"] if c["state"] == "fixing"][-1]
    assert fix["detail"]["direction"] == long


@requires_postgres
def test_a_direction_at_the_limit_is_kept_whole_on_the_fixing_stay_it_sent_and_in_its_brief(
    tmp_path: pathlib.Path,
) -> None:
    """sy-direction-no-silent-cut, through the production lane: a person directs a fix of a held
    review with a reason of DIRECTION_LIMIT (8000) characters. The fixing stay that answer sent,
    as GET /items/{id}/runs serves it and linked to the request by its id, records the direction
    whole, and the fix's brief quotes it whole."""
    words = "Keep the rule in one place; every caller goes through it. "
    long = (words * (policies.DIRECTION_LIMIT // len(words) + 1))[: policies.DIRECTION_LIMIT - 5]
    long += " END."
    assert len(long) == policies.DIRECTION_LIMIT

    async def scenario() -> None:
        actions = {"build": "commit:feature.txt", "fix": "commit:fix.txt",
                   "review": "review-introduce-security"}  # fmt: skip
        async with world(tmp_path, adopted=shipped_text(), actions=actions) as w:
            admitted = w.admit("LONG-FIX", needs=["secret:MODEL_API_KEY"], title="Add feature")
            assert admitted.status == 201, admitted.body
            service = Service(w)

            def fixes() -> list[dict[str, Any]]:
                return [b for b in w.ran if b["mode"] == "fix"]

            try:
                await drive(w, service, lambda: w.path("LONG-FIX")[-1:] == ["escalated"], "held")
                assert fixes() and len(fixes()) == 1, w.path("LONG-FIX")
                sent = {"answer": "direct", "reason": long}
                reply = w.api.ws("POST", "/items/LONG-FIX/requests", "operator", sent)
                assert reply.status == 202, reply.body
                request_id = reply.body["id"]
                await drive(w, service, lambda: len(fixes()) == 2, "the directed fix")
            finally:
                await service.kill()
            runs = w.api.ws("GET", "/items/LONG-FIX/runs", "viewer")
            assert runs.status == 200, runs.body
            sent_by = [
                r for r in runs.body["items"]
                if r["state"] == "fixing"
                and (r["detail"] or {}).get("answered", {}).get("request") == request_id
            ]  # fmt: skip
            assert len(sent_by) == 1, runs.body["items"]
            (stay,) = sent_by
            assert stay["detail"]["direction"] == long
            # (Its `finding` is withheld from every read by `handlers.redacted`, whatever its
            # length: the direction is what the record serves of a person's words.)
            text = fixes()[1]["text"]
            assert "A person's direction for this fix" in text and json.dumps(long) in text

    asyncio.run(scenario())


def test_the_answers_rules_match_only_a_request_checked_against_the_question() -> None:
    """An item whose table lists no answers (admitted before them, decided by the deployment's
    policy) sends requests requestItemChange did not check: the rules for a person's answers do
    not match them, so the policy decides them as it did before."""
    shipped_policy = policies.shipped()
    for answer in ("withdraw", "recheck", "continue", "waive"):
        sent: dict[str, Any] = {"answer": answer, "by": {"role": "admin"}}
        legacy: dict[str, Any] = {"state": "building", "cause": "request", "request": sent}
        assert shipped_policy.decide(legacy) is None, answer
        checked = {**legacy, "request": {**sent, "via": policies.CHECKED}}
        assert shipped_policy.decide(checked) is not None, answer
    operator = {"state": "building", "cause": "request",
                "request": {"answer": "withdraw", "by": {"role": "operator"}}}  # fmt: skip
    assert shipped_policy.decide(operator) is not None  # the rule it always had


class _Drained:
    def __init__(self, signals: list[Any]) -> None:
        self.signals = signals

    def drain_signals(self, name: str) -> list[Any]:
        drained, self.signals = self.signals, []
        return drained


def test_the_workflow_takes_a_bound_answer_in_its_stay_alone() -> None:
    """A request bound to the stay of the question it was checked against (`stay`) is taken in
    that stay alone: once the item moved on, an answer authorized for one question (a waiver of
    an ordinary finding) is not applied to a later one. One bound to none is taken as before."""
    from sortyard.kernel.item import _Inputs

    def request(rid: str, **more: Any) -> dict[str, Any]:
        return {"kind": "request", "request": {"id": rid, "answer": "waive", **more}}

    ctx = _Drained([request("r1", stay=4), request("r2", stay=5), request("r3")])
    inputs = _Inputs(ctx, take_requests=True)  # type: ignore[arg-type]
    inputs.stay = 5
    inputs.enter(resuming=False)
    assert [r["id"] for r in inputs.requests] == ["r2", "r3"]


@requires_postgres
def test_a_checked_request_names_the_stay_it_was_checked_in(api: Api) -> None:
    held(api, "bind-a", "escalated", escalated_with("outcome", "stuck"))
    with psycopg.connect(api.conninfo) as conn:
        row = conn.execute(
            "SELECT sequence FROM sortyard.item WHERE workspace_id = %s AND id = %s",
            (WS, "bind-a"),
        ).fetchone()
    assert row is not None
    ok = api.ws("POST", "/items/bind-a/requests", "operator", {"answer": "wait", "reason": "x"})
    assert ok.status == 202, ok.body
    assert api.signals is not None
    (sent,) = api.signals.sent
    assert sent[1]["request"]["stay"] == row[0]
    assert sent[1]["request"]["via"] == policies.CHECKED


@requires_postgres
def test_an_operators_waiver_of_a_security_finding_is_refused_naming_the_admin_role() -> None:
    ran = answered("waive-a", ESCALATES, send("waive-a", "waive"), "escalated")
    reply = ran["reply"]
    assert reply.status == 403, reply.body
    assert reply.body["reason_code"] == "decision_policy"
    assert "security" in reply.body["detail"] and "admin" in reply.body["detail"]
    assert reply.body["roles"] == ["admin"]
    assert ran["path"][-1] == "escalated"  # nothing was sent: the item still waits


@requires_postgres
@pytest.mark.parametrize("closing", ["defer", "accept-out-of-scope"])
def test_an_operators_defer_or_acceptance_of_a_security_finding_is_refused_naming_admin(
    closing: str,
) -> None:
    """Audit of 2026-12-07, S4: defer and accept-out-of-scope close a finding as surely as a
    waiver does, so an operator may not give either for a security or data-loss finding."""
    item = f"close-{closing}"
    ran = answered(item, ESCALATES, send(item, closing), "escalated")
    reply = ran["reply"]
    assert reply.status == 403, reply.body
    assert reply.body["reason_code"] == "decision_policy"
    assert "security" in reply.body["detail"] and "admin" in reply.body["detail"]
    assert reply.body["roles"] == ["admin"]
    assert ran["path"][-1] == "escalated"  # nothing was sent: the item still waits
    assert ran["started"][1:] == []  # no follow-up was admitted


@requires_postgres
def test_an_operators_defer_of_findings_none_of_them_grave_is_granted() -> None:
    item = "defer-other"
    plain = {**ESCALATES, "reviewing": [review(A, found("naming"), found("order"))]}
    ran = answered(item, plain, send(item, "defer"), "merged")
    assert ran["reply"].status == 202, ran["reply"].body


@requires_postgres
def test_an_admins_waiver_of_a_security_finding_goes_on_to_the_checks_and_merge() -> None:
    ran = answered("waive-b", ESCALATES, send("waive-b", "waive", "admin"), "merged")
    assert ran["reply"].status == 202, ran["reply"].body
    path = ran["path"]
    assert path[path.index("escalated") + 1 :][:3] == ["decision", "admitted", "checking-after-fix"]


# --- refusals at requestItemChange, on items set in place ----------------------------------------


@pytest.fixture
def api() -> Iterator[Api]:
    signals = FakeSignals(set())
    holder: dict[str, str] = {}
    kernel = handlers.Kernel(
        {LANE.name: LANE}, FakeStarts(), connect=lambda: psycopg.connect(holder["conninfo"])
    )
    serving = running_api(signal_item=signals, kernel=kernel)
    api = next(serving)
    holder["conninfo"] = api.conninfo
    yield api
    next(serving, None)


def held(api: Api, item: str, state: str, detail: dict[str, Any]) -> None:
    """Admit `item` and set it in `state` with `detail`, as its workflow's record step would."""
    reply = api.ws("POST", "/items", "operator", admit_body(item))
    assert reply.status == 201, reply.body
    assert api.signals is not None
    api.signals.running.add(workflow_id(WS, item))
    connect = functools.partial(psycopg.connect, api.conninfo)
    enter(connect, item, "admitted")
    enter(connect, item, state, detail=detail)


def escalated_with(
    cause: str, outcome: str | None = None, action: str | None = None
) -> dict[str, Any]:
    asked: dict[str, Any] = {
        "state": "fixing",
        "cause": cause,
        "outcome": outcome,
        "action": action,
        "detail": {},
    }
    return {"need": "a-different-answer", "question": asked}


@requires_postgres
def test_each_question_lists_its_answers_and_one_outside_them_is_refused_422(api: Api) -> None:
    shipped_answers = shipped().states["decision"].answers
    cases = {
        "q-unproven": (escalated_with("outcome", "unproven"), "unproven"),
        "q-stuck": (escalated_with("outcome", "stuck"), "stuck"),
        "q-no-change": (escalated_with("outcome", "no-change"), "no-change"),
        "q-no-progress": (escalated_with("no-progress"), "no-progress"),
        "q-limit": (escalated_with("limit", action="narrow-or-split"), "limit"),
        "q-unanswered": (escalated_with("limit", action="unanswered"), "unanswered"),
    }
    for item, (detail, cause) in cases.items():
        held(api, item, "escalated", detail)
        got = api.ws("GET", f"/items/{item}", "viewer").body["question"]
        assert got == {"cause": cause, "answers": list(shipped_answers[cause])}, item
        outside = [a for a in PERSON_ANSWERS if a not in shipped_answers[cause]]
        assert outside, cause
        for answer in outside:
            reply = api.ws("POST", f"/items/{item}/requests", "admin",
                           {"answer": answer, "reason": "outside"})  # fmt: skip
            assert reply.status == 422, (item, answer, reply.body)
            assert reply.body["answers"] == list(shipped_answers[cause])
            assert cause in reply.body["detail"]
    # An item in work has no question open: what a person may ask of it is the request list.
    held(api, "q-work", "building", {})
    assert api.ws("GET", "/items/q-work", "viewer").body["question"]["cause"] == "request"
    refused = api.ws("POST", "/items/q-work/requests", "operator",
                     {"answer": "resume", "reason": "the gap of 2026-12-06"})  # fmt: skip
    assert refused.status == 422, refused.body
    # Resume and rebuild, answered 202 and then not applied before (2026-12-06): refused now.
    refused = api.ws("POST", "/items/q-stuck/requests", "operator",
                     {"answer": "rebuild", "reason": "the gap of 2026-12-06"})  # fmt: skip
    assert refused.status == 422, refused.body
    assert api.signals is not None and api.signals.sent == []
    # One that fits is sent, with the role the token carries.
    ok = api.ws("POST", "/items/q-work/requests", "operator", {"answer": "wait", "reason": "x"})
    assert ok.status == 202, ok.body
    (sent,) = api.signals.sent
    assert sent[1]["request"]["answer"] == "wait"
    assert sent[1]["request"]["by"]["role"] == "operator"


@requires_postgres
def test_an_answer_brings_its_input_and_no_other(api: Api) -> None:
    held(api, "in-a", "escalated", escalated_with("outcome", "stuck"))
    path = "/items/in-a/requests"
    missing = api.ws("POST", path, "operator", {"answer": "change-spec", "reason": "x"})
    assert missing.status == 422 and "spec" in missing.body["detail"], missing.body
    other = api.ws("POST", path, "operator", {"answer": "direct", "reason": "x", "spec": NEW_SPEC})
    assert other.status == 422, other.body
    untested = {"answer": "change-spec", "reason": "x", "spec": {"outcome": "no test"}}
    bad = api.ws("POST", path, "operator", untested)
    assert bad.status == 422, bad.body
    relinked = api.ws("POST", path, "operator",
                      {"answer": "relink", "reason": "x", "blocked_by": ["in-a"]})  # fmt: skip
    assert relinked.status == 422 and relinked.body["reason_code"] == "cycle", relinked.body


@requires_postgres
def test_an_item_pinned_to_an_earlier_policy_still_keeps_closing_a_grave_finding_for_an_admin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """Audit of 2026-12-07, S4: an item admitted under a policy that let an operator defer
    (the shipped one before S4, pinned at its admission) is refused all the same."""
    text = policies.shipped_text()
    for answer in ("defer", "accept-out-of-scope"):
        rule = f'request = "{answer}"\nrole = "operator"\nvia = "answers"\nkind = "other"\n'
        assert rule in text
        text = text.replace(rule, rule.replace('kind = "other"\n', ""))
    before = policies.load(text)
    assert policies.grants(before, question("security", "defer"), "defer", "operator")
    earlier = tmp_path / "decision_policy.toml"
    earlier.write_text(text)
    monkeypatch.setenv("SORTYARD_DECISION_POLICY", str(earlier))
    ran = answered("pinned-before", ESCALATES, send("pinned-before", "defer"), "escalated")
    reply = ran["reply"]
    assert reply.status == 403, reply.body
    assert reply.body["roles"] == ["admin"] and "security" in reply.body["detail"]


@requires_postgres
def test_an_item_whose_table_lists_no_answers_still_keeps_closing_a_grave_finding_for_an_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Audit of 2026-12-07, S4: the admin floor is checked before, and apart from, the table's
    answers: an item whose table lists none (one admitted before them) is refused all the same."""
    monkeypatch.setattr(handlers, "item_answers", lambda record: {})
    ran = answered("no-answers", ESCALATES, send("no-answers", "defer"), "escalated")
    reply = ran["reply"]
    assert reply.status == 403, reply.body
    assert reply.body["roles"] == ["admin"] and "security" in reply.body["detail"]
    assert ran["path"][-1] == "escalated"


@requires_postgres
def test_every_stop_reads_its_phase_workflow_and_what_fired_off_the_item(api: Api) -> None:
    """Owner, I112 addendum: a stop (an escalation, a decision) records the phase, the workflow
    name and table version, and the rule or outcome that fired, in plain fields on the item; an
    item in work has none. Names only: free text a request carried never reaches them."""
    held(api, "s-unproven", "escalated", escalated_with("outcome", "unproven"))
    held(api, "s-limit", "escalated", escalated_with("limit", action="unanswered"))
    held(api, "s-work", "building", {})
    got = api.ws("GET", "/items/s-unproven", "viewer").body["stop"]
    assert got["phase"] == "fixing"
    assert got["workflow"]["name"] == "sortyard.item"
    assert got["fired"] == {"cause": "outcome", "outcome": "unproven", "need": "a-different-answer"}
    limit = api.ws("GET", "/items/s-limit", "viewer").body["stop"]
    assert limit["fired"]["cause"] == "limit" and limit["fired"]["action"] == "unanswered"
    assert api.ws("GET", "/items/s-work", "viewer").body["stop"] is None
    # A decision entered from fixing on unresolved: read from the Event that entered it.
    connect = functools.partial(psycopg.connect, api.conninfo)
    held(api, "s-decision", "fixing", {})
    enter(connect, "s-decision", "decision", outcome="unresolved")
    got = api.ws("GET", "/items/s-decision", "viewer").body["stop"]
    assert got["phase"] == "fixing", got
    assert got["fired"]["cause"] == "outcome" and got["fired"]["outcome"] == "unresolved", got
    # Free text where a name belongs (a request answer shaped like a credential) is left out.
    secret = "ghp_" + "a" * 36
    held(api, "s-leak", "fixing", {})
    enter(connect, "s-leak", "decision", cause="request", request={"answer": secret})
    stop = api.ws("GET", "/items/s-leak", "viewer").body["stop"]
    assert stop["fired"]["cause"] == "request" and "request" not in stop["fired"], stop


@requires_postgres
def test_re_scope_of_an_undeclared_need_carries_only_the_findings_the_new_scope_keeps(
    api: Api,
) -> None:
    """A fix stopped by a need the lane file does not declare, answered re-scope (G3): the fix
    the answer starts carries the findings that fix was handed which the new scope keeps; an
    ordinary one it leaves out is not the fixer's, a security or data-loss one goes on wherever
    it is anchored (X1, audit S3)."""
    item = "rs-unknown"
    reply = api.ws("POST", "/items", "operator", admit_body(item))
    assert reply.status == 201, reply.body
    assert api.signals is not None
    api.signals.running.add(workflow_id(WS, item))
    connect = functools.partial(psycopg.connect, api.conninfo)
    handed = [
        {"key": "k1", "kind": "security", "file": "docs/leak.md", "text": "a token in docs"},
        {"key": "k2", "file": "src/app.py", "text": "inside the new scope"},
        {"key": "k3", "file": "docs/guide.md", "text": "outside the new scope"},
        {"key": "k4", "kind": "data-loss", "repository": "other/repo", "text": "drops rows"},
    ]
    enter(connect, item, "admitted")
    enter(connect, item, "fixing", detail={"finding": "k1", "findings": handed})
    asked = {"state": "planning", "cause": "outcome", "outcome": "unknown-need", "action": None,
             "detail": {"need": "secret:NOT_IN_THE_SET"}}  # fmt: skip
    enter(connect, item, "escalated", detail={"need": "a-different-answer", "question": asked})
    scope = {"repositories": ["walwarden/app"], "paths": ["src/"]}
    sent = api.ws("POST", f"/items/{item}/requests", "operator",
                  {"answer": "re-scope", "reason": "src only", "scope": scope})  # fmt: skip
    assert sent.status == 202, sent.body
    (signal,) = api.signals.sent
    assert signal[1]["request"]["carries"] == [0, 1, 3]


# sy-noncode-route, CASE 13: no build path for a non-code item.
NONCODE_SPEC = {
    "runner": "local-agent",
    "workflow": "noncode",
    "outcome": "a written answer",
    "acceptance": [{"test": "artifact:answer", "name": "the answer"}],
}


@requires_postgres
def test_a_noncode_item_at_its_drafting_limit_is_offered_no_build_fix_or_check(api: Api) -> None:
    """A non-code item at the decision after drafting's limit (cause limit) is offered no answer
    that routes to building, checking, checking-after-fix or a fix: restart, rebuild, recheck
    and direct are refused 422 as answers not offered."""
    made = api.ws(
        "POST",
        "/definitions/state-table/versions",
        "operator",
        {"follow": "noncode-stage", "project_id": "proj-a", "reason": "non-code work"},
    )
    assert made.status == 201, made.body
    reply = api.ws("POST", "/items", "operator", {**admit_body("nc-q"), "spec": NONCODE_SPEC})
    assert reply.status == 201, reply.body
    assert api.signals is not None
    api.signals.running.add(workflow_id(WS, "nc-q"))
    connect = functools.partial(psycopg.connect, api.conninfo)
    enter(connect, "nc-q", "admitted")
    asked: dict[str, Any] = {
        "state": "drafting",
        "cause": "limit",
        "outcome": None,
        "action": None,
        "detail": {},
    }
    enter(connect, "nc-q", "escalated", detail={"need": "a-different-answer", "question": asked})
    got = api.ws("GET", "/items/nc-q", "viewer").body["question"]
    assert got["cause"] == "limit"
    offered = got["answers"]
    assert offered and set(offered) <= {"continue", "withdraw", "wait"}, offered
    for answer in ("restart", "rebuild", "recheck", "direct", "relink"):
        refused = api.ws("POST", "/items/nc-q/requests", "admin",
                         {"answer": answer, "reason": "build it"})  # fmt: skip
        assert refused.status == 422, (answer, refused.body)
        assert refused.body["reason_code"] == "answer" and refused.body["answers"] == offered
    assert api.signals.sent == []
    # A build stay opened for it all the same answered unrunnable and escalated: continue and
    # relink would go back to building through the recorded question (@asked), so neither is
    # offered or taken.
    built: dict[str, Any] = {
        "state": "building",
        "cause": "outcome",
        "outcome": "unrunnable",
        "action": None,
        "detail": {"finding": "the item is non-code"},
    }
    enter(connect, "nc-q", "escalated", detail={"need": "a-different-answer", "question": built})
    again = api.ws("GET", "/items/nc-q", "viewer").body["question"]["answers"]
    assert "continue" not in again and "relink" not in again and "resume" not in again, again
    for answer in ("continue", "relink", "resume"):
        refused = api.ws("POST", "/items/nc-q/requests", "admin",
                         {"answer": answer, "reason": "go on"})  # fmt: skip
        assert refused.status == 422, (answer, refused.body)
    assert api.signals.sent == []
    # The same question on an ordinary item offers the shipped answers, restart among them.
    held(api, "plain-q", "escalated", escalated_with("limit", action="narrow-or-split"))
    plain = api.ws("GET", "/items/plain-q", "viewer").body["question"]["answers"]
    assert "restart" in plain and "direct" in plain


def test_a_build_or_fix_stay_opened_for_a_noncode_item_makes_no_job() -> None:
    """If a build or fix stay is opened for a non-code item all the same, the launch answers
    unrunnable and makes no Job (the launcher has no cluster to make one on)."""
    from sortyard.kernel import states
    from sortyard.lane.worker import Launcher, Work, WorkerConfig

    noncode_table = states.load(states.noncode_stage_text())
    launcher = Launcher(
        jobs=None,  # type: ignore[arg-type]
        lookup=lambda tenant, item: Work(LANE, "walwarden/app", NONCODE_SPEC),
        tokens=lambda repository, permissions: "token",
        config=WorkerConfig(agents={"build": ["b"], "fix": ["f"], "review": ["r"]}),
        choose=lambda tenant, mode: ("codex", "", None),
        pinned_table=lambda tenant, item: noncode_table,
    )
    for state in ("building", "fixing", "fixing-checks"):
        got = launcher.launch({"tenant": WS, "item": "nc-q", "state": state, "dispatch": 3})
        assert got is not None and got["outcome"] == "unrunnable", (state, got)
    # The marker alone does not activate the route: an item pinned to the ordinary table whose
    # spec says workflow noncode (admitted before the marker meant anything) is built as ever;
    # its launch goes on past the guard (to the Jobs port, which this launcher has none of).
    ordinary = Launcher(
        jobs=None,  # type: ignore[arg-type]
        lookup=lambda tenant, item: Work(LANE, "walwarden/app", NONCODE_SPEC),
        tokens=lambda repository, permissions: "token",
        config=WorkerConfig(agents={"build": ["b"], "fix": ["f"], "review": ["r"]}),
        choose=lambda tenant, mode: ("codex", "", None),
        pinned_table=lambda tenant, item: states.shipped(),
    )
    with pytest.raises(AttributeError):
        ordinary.launch({"tenant": WS, "item": "old", "state": "building", "dispatch": 3})
    # An ordinary item passes the non-code author at once, with no Job.
    plain = Launcher(
        jobs=None,  # type: ignore[arg-type]
        lookup=lambda tenant, item: Work(LANE, "walwarden/app", SPEC),
        tokens=lambda repository, permissions: "token",
        config=WorkerConfig(agents={"build": ["b"], "fix": ["f"], "review": ["r"]}),
        choose=lambda tenant, mode: ("codex", "", None),
    )
    passed = plain.author({"tenant": WS, "item": "x", "state": "drafting", "dispatch": 2})
    assert passed is not None and passed["outcome"] == "change"


# --- sy-flake-auto-recheck: a red check failing only on known flakes is not a person's stop ------
#
# Owner I141 (two strikes, then quarantine and a fix entry the same day; never just rerun),
# through the CI adapter (the checking stays' owner) against the strict fake GitHub, and the item
# workflow it answers. A test is a known flake where the flake-signatures definition of the item's
# scope names it with a pattern its failure output matches. CASE 1: a red check failing only on a
# registered flake is rechecked automatically and a strike is recorded. CASE 2: at the second
# strike the test is quarantined, a fix entry is filed the same day and the item goes on with no
# fix and no decision. CASE 3: a failure not in the registry is red as today: a fix, and with no
# progress, a person's decision.

FLAKY = "tests/test_widget.py::test_counts_to_ten"
FLAKY_LOG = (
    b"===================== short test summary info =====================\n"
    + f"FAILED {FLAKY} - ConnectionResetError: peer reset\n".encode()
    + b"=============== 1 failed, 12 passed in 1.00s ===============\n"
)
OWN_LOG = (
    b"===================== short test summary info =====================\n"
    + b"FAILED tests/test_widget.py::test_adds - AssertionError: 3 != 4\n"
    + b"=============== 1 failed, 12 passed in 1.00s ===============\n"
)
FLAKY_REPO = "walwarden/app"


def _signature(pattern: str = "ConnectionResetError", repository: str | None = FLAKY_REPO) -> str:
    """A flake-signatures text registering FLAKY failing with `pattern`, for `repository`."""
    return (
        f"[[signature]]\ntest = {FLAKY!r}\npattern = {pattern!r}\n"
        "evidence = 'Fails about one run in forty on the shared runner (SORTYARD-302).'\n"
        + (f"repository = {repository!r}\n" if repository is not None else "")
    )


FLAKY_SIGNATURE = _signature()
FLAKE_TODAY = datetime.date(2026, 12, 21)


def _signatures(text: str = FLAKY_SIGNATURE) -> Any:
    """Registration as the operator API checks a flake-signatures text, matched as the runtime
    matches it (`sortyard.flake_tickets.registered`: for the scope's repository only, by a
    bounded match, never on a test id alone)."""
    from sortyard import definitions, flakes

    errors, record = definitions.check(definitions.FLAKE_SIGNATURES, text)
    assert errors == [] and record is not None

    def registered(scope: Any, test: str, output: str, until: float) -> bool:
        from sortyard.kernel.flake_registry import left

        seconds = left(until)
        if not seconds:
            return False
        found = flakes.match_bounded(
            record, test, output, repository=scope.repository, seconds=seconds
        )
        return found is not None

    return registered


#: The job's steps: only the step that ran the tests failed.
TEST_STEPS = (("Set up job", "success"), ("Install", "success"), ("Test", "failure"))
#: The tests failed, and so did an independent build step of the same job.
BUILD_FAILED_TOO = (("Set up job", "success"), ("Build", "failure"), ("Test", "failure"))


def _red_check(w: Any, head: str, log: bytes, name: str = "test", steps: Any = TEST_STEPS) -> None:
    w.fake.check(
        w.repo, head, name, "failure", output={"title": "T", "summary": "S"}, log=log,
        steps=steps,
    )  # fmt: skip


@contextlib.contextmanager
def _flaky_pull(
    log: bytes = FLAKY_LOG, registry: Any = None, required: tuple[str, ...] = ("test",)
) -> Iterator[tuple[Any, Any, Any, str, Any]]:
    """A pull request whose base requires `required`, `test` red on its head with `log`; the CI
    adapter keeps a flake registry (`registry`, else one in memory) where FLAKY is registered by
    its signature, with no strike."""
    from sortyard.kernel.flake_registry import MemoryFlakeRegistry
    from sortyard.lane.github import CiAdapter, MemoryReruns
    from tests.test_ci_cancelled_rerun import Saved
    from tests.test_red_carries_failure import world as github_world

    with github_world() as w:
        w.fake.granted["walwarden"]["actions"] = "write"
        w.fake.protect(w.repo, "main", list(required))
        head = w.open().head
        _red_check(w, head, log)
        if registry is None:
            registry = MemoryFlakeRegistry(registered=_signatures(), today=lambda: FLAKE_TODAY)
        saved = Saved()
        ci = CiAdapter(
            w.port, _any_tenant(w), lambda: False, count=saved.count, reruns=MemoryReruns(),
            flakes=registry,
        )  # fmt: skip
        yield w, ci, saved, head, registry


def _any_tenant(w: Any) -> Any:
    """The world's one pull request (ITEM-1's), for an item of any workspace."""
    import dataclasses

    from tests.test_lane_github import TENANT

    def target(tenant: str, item: str) -> Any:
        found = w.target_of(TENANT, "ITEM-1")
        return dataclasses.replace(found, branch=found.branch_of("ITEM-1"))

    return target


def _look(ci: Any, saved: Any, tenant: str | None = None) -> Any:
    from tests.test_ci_cancelled_rerun import TABLE, look

    if tenant is None:
        return look(ci, saved)
    stay = {"outcomes": sorted(TABLE.states["checking"].next)}
    call = {"tenant": tenant, "item": "ITEM-1", "state": "checking", "dispatch": 4}
    return ci.observe({**call, "cause": "outcome", "detail": saved.read({**call, "detail": stay})})


def _state(registry: Any, ci: Any, w: Any) -> Any:
    from tests.test_lane_github import TENANT

    scope = registry.scope(TENANT, "ITEM-1", w.target_of(TENANT, "ITEM-1").repository)
    return registry.state(scope, FLAKY)


def test_flake_case_1_a_red_check_failing_only_on_a_registered_flake_is_rechecked() -> None:
    from sortyard.lane.github import FLAKE_ASKED, FLAKES

    with _flaky_pull() as (w, ci, saved, _, registry):
        seen = _look(ci, saved)
        assert seen.outcome is None  # not red: no fix and no person
        assert seen.detail["waiting"] == FLAKE_ASKED
        assert len(w.repo.reruns) == 1  # rechecked automatically, once
        assert seen.detail[FLAKES] == {FLAKY: 1}
        flake = _state(registry, ci, w)
        assert flake.strikes == 1 and not flake.quarantined
        assert registry.fixes == []
        # The same red run looked at again is not a second strike, nor a second recheck.
        _look(ci, saved)
        assert _state(registry, ci, w).strikes == 1 and len(w.repo.reruns) == 1


def test_flake_case_2_the_second_strike_quarantines_files_a_fix_and_the_item_goes_on() -> None:
    from sortyard.lane.github import QUARANTINED
    from tests.test_ci_cancelled_rerun import TEN, OnGitHub
    from tests.test_item_workflow import kernel

    table = shipped()
    with _flaky_pull() as (w, ci, saved, head, registry):
        fails_again = functools.partial(_red_check, w, head, FLAKY_LOG)  # the recheck, red
        fakes = OnGitHub(ci=ci, saved=saved, before=[lambda: None, fails_again])

        async def scenario() -> None:
            async with kernel(fakes, table) as k:
                identifier = await k.start(table=table)
                await k.idle_in(identifier, "checking")
                await k.clock.advance(TEN)  # the next look: the recheck failed on the flake
                await until(
                    lambda: asyncio.sleep(0, fakes.states()),
                    lambda states: "reviewing" in states,
                    "reviewing",
                )

        asyncio.run(scenario())
        states = fakes.states()
        assert states[states.index("checking") + 1] == "reviewing"  # the item continues
        assert "decision" not in states and not fakes.calls_for("fixing-checks")
        assert fakes.looks[-1].outcome == "green"
        assert fakes.looks[-1].detail[QUARANTINED] == [FLAKY]
        assert fakes.looks[-1].detail["checks"] == ["test"]
        assert len(w.repo.reruns) == 1  # rechecked once, never just rerun again
        flake = _state(registry, ci, w)
        assert flake.strikes == 2 and flake.quarantined
        (fix,) = registry.fixes
        assert fix["test"] == FLAKY and fix["filed"] == FLAKE_TODAY.isoformat()
        assert fix["strikes"] == 2 and len(fix["runs"]) == 2


def test_flake_case_2_a_quarantine_waits_on_a_required_check_that_has_not_reported() -> None:
    from sortyard.lane.github import FLAKE_QUARANTINED

    with _flaky_pull(required=("test", "lint")) as (w, ci, saved, head, registry):
        _look(ci, saved)
        _red_check(w, head, FLAKY_LOG)  # the recheck, red again: quarantined
        seen = _look(ci, saved)
        assert _state(registry, ci, w).quarantined
        # `lint` has not reported: not green, whatever the quarantine.
        assert seen.outcome is None and seen.detail["waiting"].startswith(FLAKE_QUARANTINED)


def test_flake_case_3_an_unregistered_failure_is_red_as_today_and_nothing_is_rechecked() -> None:
    with _flaky_pull(OWN_LOG) as (w, ci, saved, _, registry):
        seen = _look(ci, saved)
        # Red as today (a fix, and with no progress a person's decision), and nothing re-run.
        assert seen.outcome == "red" and seen.detail["failed"] == ["test"]
        assert w.repo.reruns == [] and _state(registry, ci, w) is None
    # A registered flake beside a failure of the change's own is red as well.
    with _flaky_pull(FLAKY_LOG + OWN_LOG) as (w, ci, saved, _, registry):
        seen = _look(ci, saved)
        assert seen.outcome == "red" and w.repo.reruns == []
        assert _state(registry, ci, w) is None
    # The registered test failing otherwise than its signature says is not the flake.
    other = FLAKY_LOG.replace(b"ConnectionResetError: peer reset", b"AssertionError: 9 != 10")
    with _flaky_pull(other) as (w, ci, saved, _, registry):
        assert _look(ci, saved).outcome == "red" and w.repo.reruns == []


@pytest.mark.parametrize(
    "text",
    [_signature(repository="walwarden/other"), _signature(repository=None)],
    ids=["another-repository", "no-repository"],
)
def test_flake_case_3_a_signature_of_another_repository_registers_nothing(text: str) -> None:
    """A signature registers its test only for the repository it names: in a project of more
    than one repository, another repository's (or no repository's) signature of the same test
    id and output is not this repository's flake, and its failure is red as today."""
    from sortyard.kernel.flake_registry import MemoryFlakeRegistry

    registry = MemoryFlakeRegistry(registered=_signatures(text), today=lambda: FLAKE_TODAY)
    with _flaky_pull(registry=registry) as (w, ci, saved, _, registry):
        assert _look(ci, saved).outcome == "red" and w.repo.reruns == []
        assert _state(registry, ci, w) is None


def test_flake_case_3_a_costly_signature_pattern_is_bounded_and_red_as_today() -> None:
    """An operator's pattern that backtracks without end on the failure's output is cut off at
    its bound (`sortyard.kernel.flake_registry.MATCH_SECONDS`): the look comes back, the failure
    is red as today and nothing is re-run."""
    import time

    from sortyard.kernel import flake_registry as flakes
    from sortyard.kernel.flake_registry import MemoryFlakeRegistry

    costly = _signature(pattern="(a+)+$")
    log = FLAKY_LOG.replace(b"ConnectionResetError: peer reset", b"a" * 64 + b"!")
    registry = MemoryFlakeRegistry(registered=_signatures(costly), today=lambda: FLAKE_TODAY)
    with _flaky_pull(log, registry=registry) as (w, ci, saved, _, registry):
        started = time.monotonic()
        assert _look(ci, saved).outcome == "red" and w.repo.reruns == []
        assert time.monotonic() - started < flakes.MATCH_SECONDS + 20
        assert _state(registry, ci, w) is None


def test_flake_case_3_a_failed_build_step_beside_the_flake_is_red_as_today() -> None:
    """A registered flake's summary does not explain another failed step of the same job."""
    with _flaky_pull() as (w, ci, saved, head, registry):
        _red_check(w, head, FLAKY_LOG, steps=BUILD_FAILED_TOO)
        assert _look(ci, saved).outcome == "red" and w.repo.reruns == []
        assert _state(registry, ci, w) is None


def test_flake_state_is_the_scopes_own_never_another_workspaces() -> None:
    """The same test id registered in two workspaces: one workspace's strikes are never the
    other's, so a run in one cannot spend the other's strikes and have its failure waived."""
    from sortyard.kernel.flake_registry import FlakeScope, MemoryFlakeRegistry

    mine = FlakeScope("ws-mine", "proj", "walwarden/app", "ITEM-1")
    theirs = FlakeScope("ws-theirs", "proj", "walwarden/app", "ITEM-1")
    registry = MemoryFlakeRegistry(registered=lambda scope, test, out, until: True)
    registry.strike(theirs, FLAKY, 11, "h1")
    assert registry.strike(theirs, FLAKY, 12, "h2").quarantined
    assert registry.state(mine, FLAKY) is None
    assert not registry.strike(mine, FLAKY, 13, "h3").quarantined  # its own first strike


@requires_postgres
def test_flake_registration_through_the_api_strikes_quarantine_and_files_a_ticket() -> None:
    """Through the operator API (a flake-signatures definition adopted for the project) and the
    registry the runtime builds (migration 0056): the same two strikes, kept once per check run
    across adapters (a restart), the quarantine and a fix ticket filed in the project's backlog
    the same day, once. A workspace that registered nothing keeps the failure red."""
    from sortyard import flake_tickets
    from sortyard.api import handlers
    from sortyard.kernel.store import StoredFlakes
    from sortyard.lane.github import CiAdapter, MemoryReruns
    from tests.api_harness import WS, FakeStarts, running_api
    from tests.test_definitions_follow_default import admit
    from tests.worker_harness import LANE

    for api in running_api(kernel=handlers.Kernel({LANE.name: LANE}, FakeStarts())):
        asked = {"text": FLAKY_SIGNATURE, "project_id": "proj-a"}
        adopted = api.ws("POST", "/definitions/flake-signatures/versions", "operator", asked)
        assert adopted.status == 201, adopted.body
        admit(api, "ITEM-1", "proj-a")
        # A writer of another project occupies the ticket's preferred id: never taken for it.
        from sortyard.kernel.flake_registry import FlakeScope

        taken = flake_tickets.entry_id(FlakeScope(WS, "proj-a", FLAKY_REPO), FLAKY)
        squat = {
            "id": taken, "project_id": "proj-b", "title": "Not a flake fix", "lane": LANE.name,
            "spec": SPEC,
        }  # fmt: skip
        occupied = api.ws("POST", "/backlog", "operator", squat)
        assert occupied.status == 201, occupied.body

        def stored(conninfo: str = api.conninfo) -> StoredFlakes:
            connect = functools.partial(psycopg.connect, conninfo, autocommit=True)
            return StoredFlakes(connect, flake_tickets.registered(connect), flake_tickets.file_fix)

        with _flaky_pull(registry=stored()) as (w, ci, saved, head, _):
            assert _look(ci, saved, WS).outcome is None  # the first strike: rechecked
            assert len(w.repo.reruns) == 1
            _red_check(w, head, FLAKY_LOG)  # the recheck fails on the flake again
            again = CiAdapter(  # after a restart: the strikes are the database's
                w.port, _any_tenant(w), lambda: False, count=saved.count, reruns=MemoryReruns(),
                flakes=stored(),
            )  # fmt: skip
            assert _look(again, saved, WS).outcome == "green"
            assert _look(again, saved, WS).outcome == "green"  # read again: no third strike
            fixes = stored().fixes(WS)
            assert len(fixes) == 1
            (fix,) = fixes
            assert fix["test"] == FLAKY and fix["strikes"] == 2 and len(fix["runs"]) == 2
            assert fix["filed"] == datetime.datetime.now(datetime.UTC).date().isoformat()
            # The ticket: an open entry of the project's backlog, served by the backlog API.
            ticket = api.ws("GET", f"/backlog/{fix['backlog_id']}", "viewer")
            assert ticket.status == 200, ticket.body
            assert ticket.body["project_id"] == "proj-a" and ticket.body["state"] == "open"
            assert FLAKY in ticket.body["title"] and fix["backlog_id"] != taken
            assert ticket.body["repository"] == FLAKY_REPO
            with api.db() as conn:
                counted = conn.execute(
                    "SELECT count(*) FROM sortyard.backlog_entry WHERE source LIKE 'flake:%'"
                ).fetchone()
            assert counted is not None and counted[0] == 1
        # The same test in an item of a project with no signature: red, nothing re-run.
        admit(api, "ITEM-2", "proj-b")
        with _flaky_pull(registry=stored()) as (w, ci, saved, _, _):
            stay = {"outcomes": ["green", "red"]}
            call = {"tenant": WS, "item": "ITEM-2", "state": "checking", "dispatch": 4}
            seen = ci.observe({**call, "cause": "outcome", "detail": {**stay}})
            assert seen.outcome == "red" and w.repo.reruns == []
        # The same test in a project whose signature names another of its repositories: red.
        other = {"text": _signature(repository="walwarden/other"), "project_id": "proj-b"}
        adopted = api.ws("POST", "/definitions/flake-signatures/versions", "operator", other)
        assert adopted.status == 201, adopted.body
        admit(api, "ITEM-3", "proj-b")
        with _flaky_pull(registry=stored()) as (w, ci, saved, _, _):
            call = {"tenant": WS, "item": "ITEM-3", "state": "checking", "dispatch": 4}
            seen = ci.observe({**call, "cause": "outcome", "detail": {**stay}})
            assert seen.outcome == "red" and w.repo.reruns == []


def _failed_log(*tests: str) -> bytes:
    """A pytest summary in which each of `tests` failed with ConnectionResetError."""
    lines = b"".join(f"FAILED {t} - ConnectionResetError: peer reset\n".encode() for t in tests)
    return (
        b"===================== short test summary info =====================\n"
        + lines
        + f"=============== {len(tests)} failed, 12 passed in 1.00s ===============\n".encode()
    )


def test_flake_matching_shares_one_deadline_per_observation_and_the_rest_are_red(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """flake-signature-unbounded-regex: one observation's matches, across every check and test,
    share one deadline (`flake_registry.MATCH_SECONDS` in all), never a fresh bound per test.
    Once it passes, the tests not yet matched count as red, not flaky: the look is red and
    nothing is struck or re-run. Matches done well within it are still a flake's recheck."""
    import time

    from sortyard.kernel import flake_registry
    from sortyard.kernel.flake_registry import MemoryFlakeRegistry

    first = [f"tests/test_widget.py::test_flaky_{n}" for n in range(3)]
    second = [f"tests/test_gadget.py::test_flaky_{n}" for n in range(3)]
    deadlines: list[float] = []

    def slow(scope: Any, test: str, output: str, until: float) -> bool:
        deadlines.append(until)
        time.sleep(0.3)  # each match costs time; every one of them matches
        return "ConnectionResetError" in output

    monkeypatch.setattr(flake_registry, "MATCH_SECONDS", 1.0)
    registry = MemoryFlakeRegistry(registered=slow, today=lambda: FLAKE_TODAY)
    with _flaky_pull(_failed_log(*first), registry, ("test", "test2")) as (w, ci, saved, head, _):
        _red_check(w, head, _failed_log(*second), name="test2")
        started = time.monotonic()
        seen = _look(ci, saved)
        assert time.monotonic() - started < 1.0 + 0.3 + 2  # one deadline, not one per test
        assert seen.outcome == "red" and w.repo.reruns == []
        assert len(deadlines) < len(first) + len(second)  # the rest were never matched
        assert len(set(deadlines)) == 1  # one shared deadline for the whole observation
        from tests.test_lane_github import TENANT

        scope = registry.scope(TENANT, "ITEM-1", w.target_of(TENANT, "ITEM-1").repository)
        assert scope is not None
        assert all(registry.state(scope, t) is None for t in first + second)
    # Within the deadline, the same failures are flakes: rechecked, one strike each.
    monkeypatch.setattr(flake_registry, "MATCH_SECONDS", 30.0)
    deadlines.clear()
    registry = MemoryFlakeRegistry(registered=slow, today=lambda: FLAKE_TODAY)
    with _flaky_pull(_failed_log(*first), registry, ("test", "test2")) as (w, ci, saved, head, _):
        _red_check(w, head, _failed_log(*second), name="test2")
        seen = _look(ci, saved)
        assert seen.outcome is None and len(w.repo.reruns) == 2
        assert len(deadlines) == len(first) + len(second) and len(set(deadlines)) == 1


@requires_postgres
def test_a_flake_ticket_is_found_by_its_id_of_immutable_facts_and_its_id_is_reserved() -> None:
    """flake-ticket-id-scope: a fix ticket's id is a hash of the filer, the scope and the test,
    and it is found again by that id alone. An entry edited to name another test never stands
    for that test: the other test's quarantine files its own ticket. A retried filing of the
    same test finds its own ticket, whatever its fields now say.
    flake-ticket-id-unreserved-after-filing: admitItem, in any project, never takes a filed
    flake ticket's id (as it never takes a filed review finding's)."""
    from sortyard import flake_tickets
    from sortyard.kernel.flake_registry import FlakeScope, fix_entry
    from tests.test_definitions_follow_default import admit

    other = "tests/test_widget.py::test_adds"
    for api in running_api(kernel=handlers.Kernel({LANE.name: LANE}, FakeStarts())):
        admit(api, "ITEM-1", "proj-a")
        scope = FlakeScope(WS, "proj-a", FLAKY_REPO, "ITEM-1")

        def file(test: str, api: Api = api, scope: FlakeScope = scope) -> str | None:
            entry = fix_entry(scope, test, 2, [], FLAKE_TODAY)
            with api.db() as conn, conn.transaction():
                return flake_tickets.file_fix(conn, scope, entry)

        mine = file(FLAKY)
        assert mine == flake_tickets.entry_id(scope, FLAKY)
        # The ids differ by every immutable fact: the test, the project and the repository.
        assert flake_tickets.entry_id(scope, other) != mine
        assert flake_tickets.entry_id(FlakeScope(WS, "proj-b", FLAKY_REPO), FLAKY) != mine
        assert flake_tickets.entry_id(FlakeScope(WS, "proj-a", "walwarden/x"), FLAKY) != mine
        # Its editable fields retargeted at another test of the same scope.
        retarget = {
            "title": f"Fix the flaky test {other}",
            "spec": {**SPEC, "flake": {"test": other, "project": "proj-a",
                                       "repository": FLAKY_REPO}},
        }  # fmt: skip
        edited = api.ws("PATCH", f"/backlog/{mine}", "operator", retarget)
        assert edited.status == 200, edited.body
        theirs = file(other)  # the other test's quarantine: its own ticket
        assert theirs == flake_tickets.entry_id(scope, other) and theirs != mine
        assert api.ws("GET", f"/backlog/{theirs}", "viewer").status == 200
        assert file(FLAKY) == mine  # filed again: its own, by its id
        with api.db() as conn:
            counted = conn.execute(
                "SELECT count(*) FROM sortyard.backlog_entry WHERE source LIKE 'flake:%'"
            ).fetchone()
        assert counted is not None and counted[0] == 2
        # No item is admitted under a filed flake ticket's id, in another project or its own.
        for project in ("proj-b", "proj-a"):
            asked = {
                "id": mine, "project_id": project, "title": "squat", "lane": LANE.name,
                "repository": FLAKY_REPO, "spec": SPEC,
            }  # fmt: skip
            refused = api.ws("POST", "/items", "operator", asked)
            assert refused.status == 422, refused.body


@requires_postgres
def test_a_flake_ticket_never_takes_an_id_a_committed_admission_pin_holds() -> None:
    """flake-ticket-pending-admission: an admission whose start answer was lost leaves its pin
    committed with no item row. Under the id's claim the filer reads pins as taken (as it reads
    items, entries and reservations: `admission.id_taken`), so the ticket gets the next derived
    id, the pinned id stays the admission's, and a retried filing finds the same ticket. The
    findings filer reads the same rule."""
    from psycopg.types.json import Jsonb

    from sortyard import flake_tickets
    from sortyard.kernel.flake_registry import FlakeScope, fix_entry
    from sortyard.services.findings_filed import FindingFiler
    from tests.test_definitions_follow_default import admit

    for api in running_api(kernel=handlers.Kernel({LANE.name: LANE}, FakeStarts())):
        admit(api, "ITEM-1", "proj-a")
        scope = FlakeScope(WS, "proj-a", FLAKY_REPO, "ITEM-1")
        pinned = flake_tickets.entry_id(scope, FLAKY)
        with api.db() as conn:
            conn.execute(
                "INSERT INTO sortyard.item_pin (workspace_id, item_id, definitions,"
                " table_record, merged_states, decision_policy) VALUES (%s, %s, %s, %s, %s, %s)",
                (WS, pinned, Jsonb({}), Jsonb({}), ["merged"], Jsonb({})),
            )
            assert (
                conn.execute(
                    "SELECT 1 FROM sortyard.item WHERE workspace_id = %s AND id = %s", (WS, pinned)
                ).fetchone()
                is None
            )  # a pin with no item row

        def file(api: Api = api, scope: FlakeScope = scope) -> str | None:
            entry = fix_entry(scope, FLAKY, 2, [], FLAKE_TODAY)
            with api.db() as conn, conn.transaction():
                return flake_tickets.file_fix(conn, scope, entry)

        ticket = file()
        assert ticket == f"{pinned}-2"  # the next derived id, never the pinned one
        assert api.ws("GET", f"/backlog/{ticket}", "viewer").status == 200
        assert api.ws("GET", f"/backlog/{pinned}", "viewer").status == 404
        assert file() == ticket  # filed again: the same ticket, no second one
        with api.db() as conn:
            counted = conn.execute(
                "SELECT count(*) FROM sortyard.backlog_entry WHERE source LIKE 'flake:%'"
            ).fetchone()
            assert counted is not None and counted[0] == 1
            assert FindingFiler._taken(conn, WS, pinned)  # the findings filer's rule too


@requires_postgres
@pytest.mark.parametrize("late", ["after", "cancelled"])
def test_a_flake_state_read_done_after_the_deadline_records_nothing(
    monkeypatch: pytest.MonkeyPatch, late: str
) -> None:
    """flake-signature-unbounded-regex: every registry read runs within the time left before
    the observation's shared match deadline (statement_timeout) and is checked against it again
    once done. A state read that finishes after the deadline (`after`), or one the database
    cancels at it (`cancelled`), is discarded: no strike, no recheck, no quarantine, and the
    test counts red."""
    import time

    from sortyard import flake_tickets
    from sortyard.kernel import flake_registry
    from sortyard.kernel import store as kstore
    from sortyard.kernel.store import StoredFlakes
    from tests.test_definitions_follow_default import admit

    for api in running_api(kernel=handlers.Kernel({LANE.name: LANE}, FakeStarts())):
        asked = {"text": FLAKY_SIGNATURE, "project_id": "proj-a"}
        adopted = api.ws("POST", "/definitions/flake-signatures/versions", "operator", asked)
        assert adopted.status == 201, adopted.body
        admit(api, "ITEM-1", "proj-a")
        connect = functools.partial(psycopg.connect, api.conninfo, autocommit=True)
        real = kstore._flake_state

        def slow(conn: Any, scope: Any, test: str, real: Any = real) -> Any:
            if late == "cancelled":
                conn.execute("SELECT pg_sleep(30)")  # cut off by statement_timeout
            else:
                time.sleep(1.2)  # a read that returns, but after the deadline
            return real(conn, scope, test)

        monkeypatch.setattr(flake_registry, "MATCH_SECONDS", 1.0)
        monkeypatch.setattr(kstore, "_flake_state", slow)
        registry = StoredFlakes(connect, flake_tickets.registered(connect), flake_tickets.file_fix)
        with _flaky_pull(registry=registry) as (w, ci, _, _, _):
            started = time.monotonic()
            stay = {"outcomes": ["green", "red"]}
            call = {"tenant": WS, "item": "ITEM-1", "state": "checking", "dispatch": 4}
            seen = ci.observe({**call, "cause": "outcome", "detail": {**stay}})
            assert time.monotonic() - started < 10
            assert seen.outcome == "red" and w.repo.reruns == []  # counted red, not re-run
        monkeypatch.setattr(kstore, "_flake_state", real)
        with api.db() as conn:
            for table in ("flake", "flake_strike", "flake_fix"):
                counted = conn.execute(f"SELECT count(*) FROM sortyard.{table}").fetchone()
                assert counted == (0,), table  # no strike, no quarantine, no fix entry
        # The same failure read in time is a flake: rechecked, one strike.
        monkeypatch.setattr(flake_registry, "MATCH_SECONDS", 30.0)
        with _flaky_pull(registry=registry) as (w, ci, _, _, _):
            seen = ci.observe({**call, "cause": "outcome", "detail": {**stay}})
            assert seen.outcome is None and len(w.repo.reruns) == 1
