"""Acceptance (SY-DEC-042 Build entry 1, CASE 5-6): no vendor SDK in core.

Core reaches a vendor (chat, error tracking, push, browser, cloud, model APIs) only through a
port, with adapters found by entry point (`sortyard.plugins`). So no module under `src/sortyard`
imports a vendor SDK (by `import`, `from ... import` or a literal dynamic import), except inside
an `adapters` package, and there only an SDK that pyproject.toml declares as an optional extra,
never among the runtime dependencies: an install without the extra never pulls the SDK in.
"""

from __future__ import annotations

import pathlib
import re
import tomllib
from collections.abc import Mapping
from typing import Any

from tests.test_auth_boundary import dotted_imports
from tests.test_engine_boundary import imported_modules

ROOT = pathlib.Path(__file__).resolve().parent.parent
CORE = ROOT / "src" / "sortyard"

# Import name -> (distribution names, a trailing `*` a prefix; why it stays out of core).
DENIED: dict[str, tuple[tuple[str, ...], str]] = {
    "slack_sdk": (("slack-sdk",), "Slack is one notification channel among many"),
    "slack_bolt": (("slack-bolt",), "a Slack app framework: one channel's adapter"),
    "sentry_sdk": (("sentry-sdk",), "error tracking is the estate's choice, not core's"),
    "telegram": (("python-telegram-bot",), "Telegram is one notification channel"),
    "aiogram": (("aiogram",), "a Telegram bot framework: one channel's adapter"),
    "pywebpush": (("pywebpush",), "web push is one notification channel"),
    "py_vapid": (("py-vapid",), "web push signing: the web push channel's adapter"),
    "playwright": (("playwright",), "a browser driver: heavy, and only some estates use it"),
    "boto3": (("boto3",), "AWS is one cloud; core assumes none"),
    "botocore": (("botocore",), "AWS is one cloud; core assumes none"),
    "google.cloud": (("google-cloud-*",), "Google Cloud is one cloud; core assumes none"),
    "googleapiclient": (("google-api-python-client",), "Google APIs: one vendor's adapter"),
    "openai": (("openai",), "a model vendor: the agent runs models, core calls none"),
    "anthropic": (("anthropic",), "a model vendor: the agent runs models, core calls none"),
    "twilio": (("twilio",), "SMS is one notification channel"),
    "sendgrid": (("sendgrid",), "e-mail delivery is one notification channel"),
}

# A namespace SDK's versioned submodule (`pubsub_v1`, `bigquery_storage_v1beta2`,
# `bigquery_storage_v1alpha`, `firestore_v1p1beta1`) is published by the distribution of the
# unversioned name: the version suffix is never part of a distribution name. It is stripped by
# this one rule, so no version a namespace may add is left to a guessed `...-v1alpha`.
_VERSION_SUFFIX = re.compile(r"_v\d+(?:p\d+)?(?:(?:alpha|beta)\d*)?$")

# A namespace SDK's submodule (version suffix stripped) -> the distribution that publishes it,
# where that is not the guess (the namespace's `*` pattern with the submodule's name, compared
# as packaging normalizes it, so `bigquery_storage` is already `google-cloud-bigquery-storage`):
# names the distribution spells differently (`secretmanager` in `google-cloud-secret-manager`)
# and admin or helper modules shipped inside another distribution (`spanner_admin_database`).
# A submodule missing here falls back to the guess (`storage` -> `google-cloud-storage`).
NAMESPACE_DISTRIBUTIONS: dict[str, dict[str, str]] = {
    "google.cloud": {
        "firestore_admin": "google-cloud-firestore",
        "firestore_bundle": "google-cloud-firestore",
        "spanner_admin_database": "google-cloud-spanner",
        "spanner_admin_instance": "google-cloud-spanner",
        "bigtable_admin": "google-cloud-bigtable",
        "secretmanager": "google-cloud-secret-manager",
        "resourcemanager": "google-cloud-resource-manager",
        "artifactregistry": "google-cloud-artifact-registry",
        "iam_credentials": "google-cloud-iam",
        "iam_admin": "google-cloud-iam",
    },
}


def _normalized(distribution: str) -> str:
    """A distribution name as Python packaging compares it (PEP 503): runs of `-`, `_` and
    `.` are one `-`, and case is folded, so `slack_sdk`, `slack.sdk` and `Slack--SDK` are all
    `slack-sdk`."""
    return re.sub(r"[-_.]+", "-", distribution).lower()


def _distribution(requirement: str) -> str:
    return _normalized(re.split(r"[\s\[<>=!~;@(]", requirement.strip(), maxsplit=1)[0])


def _matches(distribution: str, patterns: tuple[str, ...]) -> bool:
    return any(
        distribution.startswith(_normalized(p[:-1]).rstrip("-") + "-")
        if p.endswith("*")
        else distribution == _normalized(p)
        for p in patterns
    )


def _needs(sdk: str, name: str) -> tuple[str, ...]:
    """The distributions an import of `name` (the SDK `sdk` or a submodule) needs declared.
    A namespace SDK (a pattern ending in `*`, such as `google.cloud`) is split across
    distributions: its submodule `google.cloud.storage` needs `google-cloud-storage` itself,
    not any `google-cloud-*`. The submodule's version suffix is dropped first
    (`google.cloud.bigquery_storage_v1alpha` is `bigquery_storage`); the distribution is then
    the one `NAMESPACE_DISTRIBUTIONS` names for it, and otherwise the guess from its name
    (`google-cloud-bigquery-storage`)."""
    dists, _ = DENIED[sdk]
    if name != sdk and any(d.endswith("*") for d in dists):
        part = _VERSION_SUFFIX.sub("", name[len(sdk) + 1 :].split(".")[0])
        known = NAMESPACE_DISTRIBUTIONS.get(sdk, {}).get(part)
        if known is not None:
            return (known,)
        return tuple(d[:-1] + part for d in dists if d.endswith("*"))
    return dists


def _imports(source: str) -> dict[str, set[str]]:
    """The denied SDKs a source imports, each with the dotted names it imports of it, by any
    form `imported_modules` or `dotted_imports` sees (`import`, `from ... import`, a literal
    `importlib.import_module`)."""
    names = dotted_imports(source) | imported_modules(source)
    found: dict[str, set[str]] = {}
    for sdk in DENIED:
        for name in names:
            if name == sdk or name.startswith(sdk + "."):
                found.setdefault(sdk, set()).add(name)
    return found


def sdks_imported(source: str) -> set[str]:
    """The denied SDKs a source imports."""
    return set(_imports(source))


def violations(sources: Mapping[str, str], project: Mapping[str, Any]) -> dict[str, set[str]]:
    """Each module (path relative to `src/sortyard`) or `pyproject.toml` with the SDKs it
    wrongly brings in: a runtime dependency on a denied SDK, or a denied import outside an
    `adapters` package or of an SDK (each distribution the import needs) no optional extra
    declares."""
    runtime = {_distribution(r) for r in project.get("dependencies", [])}
    extras = {
        _distribution(r) for reqs in project.get("optional-dependencies", {}).values() for r in reqs
    }
    in_runtime = {
        sdk for sdk, (dists, _) in DENIED.items() if any(_matches(d, dists) for d in runtime)
    }

    def declared(sdk: str, name: str) -> bool:
        return any(_matches(d, _needs(sdk, name)) for d in extras)

    found: dict[str, set[str]] = {}
    if in_runtime:
        found["pyproject.toml"] = in_runtime
    for path, source in sources.items():
        imports = _imports(source)
        package = pathlib.PurePosixPath(path).parts[:-1]
        if "adapters" in package:
            imports = {
                sdk: names
                for sdk, names in imports.items()
                if sdk in in_runtime or not all(declared(sdk, n) for n in names)
            }
        if imports:
            found[path] = set(imports)
    return found


def _repository() -> tuple[dict[str, str], dict[str, Any]]:
    sources = {
        path.relative_to(CORE).as_posix(): path.read_text() for path in sorted(CORE.rglob("*.py"))
    }
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    return sources, project


def test_every_denied_sdk_has_a_reason() -> None:
    assert all(dists and reason for dists, reason in DENIED.values())


def test_a_core_module_importing_an_sdk_fails_naming_both() -> None:
    project = {"dependencies": ["pyyaml>=6"], "optional-dependencies": {"dev": ["pytest"]}}
    for source in (
        "import slack_sdk",
        "from slack_sdk.web import WebClient",
        "import importlib\nimportlib.import_module('slack_sdk')",
    ):
        assert violations({"notify/slack.py": source}, project) == {
            "notify/slack.py": {"slack_sdk"}
        }, source
    assert violations({"x.py": "from google.cloud import storage"}, project) == {
        "x.py": {"google.cloud"}
    }
    assert violations({"x.py": "import json\nfrom google.protobuf import message"}, project) == {}


def test_an_adapters_package_may_import_an_sdk_declared_as_an_extra() -> None:
    sources = {"notify/adapters/slack.py": "from slack_sdk import WebClient"}
    extra = {"dependencies": ["pyyaml>=6"], "optional-dependencies": {"slack": ["slack-sdk>=3"]}}
    assert violations(sources, extra) == {}
    # Not declared at all: fails.
    assert violations(sources, {"dependencies": [], "optional-dependencies": {}}) == {
        "notify/adapters/slack.py": {"slack_sdk"}
    }
    # The same import outside an adapters package fails even with the extra.
    assert violations({"notify/slack.py": "import slack_sdk"}, extra) == {
        "notify/slack.py": {"slack_sdk"}
    }
    # Named in the runtime dependencies: fails, extra or not.
    runtime = {"dependencies": ["slack_sdk>=3"], "optional-dependencies": {"slack": ["slack-sdk"]}}
    assert violations(sources, runtime) == {
        "pyproject.toml": {"slack_sdk"},
        "notify/adapters/slack.py": {"slack_sdk"},
    }


def test_distribution_names_compare_as_packaging_normalizes_them() -> None:
    sources = {"notify/adapters/slack.py": "from slack_sdk import WebClient"}
    for spelling in ("slack.sdk>=3", "slack--sdk", "Slack_SDK", "slack-_.sdk ; python_version>'3'"):
        runtime = {"dependencies": [spelling], "optional-dependencies": {}}
        assert violations(sources, runtime) == {
            "pyproject.toml": {"slack_sdk"},
            "notify/adapters/slack.py": {"slack_sdk"},
        }, spelling
        extra = {"dependencies": [], "optional-dependencies": {"slack": [spelling]}}
        assert violations(sources, extra) == {}, spelling
    near = {"dependencies": [], "optional-dependencies": {"slack": ["slack-sdks"]}}
    assert violations(sources, near) == {"notify/adapters/slack.py": {"slack_sdk"}}


def test_a_namespace_sdk_needs_the_extra_of_the_part_it_imports() -> None:
    bigquery = {"dependencies": [], "optional-dependencies": {"gcp": ["google-cloud-bigquery"]}}
    for source in (
        "from google.cloud import storage",
        "import google.cloud.storage",
        "import importlib\nimportlib.import_module('google.cloud.storage')",
        "from google.cloud import bigquery, storage",
    ):
        assert violations({"store/adapters/gcs.py": source}, bigquery) == {
            "store/adapters/gcs.py": {"google.cloud"}
        }, source
    both = {"dependencies": [], "optional-dependencies": {"gcp": ["google.cloud_Storage>=2"]}}
    assert violations({"store/adapters/gcs.py": "from google.cloud import storage"}, both) == {}
    assert violations({"store/adapters/bq.py": "from google.cloud import bigquery"}, bigquery) == {}
    runtime = {"dependencies": ["google_cloud.bigquery"], "optional-dependencies": {}}
    assert violations({}, runtime) == {"pyproject.toml": {"google.cloud"}}


def test_a_namespace_submodule_needs_the_distribution_that_publishes_it() -> None:
    """CASE 1-3: `google.cloud.bigquery_storage_v1` is published by
    `google-cloud-bigquery-storage`, not by the guessed `google-cloud-bigquery-storage-v1`."""
    real = {
        "dependencies": [],
        "optional-dependencies": {"bq": ["google-cloud-bigquery-storage>=2"]},
    }
    guessed = {
        "dependencies": [],
        "optional-dependencies": {"bq": ["google-cloud-bigquery-storage-v1"]},
    }
    for source in (
        "from google.cloud import bigquery_storage_v1",
        "import google.cloud.bigquery_storage_v1",
        "from google.cloud.bigquery_storage_v1 import BigQueryReadClient",
        "import importlib\nimportlib.import_module('google.cloud.bigquery_storage_v1')",
    ):
        sources = {"store/adapters/bq.py": source}
        # CASE 1: the distribution that publishes it, declared as an extra.
        assert violations(sources, real) == {}, source
        # CASE 2: a name no distribution publishes for it.
        assert violations(sources, guessed) == {"store/adapters/bq.py": {"google.cloud"}}, source
    # Every versioned BigQuery Storage module is that same distribution, and the guessed
    # suffix-specific name is refused for each of them.
    for version in ("v1alpha", "v1beta", "v1beta2", "v1"):
        module = f"bigquery_storage_{version}"
        sources = {"store/adapters/bq.py": f"from google.cloud import {module}"}
        assert violations(sources, real) == {}, module
        suffixed = {
            "dependencies": [],
            "optional-dependencies": {"bq": [f"google-cloud-bigquery-storage-{version}"]},
        }
        assert violations(sources, suffixed) == {"store/adapters/bq.py": {"google.cloud"}}, module
    # The rule is not one table entry per version: any versioned submodule drops its suffix.
    for module, dist in (
        ("pubsub_v1", "google-cloud-pubsub"),
        ("firestore_v1p1beta1", "google-cloud-firestore"),
        ("spanner_admin_database_v1", "google-cloud-spanner"),
        ("secretmanager_v1beta2", "google-cloud-secret-manager"),
        ("kms_v1", "google-cloud-kms"),
    ):
        sources = {"store/adapters/m.py": f"import google.cloud.{module}"}
        extra = {"dependencies": [], "optional-dependencies": {"gcp": [dist]}}
        assert violations(sources, extra) == {}, module
        wrong = {"dependencies": [], "optional-dependencies": {"gcp": [f"google-cloud-{module}"]}}
        assert violations(sources, wrong) == {"store/adapters/m.py": {"google.cloud"}}, module
    # Another mapped submodule, spelled as packaging normalizes it.
    secrets = {"store/adapters/sm.py": "from google.cloud import secretmanager_v1"}
    sm = {"dependencies": [], "optional-dependencies": {"gcp": ["Google_Cloud.Secret-Manager"]}}
    assert violations(secrets, sm) == {}
    # CASE 3: an unmapped submodule still needs its own distribution.
    gcs = {"store/adapters/gcs.py": "from google.cloud import storage"}
    storage = {"dependencies": [], "optional-dependencies": {"gcp": ["google-cloud-storage"]}}
    assert violations(gcs, storage) == {}
    bigquery = {"dependencies": [], "optional-dependencies": {"gcp": ["google-cloud-bigquery"]}}
    assert violations(gcs, bigquery) == {"store/adapters/gcs.py": {"google.cloud"}}
    assert violations(gcs, real) == {"store/adapters/gcs.py": {"google.cloud"}}


def test_the_repository_holds_every_vendor_sdk_out_of_core() -> None:
    sources, project = _repository()
    assert "plugins.py" in sources  # the scan reaches core
    assert violations(sources, project) == {}
