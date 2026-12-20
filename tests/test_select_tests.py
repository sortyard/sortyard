"""Acceptance: a pull request runs the tests of what it changed, or the whole suite when what
changed cannot be traced to tests (owner intent I150, scripts/ci/select_tests.py).

Each case builds a small repository in a temporary directory (a package under src/, tests under
tests/, a pyproject with console scripts and an entry-point group), commits a base, commits a
change on top, and runs the selector on the two commits, as CI does.
"""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import re
import subprocess
import sys
from types import ModuleType

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "ci" / "select_tests.py"


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("select_tests", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


selector = load()

PYPROJECT = """\
[project]
name = "sortyard"

[project.scripts]
sortyard-api = "sortyard.services.api:main"

[project.entry-points."sortyard.notify_channels"]
email = "sortyard.notify.adapters.email:EmailChannel"
"""

TREE = {
    "pyproject.toml": PYPROJECT,
    "README.md": "readme\n",
    "docs/guide.md": "guide\n",
    "console/src/app.ts": "export {}\n",
    "src/sortyard/__init__.py": "",
    "src/sortyard/util.py": "VALUE = 1\n",
    "src/sortyard/lane/__init__.py": "",
    "src/sortyard/lane/github.py": "from sortyard import util\n",
    "src/sortyard/lane/retry.py": "from . import github\n",
    "src/sortyard/lane/table.toml": "x = 1\n",
    "src/sortyard/services/__init__.py": "",
    "src/sortyard/services/api.py": "def main() -> None: ...\n",
    "src/sortyard/notify/__init__.py": "",
    "src/sortyard/notify/loader.py": 'GROUP = "sortyard.notify_channels"\n',
    "src/sortyard/notify/adapters/__init__.py": "",
    "src/sortyard/notify/adapters/email.py": "class EmailChannel: ...\n",
    "src/sortyard/kernel/__init__.py": "",
    "src/sortyard/kernel/item.py": "",
    "charts/sortyard/values.yaml": "a: 1\n",
    "charts/sortyard/migrations/0001_init.sql": "select 1;\n",
    "spec/item.schema.json": "{}\n",
    "spec/test_schemas.py": "def test_x() -> None: ...\n",
    "tests/__init__.py": "",
    "tests/conftest.py": "",
    "tests/fake_github.py": "from sortyard.lane import github\n",
    "tests/fixtures/data.json": "{}\n",
    "tests/test_util.py": "from sortyard.util import VALUE\n",
    "tests/test_github.py": "from tests.fake_github import github\n",
    "tests/test_retry.py": "import sortyard.lane.retry\n",
    "tests/test_patch.py": 'TARGET = "sortyard.services.api.main"\n',
    "tests/test_cli.py": 'ARGV = ["sortyard-api", "--help"]\n',
    "tests/test_channels.py": "from sortyard.notify import loader\n",
    "tests/test_chart.py": 'CHART = ROOT / "charts" / "sortyard"\n',
    "tests/test_docs.py": 'DOCS = sorted(ROOT.glob("docs/*.md"))\n',
    "tests/test_plain.py": "def test_x() -> None: ...\n",
    "tests/sub/test_nested.py": "from sortyard.lane import retry\n",
}


def git(repo: pathlib.Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: pathlib.Path) -> pathlib.Path:
    for path, text in TREE.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "config", "user.email", "ci@example.invalid")
    git(tmp_path, "config", "user.name", "ci")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path


def change(repo: pathlib.Path, edits: dict[str, str | None]) -> dict[str, object]:
    """Commits these edits (None deletes) on the base and selects for base...HEAD."""
    for path, text in edits.items():
        target = repo / path
        if text is None:
            target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "change")
    changed = selector.changed_files("HEAD~1", "HEAD", cwd=repo)
    files = git(repo, "ls-files").splitlines()
    selection: dict[str, object] = selector.select(changed, repo, files)
    return selection


def selected(selection: dict[str, object]) -> list[str]:
    tests = selection["tests"]
    assert isinstance(tests, list)
    return sorted(str(t) for t in tests)


EVERY_TEST = sorted(path for path in TREE if selector.is_test_file(path))


def test_a_changed_module_selects_the_tests_that_import_it_directly_or_through_others(
    repo: pathlib.Path,
) -> None:
    selection = change(repo, {"src/sortyard/lane/github.py": "from sortyard import util\nX = 2\n"})
    assert selection["mode"] == "some"
    # test_github through the helper tests/fake_github.py; test_retry and the nested test
    # through sortyard.lane.retry's relative import of github.
    assert selected(selection) == [
        "tests/sub/test_nested.py",
        "tests/test_github.py",
        "tests/test_retry.py",
    ]


def test_a_module_everything_reaches_selects_every_test_that_reaches_it(
    repo: pathlib.Path,
) -> None:
    selection = change(repo, {"src/sortyard/util.py": "VALUE = 2\n"})
    assert selected(selection) == [
        "tests/sub/test_nested.py",
        "tests/test_github.py",
        "tests/test_retry.py",
        "tests/test_util.py",
    ]


def test_a_changed_test_file_selects_itself(repo: pathlib.Path) -> None:
    selection = change(repo, {"tests/test_plain.py": "def test_y() -> None: ...\n"})
    assert selected(selection) == ["tests/test_plain.py"]


def test_a_new_test_file_selects_itself(repo: pathlib.Path) -> None:
    selection = change(repo, {"tests/test_new.py": "def test_z() -> None: ...\n"})
    assert selected(selection) == ["tests/test_new.py"]


@pytest.mark.parametrize("path", ["src/sortyard/lane/github.py", "tests/fake_github.py"])
def test_a_deleted_module_runs_the_full_suite(repo: pathlib.Path, path: str) -> None:
    """The head no longer has the module, so its importers' edges to it are gone with it."""
    selection = change(repo, {path: None})
    assert selection["mode"] == "all"
    assert f"{path} was deleted" == selection["reason"]
    assert selected(selection) == EVERY_TEST


def test_paths_git_would_quote_are_read_as_they_are(repo: pathlib.Path) -> None:
    """Paths are read NUL-separated (-z): a non-ASCII test data path keeps its tests/ prefix."""
    selection = change(repo, {"tests/fixtures/caf\u00e9.json": "{}\n"})
    assert selection["mode"] == "all"
    assert selection["reason"] == "tests/fixtures/caf\u00e9.json is test data"


def test_a_dotted_name_in_the_source_and_a_console_script_count_as_imports(
    repo: pathlib.Path,
) -> None:
    selection = change(repo, {"src/sortyard/services/api.py": "def main() -> int: return 0\n"})
    assert selected(selection) == ["tests/test_cli.py", "tests/test_patch.py"]


def test_an_entry_point_target_is_reached_through_the_module_that_names_its_group(
    repo: pathlib.Path,
) -> None:
    email = "src/sortyard/notify/adapters/email.py"
    selection = change(repo, {email: "class EmailChannel:\n    x = 1\n"})
    assert selected(selection) == ["tests/test_channels.py"]


def test_package_data_stands_for_every_module_of_its_directory(repo: pathlib.Path) -> None:
    selection = change(repo, {"src/sortyard/lane/table.toml": "x = 2\n"})
    assert selected(selection) == [
        "tests/sub/test_nested.py",
        "tests/test_github.py",
        "tests/test_retry.py",
    ]


def test_a_file_outside_the_packages_selects_the_tests_that_name_its_top_level_path(
    repo: pathlib.Path,
) -> None:
    assert selected(change(repo, {"charts/sortyard/values.yaml": "a: 2\n"})) == [
        "tests/test_chart.py"
    ]


def test_docs_select_the_tests_that_read_them_and_nothing_else(repo: pathlib.Path) -> None:
    assert selected(change(repo, {"docs/guide.md": "guide, again\n"})) == ["tests/test_docs.py"]


def test_a_change_no_test_depends_on_selects_none(repo: pathlib.Path) -> None:
    selection = change(repo, {"README.md": "readme, again\n", "spec/test_schemas.py": "\n"})
    assert selection["mode"] == "none"
    assert selected(selection) == []


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/ci.yml",
        "scripts/ci/select_tests.py",
        "pyproject.toml",
        "tests/conftest.py",
        "src/sortyard/conftest.py",
        "tests/fixtures/data.json",
        "src/sortyard/kernel/item.py",
        "charts/sortyard/migrations/0002_more.sql",
        "spec/item.schema.json",
    ],
)
def test_what_cannot_be_traced_runs_the_full_suite(repo: pathlib.Path, path: str) -> None:
    text = (repo / path).read_text() + "\n" if (repo / path).exists() else "x\n"
    if path == "pyproject.toml":
        text = PYPROJECT + "\n# changed\n"
    selection = change(repo, {path: text, "src/sortyard/util.py": "VALUE = 3\n"})
    assert selection["mode"] == "all"
    assert path in str(selection["reason"])
    assert selected(selection) == EVERY_TEST


def test_a_python_file_that_does_not_parse_runs_the_full_suite(repo: pathlib.Path) -> None:
    selection = change(repo, {"src/sortyard/lane/github.py": "def broken(:\n"})
    assert selection["mode"] == "all"
    assert "does not parse" in str(selection["reason"])


def test_one_job_per_40_files_and_at_most_four() -> None:
    files = [f"tests/test_{i:03}.py" for i in range(200)]
    assert selector.shard_count([]) == 0
    assert selector.shard_count(files[:1]) == 1
    assert selector.shard_count(files[:40]) == 1
    assert selector.shard_count(files[:41]) == 2
    assert selector.shard_count(files) == selector.MAX_SHARDS == 4


def test_every_test_runs_in_exactly_one_shard() -> None:
    ids = [f"tests/test_x.py::test_{i}[{p}]" for i in range(300) for p in ("a", "b")]
    for n in (1, 2, 3, 4):
        owners = [[k for k in range(1, n + 1) if selector.in_shard(i, k, n)] for i in ids]
        assert all(len(owner) == 1 for owner in owners), n
        sizes = [sum(owner == [k] for owner in owners) for k in range(1, n + 1)]
        assert min(sizes) > len(ids) / n * 0.8, (n, sizes)


SHARDED = """\
import pytest


@pytest.mark.parametrize("i", range(30))
def test_n(i: int) -> None:
    print(f"RAN {i}")
"""


def run_shard(tmp: pathlib.Path, shard: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONPATH": str(SCRIPT.parent), selector.SHARD_ENV: shard}
    argv = [sys.executable, "-m", "pytest", "-p", "select_tests", "-p", "no:cacheprovider"]
    return subprocess.run(
        [*argv, "-q", "-s", "test_sharded.py"],
        cwd=tmp,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_plugin_runs_each_shards_tests_and_deselects_the_rest(tmp_path: pathlib.Path) -> None:
    """As each CI job runs it: every selected file, `-p select_tests`, SORTYARD_TEST_SHARD=K/N."""
    (tmp_path / "test_sharded.py").write_text(SHARDED)
    ran: list[int] = []
    for k in (1, 2, 3):
        done = run_shard(tmp_path, f"{k}/3")
        assert done.returncode == 0, done.stdout + done.stderr
        mine = [int(found) for found in re.findall(r"RAN (\d+)", done.stdout)]
        assert mine and f"{30 - len(mine)} deselected" in done.stdout
        ran += mine
    assert sorted(ran) == list(range(30))
    refused = run_shard(tmp_path, "4/3")
    assert refused.returncode != 0 and selector.SHARD_ENV in refused.stdout + refused.stderr


def run_script(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args], cwd=ROOT, capture_output=True, text=True, check=False
    )


def test_the_script_on_this_repository_selects_the_whole_suite_for_a_change_to_itself() -> None:
    """The selector judging a change to itself (or to the workflow) never narrows it."""
    files = git(ROOT, "ls-files").splitlines()
    selection = selector.select(["scripts/ci/select_tests.py"], ROOT, files)
    assert selection["mode"] == "all"
    assert "tests/test_select_tests.py" in selected(selection)


def test_the_script_on_this_repository_traces_the_github_adapter_to_its_tests() -> None:
    files = git(ROOT, "ls-files").splitlines()
    selection = selector.select(["src/sortyard/lane/github.py"], ROOT, files)
    assert selection["mode"] == "some"
    chosen = selected(selection)
    assert "tests/test_lane_github.py" in chosen and "tests/test_red_main.py" in chosen
    assert len(chosen) < len([p for p in files if selector.is_test_file(p)])


def test_the_command_line_gives_a_summary_and_each_shard() -> None:
    head = git(ROOT, "rev-parse", "HEAD")
    said = run_script(head, head, "--summary")
    assert said.returncode == 0, said.stderr
    summary = json.loads(said.stdout)
    assert summary["mode"] == "none" and summary["count"] == 0 and summary["shards"] == []
    wrong = run_script(head, head, "--shard", "1/3")
    assert wrong.returncode == 2 and "0 shards" in wrong.stderr
    assert run_script(head).returncode == 2
