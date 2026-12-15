"""Two-party audit (SY-DEC-028 (4), build entry 5; item sy-two-party-audit-2).

Every AuditLog entry and its ledger Event say who acted (``actor``: the acting identity, or the
principal itself acting directly) and for whom (``on_behalf_of``: the accountable human
principal, the workspace's system principal for a pre-run machine action, or the reserved
``legacy_operator`` for a human operator token), neither empty; and a read of a protected
resource writes a ``read`` entry with both parties and none of the resource's content.

CASES 1 to 5 act through the API and then read the audit log and the ledger; CASE 6 is at the
audit write boundary, where the guard lives.
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterator
from typing import Any

import pytest

from sortyard import principals as p
from sortyard.api import handlers, store
from sortyard.auth.ports import Assertion, Principal, SecondFactor
from sortyard.kernel import capabilities
from tests.api_harness import ITEM, WS, Api, FakeStarts, running_api
from tests.pg import requires_postgres

pytestmark = requires_postgres

LANE = capabilities.load(capabilities.example_text())
SPEC = {
    "outcome": "the backlog holds an entry",
    "acceptance": [{"test": "tests/test_two_party_audit.py", "name": "it is created"}],
}
IDENTITY_HEADER = "X-Sortyard-Acting-Identity"
COUNTS = "SELECT (SELECT count(*) FROM sortyard.audit_log), (SELECT count(*) FROM sortyard.event)"


def assertion(subject: str) -> Assertion:
    now = dt.datetime.now(dt.UTC)
    return Assertion(
        principal=Principal(issuer="https://idp.test/", subject=subject),
        second_factor=SecondFactor(asserted=True, method="otp", at=now, source="claim"),
        issued_at=now,
        expires_at=now + dt.timedelta(hours=1),
    )


@pytest.fixture(scope="module")
def api() -> Iterator[Api]:
    yield from running_api(kernel=handlers.Kernel({LANE.name: LANE}, FakeStarts()))


@pytest.fixture(scope="module")
def person(api: Api) -> tuple[str, str]:
    """A signed-in owner of the workspace: their principal id and session token."""
    with api.db() as conn:
        pid = p.ensure_principal(conn, "https://idp.test/", "olivia")
        p.add_member(conn, WS, pid, "owner", actor={"kind": "system", "id": "bootstrap"})
        session = p.start_session(conn, WS, assertion("olivia"))
    return pid, session.token


def call(
    api: Api,
    method: str,
    rest: str,
    token: str,
    body: Any = None,
    identity: str | None = None,
    header: str = IDENTITY_HEADER,
) -> tuple[int, Any]:
    """One request with a raw token, optionally through an acting identity named in
    ``header``, sent with its name spelled exactly so (http.client keeps a header's casing)."""
    import http.client
    from urllib.parse import urlsplit

    url = urlsplit(f"{api.base}/v1/workspaces/{WS}{rest}")
    headers = {"Authorization": f"Bearer {token}"}
    data = None if body is None else json.dumps(body).encode()
    if data is not None:
        headers["Content-Type"] = "application/json"
    if identity is not None:
        headers[header] = identity
    conn = http.client.HTTPConnection(url.hostname or "localhost", url.port, timeout=10)
    try:
        conn.request(method, url.path, body=data, headers=headers)
        resp = conn.getresponse()
        raw, status = resp.read(), resp.status
    finally:
        conn.close()
    return status, json.loads(raw) if raw else None


def file_entry(api: Api, eid: str, token: str, identity: str | None = None) -> None:
    body = {"id": eid, "project_id": "proj-a", "title": f"Entry {eid}", "spec": SPEC}
    status, answer = call(api, "POST", "/backlog", token, body, identity)
    assert status == 201, answer


def trail(
    api: Api, kind: str, oid: str, action: str = "create", actor: str = "%"
) -> tuple[dict[str, Any], Any]:
    """The object's AuditLog entry for ``action`` (by ``actor``, an id pattern) and the ledger
    Event it refers to."""
    with api.db() as conn:
        rows = conn.execute(
            "SELECT doc FROM sortyard.audit_log WHERE doc -> 'object' ->> 'kind' = %s"
            " AND doc -> 'object' ->> 'id' = %s AND doc ->> 'action' = %s"
            " AND doc -> 'actor' ->> 'id' LIKE %s",
            [kind, oid, action, actor],
        ).fetchall()
        assert len(rows) == 1, rows
        entry = rows[0][0]
        found = conn.execute(
            "SELECT doc FROM sortyard.event WHERE doc -> 'refs' ? %s",
            [f"audit-log:{entry['id']}"],
        ).fetchone()
    return entry, None if found is None else found[0]


def parties(doc: dict[str, Any]) -> tuple[Any, Any, Any]:
    return doc.get("actor"), doc.get("on_behalf_of"), doc.get("acting_identity_id", "absent")


def test_case_1_a_direct_action_records_the_principal_as_both_parties(
    api: Api, person: tuple[str, str]
) -> None:
    pid, token = person
    file_entry(api, "bl-direct", token)
    entry, event = trail(api, "backlog_entry", "bl-direct")
    expected = ({"kind": "operator", "id": pid}, {"kind": "principal", "id": pid}, None)
    assert parties(entry) == expected
    assert event is not None and parties(event) == expected


def test_case_2_an_action_through_an_acting_identity_records_the_identity_and_its_principal(
    api: Api, person: tuple[str, str]
) -> None:
    pid, token = person
    with api.db() as conn:
        owner = p.member(conn, WS, pid)
        assert owner is not None
        twin = p.create_identity(conn, owner, "twin", "olivia-twin", owner.rights)
        agent = p.create_identity(conn, owner, "agent", "olivia-agent", owner.rights)
    file_entry(api, "bl-twin", token, twin.id)
    file_entry(api, "bl-agent", token, agent.id)
    for eid, identity in (("bl-twin", twin.id), ("bl-agent", agent.id)):
        entry, event = trail(api, "backlog_entry", eid)
        expected = (
            {"kind": "identity", "id": identity},
            {"kind": "principal", "id": pid},
            identity,
        )
        assert parties(entry) == expected
        assert event is not None and parties(event) == expected
    # Two identities of one principal are told apart.
    assert twin.id != agent.id
    # Another principal's identity, or a revoked one, is no way in.
    status, answer = call(api, "POST", "/backlog", token, None, "identity-unknown")
    assert status == 403 and answer["reason_code"] == "identity"
    # The header is read in any casing: never silently the person acting directly.
    body = {"id": "bl-cased", "project_id": "proj-a", "title": "Cased", "spec": SPEC}
    status, answer = call(
        api, "POST", "/backlog", token, body, twin.id, "x-SORTYARD-acting-IDENTITY"
    )
    assert status == 201, answer
    entry, _ = trail(api, "backlog_entry", "bl-cased")
    assert parties(entry)[0] == {"kind": "identity", "id": twin.id}


def test_case_2_an_acting_identity_reaches_only_what_its_own_rights_hold(
    api: Api, person: tuple[str, str]
) -> None:
    pid, token = person
    with api.db() as conn:
        owner = p.member(conn, WS, pid)
        assert owner is not None
        starter = p.create_identity(conn, owner, "agent", "olivia-starter", {p.START_STAGE})
        reader = p.create_identity(conn, owner, "agent", "olivia-reader", {p.VIEW})
    # stage.start alone, without view: no protected read, no credential list, no write.
    for method, rest in (("GET", f"/items/{ITEM}"), ("GET", "/credentials")):
        status, answer = call(api, method, rest, token, None, starter.id)
        assert status == 403, (rest, answer)
    body = {"id": "bl-starter", "project_id": "proj-a", "title": "Starter", "spec": SPEC}
    status, answer = call(api, "POST", "/backlog", token, body, starter.id)
    assert status == 403, answer
    # view alone reads, and writes nothing.
    status, answer = call(api, "GET", f"/items/{ITEM}", token, None, reader.id)
    assert status == 200, answer
    body = {"id": "bl-reader", "project_id": "proj-a", "title": "Reader", "spec": SPEC}
    status, answer = call(api, "POST", "/backlog", token, body, reader.id)
    assert status == 403, answer


def test_case_3_a_pre_run_machine_action_records_the_system_principal(api: Api) -> None:
    status, answer = call(
        api,
        "POST",
        "/backlog",
        api.tokens["grooming-agent"],
        {"id": "bl-groomed", "project_id": "proj-a", "title": "Groomed", "spec": SPEC},
    )
    assert status == 201, answer
    entry, event = trail(api, "backlog_entry", "bl-groomed")
    expected = ({"kind": "agent", "id": "sa-groomer"}, {"kind": "system", "id": "system"}, None)
    assert parties(entry) == expected
    assert event is not None and parties(event) == expected


def test_case_4_a_break_glass_operator_token_records_its_named_human_and_the_flag(api: Api) -> None:
    # A person whose principal id is the operator account's id: the token's type decides. The
    # harness's operator token is a break-glass credential issued --on-behalf-of "test-operator"
    # (SY-DEC-028 (4).3, build entry 6): its actions are on behalf of that named human, not the
    # principal whose id happens to collide, and are flagged break_glass.
    with api.db() as conn:
        conn.execute(
            "INSERT INTO sortyard.principal (id, issuer, subject) VALUES (%s, %s, %s)"
            " ON CONFLICT DO NOTHING",
            ["op-operator", "https://idp.test/", "collides"],
        )
        if p.member(conn, WS, "op-operator") is None:
            p.add_member(conn, WS, "op-operator", "member", actor={"kind": "system", "id": "boot"})
    file_entry(api, "bl-breakglass", api.tokens["operator"])
    entry, event = trail(api, "backlog_entry", "bl-breakglass")
    expected = (
        {"kind": "operator", "id": "op-operator"},
        {"kind": "human", "id": "test-operator"},
        None,
    )
    assert parties(entry) == expected
    assert entry.get("break_glass") is True
    assert event is not None and parties(event) == expected
    assert event["facts"].get("break_glass") is True


def test_case_4b_an_operator_token_with_no_named_human_still_records_legacy_operator(
    api: Api,
) -> None:
    """An operator token from before build entry 6 (a row written before this migration, so with
    no on_behalf_of and not break-glass; the NOT VALID constraint lets such a row stand until it
    expires) is still attributed to the reserved legacy_operator, so no party is ever empty, and
    its actions carry no break_glass flag. The row is inserted with the constraint deferred, as
    only the migration's past can produce it."""
    from sortyard.api import auth, store

    with api.db() as conn:
        conn.execute(
            "INSERT INTO sortyard.principal (id, issuer, subject) VALUES (%s, %s, %s)"
            " ON CONFLICT DO NOTHING",
            ["op-operator", "https://idp.test/", "collides"],
        )
        if p.member(conn, WS, "op-operator") is None:
            p.add_member(conn, WS, "op-operator", "member", actor={"kind": "system", "id": "boot"})
        # An operator token row as the release before 0033 wrote it: no on_behalf_of, not
        # break-glass. 0038 refuses such a row now, so it is written with the check absent and
        # the check put back as it was (NOT VALID), sparing the row already there.
        token = auth.issue_operator_token(conn, "rb-operator", on_behalf_of="test-operator").token
        with conn.transaction():
            check = conn.execute(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint"
                " WHERE conname = 'operator_token_names_a_human'"
            ).fetchone()
            assert check is not None and "NOT VALID" in check[0]
            conn.execute(
                "ALTER TABLE sortyard.api_token DROP CONSTRAINT operator_token_names_a_human"
            )
            conn.execute(
                "UPDATE sortyard.api_token SET on_behalf_of = NULL, break_glass = false"
                " WHERE token_sha256 = %s",
                [auth.hash_token(token)],
            )
            conn.execute(
                "ALTER TABLE sortyard.api_token ADD CONSTRAINT operator_token_names_a_human "
                + check[0]
            )
        # The token's authenticated caller names the legacy operator, not an empty party.
        principal = auth.authenticate(conn, token)
        assert principal is not None
        assert principal.break_glass is False and principal.on_behalf_of is None
        assert auth.on_behalf_of(conn, principal) == dict(store.LEGACY_OPERATOR)
    file_entry(api, "bl-legacy", token)
    entry, event = trail(api, "backlog_entry", "bl-legacy")
    expected = (
        {"kind": "operator", "id": "op-operator"},
        {"kind": "legacy_operator", "id": "legacy_operator"},
        None,
    )
    assert parties(entry) == expected
    assert "break_glass" not in entry
    assert event is not None and parties(event) == expected
    assert "break_glass" not in event["facts"]


def reads(api: Api, kind: str, oid: str) -> list[dict[str, Any]]:
    """Every ``read`` AuditLog entry for the object, whoever the actor."""
    with api.db() as conn:
        rows = conn.execute(
            "SELECT doc FROM sortyard.audit_log WHERE doc -> 'object' ->> 'kind' = %s"
            " AND doc -> 'object' ->> 'id' = %s AND doc ->> 'action' = 'read'",
            [kind, oid],
        ).fetchall()
    return [row[0] for row in rows]


def all_reads(api: Api) -> int:
    """How many ``read`` AuditLog entries the test database holds, of every object and actor."""
    with api.db() as conn:
        row = conn.execute(
            "SELECT count(*) FROM sortyard.audit_log WHERE doc ->> 'action' = 'read'"
        ).fetchone()
    assert row is not None
    return int(row[0])


def read_once(
    api: Api,
    rest: str,
    token: str,
    kind: str,
    oid: str,
    expected: tuple[Any, Any, Any],
    identity: str | None = None,
    break_glass: bool = False,
) -> tuple[Any, dict[str, Any]]:
    """GET ``rest`` and the one read entry for the object it added (counting every actor, and
    every read entry in the database). The entry is exactly the audit metadata: its id and
    time, the workspace, the two parties ``expected``, the channel, the action, the object,
    null ``before`` and ``after`` and, for a break-glass caller, the flag; no other field (a
    ``reason``, say) where any of the resource's content could be carried."""
    before, total = reads(api, kind, oid), all_reads(api)
    status, body = call(api, "GET", rest, token, None, identity)
    assert status == 200, (rest, body)
    after = reads(api, kind, oid)
    kept = {e["id"] for e in before}
    added = [e for e in after if e["id"] not in kept]
    assert len(after) == len(before) + 1 and len(added) == 1, (rest, added)
    assert all_reads(api) == total + 1, rest
    entry = added[0]
    actor, on_behalf_of, acting_identity_id = expected
    metadata: dict[str, Any] = {
        "id": entry["id"],
        "workspace_id": WS,
        "ts": entry["ts"],
        "actor": actor,
        "on_behalf_of": on_behalf_of,
        "acting_identity_id": acting_identity_id,
        "channel": "api",
        "action": "read",
        "object": {"kind": kind, "id": oid},
        "before": None,
        "after": None,
    }
    if break_glass:
        metadata["break_glass"] = True
    assert entry == metadata, (rest, entry)
    assert isinstance(entry["id"], str) and entry["id"].startswith("audit")
    assert isinstance(entry["ts"], str) and dt.datetime.fromisoformat(entry["ts"])
    return body, entry


def owner_parties(pid: str) -> tuple[Any, Any, Any]:
    return ({"kind": "operator", "id": pid}, {"kind": "principal", "id": pid}, None)


def test_read_case_1_get_item_adds_one_read_entry_with_both_parties_and_no_content(
    api: Api, person: tuple[str, str]
) -> None:
    pid, token = person
    item, entry = read_once(api, f"/items/{ITEM}", token, "item", ITEM, owner_parties(pid))
    assert parties(entry) == owner_parties(pid)
    assert item["title"] and item["title"] not in json.dumps(entry)


def test_read_case_2_get_item_log_adds_one_read_entry_holding_no_log_line(
    api: Api, person: tuple[str, str]
) -> None:
    pid, token = person
    line = "worker printed: the-secret-log-line-7f3a"
    with api.db() as conn:
        conn.execute(
            "INSERT INTO sortyard.job_log (workspace_id, item_id, dispatch)"
            " VALUES (%s, %s, 1) ON CONFLICT DO NOTHING",
            [WS, ITEM],
        )
        conn.execute(
            "INSERT INTO sortyard.job_log_line"
            " (workspace_id, item_id, dispatch, seq, container, at, text)"
            " VALUES (%s, %s, 1, 1, 'agent', now(), %s) ON CONFLICT DO NOTHING",
            [WS, ITEM, line],
        )
    log, entry = read_once(
        api, f"/items/{ITEM}/log?dispatch=1", token, "item_log", ITEM, owner_parties(pid)
    )
    assert [served["text"] for served in log["lines"]] == [line]  # the read served the line
    assert parties(entry) == owner_parties(pid)
    assert "the-secret-log-line" not in json.dumps(entry)


def test_read_case_3_get_view_adds_one_read_entry_holding_none_of_the_definition(
    api: Api, person: tuple[str, str]
) -> None:
    from sortyard.console import views

    pid, token = person
    view_id, definition = next(iter(sorted(views.builtin_views().items())))
    with api.db() as conn:
        stored = conn.execute(
            "SELECT count(*) FROM sortyard.console_view WHERE workspace_id = %s AND id = %s",
            [WS, view_id],
        ).fetchone()
    assert stored is not None and stored[0] == 0  # the built-in is what is served
    view, entry = read_once(api, f"/views/{view_id}", token, "view", view_id, owner_parties(pid))
    assert view == definition
    assert parties(entry) == owner_parties(pid)
    text = json.dumps(entry)
    assert view["title"] not in text
    assert json.dumps(view["spec"]) not in text and "spec" not in entry


def test_read_case_4_list_credentials_by_break_glass_admin_names_the_human_and_the_flag(
    api: Api,
) -> None:
    expected = (
        {"kind": "operator", "id": "op-admin"},
        {"kind": "human", "id": "test-operator"},
        None,
    )
    _, entry = read_once(
        api, "/credentials", api.tokens["admin"], "credentials", WS, expected, break_glass=True
    )
    assert parties(entry) == expected
    assert entry.get("break_glass") is True


def test_read_case_5_a_read_through_an_acting_identity_names_the_identity_and_its_principal(
    api: Api, person: tuple[str, str]
) -> None:
    pid, token = person
    with api.db() as conn:
        owner = p.member(conn, WS, pid)
        assert owner is not None
        reader = p.create_identity(conn, owner, "agent", "olivia-view-only", {p.VIEW})
    expected = (
        {"kind": "identity", "id": reader.id},
        {"kind": "principal", "id": pid},
        reader.id,
    )
    _, entry = read_once(api, f"/items/{ITEM}", token, "item", ITEM, expected, reader.id)
    assert parties(entry) == expected


def test_read_case_6_a_refused_read_adds_no_read_entry(api: Api, person: tuple[str, str]) -> None:
    pid, token = person
    with api.db() as conn:
        owner = p.member(conn, WS, pid)
        assert owner is not None
        starter = p.create_identity(conn, owner, "agent", "olivia-start-only", {p.START_STAGE})
    from sortyard.console import views

    view_id = min(views.builtin_views())
    for rest in (
        f"/items/{ITEM}",
        f"/items/{ITEM}/log",
        f"/views/{view_id}",
        "/credentials",
    ):
        before = all_reads(api)  # every read entry in the test database, of any object or actor
        status, answer = call(api, "GET", rest, token, None, starter.id)
        assert status == 403, (rest, answer)
        assert all_reads(api) == before, rest


@pytest.mark.parametrize(
    "actor, on_behalf_of",
    [
        ({"kind": "operator", "id": ""}, None),
        ({}, {"kind": "principal", "id": "principal-x"}),
        ({"kind": "operator", "id": "op-x"}, {"kind": "principal", "id": ""}),
        ({"kind": "identity", "id": "identity-nobody"}, None),  # its principal is not found
    ],
)
def test_case_6_an_empty_party_is_refused_and_nothing_is_written(
    api: Api, actor: dict[str, str], on_behalf_of: dict[str, str] | None
) -> None:
    with api.db() as conn:
        before = conn.execute(COUNTS).fetchone()
        with pytest.raises(store.EmptyParty):
            store.audit(
                conn,
                WS,
                actor,
                "update",
                "lane",
                "lane-a",
                None,
                {"max_concurrent_chains": 2},
                on_behalf_of=on_behalf_of,
            )
        if on_behalf_of is None:
            with pytest.raises(store.EmptyParty):
                store.record(
                    conn,
                    WS,
                    actor,
                    "lane",
                    "lane-a",
                    action="update",
                    transition="update",
                    before=None,
                    after={"max_concurrent_chains": 2},
                )
        after = conn.execute(COUNTS).fetchone()
    assert after == before


# Admission (SY-DEC-028 (4).4): admitting an item leaves the AuditLog entry and an `admit` Event
# with the same two parties, through admitItem and admitBacklogEntry alike.


def item_body(iid: str, **over: Any) -> dict[str, Any]:
    return {
        "id": iid,
        "project_id": "proj-a",
        "title": f"Item {iid}",
        "lane": LANE.name,
        "repository": "example/app",
        "spec": SPEC,
        **over,
    }


def admission(api: Api, iid: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The item's create entries and its admit Events."""
    with api.db() as conn:
        entries = conn.execute(
            "SELECT doc FROM sortyard.audit_log WHERE doc -> 'object' ->> 'kind' = 'item'"
            " AND doc -> 'object' ->> 'id' = %s AND doc ->> 'action' = 'create'",
            [iid],
        ).fetchall()
        events = conn.execute(
            "SELECT doc FROM sortyard.event WHERE object_kind = 'item' AND object_id = %s"
            " AND transition = 'admit'",
            [iid],
        ).fetchall()
    return [row[0] for row in entries], [row[0] for row in events]


def admitted_once(api: Api, iid: str) -> tuple[dict[str, Any], dict[str, Any]]:
    entries, events = admission(api, iid)
    assert len(entries) == 1 and len(events) == 1, (entries, events)
    entry, event = entries[0], events[0]
    assert entry["object"] == {"kind": "item", "id": iid}
    assert entry["before"] is None and entry["after"]["id"] == iid
    assert event["object"] == {"kind": "item", "id": iid}
    assert event["transition"] == {"name": "admit", "from": None, "to": None}
    assert f"audit-log:{entry['id']}" in event["refs"]
    return entry, event


def test_admit_case_1_a_signed_in_owner_admits_an_item_as_both_parties(
    api: Api, person: tuple[str, str]
) -> None:
    pid, token = person
    status, answer = call(api, "POST", "/items", token, item_body("it-direct"))
    assert status == 201, answer
    entry, event = admitted_once(api, "it-direct")
    expected = ({"kind": "operator", "id": pid}, {"kind": "principal", "id": pid}, None)
    assert parties(entry) == expected
    assert parties(event) == expected


def test_admit_case_2_through_an_acting_identity_both_record_the_identity(
    api: Api, person: tuple[str, str]
) -> None:
    pid, token = person
    with api.db() as conn:
        owner = p.member(conn, WS, pid)
        assert owner is not None
        twin = p.create_identity(conn, owner, "agent", "olivia-admitter", owner.rights)
    status, answer = call(api, "POST", "/items", token, item_body("it-identity"), twin.id)
    assert status == 201, answer
    entry, event = admitted_once(api, "it-identity")
    expected = ({"kind": "identity", "id": twin.id}, {"kind": "principal", "id": pid}, twin.id)
    assert parties(entry) == expected
    assert parties(event) == expected


def test_admit_case_3_a_break_glass_operator_token_flags_the_admission(api: Api) -> None:
    status, answer = call(api, "POST", "/items", api.tokens["operator"], item_body("it-breakglass"))
    assert status == 201, answer
    entry, event = admitted_once(api, "it-breakglass")
    assert event["on_behalf_of"] == {"kind": "human", "id": "test-operator"}
    assert entry["on_behalf_of"] == {"kind": "human", "id": "test-operator"}
    assert event["facts"].get("break_glass") is True
    assert entry.get("break_glass") is True


def test_admit_case_4_an_identical_retry_writes_no_second_entry_or_event(
    api: Api, person: tuple[str, str]
) -> None:
    _, token = person
    body = item_body("it-retry")
    status, answer = call(api, "POST", "/items", token, body)
    assert status == 201, answer
    status, answer = call(api, "POST", "/items", token, body)
    assert status == 200, answer
    admitted_once(api, "it-retry")


def test_admit_case_5_admitting_a_backlog_entry_records_the_items_admit_event(
    api: Api, person: tuple[str, str]
) -> None:
    pid, token = person
    body = {
        "id": "it-backlog",
        "project_id": "proj-a",
        "title": "From the backlog",
        "spec": SPEC,
        "lane": LANE.name,
        "repository": "example/app",
    }
    status, answer = call(api, "POST", "/backlog", token, body)
    assert status == 201, answer
    status, answer = call(api, "POST", "/backlog/it-backlog/admit", token, {})
    assert status == 201, answer
    entry, event = admitted_once(api, "it-backlog")
    expected = ({"kind": "operator", "id": pid}, {"kind": "principal", "id": pid}, None)
    assert parties(entry) == expected
    assert parties(event) == expected
    # The backlog entry's own admit Event is written as before.
    with api.db() as conn:
        found = conn.execute(
            "SELECT doc FROM sortyard.event WHERE object_kind = 'backlog_entry'"
            " AND object_id = 'it-backlog' AND transition = 'admit'"
        ).fetchall()
    assert len(found) == 1 and parties(found[0][0]) == expected


def test_admit_case_6_a_refused_admission_writes_no_entry_and_no_event(
    api: Api, person: tuple[str, str]
) -> None:
    _, token = person
    status, answer = call(api, "POST", "/items", token, item_body("it-refused", spec={}))
    assert status == 422, answer
    assert admission(api, "it-refused") == ([], [])
