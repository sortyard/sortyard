"""sy-harness-adapters: a harness command checked against the agent command contract through
the real `sortyard-worker clone|agent|push` (sortyard.harness.conformance), and the CLI's report
and exit status (Cases 1, 2, 5 and 6)."""

from __future__ import annotations

import json
import os
import pathlib
import socket
import subprocess
import sys
from typing import Any

import pytest

from sortyard import harness
from sortyard.harness import conformance
from tests.pg import requires_postgres

FAKE = pathlib.Path(__file__).parent / "fake_harness.py"


def fake(*args: str) -> list[str]:
    return [sys.executable, str(FAKE), *args]


def cli(
    tmp_path: pathlib.Path, scenario: str, *args: str, root: str = "", cwd: str | None = None
) -> tuple[int, dict[str, Any]]:
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "sortyard.harness.conformance",
            "--scenario",
            scenario,
            "--root",
            root or str(tmp_path / "cli"),
            "--",
            *fake(*args),
        ],
        capture_output=True,
        text=True,
        cwd=cwd,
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


def test_the_model_names_are_carried_and_anything_else_there_is_a_breach(
    tmp_path: pathlib.Path,
) -> None:
    code, report = cli(
        tmp_path / "a", "stats", "--stats", '{"turns": 3, "models": ["b", "a", "b"]}'
    )
    assert code == 0, report["breaches"]
    assert report["result"]["stats"]["models"] == ["a", "b"]
    for n, bad in enumerate(("opus", [], ["a", 1], ["x" * harness.MODELS_LIMIT])):
        stats = json.dumps({"turns": 3, "models": bad})
        code, report = cli(tmp_path / f"b{n}", "stats", "--stats", stats)
        assert code == 1 and report["result"]["stats"]["turns"] == 3
        assert "models" not in report["result"]["stats"]
        assert "stats field models is not a list of names" in " | ".join(report["breaches"])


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


def test_the_contract_states_the_credential_check_and_push_eligibility() -> None:
    assert "credential check" in harness.STATUSES[harness.DONE]
    assert "if Git" in harness.STATUSES[harness.DONE]
    assert "eligible" in harness.STATUSES[harness.LIMIT]
    assert "credential check" in (harness.__doc__ or "")


# --- the run stays inside its disposable repositories -------------------------------------


def _git(*args: str, cwd: pathlib.Path) -> str:
    """Git in `cwd` alone: no `GIT_*` override this process inherits (an index, a repository, a
    work tree, objects) reaches it, so the fixture never writes the caller's repository."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def test_the_fixtures_git_never_reaches_the_callers_index_or_repository(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "index").write_bytes(b"the caller's index")
    monkeypatch.setenv("GIT_INDEX_FILE", str(outside / "index"))
    monkeypatch.setenv("GIT_DIR", str(outside / "gitdir"))
    monkeypatch.setenv("GIT_WORK_TREE", str(outside))
    monkeypatch.setenv("GIT_OBJECT_DIRECTORY", str(outside / "objects"))
    repo = tmp_path / "fixture"
    repo.mkdir()
    _git("init", "--quiet", ".", cwd=repo)
    (repo / "staged.txt").write_text("fixture\n")
    _git("add", "staged.txt", cwd=repo)
    assert (outside / "index").read_bytes() == b"the caller's index"
    assert sorted(p.name for p in outside.iterdir()) == ["index"]
    assert _git("diff", "--cached", "--name-only", cwd=repo).split() == ["staged.txt"]


@pytest.mark.parametrize(
    "overrides", ["GIT_INDEX_FILE", "GIT_DIR", "GIT_WORK_TREE", "GIT_OBJECT_DIRECTORY"]
)
def test_the_callers_git_overrides_never_reach_its_repository(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, overrides: str
) -> None:
    caller = tmp_path / "caller"
    caller.mkdir()
    _git("init", "--quiet", ".", cwd=caller)
    (caller / "staged.txt").write_text("the caller's staged work\n")
    _git("add", "staged.txt", cwd=caller)
    index = (caller / ".git" / "index").read_bytes()
    objects = sorted(p.name for p in (caller / ".git" / "objects").rglob("*"))
    values = {
        "GIT_INDEX_FILE": str(caller / ".git" / "index"),
        "GIT_DIR": str(caller / ".git"),
        "GIT_WORK_TREE": str(caller),
        "GIT_OBJECT_DIRECTORY": str(caller / ".git" / "objects"),
    }
    monkeypatch.setenv(overrides, values[overrides])
    report = conformance.run(fake("--commit", "made.txt"), "done", tmp_path / "run")
    assert report["breaches"] == []
    assert (caller / ".git" / "index").read_bytes() == index
    assert sorted(p.name for p in (caller / ".git" / "objects").rglob("*")) == objects
    monkeypatch.delenv(overrides)
    assert _git("diff", "--cached", "--name-only", cwd=caller).split() == ["staged.txt"]


# --- the judge reconciles the outcome with the evidence -----------------------------------


def _seen(**changes: Any) -> dict[str, Any]:
    return {
        "push_exit": 0,
        "start": "a" * 40,
        "harness_head": "a" * 40,
        "remote_before": None,
        "remote_after": None,
        **changes,
    }


def test_a_capacity_exit_reported_no_change_is_a_breach() -> None:
    line = json.dumps({"capacity": {"reset": "2026-12-16T09:30:00+02:00"}})
    evidence = {"status": harness.CAPACITY, "last_line": line, "stats": "absent"}
    breaches: list[str] = []
    result = {"outcome": "no-change", "head": "a" * 40}
    conformance._judge("capacity", evidence, result, _seen(), breaches)
    assert any("where the evidence gives capacity" in breach for breach in breaches)


def test_no_change_after_a_harness_commit_is_a_breach() -> None:
    evidence = {"status": harness.DONE, "last_line": "", "stats": "absent"}
    for scenario in ("done", "no-change"):
        breaches: list[str] = []
        result = {"outcome": "no-change", "head": "a" * 40}
        conformance._judge(scenario, evidence, result, _seen(harness_head="b" * 40), breaches)
        assert any("where the evidence gives built" in breach for breach in breaches)


def test_a_built_result_at_the_starting_head_is_a_breach() -> None:
    evidence = {"status": harness.DONE, "last_line": "", "stats": "absent"}
    breaches: list[str] = []
    result = {"outcome": "built", "head": "a" * 40, "pushed": "a" * 40}
    conformance._judge("done", evidence, result, _seen(remote_after="a" * 40), breaches)
    assert any("where the evidence gives no-change" in breach for breach in breaches)


def test_a_failed_exit_reported_built_is_a_breach() -> None:
    evidence = {"status": harness.FAILED, "last_line": "", "stats": "absent"}
    breaches: list[str] = []
    seen = _seen(harness_head="b" * 40, remote_after="b" * 40)
    result = {"outcome": "built", "head": "b" * 40, "pushed": "b" * 40}
    conformance._judge("done", evidence, result, seen, breaches)
    assert any("where the evidence gives failed" in breach for breach in breaches)
    assert any("push exited 0" in breach for breach in breaches) is False


def test_the_pushed_claim_is_the_remote_ref_and_push_exit_0_the_only_success() -> None:
    a, b = "a" * 40, "b" * 40
    done = {"status": harness.DONE, "last_line": "", "stats": "absent"}
    line = json.dumps({"capacity": {"reset": "2026-12-16T09:30:00+02:00"}})
    capacity = {"status": harness.CAPACITY, "last_line": line, "stats": "absent"}
    reset = "2026-12-16T07:30:00+00:00"
    cases: list[tuple[str, dict[str, Any], dict[str, Any], dict[str, Any], str]] = [
        # no-change and capacity: the remote moved though the result pushed nothing
        ("no-change", done, {"outcome": "no-change", "head": a}, _seen(remote_after=b), "pushed"),
        (
            "capacity",
            capacity,
            {"outcome": "capacity", "head": a, "reset": reset},
            _seen(remote_after=b),
            "pushed nothing",
        ),
        # no-change claiming a push the remote shows
        (
            "no-change",
            done,
            {"outcome": "no-change", "head": a, "pushed": b},
            _seen(remote_after=b),
            "pushes nothing",
        ),
        # built claiming a head the remote is not at
        (
            "done",
            done,
            {"outcome": "built", "head": b, "pushed": b},
            _seen(harness_head=b, remote_after=a),
            "remote work ref",
        ),
        # a success with push exiting other than 0
        (
            "capacity",
            capacity,
            {"outcome": "capacity", "head": a, "reset": reset},
            _seen(push_exit=2),
            "push exited 2",
        ),
    ]
    for scenario, evidence, result, seen, said in cases:
        breaches: list[str] = []
        conformance._judge(scenario, evidence, result, seen, breaches)
        assert any(said in breach for breach in breaches), (result, breaches)
    for outcome, result, seen in (
        ("no-change", {"outcome": "no-change", "head": a}, _seen()),
        ("capacity", {"outcome": "capacity", "head": a, "reset": reset}, _seen()),
    ):
        breaches = []
        evidence = capacity if outcome == "capacity" else done
        conformance._judge(outcome, evidence, result, seen, breaches)
        assert breaches == []


def test_the_evidence_is_drained_while_the_agent_step_runs() -> None:
    # More than a socket buffer holds: a judge reading only after the step ended would leave
    # the step blocked on its send until the step's time limit.
    sent = 600_000
    send = (
        "import os, sys; fd = int(os.environ['FD']); data = b'x' * int(sys.argv[1])\n"
        "while data: data = data[os.write(fd, data):]"
    )
    judge, worker = socket.socketpair()
    try:
        env = {**os.environ, "FD": str(worker.fileno())}
        status, heard = conformance._heard_while(
            [sys.executable, "-c", send, str(sent)], env, judge, worker
        )
    finally:
        judge.close()
    assert status == 0 and len(heard) == sent


# --- the evidence carries the whole answer line and every dropped name --------------------


def test_a_padded_capacity_line_is_judged_whole(tmp_path: pathlib.Path) -> None:
    line = json.dumps({"capacity": {"reset": "2026-12-16T09:30:00+02:00"}})
    report = conformance.run(
        fake("--pad", "4100", "--say", line, "--exit", "75"), "capacity", tmp_path / "run"
    )
    assert report["breaches"] == []
    assert report["result"]["outcome"] == "capacity"
    assert report["result"]["reset"] == "2026-12-16T07:30:00+00:00"


def test_every_unknown_stats_name_is_a_breach(tmp_path: pathlib.Path) -> None:
    names = [f"unknown_field_{i:02d}" for i in range(51)]
    stats = json.dumps({"turns": 1, **{name: 1 for name in names}})
    assert len(stats) < 4096
    report = conformance.run(fake("--stats", stats), "stats", tmp_path / "run")
    breaches = " | ".join(report["breaches"])
    for name in names:
        assert f"stats field {name} is not a stats name" in breaches
    assert report["evidence"]["rejected"] == names


def test_a_stats_file_that_is_a_symbolic_link_is_unreadable(tmp_path: pathlib.Path) -> None:
    stats = json.dumps({"turns": 3})
    report = conformance.run(fake("--stats", stats, "--link"), "stats", tmp_path / "run")
    assert report["evidence"]["stats"] == "unreadable"
    assert "turns" not in (report["result"].get("stats") or {})
    assert "the stats file could not be read as a JSON object" in report["breaches"]


# --- stats under the worker's precedence and packing --------------------------------------


def test_a_harness_stat_the_worker_does_not_set_is_carried(tmp_path: pathlib.Path) -> None:
    stats = json.dumps({"turns": 2, "max_turns": 9, "max_tool_calls": 8, "duration_ms": 1})
    report = conformance.run(fake("--stats", stats), "stats", tmp_path / "run")
    assert report["breaches"] == []
    carried = report["result"]["stats"]
    assert (carried["max_turns"], carried["max_tool_calls"]) == (9, 8)
    assert carried["duration_ms"] == report["evidence"]["own"]["duration_ms"]


def test_a_dropped_harness_stat_is_a_breach() -> None:
    evidence = {
        "status": harness.DONE,
        "last_line": "",
        "stats": "read",
        "accepted": {"turns": 2, "max_turns": 9},
        "own": {"duration_ms": 5},
    }
    breaches: list[str] = []
    result = {"outcome": "no-change", "head": "a" * 40, "stats": {"turns": 2, "duration_ms": 5}}
    conformance._judge("stats", evidence, result, _seen(), breaches)
    assert any("stats field max_turns " in breach for breach in breaches)


def test_stats_the_worker_packs_out_of_a_full_result_are_no_breach() -> None:
    from sortyard.services import worker

    cmd = sorted(name for name in harness.STATS if name.startswith("cmd_"))
    accepted = {"turns": 2, **{name: harness.STAT_MAX for name in cmd}}
    own = {"duration_ms": 5}
    evidence: dict[str, Any] = {"status": harness.FAILED, "last_line": "", "stats": "read"}
    evidence.update(accepted=accepted, own=own)
    for reason in ("short", "x" * 2400, "x" * 2890):
        failed = {"outcome": "failed", "reason": reason}
        result = worker._with_stats(failed, {**accepted, **own})
        breaches: list[str] = []
        conformance._judge("stats", evidence, result, _seen(push_exit=1), breaches)
        assert not [b for b in breaches if b.startswith("stats field")], (reason[:9], breaches)
    assert "stats" not in worker._with_stats({"outcome": "failed", "reason": "x" * 2890}, own)


# --- the CLI ------------------------------------------------------------------------------


def test_the_model_names_leave_a_full_result_before_the_numbers() -> None:
    from sortyard.services import worker

    accepted, own = {"turns": 2, "models": ["m" * 400]}, {"duration_ms": 5}
    failed = {"outcome": "failed", "reason": "x" * 2700}
    result = worker._with_stats(failed, {**accepted, **own})
    assert result["stats"] == {"turns": 2, **own}
    evidence = {"status": harness.FAILED, "last_line": "", "stats": "read"}
    breaches: list[str] = []
    seen = _seen(push_exit=1)
    conformance._judge(
        "stats", {**evidence, "accepted": accepted, "own": own}, result, seen, breaches
    )
    assert not [b for b in breaches if b.startswith("stats field")]


def test_a_progress_line_that_is_not_utf8_still_gives_a_report(tmp_path: pathlib.Path) -> None:
    code, report = cli(tmp_path, "done", "--raw", "--commit", "made.txt")
    assert code == 0 and report["breaches"] == []
    assert report["result"]["outcome"] == "built"


def test_a_relative_root_is_taken_from_the_working_directory(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, report = cli(tmp_path, "done", "--commit", "made.txt", root="rel", cwd=str(tmp_path))
    assert code == 0 and report["breaches"] == []
    assert (tmp_path / "rel" / "remote.git").is_dir()
    monkeypatch.chdir(tmp_path)
    report = conformance.run(fake("--commit", "made.txt"), "done", "relative/run")
    assert report["breaches"] == []


# --- sy-harness-adapters-finding-bce65e8e39a46c0c: packing judged at the size it was packed at
#
# A build's conformance run cannot make a result too large for its stats (its failure reason is
# at most a 300-character git tail, the stats at most ~900 bytes), so the packings that drop
# stats are driven through the worker's own entry point (`sortyard-worker push`, `main`) with
# the agent's outcome given, and judged by the same reading of its result and of what it says on
# its evidence descriptor that `conformance.run` does. The packed size is said there alone: the
# Job's log (whose kept-log cap every attempt of a dispatch shares) never holds it.

CMD = sorted(name for name in harness.STATS if name.startswith("cmd_"))


def _pushed(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsysbinary: pytest.CaptureFixture[bytes],
    reason: str,
    stats: dict[str, int],
) -> tuple[int, dict[str, Any], int | None]:
    """`sortyard-worker push` ending failed with `reason` and the agent's `stats`: its exit, the
    result the lane reads from its termination message, and the packed size it says on its
    evidence descriptor. Its log is its message alone: no packing line in it."""
    from sortyard.services import worker

    brief, result = tmp_path / "brief.json", tmp_path / "result.json"
    brief.write_text(json.dumps({"mode": "build", "agent": ["harness"], "branch": "sy/x"}))
    for name in (worker.TOKEN_FILE_ENV, worker.TOKEN_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(worker.BRIEF_ENV, str(brief))
    monkeypatch.setenv(worker.WORK_ENV, str(tmp_path))
    monkeypatch.setenv(worker.STATE_ENV, str(tmp_path))
    monkeypatch.setenv(worker.RESULT_ENV, str(result))

    def push(*_: Any) -> dict[str, Any]:
        raise worker.Reported(worker.WorkerError(reason), stats, False)

    monkeypatch.setattr(worker, "push", push)
    said, to = os.pipe()
    os.set_blocking(said, False)  # what it said is there once it returns: never wait for more
    monkeypatch.setenv(worker.EVIDENCE_FD_ENV, str(to))
    capsysbinary.readouterr()
    code = worker.main(["push"])  # it closes `to` when it has said
    with os.fdopen(said, "rb") as heard:
        try:
            packed_at = conformance._packed_at(heard.read())
        except BlockingIOError:
            packed_at = None  # it said nothing
    log = capsysbinary.readouterr().out
    assert log.splitlines() == [result.read_bytes()], log  # the message, and nothing after
    return code, conformance._result(tmp_path), packed_at


def _stats_breaches(
    result: dict[str, Any], packed_at: int | None, accepted: dict[str, int], own: dict[str, int]
) -> list[str]:
    evidence: dict[str, Any] = {"status": harness.FAILED, "last_line": "", "stats": "read"}
    evidence.update(accepted=accepted, own=own)
    breaches: list[str] = []
    seen = _seen(push_exit=1, packed_at=packed_at)
    conformance._judge("stats", evidence, result, seen, breaches)
    return [b for b in breaches if b.startswith("stats field")]


def test_stats_dropped_then_the_result_shortened_by_fit_are_no_breach(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsysbinary: pytest.CaptureFixture[bytes],
) -> None:
    """CASE 1: a failed result over the budget with its stats, which the worker dropped, then
    shortened by `_fit`: the judge reports no breach."""
    from sortyard.services import worker

    accepted, own = {"turns": 2}, {"duration_ms": 5}
    code, result, at = _pushed(tmp_path, monkeypatch, capsysbinary, "é" * 600, accepted | own)
    assert code == 1 and result["outcome"] == "failed" and "stats" not in result
    assert at is not None and at > worker.RESULT_BUDGET  # packed against an over-budget result
    assert conformance._size(result) < at  # and `_fit` shortened it after
    assert _stats_breaches(result, at, accepted, own) == []


def test_stats_kept_whole_but_missing_a_field_in_the_message_are_a_breach(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsysbinary: pytest.CaptureFixture[bytes],
) -> None:
    """CASE 2: stats that fit and the worker kept them all, with `turns` missing from the
    message: the judge reports a breach."""
    accepted, own = {"turns": 2}, {"duration_ms": 5}
    _, result, at = _pushed(tmp_path, monkeypatch, capsysbinary, "short", accepted | own)
    assert result["stats"] == accepted | own
    del result["stats"]["turns"]
    breaches = _stats_breaches(result, at, accepted, own)
    assert any(b.startswith("stats field turns ") for b in breaches), breaches


@pytest.mark.parametrize(
    ("reason", "kept"),
    [("short", "all"), ("é" * 400, "without cmd_*"), ("é" * 470, "none"), ("é" * 600, "none")],
)
def test_every_packing_through_the_worker_entry_point_is_no_breach(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsysbinary: pytest.CaptureFixture[bytes],
    reason: str,
    kept: str,
) -> None:
    """CASE 3: all stats, without `cmd_*`, and none, as `sortyard-worker push` packs them (and
    `_fit` shortens what is still over): no breach."""
    accepted = {"turns": 2, **{name: harness.STAT_MAX for name in CMD}}
    own = {"duration_ms": 5}
    _, result, at = _pushed(tmp_path, monkeypatch, capsysbinary, reason, accepted | own)
    shapes = {
        "all": accepted | own,
        "without cmd_*": {"turns": 2, **own},
        "none": None,
    }
    assert result.get("stats") == shapes[kept]
    assert _stats_breaches(result, at, accepted, own) == []


def test_a_conformance_run_reports_the_packed_size_and_no_breach(tmp_path: pathlib.Path) -> None:
    """CASE 3 through the runner and its CLI: every stat kept, judged at the size the push
    step says on its evidence descriptor it packed them against."""
    stats = {"turns": 3, **{name: harness.STAT_MAX for name in CMD}}
    code, report = cli(tmp_path, "stats", "--stats", json.dumps(stats))
    assert code == 0 and report["breaches"] == []
    assert isinstance(report["packed_at"], int)
    assert {k: report["result"]["stats"][k] for k in stats} == stats


def test_packing_never_displaces_any_of_the_result(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsysbinary: pytest.CaptureFixture[bytes],
) -> None:
    """A result that fits its budget without the stats is the message whole when they do not
    fit: what says the packing goes to a conformance run's descriptor alone, never into the
    result or the Job's log (R9)."""
    from sortyard.services import worker

    findings = [{"key": f"k{n}", "severity": "minor", "line": n} for n in range(6)]
    result: dict[str, Any] = {"outcome": "changes", "findings": findings, "ran": True}
    pad = worker.RESULT_BUDGET - worker._size({**result, "pad": []})
    result["pad"] = [0] * (pad // 2)
    assert worker.RESULT_BUDGET - 3 <= worker._size(result) <= worker.RESULT_BUDGET
    stats = {"turns": 2, "duration_ms": 5}
    for packed in (result, worker.Whole(result, {**result, "whole": True})):
        capsysbinary.readouterr()
        message = json.loads(worker._fit(worker._with_stats(packed, stats)))
        assert message == result
        # Kept for `main` to send to a conformance run, never printed (R9).
        assert capsysbinary.readouterr().out == b""
        assert worker._PACKED_AT[:] == [worker._size(result)]


class _Kept:
    """The parts of a lane worker `Launcher._whole` reads: the kept log's lines, a clock."""

    def __init__(self, kept: list[tuple[str, str]]) -> None:
        self._kept = kept

    def _full_log(self, *_: Any) -> list[tuple[str, str]]:
        return self._kept

    @staticmethod
    def _clock() -> float:
        return 0.0


# The line the worker printed, on this item's earlier rounds, to say the packed size in the Job's
# log: no step prints it now.
_OLD_PACKING_LINE = "sortyard-worker: stats packed at "


@requires_postgres
def test_a_two_attempt_failover_review_recovers_its_six_finding_record_whole(
    tmp_path: pathlib.Path,
) -> None:
    """R9 (stats-marker-displaces-full-result-log): a review dispatch whose first Job's agent,
    which reported stats, ends out of capacity, and whose failover Job's agent, which reported
    stats too, answers six findings too long for the message. Both Jobs' logs are kept in the
    dispatch's one log, under a cap with room for every line main printed through the record
    and nothing more. No step prints what it packed the stats at (it goes to a conformance
    run's descriptor alone), so the record survives and the kernel reads all six findings back
    from the kept log, never result-unreadable."""
    from datetime import UTC, datetime

    import psycopg

    from sortyard.kernel.item import RESULT_UNREADABLE
    from sortyard.kernel.store import LOG_TRUNCATED, JobLogs, read_log
    from sortyard.lane.joblog import failover_names
    from sortyard.lane.jobs import RESULT_CONTAINER, result_line
    from sortyard.lane.worker import Launcher
    from sortyard.services import worker as entry
    from tests.api_harness import ITEM, WS, running_api
    from tests.test_worker_entry import brief, push_branch
    from tests.worker_harness import agent_command, make_remote, run_worker

    six = [
        {"key": f"six-{n}", "kind": "other", "text": f"At src/m{n}.py:{n + 1}, " + "fix. " * 120}
        for n in range(6)
    ]
    said = json.dumps({"verdict": "findings", "findings": six})
    stats = json.dumps({"turns": 12, "tool_calls": 30, "input_tokens": 9000})
    capacity = json.dumps({"capacity": {"reset": None}})
    bare = make_remote(tmp_path)
    push_branch(tmp_path, bare, "feature.txt")
    first, failover = failover_names("j")[:2]
    printed: list[tuple[str, str, str]] = []  # (Job, its container, the line)
    messages = []
    for job, action in (
        (first, f"stats:{stats}|exit:75:{capacity}"),
        (failover, f"stats:{stats}|say:{said}"),
    ):
        agent = agent_command(tmp_path, action, job)

        def forward(step: str, line: str, job: str = job) -> None:
            printed.append((job, step, line.rstrip("\n")))

        status, text = run_worker(
            tmp_path / job, brief(bare, "review", agent), forward=forward, stats=True
        )
        messages.append(result_line(text))
    assert json.loads(messages[0])["outcome"] == "capacity", messages[0]
    assert "stats" in json.loads(messages[0])  # its stats were packed
    message = messages[1]
    packed = json.loads(message)
    assert status == 0 and packed["outcome"] == "findings", message
    assert packed["full"]["findings"] == 6, packed
    # Neither attempt's log says what it packed the stats at.
    assert not [line for *_, line in printed if line.startswith(_OLD_PACKING_LINE)]
    (record,) = [
        n
        for n, (job, step, line) in enumerate(printed)
        if job == failover and step == RESULT_CONTAINER and line.startswith(entry.FULL_MARKER)
    ]
    # Room for every line both Jobs printed on main up to the record, the record included.
    cap = sum(len(line.encode()) for *_, line in printed[: record + 1])

    t0 = datetime(2026, 12, 16, tzinfo=UTC)
    apis = running_api()
    api = next(apis)
    try:
        conninfo = api.conninfo
        logs = JobLogs(lambda: psycopg.connect(conninfo), cap=cap)
        for job in (first, failover):
            for container in ("clone", "agent", RESULT_CONTAINER):
                lines = [(t0, line) for j, c, line in printed if (j, c) == (job, container)]
                logs.keep(WS, ITEM, 1, job, container, None, lines, (t0, len(lines)))
        with psycopg.connect(conninfo) as conn:
            read = read_log(conn, WS, ITEM, 1).lines
    finally:
        next(apis, None)  # the API and its database torn down
    kept = [(str(line["container"]), str(line["text"])) for line in read]
    assert any(text.startswith(entry.FULL_MARKER) for _, text in kept), "the record was cut"
    stay = {"tenant": WS, "item": ITEM, "dispatch": 1, "state": "reviewing",
            "detail": {"outcomes": ["findings", RESULT_UNREADABLE]}}  # fmt: skip
    reply = {"outcome": "findings", "detail": {"findings": packed["findings"]}}
    got = Launcher._whole(_Kept(kept), stay, failover, message, reply)  # type: ignore[arg-type]
    assert got["outcome"] == "findings", got
    assert [f["key"] for f in got["detail"]["findings"]] == [f"six-{n}" for n in range(6)]
    whole = ("fix. " * 120).strip()
    assert all(whole in f["text"] for f in got["detail"]["findings"])
    assert kept[-1][1] == LOG_TRUNCATED  # cut at the cap, just past the record
