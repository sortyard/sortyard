"""Acceptance (sy-ci-readable-failure-not-unavailable): a readable failure is red, not unavailable.

A failed check whose log GitHub returns and which names failing tests is red for the change: the
red finding carries those tests (and the run's summary line) in its read output, so the item goes
to a fix round whose brief has them, never output-unavailable, whatever another failed check's
read said. Actions' log begins with a byte-order mark, which hides no line from the reader.
Output-unavailable is kept for logs GitHub does not return (404, 410). A long log keeps its tail,
and the summary line read from the whole stream is in the finding even when later steps pushed
it out of that tail. What the log said stays under the detail's `output` (sy-ci-logs-withheld):
the finding's text names the failed checks only.

Seen on sy-refusal-after-findings-waive (PR #376, run 49505432622): the test job failed with two
readable pytest failures and the item stopped as output-unavailable, fault pipeline.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from sortyard.kernel.item import LIMIT_STATUS, OUTPUT_UNAVAILABLE, RED_ON_BASE
from sortyard.lane.github import CHECKS_FAILED, UNREAD_LOOKS, CiAdapter, readable
from sortyard.lane.worker import FIX, Work, WorkerConfig, brief
from sortyard.services.check_output import BEHIND, READS
from tests.fake_github import Fault
from tests.test_item_workflow import stopped_or_merged
from tests.test_lane_github import LANE, REPO, World, red_world
from tests.test_red_carries_failure import TABLE, Looks, OnGitHub, ci_on, world

ONE = "tests/test_review_refused.py::test_a_refusal_after_findings_is_waived"
TWO = "tests/test_review_refused.py::test_waive_keeps_the_findings[merge]"
TOTAL = "2 failed, 2981 passed, 14 skipped in 312.45s (0:05:12)"
STAMP = "2026-12-15T09:41:07.1234567Z "
DOWNLOAD = "actions/download-job-logs-for-workflow-run"


def actions_log(*lines: str) -> bytes:
    """A job log as Actions serves it: a byte-order mark, each line timestamped, pytest's
    colours."""
    return ("﻿" + "".join(f"{STAMP}{line}\n" for line in lines)).encode()


PYTEST = (
    "\x1b[36m===================== short test summary info =====================\x1b[0m",
    f"\x1b[31mFAILED\x1b[0m {ONE} - AssertionError: assert 'refused' == 'waived'",
    f"\x1b[31mFAILED\x1b[0m {TWO} - KeyError: 'findings'",
    f"\x1b[31m================= {TOTAL} =================\x1b[0m",
    "##[error]Process completed with exit code 1.",
)
# On CI pytest prints each entry's whole message: continuation lines, blank, indented or not,
# between the entries (as in PR #376's log), and the second entry is read too.
THREE = "tests/test_trace.py::test_a_trace_runs_the_same_on_version_8_and_on_level_9[verify-blocks]"
MULTILINE = (
    "\x1b[36m===================== short test summary info =====================\x1b[0m",
    f"\x1b[31mFAILED\x1b[0m {ONE} - AssertionError: assert {{'a': 1}} == {{'a': 2}}",
    "  ",
    "  Differing items:",
    "  {'a': 1} != {'a': 2}",
    "",
    "Full diff:",
    f"\x1b[31mFAILED\x1b[0m {THREE} - AssertionError: traces differ",
    "  assert [1, 2] == [1, 3]",
    f"\x1b[31m================= {TOTAL} =================\x1b[0m",
    "##[error]Process completed with exit code 1.",
    "FAILED not/a/test.py::after_the_summary - printed by a later step",
)
QUIET_TOTAL = "1 failed, 40 passed in 3.20s"
QUIET = (
    "=========================== short test summary info ============================",
    f"FAILED {ONE} - AssertionError",
    QUIET_TOTAL,
    "##[error]Process completed with exit code 1.",
)
CALL = {"tenant": "acme", "item": "ITEM-1", "state": "checking", "dispatch": 4}


def stay(state: str = "checking") -> dict[str, Any]:
    return {"outcomes": sorted(TABLE.states[state].next)}


def look(ci: CiAdapter, cause: str = "outcome") -> Any:
    return ci.observe({**CALL, "cause": cause, "detail": stay()})


def read(red: Any, check: str = "test") -> dict[str, Any]:
    """What the red finding read from `check`'s log: its failed tests and summary line."""
    (entry,) = [e for e in red.detail["output"]["checks"] if e.get("check") == check]
    failure = entry["failure"]
    return {"tests": [t["test"] for t in failure["failed_tests"]], **failure, "entry": entry}


def test_case_1_a_failed_test_job_naming_pytest_failures_is_red_with_them_in_the_finding() -> None:
    with world() as w:
        _, head = red_world(
            w,
            ["test"],
            output={"title": "", "summary": ""},
            log=actions_log(
                *(f"tests/test_{n}.py ....................  [ {n}%]" for n in range(100)), *PYTEST
            ),
        )
        ci = ci_on(w, Looks())
        red = look(ci)
        assert red.outcome == "red", red.detail
        assert red.detail["finding"] == CHECKS_FAILED + "test"
        assert read(red)["tests"] == [ONE, TWO] and read(red)["summary_line"] == TOTAL
        assert red.detail["failed"] == ["test"] and readable(red.detail["output"])
        # The look at the limit answers the same: red, never output-unavailable.
        assert look(ci_on(w, Looks()), LIMIT_STATUS).outcome == "red"
        # Through the item: the checking stay goes to a fix round whose brief has the tests.
        fakes = OnGitHub(
            script={"fixing-checks": [{"outcome": "stuck", "detail": {"reason": "stop here"}}]},
            ci=ci_on(w, Looks()),
        )
        assert stopped_or_merged(fakes, TABLE) == "escalated"
        assert fakes.states()[3:5] == ["checking", "fixing-checks"]
        assert OUTPUT_UNAVAILABLE not in [e.get("outcome") for e in fakes.events]
        (fix,) = fakes.calls_for("fixing-checks")
        assert fix["detail"]["head"] == head and fix["detail"]["failed"] == ["test"]
        config = WorkerConfig(agents={"build": ["a"], "fix": ["a"], "review": ["a"]})
        made = brief(FIX, Work(LANE, REPO, {"outcome": "o"}), dict(fix), config)
        assert ONE in made["text"] and TWO in made["text"] and TOTAL in made["text"]


def test_case_1_a_readable_failure_is_red_though_another_failed_checks_log_is_not_given() -> None:
    with world() as w:
        _, head = red_world(
            w, ["test"], output={"title": "T", "summary": "S"}, log=actions_log(*PYTEST)
        )
        # A second failed check GitHub gives no log for (not an Actions job, say).
        w.fake.check(w.repo, head, "lint", "failure", output={"title": "L", "summary": "S"})
        red = look(ci_on(w, Looks()))
        assert red.outcome == "red", red.detail
        assert red.detail["failed"] == ["lint", "test"]
        assert read(red)["tests"] == [ONE, TWO] and readable(red.detail["output"])
        # Entries whose names were left out carry only their indices: each is judged on its own,
        # so a later one naming no test does not hide the earlier one's named failure.
        entries = [
            {k: v for k, v in e.items() if k != "check"} for e in red.detail["output"]["checks"]
        ]
        bare = {"index": 2, "conclusion": "failure", "log": "x", "failure": {"failed_tests": []}}
        assert readable({"checks": [*reversed(entries), bare]})
        (lint,) = [e for e in red.detail["output"]["checks"] if e.get("check") == "lint"]
        assert "failure" not in lint  # GitHub gave no log for it


def test_case_1_entries_with_multiline_messages_all_name_their_tests() -> None:
    with world() as w:
        red_world(w, ["test"], output={"title": "", "summary": ""}, log=actions_log(*MULTILINE))
        red = look(ci_on(w, Looks()))
        assert red.outcome == "red", red.detail
        assert read(red)["tests"] == [ONE, THREE] and read(red)["summary_line"] == TOTAL


def unread_twice(w: World, status: int) -> Any:
    """GitHub answers `status` for the log at both looks: output-unavailable at the second."""
    w.fake.fail_next(
        Fault(status, message="Gone"), Fault(status, message="Gone"), operation=DOWNLOAD
    )
    ci = ci_on(w, Looks())
    first = look(ci)
    assert first.outcome is None and "read again next" in first.detail["waiting"]
    return look(ci)


def test_case_2_a_failed_job_whose_log_github_answers_404_or_410_for_is_output_unavailable() -> (
    None
):
    for status in (404, 410):
        with world() as w:
            red_world(w, ["test"], output={"title": "T", "summary": "S"}, log=actions_log(*PYTEST))
            seen = unread_twice(w, status)
            assert seen.outcome == OUTPUT_UNAVAILABLE, (status, seen.detail)
            assert seen.detail["fault"] == "pipeline" and seen.detail["failed"] == ["test"]
            assert not readable(seen.detail["output"])
            (entry,) = seen.detail["output"]["checks"]
            assert "failure" not in entry and entry["log"].startswith("output unavailable: ")
    # A job GitHub has no log for at all (404 on the job and its log) is the same.
    with world() as w:
        red_world(w, ["test"], output={"title": "T", "summary": "S"})
        ci = ci_on(w, Looks())
        assert look(ci).outcome is None
        assert look(ci).outcome == OUTPUT_UNAVAILABLE


def test_case_3_a_long_readable_log_keeps_its_tail_and_the_summary_line_in_the_finding() -> None:
    cleanup = [f"Post job cleanup: removing container sortyard-ci-{n:05d}" for n in range(30_000)]
    noise = [
        f"tests/test_{n % 400}.py ........................................ [ 50%]"
        for n in range(40_000)
    ]
    log = actions_log(*noise, *PYTEST, *cleanup)
    assert len(log) > 3_000_000
    with world() as w:
        red_world(w, ["test"], output={"title": "T", "summary": "S"}, log=log)
        red = look(ci_on(w, Looks()))
        assert red.outcome == "red", red.detail
        assert read(red)["tests"] == [ONE, TWO] and read(red)["summary_line"] == TOTAL
        entry = read(red)["entry"]
        # The log's tail is kept: its last line, cut before.
        assert entry["log"].rstrip().endswith(cleanup[-1]) and "cut" in entry["log"]
        assert TOTAL not in entry["log"]  # the summary was pushed out of the tail kept
    # pytest -q's plain count, with no rules, is the summary line too.
    with world() as w:
        red_world(
            w, ["test"], output={"title": "T", "summary": "S"}, log=actions_log(*QUIET, *cleanup)
        )
        red = look(ci_on(w, Looks()))
        assert red.outcome == "red", red.detail
        assert read(red)["tests"] == [ONE] and read(red)["summary_line"] == QUIET_TOTAL
        assert QUIET_TOTAL not in read(red)["entry"]["log"]


# sy-ci-readable-failure-not-unavailable-finding-d939d4822b39a7f5: pytest's short summary read
# whole, and its quiet total kept, on log shapes replayed through the lane's look.
REPORT = (
    "=========================== short test summary info ============================",
    f"FAILED {ONE} - AssertionError: reports differ",
    "  === actual report ===",
    "  {'checks': []}",
    f"FAILED {TWO} - KeyError: 'findings'",
    f"================= {TOTAL} =================",
    "##[error]Process completed with exit code 1.",
)
SUBTESTS_TOTAL = "2 failed, 2 subtests passed in 3.20s"


def test_finding_case_1_an_indented_rule_continues_an_entry_and_both_tests_are_read() -> None:
    with world() as w:
        red_world(w, ["test"], output={"title": "", "summary": ""}, log=actions_log(*REPORT))
        red = look(ci_on(w, Looks()))
        assert red.outcome == "red", red.detail
        assert read(red)["tests"] == [ONE, TWO] and read(red)["summary_line"] == TOTAL


def test_finding_case_2_a_quiet_total_with_subtest_counts_is_the_summary_line() -> None:
    cleanup = [f"Post job cleanup: removing container sortyard-ci-{n:05d}" for n in range(30_000)]
    quiet = (
        "=========================== short test summary info ============================",
        f"FAILED {ONE} - AssertionError",
        f"FAILED {TWO} - KeyError: 'findings'",
        SUBTESTS_TOTAL,
        "##[error]Process completed with exit code 1.",
    )
    with world() as w:
        red_world(
            w, ["test"], output={"title": "T", "summary": "S"}, log=actions_log(*quiet, *cleanup)
        )
        red = look(ci_on(w, Looks()))
        assert red.outcome == "red", red.detail
        assert read(red)["summary_line"] == SUBTESTS_TOTAL
        assert read(red)["tests"] == [ONE, TWO]
        assert SUBTESTS_TOTAL not in read(red)["entry"]["log"]  # pushed out of the kept tail


def test_finding_case_3_an_unindented_rule_still_ends_the_summary() -> None:
    log = actions_log(
        "=========================== short test summary info ============================",
        f"FAILED {ONE} - AssertionError",
        "=== 1 failed in 1.00s ===",
        "FAILED not/a/test.py::after_the_summary - printed by a later step",
    )
    with world() as w:
        red_world(w, ["test"], output={"title": "", "summary": ""}, log=log)
        red = look(ci_on(w, Looks()))
        assert red.outcome == "red", red.detail
        assert read(red)["tests"] == [ONE] and read(red)["summary_line"] == "1 failed in 1.00s"


# Indentation, spaces or a tab, is read before the line is cleaned: an indented line inside an
# entry's message (a rule, a count, a FAILED line) neither ends the summary, nor gives the total,
# nor names a test.
INDENTED_TOTAL = "1 failed in 1.00s"
INDENTED = (
    "=========================== short test summary info ============================",
    f"FAILED {ONE} - AssertionError: reports differ",
    f"  === {INDENTED_TOTAL} ===",
    f"  {INDENTED_TOTAL}",
    "\t=== actual report ===",
    "\tFAILED not/a/test.py::quoted_in_a_message - inside the message",
    "  FAILED not/a/test.py::quoted_too",
    f"FAILED {TWO} - KeyError: 'findings'",
    f"================= {TOTAL} =================",
    "##[error]Process completed with exit code 1.",
)


def test_finding_case_1_indented_rules_counts_and_tabs_continue_an_entry() -> None:
    with world() as w:
        red_world(w, ["test"], output={"title": "", "summary": ""}, log=actions_log(*INDENTED))
        red = look(ci_on(w, Looks()))
        assert red.outcome == "red", red.detail
        assert read(red)["tests"] == [ONE, TWO] and read(red)["summary_line"] == TOTAL
    # Without the real total after it, an indented count is still not the summary line.
    with world() as w:
        red_world(w, ["test"], output={"title": "", "summary": ""}, log=actions_log(*INDENTED[:8]))
        red = look(ci_on(w, Looks()))
        assert red.outcome == "red", red.detail
        assert read(red)["tests"] == [ONE, TWO] and not read(red).get("summary_line")


# sy-ci-node-test-failing-names: node:test's spec reporter ends a failed run with a block naming
# each failed test, where it is declared and its error (as in noncelogic/rove run 49877697169,
# whose api-tests failure stopped rove-1981 as stuck with failed_tests empty).
VIEWER = "the viewer recovers after the socket drops"
SECOND = "a second suite > the label is kept"
NODE = (
    "\u2139 tests 42",
    "\u2139 suites 6",
    "\u2139 pass 40",
    "\u2139 fail 2",
    "\u2139 duration_ms 91234.5",
    "",
    "✖ failing tests:",
    "",
    "test at test/a.test.ts:77:1",
    f"✖ {VIEWER} (83058ms)",
    "  AssertionError [ERR_ASSERTION]: Expected values to be strictly equal:",
    "  ",
    "  'stale' !== 'fresh'",
    "      at TestContext.<anonymous> (test/a.test.ts:91:12)",
    "",
    "test at test/b.test.ts:12:3",
    f"✖ {SECOND} (4.25ms)",
    "  TypeError: Cannot read properties of undefined (reading 'label')",
    "##[error]Process completed with exit code 1.",
    "✖ not a test: printed by a later step",
)


def node_red(lines: tuple[str, ...]) -> Any:
    with world() as w:
        red_world(w, ["api-tests"], output={"title": "", "summary": ""}, log=actions_log(*lines))
        red = look(ci_on(w, Looks()))
        assert red.outcome == "red", red.detail
        fakes = OnGitHub(
            script={"fixing-checks": [{"outcome": "stuck", "detail": {"reason": "stop here"}}]},
            ci=ci_on(w, Looks()),
        )
        assert stopped_or_merged(fakes, TABLE) == "escalated"
        assert OUTPUT_UNAVAILABLE not in [e.get("outcome") for e in fakes.events]
        (fix,) = fakes.calls_for("fixing-checks")
        config = WorkerConfig(agents={"build": ["a"], "fix": ["a"], "review": ["a"]})
        made = brief(FIX, Work(LANE, REPO, {"outcome": "o"}), dict(fix), config)
        return read(red, "api-tests"), made["text"]


def test_node_case_1_a_node_test_failing_block_names_its_test_with_file_and_line() -> None:
    one = (*NODE[:15], *NODE[-2:])  # the first test only, then the marker
    said, text = node_red(one)
    assert said["tests"] == [f"test/a.test.ts:77 {VIEWER}"]
    assert said["failed_tests"][0]["error"].startswith("AssertionError [ERR_ASSERTION]")
    assert said["summary_line"].startswith("tests 42")
    assert f"test/a.test.ts:77 {VIEWER}" in text  # the fix round receives it


def test_node_case_2_two_failing_tests_in_the_block_are_both_named() -> None:
    said, text = node_red(NODE)
    assert said["tests"] == [f"test/a.test.ts:77 {VIEWER}", f"test/b.test.ts:12 {SECOND}"]
    assert said["failed_tests"][1]["error"].startswith("TypeError: Cannot read")
    assert all(t in text for t in said["tests"])


def test_node_case_3_a_pytest_log_names_the_same_tests_as_before() -> None:
    with world() as w:
        red_world(w, ["test"], output={"title": "", "summary": ""}, log=actions_log(*PYTEST))
        red = look(ci_on(w, Looks()))
        assert red.outcome == "red", red.detail
        assert read(red)["failed_tests"] == [
            {"test": ONE, "error": "AssertionError: assert 'refused' == 'waived'"},
            {"test": TWO, "error": "KeyError: 'findings'"},
        ]
        assert read(red)["summary_line"] == TOTAL


# The block as Node prints it (node 24, spec reporter) when an error's message holds lines that
# look like an entry, a name holds a newline, an expected failure passes, and a TODO test fails:
# only lines at the margin name a test, a name runs on to its duration, and the directive is kept.
NODE_KINDS = (
    "✖ failing tests:",
    "",
    "test at test/a.test.js:3:1",
    "✖ first fails (1.126465ms)",
    "  AssertionError [ERR_ASSERTION]: boom",
    "  test at example.js:99:3",
    "  ✖ sample (1ms)",
    "      at TestContext.<anonymous> (test/a.test.js:3:36)",
    "",
    "test at [stdin]:3:1",
    "✖ viewer",
    "recovers after the socket drops (0.491988ms)",
    "  AssertionError [ERR_ASSERTION]: Expected values to be strictly equal:",
    "",
    "test at test/a.test.js:5:1",
    "✖ viewer (0.677387ms) # EXPECTED FAILURE",
    "  'test was expected to fail but passed'",
    "",
    "test at test/a.test.js:6:1",
    "⚠ todo one (0.106941ms) # TODO",
    "  Error: x",
    "##[error]Process completed with exit code 1.",
)


def test_node_entries_are_read_only_at_the_margin_whole_and_without_their_duration() -> None:
    said, text = node_red(NODE_KINDS)
    assert said["tests"] == [
        "test/a.test.js:3 first fails",
        "[stdin]:3 viewer recovers after the socket drops",
        "test/a.test.js:5 viewer # EXPECTED FAILURE",
        "test/a.test.js:6 todo one # TODO",
    ]
    assert [t["error"] for t in said["failed_tests"]] == [
        "AssertionError [ERR_ASSERTION]: boom",
        "AssertionError [ERR_ASSERTION]: Expected values to be strictly equal:",
        "'test was expected to fail but passed'",
        "Error: x",
    ]
    assert all(t in text for t in said["tests"])


# sy-ci-read-jobs-behind-aggregate-check: a required check that is an aggregate job (Rove's
# `API CI result`, which only reports whether the run's other jobs passed) names no failing test
# in its own log; the failed jobs of the same workflow run and attempt are read for them, each
# test with its job's name, and the fix round receives them.
AGGREGATE = "API CI result"
RESULT = (
    'Run if [ "failure" != "success" ]; then',
    "api-tests: failure",
    "##[error]Process completed with exit code 1.",
)
RUN = 77_001


def aggregate_world(
    w: World,
    *,
    attempt: int = 2,
    run: int = RUN,
    head: str | None = None,
    required: tuple[str, ...] = (AGGREGATE,),
    before: tuple[tuple[str, str, bytes], ...] = (),
    after: tuple[tuple[str, str, bytes], ...] = (),
    job: str = "api-tests",
) -> str:
    """A head whose required check `API CI result` failed because `api-tests` (`job`) did, in
    workflow run `run`'s `attempt`; an earlier attempt's `api-tests` named another test. The
    jobs `before` (name, conclusion, log) ran in the same attempt and are listed before it, and
    those `after` after the aggregate."""
    w.fake.granted["walwarden"]["actions"] = "read"
    head = head or w.open().head
    w.fake.protect(w.repo, "main", list(required))
    for name, conclusion, log, at in (
        *((n, c, lg, attempt) for n, c, lg in before),
        (job, "failure", actions_log(*NODE), attempt),
        ("lint", "success", actions_log("ok"), attempt),
        ("api-tests", "failure", actions_log(*PYTEST), attempt - 1),
        (AGGREGATE, "failure", actions_log(*RESULT), attempt),
        *((n, c, lg, attempt) for n, c, lg in after),
    ):
        w.fake.check(
            w.repo,
            head,
            name,
            conclusion,
            again=True,
            output={"title": "", "summary": ""},
            log=log,
            workflow_run=run,
            attempt=at,
        )
    return head


def test_aggregate_case_1_the_failed_jobs_behind_a_check_that_names_no_test_are_read() -> None:
    with world() as w:
        head = aggregate_world(w)
        red = look(ci_on(w, Looks()))
        assert red.outcome == "red", red.detail
        assert red.detail["failed"] == [AGGREGATE]
        said = read(red, AGGREGATE)
        # api-tests' tests of the same attempt, with its job's name; not the earlier attempt's.
        assert [(t["test"], t["job"]) for t in said["failed_tests"]] == [
            (f"test/a.test.ts:77 {VIEWER}", "api-tests"),
            (f"test/b.test.ts:12 {SECOND}", "api-tests"),
        ]
        assert ONE not in said["tests"] and readable(red.detail["output"])
        # Through the item: the fix round's brief has the test and the job it failed in.
        fakes = OnGitHub(
            script={"fixing-checks": [{"outcome": "stuck", "detail": {"reason": "stop here"}}]},
            ci=ci_on(w, Looks()),
        )
        assert stopped_or_merged(fakes, TABLE) == "escalated"
        assert OUTPUT_UNAVAILABLE not in [e.get("outcome") for e in fakes.events]
        (fix,) = fakes.calls_for("fixing-checks")
        assert fix["detail"]["head"] == head and fix["detail"]["failed"] == [AGGREGATE]
        config = WorkerConfig(agents={"build": ["a"], "fix": ["a"], "review": ["a"]})
        made = brief(FIX, Work(LANE, REPO, {"outcome": "o"}), dict(fix), config)
        assert f"test/a.test.ts:77 {VIEWER}" in made["text"] and "api-tests" in made["text"]


def test_aggregate_case_2_a_check_whose_own_log_names_tests_reads_no_other_job() -> None:
    with world() as w:
        w.fake.granted["walwarden"]["actions"] = "read"
        head = w.open().head
        for name, log in (("api-tests", actions_log(*NODE)), ("test", actions_log(*PYTEST))):
            w.fake.check(
                w.repo,
                head,
                name,
                "failure",
                output={"title": "", "summary": ""},
                log=log,
                workflow_run=RUN,
            )
        w.fake.protect(w.repo, "main", ["test"])
        red = look(ci_on(w, Looks()))
        assert red.outcome == "red", red.detail
        said = read(red)
        assert said["tests"] == [ONE, TWO] and all("job" not in t for t in said["failed_tests"])
        assert w.calls("actions/list-jobs-for-workflow-run-attempt") == 0
        assert w.calls(DOWNLOAD) == 1


def test_aggregate_case_3_other_failed_jobs_whose_logs_are_unreadable_stay_as_today() -> None:
    for status in (404, 410):
        with world() as w:
            head = aggregate_world(w)
            (api,) = [
                r for r in w.repo.runs[head] if r["name"] == "api-tests" and r["attempt"] == 2
            ]
            w.fake.gone_logs[api["id"]] = status  # GitHub gives no log for api-tests
            ci = ci_on(w, Looks())
            # The aggregate's own log was read: red on it as today, naming no test.
            for _ in range(2):
                red = look(ci)
                assert red.outcome == "red", (status, red.detail)
                said = read(red, AGGREGATE)
                assert said["tests"] == [] and "api-tests: failure" in said["entry"]["log"]
            # Unkept (the jobs behind it were not all read), so each look asks again.
            assert len([s for s in w.fake.seen(DOWNLOAD) if str(api["id"]) in s.path]) == 2
            # The aggregate's own log, read once, stays its evidence though GitHub then drops it.
            (result,) = [r for r in w.repo.runs[head] if r["name"] == AGGREGATE]
            w.fake.gone_logs[result["id"]] = 410
            red = look(ci)
            assert red.outcome == "red", (status, red.detail)
            assert "api-tests: failure" in read(red, AGGREGATE)["entry"]["log"]
            # api-tests' log is given again: the jobs behind the aggregate are read again.
            del w.fake.gone_logs[api["id"]]
            said = read(look(ci), AGGREGATE)
            assert [t["job"] for t in said["failed_tests"]] == ["api-tests", "api-tests"]
    # Not one of the run's jobs has a log GitHub gives: unavailable as today.
    with world() as w:
        head = aggregate_world(w)
        for run in w.repo.runs[head]:
            w.fake.gone_logs[run["id"]] = 410
        ci = ci_on(w, Looks())
        assert look(ci).outcome is None
        seen = look(ci)
        assert seen.outcome == OUTPUT_UNAVAILABLE and seen.detail["fault"] == "pipeline"


def jobs_named(red: Any, check: str) -> list[tuple[str, str]]:
    return [(t["test"], t["job"]) for t in read(red, check)["failed_tests"]]


API_TESTS = [
    (f"test/a.test.ts:77 {VIEWER}", "api-tests"),
    (f"test/b.test.ts:12 {SECOND}", "api-tests"),
]
NODE_RESULT = "Node CI result"


@pytest.mark.parametrize("first", [AGGREGATE, NODE_RESULT])
def test_aggregate_two_required_aggregates_each_read_the_job_behind_them(first: str) -> None:
    """Two required aggregate checks of one run: each reads the job behind it, whichever is read
    first, and neither has its tests from the other aggregate's read (nor its job's name)."""
    with world() as w:
        result = (NODE_RESULT, "failure", actions_log(*RESULT))
        aggregate_world(
            w,
            required=(AGGREGATE, NODE_RESULT),
            before=(result,) if first == NODE_RESULT else (),
            after=(result,) if first == AGGREGATE else (),
        )
        ci = ci_on(w, Looks())
        for _ in range(2):  # and again, from what the first look kept
            red = look(ci)
            assert red.outcome == "red", red.detail
            assert red.detail["failed"] == sorted([AGGREGATE, NODE_RESULT])
            assert jobs_named(red, AGGREGATE) == API_TESTS
            assert jobs_named(red, NODE_RESULT) == API_TESTS


def test_aggregate_a_job_reply_without_its_attempt_reads_only_the_attempt_that_lists_it() -> None:
    """GitHub may leave `run_attempt` out of a job: the run's attempt that lists the aggregate
    is the one read, never attempt 1 by default; an attempt that does not list it gives none."""
    for latest, named in ((2, API_TESTS), (3, [])):
        with world() as w:
            head = w.open().head
            workflow = w.fake.workflow(w.repo, ".github/workflows/ci.yml", name="CI")
            run = w.fake.workflow_run(w.repo, workflow, "failure", head=head, attempt=latest)
            aggregate_world(w, run=run, head=head)
            (result,) = [r for r in w.repo.runs[head] if r["name"] == AGGREGATE]
            w.fake.bare_attempts.add(result["id"])
            red = look(ci_on(w, Looks()))
            assert red.outcome == "red", red.detail
            assert jobs_named(red, AGGREGATE) == named, latest
            assert ONE not in read(red, AGGREGATE)["tests"]


def test_aggregate_jobs_listed_before_a_failed_page_are_read() -> None:
    """A later listing page GitHub fails keeps the jobs of the page before it; the read is not
    kept, so the run seen again lists them again."""
    with world() as w:
        passed = tuple((f"lint-{n}", "success", actions_log("ok")) for n in range(100))
        aggregate_world(w, after=passed)
        w.fake.failed_job_pages[2] = 502
        ci = ci_on(w, Looks())
        red = look(ci)
        assert red.outcome == "red", red.detail
        assert jobs_named(red, AGGREGATE) == API_TESTS
        listed = len(w.fake.seen("actions/list-jobs-for-workflow-run-attempt"))
        look(ci)
        assert len(w.fake.seen("actions/list-jobs-for-workflow-run-attempt")) > listed


def test_aggregate_failed_jobs_naming_no_test_are_passed_over_to_one_that_does() -> None:
    """Failed jobs whose logs name no test (a build error, say), however many come first, do
    not stop the read before the job that names the failing tests."""
    with world() as w:
        built = tuple(
            (f"build-{n}", "failure", actions_log("error: boom", "##[error]exit 1"))
            for n in range(BEHIND + 2)
        )
        aggregate_world(w, before=built)
        red = look(ci_on(w, Looks()))
        assert red.outcome == "red", red.detail
        assert jobs_named(red, AGGREGATE) == API_TESTS


def test_aggregate_the_same_test_failing_in_another_job_on_the_base_is_not_red_on_base() -> None:
    """Red-on-base matches a test read behind an aggregate with its job: the same test failing
    in `api-tests (node 22)` on the base and `api-tests (node 24)` on the head is the head's
    own failure, sent to a fix; failing in the same job on both, it is red-on-base."""
    for base_job, outcome in (("api-tests (node 22)", "red"), ("api-tests (node 24)", RED_ON_BASE)):
        with world() as w:
            base = w.repo.refs["refs/heads/main"]
            aggregate_world(w, head=base, run=RUN + 1, job=base_job)
            aggregate_world(w, job="api-tests (node 24)")
            call = {**CALL, "state": "checking-after-fix"}
            stay = {"outcomes": sorted(TABLE.states["checking-after-fix"].next)}
            seen = ci_on(w, Looks()).observe({**call, "cause": "outcome", "detail": stay})
            assert seen.outcome == outcome, (base_job, seen.detail)


def test_aggregate_own_read_outlasts_the_jobs_read_behind_it_while_one_is_unreadable() -> None:
    """While a job behind the aggregate has no log GitHub gives (404/410), each look reads the
    jobs behind it again; however many of them there are (more than `READS`), the aggregate's
    own log, and that of another required check beside it, read once, stay their evidence
    though GitHub then drops them."""
    for status in (404, 410):
        with world() as w:
            built = tuple(
                (f"build-{n}", "failure", actions_log("error: boom", "##[error]exit 1"))
                for n in range(READS + 6)
            )
            unit = ("unit", "failure", actions_log(*PYTEST))
            head = aggregate_world(w, required=(AGGREGATE, "unit"), before=(unit,), after=built)
            (api,) = [
                r for r in w.repo.runs[head] if r["name"] == "api-tests" and r["attempt"] == 2
            ]
            w.fake.gone_logs[api["id"]] = status
            ci = ci_on(w, Looks())
            red = look(ci)
            assert red.outcome == "red", (status, red.detail)
            assert "api-tests: failure" in read(red, AGGREGATE)["entry"]["log"]
            assert read(red, "unit")["tests"] == [ONE, TWO]
            # GitHub drops the logs of both required checks; what was read of them stays.
            own = [r for r in w.repo.runs[head] if r["name"] in (AGGREGATE, "unit")]
            for run in own:
                w.fake.gone_logs[run["id"]] = 410
            red = look(ci)
            assert red.outcome == "red", (status, red.detail)
            assert "api-tests: failure" in read(red, AGGREGATE)["entry"]["log"]
            assert read(red, "unit")["tests"] == [ONE, TWO]
            # The aggregate's own log was not asked for again (`unit`, a failed job of the same
            # run, is read behind the aggregate again: its log is one of those not given).
            (result,) = [r for r in own if r["name"] == AGGREGATE]
            assert len([s for s in w.fake.seen(DOWNLOAD) if f"/{result['id']}/" in s.path]) == 1


# sy-ci-output-read-long-pytest: run 50258533684 (job `test`, 19 minutes) failed one test, named
# plainly at the end of its log, and the item stopped as output-unavailable. The run outlasted the
# checking stay's first limit, which a run in progress extends (`running`) without the moved
# deadline being saved: the observer's looks at the stay carried the passed one, and a passed
# deadline left the read no time, look after look.
MIGRATION = "tests/test_migrations.py::test_migrations_are_ordered_sql_files"
LONG_TOTAL = "1 failed, 2994 passed, 14 skipped, 3 warnings in 1139.82s (0:18:59)"


def long_run_log() -> bytes:
    """A job log shaped like run 50258533684's: about 20 minutes of timestamped output (setup,
    pytest-xdist's progress, the failure, the slowest durations), with the FAILED line and
    the summary at its end."""
    started = datetime(2026, 12, 18, 9, 20, tzinfo=UTC)
    said = [
        "##[group]Run pytest tests -n auto --durations=50",
        "============================= test session starts ==============================",
        "created: 4/4 workers",
        "4 workers [3009 items]",
    ]
    said += [
        "." * 72 + f" [{n * 100 // 3000:3d}%]" for n in range(0, 3000, 72)
    ] * 40  # the run's progress, in xdist's dots, at the pace of a 19-minute run
    said += [
        "=================================== FAILURES ===================================",
        "____________________ test_migrations_are_ordered_sql_files _____________________",
        "[gw2] linux -- Python 3.11.11 /opt/hostedtoolcache/Python/3.11.11/x64/bin/python",
        "    def test_migrations_are_ordered_sql_files() -> None:",
        ">       assert len(numbers) == len(set(numbers)), 'duplicate migration number'",
        "E       AssertionError: duplicate migration number",
        "============================= slowest 50 durations =============================",
        *(f"{300 - n}.01s call     tests/test_slow_{n}.py::test_it" for n in range(50)),
        "=========================== short test summary info ============================",
        f"FAILED {MIGRATION} - AssertionError: duplicate migration number",
        *(f"SKIPPED [1] tests/test_pg_{n}.py:12: no Postgres" for n in range(14)),
        f"=========== {LONG_TOTAL} ===========",
        "##[error]Process completed with exit code 1.",
    ]
    step = timedelta(minutes=19) / len(said)
    stamped = (
        f"{(started + n * step).strftime('%Y-%m-%dT%H:%M:%S.%f')}0Z {line}\n"
        for n, line in enumerate(said)
    )
    return ("﻿" + "".join(stamped)).encode()


def observed(ci: CiAdapter, entered: datetime) -> Any:
    """The observer's look at the checking stay, as the projection holds it: the deadline it
    was entered with (a 10-minute limit from history), long passed, and no `limit_seconds`."""
    return ci.observe(
        {
            **CALL,
            "owner": "ci-adapter",
            "cause": "outcome",
            "detail": stay(),
            "entered_at": entered,
            "deadline": entered + timedelta(minutes=10),
        }
    )


def test_long_case_1_a_20_minute_runs_log_names_its_failed_test_and_the_item_is_red() -> None:
    log = long_run_log()
    assert b"09:38:" in log[-400:] and log.rstrip().endswith(b"exit code 1.")
    with world() as w:
        _, head = red_world(w, ["test"], output={"title": "", "summary": ""}, log=log)
        entered = datetime.now(UTC) - timedelta(minutes=20)
        ci = ci_on(w, Looks())
        red = observed(ci, entered)
        assert red.outcome == "red", red.detail
        assert read(red)["tests"] == [MIGRATION]
        assert read(red)["failed_tests"][0]["error"] == "AssertionError: duplicate migration number"
        assert read(red)["summary_line"] == LONG_TOTAL and readable(red.detail["output"])
        # The port's own read, as the CI adapter's `_red` makes it, names the test too.
        token = w.port.token(REPO, {"checks": "read"})
        said = w.port.failed_output(
            token,
            REPO,
            head,
            ["test"],
            {
                "owner": "ci-adapter",
                "begun": time.monotonic(),
                "deadline": entered + timedelta(minutes=10),
            },
        )
        assert isinstance(said, dict), said
        (entry,) = said["checks"]
        assert [t["test"] for t in entry["failure"]["failed_tests"]] == [MIGRATION]
        # Looked at again, it is still red: never output-unavailable.
        assert observed(ci_on(w, Looks()), entered).outcome == "red"


def test_long_case_2_a_stays_passed_saved_deadline_no_longer_leaves_the_read_no_time() -> None:
    """The cause: a passed deadline in the observer's stay bounded the read, so no request was
    made. The kernel's own call (with `limit_seconds`) is still bounded by its deadline."""
    with world() as w:
        red_world(w, ["test"], output={"title": "", "summary": ""}, log=actions_log(*PYTEST))
        entered = datetime.now(UTC) - timedelta(minutes=20)
        red = observed(ci_on(w, Looks()), entered)
        assert red.outcome == "red", red.detail
        assert read(red)["tests"] == [ONE, TWO]
        assert w.calls(DOWNLOAD) == 1
    with world() as w:
        red_world(w, ["test"], output={"title": "", "summary": ""}, log=actions_log(*PYTEST))
        gone = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        call = {**CALL, "cause": "outcome", "detail": stay(), "deadline": gone, "limit_seconds": 0}
        seen = ci_on(w, Looks()).observe(call)
        assert seen.outcome is None and "read again next" in seen.detail["waiting"]
        assert w.calls(DOWNLOAD) == 0


def test_long_case_3_an_unreadable_log_is_still_output_unavailable_after_the_looks() -> None:
    with world() as w:
        red_world(w, ["test"], output={"title": "T", "summary": "S"}, log=long_run_log())
        w.fake.fail_next(*[Fault(404, message="Gone")] * UNREAD_LOOKS, operation=DOWNLOAD)
        entered = datetime.now(UTC) - timedelta(minutes=20)
        ci = ci_on(w, Looks())
        for _ in range(UNREAD_LOOKS - 1):
            first = observed(ci, entered)
            assert first.outcome is None and "read again next" in first.detail["waiting"]
        seen = observed(ci, entered)
        assert seen.outcome == OUTPUT_UNAVAILABLE, seen.detail
        assert seen.detail["fault"] == "pipeline" and seen.detail["failed"] == ["test"]
        assert not readable(seen.detail["output"])
