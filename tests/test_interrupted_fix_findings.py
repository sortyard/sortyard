"""Acceptance (sy-cut-off-fix-keeps-findings): a fix whose Job dies costs one round, and no
review finding is lost with it.

A review gives seven findings, one of kind data-loss, and the fix's Job ends without a result (a
dropped connection). A person answers through the API, and the next fix's brief holds what it must.
The API, the kernel service, the engine, the database and the worker's entry point are real; the
agent is scripted, and GitHub and the cluster are the strict fakes (tests/runtime_harness.py).
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from sortyard.kernel.states import shipped_text
from sortyard.lane.worker import CONFIGMAP, Work, WorkerConfig, brief, written_size
from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, spec, world
from tests.test_lane_worker import AGENTS
from tests.worker_harness import LANE

ITEM = "CUT-OFF"
# As the review's result gives them: the blocking one first, and a kind named only if it blocks.
SEVEN = [
    {
        "key": f"finding-{n}",
        "kind": "data-loss" if n == 3 else None,
        "text": f"Finding {n}: " + "what the reviewer saw. " * 10 + f"End of {n}.",
    }
    for n in (3, 1, 2, 4, 5, 6, 7)
]


class Flow:
    """The item in its world, as a person sees and answers it."""

    def __init__(self, w: World, service: Service) -> None:
        self.w, self.service = w, service

    def briefs(self, mode: str) -> list[dict[str, Any]]:
        return [b for b in self.w.ran if b["mode"] == mode]

    async def asked(self, cause: str) -> None:
        """Run until a person must answer, for `cause`."""
        await drive(self.w, self.service, lambda: self.w.path(ITEM)[-1:] == ["escalated"], cause)
        question = self.w.api.ws("GET", f"/items/{ITEM}", "viewer").body["question"]
        assert question["cause"] == cause, question

    def answer(
        self, answer: str, more: dict[str, Any] | None = None, role: str = "operator"
    ) -> None:
        body = {"answer": answer, "reason": f"words of the {answer}", **(more or {})}
        reply = self.w.api.ws("POST", f"/items/{ITEM}/requests", role, body)
        assert reply.status == 202, reply.body

    async def next_fix(self) -> dict[str, Any]:
        """The brief of the fix that runs next."""
        ran = len(self.briefs("fix"))
        await drive(self.w, self.service, lambda: len(self.briefs("fix")) > ran, "the next fix")
        return self.briefs("fix")[ran]


@asynccontextmanager
async def flow(
    tmp_path: pathlib.Path, *rounds: Any, review: str = "review-seven"
) -> AsyncIterator[Flow]:
    actions = {
        "build": "commit:feature.txt",
        "fix": "fix-rounds:" + json.dumps(rounds),
        "review": review,
    }
    async with world(tmp_path, adopted=shipped_text(), actions=actions) as w:
        admitted = w.admit(ITEM, needs=["secret:MODEL_API_KEY"])
        assert admitted.status == 201, admitted.body
        service = Service(w)
        try:
            yield Flow(w, service)
        finally:
            await service.kill()


def handed(brief: dict[str, Any]) -> list[dict[str, Any]]:
    """The findings a fix's brief hands it, each as the reviewer wrote it."""
    found = brief["finding"].get("findings") or []
    return [{k: f.get(k) for k in ("key", "kind", "text")} for f in found]


@requires_postgres
@pytest.mark.parametrize("answer", ["continue", "direct", "change-spec"])
def test_a_fix_that_died_hands_on_every_finding_with_the_persons_words(
    tmp_path: pathlib.Path, answer: str
) -> None:
    """CASE 1 and CASE 2, and the other answers that send the item on."""

    async def scenario() -> None:
        # The kernel sends a dead fix again once by itself; the second death asks a person.
        async with flow(tmp_path, "die", "die", []) as f:
            await f.asked("limit")
            assert [handed(b) for b in f.briefs("fix")] == [SEVEN, SEVEN]
            more = {"spec": spec("it counts to eleven")} if answer == "change-spec" else {}
            f.answer(answer, more)
            brief = await f.next_fix()
            assert handed(brief) == SEVEN
            assert brief["finding"]["direction"] == f"words of the {answer}"
            assert [a["key"] for a in brief["answers"]] == [s["key"] for s in SEVEN]
            # Nor is the list cut where the brief tells the item's earlier rounds.
            (told,) = [r["output"] for r in brief["history"] if r.get("finding") == "finding-3"]
            assert all(found["text"] in told for found in SEVEN)

    asyncio.run(scenario())


@pytest.mark.usefixtures("held_table")
@requires_postgres
def test_a_fix_that_gave_a_result_carries_only_what_it_left_unresolved(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 3."""

    async def scenario() -> None:
        async with flow(tmp_path, ["finding-3", "finding-6"], []) as f:
            await f.asked("unresolved")
            f.answer("continue")
            assert handed(await f.next_fix()) == [SEVEN[0], SEVEN[5]]

    asyncio.run(scenario())


@pytest.mark.usefixtures("held_table")
@requires_postgres
def test_a_carried_data_loss_finding_stays_open_until_answered_or_closed(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 4: the fix it is carried to leaves it: a person is asked again. The next fix answers
    it: the next review is told it, raises it again, and holds the item until an admin closes it."""

    async def scenario() -> None:
        async with flow(tmp_path, "die", "die", ["finding-3"], []) as f:
            await f.asked("limit")
            f.answer("continue")
            await f.next_fix()
            await f.asked("unresolved")
            f.answer("continue")
            assert handed(await f.next_fix()) == [SEVEN[0]]
            await f.asked("unanswered-after-fix")
            review = f.briefs("review")[-1]
            assert "fix-diff-review" in review["text"] and SEVEN[0]["text"] in review["text"]
            assert "merged" not in f.w.path(ITEM)
            f.answer("waive", role="admin")
            await drive(f.w, f.service, lambda: f.w.path(ITEM)[-1:] == ["merged"], "merged")

    asyncio.run(scenario())


@requires_postgres
def test_findings_that_escape_long_still_reach_the_fix_whole(tmp_path: pathlib.Path) -> None:
    """The rounds' quote of the findings, escaped twice, would take the brief past its ConfigMap:
    the fix starts all the same, and so does the next one after it died, with all six whole."""

    async def scenario() -> None:
        async with flow(tmp_path, "die", "die", [], review="review-quoted") as f:
            await f.asked("limit")
            f.answer("continue")
            await f.next_fix()
            text = json.dumps([""] * 6666, separators=(",", ":"))
            for sent in f.briefs("fix"):
                assert [(h["key"], h["text"]) for h in handed(sent)] == [
                    (f"finding-{n}", text) for n in range(1, 7)
                ]
                (told,) = [r["output"] for r in sent["history"] if r.get("finding") == "finding-1"]
                assert told.startswith("6 findings, by key and kind only")
                assert all(f"finding-{n}" in told for n in range(1, 7))

    asyncio.run(scenario())


def quoting(text: str, count: int, rounds: int = 1) -> dict[str, Any]:
    """An owner's call whose rounds each quote `count` findings of `text`, handed whole too."""
    found = [{"key": f"k{n}", "kind": "data-loss", "text": text} for n in range(count)]
    told = {"state": "building", "outcome": "built", "finding": "k0", "output": str(found)}
    return {
        "tenant": "t",
        "item": ITEM,
        "dispatch": 9,
        "detail": {"finding": "k0", "findings": found},
        "history": [told] * rounds,
    }


@pytest.mark.parametrize("mode", ["fix", "build"])
@pytest.mark.parametrize("text", ['"' * 19999, "\\" * 9999, "\x01" * 5000, "\u6f22" * 9999])
def test_a_brief_whose_rounds_quote_findings_fits_its_configmap(mode: str, text: str) -> None:
    """Every brief that tells the rounds, whatever escapes in them, and with the room the launcher
    keeps for what it adds: the newest quote gives way first, and only as far as is needed."""
    work = Work(LANE, "sortyard/sortyard", spec("it counts"))
    config = WorkerConfig(agents=AGENTS)
    call = quoting(text, 2, rounds=12)
    made = brief(mode, work, call, config)
    assert written_size(made) <= CONFIGMAP
    if mode == "fix":
        assert made["finding"]["findings"] == call["detail"]["findings"]
    whole = [r["output"] == call["history"][0]["output"] for r in made["history"]]
    assert whole == sorted(whole, reverse=True) and True in whole and False in whole
    assert all("by key and kind only" in r["output"] for r in made["history"][whole.index(False) :])
    room = CONFIGMAP - written_size(made) + 1
    assert written_size(brief(mode, work, call, config, room=room)) <= CONFIGMAP - room


def test_rounds_whose_findings_names_do_not_fit_either_say_so() -> None:
    work = Work(LANE, "sortyard/sortyard", spec("it counts"))
    call = quoting("short", 3000, rounds=20)
    call["detail"]["findings"] = call["detail"]["findings"][:7]
    made = brief("fix", work, call, WorkerConfig(agents=AGENTS))
    assert written_size(made) <= CONFIGMAP
    assert made["finding"]["findings"] == call["detail"]["findings"]
    assert made["history"][-1]["output"].startswith("findings left out")
    assert "by key and kind only" in made["history"][0]["output"]
