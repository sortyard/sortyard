"""Acceptance (sy-red-carries-failure, plan C1, P7): a red verdict carries its failure.

A red head is red only when the CI adapter attaches the failed tests and their output: then the
item goes to a fix (fixing-checks, or fixing after a fix) whose brief shows them. A red head
whose failed checks' output cannot be read is looked at once more; still unread, it is
output-unavailable: no fixer is dispatched, and the item goes to one decision with that cause,
which the table never answers itself, so it is a person's (the lane's resolver). The fault is
the pipeline's, and the stay's detail says so. The shipped table (level 9) takes the outcome
from both CI states; an item on a table without it is answered red as before.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from sortyard import definitions as d
from sortyard.kernel.item import LIMIT_STATUS, OUTPUT_UNAVAILABLE
from sortyard.kernel.states import load, shipped_text
from sortyard.lane.github import UNREAD, CiAdapter, branch_of, readable
from sortyard.lane.worker import FIX, Work, WorkerConfig, brief
from tests.fake_github import APP_ID, KEY, PEM, FakeGitHub, serving
from tests.test_item_workflow import Fakes, kernel, stopped_or_merged, until
from tests.test_lane_github import LANE, REPO, World, red_world
from tests.verify_table import verify_table

TABLE = load(shipped_text())
TEST = "tests/test_widget.py::test_counts_to_ten"
LOG = (
    b"===================== short test summary info =====================\n"
    + f"FAILED {TEST} - AssertionError: 9 != 10\n".encode()
    + b"=============== 1 failed, 12 passed in 1.00s ===============\n"
)


@contextmanager
def world() -> Iterator[World]:
    from sortyard.services.check_output import CheckOutput

    fake = FakeGitHub(APP_ID, KEY.public_key())
    with serving(fake) as url:
        yield World(fake, CheckOutput(APP_ID, PEM, base_url=url), fake.repo(REPO))


@dataclass
class Looks:
    """The stay's saved count (what `count_in_stay` keeps), by (item, dispatch, key)."""

    saved: dict[tuple[str, int, str], dict[str, Any]] = field(default_factory=dict)

    def count(self, call: Mapping[str, Any], key: str, head: str, said: str | None) -> int:
        at = (str(call["item"]), int(call["dispatch"]), key)
        before = self.saved.get(at) or {}
        count = 0 if said is None else (before.get("count", 0) if before.get("head") == head else 0)
        count += said is not None
        self.saved[at] = {"head": head, "count": count, "said": said}
        return count


@dataclass
class OnGitHub(Fakes):
    """Scripted owners, but the CI states are owned by the CI adapter against the fake GitHub.
    The probe at a checking limit is the stay's next look (the observer's, in the service)."""

    ci: CiAdapter | None = None
    looked: int = 0

    def owner(self, call: Mapping[str, Any]) -> Any:
        if self.ci is None or call["state"] not in ("checking", "checking-after-fix"):
            return super().owner(call)
        self.calls.append(call)
        self.looked += 1
        return self.ci(dict(call, item=call["item"]))


def ci_on(w: World, looks: Looks, *, operational: bool = True) -> CiAdapter:
    return CiAdapter(w.port, w.target_of, lambda: not operational, count=looks.count)


def test_a_red_run_with_a_readable_log_goes_to_a_fix_whose_brief_has_the_failed_tests() -> None:
    with world() as w:
        _, head = red_world(w, ["test"], output={"title": "T", "summary": "S"}, log=LOG)
        fakes = OnGitHub(
            script={"fixing-checks": [{"outcome": "stuck", "detail": {"reason": "stop here"}}]},
            ci=ci_on(w, Looks()),
        )
        assert stopped_or_merged(fakes, TABLE) == "escalated"
        states = fakes.states()
        assert states[3:5] == ["checking", "fixing-checks"]
        assert OUTPUT_UNAVAILABLE not in [e.get("outcome") for e in fakes.events]
        # The stay told the adapter it takes output-unavailable; the log was read, so it is red.
        assert OUTPUT_UNAVAILABLE in fakes.calls_for("checking")[0]["detail"]["outcomes"]
        (fix,) = fakes.calls_for("fixing-checks")
        detail = fix["detail"]
        assert detail["head"] == head and detail["failed"] == ["test"]
        assert readable(detail["output"])
        (entry,) = detail["output"]["checks"]
        assert entry["failure"]["failed_tests"] == [
            {"test": TEST, "error": "AssertionError: 9 != 10"}
        ]
        assert TEST in entry["log"]
        # The fixer's brief carries the failed test and its output.
        config = WorkerConfig(agents={"build": ["a"], "fix": ["a"], "review": ["a"]})
        made = brief(FIX, Work(LANE, REPO, {"outcome": "o"}), dict(fix), config)
        assert TEST in made["text"] and "AssertionError: 9 != 10" in made["text"]


def test_after_a_fix_a_red_run_with_a_readable_log_goes_to_fixing() -> None:
    with world() as w:
        red_world(w, ["test"], output={"title": "T", "summary": "S"}, log=LOG)
        ci = ci_on(w, Looks())
        stay = {"outcomes": sorted(TABLE.states["checking-after-fix"].next)}
        call = {"tenant": "acme", "item": "ITEM-1", "state": "checking-after-fix"}
        red = ci({**call, "dispatch": 9, "cause": "outcome", "detail": stay})
        assert red is not None and red["outcome"] == "red"
        assert TABLE.states["checking-after-fix"].next["red"] == "fixing"
        assert red["detail"]["output"]["checks"][0]["failure"]["failed_tests"][0]["test"] == TEST


def test_an_unreadable_red_run_is_looked_at_once_more_then_one_decision_and_no_fixer() -> None:
    with world() as w:
        w.fake.granted["walwarden"]["actions"] = "read"
        head = w.open().head
        said = {"title": "T", "summary": "S"}
        w.fake.check(w.repo, head, "test", "failure", output=said, log=b"x" * 100)
        w.fake.short_logs = True  # every log GitHub gives is cut short: not readable
        reads = w.calls("actions/download-job-logs-for-workflow-run")
        fakes = OnGitHub(ci=ci_on(w, Looks()))

        async def scenario() -> None:
            async with kernel(fakes, TABLE) as k:
                identifier = await k.start(table=TABLE)
                await k.idle_in(identifier, "checking")
                assert fakes.states()[-1] == "checking"  # the first unread look waits
                await k.clock.advance(timedelta(minutes=10))  # the next look
                await until(
                    lambda: asyncio.sleep(0, fakes.states()),
                    lambda states: states[-1:] == ["escalated"],
                    "escalated",
                )

        asyncio.run(scenario())
        states = fakes.states()
        # No fixer is dispatched: from checking to the decision, then to a person.
        assert states[3:] == ["checking", "decision", "escalated"]
        assert not fakes.calls_for("fixing-checks") and not fakes.calls_for("fixing")
        # Looked at twice: the dispatch, then once more (the next look, here at the limit).
        looks = fakes.calls_for("checking")
        assert [c["cause"] for c in looks] == ["outcome", LIMIT_STATUS]
        # The log was asked for (a read that failed is kept by the port: SY check output).
        assert w.calls("actions/download-job-logs-for-workflow-run") - reads == 1
        # One decision, with the cause output-unavailable, recorded against the pipeline.
        (question,) = fakes.questions
        assert question["state"] == "checking" and question["outcome"] == OUTPUT_UNAVAILABLE
        assert question["detail"]["cause"] == OUTPUT_UNAVAILABLE
        assert question["detail"]["fault"] == "pipeline"
        assert "not the change" in question["detail"]["reason"]
        assert question["detail"]["head"] == head and question["detail"]["failed"] == ["test"]
        decided = [e for e in fakes.events if e["state"] == "decision"]
        assert len(decided) == 1 and decided[0]["outcome"] == OUTPUT_UNAVAILABLE
        # The table never answers it itself: a person does.
        answer = next(e for e in fakes.events if e["state"] == "escalated")["decision"]
        assert answer["answer"] == "escalate" and answer["source"] == "escalation"


def test_the_adapter_waits_on_the_first_unread_look_and_counts_by_head() -> None:
    with world() as w:
        w.fake.granted["walwarden"]["actions"] = "read"
        head = w.open().head
        w.fake.check(w.repo, head, "test", "failure", output={"title": "T", "summary": "S"})
        w.fake.short_logs = True
        looks = Looks()
        ci = ci_on(w, looks)
        stay = {"outcomes": sorted(TABLE.states["checking"].next)}
        call = {"tenant": "acme", "item": "ITEM-1", "state": "checking", "dispatch": 4}
        first = ci.observe({**call, "cause": "outcome", "detail": stay})
        assert first.outcome is None and "read again next" in first.detail["waiting"]
        assert first.detail[UNREAD] == {"head": head, "count": 1, "said": "no log was read"}
        # A new head starts over at one.
        new = w.fake.push(w.repo, branch_of("ITEM-1"))
        w.fake.check(w.repo, new, "test", "failure", output={"title": "T", "summary": "S"})
        assert ci.observe({**call, "cause": "outcome", "detail": stay}).outcome is None
        second = ci.observe({**call, "cause": "outcome", "detail": stay})
        assert second.outcome == OUTPUT_UNAVAILABLE and second.detail["head"] == new
        # Without a store the count rides in the stay's detail as the call carries it.
        plain = CiAdapter(w.port, w.target_of)
        waited = plain.observe({**call, "cause": "outcome", "detail": stay})
        assert waited.outcome is None
        again = {**stay, UNREAD: waited.detail[UNREAD]}
        assert plain.observe({**call, "cause": "outcome", "detail": again}).outcome == (
            OUTPUT_UNAVAILABLE
        )


def test_a_stay_whose_table_does_not_take_it_is_answered_red_as_before() -> None:
    """An item on a table without output-unavailable (the verify table, an adopted copy from
    before) is sent no `outcomes` on its CI stays and is answered red, output or not."""
    verify = verify_table()
    assert OUTPUT_UNAVAILABLE not in verify.states["checking"].next
    with world() as w:
        w.fake.granted["walwarden"]["actions"] = "read"
        head = w.open().head
        w.fake.check(w.repo, head, "test", "failure", output={"title": "T", "summary": "S"})
        w.fake.short_logs = True
        fakes = OnGitHub(
            script={"fixing": [{"outcome": "stuck", "detail": {"reason": "stop"}}]},
            ci=ci_on(w, Looks()),
        )
        assert stopped_or_merged(fakes, verify) == "escalated"
        assert "outcomes" not in fakes.calls_for("checking")[0]["detail"]
        assert fakes.calls_for("fixing")  # the fixer was sent, as before this change
        assert not readable(fakes.calls_for("fixing")[0]["detail"]["output"])


def test_the_shipped_table_takes_output_unavailable_and_the_registry_accepts_it_at_level_9() -> (
    None
):
    assert TABLE.version == 9
    for name in ("checking", "checking-after-fix"):
        assert TABLE.states[name].next[OUTPUT_UNAVAILABLE] == "decision", name
    assert OUTPUT_UNAVAILABLE in TABLE.states["decision"].not_by_table["outcomes"]
    errors, record = d.check(d.STATE_TABLE, shipped_text())
    assert errors == [] and record is not None
    assert d.check(d.STATE_TABLE, shipped_text(), (9,))[0] == []
