"""Admission: the one way an item enters the kernel (HARNESS-V3 section 3.5, step 4).

A machine check before anything is created: the id can be part of a branch name, the project
(and the milestone, if one is named) exists, the spec has an outcome and at least one named
acceptance test, every `op:` or `field:` reference of its `feasibility` list (if it has one)
names an operation of the API or a property of a packaged schema, the lane is known, names the
item's project and base branch if it names any (`projects`, `bases`), and declares the item's
repository and every need, every blocked_by link resolves to an item of the same tenant, and
the risk tier is one the state table has limits for. A spec carrying `runner: "platform"` also
names its cases (a `cases` entry beginning `CASE`) and states what it will not do (a `cases`
entry containing `OUT OF SCOPE`); a spec with any other runner, or none, is not asked to. A
spec that declares it holds a doctrine rule R1-R10 is refused unless it carries
`runner: "local-agent"` (needs-local-agent): until the design workflow ships, such risky work is
built by a local agent.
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
import functools
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from importlib import resources
from typing import Any

from psycopg.types.json import Jsonb

from sortyard.kernel import capabilities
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
    if isinstance(acceptance, list) and any(
        isinstance(test, Mapping) and "user-flow" in test and test["user-flow"] is not True
        for test in acceptance
    ):  # only `true` names a check as the user-flow acceptance test (lead decision 2026-12-08)
        reasons.append("malformed-acceptance: an acceptance test's user-flow is true or left out")
    return reasons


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


def consistency_reasons(spec: Mapping[str, Any]) -> list[str]:
    """Every reason a `runner: "platform"` spec is not bounded: it names no case (no `cases`
    entry beginning `CASE`: an open-ended spec, a guard with no finite list of cases), or it
    states nothing out of scope (no `cases` entry containing `OUT OF SCOPE`). A spec with any
    other runner, or none, gives none. Whether a case contradicts the out-of-scope list is a
    planner judgment (sy-spec-stage), not checked here."""
    if runner_of(spec) != PLATFORM_RUNNER:
        return []
    cases = spec.get("cases")
    entries = [c for c in cases if isinstance(c, str)] if isinstance(cases, list) else []
    reasons: list[str] = []
    if not any(entry.startswith("CASE") for entry in entries):
        reasons.append(
            "no-named-cases: a platform spec must name its cases; an open-ended spec (a guard"
            " with no finite list of cases, like D2) is refused"
        )
    if not any("OUT OF SCOPE" in entry for entry in entries):
        reasons.append(
            "no-out-of-scope: a platform spec must state what it will not do"
            " (an OUT OF SCOPE entry)"
        )
    return reasons


#: A doctrine rule token, R1 through R10 (RUNNER-DOCTRINE), as a spec's `holds` names it: a
#: complete token, so neither "R2D2", "R10beta", "XR2" nor "R11" names a rule.
_DOCTRINE_RULE = re.compile(r"(?<![A-Za-z0-9_])R(?:10|[1-9])(?![A-Za-z0-9_])")

#: A `Holds:` line and the rule list it begins with ("Holds: R2, R4 - why"), wherever it starts a
#: line of any text in the spec (the doctrine puts it next to the cases), with any Markdown list,
#: quote, heading or emphasis marks around the word ("- **Holds:** R2"). The list ends at the first
#: word that is not a rule, so "Holds: none - no R1-R10 rule held" declares none.
_HOLDS_LINE = re.compile(
    r"^[ \t>#*_\-+]*Holds[ \t*_]*:[ \t*_]*(R\w*(?:[ \t]*(?:,|&|\band\b)?[ \t]*R\w*)*)",
    re.MULTILINE | re.IGNORECASE,
)

#: The one runner that may build work holding a doctrine rule until the design workflow ships.
LOCAL_AGENT_RUNNER = "local-agent"

NEEDS_LOCAL_AGENT = (
    "needs-local-agent: an item that holds a doctrine rule (R1-R10) must carry runner"
    " local-agent until the design workflow ships"
)


def _strings(value: Any) -> list[str]:
    """Every string in a spec value, however nested: dict keys and values, list entries."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        return [s for k, v in value.items() for s in _strings(k) + _strings(v)]
    if isinstance(value, (list, tuple)):
        return [s for v in value for s in _strings(v)]
    return []


def _add(found: list[str], rules: list[str]) -> list[str]:
    return found + [rule for rule in rules if rule not in found]


def held_rules(holds: Any) -> list[str]:
    """The doctrine rules (R1-R10) a spec's `holds` names, in any shape: a string ("R2",
    "R2, R4", a `Holds: R2, R4` line), a list, a mapping or any nesting of them. A complete token
    only, so "none", "R11", "R2D2" or "XR2" names none."""
    found: list[str] = []
    for value in _strings(holds):
        found = _add(found, _DOCTRINE_RULE.findall(value))
    return found


def declared_holds(spec: Mapping[str, Any]) -> list[str]:
    """Every doctrine rule a spec declares it holds: those its `holds` field names, and those a
    `Holds:` line names wherever it starts a line of any text in the spec (outcome, cases, any
    other field). Prose that is not such a line is not read, so mentioning R2 is not holding it."""
    found = held_rules(spec.get("holds"))
    for text in _strings({k: v for k, v in spec.items() if k != "holds"}):
        for line in _HOLDS_LINE.findall(text):
            found = _add(found, held_rules(line))
    return found


def runner_of(spec: Mapping[str, Any]) -> str:
    """The spec's runner as admission compares it: trimmed and lower-cased, "" when absent."""
    runner = spec.get("runner")
    return runner.strip().lower() if isinstance(runner, str) else ""


def routing_reasons(spec: Mapping[str, Any]) -> list[str]:
    """needs-local-agent when a spec declares a doctrine hold and does not carry runner
    local-agent. One rule, failing closed: the declared hold (which RUNNER-DOCTRINE mandates for
    credential, evidence, chart and RBAC work) marks risky work, and only an explicit local-agent
    runner may take it, so a platform runner, any other runner, a misspelt one or none is refused.
    When sy-workflow-design ships this routes into it."""
    if not declared_holds(spec) or runner_of(spec) == LOCAL_AGENT_RUNNER:
        return []
    return [NEEDS_LOCAL_AGENT]


def check(
    conn: Conn,
    lanes: Mapping[str, Lane],
    asked: Admission,
    table: StateTable | None = None,
    known: Known | None = None,
) -> list[str]:
    """Every reason the item cannot be admitted; empty when it can."""
    reasons: list[str] = []
    if not capabilities.branch_name(asked.base):  # a NUL, a space, `..`: no branch git takes
        reasons.append(f"malformed-base: {asked.base!r} is not a branch name git accepts")
    if not ref_safe(asked.item):
        reasons.append(f"unsafe-id: sortyard/{asked.item} is not a branch name git accepts")
    for kind, wanted in (("project", asked.project), ("milestone", asked.milestone)):
        if (
            wanted is not None
            and not conn.execute(
                f"SELECT 1 FROM sortyard.{kind} WHERE workspace_id = %s AND id = %s",
                (asked.tenant, wanted),
            ).fetchone()
        ):
            reasons.append(f"unknown-{kind}: no {kind} {wanted!r} in this workspace")
    reasons.extend(spec_reasons(asked.spec))
    reasons.extend(feasibility_reasons(asked.spec, known))
    reasons.extend(consistency_reasons(asked.spec))
    reasons.extend(routing_reasons(asked.spec))
    limits = [state.limit for state in (table or shipped()).states.values() if state.limit]
    if any(asked.risk_tier not in limit.by_tier for limit in limits if limit.by_tier):
        reasons.append(f"unknown-risk-tier: the state table has no limit for {asked.risk_tier!r}")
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
) -> bool:
    """Create the item, its links and its spec; true when created, false when the same item
    was admitted before. `Refused` when it fails the check, `Different` when it differs from
    what is stored.

    Runs in the caller's transaction. The repository is stored as a need too, so preflight
    exercises it. `pinned` is written with the spec: the definitions the item runs under.
    `known` is what the spec's `feasibility` references are resolved against: by default
    the shipped catalogs (`shipped_known`).
    """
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
    reasons = check(conn, lanes, asked, table, known)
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
