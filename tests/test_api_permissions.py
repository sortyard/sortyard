"""Acceptance: the §7 permission matrix is enforced by the API service, account by account.

Design draft §7: a build worker reads its own context packet and submits its own stage result —
nothing else; a sensor files findings/tasks in its project only; a grooming agent creates and
grooms tasks but never claims or merges; the conductor account alone claims, hands back or
instructs the Integrator; operator accounts alone edit Policies/Lanes or answer Decisions; and
no token may both create tasks and claim them — refused at issuance.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Iterator
from datetime import UTC, datetime

import psycopg
import pytest

from sortyard.api import auth, permissions
from tests.api_harness import AGENT_BINDINGS, OTHER_WS, WS, Api, role_binding, running_api, task
from tests.pg import requires_postgres

# --- the matrix in code (no database) ------------------------------------------------------


def test_no_role_column_holds_both_task_create_and_task_claim() -> None:
    for role in permissions.AGENT_ROLES:
        caps = permissions.capabilities(role)
        assert not {"task.create", "task.claim"} <= caps, role


def test_the_queue_poisoning_combination_is_refused_by_the_issuance_check() -> None:
    with pytest.raises(auth.IssuanceRefused, match="queue-poisoning"):
        auth.check_combination({"task.create"}, {"task.claim", "task.hand_back"})
    with pytest.raises(auth.IssuanceRefused):
        auth.check_combination({"task.create", "task.claim"}, set())
    auth.check_combination({"task.create", "task.groom"}, {"finding.file"})


def test_section_7_columns() -> None:
    assert permissions.capabilities("build-worker") == {"stage_run.submit"}
    assert permissions.capabilities("sensor") == {"task.create", "finding.file"}
    grooming = permissions.capabilities("grooming-agent")
    assert {"task.create", "task.groom"} <= grooming
    assert not grooming & {"task.claim", "task.hand_back", "task.advance", "integrator.instruct"}
    for capability in ("task.claim", "task.hand_back", "integrator.instruct"):
        assert permissions.roles_with(capability) == {"conductor"}, capability
    for capability in ("policy.edit", "lane.edit", "decision.answer"):
        assert permissions.roles_with(capability) == {"admin", "operator"}, capability


# --- enforced by the running service ------------------------------------------------------


@pytest.fixture(scope="module")
def api() -> Iterator[Api]:
    """One running API over one seeded database for the module; tests use distinct objects."""
    yield from running_api()


@requires_postgres
def test_a_token_is_confined_to_its_workspace(api: Api) -> None:
    assert api.call("GET", f"/v1/workspaces/{OTHER_WS}/tasks", "operator").status == 403


@requires_postgres
def test_tokens_are_stored_hashed_and_shown_once(api: Api) -> None:
    issued = api.issue("sensor", project_id="proj-a")
    assert issued.status == 201
    token = issued.body["token"]
    assert issued.body["agent_role"] == "sensor"
    assert issued.body["project_id"] == "proj-a"
    with api.db() as conn:
        rows = conn.execute("SELECT token_sha256 FROM sortyard.api_token").fetchall()
        dump = str(conn.execute("SELECT * FROM sortyard.api_token").fetchall())
    assert hashlib.sha256(token.encode()).hexdigest() in {r[0] for r in rows}
    assert token not in dump


@requires_postgres
def test_an_expired_token_is_unauthorized(api: Api) -> None:
    issued = api.issue("sensor", project_id="proj-a")
    with api.db() as conn:
        conn.execute(
            "UPDATE sortyard.api_token SET expires_at = now() - interval '1 second' "
            "WHERE token_sha256 = %s",
            [hashlib.sha256(issued.body["token"].encode()).hexdigest()],
        )
    r = api.call("POST", f"/v1/workspaces/{WS}/alerts", token=issued.body["token"], body={})
    assert r.status == 401


# build worker: its own context packet and its own stage result, nothing else.


@requires_postgres
def test_build_worker_reads_its_own_context_packet_only(api: Api) -> None:
    own = api.ws("GET", "/stage-runs/sr-1/context-packet", "build-worker")
    assert own.status == 200
    assert own.body["packet_hash"] == api.doc("stage_run", "sr-1")["inputs_packet_hash"]  # type: ignore[index]
    assert api.ws("GET", "/stage-runs/sr-2/context-packet", "build-worker").status == 403


@requires_postgres
def test_build_worker_submits_its_own_result_once(api: Api) -> None:
    result = {"state": "succeeded", "outputs": [{"kind": "patch", "ref": "runs/sr-1.patch"}]}
    assert api.ws("POST", "/stage-runs/sr-2/result", "build-worker", result).status == 403
    first = api.ws("POST", "/stage-runs/sr-1/result", "build-worker", result)
    assert first.status == 200, first.body
    assert first.body["state"] == "succeeded"
    assert api.ws("POST", "/stage-runs/sr-1/result", "build-worker", result).status == 409


@requires_postgres
def test_a_build_worker_token_needs_its_stage_run(api: Api) -> None:
    assert api.issue("build-worker").status == 422
    assert api.issue("build-worker", stage_run_id="sr-missing").status == 404


# sensor: findings and tasks in its own project only.


@requires_postgres
def test_sensor_files_tasks_in_its_project_only(api: Api) -> None:
    ok = api.ws("POST", "/tasks", "sensor", task("task-s1", origin="sensor", state="backlog"))
    assert ok.status == 201, ok.body
    other = task("task-s2", project_id="proj-b", origin="sensor", state="backlog")
    assert api.ws("POST", "/tasks", "sensor", other).status == 403
    posing = task("task-s3", origin="human", state="backlog")
    assert api.ws("POST", "/tasks", "sensor", posing).status == 403


@requires_postgres
def test_sensor_files_findings_in_its_project_only(api: Api) -> None:
    def finding(aid: str, project_id: str) -> dict[str, object]:
        return {
            "id": aid,
            "workspace_id": WS,
            "kind": "sensor_finding",
            "summary": "walk found a broken link",
            "subject": {"kind": "project", "ref": project_id},
            "state": "open",
            "detected_at": "2026-11-12T00:00:00Z",
        }

    ok = api.ws("POST", "/alerts", "sensor", finding("alert-s1", "proj-a"))
    assert ok.status == 201, ok.body
    assert ok.body["source"] == {"kind": "agent", "id": "sa-sensor"}
    assert api.ws("POST", "/alerts", "sensor", finding("alert-s2", "proj-b")).status == 403


@requires_postgres
def test_a_sensor_token_needs_its_project(api: Api) -> None:
    assert api.issue("sensor").status == 422


# grooming agent: creates and grooms, never claims or merges.


@requires_postgres
def test_grooming_agent_creates_and_grooms(api: Api) -> None:
    created = api.ws(
        "POST", "/tasks", "grooming-agent", task("task-g1", origin="grooming", state="backlog")
    )
    assert created.status == 201, created.body
    patched = api.call(
        "PATCH",
        f"/v1/workspaces/{WS}/tasks/task-g1",
        "grooming-agent",
        {"title": "Groomed title", "labels": ["groomed"]},
        content_type="application/merge-patch+json",
    )
    assert patched.status == 200, patched.body
    assert patched.body["title"] == "Groomed title"
    ready = api.ws("POST", "/tasks/task-g1/ready", "grooming-agent")
    assert ready.status == 200, ready.body
    assert ready.body["state"] == "todo"
    assert api.ws("GET", "/decision-log", "grooming-agent").status == 200


@requires_postgres
def test_grooming_agent_is_confined_to_its_project(api: Api) -> None:
    other = task("task-g2", project_id="proj-b", origin="grooming", state="backlog")
    assert api.ws("POST", "/tasks", "grooming-agent", other).status == 403
    assert api.ws("PATCH", "/tasks/task-b", "grooming-agent", {"title": "x"}).status == 403


# conductor: the only account that claims, hands back or instructs the Integrator.


@requires_postgres
def test_only_the_conductor_claims_hands_back_and_instructs_the_integrator(api: Api) -> None:
    claim = {"lane_id": "lane-a", "execution_binding_id": "eb-1"}
    for role in ("admin", "operator", "viewer", "build-worker", "sensor", "grooming-agent"):
        assert api.ws("POST", "/tasks/task-1/claim", role, claim).status == 403, role
    chain = api.ws("POST", "/tasks/task-1/claim", "conductor", claim)
    assert chain.status == 201, chain.body
    assert chain.body["task_id"] == "task-1"
    assert chain.body["workflow"] == {"id": "wf-job", "version": "1.0.0"}
    # The lane (max_concurrent_chains 1) is now full.
    full = api.ws(
        "POST",
        "/tasks/task-2/claim",
        "conductor",
        {"lane_id": "lane-a", "execution_binding_id": "eb-2"},
    )
    assert full.status == 409
    assert full.body["reason_code"] == "lane_full"
    claimed = api.doc("task", "task-1")
    assert claimed is not None
    assert (claimed["state"], claimed["chain_id"]) == ("claimed", chain.body["id"])
    log = api.ws("GET", "/tasks/task-1/decision-log", "viewer").body["items"]
    assert "claim" in [entry["decision"] for entry in log]

    for state in ("in_progress", "in_review", "merging"):
        body = {"state": state, "stage": "build"} if state == "in_progress" else {"state": state}
        r = api.ws("POST", "/tasks/task-1/advance", "conductor", body)
        assert r.status == 200, r.body
    landing = {"task_id": "task-1", "chain_id": chain.body["id"]}
    for role in ("admin", "operator", "grooming-agent", "sensor", "build-worker"):
        r = api.ws("POST", "/integrators/integrator-default/landings", role, landing)
        assert r.status == 403, role
    event = api.ws("POST", "/integrators/integrator-default/landings", "conductor", landing)
    assert event.status == 202, event.body
    assert event.body["transition"]["name"] == "landing_instructed"


@requires_postgres
def test_claim_refuses_an_unbound_binding_and_a_full_lane(api: Api) -> None:
    unbound = {"lane_id": "lane-a", "execution_binding_id": "eb-unbound"}
    r = api.ws("POST", "/tasks/task-2/claim", "conductor", unbound)
    assert r.status == 409
    assert r.body["reason_code"] == "unbound"


@requires_postgres
def test_only_the_conductor_hands_back(api: Api) -> None:
    api.insert("task", task("task-hb", state="claimed", lane_id="lane-other"))
    hb = {"handback_reason": "CI log unreadable", "handback_evidence": ["sr-9 transcript"]}
    for role in ("admin", "operator", "grooming-agent", "sensor", "build-worker"):
        assert api.ws("POST", "/tasks/task-hb/hand-back", role, hb).status == 403, role
    r = api.ws("POST", "/tasks/task-hb/hand-back", "conductor", hb)
    assert r.status == 200, r.body
    assert r.body["state"] == "handed_back"
    assert r.body["self_heal_id"]
    assert api.doc("self_heal", r.body["self_heal_id"]) is not None


# operators: the only accounts that edit Policies/Lanes or answer Decisions.


@requires_postgres
def test_only_operator_accounts_edit_lanes(api: Api) -> None:
    patch = {"max_concurrent_chains": 3}
    for role in ("viewer", "conductor", "build-worker", "sensor", "grooming-agent"):
        assert api.ws("PATCH", "/lanes/lane-a", role, patch).status == 403, role
    r = api.ws("PATCH", "/lanes/lane-a", "operator", patch)
    assert r.status == 200, r.body
    assert r.body["max_concurrent_chains"] == 3


@requires_postgres
def test_only_operator_accounts_edit_policies(api: Api) -> None:
    pol = dict(api.doc("policy", "pol-1") or {})
    pol["version"] = "1.1.0"
    for role in ("viewer", "conductor", "build-worker", "sensor", "grooming-agent"):
        assert api.ws("POST", "/policies/pol-1/versions", role, pol).status == 403, role
    r = api.ws("POST", "/policies/pol-1/versions", "operator", pol)
    assert r.status == 201, r.body
    assert r.body["content_hash"].startswith("sha256:")
    assert api.ws("GET", "/policies/pol-1", "conductor").body["version"] == "1.1.0"


@requires_postgres
def test_only_operator_accounts_answer_decisions(api: Api) -> None:
    answer = {"resolution": "native"}
    for role in ("viewer", "conductor", "build-worker", "sensor", "grooming-agent"):
        assert api.ws("POST", "/decisions/dec-1/answer", role, answer).status == 403, role
    r = api.ws("POST", "/decisions/dec-1/answer", "operator", answer)
    assert r.status == 200, r.body
    assert r.body["state"] == "answered"
    assert r.body["answered_by"] == {"kind": "operator", "id": "op-operator"}
    assert api.ws("POST", "/decisions/dec-1/answer", "admin", answer).status == 409


# issuance: the create+claim combination is refused.


@requires_postgres
def test_tokens_are_issued_only_for_agent_service_accounts(api: Api) -> None:
    assert api.issue("conductor", binding="rb-operator").status == 409


@requires_postgres
def test_no_account_may_hold_create_and_claim(api: Api) -> None:
    # sa-groomer already holds a grooming token (task.create): a conductor token for the same
    # service account would let it create tasks and claim them.
    r = api.issue("conductor", binding=AGENT_BINDINGS["grooming-agent"]["id"])
    assert r.status == 422
    assert r.body["reason_code"] == "create_and_claim"
    r = api.issue("sensor", binding=AGENT_BINDINGS["conductor"]["id"], project_id="proj-a")
    assert r.status == 422
    # And the store itself refuses such a token, whatever wrote it.
    with api.db() as conn, pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(
            "INSERT INTO sortyard.api_token (id, token_sha256, workspace_id, role_binding_id,"
            " principal, role, capabilities, expires_at) VALUES ('t-x', 'x', %s, 'rb-conductor',"
            " '{}'::jsonb, 'conductor', ARRAY['task.create', 'task.claim'], now())",
            [WS],
        )


@requires_postgres
def test_every_mutation_is_audited_and_ledgered(api: Api) -> None:
    r = api.ws("PATCH", "/lanes/lane-a", "admin", {"heavy_job_cap": 1})
    assert r.status == 200
    with api.db() as conn:
        audit = conn.execute(
            "SELECT doc FROM sortyard.audit_log WHERE doc->'object'->>'id' = 'lane-a'"
        ).fetchall()
        events = conn.execute(
            "SELECT doc FROM sortyard.event WHERE object_kind = 'lane' AND object_id = 'lane-a'"
        ).fetchall()
    assert any(a[0]["actor"] == {"kind": "operator", "id": "op-admin"} for a in audit)
    assert events


# filer: an agent that files ad-hoc work: it creates backlog entries and reads, nothing else.


def entry(entry_id: str, project_id: str = "proj-a") -> dict[str, object]:
    return {
        "id": entry_id,
        "project_id": project_id,
        "title": "Ad-hoc work",
        "spec": {
            "outcome": "filed",
            "runner": "local-agent",
            "acceptance": [{"test": "tests/test_x.py", "name": "x"}],
        },
    }


def filer_token(api: Api, name: str, project: str | None = None) -> str:
    """A filer binding (workspace-wide, or confined to ``project``) and a token for it."""
    api.insert(
        "operator",
        {
            "id": f"op-{name}",
            "workspace_id": WS,
            "subject": f"oidc|{name}",
            "display_name": name,
            "state": "active",
        },
    )
    rb = role_binding(f"rb-{name}", "operator", f"op-{name}", "filer")
    if project:
        rb["scope"] = {"kind": "project", "ref": project}
    api.insert("role_binding", rb)
    with api.db() as conn:
        return auth.issue_operator_token(conn, rb["id"], on_behalf_of="test-operator").token


@requires_postgres
def test_a_filer_files_and_reads_in_its_project_and_nothing_else(api: Api) -> None:
    token = filer_token(api, "filer-a", "proj-a")
    assert api.ws("POST", "/backlog", "operator", entry("bl-other", "proj-b")).status == 201

    def call(method: str, rest: str, body: object = None) -> int:
        return api.call(method, f"/v1/workspaces/{WS}{rest}", token=token, body=body).status

    assert api.call("GET", "/v1/session", token=token).body["role"] == "filer"
    assert call("POST", "/backlog", entry("bl-filed")) == 201
    assert call("GET", "/backlog/bl-filed") == 200
    assert call("GET", "/projects/proj-a/backlog") == 200
    assert call("GET", "/items/item-1") == 200
    assert call("GET", "/items/item-1/timeline") == 200
    assert call("GET", "/items/item-1/runs") == 200
    assert call("GET", "/items/item-1/findings") == 200
    assert call("GET", "/items/item-1/log") == 200
    assert call("GET", "/runs?project_id=proj-a") == 200
    assert call("GET", "/runs?project_id=proj-b") == 403
    # No other operation of the matrix: the roles say so, and so do the calls.
    allowed = {
        "getSession",
        "renewSession",
        "createBacklogEntry",
        "listBacklog",
        "getBacklogEntry",
        "getItem",
        "getItemTimeline",
        "listItemRuns",
        "listRuns",
        "getItemFindings",
        "getItemLog",
    }
    assert {op for op, o in permissions.OPERATIONS.items() if "filer" in o.roles} == allowed
    assert not permissions.capabilities("filer")
    for method, rest, body in [
        ("POST", "/items", {}),
        ("POST", "/backlog/bl-filed/admit", {}),
        ("POST", "/backlog/bl-filed/rank", {"to": "top"}),
        ("PATCH", "/backlog/bl-filed", {"title": "x"}),
        ("POST", "/backlog/bl-filed/drop", {"reason": "x"}),
        ("POST", "/items/item-1/requests", {"answer": "resume", "reason": "x"}),
        ("POST", "/tasks", task("task-f", origin="sensor")),
        ("GET", "/tasks", None),
        ("GET", "/projects/proj-a/items", None),
    ]:
        assert call(method, rest, body) == 403, (method, rest)
    # Another project's entries: read, list and file are all refused.
    assert call("GET", "/backlog/bl-other") == 403
    assert call("GET", "/projects/proj-b/backlog") == 403
    assert call("POST", "/backlog", entry("bl-elsewhere", "proj-b")) == 403


@requires_postgres
def test_a_filer_renews_itself_and_the_old_token_lives_until_its_expiry(api: Api) -> None:
    """SY-DEC-035: a renewal issues a fresh token and leaves the presented one valid until
    its own expiry — copies of one token are shared through the credential store, so one
    holder's renewal must not strand the others."""
    old = filer_token(api, "filer-r", "proj-a")
    renewed = api.call("POST", "/v1/session/renew", token=old)
    assert renewed.status == 201, renewed.body
    assert set(renewed.body) == {"token", "expires_at"}
    new = renewed.body["token"]
    assert new != old
    # The presented token still authenticates, and a second holder renewing the same
    # stored token succeeds the same way: nobody is stranded by either renewal.
    assert api.call("GET", "/v1/session", token=old).status == 200
    renewed_again = api.call("POST", "/v1/session/renew", token=old)
    assert renewed_again.status == 201, renewed_again.body
    newest = renewed_again.body["token"]
    assert newest not in (old, new)
    for each in (old, new, newest):
        assert api.call("GET", "/v1/session", token=each).status == 200
    session = api.call("GET", "/v1/session", token=new)
    assert session.status == 200
    assert (session.body["role"], session.body["project_id"]) == ("filer", "proj-a")
    assert session.body["expires_at"] == renewed.body["expires_at"]
    # The same binding: its project confinement still applies to the fresh token.
    assert (
        api.call("GET", "/v1/workspaces/" + WS + "/projects/proj-b/backlog", token=new).status
        == 403
    )
    with api.db() as conn:
        rows = conn.execute(
            "SELECT count(*) FILTER (WHERE revoked_at IS NULL), count(*) FROM sortyard.api_token"
            " WHERE role_binding_id = 'rb-filer-r'"
        ).fetchone()
    assert rows == (3, 3)
    # The renewed-from token dies at its own expiry, not before: age it past expiry and it
    # is refused, for reading and for renewing, while its successors live on.
    with api.db() as conn:
        conn.execute(
            "UPDATE sortyard.api_token SET expires_at = now() - interval '1 second'"
            " WHERE token_sha256 = %s",
            [auth.hash_token(old)],
        )
    assert api.call("GET", "/v1/session", token=old).status == 401
    assert api.call("POST", "/v1/session/renew", token=old).status == 401
    assert api.call("GET", "/v1/session", token=new).status == 200


@requires_postgres
def test_a_token_revoked_outright_is_refused_at_once_renewed_or_not(api: Api) -> None:
    """SY-DEC-035: the overlap covers renewal only. A token revoked outright — the
    compromise response — stops working immediately, and so does a fresh token revoked
    after its renewal; revoking one says nothing about the other."""
    old = filer_token(api, "filer-x", "proj-a")
    renewed = api.call("POST", "/v1/session/renew", token=old)
    assert renewed.status == 201, renewed.body
    new = renewed.body["token"]
    with api.db() as conn:
        conn.execute(
            "UPDATE sortyard.api_token SET revoked_at = now() WHERE token_sha256 = %s",
            [auth.hash_token(new)],
        )
    assert api.call("GET", "/v1/session", token=new).status == 401
    assert api.call("POST", "/v1/session/renew", token=new).status == 401
    assert api.call("GET", "/v1/session", token=old).status == 200
    with api.db() as conn:
        conn.execute(
            "UPDATE sortyard.api_token SET revoked_at = now() WHERE token_sha256 = %s",
            [auth.hash_token(old)],
        )
    assert api.call("GET", "/v1/session", token=old).status == 401


@requires_postgres
def test_only_a_live_filer_token_renews(api: Api) -> None:
    for role in ("operator", "viewer", "admin", "conductor", "grooming-agent", "sensor"):
        assert api.call("POST", "/v1/session/renew", role).status == 403, role
    assert api.call("POST", "/v1/session/renew", token="sy_nonsense").status == 401
    assert api.call("POST", "/v1/session/renew").status == 401
    expired = filer_token(api, "filer-e")
    revoked = filer_token(api, "filer-v")
    gone = filer_token(api, "filer-g")
    with api.db() as conn:
        conn.execute(
            "UPDATE sortyard.api_token SET expires_at = now() - interval '1 second'"
            " WHERE role_binding_id = 'rb-filer-e'"
        )
        conn.execute(
            "UPDATE sortyard.api_token SET revoked_at = now() WHERE role_binding_id = 'rb-filer-v'"
        )
        conn.execute("DELETE FROM sortyard.role_binding WHERE id = 'rb-filer-g'")
    for token in (expired, revoked, gone):
        assert api.call("POST", "/v1/session/renew", token=token).status == 401


def blocked_by(api: Api, pid: int) -> bool:
    """Whether a session is waiting on a lock the session `pid` holds."""
    with api.db() as conn:
        row = conn.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))", [pid]
        ).fetchone()
    return row is not None and row[0] > 0


@requires_postgres
def test_a_renewal_waiting_on_a_disable_is_refused_once_the_disable_commits(api: Api) -> None:
    """The operator is disabled in a transaction that has not committed when the renewal starts:
    the renewal waits for it and is then refused, never issuing a token after the disable."""
    import threading

    token = filer_token(api, "filer-dis")
    done: dict[str, int] = {}
    with api.db() as disabling, disabling.transaction():
        disabling.execute(
            "UPDATE sortyard.operator SET doc = jsonb_set(doc, '{state}', '\"disabled\"')"
            " WHERE workspace_id = %s AND id = 'op-filer-dis'",
            [WS],
        )
        renewal = threading.Thread(
            target=lambda: done.update(
                status=api.call("POST", "/v1/session/renew", token=token).status
            )
        )
        renewal.start()
        # The renewal's session waits on the disabling transaction's row lock.
        deadline = time.monotonic() + 30
        while not blocked_by(api, disabling.info.backend_pid):
            assert time.monotonic() < deadline, "the renewal never waited for the disable"
            assert renewal.is_alive(), "the renewal ended before the disable committed"
            time.sleep(0.02)
        assert renewal.is_alive(), "the renewal waits for the disable to commit"
    renewal.join(10.0)
    assert done.get("status") == 401
    with api.db() as conn:
        live = conn.execute(
            "SELECT count(*) FROM sortyard.api_token WHERE role_binding_id = 'rb-filer-dis'"
            " AND revoked_at IS NULL"
        ).fetchone()
    assert live == (1,), "the old token stays as it was, and no new one was issued"


@requires_postgres
def test_a_renewal_lives_the_cli_default_or_the_servers_smaller_cap(api: Api) -> None:
    for name, cap, expected in (("filer-c1", 86400, 12 * 3600), ("filer-c2", 600, 600)):
        token = filer_token(api, name)
        with api.db() as conn:
            principal = auth.authenticate(conn, token)
            assert principal is not None
            issued = auth.renew_filer_token(conn, principal, cap)
            lifetime = (issued.expires_at - datetime.now(UTC)).total_seconds()
        assert expected - 5 < lifetime <= expected, name


@requires_postgres
def test_a_renewal_is_audited_and_ledgered(api: Api) -> None:
    renewed = api.call("POST", "/v1/session/renew", token=filer_token(api, "filer-au"))
    assert renewed.status == 201
    with api.db() as conn:
        audited = conn.execute(
            "SELECT count(*) FROM sortyard.audit_log WHERE doc ->> 'action' = 'update'"
            " AND doc -> 'object' ->> 'kind' = 'api_token'"
            " AND doc -> 'actor' ->> 'id' = 'op-filer-au'"
        ).fetchone()
        ledgered = conn.execute(
            "SELECT count(*) FROM sortyard.event WHERE transition = 'token_renewed'"
        ).fetchone()
    assert audited is not None and audited[0] == 1
    assert ledgered is not None and ledgered[0] >= 1


@requires_postgres
def test_a_reroled_bindings_tokens_lose_the_filer_role_at_once(api: Api) -> None:
    """SY-DEC-035: the overlap is no shelter from a re-role. The moment the binding grants
    another role, every live token of it — the original and its renewal alike — holds only
    that role: the session names it, and renewing is refused as the new role."""
    old = filer_token(api, "filer-rr", "proj-a")
    renewed = api.call("POST", "/v1/session/renew", token=old)
    assert renewed.status == 201, renewed.body
    new = renewed.body["token"]
    with api.db() as conn:
        conn.execute(
            "UPDATE sortyard.role_binding SET doc = jsonb_set(doc, '{role}', '\"viewer\"')"
            " WHERE id = 'rb-filer-rr'"
        )
    for each in (old, new):
        session = api.call("GET", "/v1/session", token=each)
        assert session.status == 200
        assert session.body["role"] == "viewer"
        assert api.call("POST", "/v1/session/renew", token=each).status == 403
