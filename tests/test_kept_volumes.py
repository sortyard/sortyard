"""How the volumes command items keep are made and deleted (sy-command-runs-resume): the kernel's
rule (sortyard.lane.kept) over real items, and the cluster's claims behind it. What a person sees
of them is in tests/test_command_runs_resume.py."""

from __future__ import annotations

import asyncio
import contextlib
import pathlib
import time

import pytest

from sortyard.lane.jobs import JobsError, KubeJobs
from sortyard.lane.kept import KEPT_FOR, KeptVolumes
from sortyard.lane.worker import Keep, kept_claim
from tests.fake_jobs import FakeCluster
from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, world
from tests.test_command_runs import LAB, admit, answer, experiment, follow, until
from tests.test_command_runs_resume import CLAIM, keeps, volumes


@requires_postgres
@pytest.mark.parametrize("withdrawn", [False, True])
def test_a_volume_goes_14_days_after_its_items_last_run(
    tmp_path: pathlib.Path, withdrawn: bool
) -> None:
    """An item left at its decision, or withdrawn there: its volume stays 14 days from its last
    run, and never goes while a run is open."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}, keep=True) as w:
            follow(w)
            experiment(w)
            service = Service(w)
            try:
                w.held.add("OLD-1")
                assert (await admit(w, "OLD-1", keeps())).status == 201
                await drive(w, service, lambda: bool(volumes(w)), "its volume")
                assert sweep(w, KEPT_FOR.total_seconds() * 2) == []  # it runs
                w.held.clear()
                await until(w, service, "OLD-1", "escalated")
                if withdrawn:
                    assert answer(w, "OLD-1", "withdraw").status in (200, 201, 202)
                    await until(w, service, "OLD-1", "withdrawn")
            finally:
                await service.kill()
            (name,) = volumes(w)
            assert sweep(w, KEPT_FOR.total_seconds() - 600) == [] and list(volumes(w)) == [name]
            # Another install's volume in the same namespace is not this one's to delete.
            port(w).keep_volume(kept_claim("elsewhere", "OLD-1", Keep("fast", "1Gi")))
            assert sweep(w, KEPT_FOR.total_seconds()) == [name]
            assert name not in volumes(w) and len(volumes(w)) == 1

    asyncio.run(scenario())


def port(w: World) -> KubeJobs:
    return KubeJobs(w.cluster.url, w.cluster.namespace, token=lambda: w.cluster.token)


def sweep(w: World, later: float) -> list[str]:
    """One pass of the kernel's own rule, `later` seconds from now."""
    return KeptVolumes(
        port(w),
        w.connect,
        lambda tenant, item: contextlib.nullcontext(),
        lambda tenant, item: None,
        clock=lambda: time.time() + later,
    ).run_pass()


def test_a_volume_being_deleted_or_another_items_is_never_mounted() -> None:
    """The launch fails, and is tried again, until the old volume is gone."""
    keep = Keep("fast", "1Gi")
    with FakeCluster() as cluster:
        made = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
        claim = kept_claim("ws", "ONE", keep)
        made.keep_volume(claim)
        made.keep_volume(claim)  # the same launch again
        (volume,) = made.kept_volumes()
        other = kept_claim("ws", "TWO", keep)
        assert other["metadata"]["name"] != volume.name
        other["metadata"]["name"] = volume.name
        with pytest.raises(JobsError, match="not this item's"):
            made.keep_volume(other)
        held = cluster.objects[(CLAIM, volume.name)]["metadata"]
        held["finalizers"] = ["kubernetes.io/pvc-protection"]  # a pod still uses it
        made.delete_volume(volume)
        assert made.kept_volumes() == []
        with pytest.raises(JobsError, match="being deleted"):
            made.keep_volume(claim)
        cluster.objects.pop((CLAIM, volume.name))
        made.keep_volume(claim)
        made.delete_volume(volume)  # the old one's uid: the new one stays
        assert [kept.item for kept in made.kept_volumes()] == ["ONE"]
        assert cluster.violations == []
