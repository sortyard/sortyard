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

from sortyard.kernel.owners import ANSWER, MADE_NEW, SELF_NEW, manifest

ORIGIN = "@origin"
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
_RULE_KEYS = frozenset(
    {"review", "probe", "history", "progress", "slot", "not-by-table", "always-person"}
)
#: The first rules level with the forms P1 to P3 rest on (SY-DEC-040, the I117 amendment): a
#: transition can require something of its outcome (`requires`), a state can say what counts as
#: new input (`enter`), and owners' manifests are checked.
FORMS = 10
_FORM_KEYS = frozenset({"requires", "enter"})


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
    #: does).
    review: tuple[str, ...] | None = None
    probe: bool = False
    history: bool = False
    progress: bool = False
    unchanged_by: tuple[str, ...] = ()
    release: bool = False
    not_by_table: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    always_person: tuple[str, ...] = ()
    #: Rules level 10. `requires`: by outcome, what the outcome must bring for the transition to
    #: be taken (`{"new": "head"}`: a head the destination was not entered with since the last
    #: decision; `{"answered": "all"}`: an answer to every finding handed in). `enter`: the data
    #: keys that count as new input for this state; a stage is entered only on one of them.
    requires: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    enter: tuple[str, ...] = ()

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
        if raw["slot"] != "release":
            raise _fail(name, 'slot = "release" is the one slot rule')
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
    decides = {"not_by_table", "always_person"} & set(rules)
    if decides and not state.decision:
        raise _fail(name, "not-by-table and always-person are a decision state's rules")
    if state.terminal and rules:
        raise _fail(name, "a terminal state has no rules")
    if state.decision and set(rules) - decides:
        raise _fail(name, "a decision state takes only not-by-table and always-person")
    return replace(state, **rules)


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
        # sends work after it through the queue (the scheduler grants a slot again).
        if state.release and not all(states[t].decision for t in _targets(state) if t in states):
            raise _fail(state.name, 'a slot = "release" state leads only to a decision')

    if version >= FORMS and (found := _form_errors(states)):
        raise FormErrors(found)

    initial = [state.name for state in states.values() if state.initial]
    if len(initial) != 1:
        raise StateTableError(f"exactly one state must be initial; found {initial}")
    if not any(state.terminal for state in states.values()):
        raise StateTableError("the table has no terminal state")
    for state in states.values():
        for target in sorted(_targets(state)):
            if target != ORIGIN and target not in states:
                raise _fail(state.name, f"leads to {target!r}, which is not a state")
            if state.decision and target != ORIGIN and states[target].decision:
                raise _fail(
                    state.name, "a decision answers in one pass; it cannot lead to a decision"
                )
        if state.decision:
            # A repeated decision must put a timer between its rounds: its on-repeat answer
            # leads to a wait on a named need, which always has a limit.
            assert state.default is not None and state.default.on_repeat is not None
            repeat_target = state.next[state.default.on_repeat]
            if repeat_target == ORIGIN or states[repeat_target].kind != "need":
                raise _fail(state.name, "on-repeat must lead to a wait on a named need")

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
        ({initial[0]}, edges, "cannot be reached from the initial state", {ORIGIN}),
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


def _state_at(version: int, name: str, raw: Any, reasons: Mapping[str, str]) -> State:
    """A state as `_state` reads it, with its rule keys when the table is at level 9."""
    if not isinstance(raw, Mapping):
        return _state(name, raw, reasons)
    keys = _RULE_KEYS & set(raw)
    if keys and version < RULES_IN_TABLE:
        raise _fail(name, f"{sorted(keys)}: rules level {RULES_IN_TABLE} keys (version = 9)")
    forms = _FORM_KEYS & set(raw)
    if forms and version < FORMS:
        raise _fail(name, f"{sorted(forms)}: rules level {FORMS} keys (version = {FORMS})")
    plain = {k: v for k, v in raw.items() if k not in _RULE_KEYS | _FORM_KEYS}
    state = _state(name, plain, reasons)
    state = _rules(name, raw, state) if keys else state
    return _forms(name, raw, state) if forms else state


_REQUIRES = {"new": MADE_NEW, "answered": frozenset({"all"})}


def _forms(name: str, raw: Mapping[str, Any], state: State) -> State:
    """The level 10 forms of a state: `requires` and `enter`."""
    found: dict[str, Any] = {}
    if "requires" in raw:
        requires = raw["requires"]
        if not isinstance(requires, Mapping):
            raise _fail(name, 'requires is { <outcome> = { new = "head" } or { answered = "all" } }')
        kept: dict[str, Mapping[str, str]] = {}
        for outcome, rule in requires.items():
            if outcome not in state.next:
                raise _fail(name, f"requires names {outcome!r}, which next does not handle")
            if (
                not isinstance(rule, Mapping)
                or len(rule) != 1
                or (form := next(iter(rule))) not in _REQUIRES
                or rule[form] not in _REQUIRES[form]
            ):
                raise _fail(
                    name,
                    f"requires.{outcome} is {{ new = <one of {sorted(MADE_NEW)}> }} or "
                    '{ answered = "all" }',
                )
            kept[str(outcome)] = {form: str(rule[form])}
        found["requires"] = kept
    if "enter" in raw:
        enter = raw["enter"]
        if not isinstance(enter, Mapping) or set(enter) != {"new"}:
            raise _fail(name, 'enter is { new = ["<data key>", ...] }')
        keys = _words(name, "enter.new", enter["new"])
        if odd := sorted(set(keys) - SELF_NEW - MADE_NEW):
            raise _fail(name, f"enter.new names {odd}; the keys are {sorted(SELF_NEW | MADE_NEW)}")
        found["enter"] = keys
    if state.terminal or state.decision:
        raise _fail(name, "requires and enter are a work, queue or need state's forms")
    return replace(state, **found)


class FormErrors(StateTableError):
    """Every rule of level 10 a table breaks across its states (`errors` lists them all)."""

    def __init__(self, found: list[str]) -> None:
        super().__init__("; ".join(found))
        self.found = found


def _form_errors(states: Mapping[str, State]) -> list[str]:
    """The level 10 rules across states (P2, and the owners' manifests):

    - every outcome a state's `next` names is one its owner reports, and every outcome its owner
      reports is handled;
    - a `requires = { new = k }` reads a key its outcome carries;
    - a stage is entered only on input it has not seen: a transition into a state with
      `enter.new` from another state's outcome brings one of those keys, either one new by its
      nature or one its `requires` makes new. A decision's answer is a direction: it enters such
      a state only when its `enter.new` names `direction`;
    - every cycle made only of work states has a state with `enter.new`: without one, work can
      go round on the same input with nothing to stop it.
    """
    found: list[str] = []
    for state in states.values():
        if state.terminal:
            continue
        reports = None if state.decision else manifest(state.owner, state.name)
        if reports is not None:
            for outcome in state.next:
                if outcome not in reports:
                    found.append(
                        f"state {state.name!r}: next names {outcome!r}, which its owner "
                        f"{state.owner!r} does not report"
                    )
            for outcome in reports:
                if outcome not in state.next:
                    found.append(
                        f"state {state.name!r}: its owner {state.owner!r} reports {outcome!r}, "
                        "which next does not handle"
                    )
        for outcome, rule in state.requires.items():
            key = rule.get("new")
            if key is not None and reports is not None and key not in reports.get(outcome, ()):
                found.append(
                    f"state {state.name!r}: requires.{outcome} reads {key!r}, which the outcome "
                    "does not carry"
                )
        for outcome, target in state.next.items():
            after = states.get(target)
            if after is None or not after.enter:
                continue
            if state.decision:
                carried, made = set(ANSWER), set()
            else:
                carried = set((reports or {}).get(outcome, ()))
                rule = state.requires.get(outcome, {})
                made = {rule["new"]} if "new" in rule else set()
                if rule.get("answered") == "all":
                    made.add("replies")
            new = (carried & SELF_NEW) | made
            if not new & set(after.enter):
                found.append(
                    f"state {state.name!r}: {outcome!r} leads to {target!r} on no new input: "
                    f"{target!r} is entered on {list(after.enter)}, and {outcome!r} brings "
                    f"{sorted(new) or 'nothing new'}"
                )
    found += _unguarded_cycles(states)
    return found


def _unguarded_cycles(states: Mapping[str, State]) -> list[str]:
    """The cycles made only of work states with no state that has `enter.new`, one line each
    (a strongly connected set of work states, in table order)."""
    work = [name for name, state in states.items() if state.kind == "work"]
    edges = {n: [t for t in states[n].next.values() if t in work] for n in work}
    reach: dict[str, set[str]] = {}
    for start in work:
        seen, todo = set(), list(edges[start])
        while todo:
            at = todo.pop()
            if at not in seen:
                seen.add(at)
                todo += edges[at]
        reach[start] = seen
    found, done = [], set()
    for name in work:
        if name in done or name not in reach[name]:
            continue
        ring = [n for n in work if n in reach[name] and name in reach[n]]
        done |= set(ring)
        if not any(states[n].enter for n in ring):
            found.append(
                f"states {ring}: a cycle of work states with no enter.new; work could go round "
                "on the same input"
            )
    return found


def errors(text: str) -> list[str]:
    """Every broken rule of a table that can be found, the loader's first among them: each
    state is checked on its own, so one broken state does not hide another. Rules across
    states (exits, reachability, a decision leading to a decision) are found once every state
    passes on its own. Empty when `load` accepts the text."""
    try:
        load(text)
    except FormErrors as error:
        return list(error.found)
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
            }
        if table.version >= FORMS:
            states[state.name]["rules"] |= {
                "requires": {k: dict(v) for k, v in state.requires.items()},
                "enter": list(state.enter),
            }
    reasons, initial = dict(table.reasons), table.initial
    record = {"version": table.version, "initial": initial, "reasons": reasons, "states": states}
    if table.version >= RULES_IN_TABLE:
        record["history"] = dict(table.history) if table.history is not None else None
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
        "requires": {k: dict(v) for k, v in (raw.get("requires") or {}).items()},
        "enter": tuple(raw.get("enter") or ()),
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
    )


def shipped_text() -> str:
    """The text of the item state table this package ships."""
    return resources.files("sortyard.kernel").joinpath("item_states.toml").read_text()


def shipped() -> StateTable:
    return load(shipped_text())


def with_checking_limit(table: StateTable, limit: timedelta | None) -> StateTable:
    """`table` with the checking state's limit set to `limit` (its text kept in words); the
    table itself when `limit` is None, a lane that declares none keeping the table's own."""
    if limit is None:
        return table
    state = table.states["checking"]
    assert state.limit is not None and state.limit.kind == "duration"
    text = f"{int(limit.total_seconds())}s"  # lane limits are whole seconds, shown as such
    changed = replace(state, limit=replace(state.limit, text=text, duration=limit))
    return replace(table, states={**table.states, "checking": changed})


def merged_states(table: StateTable | None = None) -> list[str]:
    """The states that mean a merged change: the only ones that clear a blocked_by link."""
    return [s.name for s in (table or shipped()).states.values() if s.lifecycle == "merged"]
