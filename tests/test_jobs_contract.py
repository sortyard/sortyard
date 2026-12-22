"""Acceptance (SY-V3-WORKER-LAUNCHER): the jobs port and its fake are held to Kubernetes.

The real client (`KubeJobs`) talks over real HTTP to the fake API server in this process
(`tests/fake_jobs.py`). The fake refuses what the vendored Kubernetes OpenAPI fragment does not
document, and these tests check every exchange again from outside: each request is a documented
operation and each response matches the schema Kubernetes publishes for it.
"""

from __future__ import annotations

import asyncio
import functools
import json
import pathlib
import re
import socket
import ssl
import subprocess
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from sortyard.lane.jobs import (
    BRIEF_KEY,
    DISPATCH_LABEL,
    FAILED,
    ITEM_LABEL,
    MINTED,
    RUNNING,
    SUCCEEDED,
    TOKEN_KEY,
    Jobs,
    JobsError,
    JobStatus,
    KubeJobs,
)
from sortyard.lane.worker import WorkerConfig, job_name, manifest
from tests.api_harness import WS
from tests.fake_jobs import (
    CONTRACT,
    PARTIAL,
    STATUS,
    Contract,
    FakeCluster,
    collect_delete,
    collect_delete_earlier,
)
from tests.pg import requires_postgres
from tests.runtime_harness import Service, drive, world
from tests.worker_harness import LANE, TOKEN, remote_head

CONFIG = WorkerConfig(agents={"build": ["agent"], "fix": ["agent"], "review": ["agent"]})
JOB = "io.k8s.api.batch.v1.Job"
LANE_SECRETS = {"deploy-token": {"DEPLOY_TOKEN": "v"}, "model-api-key": {"MODEL_API_KEY": "v"}}


def client(cluster: FakeCluster, token: str | None = None) -> KubeJobs:
    return KubeJobs(cluster.url, cluster.namespace, token=lambda: token or cluster.token)


def cluster_with_lane_secrets() -> FakeCluster:
    cluster = FakeCluster()
    for name, data in LANE_SECRETS.items():
        cluster.add_secret(name, data)
    return cluster


def job(name: str) -> dict[str, Any]:
    """The launcher's manifest for a Job named sy-<item>-<dispatch>."""
    _, item, dispatch = name.split("-")
    return manifest(name, LANE, CONFIG, 1800, {ITEM_LABEL: item, DISPATCH_LABEL: dispatch})


def mint() -> str:
    return TOKEN


def test_every_fake_response_matches_the_kubernetes_schema_for_its_kind_and_the_client_sends_the_documented_requests() -> (  # noqa: E501
    None
):
    """Every fake response matches the Kubernetes schema for its kind and the client sends the
    documented requests."""
    with cluster_with_lane_secrets() as cluster:
        jobs: Jobs = client(cluster)
        # Every method of the port, through every answer it handles.
        assert jobs.launch(job("sy-one-1"), brief="{}", token=mint, stamp="100") is True
        assert jobs.launch(job("sy-one-1"), brief="{}", token=mint, stamp="100") is False
        assert jobs.status("sy-one-1") == JobStatus(RUNNING)
        assert jobs.secret_minted("sy-one-1") == "100" and jobs.secret_minted("sy-none") is None
        assert jobs.secret_minted("deploy-token") == ""  # a Secret, but not one a launch made
        jobs.refresh_secret("sy-one-1", f"{TOKEN}-new", "200")
        jobs.refresh_secret("sy-none", f"{TOKEN}-new", "200")
        assert jobs.launch(job("sy-one-2"), brief="{}", token=mint, stamp="100") is True
        # No history Secret: the rounds are read from the Job's brief ConfigMap (none here).
        assert jobs.history("sy-one-2") is None
        collect_delete_earlier(jobs, "one", 2)
        assert jobs.status("sy-one-1") is None
        # Its containers' logs: only those that printed (started), each line stamped.
        assert jobs.logs("sy-one-2", {}, 4096) == {}
        cluster.write("sy-one-2", "clone", "cloned\n")
        cluster.write("sy-one-2", "agent", "first\nsecond, not ended")
        read = jobs.logs("sy-one-2", {"agent": 60}, 4096)
        assert read is not None
        assert set(read) == {"clone", "agent"}
        stamp = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z "
        assert re.fullmatch(f"{stamp}first\n{stamp}second, not ended", read["agent"])
        assert (jobs.logs("sy-one-2", {}, 10) or {})["clone"] == read["clone"][:10]
        assert jobs.logs("sy-none", {}, 4096) is None
        cluster.finish("sy-one-2", '{"outcome":"built"}', exits={"agent": 3})
        # Each container's exit status is read with the result's message (fail-fast).
        exits = {"agent": 3, "push": 0}
        # And why the Job failed, as its Failed condition says (shown on its trace: I123).
        # And each container's own termination message (the agent's: its credential-use record).
        said = {"agent": "", "push": '{"outcome":"built"}'}
        # And whether every container's result is final: its pod has ended.
        failed = JobStatus(
            FAILED, '{"outcome":"built"}', exits, "BackoffLimitExceeded", said, final=True
        )
        assert jobs.status("sy-one-2") == failed
        collect_delete(jobs, "sy-one-2")
        assert jobs.launch(job("sy-one-1"), brief="{}", token=mint, stamp="100") is True
        cluster.finish("sy-one-1", '{"outcome":"built"}')
        done = JobStatus(
            SUCCEEDED, '{"outcome":"built"}', {"agent": 0, "push": 0}, "", said, final=True
        )
        assert jobs.status("sy-one-1") == done
        jobs.delete_secret("sy-one-1")
        jobs.delete_secret("sy-one-1")
        assert jobs.launch(job("sy-two-1"), brief="{}", token=mint, stamp="100") is True
        cluster.fail("sy-two-1")
        # A Job whose deadline ended it before its pod was bound: the pod is held until
        # collected (marked for deletion), never bound, so known never to start: final.
        gone = JobStatus(FAILED, reason="DeadlineExceeded", final=True, unstarted=True)
        assert jobs.status("sy-two-1") == gone
        collect_delete(jobs, "sy-two-1")
        assert jobs.status("sy-two-1") is None
        # Deleted again (another sweep's, after this one): gone, so this call deleted nothing.
        assert jobs.delete_collected("sy-two-1", gone) is False
        assert not [n for n in cluster.names("pod") if n.startswith("sy-two-1-")]
        # A pod that started and whose push wrote, then the Job's deadline: the pod is held
        # with what push wrote, until `delete` lets it go.
        assert jobs.launch(job("sy-two-2"), brief="{}", token=mint, stamp="100") is True
        cluster.finish("sy-two-2", '{"outcome":"built"}', running=("agent",))
        cluster.fail("sy-two-2")
        held = jobs.status("sy-two-2")
        assert held is not None and held.final and held.message == '{"outcome":"built"}'
        collect_delete(jobs, "sy-two-2")
        assert not [n for n in cluster.names("pod") if n.startswith("sy-two-2-")]
        exchanges = list(cluster.exchanges)
        # The fake itself found nothing out of contract, and no Secret's data was read but a
        # Job's own per-job secret (its tokens).
        assert cluster.violations == []
        assert cluster.foreign_secret_reads == 0

    # Checked again from outside the fake, against the vendored document read afresh.
    document = json.loads(CONTRACT.read_text())
    contract = Contract()
    documented = {
        operation["operationId"]: (method.upper(), template, operation)
        for template, methods in document["paths"].items()
        for method, operation in methods.items()
    }
    # The client used every vendored operation and nothing else.
    assert {exchange.operation for exchange in exchanges} == set(documented)
    kinds: set[str] = set()
    for exchange in exchanges:
        method, template, operation = documented[exchange.operation]
        assert exchange.method == method
        assert re.fullmatch(re.sub(r"\{\w+\}", "[^/]+", template), exchange.path)
        queries = {p["name"] for p in operation["parameters"] if p["in"] == "query"}
        assert set(exchange.query) <= queries
        body = next((p["schema"]["$ref"] for p in operation["parameters"] if p["in"] == "body"), "")
        if exchange.request is not None:
            assert body and contract.errors(body, exchange.request) == []
        if exchange.status < 300 and isinstance(exchange.response, str):
            # A pod's log: the string the operation's schema says, as text/plain.
            assert operation["responses"]["200"]["schema"] == {"type": "string"}
            assert "text/plain" in operation["produces"] and exchange.schema == "string"
            kinds.add("log")
            continue
        if exchange.status < 300:
            expected = operation["responses"][str(exchange.status)]["schema"]["$ref"]
            if exchange.response["kind"] == PARTIAL:
                assert exchange.schema == PARTIAL and "data" not in exchange.response
            else:
                assert expected.endswith(exchange.schema)
                assert expected.rsplit(".", 1)[1] == exchange.response["kind"]
        else:
            assert exchange.status in (400, 404, 409) and exchange.schema == STATUS
        if exchange.request is not None:
            consumes = operation["consumes"]
            sent = "application/merge-patch+json" if method == "PATCH" else "application/json"
            assert consumes == ["*/*"] or sent in consumes
        assert contract.errors(exchange.schema, exchange.response) == []
        kinds.add(exchange.response["kind"])
    assert kinds == {
        "Job",
        "JobList",
        "ConfigMap",
        "Secret",
        "PodList",
        "Pod",
        "Status",
        PARTIAL,
        "log",
    }
    # The answers that carry the port's meaning were all seen: created, found, not found,
    # already there.
    seen = {(exchange.method, exchange.status) for exchange in exchanges}
    assert {("POST", 201), ("POST", 409), ("GET", 200), ("GET", 404)} <= seen
    # A refresh of a secret that is gone reads it first (404) and patches nothing.
    assert {("DELETE", 200), ("DELETE", 404), ("PATCH", 200)} <= seen


def test_a_response_or_request_that_does_not_match_the_schema_is_refused() -> None:
    """The check can fail: a body off the schema is named, and the fake refuses requests the
    document does not have."""
    contract = Contract()
    good = job("sy-good-1")
    assert contract.errors(JOB, good) == []
    misspelt = json.loads(json.dumps(good))
    misspelt["spec"]["backofLimit"] = misspelt["spec"].pop("backoffLimit")
    mistyped = json.loads(json.dumps(good))
    mistyped["spec"]["activeDeadlineSeconds"] = "1800"
    no_template = json.loads(json.dumps(good))
    del no_template["spec"]["template"]
    condition = {**good, "status": {"conditions": [{"type": "Complete"}]}}
    for bad in (misspelt, mistyped, no_template, condition):
        assert contract.errors(JOB, bad) != []
    pods = {"kind": "PodList", "apiVersion": "v1", "metadata": {}}
    assert contract.errors("io.k8s.api.core.v1.PodList", pods) != []  # no items
    assert contract.errors(PARTIAL, {"kind": "Secret", "apiVersion": "v1", "metadata": {}}) != []

    with FakeCluster() as cluster:
        jobs = client(cluster)
        with pytest.raises(JobsError, match="422"):
            jobs.launch(misspelt, brief="{}", token=mint, stamp="100")
        assert cluster.names("job") == [] and len(cluster.violations) == 1
        long_name = {**good, "metadata": {"name": "x" * 64}}
        with pytest.raises(JobsError, match="422"):
            jobs.launch(long_name, brief="{}", token=mint, stamp="100")
        auth = {"Authorization": f"Bearer {cluster.token}", "Content-Type": "application/json"}
        base = f"/api/v1/namespaces/{cluster.namespace}"
        # Listing Secrets and watching pods are not operations the port has.
        assert cluster.handle("GET", f"{base}/secrets", auth, b"")[0] == 404
        assert cluster.handle("GET", f"{base}/pods?watch=1&bogus=1", auth, b"")[0] == 400
        assert cluster.handle("POST", f"{base}/configmaps", auth, b'{"data": 7}')[0] == 422
        # A body must say what it is: JSON for a create, a patch type for a patch.
        plain = {**auth, "Content-Type": "text/plain"}
        config = b'{"metadata": {"name": "c"}}'
        assert cluster.handle("POST", f"{base}/configmaps", plain, config)[0] == 415
        cluster.add_secret("s", {"k": "v"})
        assert cluster.handle("PATCH", f"{base}/secrets/s", auth, b'{"stringData": {}}')[0] == 415
        merge = {**auth, "Content-Type": "application/merge-patch+json"}
        assert cluster.handle("PATCH", f"{base}/secrets/s", merge, b'{"type": "x"}')[0] == 422
        assert cluster.handle("PATCH", f"{base}/secrets/s", merge, b'{"stringData": {}}')[0] == 200
        assert cluster.handle("GET", f"{base}/pods?labelSelector=a!=b", auth, b"")[0] == 200
        assert len(cluster.violations) == 9 and cluster.names("configmap") == []


def test_a_launch_that_died_is_completed_by_the_next_and_an_ended_job_gets_nothing_back() -> None:
    """A second launch creates no second Job; it puts back only what a died launch left out,
    mints no token when the secret is there, and touches nothing once the Job has ended."""
    minted: list[str] = []

    def token() -> str:
        minted.append(f"{TOKEN}-{len(minted)}")
        return minted[-1]

    with cluster_with_lane_secrets() as cluster:
        jobs = client(cluster)
        # The first launch dies after the Job and the brief exist: the secret is refused.
        cluster.refuse[("POST", "secret")] = 403
        with pytest.raises(JobsError) as refused:
            jobs.launch(job("sy-one-1"), brief='{"n":1}', token=token, stamp="100")
        assert minted[0] not in str(refused.value) and "403" in str(refused.value)
        assert cluster.names("job") == ["sy-one-1"] and "sy-one-1" not in cluster.names("secret")
        assert cluster.unstartable("sy-one-1") == ["secret sy-one-1"]
        cluster.refuse.clear()
        # The next launch completes it: still one Job, and now it can start.
        assert jobs.launch(job("sy-one-1"), brief='{"n":1}', token=token, stamp="100") is False
        assert cluster.names("job") == ["sy-one-1"] and cluster.unstartable("sy-one-1") == []
        uid = cluster.get("job", "sy-one-1")["metadata"]["uid"]
        for kind in ("configmap", "secret"):
            owner = cluster.get(kind, "sy-one-1")["metadata"]["ownerReferences"]
            assert [(o["kind"], o["name"], o["uid"]) for o in owner] == [("Job", "sy-one-1", uid)]
        assert cluster.get("configmap", "sy-one-1")["data"] == {BRIEF_KEY: '{"n":1}'}
        assert cluster.secret_value("sy-one-1", TOKEN_KEY) == minted[1]
        # With everything there, another launch mints nothing.
        assert jobs.launch(job("sy-one-1"), brief='{"n":1}', token=token, stamp="100") is False
        assert len(minted) == 2
        # Once the Job has ended and its secret is deleted, a late launch does not bring the
        # secret back.
        cluster.finish("sy-one-1", "{}")
        jobs.delete_secret("sy-one-1")
        assert jobs.launch(job("sy-one-1"), brief='{"n":1}', token=token, stamp="100") is False
        assert "sy-one-1" not in cluster.names("secret") and len(minted) == 2
        assert cluster.foreign_secret_reads == 0


def test_a_running_jobs_token_is_replaced_in_place_and_an_absent_secret_is_not_made() -> None:
    """Refreshing a per-job secret replaces its token and mint stamp and nothing else; a
    secret that is gone is not brought back."""
    with cluster_with_lane_secrets() as cluster:
        jobs = client(cluster)
        jobs.launch(job("sy-one-1"), brief="{}", token=mint, stamp="100")
        before = cluster.get("secret", "sy-one-1")
        assert before["metadata"]["annotations"] == {MINTED: "100"}
        assert before["metadata"]["labels"][ITEM_LABEL] == "one"
        jobs.refresh_secret("sy-one-1", f"{TOKEN}-new", "1900")
        after = cluster.get("secret", "sy-one-1")
        assert cluster.secret_value("sy-one-1", TOKEN_KEY) == f"{TOKEN}-new"
        assert jobs.secret_minted("sy-one-1") == "1900"
        # The token it replaced is kept: it lives on at GitHub until a later stay revokes it.
        assert jobs.secret_tokens("sy-one-1") == [f"{TOKEN}-new", TOKEN]
        for kept in ("uid", "ownerReferences", "labels", "name"):
            assert after["metadata"][kept] == before["metadata"][kept]
        jobs.delete_secret("sy-one-1")
        jobs.refresh_secret("sy-one-1", f"{TOKEN}-late", "2000")
        assert "sy-one-1" not in cluster.names("secret")
        assert cluster.violations == [] and cluster.foreign_secret_reads == 0


def test_the_earlier_dispatches_of_an_item_are_deleted_by_label_with_what_they_created() -> None:
    """Deleting an item's earlier dispatches removes their Jobs, pods, briefs and secrets, and
    leaves the current dispatch, later ones and other items alone."""
    with cluster_with_lane_secrets() as cluster:
        jobs = client(cluster)
        for name in ("sy-one-1", "sy-one-2", "sy-one-10", "sy-one-11", "sy-two-1"):
            jobs.launch(job(name), brief="{}", token=mint, stamp="100")
        cluster.finish("sy-one-1", "{}")  # ended or still running: both go
        collect_delete_earlier(jobs, "one", 10)
        left = ["sy-one-10", "sy-one-11", "sy-two-1"]
        assert cluster.names("job") == left and cluster.names("configmap") == left
        assert cluster.names("secret") == ["deploy-token", "model-api-key", *left]
        assert sorted(name.rsplit("-", 1)[0] for name in cluster.names("pod")) == left
        collect_delete_earlier(jobs, "three", 10)  # an item with no Jobs: nothing to do
        assert cluster.names("job") == left and cluster.violations == []


def test_the_in_cluster_client_reads_the_service_account_files(tmp_path: pathlib.Path) -> None:
    """In a pod the client takes the server from the environment and the namespace, CA and
    token from the service-account directory, reading the token again for every request."""
    ca = pathlib.Path(CONTRACT).with_name("test-ca.crt")
    (tmp_path / "ca.crt").write_text(ca.read_text())
    (tmp_path / "namespace").write_text("lanes\n")
    (tmp_path / "token").write_text("first\n")
    environ = {"KUBERNETES_SERVICE_HOST": "fd00::1", "KUBERNETES_SERVICE_PORT": "6443"}
    jobs = KubeJobs.in_cluster(root=tmp_path, environ=environ)
    assert (jobs.base_url, jobs.namespace) == ("https://[fd00::1]:6443", "lanes")
    assert jobs.token() == "first"
    (tmp_path / "token").write_text("rotated\n")
    assert jobs.token() == "rotated"
    assert jobs.context is not None and jobs.context.verify_mode == ssl.CERT_REQUIRED
    assert jobs.context.check_hostname and len(jobs.context.get_ca_certs()) == 1
    named = KubeJobs.in_cluster(
        "other", root=tmp_path, environ={**environ, "KUBERNETES_SERVICE_HOST": "10.0.0.1"}
    )
    assert (named.base_url, named.namespace) == ("https://10.0.0.1:6443", "other")


def test_deleting_a_job_deletes_what_it_created_and_nothing_else() -> None:
    """Deleting a Job removes its pod, brief and per-job secret, and leaves the lane's own."""
    with cluster_with_lane_secrets() as cluster:
        jobs = client(cluster)
        jobs.launch(job("sy-one-1"), brief="{}", token=mint, stamp="100")
        jobs.launch(job("sy-two-1"), brief="{}", token=mint, stamp="100")
        collect_delete(jobs, "sy-one-1")
        assert cluster.names("job") == ["sy-two-1"]
        assert cluster.names("configmap") == ["sy-two-1"]
        assert cluster.names("secret") == ["deploy-token", "model-api-key", "sy-two-1"]
        assert [name.rsplit("-", 1)[0] for name in cluster.names("pod")] == ["sy-two-1"]
        collect_delete(jobs, "sy-one-1")  # gone already: not an error
        assert cluster.violations == []


def test_an_error_names_the_request_and_never_a_token() -> None:
    """A refused or failed request raises JobsError without the cluster token or a body."""
    with FakeCluster() as cluster:
        wrong = client(cluster, token="not-the-cluster-token")
        with pytest.raises(JobsError) as denied:
            wrong.status("sy-one-1")
        assert "401" in str(denied.value) and "not-the-cluster-token" not in str(denied.value)
        assert denied.value.__cause__ is None and denied.value.__suppress_context__
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
    down = KubeJobs(f"http://127.0.0.1:{port}", "lanes", token=lambda: "cluster-token")
    with pytest.raises(JobsError) as unreachable:
        down.secret_minted("deploy-token")
    assert "cluster-token" not in str(unreachable.value)


def test_a_job_name_is_a_dns_label_derived_from_the_tenant_the_item_and_the_dispatch() -> None:
    """The Job name is a DNS label whatever the ids hold, stable, and distinct per dispatch."""
    label = re.compile(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?")
    odd = [("acme", "ITEM-1"), ("a:b", "c"), ("a", "b:c"), ("T" * 300, "Ünïcode/ITEM_" * 40)]
    names = {job_name(tenant, item, dispatch) for tenant, item in odd for dispatch in (1, 2, 99999)}
    assert len(names) == len(odd) * 3
    assert all(label.fullmatch(name) and len(name) <= 63 for name in names)
    assert job_name("acme", "ITEM-1", 7) == job_name("acme", "ITEM-1", 7)


def test_the_vendored_fragment_names_its_source_and_version() -> None:
    """The contract directory says where the fragment came from and which version it is."""
    document = json.loads(CONTRACT.read_text())
    readme = (pathlib.Path(CONTRACT).parent / "README.md").read_text()
    assert document["version"] in document["source"] and document["source"] in readme
    assert {
        "io.k8s.api.batch.v1.Job",
        "io.k8s.api.core.v1.Pod",
        "io.k8s.api.core.v1.Secret",
    } <= set(document["definitions"])
    assert "io.k8s.api.core.v1.ConfigMap" in document["definitions"]


def test_a_pods_log_is_asked_for_as_the_api_server_answers_it() -> None:
    """The API server answers a pod's log to `Accept: */*` and refuses `text/plain` with 406,
    though the document lists `text/plain` (tests/contracts/kubernetes/README.md). On pegasus
    every read of the job-log collector failed so (12-08): the port's log read is accepted, and
    a read asking for `text/plain` is refused here as it is there."""
    import urllib.error
    import urllib.request

    with cluster_with_lane_secrets() as cluster:
        jobs: Jobs = client(cluster)
        assert jobs.launch(job("sy-one-1"), brief="{}", token=mint, stamp="100") is True
        cluster.write("sy-one-1", "agent", "working\n")
        read = jobs.logs("sy-one-1", {}, 4096)
        assert read is not None and read["agent"].endswith(" working\n"), read
        pod = cluster.names("pod")[0]
        asked = urllib.request.Request(
            f"{cluster.url}/api/v1/namespaces/{cluster.namespace}/pods/{pod}/log",
            headers={"Accept": "text/plain", "Authorization": f"Bearer {cluster.token}"},
        )
        with pytest.raises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(asked, timeout=10)
        assert refused.value.code == 406
        cluster.violations.clear()  # the refused read above was this test's own


# --- sy-jobs-release-crash-resume: a release interrupted after its pods were let go -------------
# The lane's launcher on the strict Kubernetes fake, with the kernel's audit recorder on the
# database (`credential_precedence.worker_acts`, as the kernel's runtime builds it): each case
# reads the persisted AuditLog entries of the Job's deletion.

RESUMED = "its release was resumed after its results were collected"
NEVER = "its pod never started"


def _deletions(connect: Any, name: str) -> list[str]:
    """The AuditLog `delete` entries recorded of the Job `name`: their reasons."""
    from tests.test_lane_worker import TENANT

    with connect() as conn:
        rows = conn.execute(
            "SELECT doc FROM sortyard.audit_log WHERE workspace_id = %s AND action = 'delete'"
            " AND doc -> 'object' ->> 'id' = 'ITEM-1' AND doc -> 'after' ->> 'job' = %s",
            [TENANT, name],
        ).fetchall()
    return [str(row[0]["after"]["reason"]) for row in rows]


def _sweep(launcher: Any) -> list[str] | str:
    """The item's end sweeping its Jobs: the names kept, or the refusal it raised."""
    from sortyard.lane.jobs import DeleteRefused
    from tests.test_lane_worker import TENANT

    try:
        return list(launcher.collect_all(TENANT, "ITEM-1"))
    except DeleteRefused as refused:
        return f"refused: {refused}"


def _crash_before_delete(w: Any, launcher: Any, name: str) -> None:
    """The item's end sweeps the Job: its results are collected and its pods let go, and the
    kernel crashes before the Job is deleted (the delete never lands)."""
    w.cluster.refuse_named[("DELETE", "job", name)] = 503
    assert str(_sweep(launcher)).startswith("refused")
    del w.cluster.refuse_named[("DELETE", "job", name)]
    assert w.cluster.names("job") == [name]


def _lane(connect: Any) -> Any:
    from tests.test_two_party_audit_runs import _lane as lane

    return lane(connect)


def _launched(w: Any, launcher: Any, stay: Any, stage: str | None = None) -> str:
    from sortyard.lane.worker import STAGE_LABEL
    from tests.test_lane_worker import TENANT

    assert launcher.launch(stay(1)) is None
    name = job_name(TENANT, "ITEM-1", 1)
    if stage is not None:  # a Job of another kind: the release path is the same
        w.cluster.objects[("job", name)]["metadata"]["labels"][STAGE_LABEL] = stage
    return name


@pytest.mark.parametrize("stage", ["build", "spec", "design", "design-review"])
@requires_postgres
def test_case_1_a_release_interrupted_before_the_delete_is_finished_by_the_next_sweep(
    stage: str,
) -> None:
    """CASE 1: a Job that ran and failed at its deadline is swept: its results are collected,
    its pod let go, and the kernel crashes before the delete. The next sweep deletes it and
    the release is recorded once, for every Job kind (spec, design and design-review Jobs have
    no run binding); a sweep after that records nothing more."""
    from tests import kernel_db
    from tests.test_lane_worker import result

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            name = _launched(w, launcher, stay, None if stage == "build" else stage)
            w.cluster.finish(name, result("built"), condition=False)
            w.cluster.fail(name)
            _crash_before_delete(w, launcher, name)
            assert not [pod for pod in w.cluster.names("pod") if pod.startswith(name)]
            assert _deletions(connect, name) == []
            assert _sweep(launcher) == []
            assert w.cluster.names("job") == []
            assert _sweep(launcher) == []
            assert _deletions(connect, name) == [RESUMED]


@pytest.mark.parametrize("stage", ["spec", "design", "design-review"])
@requires_postgres
def test_case_1_an_unbound_jobs_resumed_release_is_audited_by_the_worker_for_its_own_stage(
    stage: str,
) -> None:
    """CASE 1 (review run 6, finding 3): a spec, design or design-review Job has no run
    binding, yet the production audit recorder (`credential_precedence.worker_acts`, as the
    kernel wires it) still records its resumed release: one `delete` entry by the worker's
    service account on behalf of the workspace's system principal, naming the Job's own stage
    and no run."""
    from tests import kernel_db
    from tests.test_lane_worker import TENANT, result

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            name = _launched(w, launcher, stay, stage)
            w.cluster.finish(name, result("built"), condition=False)
            w.cluster.fail(name)
            _crash_before_delete(w, launcher, name)
            assert _sweep(launcher) == []
            assert w.cluster.names("job") == []
            with connect() as conn:
                rows = conn.execute(
                    "SELECT doc FROM sortyard.audit_log WHERE workspace_id = %s"
                    " AND doc -> 'after' ->> 'job' = %s",
                    [TENANT, name],
                ).fetchall()
            docs = [row[0] for row in rows]
            assert [doc["action"] for doc in docs] == ["delete"], docs
            (doc,) = docs
            assert doc["actor"] == {"id": "sortyard-worker", "kind": "agent"}
            assert doc["on_behalf_of"] == {"id": "system", "kind": "system"}
            assert doc["after"]["stage"] == stage and doc["after"]["reason"] == RESUMED
            assert doc.get("run_id") is None


@requires_postgres
def test_case_1_a_completed_job_whose_let_go_pod_is_still_listed_is_finished_and_recorded() -> None:
    """CASE 1: a Job that completed is swept and the kernel crashes before the delete; its pod,
    let go, is still listed (a completed pod is not removed when its finalizer is taken off).
    The next sweep deletes the Job and records the release once."""
    from tests import kernel_db
    from tests.test_lane_worker import result

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            name = _launched(w, launcher, stay)
            w.cluster.finish(name, result("built"))
            _crash_before_delete(w, launcher, name)
            assert [pod for pod in w.cluster.names("pod") if pod.startswith(name)]
            assert _sweep(launcher) == []
            assert w.cluster.names("job") == []
            assert _sweep(launcher) == []
            assert _deletions(connect, name) == [RESUMED]


@requires_postgres
def test_case_1_a_cleanup_failure_during_the_recovery_keeps_the_job_until_it_is_recorded() -> None:
    """CASE 1: the recovery's cleanup fails (its brief's delete refused): the Job is not deleted
    with its release unrecorded; it is kept, and the sweep after that deletes it and records
    the release once."""
    from tests import kernel_db
    from tests.test_lane_worker import result

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            name = _launched(w, launcher, stay)
            w.cluster.finish(name, result("built"), condition=False)
            w.cluster.fail(name)
            _crash_before_delete(w, launcher, name)
            w.cluster.refuse_named[("DELETE", "configmap", name)] = 503
            assert str(_sweep(launcher)).startswith("refused")
            assert w.cluster.names("job") == [name] and _deletions(connect, name) == []
            del w.cluster.refuse_named[("DELETE", "configmap", name)]
            assert _sweep(launcher) == []
            assert w.cluster.names("job") == []
            assert _deletions(connect, name) == [RESUMED]


@pytest.mark.parametrize("stage", ["build", "spec", "design", "design-review"])
@requires_postgres
def test_case_1_an_interrupted_release_of_a_job_whose_pod_never_started_is_recorded_as_such(
    stage: str,
) -> None:
    """CASE 1 (R4's one exception): a Job that failed at its deadline before its pod was ever
    bound is swept, and the kernel crashes before the delete. The next sweep deletes it and
    records it once as a Job whose pod never started, for every Job kind: a spec, design or
    design-review Job (no run binding) by the worker's service account on behalf of the
    workspace's system principal, naming its own stage and no run."""
    from tests import kernel_db

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            name = _launched(w, launcher, stay, None if stage == "build" else stage)
            w.cluster.fail(name)  # never bound: its pod will never start
            _crash_before_delete(w, launcher, name)
            assert _deletions(connect, name) == []
            assert _sweep(launcher) == []
            assert w.cluster.names("job") == []
            assert _sweep(launcher) == []
            assert _deletions(connect, name) == [NEVER]
            if stage != "build":
                _assert_unbound_deletion(connect, name, stage, NEVER)


PRE_GATE = "an earlier kernel collected it whole"


@pytest.mark.parametrize("stage", ["build", "spec", "design", "design-review"])
@requires_postgres
def test_case_1_a_pre_gate_job_collected_whole_is_deleted_and_recorded_for_every_stage(
    stage: str,
) -> None:
    """CASE 1 (the shared release path's other deletion with nothing of its own to collect): a
    Job an earlier kernel made and collected whole, its pod since removed, is deleted on that
    proof and the deletion recorded once, for every Job kind, an unbound one included."""
    from tests import kernel_db
    from tests.test_lane_worker import TENANT, _pre_gate_job

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, _stay):
            name = _pre_gate_job(w, "ITEM-1", 1, stage)
            proven = {(TENANT, "ITEM-1", 1, name)}  # the earlier kernel collected it whole
            launcher._collected_log = lambda *job, proven=proven: job in proven
            assert _sweep(launcher) == []
            assert w.cluster.names("job") == []
            assert _sweep(launcher) == []
            assert _deletions(connect, name) == [PRE_GATE]
            if stage != "build":
                _assert_unbound_deletion(connect, name, stage, PRE_GATE)


def _assert_unbound_deletion(connect: Any, name: str, stage: str, reason: str) -> None:
    """The Job `name` of an unbound stay has exactly one audit entry: its `delete`, by the
    worker's service account on behalf of the workspace's system principal, naming its stage,
    the reason, and no run."""
    from tests.test_lane_worker import TENANT

    with connect() as conn:
        rows = conn.execute(
            "SELECT doc FROM sortyard.audit_log WHERE workspace_id = %s"
            " AND doc -> 'after' ->> 'job' = %s",
            [TENANT, name],
        ).fetchall()
    (doc,) = [row[0] for row in rows]
    assert doc["action"] == "delete"
    assert doc["actor"] == {"id": "sortyard-worker", "kind": "agent"}
    assert doc["on_behalf_of"] == {"id": "system", "kind": "system"}
    assert doc["after"]["stage"] == stage and doc["after"]["reason"] == reason
    assert doc.get("run_id") is None


@pytest.mark.parametrize("ended", ["succeeded", "failed"])
@requires_postgres
def test_case_2_a_job_with_no_collection_record_is_not_deleted_by_the_recovery(
    ended: str,
) -> None:
    """CASE 2 (R4): a Job whose pod ran and wrote its result (then succeeded, or failed) and
    whose pod disappeared with no record of its collection looks like an interrupted release,
    but nothing proves its results were collected nor that its pod never started: every sweep
    keeps it and records no deletion."""
    from tests import kernel_db
    from tests.test_lane_worker import result

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            name = _launched(w, launcher, stay)
            code = 0 if ended == "succeeded" else 1
            w.cluster.finish(name, result("built" if code == 0 else "failed"), exit_code=code)
            pod = w.cluster._pod_of(name)
            w.cluster.objects.pop(("pod", pod["metadata"]["name"]))  # gone, unrecorded
            assert _sweep(launcher) == [name]
            assert _sweep(launcher) == [name]
            assert w.cluster.names("job") == [name]
            assert _deletions(connect, name) == []


@requires_postgres
def test_case_2_a_suspended_job_whose_started_pod_is_terminating_is_not_deleted() -> None:
    """CASE 2 (R4): a suspended Job whose started pod moved from active to terminating between
    the Job read and the pod list: the Job counts it terminating, none is listed, and there is
    no collection record. It is not read as one that never started: every sweep keeps it and
    records no deletion."""
    from tests import kernel_db
    from tests.test_lane_worker import result

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            name = _launched(w, launcher, stay)
            w.cluster.write(name, "agent", "working\n")
            w.cluster.finish(name, result("built"), condition=False)
            held = w.cluster.objects[("job", name)]
            held["spec"]["suspend"] = True
            held["status"] = {"active": 0, "terminating": 1}
            pod = w.cluster._pod_of(name)
            w.cluster.objects.pop(("pod", pod["metadata"]["name"]))  # listed no more
            assert _sweep(launcher) == [name]
            assert _sweep(launcher) == [name]
            assert w.cluster.names("job") == [name]
            assert _deletions(connect, name) == []


def _race(raced: list[Any], second: Any) -> None:
    """Another kernel's sweep, run in full in between."""
    raced.append(_sweep(second))


@requires_postgres
def test_case_3_concurrent_sweeps_release_a_job_once() -> None:
    """CASE 3: two kernels sweep the interrupted release at once: the second's sweep runs in
    full when the first's delete reaches the cluster. The Job is deleted once and its release
    recorded once."""
    from sortyard import credential_precedence as cp
    from tests import kernel_db
    from tests.test_lane_worker import result

    for connect in kernel_db.database():
        with _lane(connect) as (w, first, _alice, stay):
            name = _launched(w, first, stay)
            w.cluster.finish(name, result("built"), condition=False)
            w.cluster.fail(name)
            _crash_before_delete(w, first, name)
            second = w.launcher()
            second._acted = cp.worker_acts(connect)
            second._used = cp.credential_uses(connect)
            raced: list[Any] = []
            w.cluster.before[("DELETE", f"/jobs/{name}")] = functools.partial(_race, raced, second)
            assert _sweep(first) == []
            assert raced == [[]] and w.cluster.names("job") == []
            assert _deletions(connect, name) == [RESUMED]


@requires_postgres
def test_case_3_sweeps_racing_the_first_release_record_it_once() -> None:
    """CASE 3: a second kernel sweeps the Job while the first is letting its pods go (after
    the release record, before the delete): the Job is deleted once, and recorded once."""
    from sortyard import credential_precedence as cp
    from tests import kernel_db
    from tests.test_lane_worker import result

    for connect in kernel_db.database():
        with _lane(connect) as (w, first, _alice, stay):
            name = _launched(w, first, stay)
            w.cluster.finish(name, result("built"), condition=False)
            w.cluster.fail(name)
            second = w.launcher()
            second._acted = cp.worker_acts(connect)
            second._used = cp.credential_uses(connect)
            raced: list[Any] = []
            pod = w.cluster._pod_of(name)["metadata"]["name"]
            w.cluster.before[("PATCH", f"/pods/{pod}")] = functools.partial(_race, raced, second)
            assert _sweep(first) == []
            assert raced == [[]] and w.cluster.names("job") == []
            assert _deletions(connect, name) == [RESUMED]


# An agent killed for its memory (sy-killed-agent-ends-job): an item admitted through the API runs
# under the real kernel service, and its stays, timeline and log are read back from the API.

OOM_ITEM = "OOM-1"
STAGES = {"build": "building", "fix": "fixing", "review": "reviewing"}
RAN_OUT = "its agent ran out of memory (OOMKilled, memory limit 8Gi)"


def _agent_says(cluster: FakeCluster, name: str, **ended: Any) -> None:
    """What Kubernetes reports of the Job's ended agent container."""
    found = cluster._pod_of(name)["status"]["containerStatuses"]
    next(c for c in found if c["name"] == "agent")["state"]["terminated"].update(ended)


def _ago(seconds: float) -> str:
    return (datetime.now(UTC) - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _agent_ended(
    cluster: FakeCluster, name: str, reason: str, code: int, limit: str | None = "8Gi"
) -> None:
    """The Job's agent container has ended just now as Kubernetes reports it, under the memory
    limit the namespace gave its pod; push still runs, waiting for the agent's sentinel."""
    cluster.finish(name, "", exits={"agent": code}, running=("push",))
    pod = cluster._pod_of(name)
    agent = next(c for c in pod["spec"]["containers"] if c["name"] == "agent")
    if limit is not None:
        agent["resources"] = {"limits": {"memory": limit}}
    _agent_says(cluster, name, reason=reason, finishedAt=_ago(0))


async def _push_finishes(w: Any, reason: str, code: int) -> None:
    """The one Job held goes on from the sentinel its agent sealed before it ended: its push
    publishes and reports, and its pod ends with the agent's end as it was recorded."""
    finish, held = w.cluster.finish, w.held

    def finished(name: str, text: str, status: int, **more: Any) -> None:
        finish(name, text, status, exits={"agent": code}, **more)
        _agent_says(w.cluster, name, reason=reason)

    w.held, w.cluster.finish = set(), finished
    try:
        await w.turn()
    finally:
        w.held, w.cluster.finish = held, finish


def _agent_ends(tmp_path: pathlib.Path, mode: str, check: Any) -> None:
    """Run `check(world, service, Job name)` on an item whose Job of `mode` is made and held."""

    async def scenario() -> None:
        async with world(tmp_path) as w:
            w.held = {f"{OOM_ITEM}:{mode}"}
            if mode == "fix":
                w.red_once = {OOM_ITEM}
            assert w.admit(OOM_ITEM).status == 201
            service = Service(w)
            try:
                stage = STAGES[mode]
                await drive(w, service, lambda: w.states()[OOM_ITEM] == stage, stage)
                name = _stays(w, stage)[0]["job"]
                made = lambda: ("secret", name) in w.cluster.objects  # noqa: E731
                await drive(w, service, made, "its Job")
                await check(w, service, name)
            finally:
                await service.kill()
            w.verify()

    asyncio.run(asyncio.wait_for(scenario(), 240))


def _stays(w: Any, state: str) -> list[dict[str, Any]]:
    """The item's stays in `state` as the API gives them, each with the name of its Job."""
    reply = w.api.ws("GET", f"/items/{OOM_ITEM}/runs", "viewer")
    assert reply.status == 200, reply.body
    return [
        {**run, "job": job_name(WS, OOM_ITEM, run["dispatch"])}
        for run in reply.body["items"]
        if run["state"] == state
    ]


async def _left(w: Any, name: str, state: str) -> str:
    """The state the item entered next, once the stay of the Job `name` ended with no further
    look of the observer: the workflow takes the outcome the last one gave."""
    for _ in range(100):
        if next(s for s in _stays(w, state) if s["job"] == name)["left_at"] is not None:
            path: list[str] = w.path(OOM_ITEM)
            return path[path.index(state) + 1]
        await asyncio.sleep(0.1)
    raise AssertionError("the item still waits for the killed agent")


@requires_postgres
@pytest.mark.parametrize(
    ("mode", "code", "then"),
    [
        ("build", 137, "building"),  # the table's one retry
        ("build", 0, "building"),  # the reason decides, whatever the exit status
        ("review", 137, "reviewing"),  # its first of two
        ("fix", 137, "decision"),  # it has none
    ],
)
def test_an_agent_killed_for_its_memory_ends_its_stay_at_the_next_poll_and_its_log_is_kept(
    tmp_path: pathlib.Path, mode: str, code: int, then: str
) -> None:
    """CASE 1 and 3: the agent container is OOMKilled while push still waits for it: one look
    ends the stay as failed, its reason naming the memory and the limit, and the item takes the
    retry its table has, else its decision. What the killed Job printed, before and after, is
    kept, complete once the Job ends, though the log collector never passed over the stay."""

    async def check(w: Any, service: Any, name: str) -> None:
        stay = _stays(w, STAGES[mode])[0]
        with w.connect() as conn:  # as when the agent is killed before the collector's first pass
            conn.execute("DELETE FROM sortyard.job_log WHERE dispatch = %s", (stay["dispatch"],))
        w.cluster.write(name, "agent", "compiling everything at once\n")
        _agent_ended(w.cluster, name, "OOMKilled", code)
        await service.run_pass()
        assert await _left(w, name, STAGES[mode]) == then
        said = json.dumps(w.timeline(OOM_ITEM))
        assert RAN_OUT in said, said
        # Its push runs on to the Job's deadline: the Job is not deleted before it is collected.
        assert name in w.cluster.names("job")
        w.cluster.write(name, "push", "stopped waiting\n")
        w.cluster.fail(name)
        for _ in range(100):
            await service.collect_pass()
            path = f"/items/{OOM_ITEM}/log?dispatch={stay['dispatch']}"
            log = w.api.ws("GET", path, "viewer").body
            if log["complete"]:
                break
            await asyncio.sleep(0.05)
        assert log["complete"] is True and log["incomplete"] is False
        lines = [(line["container"], line["text"]) for line in log["lines"]]
        assert ("agent", "compiling everything at once") in lines
        assert ("push", "stopped waiting") in lines

    _agent_ends(tmp_path, mode, check)


@requires_postgres
def test_an_item_whose_retry_is_killed_for_its_memory_too_goes_to_a_decision(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 1: the retries are the table's: once they are spent, its decision. No retry's Job is
    made while the killed one's push still runs, however long ago the agent ended, and the wait
    is not taken from the retry's limit; then that Job's token is revoked."""

    async def check(w: Any, service: Any, name: str) -> None:
        token = w.cluster.secret_value(name, TOKEN_KEY)
        _agent_ended(w.cluster, name, "OOMKilled", 137)
        await service.run_pass()
        assert await _left(w, name, "building") == "building"
        again = _stays(w, "building")[1]["job"]
        limit = datetime.fromisoformat(_stays(w, "building")[1]["deadline"])
        _agent_says(w.cluster, name, finishedAt=_ago(3000))
        await asyncio.sleep(1.5)  # its launch was tried
        for _ in range(2):
            await service.run_pass()
        assert again not in w.cluster.names("job") and token not in w.fake.revoked
        w.cluster.fail(name)  # its push ended with the Job's deadline
        await drive(w, service, lambda: ("secret", again) in w.cluster.objects, "the retry's Job")
        assert token in w.fake.revoked
        assert datetime.fromisoformat(_stays(w, "building")[1]["deadline"]) > limit
        _agent_ended(w.cluster, again, "OOMKilled", 137)
        await drive(w, service, lambda: "decision" in w.path(OOM_ITEM), "the decision")
        path = w.path(OOM_ITEM)
        at = path.index("building")
        assert path[at : at + 3] == ["building", "building", "decision"]
        left = [e for e in w.timeline(OOM_ITEM) if e["transition"]["from"] == "building"]
        assert [RAN_OUT in json.dumps(event) for event in left] == [True, True]

    _agent_ends(tmp_path, "build", check)


@requires_postgres
def test_a_push_that_ends_while_its_job_is_swept_leaves_no_token_unrevoked(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CASE 1: push ends just after a sweep read that it still runs: the Job's Secret, the one
    place its token is kept, goes only once that token was revoked."""

    async def check(w: Any, service: Any, name: str) -> None:
        token = w.cluster.secret_value(name, TOKEN_KEY)
        _agent_ended(w.cluster, name, "OOMKilled", 137)
        await service.run_pass()
        assert await _left(w, name, "building") == "building"
        read = KubeJobs.status
        raced: list[str] = []

        def status(jobs: KubeJobs, job: str) -> JobStatus | None:
            found = read(jobs, job)
            if job == name and found is not None and found.oom is not None and not raced:
                raced.append(job)
                w.cluster.finish(name, '{"outcome":"failed"}', 1, exits={"agent": 137})
            return found

        monkeypatch.setattr(KubeJobs, "status", status)
        gone = lambda: ("secret", name) not in w.cluster.objects  # noqa: E731
        await drive(w, service, gone, "the killed Job's Secret deleted")
        assert raced == [name] and token in w.fake.revoked

    _agent_ends(tmp_path, "build", check)


@requires_postgres
@pytest.mark.parametrize("ago", [0, 3000])
@pytest.mark.parametrize("mode", ["build", "fix"])
def test_commits_sealed_before_the_agent_was_killed_for_its_memory_are_pushed_and_built_on(
    tmp_path: pathlib.Path, mode: str, ago: int
) -> None:
    """CASE 1 (R5): the agent sealed its work, then was killed: the stay ends, and push still
    publishes, its token live, however long ago the agent ended. The next Job starts only then,
    from those commits."""

    async def check(w: Any, service: Any, name: str) -> None:
        token, branch = w.cluster.secret_value(name, TOKEN_KEY), w.branch(OOM_ITEM)
        _agent_ended(w.cluster, name, "OOMKilled", 137)
        _agent_says(w.cluster, name, finishedAt=_ago(ago))
        await service.run_pass()
        await _left(w, name, STAGES[mode])
        for _ in range(2):  # looks of the later stay, whose sweeps revoke earlier Jobs' tokens
            await service.run_pass()
        assert w.cluster.secret_value(name, TOKEN_KEY) == token and token not in w.fake.revoked
        before = remote_head(w.bare, branch)
        await _push_finishes(w, "OOMKilled", 137)
        pushed = remote_head(w.bare, branch)
        assert pushed is not None and pushed != before
        w.held = set()
        await drive(w, service, lambda: w.states()[OOM_ITEM] == "merged", "the merge")
        assert token in w.fake.revoked
        log = ["git", "-C", str(w.bare), "merge-base", "--is-ancestor", pushed, branch]
        assert subprocess.run(log, check=False).returncode == 0

    _agent_ends(tmp_path, mode, check)


@requires_postgres
@pytest.mark.parametrize(
    ("reason", "code", "then"),
    [("Completed", 0, "checking"), ("Error", 1, "decision"), ("Error", 137, "decision")],
)
def test_an_agent_that_ended_any_other_way_leaves_push_to_finish(
    tmp_path: pathlib.Path, reason: str, code: int, then: str
) -> None:
    """CASE 2: the agent ended with success, a failure or another kill: looks change nothing
    while push runs. Push then publishes and ends, and the item goes on as from any Job whose
    containers ended so: to its checks, or, its pod failed, by the table's failure route."""

    async def check(w: Any, service: Any, name: str) -> None:
        _agent_ended(w.cluster, name, reason, code)
        for _ in range(3):
            await service.run_pass()
        assert [s["left_at"] for s in _stays(w, "building")] == [None]
        assert w.cluster.secret_value(name, TOKEN_KEY) not in w.fake.revoked
        await _push_finishes(w, reason, code)
        assert remote_head(w.bare, w.branch(OOM_ITEM)) is not None
        await service.run_pass()
        assert await _left(w, name, "building") == then
        assert "ran out of memory" not in json.dumps(w.timeline(OOM_ITEM))

    _agent_ends(tmp_path, "build", check)


def test_the_status_of_a_running_job_says_its_agent_ran_out_of_memory_only_while_push_runs() -> (
    None
):
    """What the port reads: the limit, or that none is set; nothing once push has ended too."""
    with cluster_with_lane_secrets() as cluster:
        jobs = client(cluster)
        for name, limit in (("sy-one-1", "512Mi"), ("sy-one-2", None)):
            jobs.launch(job(name), brief="{}", token=mint, stamp="100")
            assert jobs.status(name) == JobStatus(RUNNING)
            _agent_ended(cluster, name, "OOMKilled", 137, limit)
            status = jobs.status(name)
            assert status is not None and status.phase == RUNNING and not status.final
            assert status.oom == (limit or "") and status.exits["agent"] == 137
        cluster.finish("sy-one-1", '{"outcome":"failed"}', 1, exits={"agent": 137})
        ended = jobs.status("sy-one-1")
        assert ended is not None and ended.phase == FAILED and ended.oom is None
        assert cluster.violations == []
