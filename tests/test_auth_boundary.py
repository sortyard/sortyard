"""Acceptance (SY-DEC-028 (1).1, build entry 1): no core module imports a provider SDK.

Core reaches an identity provider only through the `AuthProvider` port, with adapters found by
entry point (`sortyard.auth_providers`); the built-in adapters talk HTTP on the standard
library. So no Python file under `src/sortyard` may import an identity-provider or JOSE/OAuth
SDK, by `import`, `from ... import`, a literal `import_module`/`__import__` (however the
importer is reached, aliases and `getattr` included), literal source run by `exec`, or a string
naming a provider submodule; and the project's runtime dependencies name none. An estate that
wants one puts it in its own adapter package, outside core.
"""

from __future__ import annotations

import ast
import contextlib
import importlib.util
import pathlib
import re
import tomllib
from collections.abc import Mapping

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


# Functions that import (or locate for import) the module a string names.
IMPORTERS = frozenset({"__import__", "import_module", "find_spec", "resolve_name", "locate"})
# Functions that run source text: a literal source is scanned as code.
EXECUTORS = frozenset({"exec", "eval", "compile"})
SUBMODULE_NAME = re.compile(
    r"^(?:{})(?:\.|$)".format("|".join(re.escape(sub) for sub in PROVIDER_SUBMODULES))
)


def _literal(node: ast.expr | None) -> str | None:
    """A string an expression always evaluates to: a constant, a `+` of such strings, or an
    f-string of constant parts."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _literal(node.left), _literal(node.right)
        return left + right if left is not None and right is not None else None
    if isinstance(node, ast.JoinedStr):
        parts = [_literal(value) for value in node.values]
        return None if None in parts else "".join(p for p in parts if p is not None)
    return None


def _reference(expr: ast.expr, aliases: Mapping[str, str]) -> str | None:
    """The importer or executor an expression refers to: by attribute
    (`importlib.import_module`), by name, by a name bound to one (`im = importlib.import_module`,
    `from importlib import import_module as im`), or by `getattr(module, 'import_module')`."""
    if isinstance(expr, ast.Attribute):
        return expr.attr
    if isinstance(expr, ast.Name):
        return aliases.get(expr.id, expr.id)
    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id == "getattr"
        and len(expr.args) > 1
    ):
        return _literal(expr.args[1])
    return None


def _aliases(tree: ast.AST) -> dict[str, str]:
    """Names bound to an importer or executor, so a call through the name is still seen."""
    wanted = IMPORTERS | EXECUTORS
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in wanted and alias.asname:
                    aliases[alias.asname] = alias.name
    changed = True
    while changed:  # `a = importlib.import_module; b = a` binds both
        changed = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, ast.AnnAssign | ast.NamedExpr) and node.value is not None:
                targets, value = [node.target], node.value
            else:
                continue
            called = _reference(value, aliases)
            if called not in wanted:
                continue
            for target in targets:
                if isinstance(target, ast.Name) and aliases.get(target.id) != called:
                    aliases[target.id] = called
                    changed = True
    return aliases


def _dynamic_import(node: ast.Call, called: str) -> set[str]:
    """The dotted names a literal importer call imports, however its arguments are passed:
    `name=` by keyword, a relative name with its `package`, and the `fromlist` of
    `__import__` (`__import__('azure', fromlist=['identity'])`)."""
    keywords = {k.arg: k.value for k in node.keywords if k.arg}
    name = _literal(node.args[0] if node.args else keywords.get("name"))
    if name is None:
        return set()
    name = name.replace(":", ".")  # `pkgutil.resolve_name('azure.identity:Credential')`
    if called in ("import_module", "find_spec") and name.startswith("."):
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
    `google.auth`), the literal names of a dynamic import however the importer is reached
    (`_dynamic_import`), the imports of literal source run by `exec`/`eval`/`compile`, and any
    string literal naming a provider submodule (`'azure.identity'`), however it is used."""
    tree = ast.parse(source)
    aliases = _aliases(tree)
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.add(node.module)
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Call):
            called = _reference(node.func, aliases)
            if called in IMPORTERS:
                found |= _dynamic_import(node, called)
            elif called in EXECUTORS and node.args and (code := _literal(node.args[0])):
                with contextlib.suppress(SyntaxError):
                    found |= dotted_imports(code)
        elif isinstance(node, ast.Constant | ast.BinOp | ast.JoinedStr):
            text = _literal(node)
            if text is not None and SUBMODULE_NAME.match(text.strip()):
                found.add(text.strip())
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
        "from importlib import import_module as im\nim('azure.identity')",
        "import importlib\nload = importlib.import_module\nload('jwt')",
        "import importlib\nload = importlib.import_module\nagain = load\nagain('msal')",
        "import importlib\ngetattr(importlib, 'import_module')('workos')",
        "import importlib\nload = getattr(importlib, 'import_module')\nload('authlib')",
        "import importlib\nimportlib.import_module('azure.' + 'identity')",
        "import importlib\nimportlib.import_module(f'google.auth')",
        "import importlib.util\nimportlib.util.find_spec('jwt')",
        "import pkgutil\npkgutil.resolve_name('azure.identity:DefaultAzureCredential')",
        "exec('import jwt')",
        "exec('from google import oauth2')",
        "MODULE = 'azure.identity'",
        "NAMES = ('google.auth.transport.requests',)",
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
        "from importlib import import_module as im\nim('json')",
        "exec('import json')",
        "NAME = 'google.authority'",
        "TEXT = 'jwt'",
    ):
        assert not offenders(source), source
