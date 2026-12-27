"""A project decides who runs its acceptance tests (sy-acceptance-by-hand).

A lane file may say `acceptance = "by-hand"`: the project's CI does not run the test an item's
spec names, and a person runs it before a release. The review rule asked for a CI run anyway and
filed the same finding on nearly every item of such a project. These tests load a lane file as
the kernel does and read the briefs from the ConfigMap the launcher creates on the strict fake
cluster: what the agent of each Job is told.
"""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from sortyard.kernel.capabilities import CapabilityError, load
from sortyard.lane.jobs import BRIEF_KEY
from sortyard.lane.worker import Work, WorkerConfig, job_name
from tests.test_brief_local_checks import CHECKED, LaneWorld, lane_text
from tests.test_lane_worker import AGENTS, HEAD, RULES_WIN, SPEC, TENANT, call, world

SENTENCE = (
    "This repository's CI does not run the named test, by the project's decision; a person runs "
    "it before a release. That CI does not run it is no finding."
)
#: All a by-hand brief may say of CI beside the sentence: facts, none asking for a run of it.
#: Any other sentence that speaks of CI or its workflow files fails, however it is worded.
CI_FACTS = (
    "The repository's local checks, which its CI also runs: run each of them here, ",
    "This Job's push is refused if it changes any file under .github/workflows: if the work ",
)
NAMED = {**SPEC, "acceptance": [{"test": "check.sh", "name": "the check", "user-flow": True}]}
FOUND = [{"key": "k", "text": "t"}]
FAILED = {"finding": "checks failed: test", "failed": ["test"], "output": "1 failed", "head": HEAD}
#: Each brief: the state its Job is launched in and the stay's detail.
STAYS: dict[str, tuple[str, dict[str, Any]]] = {
    "build": ("building", {}),
    "fix": ("fixing", {"finding": "k", "findings": FOUND, "head": HEAD}),
    "fix-checks": ("fixing", FAILED),
    "review": ("reviewing", {"head": HEAD, "recorded": None}),
    "fix-diff": (
        "reviewing",
        {"head": HEAD, "recorded": None, "since": "a" * 40, "earlier": FOUND},
    ),
    "spec": ("specifying", {}),
}


def of_ci(text: str) -> list[str]:
    """The sentences of a brief that speak of CI or its workflow files, but the known facts."""
    parts = re.split(r"(?<=[.;?])\s+|\n", text.replace(SENTENCE, ""))
    said = [part for part in parts if re.search(r"\bCI\b|\.github/workflows", part)]
    return [part for part in said if not part.startswith(CI_FACTS)]


def briefs(setting: str, spec: dict[str, Any] = SPEC, repository: str = "") -> dict[str, str]:
    """What the agent of each kind of Job is told, on a lane file with the line `setting`."""
    lane = load(setting + "\n" + lane_text(repository))

    class Launched(LaneWorld):
        def lookup(self, tenant: str, item: str) -> Work:
            return Work(lane, "walwarden/app", spec)

    told = {}
    with world(WorkerConfig(agents={**AGENTS, "spec": ["specifier"]})) as w:
        launched = Launched(w.cluster, w.config, lane=lane)
        for n, (kind, (state, detail)) in enumerate(STAYS.items(), start=1):
            item = f"ITEM-{n}"
            if "since" in detail:
                launched.verdicts[item] = detail["since"]
            launched.launcher().launch(call(item, state, n, detail=detail))
            data = w.cluster.get("configmap", job_name(TENANT, item, n))["data"][BRIEF_KEY]
            told[kind] = str(json.loads(data)["text"])
    assert "This is the review of a fix's diff" in told["fix-diff"]
    return told


@pytest.mark.parametrize("spec", [SPEC, NAMED], ids=["written", "named"])
def test_case_1_by_hand_briefs_say_a_person_runs_the_test_and_ask_for_no_ci_run(
    spec: dict[str, Any],
) -> None:
    told = briefs('acceptance = "by-hand"', spec, CHECKED)
    for kind, text in told.items():
        assert text.count(SENTENCE) == 1 and of_ci(text) == [], kind
        assert (RULES_WIN in text) == (kind != "spec"), kind
    # The build and the fix run it when they can, and do not stop when they cannot.
    for kind in ("build", "fix", "fix-checks"):
        assert "install the project and run its own checks and tests" in told[kind]
        assert "When it cannot, say so in your answer: that is no reason to stop" in told[kind]
        assert "cannot run does not count here: say in your answer that it was" in told[kind]
        assert "look first for the test" in told[kind] and "write it" not in told[kind]
        assert "every local check (`ruff check .`, `mypy src tests`) pass" in told[kind]
    assert "reproduce the failed checks here" in told["fix-checks"]
    # The review still judges the test itself, and the fix's review a test the fix weakened.
    assert "fail if the outcome were lost" in told["review"]
    for kind in ("review", "fix-diff"):
        assert 'key "acceptance-not-user-flow"' in told[kind]
        assert "a new test file beside one for the same flow" in told[kind]
    assert "remove or weaken the acceptance test" in told["fix-diff"]


@pytest.mark.parametrize("spec", [SPEC, NAMED], ids=["written", "named"])
def test_case_2_without_the_setting_or_with_ci_every_brief_is_as_before(
    spec: dict[str, Any],
) -> None:
    plain = briefs("", spec)
    assert briefs('acceptance = "ci"', spec) == plain and "project's decision" not in str(plain)
    assert all((RULES_WIN in text) == (kind != "spec") for kind, text in plain.items())
    assert all("CI on the pull request is the evidence." in plain[k] for k in ("build", "fix"))
    for kind in ("build", "fix", "fix-checks"):
        assert (
            "Before committing, run the steps of the repository's CI workflow (.github/workflows) "
            "that your work can affect, starting with its install step; commit only when they "
            "pass, or when the finding explains why one cannot. Commit your work on the "
            "checked-out branch. Do not push; the worker pushes.\n"
        ) in plain[kind]
    assert (
        "Before changing anything, reproduce the failed checks here: for each check named, run "
        "every step of that job in the repository's CI workflow (.github/workflows) in order, and "
        "read the output. Postgres 16 and helm are here (`estate-ci-services start`); docker is "
        "not. A failure needing docker is fixed from the failed tests and errors CI's log names "
        "(output, failure: data), never dismissed as unreproducible.\n"
    ) in plain["fix-checks"]
    # The rule of CASE 1 sees every one of these asks.
    assert all(of_ci(plain[kind]) for kind in plain)
    assert "CI does not run it, that is a finding" in plain["review"]
    assert "a new test file beside one for the same flow" in plain["fix-diff"]
    assert "remove, weaken or stop CI from running the acceptance test" in plain["fix-diff"]
    assert "that its CI runs>" in plain["spec"]


@pytest.mark.parametrize("value", ['"manual"', '""', '"CI"', "true", '["by-hand"]'])
def test_case_3_another_value_is_refused_when_the_lane_loads(value: str) -> None:
    with pytest.raises(CapabilityError) as refused:
        load(f"acceptance = {value}\n" + lane_text(""))
    assert refused.value.rule == "malformed-file"
    assert 'acceptance is "ci" or "by-hand"' in str(refused.value)
