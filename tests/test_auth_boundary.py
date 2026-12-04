"""Acceptance (SY-DEC-028 (1).1, build entry 1): no core module imports a provider SDK.

Core reaches an identity provider only through the `AuthProvider` port, with adapters found by
entry point (`sortyard.auth_providers`); the built-in adapters talk HTTP on the standard
library. So no Python file under `src/sortyard` may import an identity-provider or JOSE/OAuth
SDK, by `import`, `from ... import` or a literal `import_module`/`__import__`, and the
project's runtime dependencies name none. An estate that wants one puts it in its own adapter
package, outside core.
"""

from __future__ import annotations

import ast
import importlib.util
import pathlib
import re
import tomllib

from tests.test_engine_boundary import imported_modules

ROOT = pathlib.Path(__file__).resolve().parent.parent
CORE = ROOT / "src" / "sortyard"
# Top-level import names of identity-provider, OAuth/OIDC and JOSE/JWT SDKs.
PROVIDER_SDKS = frozenset(
    {
        "appwrite",
        "auth0",
        "authlib",
        "clerk",
        "clerk_backend_api",
        "cognito",
        "descope",
        "firebase",
        "firebase_admin",
        "fusionauth",
        "google_auth_oauthlib",
        "identity",
        "josepy",
        "jose",
        "jwcrypto",
        "jwt",
        "keycloak",
        "msal",
        "oauth2client",
        "oauthlib",
        "oic",
        "oidc",
        "okta",
        "okta_jwt_verifier",
        "onelogin",
        "pyoidc",
        "requests_oauthlib",
        "stytch",
        "supabase",
        "workos",
        "zitadel",
    }
)
# Submodules of a namespace package that are provider SDKs (`google.auth`, `google.oauth2`).
PROVIDER_SUBMODULES = ("google.auth", "google.oauth2", "azure.identity")
# Distribution names of the same, for the dependency list.
PROVIDER_DISTRIBUTIONS = frozenset(
    {
        "appwrite",
        "auth0-python",
        "authlib",
        "firebase-admin",
        "google-auth",
        "google-auth-oauthlib",
        "josepy",
        "jwcrypto",
        "msal",
        "azure-identity",
        "oauthlib",
        "oic",
        "okta",
        "okta-jwt-verifier",
        "pyjwt",
        "python-jose",
        "python-keycloak",
        "requests-oauthlib",
        "stytch",
        "workos",
    }
)


IMPORTERS = frozenset({"__import__", "import_module"})


def _literal(node: ast.expr | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _dynamic_import(node: ast.Call) -> set[str]:
    """The dotted names a literal `import_module`/`__import__` call imports, however it is
    reached (`importlib.import_module`, `builtins.__import__`, a bare name) and however its
    arguments are passed: `name=` by keyword, a relative name with its `package`, and the
    `fromlist` of `__import__` (`__import__('azure', fromlist=['identity'])`)."""
    func = node.func
    called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
    if called not in IMPORTERS:
        return set()
    keywords = {k.arg: k.value for k in node.keywords if k.arg}
    name = _literal(node.args[0] if node.args else keywords.get("name"))
    if name is None:
        return set()
    if called == "import_module" and name.startswith("."):
        package = _literal(node.args[1] if len(node.args) > 1 else keywords.get("package"))
        if package is None:
            return set()
        try:
            name = importlib.util.resolve_name(name, package)  # name arithmetic, no import
        except ImportError:
            return set()
    found = {name}
    if called == "__import__":
        fromlist = node.args[3] if len(node.args) > 3 else keywords.get("fromlist")
        if isinstance(fromlist, ast.List | ast.Tuple | ast.Set):
            found.update(f"{name}.{item}" for e in fromlist.elts if (item := _literal(e)))
    return found


def dotted_imports(source: str) -> set[str]:
    """Every full dotted name a source imports: each name of an `import a, b.c`, the module and
    `module.name` of each `from module import name` (so `from google import auth` names
    `google.auth`), and the literal names of a dynamic import (`_dynamic_import`)."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.add(node.module)
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Call):
            found |= _dynamic_import(node)
    return found


def offenders(source: str) -> set[str]:
    names = dotted_imports(source)
    found = (imported_modules(source) | {name.split(".")[0] for name in names}) & PROVIDER_SDKS
    for name in names:
        found.update(
            sub for sub in PROVIDER_SUBMODULES if name == sub or name.startswith(sub + ".")
        )
    return found


def test_no_core_module_imports_a_provider_sdk() -> None:
    files = sorted(CORE.rglob("*.py"))
    assert any(path.parent.name == "auth" for path in files)  # the scan reaches the adapters
    bad = {
        str(path.relative_to(ROOT)): sdks for path in files if (sdks := offenders(path.read_text()))
    }
    assert bad == {}, f"core imports a provider SDK: {bad}"


def test_no_runtime_dependency_is_a_provider_sdk() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    names = {
        re.split(r"[\s\[<>=!~;]", requirement, maxsplit=1)[0].lower().replace("_", "-")
        for requirement in project["dependencies"]
    }
    assert names & PROVIDER_DISTRIBUTIONS == set()


def test_the_scan_catches_every_import_form() -> None:
    for source in (
        "import jwt",
        "import authlib.integrations.requests_client as c",
        "from jose import jwt",
        "from workos import WorkOSClient",
        "import importlib\nimportlib.import_module('firebase_admin.auth')",
        "__import__('msal')",
        "from google.oauth2 import id_token",
        "import google.auth.transport.requests",
        "from google import auth",
        "from google import protobuf, oauth2",
        "import os, google.oauth2",
        "import os\nimport json, google.auth as ga",
        "from azure import identity",
        "import importlib\nimportlib.import_module('azure.identity')",
        "from importlib import import_module\nimport_module('google.auth.transport')",
        "__import__('google.oauth2.id_token')",
        "import importlib\nimportlib.import_module(name='azure.identity')",
        "import importlib\nimportlib.import_module('.identity', 'azure')",
        "import importlib\nimportlib.import_module('.identity', package='azure')",
        "import importlib\nimportlib.__import__('azure.identity')",
        "import builtins\nbuiltins.__import__('google.auth')",
        "__import__('azure', fromlist=['identity'])",
        "__import__('google', globals(), locals(), ['oauth2'])",
        "__import__(name='jwt')",
    ):
        assert offenders(source), source
    for source in (
        "import json",
        "from google.protobuf import message",
        "import hashlib",
        "from google import protobuf",
        "import os, azure.storage",
        "import importlib\nimportlib.import_module('azure.storage.blob')",
        "__import__('azure', fromlist=['storage'])",
        "import importlib\nimportlib.import_module('.protobuf', 'google')",
    ):
        assert not offenders(source), source
