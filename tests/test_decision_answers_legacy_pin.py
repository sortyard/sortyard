"""Acceptance (sy-unagreed-redesign-finding, review finding of sortyard#372): on an unagreed
design stop of an item pinned before `direct` was listed for it, the answers offered are the
pin's own unagreed answers plus `direct`, and `direct` only where the pin's decision sends it to
the designer (`@fix`). No other answer the pin did not list is taken (`continue` on a pin that
offered only withdraw and wait), and `direct` is not added where the pin maps it elsewhere
(`@asked`, which would send the item back to design-review).

Through `states.decision_answers` and, as a person answers, requestItemChange on a running item
(tests/runtime_harness: the real kernel service, engine, ledger and API service).
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from typing import Any

from sortyard.kernel import states
from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, spec, world

DESIGN_TABLE = states.design_stage_text()
LISTED = 'unagreed = ["continue", "direct", "withdraw", "wait"]'
#: A pin from before sortyard#372: its unagreed stop lists withdraw and wait alone, while its
#: decision has transitions for continue (`@asked`) and for direct (`@fix`).
LEGACY = DESIGN_TABLE.replace(LISTED, 'unagreed = ["withdraw", "wait"]')
#: A legacy pin whose decision maps direct to `@asked` (back to design-review), not the designer.
#: Pinned before auto-direct (sy-fix-diff-hold-auto-direct), which needs direct to lead to @fix.
LEGACY_ASKED = LEGACY.replace('auto-direct = ["unanswered-after-fix"]\n', "").replace(
    'direct = "@fix"', 'direct = "@asked"'
)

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


def each(*answers: dict[str, Any]) -> str:
    return "say-each:" + json.dumps([json.dumps(answer) for answer in answers])


def decider(table: states.StateTable) -> Any:
    return next(s for s in table.states.values() if s.decision and s.answers)


async def _unagreed(w: World, service: Service, item: str) -> None:
    """Drive `item` to the person's stop its one revision round ends on (unagreed)."""
    assert w.admit(item, spec=RISKY).status == 201
    await drive(w, service, lambda: w.states().get(item) == "escalated", "asked")
    outcomes = [event["facts"].get("outcome") for event in w.timeline(item)]
    assert "unagreed" in outcomes, outcomes


def _answer(w: World, item: str, answer: str) -> Any:
    sent = {"answer": answer, "reason": f"a person answers {answer}"}
    return w.api.ws("POST", f"/items/{item}/requests", "operator", sent)


# --- states.decision_answers ---------------------------------------------------------------------


def test_a_legacy_pin_takes_direct_and_no_other_answer_it_did_not_list() -> None:
    """CASE 1: withdraw and wait, as pinned, then direct; never continue, though the pinned
    decision has a transition for it."""
    assert LEGACY != DESIGN_TABLE
    pinned = states.load(LEGACY)
    assert decider(pinned).next["continue"] == states.ASKED
    assert decider(pinned).next["direct"] == states.FIX
    offered = states.decision_answers(pinned)
    assert offered["unagreed"] == ("withdraw", "wait", "direct")
    # The other causes are as pinned.
    for cause, answers in decider(pinned).answers.items():
        if cause != "unagreed":
            assert offered[cause] == tuple(answers), cause


def test_a_legacy_pin_that_maps_direct_elsewhere_is_not_given_direct() -> None:
    """CASE 2: direct to `@asked` would send an unagreed design back to its review."""
    pinned = states.load(LEGACY_ASKED)
    assert decider(pinned).next["direct"] == states.ASKED
    assert states.decision_answers(pinned)["unagreed"] == ("withdraw", "wait")


def test_the_shipped_design_table_gives_exactly_the_unagreed_answers_it_lists() -> None:
    """CASE 3."""
    table = states.load(DESIGN_TABLE)
    listed = tuple(decider(table).answers["unagreed"])
    assert listed == ("continue", "direct", "withdraw", "wait")
    assert states.decision_answers(table)["unagreed"] == listed


def test_a_table_with_no_design_review_gives_the_answers_its_decision_lists() -> None:
    """CASE 4: no state whose revise leads back, so nothing is added."""
    shipped = states.shipped()
    assert not any(s.next.get("revise") in shipped.states for s in shipped.states.values())
    listed = {cause: tuple(answers) for cause, answers in decider(shipped).answers.items()}
    assert states.decision_answers(shipped) == listed


# --- requestItemChange on a running item ---------------------------------------------------------


@requires_postgres
def test_on_a_legacy_pin_continue_is_refused_and_direct_goes_to_designing(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 1 (user flow): continue on an unagreed stop of a legacy pin is 422 and changes
    nothing; direct is accepted and the item goes back to its designer."""

    async def scenario() -> None:
        second = {**DESIGN, "place": "src/widget/job.py: job()"}
        third = {**DESIGN, "place": "src/widget/env.py: environment() and nothing else"}
        actions = {
            "design": each({"design": DESIGN}, {"design": second}, {"design": third}),
            "design-review": each(REVISE, REVISE, APPROVED),
        }
        async with world(tmp_path, adopted=LEGACY, actions=actions) as w:
            service = Service(w)
            try:
                await _unagreed(w, service, "LEGACY-1")
                question = w.api.ws("GET", "/items/LEGACY-1", "viewer").body["question"]
                assert question == {"cause": "unagreed", "answers": ["withdraw", "wait", "direct"]}
                before = w.path("LEGACY-1")
                refused = _answer(w, "LEGACY-1", "continue")
                assert refused.status == 422, refused.body
                assert refused.body["answers"] == ["withdraw", "wait", "direct"]
                await service.run_pass()
                await w.turn()
                assert w.states().get("LEGACY-1") == "escalated"
                assert set(w.path("LEGACY-1")[len(before) :]) <= {"escalated"}
                assert '"answer": "continue"' not in json.dumps(w.timeline("LEGACY-1"))
                taken = _answer(w, "LEGACY-1", "direct")
                assert taken.status == 202, taken.body
                await drive(
                    w, service, lambda: "designing" in w.path("LEGACY-1")[len(before) :], "direct"
                )
            finally:
                await service.kill()
            after = w.path("LEGACY-1")[len(before) :]
            # Back to the designer, not to a review of the same design.
            assert next(s for s in after if s in ("designing", "design-review")) == "designing"

    asyncio.run(scenario())


@requires_postgres
def test_on_a_legacy_pin_mapping_direct_to_asked_direct_is_refused(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 2 (user flow): direct is 422 and the item does not go to design-review."""

    async def scenario() -> None:
        second = {**DESIGN, "place": "src/widget/job.py: job()"}
        actions = {
            "design": each({"design": DESIGN}, {"design": second}),
            "design-review": each(REVISE, REVISE, APPROVED),
        }
        async with world(tmp_path, adopted=LEGACY_ASKED, actions=actions) as w:
            service = Service(w)
            try:
                await _unagreed(w, service, "LEGACY-2")
                before = w.path("LEGACY-2")
                refused = _answer(w, "LEGACY-2", "direct")
                assert refused.status == 422, refused.body
                assert refused.body["answers"] == ["withdraw", "wait"]
                for _ in range(3):
                    await service.run_pass()
                    await w.turn()
            finally:
                await service.kill()
            assert w.states().get("LEGACY-2") == "escalated"
            assert w.path("LEGACY-2")[: len(before)] == before
            # Nothing the refused answer would have started: the item stays at its stop.
            assert set(w.path("LEGACY-2")[len(before) :]) <= {"escalated"}
            assert '"answer": "direct"' not in json.dumps(w.timeline("LEGACY-2"))

    asyncio.run(scenario())
