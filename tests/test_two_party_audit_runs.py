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
import pathlib
import time
from typing import Any
from urllib.parse import urlsplit

import pytest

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
        # The worker's push and report are the workflow's service account's, not a person's:
        # the item merged with no hand, as the exit report reads it.
        from datetime import UTC, datetime, timedelta

        from sortyard.report import exit_report

        with w.connect() as conn:
            now = datetime.now(UTC)
            said = exit_report.report(
                conn, WS, "proj-a", now - timedelta(days=1), now + timedelta(days=1)
            )
        (ended,) = [entry for entry in said["items"] if entry["item"] == "TPR1"]
        assert ended["merged"] and ended["operator_acts"] == [], ended["operator_acts"]
        assert not ended["operator_action"] and ended["hands_off"]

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
        # The automatic transition has its AuditLog entry, with the same inherited binding.
        moved = [
            entry
            for entry in _uses(w, review["id"], ("update",))
            if entry["after"]["state"] == "reviewing"
        ]
        (audit,) = moved
        assert _parties(audit) == (WORKFLOW, _principal(alice), None, review["id"])
        assert audit["object"] == {"kind": "item", "id": "TPR3"}
        assert audit["before"] == {"state": entered["transition"]["from"]}
        assert audit["event"]["id"] == entered["id"]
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
def test_case_4_a_use_stands_though_the_agent_rewrote_its_termination_log(tmp_path: Any) -> None:
    """CASE 4 (one evidence rule): Alice admits an item through the API; code her build's agent
    ran rewrote the agent container's termination log (it runs as the entry point's user, so
    it can), leaving no credential-use record there. The use is recorded all the same, once,
    from the line the worker printed to the Job's kept log when the agent process started:
    the credential id and the scope captured at selection, both parties and the run."""
    folk: People = {}

    def rewritten(brief: Any, text: str, status: int, agent: Any) -> Any:
        if brief["mode"] == "build":
            agent = {**agent, "agent": json.dumps({"outcome": "agent-ended", "status": "0"})}
        return text, status, agent

    def flow(w: Any) -> list[str]:
        folk.update(_people(w, ("olivia", "owner"), ("alice", "member")))
        _shared(w, folk["olivia"][1], "claude", "subscription", "team")
        _shared(w, folk["olivia"][1], "codex", "subscription", "team")
        w.ends = rewritten
        return [_admit(w, folk["alice"][1], "TPR4W")]

    def check(w: Any) -> None:
        alice, token = folk["alice"]
        build = _first(w, token, "TPR4W")
        _used(w, "TPR4W", alice, None, build, "byos/claude/team")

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
            pod = w.cluster._pod_of(job_name(TENANT, "ITEM-1", 1))["metadata"]["name"]
            reply = launcher.observe(stay)
            assert reply is not None and reply["outcome"] == ENDED
            assert launcher.observe(stay) is not None  # observed again: recorded once
            did = sorted(
                _audited(connect, TENANT, run_id, ("push", "report")), key=lambda d: d["action"]
            )
            # Kept by the pod that wrote it.
            job = {"stage": "build", "attempt": 0, "job": job_name(TENANT, "ITEM-1", 1), "pod": pod}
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
            pod = w.cluster._pod_of(name)["metadata"]["name"]
            # The stay ended at its limit, unobserved: the item's next dispatch is launched.
            later = call("ITEM-1", "building", 2) | {"limit_seconds": 3600.0, "deadline": deadline}
            assert launcher.launch(later) is None
            assert launcher._jobs.get(name) is None  # the earlier Job is gone
            did = sorted(
                _audited(connect, TENANT, run_id, ("push", "report")), key=lambda d: d["action"]
            )
            job = {"stage": "build", "attempt": 0, "job": name, "pod": pod}
            assert [(d["action"], d["after"]) for d in did] == [
                ("push", {"head": HEAD, **job}),
                ("report", {"outcome": "failed", **job}),
            ]
            both = (WORKER, _principal(alice_id), None, run_id)
            for entry in did:
                assert _parties(entry) == both and _parties(entry["event"]) == both


@requires_postgres
def test_case_6_a_command_that_could_not_be_launched_records_no_credential_use(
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


SLOT = "byok/anthropic/team"


def _lane(connect: Any) -> Any:
    """The lane's launcher on the strict Kubernetes fake and the credential store, with the
    kernel's recorders on the database, as the kernel's runtime builds it; Alice owns the
    workspace and the build run of ITEM-1's dispatches 1 and 2 is bound to her directly. A
    stored key is the Job's credential. Yields (world, launcher, alice, the stay of dispatch
    ``n``)."""
    import contextlib
    from datetime import UTC, datetime

    from psycopg.types.json import Jsonb

    from sortyard import credential_precedence as cp
    from tests.api_harness import INSTALLATION
    from tests.test_lane_worker import TENANT, call, stored_world

    @contextlib.contextmanager
    def lane() -> Any:
        with stored_world(connect) as (w, store):
            with connect() as conn:
                ws = {"id": TENANT, "installation_id": INSTALLATION["id"], "name": TENANT}
                conn.execute("INSERT INTO sortyard.workspace (doc) VALUES (%s)", [Jsonb(ws)])
                alice = p.ensure_principal(conn, "https://idp.example", "alice")
                p._make_owner(conn, TENANT, alice)
                for dispatch in (1, 2, 3, 4):
                    cp.bind_run(
                        conn,
                        workspace_id=TENANT,
                        item_id="ITEM-1",
                        stage="build",
                        principal_id=alice,
                        acting_identity_id=None,
                        action="start",
                        run_id=cp.run_id_of(TENANT, "ITEM-1", "build", dispatch),
                    )
            store.put(SLOT, {"ANTHROPIC_API_KEY": b"sk-STORED-VALUE"})
            w.stored["build"] = ("claude", "opus", None)
            launcher = w.launcher()
            launcher._acted = cp.worker_acts(connect)
            launcher._used = cp.credential_uses(connect)
            deadline = datetime.fromtimestamp(w.now + 3600, UTC)

            def stay(n: int) -> Any:
                return call("ITEM-1", "building", n) | {
                    "limit_seconds": 3600.0,
                    "deadline": deadline,
                }

            yield w, launcher, alice, stay

    return lane()


def _start_key(w: Any, name: str) -> str:
    """The start key the Job's pod gives its clone and push containers (never its agent)."""
    from sortyard.lane.worker import START_KEY_ENV

    spec = w.cluster.get("job", name)["spec"]["template"]["spec"]
    (agent,) = [c for c in spec["containers"] if c["name"] == "agent"]
    assert START_KEY_ENV not in {v["name"] for v in agent.get("env") or ()}
    (key,) = [v["value"] for v in spec["initContainers"][0]["env"] if v["name"] == START_KEY_ENV]
    return str(key)


def _started(w: Any, dispatch: int) -> str:
    """Push's termination message once the Job's agent process is about to start: the worker's
    own `_hand_over` and `_carry`, from the brief the Job was published with."""
    import tempfile

    with tempfile.TemporaryDirectory() as kept:
        return _carried(w, dispatch, pathlib.Path(kept))[1]


def _with_use(text: str, carried: str) -> str:
    """Push's final result `text`, carrying the use record it carried (`carried`), as push's
    entry point writes it."""
    return carried + "\n" + text


def _lane_uses(connect: Any, dispatch: int) -> list[dict[str, Any]]:
    from sortyard import credential_precedence as cp
    from tests.test_lane_worker import TENANT

    return _audited(connect, TENANT, cp.run_id_of(TENANT, "ITEM-1", "build", dispatch), ("use",))


@requires_postgres
def test_case_4_the_scope_recorded_is_the_one_captured_at_selection() -> None:
    """CASE 4: the use records the credential id and the scope captured when the Job's
    credential was selected, both parties and the run; the slot deleted and claimed again as
    a personal one while the Job runs does not change the scope recorded."""
    from tests import kernel_db
    from tests.test_lane_worker import TENANT, result

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, alice, stay):
            from sortyard.lane.worker import job_name

            assert launcher.launch(stay(1)) is None
            agent = _started(w, 1)
            # While the Job runs, the slot is claimed again as Alice's personal credential.
            with connect() as conn:
                conn.execute(
                    "INSERT INTO sortyard.model_credential (id, workspace_id, scope, owner_id,"
                    " provider, kind, name, slot) VALUES (%s, %s, 'personal', %s, 'claude',"
                    " 'key', 'team', %s)",
                    [SLOT, TENANT, alice, SLOT],
                )
            name = job_name(TENANT, "ITEM-1", 1)
            w.cluster.finish(name, result("built", pushed=None), messages={"witness": agent})
            assert launcher.observe(stay(1)) is not None
            (use,) = _lane_uses(connect, 1)
            named = {"credential_id": SLOT, "credential_scope": "workspace"}
            assert {k: use["after"][k] for k in named} == named
            assert {k: use["event"]["facts"][k] for k in named} == named
            run = use["run_id"]
            both = (WORKER, _principal(alice), None, run)
            assert _parties(use) == both and _parties(use["event"]) == both
            assert (use["after"]["attempt"], use["after"]["job"]) == (0, name)
            assert "sk-STORED-VALUE" not in json.dumps(use)


@requires_postgres
def test_case_6_no_start_no_use(tmp_path: Any) -> None:
    """CASE 4a: a Pod that never starts, and an agent step whose seal check refuses the
    credential, record no credential use (a command that cannot be launched: the test above
    through the API)."""
    import os

    from sortyard.lane.jobs import BRIEF_KEY
    from sortyard.lane.worker import job_name
    from sortyard.services import worker as entry
    from tests import kernel_db
    from tests.test_lane_worker import TENANT, result

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            # The pod never started: the Job failed at its deadline with no pod.
            assert launcher.launch(stay(1)) is None
            w.cluster.fail(job_name(TENANT, "ITEM-1", 1))
            assert launcher.observe(stay(1)) is not None
            assert _lane_uses(connect, 1) == []
            # The seal check refuses the credential: the worker's agent step writes no record.
            assert launcher.launch(stay(2)) is None
            name = job_name(TENANT, "ITEM-1", 2)
            brief = w.cluster.get("configmap", name)["data"][BRIEF_KEY]
            assert json.loads(brief)["credential_use"]["credential_id"] == SLOT
            (tmp_path / "brief.json").write_text(brief)
            (tmp_path / "work").mkdir()
            saved = dict(os.environ)
            os.environ.update(
                {
                    entry.BRIEF_ENV: str(tmp_path / "brief.json"),
                    entry.WORK_ENV: str(tmp_path / "work"),
                    entry.RESULT_ENV: str(tmp_path / "agent.json"),
                    entry.SEAL_ENV: "the-write-chosen",
                    entry.SEALED_ENV: "another-write",
                }
            )
            try:
                assert entry.main(["agent"]) == 0
            finally:
                os.environ.clear()
                os.environ.update(saved)
            agent = (tmp_path / "agent.json").read_text()
            assert json.loads(agent)["outcome"] == "failed" and "used" not in agent
            w.cluster.finish(
                name, result("failed", reason="no agent"), exit_code=1, messages={"agent": agent}
            )
            assert launcher.observe(stay(2)) is not None
            assert _lane_uses(connect, 2) == []


@requires_postgres
def test_case_5_an_agent_that_started_records_its_use_though_push_never_wrote() -> None:
    """CASE 4b: the agent started, then the push container was killed before writing its
    result: exactly one credential-use record for that attempt, however often it is seen."""
    from sortyard.lane.worker import job_name
    from tests import kernel_db
    from tests.test_lane_worker import TENANT

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, alice, stay):
            assert launcher.launch(stay(1)) is None
            name = job_name(TENANT, "ITEM-1", 1)
            w.cluster.finish(name, "", exit_code=137, messages={"witness": _started(w, 1)})
            assert launcher.observe(stay(1)) is not None
            assert launcher.observe(stay(1)) is not None  # seen again: still one
            (use,) = _lane_uses(connect, 1)
            assert _parties(use)[:3] == (WORKER, _principal(alice), None)
            assert use["after"]["credential_id"] == SLOT and use["after"]["attempt"] == 0


@requires_postgres
def test_case_7_a_later_dispatch_collects_the_earlier_jobs_results_before_deleting_it() -> None:
    """CASE 4c: an earlier Job whose containers have ended, though its Job-level condition has
    not been set (it still reads as running), is collected by the later dispatch that replaces
    it: its push and report from push's result and its credential use from its agent's record.
    It is kept while its controller can still add a pod (R4), and deleted once its condition
    says it ended."""
    from sortyard import credential_precedence as cp
    from sortyard.lane.worker import job_name
    from tests import kernel_db
    from tests.test_lane_worker import HEAD, TENANT, result

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, alice, stay):
            assert launcher.launch(stay(1)) is None
            name = job_name(TENANT, "ITEM-1", 1)
            w.cluster.finish(
                name,
                result("built", pushed=HEAD),
                condition=False,
                messages={"witness": _started(w, 1)},
            )
            assert launcher.launch(stay(2)) is None
            assert launcher._jobs.get(name) is not None  # active: its controller can add a pod
            w.cluster.objects[("job", name)]["status"] = {
                "succeeded": 1,
                "conditions": [{"type": "Complete", "status": "True"}],
            }
            assert launcher.observe(stay(2)) is None
            assert launcher._jobs.get(name) is None  # the earlier Job is gone
            run = cp.run_id_of(TENANT, "ITEM-1", "build", 1)
            did = sorted(
                _audited(connect, TENANT, run, ("push", "report")), key=lambda d: d["action"]
            )
            assert [d["action"] for d in did] == ["push", "report"]
            assert did[0]["after"]["head"] == HEAD
            (use,) = _lane_uses(connect, 1)
            both = (WORKER, _principal(alice), None, run)
            for entry in [*did, use]:
                assert _parties(entry) == both and _parties(entry["event"]) == both


@requires_postgres
def test_case_7_an_earlier_job_still_running_is_kept_until_its_containers_have_written() -> None:
    """CASE 4c: an earlier Job whose push container still runs when a later dispatch replaces
    it is not deleted with what it has not written yet: its token is revoked, the Job kept, and
    its push and report are recorded once push has written them, when the item's end collects
    it before deleting it (a withdrawal's cleanup)."""
    from sortyard import credential_precedence as cp
    from sortyard.lane.worker import job_name
    from tests import kernel_db
    from tests.test_lane_worker import HEAD, TENANT, result

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, alice, stay):
            assert launcher.launch(stay(1)) is None
            name = job_name(TENANT, "ITEM-1", 1)
            agent = _started(w, 1)
            w.cluster.finish(name, "", running=("push",))
            assert launcher.launch(stay(2)) is None
            assert launcher._jobs.get(name) is not None  # kept: push has not written yet
            run = cp.run_id_of(TENANT, "ITEM-1", "build", 1)
            assert _audited(connect, TENANT, run, ("push", "report")) == []
            # The item's end (a withdrawal) keeps it too, while push runs: the step looks again.
            assert launcher.collect_all(TENANT, "ITEM-1") == [name]
            assert launcher._jobs.get(name) is not None
            # GitHub accepted push's push; then push wrote its result, after the replacement.
            w.cluster.finish(name, result("built", pushed=HEAD), messages={"witness": agent})
            assert launcher.collect_all(TENANT, "ITEM-1") == []
            (use,) = _lane_uses(connect, 1)  # its agent started: from push's message
            assert launcher._jobs.get(name) is None
            did = sorted(
                _audited(connect, TENANT, run, ("push", "report")), key=lambda d: d["action"]
            )
            assert [d["action"] for d in did] == ["push", "report"]
            assert did[0]["after"]["head"] == HEAD
            both = (WORKER, _principal(alice), None, run)
            assert all(_parties(entry) == both for entry in [*did, use])
            assert len(_audited(connect, TENANT, run, ("push", "report", "use"))) == 3


def _carried(w: Any, dispatch: int, kept: pathlib.Path) -> tuple[str, str]:
    """The agent container's and push's termination messages once the agent process started:
    the worker's own `_hand_over` connects to push before the agent's program exists, and its
    `_launched` tells push, keyed, that the program was executed; push's own `_carry` then
    writes the sealed record on its message. The agent then writes its own message: it takes
    nothing back."""
    import os
    import threading
    import time

    from sortyard.lane.jobs import BRIEF_KEY
    from sortyard.lane.worker import job_name
    from sortyard.services import worker as entry
    from tests.test_lane_worker import TENANT

    name = job_name(TENANT, "ITEM-1", dispatch)
    brief = json.loads(w.cluster.get("configmap", name)["data"][BRIEF_KEY])
    key = _start_key(w, name)
    before = os.environ.get(entry.RESULT_ENV)
    os.environ[entry.RESULT_ENV] = str(kept / "push.json")
    try:
        entry._USED.clear()
        hand = threading.Thread(
            target=lambda: entry._launched(entry._hand_over(brief, kept, key, 30), key)
        )
        hand.start()
        until = time.monotonic() + 30
        while (hand.is_alive() or not entry._USED) and time.monotonic() < until:
            entry._carry(brief, kept, key)
            time.sleep(0.02)
        hand.join()
        assert entry._USED, "push wrote no record of the agent's start"
        entry._USED.clear()
    finally:
        entry._CARRY.pop(str(kept), None)
        if before is None:
            os.environ.pop(entry.RESULT_ENV, None)
        else:
            os.environ[entry.RESULT_ENV] = before
    # The workspace, which the agent can write, never held the record: push alone wrote it.
    assert not (kept / entry.USE_SOCKET).exists()
    agent = json.dumps({"outcome": "agent-ended", "status": "0"})
    return agent, (kept / "push.json").read_text()


@requires_postgres
def test_case_6_only_a_record_sealed_for_the_attempt_observed_is_a_use(tmp_path: Any) -> None:
    """CASE 4 (one evidence rule): the agent can write its own termination message and the
    Job's log, but cannot read the start key its record is sealed with. A record it makes up
    (an unkeyed digest, a key of its own), a log line naming the Job attempt, or the genuine
    sealed record of another Job attempt replayed are no use; only a record sealed under the
    observed attempt's key and naming it is."""
    import hashlib
    import hmac

    from sortyard.lane.worker import job_name
    from tests import kernel_db
    from tests.test_lane_worker import TENANT

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            assert launcher.launch(stay(1)) is None
            first = job_name(TENANT, "ITEM-1", 1)
            (tmp_path / "1").mkdir()
            _, genuine = _carried(w, 1, tmp_path / "1")
            used = {k: v for k, v in json.loads(genuine)["used"].items() if k != "seal"}
            whole = json.dumps(used, sort_keys=True, separators=(",", ":")).encode()
            unkeyed = {**used, "seal": hashlib.sha256(whole).hexdigest()}
            own_key = {**used, "seal": hmac.new(b"guessed", whole, hashlib.sha256).hexdigest()}
            for made_up in (unkeyed, own_key):
                said = json.dumps({"outcome": "agent-started", "used": made_up})
                w.cluster.write(first, "agent", f"sortyard-worker: credential used {said}\n")
                w.cluster.finish(
                    first, said, exit_code=137, messages={"agent": said, "witness": said}
                )
                assert launcher.observe(stay(1)) is not None
            assert _lane_uses(connect, 1) == []
            # Dispatch 2's agent replays dispatch 1's genuine record; its pod never got far.
            assert launcher.launch(stay(2)) is None
            second = job_name(TENANT, "ITEM-1", 2)
            w.cluster.finish(
                second, "", exit_code=137, messages={"agent": genuine, "witness": genuine}
            )
            assert launcher.observe(stay(2)) is not None
            assert _lane_uses(connect, 2) == []
            assert _lane_uses(connect, 1) == []


@requires_postgres
def test_case_5_the_witness_carries_the_sealed_start_though_the_agent_rewrote_its_message(
    tmp_path: Any,
) -> None:
    """CASE 4b: the agent started, then rewrote its own termination message, and push was killed
    before its result: push's message, written as soon as it read the sealed start record,
    carries the use, recorded exactly once however often the Job is seen."""
    from sortyard.lane.worker import job_name
    from tests import kernel_db
    from tests.test_lane_worker import TENANT

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, alice, stay):
            assert launcher.launch(stay(1)) is None
            name = job_name(TENANT, "ITEM-1", 1)
            _agent, pushed = _carried(w, 1, tmp_path)
            rewritten = json.dumps({"outcome": "agent-ended", "status": "0"})
            w.cluster.finish(
                name, "", exit_code=137, messages={"agent": rewritten, "witness": pushed}
            )
            assert launcher.observe(stay(1)) is not None
            assert launcher.observe(stay(1)) is not None
            (use,) = _lane_uses(connect, 1)
            assert _parties(use)[:3] == (WORKER, _principal(alice), None)
            assert (use["after"]["credential_id"], use["after"]["job"]) == (SLOT, name)
            assert "seal" not in use["after"]


@requires_postgres
def test_case_8_an_earlier_job_with_an_incomplete_pod_is_kept_and_collected_on_the_next_look(
    tmp_path: Any,
) -> None:
    """CASE 4c: an earlier Job whose pod status is incomplete (push has no status yet: neither
    running nor ended) is not deleted by the dispatch that replaces it; its token is revoked,
    and the later stay's next observation collects its push and report once push has written
    them, then deletes it: no further dispatch or cleanup is needed. A pod bound to a node with
    an empty status is no evidence it never starts: kept until the Job has ended with no pod.
    A pod bound to no node once its secret is deleted never starts: deleted at once, and that
    deletion is recorded."""
    from sortyard import credential_precedence as cp
    from sortyard.lane.jobs import TOKEN_KEY
    from sortyard.lane.worker import job_name
    from tests import kernel_db
    from tests.test_lane_worker import HEAD, TENANT, result

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, alice, stay):
            assert launcher.launch(stay(1)) is None
            name = job_name(TENANT, "ITEM-1", 1)
            agent, pushed = _carried(w, 1, tmp_path)
            pod = w.cluster._pod_of(name)
            image = pod["spec"]["containers"][0]["image"]

            def ended(step: str, image: str = image, **said: str) -> dict[str, Any]:
                made = {"name": step, "image": image, "imageID": image, "ready": False}
                ran = {"exitCode": 0, "reason": "Completed", **said}
                return {**made, "restartCount": 0, "state": {"terminated": ran}}

            pod["status"] = {
                "phase": "Running",
                "initContainerStatuses": [ended("clone")],
                "containerStatuses": [ended("agent", message=agent)],
            }
            assert launcher.launch(stay(2)) is None
            assert launcher._jobs.get(name) is not None  # kept: push's result is not there
            assert ("secret", name) not in w.cluster.objects  # its token revoked and gone
            run = cp.run_id_of(TENANT, "ITEM-1", "build", 1)
            assert _audited(connect, TENANT, run, ("push", "report")) == []
            w.cluster.finish(name, result("built", pushed=HEAD), messages={"witness": pushed})
            assert launcher.observe(stay(2)) is None  # dispatch 2 runs; dispatch 1 collected
            assert launcher._jobs.get(name) is None
            did = sorted(
                _audited(connect, TENANT, run, ("push", "report")), key=lambda d: d["action"]
            )
            assert [d["action"] for d in did] == ["push", "report"]
            both = (WORKER, _principal(alice), None, run)
            assert all(_parties(entry) == both for entry in did)
            assert len(_lane_uses(connect, 1)) == 1
            # Dispatch 2's pod was bound to a node but reports no status yet (empty or stale):
            # no evidence that it never starts, so dispatch 3 revokes its token and keeps it;
            # once the Job's deadline ends it with no pod, the next look deletes it.
            second = job_name(TENANT, "ITEM-1", 2)
            assert w.cluster.secret_value(second, TOKEN_KEY)
            w.cluster._pod_of(second)["spec"]["nodeName"] = "node-1"
            held = w.cluster._pod_of(second)
            held["status"] = {}
            assert launcher.launch(stay(3)) is None
            assert launcher._jobs.get(second) is not None
            # Still none: the kubelet reports its containers waiting; the Job's deadline then
            # kills them, each terminated, so its pod has every container's final status.
            spec = held["spec"]
            held["status"] = {
                "phase": "Pending",
                **{
                    kind: [
                        {
                            "name": c["name"],
                            "image": c["image"],
                            "imageID": "",
                            "ready": False,
                            "restartCount": 0,
                            "state": {"waiting": {"reason": "ContainerCreating"}},
                        }
                        for c in spec.get(key) or ()
                    ]
                    for kind, key in (
                        ("initContainerStatuses", "initContainers"),
                        ("containerStatuses", "containers"),
                    )
                },
            }
            assert launcher._jobs.get(second) is not None
            assert ("secret", second) not in w.cluster.objects
            w.cluster.fail(second)
            assert launcher.observe(stay(3)) is None
            assert launcher._jobs.get(second) is None
            # Dispatch 3's pod was bound to no node when its secret was deleted: it never
            # starts, so dispatch 4 deletes it at once, the one exception, and records that.
            third = job_name(TENANT, "ITEM-1", 3)
            assert launcher.launch(stay(4)) is None
            assert launcher._jobs.get(third) is None
            run3 = cp.run_id_of(TENANT, "ITEM-1", "build", 3)
            (deleted,) = _audited(connect, TENANT, run3, ("delete",))
            assert deleted["after"]["job"] == third
            assert deleted["after"]["reason"] == "its pod never started"
            assert _parties(deleted)[:3] == (WORKER, _principal(alice), None)


@requires_postgres
def test_case_5_a_use_is_recorded_only_once_the_agents_program_was_executed(
    tmp_path: Any,
) -> None:
    """CASE 4a (no start, no use) and the one evidence rule: push writes the record only when
    the entry point, on a connection made before the agent's program existed, tells it keyed
    that the program was executed. Push not there: the agent never starts. The entry point
    connected, then stopped before executing it (killed) or the program could not be executed:
    no word, no record. A connection the agent makes itself, with a mark it makes up: no record.
    Push's report appended after a real record, cut short by a kill, leaves the record."""
    import os
    import socket
    import time

    import pytest

    from sortyard.lane.jobs import BRIEF_KEY
    from sortyard.lane.worker import job_name
    from sortyard.services import worker as entry
    from tests import kernel_db
    from tests.test_lane_worker import TENANT

    def pushed(brief: Any, work: pathlib.Path, key: str, act: Any) -> str:
        """Push's message once the entry point (or the agent) did `act` on the socket."""
        before = os.environ.get(entry.RESULT_ENV)
        os.environ[entry.RESULT_ENV] = str(work / "push.json")
        try:
            entry._USED.clear()
            entry._carry(brief, work, key)  # push listens
            act(brief, work, key)
            until = time.monotonic() + 5
            while not entry._CARRY[str(work)].get("done") and time.monotonic() < until:
                entry._carry(brief, work, key)
                time.sleep(0.02)
            used = bool(entry._USED)
        finally:
            entry._USED.clear()
            entry._CARRY.pop(str(work), None)
            if before is None:
                os.environ.pop(entry.RESULT_ENV, None)
            else:
                os.environ[entry.RESULT_ENV] = before
        path = work / "push.json"
        assert used == path.exists()
        return path.read_text() if used else json.dumps({"outcome": "failed", "reason": "x"})

    def unlaunched(brief: Any, work: pathlib.Path, key: str) -> None:
        entry._unlaunched(entry._hand_over(brief, work, key, 5))

    def launched(brief: Any, work: pathlib.Path, key: str) -> None:
        entry._launched(entry._hand_over(brief, work, key, 5), key)

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            for dispatch in (1, 2, 3, 4):
                assert launcher.launch(stay(dispatch)) is None
                name = job_name(TENANT, "ITEM-1", dispatch)
                brief = json.loads(w.cluster.get("configmap", name)["data"][BRIEF_KEY])
                key = _start_key(w, name)
                work = tmp_path / str(dispatch)
                work.mkdir()
                if dispatch == 1:  # push not there: the agent does not start
                    with pytest.raises(entry.WorkerError, match="did not carry"):
                        entry._hand_over(brief, work, key, 0.3)
                    said = json.dumps({"outcome": "failed", "reason": "no push"})
                elif dispatch == 2:  # connected, then killed (or not executed): no word
                    said = pushed(
                        brief,
                        work,
                        key,
                        unlaunched,
                    )
                elif dispatch == 3:  # the agent's own connection and made-up mark

                    def forged(brief: Any, work: pathlib.Path, key: str) -> None:
                        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as own:
                            fd, path = entry._socket_path(work)
                            try:
                                own.connect(path)
                            finally:
                                os.close(fd)
                            own.sendall(b"0" * 64 + b"\n")

                    said = pushed(brief, work, key, forged)
                else:  # executed: recorded, and push's report cut short by a kill keeps it
                    said = pushed(
                        brief,
                        work,
                        key,
                        launched,
                    )
                    assert "used" in json.loads(said)
                # Push killed while it wrote its report: the witness's message is apart from it.
                w.cluster.finish(
                    name, '{"outcome": "pushed", "he', exit_code=137, messages={"witness": said}
                )
                assert launcher.observe(stay(dispatch)) is not None
            for dispatch in (1, 2, 3):
                assert _lane_uses(connect, dispatch) == []
            assert len(_lane_uses(connect, 4)) == 1


@requires_postgres
def test_case_8_a_job_its_deadline_ended_after_push_wrote_is_collected_before_it_is_deleted() -> (
    None
):
    """CASE 4c and R4 (collect before delete): a withdrawn item's Job whose push wrote its
    result (GitHub accepted the push) while its agent still ran, then the Job's deadline ended it.
    The Job controller deletes its pod, but the pod is held until collected: the item's end
    records the push, the report and the use from push's own result before the Job and its
    pod go. A Job whose deadline ended it before its pod was bound is known never to start."""
    from sortyard import credential_precedence as cp
    from sortyard.lane.worker import job_name
    from tests import kernel_db
    from tests.test_lane_worker import HEAD, TENANT, result

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            assert launcher.launch(stay(1)) is None
            name = job_name(TENANT, "ITEM-1", 1)
            agent = _started(w, 1)
            pushed = result("built", pushed=HEAD)
            w.cluster.finish(name, pushed, running=("agent",), messages={"witness": agent})
            w.cluster.fail(name)  # its deadline: the Job controller deletes its pod
            assert launcher.collect_all(TENANT, "ITEM-1") == []  # the item's end
            run = cp.run_id_of(TENANT, "ITEM-1", "build", 1)
            did = sorted(
                _audited(connect, TENANT, run, ("push", "report")), key=lambda d: d["action"]
            )
            assert [d["action"] for d in did] == ["push", "report"]
            assert did[0]["after"]["head"] == HEAD
            assert len(_lane_uses(connect, 1)) == 1
            assert launcher._jobs.get(name) is None
            assert not [p for p in w.cluster.names("pod") if p.startswith(f"{name}-")]


@requires_postgres
def test_case_7_an_earlier_job_that_pushes_during_ci_is_audited_then(tmp_path: Any) -> None:
    """CASE 4c and R4: an earlier Job kept at the last worker observation (its push still ran)
    pushes and reports while the item is in CI. The CI stay's look collects it then, and a
    merged item's end collects every Job before the merge is recorded."""
    from sortyard import credential_precedence as cp
    from sortyard.lane.worker import job_name
    from tests import kernel_db
    from tests.test_lane_worker import HEAD, TENANT, result

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            assert launcher.launch(stay(1)) is None
            first = job_name(TENANT, "ITEM-1", 1)
            agent = _started(w, 1)
            w.cluster.finish(first, "", running=("push",))
            assert launcher.launch(stay(2)) is None
            second = job_name(TENANT, "ITEM-1", 2)
            w.cluster.finish(second, result("built", pushed=HEAD))
            assert launcher.observe(stay(2)) is not None  # the last worker observation
            assert launcher._jobs.get(first) is not None  # kept: its push still runs
            run = cp.run_id_of(TENANT, "ITEM-1", "build", 1)
            assert _audited(connect, TENANT, run, ("push", "report")) == []
            # In CI: dispatch 1's push wrote; the CI look collects it, deleting nothing.
            w.cluster.finish(first, result("built", pushed=HEAD), messages={"witness": agent})
            launcher.collect_only(TENANT, "ITEM-1")
            assert len(_audited(connect, TENANT, run, ("push", "report"))) == 2
            assert launcher._jobs.get(first) is not None
            assert launcher.collect_all(TENANT, "ITEM-1") == []  # the merged item's end
            assert launcher._jobs.get(first) is None
            assert len(_audited(connect, TENANT, run, ("push", "report"))) == 2


@requires_postgres
def test_case_5_the_start_record_counts_only_from_the_witness_never_from_push() -> None:
    """CASE 5 (R2): the start record is written only to the witness container's termination
    message, a container the agent's user cannot write, holding the start key and no token,
    which is not push. The launcher accepts only that copy: a genuine sealed record found in
    push's report is no use; push killed before its report loses none."""
    from sortyard.lane.worker import START_KEY_ENV, WITNESS, job_name
    from tests import kernel_db
    from tests.test_lane_worker import HEAD, TENANT, result

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, alice, stay):
            assert launcher.launch(stay(1)) is None
            name = job_name(TENANT, "ITEM-1", 1)
            pod = w.cluster.get("job", name)["spec"]["template"]["spec"]
            made = {c["name"]: c for c in pod["containers"]}
            assert WITNESS in made and WITNESS != "push"
            seen = made[WITNESS]
            assert START_KEY_ENV in {v["name"] for v in seen["env"]}
            assert {m["name"] for m in seen["volumeMounts"]} == {"brief", "work"}
            assert START_KEY_ENV not in {v["name"] for v in made["agent"].get("env") or ()}
            genuine = _started(w, 1)
            # The genuine record in push's message (its first line, the report after): no use.
            w.cluster.finish(
                name,
                genuine + "\n" + result("built", pushed=HEAD),
                messages={"witness": json.dumps({"outcome": "no-use"}), "agent": genuine},
            )
            assert launcher.observe(stay(1)) is not None
            assert _lane_uses(connect, 1) == []
            # Push killed before it wrote anything: the witness's record stands, once.
            assert launcher.launch(stay(2)) is None
            second = job_name(TENANT, "ITEM-1", 2)
            w.cluster.finish(second, "", exit_code=137, messages={"witness": _started(w, 2)})
            assert launcher.observe(stay(2)) is not None
            assert launcher.observe(stay(2)) is not None
            (use,) = _lane_uses(connect, 2)
            assert _parties(use)[:3] == (WORKER, _principal(alice), None)
            assert (use["after"]["credential_id"], use["after"]["job"]) == (SLOT, second)


@requires_postgres
def test_case_6_the_push_report_and_a_log_line_the_agent_writes_record_no_use() -> None:
    """CASE 6 (R2: no inference): a Job accepted and seen to end with a pushed report, a log
    line naming the credential and the agent's own message carrying a record, but no record
    from the witness, records no use."""
    from sortyard.lane.worker import job_name
    from tests import kernel_db
    from tests.test_lane_worker import HEAD, TENANT, result

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            assert launcher.launch(stay(1)) is None
            name = job_name(TENANT, "ITEM-1", 1)
            genuine = _started(w, 1)
            w.cluster.write(name, "agent", f"sortyard-worker: credential use {genuine}\n")
            w.cluster.finish(name, result("built", pushed=HEAD), messages={"agent": genuine})
            assert launcher.observe(stay(1)) is not None
            assert launcher.collect_all(TENANT, "ITEM-1") == []
            assert _lane_uses(connect, 1) == []


@requires_postgres
def test_case_8_a_container_still_running_is_not_final_whatever_the_pod_phase_says() -> None:
    """CASE 8 (R4: fresh status): an earlier Job whose pod reads Succeeded while its push
    container still runs is not deleted by the dispatch that replaces it nor by the item's
    end; once push has written, both are collected and the Job deleted."""
    from sortyard import credential_precedence as cp
    from sortyard.lane.worker import job_name
    from tests import kernel_db
    from tests.test_lane_worker import HEAD, TENANT, result

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            assert launcher.launch(stay(1)) is None
            name = job_name(TENANT, "ITEM-1", 1)
            agent = _started(w, 1)
            w.cluster.finish(name, "", running=("push",))
            with w.cluster._lock:
                w.cluster._pod_of(name)["status"]["phase"] = "Succeeded"
            assert launcher.launch(stay(2)) is None
            assert launcher._jobs.get(name) is not None
            assert launcher.collect_all(TENANT, "ITEM-1") == [name]
            assert launcher._jobs.get(name) is not None
            w.cluster.finish(name, result("built", pushed=HEAD), messages={"witness": agent})
            assert launcher.collect_all(TENANT, "ITEM-1") == []
            assert launcher._jobs.get(name) is None
            run = cp.run_id_of(TENANT, "ITEM-1", "build", 1)
            assert len(_audited(connect, TENANT, run, ("push", "report", "use"))) == 3


def _second_pod(w: Any, name: str, suffix: str, status: dict[str, Any]) -> dict[str, Any]:
    """Another pod of the Job `name` (its replacement, as the Job controller makes one), held
    until collected like the first, with `status`."""
    import copy

    first = w.cluster._pod_of(name)
    pod = copy.deepcopy(first)
    pod["metadata"]["name"] = f"{first['metadata']['name']}-{suffix}"
    pod["metadata"]["uid"] = f"{first['metadata']['uid']}-{suffix}"
    pod["status"] = status
    w.cluster.objects[("pod", pod["metadata"]["name"])] = pod
    return dict(pod)


def _statuses(pod: dict[str, Any], **states: dict[str, Any]) -> dict[str, list[Any]]:
    """The pod's init and application container statuses, each in the state `states` names
    (terminated with exit 0 by default)."""
    spec = pod["spec"]
    return {
        kind: [
            {
                "name": c["name"],
                "image": c["image"],
                "imageID": c["image"],
                "ready": False,
                "restartCount": 0,
                "state": states.get(c["name"], {"terminated": {"exitCode": 0}}),
            }
            for c in spec.get(key) or ()
        ]
        for kind, key in (
            ("initContainerStatuses", "initContainers"),
            ("containerStatuses", "containers"),
        )
    }


@requires_postgres
def test_case_7_a_later_pods_report_and_start_are_collected_though_the_first_wrote_none(
    tmp_path: Any,
) -> None:
    """CASE 7: a replaced Job with two pods, the first failed with an empty push message and no
    start record, the second (its replacement) with push's report and the witness's sealed
    start: both are read, by pod, and the push, report and use recorded before deletion."""
    from sortyard import credential_precedence as cp
    from sortyard.lane.worker import job_name
    from tests import kernel_db
    from tests.test_lane_worker import HEAD, TENANT, result

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            assert launcher.launch(stay(1)) is None
            name = job_name(TENANT, "ITEM-1", 1)
            _, pushed = _carried(w, 1, tmp_path)
            w.cluster.finish(name, "", exit_code=1, messages={"witness": ""})
            first = w.cluster._pod_of(name)
            done = {"terminated": {"exitCode": 0, "message": result("built", pushed=HEAD)}}
            seen = {"terminated": {"exitCode": 0, "message": pushed}}
            _second_pod(
                w,
                name,
                "b",
                # Failed too (its agent exited 1): no phase puts it before the first.
                {
                    "phase": "Failed",
                    **_statuses(
                        first, push=done, witness=seen, agent={"terminated": {"exitCode": 1}}
                    ),
                },
            )
            assert launcher.launch(stay(2)) is None
            assert launcher._jobs.get(name) is None
            run = cp.run_id_of(TENANT, "ITEM-1", "build", 1)
            did = sorted(
                _audited(connect, TENANT, run, ("push", "report")), key=lambda d: d["action"]
            )
            assert [d["action"] for d in did] == ["push", "report"]
            assert len(_lane_uses(connect, 1)) == 1


@requires_postgres
def test_case_7_a_pod_that_appears_after_collection_keeps_the_job_and_its_finalizer() -> None:
    """CASE 7: a pod listed at deletion that was not the version collected (a replacement that
    runs) is never let go: the Job is kept, the pod keeps its finalizer, and nothing is deleted
    until a later look collects it."""
    from sortyard.lane.jobs import COLLECT_FINALIZER
    from sortyard.lane.worker import job_name
    from tests import kernel_db
    from tests.test_lane_worker import HEAD, TENANT, result

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            assert launcher.launch(stay(1)) is None
            name = job_name(TENANT, "ITEM-1", 1)
            w.cluster.finish(name, result("built", pushed=HEAD))
            first = w.cluster._pod_of(name)
            made: list[dict[str, Any]] = []
            real = launcher._jobs.delete_collected

            def late(
                job: str,
                status: Any,
                made: list[Any] = made,
                name: str = name,
                first: Any = first,
                real: Any = real,
            ) -> None:
                if not made:  # appears between the read and the delete
                    running = {"running": {"startedAt": "2026-01-01T00:00:00Z"}}
                    made.append(
                        _second_pod(
                            w, name, "b", {"phase": "Running", **_statuses(first, push=running)}
                        )
                    )
                real(job, status)

            launcher._jobs.delete_collected = late
            assert launcher.launch(stay(2)) is None
            assert launcher._jobs.get(name) is not None  # kept
            pod = w.cluster.objects[("pod", made[0]["metadata"]["name"])]
            assert COLLECT_FINALIZER in pod["metadata"]["finalizers"]
            assert pod["metadata"].get("deletionTimestamp") is None


@requires_postgres
def test_case_8_a_failed_clone_is_final_and_a_running_init_container_is_not() -> None:
    """CASE 8: a Failed pod whose clone (init) container failed, its application containers
    left waiting, is final and collected; a pod whose init container still runs, whatever its
    phase, and one with a container unaccounted for, are not."""
    from sortyard.lane.worker import job_name
    from tests import kernel_db
    from tests.test_lane_worker import TENANT

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            assert launcher.launch(stay(1)) is None
            name = job_name(TENANT, "ITEM-1", 1)
            pod = w.cluster._pod_of(name)
            pod["spec"]["nodeName"] = "node-1"
            waiting = {"waiting": {"reason": "PodInitializing"}}
            apps = {c["name"]: waiting for c in pod["spec"]["containers"]}
            clone = pod["spec"]["initContainers"][0]["name"]
            running = {"running": {"startedAt": "2026-01-01T00:00:00Z"}}
            pod["status"] = {"phase": "Failed", **_statuses(pod, **{clone: running}, **apps)}
            assert launcher.launch(stay(2)) is None
            assert launcher._jobs.get(name) is not None  # its clone still runs
            statuses = _statuses(pod, **apps)
            statuses["containerStatuses"] = statuses["containerStatuses"][:1]
            pod["status"] = {"phase": "Succeeded", **statuses}
            assert launcher.observe(stay(2)) is None
            assert launcher._jobs.get(name) is not None  # containers unaccounted for
            failed = {"terminated": {"exitCode": 128, "message": "clone failed"}}
            pod["status"] = {"phase": "Failed", **_statuses(pod, **{clone: failed}, **apps)}
            w.cluster.objects[("job", name)]["status"] = {
                "failed": 1,
                "conditions": [
                    {"type": "Failed", "status": "True", "reason": "BackoffLimitExceeded"}
                ],
            }
            assert launcher.observe(stay(2)) is None
            assert launcher._jobs.get(name) is None  # nothing after the clone ever starts


@requires_postgres
def test_case_8_a_job_that_ended_with_no_pod_is_deleted_with_its_never_started_entry() -> None:
    """CASE 8: a Job that ended (its deadline) with no pod ever listed, its pods held until
    collected, never had one: it is deleted, and that is recorded as an audit entry."""
    from sortyard import credential_precedence as cp
    from sortyard.lane.worker import job_name
    from tests import kernel_db
    from tests.test_lane_worker import TENANT

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            assert launcher.launch(stay(1)) is None
            name = job_name(TENANT, "ITEM-1", 1)
            w.cluster.objects.pop(("pod", w.cluster._pod_of(name)["metadata"]["name"]))
            w.cluster.objects[("job", name)]["status"] = {
                "failed": 1,
                "conditions": [{"type": "Failed", "status": "True", "reason": "DeadlineExceeded"}],
            }
            assert launcher.launch(stay(2)) is None
            assert launcher._jobs.get(name) is None
            run = cp.run_id_of(TENANT, "ITEM-1", "build", 1)
            (deleted,) = _audited(connect, TENANT, run, ("delete",))
            assert deleted["after"]["reason"] == "its pod never started"


@requires_postgres
def test_case_7_a_job_is_deleted_only_once_its_log_was_read_to_its_end() -> None:
    """CASE 7: a final Job whose log the kept log has not read to its end (the collector between
    passes) is kept; once its log is drained, the next look deletes it."""
    from sortyard.lane.worker import job_name
    from tests import kernel_db
    from tests.test_lane_worker import HEAD, TENANT, result

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            assert launcher.launch(stay(1)) is None
            name = job_name(TENANT, "ITEM-1", 1)
            w.cluster.finish(name, result("built", pushed=HEAD))
            drained: list[str] = []
            asked: list[tuple[Any, ...]] = []

            def log_drained(
                tenant: str,
                item: str,
                dispatch: Any,
                job: str,
                status: Any = None,
                asked: list[Any] = asked,
                drained: list[str] = drained,
            ) -> bool:
                asked.append((tenant, item, dispatch, job))
                return job in drained

            launcher._drained = log_drained
            assert launcher.launch(stay(2)) is None
            assert launcher._jobs.get(name) is not None
            assert asked == [(TENANT, "ITEM-1", 1, name)]
            drained.append(name)
            assert launcher.observe(stay(2)) is None
            assert launcher._jobs.get(name) is None


def test_case_5_a_command_that_ran_is_told_to_the_witness_though_its_input_feed_failed(
    monkeypatch: Any, tmp_path: Any
) -> None:
    """CASE 5: once the agent's program was executed, the witness is told, whatever fails after
    (here the thread that feeds its input cannot start): a real use is never lost."""
    import contextlib
    import os
    import types

    from sortyard.services import worker as entry

    class Unstartable:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    # Only the entry point's own: its thread module, with a Thread that cannot start.
    monkeypatch.setattr(entry, "threading", types.SimpleNamespace(Thread=Unstartable))
    told: list[bool] = []
    with contextlib.suppress(RuntimeError):
        entry._run(["true"], "", tmp_path, dict(os.environ), 5, 1, lambda: told.append(True))
    assert told == [True]


@requires_postgres
def test_case_2_two_recorders_of_one_job_record_its_push_and_report_once() -> None:
    """CASE 2: an observer and a cleanup recording the same Job at once record its push and
    report once each: the second waits for the first and finds them."""
    import threading
    import time

    from sortyard import credential_precedence as cp
    from sortyard.lane.worker import job_name
    from tests import kernel_db
    from tests.test_lane_worker import HEAD, TENANT

    for connect in kernel_db.database():
        with _lane(connect):
            name = job_name(TENANT, "ITEM-1", 1)
            acts = {"report": "built", "pushed": HEAD}
            args: dict[str, Any] = dict(
                workspace_id=TENANT, item_id="ITEM-1", stage="build", dispatch=1, attempt=1
            )
            with connect() as first:
                cp.record_worker_acts(first, job=name, acts=acts, **args)

                def second(
                    connect: Any = connect, name: str = name, acts: Any = acts, args: Any = args
                ) -> None:
                    with connect() as conn:
                        cp.record_worker_acts(conn, job=name, acts=acts, **args)

                other = threading.Thread(target=second)
                other.start()
                time.sleep(0.5)
            other.join(30)
            run = cp.run_id_of(TENANT, "ITEM-1", "build", 1)
            assert len(_audited(connect, TENANT, run, ("push", "report"))) == 2


def _kept_lines(connect: Any, dispatch: int) -> list[tuple[str, str]]:
    """The kept log of ITEM-1's dispatch: (container, text) of each line."""
    from sortyard.kernel.store import read_log
    from tests.test_lane_worker import TENANT

    lines: list[tuple[str, str]] = []
    after = 0
    with connect() as conn:
        while page := read_log(conn, TENANT, "ITEM-1", dispatch, after).lines:
            lines += [(str(line["container"]), str(line["text"])) for line in page]
            after = int(page[-1]["seq"])
    return lines


def _with_collector(connect: Any, launcher: Any) -> Any:
    """The kernel's log collector on the lane's Jobs, and the sweep's log check on it, as the
    kernel's runtime wires them (`log_drained`: a final read of every collected pod)."""
    from sortyard.kernel.store import JobLogs
    from sortyard.lane.joblog import LogCollector

    collector = LogCollector(
        jobs=launcher._jobs, logs=JobLogs(connect), stays=lambda: [], mask=lambda text: text
    )

    def drained(tenant: str, item: str, dispatch: Any, job: str, status: Any = None) -> bool:
        if dispatch is None or status is None:
            return False
        return collector.final_read(tenant, item, dispatch, job, status)

    launcher._drained = drained
    return collector


@requires_postgres
def test_case_7_every_pods_final_log_lines_are_kept_before_the_job_is_deleted() -> None:
    """CASE 7 and R4 (collect before delete): a replaced Job's two pods each printed lines,
    and its agent printed a last line after a collector pass had read its log while the Job's
    condition already said it ended (a container still ran). The later dispatch deletes the
    Job only once every line of every pod, the last one too, is in the kept log."""
    from sortyard.kernel.store import JobLogs
    from sortyard.lane.worker import job_name
    from tests import kernel_db
    from tests.test_lane_worker import HEAD, TENANT, result

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            collector = _with_collector(connect, launcher)
            assert launcher.launch(stay(1)) is None
            name = job_name(TENANT, "ITEM-1", 1)
            with connect() as conn:  # the item the kept log is of
                conn.execute(
                    "INSERT INTO sortyard.item (workspace_id, id, project_id, title, risk_tier)"
                    " VALUES (%s, 'ITEM-1', 'proj-a', 't', 'medium')",
                    [TENANT],
                )
            JobLogs(connect).open(TENANT, "ITEM-1", 1)
            w.cluster.write(name, "agent", "first pod: working\n")
            w.cluster.finish(name, "", exit_code=1, running=("agent",))
            first = w.cluster._pod_of(name)
            # Its replacement, ended, with lines of its own and push's report.
            done = {"terminated": {"exitCode": 0, "message": result("built", pushed=HEAD)}}
            second = _second_pod(
                w, name, "b", {"phase": "Succeeded", **_statuses(first, push=done)}
            )

            w.cluster.printed[(second["metadata"]["name"], "agent")] = [
                (time.time(), "second pod: pushed\n")
            ]
            # The Job controller says it ended, while the first pod's agent still runs.
            w.cluster.objects[("job", name)]["status"] = {
                "failed": 1,
                "conditions": [{"type": "Failed", "status": "True", "reason": "DeadlineExceeded"}],
            }
            collector.collect(TENANT, "ITEM-1", 1, stay_open=False)
            w.cluster.write(name, "agent", "first pod: last line\n")
            w.cluster.finish(name, "", exit_code=1)  # now every container has ended
            assert launcher.launch(stay(2)) is None
            assert launcher._jobs.get(name) is None
            texts = [text for _, text in _kept_lines(connect, 1)]
            for line in ("first pod: working", "second pod: pushed", "first pod: last line"):
                assert line in texts, (line, texts)


@requires_postgres
def test_case_7_an_active_job_is_never_released_while_its_controller_can_add_a_pod() -> None:
    """CASE 7 and R4: an earlier Job whose pod has ended but whose condition has not been set
    is still active: its controller can add a pod at any moment (here, a running replacement
    appears between the cleanup's read and its first finalizer patch). Nothing of it is let go
    while it is active: the Job is kept and found again, its pods keep their finalizers, and
    the replacement's push is recorded once it ends, before the Job is deleted."""
    from sortyard import credential_precedence as cp
    from sortyard.lane.jobs import COLLECT_FINALIZER
    from sortyard.lane.worker import job_name
    from tests import kernel_db
    from tests.test_lane_worker import HEAD, TENANT, result

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            assert launcher.launch(stay(1)) is None
            name = job_name(TENANT, "ITEM-1", 1)
            w.cluster.finish(name, "", exit_code=1, condition=False)
            first = w.cluster._pod_of(name)
            made: list[dict[str, Any]] = []
            real = launcher._jobs._call

            def late(
                method: str,
                path: str,
                *args: Any,
                made: list[Any] = made,
                name: str = name,
                first: Any = first,
                real: Any = real,
                **kwargs: Any,
            ) -> Any:
                if method == "PATCH" and "/pods/" in path and not made:
                    running = {"running": {"startedAt": "2026-01-01T00:00:00Z"}}
                    made.append(
                        _second_pod(
                            w, name, "b", {"phase": "Running", **_statuses(first, push=running)}
                        )
                    )
                return real(method, path, *args, **kwargs)

            launcher._jobs._call = late
            running = {"running": {"startedAt": "2026-01-01T00:00:00Z"}}
            assert launcher.launch(stay(2)) is None
            if not made:  # the cleanup patched nothing: the replacement appears now
                made.append(
                    _second_pod(
                        w, name, "b", {"phase": "Running", **_statuses(first, push=running)}
                    )
                )
            assert launcher._jobs.get(name) is not None  # kept
            for pod in (first, made[0]):
                held = w.cluster.objects[("pod", pod["metadata"]["name"])]["metadata"]
                assert COLLECT_FINALIZER in held.get("finalizers", ()), pod["metadata"]["name"]
                assert held.get("deletionTimestamp") is None
            # The replacement pushes and ends; then the Job's condition says it ended.
            done = {"terminated": {"exitCode": 0, "message": result("built", pushed=HEAD)}}
            pod = w.cluster.objects[("pod", made[0]["metadata"]["name"])]
            pod["status"] = {"phase": "Succeeded", **_statuses(first, push=done)}
            w.cluster.objects[("job", name)]["status"] = {
                "succeeded": 1,
                "conditions": [{"type": "Complete", "status": "True"}],
            }
            assert launcher.collect_all(TENANT, "ITEM-1") == []
            assert launcher._jobs.get(name) is None
            run = cp.run_id_of(TENANT, "ITEM-1", "build", 1)
            (push,) = _audited(connect, TENANT, run, ("push",))
            assert push["after"]["head"] == HEAD
            assert push["after"]["pod"] == made[0]["metadata"]["name"]


@requires_postgres
def test_case_7_a_later_pods_push_is_recorded_though_an_earlier_pod_reported() -> None:
    """CASE 7 and R4: a replaced Job's first pod failed with a valid failure report and no push;
    its replacement failed too, with a report naming the head it pushed. Each pod's report is
    its own evidence: the later pod's push is recorded, by pod, before the Job is deleted."""
    from sortyard import credential_precedence as cp
    from sortyard.lane.worker import job_name
    from tests import kernel_db
    from tests.test_lane_worker import HEAD, TENANT, result

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            assert launcher.launch(stay(1)) is None
            name = job_name(TENANT, "ITEM-1", 1)
            w.cluster.finish(name, result("failed", reason="the agent crashed"), exit_code=1)
            first = w.cluster._pod_of(name)
            stopped = "the agent command was stopped at its limit; its work was pushed"
            pushed = result("failed", reason=stopped, timeout=True, pushed=HEAD)
            done = {"terminated": {"exitCode": 1, "message": pushed}}
            second = _second_pod(w, name, "b", {"phase": "Failed", **_statuses(first, push=done)})
            assert launcher.launch(stay(2)) is None
            assert launcher._jobs.get(name) is None
            run = cp.run_id_of(TENANT, "ITEM-1", "build", 1)
            (push,) = _audited(connect, TENANT, run, ("push",))
            assert push["after"]["head"] == HEAD
            assert push["after"]["pod"] == second["metadata"]["name"]
            reports = _audited(connect, TENANT, run, ("report",))
            assert sorted(r["after"]["pod"] for r in reports) == sorted(
                [first["metadata"]["name"], second["metadata"]["name"]]
            )


@requires_postgres
def test_case_8_a_never_started_job_whose_delete_was_refused_is_deleted_on_the_next_look() -> None:
    """CASE 8 and R4, the one exception: a withdrawn item's Job whose pod never starts is
    suspended and its pod let go, then the cluster refuses the Job's delete. The Job is left
    suspended with no pod: its controller can add none and none that started was let go, so
    the next look deletes it, with its never-started entry, and does not wait on it forever."""
    from sortyard import credential_precedence as cp
    from sortyard.lane.jobs import DeleteRefused
    from sortyard.lane.worker import job_name
    from tests import kernel_db
    from tests.test_lane_worker import TENANT

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, alice, stay):
            assert launcher.launch(stay(1)) is None
            name = job_name(TENANT, "ITEM-1", 1)
            w.cluster.refuse[("DELETE", "job")] = 500
            with pytest.raises(DeleteRefused):
                launcher.collect_all(TENANT, "ITEM-1")
            job = w.cluster.objects[("job", name)]
            assert job["spec"].get("suspend") is True and not job["status"].get("conditions")
            assert not [k for k in w.cluster.objects if k[0] == "pod"]  # let go, never started
            del w.cluster.refuse[("DELETE", "job")]
            assert launcher.collect_all(TENANT, "ITEM-1") == []
            assert launcher._jobs.get(name) is None
            run = cp.run_id_of(TENANT, "ITEM-1", "build", 1)
            (deleted,) = _audited(connect, TENANT, run, ("delete",))
            assert deleted["after"]["reason"] == "its pod never started"
            assert _parties(deleted)[:3] == (WORKER, _principal(alice), None)
            assert _audited(connect, TENANT, run, ("push", "use")) == []
