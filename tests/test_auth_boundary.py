"""Acceptance (SY-DEC-028 (1).1, build entry 1): no core module imports a provider SDK.

Core reaches an identity provider only through the `AuthProvider` port, with adapters found by
entry point (`sortyard.auth_providers`); the built-in adapters talk HTTP on the standard
library. So no Python file under `src/sortyard` may import an identity-provider or JOSE/OAuth
SDK, by `import`, `from ... import` or a literal `import_module`/`__import__`, and the
project's runtime dependencies name none. An estate that wants one puts it in its own adapter
package, outside core.
"""

from __future__ import annotations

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


def dotted_imports(source: str) -> set[str]:
    """Full dotted names imported, for the namespace-package submodules."""
    return set(re.findall(r"^\s*(?:from|import)\s+([\w.]+)", source, re.MULTILINE))


def offenders(source: str) -> set[str]:
    found = imported_modules(source) & PROVIDER_SDKS
    for name in dotted_imports(source):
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
    ):
        assert offenders(source), source
    for source in ("import json", "from google.protobuf import message", "import hashlib"):
        assert not offenders(source), source
