"""mypy accepts flakes.py and lane/worker.py under the repository's own mypy settings.

Main went red after #414: mypy 2.5.0 (what `mypy>=1.10` installs today) rejected a flake record
returned as Any and lane secret lists typed as objects. CI's Typecheck step failed for every pull
request, whatever it changed. This keeps those two modules clean under the installed mypy.
"""

from __future__ import annotations

import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_mypy_accepts_flakes_and_lane_worker() -> None:
    done = subprocess.run(
        [sys.executable, "-m", "mypy", "src/sortyard/flakes.py", "src/sortyard/lane/worker.py"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
