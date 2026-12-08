"""Two-party audit on a stage run (sy-two-party-audit-run-binding; SY-DEC-028 (4).1, build
entry 5).

An action a service account takes on a stage run records actor = the service account,
on_behalf_of = the principal the run is bound to, and the run's acting_identity_id and run_id,
taken from the run itself, not from the item's latest activity; every credential use records the
same plus the credential's id and scope.

The flows go through the API (people sign in, set credentials, admit items, directly or through
an acting identity) and the kernel service runs the item on the strict fakes of
tests/runtime_harness.py (the lane's real path). The run is read back with GET /items/{id}/runs,
and what was recorded of it from the ledger and the AuditLog.
"""

from __future__ import annotations

import http.client
import json
from typing import Any
from urllib.parse import urlsplit

from sortyard import principals as p
from tests.pg import requires_postgres
from tests.test_credential_precedence import (
    WS,
    People,
    _admit,
    _first,
    _flow,
    _people,
    _personal,
    _setting,
    _shared,
)

WORKER = {"kind": "agent", "id": "sortyard-worker"}
WORKFLOW = {"kind": "system", "id": "item-workflow"}
IDENTITY_HEADER = "X-Sortyard-Acting-Identity"


def _admit_as(w: Any, token: str, identity: str, item: str) -> str:
    """Admit ``item`` through the person's acting identity ``identity`` (the header)."""
    from tests.runtime_harness import REPO, spec

    body = {
        "id": item,
        "project_id": "proj-a",
        "title": f"Item {item}",
        "lane": "walwarden",
        "repository": REPO,
        "spec": spec(),
        "needs": ["secret:MODEL_API_KEY"],
    }
    url = urlsplit(f"{w.api.base}/v1/workspaces/{WS}/items")
    conn = http.client.HTTPConnection(url.hostname or "localhost", url.port, timeout=10)
    try:
        conn.request(
            "POST",
            url.path,
            body=json.dumps(body).encode(),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                IDENTITY_HEADER: identity,
            },
        )
        resp = conn.getresponse()
        status, raw = resp.status, resp.read()
    finally:
        conn.close()
    assert status == 201, raw
    return item


def _events(w: Any, item: str) -> list[dict[str, Any]]:
    """The item's ledger Events, in ledger order."""
    with w.connect() as conn:
        rows = conn.execute(
            "SELECT doc FROM sortyard.event WHERE workspace_id = %s AND object_kind = 'item'"
            " AND object_id = %s ORDER BY seq",
            [WS, item],
        ).fetchall()
    return [row[0] for row in rows]


def _moves(w: Any, item: str, *, left: str | None = None, entered: str | None = None) -> list[Any]:
    return [
        e
        for e in _events(w, item)
        if (left is None or e["transition"]["from"] == left)
        and (entered is None or e["transition"]["to"] == entered)
    ]


def _uses(w: Any, run_id: str, actions: tuple[str, ...] = ("use",)) -> list[dict[str, Any]]:
    """The AuditLog entries of ``actions`` (a credential use) on the run, and each one's
    Event."""
    return _audited(w.connect, WS, run_id, actions)


def _audited(connect: Any, ws: str, run_id: str, actions: tuple[str, ...]) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT doc FROM sortyard.audit_log WHERE workspace_id = %s AND action = ANY(%s)"
            " AND doc ->> 'run_id' = %s ORDER BY recorded_at, id",
            [ws, list(actions), run_id],
        ).fetchall()
        entries = [row[0] for row in rows]
        for entry in entries:
            found = conn.execute(
                "SELECT doc FROM sortyard.event WHERE doc -> 'refs' ? %s",
                [f"audit-log:{entry['id']}"],
            ).fetchone()
            assert found is not None, entry
            entry["event"] = found[0]
    return entries


def _parties(doc: dict[str, Any]) -> tuple[Any, ...]:
    return (
        doc.get("actor"),
        doc.get("on_behalf_of"),
        doc.get("acting_identity_id", "absent"),
        doc.get("run_id", "absent"),
    )


def _principal(pid: str) -> dict[str, str]:
    return {"kind": "principal", "id": pid}


def _identity(w: Any, pid: str, name: str) -> str:
    """An acting identity of ``pid`` with all of its rights."""
    with w.connect() as conn:
        member = p.member(conn, WS, pid)
        assert member is not None
        identity = p.create_identity(conn, member, "agent", name, member.rights)
        conn.commit()
    return identity.id


def _worker_did(
    w: Any, item: str, pid: str, identity: Any, run: Any, *, pushed: bool
) -> list[dict[str, Any]]:
    """The worker's push (when its Job pushed) and report on the run, as its Job's own result
    shows them, are the worker's service account's, on behalf of the run's principal, with its
    identity and the run: each an AuditLog entry and its Event."""
    did = _uses(w, run["id"], ("push", "report"))
    did.sort(key=lambda entry: entry["action"])  # one transaction records both: push, report
    assert [d["action"] for d in did] == (["push", "report"] if pushed else ["report"]), did
    for entry in did:
        both = (WORKER, _principal(pid), identity, run["id"])
        assert _parties(entry) == both and _parties(entry["event"]) == both, entry
        assert entry["object"] == {"kind": "item", "id": item}
    return did


@requires_postgres
def test_case_1_a_worker_action_on_a_direct_run_records_service_account_principal_and_run(
    tmp_path: Any,
) -> None:
    """CASE 1: a build run started by Alice directly: the worker's push/report and the
    credential use record actor = the worker's service account, on_behalf_of = Alice,
    acting_identity_id null, run_id = the run."""
    folk: People = {}

    def flow(w: Any) -> list[str]:
        folk.update(_people(w, ("olivia", "owner"), ("alice", "member")))
        _shared(w, folk["olivia"][1], "claude", "subscription", "team")
        _shared(w, folk["olivia"][1], "codex", "subscription", "team")
        return [_admit(w, folk["alice"][1], "TPR1")]

    def check(w: Any) -> None:
        alice, token = folk["alice"]
        build = _first(w, token, "TPR1")
        assert (build["principal_id"], build["acting_identity_id"]) == (alice, None)
        push, report = _worker_did(w, "TPR1", alice, None, build, pushed=True)
        assert push["after"]["head"] and report["after"]["outcome"] == "built"
        (entered,) = _moves(w, "TPR1", entered="building")
        assert _parties(entered) == (WORKFLOW, _principal(alice), None, build["id"])

    _flow(tmp_path, [flow], check, until=("building", "reviewing"))


@requires_postgres
def test_case_2_acting_identities_of_one_principal_are_told_apart(tmp_path: Any) -> None:
    """CASE 2: runs started through Alice's acting identities record the same, with
    acting_identity_id = the identity; two identities of Alice, run by the one worker service
    account, are told apart by acting_identity_id and run_id."""
    folk: People = {}
    ids: dict[str, str] = {}

    def flow(w: Any) -> list[str]:
        folk.update(_people(w, ("olivia", "owner"), ("alice", "member")))
        _shared(w, folk["olivia"][1], "claude", "subscription", "team")
        _shared(w, folk["olivia"][1], "codex", "subscription", "team")
        alice, token = folk["alice"]
        ids["one"] = _identity(w, alice, "alice-one")
        ids["two"] = _identity(w, alice, "alice-two")
        return [
            _admit_as(w, token, ids["one"], "TPR2-ONE"),
            _admit_as(w, token, ids["two"], "TPR2-TWO"),
        ]

    def check(w: Any) -> None:
        alice, token = folk["alice"]
        seen = set()
        for item, which in (("TPR2-ONE", "one"), ("TPR2-TWO", "two")):
            build = _first(w, token, item)
            assert (build["principal_id"], build["acting_identity_id"]) == (alice, ids[which])
            for entry in _worker_did(w, item, alice, ids[which], build, pushed=True):
                seen.add((entry["acting_identity_id"], entry["run_id"]))
        assert len(seen) == 2 and len({identity for identity, _ in seen}) == 2

    _flow(tmp_path, [flow], check, until=("building", "reviewing"))


@requires_postgres
def test_case_3_automatic_transitions_record_the_inherited_binding(tmp_path: Any) -> None:
    """CASE 3: review after build is an automatic transition: what is recorded on the review
    run is on behalf of Alice, who started the build, though Bob acted on the item last."""
    folk: People = {}

    def flow(w: Any) -> list[str]:
        folk.update(_people(w, ("olivia", "owner"), ("alice", "member"), ("bob", "member")))
        _shared(w, folk["olivia"][1], "claude", "subscription", "team")
        _shared(w, folk["olivia"][1], "codex", "subscription", "team")
        item = _admit(w, folk["alice"][1], "TPR3")
        # Bob's action on the item: the item's latest actor, not the one its runs act for.
        _setting(w, folk["bob"][1], f"/items/{item}/credential-settings", None, None)
        return [item]

    def check(w: Any) -> None:
        alice, token = folk["alice"]
        build = _first(w, token, "TPR3")
        review = _first(w, token, "TPR3", "reviewing")
        assert review["bound_by"] == "inherit" and review["principal_id"] == alice
        (entered,) = _moves(w, "TPR3", entered="reviewing")
        assert _parties(entered) == (WORKFLOW, _principal(alice), None, review["id"])
        (report,) = _worker_did(w, "TPR3", alice, None, review, pushed=False)
        assert report["after"]["outcome"] == "findings"
        assert review["id"] != build["id"]
        # The review's findings start a fix at once: its dispatch names its own inherited run.
        fix = _first(w, token, "TPR3", "fixing")
        assert fix["bound_by"] == "inherit" and fix["id"] not in (build["id"], review["id"])
        (dispatched,) = _moves(w, "TPR3", left="reviewing", entered="fixing")
        assert _parties(dispatched) == (WORKFLOW, _principal(alice), None, fix["id"])

    # The review finds something: the reviewer's report leaves the review stay for a fix.
    _flow(
        tmp_path,
        [flow],
        check,
        until=("building", "reviewing", "fixing"),
        review="review-nitpick",
    )


@requires_postgres
def test_case_4_a_credential_resolved_for_a_run_but_not_given_to_its_job_is_not_recorded_used(
    tmp_path: Any,
) -> None:
    """CASE 4: Alice's personal key is what her build run resolves to, but the kernel's Jobs
    here run on the lane's secrets (no stored credential reaches a Job): no use of her key, or
    of any stored credential, is recorded for the run. What is recorded is what a Job got."""
    folk: People = {}

    def flow(w: Any) -> list[str]:
        folk.update(_people(w, ("olivia", "owner"), ("alice", "member")))
        alice, token = folk["alice"]
        _shared(w, folk["olivia"][1], "claude", "subscription", "team")
        _shared(w, folk["olivia"][1], "codex", "subscription", "team")
        folk["mine"] = (_personal(w, alice, token, "claude", "key"), "")
        return [_admit(w, token, "TPR4")]

    def check(w: Any) -> None:
        _, token = folk["alice"]
        build = _first(w, token, "TPR4")
        assert build["credential_id"] == folk["mine"][0]  # resolved, not what the Job ran on
        assert _uses(w, build["id"]) == []

    _flow(tmp_path, [flow], check, until=("building", "reviewing"))


@requires_postgres
def test_case_4_each_job_attempt_records_the_credential_it_ran_on_with_both_parties() -> None:
    """CASE 4: each worker Job attempt of a run records the stored credential that Job was
    made with, by id and scope (never its value), by the worker's service account on behalf of
    the run's principal, with its acting identity and the run: a capacity failover to another
    credential is a second use, of that credential, on the same run (the lane's launcher on
    the strict Kubernetes fake and the store's credentials)."""
    from datetime import UTC, datetime

    from psycopg.types.json import Jsonb

    from sortyard import credential_precedence as cp
    from sortyard.lane.worker import job_name
    from tests import kernel_db
    from tests.api_harness import INSTALLATION
    from tests.test_lane_worker import TENANT, call, result, stored_world

    for connect in kernel_db.database():
        with stored_world(connect) as (w, store):
            w.stored["build"] = ("claude", "opus", None)
            store.put("byok/anthropic/default", {"ANTHROPIC_API_KEY": b"sk-USED-ONE"})
            store.put("byok/anthropic/spare", {"ANTHROPIC_API_KEY": b"sk-USED-TWO"})
            run_id = cp.run_id_of(TENANT, "ITEM-1", "build", 1)
            with connect() as conn:
                ws = {"id": TENANT, "installation_id": INSTALLATION["id"], "name": TENANT}
                conn.execute("INSERT INTO sortyard.workspace (doc) VALUES (%s)", [Jsonb(ws)])
                alice_id = p.ensure_principal(conn, "https://idp.example", "alice")
                owner = p._make_owner(conn, TENANT, alice_id)
                identity = p.create_identity(conn, owner, "agent", "alice-one", owner.rights).id
                cp.bind_run(
                    conn,
                    workspace_id=TENANT,
                    item_id="ITEM-1",
                    stage="build",
                    principal_id=alice_id,
                    acting_identity_id=identity,
                    action="start",
                    run_id=run_id,
                )
            launcher = w.launcher()
            launcher._used = cp.credential_uses(connect)  # as the kernel's runtime builds it
            deadline = datetime.fromtimestamp(w.now + 3600, UTC)
            stay = call("ITEM-1", "building", 1) | {"limit_seconds": 3600.0, "deadline": deadline}
            first = job_name(TENANT, "ITEM-1", 1)
            assert launcher.launch(stay) is None
            assert launcher.launch(stay) is None  # launched again: the same attempt, once
            reset = datetime.fromtimestamp(w.now + 7200, UTC).isoformat()
            w.cluster.finish(first, result("capacity", reset=reset))
            w.now += 600
            assert launcher.observe(stay) is None  # handed on to `spare`, same stay

            with connect() as conn:
                rows = conn.execute(
                    "SELECT doc FROM sortyard.audit_log WHERE workspace_id = %s"
                    " AND action = 'use' AND doc ->> 'run_id' = %s ORDER BY recorded_at, id",
                    [TENANT, run_id],
                ).fetchall()
                uses = [row[0] for row in rows]
                found = [
                    conn.execute(
                        "SELECT doc FROM sortyard.event WHERE doc -> 'refs' ? %s",
                        [f"audit-log:{use['id']}"],
                    ).fetchone()
                    for use in uses
                ]
            assert all(row is not None for row in found)
            events = [row[0] for row in found if row is not None]
            alice = (WORKER, _principal(alice_id), identity, run_id)
            assert [u["object"]["id"] for u in uses] == [
                "byok/anthropic/default",
                "byok/anthropic/spare",
            ]
            for attempt, (use, event) in enumerate(zip(uses, events, strict=True)):
                assert _parties(use) == alice and _parties(event) == alice
                assert use["object"]["kind"] == "credential"
                named = {"credential_id": use["object"]["id"], "credential_scope": "workspace"}
                assert {k: use["after"][k] for k in named} == named
                assert use["after"]["attempt"] == attempt
                assert {k: event["facts"][k] for k in named} == named
                assert "sk-USED" not in json.dumps([use, event])


@requires_postgres
def test_case_1_a_build_stopped_at_its_limit_that_pushed_records_its_push_and_report() -> None:
    """CASE 1: a build Job whose agent was stopped at its limit pushes its committed work, then
    reports a failed result naming the head it pushed: the push and the report are recorded,
    as the worker's service account on behalf of the run's principal, from that Job's own
    result, though the outcome the workflow takes is the stay's failure. A Job still running
    records nothing yet (the lane's launcher on the strict Kubernetes fake)."""
    from datetime import UTC, datetime

    from psycopg.types.json import Jsonb

    from sortyard import credential_precedence as cp
    from sortyard.kernel.item import ENDED
    from sortyard.lane.worker import job_name
    from tests import kernel_db
    from tests.api_harness import INSTALLATION
    from tests.test_lane_worker import HEAD, TENANT, call, result, stored_world

    for connect in kernel_db.database():
        with stored_world(connect) as (w, _store):
            run_id = cp.run_id_of(TENANT, "ITEM-1", "build", 1)
            with connect() as conn:
                ws = {"id": TENANT, "installation_id": INSTALLATION["id"], "name": TENANT}
                conn.execute("INSERT INTO sortyard.workspace (doc) VALUES (%s)", [Jsonb(ws)])
                alice_id = p.ensure_principal(conn, "https://idp.example", "alice")
                p._make_owner(conn, TENANT, alice_id)
                cp.bind_run(
                    conn,
                    workspace_id=TENANT,
                    item_id="ITEM-1",
                    stage="build",
                    principal_id=alice_id,
                    acting_identity_id=None,
                    action="start",
                    run_id=run_id,
                )
            launcher = w.launcher()
            launcher._acted = cp.worker_acts(connect)  # as the kernel's runtime builds it
            deadline = datetime.fromtimestamp(w.now + 3600, UTC)
            stay = call("ITEM-1", "building", 1) | {"limit_seconds": 3600.0, "deadline": deadline}
            assert launcher.launch(stay) is None
            assert launcher.observe(stay) is None  # running: nothing done yet
            assert _audited(connect, TENANT, run_id, ("push", "report")) == []
            stopped = "the agent command was stopped at its limit; its work was pushed"
            message = result("failed", reason=stopped, timeout=True, pushed=HEAD)
            w.cluster.finish(job_name(TENANT, "ITEM-1", 1), message, exit_code=1)
            reply = launcher.observe(stay)
            assert reply is not None and reply["outcome"] == ENDED
            assert launcher.observe(stay) is not None  # observed again: recorded once
            did = sorted(
                _audited(connect, TENANT, run_id, ("push", "report")), key=lambda d: d["action"]
            )
            job = {"stage": "build", "attempt": 0, "job": job_name(TENANT, "ITEM-1", 1)}
            assert [(d["action"], d["after"]) for d in did] == [
                ("push", {"head": HEAD, **job}),
                ("report", {"outcome": "failed", **job}),
            ]
            both = (WORKER, _principal(alice_id), None, run_id)
            for entry in did:
                assert _parties(entry) == both and _parties(entry["event"]) == both
