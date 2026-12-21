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
    *shards: tuple[str, str, bytes | None],
    base_jobs: tuple[Any, ...] = (),
    other: Any = (),
    gate: bool = True,
    lost_page: bool = False,
) -> list[str]:
    """Run the item through the kernel, its checking stays owned by the CI adapter on a fake
    GitHub, up to the base-green wait or the fix round. The pull request's CI run has the
    `pytest (k/n)` `shards` (name, conclusion, log) behind the failed gate `test`; main's CI run
    has `full suite` red on TEST_X (and `base_jobs`); `other` is another workflow's checks on
    main (name, conclusion, log), of a workflow named otherwise than CI. Without `gate`, no check
    is configured and neither run has the gate `test`. With `lost_page`, the second page of a
    job listing is not found (404). Returned: the states the item went through."""
    import asyncio

    from sortyard.kernel.states import load, shipped_text
    from sortyard.lane.github import CiAdapter
    from tests.test_item_workflow import kernel, until
    from tests.test_red_carries_failure import OnGitHub, world

    table = load(shipped_text())
    with world() as w:
        w.fake.granted["walwarden"]["actions"] = "read"
        if gate:
            w.fake.protect(w.repo, "main", [REQUIRED_CHECK])
        said = {"title": "", "summary": ""}
        base = w.repo.refs["refs/heads/main"]
        main = (("full suite", "failure", _pytest_log(TEST_X)), *base_jobs)
        for sha, run, jobs in ((base, MAIN_RUN, main), (w.open().head, SHARD_RUN, shards)):
            for name, conclusion, log in (
                ("checks", "success", b"ok\n"),
                *jobs,
                *([(REQUIRED_CHECK, "failure", GATE_LOG)] if gate else []),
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
        w.fake.workflow_names[OTHER_RUN] = "Extras"  # another workflow than main's CI
        for name, conclusion, log in other:
            w.fake.check(
                w.repo,
                base,
                name,
                conclusion,
                again=True,
                output=said,
                log=log,
                workflow_run=OTHER_RUN,
            )
        if lost_page:  # the listing of the head's CI run's jobs: a later page GitHub has not
            w.fake.failed_job_pages[2] = 404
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


def test_with_no_checks_configured_another_workflow_on_main_is_no_evidence_either() -> None:
    # No required check and no gate: the head's failed shard is compared with main's CI run (the
    # one that ran its `checks` job), which passes TEST_Y; an optional workflow on main fails it.
    other = (("nightly extras", "failure", _pytest_log(TEST_Y)),)
    states = _sharded(("pytest (2/4)", "failure", _pytest_log(TEST_Y)), other=other, gate=False)
    assert "fixing-checks" in states and "waiting-on-base" not in states, states
    (fix,) = _seen
    assert TEST_Y in json.dumps(fix["detail"]["output"])


def test_with_no_checks_configured_a_shard_failing_only_what_main_fails_waits() -> None:
    from sortyard.lane.github import BASE_GREEN

    states = _sharded(("pytest (2/4)", "failure", _pytest_log(TEST_X)), gate=False)
    assert states[-2:] == ["checking", "waiting-on-base"], states
    (wait,) = _seen
    assert wait["detail"]["need"] == BASE_GREEN
    assert wait["detail"]["base_failed"] == ["full suite"]


# The base's corresponding CI run is told by its workflow, never by a job name another workflow
# shares, and the base's log read is of the very run compared (sy-ci-adapter-sharded-jobs).


def test_with_no_checks_configured_a_workflow_sharing_a_job_name_on_main_is_no_evidence() -> None:
    # An optional workflow on main has a `checks` job too, and its `nightly extras` fails TEST_Y;
    # main's CI run passes TEST_Y.
    other = (
        ("checks", "success", b"ok\n"),
        ("nightly extras", "failure", _pytest_log(TEST_Y)),
    )
    states = _sharded(("pytest (2/4)", "failure", _pytest_log(TEST_Y)), other=other, gate=False)
    assert "fixing-checks" in states and "waiting-on-base" not in states, states
    (fix,) = _seen
    assert TEST_Y in json.dumps(fix["detail"]["output"])


def test_a_newer_job_of_main_s_ci_name_in_another_workflow_is_not_read_for_it() -> None:
    # Main's CI `full suite` fails TEST_X only; an optional workflow's newer `full suite` job
    # fails TEST_Y. The shard fails TEST_Y: main's CI run passes it.
    other = (("full suite", "failure", _pytest_log(TEST_Y)),)
    states = _sharded(("pytest (2/4)", "failure", _pytest_log(TEST_Y)), other=other)
    assert "fixing-checks" in states and "waiting-on-base" not in states, states
    _fixed_on(TEST_Y)


def test_a_job_listing_ended_short_of_its_end_is_no_evidence_of_every_failed_test() -> None:
    # The head's CI run has more than a page of jobs: the first page shows a shard failing only
    # TEST_X (which main fails too); the second, not found (404), a shard failing TEST_Y.
    passing = tuple(_shard(f"lint ({n})", None, "success") for n in range(100))
    states = _sharded(
        ("pytest (1/4)", "failure", _pytest_log(TEST_X)),
        *passing,
        ("pytest (2/4)", "failure", _pytest_log(TEST_Y)),
        lost_page=True,
    )
    assert "fixing-checks" in states and "waiting-on-base" not in states, states


# --- the fix brief carries the head's CI failures (sy-fix-brief-carries-ci-failures) -----------
# Whenever an item enters fixing and its head has a finished CI run, the fix brief the launcher
# writes lists that run's failed test ids (pytest's FAILED and ERROR lines, every job, shards
# included), each with its job, and the jobs that timed out or were cancelled: the lane reads CI
# from GitHub as the App, once per brief and never kept; the fixer never does. A read that fails
# says so in the brief and never holds the fix.

BRIEF_X = "tests/test_widget.py::test_counts_to_ten"
BRIEF_Y = "tests/test_gadget.py::test_opens[slow]"
LOG_OP = "actions/download-job-logs-for-workflow-run"


def _actions_log(*lines: str) -> bytes:
    """A job log as Actions serves it (a byte-order mark, timestamps), with pytest's summary."""
    return (
        "﻿2026-12-20T09:00:00.0000000Z ============ short test summary info ============\n"
        + "".join(f"2026-12-20T09:00:01.0000000Z {line}\n" for line in lines)
        + f"2026-12-20T09:00:02.0000000Z ======= {len(lines)} failed, 12 passed in 1.00s =======\n"
    ).encode()


def _fix_brief(
    state: str,
    detail: dict[str, Any],
    checks: list[tuple[str, str | None, bytes]],
    *,
    run: int = 77,
    arrange: Any = None,
    twice: bool = False,
) -> tuple[dict[str, Any], str, Any]:
    """Launch the fix Job of ITEM-1, whose work branch head has `checks` (name, conclusion,
    log) in workflow run `run`, through the launcher wired as the runtime wires it: its CI read
    is the lane's CI adapter over the GitHub App's client. Given: the brief the Job was given,
    the head, and the fake GitHub (its requests)."""
    from sortyard.lane.github import CiAdapter
    from sortyard.lane.jobs import BRIEF_KEY
    from sortyard.lane.worker import job_name
    from sortyard.redaction import masked
    from sortyard.services.github_apps import Apps
    from tests.test_lane_worker import TENANT, call
    from tests.test_lane_worker import world as cluster
    from tests.test_red_carries_failure import world as github

    with github() as g, cluster() as w:
        g.fake.granted["walwarden"]["actions"] = "read"
        head = g.open().head
        for name, conclusion, log in checks:
            g.fake.check(g.repo, head, name, conclusion, log=log, again=True, workflow_run=run)
        if arrange is not None:
            arrange(g, head)
        w.ci_failures = CiAdapter(Apps(g.port), g.target_of).head_failures
        w.mask = masked  # as the service hands it in (services/kernel.py)
        w.launcher().launch(call("ITEM-1", state, 5, detail=detail))
        if twice:  # the owner's call again (a retry after a later step failed, say)
            w.launcher().launch(call("ITEM-1", state, 5, detail=detail))
        name = job_name(TENANT, "ITEM-1", 5)
        written: dict[str, Any] = json.loads(w.cluster.get("configmap", name)["data"][BRIEF_KEY])
        return written, head, g.fake


RED = {"finding": "checks failed: test", "failed": ["test"]}


def test_ci_case_1_red_checks_failing_two_tests_across_shards_the_brief_names_both() -> None:
    made, head, _ = _fix_brief(
        "fixing-checks",
        RED,
        [
            ("checks", "success", b"ok\n"),
            ("pytest (1/4)", "failure", _actions_log(f"FAILED {BRIEF_X} - AssertionError: 9")),
            ("pytest (2/4)", "failure", _actions_log(f"ERROR {BRIEF_Y} - KeyError: 'x'")),
            ("pytest (3/4)", "success", b"ok\n"),
            ("test", "failure", b"pytest: failure\n"),
        ],
    )
    ci = made["ci"]
    assert ci["head"] == head
    assert ci["failed_tests"] == [
        {"test": BRIEF_X, "job": "pytest (1/4)", "attempt": 1},
        {"test": BRIEF_Y, "job": "pytest (2/4)", "attempt": 1},
    ]
    assert ci["failed_jobs"] == [
        "pytest (1/4) (attempt 1)",
        "pytest (2/4) (attempt 1)",
        "test (attempt 1)",
    ]
    for said in (BRIEF_X, BRIEF_Y, "pytest (1/4)", "pytest (2/4)", "no GitHub access"):
        assert said in made["text"]
    assert "could not be read" not in made["text"]


def test_ci_case_2_a_directed_fix_carries_the_earlier_red_runs_failures() -> None:
    directed = {
        "finding": "a person's direction",
        "direction": "make the widget count to ten",
        "answered": {"answer": "direct"},
    }
    made, _, _ = _fix_brief(
        "fixing",
        directed,
        [("pytest (1/4)", "failure", _actions_log(f"FAILED {BRIEF_X} - AssertionError: 9"))],
    )
    assert made["ci"]["failed_tests"] == [{"test": BRIEF_X, "job": "pytest (1/4)", "attempt": 1}]
    assert "make the widget count to ten" in made["text"] and BRIEF_X in made["text"]


def test_ci_case_3_a_job_ended_by_timeout_is_named_as_timed_out() -> None:
    made, _, _ = _fix_brief(
        "fixing-checks",
        RED,
        [
            ("pytest (1/4)", "timed_out", b"2026-12-20T09:00:00Z running\n"),
            ("pytest (2/4)", "cancelled", b"2026-12-20T09:00:00Z running\n"),
            ("pytest (3/4)", "success", b"ok\n"),
        ],
    )
    assert made["ci"]["timed_out"] == ["pytest (1/4) (attempt 1)"]
    assert made["ci"]["cancelled"] == ["pytest (2/4) (attempt 1)"]
    assert '"timed_out": [\n    "pytest (1/4) (attempt 1)"' in made["text"]


def test_ci_case_4_no_finished_run_on_the_head_the_brief_says_so() -> None:
    from sortyard.lane.github import NO_FINISHED_RUN

    made, head, _ = _fix_brief(
        "fixing",
        {"findings": [{"key": "k", "text": "a review finding", "kind": "bug"}]},
        [("pytest (1/4)", "failure", b"x\n"), ("pytest (2/4)", None, b"")],
    )
    assert made["ci"] == {"head": head, "said": NO_FINISHED_RUN + head}
    assert NO_FINISHED_RUN + head in made["text"]


def test_ci_case_5_a_job_log_read_that_fails_is_said_with_what_was_read() -> None:
    from tests.fake_github import Fault

    def first_log_fails(g: Any, head: str) -> None:
        g.fake.fail_next(Fault(502), operation=LOG_OP)

    made, _, fake = _fix_brief(
        "fixing-checks",
        RED,
        [
            ("pytest (1/4)", "failure", _actions_log(f"FAILED {BRIEF_X} - AssertionError")),
            ("pytest (2/4)", "failure", _actions_log(f"FAILED {BRIEF_Y} - KeyError")),
        ],
        arrange=first_log_fails,
    )
    ci = made["ci"]
    # What was read: the second shard's test; and the line for the one that was not.
    assert ci["failed_tests"] == [{"test": BRIEF_Y, "job": "pytest (2/4)", "attempt": 1}]
    assert "CI failures could not be read in full: pytest (1/4): log not read (502" in made["text"]
    # Exactly one request for each job's log: the failed one is not asked again.
    paths = [seen.path for seen in fake.seen(LOG_OP)]
    assert len(paths) == len(set(paths)) == 2, paths


def test_ci_a_failed_read_of_the_head_never_holds_the_fix() -> None:
    from tests.fake_github import Fault

    def checks_fail(g: Any, head: str) -> None:
        g.fake.fail_next(*[Fault(404)] * 1, operation="checks/list-for-ref")

    made, _, _ = _fix_brief(
        "fixing-checks", RED, [("pytest (1/4)", "failure", b"x\n")], arrange=checks_fail
    )
    assert "CI failures could not be read in full: CI on the head was not read" in made["text"]


# --- the same, through the lane's own workflow (the runtime world: the kernel service, the API,
# the engine and Postgres, over the fake GitHub and cluster): red checks, and a person's
# direction, each dispatch a fix Job, and the brief that Job is given carries the head's CI.

SECRET_ID = "tests/test_tokens.py::test_reads[" + "x" * 270 + "ghp_" + "A1b2C3d4" * 6 + "]"


def _admit_red(tmp_path: Any, jobs: list[tuple[str, str, bytes]], done: Any, always: bool) -> Any:
    """Admit ITEM-1, whose heads fail `test` beside `jobs` (once, or `always`), and drive the
    lane until `done(w)`. Given: the brief of every Job run, the item's path and its head."""
    import asyncio

    from tests.runtime_harness import Service, drive, world

    async def scenario() -> tuple[list[dict[str, Any]], list[str], str]:
        async with world(tmp_path, adopted=None) as w:
            w.fake.granted["walwarden"]["actions"] = "read"
            (w.red_always if always else w.red_once).add("ITEM-1")
            w.red_jobs["ITEM-1"] = jobs
            admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add feature")
            assert admitted.status == 201, admitted.body
            service = Service(w)
            try:
                try:
                    await drive(w, service, lambda: done(w), "the fix Job")
                except AssertionError as error:
                    raise AssertionError(f"{error}; path {w.path('ITEM-1')}") from None
            finally:
                await service.kill()
            (pull,) = w.repo.pulls
            return list(w.ran), w.path("ITEM-1"), str(pull.head)

    return asyncio.run(scenario())


def _first_fix(w: Any) -> bool:
    return any(brief["mode"] == "fix" for brief in w.ran)


@requires_postgres
def test_ci_red_checks_through_the_lane_the_fix_job_s_brief_names_tests_jobs_and_timeouts(
    tmp_path: Any,
) -> None:
    """CASE 1, 3 and the mask: red checks send the item to a fix, and the brief its Job is given
    names the failed tests of every shard with their jobs, the timed-out job, and a test id
    that carries a credential near the cap masked whole, never a part of it."""
    jobs = [
        ("pytest (1/4)", "failure", _actions_log(f"FAILED {BRIEF_X} - AssertionError: 9")),
        ("pytest (2/4)", "failure", _actions_log(f"ERROR {BRIEF_Y} - KeyError: 'x'")),
        ("pytest (3/4)", "timed_out", b"2026-12-20T09:00:00Z running\n"),
        ("pytest (4/4)", "failure", _actions_log(f"FAILED {SECRET_ID} - leaked")),
    ]
    ran, path, _ = _admit_red(tmp_path, jobs, _first_fix, always=False)
    (fix, *_) = [brief for brief in ran if brief["mode"] == "fix"]
    assert "fixing-checks" in path, path
    ci = fix["ci"]
    assert {"test": BRIEF_X, "job": "pytest (1/4)", "attempt": 1} in ci["failed_tests"]
    assert {"test": BRIEF_Y, "job": "pytest (2/4)", "attempt": 1} in ci["failed_tests"]
    assert ci["timed_out"] == ["pytest (3/4) (attempt 1)"]
    assert BRIEF_X in fix["text"] and "pytest (3/4)" in fix["text"]
    secret = "A1b2C3d4" * 6
    for cut in range(8, len(secret) + 1):  # no part of the credential is in the brief
        assert ("ghp_" + secret[:cut]) not in json.dumps(fix), cut
    (masked,) = [t for t in ci["failed_tests"] if t["job"] == "pytest (4/4)"]
    assert "ghp_" not in masked["test"] and len(masked["test"]) <= 300


CI_APP = {"id": 15368, "slug": "github-actions"}


def test_ci_a_successful_suite_of_another_app_finishing_later_does_not_hide_the_red_run() -> None:
    """The lane's CI is the suite of its required check, from the App branch protection requires
    of it: another App's suite reporting the same required context, successful and finishing
    after the red run, is never the run the brief reads."""

    def other_app_later(g: Any, head: str) -> None:
        g.fake.protect(g.repo, "main", ["test"])
        g.repo.required_apps["test"] = CI_APP["id"]
        for run in g.repo.runs[head]:
            run["app"] = dict(CI_APP)
        other = {"id": 99001, "slug": "another-ci"}
        g.fake.check(
            g.repo, head, "test", "success", log=b"ok\n", again=True, workflow_run=88, app=other
        )

    made, _, fake = _fix_brief(
        "fixing-checks",
        RED,
        [
            ("pytest (1/4)", "failure", _actions_log(f"FAILED {BRIEF_X} - AssertionError: 9")),
            ("test", "failure", b"pytest: failure\n"),
        ],
        arrange=other_app_later,
    )
    assert made["ci"]["failed_tests"] == [{"test": BRIEF_X, "job": "pytest (1/4)", "attempt": 1}]
    assert made["ci"]["failed_jobs"] == ["pytest (1/4) (attempt 1)", "test (attempt 1)"]
    assert BRIEF_X in made["text"]
    assert len(fake.seen(LOG_OP)) == 2  # the red suite's failed jobs' logs, read


def test_ci_two_jobs_sharing_a_name_in_one_run_are_both_read() -> None:
    """Two jobs of one run with one display name (running at once) are two jobs: each log is
    read once, and both jobs' failures are in the brief."""

    def same_name(g: Any, head: str) -> None:
        log = _actions_log(f"FAILED {BRIEF_Y} - KeyError")
        g.fake.check(
            g.repo, head, "pytest", "failure", log=log, again=True, workflow_run=77, took=5
        )

    made, _, fake = _fix_brief(
        "fixing-checks",
        RED,
        [("pytest", "failure", _actions_log(f"FAILED {BRIEF_X} - AssertionError: 9"))],
        arrange=same_name,
    )
    assert made["ci"]["failed_tests"] == [
        {"test": BRIEF_X, "job": "pytest", "attempt": 1},
        {"test": BRIEF_Y, "job": "pytest", "attempt": 1},
    ]
    paths = [seen.path for seen in fake.seen(LOG_OP)]
    assert len(paths) == len(set(paths)) == 2, paths


def test_ci_a_same_named_job_starting_after_another_ended_in_one_attempt_is_its_own_job() -> None:
    """A job that starts after a same-named job of the same workflow attempt ended is a second
    job, not a re-run: the first one's failure and the second one's timeout are both in the
    brief, each log read."""

    def after(g: Any, head: str) -> None:
        log = b"2026-12-20T09:00:00Z running\n"
        g.fake.check(g.repo, head, "pytest", "timed_out", log=log, again=True, workflow_run=77)

    made, _, fake = _fix_brief(
        "fixing-checks",
        RED,
        [("pytest", "failure", _actions_log(f"FAILED {BRIEF_X} - AssertionError: 9"))],
        arrange=after,
    )
    assert made["ci"]["failed_tests"] == [{"test": BRIEF_X, "job": "pytest", "attempt": 1}]
    assert made["ci"]["timed_out"] == ["pytest (attempt 1)"]
    assert len({seen.path for seen in fake.seen(LOG_OP)}) == 2


def test_ci_no_job_replaces_another_a_re_run_and_the_job_not_re_run_are_both_listed() -> None:
    """Two failed `pytest` jobs in attempt 1 of one workflow run; one is re-run in attempt 2 and
    fails again, and the one not re-run has null started_at and completed_at in its check run
    (as GitHub's schema permits). No job replaces another: both attempt-1 failures and the
    re-run's are listed, each with its job's name and attempt, and every failed job's log is
    read once."""
    x = _actions_log(f"FAILED {BRIEF_X} - AssertionError: 9")
    y = _actions_log(f"FAILED {BRIEF_Y} - KeyError")

    def rerun(g: Any, head: str) -> None:
        g.fake.check(g.repo, head, "pytest", "failure", log=y, again=True, workflow_run=77)
        g.repo.runs[head][-1].update(at=None, started=None)  # null started_at, completed_at
        g.fake.check(
            g.repo, head, "pytest", "failure", log=x, again=True, workflow_run=77, attempt=2
        )

    made, _, fake = _fix_brief("fixing-checks", RED, [("pytest", "failure", x)], arrange=rerun)
    ci = made["ci"]
    assert sorted(ci["failed_tests"], key=lambda t: (t["attempt"], t["test"])) == [
        {"test": BRIEF_Y, "job": "pytest", "attempt": 1},
        {"test": BRIEF_X, "job": "pytest", "attempt": 1},
        {"test": BRIEF_X, "job": "pytest", "attempt": 2},
    ]
    assert sorted(ci["failed_jobs"]) == [
        "pytest (attempt 1)",
        "pytest (attempt 1)",
        "pytest (attempt 2)",
    ]
    assert "unread" not in ci and "could not be read" not in made["text"]
    paths = [seen.path for seen in fake.seen(LOG_OP)]
    assert len(paths) == len(set(paths)) == 3, paths


def test_ci_a_same_named_job_whose_reply_leaves_out_its_attempt_is_never_taken_for_a_re_run() -> (
    None
):
    """GitHub may leave `run_attempt` out of a job's reply. Two same-named jobs that failed at
    once in attempt 1, one reply without its attempt, while another job re-ran in attempt 2 (the
    run's latest): the run's latest attempt is not that job's, so neither is taken for a re-run
    of the other. Both logs are read and both failures are in the brief."""

    def overlapping(g: Any, head: str) -> None:
        workflow = g.fake.workflow(g.repo, ".github/workflows/ci.yml", name="CI")
        run = g.fake.workflow_run(g.repo, workflow, "failure", head=head, attempt=2)
        x = _actions_log(f"FAILED {BRIEF_X} - AssertionError: 9")
        y = _actions_log(f"FAILED {BRIEF_Y} - KeyError")
        g.fake.check(g.repo, head, "pytest", "failure", log=x, again=True, workflow_run=run)
        bare = g.repo.runs[head][-1]["id"]
        g.fake.check(g.repo, head, "pytest", "failure", log=y, again=True, workflow_run=run, took=5)
        g.fake.check(
            g.repo, head, "lint", "failure", log=b"x\n", again=True, workflow_run=run, attempt=2
        )
        g.fake.bare_attempts.add(bare)

    made, _, fake = _fix_brief("fixing-checks", RED, [], arrange=overlapping)
    assert sorted(t["test"] for t in made["ci"]["failed_tests"]) == sorted([BRIEF_X, BRIEF_Y])
    assert "unread" not in made["ci"] and len({seen.path for seen in fake.seen(LOG_OP)}) == 3


def test_ci_a_log_that_breaks_after_its_failures_keeps_them_and_says_why() -> None:
    """A download that ends before its length keeps the tests read before the break, and the
    brief says the log was not read in full."""

    def short(g: Any, head: str) -> None:
        g.fake.short_logs = True

    made, _, _ = _fix_brief(
        "fixing-checks",
        RED,
        [("pytest (1/4)", "failure", _actions_log(f"FAILED {BRIEF_X} - AssertionError: 9"))],
        arrange=short,
    )
    assert made["ci"]["failed_tests"] == [{"test": BRIEF_X, "job": "pytest (1/4)", "attempt": 1}]
    assert "CI failures could not be read in full: pytest (1/4): log not read" in made["text"]


def test_ci_failures_past_the_cap_are_counted_in_the_brief() -> None:
    """A log with more failed tests than the brief lists: the brief says how many more."""
    from sortyard.lane.github import CI_TESTS

    many = [f"FAILED tests/test_many.py::test_{n} - x" for n in range(CI_TESTS + 12)]
    made, _, _ = _fix_brief(
        "fixing-checks", RED, [("pytest (1/4)", "failure", _actions_log(*many))]
    )
    assert len(made["ci"]["failed_tests"]) == CI_TESTS
    assert made["ci"]["more"]["failed_tests"] == "12 more, not listed"


def test_ci_a_failure_on_a_line_too_long_to_read_whole_is_counted_in_the_brief() -> None:
    """A FAILED line whose parameter runs past what a line is read by (cut before its closing
    bracket) names a failure the brief does not list: the brief says one more, never nothing."""
    from sortyard.services.check_output import LINE_HEAD

    long = f"FAILED tests/test_big.py::test_p[{'x' * (LINE_HEAD + 10)}] - x"
    made, _, _ = _fix_brief("fixing-checks", RED, [("pytest (1/4)", "failure", _actions_log(long))])
    assert made["ci"]["failed_tests"] == []
    assert made["ci"]["more"]["failed_tests"] == "1 more, not listed"


def test_ci_distinct_tests_sharing_their_first_characters_are_each_listed() -> None:
    """Two test ids alike in their first 300 characters are two tests: each is in the brief."""
    stem = "tests/test_long.py::test_p[" + "y" * 320
    made, _, _ = _fix_brief(
        "fixing-checks",
        RED,
        [("pytest (1/4)", "failure", _actions_log(f"FAILED {stem}a]", f"FAILED {stem}b]"))],
    )
    assert len(made["ci"]["failed_tests"]) == 2


def test_ci_a_launch_called_again_once_its_brief_is_written_reads_no_ci_again() -> None:
    """The owner's call again for a dispatch whose brief is written: no CI request again."""
    made, _, fake = _fix_brief(
        "fixing-checks",
        RED,
        [("pytest (1/4)", "failure", _actions_log(f"FAILED {BRIEF_X} - AssertionError: 9"))],
        twice=True,
    )
    assert made["ci"]["failed_tests"] == [{"test": BRIEF_X, "job": "pytest (1/4)", "attempt": 1}]
    assert len(fake.seen(LOG_OP)) == 1
    assert len(fake.seen("checks/list-for-ref")) == 1


def test_ci_github_answering_502_to_every_read_never_holds_the_launch_past_its_budget() -> None:
    """A GitHub that answers 502 to the branch read: the brief says CI was not read, and the
    read, its retries included, took no longer than its own budget."""
    import time

    from sortyard.services.check_output import CI_SECONDS
    from tests.fake_github import Fault

    def down(g: Any, head: str) -> None:
        g.fake.fail_next(*[Fault(502)] * 50, operation="repos/get-branch")

    began = time.monotonic()
    made, _, _ = _fix_brief(
        "fixing-checks", RED, [("pytest (1/4)", "failure", b"x\n")], arrange=down
    )
    assert time.monotonic() - began < CI_SECONDS + 5
    assert "CI failures could not be read in full: CI on the head was not read" in made["text"]


def test_ci_github_answering_502_to_every_check_listing_never_holds_the_launch() -> None:
    """The check-run listing, like the branch read, is held to the CI read's own budget, its
    retries included: a GitHub that answers 502 to every listing never holds the launch."""
    import time

    from sortyard.services.check_output import CI_SECONDS
    from tests.fake_github import Fault

    def down(g: Any, head: str) -> None:
        g.fake.fail_next(*[Fault(502)] * 50, operation="checks/list-for-ref")

    began = time.monotonic()
    made, _, _ = _fix_brief(
        "fixing-checks", RED, [("pytest (1/4)", "failure", b"x\n")], arrange=down
    )
    assert time.monotonic() - began < CI_SECONDS + 5
    assert "CI failures could not be read in full: CI on the head was not read" in made["text"]


def test_ci_github_answering_slowly_dripping_502s_never_holds_the_launch() -> None:
    """A GitHub whose 502 replies drip their bodies (never idle long enough for a socket
    timeout), to the branch read and every try of it: the read ends within its own budget."""
    import time

    from sortyard.services.check_output import CI_SECONDS
    from tests.fake_github import Fault

    def slow(g: Any, head: str) -> None:
        g.fake.fail_next(*[Fault(502, drip=0.5)] * 20, operation="repos/get-branch")

    began = time.monotonic()
    made, _, _ = _fix_brief(
        "fixing-checks", RED, [("pytest (1/4)", "failure", b"x\n")], arrange=slow
    )
    assert time.monotonic() - began < CI_SECONDS + 5
    assert "CI failures could not be read in full: CI on the head was not read" in made["text"]


def test_ci_error_lines_are_read_for_the_brief_only_never_for_check_routing() -> None:
    """The check-state adapter's evidence reads FAILED lines as before: an ERROR line is the
    fix brief's alone (check routing is out of scope)."""
    from sortyard.services.check_output import Summaries, failure

    log = _actions_log(f"ERROR {BRIEF_Y} - KeyError").decode()
    assert failure(log, [])["failed_tests"] == []
    brief = Summaries(brief=True)
    brief.feed(log.encode())
    assert [t["test"] for t in brief.close()] == [BRIEF_Y]


@requires_postgres
def test_ci_a_person_s_direction_through_the_lane_carries_the_red_run_on_the_head(
    tmp_path: Any,
) -> None:
    """CASE 2: red checks send the item to a fix that answers stuck; a person's direction sends
    it to a fix again, and the brief that directed fix Job is given carries the failures of the
    red run on its head."""
    import asyncio

    from tests.runtime_harness import Service, drive, world

    jobs = [("pytest (1/4)", "failure", _actions_log(f"FAILED {BRIEF_X} - AssertionError: 9"))]
    actions = {"build": "commit:feature.txt", "fix": "stuck-until-answered:fix.txt"}

    def fixes(w: Any) -> list[dict[str, Any]]:
        return [brief for brief in w.ran if brief["mode"] == "fix"]

    async def scenario() -> tuple[dict[str, Any], str]:
        async with world(tmp_path, adopted=None, actions=actions) as w:
            w.fake.granted["walwarden"]["actions"] = "read"
            w.red_once.add("ITEM-1")
            w.red_jobs["ITEM-1"] = jobs
            admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add feature")
            assert admitted.status == 201, admitted.body
            service = Service(w)
            try:
                escalated = lambda: w.states().get("ITEM-1") == "escalated"  # noqa: E731
                await drive(w, service, escalated, "the stuck fix")
                (pull,) = w.repo.pulls
                head = str(pull.head)
                sent = {"answer": "direct", "reason": "make the widget count to ten"}
                reply = w.api.ws("POST", "/items/ITEM-1/requests", "operator", sent)
                assert reply.status in (200, 201, 202), reply.body
                try:
                    await drive(w, service, lambda: len(fixes(w)) == 2, "the directed fix")
                except AssertionError as error:
                    raise AssertionError(f"{error}; path {w.path('ITEM-1')}") from None
            finally:
                await service.kill()
            return fixes(w)[-1], head

    directed, head = asyncio.run(scenario())
    assert "make the widget count to ten" in directed["text"], directed["text"]
    # The head the directed fix was sent on (the branch may have been brought up to its base
    # since the stuck fix: still red, as the item's own code is what fails).
    assert len(directed["ci"]["head"]) == 40 and head
    assert {"test": BRIEF_X, "job": "pytest (1/4)", "attempt": 1} in directed["ci"]["failed_tests"]
    assert BRIEF_X in directed["text"]


def test_ci_a_stalled_attempt_lookup_never_starves_the_failed_jobs_log() -> None:
    """ci-attempt-lookup-starves-logs: the job's attempt lookup stalls (a reply that drips past
    the CI read's whole budget) while its log endpoint is healthy. The log is read first, so
    the failed test is listed (without its attempt), and the read stays within its budget."""
    import time

    from sortyard.services.check_output import CI_SECONDS
    from tests.fake_github import Fault

    def stall(g: Any, head: str) -> None:
        g.fake.fail_next(*[Fault(200, drip=1.0)] * 5, operation="actions/get-job-for-workflow-run")

    began = time.monotonic()
    made, _, fake = _fix_brief(
        "fixing-checks",
        RED,
        [("pytest (1/4)", "failure", _actions_log(f"FAILED {BRIEF_X} - AssertionError: 9"))],
        arrange=stall,
    )
    assert time.monotonic() - began < CI_SECONDS + 5
    assert len(fake.seen(LOG_OP)) == 1
    assert made["ci"]["failed_tests"] == [{"test": BRIEF_X, "job": "pytest (1/4)", "attempt": None}]
    assert made["ci"]["failed_jobs"] == ["pytest (1/4)"]
    assert BRIEF_X in made["text"] and "could not be read" not in made["text"]
