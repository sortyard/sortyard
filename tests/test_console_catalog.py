"""No console source has a raw-HTML sink (CP-GENUI-EXPORT): text written by a model or a person
must reach the page only as a React text node (console/src/text.tsx)."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "console" / "src"


_SINKS = re.compile(
    r"dangerouslySetInnerHTML|innerHTML|outerHTML|insertAdjacentHTML|document\s*\.\s*write"
    r"|setHTMLUnsafe|parseHTMLUnsafe|createContextualFragment|DOMParser|\bsrcdoc\b",
    re.I,
)
_ESCAPE = re.compile(r"\\u\{([0-9a-fA-F]+)\}|\\u([0-9a-fA-F]{4})|\\x([0-9a-fA-F]{2})")


def _normalized(text: str) -> str:
    """Source with unicode/hex escapes decoded, so a sink name written with an escape
    (`el.inner\\u0048TML`) reads as the name it spells. A tripwire for the names written literally;
    names assembled at run time are out of scope (the inert DOM test covers what is rendered)."""
    text = re.sub(r"\\(?:\r\n|[\n\r\u2028\u2029])", "", text)  # a line continuation inside a string
    text = _ESCAPE.sub(lambda m: chr(int(next(g for g in m.groups() if g), 16)), text)
    # A legacy octal escape (`inner\110TML`) in a non-strict file.
    text = re.sub(r"\\([0-3][0-7]{0,2}|[4-7][0-7]?)", lambda m: chr(int(m.group(1), 8)), text)
    text = re.sub(r"\\([^\\nrtbfv0-9xu])", r"\1", text)  # `inn\erHTML`: an identity escape
    return text


def _sink_in(text: str) -> bool:
    text = _normalized(text)
    return bool(_SINKS.search(text))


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
        "el.INNERHTML = x",
        "el['inner\\\nHTML'] = x",
        'el["outer\\\r\nHTML"]',
        "el[`insertAdjacent\\\nHTML`](p, x)",
        "el['inn\\erHTML'] = x",
        r"el['inner\110TML'] = x",
        r"el['inner\x48TML']",
        r"el['\151nnerHTML']",
    ):
        assert _sink_in(form), form
    for fine in (
        "el.textContent = x",
        "a[i] = x",
        "a[0]",
        "m['key']",
        "x[-1]",
        "values[i + 1]",
        '"AB".slice(1)',
        "a[f(i)]",
        "s.split(',')",
    ):
        assert not _sink_in(fine), fine
