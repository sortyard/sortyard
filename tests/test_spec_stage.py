"""Acceptance (SY-DEC-045, the spec stage; docs/decisions/spec-stage.md): an ask becomes a spec
of record before any build.

The user flow, end to end through the real kernel service, engine and ledger, the strict
GitHub and Kubernetes fakes and the real `sortyard-worker` entry point (tests/runtime_harness):
a project adopts the table with a spec stage (`states.spec_stage_text`); an item admitted as an
ask (`runner = "ask"`, an outcome and nothing else) is given a read-only spec Job once it holds
its slot; the spec the Job answers is held to admission's three checks as a platform spec and
written as the item's next input version; the build is briefed on that spec of record, never on
the ask, and the item merges. A spec that fails the checks ends the stage `needs-spec`: a person
decides, and no build runs on the ask. An item admitted with a spec of record passes the stage
at once, with no Job. On the base (no spec stage) an ask is refused at admission.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from typing import Any

import pytest

from sortyard import definitions
from sortyard.kernel import admission, capabilities, states
from sortyard.kernel.store import Items
from sortyard.services import feeder
from sortyard.services import worker as entry
from tests.api_harness import WS
from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, world

SPEC_TABLE = states.spec_stage_text()
ASK = {"runner": "ask", "outcome": "the widget counts to ten"}
WRITTEN = {
    "outcome": "the widget counts to ten",
    "cases": [
        "CASE 1. The widget shows 10 after ten presses.",
        "OUT OF SCOPE: `reset` is not changed.",
    ],
    "acceptance": [
        {"test": "tests/test_widget.py", "name": "the widget counts to ten", "user-flow": True}
    ],
}


def said(answer: dict[str, Any]) -> str:
    return "say:" + json.dumps(answer)


def latest_spec(w: World, item: str) -> dict[str, Any]:
    return dict(Items(w.connect).spec(WS, item).spec)


@requires_postgres
def test_an_ask_is_specified_by_its_spec_job_and_the_build_runs_on_the_spec_of_record(
    tmp_path: pathlib.Path,
) -> None:
    """The user flow: an ask goes ask -> spec of record -> merged with no hand action."""

    async def scenario() -> None:
        actions = {"spec": said({"spec": WRITTEN})}
        async with world(tmp_path, adopted=SPEC_TABLE, actions=actions) as w:
            admitted = w.admit("ASK-1", spec=ASK, title="Count to ten")
            assert admitted.status == 201, admitted.body
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get("ASK-1") == "merged", "merged")
            finally:
                await service.kill()
            assert "specifying" in w.path("ASK-1")
            assert w.path("ASK-1").index("specifying") < w.path("ASK-1").index("building")
            assert [brief["mode"] for brief in w.ran] == ["spec", "build", "review"]
            spec_brief, build_brief = w.ran[0], w.ran[1]
            assert spec_brief["spec"] == ASK  # the spec Job is given the ask
            assert "Write this item's spec of record" in spec_brief["text"]
            # The build is briefed on the spec of record, never the ask.
            assert build_brief["spec"]["cases"] == WRITTEN["cases"]
            assert build_brief["spec"]["runner"] == admission.PLATFORM_RUNNER
            assert build_brief["spec"]["ask"] == ASK["outcome"]
            spec = latest_spec(w, "ASK-1")
            assert admission.spec_of_record_reasons(spec) == []
            w.verify()

    asyncio.run(scenario())


@requires_postgres
def test_a_spec_that_fails_the_checks_goes_to_a_person_and_nothing_is_built(
    tmp_path: pathlib.Path,
) -> None:
    """A written spec with no OUT OF SCOPE entry fails admission's consistency check: the stage
    ends needs-spec, the item asks a person, and no build Job is ever made."""

    async def scenario() -> None:
        unbounded = {**WRITTEN, "cases": ["CASE 1. The widget shows 10 after ten presses."]}
        actions = {"spec": said({"spec": unbounded})}
        async with world(tmp_path, adopted=SPEC_TABLE, actions=actions) as w:
            assert w.admit("ASK-2", spec=ASK).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get("ASK-2") == "escalated", "asked")
                for _ in range(3):
                    await service.run_pass()
                    await w.turn()
            finally:
                await service.kill()
            assert [brief["mode"] for brief in w.ran] == ["spec"]
            assert "building" not in w.path("ASK-2")
            assert latest_spec(w, "ASK-2") == ASK  # no spec of record was written
            outcomes = [e["facts"].get("outcome") for e in w.timeline("ASK-2")]
            assert "needs-spec" in outcomes
            w.verify()

    asyncio.run(scenario())


@requires_postgres
def test_an_item_with_a_spec_of_record_passes_the_stage_with_no_job(
    tmp_path: pathlib.Path,
) -> None:
    async def scenario() -> None:
        async with world(tmp_path, adopted=SPEC_TABLE) as w:
            assert w.admit("FULL-1").status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get("FULL-1") == "merged", "merged")
            finally:
                await service.kill()
            assert "specifying" in w.path("FULL-1")
            assert [brief["mode"] for brief in w.ran] == ["build", "review"]

    asyncio.run(scenario())


@requires_postgres
def test_an_ask_is_refused_where_the_table_has_no_spec_stage(tmp_path: pathlib.Path) -> None:
    """The base: with the shipped table an ask has no stage to become a spec in."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None) as w:
            refused = w.admit("ASK-3", spec=ASK)
            assert refused.status == 422, refused.body
            assert "no-spec-stage" in json.dumps(refused.body)
            # The workspace follows the default with the spec stage (no copy that can drift):
            # the same ask is admitted, and the table it is pinned to has the stage.
            body = {"follow": "spec-stage", "reason": "asks get a spec of record"}
            made = w.api.ws("POST", "/definitions/state-table/versions", "operator", body)
            assert made.status == 201, made.body
            resolved = w.api.ws("GET", "/definitions/state-table", "viewer").body
            assert "[states.specifying]" in resolved["text"]
            assert resolved["followed_by"]["version"] == made.body["version"]
            assert w.admit("ASK-3", spec=ASK).status == 201
            policy = w.api.ws("POST", "/definitions/decision-policy/versions", "operator", body)
            assert policy.status == 422, policy.body  # only a state table has a spec stage

    asyncio.run(scenario())


def test_the_spec_stage_table_passes_the_definitions_check() -> None:
    errors, record = definitions.check("state-table", SPEC_TABLE)
    assert errors == [] and record is not None
    table = states.load(SPEC_TABLE)
    assert table.state("admitted").next == {"dispatched": "specifying"}
    assert table.state("specifying").owner == admission.SPEC_OWNER
    assert table.state("specifying").next["specified"] == "building"
    with pytest.raises(ValueError):
        states.spec_stage_text(SPEC_TABLE)  # a spec stage is put in once


def test_a_written_spec_is_held_to_admissions_three_checks() -> None:
    assert admission.spec_of_record_reasons(WRITTEN) == []
    contradicts = {**WRITTEN, "cases": ["CASE 1. `reset` clears it.", WRITTEN["cases"][1]]}
    assert any(
        r.startswith("case-contradicts-scope")
        for r in admission.spec_of_record_reasons(contradicts)
    )
    infeasible = {**WRITTEN, "feasibility": ["op:noSuchOperation"]}
    assert any(r.startswith("infeasible-ref") for r in admission.spec_of_record_reasons(infeasible))
    assert admission.ask_reasons({"runner": "ask"}) != []


def test_the_worker_reads_a_spec_answer_and_prints_a_big_one_whole() -> None:
    head = "a" * 40
    small = entry._spec_result(json.dumps({"spec": WRITTEN}), head)
    assert small == {"outcome": "specified", "head": head, "spec": WRITTEN}
    big = {**WRITTEN, "cases": [f"CASE {n}. " + "x" * 200 for n in range(1, 30)]}
    packed = entry._spec_result("thinking\n" + json.dumps({"spec": big}), head)
    assert isinstance(packed, entry.Whole) and "spec" not in packed
    assert packed["full"]["sha256"] == entry.full_digest(packed.whole)
    asked = entry._spec_result(json.dumps({"needs-spec": "open-ended"}), head)
    assert asked == {"outcome": "needs-spec", "head": head, "reason": "open-ended"}
    with pytest.raises(entry.WorkerError):
        entry._spec_result("no json here", head)


def test_a_lane_takes_asks_only_when_its_feeder_file_says_so() -> None:
    text = (pathlib.Path(__file__).parents[1] / "src/sortyard/kernel/lane_example.toml").read_text()
    # A lane takes asks where its file lists them (sy-backlog-refuses-unpickable).
    text = 'runners = ["platform", "local-agent", "ask"]\n' + text
    lanes = {(found := capabilities.load(text)).name: found}
    base = f'version = 1\n[[lanes]]\nlane = "{found.name}"\nproject = "p"\n'
    base += 'role-binding = "rb"\non-behalf-of = "lead"\n'
    (asking,) = feeder.load_fed(base + "take-asks = true\n", lanes)
    assert asking.take_asks is True
    with pytest.raises(ValueError):  # a lane that lists asks is fed with take-asks
        feeder.load_fed(base, lanes)
    with pytest.raises(ValueError):
        feeder.load_fed(base + 'take-asks = "yes"\n', lanes)


class _Launched:
    """A launcher as the spec stage's guards see it: the item's spec of now, and what the stage
    writes; nothing reaches a cluster (each guard answers before any Job)."""

    def __init__(self, spec: dict[str, Any]) -> None:
        self.spec: dict[str, Any] = spec
        self.written: list[dict[str, Any]] = []

    def launcher(self) -> Any:
        from sortyard.lane.worker import Launcher, Work, WorkerConfig
        from tests.worker_harness import LANE

        def write(tenant: str, item: str, spec: Any) -> int | None:
            if self.spec == dict(spec):  # as admission.specified: the same one, once
                return len(self.written) + 1
            if self.spec.get("runner") != admission.ASK_RUNNER:
                return None  # as admission.specified: never over a person's spec
            self.written.append(dict(spec))
            self.spec = dict(spec)
            return len(self.written) + 1

        agents = {"build": ["b"], "fix": ["f"], "review": ["r"], "spec": ["s"]}
        return Launcher(
            jobs=None,  # type: ignore[arg-type]
            lookup=lambda tenant, item: Work(LANE, "walwarden/app", self.spec),
            tokens=lambda repository, permissions: "token",
            config=WorkerConfig(agents=agents),
            choose=lambda tenant, mode: ("codex", "", None),
            write_spec=write,
        )


def _stay() -> dict[str, Any]:
    return {"tenant": "acme", "item": "ASK", "state": "specifying", "dispatch": 2}


def test_no_build_or_fix_job_is_made_while_the_spec_is_an_ask() -> None:
    launched = _Launched(dict(ASK))
    for state in ("building", "fixing"):
        call = {**_stay(), "state": state}
        reply = launched.launcher().launch(call)
        assert reply is not None and reply["outcome"] == "unrunnable", reply
        assert "is an ask" in reply["detail"]["finding"]


def test_the_stage_writes_once_never_over_a_persons_spec_and_strips_the_user_flow_flag() -> None:
    launched = _Launched(dict(ASK))
    launcher = launched.launcher()
    reply = {"outcome": "specified", "detail": {"head": "a" * 40, "spec": WRITTEN}}
    first = launcher._spec_of_record(_stay(), "job", reply)
    again = launcher._spec_of_record(_stay(), "job", reply)  # the same result looked at again
    assert first == again and first["outcome"] == "specified"
    (written,) = launched.written
    assert written["ask"] == ASK["outcome"] and written["runner"] == "platform"
    assert all("user-flow" not in test for test in written["acceptance"])
    # A person's spec replaced the ask meanwhile: a late result writes nothing.
    launched.spec = {**WRITTEN, "runner": "platform"}
    assert launcher._spec_of_record(_stay(), "job", reply) is None
    assert len(launched.written) == 1


def test_asks_are_taken_only_where_the_grant_leads_to_the_spec_writer() -> None:
    assert admission.takes_asks(states.load(SPEC_TABLE))
    assert not admission.takes_asks(states.shipped())
    # A table with a spec-writer state that the grant does not lead to (the definitions check
    # takes one reached through a decision, say): its asks would be built first.
    from types import SimpleNamespace

    loaded = states.load(SPEC_TABLE)
    admitted = loaded.state("admitted")
    around = SimpleNamespace(
        states={
            **loaded.states,
            "admitted": SimpleNamespace(queue=True, owner=admitted.owner, next={"x": "building"}),
        }
    )
    assert not admission.takes_asks(around)  # type: ignore[arg-type]


# The spec stage compares the spec it wrote with the ask (SY-DEC-045, spec.ask): a written spec
# that reaches into workflow files the ask did not name goes to a person before any build.
CI = ".github/workflows/ci.yml"
WIDE = {**WRITTEN, "outcome": f"the widget counts to ten, and {CI} runs its test"}


@requires_postgres
def test_a_written_spec_naming_a_workflow_the_ask_does_not_goes_to_a_person(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 1 and CASE 6: the stage ends needs-spec with the widens-ask reason, no build Job is
    made and the ask is still the latest input; a person's change-spec naming the same workflow
    file is held to admission's three checks only, and is accepted."""

    async def scenario() -> None:
        ask = {"runner": "ask", "outcome": "The widget shows the count"}
        actions = {"spec": said({"spec": WIDE})}
        async with world(tmp_path, adopted=SPEC_TABLE, actions=actions) as w:
            assert w.admit("WIDE-1", spec=ask).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get("WIDE-1") == "escalated", "asked")
                for _ in range(3):
                    await service.run_pass()
                    await w.turn()
                assert [brief["mode"] for brief in w.ran] == ["spec"]
                assert "building" not in w.path("WIDE-1")
                assert latest_spec(w, "WIDE-1") == ask  # the ask is still the latest input
                outcomes = [e["facts"].get("outcome") for e in w.timeline("WIDE-1")]
                assert "needs-spec" in outcomes
                question = w.api.ws("GET", "/items/WIDE-1", "viewer").body["question"]
                assert question["cause"] == "needs-spec" and "change-spec" in question["answers"]
                # CASE 6: a person's spec is not compared with the ask.
                persons = {**WIDE, "runner": "platform"}
                answer = {"answer": "change-spec", "reason": "the CI step is wanted"}
                reply = w.api.ws(
                    "POST", "/items/WIDE-1/requests", "operator", {**answer, "spec": persons}
                )
                assert reply.status in (200, 201, 202), reply.body
                assert admission.spec_of_record_reasons(persons) == []
                await drive(w, service, lambda: w.states().get("WIDE-1") == "merged", "merged")
            finally:
                await service.kill()
            assert latest_spec(w, "WIDE-1")["outcome"] == WIDE["outcome"]
            assert "build" in [brief["mode"] for brief in w.ran]
            w.verify()

    asyncio.run(scenario())


@requires_postgres
def test_a_written_spec_naming_the_workflow_the_ask_names_is_built(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 2: the ask names the workflow file exactly, so the written spec is the spec of record
    (runner platform, the ask beside it), and the build runs on it."""

    async def scenario() -> None:
        asked = f"Add a lint step to {CI}"
        ask = {"runner": "ask", "outcome": asked}
        actions = {"spec": said({"spec": WIDE})}
        async with world(tmp_path, adopted=SPEC_TABLE, actions=actions) as w:
            assert w.admit("WIDE-2", spec=ask).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get("WIDE-2") == "merged", "merged")
            finally:
                await service.kill()
            assert [brief["mode"] for brief in w.ran][:2] == ["spec", "build"]
            build_brief = w.ran[1]
            # The build is briefed on the written spec of record: its outcome, runner platform
            # and the ask beside it.
            assert build_brief["spec"]["outcome"] == WIDE["outcome"]
            assert build_brief["spec"]["runner"] == admission.PLATFORM_RUNNER
            assert build_brief["spec"]["ask"] == asked
            w.verify()

    asyncio.run(scenario())


def _written(ask: str, spec: dict[str, Any]) -> tuple[Any, list[dict[str, Any]]]:
    launched = _Launched({"runner": "ask", "outcome": ask})
    reply = {"outcome": "specified", "detail": {"head": "a" * 40, "spec": spec}}
    return launched.launcher()._spec_of_record(_stay(), "job", reply), launched.written


def test_the_stage_ends_needs_spec_naming_the_workflow_path_the_ask_does_not() -> None:
    """CASE 1, as the launcher ends the stay: needs-spec with the widens-ask reason, and no spec
    of record written."""
    got, written = _written("The widget shows the count", WIDE)
    assert got is not None and written == []
    assert got["outcome"] == "needs-spec"
    assert got["detail"]["reason"] == f"widens-ask: the spec names {CI}, which the ask does not"


def test_an_ask_naming_the_path_exactly_authorizes_it_and_prose_does_not() -> None:
    """CASE 2 and CASE 3 through the launcher: the exact path in the ask authorizes it, and the
    spec of record is written; prose about workflow files authorizes nothing."""
    got, written = _written(f"Add a lint step to {CI}", WIDE)
    assert got is not None and got["outcome"] == "specified", got
    assert len(written) == 1
    got, written = _written("Fix the workflow files so CI caches pip", WIDE)
    assert got is not None and got["outcome"] == "needs-spec" and written == []
    assert got["detail"]["reason"] == f"widens-ask: the spec names {CI}, which the ask does not"


def test_an_ask_and_written_spec_with_no_workflow_path_are_specified_as_today() -> None:
    got, written = _written("The widget shows the count", WRITTEN)
    assert got is not None and got["outcome"] == "specified", got
    assert len(written) == 1


def test_each_widening_path_is_one_reason_however_many_texts_name_it() -> None:
    """CASE 4: one reason per path, each named once."""
    action, release = ".github/actions/setup/action.yml", ".github/workflows/release.yml"
    spec = {
        **WRITTEN,
        "cases": [
            f"CASE 1. The widget counts; `{release}` ships it.",
            f"CASE 2. `{release}` again, and `{action}`.",
            "OUT OF SCOPE: `reset` is not changed.",
        ],
        "acceptance": [{"test": "tests/test_widget.py", "name": f"the step in {action}"}],
    }
    got, written = _written("The widget shows the count", spec)
    assert got is not None and got["outcome"] == "needs-spec" and written == []
    reason = got["detail"]["reason"]
    for path in (action, release):
        assert reason.count(f"widens-ask: the spec names {path}, which the ask does not") == 1
    assert sorted(admission.widening_reasons(spec, "The widget shows the count")) == sorted(
        f"widens-ask: the spec names {path}, which the ask does not" for path in (action, release)
    )


def test_every_widening_reason_is_kept_whole_however_many_paths() -> None:
    """One complete reason per path in the stay's outcome, past any length cap on free text:
    the person sees the full scope of the hold."""
    paths = [f".github/workflows/step-{n:02}-of-the-widget-count.yml" for n in range(20)]
    spec = {**WRITTEN, "outcome": "the widget counts, and " + " ".join(paths) + " run it"}
    got, written = _written("The widget shows the count", spec)
    assert got is not None and got["outcome"] == "needs-spec" and written == []
    assert got["detail"]["reason"].split("; ") == [
        f"widens-ask: the spec names {path}, which the ask does not" for path in paths
    ]


def test_the_review_examples_reach_a_person() -> None:
    """CASE 7 through the launcher: emphasis, a lookalike directory, a nested path and another
    case in the ask authorize nothing."""
    for ask in (
        f"Update /__{CI}__",
        "Edit `.github/workflows_`",
        f"Edit tests/fixtures/{CI}",
        ".GitHub/Workflows/ci.yml",
    ):
        got, written = _written(ask, {**WRITTEN, "outcome": f"Update {CI}"})
        assert got is not None and got["outcome"] == "needs-spec" and written == [], ask
        assert got["detail"]["reason"] == f"widens-ask: the spec names {CI}, which the ask does not"


def test_a_lookalike_workflow_directory_in_the_written_spec_is_specified() -> None:
    """CASE 7: `.github/workflows_` is compared by whole components, so it is not a workflow
    path, and the spec naming it is written as the spec of record for an unrelated ask."""
    got, written = _written(
        "The widget shows the count", {**WRITTEN, "outcome": "Edit `.github/workflows_`"}
    )
    assert got is not None and got["outcome"] == "specified", got
    assert len(written) == 1 and written[0]["outcome"] == "Edit `.github/workflows_`"
