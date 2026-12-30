"""Acceptance (sy-decision-answers; plan item D3, P5 of SY-DEC-040's I117 amendment): the answers
a person can give a decision are the set continue, choose, direct, waive, defer,
accept-out-of-scope, change-spec, re-scope, relink, restart, withdraw and wait.

- Each question offers only the answers that fit its cause (the shipped table's `answers` on its
  decision state), and requestItemChange refuses any other with 422.
- Who may give which is the decision policy's, by role: under the shipped default policy an
  operator's answer that would close a security or data-loss finding (waive, defer,
  accept-out-of-scope; audit of 2026-12-07, S4) is refused (403) naming the role it takes, admin.
  A workspace's adopted policy may grant those answers to an operator (I156), and an item keeps
  the policy it pinned at admission (sy-grave-close-role-in-policy).
- defer of an unresolved finding (a one-pass fix round) closes it, admits a linked follow-up item
  carrying it, and the item goes on to its checks and merges.
- change-spec on an item with a branch writes a new input version and sends the item to fixing
  on that branch; restart is the only answer that discards the branch.

The item workflow, the engine (its test server), the ledger, the database and the API service are
real; only the owners are scripted, with replies in the shapes the worker gives them.
"""

from __future__ import annotations

import asyncio
import functools
import json
import pathlib
from collections.abc import Callable, Iterator, Mapping
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from sortyard.api import handlers
from sortyard.engine import Registry
from sortyard.engine.testing import time_skipping_engine
from sortyard.kernel import policy as policies
from sortyard.kernel.item import APPROVED, GRANTED_HELD, register, start_item, workflow_id
from sortyard.kernel.ledger import Ledger
from sortyard.kernel.states import ASKED, FIX, ORIGIN, load, shipped, shipped_text
from tests.api_harness import WS, Api, FakeSignals, FakeStarts, running_api
from tests.kernel_db import SPEC, enter
from tests.kernel_harness import Owners, until
from tests.pg import requires_postgres
from tests.runtime_harness import Service, drive, world
from tests.worker_harness import LANE

pytestmark = pytest.mark.usefixtures("held_table")  # the table items under way keep (SY-DEC-049)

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


def green(head: str) -> dict[str, Any]:
    return {"outcome": "green", "detail": {"head": head}}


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


class MergeGate:
    """The scripted owners, with a merge owner that merges as the merge adapter does
    (sortyard.lane.github, R9): a stay that names its approved head (`approved_head`, a level 9
    table's) is merged only when that is the live head, the last one a build or fix reported,
    and its checks reported it green. Any other goes back to a review of the live head
    (`unreviewed`), whatever the script says, so a test using it merges no head nobody
    authorized."""

    def __init__(self, owners: Owners) -> None:
        self.owners = owners
        self.live: str | None = None
        self.green: set[str] = set()

    def owner(self, call: Mapping[str, Any]) -> Any:
        reply = self.owners.owner(call)
        state, stay = call["state"], call.get("detail") or {}
        got = (reply or {}).get("detail") or {}
        if state in ("building", "fixing") and isinstance(got.get("head"), str):
            self.live = got["head"]
        if state.startswith("checking") and (reply or {}).get("outcome") == "green":
            head = got.get("head", stay.get("head"))
            if isinstance(head, str):
                self.green.add(head)
        if state != "merging" or (reply or {}).get("outcome") != "merged":
            return reply
        if APPROVED not in stay or self.live is None:
            return reply  # a stay before the gate, or a script that names no head: as scripted
        approved = stay[APPROVED]
        if approved == self.live and approved in self.green:
            return reply
        return {"outcome": "unreviewed", "detail": {"head": self.live}}


def answered(
    item: str,
    script: dict[str, list[Any]],
    ask: Callable[[Api], Any],
    until_state: str,
    before: Callable[[Api], Any] | None = None,
    gate: bool = False,
) -> dict[str, Any]:
    """Admit `item` through the API (after `before`, given the API, runs), run it on the
    owners' `script` until it is escalated, send what `ask` sends, and run it until it is in
    `until_state`. With `gate`, the merge owner merges as the merge adapter does (MergeGate).
    What was answered, and the path."""
    owners = Owners(script={f"{item}/{state}": list(r) for state, r in script.items()})
    owner = MergeGate(owners).owner if gate else owners.owner

    async def scenario() -> dict[str, Any]:
        async with time_skipping_engine() as skipping:
            running = Running(asyncio.get_running_loop(), skipping.engine)
            kernel = handlers.Kernel({LANE.name: LANE}, running.start, connect=running.connect)
            serving = running_api(signal_item=running.signal, kernel=kernel)
            api = await asyncio.to_thread(next, serving)
            running.conninfo = api.conninfo
            registry = Registry()
            by_owner = {s.owner: owner for s in shipped().states.values() if s.owner}
            record = Ledger(functools.partial(psycopg.connect, api.conninfo)).record
            register(registry, owners=by_owner, decide=running.decide, record=record)
            worker = asyncio.create_task(skipping.engine.run_worker(registry))
            try:
                if before is not None:
                    await asyncio.to_thread(before, api)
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

    # A person answers what they read. Somebody else's answer came first, and the item is in work,
    # which takes a restart too: the stale one is refused, and nothing is written or sent.
    viewed = api.ws("GET", "/items/bind-a", "viewer").body["entered_at"]
    connect = functools.partial(psycopg.connect, api.conninfo)
    enter(connect, "bind-a", "building")
    for late in ({"answer": "withdraw"}, {"answer": "change-spec", "outcome": "late"}):
        body = {**late, "reason": "x", "stay_entered_at": viewed}
        stale = api.ws("POST", "/items/bind-a/requests", "operator", body)
        assert stale.status == 409 and stale.body["reason_code"] == "moved", stale.body
    assert len(api.signals.sent) == 1
    now = api.ws("GET", "/items/bind-a", "viewer").body
    assert now["input_version"] == 1
    body = {"answer": "wait", "reason": "x", "stay_entered_at": now["entered_at"]}
    assert api.ws("POST", "/items/bind-a/requests", "operator", body).status == 202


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

    # A new outcome alone leaves the rest of the stored spec as it is: what a reader is served
    # masked, and the design a workflow wrote. A mask is never written over what it hides.
    secret = "password=hunter2hunter2"
    stored = {
        **NEW_SPEC,
        "decided": secret,
        "outcome": f"Use\n***\n{secret}",
        "design": {"rule": "r"},
    }
    with psycopg.connect(api.conninfo) as conn:
        conn.execute(
            "INSERT INTO sortyard.item_input (workspace_id, item_id, version, spec, blocked_by,"
            " amended_by, reason) VALUES (%s, 'in-a', 2, %s, '{}', '{}', 'x')",
            (WS, Jsonb(stored)),
        )
    served = api.ws("GET", "/items/in-a", "viewer").body["spec"]
    assert "hunter2" not in str(served)
    change = {"answer": "change-spec", "reason": "x"}
    # Asterisks of the person's own beside it, kept or taken out, do not hide the mask that is left.
    for edited in (served["outcome"] + "!", served["outcome"].replace("\n***", "", 1)):
        masked = api.ws("POST", path, "operator", {**change, "outcome": edited})
        assert masked.status == 422 and masked.body["reason_code"] == "masked", masked.body
    whole = {k: v for k, v in served.items() if k != "design"}
    masked = api.ws("POST", path, "operator", {**change, "spec": whole})
    assert masked.status == 422 and masked.body["reason_code"] == "masked", masked.body
    ok = api.ws("POST", path, "operator", {**change, "outcome": "Use the vault"})
    assert ok.status == 202, ok.body
    with psycopg.connect(api.conninfo) as conn:
        row = conn.execute(
            "SELECT spec FROM sortyard.item_input WHERE item_id = 'in-a' ORDER BY version DESC"
        ).fetchone()
    assert row is not None and row[0] == {**stored, "outcome": "Use the vault"}


def looser_policy() -> str:
    """The shipped policy with closing answers on grave kinds granted to an operator too."""
    text = policies.shipped_text()
    for answer in policies.CLOSING:
        rule = f'request = "{answer}"\nrole = "operator"\nvia = "answers"\nkind = "other"\n'
        assert rule in text
        text = text.replace(rule, rule.replace('kind = "other"\n', ""))
    assert policies.grants(policies.load(text), question("security"), "waive", "operator")
    return text


def adopt(text: str) -> Callable[[Api], Any]:
    """Adopt `text` as the workspace's decision policy through the API."""

    def adopting(api: Api) -> Any:
        body = {"text": text, "reason": "safeguards are our policy (I156)"}
        reply = api.ws("POST", "/definitions/decision-policy/versions", "admin", body)
        assert reply.status == 201, reply.body
        return reply

    return adopting


@requires_postgres
@pytest.mark.parametrize("closing", ["waive", "defer", "accept-out-of-scope"])
def test_case1_default_policy_refuses_an_operators_closing_of_a_data_loss_finding(
    closing: str,
) -> None:
    """CASE 1: under the shipped default policy an operator's closing answer on a data-loss
    finding is refused 403 decision_policy, naming admin; an admin's is accepted."""
    grave = {**ESCALATES, "reviewing": [review(A, found("drop", "data-loss"), found("naming"))]}
    item = f"dl-{closing}"
    ran = answered(item, grave, send(item, closing), "escalated")
    reply = ran["reply"]
    assert reply.status == 403, reply.body
    assert reply.body["reason_code"] == "decision_policy"
    assert "data-loss" in reply.body["detail"] and reply.body["roles"] == ["admin"]
    assert ran["path"][-1] == "escalated"
    item = f"dl-admin-{closing}"
    ran = answered(item, grave, send(item, closing, "admin"), "merged")
    assert ran["reply"].status == 202, ran["reply"].body


@requires_postgres
def test_case2_an_adopted_policy_may_grant_an_operator_the_waiver_of_a_grave_finding() -> None:
    """CASE 2 (I156): a workspace that adopts a policy granting closing answers on grave kinds
    to an operator has an operator's waiver of a security finding accepted on an item admitted
    under it. No code path refuses on finding kind outside the policy."""
    item = "loose-waive"
    ran = answered(item, ESCALATES, send(item, "waive"), "merged", before=adopt(looser_policy()))
    assert ran["reply"].status == 202, ran["reply"].body
    path = ran["path"]
    assert path[path.index("escalated") + 1 :][:3] == ["decision", "admitted", "checking-after-fix"]


@requires_postgres
def test_case3_an_item_admitted_under_the_default_keeps_it_when_a_looser_one_is_adopted() -> None:
    """CASE 3: pinning. An item admitted under the default policy, before a looser one is
    adopted, keeps the default: an operator's waiver of its security finding is refused."""
    item = "pinned-default"
    loosen = adopt(looser_policy())

    def ask(api: Api) -> Any:
        loosen(api)
        return send(item, "waive")(api)

    ran = answered(item, ESCALATES, ask, "escalated")
    reply = ran["reply"]
    assert reply.status == 403, reply.body
    assert reply.body["reason_code"] == "decision_policy"
    assert reply.body["roles"] == ["admin"] and "security" in reply.body["detail"]
    assert ran["path"][-1] == "escalated"


@requires_postgres
def test_an_item_pinned_to_a_policy_letting_an_operator_defer_a_grave_finding_is_granted_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """I156: the policy an item pinned at admission (here the deployment's, one that lets an
    operator defer a grave finding) decides; nothing outside it refuses on finding kind."""
    earlier = tmp_path / "decision_policy.toml"
    earlier.write_text(looser_policy())
    monkeypatch.setenv("SORTYARD_DECISION_POLICY", str(earlier))
    ran = answered("pinned-before", ESCALATES, send("pinned-before", "defer"), "merged")
    assert ran["reply"].status == 202, ran["reply"].body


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


# ---------------------------------------------------------------------------------------------
# sy-flake-two-strikes-v2 (lead, 2026-12-21; owner I141): a red check failing only on registered
# flaky tests is re-run once automatically, with a strike; at the second strike the test is
# quarantined and exactly one fix ticket is filed (an ordinary backlog entry with an ordinary
# generated id) and linked on the registry row, and the item goes on. Any unregistered failure
# is red as today, which stops for a person as no-progress. Through the checking owner (the CI
# adapter, as the lane runtime builds it, on the stored re-run ledger and flake registry)
# against the strict fake GitHub, on a migrated database; the ticket is read through the API.

FLAKE = "tests/test_widget.py::test_counts_to_ten"
FLAKE_LOG = (
    b"===================== short test summary info =====================\n"
    + f"FAILED {FLAKE} - AssertionError: 9 != 10\n".encode()
    + b"=============== 1 failed, 12 passed in 1.00s ===============\n"
)
OWN_LOG = (
    b"===================== short test summary info =====================\n"
    + f"FAILED {FLAKE} - AssertionError: 9 != 10\n".encode()
    + b"FAILED tests/test_widget.py::test_own - AssertionError: no\n"
    + b"=============== 2 failed, 11 passed in 1.00s ===============\n"
)


def flaky_world(register_flake: bool = True) -> Iterator[Any]:
    """The API on a migrated database (its seeded item in project proj-a), the strict fake
    GitHub with the item's pull request open on walwarden/app, and the CI adapter with the
    stored re-run ledger and flake registry (on the example lane, as the service gives it);
    `register_flake`: FLAKE is registered."""
    from types import SimpleNamespace

    from sortyard.kernel.store import StoredReruns
    from sortyard.lane.github import CiAdapter, Target
    from sortyard.services import flake_registry
    from tests.api_harness import ITEM, example_kernel
    from tests.test_lane_github import REPO
    from tests.test_red_carries_failure import world as github_world

    for api in running_api():
        connect = functools.partial(psycopg.connect, api.conninfo, autocommit=True)
        if register_flake:
            with connect() as conn:
                assert flake_registry.register(conn, WS, "proj-a", REPO, FLAKE)
        with github_world() as w:
            w.fake.granted["walwarden"]["actions"] = "write"
            w.fake.protect(w.repo, "main", ["test"])
            head = w.open(ITEM).head
            flakes = flake_registry.StoredFlakes(connect, example_kernel().lanes)
            ci = CiAdapter(
                w.port,
                lambda tenant, item: Target(REPO, "main"),
                lambda: False,
                reruns=StoredReruns(connect),
                flakes=flakes,
            )
            yield SimpleNamespace(api=api, w=w, ci=ci, head=head, connect=connect, item=ITEM)


def flaky_look(
    fw: Any, log: bytes = FLAKE_LOG, *, fail: bool = True, steps: Any = (), name: str = "test"
) -> Any:
    """The head's check `name` fails (again) with `log`, and the checking owner looks."""
    if fail:
        said = {"title": name, "summary": "1 failed"}
        fw.w.fake.check(fw.w.repo, fw.head, name, "failure", output=said, log=log, steps=steps)
    call = {"tenant": WS, "item": fw.item, "state": "checking", "dispatch": 4}
    stay = {"outcomes": sorted(load(shipped_text()).states["checking"].next)}
    return fw.ci.observe({**call, "cause": "outcome", "detail": stay})


def next_state(state: str, outcome: str | None) -> str:
    """Where the shipped workflow takes the item on `outcome` (None: it stays)."""
    return state if outcome is None else load(shipped_text()).states[state].next[outcome]


def registry_row(fw: Any) -> tuple[int, bool, str | None]:
    with fw.connect() as conn:
        row = conn.execute(
            "SELECT strikes, quarantined_at IS NOT NULL, ticket FROM sortyard.flake_registry"
            " WHERE test_id = %s",
            (FLAKE,),
        ).fetchone()
    assert row is not None
    return int(row[0]), bool(row[1]), row[2]


def flake_tickets(fw: Any) -> list[dict[str, Any]]:
    listed = fw.api.ws("GET", "/projects/proj-a/backlog", "admin")
    assert listed.status == 200, listed.body
    body = listed.body
    entries = body if isinstance(body, list) else body.get("items") or body.get("data") or []
    return [e for e in entries if str(e.get("source", "")).startswith("flake:")]


@requires_postgres
def test_flake_case_1_a_red_check_failing_only_on_a_registered_test_is_rechecked_once() -> None:
    for fw in flaky_world():
        fw.w.fake.slow_reruns = True  # the re-run is not listed yet: the same failed run
        seen = flaky_look(fw)
        assert seen.outcome is None and next_state("checking", seen.outcome) == "checking"
        assert seen.detail["waiting"].startswith("flaky: ")
        assert len(fw.w.repo.reruns) == 1  # one automatic recheck
        assert seen.detail["flaky"][FLAKE]["strikes"] == 1
        assert registry_row(fw) == (1, False, None)
        # The same failed run seen again is the same strike, and no second recheck of it.
        again = flaky_look(fw, fail=False)
        assert again.outcome is None and len(fw.w.repo.reruns) == 1
        assert registry_row(fw) == (1, False, None)
        assert flake_tickets(fw) == []


@requires_postgres
def test_flake_case_2_the_second_strike_quarantines_and_files_one_linked_ticket() -> None:
    for fw in flaky_world():
        flaky_look(fw)
        second = flaky_look(fw)  # the recheck failed on the flake again
        # The item continues: the quarantined test's failure no longer counts, so the head is
        # green and the workflow goes on to its review (no fix, no stop for a person).
        assert second.outcome == "green"
        assert next_state("checking", second.outcome) == "reviewing"
        assert len(fw.w.repo.reruns) == 1  # no third run of a quarantined test
        strikes, quarantined, ticket = registry_row(fw)
        assert (strikes, quarantined) == (2, True) and ticket
        assert second.detail["flaky"][FLAKE] == {
            "strikes": 2, "quarantined": True, "ticket": ticket,
        }  # fmt: skip
        tickets = flake_tickets(fw)
        assert [t["id"] for t in tickets] == [ticket]
        assert ticket.startswith("flake-") and len(ticket) == len("flake-") + 16
        entry = fw.api.ws("GET", f"/backlog/{ticket}", "admin")
        assert entry.status == 200 and entry.body["state"] == "open"
        assert FLAKE in entry.body["title"]
        # Still failing on the quarantined test later: it does not stop the item either.
        third = flaky_look(fw)
        assert third.outcome == "green" and len(fw.w.repo.reruns) == 1
        assert registry_row(fw) == (2, True, ticket)


@requires_postgres
def test_flake_case_1_behind_an_aggregate_check_the_failing_shard_is_rechecked() -> None:
    """CI's required `test` gates the `pytest (k/n)` shards of its workflow run: the shard the
    registered test failed in is the job re-run (GitHub re-runs the gate after it), one strike
    for that shard's failure however often it is seen."""
    gate = b"Error: a shard failed\n"
    for fw in flaky_world():
        fw.w.fake.slow_reruns = True
        said = {"title": "", "summary": ""}
        for name, conclusion, log in (
            ("pytest (1/2)", "success", b"ok\n"),
            ("pytest (2/2)", "failure", FLAKE_LOG),
            ("test", "failure", gate),
        ):
            fw.w.fake.check(
                fw.w.repo, fw.head, name, conclusion, output=said, log=log, workflow_run=91
            )
        shard = next(r["id"] for r in fw.w.repo.runs[fw.head] if r["name"] == "pytest (2/2)")
        seen = flaky_look(fw, fail=False)
        assert seen.outcome is None and seen.detail["flaky"][FLAKE]["strikes"] == 1
        assert fw.w.repo.reruns == [shard]
        again = flaky_look(fw, fail=False)
        assert again.outcome is None and fw.w.repo.reruns == [shard]
        assert registry_row(fw) == (1, False, None)


@requires_postgres
def test_flake_case_1_another_check_failing_later_is_no_second_strike_on_the_first() -> None:
    """Check `a` failed on FLAKE and was re-run (not listed yet); check `b` then fails on
    another registered test: `a`'s unchanged failure is still the one strike it was."""
    from sortyard.services import flake_registry
    from tests.test_lane_github import REPO

    other = "tests/test_widget.py::test_counts_to_eleven"
    for fw in flaky_world():
        with fw.connect() as conn:
            assert flake_registry.register(conn, WS, "proj-a", REPO, other)
        fw.w.fake.protect(fw.w.repo, "main", ["a", "b"])
        fw.w.fake.slow_reruns = True
        first = flaky_look(fw, name="a")
        assert first.outcome is None and first.detail["flaky"][FLAKE]["strikes"] == 1
        later = flaky_look(fw, FLAKE_LOG.replace(FLAKE.encode(), other.encode()), name="b")
        assert later.outcome is None
        assert later.detail["flaky"] == {
            FLAKE: {"strikes": 1, "quarantined": False, "ticket": None},
            other: {"strikes": 1, "quarantined": False, "ticket": None},
        }
        assert registry_row(fw) == (1, False, None) and len(fw.w.repo.reruns) == 2


@requires_postgres
def test_flake_case_3_the_second_strike_seen_twice_or_filing_retried_files_one_ticket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sortyard.api import handlers

    for fw in flaky_world():
        flaky_look(fw)
        flaky_look(fw)
        again = flaky_look(fw, fail=False)  # the second strike's failed run seen twice
        assert again.outcome == "green"
        assert registry_row(fw)[0] == 2
        assert len(flake_tickets(fw)) == 1
        flaky_look(fw, fail=False)  # another pass: the row has its ticket, nothing more
        assert len(flake_tickets(fw)) == 1
    for fw in flaky_world():
        # The backlog filing fails after the strike's commit, and the head goes green next:
        # the next look (the observer's ordinary pass) files it, once.
        flaky_look(fw)

        def fail(*_: Any) -> None:
            raise psycopg.OperationalError("the backlog is unreachable")

        monkeypatch.setattr(handlers, "create_backlog_entry", fail)
        owed = flaky_look(fw)  # quarantined, its ticket owed: the item stays in checking
        assert owed.outcome is None and owed.detail["waiting"].startswith("flaky: ")
        fw.w.fake.check(fw.w.repo, fw.head, "test", "success")  # the next check passes
        still = flaky_look(fw, fail=False)
        assert still.outcome is None and "fix ticket" in still.detail["waiting"]
        monkeypatch.undo()
        assert registry_row(fw)[:2] == (2, True) and registry_row(fw)[2] is None
        assert flake_tickets(fw) == []
        green = flaky_look(fw, fail=False)
        assert green.outcome == "green"
        ticket = registry_row(fw)[2]
        assert ticket and [t["id"] for t in flake_tickets(fw)] == [ticket]
        flaky_look(fw, fail=False)
        assert [t["id"] for t in flake_tickets(fw)] == [ticket]


@requires_postgres
def test_flake_case_4_an_unregistered_failure_is_red_as_today() -> None:
    def red_as_today(fw: Any, seen: Any) -> None:
        # Red: the workflow sends a fix, and a fix that makes no progress stops for a person.
        assert seen.outcome == "red"
        assert next_state("checking", "red") == "fixing-checks"
        assert next_state("fixing-checks", "no-change") == "decision"
        assert fw.w.repo.reruns == []  # no automatic recheck
        assert "flaky" not in seen.detail
        assert flake_tickets(fw) == []

    for fw in flaky_world():
        red_as_today(fw, flaky_look(fw, OWN_LOG))  # the flake and a test of the change's own
        assert registry_row(fw) == (0, False, None)  # no strike
    for fw in flaky_world(register_flake=False):
        red_as_today(fw, flaky_look(fw))
    for fw in flaky_world():
        # The flake fails beside another failed step of the job (lint): not only the flake.
        steps = [("pytest", "failure"), ("ruff", "failure")]
        red_as_today(fw, flaky_look(fw, steps=steps))
        assert registry_row(fw) == (0, False, None)
    for fw in flaky_world():
        # A test id at the parser's cut may be longer than what was read: never exact.
        long = "tests/test_widget.py::test_" + "x" * 400
        with fw.connect() as conn:
            from sortyard.services import flake_registry
            from tests.test_lane_github import REPO

            assert flake_registry.register(conn, WS, "proj-a", REPO, long[:300])
        log = FLAKE_LOG.replace(FLAKE.encode(), long.encode())
        red_as_today(fw, flaky_look(fw, log))


@requires_postgres
def test_flake_quarantine_counts_as_passed_at_the_limit_for_a_merge_and_with_spent_reruns() -> None:
    """Finding quarantine-does-not-unblock: a head failing only on a quarantined test is not red
    at the checking limit's look, for `head_green` (a person-owned merge's match), or in the
    merge look, which merges it (GitHub not requiring the check); and a head whose re-runs are
    spent still records the second strike, so the test is quarantined and the item goes on."""
    from sortyard.kernel.item import APPROVED, LIMIT_STATUS
    from sortyard.lane.github import RERUNS_PER_HEAD, UNMERGEABLE_LOOKS, MergeAdapter, Target
    from tests.test_lane_github import REPO

    for fw in flaky_world():
        flaky_look(fw)
        assert flaky_look(fw).outcome == "green"  # quarantined, its ticket filed
        flaky_look(fw)  # failing on it still
        stay = {"outcomes": sorted(load(shipped_text()).states["checking"].next)}
        limit = {"tenant": WS, "item": fw.item, "state": "checking", "dispatch": 4}
        seen = fw.ci.observe({**limit, "cause": LIMIT_STATUS, "detail": stay})
        assert seen.outcome == "green", seen.detail
        assert fw.ci.head_green(WS, fw.item, fw.head) is not None
        fw.w.fake.protect(fw.w.repo, "main", [])  # GitHub does not require the check
        merge = MergeAdapter(
            fw.w.port, lambda tenant, item: Target(REPO, "main"), flakes=fw.ci._flakes
        )
        approved = {"head": fw.head, APPROVED: fw.head}
        merging = {**limit, "state": "merging", "cause": "outcome", "detail": approved}
        # GitHub requiring the check it reads red (`blocked`, look after look): the approved
        # item is put to a person (the shipped merging's no-progress), never sent to a fix.
        fw.w.fake.protect(fw.w.repo, "main", ["test"])
        held = MergeAdapter(
            fw.w.port,
            lambda tenant, item: Target(REPO, "main"),
            flakes=fw.ci._flakes,
            count=lambda call, key, head, said: UNMERGEABLE_LOOKS,
        )
        outcomes = sorted(load(shipped_text()).states["merging"].next)
        blocked = held.observe({**merging, "detail": {**approved, "outcomes": outcomes}})
        assert blocked.outcome == "no-progress", blocked.detail
        assert next_state("merging", blocked.outcome) == "decision"
        assert "quarantined" in blocked.detail["finding"], blocked.detail
        fw.w.fake.protect(fw.w.repo, "main", [])  # GitHub does not require the check
        done = merge.observe(merging)
        assert done.outcome == "merged", done.detail
    for fw in flaky_world():
        for run in range(RERUNS_PER_HEAD):  # the head's re-runs are spent by other checks
            assert fw.ci._reruns.claim(REPO, fw.head, 90_000 + run, f"x{run}", RERUNS_PER_HEAD)
        first = flaky_look(fw)
        assert first.outcome == "red" and registry_row(fw)[0] == 1  # struck, not re-run
        second = flaky_look(fw)  # the same test fails again: its second strike is recorded
        assert registry_row(fw)[:2] == (2, True) and second.outcome == "green"
    for fw in flaky_world():
        assert flaky_look(fw).outcome is None and registry_row(fw)[0] == 1  # struck, re-run
        # The re-run fails on it again, first seen at the checking limit's look: its second
        # strike is recorded there (nothing re-run), so the test is quarantined and the item
        # goes on, never to a fix.
        said = {"title": "test", "summary": "1 failed"}
        fw.w.fake.check(fw.w.repo, fw.head, "test", "failure", output=said, log=FLAKE_LOG)
        stay = {"outcomes": sorted(load(shipped_text()).states["checking"].next)}
        limit = {"tenant": WS, "item": fw.item, "state": "checking", "dispatch": 4}
        seen = fw.ci.observe({**limit, "cause": LIMIT_STATUS, "detail": stay})
        assert registry_row(fw)[:2] == (2, True), seen.detail
        assert seen.outcome == "green" and len(fw.w.repo.reruns) == 1, seen.detail


@requires_postgres
def test_flake_strikes_once_per_job_run_and_only_on_exact_ids_of_jobs_failing_nothing_else() -> (
    None
):
    """Findings flake-strike-counts-same-job-twice, flake-id-not-exact and
    flake-masks-other-failed-steps: a job run's failure seen beside another's, then alone, is
    one strike (a row the registry before wrote too, its joint strike one element "A,B"); an id
    the parser may have cut short is never matched (a read kept from before #550 too, its error
    clipped before the `]`); a job behind an aggregate check that failed a lint step beside its
    registered test is no flake."""
    from sortyard.lane.github import EVERY_TEST
    from sortyard.services import check_output, flake_registry
    from tests.test_lane_github import REPO

    for fw in flaky_world():
        fw.w.fake.protect(fw.w.repo, "main", ["a", "b"])
        fw.w.fake.slow_reruns = True
        said = {"title": "t", "summary": "1 failed"}
        for name in ("a", "b"):
            fw.w.fake.check(fw.w.repo, fw.head, name, "failure", output=said, log=FLAKE_LOG)
        both = flaky_look(fw, fail=False)
        assert both.outcome is None and registry_row(fw) == (1, False, None)
        # The row as the registry before stored a joint strike: one element, "A,B".
        with fw.connect() as conn:
            conn.execute(
                "UPDATE sortyard.flake_registry"
                " SET struck_runs = ARRAY[array_to_string(struck_runs, ',')] WHERE test_id = %s",
                (FLAKE,),
            )
        fw.w.fake.check(fw.w.repo, fw.head, "b", "success", again=True)  # b passes; a as it was
        alone = flaky_look(fw, fail=False)
        assert registry_row(fw) == (1, False, None), alone.detail  # no second strike
    for fw in flaky_world(register_flake=False):
        short = "tests/test_widget.py::test_counts[a]"
        with fw.connect() as conn:
            assert flake_registry.register(conn, WS, "proj-a", REPO, short)
        log = FLAKE_LOG.replace(f"{FLAKE} - ".encode(), f"{short} - b] - ".encode())
        seen = flaky_look(fw, log)
        assert seen.outcome == "red" and fw.w.repo.reruns == []
    for fw in flaky_world(register_flake=False):
        # A read kept from before #550: its parser clipped the error at 300 characters (the
        # `]` past them gone) and marked no id inexact. It is never flake evidence either.
        short = "tests/test_widget.py::test_counts[a]"
        with fw.connect() as conn:
            assert flake_registry.register(conn, WS, "proj-a", REPO, short)
        rest = "E" * 400 + " b] - boom"
        log = FLAKE_LOG.replace(f"{FLAKE} - ".encode(), f"{short} - {rest}".encode())
        said = {"title": "test", "summary": "1 failed"}
        fw.w.fake.check(fw.w.repo, fw.head, "test", "failure", output=said, log=log)
        (run,) = [r for r in fw.w.repo.runs[fw.head] if r["name"] == "test"]
        made = check_output.failure(log.decode(), [])
        old = [
            {"test": t["test"], "error": t["error"][: check_output.LINE]}
            for t in made["failed_tests"]
        ]
        assert old == [{"test": short, "error": "E" * check_output.LINE}]
        kept = {**made, "failed_tests": old, EVERY_TEST: True, "summary_line": "1 failed"}
        fw.w.port._reads[(REPO, int(run["id"]))] = ("", kept)
        seen = flaky_look(fw, fail=False)
        assert seen.outcome == "red" and fw.w.repo.reruns == [], seen.detail
    for fw in flaky_world():
        gate = b"Error: a shard failed\n"
        said = {"title": "", "summary": ""}
        lint = [("pytest", "failure"), ("ruff", "failure")]
        for name, conclusion, log, steps in (
            ("pytest (1/1)", "failure", FLAKE_LOG, lint),
            ("test", "failure", gate, [("gate", "failure")]),
        ):
            fw.w.fake.check(
                fw.w.repo,
                fw.head,
                name,
                conclusion,
                output=said,
                log=log,
                workflow_run=91,
                steps=steps,
            )
        seen = flaky_look(fw, fail=False)
        assert seen.outcome == "red" and fw.w.repo.reruns == []
        assert registry_row(fw) == (0, False, None)


@requires_postgres
def test_flake_a_look_never_reads_green_on_a_ticket_scan_older_than_its_quarantine() -> None:
    """Finding flake-ticket-retry-missing: an overlapping look quarantines the test (strike two)
    and fails to file its ticket just after this look's ticket scan. This look reads the
    quarantine before it scans, so it never reads green on the older scan: the item does not
    leave checking with the ticket owed. `head_green` (a person-owned merge's match) scans
    last too, and reads no green while the ticket is owed."""
    for fw in flaky_world():
        real = fw.ci._flakes.file_tickets

        def overlapped(
            tenant: str, item: str, repository: str, real: Any = real, connect: Any = fw.connect
        ) -> dict[str, str]:
            filed: dict[str, str] = real(tenant, item, repository)
            with connect() as conn:  # the other look's strike two; its filing failed
                conn.execute(
                    "UPDATE sortyard.flake_registry SET strikes = 2, quarantined_at = now()"
                    " WHERE test_id = %s",
                    (FLAKE,),
                )
            return filed

        fw.ci._flakes.file_tickets = overlapped
        seen = flaky_look(fw)
        assert seen.outcome != "green", seen.detail
        assert next_state("checking", seen.outcome) == "checking", seen.detail
        assert registry_row(fw)[1:] == (True, None)

        def unreachable(*_: Any) -> dict[str, str]:
            raise psycopg.OperationalError("the backlog is unreachable")

        fw.ci._flakes.file_tickets = unreachable
        flaky_look(fw)  # failing on the quarantined test still, its ticket owed
        assert fw.ci.head_green(WS, fw.item, fw.head) is None
        fw.ci._flakes.file_tickets = real
        assert fw.ci.head_green(WS, fw.item, fw.head) is not None
        assert registry_row(fw)[2]


@requires_postgres
def test_flake_through_the_lane_quarantine_moves_the_item_on_once_its_ticket_is_filed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """sy-flake-two-strikes-v2, through the running kernel service and the shipped workflow
    (findings quarantine-does-not-unblock, flake-ticket-retry-missing and
    acceptance-not-user-flow): the item's check fails on a registered flaky test, is re-run
    once by itself, fails on it again and the test is quarantined. The backlog filing of its
    fix ticket fails: the item stays in checking (no fix, no person) until the observer's
    ordinary pass files the ticket. CI stays red on the quarantined test throughout, and the
    item still goes on to its review and is merged: no look (checking, the checking limit's,
    merging) counts the quarantined failure."""
    from sortyard.services import flake_registry

    item = "FLAKE-1"

    async def scenario() -> None:
        async with world(tmp_path, adopted=None) as w:
            w.fake.granted["walwarden"]["actions"] = "write"
            w.ci_held = True  # CI's reports on the head are this test's
            with w.connect() as conn:
                assert flake_registry.register(conn, WS, "proj-a", REPO_F, FLAKE)
            assert w.admit(item, needs=["secret:MODEL_API_KEY"]).status == 201
            service = Service(w)

            def head() -> str | None:
                pulls = [p for p in w.repo.pulls if p.open]
                return str(pulls[0].head) if pulls else None

            def fail() -> None:
                said = {"title": "test", "summary": "1 failed"}
                w.fake.check(w.repo, str(head()), "test", "failure", output=said, log=FLAKE_LOG)

            try:
                await drive(w, service, lambda: w.states()[item] == "checking", "checking")
                fail()
                await drive(w, service, lambda: len(w.repo.reruns) == 1, "the automatic recheck")
                assert w.states()[item] == "checking"

                def unreachable(*_: Any) -> None:
                    raise psycopg.OperationalError("the backlog is unreachable")

                monkeypatch.setattr(handlers, "create_backlog_entry", unreachable)
                fail()  # the recheck failed on the flake again: the second strike
                await drive(w, service, lambda: registry_row_w(w)[1], "quarantined")
                for _ in range(4):
                    await service.run_pass()
                    await w.turn()
                # A ticket is owed: the item does not leave checking without it.
                assert w.states()[item] == "checking", w.path(item)
                assert registry_row_w(w)[2] is None
                monkeypatch.undo()
                # CI is still red on the quarantined test (no success is ever posted): the
                # item still goes on to its review, which approves it, and on to merging.
                await drive(w, service, lambda: "merging" in w.path(item), "merging")
                # GitHub requires the check it reads red, so it will not merge: the merge stay
                # ends with a person's no-progress question, never a fix.
                await drive(w, service, lambda: w.states()[item] == "escalated", "a person")
            finally:
                await service.kill()
            path = w.path(item)
            assert path.index("reviewing") < path.index("merging"), path
            merged = path.index("merging")
            assert "fixing-checks" not in path and "decision" not in path[:merged], path
            assert "fixing" not in path and "escalated" not in path[:merged], path
            assert path[merged:].index("decision") < path[merged:].index("escalated"), path
            shown = w.api.ws("GET", f"/items/{item}", "viewer").body
            assert shown["owner"] == "person", shown
            assert shown["question"]["cause"] == "no-progress", shown
            assert len(w.repo.reruns) == 1  # one automatic recheck, no third run
            latest = [r for r in w.repo.runs[str(head())] if r["name"] == "test"]
            assert latest and latest[-1]["conclusion"] == "failure"  # red throughout
            strikes, quarantined, ticket = registry_row_w(w)
            assert (strikes, quarantined) == (2, True) and ticket
            entry = w.api.ws("GET", f"/backlog/{ticket}", "admin")
            assert entry.status == 200 and FLAKE in entry.body["title"]

    asyncio.run(scenario())


def checking_limit(seconds: int) -> str:
    """The shipped table with its checking stay's limit `seconds` (a real deadline, soon)."""
    text = shipped_text()
    at = text.index("[states.checking]")
    at = text.index('limit = "10m"', at)
    return text[:at] + f'limit = "{seconds}s"' + text[at + len('limit = "10m"') :]


@requires_postgres
def test_flake_through_the_lane_a_second_failure_first_seen_at_the_checking_limit_goes_on(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding acceptance-not-user-flow (quarantine-does-not-unblock at the limit), through the
    running kernel service and the shipped workflow with a real checking deadline: the item's
    check fails on a registered flaky test and is re-run once; the re-run fails on it again,
    and no observer pass looks before the checking stay's deadline does. That deadline's look
    records the second strike (nothing re-run), quarantines the test, files its ticket, and the
    item goes on to its review: never to a fix or a person. Every look the service makes is
    recorded as it is made (finding acceptance-not-user-flow, review run 6): the look that
    moves the item out of checking is the deadline's, and no other look saw the second failure.
    The deadline's look may be made from STEP_TIMEOUT / 2 before the deadline (finding
    acceptance-not-user-flow, review run 6, finding 4): the limit leaves both failures time to
    be posted before that window opens, and the test proves they were, from the deadline the
    look itself carries, so the look can neither find the head pending nor act on the first
    failure.
    """
    from datetime import UTC, datetime
    from datetime import timedelta as delta

    from sortyard.kernel.item import LIMIT_STATUS, STEP_TIMEOUT
    from sortyard.lane.github import CiAdapter
    from sortyard.services import flake_registry

    item = "FLAKE-3"
    # The deadline's look becomes eligible STEP_TIMEOUT / 2 (30s) before the deadline: a limit
    # of 30s or less makes it eligible as soon as the item enters checking, before either
    # failure is posted. This one opens that window 30s after entry, which posting both
    # failures (a few seconds) is well within; the test asserts it was.
    limit = int((STEP_TIMEOUT / 2).total_seconds()) + 30
    looks: list[tuple[str, str | None, int]] = []  # (cause, outcome, failures posted by then)
    posted = [0]
    second: list[datetime] = []  # when the rerun's failure was posted
    windows: list[datetime] = []  # when each deadline look became eligible
    real = CiAdapter.observe

    def watched(self: CiAdapter, call: Any) -> Any:
        if call.get("item") == item and call.get("cause") == LIMIT_STATUS:
            deadline = datetime.fromisoformat(str(call["deadline"]))
            windows.append(deadline - min(STEP_TIMEOUT / 2, delta(seconds=limit)))
        seen = real(self, call)
        if call.get("item") == item and call.get("state") == "checking":
            looks.append((str(call.get("cause")), seen.outcome, posted[0]))
        return seen

    monkeypatch.setattr(CiAdapter, "observe", watched)

    async def scenario() -> None:
        async with world(tmp_path, adopted=checking_limit(limit)) as w:
            w.fake.granted["walwarden"]["actions"] = "write"
            w.ci_held = True
            with w.connect() as conn:
                assert flake_registry.register(conn, WS, "proj-a", REPO_F, FLAKE)
            assert w.admit(item, needs=["secret:MODEL_API_KEY"]).status == 201
            service = Service(w)

            def fail() -> None:
                (pull,) = [p for p in w.repo.pulls if p.open]
                said = {"title": "test", "summary": "1 failed"}
                w.fake.check(w.repo, str(pull.head), "test", "failure", output=said, log=FLAKE_LOG)
                posted[0] += 1

            try:
                await drive(w, service, lambda: w.states()[item] == "checking", "checking")
                fail()
                await drive(w, service, lambda: len(w.repo.reruns) == 1, "the automatic recheck")
                assert registry_row_w(w)[:2] == (1, False)
                fail()  # the recheck fails on it again; only the deadline's look sees it
                second.append(datetime.now(UTC))
                assert not looks or looks[-1][0] != LIMIT_STATUS, looks  # not looked at yet
                loop = asyncio.get_running_loop()
                until = loop.time() + limit + 120
                while w.states()[item] == "checking":
                    assert loop.time() < until, w.path(item)
                    await asyncio.sleep(0.2)
                assert w.states()[item] == "reviewing", w.path(item)
            finally:
                await service.kill()
            path = w.path(item)
            assert "fixing-checks" not in path and "decision" not in path, path
            assert len(w.repo.reruns) == 1  # nothing re-run at the deadline
            # The rerun's failure was posted before the deadline's look could be made at all.
            assert len(windows) == 1 and second and second[0] < windows[0], (second, windows)
            # The deadline's look, and it alone, saw the second failure and moved the item on;
            # no ordinary look after the second failure was posted read anything.
            after = [look for look in looks if look[2] == 2]
            assert after and after[-1] == (LIMIT_STATUS, "green", 2), looks
            assert all(outcome is None for _, outcome, _ in after[:-1]), looks
            assert [c for c, _, _ in after].count(LIMIT_STATUS) == 1, looks
            moved = [look for look in looks if look[1] is not None]
            assert moved == [(LIMIT_STATUS, "green", 2)], looks
            strikes, quarantined, ticket = registry_row_w(w)
            assert (strikes, quarantined) == (2, True) and ticket

    asyncio.run(scenario())


@requires_postgres
def test_flake_through_the_lane_an_unregistered_failure_goes_to_a_fix_then_a_person(
    tmp_path: pathlib.Path,
) -> None:
    """An unregistered test failing on every head, through the running service (finding
    acceptance-not-user-flow): no automatic recheck, a fix is sent, and the fix that changes
    nothing stops the item for a person. A person asks for a recheck through the API; the
    unchanged head fails on the same test again, and the item stops for a person as no
    progress: GET /items/{id} serves the person-owned no-progress question, which the table
    never answers itself. No strike and no ticket at any point."""
    from sortyard.services import flake_registry

    item = "FLAKE-2"
    own = OWN_LOG

    def question(w: Any) -> dict[str, Any]:
        shown = w.api.ws("GET", f"/items/{item}", "viewer").body
        return dict(shown.get("question") or {})

    async def scenario() -> None:
        fixer = {"fix": "say:nothing to change"}  # a fix that cannot make it pass
        async with world(tmp_path, adopted=None, actions=fixer) as w:
            w.fake.granted["walwarden"]["actions"] = "write"
            with w.connect() as conn:
                assert flake_registry.register(conn, WS, "proj-a", REPO_F, FLAKE)
            w.red_always.add(item)
            w.red_jobs[item] = [("pytest (1/1)", "failure", own)]
            assert w.admit(item, needs=["secret:MODEL_API_KEY"]).status == 201
            service = Service(w)
            try:
                try:
                    await drive(w, service, lambda: w.states()[item] == "escalated", "person")
                    first = question(w)
                    assert first.get("cause") != "no-progress", first
                    assert "recheck" in first.get("answers", []), first
                    held = len(w.path(item))
                    sent = {"answer": "recheck", "reason": "the failure looks flaky to me"}
                    reply = w.api.ws("POST", f"/items/{item}/requests", "operator", sent)
                    assert reply.status == 202, reply.body

                    def no_progress() -> bool:
                        after = w.path(item)[held:]
                        return question(w).get("cause") == "no-progress" or "fixing" in after

                    await drive(w, service, no_progress, "the no-progress question")
                except AssertionError as error:
                    raise AssertionError(f"{error}; path {w.path(item)}") from None
            finally:
                await service.kill()
            path = w.path(item)
            fixed = path.index("fixing-checks")
            assert fixed < path.index("decision", fixed) < path.index("escalated", fixed), path
            after = path[held:]
            assert "checking" in after and "fixing-checks" not in after, path  # no second fix
            assert w.repo.reruns == []  # never re-run automatically
            assert registry_row_w(w) == (0, False, None)
            queue = w.api.ws("GET", "/projects/proj-a/queue", "viewer").body["items"]
            (row,) = [row for row in queue if row["id"] == item]
            assert row["state"] == "escalated" and row["owner"] == "person", row
            shown = w.api.ws("GET", f"/items/{item}", "viewer").body
            assert shown["owner"] == "person", shown
            # The person-owned no-progress question: the same red head after the recheck.
            assert shown["question"]["cause"] == "no-progress", shown
            assert shown["stop"]["fired"]["cause"] == "no-progress", shown
            assert "withdraw" in shown["question"]["answers"], shown

    asyncio.run(scenario())


def registry_row_w(w: Any) -> tuple[int, bool, str | None]:
    with w.connect() as conn:
        row = conn.execute(
            "SELECT strikes, quarantined_at IS NOT NULL, ticket FROM sortyard.flake_registry"
            " WHERE test_id = %s",
            (FLAKE,),
        ).fetchone()
    assert row is not None
    return int(row[0]), bool(row[1]), row[2]


REPO_F = "walwarden/app"


# --- every path a closing answer takes is the policy's alone (I156) -----------------------------


def without_answers(api: Api) -> None:
    """Adopt the shipped table with no answers listed, as a table from before them: an item
    admitted under it is one whose table lists none."""
    text = shipped_text()
    cut = text.index("[states.decision.answers]")
    text = text[:cut] + text[text.index("[states.escalated]") :]
    body = {"text": text, "reason": "a table from before answers were listed"}
    reply = api.ws("POST", "/definitions/state-table/versions", "operator", body)
    assert reply.status == 201, reply.body


GRAVE_OPEN = {
    "need": "a-different-answer",
    "question": {
        "state": "fixing",
        "cause": "outcome",
        "outcome": "unresolved",
        "detail": {"unresolved": [0]},
    },
}


@requires_postgres
@pytest.mark.parametrize("closing", ["waive", "defer", "accept-out-of-scope"])
def test_case1_a_closing_answer_on_a_table_listing_no_answers_is_the_default_policys_too(
    api: Api, closing: str
) -> None:
    """CASE 1 on an item whose pinned table lists no answers (admitted before them): the shipped
    default policy still refuses an operator's closing answer on a security finding, 403
    decision_policy with the body the refusal always had, and grants an admin's; nothing is sent
    for the refused one."""
    item = f"legacy-{closing}"
    without_answers(api)
    held(api, item, "fixing", {"findings": [found("leak", "security")]})
    assert api.ws("GET", f"/items/{item}", "viewer").status == 200
    with psycopg.connect(api.conninfo) as conn:
        (record,) = conn.execute(
            "SELECT table_record FROM sortyard.item_pin WHERE workspace_id = %s AND item_id = %s",
            (WS, item),
        ).fetchone() or (None,)
    assert handlers.item_answers(record) == {}, "the item's pinned table lists answers"
    enter(functools.partial(psycopg.connect, api.conninfo), item, "escalated", detail=GRAVE_OPEN)
    body = {"answer": closing, "reason": "accepted as is"}
    refused = api.ws("POST", f"/items/{item}/requests", "operator", body)
    assert refused.status == 403, refused.body
    assert refused.body["reason_code"] == "decision_policy"
    assert refused.body["detail"] == (
        f"the answer {closing} would close a security finding: it takes the role admin"
        " (the role operator may not close one)"
    )
    assert refused.body["roles"] == ["admin"] and refused.body["role"] == "operator"
    assert api.signals is not None and api.signals.sent == []
    granted = api.ws("POST", f"/items/{item}/requests", "admin", body)
    assert granted.status == 202, granted.body


@requires_postgres
def test_case1_the_default_policys_refusal_keeps_the_body_it_always_had() -> None:
    """CASE 1: the refusal's body is the one the grave-closing refusal always gave (status,
    reason_code, detail, answer, role, roles), now from the shipped policy alone."""
    ran = answered("body-a", ESCALATES, send("body-a", "waive"), "escalated")
    reply = ran["reply"]
    assert reply.status == 403, reply.body
    assert reply.body["reason_code"] == "decision_policy"
    assert reply.body["detail"] == (
        "the answer waive would close a security finding: it takes the role admin"
        " (the role operator may not close one)"
    )
    assert (reply.body["answer"], reply.body["role"], reply.body["roles"]) == (
        "waive", "operator", ["admin"],
    )  # fmt: skip


@requires_postgres
def test_case2_an_operators_granted_waiver_of_a_held_fix_review_merges_the_item(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 2 through the production lane: the review of a fix's diff holds a security finding
    (rule fix-diff-review). Under an adopted policy granting closing answers on grave kinds to
    an operator, the operator's waiver is accepted and counts as approval of the held head, as
    an admin's does: green checks merge it, with no further review."""

    async def scenario() -> None:
        actions = {
            "build": "commit:feature.txt",
            "fix": "commit:fix.txt",
            "review": "review-introduce-security",
        }
        async with world(tmp_path, adopted=None, actions=actions) as w:
            adopt(looser_policy())(w.api)
            admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add feature")
            assert admitted.status == 201, admitted.body
            service = Service(w)
            try:
                ended = {"merged", "escalated", "withdrawn"}
                await drive(w, service, lambda: w.states().get("ITEM-1") in ended, "the hold")
                held_path = w.path("ITEM-1")
                assert held_path[-1] == "escalated" and held_path.count("reviewing") == 2
                sent = {"answer": "waive", "reason": "the re-raised finding is accepted as is"}
                reply = w.api.ws("POST", "/items/ITEM-1/requests", "operator", sent)
                assert reply.status == 202, reply.body

                # Wait on the item's state, not its path: the hold's escalation Event (escalated
                # to escalated) can be written after the hold was first seen, and a path that
                # ends in it is not the answer's outcome (the race that reverted #521). A
                # refused waiver leaves it escalated, and the wait times out naming its state.
                ended_again = {"merged", "withdrawn"}
                await drive(w, service, lambda: w.states().get("ITEM-1") in ended_again, "merged")
            finally:
                await service.kill()
            path = w.path("ITEM-1")
            assert path[-1] == "merged", " ".join(path)
            assert path.count("reviewing") == 2 and path.count("fixing") == 1, path

    asyncio.run(scenario())


# --- a table listing no answers: the grant reaches the workflow; kind other as it was -----------


def legacy_escalated(api: Api, item: str, finding: dict[str, str]) -> None:
    """Admit `item` under a table listing no answers and set it escalated on an unresolved
    fix whose finding is `finding`."""
    without_answers(api)
    held(api, item, "fixing", {"findings": [finding]})
    enter(functools.partial(psycopg.connect, api.conninfo), item, "escalated", detail=GRAVE_OPEN)


def without_waive_for_an_operator() -> str:
    """The shipped policy with an operator's checked waive granted on no kind at all."""
    text = policies.shipped_text()
    rule = 'request = "waive"\nrole = "operator"\nvia = "answers"\nkind = "other"\n'
    assert rule in text
    return text.replace(rule, rule.replace('role = "operator"', 'role = "viewer"'))


@requires_postgres
def test_case2_a_granted_waiver_on_a_table_listing_no_answers_is_sent_checked(api: Api) -> None:
    """CASE 2 on an item whose table lists no answers: the adopted policy grants an operator the
    waiver of a security finding, and the request reaches the workflow checked, with the kind
    it closes, so the workflow's decision matches the same grant (legacy-held-waiver-lost)."""
    adopt(looser_policy())(api)
    legacy_escalated(api, "legacy-loose", found("leak", "security"))
    body = {"answer": "waive", "reason": "accepted as is"}
    reply = api.ws("POST", "/items/legacy-loose/requests", "operator", body)
    assert reply.status == 202, reply.body
    assert api.signals is not None
    (_, payload), = api.signals.sent  # fmt: skip
    sent = payload["request"]
    assert sent["via"] == policies.CHECKED and sent["kind"] == "security", sent
    assert sent["by"]["role"] == "operator" and sent["closes"] == [0], sent


@requires_postgres
def test_case1_an_admins_grave_closing_is_granted_under_a_policy_pinned_before_answer_rules(
    api: Api,
) -> None:
    """CASE 1 on an item whose table lists no answers and whose pinned policy has no rules for
    a person's answers (pinned before them): the shipped default decides who may close a grave
    finding, so an operator's is refused 403 decision_policy and an admin's still accepted."""
    rules = [rule for rule in policies.shipped().rules if "via" not in rule]
    text = policies.shipped_text()
    text = text[: text.index('[[rules]]\ncause = "request"\nrequest = "continue"')]
    assert len(policies.load(text).rules) == len(rules)
    adopt(text)(api)
    legacy_escalated(api, "legacy-old-policy", found("leak", "security"))
    body = {"answer": "waive", "reason": "accepted as is"}
    refused = api.ws("POST", "/items/legacy-old-policy/requests", "operator", body)
    assert refused.status == 403 and refused.body["reason_code"] == "decision_policy"
    assert refused.body["roles"] == ["admin"], refused.body
    granted = api.ws("POST", "/items/legacy-old-policy/requests", "admin", body)
    assert granted.status == 202, granted.body


@requires_postgres
@pytest.mark.parametrize("closing", ["waive", "defer", "accept-out-of-scope"])
def test_case4_a_closing_answer_on_a_finding_of_kind_other_on_a_table_listing_no_answers_is_sent(
    api: Api, closing: str
) -> None:
    """CASE 4 (ordinary-closing-legacy-regression): on an item whose table lists no answers, a
    closing answer on a finding of kind other is accepted (202) and sent as it always was, for
    the item's pinned policy to decide, even one that grants an operator no checked waive."""
    adopt(without_waive_for_an_operator())(api)
    item = f"legacy-other-{closing}"
    legacy_escalated(api, item, found("naming"))
    body = {"answer": closing, "reason": "accepted as is"}
    reply = api.ws("POST", f"/items/{item}/requests", "operator", body)
    assert reply.status == 202, reply.body
    assert api.signals is not None
    (_, payload), = api.signals.sent  # fmt: skip
    assert "via" not in payload["request"] and "kind" not in payload["request"], payload


@requires_postgres
def test_case2_an_operators_granted_waiver_of_a_held_fix_review_merges_on_a_table_listing_none(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 2 through the production lane on an item whose table lists no answers
    (legacy-held-waiver-lost): the operator's waiver the adopted policy grants counts as
    approval of the held head, and green checks merge it with no further review."""

    async def scenario() -> None:
        actions = {
            "build": "commit:feature.txt",
            "fix": "commit:fix.txt",
            "review": "review-introduce-security",
        }
        async with world(tmp_path, adopted=None, actions=actions) as w:
            adopt(looser_policy())(w.api)
            without_answers(w.api)
            admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add feature")
            assert admitted.status == 201, admitted.body
            service = Service(w)
            try:
                ended = {"merged", "escalated", "withdrawn"}
                await drive(w, service, lambda: w.states().get("ITEM-1") in ended, "the hold")
                held_path = w.path("ITEM-1")
                assert held_path[-1] == "escalated" and held_path.count("reviewing") == 2
                sent = {"answer": "waive", "reason": "the re-raised finding is accepted as is"}
                reply = w.api.ws("POST", "/items/ITEM-1/requests", "operator", sent)
                assert reply.status == 202, reply.body
                ended_again = {"merged", "withdrawn"}
                await drive(w, service, lambda: w.states().get("ITEM-1") in ended_again, "merged")
            finally:
                await service.kill()
            path = w.path("ITEM-1")
            assert path[-1] == "merged", " ".join(path)
            assert path.count("reviewing") == 2 and path.count("fixing") == 1, path

    asyncio.run(scenario())


@requires_postgres
def test_case2_a_granted_waiver_of_a_held_review_with_no_grave_finding_seen_is_sent_checked(
    api: Api,
) -> None:
    """CASE 2 on an item whose table lists no answers (legacy-held-waiver-lost): the review of
    a fix's diff is held with its report cut and no security or data-loss finding seen (kind
    other). An operator's waiver the policy grants is accepted and reaches the workflow checked,
    closing the held review by its stay and marked granted, so it approves the held head
    instead of leaving the item to come back to escalated."""
    without_answers(api)
    item = "legacy-held-cut"
    hold = {"rule": policies.FIX_DIFF_RULE, "findings": [], "dropped": 2, "head": "a" * 40}
    held(api, item, "reviewing", {})
    connect = functools.partial(psycopg.connect, api.conninfo)
    stay = enter(connect, item, "decision", detail=hold)
    asked = {"state": "reviewing", "cause": "outcome", "outcome": "unanswered-after-fix"}
    enter(
        connect,
        item,
        "escalated",
        detail={"need": "a-different-answer", "question": {**asked, "detail": hold}},
    )
    body = {"answer": "waive", "reason": "the cut report holds nothing grave"}
    reply = api.ws("POST", f"/items/{item}/requests", "operator", body)
    assert reply.status == 202, reply.body
    assert api.signals is not None
    (_, payload), = api.signals.sent  # fmt: skip
    sent = payload["request"]
    assert sent["via"] == policies.CHECKED and sent["kind"] == policies.OTHER, sent
    assert sent["closes_held"] == stay and sent[GRANTED_HELD] is True, sent


@requires_postgres
@pytest.mark.parametrize("closing", ["waive", "accept-out-of-scope"])
def test_case2_an_operators_closing_of_a_cut_held_review_merges_on_a_table_listing_none(
    closing: str,
) -> None:
    """CASE 2 through the API and the item's workflow on an item whose table lists no answers
    (legacy-held-waiver-lost): the review of the fix's diff is held with its report cut and no
    security or data-loss finding seen (kind other). An operator's closing answer the policy
    grants is accepted and approves the held head: green checks merge it, with no further
    review and no return to escalated."""
    item = f"legacy-cut-{closing}"
    hold = {
        "rule": policies.FIX_DIFF_RULE,
        "head": B,
        "findings": [found("naming")],
        "dropped": 2,
    }
    script = {
        "checking": [{"outcome": "green", "detail": {"head": A}}],
        "reviewing": [
            review(A, found("naming")),
            {"outcome": "unanswered-after-fix", "detail": hold},
        ],
        "fixing": [{"outcome": "fixed", "detail": {"head": B}}],
        # The fix's head B is green before its review and again after the waiver. The merge
        # owner is the merge adapter's gate (MergeGate): it sends B, which no review approved,
        # to the review of its diff (T2), and merges only a stay authorizing B.
        "checking-after-fix": [green(B), green(B)],
    }
    ran = answered(item, script, send(item, closing), "merged", before=without_answers, gate=True)
    assert ran["reply"].status == 202, ran["reply"].body
    path = ran["path"]
    assert path[-1] == "merged", path
    # The waiver is what authorized the held head: the merge before it named no approval, the
    # one after it names B, after green checks on B.
    merges = [call for call in ran["calls"] if call["state"] == "merging"]
    assert [call["detail"][APPROVED] for call in merges] == [None, B], merges
    after_waiver = ran["calls"][ran["calls"].index(merges[0]) + 1 :]
    checked = [call["state"] for call in after_waiver].index("checking-after-fix")
    assert after_waiver[checked]["detail"]["head"] == B, after_waiver
    assert path.count("escalated") == 1 and path.count("reviewing") == 2, path
    after = path[path.index("escalated") + 1 :]
    assert "reviewing" not in after and "fixing" not in after, path
