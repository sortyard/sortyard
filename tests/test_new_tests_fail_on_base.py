"""The CI guard of owner intent I123: a change to code brings a test that fails on the base.

Each case is a real git repository with a small package, judged by the real script
(scripts/ci/new_tests_fail_on_base.py) against its base commit.
"""

from __future__ import annotations

import pathlib
import subprocess
import sys

SCRIPT = (
    pathlib.Path(__file__).resolve().parent.parent / "scripts" / "ci" / "new_tests_fail_on_base.py"
)
SAFE = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}


# The small package each case is: installed by the guard into a virtual environment of its own.
PYPROJECT = """[project]
name = "app"
version = "0"
[project.optional-dependencies]
dev = ["pytest", "pytest-xdist"]
[tool.setuptools.packages.find]
where = ["src"]
"""


def git(repo: pathlib.Path, *args: str) -> str:
    env = {"PATH": "/usr/bin:/bin", **SAFE, "HOME": str(repo)}
    who = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "init.defaultBranch=main"]
    done = subprocess.run(
        ["git", *who, *args], cwd=repo, env=env, check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def write(repo: pathlib.Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def repo_with_base(tmp_path: pathlib.Path) -> tuple[pathlib.Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-q")
    write(
        repo,
        {
            "pyproject.toml": PYPROJECT,
            "src/app/__init__.py": "",
            "src/app/greet.py": "def greet(name):\n    return 'hi ' + name\n",
            "tests/test_greet.py": "from app.greet import greet\n\n\ndef test_hi():\n"
            "    assert greet('a') == 'hi a'\n",
        },
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    return repo, git(repo, "rev-parse", "HEAD")


def judge(repo: pathlib.Path, base: str) -> tuple[int, str]:
    path = f"{pathlib.Path(sys.executable).parent}:/usr/bin:/bin"
    done = subprocess.run(
        [sys.executable, str(SCRIPT), base],
        cwd=repo,
        env={"PATH": path, **SAFE, "HOME": str(repo)},
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    return done.returncode, done.stdout + done.stderr


def change(repo: pathlib.Path, files: dict[str, str]) -> None:
    write(repo, files)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "change")


def test_a_new_feature_with_a_test_that_fails_on_the_base_passes(tmp_path: pathlib.Path) -> None:
    repo, base = repo_with_base(tmp_path)
    change(
        repo,
        {
            "src/app/greet.py": "def greet(name):\n    return 'hi ' + name\n\n\n"
            "def bye(name):\n    return 'bye ' + name\n",
            "tests/test_bye.py": "from app.greet import bye\n\n\ndef test_bye():\n"
            "    assert bye('a') == 'bye a'\n",
        },
    )
    status, said = judge(repo, base)
    assert status == 0, said
    assert "tests/test_bye.py fails on the base" in said


def test_a_test_that_passes_on_the_base_proves_nothing(tmp_path: pathlib.Path) -> None:
    repo, base = repo_with_base(tmp_path)
    change(
        repo,
        {
            "src/app/greet.py": "def greet(name):\n    return 'hi ' + name  # reworded\n",
            "tests/test_again.py": "from app.greet import greet\n\n\ndef test_again():\n"
            "    assert greet('b') == 'hi b'\n",
        },
    )
    status, said = judge(repo, base)
    assert status == 1, said
    assert "tests/test_again.py passes on the base" in said and "nothing proves it" in said


def test_an_adapted_test_may_pass_beside_one_that_fails_on_the_base(
    tmp_path: pathlib.Path,
) -> None:
    """A change that adapts an existing test (it still passes on the base) and adds its acceptance
    test (it fails there) passes: one failing file is the proof, the adapted one is named."""
    repo, base = repo_with_base(tmp_path)
    change(
        repo,
        {
            "src/app/greet.py": "def greet(name):\n    return 'hi ' + name\n\n\n"
            "def bye(name):\n    return 'bye ' + name\n",
            "tests/test_greet.py": "from app.greet import greet\n\n\ndef test_hi():\n"
            "    assert greet('z') == 'hi z'\n",
            "tests/test_bye.py": "from app.greet import bye\n\n\ndef test_bye():\n"
            "    assert bye('a') == 'bye a'\n",
        },
    )
    status, said = judge(repo, base)
    assert status == 0, said
    assert "tests/test_greet.py passes on the base" in said and "adapted, not proof" in said
    assert "tests/test_bye.py fails on the base" in said


def test_a_test_file_that_collects_nothing_on_the_base_proves_nothing(
    tmp_path: pathlib.Path,
) -> None:
    repo, base = repo_with_base(tmp_path)
    change(
        repo,
        {
            "src/app/greet.py": "def greet(name):\n    return 'hey ' + name\n",
            "tests/test_empty.py": "VALUE = 1\n",
        },
    )
    status, said = judge(repo, base)
    assert status == 1 and "gives no failure (exit 5)" in said, said


def test_a_parallel_runner_that_breaks_down_proves_nothing(tmp_path: pathlib.Path) -> None:
    repo, base = repo_with_base(tmp_path)
    change(
        repo,
        {
            "src/app/greet.py": "def greet(name):\n    return 'hey ' + name\n",
            "tests/test_crash.py": "import os\n\n\ndef test_a():\n    os.abort()\n",
        },
    )
    status, said = judge(repo, base)
    assert status == 1 and "gives no failure (exit 1)" in said, said


def test_a_deletion_of_code_is_held_and_a_contract_stays_the_bases(tmp_path: pathlib.Path) -> None:
    """Deleting shipped code is touching it; and what is copied into the base is test files
    and support only, never a contract the test reads."""
    repo, base = repo_with_base(tmp_path)
    write(repo, {"spec/contract.json": '{"v": 1}\n'})
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "contract")
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "rm", "-q", "src/app/greet.py")
    change(
        repo,
        {
            "spec/contract.json": '{"v": 2}\n',
            "tests/test_contract.py": "import json, pathlib\n\n\ndef test_v2():\n"
            "    assert json.loads(pathlib.Path('spec/contract.json').read_text())['v'] == 2\n",
        },
    )
    status, said = judge(repo, base)
    assert status == 0, said  # the base's contract is v1: the test fails there, as it must
    assert "tests/test_contract.py fails on the base" in said


def test_code_changed_with_no_test_fails_and_a_change_of_no_code_is_not_held(
    tmp_path: pathlib.Path,
) -> None:
    repo, base = repo_with_base(tmp_path)
    change(repo, {"src/app/greet.py": "def greet(name):\n    return 'hello ' + name\n"})
    status, said = judge(repo, base)
    assert status == 1 and "no test file" in said, said
    repo2, base2 = repo_with_base(tmp_path / "docs")
    change(repo2, {"README.md": "words\n"})
    status, said = judge(repo2, base2)
    assert status == 0 and "touches no shipped code" in said, said


def test_a_change_of_console_tests_alone_is_not_held_and_console_code_is(
    tmp_path: pathlib.Path,
) -> None:
    """Tests alone are not held, wherever the test file lives: a change of only a console Vitest
    file (console/src/**/*.test.tsx) touches no shipped code, though console/ holds code (seen on
    sortyard#314, 12-09: a strengthened chart test was held and could not pass). A change of
    console code is still held."""
    repo, base = repo_with_base(tmp_path)
    change(repo, {"console/src/views/runtime.test.tsx": "it('draws', () => {});\n"})
    status, said = judge(repo, base)
    assert status == 0 and "touches no shipped code" in said, said
    repo2, base2 = repo_with_base(tmp_path / "code")
    change(repo2, {"console/src/views/runtime.ts": "export const x = 1;\n"})
    status, said = judge(repo2, base2)
    assert status == 1 and "no test file" in said, said
    # A shipped console file renamed to a test path is code removed: held, not exempt.
    repo3, base3 = repo_with_base(tmp_path / "rename")
    change(repo3, {"console/src/views/shown.ts": "export const shown = 1;\n"})
    base3 = git(repo3, "rev-parse", "HEAD")
    git(repo3, "mv", "console/src/views/shown.ts", "console/src/views/shown.test.ts")
    git(repo3, "commit", "-qm", "rename")
    status, said = judge(repo3, base3)
    assert status == 1 and "touches no shipped code" not in said, said


def test_a_vitest_run_counts_only_a_test_that_failed_or_a_file_that_would_not_load(
    tmp_path: pathlib.Path,
) -> None:
    """Vitest exits 1 for an empty file too: the guard reads its JSON report (shapes as Vitest
    5.1.2 writes them) and takes only a failed test, or a suite that failed to load."""
    import importlib.util
    import json

    spec = importlib.util.spec_from_file_location("guard", SCRIPT)
    assert spec and spec.loader
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    report = tmp_path / "r.json"

    def reads(results: dict[str, object]) -> bool:
        report.write_text(json.dumps(results))
        return bool(guard.vitest_failed(report))

    assert reads({"numFailedTests": 1, "testResults": [{"status": "failed", "message": ""}]})
    load = {"status": "failed", "message": "Failed to load url ./missing"}
    assert reads({"numFailedTests": 0, "testResults": [load]})
    empty = {"status": "failed", "message": "No test suite found in file /x/empty.test.ts"}
    assert not reads({"numFailedTests": 0, "testResults": [empty]})
    assert not reads({"numFailedTests": 0, "testResults": [{"status": "passed", "message": ""}]})
    report.unlink()
    assert not guard.vitest_failed(report)
