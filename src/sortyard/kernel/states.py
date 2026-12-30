"""The state table: loading and checking it (HARNESS-V3 section 3.1, SY-V3-STATE-TABLE).

The item state machine is data (`item_states.toml`). This module turns that data into typed
values and refuses a table that breaks the zero-stall rule: every state an item can wait in has
an owner, a limit, a default at the limit and a typed reason; no state is called blocked; every
state has an exit and a way to a terminal state. A state that fails those checks cannot be
declared, so the rule needs no sweep to enforce it later.

Loading is a pure function of the text. The item workflow is started with the table's text and
loads it again on every replay, so an item keeps the table it started with while the shipped
file changes under it.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import timedelta
from importlib import resources
from typing import Any

ORIGIN = "@origin"
#: A decision answer that sends the item back to the state of the question a person answers
#: (the one an escalation recorded), not to the stay the request interrupted (SY-DEC-040 I117, D3).
ASKED = "@asked"
#: A decision answer that sends the item to work on its branch with a person's words (D3): the
#: fix its review's findings go to once the item had its review, else its build, which
#: continues the branch and leads to the checks and the review. Never to a fix before the
#: review, whose checks would lead straight to the merge.
FIX = "@fix"
#: The decision targets that are not states, resolved by the workflow.
RESOLVED = (ORIGIN, ASKED, FIX)
#: The outcomes of a review that holds its head for a decision (R9): each must lead to one.
HELD_OUTCOMES = ("unanswered-after-fix", "result-unreadable")
#: The outcomes the lane gives a review result no one could read whole, in its order of
#: preference (sortyard.lane.worker._unreadable): a review state takes one of them.
UNREADABLE_FALLBACKS = ("result-unreadable", "unanswered-after-fix", "unrunnable")
#: The owner of a review state.
REVIEWER_OWNER = "reviewer"
#: The lifecycle a merged change records, and the outcome that brings it.
MERGED = "merged"
FORBIDDEN_NAMES = frozenset({"blocked"})
_DURATION = re.compile(r"^(\d{1,9})([smhd])$")
LONGEST = timedelta(days=3650)
_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}
# The fields of a `State` that a record carries as they are.
_PLAIN = ("reason", "owner", "initial", "queue", "decision", "terminal")
_STATE_KEYS = frozenset({*_PLAIN, "limit", "default", "next", "lifecycle"})
_DEFAULT_KEYS = frozenset(
    {"to", "retry", "then", "redispatch", "answer", "reverse", "on-repeat", "action"}
)


#: The first rules level whose rules are all in the table (SY-DEC-040, amended 2026-12-06).
RULES_IN_TABLE = 9
#: The rules level that reads a decision state's `auto-direct` (sy-fix-diff-hold-auto-direct): a
#: table names it only at this level or later, so a release that cannot replay the table's own
#: direct never runs an item pinned to one, and a deployment adopts it only once its setting
#: names this level (sortyard.definitions.ADOPT_LEVEL_ENV). The shipped tables stay below it.
AUTO_DIRECT_LEVEL = 10
#: The work states whose Jobs run in fix mode (sortyard.lane.worker.MODES; a test holds them
#: equal): the only states a review's `findings` may lead to, so findings are handed to a fix,
#: never to a build that starts the work over.
FIX_MODE_STATES = ("fixing", "fixing-checks")
#: A review's outcome (SY-DEC-049): after a fix, no fewer findings of a blocking kind are open than
#: before it, so the attempt is over. The workflow alone gives it, from the review's findings; a
#: review state that takes it leads it to a decision whose `attempt-over` says what follows.
NOT_CLOSER = "not-closer"
#: The answer that ends the item's attempt and builds it again from the base.
RESTART = "restart"
_RULE_KEYS = frozenset(
    {
        "review",
        "probe",
        "history",
        "progress",
        "slot",
        "not-by-table",
        "always-person",
        "running",
        "answers",
        "auto-direct",
        "attempt-over",
    }
)
#: The answer a decision state's `auto-direct` gives (sy-fix-diff-hold-auto-direct): one more fix
#: round, with the held review's findings.
DIRECT = "direct"


# The bounds of `slot = { release-after = "<duration>" }` (sy-escalated-slot-grace).
RELEASE_AFTER_MIN, RELEASE_AFTER_MAX = timedelta(minutes=1), timedelta(hours=24)


class StateTableError(ValueError):
    """The table breaks a rule. The message names the state and the rule."""


def parse_duration(text: str) -> timedelta:
    """`"90s"`, `"10m"`, `"2h"`, `"7d"`: a positive whole number and one unit."""
    match = _DURATION.match(text)
    if not match or int(match.group(1)) == 0:
        raise ValueError(f"not a duration: {text!r} (use a positive number and s, m, h or d)")
    duration = timedelta(**{_UNITS[match.group(2)]: int(match.group(1))})
    if duration > LONGEST:
        raise ValueError(f"not a duration: {text!r} is longer than ten years")
    return duration


@dataclass(frozen=True)
class Limit:
    """How long an item may stay in a state.

    `kind` is `duration`, `by-risk-tier`, `by-need` (`duration` holds its "otherwise"),
    `repeat-finding` (by progress, with a time bound by risk tier in `by_tier` and a round
    budget in `rounds`, 0 for none: only in the record of a table before version 7, which the
    loader no longer reads, SY-DEC-034), `same-pass` or `none`. `text` is the limit in words,
    for records and the tracker view.
    """

    kind: str
    text: str
    duration: timedelta | None = None
    by_tier: Mapping[str, timedelta] = field(default_factory=dict)
    rounds: int = 0


@dataclass(frozen=True)
class Default:
    """What happens when the limit passes.

    `kind` is `to` (move to `to`), `retry` (dispatch the owner again `retries` times, then move
    to `to`), `redispatch` (dispatch the owner again), `answer` (decision: `answer` with how to
    `reverse` it; `on_repeat` is the answer given instead when the same question has just
    had the same answer) or `none` (queue).
    """

    kind: str
    text: str
    to: str | None = None
    retries: int = 0
    answer: str | None = None
    reverse: str | None = None
    on_repeat: str | None = None
    action: str | None = None


@dataclass(frozen=True)
class State:
    name: str
    reason: str
    owner: str | None = None
    limit: Limit | None = None
    default: Default | None = None
    next: Mapping[str, str] = field(default_factory=dict)
    initial: bool = False
    queue: bool = False
    decision: bool = False
    terminal: bool = False
    #: The lifecycle kind recorded when an item enters the state, when the table names one.
    lifecycle: str | None = None
    #: Rules level 9 (SY-DEC-040, amended 2026-12-06): the rules the workflow held in code up
    #: to level 8, set by the table. `review`: the finding kinds that block a verify round
    #: (None: not a review state); `probe`: at the limit the owner is asked once for a status
    #: before the default; `history`: the owner's call carries the item's rounds; `progress`:
    #: entering again on work already done since the last decision is no progress, and
    #: `unchanged_by` names the outcomes whose head may not come back here; `release`: entering
    #: gives the lane slot back; on a decision state, `not_by_table` (outcomes and causes the
    #: table never answers itself) and `always_person` (causes a person answers, whatever else
    #: does). `running` (on a probe state, sy-checking-limit-from-history): a run the owner
    #: reports in progress at the limit is not late; the stay is extended, a limit at a time,
    #: until it has lasted this long (the ceiling). None: the limit is final, as before.
    #: `start` (set by `with_history_limit` when it raises the limit above the table's): the start
    #: window, the table's own limit, at which a head is first probed, so a head no run started
    #: for is found out then, not at the longer limit worked out from history.
    review: tuple[str, ...] | None = None
    probe: bool = False
    history: bool = False
    progress: bool = False
    unchanged_by: tuple[str, ...] = ()
    release: bool = False
    #: `slot = { release-after = "<duration>" }` (sy-escalated-slot-grace): a state that
    #: releases keeps the item's grant as it enters, and gives it back only when the stay has
    #: lasted this long; an answer before then goes on with the grant it held. None: a release
    #: state gives the slot back as it enters (`slot = "release"`).
    release_after: timedelta | None = None
    not_by_table: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    always_person: tuple[str, ...] = ()
    running: timedelta | None = None
    start: timedelta | None = None
    #: On a decision state (D3): by the cause of a question, the answers a person may give it.
    #: Empty: the table names none, and any of its answers is asked for as before.
    answers: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    #: On a decision state (sy-fix-diff-hold-auto-direct): the outcomes the table answers `direct`
    #: itself, once per item, handing the fix the held review's findings whole. A second such
    #: question on the item goes to a person as before. Empty: none (a person answers).
    auto_direct: tuple[str, ...] = ()
    #: On a decision state (SY-DEC-049): the answers the table gives an attempt that ended without
    #: progress (`NOT_CLOSER`). `again`: it is the first, or ended with fewer blocking findings
    #: open than the attempt before it; `stop`: it ended with no fewer. None: no such rule.
    attempt_over: Mapping[str, str] | None = None

    @property
    def kind(self) -> str:
        """What kind of state this is: terminal, decision, queue, need (a wait on a named
        need) or work."""
        flag = next((name for name in ("terminal", "decision", "queue") if getattr(self, name)), "")
        return flag or ("need" if self.limit and self.limit.kind == "by-need" else "work")


@dataclass(frozen=True)
class StateTable:
    version: int
    reasons: Mapping[str, str]
    states: Mapping[str, State]
    initial: str
    text: str
    #: Rules level 9: `[history]`, the outcomes that end a round (`rounds`), how many rounds
    #: are kept (`keep`) and the characters kept of what a round said (`said`). None: none.
    history: Mapping[str, Any] | None = None
    #: The decision a person's request is put to, as its record names it (`to_record`). None:
    #: the decision state whose name sorts first, whatever order the states are in
    #: (`request_decision`).
    request_decision: str | None = None

    def state(self, name: str) -> State:
        return self.states[name]


def _fail(state: str, message: str) -> StateTableError:
    return StateTableError(f"state {state!r}: {message}")


def _limit(name: str, raw: Any) -> Limit:
    if isinstance(raw, Mapping):
        by = raw.get("by")
        rest = {str(key): value for key, value in raw.items() if key != "by"}
        if by not in ("risk-tier", "need"):  # repeat-finding is read no more (SY-DEC-034)
            raise _fail(
                name, f"no limit is by {by!r}: by risk-tier or need; no limit counts rounds"
            )
        try:
            durations = {key: parse_duration(str(value)) for key, value in rest.items()}
        except ValueError as error:
            raise _fail(name, f"limit: {error}") from None
        text = ", ".join(f"{key} {value}" for key, value in rest.items())
        if by == "risk-tier" and durations:
            return Limit("by-risk-tier", f"by risk tier: {text}", by_tier=durations)
        if by == "need" and set(durations) == {"otherwise"}:
            return Limit("by-need", f"set by the need, {text}", duration=durations["otherwise"])
        raise _fail(
            name,
            'a limit table is { by = "risk-tier", <tier> = <duration>, ... } '
            'or { by = "need", otherwise = <duration> } (no limit counts rounds: SY-DEC-034)',
        )
    if not isinstance(raw, str) or not raw:
        raise _fail(name, "limit must be a duration, a keyword or a table")
    if raw in ("none", "same-pass"):
        return Limit(raw, raw)
    try:
        return Limit("duration", raw, duration=parse_duration(raw))
    except ValueError as error:
        raise _fail(name, f"limit: {error}") from None


def _default(name: str, raw: Any) -> Default:
    if raw == "none":
        return Default("none", "none")
    if not isinstance(raw, Mapping) or not raw:
        raise _fail(name, 'default must be a table (to, retry/then, redispatch, answer) or "none"')
    unknown = set(raw) - _DEFAULT_KEYS
    if unknown:
        raise _fail(name, f"default has unknown keys {sorted(unknown)}")
    action = raw.get("action")
    if action is not None and (not isinstance(action, str) or not action):
        raise _fail(name, "default action must be a word")
    shape = frozenset(raw) - {"action"}
    suffix = f" ({action})" if action else ""
    if shape == {"to"} and isinstance(raw["to"], str):
        return Default("to", f"to {raw['to']}{suffix}", to=raw["to"], action=action)
    if shape == {"retry", "then"} and isinstance(raw["then"], str):
        retries = raw["retry"]
        if not isinstance(retries, int) or isinstance(retries, bool) or retries < 1:
            raise _fail(name, "default retry must be a whole number of at least 1")
        text = f"retry {retries}, then {raw['then']}{suffix}"
        return Default("retry", text, to=raw["then"], retries=retries, action=action)
    if shape == {"redispatch"} and raw["redispatch"] is True:
        return Default("redispatch", f"redispatch{suffix}", action=action)
    if shape == {"answer", "reverse", "on-repeat"}:
        answer, reverse, on_repeat = raw["answer"], raw["reverse"], raw["on-repeat"]
        if not isinstance(answer, str) or not isinstance(reverse, str) or not reverse.strip():
            raise _fail(name, "a default answer needs the answer and how to reverse it")
        if not isinstance(on_repeat, str):
            raise _fail(name, "on-repeat names the answer given when a decision repeats")
        text = f"answer {answer}; {on_repeat} when it repeats"
        return Default("answer", text, answer=answer, reverse=reverse, on_repeat=on_repeat)
    raise _fail(
        name,
        "default must be exactly one of: to; retry and then; redispatch = true; "
        "answer, reverse and on-repeat",
    )


def _state(name: str, raw: Any, reasons: Mapping[str, str]) -> State:
    if name.strip().lower() in FORBIDDEN_NAMES:
        raise _fail(name, "there is no blocked state; an item waits on a named need or a decision")
    if not isinstance(raw, Mapping):
        raise _fail(name, "must be a table")
    unknown = set(raw) - _STATE_KEYS
    if unknown:
        raise _fail(name, f"unknown keys {sorted(unknown)}")
    reason = raw.get("reason")
    if not isinstance(reason, str) or not reason:
        raise _fail(name, "has no reason")
    if reason not in reasons:
        raise _fail(name, f"reason {reason!r} is not declared in [reasons]")
    flags = {key: raw.get(key, False) for key in ("initial", "queue", "decision", "terminal")}
    for key, value in flags.items():
        if not isinstance(value, bool):
            raise _fail(name, f"{key} must be true or false")
    next_raw = raw.get("next", {})
    if not isinstance(next_raw, Mapping) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in next_raw.items()
    ):
        raise _fail(name, "next must map outcomes to state names")
    transitions = dict(next_raw)
    lifecycle = raw.get("lifecycle")
    if lifecycle is not None and (not isinstance(lifecycle, str) or not lifecycle):
        raise _fail(name, "lifecycle names the lifecycle kind of entering the state")

    if flags["terminal"]:
        extra = sorted(set(raw) & {"owner", "limit", "default", "next", "initial", "queue"})
        if extra or flags["decision"]:
            raise _fail(
                name, f"a terminal state ends the item and declares no {extra or 'decision'}"
            )
        return State(name, reason, terminal=True, lifecycle=lifecycle)

    for required in ("owner", "limit", "default"):
        if required not in raw:
            raise _fail(name, f"has no {required}")
    owner = raw["owner"]
    if not isinstance(owner, str) or not owner.strip():
        raise _fail(name, "has no owner")
    limit = _limit(name, raw["limit"])
    default = _default(name, raw["default"])
    if not transitions:
        raise _fail(name, "has no exit: next is empty")

    for holds, flag, why in (
        (limit.kind == "none", "queue", 'only a queue state (queue = true) has limit "none"'),
        (default.kind == "none", "queue", 'only a queue state has default "none"'),
        (limit.kind == "same-pass", "decision", 'only a decision state has limit "same-pass"'),
        (default.kind == "answer", "decision", "only a decision state has a default answer"),
    ):
        if holds != flags[flag]:
            raise _fail(name, f"{why}, and it must")
    for which, answer in (("default", default.answer), ("on-repeat", default.on_repeat)):
        if flags["decision"] and answer not in transitions:
            raise _fail(name, f"{which} answer {answer!r} is not one of its answers")
    if not flags["decision"] and ORIGIN in transitions.values():
        raise _fail(name, f"only a decision state may send an item back to {ORIGIN}")
    for token in (ASKED, FIX):
        if not flags["decision"] and token in transitions.values():
            raise _fail(name, f"only a decision state may send an item to {token}")
    if flags["decision"] and (flags["initial"] or flags["queue"]):
        raise _fail(name, "a decision state is neither the initial state nor a queue")
    return State(
        name,
        reason,
        owner=owner,
        limit=limit,
        default=default,
        next=transitions,
        lifecycle=lifecycle,
        **flags,  # terminal is False here
    )


def _words(name: str, key: str, raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, list) or not all(isinstance(w, str) and w for w in raw):
        raise _fail(name, f"{key} is a list of words")
    return tuple(raw)


def _rules(name: str, raw: Mapping[str, Any], state: State) -> State:
    """The level 9 rule keys of a state, on the state the other keys made."""
    rules: dict[str, Any] = {}
    if "review" in raw:
        review = raw["review"]
        if not isinstance(review, Mapping) or set(review) != {"blocking"}:
            raise _fail(name, 'review is { blocking = ["<finding kind>", ...] }')
        rules["review"] = _words(name, "review.blocking", review["blocking"])
    for flag in ("probe", "history"):
        if flag in raw:
            if not isinstance(raw[flag], bool):
                raise _fail(name, f"{flag} must be true or false")
            rules[flag] = raw[flag]
    if "progress" in raw:
        progress = raw["progress"]
        if not isinstance(progress, Mapping) or set(progress) - {"unchanged-by"}:
            raise _fail(name, 'progress is {} or { unchanged-by = ["<outcome>", ...] }')
        rules["progress"] = True
        rules["unchanged_by"] = _words(name, "unchanged-by", progress.get("unchanged-by", []))
    if "slot" in raw:
        slot = raw["slot"]
        if isinstance(slot, Mapping) and set(slot) == {"release-after"}:
            if state.kind in ("decision", "queue", "terminal") or state.initial:
                # The window is a stay's own, kept while the item waits there: a decision is a
                # pass (a decision on the stay sets the stay's window aside), a queued item
                # holding its grant is dispatched at once, an ended one holds none, and an
                # item holds none before its first grant. A window on any of them would never
                # be the time a wait lasted (sy-escalated-slot-grace).
                raise _fail(
                    name,
                    f"slot.release-after is for a stay an item waits in, not a {state.kind}"
                    f"{' or the initial' if state.initial else ''} state",
                )
            rules["release_after"] = _release_after(name, slot["release-after"])
        elif slot != "release":
            raise _fail(name, 'slot is "release" or { release-after = "<duration>" }')
        rules["release"] = True
    if "not-by-table" in raw:
        never = raw["not-by-table"]
        if not isinstance(never, Mapping) or set(never) - {"outcomes", "causes"}:
            raise _fail(name, "not-by-table is { outcomes = [...], causes = [...] }")
        rules["not_by_table"] = {k: _words(name, f"not-by-table.{k}", v) for k, v in never.items()}
    if "always-person" in raw:
        always = raw["always-person"]
        if not isinstance(always, Mapping) or set(always) != {"causes"}:
            raise _fail(name, "always-person is { causes = [...] }")
        rules["always_person"] = _words(name, "always-person.causes", always["causes"])
    if "running" in raw:
        if not rules.get("probe", state.probe) or not isinstance(raw["running"], str):
            raise _fail(name, 'running = "<duration>" is the ceiling of a probe = true state')
        try:
            rules["running"] = parse_duration(raw["running"])
        except ValueError as error:
            raise _fail(name, f"running: {error}") from None
        limit = state.limit
        if limit is None or limit.kind != "duration" or limit.duration is None:
            raise _fail(name, "running is the ceiling of a state whose limit is a duration")
        if rules["running"] < limit.duration:
            why = f"running ({raw['running']}) is shorter than its limit ({limit.text})"
            raise _fail(name, why)
    if "answers" in raw:
        offered = raw["answers"]
        if not isinstance(offered, Mapping) or not offered:
            raise _fail(name, 'answers is { <cause> = ["<answer>", ...], ... }')
        rules["answers"] = {str(k): _words(name, f"answers.{k}", v) for k, v in offered.items()}
        for cause, words in rules["answers"].items():
            if unknown := sorted(set(words) - set(state.next)):
                raise _fail(name, f"answers.{cause} names {unknown}, which are not its answers")
    if "auto-direct" in raw:
        rules["auto_direct"] = _words(name, "auto-direct", raw["auto-direct"])
        if state.decision and state.next.get(DIRECT) != FIX:
            # The table's own direct is one more fix round (R9): never a terminal, a merge or
            # anything else a direct could name.
            raise _fail(name, f"auto-direct answers {DIRECT}, which must lead to {FIX}")
    if "attempt-over" in raw:
        over = raw["attempt-over"]
        if not isinstance(over, Mapping) or set(over) != {"again", "stop"}:
            raise _fail(name, 'attempt-over is { again = "<answer>", stop = "<answer>" }')
        if unknown := sorted(str(a) for a in over.values() if a not in state.next):
            raise _fail(name, f"attempt-over names {unknown}, which are not its answers")
        rules["attempt_over"] = {str(key): str(answer) for key, answer in over.items()}
    decides = {"not_by_table", "always_person", "answers", "auto_direct", "attempt_over"}
    decides &= set(rules)
    if decides and not state.decision:
        raise _fail(
            name,
            "not-by-table, always-person, answers, auto-direct and attempt-over are a decision"
            " state's rules",
        )
    if state.terminal and rules:
        raise _fail(name, "a terminal state has no rules")
    if state.decision and set(rules) - decides:
        raise _fail(
            name,
            "a decision state takes only not-by-table, always-person, answers, auto-direct and"
            " attempt-over",
        )
    return replace(state, **rules)


def _release_after(name: str, raw: Any) -> timedelta:
    """The window of `slot = { release-after = "<duration>" }`: RELEASE_AFTER_MIN to
    RELEASE_AFTER_MAX (a person's wait must not hold the lane still for long, SY-DEC-019)."""
    try:
        window = parse_duration(raw) if isinstance(raw, str) else None
    except ValueError as error:
        raise _fail(name, f"slot.release-after: {error}") from None
    if window is None or not RELEASE_AFTER_MIN <= window <= RELEASE_AFTER_MAX:
        raise _fail(name, f"slot.release-after is a duration from 1m to 24h, not {raw!r}")
    return window


def _history(raw: Any) -> Mapping[str, Any]:
    if not isinstance(raw, Mapping) or set(raw) != {"rounds", "keep", "said"}:
        raise StateTableError("[history] is { rounds = [...], keep = <n>, said = <n> }")
    rounds = _words("[history]", "rounds", raw["rounds"])
    for key in ("keep", "said"):
        value = raw[key]
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise StateTableError(f"[history] {key} is a whole number of at least 1")
    return {"rounds": list(rounds), "keep": raw["keep"], "said": raw["said"]}


def _targets(state: State) -> set[str]:
    targets = set(state.next.values())
    if state.default is not None and state.default.to is not None:
        targets.add(state.default.to)
    return targets


#: The owner of a planning stage (G3, I116's stage, plan P9): it resolves an item's needs and
#: prerequisite items before the item takes a lane slot.
PLANNER_OWNER = "dependency-planner"
#: The owner of the build and fix Jobs: the fix an `auto-direct` leads to is one of its states.
EXECUTOR_OWNER = "executor"
#: The owner of a state only a person's decision request leaves (sortyard.kernel.item).
PERSON_OWNER = "person"
#: The outcome a held fix-diff review gives on a table without unanswered-after-fix.
UNANSWERED_AFTER_FIX, UNRUNNABLE = "unanswered-after-fix", "unrunnable"
#: The planner's outcome for a need the lane file does not declare: a table whose planning stage
#: takes it leads it to a decision, which asks a person (G3).
UNKNOWN_NEED = "unknown-need"
#: How a gap item's output begins a person's add-to-set request (the lane-file change asked
#: for, sortyard.kernel.policy), so the planner tells it from a probe's or a build's gap item.
ADD_TO_SET_REQUEST = "a person answered add-to-set"


def _asks_unknown(state: State, states: Mapping[str, State]) -> bool:
    """Whether a planner's state leads `unknown-need` to a decision, which asks a person."""
    target = state.next.get(UNKNOWN_NEED)
    return target is not None and target in states and states[target].decision


def planned_queue(table: StateTable) -> State | None:
    """The queue a planning stage leads to, or None when the table has no planning stage: its
    initial state gives the slot back (`slot = "release"`) and leads to a queue (G3). No table
    before G3 has one (a release state could then lead only to a decision), so work that goes
    through the queue on a table without one goes, as it did, to the initial state."""
    first = table.state(table.initial)
    if not first.release:
        return None
    queues = [table.states[t] for t in sorted(_targets(first)) if t in table.states]
    return next((s for s in queues if s.queue), None)


def plans(table: StateTable) -> bool:
    """Whether the table plans an item before it queues: a planning stage the planner owns,
    which asks a person about a need the lane file does not declare (so admission need not
    refuse one). One that does not lead `unknown-need` to a decision does not ask, so an
    undeclared need is refused at admission, as on a table without a planning stage."""
    first = table.state(table.initial)
    return (
        planned_queue(table) is not None
        and first.owner == PLANNER_OWNER
        and _asks_unknown(first, table.states)
    )


def load(text: str) -> StateTable:
    """Parse and check a state table; raise `StateTableError` naming the first broken rule."""
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise StateTableError(f"not valid TOML: {error}") from None
    version = raw.get("version")
    if not isinstance(version, int) or isinstance(version, bool):
        raise StateTableError("the table has no version number")
    reasons_raw = raw.get("reasons")
    if not isinstance(reasons_raw, Mapping) or not reasons_raw:
        raise StateTableError("the table declares no [reasons]")
    reasons = {str(key): str(value) for key, value in reasons_raw.items()}
    states_raw = raw.get("states")
    if not isinstance(states_raw, Mapping) or not states_raw:
        raise StateTableError("the table declares no states")
    states = {
        str(name): _state_at(version, str(name), body, reasons) for name, body in states_raw.items()
    }
    history = None
    # Below level 9 a top-level [history] is ignored, as the releases before level 9 ignored
    # every top-level key they do not read: a stored level 8 table that has one still loads.
    if "history" in raw and version >= RULES_IN_TABLE:
        history = _history(raw["history"])
    if any(state.history for state in states.values()) and history is None:
        raise StateTableError("a state carries history = true, and the table has no [history]")
    deciding = [state.name for state in states.values() if state.decision]
    for state in states.values():
        # A round of no progress goes to the decision: there must be one to go to.
        if state.progress and not deciding:
            raise _fail(state.name, "progress sends a round to the decision; the table has none")
        # A stay that gave its slot back holds none: it may only lead to a decision, which
        # sends work after it through the queue (the scheduler grants a slot again), to the
        # queue itself, or to another stay that holds none (G3: planning and its wait come
        # before the queue).
        slotless = [t for t in _targets(state) if t in states]
        if state.release and not all(
            states[t].decision or states[t].queue or states[t].release for t in slotless
        ):
            raise _fail(
                state.name,
                'a slot = "release" state leads only to a decision, the queue or'
                ' another slot = "release" state',
            )

    initial = [state.name for state in states.values() if state.initial]
    if len(initial) != 1:
        raise StateTableError(f"exactly one state must be initial; found {initial}")
    if not any(state.terminal for state in states.values()):
        raise StateTableError("the table has no terminal state")
    for state in states.values():
        for target in sorted(_targets(state)):
            if target in RESOLVED:
                continue
            if target not in states:
                raise _fail(state.name, f"leads to {target!r}, which is not a state")
            if state.decision and states[target].decision:
                raise _fail(
                    state.name, "a decision answers in one pass; it cannot lead to a decision"
                )
        # A review that held its head (R9: a fix's diff with a security or data-loss finding
        # open, or a result not read whole) stops at a decision, which a person or the table's
        # auto-direct answers with the held findings: never straight on to a fix (or any other
        # work) that would be sent without them.
        for held in HELD_OUTCOMES:
            routed = state.next.get(held)
            if routed is not None and (routed not in states or not states[routed].decision):
                raise _fail(
                    state.name,
                    f"{held} must lead to a decision, not {routed!r}: a held review is never"
                    " sent on without its findings",
                )
        # A review that takes none of the outcomes the lane gives a result no one could read
        # whole (R9, review-result-lost-on-repack) ends that stay by its default: one that leads
        # to a fix or a build would send the executor on without the review's findings.
        fallen = state.default.to if state.default is not None else None
        if (
            (state.owner == REVIEWER_OWNER or state.review is not None)
            and not any(o in state.next for o in UNREADABLE_FALLBACKS)
            and fallen in states
            and states[fallen].owner == EXECUTOR_OWNER
        ):
            raise _fail(
                state.name,
                f"a review that takes none of {', '.join(UNREADABLE_FALLBACKS)} may not default"
                f" to {fallen!r}: a result no one read whole would send a fix without findings",
            )
        if NOT_CLOSER in state.next:
            judged = states.get(state.next[NOT_CLOSER])
            if state.review is None or judged is None or not judged.decision:
                raise _fail(
                    state.name,
                    f"{NOT_CLOSER} is a review state's outcome (review.blocking says what is"
                    " counted) and leads to a decision",
                )
        reviews = state.owner == REVIEWER_OWNER or state.review is not None
        if reviews and UNANSWERED_AFTER_FIX not in state.next:
            # A review of a fix's diff that holds a security or data-loss finding on a table
            # without unanswered-after-fix gives unrunnable (sortyard.lane.worker
            # fix_diff_bounded), and one with no route for it ends by its default: neither may
            # send the executor on with the held findings open (R9).
            fell = state.next.get(UNRUNNABLE) or (
                state.default.to if state.default is not None else None
            )
            if fell in states and states[fell].owner == EXECUTOR_OWNER:
                raise _fail(
                    state.name,
                    f"a review that does not take {UNANSWERED_AFTER_FIX} may not lead"
                    f" {UNRUNNABLE} (or its default) to {fell!r}: a held security finding"
                    " would go on to the executor without a person",
                )
        if (
            reviews
            and not any(s.decision for s in states.values())
            and not any(s.owner == PERSON_OWNER for s in states.values())
        ):
            # A person-only review outcome on a table with no decision stops in a state a
            # person owns (an ask, which gives the lane slot back): the table needs one.
            raise _fail(
                state.name,
                "a table with a review and no decision needs a state the person owns",
            )
        if state.owner == PLANNER_OWNER and not _asks_unknown(state, states):
            # The planner answers unknown-need for a need the lane file does not declare (one
            # a build found, too): only a person can say what the item does without it.
            raise _fail(state.name, f"the planner's {UNKNOWN_NEED} must lead to a decision")
        if state.decision:
            # A repeated decision must put a timer between its rounds: its on-repeat answer
            # leads to a wait on a named need, which always has a limit.
            assert state.default is not None and state.default.on_repeat is not None
            repeat_target = state.next[state.default.on_repeat]
            if repeat_target in RESOLVED or states[repeat_target].kind != "need":
                raise _fail(state.name, "on-repeat must lead to a wait on a named need")
            _check_attempt_over(state, states)
            # An outcome the table answers direct itself must be one the table can bring here:
            # an outcome of another state that leads to this decision.
            brought = {
                o
                for s in states.values()
                if not s.decision
                for o, t in s.next.items()
                if t == state.name
            }
            if unknown := sorted(set(state.auto_direct) - brought):
                raise _fail(
                    state.name,
                    f"auto-direct names {unknown}, which no state's outcome leads here",
                )
            # Each state that brings such an outcome here is a review whose findings go to a fix
            # Job: the table's own direct sends the item there, with the held findings.
            for s in states.values():
                if s.decision or not any(
                    o in state.auto_direct and t == state.name for o, t in s.next.items()
                ):
                    continue
                fix = states.get(s.next.get("findings", ""))
                if (
                    fix is None
                    or fix.decision
                    or fix.terminal
                    or fix.queue
                    or (fix.owner != EXECUTOR_OWNER)
                    or fix.name not in FIX_MODE_STATES
                ):
                    raise _fail(
                        state.name,
                        f"auto-direct: state {s.name!r} brings {sorted(state.auto_direct)} here, "
                        "and its findings lead to no fix Job (a work state the executor owns "
                        f"that runs in fix mode: {list(FIX_MODE_STATES)})",
                    )

    # The non-code workflow's delivery (sy-noncode-route): a state that records `delivered` is a
    # terminal no item starts in, entered only by `accepted` from the delivery reviewer, or by
    # `completed` from the command runner (sy-command-runs).
    for state in states.values():
        if state.lifecycle != DELIVERED:
            continue
        if not state.terminal or state.initial:
            raise _fail(state.name, "a delivered state is a terminal no item starts in")
        for other in states.values():
            fallen = other.default.to if other.default is not None else None
            if fallen == state.name or any(
                target == state.name
                and (outcome, other.owner)
                not in ((ACCEPTED, DELIVERY_REVIEWER_OWNER), (COMPLETED, COMMAND_OWNER))
                for outcome, target in other.next.items()
            ):
                raise _fail(
                    state.name,
                    f"is entered by {other.name!r} other than by {ACCEPTED} from the"
                    f" {DELIVERY_REVIEWER_OWNER} (or {COMPLETED} from the {COMMAND_OWNER})",
                )

    # Every state has a way to a terminal state. A decision's "back to where it came from" is
    # not counted: an exit has to lead somewhere by itself.
    edges = {state.name: _targets(state) for state in states.values()}
    leads_from: dict[str, set[str]] = {}
    for name, targets in edges.items():
        for target in targets:
            leads_from.setdefault(target, set()).add(name)
    ends = {state.name for state in states.values() if state.terminal}
    for start, graph, why, skip in (
        (ends, leads_from, "has no exit: no path from it reaches a terminal state", set()),
        ({initial[0]}, edges, "cannot be reached from the initial state", set(RESOLVED)),
    ):
        seen, todo = set(start), list(start)
        while todo:
            more = graph.get(todo.pop(), set()) - seen - skip
            seen |= more
            todo += more
        for name in states:
            if name not in seen:
                raise _fail(name, why)
    return StateTable(version, reasons, states, initial[0], text, history)


def _check_attempt_over(state: State, states: Mapping[str, State]) -> None:
    """A decision's `attempt-over` (SY-DEC-049) against the rest of the table: it is there exactly
    when a review leads `not-closer` here, `stop` ends the item or waits (never more work: an
    attempt no closer than the last would go round for ever), and `again` does so too or is
    `restart`, the one answer that starts a new attempt. Nothing merges with a blocking finding
    open: in such a table only a stay's own `merged` outcome (the merge adapter's, or a merge GitHub
    shows of a stay a person owns) enters a state that records one, never an answer, a wait's
    end or a default."""
    brings = [
        s.name for s in states.values() if not s.decision and s.next.get(NOT_CLOSER) == state.name
    ]
    if bool(brings) != (state.attempt_over is not None):
        raise _fail(
            state.name,
            f"attempt-over says what follows a review's {NOT_CLOSER}: a decision has it exactly"
            f" when a review leads {NOT_CLOSER} to it",
        )
    for end in states.values() if state.attempt_over is not None else ():
        if end.lifecycle != MERGED:
            continue
        for other in states.values():
            fallen = other.default.to if other.default is not None else None
            if fallen == end.name or any(
                target == end.name and (other.decision or outcome != MERGED)
                for outcome, target in other.next.items()
            ):
                raise _fail(
                    end.name,
                    f"is entered by {other.name!r} other than by the outcome {MERGED!r}:"
                    " with attempt-over, no answer, wait or default records a merge",
                )
    for when, answer in (state.attempt_over or {}).items():
        if when == "again" and answer == RESTART:
            continue
        to = states.get(state.next[answer])
        if to is None or to.kind not in ("terminal", "need"):
            raise _fail(
                state.name,
                f"attempt-over: {when} = {answer!r} must end the item or wait"
                + (f", or be {RESTART!r}" if when == "again" else ""),
            )


def _state_at(version: int, name: str, raw: Any, reasons: Mapping[str, str]) -> State:
    """A state as `_state` reads it, with its rule keys when the table is at level 9."""
    if not isinstance(raw, Mapping):
        return _state(name, raw, reasons)
    keys = _RULE_KEYS & set(raw)
    if keys and version < RULES_IN_TABLE:
        raise _fail(name, f"{sorted(keys)}: rules level {RULES_IN_TABLE} keys (version = 9)")
    if "auto-direct" in raw and version < AUTO_DIRECT_LEVEL:
        raise _fail(
            name,
            f"auto-direct is a rules level {AUTO_DIRECT_LEVEL} key "
            f"(version = {AUTO_DIRECT_LEVEL}); this table is level {version}",
        )
    state = _state(name, {k: v for k, v in raw.items() if k not in _RULE_KEYS}, reasons)
    return _rules(name, raw, state) if keys else state


def errors(text: str) -> list[str]:
    """Every broken rule of a table that can be found, the loader's first among them: each
    state is checked on its own, so one broken state does not hide another. Rules across
    states (exits, reachability, a decision leading to a decision) are found once every state
    passes on its own. Empty when `load` accepts the text."""
    try:
        load(text)
    except StateTableError as error:
        first = str(error)
    else:
        return []
    raw = tomllib.loads(text)  # load got past parsing, or its first error says otherwise
    reasons_raw, states_raw = raw.get("reasons"), raw.get("states")
    if not isinstance(reasons_raw, Mapping) or not isinstance(states_raw, Mapping):
        return [first]
    reasons = {str(key): str(value) for key, value in reasons_raw.items()}
    found = [first]
    for name, body in states_raw.items():
        try:
            level = raw.get("version")
            _state_at(level if isinstance(level, int) else 0, str(name), body, reasons)
        except StateTableError as error:
            if str(error) not in found:
                found.append(str(error))
    return found


def _seconds(value: timedelta | None) -> float | None:
    return None if value is None else value.total_seconds()


def _duration(value: float | None) -> timedelta | None:
    return None if value is None else timedelta(seconds=value)


def request_decision(table: StateTable) -> State | None:
    """The decision state the item workflow puts a person's request to (and every other way to
    "the" decision: a recheck's no new head, say), and the one whose routes say what a request
    may be answered (policy.rechecks). It is the decision the table's record
    names (`to_record`), else the decision state whose name sorts first. Never the order the
    states come in: a table loaded from TOML has them in its TOML order, one restored from a
    jsonb `table_record` (a pin, a definition) in jsonb key order, and a workflow's input in
    the order its record was made from; a record made before the name was kept names none, and
    each of them must pick the same one. None: the table has no decision state."""
    named = table.states.get(table.request_decision or "")
    if named is not None and named.decision:
        return named
    deciding = sorted(name for name, state in table.states.items() if state.decision)
    return table.states[deciding[0]] if deciding else None


def to_record(table: StateTable) -> dict[str, Any]:
    """The checked table as plain JSON values, for handing to a workflow.

    A workflow keeps the record it started with and rebuilds the table from it on every replay
    with `from_record`, which checks nothing. So an item is never refused, mid-flight, by rules
    the loader gained after the item started.
    """
    states: dict[str, Any] = {}
    for state in table.states.values():
        limit, default = state.limit, state.default
        states[state.name] = {
            **{key: getattr(state, key) for key in (*_PLAIN, "lifecycle")},
            "next": dict(state.next),
            "limit": limit
            and {
                **asdict(limit),  # its durations as seconds:
                "duration": _seconds(limit.duration),
                "by_tier": {tier: _seconds(value) for tier, value in limit.by_tier.items()},
            },
            "default": default and asdict(default),  # read back as `Default(**default)`
        }
        if table.version >= RULES_IN_TABLE:  # an older record is exactly what it always was
            states[state.name]["rules"] = {
                "review": list(state.review) if state.review is not None else None,
                "probe": state.probe,
                "history": state.history,
                "progress": state.progress,
                "unchanged_by": list(state.unchanged_by),
                "release": state.release,
                "not_by_table": {k: list(v) for k, v in state.not_by_table.items()},
                "always_person": list(state.always_person),
                # Only when set, so a record made before the key reads back the same.
                **({"running": _seconds(state.running)} if state.running is not None else {}),
                **({"start": _seconds(state.start)} if state.start is not None else {}),
                **(
                    {"release_after": _seconds(state.release_after)}
                    if state.release_after is not None
                    else {}
                ),
            }
            if state.answers:  # D3; a record without it is what it always was
                states[state.name]["rules"]["answers"] = {
                    k: list(v) for k, v in state.answers.items()
                }
            if state.auto_direct:  # only when set, so an earlier record reads back the same
                states[state.name]["rules"]["auto_direct"] = list(state.auto_direct)
            if state.attempt_over is not None:  # likewise
                states[state.name]["rules"]["attempt_over"] = dict(state.attempt_over)
    reasons, initial = dict(table.reasons), table.initial
    record = {"version": table.version, "initial": initial, "reasons": reasons, "states": states}
    if table.version >= RULES_IN_TABLE:
        record["history"] = dict(table.history) if table.history is not None else None
        decider = request_decision(table)
        if decider is not None:  # named, not left to the order of a jsonb object's keys
            record["request_decision"] = decider.name
    return record


def _rules_of(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """A level 9 state's rules from its record; none for an older one."""
    if not raw:
        return {}
    review = raw.get("review")
    return {
        "review": tuple(review) if review is not None else None,
        "probe": bool(raw.get("probe")),
        "history": bool(raw.get("history")),
        "progress": bool(raw.get("progress")),
        "unchanged_by": tuple(raw.get("unchanged_by") or ()),
        "release": bool(raw.get("release")),
        "not_by_table": {k: tuple(v) for k, v in (raw.get("not_by_table") or {}).items()},
        "always_person": tuple(raw.get("always_person") or ()),
        "running": _duration(raw.get("running")),
        "start": _duration(raw.get("start")),
        "release_after": _duration(raw.get("release_after")),
        "answers": {k: tuple(v) for k, v in (raw.get("answers") or {}).items()},
        "auto_direct": tuple(raw.get("auto_direct") or ()),
        "attempt_over": raw.get("attempt_over"),
    }


def from_record(record: Mapping[str, Any]) -> StateTable:
    """Rebuild a table from `to_record`'s output. Nothing is checked: it was, when it was made."""
    states: dict[str, State] = {}
    for name, raw in record["states"].items():
        limit, default = raw["limit"], raw["default"]
        by_tier = {tier: _duration(v) for tier, v in (limit or {}).get("by_tier", {}).items()}
        states[name] = State(
            name,
            **{key: raw[key] for key in (*_PLAIN, "next")},
            limit=limit  # a record made before the round budget has no rounds: 0
            and Limit(**{**limit, "duration": _duration(limit["duration"]), "by_tier": by_tier}),
            default=default and Default(**default),
            lifecycle=raw.get("lifecycle"),
            **_rules_of(raw.get("rules")),
        )
    return StateTable(
        record["version"],
        record["reasons"],
        states,
        record["initial"],
        "",
        record.get("history"),
        record.get("request_decision"),
    )


def shipped_text() -> str:
    """The text of the item state table this package ships."""
    return resources.files("sortyard.kernel").joinpath("item_states.toml").read_text()


def shipped() -> StateTable:
    return load(shipped_text())


# The spec stage (SY-DEC-045, docs/decisions/spec-stage.md): a project that adopts the table
# `spec_stage_text` gives returns every granted item to its spec writer first. An item admitted
# with a spec of record passes at once; an ask (runner ask) gets a read-only Job that writes its
# spec of record, held to admission's checks, before any build. It runs in the item's slot.
SPEC_STAGE = """
[states.specifying]
owner = "spec-writer"
limit = "30m"
default = { retry = 1, then = "decision" }
reason = "spec-in-progress"
next = { specified = "building", needs-spec = "decision", infeasible = "decision", \
capacity = "waiting" }
"""


#: The outcomes of the spec stage a person answers: its spec could not be written as one.
SPEC_CAUSES = ("needs-spec", "infeasible")


def spec_stage_text(text: str | None = None) -> str:
    """`text` (the shipped table when None) with the spec stage: the scheduler's grant leads to
    `specifying`, whose `specified` leads to the build, and a spec the stage could not write
    (needs-spec, infeasible) is a person's decision (change-spec gives the spec, or withdraw).
    `ValueError` when the table is not one this can extend (no single grant to the build)."""
    text = shipped_text() if text is None else text
    granted = 'next = { dispatched = "building" }'
    person = '"result-unreadable"], causes'
    if text.count(granted) != 1 or text.count(person) != 1 or "[states.specifying]" in text:
        raise ValueError("the table has no single grant to the build to put a spec stage before")
    text = text.replace(granted, 'next = { dispatched = "specifying" }')
    text = text.replace(person, '"result-unreadable", "needs-spec", "infeasible"], causes')
    answers = "[states.decision.answers]\n"
    asked = "".join(f'{cause} = ["change-spec", "withdraw", "wait"]\n' for cause in SPEC_CAUSES)
    text = text.replace(answers, answers + asked, 1)
    reasons = "\n[reasons]\n"
    said = 'spec-in-progress = "A spec writer is turning the ask into its spec of record."\n'
    if text.count(reasons) != 1:
        raise ValueError("the table has no single [reasons] to declare the spec stage's in")
    text = text.replace(reasons, reasons + said, 1)
    return text.replace("\n[states.building]\n", SPEC_STAGE + "\n[states.building]\n", 1)


# The design workflow (SY-DEC-046, docs/decisions/design-workflow.md): a project that adopts the
# table `design_stage_text` gives sends every granted item to its designer first. An item that
# declares no doctrine hold passes at once (not-risky); a risky one (admission.declared_holds)
# gets a read-only design Job, and its design a read-only design review that holds it to one
# rule in one place, before any build. Both run in the item's slot, like the build they precede.
DESIGN_STAGE = """
[states.designing]
owner = "designer"
limit = "30m"
default = { retry = 1, then = "decision" }
reason = "design-in-progress"
next = { designed = "design-review", not-risky = "building", needs-direction = "decision", \
capacity = "waiting" }

[states.design-review]
owner = "design-reviewer"
limit = "30m"
default = { retry = 1, then = "decision" }
reason = "design-review-in-progress"
next = { approved = "building", revise = "designing", to-doctrine = "decision", \
unagreed = "decision", capacity = "waiting" }
"""

#: The design workflow's outcomes a person answers (SY-DEC-046): the designer needs direction,
#: the design needs a doctrine rule the lead adds before it is built (doctrine is never
#: self-amended), or its one revision round did not agree a design.
UNAGREED = "unagreed"
DESIGN_CAUSES = ("needs-direction", "to-doctrine", UNAGREED)
#: What a person may answer them: go on where it was asked (the designer again, after amending
#: the spec or with a person's words as direction; the review again, once the doctrine has the
#: rule, or of the same design), withdraw, or wait.
DESIGN_ANSWERS = ("continue", "withdraw", "wait")
#: And, on a design its one revision round did not agree (`unagreed`), `direct`: a person's
#: words send the item back to its designer (not to its review), as direction for a new design
#: whose rounds start again (`item.fix_state`).
DESIGN_ANSWERS_BY_CAUSE: Mapping[str, tuple[str, ...]] = {
    "needs-direction": DESIGN_ANSWERS,
    "to-doctrine": DESIGN_ANSWERS,
    UNAGREED: ("continue", "direct", "withdraw", "wait"),
}


def decision_answers(table: StateTable) -> dict[str, tuple[str, ...]]:
    """The answers by cause the table's decision state lists (D3), with the one a later release
    gave a design stop the table was pinned before: an item whose design review's `unagreed`
    goes to that decision takes `direct` where its pin does not list it, and only where the
    pinned decision sends `direct` to `@fix` (which sends an unagreed design back to its
    designer, `item.fix_state`). No other answer the pin did not list is added. Empty: no
    decision lists answers."""
    decider = next((s for s in table.states.values() if s.decision and s.answers), None)
    if decider is None:
        return {}
    found = {cause: tuple(offered) for cause, offered in decider.answers.items()}
    reviewed = [s for s in table.states.values() if s.next.get(UNAGREED) == decider.name]
    if reviewed and any(s.next.get("revise") in table.states for s in reviewed):
        had = found.get(UNAGREED, ())
        if "direct" not in had and decider.next.get("direct") == FIX:
            found[UNAGREED] = (*had, "direct")
    return found


def design_stage_text(text: str | None = None) -> str:
    """`text` (the shipped table when None) with the design workflow: the scheduler's grant leads
    to `designing`; a risky item's design goes to `design-review`, whose `approved` leads to the
    build and `revise` back to the designer; an item that holds no doctrine rule goes from
    `designing` straight to the build. `ValueError` when the table is not one this can extend
    (no single grant to the build, or a design workflow there already)."""
    text = shipped_text() if text is None else text
    granted = 'next = { dispatched = "building" }'
    person = '"result-unreadable"], causes'
    if text.count(granted) != 1 or text.count(person) != 1 or "[states.designing]" in text:
        raise ValueError("the table has no single grant to the build to put a design stage before")
    text = text.replace(granted, 'next = { dispatched = "designing" }')
    causes = "".join(f', "{cause}"' for cause in DESIGN_CAUSES)
    text = text.replace(person, f'"result-unreadable"{causes}], causes')
    answers = "[states.decision.answers]\n"
    words = {c: ", ".join(f'"{a}"' for a in DESIGN_ANSWERS_BY_CAUSE[c]) for c in DESIGN_CAUSES}
    asked = "".join(f"{cause} = [{words[cause]}]\n" for cause in DESIGN_CAUSES)
    text = text.replace(answers, answers + asked, 1)
    reasons = "\n[reasons]\n"
    said = (
        'design-in-progress = "A designer is writing the one rule a risky item builds, and the'
        ' one place it lives."\n'
        'design-review-in-progress = "A design reviewer is holding the design to one rule in one'
        ' place and the doctrine."\n'
    )
    if text.count(reasons) != 1:
        raise ValueError("the table has no single [reasons] to declare the design stage's in")
    text = text.replace(reasons, reasons + said, 1)
    # A finding raised again after two fix rounds (sy-repeat-finding-redesign) goes back to the
    # designer, for the smallest change that closes its class or a narrower item.
    # The shipped table before SY-DEC-049 sent it to a person; a table before that routed it
    # nowhere, and gets the route here. One that ends an attempt on evidence has no such stop.
    routed = ' repeat-finding = "decision", refused = "decision" }'
    reviewed = ', refused = "decision" }'
    if text.count(routed) == 1:
        text = text.replace(routed, ' repeat-finding = "designing", refused = "decision" }')
    elif text.count(reviewed) == 1 and "\nattempt-over = " not in text:
        text = text.replace(reviewed, ', repeat-finding = "designing", refused = "decision" }')
    return text.replace("\n[states.building]\n", DESIGN_STAGE + "\n[states.building]\n", 1)


# The non-code workflow (sy-noncode-route, docs/decisions/workflow-noncode-settled.md): a
# project that adopts the table `noncode_stage_text` gives sends every granted item to its author
# first. An item whose spec does not say `workflow: noncode` goes on at once (`change`) to where
# the grant led before; a marked one is drafted, its draft reviewed, and it ends `delivered`.
NONCODE_STAGE = """
[states.drafting]
owner = "author"
limit = "30m"
default = { retry = 1, then = "decision" }
reason = "draft-in-progress"
next = { drafted = "delivery-review", change = "{change}", needs-direction = "decision", \
capacity = "waiting" }

[states.delivery-review]
owner = "delivery-reviewer"
limit = "30m"
default = { retry = 1, then = "decision" }
reason = "delivery-review-in-progress"
next = { accepted = "delivered", revise = "drafting", unaccepted = "decision", \
needs-direction = "decision", capacity = "waiting" }

[states.delivered]
terminal = true
reason = "delivered"
lifecycle = "delivered"
"""
#: The lifecycle of the non-code workflow's terminal, the one outcome that enters it, and the
#: owners of its two stages.
DELIVERED, ACCEPTED = "delivered", "accepted"
AUTHOR_OWNER, DELIVERY_REVIEWER_OWNER = "author", "delivery-reviewer"
#: The spec marker of a non-code item, and the outcome that sends an unmarked item on.
NONCODE_KEY, NONCODE, CHANGE = "workflow", "noncode", "change"
#: The non-code workflow's outcomes a person answers, and what they may answer.
NONCODE_ANSWERS_BY_CAUSE: Mapping[str, tuple[str, ...]] = {
    "needs-direction": ("continue", "withdraw", "wait"),
    "unaccepted": ("continue", "direct", "withdraw", "wait"),
}
#: The states a non-code item never enters: the ones that build, check, fix or merge code.
CODE_OWNERS = ("executor", "reviewer", "ci-adapter", "merge-adapter")


def noncode_stage_text(text: str | None = None) -> str:
    """`text` (the shipped table when None; or `design_stage_text()`) with the non-code workflow:
    the scheduler's grant leads to `drafting`, whose `change` leads where the grant led before
    and whose `drafted` leads to `delivery-review`, whose `accepted` alone enters the terminal
    `delivered`. `ValueError` when the table is not one this can extend."""
    text = shipped_text() if text is None else text
    grant = re.findall(r'next = \{ dispatched = "([a-z-]+)" \}', text)
    person = re.findall(r"(?m)^not-by-table = \{ outcomes = \[[^\]]*\]", text)
    if len(grant) != 1 or len(person) != 1 or "[states.drafting]" in text:
        raise ValueError("the table has no single grant to put a non-code stage before")
    text = text.replace(
        f'next = {{ dispatched = "{grant[0]}" }}', 'next = { dispatched = "drafting" }'
    )
    outcomes = person[0]
    for cause in NONCODE_ANSWERS_BY_CAUSE:
        if f'"{cause}"' not in outcomes:
            outcomes = outcomes[:-1] + f', "{cause}"]'
    text = text.replace(person[0], outcomes)
    answers = "[states.decision.answers]\n"
    asked = "".join(
        f"{cause} = [{', '.join(repr(a).replace(chr(39), chr(34)) for a in offered)}]\n"
        for cause, offered in NONCODE_ANSWERS_BY_CAUSE.items()
        if not re.search(rf"^{cause} = ", text, re.M)
    )
    if text.count(answers) != 1:
        raise ValueError("the table has no single decision's answers to add the non-code ones to")
    text = text.replace(answers, answers + asked, 1)
    # The code states answer `unrunnable` for a non-code item (the launch guard): to a decision.
    for name in ("checking", "checking-after-fix", "merging"):
        block = re.search(rf"\[states\.{name}\]\n(?:[^\[].*\n)*?next = \{{([^}}]*)\}}", text)
        if block and "unrunnable" not in block.group(1):
            start, end = block.span(1)
            text = (
                text[:start] + block.group(1).rstrip() + ', unrunnable = "decision" ' + text[end:]
            )
    reasons = "\n[reasons]\n"
    said = (
        'draft-in-progress = "An author is writing the item\'s deliverable."\n'
        'delivery-review-in-progress = "A delivery reviewer is reading the deliverable."\n'
        'delivered = "The deliverable was accepted. Terminal for the item."\n'
    )
    if text.count(reasons) != 1:
        raise ValueError("the table has no single [reasons] to declare the non-code stage's in")
    text = text.replace(reasons, reasons + said, 1)
    stage = NONCODE_STAGE.replace("{change}", grant[0])
    return text.replace(f"\n[states.{grant[0]}]\n", stage + f"\n[states.{grant[0]}]\n", 1)


def noncode(spec: Mapping[str, Any] | None) -> bool:
    """Whether a spec marks its item non-code (`"workflow": "noncode"`)."""
    return isinstance(spec, Mapping) and spec.get(NONCODE_KEY) == NONCODE


def noncode_active(spec: Mapping[str, Any] | None, table: StateTable | None) -> bool:
    """The one activation of the non-code route (sy-noncode-route): the item's admitted spec
    marks it (`noncode`; the marker is fixed at admission, `amendItem` refuses to change it) and
    its pinned table carries a validated non-code route (`noncode_route`). An item pinned to any
    other table is an ordinary item, whatever its spec says."""
    return noncode(spec) and noncode_route(table) is not None


#: The answers that write an item's inputs (its spec, scope or links) and go on with the grant it
#: holds: never a non-code item's, whose grant was made on the inputs it was admitted with.
NONCODE_NEVER = ("change-spec", "re-scope", "relink")


def _asked_of(question: Mapping[str, Any] | None, at: str | None) -> str | None:
    """The state `@asked` and `@origin` send a non-code item back to: the question an escalation
    recorded, else the question's own state, else the stay a request interrupts (`at`)."""
    if not isinstance(question, Mapping):
        return at
    detail = question.get("detail")
    asked = detail.get("question") if isinstance(detail, Mapping) else None
    named = asked.get("state") if isinstance(asked, Mapping) else None
    named = named if isinstance(named, str) else question.get("state")
    return named if isinstance(named, str) else at


def noncode_answers(
    table: StateTable | None,
    offered: tuple[str, ...],
    question: Mapping[str, Any] | None = None,
    at: str | None = None,
) -> tuple[str, ...]:
    """The answers of `offered` a non-code item may be given (sy-noncode-route): none that leads
    to code work (a state the executor, reviewer, CI adapter or merge adapter owns, or `@fix`),
    resolving `@asked` and `@origin` to the state they send it back to (`_asked_of`; unknown:
    refused); none that writes its inputs (`NONCODE_NEVER`). With no table, never any."""
    decider = (
        None if table is None else next((s for s in table.states.values() if s.decision), None)
    )
    if table is None or decider is None:
        return ()
    back = _asked_of(question, at)

    def code(answer: str) -> bool:
        target = decider.next.get(answer)
        if target in (ASKED, ORIGIN):
            target = back
        if target is None or target == FIX or answer in NONCODE_NEVER:
            return True
        state = table.states.get(target)
        return state is None or state.owner in CODE_OWNERS or bool(state.decision)

    return tuple(answer for answer in offered if not code(answer))


def _noncode_retry_errors(stop: State) -> list[str]:
    """Why a delivery stop's default is not the committed recovery route (CASE 12): a stale
    result gives no outcome; the stop's limit then takes one retry dispatch (which reads the
    latest spec), then a person: never a redispatch without end, nor a stop with no retry."""
    if stop.default is None or stop.default.kind != "retry":
        return [f"{stop.name}'s default is not one retry, then a person's decision"]
    if stop.default.retries != 1:
        return [f"{stop.name}'s default retries {stop.default.retries} times, not once"]
    return []


def noncode_route_errors(table: StateTable, adopting: bool = False) -> list[str]:
    """Why `table`'s non-code route is not one a marked item may be pinned to (sy-noncode-route);
    empty when it is. The full reachable marked route is walked: every queue grant enters one
    author's drafting; drafting's `drafted` alone enters the delivery reviewer (a committed draft
    on every review entry, from any state, decision or default); `accepted` alone enters the
    `delivered` terminal; no outcome or default of a delivery stop leads to code work (drafting's
    `change`, the unmarked item's way on, aside) or skips a stop; and each person's cause a
    delivery stop asks (`NONCODE_ANSWERS_BY_CAUSE`, and `limit`) is listed at the decision with
    an answer a non-code item may be given.

    `adopting` (a table adopted or pinned now, `definitions`) also asks each delivery stop's
    default to be one retry, then a person (`_noncode_retry_errors`). Activation of a table
    already pinned (`noncode_route`) does not (R11): a table an earlier release validated and
    pinned keeps its non-code route, never turning its marked items into code work."""
    queued = [s for s in table.states.values() if s.queue]
    targets = {t for s in queued for t in s.next.values()}
    if not queued or len(targets) != 1:
        return ["the queue grant does not lead to one drafting state"]
    drafting = table.states.get(next(iter(targets)))
    if drafting is None or drafting.owner != AUTHOR_OWNER:
        return ["the queue grant does not lead to a state the author owns"]
    review = table.states.get(drafting.next.get("drafted", ""))
    if review is None or review.owner != DELIVERY_REVIEWER_OWNER:
        return ["drafting's drafted does not lead to a state the delivery reviewer owns"]
    end = table.states.get(review.next.get(ACCEPTED, ""))
    if end is None or not end.terminal or end.lifecycle != DELIVERED:
        return ["delivery review's accepted does not lead to the delivered terminal"]
    errors: list[str] = []
    stops = {drafting.name, review.name}
    for state in table.states.values():
        if state.owner in (AUTHOR_OWNER, DELIVERY_REVIEWER_OWNER) and state.name not in stops:
            errors.append(f"{state.name} is a second delivery stop outside the route")
        if adopting and state.name in stops:
            errors += _noncode_retry_errors(state)
        edges = [*state.next.items()]
        if state.default is not None and state.default.to is not None:
            edges.append(("default", state.default.to))
        for outcome, target in edges:
            entered = table.states.get(target)
            if target == review.name and (state is not drafting or outcome != "drafted"):
                errors.append(f"{state.name}'s {outcome} enters {review.name} with no draft")
            if state.name not in stops or entered is None:
                continue
            if state is drafting and outcome == CHANGE:
                continue
            if entered.owner in CODE_OWNERS:
                errors.append(f"{state.name}'s {outcome} leads to {target}, outside the route")
            if entered.terminal and entered.lifecycle == DELIVERED and outcome != ACCEPTED:
                errors.append(f"{state.name}'s {outcome} enters {target} unaccepted")
    decider = next((s for s in table.states.values() if s.decision), None)
    if decider is None:
        return [*errors, "no decision a person answers a delivery stop at"]
    for cause in (*NONCODE_ANSWERS_BY_CAUSE, "limit"):
        for stop in (drafting, review):
            question = {"state": stop.name, "cause": cause}
            kept = noncode_answers(table, decider.answers.get(cause, ()), question)
            if "withdraw" not in kept and "escalate" not in kept:
                errors.append(f"a delivery stop's {cause} has no person's exit at {decider.name}")
                break
    return errors


def noncode_route(table: StateTable | None, adopting: bool = False) -> State | None:
    """The table's drafting state when its non-code route is whole (`noncode_route_errors`);
    None when the table has no such route, or one a marked item may not be pinned to.
    `adopting`: as a table pinned now (admission), with the retry requirement too."""
    if table is None or noncode_route_errors(table, adopting):
        return None
    queued = next(s for s in table.states.values() if s.queue)
    return table.states[next(iter(queued.next.values()))]


def noncode_person_stop(table: StateTable, question: Mapping[str, Any]) -> bool:
    """Whether a decision's question is a command's that did not complete (sy-command-runs), or
    one of a delivery stop's mandatory person stops (sy-noncode-route), which come before any
    policy, item default or table answer: the stop
    left by its limit with its retries spent, or by an outcome no one read, or a delivery
    review's second revise (marked person-only by the workflow)."""
    asked = table.states.get(str(question.get("state")))
    if asked is not None and asked.owner == COMMAND_OWNER:
        # A command that did not complete is never run again by itself (sy-command-runs): every
        # way it leaves its state for a decision is a person's.
        return question.get("cause") != "request"
    if asked is None or asked.owner not in (AUTHOR_OWNER, DELIVERY_REVIEWER_OWNER):
        return False
    return question.get("cause") not in ("outcome", "request")


# The command workflow (sy-command-runs): a project that adopts the table `command_stage_text`
# gives sends every granted item to the command runner first. An item whose spec does not say
# `workflow: command` goes on at once (`change`) to where the grant led before; a marked one is one
# Job that runs the spec's argv and ends `delivered`, or stops for a person. The state's limit is
# replaced at admission by the spec's own (`with_command_limit`).
COMMAND_STAGE = """
[states.running]
owner = "command-runner"
limit = "24h"
default = { to = "decision" }
reason = "command-in-progress"
next = { completed = "delivered", command-failed = "decision", command-limit = "decision", \
change = "{change}", unrunnable = "decision" }
"""
COMMAND_DELIVERED = """
[states.delivered]
terminal = true
reason = "delivered"
lifecycle = "delivered"
"""
#: The spec marker of a command item (under `NONCODE_KEY`), which is also the key of the object
#: that says what to run; the owner of its one state, and that state's name.
COMMAND, COMMAND_OWNER, COMMAND_STATE = "command", "command-runner", "running"
#: Its outcomes: the command exited 0; exited otherwise (or was killed); was stopped at its limit.
COMPLETED, COMMAND_FAILED, COMMAND_LIMIT = "completed", "command-failed", "command-limit"
#: What a person may answer a command that did not complete.
COMMAND_ANSWERS = ("restart", "withdraw", "wait")
#: The bounds of a command's limit, in whole minutes.
COMMAND_MINUTES = (1, 1440)
#: The seconds a command's pod has to end in once its Job's deadline, the command's own limit, has
#: passed: the push of its results goes on in them. And those its stay has beyond that.
COMMAND_PUSH_GRACE, COMMAND_STAY_MARGIN = 900, 300


def command_stage_text(text: str | None = None) -> str:
    """`text` (the shipped table when None) with the command workflow: the scheduler's grant
    leads to `running`, whose `change` leads where the grant led before and whose `completed`
    alone enters the terminal `delivered`. A `restart` goes through `running` too, so a command
    is run again and any other item goes on to its build. `ValueError` when the table is not one
    this can extend."""
    text = shipped_text() if text is None else text
    grant = re.findall(r'next = \{ dispatched = "([a-z-]+)" \}', text)
    person = re.findall(r"(?m)^not-by-table = \{ outcomes = \[[^\]]*\]", text)
    restart = 'restart = "building"'
    answers, reasons = "[states.decision.answers]\n", "\n[reasons]\n"
    if (
        [len(grant), len(person)] != [1, 1]
        or any(text.count(each) != 1 for each in (restart, answers, reasons))
        or "[states.running]" in text
        or "[states.delivered]" in text
    ):
        raise ValueError("the table has no single grant and restart to put a command stage before")
    text = text.replace(
        f'next = {{ dispatched = "{grant[0]}" }}', f'next = {{ dispatched = "{COMMAND_STATE}" }}'
    )
    text = text.replace(restart, f'restart = "{COMMAND_STATE}"')
    causes = (COMMAND_FAILED, COMMAND_LIMIT)
    listed = "".join(f', "{cause}"' for cause in causes)
    text = text.replace(person[0], f"{person[0][:-1]}{listed}]")
    offered = ", ".join(f'"{answer}"' for answer in COMMAND_ANSWERS)
    text = text.replace(answers, answers + "".join(f"{c} = [{offered}]\n" for c in causes))
    said = (
        'command-in-progress = "The item\'s command is running."\n'
        'delivered = "The command completed. Terminal for the item."\n'
    )
    text = text.replace(reasons, reasons + said)
    stage = COMMAND_STAGE.replace("{change}", grant[0]) + COMMAND_DELIVERED
    return text.replace(f"\n[states.{grant[0]}]\n", stage + f"\n[states.{grant[0]}]\n", 1)


def command(spec: Mapping[str, Any] | None) -> bool:
    """Whether a spec marks its item a command (`"workflow": "command"`)."""
    return isinstance(spec, Mapping) and spec.get(NONCODE_KEY) == COMMAND


def command_minutes(spec: Mapping[str, Any] | None) -> int | None:
    """A command spec's limit in minutes; None when it is not one admission takes."""
    asked = spec.get(COMMAND) if command(spec) and spec is not None else None
    limit = asked.get("limit") if isinstance(asked, Mapping) else None
    low, high = COMMAND_MINUTES
    return limit if type(limit) is int and low <= limit <= high else None


def command_route_errors(table: StateTable) -> list[str]:
    """Why `table`'s command route is not one a command item may be pinned to; empty when it is:
    every queue grant enters the runner's one state, its `completed` alone enters the
    `delivered` terminal, whatever else ends it leads to a decision (`change`, any other item's
    way on, aside), and that decision restarts it there and offers a person `COMMAND_ANSWERS`."""
    queued = [s for s in table.states.values() if s.queue]
    running = table.states.get(COMMAND_STATE)
    if not queued or {t for s in queued for t in s.next.values()} != {COMMAND_STATE}:
        return [f"the queue grant does not lead to {COMMAND_STATE}"]
    if running is None or running.owner != COMMAND_OWNER:
        return [f"{COMMAND_STATE} is not owned by the {COMMAND_OWNER}"]
    errors: list[str] = []
    if any(s.owner == COMMAND_OWNER and s is not running for s in table.states.values()):
        errors.append(f"the {COMMAND_OWNER} owns a second state")
    if running.limit is None or running.limit.kind != "duration":
        errors.append(f"{COMMAND_STATE}'s limit is not a duration (a command's own replaces it)")
    if running.default is None or running.default.kind != "to":
        errors.append(f"{COMMAND_STATE}'s default is not a decision: a command is not retried")
    end = table.states.get(running.next.get(COMPLETED, ""))
    if end is None or not end.terminal or end.lifecycle != DELIVERED:
        errors.append(f"{COMPLETED} does not lead to the delivered terminal")
    if CHANGE not in running.next:
        errors.append(f"{COMMAND_STATE} has no {CHANGE} for an item that is not a command")
    for needed in (COMMAND_FAILED, COMMAND_LIMIT, "unrunnable"):
        if needed not in running.next:
            errors.append(f"{COMMAND_STATE} does not take {needed}")
    ways = {o: t for o, t in running.next.items() if o not in (COMPLETED, CHANGE)}
    if running.default is not None and running.default.to is not None:
        ways["its default"] = running.default.to
    for outcome, target in ways.items():
        decider = table.states.get(target)
        if decider is None or not decider.decision:
            errors.append(f"{outcome} leads to {target}, not to a decision")
            continue
        cause = outcome if outcome in decider.answers else "limit"
        missing = [a for a in COMMAND_ANSWERS if a not in decider.answers.get(cause, ())]
        if missing:
            errors.append(f"a person is not offered {missing} for {outcome}")
        if decider.next.get("restart") != COMMAND_STATE:
            errors.append(f"restart does not lead to {COMMAND_STATE}")
    return errors


def command_active(spec: Mapping[str, Any] | None, table: StateTable | None) -> bool:
    """The one activation of the command route: the item's admitted spec marks it, and its
    pinned table carries a whole command route (admission takes such an item on no other)."""
    return command(spec) and table is not None and not command_route_errors(table)


def command_answers(
    table: StateTable, offered: tuple[str, ...], question: Mapping[str, Any] | None = None
) -> tuple[str, ...]:
    """The answers of `offered` a command item may be given: of a command that did not complete,
    `COMMAND_ANSWERS`; with no question open, only to withdraw it (its Job may be running, and a
    second beside it is never asked for); of any other question (a need the lane does not
    declare, say), those that lead to no code work and write none of its inputs."""
    if question is None:
        return tuple(answer for answer in offered if answer == "withdraw")
    asked = table.states.get(_asked_of(question, None) or "")
    if asked is not None and asked.owner == COMMAND_OWNER:
        return tuple(answer for answer in offered if answer in COMMAND_ANSWERS)
    return noncode_answers(table, offered, question)


def with_command_limit(table: StateTable, spec: Mapping[str, Any] | None) -> StateTable:
    """`table` with the limit of its `running` state set from a command spec's own: that, and
    what its Job needs around it. The table itself for any other spec, or with no such state."""
    minutes, state = command_minutes(spec), table.states.get(COMMAND_STATE)
    if minutes is None or state is None or state.owner != COMMAND_OWNER or state.limit is None:
        return table
    seconds = minutes * 60 + COMMAND_PUSH_GRACE + COMMAND_STAY_MARGIN
    limit = replace(state.limit, text=f"{seconds}s", duration=timedelta(seconds=seconds))
    return replace(table, states={**table.states, COMMAND_STATE: replace(state, limit=limit)})


def one_pass_text() -> str:
    """The one-pass workflow's table (SY-DEC-043, owner intent I118): the shipped table since it
    became the default (sy-change-one-pass-default). Kept as a name for what adopted it."""
    return shipped_text()


def with_checking_limit(table: StateTable, limit: timedelta | None) -> StateTable:
    """`table` with the checks' limit set to `limit` (its text kept in words) on the checking
    state and on every other state the CI adapter owns (the one-pass workflow's
    checking-after-fix, SY-DEC-043) whose limit is a duration; the table itself when `limit` is
    None, a lane that declares none keeping the table's own."""
    if limit is None:
        return table
    text = f"{int(limit.total_seconds())}s"  # lane limits are whole seconds, shown as such
    states = dict(table.states)
    for name, state in table.states.items():
        if name != "checking" and not (
            state.owner == "ci-adapter" and state.limit and state.limit.kind == "duration"
        ):
            continue
        assert state.limit is not None and state.limit.kind == "duration"
        states[name] = replace(state, limit=replace(state.limit, text=text, duration=limit))
    return replace(table, states=states)


#: The margin a checking limit from history gives the longest recent run, and what it is
#: rounded up to (sy-checking-limit-from-history).
HISTORY_MARGIN, HISTORY_STEP = 1.5, 60
#: The running ceiling from history (sy-hung-ci-caught-in-an-hour): twice the longest recent
#: run, rounded up to a whole minute, no shorter than `RUNNING_FLOOR` and no longer than the
#: table's own ceiling (the 3h maximum), so a hung run is not waited on for 3h.
RUNNING_MARGIN, RUNNING_FLOOR = 2.0, timedelta(minutes=30)


def with_history_limit(table: StateTable, longest: float | None) -> StateTable:
    """`table` with the limit of each state that has a `running` ceiling (checking and
    checking-after-fix in the shipped table) worked out from `longest`, the seconds the
    repository's longest recent check run took: that with `HISTORY_MARGIN`, rounded up to a
    whole minute, no shorter than the state's own limit (the floor) and no longer than its
    ceiling. Its `running` ceiling is worked out too: `longest` with `RUNNING_MARGIN`, rounded
    up to a whole minute, between `RUNNING_FLOOR` (and the limit) and the table's own ceiling.
    The table itself with no history (None; a kept run of zero seconds is history, and gets
    the floor), and a state without the key is unchanged (a table adopted before it keeps its
    limits). A lane's check-limit is applied instead of this (`with_checking_limit`), never on
    top."""
    if longest is None or longest < 0:
        return table
    step = HISTORY_STEP
    wanted = timedelta(seconds=-(-int(longest * HISTORY_MARGIN) // step) * step)
    ceiling = timedelta(seconds=-(-int(longest * RUNNING_MARGIN) // step) * step)
    states = dict(table.states)
    for name, state in table.states.items():
        limit = state.limit
        if state.running is None or limit is None or limit.duration is None:
            continue
        chosen = min(max(wanted, limit.duration), state.running)
        running = min(max(ceiling, RUNNING_FLOOR, chosen), state.running)
        if chosen == limit.duration and running == state.running:
            continue
        changed = replace(state, running=running)
        if chosen != limit.duration:
            text = f"{int(chosen.total_seconds())}s"
            longer = replace(limit, text=text, duration=chosen)
            # The table's own limit stays the start window: a head no run started for is probed
            # then.
            changed = replace(changed, limit=longer, start=limit.duration)
        states[name] = changed
    return replace(table, states=states)


def merged_states(table: StateTable | None = None) -> list[str]:
    """The states that mean a merged change: the only ones that clear a blocked_by link."""
    return [s.name for s in (table or shipped()).states.values() if s.lifecycle == MERGED]
