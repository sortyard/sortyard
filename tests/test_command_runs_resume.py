"""Acceptance (sy-command-runs-resume): a command item that keeps its files across restarts.

Through the API and the kernel service, on the runtime harness (tests/runtime_harness.py), as
tests/test_command_runs.py: the program writes down in `.run` what it has done, is stopped, and
after a person's restart goes on from there.

- CASE 1. A file written to .run in the first try is there in the second.
- CASE 2. Two items never share a volume; it is gone after delivery. Nor do two installations'
  items of the same id, in one namespace; and gone is the storage, not its claim alone.
- CASE 3. Without a storage class in the install, keep is refused at admission. So it is with one
  that would not delete a volume, or while the kernel that runs is from before volumes were kept.

And what a program kept of a secret replaced since never reaches the log or the results.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from typing import Any

import pytest

from sortyard.kernel import command_ref
from tests.api_harness import WS
from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, world
from tests.test_command_runs import (
    KEY_VALUE,
    LAB,
    admit,
    answer,
    ended,
    experiment,
    follow,
    jobs,
    on_branch,
    results_branches,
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
    return {
        n: w.cluster.get(CLAIM, n)["metadata"]["annotations"]["sortyard.dev/item-id"] for n in names
    }


def storage(w: World, claim: str) -> pathlib.Path:
    """The folder that is the claim's backing volume, by the uid of the claim there now."""
    return w.backing()[w.cluster.get(CLAIM, claim)["metadata"]["uid"]]


def another_installs(w: World, item: str) -> str:
    """The volume another installation in the namespace keeps for its own item of the same
    workspace and id, all its work done; its claim's name."""
    from sortyard.lane.jobs import KubeJobs
    from sortyard.lane.worker import Keep, kept_claim

    port = KubeJobs(w.cluster.url, w.cluster.namespace, token=lambda: w.cluster.token)
    made = port.keep_volume(kept_claim("elsewhere", WS, item, Keep("fast", "1Gi")))
    (storage(w, made.name) / "done").write_text("1\n2\n3\n4\n")
    return made.name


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
            theirs = another_installs(w, "RUN-1")
            service = Service(w)
            try:
                for item in ("RUN-1", "RUN-2"):
                    assert (await admit(w, item, keeps())).status == 201
                for item in ("RUN-1", "RUN-2"):
                    await until(w, service, item, "escalated")
                    # The second item found nothing of the first one's.
                    assert hours(w, item) == {"before": [], "did": ["1", "2"]}
                assert sorted(volumes(w).values()) == ["RUN-1", "RUN-1", "RUN-2"]
                (one,) = [n for n, i in volumes(w).items() if i == "RUN-1" and n != theirs]
                (two,) = [name for name, item in volumes(w).items() if item == "RUN-2"]
                kept = storage(w, one)
                assert (kept / "done").read_text() == "1\n2\n"
                claim = w.cluster.get(CLAIM, one)
                assert claim["spec"]["storageClassName"] == "fast"
                assert claim["spec"]["resources"] == {"requests": {"storage": "1.5Gi"}}
                assert "ownerReferences" not in claim["metadata"]  # it outlives every Job

                w.held.add("RUN-1")
                assert answer(w, "RUN-1", "restart").status in (200, 201, 202)
                await until(w, service, "RUN-1", "running")
                await drive(w, service, lambda: bool(waiting(w, one)), "its second Job")
                mounted_by_the_command_alone(waiting(w, one), one)
                assert storage(w, one) == kept  # the first run's, not one made again in its name
                w.held.clear()
                await until(w, service, "RUN-1", "delivered")
                assert hours(w, "RUN-1") == {"before": ["1", "2"], "did": ["3", "4"]}

                # Delivered: its volume goes, with what was in it. The other item's stays, and so
                # does the other installation's.
                await drive(w, service, lambda: one not in volumes(w), "its volume gone")
                left = {storage(w, two), storage(w, theirs)}
                assert not kept.exists() and set(w.backing().values()) == left
                assert (storage(w, two) / "done").read_text() == "1\n2\n"
            finally:
                await service.kill()

    asyncio.run(scenario())


def waiting(w: World, claim: str) -> list[dict[str, Any]]:
    """The Jobs that name this volume and have not ended."""
    return [
        job
        for job in jobs(w)
        if claim in json.dumps(job["spec"]) and not job["status"].get("conditions")
    ]


def mounted_by_the_command_alone(found: list[dict[str, Any]], claim: str) -> None:
    (job,) = found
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
@pytest.mark.parametrize("storage_class", ["retained", "by-hand", "nowhere"])
def test_keep_is_refused_where_a_volume_would_outlive_its_claim(
    tmp_path: pathlib.Path, storage_class: str
) -> None:
    async def scenario() -> None:
        lanes = {"lab": LAB}
        async with world(
            tmp_path, adopted=None, more_lanes=lanes, keep=True, storage_class=storage_class
        ) as w:
            follow(w)
            experiment(w)
            service = Service(w)
            try:
                got = await admit(w, "NO-1", keeps())
                assert got.status == 422 and f"class {storage_class}" in json.dumps(got.body)
                assert "no-keep" in json.dumps(got.body) and w.states() == {}
                spec = keeps(keep=False, argv=["true"])  # which asks for no storage
                assert (await admit(w, "PLAIN-1", spec)).status == 201
            finally:
                await service.kill()

    asyncio.run(scenario())


@requires_postgres
def test_keep_waits_for_a_kernel_that_can(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The API is rolled out first: the kernel from before kept volumes answers with the commit
    alone, and would run the command with no volume."""
    register = command_ref.register

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}, keep=True) as w:
            follow(w)
            experiment(w)
            with monkeypatch.context() as before:
                before.setattr(
                    command_ref,
                    "register",
                    lambda registry, resolve, keeps: register(registry, resolve),
                )
                service = Service(w)
                try:
                    got = await admit(w, "RUN-1", keeps())
                    assert got.status == 503 and "does not keep" in json.dumps(got.body), got.body
                    assert w.states() == {}
                finally:
                    await service.kill()
            service = Service(w)
            try:
                assert (await admit(w, "RUN-1", keeps())).status == 201
                await until(w, service, "RUN-1", "escalated")
                assert list(volumes(w).values()) == ["RUN-1"]
            finally:
                await service.kill()

    asyncio.run(scenario())


#: Its first run writes its key to `.run` and is stopped; the next has another key, prints the one
#: kept and copies it to the results, beside its own and what its environment shows.
KEEPS_A_KEY = """
if [ ! -f .run/key ]; then printf %s "$WAREHOUSE_KEY" > .run/key; kill -9 $$; fi
mkdir out; cp .run/key out/earlier; printf %s "$WAREHOUSE_KEY" > out/current
env > .run/env; grep -c SORTYARD_CHECK .run/env > out/given
echo "resumed with $(cat .run/key) then $WAREHOUSE_KEY"
"""


@requires_postgres
def test_a_replaced_secret_a_program_kept_reaches_neither_log_nor_results(
    tmp_path: pathlib.Path,
) -> None:
    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}, keep=True) as w:
            follow(w)
            experiment(w)
            service = Service(w)
            printed: list[str] = []
            write = w.cluster.write

            def heard(job: str, container: str, text: str) -> None:
                printed.append(text)
                write(job, container, text)

            w.cluster.write = heard  # type: ignore[method-assign]
            try:
                spec = keeps(argv=["sh", "-c", KEEPS_A_KEY], secrets=["WAREHOUSE_KEY"])
                assert (await admit(w, "KEY-1", spec)).status == 201
                await until(w, service, "KEY-1", "escalated")
                (volume,) = volumes(w)
                assert (storage(w, volume) / "key").read_text() == KEY_VALUE
                # Taken away, nothing is run, and a person is told; put back with another value.
                w.cluster.add_secret("warehouse-key", {})
                assert answer(w, "KEY-1", "restart").status in (200, 201, 202)
                await drive(w, service, lambda: "not_run" in ended(w, "KEY-1"), "told")
                assert "has no key WAREHOUSE_KEY" in ended(w, "KEY-1")["not_run"]
                w.cluster.add_secret("warehouse-key", {"WAREHOUSE_KEY": "another-key-77b1"})
                assert answer(w, "KEY-1", "restart").status in (200, 201, 202)
                await until(w, service, "KEY-1", "delivered")
                detail = ended(w, "KEY-1")
                assert sorted(detail["left_out"]) == [
                    "out/current (it holds a credential)",
                    "out/earlier (it holds a credential)",
                ]
                # The command itself is given its own key alone.
                assert on_branch(w, detail["results_branch"]) == {"out/given": "0"}
                said = "".join(printed)
                assert "resumed with *** then ***" in said
                assert KEY_VALUE not in said and "another-key" not in said
                # What was kept to check with goes with the volume.
                await drive(w, service, lambda: not volumes(w), "its volume gone")
                assert not [n for n in w.cluster.names("secret") if n.startswith("sy-keep-")]
            finally:
                await service.kill()

    asyncio.run(scenario())


#: The entry point of a worker image from before commands kept files: it knows `command` alone.
OLDER_WORKER = """
import sys
from sortyard.services import worker
worker.COMMANDS = ("command",)
worker.STEPS = ("clone", "agent", "command", "push", "probe", "witness")
sys.exit(worker.main())
"""


@requires_postgres
def test_a_worker_image_from_before_kept_files_runs_no_command_that_keeps_them(
    tmp_path: pathlib.Path,
) -> None:
    """The lane pins its worker image apart from the kernel. An older one would hand the program
    the values of earlier runs' secrets, and check the results for the current ones alone."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, more_lanes={"lab": LAB}, keep=True) as w:
            follow(w)
            experiment(w)
            service = Service(w)
            ours = w.worker
            try:
                spec = keeps(argv=["sh", "-c", KEEPS_A_KEY], secrets=["WAREHOUSE_KEY"])
                assert (await admit(w, "KEY-1", spec)).status == 201
                await until(w, service, "KEY-1", "escalated")
                (volume,) = volumes(w)
                w.cluster.add_secret("warehouse-key", {"WAREHOUSE_KEY": "another-key-77b1"})
                branches, ran = results_branches(w.bare), len(w.ran)

                w.worker = ("-c", OLDER_WORKER)
                assert answer(w, "KEY-1", "restart").status in (200, 201, 202)
                await drive(w, service, lambda: len(w.ran) > ran, "its second Job")
                await until(w, service, "KEY-1", "escalated")
                said = json.dumps(ended(w, "KEY-1"))
                assert "worker image is older than this kernel" in said, said
                # The program was not started, and nothing was pushed.
                assert [p.name for p in storage(w, volume).iterdir()] == ["key"]
                assert results_branches(w.bare) == branches
                # A command that keeps nothing runs on that image as before.
                assert (await admit(w, "PLAIN-1", keeps(keep=False, argv=["true"]))).status == 201
                await until(w, service, "PLAIN-1", "delivered")

                w.worker = ours  # the lane's image is brought up to date
                assert answer(w, "KEY-1", "restart").status in (200, 201, 202)
                await until(w, service, "KEY-1", "delivered")
                kept = on_branch(w, ended(w, "KEY-1")["results_branch"])
                assert kept == {"out/given": "0"}
            finally:
                await service.kill()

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
