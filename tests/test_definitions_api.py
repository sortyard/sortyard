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

import dataclasses
import os
import uuid
from collections.abc import Iterator, Mapping

import pytest

from sortyard import definitions
from sortyard.api import auth
from sortyard.kernel import policy, states
from tests import api_harness
from tests.api_harness import WS, Api, Response, project, running_api
from tests.pg import Database, requires_postgres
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


# --- every ask has someone to answer it (plan item D2, P4) ------------------------------------

POLICY = "/definitions/decision-policy"
#: A policy that answers an escalated item nobody answered, and no person's request at all.
NOBODY = (
    'version = 1\n[[rules]]\nstate = "escalated"\ncause = "limit"\naction = "unanswered"\n'
    'answer = "withdraw"\nreverse = "Admit the work again."\n'
)
#: A policy that lets an operator answer a request at escalated, and at no other state.
AT_ESCALATED = (
    'version = 1\n[[rules]]\nstate = "escalated"\ncause = "request"\nrole = "operator"\n'
    'answer = "withdraw"\nreverse = "Admit the work again."\n'
)
#: A policy that lets only an admin answer.
ADMIN_ONLY = (
    'version = 1\n[[rules]]\ncause = "request"\nrole = "admin"\n'
    'answer = "withdraw"\nreverse = "Admit the work again."\n'
)
#: The shipped table with its person-owned state named parked instead of escalated.
PARKED = TABLE.replace("escalated", "parked")


def adopt(api: Api, kind: str, body: Mapping[str, object]) -> Response:
    return api.ws("POST", f"/definitions/{kind}/versions", "operator", body)


@requires_postgres
def test_a_policy_that_lets_no_one_on_the_route_answer_is_refused(api: Api) -> None:
    held = rows(api)
    for body in ({"text": NOBODY}, {"text": NOBODY, "project_id": "proj-b"}):
        r = adopt(api, "decision-policy", body)
        assert r.status == 422 and r.body["reason_code"] == "definition", r.body
        errors = r.body["errors"]
        assert any("'escalated'" in e and "operator or admin" in e for e in errors), r.body
    # A policy whose request rules answer another role only is refused the same way.
    viewer = ADMIN_ONLY.replace('"admin"', '"viewer"')
    r = adopt(api, "decision-policy", {"text": viewer, "project_id": "proj-b"})
    assert r.status == 422 and "'escalated'" in r.body["detail"], r.body
    assert rows(api) == held
    assert api.ws("GET", f"{POLICY}?project_id=proj-b", "viewer").body["scope"] == "default"


@requires_postgres
def test_a_table_whose_person_state_the_policy_lets_no_one_answer_is_refused(api: Api) -> None:
    api.insert("project", project("proj-c"))
    api.insert("project", project("proj-d"))
    # The policy answers a request at escalated only: with the shipped table it adopts.
    for pid in ("proj-c", "proj-d"):
        r = adopt(api, "decision-policy", {"text": AT_ESCALATED, "project_id": pid})
        assert r.status == 201, r.body
    assert api.ws("POST", f"{BASE}/check", "operator", {"text": PARKED}).body["ok"] is True
    held = rows(api)
    r = adopt(api, "state-table", {"text": PARKED, "project_id": "proj-c"})
    assert r.status == 422 and r.body["reason_code"] == "definition", r.body
    assert any("'parked'" in e and "operator or admin" in e for e in r.body["errors"]), r.body
    # A workspace's table is checked for every project that inherits it too, naming the project.
    r = adopt(api, "state-table", {"text": PARKED})
    assert r.status == 422, r.body
    assert any("'parked'" in e and "'proj-c'" in e for e in r.body["errors"]), r.body
    assert any("'parked'" in e and "'proj-d'" in e for e in r.body["errors"]), r.body
    assert rows(api) == held
    # A project with a table of its own does not inherit the workspace's.
    assert adopt(api, "state-table", {"text": TABLE, "project_id": "proj-c"}).status == 201
    r = adopt(api, "state-table", {"text": PARKED})
    assert [e for e in r.body["errors"] if "proj-c" in e] == [], r.body
    assert any("'proj-d'" in e for e in r.body["errors"]), r.body


@requires_postgres
def test_the_shipped_pair_and_an_admin_only_policy_adopt_as_before(api: Api) -> None:
    api.insert("project", project("proj-e"))
    for kind, text in (("state-table", TABLE), ("decision-policy", policy.shipped_text())):
        for body in ({"text": text, "project_id": "proj-e"}, {"text": text}):
            r = adopt(api, kind, body)
            assert r.status in (200, 201), (kind, body, r.body)
    r = adopt(api, "decision-policy", {"text": ADMIN_ONLY, "project_id": "proj-e"})
    assert r.status == 201, r.body
    # A table with any person-owned state adopts under it: an admin can answer there.
    r = adopt(api, "state-table", {"text": PARKED, "project_id": "proj-e"})
    assert r.status == 201, r.body
    # Following the default is never refused by this rule.
    for kind in ("state-table", "decision-policy"):
        r = adopt(api, kind, {"follow": "default", "project_id": "proj-e"})
        assert r.status == 201, r.body


def _rule(role: str, request: str, answer: str, **match: str) -> str:
    keys = "".join(f'{k} = "{v}"\n' for k, v in match.items())
    return (
        f'version = 1\n[[rules]]\nstate = "escalated"\ncause = "request"\nrole = "{role}"\n'
        f'request = "{request}"\n{keys}answer = "{answer}"\nreverse = "Ask again."\n'
    )


#: The shipped table without the answers its decision state offers: requests go unchecked.
_A, _B = TABLE.index("[states.decision.answers]"), TABLE.index("[states.escalated]")
UNCHECKED = TABLE[:_A] + TABLE[_B:]


@requires_postgres
def test_only_a_request_the_api_sends_and_the_workflow_applies_counts(api: Api) -> None:
    api.insert("project", project("proj-f"))
    held = rows(api)
    refused = (
        # resume is not an answer any question of the shipped table offers (422 when sent).
        _rule("admin", "resume", "resume", via="answers"),
        # withdraw closes no finding: the request carries no kind, so this rule never matches.
        _rule("admin", "withdraw", "withdraw", via="answers", kind="security"),
        # an operator never closes a security finding: the grave floor refuses it first.
        _rule("operator", "waive", "waive", via="answers", kind="security"),
        # the policy answers something other than what was asked: a checked request is refused.
        _rule("admin", "withdraw", "wait", via="answers"),
    )
    for text in refused:
        r = adopt(api, "decision-policy", {"text": text, "project_id": "proj-f"})
        assert r.status == 422 and "'escalated'" in r.body["detail"], (text, r.body)
    assert rows(api) == held
    for text in (
        _rule("admin", "waive", "waive", via="answers", kind="security"),
        _rule("operator", "waive", "waive", via="answers", kind="other"),
    ):
        r = adopt(api, "decision-policy", {"text": text, "project_id": "proj-f"})
        assert r.status == 201, (text, r.body)


@requires_postgres
def test_an_unchecked_table_counts_the_answer_the_policy_gives(api: Api) -> None:
    api.insert("project", project("proj-g"))
    assert api.ws("POST", f"{BASE}/check", "operator", {"text": UNCHECKED}).body["ok"] is True
    assert adopt(api, "state-table", {"text": UNCHECKED, "project_id": "proj-g"}).status == 201
    # An unchecked request names any word; the decision state applies the policy's answer.
    alias = _rule("admin", "try-again", "rebuild")
    r = adopt(api, "decision-policy", {"text": alias, "project_id": "proj-g"})
    assert r.status == 201, r.body
    # A rule that matches only a checked request never matches one here.
    checked = _rule("admin", "withdraw", "withdraw", via="answers")
    r = adopt(api, "decision-policy", {"text": checked, "project_id": "proj-g"})
    assert r.status == 422 and "'escalated'" in r.body["detail"], r.body
    # An answer to @origin returns the request to the stay it interrupted: escalated again.
    back = _rule("admin", "try-again", "resume")
    r = adopt(api, "decision-policy", {"text": back, "project_id": "proj-g"})
    assert r.status == 422 and "'escalated'" in r.body["detail"], r.body


def test_an_answer_counts_when_the_api_offers_it_and_the_workflow_applies_it() -> None:
    # The API reads the first decision state of the stored (JSONB) record (the shorter key
    # first) and the workflow the first of its payload (sorted keys): only that pair is checked.
    table = states.shipped()
    decision = table.states["decision"]
    d = dataclasses.replace(decision, name="d", answers={"request": ("restart",)})
    two = dataclasses.replace(table, states={**table.states, "d": d})
    withdraw = policy.load(_rule("admin", "withdraw", "withdraw", via="answers"))
    restart = policy.load(_rule("admin", "restart", "restart", via="answers"))
    assert definitions.answerable(two, withdraw) == ["escalated"]
    assert definitions.answerable(two, restart) == []
    # `z` offers withdraw and the API may read it, but the workflow may apply the request at
    # `decision`, which here has no withdraw transition: the item would stay escalated.
    z = dataclasses.replace(decision, name="z", answers={"request": ("withdraw",)})
    lacking = {k: v for k, v in decision.next.items() if k != "withdraw"}
    bare = dataclasses.replace(decision, next=lacking)
    pair = dataclasses.replace(table, states={**table.states, "decision": bare, "z": z})
    assert definitions.answerable(pair, withdraw) == ["escalated"]
    # `decision` offering only restart does not matter: the API never offers from it here, and
    # the workflow applies withdraw there, moving the item on.
    offers_restart = dataclasses.replace(decision, answers={"request": ("restart",)})
    used = dataclasses.replace(table, states={**table.states, "decision": offers_restart, "z": z})
    assert definitions.answerable(used, withdraw) == []
    assert definitions.answerable(used, restart) == ["escalated"]


def _latin1_database() -> Iterator[Database]:
    """A migrated database whose encoding is LATIN1: JSONB orders its keys by their bytes in it."""
    admin = Database(os.environ.get("PGDATABASE", "postgres"))
    name = f"sortyard_test_{uuid.uuid4().hex[:12]}"
    admin.run(
        f"CREATE DATABASE \"{name}\" ENCODING 'LATIN1' TEMPLATE template0 "
        "LC_COLLATE 'C' LC_CTYPE 'C'"
    )
    try:
        database = Database(name)
        proc = database.migrate()
        assert proc.returncode == 0, proc.stderr
        yield database
    finally:
        admin.run(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _two_more_deciders(first: str, second: str) -> str:
    """The shipped table with two more decision states, reached from escalated: `first` offers
    only withdraw to a request, `second` only restart."""
    a, b = TABLE.index("[states.decision]"), TABLE.index("[states.decision.answers]")
    block = TABLE[a:b]

    def decider(name: str, answer: str) -> str:
        head = block.replace("[states.decision]", f'[states."{name}"]')
        return f'{head}[states."{name}".answers]\nrequest = ["{answer}"]\n\n'

    text = TABLE.replace(
        'next = { answered = "decision" }',
        f'next = {{ answered = "decision", ask-first = "{first}", ask-second = "{second}" }}',
    )
    at = text.index("[states.escalated]")
    return text[:at] + decider(first, "withdraw") + decider(second, "restart") + text[at:]


@requires_postgres
def test_the_api_decision_state_is_the_one_the_database_puts_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # In LATIN1 `é` is one byte, so JSONB puts it before `aa` (in UTF-8 it is two, and after):
    # the API offers only restart from `é` there, which a withdraw-only policy does not give.
    monkeypatch.setattr(api_harness, "migrated_database", _latin1_database)
    monkeypatch.setenv("PGCLIENTENCODING", "UTF8")  # the service reads JSON as UTF-8
    for handle in running_api():
        table = _two_more_deciders("aa", "é")
        r = adopt(handle, "state-table", {"text": table, "project_id": "proj-a"})
        assert r.status == 201, r.body
        withdraw = _rule("admin", "withdraw", "withdraw", via="answers")
        r = adopt(handle, "decision-policy", {"text": withdraw, "project_id": "proj-a"})
        assert r.status == 422 and "'escalated'" in r.body["detail"], r.body
        restart = _rule("admin", "restart", "restart", via="answers")
        r = adopt(handle, "decision-policy", {"text": restart, "project_id": "proj-a"})
        assert r.status == 201, r.body


@requires_postgres
def test_a_decision_state_the_database_cannot_encode_is_refused_for_its_unanswered_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # LATIN1 cannot hold `雪`: asking the database for its JSONB order must not turn the
    # refusal of the unanswered `parked` into a server error.
    monkeypatch.setattr(api_harness, "migrated_database", _latin1_database)
    monkeypatch.setenv("PGCLIENTENCODING", "UTF8")
    for handle in running_api():
        table = _two_more_deciders("aa", "雪").replace("escalated", "parked")
        rule = _rule("admin", "withdraw", "withdraw", via="answers")
        r = adopt(handle, "decision-policy", {"text": rule, "project_id": "proj-a"})
        assert r.status == 201, r.body
        r = adopt(handle, "state-table", {"text": table, "project_id": "proj-a"})
        assert r.status == 422, r.body
        assert "'parked'" in r.body["detail"] and "operator or admin" in r.body["detail"]


@requires_postgres
def test_a_retry_of_a_version_stored_before_the_rule_returns_it(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    api.insert("project", project("proj-h"))
    body = {"text": NOBODY, "project_id": "proj-h", "reason": "before P4"}
    with monkeypatch.context() as patch:  # stored as it would have been before this rule
        patch.setattr(definitions, "unanswered", lambda *_: [])
        first = adopt(api, "decision-policy", body)
    assert first.status == 201, first.body
    held = rows(api)
    again = adopt(api, "decision-policy", body)
    assert again.status == 200 and again.body["version"] == first.body["version"], again.body
    assert rows(api) == held
    # Any other adoption of it is a new version, and checked.
    assert adopt(api, "decision-policy", {**body, "reason": "again"}).status == 422


@requires_postgres
def test_a_table_and_a_policy_adopted_at_once_are_checked_against_each_other(api: Api) -> None:
    import threading

    api.insert("project", project("proj-i"))
    actor = {"kind": "operator", "id": "op-test"}
    outcome: list[object] = []
    with api.db() as table_conn, api.db() as policy_conn:
        with table_conn.transaction():  # the table passes against the policy stored now
            definitions.adopt(table_conn, WS, "state-table", PARKED, actor=actor, project="proj-i")

            def other() -> None:
                try:
                    with policy_conn.transaction():
                        definitions.adopt(
                            policy_conn,
                            WS,
                            "decision-policy",
                            AT_ESCALATED,
                            actor=actor,
                            project="proj-i",
                        )
                    outcome.append("adopted")
                except definitions.Refused as refused:
                    outcome.append(refused)

            thread = threading.Thread(target=other)
            thread.start()
            thread.join(0.5)
            assert outcome == []  # it waits for the table's adoption to end
        thread.join(10)
    assert len(outcome) == 1 and isinstance(outcome[0], definitions.Refused), outcome
    assert "'parked'" in str(outcome[0])
