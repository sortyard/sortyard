"""How the volumes command items keep are made and deleted (sy-command-runs-resume): the kernel's
rule (sortyard.lane.kept) over real items, and the cluster's claims behind it. What a person sees
of them is in tests/test_command_runs_resume.py."""

from __future__ import annotations

import asyncio
import pathlib
from datetime import timedelta
from typing import Any

import pytest

from sortyard.lane.jobs import JobsError, KubeJobs
from sortyard.lane.kept import KEPT_FOR
from sortyard.lane.worker import Keep, kept_claim, label_check
from tests.fake_jobs import FakeCluster
from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, world
from tests.test_command_runs import LAB, admit, answer, experiment, follow, jobs, until
from tests.test_command_runs_resume import CLAIM, keeps, volumes


@requires_postgres
@pytest.mark.parametrize("withdrawn", [False, True])
def test_a_volume_goes_14_days_after_its_items_last_run(
    tmp_path: pathlib.Path, withdrawn: bool
) -> None:
    """An item left at its decision, or withdrawn there: its volume stays 14 days from its last
    run, and never goes while a run is open. One left at its decision still has its last Job, whose
    ended pod names the claim: that goes first, once its log is collected."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}, keep=True) as w:
            follow(w)
            experiment(w)
            service = Service(w)
            try:
                w.held.add("OLD-1")
                assert (await admit(w, "OLD-1", keeps())).status == 201
                await drive(w, service, lambda: bool(volumes(w)), "its volume")
                aged(w, KEPT_FOR * 2)
                await passes(w, service)
                assert len(volumes(w)) == 1  # it runs
                w.held.clear()
                await until(w, service, "OLD-1", "escalated")
                if withdrawn:
                    assert answer(w, "OLD-1", "withdraw").status in (200, 201, 202)
                    await until(w, service, "OLD-1", "withdrawn")
                await passes(w, service)
                aged(w, KEPT_FOR - timedelta(minutes=10))
                await passes(w, service)
                (name,) = volumes(w)
                assert bool(jobs(w)) is not withdrawn
                aged(w, timedelta(minutes=10))
                if not withdrawn:  # its log cannot be read now: its Job is kept, and the volume
                    pod = w.cluster.names("pod")[0]
                    unread = {(pod, step) for step in ("clone", "agent", "push")}
                    w.cluster.unreadable |= unread
                    await passes(w, service)
                    assert (
                        jobs(w)
                        and "deletionTimestamp" not in w.cluster.get(CLAIM, name)["metadata"]
                    )
                    w.cluster.unreadable -= unread
                await drive(w, service, lambda: not volumes(w), "its volume gone")
                assert not jobs(w) and not w.backing()
                if not withdrawn:  # the item goes on, from nothing
                    assert answer(w, "OLD-1", "restart").status in (200, 201, 202)
                    await drive(w, service, lambda: bool(volumes(w)), "a new volume")
            finally:
                await service.kill()

    asyncio.run(scenario())


async def passes(w: World, service: Service) -> None:
    for _ in range(3):
        await service.run_pass()
        await w.turn()


def aged(w: World, by: timedelta) -> None:
    """`by` goes past: every run of an item was that much earlier."""
    with w.connect() as conn, conn.transaction():
        conn.execute("SELECT set_config('sortyard.recording_transition', 'on', true)")
        conn.execute(
            "UPDATE sortyard.item_run SET entered_at = entered_at - %s, left_at = left_at - %s",
            (by, by),
        )


def mounts(claim: str) -> dict[str, Any]:
    return {"name": "keep", "persistentVolumeClaim": {"claimName": claim}}


def test_a_volume_being_deleted_or_another_items_is_never_mounted() -> None:
    """The launch fails, and is tried again, until the old volume is gone."""
    keep = Keep("fast", "1Gi")
    with FakeCluster() as cluster:
        made = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
        claim = kept_claim("here", "ws", "ONE", keep)
        made.keep_volume(claim)
        made.keep_volume(claim)  # the same launch again
        (volume,) = made.kept_volumes()
        # Another item's, or another installation's item of the same id, has another name.
        there = kept_claim("there", "ws", "ONE", keep)["metadata"]["name"]
        other = kept_claim("here", "ws", "TWO", keep)
        assert len({there, other["metadata"]["name"], volume.name}) == 3
        assert other["metadata"]["name"] != volume.name
        other["metadata"]["name"] = volume.name
        with pytest.raises(JobsError, match="not this item's"):
            made.keep_volume(other)
        pod = {"metadata": {}, "spec": {"volumes": [mounts(volume.name)]}}
        cluster.objects[("pod", "ended")] = pod  # it holds the claim though it has ended
        made.delete_volume(volume)
        assert [kept.deleting for kept in made.kept_volumes()] == [True]
        with pytest.raises(JobsError, match="being made or deleted"):
            made.keep_volume(claim)
        cluster._remove("pod", "ended")
        assert made.kept_volumes() == [] and not cluster.backing
        made.keep_volume(claim)
        made.delete_volume(volume)  # the old one's uid: the new one stays
        assert [kept.item for kept in made.kept_volumes()] == ["ONE"]
        assert cluster.violations == []


def test_every_value_a_command_was_given_is_kept_with_its_volume() -> None:
    """Once each, whatever the lane's Secret holds now, and no lane can name the Secret."""
    with FakeCluster() as cluster:
        port = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
        volume = port.keep_volume(kept_claim("here", "ws", "ONE", Keep("fast", "1Gi")))
        wanted = [("one", "K"), ("two", "K")]
        seen = []
        for one, two in (("a", "b"), ("a", "b"), ("c", "b"), ("a", "a")):
            cluster.add_secret("one", {"K": one})
            cluster.add_secret("two", {"K": two})
            kept = port.keep_secrets(volume, wanted)
            given = [cluster.secret_value(kept.name, key) for key in kept.current]
            assert given == [one, two]
            seen.append({cluster.secret_value(kept.name, key) for key in kept.earlier})
        assert seen == [set(), set(), {"a"}, {"b", "c"}]
        assert label_check(port.secret_labels)(kept.name, kept.current[0]) is False
        with pytest.raises(JobsError, match="has no key"):
            port.keep_secrets(volume, [("one", "OTHER")])
        port.delete_volume(volume)
        assert kept.name not in cluster.names("secret")
        assert cluster.violations == []
