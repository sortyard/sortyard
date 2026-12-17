"""Console views: what a saved view's spec may hold (owner intent I96; SY-DEC-023).

A view is an A2UI v1.0 surface the console renders at one of its routes, with the API reads
that fill the surface's data model. Its spec is::

    {"route": "/items/{item_id}",            # a console route template
     "a2ui": [...],                          # A2UI v1.0 createSurface / updateComponents messages
     "bindings": [{"path": "/item",          # a JSON pointer into the data model
                   "operation": "getItem",   # an operationId the API routes
                   "params": {"item_id": "{item_id}"},   # literals, "{route param}" or "{now-24h}"
                   "refresh_seconds": 30}]}  # optional: how often the console reads again

`errors` names every way a spec breaks these rules (empty when it holds):

- each a2ui message is valid against A2UI's v1.0 message schema (vendored under
  spec/a2ui/v1_0 with its source commit) with the components resolved to Sortyard's catalog
  (spec/console-catalog.schema.json), so a component outside the catalog is refused; only
  createSurface and updateComponents are taken (the data model comes from the bindings), a
  surface names the catalog, components go to a surface created earlier in the list, every
  surface has a component with id root, and a list the catalog marks
  ``x-sortyard-unique-by`` repeats no value of that key; component ids follow the console's
  own XID tables (the bundle's ``xid``, read from Node);
- each binding names a GET operation of `permissions.OPERATIONS` whose roles include viewer
  (a view is read by whoever opens it, so it may only read what a viewer may), gives every
  path parameter of that operation and no parameter the operation does not take; the
  workspace is the view's own and is never a parameter; refresh_seconds, when present, is an
  integer in range (null is not "absent"); a parameter value ``{now-<hours>h}`` (1 to 8760
  hours) is the instant that many hours before each read, in RFC 3339 UTC, as the console
  fills it at every read (a view's "the last day" holds no date).

The installed API holds no spec/ directory, so the schemas, each operation's query parameters
and the read responses the field check (``view_fields``) reads are in the packaged bundle
``schemas.json`` beside this module.
``python -m sortyard.console.views`` rewrites it from spec/; tests/test_api_views.py fails
when the bundle and spec/ differ.

The views Sortyard ships are ``views/*.json`` beside this module: ``{id, title, spec}`` each.
They are checked by the test suite, not when they are served: a built-in file that breaks the
rules fails the tests.
"""

from __future__ import annotations

import argparse
import functools
import json
import logging
import pathlib
import re
import subprocess
import sys
from collections.abc import Sequence
from importlib import resources
from typing import Any

import jsonschema  # type: ignore[import-untyped]
from referencing import Registry, Resource

from sortyard.api import permissions

CATALOG_ID = "https://sortyard.ai/spec/console-catalog.schema.json"
A2UI_BASE = "https://a2ui.org/specification/v1_0/"
MESSAGE_ID = A2UI_BASE + "agent_to_renderer.json"
#: Where the A2UI message schema looks for components (`catalog.json#/$defs/anyComponent`).
CATALOG_SLOT = A2UI_BASE + "catalog.json"
MESSAGE_KINDS = ("createSurface", "updateComponents")
SPEC_KEYS = {"route", "a2ui", "bindings"}
BINDING_KEYS = {"path", "operation", "params", "refresh_seconds"}
REFRESH_MIN, REFRESH_MAX = 5, 86400
#: A view id: the same rule as the console_view table's (migration 0007).
VIEW_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}")

_SEGMENT = r"(?:[a-z0-9][a-z0-9-]*|\{[a-z][a-z0-9_]*\})"
ROUTE = re.compile(rf"/|(?:/{_SEGMENT})+")
_PLACEHOLDER = re.compile(r"\{([a-z][a-z0-9_]*)\}")
#: A relative instant, "{now-24h}": filled by the console at each read (console runtime.ts).
NOW_AGO = re.compile(r"now-([1-9][0-9]{0,3})h")
NOW_AGO_MAX_HOURS = 8760
#: A JSON pointer below the root, with no segment the console's data model refuses.
_POINTER = re.compile(r"(?:/(?:[^/~]|~[01])*)+")
_REFUSED_SEGMENTS = {"__proto__", "constructor", "prototype"}

ROOT = pathlib.Path(__file__).resolve().parents[3]
SPEC = ROOT / "spec"
BUNDLE = pathlib.Path(__file__).with_name("schemas.json")
BUILTIN_DIR = "views"
_log = logging.getLogger(__name__)


# --- the bundle -----------------------------------------------------------------------------


def _parameter_names(
    openapi: dict[str, Any], params: list[dict[str, Any]]
) -> list[tuple[str, str]]:
    out = []
    for p in params:
        if "$ref" in p:
            p = openapi["components"]["parameters"][p["$ref"].rsplit("/", 1)[1]]
        out.append((p["name"], p["in"]))
    return out


def build_bundle(spec: pathlib.Path = SPEC) -> str:
    """The packaged ``schemas.json``: the catalog, A2UI's v1.0 message schemas (keyed by
    ``$id``), and the query parameters of every GET operation of the OpenAPI spec."""
    schemas = {}
    for path in (
        spec / "console-catalog.schema.json",
        spec / "a2ui" / "v1_0" / "agent_to_renderer.json",
        spec / "a2ui" / "v1_0" / "common_types.json",
    ):
        doc = json.loads(path.read_text())
        schemas[doc["$id"]] = doc
    openapi = json.loads((spec / "openapi.json").read_text())
    query: dict[str, list[str]] = {}
    for item in openapi["paths"].values():
        shared = item.get("parameters", [])
        op = item.get("get")
        if op is None:
            continue
        names = _parameter_names(openapi, shared + op.get("parameters", []))
        query[op["operationId"]] = sorted(n for n, where in names if where == "query")
    doc = {
        "schemas": schemas,
        "query_parameters": dict(sorted(query.items())),
        "responses": response_documents(spec, openapi),
        "xid": xid_ranges(),
    }
    return json.dumps(doc, sort_keys=True, indent=1, ensure_ascii=False) + "\n"


def response_documents(spec: pathlib.Path, openapi: dict[str, Any]) -> dict[str, Any]:
    """What the field check (``view_fields.unbound_values``) reads, keyed by file name as under
    spec/: openapi.json cut to each GET operation's id and 200 response with the components'
    schemas, and every ``*.schema.json`` a response may reference."""
    paths: dict[str, Any] = {}
    for path, item in openapi["paths"].items():
        op = item.get("get")
        if op is None or "200" not in op.get("responses", {}):
            continue
        paths[path] = {
            "get": {"operationId": op["operationId"], "responses": {"200": op["responses"]["200"]}}
        }
    docs: dict[str, Any] = {
        "openapi.json": {
            "paths": paths,
            "components": {"schemas": openapi.get("components", {}).get("schemas", {})},
        }
    }
    for path in sorted(spec.glob("*.schema.json")):
        docs[path.name] = json.loads(path.read_text())
    return docs


#: Lists the code point ranges ("first-last", hex) of XID_Start and XID_Continue as the
#: console's runtime reads them: ``\\p{XID_Start}`` with the u flag, in the Node version CI and
#: the Dockerfile pin.
_XID_SCRIPT = """
const ranges = (re) => {
  const out = [];
  for (let c = 0; c <= 0x10ffff; c++) {
    if (!re.test(String.fromCodePoint(c))) continue;
    const last = out[out.length - 1];
    if (last && last[1] === c - 1) last[1] = c; else out.push([c, c]);
  }
  return out.map(([a, b]) => a.toString(16) + "-" + b.toString(16));
};
process.stdout.write(JSON.stringify({
  start: ranges(/^\\p{XID_Start}$/u),
  continue: ranges(/^\\p{XID_Continue}$/u),
  unicode: process.versions.unicode,
}));
"""


def xid_ranges() -> dict[str, Any]:
    """The UAX #31 identifier classes of the A2UI id rule as code point ranges, read from
    Node's own tables (the console applies the rule with them; Python's ``re`` cannot read
    ``\\p{...}`` and its ``unicodedata`` is an older Unicode)."""
    out = subprocess.run(
        ["node", "-e", _XID_SCRIPT], check=True, capture_output=True, text=True
    ).stdout
    doc: dict[str, Any] = json.loads(out)
    return doc


@functools.cache
def bundle() -> dict[str, Any]:
    text = resources.files("sortyard.console").joinpath("schemas.json").read_text()
    doc: dict[str, Any] = json.loads(text)
    return doc


def _char_class(ranges: list[str], extra: str = "") -> str:
    out = []
    for r in ranges:
        a, b = (int(x, 16) for x in r.split("-"))
        out.append(f"\\U{a:08x}" if a == b else f"\\U{a:08x}-\\U{b:08x}")
    return "[" + "".join(out) + extra + "]"


@functools.cache
def _xid_classes() -> dict[str, str]:
    xid = bundle()["xid"]
    return {
        "[\\p{XID_Start}_]": _char_class(xid["start"], "_"),
        "[\\p{XID_Continue}]": _char_class(xid["continue"]),
    }


def python_pattern(pattern: str) -> str:
    """An ECMA 262 ``pattern`` (the dialect JSON Schema names) as Python's ``re`` reads it the
    same way: an unescaped ``$`` outside a class ends the string only (``\\Z``; Python's ``$``
    also matches before a trailing newline), and the identifier classes of the A2UI rule
    (UAX #31: ``\\p{XID_Start}``, ``\\p{XID_Continue}``, which ``re`` cannot read) become
    classes of the code point ranges the console's runtime reads them as (the bundle's
    ``xid``, taken from Node's tables)."""
    for ecma, python in _xid_classes().items():
        pattern = pattern.replace(ecma, python)
    out, i, in_class = [], 0, False
    while i < len(pattern):
        c = pattern[i]
        if c == "\\":
            out.append(pattern[i : i + 2])
            i += 2
            continue
        if c == "[":
            in_class = True
        elif c == "]":
            in_class = False
        out.append("\\Z" if c == "$" and not in_class else c)
        i += 1
    return "".join(out)


def _for_python(node: Any) -> Any:
    if isinstance(node, list):
        return [_for_python(v) for v in node]
    if not isinstance(node, dict):
        return node
    out: dict[str, Any] = {}
    for key, value in node.items():
        if key == "pattern" and isinstance(value, str):
            out[key] = python_pattern(value)
        elif key == "patternProperties" and isinstance(value, dict):
            out[key] = {python_pattern(k): _for_python(v) for k, v in value.items()}
        else:
            out[key] = _for_python(value)
    return out


@functools.cache
def _message_validator() -> Any:
    schemas = {uri: _for_python(doc) for uri, doc in bundle()["schemas"].items()}
    slot = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": CATALOG_SLOT,
        "description": "A2UI's catalog slot, filled by Sortyard's catalog.",
        "$defs": {"anyComponent": {"$ref": CATALOG_ID}},
    }
    registry: Registry[Any] = Registry().with_resources(
        (uri, Resource.from_contents(doc)) for uri, doc in {**schemas, CATALOG_SLOT: slot}.items()
    )
    return jsonschema.Draft202012Validator(schemas[MESSAGE_ID], registry=registry)


# --- the rules ------------------------------------------------------------------------------


def route_params(route: str) -> list[str]:
    return _PLACEHOLDER.findall(route)


def _path_params(operation: permissions.Operation) -> set[str]:
    return set(_PLACEHOLDER.findall(operation.path)) - {"workspace_id"}


@functools.cache
def catalog_components() -> frozenset[str]:
    """The component names Sortyard's catalog declares (its top-level oneOf)."""
    catalog = bundle()["schemas"][CATALOG_ID]
    return frozenset(b["$ref"].removeprefix("#/$defs/") for b in catalog["oneOf"])


def _outside_catalog(where: str, body: Any) -> list[str]:
    components = body.get("components") if isinstance(body, dict) else None
    if not isinstance(components, list):
        return []
    return [
        f"{where}/components/{i}: component {c['component']!r} is not in Sortyard's catalog"
        for i, c in enumerate(components)
        if isinstance(c, dict)
        and isinstance(c.get("component"), str)
        and c["component"] not in catalog_components()
    ]


@functools.cache
def _unique_by() -> dict[str, dict[str, str]]:
    """Per component, its list props marked ``x-sortyard-unique-by`` and the key that is
    unique within each (a rule JSON Schema cannot state; the console's validator keeps it)."""
    defs = bundle()["schemas"][CATALOG_ID]["$defs"]
    out: dict[str, dict[str, str]] = {}
    for name in catalog_components():
        for prop, schema in defs[name].get("properties", {}).items():
            if isinstance(schema, dict) and "x-sortyard-unique-by" in schema:
                out.setdefault(name, {})[prop] = schema["x-sortyard-unique-by"]
    return out


def _repeated_keys(where: str, body: dict[str, Any]) -> list[str]:
    out = []
    for i, c in enumerate(body.get("components") or []):
        for prop, key in _unique_by().get(c["component"], {}).items():
            values = [item.get(key) for item in c.get(prop, []) if isinstance(item, dict)]
            for value in sorted({json.dumps(v) for v in values if values.count(v) > 1}):
                out.append(f"{where}/components/{i}/{prop}: {key} {value} is repeated")
    return out


def _message_errors(i: int, message: Any, surfaces: set[str], rooted: set[str]) -> list[str]:
    where = f"a2ui/{i}"
    if not isinstance(message, dict):
        return [f"{where}: a message is an object"]
    kinds = [k for k in message if k != "version"]
    if len(kinds) != 1 or kinds[0] not in MESSAGE_KINDS:
        return [f"{where}: a view's messages are createSurface or updateComponents, got {kinds}"]
    out = _outside_catalog(where, message[kinds[0]])
    found = sorted(_message_validator().iter_errors(message), key=lambda e: list(e.path))
    if found:
        for e in found:
            # oneOf over the message kinds: report the branch of the message's own kind.
            leaves = [c for c in (e.context or []) if kinds[0] in list(c.absolute_path)[:1]]
            for leaf in leaves or [e]:
                path = "/".join(map(str, leaf.absolute_path))
                out.append(f"{where}{'/' + path if path else ''}: {leaf.message}")
        return sorted(set(out))
    body = message[kinds[0]]
    surface = body["surfaceId"]
    repeated = _repeated_keys(f"{where}/{kinds[0]}", body)
    if repeated:
        return repeated
    if kinds[0] == "createSurface":
        if body.get("catalogId") != CATALOG_ID:
            return [f"{where}: a surface names Sortyard's catalog, catalogId {CATALOG_ID!r}"]
        if surface in surfaces:
            return [f"{where}: surface {surface!r} is created twice"]
        surfaces.add(surface)
    elif surface not in surfaces:
        return [f"{where}: surface {surface!r} is not created by an earlier message"]
    if any(c.get("id") == "root" for c in body.get("components") or []):
        rooted.add(surface)
    return []


def _binding_errors(i: int, binding: Any, params_of_route: set[str]) -> list[str]:
    where = f"bindings/{i}"
    if not isinstance(binding, dict):
        return [f"{where}: a binding is an object"]
    out = []
    unknown = sorted(set(binding) - BINDING_KEYS)
    if unknown:
        out.append(f"{where}: unknown keys {unknown}")
    path = binding.get("path")
    if not isinstance(path, str) or _POINTER.fullmatch(path) is None:
        out.append(f"{where}/path: a JSON pointer below the data model's root, e.g. /items")
    elif _REFUSED_SEGMENTS & set(path.split("/")):
        out.append(f"{where}/path: {path!r} has a segment the data model refuses")
    refresh = binding.get("refresh_seconds")
    if "refresh_seconds" in binding and (
        isinstance(refresh, bool)
        or not isinstance(refresh, int)
        or not REFRESH_MIN <= refresh <= REFRESH_MAX
    ):
        out.append(f"{where}/refresh_seconds: an integer from {REFRESH_MIN} to {REFRESH_MAX}")
    name = binding.get("operation")
    operation = permissions.OPERATIONS.get(name) if isinstance(name, str) else None
    if operation is None:
        return [*out, f"{where}/operation: {name!r} is not an operation the API routes"]
    if operation.method != "GET":
        return [*out, f"{where}/operation: {name} is a {operation.method}; a view only reads"]
    if "viewer" not in operation.roles:
        return [*out, f"{where}/operation: a viewer may not call {name}; a view reads as one"]
    if name in permissions.STREAMING:
        return [*out, f"{where}/operation: {name} answers a stream; a view reads one JSON reply"]
    params = binding.get("params", {})
    if not isinstance(params, dict):
        return [*out, f"{where}/params: an object of parameter values"]
    path_params = _path_params(operation)
    taken = path_params | set(bundle()["query_parameters"].get(name, []))
    for key in sorted(set(params) - taken):
        out.append(f"{where}/params: {name} takes no parameter {key!r} (it takes {sorted(taken)})")
    for key in sorted(path_params - set(params)):
        out.append(f"{where}/params: {name} needs its path parameter {key!r}")
    for key, value in sorted(params.items()):
        if isinstance(value, bool) or not isinstance(value, str | int | float):
            out.append(f"{where}/params/{key}: a string, a number or '{{route param}}'")
            continue
        if isinstance(value, str) and value.startswith("{") and value.endswith("}"):
            ref = value[1:-1]
            ago = NOW_AGO.fullmatch(ref)
            if ago is not None:
                if int(ago[1]) > NOW_AGO_MAX_HOURS:
                    out.append(f"{where}/params/{key}: {{now-<hours>h}} is at most 8760 hours")
                elif key in path_params:
                    out.append(f"{where}/params/{key}: {{now-<hours>h}} is a query value only")
            elif ref not in params_of_route:
                out.append(f"{where}/params/{key}: the route has no parameter {ref!r}")
        elif key in path_params and (value == "" or str(value) in (".", "..")):
            out.append(f"{where}/params/{key}: an empty, . or .. path segment")
    return out


def errors(spec: Any) -> list[str]:
    """Every way ``spec`` breaks the view rules; empty when it holds."""
    if not isinstance(spec, dict):
        return ["(root): a view's spec is an object"]
    out = []
    unknown = sorted(set(spec) - SPEC_KEYS)
    if unknown:
        out.append(f"(root): unknown keys {unknown}")
    route = spec.get("route")
    params_of_route: set[str] = set()
    if not isinstance(route, str) or ROUTE.fullmatch(route) is None:
        out.append("route: a console route template such as /board or /items/{item_id}")
    else:
        names = route_params(route)
        if len(names) != len(set(names)):
            out.append(f"route: {route!r} repeats a parameter")
        params_of_route = set(names)
    messages = spec.get("a2ui")
    if not isinstance(messages, list) or not messages:
        out.append("a2ui: a non-empty list of A2UI v1.0 messages")
    else:
        surfaces: set[str] = set()
        rooted: set[str] = set()
        found = []
        for i, message in enumerate(messages):
            found += _message_errors(i, message, surfaces, rooted)
        # A2UI: a surface's tree starts at its component with id root (asked of valid
        # messages only: an invalid one may be the one that held it).
        out += found or [
            f"a2ui: surface {surface!r} has no component with id 'root'"
            for surface in sorted(surfaces - rooted)
        ]
    bindings = spec.get("bindings", [])
    if not isinstance(bindings, list):
        out.append("bindings: a list")
    else:
        paths: set[str] = set()
        for i, binding in enumerate(bindings):
            out += _binding_errors(i, binding, params_of_route)
            path = binding.get("path") if isinstance(binding, dict) else None
            if isinstance(path, str):
                if path in paths:
                    out.append(f"bindings/{i}/path: {path!r} is bound twice")
                paths.add(path)
    return out


# --- built-in views -------------------------------------------------------------------------


def builtin_files() -> list[Any]:
    """The packaged built-in view files, by name."""
    folder = resources.files("sortyard.console").joinpath(BUILTIN_DIR)
    return sorted((f for f in folder.iterdir() if f.name.endswith(".json")), key=lambda f: f.name)


def _builtin_view(f: Any) -> dict[str, Any] | None:
    """One built-in view file as listed, or None when it cannot be read as one (unreadable, not
    JSON, not {id, title, spec} with a string route): such a file is skipped, never raised."""
    try:
        doc = json.loads(f.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or set(doc) != {"id", "title", "spec"}:
        return None
    vid, title, spec = doc["id"], doc["title"], doc["spec"]
    if not isinstance(vid, str) or not isinstance(title, str) or not isinstance(spec, dict):
        return None
    if not isinstance(spec.get("route"), str):
        return None
    return {
        "id": vid,
        "title": title,
        "route": spec["route"],
        "spec": spec,
        "version": None,
        "builtin": True,
        "created_by": None,
        "updated_at": None,
    }


@functools.cache
def builtin_views() -> dict[str, dict[str, Any]]:
    """The built-in views by id, as listed (``builtin: true``). Read as packaged; the test
    suite checks them (`builtin_errors`). A file that cannot be read as a view is left out
    (and logged) rather than failing the reads of every other view."""
    views: dict[str, dict[str, Any]] = {}
    for f in builtin_files():
        view = _builtin_view(f)
        if view is None:
            _log.error("built-in view %s is not a view; not served", f.name)
            continue
        views.setdefault(view["id"], view)
    return views


def builtin_errors() -> list[str]:
    """Every way a built-in view file is wrong: unreadable, not {id, title, spec}, an id that
    is not a view id or is repeated, or a spec `errors` refuses."""
    out = []
    seen: set[str] = set()
    for f in builtin_files():
        try:
            doc = json.loads(f.read_text())
        except ValueError as exc:
            out.append(f"{f.name}: not JSON ({exc})")
            continue
        if not isinstance(doc, dict) or set(doc) != {"id", "title", "spec"}:
            out.append(f"{f.name}: a built-in view is exactly {{id, title, spec}}")
            continue
        vid, title = doc["id"], doc["title"]
        if not isinstance(vid, str) or VIEW_ID.fullmatch(vid) is None:
            out.append(f"{f.name}: id {vid!r} is not a view id")
        elif vid in seen:
            out.append(f"{f.name}: id {vid!r} is used by another built-in view")
        elif f.name != f"{vid}.json":
            out.append(f"{f.name}: a built-in view's file is named <id>.json")
        else:
            seen.add(vid)
        if not isinstance(title, str) or not title:
            out.append(f"{f.name}: title is a non-empty string")
        out += [f"{f.name}: spec/{e}" for e in errors(doc["spec"])]
    return out


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m sortyard.console.views", description=__doc__)
    parser.add_argument("--check", action="store_true", help="exit 1 if the bundle has drifted")
    args = parser.parse_args(argv)
    text = build_bundle()
    if args.check:
        if not BUNDLE.exists() or BUNDLE.read_text() != text:
            print(f"{BUNDLE} differs from spec/: run python -m sortyard.console.views")
            return 1
        return 0
    BUNDLE.write_text(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
