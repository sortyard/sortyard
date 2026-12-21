"""The kernel's import boundary (SY-DEC-048, which replaces the size budget of SY-DEC-010).

The hand-written kernel is the packages named in `COUNTED`. No line count is kept or asserted:
the line budget is removed (SY-DEC-048), and no brief or doc sets one.

What stays is the boundary that keeps the kernel free of lane-service and other code: a kernel
package may import only the standard library, the project's declared dependencies and the
kernel packages (and the few packages `MAY_IMPORT` names, each with its reason in the record);
`src/` holds one package; and a kernel package holds only Python and its data files. What this
cannot see is said in the record: a package that imports the kernel (`sortyard.services` does)
is not reached by any of it.
"""

from __future__ import annotations

import ast
import json
import pathlib
import re
import sys
import tomllib
from typing import Any

from sortyard.lane.worker import WorkerConfig
from tests.test_lane_worker import AGENTS, HEAD, call

ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
PACKAGE = SRC / "sortyard"
# The packages of src/sortyard whose Python is the hand-written kernel.
COUNTED = ("engine", "kernel", "lane")
# The packages of src/sortyard that are not kernel and that the kernel may import all the
# same. Each entry needs its reason in the record: `providers`, the provider kinds' one map
# (data, importing nothing).
MAY_IMPORT: tuple[str, ...] = ("providers",)
# What a kernel package holds besides Python: the tables and policy it ships as data.
DATA_SUFFIXES = frozenset({".toml"})
RECORD = "SY-DEC-048"
# What the scan reports for an import whose target it cannot read.
DYNAMIC = "(an import by a name that is not a literal)"


def sources(package: str) -> list[pathlib.Path]:
    return sorted((PACKAGE / package).rglob("*.py"))


def _is_import_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    called = node.func
    return (isinstance(called, ast.Attribute) and called.attr == "import_module") or (
        isinstance(called, ast.Name) and called.id in {"__import__", "import_module"}
    )


def imports(source: str, module: str) -> set[str]:
    """What the source of `module` (dotted, as `sortyard.kernel.item`; a package's
    `__init__` as `sortyard.kernel.__init__`) imports.

    A module outside `sortyard` is given by its top-level name. One inside is given as
    `sortyard.<package>`, and `sortyard` alone when the import names the top package and
    nothing under it. `DYNAMIC` stands for a call of `import_module` or `__import__` whose
    argument is not a literal string.
    """
    found: set[str] = set()
    home = module.split(".")[:-1]  # the package the module is in

    def add(target: str, names: list[str] | None = None) -> None:
        parts = target.split(".")
        if parts[0] != "sortyard":
            found.add(parts[0])
        elif len(parts) > 1:
            found.add(f"sortyard.{parts[1]}")
        else:  # `import sortyard` (names is None), or `from sortyard import a, b`
            found.update(f"sortyard.{name}" for name in names or ())
            if not names:
                found.add("sortyard")

    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            names = [alias.name for alias in node.names]
            # `from . import x` starts at the module's package, each further dot one up.
            base = home[: len(home) - (node.level - 1)] if node.level else []
            if node.level and not base:
                found.add(DYNAMIC)  # it reaches above the top package
            else:
                add(".".join([*base, *filter(None, [node.module])]), names)
        elif _is_import_call(node):
            assert isinstance(node, ast.Call)
            first = node.args[0] if node.args else None
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                add(first.value)
            else:
                found.add(DYNAMIC)
    return found


def allowed_imports() -> set[str]:
    """The standard library, the project's declared runtime dependencies, and the counted
    and allowed packages of `sortyard`."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    declared = set()
    for requirement in project["dependencies"]:
        name = re.match(r"[A-Za-z0-9_.-]+", requirement)
        assert name is not None, requirement
        declared.add(name.group(0).lower().replace("-", "_"))
    return {
        *sys.stdlib_module_names,
        *declared,
        *(f"sortyard.{package}" for package in (*COUNTED, *MAY_IMPORT)),
    }


def module_name(path: pathlib.Path) -> str:
    return ".".join(path.relative_to(SRC).with_suffix("").parts)


def escaping_imports() -> dict[str, list[str]]:
    """By file of a counted package: what it imports that the rule does not allow."""
    allowed = allowed_imports()
    return {
        str(path.relative_to(ROOT)): sorted(outside)
        for package in COUNTED
        for path in sources(package)
        if (outside := imports(path.read_text(), module_name(path)) - allowed)
    }


def packages_in(directory: pathlib.Path) -> set[str]:
    """The importable things a source directory holds: packages and modules."""
    return {
        path.stem
        for path in directory.iterdir()
        if path.name != "__pycache__"
        and not path.name.endswith((".egg-info", ".dist-info"))
        and (path.is_dir() or path.suffix in {".py", ".pth", ".so"})
    }


def recorded_packages() -> set[str]:
    """The packages the decision record's table marks as kernel."""
    text = (ROOT / "DECISIONS.md").read_text()
    section = re.search(rf"^## {RECORD}\b.*?(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)
    assert section is not None, f"DECISIONS.md has no {RECORD}"
    rows = re.findall(r"^\s*\|\s*`src/sortyard/(\w+)`\s*\|\s*kernel\b", section.group(0), re.M)
    return set(rows)


def test_the_rule_counts_the_packages_the_decision_record_names() -> None:
    """the kernel is the packages the decision record names"""
    assert recorded_packages() == set(COUNTED)
    for package in COUNTED:
        assert (PACKAGE / package / "__init__.py").is_file(), package
    assert not set(MAY_IMPORT) & set(COUNTED)
    # No second package beside `sortyard` for kernel code to live in.
    assert packages_in(SRC) == {"sortyard"}


def test_the_kernel_imports_nothing_that_escapes_the_count() -> None:
    assert escaping_imports() == {}, (
        "the kernel imports what is neither the standard library, a declared dependency, nor a "
        "kernel package. Make the package kernel (COUNTED) or allow it (MAY_IMPORT), with the "
        f"reason in {RECORD}"
    )
    # The scan sees the imports that are there, and names them as the rule does.
    seen = imports((PACKAGE / "lane" / "runtime.py").read_text(), "sortyard.lane.runtime")
    assert {"sortyard.kernel", "sortyard.engine", "sortyard.lane", "time"} <= seen
    assert seen <= allowed_imports()
    assert {"temporalio", "psycopg", "cryptography"} <= allowed_imports()


def test_a_counted_package_holds_only_python_and_its_data_files() -> None:
    """Code kept in another kind of file (a stub, SQL, a script) would escape the import scan."""
    other = [
        str(path.relative_to(ROOT))
        for package in COUNTED
        for path in sorted((PACKAGE / package).rglob("*"))
        if path.is_file()
        and "__pycache__" not in path.parts
        and path.suffix != ".py"
        and path.suffix not in DATA_SUFFIXES
    ]
    assert other == []


def test_a_second_package_beside_sortyard_is_seen(tmp_path: pathlib.Path) -> None:
    for name in ("sortyard", "sortyard_release", "sortyard.egg-info", "__pycache__"):
        (tmp_path / name).mkdir()
    (tmp_path / "helpers.py").write_text("")
    assert packages_in(tmp_path) == {"sortyard", "sortyard_release", "helpers"}


def test_the_import_scan_catches_every_import_form() -> None:
    allowed = allowed_imports()
    inside = "sortyard.kernel.item"
    for source in (
        "import sortyard.models",
        "import sortyard.models.schema as schema",
        "from sortyard.models import Item",
        "from sortyard.models.schema import load",
        "from sortyard import models",
        "from .. import models",
        "from ..models import Item",
        "from ..models.schema import load",
        "import importlib\nimportlib.import_module('sortyard.models')",
        "__import__('sortyard.models')",
        "def f() -> None:\n    from sortyard.models import Item",
    ):
        assert imports(source, inside) - allowed == {"sortyard.models"}, source
    # Its own package, however it is written, and from a module one level further down.
    for source in ("from . import states", "from .states import load", "from ..kernel import x"):
        assert imports(source, inside) == {"sortyard.kernel"}, source
    assert imports("from .. import states", "sortyard.kernel.sub.deep") == {"sortyard.kernel"}
    assert imports("from . import states", "sortyard.kernel.__init__") == {"sortyard.kernel"}
    # Ways round a scan that only looked for `sortyard.<package>`.
    for source, found in (
        ("import sortyard_release", "sortyard_release"),
        ("from sortyard_release.workflow import run", "sortyard_release"),
        ("import sortyard", "sortyard"),
        ("import sortyard as s", "sortyard"),
        ("import importlib\nimportlib.import_module('sortyard.' + 'release')", DYNAMIC),
        ("name = 'sortyard.release'\n__import__(name)", DYNAMIC),
        ("from importlib import import_module\nimport_module(f'sortyard.{1}')", DYNAMIC),
        ("from ... import release", DYNAMIC),  # above the top package
        ("import requests", "requests"),
    ):
        assert found in imports(source, inside) - allowed, source
    # What the kernel does import is allowed, by the same scan.
    for source in (
        "import os.path\nfrom collections.abc import Mapping",
        "from temporalio import workflow\nimport psycopg\nfrom psycopg.rows import dict_row",
        "from cryptography.hazmat.primitives import hashes",
        "from sortyard.engine import Engine\nfrom sortyard.kernel import policy",
        "import sortyard.lane.github\nfrom . import states",
    ):
        assert imports(source, inside) <= allowed, source


# What sets or cites a size rule for the kernel's lines: a line budget, count or cap, net-zero
# lines, the "counted" kernel or packages, a size rule (cap, budget, limit) or the size of the
# kernel, or a figure of lines said of the kernel in the same sentence, however the lines are
# qualified ("physical", "hand-written code"). Every alternative is about the kernel's size, so
# other limits (a result's byte budget, a log's read cap, a spend budget, a message's sizes) may
# be documented freely.
_LINES = r"\d[\d,.]*k?\s+(?:[\w-]+\s+){0,2}?lines\b"
_SIZE_RULE = r"\bsize\s+(?:rules?|caps?|budgets?|limits?)\b"
_SAME_SENTENCE = r"[^.]{0,120}?"
KERNEL_LINE_POLICY = re.compile(
    r"\bline[- ]?(?:budgets?|counts?|caps?)\b"
    r"|\bnet[- ]zero\b"
    r"|\bcounted\s+(?:lines|packages?|`?kernel\b)"
    r"|\bkernel(?:'s|`)?\s+(?:size|lines?|budget)\b"
    r"|\bsize\s+of\s+the\s+(?:hand-written\s+)?kernel\b"
    rf"|\bkernel\b{_SAME_SENTENCE}(?:{_SIZE_RULE}|{_LINES})"
    rf"|(?:{_SIZE_RULE}|{_LINES}){_SAME_SENTENCE}\bkernel\b",
    re.IGNORECASE,
)
# Directories that hold no doc of the project's own.
NOT_DOCS = frozenset({".git", "node_modules", ".venv", "build", "dist", ".pytest_cache"})


def docs() -> dict[str, str]:
    """Every Markdown file of the repository: contributor docs, decision records and their
    index, system docs."""
    return {
        str(path.relative_to(ROOT)): path.read_text(encoding="utf-8")
        for path in sorted(ROOT.rglob("*.md"))
        if not NOT_DOCS & set(path.relative_to(ROOT).parts)
    }


def delivered_briefs() -> dict[str, str]:
    """The brief each stage's Job is given, read from the ConfigMap `Launcher.launch` creates:
    a build, a fix with its round history, a full review, a verify round, a design and a
    design review."""
    from sortyard.lane.jobs import BRIEF_KEY
    from sortyard.lane.worker import DESIGN, DESIGN_OWNERS, DESIGN_REVIEW, job_name
    from tests.test_lane_worker import TENANT, world

    agents = {**AGENTS, DESIGN: ["designer"], DESIGN_REVIEW: ["design-reviewer"]}
    green: dict[str, Any] = {"head": HEAD, "checks": ["test"], "pull": 7}
    fix = {"finding": "k1", "findings": [{"key": "k1", "text": "t1"}], "head": HEAD}
    rounds = [{"outcome": "built", "finding": "k1", "head": HEAD}]
    stages: dict[str, dict[str, Any]] = {
        "build": call("ITEM-1", "building", 1),
        "fix": call("ITEM-2", "fixing", 2, detail=fix, history=rounds),
        "full review": call("ITEM-3", "reviewing", 3, detail={**green, "recorded": None}),
        "verify round": call(
            "ITEM-4", "reviewing", 4, detail={**green, "recorded": [{"key": "k1", "text": "t1"}]}
        ),
        "design": call("ITEM-5", "designing", 5, owner=DESIGN_OWNERS[DESIGN]),
        "design review": call("ITEM-6", "design-review", 6, owner=DESIGN_OWNERS[DESIGN_REVIEW]),
    }
    texts: dict[str, str] = {}
    with world(WorkerConfig(agents=agents)) as w:
        launcher = w.launcher()
        for stage, owner_call in stages.items():
            launcher.launch(owner_call)
            name = job_name(TENANT, owner_call["item"], owner_call["dispatch"])
            texts[stage] = json.loads(w.cluster.get("configmap", name)["data"][BRIEF_KEY])["text"]
    return texts


def cited(texts: dict[str, str]) -> dict[str, list[str]]:
    return {
        name: [" ".join(match.group(0).split()) for match in KERNEL_LINE_POLICY.finditer(text)]
        for name, text in texts.items()
        if KERNEL_LINE_POLICY.search(text)
    }


def test_no_brief_or_doc_sets_a_kernel_line_budget() -> None:
    """The kernel line budget is removed (SY-DEC-048): no brief a stage's Job is given, and no
    doc or decision record, sets or cites a size rule for the kernel's lines."""
    briefs = delivered_briefs()
    assert "Review the change on" in briefs["full review"]
    assert "A verify round of commit" in briefs["verify round"]
    assert "Write this item's design" in briefs["design"]
    assert "Review this item's design" in briefs["design review"]
    assert "earlier build and fix rounds" in briefs["fix"]
    found = cited({**briefs, **docs()})
    assert found == {}, "a brief or doc still sets or cites the kernel line budget"
    # The import boundary stays, in its record.
    assert set(COUNTED) == recorded_packages()
    # The record and its index row are named for the boundary, not for a size.
    titles = [
        line
        for path in ("DECISIONS.md", "docs/system/decisions.md")
        for line in (ROOT / path).read_text().splitlines()
        if (line.startswith(f"## {RECORD} ") or line.startswith(f"| [{RECORD}]"))
    ]
    assert len(titles) == 2, titles
    for line in titles:
        assert "import boundary" in line and not re.search(r"size|cap\b|budget", line), line


def test_the_check_is_about_the_kernel_lines_and_not_other_limits() -> None:
    """What the scan catches is the removed rule in its wordings; other size limits pass."""
    for removed in (
        "Line counts and size budgets are not findings (SY-DEC-026).",
        "a finding only about line counts or a size budget counts as fixed",
        "room in a line budget",
        "the kernel stays under 5,000 lines",
        "Win criterion 10 keeps the counted kernel (`engine`, `kernel`,\n"
        "  `lane`) under 5,000 lines",
        "under 5,000 lines, the hand-written kernel",
        "about 300 counted lines the budget does not have",
        "the kernel's budget (SY-DEC-026)",
        "## SY-DEC-010 — What the kernel size budget counts",
        "No item spec asks for net-zero lines.",
        "a line cap on the kernel",
        "the item workflow (counted `kernel` lines, SY-DEC-026)",
        "an API client outside the counted kernel",
        "a small change to the counted `kernel` package",
        "the day-28 verdict reports both sizes: counted kernel, and kernel plus release.",
        "The kernel must stay under 5,000 physical lines.",
        "The kernel must stay below 5000 physical source lines.",
        "The hand-written kernel is capped at 5k physical lines.",
        "Keep the kernel under 5,000 lines of code.",
        "5,000 physical lines is the most the kernel may hold.",
        "the kernel stays within 5k hand-written code lines",
        "SY-DEC-010 also set a size cap for the hand-written kernel",
        "No size of the kernel is kept.",
        "the kernel packages are at their size limit.",
        "It amended a size rule for the kernel.",
        "It lives in `sortyard.services`, not in a counted package (SY-DEC-010).",
        "outside the counted packages",
    ):
        assert KERNEL_LINE_POLICY.search(removed), removed
    for other in (
        "the result is cut until it is under `RESULT_BUDGET` (2900) bytes, the termination "
        "message's size budget",
        "a read cap far past the store's, and a time budget per pass",
        "a spent budget pauses dispatch",
        "the gzip size budget of the console bundle",
        "The kernel imports nothing of it; the import boundary holds both.",
        "a kernel package may import only the standard library",
        "The worker documents both sizes of its termination message, before and after truncation.",
        "The worker logs both sizes of the result: before and after it is cut.",
        "Both sizes of the termination message are recorded.",
        "the pod's two sizes, requested and used, are reported",
        "the termination message's size limit is 4096 bytes",
        "an epoch of any size passed on for the kernel to bound",
        "One process for the four services is the size this kernel needs today.",
        "about 300 template lines and a 100-line script",
    ):
        assert not KERNEL_LINE_POLICY.search(other), other
