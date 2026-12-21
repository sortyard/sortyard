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
person, the stop naming its phase and the rules held. A project that does not follow it sees no
change: the same risky item is built at once.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import re
from typing import Any

import pytest

from sortyard import definitions
from sortyard.api.handlers import DELIVERY_LOG_WITHHELD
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
def test_one_revision_round_then_a_person(tmp_path: pathlib.Path) -> None:
    """The review asks for a revision: the designer writes the design again, told why; a review
    that asks again stops for a person (unagreed), naming its phase and the rules held, and
    nothing is built."""

    async def scenario() -> None:
        second = {**DESIGN, "place": "src/widget/job.py: job()"}
        actions = {
            "design": each({"design": DESIGN}, {"design": second}),
            "design-review": said(REVISE),
        }
        async with world(tmp_path, adopted=DESIGN_TABLE, actions=actions) as w:
            assert w.admit("RISKY-2", spec=RISKY).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get("RISKY-2") == "escalated", "asked")
                await settle(w, service)
            finally:
                await service.kill()
            modes = [b["mode"] for b in w.ran]
            assert modes == ["design", "design-review", "design", "design-review"]
            assert REVISE["reason"] in w.ran[2]["text"]  # the second design is told why
            written = latest_spec(w, "RISKY-2")["design"]
            assert {k: written[k] for k in second} == second and written["round"] == 2
            assert "building" not in w.path("RISKY-2")
            stops = [e for e in w.timeline("RISKY-2") if e["facts"].get("outcome") == "unagreed"]
            assert stops, outcomes(w, "RISKY-2")
            # The stop names its phase, the workflow version and the rules the item holds.
            got = w.api.ws("GET", "/items/RISKY-2", "viewer").body
            assert got["stop"]["phase"] == "design-review"
            assert got["stop"]["workflow"]["table"]["version"] == 1
            asked = got["detail"]["question"]["detail"]
            assert (asked["phase"], asked["holds"], asked["rounds"]) == ("design-review", ["R1"], 2)
            w.verify()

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


@requires_postgres
def test_a_project_that_does_not_follow_it_sees_no_change(tmp_path: pathlib.Path) -> None:
    """The base: under the shipped table the same risky item is admitted and built at once."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None) as w:
            assert w.admit("RISKY-5", spec=RISKY).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get("RISKY-5") == "merged", "merged")
            finally:
                await service.kill()
            assert "designing" not in w.path("RISKY-5")
            assert [b["mode"] for b in w.ran] == ["build", "review"]
            resolved = w.api.ws("GET", "/definitions/state-table", "viewer").body
            assert "[states.designing]" not in resolved["text"]
            # A spec's design is the design workflow's alone: a caller never gives one.
            given = w.admit("RISKY-6", spec={**RISKY, "design": DESIGN})
            assert given.status == 422 and "reserved-design" in json.dumps(given.body)

    asyncio.run(scenario())


def test_the_design_table_passes_the_definitions_check_and_routes_risky_items() -> None:
    errors, record = definitions.check("state-table", DESIGN_TABLE)
    assert errors == [] and record is not None
    table = states.load(DESIGN_TABLE)
    assert table.state("admitted").next == {"dispatched": "designing"}
    assert table.state("designing").owner == admission.DESIGNER_OWNER
    assert table.state("design-review").next["approved"] == "building"
    assert table.state("decision").answers["to-doctrine"] == ("continue", "withdraw", "wait")
    assert admission.designs_risky(table)
    assert not admission.designs_risky(states.shipped())
    assert not admission.takes_asks(table)
    with pytest.raises(ValueError):
        states.design_stage_text(DESIGN_TABLE)  # put in once
    followed = definitions.followed("state-table", definitions.FOLLOW_DESIGN_STAGE)
    assert followed.text == DESIGN_TABLE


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


def test_a_design_is_held_to_one_rule_in_one_place() -> None:
    assert admission.design_reasons(DESIGN, ["R1"]) == []
    reasons = admission.design_reasons({**DESIGN, "rule": " ", "unchanged": []}, ["R1"])
    assert [r.split(":")[0] for r in reasons] == ["no-rule", "no-unchanged"]
    assert any(r.startswith("unheld-rule") for r in admission.design_reasons(DESIGN, ["R4"]))
    odd = admission.design_reasons({**DESIGN, "doctrine": ["R1", "R11"]}, [])
    assert any(r.startswith("bad-doctrine") for r in odd)
    assert admission.design_reasons(["not", "an", "object"], []) != []
    for oversized in ({**DESIGN, "rule": "a\x00b"}, {**DESIGN, "covers": ["x"] * 41}):
        reasons = admission.design_reasons(oversized, ["R1"])
        assert any(r.startswith("oversized-design") for r in reasons)
    assert admission.reserved_reasons({"design": {}}) != []
    assert admission.reserved_reasons(spec()) == []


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


def test_the_designer_routes_by_the_declared_holds_alone() -> None:
    launcher = _Launched({**spec(), "holds": "none"}).launcher()
    passed = launcher.design({**_stay(), "detail": {}})
    assert passed == {"outcome": "not-risky", "detail": {"phase": "designing", "holds": []}}


def test_a_design_is_written_once_with_its_round_and_a_second_revise_is_a_persons() -> None:
    launched = _Launched(dict(RISKY))
    launcher = launched.launcher()
    detail = {"head": "a" * 40, "phase": "designing", "design": DESIGN}
    reply = {"outcome": "designed", "detail": detail}
    first = launcher._design_stop(_stay(), "job", reply)
    again = launcher._design_stop(_stay(), "job", reply)  # the same result looked at again
    assert first["outcome"] == again["outcome"] == "designed"
    assert first["detail"]["holds"] == ["R1"] and first["detail"]["round"] == 1
    assert len(launched.written) == 1
    revise = {"outcome": "revise", "detail": {"head": "a" * 40, "reason": "two places"}}
    assert launcher._design_stop(_stay("design-review", 3), "job", revise)["outcome"] == "revise"
    launcher._design_stop(_stay("designing", 4), "job", reply)  # the revised design: round 2
    assert launched.written[-1]["round"] == 2
    stop = launcher._design_stop(_stay("design-review", 5), "job", revise)
    assert stop["outcome"] == "unagreed"
    # An approval is stamped on the design it approved, once.
    approved: dict[str, Any] = {"head": "a" * 40, "checked": ["R1"]}
    approval = {"outcome": "approved", "detail": approved}
    for _ in range(2):
        assert launcher._design_stop(_stay("design-review", 7), "job", approval) == {
            **approval,
            "detail": {**approved, "holds": ["R1"]},
        }
    assert launched.written[-1]["approved"] == 7 and len(launched.written) == 3
    assert stop["detail"]["holds"] == ["R1"] and stop["detail"]["rounds"] == 2


def test_the_rounds_start_again_after_a_follow_up_to_a_direct() -> None:
    """A direct on an unagreed design, then the designer asks for more direction and a person
    answers continue (whose detail replaces the direct's): the replacement design is still the
    first of new rounds, so its first revise goes back to the designer, not to a person."""
    launched = _Launched(dict(RISKY))
    launcher = launched.launcher()
    reply = {"outcome": "designed", "detail": {"head": "a" * 40, "design": DESIGN}}
    revise = {"outcome": "revise", "detail": {"head": "a" * 40, "reason": "two places"}}
    launcher._design_stop(_stay("designing", 2), "job", reply)
    launcher._design_stop(_stay("design-review", 3), "job", revise)
    launcher._design_stop(_stay("designing", 4), "job", reply)
    assert launcher._design_stop(_stay("design-review", 5), "job", revise)["outcome"] == "unagreed"
    asked = {"outcome": "needs-direction", "detail": {"head": "a" * 40, "reason": "which?"}}
    directed = {**_stay("designing", 6), "detail": {"answered": {"answer": "direct"}}}
    assert launcher._design_stop(directed, "job", asked)["outcome"] == "needs-direction"
    followed = {**_stay("designing", 7), "detail": {"answered": {"answer": "continue"}}}
    launcher._design_stop(followed, "job", reply)
    assert launched.written[-1]["round"] == 1
    assert launcher._design_stop(_stay("design-review", 8), "job", revise)["outcome"] == "revise"
    launcher._design_stop(_stay("designing", 9), "job", reply)
    assert launched.written[-1]["round"] == 2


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


#: The design workflow as an item pinned it before `direct` on unagreed: its unagreed stop
#: lists continue, withdraw and wait alone.
PINNED_BEFORE = DESIGN_TABLE.replace(
    'unagreed = ["continue", "direct", "withdraw", "wait"]',
    'unagreed = ["continue", "withdraw", "wait"]',
)


def test_an_unagreed_stop_pinned_before_direct_takes_it_its_pin_unchanged() -> None:
    assert PINNED_BEFORE != DESIGN_TABLE
    pinned = states.load(PINNED_BEFORE)
    decider = next(s for s in pinned.states.values() if s.decision)
    assert "direct" not in decider.answers["unagreed"]
    offered = states.decision_answers(pinned)
    assert offered["unagreed"] == ("continue", "withdraw", "wait", "direct")
    # The other causes are as pinned; a table without the design workflow, as it lists.
    assert offered["needs-direction"] == tuple(decider.answers["needs-direction"])
    shipped = states.shipped()
    plain = next(s for s in shipped.states.values() if s.decision)
    assert states.decision_answers(shipped) == {k: tuple(v) for k, v in plain.answers.items()}


@requires_postgres
@pytest.mark.parametrize("table", [DESIGN_TABLE, PINNED_BEFORE], ids=["table", "pinned-before"])
def test_a_person_directs_an_unagreed_design_back_to_its_designer(
    tmp_path: pathlib.Path, table: str
) -> None:
    """CASE 1 (user flow): an item stopped unagreed in design-review takes a person's direct
    with a reason: it goes back to designing (not to its review), the design's rounds start
    again, and the designer's brief carries the person's words as direction. The new design is
    reviewed, agreed, built and merged. So too an item pinned before its unagreed stop listed
    direct (its pinned workflow otherwise as it was)."""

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


@requires_postgres
def test_continue_on_an_unagreed_design_reviews_the_same_design_again(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 2: continue on unagreed keeps today's behaviour, a new design review of the same
    design, and the decision record says so."""

    async def scenario() -> None:
        second = {**DESIGN, "place": "src/widget/job.py: job()"}
        actions = {
            "design": each({"design": DESIGN}, {"design": second}),
            "design-review": each(REVISE, REVISE, APPROVED),
        }
        async with world(tmp_path, adopted=DESIGN_TABLE, actions=actions) as w:
            service = Service(w)
            try:
                await _unagreed(w, service, "RISKY-8")
                sent = {"answer": "continue", "reason": "review it again"}
                reply = w.api.ws("POST", "/items/RISKY-8/requests", "operator", sent)
                assert reply.status in (200, 201, 202), reply.body
                await drive(w, service, lambda: w.states().get("RISKY-8") == "merged", "merged")
            finally:
                await service.kill()
            modes = [b["mode"] for b in w.ran]
            assert modes == ["design", "design-review"] * 2 + ["design-review", "build", "review"]
            again = w.ran[4]
            assert again["spec"]["design"]["place"] == second["place"]
            assert again["spec"]["design"]["round"] == 2
            decided = _decided(w, "RISKY-8", "continue")
            assert "design-review again, of the same design" in json.dumps(decided)
            w.verify()

    asyncio.run(scenario())


# sy-design-routing-narrow (I148): only credential and sandbox holds (R1, R2, R3, R10) go
# through the design workflow; a second unagreed design review ends the loop for a person.


@requires_postgres
@pytest.mark.parametrize("holds", [["R4", "R9"], "Holds: R4, R9"])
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
@pytest.mark.parametrize("holds", [["R1"], ["R4", "R1"], ["R10"]])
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


def test_a_repeat_finding_on_an_item_no_design_is_for_stops_for_a_person() -> None:
    """A finding that survived its fix rounds on an item holding only R4/R9 launches no design
    Job: it stops for a person, person-only, with the repeated finding kept."""
    launcher = _Launched({**spec(), "holds": ["R4", "R9"]}).launcher()
    launcher.launch = lambda call: pytest.fail("no design Job for an R4/R9-only item")
    found = [{"key": "k1", "kind": "other", "text": "the same finding"}]
    detail = {"rule": "repeat-finding", "findings": found, "history": [{"key": "k1"}]}
    stop = launcher.design({**_stay(), "detail": detail})
    assert stop["outcome"] == "needs-direction"
    assert stop["detail"]["person_only"] is True
    assert stop["detail"]["person_stop"] == "repeat-finding"
    assert stop["detail"]["findings"] == found and stop["detail"]["rule"] == "repeat-finding"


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


def auto_continue(w: World) -> None:
    """A pinned policy that answers a draft's needs-direction with continue (a fresh draft) on
    its own: only the person-only mark (R9) keeps an unreadable draft from it."""
    rule = '[[rules]]\nstate = "drafting"\ncause = "outcome"\noutcome = "needs-direction"\n'
    rule += 'answer = "continue"\nreverse = "Withdraw the item."\n'
    text = policy.shipped_text() + "\n" + rule
    made = w.api.ws("POST", "/definitions/decision-policy/versions", "operator", {"text": text})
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
            # R7: the reviewer's prose is read through the item's findings path.
            found = w.api.ws("GET", "/items/MEMO-3/findings", "viewer").body["rounds"]
            delivery = [r for r in found if r["kind"] == "delivery-review"]
            assert [r["verdict"] for r in delivery] == ["revise", "unaccepted"], found
            assert all(REVISE_MEMO["reason"] in r["reason"] for r in delivery)
            # R7: the person-only stop says a fixed status message, never the reviewer's prose:
            # listItemRuns serves the closed review run's `waiting`, and nothing of the prose.
            runs = w.api.ws("GET", "/items/MEMO-3/runs", "viewer").body["items"]
            assert REVISE_MEMO["reason"] not in json.dumps(runs), runs
            waiting = [r["detail"]["waiting"] for r in runs if "waiting" in (r["detail"] or {})]
            assert waiting == [DELIVERY_PERSON], runs
            # R7: nor through the delivery review Jobs' kept logs (getItemLog), whose lines are
            # collected whole and shown as withheld.
            for dispatch in {r["dispatch"] for r in runs if r["state"] == "delivery-review"}:
                path = f"/items/MEMO-3/log?dispatch={dispatch}"
                log = w.api.ws("GET", path, "viewer").body
                assert REVISE_MEMO["reason"] not in json.dumps(log), log
                assert {line["text"] for line in log["lines"]} <= {DELIVERY_LOG_WITHHELD}, log
            got = w.api.ws("GET", "/items/MEMO-3", "viewer").body
            assert REVISE_MEMO["reason"] not in json.dumps(got), got
            assert got["stop"]["phase"] == "delivery-review", got["stop"]
            assert set(got["question"]["answers"]) <= {"continue", "withdraw", "wait", "escalate"}
            _code_untouched(w)

    asyncio.run(scenario())


@requires_postgres
def test_a_deliverable_over_its_bound_is_not_written(tmp_path: pathlib.Path) -> None:
    """CASE 10, R9: a deliverable over the bound is not written: the stay ends needs-direction,
    a person's, under a policy that would otherwise answer it with a fresh draft."""

    async def scenario() -> None:
        big = {"artifact": "memo", "text": "x" * (70 * 1024)}
        async with world(
            tmp_path, adopted=None, actions={"draft": said({"deliverable": big})}
        ) as w:
            follow_noncode(w)
            auto_continue(w)  # R9: the person-only mark alone sends it to a person
            assert w.admit("MEMO-4", spec=NONCODE).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get("MEMO-4") == "escalated", "asked")
            finally:
                await service.kill()
            assert "deliverable" not in latest_spec(w, "MEMO-4")
            assert "needs-direction" in outcomes(w, "MEMO-4")
            assert [b["mode"] for b in w.ran] == ["draft"]  # no automatic fresh draft

    asyncio.run(scenario())


def test_the_worker_reads_noncode_answers() -> None:
    head = "a" * 40
    small = entry._noncode_result("draft", json.dumps({"deliverable": MEMO}), head)
    assert small == {"outcome": "drafted", "head": head, "deliverable": MEMO}
    big = {"artifact": "memo", "text": "x" * 5000}
    packed = entry._noncode_result("draft", json.dumps({"deliverable": big}), head)
    assert isinstance(packed, entry.Whole) and "deliverable" not in packed
    verdict = entry._noncode_result("delivery-review", json.dumps(REVISE_MEMO), head)
    assert verdict == {"outcome": "revise", "head": head, "reason": REVISE_MEMO["reason"]}
    got = outcome_of("delivery-review", json.dumps({"outcome": "accepted", "head": head}), 0.0)
    assert got == {"outcome": "accepted", "detail": {"head": head, "phase": "delivery-review"}}
    for mode, answer in (("draft", "no json"), ("delivery-review", json.dumps({"x": 1}))):
        with pytest.raises(entry.WorkerError):
            entry._noncode_result(mode, answer, head)


def _writer(current: dict[str, Any], written: list[dict[str, Any]]) -> Any:
    """A stand-in for the one delivery writer (`runtime.write_delivery`): appends only on the
    spec and input version launched on; the same write looked at again only as the next one."""

    def write(
        tenant: str,
        item: str,
        dispatch: int,
        value: Any,
        based_on: Any,
        launched: int | None,
        evidence: Any = None,
    ) -> int | None:
        version: int = current["version"]
        if {**dict(based_on), "deliverable": dict(value)} == current["spec"]:
            return version if version == (launched or 0) + 1 else None
        if dict(based_on) != current["spec"] or launched != version:
            return None
        current["spec"] = {**current["spec"], "deliverable": dict(value)}
        current["version"] = version + 1
        written.append(dict(value))
        current.setdefault("evidence", []).append(evidence)
        return version + 1

    return write


def test_a_stale_or_closed_draft_writes_nothing_and_gives_no_outcome() -> None:
    """CASE 12: a draft whose stay closed, or whose based_on spec is no longer the latest,
    writes nothing and gives no outcome; an acceptance is stamped once."""
    current: dict[str, Any] = {"spec": dict(NONCODE), "version": 1}
    written: list[dict[str, Any]] = []
    closed = {"now": False}
    write = _writer(current, written)

    from sortyard.lane.worker import (
        BRIEF_DIGEST,
        CHOSEN,
        INPUT_VERSION,
        SPEC_DIGEST,
        Launcher,
        Work,
        WorkerConfig,
        spec_digest,
    )
    from tests.worker_harness import LANE

    given = "b" * 64  # the digest of the brief the review Job was launched with
    launched = {"on": spec_digest(current["spec"]), "v": 1}  # the spec the Job was launched on

    class Kept:
        def get(self, name: str) -> dict[str, Any]:
            on = {BRIEF_DIGEST: given, SPEC_DIGEST: launched["on"], INPUT_VERSION: launched["v"]}
            choice = json.dumps(on)
            return {"metadata": {"name": name, "annotations": {CHOSEN: choice}}}

    launcher = Launcher(
        jobs=Kept(),  # type: ignore[arg-type]
        lookup=lambda tenant, item: Work(LANE, "walwarden/app", current["spec"]),
        tokens=lambda repository, permissions: "token",
        config=WorkerConfig(agents={"build": ["b"], "fix": ["f"], "review": ["r"], "draft": ["d"]}),
        choose=lambda tenant, mode: ("codex", "", None),
        write_deliverable=write,
    )
    launcher._closed = lambda tenant, item, dispatch: closed["now"]  # type: ignore[method-assign]
    drafted: dict[str, Any] = {
        "outcome": "drafted",
        "detail": {"head": "a" * 40, "deliverable": MEMO},
    }
    closed["now"] = True
    assert launcher._noncode_stop(_stay("drafting", 2), "job", drafted) is None
    assert written == []
    closed["now"] = False
    stale = dict(current["spec"])
    current["spec"] = {**stale, "outcome": "amended meanwhile"}

    def stale_lookup(tenant: str, item: str) -> Any:
        return Work(LANE, "walwarden/app", stale)

    launcher._lookup = stale_lookup
    assert launcher._noncode_stop(_stay("drafting", 3), "job", drafted) is None
    assert written == []
    launcher._lookup = lambda tenant, item: Work(LANE, "walwarden/app", current["spec"])
    # Launched on the spec before it was amended: the latest is not what the Job was given, so
    # its result writes nothing, even though based_on is read fresh (bound to the launch).
    assert launcher._noncode_stop(_stay("drafting", 3), "job", drafted) is None
    assert written == []
    launched["on"], launched["v"] = spec_digest(current["spec"]), current["version"]
    elsewhere = {**drafted, "detail": {"head": "a" * 40, "deliverable": {**MEMO, "artifact": "x"}}}
    off = launcher._noncode_stop(_stay("drafting", 4), "job", elsewhere)
    assert off is not None and off["outcome"] == "needs-direction" and off["detail"]["person_only"]
    for _ in range(2):  # the same result looked at again writes once
        got = launcher._noncode_stop(_stay("drafting", 4), "job", drafted)
        assert got is not None and got["outcome"] == "drafted"
    assert len(written) == 1 and written[0]["dispatch"] == 4
    launched["on"], launched["v"] = spec_digest(current["spec"]), current["version"]  # the draft
    # Lead (b): an acceptance naming another brief than the one launched is not stamped.
    other = {"outcome": "accepted", "detail": {"head": "a" * 40, "brief": "c" * 64}}
    refused = launcher._noncode_stop(_stay("delivery-review", 5), "job", other)
    assert refused is not None and refused["outcome"] == "needs-direction"
    assert refused["detail"]["person_only"] is True  # R9: no policy answers it
    assert len(written) == 1
    accepted = {"outcome": "accepted", "detail": {"head": "a" * 40, "brief": given}}
    for _ in range(2):
        got = launcher._noncode_stop(_stay("delivery-review", 5), "job", accepted)
        assert got is not None and got["outcome"] == "accepted", got
    assert len(written) == 2 and written[-1]["accepted"] == 5
    # The disposition is committed with its evidence, in the same write as the stamp.
    assert written[-1]["review"] == {"disposition": "accepted", "dispatch": 5, "asked": "accepted"}


def test_each_review_disposition_is_committed_and_a_second_revise_is_unaccepted() -> None:
    """CASE 6 through the one writer: a revise is committed with its reason before the item goes
    back to drafting; a revise of the second draft is committed as the person's unaccepted, with
    the reviewer's reason kept, marked person-only."""
    from sortyard.lane.worker import (
        BRIEF_DIGEST,
        CHOSEN,
        INPUT_VERSION,
        SPEC_DIGEST,
        Launcher,
        Work,
        WorkerConfig,
        spec_digest,
    )
    from tests.worker_harness import LANE

    first = {**MEMO, "dispatch": 2, "round": 1}
    current: dict[str, Any] = {"spec": {**NONCODE, "deliverable": first}, "version": 2}
    written: list[dict[str, Any]] = []
    write = _writer(current, written)

    class Kept:
        def get(self, name: str) -> dict[str, Any]:
            on = spec_digest(current["spec"])
            bound = {BRIEF_DIGEST: "b" * 64, SPEC_DIGEST: on, INPUT_VERSION: current["version"]}
            choice = json.dumps(bound)
            return {"metadata": {"name": name, "annotations": {CHOSEN: choice}}}

    launcher = Launcher(
        jobs=Kept(),  # type: ignore[arg-type]
        lookup=lambda tenant, item: Work(LANE, "walwarden/app", current["spec"]),
        tokens=lambda repository, permissions: "token",
        config=WorkerConfig(agents={"build": ["b"], "fix": ["f"], "review": ["r"], "draft": ["d"]}),
        choose=lambda tenant, mode: ("codex", "", None),
        write_deliverable=write,
    )
    launcher._closed = lambda tenant, item, dispatch: False  # type: ignore[method-assign]
    revise = {"outcome": "revise", "detail": {"head": "a" * 40, "brief": "b" * 64, **REVISE_MEMO}}
    got = launcher._noncode_stop(_stay("delivery-review", 3), "job", revise)
    assert got is not None and got["outcome"] == "revise" and "person_only" not in got["detail"]
    assert REVISE_MEMO["reason"] not in json.dumps(written)  # the spec keeps no prose (R7)
    assert written[-1]["review"] == {"disposition": "revise", "dispatch": 3, "asked": "revise"}
    assert got["detail"]["reason"] == REVISE_MEMO["reason"]  # the stay's, the findings path's
    drafted = {"outcome": "drafted", "detail": {"head": "a" * 40, "deliverable": MEMO}}
    assert launcher._noncode_stop(_stay("drafting", 4), "job", drafted) is not None
    assert written[-1]["round"] == 2
    got = launcher._noncode_stop(_stay("delivery-review", 5), "job", revise)
    assert got is not None and got["outcome"] == "unaccepted", got
    assert got["detail"]["person_only"] is True
    # R7: the person-only stop's reason (its run's `waiting`) is the fixed status message; the
    # reviewer's prose is kept for the findings path alone, under a key every read withholds.
    assert got["detail"]["reason"] == DELIVERY_PERSON
    assert got["detail"]["review_reason"] == REVISE_MEMO["reason"]
    assert written[-1]["review"]["disposition"] == "unaccepted"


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


def test_the_seal_binds_the_brief_the_agent_container_read() -> None:
    """Lead (b): the brief digest is in the agent container's checked seal: a sentinel whose
    digest was changed after sealing does not hold."""
    key, answer = "k" * 32, json.dumps(ACCEPTED)
    sealed = entry._digest(key, "0", answer, None, None, "b" * 64)
    assert sealed != entry._digest(key, "0", answer, None, None, "c" * 64)
    assert sealed != entry._digest(key, "0", answer)
    assert entry._digest(key, "0", answer) == entry._digest(key, "0", answer, None, None, None)


def test_the_delivery_review_brief_shows_answers_that_parse() -> None:
    from sortyard.lane.worker import DELIVERY_REVIEW_RULE, DRAFT_RULE

    for rule in (DELIVERY_REVIEW_RULE, DRAFT_RULE.format(base="main")):
        shown = re.findall(r"\{\"(?:[^{}]|\{[^{}]*\})*\}", rule)
        assert len(shown) >= 2 and "{{" not in rule and "}}}" not in rule, rule
        for part in shown:
            assert isinstance(json.loads(part), dict), part


def test_the_delivery_stops_retry_once_and_never_redispatch() -> None:
    """CASE 12: each delivery stop's limit takes one retry, then a person; a table whose drafting
    or delivery review redispatches, goes straight to the decision, or retries once and then
    goes anywhere but the decision (a terminal, or the stop again: a cycle without end), is
    refused at adoption and pinning (`adopting`)."""
    text = states.noncode_stage_text()
    assert states.noncode_route_errors(states.load(text), adopting=True) == []
    for state in ("draft-in-progress", "delivery-review-in-progress"):
        for default in (
            "{ redispatch = true }",
            '{ to = "decision" }',
            '{ retry = 1, then = "withdrawn" }',
            '{ retry = 1, then = "drafting" }',
            '{ retry = 1, then = "delivery-review" }',
        ):
            changed = text.replace(
                f'default = {{ retry = 1, then = "decision" }}\nreason = "{state}"',
                f'default = {default}\nreason = "{state}"',
            )
            assert changed != text
            refused = states.noncode_route_errors(states.load(changed), adopting=True)
            assert refused, (state, default)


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


@requires_postgres
def test_a_draft_withdrawn_while_it_runs_writes_nothing_and_frees_its_slot(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 12 and 4, end to end: a person withdraws an item whose draft Job is still running; the
    Job's result, arriving after, writes nothing onto the spec and gives the closed stay no
    outcome, and the item's slot goes to the item that waited for it."""

    async def scenario() -> None:
        actions = {"draft": said({"deliverable": MEMO}), "delivery-review": said(ACCEPTED)}
        async with world(tmp_path, adopted=None, actions=actions) as w:
            follow_noncode(w)
            w.held.update({"MEMO-7", "MEMO-8", "MEMO-9"})
            for item in ("MEMO-7", "MEMO-8"):
                assert w.admit(item, spec=NONCODE).status == 201
            service = Service(w)
            try:
                await drive(
                    w,
                    service,
                    lambda: {w.states().get("MEMO-7"), w.states().get("MEMO-8")} == {"drafting"},
                    "both drafting",
                )
                assert w.admit("MEMO-9", spec=NONCODE).status == 201
                await settle(w, service)
                assert w.states().get("MEMO-9") not in ("drafting", "delivery-review")
                # Its draft Job ends with its deliverable; before the observer looks, a person
                # withdraws the item (the observer is let pass only after the withdrawal).
                w.held.discard("MEMO-7")
                await w.turn()
                assert ("MEMO-7", "draft") in {(b["item"], b["mode"]) for b in w.ran}
                body = {"answer": "withdraw", "reason": "a person withdraws the memo"}
                asked = w.api.ws("POST", "/items/MEMO-7/requests", "operator", body)
                assert asked.status == 202, asked.body
                for _ in range(500):
                    if w.states().get("MEMO-7") == "withdrawn":
                        break
                    await asyncio.sleep(0.02)
                assert w.states().get("MEMO-7") == "withdrawn", w.states()
                await drive(
                    w, service, lambda: w.states().get("MEMO-9") == "drafting", "the next item"
                )
                await settle(w, service)
            finally:
                await service.kill()
            assert w.states().get("MEMO-7") == "withdrawn"
            # Its draft Job ran and answered, after the withdrawal: nothing of it was written.
            assert ("MEMO-7", "draft") in {(b["item"], b["mode"]) for b in w.ran}
            assert "deliverable" not in latest_spec(w, "MEMO-7")
            assert "drafted" not in outcomes(w, "MEMO-7")
            assert "delivery-review" not in w.path("MEMO-7")
            _code_untouched(w)

    asyncio.run(scenario())


@requires_postgres
def test_a_draft_whose_whole_deliverable_is_lost_goes_to_a_person(tmp_path: pathlib.Path) -> None:
    """CASE 10, R9, end to end: a draft too big for its termination message names its whole
    deliverable's digest; when the whole one cannot be read back (its full-result line in the
    log does not match that digest), nothing is written and the item stops for a person,
    needs-direction in the phase drafting, with no automatic answer."""
    from sortyard.lane.worker import FULL_MARKER

    async def scenario() -> None:
        big = {"artifact": "memo", "text": "y" * 6000}
        async with world(
            tmp_path, adopted=None, actions={"draft": said({"deliverable": big})}
        ) as w:
            printed = w._printed

            def garbled(job: str, step: str, line: str) -> None:
                if line.startswith(FULL_MARKER):  # the whole deliverable, not as sealed
                    line = line.replace("eXl5eXl5", "enp6enp6", 1)  # yyyyyy as zzzzzz
                printed(job, step, line)

            w._printed = garbled  # type: ignore[method-assign]
            follow_noncode(w)
            auto_continue(w)  # R9: the person-only mark alone sends it to a person
            assert w.admit("MEMO-10", spec=NONCODE).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get("MEMO-10") == "escalated", "asked")
                await settle(w, service)
            finally:
                await service.kill()
            assert [b["mode"] for b in w.ran] == ["draft"]
            assert "deliverable" not in latest_spec(w, "MEMO-10")
            assert "needs-direction" in outcomes(w, "MEMO-10")
            got = w.api.ws("GET", "/items/MEMO-10", "viewer").body
            assert got["state"] == "escalated" and got["stop"]["phase"] == "drafting", got

    asyncio.run(scenario())


@requires_postgres
def test_a_draft_whose_message_cannot_be_read_goes_to_a_person(tmp_path: pathlib.Path) -> None:
    """CASE 10, R9, end to end: a draft Job that succeeded with a termination message no one can
    read is not retried as a generic ended Job: the item stops for a person, needs-direction in
    the phase drafting, and nothing is written."""

    async def scenario() -> None:
        async with world(
            tmp_path, adopted=None, actions={"draft": said({"deliverable": MEMO})}
        ) as w:

            def cut(brief: dict[str, Any], text: str, status: int, agent: Any) -> Any:
                if brief["mode"] == "draft":
                    return '{"outcome": "drafted", "head": "', status, agent  # cut short
                return text, status, agent

            w.ends = cut
            follow_noncode(w)
            auto_continue(w)  # R9: the person-only mark alone sends it to a person
            assert w.admit("MEMO-11", spec=NONCODE).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get("MEMO-11") == "escalated", "asked")
                await settle(w, service)
            finally:
                await service.kill()
            assert [b["mode"] for b in w.ran] == ["draft"]  # no retry before the person
            assert "deliverable" not in latest_spec(w, "MEMO-11")
            assert "needs-direction" in outcomes(w, "MEMO-11")
            got = w.api.ws("GET", "/items/MEMO-11", "viewer").body
            assert got["state"] == "escalated" and got["stop"]["phase"] == "drafting", got

    asyncio.run(scenario())


@requires_postgres
def test_a_review_committed_before_a_withdrawal_keeps_its_reason_and_binds_its_version(
    tmp_path: pathlib.Path,
) -> None:
    """R9, R7, CASE 6 and 12, end to end: the one delivery writer commits a review's disposition
    and the reviewer's reason together, on its review stay; a person who withdraws the item
    before the workflow reads its outcome still finds the review, its reason and all, through
    the item's findings path, and never through its Job's log (getItemLog withholds the review
    Job's lines). A write is bound to the input version its Job was launched on: a newer input
    version with identical JSON is never written past, and a write looked at again is answered
    only while its launch version is the one before the latest."""
    from sortyard.lane.runtime import write_delivery

    async def scenario() -> None:
        actions = {"draft": said({"deliverable": MEMO}), "delivery-review": said(REVISE_MEMO)}
        async with world(tmp_path, adopted=None, actions=actions) as w:
            follow_noncode(w)
            w.held.add("MEMO-12:delivery-review")
            assert w.admit("MEMO-12", spec=NONCODE).status == 201
            service = Service(w)
            try:
                await drive(
                    w, service, lambda: w.states().get("MEMO-12") == "delivery-review", "review"
                )
                await settle(w, service)
                items = Items(w.connect)
                read = items.spec(WS, "MEMO-12")
                runs = w.api.ws("GET", "/items/MEMO-12/runs", "viewer").body["items"]
                dispatch = [r for r in runs if r["state"] == "delivery-review"][-1]["dispatch"]
                launched = read.version
                assert isinstance(launched, int) and "deliverable" in read.spec
                review = {"disposition": "revise", "dispatch": dispatch, "asked": "revise"}
                stamped = {**read.spec["deliverable"], "review": review}
                evidence = {**review, "review_reason": REVISE_MEMO["reason"]}
                # A version older than the latest (an identical-JSON relink since) is refused.
                stale = write_delivery(
                    items, WS, "MEMO-12", dispatch, stamped, read.spec, launched - 1, evidence
                )
                assert stale is None
                # The review is committed, with its reason, by the held writer; then, before
                # the observer signals its outcome, a person withdraws the item.
                version = write_delivery(
                    items, WS, "MEMO-12", dispatch, stamped, read.spec, launched, evidence
                )
                assert version == launched + 1
                again = write_delivery(
                    items, WS, "MEMO-12", dispatch, stamped, read.spec, launched, evidence
                )
                assert again == version  # looked at again: the same write, nothing appended
                body = {"answer": "withdraw", "reason": "a person withdraws the memo"}
                asked = w.api.ws("POST", "/items/MEMO-12/requests", "operator", body)
                assert asked.status == 202, asked.body
                for _ in range(500):
                    if w.states().get("MEMO-12") == "withdrawn":
                        break
                    await asyncio.sleep(0.02)
                assert w.states().get("MEMO-12") == "withdrawn", w.states()
                w.held.discard("MEMO-12:delivery-review")
                await settle(w, service)
                await settle(w, service)
            finally:
                await service.kill()
            assert "revise" not in outcomes(w, "MEMO-12")  # no outcome reached the workflow
            found = w.api.ws("GET", "/items/MEMO-12/findings", "viewer").body["rounds"]
            delivery = [r for r in found if r["kind"] == "delivery-review"]
            assert [r["verdict"] for r in delivery] == ["revise"], found
            assert REVISE_MEMO["reason"] in delivery[0]["reason"]
            # R7: nowhere else: not in the runs, nor the spec, nor the review Job's log.
            runs = w.api.ws("GET", "/items/MEMO-12/runs", "viewer").body["items"]
            assert REVISE_MEMO["reason"] not in json.dumps(runs)
            shown = w.api.ws("GET", "/items/MEMO-12", "viewer").body
            assert REVISE_MEMO["reason"] not in json.dumps(shown)
            log = w.api.ws("GET", f"/items/MEMO-12/log?dispatch={dispatch}", "viewer").body
            assert REVISE_MEMO["reason"] not in json.dumps(log), log

    asyncio.run(scenario())


@requires_postgres
def test_a_review_an_earlier_release_committed_keeps_its_reason_after_the_upgrade(
    tmp_path: pathlib.Path,
) -> None:
    """R9, R11: a delivery review Job launched by an earlier release (its choice keeps no input
    version) whose disposition that release committed onto the spec before the kernel restarted
    into this one: its result, looked at again, still commits the reviewer's reason on its stay
    and gives its outcome, bound to the input version its own dispatch wrote; the item's
    findings path serves the reason, and the workflow reads the revise."""
    from sortyard.lane.worker import CHOSEN, INPUT_VERSION

    async def scenario() -> None:
        actions = {"draft": said({"deliverable": MEMO}), "delivery-review": said(REVISE_MEMO)}
        async with world(tmp_path, adopted=None, actions=actions) as w:
            follow_noncode(w)
            w.held.add("MEMO-15:delivery-review")
            assert w.admit("MEMO-15", spec=NONCODE).status == 201
            service = Service(w)
            try:
                await drive(
                    w, service, lambda: w.states().get("MEMO-15") == "delivery-review", "review"
                )
                await settle(w, service)
                items = Items(w.connect)
                read = items.spec(WS, "MEMO-15")
                runs = w.api.ws("GET", "/items/MEMO-15/runs", "viewer").body["items"]
                dispatch = [r for r in runs if r["state"] == "delivery-review"][-1]["dispatch"]
                # The earlier release's Job: its choice keeps no input version.
                cluster = w.cluster
                with cluster._lock:
                    for (kind, _), job in cluster.objects.items():
                        notes = job["metadata"].get("annotations") or {}
                        chosen = json.loads(notes.get(CHOSEN) or "{}")
                        if kind == "job" and chosen.get(INPUT_VERSION) == read.version:
                            del chosen[INPUT_VERSION]
                            notes[CHOSEN] = json.dumps(chosen)
                # The earlier release's writer committed the disposition alone, then restarted.
                review = {"disposition": "revise", "dispatch": dispatch, "asked": "revise"}
                stamped = {**read.spec["deliverable"], "review": review}
                with items.holding_open(WS, "MEMO-15", dispatch) as hold:
                    assert hold
                    by = {"stage": "drafting", "dispatch": dispatch}
                    written = admission.designed(
                        hold.conn,
                        WS,
                        "MEMO-15",
                        stamped,
                        read.spec,
                        by,
                        "the item's deliverable",
                        key="deliverable",
                    )
                assert isinstance(read.version, int) and written == read.version + 1
                w.held.discard("MEMO-15:delivery-review")
                await drive(w, service, lambda: "revise" in outcomes(w, "MEMO-15"), "revise")
                await settle(w, service)
            finally:
                await service.kill()
            found = w.api.ws("GET", "/items/MEMO-15/findings", "viewer").body["rounds"]
            delivery = [r for r in found if r["kind"] == "delivery-review"]
            assert delivery and delivery[0]["verdict"] == "revise", found
            assert REVISE_MEMO["reason"] in delivery[0]["reason"]

    asyncio.run(scenario())


@requires_postgres
def test_inputs_advanced_while_a_draft_runs_take_a_fresh_draft_on_them_in_the_same_slot(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 12 and 4, end to end: while an item's drafting stay is open and its draft Job still
    runs, the item's inputs advance (a link writer appends an input version: identical JSON, a
    newer version). The Job's result, launched on the earlier version, writes nothing and gives
    no outcome; drafting's limit takes its one retry, a fresh draft Job launched on the latest
    version, whose deliverable is written; and through it all the item keeps its slot: the item
    queued behind the lane's two slots still waits. Nothing is withdrawn."""
    quick = states.noncode_stage_text().replace(
        'limit = "30m"\ndefault = { retry = 1, then = "decision" }\nreason = "draft-in-progress"',
        'limit = "20s"\ndefault = { retry = 1, then = "decision" }\nreason = "draft-in-progress"',
    )
    assert quick != states.noncode_stage_text()

    async def scenario() -> None:
        actions = {"draft": said({"deliverable": MEMO}), "delivery-review": said(ACCEPTED)}
        async with world(tmp_path, adopted=quick, actions=actions) as w:
            w.held.update({"MEMO-13", "MEMO-13:delivery-review", "MEMO-14", "MEMO-15"})
            for item in ("MEMO-13", "MEMO-14"):
                assert w.admit(item, spec=NONCODE).status == 201
            service = Service(w)
            try:
                await drive(
                    w,
                    service,
                    lambda: {w.states().get("MEMO-13"), w.states().get("MEMO-14")} == {"drafting"},
                    "both drafting",
                )
                assert w.admit("MEMO-15", spec=NONCODE).status == 201
                await settle(w, service)
                assert w.states().get("MEMO-15") not in ("drafting", "delivery-review")
                # The inputs advance while the draft Job runs: a newer input version.
                before = Items(w.connect).spec(WS, "MEMO-13")
                with w.connect() as conn:
                    by = {"kind": "kernel", "id": "a replacement's link"}
                    admission.relinked(conn, WS, "MEMO-13", by, "a replacement links the item")
                advanced = Items(w.connect).spec(WS, "MEMO-13")
                assert isinstance(before.version, int)
                assert advanced.version == before.version + 1
                assert advanced.spec == before.spec  # identical JSON, a newer version
                # The draft Job, launched on the earlier version, ends with its deliverable.
                w.held.discard("MEMO-13")
                await drive(
                    w,
                    service,
                    lambda: w.states().get("MEMO-13") == "delivery-review",
                    "a fresh draft written",
                )
                # The item kept its slot all along: the queued item still waits.
                assert w.states().get("MEMO-15") not in ("drafting", "delivery-review")
            finally:
                await service.kill()
            drafts = [b for b in w.ran if (b["item"], b["mode"]) == ("MEMO-13", "draft")]
            assert len(drafts) == 2, w.ran  # the stale one, and the one fresh dispatch
            limits = [
                (e["transition"]["from"], e["transition"]["to"])
                for e in w.timeline("MEMO-13")
                if e["transition"]["name"] == "limit"
            ]
            assert limits == [("drafting", "drafting")], limits  # the one retry, no decision
            assert outcomes(w, "MEMO-13").count("drafted") == 1
            assert "withdrawn" not in w.path("MEMO-13")
            assert not {"waiting", "decision"} & set(w.path("MEMO-13")), w.path("MEMO-13")
            # Written once, by the fresh dispatch, on the latest version: the next one.
            latest = Items(w.connect).spec(WS, "MEMO-13")
            assert isinstance(advanced.version, int)
            assert latest.version == advanced.version + 1
            runs = w.api.ws("GET", "/items/MEMO-13/runs", "viewer").body["items"]
            drafting = sorted(r["dispatch"] for r in runs if r["state"] == "drafting")
            assert len(drafting) == 2, runs
            assert latest.spec["deliverable"]["dispatch"] == drafting[-1]
            assert latest.spec["deliverable"]["round"] == 1
            _code_untouched(w)

    asyncio.run(scenario())
