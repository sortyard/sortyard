"""Acceptance (sy-eval-runner-v2, roadmap component 16): evals, their runs and the Eval Runner.

Evals are versioned definitions served through the spec's §3.8 surface (createEval,
proposeEvalVersion, getEval, listEvals, listEvalVersions, getEvalVersion), called over HTTP
against the API service and a real Postgres. createEvalRun holds a request (202, the run's id);
the runner's pass (`sortyard.services.eval_runner.run_once`, in-process) records each held
request as one sortyard.eval_run row and one eval-verdict ledger Event, in one transaction. The
first check, `merged-unattended`, is owner intent I132's measure per item, read from the item's
own timeline, which is recorded here through the ledger's record step as the workflow records
it.
"""

from __future__ import annotations

import functools
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from importlib import resources
from typing import Any

import psycopg
import pytest

from sortyard.api import auth
from sortyard.kernel.ledger import Ledger
from sortyard.kernel.states import StateTable, load
from sortyard.services import eval_runner
from tests.api_harness import OTHER_WS, WS, Api, role_binding, running_api
from tests.pg import requires_postgres

TABLE: StateTable = load(
    resources.files("sortyard.kernel").joinpath("item_states.toml").read_text()
)


@pytest.fixture
def api() -> Iterator[Api]:
    yield from running_api()


def an_eval(eid: str = "eval-unattended", version: str = "1.0.0", **extra: Any) -> dict[str, Any]:
    return {
        "id": eid,
        "workspace_id": WS,
        "version": version,
        "name": "merged with no one in the loop",
        "subject": "chain",
        "method": "deterministic",
        "check": "merged-unattended",
        "criteria": ["the item merged and no stay on its timeline was a person's"],
        "absent_state": {"behaviour": "record", "reason_code": "not_ended"},
        "posture": "advisory",
        **extra,
    }


class Items:
    """Items of the API's workspace, their stays recorded as the item workflow records them."""

    def __init__(self, api: Api) -> None:
        self.ledger = Ledger(functools.partial(psycopg.connect, api.conninfo))
        self.at = datetime.now(UTC) - timedelta(hours=1)

    def item(self, item: str, *states: str, project: str = "proj-a") -> None:
        self.ledger.create_item(tenant=WS, item=item, project=project, title=f"Item {item}")
        before = ""
        for sequence, state in enumerate(states, start=1):
            declared = TABLE.state(state)
            self.at += timedelta(minutes=1)
            self.ledger.record(
                {
                    "item": item,
                    "tenant": WS,
                    "sequence": sequence,
                    "state": state,
                    "state_kind": declared.kind,
                    "lifecycle": declared.lifecycle,
                    "owner": declared.owner,
                    "limit": declared.limit.text if declared.limit else None,
                    "reason": declared.reason,
                    "entered_at": self.at.isoformat(),
                    "from_state": before or None,
                    "from_kind": TABLE.state(before).kind if before else None,
                    "cause": "outcome" if before else "start",
                }
            )
            before = state


def events(api: Api, kind: str, oid: str | None = None) -> list[dict[str, Any]]:
    with api.db() as conn:
        rows = conn.execute(
            "SELECT doc FROM sortyard.event WHERE doc -> 'object' ->> 'kind' = %s"
            " AND (%s::text IS NULL OR doc -> 'object' ->> 'id' = %s) ORDER BY seq",
            [kind, oid, oid],
        ).fetchall()
    return [dict(r[0]) for r in rows]


def item_events(api: Api, item: str) -> list[str]:
    with api.db() as conn:
        rows = conn.execute(
            "SELECT event_id FROM sortyard.item_run WHERE workspace_id = %s AND item_id = %s"
            " ORDER BY sequence",
            [WS, item],
        ).fetchall()
    return [str(r[0]) for r in rows]


def verdicts(api: Api, run_id: str | None = None) -> list[dict[str, Any]]:
    return [e for e in events(api, "eval_run", run_id) if e["transition"]["name"] == "eval-verdict"]


def run_eval(api: Api, subject: str, eid: str = "eval-unattended", role: str = "operator") -> str:
    made = api.ws("POST", f"/evals/{eid}/runs", role, {"subject_ref": subject})
    assert made.status == 202, made.body
    run_id = made.body["object"]["id"]
    assert made.body["object"]["kind"] == "eval_run"
    return str(run_id)


def runner_pass(api: Api) -> list[str]:
    return eval_runner.run_once(functools.partial(psycopg.connect, api.conninfo), host="test")


def recorded(api: Api, subject: str, eid: str = "eval-unattended") -> dict[str, Any]:
    run_id = run_eval(api, subject, eid)
    assert run_id in runner_pass(api)
    got = api.ws("GET", f"/eval-runs/{run_id}", "viewer")
    assert got.status == 200, got.body
    body: dict[str, Any] = got.body
    return body


@requires_postgres
def test_case_1_create_eval_get_it_refuse_the_same_id(api: Api) -> None:
    made = api.ws("POST", "/evals", "operator", an_eval())
    assert made.status == 201, made.body
    got = api.ws("GET", "/evals/eval-unattended", "operator")
    assert got.status == 200
    assert got.body == made.body
    assert got.body["check"] == "merged-unattended"
    again = api.ws("POST", "/evals", "operator", an_eval(version="2.0.0"))
    assert again.status == 409, again.body
    assert len(events(api, "eval", "eval-unattended")) == 1
    with api.db() as conn:
        (audits,) = conn.execute(
            "SELECT count(*) FROM sortyard.audit_log WHERE doc -> 'object' ->> 'kind' = 'eval'"
            " AND doc -> 'object' ->> 'id' = 'eval-unattended'"
        ).fetchone()  # type: ignore[misc]
    assert audits == 1


@requires_postgres
def test_case_2_versions_are_proposed_listed_and_refused(api: Api) -> None:
    first = api.ws("POST", "/evals", "operator", an_eval())
    assert first.status == 201
    second = api.ws("POST", "/evals/eval-unattended/versions", "operator", an_eval(version="1.1.0"))
    assert second.status == 201, second.body
    listed = api.ws("GET", "/evals/eval-unattended/versions", "viewer")
    assert listed.status == 200
    assert [v["version"] for v in listed.body["items"]] == ["1.0.0", "1.1.0"]
    for stored in (first.body, second.body):
        one = api.ws("GET", f"/evals/eval-unattended/versions/{stored['version']}", "viewer")
        assert one.status == 200 and one.body == stored
    again = api.ws("POST", "/evals/eval-unattended/versions", "operator", an_eval(version="1.1.0"))
    assert again.status == 409
    unknown = api.ws("POST", "/evals/eval-none/versions", "operator", an_eval("eval-none"))
    assert unknown.status == 404
    no_absent = an_eval(version="1.2.0")
    del no_absent["absent_state"]
    bad_check = an_eval(version="1.3.0", check="deploy-green")
    for body in (no_absent, bad_check):
        refused = api.ws("POST", "/evals/eval-unattended/versions", "operator", body)
        assert refused.status == 422, refused.body
    refused = api.ws("POST", "/evals", "operator", an_eval("eval-other", check="deploy-green"))
    assert refused.status == 422
    assert api.ws("GET", "/evals/eval-other", "viewer").status == 404
    listed = api.ws("GET", "/evals/eval-unattended/versions", "viewer")
    assert [v["version"] for v in listed.body["items"]] == ["1.0.0", "1.1.0"]
    assert len(events(api, "eval")) == 2


@requires_postgres
def test_case_3_a_run_is_held_then_recorded_pass_with_its_evidence(api: Api) -> None:
    assert api.ws("POST", "/evals", "operator", an_eval()).status == 201
    Items(api).item("it-clean", "admitted", "building", "checking", "merging", "merged")
    run_id = run_eval(api, "it-clean")
    assert api.ws("GET", f"/eval-runs/{run_id}", "viewer").status == 404
    assert api.ws("GET", "/eval-runs", "viewer").body["items"] == []
    assert runner_pass(api) == [run_id]
    got = api.ws("GET", f"/eval-runs/{run_id}", "viewer")
    assert got.status == 200
    assert got.body["verdict"] == "pass"
    assert got.body["eval"] == {"id": "eval-unattended", "version": "1.0.0"}
    assert got.body["subject_ref"] == "it-clean"
    assert got.body["evidence"] == [
        {"kind": "event", "ref": ref} for ref in item_events(api, "it-clean")
    ]
    assert len(got.body["evidence"]) == 5
    (event,) = verdicts(api)
    assert event["object"] == {"kind": "eval_run", "id": run_id}
    assert event["facts"]["run_id"] == run_id
    assert event["facts"]["eval"] == {"id": "eval-unattended", "version": "1.0.0"}
    assert event["facts"]["verdict"] == "pass"


@requires_postgres
def test_case_4_withdrawn_or_person_stay_fails(api: Api) -> None:
    assert api.ws("POST", "/evals", "operator", an_eval()).status == 201
    items = Items(api)
    items.item("it-withdrawn", "admitted", "building", "decision", "withdrawn")
    items.item(
        "it-attended",
        "admitted",
        "building",
        "decision",
        "escalated",
        "decision",
        "building",
        "merging",
        "merged",
    )
    assert recorded(api, "it-withdrawn")["verdict"] == "fail"
    attended = recorded(api, "it-attended")
    assert attended["verdict"] == "fail"
    assert len(attended["evidence"]) == 8


@requires_postgres
def test_case_5_in_work_or_no_item_is_absent(api: Api) -> None:
    assert api.ws("POST", "/evals", "operator", an_eval()).status == 201
    Items(api).item("it-working", "admitted", "building")
    working = recorded(api, "it-working")
    assert working["verdict"] == "absent"
    assert working["absent_reason"] == "not-ended"
    nothing = recorded(api, "it-nowhere")
    assert nothing["verdict"] == "absent"
    assert nothing["absent_reason"] == "no-subject"


@requires_postgres
def test_case_6_agent_judge_is_not_run(api: Api) -> None:
    judged = an_eval("eval-judged", method="agent-judge")
    del judged["check"]
    assert api.ws("POST", "/evals", "operator", judged).status == 201
    Items(api).item("it-clean", "admitted", "building", "merging", "merged")
    run = recorded(api, "it-clean", "eval-judged")
    assert run["verdict"] == "absent"
    assert run["absent_reason"] == "method-not-run"


@requires_postgres
def test_case_7_each_request_is_recorded_once(api: Api) -> None:
    assert api.ws("POST", "/evals", "operator", an_eval()).status == 201
    Items(api).item("it-clean", "admitted", "building", "merging", "merged")
    first, second = run_eval(api, "it-clean"), run_eval(api, "it-nowhere")
    assert runner_pass(api) == [first, second]
    assert runner_pass(api) == []
    with api.db() as conn:
        (runs,) = conn.execute("SELECT count(*) FROM sortyard.eval_run").fetchone()  # type: ignore[misc]
        (held,) = conn.execute("SELECT count(*) FROM sortyard.eval_request").fetchone()  # type: ignore[misc]
    assert (runs, held) == (2, 0)
    assert len(verdicts(api, first)) == 1
    assert len(verdicts(api, second)) == 1


@requires_postgres
def test_case_8_viewer_reads_conductor_runs(api: Api) -> None:
    assert api.ws("POST", "/evals", "operator", an_eval()).status == 201
    run_id = run_eval(api, "it-nowhere")
    runner_pass(api)
    for path in ("/evals", "/evals/eval-unattended", "/eval-runs", f"/eval-runs/{run_id}"):
        assert api.ws("GET", path, "viewer").status == 200, path
    refused = api.ws("POST", "/evals", "viewer", an_eval("eval-viewer"))
    assert refused.status == 403
    refused = api.ws("POST", "/evals/eval-unattended/runs", "viewer", {"subject_ref": "it-nowhere"})
    assert refused.status == 403
    issued = api.issue("conductor")
    assert issued.status == 201, issued.body
    made = api.call(
        "POST",
        f"/v1/workspaces/{WS}/evals/eval-unattended/runs",
        body={"subject_ref": "it-nowhere"},
        token=issued.body["token"],
    )
    assert made.status == 202, made.body


@requires_postgres
def test_case_9_runs_filter_by_subject_and_verdict(api: Api) -> None:
    assert api.ws("POST", "/evals", "operator", an_eval()).status == 201
    items = Items(api)
    items.item("it-clean", "admitted", "building", "merging", "merged")
    items.item("it-withdrawn", "admitted", "building", "decision", "withdrawn")
    passed, failed = recorded(api, "it-clean"), recorded(api, "it-withdrawn")
    absent = recorded(api, "it-nowhere")

    def ids(query: str) -> list[str]:
        got = api.ws("GET", f"/eval-runs?{query}", "viewer")
        assert got.status == 200, got.body
        return [run["id"] for run in got.body["items"]]

    assert ids("subject_ref=it-clean") == [passed["id"]]
    assert ids("verdict=fail") == [failed["id"]]
    assert ids("verdict=absent") == [absent["id"]]
    assert ids("subject_ref=it-clean&verdict=fail") == []
    assert api.ws("GET", "/eval-runs?verdict=maybe", "viewer").status == 400


def scoped_tokens(api: Api) -> None:
    """Operator accounts confined to proj-a: an operator and a viewer."""
    for role in ("operator", "viewer"):
        api.insert(
            "operator",
            {
                "id": f"op-a-{role}",
                "workspace_id": WS,
                "subject": f"oidc|a-{role}",
                "display_name": f"a-{role}",
                "state": "active",
            },
        )
        rb = role_binding(f"rb-a-{role}", "operator", f"op-a-{role}", role)
        rb["scope"] = {"kind": "project", "ref": "proj-a"}
        api.insert("role_binding", rb)
        with api.db() as conn:
            api.tokens[f"a-{role}"] = auth.issue_operator_token(
                conn, rb["id"], on_behalf_of="test-operator"
            ).token


@requires_postgres
def test_project_scoped_callers_reach_runs_of_their_projects_items_only(api: Api) -> None:
    """A project-confined token requests, lists and reads runs of its own project's items only,
    as getItemTimeline serves their Events; a subject naming no item is no project's."""
    scoped_tokens(api)
    assert api.ws("POST", "/evals", "operator", an_eval()).status == 201
    assert api.ws("POST", "/evals", "a-operator", an_eval("eval-mine")).status == 403
    items = Items(api)
    items.item("it-a", "admitted", "building", "merging", "merged")
    items.item("it-b", "admitted", "building", "merging", "merged", project="proj-b")
    for subject in ("it-b", "it-nowhere"):
        refused = api.ws(
            "POST", "/evals/eval-unattended/runs", "a-operator", {"subject_ref": subject}
        )
        assert refused.status == 403, (subject, refused.body)
    mine = run_eval(api, "it-a", role="a-operator")
    theirs = run_eval(api, "it-b")
    nowhere = run_eval(api, "it-nowhere")
    assert runner_pass(api) == [mine, theirs, nowhere]
    assert api.ws("GET", "/items/it-b/timeline", "a-viewer").status == 403
    for role in ("a-viewer", "a-operator"):
        assert api.ws("GET", f"/eval-runs/{mine}", role).status == 200
        for other in (theirs, nowhere):
            assert api.ws("GET", f"/eval-runs/{other}", role).status == 403, (role, other)
        listed = api.ws("GET", "/eval-runs", role)
        assert [r["id"] for r in listed.body["items"]] == [mine]
        filtered = api.ws("GET", "/eval-runs?subject_ref=it-b", role)
        assert filtered.status == 200 and filtered.body["items"] == []
    everything = api.ws("GET", "/eval-runs", "viewer")
    assert [r["id"] for r in everything.body["items"]] == [mine, theirs, nowhere]


@requires_postgres
def test_concurrent_version_writes_of_one_eval_are_serialised(api: Api) -> None:
    """Racing writes of one eval id: exactly one is written, every other is 409 (never a
    second 201, never a 500), with one ledger Event and one audit entry per version."""

    def race(calls: list[tuple[str, dict[str, Any]]]) -> list[int]:
        statuses: list[int] = [0] * len(calls)
        start = threading.Barrier(len(calls))

        def go(i: int, path: str, body: dict[str, Any]) -> None:
            start.wait()
            statuses[i] = api.ws("POST", path, "operator", body).status

        threads = [
            threading.Thread(target=go, args=(i, path, body))
            for i, (path, body) in enumerate(calls)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return sorted(statuses)

    created = race([("/evals", an_eval(version=f"1.{n}.0")) for n in range(6)])
    assert created == [201, 409, 409, 409, 409, 409]
    proposed = race(
        [("/evals/eval-unattended/versions", an_eval(version="2.0.0")) for _ in range(6)]
    )
    assert proposed == [201, 409, 409, 409, 409, 409]
    listed = api.ws("GET", "/evals/eval-unattended/versions", "viewer")
    assert len(listed.body["items"]) == 2
    assert len(events(api, "eval", "eval-unattended")) == 2
    with api.db() as conn:
        (audits,) = conn.execute(
            "SELECT count(*) FROM sortyard.audit_log WHERE doc -> 'object' ->> 'kind' = 'eval'"
        ).fetchone()  # type: ignore[misc]
    assert audits == 2


@requires_postgres
def test_another_workspaces_versions_neither_hide_nor_break_this_ones(api: Api) -> None:
    """The same eval id in two workspaces: a newer version in the other workspace leaves this
    one's eval in its list, and a version the other workspace holds is refused 409."""
    assert api.ws("POST", "/evals", "operator", an_eval()).status == 201
    theirs = {**an_eval(version="9.0.0"), "workspace_id": OTHER_WS, "content_hash": "x"}
    api.insert("eval", theirs)
    listed = api.ws("GET", "/evals", "viewer")
    assert [(e["id"], e["version"]) for e in listed.body["items"]] == [("eval-unattended", "1.0.0")]
    taken = api.ws("POST", "/evals/eval-unattended/versions", "operator", an_eval(version="9.0.0"))
    assert taken.status == 409, taken.body
    api.insert("eval", {**an_eval("eval-theirs"), "workspace_id": OTHER_WS, "content_hash": "x"})
    assert api.ws("POST", "/evals", "operator", an_eval("eval-theirs")).status == 409
    assert api.ws("GET", "/evals", "viewer").body["items"] == listed.body["items"]


@requires_postgres
def test_a_check_is_refused_on_a_subject_it_does_not_read(api: Api) -> None:
    """merged-unattended reads its subject_ref as an item id: an eval naming it on another
    subject is refused (422), and nothing is written."""
    for subject in ("product", "stage_output"):
        refused = api.ws("POST", "/evals", "operator", an_eval(subject=subject))
        assert refused.status == 422, (subject, refused.body)
    assert api.ws("POST", "/evals", "operator", an_eval()).status == 201
    refused = api.ws(
        "POST",
        "/evals/eval-unattended/versions",
        "operator",
        an_eval(version="2.0.0", subject="product"),
    )
    assert refused.status == 422
    assert len(events(api, "eval")) == 1


@requires_postgres
def test_a_project_scoped_operator_is_refused_before_any_version_is_looked_up(api: Api) -> None:
    """An eval is workspace-wide: a project-confined operator is refused 403 whether the
    (id, version) it names is held by another workspace, by this one, or by none, so the
    refusal tells it nothing about which versions exist anywhere."""
    scoped_tokens(api)
    assert api.ws("POST", "/evals", "operator", an_eval("eval-ours")).status == 201
    api.insert("eval", {**an_eval("eval-theirs"), "workspace_id": OTHER_WS, "content_hash": "x"})
    for eid in ("eval-theirs", "eval-ours", "eval-unused"):
        created = api.ws("POST", "/evals", "a-operator", an_eval(eid))
        assert created.status == 403, (eid, created.body)
        proposed = api.ws("POST", f"/evals/{eid}/versions", "a-operator", an_eval(eid))
        assert proposed.status == 403, (eid, proposed.body)
    # Neither does a body the write would refuse for another reason reach that refusal.
    assert api.ws("POST", "/evals", "a-operator", an_eval(check="deploy-green")).status == 403
    assert len(events(api, "eval")) == 1
