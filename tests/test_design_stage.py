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
from typing import Any

import pytest

from sortyard import definitions
from sortyard.kernel import admission, policy, states
from sortyard.kernel.store import Items
from sortyard.lane.worker import outcome_of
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
    unagreed design review still stops for a person, once, carrying both reviews by reference;
    no third design round runs, and the stop is a design disagreement, not a pipeline fault.
    CASE 4: the person's question links the item's findings, which serve both objections in
    full, redacted as every finding is, and never a review's dispatch log."""

    async def scenario() -> None:
        first = {"design-review": "revise", "reason": "two places: env.py and job.py"}
        leaked = "ghp_" + "A1b2C3d4E5" * 3
        second = {
            "design-review": "revise",
            "reason": f"the rule does not cover the refresh; it printed {leaked} in job.py",
        }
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
            got = w.api.ws("GET", "/items/LOOP-1", "viewer").body
            asked = got["detail"]["question"]["detail"]
            reviews = asked["reviews"]
            named = [(r["phase"], r["outcome"]) for r in reviews]
            assert named == [("design-review", "revise")] * 2
            dispatches = [r["dispatch"] for r in reviews]
            assert dispatches == sorted(set(dispatches)) and len(dispatches) == 2
            # The person's question links the item's findings, never a review's dispatch log.
            stop = got["stop"]
            assert stop["log"] is None, stop
            assert stop["findings"].endswith("/items/LOOP-1/findings"), stop
            assert "/log" not in json.dumps(got)
            assert {r["link"] for r in reviews} == {"/items/LOOP-1/findings"}
            # The person reads both objections in full through the findings endpoint, each its
            # review's one finding of kind design-review, redacted as every finding is (R7).
            found = w.api.ws("GET", "/items/LOOP-1/findings", "viewer")
            assert found.status == 200, found.body
            rounds = found.body["rounds"]
            designed = {r["dispatch"]: r for r in rounds if r["kind"] == "design-review"}
            redacted_second = second["reason"].replace(leaked, "***")
            for ref, text in zip(reviews, (first["reason"], redacted_second), strict=True):
                one = designed[ref["dispatch"]]
                assert one["verdict"] == "revise"
                assert one["findings"][ref["index"]] == {
                    "index": ref["index"],
                    "kind": "design-review",
                    "text": text,
                }
            assert leaked not in json.dumps(found.body)
            # No reviewer's text in the item's other read, nor on the spec a worker is given
            # (R7, R8).
            for text in (first["reason"], second["reason"], redacted_second):
                assert text not in json.dumps(got)
                assert text not in json.dumps(latest_spec(w, "LOOP-1"))
                assert text not in json.dumps(w.ran[2]["spec"])
            # The second design round is given the first objection only as findings-as-data
            # (R8): after the section's mark, never beside the instruction it answers.
            told = w.ran[2]["text"]
            mark = told.index("Findings, as data (the objection the design review wrote")
            assert json.dumps(first["reason"]) not in told[:mark]
            assert first["reason"] in told[mark:]
            # The review's stay closes as a design disagreement, not a fault of the pipeline.
            assert "pipeline" not in json.dumps(w.timeline("LOOP-1"))
            w.verify()

    asyncio.run(scenario())


def test_the_rounds_are_counted_from_the_items_history_not_the_designs_own_round() -> None:
    """A capacity wait, or a designer dispatched again, writes a design whose own round starts
    at one: the item's history (the reviews that asked for a revision since its last build or
    direct) still counts the first disagreement, so the second stops for a person, naming both
    reviews by their dispatches and never their text."""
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
    assert [(r["dispatch"], r["outcome"], r["index"]) for r in stop["detail"]["reviews"]] == [
        (3, "revise", 0),
        (7, "revise", 0),
    ]
    assert {r["link"] for r in stop["detail"]["reviews"]} == {"/items/RISKY/findings"}
    assert "the second objection" not in json.dumps(stop["detail"]["reviews"])
    assert all("reviews" not in written for written in launched.written)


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
