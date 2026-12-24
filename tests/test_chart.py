"""Acceptance: one Helm chart, one values file, deploys the API service + Postgres."""

from __future__ import annotations

import asyncio
import copy
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time
import tomllib
from collections.abc import Iterator
from typing import Any

import pytest
import yaml

from sortyard import secrets
from sortyard.engine.testing import local_engine
from sortyard.kernel import policy
from sortyard.lane.jobs import DISPATCH_LABEL, ITEM_LABEL, KubeJobs
from sortyard.lane.worker import Keep, WorkerConfig, kept_claim, manifest
from sortyard.secrets.kubernetes import KubernetesCredentialStore, namespace_of
from sortyard.secrets.slots import secret_names
from sortyard.services import feeder, kernel, red_main
from sortyard.services.api import Config, load_lanes
from tests import pg
from tests.chart_mounts import as_started, container_of, named
from tests.fake_github import PEM
from tests.fake_jobs import CONTRACT, FakeCluster, collect_delete, collect_delete_earlier
from tests.runtime_harness import LANE as LANE_TEXT
from tests.worker_harness import LANE, TOKEN

ROOT = pathlib.Path(__file__).resolve().parent.parent
CHART = ROOT / "charts" / "sortyard"
HELM = shutil.which("helm")

if HELM is None:
    if os.environ.get("SORTYARD_REQUIRE_HELM"):
        raise RuntimeError("SORTYARD_REQUIRE_HELM is set but helm is not on PATH")
    pytestmark = pytest.mark.skip(reason="helm not on PATH (CI sets SORTYARD_REQUIRE_HELM)")


def load_all(text: str) -> Any:
    """The documents of a render, read by libyaml: the same documents as `yaml.safe_load_all`,
    in a tenth of the time (most of a render's time was reading it)."""
    return yaml.load_all(text, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))


def render(*args: str, chart: pathlib.Path = CHART) -> list[dict[str, Any]]:
    assert HELM is not None
    out = subprocess.run(
        [HELM, "template", "sy", str(chart), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [doc for doc in load_all(out) if doc]


def by_kind(docs: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [d for d in docs if d["kind"] == kind]


def test_one_values_file() -> None:
    assert [p.name for p in CHART.glob("values*.y*ml")] == ["values.yaml"]


def test_deploys_the_api_service() -> None:
    docs = render()
    (deploy,) = [d for d in by_kind(docs, "Deployment") if d["metadata"]["name"].endswith("-api")]
    (container,) = deploy["spec"]["template"]["spec"]["containers"]
    assert container["command"] == ["sortyard-api"]
    assert container["readinessProbe"]["httpGet"]["path"] == "/readyz"
    assert container["livenessProbe"]["httpGet"]["path"] == "/healthz"
    env = {e["name"]: e for e in container["env"]}
    assert env["SORTYARD_DATABASE_HOST"]["value"] == "sy-sortyard-postgres"
    assert "secretKeyRef" in env["SORTYARD_DATABASE_PASSWORD"]["valueFrom"]
    services = {s["metadata"]["name"]: s for s in by_kind(docs, "Service")}
    assert services["sy-sortyard-api"]["spec"]["ports"][0]["port"] == 8080


def test_deploys_postgres_with_persistent_storage() -> None:
    docs = render()
    (sts,) = by_kind(docs, "StatefulSet")
    assert sts["metadata"]["name"] == "sy-sortyard-postgres"
    (container,) = sts["spec"]["template"]["spec"]["containers"]
    assert container["image"].startswith("postgres:")
    assert sts["spec"]["volumeClaimTemplates"][0]["spec"]["resources"]["requests"]["storage"]
    services = {s["metadata"]["name"]: s for s in by_kind(docs, "Service")}
    assert services["sy-sortyard-postgres"]["spec"]["ports"][0]["port"] == 5432
    (secret,) = by_kind(docs, "Secret")
    assert set(secret["data"]) == {"password"}


def test_deploys_nothing_else_yet() -> None:
    kinds = sorted(d["kind"] for d in render())
    assert kinds == [
        "ConfigMap",
        "Deployment",
        "Job",
        "Secret",
        "Service",
        "Service",
        "StatefulSet",
    ]


def test_external_postgres_drops_the_bundled_one() -> None:
    docs = render(
        "--set",
        "postgres.enabled=false",
        "--set",
        "postgres.external.host=db.example",
        "--set",
        "postgres.auth.existingSecret=pg",
    )
    assert by_kind(docs, "StatefulSet") == []
    assert by_kind(docs, "Secret") == []
    (deploy,) = by_kind(docs, "Deployment")
    env = {e["name"]: e for e in deploy["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert env["SORTYARD_DATABASE_HOST"]["value"] == "db.example"
    assert env["SORTYARD_DATABASE_PASSWORD"]["valueFrom"]["secretKeyRef"]["name"] == "pg"
    (job,) = by_kind(docs, "Job")
    job_env = {e["name"]: e for e in job["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert job_env["PGHOST"]["value"] == "db.example"
    assert job_env["PGPASSWORD"]["valueFrom"]["secretKeyRef"]["name"] == "pg"


def test_image_defaults_to_the_chart_app_version() -> None:
    app_version = yaml.safe_load((CHART / "Chart.yaml").read_text())["appVersion"]
    (deploy,) = by_kind(render(), "Deployment")
    image = deploy["spec"]["template"]["spec"]["containers"][0]["image"]
    assert image == f"ghcr.io/sortyard/sortyard:{app_version}"


IMAGE_REPOSITORY = "registry.example/team/sortyard"
IMAGE_DIGEST = "sha256:" + "0123456789abcdef" * 4


def images(docs: list[dict[str, Any]]) -> dict[tuple[str, str, str], str]:
    """Every container of every rendered workload: (kind, name, container) to its image."""
    found: dict[tuple[str, str, str], str] = {}
    for doc in docs:
        pod = doc.get("spec", {}).get("template", {}).get("spec")
        if not isinstance(pod, dict):
            continue
        for made in [*pod.get("initContainers", []), *pod["containers"]]:
            found[(doc["kind"], doc["metadata"]["name"], made["name"])] = made["image"]
    return found


def test_with_a_digest_every_sortyard_container_is_named_by_it_and_none_by_tag(
    tmp_path: pathlib.Path,
) -> None:
    """Every workload the chart can render (API, engine, kernel) is on; the
    Sortyard containers are the ones the render without a digest gives the Sortyard image."""
    everything = (
        *kernel_values(tmp_path),
        "--set",
        f"image.repository={IMAGE_REPOSITORY}",
        "--set",
        "image.tag=1.2.3",
    )
    by_tag = images(render(*everything))
    ours = {key for key, image in by_tag.items() if image.startswith(IMAGE_REPOSITORY)}
    assert {by_tag[key] for key in ours} == {f"{IMAGE_REPOSITORY}:1.2.3"}
    assert {(name, container) for _, name, container in ours} >= {
        ("sy-sortyard-api", "api"),
        ("sy-sortyard-kernel", "kernel"),
        ("sy-sortyard-kernel", "wait-engine"),
    }

    by_digest = images(render(*everything, "--set", f"image.digest={IMAGE_DIGEST}"))
    assert set(by_digest) == set(by_tag)
    for key, image in by_digest.items():
        if key in ours:
            assert image == f"{IMAGE_REPOSITORY}@{IMAGE_DIGEST}", key
        else:
            # Another image (Postgres, the engine's) is what it was, and is not ours renamed.
            assert image == by_tag[key] and "sortyard" not in image, key


@pytest.mark.parametrize(
    "digest",
    [
        "0123456789abcdef" * 4,  # no algorithm
        "sha256:" + "0123456789abcdef" * 3,  # short
        "sha256:" + "0123456789ABCDEF" * 4,  # upper case
        "sha256:" + "0123456789abcdef" * 4 + "0",  # long
        "sha512:" + "0123456789abcdef" * 8,
        "1.2.3",  # a tag
    ],
)
def test_a_malformed_image_digest_fails_the_render(digest: str) -> None:
    assert "image.digest" in render_fails("--set-string", f"image.digest={digest}")


@pytest.mark.parametrize("value", ["0", "false", "1", "true"])
def test_an_image_digest_that_is_not_a_string_fails_the_render_and_never_means_no_digest(
    value: str,
) -> None:
    # --set (not --set-string) gives the chart a number or a boolean.
    assert "image.digest" in render_fails("--set", f"image.digest={value}")
    render("--set", "image.digest=null")  # unset is the one other way to say "no digest"


def test_an_empty_image_digest_renders_the_image_by_tag_as_before(tmp_path: pathlib.Path) -> None:
    assert HELM is not None
    assert yaml.safe_load((CHART / "values.yaml").read_text())["image"]["digest"] == ""
    everything = kernel_values(tmp_path)

    def text(*args: str) -> str:
        argv = [HELM, "template", "sy", str(CHART), *everything, *args]
        return subprocess.run(argv, check=True, capture_output=True, text=True).stdout

    plain = text()
    assert text("--set", "image.digest=") == plain
    app_version = yaml.safe_load((CHART / "Chart.yaml").read_text())["appVersion"]
    ours = [image for image in images(render(*everything)).values() if "sortyard" in image]
    assert len(ours) >= 3 and set(ours) == {f"ghcr.io/sortyard/sortyard:{app_version}"}


def test_app_version_matches_the_package() -> None:
    from sortyard import __version__

    assert yaml.safe_load((CHART / "Chart.yaml").read_text())["appVersion"] == __version__


MIGRATIONS = CHART / "migrations"


def test_migrations_run_as_a_hook_job_on_install_and_upgrade() -> None:
    """On an upgrade the migrations run before the new pods roll out (pre-upgrade), from this
    release's ConfigMap (a hook created just before the Job); on a fresh install, after the
    release's resources (post-install: the database is one of them)."""
    docs = render()
    (job,) = by_kind(docs, "Job")
    assert job["metadata"]["name"] == "sy-sortyard-migrate"
    annotations = job["metadata"]["annotations"]
    assert set(annotations["helm.sh/hook"].split(",")) == {"post-install", "pre-upgrade"}
    assert "before-hook-creation" in annotations["helm.sh/hook-delete-policy"]
    (cm,) = by_kind(docs, "ConfigMap")
    cm_hooks = cm["metadata"]["annotations"]
    assert set(cm_hooks["helm.sh/hook"].split(",")) == {"post-install", "pre-upgrade"}
    assert int(cm_hooks["helm.sh/hook-weight"]) < int(annotations["helm.sh/hook-weight"])
    # Its own name, never a regular release resource, and removed once the Job has run.
    assert set(cm_hooks["helm.sh/hook-delete-policy"].split(",")) == {
        "before-hook-creation",
        "hook-succeeded",
    }
    pod = job["spec"]["template"]["spec"]
    assert pod["restartPolicy"] == "Never"
    (container,) = pod["containers"]
    assert container["image"].startswith("postgres:")
    assert container["command"] == ["sh", "/migrations/migrate.sh", "/migrations"]
    env = {e["name"]: e for e in container["env"]}
    assert env["PGHOST"]["value"] == "sy-sortyard-postgres"
    assert env["PGPORT"]["value"] == "5432"
    assert env["PGDATABASE"]["value"] == "sortyard"
    assert env["PGUSER"]["value"] == "sortyard"
    assert env["PGPASSWORD"]["valueFrom"]["secretKeyRef"] == {
        "name": "sy-sortyard-postgres",
        "key": "password",
    }
    (mount,) = container["volumeMounts"]
    assert mount["mountPath"] == "/migrations"
    (volume,) = pod["volumes"]
    assert volume["configMap"]["name"] == "sy-sortyard-migrations-hook"


def test_the_job_ships_every_migration_verbatim() -> None:
    (cm,) = by_kind(render(), "ConfigMap")
    assert cm["metadata"]["name"] == "sy-sortyard-migrations-hook"
    files = {p.name: p.read_text() for p in MIGRATIONS.iterdir()}
    assert "migrate.sh" in files
    assert any(name.endswith(".sql") for name in files)
    assert cm["data"] == files


def test_the_default_render_runs_only_the_api_deployment() -> None:
    names = [d["metadata"]["name"] for d in by_kind(render(), "Deployment")]
    assert names == ["sy-sortyard-api"]


# --- the workflow engine server (SY-V3-CHART-ENGINE) -------------------------------------------

ENGINE = ("--set", "engine.enabled=true")
EXTERNAL_ENGINE_DATABASE = (
    *ENGINE,
    "--set",
    "engine.database.host=pg.example",
    "--set",
    "engine.database.username=engine",
    "--set",
    "engine.database.existingSecret=engine-db",
)
# Every setting name the server image reads for a store that is not Postgres.
NO_DIGESTS = ("--set", "engine.image.digest=", "--set", "engine.toolsImage.digest=")


def version(tag: str) -> tuple[str, ...]:
    """The values of a move to another engine version: both tags, and no stale digest."""
    return (
        "--set",
        f"engine.image.tag={tag}",
        "--set",
        f"engine.toolsImage.tag={tag}",
        *NO_DIGESTS,
    )


OTHER_STORES = ("CASSANDRA", "KEYSPACE", "MYSQL", "SQLITE", "ENABLE_ES", "ES_")


def component(docs: list[dict[str, Any]], kind: str, name: str) -> dict[str, Any]:
    (doc,) = [
        d
        for d in by_kind(docs, kind)
        if d["metadata"]["labels"]["app.kubernetes.io/component"] == name
    ]
    return doc


def containers(workload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    pod = workload["spec"]["template"]["spec"]
    return {c["name"]: c for c in pod.get("initContainers", []) + pod["containers"]}


def env_of(container: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {e["name"]: e for e in container["env"]}


def render_fails(*args: str) -> str:
    assert HELM is not None
    proc = subprocess.run(
        [HELM, "template", "sy", str(CHART), *args], capture_output=True, text=True
    )
    assert proc.returncode != 0, "rendered"
    return proc.stderr


def test_engine_enabled_renders_the_server_on_postgres_its_schema_job_and_its_service_and_points_the_api_at_it() -> (  # noqa: E501
    None
):
    """engine.enabled renders the server on Postgres, its schema Job and its Service, and
    points the API at it."""
    values = yaml.safe_load((CHART / "values.yaml").read_text())["engine"]
    docs = render(*ENGINE)

    # The server: the pinned upstream image, storing to the chart's Postgres and nothing else.
    server = containers(component(docs, "Deployment", "engine"))
    engine = server["engine"]
    assert engine["image"] == (
        f"temporalio/server:{values['image']['tag']}@{values['image']['digest']}"
    )
    env = env_of(engine)
    assert env["DB"]["value"] == "postgres12"
    assert env["POSTGRES_SEEDS"]["value"] == "sy-sortyard-postgres"
    assert env["DB_PORT"]["value"] == "5432"
    assert env["POSTGRES_USER"]["value"] == "sortyard"
    assert env["POSTGRES_PWD"]["valueFrom"]["secretKeyRef"] == {
        "name": "sy-sortyard-postgres",
        "key": "password",
    }
    assert env["DBNAME"]["value"] != env["VISIBILITY_DBNAME"]["value"]
    assert engine["securityContext"]["readOnlyRootFilesystem"] is True

    # One Service, in front of the server, and the API pointed at it.
    (service,) = [s for s in by_kind(docs, "Service") if "engine" in s["metadata"]["name"]]
    assert service["metadata"]["name"] == "sy-sortyard-engine"
    (port,) = service["spec"]["ports"]
    assert port["port"] == 7233
    assert port["targetPort"] in [p["name"] for p in engine["ports"] if p["containerPort"] == 7233]
    pod_labels = component(docs, "Deployment", "engine")["spec"]["template"]["metadata"]["labels"]
    assert service["spec"]["selector"].items() <= pod_labels.items()
    api = env_of(containers(component(docs, "Deployment", "api"))["api"])
    assert api["SORTYARD_ENGINE_TARGET"]["value"] == "sy-sortyard-engine:7233"

    # The schema Job: the upstream schema tool of the same version, against the same databases.
    job = component(docs, "Job", "engine-schema")
    steps = containers(job)
    schema = steps["schema"]
    assert schema["image"] == (
        f"temporalio/admin-tools:{values['toolsImage']['tag']}@{values['toolsImage']['digest']}"
    )
    assert values["toolsImage"]["tag"] == values["image"]["tag"]
    assert schema["command"] == ["sh", "/engine/setup.sh", "schema"]
    schema_env = env_of(schema)
    assert schema_env["SQL_HOST"]["value"] == env["POSTGRES_SEEDS"]["value"]
    assert schema_env["SQL_PASSWORD"]["valueFrom"] == env["POSTGRES_PWD"]["valueFrom"]
    assert schema_env["SORTYARD_ENGINE_DATABASE"]["value"] == env["DBNAME"]["value"]
    assert (
        schema_env["SORTYARD_ENGINE_VISIBILITY_DATABASE"]["value"]
        == env["VISIBILITY_DBNAME"]["value"]
    )
    # The script the Job runs is the chart's file, byte for byte.
    config = component(docs, "ConfigMap", "engine")
    assert config["data"]["setup.sh"] == (CHART / "engine" / "setup.sh").read_text()
    (volume,) = [v for v in job["spec"]["template"]["spec"]["volumes"] if "configMap" in v]
    assert volume["configMap"]["name"] == config["metadata"]["name"]


def test_the_engine_stores_to_postgres_only() -> None:
    """must_catch: an engine store other than Postgres rendered."""
    for args in (ENGINE, EXTERNAL_ENGINE_DATABASE):
        docs = render(*args)
        workloads = [
            component(docs, "Deployment", "engine"),
            component(docs, "Job", "engine-schema"),
        ]
        for workload in workloads:
            for container in containers(workload).values():
                names = set(env_of(container))
                assert not [n for n in names if n.startswith(OTHER_STORES)], names
                assert not names & {"VISIBILITY_POSTGRES_SEEDS", "VISIBILITY_DB_PORT"}
        env = env_of(containers(component(docs, "Deployment", "engine"))["engine"])
        # One plugin serves both stores: persistence and visibility are the same Postgres.
        assert env["DB"]["value"] == "postgres12"
    script = (CHART / "engine" / "setup.sh").read_text()
    assert "--plugin postgres12" in script
    assert "cassandra" not in script and "elasticsearch" not in script


def test_the_engine_server_waits_for_the_schema_job_of_its_own_version() -> None:
    """must_catch: the server rendered without its schema Job, or the Job not safe to run
    twice (that it is safe on a real Postgres is the slow workflow's to show)."""
    docs = render(*ENGINE, *version("9.9.9"))
    assert component(docs, "Job", "engine-schema")["metadata"]["name"].startswith(
        "sy-sortyard-engine-schema-"
    )
    server = containers(component(docs, "Deployment", "engine"))
    assert server["engine"]["image"] == "temporalio/server:9.9.9"
    assert containers(component(docs, "Job", "engine-schema"))["schema"]["image"] == (
        "temporalio/admin-tools:9.9.9"
    )
    # The server's pod starts with a wait for the record the Job writes for this version.
    assert list(server) == ["wait-schema", "engine"]
    wait = server["wait-schema"]
    assert wait["command"] == ["sh", "/engine/setup.sh", "wait-schema"]
    job = component(docs, "Job", "engine-schema")
    schema = containers(job)["schema"]
    assert (
        env_of(wait)["SORTYARD_ENGINE_SERVER_VERSION"]["value"]
        == env_of(schema)["SORTYARD_ENGINE_SERVER_VERSION"]["value"]
        == "9.9.9"
    )
    assert (
        env_of(wait)["PGDATABASE"]["value"] == env_of(schema)["SORTYARD_ENGINE_DATABASE"]["value"]
    )
    assert "'9.9.9'" in component(docs, "ConfigMap", "engine")["data"]["mark.sql"]
    # An ordinary Job, not a hook: `helm upgrade --wait` waits for the server, which waits for
    # the Job, so a hook that runs after the wait would never start.
    assert "helm.sh/hook" not in job["metadata"].get("annotations", {})
    assert job["spec"]["template"]["spec"]["restartPolicy"] == "Never"
    # Named by what it does: a new server version is a new Job (a Job cannot be changed in
    # place), and an upgrade that changes nothing of the engine's leaves it alone.
    name = job["metadata"]["name"]
    same = render(*ENGINE, *version("9.9.9"), "--set", "api.replicas=2")
    newer = render(*ENGINE, *version("9.9.10"))
    assert component(same, "Job", "engine-schema")["metadata"]["name"] == name
    assert component(newer, "Job", "engine-schema")["metadata"]["name"] != name
    # Nothing in the script drops or overwrites what is there.
    script = (CHART / "engine" / "setup.sh").read_text()
    assert "--overwrite" not in script and "drop" not in script.replace("drops", "")


def test_no_database_password_is_rendered_outside_the_secret() -> None:
    """must_catch: a database password rendered into a manifest instead of a Secret reference."""
    assert HELM is not None
    password = "pw-3f9a7c51d2"
    out = subprocess.run(
        [
            HELM,
            "template",
            "sy",
            str(CHART),
            *ENGINE,
            "--set",
            f"postgres.auth.password={password}",
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    docs = [doc for doc in load_all(out) if doc]
    (secret,) = by_kind(docs, "Secret")
    others = yaml.safe_dump_all([d for d in docs if d["kind"] != "Secret"])
    assert password not in others and secret["data"]["password"] not in others
    # Every password setting of an engine container is a reference, never a value.
    for workload in (
        component(docs, "Deployment", "engine"),
        component(docs, "Job", "engine-schema"),
    ):
        for container in containers(workload).values():
            for name, entry in env_of(container).items():
                if "PASSWORD" in name or "PWD" in name:
                    assert set(entry["valueFrom"]) == {"secretKeyRef"}, name


def test_the_engine_takes_an_external_postgres_by_secret_reference() -> None:
    """must_allow: an external Postgres such as an operator-managed cluster."""
    docs = render(*EXTERNAL_ENGINE_DATABASE, "--set", "engine.database.create=false")
    server = containers(component(docs, "Deployment", "engine"))
    job = containers(component(docs, "Job", "engine-schema"))
    env = env_of(server["engine"])
    assert env["POSTGRES_SEEDS"]["value"] == "pg.example"
    assert env["POSTGRES_USER"]["value"] == "engine"
    for container, name in (
        (server["engine"], "POSTGRES_PWD"),
        (server["wait-schema"], "PGPASSWORD"),
        (job["schema"], "SQL_PASSWORD"),
    ):
        assert env_of(container)[name]["valueFrom"]["secretKeyRef"] == {
            "name": "engine-db",
            "key": "password",
        }
    assert env_of(job["schema"])["SQL_HOST"]["value"] == "pg.example"
    # An operator-managed cluster hands out databases; the Job is told not to create them.
    assert env_of(job["schema"])["SORTYARD_ENGINE_CREATE_DATABASES"]["value"] == "false"
    # The API keeps the chart's own Postgres.
    api = env_of(containers(component(docs, "Deployment", "api"))["api"])
    assert api["SORTYARD_DATABASE_HOST"]["value"] == "sy-sortyard-postgres"

    # The other external shape: the whole chart on one external server.
    shared = render(
        *ENGINE,
        "--set",
        "postgres.enabled=false",
        "--set",
        "postgres.external.host=db.example",
        "--set",
        "postgres.auth.existingSecret=pg",
    )
    env = env_of(containers(component(shared, "Deployment", "engine"))["engine"])
    assert env["POSTGRES_SEEDS"]["value"] == "db.example"
    assert env["POSTGRES_PWD"]["valueFrom"]["secretKeyRef"]["name"] == "pg"
    assert by_kind(shared, "Secret") == []


def test_rendering_fails_when_the_external_database_secret_reference_is_missing() -> None:
    """Rendering fails when the external database Secret reference is missing."""
    own = ("--set", "engine.database.host=pg.example", "--set", "engine.database.username=engine")
    assert "engine.database.existingSecret is required" in render_fails(*ENGINE, *own)
    shared = ("--set", "postgres.enabled=false", "--set", "postgres.external.host=db.example")
    assert "postgres.auth.existingSecret is required" in render_fails(*ENGINE, *shared)
    # The same values render once the reference is there, and with the engine off.
    render(*ENGINE, *own, "--set", "engine.database.existingSecret=engine-db")
    render(*ENGINE, *shared, "--set", "postgres.auth.existingSecret=pg")
    render(*shared)


def test_an_engine_image_must_be_pinned_to_a_version() -> None:
    for moving in ("latest", "main", "1.32", ""):
        both = ("--set", f"engine.image.tag={moving}", "--set", f"engine.toolsImage.tag={moving}")
        assert "pinned" in render_fails(*ENGINE, *both, *NO_DIGESTS), moving
    values = yaml.safe_load((CHART / "values.yaml").read_text())["engine"]
    for image in ("image", "toolsImage"):
        assert values[image]["digest"].startswith("sha256:") and len(values[image]["digest"]) == 71


def test_engine_enabled_false_renders_the_same_manifests_as_before() -> None:
    """engine.enabled false renders the same manifests as before."""
    assert HELM is not None

    def text(*args: str) -> str:
        return subprocess.run(
            [HELM, "template", "sy", str(CHART), "--set", "postgres.auth.password=x", *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    default = text()
    assert yaml.safe_load((CHART / "values.yaml").read_text())["engine"]["enabled"] is False
    # With the engine off no engine setting reaches a manifest: the render is the same text
    # whatever they are, so it is what the chart rendered before it had an engine.
    inert = text(
        "--set",
        "engine.enabled=false",
        "--set",
        "engine.image.tag=9.9.9",
        "--set",
        "engine.database.host=pg.example",
        "--set",
        "engine.database.existingSecret=unused",
        "--set",
        "engine.namespace.retention=1d",
        "--set",
        "engine.service.port=1",
    )
    assert inert == default
    # And that render is the manifests the chart had before the engine, with nothing of the
    # engine's in them: the same objects, the same API settings.
    docs = [doc for doc in load_all(default) if doc]
    assert sorted((d["kind"], d["metadata"]["name"]) for d in docs) == [
        ("ConfigMap", "sy-sortyard-migrations-hook"),
        ("Deployment", "sy-sortyard-api"),
        ("Job", "sy-sortyard-migrate"),
        ("Secret", "sy-sortyard-postgres"),
        ("Service", "sy-sortyard-api"),
        ("Service", "sy-sortyard-postgres"),
        ("StatefulSet", "sy-sortyard-postgres"),
    ]
    (api,) = by_kind(docs, "Deployment")
    assert [e["name"] for e in api["spec"]["template"]["spec"]["containers"][0]["env"]] == [
        "SORTYARD_API_PORT",
        "SORTYARD_DATABASE_HOST",
        "SORTYARD_DATABASE_PORT",
        "SORTYARD_DATABASE_NAME",
        "SORTYARD_DATABASE_USER",
        "SORTYARD_DATABASE_PASSWORD",
    ]
    without_migrations = yaml.safe_dump_all([d for d in docs if d["kind"] != "ConfigMap"])
    assert "engine" not in without_migrations.lower()
    assert "temporal" not in without_migrations.lower()
    # Every object the engine adds is its own; switching it on changes one existing object,
    # the API Deployment, by the one setting that points it at the engine.
    on = {
        (d["kind"], d["metadata"]["name"]): d
        for d in load_all(text("--set", "engine.enabled=true"))
        if d
    }
    off = {(d["kind"], d["metadata"]["name"]): d for d in docs}
    assert [key for key in off if on[key] != off[key]] == [("Deployment", "sy-sortyard-api")]


def test_whatever_changes_the_schema_job_changes_its_name(tmp_path: pathlib.Path) -> None:
    """A Job's pod template cannot be changed in place, so `helm upgrade` is refused when a
    Job keeps its name and changes its spec. Over every value that reaches the Job, and a chart
    version bump: two renders with the same Job name have the same Job."""
    bumped = tmp_path / "sortyard"
    shutil.copytree(CHART, bumped)
    chart_yaml = yaml.safe_load((bumped / "Chart.yaml").read_text())
    chart_yaml["version"] = "99.0.0"
    (bumped / "Chart.yaml").write_text(yaml.safe_dump(chart_yaml))
    script = tmp_path / "script" / "sortyard"
    shutil.copytree(CHART, script)
    with (script / "engine" / "setup.sh").open("a") as setup:
        setup.write("# changed\n")

    variants: dict[str, list[dict[str, Any]]] = {
        "default": render(*ENGINE),
        "unrelated": render(*ENGINE, "--set", "api.replicas=3", "--set", "engine.replicas=2"),
        "chart version": render(*ENGINE, chart=bumped),
        "script": render(*ENGINE, chart=script),
        "engine version": render(*ENGINE, *version("9.9.9")),
        "external": render(*EXTERNAL_ENGINE_DATABASE),
    }
    for value in (
        "engine.schema.waitSeconds=7",
        "engine.schema.backoffLimit=9",
        "engine.schema.activeDeadlineSeconds=77",
        "engine.schema.ttlSecondsAfterFinished=7",
        "engine.schema.resources.limits.memory=300Mi",
        "engine.schema.resources.requests.cpu=11m",
        "engine.toolsImage.pullPolicy=Always",
        "engine.toolsImage.repository=mirror.example/admin-tools",
        "engine.toolsImage.digest=",
        "imagePullSecrets[0].name=pull",
        "engine.namespace.retention=3d",
        "engine.service.port=7000",
        "engine.database.name=other",
        "engine.database.visibilityName=other_visibility",
        "engine.database.create=false",
        "postgres.auth.username=someone",
    ):
        variants[value] = render(*ENGINE, "--set", value)

    def job(docs: list[dict[str, Any]]) -> tuple[str, dict[str, Any], dict[str, str]]:
        doc = component(docs, "Job", "engine-schema")
        files = component(docs, "ConfigMap", "engine")["data"]
        mounted = {name: files[name] for name in ("setup.sh", "mark.sql")}
        return doc["metadata"]["name"], doc["spec"], mounted

    default_name, default_spec, default_files = job(variants["default"])
    names: dict[str, tuple[dict[str, Any], dict[str, str]]] = {}
    for label, docs in variants.items():
        name, spec, files = job(docs)
        assert names.setdefault(name, (spec, files)) == (spec, files), label
        # Each of these does change the Job or what it runs, so each must have changed the name;
        # the unrelated values change neither.
        changed = (spec, files) != (default_spec, default_files)
        assert changed == (label not in ("default", "unrelated")), label
        assert (name != default_name) == changed, label


def test_a_failed_schema_job_needs_no_hand_to_recover() -> None:
    """A finished Job is removed after its ttl, so the next install or upgrade makes it again,
    and the server's wait for it has a limit, after which the pod fails visibly and retries."""
    docs = render(*ENGINE, "--set", "engine.schema.waitSeconds=120")
    job = component(docs, "Job", "engine-schema")
    assert job["spec"]["ttlSecondsAfterFinished"] > 0
    assert job["spec"]["activeDeadlineSeconds"] > 0
    wait = containers(component(docs, "Deployment", "engine"))["wait-schema"]
    assert env_of(wait)["SORTYARD_ENGINE_WAIT_SECONDS"]["value"] == "120"


@pytest.fixture
def engine_database() -> Iterator[pg.Database]:
    yield from pg.fresh_database()


@pg.requires_postgres
def test_the_server_waits_for_the_schema_record_and_gives_up_at_its_limit(
    engine_database: pg.Database,
) -> None:
    """The init container's command, run for real: it returns once the record the schema Job
    writes for its version is there, and without it fails at its limit instead of waiting on."""
    setup = CHART / "engine" / "setup.sh"
    mark = component(render(*ENGINE), "ConfigMap", "engine")["data"]["mark.sql"]
    tag = yaml.safe_load((CHART / "values.yaml").read_text())["engine"]["image"]["tag"]

    def wait(server_version: str) -> subprocess.CompletedProcess[str]:
        env = {
            **engine_database.env,
            "SORTYARD_ENGINE_SERVER_VERSION": server_version,
            "SORTYARD_ENGINE_WAIT_SECONDS": "2",
        }
        return subprocess.run(
            ["sh", str(setup), "wait-schema"], env=env, capture_output=True, text=True, timeout=60
        )

    started = time.monotonic()
    missing = wait(tag)
    assert missing.returncode != 0 and tag in missing.stderr
    assert time.monotonic() - started < 30
    # The Job's record, written twice (the Job is safe to run again): the wait is over.
    engine_database.run(mark)
    engine_database.run(mark)
    assert engine_database.value("SELECT server_version FROM sortyard_engine_schema") == tag
    assert wait(tag).returncode == 0
    # A record for one version is not a record for the next: an upgraded server still waits.
    assert wait("99.0.0").returncode != 0


def test_the_engine_images_move_together() -> None:
    """The schema tool carries the schema of its own server version, and a digest pins one
    version: a server tag without its tools tag, or a new tag under the old digest, is refused."""
    assert "must be engine.image.tag" in render_fails(
        *ENGINE, "--set", "engine.image.tag=1.33.0", *NO_DIGESTS
    )
    assert "must be engine.image.tag" in render_fails(
        *ENGINE, "--set", "engine.toolsImage.tag=1.33.0", *NO_DIGESTS
    )
    both = ("--set", "engine.image.tag=1.33.0", "--set", "engine.toolsImage.tag=1.33.0")
    for stale in ("engine.toolsImage.digest=", "engine.image.digest="):
        # One digest cleared, the other still the default version's.
        assert "digest" in render_fails(*ENGINE, *both, "--set", stale)
    assert "digest" in render_fails(*ENGINE, *both)
    new = "sha256:" + "ab" * 32
    docs = render(
        *ENGINE,
        *both,
        "--set",
        f"engine.image.digest={new}",
        "--set",
        f"engine.toolsImage.digest={new}",
    )
    server = containers(component(docs, "Deployment", "engine"))["engine"]
    assert server["image"] == f"temporalio/server:1.33.0@{new}"
    render(*ENGINE, *version("1.33.0"))


def test_engine_database_settings_that_would_be_ignored_are_refused() -> None:
    for ignored in ("engine.database.username=engine", "engine.database.existingSecret=engine-db"):
        assert "engine.database.host" in render_fails(*ENGINE, "--set", ignored)


# --- the kernel service (SY-V3-CHART-KERNEL) ----------------------------------------------------

NAMESPACE = "release-ns"
# A fixed password, so that two renders differ only in what the test changes.
RELEASE = ("--namespace", NAMESPACE, "--set", "postgres.auth.password=x")
AGENTS = {
    "build": ["agent", "--build", 'say "hi" <now>'],
    "fix": ["agent", "--fix"],
    "review": ["agent", "--review"],
}
# What a release holds beside the chart: the Secrets its values refer to.
APP_SECRET = {"github-app": {"private-key.pem": PEM.decode()}}
RULE = """version = 1
[[rules]]
state = "building"
outcome = "no-change"
answer = "wait"
reverse = "Send the item a decision request with the answer rebuild."
"""
# The resources the ticket names for the worker Role; it may grant among these and no others.
NAMED_RESOURCES = {
    ("batch", "jobs"),
    ("", "pods"),
    ("", "pods/log"),
    ("", "configmaps"),
    ("", "persistentvolumeclaims"),
    ("", "secrets"),
}


def merged(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in over.items():
        both = isinstance(value, dict) and isinstance(out.get(key), dict)
        out[key] = merged(out[key], value) if both else value
    return out


def kernel_values(tmp_path: pathlib.Path, **over: Any) -> tuple[str, ...]:
    """The arguments of a render with the kernel on: the engine, one lane, the agent commands
    and the GitHub App, with `over` laid on top of the kernel's values (or, for a key that is
    not the kernel's, on the chart's)."""
    top = {key: over.pop(key) for key in list(over) if key in ("postgres", "engine")}
    values = {
        "engine": {"enabled": True},
        "kernel": merged(
            {
                "enabled": True,
                "lanes": {"walwarden": LANE_TEXT},
                "worker": {"agents": AGENTS},
                "github": {"appId": "4242", "appKeySecret": "github-app"},
            },
            over,
        ),
    }
    path = tmp_path / f"values-{len(list(tmp_path.glob('values-*')))}.yaml"
    path.write_text(yaml.safe_dump(merged(values, top)))
    return (*RELEASE, "-f", str(path))


def keyed(docs: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    return {(d["kind"], d["metadata"]["name"]): d for d in docs}


def test_kernel_enabled_renders_the_engine_on_postgres_the_kernel_deployment_and_the_worker_role_and_nothing_else_new(  # noqa: E501
    tmp_path: pathlib.Path,
) -> None:
    """kernel.enabled renders the engine on Postgres, the kernel Deployment and the worker Role
    and nothing else new."""
    docs = render(*kernel_values(tmp_path))
    on, engine_only = keyed(docs), keyed(render(*RELEASE, *ENGINE))
    # The engine on Postgres is there, as the chart renders it without the kernel.
    server = env_of(containers(component(docs, "Deployment", "engine"))["engine"])
    assert server["DB"]["value"] == "postgres12"
    assert (
        on[("Deployment", "sy-sortyard-engine")]
        == engine_only[("Deployment", "sy-sortyard-engine")]
    )
    # What the kernel adds: its Deployment and service account, the Role and its binding, and
    # the two ConfigMaps of files. Nothing else is new.
    assert set(on) - set(engine_only) == {
        ("Deployment", "sy-sortyard-kernel"),
        ("ServiceAccount", "sy-sortyard-kernel"),
        ("Role", "sy-sortyard-kernel"),
        ("RoleBinding", "sy-sortyard-kernel"),
        ("ConfigMap", "sy-sortyard-kernel"),
        ("ConfigMap", "sy-sortyard-lanes"),
        # The API's credential store: its service account, Role and binding, and the four
        # credential Secrets it writes (tested in
        # test_the_apis_role_covers_exactly_the_four_credential_secrets_in_the_worker_namespace).
        ("ServiceAccount", "sy-sortyard-api"),
        ("Role", "sy-sortyard-api"),
        ("RoleBinding", "sy-sortyard-api"),
        *(("Secret", name) for name in secret_names()),
        # The credentials namespace (R3) and the API's and the kernel's Roles there (tested in
        # test_the_credentials_namespace_grants_the_api_and_the_kernel_secrets_there_alone).
        ("Namespace", "sortyard-credentials"),
        ("Role", "sy-sortyard-api-credentials"),
        ("RoleBinding", "sy-sortyard-api-credentials"),
        ("Role", "sy-sortyard-kernel-credentials"),
        ("RoleBinding", "sy-sortyard-kernel-credentials"),
    }
    assert set(engine_only) <= set(on)
    # One existing object changes: the API, which is given the lane files to admit against.
    assert [key for key in engine_only if on[key] != engine_only[key]] == [
        ("Deployment", "sy-sortyard-api")
    ]

    deploy = on[("Deployment", "sy-sortyard-kernel")]
    assert deploy["spec"]["replicas"] == 1 and deploy["spec"]["strategy"] == {"type": "Recreate"}
    pod = deploy["spec"]["template"]["spec"]
    assert pod["serviceAccountName"] == "sy-sortyard-kernel"
    assert pod["securityContext"] == {"runAsNonRoot": True, "runAsUser": 10001}
    made = container_of(deploy, "kernel")
    assert made["command"] == ["sortyard-kernel"]
    assert made["image"] == container_of(on[("Deployment", "sy-sortyard-api")], "api")["image"]
    assert made["securityContext"]["readOnlyRootFilesystem"] is True
    # Connected to the engine the chart renders, and to the API's database.
    api = env_of(container_of(on[("Deployment", "sy-sortyard-api")], "api"))
    env = env_of(made)
    assert env["SORTYARD_ENGINE_TARGET"]["value"] == api["SORTYARD_ENGINE_TARGET"]["value"]
    assert env["SORTYARD_ENGINE_TARGET"]["value"] == "sy-sortyard-engine:7233"
    for name in (n for n in api if n.startswith("SORTYARD_DATABASE_")):
        assert env[name] == api[name], name

    # The service starts on what the Deployment gives it: every required setting is there and
    # every file it names is mounted. Read by the service's own settings loader.
    secrets = {**APP_SECRET, "sy-sortyard-postgres": {"password": "a-database-password"}}
    started = as_started(docs, deploy, "kernel", tmp_path, secrets)
    assert set(kernel.REQUIRED) <= set(started)
    in_cluster = {**started, "KUBERNETES_SERVICE_HOST": "10.96.0.1"}  # what a pod is given
    settings = kernel.Settings.from_env(in_cluster)
    kernel.assemble(replace_jobs_free(settings))  # the App key loads
    assert set(settings.lanes) == {"walwarden"} and settings.lanes["walwarden"].slots == 2
    assert settings.worker.agents == AGENTS
    assert settings.engine_target == "sy-sortyard-engine:7233"
    assert settings.jobs_namespace == NAMESPACE and settings.kube_url is None
    assert settings.decisions == policy.shipped() and "SORTYARD_DECISION_POLICY" not in started
    # ... and the API admits against the same lane files.
    api_started = as_started(docs, on[("Deployment", "sy-sortyard-api")], "api", tmp_path, secrets)
    assert load_lanes(api_started["SORTYARD_LANES_DIR"]) == settings.lanes
    # The pod's own token is its cluster access here, and only here.
    assert pod["automountServiceAccountToken"] is True
    assert "SORTYARD_KUBE_URL" not in started


def replace_jobs_free(settings: kernel.Settings) -> kernel.Settings:
    """The settings with a named API server, so that assembling reads no pod files."""
    from dataclasses import replace

    return replace(settings, kube_url="http://kube.invalid", kube_token_file=os.devnull)


# The runner doctrine as a deployment gives it: markdown with quotes, brackets and newlines.
DOCTRINE_TEXT = '# Doctrine\n\n- **R1. One "credential".** <one> place & no other.\x7f\n'


def test_the_lane_files_the_decision_policy_and_the_worker_configuration_are_values_mounted_as_files(  # noqa: E501
    tmp_path: pathlib.Path,
) -> None:
    """Every value reaches the service through a mounted file, and a change to one starts a new
    pod."""
    second = LANE_TEXT.replace('lane = "walwarden"', 'lane = "other"')
    over = {
        "lanes": {"walwarden": LANE_TEXT, "other": second},
        "decisionPolicy": RULE,
        "observerIntervalSeconds": 3,
        "worker": {
            "gitUrl": "http://git.test/{repository}.git",
            "command": ["sortyard-worker", "--as-configured"],
            "deadlineSeconds": 900,
            "ttlSeconds": 60,
            "tokenAgeSeconds": 120,
            "doctrine": DOCTRINE_TEXT,
            "secrets": {"MODEL_API_KEY": {"secret": "models", "key": "api-key"}},
            "services": {"cluster-api": "http://cluster-api.test/healthz"},
        },
        "github": {"apiUrl": "http://github.test", "appKeySecretKey": "app.pem"},
    }
    docs = render(*kernel_values(tmp_path, **over))
    deploy = named(docs, "Deployment", "sy-sortyard-kernel")
    secrets = {
        "github-app": {"app.pem": PEM.decode()},
        "sy-sortyard-postgres": {"password": "pw"},
    }
    started = as_started(docs, deploy, "kernel", tmp_path, secrets)
    settings = kernel.Settings.from_env({**started, "KUBERNETES_SERVICE_HOST": "10.96.0.1"})
    assert set(settings.lanes) == {"walwarden", "other"}
    assert settings.decisions == policy.load(RULE) and settings.interval == 3
    assert settings.worker == WorkerConfig(
        agents=AGENTS,
        git_url="http://git.test/{repository}.git",
        secrets={"MODEL_API_KEY": ("models", "api-key")},
        services={"cluster-api": "http://cluster-api.test/healthz"},
        command=["sortyard-worker", "--as-configured"],
        deadline=900,
        ttl=60,
        token_age=120,
        doctrine=DOCTRINE_TEXT,
        own_secrets=frozenset({"github-app", "sy-sortyard-postgres"}),
    )
    assert settings.github_api_url == "http://github.test"
    assert settings.github_app_key == PEM
    # The API reads the same decision policy file: the default an item pins (SY-DEC-040).
    api = container_of(named(docs, "Deployment", "sy-sortyard-api"), "api")
    api_env = {e["name"]: e.get("value") for e in api["env"]}
    assert api_env["SORTYARD_DECISION_POLICY"] == "/etc/sortyard/kernel/decision-policy.toml"
    assert {m["name"]: m["mountPath"] for m in api["volumeMounts"]}["kernel-files"] == (
        "/etc/sortyard/kernel"
    )
    # The files are ConfigMaps of the release, mounted read-only.
    mounts = {m["name"]: m for m in container_of(deploy, "kernel")["volumeMounts"]}
    assert mounts["lanes"]["readOnly"] and mounts["kernel"]["readOnly"]
    assert set(named(docs, "ConfigMap", "sy-sortyard-lanes")["data"]) == {
        "walwarden.toml",
        "other.toml",
    }

    # A pod reads its files once: a changed file is a changed pod template, for the kernel and
    # for the API that admits against the lanes.
    def stamps(rendered: list[dict[str, Any]]) -> tuple[str, str]:
        both = [
            named(rendered, "Deployment", name)["spec"]["template"]["metadata"]["annotations"]
            for name in ("sy-sortyard-kernel", "sy-sortyard-api")
        ]
        return both[0]["checksum/files"], both[1]["checksum/lanes"]

    base = stamps(docs)
    assert stamps(render(*kernel_values(tmp_path, **over))) == base
    lane_changed = {**over, "lanes": {"walwarden": LANE_TEXT.replace("slots = 2", "slots = 3")}}
    assert all(
        a != b
        for a, b in zip(stamps(render(*kernel_values(tmp_path, **lane_changed))), base, strict=True)
    )
    for changed in ({"decisionPolicy": ""}, {"worker": {"deadlineSeconds": 901}}):
        kernel_stamp, api_stamp = stamps(render(*kernel_values(tmp_path, **merged(over, changed))))
        assert kernel_stamp != base[0] and api_stamp == base[1], changed


def test_rendering_fails_when_a_required_secret_reference_is_missing(
    tmp_path: pathlib.Path,
) -> None:
    """Rendering fails when a required Secret reference is missing."""
    # must_catch: the kernel rendered with a missing required Secret reference. Its three
    # credentials: the GitHub App key, the database password, the worker cluster's access.
    missing: dict[str, dict[str, Any]] = {
        "kernel.github.appKeySecret is required": {"github": {"appKeySecret": ""}},
        "kernel.github.appKeySecretKey is required": {"github": {"appKeySecretKey": ""}},
        "postgres.auth.existingSecret is required": {
            "postgres": {"enabled": False, "external": {"host": "db.example"}},
            # The engine on its own database, so that only the kernel's reference is missing.
            "engine": {
                "enabled": True,
                "database": {"host": "pg.example", "username": "e", "existingSecret": "engine-db"},
            },
        },
        "kernel.workers.clusterSecret is required": {"workers": {"sameCluster": False}},
    }
    for message, over in missing.items():
        assert message in render_fails(*kernel_values(tmp_path, **over)), message
    # Each renders once its reference is there.
    render(*kernel_values(tmp_path, github={"appKeySecretKey": "key.pem"}))
    external = merged(
        missing["postgres.auth.existingSecret is required"],
        {"postgres": {"auth": {"existingSecret": "pg"}}},
    )
    docs = render(*kernel_values(tmp_path, **external))
    password = env_of(container_of(named(docs, "Deployment", "sy-sortyard-kernel"), "kernel"))[
        "SORTYARD_DATABASE_PASSWORD"
    ]
    assert password["valueFrom"]["secretKeyRef"] == {"name": "pg", "key": "password"}
    render(*kernel_values(tmp_path, workers={"sameCluster": False, "clusterSecret": "lanes"}))

    # No credential is optional, and none is a value: in every render above that succeeds, each
    # Secret the kernel pod uses is named, and nothing marks one optional.
    for over in (
        {},
        external,
        {"workers": {"sameCluster": False, "clusterSecret": "lanes"}},
    ):
        deploy = named(render(*kernel_values(tmp_path, **over)), "Deployment", "sy-sortyard-kernel")
        pod = deploy["spec"]["template"]["spec"]
        refs = [v["secret"] for v in pod["volumes"] if "secret" in v]
        refs += [
            entry["valueFrom"]["secretKeyRef"]
            for made in [*pod["initContainers"], *pod["containers"]]
            for entry in made["env"]
            if "valueFrom" in entry
        ]
        assert len(refs) >= 2
        for ref in refs:
            assert (ref.get("secretName") or ref.get("name")) and "optional" not in ref, ref
        text = yaml.safe_dump(deploy)
        assert "PRIVATE KEY" not in text
        for name, entry in env_of(container_of(deploy, "kernel")).items():
            if re.search("PASSWORD|TOKEN|KEY|KUBE_URL", name):
                is_file = name.endswith("_FILE") and entry["value"].startswith("/var/run/sortyard/")
                assert is_file or set(entry["valueFrom"]) == {"secretKeyRef"}, name


def test_the_kernel_needs_the_engine_a_lane_the_agent_commands_and_the_app() -> None:
    """What the service cannot start without is refused at render, with the value named: the
    service would exit 2 on it, and a pod that restarts for ever is found later."""
    base = (
        "--set",
        "kernel.enabled=true",
        "--set",
        "kernel.github.appId=1",
        "--set",
        "kernel.github.appKeySecret=app",
        "--set-json",
        f"kernel.worker.agents={json.dumps(AGENTS)}",
    )
    lane = ("--set", "kernel.lanes.one=version = 1")
    render(*ENGINE, *base, *lane)
    assert "requires engine.enabled=true" in render_fails(*base, *lane)
    assert "kernel.lanes is required" in render_fails(*ENGINE, *base)
    with_lane = (*base, *lane)
    refused = {
        "kernel.lanes.one is empty": ("--set", "kernel.lanes.one="),
        "is not a file name": ("--set", "kernel.lanes.Bad_Name=x"),
        "kernel.worker.agents.review is required": ("--set-json", "kernel.worker.agents.review=[]"),
        "kernel.github.appId is required": ("--set", "kernel.github.appId="),
        "kernel.workers.clusterSecret applies only": ("--set", "kernel.workers.clusterSecret=x"),
    }
    for message, args in refused.items():
        assert message in render_fails(*ENGINE, *with_lane, *args), message


WATCHED: dict[str, Any] = {
    "lane": "walwarden",
    "project": "proj-app",
    "roleBinding": "rb-red-main",
    "onBehalfOf": "red-main-operator",
    "since": "2026-11-24T22:00:00Z",
}
RED_MAIN: dict[str, Any] = {
    "enabled": True,
    "workspace": "ws-estate",
    "lanes": [WATCHED],
}


def red_main_values(
    tmp_path: pathlib.Path, github: dict[str, Any] | None = None, **over: Any
) -> tuple[str, ...]:
    """A render with the kernel and the red-main observer on, `over` laid on redMain and
    `github` on kernel.github."""
    args = kernel_values(tmp_path, **({"github": github} if github else {}))
    values = yaml.safe_load(pathlib.Path(args[-1]).read_text())
    values["redMain"] = merged(RED_MAIN, over)
    path = tmp_path / f"red-main-{len(list(tmp_path.glob('red-main-*')))}.yaml"
    path.write_text(yaml.safe_dump(values))
    return (*args[:-1], str(path))


def test_red_main_enabled_renders_the_observer_and_nothing_else_new(tmp_path: pathlib.Path) -> None:
    """redMain.enabled renders the observer's Deployment and its watch file, and changes nothing
    else; the service starts on what the Deployment gives it."""
    docs = render(*red_main_values(tmp_path))
    on, kernel_only = keyed(docs), keyed(render(*kernel_values(tmp_path)))
    assert set(on) - set(kernel_only) == {
        ("Deployment", "sy-sortyard-red-main"),
        ("ConfigMap", "sy-sortyard-red-main"),
    }
    assert all(on[key] == kernel_only[key] for key in kernel_only)
    deploy = on[("Deployment", "sy-sortyard-red-main")]
    assert deploy["spec"]["replicas"] == 1 and deploy["spec"]["strategy"] == {"type": "Recreate"}
    pod = deploy["spec"]["template"]["spec"]
    # No Kubernetes access: no service account token, no Role.
    assert pod["automountServiceAccountToken"] is False and "serviceAccountName" not in pod
    made = container_of(deploy, "red-main")
    assert made["command"] == ["sortyard-red-main"]
    assert made["image"] == container_of(on[("Deployment", "sy-sortyard-api")], "api")["image"]
    assert made["securityContext"]["readOnlyRootFilesystem"] is True
    env = env_of(made)
    api = env_of(container_of(on[("Deployment", "sy-sortyard-api")], "api"))
    for name in (n for n in api if n.startswith("SORTYARD_DATABASE_")):
        assert env[name] == api[name], name
    assert env["SORTYARD_API_URL"]["value"] == "http://sy-sortyard-api:8080"
    secrets = {**APP_SECRET, "sy-sortyard-postgres": {"password": "a-database-password"}}
    started = as_started(docs, deploy, "red-main", tmp_path, secrets)
    assert set(red_main.REQUIRED) <= set(started)
    assert pod["enableServiceLinks"] is False
    # Even given the link variables Kubernetes sets for the API Service of a release named
    # sortyard (as on the estate, where the first start failed on it), the service starts.
    started = {**started, "SORTYARD_API_PORT": "tcp://10.0.100.229:8080"}
    observer, interval = red_main.build(started)  # the App key loads, the watch file parses
    assert interval == 60
    (watch,) = observer.watches
    assert (watch.lane, watch.project, watch.role_binding, watch.on_behalf_of) == (
        "walwarden",
        "proj-app",
        "rb-red-main",
        "red-main-operator",
    )
    assert watch.repositories == tuple(
        sorted(load_lanes(started["SORTYARD_LANES_DIR"])["walwarden"].repositories)
    )
    # Off, nothing of it is rendered.
    assert not [
        d
        for d in render(*red_main_values(tmp_path, enabled=False))
        if "red-main" in d["metadata"]["name"]
    ]


def test_red_main_every_lane_watches_the_lanes_with_required_ci_from_the_lane_files(
    tmp_path: pathlib.Path,
) -> None:
    """redMain.everyLane watches every lane whose repositories run required CI, with no list
    of lanes (sy-red-main-watch-sortyard): the service starts on it and watches them."""
    every = {
        "enabled": True,
        "roleBinding": "rb-red-main",
        "onBehalfOf": "red-main-operator",
        "since": "2026-12-19T00:00:00Z",
    }
    docs = render(*red_main_values(tmp_path, lanes=[], everyLane=every))
    deploy = keyed(docs)[("Deployment", "sy-sortyard-red-main")]
    secrets = {**APP_SECRET, "sy-sortyard-postgres": {"password": "a-database-password"}}
    started = as_started(docs, deploy, "red-main", tmp_path, secrets)
    observer, _ = red_main.build(started)
    lanes = load_lanes(started["SORTYARD_LANES_DIR"])
    expected = sorted(name for name, lane in lanes.items() if red_main.required_ci(lane))
    assert expected and [w.lane for w in observer.watches] == expected
    assert {w.role_binding for w in observer.watches} == {"rb-red-main"}
    message = "redMain.everyLane.since is required"
    assert message in render_fails(
        *red_main_values(tmp_path, lanes=[], everyLane={**every, "since": None})
    )


def test_red_main_upgraded_with_canary_only_values_watches_every_lane_with_required_ci(
    tmp_path: pathlib.Path,
) -> None:
    """An upgrade that keeps the existing canary-only values (redMain.lanes, no everyLane)
    watches the sortyard lane too: everyLane is on by default and takes its binding, accountable
    human and since from the listed lane; `enabled: false` keeps the listed lanes only."""
    sortyard = LANE_TEXT.replace('lane = "walwarden"', 'lane = "sortyard"').replace(
        'name = "', 'name = "sortyard-'
    )

    def values(**over: Any) -> tuple[str, ...]:
        args = red_main_values(tmp_path, **over)
        made = yaml.safe_load(pathlib.Path(args[-1]).read_text())
        made["kernel"]["lanes"]["sortyard"] = sortyard
        pathlib.Path(args[-1]).write_text(yaml.safe_dump(made))
        return args

    docs = render(*values())
    deploy = keyed(docs)[("Deployment", "sy-sortyard-red-main")]
    secrets = {**APP_SECRET, "sy-sortyard-postgres": {"password": "a-database-password"}}
    started = as_started(docs, deploy, "red-main", tmp_path, secrets)
    observer, _ = red_main.build(started)
    watched = {w.lane: w for w in observer.watches}
    listed = {lane["lane"] for lane in RED_MAIN["lanes"]}
    assert set(watched) == listed | {"sortyard"}
    assert watched["sortyard"].role_binding == WATCHED["roleBinding"]
    assert watched["sortyard"].on_behalf_of == WATCHED["onBehalfOf"]
    docs = render(*values(everyLane={"roleBindings": {"sortyard": "rb-sortyard"}}))
    deploy = keyed(docs)[("Deployment", "sy-sortyard-red-main")]
    started = as_started(docs, deploy, "red-main", tmp_path, secrets)
    bound = {w.lane: w.role_binding for w in red_main.build(started)[0].watches}
    assert bound == {"walwarden": WATCHED["roleBinding"], "sortyard": "rb-sortyard"}
    docs = render(*values(everyLane={"enabled": False}))
    deploy = keyed(docs)[("Deployment", "sy-sortyard-red-main")]
    started = as_started(docs, deploy, "red-main", tmp_path, secrets)
    assert {w.lane for w in red_main.build(started)[0].watches} == listed


def test_red_main_needs_the_kernel_a_workspace_and_watched_lanes_the_kernel_declares(
    tmp_path: pathlib.Path,
) -> None:
    """What the observer cannot start on is refused at render, with the value named."""
    assert "requires kernel.enabled=true" in render_fails(
        *RELEASE, *ENGINE, "--set", "redMain.enabled=true", "--set", "redMain.workspace=ws"
    )
    refused: dict[str, dict[str, Any]] = {
        "redMain.workspace is required": {"workspace": ""},
        "redMain.lanes is required": {"lanes": []},
        'lane "nowhere" is not one of kernel.lanes': {"lanes": [{**WATCHED, "lane": "nowhere"}]},
        "is not an RFC 3339 time with its offset": {
            "lanes": [{**WATCHED, "since": "2026-11-24 22:00"}]
        },
        "redMain.lanes[].roleBinding is required": {"lanes": [{**WATCHED, "roleBinding": ""}]},
        "redMain.lanes[].onBehalfOf is required": {"lanes": [{**WATCHED, "onBehalfOf": ""}]},
    }
    for message, over in refused.items():
        assert message in render_fails(*red_main_values(tmp_path, **over)), message


FED: dict[str, Any] = {
    "lane": "walwarden",
    "project": "proj-app",
    "roleBinding": "rb-feeder",
    "onBehalfOf": "feeder-human",
}
FEEDER: dict[str, Any] = {"enabled": True, "workspace": "ws-estate", "lanes": [FED]}


def feeder_values(tmp_path: pathlib.Path, **over: Any) -> tuple[str, ...]:
    """A render with the kernel and the feeder on, `over` laid on feeder."""
    args = kernel_values(tmp_path)
    values = yaml.safe_load(pathlib.Path(args[-1]).read_text())
    values["feeder"] = merged(FEEDER, over)
    path = tmp_path / f"feeder-{len(list(tmp_path.glob('feeder-*')))}.yaml"
    path.write_text(yaml.safe_dump(values))
    return (*args[:-1], str(path))


def test_feeder_enabled_renders_the_feeder_and_nothing_else_new(tmp_path: pathlib.Path) -> None:
    """feeder.enabled renders the feeder's Deployment and its file, and changes nothing else;
    the service starts on what the Deployment gives it. Off (the default), nothing of it."""
    docs = render(*feeder_values(tmp_path))
    on, kernel_only = keyed(docs), keyed(render(*kernel_values(tmp_path)))
    assert set(on) - set(kernel_only) == {
        ("Deployment", "sy-sortyard-feeder"),
        ("ConfigMap", "sy-sortyard-feeder"),
    }
    assert all(on[key] == kernel_only[key] for key in kernel_only)
    deploy = on[("Deployment", "sy-sortyard-feeder")]
    assert deploy["spec"]["replicas"] == 1 and deploy["spec"]["strategy"] == {"type": "Recreate"}
    pod = deploy["spec"]["template"]["spec"]
    assert pod["automountServiceAccountToken"] is False and "serviceAccountName" not in pod
    assert pod["enableServiceLinks"] is False
    made = container_of(deploy, "feeder")
    assert made["command"] == ["sortyard-feeder"]
    assert made["image"] == container_of(on[("Deployment", "sy-sortyard-api")], "api")["image"]
    assert made["securityContext"]["readOnlyRootFilesystem"] is True
    env = env_of(made)
    api = env_of(container_of(on[("Deployment", "sy-sortyard-api")], "api"))
    for name in (n for n in api if n.startswith("SORTYARD_DATABASE_")):
        assert env[name] == api[name], name
    secrets = {"sy-sortyard-postgres": {"password": "a-database-password"}}
    started = as_started(docs, deploy, "feeder", tmp_path, secrets)
    assert set(feeder.REQUIRED) <= set(started)
    built, interval = feeder.build({**started, "SORTYARD_API_PORT": "tcp://10.0.100.229:8080"})
    assert interval == 60
    (fed,) = built.fed
    assert (fed.lane.name, fed.project, fed.role_binding, fed.on_behalf_of) == (
        "walwarden",
        "proj-app",
        "rb-feeder",
        "feeder-human",
    )
    assert fed.take_filed is False
    taking = render(*feeder_values(tmp_path, lanes=[{**FED, "takeFiled": True}]))
    (config,) = [
        d
        for d in taking
        if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "sy-sortyard-feeder"
    ]
    assert "take-filed = true" in config["data"]["feeder.toml"]
    # Asks only when a lane says so, and no key otherwise: a feeder before SY-DEC-045 (an image
    # rolled back) refuses a key it does not know.
    assert "take-asks" not in config["data"]["feeder.toml"]
    asking = render(*feeder_values(tmp_path, lanes=[{**FED, "takeAsks": True}]))
    (config,) = [
        d
        for d in asking
        if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "sy-sortyard-feeder"
    ]
    assert "take-asks = true" in config["data"]["feeder.toml"]
    assert not [d for d in render(*kernel_values(tmp_path)) if "feeder" in d["metadata"]["name"]]


def test_feeder_needs_the_kernel_a_workspace_and_lanes_the_kernel_declares(
    tmp_path: pathlib.Path,
) -> None:
    assert "requires kernel.enabled=true" in render_fails(
        *RELEASE, *ENGINE, "--set", "feeder.enabled=true", "--set", "feeder.workspace=ws"
    )
    refused: dict[str, dict[str, Any]] = {
        "feeder.workspace is required": {"workspace": ""},
        "feeder.lanes is required": {"lanes": []},
        'lane "nowhere" is not one of kernel.lanes': {"lanes": [{**FED, "lane": "nowhere"}]},
        "feeder.lanes[].roleBinding is required": {"lanes": [{**FED, "roleBinding": ""}]},
        "feeder.lanes[].onBehalfOf is required": {"lanes": [{**FED, "onBehalfOf": ""}]},
        'lane "walwarden" is listed twice': {"lanes": [FED, {**FED, "project": "other"}]},
    }
    for message, over in refused.items():
        assert message in render_fails(*feeder_values(tmp_path, **over)), message


APPS_DIR = "/var/run/sortyard/github-apps/"
SORTYARD_APP: dict[str, Any] = {
    "name": "sortyard",
    "appId": 6000359,
    "appKeySecret": "sortyard-app",
    "repositories": ["sortyard/sortyard"],
}
ESTATE_APP: dict[str, Any] = {
    "name": "estate",
    "appId": "77",
    "appKeySecret": "estate-app",
    "appKeySecretKey": "key.pem",
    "repositories": ["noncelogic/*"],
}


def test_more_github_apps_each_render_a_key_mount_and_an_entry_in_the_kernel_and_red_main(
    tmp_path: pathlib.Path,
) -> None:
    """kernel.github.apps gives the kernel and red-main pods one key mount and one entry of
    SORTYARD_GITHUB_APPS per App, and each service routes by them as it starts."""
    docs = render(*red_main_values(tmp_path, github={"apps": [SORTYARD_APP, ESTATE_APP]}))
    secrets = {
        **APP_SECRET,
        "sortyard-app": {"private-key.pem": PEM.decode()},
        "estate-app": {"key.pem": PEM.decode()},
        "sy-sortyard-postgres": {"password": "pw"},
    }
    for name, container in (("sy-sortyard-kernel", "kernel"), ("sy-sortyard-red-main", "red-main")):
        deploy = named(docs, "Deployment", name)
        made = container_of(deploy, container)
        mounts = [m["name"] for m in made["volumeMounts"] if m["name"].startswith("github-app")]
        assert mounts == ["github-app", "github-app-sortyard", "github-app-estate"], name
        entries = json.loads(env_of(made)["SORTYARD_GITHUB_APPS"]["value"])
        assert [(e["name"], e["app-id"], e["repositories"]) for e in entries] == [
            ("sortyard", "6000359", ["sortyard/sortyard"]),
            ("estate", "77", ["noncelogic/*"]),
        ]
        started = as_started(docs, deploy, container, tmp_path, secrets)
        # The key files inside the JSON value, where the pod mounts them, on disk here.
        mounted = f"{tmp_path}/{container}/github-app-"
        started["SORTYARD_GITHUB_APPS"] = json.dumps(
            [{**e, "key-file": e["key-file"].replace(APPS_DIR, mounted)} for e in entries]
        )
        github = (
            kernel.github_apps(
                kernel.Settings.from_env({**started, "KUBERNETES_SERVICE_HOST": "x"})
            )
            if container == "kernel"
            else red_main.build(started)[0].github
        )
        served = [github.of(r) for r in ("sortyard/sortyard", "noncelogic/x", "other/y")]
        assert len(set(map(id, served))) == 3 and served[2] is github.default, name
    # A Secret name and key that read as a number and a boolean render as strings.
    odd = {**ESTATE_APP, "appKeySecret": "123", "appKeySecretKey": "true"}
    found = []
    for doc in render(*red_main_values(tmp_path, github={"apps": [odd]})):
        for volume in doc.get("spec", {}).get("template", {}).get("spec", {}).get("volumes", []):
            if volume["name"] == "github-app-estate":
                assert volume["secret"] == {
                    "secretName": "123",
                    "items": [{"key": "true", "path": "true"}],
                }, doc["metadata"]["name"]
                found.append(doc["metadata"]["name"])
    assert sorted(found) == ["sy-sortyard-kernel", "sy-sortyard-red-main"]
    # None: the pods are as they were.
    assert render(*red_main_values(tmp_path, github={"apps": []})) == render(
        *red_main_values(tmp_path)
    )


def secrets_read(node: Any) -> set[str]:
    """The name of every Secret a rendered object reads: mounted, by a key, whole or to pull."""
    found: set[str] = set()
    if isinstance(node, list):
        return found.union(*map(secrets_read, node))
    if not isinstance(node, dict):
        return found
    for key, value in node.items():
        if key == "imagePullSecrets":
            found |= {each["name"] for each in value}
        elif key == "secret" and isinstance(value, dict) and "secretName" in value:
            found.add(value["secretName"])
        elif key in ("secretKeyRef", "secretRef"):
            found.add(value["name"])
        else:
            found |= secrets_read(value)
    return found


def test_the_worker_configuration_names_every_secret_the_release_itself_reads(
    tmp_path: pathlib.Path,
) -> None:
    """R1 (sy-command-runs): the kernel gives a command no key of one, whatever its name."""
    odd = {**ESTATE_APP, "appKeySecret": "123"}
    lessons = {**LESSONS, "secret": {"name": "memory", "key": "token"}}
    top = {
        "kernel": {
            "github": {"appKeySecret": "robot", "apps": [SORTYARD_APP, odd]},
            "workers": {"sameCluster": False, "clusterSecret": "far-cluster"},
            "worker": {"lessons": lessons},
            "auth": {
                "publicUrl": "https://sortyard.example",
                "workspace": "w",
                "oidc": {"issuer": "https://id.example", "existingSecret": "sign-in"},
            },
        },
        "imagePullSecrets": [{"name": "pull"}],
        "notify": {
            "enabled": True,
            "workspace": "w",
            "channels": ["fake"],
            "tokenSecret": {"name": "notifier"},
            "secrets": {"fake": "notify-fake"},
        },
        "engine": {"database": {"host": "db", "username": "u", "existingSecret": "engine-db"}},
    }
    path = tmp_path / "every.yaml"
    path.write_text(yaml.safe_dump(top))
    docs = render(*red_main_values(tmp_path), "-f", str(path))
    own = kernel.worker_config(worker_toml(docs)).own_secrets
    read = secrets_read(docs)
    assert {"robot", "sortyard-app", "123", "far-cluster", "memory", "engine-db"} <= read
    assert {"pull", "sign-in", "notifier", "notify-fake", "sy-sortyard-postgres"} <= read
    assert own is not None and set(own) == read
    # The least a release reads: the App's key and the database's password.
    least = kernel.worker_config(worker_toml(render(*kernel_values(tmp_path)))).own_secrets
    assert least == frozenset({"github-app", "sy-sortyard-postgres"})


def test_a_named_storage_class_reaches_the_worker_configuration_and_admission(
    tmp_path: pathlib.Path,
) -> None:
    """sy-command-runs-resume: the kernel makes a kept volume of it, and the API then admits
    `keep`; by default no class is named, and neither does."""

    def read(**keep: Any) -> tuple[Keep | None, bool]:
        docs = render(*kernel_values(tmp_path, workers={"keep": keep}))
        deploy = named(docs, "Deployment", "sy-sortyard-api")
        given = env_of(container_of(deploy, "api"))
        env = {name: entry["value"] for name, entry in given.items() if "value" in entry}
        return kernel.worker_config(worker_toml(docs)).keep, Config.from_env(env).command_keep

    assert read() == (None, False)
    assert read(storageClass="fast") == (Keep("fast", "10Gi"), True)
    # Every way Kubernetes takes a quantity, and none it does not, in the chart and the kernel.
    for size in ("500Mi", "1.5Gi", ".5Ti", "2.", "+1G", "2E", "0.1Ei", "900000m"):
        assert read(storageClass="fast", size=size) == (Keep("fast", size), True)
    for number in (10737418240, "1e10", "1.5E+3"):  # which YAML may read as a number
        given = read(storageClass="fast", size=number)[0]
        assert given is not None and float(given.size) == float(number)
    assert "size is required" in render_fails(
        *kernel_values(tmp_path, workers={"keep": {"storageClass": "fast", "size": ""}})
    )
    for size in ("lots", "0", "0.0Gi", "-1Gi", "1.5.1Gi", "1 Gi", "10GB", "10gi", ".", "e3", "1e"):
        keep = {"storageClass": "fast", "size": size}
        assert "not a quantity" in render_fails(*kernel_values(tmp_path, workers={"keep": keep}))
        with pytest.raises(ValueError, match="a quantity"):
            Keep("fast", size)


def test_the_kernel_may_read_the_storage_class_named_for_kept_volumes_and_nothing_else_cluster_wide(
    tmp_path: pathlib.Path,
) -> None:
    """sy-command-runs-resume: rendered only with a class, in the release's cluster; the README
    gives the same rule for another one."""
    keep = {"keep": {"storageClass": "fast"}}
    docs = render(*kernel_values(tmp_path, workers=keep))
    (role,), (binding,) = by_kind(docs, "ClusterRole"), by_kind(docs, "ClusterRoleBinding")
    rule = {
        "apiGroups": ["storage.k8s.io"],
        "resources": ["storageclasses"],
        "resourceNames": ["fast"],
        "verbs": ["get"],
    }
    assert role["rules"] == [rule]
    assert binding["roleRef"]["name"] == role["metadata"]["name"]
    assert binding["subjects"] == [
        {"kind": "ServiceAccount", "name": "sy-sortyard-kernel", "namespace": NAMESPACE}
    ]
    text = (ROOT / "README.md").read_text()
    marked = "<!-- remote-worker-cluster-role -->\n```yaml\n"
    documented = yaml.safe_load(text.split(marked, 1)[1].split("```", 1)[0])["rules"]
    assert documented == [{**rule, "resourceNames": ["<kernel.workers.keep.storageClass>"]}]
    other = {"sameCluster": False, "clusterSecret": "lane-cluster", **keep}
    assert not by_kind(render(*kernel_values(tmp_path, workers=other)), "ClusterRole")


def test_more_github_apps_that_overlap_or_lack_a_key_fail_the_render(
    tmp_path: pathlib.Path,
) -> None:
    refused: dict[str, list[dict[str, Any]]] = {
        "Sortyard/sortyard is matched by two Apps: sortyard and estate": [
            SORTYARD_APP,
            {**ESTATE_APP, "repositories": ["noncelogic/*", "Sortyard/sortyard"]},
        ],
        "kernel.github.apps[sortyard].appKeySecret is required": [
            {**SORTYARD_APP, "appKeySecret": ""}
        ],
        "kernel.github.apps[estate].appKeySecretKey is required": [
            {**ESTATE_APP, "appKeySecretKey": ""}
        ],
        "kernel.github.apps[estate].appId is required": [{**ESTATE_APP, "appId": ""}],
        '"sortyard" is not owner/name or owner/*': [{**SORTYARD_APP, "repositories": ["sortyard"]}],
        '"estate" is not a unique name': [ESTATE_APP, ESTATE_APP],
    }
    for message, apps in refused.items():
        assert message in render_fails(*kernel_values(tmp_path, github={"apps": apps})), message
    # An exact name and its owner's wildcard in two Apps do not overlap: the exact one wins.
    render(
        *kernel_values(
            tmp_path,
            github={"apps": [SORTYARD_APP, {**ESTATE_APP, "repositories": ["sortyard/*"]}]},
        )
    )


def test_kernel_enabled_false_renders_the_same_manifests_as_before(tmp_path: pathlib.Path) -> None:
    """kernel.enabled false renders the same manifests as before."""
    assert HELM is not None
    assert yaml.safe_load((CHART / "values.yaml").read_text())["kernel"]["enabled"] is False

    def text(*args: str) -> str:
        return subprocess.run(
            [HELM, "template", "sy", str(CHART), "--set", "postgres.auth.password=x", *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    # With the kernel off no kernel value reaches a manifest: the render is the same text
    # whatever they are, with the engine off and with it on, so it is what the chart rendered
    # before it had a kernel. (The pull request that added the kernel compared these two
    # renders with the ones of the commit before it: the same text.)
    inert = kernel_values(tmp_path, enabled=False, decisionPolicy=RULE)
    values = yaml.safe_load(pathlib.Path(inert[-1]).read_text())
    del values["engine"]
    off = tmp_path / "off.yaml"
    off.write_text(yaml.safe_dump(values))
    for others in ((), ENGINE):
        assert text(*others, "-f", str(off)) == text(*others), others
    # ... and nothing of the kernel's is in it: no object of its own, and the API as it was.
    for others in ((), ENGINE):
        docs = [doc for doc in load_all(text(*others)) if doc]
        kinds = {d["kind"] for d in docs}
        assert not kinds & {"Role", "RoleBinding", "ClusterRole", "ServiceAccount"}
        assert not [d["metadata"]["name"] for d in docs if "kernel" in d["metadata"]["name"]]
        api = named(docs, "Deployment", "sy-sortyard-api")
        made = container_of(api, "api")
        assert "SORTYARD_LANES_DIR" not in env_of(made)
        assert "volumeMounts" not in made and "volumes" not in api["spec"]["template"]["spec"]
        assert "annotations" not in api["spec"]["template"]["metadata"]
        rest = yaml.safe_dump_all([d for d in docs if d["kind"] != "ConfigMap"])
        assert "kernel" not in rest.lower() and "lanes" not in rest.lower()


#: The one object outside the worker namespace the jobs port reads.
STORAGE_CLASS = "/apis/storage.k8s.io/v1/storageclasses/fast"


def exercised_port() -> set[tuple[str, str, str]]:
    """Every call the jobs port makes, as (API group, resource, verb): the real client run
    through each of its methods against the fake API server, and its requests read back."""
    config = WorkerConfig(agents={"build": ["a"], "fix": ["a"], "review": ["a"]})

    def job(name: str, dispatch: int) -> dict[str, Any]:
        labels = {ITEM_LABEL: "one", DISPATCH_LABEL: str(dispatch)}
        return manifest(name, LANE, config, 1800, labels)

    with FakeCluster() as cluster:
        # The Secrets the lane's worker pods mount, there before any Job, as in a cluster.
        cluster.add_secret("deploy-token", {"DEPLOY_TOKEN": "v"})
        cluster.add_secret("model-api-key", {"MODEL_API_KEY": "v"})
        jobs = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
        jobs.launch(job("sy-one-1", 1), brief="{}", token=lambda: TOKEN, stamp="1")
        jobs.launch(job("sy-one-1", 1), brief="{}", token=lambda: TOKEN, stamp="1")
        jobs.status("sy-one-1")
        jobs.secret_minted("sy-one-1")
        jobs.refresh_secret("sy-one-1", TOKEN, "2")
        jobs.launch(job("sy-one-2", 2), brief="{}", token=lambda: TOKEN, stamp="1")
        jobs.history("sy-one-2")  # no Secret: the brief ConfigMap is read
        collect_delete_earlier(jobs, "one", 2)
        cluster.finish("sy-one-2", "{}")
        jobs.status("sy-one-2")
        cluster.write("sy-one-2", "agent", "a line\n")
        assert "a line" in (jobs.logs("sy-one-2", {}, 1024) or {})["agent"]
        jobs.delete_secret("sy-one-2")
        collect_delete(jobs, "sy-one-2")
        claim = kept_claim("here", "ws", "one", Keep("fast", "1Gi"))
        volume = jobs.keep_volume(claim)
        assert jobs.keep_volume(claim) == volume  # there already: read
        jobs.keep_secrets(volume, [("deploy-token", "DEPLOY_TOKEN")])
        jobs.keep_secrets(volume, [("model-api-key", "MODEL_API_KEY")])
        for volume in jobs.kept_volumes():
            jobs.delete_volume(volume)
        assert cluster.violations == []
        exchanges = list(cluster.exchanges)
    # That was the whole port: every operation its contract fragment holds was made.
    vendored = {
        operation["operationId"]
        for methods in json.loads(CONTRACT.read_text())["paths"].values()
        for operation in methods.values()
    }
    assert {exchange.operation for exchange in exchanges} == vendored
    verbs = {"POST": "create", "PATCH": "patch", "PUT": "update"}
    calls = set()
    for exchange in exchanges:
        if exchange.path == STORAGE_CLASS:  # of the whole cluster: its own ClusterRole
            assert exchange.method == "GET"
            continue
        found = re.fullmatch(
            r"/(?:api/v1|apis/(?P<group>[^/]+)/v1)/namespaces/(?P<namespace>[^/]+)"
            r"/(?P<resource>[^/]+)(?P<name>/[^/]+)?(?P<sub>/.+)?",
            exchange.path,
        )
        assert found and found["namespace"] == cluster.namespace, exchange.path
        named_one = bool(found["name"])
        verb = (
            verbs.get(exchange.method)
            or {
                ("GET", True): "get",
                ("GET", False): "list",
                ("DELETE", True): "delete",
                ("DELETE", False): "deletecollection",
            }[exchange.method, named_one]
        )
        calls.add((found["group"] or "", found["resource"] + (found["sub"] or ""), verb))
    return calls


def granted(role: dict[str, Any]) -> set[tuple[str, str, str]]:
    grants = set()
    for rule in role["rules"]:
        assert set(rule) == {"apiGroups", "resources", "verbs"}, rule  # no resourceNames, no URLs
        for group in rule["apiGroups"]:
            for resource in rule["resources"]:
                for verb in rule["verbs"]:
                    grants.add((group, resource, verb))
    return grants


def test_the_worker_role_grants_what_the_jobs_port_calls_in_the_worker_namespace_and_no_more(
    tmp_path: pathlib.Path,
) -> None:
    """must_catch: a Role that grants more than the worker namespace resources named."""
    calls = exercised_port()
    for over, namespace in (({}, NAMESPACE), ({"workers": {"namespace": "lanes"}}, "lanes")):
        docs = render(*kernel_values(tmp_path, **over))
        role = named(docs, "Role", "sy-sortyard-kernel")
        grants = granted(role)
        # Exactly what the port calls: nothing it needs is missing, nothing more is granted.
        assert grants == calls
        assert not [grant for grant in grants if "*" in grant]
        assert {(group, resource) for group, resource, _ in grants} <= NAMED_RESOURCES
        # In the worker namespace only: a Role there, bound to the kernel's service account
        # and to no one else, and nothing cluster-wide.
        assert role["metadata"]["namespace"] == namespace
        binding = named(docs, "RoleBinding", "sy-sortyard-kernel")
        assert binding["metadata"]["namespace"] == namespace
        assert binding["roleRef"] == {
            "apiGroup": "rbac.authorization.k8s.io",
            "kind": "Role",
            "name": "sy-sortyard-kernel",
        }
        assert binding["subjects"] == [
            {"kind": "ServiceAccount", "name": "sy-sortyard-kernel", "namespace": NAMESPACE}
        ]
        kinds = [d["kind"] for d in docs]
        # The kernel's Role, and the API's for the credential Secrets (tested on its own); and
        # their Roles in the credentials namespace (R3, tested on their own).
        roles = sorted(
            d["metadata"]["name"]
            for d in by_kind(docs, "Role")
            if d["metadata"]["namespace"] != "sortyard-credentials"
        )
        assert roles == ["sy-sortyard-api", "sy-sortyard-kernel"]
        assert kinds.count("RoleBinding") == 4
        assert not {"ClusterRole", "ClusterRoleBinding"} & set(kinds)
        deploy = named(docs, "Deployment", "sy-sortyard-kernel")
        env = env_of(container_of(deploy, "kernel"))
        assert env["SORTYARD_JOBS_NAMESPACE"]["value"] == namespace
        # No other pod of the release holds that service account, or any cluster token.
        for other in by_kind(docs, "Deployment") + by_kind(docs, "StatefulSet"):
            if other is not deploy:
                pod = other["spec"]["template"]["spec"]
                assert pod.get("serviceAccountName") != "sy-sortyard-kernel"


def test_the_readme_tells_a_remote_worker_cluster_the_role_the_chart_grants_its_own(
    tmp_path: pathlib.Path,
) -> None:
    """must_catch: a remote worker cluster's operator, who keeps the Role there by hand, told a
    list that lacks a verb the port calls (`get` on configmaps: a failover's read of the brief)."""
    text = (ROOT / "README.md").read_text()
    block = text.split("<!-- remote-worker-role -->\n```yaml\n", 1)[1].split("```", 1)[0]
    documented = granted(yaml.safe_load(block))
    role = named(render(*kernel_values(tmp_path)), "Role", "sy-sortyard-kernel")
    assert documented == granted(role) == exercised_port()
    assert ("", "configmaps", "get") in documented


def test_worker_jobs_on_another_cluster_are_reached_through_a_secret_reference(
    tmp_path: pathlib.Path,
) -> None:
    """must_allow: worker Jobs on another cluster reached through a Secret reference."""
    over = {
        "workers": {"sameCluster": False, "clusterSecret": "lane-cluster", "namespace": "lanes"}
    }
    docs = render(*kernel_values(tmp_path, **over))
    # Nothing is granted in the release's own cluster, and the pod holds no token of it.
    assert not by_kind(docs, "Role") and not by_kind(docs, "RoleBinding")
    deploy = named(docs, "Deployment", "sy-sortyard-kernel")
    assert deploy["spec"]["template"]["spec"]["automountServiceAccountToken"] is False
    env = env_of(container_of(deploy, "kernel"))
    assert env["SORTYARD_KUBE_URL"]["valueFrom"]["secretKeyRef"] == {
        "name": "lane-cluster",
        "key": "server",
    }
    # The service, started on what the Deployment gives it, reaches that cluster: its jobs
    # port, built from its settings, talks to the API server the Secret names with the
    # Secret's token.
    with FakeCluster(namespace="lanes") as cluster:
        secrets = {
            **APP_SECRET,
            "sy-sortyard-postgres": {"password": "pw"},
            "lane-cluster": {
                "server": cluster.url,
                "token": cluster.token + "\n",
                "ca.crt": "unused for http",
            },
        }
        started = as_started(docs, deploy, "kernel", tmp_path, secrets)
        assert "KUBERNETES_SERVICE_HOST" not in started
        settings = kernel.Settings.from_env(started)
        assert settings.kube_url == cluster.url and settings.jobs_namespace == "lanes"
        assert pathlib.Path(str(settings.kube_ca_file)).read_text() == "unused for http"
        # http here, so the CA is not used; over https it is what the server is verified with.
        jobs = kernel.Settings.from_env(
            {k: v for k, v in started.items() if k != "SORTYARD_KUBE_CA_FILE"}
        ).jobs()
        job = manifest("sy-far-1", LANE, settings.worker, 600, {ITEM_LABEL: "far"})
        assert jobs.launch(job, brief="{}", token=lambda: TOKEN, stamp="1") is True
        assert cluster.names("job") == ["sy-far-1"] and cluster.violations == []
    # A server whose certificate the image's trust store verifies needs no CA in the Secret.
    public = merged(over, {"workers": {"clusterCA": False}})
    deploy = named(render(*kernel_values(tmp_path, **public)), "Deployment", "sy-sortyard-kernel")
    assert "SORTYARD_KUBE_CA_FILE" not in env_of(container_of(deploy, "kernel"))
    (volume,) = [v for v in deploy["spec"]["template"]["spec"]["volumes"] if v["name"] == "cluster"]
    assert [item["key"] for item in volume["secret"]["items"]] == ["token"]


def test_the_kernel_pod_waits_for_the_engine_and_gives_up_at_its_limit(
    tmp_path: pathlib.Path,
) -> None:
    """The init container's command, run for real: it returns once the engine answers for its
    namespace, and without an engine fails at its limit instead of waiting on."""
    docs = render(*kernel_values(tmp_path, engineWaitSeconds=1))
    deploy = named(docs, "Deployment", "sy-sortyard-kernel")
    assert [c["name"] for c in deploy["spec"]["template"]["spec"]["initContainers"]] == [
        "wait-engine"
    ]
    wait = container_of(deploy, "wait-engine")
    started = as_started(docs, deploy, "wait-engine", tmp_path, {})
    assert started["SORTYARD_ENGINE_TARGET"] == "sy-sortyard-engine:7233"
    assert started["SORTYARD_ENGINE_WAIT_SECONDS"] == "1"
    # The script the pod runs is the chart's file, as mounted.
    mount = next(m for m in wait["volumeMounts"] if m["name"] == "kernel")
    assert wait["command"] == ["python", f"{mount['mountPath']}/wait_engine.py"]
    script = tmp_path / "wait-engine" / "kernel" / "wait_engine.py"
    assert script.read_text() == (CHART / "kernel" / "wait_engine.py").read_text()

    def run(target: str) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, **started, "SORTYARD_ENGINE_TARGET": target}
        return subprocess.run(
            [sys.executable, str(script)], env=env, capture_output=True, text=True, timeout=120
        )

    async def against_an_engine() -> subprocess.CompletedProcess[str]:
        async with local_engine() as local:
            return await asyncio.to_thread(run, local.target)

    answered = asyncio.run(against_an_engine())
    assert answered.returncode == 0, answered.stderr
    began = time.monotonic()
    nothing = run("127.0.0.1:9")  # the discard port: nothing answers there
    assert nothing.returncode != 0 and "127.0.0.1:9" in nothing.stderr
    assert time.monotonic() - began < 60


def test_the_apis_role_covers_exactly_the_four_credential_secrets_in_the_worker_namespace(
    tmp_path: pathlib.Path,
) -> None:
    """The API's Role: get only on the four credential Secrets (they are read-only now; R3 — a
    value is never modified in place, so no update or patch), nothing else; the Secrets are kept
    ordinary objects with no data; no admission policy is rendered."""
    for namespace in ("", "lanes"):
        where = namespace or NAMESPACE
        over = {"workers": {"namespace": namespace}} if namespace else {}
        docs = render(*kernel_values(tmp_path, **over))
        on = keyed(docs)
        role = on[("Role", "sy-sortyard-api")]
        assert role["metadata"]["namespace"] == where
        (rule,) = role["rules"]
        assert rule == {
            "apiGroups": [""],
            "resources": ["secrets"],
            "resourceNames": list(secret_names()),
            "verbs": ["get"],
        }
        binding = on[("RoleBinding", "sy-sortyard-api")]
        assert binding["metadata"]["namespace"] == where
        assert "annotations" not in binding["metadata"]  # an ordinary object, not a hook
        assert binding["roleRef"]["name"] == "sy-sortyard-api"
        assert binding["subjects"] == [
            {"kind": "ServiceAccount", "name": "sy-sortyard-api", "namespace": NAMESPACE}
        ]
        for name in secret_names():
            secret = on[("Secret", name)]
            assert secret["type"] == "Opaque" and secret["metadata"]["namespace"] == where
            assert "data" not in secret and "stringData" not in secret
            assert secret["metadata"]["labels"]["sortyard.io/credential"] == "true"
            # Kept on uninstall; an ordinary release object, not a hook Helm would recreate.
            assert secret["metadata"]["annotations"] == {"helm.sh/resource-policy": "keep"}
        kinds = {d["kind"] for d in docs}
        assert not {"ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding"} & kinds
        assert not {"ClusterRole", "ClusterRoleBinding"} & kinds
        api = on[("Deployment", "sy-sortyard-api")]
        assert api["spec"]["template"]["spec"]["serviceAccountName"] == "sy-sortyard-api"
        env = env_of(container_of(api, "api"))
        assert env["SORTYARD_JOBS_NAMESPACE"]["value"] == where
        assert "SORTYARD_CREDENTIAL_STORE" not in env  # unset: the kubernetes default
        kernel_env = env_of(container_of(on[("Deployment", "sy-sortyard-kernel")], "kernel"))
        assert "SORTYARD_CREDENTIAL_STORE" not in kernel_env
        # No other pod holds the API's service account.
        for other in by_kind(docs, "Deployment") + by_kind(docs, "StatefulSet"):
            if other is not api:
                assert other["spec"]["template"]["spec"].get("serviceAccountName") != (
                    "sy-sortyard-api"
                )


def test_another_credential_store_or_remote_workers_render_no_credential_secrets(
    tmp_path: pathlib.Path,
) -> None:
    remote = {"sameCluster": False, "clusterSecret": "lanes"}
    for over in (
        {"credentialStore": "vault"},
        {"workers": remote},
        {"credentialStore": "vault", "workers": remote},
    ):
        docs = render(*kernel_values(tmp_path, **over))
        assert ("Role", "sy-sortyard-api") not in keyed(docs)
        assert ("ServiceAccount", "sy-sortyard-api") not in keyed(docs)
        assert not [d for d in by_kind(docs, "Secret") if d["metadata"]["name"] in secret_names()]
        api = named(docs, "Deployment", "sy-sortyard-api")
        assert "serviceAccountName" not in api["spec"]["template"]["spec"]
        env = env_of(container_of(api, "api"))
        assert "SORTYARD_JOBS_NAMESPACE" not in env
        store = over.get("credentialStore")
        assert env.get("SORTYARD_CREDENTIAL_STORE", {}).get("value") == store
        # The kernel opens the same store the API does.
        kernel_env = env_of(container_of(named(docs, "Deployment", "sy-sortyard-kernel"), "kernel"))
        assert kernel_env.get("SORTYARD_CREDENTIAL_STORE", {}).get("value") == store


def test_the_credential_store_setting_reaches_the_api_with_the_kernel_off() -> None:
    docs = render(*RELEASE, "--set", "kernel.credentialStore=vault")
    env = env_of(container_of(named(docs, "Deployment", "sy-sortyard-api"), "api"))
    assert env["SORTYARD_CREDENTIAL_STORE"]["value"] == "vault"
    assert not by_kind(docs, "Role")
    assert not [d for d in by_kind(docs, "Secret") if d["metadata"]["name"] in secret_names()]


def test_the_kubernetes_store_named_explicitly_is_provisioned_with_the_kernel_off() -> None:
    docs = render(*RELEASE, "--set", "kernel.credentialStore=kubernetes")
    on = keyed(docs)
    assert on[("Role", "sy-sortyard-api")]["rules"][0]["resourceNames"] == list(secret_names())
    assert ("RoleBinding", "sy-sortyard-api") in on and ("ServiceAccount", "sy-sortyard-api") in on
    for name in secret_names():
        assert on[("Secret", name)]["metadata"]["namespace"] == NAMESPACE
    api = on[("Deployment", "sy-sortyard-api")]
    assert api["spec"]["template"]["spec"]["serviceAccountName"] == "sy-sortyard-api"
    env = env_of(container_of(api, "api"))
    assert env["SORTYARD_CREDENTIAL_STORE"]["value"] == "kubernetes"
    assert env["SORTYARD_JOBS_NAMESPACE"]["value"] == NAMESPACE
    # Left empty with the kernel off, nothing is provisioned (the default install is unchanged).
    assert not by_kind(render(*RELEASE), "Role")


def test_a_kernel_side_read_finds_the_credential_the_api_wrote(tmp_path: pathlib.Path) -> None:
    """The API and the kernel, each on the environment its Deployment gives it, open the same
    store in the same worker namespace: what one writes, the other reads."""
    for store_name in ("", "kubernetes"):
        over: dict[str, Any] = {"workers": {"namespace": "lanes"}}
        if store_name:
            over["credentialStore"] = store_name
        docs = render(*kernel_values(tmp_path, **over))
        started = {}
        for deploy, container in (("sy-sortyard-api", "api"), ("sy-sortyard-kernel", "kernel")):
            env = env_of(container_of(named(docs, "Deployment", deploy), container))
            started[container] = {k: v["value"] for k, v in env.items() if "value" in v}
        assert secrets.resolve(started["api"]) is secrets.resolve(started["kernel"])
        namespaces = {namespace_of(env) for env in started.values()}
        assert namespaces == {"lanes"}
        with FakeCluster(namespace="lanes") as cluster:
            # The four Secrets as the chart renders them, in the worker namespace.
            for name in secret_names():
                made = copy.deepcopy(named(docs, "Secret", name))
                made["metadata"]["uid"] = name
                cluster.objects[("secret", name)] = made

            def store(env: dict[str, str]) -> KubernetesCredentialStore:
                client = KubeJobs(cluster.url, str(namespace_of(env)), token=lambda: cluster.token)
                return KubernetesCredentialStore(client, environ=env)

            # Each value a Secret of its own in the credentials namespace (R3), which both
            # are given.
            assert {env["SORTYARD_CREDENTIALS_NAMESPACE"] for env in started.values()} == {
                cluster.credentials_namespace
            }
            ref = "sortyard-credential-v-0123456789abcdef01234567"
            store(started["api"]).create(ref, "byos/codex/default", {"auth.json": b'{"k": 1}'})
            assert cluster.secret_data_reads == 0 and cluster.secret_data_answers == 0
            assert store(started["kernel"]).fetch(ref) == {"auth.json": b'{"k": 1}'}
            assert cluster.violations == []


def test_the_credentials_namespace_grants_the_api_and_the_kernel_secrets_there_alone(
    tmp_path: pathlib.Path,
) -> None:
    """R3: each credential value is a Secret of its own in the credentials namespace, which the
    chart makes (kept on uninstall); the API and the kernel each get create, get and delete on
    Secrets there and nothing else, bound to their own service accounts. An estate that makes
    the namespace itself turns createNamespace off; with the kernel off and no kubernetes store,
    none of it renders."""
    docs = render(*kernel_values(tmp_path))
    on = keyed(docs)
    space = on[("Namespace", "sortyard-credentials")]
    assert space["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"
    for who in ("api", "kernel"):
        role = on[("Role", f"sy-sortyard-{who}-credentials")]
        assert role["metadata"]["namespace"] == "sortyard-credentials"
        assert role["rules"] == [
            {"apiGroups": [""], "resources": ["secrets"], "verbs": ["create", "get", "delete"]}
        ]
        binding = on[("RoleBinding", f"sy-sortyard-{who}-credentials")]
        assert binding["metadata"]["namespace"] == "sortyard-credentials"
        assert binding["roleRef"]["name"] == f"sy-sortyard-{who}-credentials"
        assert binding["subjects"] == [
            {"kind": "ServiceAccount", "name": f"sy-sortyard-{who}", "namespace": NAMESPACE}
        ]
    # Nothing else is granted in that namespace, and no other Role names it.
    assert sorted(
        name
        for (kind, name), d in on.items()
        if kind in ("Role", "RoleBinding")
        and d["metadata"].get("namespace") == "sortyard-credentials"
    ) == sorted(f"sy-sortyard-{w}-credentials" for w in ("api", "api", "kernel", "kernel"))
    made = keyed(render(*kernel_values(tmp_path, credentials={"createNamespace": False})))
    assert ("Namespace", "sortyard-credentials") not in made
    assert ("Role", "sy-sortyard-kernel-credentials") in made
    assert not [k for k in keyed(render(*RELEASE)) if k[0] in ("Namespace", "Role")]


def test_worker_providers_render_and_an_install_without_them_renders_the_same_manifests(
    tmp_path: pathlib.Path,
) -> None:
    """kernel.worker.providers renders and an install without it renders the same manifests."""
    base = render(*kernel_values(tmp_path))
    assert "[providers" not in json.dumps(base) and "SORTYARD_WORKER_PROVIDERS" not in json.dumps(
        base
    )
    assert render(*kernel_values(tmp_path, worker={"agents": AGENTS, "providers": {}})) == base
    providers = {
        "claude": {"argv": ["claude", "--model", "{model}"], "secrets": ["CLAUDE_KEY"]},
        "codex": {"argv": ["codex", "-m", "{model}"], "effortFlag": "-e"},
    }
    text = json.dumps(
        render(*kernel_values(tmp_path, worker={"agents": AGENTS, "providers": providers}))
    )
    assert "[providers.codex]" in text and 'effort-flag = \\"-e\\"' in text
    assert '"value": "claude,codex"' in text
    # Templates stand in for the agent commands; an empty argv does not render.
    only = {"agents": {"build": [], "fix": [], "review": []}, "providers": providers}
    assert "[agents]" in json.dumps(render(*kernel_values(tmp_path, worker=only)))
    empty = {"agents": AGENTS, "providers": {"codex": {"argv": []}}}
    assert "providers.codex.argv" in render_fails(*kernel_values(tmp_path, worker=empty))
    # The spec stage's command (SY-DEC-045) renders when given, and only then.
    assert "spec = " not in json.dumps(base)
    # The argv reaches the kernel as given, a DEL in it too (escaped, so the TOML parses).
    spec = {"agents": {**AGENTS, "spec": ["estate-agent", "spec", "x\x7fy"]}}
    (worker_config,) = [
        d
        for d in render(*kernel_values(tmp_path, worker=spec))
        if d["kind"] == "ConfigMap" and "worker.toml" in d.get("data", {})
    ]
    parsed = tomllib.loads(worker_config["data"]["worker.toml"])
    assert parsed["agents"]["spec"] == ["estate-agent", "spec", "x\x7fy"]
    # The design workflow's two commands (SY-DEC-046) likewise: only when given, as given.
    assert "design" not in parsed["agents"] and "design = " not in json.dumps(base)
    design = {
        "agents": {
            **AGENTS,
            "design": ["estate-agent", "design"],
            "design-review": ["estate-agent", "design-review"],
        }
    }
    (worker_config,) = [
        d
        for d in render(*kernel_values(tmp_path, worker=design))
        if d["kind"] == "ConfigMap" and "worker.toml" in d.get("data", {})
    ]
    parsed = tomllib.loads(worker_config["data"]["worker.toml"])
    assert parsed["agents"]["design"] == ["estate-agent", "design"]
    assert parsed["agents"]["design-review"] == ["estate-agent", "design-review"]
    none: dict[str, Any] = {"agents": {"build": [], "fix": [], "review": []}, "providers": {}}
    assert "kernel.worker.agents.build" in render_fails(*kernel_values(tmp_path, worker=none))


def test_a_provider_template_names_the_credential_kinds_it_runs_on(tmp_path: pathlib.Path) -> None:
    """credentials and credentialPaths render into the worker configuration the kernel reads
    (SY-QUOTA-FAILOVER); credentials that are no list fail the render."""
    providers = {
        "claude": {
            "argv": ["estate-agent", "{stage}", "--model", "{model}"],
            "credentials": ["byos/claude", "byok/anthropic"],
        },
        "codex": {
            "argv": ["codex", "-m", "{model}"],
            "credentials": ["byos/codex"],
            "credentialPaths": {"byos/codex": "/home/agent/.codex/auth.json"},
        },
    }
    worker = {"agents": AGENTS, "providers": providers}
    docs = render(*kernel_values(tmp_path, worker=worker, github={"appKeySecretKey": "app.pem"}))
    deploy = named(docs, "Deployment", "sy-sortyard-kernel")
    secrets = {"github-app": {"app.pem": PEM.decode()}, "sy-sortyard-postgres": {"password": "pw"}}
    started = as_started(docs, deploy, "kernel", tmp_path, secrets)
    settings = kernel.Settings.from_env({**started, "KUBERNETES_SERVICE_HOST": "10.96.0.1"})
    claude, codex = settings.worker.providers["claude"], settings.worker.providers["codex"]
    assert list(claude.credentials) == ["byos/claude", "byok/anthropic"] and claude.paths == {}
    assert list(codex.credentials) == ["byos/codex"]
    assert codex.paths == {"byos/codex": "/home/agent/.codex/auth.json"}
    bad = {"agents": AGENTS, "providers": {"codex": {"argv": ["codex"], "credentials": "x"}}}
    assert "providers.codex.credentials" in render_fails(*kernel_values(tmp_path, worker=bad))


def test_the_credential_workspace_reaches_the_api_when_set() -> None:
    def api_env(*sets: str) -> dict[str, Any]:
        docs = render(*RELEASE, *sets)
        return env_of(container_of(named(docs, "Deployment", "sy-sortyard-api"), "api"))

    assert "SORTYARD_CREDENTIAL_WORKSPACE" not in api_env()
    env = api_env("--set", "kernel.credentialWorkspace=ws-estate")
    assert env["SORTYARD_CREDENTIAL_WORKSPACE"]["value"] == "ws-estate"


def test_the_credential_workspace_reaches_the_kernel_when_set(tmp_path: pathlib.Path) -> None:
    """The kernel's pool never runs a Job on a credential registered as another workspace's
    (credential_precedence.foreign_slots), so it gets the same workspace as the API."""

    def kernel_env(*sets: str) -> dict[str, Any]:
        docs = render(*kernel_values(tmp_path), *sets)
        return env_of(container_of(named(docs, "Deployment", "sy-sortyard-kernel"), "kernel"))

    assert "SORTYARD_CREDENTIAL_WORKSPACE" not in kernel_env()
    env = kernel_env("--set", "kernel.credentialWorkspace=ws-estate")
    assert env["SORTYARD_CREDENTIAL_WORKSPACE"]["value"] == "ws-estate"


def test_browser_sign_in_reaches_the_api_only_with_a_public_url() -> None:
    """kernel.auth: the API's SORTYARD_AUTH_* settings, the client id and secret from the
    operator's Secret (optional keys: while it is missing the API runs with sign-in off), and
    nothing at all without a public URL."""

    def api_env(*sets: str) -> dict[str, Any]:
        docs = render(*RELEASE, *sets)
        return env_of(container_of(named(docs, "Deployment", "sy-sortyard-api"), "api"))

    assert not [k for k in api_env() if k.startswith("SORTYARD_AUTH_")]
    env = api_env(
        "--set", "kernel.auth.publicUrl=https://sortyard-api.example.ts.net",
        "--set", "kernel.auth.workspace=ws-estate",
        "--set", "kernel.auth.oidc.issuer=https://accounts.google.com",
        "--set", "kernel.auth.oidc.existingSecret=sortyard-auth-oidc",
        "--set-string", 'kernel.auth.oidc.evidence=\\{"rule": "amr_mfa"\\}',
    )  # fmt: skip
    assert env["SORTYARD_AUTH_PUBLIC_URL"]["value"] == "https://sortyard-api.example.ts.net"
    assert env["SORTYARD_AUTH_WORKSPACE"]["value"] == "ws-estate"
    assert env["SORTYARD_AUTH_OIDC_ISSUER"]["value"] == "https://accounts.google.com"
    for name, key in (
        ("SORTYARD_AUTH_OIDC_CLIENT_ID", "client-id"),
        ("SORTYARD_AUTH_OIDC_CLIENT_SECRET", "client-secret"),
    ):
        ref = env[name]["valueFrom"]["secretKeyRef"]
        assert ref == {"name": "sortyard-auth-oidc", "key": key, "optional": True}
    assert env["SORTYARD_AUTH_OIDC_CLIENT_SECRET_REQUIRED"]["value"] == "true"
    assert "SORTYARD_AUTH_OIDC_EVIDENCE" in env
    assert "value" not in env["SORTYARD_AUTH_OIDC_CLIENT_SECRET"]


SIGN_IN_IMAGE = "registry.test/worker@sha256:" + "c" * 64


def test_claude_sign_in_gives_the_job_its_own_narrow_account_and_the_api_no_job_rights(
    tmp_path: pathlib.Path,
) -> None:
    """With kernel.signIn.image: the channel Secret, the sign-in Job's service account whose
    Role reaches only the channel (get, patch) and the staging Secret (patch), the API's
    Role on the channel too (a rule of its own: get, patch) and get-only on the credential
    Secrets (and still no Job rights), and the kernel told the image and the account. Without
    it: none of that."""
    for namespace in ("", "lanes"):
        where = namespace or NAMESPACE
        over: dict[str, Any] = {"signIn": {"image": SIGN_IN_IMAGE}}
        if namespace:
            over["workers"] = {"namespace": namespace}
        on = keyed(render(*kernel_values(tmp_path, **over)))
        channel = on[("Secret", "sortyard-sign-in-claude")]
        assert channel["metadata"]["namespace"] == where and "data" not in channel
        account = on[("ServiceAccount", "sy-sortyard-sign-in")]
        assert account["metadata"]["namespace"] == where
        role = on[("Role", "sy-sortyard-sign-in")]
        assert role["metadata"]["namespace"] == where
        assert role["rules"] == [
            {
                "apiGroups": [""],
                "resources": ["secrets"],
                "resourceNames": ["sortyard-sign-in-claude"],
                "verbs": ["get", "patch"],
            },
            {
                "apiGroups": [""],
                "resources": ["secrets"],
                "resourceNames": ["sortyard-sign-in-claude-staged"],
                "verbs": ["patch"],
            },
        ]
        # The Job stages its token apart from every credential Secret (R3): no credential
        # Secret is any rule's.
        assert not [
            name
            for rule in role["rules"]
            for name in rule["resourceNames"]
            if name.startswith("sortyard-credential-")
        ]
        staging = on[("Secret", "sortyard-sign-in-claude-staged")]
        assert staging["metadata"]["namespace"] == where and "data" not in staging
        binding = on[("RoleBinding", "sy-sortyard-sign-in")]
        assert binding["subjects"] == [
            {"kind": "ServiceAccount", "name": "sy-sortyard-sign-in", "namespace": where}
        ]
        # The API's credential rule stays get-only on the four Secrets (never update or patch);
        # the sign-in channel is a rule of its own with the one extra verb it needs, so no
        # credential Secret ever shares the channel's patch right.
        cred_rule, channel_rule = on[("Role", "sy-sortyard-api")]["rules"]
        assert cred_rule == {
            "apiGroups": [""],
            "resources": ["secrets"],
            "resourceNames": list(secret_names()),
            "verbs": ["get"],
        }
        assert channel_rule == {
            "apiGroups": [""],
            "resources": ["secrets"],
            "resourceNames": ["sortyard-sign-in-claude"],
            "verbs": ["get", "patch"],
        }
        api_env = env_of(container_of(on[("Deployment", "sy-sortyard-api")], "api"))
        assert api_env["SORTYARD_CLAUDE_SIGN_IN"]["value"] == "true"
        kernel_env = env_of(container_of(on[("Deployment", "sy-sortyard-kernel")], "kernel"))
        assert kernel_env["SORTYARD_SIGN_IN_IMAGE"]["value"] == SIGN_IN_IMAGE
        assert kernel_env["SORTYARD_SIGN_IN_SERVICE_ACCOUNT"]["value"] == "sy-sortyard-sign-in"
    off = keyed(render(*kernel_values(tmp_path)))
    assert ("Secret", "sortyard-sign-in-claude") not in off
    assert ("ServiceAccount", "sy-sortyard-sign-in") not in off
    assert "SORTYARD_CLAUDE_SIGN_IN" not in env_of(
        container_of(off[("Deployment", "sy-sortyard-api")], "api")
    )
    assert "SORTYARD_SIGN_IN_IMAGE" not in env_of(
        container_of(off[("Deployment", "sy-sortyard-kernel")], "kernel")
    )


def test_the_adopted_rules_level_is_a_value_set_on_the_api() -> None:
    """SY-DEC-040, amended: the highest rules level the registry adopts is a deployment setting,
    so a later level is adopted by a pin change. Empty, the API gets no variable and adopts every
    level its image reads."""
    on = keyed(render("--set", "definitions.adoptLevel=8"))
    api_env = env_of(container_of(on[("Deployment", "sy-sortyard-api")], "api"))
    assert api_env["SORTYARD_ADOPT_LEVEL"]["value"] == "8"
    zero = keyed(render("--set", "definitions.adoptLevel=0"))
    assert (
        env_of(container_of(zero[("Deployment", "sy-sortyard-api")], "api"))[
            "SORTYARD_ADOPT_LEVEL"
        ]["value"]
        == "0"
    )  # an explicit ceiling, kept: it adopts nothing
    keyed(render("--set", "definitions=null"))  # an absent map renders
    off = keyed(render())
    assert "SORTYARD_ADOPT_LEVEL" not in env_of(
        container_of(off[("Deployment", "sy-sortyard-api")], "api")
    )


def test_amending_in_place_can_be_turned_off_on_the_api() -> None:
    on = keyed(render("--set", "items.amendInPlace=false"))
    api_env = env_of(container_of(on[("Deployment", "sy-sortyard-api")], "api"))
    assert api_env["SORTYARD_AMEND_IN_PLACE"]["value"] == "false"
    off = keyed(render())
    env = env_of(container_of(off[("Deployment", "sy-sortyard-api")], "api"))
    assert "SORTYARD_AMEND_IN_PLACE" not in env
    keyed(render("--set", "items=null"))


def test_the_otlp_endpoint_is_a_value_set_on_the_kernel(tmp_path: pathlib.Path) -> None:
    """Owner intent I123, the traces addendum: each item's trace goes to the OTLP/HTTP collector
    `observability.otlpEndpoint` names, from the kernel; empty (the default), tracing is off and
    the kernel is given no endpoint. The API sends no span."""
    docs = render(*kernel_values(tmp_path))
    kernel = containers(component(docs, "Deployment", "kernel"))["kernel"]
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in env_of(kernel)
    url = "https://signoz.ts.noncelogic.com"
    docs = render(*kernel_values(tmp_path), "--set", f"observability.otlpEndpoint={url}")
    kernel = containers(component(docs, "Deployment", "kernel"))["kernel"]
    api = containers(component(docs, "Deployment", "api"))["api"]
    assert env_of(kernel)["OTEL_EXPORTER_OTLP_ENDPOINT"] == {
        "name": "OTEL_EXPORTER_OTLP_ENDPOINT",
        "value": url,
    }
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in env_of(api)


LESSONS = {
    "url": "https://fidemra.example",
    "team": "noncelogic",
    "projects": {"walwarden": "walwarden"},
    "secret": {"name": "fidemra-memory", "key": "token"},
    "budgets": {"build": 4000, "fix": 2000},
}


def worker_toml(docs: list[dict[str, Any]]) -> str:
    (config,) = [d for d in docs if d["kind"] == "ConfigMap" and "worker.toml" in d.get("data", {})]
    return str(config["data"]["worker.toml"])


def test_case_7_kernel_worker_lessons_renders_the_lessons_table_and_unset_none(
    tmp_path: pathlib.Path,
) -> None:
    """sy-brief-fidemra-lessons CASE 7: kernel.worker.lessons renders the `[lessons]` table the
    kernel parses, and the token reaches the kernel alone; unset, nothing of it renders."""
    worker = {"agents": AGENTS, "lessons": LESSONS}
    docs = render(*kernel_values(tmp_path, worker=worker))
    text = worker_toml(docs)
    parsed = tomllib.loads(text)
    assert parsed["lessons"] == {
        "url": "https://fidemra.example",
        "team": "noncelogic",
        "secret": {"secret": "fidemra-memory", "key": "token"},
        "projects": {"walwarden": "walwarden"},
        "budgets": {"build": 4000, "fix": 2000},
    }
    config = kernel.worker_config(text)
    assert config.lessons is not None and config.lessons.budgets == {"build": 4000, "fix": 2000}
    assert config.lessons.secret == ("fidemra-memory", "token")
    pod = component(docs, "Deployment", "kernel")
    ref = env_of(containers(pod)["kernel"])["SORTYARD_FIDEMRA_TOKEN"]["valueFrom"]
    assert ref == {"secretKeyRef": {"name": "fidemra-memory", "key": "token"}}
    for doc in docs:  # read by the kernel's container alone; the config names it
        if doc is not pod and "worker.toml" not in doc.get("data", {}):
            assert "fidemra-memory" not in json.dumps(doc), doc["metadata"]["name"]
    unset = render(*kernel_values(tmp_path))
    assert "[lessons" not in worker_toml(unset)
    assert "lessons" not in tomllib.loads(worker_toml(unset))
    assert "SORTYARD_FIDEMRA_TOKEN" not in json.dumps(unset)
    assert kernel.worker_config(worker_toml(unset)).lessons is None
    for missing in ("url", "team", "secret"):
        given = {k: v for k, v in LESSONS.items() if k != missing}
        failed = render_fails(*kernel_values(tmp_path, worker={"agents": AGENTS, "lessons": given}))
        assert f"kernel.worker.lessons.{missing}" in failed


@pytest.mark.parametrize("budget", ["0", "-5", "1.5", "true", '"600"', "1e3"])
def test_case_7_the_parser_refuses_a_budget_that_is_not_a_positive_whole_number(
    budget: str,
) -> None:
    text = (
        'git-url = "https://github.com/{repository}.git"\n'
        '[agents]\nbuild = ["a"]\nfix = ["a"]\nreview = ["a"]\n'
        '[lessons]\nurl = "https://fidemra.example"\nteam = "t"\n'
        'secret = { secret = "fidemra-memory", key = "token" }\n'
        f"[lessons.budgets]\nbuild = {budget}\n"
    )
    with pytest.raises(kernel.SettingsError, match="positive whole number"):
        kernel.worker_config(text)
    good = kernel.worker_config(text.replace(f"build = {budget}", "build = 600"))
    assert good.lessons is not None and good.lessons.budgets == {"build": 600}
    with pytest.raises(kernel.SettingsError, match="budgets names only"):
        kernel.worker_config(text.replace(f"build = {budget}", "spec = 600"))


def test_the_api_takes_its_notify_channels_from_the_values() -> None:
    """sy-notify-addresses-api-v2: the chart sets SORTYARD_NOTIFY_CHANNELS and
    SORTYARD_NOTIFY_DRAINING_CHANNELS on the API from notify.channels and
    notify.draining_channels (none by default)."""
    api = containers(by_kind(render(), "Deployment")[0])["api"]
    env = env_of(api)
    assert "SORTYARD_NOTIFY_CHANNELS" not in env
    assert "SORTYARD_NOTIFY_DRAINING_CHANNELS" not in env
    docs = render(
        "--set",
        "notify.channels={email,slack,webpush}",
        "--set",
        "notify.draining_channels={telegram}",
    )
    env = env_of(containers(by_kind(docs, "Deployment")[0])["api"])
    assert env["SORTYARD_NOTIFY_CHANNELS"]["value"] == "email,slack,webpush"
    assert env["SORTYARD_NOTIFY_DRAINING_CHANNELS"]["value"] == "telegram"


NOTIFY_ON = (
    "--set",
    "notify.enabled=true",
    "--set",
    "notify.channels={fake,fake2}",
    "--set",
    "notify.workspace=ws-notify",
    "--set",
    "notify.tokenSecret.name=sortyard-notifier-token",
    "--set",
    "notify.secrets.fake=sortyard-notify-fake",
    "--set",
    "notify.secrets.fake2=sortyard-notify-fake2",
)


def test_the_notify_service_is_rendered_only_when_enabled(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CASE 9 (sy-notify-dispatcher-rest): no notify Deployment by default; with notify.enabled
    and channels fake,fake2, one Deployment running sortyard-notify with those channels, the
    notifier token and the adapter secrets mounted from the named Secrets, a /healthz probe and
    no operator token; the service builds on what it is given."""
    from sortyard.services import notify
    from tests.fake_notify_channel import FakeChannel, FakeChannel2, install

    assert not [d for d in render() if "notify" in d["metadata"]["name"]]
    docs = render(*NOTIFY_ON)
    (deploy,) = [
        d for d in by_kind(docs, "Deployment") if d["metadata"]["name"].endswith("-notify")
    ]
    assert deploy["metadata"]["name"] == "sy-sortyard-notify"
    made = container_of(deploy, "notify")
    assert made["command"] == ["sortyard-notify"]
    env = env_of(made)
    assert env["SORTYARD_NOTIFY_CHANNELS"]["value"] == "fake,fake2"
    assert env["SORTYARD_API_URL"]["value"] == "http://sy-sortyard-api:8080"
    for probe in ("livenessProbe", "readinessProbe"):
        assert made[probe]["httpGet"]["path"] == "/healthz"
    # No operator token, nor any credential by value or Secret reference in its environment.
    assert not [name for name in env if "OPERATOR" in name]
    assert all("valueFrom" not in each for each in env.values())
    pod = deploy["spec"]["template"]["spec"]
    secret_volumes = {v["name"]: v["secret"]["secretName"] for v in pod["volumes"] if "secret" in v}
    assert set(secret_volumes.values()) == {
        "sortyard-notifier-token",
        "sortyard-notify-fake",
        "sortyard-notify-fake2",
    }
    assert pod["automountServiceAccountToken"] is False
    started = as_started(
        docs,
        deploy,
        "notify",
        tmp_path,
        {
            "sortyard-notifier-token": {"token": "sy_notifier_token"},
            "sortyard-notify-fake": {"signing": "a-signing-key"},
            "sortyard-notify-fake2": {"signing": "another-signing-key"},
        },
    )
    assert pathlib.Path(started["SORTYARD_NOTIFY_TOKEN_FILE"]).read_text() == "sy_notifier_token"
    signing = pathlib.Path(started["SORTYARD_NOTIFY_SECRETS_DIR"]) / "fake" / "signing"
    assert signing.read_text() == "a-signing-key"
    install(monkeypatch, {"fake": FakeChannel, "fake2": FakeChannel2})
    _, channels, _ = notify.build(started)  # the token, the clock and both adapters load
    assert sorted(channels.enabled) == ["fake", "fake2"]


def test_the_notify_secret_names_and_keys_render_as_strings() -> None:
    """CASE 9: a Secret name, a token key and an adapter Secret that YAML would read as a
    boolean or a number still render as strings (Kubernetes takes only strings there)."""
    docs = render(
        *NOTIFY_ON,
        "--set-string",
        "notify.tokenSecret.name=true",
        "--set-string",
        "notify.tokenSecret.key=123",
        "--set-string",
        "notify.secrets.fake=0755",
    )
    (deploy,) = [
        d for d in by_kind(docs, "Deployment") if d["metadata"]["name"].endswith("-notify")
    ]
    pod = deploy["spec"]["template"]["spec"]
    volumes = {v["name"]: v for v in pod["volumes"]}
    token = volumes["notify-token"]["secret"]
    assert token["secretName"] == "true"
    assert token["items"] == [{"key": "123", "path": "123"}]
    assert volumes["notify-secrets-fake"]["secret"]["secretName"] == "0755"
    for volume in pod["volumes"]:
        assert isinstance(volume["name"], str)
        if "secret" in volume:
            assert isinstance(volume["secret"]["secretName"], str)
    for mount in container_of(deploy, "notify")["volumeMounts"]:
        assert isinstance(mount["name"], str) and isinstance(mount["mountPath"], str)
    env = env_of(container_of(deploy, "notify"))
    assert env["SORTYARD_NOTIFY_TOKEN_FILE"]["value"] == "/var/run/sortyard/notify-token/123"
