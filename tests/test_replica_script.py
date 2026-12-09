"""replica/replica.sh in an existing cluster that already runs an install: the replica's
credential store has a namespace of its own (<namespace>-credentials), and the install's
sortyard-credentials objects are never asked for or touched (sy-replica-credential-namespace).

Run against strict fakes of kubectl and helm (tests/fake_cluster.py, no real cluster): helm
renders the real chart and, as Helm does, refuses an object another release owns.
"""

from __future__ import annotations

import json
import pathlib
import shutil
import sys
from typing import Any

from tests.test_replica import PUBLISHED, bare_path, requires_helm, run_script

ROOT = pathlib.Path(__file__).resolve().parent.parent
FAKE = ROOT / "tests" / "fake_cluster.py"
CONTEXT = "estate"
INSTALL = "sortyard"  # the estate's install: release sortyard in namespace sortyard


def cluster(
    tmp_path: pathlib.Path, extra: dict[str, str] | None = None
) -> tuple[str, dict[str, str]]:
    stubs = {tool: f'exec {sys.executable} -I {FAKE} {tool} "$@"' for tool in ("kubectl", "helm")}
    stubs["curl"] = "exit 7"  # no HTTP: `up` stops at the smoke test, after the install
    stubs.update(extra or {})
    env = {
        "FAKE_CLUSTER_STATE": str(tmp_path / "cluster.json"),
        "REAL_HELM": shutil.which("helm") or "helm",
    }
    return bare_path(tmp_path, stubs), env


def state(tmp_path: pathlib.Path) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads((tmp_path / "cluster.json").read_text())
    return loaded


def kubectl(path: str, env: dict[str, str], *args: str) -> None:
    import subprocess

    subprocess.run(["kubectl", *args], env={"PATH": path, **env}, check=True, capture_output=True)


def install_estate(path: str, env: dict[str, str]) -> None:
    """The estate's own install in the cluster, with the chart's sortyard-credentials."""
    import subprocess

    full = {"PATH": path, **env}
    subprocess.run(
        ["kubectl", "--context", CONTEXT, "--namespace", INSTALL, "create", "-f", "-"],
        input="apiVersion: v1\nkind: Namespace\nmetadata: {name: sortyard}\n",
        env=full,
        check=True,
        text=True,
    )
    subprocess.run(
        [
            "helm",
            "--kube-context",
            CONTEXT,
            "--namespace",
            INSTALL,
            "upgrade",
            "--install",
            "sortyard",
            str(ROOT / "charts/sortyard"),
            "-f",
            str(ROOT / "replica/values.yaml"),
            "--set-file",
            f"kernel.lanes.replica={ROOT / 'replica/lane.toml'}",
        ],
        env=full,
        check=True,
        capture_output=True,
        text=True,
    )


def install_objects(s: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in s["objects"].items() if v.get("owner") == ["sortyard", INSTALL]}


EXISTING = {"SORTYARD_REPLICA_CONTEXT": CONTEXT, **PUBLISHED}


@requires_helm
def test_case_1_up_in_a_cluster_with_an_install_uses_its_own_credential_namespace(
    tmp_path: pathlib.Path,
) -> None:
    path, env = cluster(tmp_path)
    install_estate(path, env)
    before = state(tmp_path)
    assert "sortyard-credentials" in before["namespaces"]
    theirs = install_objects(before)
    assert any(k.startswith("Role/sortyard-credentials/") for k in theirs)

    proc = run_script(path, "up", extra={**env, **EXISTING})
    out = proc.stdout + proc.stderr
    # The install went through (Helm refused nothing); only the stub's missing HTTP stops it.
    assert "GET /healthz failed" in out, out
    after = state(tmp_path)
    mine = {
        k for k, v in after["objects"].items() if v.get("owner") == ["sortyard", "sortyard-smoke"]
    }
    roles = {k for k in mine if k.startswith(("Role/", "RoleBinding/"))}
    assert {
        "Role/sortyard-smoke-credentials/sortyard-api-credentials",
        "RoleBinding/sortyard-smoke-credentials/sortyard-kernel-credentials",
    } <= roles
    assert not [
        k for k in mine if "/sortyard-credentials/" in k or k.endswith("//sortyard-credentials")
    ]
    # Made and labelled as the replica's own namespace is.
    for ns in ("sortyard-smoke", "sortyard-smoke-credentials"):
        assert after["namespaces"][ns]["labels"] == {"sortyard.ai/replica": "true"}, ns
    # The install's objects and namespaces are untouched.
    assert install_objects(after) == theirs
    for ns in ("sortyard", "sortyard-credentials"):
        assert after["namespaces"][ns] == before["namespaces"][ns]


@requires_helm
def test_case_2_down_deletes_the_replicas_release_and_both_its_namespaces_only(
    tmp_path: pathlib.Path,
) -> None:
    path, env = cluster(tmp_path)
    install_estate(path, env)
    run_script(path, "up", extra={**env, **EXISTING})
    before = state(tmp_path)
    assert {"sortyard-smoke", "sortyard-smoke-credentials"} <= set(before["namespaces"])
    proc = run_script(path, "down", extra={**env, **EXISTING})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    after = state(tmp_path)
    assert "sortyard/sortyard-smoke" not in after["releases"]
    assert "sortyard-smoke" not in after["namespaces"]
    assert "sortyard-smoke-credentials" not in after["namespaces"]
    assert not [k for k in after["objects"] if "sortyard-smoke" in k]
    # Nothing of the install's.
    assert after["releases"]["sortyard/sortyard"] == before["releases"]["sortyard/sortyard"]
    assert install_objects(after) == install_objects(before)
    for ns in ("sortyard", "sortyard-credentials"):
        assert after["namespaces"][ns] == before["namespaces"][ns]


@requires_helm
def test_case_2_down_leaves_a_credential_namespace_it_did_not_make(tmp_path: pathlib.Path) -> None:
    path, env = cluster(tmp_path)
    import subprocess

    full = {"PATH": path, **env}
    for ns, labels in (
        ("sortyard-smoke", "{sortyard.ai/replica: 'true'}"),
        ("sortyard-smoke-credentials", "{}"),
    ):
        subprocess.run(
            ["kubectl", "--context", CONTEXT, "--namespace", ns, "create", "-f", "-"],
            input=f"apiVersion: v1\nkind: Namespace\nmetadata: {{name: {ns}, labels: {labels}}}\n",
            env=full,
            check=True,
            text=True,
        )
    # `up` refuses it, before it installs anything.
    proc = run_script(path, "up", extra={**env, **EXISTING})
    assert (
        proc.returncode != 0 and "sortyard-smoke-credentials exists and was not made" in proc.stderr
    )
    assert not [c for c in state(tmp_path)["log"] if c[0] == "helm"]
    # `down` deletes only the namespace it made.
    proc = run_script(path, "down", extra={**env, **EXISTING})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert list(state(tmp_path)["namespaces"]) == ["sortyard-smoke-credentials"]


DIGEST = "sha256:" + "c" * 64


@requires_helm
def test_case_3_on_a_kind_cluster_up_and_down_are_as_before(tmp_path: pathlib.Path) -> None:
    """On kind the chart keeps its own credential namespace, as before: nothing is set for it,
    and `down` deletes the kind cluster."""
    log = tmp_path / "kind.log"
    path, env = cluster(
        tmp_path,
        {
            "docker": f"""echo "docker $*" >> {log}
case "$*" in
  *"image inspect"*) echo {DIGEST} ;;
  *"images ls"*) echo "ghcr.io/x:t application/vnd {DIGEST}" ;;
esac
exit 0""",
            "kind": f"""echo "kind $*" >> {log}
case "$*" in
  version) echo 'kind v0.25.0 go1.22.9 linux/amd64' ;;
  "get nodes"*) echo sortyard-control-plane ;;
esac
exit 0""",
        },
    )
    proc = run_script(path, "up", extra=env)
    out = proc.stdout + proc.stderr
    assert "GET /healthz failed" in out, out
    s = state(tmp_path)
    (install,) = [c for c in s["log"] if c[0] == "helm" and "upgrade" in c]
    assert install[:4] == ["helm", "--kube-context", "kind-sortyard", "--namespace"]
    assert not [a for a in install if "credentials" in a]
    # The chart makes sortyard-credentials and the credential Roles there, as it did.
    assert "sortyard-credentials" in s["namespaces"]
    assert "Role/sortyard-credentials/sortyard-api-credentials" in s["objects"]
    assert "sortyard-credentials" not in [
        ns for ns in s["namespaces"] if ns.endswith("-credentials") and ns != "sortyard-credentials"
    ]
    proc = run_script(path, "down", extra=env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "kind delete cluster --name sortyard" in log.read_text()
