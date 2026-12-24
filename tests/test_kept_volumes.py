"""How the volumes command items keep are made and deleted (sy-command-runs-resume): the kernel's
rule (sortyard.lane.kept) over real items, and the cluster's claims behind it. What a person sees
of them is in tests/test_command_runs_resume.py."""

from __future__ import annotations

import asyncio
import json
import pathlib
from datetime import timedelta
from typing import Any

import pytest

from sortyard.lane.jobs import (
    COLLECT_FINALIZER,
    DISPATCH_LABEL,
    ITEM_LABEL,
    JOB_LABEL,
    KEPT_INSTALL,
    JobsError,
    KubeJobs,
)
from sortyard.lane.kept import KEPT_FOR
from sortyard.lane.worker import Keep, kept_claim, label_check
from tests.api_harness import WS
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


@requires_postgres
@pytest.mark.parametrize("marked", [True, False])
def test_another_installations_jobs_of_the_same_ids_are_left_alone(
    tmp_path: pathlib.Path, marked: bool
) -> None:
    """Another installation in the namespace has an item of the same workspace and id. When this
    one's volume is due, its own Job is let go, and the other's keeps its token, results and Job:
    also one with no mark of whose it is (`marked` false), as an earlier release makes them."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}, keep=True) as w:
            follow(w)
            experiment(w)
            service = Service(w)
            try:
                assert (await admit(w, "OLD-1", keeps())).status == 201
                await until(w, service, "OLD-1", "escalated")
                (own,) = jobs(w)
                theirs = {
                    another_installs_job(w, own, 90, marked, keep=False): "running",
                    another_installs_job(w, own, 91, marked, keep=True): "ended",
                }
                for name, how in theirs.items():
                    if how == "ended":
                        w.cluster.finish(name, "{}")
                before = {n: w.cluster.get("job", n) for n in theirs}
                pods = w.cluster.names("pod")
                with w.connect() as conn:
                    acts = conn.execute("SELECT count(*) FROM sortyard.event").fetchone()

                aged(w, KEPT_FOR * 2)
                await drive(w, service, lambda: len(volumes(w)) == 1, "its volume gone")
                await passes(w, service)
                (left,) = volumes(w)
                assert w.cluster.get(CLAIM, left)["metadata"]["annotations"][KEPT_INSTALL] == THERE
                assert {j["metadata"]["name"] for j in jobs(w)} == set(theirs)
                assert {n: w.cluster.get("job", n) for n in theirs} == before
                assert len(w.cluster.names("pod")) == len(pods) - 1  # this one's alone
                for name in theirs:
                    assert w.cluster.secret_value(name, "token") == f"token-of-{name}"
                with w.connect() as conn:  # nothing of theirs recorded as the item's
                    assert conn.execute("SELECT count(*) FROM sortyard.event").fetchone() == acts
                if marked:  # nor at a later run's launch, its looks, and the item's end
                    assert answer(w, "OLD-1", "restart").status in (200, 201, 202)
                    await drive(w, service, lambda: len(volumes(w)) == 2, "its next run")
                    await until(w, service, "OLD-1", "escalated")
                    assert answer(w, "OLD-1", "withdraw").status in (200, 201, 202)
                    await until(w, service, "OLD-1", "withdrawn")
                    await passes(w, service)
                    assert {n: w.cluster.get("job", n) for n in theirs} == before
                    for name in theirs:
                        assert w.cluster.secret_value(name, "token") == f"token-of-{name}"
            finally:
                await service.kill()

    asyncio.run(scenario())


THERE = "another-installation"


def another_installs_job(
    w: World, own: dict[str, Any], dispatch: int, marked: bool, *, keep: bool
) -> str:
    """The Job another installation has for its item of the ids of this one's Job `own`: with
    `keep`, one that mounts the volume kept there. The kubelet has not run it. Its name."""
    port = KubeJobs(w.cluster.url, w.cluster.namespace, token=lambda: w.cluster.token)
    if marked:
        port = port.of(lambda: THERE)
    labels = {**own["metadata"]["labels"], DISPATCH_LABEL: str(dispatch)}
    name = f"{own['metadata']['name'].rpartition('-')[0]}-{dispatch}"
    labels[JOB_LABEL] = name
    text = json.dumps(own["spec"]["template"]["spec"]).replace(own["metadata"]["name"], name)
    pod = json.loads(text)
    pod["volumes"] = [v for v in pod["volumes"] if v["name"] != "keep"]
    for container in pod["containers"]:
        mounted = container["volumeMounts"]
        container["volumeMounts"] = [m for m in mounted if m["name"] != "keep"]
    if keep:
        claim = port.keep_volume(kept_claim(THERE, WS, "OLD-1", Keep("fast", "1Gi")))
        pod["volumes"].append(mounts(claim.name))
    template = {
        "metadata": {"labels": labels, "finalizers": [COLLECT_FINALIZER]},
        "spec": pod,
    }
    job = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": name, "labels": labels},
        "spec": {"backoffLimit": 0, "template": template},
    }
    brief = json.dumps({"item": "THEIRS", "mode": "command"})
    w.held.add("THEIRS")
    port.launch(job, brief=brief, token=lambda: f"token-of-{name}", stamp="1")
    return name


def test_a_job_under_the_name_of_another_installations_is_refused_and_never_read() -> None:
    """Two installations' items of the same ids give their Jobs the same names."""
    with FakeCluster() as cluster:
        port = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
        here, there = port.of(lambda: "here"), port.of(lambda: "there")
        labels = {ITEM_LABEL: "one", DISPATCH_LABEL: "1"}
        pod = {"restartPolicy": "Never", "containers": [{"name": "push", "image": "x"}]}

        def job(*claims: str) -> dict[str, Any]:
            spec = {**pod, "volumes": [mounts(claim) for claim in claims]}
            made = {"apiVersion": "batch/v1", "kind": "Job"}
            template = {"metadata": {"labels": labels}, "spec": spec}
            meta = {"name": "sy-one-1", "labels": labels}
            return {**made, "metadata": meta, "spec": {"template": template}}

        def launch(by: KubeJobs, *claims: str) -> bool:
            return by.launch(job(*claims), brief="{}", token=lambda: "live", stamp="1")

        assert launch(there) and not launch(there)  # called again, it is the same launch
        with pytest.raises(JobsError, match="is another's"):
            launch(here)
        assert here.get("sy-one-1") is None and here.results("sy-one-1") is None
        assert here.earlier("one", 9) == [] and here.secret_minted("sy-one-1") is None
        here.revoke_secret("sy-one-1", lambda token: pytest.fail("their token was revoked"))
        here.delete_secret("sy-one-1")
        assert there.earlier("one", 9) == ["sy-one-1"] and there.secret_tokens("sy-one-1")
        with pytest.raises(JobsError, match="is another's"):  # nor one that mounts another volume
            launch(there, "sy-keep-one")
        assert cluster.violations == []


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
