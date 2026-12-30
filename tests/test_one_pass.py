"""Acceptance (SY-DEC-043, owner intent I118): the one-pass workflow table.

A build ends with local proof; checks green, then one full review; findings go to one fix round
where the fixer answers every finding; after it, checks green go straight to merging. Only a
blocking finding the fixer did not fix reaches a decision, and a fix of a red check that
commits nothing is a decision. The table is level 9: it is a definition a workspace or project
adopts (`sortyard.kernel.states.one_pass_text`), with no new rule in code.
"""

from __future__ import annotations

from typing import Any

import pytest

from sortyard import definitions as d
from sortyard.kernel import item
from sortyard.kernel.states import load, one_pass_text, with_checking_limit
from tests.test_item_workflow import Fakes, first, review, stopped_or_merged


@pytest.fixture(autouse=True)
def _routed(monkeypatch: pytest.MonkeyPatch) -> None:
    """These items start with the merge gate's routes (chart `mergeGate.routes`): a fix's head
    is reviewed before any merge stay (R9). Without them, tests/test_merge_gate_rollback.py."""
    monkeypatch.setenv(item.MERGE_GATE_ENV, "true")


TABLE = load(one_pass_text())
D, E = "d" * 40, "e" * 40


def green(head: str = D) -> dict[str, Any]:
    return {"outcome": "green", "detail": {"head": head}}


def red(head: str = D) -> dict[str, Any]:
    return {"outcome": "red", "detail": {"head": head, "finding": "checks failed: test"}}


def entered_on(fakes: Fakes, state: str, outcome: str) -> bool:
    return any(e["state"] == state and e.get("outcome") == outcome for e in fakes.events)


def walk(fakes: Fakes) -> list[str]:
    """The states ITEM-1 went through, run on the one-pass table until merged or escalated."""
    stopped_or_merged(fakes, TABLE)
    return fakes.states()


def test_the_table_passes_the_registrys_checks_at_level_9() -> None:
    errors, record = d.check(d.STATE_TABLE, one_pass_text())
    assert errors == [] and record is not None and TABLE.version == 9
    # One full review: reviewing is entered from checking only, and the checks after the fix
    # lead to merging.
    into_review = {
        (s.name, o) for s in TABLE.states.values() for o, to in s.next.items() if to == "reviewing"
    }
    # merging: an unreviewed diff (T2); fixing-checks and fixing: a fix of a red check that
    # answered no-change on a head gone green (sy-no-change-green-to-review).
    assert into_review == {
        ("checking", "green"), ("merging", "unreviewed"), ("fixing-checks", "checks-green"),
        ("fixing", "checks-green"),
    }  # fmt: skip
    assert TABLE.states["checking-after-fix"].next["green"] == "merging"
    # I123: the evidence is CI; no work state reports unproven.
    assert not any("unproven" in s.next for s in TABLE.states.values())


def test_a_clean_change_is_built_checked_reviewed_once_and_merged() -> None:
    states = walk(Fakes(script={"checking": [green()]}))
    assert states == ["planning", "admitted", "building", "checking", "reviewing", "merging",
                      "merged"]  # fmt: skip


def test_findings_get_one_fix_round_then_checks_and_a_review_of_the_fix_before_merge() -> None:
    """sy-refusal-after-findings-waive (R9): the fix's head is reviewed before any merge stay
    is entered for it; nothing merges without a review's approval of its exact head."""
    fakes = Fakes(
        script={
            "checking": [green()],
            "reviewing": [review(first("naming"), first("leak", "security"))],
            "fixing": [{"outcome": "fixed", "detail": {"head": E}}],
            "checking-after-fix": [green(E)],
        }
    )
    states = walk(fakes)
    assert states[3:] == ["checking", "reviewing", "fixing", "checking-after-fix", "reviewing",
                          "merging", "merged"]  # fmt: skip
    assert len(fakes.calls_for("reviewing")) == 2
    fix = fakes.calls_for("fixing")[0]
    assert "replied" in fix["detail"]["outcomes"]  # the fixer is asked for an answer per finding
    assert [f["key"] for f in fix["detail"]["findings"]] == ["naming", "leak"]


def test_commits_after_the_review_get_one_review_of_their_diff_not_a_verify_round() -> None:
    """Trust T2: the head is not the reviewed commit; the item goes to reviewing for that diff,
    naming that commit, a full verdict (not a verify round of the earlier findings), and then
    merges. The merge gate (R9) sends it there before any merge stay, as the merge adapter's
    `unreviewed` would."""
    fakes = Fakes(
        script={
            "checking": [green()],
            "reviewing": [review(first("naming")), {"outcome": "approved", "detail": {"head": E}}],
            "fixing": [{"outcome": "fixed", "detail": {"head": E}}],
            "checking-after-fix": [green(E)],
        }
    )
    states = walk(fakes)
    assert states[3:] == ["checking", "reviewing", "fixing", "checking-after-fix", "reviewing",
                          "merging", "merged"]  # fmt: skip
    second = fakes.calls_for("reviewing")[1]["detail"]
    # Its diff since the head the findings were given on (the fix-diff baseline).
    assert second["since"] == review(first("naming"))["detail"]["head"] and second["head"] == E
    assert second["recorded"] is None  # a full verdict on the diff, not a verify round
    assert "unreviewed" in fakes.calls_for("merging")[0]["detail"]["outcomes"]


def test_a_fix_that_answers_without_a_commit_goes_on_to_checks_and_merges() -> None:
    """A stale finding, or one that conflicts with another, is answered, not changed."""
    answers = {
        "a": {"answer": "stale", "reason": "the code at this head already does it"},
        "b": {"answer": "conflicts-with", "with": "a", "reason": "fixing b undoes a"},
    }
    fakes = Fakes(
        script={
            "checking": [green()],
            "reviewing": [review(first("a"), first("b"))],
            "fixing": [{"outcome": "replied", "detail": {"head": D, "answers": answers}}],
            "checking-after-fix": [green()],
        }
    )
    # A head no review saw is reviewed before it merges (R9; sy-refusal-after-findings-waive).
    assert walk(fakes)[-4:] == ["checking-after-fix", "reviewing", "merging", "merged"]
    assert len(fakes.calls_for("reviewing")) == 2


def test_a_red_check_after_the_fix_goes_to_a_fix_that_must_commit() -> None:
    fakes = Fakes(
        script={
            "checking": [green()],
            "reviewing": [review(first("a"))],
            "fixing": [
                {"outcome": "fixed", "detail": {"head": E}},
                {"outcome": "no-change", "detail": {"head": E}},
            ],
            "checking-after-fix": [red(E)],
        }
    )
    states = walk(fakes)
    assert states[3:8] == ["checking", "reviewing", "fixing", "checking-after-fix", "fixing"]
    assert "decision" in states[8:] and states[-1] == "escalated"
    # A fix of a red check that commits nothing is not answered by the table: a person is.
    assert entered_on(fakes, "decision", "no-change")


def test_an_unresolved_finding_is_judged_by_the_review_after_the_fix() -> None:
    """No person is asked (SY-DEC-049), and nothing merges but what a later review approved."""
    fakes = Fakes(
        script={
            "checking": [green()],
            "reviewing": [review(first("leak", "security"))],
            "fixing": [
                {
                    "outcome": "unresolved",
                    "detail": {"head": D, "unresolved": ["leak"]},
                }
            ],
        }
    )
    assert walk(fakes)[-4:] == ["checking-after-fix", "reviewing", "merging", "merged"]
    assert len(fakes.calls_for("reviewing")) == 2


def test_a_build_is_built_without_a_proof_of_the_workers_and_checked_by_ci() -> None:
    """I123: a build's outcomes have no unproven; built goes to CI (checking)."""
    states = walk(Fakes(script={"checking": [green()]}))
    assert states[2:4] == ["building", "checking"]


def test_a_lanes_check_limit_applies_to_the_checks_after_the_fix_too() -> None:
    from datetime import timedelta

    limited = with_checking_limit(TABLE, timedelta(minutes=45))
    for name in ("checking", "checking-after-fix"):
        limit = limited.states[name].limit
        assert limit is not None and limit.duration == timedelta(minutes=45), name


def test_a_red_check_before_the_review_is_fixed_then_checked_and_still_reviewed() -> None:
    fakes = Fakes(
        script={
            "checking": [red(), green(E)],
            "fixing-checks": [{"outcome": "fixed", "detail": {"head": E}}],
        }
    )
    states = walk(fakes)
    assert states[3:] == ["checking", "fixing-checks", "checking", "reviewing", "merging",
                          "merged"]  # fmt: skip
    # I123: a fix before the review is checked by CI, like a build; no unproven.
    assert "unproven" not in fakes.calls_for("fixing-checks")[0]["detail"]["outcomes"]


def test_proof_output_and_answer_reasons_are_not_served() -> None:
    """What a command printed and what a fixer wrote stay on the item's record; the API serves
    what was run and the answers' codes (getItem, getItemTimeline)."""
    from sortyard.api.handlers import _evidence

    detail = {
        "head": D,
        "proof": [{"what": "tests", "command": "pytest -q", "output": "TOKEN=abc 3 passed"}],
        "answers": {"codes": "s,d", "reasons": {"0": "quote", "1": "why"}},
        "question": {"detail": {"proof": [{"what": "system", "command": "x", "output": "y"}]}},
    }
    shown = _evidence(detail)
    assert shown["proof"] == [{"what": "tests", "command": "pytest -q"}]
    assert shown["answers"] == {"codes": "s,d"}
    assert shown["question"]["detail"]["proof"] == [{"what": "system", "command": "x"}]
    assert "abc" not in str(shown)


def test_malformed_worker_evidence_is_withheld_not_served_whole() -> None:
    from sortyard.api.handlers import _evidence

    shown = _evidence(
        {
            "proof": [{"what": "tests", "output": "secret"}, "x"],
            "answers": {"reasons": {"0": "secret"}},
        }
    )
    assert shown == {"proof": [{"what": "tests"}], "answers": {}}


def test_the_one_pass_workflow_is_the_shipped_default() -> None:
    """A1 (sy-change-one-pass-default): an item of a workspace that adopted nothing runs the
    one-pass workflow; the table before it is a test fixture (tests/item_states_verify.toml)."""
    from sortyard.kernel.states import shipped, shipped_text

    assert shipped_text() == one_pass_text()
    assert shipped().states["checking-after-fix"].next["green"] == "merging"
    assert "checking-after-fix" in d.table_of(d.default(d.STATE_TABLE)).states  # the registry's
