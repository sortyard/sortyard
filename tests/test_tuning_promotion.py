"""Acceptance (sy-tuning-promotion-v2, roadmap component 16): a definition version adopted with
the eval results that justify it, and the outcomes of the items pinned to each version.

Called over HTTP against the API service and a real Postgres (tests/api_harness.py). Items are
admitted through admitItem, which pins them to their project's state table version; eval runs
are recorded as the Eval Runner records them (a sortyard.eval_run row), with the verdict each
case names.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from psycopg.types.json import Jsonb

from sortyard.kernel import capabilities, states
from tests.api_harness import OTHER_WS, WS, Api, running_api
from tests.kernel_db import SPEC
from tests.pg import requires_postgres

TABLE = states.shipped_text()
SLOW = TABLE.replace('probe = true\nlimit = "10m"', 'probe = true\nlimit = "30m"', 1)
BASE = "/definitions/state-table"
PROJECT = "proj-a"
LANE = capabilities.load(capabilities.example_text()).name
AT = datetime.now(UTC) - timedelta(hours=1)


@pytest.fixture
def api() -> Iterator[Api]:
    yield from running_api()


def an_eval(eid: str = "eval-unattended", version: str = "1.0.0") -> dict[str, Any]:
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
    }


_RUNS = 0


def run(
    api: Api,
    subject: str,
    verdict: str,
    *,
    eval_version: str = "1.0.0",
    workspace: str = WS,
) -> str:
    """One eval run as the Eval Runner records it, each recorded after the one before."""
    global _RUNS
    _RUNS += 1
    rid = f"er-test-{_RUNS:04d}"
    doc = {
        "id": rid,
        "workspace_id": workspace,
        "eval": {"id": "eval-unattended", "version": eval_version},
        "subject_ref": subject,
        "verdict": verdict,
        "evidence": [],
        **({"absent_reason": "not_ended"} if verdict == "absent" else {}),
        "host": "test",
        "ran_at": (AT + timedelta(seconds=_RUNS)).isoformat().replace("+00:00", "Z"),
    }
    with api.db() as conn:
        conn.execute(
            "INSERT INTO sortyard.eval_run (doc, recorded_at) VALUES (%s, %s)",
            [Jsonb(doc), AT + timedelta(seconds=_RUNS)],
        )
    return rid


def adopt(api: Api, text: str, **extra: Any) -> Any:
    return api.ws(
        "POST", f"{BASE}/versions", "operator", {"text": text, "project_id": PROJECT, **extra}
    )


def admit(api: Api, item: str) -> None:
    reply = api.ws(
        "POST",
        "/items",
        "operator",
        {
            "id": item,
            "project_id": PROJECT,
            "title": item,
            "lane": LANE,
            "repository": "example/app",
            "spec": SPEC,
        },
    )
    assert reply.status == 201, reply.body


def outcomes(api: Api, version: int, role: str = "viewer", **query: str) -> Any:
    asked = {"project_id": PROJECT, "eval_id": "eval-unattended", "eval_version": "1.0.0", **query}
    q = "&".join(f"{k}={v}" for k, v in asked.items())
    return api.ws("GET", f"{BASE}/versions/{version}/outcomes?{q}", role)


def written(api: Api) -> tuple[int, int, int]:
    with api.db() as conn:
        counts = [
            conn.execute(sql).fetchone()[0]  # type: ignore[index]
            for sql in (
                "SELECT count(*) FROM sortyard.workflow",
                "SELECT count(*) FROM sortyard.audit_log",
                "SELECT count(*) FROM sortyard.event",
            )
        ]
    return counts[0], counts[1], counts[2]


@requires_postgres
def test_case_1_adoption_names_its_evidence(api: Api) -> None:
    r1, r2 = run(api, "ITEM-X", "pass"), run(api, "ITEM-Y", "fail")
    made = adopt(api, TABLE, evidence=[r1, r2])
    assert made.status == 201, made.body
    assert made.body["evidence"] == [r1, r2]
    got = api.ws("GET", f"{BASE}/versions/1?project_id={PROJECT}", "viewer")
    assert got.status == 200 and got.body["evidence"] == [r1, r2]
    listed = api.ws("GET", f"{BASE}/versions?project_id={PROJECT}", "viewer")
    assert listed.body["items"][0]["evidence"] == [r1, r2]
    with api.db() as conn:
        audit = conn.execute(
            "SELECT doc FROM sortyard.audit_log WHERE doc -> 'object' ->> 'id' = %s",
            [f"state-table/project/{PROJECT}"],
        ).fetchall()
        events = conn.execute(
            "SELECT doc FROM sortyard.event WHERE doc -> 'object' ->> 'id' = %s",
            [f"state-table/project/{PROJECT}"],
        ).fetchall()
    assert len(audit) == 1 and len(events) == 1
    assert audit[0][0]["after"]["evidence"] == [r1, r2]
    assert events[0][0]["facts"]["evidence"] == [r1, r2]
    # The same request again adopts nothing.
    again = adopt(api, TABLE, evidence=[r1, r2])
    assert again.status == 200 and again.body["version"] == 1


@requires_postgres
def test_case_2_an_unknown_run_is_refused(api: Api) -> None:
    before = api.ws("GET", f"{BASE}/versions?project_id={PROJECT}", "viewer").body
    refused = adopt(api, TABLE, evidence=["er-nowhere"])
    assert refused.status == 422, refused.body
    assert refused.body["reason_code"] == "evidence"
    assert api.ws("GET", f"{BASE}/versions?project_id={PROJECT}", "viewer").body == before


@requires_postgres
def test_case_3_an_absent_verdict_or_another_workspaces_run_is_refused(api: Api) -> None:
    good = run(api, "ITEM-X", "pass")
    absent = run(api, "ITEM-X", "absent")
    theirs = run(api, "ITEM-X", "pass", workspace=OTHER_WS)
    before = written(api)
    for evidence in ([good, absent], [theirs], [good, theirs]):
        refused = adopt(api, TABLE, evidence=evidence)
        assert refused.status == 422, refused.body
        assert refused.body["reason_code"] == "evidence"
        assert written(api) == before


@requires_postgres
def test_case_4_an_adoption_without_evidence_is_as_before(api: Api) -> None:
    made = adopt(api, TABLE)
    assert made.status == 201, made.body
    assert "evidence" not in made.body
    got = api.ws("GET", f"{BASE}/versions/1?project_id={PROJECT}", "viewer").body
    assert "evidence" not in got


@requires_postgres
def test_case_5_outcomes_per_pinned_version(api: Api) -> None:
    assert api.ws("POST", "/evals", "operator", an_eval()).status == 201
    assert adopt(api, TABLE).status == 201
    for item in ("ITEM-A", "ITEM-B", "ITEM-D"):
        admit(api, item)
    assert adopt(api, SLOW, reason="checks take 25 minutes").status == 201
    admit(api, "ITEM-C")
    run(api, "ITEM-A", "pass")
    run(api, "ITEM-A", "fail")
    run(api, "ITEM-B", "fail")
    run(api, "ITEM-C", "pass")
    # Another eval version's run of D is not E 1.0.0's.
    run(api, "ITEM-D", "pass", eval_version="2.0.0")
    first = outcomes(api, 1)
    assert first.status == 200, first.body
    assert {k: first.body[k] for k in ("pass", "fail", "absent", "unrun")} == {
        "pass": 0,
        "fail": 2,
        "absent": 0,
        "unrun": 1,
    }
    assert first.body["version"] == 1 and first.body["eval"] == {
        "id": "eval-unattended",
        "version": "1.0.0",
    }
    second = outcomes(api, 2, role="operator")
    assert second.status == 200, second.body
    assert {k: second.body[k] for k in ("pass", "fail", "absent", "unrun")} == {
        "pass": 1,
        "fail": 0,
        "absent": 0,
        "unrun": 0,
    }


@requires_postgres
def test_case_6_unknown_version_or_eval_is_404_and_a_viewer_reads(api: Api) -> None:
    assert api.ws("POST", "/evals", "operator", an_eval()).status == 201
    assert adopt(api, TABLE).status == 201
    assert outcomes(api, 1).status == 200
    assert outcomes(api, 7).status == 404
    assert outcomes(api, 1, eval_id="eval-nowhere").status == 404
    assert outcomes(api, 1, eval_version="9.9.9").status == 404
