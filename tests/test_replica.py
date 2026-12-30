"""Acceptance: one command boots a local replica of the deployment's shape (corpus M1.1, §11).

`replica/replica.sh up` must
- check its prerequisites (tools and minimum versions) before it changes anything;
- deploy the chart itself, so topology, routing (Services) and auth shape (the Postgres
  password Secret, the kernel's GitHub App key Secret and Role) are the deployment's own;
- smoke-test what it deployed: the API's health and readiness, the migrations, the engine
  answering the API pod, the kernel rolled out, and an operator made by the bootstrap command
  reading through the API's own door.

Acceptance (SY-V3-CHART-KERNEL): the replica boots the engine on Postgres and the kernel, admits
one item against the fake GitHub and a Job that runs a scripted agent, and sees it merged; then
deletes the kernel pod mid-item and sees the next item merged; the API reports each merged.
GitHub is the one outside provider faked for that (`replica/fakes/fake_github_host.py`: the
tests' strict fake of the API, and git over HTTP on a bare repository), faithfully enough that
the real GitHub client and the real worker entry point use it unchanged.

The full boot runs in CI (`slow.yml`, `replica` job, nightly) on a kind cluster, and the one
test that needs that cluster (`SORTYARD_REPLICA_CLUSTER` names it) runs there; the other tests
hold the parts that need no cluster.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import os
import pathlib
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from types import ModuleType
from typing import Any

import pytest
import yaml

from sortyard.kernel import capabilities
from sortyard.kernel.states import shipped
from sortyard.lane.worker import Work, WorkerConfig, brief
from sortyard.services import api as api_service
from sortyard.services import kernel
from sortyard.services.api import load_lanes
from sortyard.services.check_output import CheckOutput
from tests.api_harness import running_api
from tests.chart_mounts import as_started, container_of, named
from tests.fake_github import APP_ID, KEY, PEM
from tests.pg import requires_postgres
from tests.runtime_harness import World, world
from tests.worker_harness import DIGEST, run_worker

ROOT = pathlib.Path(__file__).resolve().parent.parent
REPLICA = ROOT / "replica"
SCRIPT = REPLICA / "replica.sh"
CHART = ROOT / "charts" / "sortyard"
HELM = shutil.which("helm")
TOOLS = ("docker", "kind", "kubectl", "helm", "curl")

requires_helm = pytest.mark.skipif(
    HELM is None and not os.environ.get("SORTYARD_REQUIRE_HELM"),
    reason="helm not on PATH (CI sets SORTYARD_REQUIRE_HELM)",
)


# --- the entry point ----------------------------------------------------------------------


def test_one_executable_entry_point() -> None:
    assert SCRIPT.is_file()
    assert os.access(SCRIPT, os.X_OK), "replica/replica.sh must be executable"
    subprocess.run(["bash", "-n", str(SCRIPT)], check=True)


def bare_path(tmp_path: pathlib.Path, stubs: dict[str, str] | None = None) -> str:
    """A PATH with everything the host has except the replica's tools, plus `stubs`
    (name -> shell script body)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for directory in os.environ["PATH"].split(os.pathsep):
        d = pathlib.Path(directory)
        if not d.is_dir():
            continue
        for entry in d.iterdir():
            target = bin_dir / entry.name
            if entry.name in TOOLS or target.exists() or target.is_symlink():
                continue
            target.symlink_to(entry)
    for name, body in (stubs or {}).items():
        stub = bin_dir / name
        stub.write_text(f"#!/bin/sh\n{body}\n")
        stub.chmod(0o755)
    return str(bin_dir)


def run_script(
    path: str, *args: str, extra: dict[str, str] | None = None, timeout: float = 60
) -> subprocess.CompletedProcess[str]:
    # BASH_ENV would let a startup file put the real tools back on PATH.
    replica = ("SORTYARD_IMAGE", "SORTYARD_REPLICA_WORKER_IMAGE", "SORTYARD_REPLICA_CONTEXT")
    env = {k: v for k, v in os.environ.items() if k not in ("BASH_ENV", "ENV", *replica)}
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        env={**env, "PATH": path, **(extra or {})},
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def test_missing_tools_are_named_with_versions_and_install_links(tmp_path: pathlib.Path) -> None:
    proc = run_script(bare_path(tmp_path), "check")
    assert proc.returncode != 0
    out = proc.stdout + proc.stderr
    for tool in TOOLS:
        assert f"{tool}: not found" in out, tool
    for tested in ("v0.25.0", "v1.31.4", "v3.16.3"):
        assert tested in out, tested
    assert "https://kind.sigs.k8s.io" in out
    assert "nothing was changed" in out


def stubs_recording_to(log: pathlib.Path, helm_version: str) -> dict[str, str]:
    record = f'echo "$(basename "$0") $*" >> {log}'
    return {
        "docker": f"{record}\n[ \"$1\" = info ] && exit 0\necho 'Docker version 27.5.1'",
        "kind": f"{record}\necho 'kind v0.25.0 go1.22.9 linux/amd64'",
        "kubectl": f"{record}\necho 'Client Version: v1.31.4'",
        "helm": f"{record}\necho '{helm_version}'",
        "curl": f"{record}\necho 'curl 8.5.0 (x86_64-pc-linux-gnu)'",
    }


def test_up_refuses_a_too_old_tool_before_changing_anything(tmp_path: pathlib.Path) -> None:
    log = tmp_path / "calls.log"
    log.touch()
    path = bare_path(tmp_path, stubs_recording_to(log, "v2.17.0+ga690bad"))
    proc = run_script(path, "up")
    assert proc.returncode != 0
    out = proc.stdout + proc.stderr
    assert "helm v2.17.0 is older than the minimum v3.12.0" in out
    assert "nothing was changed" in out
    calls = log.read_text().splitlines()
    # Only version / daemon probes ran: no cluster created, no image built, nothing installed.
    for call in calls:
        assert call.split()[1] in ("version", "--version", "info"), call


def test_check_passes_with_supported_tools(tmp_path: pathlib.Path) -> None:
    log = tmp_path / "calls.log"
    log.touch()
    proc = run_script(bare_path(tmp_path, stubs_recording_to(log, "v3.16.3+gcfd0749")), "check")
    assert proc.returncode == 0, proc.stdout + proc.stderr


PUBLISHED = {
    "SORTYARD_IMAGE": "ghcr.io/sortyard/sortyard@sha256:" + "a" * 64,
    "SORTYARD_REPLICA_WORKER_IMAGE": "ghcr.io/sortyard/sortyard-replica-worker@sha256:" + "b" * 64,
}


def test_an_existing_cluster_needs_both_published_images_by_digest(tmp_path: pathlib.Path) -> None:
    """With SORTYARD_REPLICA_CONTEXT nothing can be built or loaded: the images are pulled, so
    both must be given, each by digest, or `up` stops before it changes anything."""
    log = tmp_path / "calls.log"
    log.touch()
    path = bare_path(tmp_path, stubs_recording_to(log, "v3.16.3+gcfd0749"))
    context = {"SORTYARD_REPLICA_CONTEXT": "some-cluster"}
    for given in (
        {},
        {"SORTYARD_IMAGE": PUBLISHED["SORTYARD_IMAGE"]},
        {**PUBLISHED, "SORTYARD_IMAGE": "ghcr.io/sortyard/sortyard:0.1.0"},
        {**PUBLISHED, "SORTYARD_REPLICA_WORKER_IMAGE": "ghcr.io/sortyard/w:0.1.0"},
    ):
        proc = run_script(path, "up", extra={**context, **given})
        assert proc.returncode != 0, given
        assert "nothing was changed" in proc.stdout + proc.stderr, given
    for call in log.read_text().splitlines():
        assert call.split()[1] in ("version", "--version", "info"), call
    # Given both, the prerequisites pass with no docker or kind on PATH.
    (tmp_path / "bare").mkdir()
    bare = bare_path(
        tmp_path / "bare",
        {
            k: v
            for k, v in stubs_recording_to(log, "v3.16.3").items()
            if k in ("kubectl", "helm", "curl")
        },
    )
    proc = run_script(bare, "check", extra={**context, **PUBLISHED})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "existing cluster: context some-cluster, namespace sortyard-smoke" in proc.stdout


def test_up_in_an_existing_cluster_labels_its_namespace_and_installs_the_published_images(
    tmp_path: pathlib.Path,
) -> None:
    """`up` with a context: the namespace is made with its label in the one create request,
    the fake GitHub's key is made with openssl (no docker on PATH), and the chart and the lane
    get the two published images by digest. The stub cluster answers no HTTP, so `up` stops at
    the smoke test, after the install."""
    log = tmp_path / "calls.log"
    log.touch()
    record = f'echo "$(basename "$0") $*" >> {log}'
    stubs = {
        # `get namespace` (is it there?) is NotFound until a `create -f -`, whose input is
        # recorded; then each reads its role. Every other call succeeds and prints nothing.
        "kubectl": f"""{record}
case "$*" in
  *"create -f -"*) cat >> {log}; touch {tmp_path}/made ;;
  *"get namespace"*jsonpath*)
    [ -e {tmp_path}/made ] || {{ echo 'Error from server (NotFound): not found' >&2; exit 1; }}
    case "$*" in
      *"namespace sortyard-smoke-credentials "*) printf 'credentials|sortyard-smoke|u2' ;;
      *) printf 'true||u1' ;;
    esac ;;
  *"get namespace"*|*"get secret"*) exit 1 ;;
  # Whatever is piped in (a key, a manifest) is read to its end, as kubectl does; otherwise
  # the writer can meet a closed pipe and the script dies of SIGPIPE before the smoke test.
  *"create secret"*|*" apply "*) cat > /dev/null ;;
  *"label --local"*) cat ;;
  *"create namespace"*) printf 'apiVersion: v1\\nkind: Namespace\\n' ;;
  *port-forward*) echo "Forwarding from 127.0.0.1:9 -> 8080"; exec sleep 30 ;;
  *"version"*) echo 'Client Version: v1.31.4' ;;
esac
exit 0""",
        "helm": f"""{record}
for a in "$@"; do case "$a" in kernel.lanes.*=*) cat "${{a#*=}}" >> {log} ;; esac; done
echo 'v3.16.3+gcfd0749'""",
        "curl": f"{record}\nexit 7",
    }
    path = bare_path(tmp_path, stubs)
    proc = run_script(path, "up", extra={"SORTYARD_REPLICA_CONTEXT": "some-cluster", **PUBLISHED})
    out = proc.stdout + proc.stderr
    assert proc.returncode != 0 and "GET /healthz failed" in out, out
    calls = log.read_text()
    assert "sortyard.ai/replica=true" in calls
    # The fake Plane of a replica made before SY-DEC-027 is deleted by name, in its namespace.
    (retire,) = [line for line in calls.splitlines() if " delete deployment/" in line]
    assert "--context some-cluster --namespace sortyard-smoke" in retire
    for name in (
        "deployment/sortyard-fake-providers",
        "service/sortyard-fake-providers",
        "configmap/sortyard-replica-fakes",
        "configmap/sortyard-replica-lanes",
        "secret/sortyard-replica-plane-read",
    ):
        assert name in retire
    assert "--ignore-not-found" in retire
    create = calls.index("create -f -")
    assert "kind: Namespace" in calls[create:]
    assert "create secret generic sortyard-replica-github-app" in calls
    image, digest = PUBLISHED["SORTYARD_IMAGE"].split("@")
    (install,) = [line for line in calls.splitlines() if " upgrade --install " in line]
    assert "--kube-context some-cluster --namespace sortyard-smoke" in install
    assert f"image.repository={image}" in install and f"image.digest={digest}" in install
    assert "image.tag" not in install
    worker = PUBLISHED["SORTYARD_REPLICA_WORKER_IMAGE"]
    assert f'worker = "{worker}"' in calls and f'ci = "{worker}"' in calls
    assert "docker" not in [line.split()[0] for line in calls.splitlines() if line.strip()]


def test_down_in_an_existing_cluster_deletes_only_a_namespace_up_made(
    tmp_path: pathlib.Path,
) -> None:
    log = tmp_path / "calls.log"
    log.touch()
    stubs = stubs_recording_to(log, "v3.16.3")
    # A namespace without the replica's label (someone else's, or a real install).
    stubs["kubectl"] = f'echo "kubectl $*" >> {log}\necho ""'
    path = bare_path(tmp_path, stubs)
    proc = run_script(path, "down", extra={"SORTYARD_REPLICA_CONTEXT": "some-cluster", **PUBLISHED})
    assert proc.returncode != 0 and "not deleting it" in proc.stderr
    calls = log.read_text().splitlines()
    assert not [c for c in calls if " delete " in f" {c} " or "uninstall" in c], calls
    assert all("--context some-cluster" in c for c in calls if c.startswith("kubectl")), calls
    # Labelled by `up`: the release is uninstalled and that namespace deleted, in that context.
    log.write_text("")
    # The label and the uid are read together; the delete carries that uid as a precondition.
    stubs["kubectl"] = (
        f'echo "kubectl $*" >> {log}\n'
        f'case "$*" in *"delete --raw"*) cat >> {log}; echo >> {log} ;; esac\n'
        # As kubectl prints jsonpath: no final newline.
        'case "$*" in *"namespace sortyard-smoke-credentials "*)'
        " printf 'credentials|sortyard-smoke|5678-uid' ;;"
        " *) printf 'true||1234-uid' ;; esac"
    )
    (tmp_path / "labelled").mkdir()
    path = bare_path(tmp_path / "labelled", stubs)
    proc = run_script(path, "down", extra={"SORTYARD_REPLICA_CONTEXT": "some-cluster", **PUBLISHED})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    calls = log.read_text().splitlines()
    assert any(
        c.startswith("helm --kube-context some-cluster --namespace sortyard-smoke uninstall")
        for c in calls
    ), calls
    # The replica's credential namespace (labelled as its store) is deleted first, the same way.
    credentials, delete = [c for c in calls if " delete " in c]
    assert "--raw /api/v1/namespaces/sortyard-smoke-credentials -f -" in credentials
    assert delete.startswith(
        "kubectl --context some-cluster --namespace sortyard-smoke delete "
        "--raw /api/v1/namespaces/sortyard-smoke -f -"
    ), calls
    body = json.loads(calls[calls.index(delete) + 1])
    assert body["preconditions"] == {"uid": "1234-uid"}
    assert calls.index(delete) > next(i for i, c in enumerate(calls) if "uninstall" in c)
    assert not [c for c in calls if c.startswith("kind")], calls


def test_unknown_command_prints_usage(tmp_path: pathlib.Path) -> None:
    proc = run_script(os.environ["PATH"], "frobnicate")
    assert proc.returncode == 2
    assert "usage" in (proc.stdout + proc.stderr).lower()


def test_cluster_commands_are_pinned_to_the_replica_cluster() -> None:
    """The script never acts on whatever cluster happens to be the current kube-context."""
    text = SCRIPT.read_text()
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        for word in ("kubectl ", "helm "):
            if stripped.startswith(word) and "version" not in stripped:
                raise AssertionError(f"call {word.strip()} through its pinned wrapper: {line}")
    # The context is the replica's kind cluster unless an existing one is named explicitly.
    assert '--context "$CONTEXT"' in text
    assert "CONTEXT=kind-$CLUSTER" in text and "CONTEXT=${SORTYARD_REPLICA_CONTEXT:-}" in text
    # Backgrounded port-forwards exec kubectl, so stopping $! stops kubectl (not just a
    # subshell that would leave it orphaned).
    assert '(exec kubectl --context "$CONTEXT"' in text
    assert 'k port-forward "svc/$1"' not in text
    assert '--kube-context "$CONTEXT"' in text


def test_the_replica_installs_the_chart_itself() -> None:
    text = SCRIPT.read_text()
    assert 'upgrade --install "$RELEASE" "$ROOT/charts/sortyard"' in text
    assert '-f "$ROOT/replica/values.yaml"' in text


def test_kind_node_image_is_pinned_by_digest() -> None:
    config = yaml.safe_load((REPLICA / "kind.yaml").read_text())
    (node,) = config["nodes"]
    assert "@sha256:" in node["image"]


# --- the deployment's shape -----------------------------------------------------------------


def replica_values() -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load((REPLICA / "values.yaml").read_text())
    return data


def test_values_override_only_what_the_replica_must() -> None:
    """Routing and auth stay the chart's: no Service type, no Postgres password, no image
    repository is overridden."""
    values = replica_values()
    assert set(values) <= {"postgres", "image", "engine", "kernel"}
    # The engine is switched on and nothing else: its images, store and settings are the chart's.
    assert values.get("engine", {"enabled": True}) == {"enabled": True}
    # The kernel is switched on and pointed at the replica's outside (the fake GitHub, the App
    # key Secret, the scripted agent) and nothing else: where its workers run, its Role and its
    # service account are the chart's.
    kernel_values = values["kernel"]
    assert set(kernel_values) == {"enabled", "observerIntervalSeconds", "worker", "github"}
    assert set(kernel_values["worker"]) == {"gitUrl", "agents"}
    assert set(kernel_values["github"]) == {"appId", "appKeySecret", "apiUrl"}
    assert "auth" not in values.get("postgres", {})
    assert "repository" not in values.get("image", {})
    assert "api" not in values


def helm_render(*args: str) -> list[dict[str, Any]]:
    assert HELM is not None, "helm not on PATH"
    out = subprocess.run(
        [HELM, "template", "sortyard", str(CHART), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [d for d in yaml.safe_load_all(out) if d]


WORKER_IMAGE = f"ghcr.io/sortyard/sortyard-replica-worker@{DIGEST}"


def replica_render(tmp_path: pathlib.Path) -> list[dict[str, Any]]:
    """The chart as replica.sh installs it: the replica's values, an image tag, and the lane
    file with the worker image it loaded."""
    lane = tmp_path / "lane.toml"
    lane.write_text((REPLICA / "lane.toml").read_text().replace("__WORKER_IMAGE__", WORKER_IMAGE))
    return helm_render(
        "--namespace",
        "sortyard",
        "-f",
        str(REPLICA / "values.yaml"),
        "--set",
        "image.tag=replica-x",
        "--set-file",
        f"kernel.lanes.replica={lane}",
    )


@requires_helm
def test_replica_renders_the_deployment_topology_plus_the_engine_and_the_kernel(
    tmp_path: pathlib.Path,
) -> None:
    default = {(d["kind"], d["metadata"]["name"]): d for d in helm_render()}
    replica = {(d["kind"], d["metadata"]["name"]): d for d in replica_render(tmp_path)}
    assert set(default) < set(replica)
    added = set(replica) - set(default)
    (schema_job,) = [name for kind, name in added if kind == "Job"]
    assert added == {
        ("Deployment", "sortyard-engine"),
        ("Service", "sortyard-engine"),
        ("ConfigMap", "sortyard-engine"),
        ("Job", schema_job),
        ("Deployment", "sortyard-kernel"),
        ("ServiceAccount", "sortyard-kernel"),
        ("Role", "sortyard-kernel"),
        ("RoleBinding", "sortyard-kernel"),
        ("ConfigMap", "sortyard-kernel"),
        ("ConfigMap", "sortyard-lanes"),
        # The API's credential store: its Role on the four credential Secrets the chart makes.
        ("ServiceAccount", "sortyard-api"),
        ("Role", "sortyard-api"),
        ("RoleBinding", "sortyard-api"),
        ("Secret", "sortyard-credential-byos-claude"),
        ("Secret", "sortyard-credential-byos-codex"),
        ("Secret", "sortyard-credential-byok-anthropic"),
        ("Secret", "sortyard-credential-byok-openai"),
        # The credentials namespace each value is a Secret of its own in (R3), and the API's
        # and the kernel's Roles there.
        ("Namespace", "sortyard-credentials"),
        ("Role", "sortyard-api-credentials"),
        ("RoleBinding", "sortyard-api-credentials"),
        ("Role", "sortyard-kernel-credentials"),
        ("RoleBinding", "sortyard-kernel-credentials"),
    }
    # The API Deployment is the deployment's own, image tag aside.
    api_default = default[("Deployment", "sortyard-api")]
    api_replica = replica[("Deployment", "sortyard-api")]
    (c_default,) = api_default["spec"]["template"]["spec"]["containers"]
    (c_replica,) = api_replica["spec"]["template"]["spec"]["containers"]
    assert c_replica["image"] == "ghcr.io/sortyard/sortyard:replica-x"
    c_replica["image"] = c_default["image"]
    # ... and the address of the engine the replica switches on,
    (engine_target,) = [e for e in c_replica["env"] if e["name"] == "SORTYARD_ENGINE_TARGET"]
    assert engine_target["value"] == "sortyard-engine:7233"
    c_replica["env"].remove(engine_target)
    # ... and the lane files of the kernel it switches on, which the API admits against.
    (lanes_dir,) = [e for e in c_replica["env"] if e["name"] == "SORTYARD_LANES_DIR"]
    c_replica["env"].remove(lanes_dir)
    (mount,) = c_replica.pop("volumeMounts")
    assert mount["mountPath"] == lanes_dir["value"]
    (volume,) = api_replica["spec"]["template"]["spec"].pop("volumes")
    assert volume == {"name": mount["name"], "configMap": {"name": "sortyard-lanes"}}
    assert list(api_replica["spec"]["template"]["metadata"].pop("annotations")) == [
        "checksum/lanes"
    ]
    # ... and the namespace its credential Secrets live in, and the account its Role is bound to.
    (namespace,) = [e for e in c_replica["env"] if e["name"] == "SORTYARD_JOBS_NAMESPACE"]
    assert namespace["value"] == "sortyard"
    c_replica["env"].remove(namespace)
    # ... and the namespace each credential value is kept in (R3).
    (values,) = [e for e in c_replica["env"] if e["name"] == "SORTYARD_CREDENTIALS_NAMESPACE"]
    assert values["value"] == "sortyard-credentials"
    c_replica["env"].remove(values)
    assert api_replica["spec"]["template"]["spec"].pop("serviceAccountName") == "sortyard-api"
    assert api_replica == api_default
    assert replica[("Service", "sortyard-api")] == default[("Service", "sortyard-api")]
    # The worker Jobs run in the release's own namespace, under the chart's Role.
    assert replica[("Role", "sortyard-kernel")]["metadata"]["namespace"] == "sortyard"


# --- the kernel half: the lane, the worker image and the fake GitHub -------------------------

REPOSITORY = "replica/app"
CLUSTER = os.environ.get("SORTYARD_REPLICA_CLUSTER")


def github_manifests() -> list[dict[str, Any]]:
    return [d for d in yaml.safe_load_all((REPLICA / "fake-github.yaml").read_text()) if d]


@requires_helm
def test_the_replicas_kernel_starts_on_what_the_chart_and_the_replica_give_it(
    tmp_path: pathlib.Path,
) -> None:
    """The kernel service's own settings loader reads the rendered Deployment, and what it
    reads names the replica's fake GitHub, its lane and its worker image's agent."""
    docs = replica_render(tmp_path)
    values = replica_values()["kernel"]
    app_secret = values["github"]["appKeySecret"]
    secrets = {
        app_secret: {"private-key.pem": PEM.decode()},
        "sortyard-postgres": {"password": "pw"},
    }
    deploy = named(docs, "Deployment", "sortyard-kernel")
    started = as_started(docs, deploy, "kernel", tmp_path, secrets)
    settings = kernel.Settings.from_env({**started, "KUBERNETES_SERVICE_HOST": "10.96.0.1"})
    lane = settings.lanes["replica"]
    assert set(settings.lanes) == {"replica"} and set(lane.repositories) == {REPOSITORY}
    assert lane.worker_image.reference == WORKER_IMAGE
    assert settings.jobs_namespace == "sortyard"
    # The API admits against the same lane.
    api = as_started(docs, named(docs, "Deployment", "sortyard-api"), "api", tmp_path, secrets)
    assert load_lanes(api["SORTYARD_LANES_DIR"]) == settings.lanes

    # The fake GitHub is the API the kernel calls and the git host its workers clone from.
    (service,) = [d for d in github_manifests() if d["kind"] == "Service"]
    base = f"http://{service['metadata']['name']}:{service['spec']['ports'][0]['port']}"
    assert settings.github_api_url == base
    assert settings.worker.git_url == base + "/git/{repository}.git"
    (fake,) = [d for d in github_manifests() if d["kind"] == "Deployment"]
    args = container_of(fake, "fake-github")["command"]
    assert f"--url={base}" in args and f"--app-id={settings.github_app_id}" in args
    assert [a.split("=", 1)[1] for a in args if a.startswith("--repository=")] == [REPOSITORY]
    # One Secret holds the App key: the kernel signs with it, the fake verifies with it.
    volumes = {v["name"]: v for v in fake["spec"]["template"]["spec"]["volumes"]}
    assert volumes["github-app"]["secret"]["secretName"] == app_secret
    script = SCRIPT.read_text()
    assert f"GITHUB_APP_SECRET={app_secret}" in script
    # The fake's files are the ones the script puts in its ConfigMap: the host, the tests'
    # strict fake and the vendored API description, where the fake looks for them.
    assert f"GITHUB_CONFIGMAP={volumes['fakes']['configMap']['name']}" in script
    paths = {item["key"]: item["path"] for item in volumes["fakes"]["configMap"]["items"]}
    assert paths == {
        "fake_github_host.py": "fake_github_host.py",
        "fake_github.py": "tests/fake_github.py",
        "fragment.json": "tests/contracts/github/fragment.json",
    }
    for source in ("replica/fakes/fake_github_host.py", "tests/fake_github.py"):
        assert f'"$ROOT/{source}"' in script and (ROOT / source).is_file()
    assert '"$ROOT/tests/contracts/github/fragment.json"' in script

    # The agent commands are in the worker image the script builds on the Sortyard image.
    dockerfile = (REPLICA / "worker" / "Dockerfile").read_text()
    assert "ARG BASE" in dockerfile and "FROM ${BASE}" in dockerfile
    for mode, argv in settings.worker.agents.items():
        assert argv[0] == "python" and f"COPY agent.py {argv[1]}" in dockerfile and argv[2] == mode
    assert '--build-arg BASE="$IMAGE_REPO:$TAG"' in script
    # What the script admits is an item of this lane and repository.
    assert f"LANE={lane.name}\n" in script and f"LANE_REPOSITORY={REPOSITORY}\n" in script


def test_up_runs_the_lane_after_the_smoke_test_and_the_lane_checks_both_sides() -> None:
    text = SCRIPT.read_text()
    up = text.split("\nup() {", 1)[1].split("\n}", 1)[0]
    steps = [line.strip() for line in up.splitlines()]
    wanted = [
        "build_image",
        "retire_fake_providers",
        "deploy_fake_github",
        "deploy_chart",
        "smoke",
        "lane",
    ]
    assert [step for step in steps if step in wanted] == wanted
    lane = text.split("\nlane() {", 1)[1].split("\n}\n", 1)[0]
    # Both items are waited to `merged` in Sortyard, read as merged through the API and checked
    # as merged on GitHub; between the second's admission and its merge, the kernel pod is
    # deleted.
    order = [
        'admit "$first"',
        'wait_item "$first" merged',
        'merged_via_api "$first"',
        'merged_on_github "$first"',
        'admit "$second"',
        # Mid-item is checked, not assumed: in `building` with a worker Job running, or fail.
        "[[ $state == building ]] && ((active > 0)) ||",
        'k delete "$pod"',
        'wait_item "$second" merged',
        'merged_via_api "$second"',
        'merged_on_github "$second"',
    ]
    at = [lane.index(step) for step in order]
    assert at == sorted(at)


def load_module(name: str, path: pathlib.Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def github(tmp_path: pathlib.Path) -> Iterator[tuple[str, Any]]:
    """The replica's fake GitHub, serving on a free local port: its URL and its host."""
    module = load_module("fake_github_host", REPLICA / "fakes" / "fake_github_host.py")
    server, host = module.make_server(
        "127.0.0.1",
        0,
        app_id=APP_ID,
        public_key=KEY.public_key(),
        root=tmp_path / "git",
        repositories=[REPOSITORY],
    )
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", host
    finally:
        server.shutdown()
        server.server_close()


def get_json(url: str) -> Any:
    with urllib.request.urlopen(url, timeout=10) as response:
        return json.load(response)


def test_the_real_github_client_and_the_real_worker_use_the_fake_github_unchanged(
    github: tuple[str, Any], tmp_path: pathlib.Path
) -> None:
    """What the replica's kernel and worker Jobs do against the fake, done here without a
    cluster: the real client mints tokens as the App, the real worker entry point clones,
    runs the replica's scripted agent and pushes over git with such a token, and the pull
    request the client then opens and merges is of the pushed commit."""
    url, host = github
    client = CheckOutput(APP_ID, PEM, base_url=url)
    lane = capabilities.load(
        (REPLICA / "lane.toml").read_text().replace("__WORKER_IMAGE__", WORKER_IMAGE)
    )
    agent = [sys.executable, str(REPLICA / "worker" / "agent.py")]
    config = WorkerConfig(
        agents={mode: [*agent, mode] for mode in ("build", "fix", "review")},
        git_url=f"{url}/git/{{repository}}.git",
    )
    work = Work(lane, REPOSITORY, {"outcome": "a change is made"})
    runs = iter(range(100))

    def worker(mode: str, item: str, token: str) -> tuple[int, dict[str, Any]]:
        # The stay's outcomes as the shipped one-pass table gives them (SY-DEC-043).
        takes = sorted(shipped().state("building").next) if mode == "build" else None
        detail = {"outcomes": takes} if takes else {}
        call = {"tenant": "ws", "item": item, "dispatch": 1, "detail": detail}
        made = brief(mode, work, call, config)
        status, text = run_worker(tmp_path / f"job-{next(runs)}", made, token)
        return status, json.loads(text)

    write = client.token(REPOSITORY, {"contents": "write"})
    status, built = worker("build", "R-1", write.value)
    assert status == 0 and built["outcome"] == "built", built
    assert "proof" not in built  # I123: the evidence is CI, not the worker
    # GitHub shows what was pushed: the pull request the client opens is of that commit.
    pulls = client.token(REPOSITORY, {"contents": "write", "pull_requests": "write"})
    client.open_pull(pulls, REPOSITORY, branch="sortyard/R-1", base="main", title="R-1", body="")
    pull = client.find_pull(pulls, REPOSITORY, "sortyard/R-1")
    assert pull is not None and pull.open and pull.head == built["head"]
    # A reviewer's token reads; the scripted agent approves the head it was given.
    read = client.token(REPOSITORY, {"contents": "read", "pull_requests": "read"})
    status, reviewed = worker("review", "R-1", read.value)
    assert status == 0 and reviewed == {"outcome": "approved", "head": built["head"]}
    # The git host takes a token as GitHub would: a read token does not push, and a token
    # the App never minted does not even clone.
    status, refused = worker("build", "R-2", read.value)
    assert status == 1 and refused["outcome"] == "failed" and "push" in refused["reason"]
    status, refused = worker("build", "R-3", "ghs_" + "0" * 36)
    assert status == 1 and refused["outcome"] == "failed" and "clone" in refused["reason"]
    assert client.find_pull(pulls, REPOSITORY, "sortyard/R-2") is None

    assert client.merge(pulls, REPOSITORY, pull.number, pull.head, "squash")
    # What the replica's smoke test reads, without a credential.
    report = get_json(f"{url}/_fake/pull?repository={REPOSITORY}&branch=sortyard/R-1")
    assert report["merged"] is True and report["open"] is False and report["pushed"] is True
    assert report["head"] == built["head"]
    with pytest.raises(urllib.error.HTTPError) as missing:
        get_json(f"{url}/_fake/pull?repository={REPOSITORY}&branch=sortyard/R-2")
    assert missing.value.code == 404
    state = get_json(f"{url}/_fake/state")
    assert state["violations"] == [] and state["git"]["pushes"] == 1
    assert state["git"]["refused"] >= 2 and state["tokens"] == 3
    host.fake.verify()


def smoke_function(name: str) -> str:
    """One shell function of replica.sh, as its text."""
    found = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", SCRIPT.read_text(), re.M | re.S)
    assert found is not None, name
    return found[0]


def merged_on_github(
    url: str, item: str, position: str, pushed: str, records: int = 1, bound: int = 1
) -> subprocess.CompletedProcess[str]:
    """The smoke's own `merged_on_github ITEM`, with the database's answers given (the item's
    admission position, how many push records it has and the branch the latest names, how many
    run bindings it has) and GETs sent straight to the fake GitHub instead of through a
    port-forward."""
    script = "\n".join(
        [
            "set -euo pipefail",
            "die() { printf 'replica: %s\\n' \"$*\" >&2; exit 1; }",
            "psql_value() { case $1 in *'count(*) FROM sortyard.audit_log'*)"
            ' printf %s "$RECORDS" ;; *run_binding*) printf %s "$BOUND" ;;'
            ' *audit_log*) printf %s "$PUSHED" ;; *) printf %s "$POSITION" ;; esac; }',
            'github_get() { "$PYTHON" -I -c "$GET" "$URL$1" || die "fake GitHub: GET $1 failed"; }',
            smoke_function("admission_branch"),
            smoke_function("merged_on_github"),
            f"LANE_REPOSITORY={REPOSITORY} LANE_WORKSPACE=ws",
            'merged_on_github "$ITEM"',
        ]
    )
    return subprocess.run(
        ["bash", "-c", script],
        env={
            **os.environ,
            **{"URL": url, "ITEM": item, "POSITION": position, "PUSHED": pushed},
            **{"RECORDS": str(records), "BOUND": str(bound)},
            # curl -fsS: the body, or failure on an HTTP error.
            "PYTHON": sys.executable,
            "GET": "import sys, urllib.request as u; print(u.urlopen(sys.argv[1]).read().decode())",
        },
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_the_smoke_finds_the_pull_request_of_the_admissions_branch(
    github: tuple[str, Any], tmp_path: pathlib.Path
) -> None:
    """sy-replica-smoke-red-since-1216: a worker Job pushes the item's admission branch,
    sy/<item>@a<admission> (#387), and the kernel opens and merges its pull request; the
    smoke's check finds that pull request merged on the pushed commit. Its push record naming
    any other branch fails the smoke."""
    url, _host = github
    client = CheckOutput(APP_ID, PEM, base_url=url)
    lane = capabilities.load(
        (REPLICA / "lane.toml").read_text().replace("__WORKER_IMAGE__", WORKER_IMAGE)
    )
    agent = [sys.executable, str(REPLICA / "worker" / "agent.py")]
    config = WorkerConfig(
        agents={mode: [*agent, mode] for mode in ("build", "fix", "review")},
        git_url=f"{url}/git/{{repository}}.git",
    )
    branch = "sy/replica-1-a@a7"
    work = Work(lane, REPOSITORY, {"outcome": "a change is made"}, branch=branch)
    takes = sorted(shipped().state("building").next)
    call = {"tenant": "ws", "item": "replica-1-a", "dispatch": 1, "detail": {"outcomes": takes}}
    write = client.token(REPOSITORY, {"contents": "write"})
    status, text = run_worker(tmp_path / "job", brief("build", work, call, config), write.value)
    built = json.loads(text)
    assert status == 0 and built["outcome"] == "built", built
    pulls = client.token(REPOSITORY, {"contents": "write", "pull_requests": "write"})
    client.open_pull(pulls, REPOSITORY, branch=branch, base="main", title="a", body="")
    pull = client.find_pull(pulls, REPOSITORY, branch)
    assert pull is not None and pull.head == built["head"]
    assert client.merge(pulls, REPOSITORY, pull.number, pull.head, "squash")

    done = merged_on_github(url, "replica-1-a", "7", branch)
    assert done.returncode == 0, done.stdout + done.stderr
    said = re.fullmatch(r" +replica-1-a merged: (\{.*\})\n", done.stdout)
    assert said is not None, done.stdout
    report = json.loads(said[1])
    assert report["branch"] == branch and report["head"] == built["head"]
    assert report["merged"] is True and report["pushed"] is True and report["open"] is False

    # A push record of another branch than the admission's is not taken.
    done = merged_on_github(url, "replica-1-a", "7", "sortyard/replica-1-a")
    assert done.returncode != 0 and "not its admission's sy/replica-1-a@a7" in done.stderr
    # A push record naming no branch is not taken either.
    done = merged_on_github(url, "replica-1-a", "7", "")
    assert done.returncode != 0 and "names branch '', not its admission's" in done.stderr
    # An item whose runs are unbound (the replica's operator is no workspace member) has no push
    # record: its pull request is found on its admission's branch all the same.
    done = merged_on_github(url, "replica-1-a", "7", "", records=0, bound=0)
    assert done.returncode == 0, done.stdout + done.stderr
    assert json.loads(done.stdout.split(" merged: ", 1)[1])["branch"] == branch
    # A bound item with no push record is not taken.
    done = merged_on_github(url, "replica-1-a", "7", "", records=0, bound=1)
    assert done.returncode != 0 and "has a bound run (1) but no push record" in done.stderr


@pytest.fixture
def api() -> Iterator[Any]:
    yield from running_api()


@requires_postgres
def test_the_replicas_admit_script_admits_an_item_through_the_api(
    api: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The replica's declaration (replica/bootstrap.toml) and replica/admit.py, run as the
    replica runs them in the API pod: `sortyard-api --bootstrap` makes the operator, and the
    script admits through the API's own door, which checks the item against its lanes."""
    module = load_module("replica_admit", REPLICA / "admit.py")
    script = SCRIPT.read_text()
    workspace, project, binding, on_behalf_of = (
        re.search(rf"^{name}=(\S+)$", script, re.MULTILINE).group(1)  # type: ignore[union-attr]
        for name in ("LANE_WORKSPACE", "LANE_PROJECT", "LANE_BINDING", "LANE_ON_BEHALF_OF")
    )
    database = dict(part.split("=", 1) for part in api.conninfo.split())["dbname"]
    for name, value in {
        "SORTYARD_API_PORT": api.base.rsplit(":", 1)[1],
        "SORTYARD_DATABASE_HOST": os.environ["PGHOST"],
        "SORTYARD_DATABASE_PORT": os.environ.get("PGPORT", "5432"),
        "SORTYARD_DATABASE_NAME": database,
    }.items():
        monkeypatch.setenv(name, value)

    def stored(item: str) -> list[tuple[Any, ...]]:
        with api.db() as conn:
            rows: list[tuple[Any, ...]] = conn.execute(
                "SELECT s.lane, s.repository FROM sortyard.item AS i JOIN sortyard.item_spec AS s"
                " ON (s.workspace_id, s.item_id) = (i.workspace_id, i.id)"
                " WHERE i.workspace_id = %s AND i.id = %s",
                [workspace, item],
            ).fetchall()
        return rows

    def admit(item: str, lane: str = "example") -> int:
        code: int = module.main(
            ["admit.py", item, "example/app", lane, workspace, project, binding, on_behalf_of]
        )
        return code

    # The script makes no operator: before the bootstrap there is no binding to get a token for.
    with pytest.raises(ValueError):
        admit("replica-1-a")
    declaration = str(REPLICA / "bootstrap.toml")
    assert api_service.main(["--bootstrap", declaration]) == 0
    assert f"created role_binding {binding} (operator for operator" in capsys.readouterr().out
    # The API of the harness runs the shipped example lane.
    assert admit("replica-1-a") == 0
    assert capsys.readouterr().out.startswith("201 ")
    assert stored("replica-1-a") == [("example", "example/app")]
    # Again, as a second `replica.sh lane` does: nothing is made twice.
    assert api_service.main(["--bootstrap", declaration]) == 0
    assert all(line.startswith("unchanged ") for line in capsys.readouterr().out.splitlines())
    assert admit("replica-1-a") == 0
    assert capsys.readouterr().out.startswith("200 ")
    assert admit("replica-1-b") == 0
    # The API refuses what its lanes do not declare, and the script says so.
    assert admit("replica-1-c", "no-such-lane") == 1
    assert capsys.readouterr().out.rsplit("\n", 2)[-2].startswith("422 ")
    assert stored("replica-1-c") == []
    # replica/read.py reads through the same door, as the same operator: the item it admitted,
    # and a refusal for one that is not there.
    reader = load_module("replica_read", REPLICA / "read.py")
    assert (
        reader.main(
            ["read.py", f"/v1/workspaces/{workspace}/items/replica-1-a", binding, on_behalf_of]
        )
        == 0
    )
    status, reply = capsys.readouterr().out.split(" ", 1)
    assert status == "200" and json.loads(reply)["id"] == "replica-1-a"
    assert '"state": ' in reply  # the shape replica.sh's merged_via_api matches
    assert (
        reader.main(
            ["read.py", f"/v1/workspaces/{workspace}/items/replica-1-c", binding, on_behalf_of]
        )
        == 1
    )
    assert capsys.readouterr().out.startswith("404 ")


# The cluster `up` drives, as its kubectl, kind, docker, helm and curl show it: the tools and the
# cluster are played, nothing of Sortyard's is. Namespaces keep the labels they are made with;
# `port-forward` binds the port asked for (or fails as kubectl does) and relays to the API or the
# fake GitHub until it is killed; `exec` runs the API pod's `sortyard-api` and scripts as they are
# and asks the replica's database itself; the kernel pod is the `sortyard-kernel` process
# `Replica` keeps running, and deleting it ends that process; the worker Jobs are those the
# kernel made. The images, the rollouts and the engine server's own tables are canned.
CLUSTER_STUB = r"""
import os, sys  # the rest where it is used: `up` starts this some hundred times

tool, args = sys.argv[1], sys.argv[2:]
said = " ".join(args)
here = os.environ["STUB_DIR"]
spaces, made = (f"{here}/{name}" for name in ("namespaces.json", "cluster"))
with open(f"{here}/calls.log", "a") as log:
    print(tool, said, file=log)


def known():
    import json

    return json.load(open(spaces)) if os.path.exists(spaces) else {}


def keep(namespaces):
    import json

    with open(spaces, "w") as file:
        json.dump(namespaces, file)


def relay(source, sink):
    while data := source.recv(65536):
        sink.sendall(data)
    sink.shutdown(1)


def port_forward():
    import socket, threading

    local = int(args[-1].split(":")[0] or 0)
    github = "svc/sortyard-fake-github" in args
    port = int(os.environ["STUB_GITHUB_PORT" if github else "SORTYARD_API_PORT"])
    door = socket.socket()
    door.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        door.bind(("127.0.0.1", local))
    except OSError:
        sys.exit(
            f"Unable to listen on port {local}: Listeners failed to create with the following "
            f"errors: [unable to create listener: Error listen tcp4 127.0.0.1:{local}: bind: "
            "address already in use]\nerror: unable to listen on any of the requested ports"
        )
    door.listen()
    with open(f"{here}/forwards", "a") as pids:
        print(os.getpid(), file=pids)
    print(f"Forwarding from 127.0.0.1:{door.getsockname()[1]} -> 8080", flush=True)
    while True:
        near, far = door.accept()[0], socket.create_connection(("127.0.0.1", port))
        for pair in ((near, far), (far, near)):
            threading.Thread(target=relay, args=pair, daemon=True).start()


def namespace():
    import json

    if "--dry-run=client" in args:
        return json.dumps({"name": args[args.index("--dry-run=client") - 1], "labels": {}})
    if "--local" in args:
        given = json.load(sys.stdin)
        given["labels"] |= dict(a.split("=", 1) for a in args if a.startswith("sortyard.ai/"))
        return json.dumps(given)
    if "get" in args:
        if (name := args[args.index("get") + 2]) not in known():
            sys.exit("Error from server (NotFound): namespaces not found")
        labels = known()[name]
        role, of = (labels.get(f"sortyard.ai/{key}", "") for key in ("replica", "replica-of"))
        return f"{role}|{of}|uid-1"
    given = json.load(sys.stdin)
    keep({given["name"]: given["labels"]} | known())


def psql():
    database, query = args[-3], args[-1]
    if database == "sortyard":
        name = os.environ["SORTYARD_DATABASE_NAME"]
        os.execvp("psql", ["psql", "-X", "-q", "-tA", name, "-c", query])
    if database == "temporal":
        return "1.0"  # the schema version of the engine server's own database
    # The item workflows named, counted by the engine itself: this one keeps no Postgres.
    return python(COUNT_WORKFLOWS, *query.split("'")[1::2])


COUNT_WORKFLOWS = '''
import asyncio, os, sys
from sortyard.engine import Engine

async def main():
    engine = await Engine.connect(os.environ["SORTYARD_ENGINE_TARGET"])
    print(len([await engine.recorded(workflow) for workflow in sys.argv[1:]]))

asyncio.run(main())
'''


def python(script, *rest):
    import subprocess

    sys.exit(subprocess.run([sys.executable, "-", *rest], input=script, text=True).returncode)


def worker_jobs():
    import json
    from urllib.request import Request, urlopen

    space = os.environ["SORTYARD_JOBS_NAMESPACE"]
    url = f"{os.environ['SORTYARD_KUBE_URL']}/apis/batch/v1/namespaces/{space}/jobs"
    token = open(os.environ["SORTYARD_KUBE_TOKEN_FILE"]).read().strip()
    asked = Request(
        f"{url}?labelSelector={args[args.index('--selector') + 1]}",
        headers={"Authorization": f"Bearer {token}"},
    )
    with urlopen(asked, timeout=10) as response:
        jobs = json.load(response)["items"]
    return "\n".join(str(job["status"].get("active", "")) for job in jobs)


def kubectl():
    if "port-forward" in args:
        return port_forward()
    if "psql" in args:
        return psql()
    if "sortyard-api" in args:
        command = ["-m", "sortyard.services.api", *args[args.index("sortyard-api") + 1 :]]
        os.execv(sys.executable, [sys.executable, *command])
    if "python" in args:
        return python(sys.stdin.read(), *args[args.index("python") + 2 :])
    if "jobs" in args:
        return worker_jobs()
    if "namespace" in args or args[-3:] == ["create", "-f", "-"] or "--local" in args:
        return namespace()
    if args[-3:] == ["apply", "-f", "-"] or "--from-file=" in said or "--server-side" in args:
        given = "" if "--dry-run=client" in args else sys.stdin.read()
        if given.startswith('{"name"'):
            keep({given.split('"')[3]: {}} | known())
        return "{}"
    if "pods" in args or "pod/kernel-" in said:
        pod, pid = open(f"{here}/kernel-pod").read().split()
        if "pods" in args:
            return pod
        if pod not in args:
            sys.exit("Error from server (NotFound): pods not found")
        if "delete" in args:
            os.kill(int(pid), 15)  # as the kubelet ends a deleted pod
        return pod
    return "Client Version: v1.31.4" if "version" in args else "1"


def kind():
    if "create" in args:
        open(made, "w").close()
    if "clusters" in args:
        return os.environ["SORTYARD_REPLICA_CLUSTER"] if os.path.exists(made) else ""
    return "kind v0.25.0"


def curl():
    from urllib.request import urlopen

    with urlopen(args[-1], timeout=10) as response:
        return response.read().decode()


answers = {
    "kubectl": kubectl,
    "kind": kind,
    "curl": curl,
    "docker": lambda: "sha256:" + "a" * 64,
    "helm": lambda: "v3.16.3+gcfd0749",
}
print(answers[tool]() or "")
"""


class Replica:
    """What runs behind the stubbed tools: Sortyard as it is, on the world of the lane runtime
    tests (tests/runtime_harness.py: the API, the engine and a cluster whose Jobs run the real
    worker), with the replica's own lane, scripted agent and fake GitHub."""

    def __init__(self, w: World, github: tuple[str, Any]) -> None:
        self.world, (self.github, host) = w, github
        # The fake GitHub `up` deploys is this world's; it runs no checks, as the lane has none.
        w.fake, w.repo, w.bare = host.fake, host.repos[REPOSITORY], host.bare(REPOSITORY)
        w.ci_held = True
        w.env["SORTYARD_GITHUB_API_URL"] = self.github
        w.env["SORTYARD_OBSERVER_INTERVAL_SECONDS"] = "0.05"
        script = json.dumps([sys.executable, str(REPLICA / "worker" / "agent.py")])[:-1]
        (w.root / "worker.toml").write_text(
            f'git-url = "{self.github}/git/{{repository}}.git"\n[agents]\n'
            + "".join(f'{mode} = {script}, "{mode}"]\n' for mode in ("build", "fix", "review"))
        )
        self.pods = 0
        self.survived: set[str] = set()  # the items there when a kernel pod was deleted

    def items(self) -> set[str]:
        with self.world.connect() as conn:
            query = "SELECT id FROM sortyard.item WHERE workspace_id = 'ws-replica-lane'"
            return {row[0] for row in conn.execute(query)}

    def start_kernel(self) -> subprocess.Popen[bytes]:
        self.pods += 1
        with (self.world.root / "kernel.log").open("ab") as log:
            kernel_pod = subprocess.Popen(
                [sys.executable, "-m", "sortyard.services.kernel"],
                env={**os.environ, **self.world.env},
                stdout=log,
                stderr=log,
            )
        named = self.world.root / "kernel-pod.new"
        named.write_text(f"pod/kernel-{self.pods} {kernel_pod.pid}")
        named.replace(self.world.root / "kernel-pod")
        return kernel_pod

    async def run_until(self, done: asyncio.Future[None]) -> None:
        """The cluster at work: a deleted kernel pod is replaced and the Jobs' pods run, but the
        build of each second item (`-b`) lasts until the kernel pod is deleted under it."""
        kernel_pod = self.start_kernel()
        try:
            while not done.done():
                if (ended := kernel_pod.poll()) is not None:
                    said = (self.world.root / "kernel.log").read_text()
                    assert ended == 0, said
                    self.survived |= self.items()
                    kernel_pod = self.start_kernel()
                self.world.held = {i for i in self.items() - self.survived if i.endswith("-b")}
                await self.world.turn()
                await asyncio.sleep(0.05)
        finally:
            kernel_pod.kill()
            kernel_pod.wait(30)


@requires_postgres
def test_up_ends_with_an_address_and_a_token_that_sign_in_and_no_other_replica_gets_one(
    github: tuple[str, Any], tmp_path: pathlib.Path
) -> None:
    """A stranger's way into the console: `replica.sh up` ends with an address and a token, and
    once it has returned that token, sent to that address, is a session of the replica's
    operator, though another service has port 8080. `replica.sh console`, run by itself on that
    replica, gives a new token and an address that do the same. The items `up` sees merged on the
    way are merged by the real kernel, the second across the end of its pod. In a CI run no token
    is written, and for a replica in an existing cluster `console` refuses, also when that cluster
    has the name and namespace of the default one; no token is then issued at all."""
    (tmp_path / "cluster.py").write_text(CLUSTER_STUB)
    stub = f'exec {sys.executable} -S {tmp_path}/cluster.py "${{0##*/}}" "$@"'
    path = bare_path(tmp_path, {tool: stub for tool in TOOLS})
    log = tmp_path / "calls.log"
    env = {
        "STUB_GITHUB_PORT": github[0].rsplit(":", 1)[1],
        "STUB_DIR": str(tmp_path),
        "SORTYARD_REPLICA_TIMEOUT": "120",  # each wait ends before `run_script` gives up
        # A cluster name of this run's own: the script ends that replica's old port-forward.
        "SORTYARD_REPLICA_CLUSTER": tmp_path.name,
        "CI": "",
        "GITHUB_ACTIONS": "",
    }

    def refused(command: str, **extra: str) -> subprocess.CompletedProcess[str]:
        log.write_text("")
        proc = run_script(path, command, extra={**env, **extra}, timeout=180)
        out = proc.stdout + proc.stderr
        assert "no console token was issued" in out and "token:" not in out, out
        assert "sy_" not in out and "--issue-operator-token" not in log.read_text(), out
        return proc

    def signed_in(command: str) -> str:
        """The token `command` printed, once it signed in at the address it printed."""
        proc = run_script(path, command, extra=env, timeout=180)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        address = re.search(r"address: (http://\S+)/console/\n", proc.stdout)
        token = re.search(r"token: +(\S+)\n", proc.stdout)
        assert address and token and "To sign in" in proc.stdout, proc.stdout
        request = urllib.request.Request(
            f"{address[1]}/v1/session", headers={"Authorization": f"Bearer {token[1]}"}
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            session = json.load(response)
        assert (session["workspace_id"], session["role"]) == ("ws-replica-lane", "operator")
        return token[1]

    def stranger() -> None:
        with socket.socket() as other:
            with contextlib.suppress(OSError):  # taken already: then it is another's all the same
                other.bind(("127.0.0.1", 8080))
                other.listen()
            try:
                assert signed_in("up") != signed_in("console")  # each prints a token of its own

                assert refused("up", GITHUB_ACTIONS="true").returncode == 0
                assert refused("console", CI="true").returncode != 0
                existing = {"SORTYARD_REPLICA_CONTEXT": "some-cluster", **PUBLISHED}
                assert refused("console", **existing).returncode != 0
                # As `up` labels its namespace in an existing cluster, and as a hand-made one is.
                for labels in ({"sortyard.ai/replica": "true"}, {}):
                    (tmp_path / "namespaces.json").write_text(json.dumps({"sortyard": labels}))
                    assert refused("console").returncode != 0
                # Nor does `up` on that cluster make it its own.
                assert refused("up").returncode == 0
            finally:
                forwards = tmp_path / "forwards"
                for pid in forwards.read_text().split() if forwards.exists() else ():
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(int(pid), signal.SIGKILL)

    async def scenario() -> None:
        lane = (REPLICA / "lane.toml").read_text().replace("__WORKER_IMAGE__", WORKER_IMAGE)
        async with world(tmp_path, adopted=None, more_lanes={"replica": lane}) as w:
            replica = Replica(w, github)
            env.update(w.env, SORTYARD_API_PORT=w.api.base.rsplit(":", 1)[1])
            said = asyncio.ensure_future(asyncio.to_thread(stranger))
            try:
                await replica.run_until(said)
            finally:
                await said

    asyncio.run(scenario())


@requires_postgres
def test_the_smoke_takes_the_admissions_branch_of_an_item_its_operator_admitted(
    api: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """sy-replica-smoke-red-since-1216: the replica admits as its bootstrap operator, which is
    no workspace member, so the item's runs are unbound and its worker's push leaves no push
    record (`record_worker_acts`). The smoke's own `admission_branch`, reading this database as
    it reads the replica's, names the admission's branch, sy/<item>@a<n>; once the item has a
    push record, it is that record's branch that must match."""
    from sortyard import credential_precedence
    from sortyard.api import store

    module = load_module("replica_admit", REPLICA / "admit.py")
    script = SCRIPT.read_text()
    workspace, project, binding, on_behalf_of = (
        re.search(rf"^{name}=(\S+)$", script, re.MULTILINE).group(1)  # type: ignore[union-attr]
        for name in ("LANE_WORKSPACE", "LANE_PROJECT", "LANE_BINDING", "LANE_ON_BEHALF_OF")
    )
    database = dict(part.split("=", 1) for part in api.conninfo.split())["dbname"]
    for name, value in {
        "SORTYARD_API_PORT": api.base.rsplit(":", 1)[1],
        "SORTYARD_DATABASE_HOST": os.environ["PGHOST"],
        "SORTYARD_DATABASE_PORT": os.environ.get("PGPORT", "5432"),
        "SORTYARD_DATABASE_NAME": database,
    }.items():
        monkeypatch.setenv(name, value)
    assert api_service.main(["--bootstrap", str(REPLICA / "bootstrap.toml")]) == 0
    item = "replica-2-a"
    args = ["admit.py", item, "example/app", "example", workspace, project, binding, on_behalf_of]
    assert module.main(args) == 0
    with api.db() as conn:
        (position,) = conn.execute(
            "SELECT position FROM sortyard.item WHERE workspace_id = %s AND id = %s",
            [workspace, item],
        ).fetchone()
        # The lane runtime's record of the build stay: no member admitted it, so no binding;
        # and its worker's push is then not recorded.
        run = credential_precedence.record_stage_run(
            conn, workspace_id=workspace, item_id=item, stage="build", dispatch=1
        )
        assert run is None
        acts = {"pushed": "a" * 40, "branch": f"sy/{item}@a{position}", "report": "built"}
        done = credential_precedence.record_worker_acts(
            conn,
            workspace_id=workspace,
            item_id=item,
            stage="build",
            dispatch=1,
            attempt=1,
            job="job-1",
            acts=acts,
        )
        assert done == []

    def admission_branch() -> subprocess.CompletedProcess[str]:
        lines = [
            "set -euo pipefail",
            "die() { printf 'replica: %s\\n' \"$*\" >&2; exit 1; }",
            'psql_value() { psql -X -q -tA "$CONNINFO" -c "$1"; }',
            smoke_function("admission_branch"),
            f"LANE_WORKSPACE={workspace}",
            f"admission_branch {item}",
        ]
        return subprocess.run(
            ["bash", "-c", "\n".join(lines)],
            env={**os.environ, "CONNINFO": api.conninfo},
            capture_output=True,
            text=True,
            timeout=60,
        )

    found = admission_branch()
    assert found.returncode == 0, found.stderr
    assert found.stdout == f"sy/{item}@a{position}"

    # A push record naming no branch fails the smoke, as one naming another branch does.
    with api.db() as conn:
        (created,) = conn.execute(
            "SELECT doc FROM sortyard.audit_log WHERE workspace_id = %s AND action = 'create'"
            " AND doc -> 'object' ->> 'id' = %s",
            [workspace, item],
        ).fetchone()
        unnamed = {**created, "id": "audit-unnamed-push", "action": "push"}
        store.insert(conn, "audit_log", {**unnamed, "before": None, "after": {"head": "a" * 40}})
    found = admission_branch()
    assert found.returncode != 0
    assert f"names branch '', not its admission's sy/{item}@a{position}" in found.stderr


def test_the_smoke_test_checks_the_kernel_and_an_operator_read_through_the_api() -> None:
    """With the shadow conductor gone (SY-DEC-027) the smoke test proves what runs: the API's
    health, readiness and services, the migrations, the engine answering the API pod, the
    kernel rolled out with a replica available, and an operator made by the bootstrap command
    reading through the API."""
    text = SCRIPT.read_text()
    smoke = text.split("\nsmoke() {", 1)[1].split("\n}\n", 1)[0]
    order = [
        'curl -fsS "$api/healthz"',
        'curl -fsS "$api/readyz"',
        "sortyard.schema_migration",
        "engine at {target} answered",
        'k rollout status "deployment/$RELEASE-kernel"',
        "availableReplicas",
        "\n    bootstrap\n",
        'api_read "/v1/workspaces/$LANE_WORKSPACE/item-projects"',
    ]
    at = [smoke.index(step) for step in order]
    assert at == sorted(at)
    # Nothing of the shadow conductor is waited for or checked any more; the script names its
    # fake providers only to delete them (retire_fake_providers).
    assert "shadow" not in smoke.lower() and "plane" not in smoke.lower()
    assert "shadow-conductor" not in text and "fake_plane" not in text
    assert 'deployment/$RELEASE-api" -- python - "$1" "$LANE_BINDING"' in text
    assert '<"$ROOT/replica/read.py"' in text


def test_the_replica_gets_its_operator_from_the_bootstrap_command() -> None:
    """replica.sh makes the workspace, project and operator with `sortyard-api --bootstrap`
    before it admits, and neither it nor admit.py writes a row for them."""
    script = SCRIPT.read_text()
    lane = script.split("\nlane() {", 1)[1].split("\n}\n", 1)[0]
    assert "sortyard-api --bootstrap -" in script and '<"$ROOT/replica/bootstrap.toml"' in script
    assert re.search(r"^    bootstrap$", lane, re.MULTILINE)
    assert lane.index("\n    bootstrap\n") < lane.index('admit "$first"')
    for source in (script, (REPLICA / "admit.py").read_text()):
        assert "INSERT INTO" not in source and "ensure_workspace" not in source


@pytest.mark.skipif(
    not CLUSTER,
    reason="needs a booted replica: run `replica/replica.sh up`, then set "
    "SORTYARD_REPLICA_CLUSTER to its kind cluster's name (slow.yml does)",
)
def test_the_replica_admits_an_item_on_the_engine_on_postgres_and_sees_it_merged_then_again_after_the_kernel_pod_is_deleted_mid_item() -> (  # noqa: E501
    None
):
    """The replica admits an item on the engine on Postgres and sees it merged, then again
    after the kernel pod is deleted mid-item."""
    assert CLUSTER is not None
    kubectl = ["kubectl", "--context", f"kind-{CLUSTER}", "--namespace", "sortyard"]

    def deployment(name: str) -> dict[str, Any]:
        out = subprocess.run(
            [*kubectl, "get", "deployment", name, "-o", "json"],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        ).stdout
        found: dict[str, Any] = json.loads(out)
        return found

    # The engine the kernel runs on stores to Postgres, and is the chart's.
    engine = {e["name"]: e for e in container_of(deployment("sortyard-engine"), "engine")["env"]}
    assert engine["DB"]["value"] == "postgres12"
    assert engine["POSTGRES_SEEDS"]["value"] == "sortyard-postgres"
    served = {e["name"]: e for e in container_of(deployment("sortyard-kernel"), "kernel")["env"]}
    assert served["SORTYARD_ENGINE_TARGET"]["value"] == "sortyard-engine:7233"

    done = subprocess.run(
        [str(SCRIPT), "lane"],
        env={**os.environ, "SORTYARD_REPLICA_CLUSTER": CLUSTER},
        capture_output=True,
        text=True,
        timeout=1500,
    )
    out = done.stdout
    assert done.returncode == 0, out[-3000:] + done.stderr[-6000:]
    # Two items, each merged in Sortyard (the script waited for that) and on GitHub, as a
    # pull request of the commit a worker Job pushed.
    merged = re.findall(r"^ +(replica-\d+-[ab]) merged: (\{.*\})$", out, re.MULTILINE)
    assert [item[-1] for item, _ in merged] == ["a", "b"], out
    for item, report in merged:
        told = json.loads(report)
        # Its admission's branch (#387): sy/<item>@a<admission>.
        assert re.fullmatch(rf"sy/{item}@a\d+", told["branch"]), told
        assert told["merged"] is True and told["pushed"] is True and told["open"] is False
    # The kernel pod was deleted while the second item was in work, and another pod took over.
    # Mid-item: the script read the item in `building` with its build Job running, then deleted
    # the pod (it fails before deleting otherwise).
    deleted = re.search(
        r"deleted (pod/\S+) with (\S+) in '([\w-]*)' \(worker Jobs running: (\d+)\)", out
    )
    assert deleted is not None, out
    assert deleted[2] == merged[1][0] and deleted[3] == "building" and int(deleted[4]) >= 1
    pods = subprocess.run(
        [*kubectl, "get", "pods", "-l", "app.kubernetes.io/component=kernel", "-o", "name"],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout.split()
    assert pods and deleted[1] not in pods
    assert "engine: 2 item workflows in Postgres" in out
