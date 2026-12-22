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
import threading
import time
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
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
        #: When set, a read of a start says it was reached, then waits to be let go: the
        #: request that reads holds its id's admission lock meanwhile.
        self.held: tuple[threading.Event, threading.Event] | None = None

    def started_with(self, tenant: str, item: str) -> dict[str, Any] | None:
        held, self.held = self.held, None
        if held is not None:
            held[0].set()
            assert held[1].wait(30)
        return super().started_with(tenant, item)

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
    for api, base in on(starts):

        def post(api: Api, job: Any = base, **change: str) -> Any:
            return api.ws("POST", "/adhoc-jobs", "operator", {**job, **change})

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


def on(starts: Starts) -> Iterator[tuple[Api, dict[str, str]]]:
    """The API on `starts`, its project under the non-code stage, and a job to post to it."""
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
        yield api, {"project_id": "proj-a", "lane": lane.name, "prompt": PROMPT}


@requires_postgres
def test_a_retry_after_the_markers_changed_is_refused_and_starts_nothing() -> None:
    """The start was taken and its answer lost, then the deployment's merge-gate marker changed:
    the same request is refused as admission refuses it, naming the job's id, and starts no
    second workflow. With the marker back, it finishes the job."""
    starts = Starts()
    for api, job in on(starts):
        starts.next = ["lost"]
        lost = api.ws("POST", "/adhoc-jobs", "operator", job)
        assert lost.status == 503, lost.body
        item = lost.body["item_id"]
        starts.markers = {"merge_gate": True}
        for _ in range(2):
            refused = api.ws("POST", "/adhoc-jobs", "operator", job)
            assert refused.status == 409, refused.body
            assert refused.body["reason_code"] == "different_markers"
            assert refused.body["item_id"] == item
            assert "another prompt or title" in refused.body["detail"]
        assert starts.sent == [item]
        other = api.ws("POST", "/adhoc-jobs", "operator", {**job, "title": "Another"})
        assert other.status == 201 and other.body["id"] != item, other.body
        starts.markers = {"merge_gate": False}
        done = api.ws("POST", "/adhoc-jobs", "operator", job)
        assert (done.status, done.body["id"]) == (201, item), done.body
        assert [started[1] for started in starts.started] == [item, other.body["id"]]


@requires_postgres
def test_two_retries_at_once_get_the_same_job() -> None:
    """A retry posted while another holds the job's admission waits for it and gets that job,
    whether the first finishes it or fails again: no second workflow is started."""
    starts = Starts()
    for api, job in on(starts):
        for first_status in (201, 503):
            starts.next = ["lost"]
            lost = api.ws("POST", "/adhoc-jobs", "operator", job)
            assert lost.status == 503, lost.body
            item = lost.body["item_id"]
            begun = len(starts.started)
            starts.reads_lost = int(first_status == 503)
            one, two = two_at_once(api, starts, job)
            assert one.status == first_status, one.body
            assert one.body["id" if first_status == 201 else "item_id"] == item
            assert (two.status, two.body["id"]) == (201, item), two.body
            assert len(starts.started) == begun


@requires_postgres
def test_a_retry_that_waited_is_answered_with_the_committed_job() -> None:
    """The retry that waited while another finished the job gets that job, sending the engine
    nothing, whether the engine is away or loses its answer by then, or the item was changed
    since. A refusal would have its caller post again, which starts a second workflow."""
    renamed = (
        "CREATE FUNCTION sortyard.test_renamed() RETURNS trigger LANGUAGE plpgsql AS"
        " $$ BEGIN NEW.title := 'Renamed since'; RETURN NEW; END $$;"
        " CREATE TRIGGER test_renamed BEFORE INSERT ON sortyard.item"
        " FOR EACH ROW EXECUTE FUNCTION sortyard.test_renamed()"
    )
    starts = Starts()
    for api, job in on(starts):
        for since in ("down", "lost", "renamed"):
            starts.next = ["lost"]
            lost = api.ws("POST", "/adhoc-jobs", "operator", job)
            assert lost.status == 503, lost.body
            item = lost.body["item_id"]
            sent = list(starts.sent)
            if since == "renamed":  # as if a person had, right after the first retry's commit
                with api.db() as conn:
                    conn.execute(renamed)
            else:  # the first retry reads its start back and sends none: only a second would
                starts.next = [since]
            one, two = two_at_once(api, starts, job)
            assert (one.status, one.body["id"]) == (201, item), one.body
            assert (two.status, two.body) == (201, one.body), two.body
            assert starts.sent == sent


def two_at_once(api: Api, starts: Starts, job: dict[str, str]) -> tuple[Any, Any]:
    """The answers to `job` posted twice, the second while the first holds its admission."""
    reached, go = threading.Event(), threading.Event()
    starts.held = (reached, go)
    with ThreadPoolExecutor(2) as pool:
        try:
            first = pool.submit(api.ws, "POST", "/adhoc-jobs", "operator", job)
            assert reached.wait(10)
            second = pool.submit(api.ws, "POST", "/adhoc-jobs", "operator", job)
            waits(api, second)
        finally:
            go.set()
        return first.result(), second.result()


def waits(api: Api, posted: Future[Any]) -> None:
    """Return once a request waits for an advisory lock, or `posted` was answered without."""
    deadline = time.monotonic() + 8
    with api.db() as conn:
        while not posted.done():
            waiting = conn.execute(
                "SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND NOT granted AND database"
                " = (SELECT oid FROM pg_database WHERE datname = current_database())"
            ).fetchone()
            if waiting is not None:
                return
            assert time.monotonic() < deadline, "the second request neither waited nor answered"
            time.sleep(0.02)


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
