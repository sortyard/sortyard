"""The console's A2UI catalog (SY-DEC-023): spec/console-catalog.schema.json is valid JSON Schema,
declares exactly the components console/src/catalog/registry.ts registers, and no console source
has a raw-HTML sink (CP-GENUI-EXPORT: model text must reach the page only as a React text node)."""

import functools
import json
import re
import subprocess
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
    # Python's `re` cannot read the ECMA 262 \\p{...} classes the `regex` format would compile
    # them with, so each pattern is compiled by node (the u flag) instead of the format checker.
    jsonschema.Draft202012Validator.check_schema(_schema(), format_checker=None)
    for pattern in re.findall(r'"pattern":\s*"((?:[^"\\]|\\.)*)"', SCHEMA.read_text()):
        assert _node_matches(json.loads(f'"{pattern}"'), "x") in (True, False), pattern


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
    r"|setHTMLUnsafe|parseHTMLUnsafe|createContextualFragment|DOMParser|\bsrcdoc\b",
    re.I,
)
_ESCAPE = re.compile(r"\\u\{([0-9a-fA-F]+)\}|\\u([0-9a-fA-F]{4})|\\x([0-9a-fA-F]{2})")
_JOIN = re.compile(r"""(["'`])\s*\+\s*(["'`])""")
# Ways to build a property name at run time, and the name fragments a sink is assembled from.
_DYNAMIC = re.compile(
    r"(?<=[\w)\]])\s*\??\.?\s*\[[^\]\n]*(?:\+|\$\{)"  # a computed member key being concatenated
    r"|(?<=[\w)\]])\s*\??\.?\s*\[[^\]\n]*\("  # a computed member key built by a call
    # a name assembled by a method on a string or array literal (`["in", "ner"].join("")`); the same
    # methods on a variable are ordinary string handling, and a key built from them is caught by
    # the computed-member alternatives above
    r"|\[\s*[\"'`][^\]]*\]\s*\.\s*(?:concat|join|reverse|map)\s*\("
    r"|[\"'`]\s*\.\s*(?:concat|repeat|replace|replaceAll|slice|substring|substr|split)\s*\("
    r"|fromCharCode|fromCodePoint|\batob\b|Reflect\s*\.\s*get|getOwnPropertyDescriptor"
    r"|\beval\s*\(|new\s+Function"
)
_FRAGMENT = re.compile(r"""["'`](?:inner|outer|html|insertadjacent|adjacenthtml)["'`]""", re.I)


def _normalized(text: str) -> str:
    """Source with unicode/hex escapes decoded and adjacent string literals joined, so
    `el.inner\\u0048TML` and `el["inner" + "HTML"]` read as the sink they resolve to."""
    text = re.sub(r"\\(?:\r\n|[\n\r\u2028\u2029])", "", text)  # a line continuation inside a string
    text = _ESCAPE.sub(lambda m: chr(int(next(g for g in m.groups() if g), 16)), text)
    text = re.sub(r"\\([^\\nrtbfv0-9xu])", r"\1", text)  # `inn\erHTML`: an identity escape
    while (joined := _JOIN.sub("", text)) != text:
        text = joined
    return text


def _sink_in(text: str) -> bool:
    text = _normalized(text)
    return bool(_SINKS.search(text) or _DYNAMIC.search(text) or _FRAGMENT.search(text))


def test_no_raw_html_sink_in_console_src() -> None:
    hits = [
        str(p.relative_to(ROOT))
        for p in sorted(SRC.rglob("*"))
        if p.is_file() and _sink_in(p.read_text(errors="replace"))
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
        r"el.inner\u0048TML = x",
        r"el.\u{69}nnerHTML = x",
        r"el['inner\x48TML'] = x",
        r"el.\u0069nnerHTML = x",
        'el["inner" + "HTML"] = x',
        "el[`inner${'HTML'}`] = x",
        "el[a + b] = x",
        "const k = ['inner', 'HTML'].join(''); el[k] = x",
        "el[String.fromCharCode(105)] = x",
        "const k = 'inner'; el[k + 'HTML']",
        "Reflect.get(el, k)",
        "el.INNERHTML = x",
        "el['inner\\\nHTML'] = x",
        'el["outer\\\r\nHTML"]',
        "el[`insertAdjacent\\\nHTML`](p, x)",
        "el['inn\\erHTML'] = x",
    ):
        assert _sink_in(form), form
    for fine in ("el.textContent = x", "a[i] = x", "a[0]", "m['key']", "x[-1]"):
        assert not _sink_in(fine), fine


def _pattern(validator: Any, pattern: str, instance: Any, schema: Any) -> Any:
    """`pattern` as ECMA 262 reads it (the dialect JSON Schema names, which the console's
    JavaScript uses): `$` ends the string only, never before a trailing newline as Python's does.
    A pattern with \\p{...} classes (the u flag, as the message processor's identifier rule has)
    is evaluated by node itself, not Python's `re` or `str.isidentifier`, whose Unicode tables
    are older than the processor's (U+11F04 is an identifier there, not in Python 3.11)."""
    if not isinstance(instance, str):
        return
    if "\\p{" in pattern:
        matched = _node_matches(pattern, instance)
    else:
        assert pattern.endswith("$") and not pattern.endswith("\\$"), pattern
        matched = re.search(pattern[:-1] + r"\Z", instance) is not None
    if not matched:
        yield jsonschema.ValidationError(f"{instance!r} does not match {pattern!r}")


@functools.cache
def _node_matches(pattern: str, instance: str) -> bool:
    out = subprocess.run(
        [
            "node",
            "-e",
            "process.stdout.write(String(new RegExp(process.argv[1], 'u').test(process.argv[2])))",
            pattern,
            instance,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout == "true"


_Validator = jsonschema.validators.extend(jsonschema.Draft202012Validator, {"pattern": _pattern})


def _schema_accepts(component: dict[str, Any]) -> bool:
    """The schema's verdict on one component, with the one rule JSON Schema cannot state: a list
    marked `x-sortyard-unique-by` has no two items with the same value of that key."""
    if not _Validator(_schema()).is_valid(component):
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
    """The schema's pattern is the processor's own (UAX #31: XID_Start or _, then XID_Continue)."""
    defs: dict[str, dict[str, str]] = _schema()["$defs"]  # type: ignore[assignment]
    assert defs["ComponentId"]["pattern"] == r"^[\p{XID_Start}_][\p{XID_Continue}]*$"
    check = _Validator(defs["ComponentId"])
    for ok in ("root", "_a", "a1", "A_b", "é", "ñ_1", "\U00011f04", "a\U00011f04"):
        assert check.is_valid(ok), ok
    for bad in ("", "1a", "a-b", "a b", "a.b", "<x>", "a\n", "a\n\n", "\na"):
        assert not check.is_valid(bad), bad


def test_link_routes_are_the_routes_the_shell_resolves() -> None:
    nav = (SRC / "shell" / "nav-items.ts").read_text()
    views = re.findall(r'id:\s*"([a-z][a-z0-9-]*)"', nav)
    defs: dict[str, dict[str, list[str]]] = _schema()["$defs"]  # type: ignore[assignment]
    assert defs["Route"]["enum"] == [f"/{v}" for v in views]
