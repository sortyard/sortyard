"""sy-scope-input (plan item X1, P10): an item states the repositories, and optionally the
paths, it may change: its `scope`, its own repository when none is given. The review and fix
briefs name it, and a review finding anchored outside it is recorded as noticed: it does not
block and never reaches the fixer. Out of scope is judged in Sortyard's code from the anchor the
reviewer reports (SY-DEC-036 rule 8), not by the reviewer."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest

from sortyard.api.handlers import (
    Kernel,
    _evidence,
    _shown,
    amended_inputs,
    finding_rounds,
)
from sortyard.api.store import ApiError
from sortyard.kernel import scope as scopes
from sortyard.kernel.admission import Admission, Refused, admit
from sortyard.kernel.store import Items
from sortyard.lane.worker import FIX, REVIEW, Work, WorkerConfig, brief, job_name, scoped
from sortyard.services.worker import ANCHOR_LIMIT, BLOCKING, RESULT_BUDGET, Whole, _packed, _verdict
from tests.api_harness import WS, Api, FakeStarts, running_api
from tests.kernel_db import PROJECTS, SPEC, Connect, admitted, database
from tests.pg import requires_postgres
from tests.test_lane_worker import AGENTS, HEAD, TENANT, call, result, world
from tests.worker_harness import LANE

APP, INFRA = "walwarden/app", "walwarden/infra"
INSIDE = {"key": "off-by-one", "text": "counts to nine", "kind": "other", "file": "src/w.py"}
ELSEWHERE = {
    "key": "chart-value",
    "text": "the chart in the infra repository should set the new value",
    "kind": "other",
    "repository": INFRA,
    "file": "charts/values.yaml",
}


def test_a_review_finding_anchored_in_another_repository_is_noticed_and_not_sent_to_a_fix() -> None:
    """A review of an item scoped to its own repository raises one finding there and one in
    another repository: the reply the workflow gets carries only the first to the fix, the
    other recorded as noticed."""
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
            # Each reported finding has its own held ID (sy-held-findings-by-id, rule a).
            "findings": [{**INSIDE, "id": "H6.0"}],
            "noticed": [{**ELSEWHERE, "id": "H6.1"}],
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
    assert review["noticed"] == [{"index": 0, "kind": None}]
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


# --- the review round's findings (fix round 2) ---------------------------------------------------

LONG = "src/" + "/".join(["deeply-nested-directory"] * 7) + "/module.py"  # 174+ characters


def test_a_long_in_scope_anchor_is_never_cut_into_one_outside_and_a_blocker_still_blocks() -> None:
    """An anchor longer than the result keeps is left out, never cut: the finding is then
    judged inside, so a security finding on an allowed long path still blocks; a repository
    anchor not shaped owner/name is not placed either, and is worked."""
    assert len(LONG) > ANCHOR_LIMIT
    scope = {"repositories": [APP], "paths": [LONG]}
    answer = json.dumps(
        {
            "verdict": "findings",
            "findings": [
                {"key": "leak", "text": "a secret is logged", "kind": "security", "file": LONG}
            ],
        }
    )
    verdict = _verdict(answer, HEAD, None, BLOCKING, scope, APP)
    assert verdict["outcome"] == "findings" and "file" not in verdict["findings"][0]
    reply = scoped({"outcome": "findings", "detail": verdict}, Work(LANE, APP, SPEC, scope=scope))
    assert reply is not None and reply["outcome"] == "findings"
    assert reply["detail"]["findings"][0]["key"] == "leak" and "noticed" not in reply["detail"]
    for garbled in ("not a repository", "a/b/c", "/etc/passwd"):
        assert scopes.inside(scope, APP, {"key": "k", "repository": garbled})
    assert scopes.inside(scope, APP, {"key": "k", "file": "../../" + LONG})


def test_findings_outside_the_scope_never_crowd_out_one_inside() -> None:
    """The worker packs the findings inside the scope first: many long ordinary ones outside take
    no room from one inside; security ones anywhere are inside (audit S3) and block."""
    scope = {"repositories": [APP]}
    many = [
        {**ELSEWHERE, "key": f"far-{n}", "text": "x" * 590, "kind": kind}
        for n in range(12)
        for kind in ("other", "security")
    ]
    answer = json.dumps({"verdict": "findings", "findings": [*many, INSIDE]})
    verdict = _verdict(answer, HEAD, None, BLOCKING, scope, APP)
    keys = [f["key"] for f in verdict["findings"]]
    # Every ordinary finding outside is packed after the ones inside (security anywhere is
    # inside, audit S3), so none of them is kept while one inside is left out: the one inside
    # is kept, and every ordinary one outside comes after every finding inside.
    assert "off-by-one" in keys
    outside = [
        n
        for n, f in enumerate(verdict["findings"])
        if f["key"].startswith("far-") and f.get("kind") != "security"
    ]
    inside = [n for n, f in enumerate(verdict["findings"]) if n not in outside]
    assert not outside or max(inside) < min(outside)
    reply = scoped({"outcome": "findings", "detail": verdict}, Work(LANE, APP, SPEC))
    assert reply is not None and reply["outcome"] == "findings"
    # The security findings anchored elsewhere are never outside (audit S3): they are handed
    # to the fix with the one inside, and the ordinary ones outside are not.
    assert {f.get("kind") for f in reply["detail"]["findings"] if f["key"] != "off-by-one"} <= {
        "security"
    }
    alone = json.dumps({"verdict": "findings", "findings": many})
    only = _verdict(alone, HEAD, None, BLOCKING, scope, APP)
    still = scoped({"outcome": "findings", "detail": only}, Work(LANE, APP, SPEC))
    assert still is not None and still["outcome"] == "findings"  # never approved over them


def test_a_verify_result_with_anchors_fits_the_termination_message() -> None:
    """A verify result whose new findings carry the longest anchors keeps every one, none
    counted in its place; too long for the termination message, it is sent as unreadable,
    whole in the kept log (sy-held-findings-by-id, R9)."""
    path = "p" * (ANCHOR_LIMIT - 2)
    new = [
        {"key": f"k{n}-" + "k" * 70, "text": "é" * 600, "kind": "security", "file": path}
        for n in range(30)
    ]
    far = [{**f, "key": f"far{n}", "repository": INFRA} for n, f in enumerate(new)]
    answer = json.dumps(
        {"verdict": "verify", "fixed": {}, "new": [*far, *new], "evidence": ["ran it"]}
    )
    made = _verdict(answer, "f" * 64, ["r"] * 1000, BLOCKING, {"repositories": [APP]}, APP)
    assert len(made["new"]) == 60 and made["outcome"] == "findings"
    assert all(f.get("file") == path for f in made["new"])
    final, text = _packed(made)
    assert len(text.encode()) <= RESULT_BUDGET
    assert json.loads(text)["outcome"] == "result-unreadable"
    assert isinstance(final, Whole) and final.whole["new"] == made["new"]
    # Security findings anchored elsewhere are inside (audit S3): kept, never dropped as outside.


def test_noticed_findings_are_served_by_kind_alone() -> None:
    """Findings outside the scope are served as their blocking kinds, never their text or
    anchors: in a stay's detail (listItemRuns) and in the item's current detail (getItem)."""
    grave = {**ELSEWHERE, "kind": "data-loss"}  # as an older record may hold it
    detail = {"head": HEAD, "noticed": [grave], "new": [], "outside": [grave, INSIDE]}
    for served in (_shown(_evidence(detail)), _evidence(detail)):
        assert served["noticed"] == [{"kind": "data-loss"}]
        assert served["outside"] == [{"kind": "data-loss"}, {}]
        assert "chart" not in json.dumps(served)


def test_an_amended_scope_is_checked_as_admission_checks_it() -> None:
    with pytest.raises(ApiError):
        amended_inputs({"scope": {"repositories": 1}})
    with pytest.raises(ApiError):
        amended_inputs({"scope": {"repositories": [APP], "paths": "src"}})
    assert amended_inputs({"scope": None}) == {"scope": None}
    assert scopes.of({"repositories": 1}, APP) == {"repositories": [APP]}  # never rendered as is


@pytest.fixture
def api() -> Iterator[Api]:
    yield from running_api(kernel=Kernel({LANE.name: LANE}, FakeStarts()))


@requires_postgres
def test_admit_item_takes_a_scope_and_amendments_keep_it_within_the_lane(api: Api) -> None:
    """admitItem takes `scope` and admission refuses one outside the lane; an amendment's
    scope is refused when malformed or naming a repository outside the lane."""
    body = {"project_id": "proj-a", "lane": LANE.name, "repository": APP, "spec": SPEC}
    wide = {"repositories": [APP, INFRA], "paths": ["src"]}
    made = api.ws("POST", "/items", "operator", {**body, "id": "sc-1", "title": "a", "scope": wide})
    assert made.status == 201, made.body
    assert api.ws("GET", "/items/sc-1", "viewer").body["scope"] == wide
    far = {"repositories": ["someone/else"]}
    refused = api.ws(
        "POST", "/items", "operator", {**body, "id": "sc-2", "title": "b", "scope": far}
    )
    assert refused.status == 422 and "scope-outside-lane" in json.dumps(refused.body)
    for bad in ({"repositories": 1}, far):
        reply = api.ws("POST", "/items/sc-1/inputs", "operator", {"reason": "r", "scope": bad})
        assert reply.status == 422, reply.body
    narrowed = api.ws(
        "POST", "/items/sc-1/inputs", "operator", {"reason": "r", "scope": {"repositories": [APP]}}
    )
    assert narrowed.status == 200, narrowed.body


LEAK_ELSEWHERE = {**ELSEWHERE, "key": "leak-elsewhere", "kind": "security"}
LOSS_ELSEWHERE = {**ELSEWHERE, "key": "loss-elsewhere", "kind": "data-loss"}


def test_a_security_or_data_loss_finding_is_never_outside_the_scope() -> None:
    """Audit of 2026-12-07 (S3): a security or data-loss finding blocks wherever it is anchored.
    In a full review it stays among the findings the fix is handed (so the item is never
    approved over it), and in a verify round it stays a new finding the workflow judges."""
    reply = scoped(
        {
            "outcome": "findings",
            "detail": {
                "head": HEAD,
                "finding": "leak-elsewhere",
                "findings": [LEAK_ELSEWHERE, ELSEWHERE, LOSS_ELSEWHERE],
                "dropped": 0,
            },
        },
        Work(LANE, APP, SPEC),
    )
    assert reply is not None and reply["outcome"] == "findings"
    assert reply["detail"]["findings"] == [LEAK_ELSEWHERE, LOSS_ELSEWHERE]
    assert reply["detail"]["noticed"] == [ELSEWHERE]
    verify = scoped(
        {"outcome": "findings", "detail": {"head": HEAD, "fixed": "1", "new": [LEAK_ELSEWHERE]}},
        Work(LANE, APP, SPEC),
    )
    assert verify is not None
    assert verify["detail"]["new"] == [LEAK_ELSEWHERE] and "outside" not in verify["detail"]


SCOPE: dict[str, Any] = {"repositories": [APP]}


def test_a_grave_finding_outside_the_scope_is_kept_whatever_the_table_lists() -> None:
    """Audit of 2026-12-07 (S3), on a table whose `blocking` lists security alone: the worker
    packs a data-loss finding with its kind, so the scope split keeps it for the fix."""
    from sortyard.services.worker import _finding

    loss = {"key": "loss", "text": "drops rows", "kind": "data-loss", "repository": "x/infra"}
    packed = _finding(loss, 200, ("security",))
    assert packed["kind"] == "data-loss"
    assert scopes.inside(SCOPE, APP, packed)


def test_a_finding_whose_kind_is_not_text_is_placed_by_its_anchor() -> None:
    """A malformed kind (a list, an object) is no grave kind and never raises: the finding is
    judged by its anchor like any other."""
    for kind in (["security"], {"security": 1}, 7):
        finding = {**ELSEWHERE, "kind": kind}
        assert scopes.inside(SCOPE, APP, finding) is False
        assert scopes.inside(SCOPE, APP, {"key": "k", "text": "t", "kind": kind}) is True
