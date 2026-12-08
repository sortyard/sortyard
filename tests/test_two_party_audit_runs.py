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


def _used(w: Any, item: str, pid: str, identity: Any, run: Any, credential: str) -> dict[str, Any]:
    """The one credential use recorded on the run: of ``credential`` (the stored credential the
    run's Job was made with and whose agent ran on it, per the Job's own result), by id and
    workspace scope, never its value, by the worker's service account on behalf of the run's
    principal, with its identity and the run: an AuditLog entry and its Event."""
    (use,) = _uses(w, run["id"])
    both = (WORKER, _principal(pid), identity, run["id"])
    assert _parties(use) == both and _parties(use["event"]) == both, use
    assert use["object"] == {"kind": "credential", "id": credential}
    named = {"credential_id": credential, "credential_scope": "workspace"}
    assert {k: use["after"][k] for k in named} == named
    assert {k: use["event"]["facts"][k] for k in named} == named
    assert (use["after"]["item_id"], use["after"]["attempt"]) == (item, 0)
    assert "sk-flow" not in json.dumps(use)
    return use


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
        _used(w, "TPR1", alice, None, build, "byos/claude/team")
        (entered,) = _moves(w, "TPR1", entered="building")
        assert _parties(entered) == (WORKFLOW, _principal(alice), None, build["id"])
        # The review's Job ran on the workspace's Codex subscription: its own use, on its run.
        review = _first(w, token, "TPR1", "reviewing")
        _used(w, "TPR1", alice, None, review, "byos/codex/team")

    _flow(tmp_path, [flow], check, until=("building", "reviewing", "merged"), stored=True)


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
            use = _used(w, item, alice, ids[which], build, "byos/claude/team")
            seen.add((use["acting_identity_id"], use["run_id"]))
        assert len(seen) == 2 and len({identity for identity, _ in seen}) == 2

    _flow(tmp_path, [flow], check, until=("building", "reviewing"), stored=True)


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
def test_case_4_a_credential_use_records_the_credential_the_job_ran_on_with_both_parties(
    tmp_path: Any,
) -> None:
    """CASE 4: Alice's personal key is what her build run resolves to, but the kernel's Jobs
    run on the workspace's stored credentials only: the use recorded on her run is of the
    credential its Job was made with and ran on (the workspace's Claude subscription), by id
    and scope, never its value, by the worker's service account on behalf of Alice, through
    her acting identity, with the run. No use of her key is recorded: resolved is not used."""
    folk: People = {}
    ids: dict[str, str] = {}

    def flow(w: Any) -> list[str]:
        folk.update(_people(w, ("olivia", "owner"), ("alice", "member")))
        alice, token = folk["alice"]
        _shared(w, folk["olivia"][1], "claude", "subscription", "team")
        _shared(w, folk["olivia"][1], "codex", "subscription", "team")
        folk["mine"] = (_personal(w, alice, token, "claude", "key"), "")
        ids["one"] = _identity(w, alice, "alice-one")
        return [_admit_as(w, token, ids["one"], "TPR4")]

    def check(w: Any) -> None:
        alice, token = folk["alice"]
        build = _first(w, token, "TPR4")
        assert build["credential_id"] == folk["mine"][0]  # resolved, not what the Job ran on
        use = _used(w, "TPR4", alice, ids["one"], build, "byos/claude/team")
        assert use["after"]["provider"] == "claude"
        assert folk["mine"][0] not in json.dumps(_uses(w, build["id"]))

    _flow(tmp_path, [flow], check, until=("building", "reviewing"), stored=True)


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


@requires_postgres
def test_case_1_a_timed_out_build_that_pushed_is_audited_before_a_later_dispatch() -> None:
    """CASE 1: a build Job whose agent was stopped at its limit pushed its work after its stay
    had ended (its result was never observed); the item's later dispatch deletes that Job, and
    before it does it reads the Job's result: the push and report are recorded on the earlier
    run, as the worker's service account on behalf of the run's principal (the lane's launcher
    on the strict Kubernetes fake, with the kernel's recorders on the database)."""
    from datetime import UTC, datetime

    from psycopg.types.json import Jsonb

    from sortyard import credential_precedence as cp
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
            first = call("ITEM-1", "building", 1) | {"limit_seconds": 3600.0, "deadline": deadline}
            assert launcher.launch(first) is None
            stopped = "the agent command was stopped at its limit; its work was pushed"
            message = result("failed", reason=stopped, timeout=True, pushed=HEAD)
            name = job_name(TENANT, "ITEM-1", 1)
            w.cluster.finish(name, message, exit_code=1)
            # The stay ended at its limit, unobserved: the item's next dispatch is launched.
            later = call("ITEM-1", "building", 2) | {"limit_seconds": 3600.0, "deadline": deadline}
            assert launcher.launch(later) is None
            assert launcher._jobs.get(name) is None  # the earlier Job is gone
            did = sorted(
                _audited(connect, TENANT, run_id, ("push", "report")), key=lambda d: d["action"]
            )
            job = {"stage": "build", "attempt": 0, "job": name}
            assert [(d["action"], d["after"]) for d in did] == [
                ("push", {"head": HEAD, **job}),
                ("report", {"outcome": "failed", **job}),
            ]
            both = (WORKER, _principal(alice_id), None, run_id)
            for entry in did:
                assert _parties(entry) == both and _parties(entry["event"]) == both


@requires_postgres
def test_case_4_a_command_that_could_not_be_launched_records_no_credential_use(
    tmp_path: Any,
) -> None:
    """CASE 4: Alice's build Job is made with the workspace's Claude subscription, but its agent
    command cannot be launched (its executable is missing): the agent never ran, so no use of
    the credential is recorded on her run, though the worker's failed report is (through the
    API and the kernel service on the strict fakes)."""
    import asyncio
    import re

    from tests.runtime_harness import Service, drive, world
    from tests.test_credential_precedence import _providers

    folk: People = {}

    async def run() -> None:
        actions = {"build": "commit:feature.txt", "fix": "commit:fix.txt", "review": "review"}
        async with world(tmp_path, adopted=None, actions=actions, stored=True) as w:
            w.env["SORTYARD_CREDENTIAL_WORKSPACE"] = WS
            _providers(w, actions)
            config = w.root / "worker.toml"
            text = config.read_text()
            # The claude provider's command names an executable that is not there.
            text, count = re.subn(
                r'(\[providers\.claude\]\nargv = \[)"[^"]*"',
                r'\1"/nonexistent/sortyard-agent"',
                text,
            )
            assert count == 1
            config.write_text(text)
            service = Service(w)
            try:
                folk.update(_people(w, ("olivia", "owner"), ("alice", "member")))
                _shared(w, folk["olivia"][1], "claude", "subscription", "team")
                _shared(w, folk["olivia"][1], "codex", "subscription", "team")
                _admit(w, folk["alice"][1], "TPR4-UNRUN")

                await drive(
                    w, service, lambda: _reports_of(w, "TPR4-UNRUN") > 0, "the build's report"
                )
            finally:
                await service.kill()
            alice, token = folk["alice"]
            build = _first(w, token, "TPR4-UNRUN")
            assert build["principal_id"] == alice
            (report,) = _worker_did(w, "TPR4-UNRUN", alice, None, build, pushed=False)
            assert report["after"]["outcome"] == "failed"
            assert _uses(w, build["id"]) == []  # the agent never ran: no credential use

    asyncio.run(run())


def _reports_of(w: Any, item: str) -> int:
    """How many worker reports are recorded on the item's runs so far."""
    with w.connect() as conn:
        row = conn.execute(
            "SELECT count(*) FROM sortyard.audit_log WHERE workspace_id = %s"
            " AND action = 'report' AND doc -> 'object' ->> 'id' = %s",
            [WS, item],
        ).fetchone()
    return int(row[0]) if row else 0
