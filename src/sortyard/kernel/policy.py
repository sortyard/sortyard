"""The decision policy: a small data file the decision step consults (HARNESS-V3 3.1).

`load` reads the rules (`decision_policy.toml`, shipped next to the state table, shows the
format) and refuses a file it cannot read in full. `Policy.decide` is the item workflow's
decision step: the first rule that matches the question answers it; when none does it returns
nothing, and the item's default, then the table's, apply. A rule may match a request's answer
(`request`) and its sender's role (`role`), and the gravest kind of the findings the answer
would close (`kind`: security, data-loss or other, which requestItemChange works out and puts on
the request).

D3 (SY-DEC-040's I117 amendment, P5): the answers a person may give a question are the table's
(`answers` on its decision state, by `cause_of` the question); `grants` is whether this policy
applies one for a role, which requestItemChange asks before it accepts a request, so an answer
the policy would not apply is refused when it is sent, never accepted and dropped. `detail` is
what the item takes on with a person's answer (the head it goes on from, the findings it closes,
a person's direction for the fix).
"""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from importlib import resources
from typing import Any

from sortyard.kernel.states import (
    ADD_TO_SET_REQUEST,
    UNAGREED,
    UNKNOWN_NEED,
    StateTable,
    request_decision,
)

MATCH_KEYS = ("state", "cause", "outcome", "action", "request", "role", "kind", "via")
#: What a request checked by requestItemChange against the item's question carries as `via`
#: (D3). The rules for a person's answers match it, so an item whose table lists no answers
#: (one admitted before them, deciding by the deployment's policy) is decided as it was.
CHECKED = "answers"
#: The roles a request may be sent with (sortyard.api.permissions: requestItemChange).
ROLES = ("operator", "admin")
#: The finding kinds whose waiver the policy may keep from a role (`kind`), and the value for any
#: other finding.
GRAVE, OTHER = ("security", "data-loss"), "other"
#: The answers that close the findings of an unresolved question, and the ones that send the item
#: to a fix with a person's words.
CLOSING = ("waive", "defer", "accept-out-of-scope")
#: The rule a review of a fix's diff is held for a person under (I112/I117, 2026-12-08), as the
#: held review's detail names it (`rule`): a closing answer to it accepts the head as reviewed.
FIX_DIFF_RULE = "fix-diff-review"
#: The rule a review of a fix's diff that approved is held under when the scope growth reported
#: to it is not all accepted (sy-repeat-finding-redesign, CASE 2), as its detail names it. A
#: person's closing answer to it is the explicit acceptance the rule asks for
#: (sy-scope-waive-carries-to-merge): the growth reported up to it is accepted, and the head the
#: review approved is approved for merging.
SCOPE_GROWTH_RULE = "scope-growth"
#: The rules a held review's closing answer closes by its stay (`closes_held`).
HELD_RULES = (FIX_DIFF_RULE, SCOPE_GROWTH_RULE)
#: The closing answers that accept a scope-growth stop's growth (sy-scope-waive-carries-to-merge):
#: a defer there keeps its earlier behaviour (no findings closed, no follow-up admitted).
SCOPE_ACCEPTING = ("waive", "accept-out-of-scope")
#: A need the lane file does not declare, to be added to it (G3): the item waits on a gap item
#: naming the lane-file change, for the lane's resolver. Nothing is adopted: dependency sets come
#: from the lane capability file only (audit S2), so only that change, reviewed, adds the need.
ADD_TO_SET = "add-to-set"
DIRECTING = ("continue", "choose", "direct", "change-spec", "re-scope")
#: The longest reason a directing answer carries (sy-direction-no-silent-cut): a person's words
#: reach the agent whole up to it, and requestItemChange refuses a longer one (422), never cuts it.
DIRECTION_LIMIT = 8000
#: Where a person's answer to an unagreed design (SY-DEC-046) sends it, as its decision records.
REDESIGN = {
    "continue": "design-review again, of the same design",
    "direct": "designing again, with the person's words as direction; the rounds start again",
}
#: The answer that starts the item's branch again from its base.
RESTART = "restart"
_RULE_KEYS = frozenset({*MATCH_KEYS, "answer", "reverse"})
#: The answer that asks for the item's checks again (sortyard.kernel.item.RECHECK).
RECHECK = "recheck"
#: A review of a fix's diff that held an earlier finding for a person (rule fix-diff-review), and
#: a fixer's answer that the failing check is not the change's: hiccups of the factory, which a
#: person clears by intervening (a new head pushed, a run re-run), not decisions of the work.
UNANSWERED_AFTER_FIX, UNRELATED_FAILURE = "unanswered-after-fix", "unrelated-failure"
#: Who must act on an open ask (listProjectAsks `acting`), by its question's cause.
NEEDS_INTERVENTION, PERSON_MUST_ANSWER = "needs-intervention", "person-must-answer"
INTERVENING = (UNANSWERED_AFTER_FIX, UNRELATED_FAILURE)
#: What a granted recheck of an unanswered-after-fix question puts on the stays it leads to (the
#: checks, a review the checks send it to, the checks again after a `moved`), until a full
#: verdict is taken or the recheck ends at a decision: the head the held review saw, and that
#: the review of a new head is a full review of the whole change (R9), never a fix-diff one.
RECHECK_HELD, FULL_REVIEW = "recheck_held", "full_review"
#: The outcomes no policy answers (R9, review-result-lost-on-repack): a review whose whole result
#: could not be read (`result-unreadable`: not from the termination message even as its digest,
#: nor back from the kept log by it). Its findings are not in hand, so any answer that sends the
#: item on (a direct to a fix, a resume) would go on without them: a person decides, before any
#: policy rule is read, as the table never answers it either (not-by-table).
PERSON_ONLY = ("result-unreadable",)
#: The mark the lane puts on such a result's outcome whatever name the item's pinned table takes
#: it by (`result-unreadable`, or a table before it: `unanswered-after-fix`, else `unrunnable`):
#: a question whose detail carries it is a person's, as a PERSON_ONLY outcome is. Only the lane
#: sets it (sortyard.lane.worker._unreadable), never copied from what a Job wrote.
PERSON_ONLY_MARK = "person_only"


#: The key a restart of a command carries when a person asks for it to start without the results of
#: the try before (sy-command-restart-from-results): on the request, and on the stay it leads to.
FRESH = "fresh"


def person_only(question: Mapping[str, Any]) -> bool:
    """Whether a decision's question is one no policy, item default or table answers: a
    PERSON_ONLY outcome, or any outcome the lane marked PERSON_ONLY_MARK (R9)."""
    if question.get("cause") != "outcome":
        return False
    detail = question.get("detail")
    marked = isinstance(detail, Mapping) and detail.get(PERSON_ONLY_MARK) is True
    return marked or question.get("outcome") in PERSON_ONLY


#: How a person reverses the escalation of a person-only outcome.
PERSON_ONLY_REVERSE = (
    "A person reads the review's whole result from its kept log and sends the item a decision"
    " request."
)


@dataclass(frozen=True)
class Policy:
    rules: tuple[Mapping[str, str], ...] = ()

    def decide(self, question: Mapping[str, Any]) -> dict[str, str] | None:
        if person_only(question):
            # A person-only outcome (PERSON_ONLY, or marked PERSON_ONLY_MARK): escalated before
            # any rule is read, whatever the rules say. A person's request on it is a request,
            # never this question.
            return {"answer": "escalate", "reverse": PERSON_ONLY_REVERSE}
        request = question.get("request")
        request = request if isinstance(request, Mapping) else {}
        by = request.get("by")
        role = by.get("role") if isinstance(by, Mapping) else None
        kind, via = request.get("kind"), request.get("via")
        asked = {
            **question,
            "request": request.get("answer"),
            "role": role,
            "kind": kind,
            "via": via,
        }
        for rule in self.rules:
            if all(asked.get(key) == rule[key] for key in MATCH_KEYS if key in rule):
                return {"answer": rule["answer"], "reverse": rule["reverse"]}
        return None


def grants(policy: Policy, question: Mapping[str, Any], answer: str, role: str) -> bool:
    """Whether the policy answers `answer` to a request for it from `role` (D3)."""
    request = question.get("request")
    request = dict(request) if isinstance(request, Mapping) else {}
    asked = {
        **question,
        "request": {**request, "answer": answer, "by": {"role": role}, "via": CHECKED},
    }
    decided = policy.decide(asked)
    return decided is not None and decided["answer"] == answer


def cause_of(question: Mapping[str, Any] | None) -> str:
    """The cause a person's question is listed by (D3): a work state's outcome (unproven,
    unresolved, no-change, stuck), no-progress, unanswered (an escalation nobody answered by its
    limit), a limit (any other limit, an owner that failed or an outcome not understood), or
    request: no question is open, and a person asks for a change of an item in work."""
    if not isinstance(question, Mapping):
        return "request"
    cause = question.get("cause")
    if cause == "outcome" and isinstance(question.get("outcome"), str):
        return str(question["outcome"])
    if cause == "no-progress":
        return "no-progress"
    if question.get("action") == "unanswered":
        return "unanswered"
    return "limit"


def offered(answers: Mapping[str, Any], cause: str, table: Any = None) -> tuple[str, ...]:
    """The answers a table's decision state lists for `cause`; a cause it does not name (an
    outcome such as unrunnable) is a limit's. With the item's pinned `table`, an
    unanswered-after-fix question takes recheck exactly when that table sends a recheck to the
    checks and their green to a review (`rechecks`): a new head is then reviewed whole. Listed
    or not, it is never offered there when the decision a request is put to sends it elsewhere
    (a wait, say), nor without a pinned table to say where it goes."""
    found = tuple(answers.get(cause, answers.get("limit", ())))
    if cause == UNANSWERED_AFTER_FIX:
        found = tuple(answer for answer in found if answer != RECHECK)
        if rechecks(table):
            found += (RECHECK,)
    return found


def rechecks(table: Any) -> bool:
    """Whether a pinned state table sends a recheck to the checks whose green leads to a review,
    from the decision that handles a person's request (`states.request_decision`, the rule the
    item workflow puts every request by, whatever order a restored table's states are in): its
    `recheck` names a state whose `green` names a review state (a reviewer owns it, or the
    table marks it a review). Nothing in the table is changed for it."""
    states = getattr(table, "states", None)
    if not isinstance(table, StateTable) or not isinstance(states, Mapping):
        return False
    decider = request_decision(table)
    if decider is None:
        return False
    checks = states.get(decider.next.get(RECHECK, ""))
    review = states.get(checks.next.get("green", "")) if checks is not None else None
    return review is not None and (review.owner == "reviewer" or review.review is not None)


def acting(question: Mapping[str, Any] | None) -> str:
    """Who must act on a person's open ask, from its recorded question's cause: a factory
    hiccup (unanswered-after-fix, unrelated-failure) needs an intervention; anything else (an
    unknown need's add-to-set, re-scope or proceed, say) is a person's answer."""
    return NEEDS_INTERVENTION if cause_of(question) in INTERVENING else PERSON_MUST_ANSWER


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def detail(question: Mapping[str, Any], answer: str) -> dict[str, Any] | None:
    """What an item takes on with a person's answer, or None to keep its detail (D3).

    `question` is the decision's: a request, with the question an escalation recorded in its
    detail. An answer that closes the findings (waive, defer, accept-out-of-scope) goes on from
    the head the fix left, with what it closed and the follow-up item a defer admitted; one
    that sends the item on with a person's words (continue, choose, direct, change-spec,
    re-scope) goes on from that head too, the words as the finding to fix and the findings the
    question left open carried on (`carry`; `carry_held` for a held review of a fix's diff, a
    relink's too); restart starts the branch again from the base. Only a request
    requestItemChange checked against the item's question (`via`) takes one."""
    request = question.get("request")
    if not isinstance(request, Mapping) or request.get("via") != CHECKED:
        return None
    if answer == RESTART:  # a build from the base: the branch's work is discarded
        fresh = {FRESH: True} if request.get(FRESH) is True else {}
        return {
            "answered": {"answer": answer, "request": request.get("id")},
            "restart": True,
            **fresh,
        }
    held: Mapping[str, Any] = _mapping(question.get("detail"))
    asked: Mapping[str, Any] = _mapping(held.get("question")) or held
    was: Mapping[str, Any] = _mapping(asked.get("detail"))
    if answer == RECHECK:
        if cause_of(asked) != UNANSWERED_AFTER_FIX or not isinstance(was.get("head"), str):
            return None
        # The head the held review saw, and that a new head is reviewed whole (R9): the
        # workflow carries both through the checks, and the same head is no progress.
        return {
            "answered": {"answer": answer, "request": request.get("id")},
            RECHECK_HELD: was["head"],
            FULL_REVIEW: True,
        }
    if answer == ADD_TO_SET:  # the needs the lane file did not declare: a gap item each
        needs = [n for n in was.get("needs") or [was.get("need")] if isinstance(n, str)]
        if not needs:
            return None
        lane = was.get("lane") if isinstance(was.get("lane"), str) else "the item's lane"
        # The request named, so the gap item opened for this answer is told from any other.
        asked_by = f" (request {request['id']})" if request.get("id") is not None else ""
        why = (
            f"{ADD_TO_SET_REQUEST}{asked_by}: change the lane capability file of {lane}"
            f" to declare {', '.join(needs)} (a lane-file change for the lane's resolver;"
            " nothing is adopted)"
        )
        return {
            "answered": {"answer": answer, "request": request.get("id")},
            "need": needs[0],
            "needs": needs,
            "output": f"{why}. {request.get('reason') or ''}".strip()[:1000],
        }
    # A relink of a held review of a fix's diff (marked `carry_held`) goes to the fix with the held
    # findings, as a direct does; any other relink keeps the item's detail.
    carry_held = request.get("carry_held") is True
    if answer not in (*CLOSING, *DIRECTING) and not carry_held:
        return None
    found: dict[str, Any] = {"answered": {"answer": answer, "request": request.get("id")}}
    if isinstance(was.get("head"), str):
        found["head"] = was["head"]
    reason = str(request.get("reason") or "")
    if answer in CLOSING:
        found["closed"] = {
            "answer": answer,
            "findings": list(request.get("closes") or []),
            # The held review of a fix's diff it closes (rule fix-diff-review), by its stay.
            **({"held": request["closes_held"]} if request.get("closes_held") is not None else {}),
            **({"follow_up": request["follow_up"]} if request.get("follow_up") else {}),
        }
        return found
    # Whole (R9 spirit: what a person decided reaches the agent whole): requestItemChange refuses
    # a longer reason, so the bound only guards a request recorded before it did.
    found["finding"] = f"{answer}: {reason[:DIRECTION_LIMIT]}"
    found["direction"] = reason[:DIRECTION_LIMIT]
    if asked.get("outcome") == UNAGREED and answer in REDESIGN:
        # A design its one revision round did not agree (SY-DEC-046): the record says where the
        # answer sends it, continue to a new review of the same design, direct to the designer.
        found["redesign"] = REDESIGN[answer]
    carries = request.get("carries")
    # A re-scope of an undeclared need's question (G3) carries the findings the new scope keeps,
    # none among them too: the workflow then hands the fix none it left out.
    unknown = answer == "re-scope" and asked.get("outcome") == UNKNOWN_NEED
    if isinstance(carries, list) and (carries or unknown):
        # The findings the question left open go on with the person's words: the workflow puts
        # them back (by their places in the fix's findings), and the fix answers each again.
        found["carry"] = [n for n in carries if isinstance(n, int)]
    if carry_held:  # a person's words for a held review of a fix's diff
        found["carry_held"] = True
    if request.get("input_version") is not None:
        found["input_version"] = request["input_version"]
    return found


def errors(text: str) -> list[str]:
    """Every broken rule of a policy's text: the file's shape, then each rule on its own."""
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        return [f"the decision policy is not TOML: {error}"]
    rules = raw.get("rules", [])
    if raw.get("version") != 1 or set(raw) - {"version", "rules"} or not isinstance(rules, list):
        return ["a decision policy is {version = 1, rules = [...]}"]
    found: list[str] = []
    for rule in rules:
        if not isinstance(rule, Mapping) or set(rule) - _RULE_KEYS:
            found.append(f"a rule has only the keys {sorted(_RULE_KEYS)}: {rule!r}")
        elif not all(isinstance(value, str) and value.strip() for value in rule.values()):
            found.append(f"every value of a rule is a non-empty string: {rule!r}")
        elif not {"answer", "reverse"} <= set(rule):
            found.append(f"a rule gives an answer and how to reverse it: {rule!r}")
    return found


def load(text: str) -> Policy:
    """Load a decision policy from its TOML text, or raise `ValueError` (its first broken
    rule)."""
    found = errors(text)
    if found:
        raise ValueError(found[0])
    rules = tomllib.loads(text).get("rules", [])
    return Policy(tuple(dict(rule) for rule in rules))


def to_record(policy: Policy) -> dict[str, Any]:
    """The policy as plain JSON values: what an item pins and its decision step reads back."""
    return {"version": 1, "rules": [dict(rule) for rule in policy.rules]}


def from_record(record: Mapping[str, Any]) -> Policy:
    """A policy from `to_record`'s output. Nothing is checked: it was, when it was adopted."""
    return Policy(tuple(dict(rule) for rule in record["rules"]))


def shipped_text() -> str:
    """The text of the decision policy this package ships."""
    return resources.files("sortyard.kernel").joinpath("decision_policy.toml").read_text()


def shipped() -> Policy:
    """The policy this package ships."""
    return load(shipped_text())
