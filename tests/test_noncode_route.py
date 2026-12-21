"""The non-code workflow's marked route (sy-noncode-route), through the API and the lane runtime.

The runtime harness (tests/runtime_harness.py): the kernel service and the API run for real
against Postgres, the engine's development server, and the GitHub and Kubernetes fakes. A
project follows the non-code stage (`states.noncode_stage_text`) through the API, as a person
does; items are admitted over HTTP and driven by the kernel service.

- CASE 7: an unmarked item under the non-code table passes drafting at once (`change`), with
  no Job, and is built, reviewed and merged as today.
- CASE 8: under the non-code stage over the design workflow, a risky change item goes drafting,
  then designing, with no draft Job.
- CASE 13 and planning: a marked item is planned with no ref written (read-only), reaches
  drafting's limit, and that decision is a person's, offered no build, fix or check answer; a
  build answer is refused 422.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from datetime import timedelta
from typing import Any

from sortyard.kernel import states
from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, spec, world

NONCODE_SPEC = {
    "runner": "local-agent",
    "workflow": "noncode",
    "outcome": "a written answer to the owner's question",
    "acceptance": [{"test": "artifact:answer", "name": "the answer"}],
}
DESIGN = {
    "rule": "A Job's environment holds exactly the credential resolved for its stage.",
    "place": "src/widget/env.py: environment()",
    "covers": ["the widget counts to ten with the resolved credential only"],
    "doctrine": ["R1"],
    "unchanged": ["the widget's reset"],
}
APPROVED = {"design-review": "approved", "checked": ["one rule, one place", "R1", "scope"]}
REF_WRITES = ("git/create-ref", "git/delete-ref", "git/update-ref")


def follow(w: World, follow: str) -> None:
    body = {"follow": follow, "reason": "non-code work is drafted and delivered"}
    made = w.api.ws("POST", "/definitions/state-table/versions", "operator", body)
    assert made.status == 201, made.body


def outcomes(w: World, item: str) -> list[Any]:
    return [event["facts"].get("outcome") for event in w.timeline(item)]


def ref_writes(w: World) -> list[str]:
    return [seen.operation for seen in w.fake.requests if seen.operation in REF_WRITES]


@requires_postgres
def test_an_unmarked_item_passes_drafting_with_no_job_and_merges(tmp_path: pathlib.Path) -> None:
    """CASE 7: under the non-code table an item whose spec does not say workflow noncode goes
    from drafting to its build at once with no Job, and is built, reviewed and merged."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None) as w:
            follow(w, "noncode-stage")
            effective = w.api.ws("GET", "/definitions/state-table", "viewer").body
            assert "[states.drafting]" in effective["text"]
            assert w.admit("PLAIN-1").status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get("PLAIN-1") == "merged", "merged")
            finally:
                await service.kill()
            path = w.path("PLAIN-1")
            assert path.index("drafting") < path.index("building")
            assert "delivery-review" not in path and "delivered" not in path
            assert "change" in outcomes(w, "PLAIN-1")
            assert [b["mode"] for b in w.ran] == ["build", "review"]

    asyncio.run(scenario())


@requires_postgres
def test_a_risky_change_item_goes_drafting_then_designing_with_no_draft_job(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 8: under the non-code stage over the design workflow, a change spec (no workflow
    noncode) holding R1 (a credential hold, sy-design-routing-narrow) is admitted, goes drafting
    then designing, and no draft Job is made."""

    async def scenario() -> None:
        actions = {
            "design": "say:" + json.dumps({"design": DESIGN}),
            "design-review": "say:" + json.dumps(APPROVED),
        }
        doctrine = "R1. One credential.\nR4. Collect."
        async with world(tmp_path, adopted=None, actions=actions, doctrine=doctrine) as w:
            follow(w, "noncode-design-stage")
            risky = {**spec(), "holds": ["R1"]}
            admitted = w.admit("RISKY-1", spec=risky)
            assert admitted.status == 201, admitted.body
            # The same hold on a non-code spec is refused before any item exists.
            held = w.admit("NC-HELD", spec={**NONCODE_SPEC, "holds": ["R4"]})
            assert held.status == 422 and "noncode-holds" in json.dumps(held.body)
            assert "NC-HELD" not in w.states()
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get("RISKY-1") == "merged", "merged")
            finally:
                await service.kill()
            path = w.path("RISKY-1")
            assert path.index("drafting") < path.index("designing") < path.index("building")
            modes = [b["mode"] for b in w.ran]
            assert "draft" not in modes and "delivery-review" not in modes
            assert modes[:2] == ["design", "design-review"]

    asyncio.run(scenario())


@requires_postgres
def test_a_marked_item_is_planned_read_only_and_its_drafting_limit_is_a_persons(
    tmp_path: pathlib.Path,
) -> None:
    """A marked item's planning writes no ref; it reaches drafting (its draft Job held here, so
    it never runs); drafting's limit puts it to a person, who is offered no build, fix or check
    answer, and whose restart, rebuild, recheck or direct is refused 422."""
    quick = states.noncode_stage_text().replace(
        'limit = "30m"\ndefault = { retry = 1, then = "decision" }\nreason = "draft-in-progress"',
        'limit = "2s"\ndefault = { retry = 1, then = "decision" }\nreason = "draft-in-progress"',
    )
    assert quick != states.noncode_stage_text()

    async def scenario() -> None:
        # A valid binding (the codex template's Codex login), so each draft Job is made and the
        # limit is reached by the Job never answering, not by a launch that made none.
        draft = 'say:{"deliverable": {"artifact": "memo", "text": "x"}}'
        async with world(tmp_path, adopted=quick, actions={"draft": draft}) as w:
            w.held.add("NC-1:draft")  # its draft Jobs never run: the limit is reached
            assert w.admit("NC-1", spec=NONCODE_SPEC).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get("NC-1") == "escalated", "escalated")
            finally:
                await service.kill()
            path = w.path("NC-1")
            assert "drafting" in path
            # CASE 12: the limit's one retry is spent (a second draft Job, a new dispatch)
            # before the decision, and no stay answered at once as a person's (no binding).
            facts = [e["facts"] for e in w.timeline("NC-1")]
            assert "needs-direction" not in [f.get("outcome") for f in facts], facts
            limits = [
                (e["transition"]["from"], e["transition"]["to"])
                for e in w.timeline("NC-1")
                if e["transition"]["name"] == "limit"
            ]
            assert limits == [("drafting", "drafting"), ("drafting", "decision")], limits
            assert not {"building", "checking", "reviewing", "fixing"} & set(path)
            assert w.ran == []  # its draft Job never ran, and nothing was built
            assert ref_writes(w) == []  # planning read the repository and wrote no ref
            got = w.api.ws("GET", "/items/NC-1", "viewer").body["question"]
            offered = got["answers"]
            assert offered and set(offered) <= {"continue", "withdraw", "wait", "escalate"}
            for answer in ("restart", "rebuild", "recheck", "direct", "relink"):
                refused = w.api.ws(
                    "POST", "/items/NC-1/requests", "admin", {"answer": answer, "reason": "build"}
                )
                assert refused.status == 422, (answer, refused.body)

    asyncio.run(scenario())


def _noncode_workflow(
    script: dict[str, list[Any]], decisions: list[Any], late: bool = False
) -> list[Any]:
    """Run one item through the item workflow on the non-code table with scripted owners and a
    decision policy (tests/test_item_workflow), until it waits on a person; its events."""
    from tests.test_item_workflow import Fakes, kernel

    table = states.load(states.noncode_stage_text())
    fakes = Fakes(script=script, decisions=list(decisions))

    async def scenario() -> None:
        async with kernel(fakes, table) as k:
            identifier = await k.start("NC-W", table=table)
            for _ in range(2 if late else 0):  # drafting's author answers nothing: its limit
                await k.idle_in(identifier, "drafting")  # passes, its one retry's too (CASE 12)
                await k.clock.advance(timedelta(minutes=31))
            await k.idle_in(identifier, "escalated")

    asyncio.run(scenario())
    return [event for event in fakes.events if event["item"] == "NC-W"]


def test_a_second_revise_is_a_persons_stop_before_any_policy() -> None:
    """The delivery review's first revise sends the draft back to its author once; a second is
    a person's stop: a policy's continue is not taken, and the item never reaches delivered."""
    events = _noncode_workflow(
        {
            "drafting": [{"outcome": "drafted"}, {"outcome": "drafted"}],
            "delivery-review": [{"outcome": "revise"}, {"outcome": "revise"}],
        },
        [{"answer": "continue", "reverse": "back to drafting"}] * 3,
    )
    path = [event["state"] for event in events]
    assert path.count("drafting") == 2 and "delivered" not in path
    assert path[-2:] == ["decision", "escalated"]
    assert events[-1]["decision"]["source"] == "escalation"


def test_drafting_retries_spent_is_a_persons_stop_before_any_policy() -> None:
    """Drafting's limit (its retries spent) is a person's stop: a policy that would withdraw
    the item is not taken."""
    events = _noncode_workflow(
        {"drafting": [None, None, None]},
        [{"answer": "withdraw", "reverse": "admit it again"}] * 3,
        late=True,
    )
    path = [event["state"] for event in events]
    assert "withdrawn" not in path and path[-2:] == ["decision", "escalated"]
    assert events[-1]["decision"]["source"] == "escalation"


def test_a_table_pinned_before_the_retry_route_keeps_its_noncode_route() -> None:
    """R11: a non-code table an earlier release validated and pinned (its delivery stops'
    default straight to the decision, no retry) is still the non-code route once read back
    from its saved record: its marked items are never turned into code work, and the launch
    guard refuses to build them. Only a table adopted or pinned now must carry the one retry
    (CASE 12): adoption and a new admission refuse the earlier one."""
    from sortyard import definitions
    from sortyard.kernel import admission
    from sortyard.lane.worker import Launcher, Work

    earlier = states.noncode_stage_text().replace(
        'default = { retry = 1, then = "decision" }', 'default = { to = "decision" }'
    )
    assert earlier.count('default = { to = "decision" }') >= 2
    pinned = states.from_record(states.to_record(states.load(earlier)))
    assert states.noncode_active(NONCODE_SPEC, pinned)
    drafting = states.noncode_route(pinned)
    assert drafting is not None and drafting.name == "drafting"
    assert not states.noncode_active({**NONCODE_SPEC, "workflow": "change"}, pinned)
    # The launch guard reads the same activation: a build of the pinned item is unrunnable.
    launcher = Launcher.__new__(Launcher)
    launcher._lookup = lambda tenant, item: Work(None, "o/r", NONCODE_SPEC)  # type: ignore
    launcher._pinned_table = lambda tenant, item: pinned
    assert launcher._noncode("t", "NC-1")
    # A table adopted or pinned now must carry the retry route.
    errors, _ = definitions._table_errors(earlier, definitions.READ)
    assert any("one retry" in e for e in errors), errors
    assert any("no-noncode-stage" in r for r in admission.noncode_reasons(NONCODE_SPEC, pinned))
    current = states.load(states.noncode_stage_text())
    assert admission.noncode_reasons(NONCODE_SPEC, current) == []
