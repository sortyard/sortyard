"""The fake API the console's item view test answers with (console/src/views/runtime.test.tsx,
sy-console-view-chain-v2) is held to the served contract: each answer is a valid 200 of its read
in spec/openapi.json, so the view is tested against what the API can serve, not a looser shape."""

from __future__ import annotations

import json
import pathlib

import pytest

from tests.fake_kernel_api import Contract

FIXTURE = (
    pathlib.Path(__file__).resolve().parent.parent / "console/src/views/item-view.fixture.json"
)
ANSWERS = json.loads(FIXTURE.read_text())


@pytest.mark.parametrize("operation", sorted(ANSWERS))
def test_each_answer_of_the_item_views_fake_api_is_a_valid_served_reply(operation: str) -> None:
    contract = Contract()
    errors = contract.response_errors(
        contract.operation(operation), 200, "application/json", ANSWERS[operation]
    )
    assert errors == [], errors


def test_the_fake_api_answers_every_read_the_item_view_binds() -> None:
    from sortyard.console import views

    bound = {b["operation"] for b in views.builtin_views()["item"]["spec"]["bindings"]}
    assert bound == set(ANSWERS)
