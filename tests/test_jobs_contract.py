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
    Uncollected,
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


def _relaunch(jobs: Any, name: str, still: Any = lambda: True) -> None:
    """A retried launch of the Job `name` (a lost reply's): the guarded launch path, the only
    one that publishes a Job."""
    jobs.launch(job(name), brief="{}", token=mint, stamp="1", still=still)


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
        long_name = {**good, "metadata": {**good["metadata"], "name": "x" * 64}}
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
        # A refused Job makes no brief: the brief is made after its Job, owned by it.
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
        # Made suspended and never published: it has no pod, and makes none.
        assert cluster.get("job", "sy-one-1")["spec"]["suspend"] is True
        assert not [pod for pod in cluster.names("pod") if pod.startswith("sy-one-1-")]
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
            # Recorded before the Job's delete is sent (`Jobs.delete`): a delete that fails
            # leaves the Job, released, and the next sweep records nothing more.
            assert _deletions(connect, name) == [NEVER]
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


# sy-launch-under-stay-hold: a Job is made suspended and published (let start) only under the
# hold of the exact open stay it is launched for, on its first launch and on every retry. The
# kernel's hold share-locks the item's row (`Items.holding_open`), so the workflow cannot close
# the stay inside it; here the hold is the test's, and the stay closes when the test says.


class _Stay:
    """The stay of dispatch 1, held as the kernel holds it: open until `close`."""

    def __init__(self) -> None:
        self.open = True

    def close(self) -> None:
        self.open = False

    def holding(self, tenant: str, item: str, dispatch: int) -> Any:
        import contextlib

        stay = self

        class Hold:
            def __init__(self) -> None:
                self._open = stay.open and dispatch == 1

            def __bool__(self) -> bool:
                return self._open

            def still(self) -> bool:
                return self._open and stay.open

        return contextlib.nullcontext(Hold())


def _pods(w: Any, name: str) -> list[str]:
    return [pod for pod in w.cluster.names("pod") if pod.startswith(f"{name}-")]


@requires_postgres
def test_case_1_a_stay_closed_between_uid_verification_and_publication_never_starts_its_job() -> (
    None
):
    """CASE 1: the stay closes after the Job was made and its uid read back (its brief written,
    owned by that uid) and before it is published: the Job never makes a pod, and the item's
    end releases it as a Job whose pod never started, with its audit record."""
    from sortyard.lane.worker import STAGE_LABEL
    from tests import kernel_db
    from tests.test_lane_worker import TENANT

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            held = _Stay()
            launcher._holding = held.holding
            name = job_name(TENANT, "ITEM-1", 1)
            w.cluster.before[("POST", "/secrets")] = held.close
            assert launcher.launch(stay(1)) is None
            made = w.cluster.get("job", name)
            assert made["spec"]["suspend"] is True and _pods(w, name) == []
            uid = made["metadata"]["uid"]
            owner = w.cluster.get("configmap", name)["metadata"]["ownerReferences"]
            assert [o["uid"] for o in owner] == [uid]
            assert made["metadata"]["labels"][STAGE_LABEL] == "build"
            assert _sweep(launcher) == []
            assert w.cluster.names("job") == [] and _pods(w, name) == []
            assert _deletions(connect, name) == [NEVER]


def _closer(w: Any, held: _Stay) -> Any:
    """The stay's close as the record step makes it, Kubernetes-first: its Jobs marked
    stay-closed (`KubeJobs.close_stay`), then the stay closed."""
    from sortyard.lane.worker import item_label
    from tests.test_lane_worker import TENANT

    def close() -> None:
        client(w.cluster).close_stay(item_label(TENANT, "ITEM-1"), 1)
        held.close()

    return close


@pytest.mark.parametrize("at", ["before the Job", "brief in flight", "brief unanswered"])
@requires_postgres
def test_case_1_a_stay_closed_while_its_brief_is_written_never_starts_its_job(at: str) -> None:
    """CASE 1: the suspended Job is made first, then its brief, owned by it. The stay closes
    before the Job is made (no Job, no brief), or while the brief's create is in flight
    (answered: a brief owned by a Job marked stay-closed; not answered: no brief). The Job
    never makes a pod, and the item's end releases it as never started, its brief with it."""
    from sortyard.lane.jobs import STAY_CLOSED, JobsError
    from tests import kernel_db
    from tests.test_lane_worker import TENANT

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            held = _Stay()
            launcher._holding = held.holding
            close = _closer(w, held)
            name = job_name(TENANT, "ITEM-1", 1)
            if at == "before the Job":
                close()
                assert launcher.launch(stay(1)) is None
                assert w.cluster.names("job") == [] and w.cluster.names("configmap") == []
                assert _sweep(launcher) == [] and _deletions(connect, name) == []
                continue
            w.cluster.before[("POST", "/configmaps")] = close
            if at == "brief in flight":
                assert launcher.launch(stay(1)) is None
                made = w.cluster.get("job", name)
                owners = w.cluster.get("configmap", name)["metadata"]["ownerReferences"]
                assert [o["uid"] for o in owners] == [made["metadata"]["uid"]]
            else:
                w.cluster.refuse_named[("POST", "configmap", name)] = 503
                with pytest.raises(JobsError):
                    launcher.launch(stay(1))
                del w.cluster.refuse_named[("POST", "configmap", name)]
                assert launcher.launch(stay(1)) is None  # retried: the stay is closed
                made = w.cluster.get("job", name)
                assert w.cluster.names("configmap") == []
            assert made["metadata"]["annotations"][STAY_CLOSED] == "1"
            assert made["spec"]["suspend"] is True and _pods(w, name) == []
            assert _sweep(launcher) == []
            assert w.cluster.names("job") == [] and w.cluster.names("configmap") == []
            assert _pods(w, name) == [] and _deletions(connect, name) == [NEVER]


@pytest.mark.parametrize("closes", [True, False])
@requires_postgres
def test_case_2_a_lost_publication_reply_retried_after_the_stay_closed_starts_no_job(
    closes: bool,
) -> None:
    """CASE 2: the publication's reply is lost (the request never answered), and the launch is
    retried after the stay closed: no Job starts, and the item's end releases it as never
    started. While the stay is open, the same retry publishes it."""
    from sortyard.lane.jobs import JobsError
    from tests import kernel_db
    from tests.test_lane_worker import TENANT

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            held = _Stay()
            launcher._holding = held.holding
            name = job_name(TENANT, "ITEM-1", 1)
            w.cluster.refuse_named[("PATCH", "job", name)] = 503
            with pytest.raises(JobsError):
                launcher.launch(stay(1))
            del w.cluster.refuse_named[("PATCH", "job", name)]
            assert _pods(w, name) == []
            if closes:
                held.close()
            assert launcher.launch(stay(1)) is None
            if not closes:  # held open: the retry publishes it
                assert w.cluster.get("job", name)["spec"]["suspend"] is False
                assert len(_pods(w, name)) == 1
            else:
                assert w.cluster.get("job", name)["spec"]["suspend"] is True
                assert _pods(w, name) == []
                assert _sweep(launcher) == []
                assert w.cluster.names("job") == []
                assert _deletions(connect, name) == [NEVER]


@requires_postgres
def test_case_3_a_bound_pod_whose_configmap_is_gone_is_not_released_as_never_started() -> None:
    """CASE 3: a Job published while its stay was open, whose pod was bound to a node, and
    whose brief ConfigMap is gone: it may have started, so it is not read as never started.
    Every sweep keeps it and records no deletion."""
    from tests import kernel_db
    from tests.test_lane_worker import TENANT

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            held = _Stay()
            launcher._holding = held.holding
            name = job_name(TENANT, "ITEM-1", 1)
            assert launcher.launch(stay(1)) is None
            (pod,) = _pods(w, name)
            w.cluster.objects[("pod", pod)]["spec"]["nodeName"] = "node-1"
            w.cluster.objects.pop(("configmap", name))
            held.close()
            status = client(w.cluster).results(name)
            assert status is not None and not status.unstarted and not status.final
            assert _sweep(launcher) == [name]
            assert _sweep(launcher) == [name]
            assert w.cluster.names("job") == [name] and _pods(w, name) == [pod]
            assert _deletions(connect, name) == []


def _kernel_stay(connect: Any, launcher: Any) -> Any:
    """The kernel's own hold of a real item's open stay (`Items.holding_open`, its row share-
    locked on PostgreSQL), standing in for ITEM-1's dispatch 1: the workflow's record step
    (`enter`) closes it, and only once no one holds the row. Answers (items, the item, its
    dispatch, the holds taken)."""
    from sortyard.kernel.store import Items
    from tests.api_harness import WS
    from tests.kernel_db import admitted, enter

    admitted(connect, {LANE.name: LANE}, "R", lane=LANE.name)
    enter(connect, "R", "admitted")
    building = enter(connect, "R", "building")
    items = Items(connect)
    holds: list[Any] = []

    import contextlib

    @contextlib.contextmanager
    def holding(tenant: str, item: str, dispatch: int) -> Any:
        with items.holding_open(WS, "R", building if dispatch == 1 else -1) as hold:
            holds.append(hold)
            yield hold

    launcher._holding = holding
    return items, building, holds


def _lose_and_close(connect: Any, holds: list[Any]) -> None:
    """PostgreSQL drops the connection of the launch's hold (a restart or failover), and with
    it the row's lock; the workflow then closes the stay (its record step)."""
    from tests.kernel_db import enter

    with connect() as admin:
        admin.execute("SELECT pg_terminate_backend(%s)", (holds[-1]._conn.info.backend_pid,))
    enter(connect, "R", "reviewing")


@requires_postgres
def test_case_1_a_publication_in_flight_when_the_hold_is_lost_and_the_stay_closes_starts_none() -> (
    None
):
    """CASE 1, through the launch and the kernel's real hold: the publication is sent, its
    hold's connection is lost and the workflow closes the stay, and the request has no answer
    (still pending at the API server). The launch fences it: when the API server commits it
    later, it is refused (409), and the Job never makes a pod; the item's end releases it as
    never started, with its audit record."""
    from tests import kernel_db
    from tests.test_lane_worker import TENANT

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            items, building, holds = _kernel_stay(connect, launcher)
            name = job_name(TENANT, "ITEM-1", 1)
            w.cluster.defer.add(("PATCH", "job", name))
            w.cluster.before[("PATCH", f"/jobs/{name}")] = functools.partial(
                _lose_and_close, connect, holds
            )
            with pytest.raises(Exception):  # noqa: B017 - the hold's connection, or the PATCH
                launcher.launch(stay(1))
            assert not items.stay_open("ws-a", "R", building)
            assert w.cluster.land() == [409]  # the publication commits late: refused
            assert w.cluster.get("job", name)["spec"]["suspend"] is True
            assert _pods(w, name) == []
            assert _sweep(launcher) == []
            assert w.cluster.names("job") == [] and _deletions(connect, name) == [NEVER]


@requires_postgres
def test_case_1_a_publication_that_committed_after_its_hold_was_lost_is_never_suspended() -> None:
    """CASE 1: the publication commits, but the launch's hold was lost while it was in flight
    and the stay closed. Its pod may already run: the Job is never suspended again (that would
    end the pod before its results are collected, R4); it may have started, so the item's end
    collects it under the normal rules (its pod, never bound, as never started)."""
    from tests import kernel_db
    from tests.test_lane_worker import TENANT

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            _items, _building, holds = _kernel_stay(connect, launcher)
            name = job_name(TENANT, "ITEM-1", 1)
            w.cluster.before[("PATCH", f"/jobs/{name}")] = functools.partial(
                _lose_and_close, connect, holds
            )
            import contextlib

            import psycopg

            with contextlib.suppress(psycopg.OperationalError):  # the hold's connection, gone
                launcher.launch(stay(1))
            assert w.cluster.names("job") == [name]
            assert w.cluster.get("job", name)["spec"]["suspend"] is False
            assert len(_pods(w, name)) == 1
            # Collected under the normal rules: its pod was never bound to a node (never
            # scheduled), so it is released as never started, its secret gone first.
            assert _sweep(launcher) == []
            assert w.cluster.names("job") == [] and _deletions(connect, name) == [NEVER]


@pytest.mark.parametrize("closes", [False, True])
@requires_postgres
def test_case_2_a_publication_that_failed_is_retried_only_by_the_launch_under_its_open_stay(
    closes: bool,
) -> None:
    """CASE 2: the publication fails (the API server is down). An observation of the stay
    publishes nothing; the launch's retry, which provisions the Job's token and credential
    Secrets, publishes it under the stay's hold, and once the stay closed, nothing starts."""
    from sortyard.lane.jobs import JobsError
    from tests import kernel_db
    from tests.test_lane_worker import TENANT

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            held = _Stay()
            launcher._holding = held.holding
            name = job_name(TENANT, "ITEM-1", 1)
            w.cluster.refuse_named[("PATCH", "job", name)] = 503
            with pytest.raises(JobsError):
                launcher.launch(stay(1))
            del w.cluster.refuse_named[("PATCH", "job", name)]
            launcher.observe(stay(1))
            assert w.cluster.get("job", name)["spec"]["suspend"] is True and _pods(w, name) == []
            if closes:
                _closer(w, held)()
            assert launcher.launch(stay(1)) is None
            suspended = w.cluster.get("job", name)["spec"]["suspend"]
            assert suspended is closes and len(_pods(w, name)) == (0 if closes else 1)


@pytest.mark.parametrize("publish_first", [True, False])
def test_case_1_release_and_publication_racing_never_delete_a_job_that_was_published(
    publish_first: bool,
) -> None:
    """CASE 1: the item's end releases a suspended Job while a retried launch publishes it.
    Whichever commits first wins at the API server: a publication that commits first keeps the
    Job (it may start: collected under the normal rules), and a release that commits first
    refuses the publication, so the Job never starts and is released as never started."""
    with cluster_with_lane_secrets() as cluster:
        jobs = client(cluster)
        name = "sy-race-1"
        stay = {"open": True}
        cluster.before[("POST", "/secrets")] = lambda: stay.update(open=False)  # Job made
        jobs.launch(job(name), brief="{}", token=mint, stamp="1", still=lambda: stay["open"])
        assert cluster.get("job", name)["spec"]["suspend"] is True
        status = jobs.results(name)
        assert status is not None and status.unstarted and status.final
        if publish_first:
            cluster.before[("PATCH", f"/jobs/{name}")] = lambda: _relaunch(jobs, name)
            with pytest.raises(Uncollected):
                jobs.delete_collected(name, status)
            assert cluster.names("job") == [name]
            assert cluster.get("job", name)["spec"]["suspend"] is False
            assert len([p for p in cluster.names("pod") if p.startswith(name)]) == 1
        else:

            def release() -> None:  # the item's end, between the read and the publication
                jobs.delete_collected(name, status)

            cluster.before[("PATCH", f"/jobs/{name}")] = release
            _relaunch(jobs, name)
            assert cluster.names("job") == []
            assert not [p for p in cluster.names("pod") if p.startswith(name)]


@pytest.mark.parametrize("stage", ["build", "fix", "review"])
@requires_postgres
def test_case_1_a_never_started_job_is_audited_even_when_its_deletes_reply_is_lost(
    stage: str,
) -> None:
    """CASE 1: release deletes a Job whose stay closed before it was published, and the delete
    commits with its reply lost: the never-started audit record is there all the same, for a
    stage whose run is bound (build) and for ones whose run has no binding (fix, review: bound
    to the item and its dispatch)."""
    from sortyard.lane.worker import STAGE_LABEL
    from tests import kernel_db
    from tests.test_lane_worker import TENANT

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            held = _Stay()
            launcher._holding = held.holding
            name = job_name(TENANT, "ITEM-1", 1)
            w.cluster.before[("POST", "/jobs")] = held.close
            assert launcher.launch(stay(1)) is None
            w.cluster.objects[("job", name)]["metadata"]["labels"][STAGE_LABEL] = stage
            w.cluster.defer.add(("DELETE", "job", name))
            assert str(_sweep(launcher)).startswith("refused")
            assert w.cluster.land() == [200]
            assert w.cluster.names("job") == []
            assert _deletions(connect, name) == [NEVER]
            assert _sweep(launcher) == [] and _deletions(connect, name) == [NEVER]
            with connect() as conn:
                row = conn.execute(
                    "SELECT doc FROM sortyard.audit_log WHERE workspace_id = %s"
                    " AND action = 'delete' AND doc -> 'after' ->> 'job' = %s",
                    [TENANT, name],
                ).fetchone()
            assert row is not None
            doc = row[0]
            assert doc["object"]["id"] == "ITEM-1"
            assert doc["after"]["stage"] == stage
            if stage == "build":  # bound: its run names the dispatch
                from sortyard.credential_precedence import run_id_of

                assert doc["run_id"] == run_id_of(TENANT, "ITEM-1", "build", 1)
            else:  # no binding: bound to the item and its dispatch
                assert doc.get("run_id") is None and doc["after"]["dispatch"] == 1


def _chosen(name: str, credential: str) -> dict[str, Any]:
    """The manifest of the Job `name`, made for the choice of `credential`."""
    made = job(name)
    meta = made["metadata"]
    meta["annotations"] = {**(meta.get("annotations") or {}), "test/credential": credential}
    return made


def _rendered(held: Any) -> str:
    """A brief as the launcher renders it: from the Job it is for (its own choice)."""
    return json.dumps({"credential": held["metadata"]["annotations"]["test/credential"]})


def test_case_2_a_stale_retry_never_writes_another_credentials_brief() -> None:
    """CASE 2: a Job published on credential a loses its brief. A stale retry, proposing
    credential b, renders the brief from the Job that is there (a), never from its own
    manifest; one that can only give b's brief is refused and writes nothing. A published Job
    whose brief is not the one it was made for is refused too, never returned as published."""
    with cluster_with_lane_secrets() as cluster:
        jobs = client(cluster)
        name = "sy-two-1"
        assert jobs.launch(_chosen(name, "a"), brief=_rendered, token=mint, stamp="100")
        assert cluster.get("job", name)["spec"]["suspend"] is False
        uid = cluster.get("job", name)["metadata"]["uid"]
        cluster.objects.pop(("configmap", name))
        with pytest.raises(JobsError, match="brief"):  # b's brief only: nothing written
            jobs.launch(
                _chosen(name, "b"),
                brief=_rendered({"metadata": {"annotations": {"test/credential": "b"}}}),
                token=mint,
                stamp="100",
            )
        assert cluster.names("configmap") == []
        assert jobs.launch(_chosen(name, "b"), brief=_rendered, token=mint, stamp="100") is False
        config = cluster.get("configmap", name)
        assert json.loads(config["data"]["brief.json"]) == {"credential": "a"}
        assert [o["uid"] for o in config["metadata"]["ownerReferences"]] == [uid]
        # The brief replaced by another's: the retry, finding the Job published, refuses.
        cluster.objects[("configmap", name)]["data"]["brief.json"] = '{"credential": "b"}'
        with pytest.raises(JobsError, match="brief"):
            jobs.launch(_chosen(name, "b"), brief=_rendered, token=mint, stamp="100")


def test_case_2_a_job_is_never_published_on_a_brief_it_does_not_own() -> None:
    """CASE 2: a brief left under the Job's name by another (not owned by the Job, or owned
    by another uid), with the very text the Job was made for: the Job is never published."""
    with cluster_with_lane_secrets() as cluster:
        jobs = client(cluster)
        cluster.refuse[("PATCH", "job")] = 503
        with pytest.raises(JobsError):
            jobs.launch(job("sy-two-1"), brief="{}", token=mint, stamp="100")
        cluster.refuse.clear()
        cluster.objects[("configmap", "sy-two-1")]["metadata"]["ownerReferences"] = []
        with pytest.raises(JobsError, match="brief"):
            jobs.launch(job("sy-two-1"), brief="{}", token=mint, stamp="100")
        assert cluster.get("job", "sy-two-1")["spec"]["suspend"] is True
        assert not [pod for pod in cluster.names("pod") if pod.startswith("sy-two-1-")]


def test_case_1_release_never_claims_a_job_published_after_it_was_read_as_never_started() -> None:
    """CASE 1: release reads a suspended Job with no pod (never started), then a retried launch
    publishes it before the release's claim. The claim is refused: the Job, which may now have
    a pod its controller makes after any list, is kept and collected under the normal rules."""

    with cluster_with_lane_secrets() as cluster:
        jobs = client(cluster)
        jobs.launch(job("sy-race-1"), brief="{}", token=mint, stamp="100", still=lambda: False)
        assert cluster.names("job") == []  # closed before the Job: nothing made
        held = iter([True, False])
        jobs.launch(job("sy-race-1"), brief="{}", token=mint, stamp="100", still=lambda: next(held))
        assert cluster.get("job", "sy-race-1")["spec"]["suspend"] is True
        collected = jobs.results("sy-race-1")
        assert collected is not None and collected.unstarted and not collected.pods
        _relaunch(jobs, "sy-race-1", None)
        assert cluster.get("job", "sy-race-1")["spec"]["suspend"] is False
        with pytest.raises(Uncollected, match="published"):
            jobs.delete_collected("sy-race-1", collected)
        assert cluster.names("job") == ["sy-race-1"]
        assert cluster.get("job", "sy-race-1")["spec"]["suspend"] is False


# The stay's close is Kubernetes-first: before it commits in PostgreSQL, its record step marks
# every Job of the stay (`STAY_CLOSED`), which moves each Job's resourceVersion. A publication
# made as a version read before the mark fails 409 at the API server, whenever it lands; one
# read after it refuses; and a Job is published only for the exact stay it was made for.


def _closing(cluster: FakeCluster) -> Any:
    """The record step's Kubernetes write for a stay's close (`runtime.build`'s `closing`), the
    test item R's stay standing in for ITEM-1's dispatch 1, whose Job the launch makes."""
    from sortyard.lane.worker import item_label
    from tests.test_lane_worker import TENANT

    def closing(tenant: str, item: str, dispatch: int) -> None:
        client(cluster).close_stay(item_label(TENANT, "ITEM-1"), 1)

    return closing


def _close(connect: Any, cluster: FakeCluster, holds: list[Any] | None = None) -> None:
    """The workflow's record step closes item R's stay (its hold's connection lost first, when
    `holds` is given), through the kernel's ledger with its Kubernetes-first close."""
    from sortyard.kernel.ledger import Ledger
    from tests.kernel_db import transition

    if holds:
        with connect() as admin:
            admin.execute("SELECT pg_terminate_backend(%s)", (holds[-1]._conn.info.backend_pid,))
    Ledger(connect, _closing(cluster)).record(transition(connect, "R", "reviewing"))


@requires_postgres
def test_case_1_a_close_between_the_publications_read_and_its_patch_gives_409_and_no_pod() -> None:
    """CASE 1: the launch reads the Job and asks its hold (the stay open), then the hold is lost
    and the workflow closes the stay before the publication's PATCH reaches the API server. The
    close marked the Job first, so the PATCH, made as the version read, is answered 409; the Job
    is read again, marked, and never published: no pod, released as never started."""
    from sortyard.lane.jobs import STAY_CLOSED
    from tests import kernel_db
    from tests.test_lane_worker import TENANT

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            items, building, holds = _kernel_stay(connect, launcher)
            name = job_name(TENANT, "ITEM-1", 1)
            w.cluster.before[("PATCH", f"/jobs/{name}")] = functools.partial(
                _close, connect, w.cluster, holds
            )
            import contextlib

            import psycopg

            with contextlib.suppress(psycopg.OperationalError):  # the hold's connection, gone
                launcher.launch(stay(1))
            assert not items.stay_open("ws-a", "R", building)
            publications = [
                e.status
                for e in w.cluster.exchanges
                if e.method == "PATCH" and e.path.endswith(f"/jobs/{name}") and "spec" in e.request
            ]
            assert publications == [409]
            made = w.cluster.get("job", name)
            assert made["metadata"]["annotations"][STAY_CLOSED] == "1"
            assert made["spec"]["suspend"] is True and _pods(w, name) == []
            assert _sweep(launcher) == []
            assert w.cluster.names("job") == [] and _deletions(connect, name) == [NEVER]


@requires_postgres
def test_case_2_a_close_whose_kubernetes_write_fails_leaves_the_stay_open() -> None:
    """CASE 2: the close's mark of the stay's Job is refused: the close is not recorded (the
    stay stays open, its record step retried), and the Job is unmarked. Retried once the write
    goes through, the stay closes with its Job marked, and a publication retried after it (a
    lost reply's) starts nothing."""
    from sortyard.lane.jobs import STAY_CLOSED, JobsError
    from tests import kernel_db
    from tests.test_lane_worker import TENANT

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            items, building, _holds = _kernel_stay(connect, launcher)
            name = job_name(TENANT, "ITEM-1", 1)
            w.cluster.refuse_named[("PATCH", "job", name)] = 503
            with pytest.raises(JobsError):
                launcher.launch(stay(1))  # its publication's reply lost
            with pytest.raises(JobsError):
                _close(connect, w.cluster)
            assert items.stay_open("ws-a", "R", building)
            made = w.cluster.get("job", name)
            assert STAY_CLOSED not in (made["metadata"].get("annotations") or {})
            del w.cluster.refuse_named[("PATCH", "job", name)]
            _close(connect, w.cluster)  # retried under the record step's backoff
            assert not items.stay_open("ws-a", "R", building)
            assert w.cluster.get("job", name)["metadata"]["annotations"][STAY_CLOSED] == "1"
            brief = w.cluster.get("configmap", name)["data"][BRIEF_KEY]
            # A lost reply's retry, even under a hold that says open: nothing starts.
            retry = client(w.cluster).launch(
                made, brief=brief, token=mint, stamp="1", still=lambda: True
            )
            assert retry is False
            assert w.cluster.get("job", name)["spec"]["suspend"] is True and _pods(w, name) == []


@requires_postgres
def test_case_2_a_publication_of_a_job_made_for_another_stay_is_refused() -> None:
    """CASE 2: a retried launch of dispatch 1 finds its Job suspended, but marked as made for
    another stay: it is refused and never starts; published for its own stay, it starts."""
    from sortyard.lane.jobs import STAY_VERSION, JobsError
    from tests import kernel_db
    from tests.test_lane_worker import TENANT

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            held = _Stay()
            launcher._holding = held.holding
            name = job_name(TENANT, "ITEM-1", 1)
            w.cluster.refuse_named[("PATCH", "job", name)] = 503
            with pytest.raises(JobsError):
                launcher.launch(stay(1))
            del w.cluster.refuse_named[("PATCH", "job", name)]
            made = w.cluster.objects[("job", name)]
            assert made["metadata"]["annotations"][STAY_VERSION] == "1"
            made["metadata"]["annotations"][STAY_VERSION] = "2"
            with pytest.raises(JobsError, match="not made for the stay held"):
                launcher.launch(stay(1))
            assert w.cluster.get("job", name)["spec"]["suspend"] is True and _pods(w, name) == []
            made["metadata"]["annotations"][STAY_VERSION] = "1"
            assert launcher.launch(stay(1)) is None
            assert w.cluster.get("job", name)["spec"]["suspend"] is False
            assert len(_pods(w, name)) == 1


def test_case_2_a_running_job_an_earlier_release_made_is_briefed_from_itself_on_a_retry() -> None:
    """CASE 2: a Job the installed release made (never suspended, no brief digest) loses its
    brief; a retry rendering it from that Job's own choice puts it back and leaves it running."""
    from sortyard.lane.jobs import BRIEF_DIGEST, STAY_VERSION

    with cluster_with_lane_secrets() as cluster:
        jobs = client(cluster)
        name = "sy-old-1"
        assert jobs.launch(_chosen(name, "a"), brief=_rendered, token=mint, stamp="100")
        annotations = cluster.objects[("job", name)]["metadata"]["annotations"]
        del annotations[BRIEF_DIGEST], annotations[STAY_VERSION]
        cluster.objects.pop(("configmap", name))
        assert jobs.launch(_chosen(name, "b"), brief=_rendered, token=mint, stamp="100") is False
        config = cluster.get("configmap", name)
        assert json.loads(config["data"]["brief.json"]) == {"credential": "a"}
        assert cluster.get("job", name)["spec"]["suspend"] is False


@pytest.mark.parametrize(
    "tampered",
    ["no dispatch label", "no item label", "no stay-version", "another dispatch's label"],
)
def test_a_job_whose_stay_labels_are_not_the_held_stay_s_is_never_published(
    tampered: str,
) -> None:
    """Publication takes the stay from the caller's hold, never from the Job that is there: a
    Job whose dispatch label, item label or stay-version is missing, or names another dispatch,
    is refused on a retried launch under the held stay, and never unsuspended (no pod)."""
    from sortyard.lane.jobs import STAY_VERSION

    with cluster_with_lane_secrets() as cluster:
        jobs = client(cluster)
        held = iter([True, False])  # made, then the hold reads closed: made suspended
        jobs.launch(job("sy-tag-1"), brief="{}", token=mint, stamp="1", still=lambda: next(held))
        meta = cluster.objects[("job", "sy-tag-1")]["metadata"]
        assert cluster.get("job", "sy-tag-1")["spec"]["suspend"] is True
        if tampered == "no dispatch label":
            del meta["labels"][DISPATCH_LABEL]
        elif tampered == "no item label":
            del meta["labels"][ITEM_LABEL]
        elif tampered == "no stay-version":
            del meta["annotations"][STAY_VERSION]
        else:
            meta["labels"][DISPATCH_LABEL] = "2"
            meta["annotations"][STAY_VERSION] = "2"
        with pytest.raises(JobsError, match="not made for the stay held"):
            jobs.launch(job("sy-tag-1"), brief="{}", token=mint, stamp="1", still=lambda: True)
        assert cluster.get("job", "sy-tag-1")["spec"]["suspend"] is True
        assert not [pod for pod in cluster.names("pod") if pod.startswith("sy-tag-1-")]
        # And a caller holding another stay than its manifest's makes nothing at all.
        with pytest.raises(JobsError, match="held stay"):
            jobs.launch(job("sy-tag-3"), brief="{}", token=mint, stamp="1", stay=("tag", 4))
        assert "sy-tag-3" not in cluster.names("job")


@requires_postgres
def test_a_probe_whose_stay_closed_while_it_was_provisioned_is_collected_as_never_started() -> None:
    """A probe Job whose stay closes while its brief is written stays suspended (never
    published), and the item's end collects it as never started: the probe Job, its brief and
    its copy of the stored credential all deleted, with an audit record."""
    from sortyard.kernel.capabilities import Need
    from sortyard.lane.jobs import STAY_CLOSED
    from sortyard.lane.worker import WorkerProbe, credential_secret, probe_job_name
    from tests import kernel_db
    from tests.test_lane_worker import TENANT

    chosen = {
        "provider": "openai",
        "agent": ["codex"],
        "secrets": [],
        "kinds": ["other"],
        "credential": {
            "secret": "stored-1",
            "key": "token",
            "file": "STORED_TOKEN",
            "ref": "stored-1",
            "slot": "other/one",
        },
    }
    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, _stay):
            held = _Stay()
            probe = WorkerProbe(
                client(w.cluster),
                CONFIG,
                choose=lambda tenant: chosen,
                wait=0,
                sleep=lambda s: None,
                fetch=lambda ref: {"token": b"stored-77d2"},
                holding=held.holding,
            )
            name = probe_job_name(TENANT, "ITEM-1", 1)
            w.cluster.before[("POST", "/configmaps")] = _closer(w, held)
            need = Need.parse("tool:git")
            assert not probe.many([need], LANE, (TENANT, "ITEM-1", 1))[need].passed
            made = w.cluster.get("job", name)
            assert made["metadata"]["annotations"][STAY_CLOSED] == "1"
            assert made["spec"]["suspend"] is True and _pods(w, name) == []
            assert w.cluster.names("configmap") == [name]
            assert credential_secret(name) in w.cluster.names("secret")
            assert _sweep(launcher) == []
            assert name not in w.cluster.names("job") and _pods(w, name) == []
            assert name not in w.cluster.names("configmap")
            assert credential_secret(name) not in w.cluster.names("secret")
            assert _deletions(connect, name) == [NEVER]


def _lane_pass(launcher: Any) -> list[str]:
    """One lane pass's Job sweep (`Launcher.sweep_lane`, as `runtime.build` wires it to every
    observer pass), over every item the kernel holds: the names kept of those swept."""
    from tests.test_lane_worker import TENANT

    return list(launcher.sweep_lane(lambda: [(TENANT, "ITEM-0"), (TENANT, "ITEM-1")]))


_PROBE_CHOSEN = {
    "provider": "openai",
    "agent": ["codex"],
    "secrets": [],
    "kinds": ["other"],
    "credential": {
        "secret": "stored-1",
        "key": "token",
        "file": "STORED_TOKEN",
        "ref": "stored-1",
        "slot": "other/one",
    },
}


@pytest.mark.parametrize("held_open", [False, True])
@requires_postgres
def test_a_probe_created_after_terminal_cleanup_returned_is_collected_by_the_next_lane_pass(
    held_open: bool,
) -> None:
    """The item's terminal record step closes the stay (its Jobs listed and marked, none yet,
    then closed in PostgreSQL) and its cleanup (`collect_all`) returns, finding nothing, while
    the probe Job's create is still in flight. The create lands: the probe is made suspended
    for that stay, with no stay-closed mark, its brief and credential copy written, and never
    published. Nothing of the ended item runs again; the next lane pass, keyed on Jobs and not
    items, reads its stay closed in PostgreSQL and collects it as never started: the probe, its
    brief and its credential copy deleted, with an audit record. While its stay is still open
    there (`held_open`), the lane pass keeps it: its launch may still publish it."""
    from sortyard.kernel.capabilities import Need
    from sortyard.lane.jobs import STAY_CLOSED, STAY_VERSION
    from sortyard.lane.worker import WorkerProbe, credential_secret, probe_job_name
    from tests import kernel_db
    from tests.test_lane_worker import TENANT

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, _stay):
            held = _Stay()
            # The stay as PostgreSQL holds it: closed by the close below, or (`held_open`) still
            # open there while this launch's hold was lost.
            stored = [True]
            launcher._current = lambda tenant, item, dispatch, stored=stored: (
                stored[0] and item == "ITEM-1" and dispatch == 1
            )
            probe = WorkerProbe(
                client(w.cluster),
                CONFIG,
                choose=lambda tenant: _PROBE_CHOSEN,
                wait=0,
                sleep=lambda s: None,
                fetch=lambda ref: {"token": b"stored-77d2"},
                holding=held.holding,
            )
            name = probe_job_name(TENANT, "ITEM-1", 1)
            close = _closer(w, held)
            ended: list[Any] = []

            def terminal(
                ended: list[Any] = ended, close: Any = close, stored: list[bool] = stored
            ) -> None:  # the record step closes the stay and its cleanup returns, then lands
                if not ended:
                    close()
                    stored[0] = held_open
                    ended.append(_sweep(launcher))

            w.cluster.before[("POST", "/jobs")] = terminal
            need = Need.parse("tool:git")
            assert not probe.many([need], LANE, (TENANT, "ITEM-1", 1))[need].passed
            assert ended == [[]]  # the terminal cleanup returned before the create landed
            made = w.cluster.get("job", name)
            assert STAY_CLOSED not in made["metadata"]["annotations"]
            assert made["metadata"]["annotations"][STAY_VERSION] == "1"
            assert made["spec"]["suspend"] is True and _pods(w, name) == []
            assert w.cluster.names("configmap") == [name]
            assert credential_secret(name) in w.cluster.names("secret")
            if held_open:
                assert _lane_pass(launcher) == []
                assert w.cluster.names("job") == [name] and _deletions(connect, name) == []
                stored[0] = False
            assert _lane_pass(launcher) == []
            assert name not in w.cluster.names("job") and _pods(w, name) == []
            assert name not in w.cluster.names("configmap")
            assert credential_secret(name) not in w.cluster.names("secret")
            assert _deletions(connect, name) == [NEVER]


@requires_postgres
def test_a_finished_probe_of_a_queued_item_leaves_no_credential_copy_once_its_stay_closes() -> None:
    """A planning probe is published and finishes while the item's stay is open, and the item
    stays queued (no worker launch, no terminal sweep follows). The probe is made to go with its
    no TTL and holds its pods until collected, as every Job the launcher makes. While its stay
    is open the lane pass keeps it (its step may read it again); once the stay closes, the next
    lane pass collects the probe and deletes it with its credential copy and brief, and leaves
    every other Job alone."""
    from sortyard.kernel.capabilities import Need
    from sortyard.lane.jobs import COLLECT_FINALIZER
    from sortyard.lane.worker import WorkerProbe, credential_secret, probe_job_name
    from tests import kernel_db
    from tests.test_lane_worker import TENANT

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, stay):
            work = _launched(w, launcher, stay)  # a work Job, published: not the sweep's
            held = _Stay()
            stored = [True]
            launcher._current = lambda tenant, item, dispatch, stored=stored: (
                stored[0] and item == "ITEM-1" and dispatch == 1
            )
            name = probe_job_name(TENANT, "ITEM-1", 1)

            probe = WorkerProbe(
                client(w.cluster),
                CONFIG,
                choose=lambda tenant: _PROBE_CHOSEN,
                wait=0,
                sleep=lambda s: None,
                fetch=lambda ref: {"token": b"stored-77d2"},
                holding=held.holding,
            )
            need = Need.parse("tool:git")
            probe.many([need], LANE, (TENANT, "ITEM-1", 1))
            (pod,) = _pods(w, name)  # published: its pod runs and ends
            container = w.cluster.get("pod", pod)["spec"]["containers"][0]["name"]
            w.cluster.finish(name, '{"tool:git": [true, "ok"]}', container=container)
            made = w.cluster.get("job", name)
            assert "ttlSecondsAfterFinished" not in made["spec"]
            template = made["spec"]["template"]["metadata"]
            assert COLLECT_FINALIZER in (template.get("finalizers") or ())
            assert made["spec"].get("suspend") is not True and _pods(w, name)
            assert any(
                c.get("type") == "Complete" for c in made.get("status", {}).get("conditions", ())
            )
            assert credential_secret(name) in w.cluster.names("secret")
            assert _lane_pass(launcher) == []  # its stay open: kept
            assert name in w.cluster.names("job")
            stored[0] = False  # the stay closes; the item stays queued
            assert _lane_pass(launcher) == []
            assert name not in w.cluster.names("job") and _pods(w, name) == []
            assert name not in w.cluster.names("configmap")
            assert credential_secret(name) not in w.cluster.names("secret")
            assert work in w.cluster.names("job")


@requires_postgres
def test_a_probe_that_finishes_after_its_planner_timed_out_is_collected_before_it_is_deleted() -> (
    None
):
    """R4, collect before delete: a planning probe is published, and its step stops waiting and
    records a timeout while its pod still runs. Its stay closes. While its pod runs the lane
    pass keeps it; the pod then prints and finishes, and the next lane pass reads its log to its
    end into the kept log and keeps its termination result there before it deletes the probe,
    its brief and its credential copy. No TTL deletes it before that."""
    from sortyard.kernel.capabilities import Need
    from sortyard.kernel.store import JobLogs
    from sortyard.lane.worker import WorkerProbe, credential_secret, probe_job_name
    from tests import kernel_db
    from tests.test_lane_worker import TENANT
    from tests.test_two_party_audit_runs import _item_row, _kept_lines, _with_collector

    for connect in kernel_db.database():
        with _lane(connect) as (w, launcher, _alice, _stay):
            _item_row(connect)  # the item the kept log is of
            _with_collector(connect, launcher)
            logs = JobLogs(connect)
            launcher._note = lambda tenant, item, dispatch, text, logs=logs: logs.note(
                tenant, item, dispatch, text
            )
            held = _Stay()
            stored = [True]
            launcher._current = lambda tenant, item, dispatch, stored=stored: (
                stored[0] and item == "ITEM-1" and dispatch == 1
            )
            name = probe_job_name(TENANT, "ITEM-1", 1)
            probe = WorkerProbe(
                client(w.cluster),
                CONFIG,
                choose=lambda tenant: _PROBE_CHOSEN,
                wait=0,
                sleep=lambda s: None,
                fetch=lambda ref: {"token": b"stored-77d2"},
                holding=held.holding,
            )
            need = Need.parse("tool:git")
            (result,) = probe.many([need], LANE, (TENANT, "ITEM-1", 1)).values()
            assert not result.passed and "did not finish" in result.output  # its timeout
            made = w.cluster.get("job", name)
            assert "ttlSecondsAfterFinished" not in made["spec"]
            (pod,) = _pods(w, name)
            container = w.cluster.get("pod", pod)["spec"]["containers"][0]["name"]
            stored[0] = False  # its stay closes while its pod still runs
            w.cluster.write(name, container, "probing tool:git\n")
            assert _lane_pass(launcher) == []
            assert name in w.cluster.names("job") and _pods(w, name) == [pod]
            # The pod prints its last line and finishes after the planner's timeout.
            w.cluster.write(name, container, "git version 2.47.0\n")
            reported = '{"needs": {"tool:git": {"passed": true, "output": "git 2.47"}}}'
            w.cluster.finish(name, reported, container=container)
            assert _lane_pass(launcher) == []
            assert name not in w.cluster.names("job") and _pods(w, name) == []
            assert name not in w.cluster.names("configmap")
            assert credential_secret(name) not in w.cluster.names("secret")
            kept = _kept_lines(connect, 1)
            texts = [text for _container, text in kept]
            assert "probing tool:git" in texts and "git version 2.47.0" in texts
            assert any(
                text.startswith(f"probe {name}/{pod} {container} result [1/1]: ")
                and text.endswith(reported)
                for text in texts
            ), kept
