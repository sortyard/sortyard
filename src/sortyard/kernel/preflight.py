"""Preflight: every need of a task is exercised before any build is dispatched (HARNESS-V3 3.3).

The state table gives `preflight` to the owner `capability-checker` and `waiting` to the owner
`need`. This module is those two owners and what they stand on; the generic item workflow is
unchanged.

- `Preflight.check` (the capability-checker) looks up the item's lane and declared needs, runs
  one probe per need, records each result, and answers `ready` only when every probe passed.
  When one fails it opens a capability-gap item for the lane's declared resolver, naming the
  need and the probe's output, or links the item to the gap item already open for that need,
  and answers `gap`: the item goes to `waiting` and no build is dispatched.
- `Preflight.wait` (the need) takes the wait: its outcome arrives when the gap item closes.
- `close_gap` closes a gap item and sends `closed` to every item linked to it, so each returns
  to preflight and is probed again, with no hand action.

A probe is an interface (`Probe`); the real GitHub, secret-store and cluster probes are adapters
outside this module. Gap items live behind `GapRegistry`, which holds the rule that a need has
at most one open gap item; `sortyard.kernel.store.PgGapRegistry` is the implementation the
kernel runs (the tests hold an in-memory one, `tests/gap_registry.py`, as the contract's reference).

What cannot be exercised does not pass. A need the lane does not declare, a need that cannot be
read, a probe that raises and a probe that returns something other than a `ProbeResult` are all
failed results, so each ends in a gap item with a resolver and never in a build. So does a
lookup of the item's needs that raises: the gap item then names the preflight itself.

What is not known does not hold an item. A gap item the registry does not know counts as
closed: an item waiting on it returns to preflight and is probed again.

A worker whose model account is out of capacity waits on the need `model-capacity`
(`capacity_wait`), which closes when its limit passes: no gap item, no decision (SY-DEC-017).
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from sortyard.engine import Engine, WorkflowNotFound
from sortyard.kernel import drain
from sortyard.kernel.capabilities import KINDS, CapabilityError, Lane, Need
from sortyard.kernel.item import UNKNOWN_NEED as UNKNOWN_NEED
from sortyard.kernel.item import Owner, Payload, send_outcome, workflow_id
from sortyard.kernel.states import PLANNER_OWNER as PLANNER_OWNER

CHECKER_OWNER = "capability-checker"
NEED_OWNER = "need"
WAITING_STATE = "waiting"
# The action the state table hands the need's owner when preflight ran out of its limit.
OPEN_GAP_ACTION = "open-capability-gap"
# The need named by a gap item when the preflight itself could not be done: it ran out of its
# limit, or the item's lane and needs could not be read.
PREFLIGHT_NEED = "preflight"
# The lane a gap item names when the item's lane could not be read. Not a valid lane name, so
# it cannot be taken for a declared lane.
UNKNOWN_LANE = "(unknown)"
# Who resolves a gap when the lane, and so its declared resolver, could not be read: the
# platform lane, as HARNESS-V3 section 3.3 gives it.
PLATFORM_RESOLVER = "platform"
# A model account out of capacity: the need; its wait past the reset given, when none is given,
# and at most, in seconds (SY-V3-MODEL-CAPACITY-WAIT; provisional, SY-DEC-017).
CAPACITY_NEED = "model-capacity"
CAPACITY_MARGIN, CAPACITY_UNKNOWN, CAPACITY_MOST = 300, 3600, 7 * 86400


def capacity_wait(reset: Any, now: float) -> dict[str, Any]:
    """The detail of a wait on model capacity, from the time the account's limit resets (ISO
    8601 with an offset; else unknown) and the time now: when it ends (`until`, absolute, so a
    late delivery does not lengthen it), and `at_limit`, which says that end closes the need."""
    try:  # a time with no offset is no time: subtracting it from one with an offset is TypeError
        left = (datetime.fromisoformat(reset) - datetime.fromtimestamp(now, UTC)).total_seconds()
        seconds = max(left, 0) + CAPACITY_MARGIN
    except (TypeError, ValueError):
        reset, seconds = None, CAPACITY_UNKNOWN
    until = datetime.fromtimestamp(int(now) + int(min(seconds, CAPACITY_MOST)), UTC).isoformat()
    return {"need": CAPACITY_NEED, "reset": reset, "until": until, "at_limit": "closed"}


@dataclass(frozen=True)
class ProbeResult:
    """What one probe found. `output` is what the probe saw, for whoever resolves a failure.

    The output is written into the gap item and the item's record: a probe never puts a secret's
    value in it.
    """

    passed: bool
    output: str = ""


# Exercises one need of a lane: push a scratch ref, read the named secret, call the API.
Probe = Callable[[Need, Lane], ProbeResult]

# A probe that may also have a method `many(needs, lane, (tenant, item, dispatch))` giving a
# result for each of several needs at once: the preflight then calls it once for every need of
# the item it probes (the in-worker probe runs one Job for them all, not one each).
MANY = "many"


@dataclass(frozen=True)
class ForTenant:
    """A probe whose answer depends on the item's workspace: the preflight calls ``probe`` with
    the item's tenant as a third argument (a stored credential stands in for a secret only in
    the workspace it belongs to). Called as a plain `Probe`, the tenant is None: unknown."""

    probe: Callable[[Need, Lane, str | None], ProbeResult]

    def __call__(self, need: Need, lane: Lane, tenant: str | None = None) -> ProbeResult:
        return self.probe(need, lane, tenant)


@dataclass(frozen=True)
class ProbeRecord:
    """One probe result for one dispatch of one item's preflight."""

    tenant: str
    item: str
    lane: str
    dispatch: int
    need: str
    passed: bool
    output: str

    def to_record(self) -> dict[str, Any]:
        return {"need": self.need, "passed": self.passed, "output": self.output}


# Gets every probe result as it is made. It may be called again for the same result when the
# engine retries the owner step; tenant, item, dispatch and need identify it.
ResultSink = Callable[[ProbeRecord], None]


@dataclass(frozen=True)
class TaskNeeds:
    """An item's lane and the needs its task lists against the lane's capability file."""

    lane: Lane
    needs: tuple[str, ...] = ()


# From (tenant, item) to the item's lane and declared needs.
NeedsLookup = Callable[[str, str], TaskNeeds]


@dataclass(frozen=True)
class GapItem:
    """A capability-gap item: one failed need of one lane, for its declared resolver.

    `output` is the probe output that opened it. `items` are the work items linked to it, in
    the order they were linked; they return to preflight when it closes.
    """

    id: str
    tenant: str
    lane: str
    need: str
    resolver: str
    output: str
    items: tuple[str, ...]
    open: bool = True


class GapRegistry(Protocol):
    """Where capability-gap items live, and which of them each work item waits on.

    An implementation guarantees, under concurrent calls, that a (tenant, lane, need) has at
    most one open gap item and that linking is atomic with the open-or-find.
    """

    def open_or_link(
        self, *, tenant: str, lane: str, need: str, resolver: str, output: str, item: str
    ) -> GapItem:
        """Link `item` to the open gap item for the need, opening one if there is none.

        The item then waits on that gap item. Linking an item twice links it once.
        """

    def get(self, gap_id: str) -> GapItem:
        """The gap item, or `KeyError`."""

    def note(self, gap_id: str, text: str) -> GapItem:
        """Add `text` to the open gap item's output, once, and return it, or `KeyError`: a later
        request for the same need (a person's add-to-set, after a build opened the gap item)
        reaches its resolver too. A closed gap item, or one that has the text, is unchanged."""

    def close(self, gap_id: str) -> GapItem:
        """Close the gap item and return it as closed, or `KeyError`. Closing a closed one
        changes nothing."""

    def for_item(self, tenant: str, item: str) -> tuple[GapItem, ...]:
        """The gap items the item waits on, open and closed, in the order it was linked."""

    def settle(self, tenant: str, item: str, keep: Collection[str] = ()) -> None:
        """The item's preflight answered: it now waits on the gap items `keep` and no others.

        The item is unlinked from every other open gap item, which it no longer needs closed. A
        closed gap item keeps the items it had, as the record of what it held up.
        """


class Preflight:
    """The `capability-checker` and `need` owners.

    `lookup` gives an item's lane and declared needs. `probes` has one probe per kind of need
    (`sortyard.kernel.capabilities.KINDS`); a checker that cannot exercise a kind is refused
    here, not found out by an item. `gaps` is where gap items are opened. `sink`, when given,
    gets every probe result; every result is also returned in the outcome's detail, which the
    item workflow records with the transition. `resolver` is who gets a gap item when the
    item's lane, and so the resolver it declares, could not be read.
    """

    def __init__(
        self,
        *,
        lookup: NeedsLookup,
        probes: Mapping[str, Probe],
        gaps: GapRegistry,
        sink: ResultSink | None = None,
        resolver: str = PLATFORM_RESOLVER,
    ) -> None:
        missing = sorted(set(KINDS) - set(probes))
        if missing:
            raise ValueError(f"no probe for {missing}")
        self._lookup, self._probes, self._gaps = lookup, dict(probes), gaps
        self._sink, self._resolver = sink, resolver

    def owners(self) -> dict[str, Owner]:
        """The two owners by the names the state table gives them, for `item.register`."""
        return {CHECKER_OWNER: self.check, NEED_OWNER: self.wait}

    def _task(self, tenant: str, item: str) -> TaskNeeds | str:
        """The item's lane and needs, or why they could not be read."""
        try:
            task = self._lookup(tenant, item)
        except Exception as error:
            return f"the lookup of the item's needs raised {type(error).__name__}: {error}"
        if not isinstance(task, TaskNeeds) or not isinstance(task.lane, Lane):
            return f"the lookup of the item's needs returned no task: {task!r}"
        return task

    def _where(self, task: TaskNeeds | str) -> tuple[str, str]:
        """The lane a gap item names and who resolves it: the lane's own resolver, or this
        checker's when the lane could not be read."""
        if isinstance(task, str):
            return UNKNOWN_LANE, self._resolver
        return task.lane.name, task.lane.resolver

    def _open(
        self, tenant: str, item: str, task: TaskNeeds | str, need: str, output: str
    ) -> GapItem:
        """Link the item to the open gap item for the need, opening one if there is none."""
        lane, resolver = self._where(task)
        return self._gaps.open_or_link(
            tenant=tenant, lane=lane, need=need, resolver=resolver, output=output, item=item
        )

    def _probe(self, text: str, lane: Lane, tenant: str) -> ProbeResult:
        """Exercise the need `text` names for an item of `tenant`; anything short of a passing
        result is a failure."""
        try:
            need = lane.check(text)
        except CapabilityError as error:
            return ProbeResult(False, str(error))
        try:
            probe = self._probes[need.kind]
            result = (
                probe(need, lane, tenant) if isinstance(probe, ForTenant) else probe(need, lane)
            )
        except drain.Drained:
            raise  # no probe Job while drained: the dispatch is held, not failed
        except Exception as error:
            return ProbeResult(False, f"the probe raised {type(error).__name__}: {error}")
        if not isinstance(result, ProbeResult) or not isinstance(result.passed, bool):
            return ProbeResult(False, f"the probe returned no result: {result!r}")
        return ProbeResult(result.passed, str(result.output))

    def _batched(
        self, texts: list[str], lane: Lane, key: tuple[str, str, int]
    ) -> dict[str, ProbeResult]:
        """The results of the needs whose probe takes many at once, one call per probe."""
        groups: dict[int, tuple[Any, dict[str, Need]]] = {}
        for text in texts:
            try:
                need = lane.check(text)
            except CapabilityError:
                continue  # `_probe` names why
            probe = self._probes[need.kind]
            if callable(getattr(probe, MANY, None)):
                groups.setdefault(id(probe), (probe, {}))[1][text] = need
        results: dict[str, ProbeResult] = {}
        for probe, needs in groups.values():
            try:
                found = getattr(probe, MANY)(list(needs.values()), lane, key)
            except drain.Drained:
                raise  # no probe Job while drained: the dispatch is held, not failed
            except Exception as error:
                why = f"the probe raised {type(error).__name__}: {error}"
                results.update(dict.fromkeys(needs, ProbeResult(False, why)))
                continue
            for text, need in needs.items():
                result = found.get(need) if isinstance(found, Mapping) else None
                if not isinstance(result, ProbeResult) or not isinstance(result.passed, bool):
                    result = ProbeResult(False, f"the probe returned no result: {result!r}")
                results[text] = ProbeResult(result.passed, str(result.output))
        return results

    def check(self, call: Payload) -> Payload:
        """The capability-checker: one probe per need; `ready`, or `gap` and no build.

        Safe to run again for the same dispatch (the engine retries a step whose worker died):
        the item is linked to a gap item once, and when this run answers the item waits on
        exactly the gap items this run found.
        """
        return self._check(call, self._task(str(call["tenant"]), str(call["item"])))

    def _check(self, call: Payload, task: TaskNeeds | str, keep: Collection[str] = ()) -> Payload:
        """`check`, on the item's lane and needs as read (or why they could not be). The item
        stays linked to the gap items `keep` as well as to those this run opened."""
        tenant, item = str(call["tenant"]), str(call["item"])
        dispatch = int(call["dispatch"])
        lane_name, resolver = self._where(task)
        limit: str | None = None
        if isinstance(task, str):
            # No lane, so no need can be exercised: the preflight itself is the failed need.
            results = {PREFLIGHT_NEED: ProbeResult(False, task)}
        else:
            lane, limit = task.lane, task.lane.gap_limit_text
            # The lane's defaults, then the task's own needs, each once. A task need is kept
            # as the text the task gave, so one the lane does not declare is still named in
            # its gap item.
            texts = dict.fromkeys([need.text for need in lane.defaults])
            for listed in task.needs:
                texts.setdefault(listed if isinstance(listed, str) else repr(listed))
            batched = self._batched(list(texts), lane, (tenant, item, dispatch))
            results = {
                text: batched[text] if text in batched else self._probe(text, lane, tenant)
                for text in texts
            }
        records = [
            ProbeRecord(tenant, item, lane_name, dispatch, need, found.passed, found.output)
            for need, found in results.items()
        ]
        if self._sink is not None:
            for record in records:
                self._sink(record)
        detail: dict[str, Any] = {
            "lane": lane_name,
            "probes": [record.to_record() for record in records],
        }
        failed = [record for record in records if not record.passed]
        opened = [self._open(tenant, item, task, record.need, record.output) for record in failed]
        self._gaps.settle(tenant, item, keep=[*(gap.id for gap in opened), *keep])
        if not failed:
            return {"outcome": "ready", "detail": detail}
        detail.update(
            need=failed[0].need,
            needs=[record.need for record in failed],
            gaps=[gap.id for gap in opened],
            resolver=resolver,
        )
        if limit is not None:
            detail["limit"] = limit  # the need sets the limit of the wait
        return {"outcome": "gap", "detail": detail}

    def wait(self, call: Payload) -> Payload | None:
        """The need: the item waits; `closed` arrives from `close_gap`.

        Two cases do something here.

        Preflight ran out of its limit, so no probe result names a need: a gap item naming the
        preflight itself is opened and the item waits on that. It is for the lane's resolver,
        or, when the lane cannot be read either, for this checker's own.

        The gap items the item waits on are all closed already. A `closed` sent before the item
        reached the wait cannot be read, so the answer is given now. The gap items are the ones
        the registry links the item to; when it links the item to none, they are the ones the
        detail names, and one the registry does not know counts as closed.

        An item that waits on something that is not a capability gap (none linked, none named)
        is left to wait: that wait is what a repeated decision ends in, and answering it here
        would send the item round again.
        """
        tenant, item = str(call["tenant"]), str(call["item"])
        if call.get("action") == OPEN_GAP_ACTION:
            task = self._task(tenant, item)
            output = "the preflight did not finish within its limit"
            if isinstance(task, str):
                output = f"{output}; {task}"
            self._open(tenant, item, task, PREFLIGHT_NEED, output)
            return None
        detail = call.get("detail")
        listed = detail.get("gaps") if isinstance(detail, Mapping) else None
        named = [gap_id for gap_id in listed or () if isinstance(gap_id, str)]
        linked = self._gaps.for_item(tenant, item)
        # What the registry links the item to decides; the detail's names decide only when
        # the registry links it to nothing (it lost the gap items, or never had them).
        if linked and any(gap.open for gap in linked):
            return None
        if not linked and not (named and all(self._closed(gap_id) for gap_id in named)):
            return None
        closed = [gap.id for gap in linked] or named
        return {"outcome": "closed", "detail": {"closed_gaps": closed}}

    def _closed(self, gap_id: str) -> bool:
        try:
            return not self._gaps.get(gap_id).open
        except KeyError:
            return True  # not known: nothing to wait for


class ItemsNotSignalled(Exception):
    """A gap item was closed, but some linked items could not be told. `items` names them.

    Calling `close_gap` again tells them. An item that is never told still leaves its wait
    when the wait's limit passes.
    """

    def __init__(self, gap: GapItem, failures: Mapping[str, Exception]) -> None:
        told = ", ".join(f"{item} ({error})" for item, error in failures.items())
        super().__init__(f"gap item {gap.id} is closed, but these items were not told: {told}")
        self.gap = gap
        self.items = tuple(failures)


async def close_gap(engine: Engine, gaps: GapRegistry, gap_id: str) -> GapItem | None:
    """Close a gap item and send every item linked to it back to preflight.

    Each linked item gets the outcome `closed` for its wait; an item that is not waiting
    ignores it, and one whose workflow has ended is passed over. Every linked item is tried:
    when some could not be told, `ItemsNotSignalled` names them after the rest were told. Safe
    to call again: closing a closed gap item sends the outcome again.

    A gap item the registry does not know gives None and nothing is sent, since nothing says
    which items it held. Those items are not held by it either: an unknown gap item counts as
    closed when their wait is next dispatched.
    """
    try:
        gap = gaps.close(gap_id)
    except KeyError:
        return None
    failures: dict[str, Exception] = {}
    for item in gap.items:
        if gap.id not in [linked.id for linked in gaps.for_item(gap.tenant, item)]:
            continue  # it waits on this gap item no more: a retry must not end another wait
        try:
            await send_outcome(
                engine,
                workflow_id(gap.tenant, item),
                state=WAITING_STATE,
                outcome="closed",
                detail={"closed_gaps": [gap.id]},
            )
        except WorkflowNotFound:
            continue
        except Exception as error:
            failures[item] = error
    if failures:
        raise ItemsNotSignalled(gap, failures)
    return gap


# --- the planning stage (plan item G3, I116's stage, P9) ------------------------------------

PLANNING_STATE = "planning"
# What a person may answer a need the lane file does not declare (D3, P9): add it to the lane
# file (the item waits on a gap item naming that lane-file change, for the lane's resolver;
# nothing is adopted: sets come from the lane file only, audit S2), re-scope the item, let it
# proceed without the need, or withdraw it (the work should not run; the item ends `withdrawn`
# with the reason). The shipped table lists them for the cause `unknown-need`.
UNKNOWN_OPTIONS = ("add-to-set", "re-scope", "proceed", "withdraw")

# From (tenant, item) to the items it must follow that have not merged (its prerequisites).
PrerequisitesLookup = Callable[[str, str], tuple[str, ...]]


def found_needs(detail: Any) -> list[str]:
    """The needs a wait is to open gap items for, when no planning stage opened them: a need
    found during the work (`missing-dependency` from a build or a fix: `{"need", "output"}`) or
    a need a person answered `add-to-set` for (`needs` as well). A wait the planner or the
    preflight opened names its `gaps`; a wait on capacity, on a person's answer, on the CI
    provider or on the base names no `output`; neither is one of these."""
    if not isinstance(detail, Mapping) or "gaps" in detail:
        return []
    if not isinstance(detail.get("need"), str) or not isinstance(detail.get("output"), str):
        return []
    listed = detail.get("needs")
    texts = [n for n in listed if isinstance(n, str)] if isinstance(listed, list) else []
    return list(dict.fromkeys(texts or [detail["need"]]))


class Planner(Preflight):
    """The `dependency-planner` owner of the planning stage, and the `need` owner of its wait.

    The planning stage comes before the queue: the item holds no lane slot while it is planned
    or waits (the shipped table gives `planning` and `waiting` `slot = "release"`). It resolves
    the item's needs (the lane file's defaults, the needs the item declares, and the needs
    it was found to lack in earlier work: the needs of the gap items it was linked to) and its
    prerequisites (the items it is blocked by that have not merged), and answers:

    - `unknown-need`, when the lane file does not declare a need: one decision naming every
      such need, with the options add-to-set, re-scope, proceed and withdraw; nothing is probed;
    - `gap`, when a probe failed: a gap item for the lane's resolver, as the preflight opens one,
      and the item waits on that named need;
    - `prerequisite`, when every probe passed and some item it must follow has not merged: it
      queues, and the scheduler releases it when they merge;
    - `ready` otherwise: it queues for a slot.

    Reading the spec for needs with an agent is off by default (SY-DEC-040 question 7) and not
    built here: a project that wants it adds it as an owner of its own.
    """

    def __init__(
        self, *, prerequisites: PrerequisitesLookup | None = None, **preflight: Any
    ) -> None:
        super().__init__(**preflight)
        self._prerequisites = prerequisites

    def owners(self) -> dict[str, Owner]:
        return {PLANNER_OWNER: self.plan, NEED_OWNER: self.wait}

    def _found(self, tenant: str, item: str) -> list[GapItem]:
        """The gap items of the needs earlier work found the item lacks: those it is linked to."""
        return [
            gap
            for gap in self._gaps.for_item(tenant, item)
            if gap.need not in (PREFLIGHT_NEED, CAPACITY_NEED)
        ]

    def plan(self, call: Payload) -> Payload:
        """The planner: unknown-need, gap, prerequisite or ready (above). Safe to run again for
        the same dispatch, as the preflight's check is.

        A need a person already answered proceed or re-scope for (the call's `settled`, which
        the item workflow keeps) is not asked about again, nor probed: the item goes on without
        it. A need whose add-to-set gap item (the lane-file change a person asked for: the
        call's `added` names those gap items by id, kept by the item workflow with the decision)
        is still open is not asked about again either: the item waits on that gap item, before
        any other need is asked about. Any other gap item (a probe's or a build's, for the same
        need too) holds back no question, whatever its output says."""
        tenant, item = str(call["tenant"]), str(call["item"])
        listed = call.get("settled")
        settled = {n for n in listed if isinstance(n, str)} if isinstance(listed, list) else set()
        task = self._task(tenant, item)
        if not isinstance(task, str):
            texts = dict.fromkeys(
                [*(need.text for need in task.lane.defaults), *map(str, task.needs)]
            )
            found = self._found(tenant, item)
            texts.update(dict.fromkeys(gap.need for gap in found))
            undeclared = []
            for text in texts:
                try:
                    task.lane.check(text)
                except CapabilityError as error:
                    if error.rule == "undeclared-need":
                        undeclared.append(text)
            unknown = [text for text in undeclared if text not in settled]
            # Every need the lane file declares is probed first, so no answer to the question
            # about the others (proceed, re-scope) lets the item past a failing one.
            lane = task.lane
            task = TaskNeeds(lane, tuple(text for text in texts if text not in undeclared))
            # The item stays linked to the gap items of the found needs the lane file still
            # does not declare and no person settled: they are the record that it lacks them,
            # so a retry of this dispatch, or planning again once a failing declared need's gap
            # item closes, still asks about them (or waits on the open one). Only a need the
            # lane file now declares is probed and let go.
            kept = [gap.id for gap in found if gap.need in unknown]
            # A person's add-to-set is pending while a gap item it was answered for (the call's
            # `added`: the ids of those gap items, which the item workflow keeps with the
            # decision) is open. Any other gap item (a probe's or a build's, one opened after
            # the answer for the same need too) is no such request, whatever its need or output:
            # that need is asked.
            given = call.get("added")
            asked_for = (
                {g for g in given if isinstance(g, str)} if isinstance(given, list) else set()
            )
            pending = [
                gap for gap in found if gap.id in asked_for and gap.need in unknown and gap.open
            ]
            asking = [text for text in unknown if text not in {gap.need for gap in pending}]
            checked = self._check(call, task, keep=kept)
            if checked["outcome"] == "ready" and pending:
                # Asked already: the lane-file change is open. The item waits on it before any
                # other need is asked about, so no answer (proceed) lets it past a lane-file
                # change a person asked for and that is still pending.
                detail = {
                    **checked["detail"],
                    "need": pending[0].need,
                    "needs": [gap.need for gap in pending],
                    "gaps": [gap.id for gap in pending],
                    "resolver": lane.resolver,
                }
                if lane.gap_limit_text is not None:
                    detail["limit"] = lane.gap_limit_text
                return {"outcome": "gap", "detail": detail}
            if checked["outcome"] == "ready" and asking:
                # Nothing to probe it against: a person says what the item does without it.
                # The options are those the item's pinned table takes (the call's `options`,
                # which the item workflow reads from it), so none is published that
                # requestItemChange would refuse; a call without them: the shipped ones.
                given_options = call.get("options")
                options = (
                    [o for o in given_options if isinstance(o, str)]
                    if isinstance(given_options, list)
                    else list(UNKNOWN_OPTIONS)
                )
                return {
                    "outcome": UNKNOWN_NEED,
                    "detail": {
                        **checked["detail"],
                        "lane": lane.name,
                        "need": asking[0],
                        "needs": asking,
                        "options": options,
                        "resolver": lane.resolver,
                        "finding": f"the lane file does not declare {', '.join(asking)}",
                    },
                }
        else:
            checked = self._check(call, task)
        if checked["outcome"] != "ready" or self._prerequisites is None:
            return checked
        waiting_on = self._prerequisites(tenant, item)
        if not waiting_on:
            return checked
        detail = {**checked["detail"], "prerequisites": list(waiting_on)}
        return {"outcome": "prerequisite", "detail": detail}

    def wait(self, call: Payload) -> Payload | None:
        """The need, as the preflight's, judged by the wait's own need: the gap items its detail
        names (as linked), else those of the need or needs it names. A wait that names a need no
        gap item stands for (model capacity, say) is not ended by any other gap item the item
        is linked to: its limit ends it.

        A wait entered with a need no planning opened a gap item for (`found_needs`: found during
        the work, or added to the set by a person's answer) first opens or joins the gap item for
        each, for the lane's resolver. A person's add-to-set that joins a gap item already open
        for the need (a build's report opened it) adds its request to that gap item's output,
        so the resolver is told of the lane-file change asked for. While an add-to-set's wait
        waits, it replies with the ids of the gap items it waits on (`gaps`, no outcome), which
        the item workflow keeps with the decision for the planning stage."""
        detail = call.get("detail")
        if call.get("action") == OPEN_GAP_ACTION or not isinstance(detail, Mapping):
            return super().wait(call)
        tenant, item = str(call["tenant"]), str(call["item"])
        found = found_needs(detail)
        if found:
            # A need found during the work that it was linked for before, open or closed, is not
            # opened again: a closed one sends it back to planning, which probes that need again.
            # A person's add-to-set asks for a lane-file change that no gap item it was linked
            # for before (a closed one for the need a build found) stands for: a gap item is
            # opened for it unless one is open already, or one opened for this answer (its
            # output names this answer's request) has closed: then it goes back to planning, as
            # when that gap item's close was told, and opens no other.
            linked = self._gaps.for_item(tenant, item)
            added = isinstance(detail.get("answered"), Mapping)
            own = str(detail["output"])
            held = {gap.need for gap in linked if gap.open or not added or own in gap.output}
            missing = [need for need in found if need not in held]
            task = self._task(tenant, item) if missing else None
            for need in missing:
                assert task is not None
                self._open(tenant, item, task, need, own)
            if added:
                for gap in self._gaps.for_item(tenant, item):
                    if gap.open and gap.need in found and own not in gap.output:
                        self._gaps.note(gap.id, own)
            mine = [gap for gap in self._gaps.for_item(tenant, item) if gap.need in found]
            judged = None if missing else self._judged(mine)
            if judged is None and added:
                # The gap items this answer's request waits on, by id: the item workflow keeps
                # them with the decision, and planning waits on those and no other gap item of
                # the same need (a probe's, opened after the request was answered).
                return {"gaps": [gap.id for gap in mine if gap.open]}
            return judged
        listed = detail.get("gaps")
        named = [g for g in listed if isinstance(g, str)] if isinstance(listed, list) else []
        linked = self._gaps.for_item(tenant, item)
        if named:
            mine = [gap for gap in linked if gap.id in named]
            if mine:
                return self._judged(mine)
            if all(self._closed(gap_id) for gap_id in named):
                return {"outcome": "closed", "detail": {"closed_gaps": named}}
            return None
        needs = [detail.get("need"), *(detail.get("needs") or ())]
        wanted = {need for need in needs if isinstance(need, str)}
        if wanted:
            return self._judged([gap for gap in linked if gap.need in wanted])
        return super().wait(call)

    @staticmethod
    def _judged(gaps: Collection[GapItem]) -> Payload | None:
        """`closed` when the wait's gap items are all closed; none, or one open: it waits."""
        if not gaps or any(gap.open for gap in gaps):
            return None
        return {"outcome": "closed", "detail": {"closed_gaps": [gap.id for gap in gaps]}}
