"""sy-harness-adapters: a harness command checked against the agent command contract through
the real `sortyard-worker clone|agent|push` (sortyard.harness.conformance), and the CLI's report
and exit status (Cases 1, 2, 5 and 6)."""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
from typing import Any

import pytest

from sortyard import harness
from sortyard.harness import conformance

FAKE = pathlib.Path(__file__).parent / "fake_harness.py"


def fake(*args: str) -> list[str]:
    return [sys.executable, str(FAKE), *args]


def cli(tmp_path: pathlib.Path, scenario: str, *args: str) -> tuple[int, dict[str, Any]]:
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "sortyard.harness.conformance",
            "--scenario",
            scenario,
            "--root",
            str(tmp_path / "cli"),
            "--",
            *fake(*args),
        ],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    return done.returncode, json.loads(done.stdout)


# --- CASE 1: done -------------------------------------------------------------------------


def test_a_committing_harness_conforms_in_scenario_done(tmp_path: pathlib.Path) -> None:
    report = conformance.run(fake("--commit", "made.txt"), "done", tmp_path / "run")
    result = report["result"]
    assert report["breaches"] == []
    assert result["outcome"] == "built" and report["push_exit"] == 0
    assert report["remote_before"] is None
    assert result["head"] == report["harness_head"] == report["remote_after"] != report["start"]


def test_the_cli_prints_the_report_and_exits_0_without_a_breach(tmp_path: pathlib.Path) -> None:
    code, report = cli(tmp_path, "done", "--commit", "made.txt")
    assert code == 0 and report["breaches"] == []
    assert report["result"]["outcome"] == "built"


def test_the_harness_never_holds_the_evidence_descriptor(tmp_path: pathlib.Path) -> None:
    seen = tmp_path / "fds.json"
    report = conformance.run(
        fake("--fds", str(seen), "--commit", "made.txt"), "done", tmp_path / "run"
    )
    assert report["breaches"] == []
    held = json.loads(seen.read_text())
    assert held == {"fds": held["fds"], "named": False}
    assert report["evidence"]["status"] == harness.DONE


# --- CASE 2: no-change --------------------------------------------------------------------


def test_a_harness_committing_nothing_conforms_in_scenario_no_change(
    tmp_path: pathlib.Path,
) -> None:
    report = conformance.run(fake(), "no-change", tmp_path / "run")
    assert report["breaches"] == []
    assert report["result"]["outcome"] == "no-change"
    assert report["result"]["head"] == report["start"]
    assert report["remote_after"] is report["remote_before"] is None


def test_committing_nothing_in_scenario_done_is_a_breach(tmp_path: pathlib.Path) -> None:
    code, report = cli(tmp_path, "done")
    assert code == 1 and report["result"]["outcome"] == "no-change"
    assert any("not built" in breach for breach in report["breaches"])


# --- CASE 5: capacity ---------------------------------------------------------------------


def test_a_capacity_exit_with_its_line_conforms(tmp_path: pathlib.Path) -> None:
    line = json.dumps({"capacity": {"reset": "2026-12-16T09:30:00+02:00"}})
    report = conformance.run(fake("--say", line, "--exit", "75"), "capacity", tmp_path / "run")
    assert report["breaches"] == []
    assert report["result"]["outcome"] == "capacity" and report["push_exit"] == 0
    assert report["result"]["reset"] == "2026-12-16T07:30:00+00:00"
    assert report["result"]["head"] == report["start"]
    assert report["remote_after"] is None


def test_a_capacity_exit_without_its_line_is_a_breach_and_failed(tmp_path: pathlib.Path) -> None:
    code, report = cli(tmp_path, "capacity", "--exit", "75")
    assert code == 1
    assert report["result"]["outcome"] == "failed" and report["push_exit"] == 1
    assert any("no capacity line" in breach for breach in report["breaches"])
    assert report["remote_after"] is None


# --- CASE 6: stats ------------------------------------------------------------------------


def test_contract_stats_are_carried_in_the_result(tmp_path: pathlib.Path) -> None:
    stats = json.dumps({"turns": 7, "input_tokens": 1200, "cmd_git_calls": 3})
    report = conformance.run(fake("--stats", stats, "--commit", "a.txt"), "stats", tmp_path / "r")
    assert report["breaches"] == []
    assert report["evidence"]["stats"] == "read"
    carried = report["result"]["stats"]
    assert {k: carried[k] for k in ("turns", "input_tokens", "cmd_git_calls")} == json.loads(stats)


def test_an_unknown_name_or_a_bad_value_is_a_breach_naming_it(tmp_path: pathlib.Path) -> None:
    stats = json.dumps({"turns": 7, "mood": 3, "tool_calls": 2.5, "output_tokens": "9"})
    code, report = cli(tmp_path, "stats", "--stats", stats)
    assert code == 1
    breaches = " | ".join(report["breaches"])
    for name in ("mood", "tool_calls", "output_tokens"):
        assert f"stats field {name} " in breaches
        assert name not in report["result"]["stats"]
    assert report["result"]["stats"]["turns"] == 7
    assert "2.5" not in json.dumps(report["breaches"])  # names only, never the values
    assert set(harness.STATS) >= set(report["result"]["stats"])


def test_valid_stats_on_a_failed_push_still_give_a_failed_result(tmp_path: pathlib.Path) -> None:
    stats = json.dumps({"turns": 4})
    refuse = {"pre-receive": "#!/bin/sh\necho refused >&2\nexit 1\n"}
    report = conformance.run(
        fake("--stats", stats, "--commit", "a.txt"), "stats", tmp_path / "run", hooks=refuse
    )
    assert report["evidence"]["status"] == harness.DONE
    assert report["evidence"]["accepted"] == {"turns": 4}
    assert report["result"]["outcome"] == "failed" and report["push_exit"] == 1
    assert report["result"]["stats"]["turns"] == 4
    assert report["remote_after"] is report["remote_before"] is None
    assert any("the result is failed" in breach for breach in report["breaches"])


def test_an_unknown_scenario_is_refused(tmp_path: pathlib.Path) -> None:
    with pytest.raises(ValueError):
        conformance.run(fake(), "stop", tmp_path / "run")


def test_the_contract_terms() -> None:
    assert (harness.DONE, harness.FAILED, harness.USAGE) == ("0", "1", "2")
    assert (harness.CAPACITY, harness.LIMIT) == ("75", "124")
    from sortyard.kernel import trace_ids

    assert harness.STATS is trace_ids.STATS
    from sortyard.services import worker

    assert worker.CAPACITY_STATUS is harness.CAPACITY and worker.LIMIT_STATUS is harness.LIMIT
