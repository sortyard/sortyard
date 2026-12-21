"""sortyard-exit-report: the phase 1 exit test, read from the ledger (SY-V3-PHASE1-EXIT).

HARNESS-V3 section 6 ends phase 1 when one item goes from admitted to merged with no hand
action, and then ten in a row. This command reads that from the ledger of one project over a
time window and asserts nothing: for each item that ended in the window it prints the admitted
and ended times and every transition with its owner and cause, says whether any transition
came from a request, and prints the longest run of consecutive merged items with no request
and no operator action.

What counts as a hand (the build team's reading of "no hand action"; no owner words say more):

- **A request.** A transition whose cause is `request` or that carries one, and the decision
  that answers it (its question's cause is `request`). A request is the one way a person moves
  an item: after admission, `requestItemChange` is the only operation that writes to one.
- **An operator action.** An Event whose actor is neither the system nor a service account
  (the worker's push and report on a run are the workflow's), or an entry of the audit log
  by which a person acted on the item after admitting it (a request the workflow never put to
  a decision included). Admitting the item is how it starts, not a hand.

What is not a hand: fix rounds, passed limits, decisions answered by the policy, the item or
the table, and a wait on a capability gap that closed without a person.

The run: items in the order they ended (merged, or ended without merging, as a withdrawn
item does). A merged item with no hand adds one; any other item that ended restarts the count
at zero, so a run is never counted across an item that needed a hand. An item that ended
without merging breaks the run even with no person involved: the build team's reading of "ten
in a row" (admitted to merged), stricter than "an item that needed a hand". Items still open are
listed by count and do not touch the run.

  sortyard-exit-report --workspace WS --project P --since ISO [--until ISO] [--json]

The database is the one the services use (SORTYARD_DATABASE_HOST, _PORT, _NAME, _USER,
_PASSWORD); with no SORTYARD_DATABASE_HOST, the standard libpq variables. The session is
read-only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg

Conn = psycopg.Connection[Any]

# Items, their events and the audit entries of a person's acts on them, read in one statement:
# one snapshot (even under READ COMMITTED), so an item admitted, or an act recorded, between
# separate reads can never leave an event or an entry without its item, or an event without
# its audit entry.
#
# A person's acts on an item after admitting it: a request, or any act on the item but its
# creation or a read. Admission audits ("create", "item"); a request audits ("create",
# "item_request") with the item in `after`; a protected read (two-party audit, sortyard#268)
# audits ("read", "item"), which changes nothing on the item and is no hand. A service
# account's act on the item's run (the worker's push and report, SY-DEC-028 (4).1) is the
# workflow's, not a person's: no hand.
_LEDGER = (
    "WITH items AS ("
    "  SELECT id, state, state_kind, position FROM sortyard.item"
    "  WHERE workspace_id = %(ws)s AND project_id = %(project)s),"
    " ids AS (SELECT coalesce(array_agg(id), ARRAY[]::text[]) AS ids FROM items)"
    " SELECT"
    "  (SELECT coalesce(jsonb_agg(jsonb_build_array(id, state, state_kind) ORDER BY position),"
    "   '[]'::jsonb) FROM items),"
    "  (SELECT coalesce(jsonb_agg(jsonb_build_array(e.object_id, e.seq, e.doc) ORDER BY e.seq),"
    "   '[]'::jsonb) FROM sortyard.event AS e JOIN items AS i ON i.id = e.object_id"
    "   WHERE e.workspace_id = %(ws)s AND e.object_kind = 'item'),"
    "  (SELECT coalesce(jsonb_agg(a.doc ORDER BY a.recorded_at, a.id), '[]'::jsonb)"
    "   FROM sortyard.audit_log AS a, ids WHERE a.workspace_id = %(ws)s AND ("
    "    (a.doc->'object'->>'kind' = 'item_request' AND a.doc->'after'->>'item_id' = ANY(ids.ids))"
    "    OR (a.doc->'object'->>'kind' = 'item' AND a.doc->'object'->>'id' = ANY(ids.ids)"
    "        AND a.doc->>'action' NOT IN ('create', 'read')))"
    "   AND coalesce(a.doc->'actor'->>'kind', '') NOT IN ('agent', 'system'))"
)


def _requested(facts: Mapping[str, Any]) -> bool:
    decision = facts.get("decision")
    question = decision.get("question") if isinstance(decision, Mapping) else None
    return (
        facts.get("cause") == "request"
        or facts.get("request") is not None
        or (isinstance(question, Mapping) and question.get("cause") == "request")
    )


def _transition(event: Mapping[str, Any]) -> dict[str, Any]:
    facts = event.get("facts") or {}
    move = event.get("transition") or {}
    decision = facts.get("decision")
    actor = event.get("actor") or {}
    return {
        "ts": event["ts"],
        "from": move.get("from"),
        "to": move.get("to"),
        "owner": facts.get("owner"),
        "cause": facts.get("cause"),
        "outcome": facts.get("outcome"),
        "decided_by": decision.get("source") if isinstance(decision, Mapping) else None,
        "lifecycle": (facts.get("lifecycle") or {}).get("kind"),
        "requested": _requested(facts),
        "transition": move.get("name"),
        # A service account (the worker's push and report on the item's run) is no person, and
        # admitting the item (its `admit` Event) is how it starts, not a hand.
        "operator": actor.get("kind") not in ("system", "agent") and move.get("name") != "admit",
        # A review of a fix's diff: the places of the findings sent to the fix it found
        # answered and unanswered (rule fix-diff-review; recorded, neither holds the merge).
        "fix_diff": facts.get("fix_diff") if isinstance(facts.get("fix_diff"), Mapping) else None,
    }


def _hand_of(entry: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """The item an audit entry acted on, and the entry as the report shows it."""
    obj = entry.get("object") or {}
    after = entry.get("after") or {}
    item = after.get("item_id") if obj.get("kind") == "item_request" else obj.get("id")
    actor = entry.get("actor") or {}
    shown = {
        "ts": entry.get("ts"),
        "action": f"{entry.get('action')} {obj.get('kind')}",
        "by": actor.get("id"),
        "reason": entry.get("reason"),
        "id": obj.get("id"),
        "audit_id": entry.get("id"),
    }
    if obj.get("kind") == "item_request":
        shown["answer"] = after.get("answer")
    return str(item), shown


def hands_of(
    transitions: Sequence[Mapping[str, Any]], operator_acts: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """Each hand on one item, in time order: the one definition of a hand, shared by this
    report and the API's getProjectHandActions, so the two never disagree.

    A request is one hand where it is put (a transition whose cause is `request` or that
    carries one); the decision that answers it is the same hand. An audit entry of a request
    the ledger already carries (same id) is that hand too. Any other act of a person on the
    item after admission (an audit entry, a transition by a person) is one hand each.

    One act is one hand however many records it left: an audit entry a transition references
    (`refs` "audit-log:<id>", as every mutation's paper trail writes the pair) is that
    transition's own record, and the transition alone says whether it is a hand.

    One person's request is one hand whatever records it leaves (lead, 2026-12-21): each hand
    is keyed on its request id where one exists (the transition that carries the request, the
    request's audit entry, the input amendment a change-spec, re-scope or relink writes as its
    `answer`), and otherwise on its own Event or audit entry id (a pipeline-recovery act
    recorded only as an item Event counts once, whatever its transition is named). An
    amendment written before it named its request is that request's only when it is
    identifiably its input write (`_legacy_request`); any other `answer` Event is a hand."""
    found: dict[tuple[str, str], dict[str, Any]] = {}
    recorded: set[str] = set()
    # A request whose answer brings an input, by its audit entry: the request an amendment
    # recorded before it named one (no `request_id`) may be. One amendment that names its
    # request, or was matched to it, claims it.
    unclaimed = [
        act
        for act in operator_acts
        if act.get("action") == "create item_request"
        and act.get("id")
        and act.get("answer") in INPUT_ANSWERS
    ]
    claimed = {
        str((move.get("_facts") or {}).get("request_id"))
        for move in transitions
        if move.get("transition") == "answer" and (move.get("_facts") or {}).get("request_id")
    }
    unclaimed = [act for act in unclaimed if str(act["id"]) not in claimed]
    for move in transitions:
        for ref in move.get("_refs") or ():
            if isinstance(ref, str) and ref.startswith("audit-log:"):
                recorded.add(ref.removeprefix("audit-log:"))

    def put(key: tuple[str, str], hand: dict[str, Any]) -> None:
        if key not in found or _moment(str(hand["ts"])) < _moment(str(found[key]["ts"])):
            found[key] = hand

    for n, move in enumerate(transitions):
        facts = move.get("_facts") or {}
        own = str(move.get("_id") or f"seq:{move.get('_seq', n)}")
        request = facts.get("request")
        if facts.get("cause") == "request" or request is not None:
            rid = request.get("id") if isinstance(request, Mapping) else None
            key = ("request", str(rid)) if rid else ("event", own)
            put(key, {"ts": move["ts"], "kind": "request", "id": rid})
        elif move.get("transition") == "answer" and move["operator"]:
            # The input a request brought (requestItemChange writes it in the request's own
            # transaction, with the request's audit entry): that request's record, never a
            # hand of its own. One written before it named its request is that request only
            # when it is identifiably its amendment (`_legacy_request`): the request's audit
            # entry counts it. Any other `answer` Event is a hand by its own Event id.
            rid = facts.get("request_id")
            if rid:
                put(("request", str(rid)), {"ts": move["ts"], "kind": "request", "id": rid})
            else:
                matched = _legacy_request(move, facts, unclaimed)
                if matched is not None:
                    unclaimed.remove(matched)
                else:
                    put(("event", own), {"ts": move["ts"], "kind": "operator", "id": None})
        elif move["operator"] and not move["requested"]:
            put(("event", own), {"ts": move["ts"], "kind": "operator", "id": None})
    for act in operator_acts:
        if act.get("audit_id") in recorded:
            continue
        if act.get("action") == "create item_request" and act.get("id"):
            put(
                ("request", str(act["id"])),
                {"ts": act["ts"], "kind": "request", "id": act.get("id")},
            )
        else:
            own = str(act.get("audit_id") or f"act:{len(found)}")
            put(("audit", own), {"ts": act["ts"], "kind": "operator", "id": act.get("id")})
    return sorted(found.values(), key=lambda hand: _moment(str(hand["ts"])))


#: The answers whose request brings an input amendment (requestItemChange's ANSWER_INPUTS):
#: the requests an `answer` Event written before it named its request can belong to.
INPUT_ANSWERS = frozenset({"change-spec", "re-scope", "relink"})

#: How far apart the amendment and its request's audit entry can be recorded: the two are
#: written in one transaction, a moment apart.
_SAME_ACT = timedelta(minutes=1)


def _legacy_request(
    move: Mapping[str, Any], facts: Mapping[str, Any], requests: Sequence[Mapping[str, Any]]
) -> Mapping[str, Any] | None:
    """The request an `answer` Event that names none was written for, when it identifiably is
    one's input amendment: it records an input version (`changed`, `version`), and a request
    on the same item that brings an input, not yet claimed, carries the same reason and was
    audited within a moment of it (the nearest such). None otherwise: then it is no request's
    record and counts as a hand of its own."""
    if "version" not in facts or "changed" not in facts:
        return None
    at = _moment(str(move["ts"]))
    near = [
        act
        for act in requests
        if act.get("reason") == facts.get("reason")
        and abs(_moment(str(act["ts"])) - at) <= _SAME_ACT
    ]
    return min(near, key=lambda act: abs(_moment(str(act["ts"])) - at), default=None)


def _moment(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def report(
    conn: Conn, workspace: str, project: str, since: datetime, until: datetime
) -> dict[str, Any]:
    """The exit report of `project` for the items that ended in [since, until)."""
    row = conn.execute(_LEDGER, {"ws": workspace, "project": project}).fetchone()
    assert row is not None
    items, all_events, entries = row
    events: dict[str, list[tuple[int, dict[str, Any]]]] = {row[0]: [] for row in items}
    for item, seq, doc in all_events:
        if (doc.get("actor") or {}).get("kind") == "agent":
            continue  # a service account's act on a run (the worker's push, report): no move
        if item in events:
            events[item].append((int(seq), doc))
    hands: dict[str, list[dict[str, Any]]] = {item: [] for item in events}
    for entry in entries:
        item, shown = _hand_of(entry)
        if item in hands:
            hands[item].append(shown)

    ended: list[dict[str, Any]] = []
    still_open = 0
    for item, state, kind in items:
        history = events[item]
        if kind != "terminal" or not history:
            still_open += 1
            continue
        # The item ended with its last move of state (a transition carrying its lifecycle); a
        # person's act recorded on it after that (an amendment, say) is a hand, not its end.
        last_seq, last = next(
            (
                (seq, doc)
                for seq, doc in reversed(history)
                if (doc.get("facts") or {}).get("lifecycle")
            ),
            history[-1],
        )
        ended_at = _moment(last["ts"])
        if not since <= ended_at < until:
            continue
        transitions = [_transition(doc) for _, doc in history]
        hands_on = hands_of(
            [
                {
                    **move,
                    "_facts": doc.get("facts") or {},
                    "_refs": doc.get("refs") or [],
                    "_id": doc.get("id"),
                    "_seq": seq,
                }
                for move, (seq, doc) in zip(transitions, history, strict=True)
            ],
            hands[item],
        )
        requested = any(move["requested"] for move in transitions)
        operator = bool(hands[item]) or any(move["operator"] for move in transitions)
        merged = _transition(last)["lifecycle"] == "merged"
        ended.append(
            {
                "item": item,
                "state": state,
                "merged": merged,
                "admitted_at": transitions[0]["ts"],
                "ended_at": last["ts"],
                "requested": requested,
                "operator_action": operator,
                "hands_off": merged and not requested and not operator,
                "transitions": transitions,
                "operator_acts": hands[item],
                "hands": hands_on,
                "fix_diff": next(
                    (move["fix_diff"] for move in reversed(transitions) if move["fix_diff"]), None
                ),
                "_order": (ended_at, last_seq),
            }
        )
    ended.sort(key=lambda entry: entry.pop("_order"))

    best: list[str] = []
    current: list[str] = []
    for entry in ended:
        current = [*current, entry["item"]] if entry["hands_off"] else []
        if len(current) > len(best):
            best = current
    return {
        "workspace": workspace,
        "project": project,
        "since": since.isoformat(),
        "until": until.isoformat(),
        "items": ended,
        "still_open": still_open,
        "hand_count": sum(len(entry["hands"]) for entry in ended),
        "longest_hands_off_run": {"length": len(best), "items": best},
    }


def hand_actions(
    conn: Conn, workspace: str, project: str, since: datetime, until: datetime
) -> dict[str, Any]:
    """Hand actions per item that ended in [since, until) and the totals, read through
    `report`: merged items, hands (on every item that ended in the window, merged or not) and
    hands per merged item."""
    found = report(conn, workspace, project, since, until)
    items = [
        {
            "item_id": entry["item"],
            "state": entry["state"],
            "merged": entry["merged"],
            "ended_at": entry["ended_at"],
            "hand_count": len(entry["hands"]),
            "hands": [{"ts": hand["ts"], "kind": hand["kind"]} for hand in entry["hands"]],
        }
        for entry in found["items"]
    ]
    merged = sum(1 for item in items if item["merged"])
    total = found["hand_count"]
    return {
        "project_id": project,
        "since": found["since"],
        "until": found["until"],
        "items": items,
        "totals": {
            "merged": merged,
            "hands": total,
            "hands_per_merged_item": round(total / merged, 4) if merged else None,
        },
    }


def render(found: Mapping[str, Any]) -> str:
    """The report as text, one block per item that ended in the window."""
    lines = [
        f"exit report: workspace {found['workspace']}, project {found['project']},"
        f" ended in [{found['since']}, {found['until']})",
        "",
    ]
    for entry in found["items"]:
        verdict = "hands-off" if entry["hands_off"] else "needed a hand"
        if not entry["merged"]:
            verdict = f"ended {entry['state']} without merging (breaks the run)"
        lines += [
            f"{entry['item']}: {verdict}",
            f"  admitted {entry['admitted_at']}",
            f"  {'merged' if entry['merged'] else 'ended':<8} {entry['ended_at']}",
            f"  from a request: {'yes' if entry['requested'] else 'no'};"
            f" operator action: {'yes' if entry['operator_action'] else 'no'}",
            "  transitions (ts  from -> to  owner  cause):",
        ]
        for move in entry["transitions"]:
            notes = [
                note
                for note in (
                    move["outcome"] and f"outcome {move['outcome']}",
                    move["decided_by"] and f"decided by {move['decided_by']}",
                    move["requested"] and "REQUEST",
                    move["operator"] and "OPERATOR",
                )
                if note
            ]
            lines.append(
                f"    {move['ts']}  {move['from'] or '-'} -> {move['to']}"
                f"  {move['owner'] or '-'}  {move['cause']}"
                + (f"  [{', '.join(notes)}]" if notes else "")
            )
        if fixed := entry.get("fix_diff"):
            lines.append(
                f"  fix-diff review: {len(fixed.get('answered') or [])} of"
                f" {fixed.get('earlier')} findings sent to the fix answered; unanswered (by"
                f" place): {fixed.get('unanswered') or 'none'}"
            )
        for act in entry["operator_acts"]:
            lines.append(f"  operator act: {act['ts']} {act['action']} by {act['by']}")
        lines.append("")
    run = found["longest_hands_off_run"]
    merged = [entry for entry in found["items"] if entry["merged"]]
    lines += [
        f"merged: {len(merged)}; hands-off: {sum(e['hands_off'] for e in merged)};"
        f" ended without merging: {len(found['items']) - len(merged)};"
        f" still open: {found['still_open']}; hands: {found.get('hand_count', 0)}",
        f"longest run of merged items with no request and no operator action: {run['length']}"
        + (f" ({', '.join(run['items'])})" if run["items"] else ""),
    ]
    return "\n".join(lines) + "\n"


def _connect() -> Conn:
    env = os.environ
    if env.get("SORTYARD_DATABASE_HOST"):
        conn = psycopg.connect(
            host=env["SORTYARD_DATABASE_HOST"],
            port=env.get("SORTYARD_DATABASE_PORT", "5432"),
            dbname=env["SORTYARD_DATABASE_NAME"],
            user=env["SORTYARD_DATABASE_USER"],
            password=env["SORTYARD_DATABASE_PASSWORD"],
        )
    else:
        conn = psycopg.connect("")
    return conn


_INSTANT = re.compile(
    r"(?P<base>\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}:\d{2})(?:\.(?P<frac>\d+))?"
    r"(?P<offset>[Zz]|[+-]\d{2}:\d{2})"
)


def cutoff(value: str) -> datetime:
    """A window bound (RFC 3339 date-time with its offset) as a UTC instant at the ledger's
    precision (microseconds). A bound finer than that is rounded up to the next microsecond:
    for times recorded in microseconds, `ts >= b` and `ts < b` then hold exactly as for the
    bound given, so the window [since, until) stays half-open. ValueError for anything else,
    an instant out of range included."""
    found = _INSTANT.fullmatch(value)
    if found is None:
        raise ValueError(f"not a date-time with its offset: {value!r}")
    frac = found["frac"] or ""
    offset = "+00:00" if found["offset"] in ("Z", "z") else found["offset"]
    try:
        moment = datetime.fromisoformat(f"{found['base'].replace('t', 'T')}{offset}")
        moment = moment.astimezone(UTC)
        micro = int((frac + "000000")[:6])
        moment = moment.replace(microsecond=micro)
        if frac[6:].strip("0"):
            moment += timedelta(microseconds=1)
    except (ValueError, OverflowError) as error:
        raise ValueError(f"not a date-time in range: {value!r}") from error
    return moment


def _when(value: str) -> datetime:
    try:
        return cutoff(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def main(argv: Sequence[str] | None = None, connect: Callable[[], Conn] = _connect) -> int:
    parser = argparse.ArgumentParser(
        prog="sortyard-exit-report", description=__doc__.split("\n")[0]
    )
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--since", required=True, type=_when, help="ISO time with its offset")
    parser.add_argument("--until", type=_when, help="ISO time with its offset (default: now)")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)
    until = args.until or datetime.now(UTC)
    with connect() as conn:
        conn.read_only = True
        found = report(conn, args.workspace, args.project, args.since, until)
    sys.stdout.write(json.dumps(found, indent=2) + "\n" if args.json else render(found))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
