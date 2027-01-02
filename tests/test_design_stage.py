"""Acceptance (SY-DEC-046, the design workflow; docs/decisions/design-workflow.md): a risky item
is routed by rule into design, then design review, then the change, before any build.

The user flow, end to end through the real kernel service, engine and ledger, the strict
GitHub and Kubernetes fakes and the real `sortyard-worker` entry point (tests/runtime_harness):
a project follows the default table with the design workflow (`follow: "design-stage"`); an
item whose spec declares a doctrine hold (`holds`, or a `Holds:` line) is given a read-only
design Job once it holds its slot; the design is held to one rule in one place and written onto
the item's spec; a read-only design review Job approves it; the build is briefed on the agreed
design, and the item merges. An item that holds no rule goes from `designing` to its build at
once, with no Job. A review that asks for a second revision, or for a doctrine rule, stops for a
person, the stop naming its phase and the rules held.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from typing import Any

import pytest

from sortyard.kernel import admission, policy, states
from sortyard.kernel.store import Items
from sortyard.lane.worker import DELIVERY_PERSON, outcome_of
from sortyard.services import worker as entry
from tests.api_harness import WS
from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, spec, world

DESIGN_TABLE = states.design_stage_text()
RISKY = {**spec(), "holds": ["R1"]}
DESIGN = {
    "rule": "A Job's environment holds exactly the credential resolved for its stage.",
    "place": "src/widget/env.py: environment()",
    "covers": ["the widget counts to ten with the resolved credential only"],
    "doctrine": ["R1"],
    "unchanged": ["the widget's reset"],
}
APPROVED = {"design-review": "approved", "checked": ["one rule, one place", "R1", "scope"]}
REVISE = {"design-review": "revise", "reason": "two places: env.py and job.py"}


def said(answer: dict[str, Any]) -> str:
    return "say:" + json.dumps(answer)


def each(*answers: dict[str, Any]) -> str:
    return "say-each:" + json.dumps([json.dumps(answer) for answer in answers])


def latest_spec(w: World, item: str) -> dict[str, Any]:
    return dict(Items(w.connect).spec(WS, item).spec)


def follow_design(w: World) -> None:
    body = {"follow": "design-stage", "reason": "risky items are designed first"}
    made = w.api.ws("POST", "/definitions/state-table/versions", "operator", body)
    assert made.status == 201, made.body


async def settle(w: World, service: Service) -> None:
    for _ in range(3):
        await service.run_pass()
        await w.turn()


def outcomes(w: World, item: str) -> list[Any]:
    return [event["facts"].get("outcome") for event in w.timeline(item)]


@requires_postgres
def test_a_risky_item_is_designed_reviewed_and_built_on_its_agreed_design(
    tmp_path: pathlib.Path,
) -> None:
    """The user flow: a risky item goes design -> design review -> change -> merged, with no
    hand action, under a project that follows the default with the design workflow."""

    async def scenario() -> None:
        actions = {"design": said({"design": DESIGN}), "design-review": said(APPROVED)}
        async with world(tmp_path, adopted=None, actions=actions, doctrine="R1. One place.") as w:
            follow_design(w)
            assert w.admit("RISKY-1", spec=RISKY).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get("RISKY-1") == "merged", "merged")
            finally:
                await service.kill()
            path = w.path("RISKY-1")
            assert path.index("designing") < path.index("design-review") < path.index("building")
            assert [b["mode"] for b in w.ran] == ["design", "design-review", "build", "review"]
            design_brief, review_brief, build_brief = w.ran[0], w.ran[1], w.ran[2]
            assert "Write this item's design" in design_brief["text"]
            assert "R1. One place." in design_brief["text"]  # the doctrine it is held to
            # The design review reads the design the stage wrote, with its round.
            assert review_brief["spec"]["design"]["rule"] == DESIGN["rule"]
            assert review_brief["spec"]["design"]["round"] == 1
            assert "One rule, one place" in review_brief["text"]
            # The build is briefed on the agreed design.
            assert build_brief["spec"]["design"]["place"] == DESIGN["place"]
            # Stamped by the review that approved it (its dispatch): only then is it "agreed".
            assert isinstance(build_brief["spec"]["design"]["approved"], int)
            assert "This item's design was agreed before its build" in build_brief["text"]
            assert latest_spec(w, "RISKY-1")["design"]["doctrine"] == ["R1"]
            w.verify()

    asyncio.run(scenario())


@requires_postgres
def test_an_item_that_holds_no_rule_passes_the_design_stage_with_no_job(
    tmp_path: pathlib.Path,
) -> None:
    async def scenario() -> None:
        async with world(tmp_path, adopted=DESIGN_TABLE) as w:
            assert w.admit("PLAIN-1", spec={**spec(), "holds": "none"}).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get("PLAIN-1") == "merged", "merged")
            finally:
                await service.kill()
            assert "designing" in w.path("PLAIN-1")
            assert "design-review" not in w.path("PLAIN-1")
            assert "not-risky" in outcomes(w, "PLAIN-1")
            assert [b["mode"] for b in w.ran] == ["build", "review"]

    asyncio.run(scenario())


@requires_postgres
def test_a_design_that_needs_a_doctrine_rule_goes_to_a_person(tmp_path: pathlib.Path) -> None:
    async def scenario() -> None:
        proposed = {
            "design-review": "to-doctrine",
            "rule": "A widget never reads a credential it was not given.",
            "reason": "no rule says so",
        }
        actions = {"design": said({"design": DESIGN}), "design-review": said(proposed)}
        async with world(tmp_path, adopted=DESIGN_TABLE, actions=actions) as w:
            assert w.admit("RISKY-3", spec=RISKY).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get("RISKY-3") == "escalated", "asked")
                await settle(w, service)
            finally:
                await service.kill()
            assert [b["mode"] for b in w.ran] == ["design", "design-review"]
            assert "to-doctrine" in outcomes(w, "RISKY-3")
            assert "building" not in w.path("RISKY-3")
            w.verify()

    asyncio.run(scenario())


@requires_postgres
def test_a_design_that_is_not_one_rule_in_one_place_goes_to_a_person(
    tmp_path: pathlib.Path,
) -> None:
    """A design that lists patches, names no place and leaves out a rule the item holds is never
    reviewed or built: the stage ends needs-direction."""

    async def scenario() -> None:
        patches = {"rule": "", "covers": ["patch env.py", "patch job.py"], "doctrine": []}
        actions = {"design": said({"design": patches})}
        async with world(tmp_path, adopted=DESIGN_TABLE, actions=actions) as w:
            assert w.admit("RISKY-4", spec=RISKY).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get("RISKY-4") == "escalated", "asked")
                await settle(w, service)
            finally:
                await service.kill()
            assert [b["mode"] for b in w.ran] == ["design"]
            assert "needs-direction" in outcomes(w, "RISKY-4")
            assert "design" not in latest_spec(w, "RISKY-4")
            w.verify()

    asyncio.run(scenario())


def test_what_is_risky_is_one_rule_the_declared_holds() -> None:
    held = admission.declared_holds
    assert held({"holds": ["R2", "R4"]}) == ["R2", "R4"]
    assert held({"holds": "R10"}) == ["R10"]
    assert held({"cases": ["CASE 1. x", "Holds: R1, R4 - credentials"]}) == ["R1", "R4"]
    assert held({"outcome": "- **Holds:** R2"}) == ["R2"]
    assert held({"cases": ["Holds: `R1`, `R4` - credentials"]}) == ["R1", "R4"]
    # Prose is not a hold, nor is none, nor a token that is not a rule, nor a written design.
    assert held({"outcome": "touches R2 indirectly"}) == []
    assert held({"holds": "none", "cases": ["Holds: none - no rule"]}) == []
    assert held({"holds": ["R11", "R2D2", "XR2"]}) == []
    assert held({"design": {"doctrine": ["R1"]}}) == []


def test_the_worker_reads_design_answers() -> None:
    head = "a" * 40
    small = entry._design_result("design", json.dumps({"design": DESIGN}), head)
    assert small == {"outcome": "designed", "head": head, "design": DESIGN}
    big = {**DESIGN, "covers": ["x" * 200 for _ in range(30)]}
    packed = entry._design_result("design", json.dumps({"design": big}), head)
    assert isinstance(packed, entry.Whole) and "design" not in packed
    asked = entry._design_result("design", json.dumps({"needs-direction": "which App?"}), head)
    assert asked == {"outcome": "needs-direction", "head": head, "reason": "which App?"}
    verdict = entry._design_result("design-review", json.dumps(REVISE), head)
    assert verdict == {"outcome": "revise", "head": head, "reason": REVISE["reason"]}
    # An approval says what it checked, or the kernel reads no outcome from it.
    head_line = {"outcome": "approved", "head": head}
    bare = outcome_of("design-review", json.dumps(head_line), 0.0)
    assert bare is None
    checked = outcome_of("design-review", json.dumps({**head_line, "checked": ["R1"]}), 0.0)
    assert checked is not None and checked["detail"]["phase"] == "design-review"
    for mode, answer in (("design", "no json"), ("design-review", json.dumps({"x": 1}))):
        with pytest.raises(entry.WorkerError):
            entry._design_result(mode, answer, head)


class _Launched:
    """A launcher as the design stage's guards see it: the item's spec of now, and what the
    stage writes; nothing reaches a cluster."""

    def __init__(self, spec: dict[str, Any]) -> None:
        self.spec: dict[str, Any] = spec
        self.written: list[dict[str, Any]] = []

    def launcher(self) -> Any:
        from sortyard.lane.worker import Launcher, Work, WorkerConfig
        from tests.worker_harness import LANE

        def write(tenant: str, item: str, design: Any, based_on: Any) -> int | None:
            if dict(based_on) != self.spec:
                return None  # as admission.designed: never over a changed spec
            self.spec = {**self.spec, "design": dict(design)}
            self.written.append(dict(design))
            return len(self.written) + 1

        agents = {"build": ["b"], "fix": ["f"], "review": ["r"], "design": ["d"]}
        launcher = Launcher(
            jobs=None,  # type: ignore[arg-type]
            lookup=lambda tenant, item: Work(LANE, "walwarden/app", self.spec),
            tokens=lambda repository, permissions: "token",
            config=WorkerConfig(agents=agents),
            choose=lambda tenant, mode: ("codex", "", None),
            write_design=write,
        )
        launcher._closed = lambda tenant, item, dispatch: False  # type: ignore[method-assign]
        return launcher


def _stay(state: str = "designing", dispatch: int = 2) -> dict[str, Any]:
    return {"tenant": "acme", "item": "RISKY", "state": state, "dispatch": dispatch}


async def _unagreed(w: World, service: Service, item: str) -> None:
    """Drive `item` to the person's stop its one revision round ends on (unagreed)."""
    assert w.admit(item, spec=RISKY).status == 201
    await drive(w, service, lambda: w.states().get(item) == "escalated", "asked")
    assert "unagreed" in outcomes(w, item)


def _decided(w: World, item: str, answer: str) -> dict[str, Any]:
    """The facts of the decision that took a person's `answer`, as the item's timeline shows."""
    found = [
        event
        for event in w.timeline(item)
        if json.dumps(event).count(f'"answer": "{answer}"') and event["transition"]["from"]
    ]
    assert found, w.timeline(item)
    return dict(found[-1])


@requires_postgres
@pytest.mark.parametrize("table", [DESIGN_TABLE], ids=["table"])
def test_a_person_directs_an_unagreed_design_back_to_its_designer(
    tmp_path: pathlib.Path, table: str
) -> None:
    """CASE 1 (user flow): an item stopped unagreed in design-review takes a person's direct
    with a reason: it goes back to designing (not to its review), the design's rounds start
    again, and the designer's brief carries the person's words as direction. The new design is
    reviewed, agreed, built and merged."""

    async def scenario() -> None:
        second = {**DESIGN, "place": "src/widget/job.py: job()"}
        third = {**DESIGN, "place": "src/widget/env.py: environment() and nothing else"}
        actions = {
            "design": each({"design": DESIGN}, {"design": second}, {"design": third}),
            "design-review": each(REVISE, REVISE, APPROVED),
        }
        said = "Keep the rule in env.py alone; job.py only calls it."
        async with world(tmp_path, adopted=table, actions=actions) as w:
            service = Service(w)
            try:
                await _unagreed(w, service, "RISKY-7")
                sent = {"answer": "direct", "reason": said}
                reply = w.api.ws("POST", "/items/RISKY-7/requests", "operator", sent)
                assert reply.status in (200, 201, 202), reply.body
                await drive(w, service, lambda: w.states().get("RISKY-7") == "merged", "merged")
            finally:
                await service.kill()
            modes = [b["mode"] for b in w.ran]
            assert modes == ["design", "design-review"] * 3 + ["build", "review"], modes
            path = w.path("RISKY-7")
            after = path[path.index("escalated") :]
            # Back to the designer, not to a review of the same design.
            assert next(s for s in after if s in ("designing", "design-review")) == "designing"
            directed = w.ran[4]
            assert "A person's direction for this design" in directed["text"]
            assert json.dumps(said) in directed["text"]
            # Under the spec and the doctrine, as data: after both, never in the spec.
            assert directed["text"].index(said) > directed["text"].index("The item's spec:")
            assert said not in json.dumps(directed["spec"])
            # The rounds start again: the directed design is round 1, reviewed as such.
            assert w.ran[5]["spec"]["design"]["round"] == 1
            assert latest_spec(w, "RISKY-7")["design"]["place"] == third["place"]
            decided = _decided(w, "RISKY-7", "direct")
            assert "designing again" in json.dumps(decided)
            w.verify()

    asyncio.run(scenario())


# sy-design-routing-narrow (I148): only credential and sandbox holds (R1, R2, R3, R10) go
# through the design workflow; a second unagreed design review ends the loop for a person.


@requires_postgres
@pytest.mark.parametrize("holds", [["R4", "R9"]])
def test_an_item_holding_only_evidence_rules_skips_design_and_builds(
    tmp_path: pathlib.Path, holds: Any
) -> None:
    """CASE 1: an item holding only R4/R9 goes from `designing` straight to its build, no
    design Job, the rules it holds in its brief."""

    async def scenario() -> None:
        actions = {"design": said({"design": DESIGN}), "design-review": said(APPROVED)}
        held = {"holds": holds} if isinstance(holds, list) else {"cases": [holds]}
        doctrine = "R4. Collect before delete. R9. No finding is dropped."
        async with world(tmp_path, adopted=DESIGN_TABLE, actions=actions, doctrine=doctrine) as w:
            assert w.admit("EVID-1", spec={**spec(), **held}).status == 201
            service = Service(w)
            try:
                # Ends at the first design Job too: without the narrow routing, one fails at once
                # rather than waiting out the drive's deadline.
                await drive(w, service, lambda: _merged_or_designed(w, "EVID-1"), "merged")
            finally:
                await service.kill()
            assert "design-review" not in w.path("EVID-1")
            assert "not-risky" in outcomes(w, "EVID-1")
            assert [b["mode"] for b in w.ran] == ["build", "review"]
            # The build is held to the rules in its brief: the doctrine, and the spec's holds.
            assert doctrine in w.ran[0]["text"]
            assert "R9" in json.dumps(w.ran[0]["spec"])

    asyncio.run(scenario())


@requires_postgres
@pytest.mark.parametrize("holds", [["R4", "R1"], ["R10"]])
def test_an_item_holding_a_credential_or_sandbox_rule_goes_to_design(
    tmp_path: pathlib.Path, holds: list[str]
) -> None:
    """CASE 2: an item holding R1 (or R2, R3, R10, with any other rule) is designed first."""

    async def scenario() -> None:
        design = {**DESIGN, "doctrine": holds}
        actions = {"design": said({"design": design}), "design-review": said(APPROVED)}
        async with world(tmp_path, adopted=DESIGN_TABLE, actions=actions) as w:
            assert w.admit("CRED-1", spec={**spec(), "holds": holds}).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get("CRED-1") == "merged", "merged")
            finally:
                await service.kill()
            assert [b["mode"] for b in w.ran] == ["design", "design-review", "build", "review"]

    asyncio.run(scenario())


def _merged_or_designed(w: Any, item: str) -> bool:
    return w.states().get(item) == "merged" or any(b["mode"] == "design" for b in w.ran)


def _asked_or_third_round(w: Any, item: str) -> bool:
    modes = [b["mode"] for b in w.ran]
    return w.states().get(item) == "escalated" or modes.count("design") >= 3 or "build" in modes


#: A decision policy that would answer an unagreed design itself, sending it round again.
LOOPING_POLICY = (
    policy.shipped_text()
    + '\n[[rules]]\noutcome = "unagreed"\nanswer = "direct"\nreverse = "a person sends it back"\n'
)


@requires_postgres
def test_a_second_unagreed_review_stops_for_a_person_with_both_reviews(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 3: under a decision policy adopted to answer `unagreed` by itself, the second
    unagreed design review still stops for a person, once, with the ordinary unagreed-design
    question; no third design round runs, and the stop is a design disagreement, not a pipeline
    fault."""

    async def scenario() -> None:
        first = {"design-review": "revise", "reason": "two places: env.py and job.py"}
        second = {"design-review": "revise", "reason": "still two places"}
        actions = {
            "design": each({"design": DESIGN}, {"design": DESIGN}, {"design": DESIGN}),
            "design-review": each(first, second, first),
        }
        async with world(tmp_path, adopted=DESIGN_TABLE, actions=actions) as w:
            body = {"text": LOOPING_POLICY, "reason": "a policy that would loop"}
            made = w.api.ws("POST", "/definitions/decision-policy/versions", "operator", body)
            assert made.status == 201, made.body
            assert w.admit("LOOP-1", spec=RISKY).status == 201
            service = Service(w)
            try:
                # Ends at a third design round or a build too: either fails at once.
                await drive(w, service, lambda: _asked_or_third_round(w, "LOOP-1"), "asked")
                for _ in range(3):
                    await settle(w, service)
            finally:
                await service.kill()
            assert [b["mode"] for b in w.ran] == ["design", "design-review"] * 2
            assert w.states()["LOOP-1"] == "escalated"
            assert outcomes(w, "LOOP-1").count("unagreed") == 1
            # The review's stay closes as a design disagreement, not a fault of the pipeline.
            assert "pipeline" not in json.dumps(w.timeline("LOOP-1"))
            # The second review's run, as GET /items/{item}/runs serves it, closes naming the
            # design disagreement it stopped on, never a fault of the pipeline (review run 8,
            # finding 5: a person-only unagreed was recorded as an unreadable result).
            runs = w.api.ws("GET", "/items/LOOP-1/runs", "viewer")
            assert runs.status == 200, runs.body
            reviews = [r for r in runs.body["items"] if r["state"] == "design-review"]
            assert len(reviews) == 2 and all(r["left_at"] for r in reviews)
            last = reviews[-1]["detail"]
            assert last.get("cause") == "design-disagreement", last
            assert last.get("waiting") == "design-disagreement" and "fault" not in last
            assert all(r["detail"].get("fault") != "pipeline" for r in runs.body["items"])
            w.verify()

    asyncio.run(scenario())


def test_the_rounds_are_counted_from_the_items_history_not_the_designs_own_round() -> None:
    """A capacity wait, or a designer dispatched again, writes a design whose own round starts
    at one: the item's history (the reviews that asked for a revision since its last build or
    direct) still counts the first disagreement, so the second stops for a person."""
    launched = _Launched(dict(RISKY))
    launcher = launched.launcher()
    launcher._design_revisions = lambda tenant, item: [3]
    designed = {"head": "a" * 40, "phase": "designing", "design": DESIGN}
    launcher._design_stop(_stay("designing", 6), "job", {"outcome": "designed", "detail": designed})
    assert launched.written[-1]["round"] == 2
    launched.spec = {**launched.spec, "design": {**DESIGN, "round": 1, "dispatch": 6}}  # reset
    revise = {"outcome": "revise", "detail": {"head": "a" * 40, "reason": "the second objection"}}
    stop = launcher._design_stop(_stay("design-review", 7), "job", revise)
    assert stop["outcome"] == "unagreed" and stop["detail"]["person_only"] is True
    assert stop["detail"]["person_stop"] == "design-disagreement"
    assert stop["detail"]["reason"] == "the second objection"  # the ordinary question


# The non-code stage (sy-noncode-delivery-jobs): a marked item's draft and delivery review Jobs
# run on the design Jobs' launch path, through the real kernel, engine, ledger and worker entry
# point against the strict fakes.
NONCODE = {
    "outcome": "a memo that answers the owner's question",
    "workflow": "noncode",
    "runner": "platform",
    "acceptance": [{"name": "the memo answers the question", "test": "artifact:memo"}],
}
MEMO = {"artifact": "memo", "text": "The answer is ten."}
ACCEPTED = {"delivery-review": "accepted"}
REVISE_MEMO = {"delivery-review": "revise", "reason": "say why ten"}
REF_WRITES = ("git/create-ref", "git/delete-ref", "git/update-ref", "pulls/create", "pulls/merge")


def follow_noncode(w: World) -> None:
    body = {"follow": "noncode-stage", "reason": "non-code work is drafted and delivered"}
    made = w.api.ws("POST", "/definitions/state-table/versions", "operator", body)
    assert made.status == 201, made.body


def _code_untouched(w: World) -> None:
    """No build or fix Job, no push, no pull request, no ref written, nothing merged."""
    assert not {"build", "fix", "review"} & {b["mode"] for b in w.ran}
    assert [s for s in w.fake.requests if s.operation in REF_WRITES] == []
    assert not w.repo.pulls
    assert not w.fake.seen("checks/list-for-ref") and not w.fake.seen("checks/get")


@requires_postgres
def test_a_noncode_item_is_drafted_reviewed_and_delivered(tmp_path: pathlib.Path) -> None:
    """CASE 3, 4, 5, 14: a marked item gets a read-only draft Job whose deliverable the item's
    spec then carries, a read-only delivery review Job that accepts it (the acceptance stamp),
    and it ends delivered with nothing built, pushed or merged; its slot then goes to the next
    item on the lane."""

    async def scenario() -> None:
        actions = {"draft": said({"deliverable": MEMO}), "delivery-review": said(ACCEPTED)}
        async with world(tmp_path, adopted=None, actions=actions) as w:
            follow_noncode(w)
            w.held.update({"MEMO-1:delivery-review", "MEMO-2", "MEMO-3"})
            assert w.admit("MEMO-1", spec=NONCODE).status == 201
            assert w.admit("MEMO-2", spec=NONCODE).status == 201
            service = Service(w)
            try:
                await drive(
                    w, service, lambda: w.states().get("MEMO-1") == "delivery-review", "review"
                )
                await drive(w, service, lambda: w.states().get("MEMO-2") == "drafting", "MEMO-2")
                assert w.admit("MEMO-3", spec=NONCODE).status == 201
                await settle(w, service)
                # CASE 4: both of the lane's two slots are held, by a delivery review and a
                # draft: the third item waits for one.
                waiting = w.states().get("MEMO-3")
                assert waiting not in ("drafting", "delivery-review"), waiting
                w.held.discard("MEMO-1:delivery-review")
                await drive(w, service, lambda: w.states().get("MEMO-1") == "delivered", "done")
                # The delivered item's slot is free, and the queued item is dispatched.
                await drive(
                    w, service, lambda: w.states().get("MEMO-3") == "drafting", "the next item"
                )
                await settle(w, service)
            finally:
                await service.kill()
            path = w.path("MEMO-1")
            assert path.index("drafting") < path.index("delivery-review") < path.index("delivered")
            assert [b["mode"] for b in w.ran] == ["draft", "delivery-review"]
            draft_brief, review_brief = w.ran
            assert "Write this item's deliverable" in draft_brief["text"]
            assert review_brief["spec"]["deliverable"]["text"] == MEMO["text"]
            got = w.api.ws("GET", "/items/MEMO-1", "viewer").body
            assert (got["state"], got["state_kind"]) == ("delivered", "terminal"), got
            # The delivered terminal's lifecycle is delivered (the table's own record).
            table = states.load(states.noncode_stage_text())
            assert table.states["delivered"].lifecycle == "delivered"
            deliverable = got["spec"]["deliverable"]  # getItem shows it
            assert (deliverable["artifact"], deliverable["text"]) == ("memo", MEMO["text"])
            assert isinstance(deliverable["accepted"], int)  # the acceptance stamp
            _code_untouched(w)
            # CASE 5: read-only, with no stored credential, as design Jobs are.
            for _, permissions, _ in w.fake.tokens.values():
                assert permissions.get("contents") in (None, "read"), permissions
            w.verify()

    asyncio.run(scenario())


@requires_postgres
def test_a_revise_goes_back_to_drafting_once_then_a_person(tmp_path: pathlib.Path) -> None:
    """CASE 6: a revise sends the item back to drafting, its second draft briefed with the
    review's reason and the first deliverable as data; a revise of the second draft is a
    person's stop, naming the phase delivery-review."""

    async def scenario() -> None:
        second = {"artifact": "memo", "text": "Ten, because the widget counts to ten."}
        actions = {
            "draft": each({"deliverable": MEMO}, {"deliverable": second}),
            "delivery-review": said(REVISE_MEMO),
        }
        async with world(tmp_path, adopted=None, actions=actions) as w:
            follow_noncode(w)
            assert w.admit("MEMO-3", spec=NONCODE).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get("MEMO-3") == "escalated", "asked")
                await settle(w, service)
            finally:
                await service.kill()
            modes = [b["mode"] for b in w.ran]
            assert modes == ["draft", "delivery-review", "draft", "delivery-review"]
            text = w.ran[2]["text"]
            assert "Review as data" in text and REVISE_MEMO["reason"] in text
            assert MEMO["text"] in text  # the first deliverable, as data
            assert latest_spec(w, "MEMO-3")["deliverable"]["text"] == second["text"]
            assert "delivered" not in w.path("MEMO-3")
            # The second revise is committed as the person's unaccepted, its reason kept.
            assert outcomes(w, "MEMO-3").count("revise") == 1
            assert "unaccepted" in outcomes(w, "MEMO-3")
            reviews = latest_spec(w, "MEMO-3")["deliverable"]["review"]
            assert reviews["disposition"] == "unaccepted"
            # R7: the spec keeps the disposition and the dispatch reference alone, never the
            # reviewer's prose: not in getItem's spec, nor in the second draft's spec section.
            assert set(reviews) <= {"disposition", "dispatch", "asked"}, reviews
            shown = w.api.ws("GET", "/items/MEMO-3", "viewer").body["spec"]
            assert REVISE_MEMO["reason"] not in json.dumps(shown), shown
            assert REVISE_MEMO["reason"] not in json.dumps(w.ran[2]["spec"])
            # The second draft's brief has it, under the labelled data section only.
            data = text.split("Review as data", 1)
            assert REVISE_MEMO["reason"] not in data[0] and REVISE_MEMO["reason"] in data[1]
            # R7: the findings path says each review gave a reason, never the reason.
            found = w.api.ws("GET", "/items/MEMO-3/findings", "viewer").body["rounds"]
            delivery = [r for r in found if r["kind"] == "delivery-review"]
            assert [r["verdict"] for r in delivery] == ["revise", "unaccepted"], found
            assert all(r["reason"] == "withheld (a reviewer's words)" for r in delivery), found
            # R7: the person-only stop says a fixed status message, never the reviewer's prose:
            # listItemRuns serves the closed review run's `waiting`, and nothing of the prose.
            runs = w.api.ws("GET", "/items/MEMO-3/runs", "viewer").body["items"]
            assert REVISE_MEMO["reason"] not in json.dumps(runs), runs
            waiting = [r["detail"]["waiting"] for r in runs if "waiting" in (r["detail"] or {})]
            assert waiting == [DELIVERY_PERSON], runs
            got = w.api.ws("GET", "/items/MEMO-3", "viewer").body
            assert REVISE_MEMO["reason"] not in json.dumps(got), got
            assert got["stop"]["phase"] == "delivery-review", got["stop"]
            assert set(got["question"]["answers"]) <= {"continue", "withdraw", "wait", "escalate"}
            _code_untouched(w)

    asyncio.run(scenario())


def test_a_draft_that_fits_only_before_its_brief_digest_is_framed_whole() -> None:
    """R9 (draft-truncated-at-final-pack): a draft that fit the message before `ran` and its
    brief digest were added is named by its whole one's digest on the final message, never cut
    by `_fit`: the deliverable the launcher reads back is the whole one."""
    head = "a" * 40
    for size in range(2600, 2900, 25):
        memo = {"artifact": "memo", "text": "y" * size}
        result = entry._noncode_result("draft", json.dumps({"deliverable": memo}), head)
        ran = {**result, "ran": True, "brief": "b" * 64}  # as `push` adds them
        if isinstance(result, entry.Whole):
            ran = entry.Whole(ran, result.whole)
        final = entry._framed(ran)
        _, text = entry._packed(final)
        sent = json.loads(text)
        if "deliverable" in sent:
            assert sent["deliverable"] == memo, size  # inline only when whole
        else:
            assert isinstance(final, entry.Whole) and final.whole["deliverable"] == memo
            assert sent["full"]["sha256"] == entry.full_digest(final.whole), size
            assert sent["brief"] == "b" * 64 and sent["ran"] is True


def test_a_draft_whose_whole_deliverable_cannot_be_read_is_a_persons() -> None:
    """CASE 10, R9: a draft whose message names its whole deliverable's digest, which cannot be
    read back from the kept log, writes nothing and is a person's needs-direction, marked
    person-only so no policy answers it."""
    from sortyard.lane.worker import Launcher, Work, WorkerConfig
    from tests.worker_harness import LANE

    written: list[Any] = []

    def write(*args: Any) -> int:
        written.append(args)
        return 2

    launcher = Launcher(
        jobs=type("Jobs", (), {"get": lambda self, name: None})(),
        lookup=lambda tenant, item: Work(LANE, "walwarden/app", dict(NONCODE)),
        tokens=lambda repository, permissions: "token",
        config=WorkerConfig(agents={"build": ["b"], "fix": ["f"], "review": ["r"], "draft": ["d"]}),
        choose=lambda tenant, mode: ("codex", "", None),
        write_deliverable=write,
    )
    launcher._closed = lambda tenant, item, dispatch: False  # type: ignore[method-assign]
    whole = {"outcome": "drafted", "detail": {"head": "a" * 40, "full": {"sha256": "d" * 64}}}
    got = launcher._noncode_stop(_stay("drafting", 2), "job", whole)
    assert got is not None and got["outcome"] == "needs-direction", got
    assert got["detail"]["person_only"] is True and got["detail"]["phase"] == "drafting"
    assert "could not be read" in got["detail"]["reason"]
    assert written == []
