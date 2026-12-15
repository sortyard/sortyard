"""Acceptance (SY-DEC-040, amended 2026-12-06): the rules the item workflow held in code are keys
of a rules level 9 table, and the shipped table, at level 9, is version 8 with those keys.

- Proved equal: the version 8 table and the level 9 table give the same rules (the one
  difference, the round budget's cause, cannot arise from level 7 on), and the same traces run
  on each give the same stays, owner calls, decisions and causes: the #178 and #170 loops, a
  red check the fixer cannot change, a stuck fixer, a verify round with a blocking finding, a
  checking stay that ends in the status probe, and an escalation a person answers.
- Each key is the table's: a level 9 table without `progress` on reviewing lets the #170 loop
  run on (to the reviewer's own bound), one that drops the probe asks the CI owner nothing at
  the limit, and one whose `review` blocks on no kind passes a new security finding.
"""

from __future__ import annotations

import asyncio
import dataclasses
import pathlib
from datetime import timedelta
from typing import Any

import pytest

from sortyard.kernel.item import NO_PROGRESS, rules_of
from sortyard.kernel.states import StateTable, load
from tests.test_item_workflow import (
    HAPPY,
    SILENT,
    Fakes,
    decided,
    first,
    kernel,
    review,
    review_trace,
    stopped_or_merged,
    tracker_trace,
    until,
    verify,
)
from tests.verify_table import verify_table_text

V8 = load((pathlib.Path(__file__).parent / "item_states_v8.toml").read_text())
V9_TEXT = verify_table_text()  # the shipped table is level 9
V9 = load(V9_TEXT)
D = "d" * 40


def test_the_shipped_table_is_level_9_and_version_8_with_its_rules_as_keys() -> None:
    assert (V8.version, V9.version) == (8, 9)
    old, new = rules_of(V8), rules_of(V9)
    differ = {
        f.name: (getattr(old, f.name), getattr(new, f.name))
        for f in dataclasses.fields(old)
        if getattr(old, f.name) != getattr(new, f.name)
    }
    # The round budget's cause comes only from a repeat-finding limit, which no table from
    # version 7 declares: it cannot arise on either.
    budget = {"decision": frozenset({"rounds", NO_PROGRESS})}
    assert differ == {"never_causes": (budget, {"decision": frozenset({NO_PROGRESS})})}
    # Every state, limit, default and transition is version 8's.
    for name, state in V8.states.items():
        mine = V9.states[name]
        assert (mine.owner, mine.limit, mine.default, mine.next, mine.reason) == (
            state.owner,
            state.limit,
            state.default,
            state.next,
            state.reason,
        ), name


def red(head: str, finding: str) -> dict[str, Any]:
    return {"outcome": "red", "detail": {"head": head, "finding": finding}}


def stuck() -> Fakes:
    return Fakes(
        script={
            "checking": [red(D, "unit")],
            "fixing": [{"outcome": "stuck", "detail": {"head": D, "reason": "cannot"}}],
        }
    )


def red_unchanged() -> Fakes:
    return Fakes(
        script={
            "checking": [red(D, "unit"), red(D, "integration")],
            "fixing": [{"outcome": "no-change", "detail": {"head": D}}, *[HAPPY["fixing"]] * 3],
        }
    )


def blocking_verify() -> Fakes:
    return Fakes(
        script={
            "reviewing": [
                review(first("k1")),
                verify("1", first("leak", "security")),
                verify("11"),
            ],
        }
    )


TRACES = {
    "#178": tracker_trace,
    "#170": review_trace,
    "red-unchanged": red_unchanged,
    "stuck": stuck,
    "verify-blocks": blocking_verify,
}


def _seen(fakes: Fakes) -> tuple[list[Any], list[Any], list[Any]]:
    events = [
        (e["state"], e["cause"], e.get("outcome"), e.get("action"), e.get("default"))
        for e in fakes.events
    ]
    # The escalated stay's owner may be called after the run is read: its calls are not timed.
    # A level 9 review call also names the table's blocking kinds, for the worker to pack its
    # report by: they are the version 8 kinds, and set aside for the comparison.
    blocking = [c["detail"].pop("blocking") for c in fakes.calls if "blocking" in c["detail"]]
    assert all(kinds == ["security", "data-loss"] for kinds in blocking), blocking
    # A level 9 executor call names the outcomes its state takes (SY-DEC-043): set aside too.
    for c in fakes.calls:
        if "outcomes" in c["detail"]:
            assert c["detail"].pop("outcomes") == sorted(V9.states[c["state"]].next)
    # A level 9 merge stay names the head a review approved exactly (R9; the merge gate of
    # sy-refusal-after-findings-waive): it is that stay's head, and set aside too. Version 8
    # has no merge gate, so its calls never carry it.
    for c in fakes.calls:
        if "approved_head" in c["detail"]:
            assert c["state"] == "merging", c
            assert c["detail"].pop("approved_head") == c["detail"]["head"]
    calls = [
        (c["state"], c["cause"], c.get("action"), c["detail"], c.get("history"))
        for c in fakes.calls
        if c["state"] != "escalated"
    ]
    return events, calls, decided(fakes)


@pytest.mark.parametrize("trace", sorted(TRACES))
def test_a_trace_runs_the_same_on_version_8_and_on_level_9(trace: str) -> None:
    runs = []
    for table in (V8, V9):
        fakes = TRACES[trace]()
        end = stopped_or_merged(fakes, table)
        if table is V8:  # no merge gate on version 8: nothing it pins names an approved head
            assert all("approved_head" not in c["detail"] for c in fakes.calls)
            assert all("approved_head" not in (e.get("detail") or {}) for e in fakes.events)
        runs.append((end, *_seen(fakes)))
    assert runs[0] == runs[1]


def run_until(fakes: Fakes, table: StateTable, done: Any, advance: timedelta | None = None) -> None:
    """Run ITEM-1 on `table` until `done(fakes)`, moving the clock by `advance` once it waits."""

    async def scenario() -> None:
        async with kernel(fakes, table) as k:
            identifier = await k.start(table=table)
            if advance is not None:
                await k.idle_in(identifier, "checking")
                await k.clock.advance(advance)
            await until(lambda: asyncio.sleep(0, fakes), done, "the run to get there")

    asyncio.run(scenario())


def probe_calls(table: StateTable) -> list[Any]:
    """A checking stay whose owner never reports: what it is asked first, and at its limit."""
    fakes = Fakes(script={"checking": [SILENT, SILENT, SILENT]})
    run_until(fakes, table, lambda f: len(f.calls_for("checking")) >= 2, timedelta(minutes=10))
    return [(c["cause"], c["action"]) for c in fakes.calls_for("checking")][:2]


def test_the_status_probe_is_the_tables_and_runs_the_same() -> None:
    assert probe_calls(V8) == probe_calls(V9)
    assert probe_calls(V9) == [("outcome", None), ("limit-status", None)]
    without = load(V9_TEXT.replace("probe = true\n", "", 1))
    # No probe: the limit's default runs at once, a retry with its action.
    assert probe_calls(without) == [("outcome", None), ("limit", "rerun-checks")]


def test_a_project_that_leaves_progress_off_reviewing_has_no_stop_there() -> None:
    """The #170 loop, which level 9 as shipped stops at the second review, runs on in a table
    without progress on reviewing."""
    without = load(V9_TEXT.replace("progress = {}\n", "", 1))
    assert rules_of(without).progress == {"fixing"}
    fakes = review_trace()
    run_until(fakes, without, lambda f: len(f.calls_for("reviewing")) > 3)
    assert all(cause != NO_PROGRESS for _, cause, _, _ in decided(fakes))


def test_a_review_that_blocks_on_no_kind_passes_a_new_security_finding() -> None:
    lenient = load(V9_TEXT.replace('blocking = ["security", "data-loss"]', "blocking = []", 1))
    fakes = blocking_verify()
    assert stopped_or_merged(fakes, lenient) == "merged"
    assert len(fakes.calls_for("reviewing")) == 2  # the full review, then one verify round


def test_a_level_9_table_cannot_strand_an_item() -> None:
    """A stay that gives its slot back leads only to a decision (which sends work through the
    queue for a slot), and a progress guard needs a decision to send a round to."""
    from sortyard.kernel.states import StateTableError

    released_wait = V9_TEXT.replace(
        '[states.waiting]\nowner = "need"', '[states.waiting]\nowner = "need"\nslot = "release"', 1
    )
    with pytest.raises(StateTableError, match="leads only to a decision"):
        load(released_wait)


def test_the_workers_overflow_slot_blocks_whatever_kind_it_is_marked() -> None:
    """A worker that packs by other kinds than the table's (an image before level 9 marks the
    slot `security`) still blocks a review whose table blocks on data-loss only."""
    from sortyard.kernel.item import _verified

    detail = {
        "head": "a" * 40,
        "fixed": "1",
        "new": [{"key": "more-blocking-findings", "text": "3 more", "kind": "security"}],
        "dropped": 3,
    }
    outcome, _ = _verified([{"key": "k1", "text": "t"}], detail, ("data-loss",))
    assert outcome[0] == "findings"
    outcome, _ = _verified([{"key": "k1", "text": "t"}], {**detail, "dropped": 0}, ("data-loss",))
    assert outcome[0] == "approved"
