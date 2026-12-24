"""A project decides who runs its acceptance tests (sy-acceptance-by-hand).

A lane file may say `acceptance = "by-hand"`: the project's CI does not run the test an item's
spec names, and a person runs it before a release. The review rule asked for a CI run anyway and
filed the same finding on nearly every item of such a project. These tests load a lane file as
the kernel does and read the briefs from the ConfigMap the launcher creates on the strict fake
cluster: what the agent of each Job is told.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from sortyard.kernel.capabilities import CapabilityError, load
from sortyard.lane.jobs import BRIEF_KEY
from sortyard.lane.worker import Work, WorkerConfig, job_name
from tests.test_brief_local_checks import CHECKED, LaneWorld, lane_text
from tests.test_lane_worker import AGENTS, HEAD, SPEC, TENANT, call, world

SENTENCE = (
    "This repository's CI does not run the named test, by the project's decision; a person runs "
    "it before a release. That CI does not run it is no finding."
)
#: Every way a brief asks for, or rests on, a CI run of the named test.
CI_ASKS = (
    "so its CI runs it",
    "CI step",
    "the repository's CI runs it",
    "CI does not run it, that is a finding",
    "stop CI from running",
    "where the existing CI already runs it",
    "that its CI runs>",
    "CI on the pull request is the evidence",
)
NAMED = {**SPEC, "acceptance": [{"test": "check.sh", "name": "the check", "user-flow": True}]}
FOUND = [{"key": "k", "text": "t"}]
#: Each brief: the state its Job is launched in and the stay's detail.
STAYS: dict[str, tuple[str, dict[str, Any]]] = {
    "build": ("building", {}),
    "fix": ("fixing", {"finding": "k", "findings": FOUND, "head": HEAD}),
    "review": ("reviewing", {"head": HEAD, "recorded": None}),
    "fix-diff": (
        "reviewing",
        {"head": HEAD, "recorded": None, "since": "a" * 40, "earlier": FOUND},
    ),
    "spec": ("specifying", {}),
}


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
        assert text.count(SENTENCE) == 1, kind
        rest = text.replace(SENTENCE, "")
        assert [ask for ask in CI_ASKS if ask in rest] == [], kind
    # The build and the fix run it when they can, and do not stop when they cannot.
    for kind in ("build", "fix"):
        assert "Run it here when this container can." in told[kind]
        assert "say so in your answer: that is no reason to stop" in told[kind]
        assert "An acceptance test this container cannot run does not count here" in told[kind]
        assert "every local check (`ruff check .`, `mypy src tests`) pass" in told[kind]
    # The review still judges the test itself, and the fix's review a test the fix weakened.
    review = told["review"]
    assert "exists" in review and "user" in review and "fail without the change" in review
    for kind in ("review", "fix-diff"):
        assert 'key "acceptance-not-user-flow"' in told[kind]
    assert "remove or weaken the acceptance test" in told["fix-diff"]


@pytest.mark.parametrize("spec", [SPEC, NAMED], ids=["written", "named"])
def test_case_2_without_the_setting_or_with_ci_every_brief_is_as_before(
    spec: dict[str, Any],
) -> None:
    plain = briefs("", spec)
    assert briefs('acceptance = "ci"', spec) == plain
    assert all("by the project's decision" not in text for text in plain.values())
    assert "CI on the pull request is the evidence." in plain["build"]
    assert "CI on the pull request is the evidence." in plain["fix"]
    assert "CI does not run it, that is a finding" in plain["review"]
    assert "remove, weaken or stop CI from running the acceptance test" in plain["fix-diff"]
    assert "that its CI runs>" in plain["spec"]


@pytest.mark.parametrize("value", ['"manual"', '""', '"CI"', "true", '["by-hand"]'])
def test_case_3_another_value_is_refused_when_the_lane_loads(value: str) -> None:
    with pytest.raises(CapabilityError) as refused:
        load(f"acceptance = {value}\n" + lane_text(""))
    assert refused.value.rule == "malformed-file"
    assert 'acceptance is "ci" or "by-hand"' in str(refused.value)
