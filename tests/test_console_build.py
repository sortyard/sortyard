"""With console/ changed, rebuild it and compare (SY-DEC-023). scripts/console-ci.sh decides
whether console/ or static/ differ from the base and returns at once when they do not. Where
npm is missing the test is skipped, except under CI=true, where it fails."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def test_console_rebuilds_to_the_committed_bundle() -> None:
    if shutil.which("npm") is None or shutil.which("node") is None:
        if os.environ.get("CI") == "true":
            pytest.fail("node/npm are missing and CI=true: the console build cannot be checked")
        pytest.skip("node/npm are not installed; the console build is not checked")
    done = subprocess.run(
        ["bash", str(ROOT / "scripts" / "console-ci.sh")],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-3000:]
