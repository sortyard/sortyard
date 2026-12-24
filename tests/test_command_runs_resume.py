"""Acceptance (sy-command-runs-resume): a command item that keeps its files across restarts.

Through the API and the kernel service, on the runtime harness (tests/runtime_harness.py), as
tests/test_command_runs.py: the program writes down in `.run` what it has done, is stopped, and
after a person's restart goes on from there.

- CASE 1. A file written to .run in the first try is there in the second.
- CASE 2. Two items never share a volume; it is gone after delivery.
- CASE 3. Without a storage class in the install, keep is refused at admission.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import pathlib
import time
from typing import Any

import pytest

from sortyard.lane.jobs import KEPT_ITEM, JobsError, KubeJobs
from sortyard.lane.kept import KEPT_FOR, KeptVolumes
from sortyard.lane.worker import Keep, kept_claim
from tests.fake_jobs import FakeCluster
from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, world
from tests.test_command_runs import (
    LAB,
    admit,
    answer,
    ended,
    experiment,
    follow,
    jobs,
    on_branch,
    until,
)

CLAIM = "persistentvolumeclaim"
#: Four hours of work, one a line in .run/done: the first try is stopped after two of them, and
#: the next does only what is not written down yet. The results say which this try did.
RESUMES = """
import json, os, pathlib, sys

done = pathlib.Path(".run/done")
before = done.read_text().split() if done.exists() else []
out = pathlib.Path("out")
out.mkdir()
did = []
for hour in ("1", "2", "3", "4"):
    if hour in before:
        continue
    did.append(hour)
    (out / "hours.json").write_text(json.dumps({"before": before, "did": did}))
    with done.open("a") as file:
        file.write(hour + "\\n")
    if hour == "2" and sys.argv[1] == "stopped":
        os.kill(os.getpid(), 9)
"""


def keeps(how: str = "stopped", **more: Any) -> dict[str, Any]:
    argv = ["python3", "-c", RESUMES, how]
    asked = {"argv": argv, "ref": "experiment", "limit": 360, "keep": True, **more}
    return {"workflow": "command", "outcome": "every hour is done once", "command": asked}


def volumes(w: World) -> dict[str, str]:
    """The volumes in the cluster: whose each is, by name."""
    names = w.cluster.names(CLAIM)
    return {n: w.cluster.get(CLAIM, n)["metadata"]["annotations"][KEPT_ITEM] for n in names}


def hours(w: World, item: str) -> dict[str, list[str]]:
    said: dict[str, list[str]] = json.loads(
        on_branch(w, ended(w, item)["results_branch"])["out/hours.json"]
    )
    return said


@requires_postgres
def test_a_restarted_command_goes_on_from_what_it_wrote_to_its_own_volume(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 1 and CASE 2."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}, keep=True) as w:
            follow(w)
            experiment(w)
            service = Service(w)
            try:
                for item in ("RUN-1", "RUN-2"):
                    assert (await admit(w, item, keeps())).status == 201
                for item in ("RUN-1", "RUN-2"):
                    await until(w, service, item, "escalated")
                    # The second item found nothing of the first one's.
                    assert hours(w, item) == {"before": [], "did": ["1", "2"]}
                assert sorted(volumes(w).values()) == ["RUN-1", "RUN-2"]
                (one,) = [name for name, item in volumes(w).items() if item == "RUN-1"]
                claim = w.cluster.get(CLAIM, one)
                assert claim["spec"]["storageClassName"] == "fast"
                assert claim["spec"]["resources"] == {"requests": {"storage": "2Gi"}}
                assert "ownerReferences" not in claim["metadata"]  # it outlives every Job

                w.held.add("RUN-1")
                assert answer(w, "RUN-1", "restart").status in (200, 201, 202)
                await until(w, service, "RUN-1", "running")
                await drive(w, service, lambda: bool(jobs(w)), "its second Job")
                mounted_by_the_command_alone(jobs(w), one)
                w.held.clear()
                await until(w, service, "RUN-1", "delivered")
                assert hours(w, "RUN-1") == {"before": ["1", "2"], "did": ["3", "4"]}

                # Delivered: its volume goes, and the other item's stays.
                gone = lambda: "RUN-1" not in volumes(w).values()  # noqa: E731
                await drive(w, service, gone, "its volume gone")
                assert list(volumes(w).values()) == ["RUN-2"]
            finally:
                await service.kill()

    asyncio.run(scenario())


def mounted_by_the_command_alone(found: list[dict[str, Any]], claim: str) -> None:
    (job,) = [
        j
        for j in found
        if j["metadata"]["labels"]["sortyard.dev/dispatch"]
        == max((k["metadata"]["labels"]["sortyard.dev/dispatch"] for k in found), key=int)
    ]
    pod = job["spec"]["template"]["spec"]
    (volume,) = [v for v in pod["volumes"] if "persistentVolumeClaim" in v]
    assert volume["persistentVolumeClaim"] == {"claimName": claim}
    at = {
        c["name"]: m["mountPath"]
        for c in [*pod["initContainers"], *pod["containers"]]
        for m in c["volumeMounts"]
        if m["name"] == volume["name"]
    }
    assert at == {"agent": "/work/clone/.run"}  # Sortyard's own steps read nothing in it
    assert pod["securityContext"]["fsGroup"] == 10001  # the command's user can write there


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


@requires_postgres
def test_keep_is_refused_where_the_install_names_no_storage_class(tmp_path: pathlib.Path) -> None:
    """CASE 3; and `keep: false` asks for nothing."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}) as w:
            follow(w)
            experiment(w)
            got = w.admit("NO-1", lane="lab", spec=keeps())
            assert got.status == 422 and "no-keep" in json.dumps(got.body), got.body
            assert w.states() == {}
            service = Service(w)
            try:
                spec = keeps(keep=False, argv=["true"])
                assert (await admit(w, "PLAIN-1", spec)).status == 201
                await until(w, service, "PLAIN-1", "delivered")
            finally:
                await service.kill()
            assert volumes(w) == {}

    asyncio.run(scenario())


@requires_postgres
def test_a_keep_that_could_not_work_is_refused(tmp_path: pathlib.Path) -> None:
    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}, keep=True) as w:
            follow(w)
            wrong: tuple[dict[str, Any], ...] = (
                {"keep": "yes"},
                {"results": ".run"},
                {"results": ".run/out/"},
            )
            for n, more in enumerate(wrong):
                got = w.admit(f"BAD-{n}", lane="lab", spec=keeps(**more))
                assert got.status == 422 and "bad-command" in json.dumps(got.body), got.body

    asyncio.run(scenario())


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
