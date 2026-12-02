"""The credential store: the Kubernetes store against the strict fake, and its selection."""

from __future__ import annotations

import base64
import pathlib
import re
from collections.abc import Iterator
from importlib import metadata
from typing import Any

import pytest

from sortyard.lane.jobs import KubeJobs
from sortyard.secrets import CredentialStoreError, resolve
from sortyard.secrets.kubernetes import LABEL, KubernetesCredentialStore
from sortyard.secrets.slots import SLOTS, secret_name
from tests.fake_jobs import FakeCluster


class Mine:
    """A store an estate would register."""


CLAUDE = {".credentials.json": b'{"token": "s3cret-value"}'}


@pytest.fixture
def cluster() -> Iterator[FakeCluster]:
    with FakeCluster() as made:
        yield made


def store_for(cluster: FakeCluster) -> KubernetesCredentialStore:
    client = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
    return KubernetesCredentialStore(client, clock=lambda: 1_767_225_600)


def test_put_describe_and_remove_never_return_a_value_and_write_no_annotation(
    cluster: FakeCluster,
) -> None:
    store = store_for(cluster)
    assert store.describe("byos/claude") == {"set": False, "keys": [], "updated_at": None}
    store.put("byos/claude", CLAUDE)
    name = "sortyard-credential-byos-claude"
    made = cluster.get("secret", name)
    assert made["metadata"]["labels"][LABEL] == "true"
    assert "annotations" not in made["metadata"]
    assert base64.b64decode(made["data"][".credentials.json"]) == CLAUDE[".credentials.json"]
    described = store.describe("byos/claude")
    assert described == {
        "set": True,
        "keys": [".credentials.json"],
        "updated_at": "2026-01-01T00:00:00Z",
    }
    assert "s3cret-value" not in repr(described)
    assert cluster.secret_data_reads == 0
    # A second put replaces: same Secret, new value, still no annotation.
    store.put("byos/claude", {".credentials.json": b"second"})
    assert cluster.secret_value(name, ".credentials.json") == "second"
    assert "annotations" not in cluster.get("secret", name)["metadata"]
    assert store.read("byos/claude") == {".credentials.json": b"second"}
    store.remove("byos/claude")
    store.remove("byos/claude")  # not set: not an error
    assert store.describe("byos/claude") == {"set": False, "keys": [], "updated_at": None}
    with pytest.raises(CredentialStoreError, match="not set"):
        store.read("byos/claude")
    methods = {(e.method) for e in cluster.exchanges}
    assert methods <= {"GET", "POST", "PUT", "DELETE"}  # never PATCH: no apply
    assert cluster.violations == []


def test_slots_are_fixed_and_a_put_carries_exactly_their_keys(cluster: FakeCluster) -> None:
    assert set(SLOTS) == {"byos/claude", "byos/codex", "byok/anthropic", "byok/openai"}
    assert secret_name("byok/openai") == "sortyard-credential-byok-openai"
    store = store_for(cluster)
    with pytest.raises(ValueError):
        store.put("byok/other", {"x": b"1"})
    with pytest.raises(ValueError):
        store.put("byos/claude", {"wrong": b"1"})
    assert cluster.exchanges == []


def test_a_refused_call_names_the_request_and_no_value(cluster: FakeCluster) -> None:
    cluster.refuse[("PUT", "secret")] = 403
    with pytest.raises(CredentialStoreError) as error:
        store_for(cluster).put("byos/claude", CLAUDE)
    assert "403" in str(error.value) and "s3cret-value" not in str(error.value)


def test_the_store_is_selected_by_entry_point_and_an_unknown_one_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert resolve({}) is KubernetesCredentialStore
    assert resolve({"SORTYARD_CREDENTIAL_STORE": "kubernetes"}) is KubernetesCredentialStore

    point = metadata.EntryPoint(
        name="mine", value="tests.test_secret_store:Mine", group="sortyard.credential_stores"
    )
    real = metadata.entry_points
    monkeypatch.setattr(
        metadata, "entry_points", lambda **kw: [point, *real(**kw)] if kw.get("group") else real()
    )
    assert resolve({"SORTYARD_CREDENTIAL_STORE": "mine"}) == Mine  # type: ignore[comparison-overlap]
    from sortyard.secrets import open_store

    # a zero-argument factory opens too
    assert isinstance(open_store({"SORTYARD_CREDENTIAL_STORE": "mine"}), Mine)
    with pytest.raises(CredentialStoreError, match="nope"):
        resolve({"SORTYARD_CREDENTIAL_STORE": "nope"})


def test_the_api_service_refuses_to_start_on_an_unknown_store(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from sortyard.services import api

    monkeypatch.setenv("SORTYARD_CREDENTIAL_STORE", "nope")
    assert api.main([]) == 2
    assert "nope" in capsys.readouterr().err


def test_an_empty_or_oddly_stamped_secret_is_not_reported_set(cluster: FakeCluster) -> None:
    store = store_for(cluster)
    store.put("byok/openai", {"OPENAI_API_KEY": b"k"})
    store.remove("byok/openai")  # blanked: the Secret stays, empty
    assert cluster.names("secret") == ["sortyard-credential-byok-openai"]
    assert store.describe("byok/openai") == {"set": False, "keys": [], "updated_at": None}
    from sortyard.secrets.kubernetes import _iso

    assert _iso("9" * 30) is None and _iso("٣") is None and _iso("x") is None


def test_the_api_never_calls_read() -> None:
    import sortyard.api
    import sortyard.services.api

    paths = list(pathlib.Path(sortyard.api.__file__ or "").parent.glob("*.py"))
    paths.append(pathlib.Path(sortyard.services.api.__file__ or ""))
    for path in paths:
        # A read of a store (not a socket or file read): `<...store|secrets|credential...>.read(`.
        found = re.search(r"(store|secrets|credential\w*)\s*\.read\(", path.read_text())
        assert found is None, path


def test_the_default_store_uses_the_worker_cluster_when_one_is_named(
    tmp_path: pathlib.Path,
) -> None:
    from sortyard.secrets.kubernetes import _connect

    token = tmp_path / "token"
    token.write_text("t0k\n")
    client = _connect(
        {
            "SORTYARD_KUBE_URL": "https://kube.invalid/",
            "SORTYARD_KUBE_TOKEN_FILE": str(token),
            "SORTYARD_WORKER_NAMESPACE": "lanes",
        }
    )
    assert client.base_url == "https://kube.invalid" and client.namespace == "lanes"
    assert client.token() == "t0k"


def test_the_default_store_refuses_a_plaintext_remote_cluster(tmp_path: pathlib.Path) -> None:
    from sortyard.secrets.kubernetes import _connect

    token = tmp_path / "token"
    token.write_text("t0k\n")
    with pytest.raises(CredentialStoreError, match="https"):
        _connect(
            {
                "SORTYARD_KUBE_URL": "http://kube.example.com/",
                "SORTYARD_KUBE_TOKEN_FILE": str(token),
                "SORTYARD_WORKER_NAMESPACE": "lanes",
            }
        )


def test_open_store_uses_the_environment_it_is_given_and_the_kernels_namespace_name(
    cluster: FakeCluster, tmp_path: pathlib.Path
) -> None:
    from sortyard.secrets import open_store

    token = tmp_path / "token"
    token.write_text(cluster.token + "\n")
    environ = {
        "SORTYARD_KUBE_URL": cluster.url,
        "SORTYARD_KUBE_TOKEN_FILE": str(token),
        "SORTYARD_JOBS_NAMESPACE": cluster.namespace,
    }
    store = open_store(environ)
    store.put("byos/claude", CLAUDE)
    assert store.read("byos/claude") == CLAUDE


def test_a_bodyless_replace_is_refused_by_the_fake(cluster: FakeCluster) -> None:
    store_for(cluster).put("byos/claude", CLAUDE)
    client = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
    path = f"{client._core}/secrets/sortyard-credential-byos-claude"
    with pytest.raises(Exception, match=r"422|Invalid|body"):
        client._call("PUT", path)


def test_a_redirect_from_the_cluster_is_an_error_and_the_token_is_not_forwarded() -> None:
    import http.server
    import threading

    seen: list[str | None] = []

    class Target(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args: Any) -> None:
            pass

    target = http.server.HTTPServer(("127.0.0.1", 0), Target)

    class Redirector(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(307)
            self.send_header("Location", f"http://127.0.0.1:{target.server_port}/x")
            self.end_headers()

        def log_message(self, *args: Any) -> None:
            pass

    front = http.server.HTTPServer(("127.0.0.1", 0), Redirector)
    threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in (target, front)]
    for thread in threads:
        thread.start()
    try:
        client = KubeJobs(f"http://127.0.0.1:{front.server_port}", "ns", token=lambda: "tok")
        with pytest.raises(Exception, match="307"):
            KubernetesCredentialStore(client).describe("byos/claude")
        assert seen == []
    finally:
        for server in (target, front):
            server.shutdown()
            server.server_close()


def test_kube_client_never_sends_through_a_plain_http_proxy(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from urllib.request import ProxyHandler

    from sortyard.lane.jobs import KubeJobs

    monkeypatch.setenv("http_proxy", "http://proxy.invalid:3128")
    monkeypatch.setenv("https_proxy", "http://proxy.invalid:3128")
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    client = KubeJobs("http://127.0.0.1:1", "ns", token=lambda: "t")
    handlers = client._opener.handlers  # type: ignore[attr-defined]
    handler = next(h for h in handlers if isinstance(h, ProxyHandler))
    assert "http" not in handler.proxies  # type: ignore[attr-defined]
