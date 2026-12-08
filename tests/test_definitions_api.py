"""Acceptance (SY-DEC-040 first slice entry 2, sy-definitions-registry-api): read, check and
adopt the item state table and the decision policy through the API, with roles in the
permission matrix.

- An operator adopts a table for a project and reads it back at each version, with who adopted
  it; a role without the permission is refused.
- A check-only request returns every broken rule and writes nothing.
- The image's default is readable through the API and cannot be written through it.
- Re-adopting an earlier version's text makes a new version with that content (the way back).
- A project-confined token adopts for its own project only, never for the workspace.
"""

from __future__ import annotations

import pathlib
import threading
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest

from sortyard import definitions
from sortyard.api import auth
from sortyard.kernel import policy, states
from tests.api_harness import WS, Api, project, running_api
from tests.pg import requires_postgres
from tests.test_api_scope import project_binding

TABLE = states.shipped_text()
SLOW = TABLE.replace('limit = "10m"', 'limit = "30m"', 1)
BASE = "/definitions/state-table"


@pytest.fixture(scope="module")
def api() -> Iterator[Api]:
    for handle in running_api():
        handle.insert(
            "operator",
            {
                "id": "op-a-operator",
                "workspace_id": WS,
                "subject": "oidc|a-operator",
                "display_name": "a-operator",
                "state": "active",
            },
        )
        rb = project_binding("rb-a-operator", "op-a-operator", "operator", "proj-a")
        handle.insert("role_binding", rb)
        with handle.db() as conn:
            handle.tokens["a-operator"] = auth.issue_operator_token(conn, rb["id"]).token
        yield handle


def rows(api: Api) -> int:
    with api.db() as conn:
        found = conn.execute("SELECT count(*) FROM sortyard.workflow").fetchone()
    assert found is not None
    return int(found[0])


@requires_postgres
def test_an_operator_adopts_for_a_project_and_reads_each_version_back(api: Api) -> None:
    first = api.ws("POST", f"{BASE}/versions", "operator", {"text": TABLE, "project_id": "proj-b"})
    assert first.status == 201, first.body
    second = api.ws(
        "POST",
        f"{BASE}/versions",
        "operator",
        {"text": SLOW, "project_id": "proj-b", "reason": "CI takes 25 minutes"},
    )
    assert second.status == 201, second.body
    assert (first.body["version"], second.body["version"]) == (1, 2)
    for number, text in ((1, TABLE), (2, SLOW)):
        got = api.ws("GET", f"{BASE}/versions/{number}?project_id=proj-b", "viewer")
        assert got.status == 200, got.body
        assert got.body["text"] == text and got.body["scope"] == "project"
        assert got.body["adopted_by"] == {"kind": "operator", "id": "op-operator"}
        assert got.body["adopted_at"]
    listed = api.ws("GET", f"{BASE}/versions?project_id=proj-b", "viewer")
    assert [v["version"] for v in listed.body["items"]] == [2, 1]
    effective = api.ws("GET", f"{BASE}?project_id=proj-b", "viewer")
    assert effective.body["version"] == 2 and effective.body["reason"] == "CI takes 25 minutes"
    # The way back: the first text again is a third version with that content.
    back = api.ws("POST", f"{BASE}/versions", "operator", {"text": TABLE, "project_id": "proj-b"})
    assert back.status == 201 and back.body["version"] == 3 and back.body["text"] == TABLE
    # A role without the permission is refused, and writes nothing.
    held = rows(api)
    for role in ("viewer", "filer", "conductor"):
        refused = api.ws("POST", f"{BASE}/versions", role, {"text": SLOW, "project_id": "proj-b"})
        assert refused.status == 403, (role, refused.body)
    assert rows(api) == held


@requires_postgres
def test_a_check_returns_every_broken_rule_and_writes_nothing(api: Api) -> None:
    bad = TABLE.replace('owner = "ci-adapter"', 'owner = "executor"', 1)
    bad = bad.replace('owner = "merge-adapter"', 'owner = "deployer"', 1)
    held = rows(api)
    r = api.ws("POST", f"{BASE}/check", "operator", {"text": bad})
    assert r.status == 200 and r.body["ok"] is False
    assert any("'checking'" in e for e in r.body["errors"]), r.body
    assert any("'deployer'" in e for e in r.body["errors"]), r.body
    good = api.ws("POST", f"{BASE}/check", "operator", {"text": SLOW})
    assert good.body == {"ok": True, "errors": []}
    # Adopting the same text is refused with the same errors, and nothing is written.
    refused = api.ws("POST", f"{BASE}/versions", "operator", {"text": bad})
    assert refused.status == 422 and refused.body["reason_code"] == "definition", refused.body
    assert rows(api) == held


@requires_postgres
def test_the_default_is_readable_and_has_no_write(api: Api) -> None:
    for kind, text in (("state-table", TABLE), ("decision-policy", policy.shipped_text())):
        r = api.ws("GET", f"/definitions/{kind}/default", "viewer")
        assert r.status == 200 and r.body["text"] == text and r.body["scope"] == "default"
        assert r.body["version"] is None and r.body["adopted_by"] is None
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        r = api.ws(method, f"{BASE}/default", "admin", {"text": TABLE})
        assert r.status in (404, 405), (method, r.status)
    # A workspace with nothing adopted resolves to it.
    r = api.ws("GET", "/definitions/decision-policy?project_id=proj-a", "viewer")
    assert r.body["scope"] == "default"
    assert api.ws("GET", "/definitions/no-such-kind", "viewer").status == 404


@requires_postgres
def test_a_project_token_adopts_for_its_own_project_only(api: Api) -> None:
    body = {"text": SLOW, "project_id": "proj-a"}
    assert api.ws("POST", f"{BASE}/versions", "a-operator", body).status == 201
    other = api.ws("POST", f"{BASE}/versions", "a-operator", {**body, "project_id": "proj-b"})
    assert other.status == 403
    workspace = api.ws("POST", f"{BASE}/versions", "a-operator", {"text": SLOW})
    assert workspace.status == 403 and workspace.body["reason_code"] == "project_scope"
    assert api.ws("GET", f"{BASE}?project_id=proj-b", "a-operator").status == 403
    # A workspace-wide operator adopts the workspace's own; an unknown project is not found.
    assert api.ws("POST", f"{BASE}/versions", "operator", {"text": SLOW}).status == 201
    unknown = api.ws("POST", f"{BASE}/versions", "operator", {**body, "project_id": "proj-zz"})
    assert unknown.status == 404


@requires_postgres
def test_a_check_reports_each_broken_state_and_rule_and_what_cannot_be_stored(api: Api) -> None:
    both = TABLE.replace('limit = "10m"', 'limit = "10x"', 1).replace(
        'limit = "30m"', 'limit = "30x"', 1
    )
    r = api.ws("POST", f"{BASE}/check", "operator", {"text": both})
    assert any("'checking'" in e for e in r.body["errors"]), r.body
    assert any("'reviewing'" in e for e in r.body["errors"]), r.body
    rules = (
        'version = 1\n[[rules]]\ncause = "limit"\nanswer = "wait"\n'
        '[[rules]]\ncause = "limit"\nanswer = "wait"\nreverse = ""\n'
    )
    r = api.ws("POST", "/definitions/decision-policy/check", "operator", {"text": rules})
    assert len(r.body["errors"]) == 2, r.body
    nul = 'version = 1\n[[rules]]\ncause = "limit"\nanswer = "wait"\nreverse = "a\\u0000b"\n'
    r = api.ws("POST", "/definitions/decision-policy/check", "operator", {"text": nul})
    assert r.body["ok"] is False, r.body
    held = rows(api)
    r = api.ws("POST", "/definitions/decision-policy/versions", "operator", {"text": nul})
    assert r.status == 422 and rows(api) == held


@requires_postgres
def test_malformed_scopes_and_versions_are_refused(api: Api) -> None:
    held = rows(api)
    r = api.ws("POST", f"{BASE}/versions", "operator", {"text": SLOW, "project_id": None})
    assert r.status == 422 and rows(api) == held
    assert api.ws("GET", f"{BASE}/versions/%C2%B2", "viewer").status in (404, 422)


# --- every ask has someone to answer it (plan item D2's adoption half, P4) ---------------------

POLICY = "/definitions/decision-policy"
ESCALATED_UNANSWERED = """
[[rules]]
state = "escalated"
cause = "limit"
action = "unanswered"
answer = "withdraw"
reverse = "Admit the work again."
"""
#: A policy no request of an operator or an admin is granted by: nobody can move an escalated item.
NOBODY = "version = 1\n" + ESCALATED_UNANSWERED


def asked_by(role: str, state: str | None = None) -> str:
    """A policy that grants `role` alone an answer to a request (at `state`, or anywhere)."""
    at = f'state = "{state}"\n' if state else ""
    return (
        "version = 1\n"
        + ESCALATED_UNANSWERED
        + f'\n[[rules]]\n{at}cause = "request"\nrequest = "withdraw"\nrole = "{role}"\n'
        'answer = "withdraw"\nreverse = "Admit the work again."\n'
    )


#: The shipped table with its person-owned state named held instead of escalated.
HELD = TABLE.replace("[states.escalated]", "[states.held]").replace(
    'escalate = "escalated"', 'escalate = "held"'
)


def with_project(api: Api, name: str) -> str:
    with api.db() as conn:
        known = conn.execute("SELECT 1 FROM sortyard.project WHERE id = %s", (name,)).fetchone()
    if known is None:
        api.insert("project", project(name))
    return name


def refused_naming(reply: Any, state: str) -> None:
    """A 422 adoption refusal naming `state` and both roles an ask goes to."""
    status, body = reply.status, reply.body
    assert status == 422 and body["reason_code"] == "definition", body
    errors = body["errors"]
    named = [e for e in errors if f"'{state}'" in e]
    assert named and all("operator" in e and "admin" in e for e in named), body


@requires_postgres
def test_a_policy_that_lets_nobody_answer_an_escalated_item_is_refused(api: Api) -> None:
    """A policy that grants neither the operator nor the admin any answer at the scope's table's
    person-owned state (escalated) is refused 422, naming the state and the roles asked, and
    nothing is stored: for a project, and for the workspace."""
    proj = with_project(api, "proj-ask-1")
    held = rows(api)
    r = api.ws("POST", f"{POLICY}/versions", "operator", {"text": NOBODY, "project_id": proj})
    refused_naming(r, "escalated")
    r = api.ws("POST", f"{POLICY}/versions", "admin", {"text": NOBODY})
    refused_naming(r, "escalated")
    # Granting only at another state is the same: nobody at escalated.
    other = asked_by("operator", state="checking")
    r = api.ws("POST", f"{POLICY}/versions", "operator", {"text": other, "project_id": proj})
    refused_naming(r, "escalated")
    assert rows(api) == held
    assert api.ws("GET", f"{POLICY}?project_id={proj}", "viewer").body["scope"] == "default"


@requires_postgres
def test_a_table_whose_person_state_the_policy_lets_nobody_answer_is_refused(api: Api) -> None:
    """A table with a person-owned state the scope's policy grants nobody an answer at is
    refused the same way, as is a workspace table a project that inherits it could not answer."""
    proj = with_project(api, "proj-ask-2")
    only_escalated = asked_by("operator", state="escalated")
    r = api.ws(
        "POST", f"{POLICY}/versions", "operator", {"text": only_escalated, "project_id": proj}
    )
    assert r.status == 201, r.body
    held = rows(api)
    r = api.ws("POST", f"{BASE}/versions", "operator", {"text": HELD, "project_id": proj})
    refused_naming(r, "held")
    # The workspace's table: the workspace's own policy (the default) answers held, but proj's,
    # which inherits the workspace's table, does not.
    r = api.ws("POST", f"{BASE}/versions", "admin", {"text": HELD})
    refused_naming(r, "held")
    assert proj in str(r.body)
    assert rows(api) == held


@requires_postgres
def test_the_default_pair_and_an_admin_only_policy_adopt_as_before(api: Api) -> None:
    proj = with_project(api, "proj-ask-3")
    for path, text in ((BASE, TABLE), (POLICY, policy.shipped_text()), (POLICY, asked_by("admin"))):
        r = api.ws("POST", f"{path}/versions", "operator", {"text": text, "project_id": proj})
        assert r.status == 201, r.body
    # The table again, now against the admin-only policy; and following the default.
    r = api.ws("POST", f"{BASE}/versions", "operator", {"text": SLOW, "project_id": proj})
    assert r.status == 201, r.body
    for path in (BASE, POLICY):
        r = api.ws(
            "POST", f"{path}/versions", "operator", {"follow": "default", "project_id": proj}
        )
        assert r.status == 201, r.body


def granting(rule: str) -> str:
    """A policy whose only grant of a request is `rule` (a [[rules]] body), at escalated."""
    return (
        "version = 1\n" + ESCALATED_UNANSWERED + '\n[[rules]]\nstate = "escalated"\n'
        'cause = "request"\n' + rule + 'reverse = "Admit the work again."\n'
    )


@requires_postgres
def test_a_grant_the_request_api_never_sends_answers_nobody(api: Api) -> None:
    """A grant counts only for an answer the table lets a request give and the metadata the
    request API puts on it: rebuild (no question takes it), and withdraw only of a security
    finding (a withdrawal closes none) are refused; recheck alone leaves an unanswered
    escalation (it takes withdraw or wait) with nobody, naming that cause."""
    proj = with_project(api, "proj-ask-4")
    held = rows(api)
    for rule in (
        'request = "rebuild"\nanswer = "rebuild"\n',
        'request = "withdraw"\nkind = "security"\nanswer = "withdraw"\n',
    ):
        r = api.ws(
            "POST", f"{POLICY}/versions", "admin", {"text": granting(rule), "project_id": proj}
        )
        refused_naming(r, "escalated")
    r = api.ws(
        "POST",
        f"{POLICY}/versions",
        "admin",
        {"text": granting('request = "recheck"\nanswer = "recheck"\n'), "project_id": proj},
    )
    refused_naming(r, "escalated")
    assert "unanswered" in str(r.body)
    assert rows(api) == held
    # wait, which every question takes, answers them all.
    r = api.ws(
        "POST",
        f"{POLICY}/versions",
        "admin",
        {"text": granting('request = "wait"\nanswer = "wait"\n'), "project_id": proj},
    )
    assert r.status == 201, r.body


@requires_postgres
def test_the_same_adoption_again_returns_its_version_unchecked(api: Api) -> None:
    """A repeated request returns the version it made (200), though the scope's other definition
    changed since so that the check would now refuse it."""
    proj = with_project(api, "proj-ask-5")
    r = api.ws("POST", f"{BASE}/versions", "operator", {"text": HELD, "project_id": proj})
    assert r.status == 201, r.body
    body = {"text": asked_by("operator", state="held"), "project_id": proj}
    first = api.ws("POST", f"{POLICY}/versions", "operator", body)
    assert first.status == 201, first.body
    r = api.ws("POST", f"{BASE}/versions", "operator", {"follow": "default", "project_id": proj})
    assert r.status == 201, r.body
    again = api.ws("POST", f"{POLICY}/versions", "operator", body)
    assert again.status == 200 and again.body["version"] == first.body["version"], again.body


@requires_postgres
def test_a_table_and_a_policy_adopted_at_once_cannot_leave_nobody(api: Api) -> None:
    """A table adoption not yet committed holds a policy adoption for the same workspace back;
    the policy is then checked against that table, and refused."""
    proj = with_project(api, "proj-ask-6")
    actor = {"kind": "operator", "id": "op-test"}
    held = rows(api)
    with psycopg.connect(api.conninfo) as table_conn:
        definitions.adopt(table_conn, WS, "state-table", HELD, actor=actor, project=proj)
        outcome: list[object] = []

        def adopt_policy() -> None:
            with psycopg.connect(api.conninfo, autocommit=True) as conn:
                try:
                    outcome.append(
                        definitions.adopt(
                            conn,
                            WS,
                            "decision-policy",
                            asked_by("operator", state="escalated"),
                            actor=actor,
                            project=proj,
                        )
                    )
                except definitions.Refused as refused:
                    outcome.append(refused)

        other = threading.Thread(target=adopt_policy)
        other.start()
        other.join(1.0)
        assert other.is_alive(), outcome  # waits for the table's adoption
        table_conn.commit()
    other.join(10.0)
    assert len(outcome) == 1 and isinstance(outcome[0], definitions.Refused), outcome
    assert "'held'" in str(outcome[0])
    assert rows(api) == held + 1


#: The shipped table whose escalated state takes only recheck to a request (no question open).
RECHECK_ONLY = TABLE.replace(
    'request = ["recheck", "change-spec", "re-scope", "relink", "restart", "withdraw", "wait"]',
    'request = ["recheck"]',
)


@requires_postgres
def test_a_cause_no_item_at_the_person_state_can_have_needs_no_answer(api: Api) -> None:
    """Only the causes a question at the person-owned state can have must be answerable: the
    shipped table enters escalated only by recording the decision's question, so a table whose
    request (no question open) takes recheck alone adopts with an admin-only withdraw policy;
    a table that also sends a plain decision answer there leaves request asked, and is refused."""
    proj = with_project(api, "proj-ask-6")
    r = api.ws("POST", f"{BASE}/versions", "admin", {"text": RECHECK_ONLY, "project_id": proj})
    assert r.status == 201, r.body
    only_admin = asked_by("admin", state="escalated")
    r = api.ws("POST", f"{POLICY}/versions", "admin", {"text": only_admin, "project_id": proj})
    assert r.status == 201, r.body
    held = rows(api)
    plain = RECHECK_ONLY.replace('rebuild = "building"', 'rebuild = "escalated"', 1)
    assert plain != RECHECK_ONLY
    r = api.ws("POST", f"{BASE}/versions", "admin", {"text": plain, "project_id": proj})
    refused_naming(r, "escalated")
    assert "cause request" in str(r.body)
    assert rows(api) == held


#: The shipped table whose decision lists answers for a request alone: any other question (a
#: limit's, an outcome's) is offered none, as requestItemChange offers them.
REQUEST_ONLY = TABLE.split("[states.decision.answers]")[0] + (
    '[states.decision.answers]\nrequest = ["withdraw"]\n\n[states.escalated]'
    + TABLE.split("[states.escalated]", 1)[1]
)
#: The shipped table with a second person-owned state, held, that wait leads to: an item waits
#: there with the question it was asked with, which wait brings no detail to replace.
WAIT_HELD = TABLE.replace('wait = "waiting", escalate', 'wait = "held", escalate', 1).replace(
    "[states.escalated]",
    '[states.held]\nowner = "person"\nslot = "release"\n'
    'limit = { by = "need", otherwise = "24h" }\n'
    'default = { to = "decision", action = "unanswered" }\nreason = "person-must-answer"\n'
    'next = { answered = "decision" }\n\n[states.escalated]',
    1,
)


@requires_postgres
def test_a_question_offered_no_answer_or_carried_into_a_person_state_is_asked(api: Api) -> None:
    """A table whose decision offers an escalated question no answer is refused, whatever the
    policy; and a person-owned state a plain answer (wait) leads to keeps the question the item
    was asked with, so a policy granting there only an answer no question takes (recheck) is
    refused, naming that state."""
    proj = with_project(api, "proj-ask-7")
    held = rows(api)
    r = api.ws("POST", f"{BASE}/versions", "admin", {"text": REQUEST_ONLY, "project_id": proj})
    refused_naming(r, "escalated")
    assert "cause limit" in str(r.body)
    assert REQUEST_ONLY != TABLE and WAIT_HELD != TABLE
    r = api.ws("POST", f"{BASE}/versions", "admin", {"text": WAIT_HELD, "project_id": proj})
    assert r.status == 201, r.body
    recheck_held = asked_by("operator", state="escalated") + (
        '\n[[rules]]\nstate = "held"\ncause = "request"\nrequest = "recheck"\n'
        'answer = "recheck"\nreverse = "Wait again."\n'
    )
    r = api.ws("POST", f"{POLICY}/versions", "admin", {"text": recheck_held, "project_id": proj})
    refused_naming(r, "held")
    assert "cause no-change" in str(r.body)
    assert rows(api) == held + 1


#: The shipped table with a second person-owned state, held, that restart alone leads to: a
#: checked restart builds from the base and records no question. Its timeout escalates, and a
#: relink (@asked) from escalated returns the item to held with that question still open.
RESTART_HELD = WAIT_HELD.replace('wait = "held"', 'wait = "waiting"', 1).replace(
    'restart = "building"', 'restart = "held"', 1
)
#: The same with the shipped @asked answers sent to @origin: held is asked only requests.
RESTART_HELD_ORIGIN = RESTART_HELD.replace('"@asked"', '"@origin"')
UNRESOLVED_ANSWERS = next(line for line in TABLE.splitlines() if line.startswith("unresolved = ["))
LIMIT_ANSWERS = next(line for line in TABLE.splitlines() if line.startswith("limit = ["))
#: The shipped table in which no limit, owner failure or unread output comes to the decision:
#: every cause a question there can have is listed, and the limit's fallback is not.
assert 'unanswered-after-fix = "decision"' in TABLE
NO_LIMIT = (
    TABLE.replace('then = "decision"', 'then = "withdrawn"')
    .replace('{ to = "decision", action = "narrow-or-split" }', '{ to = "withdrawn" }')
    .replace('default = { to = "decision" }', 'default = { to = "withdrawn" }')
    .replace('output-unavailable = "decision"', 'output-unavailable = "waiting"')
    .replace('unrunnable = "decision"', 'unrunnable = "withdrawn"')
    # A review's unanswered-after-fix (rule fix-diff-review) is a cause the table lists no
    # answers for: it takes the limit's, so it leaves the decision with the limit.
    .replace('unanswered-after-fix = "decision"', 'unanswered-after-fix = "withdrawn"')
    .replace(LIMIT_ANSWERS, 'answered = ["withdraw", "wait"]', 1)
)


@requires_postgres
def test_only_a_cause_that_can_reach_the_person_state_is_asked(api: Api) -> None:
    """A person-owned state a checked restart alone leads to holds no open question, so an
    admin's recheck there answers it; and a table no limit can bring to the decision needs no
    limit answers: both adopt with an admin-only policy. The same table that lets a limit come
    to the decision again, with no limit answers, is refused naming escalated."""
    proj = with_project(api, "proj-ask-8")
    assert RESTART_HELD.count('"held"') >= 1 and 'wait = "waiting"' in RESTART_HELD
    assert '"@asked"' in RESTART_HELD and '"@asked"' not in RESTART_HELD_ORIGIN
    only_admin = asked_by("admin", state="escalated") + (
        '\n[[rules]]\nstate = "held"\ncause = "request"\nrequest = "recheck"\nrole = "admin"\n'
        'answer = "recheck"\nreverse = "Wait again."\n'
    )
    r = api.ws("POST", f"{POLICY}/versions", "admin", {"text": only_admin, "project_id": proj})
    assert r.status == 201, r.body
    held = rows(api)
    # A relink from escalated (@asked) brings back to held the question its timeout put, which
    # recheck does not answer: nobody on the route could move the item there.
    r = api.ws("POST", f"{BASE}/versions", "admin", {"text": RESTART_HELD, "project_id": proj})
    refused_naming(r, "held")
    assert "cause unanswered" in str(r.body)
    assert rows(api) == held
    r = api.ws(
        "POST", f"{BASE}/versions", "admin", {"text": RESTART_HELD_ORIGIN, "project_id": proj}
    )
    assert r.status == 201, r.body
    assert "\nlimit = [" not in NO_LIMIT and 'then = "decision"' not in NO_LIMIT
    r = api.ws("POST", f"{BASE}/versions", "admin", {"text": NO_LIMIT, "project_id": proj})
    assert r.status == 201, r.body
    held = rows(api)
    limited = NO_LIMIT.replace('output-unavailable = "waiting"', 'output-unavailable = "decision"')
    r = api.ws("POST", f"{BASE}/versions", "admin", {"text": limited, "project_id": proj})
    refused_naming(r, "escalated")
    assert "cause limit" in str(r.body)
    assert rows(api) == held


@requires_postgres
def test_a_decision_its_fix_answer_decides_again_is_asked_as_a_limit(api: Api) -> None:
    """A table whose review's findings come to the decision, which @fix (direct) answers by
    deciding again: that question is asked as a limit, and escalated with it, so a table that
    offers no limit answers is refused naming escalated, and nothing is stored."""
    proj = with_project(api, "proj-ask-9")
    findings = UNRESOLVED_ANSWERS.replace("unresolved = ", "findings = ", 1)
    refound = NO_LIMIT.replace('findings = "fixing"', 'findings = "decision"', 1).replace(
        "answered = [", findings + "\nanswered = [", 1
    )
    assert 'findings = "decision"' in refound and findings in refound
    held = rows(api)
    r = api.ws("POST", f"{BASE}/versions", "admin", {"text": refound, "project_id": proj})
    refused_naming(r, "escalated")
    assert "cause limit" in str(r.body)
    assert rows(api) == held


#: A level-8 table: its decision lists no answers, and a request goes as sent, under any name.
V8 = (pathlib.Path(__file__).parent / "item_states_v8.toml").read_text()
#: The same with a second decision state, which the waiting state's limit leads to: only the
#: second implements withdraw, and the workflow puts a request to the first.
V8_TWO = (
    V8.replace('escalate = "escalated", withdraw = "withdrawn" }', 'escalate = "escalated" }', 1)
    .replace(
        'default = { to = "decision" }\nreason = "waiting-on-need"',
        'default = { to = "decision-b" }\nreason = "waiting-on-need"',
        1,
    )
    .replace(
        "[states.escalated]",
        '[states.decision-b]\ndecision = true\nowner = "decision-service"\nlimit = "same-pass"\n'
        'default = { answer = "resume", reverse = "Resume.", on-repeat = "escalate" }\n'
        'reason = "decision-required"\n'
        'next = { resume = "@origin", escalate = "escalated", withdraw = "withdrawn" }\n\n'
        "[states.escalated]",
        1,
    )
)


@requires_postgres
def test_a_request_on_a_table_without_answers_is_read_as_the_workflow_reads_it(
    api: Api,
) -> None:
    """On a table that lists no answers a request goes under any name, and its first decision
    state applies the policy's answer: an admin's cancel mapped to withdraw answers escalated,
    and a withdraw only a second decision state implements answers nobody."""
    proj = with_project(api, "proj-ask-10")
    assert 'withdraw = "withdrawn" }' in V8 and "decision-b" in V8_TWO
    r = api.ws("POST", f"{BASE}/versions", "admin", {"text": V8, "project_id": proj})
    assert r.status == 201, r.body
    cancel = granting('request = "cancel"\nrole = "admin"\nanswer = "withdraw"\n')
    r = api.ws("POST", f"{POLICY}/versions", "admin", {"text": cancel, "project_id": proj})
    assert r.status == 201, r.body
    withdraw = granting('request = "withdraw"\nanswer = "withdraw"\n')
    r = api.ws("POST", f"{POLICY}/versions", "admin", {"text": withdraw, "project_id": proj})
    assert r.status == 201, r.body
    held = rows(api)
    r = api.ws("POST", f"{BASE}/versions", "admin", {"text": V8_TWO, "project_id": proj})
    refused_naming(r, "escalated")
    assert rows(api) == held


#: The shipped table whose escalated state a plain answer (rebuild) leads to, and whose request
#: (no question open) takes waive alone.
WAIVE_ONLY = TABLE.replace(
    'request = ["recheck", "change-spec", "re-scope", "relink", "restart", "withdraw", "wait"]',
    'request = ["waive"]',
).replace('rebuild = "building"', 'rebuild = "escalated"', 1)
#: The shipped table whose request takes recheck alone and whose restart returns to @origin.
RESTART_ORIGIN = RECHECK_ONLY.replace('restart = "building"', 'restart = "@origin"', 1)
#: The shipped table with no @asked, whose waiting state's limit moves the item on to a
#: person-owned held: a wait carries the question it was asked with into waiting, then held.
WAITING_HELD = (
    TABLE.replace('"@asked"', '"@origin"')
    .replace(
        'default = { to = "decision" }\nreason = "waiting-on-need"',
        'default = { to = "held" }\nreason = "waiting-on-need"',
        1,
    )
    .replace(
        "[states.escalated]",
        '[states.held]\nowner = "person"\nslot = "release"\n'
        'limit = { by = "need", otherwise = "24h" }\n'
        'default = { to = "decision", action = "unanswered" }\nreason = "person-must-answer"\n'
        'next = { answered = "decision" }\n\n[states.escalated]',
        1,
    )
)


@requires_postgres
def test_a_question_an_item_holds_at_a_person_state_is_the_one_asked_there(api: Api) -> None:
    """A waive with no question open closes no finding, so a grant of waive only of a security
    finding answers no request; a checked restart back to @origin leaves escalated with no
    question; a wait's question goes on through waiting's limit into held: each table is
    refused, naming its state, and nothing is stored."""
    proj = with_project(api, "proj-ask-11")
    assert {WAIVE_ONLY, RESTART_ORIGIN, WAITING_HELD}.isdisjoint({TABLE, RECHECK_ONLY})
    admin = asked_by("admin", state="escalated")
    rules = admin + (
        '\n[[rules]]\nstate = "escalated"\ncause = "request"\nrequest = "waive"\n'
        'kind = "security"\nanswer = "waive"\nreverse = "Reopen the finding."\n'
        '\n[[rules]]\nstate = "held"\ncause = "request"\nrequest = "recheck"\n'
        'answer = "recheck"\nreverse = "Wait again."\n'
    )
    r = api.ws("POST", f"{POLICY}/versions", "admin", {"text": rules, "project_id": proj})
    assert r.status == 201, r.body
    held = rows(api)
    for text, state, cause in (
        (WAIVE_ONLY, "escalated", "request"),
        (RESTART_ORIGIN, "escalated", "request"),
        (WAITING_HELD, "held", "no-change"),
    ):
        r = api.ws("POST", f"{BASE}/versions", "admin", {"text": text, "project_id": proj})
        refused_naming(r, state)
        assert f"cause {cause}" in str(r.body)
    assert rows(api) == held


@requires_postgres
def test_a_restart_a_request_brings_back_leaves_no_question_whatever_else_answers_restart(
    api: Api,
) -> None:
    """A checked restart back to @origin leaves escalated with no question even when another
    rule answers restart by itself to a question no request put: the table is refused, naming
    escalated and the request cause, and nothing is stored."""
    proj = with_project(api, "proj-ask-12")
    rules = asked_by("admin", state="escalated") + (
        '\n[[rules]]\nstate = "checking"\ncause = "limit"\nanswer = "restart"\n'
        'reverse = "Build again."\n'
    )
    r = api.ws("POST", f"{POLICY}/versions", "admin", {"text": rules, "project_id": proj})
    assert r.status == 201, r.body
    held = rows(api)
    r = api.ws("POST", f"{BASE}/versions", "admin", {"text": RESTART_ORIGIN, "project_id": proj})
    refused_naming(r, "escalated")
    assert "cause request" in str(r.body)
    assert rows(api) == held


#: A level-8 table with a second decision state, decide, declared after the first: as stored
#: (Postgres keeps a jsonb object's shorter keys first) it is the first, and the workflow puts a
#: request to it. Only the declared first, decision, implements withdraw.
V8_DECIDE = V8.replace(
    'default = { to = "decision" }\nreason = "waiting-on-need"',
    'default = { to = "decide" }\nreason = "waiting-on-need"',
    1,
).replace(
    "[states.escalated]",
    '[states.decide]\ndecision = true\nowner = "decision-service"\nlimit = "same-pass"\n'
    'default = { answer = "resume", reverse = "Resume.", on-repeat = "escalate" }\n'
    'reason = "decision-required"\nnext = { resume = "@origin", escalate = "escalated" }\n\n'
    "[states.escalated]",
    1,
)


@requires_postgres
def test_a_request_goes_to_the_decision_state_first_as_the_table_is_stored(api: Api) -> None:
    """The workflow reads a table as it is stored: a request goes to the decision state first
    there, not first in the text. A withdraw grant answers nobody when that state has no
    withdraw: the table is refused, naming escalated, and nothing is stored."""
    proj = with_project(api, "proj-ask-13")
    assert V8_DECIDE.index("[states.decision]") < V8_DECIDE.index("[states.decide]")
    r = api.ws("POST", f"{BASE}/versions", "admin", {"text": V8, "project_id": proj})
    assert r.status == 201, r.body
    withdraw = granting('request = "withdraw"\nanswer = "withdraw"\n')
    r = api.ws("POST", f"{POLICY}/versions", "admin", {"text": withdraw, "project_id": proj})
    assert r.status == 201, r.body
    held = rows(api)
    r = api.ws("POST", f"{BASE}/versions", "admin", {"text": V8_DECIDE, "project_id": proj})
    refused_naming(r, "escalated")
    assert rows(api) == held


#: The shipped table whose decision offers waive alone, to every cause: no decision's answer
#: leads to a decision again, so only an unresolved question carries findings to close.
WAIVE_ALL = (
    TABLE.split("[states.decision.answers]")[0]
    + '[states.decision.answers]\nunresolved = ["waive"]\nlimit = ["waive"]\nrequest = ["waive"]'
    + "\n\n[states.escalated]"
    + TABLE.split("[states.escalated]", 1)[1]
)


@requires_postgres
def test_a_grave_finding_is_closed_only_where_an_unresolved_question_carries_one(api: Api) -> None:
    """A waive of a security finding answers only a question that carries a fix's unresolved
    findings: with waive the only answer, a limit's question at escalated (which closes findings
    of kind other alone) has nobody to answer it, and the table is refused naming escalated."""
    proj = with_project(api, "proj-ask-14")
    rules = asked_by("admin", state="escalated") + (
        '\n[[rules]]\nstate = "escalated"\ncause = "request"\nrequest = "waive"\n'
        'kind = "security"\nanswer = "waive"\nreverse = "Reopen the finding."\n'
    )
    r = api.ws("POST", f"{POLICY}/versions", "admin", {"text": rules, "project_id": proj})
    assert r.status == 201, r.body
    held = rows(api)
    r = api.ws("POST", f"{BASE}/versions", "admin", {"text": WAIVE_ALL, "project_id": proj})
    refused_naming(r, "escalated")
    assert "cause limit" in str(r.body) and "cause unresolved" not in str(r.body)
    assert rows(api) == held
