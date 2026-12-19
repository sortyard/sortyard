"""Acceptance (SY-V3-WORKER-LAUNCHER): the jobs port and its fake are held to Kubernetes.

The real client (`KubeJobs`) talks over real HTTP to the fake API server in this process
(`tests/fake_jobs.py`). The fake refuses what the vendored Kubernetes OpenAPI fragment does not
document, and these tests check every exchange again from outside: each request is a documented
operation and each response matches the schema Kubernetes publishes for it.
"""

from __future__ import annotations

import contextlib
import functools
import json
import pathlib
import re
import socket
import ssl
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
from tests.worker_harness import LANE, TOKEN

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


@requires_postgres
def test_case_1_an_interrupted_release_of_a_job_whose_pod_never_started_is_recorded_as_such() -> (
    None
):
    """CASE 1 (R4's one exception): a Job that failed at its deadline before its pod was ever
    bound is swept, and the kernel crashes before the delete. The next sweep deletes it and
    records it once as a Job whose pod never started."""
    from tests import kernel_db

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            name = _launched(w, launcher, stay)
            w.cluster.fail(name)  # never bound: its pod will never start
            _crash_before_delete(w, launcher, name)
            assert _sweep(launcher) == []
            assert w.cluster.names("job") == []
            assert _sweep(launcher) == []
            assert _deletions(connect, name) == [NEVER]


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


# --- sy-r4-source-gap-release: log bytes provably gone at the source ---------------------------
# The item's end (`collect_all`, what the merged record step calls) on the strict Kubernetes fake,
# with the kernel's log collector wired as the runtime wires it (`log_drained`: a final read).

GONE = "unable to retrieve container logs for containerd://"
FILE_GONE = "failed to try resolving symlinks in path "


def _gaps(connect: Any) -> list[tuple[str, str, str]]:
    """The item's source-gap records as getItemLog lists them: (job, container, reason)."""
    from tests.test_lane_worker import TENANT

    with connect() as conn:
        dispatch = conn.execute(
            "SELECT max(dispatch) FROM sortyard.job_log WHERE item_id = 'ITEM-1'"
        ).fetchone()[0]
    reply = _item_log(connect, TENANT, dispatch)
    return [(g["job"], g["container"], g["reason"]) for g in reply.get("source_gaps", [])]


def _item_log(connect: Any, tenant: str, dispatch: int | None) -> dict[str, Any]:
    """getItemLog's answer for ITEM-1's dispatch, from the API's handler on the database."""
    import types

    from sortyard.api.handlers import get_item_log

    with connect() as conn:
        req = types.SimpleNamespace(
            conn=conn,
            principal=types.SimpleNamespace(project_id=None),
            workspace_id=tenant,
            params={"workspace_id": tenant, "item_id": "ITEM-1"},
            query={} if dispatch is None else {"dispatch": str(dispatch)},
        )
        return dict(get_item_log(req).body)  # type: ignore[arg-type]


def _ended_killed(w: Any, name: str, *, oom: str = "agent") -> str:
    """The Job's pod ran, its agent container was OOMKilled (exit 137) and push died with it,
    and the Job failed at its deadline: its pod, held until collected, is final. Its pod."""
    w.cluster.write(name, "agent", "working\n")
    w.cluster.finish(name, "", exit_code=137, exits={"agent": 137}, condition=False)
    w.cluster.fail(name)
    pod = w.cluster._pod_of(name)
    for made in pod["status"]["containerStatuses"]:
        if made["name"] == oom:
            made["state"]["terminated"]["reason"] = "OOMKilled"
    return str(pod["metadata"]["name"])


def _with_item(connect: Any) -> None:
    from tests.test_lane_worker import TENANT

    with connect() as conn:
        conn.execute(
            "INSERT INTO sortyard.item (workspace_id, id, project_id, title, risk_tier)"
            " VALUES (%s, 'ITEM-1', 'proj-a', 't', 'medium')",
            [TENANT],
        )


@pytest.mark.parametrize("answer", ["body", "status"])
@requires_postgres
def test_source_gap_case_1_an_oomkilled_job_whose_logs_are_unretrievable_is_released(
    answer: str,
) -> None:
    """CASE 1 (the 2026-12-19 case): the agent container was OOMKilled, push died with it, the
    Job failed at its deadline, and the kubelet answers 'unable to retrieve container logs' for
    the agent and, for every other container, that its own log file is missing (as its answer's
    body, or as a 400 status). The item's end releases the Job, and a source-gap record is
    written for each container, with the evidence read: the agent's `killed` (its own terminated
    state), the rest `source-gone` (each one's own log file named missing). It survives (read
    back from the database by a fresh read, CASE 4), getItemLog lists it with the item's log,
    and the log ends incomplete, never whole."""
    from tests import kernel_db
    from tests.test_two_party_audit_runs import _with_collector

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            _with_item(connect)
            collector = _with_collector(connect, launcher)
            name = _launched(w, launcher, stay)
            pod = _ended_killed(w, name)
            spec = w.cluster.get("pod", pod)["spec"]
            every = [c["name"] for c in [*spec.get("initContainers", ()), *spec["containers"]]]
            w.cluster.gone_at_source.add((pod, "agent"))
            w.cluster.files_gone |= {(pod, c) for c in every if c != "agent"}
            w.cluster.gone_as_status = answer == "status"
            assert _sweep(launcher) == []
            assert w.cluster.names("job") == []
            assert sorted(_gaps(connect)) == sorted(
                (name, c, "killed" if c == "agent" else "source-gone") for c in every
            )
            with connect() as conn:
                said = conn.execute(
                    "SELECT DISTINCT evidence FROM sortyard.job_source_gap"
                ).fetchall()
            assert {
                next(k for k in (GONE, FILE_GONE) if str(r[0]).startswith(k)) for r in said
            } == {
                GONE,
                FILE_GONE,
            }
            assert _sweep(launcher) == []  # a sweep after it records nothing more
            assert len(_gaps(connect)) == len(every)
            from tests.test_lane_worker import TENANT

            collector.collect(TENANT, "ITEM-1", 1, stay_open=False)
            reply = _item_log(connect, TENANT, 1)
            assert (reply["complete"], reply["incomplete"]) == (False, True), reply
            assert len(reply["source_gaps"]) == len(every)


@requires_postgres
def test_source_gap_unproven_answers_keep_the_job() -> None:
    """R4: 'unable to retrieve container logs' is what the kubelet answers for any failed
    runtime lookup (an outage too), and `ContainerStatusUnknown` with exit 137 is what it makes
    up when it has no status: neither proves a byte lost. With no kill Kubernetes shows, the
    Job is kept, no gap is written; once the runtime answers again, its log is read and the Job
    released with no gap. A read refused for no stated reason is no proof either, even of an
    OOMKilled container: kept."""
    from tests import kernel_db
    from tests.test_two_party_audit_runs import _kept_lines, _with_collector

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            _with_item(connect)
            _with_collector(connect, launcher)
            name = _launched(w, launcher, stay)
            pod = _ended_killed(w, name)
            for made in w.cluster._pod_of(name)["status"]["containerStatuses"]:
                if made["name"] == "agent":
                    made["state"]["terminated"]["reason"] = "ContainerStatusUnknown"
            w.cluster.gone_at_source.add((pod, "agent"))
            assert _sweep(launcher) == [name]
            assert w.cluster.names("job") == [name] and _gaps(connect) == []
            w.cluster.gone_at_source.clear()
            assert _sweep(launcher) == []
            assert _gaps(connect) == [] and ("agent", "working") in _kept_lines(connect, 1)
    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            _with_item(connect)
            _with_collector(connect, launcher)
            name = _launched(w, launcher, stay)
            pod = _ended_killed(w, name)
            w.cluster.unreadable.add((pod, "agent"))
            assert _sweep(launcher) == [name]
            assert w.cluster.names("job") == [name] and _gaps(connect) == []
    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            # The agent OOMKilled and its log gone; push (exit 137, reason Error: no kill shown
            # of it) answered 'unable to retrieve', which a transient lookup failure answers
            # too: no proof for push itself, so no gap for it, and the Job is kept. Another
            # container's log file named missing is no proof for push either.
            _with_item(connect)
            _with_collector(connect, launcher)
            name = _launched(w, launcher, stay)
            pod = _ended_killed(w, name)
            w.cluster.write(name, "push", "pushed\n")
            w.cluster.gone_at_source |= {(pod, "agent"), (pod, "push")}
            assert _sweep(launcher) == [name]
            assert w.cluster.names("job") == [name] and _gaps(connect) == []
            w.cluster.gone_at_source.discard((pod, "push"))
            assert _sweep(launcher) == []
            assert ("push", "pushed") in _kept_lines(connect, 1)
            assert [g[1:] for g in _gaps(connect)] == [("agent", "killed")]


@requires_postgres
def test_source_gap_case_2_readable_logs_never_make_a_gap() -> None:
    """CASE 2: the OOMKilled agent's log is readable but not yet in the kept log (its first
    read refused, the fresh read answering bytes): the Job is kept, with no gap, and collection
    goes on; the next look reads it whole and releases the Job, with no gap. A container whose
    read is refused with no evidence that its log is gone keeps the Job likewise."""
    from tests import kernel_db
    from tests.test_two_party_audit_runs import _kept_lines, _with_collector

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            _with_item(connect)
            _with_collector(connect, launcher)
            name = _launched(w, launcher, stay)
            pod = _ended_killed(w, name)
            w.cluster.refused_reads[(pod, "agent")] = 1  # the final read refused; then read
            assert _sweep(launcher) == [name]
            assert w.cluster.names("job") == [name] and _gaps(connect) == []
            # What the fresh read gave is kept at once, while it is there (R4).
            assert ("agent", "working") in _kept_lines(connect, 1)
            assert _sweep(launcher) == []
            assert w.cluster.names("job") == [] and _gaps(connect) == []
            assert ("agent", "working") in _kept_lines(connect, 1)
    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            _with_item(connect)
            _with_collector(connect, launcher)
            name = _launched(w, launcher, stay)
            pod = _ended_killed(w, name)
            w.cluster.unreadable.add((pod, "push"))  # exit 137, reason Error: no kill reason
            assert _sweep(launcher) == [name]
            assert _sweep(launcher) == [name]
            assert w.cluster.names("job") == [name] and _gaps(connect) == []
            w.cluster.unreadable.clear()
            assert _sweep(launcher) == []
            assert w.cluster.names("job") == [] and _gaps(connect) == []
            assert ("agent", "working") in _kept_lines(connect, 1)


@requires_postgres
def test_source_gap_the_final_read_reaches_the_end_of_a_log_past_the_read_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4: the read before release is unbounded, to end-of-file: a killed container's log
    longer than a collector read's byte cap is kept to its last line before the Job goes."""
    from sortyard.lane import joblog
    from tests import kernel_db
    from tests.test_two_party_audit_runs import _kept_lines, _with_collector

    monkeypatch.setattr(joblog, "READ_CAP", 64)
    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            _with_item(connect)
            _with_collector(connect, launcher)
            name = _launched(w, launcher, stay)
            w.cluster.write(name, "agent", "".join(f"line {n} of a long log\n" for n in range(40)))
            _ended_killed(w, name)
            assert _sweep(launcher) == []
            kept = [text for container, text in _kept_lines(connect, 1) if container == "agent"]
            assert "line 39 of a long log" in kept and "working" in kept, kept


@requires_postgres
def test_source_gap_a_capped_read_never_keeps_a_cut_line_as_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4: the background collector's read of an ended Job is read to end-of-file: a last line
    its container never ended, longer than a capped read's bytes, is kept whole, never a
    fragment a cap cut (whose cursor would let the release's read skip the line)."""
    from sortyard.kernel.store import JobLogs
    from sortyard.lane import joblog
    from tests import kernel_db
    from tests.test_lane_worker import TENANT
    from tests.test_two_party_audit_runs import _kept_lines, _with_collector

    monkeypatch.setattr(joblog, "READ_CAP", 64)
    whole = "a last line never ended " + "x" * 200
    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            _with_item(connect)
            collector = _with_collector(connect, launcher)
            name = _launched(w, launcher, stay)
            w.cluster.write(name, "agent", whole)
            _ended_killed(w, name)
            JobLogs(connect).open(TENANT, "ITEM-1", 1)
            assert collector.collect(TENANT, "ITEM-1", 1, stay_open=True) > 0
            assert _sweep(launcher) == []
            kept = [text for container, text in _kept_lines(connect, 1) if container == "agent"]
            assert any(whole in text for text in kept), kept
            assert not any(text and text in whole and text != whole for text in kept), kept


@requires_postgres
def test_source_gap_a_gap_found_after_the_log_was_sealed_marks_it_incomplete() -> None:
    """CASE 4 / R4: a dispatch's log the collector sealed whole, whose Job's logs are then
    found gone at the source, keeps its source-gap record and is listed incomplete, never
    whole."""
    from sortyard.kernel.store import JobLogs
    from tests import kernel_db
    from tests.test_lane_worker import TENANT
    from tests.test_two_party_audit_runs import _with_collector

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            _with_item(connect)
            collector = _with_collector(connect, launcher)
            name = _launched(w, launcher, stay)
            pod = _ended_killed(w, name)
            JobLogs(connect).open(TENANT, "ITEM-1", 1)
            collector.collect(TENANT, "ITEM-1", 1, stay_open=False)
            assert _item_log(connect, TENANT, 1)["complete"] is True
            spec = w.cluster.get("pod", pod)["spec"]
            every = [c["name"] for c in [*spec.get("initContainers", ()), *spec["containers"]]]
            w.cluster.gone_at_source.add((pod, "agent"))
            w.cluster.files_gone |= {(pod, c) for c in every if c != "agent"}
            assert _sweep(launcher) == []
            reply = _item_log(connect, TENANT, 1)
            assert (reply["complete"], reply["incomplete"]) == (False, True), reply
            assert len(reply["source_gaps"]) == len(every)


@requires_postgres
def test_source_gap_bytes_a_fresh_read_gave_survive_the_log_going_after_it() -> None:
    """R4: the final read is refused, the fresh read answers the agent's bytes, and the log is
    gone before the next look: what the fresh read gave was kept at once, so the Job released
    with its gap loses none of it."""
    from tests import kernel_db
    from tests.test_two_party_audit_runs import _kept_lines, _with_collector

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            _with_item(connect)
            _with_collector(connect, launcher)
            name = _launched(w, launcher, stay)
            pod = _ended_killed(w, name)
            w.cluster.refused_reads[(pod, "agent")] = 1
            assert _sweep(launcher) == [name]
            w.cluster.gone_at_source.add((pod, "agent"))
            assert _sweep(launcher) == []
            assert w.cluster.names("job") == []
            assert ("agent", "working") in _kept_lines(connect, 1)
            assert [g[1:] for g in _gaps(connect)] == [("agent", "killed")]


@pytest.mark.parametrize("gone", [False, True])
@requires_postgres
def test_source_gap_a_killed_review_is_released_only_once_its_result_is_answered(
    gone: bool,
) -> None:
    """R9 before R4's release: a review Job whose result container was OOMKilled, its stay
    left with no outcome recorded (it ran past its limit, say), is kept by every sweep, its
    logs readable or gone; once its stay is left by its observed outcome on the item's record
    (`Items.stay_answered`: the result, or result-unreadable), the sweep releases it."""
    from sortyard.kernel.store import Items
    from tests import kernel_db
    from tests.test_two_party_audit_runs import _with_collector

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            _with_item(connect)
            _with_collector(connect, launcher)
            name = _launched(w, launcher, stay, stage="review")
            pod = _ended_killed(w, name, oom="push")
            if gone:
                spec = w.cluster.get("pod", pod)["spec"]
                every = [c["name"] for c in [*spec.get("initContainers", ()), *spec["containers"]]]
                w.cluster.gone_at_source.add((pod, "push"))
                w.cluster.files_gone |= {(pod, c) for c in every if c != "push"}
            launcher._answered = None  # no record read: kept
            assert _sweep(launcher) == [name]
            launcher._answered = Items(connect).stay_answered  # no run left by its outcome
            assert _sweep(launcher) == [name]
            assert _sweep(launcher) == [name]
            # Collection first (R4), then the decision (R9): its log read to its end, or its
            # gap proven and recorded, while the Job is kept for the answer.
            assert w.cluster.names("job") == [name] and bool(_gaps(connect)) is gone
            launcher._answered = lambda tenant, item, dispatch: dispatch == 1
            assert _sweep(launcher) == []
            assert w.cluster.names("job") == []
            assert bool(_gaps(connect)) is gone


@requires_postgres
def test_source_gap_a_log_unread_when_its_job_ended_stays_open_for_its_lines() -> None:
    """R4: the background collector never seals a dispatch's log on a container whose read was
    refused while its Job is there: once that log reads again, its lines are kept, and the Job
    released with no gap."""
    from sortyard.kernel.store import JobLogs
    from tests import kernel_db
    from tests.test_lane_worker import TENANT
    from tests.test_two_party_audit_runs import _kept_lines, _with_collector

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            _with_item(connect)
            collector = _with_collector(connect, launcher)
            name = _launched(w, launcher, stay)
            pod = _ended_killed(w, name)
            w.cluster.unreadable.add((pod, "agent"))
            JobLogs(connect).open(TENANT, "ITEM-1", 1)
            assert not JobLogs(connect).state(TENANT, "ITEM-1", 1).done
            collector.collect(TENANT, "ITEM-1", 1, stay_open=False)
            collector.collect(TENANT, "ITEM-1", 1, stay_open=False)
            assert not JobLogs(connect).state(TENANT, "ITEM-1", 1).done
            w.cluster.unreadable.clear()
            assert _sweep(launcher) == []
            assert ("agent", "working") in _kept_lines(connect, 1)
            collector.collect(TENANT, "ITEM-1", 1, stay_open=False)
            reply = _item_log(connect, TENANT, 1)
            assert (reply["complete"], reply["source_gaps"]) == (True, []), reply


@requires_postgres
def test_source_gap_case_1_flow_the_merged_item_records_its_end(tmp_path: pathlib.Path) -> None:
    """CASE 1, as a user flow through the kernel service: an item is admitted, and its build
    Job's containers' logs become unretrievable at the source once its pod ended (the kubelet
    answers 'unable to retrieve container logs'), its agent OOMKilled. The item still merges:
    its end releases the Job with a source-gap record per container instead of keeping it (and
    the slot) forever."""
    import asyncio

    from sortyard.kernel.store import JobLogs
    from tests.runtime_harness import Service, drive, world

    async def run() -> None:
        actions = {"build": "commit:feature.txt", "fix": "commit:fix.txt", "review": "review"}
        async with world(tmp_path, adopted=None, actions=actions) as w:
            built: list[str] = []

            def gone(brief: Any, text: str, status: int, agent: Any) -> Any:
                if brief["mode"] == "build":
                    built.extend(
                        name
                        for name in w.cluster.names("job")
                        if json.loads(w.cluster.get("configmap", name)["data"][BRIEF_KEY])["mode"]
                        == "build"
                    )
                return text, status, agent

            def lost() -> None:  # once the build's pod ended: its logs are gone at the source
                for name in built:
                    with contextlib.suppress(KeyError, StopIteration):
                        pod = w.cluster._pod_of(name)
                        spec = pod["spec"]
                        for made in [*spec.get("initContainers", ()), *spec["containers"]]:
                            at = (pod["metadata"]["name"], made["name"])
                            if made["name"] == "agent":  # unretrievable, its own kill shown
                                w.cluster.gone_at_source.add(at)
                            else:  # each one's own log file named missing
                                w.cluster.files_gone.add(at)
                        for made in pod["status"].get("containerStatuses") or ():
                            ended = made["state"].get("terminated")
                            if made["name"] == "agent" and ended is not None:
                                ended["reason"] = "OOMKilled"  # the 2026-12-19 case

            w.ends = gone
            w.cluster.gone_as_status = True
            admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add feature")
            assert admitted.status == 201, admitted.body
            service = Service(w)
            try:

                def ended() -> bool:
                    lost()
                    return w.states().get("ITEM-1") in {"merged", "escalated", "withdrawn"}

                await drive(w, service, ended, "ITEM-1 ended")
            finally:
                await service.kill()
            assert w.path("ITEM-1")[-1] == "merged", w.path("ITEM-1")
            assert built
            gaps = [
                gap
                for tenant in {"ws-1", *_tenants(w.connect)}
                for gap in JobLogs(w.connect).source_gaps(tenant, "ITEM-1")
            ]
            assert {gap["job"] for gap in gaps} == set(built), gaps
            assert {gap["container"] for gap in gaps if gap["reason"] == "killed"} == {"agent"}, (
                gaps
            )
            assert not any(name in w.cluster.names("job") for name in built)

    asyncio.run(run())


def _tenants(connect: Any) -> set[str]:
    with connect() as conn:
        return {
            str(row[0]) for row in conn.execute("SELECT DISTINCT workspace_id FROM sortyard.item")
        }


@requires_postgres
def test_source_gap_case_3_a_killed_review_with_no_digest_goes_to_a_person(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 3, as a user flow through the kernel service: the review Job's result container is
    OOMKilled (exit 137) and the Job fails with no result in its message and none named by
    digest. The review's result fell in the gap: the item goes to a person as result-unreadable
    (R9, person-only), never by the table's failure route (owner-failed), and never merges."""
    import asyncio

    from sortyard.kernel import policy as policies
    from tests.runtime_harness import Service, drive, world

    async def run() -> None:
        actions = {"build": "commit:feature.txt", "fix": "commit:fix.txt", "review": "review"}
        async with world(tmp_path, adopted=None, actions=actions) as w:
            killed: list[str] = []
            # What the item's record held when the killed review's Job was deleted, if it was.
            at_release: list[list[Any]] = []

            def released() -> None:
                at_release.append(
                    [
                        (e["transition"].get("from"), e["facts"].get("outcome"))
                        for e in w.timeline("ITEM-1")
                    ]
                )

            def kill(brief: Any, text: str, status: int, agent: Any) -> Any:
                if brief["mode"] == "review" and not killed:
                    killed.append(brief["item"])
                    w.cluster.oom_killed = {"push"}  # its result container, exit 137
                    # Its logs truly unreadable: push's unretrievable (its own kill shown), each
                    # other container's own log file gone. No result can be read from them.
                    for name in w.cluster.names("job"):
                        made = json.loads(w.cluster.get("configmap", name)["data"][BRIEF_KEY])
                        if made["mode"] != "review":
                            continue
                        pod = w.cluster._pod_of(name)
                        spec = pod["spec"]
                        for c in [*spec.get("initContainers", ()), *spec["containers"]]:
                            at = (pod["metadata"]["name"], c["name"])
                            (
                                w.cluster.gone_at_source
                                if c["name"] == "push"
                                else w.cluster.files_gone
                            ).add(at)
                        w.cluster.before[("DELETE", f"/jobs/{name}")] = released
                        killed.append(name)
                    return "", 137, {}
                w.cluster.oom_killed = set()
                return text, status, agent

            w.ends = kill
            admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add feature")
            assert admitted.status == 201, admitted.body
            service = Service(w)
            try:

                def ended() -> bool:
                    return bool(killed) and w.states().get("ITEM-1") not in {
                        "reviewing",
                        "building",
                        "queued",
                        None,
                    }

                await drive(w, service, ended, "ITEM-1 left reviewing")
            finally:
                await service.kill()
            path = w.path("ITEM-1")
            assert "merging" not in path and "merged" not in path, path
            timeline = w.timeline("ITEM-1")
            (left,) = [e for e in timeline if e["transition"].get("from") == "reviewing"][:1]
            assert left["transition"]["name"] != "owner-failed", left
            # The person's outcome (R9): result-unreadable, which no table answers, to decision.
            # (Its PERSON_ONLY_MARK rides in the outcome's detail, which the timeline does not
            # keep; the outcome's name is what it records.)
            assert left["facts"]["outcome"] in policies.PERSON_ONLY, left
            assert left["transition"]["to"] == "decision", left
            assert len(killed) == 2, killed  # the review's Job, its logs made unreadable
            # Released, if at all, only once the person's outcome was on the item's record (R9).
            for record in at_release:
                assert ("reviewing", left["facts"]["outcome"]) in record, record

    asyncio.run(run())


def _wire_disposition(connect: Any, launcher: Any) -> None:
    """The sweep's own answer to a review result no stay answered, wired as the runtime wires
    it (`JobLogs.review_disposition`, `JobLogs.review_disposed`)."""
    from sortyard.kernel.store import Items, JobLogs

    launcher._answered = Items(connect).stay_answered
    launcher._disposition = JobLogs(connect).review_disposition
    launcher._dispose = JobLogs(connect).review_disposed


@pytest.mark.parametrize("how", ["killed", "failed-digest-unresolved"])
@requires_postgres
def test_source_gap_a_sweep_answers_a_review_its_expired_stay_never_did(how: str) -> None:
    """R9 before R4's release, when a sweep first sees the review Job final after its stay
    ended at its limit (no observation answered it): the sweep runs the same recovery as the
    observation and records its answer before the Job goes. Its result container OOMKilled
    with no digest, or the Job failed (no kill) with a message naming a whole result by a digest
    the kept log cannot match: both are recorded result-unreadable, an open ask for a person,
    and the Job is released, never kept for ever and never deleted with its digest
    unresolved. A sweep whose record cannot be written keeps the Job."""
    from sortyard.kernel import asks
    from tests import kernel_db
    from tests.test_lane_worker import TENANT
    from tests.test_two_party_audit_runs import _with_collector

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            _with_item(connect)
            _with_collector(connect, launcher)
            name = _launched(w, launcher, stay, stage="review")
            if how == "killed":
                _ended_killed(w, name, oom="push")
            else:
                full = {"head": "a" * 40, "full": {"sha256": "0" * 64, "findings": 3}}
                w.cluster.write(name, "push", "reviewing\n")
                w.cluster.finish(name, json.dumps(full), exit_code=1, exits={"push": 1})
                w.cluster.fail(name)
            _wire_disposition(connect, launcher)

            def refused(*_: Any) -> None:
                raise RuntimeError("the database is away")

            launcher._dispose = refused  # not recorded: kept, never deleted unanswered
            assert _sweep(launcher) == [name]
            assert w.cluster.names("job") == [name]
            _wire_disposition(connect, launcher)
            assert _sweep(launcher) == []  # answered by the sweep, then released
            assert w.cluster.names("job") == []
            with connect() as conn:
                rows = conn.execute(
                    "SELECT dispatch, job, outcome, detail FROM sortyard.job_review_disposition"
                ).fetchall()
                open_asks = asks.open_asks(conn, TENANT, "proj-a")
            assert [(r[0], r[1], r[2]) for r in rows] == [(1, name, "result-unreadable")]
            assert rows[0][3]["reason"]
            assert [(a["item_id"], a["cause"]) for a in open_asks] == [
                ("ITEM-1", "result-unreadable")
            ]


@requires_postgres
def test_source_gap_a_fresh_read_kept_whole_past_a_cursor_another_collector_moved() -> None:
    """R4: the fresh read gives the agent's whole log; between reading the kept cursor and
    keeping it, another collector keeps only a prefix (the cursor moves). The keep refused at
    the stale cursor is retried from the moved one with the bytes already read, so the kept
    cursor reaches their end: the log disappearing after it loses none of them."""
    from sortyard.kernel.store import JobLogs
    from tests import kernel_db
    from tests.test_two_party_audit_runs import _kept_lines, _with_collector

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            _with_item(connect)
            collector = _with_collector(connect, launcher)
            name = _launched(w, launcher, stay)
            w.cluster.write(name, "agent", "one\ntwo\nthree\n")
            pod = _ended_killed(w, name)
            w.cluster.refused_reads[(pod, "agent")] = 1
            logs: JobLogs = collector._logs
            original = logs.keep
            raced: list[int] = []

            def racing(*args: Any, original: Any = original, raced: list[int] = raced) -> int:
                container, lines = args[4], args[6]
                if container == "agent" and not raced:  # another collector keeps a prefix
                    first = lines[:1]
                    raced.append(original(*args[:6], first, (first[0][0], 1)))
                return int(original(*args))

            logs.keep = racing  # type: ignore[method-assign,assignment]
            assert _sweep(launcher) == [name]
            assert raced == [1]
            w.cluster.gone_at_source.add((pod, "agent"))
            assert _sweep(launcher) == []
            kept = _kept_lines(connect, 1)
            for line in ("working", "one", "two", "three"):
                assert ("agent", line) in kept, (line, kept)


def _wire_full_log(connect: Any, launcher: Any, collector: Any) -> list[int]:
    """The review's whole-result reader, wired as the runtime wires it (`full_log`: the kept
    log brought up to the Job's end first, then read back). The list it returns, given a count,
    makes that many reads fail first (a transient database refusal)."""
    from sortyard.kernel.store import JobLogs, read_log

    fail: list[int] = []

    def full_log(tenant: str, item: str, dispatch: int, job: str) -> list[tuple[str, str]]:
        if fail and fail[0] > 0:
            fail[0] -= 1
            raise RuntimeError("the database is away")
        JobLogs(connect).open(tenant, item, dispatch)
        collector.collect(tenant, item, dispatch, stay_open=True)
        lines: list[tuple[str, str]] = []
        after = 0
        with connect() as conn:
            while page := read_log(conn, tenant, item, dispatch, after).lines:
                lines += [(str(line["container"]), str(line["text"])) for line in page]
                after = int(page[-1]["seq"])
        return lines

    launcher._full_log = full_log
    return fail


def _dispositions(connect: Any) -> list[tuple[str, str]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT job, outcome FROM sortyard.job_review_disposition ORDER BY job"
        ).fetchall()
    return [(str(r[0]), str(r[1])) for r in rows]


@pytest.mark.parametrize("order", ["read-refused-first", "reader-failed-first"])
@requires_postgres
def test_source_gap_a_sweep_decides_a_review_only_after_its_final_read(order: str) -> None:
    """R9 after R4, both orders: a failed review Job whose message names its whole result by a
    digest its push log holds, its stay ended at its limit. The sweep's first look meets a
    transient refusal (the push log's read refused, its fresh read giving the bytes; or the
    result reader failing): it records nothing and keeps the Job. Never result-unreadable on
    that: the next look, its collection finished, reads the result back whole by its digest,
    records it recovered and releases the Job."""
    from sortyard.services.worker import FULL_MARKER, canonical, full_digest, full_line
    from tests import kernel_db
    from tests.test_two_party_audit_runs import _with_collector

    whole = {
        "outcome": "findings",
        "head": "a" * 40,
        "finding": "k1",
        "findings": [{"key": "k1", "kind": "correctness", "text": "a bug", "file": "a.py"}],
    }
    assert canonical(whole)
    full = {"head": "a" * 40, "full": {"sha256": full_digest(whole), "findings": 1}}
    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            _with_item(connect)
            collector = _with_collector(connect, launcher)
            name = _launched(w, launcher, stay, stage="review")
            w.cluster.write(name, "push", FULL_MARKER + full_line(whole) + "\n")
            w.cluster.finish(name, json.dumps(full), exit_code=1, exits={"push": 1})
            w.cluster.fail(name)
            pod = w.cluster._pod_of(name)["metadata"]["name"]
            _wire_disposition(connect, launcher)
            fail = _wire_full_log(connect, launcher, collector)
            if order == "read-refused-first":
                w.cluster.refused_reads[(pod, "push")] = 1
            else:
                fail.append(1)
            assert _sweep(launcher) == [name]
            assert w.cluster.names("job") == [name]
            assert _dispositions(connect) == []  # nothing decided on a read cut short
            assert _sweep(launcher) == []
            assert w.cluster.names("job") == []
            assert _dispositions(connect) == [(name, "recovered")]


@requires_postgres
def test_source_gap_a_failed_review_with_no_digest_and_a_gone_log_goes_to_a_person() -> None:
    """R9: a review Job that failed with no kill shown, its message naming no digest, and its
    logs proven gone at the source (each container's own log file missing), its stay ended at
    its limit: its result is unresolved. The sweep records it result-unreadable, an open ask for
    a person, before the Job goes; never released with nothing answered."""
    from sortyard.kernel import asks
    from tests import kernel_db
    from tests.test_lane_worker import TENANT
    from tests.test_two_party_audit_runs import _with_collector

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            _with_item(connect)
            _with_collector(connect, launcher)
            name = _launched(w, launcher, stay, stage="review")
            w.cluster.write(name, "push", "reviewing\n")
            w.cluster.finish(name, "", exit_code=1, exits={"push": 1})
            w.cluster.fail(name)
            pod = w.cluster._pod_of(name)
            spec = pod["spec"]
            every = [c["name"] for c in [*spec.get("initContainers", ()), *spec["containers"]]]
            w.cluster.files_gone |= {(pod["metadata"]["name"], c) for c in every}
            _wire_disposition(connect, launcher)
            assert _sweep(launcher) == []
            assert w.cluster.names("job") == []
            assert _dispositions(connect) == [(name, "result-unreadable")]
            with connect() as conn:
                open_asks = asks.open_asks(conn, TENANT, "proj-a")
            assert [(a["item_id"], a["cause"]) for a in open_asks] == [
                ("ITEM-1", "result-unreadable")
            ]


@pytest.mark.parametrize("order", ["sealed-before-the-read", "sealed-during-the-read"])
@requires_postgres
def test_source_gap_fresh_bytes_a_sealed_log_refused_are_kept_before_release(order: str) -> None:
    """R4, both orders: an older collector sealed the dispatch's log (before this sweep read
    its cursor, or between that and the keep) while the agent's final read was refused, and
    the fresh read gives the agent's bytes. The sealed log takes them (opened again), the kept
    cursor reaches their end, and only then, the source gone, does the gap release the Job:
    none of what was readable is lost."""
    from sortyard.kernel.store import JobLogs
    from tests import kernel_db
    from tests.test_lane_worker import TENANT
    from tests.test_two_party_audit_runs import _kept_lines, _with_collector

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            _with_item(connect)
            collector = _with_collector(connect, launcher)
            name = _launched(w, launcher, stay)
            w.cluster.write(name, "agent", "one\ntwo\nthree\n")
            pod = _ended_killed(w, name)
            w.cluster.refused_reads[(pod, "agent")] = 1
            logs: JobLogs = collector._logs
            JobLogs(connect).open(TENANT, "ITEM-1", 1)
            if order == "sealed-before-the-read":
                logs.end(TENANT, "ITEM-1", 1, incomplete=True)
            else:
                original = logs.keep
                sealed: list[bool] = []

                def sealing(
                    *args: Any,
                    original: Any = original,
                    sealed: list[bool] = sealed,
                    logs: JobLogs = logs,
                ) -> int:
                    if args[4] == "agent" and not sealed:  # an older collector seals it now
                        sealed.append(True)
                        logs.end(TENANT, "ITEM-1", 1, incomplete=True)
                    return int(original(*args))

                logs.keep = sealing  # type: ignore[method-assign,assignment]
            assert _sweep(launcher) == [name]
            for line in ("working", "one", "two", "three"):
                assert ("agent", line) in _kept_lines(connect, 1), line
            w.cluster.gone_at_source.add((pod, "agent"))
            assert _sweep(launcher) == []
            assert w.cluster.names("job") == []
            kept = _kept_lines(connect, 1)
            for line in ("working", "one", "two", "three"):
                assert ("agent", line) in kept, (line, kept)
            collector.collect(TENANT, "ITEM-1", 1, stay_open=False)
            reply = _item_log(connect, TENANT, 1)
            assert (reply["complete"], reply["incomplete"]) == (False, True), reply
