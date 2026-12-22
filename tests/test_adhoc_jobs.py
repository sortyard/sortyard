"""Ad-hoc jobs (sy-adhoc-job-endpoint): a prompt posted to createAdhocJob comes back as a
reviewed report, with no item spec written and no pull request.

Through the API over HTTP and the runtime harness (tests/runtime_harness.py): the kernel service
and the API run for real against Postgres, the engine's development server, and the GitHub and
Kubernetes fakes.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from typing import Any

import psycopg

from sortyard.api import handlers
from sortyard.engine import EngineUnavailable
from tests.api_harness import Api, FakeStarts, example_kernel, running_api
from tests.pg import requires_postgres
from tests.runtime_harness import REPO, Service, World, drive, world
from tests.worker_harness import git

PROMPT = "How many widgets fit in the box?\nSay how you counted."
REPORT = {"artifact": "report", "text": "Ten widgets fit: two layers of five."}
JOB = {"project_id": "proj-a", "lane": "walwarden", "prompt": PROMPT}
FIELDS = ("project_id", "lane", "prompt", "title")
REF_WRITES = ("git/create-ref", "git/delete-ref", "git/update-ref", "pulls/create", "pulls/merge")


def said(answer: dict[str, Any]) -> str:
    return "say:" + json.dumps(answer)


def follow_noncode(w: World) -> None:
    body = {"follow": "noncode-stage", "project_id": "proj-a", "reason": "prompts are answered"}
    made = w.api.ws("POST", "/definitions/state-table/versions", "operator", body)
    assert made.status == 201, made.body


def branches(w: World) -> tuple[str, dict[str, str]]:
    """Every ref there is: on the git remote the workers push to, and as GitHub shows them."""
    return git("for-each-ref", cwd=w.bare), dict(w.repo.refs)


def stored(w: World) -> list[Any]:
    """Every row an admission could write: items, specs, pins, links, events, audit entries."""
    tables = ("item", "item_spec", "item_pin", "item_link", "event", "audit_log")
    with w.connect() as conn:
        return [
            conn.execute(f"SELECT t::text FROM sortyard.{table} AS t ORDER BY 1").fetchall()
            for table in tables
        ]


@requires_postgres
def test_a_prompt_comes_back_as_a_reviewed_report(tmp_path: pathlib.Path) -> None:
    """CASE 1, 2: the call admits an item with the built spec and returns its id; the item is
    drafted, reviewed and delivered, getItem gives the report, and no branch or pull request
    is made."""

    async def scenario() -> None:
        actions = {
            "draft": said({"deliverable": REPORT}),
            "delivery-review": said({"delivery-review": "accepted"}),
        }
        async with world(tmp_path, adopted=None, actions=actions) as w:
            follow_noncode(w)
            refs = branches(w)
            assert "refs/heads/main" in refs[0]
            made = w.api.ws("POST", "/adhoc-jobs", "operator", JOB)
            assert made.status == 201, made.body
            item = made.body["id"]
            assert (made.body["repository"], made.body["base"]) == (REPO, "main")
            got = w.api.ws("GET", f"/items/{item}", "viewer").body
            assert got["title"] == "How many widgets fit in the box?"
            assert got["spec"] == {
                "outcome": PROMPT,
                "workflow": "noncode",
                "runner": "platform",
                "acceptance": [
                    {"name": "a report that answers the prompt", "test": "artifact:report"}
                ],
            }
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get(item) == "delivered", "delivered")
            finally:
                await service.kill()
            assert [b["mode"] for b in w.ran] == ["draft", "delivery-review"]
            assert PROMPT.splitlines()[0] in w.ran[0]["text"]
            got = w.api.ws("GET", f"/items/{item}", "viewer").body
            assert got["state"] == "delivered"
            assert got["spec"]["deliverable"]["text"] == REPORT["text"]
            assert [s for s in w.fake.requests if s.operation in REF_WRITES] == []
            assert not w.repo.pulls
            assert branches(w) == refs
            # A title given is the item's.
            titled = w.api.ws("POST", "/adhoc-jobs", "admin", {**JOB, "title": "Box size"})
            assert titled.status == 201 and titled.body["id"] != item
            named = w.api.ws("GET", f"/items/{titled.body['id']}", "viewer").body
            assert named["title"] == "Box size"

    asyncio.run(scenario())


@requires_postgres
def test_a_job_whose_start_was_not_answered_is_finished_by_the_same_request(
    tmp_path: pathlib.Path,
) -> None:
    """The engine takes the start and its answer is lost: 503, naming the id the job was given.
    The same request again admits that id, whose one workflow delivers the report; posted once
    more it is a new job, as any finished request's repeat is."""

    async def scenario() -> None:
        actions = {
            "draft": said({"deliverable": REPORT}),
            "delivery-review": said({"delivery-review": "accepted"}),
        }
        async with world(tmp_path, adopted=None, actions=actions, lost_starts=1) as w:
            follow_noncode(w)
            lost = w.api.ws("POST", "/adhoc-jobs", "operator", JOB)
            assert lost.status == 503, lost.body
            item = lost.body["item_id"]
            assert item in lost.body["detail"]
            assert w.api.ws("GET", f"/items/{item}", "viewer").status == 404
            again = w.api.ws("POST", "/adhoc-jobs", "operator", JOB)
            assert (again.status, again.body["id"]) == (201, item), again.body
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get(item) == "delivered", "delivered")
            finally:
                await service.kill()
            got = w.api.ws("GET", f"/items/{item}", "viewer").body
            assert got["spec"]["deliverable"]["text"] == REPORT["text"]
            assert [b["item"] for b in w.ran] == [item, item]  # its draft and its review, once
            repeat = w.api.ws("POST", "/adhoc-jobs", "operator", JOB)
            assert repeat.status == 201 and repeat.body["id"] != item

    asyncio.run(scenario())


class Starts(FakeStarts):
    """An engine that fails the next starts: `down` before it takes one, `lost` after."""

    def __init__(self) -> None:
        super().__init__()
        self.next: list[str] = []

    def __call__(self, tenant: str, item: str, risk_tier: str, table: Any) -> None:
        failure = self.next.pop(0) if self.next else None
        if failure == "down":
            raise EngineUnavailable("no engine")
        super().__call__(tenant, item, risk_tier, table)
        if failure == "lost":
            raise TimeoutError("the answer was lost")


@requires_postgres
def test_only_the_same_request_takes_an_unfinished_job() -> None:
    """Whether the engine took the start or was away, and however often it fails to answer, the
    same request finishes the same job; another request never takes it."""
    starts = Starts()
    where: list[str] = []
    (lane,) = example_kernel().lanes.values()
    kernel = handlers.Kernel(
        {lane.name: lane},
        starts,
        lambda: psycopg.connect(where[0]),
        lambda: dict(starts.markers),
        starts.started_with,
    )
    for api in running_api(kernel=kernel):
        where.append(api.conninfo)
        follow = {"follow": "noncode-stage", "project_id": "proj-a", "reason": "prompts"}
        assert api.ws("POST", "/definitions/state-table/versions", "operator", follow).status == 201

        def post(api: Api, **change: str) -> Any:
            job = {"project_id": "proj-a", "lane": lane.name, "prompt": PROMPT, **change}
            return api.ws("POST", "/adhoc-jobs", "operator", job)

        for failure in ("down", "lost"):
            starts.next = [failure]
            lost = post(api)
            assert lost.status == 503, lost.body
            item = lost.body["item_id"]
            starts.reads_lost = 1  # the retry's own read of the engine is not answered either
            still = post(api)
            assert (still.status, still.body["item_id"]) == (503, item)
            for other in ({"prompt": "Another?"}, {"title": "Another"}):
                made = post(api, **other)
                assert made.status == 201 and made.body["id"] != item, made.body
            done = post(api)
            assert (done.status, done.body["id"]) == (201, item), done.body
            assert [started[1] for started in starts.started].count(item) == 1
            fresh = post(api)
            assert fresh.status == 201 and fresh.body["id"] != item


@requires_postgres
def test_a_refused_prompt_writes_nothing(tmp_path: pathlib.Path) -> None:
    """CASE 3, 4, 5: a project whose table has no drafting state is refused with admission's
    reason; an empty prompt, an unknown lane and an unknown key are 422; a viewer gets 403.
    None of them writes anything."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None) as w:
            before = stored(w)
            refused = w.api.ws("POST", "/adhoc-jobs", "operator", JOB)
            assert refused.status == 422, refused.body
            assert any(r.startswith("no-noncode-stage:") for r in refused.body["reasons"])
            assert stored(w) == before

            follow_noncode(w)
            before = stored(w)
            changes: list[dict[str, Any]] = [
                {"prompt": ""},
                {"prompt": " \n"},
                *({key: f"ten{bad}"} for key in FIELDS for bad in ("\x00", "\ud800")),
                *({key: ""} for key in FIELDS),
                {"lane": "nowhere"},
                {"spec": {}},
            ]
            for change in changes:
                refused = w.api.ws("POST", "/adhoc-jobs", "operator", {**JOB, **change})
                assert refused.status == 422, (change, refused.body)
                if change == {"lane": "nowhere"}:
                    assert [r.split(":")[0] for r in refused.body["reasons"]] == ["unknown-lane"]
            assert w.api.ws("POST", "/adhoc-jobs", "operator").status == 400  # no body at all
            assert w.api.ws("POST", "/adhoc-jobs", "viewer", JOB).status == 403
            assert stored(w) == before

    asyncio.run(scenario())
