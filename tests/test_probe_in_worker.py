"""Needs found inside a worker (plan item G2, I116): `tool`, `credential` and `data`.

Preflight's probe runs in a pod of the lane's worker image with the lane's secrets (the lane's
Job path), so that "the image has no ssh client" is found before any build is dispatched, not
by the agent an hour in (oddity #18, rove-demo-frames-refresh).

The cluster is the strict fake (`tests/fake_jobs.py`). Its "kubelet" here runs the pod's one
container as the image would: `sortyard-worker probe` in a process whose PATH is the image's
programs and whose environment is the pod's, each secret reference resolved from the fake's
Secrets as the kubelet resolves it (an optional one that is not there is left out).
"""

from __future__ import annotations

import base64
import json
import os
import pathlib
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import pytest

import sortyard
from sortyard.kernel import capabilities
from sortyard.kernel.capabilities import (
    IN_WORKER,
    KINDS,
    REPOSITORY,
    RUNNER_POOL,
    CapabilityError,
    Need,
)
from sortyard.kernel.preflight import Preflight, Probe, ProbeRecord, ProbeResult, TaskNeeds
from sortyard.lane.jobs import JOB_LABEL, KubeJobs
from sortyard.lane.worker import (
    PROBE_WAIT,
    WorkerConfig,
    WorkerProbe,
    item_label,
    probe_job_name,
    probes,
)
from tests.fake_jobs import FakeCluster, collect_delete, collect_delete_earlier
from tests.gap_registry import InMemoryGapRegistry

TENANT, ITEM = "noncelogic", "rove-demo-frames-refresh"
DIGEST = "sha256:" + "ab" * 32
LANE = capabilities.load(
    f"""
version = 1
lane = "rove"
resolver = "platform"
runner-pool = "rove-runners"
ci = "checks"
[images]
worker = "registry.example/rove/worker@{DIGEST}"
[[repositories]]
name = "noncelogic/rove"
[[secrets]]
name = "DEPLOY_TOKEN"
"""
)
DEPLOY_VALUE = "deploy-value-7f3a9c"  # a lane secret the worker can read
KEY_VALUE = "-----BEGIN OPENSSH PRIVATE KEY----- jump-9d1e44"  # held where the worker cannot


def with_set(defaults: list[str], secrets: list[str] = ()) -> Any:  # type: ignore[assignment]
    """The lane under a dependency set naming `defaults`, and reading `secrets`."""
    lines = ["version = 1", f"defaults = {json.dumps(defaults)}"]
    lines += ["[[repositories]]", 'name = "noncelogic/rove"']
    for name in ["DEPLOY_TOKEN", *secrets]:
        lines += ["[[secrets]]", f'name = "{name}"']
    return capabilities.with_set(LANE, capabilities.set_record("\n".join(lines) + "\n"))


@dataclass
class World:
    cluster: FakeCluster
    image: pathlib.Path  # the programs on the worker image's PATH
    scratch: pathlib.Path
    ran: list[str] = field(default_factory=list)  # the Jobs whose pods ran
    sunk: list[ProbeRecord] = field(default_factory=list)

    def tools(self, *names: str) -> None:
        for name in names:
            program = self.image / name
            program.write_text("#!/bin/sh\nexit 0\n")
            program.chmod(0o755)

    def kubelet(self, _seconds: float) -> None:
        """Run every probe pod not yet run, as the image would, and end its Job."""
        for job in self.cluster.names("job"):
            if job in self.ran:
                continue
            self.ran.append(job)
            pod = next(
                p
                for p in (self.cluster.get("pod", n) for n in self.cluster.names("pod"))
                if p["metadata"]["labels"].get(JOB_LABEL) == job
            )
            (container,) = pod["spec"]["containers"]
            env = {"PATH": str(self.image)}
            for variable in container["env"]:
                ref = (variable.get("valueFrom") or {}).get("secretKeyRef")
                if ref is None:
                    env[variable["name"]] = variable["value"]
                    continue
                data = self.cluster.objects.get(("secret", ref["name"]), {}).get("data", {})
                if ref["key"] in data:
                    env[variable["name"]] = base64.b64decode(data[ref["key"]]).decode()
                else:
                    assert ref.get("optional"), f"the pod could not start: {ref}"
            brief = self.cluster.get("configmap", job)["data"]["brief.json"]
            (self.scratch / "brief.json").write_text(brief)
            env["SORTYARD_BRIEF"] = str(self.scratch / "brief.json")
            env["SORTYARD_RESULT"] = str(self.scratch / "result")
            assert container["command"][-1] == "probe"
            # This checkout's sortyard, however it is installed.
            env["PYTHONPATH"] = str(pathlib.Path(sortyard.__file__).parents[1])
            run = [sys.executable, "-m", "sortyard.services.worker", "probe"]
            status = subprocess.run(run, env=env, capture_output=True, check=False).returncode
            message = (self.scratch / "result").read_text()
            self.cluster.finish(job, message, exit_code=status, container=container["name"])

    def preflight(
        self, lane: Any, needs: tuple[str, ...] = (), choose: Any = None
    ) -> tuple[Preflight, Any]:
        jobs = KubeJobs(self.cluster.url, self.cluster.namespace, token=lambda: self.cluster.token)
        config = WorkerConfig(agents={"build": ["agent"], "fix": ["agent"], "review": ["agent"]})
        in_worker = WorkerProbe(jobs, config, choose=choose, sleep=self.kubelet, interval=0)

        def passes(need: Need, lane: Any) -> ProbeResult:
            return ProbeResult(True, "ok")

        made: dict[str, Probe] = {
            **probes(jobs, config),
            REPOSITORY: passes,
            RUNNER_POOL: passes,
            **dict.fromkeys(IN_WORKER, in_worker),
        }
        assert set(made) == set(KINDS)
        gaps = InMemoryGapRegistry()
        preflight = Preflight(
            lookup=lambda tenant, item: TaskNeeds(lane, needs),
            probes=made,
            gaps=gaps,
            sink=self.sunk.append,
        )
        return preflight, gaps


@contextmanager
def world(tmp_path: pathlib.Path) -> Iterator[World]:
    with FakeCluster() as cluster:
        cluster.add_secret("deploy-token", {"DEPLOY_TOKEN": DEPLOY_VALUE})
        image = tmp_path / "image-bin"
        image.mkdir()
        made = World(cluster, image, tmp_path)
        made.tools("git", "sh")
        yield made
        assert cluster.violations == []
        assert cluster.secret_data_reads == 0


def check(preflight: Preflight, dispatch: int = 1) -> dict[str, Any]:
    return dict(preflight.check({"tenant": TENANT, "item": ITEM, "dispatch": dispatch}))


def probed(reply: dict[str, Any]) -> dict[str, tuple[bool, str]]:
    return {p["need"]: (p["passed"], p["output"]) for p in reply["detail"]["probes"]}


def test_a_set_naming_tool_ssh_on_an_image_with_no_ssh_is_a_gap_before_any_build(
    tmp_path: pathlib.Path,
) -> None:
    with world(tmp_path) as w:
        preflight, gaps = w.preflight(with_set(["tool:ssh", "tool:git"]))
        reply = check(preflight)
        assert reply["outcome"] == "gap"
        found = probed(reply)
        assert found["tool:ssh"] == (False, "no ssh on the PATH")
        assert found["tool:git"][0] is True
        assert reply["detail"]["needs"] == ["tool:ssh"]
        (gap,) = gaps.for_item(TENANT, ITEM)
        assert (gap.lane, gap.need, gap.output) == ("rove", "tool:ssh", "no ssh on the PATH")
        # One Job ran, the probe's, in the lane's worker image; no build was dispatched. The
        # probe Job stays once read (a retried attempt reads it again); the item's next launch
        # deletes it with its earlier dispatches.
        probe_job = probe_job_name(TENANT, ITEM, 1)
        assert w.ran == [probe_job]
        created = [
            e.request["metadata"]["name"]
            for e in w.cluster.exchanges
            if e.method == "POST" and e.path.endswith("/jobs")
        ]
        assert created == [probe_job]
        posted = next(
            e.request
            for e in w.cluster.exchanges
            if e.method == "POST" and e.path.endswith("/jobs")
        )
        (container,) = posted["spec"]["template"]["spec"]["containers"]
        assert container["image"] == LANE.worker_image.reference
        assert w.cluster.names("job") == [probe_job]
        jobs = KubeJobs(w.cluster.url, w.cluster.namespace, token=lambda: w.cluster.token)
        collect_delete_earlier(jobs, item_label(TENANT, ITEM), 2)
        assert w.cluster.names("job") == []

        # The image gains ssh: the next dispatch's probe passes and the item is ready.
        w.tools("ssh")
        assert check(preflight, dispatch=2)["outcome"] == "ready"


def test_a_credential_the_worker_cannot_read_is_a_gap_and_its_value_appears_nowhere(
    tmp_path: pathlib.Path,
) -> None:
    with world(tmp_path) as w:
        # The key is in the cluster, but not under the key the lane's mapping reads: the
        # worker's environment never gets it.
        w.cluster.add_secret("jump-box-key", {"id_ed25519": KEY_VALUE})
        lane = with_set(["credential:JUMP_BOX_KEY", "credential:DEPLOY_TOKEN"], ["JUMP_BOX_KEY"])
        preflight, gaps = w.preflight(lane)
        reply = check(preflight)
        assert reply["outcome"] == "gap"
        found = probed(reply)
        assert found["credential:DEPLOY_TOKEN"] == (True, "DEPLOY_TOKEN is set in the worker")
        assert found["credential:JUMP_BOX_KEY"][0] is False
        assert "JUMP_BOX_KEY is not set in the worker" in found["credential:JUMP_BOX_KEY"][1]
        (gap,) = gaps.for_item(TENANT, ITEM)
        assert gap.need == "credential:JUMP_BOX_KEY"
        # Neither value is anywhere: not in the reply, the gap, the recorded results, nor any
        # request to or answer from the cluster.
        everywhere = json.dumps(
            [reply, [vars(g) for g in gaps.for_item(TENANT, ITEM)], [vars(r) for r in w.sunk]]
        ) + json.dumps([[e.request, e.response] for e in w.cluster.exchanges])
        for value in (KEY_VALUE, DEPLOY_VALUE, "jump-9d1e44", "deploy-value"):
            assert value not in everywhere
        b64 = base64.b64encode(KEY_VALUE.encode()).decode()
        assert b64 not in everywhere


def test_replaying_rove_demo_frames_refresh_names_ssh_the_jump_box_key_and_docker(
    tmp_path: pathlib.Path,
) -> None:
    """The item's needs: ssh to the jump box, its key, and docker to build the frames."""
    with world(tmp_path) as w:
        lane = with_set(["tool:ssh", "credential:JUMP_BOX_KEY", "tool:docker"], ["JUMP_BOX_KEY"])
        preflight, gaps = w.preflight(lane)
        reply = check(preflight)
        assert reply["outcome"] == "gap"
        wanted = ["tool:ssh", "credential:JUMP_BOX_KEY", "tool:docker"]
        assert reply["detail"]["needs"] == wanted
        assert [g.need for g in gaps.for_item(TENANT, ITEM)] == wanted
        assert w.ran == [probe_job_name(TENANT, ITEM, 1)]  # one probe Job for all three


def test_task_needs_are_probed_in_the_same_job_and_data_is_a_path(tmp_path: pathlib.Path) -> None:
    there = tmp_path / "frames"
    there.mkdir()
    with world(tmp_path) as w:
        preflight, _ = w.preflight(LANE, (f"data:{there}", "data:/no/such/frames"))
        reply = check(preflight)
        found = probed(reply)
        assert found[f"data:{there}"] == (True, f"{there} can be read in the worker")
        assert found["data:/no/such/frames"] == (
            False,
            "/no/such/frames does not exist in the worker",
        )
        assert len(w.ran) == 1


def test_a_probe_job_that_never_reports_fails_its_needs_not_the_preflight(
    tmp_path: pathlib.Path,
) -> None:
    with world(tmp_path) as w:
        jobs = KubeJobs(w.cluster.url, w.cluster.namespace, token=lambda: w.cluster.token)
        config = WorkerConfig(agents={"build": ["a"], "fix": ["a"], "review": ["a"]})
        ticks = iter(range(10_000))
        probe = WorkerProbe(
            jobs, config, wait=3, interval=1, sleep=lambda s: None, clock=lambda: next(ticks)
        )
        need = Need.parse("tool:ssh")
        found = probe.many([need], LANE, (TENANT, ITEM, 4))[need]
        assert not found.passed and "did not finish" in found.output
        # It ends unread: the pod ran without sortyard-worker, say.
        name = probe_job_name(TENANT, ITEM, 5)
        w.cluster.add_secret("unused", {})
        probe = WorkerProbe(jobs, config, sleep=lambda s: w.cluster.finish(name, "oops", 127))
        found = probe.many([need], LANE, (TENANT, ITEM, 5))[need]
        assert not found.passed and "without reporting" in found.output


@pytest.mark.parametrize(
    ("text", "ok"),
    [
        ("tool:ssh", True),
        ("credential:JUMP_BOX_KEY", True),
        ("data:/srv/frames", True),
        ("data:frames/today", False),  # relative: read from the clone by the agent
        ("data:/srv/../etc", False),
        ("credential:jump-box", False),
        ("tool:", False),
    ],
)
def test_in_worker_needs_parse_and_naming_declares_them(text: str, ok: bool) -> None:
    if not ok:
        with pytest.raises(CapabilityError):
            Need.parse(text)
        return
    assert LANE.check(text).text == text
    lane = with_set([text])
    assert Need.parse(text) in lane.defaults
    # The set's text reads back as itself with the new kinds in it.
    again = capabilities.set_record(capabilities.set_text(lane))
    assert capabilities.with_set(LANE, again) == lane


def test_the_probe_step_never_writes_a_credential_value(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sortyard.services import worker

    monkeypatch.setenv("JUMP_BOX_KEY", KEY_VALUE)
    monkeypatch.setenv("PATH", str(tmp_path))
    found = worker.probe({"mode": "probe", "needs": ["credential:JUMP_BOX_KEY", "tool:ssh"]})
    assert found["needs"]["credential:JUMP_BOX_KEY"]["passed"] is True
    assert KEY_VALUE not in json.dumps(found)
    assert os.environ["PATH"] == str(tmp_path)


def test_a_tool_found_on_a_path_from_a_secret_says_not_where(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sortyard.services import worker

    secret_dir = tmp_path / "secret-dir-5be1"
    secret_dir.mkdir()
    (secret_dir / "ssh").write_text("#!/bin/sh\n")
    (secret_dir / "ssh").chmod(0o755)
    monkeypatch.setenv("PATH", str(secret_dir))  # as a lane secret named PATH would set it
    found = worker.probe({"mode": "probe", "needs": ["tool:ssh"]})
    assert found["needs"]["tool:ssh"] == {"passed": True, "output": "ssh is on the PATH"}
    assert "secret-dir-5be1" not in json.dumps(found)


def test_the_probe_result_fits_a_termination_message_whole() -> None:
    from sortyard.services import worker

    needs = [f"data:/{'d' * 180}/{n}" for n in range(60)]
    found = worker.probe({"mode": "probe", "needs": needs})
    text = json.dumps(found, separators=(",", ":"))
    assert len(text.encode()) <= worker.RESULT_BUDGET < 4096
    assert json.loads(text)["needs"]  # what fits is reported; the rest is left out, a gap
    assert set(found["needs"]) < set(needs)
    for entry in found["needs"].values():
        assert entry["passed"] is False


def test_a_relative_data_path_is_refused_not_read_from_the_probe_s_directory() -> None:
    from sortyard.services import worker

    with pytest.raises(CapabilityError, match="absolute path"):
        Need.parse("data:frames/today")
    found = worker.probe({"mode": "probe", "needs": ["data:frames"]})
    assert found["needs"]["data:frames"] == {
        "passed": False,
        "output": "frames is not an absolute path",
    }


def test_a_probe_leaves_a_secret_of_its_job_s_name_it_does_not_own(tmp_path: pathlib.Path) -> None:
    with world(tmp_path) as w:
        name = probe_job_name(TENANT, ITEM, 1)
        w.cluster.add_secret(name, {"unrelated": "kept-3c1f"})
        preflight, _ = w.preflight(with_set(["tool:git"]))
        assert check(preflight)["outcome"] == "ready"
        jobs = KubeJobs(w.cluster.url, w.cluster.namespace, token=lambda: w.cluster.token)
        collect_delete_earlier(jobs, item_label(TENANT, ITEM), 2)
        collect_delete(jobs, name)
        assert w.cluster.names("job") == []
        assert name in w.cluster.names("secret")  # not the Job's: left as it was


def test_the_probe_runs_with_the_build_s_provider_secrets_and_stored_credential(
    tmp_path: pathlib.Path,
) -> None:
    with world(tmp_path) as w:
        w.cluster.add_secret("openai-api-key", {"OPENAI_API_KEY": "sk-9e0a"})
        w.cluster.add_secret("stored-1", {"token": "stored-77d2"})
        chosen = {
            "provider": "openai",
            "agent": ["codex"],
            "secrets": ["OPENAI_API_KEY"],
            "kinds": ["other"],
            "credential": {"secret": "stored-1", "key": "token", "file": "STORED_TOKEN"},
        }
        asked: list[str] = []

        def choose(tenant: str) -> dict[str, Any]:
            asked.append(tenant)
            return chosen

        lane = with_set(["credential:OPENAI_API_KEY", "credential:STORED_TOKEN"])
        preflight, _ = w.preflight(lane, choose=choose)
        reply = check(preflight)
        assert reply["outcome"] == "ready", probed(reply)
        assert asked == [TENANT]
        everywhere = json.dumps([[e.request, e.response] for e in w.cluster.exchanges])
        assert "sk-9e0a" not in everywhere and "stored-77d2" not in everywhere

        # With no choice to be had, the lane's secrets alone: the provider's is a gap.
        def none(tenant: str) -> dict[str, Any]:
            raise LookupError("no template")

        preflight, _ = w.preflight(lane, choose=none)
        assert check(preflight, dispatch=2)["outcome"] == "gap"


def test_a_retried_attempt_reads_the_result_the_first_one_waited_for(
    tmp_path: pathlib.Path,
) -> None:
    from sortyard.kernel.item import STEP_TIMEOUT

    # An attempt is over before the owner step's timeout lets its retry begin.
    assert STEP_TIMEOUT.total_seconds() > PROBE_WAIT
    with world(tmp_path) as w:
        jobs = KubeJobs(w.cluster.url, w.cluster.namespace, token=lambda: w.cluster.token)
        config = WorkerConfig(agents={"build": ["a"], "fix": ["a"], "review": ["a"]})
        need = Need.parse("tool:git")
        first = WorkerProbe(jobs, config, sleep=w.kubelet, interval=0)
        assert first.many([need], LANE, (TENANT, ITEM, 3))[need].passed
        # The retry finds the first attempt's Job, finished and still there, and reads it.
        retry = WorkerProbe(jobs, config, sleep=lambda s: None, interval=0)
        assert retry.many([need], LANE, (TENANT, ITEM, 3))[need].passed
        assert w.ran == [probe_job_name(TENANT, ITEM, 3)]


class _Stay:
    """A stay hold as `Items.holding_open` gives one: true when open as it began, `still()`
    asked again at each publication; `closes_after` asks answer open, then closed."""

    def __init__(self, closes_after: int | None) -> None:
        self.asked, self._after = 0, closes_after

    def _open(self) -> bool:
        self.asked += 1
        return self._after is None or self.asked <= self._after

    @contextmanager
    def holding(self, tenant: str, item: str, dispatch: int) -> Iterator[Any]:
        stay = self

        class Hold:
            open = stay._open()

            def __bool__(self) -> bool:
                return self.open

            def still(self) -> bool:
                return stay._open()

        yield Hold()


def test_a_probe_job_is_bootstrapped_under_its_stays_hold(tmp_path: pathlib.Path) -> None:
    """The launch path, for a preflight's probe Job too: a stay already closed launches no
    Job; a stay that closes after the Job is made publishes no brief (its pod never starts),
    on the first launch and on a retry alike."""
    with world(tmp_path) as w:
        jobs = KubeJobs(w.cluster.url, w.cluster.namespace, token=lambda: w.cluster.token)
        config = WorkerConfig(agents={"build": ["a"], "fix": ["a"], "review": ["a"]})
        need = Need.parse("tool:git")
        name = probe_job_name(TENANT, ITEM, 3)
        closed = _Stay(closes_after=0)

        def probe(stay: _Stay) -> WorkerProbe:
            return WorkerProbe(
                jobs, config, sleep=lambda s: None, interval=0, wait=0, holding=stay.holding
            )

        found = probe(closed).many([need], LANE, (TENANT, ITEM, 3))[need]
        assert not found.passed and "closed" in found.output
        assert w.cluster.names("job") == []
        closing = _Stay(closes_after=1)  # open as the hold begins, closed at the publication
        assert not probe(closing).many([need], LANE, (TENANT, ITEM, 3))[need].passed
        assert w.cluster.names("job") == [name]
        assert name not in w.cluster.names("configmap")
        assert name not in w.cluster.names("secret")
        retry = _Stay(closes_after=1)
        assert not probe(retry).many([need], LANE, (TENANT, ITEM, 3))[need].passed
        assert name not in w.cluster.names("configmap")
        assert w.ran == []
