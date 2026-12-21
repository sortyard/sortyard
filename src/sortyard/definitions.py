"""The definition registry: state tables and decision policies as versioned definitions.

(Owner intent I112; DECISIONS.md SY-DEC-040, first slice entry 1, sy-definitions-registry-store;
stored in `sortyard.workflow`, migration 0020.) The item state table and the decision policy
were files in the image, the same for every project, changed only by a release. Here they
are definitions a workspace or a project adopts: each adoption is an immutable version,
checked before it is written, with its audit entry and ledger Event in the same transaction.
The format is unchanged: the same TOML, the same loaders (`sortyard.kernel.states.load`,
`sortyard.kernel.policy.load`).

A project's definition of a kind resolves to the project's latest version, else the workspace's,
else the image's file, which is returned byte for byte. Nothing is copied into the database
until someone adopts a version.

A version may hold no text and say instead that its scope follows the default
(sy-definitions-follow-default, `follow = "default"`): a scope whose latest version says so
resolves to the image's file as it is at that time, so a release's new default reaches it with
no adoption, and an admission pins the default's record as for any version. A project that
follows the default gets the image's file, not the workspace's version.

The item workflow (`sortyard.kernel.item`) interprets a table at the rules level it was written
for (the table's `version`) and keys some of its rules on the state names checking, reviewing
and fixing. Until those rules are in the table, a table that drops or re-owns one of those
states, or states another rules level than the running code interprets, is refused here, and so
is one that names an owner no worker registers (the image table's owners, which every worker is
held to by `item.register`).
"""

from __future__ import annotations

import dataclasses
import ipaddress
import os
import pathlib
import re
import tomllib
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import resources
from typing import Any, TypeGuard

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from sortyard import layers, redaction
from sortyard.api import store
from sortyard.api.store import Conn, Doc
from sortyard.kernel import asks, capabilities, item, policy, states
from sortyard.kernel.preflight import CHECKER_OWNER
from sortyard.lane.worker import (
    AGENT_SECURITY,
    DESIGN_OWNERS,
    FIX,
    MODES,
    NONCODE_OWNERS,
    REVIEW,
    REVIEWER_OWNER,
    SPEC_OWNER,
)

MERGE_OWNER, REFUSED, UNREVIEWED = item.MERGE_OWNER, item.REFUSED, item.UNREVIEWED
STATE_TABLE, DECISION_POLICY = "state-table", "decision-policy"
#: What a lane's work depends on (plan item G1, I116; migration 0023): the lane file's defaults,
#: repositories, secrets, services and check-limit. The lane's capability file is its only source
#: (audit of 2026-12-07, S2): a set is never adopted, through the API or otherwise, and every
#: item pins the default, the lane file itself (an empty record). A row a release before stored
#: is never read.
DEPENDENCY_SET = "dependency-set"
#: The box a job runs in (docs/decisions/environments-per-job-class.md, build step 1; migration
#: 0040): its toolchain, the services it may reach, its network stance and its sandbox profile.
#: Adopted per workspace or project like the state table and pinned at admission; never a
#: credential (R1), and never a profile that weakens the agent container's floor (R10).
ENVIRONMENT = "environment"
#: The known-flake signature registry (design of record docs/decisions/concierge-routine-stops.md,
#: build step 1; migration 0039): [[signature]] entries of a test id, a regular expression over a
#: check's output and the evidence that made it known-flaky. Read where it is used, never pinned at
#: admission, so a signature adopted later applies to items admitted earlier (`sortyard.flakes`).
FLAKE_SIGNATURES = "flake-signatures"
#: The ordered layers a Job's context is composed from, and which it may write
#: (sy-layered-persistence, migration 0041; `sortyard.layers`).
LAYER_STACK = "layer-stack"
#: The kinds the registry API serves and a scope adopts.
KINDS = (STATE_TABLE, DECISION_POLICY, FLAKE_SIGNATURES, ENVIRONMENT, LAYER_STACK)
#: The kinds an adoption checks against each other (`nobody_to_answer`).
PAIRED = (STATE_TABLE, DECISION_POLICY)
#: Every kind admission pins: a dependency set always as the default (the lane file). Not the
#: flake signatures, which apply as they are now.
PINNED = (STATE_TABLE, DECISION_POLICY, ENVIRONMENT, LAYER_STACK, DEPENDENCY_SET)
#: Every kind of the registry.
ALL_KINDS = (*KINDS, DEPENDENCY_SET)
#: The image's flake signatures: none.
FLAKE_SIGNATURES_TEXT = (
    "# Known-flake signatures: [[signature]] entries, each with test (the test id), pattern (a\n"
    "# regular expression found in the check's output), evidence (what made it known-flaky)\n"
    "# and repository (owner/name: the repository whose checks it is a known flake of).\n"
    "# The image's default has none.\n"
)
#: The longest pattern and evidence a signature holds, in characters.
PATTERN_LIMIT, EVIDENCE_LIMIT = 512, 2000
#: Why a dependency set is refused adoption.
LANE_FILE_ONLY = (
    "a dependency set is not adopted: the lane's capability file is its only source"
    " (audit of 2026-12-07, S2)"
)
#: The states every stored table keeps, with their owners: the slice limit (SY-DEC-040).
GUARDED = ("checking", "reviewing", "fixing")
#: The rules levels a stored table is admitted from: every level the workflow reads.
READ = (8, states.RULES_IN_TABLE, states.AUTO_DIRECT_LEVEL)
#: The deployment setting that names the highest rules level the registry adopts (chart value
#: `definitions.adoptLevel`). A new level is read by one release and adopted once that release
#: is the rollback floor: then this setting moves, not the code (SY-DEC-040, amended). Unset,
#: every level this release reads up to UNSET_TOP is adopted.
ADOPT_LEVEL_ENV = "SORTYARD_ADOPT_LEVEL"
#: The highest level adopted with the setting unset. Level 10 (`auto-direct`, a table answering
#: direct itself: sy-fix-diff-hold-auto-direct) is off by default: a deployment names it in the
#: setting once every kernel and worker that may run its items replays it (no rollback below).
UNSET_TOP = states.RULES_IN_TABLE


def item_kinds() -> tuple[str, ...]:
    """The finding kinds a table's review may block on (SY-DEC-024's, which every worker
    image carries on a finding)."""
    return item.BLOCKING


def adoptable() -> tuple[int, ...]:
    """The rules levels a table may be adopted at under this deployment's setting."""
    raw = os.environ.get(ADOPT_LEVEL_ENV, "").strip()
    if not raw:
        return tuple(level for level in READ if level <= UNSET_TOP)
    try:
        top = int(raw)
    except ValueError:  # a setting that is no level adopts nothing, and each refusal names it
        return ()
    return tuple(level for level in READ if level <= top)


#: What the first slice's definitions are of: the delivery item (spec/workflow.schema.json).
NAME = "item"
#: The ledger and audit object kind of an adoption.
OBJECT_KIND = "workflow"
#: What a version that holds no text may follow instead: the image's default.
FOLLOW_DEFAULT = "default"
#: Or, for a state table, the image's default with the spec stage (SY-DEC-045,
#: `states.spec_stage_text`): a project whose asks get a spec of record before any build, on
#: the shipped table as the running release ships it, so it never drifts from the default.
FOLLOW_SPEC_STAGE = "spec-stage"
#: Or, for a state table, the image's default with the design workflow (SY-DEC-046,
#: `states.design_stage_text`): a project whose risky items get a design and a design review
#: before any build, on the shipped table as the running release ships it.
FOLLOW_DESIGN_STAGE = "design-stage"
#: Or, for a state table, the image's default with the non-code workflow (sy-noncode-route,
#: `states.noncode_stage_text`): a project whose marked items are drafted and reviewed, never
#: built; and the same over the design workflow.
FOLLOW_NONCODE_STAGE = "noncode-stage"
FOLLOW_NONCODE_DESIGN_STAGE = "noncode-design-stage"
FOLLOWS = (
    FOLLOW_DEFAULT,
    FOLLOW_SPEC_STAGE,
    FOLLOW_DESIGN_STAGE,
    FOLLOW_NONCODE_STAGE,
    FOLLOW_NONCODE_DESIGN_STAGE,
)


def _noncode_over_design(text: str | None = None) -> str:
    """The default's table with the design workflow, then the non-code workflow over it."""
    return states.noncode_stage_text(states.design_stage_text(text))


#: The follow values only a state table takes, and the table each gives from the default's text.
TABLE_FOLLOWS = {
    FOLLOW_SPEC_STAGE: states.spec_stage_text,
    FOLLOW_DESIGN_STAGE: states.design_stage_text,
    FOLLOW_NONCODE_STAGE: states.noncode_stage_text,
    FOLLOW_NONCODE_DESIGN_STAGE: _noncode_over_design,
}
#: The kinds a scope can follow the default of: the table, the policy and the layer stack. The
#: image's dependency set is no set at all (the lane's file), which no stored text says to an
#: earlier release.
FOLLOWABLE = (STATE_TABLE, DECISION_POLICY, LAYER_STACK)


class Refused(ValueError):
    """The text cannot be adopted. `errors` names every rule found broken; `code` is the
    refusal's reason code (`definition`, or `nobody-to-answer`)."""

    def __init__(self, errors: list[str], code: str = "definition") -> None:
        super().__init__("; ".join(errors))
        self.errors = errors
        self.code = code


#: The reason code of an adoption refused because a person-owned state would have a question
#: cause nobody on the ask route can answer out of it (plan item D2, P4).
NOBODY_TO_ANSWER = "nobody-to-answer"
#: An adoption's evidence refused (sy-tuning-promotion-v2): a run that is not an eval run of the
#: workspace with a verdict of pass or fail.
EVIDENCE = "evidence"
#: The most eval runs one adoption names as its evidence.
EVIDENCE_RUNS = 32
#: Where a decision answer goes that may lead back to the state asked from: never counted.
_RETURNING = ("@origin", "@asked")
#: Where an answer goes that resolves to fixing or building: counted.
_FIX = "@fix"


def nobody_to_answer(table: states.StateTable, decided: policy.Policy) -> str | None:
    """The first person-owned state, decision state and cause (in table order) for which no
    answer counts, described; None when every one has one (the static check of
    sy-adopt-someone-to-ask: plan items D2, P4).

    An answer counts when it is not a closing one (its grant depends on the findings' kinds),
    its next is `@fix` or a named state that is not person-owned (not `@origin` or `@asked`,
    which may return to the state asked from), and the policy grants it to a role of the ask
    route (`asks.ROUTE`) for a request of kind other. A table whose decision states list no
    answers (before D3) is not checked."""
    persons = [s for s in table.states.values() if s.owner == item.PERSON_OWNER]
    deciders = [s for s in table.states.values() if s.decision and s.answers]
    for person in persons:
        question = {"state": person.name, "cause": "request", "request": {"kind": policy.OTHER}}
        for decider in deciders:
            for cause, offered in decider.answers.items():
                if any(_counts(table, decided, question, decider, a) for a in offered):
                    continue
                return (
                    f"state {person.name!r} is owned by a person, and nobody on the ask route "
                    f"({', '.join(asks.ROUTE)}) can answer its question of cause {cause!r} "
                    f"(decision state {decider.name!r}) so that the item leaves it: no answer "
                    f"listed for {cause!r} is granted to {' or '.join(asks.ROUTE)} by the "
                    "decision policy and leads to a state not owned by a person (closing "
                    "answers, @origin and @asked never count)"
                )
    return None


def _counts(
    table: states.StateTable,
    decided: policy.Policy,
    question: Mapping[str, Any],
    decider: states.State,
    answer: str,
) -> bool:
    if answer in policy.CLOSING:
        return False
    to = decider.next.get(answer)
    if not isinstance(to, str) or to in _RETURNING:
        return False
    if to != _FIX:
        target = table.states.get(to)
        if target is None or target.owner == item.PERSON_OWNER:
            return False
    return any(policy.grants(decided, question, answer, role) for role in asks.ROUTE)


@dataclass(frozen=True)
class Definition:
    """One definition as resolved or stored. `scope` is project, workspace or default; a
    default has no version, adopter or time."""

    kind: str
    scope: str
    project_id: str | None
    version: int | None
    text: str
    record: Mapping[str, Any]
    adopted_by: Mapping[str, Any] | None = None
    adopted_at: datetime | None = None
    reason: str | None = None
    #: On a stored version that holds no text: what its scope follows (`"default"`).
    follow: str | None = None
    #: On a resolved default: the stored version whose scope chose to follow it, if one did.
    via: Definition | None = None
    #: The eval runs (ids) its adopter named as the evidence for it; None when none was named.
    evidence: tuple[str, ...] | None = None

    def ref(self) -> Doc:
        """Which definition this is: kind, scope, project and version."""
        return {
            "kind": self.kind,
            "scope": self.scope,
            "project_id": self.project_id,
            "version": self.version,
        }

    def doc(self) -> Doc:
        return {
            **self.ref(),
            "text": self.text,
            "adopted_by": dict(self.adopted_by) if self.adopted_by is not None else None,
            "adopted_at": _when(self.adopted_at),
            "reason": self.reason,
            "follow": self.follow,
            "followed_by": (
                {
                    **self.via.ref(),
                    "adopted_by": dict(self.via.adopted_by) if self.via.adopted_by else None,
                    "adopted_at": _when(self.via.adopted_at),
                    "reason": self.via.reason,
                }
                if self.via is not None
                else None
            ),
            # An environment's checked record (its loader's, credential-free, R1) is served with
            # its text: what its jobs run in, as the registry holds it.
            **({"record": dict(self.record)} if self.kind == ENVIRONMENT else {}),
            # The eval runs it was adopted with (sy-tuning-promotion-v2); absent when none.
            **({"evidence": list(self.evidence)} if self.evidence is not None else {}),
        }


def _when(at: datetime | None) -> str | None:
    return at.astimezone(UTC).isoformat().replace("+00:00", "Z") if at else None


def _image_table() -> states.StateTable:
    return states.shipped()


def _policy_record(loaded: policy.Policy) -> dict[str, Any]:
    return policy.to_record(loaded)


def _table_errors(text: str, levels: tuple[int, ...]) -> tuple[list[str], dict[str, Any] | None]:
    """Every broken rule of a state table's text, and its record when there is none.

    The loader stops at the first rule it finds broken; the slice's own rules below are all
    reported, as far as the text can be read."""
    errors: list[str] = []
    record: dict[str, Any] | None = None
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        return [f"not valid TOML: {error}"], None
    errors += states.errors(text)
    if not errors:
        loaded = states.load(text)
        record = states.to_record(loaded)
        # A table with a delivery stop is adopted and pinned only with its whole non-code route
        # (sy-noncode-route): the one validator activation reads (`states.noncode_route`).
        owners = {s.owner for s in loaded.states.values()}
        if owners & {states.AUTHOR_OWNER, states.DELIVERY_REVIEWER_OWNER}:
            route = states.noncode_route_errors(loaded, adopting=True)
            errors += [f"non-code route: {e}" for e in route]
    image = _image_table()
    level = raw.get("version")
    if level in READ and level not in levels:
        errors.append(
            f"version: rules level {level} is read by this release but not adopted under the "
            f"setting {ADOPT_LEVEL_ENV} (chart definitions.adoptLevel), which adopts up to level "
            f"{max(levels, default=0)}; it is raised once no release that cannot read level "
            f"{level} can be rolled back to"
        )
    elif level not in levels:
        errors.append(
            f"version: the table states rules level {level!r}; the running workflow "
            f"interprets levels {list(levels)}"
        )
    body = raw.get("states")
    body = body if isinstance(body, Mapping) else {}
    # Which finding kinds block is the project's, among those every worker image carries: an
    # image before level 9 keeps only these kinds on a finding, so another kind would reach the
    # workflow without its kind and pass (a later level adds kinds with the image that carries
    # them, SY-DEC-040).
    for name, state in body.items():
        review = state.get("review") if isinstance(state, Mapping) else None
        kinds = review.get("blocking") if isinstance(review, Mapping) else None
        if isinstance(kinds, list) and (odd := [k for k in kinds if k not in item_kinds()]):
            errors.append(
                f"state {name!r}: review.blocking names {odd}; a finding kind that blocks is one "
                f"of {list(item_kinds())}"
            )
    # The slice limit (SY-DEC-040, section 5 and the I117 amendment): a table cannot drop or
    # re-own checking, reviewing or fixing, at any level. Level 8 also keys its rules on them.
    guarded = GUARDED
    for name in guarded:
        wanted = image.states[name].owner
        state = body.get(name)
        why = (
            "the slice keeps it"
            if isinstance(level, int) and level >= states.RULES_IN_TABLE
            else ("the running workflow keys rules on it")
        )
        if not isinstance(state, Mapping):
            errors.append(f"state {name!r}: {why}; it must stay, owned by {wanted!r}")
        elif state.get("owner") != wanted:
            errors.append(
                f"state {name!r}: {why}; its owner must stay {wanted!r}, not {state.get('owner')!r}"
            )
    checking = body.get("checking")
    if isinstance(checking, Mapping) and "limit" in checking:
        limit = checking["limit"]
        if not isinstance(limit, str) or limit in ("none", "same-pass"):
            errors.append(
                "state 'checking': its limit must be a duration (a lane's check-limit replaces it)"
            )
    # The owners a worker registers (`item.register` holds every worker to the image table's
    # non-decision owners) and the one decision step: a work state needs the first, a decision
    # state the second. The executor and the reviewer work in the mode their state's name
    # gives (`sortyard.lane.worker.MODES`).
    workers = {s.owner for s in image.states.values() if s.owner and not s.decision}
    # The preflight's owner, which the planning stage replaced in the image table (G3): every
    # lane runtime still registers it, for items and tables that keep preflight.
    workers.add(CHECKER_OWNER)
    # The spec stage's writer (SY-DEC-045): every lane runtime registers it, for a project table
    # with a spec stage (`states.spec_stage_text`); the shipped table has none.
    workers.add(SPEC_OWNER)
    # The design workflow's designer and design reviewer (SY-DEC-046), likewise, for a project
    # table with the design workflow (`states.design_stage_text`).
    workers.update(DESIGN_OWNERS.values())
    # The non-code workflow's author and delivery reviewer (sy-noncode-route), likewise.
    workers.update(NONCODE_OWNERS.values())
    decider = next(s.owner for s in image.states.values() if s.decision)
    owner_of = {"review": REVIEWER_OWNER, "spec": SPEC_OWNER, **DESIGN_OWNERS, **NONCODE_OWNERS}
    modes = {name: owner_of.get(mode, "executor") for name, mode in MODES.items()}
    for name, state in body.items():
        if not isinstance(state, Mapping) or not isinstance(state.get("owner"), str):
            continue
        owner, deciding = state["owner"], state.get("decision") is True
        if deciding and owner != decider:
            errors.append(f"state {name!r}: a decision state is owned by {decider!r}")
        elif not deciding and owner not in workers:
            errors.append(
                f"state {name!r}: no worker registers the owner {owner!r} "
                f"(known: {sorted(workers)})"
            )
        elif owner in modes.values() and modes.get(name) != owner:
            named = sorted(n for n, o in modes.items() if o == owner)
            errors.append(
                f"state {name!r}: the {owner} works in the mode its state's name gives; a "
                f"state it owns is named one of {named}"
            )
    # A release before pinning (SY-DEC-040 entry 3) clears a link only on the state named merged:
    # a table whose merged change ends anywhere else (or nowhere) would clear links differently
    # after a rollback to such a release. Until none can be rolled back to, a table has exactly
    # one merged state: terminal, named merged.
    merging = [
        name
        for name, state in body.items()
        if isinstance(state, Mapping) and state.get("lifecycle") == "merged"
    ]
    merged_state = body.get("merged")
    if merging != ["merged"] or not (
        isinstance(merged_state, Mapping) and merged_state.get("terminal") is True
    ):
        errors.append(
            "state 'merged': a merged change ends in exactly one terminal state, named merged, "
            f'with lifecycle = "merged" (found {merging}); a release before pinning, which a '
            "rollback may run, clears links on no other"
        )
    # The running workflow judges a verify round itself and reports approved or findings
    # (SY-DEC-024): a review state must handle both, wherever they lead.
    for name, state in body.items():
        if not isinstance(state, Mapping) or not isinstance(state.get("next"), Mapping):
            continue
        nexts = state["next"]
        at_rules = isinstance(level, int) and level >= states.RULES_IN_TABLE
        if name == "reviewing" if not at_rules else "review" in state:
            for verdict in ("approved", "findings"):
                if verdict not in nexts:
                    errors.append(
                        f"state {name!r}: the running workflow reports {verdict!r} from a "
                        "verify round; next must handle it"
                    )
        # A refused review reaches the decision, whose answers (a person's, or a pinned policy's
        # automatic one: waive...) can lead on to merging by any route. Only a merge bound to the
        # head the last review gave its verdict on (`item.merge_bound`) keeps that from merging
        # what no review approved, so only such a table declares refused; the lane forwards a
        # refusal by the same rule read from the item's pinned table (`item.refusal_routed`).
        # A table on the legacy merge path takes its refusals as failed reviews (R9), whichever
        # of its states would declare one.
        merges = [
            s.get("next")
            for s in body.values()
            if isinstance(s, Mapping) and s.get("owner") == MERGE_OWNER
        ]
        if REFUSED in nexts and not item.merge_bound(level, merges):
            errors.append(
                f"state {name!r}: next {REFUSED!r} is declared only by a table whose merge "
                f"is bound to the reviewed head: rules level 9 or later, and every "
                f"{MERGE_OWNER} state's next takes {UNREVIEWED!r} (the legacy merge path ends "
                "a refused review as a failed one)"
            )
        # Only an approval authorizes a merge: no other way a review ends (a refusal, a
        # capacity wait, a result that cannot be read...) may lead to the merge adapter, which
        # would take that outcome's head for the commit the review approved (R9; CASE 6 of
        # sy-review-refusal-outcome). This holds for every state a review Job runs in (the lane
        # dispatches one by the state's name or owner) or that carries review rules, whether or
        # not the optional `review` metadata is present.
        # A review's findings go to a fix, which works in fix mode (the mode its state's name
        # gives): never a build (it starts the work over without the findings) or any other
        # state. A table's own direct (`auto-direct`) and a person's direct send the held
        # findings there too (sy-fix-diff-hold-auto-direct).
        fix_to = nexts.get("findings")
        if MODES.get(name) == REVIEW and "findings" in nexts and MODES.get(str(fix_to)) != FIX:
            fixes = sorted(n for n, m in MODES.items() if m == FIX)
            errors.append(
                f"state {name!r}: next 'findings' = {fix_to!r} does not run in fix mode; a "
                f"review's findings lead to one of {fixes}"
            )
        reviews = "review" in state or REVIEWER_OWNER in (modes.get(name), state.get("owner"))
        if not reviews:
            continue
        for outcome, target in nexts.items():
            to = body.get(target) if isinstance(target, str) else None
            if outcome != "approved" and isinstance(to, Mapping) and to.get("owner") == MERGE_OWNER:
                errors.append(
                    f"state {name!r}: only approved leads to the merge adapter; next "
                    f"{outcome!r} = {target!r} would merge a head no review approved"
                )
    # At rules level 9 on, a merge is bound to the head the last review gave its verdict on only
    # where the merge adapter's own next takes unreviewed (`item.merge_bound`, applied to each
    # adapter alone). A review's failure route (its default: retries spent, then on) may lead
    # through checks, fixes and decision answers to any such adapter, which would otherwise read
    # the stay's own head as the reviewed one and merge what no review approved (R9). Every
    # adapter is held to it; reachability names one route as the witness.
    if isinstance(level, int) and not isinstance(level, bool) and level > 8:
        reviewers = [
            name
            for name, state in body.items()
            if isinstance(state, Mapping)
            and ("review" in state or REVIEWER_OWNER in (modes.get(name), state.get("owner")))
        ]
        for name, state in body.items():
            if not isinstance(state, Mapping) or state.get("owner") != MERGE_OWNER:
                continue
            if item.merge_bound(level, [state.get("next")]):
                continue
            witness = next(
                (w for r in reviewers if (w := _failure_route(body, r, name)) is not None), None
            )
            via = ""
            if witness is not None:
                via = f"; the failure route of review state {witness[0]!r} reaches it: " + (
                    _route_text(witness)
                )
            errors.append(
                f"state {name!r}: at rules level 9 or later every {MERGE_OWNER} state's next "
                f"takes {UNREVIEWED!r}, so a merge is bound to the head a review approved "
                f"(R9){via}"
            )
    return errors, (record if not errors else None)


def _edges(state: Mapping[str, Any]) -> list[tuple[str, object]]:
    """A state's transitions in stable order, each with its label: its next map's outcomes (a
    decision state's answers) as the table writes them, then its default's to and then."""
    found: list[tuple[str, object]] = []
    nexts = state.get("next")
    if isinstance(nexts, Mapping):
        found += [(str(outcome), target) for outcome, target in nexts.items()]
    default = state.get("default")
    if isinstance(default, Mapping):
        found += [(f"default.{key}", default[key]) for key in ("to", "then") if key in default]
    return found


def _failure_route(body: Mapping[str, Any], review: str, goal: str) -> list[str] | None:
    """The first route, breadth first, from review state `review`'s declared failure route
    (default.to or default.then) to state `goal`: [review, label, state, label, ..., goal], or
    None when its failure route never reaches it. Only named states are followed (`_named`)."""
    state = body.get(review)
    default = state.get("default") if isinstance(state, Mapping) else None
    if not isinstance(default, Mapping):
        return None
    queue: list[list[str]] = []
    seen: set[str] = set()
    for key in ("to", "then"):
        target = default.get(key)
        if _named(target, body) and target not in seen:
            seen.add(target)
            queue.append([review, f"default.{key}", target])
    while queue:
        route = queue.pop(0)
        at = route[-1]
        if at == goal:
            return route
        here = body.get(at)
        if not isinstance(here, Mapping):
            continue
        for label, target in _edges(here):
            if _named(target, body) and target not in seen:
                seen.add(target)
                queue.append([*route, label, target])
    return None


def _named(target: object, body: Mapping[str, Any]) -> TypeGuard[str]:
    """Whether a transition target is a declared state the item goes to as written: never a
    target the workflow resolves (`@origin`, `@asked`, `@fix`), even where a state bears its
    name, since the item goes where the workflow resolves it, not to that state."""
    return isinstance(target, str) and target not in states.RESOLVED and target in body


def _route_text(route: list[str]) -> str:
    """A witness route as text: `reviewing -default.then-> checking-after-fix -green-> ...`."""
    text = route[0]
    for index in range(1, len(route), 2):
        text += f" -{route[index]}-> {route[index + 1]}"
    return text


def _signature_errors(text: str) -> tuple[list[str], dict[str, Any] | None]:
    """Every broken rule of a flake-signatures text, each signature named by its index (from 1),
    and its record ({"signatures": [{test, pattern, evidence[, repository]}, ...]}) when it
    breaks none."""
    try:
        doc = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        return [f"not TOML: {error}"], None
    errors = [
        f"unknown key {key!r}: a text holds [[signature]] entries"
        for key in doc
        if key != "signature"
    ]
    entries = doc.get("signature", [])
    if not isinstance(entries, list):
        return [*errors, "signature is a list of [[signature]] tables"], None
    signatures: list[dict[str, str]] = []
    seen: dict[tuple[str, str, str], int] = {}
    for index, entry in enumerate(entries, start=1):
        where = f"signature {index}"
        if not isinstance(entry, dict):
            errors.append(f"{where}: is not a table")
            continue
        errors += [
            f"{where}: unknown key {key!r} (test, pattern, evidence, repository)"
            for key in entry
            if key not in ("test", "pattern", "evidence", "repository")
        ]
        repository = entry.get("repository")
        if repository is not None and (not isinstance(repository, str) or not repository.strip()):
            errors.append(f"{where}: repository is the test's repository (owner/name), a string")
        test, pattern, evidence = (entry.get(k) for k in ("test", "pattern", "evidence"))
        if not isinstance(test, str) or not test.strip():
            errors.append(f"{where}: test is the failed test's id, a non-empty string")
        if not isinstance(pattern, str) or not pattern:
            errors.append(f"{where}: pattern is a regular expression, a non-empty string")
        elif len(pattern) > PATTERN_LIMIT:
            errors.append(f"{where}: pattern is longer than {PATTERN_LIMIT} characters")
        else:
            # Compiled only, never run: an operator's pattern is not evaluated in the API
            # process (a pattern can cost unbounded time even on empty input). The matcher, not
            # the check, keeps a test id alone from matching (`sortyard.flakes`).
            try:
                re.compile(pattern)
            except (re.error, RecursionError, OverflowError) as error:
                errors.append(f"{where}: pattern does not compile: {error}")
        if not isinstance(evidence, str) or not evidence.strip():
            errors.append(f"{where}: evidence is missing: say what made it known-flaky")
        elif len(evidence) > EVIDENCE_LIMIT:
            errors.append(f"{where}: evidence is longer than {EVIDENCE_LIMIT} characters")
        if isinstance(test, str) and isinstance(pattern, str):
            first = seen.setdefault((test, pattern, str(repository or "")), index)
            if first != index:
                errors.append(f"{where}: the same test and pattern as signature {first}")
        if isinstance(test, str) and isinstance(pattern, str) and isinstance(evidence, str):
            signature = {"test": test, "pattern": pattern, "evidence": evidence}
            if isinstance(repository, str):
                # The repository the test is a flake of: the flake registry registers a test
                # only for the repository its signature names (sy-flake-auto-recheck).
                signature["repository"] = repository
            signatures.append(signature)
    return errors, (None if errors else {"signatures": signatures})


def _holds_nul(value: Any) -> bool:
    """Whether a checked record holds an actual NUL character in any string, key or value, at
    any depth (a TOML escape decodes to one; the printed text `\\u0000` is not one)."""
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, Mapping):
        return any(_holds_nul(k) or _holds_nul(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(_holds_nul(v) for v in value)
    return False


def check(
    kind: str, text: str, levels: tuple[int, ...] | None = None
) -> tuple[list[str], dict[str, Any] | None]:
    """Every broken rule of `text` as a definition of `kind`, and its checked record when it
    breaks none. `levels` are the state-table rules levels accepted: those a table may be adopted
    at (`adoptable()`, the default), or, for a stored table checked again at admission, `READ`."""
    levels = adoptable() if levels is None else levels
    if kind not in ALL_KINDS:
        raise ValueError(f"kind is one of {list(ALL_KINDS)}")
    if not isinstance(text, str) or not text.strip():
        return ["the definition is empty"], None
    if "\x00" in text:
        return ["the definition holds a NUL character, which cannot be stored"], None
    if kind == STATE_TABLE:
        found, record = _table_errors(text, levels)
    elif kind == ENVIRONMENT:
        found, record = environment_errors(text)
    elif kind == FLAKE_SIGNATURES:
        found, record = _signature_errors(text)
    elif kind == LAYER_STACK:
        found = layers.errors(text)
        record = None if found else layers.to_record(layers.load(text))
    elif kind == DEPENDENCY_SET:
        try:
            found, record = [], capabilities.set_record(text)
        except capabilities.CapabilityError as error:
            found, record = [str(error)], None
    else:
        found = policy.errors(text)
        record = None if found else _policy_record(policy.load(text))
    if record is not None and _holds_nul(record):
        return ["the definition holds a NUL character (\\u0000), which cannot be stored"], None
    return found, record


#: The environment's four sections (the design's fields).
ENVIRONMENT_SECTIONS = ("toolchain", "services", "network", "sandbox-profile")
#: The kinds a toolchain entry declares: the in-worker need kinds without the credential
#: (`capabilities.IN_WORKER` less CREDENTIAL): a credential is never an environment's (R1).
TOOLCHAIN_KINDS = ("tool", "data")
#: The dependency set's own keys (`capabilities.set_record`): the lane file's, never an
#: environment's (one rule each, the design's "Relationship to #291").
DEPENDENCY_SET_KEYS = ("defaults", "repositories", "secrets", "check-limit", "needs", "lane")
#: A key that names a credential or a Secret, at any depth (R1).
_CREDENTIAL_KEY = re.compile(
    r"credential|secret|token|passw|api[-_]?key|private[-_]?key|auth(?!or)|bearer|cookie"
    r"|envfrom|valuefrom",
    re.IGNORECASE,
)
#: One DNS label (RFC 1123): letters, digits and inner hyphens, 1 to 63 characters.
_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
#: A CIDR prefix length: decimal digits only (never a dotted mask).
_PREFIX = re.compile(r"[0-9]{1,3}")


def environment_shipped_text() -> str:
    """The text of the environment this package ships."""
    return resources.files("sortyard").joinpath("environment_default.toml").read_text()


def _credential_shaped(text: str) -> bool:
    """Whether the one redaction every read uses (`sortyard.redaction`) masks part of `text`."""
    return bool(redaction.masked(text) != text)


def _part(key: object) -> str:
    """A key as a field path names it: masked when it is itself credential-shaped, so a refusal
    never echoes a credential back."""
    return redaction.MASK if _credential_shaped(str(key)) else str(key)


#: The most diagnostics a refusal carries, in count and in total bytes (each one cut to the
#: byte budget too): a document within the text limit never makes the loader allocate more
#: than its own size for its refusal, whatever it nests or repeats.
DIAGNOSTIC_LIMIT = 50
DIAGNOSTIC_BYTES = 16 * 1024


class _Diagnostics(list[str]):
    """The refusals of one environment, bounded (DIAGNOSTIC_LIMIT, DIAGNOSTIC_BYTES): past
    either bound a refusal is counted, not kept, and `bounded()` ends the list with a note of how
    many were left out. `room()` says whether one more would be kept, so a caller builds a
    message (a field path) only when it will be."""

    def __init__(self) -> None:
        super().__init__()
        self.size = 0
        self.dropped = 0

    def room(self) -> bool:
        return len(self) < DIAGNOSTIC_LIMIT and self.size < DIAGNOSTIC_BYTES

    def append(self, message: str) -> None:
        if not self.room():
            self.dropped += 1
            return
        budget = DIAGNOSTIC_BYTES - self.size
        if len(message.encode()) > budget:
            message = message.encode()[: max(budget - 3, 0)].decode(errors="ignore") + "..."
        self.size += len(message.encode())
        super().append(message)

    def extend(self, messages: Any) -> None:
        for message in messages:
            self.append(message)

    def __iadd__(self, messages: Any) -> _Diagnostics:  # type: ignore[override,misc]
        self.extend(messages)
        return self

    def bounded(self) -> list[str]:
        kept = list(self)
        if self.dropped:
            kept.append(f"... and {self.dropped} more refusals, not listed")
        return kept


def _entries(value: dict[str, Any] | list[Any], top: bool) -> Iterator[tuple[Any, str, Any]]:
    """The children of a table or an array, each with the one path segment it adds."""
    if isinstance(value, dict):
        for key, held in value.items():
            yield key, (_part(key) if top else f".{_part(key)}"), held
    else:
        for index, held in enumerate(value):
            yield None, f"[{index}]", held


def _credential_paths(doc: Mapping[str, Any], found: _Diagnostics) -> None:
    """Every credential in `doc`, as a refusal naming its field path and never its value: a key
    that names a credential or a Secret, a key or a string the redaction recognizes as a credential
    value (a GitHub token, a PEM key...), at any depth. Walked depth-first with one path, a
    segment pushed on the way down and popped on the way up, and a lazy iterator per open table
    or array: memory is the document's depth, never its breadth times its depth, and a path is
    joined into text only for a refusal that is kept."""
    path: list[str] = []
    stack: list[Iterator[tuple[Any, str, Any]]] = [_entries(dict(doc), True)]
    while stack:
        step = next(stack[-1], None)
        if step is None:
            stack.pop()
            if stack:  # the root adds no segment
                path.pop()
            continue
        key, segment, held = step
        path.append(segment)
        if key is not None and (_CREDENTIAL_KEY.search(str(key)) or _credential_shaped(str(key))):
            if found.room():
                found.append(
                    f"{''.join(path)} is a credential or Secret-bearing field: an environment"
                    " holds no credential (R1)"
                )
            else:
                found.dropped += 1
        if isinstance(held, (dict, list)):
            stack.append(_entries(held, False))
            continue
        if isinstance(held, str) and _credential_shaped(held):
            if found.room():
                found.append(
                    f"{''.join(path)} holds a credential value: an environment holds none (R1)"
                )
            else:
                found.dropped += 1
        path.pop()


def _closed(table: Any, where: str, allowed: tuple[str, ...], errors: list[str]) -> bool:
    if not isinstance(table, dict):
        errors.append(f"{where} is a table")
        return False
    errors += (
        f"{where}.{_part(key)} is not a field of an environment"
        for key in table
        if key not in allowed and not _CREDENTIAL_KEY.search(str(key))  # named above as such
    )
    return True


def _toolchain_name(kind: Any, name: Any) -> bool:
    """Whether `name` is the name a need of `kind` takes (`capabilities.Need.parse`, the one rule
    of a need's form): a program for a tool, an absolute path for data."""
    if kind not in TOOLCHAIN_KINDS or not isinstance(name, str):
        return False
    try:
        capabilities.Need.parse(f"{kind}:{name}")
    except capabilities.CapabilityError:
        return False
    return True


def _host(host: Any) -> bool:
    """Whether `host` is an IP address (v4 or v6, no zone) or a DNS name: dot-separated labels
    of RFC 1123, none empty, at most 253 characters, its last label not all digits, written with
    or without the one trailing dot of the root (`db.example.`)."""
    if not isinstance(host, str) or not host or "%" in host:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    if host.endswith("."):  # the root, once: fully qualified
        host = host[:-1]
    labels = host.split(".")
    return (
        len(host) <= 253
        and all(_LABEL.fullmatch(label) for label in labels)
        and not labels[-1].isdigit()
    )


def _cidr(block: Any) -> str | None:
    """`block` as an ordinary CIDR block (address/prefix, no host bits, no zone), else None. The
    prefix is a length in decimal digits: a dotted net or host mask (`10.0.0.0/255.0.0.0`),
    which `ipaddress` would also take, is not a CIDR block."""
    if not isinstance(block, str) or "%" in block:
        return None
    _, slash, prefix = block.partition("/")
    if not slash or not _PREFIX.fullmatch(prefix):
        return None
    try:
        return str(ipaddress.ip_network(block))
    except ValueError:
        return None


def environment_errors(text: str) -> tuple[list[str], dict[str, Any] | None]:
    """Every broken rule of `text` as an environment, and its record when it breaks none. The one
    loader of the kind: the shipped file, a check and an adoption all go through it. Closed: every
    table refuses a key it does not declare. Refused: a credential or Secret-bearing field, or a
    credential value the redaction recognizes, at any depth and in a comment, a toolchain entry of
    kind credential (R1), a sandbox-profile that sets a floor key (AGENT_SECURITY) to anything but
    the floor's value (R10), and the dependency set's keys. No refusal echoes a value."""
    try:
        doc = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        return [f"the environment is not TOML: {error}"], None
    except RecursionError:  # nested past the parser's depth: refused, never a crash
        return ["the environment is not TOML: it is nested too deeply"], None
    errors = _Diagnostics()
    _credential_paths(doc, errors)
    if not errors and _credential_shaped(text):  # the stored text is served whole, comments too
        errors.append(
            "the environment's text holds a credential value outside its fields (a comment):"
            " an environment holds none (R1)"
        )
    for key in doc:
        if key in DEPENDENCY_SET_KEYS:
            errors.append(f"{key} is a dependency-set key, not an environment's")
        elif key not in ENVIRONMENT_SECTIONS and not _CREDENTIAL_KEY.search(key):
            errors.append(
                f"{_part(key)} is not a field of an environment: {list(ENVIRONMENT_SECTIONS)}"
            )
    record: dict[str, Any] = {}
    toolchain = doc.get("toolchain", [])
    if not isinstance(toolchain, list):
        errors.append("toolchain is a list of {kind, name} entries")
        toolchain = []
    record["toolchain"] = []
    for index, entry in enumerate(toolchain):
        where = f"toolchain[{index}]"
        if not _closed(entry, where, ("kind", "name"), errors):
            continue
        kind, name = entry.get("kind"), entry.get("name")
        if kind == "credential":
            errors.append(
                f"{where}.kind is credential: an environment's toolchain holds no credential (R1)"
            )
        elif kind not in TOOLCHAIN_KINDS:
            errors.append(f"{where}.kind is one of {list(TOOLCHAIN_KINDS)}")
        elif not _toolchain_name(kind, name):
            form = "an absolute path" if kind == "data" else "a program's name"
            errors.append(f"{where}.name is {form}")
        record["toolchain"].append({"kind": kind, "name": name})
    services = doc.get("services", [])
    if not isinstance(services, list):
        errors.append("services is a list of {host, port} entries")
        services = []
    record["services"] = []
    for index, entry in enumerate(services):
        where = f"services[{index}]"
        if not _closed(entry, where, ("host", "port"), errors):
            continue
        host, port = entry.get("host"), entry.get("port")
        if not _host(host):
            errors.append(f"{where}.host is a DNS name or an IP address")
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            errors.append(f"{where}.port is a port, 1 to 65535")
        record["services"].append({"host": host, "port": port})
    network = doc.get("network", {})
    record["network"] = {"egress": []}
    if _closed(network, "network", ("egress",), errors):
        egress = network.get("egress", [])
        if not isinstance(egress, list):
            errors.append("network.egress is a list of CIDR blocks")
            egress = []
        for index, block in enumerate(egress):
            cidr = _cidr(block)
            if cidr is None:
                errors.append(f"network.egress[{index}] is a CIDR block (address/prefix)")
            else:
                record["network"]["egress"].append(cidr)
    profile = doc.get("sandbox-profile", {})
    record["sandbox-profile"] = {}
    if _closed(profile, "sandbox-profile", (*AGENT_SECURITY, "runAsUser"), errors):
        for key, value in profile.items():
            if key in AGENT_SECURITY:
                if value is not AGENT_SECURITY[key]:
                    errors.append(
                        f"sandbox-profile.{key} must be {str(AGENT_SECURITY[key]).lower()}: a"
                        " profile never weakens the agent container's floor (R10)"
                    )
                record["sandbox-profile"][key] = value
            elif key == "runAsUser":
                if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                    errors.append("sandbox-profile.runAsUser is a positive user id (not root)")
                record["sandbox-profile"][key] = value
    if errors or errors.dropped:
        return errors.bounded(), None
    return [], record


def image_text(kind: str) -> str:
    """The default text of `kind`: the image's state table; the deployment's decision policy
    (`SORTYARD_DECISION_POLICY`, the chart's kernel.decisionPolicy, which the kernel reads too),
    else the image's."""
    if kind == STATE_TABLE:
        return states.shipped_text()
    if kind == DEPENDENCY_SET:  # the item's lane file is the set: nothing of the registry's
        return ""
    if kind == ENVIRONMENT:
        return environment_shipped_text()
    if kind == FLAKE_SIGNATURES:
        return FLAKE_SIGNATURES_TEXT
    if kind == LAYER_STACK:
        return layers.image_text()
    configured = os.environ.get("SORTYARD_DECISION_POLICY")
    if configured:
        return pathlib.Path(configured).read_text()
    return policy.shipped_text()


def default(kind: str) -> Definition:
    """The default definition of `kind`: the file the image ships (the deployment's own decision
    policy, when it configures one), as it is."""
    text = image_text(kind)
    if kind == DEPENDENCY_SET:
        return Definition(kind, "default", None, None, text, {})
    if kind == ENVIRONMENT:
        errors, checked = environment_errors(text)
        if errors or checked is None:  # the image's own file: a test holds it to the loader
            raise ValueError(f"the shipped environment is refused: {errors}")
        return Definition(kind, "default", None, None, text, checked)
    if kind == FLAKE_SIGNATURES:
        return Definition(kind, "default", None, None, text, {"signatures": []})
    if kind == LAYER_STACK:
        return Definition(kind, "default", None, None, text, layers.to_record(layers.load(text)))
    record = (
        states.to_record(states.load(text))
        if kind == STATE_TABLE
        else _policy_record(policy.load(text))
    )
    return Definition(kind, "default", None, None, text, record)


_COLUMNS = "SELECT doc, recorded_at FROM sortyard.workflow WHERE workspace_id = %s AND id = %s"


def definition_id(kind: str, workspace: str, project: str | None) -> str:
    """The registry id of one scope's definition of `kind` (migration 0020):
    `<kind>/workspace/<workspace>` or `<kind>/project/<project>`."""
    return f"{kind}/project/{project}" if project is not None else f"{kind}/workspace/{workspace}"


def followed(kind: str, follow: str) -> Definition:
    """What a version that follows `follow` resolves to now: the image's default, or (a state
    table only) the image's default with the spec stage or the design workflow."""
    now = default(kind)
    if follow not in TABLE_FOLLOWS:
        return now
    text = TABLE_FOLLOWS[follow](now.text)
    return dataclasses.replace(now, text=text, record=states.to_record(states.load(text)))


def _stored(kind: str, text: str, record: Doc, follow: str | None) -> Doc:
    """What a version's row keeps of its text. A version that follows the default keeps, beside
    `follow`, the default's text and record as they are when it is adopted: a release before
    follow (an older replica in a rollout, or after a rollback) ignores `follow` and reads the
    row as a copy of that default, which it admits under, rather than an empty text it refuses.
    This release resolves such a version to the default as it is now and never reads the copy."""
    if follow is None:
        return {"text": text, "record": record}
    now = followed(kind, follow)
    return {"text": now.text, "record": dict(now.record), "follow": follow}


def _definition(row: Mapping[str, Any]) -> Definition:
    doc = row["doc"]
    project = doc.get("project_id")
    follows = doc.get("follow") is not None
    return Definition(
        doc["kind"],
        "project" if project is not None else "workspace",
        project,
        int(doc["version"]),
        # A version that follows the default holds no text of its own: what its row keeps under
        # text and record is the copy an earlier release reads (see `_adopt`), not this one's.
        "" if follows else doc["text"],
        {} if follows else doc["record"],
        doc["adopted_by"],
        row["recorded_at"],
        doc.get("reason"),
        doc.get("follow"),
        evidence=tuple(doc["evidence"]) if doc.get("evidence") is not None else None,
    )


def _rows(conn: Conn, workspace: str, kind: str, project: str | None, tail: str, *args: Any) -> Any:
    if kind == DEPENDENCY_SET:  # never read: the lane file is the only source (audit S2)
        return []
    with conn.cursor(row_factory=dict_row) as cursor:
        ident = definition_id(kind, workspace, project)
        return cursor.execute(_COLUMNS + tail, (workspace, ident, *args)).fetchall()


def versions(conn: Conn, workspace: str, kind: str, project: str | None = None) -> list[Definition]:
    """Every version adopted in one scope (a project's, or the workspace's for None), newest
    first."""
    return [_definition(r) for r in _rows(conn, workspace, kind, project, " ORDER BY number DESC")]


def version(
    conn: Conn, workspace: str, kind: str, number: int, project: str | None = None
) -> Definition | None:
    rows = _rows(conn, workspace, kind, project, " AND number = %s", number)
    return _definition(rows[0]) if rows else None


def latest(conn: Conn, workspace: str, kind: str, project: str | None = None) -> Definition | None:
    rows = _rows(conn, workspace, kind, project, " ORDER BY number DESC LIMIT 1")
    return _definition(rows[0]) if rows else None


def resolve(conn: Conn, workspace: str, kind: str, project: str | None) -> Definition:
    """The definition of `kind` that applies to `project`: the project's latest version, else
    the workspace's, else the image's. A latest version that follows the default resolves to
    the image's (as it is now), which names that version as `via`. A dependency set is always
    the default: the lane file (S2)."""
    if kind == DEPENDENCY_SET:
        return default(kind)
    found = latest(conn, workspace, kind, project) if project is not None else None
    if found is None:
        found = latest(conn, workspace, kind)
    if found is None:
        return default(kind)
    if found.follow in FOLLOWS:
        return dataclasses.replace(followed(kind, found.follow), via=found)
    return found


def adopt(
    conn: Conn,
    workspace: str,
    kind: str,
    text: str | None,
    *,
    actor: Doc,
    project: str | None = None,
    reason: str | None = None,
    follow: str | None = None,
    evidence: Sequence[str] | None = None,
    reader: str | None = None,
) -> tuple[Definition, bool]:
    """Adopt `text` as the next version of `kind` in a scope, or, with `follow="default"` and
    no text, a version that says the scope follows the image's default. Returns the version and
    whether it was made: the same text (or follow), adopter and reason as the scope's latest
    version make none and return that one, so a repeated request adopts once; any other
    adoption is a version of its own. Refused (and nothing written) when the text breaks a rule.

    `evidence`, when given, names the eval runs that justify the version: each an eval run of
    `workspace` whose verdict is pass or fail, else the adoption is refused (`evidence`). The
    row, the audit entry and the Event name them; the same request again names the same runs.
    `reader`, for a project-confined adopter, is its project: a run whose subject is no item of
    that project is out of its reach (as getEvalRun answers it) and is refused as unknown, so
    the refusal tells it nothing of another project's runs.

    The row, the audit entry and the ledger Event are written together or not at all.
    The caller has checked that `project`, when given, is a project of `workspace`."""
    if kind == DEPENDENCY_SET:
        raise Refused([LANE_FILE_ONLY])
    if follow is not None:
        if kind not in ALL_KINDS:
            raise ValueError(f"kind is one of {list(ALL_KINDS)}")
        if follow not in FOLLOWS or text is not None:
            raise Refused(
                [f"follow is one of {list(FOLLOWS)}, and a version that follows holds no text"]
            )
        if kind not in FOLLOWABLE:
            raise Refused([f"a {kind} does not follow the default: {list(FOLLOWABLE)} do"])
        if follow in TABLE_FOLLOWS and kind != STATE_TABLE:
            raise Refused([f"only a {STATE_TABLE} follows {follow!r}"])
        text, record = "", {}
    else:
        if text is None:
            raise Refused(["a version holds a text or follows the default"])
        errors, checked = check(kind, text)
        if errors:
            raise Refused(errors)
        assert checked is not None
        record = checked
    runs = _evidence_shape(evidence)
    # One transaction for the row, its audit entry and its Event: the caller's, which its
    # rollback undoes, or one of its own on an autocommit connection.
    args = (conn, workspace, kind, text, record, actor, project, reason, follow, runs, reader)
    if not conn.autocommit:
        return _checked_adopt(*args)
    with conn.transaction():
        return _checked_adopt(*args)


def _evidence_shape(evidence: Sequence[str] | None) -> tuple[str, ...] | None:
    """The evidence as the row keeps it, or refused (`evidence`) when it is not a list of
    distinct run ids, from one to EVIDENCE_RUNS of them."""
    if evidence is None:
        return None
    if isinstance(evidence, str) or not isinstance(evidence, Sequence):
        raise Refused(["evidence is a list of eval run ids"], EVIDENCE)
    if not evidence or len(evidence) > EVIDENCE_RUNS:
        raise Refused([f"evidence names from 1 to {EVIDENCE_RUNS} eval runs"], EVIDENCE)
    if not all(isinstance(run, str) and store.is_id(run) for run in evidence):
        raise Refused(["evidence holds eval run ids"], EVIDENCE)
    if len(set(evidence)) != len(evidence):
        raise Refused(["evidence names each eval run once"], EVIDENCE)
    return tuple(evidence)


#: The eval runs of a workspace among some ids, with their verdicts; for a project-confined
#: reader, only those whose subject is an item of its project (the eval runs' project scope,
#: as listEvalRuns and getEvalRun apply it).
_EVIDENCE_RUNS = """
SELECT r.id, r.verdict FROM sortyard.eval_run AS r
WHERE r.workspace_id = %(workspace)s AND r.id = ANY(%(runs)s)
  AND (%(reader)s::text IS NULL OR r.subject_ref IN (
      SELECT i.id FROM sortyard.item AS i
      WHERE i.workspace_id = %(workspace)s AND i.project_id = %(reader)s::text))
"""


def _evidence_errors(
    conn: Conn, workspace: str, runs: tuple[str, ...], reader: str | None = None
) -> list[str]:
    """Every run of `runs` that is not an eval run of `workspace` (within `reader`'s project,
    when it is confined to one) with a verdict of pass or fail: an unknown run, another
    workspace's and one out of the reader's project alike are unknown here."""
    found = dict(
        conn.execute(
            _EVIDENCE_RUNS, {"workspace": workspace, "runs": list(runs), "reader": reader}
        ).fetchall()
    )
    errors = []
    for run in runs:
        if run not in found:
            errors.append(f"evidence: {run!r} is not an eval run this adopter may read")
        elif found[run] not in ("pass", "fail"):
            errors.append(f"evidence: eval run {run!r} has no verdict of pass or fail")
    return errors


def _checked_adopt(
    conn: Conn,
    workspace: str,
    kind: str,
    text: str,
    record: dict[str, Any],
    actor: Doc,
    project: str | None,
    reason: str | None,
    follow: str | None,
    evidence: tuple[str, ...] | None = None,
    reader: str | None = None,
) -> tuple[Definition, bool]:
    """`_adopt`, a table or policy (of any scope of the workspace) under one workspace lock
    taken before it is checked against the definitions it pairs with: two adoptions that pass
    alone but not together (a table and a policy, a workspace's and a project's) cannot both
    be checked against what the other replaces; the second waits, then sees the first."""
    if evidence is not None and (errors := _evidence_errors(conn, workspace, evidence, reader)):
        raise Refused(errors, EVIDENCE)
    if kind in PAIRED:
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))", (f"definitions-paired:{workspace}",)
        )
        if follow is None:
            _someone_to_ask(conn, workspace, kind, record, project)
    return _adopt(conn, workspace, kind, text, record, actor, project, reason, follow, evidence)


def _someone_to_ask(
    conn: Conn, workspace: str, kind: str, record: Mapping[str, Any], project: str | None
) -> None:
    """Refuse (`nobody-to-answer`) a table or policy that, with the scope's resolved other
    definition, leaves a person-owned state with a cause nobody on the ask route can answer;
    a workspace's adoption also with that of each of its projects that inherits `kind`."""
    other = DECISION_POLICY if kind == STATE_TABLE else STATE_TABLE
    scopes: list[str | None] = [project]
    if project is None:
        with conn.cursor(row_factory=dict_row) as cursor:
            rows = cursor.execute(
                "SELECT id FROM sortyard.project WHERE workspace_id = %s ORDER BY id", (workspace,)
            ).fetchall()
        scopes += [r["id"] for r in rows if latest(conn, workspace, kind, r["id"]) is None]
    for scope in scopes:
        paired = resolve(conn, workspace, other, scope)
        if kind == STATE_TABLE:
            found = nobody_to_answer(states.from_record(record), policy_of(paired))
        else:
            found = nobody_to_answer(_as_authored(paired), policy.from_record(record))
        if found is not None:
            where = f"project {scope!r}" if scope is not None else f"workspace {workspace!r}"
            which = "decision policy" if kind == STATE_TABLE else "state table"
            raise Refused([f"{found}, with the {which} {where} resolves"], NOBODY_TO_ANSWER)


def _as_authored(definition: Definition) -> states.StateTable:
    """The table a definition holds in the order its text was written: a stored record is
    JSONB, whose keys are not in the authored order, so the refusal would name another state
    or cause first than the table's own order does."""
    if definition.text:
        errors, record = check(STATE_TABLE, definition.text, READ)
        if not errors and record is not None:
            return states.from_record(record)
    return table_of(definition)


def _adopt(
    conn: Conn,
    workspace: str,
    kind: str,
    text: str,
    record: dict[str, Any],
    actor: Doc,
    project: str | None,
    reason: str | None,
    follow: str | None = None,
    evidence: tuple[str, ...] | None = None,
) -> tuple[Definition, bool]:
    ident = definition_id(kind, workspace, project)
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"definition:{ident}",))
    current = latest(conn, workspace, kind, project)
    if (
        current is not None
        and current.text == text
        and current.follow == follow
        and current.adopted_by == dict(actor)
        and current.reason == reason
        and current.evidence == evidence
    ):
        return current, False  # the same request again: one adoption
    number = (current.version or 0) + 1 if current is not None else 1
    doc: Doc = {
        "id": ident,
        "workspace_id": workspace,
        "version": str(number),
        "source": "db",
        "kind": kind,
        "name": NAME,
        **({"project_id": project} if project is not None else {}),
        **_stored(kind, text, record, follow),
        "adopted_by": dict(actor),
        **({"reason": reason} if reason else {}),
        **({"evidence": list(evidence)} if evidence is not None else {}),
    }
    doc["content_hash"] = store.content_hash(doc)
    with conn.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(
            "INSERT INTO sortyard.workflow (doc) VALUES (%s) RETURNING doc, recorded_at",
            (Jsonb(doc),),
        ).fetchone()
    assert row is not None
    adopted = _definition(row)
    store.record(
        conn,
        workspace,
        dict(actor),
        OBJECT_KIND,
        ident,
        action="create",
        transition="adopt",
        before=None,
        after=(
            after := {
                **adopted.ref(),
                **({"follow": follow} if follow is not None else {}),
                **({"evidence": list(evidence)} if evidence is not None else {}),
            }
        ),
        reason=reason,
        facts=after,
    )
    return adopted, True


def table_of(definition: Definition) -> states.StateTable:
    """The state table a stored or default definition holds, from its checked record."""
    assert definition.kind == STATE_TABLE
    return states.from_record(definition.record)


def policy_of(definition: Definition) -> policy.Policy:
    assert definition.kind == DECISION_POLICY
    return policy.from_record(definition.record)


#: For each item of a workspace whose pin names one stored version of one kind (and, for a
#: project-confined reader, of its project), the verdict of its latest run of one eval version,
#: or NULL when it has none: sy-tuning-promotion-v2's outcomes per pinned version. The pin is
#: the definitions admission wrote on item_spec (migration 0021), the final record of what the
#: item runs under: sortyard.item_pin is kept before the workflow starts, and an admission that
#: finds its workflow already started on the image's default records that on item_spec while
#: the pre-start item_pin row still names the version it never ran under.
_OUTCOMES = """
SELECT latest.verdict, count(*)
FROM sortyard.item AS i
JOIN sortyard.item_spec AS s ON (s.workspace_id, s.item_id) = (i.workspace_id, i.id)
CROSS JOIN LATERAL (SELECT s.definitions -> %(kind)s::text AS ref) AS d
LEFT JOIN LATERAL (
    SELECT r.verdict FROM sortyard.eval_run AS r
    WHERE r.workspace_id = i.workspace_id AND r.subject_ref = i.id
      AND r.doc -> 'eval' ->> 'id' = %(eval_id)s
      AND r.doc -> 'eval' ->> 'version' = %(eval_version)s
    ORDER BY r.recorded_at DESC, r.doc ->> 'ran_at' DESC, r.id DESC
    LIMIT 1
) AS latest ON true
WHERE i.workspace_id = %(workspace)s
  AND d.ref ->> 'scope' = %(scope)s
  AND (d.ref ->> 'project_id') IS NOT DISTINCT FROM %(project)s::text
  AND d.ref ->> 'version' = %(version)s
  AND (%(items)s::text IS NULL OR i.project_id = %(items)s::text)
GROUP BY latest.verdict
"""


def outcomes(
    conn: Conn,
    workspace: str,
    adopted: Definition,
    eval_id: str,
    eval_version: str,
    items_project: str | None = None,
) -> dict[str, int]:
    """For one stored version, the items pinned to it counted by the verdict of their latest
    run of eval `eval_id` at `eval_version` (pass, fail, absent), and those with no such run
    (unrun). `items_project` confines the items to one project's: of a workspace version a
    project inherits, that project's items only, to read beside its own candidate. The
    registry serves the counts; it never compares them or adopts by them."""
    assert adopted.version is not None
    counts = {"pass": 0, "fail": 0, "absent": 0, "unrun": 0}
    rows = conn.execute(
        _OUTCOMES,
        {
            "workspace": workspace,
            "kind": adopted.kind,
            "scope": adopted.scope,
            "project": adopted.project_id,
            "version": str(adopted.version),
            "eval_id": eval_id,
            "eval_version": eval_version,
            "items": items_project,
        },
    ).fetchall()
    for verdict, count in rows:
        counts["unrun" if verdict is None else str(verdict)] += int(count)
    return counts
