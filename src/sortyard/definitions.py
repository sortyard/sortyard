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
import json
import os
import pathlib
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from sortyard.api import store
from sortyard.api.store import Conn, Doc
from sortyard.kernel import asks, capabilities, item, policy, states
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


def answerable(
    table: states.StateTable, rules: policy.Policy, offering_name: str | None = None
) -> list[str]:
    """Every person-owned state of `table` (owner "person", such as escalated) where `rules` let
    no role an ask goes to (`sortyard.kernel.asks.ROUTE`) answer a request (P4, plan item D2):
    an item there would wait on a person nobody can move it with.

    A request counts only as requestItemChange sends it and the workflow applies it. On a table
    whose decision state lists the answers a person may give (D3), the request is checked: its
    answer is one the table offers for some cause, it carries `via` = answers and, for an answer
    that closes findings, the gravest kind of those (security and data-loss only from an admin,
    whom the grave floor alone lets close one), and the policy must give that very answer. On a
    table that lists none (one before D3) the request is unchecked, carrying neither: it names
    any answer, and the policy's answer counts when the decision state can apply it. Either way an
    answer counts only when it moves the item: not one to @origin, which returns a request to the
    stay it interrupted, nor one to the state itself.

    The API offers the answers of the decision state the stored record puts first: JSONB key
    order, `offering_name` as the database orders it (it compares keys in its own encoding),
    else the shorter key first then by UTF-8 bytes. The workflow applies a request at the first
    of the table as its payload hands it over (keys sorted): with more than one decision state
    these can differ, so an answer counts when the API's state offers it and the workflow's
    state moves the item with it."""
    deciding = [n for n, s in table.states.items() if s.decision]
    if not deciding:
        return [n for n, s in table.states.items() if s.owner == item.PERSON_OWNER]
    if offering_name is None or offering_name not in deciding:
        offering_name = min(deciding, key=_jsonb_key)
    offering = table.states[offering_name]
    applying = table.states[min(deciding)]

    def answered(at: str, role: str) -> bool:
        def moves(answer: str | None) -> bool:
            # @origin sends a request back to the stay it interrupted: the item stays there.
            target = applying.next.get(answer) if answer is not None else None
            return target is not None and target not in (states.ORIGIN, at)

        if offering.answers:
            offered = sorted({a for words in offering.answers.values() for a in words})
            for answer in offered:
                grave = policy.GRAVE if role == "admin" else ()
                kinds = (policy.OTHER, *grave) if answer in policy.CLOSING else (None,)
                for kind in kinds:
                    given = policy.decide_request(rules, at, answer, role, policy.CHECKED, kind)
                    if given == answer and moves(answer):
                        return True
            return False
        # Unchecked: any word may be sent as the answer, so try each a rule names and one none
        # does (which only a rule without `request` matches).
        sent = [*sorted({r["request"] for r in rules.rules if "request" in r}), ""]
        return any(moves(policy.decide_request(rules, at, word, role, None, None)) for word in sent)

    return [
        name
        for name, state in table.states.items()
        if state.owner == item.PERSON_OWNER and not any(answered(name, role) for role in asks.ROUTE)
    ]


def _jsonb_key(name: str) -> tuple[int, bytes]:
    """The order JSONB keeps an object's keys in: by length in bytes, then bytewise."""
    raw = name.encode()
    return len(raw), raw


def _first_in_jsonb(conn: Conn, table: states.StateTable) -> str | None:
    """The decision state the API reads first from the stored table: the database's own JSONB
    key order, which follows its encoding, not Python's."""
    deciding = {n: None for n, s in table.states.items() if s.decision}
    if not deciding:
        return None
    try:
        # A savepoint: a key the database's encoding cannot hold fails the cast, and that must
        # not abort the adoption's transaction before its own checks answer (the table could
        # not be stored there anyway, so the fallback order serves).
        with conn.transaction():
            row = conn.execute(
                "SELECT k FROM jsonb_object_keys(%s::jsonb) WITH ORDINALITY AS t(k, n) "
                "ORDER BY n LIMIT 1",
                (json.dumps(deciding),),
            ).fetchone()
    except psycopg.DataError:
        return None
    return str(row[0]) if row is not None else None


def _nobody(names: list[str], where: str) -> list[str]:
    roles = " or ".join(asks.ROUTE)
    return [
        f"state {name!r}: owned by a person, and the decision policy lets no role it is asked of "
        f"({roles}) answer a request there{where}; an item escalated there could not be moved"
        for name in names
    ]


def unanswered(
    conn: Conn, workspace: str, kind: str, record: Mapping[str, Any], project: str | None
) -> list[str]:
    """Why adopting `record` as `kind` in a scope would leave a person-owned state nobody on the
    ask's route can answer, with the scope's other definition (P4): a table is checked against
    the scope's resolved decision policy, a policy against its resolved state table. A
    workspace's adoption is checked for every project of the workspace that inherits it (has no
    version of `kind` of its own) too. Nothing stored or pinned is checked again."""
    other = DECISION_POLICY if kind == STATE_TABLE else STATE_TABLE

    def pair(against: Definition) -> list[str]:
        if kind == STATE_TABLE:
            table, rules = states.from_record(record), policy_of(against)
        else:
            table, rules = table_of(against), policy.from_record(record)
        return answerable(table, rules, _first_in_jsonb(conn, table))

    named = pair(resolve(conn, workspace, other, project))
    errors = _nobody(named, "")
    if project is not None:
        return errors
    rows = conn.execute(
        "SELECT id FROM sortyard.project WHERE workspace_id = %s ORDER BY id", (workspace,)
    ).fetchall()
    for (pid,) in rows:
        if latest(conn, workspace, kind, pid) is not None:
            continue  # the project's own version applies to it, not the workspace's
        names = [n for n in pair(resolve(conn, workspace, other, pid)) if n not in named]
        errors += _nobody(names, f" under project {pid!r}'s {other}")
    return errors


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
    if kind in KINDS:
        # A table and a policy are checked as a pair, a workspace's against its projects too:
        # one lock for the workspace's tables and policies, so two adoptions that each pass
        # against the other's old version cannot both be stored.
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
        return current, False  # the same request again: one adoption, checked when it was made
    if kind in KINDS and follow is None:
        errors = unanswered(conn, workspace, kind, record, project)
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


def table_of(definition: Definition) -> states.StateTable:
    """The state table a stored or default definition holds, from its checked record."""
    assert definition.kind == STATE_TABLE
    return states.from_record(definition.record)


def policy_of(definition: Definition) -> policy.Policy:
    assert definition.kind == DECISION_POLICY
    return policy.from_record(definition.record)
