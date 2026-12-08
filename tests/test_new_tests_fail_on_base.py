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
    done = subprocess.run(
        [sys.executable, str(SCRIPT), base],
        cwd=repo,
        env={"PATH": "/usr/bin:/bin", **SAFE, "HOME": str(repo)},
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
    assert "tests/test_again.py passes on the base" in said and "proves nothing" in said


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
    assert status == 0 and "touches no code" in said, said
