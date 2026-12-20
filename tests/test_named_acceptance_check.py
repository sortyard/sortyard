"""A spec may name its own acceptance check as the item's user-flow acceptance test (lead decision
2026-12-08 under I42): an acceptance entry with "user-flow": true.

Seen on the canary 12-08: its spec adds one note file and nothing else, and names check.sh as
its acceptance test. The I123 review rule asked every canary for a new user-flow test the spec
forbids, so every canary's first review raised `acceptance-not-user-flow`, and canary.sh (which
needs the first review to approve) failed. Now the review takes a check the spec names this way
as the acceptance test and asks only that CI runs it; the build and the fix are told to run it
and add no other test. A spec without the mark is reviewed as before (I123 is not waived).
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from typing import Any

from sortyard.kernel import admission
from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, world

CHECK: dict[str, Any] = {"test": "check.sh", "name": "the note is one line", "user-flow": True}
NAMED: dict[str, Any] = {
    "runner": "local-agent",
    "outcome": "notes/n1.txt holds one line. No other file is added or changed. ./check.sh passes.",
    "acceptance": [CHECK],
}


def _briefs(w: World, item: str) -> dict[str, dict[str, Any]]:
    """The brief of each of the item's Jobs run so far (the last of each mode), by mode."""
    return {str(b["mode"]): b for b in w.ran if b["item"] == item}


@requires_postgres
def test_a_review_takes_the_check_the_spec_names_as_its_user_flow_acceptance_test(
    tmp_path: pathlib.Path,
) -> None:
    async def scenario() -> None:
        # The first review finds fix.txt missing, so each item gets its build and one fix.
        actions = {"build": "commit:feature.txt", "fix": "commit:fix.txt"}
        async with world(tmp_path, adopted=None, actions=actions) as w:  # the shipped table
            named = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], spec=NAMED)
            assert named.status == 201, named.body
            plain = w.admit("ITEM-2", needs=["secret:MODEL_API_KEY"])
            assert plain.status == 201, plain.body
            service = Service(w)
            try:
                await drive(
                    w,
                    service,
                    lambda: all("fix" in _briefs(w, i) for i in ("ITEM-1", "ITEM-2")),
                    "both items' fixes",
                )
            finally:
                await service.kill()
            mine, other = _briefs(w, "ITEM-1"), _briefs(w, "ITEM-2")
            review = mine["review"]["text"]
            assert "The spec names its user-flow acceptance test: check.sh." in review, review
            assert "do not ask for another test" in review, review
            assert "CI step that runs it" in review, review
            assert "Confirm that the change's acceptance test exercises" not in review, review
            for mode in ("build", "fix"):  # run the named check; write no acceptance test
                text = mine[mode]["text"]
                assert "3. Run the item's acceptance test: the spec names it" in text, text
                assert "check.sh" in text and "add no other test" in text, text
                assert "Write the item's acceptance test" not in text, text
                assert "Make sure the item has its acceptance test" not in text, text
            # A spec without the mark is reviewed under I123 as before.
            assert "Confirm that the change's acceptance test exercises" in other["review"]["text"]
            assert "The spec names its user-flow" not in other["review"]["text"]
            assert "Write the item's acceptance test" in other["build"]["text"]
            assert "Make sure the item has its acceptance test" in other["fix"]["text"]
            for mode in ("build", "fix"):
                assert "add no other test" not in other[mode]["text"]

    asyncio.run(scenario())


@requires_postgres
def test_an_acceptance_test_whose_user_flow_is_not_true_is_admitted_with_a_warning(
    tmp_path: pathlib.Path,
) -> None:
    """A user-flow that is not `true` is a format warning, never a refusal
    (sy-admission-checks-warn); an acceptance entry naming no test is still refused (I123)."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None) as w:
            spec = {**NAMED, "acceptance": [{**CHECK, "user-flow": "yes"}]}
            admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], spec=spec)
            assert admitted.status == 201, admitted.body
            assert any(r.startswith("malformed-acceptance") for r in admission.warnings(spec))
            # An acceptance naming no test file is refused, the format only warned of.
            both = {**NAMED, "acceptance": [{"name": "the note", "user-flow": False}]}
            refused = w.admit("ITEM-2", needs=["secret:MODEL_API_KEY"], spec=both)
            assert refused.status == 422, refused.body
            said = json.dumps(refused.body)
            assert "malformed-acceptance" not in said and "no-acceptance-test" in said, said

    asyncio.run(scenario())
