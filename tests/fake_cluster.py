"""A strict fake of the kubectl and helm calls replica/replica.sh makes, over one JSON state file.

Run as `python fake_cluster.py {kubectl|helm} ARGS...` with FAKE_CLUSTER_STATE naming the state
file. Any call it does not know fails loudly (exit 99), so a script change that makes a new call
is seen. helm installs by rendering the real chart (`helm template`, REAL_HELM) and, as Helm
does, refuses any object that exists and is not the same release's: another release's object,
or one made outside Helm.
"""

from __future__ import annotations

import fcntl
import json
import os
import pathlib
import subprocess
import sys
import time
import uuid
from typing import Any

import yaml

STATE = pathlib.Path(os.environ["FAKE_CLUSTER_STATE"])
CLUSTER_SCOPED = {"Namespace", "ClusterRole", "ClusterRoleBinding"}


def load() -> dict[str, Any]:
    if STATE.exists():
        state: dict[str, Any] = json.loads(STATE.read_text())
        return state
    return {"namespaces": {}, "objects": {}, "log": []}


def save(state: dict[str, Any]) -> None:
    STATE.write_text(json.dumps(state, indent=1))


def fail(message: str, code: int = 1) -> None:
    print(message, file=sys.stderr)
    sys.exit(code)


def strict(argv: list[str]) -> None:
    fail(f"fake cluster: unexpected call: {' '.join(argv)}", 99)


def key(kind: str, namespace: str | None, name: str) -> str:
    return f"{kind}/{namespace or ''}/{name}"


def make_namespace(state: dict[str, Any], name: str, labels: dict[str, str]) -> None:
    if name in state["namespaces"]:
        fail(f'Error from server (AlreadyExists): namespaces "{name}" already exists')
    state["namespaces"][name] = {"labels": labels, "uid": str(uuid.uuid4())}


def delete_namespace(state: dict[str, Any], name: str) -> None:
    del state["namespaces"][name]
    for k in [k for k in state["objects"] if k.split("/")[1] == name]:
        del state["objects"][k]
    for k in [k for k in state["objects"] if k == key("Namespace", None, name)]:
        del state["objects"][k]


def option(args: list[str], name: str) -> str | None:
    return args[args.index(name) + 1] if name in args else None


def kubectl(argv: list[str]) -> None:
    state = load()
    state["log"].append(["kubectl", *argv])
    save(state)
    args = list(argv)
    if args[:2] == ["version", "--client"]:
        print("Client Version: v1.31.4")
        return
    if args[:2] != ["--context", args[1]] or args[2] != "--namespace":
        strict(argv)
    namespace, rest = args[3], args[4:]
    verb = rest[0]
    if rest[:2] == ["label", "--local"]:  # label --local -f - k=v -o yaml
        doc = yaml.safe_load(STDIN)
        pairs = rest[rest.index("-f") + 2 : rest.index("-o")]
        for pair in pairs:
            k, v = pair.split("=", 1)
            doc.setdefault("metadata", {}).setdefault("labels", {})[k] = v
        print(yaml.safe_dump(doc))
        return
    if rest[:2] == ["create", "namespace"] and "--dry-run=client" in rest:
        print(
            yaml.safe_dump({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": rest[2]}})
        )
        return
    if rest[:2] == ["get", "namespace"]:
        if state.get("unreadable") == rest[2]:
            fail("Unable to connect to the server: dial tcp: i/o timeout")
        ns = state["namespaces"].get(rest[2])
        if ns is None:
            fail(f'Error from server (NotFound): namespaces "{rest[2]}" not found')
        out = option(rest, "-o")
        if out is None:
            print(rest[2])
            return
        template = out.removeprefix("jsonpath=")
        for name in ("sortyard.ai/replica-of", "sortyard.ai/replica"):
            field = "{.metadata.labels." + name.replace(".", "\\.", 1) + "}"
            template = template.replace(field, ns["labels"].get(name, ""))
        sys.stdout.write(template.replace("{.metadata.uid}", ns["uid"]))
        return
    if rest == ["create", "-f", "-"] or rest == ["apply", "-f", "-"]:
        for doc in [d for d in yaml.safe_load_all(STDIN) if d]:
            meta = doc["metadata"]
            if doc["kind"] != "Namespace":
                state["objects"][key(doc["kind"], namespace, meta["name"])] = {"owner": None}
            elif verb == "create" or meta["name"] not in state["namespaces"]:
                make_namespace(state, meta["name"], meta.get("labels") or {})
        save(state)
        return
    if verb == "delete" and "--raw" in rest:
        path = option(rest, "--raw") or ""
        name = path.removeprefix("/api/v1/namespaces/")
        body = json.loads(STDIN)
        ns = state["namespaces"].get(name)
        if ns is None:
            fail(f'Error from server (NotFound): namespaces "{name}" not found')
        if state.get("undeletable") == name:
            fail("Error from server (InternalError): an error on the server")
        if body["preconditions"]["uid"] != ns["uid"]:
            fail("Error from server (Conflict): precondition failed: UID")
        delete_namespace(state, name)
        save(state)
        return
    if verb == "delete" and "--ignore-not-found" in rest:
        for target in rest[1:]:
            if target.startswith("--"):
                continue
            kind, name = target.split("/", 1)
            state["objects"].pop(key(kind, namespace, name), None)
        save(state)
        return
    if rest[:2] == ["get", "secret"]:
        if key("secret", namespace, rest[2]) not in state["objects"]:
            fail(f'Error from server (NotFound): secrets "{rest[2]}" not found')
        return
    if rest[:3] == ["create", "secret", "generic"]:
        state["objects"][key("secret", namespace, rest[3])] = {"owner": None}
        save(state)
        return
    if rest[:2] == ["create", "configmap"] and "--dry-run=client" in rest:
        print(
            yaml.safe_dump({"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": rest[2]}})
        )
        return
    if verb == "apply" and "--server-side" in rest:
        doc = yaml.safe_load(STDIN)
        state["objects"][key(doc["kind"], namespace, doc["metadata"]["name"])] = {"owner": None}
        save(state)
        return
    if verb in ("rollout", "wait"):
        return
    if verb == "port-forward":
        print("Forwarding from 127.0.0.1:9 -> 8080", flush=True)
        time.sleep(30)
        return
    strict(argv)


def helm(argv: list[str]) -> None:
    if argv[:2] == ["version", "--short"]:
        print("v3.16.3+gcfd0749")
        return
    state = load()
    state["log"].append(["helm", *argv])
    save(state)
    if argv[0] != "--kube-context" or argv[2] != "--namespace":
        strict(argv)
    namespace, rest = argv[3], argv[4:]
    if rest[:2] == ["upgrade", "--install"]:
        release, chart, values = rest[2], rest[3], rest[4:]
        if "--timeout" in values:
            i = values.index("--timeout")
            del values[i : i + 2]
        if namespace not in state["namespaces"]:
            fail(f'Error: create: failed to create: namespaces "{namespace}" not found')
        rendered = subprocess.run(
            [
                os.environ["REAL_HELM"],
                "template",
                release,
                chart,
                "--namespace",
                namespace,
                *values,
            ],
            capture_output=True,
            text=True,
        )
        if rendered.returncode != 0:
            fail(rendered.stderr)
        owner = [release, namespace]
        docs = [d for d in yaml.safe_load_all(rendered.stdout) if d]
        planned: dict[str, dict[str, Any]] = {}
        for doc in docs:
            meta = doc["metadata"]
            ns = None if doc["kind"] in CLUSTER_SCOPED else meta.get("namespace", namespace)
            k = key(doc["kind"], ns, meta["name"])
            if doc["kind"] == "Namespace" and meta["name"] in state["namespaces"]:
                current = state["objects"].get(k, {"owner": None})
            else:
                current = state["objects"].get(k)
            if current is not None and current["owner"] != owner:
                fail(
                    f'Error: Unable to continue with install: {doc["kind"]} "{meta["name"]}" '
                    f'in namespace "{ns or ""}" exists and cannot be imported into the current '
                    "release: invalid ownership metadata"
                )
            if (
                ns is not None
                and ns not in state["namespaces"]
                and not any(d["kind"] == "Namespace" and d["metadata"]["name"] == ns for d in docs)
            ):
                fail(f'Error: namespaces "{ns}" not found')
            keep = (meta.get("annotations") or {}).get("helm.sh/resource-policy") == "keep"
            planned[k] = {"owner": owner, "keep": keep}
        for k in planned:
            kind, _, name = k.split("/", 2)
            if kind == "Namespace" and name not in state["namespaces"]:
                make_namespace(state, name, {})
        state["objects"].update(planned)
        state.setdefault("releases", {})[f"{namespace}/{release}"] = sorted(planned)
        save(state)
        return
    if rest[:1] == ["uninstall"]:
        release = rest[1]
        names = state.get("releases", {}).pop(f"{namespace}/{release}", None)
        if names is None:
            fail(f"Error: uninstall: Release not loaded: {release}: release: not found")
        for k in names:
            if not state["objects"].get(k, {}).get("keep"):
                state["objects"].pop(k, None)
        save(state)
        return
    strict(argv)


STDIN = ""

if __name__ == "__main__":
    # The calls of one pipeline run at once: each reads its input first, then holds the state
    # alone (a port-forward, which only waits, holds nothing).
    if "port-forward" in sys.argv:
        print("Forwarding from 127.0.0.1:9 -> 8080", flush=True)
        time.sleep(30)
        sys.exit(0)
    if "-" in sys.argv or "--raw" in sys.argv or "secret" in sys.argv[2:6]:
        STDIN = sys.stdin.read()
    with open(f"{STATE}.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        {"kubectl": kubectl, "helm": helm}[sys.argv[1]](sys.argv[2:])
