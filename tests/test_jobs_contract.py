"""Acceptance (SY-V3-WORKER-LAUNCHER): the jobs port and its fake are held to Kubernetes.

The real client (`KubeJobs`) talks over real HTTP to the fake API server in this process
(`tests/fake_jobs.py`). The fake refuses what the vendored Kubernetes OpenAPI fragment does not
document, and these tests check every exchange again from outside: each request is a documented
operation and each response matches the schema Kubernetes publishes for it.
"""

from __future__ import annotations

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
        # The first launch dies after the Job exists: the secret is refused, and the brief,
        # published last (the start gate), is never sent.
        cluster.refuse[("POST", "secret")] = 403
        with pytest.raises(JobsError) as refused:
            jobs.launch(job("sy-one-1"), brief='{"n":1}', token=token, stamp="100")
        assert minted[0] not in str(refused.value) and "403" in str(refused.value)
        assert cluster.names("job") == ["sy-one-1"] and "sy-one-1" not in cluster.names("secret")
        assert cluster.unstartable("sy-one-1") == ["configmap sy-one-1", "secret sy-one-1"]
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


# sy-launch-path-hardening, outcome (1): a Job's bootstrap (its UID read, its brief mount and
# secret published) happens under the hold of the exact open stay, on its first launch and on
# every retry. A stay that closes before the mount is published leaves the Job unstarted, and the
# item's release collects it as never-started, with its audit record.


def _closing(w: Any, launcher: Any) -> list[bool]:
    """The stay of dispatch 1 as the kernel reads it, open until the test closes it."""
    from tests.test_lane_worker import TENANT

    open_now = [True]

    def current(tenant: str, item: str, dispatch: int) -> bool:
        return open_now[0] and (tenant, item, dispatch) == (TENANT, "ITEM-1", 1)

    launcher._current = current
    return open_now


def _close_at_the_job_create(w: Any, open_now: list[bool]) -> None:
    """The stay closes once the launcher has asked for it and made the Job: before the Job's
    UID is read back and its brief mount published."""

    def close() -> None:
        open_now[0] = False

    w.cluster.before[("POST", "/jobs")] = close


def _unpublished(w: Any, name: str) -> None:
    assert w.cluster.names("job") == [name]
    assert name not in w.cluster.names("configmap")  # no brief mount: its pod never starts
    assert name not in w.cluster.names("secret")  # and no token was handed to it


@requires_postgres
def test_launch_path_case_1_a_stay_closing_before_the_mount_is_published_starts_no_job() -> None:
    """CASE 1: the stay closes between the Job's UID verification and its brief mount's
    publication: the Job never starts (no brief, no token), and the release collects it as a
    Job whose pod never started, with its audit record."""
    from tests import kernel_db

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            open_now = _closing(w, launcher)
            _close_at_the_job_create(w, open_now)
            assert launcher.launch(stay(1)) is None
            name = job_name(*_ids(), 1)
            _unpublished(w, name)
            w.cluster.fail(name)  # never bound: it had nothing to start on
            assert _sweep(launcher) == []
            assert w.cluster.names("job") == []
            assert _deletions(connect, name) == [NEVER]


@requires_postgres
def test_launch_path_case_1_a_pod_bound_before_its_brief_was_published_is_never_started() -> None:
    """CASE 1, the pod bound to a node before the stay closed: Kubernetes may bind it before the
    brief exists, and with the brief never published no container of it starts. Its release
    reads it, bound and waiting, as never-started and records that."""
    from tests import kernel_db

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            open_now = _closing(w, launcher)
            _close_at_the_job_create(w, open_now)
            assert launcher.launch(stay(1)) is None
            name = job_name(*_ids(), 1)
            _unpublished(w, name)
            pod = w.cluster._pod_of(name)
            pod["spec"]["nodeName"] = "node-1"  # bound: the kubelet waits on the brief's mount
            pod["status"] = {"phase": "Pending"}
            assert _sweep(launcher) == []
            assert w.cluster.names("job") == []
            assert _deletions(connect, name) == [NEVER]


@requires_postgres
def test_launch_path_case_2_a_lost_publication_reply_retried_after_the_stay_closed_starts_nothing() -> (  # noqa: E501
    None
):
    """CASE 2: the brief's publication gets no reply; the engine retries the launch, and the
    stay closes as the retry goes on (after its look at the stay): the retry publishes nothing,
    so no Job starts, and the release collects it as never-started."""
    from sortyard.lane.jobs import JobsError
    from tests import kernel_db

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            open_now = _closing(w, launcher)
            name = job_name(*_ids(), 1)
            w.cluster.refuse_once[("POST", "configmap", name)] = 503
            with pytest.raises(JobsError):
                launcher.launch(stay(1))
            # The brief, published last, never landed: nothing of the Job can start.
            assert name not in w.cluster.names("configmap")
            _close_at_the_job_create(w, open_now)
            assert launcher.launch(stay(1)) is None
            _unpublished(w, name)
            assert launcher.launch(stay(1)) is None  # and any later retry: closed, nothing
            _unpublished(w, name)
            w.cluster.fail(name)
            assert _sweep(launcher) == []
            assert w.cluster.names("job") == []
            assert _deletions(connect, name) == [NEVER]


@pytest.mark.parametrize("at", ["/secrets", "/configmaps"])
@requires_postgres
def test_launch_path_case_1_a_hold_lost_while_publishing_withdraws_what_was_sent(at: str) -> None:
    """CASE 1, the hold lost on the way: the stay closes while the token (its Secret) or the
    brief (its ConfigMap, the start gate every container mounts, published last) is being
    sent. What was sent is withdrawn, so the Job holds no brief and no token, never starts, and
    its release collects it as never-started."""
    from tests import kernel_db

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            open_now = _closing(w, launcher)

            def close(flag: list[bool] = open_now) -> None:
                flag[0] = False

            w.cluster.before[("POST", at)] = close  # it lands, after the stay closed
            assert launcher.launch(stay(1)) is None
            name = job_name(*_ids(), 1)
            _unpublished(w, name)
            w.cluster.fail(name)
            assert _sweep(launcher) == []
            assert w.cluster.names("job") == []
            assert _deletions(connect, name) == [NEVER]


@pytest.mark.parametrize("lost", ["mint", "ask"])
def test_launch_path_case_1_a_hold_lost_while_minting_publishes_no_token(lost: str) -> None:
    """CASE 1 at the port (`Jobs.launch`): the hold is lost while the token is minted (its
    stay may close then), or asking it fails (the hold's connection gone): the token, the
    credential copy and the brief are never published."""
    with FakeCluster() as cluster:
        jobs = client(cluster)
        open_now = [True]

        def held() -> bool:
            if not open_now[0] and lost == "ask":
                raise OSError("the hold's connection is gone")
            return open_now[0]

        def minting() -> str:
            open_now[0] = False  # the stay closes while the token is minted
            return TOKEN

        jobs.launch(
            job("sy-mint-1"),
            brief="{}",
            token=minting,
            stamp="1",
            credential=lambda _: {"auth.json": b"{}"},
            held=held,
        )
        assert cluster.names("job") == ["sy-mint-1"]
        assert cluster.names("configmap") == []
        assert cluster.names("secret") == []


def _ids() -> tuple[str, str]:
    from tests.test_lane_worker import TENANT

    return TENANT, "ITEM-1"


@requires_postgres
def test_launch_path_case_4_a_log_without_its_end_marker_keeps_the_job_pending() -> None:
    """CASE 4, through the release: a Job whose containers ended, one of whose logs ends without
    its end marker (cut short), is not read as collected whole: it is kept, pending. Once the
    end marker is readable, the next sweep collects and deletes it."""
    from sortyard.lane.markers import start_line
    from tests import kernel_db
    from tests.test_lane_worker import result
    from tests.test_two_party_audit_runs import _item_row, _with_collector

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            _with_collector(connect, launcher)
            _item_row(connect)
            name = _launched(w, launcher, stay)
            # The agent printed (a container that printed nothing is complete-empty, below).
            w.cluster.write(name, "agent", start_line("agent", "0" * 16) + "\nworking\n")
            w.cluster.finish(name, result("built"))
            pod = w.cluster._pod_of(name)["metadata"]["name"]
            printed = w.cluster.printed[(pod, "agent")]
            end = printed.pop()  # the agent's stream, cut before its end marker
            # Not read as whole: the release keeps the Job (pending), to be read again.
            assert _sweep(launcher) == [name]
            assert w.cluster.names("job") == [name]
            printed.append(end)  # its end marker readable: whole
            assert _sweep(launcher) == []
            assert w.cluster.names("job") == []


@pytest.mark.parametrize("cut", ["rotated", "another-run", "another-result", "exited-empty"])
@requires_postgres
def test_launch_path_case_4_an_end_marker_alone_does_not_make_a_log_complete(cut: str) -> None:
    """CASE 4 (R4), what an end marker must prove: a log whose start marker was never read
    (its prefix rotated away), whose end marker is of another run (another nonce) or of
    another result than the container reported, or that is empty for a container that exited
    of itself and reported its result, is not complete: the Job is kept, pending, and its
    dispatch's log is not ended whole. Restored, the next sweep collects it."""
    from sortyard.lane import markers
    from sortyard.lane.jobs import RESULT_CONTAINER
    from tests import kernel_db
    from tests.test_lane_worker import result
    from tests.test_two_party_audit_runs import _item_row, _with_collector

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            _with_collector(connect, launcher)
            _item_row(connect)
            name = _launched(w, launcher, stay)
            step = RESULT_CONTAINER if cut == "another-result" else "agent"
            w.cluster.write(name, step, markers.start_line(step, "0" * 16) + "\nworking\n")
            w.cluster.finish(name, result("built"))
            pod = w.cluster._pod_of(name)["metadata"]["name"]
            printed = w.cluster.printed[(pod, step)]
            whole = list(printed)
            reported = whole[-1][1].split("sha256=")[0]
            if cut == "rotated":
                del printed[0]  # the start marker rotated away: the end marker survives alone
            elif cut == "another-run":
                printed[-1] = (printed[-1][0], markers.end_line(step, "1" * 16, "") + "\n")
            elif cut == "another-result":
                assert reported.startswith(markers.END)
                printed[-1] = (printed[-1][0], markers.end_line(step, "0" * 16, "x") + "\n")
            else:
                printed.clear()  # read empty, though the agent printed and ended of itself
            assert _sweep(launcher) == [name]  # kept: not collected
            assert w.cluster.names("job") == [name]
            printed[:] = whole  # the whole stream readable again
            assert _sweep(launcher) == []
            assert w.cluster.names("job") == []


def _self_notes(connect: Any) -> list[str]:
    """The lines the kernel itself kept on the item's dispatch logs (container `LOG_SELF`)."""
    from sortyard.kernel.store import LOG_SELF
    from tests.test_lane_worker import TENANT

    with connect() as conn:
        rows = conn.execute(
            "SELECT text FROM sortyard.job_log_line WHERE workspace_id = %s AND item_id = %s"
            " AND container = %s",
            [TENANT, "ITEM-1", LOG_SELF],
        ).fetchall()
    return [str(row[0]) for row in rows]


@pytest.mark.parametrize("case", ["empty", "started", "unreadable"])
@requires_postgres
def test_launch_path_case_4_a_job_killed_before_any_output_is_collected_complete_empty(
    case: str,
) -> None:
    """CASE 4 (lead decision 2026-12-20, R4): a Job killed at its deadline, its pod started on a
    node, before any container printed: each container's log is readable and empty, so nothing
    was lost. The release collects it complete-empty and records that each was killed before
    any output. A container that printed its start marker and no end marker is not complete
    (kept, pending); nor is one whose log cannot be read (kept, under the source-gap rule)."""
    from sortyard.lane.markers import start_line
    from tests import kernel_db
    from tests.test_two_party_audit_runs import _item_row, _with_collector

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            _with_collector(connect, launcher)
            _item_row(connect)
            name = _launched(w, launcher, stay)
            pod = w.cluster._pod_of(name)
            pod["spec"]["nodeName"] = "node-1"
            pod["status"] = {"phase": "Running"}
            pod_name = pod["metadata"]["name"]
            if case == "started":
                w.cluster.write(name, "agent", start_line("agent", "0" * 16) + "\n")
            w.cluster.fail(name)  # its deadline killed it
            if case == "unreadable":
                w.cluster.unreadable.add((pod_name, "agent"))
            if case == "empty":
                assert _sweep(launcher) == []
                assert w.cluster.names("job") == []
                notes = _self_notes(connect)
                assert any(f"{name}/{pod_name} agent: killed before any output" in n for n in notes)
            else:
                assert _sweep(launcher) == [name]  # kept: not collected
                assert w.cluster.names("job") == [name]
                assert not any(f"{pod_name} agent: killed" in n for n in _self_notes(connect))
