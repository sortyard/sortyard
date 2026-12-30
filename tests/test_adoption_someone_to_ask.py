"""Acceptance (sy-adopt-someone-to-ask): adopting a state table or a decision policy is refused
(422, `nobody-to-answer`) when, with the scope's other definition, a person-owned state of the
table (escalated) has a question cause that nobody on the ask route (operator, then admin) can
answer so that the item leaves it (plan items D2, P4).

An answer counts when it is not a closing one (waive, defer, accept-out-of-scope), leads to a
named state that is not person-owned or to `@fix` (never `@origin` or `@asked`), and the policy
grants it, for a request of kind other, to operator or admin. Each case goes through the
definitions API (POST .../versions), as a caller adopts.
"""

from __future__ import annotations

import json
import threading
import time
import tomllib
from collections.abc import Callable, Iterator
from typing import Any

import psycopg
import pytest

from sortyard import definitions
from sortyard.api import handlers
from sortyard.kernel import policy
from tests.api_harness import WS, Api, FakeStarts, running_api
from tests.old_tables import HELD_TEXT
from tests.pg import requires_postgres
from tests.worker_harness import LANE

pytestmark = pytest.mark.usefixtures("held_table")  # the table items under way keep (SY-DEC-049)

TABLE = HELD_TEXT  # with an `unresolved` question, as the tables items under way keep have
POLICY = policy.shipped_text()
TABLES = "/definitions/state-table"
POLICIES = "/definitions/decision-policy"
NOBODY = "nobody-to-answer"
UNANSWERED = 'unanswered = ["withdraw", "wait"]'
UNRESOLVED_LINE = next(line for line in TABLE.splitlines() if line.startswith("unresolved = ["))
assert UNANSWERED in TABLE


def policy_text(keep: Callable[[dict[str, str]], bool]) -> str:
    """The shipped policy with only the rules `keep` keeps."""
    rules = [r for r in tomllib.loads(POLICY)["rules"] if keep(r)]
    lines = ["version = 1"]
    for rule in rules:
        lines += ["", "[[rules]]", *(f"{k} = {json.dumps(v)}" for k, v in rule.items())]
    return "\n".join(lines) + "\n"


#: The shipped policy with every rule for withdraw and wait removed: unanswered has no answer.
NO_WAIT = policy_text(lambda r: not {r.get("request"), r.get("answer")} & {"withdraw", "wait"})
#: The shipped policy with every operator rule removed: the counting answers go to admin only.
ADMIN_ONLY = policy_text(lambda r: r.get("role") != "operator")
#: A policy that grants nothing at all.
NOTHING = "version = 1\nrules = []\n"
#: The shipped table, unanswered answered by recheck alone (which the shipped policy grants).
RECHECK = TABLE.replace(UNANSWERED, 'unanswered = ["recheck"]')
#: The shipped policy with every rule for recheck removed.
NO_RECHECK = policy_text(lambda r: "recheck" not in {r.get("request"), r.get("answer")})


@pytest.fixture
def api() -> Iterator[Api]:
    yield from running_api(kernel=handlers.Kernel({LANE.name: LANE}, FakeStarts()))


def adopt(
    api: Api, base: str, asked: dict[str, Any], project: str | None = None, status: int = 201
) -> Any:
    body = {**asked, **({"project_id": project} if project else {})}
    reply = api.ws("POST", f"{base}/versions", "admin", body)
    assert reply.status == status, reply.body
    return reply.body


def versions(api: Api, base: str, project: str | None = None) -> list[Any]:
    reply = api.ws(
        "GET", f"{base}/versions" + (f"?project_id={project}" if project else ""), "viewer"
    )
    assert reply.status == 200, reply.body
    found: list[Any] = reply.body["items"]
    return found


def refused(
    api: Api, base: str, text: str, cause: str, project: str | None = None
) -> dict[str, Any]:
    """Adopting `text` is refused for `cause` of escalated, and nothing is stored."""
    before = versions(api, base, project)
    body: dict[str, Any] = adopt(api, base, {"text": text}, project, status=422)
    assert body["reason_code"] == NOBODY, body
    detail = body["detail"]
    for named in ("'escalated'", f"'{cause}'", "operator", "admin"):
        assert named in detail, (named, detail)
    assert versions(api, base, project) == before
    return body


@requires_postgres
def test_case_1_the_shipped_table_and_policy_adopt_and_follow_default_is_never_refused(
    api: Api,
) -> None:
    for project in (None, "proj-a"):
        adopt(api, TABLES, {"text": TABLE}, project)
        adopt(api, POLICIES, {"text": POLICY}, project)
        adopt(api, TABLES, {"follow": "default"}, project)
        adopt(api, POLICIES, {"follow": "default"}, project)
    # A scope whose table answers unanswered by recheck alone takes a policy without wait or
    # withdraw; following the default table again then is not refused by this rule.
    adopt(api, TABLES, {"text": RECHECK}, "proj-b")
    adopt(api, POLICIES, {"text": NO_WAIT}, "proj-b")
    adopt(api, TABLES, {"follow": "default"}, "proj-b")
    # The same table adopted as a text is checked (and refused) there.
    refused(api, TABLES, TABLE, "unanswered", "proj-b")


@requires_postgres
def test_case_2_a_policy_granting_no_counting_answer_for_a_cause_is_refused(api: Api) -> None:
    refused(api, POLICIES, NO_WAIT, "unanswered")
    refused(api, POLICIES, NO_WAIT, "unanswered", "proj-a")
    assert versions(api, POLICIES) == []


@requires_postgres
def test_case_3_a_policy_granting_the_counting_answers_to_admin_only_adopts(api: Api) -> None:
    adopt(api, POLICIES, {"text": ADMIN_ONLY})
    adopt(api, POLICIES, {"text": ADMIN_ONLY}, "proj-a")
    # Granted to nobody on the route, the same answers are refused.
    refused(api, POLICIES, policy_text(lambda r: "role" not in r), "unproven", "proj-b")


@requires_postgres
def test_case_4_closing_answers_never_count(api: Api) -> None:
    waive_only = TABLE.replace(UNRESOLVED_LINE, 'unresolved = ["waive"]')
    refused(api, TABLES, waive_only, "unresolved")
    refused(api, TABLES, waive_only, "unresolved", "proj-a")


@requires_postgres
def test_case_5_origin_and_asked_answers_never_count(api: Api) -> None:
    # Both granted to operator in the scope (continue by the shipped policy, resume by a rule
    # added to it), neither counts: @asked and @origin may lead back to escalated.
    granted = POLICY + (
        '\n[[rules]]\ncause = "request"\nrequest = "resume"\nrole = "operator"\n'
        'answer = "resume"\nreverse = "Send another answer."\n'
    )
    adopt(api, POLICIES, {"text": granted})
    for answer in ("continue", "resume"):
        offered = TABLE.replace(UNANSWERED, f'unanswered = ["{answer}", "withdraw"]')
        adopt(api, TABLES, {"text": offered}, "proj-a")  # with withdraw it is answerable
        refused(api, TABLES, TABLE.replace(UNANSWERED, f'unanswered = ["{answer}"]'), "unanswered")


@requires_postgres
def test_case_6_an_answer_leading_to_a_person_owned_state_never_counts(api: Api) -> None:
    escalate = TABLE.replace(UNANSWERED, 'unanswered = ["escalate"]')
    granted = POLICY + (
        '\n[[rules]]\ncause = "request"\nrequest = "escalate"\nrole = "operator"\n'
        'answer = "escalate"\nreverse = "Send another answer."\n'
    )
    # Granted or not, an answer that leads to escalated does not count.
    adopt(api, POLICIES, {"text": granted}, "proj-a")
    refused(api, TABLES, escalate, "unanswered", "proj-a")
    refused(api, TABLES, escalate, "unanswered")


@requires_postgres
def test_case_7_a_table_with_no_person_owned_state_adopts_with_any_policy(api: Api) -> None:
    impersonal = TABLE.replace(
        '[states.escalated]\nowner = "person"', '[states.escalated]\nowner = "need"'
    )
    assert impersonal != TABLE
    adopt(api, TABLES, {"text": impersonal}, "proj-a")
    adopt(api, POLICIES, {"text": NOTHING}, "proj-a")
    # The same policy is refused where the table keeps escalated.
    refused(api, POLICIES, NOTHING, "unproven", "proj-b")


@requires_postgres
def test_case_8_a_table_with_no_answer_lists_is_not_checked(api: Api) -> None:
    start = TABLE.index("[states.decision.answers]")
    end = TABLE.index("[states.escalated]")
    unlisted = TABLE[:start] + TABLE[end:]
    adopt(api, TABLES, {"text": unlisted}, "proj-a")
    adopt(api, POLICIES, {"text": NOTHING}, "proj-a")
    adopt(api, TABLES, {"text": unlisted})
    adopt(api, POLICIES, {"text": NO_WAIT})
    assert len(versions(api, POLICIES)) == 1
    # A table that lists answers is checked against the same policy.
    refused(api, TABLES, TABLE, "unproven", "proj-a")


@requires_postgres
def test_case_9_each_adoption_is_checked_against_its_scope_and_inheriting_projects(
    api: Api,
) -> None:
    # A policy against the scope's table: proj-a's table answers unanswered by recheck.
    adopt(api, TABLES, {"text": RECHECK}, "proj-a")
    adopt(api, POLICIES, {"text": NO_WAIT}, "proj-a")
    refused(api, POLICIES, NO_WAIT, "unanswered", "proj-b")
    # A table against the scope's policy: proj-a's policy has no wait or withdraw.
    refused(api, TABLES, TABLE, "unanswered", "proj-a")
    adopt(api, TABLES, {"text": TABLE}, "proj-b")
    # A workspace's adoption against each project that inherits it: proj-a holds a policy of
    # its own (not checked); proj-b inherits the workspace's policy, with the shipped table.
    adopt(api, TABLES, {"text": RECHECK})
    body = refused(api, POLICIES, NO_WAIT, "unanswered")
    assert "'proj-b'" in body["detail"], body
    adopt(api, POLICIES, {"text": POLICY}, "proj-b")
    adopt(api, POLICIES, {"text": NO_WAIT})
    # And a workspace table against the projects that inherit the workspace's table: proj-a and
    # proj-b hold their own (not checked), so only the workspace's policy judges it.
    refused(api, TABLES, TABLE, "unanswered")


@requires_postgres
def test_case_9_a_workspace_table_is_refused_for_an_inheriting_projects_policy(api: Api) -> None:
    # proj-a inherits the workspace's table (recheck answers unanswered) and holds a policy
    # without wait or withdraw; the workspace keeps the shipped policy.
    adopt(api, TABLES, {"text": RECHECK})
    adopt(api, POLICIES, {"text": NO_WAIT}, "proj-a")
    # The shipped table passes against the workspace's policy, but not against proj-a's.
    body = refused(api, TABLES, TABLE, "unanswered")
    assert "'proj-a'" in body["detail"], body
    # Once proj-a holds a table of its own, it no longer inherits, and the table adopts.
    adopt(api, TABLES, {"text": RECHECK}, "proj-a")
    adopt(api, TABLES, {"text": TABLE})


@requires_postgres
def test_a_policy_is_checked_against_a_stored_table_in_its_authored_order(api: Api) -> None:
    # The shipped table adopted as a text: the refusal names its first cause, as authored.
    adopt(api, TABLES, {"text": TABLE}, "proj-a")
    first = next(iter(tomllib.loads(TABLE)["states"]["decision"]["answers"]))
    assert first == "unproven"
    refused(api, POLICIES, NOTHING, first, "proj-a")


@requires_postgres
def test_a_table_and_a_policy_adopted_at_once_cannot_both_pass(api: Api) -> None:
    # Each alone passes against the shipped other; together unanswered has nobody to answer.
    # The table's adoption is open (not yet committed) when the policy's request comes in: the
    # request waits for it, then is judged against it.
    replies: list[Any] = []
    with psycopg.connect(api.conninfo) as conn:
        definitions.adopt(
            conn, WS, definitions.STATE_TABLE, RECHECK, actor={"kind": "operator", "id": "op-a"}
        )
        request = threading.Thread(
            target=lambda: replies.append(
                api.ws("POST", f"{POLICIES}/versions", "admin", {"text": NO_RECHECK})
            )
        )
        request.start()
        time.sleep(1.0)
        assert not replies, replies[0].body  # it waits for the table's adoption
        conn.commit()
    request.join(10)
    assert len(replies) == 1
    assert replies[0].status == 422 and replies[0].body["reason_code"] == NOBODY, replies[0].body
    assert versions(api, POLICIES) == []
    assert len(versions(api, TABLES)) == 1
    assert "'unanswered'" in replies[0].body["detail"], replies[0].body
