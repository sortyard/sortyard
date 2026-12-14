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
from sortyard.kernel import admission, states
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
