"""sy-scope-input (plan item X1, P10): an item states the repositories, and optionally the
paths, it may change: its `scope`, its own repository when none is given. The review and fix
briefs name it, and a review finding anchored outside it is recorded as noticed: it does not
block and never reaches the fixer. Out of scope is judged in Sortyard's code from the anchor the
reviewer reports (SY-DEC-036 rule 8), not by the reviewer."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from sortyard.api.handlers import finding_rounds
from sortyard.kernel import scope as scopes
from sortyard.kernel.admission import Admission, Refused, admit
from sortyard.kernel.store import Items
from sortyard.lane.worker import FIX, REVIEW, Work, WorkerConfig, brief, job_name, scoped
from tests.api_harness import WS
from tests.kernel_db import PROJECTS, SPEC, Connect, admitted, database
from tests.pg import requires_postgres
from tests.test_lane_worker import AGENTS, HEAD, TENANT, call, result, world
from tests.worker_harness import LANE

APP, INFRA = "walwarden/app", "walwarden/infra"
INSIDE = {"key": "off-by-one", "text": "counts to nine", "kind": "other", "file": "src/w.py"}
ELSEWHERE = {
    "key": "chart-value",
    "text": "the chart in the infra repository should set the new value",
    "kind": "security",
    "repository": INFRA,
    "file": "charts/values.yaml",
}


def test_a_review_finding_anchored_in_another_repository_is_noticed_and_not_sent_to_a_fix() -> None:
    """A review of an item scoped to its own repository raises one finding there and one in
    another repository: the reply the workflow gets carries only the first to the fix, the
    other recorded as noticed (a security kind, which would block, blocks nothing outside)."""
    with world() as w:
        launcher = w.launcher()
        stay = call("ITEM-1", "reviewing", 6)
        launcher.launch(stay)
        found = [INSIDE, ELSEWHERE]
        w.cluster.finish(
            job_name(TENANT, "ITEM-1", 6), result("findings", finding="off-by-one", findings=found)
        )
        reply = launcher.observe(stay)
    assert reply == {
        "outcome": "findings",
        "detail": {
            "head": HEAD,
            "finding": "off-by-one",
            "findings": [INSIDE],
            "dropped": 0,
            "noticed": [ELSEWHERE],
        },
    }
    # The fix brief made from that stay's detail names neither the noticed finding nor its file.
    fix = brief(
        FIX,
        Work(LANE, APP, SPEC),
        call("ITEM-1", "fixing", 7, detail=reply["detail"]),
        WorkerConfig(agents=AGENTS),
    )
    assert "chart-value" not in fix["text"] and "noticed" not in fix["finding"]
    assert [f["key"] for f in fix["finding"]["findings"]] == ["off-by-one"]


def test_a_review_whose_findings_are_all_outside_the_scope_approves_and_records_them() -> None:
    """With no finding inside the scope there is no fix round: the review is approved, the
    findings outside it noticed; and the findings API lists them as the round's noticed."""
    reply = scoped(
        {
            "outcome": "findings",
            "detail": {
                "head": HEAD,
                "finding": "chart-value",
                "findings": [ELSEWHERE],
                "dropped": 0,
            },
        },
        Work(LANE, APP, SPEC),
    )
    assert reply == {
        "outcome": "approved",
        "detail": {"head": HEAD, "dropped": 0, "noticed": [ELSEWHERE]},
    }
    rows = [
        {
            "state": "reviewing",
            "cause": "outcome",
            "dispatch": 5,
            "sequence": 5,
            "detail": {"head": HEAD, "recorded": None},
            "left_at": None,
        },
        {
            "state": "merging",
            "cause": "outcome",
            "dispatch": 6,
            "sequence": 6,
            "detail": reply["detail"],
            "left_at": None,
        },
    ]
    [review] = finding_rounds(rows)
    assert review["verdict"] == "approved" and review["findings"] == []
    assert review["noticed"] == [{"index": 0, "kind": "security"}]
    # A verify round's new finding outside it is kept apart, never judged as new.
    verify = scoped(
        {"outcome": "findings", "detail": {"head": HEAD, "fixed": "1", "new": [ELSEWHERE]}},
        Work(LANE, APP, SPEC),
    )
    assert verify is not None
    assert verify["detail"]["new"] == [] and verify["detail"]["outside"] == [ELSEWHERE]


def test_paths_narrow_the_scope_within_its_repositories() -> None:
    scope = {"repositories": [APP], "paths": ["src", "docs/*.md"]}
    assert scopes.inside(scope, APP, INSIDE)
    assert scopes.inside(scope, APP, {"key": "d", "file": "./docs/a.md"})
    assert not scopes.inside(scope, APP, {"key": "t", "file": "tests/test_w.py"})
    assert not scopes.inside(scope, APP, {**INSIDE, "repository": INFRA})
    assert scopes.inside(scope, APP, {"key": "nowhere", "text": "no anchor"})  # worked as before
    wide = {"repositories": [APP, INFRA]}
    assert scopes.inside(wide, APP, ELSEWHERE)
    assert scoped(
        {"outcome": "findings", "detail": {"findings": [ELSEWHERE]}},
        Work(LANE, APP, SPEC, scope=wide),
    ) == {"outcome": "findings", "detail": {"findings": [ELSEWHERE]}}


@pytest.mark.parametrize("mode", [REVIEW, FIX])
def test_the_review_and_fix_briefs_name_the_scope(mode: str) -> None:
    detail: dict[str, Any] = {"finding": "off-by-one", "findings": [INSIDE]} if mode == FIX else {}
    state = "fixing" if mode == FIX else "reviewing"
    own = brief(
        mode, Work(LANE, APP, SPEC), call("I", state, 3, detail=detail), WorkerConfig(agents=AGENTS)
    )
    assert own["scope"] == {"repositories": [APP]}
    assert f"This item may change only repositories {APP}." in own["text"]
    wide = {"repositories": [APP, INFRA], "paths": ["src"]}
    made = brief(
        mode,
        Work(LANE, APP, SPEC, scope=wide),
        call("I", state, 3, detail=detail),
        WorkerConfig(agents=AGENTS),
    )
    assert made["scope"] == wide
    assert f"repositories {APP}, {INFRA}, and in them only the paths src." in made["text"]
    if mode == REVIEW:  # the reviewer reports the anchor; it does not judge the scope
        assert '"repository":"<owner/name>","file":"<path in it>"' in made["text"]


@pytest.fixture
def connect() -> Iterator[Connect]:
    yield from database()


@requires_postgres
def test_admission_records_the_scope_and_refuses_one_outside_the_lanes_repositories(
    connect: Connect,
) -> None:
    lanes = {LANE.name: LANE}
    admitted(connect, lanes, "own", lane=LANE.name)
    wide = {"repositories": [APP, INFRA], "paths": ["src"]}
    admitted(connect, lanes, "wide", lane=LANE.name, scope=wide)
    with connect() as conn:
        stored = dict(
            conn.execute("SELECT item_id, scope FROM sortyard.item_spec ORDER BY 1").fetchall()
        )
    assert stored == {"own": {"repositories": [APP]}, "wide": wide}
    items = Items(connect)  # what the lane's worker reads: the scope of now
    assert items.spec(WS, "own").scope == {"repositories": [APP]}
    assert items.spec(WS, "wide").scope == wide
    asked = Admission(
        tenant=WS,
        item="outside",
        project=PROJECTS[WS],
        title="outside",
        lane=LANE.name,
        repository=APP,
        spec=SPEC,
        scope={"repositories": [APP, "someone/else"]},
    )
    with pytest.raises(Refused) as refused, connect() as conn:
        admit(conn, lanes, asked)
    assert any(
        r.startswith("scope-outside-lane:") and "someone/else" in r for r in refused.value.reasons
    )
    with connect() as conn:
        assert conn.execute("SELECT 1 FROM sortyard.item WHERE id = 'outside'").fetchone() is None
    # Admitting the same item again with another scope is other content.
    with pytest.raises(Refused), connect() as conn:
        admit(
            conn,
            lanes,
            Admission(**{**asked.__dict__, "item": "own", "title": "Item own", "scope": wide}),
        )
