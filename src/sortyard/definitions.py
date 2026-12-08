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

Every ask has someone to answer it (plan item D2's adoption half, P4): a table or a policy is
refused when, with the scope's other definition, a person-owned state of the table (escalated)
has no policy rule that grants a role an ask goes to (`sortyard.kernel.asks.ROUTE`) an answer to
a request there (`unanswerable`). A workspace's adoption is checked for every project that
inherits it as well. Following the default is never refused by it, and nothing stored or pinned
is checked again.
"""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from sortyard.api import store
from sortyard.api.store import Conn, Doc
from sortyard.kernel import capabilities, item, policy, states
from sortyard.kernel.asks import ROUTE
from sortyard.lane.worker import MODES

STATE_TABLE, DECISION_POLICY = "state-table", "decision-policy"
#: What a lane's work depends on (plan item G1, I116; migration 0023): the lane file's defaults,
#: repositories, secrets, services and check-limit. The lane's capability file is its only source
#: (audit of 2026-12-07, S2): a set is never adopted, through the API or otherwise, and every
#: item pins the default, the lane file itself (an empty record). A row a release before stored
#: is never read.
DEPENDENCY_SET = "dependency-set"
#: The kinds the registry API serves and a scope adopts.
KINDS = (STATE_TABLE, DECISION_POLICY)
#: Every kind admission pins: a dependency set always as the default (the lane file).
ALL_KINDS = (*KINDS, DEPENDENCY_SET)
#: Why a dependency set is refused adoption.
LANE_FILE_ONLY = (
    "a dependency set is not adopted: the lane's capability file is its only source"
    " (audit of 2026-12-07, S2)"
)
#: The states every stored table keeps, with their owners: the slice limit (SY-DEC-040).
GUARDED = ("checking", "reviewing", "fixing")
#: The rules levels a stored table is admitted from: every level the workflow reads.
READ = (8, states.RULES_IN_TABLE)
#: The deployment setting that names the highest rules level the registry adopts (chart value
#: `definitions.adoptLevel`). A new level is read by one release and adopted once that release
#: is the rollback floor: then this setting moves, not the code (SY-DEC-040, amended). Unset,
#: every level this release reads is adopted.
ADOPT_LEVEL_ENV = "SORTYARD_ADOPT_LEVEL"


def item_kinds() -> tuple[str, ...]:
    """The finding kinds a table's review may block on (SY-DEC-024's, which every worker
    image carries on a finding)."""
    return item.BLOCKING


def adoptable() -> tuple[int, ...]:
    """The rules levels a table may be adopted at under this deployment's setting."""
    raw = os.environ.get(ADOPT_LEVEL_ENV, "").strip()
    if not raw:
        return READ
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
FOLLOWS = (FOLLOW_DEFAULT,)
#: The kinds a scope can follow the default of: the table and the policy. The image's dependency
#: set is no set at all (the lane's file), which no stored text says to an earlier release.
FOLLOWABLE = (STATE_TABLE, DECISION_POLICY)


class Refused(ValueError):
    """The text cannot be adopted. `errors` names every rule found broken."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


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
        record = states.to_record(states.load(text))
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
            if level == states.RULES_IN_TABLE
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
    decider = next(s.owner for s in image.states.values() if s.decision)
    modes = {name: ("reviewer" if mode == "review" else "executor") for name, mode in MODES.items()}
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
        if not (name == "reviewing" if level != states.RULES_IN_TABLE else "review" in state):
            continue
        for verdict in ("approved", "findings"):
            if verdict not in nexts:
                errors.append(
                    f"state {name!r}: the running workflow reports {verdict!r} from a "
                    "verify round; next must handle it"
                )
    return errors, (record if not errors else None)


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
    elif kind == DEPENDENCY_SET:
        try:
            found, record = [], capabilities.set_record(text)
        except capabilities.CapabilityError as error:
            found, record = [str(error)], None
    else:
        found = policy.errors(text)
        record = None if found else _policy_record(policy.load(text))
    if record is not None and "\\u0000" in json.dumps(record):
        return ["the definition holds a NUL character (\\u0000), which cannot be stored"], None
    return found, record


def image_text(kind: str) -> str:
    """The default text of `kind`: the image's state table; the deployment's decision policy
    (`SORTYARD_DECISION_POLICY`, the chart's kernel.decisionPolicy, which the kernel reads too),
    else the image's."""
    if kind == STATE_TABLE:
        return states.shipped_text()
    if kind == DEPENDENCY_SET:  # the item's lane file is the set: nothing of the registry's
        return ""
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


def _stored(kind: str, text: str, record: Doc, follow: str | None) -> Doc:
    """What a version's row keeps of its text. A version that follows the default keeps, beside
    `follow`, the default's text and record as they are when it is adopted: a release before
    follow (an older replica in a rollout, or after a rollback) ignores `follow` and reads the
    row as a copy of that default, which it admits under, rather than an empty text it refuses.
    This release resolves such a version to the default as it is now and never reads the copy."""
    if follow is None:
        return {"text": text, "record": record}
    now = default(kind)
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
    if found.follow == FOLLOW_DEFAULT:
        return dataclasses.replace(default(kind), via=found)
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
) -> tuple[Definition, bool]:
    """Adopt `text` as the next version of `kind` in a scope, or, with `follow="default"` and
    no text, a version that says the scope follows the image's default. Returns the version and
    whether it was made: the same text (or follow), adopter and reason as the scope's latest
    version make none and return that one, so a repeated request adopts once; any other
    adoption is a version of its own. Refused (and nothing written) when the text breaks a rule.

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
        text, record = "", {}
    else:
        if text is None:
            raise Refused(["a version holds a text or follows the default"])
        errors, checked = check(kind, text)
        if errors:
            raise Refused(errors)
        assert checked is not None
        record = checked
    # One transaction for the row, its audit entry and its Event: the caller's, which its
    # rollback undoes, or one of its own on an autocommit connection.
    if not conn.autocommit:
        return _adopt(conn, workspace, kind, text, record, actor, project, reason, follow)
    with conn.transaction():
        return _adopt(conn, workspace, kind, text, record, actor, project, reason, follow)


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
) -> tuple[Definition, bool]:
    ident = definition_id(kind, workspace, project)
    # A table and a policy are checked against each other (`_unanswered`), in the workspace and
    # every project of it: one adoption of either at a time per workspace, so two that each
    # pass against the other's last version cannot both be written. Then this definition's.
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"definitions:{workspace}",))
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"definition:{ident}",))
    current = latest(conn, workspace, kind, project)
    if (
        current is not None
        and current.text == text
        and current.follow == follow
        and current.adopted_by == dict(actor)
        and current.reason == reason
    ):
        return current, False  # the same request again: one adoption, never checked again
    if follow is None and kind in (STATE_TABLE, DECISION_POLICY):
        errors = _unanswered(conn, workspace, kind, record, project)
        if errors:
            raise Refused(errors)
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
        after=(after := {**adopted.ref(), **({"follow": follow} if follow is not None else {})}),
        reason=reason,
        facts=after,
    )
    return adopted, True


def unanswerable(table: states.StateTable, rules: policy.Policy) -> list[str]:
    """Every person-owned state of `table` (owner "person", such as escalated) at which `rules`
    grant no role an ask goes to (`sortyard.kernel.asks.ROUTE`) an answer to a request: an item
    there would wait on a person nobody could be. A request is put as requestItemChange puts it.
    When the table's decision state lists the answers a question takes (D3), every cause it
    lists that a question at the state can have (`_occurring`) must have one the policy grants,
    and a request carries what the API puts on it: the check mark (`via`), and for an answer
    that closes findings their gravest kind, a security or data-loss one only from an admin
    (the API's floor), and other alone with no question open. A table that lists none has a
    request sent under any name, unchecked and with no kind, and its first decision state
    applies what the policy answers it with (`_decided`)."""
    offered = next((dict(s.answers) for s in table.states.values() if s.decision), {})
    if offered:
        # Every cause a question can have (`_causes`) reads its answers as the API does: one the
        # table does not name takes the limit's, and none when the table lists no limit.
        causes = [*sorted(_causes(table, rules)), "request"]
        by_cause = {cause: tuple(policy.offered(offered, cause)) for cause in causes}
        graves = _unresolved_causes(table, set(causes))
    else:
        # The workflow puts a request to the table's first decision state (`item.run`).
        first = next((s for s in table.states.values() if s.decision), None)
        by_cause = {"": tuple(sorted(first.next)) if first is not None else ()}
        graves = set()
    found: list[str] = []
    for name, state in table.states.items():
        if state.owner != item.PERSON_OWNER:
            continue
        asked = {"state": name, "cause": "request", "outcome": None, "action": None}
        occurs = _occurring(table, rules, name) if offered else None
        for cause, answers in by_cause.items():
            if occurs is not None and not occurs(cause):
                continue
            if offered and any(_granted(rules, asked, a, cause in graves) for a in answers):
                continue
            if not offered and _decided(rules, asked, answers):
                continue
            of = f" to a question of cause {cause}" if cause else ""
            found.append(
                f"state {name!r} is owned by a person, and the decision policy lets none of the "
                f"roles asked there ({' or '.join(ROUTE)}) answer a request at it{of}: an item "
                "there would wait on nobody who can move it"
            )
    return found


def _causes(table: states.StateTable, rules: policy.Policy) -> set[str]:
    """Every cause (`policy.cause_of`) a question put to a decision state of `table` can have,
    by how an item comes to the decision (sortyard.kernel.item): a work state's outcome that
    leads there (its name; output-unavailable is also asked as a limit), a stay's limit whose
    default leads there (unanswered when its action is, else limit), no progress when the table
    stops a round of none, and a request answered with the on-repeat answer (by the table's
    default or a policy rule), whose question is asked again as a limit."""
    deciding = {s.name for s in table.states.values() if s.decision}
    fixes, _ = _fix_targets(table)
    found: set[str] = set()
    for state in table.states.values():
        default = state.default
        if state.decision:
            if default is not None and default.on_repeat is not None:
                answers = {default.answer, *(r.get("answer") for r in rules.rules)}
                found |= {"limit"} if default.on_repeat in answers else set()
            # A decision entered by a decision's answer (straight, or through `@fix` to a
            # review's fix that is one) is asked as a limit: its move's cause is the decision.
            for target in state.next.values():
                again = target in deciding or (target == states.FIX and bool(fixes & deciding))
                found |= {"limit"} if again else set()
            continue
        for outcome, target in state.next.items():
            if target in deciding:
                found.add(outcome)
                found |= {"limit"} if outcome == item.OUTPUT_UNAVAILABLE else set()
        if default is not None and default.to in deciding:
            found.add("unanswered" if default.action == "unanswered" else "limit")
    if item.rules_of(table).progress:
        found.add(item.NO_PROGRESS)
    return found


def _unresolved_causes(table: states.StateTable, causes: set[str]) -> set[str]:
    """The causes of a question that can carry a fix's unresolved findings (their places,
    `detail.unresolved`, which requestItemChange reads the kinds of an answer's closed findings
    from): an unresolved outcome's, and a limit's when a decision's answer can bring that
    question straight to a decision again with the detail it had. Any other question closes
    findings of kind other alone."""
    if "unresolved" not in causes:
        return set()
    deciding = {s.name for s in table.states.values() if s.decision}
    fixes, _ = _fix_targets(table)
    again = any(
        target in deciding or (target == states.FIX and bool(fixes & deciding))
        for s in table.states.values()
        if s.decision
        for target in s.next.values()
    )
    return {"unresolved", *(("limit",) if again else ())}


def _fix_targets(table: states.StateTable) -> tuple[set[str], bool]:
    """The states `@fix` can send an item to (`item.fix_state`): a review's fix and the build;
    and whether, with no build, it can also go to a question's state as `@asked` does."""
    fixes = (table.state(name).next.get("findings") for name in item.rules_of(table).review)
    found = {fix for fix in fixes if fix is not None and fix in table.states}
    build = next(
        (s.name for s in table.states.values() if s.owner == item.EXECUTOR and "built" in s.next),
        None,
    )
    return (found | {build}, False) if build is not None else (found, True)


def _keeps(
    table: states.StateTable, rules: policy.Policy, state: states.State, answer: str
) -> bool:
    """Whether decision `state` can answer `answer` and leave the item the detail it was asked
    with, an open question too: a request's answer that brings detail of its own (restart, one
    that closes findings or gives a person's words, `policy.detail`) replaces it, and the API
    sends every request checked; the same answer given by the table's default, or by a policy
    rule that can answer a question no request put, keeps it."""
    if answer not in (policy.RESTART, *policy.CLOSING, *policy.DIRECTING):
        return True
    if state.default is not None and state.default.answer == answer:
        return True
    unasked = ("request", "role", "kind", "via")  # a question no request put has none of them
    return any(r.get("answer") == answer and not set(unasked) & set(r) for r in rules.rules)


def _brings(answer: str) -> bool:
    """Whether `answer`, given to a checked request, brings detail of its own (`policy.detail`)
    and so leaves the item no question."""
    return answer in (policy.RESTART, *policy.CLOSING, *policy.DIRECTING)


def _occurring(
    table: states.StateTable, rules: policy.Policy, name: str
) -> Callable[[str], bool] | None:
    """Which causes a question can have at person-owned state `name`, by how an item enters it
    (sortyard.kernel.item): a decision's on-repeat answer that leads there records the question
    the decision was asked (`need`), so any cause but request (and request too on a version 1
    table, whose policy answers record none); a decision's other answers record none or keep
    the question the item held when it was asked (an answer that brings no detail of its own
    keeps the item's), so any cause; a back answer (@asked, @fix) that can resolve to `name`
    likewise (`@origin` returns a stay as it was and adds none, unless a request's answer
    brings its own detail, which leaves request); a stay's limit whose default leads there
    carries the detail the item held, a question or none, so any cause; any other way in (the
    initial state, a work state's move) records none, so request alone. None: the table has no
    way in, and every cause is checked."""
    asked, plain = False, name == table.initial
    # A back answer can return the item to `name`: @asked to the state of the question an
    # escalation recorded, which the item then holds open (any work state can be one); @fix to
    # a review's fix or the build, as a plain answer, else as @asked. @origin returns the item
    # to the stay the decision came from, with the detail it had there: no cause it lacked.
    here = table.state(name)
    work = not (here.decision or here.terminal or here.queue)
    fixes, fix_asks = _fix_targets(table)
    for state in table.states.values():
        default = state.default
        if state.decision and default is not None:
            for answer, target in state.next.items():
                if answer == default.on_repeat and target == name:
                    asked = True
                    plain = plain or table.version < 2
                elif target == name or (target == states.FIX and name in fixes):
                    # An answer with no detail of its own (wait, resume, a table's or policy's
                    # answer) keeps the item's: the question it was asked with goes on with it.
                    # One that brings its own (a checked restart) records none (`_keeps`).
                    asked = asked or _keeps(table, rules, state, answer)
                    plain = True
                elif work and (target == states.ASKED or (target == states.FIX and fix_asks)):
                    asked = asked or _keeps(table, rules, state, answer)
                elif target == states.ORIGIN and _brings(answer):
                    # A request at `name` returned to it by an answer that brings detail of its
                    # own (a checked restart) leaves it holding no question, whatever another
                    # rule answers the same word to a question no request put (`_brings`).
                    plain = True
        elif default is not None and default.to == name:
            # A limit's default moves the item on with the detail it held: an open question
            # (a wait carries one on) goes with it, or none.
            asked = plain = True
        elif name in state.next.values():
            plain = True
    if not (asked or plain):
        return None
    return lambda cause: plain if cause == "request" else asked


def _granted(rules: policy.Policy, asked: Mapping[str, Any], answer: str, grave: bool) -> bool:
    """Whether a role of the route can send `answer` to a question at `asked`, as
    requestItemChange checks and marks it, and have the policy apply it. An answer that closes
    findings carries their gravest kind: other, unless the question carries unresolved findings
    (`grave`, `_unresolved_causes`), and a security or data-loss one only from an admin (the
    API's floor)."""
    for role in ROUTE:
        kinds: tuple[str | None, ...] = (None,)
        if answer in policy.CLOSING:
            grave_kinds = policy.GRAVE if role == "admin" and grave else ()
            kinds = (policy.OTHER, *grave_kinds)
        for kind in kinds:
            request = {"answer": answer, **({"kind": kind} if kind else {})}
            if policy.grants(rules, {**asked, "request": request}, answer, role):
                return True
    return False


def _decided(rules: policy.Policy, asked: Mapping[str, Any], answers: tuple[str, ...]) -> bool:
    """Whether, on a table that lists no answers, a role of the route can send a request the
    policy answers with one of `answers` (the first decision state's): the API sends the
    request's name as given, any name, and the workflow applies the policy's answer to it when
    the decision state has it."""
    names = {r["request"] for r in rules.rules if "request" in r} | set(answers)
    names.add("\x00")  # a name no rule names: what a rule that matches no request name answers
    for role in ROUTE:
        for name in names:
            decided = rules.decide({**asked, "request": {"answer": name, "by": {"role": role}}})
            if decided is not None and decided["answer"] in answers:
                return True
    return False


def _unanswered(
    conn: Conn, workspace: str, kind: str, record: Mapping[str, Any], project: str | None
) -> list[str]:
    """Why adopting a checked `record` of `kind` in a scope would leave a person-owned state
    with nobody to answer it, with the scope's other definition (`unanswerable`): the project's,
    or for the workspace its own and every project's that inherits the workspace's `kind`.
    Nothing stored is checked again."""
    other = DECISION_POLICY if kind == STATE_TABLE else STATE_TABLE
    scopes: list[str | None] = [project]
    if project is None:
        with conn.cursor() as cursor:
            ids = cursor.execute(
                "SELECT id FROM sortyard.project WHERE workspace_id = %s ORDER BY id",
                (workspace,),
            ).fetchall()
        scopes += [p for (p,) in ids if latest(conn, workspace, kind, p) is None]
    if kind == STATE_TABLE:
        # The workflow reads the table as it is stored: its states in the order Postgres keeps
        # a jsonb object's keys, not the text's, and puts a request to the first decision state.
        with conn.cursor() as cursor:
            stored = cursor.execute("SELECT %s::jsonb", (Jsonb(dict(record)),)).fetchone()
        assert stored is not None
        record = stored[0]
    found: list[str] = []
    for scope in scopes:
        paired = resolve(conn, workspace, other, scope)
        if kind == STATE_TABLE:
            errors = unanswerable(states.from_record(record), policy_of(paired))
        else:
            errors = unanswerable(table_of(paired), policy.from_record(record))
        where = (
            f" (with project {scope}'s {other})" if scope is not None and project is None else ""
        )
        found += [f"{e}{where}" for e in errors if f"{e}{where}" not in found]
    return found


def table_of(definition: Definition) -> states.StateTable:
    """The state table a stored or default definition holds, from its checked record."""
    assert definition.kind == STATE_TABLE
    return states.from_record(definition.record)


def policy_of(definition: Definition) -> policy.Policy:
    assert definition.kind == DECISION_POLICY
    return policy.from_record(definition.record)
