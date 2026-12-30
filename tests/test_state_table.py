"""Acceptance (SY-V3-STATE-TABLE): the state table cannot declare a state that stalls.

The loader is the rule: these tests feed it the shipped table with one thing broken and expect
it to refuse, naming the state. The shipped table itself is held to HARNESS-V3 section 3.1.
"""

from __future__ import annotations

import asyncio
import pathlib
import re
from datetime import timedelta
from typing import Any

import pytest

from sortyard.kernel import states
from sortyard.kernel.capabilities import CapabilityError, Lane
from sortyard.kernel.capabilities import load as load_lane
from sortyard.kernel.states import (
    StateTable,
    StateTableError,
    from_record,
    load,
    parse_duration,
    shipped,
    shipped_text,
    to_record,
    with_checking_limit,
)
from sortyard.kernel.states import errors as table_errors
from tests.api_harness import running_api
from tests.old_tables import HELD_TEXT, old_table
from tests.pg import requires_postgres
from tests.test_item_workflow import SILENT, Fakes, decided, kernel, one_timer, until

# The item states of HARNESS-V3 section 3.1 and the owner the design gives each.
SECTION_3_1 = {
    "admitted": "scheduler",
    # The planning stage replaced preflight (G3, I116's stage, plan P9): the item's needs and
    # prerequisites are resolved before it takes a slot.
    "planning": "dependency-planner",
    "building": "executor",
    "checking": "ci-adapter",
    "reviewing": "reviewer",
    "fixing": "executor",
    "merging": "merge-adapter",
    "waiting": "need",
    "decision": "decision-service",
    # Not a section 3.1 state: a decision the table may not answer waits on a person here
    # (SY-V3-CHURN-BOUNDED).
    "escalated": "person",
    "merged": None,
    # Not a section 3.1 state: the terminal state of an item the kernel stopped driving
    # (SY-V3-ITEM-WITHDRAW).
    "withdrawn": None,
}
# The one-pass workflow's own stays (SY-DEC-043): a fix of a red check before the review, the
# checks after the fix, and the wait on a need after it. Not section 3.1 states.
ONE_PASS = {
    "fixing-checks": "executor",
    "checking-after-fix": "ci-adapter",
    "waiting-after-fix": "need",
    "waiting-on-ci": "need",
    "waiting-on-base": "need",
    "waiting-on-base-after-fix": "need",
}


def section(text: str, state: str) -> tuple[int, int]:
    """Where `[states.<state>]` starts and ends in the table text."""
    start = text.index(f"[states.{state}]")
    following = text.find("\n[", start + 1)
    return start, len(text) if following == -1 else following


def without(text: str, state: str, key: str) -> str:
    """The table with one key removed from one state."""
    start, end = section(text, state)
    body, count = re.subn(rf"(?m)^{key} = .*\n", "", text[start:end])
    assert count == 1, f"{state} has no {key} line to remove"
    return text[:start] + body + text[end:]


def replaced(text: str, state: str, key: str, value: str) -> str:
    return without(text, state, key).replace(
        f"[states.{state}]\n", f"[states.{state}]\n{key} = {value}\n"
    )


@pytest.mark.parametrize("key", ["owner", "limit", "default", "reason"])
@pytest.mark.parametrize("state", ["building", "admitted", "decision", "waiting"])
def test_loading_fails_for_a_state_without_owner_limit_default_or_reason(
    state: str, key: str
) -> None:
    """Loading fails for a state without owner, limit, default or reason."""
    with pytest.raises(StateTableError, match=rf"state '{state}': has no {key}"):
        load(without(shipped_text(), state, key))


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("owner", '""', "has no owner"),
        ("owner", '"  "', "has no owner"),
        ("limit", '""', "limit must be"),
        ("limit", '"soon"', "not a duration"),
        ("limit", '"0m"', "not a duration"),
        ("limit", '"99999999999d"', "not a duration"),
        ("limit", '"99999d"', "longer than ten years"),
        # No limit counts rounds (SY-DEC-034): the repeat-finding limit is not read any more.
        ("limit", '{ by = "repeat-finding", rounds = 6, low = "1h" }', "no limit counts rounds"),
        ("limit", '"none"', "only a queue state"),
        ("limit", '"same-pass"', "only a decision state"),
        ("limit", '{ by = "risk-tier" }', "a limit table is"),
        ("default", '"none"', "only a queue state"),
        ("default", "{}", "default must be"),
        ("default", '{ to = "nowhere" }', "leads to 'nowhere', which is not a state"),
        ("default", '{ retry = 0, then = "decision" }', "at least 1"),
        ("default", '{ to = "decision", redispatch = true }', "exactly one of"),
        ("reason", '"because"', "is not declared in \\[reasons\\]"),
        ("next", "{}", "has no exit"),
        ("next", '{ built = "@origin" }', "only a decision state"),
    ],
)
def test_loading_fails_for_a_field_that_is_present_but_says_nothing(
    key: str, value: str, message: str
) -> None:
    with pytest.raises(StateTableError, match=f"state 'building': .*{message}"):
        load(replaced(shipped_text(), "building", key, value))


def test_loading_fails_for_a_blocked_state_and_for_a_state_with_no_way_out() -> None:
    blocked = """
[states.{name}]
owner = "nobody"
limit = "1h"
default = {{ to = "decision" }}
reason = "queued"
next = {{ unblocked = "building" }}
"""
    for name in ("blocked", "Blocked", "BLOCKED"):
        with pytest.raises(StateTableError, match="there is no blocked state"):
            load(shipped_text() + blocked.format(name=name))

    # Not called blocked, but it is: its only moves lead back to itself.
    parked = """
[states.parked]
owner = "nobody"
limit = "1h"
default = { redispatch = true }
reason = "queued"
next = { again = "parked" }
"""
    with pytest.raises(StateTableError, match="state 'parked': has no exit"):
        load(shipped_text() + parked)

    # A terminal state ends the item; it cannot also be a place to wait.
    with pytest.raises(StateTableError, match="state 'merged': a terminal state"):
        load(replaced(shipped_text(), "merged", "reason", '"done"\nowner = "nobody"'))

    # A decision answers in its own pass: it cannot hand the item to another decision.
    second = """
[states.appeal]
decision = true
owner = "decision-service"
limit = "same-pass"
default = { answer = "rebuild", reverse = "Decide again.", on-repeat = "escalate" }
reason = "decision-required"
next = { rebuild = "building", escalate = "decision" }
"""
    with pytest.raises(StateTableError, match="cannot lead to a decision"):
        load(shipped_text() + second)

    with pytest.raises(StateTableError, match="exactly one state must be initial"):
        load(without(shipped_text(), "planning", "initial"))
    answer = '{ answer = "resume", reverse = "%s", on-repeat = "%s" }'
    with pytest.raises(StateTableError, match="a default answer needs"):
        load(replaced(shipped_text(), "decision", "default", answer % ("", "wait")))
    # A decision that repeats must lead to a wait on a named need, which always has a limit.
    with pytest.raises(StateTableError, match="on-repeat must lead to a wait on a named need"):
        load(replaced(shipped_text(), "decision", "default", answer % ("Undo it.", "rebuild")))
    with pytest.raises(StateTableError, match="on-repeat must lead to a wait on a named need"):
        load(replaced(shipped_text(), "decision", "default", answer % ("Undo it.", "resume")))
    with pytest.raises(StateTableError, match="on-repeat answer 'ask' is not one of its answers"):
        load(replaced(shipped_text(), "decision", "default", answer % ("Undo it.", "ask")))

    # A state nothing leads to is not part of the machine.
    island = """
[states.island]
owner = "nobody"
limit = "1h"
default = { to = "decision" }
reason = "queued"
next = { rescued = "building" }
"""
    with pytest.raises(StateTableError, match="state 'island': cannot be reached"):
        load(shipped_text() + island)


def test_the_shipped_table_declares_every_section_3_1_state_and_no_blocked_state() -> None:
    """The shipped table declares every section 3.1 state and no blocked state."""
    table = shipped()
    assert {name: state.owner for name, state in table.states.items()} == SECTION_3_1 | ONE_PASS
    assert "blocked" not in {name.lower() for name in table.states}
    assert table.initial == "planning"
    terminal = {name: state.lifecycle for name, state in table.states.items() if state.terminal}
    # Two ways to end, and only one of them is a merged change.
    assert terminal == {"merged": "merged", "withdrawn": None}
    # withdrawn is reached from the decision state and from nowhere else.
    assert [
        (state.name, answer)
        for state in table.states.values()
        for answer, target in state.next.items()
        if target == "withdrawn" or (state.default and state.default.to == "withdrawn")
    ] == [("decision", "withdraw")]

    for state in table.states.values():
        assert state.reason in table.reasons
        if state.terminal:
            continue
        assert state.owner and state.limit and state.default and state.next, state.name

    # The limits and defaults section 3.1 states.
    def limit(name: str) -> timedelta | None:
        declared = table.state(name).limit
        assert declared is not None
        return declared.duration

    def default(name: str) -> tuple[str, str | None, int]:
        declared = table.state(name).default
        assert declared is not None
        return declared.kind, declared.to, declared.retries

    assert limit("checking") == timedelta(minutes=10)
    assert limit("reviewing") == timedelta(minutes=30)
    assert limit("merging") == timedelta(minutes=30)
    assert default("planning") == ("to", "waiting", 0)
    assert limit("planning") == timedelta(minutes=10)
    assert default("building") == ("retry", "decision", 1)
    assert default("checking") == ("retry", "decision", 1)
    # Dispatch the reviewer again, twice; then a decision, not a redispatch for ever.
    assert default("reviewing") == ("retry", "decision", 2)
    assert table.state("reviewing").default.action == "review-failed"  # type: ignore[union-attr]
    assert default("fixing") == ("to", "decision", 0)
    # Update the branch and re-arm, three times; then a decision, not a fourth re-arm.
    assert default("merging") == ("retry", "decision", 3)
    assert table.state("merging").default.action == "update-branch"  # type: ignore[union-attr]
    assert default("waiting") == ("to", "decision", 0)
    building, fixing, waiting = (table.state(n).limit for n in ("building", "fixing", "waiting"))
    assert building is not None and set(building.by_tier) == {"low", "medium", "high"}
    # No round, repeat or no-change count (SY-DEC-034, intent I102): fixing is bounded by time,
    # and the fixer ends the loop itself with stuck, which goes to the decision.
    assert fixing is not None and fixing.kind == "by-risk-tier" and fixing.rounds == 0
    assert set(fixing.by_tier) == {"low", "medium", "high"}
    assert table.state("fixing").next["stuck"] == "decision"
    assert waiting is not None and waiting.kind == "by-need"

    # The decision state answers in the same pass, and its own default says how to reverse it.
    decision = table.state("decision")
    assert decision.limit is not None and decision.limit.kind == "same-pass"
    assert decision.default is not None and decision.default.answer in decision.next
    assert decision.default.reverse
    assert decision.default.on_repeat == "escalate" and decision.next["wait"] == "waiting"
    # What the table may not answer goes to a person: a wait no owner's model call ends.
    assert decision.next["escalate"] == "escalated"
    escalated = table.state("escalated")
    assert (escalated.owner, escalated.kind, escalated.reason) == (
        "person",
        "need",
        "person-must-answer",
    )
    assert "a person must answer" in table.reasons["person-must-answer"]
    # Unanswered by its limit it goes to the decision (SY-V3-ESCALATION-FREES-SLOT), whose
    # shipped policy withdraws it; it is never re-armed.
    assert escalated.default is not None
    assert (escalated.default.kind, escalated.default.to, escalated.default.action) == (
        "to",
        "decision",
        "unanswered",
    )
    assert table.version == 9
    kinds = {name: state.kind for name, state in table.states.items()}
    assert kinds == {
        **dict.fromkeys(["admitted"], "queue"),
        **dict.fromkeys(
            ["planning", "building", "checking", "checking-after-fix", "reviewing", "fixing"],
            "work",
        ),
        **dict.fromkeys(["fixing-checks", "merging"], "work"),
        **dict.fromkeys(["waiting", "waiting-on-ci", "waiting-after-fix", "escalated"], "need"),
        **dict.fromkeys(["waiting-on-base", "waiting-on-base-after-fix"], "need"),
        "decision": "decision",
        **dict.fromkeys(["merged", "withdrawn"], "terminal"),
    }


def test_an_old_tables_round_budget_lives_on_in_its_record_and_the_loader_reads_none() -> None:
    """A table before version 7 had fixing's repeat-finding limit, with a round budget. The
    loader reads no such limit any more (SY-DEC-034); an item started on one carries its table
    as a record, which reads it back as it was, and one recorded before the budget existed
    reads back with none."""
    fixing = '{ by = "repeat-finding", rounds = 6, low = "30m", medium = "1h", high = "2h" }'
    for version in (6, 7):
        v8 = (pathlib.Path(__file__).parent / "item_states_v8.toml").read_text()
        old = v8.replace("version = 8", f"version = {version}")
        assert f"version = {version}" in old
        with pytest.raises(StateTableError, match=r"state .fixing.: .*no limit counts rounds"):
            load(replaced(old, "fixing", "limit", fixing))
    v6 = (pathlib.Path(__file__).parent / "item_states_v6.toml").read_text()
    record = to_record(old_table(v6))
    limit = from_record(record).state("fixing").limit
    assert limit is not None and (limit.kind, limit.rounds) == ("repeat-finding", 6)
    assert "more than 6 findings" in limit.text
    del record["states"]["fixing"]["limit"]["rounds"]
    limit = from_record(record).state("fixing").limit
    assert limit is not None and limit.rounds == 0


def test_a_table_survives_the_trip_into_a_workflow_and_back() -> None:
    """An item keeps the table it was checked with: the record rebuilds it without the loader."""
    table = shipped()
    rebuilt = from_record(to_record(table))
    assert rebuilt.states == table.states
    assert (rebuilt.version, rebuilt.initial, rebuilt.reasons) == (
        table.version,
        table.initial,
        table.reasons,
    )


def test_a_queue_state_has_no_limit_and_reports_its_age_instead() -> None:
    admitted = shipped().state("admitted")
    assert admitted.queue and admitted.limit is not None and admitted.limit.kind == "none"
    assert admitted.default is not None and admitted.default.kind == "none"
    # A queue still has an owner, a reason and an exit.
    assert admitted.owner == "scheduler" and admitted.reason == "queued" and admitted.next
    # Declaring a queue with a limit, or a limit of none without a queue, is refused both ways.
    with pytest.raises(StateTableError, match="only a queue state"):
        load(replaced(shipped_text(), "admitted", "limit", '"1h"'))


def test_durations() -> None:
    assert parse_duration("90s") == timedelta(seconds=90)
    assert parse_duration("7d") == timedelta(days=7)
    for bad in ("", "10", "m", "1.5h", "-5m", "0s", "5 m", "99999999999d", "3651d"):
        with pytest.raises(ValueError, match="not a duration"):
            parse_duration(bad)


def dispatched_without_bound(table: StateTable) -> list[str]:
    """The states whose default dispatches their owner again with no count: a redispatch, or a
    move back to the state itself, on any state but a wait on a named need."""
    return [
        name
        for name, state in table.states.items()
        if state.default is not None
        and state.kind != "need"
        and (state.default.kind == "redispatch" or state.default.to == name)
    ]


def header_rule(text: str) -> str:
    """What the table's header says of a redispatch default, as one line of words."""
    header = text.split("\nversion = ")[0]
    words = " ".join(line.lstrip("#").strip() for line in header.splitlines())
    return " ".join(words.split()).split("{ redispatch = true }")[1].split("{ answer")[0].strip()


def test_no_state_but_a_wait_on_an_outside_event_redispatches_without_bound() -> None:
    """SY-V3-REVIEW-BOUNDED: a redispatch default re-arms the same work for ever, and so does a
    default that moves the item back into the state it left. Only a wait on a named need may do
    so, since an outside event (the need closing, a person's request) ends it; the table's header
    says so as a rule, not an example. Every other state that dispatches its owner again does so
    a counted number of times and then moves on."""
    table = shipped()
    assert dispatched_without_bound(table) == []
    waits = [n for n, s in table.states.items() if s.default and s.default.kind == "redispatch"]
    # escalated ends at its limit since version 3. The base-green waits (sy-red-on-base) are
    # waits on a named need that the base going green ends: a red base is not the change's
    # fault, so their limit dispatches the need owner again rather than ask a person.
    assert waits == ["waiting-on-base", "waiting-on-base-after-fix"]
    assert all(table.states[n].owner == "need" for n in waits)
    for state in table.states.values():
        if state.default is not None and state.default.kind == "retry":
            assert state.default.retries >= 1 and state.default.to != state.name, state.name
    assert header_rule(shipped_text()) == (
        "dispatch the owner again, with a fresh limit: only for a wait on a named need, which an "
        "outside event ends; a work state retries a fixed number of times"
    )
    # The check sees each way round it.
    for default in ("{ redispatch = true }", '{ to = "reviewing" }'):
        looping = load(replaced(shipped_text(), "reviewing", "default", default))
        assert dispatched_without_bound(looping) == ["reviewing"], default
    loose = shipped_text().replace("fresh limit: only", "fresh limit: e.g.")
    assert header_rule(loose) != header_rule(shipped_text())


# A lane's checking limit (sy-lane-check-limit): `check-limit` in its capability file.
def _lane(check_limit: str | int | None) -> Lane:
    from tests.test_capabilities import VALID

    extra = "" if check_limit is None else f"check-limit = {check_limit!r}\n".replace("'", '"')
    return load_lane(VALID.replace('gap-limit = "2h"\n', 'gap-limit = "2h"\n' + extra))


def test_a_lane_check_limit_keeps_its_items_in_checking_and_none_keeps_ten_minutes() -> None:
    import asyncio

    from tests.test_item_workflow import SILENT, Fakes, kernel, one_timer

    async def scenario(limit: str | None, expected: timedelta) -> None:
        fakes = Fakes(script={"checking": [SILENT, SILENT]})
        table = with_checking_limit(shipped(), _lane(limit).check_limit)
        async with kernel(fakes, table) as k:
            identifier = await k.start(table=table)
            one_timer(await k.idle_in(identifier, "checking"), expected)
            assert len(fakes.calls_for("checking")) == 1

    # The checking timer is the lane's limit, so nothing retries before it (30m: past 10m).
    asyncio.run(scenario("30m", timedelta(minutes=30)))
    asyncio.run(scenario(None, timedelta(minutes=10)))  # no declaration: the 10m limit


def test_a_lane_declaring_a_long_check_limit_loads_and_a_malformed_one_is_refused() -> None:
    lane = _lane("150m")
    assert lane.check_limit == timedelta(minutes=150)
    table = with_checking_limit(shipped(), lane.check_limit)
    assert table.states["checking"].limit.duration == timedelta(minutes=150)  # type: ignore[union-attr]
    assert from_record(to_record(table)).states["checking"].limit == table.states["checking"].limit
    assert shipped().states["checking"].limit.duration == timedelta(minutes=10)  # type: ignore[union-attr]
    assert _lane(None).check_limit is None
    assert with_checking_limit(shipped(), None).states["checking"].limit.duration == timedelta(  # type: ignore[union-attr]
        minutes=10
    )
    for bad in ("soon", "0m", "10", "-5m", 30, "30m\n"):
        with pytest.raises(CapabilityError, match="check-limit"):
            _lane(bad)


def test_a_twentieth_fix_round_on_the_same_finding_is_dispatched_like_the_first() -> None:
    """SY-DEC-034 (owner intent I102): nothing counts fix rounds. The checks fail with the same
    finding twenty times; each red goes to a fix, dispatched as the first was (no decision, no
    limit passed), and the item merges once they pass."""
    red = {"outcome": "red", "detail": {"finding": "checks failed: test"}}
    fakes = Fakes(script={"checking": [red] * 20})

    async def scenario() -> Any:
        async with kernel(fakes) as k:
            return await k.result(await k.start())

    assert asyncio.run(scenario())["state"] == "merged"
    fixes = fakes.calls_for("fixing")
    assert len(fixes) == 20 and fakes.questions == []
    shape = {(c["cause"], c["action"], c["detail"]["finding"]) for c in fixes}
    assert shape == {("outcome", None, "checks failed: test")}
    assert len(fixes[19]["history"]) == 20  # the build and nineteen fixes: it sees each


def test_checkings_time_limit_and_an_unanswered_escalations_limit_still_apply() -> None:
    """Time limits on hung work are not round caps and stay (SY-DEC-034): checks that never
    report pass checking's 10 minutes, and a fixer's stuck, escalated to a person, waits on
    escalated's 24 hours, whose default takes it to the decision unanswered."""
    stuck = {"outcome": "stuck", "detail": {"head": "a" * 40, "reason": "needs a spec change"}}
    red = {"outcome": "red", "detail": {"finding": "F-1"}}
    fakes = Fakes(script={"checking": [SILENT, SILENT, red], "fixing": [stuck]})
    fakes.decisions = [None, {"answer": "withdraw", "reverse": "Admit it again."}]

    async def scenario() -> Any:
        async with kernel(fakes) as k:
            identifier = await k.start()
            one_timer(await k.idle_in(identifier, "checking"), timedelta(minutes=10))
            await k.clock.advance(timedelta(minutes=10))
            await until(
                lambda: asyncio.sleep(0, fakes.calls_for("checking")),
                lambda calls: len(calls) == 3,  # the limit's status read, then the rerun
                "the checks rerun",
            )
            escalated = await k.idle_in(identifier, "escalated")
            one_timer(escalated, timedelta(hours=24))
            await k.clock.advance(timedelta(hours=24))
            return await k.result(identifier)

    assert asyncio.run(scenario())["state"] == "withdrawn"
    assert decided(fakes) == [
        ("fixing", "outcome", "escalate", "escalation"),
        ("escalated", "limit", "withdraw", "policy"),
    ]


def test_the_shipped_and_derived_tables_load_with_history_on_building() -> None:
    """CASE 6 (sy-item-layer-prior-attempts-v2): the shipped table loads and is adopted at the
    current rules level with history on building, and the spec and design stage tables derived
    from it carry it too; the earlier shipped table, kept for pinned items, has none there."""
    from sortyard import definitions

    text = shipped_text()
    table = states.load(text)
    errors, record = definitions.check(definitions.STATE_TABLE, text)
    assert errors == [] and record is not None
    # The shipped table stays at level 9; level 10 (auto-direct) is read, adopted only by name.
    assert table.version == definitions.UNSET_TOP == 9 and max(definitions.READ) == 10
    assert table.state("building").history
    assert {"building", "fixing", "fixing-checks"} <= {
        s.name for s in table.states.values() if s.history
    }
    for derived in (states.spec_stage_text(), states.design_stage_text()):
        assert definitions.check(definitions.STATE_TABLE, derived)[0] == []
        assert states.load(derived).state("building").history
    earlier = (pathlib.Path(__file__).parent / "item_states_v9_build_cold.toml").read_text()
    assert not load(earlier).state("building").history


# sy-fix-diff-hold-auto-direct, CASE 5: the decision state's auto-direct key, a rules level 10
# key no shipped table sets. A table without it escalates at the first hold
# (tests/test_fix_diff_review.py); the loader, and so checkDefinition, takes it only at level 10,
# only on a decision state and only for outcomes the table can bring to that decision.
AUTO_DIRECT = 'auto-direct = ["unanswered-after-fix"]\n'
_ALWAYS = 'always-person = { causes = ["no-progress", "output-unavailable"] }\n'


def _auto(text: str | None = None) -> str:
    text = HELD_TEXT if text is None else text  # one whose review holds for a person
    return text.replace("\nversion = 9\n", "\nversion = 10\n").replace(
        _ALWAYS, _ALWAYS + AUTO_DIRECT
    )


def _moved_auto_direct(onto: str) -> str:
    text = _auto()
    assert text.count(AUTO_DIRECT) == 1
    text = text.replace(AUTO_DIRECT, "")
    return text.replace(f"\n[states.{onto}]\n", f"\n[states.{onto}]\n{AUTO_DIRECT}", 1)


def test_no_shipped_table_sets_auto_direct() -> None:
    """Off by default: the shipped table, and the spec-stage and design-stage tables made from
    it, stay at level 9 without the key; an item pinned to any of them replays unchanged."""
    for text in (shipped_text(), states.spec_stage_text(), states.design_stage_text()):
        assert "auto-direct" not in text.split("version = ", 1)[1]
        table = load(text)
        assert table.version == states.RULES_IN_TABLE
        assert all(not s.auto_direct for s in table.states.values())


def test_auto_direct_is_a_level_10_decision_states_key_for_outcomes_the_table_produces() -> None:
    table = load(_auto())
    assert table.version == states.AUTO_DIRECT_LEVEL
    assert table.states["decision"].auto_direct == ("unanswered-after-fix",)
    # Kept on the record an item pins, and absent from the record of a table without it.
    assert from_record(to_record(table)).states["decision"].auto_direct == ("unanswered-after-fix",)
    without = shipped()
    assert without.states["decision"].auto_direct == ()
    assert "auto_direct" not in to_record(without)["states"]["decision"]["rules"]
    # At level 9 the key is refused: a release that cannot replay it never runs such a table.
    with pytest.raises(StateTableError, match=r"'decision'.*auto-direct.*level 10"):
        load(_auto().replace("\nversion = 10\n", "\nversion = 9\n"))
    with pytest.raises(StateTableError, match=r"'reviewing'.*decision state's rules"):
        load(_moved_auto_direct("reviewing"))
    made_up = _auto().replace(AUTO_DIRECT, 'auto-direct = ["never-produced"]\n')
    with pytest.raises(StateTableError, match=r"'decision'.*never-produced"):
        load(made_up)


def test_the_kernels_fix_mode_states_are_the_lanes() -> None:
    from sortyard.lane.worker import FIX, MODES

    assert set(states.FIX_MODE_STATES) == {n for n, m in MODES.items() if m == FIX}


@pytest.fixture(scope="module")
def definitions_api() -> Any:
    from tests.api_harness import running_api

    yield from running_api()


@requires_postgres
def test_check_definition_refuses_auto_direct_off_a_decision_or_for_an_unknown_outcome(
    definitions_api: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sortyard import definitions

    monkeypatch.setenv(definitions.ADOPT_LEVEL_ENV, str(states.AUTO_DIRECT_LEVEL))
    check = "/definitions/state-table/check"
    good = definitions_api.ws("POST", check, "operator", {"text": _auto()})
    assert good.status == 200 and good.body == {"ok": True, "errors": []}, good.body
    for text, named in (
        (_moved_auto_direct("reviewing"), "'reviewing'"),
        (_auto().replace(AUTO_DIRECT, 'auto-direct = ["never-produced"]\n'), "never"),
        # The table's own direct to the terminal merged: never a fix Job (R9).
        (_auto().replace('direct = "@fix"', 'direct = "merged"', 1), "@fix"),
        # At level 9: the key is level 10's.
        (_auto().replace("\nversion = 10\n", "\nversion = 9\n"), "level 10"),
    ):
        bad = definitions_api.ws("POST", check, "operator", {"text": text})
        assert bad.status == 200 and bad.body["ok"] is False, bad.body
        assert any(named in e and "auto-direct" in e for e in bad.body["errors"]), bad.body


@requires_postgres
def test_a_level_10_table_is_adopted_only_when_the_deployment_names_the_level(
    definitions_api: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Off by default: with the adopt setting unset a level 10 table (auto-direct) is refused,
    naming the setting; once the deployment names level 10 (its kernels and workers replay
    the key, no rollback below) it is adopted."""
    from sortyard import definitions

    check = "/definitions/state-table/check"
    monkeypatch.delenv(definitions.ADOPT_LEVEL_ENV, raising=False)
    refused = definitions_api.ws("POST", check, "operator", {"text": _auto()})
    assert refused.status == 200 and refused.body["ok"] is False, refused.body
    assert any(definitions.ADOPT_LEVEL_ENV in e for e in refused.body["errors"]), refused.body
    shipped_ok = definitions_api.ws("POST", check, "operator", {"text": shipped_text()})
    assert shipped_ok.body == {"ok": True, "errors": []}, shipped_ok.body
    monkeypatch.setenv(definitions.ADOPT_LEVEL_ENV, str(states.AUTO_DIRECT_LEVEL))
    adopted = definitions_api.ws("POST", check, "operator", {"text": _auto()})
    assert adopted.body == {"ok": True, "errors": []}, adopted.body


def test_auto_direct_resolves_only_to_a_fix_job() -> None:
    """The table's own direct is one more fix round of the review that held (R9): a decision
    whose direct names anything but @fix (a terminal merged, say), or a review whose findings
    lead to no executor's work state in fix mode, is refused with the key."""
    to_merged = _auto().replace('direct = "@fix"', 'direct = "merged"', 1)
    assert to_merged != _auto()
    with pytest.raises(StateTableError, match=r"'decision'.*auto-direct.*@fix"):
        load(to_merged)
    assert load(to_merged.replace(AUTO_DIRECT, "")).states["decision"].next["direct"] == "merged"
    for to in ("merging", "building"):  # no fix Job: the merge adapter, or a build (not fix mode)
        no_fix = _auto().replace('findings = "fixing", capacity', f'findings = "{to}", capacity')
        assert no_fix != _auto()
        with pytest.raises(StateTableError, match=r"'decision'.*'reviewing'.*no fix Job"):
            load(no_fix)


@requires_postgres
def test_check_definition_holds_auto_direct_to_a_fix_job_without_review_metadata(
    definitions_api: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review finding 3 of run 6: a level 10 table whose review omits the optional review
    metadata (no `review` key) is checked by the same rule as one with it. Through POST
    /definitions/state-table/check it is accepted while its review's findings go to a fix Job
    (where the table's own direct then goes), and refused, naming auto-direct, once they lead
    to the build instead."""
    from sortyard import definitions

    monkeypatch.setenv(definitions.ADOPT_LEVEL_ENV, str(states.AUTO_DIRECT_LEVEL))
    check = "/definitions/state-table/check"
    bare = _auto().replace('review = { blocking = ["security", "data-loss"] }\n', "", 1)
    assert bare != _auto()
    good = definitions_api.ws("POST", check, "operator", {"text": bare})
    assert good.status == 200 and good.body == {"ok": True, "errors": []}, good.body
    to_build = bare.replace('findings = "fixing", capacity', 'findings = "building", capacity')
    assert to_build != bare
    bad = definitions_api.ws("POST", check, "operator", {"text": to_build})
    assert bad.status == 200 and bad.body["ok"] is False, bad.body
    assert any("auto-direct" in e and "no fix Job" in e for e in bad.body["errors"]), bad.body


@requires_postgres
def test_check_definition_refuses_review_findings_that_do_not_go_to_a_fix(
    definitions_api: Any,
) -> None:
    """A review's findings lead to a state that runs in fix mode, whatever the table's level
    and with or without auto-direct: never the build, which starts the work over."""
    check = "/definitions/state-table/check"
    to_build = shipped_text().replace(
        'findings = "fixing", capacity', 'findings = "building", capacity'
    )
    assert to_build != shipped_text()
    bad = definitions_api.ws("POST", check, "operator", {"text": to_build})
    assert bad.status == 200 and bad.body["ok"] is False, bad.body
    assert any(
        "'reviewing'" in e and "fix mode" in e and "'building'" in e for e in bad.body["errors"]
    ), bad.body


# sy-escalated-slot-grace CASE 5: the key `slot = { release-after = "<duration>" }`.
_ESCALATED_SLOT = '[states.escalated]\nowner = "person"\nslot = "release"\n'


def _escalated_slot(slot: str) -> str:
    """The shipped table with escalated's slot rule written as `slot`."""
    text = shipped_text()
    assert text.count(_ESCALATED_SLOT) == 1
    return text.replace(_ESCALATED_SLOT, f'[states.escalated]\nowner = "person"\nslot = {slot}\n')


def test_release_after_loads_beside_release_and_survives_the_workflow_record() -> None:
    """A state that releases may keep its grant for a window (1m to 24h): it still releases
    (work after it goes through the queue), and the window is in the record a workflow keeps.
    `slot = "release"` and states without the key load as before, with no window."""
    table = load(_escalated_slot('{ release-after = "30m" }'))
    escalated = table.state("escalated")
    assert escalated.release and escalated.release_after == timedelta(minutes=30)
    assert from_record(to_record(table)).state("escalated").release_after == timedelta(minutes=30)
    for edge in ('"1m"', '"24h"', '"1d"', '"60s"'):
        assert load(_escalated_slot(f"{{ release-after = {edge} }}")).state("escalated").release
    shipped_escalated = shipped().state("escalated")  # the shipped table does not adopt it
    assert shipped_escalated.release and shipped_escalated.release_after is None
    assert shipped().state("building").release_after is None
    assert "release_after" not in to_record(shipped())["states"]["escalated"]["rules"]


@pytest.mark.parametrize(
    "slot",
    [
        '{ release-after = "59s" }',
        '{ release-after = "25h" }',
        '{ release-after = "2d" }',
        '{ release-after = "0m" }',
        '{ release-after = "soon" }',
        "{ release-after = 30 }",
        "{ }",
        '{ release-after = "30m", other = 1 }',
        '"keep"',
    ],
)
def test_a_slot_rule_outside_the_two_forms_or_the_window_bounds_is_refused(slot: str) -> None:
    with pytest.raises(StateTableError, match="escalated"):
        load(_escalated_slot(slot))


@requires_postgres
def test_check_definition_refuses_release_after_outside_one_minute_to_a_day() -> None:
    """checkDefinition (POST /definitions/state-table/check) answers a table with
    `release-after` from 1m to 24h ok, and one outside those bounds not ok, naming the state."""
    for api in running_api():

        def check(slot: str, api: Any = api) -> dict[str, Any]:
            body = {"text": _escalated_slot(slot)}
            reply = api.ws("POST", "/definitions/state-table/check", "operator", body)
            assert reply.status == 200, reply.body
            return dict(reply.body)

        for good in ('"release"', '{ release-after = "30m" }', '{ release-after = "1m" }'):
            assert check(good) == {"ok": True, "errors": []}
        for bad in ('{ release-after = "30s" }', '{ release-after = "25h" }'):
            found = check(bad)
            assert not found["ok"]
            assert any("escalated" in e and "release-after" in e for e in found["errors"])


def _timed_slot_on(state: str) -> str:
    """The shipped table with `slot = { release-after = "30m" }` on `state` (in place of its
    own slot rule when it has one)."""
    text, header = shipped_text(), f"[states.{state}]\n"
    assert text.count(header) == 1
    start = text.index(header) + len(header)
    end = text.find("\n[", start)
    body = text[start:end].replace('slot = "release"\n', "")
    return text[:start] + 'slot = { release-after = "30m" }\n' + body + text[end:]


@pytest.mark.parametrize(
    "state",
    [
        "decision",  # a pass: a decision on a stay sets the stay's window aside
        "admitted",  # the queue: a grant kept there is dispatched at once
        "merged",  # terminal: an ended item holds no grant
        "planning",  # initial: no grant yet to keep
    ],
)
def test_release_after_is_refused_on_a_state_that_is_no_stay_an_item_waits_in(state: str) -> None:
    """A window is the time a wait on a stay lasts: on a decision, the queue, a terminal state
    or the initial state it would never be one, so the table is refused there, naming the
    state and the key, by `load` and in the full list checkDefinition answers with."""
    text = _timed_slot_on(state)
    with pytest.raises(StateTableError):
        load(text)
    named = [e for e in table_errors(text) if state in e and "release-after" in e]
    assert named, table_errors(text)
    assert "stay an item waits in" in named[0]
    assert load(_escalated_slot('{ release-after = "30m" }')).state("escalated").release_after


@requires_postgres
def test_check_definition_refuses_release_after_on_a_decision() -> None:
    """checkDefinition answers a table with a window on its decision state not ok, naming the
    decision state and the key."""
    for api in running_api():
        body = {"text": _timed_slot_on("decision")}
        reply = api.ws("POST", "/definitions/state-table/check", "operator", body)
        assert reply.status == 200, reply.body
        assert reply.body["ok"] is False
        errors = reply.body["errors"]
        assert any("decision" in e and "stay an item waits in" in e for e in errors), errors


# sy-noncode-route, CASE 1: the non-code workflow's table (states.noncode_stage_text) loads and
# checks, over the shipped table and over the design workflow's, and a table that enters its
# delivered terminal other than by accepted from the delivery review is refused.
def test_the_noncode_table_loads_checks_composes_and_delivers_only_by_accepted() -> None:
    from sortyard import definitions

    for over, change in ((None, "building"), (states.design_stage_text(), "designing")):
        text = states.noncode_stage_text(over)
        table = load(text)
        assert definitions.check(definitions.STATE_TABLE, text)[0] == []
        assert table.state("admitted").next == {"dispatched": "drafting"}
        drafting, review = table.state("drafting"), table.state("delivery-review")
        assert drafting.owner == "author" and review.owner == "delivery-reviewer"
        assert drafting.next["change"] == change
        assert drafting.next["drafted"] == "delivery-review"
        assert review.next["accepted"] == "delivered"
        delivered = table.state("delivered")
        assert delivered.terminal and delivered.lifecycle == "delivered"
        # The change workflow's states keep their owners, and merged is its one merged terminal.
        assert table.state("checking").owner == "ci-adapter"
        assert table.state("reviewing").owner == "reviewer"
        assert table.state("fixing").owner == "executor"
        assert states.merged_states(table) == ["merged"]
        assert states.noncode_route(table) is drafting
    assert states.noncode_route(shipped()) is None

    text = states.noncode_stage_text()
    for wrong in (
        text.replace('revise = "drafting", unaccepted', 'revise = "delivered", unaccepted'),
        text.replace('drafted = "delivery-review"', 'drafted = "delivered"'),
    ):
        with pytest.raises(StateTableError, match=r"'delivered'.*other than by accepted"):
            load(wrong)
        errors, _ = definitions.check(definitions.STATE_TABLE, wrong)
        assert errors and any("accepted" in error for error in errors)


def test_adoption_walks_the_whole_marked_route_of_a_noncode_table() -> None:
    """sy-noncode-route: adoption (and the pin activation reads, `states.noncode_route`) refuses
    a table whose marked route skips the committed draft, leads a delivery stop to code work, or
    leaves a delivery stop no person's exit once code answers are taken away."""
    from sortyard import definitions

    text = states.noncode_stage_text()
    assert definitions.check(definitions.STATE_TABLE, text)[0] == []
    skipped = text.replace(
        'capacity = "waiting" }\n\n[states.delivery-review]',
        'capacity = "delivery-review" }\n\n[states.delivery-review]',
    )
    to_code = text.replace(
        'unaccepted = "decision", needs-direction',
        'unaccepted = "building", needs-direction',
    )
    direct_only = text.replace(
        'needs-direction = ["continue", "withdraw", "wait"]', 'needs-direction = ["direct"]'
    ).replace('unaccepted = ["continue", "direct", "withdraw", "wait"]', 'unaccepted = ["direct"]')
    for wrong, said in (
        (skipped, "no draft"),
        (to_code, "outside the route"),
        (direct_only, "no person's exit"),
    ):
        assert wrong != text
        errors, _ = definitions.check(definitions.STATE_TABLE, wrong)
        assert any(said in error for error in errors), (said, errors)
        assert states.noncode_route(load(wrong)) is None
