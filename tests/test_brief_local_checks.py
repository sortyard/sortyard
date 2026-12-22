"""A repository's local checks reach the build and fix briefs (sy-builder-ci-parity).

CI caught type errors in test files three times on 12-08 and 12-09, each costing a fix round.
A lane's repository entry may declare `local-checks`, the commands its CI runs for lint, format
and types; the brief the launcher hands the agent lists them and makes them part of done. These
tests load a lane file as the kernel does and read the brief from the ConfigMap the launcher
creates on the strict fake cluster.

The same briefs say when the Job may not change CI workflow files
(sy-brief-says-no-workflow-edits): GitHub refuses its push, and three rounds were lost to that.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

import pytest

from sortyard.kernel.capabilities import CapabilityError, Lane, load
from sortyard.lane.jobs import BRIEF_KEY
from sortyard.lane.worker import Work, job_name
from tests.test_lane_worker import HEAD, SPEC, TENANT, World, call, world
from tests.worker_harness import DIGEST

CHECKS = ["ruff check .", "mypy src tests"]


def lane_text(repository_lines: str) -> str:
    return f"""
version = 1
lane = "walwarden"
resolver = "platform"
runner-pool = "walwarden-runners"

[images]
worker = "registry.test/walwarden/worker@{DIGEST}"
ci = "registry.test/walwarden/ci@{DIGEST}"

[[repositories]]
name = "walwarden/app"
{repository_lines}

[[repositories]]
name = "walwarden/infra"
workflow-files = true

[[secrets]]
name = "DEPLOY_TOKEN"

[[secrets]]
name = "MODEL_API_KEY"

[[services]]
name = "cluster-api"
"""


CHECKED = 'local-checks = ["ruff check .", "mypy src tests"]'


@dataclass
class LaneWorld(World):
    lane: Lane | None = None

    def lookup(self, tenant: str, item: str) -> Work:
        assert tenant == TENANT and self.lane is not None
        return Work(self.lane, "walwarden/app", SPEC)


@contextmanager
def lane_world(text: str) -> Iterator[LaneWorld]:
    with world() as w:
        yield LaneWorld(w.cluster, w.config, lane=load(text))


def brief_text(w: World, item: str, state: str, dispatch: int, **over: object) -> str:
    w.launcher().launch(call(item, state, dispatch, **over))
    data = w.cluster.get("configmap", job_name(TENANT, item, dispatch))["data"][BRIEF_KEY]
    return str(json.loads(data)["text"])


FIX = {"finding": "k", "findings": [{"key": "k", "text": "t"}], "head": HEAD}


def briefs(text: str) -> tuple[str, str]:
    with lane_world(text) as w:
        return (
            brief_text(w, "ITEM-1", "building", 3),
            brief_text(w, "ITEM-2", "fixing", 4, detail=FIX),
        )


def _between(text: str, first: str, second: str) -> bool:
    return first in text and second in text and text.index(first) < text.index(second)


def test_case_1_build_brief_names_the_local_checks_in_order_and_done_names_them() -> None:
    lane = load(lane_text(CHECKED))
    assert lane.repositories["walwarden/app"].local_checks == tuple(CHECKS)
    build, _ = briefs(lane_text(CHECKED))
    flat = " ".join(build.split())
    assert _between(flat, "`ruff check .`", "`mypy src tests`")
    done = next(line for line in build.splitlines() if line.startswith("Done means"))
    assert "`ruff check .`" in done and "`mypy src tests`" in done
    assert _between(done, "`ruff check .`", "`mypy src tests`")
    assert "acceptance tests and every local check" in done
    assert "commit your work and stop" in done


def test_case_2_fix_brief_names_the_same_commands() -> None:
    _, fix = briefs(lane_text(CHECKED))
    flat = " ".join(fix.split())
    assert _between(flat, "`ruff check .`", "`mypy src tests`")
    done = next(line for line in fix.splitlines() if line.startswith("Done means"))
    assert _between(done, "`ruff check .`", "`mypy src tests`")
    assert "acceptance tests and every local check" in done


def test_case_3_no_local_checks_renders_todays_briefs_byte_for_byte() -> None:
    plain = briefs(lane_text(""))
    checked = briefs(lane_text(CHECKED))
    for before, after in zip(plain, checked, strict=True):
        assert "local check" not in before and "`ruff check .`" not in before
        assert before != after
        # The only differences: the one line listing the checks, and the done rule naming them.
        kept = [line for line in after.splitlines() if "local check" not in line]
        undone = [line for line in before.splitlines() if not line.startswith("Done means")]
        assert kept == undone
        assert len(after.splitlines()) == len(before.splitlines()) + 1
    build, fix = plain
    assert (
        "Done means the spec's acceptance tests pass. Once they pass, commit your work and "
        "stop: do not keep working past that point.\n"
    ) in build
    assert (
        "and the spec's acceptance tests pass. Passing acceptance tests alone is not done "
        "while a finding is open."
    ) in fix
    # An empty list declares no checks: today's briefs too.
    assert briefs(lane_text("local-checks = []")) == plain


@pytest.mark.parametrize(
    "value",
    [
        '"ruff check ."',
        '["ruff check .", ""]',
        '["ruff check .", "   "]',
        '["ruff check .", 3]',
        '[["ruff"]]',
        "true",
        '{ cmd = "ruff check ." }',
        '["ruff check .\\nmypy src"]',
        '["ruff check .\\r"]',
        '["ruff check .\\u0000"]',
    ],
)
def test_case_4_malformed_local_checks_is_refused_at_lane_load(value: str) -> None:
    with pytest.raises(CapabilityError) as refused:
        load(lane_text(f"local-checks = {value}"))
    assert refused.value.rule == "malformed-file"
    assert "local-checks" in str(refused.value)


def _spans(line: str) -> list[str]:
    """The Markdown code spans in `line`, read back as a reader does (CommonMark)."""
    import re

    found = []
    for match in re.finditer(r"(`+)(.+?)(?<!`)\1(?!`)", line):
        inner = match.group(2)
        if inner[:1] == inner[-1:] == " " and inner.strip(" "):
            inner = inner[1:-1]
        found.append(inner)
    return found


@pytest.mark.parametrize(
    "command",
    [
        'test "x " = x\\ ',
        "  ruff check .",
        "echo `date` && test -n ``",
        "`which ruff` check .",
        " echo a ",
        "ruff\tcheck .",
    ],
)
def test_case_1_2_each_command_reaches_both_briefs_exactly_as_declared(command: str) -> None:
    from sortyard.kernel.capabilities import _quoted

    text = lane_text(f'local-checks = [{_quoted(command)}, "mypy src tests"]')
    assert load(text).repositories["walwarden/app"].local_checks == (command, "mypy src tests")
    for brief in briefs(text):
        listed = next(line for line in brief.splitlines() if "local checks" in line)
        done = next(line for line in brief.splitlines() if line.startswith("Done means"))
        assert _spans(listed)[-2:] == [command, "mypy src tests"]
        assert command in _spans(done)


NO_WORKFLOW_EDITS = (
    "This Job's push is refused if it changes any file under .github/workflows: put a new test "
    "where the existing CI already runs it, and if the work cannot be done without such a "
    "change, say so as stuck instead of making it."
)
RED = {"finding": "checks-failed: test", "failed": ["test"], "head": HEAD}


def fix_briefs(text: str) -> list[str]:
    """The fix briefs for review findings, and for failed checks after and before the review."""
    with lane_world(text) as w:
        return [
            brief_text(w, "ITEM-1", "fixing", 4, detail=FIX),
            brief_text(w, "ITEM-2", "fixing", 4, detail=RED),
            brief_text(w, "ITEM-3", "fixing-checks", 4, detail=RED),
        ]


@pytest.mark.parametrize("entry", ["", "workflow-files = false"])
def test_no_workflow_edits_case_1_build_brief_says_the_push_is_refused(entry: str) -> None:
    build, _ = briefs(lane_text(entry))
    assert build.splitlines().count(NO_WORKFLOW_EDITS) == 1


@pytest.mark.parametrize("entry", ["", "workflow-files = false"])
def test_no_workflow_edits_case_2_fix_briefs_say_it_for_findings_and_checks(entry: str) -> None:
    for fix in fix_briefs(lane_text(entry)):
        assert fix.splitlines().count(NO_WORKFLOW_EDITS) == 1


def test_no_workflow_edits_case_3_a_repository_with_workflow_files_is_not_told() -> None:
    declared, plain = lane_text("workflow-files = true"), lane_text("")
    told = [*briefs(plain), *fix_briefs(plain)]
    untold = [*briefs(declared), *fix_briefs(declared)]
    for with_it, without in zip(told, untold, strict=True):
        assert "push is refused" in with_it and "push is refused" not in without
        # The sentence is the only difference between the two.
        assert with_it.replace(NO_WORKFLOW_EDITS + "\n", "") == without
