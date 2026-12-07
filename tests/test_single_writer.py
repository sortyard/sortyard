"""One writer per stay (SY-DEC-040 P11, plan item X2): the right to push to an item's branch
belongs to the current stay of a state that writes.

A worker pod left over from an earlier stay is refused when it pushes (its per-job secret says
its stay closed once a later dispatch of the item was launched), so the review in progress
completes; and the records (item_run) name which actor could have moved the branch under each
discarded review (`sortyard.report.branch_movers`).
"""

from __future__ import annotations

import json
import pathlib
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from sortyard.kernel.ledger import Ledger
from sortyard.lane.jobs import CLOSED, OPEN, STAY_KEY, TOKEN_KEY, JobsError
from sortyard.lane.worker import job_name
from sortyard.report.branch_movers import (
    EARLIER_STAY,
    OUTSIDE,
    attribute,
    discarded_reviews,
    summary,
)
from tests.api_harness import WS
from tests.pg import requires_postgres
from tests.test_lane_worker import TENANT, call, world
from tests.test_ledger_projection import connect as _ledger_connect
from tests.test_ledger_projection import transition
from tests.test_worker_entry import BRANCH, brief, push_branch
from tests.worker_harness import (
    agent_command,
    make_remote,
    remote_head,
    run_worker,
    start_step,
    worker_env,
)


def test_a_later_dispatch_closes_the_stay_of_a_running_earlier_job_before_deleting_it() -> None:
    """The per-job secret says `open` while the stay is current; launching the item's next
    dispatch marks a still-running earlier Job's secret `closed` and empties its token before
    the Job and the secret are deleted."""
    with world() as w:
        launcher = w.launcher()
        launcher.launch(call("ITEM-1", "fixing", 3))
        fix = job_name(TENANT, "ITEM-1", 3)
        assert w.cluster.secret_value(fix, STAY_KEY) == OPEN
        launcher.launch(call("ITEM-1", "reviewing", 4, limit_seconds=1800.0))
        review = job_name(TENANT, "ITEM-1", 4)
        assert w.cluster.secret_value(review, STAY_KEY) == OPEN
        assert fix not in w.job_secrets()
        writes = [
            (e.method, e.request)
            for e in w.cluster.exchanges
            if e.path.endswith(f"/secrets/{fix}") and e.method in ("PATCH", "DELETE")
        ]
        assert writes[0][0] == "PATCH"
        assert writes[0][1]["stringData"] == {STAY_KEY: CLOSED, TOKEN_KEY: ""}
        assert writes[-1][0] == "DELETE"
        # A Job that already ended has nothing left to push: it is deleted, not patched.
        w.cluster.finish(review, json.dumps({"outcome": "approved", "head": "0" * 40}))
        launcher.launch(call("ITEM-1", "fixing", 5))
        assert not [
            e
            for e in w.cluster.exchanges
            if e.path.endswith(f"/secrets/{review}") and e.method == "PATCH"
        ]


def test_closing_an_earlier_stay_leaves_a_secret_of_its_name_the_job_does_not_own() -> None:
    """A Secret under the earlier Job's name that the Job does not own (an operator's, or one
    beside a probe, which makes none) is neither patched nor deleted when the stay closes."""
    with world() as w:
        launcher = w.launcher()
        launcher.launch(call("ITEM-1", "fixing", 3))
        fix = job_name(TENANT, "ITEM-1", 3)
        with w.cluster._lock:
            w.cluster.objects.pop(("secret", fix))
        w.cluster.add_secret(fix, {TOKEN_KEY: "operator-managed"})
        launcher.launch(call("ITEM-1", "reviewing", 4, limit_seconds=1800.0))
        assert w.cluster.secret_value(fix, TOKEN_KEY) == "operator-managed"
        assert STAY_KEY not in w.cluster.get("secret", fix)["data"]
        assert not [
            e
            for e in w.cluster.exchanges
            if e.path.endswith(f"/secrets/{fix}") and e.method in ("PATCH", "DELETE")
        ]
        assert not w.cluster.violations


def test_the_review_is_launched_only_once_no_pod_of_the_earlier_stay_is_left() -> None:
    """The secret volume of a running pod changes only at the kubelet's next sync, so a pod of
    the earlier stay could still read `stay = open` and a live token. While any pod of an
    earlier dispatch of the item is listed (a deleted Job's pod runs through its grace period),
    the review's Job is not made and the launch fails, to be retried; once the pod is gone the
    retried launch makes it, and no pod of the earlier stay can push under the review."""
    with world() as w:
        launcher = w.launcher()
        launcher.launch(call("ITEM-1", "fixing", 3))
        fix = job_name(TENANT, "ITEM-1", 3)
        w.cluster.linger.add(fix)
        review = job_name(TENANT, "ITEM-1", 4)
        with pytest.raises(JobsError, match="earlier stay of the item still runs"):
            launcher.launch(call("ITEM-1", "reviewing", 4, limit_seconds=1800.0))
        assert fix not in w.cluster.names("job") and review not in w.cluster.names("job")
        assert fix not in w.job_secrets()  # closed, then deleted, all the same
        w.cluster.release(fix)
        assert launcher.launch(call("ITEM-1", "reviewing", 4, limit_seconds=1800.0)) is None
        assert review in w.cluster.names("job")
        assert not w.cluster.violations


def test_a_close_that_a_token_refresh_keeps_conflicting_with_fails_the_launch() -> None:
    """A conflict on the close (a concurrent token refresh wrote the secret) is read again and
    retried; one that does not settle fails the launch, and the earlier stay's secret, its Job
    and the review are left as they were (nothing is deleted or launched after a close that
    did not happen)."""
    with world() as w:
        launcher = w.launcher()
        launcher.launch(call("ITEM-1", "fixing", 3))
        fix, review = job_name(TENANT, "ITEM-1", 3), job_name(TENANT, "ITEM-1", 4)
        w.cluster.refuse[("PATCH", "secret")] = 409
        with pytest.raises(JobsError, match="kept changing"):
            launcher.launch(call("ITEM-1", "reviewing", 4, limit_seconds=1800.0))
        assert w.cluster.secret_value(fix, STAY_KEY) == OPEN
        assert fix in w.cluster.names("job") and review not in w.cluster.names("job")
        patches = [
            e
            for e in w.cluster.exchanges
            if e.path.endswith(f"/secrets/{fix}") and e.method == "PATCH"
        ]
        assert len(patches) > 1  # retried
        del w.cluster.refuse[("PATCH", "secret")]
        assert launcher.launch(call("ITEM-1", "reviewing", 4, limit_seconds=1800.0)) is None
        assert fix not in w.job_secrets() and review in w.cluster.names("job")


def _late_fix(root: pathlib.Path, made: dict[str, Any], stay: str) -> tuple[int, dict[str, Any]]:
    """A fix Job's three steps, with its secret's `stay` file as the kubelet would show it by
    the time `push` runs."""
    trusted, untrusted = worker_env(root, made)
    for step, env in (("clone", trusted), ("agent", untrusted)):
        done = start_step(step, env, root / f"{step}.json")
        done.communicate(timeout=120)
    (root / "stay").write_text(stay)  # beside the token file, as the secret volume holds it
    push = start_step("push", trusted, root / "result.json")
    push.communicate(timeout=120)
    return push.returncode, json.loads((root / "result.json").read_text())


def test_a_late_push_from_a_closed_stay_is_refused_and_the_review_in_progress_completes(
    tmp_path: pathlib.Path,
) -> None:
    """A fix pod of dispatch 3 outlives its stay; the item is reviewed at the green head in
    dispatch 4. The fix's push finds its stay closed and pushes nothing, so the branch stays
    where the review began and the review gives its verdict instead of `moved`. The same fix
    with its stay still current (or a secret from before the key) pushes as before."""
    bare = make_remote(tmp_path)
    green = push_branch(tmp_path, bare, "feature.txt")
    fix = brief(bare, "fix", agent_command(tmp_path, "commit:late.txt", "fix"))
    status, result = _late_fix(tmp_path / "fix-job", fix, CLOSED)
    assert status == 1 and result["outcome"] == "failed"
    assert "has closed" in result["reason"] and "nothing is pushed" in result["reason"]
    assert remote_head(bare, BRANCH) == green
    review = brief(bare, "review", agent_command(tmp_path, "review"), dispatch=4, head=green)
    status, text = run_worker(tmp_path / "review-job", review)
    verdict = json.loads(text)
    assert status == 0 and verdict["outcome"] in ("approved", "findings")
    assert verdict["head"] == green and remote_head(bare, BRANCH) == green
    # The current stay pushes.
    status, result = _late_fix(tmp_path / "current-job", fix, OPEN)
    assert (status, result["outcome"]) == (0, "fixed")
    assert remote_head(bare, BRANCH) == result["head"] != green


T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def _run(item: str, sequence: int, state: str, owner: str | None, **over: Any) -> dict[str, Any]:
    made = {
        "workspace_id": "acme",
        "item_id": item,
        "sequence": sequence,
        "state": state,
        "owner": owner,
        "from_state": None,
        "cause": "outcome",
        "outcome": None,
        "dispatch": sequence,
        "entered_at": T0 + timedelta(minutes=10 * sequence),
        "left_at": T0 + timedelta(minutes=10 * sequence + 9),
        "deadline": None,
    }
    return {**made, **over}


def test_the_records_name_the_actor_that_moved_the_branch_under_each_discarded_review() -> None:
    """A review discarded as `moved` is charged to an earlier writing stay whose Job (its
    deadline the stay's limit) was alive when the review opened; with none, to an actor
    outside the kernel. A review that gave its verdict is not a discarded one."""
    minute = timedelta(minutes=1)
    runs = [
        # ITEM-1: a fix whose Job outlives its stay (deadline past the review's opening).
        _run("ITEM-1", 1, "fixing", "executor", deadline=T0 + 60 * minute),
        _run("ITEM-1", 2, "checking", "ci-adapter", from_state="fixing"),
        _run("ITEM-1", 3, "reviewing", "reviewer"),
        _run("ITEM-1", 4, "checking", "ci-adapter", from_state="reviewing", outcome="moved"),
        # ITEM-2: the build's Job was past its deadline: nothing of the kernel could push.
        _run("ITEM-2", 1, "building", "executor", deadline=T0 + 11 * minute),
        _run("ITEM-2", 2, "reviewing", "reviewer", from_state="building"),
        _run("ITEM-2", 3, "checking", "ci-adapter", from_state="reviewing", outcome="moved"),
        _run("ITEM-2", 4, "reviewing", "reviewer", from_state="checking"),
        _run("ITEM-2", 5, "merging", "merge-adapter", from_state="reviewing"),
    ]
    found = attribute(list(reversed(runs)))
    assert [(r["item_id"], r["review"]["sequence"], r["actor"]) for r in found] == [
        ("ITEM-1", 3, EARLIER_STAY),
        ("ITEM-2", 2, OUTSIDE),
    ]
    assert found[0]["stays"] == [{"sequence": 1, "state": "fixing", "dispatch": 1}]
    assert summary(found) == {
        "discarded": 2,
        "by_actor": {EARLIER_STAY: 1, OUTSIDE: 1},
        "by_item": {"ITEM-1": 1, "ITEM-2": 1},
    }


ledger_db = pytest.fixture(_ledger_connect.__wrapped__, name="ledger_db")  # type: ignore[attr-defined]


@requires_postgres
def test_the_report_reads_a_moved_review_as_the_shipped_workflow_records_it(
    ledger_db: Any,
) -> None:
    """The workflow records the review's end as `cause = outcome` with the outcome `moved` a
    fact of the transition's ledger Event; the report reads it from there, through the ledger's
    own write path, and charges the review to the fix whose Job was still alive."""
    connect = ledger_db
    books = Ledger(connect)
    books.create_item(tenant=WS, item="ITEM-1", project="proj-a", title="First")
    alive = (T0 + timedelta(hours=2)).isoformat()
    moves = [
        transition(1, "fixing", dispatch=1, deadline=alive, entered_at=T0.isoformat()),
        transition(2, "checking", from_state="fixing", cause="outcome", outcome="fixed"),
        transition(3, "reviewing", from_state="checking", cause="outcome", outcome="green"),
        transition(4, "checking", from_state="reviewing", cause="outcome", outcome="moved"),
    ]
    for minutes, move in enumerate(moves):
        books.record({**move, "entered_at": (T0 + timedelta(minutes=minutes)).isoformat()})
    with connect() as conn:
        conninfo = conn.info.dsn
    found = discarded_reviews(conninfo, WS)
    assert [(r["item_id"], r["review"]["sequence"], r["actor"]) for r in found] == [
        ("ITEM-1", 3, EARLIER_STAY)
    ]
    assert found[0]["stays"] == [{"sequence": 1, "state": "fixing", "dispatch": 1}]
