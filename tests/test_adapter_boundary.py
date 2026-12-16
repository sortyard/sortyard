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


def _distribution(requirement: str) -> str:
    return re.split(r"[\s\[<>=!~;@]", requirement.strip(), maxsplit=1)[0].lower().replace("_", "-")


def _matches(distribution: str, patterns: tuple[str, ...]) -> bool:
    return any(
        distribution.startswith(p[:-1]) if p.endswith("*") else distribution == p for p in patterns
    )


def sdks_imported(source: str) -> set[str]:
    """The denied SDKs a source imports, by any form `imported_modules` or `dotted_imports`
    sees (`import`, `from ... import`, a literal `importlib.import_module`)."""
    names = dotted_imports(source) | imported_modules(source)
    return {sdk for sdk in DENIED for name in names if name == sdk or name.startswith(sdk + ".")}


def violations(sources: Mapping[str, str], project: Mapping[str, Any]) -> dict[str, set[str]]:
    """Each module (path relative to `src/sortyard`) or `pyproject.toml` with the SDKs it
    wrongly brings in: a runtime dependency on a denied SDK, or a denied import outside an
    `adapters` package or of an SDK no optional extra declares."""
    runtime = {_distribution(r) for r in project.get("dependencies", [])}
    extras = {
        _distribution(r) for reqs in project.get("optional-dependencies", {}).values() for r in reqs
    }
    in_runtime = {
        sdk for sdk, (dists, _) in DENIED.items() if any(_matches(d, dists) for d in runtime)
    }
    optional = {
        sdk for sdk, (dists, _) in DENIED.items() if any(_matches(d, dists) for d in extras)
    }
    found: dict[str, set[str]] = {}
    if in_runtime:
        found["pyproject.toml"] = in_runtime
    for path, source in sources.items():
        sdks = sdks_imported(source)
        package = pathlib.PurePosixPath(path).parts[:-1]
        if "adapters" in package:
            sdks = {sdk for sdk in sdks if sdk in in_runtime or sdk not in optional}
        if sdks:
            found[path] = sdks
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


def test_the_repository_holds_every_vendor_sdk_out_of_core() -> None:
    sources, project = _repository()
    assert "plugins.py" in sources  # the scan reaches core
    assert violations(sources, project) == {}
