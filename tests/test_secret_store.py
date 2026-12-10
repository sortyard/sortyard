"""The credential store: the Kubernetes store against the strict fake, its selection, and the
slots over it (R3): a value is a Secret of its own, never modified, and is a slot's only by the
slot's pointer in the database (`sortyard.secrets.revision`)."""

from __future__ import annotations

import ast
import base64
import pathlib
from collections.abc import Iterator
from importlib import metadata
from typing import Any

import pytest

from sortyard.lane.jobs import KubeJobs
from sortyard.secrets import CredentialStoreError, open_store, resolve, revision
from sortyard.secrets.kubernetes import (
    KIND_LABEL,
    LABEL,
    NAME_LABEL,
    STAMP,
    STATUS_LABEL,
    KubernetesCredentialStore,
)
from sortyard.secrets.revision import Refused, Slots
from sortyard.secrets.slots import KINDS, NAME, default_name, secret_name, slugify, split
from tests.api_harness import OTHER_WS, WS
from tests.fake_jobs import FakeCluster, add_credential_secrets
from tests.pg import requires_postgres


class Mine:
    """A store an estate would register."""


CLAUDE = {"CLAUDE_CODE_OAUTH_TOKEN": b'{"token": "s3cret-value"}'}
UNSET = {"set": False, "keys": [], "updated_at": None, "status": None}
REF = "sortyard-credential-v-0123456789abcdef01234567"


@pytest.fixture
def cluster() -> Iterator[FakeCluster]:
    with FakeCluster() as made:
        add_credential_secrets(made)
        yield made


@pytest.fixture(scope="module")
def db() -> Iterator[Any]:
    from tests import kernel_db

    yield from kernel_db.database()


def store_for(cluster: FakeCluster) -> KubernetesCredentialStore:
    client = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
    return KubernetesCredentialStore(client)


def _slots(db: Any, cluster: FakeCluster) -> Slots:
    with db() as conn:
        conn.execute("DELETE FROM sortyard.credential_value")
        # Each test its own slots: rows are never deleted (a trigger), so names are per test.
    return Slots(store_for(cluster), db)


def test_a_value_is_a_new_immutable_labelled_secret_in_the_credentials_namespace(
    cluster: FakeCluster,
) -> None:
    store = store_for(cluster)
    store.create(REF, "byos/claude/default", CLAUDE)
    made = cluster.credential_values[("secret", REF)]
    assert made["immutable"] is True
    assert made["metadata"]["labels"] == {
        LABEL: "true",
        KIND_LABEL: "byos-claude",
        NAME_LABEL: "default",
    }
    assert "annotations" not in made["metadata"]
    assert (
        base64.b64decode(made["data"]["CLAUDE_CODE_OAUTH_TOKEN"])
        == CLAUDE["CLAUDE_CODE_OAUTH_TOKEN"]
    )
    # The create asked for metadata only: no answer carried the value back.
    assert cluster.secret_data_answers == 0 and cluster.credential_value_reads == 0
    # Made again under its own ref (a write retried): not an error, and nothing changes.
    store.create(REF, "byos/claude/default", {"CLAUDE_CODE_OAUTH_TOKEN": b"other"})
    assert store.fetch(REF) == CLAUDE
    # Nothing in the worker namespace was written, and no Secret was ever modified.
    assert {e.operation for e in cluster.exchanges} == {
        "createCoreV1NamespacedSecret",
        "readCoreV1NamespacedSecret",
    }
    assert all("/namespaces/sortyard-credentials/" in e.path for e in cluster.exchanges)
    store.discard(REF)
    store.discard(REF)  # gone already: not an error
    with pytest.raises(CredentialStoreError, match="not there"):
        store.fetch(REF)
    assert cluster.violations == []


def test_a_create_carries_exactly_the_kinds_keys_and_a_fetch_only_a_credential_value(
    cluster: FakeCluster,
) -> None:
    assert set(KINDS) == {"byos/claude", "byos/codex", "byok/anthropic", "byok/openai"}
    assert secret_name("byok/openai") == "sortyard-credential-byok-openai"
    assert split("byos/codex/work-2") == ("byos/codex", "work-2")
    store = store_for(cluster)
    for slot in ("byok/other/x", "byok/openai", "byok/openai/Up", "byok/openai/a.b"):
        with pytest.raises(ValueError):
            store.create(REF, slot, {"OPENAI_API_KEY": b"1"})
    with pytest.raises(ValueError):
        split("byok/openai/" + "a" * 41)
    with pytest.raises(ValueError):
        store.create(REF, "byos/claude/default", {"wrong": b"1"})
    assert cluster.exchanges == []
    # A Secret there without the credential label is not read as a value.
    cluster.credential_values[("secret", "stray")] = {
        "kind": "Secret",
        "apiVersion": "v1",
        "metadata": {"name": "stray", "uid": "u", "resourceVersion": "1"},
        "data": {"OPENAI_API_KEY": base64.b64encode(b"x").decode()},
    }
    with pytest.raises(CredentialStoreError, match="not a credential value"):
        store.fetch("stray")


def test_a_refused_call_names_the_request_and_no_value(cluster: FakeCluster) -> None:
    cluster.refuse[("POST", "secret")] = 403
    with pytest.raises(CredentialStoreError) as error:
        store_for(cluster).create(REF, "byos/claude/default", CLAUDE)
    assert "403" in str(error.value) and "s3cret-value" not in str(error.value)


def test_a_keepers_status_is_read_from_the_values_labels_alone(cluster: FakeCluster) -> None:
    store = store_for(cluster)
    store.create(REF, "byos/codex/work", {"auth.json": b"{}"})
    assert store.status(REF) is None
    cluster.credential_values[("secret", REF)]["metadata"]["labels"][STATUS_LABEL] = "expired"
    assert store.status(REF) == "expired"
    assert store.status("sortyard-credential-v-gone") is None
    assert cluster.credential_value_reads == 0  # metadata only


@requires_postgres
def test_slots_add_rotate_and_remove_by_compare_and_set_and_never_return_a_value(
    db: Any, cluster: FakeCluster
) -> None:
    slots = _slots(db, cluster)
    slot = "byos/claude/crud"
    assert slots.describe(slot) == UNSET
    first = slots.write(slot, WS, None, CLAUDE)
    described = slots.describe(slot)
    ref = described.pop("generation")
    assert described.pop("slot_revision") == first
    assert described.pop("updated_at")
    assert described == {"set": True, "keys": ["CLAUDE_CODE_OAUTH_TOKEN"], "status": None}
    assert "s3cret-value" not in repr(slots.describe(slot)) + repr(slots.list("byos/claude"))
    assert slots.read(slot) == CLAUDE
    # A rotation gives the revision it read; a new value object, the old one superseded.
    with pytest.raises(Refused) as needs:
        slots.write(slot, WS, None, {"CLAUDE_CODE_OAUTH_TOKEN": b"second"})
    assert needs.value.code == "revision_required"
    second = slots.write(slot, WS, first, {"CLAUDE_CODE_OAUTH_TOKEN": b"second"})
    assert second == first + 1
    assert slots.describe(slot)["generation"] != ref
    assert slots.read(slot) == {"CLAUDE_CODE_OAUTH_TOKEN": b"second"}
    assert cluster.credential_values[("secret", ref)]["data"]  # the old object, untouched
    with pytest.raises(Refused) as stale:
        slots.write(slot, WS, first, {"CLAUDE_CODE_OAUTH_TOKEN": b"late"})
    assert stale.value.code == "stale_revision"
    # Another workspace's write is refused at write time.
    with pytest.raises(Refused) as foreign:
        slots.write(slot, OTHER_WS, second, {"CLAUDE_CODE_OAUTH_TOKEN": b"theirs"})
    assert foreign.value.code == "foreign_slot"
    # A removal leaves a tombstone at a revision of its own; a write of it gives that one.
    # ... and is fenced like any write: none given, or an earlier one, is refused.
    for earlier in (None, first):
        with pytest.raises(Refused):
            slots.write(slot, WS, earlier, None)
    gone = slots.write(slot, WS, second, None)
    assert gone == second + 1
    assert slots.describe(slot) == {**UNSET, "slot_revision": gone}
    assert slots.removed("byos/claude") == [{"name": "crud", "slot_revision": gone}]
    with pytest.raises(CredentialStoreError, match="not set"):
        slots.read(slot)
    with pytest.raises(Refused):
        slots.write(slot, WS, None, CLAUDE)
    assert slots.write(slot, WS, gone, CLAUDE) == gone + 1
    with db() as conn:
        states = dict(
            conn.execute(
                "SELECT state, count(*) FROM sortyard.credential_value WHERE slot = %s"
                " GROUP BY state",
                [slot],
            ).fetchall()
        )
    assert states == {"live": 1, "superseded": 2, "refused": 4}  # removals make no value
    assert cluster.secret_data_reads == 0 and cluster.violations == []


@requires_postgres
def test_a_read_of_a_bare_kind_takes_its_default_credential(db: Any, cluster: FakeCluster) -> None:
    assert default_name([]) is None
    assert default_name(["solo"]) == "solo"
    assert default_name(["b", "default", "a"]) == "default"
    assert default_name(["b", "a"]) == "a"
    slots = _slots(db, cluster)
    with pytest.raises(CredentialStoreError, match="not set"):
        slots.read("byok/openai")
    slots.write("byok/openai/zeta", WS, None, {"OPENAI_API_KEY": b"z"})
    assert slots.read("byok/openai") == {"OPENAI_API_KEY": b"z"}  # the only one
    slots.write("byok/openai/alpha", WS, None, {"OPENAI_API_KEY": b"a"})
    assert slots.read("byok/openai") == {"OPENAI_API_KEY": b"a"}  # the first by name
    slots.write("byok/openai/default", WS, None, {"OPENAI_API_KEY": b"d"})
    assert slots.read("byok/openai") == {"OPENAI_API_KEY": b"d"}  # the one named default


@requires_postgres
def test_the_collector_deletes_only_values_no_slot_has_pointed_at_for_the_grace(
    db: Any, cluster: FakeCluster
) -> None:
    slots = _slots(db, cluster)
    slot = "byok/anthropic/collected"
    held = slots.write(slot, WS, None, {"ANTHROPIC_API_KEY": b"one"})
    old = slots.describe(slot)["generation"]
    slots.write(slot, WS, held, {"ANTHROPIC_API_KEY": b"two"})
    live = slots.describe(slot)["generation"]
    # Within the grace: a launch that read the pointer just before it moved still copies it.
    assert revision.collect(db, slots.store) == 0
    assert ("secret", old) in cluster.credential_values
    # Past it: the superseded object goes, then its record; the live one stays.
    assert revision.collect(db, slots.store, grace=0) == 1
    assert ("secret", old) not in cluster.credential_values
    assert ("secret", live) in cluster.credential_values
    assert slots.read(slot) == {"ANTHROPIC_API_KEY": b"two"}
    with db() as conn:
        assert conn.execute(
            "SELECT count(*) FROM sortyard.credential_value WHERE ref = %s", [old]
        ).fetchone() == (0,)
    # A value whose record is taken to be collected (a write that took longer than the
    # grace) is never made live, though its writer holds the current revision.
    current = slots.describe(slot)["slot_revision"]
    with db() as conn:
        conn.execute(
            "INSERT INTO sortyard.credential_value (ref, slot, state) VALUES (%s, %s,"
            " 'collecting')",
            [revision.value_ref(slot, "flow-late", current), slot],
        )
    with pytest.raises(CredentialStoreError, match="gone"):
        revision.write(
            db, slots.store, slot, WS, current, {"ANTHROPIC_API_KEY": b"late"}, writer="flow-late"
        )
    assert slots.read(slot) == {"ANTHROPIC_API_KEY": b"two"}


@requires_postgres
def test_the_earlier_releases_values_are_carried_over_once_and_a_retired_one_never(
    db: Any, cluster: FakeCluster
) -> None:
    """At an upgrade the kernel carries each value the earlier release kept in its shared
    Secret of a kind over to a value of its own (`revision.adopt`), by a compare-and-set like
    any write: once, and only for a slot still marked as the earlier release's (migration
    0032) or never registered. A slot written or removed since is left alone; a value of the
    retired format (byos/claude's `.credentials.json`) is never carried over."""
    slots = _slots(db, cluster)
    shared = cluster.objects[("secret", secret_name("byos/claude"))]
    shared["data"] = {
        "carried.CLAUDE_CODE_OAUTH_TOKEN": base64.b64encode(b"tok").decode(),
        "unregistered.CLAUDE_CODE_OAUTH_TOKEN": base64.b64encode(b"tok2").decode(),
        "rewritten.CLAUDE_CODE_OAUTH_TOKEN": base64.b64encode(b"old").decode(),
        "retired..credentials.json": base64.b64encode(b"legacy-login").decode(),
    }
    shared["metadata"]["labels"].update(
        {STAMP + n: "1767225600" for n in ("carried", "unregistered", "rewritten", "retired")}
    )
    with db() as conn:
        for name in ("carried", "rewritten", "retired"):
            conn.execute(
                "INSERT INTO sortyard.credential_slot (slot, revision, workspace_id, legacy)"
                " VALUES (%s, 1, %s, true)",
                [f"byos/claude/{name}", WS],
            )
    # Written since the upgrade, before the carry-over: left as it was written.
    slots.write("byos/claude/rewritten", WS, 1, {"CLAUDE_CODE_OAUTH_TOKEN": b"new"})
    with pytest.raises(CredentialStoreError, match="not set"):
        slots.read("byos/claude/carried")  # not yet carried over: reads as not set
    store = slots.store
    assert isinstance(store, KubernetesCredentialStore)
    done = revision.adopt(db, store, store.legacy, WS)
    assert sorted(done) == ["byos/claude/carried", "byos/claude/unregistered"]
    assert slots.read("byos/claude/carried") == {"CLAUDE_CODE_OAUTH_TOKEN": b"tok"}
    assert slots.read("byos/claude/unregistered") == {"CLAUDE_CODE_OAUTH_TOKEN": b"tok2"}
    assert slots.read("byos/claude/rewritten") == {"CLAUDE_CODE_OAUTH_TOKEN": b"new"}
    assert slots.describe("byos/claude/retired")["set"] is False
    # Once: a second pass carries nothing, and the legacy marks are cleared; told the names
    # (metadata only), it reads no value at all.
    assert revision.adopt(db, store, store.legacy, WS) == []
    reads = cluster.secret_data_reads
    assert revision.adopt(db, store, store.legacy, WS, store.legacy_names) == []
    assert cluster.secret_data_reads == reads
    with db() as conn:
        marked = conn.execute(
            "SELECT slot FROM sortyard.credential_slot WHERE legacy AND slot LIKE 'byos/claude/%'"
        ).fetchall()
    assert marked == []
    assert cluster.violations == []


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


def test_outside_a_pod_the_kubernetes_store_fails_as_a_store_error() -> None:
    with pytest.raises(CredentialStoreError, match="service account"):
        KubernetesCredentialStore(environ={})
    with pytest.raises(CredentialStoreError, match="service account"):
        open_store({"KUBERNETES_SERVICE_HOST": "10.0.0.1", "KUBERNETES_SERVICE_PORT": "443"})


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


@requires_postgres
def test_a_value_a_sign_in_wrote_is_carried_over_as_that_sign_ins_workspaces(
    db: Any, cluster: FakeCluster
) -> None:
    """The earlier release's registry gave a slot to workspace B (and so migration 0032's seed
    did), but the value there was written by a sign-in of workspace A (its flow is the value's
    recorded writer). The carry-over holds the slot by A and names the flow as the writer: B's
    write of it is refused, A's rotation goes through."""
    from psycopg.types.json import Jsonb

    slots = _slots(db, cluster)
    slot, flow = "byos/claude/seeded-wrong", "claude-seeded-wrong-a"
    shared = cluster.objects[("secret", secret_name("byos/claude"))]
    shared["data"] = {"seeded-wrong.CLAUDE_CODE_OAUTH_TOKEN": base64.b64encode(b"a").decode()}
    shared["metadata"]["labels"].update(
        {STAMP + "seeded-wrong": "1767225600", "revision.sortyard.io/seeded-wrong": flow}
    )
    with db() as conn:
        conn.execute(
            "INSERT INTO sortyard.sign_in_flow (workspace_id, flow_id, provider, name, state,"
            " expires_at, created_by, ended_at) VALUES (%s, %s, 'claude', 'seeded-wrong',"
            " 'complete', now(), %s, now())",
            [WS, flow, Jsonb({"kind": "system", "id": "test"})],
        )
        conn.execute(
            "INSERT INTO sortyard.credential_slot (slot, revision, workspace_id, legacy)"
            " VALUES (%s, 1, %s, true)",
            [slot, OTHER_WS],
        )
    store = slots.store
    assert isinstance(store, KubernetesCredentialStore)
    reads = cluster.secret_data_reads
    assert store.legacy_writers("byos/claude") == {"seeded-wrong": flow}
    assert cluster.secret_data_reads == reads  # metadata only
    done = revision.adopt(
        db, store, store.legacy, OTHER_WS, store.legacy_names, store.legacy_writers
    )
    assert done == [slot]
    with db() as conn:
        found = revision.current(conn, slot)
    assert found is not None and (found.workspace_id, found.writer) == (WS, flow)
    assert slots.read(slot) == {"CLAUDE_CODE_OAUTH_TOKEN": b"a"}
    with pytest.raises(Refused) as theirs:
        slots.write(slot, OTHER_WS, found.revision, {"CLAUDE_CODE_OAUTH_TOKEN": b"b"})
    assert theirs.value.code == "foreign_slot"
    slots.write(slot, WS, found.revision, {"CLAUDE_CODE_OAUTH_TOKEN": b"a2"})


@requires_postgres
def test_the_api_carries_the_earlier_releases_values_over_at_its_start(
    db: Any, cluster: FakeCluster
) -> None:
    """An installation with the API alone (no kernel) still finds its credentials after an
    upgrade: the API's start carries the earlier release's values over (`sync_credentials`)."""
    from types import SimpleNamespace

    from sortyard.services.api import sync_credentials

    slots = _slots(db, cluster)
    slot = "byok/openai/api-only"
    shared = cluster.objects[("secret", secret_name("byok/openai"))]
    shared["data"] = {"api-only.OPENAI_API_KEY": base64.b64encode(b"sk-old").decode()}
    shared["metadata"]["labels"].update({STAMP + "api-only": "1767225600"})
    with db() as conn:
        conn.execute(
            "INSERT INTO sortyard.credential_slot (slot, revision, workspace_id, legacy)"
            " VALUES (%s, 1, %s, true)",
            [slot, WS],
        )
    with pytest.raises(CredentialStoreError, match="not set"):
        slots.read(slot)
    server = SimpleNamespace(
        config=SimpleNamespace(credential_workspace=WS),
        credential_store=lambda: slots.store,
        connect=db,
    )
    assert sync_credentials(server)  # type: ignore[arg-type]
    assert slots.read(slot) == {"OPENAI_API_KEY": b"sk-old"}
