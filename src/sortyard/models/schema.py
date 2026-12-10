"""Full JSON Schema validation against the packaged §3 schemas (``schemas.json``).

The generated models enforce the structural contract only; the value constraints — numeric
bounds, patterns, the schemas' if/then and ``not`` rules — are checked here, against the very
schemas the models were generated from (``python -m sortyard.models.codegen`` writes both).
"""

from __future__ import annotations

import functools
import json
from collections.abc import Mapping
from importlib import resources
from typing import Any

import jsonschema  # type: ignore[import-untyped]
from referencing import Registry, Resource

from sortyard.models._runtime import Model


@functools.cache
def _bundle() -> dict[str, Any]:
    text = resources.files("sortyard.models").joinpath("schemas.json").read_text()
    docs: dict[str, Any] = json.loads(text)
    return docs


@functools.cache
def _registry() -> Registry[Any]:
    docs = _bundle()
    return Registry().with_resources(
        (uri, Resource.from_contents(doc)) for uri, doc in docs.items()
    )


@functools.cache
def validator(schema_id: str) -> Any:
    """A Draft 2020-12 validator for the schema with this ``$id``."""
    schema = _registry().contents(schema_id)
    return jsonschema.Draft202012Validator(schema, registry=_registry())


def errors(model: type[Model], doc: Any) -> list[str]:
    """Every way ``doc`` violates the full schema of ``model`` (empty when it conforms)."""
    if model.SCHEMA_ID is None:
        raise ValueError(f"{model.__name__} is not a top-level schema object")
    found = sorted(validator(model.SCHEMA_ID).iter_errors(doc), key=lambda e: list(e.path))
    return [f"{'/'.join(map(str, e.path)) or '(root)'}: {e.message}" for e in found]


@functools.cache
def fields() -> frozenset[str]:
    """Every `<SchemaName>.<property>` the packaged models/schemas.json holds. A schema is named
    by its title (`Task`) and by its file's stem (`task`); a definition under `$defs` by its key.
    A schema's properties include those of the schemas its `allOf` takes in, inline or by
    `$ref` into the bundle."""
    docs = _bundle()

    def target(uri: str, ref: str) -> tuple[str, Any]:
        doc_part, _, pointer = ref.partition("#")
        base = uri.rsplit("/", 1)[0] + "/" + doc_part if doc_part else uri
        node: Any = docs.get(base)
        for step in (s for s in pointer.split("/") if s):
            node = node.get(step) if isinstance(node, Mapping) else None
        return base, node

    def properties(uri: str, node: Any, seen: frozenset[int] = frozenset()) -> set[str]:
        if not isinstance(node, Mapping) or id(node) in seen:
            return set()
        seen = seen | {id(node)}
        found = (
            set(node.get("properties") or {})
            if isinstance(node.get("properties"), Mapping)
            else set()
        )
        if isinstance(node.get("$ref"), str):
            found |= properties(*target(uri, node["$ref"]), seen)
        for part in node.get("allOf") or ():
            found |= properties(uri, part, seen)
        return found

    named: set[str] = set()
    for uri, doc in docs.items():
        if not isinstance(doc, Mapping):
            continue
        stem = uri.rsplit("/", 1)[-1].removesuffix(".schema.json")
        own = properties(uri, doc)
        for name in {stem, doc.get("title")} - {None}:
            named |= {f"{name}.{prop}" for prop in own}
        for key, node in (doc.get("$defs") or {}).items():
            named |= {f"{key}.{prop}" for prop in properties(uri, node)}
    return frozenset(named)
