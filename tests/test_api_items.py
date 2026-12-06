"""Acceptance (SY-REVIEW-VERDICT-RECORDED): the review's verdict is kept on the item.

The reviewing stay's outcome detail holds the verdict the launcher read from the worker
(`sortyard.lane.worker.review_verdict`); the transition that closes the stay carries it as
`left_detail`, the stay's run keeps it, and its Event carries it, so getItemTimeline returns it
on the reviewing stay.
"""

from __future__ import annotations

import functools
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest

from sortyard.kernel.ledger import Ledger
from sortyard.kernel.states import shipped
from sortyard.lane.worker import WORKER_OUTPUT
from tests.api_harness import WS, Api, running_api
from tests.pg import requires_postgres

HEAD = "ab" * 20


@pytest.fixture
def api() -> Iterator[Api]:
    yield from running_api()


def enter(
    ledger: Ledger,
    item: str,
    sequence: int,
    state: str,
    after: str | None,
    entered: datetime,
    **more: Any,
) -> None:
    """Record that `item` entered `state` from `after`, as its workflow would."""
    declared, before = shipped().state(state), shipped().state(after) if after else None
    ledger.record(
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
            "entered_at": entered.isoformat(),
            "from_state": after,
            "from_kind": before.kind if before else None,
            "cause": "start" if after is None else "outcome",
            **more,
        }
    )


@requires_postgres
def test_get_item_timeline_returns_the_review_verdict_and_its_evidence_on_the_reviewing_stay(
    api: Api,
) -> None:
    """The approve's checked and evidence, and a findings verdict's findings, are on the Event
    that closes each reviewing stay, and on that stay's run; other Events carry none."""
    ledger = Ledger(functools.partial(psycopg.connect, api.conninfo))
    ledger.create_item(tenant=WS, item="R", project="proj-a", title="Reviewed")
    findings = [
        {"key": "edge", "text": "an edge case is not handled"},
        {"key": "leak", "kind": "security", "text": "it logs the value of TOKEN"},
    ]
    found = {"verdict": "findings", "findings": findings, "source": WORKER_OUTPUT}
    # What the API returns of it: each finding's key, kind and text, as the chain view shows
    # them, with credential-shaped text masked.
    findings.append({"key": "token", "text": "password=hunter2secret", "note": "extra"})
    # A finding's text is the reviewer's prose, kept even where it reads like a CI finding.
    findings.append({"key": "ci", "text": "checks failed: lint is never run on the new module"})
    found_shown = {
        **found,
        "findings": [*findings[:2], {"key": "token", "text": "password=***"}, findings[3]],
    }
    approve = {
        "verdict": "approve",
        "checked": ["no injection in the new query"],
        "evidence": ["pytest tests/test_query.py: 12 passed", "api_key=abc123secret"],
        "source": WORKER_OUTPUT,
    }
    start = datetime.now(UTC) - timedelta(hours=2)
    at = [start + timedelta(minutes=n) for n in range(6)]
    enter(ledger, "R", 1, "admitted", None, at[0])
    assert api.ws("GET", "/items/R", "viewer").body["review_verdict"] is None
    enter(ledger, "R", 2, "reviewing", "admitted", at[1], detail={"head": HEAD})
    left = {"verdict": found}
    enter(ledger, "R", 3, "fixing", "reviewing", at[2], outcome="findings", left_detail=left)
    named = {"head": HEAD, "provider": "claude", "model": "opus"}  # as the runtime records it
    enter(ledger, "R", 4, "reviewing", "fixing", at[3], detail=named)
    # getItem has no verdict until a review closed with one; then the last one's.
    assert api.ws("GET", "/items/R", "viewer").body["review_verdict"] == found_shown
    # The verdict names the reviewer the Job that answered ran (the launcher names it from the
    # Job's own record), not what the stay's run recorded when it opened.
    reviewed = {**approve, "reviewer": {"provider": "codex", "model": "gpt"}}
    closed = {"verdict": reviewed}
    enter(ledger, "R", 5, "merging", "reviewing", at[4], outcome="approved", left_detail=closed)

    # Credential-shaped text in what the reviewer wrote is masked where the API returns it.
    masked = ["pytest tests/test_query.py: 12 passed", "api_key=***"]
    reviewed_shown = {**reviewed, "evidence": masked}
    timeline = api.ws("GET", "/items/R/timeline", "viewer")
    assert timeline.status == 200, timeline.body
    said = [
        (e["transition"]["from"], e["transition"]["to"], e["facts"].get("verdict"))
        for e in timeline.body["items"]
    ]
    assert said == [
        (None, "admitted", None),
        ("admitted", "reviewing", None),
        ("reviewing", "fixing", found_shown),
        ("fixing", "reviewing", None),
        ("reviewing", "merging", reviewed_shown),
    ]
    # The reviewing stays' runs keep it in their outcome detail too.
    with psycopg.connect(api.conninfo) as conn:
        runs: dict[int, Any] = dict(
            conn.execute(
                "SELECT sequence, detail FROM sortyard.item_run"
                " WHERE workspace_id = %s AND item_id = %s",
                (WS, "R"),
            ).fetchall()
        )
    assert runs[2]["verdict"] == found and runs[4]["verdict"] == reviewed
    assert "verdict" not in (runs[5] or {})
    # listItemRuns withholds it: a stay's detail never shows what a reviewer wrote of its review.
    shown_runs = api.ws("GET", "/items/R/runs", "viewer").body["items"]
    assert [run["detail"].get("verdict") for run in shown_runs] == [None] * 5
    item = api.ws("GET", "/items/R", "viewer")
    assert item.status == 200, item.body
    assert item.body["review_verdict"] == reviewed_shown and "verdict" not in item.body["detail"]
    # The closing transition recorded again once the item has moved on (its workflow retrying
    # a step that committed) names the same reviewer: the one its verdict carries.
    other = {"head": HEAD, "provider": "claude", "model": "sonnet"}
    enter(ledger, "R", 6, "reviewing", "merging", at[5], detail=other)
    enter(ledger, "R", 5, "merging", "reviewing", at[4], outcome="approved", left_detail=closed)
    again = api.ws("GET", "/items/R/timeline", "viewer").body["items"]
    assert [e["facts"].get("verdict") for e in again][4] == reviewed_shown
    # A later review that closed with findings but whose verdict was not kept (its worker
    # redacts nothing) leaves getItem with no verdict: the earlier one is not the latest.
    enter(ledger, "R", 7, "fixing", "reviewing", at[5], outcome="findings")
    assert api.ws("GET", "/items/R", "viewer").body["review_verdict"] is None


def test_a_stored_tables_blocking_kind_is_shown_on_a_finding() -> None:
    """A finding of a kind the item's pinned level 9 table blocks on shows that kind, as
    SY-DEC-024's do; an ordinary one, or any other kind the worker wrote (word-shaped or not),
    shows none, and no key or text is shown."""
    from types import SimpleNamespace

    from sortyard.api import handlers

    class Conn:
        def execute(self, query: str, params: Any = None) -> Any:
            if "to_regclass" in query:
                return SimpleNamespace(fetchone=lambda: (True,))
            record = {"states": {"reviewing": {"rules": {"review": ["perf", 7]}}, "x": {}}}
            return SimpleNamespace(fetchone=lambda: (record,))

    req: Any = SimpleNamespace(conn=Conn(), workspace_id=WS)
    kinds = handlers._table_kinds(req, "R")
    assert kinds == {"perf", "security", "data-loss"}
    detail = {
        "findings": [
            {"key": "k", "text": "t", "kind": "perf"},
            {"key": "k", "text": "t", "kind": "security"},
            {"key": "k", "text": "t", "kind": "other"},
            {"key": "k", "text": "t", "kind": "token=abc def"},
            {"key": "k", "text": "t", "kind": "hunter2"},
        ]
    }
    shown = handlers._shown(detail, kinds)
    assert shown["findings"] == [{"kind": "perf"}, {"kind": "security"}, {}, {}, {}]
    # without the table, only SY-DEC-024's kinds are shown
    assert handlers._shown(detail)["findings"] == [{}, {"kind": "security"}, {}, {}, {}]
