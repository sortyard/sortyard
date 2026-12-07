"""Acceptance (audit of 2026-12-07, S1): every read of an item serves its stored records through
one redaction (`sortyard.api.handlers.redacted`), so no read serves a secret another withholds.

The fixtures are the probe secrets the audit planted: a classic GitHub token (`ghp_`), a
fine-grained one (`github_pat_`), an AWS access key id, and a `DB_PASSWORD=` assignment. Each is
put wherever an item's records can hold text a check printed, a worker wrote or a reviewer
reported: a red stay's output, a stuck fixer's reason, a review's findings, a build's proof,
a fix's answer reasons, GitHub's refusal, a decision's question (the timeline's Event carries
it), and plain fields of a detail. getItem, getItemTimeline, listItemRuns and getItemFindings
are then read through the real API, and no reply holds any of them.
"""

from __future__ import annotations

import functools
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest

from sortyard.api import handlers
from sortyard.kernel.ledger import Ledger
from tests.api_harness import WS, Api, running_api
from tests.pg import requires_postgres
from tests.verify_table import verify_table

GHP = "ghp_" + "Z" * 36
PAT = "github_pat_" + "11ABCDEFG0" * 4 + "_" + "x9Y8z7W6v5" * 5
AWS = "AKIAIOSFODNN7EXAMPLE"
DB_SECRET = "hunter2-probe-db-pass"
DB = f"DB_PASSWORD={DB_SECRET}"
SECRETS = (GHP, PAT, AWS, DB_SECRET)
SAID = f"export GITHUB_TOKEN={GHP}\nGH_PAT {PAT}\naws {AWS}\n{DB}\n"
H, B = "a" * 40, "b" * 40

FINDINGS = [
    {"key": f"leak-{GHP}", "text": f"the log prints {SAID}", "kind": "security"},
    {"key": "naming", "text": f"rename; see {AWS}", "repository": "x/y", "file": f"{PAT}.py"},
]
# The stays of one item, in order: each state and the detail it entered with.
STAYS: list[tuple[str, dict[str, Any]]] = [
    ("building", {"head": None, "note": f"started with {DB}"}),
    ("checking", {"head": H, "proof": [{"what": f"ran {GHP}", "command": f"make {DB}"}]}),
    ("reviewing", {"head": H, "finding": "checks failed: test", "output": SAID, "failed": [AWS]}),
    ("fixing", {"head": H, "finding": FINDINGS[0]["key"], "findings": FINDINGS, "dropped": 0}),
    (
        "escalated",
        {
            "head": B,
            "answers": {"codes": "d,-", "reasons": {"0": SAID}},
            "unresolved": [1],
            "reason": f"stuck: {SAID}",
            "refusals": {"said": SAID},
            "summary": f"{AWS} {GHP}",
            "question": {
                "state": "fixing",
                "cause": "outcome",
                "outcome": "unresolved",
                "detail": {"head": B, "output": SAID, "unresolved": [1], "note": PAT},
            },
        },
    ),
]


def record(ledger: Ledger, item: str) -> None:
    """The item and its stays, as its workflow records them (each stay a transition)."""
    ledger.create_item(tenant=WS, item=item, project="proj-a", title=item)
    table = verify_table()
    at = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
    before: str | None = None
    for n, (state, detail) in enumerate(STAYS, 1):
        declared = table.state(state)
        question = detail.get("question")
        ledger.record(
            {
                "item": item,
                "tenant": WS,
                "sequence": n,
                "state": state,
                "state_kind": declared.kind,
                "lifecycle": declared.lifecycle,
                "owner": declared.owner,
                "limit": declared.limit.text if declared.limit else None,
                "reason": declared.reason,
                "entered_at": (at + timedelta(minutes=n)).isoformat(),
                "from_state": before,
                "from_kind": None,
                "cause": "start" if before is None else "outcome",
                "outcome": None if before is None else "findings",
                "decision": {"answer": "escalate", "question": question} if question else None,
                "detail": detail,
            }
        )
        before = state


def leaked(reply: Any) -> list[str]:
    said = json.dumps(reply, default=str)
    return [secret for secret in SECRETS if secret in said]


@pytest.fixture
def api() -> Iterator[Api]:
    yield from running_api()


def test_the_fixtures_are_credential_shaped_and_one_function_withholds_them() -> None:
    for _, detail in STAYS:
        assert leaked(detail)  # every stay holds at least one probe secret
        assert not leaked(handlers.redacted(detail)), detail


@requires_postgres
def test_no_read_of_an_item_serves_a_probe_secret(api: Api) -> None:
    record(Ledger(functools.partial(psycopg.connect, api.conninfo)), "PROBE-1")
    reads = {
        "getItem": "/items/PROBE-1",
        "getItemTimeline": "/items/PROBE-1/timeline",
        "listItemRuns": "/items/PROBE-1/runs",
        "getItemFindings": "/items/PROBE-1/findings",
    }
    for operation, path in reads.items():
        reply = api.ws("GET", path, "viewer")
        assert reply.status == 200, (operation, reply.body)
        assert not leaked(reply.body), (operation, reply.body)
    # What is served still reads: the runs in order with their heads, the timeline with every
    # stay, the open question, and the review's findings by place and blocking kind.
    runs = api.ws("GET", reads["listItemRuns"], "viewer").body["items"]
    assert [r["state"] for r in runs] == [state for state, _ in STAYS]
    assert runs[2]["detail"]["head"] == H and "output" not in runs[2]["detail"]
    timeline = api.ws("GET", reads["getItemTimeline"], "viewer").body["items"]
    assert len(timeline) >= len(STAYS)
    item = api.ws("GET", reads["getItem"], "viewer").body
    assert item["state"] == "escalated" and item["detail"]["unresolved"] == [1]
    assert item["detail"]["answers"] == {"codes": "d,-"}
    found = api.ws("GET", reads["getItemFindings"], "viewer").body
    (review,) = [r for r in found["rounds"] if r["kind"] == "review"]
    assert review["findings"] == [{"index": 0, "kind": "security"}, {"index": 1, "kind": None}]
