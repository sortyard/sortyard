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

from tests.pg import requires_postgres
from tests.runtime_harness import REPO, Service, World, drive, world

PROMPT = "How many widgets fit in the box?\nSay how you counted."
REPORT = {"artifact": "report", "text": "Ten widgets fit: two layers of five."}
JOB = {"project_id": "proj-a", "lane": "walwarden", "prompt": PROMPT}
REF_WRITES = ("git/create-ref", "git/delete-ref", "git/update-ref", "pulls/create", "pulls/merge")


def said(answer: dict[str, Any]) -> str:
    return "say:" + json.dumps(answer)


def follow_noncode(w: World) -> None:
    body = {"follow": "noncode-stage", "project_id": "proj-a", "reason": "prompts are answered"}
    made = w.api.ws("POST", "/definitions/state-table/versions", "operator", body)
    assert made.status == 201, made.body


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
            # A title given is the item's.
            titled = w.api.ws("POST", "/adhoc-jobs", "admin", {**JOB, "title": "Box size"})
            assert titled.status == 201 and titled.body["id"] != item
            named = w.api.ws("GET", f"/items/{titled.body['id']}", "viewer").body
            assert named["title"] == "Box size"

    asyncio.run(scenario())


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
                {"prompt": "ten\x00"},
                {"title": "ten\x00"},
                {"lane": "nowhere"},
                {"spec": {}},
            ]
            for change in changes:
                refused = w.api.ws("POST", "/adhoc-jobs", "operator", {**JOB, **change})
                assert refused.status == 422, (change, refused.body)
                if "lane" in change:
                    assert [r.split(":")[0] for r in refused.body["reasons"]] == ["unknown-lane"]
            assert w.api.ws("POST", "/adhoc-jobs", "operator").status == 422  # no body at all
            assert w.api.ws("POST", "/adhoc-jobs", "viewer", JOB).status == 403
            assert stored(w) == before

    asyncio.run(scenario())
