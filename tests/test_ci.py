"""Acceptance: CI runs the repo's own checks on every pull request (design draft §9), and main
gates on exactly one required status check, `test` (policies/placement-defaults.yaml#gates).

Owner intent I150: a pull request is gated by fast checks and by the tests of what it changed,
and its CI ends within 20 minutes; the full suite runs off its path, on every push to main and
nightly, where a red run is answered by the red-main service. `ci.yml` therefore runs, for a pull
request and a merge group, `checks` (lint, typecheck, console, spec, chart, image), `select` and
the `pytest` shards of the selected tests (scripts/ci/select_tests.py) and, for a pull request,
`base` (the I123 guard), all in parallel; on main, nightly and by hand, `checks` and
`full-suite`. `test` is the one required check: it passes only when every job that must run for
the event passed. The slow suite (the kind replica boot) runs in `slow.yml`. The one other job
on main is `publish.yml`, which pushes the image and can never run for a pull request
(`tests/test_workflows.py` holds what it may do).
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
from collections.abc import Callable
from typing import Any

import yaml

from tests.pg import requires_postgres

ROOT = pathlib.Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
WORKFLOW = WORKFLOWS / "ci.yml"
SLOW = WORKFLOWS / "slow.yml"
PUBLISH = WORKFLOWS / "publish.yml"
REQUIRED_CHECK = "test"


def load(path: pathlib.Path = WORKFLOW) -> dict[Any, Any]:
    data: dict[Any, Any] = yaml.safe_load(path.read_text())
    return data


def as_triggers(on: object) -> dict[str, Any]:
    """A workflow's `on`, which may be one event name, a list of names or a map, as a map."""
    if isinstance(on, str):
        return {on: None}
    if isinstance(on, list):
        return {str(name): None for name in on}
    assert isinstance(on, dict), on
    return {str(name): value for name, value in on.items()}


def triggers(path: pathlib.Path) -> dict[str, Any]:
    # PyYAML reads the bare key `on` as boolean True.
    return as_triggers(load(path)[True])


def refused_events(path: pathlib.Path, on: dict[str, Any]) -> set[str]:
    """The events of a workflow other than ci.yml that the gate does not allow: any that run
    for a pull request, and a push, except the image publish's push."""
    gated = {"pull_request", "pull_request_target", "merge_group"}
    return (gated if path == PUBLISH else gated | {"push"}) & set(on)


PULL = ("pull_request", "merge_group")
MAIN = ("push", "schedule")


def jobs() -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = load()["jobs"]
    return found


def gate() -> dict[str, Any]:
    return jobs()[REQUIRED_CHECK]


def runs_on(job: dict[str, Any], event: str) -> bool:
    """Whether a job's `if` lets it run for this event (the forms ci.yml uses)."""
    condition = job.get("if")
    if condition is None:
        return True
    if condition == "always()":
        return True
    if condition.startswith("needs."):
        return True  # decided by the selection, on the events its need runs for
    named = set(re.findall(r"github\.event_name == '([a-z_]+)'", condition))
    assert named, condition
    return event in named


def run_lines(job: dict[str, Any]) -> str:
    return "\n".join(step.get("run", "") for step in job["steps"])


def test_runs_on_pull_requests_merge_groups_main_and_nightly() -> None:
    on = triggers(WORKFLOW)
    # No run by hand: one on a pull request's head would report `test` without its jobs.
    assert set(on) == {"pull_request", "push", "merge_group", "schedule"}
    # A merge queue's group runs the same required job (sy-ci-merge-group), so a queue can merge.
    assert (on["merge_group"] or {}).get("types", ["checks_requested"]) == ["checks_requested"]
    pr = on["pull_request"] or {}
    assert "paths" not in pr and "paths-ignore" not in pr, "every PR, not a filtered subset"
    assert pr.get("branches", ["main"]) == ["main"]
    assert on["push"]["branches"] == ["main"]
    assert "paths" not in on["push"] and "paths-ignore" not in on["push"]
    # Nightly (I150): the full suite on main even on a day nothing merged.
    assert [entry["cron"] for entry in on["schedule"]]


def test_the_required_check_is_one_job_that_needs_every_other() -> None:
    job = gate()
    # The status-check context is the job's name; it must stay exactly the required one.
    assert job["name"] == REQUIRED_CHECK
    assert sorted(job["needs"]) == sorted(name for name in jobs() if name != REQUIRED_CHECK)
    # It runs whatever the others did: skipped, a required check would count as passed.
    assert job["if"] == "always()"
    assert "continue-on-error" not in job and "strategy" not in job
    for name, other in jobs().items():
        assert "continue-on-error" not in other, name
        assert not any(step.get("continue-on-error") for step in other["steps"]), name
        if name != REQUIRED_CHECK:
            assert other.get("name", name) != REQUIRED_CHECK, name


def judge(results: dict[str, str], event: str, mode: str = "some") -> int:
    """Runs the required check's script as the runner would, with these job results."""
    step = gate()["steps"][0]
    env = {
        "PATH": os.environ["PATH"],
        "EVENT": event,
        "MODE": mode,
        "CHECKS": results.get("checks", "success"),
        "SELECT": results.get("select", "success" if event in PULL else "skipped"),
        "PYTEST": results.get("pytest", "success" if event in PULL else "skipped"),
        "BASE": results.get("base", "success" if event == "pull_request" else "skipped"),
        "FULL": results.get("full-suite", "skipped" if event in PULL else "success"),
    }
    return subprocess.run(
        ["bash", "-eo", "pipefail", "-c", step["run"]], env=env, capture_output=True, check=False
    ).returncode


def test_the_required_check_passes_only_when_every_job_the_event_runs_passed() -> None:
    for event in (*PULL, *MAIN):
        assert judge({}, event) == 0, event
        assert judge({"checks": "failure"}, event) == 1, event
        assert judge({"checks": "cancelled"}, event) == 1, event
        assert judge({"checks": "skipped"}, event) == 1, event
    for event in PULL:
        for result in ("failure", "cancelled", "skipped"):
            assert judge({"select": result}, event) == 1, (event, result)
            assert judge({"pytest": result}, event) == 1, (event, result)
        # A selection of no test file skips pytest, and only then may it be skipped.
        assert judge({"pytest": "skipped"}, event, mode="none") == 0, event
        assert judge({"pytest": "success"}, event, mode="none") == 1, event
        assert judge({"full-suite": "success"}, event) == 1, event
    for result in ("failure", "cancelled", "skipped"):
        assert judge({"base": result}, "pull_request") == 1, result
    assert judge({"base": "success"}, "merge_group") == 1
    for event in MAIN:
        for result in ("failure", "cancelled", "skipped"):
            assert judge({"full-suite": result}, event) == 1, (event, result)


def test_the_pull_request_path_runs_the_selected_tests_and_main_the_full_suite() -> None:
    every = jobs()
    for name in ("select", "pytest"):
        assert all(runs_on(every[name], event) for event in PULL), name
    assert not any(runs_on(every["select"], event) for event in MAIN)
    assert every["pytest"]["needs"] == "select"
    assert every["pytest"]["if"] == "needs.select.outputs.mode != 'none'"
    assert every["pytest"]["strategy"]["fail-fast"] is False
    shard = run_lines(every["pytest"])
    assert "scripts/ci/select_tests.py" in shard and "--shard" in shard
    assert 'pytest -p select_tests "${files[@]}" -n auto' in shard
    assert 'SORTYARD_TEST_SHARD="$SHARD" PYTHONPATH="$RUNNER_TEMP"' in shard
    assert "--summary" in run_lines(every["select"])
    full = every["full-suite"]
    assert all(runs_on(full, event) for event in MAIN)
    assert not any(runs_on(full, event) for event in PULL)
    assert "pytest tests -n auto" in run_lines(full)
    assert all(runs_on(every["checks"], event) for event in (*PULL, *MAIN))


def test_the_selection_is_made_by_the_base_commits_copy_of_the_selector() -> None:
    """As for the I123 guard: a pull request cannot change the rule its tests are selected by."""
    for name in ("select", "pytest"):
        job = jobs()[name]
        runs = run_lines(job)
        assert 'git cat-file -e "$BASE:$selector"' in runs, name
        assert 'git show "$BASE:$selector" > "$RUNNER_TEMP/select_tests.py"' in runs, name
        assert 'python "$RUNNER_TEMP/select_tests.py" "$BASE" HEAD' in runs, name
        assert "python scripts/ci/select_tests.py" not in runs, name
        assert job["steps"][0]["with"]["fetch-depth"] == 0, name
        (step,) = [s for s in job["steps"] if "BASE" in s.get("env", {})]
        base = "${{ github.event.pull_request.base.sha || github.event.merge_group.base_sha }}"
        assert step["env"]["BASE"] == base, name


def test_a_push_to_main_keeps_its_own_run_and_a_pull_request_push_supersedes() -> None:
    concurrency = load()["concurrency"]
    assert concurrency["cancel-in-progress"] is True
    assert "github.event_name == 'push' && github.sha || github.ref" in concurrency["group"]


def test_the_required_check_shows_what_failed_without_obeying_it() -> None:
    job = gate()
    assert job["permissions"] == {"actions": "read"}
    (step,) = [s for s in job["steps"] if s.get("name") == "What failed"]
    assert step["if"] == "failure()"
    assert "/logs" in step["run"] and "tail -n 150" in step["run"]
    # A job's log may hold workflow commands: they are printed with commands stopped.
    assert 'echo "::stop-commands::$stop"' in step["run"] and 'echo "::$stop::"' in step["run"]


def test_no_other_workflow_runs_on_pull_requests_or_main() -> None:
    # Every check main runs is in ci.yml. The one exception is by name: the image publish, on
    # push to main and never for a pull request.
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        if path == WORKFLOW:
            continue
        assert not refused_events(path, triggers(path)), path.name
    assert triggers(PUBLISH)["push"] == {"branches": ["main"]}


def test_the_other_workflow_rule_reads_every_form_of_on() -> None:
    """`on: push`, `on: [push]` and `on: {push: ...}` are the same trigger."""
    for name in ("push", "pull_request", "pull_request_target", "merge_group"):
        for text in (f"on: {name}", f"on: [{name}, workflow_dispatch]", f"on:\n  {name}:\n"):
            on = as_triggers(yaml.safe_load(text)[True])
            assert refused_events(SLOW, on) == {name}, text
            assert refused_events(PUBLISH, on) == ({name} - {"push"}), text
    for text in ("on: workflow_dispatch", "on: [schedule]", "on:\n  workflow_dispatch:\n"):
        assert not refused_events(SLOW, as_triggers(yaml.safe_load(text)[True])), text


def test_checks_run_lint_typecheck_spec_chart_and_image() -> None:
    runs = run_lines(jobs()["checks"])
    for check in (
        "python -m sortyard.models.codegen --check",
        "ruff check",
        "ruff format --check",
        "mypy",
        "npm run typecheck",
        "npx vitest run",
        "pytest worker/tests",
        "pytest spec",
        "helm lint",
        "helm template",
        "docker build",
    ):
        assert check in runs, check


def test_chart_and_database_tests_are_required_in_ci_not_skipped() -> None:
    env = load()["env"]
    assert env["SORTYARD_REQUIRE_HELM"] == "1"
    assert env["SORTYARD_REQUIRE_POSTGRES"] == "1"
    assert env["SORTYARD_REQUIRE_CONSOLE"] == "1"
    assert env["PGHOST"]
    for name in ("checks", "pytest", "base", "full-suite"):
        job = jobs()[name]
        # The official image, from Docker Hub or Google's Docker Hub mirror (hosted runners hit
        # Docker Hub's anonymous pull limit).
        image = job["services"]["postgres"]["image"].removeprefix("mirror.gcr.io/library/")
        assert image.startswith("postgres:"), name
        # The jobs that run the tests build the console bundle they read (the guard builds the
        # base's itself).
        if name in ("pytest", "full-suite"):
            assert "npm run build" in run_lines(job), name


def test_the_pull_request_path_ends_within_20_minutes_and_the_full_suite_within_an_hour() -> None:
    """I150: a pull request's CI ends in under 20 minutes; a regression fails it."""
    for name, job in jobs().items():
        assert job["timeout-minutes"] == (60 if name == "full-suite" else 20), name


def test_brief_names_the_one_required_check() -> None:
    brief = (ROOT / "AGENTS.md").read_text()
    assert f"one required status check on `main` is `{REQUIRED_CHECK}`" in brief
    assert "scripts/ci/select_tests.py" in brief


def test_slow_suite_boots_the_one_command_replica_outside_the_gate() -> None:
    on = triggers(SLOW)
    assert "schedule" in on and "workflow_dispatch" in on
    replica = load(SLOW)["jobs"]["replica"]
    runs = [step.get("run", "") for step in replica["steps"]]
    assert "./replica/replica.sh up" in runs
    assert any("./replica/replica.sh down" in run for run in runs)
    # Pinned to the versions AGENTS.md documents as tested.
    brief = (ROOT / "AGENTS.md").read_text()
    versions = [step.get("with", {}).get("version") for step in replica["steps"]]
    for version in ("v3.16.3", "v1.31.4"):
        assert version in versions and version in brief, version
    assert any("kind/releases/download/v0.25.0/" in run for run in runs)
    assert "v0.25.0" in brief


def test_the_slow_suite_runs_the_kernel_acceptance_against_the_booted_replica() -> None:
    """The one test that needs the cluster runs after the boot, told which cluster, and is
    named so that a renamed test fails the step (pytest exits 5 when nothing is selected)."""
    replica = load(SLOW)["jobs"]["replica"]
    steps = replica["steps"]
    runs = [step.get("run", "") for step in steps]
    boot = runs.index("./replica/replica.sh up")
    (step,) = [s for s in steps if "pytest tests/test_replica.py" in s.get("run", "")]
    assert steps.index(step) > boot
    assert step["env"]["SORTYARD_REPLICA_CLUSTER"] == "sortyard"
    selected = step["run"].split("-k", 1)[1].strip()
    names = [
        line.split("(")[0].removeprefix("def ")
        for line in (ROOT / "tests" / "test_replica.py").read_text().splitlines()
        if line.startswith("def test_")
    ]
    assert len([name for name in names if selected in name]) == 1
    assert "continue-on-error" not in step and "if" not in step


def test_the_image_smoke_runs_the_kernel_and_worker_entry_points_and_git() -> None:
    runs = run_lines(jobs()["checks"])
    for command in ("sortyard-api --help", "git --version"):
        assert f"sortyard:ci {command}" in runs, command
    assert "sortyard-kernel; test $? -eq 2" in runs
    assert "sortyard-worker | grep -q usage" in runs
    # The removed entry points stay out (SY-DEC-027).
    assert "sortyard-conductor" not in runs and "sortyard-release" not in runs


def test_the_required_check_holds_new_tests_to_fail_on_the_base() -> None:
    """Owner intent I123: on a pull request, in its own job in parallel with the tests (I150),
    the base commit's copy of the guard runs the change's new or changed test files against the
    base, which they must fail."""
    job = jobs()["base"]
    assert job["if"] == "github.event_name == 'pull_request'"
    (step,) = [s for s in job["steps"] if s.get("name") == "New tests fail on the base (I123)"]
    assert step["env"]["BASE"] == "${{ github.event.pull_request.base.sha }}"
    assert (
        'git show "$BASE:$guard"' in step["run"] and 'git cat-file -e "$BASE:$guard"' in step["run"]
    )
    assert 'guard.py" "$BASE" HEAD' in step["run"]
    checkout = job["steps"][0]
    assert jobs()["select"]["steps"][0]["with"]["fetch-depth"] == 0
    assert checkout["uses"].startswith("actions/checkout@") and checkout["with"]["fetch-depth"] == 0


# Acceptance (sy-fix-brief-carries-ci-failures): whenever an item enters fixing and its head has a
# finished CI run, the fix brief the launcher writes lists that run's failed test ids (pytest's
# FAILED and ERROR lines, every job, shards included) with their jobs, and the jobs that ended by
# timeout or cancel. The lane reads CI as the GitHub App; the fixer never does.

ONE_TEST = "tests/test_widget.py::test_counts_to_ten"
TWO_TEST = "tests/test_gadget.py::test_opens[slow]"


def pytest_log(*lines: str) -> bytes:
    """A job log as Actions serves it, with pytest's short test summary."""
    return (
        "﻿2026-12-20T09:00:00.0000000Z ============ short test summary info ============\n"
        + "".join(f"2026-12-20T09:00:01.0000000Z {line}\n" for line in lines)
        + "2026-12-20T09:00:02.0000000Z ======= 1 failed, 12 passed in 1.00s =======\n"
    ).encode()


Run = tuple[str, str | None, bytes] | tuple[str, str | None, bytes, dict[str, Any]]


def fix_brief(
    state: str,
    detail: dict[str, Any],
    checks: list[Run],
    *,
    pull: bool = True,
    arrange: Callable[[Any, str], None] | None = None,
    connect: Callable[[], Any] | None = None,
    after: Callable[[Any, str], None] | None = None,
) -> tuple[dict[str, Any], str]:
    """Launch the fix Job of an item whose work branch head has `checks` (name, conclusion,
    log, and the fake's other check arguments), through the launcher wired to the lane's CI
    adapter over the deployed port (the `Apps` router over the GitHub App's client), and give
    the brief it wrote. Each run is a job of workflow run 77, attempt 1, unless it says
    otherwise. `pull`: the work branch has its pull request open (else it is only pushed).
    `connect`: the lane's database, where the adapter keeps its reads. `after` is given the
    world and the head once the brief is written."""
    import dataclasses
    import json

    from sortyard.lane.github import CiAdapter, branch_of
    from sortyard.lane.jobs import BRIEF_KEY
    from sortyard.lane.worker import job_name
    from sortyard.services.check_output import CheckOutput
    from sortyard.services.github_apps import Apps
    from tests.fake_github import APP_ID, PEM
    from tests.test_lane_worker import TENANT, call
    from tests.test_lane_worker import world as cluster
    from tests.test_red_carries_failure import world as github

    with github() as g, cluster() as w:
        if connect is not None:
            port = CheckOutput(APP_ID, PEM, base_url=g.port._base, connect=connect)
            g = dataclasses.replace(g, port=port)
        g.fake.granted["walwarden"]["actions"] = "read"
        head = g.open().head if pull else g.fake.push(g.repo, branch_of("ITEM-1"))
        for name, conclusion, log, *more in checks:
            extra = {"workflow_run": 77, **(more[0] if more else {})}
            g.fake.check(g.repo, head, name, conclusion, log=log, again=True, **extra)
        if arrange is not None:
            arrange(g, head)
        w.ci_failures = CiAdapter(Apps(g.port), g.target_of).head_failures
        w.launcher().launch(call("ITEM-1", state, 5, detail=detail))
        written: dict[str, Any] = json.loads(
            w.cluster.get("configmap", job_name(TENANT, "ITEM-1", 5))["data"][BRIEF_KEY]
        )
        if after is not None:
            after(g, head)
        return written, head


def test_case_1_red_checks_failed_across_shards_the_brief_names_both_tests_and_their_jobs() -> None:
    red = {"finding": "checks failed: test", "failed": ["test"]}
    made, head = fix_brief(
        "fixing-checks",
        red,
        [
            ("pytest (1)", "failure", pytest_log(f"FAILED {ONE_TEST} - AssertionError: 9 != 10")),
            ("pytest (2)", "failure", pytest_log(f"ERROR {TWO_TEST} - KeyError: 'x'")),
            ("checks", "success", b"ok\n"),
            ("test", "failure", b"one of the jobs failed\n"),
        ],
    )
    ci = made["ci"]
    assert ci["head"] == head
    assert {(t["test"], t["job"]) for t in ci["failed_tests"]} == {
        (ONE_TEST, "pytest (1)"),
        (TWO_TEST, "pytest (2)"),
    }
    text = made["text"]
    for said in (ONE_TEST, TWO_TEST, "pytest (1)", "pytest (2)", "no GitHub access"):
        assert said in text


def test_case_2_a_directed_fix_carries_the_earlier_red_runs_failures() -> None:
    directed = {
        "finding": "a person's direction",
        "direction": "make the widget count to ten",
        "answered": {"answer": "direct"},
    }
    made, _ = fix_brief(
        "fixing",
        directed,
        [("pytest (1)", "failure", pytest_log(f"FAILED {ONE_TEST} - AssertionError: 9 != 10"))],
    )
    assert made["ci"]["failed_tests"] == [{"test": ONE_TEST, "job": "pytest (1)"}]
    assert "make the widget count to ten" in made["text"] and ONE_TEST in made["text"]


def test_case_3_a_job_ended_by_timeout_is_named_as_timed_out() -> None:
    made, _ = fix_brief(
        "fixing-checks",
        {"finding": "checks failed: test", "failed": ["test"]},
        [
            ("pytest (1)", "timed_out", b"2026-12-20T09:00:00Z running\n"),
            ("pytest (2)", "cancelled", b"2026-12-20T09:00:00Z running\n"),
            ("pytest (3)", "success", b"ok\n"),
        ],
    )
    assert made["ci"]["timed_out"] == ["pytest (1)"]
    assert made["ci"]["cancelled"] == ["pytest (2)"]
    assert '"timed_out": [\n    "pytest (1)"' in made["text"]


def test_case_4_no_finished_run_on_the_head_the_brief_says_so() -> None:
    from sortyard.lane.github import NO_FINISHED_RUN

    made, head = fix_brief(
        "fixing",
        {"findings": [{"key": "k", "text": "a review finding", "kind": "bug"}]},
        [("pytest (1)", None, b"")],
    )
    assert made["ci"]["said"] == NO_FINISHED_RUN + head
    assert NO_FINISHED_RUN + head in made["text"]
    assert "failed_tests" not in made["ci"]


def test_a_later_run_still_in_progress_does_not_hide_the_finished_red_one() -> None:
    made, _ = fix_brief(
        "fixing-checks",
        {"finding": "checks failed: test", "failed": ["test"]},
        [
            ("pytest (1)", "failure", pytest_log(f"FAILED {ONE_TEST} - AssertionError")),
            ("pytest (1)", None, b"", {"workflow_run": 78}),
        ],
    )
    assert made["ci"]["failed_tests"] == [{"test": ONE_TEST, "job": "pytest (1)"}]


def test_a_partly_finished_run_is_said_not_finished() -> None:
    made, _ = fix_brief(
        "fixing-checks",
        {"finding": "checks failed: test", "failed": ["test"]},
        [
            ("pytest (1)", "failure", pytest_log(f"FAILED {ONE_TEST} - AssertionError")),
            ("pytest (2)", None, b""),
        ],
    )
    assert made["ci"]["pending"] == ["pytest (2)"]
    assert "not finished" in made["ci"]["said"]


def test_a_cancelled_shard_s_logged_failures_are_listed() -> None:
    made, _ = fix_brief(
        "fixing-checks",
        {"finding": "checks failed: test", "failed": ["test"]},
        [("pytest (2)", "cancelled", pytest_log(f"FAILED {TWO_TEST} - KeyError"))],
    )
    assert made["ci"]["cancelled"] == ["pytest (2)"]
    assert made["ci"]["failed_tests"] == [{"test": TWO_TEST, "job": "pytest (2)"}]


def test_a_work_branch_without_a_pull_request_has_its_ci_read() -> None:
    made, head = fix_brief(
        "fixing",
        {"findings": [{"key": "k", "text": "a review finding", "kind": "bug"}]},
        [("pytest (1)", "failure", pytest_log(f"ERROR {ONE_TEST} - KeyError"))],
        pull=False,
    )
    assert made["ci"]["head"] == head
    assert made["ci"]["failed_tests"] == [{"test": ONE_TEST, "job": "pytest (1)"}]


def test_an_older_parse_kept_without_error_ids_is_read_again() -> None:
    """A read an older release kept (its FAILED-only parse named no test) is read afresh."""

    def kept_by_older_release(g: Any, head: str) -> None:
        for run in g.repo.runs[head]:
            g.port._reads[(g.repo.full_name, run["id"])] = ("", {"failed_tests": []})

    made, _ = fix_brief(
        "fixing",
        {"finding": "a person's direction", "direction": "fix", "answered": {"answer": "direct"}},
        [("pytest (1)", "failure", pytest_log(f"ERROR {ONE_TEST} - KeyError"))],
        arrange=kept_by_older_release,
    )
    assert made["ci"]["failed_tests"] == [{"test": ONE_TEST, "job": "pytest (1)"}]


STEP = ("Run pytest", "failure")


def test_a_refreshed_read_keeps_the_failed_steps_an_earlier_red_look_kept() -> None:
    """The brief's fresh read of a job (ERROR ids an older parse missed) replaces the kept
    parse's tests, never the failed steps a red look kept for its verdicts after the log is
    gone: those kept in memory stay, and a job read first by the brief keeps its own."""
    gone = "Upload results"

    def kept_by_red_look(g: Any, head: str) -> None:
        for run in g.repo.runs[head]:
            kept = {"failed_steps": [gone], "failed_tests": []}
            g.port._reads[(g.repo.full_name, run["id"])] = ("", kept)

    def holds(steps: list[str]) -> Callable[[Any, str], None]:
        def check(g: Any, head: str) -> None:
            for run in g.repo.runs[head]:
                read = g.port._reads[(g.repo.full_name, run["id"])][1]
                assert read["failed_steps"] == steps
                assert [t["test"] for t in read["failed_tests"]] == [ONE_TEST]

        return check

    log = pytest_log(f"ERROR {ONE_TEST} - KeyError")
    direction = {"finding": "a person's direction", "direction": "fix"}
    bare: Run = ("pytest (1)", "failure", log)
    made, _ = fix_brief("fixing", direction, [bare], arrange=kept_by_red_look, after=holds([gone]))
    assert made["ci"]["failed_tests"] == [{"test": ONE_TEST, "job": "pytest (1)"}]
    run: Run = ("pytest (1)", "failure", log, {"steps": [STEP]})
    fix_brief("fixing", direction, [run], arrange=kept_by_red_look, after=holds([STEP[0]]))
    fix_brief("fixing", direction, [run], after=holds([STEP[0]]))


def test_a_red_read_cached_while_the_job_reply_fails_keeps_its_failed_steps() -> None:
    """A red look caches a job's read (its failed steps) while the brief reads that job's log;
    the brief's refresh then cannot read the job's reply (its metadata): what the refresh did
    read (the tests) is merged in, and the cached failed steps are kept."""
    from sortyard.lane.github import GitHubError

    log = pytest_log(f"ERROR {ONE_TEST} - KeyError")
    cached = ("red", {"failed_steps": ["Upload"], "failed_tests": []})

    def red_look_while_reading(g: Any, head: str) -> None:
        port, read = g.port, g.port._log
        port._job = lambda *args: None  # the job's reply is asked for, not kept from the listing

        def log_then_red_look(token: Any, repository: str, job: int, deadline: float) -> Any:
            found = read(token, repository, job, deadline)
            port._reads[(repository, job)] = cached  # a concurrent red look's read
            fetch = port._json

            def failing(path: str, *args: Any) -> Any:
                if path.endswith(f"/actions/jobs/{job}"):
                    raise GitHubError(502, "GET", path, "bad gateway")
                return fetch(path, *args)

            port._json = failing
            return found

        port._log = log_then_red_look

    def survives(g: Any, head: str) -> None:
        for run in g.repo.runs[head]:
            read = g.port._reads[(g.repo.full_name, run["id"])][1]
            assert read["failed_steps"] == ["Upload"]
            assert [t["test"] for t in read["failed_tests"]] == [ONE_TEST]

    made, _ = fix_brief(
        "fixing",
        {"finding": "a person's direction", "direction": "fix"},
        [("pytest (1)", "failure", log)],
        arrange=red_look_while_reading,
        after=survives,
    )
    assert made["ci"]["failed_tests"] == [{"test": ONE_TEST, "job": "pytest (1)"}]


def refreshed_in_database(connect: Callable[[], Any], blind: bool) -> None:
    """A red look's read kept in the database is refreshed by the brief's; `blind`: the brief's
    client does not see the row when it reads (kept between its read and its write)."""
    import json

    def kept_by_red_look(g: Any, head: str) -> None:
        with connect() as conn:
            for run in g.repo.runs[head]:
                conn.execute("DELETE FROM sortyard.check_run_read WHERE run_id = %s", (run["id"],))
                conn.execute(
                    "INSERT INTO sortyard.check_run_read (repository, run_id, tail, failure)"
                    " VALUES (%s, %s, 'old', %s)",
                    (
                        g.repo.full_name,
                        run["id"],
                        json.dumps({"failed_steps": ["Upload"], "failed_tests": []}),
                    ),
                )
        if blind:
            g.port._kept = lambda *args: None

    def in_database(g: Any, head: str) -> None:
        with connect() as conn:
            for run in g.repo.runs[head]:
                row = conn.execute(
                    "SELECT failure FROM sortyard.check_run_read WHERE run_id = %s", (run["id"],)
                ).fetchone()
                assert row is not None
                assert row[0]["failed_steps"] == ["Upload"], blind
                assert [t["test"] for t in row[0]["failed_tests"]] == [ONE_TEST]

    made, _ = fix_brief(
        "fixing",
        {"finding": "a person's direction", "direction": "fix"},
        [("pytest (1)", "failure", pytest_log(f"ERROR {ONE_TEST} - KeyError"))],
        arrange=kept_by_red_look,
        connect=connect,
        after=in_database,
    )
    assert made["ci"]["failed_tests"] == [{"test": ONE_TEST, "job": "pytest (1)"}]


@requires_postgres
def test_a_database_read_failure_clears_nothing_and_the_next_read_has_the_kept_steps() -> None:
    """The database's row cannot be read (a red look kept its failed steps there) while the
    brief refreshes the job and a red look reads it: what they read (the tests) is published,
    nothing is cleared, and the next red look's read of the job gives the steps the row kept,
    with the refreshed tests; so does one whose memory entry names none."""
    from tests.kernel_db import database

    for connect in database():
        unreadable_in_database(connect)


def unreadable_in_database(connect: Callable[[], Any]) -> None:
    """`test_a_database_read_failure_clears_nothing_and_the_next_read_has_the_kept_steps`, on
    one database."""
    import json
    import time

    import psycopg

    def kept_by_red_look(g: Any, head: str) -> None:
        with connect() as conn:
            for run in g.repo.runs[head]:
                conn.execute("DELETE FROM sortyard.check_run_read WHERE run_id = %s", (run["id"],))
                conn.execute(
                    "INSERT INTO sortyard.check_run_read (repository, run_id, tail, failure)"
                    " VALUES (%s, %s, 'old', %s)",
                    (
                        g.repo.full_name,
                        run["id"],
                        json.dumps({"failed_steps": ["Upload"], "failed_tests": []}),
                    ),
                )

        def unreadable(*args: Any) -> Any:
            raise psycopg.OperationalError("the database went away")

        g.port._kept_row = unreadable

    def next_read(g: Any, head: str) -> None:
        for run in g.repo.runs[head]:
            key = (g.repo.full_name, run["id"])
            _, read = g.port._job_read(key[0], key[1], time.monotonic() + 30)  # still away
            assert read is not None
            assert [t["test"] for t in read["failed_tests"]] == [ONE_TEST]
        del g.port._kept_row  # the database is back
        for run in g.repo.runs[head]:
            key = (g.repo.full_name, run["id"])
            assert [t["test"] for t in g.port._reads[key][1]["failed_tests"]] == [ONE_TEST]
            shadows: list[tuple[str, dict[str, Any]] | None] = [
                None,
                ("", {"failed_steps": [], "failed_tests": []}),
            ]
        for shadow in shadows:
            g.port._owns.pop(key, None)
            if shadow is not None:
                g.port._reads[key] = shadow
            _, read = g.port._job_read(key[0], key[1], time.monotonic() + 30)
            assert read is not None
            assert read["failed_steps"] == ["Upload"]
            tests = [ONE_TEST] if shadow is None else []  # the row's, else the entry's
            assert [t["test"] for t in read["failed_tests"]] == tests

    made, _ = fix_brief(
        "fixing",
        {"finding": "a person's direction", "direction": "fix"},
        [("pytest (1)", "failure", pytest_log(f"ERROR {ONE_TEST} - KeyError"))],
        arrange=kept_by_red_look,
        connect=connect,
        after=next_read,
    )
    assert made["ci"]["failed_tests"] == [{"test": ONE_TEST, "job": "pytest (1)"}]


def test_a_red_read_that_snapshots_an_empty_entry_and_times_out_keeps_a_refresh_s_steps() -> None:
    """A red look finds a job's entry in memory naming no failed steps or tests, and its look
    for the steps the database keeps times out; meanwhile the brief's refresh caches the job's
    failed steps and tests. The red look publishes its read merged into what the refresh
    cached: the steps and the test ids are kept, in memory and in what the look gives."""
    import time

    from sortyard.lane.github import branch_of

    def red_look(g: Any, head: str) -> None:
        port = g.port
        for run in g.repo.runs[head]:
            key = (g.repo.full_name, run["id"])
            port._reads[key] = ("", {"failed_steps": [], "failed_tests": []})
            port._owns.pop(key, None)

            def refresh_then_time_out(*args: Any) -> None:
                reads = {"actions": "read", "checks": "read", "contents": "read"}
                token = port._logs_token(g.repo.full_name, time.monotonic() + 30, reads)
                port.head_ci(token, g.repo.full_name, branch_of("ITEM-1"))  # the refresh
                return None  # the database look timed out (`_kept` gives none)

            port._kept = refresh_then_time_out
            _, read = port._job_read(key[0], key[1], time.monotonic() + 30)
            for each in (read, port._reads[key][1]):
                assert each is not None
                assert each["failed_steps"] == [STEP[0]]
                assert [t["test"] for t in each["failed_tests"]] == [ONE_TEST]

    log = pytest_log(f"ERROR {ONE_TEST} - KeyError")
    made, _ = fix_brief(
        "fixing",
        {"finding": "a person's direction", "direction": "fix"},
        [("pytest (1)", "failure", log, {"steps": [STEP]})],
        after=red_look,
    )
    assert made["ci"]["failed_tests"] == [{"test": ONE_TEST, "job": "pytest (1)"}]


def test_a_red_read_after_one_that_timed_out_during_a_refresh_gives_the_refreshed_read() -> None:
    """A failed check's own read is published naming no failed steps or tests (an aggregate
    job's, say); a later red look's database look times out while the brief's refresh
    publishes the job's failed steps and test ids. That look, and every red look after it,
    gives the published steps and test ids: a red look's result is computed from the current
    read every time, never kept apart from it."""
    import time

    from sortyard.lane.github import branch_of

    def red_looks(g: Any, head: str) -> None:
        port, kept = g.port, g.port._kept
        for run in g.repo.runs[head]:
            key = (g.repo.full_name, run["id"])
            port._publish(key, ("", {"failed_steps": [], "failed_tests": []}), own=True)

            def refresh_then_time_out(*args: Any) -> None:
                reads = {"actions": "read", "checks": "read", "contents": "read"}
                token = port._logs_token(g.repo.full_name, time.monotonic() + 30, reads)
                port.head_ci(token, g.repo.full_name, branch_of("ITEM-1"))  # the refresh
                return None  # the database look timed out (`_kept` gives none)

            port._kept = refresh_then_time_out
            first = port._job_read(key[0], key[1], time.monotonic() + 30)[1]
            port._kept = kept
            later = [port._job_read(key[0], key[1], time.monotonic() + 30)[1] for _ in range(2)]
            for each in (first, *later):
                assert each is not None
                assert each["failed_steps"] == [STEP[0]]
                assert [t["test"] for t in each["failed_tests"]] == [ONE_TEST]

    log = pytest_log(f"ERROR {ONE_TEST} - KeyError")
    fix_brief(
        "fixing",
        {"finding": "a person's direction", "direction": "fix"},
        [("pytest (1)", "failure", log, {"steps": [STEP]})],
        after=red_looks,
    )


def test_a_cold_red_read_asks_for_each_job_s_detail_once() -> None:
    """On a cold cache, a red look's read of each failed job asks for the job's detail once,
    even when that reply names no `steps`: it is not asked for again, by the look or by the
    brief's refresh after it."""
    import time

    from sortyard.lane.github import branch_of

    detail = "actions/get-job-for-workflow-run"

    def cold_red_looks(g: Any, head: str) -> None:
        port, fetch = g.port, g.port._json
        port._reads.clear()
        port._jobs.clear()
        port._owns.clear()

        def without_steps(path: str, *args: Any) -> Any:
            said = fetch(path, *args)
            if "/actions/jobs/" in path and isinstance(said, dict):
                said = {k: v for k, v in said.items() if k != "steps"}
            return said

        port._json = without_steps
        before = len(g.fake.seen(detail))
        for run in g.repo.runs[head]:
            _, read = port._job_read(g.repo.full_name, run["id"], time.monotonic() + 30)
            assert read is not None and [t["test"] for t in read["failed_tests"]] == [ONE_TEST]
        reads = {"actions": "read", "checks": "read", "contents": "read"}
        token = port._logs_token(g.repo.full_name, time.monotonic() + 30, reads)
        port.head_ci(token, g.repo.full_name, branch_of("ITEM-1"))  # the brief's refresh
        asked = [s.path for s in g.fake.seen(detail)[before:]]
        for run in g.repo.runs[head]:
            assert len([p for p in asked if p.endswith(f"/jobs/{run['id']}")]) == 1, asked

    log = pytest_log(f"ERROR {ONE_TEST} - KeyError")
    fix_brief(
        "fixing",
        {"finding": "a person's direction", "direction": "fix"},
        [
            ("pytest (1)", "failure", log, {"steps": [STEP]}),
            ("pytest (2)", "failure", log, {"steps": [STEP]}),
        ],
        after=cold_red_looks,
    )


@requires_postgres
def test_a_job_listing_without_steps_keeps_the_detailed_reply_s_steps() -> None:
    """The run's job listing leaves out `steps` (GitHub's may): on a cold cache, the brief's
    refresh keeps and persists the failed steps of each job's detailed reply (the one read for
    its attempt, or read for the job when only the listing was had), never an empty list, and
    a later red look's read gives them."""
    from tests.kernel_db import database

    for connect in database():
        listed_without_steps(connect)


def listed_without_steps(connect: Callable[[], Any]) -> None:
    """`test_a_job_listing_without_steps_keeps_the_detailed_reply_s_steps`, on one database."""
    import time

    def cold(g: Any, head: str) -> None:
        with connect() as conn:
            for run in g.repo.runs[head]:
                conn.execute("DELETE FROM sortyard.check_run_read WHERE run_id = %s", (run["id"],))
        port, listed = g.port, g.port._listed

        def without_steps(*args: Any) -> Any:
            jobs, whole = listed(*args)
            return [{k: v for k, v in job.items() if k != "steps"} for job in jobs], whole

        port._listed = without_steps

    def kept(g: Any, head: str) -> None:
        for run in g.repo.runs[head]:
            key = (g.repo.full_name, run["id"])
            with connect() as conn:
                row = conn.execute(
                    "SELECT failure FROM sortyard.check_run_read WHERE run_id = %s", (run["id"],)
                ).fetchone()
            assert row is not None and row[0]["failed_steps"] == [STEP[0]], run["name"]
            assert g.port._reads[key][1]["failed_steps"] == [STEP[0]], run["name"]
        g.port._reads.clear()
        g.port._jobs.clear()
        g.port._owns.clear()
        for run in g.repo.runs[head]:
            key = (g.repo.full_name, run["id"])
            _, read = g.port._job_read(key[0], key[1], time.monotonic() + 30)
            assert read is not None and read["failed_steps"] == [STEP[0]], run["name"]

    log = pytest_log(f"ERROR {ONE_TEST} - KeyError")
    made, _ = fix_brief(
        "fixing",
        {"finding": "a person's direction", "direction": "fix"},
        [
            ("pytest (1)", "failure", log, {"steps": [STEP]}),
            ("pytest (2)", "failure", log, {"steps": [STEP]}),
        ],
        arrange=cold,
        connect=connect,
        after=kept,
    )
    assert {t["job"] for t in made["ci"]["failed_tests"]} == {"pytest (1)", "pytest (2)"}


@requires_postgres
def test_a_refreshed_read_keeps_the_failed_steps_kept_in_the_database() -> None:
    """A red look's read kept in the database (failed steps, a parse without ERROR ids) is
    refreshed by the brief's read with its tests, its failed steps kept, whether the brief's
    client read the row first or not."""
    from tests.kernel_db import database

    for connect in database():
        refreshed_in_database(connect, blind=False)
        refreshed_in_database(connect, blind=True)


def test_the_ci_section_of_a_brief_with_hundreds_of_jobs_stays_small() -> None:
    from sortyard.lane.github import CI_BYTES

    made, _ = fix_brief(
        "fixing-checks",
        {"finding": "checks failed: test", "failed": ["test"]},
        [(f"pytest ({n:03d}) " + "x" * 250, "cancelled", b"") for n in range(120)],
    )
    import json

    assert len(json.dumps(made["ci"], indent=2, sort_keys=True)) <= CI_BYTES
    assert "cancelled" in made["ci"]["more"]


def test_the_deployed_router_forwards_the_ci_read_to_the_repository_s_app() -> None:
    from sortyard.lane.github import Token
    from sortyard.services.github_apps import Apps

    seen: list[tuple[str, str]] = []

    class Client:
        def head_ci(self, token: Any, repository: str, branch: str) -> dict[str, Any]:
            seen.append((repository, branch))
            return {"head": None}

    routed = Client()
    apps: Apps[Any] = Apps(object(), {"routed": (["walwarden/*"], routed)})
    assert apps.head_ci(Token("t", "", {}), "walwarden/x", "sy/a@a1") == {"head": None}
    assert seen == [("walwarden/x", "sy/a@a1")]


# --- the adapter on this CI's shape (sy-ci-adapter-sharded-jobs) -------------------------------
# A pull request runs its tests in `pytest (k/n)` shards behind the gating `test` job; main runs
# them in one `full suite` job. When main is red, the CI adapter compares a pull request's failed
# tests with main's by test id, not by the job they failed in.

SHARD_RUN, MAIN_RUN = 88_001, 88_002
TEST_X = "tests/test_widget.py::test_counts_to_ten"
TEST_Y = "tests/test_widget.py::test_counts_to_eleven"


def _pytest_log(*failed: str) -> bytes:
    return (
        "===================== short test summary info =====================\n"
        + "".join(f"FAILED {test} - AssertionError: no\n" for test in failed)
        + f"=============== {len(failed)} failed, 12 passed in 1.00s ===============\n"
        + "##[error]Process completed with exit code 1.\n"
    ).encode()


GATE_LOG = (
    b"Run python scripts/ci/judge.py\npytest: failure\n"
    b"##[error]Process completed with exit code 1.\n"
)


OTHER_RUN = 88_003


def _shard(name: str, log: bytes | None, conclusion: str = "failure") -> tuple[str, str, Any]:
    return (name, conclusion, log)


def _sharded(
    *shards: tuple[str, str, bytes | None], base_jobs: tuple[Any, ...] = (), other: Any = ()
) -> list[str]:
    """Run the item through the kernel, its checking stays owned by the CI adapter on a fake
    GitHub, up to the base-green wait or the fix round. The pull request's CI run has the
    `pytest (k/n)` `shards` (name, conclusion, log) behind the failed gate `test`; main's CI run
    has `full suite` red on TEST_X (and `base_jobs`); `other` is another workflow's checks on
    main (name, conclusion, log). Returned: the states the item went through."""
    import asyncio

    from sortyard.kernel.states import load, shipped_text
    from sortyard.lane.github import CiAdapter
    from tests.test_item_workflow import kernel, until
    from tests.test_red_carries_failure import OnGitHub, world

    table = load(shipped_text())
    with world() as w:
        w.fake.granted["walwarden"]["actions"] = "read"
        w.fake.protect(w.repo, "main", [REQUIRED_CHECK])
        said = {"title": "", "summary": ""}
        base = w.repo.refs["refs/heads/main"]
        main = (("full suite", "failure", _pytest_log(TEST_X)), *base_jobs)
        for sha, run, jobs in ((base, MAIN_RUN, main), (w.open().head, SHARD_RUN, shards)):
            for name, conclusion, log in (
                ("checks", "success", b"ok\n"),
                *jobs,
                (REQUIRED_CHECK, "failure", GATE_LOG),
            ):
                w.fake.check(
                    w.repo,
                    sha,
                    name,
                    conclusion,
                    again=True,
                    output=said,
                    log=log,
                    workflow_run=run,
                )
        for name, conclusion, log in other:
            w.fake.check(
                w.repo, base, name, conclusion, output=said, log=log, workflow_run=OTHER_RUN
            )
        stop = {"outcome": "stuck", "detail": {"reason": "stop here"}}
        fakes = OnGitHub(script={"fixing-checks": [stop]}, ci=CiAdapter(w.port, w.target_of))

        async def scenario() -> list[str]:
            async with kernel(fakes, table) as k:
                await k.start(table=table)
                await until(
                    lambda: asyncio.sleep(0, fakes.states()),
                    lambda states: states[-1:] in (["waiting-on-base"], ["escalated"]),
                    "the base-green wait or the fix round",
                )
                if fakes.states()[-1] == "waiting-on-base":  # its owner is asked to wait
                    await until(
                        lambda: asyncio.sleep(0, fakes.calls_for("waiting-on-base")),
                        bool,
                        "the base-green wait dispatched",
                    )
                return fakes.states()

        states = asyncio.run(scenario())
        fixes = fakes.calls_for("fixing-checks")
        waits = fakes.calls_for("waiting-on-base")
        assert bool(fixes) != bool(waits), states  # one or the other, never both
        _seen.clear()
        _seen.extend([*fixes, *waits])
        return states


_seen: list[Any] = []


def _fixed_on(test: str) -> None:
    """The item went to a fix round whose call carries `test` among the failed tests."""
    from sortyard.kernel.item import RED_ON_BASE

    (fix,) = _seen
    assert fix["state"] == "fixing-checks", fix
    assert fix["detail"]["failed"] == [REQUIRED_CHECK]
    assert test in json.dumps(fix["detail"]["output"])
    assert RED_ON_BASE not in json.dumps(fix["detail"].get("need", ""))


def test_case_1_a_shard_failing_only_what_main_s_full_suite_fails_waits_for_the_base() -> None:
    from sortyard.lane.github import BASE_GREEN

    states = _sharded(
        ("pytest (1/4)", "success", b"ok\n"), ("pytest (2/4)", "failure", _pytest_log(TEST_X))
    )
    assert states[-2:] == ["checking", "waiting-on-base"], states
    (wait,) = _seen
    assert wait["detail"]["need"] == BASE_GREEN
    # The wait is on main's checks that failed the test: its CI run's `full suite` and gate.
    assert wait["detail"]["base_failed"] == ["full suite", REQUIRED_CHECK]


def test_case_2_a_shard_failing_a_test_main_passes_goes_to_a_fix() -> None:
    states = _sharded(
        ("pytest (1/4)", "success", b"ok\n"), ("pytest (2/4)", "failure", _pytest_log(TEST_Y))
    )
    assert "fixing-checks" in states and "waiting-on-base" not in states, states
    _fixed_on(TEST_Y)


# Each way the pull request's failed tests can be read in part leaves out a test of its own: no
# partial list is evidence that the head failed only what main fails (sy-ci-adapter-sharded-jobs).

MANY = [f"tests/test_many.py::test_{n}" for n in range(30)]


def test_a_shard_whose_new_failure_is_past_the_readers_cap_goes_to_a_fix() -> None:
    # Main fails the 30 shared tests too; a second shard's new failure is past the 30-test cap.
    many = (("pytest (3/4)", "failure", _pytest_log(*MANY)),)
    shared = ("pytest (1/4)", "failure", _pytest_log(TEST_X, *MANY[:29]))
    states = _sharded(shared, ("pytest (2/4)", "failure", _pytest_log(TEST_Y)), base_jobs=many)
    assert "waiting-on-base" not in states, states
    (fix,) = _seen
    assert fix["state"] == "fixing-checks"


def test_a_shard_whose_log_github_does_not_give_goes_to_a_fix() -> None:
    # A 404 on the second shard's log: what it failed is not known.
    states = _sharded(
        ("pytest (1/4)", "failure", _pytest_log(TEST_X)), ("pytest (2/4)", "failure", None)
    )
    assert "waiting-on-base" not in states, states
    (fix,) = _seen
    assert fix["state"] == "fixing-checks"


def test_a_shard_log_whose_count_says_more_than_it_names_goes_to_a_fix() -> None:
    # The count says two failed; the summary names one (an error, say, is not named).
    log = _pytest_log(TEST_X).replace(b"1 failed", b"1 failed, 1 error")
    states = _sharded(("pytest (2/4)", "failure", log))
    assert "waiting-on-base" not in states, states


def test_another_workflow_failing_the_test_on_main_is_no_evidence_for_the_ci_run() -> None:
    # Main's CI run passes TEST_Y; an optional workflow on main fails it.
    other = (("nightly extras", "failure", _pytest_log(TEST_Y)),)
    states = _sharded(("pytest (2/4)", "failure", _pytest_log(TEST_Y)), other=other)
    assert "fixing-checks" in states and "waiting-on-base" not in states, states
    _fixed_on(TEST_Y)
