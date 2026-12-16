"""Acceptance (SY-DEC-042 (1), Build entry 1): the notify package's boundary.

No module under src/sortyard/notify outside `sortyard.notify.adapters` imports a vendor SDK
(by `import`, `from ... import`, a literal dynamic import or literal `exec`'d source, as
tests/test_auth_boundary.py reads them); nothing in `sortyard.notify` imports the engine,
kernel, lane or API packages (it is a client of the public API, outside the counted packages,
SY-DEC-010); and the project's runtime dependencies name none of the SDKs.
"""

from __future__ import annotations

import pathlib
import re
import tomllib

from tests.test_auth_boundary import dotted_imports

ROOT = pathlib.Path(__file__).resolve().parent.parent
NOTIFY = ROOT / "src" / "sortyard" / "notify"
ADAPTERS = NOTIFY / "adapters"
# Top-level import names of messaging, push and email vendor SDKs.
VENDOR_SDKS = frozenset(
    {
        "aiogram",
        "apns2",
        "boto3",
        "botocore",
        "discord",
        "firebase_admin",
        "mailgun",
        "matrix_client",
        "nio",
        "postmarker",
        "py_vapid",
        "pyfcm",
        "pymsteams",
        "pywebpush",
        "sendgrid",
        "slack",
        "slack_bolt",
        "slack_sdk",
        "telebot",
        "telegram",
        "twilio",
        "vonage",
    }
)
VENDOR_DISTRIBUTIONS = frozenset(
    {
        "aiogram",
        "apns2",
        "boto3",
        "botocore",
        "discord-py",
        "firebase-admin",
        "matrix-nio",
        "postmarker",
        "py-vapid",
        "pyfcm",
        "pymsteams",
        "pytelegrambotapi",
        "python-telegram-bot",
        "pywebpush",
        "sendgrid",
        "slack-bolt",
        "slack-sdk",
        "slackclient",
        "twilio",
        "vonage",
    }
)
CORE_PACKAGES = ("sortyard.engine", "sortyard.kernel", "sortyard.lane", "sortyard.api")


def core_files() -> list[pathlib.Path]:
    return [path for path in sorted(NOTIFY.rglob("*.py")) if ADAPTERS not in path.parents]


def test_the_notify_package_exists_with_its_port_and_loader() -> None:
    names = {path.name for path in core_files()}
    assert {"__init__.py", "ports.py", "loader.py"} <= names


def test_no_vendor_sdk_outside_the_adapters() -> None:
    found = {
        f"{path.relative_to(ROOT)}: {name}"
        for path in core_files()
        for name in dotted_imports(path.read_text())
        if name.split(".")[0] in VENDOR_SDKS
    }
    assert not found


def test_notify_imports_nothing_of_the_engine_kernel_lane_or_api() -> None:
    found = {
        f"{path.relative_to(ROOT)}: {name}"
        for path in sorted(NOTIFY.rglob("*.py"))
        for name in dotted_imports(path.read_text())
        if any(name == package or name.startswith(f"{package}.") for package in CORE_PACKAGES)
        # `from sortyard import kernel` names `sortyard.kernel` too.
    }
    assert not found


def test_the_checks_see_what_they_look_for() -> None:
    names = dotted_imports(
        "import slack_sdk.web\nfrom telegram import Bot\nfrom sortyard import kernel\n"
        "import importlib\nimportlib.import_module('pywebpush')\n"
    )
    assert {"slack_sdk.web", "telegram", "sortyard.kernel", "pywebpush"} <= names


def test_runtime_dependencies_name_no_vendor_sdk() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    dependencies = list(project.get("dependencies", []))
    for extra, listed in project.get("optional-dependencies", {}).items():
        if extra != "dev":
            dependencies.extend(listed)
    named = {
        re.split(r"[\s\[<>=!~;@]", dependency, maxsplit=1)[0].lower().replace("_", "-")
        for dependency in dependencies
    }
    assert not named & VENDOR_DISTRIBUTIONS
