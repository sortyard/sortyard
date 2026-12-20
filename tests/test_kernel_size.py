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
import pathlib
import re
import sys
import tomllib
from typing import Any

from sortyard.lane.worker import REVIEW, Work, WorkerConfig, brief
from tests.kernel_db import SPEC
from tests.test_lane_worker import AGENTS, HEAD, call
from tests.worker_harness import LANE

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


# Phrases that set or cite a line budget for the kernel.
BUDGET_WORDS = re.compile(r"line budget|size budget|kernel size|line counts?\b|net-zero", re.I)
# The briefs' and contributors' docs. The decision records (DECISIONS.md and its index) keep the
# history of the budget and of its removal, as every record does.
DOCS = ("AGENTS.md", "CLAUDE.md", "CONTRIBUTING.md", "DESIGN.md", "README.md")


def review_briefs() -> dict[str, str]:
    """The texts of a full review's brief and a verify round's, as the worker gives them."""
    green: dict[str, Any] = {"head": HEAD, "checks": ["test"], "pull": 7}
    rounds = {"full review": None, "verify round": [{"key": "k1", "text": "t1"}]}
    return {
        name: brief(
            REVIEW,
            Work(LANE, "walwarden/app", SPEC),
            call("ITEM-1", "reviewing", 1, detail={**green, "recorded": recorded}),
            WorkerConfig(agents=AGENTS),
        )["text"]
        for name, recorded in rounds.items()
    }


def test_no_brief_or_doc_sets_a_kernel_line_budget() -> None:
    """The kernel line budget is removed (SY-DEC-048): a reviewer is told nothing about line
    counts, and no contributor doc names a budget or a size figure for the kernel."""
    texts = review_briefs()
    assert "A verify round of commit" in texts["verify round"]
    assert "Review the change on" in texts["full review"]
    texts |= {doc: (ROOT / doc).read_text() for doc in DOCS if (ROOT / doc).is_file()}
    cited = {name: BUDGET_WORDS.findall(text) for name, text in texts.items()}
    assert {name: found for name, found in cited.items() if found} == {}
