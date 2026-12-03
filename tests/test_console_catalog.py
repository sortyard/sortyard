"""The console's A2UI catalog (SY-DEC-023): spec/console-catalog.schema.json is valid JSON Schema,
declares exactly the components console/src/catalog/registry.ts registers, and no console source
has a raw-HTML sink (CP-GENUI-EXPORT: model text must reach the page only as a React text node)."""

import json
import re
from pathlib import Path
from typing import Any

import jsonschema  # type: ignore[import-untyped]

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = ROOT / "spec" / "console-catalog.schema.json"
CASES = ROOT / "spec" / "console-catalog.cases.json"
COMPONENTS = ROOT / "console" / "src" / "catalog" / "components.tsx"
REGISTRY = ROOT / "console" / "src" / "catalog" / "registry.ts"
SRC = ROOT / "console" / "src"


def _schema() -> dict[str, object]:
    doc: dict[str, object] = json.loads(SCHEMA.read_text())
    return doc


def _declared() -> set[str]:
    """Component names the schema declares: the `$defs` its top-level oneOf references."""
    doc = _schema()
    defs: dict[str, dict[str, object]] = doc["$defs"]  # type: ignore[assignment]
    names = set()
    for branch in doc["oneOf"]:  # type: ignore[attr-defined]
        name = branch["$ref"].removeprefix("#/$defs/")
        assert defs[name]["properties"]["component"] == {"const": name}  # type: ignore[index]
        names.add(name)
    return names


def _registered() -> set[str]:
    """Names on the implementations the Catalog is built from: registry.ts maps each entry's
    `impl` to a constant, and components.tsx defines that constant under a name."""
    entry = re.compile(r'name:\s*"([A-Za-z][A-Za-z0-9]*)".*?impl:\s*([A-Za-z]\w*)', re.S)
    defined = dict(
        (const, name)
        for const, name in re.findall(
            r'export const (\w+)\s*=\s*define\(\s*"([A-Za-z][A-Za-z0-9]*)"',
            COMPONENTS.read_text(),
        )
    )
    names = set()
    for label, impl in entry.findall(REGISTRY.read_text()):
        assert defined.get(impl) == label, (
            f"registry entry {label} passes {impl}={defined.get(impl)}"
        )
        names.add(defined[impl])
    assert set(defined.values()) == names, "an implementation is defined but not registered"
    return names


def test_schema_is_valid_json_schema() -> None:
    jsonschema.Draft202012Validator.check_schema(_schema())


def test_schema_has_the_text_and_url_types_and_the_required_components() -> None:
    defs = _schema()["$defs"]
    assert "TextValue" in defs and "UrlValue" in defs  # type: ignore[operator]
    assert {"Column", "Row", "Card", "Heading", "Text", "Stat", "Badge", "Link"} <= _declared()


def test_schema_and_registry_match_both_ways() -> None:
    declared, registered = _declared(), _registered()
    assert registered, "no registry entries found"
    assert declared - registered == set(), "declared in the schema, not registered"
    assert registered - declared == set(), "registered, not declared in the schema"


def test_every_string_prop_is_a_text_or_url_type() -> None:
    """A model-written string is TextValue or UrlValue, never a bare `type: string` (ids and
    param names excepted): that is what routes it through text.tsx."""
    defs: dict[str, dict[str, dict[str, dict[str, object]]]] = _schema()["$defs"]  # type: ignore[assignment]
    for name in _declared():
        for prop, spec in defs[name]["properties"].items():
            if prop in ("id", "component"):
                continue
            assert spec.get("type") != "string", f"{name}.{prop} is a raw string"


def test_the_basic_catalog_is_never_registered() -> None:
    for path in (SRC / "catalog").glob("*.ts*"):
        if path.name.endswith(".test.tsx"):
            continue
        assert "catalogs/basic" not in path.read_text(), path.name


_SINKS = re.compile(
    r"dangerouslySetInnerHTML|innerHTML|outerHTML|insertAdjacentHTML|document\s*\.\s*write"
    r"|setHTMLUnsafe|parseHTMLUnsafe|createContextualFragment|DOMParser|\bsrcdoc\b"
)


def test_no_raw_html_sink_in_console_src() -> None:
    hits = [
        str(p.relative_to(ROOT))
        for p in sorted(SRC.rglob("*"))
        if p.is_file() and _SINKS.search(p.read_text(errors="replace"))
    ]
    assert hits == [], f"raw-HTML sink in {hits}"


def test_the_sink_scan_sees_every_access_form() -> None:
    for form in (
        "el.innerHTML = x",
        "el?.innerHTML",
        "el['innerHTML'] = x",
        'el["outerHTML"]',
        "el[`insertAdjacentHTML`](p, x)",
        "el.insertAdjacentHTML(p, x)",
        "const { innerHTML } = el",
        "dangerouslySetInnerHTML={{ __html: x }}",
    ):
        assert _SINKS.search(form), form
    assert not _SINKS.search("el.textContent = x")


def _schema_accepts(component: dict[str, Any]) -> bool:
    """The schema's verdict on one component, with the one rule JSON Schema cannot state: a list
    marked `x-sortyard-unique-by` has no two items with the same value of that key."""
    if not jsonschema.Draft202012Validator(_schema()).is_valid(component):
        return False
    defs: dict[str, Any] = _schema()["$defs"]  # type: ignore[assignment]
    for prop, spec in defs[component["component"]]["properties"].items():
        key = spec.get("x-sortyard-unique-by")
        if key is not None:
            values = [item[key] for item in component.get(prop, [])]
            if len(set(values)) != len(values):
                return False
    return True


def test_the_cases_table_runs_through_the_schema() -> None:
    """spec/console-catalog.cases.json is also run through the console's runtime validator
    (console/src/catalog/schema.test.ts): both must give each case's verdict, so the validator
    and the schema cannot drift apart on ids, child lists, Link params or routes."""
    cases = json.loads(CASES.read_text())["cases"]
    assert len(cases) >= 30
    assert {c["valid"] for c in cases} == {True, False}
    for case in cases:
        component = case["component"]
        accepted = component.get("component") in _declared() and _schema_accepts(component)
        assert accepted == case["valid"], json.dumps(component)


def test_component_ids_follow_the_message_processors_identifier_rule() -> None:
    """The processor's rule is UAX #31 (XID_Start or _, then XID_Continue); the schema's pattern is
    its ASCII subset, so nothing the schema accepts is refused by the processor."""
    defs: dict[str, dict[str, str]] = _schema()["$defs"]  # type: ignore[assignment]
    pattern = re.compile(defs["ComponentId"]["pattern"])
    for ok in ("root", "_a", "a1", "A_b"):
        assert pattern.search(ok)
    for bad in ("", "1a", "a-b", "a b", "a.b", "é", "<x>"):
        assert not pattern.search(bad), bad


def test_link_routes_are_the_routes_the_shell_resolves() -> None:
    nav = (SRC / "shell" / "nav-items.ts").read_text()
    views = re.findall(r'id:\s*"([a-z][a-z0-9-]*)"', nav)
    defs: dict[str, dict[str, list[str]]] = _schema()["$defs"]  # type: ignore[assignment]
    assert defs["Route"]["enum"] == [f"/{v}" for v in views]
