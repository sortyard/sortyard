"""Acceptance (sy-hiccups-recheck-asks-v2, CASE 9; owner intent I132 and its addendum): a
project's open asks say who acts. Also the acceptance of sy-agent-identity-token (CASE 1-4,
below): an agent acts through a token bound to its acting identity.

listProjectAsks gives each ask of an escalated item (a state a person owns) an `acting` field,
from the cause of the question its stay recorded: a hiccup of the factory (a review held as
unanswered-after-fix, a failing check a fixer answered unrelated-failure) is
`needs-intervention`; a real decision (an undeclared need's add-to-set, re-scope or proceed, and
every other question) is `person-must-answer`. An ask that is not a person's stay names none.

Items are admitted over the API and set in their states as their workflow's record step would
(tests/kernel_db.py); the asks are read over the API as a person reads them.
"""

from __future__ import annotations

import functools
from collections.abc import Iterator
from typing import Any

import psycopg
import psycopg.conninfo
import pytest
from psycopg.types.json import Jsonb

from sortyard.api import handlers
from sortyard.kernel.item import workflow_id
from tests.api_harness import WS, Api, FakeSignals, FakeStarts, running_api
from tests.kernel_db import SPEC, enter
from tests.pg import requires_postgres
from tests.worker_harness import LANE

pytestmark = requires_postgres


@pytest.fixture
def api() -> Iterator[Api]:
    holder: dict[str, str] = {}
    kernel = handlers.Kernel(
        {LANE.name: LANE}, FakeStarts(), connect=lambda: psycopg.connect(holder["conninfo"])
    )
    serving = running_api(signal_item=FakeSignals(set()), kernel=kernel)
    api = next(serving)
    holder["conninfo"] = api.conninfo
    yield api
    next(serving, None)


def held(api: Api, item: str, state: str, detail: dict[str, Any]) -> None:
    body = {
        "id": item,
        "project_id": "proj-a",
        "title": item,
        "lane": LANE.name,
        "repository": "walwarden/app",
        "spec": SPEC,
    }
    reply = api.ws("POST", "/items", "operator", body)
    assert reply.status == 201, reply.body
    assert api.signals is not None
    api.signals.running.add(workflow_id(WS, item))
    connect = functools.partial(psycopg.connect, api.conninfo)
    enter(connect, item, "admitted")
    enter(connect, item, state, detail=detail)


def escalated(state: str, outcome: str) -> dict[str, Any]:
    """An escalated stay's detail: the question a person must answer, as the workflow records."""
    question = {
        "state": state,
        "cause": "outcome",
        "outcome": outcome,
        "action": None,
        "detail": {"head": "a" * 40},
    }
    return {"need": "a-different-answer", "question": question}


def test_open_asks_say_who_acts(api: Api) -> None:
    held(api, "after-fix", "escalated", escalated("reviewing", "unanswered-after-fix"))
    held(api, "unrelated", "escalated", escalated("fixing", "unrelated-failure"))
    held(api, "unknown", "escalated", escalated("planning", "unknown-need"))
    held(api, "working", "building", {})  # not an ask: no person is asked

    reply = api.ws("GET", "/projects/proj-a/asks", "viewer")
    assert reply.status == 200, reply.body
    found = {ask["item_id"]: ask for ask in reply.body["asks"]}
    assert set(found) == {"after-fix", "unrelated", "unknown"}, found
    assert found["after-fix"]["acting"] == "needs-intervention"
    assert found["unrelated"]["acting"] == "needs-intervention"
    assert found["unknown"]["acting"] == "person-must-answer"
    # The cause each is asked under is the one its question recorded.
    assert found["after-fix"]["cause"] == "unanswered-after-fix"
    assert found["unknown"]["cause"] == "unknown-need"


# --- An agent acts as its own acting identity (sy-agent-identity-token) -------------------
#
# `sortyard-api --issue-identity-token <identity-id> --ttl <seconds>` (lead decision 2026-12-21)
# issues a token bound to one acting identity. An agent holding it admits an item over the API:
# what it does is recorded with the identity as actor and its principal as on-behalf-of, never a
# break-glass operator; its rights are the identity's intersected with its principal's, as
# act_as computes them; the use audit of its item's Job names the identity; revoking the
# identity makes the token fail at once.

AGENT = "agent-identity"


def _member(api: Any, subject: str, role: str) -> str:
    """A principal of the workspace with ``role``: its id."""
    from sortyard import principals as p

    with psycopg.connect(api.conninfo) as conn:
        pid = p.ensure_principal(conn, "https://idp.test/", subject)
        p.add_member(conn, WS, pid, role, actor={"kind": "system", "id": "test"})
        conn.commit()
    return pid


def _identity_of(api: Any, pid: str, name: str, rights: Any = None) -> str:
    """An acting identity of ``pid``, with ``rights`` (default: all of the principal's)."""
    from sortyard import principals as p

    with psycopg.connect(api.conninfo) as conn:
        member = p.member(conn, WS, pid)
        assert member is not None
        wanted = member.rights if rights is None else rights
        made = p.create_identity(conn, member, "agent", name, wanted)
        conn.commit()
    return made.id


def _issue(
    api: Any, identity: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> str:
    """The token `sortyard-api --issue-identity-token <identity> --ttl 3600` prints."""
    from sortyard.services import api as service

    db = psycopg.conninfo.conninfo_to_dict(api.conninfo)
    for var, key in (
        ("SORTYARD_DATABASE_HOST", "host"),
        ("SORTYARD_DATABASE_PORT", "port"),
        ("SORTYARD_DATABASE_NAME", "dbname"),
        ("SORTYARD_DATABASE_USER", "user"),
        ("SORTYARD_DATABASE_PASSWORD", "password"),
    ):
        if db.get(key) is not None:
            monkeypatch.setenv(var, str(db[key]))
    capsys.readouterr()
    code = service.main(["--issue-identity-token", identity, "--ttl", "3600"])
    out = capsys.readouterr()
    assert code == 0, out.err
    token = out.out.strip()
    assert token and "\n" not in token
    return token


def _item(item: str) -> dict[str, Any]:
    return {
        "id": item,
        "project_id": "proj-a",
        "title": item,
        "lane": LANE.name,
        "repository": "walwarden/app",
        "spec": SPEC,
    }


def _admit(api: Any, token: str, item: str) -> Any:
    return api.call("POST", f"/v1/workspaces/{WS}/items", body=_item(item), token=token)


def _records(api: Any, item: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The item's AuditLog entries and ledger Events."""
    with psycopg.connect(api.conninfo) as conn:
        audits = conn.execute(
            "SELECT doc FROM sortyard.audit_log WHERE workspace_id = %s AND doc -> 'object' = %s"
            " ORDER BY recorded_at, id",
            [WS, Jsonb({"kind": "item", "id": item})],
        ).fetchall()
        events = conn.execute(
            "SELECT doc FROM sortyard.event WHERE workspace_id = %s AND object_kind = 'item'"
            " AND object_id = %s ORDER BY seq",
            [WS, item],
        ).fetchall()
    return [r[0] for r in audits], [r[0] for r in events]


def test_case_1_an_identity_token_admits_as_the_identity_for_its_principal(
    api: Api, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """CASE 1: the admission and its ledger events name the identity as actor and its
    principal as on-behalf-of, never a break-glass operator."""
    alice = _member(api, "alice", "member")
    identity = _identity_of(api, alice, AGENT)
    token = _issue(api, identity, monkeypatch, capsys)

    session = api.call("GET", "/v1/session", token=token)
    assert session.status == 200, session.body
    assert session.body["actor"] == {"kind": "identity", "id": identity}

    reply = _admit(api, token, "ID-ONE")
    assert reply.status == 201, reply.body
    audits, events = _records(api, "ID-ONE")
    assert audits and events
    for doc in audits + events:
        assert doc["actor"] == {"kind": "identity", "id": identity}, doc
        assert doc["on_behalf_of"] == {"kind": "principal", "id": alice}, doc
        assert doc.get("acting_identity_id") == identity, doc
        assert not doc.get("break_glass"), doc
    assert any(a["action"] == "create" for a in audits)


def test_case_2_rights_are_the_identity_and_its_principal_both_hold(
    api: Api, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """CASE 2: an identity lacking a right its principal has, or a principal lacking one its
    identity has, is refused 403, as act_as would refuse it."""
    from sortyard import principals as p

    # The identity lacks stage.start, which its principal holds: it may read, not admit.
    bob = _member(api, "bob", "member")
    viewing = _identity_of(api, bob, "bob-viewing", {p.VIEW})
    token = _issue(api, viewing, monkeypatch, capsys)
    assert api.call("GET", f"/v1/workspaces/{WS}/projects/proj-a/asks", token=token).status == 200
    refused = _admit(api, token, "ID-TWO-A")
    assert refused.status == 403, refused.body

    # The identity holds only stage.start, no role's full rights: refused as act_as refuses.
    starting = _identity_of(api, bob, "bob-starting", {p.START_STAGE})
    token = _issue(api, starting, monkeypatch, capsys)
    refused = _admit(api, token, "ID-TWO-B")
    assert refused.status == 403, refused.body
    assert refused.body["reason_code"] == "narrowed", refused.body

    # The reverse: the identity holds stage.start, its principal no longer does.
    carol = _member(api, "carol", "member")
    full = _identity_of(api, carol, "carol-full")
    token = _issue(api, full, monkeypatch, capsys)
    with psycopg.connect(api.conninfo) as conn:
        conn.execute(
            "UPDATE sortyard.workspace_member SET role = 'viewer'"
            " WHERE workspace_id = %s AND principal_id = %s",
            [WS, carol],
        )
        conn.commit()
    refused = _admit(api, token, "ID-TWO-C")
    assert refused.status == 403, refused.body
    for item in ("ID-TWO-A", "ID-TWO-B", "ID-TWO-C"):
        assert _records(api, item) == ([], [])


def test_case_4_a_revoked_identitys_token_is_refused_at_once(
    api: Api, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """CASE 4: once the identity is revoked, the next request with its token is refused."""
    from sortyard import principals as p

    dana = _member(api, "dana", "member")
    identity = _identity_of(api, dana, "dana-agent")
    token = _issue(api, identity, monkeypatch, capsys)
    assert _admit(api, token, "ID-FOUR-A").status == 201

    with psycopg.connect(api.conninfo) as conn:
        member = p.member(conn, WS, dana)
        assert member is not None
        p.revoke_identity(conn, member, identity)
        conn.commit()

    refused = _admit(api, token, "ID-FOUR-B")
    assert refused.status in (401, 403), refused.body
    assert api.call("GET", "/v1/session", token=token).status in (401, 403)
    assert _records(api, "ID-FOUR-B") == ([], [])

    # And no new token is issued for it.
    from sortyard.services import api as service

    assert service.main(["--issue-identity-token", identity, "--ttl", "60"]) == 1


@requires_postgres
def test_case_3_the_use_audit_of_its_items_job_names_the_identity(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """CASE 3: an item an agent admitted with its identity token runs its build Job on a model
    credential: the use audit record (R2: from the worker's sealed start record) names the
    identity, on behalf of its principal."""
    from tests.test_credential_precedence import _first, _flow, _people, _shared
    from tests.test_two_party_audit_runs import _identity, _used

    folk: dict[str, Any] = {}

    def flow(w: Any) -> list[str]:
        from tests.runtime_harness import REPO, spec

        folk.update(_people(w, ("olivia", "owner"), ("alice", "member")))
        _shared(w, folk["olivia"][1], "claude", "subscription", "team")
        _shared(w, folk["olivia"][1], "codex", "subscription", "team")
        alice = folk["alice"][0]
        folk["identity"] = _identity(w, alice, "alice-agent")
        token = _issue(w.api, folk["identity"], monkeypatch, capsys)
        body = {
            "id": "ID-THREE",
            "project_id": "proj-a",
            "title": "Item ID-THREE",
            "lane": "walwarden",
            "repository": REPO,
            "spec": spec(),
            "needs": ["secret:MODEL_API_KEY"],
        }
        got = w.api.call("POST", f"/v1/workspaces/{WS}/items", body=body, token=token)
        assert got.status == 201, got.body
        return ["ID-THREE"]

    def check(w: Any) -> None:
        alice, token = folk["alice"]
        build = _first(w, token, "ID-THREE")
        assert (build["principal_id"], build["acting_identity_id"]) == (alice, folk["identity"])
        _used(w, "ID-THREE", alice, folk["identity"], build, "byos/claude/team")

    _flow(tmp_path, [flow], check, until=("building", "reviewing"), stored=True)
