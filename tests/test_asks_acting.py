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


#: When each stay's limit ends: an ask says when its default answer applies.
DEFAULT_AT = "2030-01-02T03:04:05+00:00"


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
    enter(connect, item, state, detail=detail, deadline=DEFAULT_AT)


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
    assert {ask["deadline"] for ask in found.values()} == {DEFAULT_AT}
    # The cause each is asked under is the one its question recorded.
    assert found["after-fix"]["cause"] == "unanswered-after-fix"
    assert found["unknown"]["cause"] == "unknown-need"

    # A stop no answers are listed for takes a limit's, and still says what stopped it.
    unread = escalated("checking", "x")
    unread["question"] |= {"cause": "output-unavailable", "outcome": None}
    held(api, "unread", "escalated", unread)
    asks = api.ws("GET", "/projects/proj-a/asks", "viewer").body["asks"]
    (ask,) = [a for a in asks if a["item_id"] == "unread"]
    assert (ask["cause"], ask["stop_cause"]) == ("limit", "output-unavailable")
    assert ask["stay_entered_at"] == api.ws("GET", "/items/unread", "viewer").body["entered_at"]
    # The projects say how many asks each has, an escalated item's too.
    projects = api.ws("GET", "/item-projects", "viewer").body["items"]
    assert [(p["project_id"], p["asks"]) for p in projects] == [("proj-a", len(asks))]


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


def test_an_identity_token_answers_a_request_as_the_identity_for_its_principal(
    api: Api, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The outcome: an agent holding an identity token answers an item's request over the API;
    the answer is recorded with the identity as actor and its principal as on-behalf-of (never
    a break-glass operator), and the workflow hears it as the identity's."""
    erin = _member(api, "erin", "member")
    identity = _identity_of(api, erin, "erin-agent")
    token = _issue(api, identity, monkeypatch, capsys)
    held(api, "ID-ANSWER", "escalated", escalated("reviewing", "unanswered-after-fix"))
    assert api.signals is not None
    sent = len(api.signals.sent)

    reply = api.call(
        "POST",
        f"/v1/workspaces/{WS}/items/ID-ANSWER/requests",
        body={"answer": "withdraw", "reason": "the agent withdraws it"},
        token=token,
    )
    assert reply.status == 202, reply.body

    # The workflow is told who answered: the identity, with the role its rights give.
    ((workflow, payload),) = api.signals.sent[sent:]
    assert workflow == workflow_id(WS, "ID-ANSWER")
    by = payload["request"]["by"]
    assert (by["kind"], by["id"]) == ("identity", identity), by
    # The answer's record names the identity as actor, its principal as on-behalf-of.
    with psycopg.connect(api.conninfo) as conn:
        (doc,) = conn.execute(
            "SELECT doc FROM sortyard.audit_log WHERE workspace_id = %s AND doc -> 'object' = %s",
            [WS, Jsonb({"kind": "item_request", "id": reply.body["id"]})],
        ).fetchone() or (None,)
    assert doc is not None
    assert doc["actor"] == {"kind": "identity", "id": identity}, doc
    assert doc["on_behalf_of"] == {"kind": "principal", "id": erin}, doc
    assert doc.get("acting_identity_id") == identity, doc
    assert not doc.get("break_glass"), doc


def test_an_identity_token_is_refused_once_its_principal_leaves_the_workspace(
    api: Api, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The decision: the token is refused once its principal is no longer a member of the
    workspace, though the identity itself is not revoked; and none is issued for it after."""
    from sortyard.services import api as service

    finn = _member(api, "finn", "member")
    identity = _identity_of(api, finn, "finn-agent")
    token = _issue(api, identity, monkeypatch, capsys)
    assert _admit(api, token, "ID-LEFT-A").status == 201

    with psycopg.connect(api.conninfo) as conn:
        conn.execute(
            "DELETE FROM sortyard.workspace_member WHERE workspace_id = %s AND principal_id = %s",
            [WS, finn],
        )
        conn.commit()

    refused = _admit(api, token, "ID-LEFT-B")
    assert refused.status in (401, 403), refused.body
    assert api.call("GET", "/v1/session", token=token).status in (401, 403)
    assert _records(api, "ID-LEFT-B") == ([], [])
    assert service.main(["--issue-identity-token", identity, "--ttl", "60"]) == 1


@pytest.mark.parametrize("gone", ["revoked", "left"])
def test_an_item_its_identity_admitted_keeps_the_identity_once_it_is_gone(
    api: Api, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], gone: str
) -> None:
    """An item an identity admitted, the identity revoked (or its principal gone from the
    workspace) before the item's first model stage is recorded: the stage's run is still bound
    to the identity and its principal (never left unbound, which would run its Job on a pool
    credential whose use is never recorded), and resolves to no credential, so no Job is made
    on any (R2, R4)."""
    from sortyard import credential_precedence as cp
    from sortyard import principals as p
    from sortyard.lane.worker import Unresolved

    gwen = _member(api, f"gwen-{gone}", "member")
    identity = _identity_of(api, gwen, f"gwen-{gone}-agent")
    token = _issue(api, identity, monkeypatch, capsys)
    item = f"ID-GONE-{gone.upper()}"
    assert _admit(api, token, item).status == 201

    with psycopg.connect(api.conninfo) as conn:
        if gone == "revoked":
            member = p.member(conn, WS, gwen)
            assert member is not None
            p.revoke_identity(conn, member, identity)
        else:
            conn.execute(
                "DELETE FROM sortyard.workspace_member"
                " WHERE workspace_id = %s AND principal_id = %s",
                [WS, gwen],
            )
        conn.commit()

    connect = functools.partial(psycopg.connect, api.conninfo)
    run = cp.stage_runs(connect)(WS, item, "build", 1, None)
    assert run is not None, "the run is bound to who admitted the item"
    assert (run["principal_id"], run["acting_identity_id"]) == (gwen, identity), run
    assert run["bound_by"] == "start"
    assert run["credential_id"] is None, run
    # The launcher reads that resolution and makes no Job on it.
    resolved = cp.resolved_runs(connect)(WS, item, "build", 1)
    assert resolved is not None and resolved["credential_id"] is None
    assert str(Unresolved("build", resolved))


def test_an_identity_token_printed_in_a_log_is_masked(
    api: Api, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An issued identity token is credential-shaped text: printed alone in a Job's log (or in
    any detail an item read serves), the one redaction masks it, as it masks every other
    Sortyard token kind."""
    from sortyard import principals as p
    from sortyard import redaction
    from sortyard.api import auth

    hana = _member(api, "hana", "member")
    token = _issue(api, _identity_of(api, hana, "hana-agent"), monkeypatch, capsys)
    for line in (token, f"token was {token} here", f"[{token}]", f"'{token}'\n"):
        assert token not in redaction.masked(line), line
        assert redaction.MASK in redaction.masked(line)
    for prefix in (
        auth.IDENTITY_TOKEN_PREFIX,
        auth.TOKEN_PREFIX,
        p.SESSION_PREFIX,
        p.INVITE_PREFIX,
        p.CLAIM_PREFIX,
    ):
        shaped = prefix + "A1b2C3d4E5f6G7h8I9j0K1l2"
        assert redaction.masked(f"printed {shaped} alone") == f"printed {redaction.MASK} alone"


# --- An acting identity is made and revoked by command (sy-create-acting-identity-command) --
#
# `sortyard-api --create-identity NAME --principal ID --kind KIND --rights a,b` prints the new
# identity's id; `--revoke-identity ID` revokes it. Both are the command's own act, on behalf of
# the principal, break-glass.

MEMBER_RIGHTS = "view,stage.start,credential.personal.write"


def _command(
    api: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *args: str,
) -> tuple[int, str, str]:
    """`sortyard-api ARGS` against the API's database: its exit code, output and errors."""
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
    code = service.main(list(args))
    out = capsys.readouterr()
    return code, out.out.strip(), out.err


def _create_args(name: str, principal: str, rights: str) -> list[str]:
    return [
        "--create-identity", name, "--principal", principal, "--kind", "agent", "--rights", rights
    ]  # fmt: skip


def _identity_docs(api: Any, table: str) -> list[dict[str, Any]]:
    """The AuditLog entries or ledger Events about acting identities, tokens' issue aside."""
    where, order = {
        "audit_log": ("doc -> 'object' ->> 'kind' = 'acting_identity'", "recorded_at, id"),
        "event": ("object_kind = 'acting_identity'", "seq"),
    }[table]
    with psycopg.connect(api.conninfo) as conn:
        rows = conn.execute(
            f"SELECT doc FROM sortyard.{table} WHERE workspace_id = %s AND {where}"
            f" ORDER BY {order}",
            [WS],
        ).fetchall()
    issuer = "sortyard-api-issue-identity-token"
    return [r[0] for r in rows if r[0]["actor"]["id"] != issuer]


def test_an_identity_made_by_command_acts_until_it_is_revoked_by_command(
    api: Api, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """CASE 1, 3 and 4 of sy-create-acting-identity-command."""
    ivy = _member(api, "ivy", "member")
    code, identity, err = _command(
        api, monkeypatch, capsys, *_create_args("ivy-agent", ivy, MEMBER_RIGHTS)
    )
    assert code == 0, err
    assert identity and "\n" not in identity

    # CASE 1: a token issued for the printed id admits an item as that identity.
    token = _issue(api, identity, monkeypatch, capsys)
    reply = _admit(api, token, "ID-MADE-A")
    assert reply.status == 201, reply.body
    audits, _ = _records(api, "ID-MADE-A")
    assert audits
    for doc in audits:
        assert doc["actor"] == {"kind": "identity", "id": identity}, doc
        assert doc["on_behalf_of"] == {"kind": "principal", "id": ivy}, doc

    # CASE 3: revoked, its token is refused on its next request.
    code, _, err = _command(api, monkeypatch, capsys, "--revoke-identity", identity)
    assert code == 0, err
    assert _admit(api, token, "ID-MADE-B").status == 401
    assert _records(api, "ID-MADE-B") == ([], [])
    # Revoking it again changes and records nothing.
    assert _command(api, monkeypatch, capsys, "--revoke-identity", identity)[0] == 0

    # CASE 4: each is the command's act, on behalf of the principal, break-glass.
    made, revoked = _identity_docs(api, "audit_log")
    made_event, revoked_event = _identity_docs(api, "event")
    for doc, command in (
        (made, "sortyard-api-create-identity"),
        (made_event, "sortyard-api-create-identity"),
        (revoked, "sortyard-api-revoke-identity"),
        (revoked_event, "sortyard-api-revoke-identity"),
    ):
        assert doc["object"] == {"kind": "acting_identity", "id": identity}, doc
        assert doc["actor"] == {"kind": "system", "id": command}, doc
        assert doc["on_behalf_of"] == {"kind": "principal", "id": ivy}, doc
    assert (made["action"], revoked["action"]) == ("create", "update")
    assert made["break_glass"] is True and revoked["break_glass"] is True
    assert made_event["facts"]["break_glass"] is True
    assert revoked_event["facts"]["break_glass"] is True


def test_an_identity_command_that_cannot_be_done_is_refused_and_writes_nothing(
    api: Api, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """CASE 2 of sy-create-acting-identity-command: rights the principal does not hold; and an
    unknown right, principal or identity, and a principal of several workspaces."""
    from sortyard import principals as p

    jack = _member(api, "jack", "viewer")
    code, out, err = _command(
        api, monkeypatch, capsys, *_create_args("jack-agent", jack, "view,stage.start")
    )
    assert (code, out) == (1, "")
    assert "stage.start" in err
    for args in (
        _create_args("jack-agent", jack, "view,root"),
        _create_args("no-agent", "principal-none", "view"),
        ["--revoke-identity", "identity-none"],
    ):
        code, out, err = _command(api, monkeypatch, capsys, *args)
        assert (code, out) == (1, ""), args
        assert err.startswith("sortyard-api: "), err

    # Which workspace the identity would be for is not guessed.
    with psycopg.connect(api.conninfo) as conn:
        conn.execute(
            "INSERT INTO sortyard.workspace (doc)"
            ' SELECT doc || \'{"id": "ws-second"}\' FROM sortyard.workspace'
            " WHERE id = %s",
            [WS],
        )
        p.add_member(conn, "ws-second", jack, "viewer", actor={"kind": "system", "id": "test"})
        conn.commit()
    code, out, err = _command(api, monkeypatch, capsys, *_create_args("jack-agent", jack, "view"))
    assert (code, out) == (1, "")
    assert "several workspaces" in err

    with psycopg.connect(api.conninfo) as conn:
        assert conn.execute("SELECT id FROM sortyard.acting_identity").fetchall() == []
    assert _identity_docs(api, "audit_log") == [] and _identity_docs(api, "event") == []


@pytest.mark.parametrize(
    "args",
    [
        ["--create-identity", ""],
        ["--create-identity", "a", "--principal", "p", "--kind", "agent"],
        ["--create-identity", "a", "--principal", "p", "--kind", "agent", "--rights", " , "],
        ["--create-identity", "a", "--principal", "p", "--rights", "view"],
        ["--create-identity", "a", "--kind", "agent", "--rights", "view"],
        ["--revoke-identity", ""],
    ],
)
def test_an_incomplete_identity_command_is_a_usage_error(
    args: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    from sortyard.services import api as service

    with pytest.raises(SystemExit) as stopped:
        service.main(args)
    assert stopped.value.code == 2
    assert f"error: {args[0]} needs " in capsys.readouterr().err
