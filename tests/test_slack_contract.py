"""Acceptance (CASE 9 of sy-notify-slack-v2): the fake Slack and the Slack adapter are held to
the vendored description (tests/contracts/slack/).

Every call the adapter made through the fake, across CASE 1-8's flows, names an operation of the
fragment, sends only its documented form parameters (with every required one), and got a
response that validates against the fragment's schema for it. The fake's presses validate
against the block_actions schema, and the fake refuses what the fragment does not document.
"""

from __future__ import annotations

import json
import urllib.parse

import jsonschema  # type: ignore[import-untyped]
import pytest

from sortyard.notify.ports import Address, DeliveryFailed, NotificationUpdate, NotifyChannel
from tests import test_notify_slack as flows
from tests.fake_slack import BLOCK_ACTIONS, FRAGMENT, TEAM_ID, FakeSlack, response_schema

slack = flows.slack
adapter = flows.adapter


def _run_flows(slack: FakeSlack, adapter: NotifyChannel) -> list[dict[str, object]]:
    ref = adapter.send(flows.ADDRESS, flows.SENT)
    adapter.edit(ref, flows.FILLED)
    channel, ts = flows.where(ref)
    request = slack.press(channel, ts, "sortyard_answer_0", flows.USER)
    adapter.receive(request)
    adapter.edit(ref, NotificationUpdate("n-42", flows.LINK))
    slack.fail_next("chat.update", error="message_not_found")
    with pytest.raises(DeliveryFailed):
        adapter.edit(ref, flows.FILLED)
    with pytest.raises(DeliveryFailed):
        adapter.send(Address("slack", f"{TEAM_ID}/U0NOBODY01"), flows.SENT)
    return [json.loads(urllib.parse.parse_qs(request.body.decode())["payload"][0])]


def test_case9_every_call_matches_the_description(slack: FakeSlack, adapter: NotifyChannel) -> None:
    payloads = _run_flows(slack, adapter)
    assert {c.method for c in slack.calls} == {
        "conversations.open",
        "chat.postMessage",
        "chat.update",
    }
    for call in slack.calls:
        operation = FRAGMENT["operations"].get(f"/{call.method}")
        assert operation is not None, call.method
        assert operation["method"] == "post"
        assert "application/x-www-form-urlencoded" in operation["consumes"]
        documented = {p["name"]: p for p in operation["parameters"] if p["in"] == "formData"}
        assert set(call.params) <= set(documented), call
        required = {n for n, p in documented.items() if p.get("required")}
        assert required <= set(call.params), call
        # The token goes in the header the description names, never as a form parameter.
        assert "token" not in call.params
        assert call.authorization.startswith("Bearer ")
        if "blocks" in call.params:
            assert isinstance(json.loads(call.params["blocks"]), list)
        assert call.status == 200
        code = "200" if call.response.get("ok") is True else "default"
        jsonschema.Draft4Validator(response_schema(call.method, code)).validate(call.response)
    for payload in payloads:
        jsonschema.Draft7Validator(BLOCK_ACTIONS).validate(payload)


def test_the_fake_refuses_undocumented_calls(slack: FakeSlack) -> None:
    status, _ = slack.handle(
        "/api/chat.update",
        {"Content-Type": "application/x-www-form-urlencoded"},
        b"channel=D1&text=x",
    )
    assert status == 400  # ts is required
    status, _ = slack.handle(
        "/api/chat.postMessage",
        {"Content-Type": "application/x-www-form-urlencoded"},
        b"channel=D1&text=x&not_a_param=1",
    )
    assert status == 400
    status, _ = slack.handle(
        "/api/chat.delete", {"Content-Type": "application/x-www-form-urlencoded"}, b"channel=D1"
    )
    assert status == 400
