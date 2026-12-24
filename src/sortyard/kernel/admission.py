"""Admission: the one way an item enters the kernel (HARNESS-V3 section 3.5, step 4).

A machine check before anything is created: the id can be part of a branch name, the project
(and the milestone, if one is named) exists, the spec names at least one acceptance test file
(I123), the lane is known, names the item's project and base branch if it names any
(`projects`, `bases`), and declares the item's repository and every need, every blocked_by link
resolves to an item of the same tenant, and the risk tier is one the state table has limits
for. A spec naming no runner is admitted on its lane's default runner, written into the spec,
with a no-runner warning (`with_runner`, sy-runner-defaults-from-lane). The rest are warnings,
never refusals
(`warnings`, sy-admission-checks-warn, owner I148): no outcome, an acceptance test without a
name, an acceptance test's `user-flow` that is not `true`, a `feasibility` reference (`op:` or
`field:`) that names no operation of the API or property of a packaged schema, and, for a spec
carrying `runner: "platform"`, no named case (a `cases` entry beginning `CASE`), no `OUT OF
SCOPE` entry, or a case containing a term an out-of-scope entry quotes in backticks
(case-contradicts-scope). They are shown on the backlog entry and in the item's build brief. A
platform spec that holds a doctrine rule or touches credentials, evidence, the chart or RBAC is
refused (needs-local-agent), unless the state table designs risky items first (`designs_risky`,
SY-DEC-046).
`check` gives every reason an item fails, not the first. `admit` writes the item, its links and
its spec in the caller's transaction, or nothing: a refused item leaves no row. Admitting an id
again with the same content changes nothing; with other content it is refused, since a spec is
written once; so is an id that was withdrawn. An item admitted with `replaces` (an item that
ended without merging, whose work it takes up) is what the items blocked by that one wait on
from then on: their links move to it, in the same transaction, unless that would make it wait on
itself (SY-V3-ESCALATION-FREES-SLOT).

Starting the item's workflow is the caller's next step (`sortyard.kernel.item.start_item`),
inside the same transaction, so an item is never stored without one being started.
"""

from __future__ import annotations

import ast
import dataclasses
import functools
import json
import re
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from importlib import resources
from typing import Any

from psycopg.types.json import Jsonb

from sortyard import providers
from sortyard.kernel import capabilities, states
from sortyard.kernel import scope as scopes
from sortyard.kernel.capabilities import REPOSITORY, CapabilityError, Lane, Need
from sortyard.kernel.states import StateTable, merged_states, plans, shipped
from sortyard.kernel.store import (
    Conn,
    inputs_ready,
    latest_input,
    merged_of,
    pins_ready,
    scope_of,
    scope_ready,
)


@dataclass(frozen=True)
class Admission:
    """An item as asked for. `needs` are references into the lane's capability file."""

    tenant: str
    item: str
    project: str
    title: str
    lane: str
    repository: str
    spec: Mapping[str, Any]
    base: str = "main"
    needs: tuple[str, ...] = ()
    blocked_by: tuple[str, ...] = ()
    risk_tier: str = "medium"
    milestone: str | None = None
    #: The milestone is a backlog entry's label (sy-backlog-milestones), not a record of the
    #: milestone table: it is not looked up there.
    milestone_label: bool = False
    replaces: str | None = None
    #: The repositories (and optionally paths) it may change (plan item X1); None: its own
    #: repository. Every repository named must be one of the lane's.
    scope: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class Pinned:
    """The definitions an item runs under, written with its spec (migration 0021): which ones
    (`definitions`, by kind: scope, project and version), the merged states of its table, and
    the rules of an adopted decision policy (None: the deployment's own)."""

    definitions: Mapping[str, Any]
    merged_states: tuple[str, ...]
    decision_policy: Mapping[str, Any] | None = None


class Refused(ValueError):
    """The item fails admission. `reasons` gives every failure as `rule: what`."""

    def __init__(self, reasons: list[str]) -> None:
        super().__init__("; ".join(reasons))
        self.reasons = reasons


class Different(Refused):
    """The id is already admitted, with other content. A spec is written once."""


# Whether an item ended without merging, and whether the given links already wait on it.
# An item's merged states are its own pinned table's (item_spec.merged_states, migration 0021),
# else, for an item admitted before items pinned them, the image table's (the parameter).
def _replaced(merged: str) -> str:
    return (
        f"SELECT i.state_kind = 'terminal' AND NOT i.state = ANY({merged}), EXISTS (WITH"
        " RECURSIVE up (id) AS (SELECT unnest(%s::text[]) UNION SELECT l.blocked_by FROM"
        "  sortyard.item_link AS l JOIN up ON l.item_id = up.id"
        "  WHERE l.workspace_id = i.workspace_id) SELECT 1 FROM up WHERE up.id = i.id)"
        " FROM sortyard.item AS i LEFT JOIN sortyard.item_spec AS s"
        "   ON (s.workspace_id, s.item_id) = (i.workspace_id, i.id)"
        " WHERE (i.workspace_id, i.id) = (%s, %s)"
    )


def entry_item(workspace: str, entry: str) -> str:
    """The SQL for the id of the item the backlog entry `entry` (an SQL expression) was admitted
    as, in workspace `workspace` (one too), else `entry` itself: the item id its latest `admit`
    ledger Event records (sy-feeder-admit-ended-id-under-new-id). An entry admitted under a
    fresh id (`fresh_id`) keeps its own, so a `blocked_by` naming it waits on that item."""
    return (
        "COALESCE((SELECT ev.doc -> 'facts' ->> 'item_id' FROM sortyard.event AS ev"
        f" WHERE ev.object_kind = 'backlog_entry' AND ev.object_id = {entry}"
        f" AND ev.transition = 'admit' AND ev.workspace_id = {workspace}"
        f" ORDER BY ev.seq DESC LIMIT 1), {entry})"
    )


#: The longest id (sortyard.api.store.ID_PATTERN).
_ID_MAX = 200


#: The ledger transition that reserves the fresh id a backlog entry is admitted as (`fresh_id`).
RESERVE = "reserve"

#: Is an id taken: by an item, a backlog entry, the pin an unfinished admission of it left
#: (whose workflow may have started), or another entry's reservation (`fresh_id`).
_TAKEN = (
    "SELECT EXISTS (SELECT 1 FROM sortyard.item WHERE workspace_id = %(ws)s AND id = %(id)s)"
    " OR EXISTS (SELECT 1 FROM sortyard.backlog_entry WHERE workspace_id = %(ws)s AND id = %(id)s)"
    " OR EXISTS (SELECT 1 FROM sortyard.item_pin WHERE workspace_id = %(ws)s AND item_id = %(id)s)"
    " OR EXISTS (SELECT 1 FROM sortyard.event AS ev WHERE ev.workspace_id = %(ws)s"
    "            AND ev.object_kind = 'backlog_entry' AND ev.object_id <> %(entry)s"
    "            AND ev.transition IN ('admit', 'reserve')"
    "            AND ev.doc -> 'facts' ->> 'item_id' = %(id)s)"
)

#: The id this entry reserved last (a retry of an admission whose answer was lost).
_RESERVED = (
    "SELECT ev.doc -> 'facts' ->> 'item_id' FROM sortyard.event AS ev"
    " WHERE ev.workspace_id = %s AND ev.object_kind = 'backlog_entry' AND ev.object_id = %s"
    " AND ev.transition = 'reserve' ORDER BY ev.seq DESC LIMIT 1"
)


def _claimed(conn: Conn, tenant: str, candidate: str) -> bool:
    """Take, without waiting, the locks an admission of `candidate` holds (admitItem's id claim
    and admission's own): False when another admission holds either now."""
    row = conn.execute(
        "SELECT pg_try_advisory_xact_lock(hashtext(%s))"
        " AND pg_try_advisory_xact_lock(hashtext(%s))",
        (f"id:{tenant}:{candidate}", f"admit:{tenant}:{candidate}"),
    ).fetchone()
    return bool(row and row[0])


def fresh_id(conn: Conn, tenant: str, entry: str, reserve: Callable[[str], None]) -> str:
    """The id a backlog entry named `entry` is admitted as: `entry` itself, unless an item of
    that id ended without merging (which admission refuses: ended-item); then a fresh one. The
    entry keeps its own id (sy-feeder-admit-ended-id-under-new-id).

    The fresh id is the one this entry reserved before, when nothing else has taken it since (a
    retry of an admission whose start timed out finds its own pin and workflow): one another
    admission holds now is waited for, never skipped, since the engine may run this entry's
    start under it (sy-admission-first-start-recovery); else the first
    `<entry>-vN`, N from 2, that is not taken (`_TAKEN`) and that no other admission holds. It is
    claimed under admission's locks for the rest of the transaction, checked again under them,
    and `reserve`d (committed) before the item's workflow can start."""
    merged = merged_of("s", pins_ready(conn))
    ended = conn.execute(
        f"SELECT i.state_kind = 'terminal' AND NOT i.state = ANY({merged})"
        " FROM sortyard.item AS i LEFT JOIN sortyard.item_spec AS s"
        "   ON (s.workspace_id, s.item_id) = (i.workspace_id, i.id)"
        " WHERE (i.workspace_id, i.id) = (%s, %s)",
        (merged_states(), tenant, entry),
    ).fetchone()
    if ended is None or not ended[0]:
        return entry

    def taken(candidate: str) -> bool:
        row = conn.execute(_TAKEN, {"ws": tenant, "id": candidate, "entry": entry}).fetchone()
        return bool(row and row[0])

    own = conn.execute(_RESERVED, (tenant, entry)).fetchone()
    if own is not None and own[0] is not None:
        mine = str(own[0])
        # Its pin (and workflow) are this entry's own: only an item or entry of the id, or
        # another entry's reservation, is someone else's. The id is claimed first, waiting for
        # an admission that holds it now (admitItem's lock order: id, then admit), and only
        # then looked at: one busy for a moment is still this entry's.
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s)), pg_advisory_xact_lock(hashtext(%s))",
            (f"id:{tenant}:{mine}", f"admit:{tenant}:{mine}"),
        )
        others = conn.execute(
            "SELECT EXISTS (SELECT 1 FROM sortyard.item WHERE workspace_id = %(ws)s"
            "               AND id = %(id)s)"
            " OR EXISTS (SELECT 1 FROM sortyard.backlog_entry WHERE workspace_id = %(ws)s"
            "            AND id = %(id)s)"
            " OR EXISTS (SELECT 1 FROM sortyard.event AS ev WHERE ev.workspace_id = %(ws)s"
            "            AND ev.object_kind = 'backlog_entry' AND ev.object_id <> %(entry)s"
            "            AND ev.transition IN ('admit', 'reserve')"
            "            AND ev.doc -> 'facts' ->> 'item_id' = %(id)s)",
            {"ws": tenant, "id": mine, "entry": entry},
        ).fetchone()
        if not (others and others[0]):
            return mine
    n = 2
    while True:
        suffix = f"-v{n}"
        candidate = entry[: _ID_MAX - len(suffix)] + suffix
        n += 1
        if taken(candidate) or not _claimed(conn, tenant, candidate) or taken(candidate):
            continue
        reserve(candidate)
        return candidate


_REF_BAD = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]|\.\.|@\{|//")


def ref_safe(item: str) -> bool:
    """Whether `sortyard/<item>` is a branch name git accepts (git-check-ref-format), and one
    no command takes for an option."""
    parts = item.split("/")
    return not (
        _REF_BAD.search(item)
        or item.startswith("-")
        or item.endswith(".")
        or any(not p or p.startswith(".") or p.endswith(".lock") for p in parts)
    )


def _named(test: Any) -> bool:
    return isinstance(test, Mapping) and all(
        isinstance(test.get(key), str) and test[key].strip() for key in ("test", "name")
    )


def spec_reasons(spec: Mapping[str, Any]) -> list[str]:
    """Every reason a spec is not one an item runs on: an outcome and a named acceptance test
    (admission, and an amended spec)."""
    reasons: list[str] = []
    outcome, acceptance = spec.get("outcome"), spec.get("acceptance")
    if not isinstance(outcome, str) or not outcome.strip():
        reasons.append("no-outcome: the spec states no outcome")
    if not isinstance(acceptance, list) or not acceptance or not all(map(_named, acceptance)):
        reasons.append(
            "no-acceptance-test: the spec names no acceptance test (each is {test, name})"
        )
    return reasons


def _test_path(test: Any) -> bool:
    return isinstance(test, Mapping) and isinstance(test.get("test"), str) and test["test"].strip()


def admission_spec_reasons(spec: Mapping[str, Any]) -> list[str]:
    """What admission refuses of a spec itself (sy-admission-checks-warn, I148): no runner, or
    an acceptance list naming no test file (I123). Everything else of the spec only warns
    (`warnings`): an entry's missing display name or outcome among them."""
    reasons: list[str] = []
    runner = spec.get("runner")
    if not isinstance(runner, str) or not runner.strip():
        reasons.append("no-runner: the spec names no runner")
    acceptance = spec.get("acceptance")
    if not isinstance(acceptance, list) or not any(map(_test_path, acceptance)):
        reasons.append(
            "no-acceptance-test: the spec's acceptance names no test file (each is {test, name})"
        )
    return reasons


def names_runner(spec: Mapping[str, Any]) -> bool:
    runner = spec.get("runner")
    return isinstance(runner, str) and bool(runner.strip())


def lane_default(lane: Lane | None) -> str:
    """The runner a spec that names none is admitted on: the first of the lane capability
    file's `runners`, or platform when the lane lists none (lead decision 2026-12-21)."""
    runners = lane.runners if lane is not None else ()
    return runners[0] if runners else PLATFORM_RUNNER


def with_runner(spec: Any, lane: Lane | None) -> Any:
    """`spec` as admitted on `lane` (sy-runner-defaults-from-lane, I148, I156): one that names
    no runner takes the lane's default (`lane_default`), written into the spec as its `runner`
    and nothing else, so later stages read one value. That it was defaulted is never a field of
    the spec: it is an admission warning (`runner_warnings`). A spec naming a runner, one for a
    lane not known here (refused unknown-lane), and anything that is not a mapping are kept as
    given, every caller-owned field included. Applying it again changes nothing."""
    if not isinstance(spec, Mapping) or names_runner(spec) or lane is None:
        return dict(spec) if isinstance(spec, Mapping) else spec
    return {**spec, "runner": lane_default(lane)}


def names_runner_sql(spec: str) -> str:
    """`names_runner` as SQL over the jsonb column `spec` (the feeder's candidates)."""
    return (
        f"COALESCE(jsonb_typeof({spec} -> 'runner') = 'string'"
        f" AND ({spec} ->> 'runner') ~ '[^[:space:]]', false)"
    )


def entry_runner(spec: Mapping[str, Any], lane: Lane | None) -> str | None:
    """The runner a backlog entry's spec is admitted on: the one it names, else its lane's
    default (`with_runner`); None when it names none and no lane known here takes it."""
    if names_runner(spec):
        return str(spec["runner"])
    return lane_default(lane) if lane is not None else None


def runner_warnings(asked: Any, admitted: Any) -> list[str]:
    """The admission warning of a spec `asked` naming no runner that was admitted as `admitted`
    on its lane's default (`with_runner`); none for one that named its own."""
    if (
        isinstance(asked, Mapping)
        and not names_runner(asked)
        and isinstance(admitted, Mapping)
        and names_runner(admitted)
    ):
        return [f"no-runner: took the lane default {admitted['runner']}"]
    return []


def format_warnings(spec: Mapping[str, Any]) -> list[str]:
    """What `spec_reasons` asks of a spec beyond `admission_spec_reasons`: an outcome and a
    name on every acceptance test. A warning at admission, never a refusal."""
    found: list[str] = []
    outcome, acceptance = spec.get("outcome"), spec.get("acceptance")
    if not isinstance(outcome, str) or not outcome.strip():
        found.append("no-outcome: the spec states no outcome")
    if (
        isinstance(acceptance, list)
        and any(map(_test_path, acceptance))
        and not all(map(_named, acceptance))
    ):
        found.append("unnamed-acceptance: an acceptance test is not {test, name}")
    return found


#: The kinds admission only warns of (`warnings`): a refusal recorded before
#: sy-admission-checks-warn for these alone no longer stands (the feeder and the backlog's
#: admittable reasons, `handlers.standing_refusal`).
WARNING_KINDS = (
    "no-runner",  # a spec naming none takes its lane's default (sy-runner-defaults-from-lane)
    "no-outcome",
    "unnamed-acceptance",
    "malformed-acceptance",
    "bad-feasibility",
    "infeasible-ref",
    "no-named-cases",
    "no-out-of-scope",
    "case-contradicts-scope",
)


def acceptance_warnings(spec: Mapping[str, Any]) -> list[str]:
    """A spec's acceptance format problem: an acceptance test's `user-flow` that is not `true`
    (only `true` names a check as the user-flow acceptance test, lead decision 2026-12-08). A
    warning at admission (sy-admission-checks-warn), never a refusal."""
    acceptance = spec.get("acceptance")
    if isinstance(acceptance, list) and any(
        isinstance(test, Mapping) and "user-flow" in test and test["user-flow"] is not True
        for test in acceptance
    ):
        return ["malformed-acceptance: an acceptance test's user-flow is true or left out"]
    return []


def warnings(spec: Any, known: Known | None = None) -> list[str]:
    """Every warning admission records for a spec (sy-admission-checks-warn, I148): its
    acceptance format (`acceptance_warnings`), its `feasibility` references
    (`feasibility_reasons`) and, for a platform spec, its named cases, out-of-scope entry and
    their consistency (`consistency_reasons`). Admission refuses none of these: they are kept
    on the backlog entry and shown in the item's build brief. Not a mapping: none."""
    if not isinstance(spec, Mapping):
        return []
    if states.command(spec):  # nothing is built from it: no cases and no test to name
        return []
    ask = spec.get("runner") == ASK_RUNNER  # an ask: the spec stage writes its outcome and tests
    return [
        *([] if ask else format_warnings(spec)),
        *acceptance_warnings(spec),
        *feasibility_reasons(spec, known),
        *consistency_reasons(spec),
    ]


#: The most warnings shown in a build brief or kept on an admit Event, and the most characters
#: of each: advisory text never grows the brief past its size budget (a ConfigMap's 1 MiB).
WARNINGS_SHOWN = 20
WARNING_CHARS = 300


def shown_warnings(spec: Any, known: Known | None = None, admitted: Any = None) -> list[str]:
    """`warnings`, bounded: at most `WARNINGS_SHOWN` of them, each cut to `WARNING_CHARS`, and
    one line counting the rest. At most about 6 kB, whatever the spec's size. `admitted`, when
    given, is `spec` as admitted (`with_runner`): its no-runner warning comes first."""
    shown, count = cut_warnings(spec, known, admitted)
    rest = count - len(shown)
    return [*shown, f"and {rest} more warnings, not shown"] if rest > 0 else shown


def cut_warnings(
    spec: Any, known: Known | None = None, admitted: Any = None
) -> tuple[list[str], int]:
    """The first `WARNINGS_SHOWN` of `warnings` (after `runner_warnings` when `admitted` is
    given), each cut to `WARNING_CHARS`, and how many there are in all."""
    took = spec if admitted is None else admitted
    found = [*runner_warnings(spec, admitted), *warnings(took, known)]
    cut = (w if len(w) <= WARNING_CHARS else w[: WARNING_CHARS - 1] + "…" for w in found)
    return list(cut)[:WARNINGS_SHOWN], len(found)


#: The kinds of a spec's `feasibility` reference: an operation id of the API, a property of a
#: packaged schema, or something the item adds itself (never checked).
FEASIBILITY_KINDS = ("op", "field", "adds")


@dataclass(frozen=True)
class Known:
    """What a `feasibility` reference may name: the API's operation ids and every
    `<SchemaName>.<property>` of a schema bundle. `shipped_known()` is the package's own."""

    operations: frozenset[str] = frozenset()
    fields: frozenset[str] = frozenset()


def _operation_ids(source: str) -> frozenset[str]:
    """The operation ids sortyard/api/permissions.py declares: the first argument of each of
    its `Operation(...)` and `_op(...)` calls. Read as data, since the kernel imports no code
    of sortyard.api (SY-DEC-010); tests/test_admission.py holds it equal to OPERATIONS."""
    return frozenset(
        node.args[0].value
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"Operation", "_op"}
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
    )


def _schema_fields(docs: Mapping[str, Any]) -> frozenset[str]:
    """Every `<SchemaName>.<property>` of a bundle of schemas by URI (models/schemas.json). A
    schema is named by its title (`Task`) and by its file's stem (`task`); a definition under
    `$defs` by its key. A schema's properties include those its `allOf` takes in, inline or by
    `$ref` into the bundle."""

    def target(uri: str, ref: str) -> tuple[str, Any]:
        doc_part, _, pointer = ref.partition("#")
        base = uri.rsplit("/", 1)[0] + "/" + doc_part if doc_part else uri
        node: Any = docs.get(base)
        for step in (s for s in pointer.split("/") if s):
            node = node.get(step) if isinstance(node, Mapping) else None
        return base, node

    def properties(uri: str, node: Any, seen: frozenset[int] = frozenset()) -> set[str]:
        if not isinstance(node, Mapping) or id(node) in seen:
            return set()
        seen = seen | {id(node)}
        own = node.get("properties")
        found = set(own) if isinstance(own, Mapping) else set()
        if isinstance(node.get("$ref"), str):
            found |= properties(*target(uri, node["$ref"]), seen)
        for part in node.get("allOf") or ():
            found |= properties(uri, part, seen)
        return found

    named: set[str] = set()
    for uri, doc in docs.items():
        if not isinstance(doc, Mapping):
            continue
        stem = uri.rsplit("/", 1)[-1].removesuffix(".schema.json")
        own = properties(uri, doc)
        for name in {stem, doc.get("title")} - {None}:
            named |= {f"{name}.{prop}" for prop in own}
        for key, node in (doc.get("$defs") or {}).items():
            named |= {f"{key}.{prop}" for prop in properties(uri, node)}
    return frozenset(named)


@functools.cache
def shipped_known() -> Known:
    """The catalogs this package ships: the operations of sortyard/api/permissions.py
    (permissions.OPERATIONS) and the properties of the packaged models/schemas.json. Every
    entry point resolves against these unless its caller gives others."""
    package = resources.files("sortyard")
    return Known(
        _operation_ids(package.joinpath("api", "permissions.py").read_text()),
        _schema_fields(json.loads(package.joinpath("models", "schemas.json").read_text())),
    )


def _reference(entry: Any) -> tuple[str, str, str] | None:
    """An entry's (kind, ref, as submitted): a string `<kind>:<ref>` or a mapping {kind, ref}.
    Nothing is trimmed: the kind must be one known exactly and the ref is matched exactly as
    declared. None when it is neither, its kind is not one known, or its ref is empty."""
    if isinstance(entry, str):
        kind, colon, ref = entry.partition(":")
        if not colon:
            return None
        submitted = entry
    elif isinstance(entry, Mapping) and set(entry) == {"kind", "ref"}:
        kind, ref = entry["kind"], entry["ref"]
        if not isinstance(kind, str) or not isinstance(ref, str):
            return None
        submitted = f"{kind}:{ref}"
    else:
        return None
    return (kind, ref, submitted) if kind in FEASIBILITY_KINDS and ref else None


def feasibility_reasons(spec: Mapping[str, Any], known: Known | None = None) -> list[str]:
    """Every reason a spec's `feasibility` list does not hold: an `op:` reference that is no
    operation in permissions.OPERATIONS, a `field:` reference that is no property in the
    packaged models/schemas.json, or a value that is not a list of references. A spec with no
    `feasibility` key gives none; an `adds:` reference is never checked. `known` defaults to
    the shipped catalogs (`shipped_known`)."""
    if "feasibility" not in spec:
        return []
    listed = spec["feasibility"]
    if not isinstance(listed, list):
        return [
            "bad-feasibility: the spec's feasibility is not a list of references"
            f" ({', '.join(k + ':<ref>' for k in FEASIBILITY_KINDS)})"
        ]
    known = shipped_known() if known is None else known
    reasons: list[str] = []
    for place, entry in enumerate(listed):
        found = _reference(entry)
        if found is None:
            reasons.append(
                f"bad-feasibility: entry {place} ({entry!r}) is not a reference of kind"
                f" {', '.join(k + ':<ref>' for k in FEASIBILITY_KINDS)}"
            )
            continue
        kind, ref, submitted = found
        if (kind == "op" and ref not in known.operations) or (
            kind == "field" and ref not in known.fields
        ):
            reasons.append(
                f"infeasible-ref: {submitted} is not an operation in permissions.OPERATIONS"
                " or a field in models/schemas.json"
            )
    return reasons


#: The runner whose specs must name their cases and their out-of-scope boundary.
PLATFORM_RUNNER = "platform"
#: The runner of an ask: an outcome a person wants, not yet a spec of record. Only a table with a
#: spec stage (a state its spec writer owns) admits one, and the stage writes its spec of record
#: before any build (docs/decisions/spec-stage.md, SY-DEC-045).
ASK_RUNNER = "ask"
#: The runners the feeder admits (an ask only on a lane that takes asks: `sortyard.services
#: .feeder.fed_runners`); any other is admitted by a person.
FED_RUNNERS = (PLATFORM_RUNNER, ASK_RUNNER)
#: The owner of the spec stage's state (`specifying` in a table that has one).
SPEC_OWNER = "spec-writer"


def takes_asks(table: StateTable | None) -> bool:
    """Whether items under `table` go through a spec stage first: every way out of each queue
    state (the scheduler's grant) leads to a state the spec writer owns, so no item's first work
    is a build. Only then is an ask admitted without a spec of record."""
    if table is None:
        return False
    queued = [state for state in table.states.values() if state.queue]
    return bool(queued) and all(
        target in table.states and table.states[target].owner == SPEC_OWNER
        for state in queued
        for target in state.next.values()
    )


#: The owners of the design workflow's two states (SY-DEC-046, docs/decisions/design-workflow.md):
#: `designing` writes the item's design, `design-review` holds it to one rule in one place.
DESIGNER_OWNER, DESIGN_REVIEWER_OWNER = "designer", "design-reviewer"

#: A doctrine rule token, R1 through R10 (RUNNER-DOCTRINE), as a spec names it: a complete
#: token, so neither "R2D2", "R10beta", "R4\u03b2", "XR2" nor "R11" names a rule. The bounds are
#: Unicode word characters (any script's letters and digits, `_`); `_rules_in` also refuses a
#: combining mark on either side, which `\w` does not match.
_DOCTRINE_RULE = re.compile(r"(?<!\w)R(?:10|[1-9])(?!\w)")


def _identifier_char(char: str) -> bool:
    """Whether `char` continues an identifier: a letter, digit or combining mark of any script,
    or `_`."""
    return char == "_" or unicodedata.category(char)[0] in "LMN"


def _rules_in(text: str) -> list[str]:
    """Every doctrine rule `text` names as a complete token, in order (repeats kept)."""
    return [
        match.group()
        for match in _DOCTRINE_RULE.finditer(text)
        if not (match.start() and _identifier_char(text[match.start() - 1]))
        and not (match.end() < len(text) and _identifier_char(text[match.end()]))
    ]


#: A `Holds:` line and the rule list it begins with ("Holds: R2, R4 - why"), wherever it starts a
#: line of any text in the spec (the doctrine puts it next to the cases), with any Markdown list,
#: quote, heading or emphasis marks around the word ("- **Holds:** R2"), and code marks around a
#: rule ("Holds: `R1`, `R4`"). The list ends at the
#: first word that is not a rule, so "Holds: none - no R1-R10 rule held" declares none.
_HOLDS_LINE = re.compile(
    r"^[ \t>#*_\-+]*Holds[ \t*_]*:[ \t*_`]*(R\w*`?(?:[ \t]*(?:,|&|\band\b)?[ \t]*`?R\w*`?)*)",
    re.MULTILINE | re.IGNORECASE,
)


def _strings(value: Any) -> list[str]:
    """Every string in a spec value, however nested: mapping keys and values, list entries."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        return [s for k, v in value.items() for s in _strings(k) + _strings(v)]
    if isinstance(value, list | tuple):
        return [s for v in value for s in _strings(v)]
    return []


def held_rules(holds: Any) -> list[str]:
    """The doctrine rules (R1-R10) `holds` names, in order, once each, in any shape: a string
    ("R2", "R2, R4", a `Holds: R2, R4` line), a list, a mapping or any nesting of them."""
    found: list[str] = []
    for value in _strings(holds):
        for rule in _rules_in(value):
            if rule not in found:
                found.append(rule)
    return found


#: A red-main fix entry's evidence (`sortyard.services.red_main`): data read from GitHub.
INCIDENT_KEY = "incident"


def declared_holds(spec: Mapping[str, Any]) -> list[str]:
    """The one rule of what is risky (SY-DEC-046): every doctrine rule a spec declares it holds,
    those its `holds` field names and those a `Holds:` line names wherever it starts a line of
    any other text of the spec (RUNNER-DOCTRINE: credential, evidence, chart and RBAC work lists
    "Holds: R1, R4" next to its cases). Prose that is not such a line is not read, so mentioning
    R2 is not holding it, and "Holds: none" holds none. A design the workflow wrote (`design`)
    is not the item's declaration and is not read, nor is a red-main entry's `incident` (what
    GitHub showed of a failing run: repository-written commit subjects and test names, data,
    never a declaration; sy-red-main-watch-sortyard)."""
    found = held_rules(spec.get("holds"))
    unread = ("holds", DESIGN_KEY, DELIVERABLE_KEY, INCIDENT_KEY)
    for text in _strings({k: v for k, v in spec.items() if k not in unread}):
        for line in _HOLDS_LINE.findall(text):
            found += [rule for rule in held_rules(line) if rule not in found]
    return found


#: The doctrine holds that route an item into the design workflow (sy-design-routing-narrow,
#: I148: a rule stays only if its payoff beats the delivery risk it creates): credentials (R1,
#: R2, R3) and the sandbox (R10). An item holding only other rules builds directly, with the
#: rules in its brief.
DESIGN_HOLDS = ("R1", "R2", "R3", "R10")


def design_holds(spec: Mapping[str, Any]) -> list[str]:
    """The holds of `spec` (`declared_holds`) that send it to its design first (`DESIGN_HOLDS`);
    empty: the item builds directly."""
    return [rule for rule in declared_holds(spec) if rule in DESIGN_HOLDS]


def designs_risky(table: StateTable | None) -> bool:
    """Whether items under `table` go through the design workflow first (SY-DEC-046): every way
    out of each queue state (the scheduler's grant) leads to a state the designer owns, so a
    risky item's first work is its design, never a build. A table without it builds as before."""
    if table is None:
        return False
    queued = [state for state in table.states.values() if state.queue]

    def designer(target: str) -> bool:
        # The non-code workflow's drafting sends an unmarked item on by `change` (sy-noncode-route):
        # the designer it leads to is the grant's, as if the grant led there itself.
        state = table.states.get(target)
        if state is not None and state.owner == states.AUTHOR_OWNER:
            state = table.states.get(state.next.get(states.CHANGE, ""))
        return state is not None and state.owner == DESIGNER_OWNER

    return bool(queued) and all(designer(t) for state in queued for t in state.next.values())


def noncode_reasons(spec: Mapping[str, Any], table: StateTable | None) -> list[str]:
    """Every reason a spec marked non-code (`"workflow": "noncode"`) is not admitted under `table`
    (sy-noncode-route): it declares a doctrine hold (`declared_holds`, the one rule of what is
    risky: held work goes through the change or design workflow, never drafting), or the table
    has no non-code route (`states.noncode_route`). An unmarked spec gives none."""
    if not states.noncode(spec):
        return []
    reasons = [
        f"noncode-holds: the spec holds doctrine rule {rule}; a non-code item holds none (held"
        " work goes through the change or design workflow)"
        for rule in declared_holds(spec)
    ]
    if states.noncode_route(table, adopting=True) is None:  # pinned now: the retry route too
        reasons.append(
            "no-noncode-stage: a non-code item (workflow noncode) is admitted only under a state"
            " table with the non-code workflow (follow noncode-stage)"
        )
    return reasons


#: What a command spec's `command` object may hold (sy-command-runs), the most bytes of its argv
#: (it reaches the container in one variable, which the system bounds), and its default folder.
COMMAND_KEYS = frozenset({"argv", "ref", "limit", "secrets", "results", "keep"})
ARGV_BYTES, RESULTS_FOLDER = 64 * 1024, "out"
#: The variables the agents' own model credentials are declared under (R1): never a command's.
MODEL_NAMES = frozenset({"MODEL_API_KEY", *providers.MODEL_CREDENTIAL_ENV})


def command_ref(spec: Mapping[str, Any], base: str) -> str:
    """The ref a command spec runs at: the one it names, else the item's base."""
    return str(spec[states.COMMAND].get("ref") or base)


def record_command_commit(conn: Conn, asked: Admission, commit: str) -> None:
    """Record, in the admission's own transaction, the commit a new command item's ref named
    (`command.commit` of its next input version): what its Job runs, wherever the ref moves."""
    asks = {**asked.spec[states.COMMAND], "commit": commit}
    why = "the commit the command's ref named at admission"
    by = {"stage": "admission"}
    if designed(conn, asked.tenant, asked.item, asks, asked.spec, by, why, states.COMMAND) is None:
        raise Refused(["no-input-versions: the database cannot record the command's commit (0022)"])


def results_folder(command: Mapping[str, Any]) -> str:
    """The one folder of the checkout a command leaves its results in."""
    return str(command.get("results", RESULTS_FOLDER)).rstrip("/")


def _folder(value: Any) -> bool:
    """Whether `value` names a folder below the checkout's root, and none git or GitHub reads."""
    if not isinstance(value, str) or len(value) > 200 or not value.isprintable():
        return False
    parts = value.rstrip("/").split("/")
    return all(
        part.strip() == part and part not in ("", ".", "..") and "\\" not in part for part in parts
    ) and parts[0].lower() not in (".git", ".github")


def _text(value: Any) -> bool:
    """A string an environment variable and jsonb both carry: no NUL, no lone surrogate."""
    return (
        isinstance(value, str)
        and "\x00" not in value
        and not any(0xD800 <= ord(char) <= 0xDFFF for char in value)
    )


def command_reasons(
    spec: Mapping[str, Any], table: StateTable | None, lane: Lane | None, keeps: bool = False
) -> list[str]:
    """Every reason a spec marked as a command (`"workflow": "command"`, sy-command-runs) is not
    admitted on `lane` under `table`. An unmarked spec gives none. `keeps`: whether this install
    names a storage class for the volume of a command that asks for `keep`."""
    if not states.command(spec):
        return []
    reasons: list[str] = []
    if table is None or states.command_route_errors(table):
        reasons.append(
            "no-command-stage: a command item (workflow command) is admitted only under a state"
            " table with the command workflow (follow command-stage)"
        )
    if spec.get("runner") == ASK_RUNNER:
        reasons.append(
            "bad-command: a command is no ask: its spec is whole, and nothing writes it"
            " (name another runner than ask)"
        )
    asked = spec.get(states.COMMAND)
    if not isinstance(asked, Mapping):
        return [*reasons, "bad-command: the spec has no `command` object saying what to run"]
    if unknown := sorted(set(asked) - COMMAND_KEYS):
        reasons.append(f"bad-command: unknown keys {unknown} (known: {sorted(COMMAND_KEYS)})")
    argv = asked.get("argv")
    if not isinstance(argv, list) or not argv or not all(map(_text, argv)) or not argv[0].strip():
        reasons.append("bad-command: argv is a list of strings, the program first (no shell)")
    elif len(json.dumps(argv).encode()) > ARGV_BYTES:
        reasons.append(f"bad-command: argv is over {ARGV_BYTES} bytes")
    if "ref" in asked and not (
        isinstance(asked["ref"], str) and capabilities.branch_name(asked["ref"])
    ):
        reasons.append("bad-command: ref is a branch or a full commit id of the repository")
    if states.command_minutes(spec) is None:
        low, high = states.COMMAND_MINUTES
        reasons.append(f"bad-limit: limit is required, in whole minutes from {low} to {high}")
    if "results" in asked and not _folder(asked["results"]):
        reasons.append("bad-command: results is one folder inside the checkout")
    keep = asked.get("keep", False)
    if not isinstance(keep, bool):
        reasons.append("bad-command: keep is true or false")
    elif keep and not keeps:
        reasons.append(
            "no-keep: this install names no storage class for the files a command keeps"
            " (kernel.workers.keep.storageClass)"
        )
    elif keep and str(asked.get("results", "")).split("/")[0] == states.COMMAND_KEEP:
        reasons.append(
            f"bad-command: results is not in {states.COMMAND_KEEP}, which Sortyard never reads"
        )
    named = asked.get("secrets", [])
    if not isinstance(named, list) or not all(isinstance(name, str) for name in named):
        reasons.append("bad-command: secrets is a list of names")
    elif lane is not None:
        for name in dict.fromkeys(named):
            if name not in lane.secrets:
                reasons.append(f"undeclared-secret: lane {lane.name!r} declares no secret {name!r}")
            elif name in MODEL_NAMES:
                reasons.append(
                    f"model-credential: {name} is the agents' model credential, which no command"
                    " is given; declare the command's own key under another name"
                )
    return reasons


#: The runner a risky item is given instead of `platform` (SORTYARD-280): one a person runs.
LOCAL_RUNNER = "local-agent"
#: The areas a spec's `touches` list may name; the first four are the doctrine's risky ones
#: (credentials, evidence, the chart, RBAC), which a platform runner is not given.
RISKY_AREAS = ("credentials", "evidence", "chart", "rbac")


def _case_rules(spec: Mapping[str, Any]) -> list[str]:
    """The doctrine rules (R1-R10) a `CASE` entry of the spec cites as a whole token."""
    cases = spec.get("cases")
    entries = [c for c in cases if isinstance(c, str)] if isinstance(cases, list) else []
    return held_rules([entry for entry in entries if entry.startswith("CASE")])


def local_reasons(spec: Mapping[str, Any], table: StateTable | None) -> list[str]:
    """Every reason a `runner: "platform"` spec is one only a local agent runs (SORTYARD-280):
    one `needs-local-agent` reason per distinct doctrine rule its `holds` list names or a `CASE`
    entry cites as a whole token (no other text of the spec is read) and per risky area its
    `touches` list names, and one `bad-touches` reason per area there that is not one of
    `RISKY_AREAS`. Under a table that routes risky items into the design workflow
    (`designs_risky`, SY-DEC-046) they are designed before any build instead, so only
    `bad-touches` applies there. A spec with any other runner, or none, gives none."""
    if spec.get("runner") != PLATFORM_RUNNER:
        return []
    touches = spec.get("touches")
    named = touches if isinstance(touches, list) else [] if touches is None else [touches]
    reasons: list[str] = []
    areas: list[str] = []
    for area in named:
        key = area.strip().lower() if isinstance(area, str) else None
        if key in RISKY_AREAS:
            if key not in areas:
                areas.append(key)
        else:
            reasons.append(
                f"bad-touches: {area!r} is not an area touches names (one of {list(RISKY_AREAS)})"
            )
    if designs_risky(table):
        return reasons
    rules = list(dict.fromkeys(held_rules(spec.get("holds")) + _case_rules(spec)))
    reasons += [
        f"needs-local-agent: the spec holds doctrine rule {rule}; a platform runner is not given"
        f" it (give it runner {LOCAL_RUNNER})"
        for rule in rules
    ]
    reasons += [
        f"needs-local-agent: the spec touches {area}; a platform runner is not given it (give it"
        f" runner {LOCAL_RUNNER})"
        for area in areas
    ]
    return reasons


#: The spec key the design workflow alone writes (SY-DEC-046): a spec given at admission or by an
#: amendment that carries it is refused, so no caller's text is ever taken for a design.
DESIGN_KEY = "design"
#: And the one the non-code workflow alone writes (sy-noncode-route).
DELIVERABLE_KEY = "deliverable"
#: The bounds of a design (SY-DEC-046): each text, each list, and the whole, as JSON.
DESIGN_TEXT, DESIGN_LIST, DESIGN_BYTES = 2000, 40, 32768


def reserved_reasons(spec: Mapping[str, Any]) -> list[str]:
    """Why a spec a caller gives (admission, an amendment) is refused: it carries `design`, which
    only the design workflow writes (SY-DEC-046)."""
    reasons = []
    if DESIGN_KEY in spec:
        reasons.append(
            "reserved-design: a spec's design is written by the design workflow, never given"
        )
    if DELIVERABLE_KEY in spec:
        reasons.append(
            "reserved-deliverable: a spec's deliverable is written by the non-code workflow,"
            " never given"
        )
    return reasons


def design_reasons(design: Any, holds: list[str]) -> list[str]:
    """Every reason a design is not one the design review can judge (SY-DEC-046): it names one
    rule (`rule`) and the one place it lives (`place`), the cases it covers (`covers`), the
    doctrine rules it touches (`doctrine`, each R1-R10, the item's declared holds among them),
    and what it does not change (`unchanged`)."""
    if not isinstance(design, Mapping):
        return ["no-design: the design is not an object"]
    reasons: list[str] = []
    texts = _strings(design)
    if (
        any("\x00" in text or len(text) > DESIGN_TEXT for text in texts)
        or any(isinstance(v, list) and len(v) > DESIGN_LIST for v in design.values())
        or len(json.dumps(design, default=str).encode()) > DESIGN_BYTES
    ):
        reasons.append(
            f"oversized-design: a design's texts are at most {DESIGN_TEXT} characters with no"
            f" NUL, its lists at most {DESIGN_LIST} entries, the whole at most {DESIGN_BYTES} bytes"
        )
    for key, what in (("rule", "the one rule"), ("place", "the one place the rule lives")):
        if not isinstance(design.get(key), str) or not design[key].strip():
            reasons.append(f"no-{key}: the design names no {what} (one string)")
    for key, what in (("covers", "the cases it covers"), ("unchanged", "what it does not change")):
        listed = design.get(key)
        if (
            not isinstance(listed, list)
            or not listed
            or not all(isinstance(entry, str) and entry.strip() for entry in listed)
        ):
            reasons.append(f"no-{key}: the design lists none of {what} (a list of strings)")
    touched = design.get("doctrine")
    if not isinstance(touched, list) or not all(isinstance(rule, str) for rule in touched):
        reasons.append("no-doctrine: the design lists no doctrine rules it touches (R1-R10)")
    else:
        named = held_rules(touched)
        if odd := [rule for rule in touched if rule.strip() not in named]:
            reasons.append(f"bad-doctrine: {odd} are not doctrine rules (R1-R10)")
        if missing := [rule for rule in holds if rule not in named]:
            reasons.append(
                f"unheld-rule: the design does not touch {missing}, which the item holds"
            )
    return reasons


def ask_reasons(spec: Mapping[str, Any]) -> list[str]:
    """Every reason an ask is not one the spec stage can work from: it states no outcome."""
    outcome = spec.get("outcome")
    if not isinstance(outcome, str) or not outcome.strip():
        return ["no-outcome: the ask states no outcome"]
    return []


def spec_of_record_reasons(spec: Mapping[str, Any], known: Known | None = None) -> list[str]:
    """Every reason a spec the spec stage wrote is not a spec of record: the three admission
    checks, run as for a platform spec (the one shape, SY-DEC-045), whatever runner it names."""
    platform = {**spec, "runner": PLATFORM_RUNNER}
    return [
        *spec_reasons(platform),
        *acceptance_warnings(platform),
        *feasibility_reasons(platform, known),
        *consistency_reasons(platform),
    ]


#: The directories under `.github` whose paths a written spec may not name unless the ask does:
#: a token is such a path only when its first component (split on `/`) is exactly `.github` and
#: its second exactly one of these (whole components, case kept). Nothing is searched for inside
#: a token, so a lookalike (`.github/workflows_`) is not one.
_GUARDED_DIRECTORIES = frozenset({"workflows", "actions"})
#: Texts are split into tokens on whitespace and backticks only (no Markdown is read).
_TOKEN_SPLIT = re.compile(r"[\s`]+")
#: The texts of a written spec that widening_reasons reads (`ask` itself is not one).
_WRITTEN_KEYS = ("outcome", "cases", "acceptance", "feasibility", "holds")


def _tokens(text: str) -> list[str]:
    return [token for token in _TOKEN_SPLIT.split(text) if token]


def _guarded(components: tuple[str, ...]) -> bool:
    return (
        len(components) >= 2
        and components[0] == ".github"
        and components[1] in _GUARDED_DIRECTORIES
    )


def widening_reasons(spec: Mapping[str, Any], ask: str) -> list[str]:
    """One reason for each distinct workflow or action path token (`.github/workflows...` or
    `.github/actions...`, by whole components) in the texts of the spec the stage
    wrote (as written, once each) that the ask does not authorize. The ask authorizes a token
    only by containing a token whose path components (split on `/`) are exactly its components;
    prose (`the workflow files`), a directory, another case or a token with anything around the
    path authorizes nothing."""
    allowed = {tuple(token.split("/")) for token in _tokens(ask)}
    reasons: list[str] = []
    seen: set[str] = set()
    for text in (s for key in _WRITTEN_KEYS for s in _strings(spec.get(key))):
        for path in _tokens(text):
            components = tuple(path.split("/"))
            if path in seen or not _guarded(components):
                continue
            seen.add(path)
            if components not in allowed:
                reasons.append(f"widens-ask: the spec names {path}, which the ask does not")
    return reasons


def consistency_reasons(spec: Mapping[str, Any]) -> list[str]:
    """Every reason a `runner: "platform"` spec is not bounded: it names no case (no `cases`
    entry beginning `CASE`: an open-ended spec, a guard with no finite list of cases), or it
    states nothing out of scope (no `cases` entry, other than a `CASE`, containing `OUT OF
    SCOPE`). A spec with any
    other runner, or none, gives none. A `CASE` entry that contains a term an `OUT OF SCOPE`
    entry quotes in backticks (`like_this`), as a whole term (not inside a longer identifier),
    contradicts it (case-contradicts-scope), one reason per case and term; free text outside
    the scope entries' backticks is not compared."""
    if spec.get("runner") != PLATFORM_RUNNER:
        return []
    cases = spec.get("cases")
    entries = [c for c in cases if isinstance(c, str)] if isinstance(cases, list) else []
    reasons: list[str] = []
    if states.noncode(spec):  # a non-code item is bounded by its deliverable, not by cases
        pass
    elif not any(entry.startswith("CASE") for entry in entries):
        reasons.append(
            "no-named-cases: a platform spec must name its cases; an open-ended spec (a guard"
            " with no finite list of cases, like D2) is not bounded"
        )
    scope = [entry for entry in entries if _is_scope(entry)]
    if not scope and not states.noncode(spec):
        reasons.append(
            "no-out-of-scope: a platform spec must state what it will not do"
            " (an OUT OF SCOPE entry)"
        )
    excluded: list[str] = []
    for entry in scope:
        for term in _QUOTED.findall(entry):
            if term.strip() and term not in excluded:
                excluded.append(term)
    for entry in entries:
        if not entry.startswith("CASE"):
            continue
        number = _CASE_NUMBER.match(entry)
        case = f"CASE {number.group(1)}" if number else entry.split(".")[0].strip()
        for term in excluded:
            if _whole_term(term).search(entry):
                reasons.append(
                    f"case-contradicts-scope: {case} contains `{term}`, which an OUT OF SCOPE"
                    " entry excludes"
                )
    return reasons


#: A backtick-quoted term of an OUT OF SCOPE entry, and the number of a CASE entry.
_QUOTED = re.compile(r"`([^`]+)`")
_CASE_NUMBER = re.compile(r"CASE\s*([0-9A-Za-z]+)")


def _is_scope(entry: str) -> bool:
    """An out-of-scope entry: one stating `OUT OF SCOPE` that is not itself a case. A `CASE`
    entry that mentions the heading (say, one about rendering it) supplies no exclusions."""
    return "OUT OF SCOPE" in entry and not entry.startswith("CASE")


def _whole_term(term: str) -> re.Pattern[str]:
    """The excluded term as a whole, quoted or bare: not part of a longer identifier, so
    `getItem` does not match `getItemLog`. A term edge that is itself a word character must
    not touch another word character in the case."""
    before = r"(?<!\w)" if re.match(r"\w", term) else ""
    after = r"(?!\w)" if re.search(r"\w$", term) else ""
    return re.compile(before + re.escape(term) + after)


def risk_tier_reasons(risk_tier: str, table: StateTable | None) -> list[str]:
    """The reason an item of `risk_tier` is not admitted under `table` (the shipped one when
    none): a state's limit by tier that has no limit for it."""
    limits = [state.limit for state in (table or shipped()).states.values() if state.limit]
    if any(risk_tier not in limit.by_tier for limit in limits if limit.by_tier):
        return [f"unknown-risk-tier: the state table has no limit for {risk_tier!r}"]
    return []


def _on_lane_runner(asked: Admission, lanes: Mapping[str, Lane]) -> Admission:
    spec = with_runner(asked.spec, lanes.get(asked.lane))
    return asked if spec == dict(asked.spec) else dataclasses.replace(asked, spec=spec)


def check(
    conn: Conn,
    lanes: Mapping[str, Lane],
    asked: Admission,
    table: StateTable | None = None,
    known: Known | None = None,
    keeps: bool = False,
) -> list[str]:
    """Every reason the item cannot be admitted; empty when it can. What only warns (`warnings`)
    is not among them. A spec naming no runner is checked as admitted, on its lane's default
    runner (`with_runner`)."""
    asked = _on_lane_runner(asked, lanes)
    reasons: list[str] = []
    if not capabilities.branch_name(asked.base):  # a NUL, a space, `..`: no branch git takes
        reasons.append(f"malformed-base: {asked.base!r} is not a branch name git accepts")
    if not ref_safe(asked.item):
        reasons.append(f"unsafe-id: sortyard/{asked.item} is not a branch name git accepts")
    milestone = None if asked.milestone_label else asked.milestone
    for kind, wanted in (("project", asked.project), ("milestone", milestone)):
        if (
            wanted is not None
            and not conn.execute(
                f"SELECT 1 FROM sortyard.{kind} WHERE workspace_id = %s AND id = %s",
                (asked.tenant, wanted),
            ).fetchone()
        ):
            reasons.append(f"unknown-{kind}: no {kind} {wanted!r} in this workspace")
    if states.command(asked.spec):  # accepted by its exit status, not by a test (sy-command-runs)
        # First, whatever its runner: no other branch below admits a spec marked a command.
        reasons.extend(command_reasons(asked.spec, table, lanes.get(asked.lane), keeps))
    elif asked.spec.get("runner") == ASK_RUNNER:  # an ask: the spec stage writes its spec
        if takes_asks(table):
            reasons.extend(ask_reasons(asked.spec))
        else:
            reasons.append(
                "no-spec-stage: an ask (runner ask) is admitted only under a state table with a"
                " spec stage; give a spec of record instead"
            )
    else:
        reasons.extend(admission_spec_reasons(asked.spec))
    reasons.extend(reserved_reasons(asked.spec))
    # Acceptance format, feasibility and the named-cases, out-of-scope and consistency checks
    # are warnings (`warnings`), never refusals (sy-admission-checks-warn, I148).
    if states.noncode(asked.spec):
        reasons[:0] = noncode_reasons(asked.spec, table)
    elif not states.command(asked.spec):  # a command changes no code: it holds no rule
        reasons.extend(local_reasons(asked.spec, table))
    reasons.extend(risk_tier_reasons(asked.risk_tier, table))
    lane = lanes.get(asked.lane)
    if lane is None:
        reasons.append(f"unknown-lane: no lane {asked.lane!r} (known: {sorted(lanes)})")
    else:
        if lane.projects and asked.project not in lane.projects:
            reasons.append(
                f"unknown-lane-project: lane {asked.lane!r} takes no item of project "
                f"{asked.project!r} (its projects: {list(lane.projects)})"
            )
        if lane.bases and asked.base not in lane.bases:
            reasons.append(
                f"undeclared-base: lane {asked.lane!r} takes no item on base {asked.base!r}"
                f" (its bases: {list(lane.bases)})"
            )
        if asked.scope is not None:
            reasons.extend(scopes.reasons(asked.scope, list(lane.repositories)))
        needs: list[Need | str] = [Need(REPOSITORY, asked.repository), *asked.needs]
        # A table with a planning stage asks a person about a well-formed need the lane file
        # does not declare (G3: add-to-set, re-scope, proceed or withdraw), so admission leaves
        # it to that question; the item's own repository is always one the lane declares.
        asks = plans(table or shipped())
        for place, need in enumerate(needs):
            try:
                lane.check(need)
            except CapabilityError as error:
                if not (asks and place and error.rule == "undeclared-need"):
                    reasons.append(str(error))
    items = conn.execute(
        "SELECT id FROM sortyard.item WHERE workspace_id = %s AND id = ANY(%s)",
        (asked.tenant, list(asked.blocked_by)),
    ).fetchall()
    found = {row[0] for row in items} - {asked.item}
    reasons += [
        f"unresolved-link: blocked_by {link!r} is not an item it can wait on"
        for link in asked.blocked_by
        if link not in found
    ]
    if asked.replaces is not None:
        links, old = list(asked.blocked_by), asked.replaces
        # The link writers' lock (Ledger.link): no other rewrite can pass its own check meanwhile.
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"item_link:{asked.tenant}",))
        merged = merged_of("s", pins_ready(conn))
        ended = conn.execute(
            _replaced(merged), (merged_states(), links, asked.tenant, old)
        ).fetchone()
        if ended is None or not ended[0] or ended[1]:
            reasons.append(f"bad-replaces: {old!r} is not an ended, unmerged item it can replace")
    return reasons


def admit(
    conn: Conn,
    lanes: Mapping[str, Lane],
    asked: Admission,
    table: StateTable | None = None,
    pinned: Pinned | None = None,
    known: Known | None = None,
    keeps: bool = False,
) -> bool:
    """Create the item, its links and its spec; true when created, false when the same item
    was admitted before. `Refused` when it fails the check, `Different` when it differs from
    what is stored.

    Runs in the caller's transaction. The repository is stored as a need too, so preflight
    exercises it. `pinned` is written with the spec: the definitions the item runs under.
    `known` is what the spec's `feasibility` references are resolved against: by default
    the shipped catalogs (`shipped_known`). `keeps`: as `command_reasons` takes it.
    """
    asked = _on_lane_runner(asked, lanes)
    needs = list(dict.fromkeys([f"{REPOSITORY}:{asked.repository}", *asked.needs]))
    wanted = (
        asked.project,
        asked.title,
        asked.risk_tier,
        asked.milestone,
        asked.lane,
        asked.repository,
        asked.base,
        needs,
        dict(asked.spec),
        sorted(set(asked.blocked_by)),
        asked.replaces,
    )
    ready = pins_ready(conn)
    # The scope it is recorded with (plan item X1): the one given, else its own repository.
    scope = scopes.of(asked.scope, asked.repository)
    scoped = scope_ready(conn)
    # One admission of an id at a time, so two cannot both find it absent.
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext(%s))", (f"admit:{asked.tenant}:{asked.item}",)
    )
    stored = conn.execute(
        "SELECT i.project_id, i.title, i.risk_tier, i.milestone_id, s.lane, s.repository,"
        "       s.base, s.needs, s.spec, COALESCE(s.admitted_links, ARRAY(SELECT l.blocked_by"
        "         FROM sortyard.item_link AS l"
        "         WHERE (l.workspace_id, l.item_id) = (i.workspace_id, i.id) ORDER BY 1)),"
        "       s.replaces, i.state_kind = 'terminal'"
        f"       AND NOT i.state = ANY({merged_of('s', ready)}), i.state,"
        f"       {'s.scope' if scoped else 'NULL::jsonb'}"
        " FROM sortyard.item AS i LEFT JOIN sortyard.item_spec AS s"
        "   ON (s.workspace_id, s.item_id) = (i.workspace_id, i.id)"
        " WHERE i.workspace_id = %s AND i.id = %s",
        (merged_states(), asked.tenant, asked.item),
    ).fetchone()
    if stored is not None:  # compared with what it was admitted with, not its links of now
        if stored[11]:
            raise Refused([f"ended-item: {asked.item!r} is {stored[12]}; admit it under a new id"])
        if tuple(stored[:11]) != wanted or (
            scoped and scopes.of(stored[13], asked.repository) != scope
        ):
            raise Different(
                [f"different-item: {asked.item!r} is already admitted with other content"]
            )
        return False
    # A new item is checked against what it is admitted with now: the table it will run on.
    reasons = check(conn, lanes, asked, table, known, keeps)
    if reasons:
        raise Refused(reasons)
    if asked.scope is not None and not scoped:  # a scope it cannot record is not dropped
        raise Refused(["no-scope-column: the database does not record a scope yet (0025)"])
    conn.execute(
        "INSERT INTO sortyard.item (workspace_id, id, project_id, title, risk_tier, milestone_id)"
        " VALUES (%s, %s, %s, %s, %s, %s)",
        (asked.tenant, asked.item, *wanted[:4]),
    )
    for blocker in wanted[9]:
        conn.execute(
            "INSERT INTO sortyard.item_link (workspace_id, item_id, blocked_by)"
            " VALUES (%s, %s, %s)",
            (asked.tenant, asked.item, blocker),
        )
    waiting = conn.execute(  # what waited on the replaced item waits on this one
        "UPDATE sortyard.item_link SET blocked_by = %s WHERE workspace_id = %s AND blocked_by = %s"
        " RETURNING item_id",
        (asked.item, asked.tenant, asked.replaces),
    ).fetchall()
    for (other,) in sorted(set(waiting)):  # each a new input version: its links changed
        relinked(
            conn,
            asked.tenant,
            other,
            {"admission": asked.item, "replaces": asked.replaces},
            f"{asked.item} replaces {asked.replaces}",
        )
    spec = (asked.tenant, asked.item, *wanted[4:7], Jsonb(needs), Jsonb(wanted[8]), *wanted[9:])
    if not ready:  # the database before migration 0021: the item pins nothing, as before
        conn.execute(
            "INSERT INTO sortyard.item_spec (workspace_id, item_id, lane, repository, base,"
            " needs, spec, admitted_links, replaces) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            spec,
        )
        return True
    conn.execute(
        "INSERT INTO sortyard.item_spec (workspace_id, item_id, lane, repository, base, needs,"
        " spec, admitted_links, replaces, definitions, merged_states, decision_policy"
        + (", scope) VALUES (%s, " if scoped else ") VALUES (")
        + "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            *spec,
            Jsonb(dict(pinned.definitions)) if pinned else None,
            list(pinned.merged_states) if pinned else None,
            Jsonb(dict(pinned.decision_policy)) if pinned and pinned.decision_policy else None,
            *([Jsonb(scope)] if scoped else []),
        ),
    )
    return True


def relink(conn: Conn, tenant: str, item: str, blocked_by: list[str]) -> None:
    """Make `item`'s blocked_by links exactly `blocked_by` (an amendment of a queued item). The
    caller holds the tenant's link lock and has refused a cycle."""
    conn.execute(
        "DELETE FROM sortyard.item_link"
        " WHERE workspace_id = %s AND item_id = %s AND NOT blocked_by = ANY(%s)",
        (tenant, item, blocked_by),
    )
    for link in blocked_by:
        conn.execute(
            "INSERT INTO sortyard.item_link (workspace_id, item_id, blocked_by)"
            " VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
            (tenant, item, link),
        )


def relinked(conn: Conn, tenant: str, item: str, by: Mapping[str, Any], reason: str) -> None:
    """Append an input version of `item` holding its links of now (sortyard.item_link) and its
    latest other inputs, after a link writer other than amendItem changed them, so that no
    version is read with links it was not written with. Nothing for an item admitted without a
    spec, or before migration 0022."""
    if not inputs_ready(conn):
        return
    row = conn.execute(
        "SELECT COALESCE(v.version, 1), COALESCE(v.spec, s.spec),"
        f" {scope_of('s', scope_ready(conn))}, v.priority,"
        "       ARRAY(SELECT l.blocked_by FROM sortyard.item_link AS l"
        "         WHERE (l.workspace_id, l.item_id) = (s.workspace_id, s.item_id) ORDER BY 1)"
        " FROM sortyard.item_spec AS s"
        f"{latest_input('s', True)}"
        " WHERE s.workspace_id = %s AND s.item_id = %s",
        (tenant, item),
    ).fetchone()
    if row is None:
        return
    version, spec, scope, priority, links = row
    conn.execute(
        "INSERT INTO sortyard.item_input (workspace_id, item_id, version, spec, scope, blocked_by,"
        " priority, amended_by, reason) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            tenant,
            item,
            version + 1,
            Jsonb(spec),
            Jsonb(scope) if scope is not None else None,
            list(links),
            priority,
            Jsonb(dict(by)),
            reason,
        ),
    )


def specified(
    conn: Conn, tenant: str, item: str, spec: Mapping[str, Any], by: Mapping[str, Any], reason: str
) -> int | None:
    """Append the spec of record the spec stage wrote as `item`'s next input version, its other
    inputs (scope, links, priority) as the latest version has them, and return that version; the
    build reads the latest version (`latest_input`), never the ask. The same spec written again
    (the outcome observed twice) appends nothing and gives its version; a latest version that is
    no longer the ask (a person's spec replaced it) is never overwritten: None. A concurrent
    writer of the same version number fails the insert (the key). None for an item admitted
    without a spec, or before migration 0022 (no input versions: no spec stage runs there)."""
    if not inputs_ready(conn):
        return None
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"spec-stage:{tenant}:{item}",))
    row = _latest(conn, tenant, item)
    if row is None:
        return None
    version, latest, scope, priority, links = row
    if latest == dict(spec):  # written already (the stay's outcome looked at again): the same one
        return int(version)
    if not isinstance(latest, Mapping) or latest.get("runner") != ASK_RUNNER:
        return None  # the ask was replaced meanwhile (a person's change-spec): never overwritten
    _append(conn, tenant, item, version + 1, spec, scope, links, priority, by, reason)
    return int(version) + 1


def designed(
    conn: Conn,
    tenant: str,
    item: str,
    design: Mapping[str, Any],
    based_on: Mapping[str, Any],
    by: Mapping[str, Any],
    reason: str,
    key: str = "design",
) -> int | None:
    """Append `item`'s spec with the design the design workflow wrote (`design`, SY-DEC-046) as
    its next input version, its other inputs as the latest version has them, and return that
    version: the design review and the build read the latest version. `based_on` is the spec the
    designer was given: a latest spec that is no longer it, with or without a design (a person
    amended the item meanwhile), is never overwritten (None), and the same design written again
    (the outcome observed twice) appends nothing and gives its version. None for an item
    admitted without a spec, or before migration 0022."""
    if not inputs_ready(conn):
        return None
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"design:{tenant}:{item}",))
    row = _latest(conn, tenant, item)
    if row is None:
        return None
    version, latest, scope, priority, links = row
    if not isinstance(latest, Mapping):
        return None
    spec = {**dict(based_on), key: dict(design)}  # or a non-code `deliverable` (sy-noncode)
    if dict(latest) == spec:  # written already (the stay's outcome looked at again)
        return int(version)
    if dict(latest) != dict(based_on):
        return None  # the item's spec changed meanwhile: this design is stale
    _append(conn, tenant, item, version + 1, spec, scope, links, priority, by, reason)
    return int(version) + 1


def _latest(conn: Conn, tenant: str, item: str) -> Any:
    """`item`'s latest input version: its number, spec, scope, priority and links of now."""
    return conn.execute(
        "SELECT COALESCE(v.version, 1), COALESCE(v.spec, s.spec),"
        f" {scope_of('s', scope_ready(conn))}, v.priority,"
        "       ARRAY(SELECT l.blocked_by FROM sortyard.item_link AS l"
        "         WHERE (l.workspace_id, l.item_id) = (s.workspace_id, s.item_id) ORDER BY 1)"
        " FROM sortyard.item_spec AS s"
        f"{latest_input('s', True)}"
        " WHERE s.workspace_id = %s AND s.item_id = %s",
        (tenant, item),
    ).fetchone()


def _append(
    conn: Conn,
    tenant: str,
    item: str,
    version: int,
    spec: Mapping[str, Any],
    scope: Any,
    links: Any,
    priority: Any,
    by: Mapping[str, Any],
    reason: str,
) -> None:
    """Insert `item`'s input version `version`: the spec with the other inputs given."""
    conn.execute(
        "INSERT INTO sortyard.item_input (workspace_id, item_id, version, spec, scope, blocked_by,"
        " priority, amended_by, reason) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            tenant,
            item,
            version,
            Jsonb(dict(spec)),
            Jsonb(scope) if scope is not None else None,
            list(links),
            priority,
            Jsonb(dict(by)),
            reason,
        ),
    )
