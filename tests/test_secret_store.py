"""The credential store: the Kubernetes store against the strict fake, and its selection."""

from __future__ import annotations

import ast
import base64
import pathlib
from collections.abc import Iterator
from importlib import metadata

import pytest

from sortyard.lane.jobs import KubeJobs
from sortyard.secrets import CredentialStoreError, open_store, resolve
from sortyard.secrets.kubernetes import FENCE, LABEL, STAMP, STATUS, KubernetesCredentialStore
from sortyard.secrets.slots import KINDS, NAME, default_name, secret_name, slugify, split
from tests.fake_jobs import FakeCluster, add_credential_secrets
from tests.fences import rising


class Mine:
    """A store an estate would register."""


CLAUDE = {"CLAUDE_CODE_OAUTH_TOKEN": b'{"token": "s3cret-value"}'}
UNSET = {"set": False, "keys": [], "updated_at": None, "status": None}
CLAUDE_SECRET = "sortyard-credential-byos-claude"


def chart_secrets(cluster: FakeCluster, annotations: dict[str, str] | None = None) -> None:
    add_credential_secrets(cluster, annotations)


@pytest.fixture
def cluster() -> Iterator[FakeCluster]:
    with FakeCluster() as made:
        chart_secrets(made)
        yield made


def store_for(cluster: FakeCluster, now: float = 1_767_225_600) -> KubernetesCredentialStore:
    client = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
    return KubernetesCredentialStore(client, clock=lambda: now)


def test_put_describe_and_remove_never_return_a_value_and_write_no_annotation(
    cluster: FakeCluster,
) -> None:
    store = store_for(cluster)
    assert store.describe("byos/claude/default") == UNSET
    assert store.list("byos/claude") == []
    written = store.put("byos/claude/default", CLAUDE, fence=rising("byos/claude/default"))
    made = cluster.get("secret", CLAUDE_SECRET)
    assert made["metadata"]["labels"][LABEL] == "true"
    assert "annotations" not in made["metadata"]
    stored = base64.b64decode(made["data"]["default.CLAUDE_CODE_OAUTH_TOKEN"])
    assert stored == CLAUDE["CLAUDE_CODE_OAUTH_TOKEN"]
    described = store.describe("byos/claude/default")
    generation = described.pop("generation")  # new with every write (SY-DEC-031)
    # The write is sealed with it: in its label and its data (what a worker Job checks).
    assert described.pop("seal") == generation
    assert cluster.secret_value(CLAUDE_SECRET, "default.sortyard-seal") == generation
    # The write's fence (R3): the slot revision it was written at, stamped with the value.
    fence = described.pop("fence")
    assert isinstance(fence, int) and fence >= 1
    assert described == {
        "set": True,
        "keys": ["CLAUDE_CODE_OAUTH_TOKEN"],
        "updated_at": "2026-01-01T00:00:00Z",
        "status": None,
    }
    # The write answers what describe answers after it, from the write's own answer.
    assert written == {**described, "generation": generation, "seal": generation, "fence": fence}
    assert "s3cret-value" not in repr(described) + repr(store.list("byos/claude"))
    # A rotate replaces the value: same Secret, still no annotation.
    store.put(
        "byos/claude/default",
        {"CLAUDE_CODE_OAUTH_TOKEN": b"second"},
        fence=rising("byos/claude/default"),
    )
    assert cluster.secret_value(CLAUDE_SECRET, "default.CLAUDE_CODE_OAUTH_TOKEN") == "second"
    # Within the same second: a new write all the same.
    assert store.describe("byos/claude/default")["generation"] != generation
    assert "annotations" not in cluster.get("secret", CLAUDE_SECRET)["metadata"]
    # Nothing the API side calls (put, list, describe, remove) ever received a value.
    assert cluster.secret_data_reads == 0 and cluster.secret_data_answers == 0
    assert store.read("byos/claude/default") == {"CLAUDE_CODE_OAUTH_TOKEN": b"second"}
    store.remove("byos/claude/default", fence=rising("byos/claude/default"))
    store.remove(
        "byos/claude/default", fence=rising("byos/claude/default")
    )  # not set: not an error
    assert store.describe("byos/claude/default") == UNSET
    assert cluster.get("secret", CLAUDE_SECRET)["data"] == {}
    # A removal leaves the slot's fence (its tombstone in the Secret) and nothing else.
    assert set(cluster.get("secret", CLAUDE_SECRET)["metadata"]["labels"]) == {
        LABEL,
        FENCE + "default",
    }
    with pytest.raises(CredentialStoreError, match="not set"):
        store.read("byos/claude/default")
    # Get and merge-patch alone: never a create, a delete, a replace or an apply.
    assert {e.operation for e in cluster.exchanges} == {
        "readCoreV1NamespacedSecret",
        "patchCoreV1NamespacedSecret",
    }
    assert cluster.violations == []


def test_a_kind_holds_named_credentials_each_added_rotated_and_removed_alone(
    cluster: FakeCluster,
) -> None:
    store = store_for(cluster)
    store.put(
        "byok/anthropic/team", {"ANTHROPIC_API_KEY": b"k-team"}, fence=rising("byok/anthropic/team")
    )
    store_for(cluster, now=1_767_225_660).put(
        "byok/anthropic/spare", {"ANTHROPIC_API_KEY": b"k2"}, fence=rising("byok/anthropic/spare")
    )
    listed = store.list("byok/anthropic")
    assert [(c["name"], c["updated_at"]) for c in listed] == [
        ("spare", "2026-01-01T00:01:00Z"),
        ("team", "2026-01-01T00:00:00Z"),
    ]
    assert all(c["set"] and c["keys"] == ["ANTHROPIC_API_KEY"] for c in listed)
    # Rotating one leaves the other alone.
    store.put(
        "byok/anthropic/team",
        {"ANTHROPIC_API_KEY": b"k-team-2"},
        fence=rising("byok/anthropic/team"),
    )
    assert store.read("byok/anthropic/spare") == {"ANTHROPIC_API_KEY": b"k2"}
    assert store.read("byok/anthropic/team") == {"ANTHROPIC_API_KEY": b"k-team-2"}
    # Another kind is another Secret, untouched.
    assert store.list("byok/openai") == []
    store.remove("byok/anthropic/spare", fence=rising("byok/anthropic/spare"))
    assert [c["name"] for c in store.list("byok/anthropic")] == ["team"]
    assert store.read("byok/anthropic/team") == {"ANTHROPIC_API_KEY": b"k-team-2"}
    assert cluster.violations == []


def test_a_read_of_a_bare_kind_takes_its_default_credential(cluster: FakeCluster) -> None:
    assert default_name([]) is None
    assert default_name(["solo"]) == "solo"
    assert default_name(["b", "default", "a"]) == "default"
    assert default_name(["b", "a"]) == "a"
    store = store_for(cluster)
    with pytest.raises(CredentialStoreError, match="not set"):
        store.read("byok/openai")
    store.put("byok/openai/zeta", {"OPENAI_API_KEY": b"z"}, fence=rising("byok/openai/zeta"))
    assert store.read("byok/openai") == {"OPENAI_API_KEY": b"z"}  # the only one
    store.put("byok/openai/alpha", {"OPENAI_API_KEY": b"a"}, fence=rising("byok/openai/alpha"))
    assert store.read("byok/openai") == {"OPENAI_API_KEY": b"a"}  # the first by name
    store.put("byok/openai/default", {"OPENAI_API_KEY": b"d"}, fence=rising("byok/openai/default"))
    assert store.read("byok/openai") == {"OPENAI_API_KEY": b"d"}  # the one named default


def test_kinds_are_fixed_names_are_checked_and_a_put_carries_exactly_the_kinds_keys(
    cluster: FakeCluster,
) -> None:
    assert set(KINDS) == {"byos/claude", "byos/codex", "byok/anthropic", "byok/openai"}
    assert secret_name("byok/openai") == "sortyard-credential-byok-openai"
    assert split("byos/codex/work-2") == ("byos/codex", "work-2")
    store = store_for(cluster)
    malformed = (
        "byok/other/x",
        "byok/openai",
        "byok/openai/Up",
        "byok/openai/a.b",
        "byok/openai/-x",
    )
    for slot in malformed:
        with pytest.raises(ValueError):
            store.put(slot, {"OPENAI_API_KEY": b"1"}, fence=rising(slot))
    with pytest.raises(ValueError):
        split("byok/openai/" + "a" * 41)
    with pytest.raises(ValueError):
        store.put("byos/claude/default", {"wrong": b"1"}, fence=rising("byos/claude/default"))
    assert cluster.exchanges == []


def test_the_store_never_touches_the_charts_annotations_and_needs_the_charts_secret() -> None:
    kept = {"helm.sh/resource-policy": "keep", "meta.helm.sh/release-name": "sy"}
    with FakeCluster() as cluster:
        chart_secrets(cluster, annotations=kept)
        store = store_for(cluster)
        store.put("byos/codex/default", {"auth.json": b"{}"}, fence=rising("byos/codex/default"))
        store.remove("byos/codex/default", fence=rising("byos/codex/default"))
        assert (
            cluster.get("secret", "sortyard-credential-byos-codex")["metadata"]["annotations"]
            == kept
        )
        # The chart's Secret missing: the store never creates one, and says what makes it.
        del cluster.objects[("secret", "sortyard-credential-byos-codex")]
        with pytest.raises(CredentialStoreError, match="chart creates it"):
            store.put(
                "byos/codex/default", {"auth.json": b"{}"}, fence=rising("byos/codex/default")
            )
        store.remove("byos/codex/default", fence=rising("byos/codex/default"))
        assert store.list("byos/codex") == []
        assert cluster.violations == []


def test_a_stamp_that_is_not_a_time_is_not_a_credential(cluster: FakeCluster) -> None:
    labels = cluster.objects[("secret", CLAUDE_SECRET)]["metadata"]["labels"]
    labels[STAMP + "odd"] = "yesterday"
    assert store_for(cluster).list("byos/claude") == []


def test_a_refused_call_names_the_request_and_no_value(cluster: FakeCluster) -> None:
    cluster.refuse[("PATCH", "secret")] = 403
    with pytest.raises(CredentialStoreError) as error:
        store_for(cluster).put("byos/claude/default", CLAUDE, fence=rising("byos/claude/default"))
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


def test_nothing_on_the_api_side_reads_a_credential() -> None:
    """`read` is kernel-side only: no module of the API calls it."""
    src = pathlib.Path(__file__).parents[1] / "src" / "sortyard"
    files = [*(src / "api").rglob("*.py"), src / "services" / "api.py"]
    for path in files:
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Attribute) and node.attr == "read":
                assert "store" not in ast.unparse(node.value).lower(), path


def test_a_keepers_status_is_reported_and_a_new_value_clears_it(cluster: FakeCluster) -> None:
    store = store_for(cluster)
    store.put("byos/codex/work", {"auth.json": b"{}"}, fence=rising("byos/codex/work"))
    labels = cluster.objects[("secret", "sortyard-credential-byos-codex")]["metadata"]["labels"]
    labels[STATUS + "work"] = "expired"  # as a keeper would report it
    assert store.describe("byos/codex/work")["status"] == "expired"
    assert [c["status"] for c in store.list("byos/codex")] == ["expired"]
    assert (
        store.put("byos/codex/work", {"auth.json": b"{}"}, fence=rising("byos/codex/work"))[
            "status"
        ]
        is None
    )
    assert store.describe("byos/codex/work")["status"] is None
    store.put("byos/codex/work", {"auth.json": b"{}"}, fence=rising("byos/codex/work"))
    labels = cluster.objects[("secret", "sortyard-credential-byos-codex")]["metadata"]["labels"]
    labels[STATUS + "work"] = "valid"
    store.remove("byos/codex/work", fence=rising("byos/codex/work"))
    assert set(cluster.get("secret", "sortyard-credential-byos-codex")["metadata"]["labels"]) == {
        LABEL,
        FENCE + "work",  # the removal's tombstone (R3)
    }


def test_outside_a_pod_the_kubernetes_store_fails_as_a_store_error() -> None:
    with pytest.raises(CredentialStoreError, match="service account"):
        KubernetesCredentialStore(environ={})
    with pytest.raises(CredentialStoreError, match="service account"):
        open_store({"KUBERNETES_SERVICE_HOST": "10.0.0.1", "KUBERNETES_SERVICE_PORT": "443"})


def test_a_claude_credential_of_the_earlier_format_is_cleared_and_read_as_such(
    cluster: FakeCluster,
) -> None:
    """byos/claude held `.credentials.json` before CLAUDE_CODE_OAUTH_TOKEN: a read of a name that
    has only that says so, and a write or removal of the name clears its old bytes."""
    store = store_for(cluster)
    store.put("byos/claude/old", CLAUDE, fence=rising("byos/claude/old"))
    # What an earlier release wrote: the old file only, under the same stamp.
    made = cluster.objects[("secret", CLAUDE_SECRET)]
    made["data"] = {"old..credentials.json": base64.b64encode(b"legacy-login").decode()}
    with pytest.raises(CredentialStoreError, match="earlier format"):
        store.read("byos/claude/old")
    store.put("byos/claude/old", CLAUDE, fence=rising("byos/claude/old"))
    assert set(cluster.get("secret", CLAUDE_SECRET)["data"]) == {
        "old.CLAUDE_CODE_OAUTH_TOKEN",
        "old.sortyard-seal",
    }
    assert store.read("byos/claude/old") == CLAUDE
    made = cluster.objects[("secret", CLAUDE_SECRET)]
    made["data"]["old..credentials.json"] = base64.b64encode(b"legacy-login").decode()
    store.remove("byos/claude/old", fence=rising("byos/claude/old"))
    assert not cluster.get("secret", CLAUDE_SECRET).get("data")
    assert not cluster.violations


def test_a_typed_credential_name_is_slugified_never_refused() -> None:
    cases = {
        "Hessian": "hessian",
        "My Team_2": "my-team-2",
        "  spaced   out ": "spaced-out",
        "Héllo, World!": "hllo-world",
        "--lead--trail--": "lead-trail",
        "team-b": "team-b",
        "team--blue": "team--blue",
        "a\u0085b": "ab",
        "a\ufeffb": "a-b",
        "a\u00a0b": "a-b",
        "a" * 45: "a" * 40,
        "ab-" * 15: "-".join(["ab"] * 13),
        "!!!": "",
        "": "",
        "___": "",
    }
    for typed, expected in cases.items():
        assert slugify(typed) == expected, typed
        # Idempotent, and a stored name comes back unchanged.
        assert slugify(expected) == expected, typed
        assert not expected or NAME.fullmatch(expected), typed
