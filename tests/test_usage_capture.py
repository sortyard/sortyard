"""Acceptance (SY-DEC-029, build entry 1, `sy-usage-capture`): the usage record of a stay.

A reported cost is kept as given; a computed cost names its `price_version`; a model with no
price gives basis `unknown` and a null amount; a subscription stay's cost is its
`list_equivalent`; a stay that gives no usage records none, not zeros; output a parser cannot
read does not fail the stay. And (the build entry's acceptance additions) a reported cost with
unknown billing is in no billed-basis total, and a reported API cost that differs from list
price leaves `list_equivalent` unchanged. The parsers read recorded fixtures
(`tests/fixtures/usage/`), never a live call; core is driven with the strict fake.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from decimal import Decimal
from typing import Any

import pytest

from sortyard.lane.worker import outcome_of
from sortyard.services import worker
from sortyard.usage import discovery, prices
from sortyard.usage.capture import capture
from sortyard.usage.parsers.claude_code import ClaudeCodeParser
from sortyard.usage.parsers.codex import CodexParser
from sortyard.usage.ports import Money, ParsedUsage, UsageUnreadable
from sortyard.usage.prices import PriceTable, PriceTableError, load, parse_table
from sortyard.usage.record import record, totals
from tests.test_item_workflow import Fakes, kernel
from tests.usage_parser_fake import StrictUsageParser

FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "usage"
HEAD = "a" * 40
TABLE = parse_table(
    """
version = "test-1"

[[price]]
provider = "anthropic"
model = "claude-sonnet-4-5"
input = "3"
output = "15"
cache_read = "0.30"
cache_write = "3.75"
currency = "USD"
as_of = "2026-12-01"
source = "https://example.test/prices"
"""
)
# 1M input, 100k output, 2M cache read, 0 written: 3 + 1.5 + 0.6 = 5.1 at list price.
LIST = 5.1


def fixture(path: str) -> str:
    return (FIXTURES / path).read_text()


def parsed(**changes: Any) -> ParsedUsage:
    given: dict[str, Any] = {
        "provider": "anthropic",
        "model": "claude-sonnet-4-5-20250929",
        "input_tokens": 1_000_000,
        "output_tokens": 100_000,
        "cache_read_tokens": 2_000_000,
        "cache_write_tokens": 0,
        "wall_seconds": 61.5,
        "reported_cost": None,
        "billing": "api",
    }
    return ParsedUsage(**{**given, **changes})


def captured(fake: StrictUsageParser, output: str, table: PriceTable = TABLE) -> Any:
    return capture(fake.agent, output, 0, find=lambda name: fake, table=lambda: table)


def test_a_reported_cost_is_kept_as_given_and_list_equivalent_is_list_price() -> None:
    usage = record(parsed(reported_cost=Money(Decimal("2.75"), "USD")), TABLE)
    assert usage["cost"] == {"amount": 2.75, "currency": "USD", "basis": "reported"}
    assert usage["source"] == "reported"
    # It differs from list price, which is what a budget is charged: unchanged by it.
    assert usage["list_equivalent"] == {"amount": LIST, "currency": "USD"}
    assert usage["list_equivalent"] == record(parsed(), TABLE)["list_equivalent"]
    assert totals([usage])["billed"] == {"USD": Decimal("2.75")}
    assert totals([usage])["list_equivalent"] == {"USD": Decimal("5.1")}


def test_a_computed_cost_names_its_price_version_and_the_entrys_date() -> None:
    usage = record(parsed(), TABLE)
    assert usage["cost"] == {"amount": LIST, "currency": "USD", "basis": "computed"}
    assert usage["source"] == "computed"
    assert (usage["price_version"], usage["price_as_of"]) == ("test-1", "2026-12-01")
    # Written once with the stay: a later price file does not move what was recorded.
    later = parse_table(prices.PRICES.read_text().replace('"3"', '"30"'))
    stored = json.loads(json.dumps(usage))
    assert totals([stored]) == totals([usage]) and later.version != "test-1"


def test_a_model_with_no_price_is_unknown_with_null_amounts_and_its_tokens_kept() -> None:
    usage = record(parsed(model="a-model-not-in-the-table"), TABLE)
    assert usage["cost"] == {"amount": None, "currency": None, "basis": "unknown"}
    assert usage["list_equivalent"] is None
    assert "price_version" not in usage
    assert (usage["input_tokens"], usage["output_tokens"]) == (1_000_000, 100_000)
    assert totals([usage]) == {"billed": {}, "list_equivalent": {}, "unclassified": {}}


def test_a_subscription_stay_costs_its_list_equivalent_and_is_never_billed_money() -> None:
    usage = record(
        parsed(billing="subscription", reported_cost=Money(Decimal("0.40"), "USD")), TABLE
    )
    assert usage["cost"] == {"amount": LIST, "currency": "USD", "basis": "list_equivalent"}
    assert usage["list_equivalent"] == {"amount": LIST, "currency": "USD"}
    # A cost the agent reported on a subscription is kept as data, not as billed money.
    assert usage["reported_cost"] == {"amount": 0.4, "currency": "USD"}
    assert totals([usage])["billed"] == {}


def test_a_reported_cost_with_unknown_billing_is_unclassified_and_in_no_billed_total() -> None:
    usage = record(parsed(billing="unknown", reported_cost=Money(Decimal("1.25"), "USD")), TABLE)
    assert usage["cost"] == {"amount": 1.25, "currency": "USD", "basis": "unclassified"}
    api = record(parsed(reported_cost=Money(Decimal("2"), "USD")), TABLE)
    lines = totals([usage, api, None])
    assert lines["billed"] == {"USD": Decimal("2")}
    assert lines["unclassified"] == {"USD": Decimal("1.25")}
    assert lines["list_equivalent"] == {"USD": Decimal("10.2")}  # both stays are charged
    # A computed cost with billing not established is not billed money either.
    unknown = record(parsed(billing="unknown"), TABLE)
    assert unknown["cost"]["basis"] == "computed" and totals([unknown])["billed"] == {}


def test_a_run_binding_wins_over_the_parsers_billing_which_is_kept() -> None:
    usage = record(
        parsed(billing="unknown", reported_cost=Money(Decimal("1"), "USD")), TABLE, bound="api"
    )
    assert (usage["billing"], usage["parser_billing"]) == ("api", "unknown")
    assert usage["cost"]["basis"] == "reported"


def test_absent_usage_records_none_not_zeros() -> None:
    output = fixture("claude/killed-2.1.331.jsonl")
    fake = StrictUsageParser("claude", output.encode(), None)
    assert captured(fake, output) is None
    assert fake.calls == [("claude", output, 0)]
    assert ClaudeCodeParser().parse("claude", output, 137) is None
    assert CodexParser().parse("codex", fixture("codex/killed-0.172.0.jsonl"), 137) is None
    # No parser for the agent, or no agent named: none.
    assert capture("no-such-agent", output, 0) is None
    assert capture("", output, 0) is None
    # The worker's result then carries no `usage` at all.
    result = {"outcome": "built", "head": HEAD}
    brief = {"provider": "claude"}
    assert worker._with_usage(dict(result), brief, "0", output) == result
    assert "usage" not in (outcome_of("building", json.dumps(result), 0.0) or {})["detail"]


def test_unreadable_output_does_not_fail_the_stay() -> None:
    output = fixture("claude/unreadable-2.1.331.json")
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", output, 0)
    fake = StrictUsageParser("claude", output.encode(), "the counts are not counts")
    assert captured(fake, output) is None and fake.calls

    class Broken:
        def parse(self, agent: str, stdout: str, exit_code: int) -> ParsedUsage | None:
            raise RuntimeError("a parser bug")

    assert capture("claude", output, 0, find=lambda name: Broken()) is None
    result = {"outcome": "approved", "head": HEAD}
    assert worker._with_usage(dict(result), {"provider": "claude"}, "0", output) == result


def test_the_strict_fake_fails_on_output_it_was_not_built_with() -> None:
    fake = StrictUsageParser("claude", b"recorded", None)
    with pytest.raises(pytest.fail.Exception):
        captured(fake, "other output")
    with pytest.raises(pytest.fail.Exception):
        fake.parse("claude", "recorded", "0")
    with pytest.raises(UsageUnreadable):  # a negative count is no usage at all
        parsed(output_tokens=-1)


def test_claude_code_output_is_read_from_its_result_object() -> None:
    output = fixture("claude/api-key-2.1.331.jsonl")
    found = ClaudeCodeParser().parse("claude", output, 0)
    assert found == ParsedUsage(
        provider="anthropic",
        model="claude-sonnet-4-5-20250929",
        input_tokens=1874,
        output_tokens=28734,
        cache_read_tokens=2311459,
        cache_write_tokens=96120,
        wall_seconds=412.337,
        reported_cost=Money(Decimal("1.284511"), "USD"),
        billing="unknown",
    )
    usage = capture("claude", output, 0)  # through the entry point and the shipped table
    assert usage is not None and usage["cost"]["basis"] == "unclassified"
    assert usage["cost"]["amount"] == 1.284511  # kept, not recomputed
    assert usage["price_version"] == load().version and usage["list_equivalent"]["amount"] > 0
    one = ClaudeCodeParser().parse("claude", fixture("claude/subscription-2.1.331.json"), 0)
    assert one is not None and one.model == "claude-opus-4-5-20251101"


def test_codex_output_is_read_in_both_shapes() -> None:
    now = CodexParser().parse("codex", fixture("codex/exec-0.172.0.jsonl"), 0)
    assert now is not None and now.model is None and now.reported_cost is None
    assert (now.input_tokens, now.cache_read_tokens, now.output_tokens) == (
        184220 + 20110 - 150016 - 19840,
        150016 + 19840,
        7311 + 212,
    )
    earlier = CodexParser().parse("codex", fixture("codex/token-count-earlier.jsonl"), 0)
    assert earlier is not None
    assert (earlier.input_tokens, earlier.cache_read_tokens, earlier.output_tokens) == (
        9200,
        21000,
        1900,
    )
    # The model the launcher chose names the stay when the output does not.
    usage = capture("codex", fixture("codex/exec-0.172.0.jsonl"), 0, model="gpt-5-codex")
    assert usage is not None and usage["model"] == "gpt-5-codex"
    assert usage["cost"]["basis"] == "computed" and usage["price_version"]


def test_parsers_are_found_by_entry_point() -> None:
    assert isinstance(discovery.parser_for("claude"), ClaudeCodeParser)
    assert isinstance(discovery.parser_for("codex"), CodexParser)
    assert discovery.parser_for("fake") is None  # the fake is not an entry point


def test_the_price_table_is_a_versioned_data_file_with_a_date_per_entry() -> None:
    table = load()
    assert table.version and table.prices
    assert all(price.as_of and price.source.startswith("https://") for price in table.prices)
    assert table.price("anthropic", "claude-sonnet-4-5-20250929") is not None
    for broken in ("", 'version = "1"\n[[price]]\nprovider = "x"\n'):
        with pytest.raises(PriceTableError):
            parse_table(broken)


def test_the_worker_adds_usage_to_its_answer_and_the_launcher_carries_it() -> None:
    output = fixture("claude/api-key-2.1.331.jsonl")
    result = worker._with_usage(
        {"outcome": "built", "head": HEAD}, {"provider": "claude"}, "0", output
    )
    assert result["usage"]["input_tokens"] == 1874
    reply = outcome_of("building", json.dumps(result), 0.0)
    assert reply is not None and reply["detail"]["usage"] == result["usage"]
    # A result that would outgrow the termination message goes without usage.
    big = {"outcome": "findings", "head": HEAD, "findings": [{"key": "k", "text": "x" * 3600}]}
    assert "usage" not in worker._with_usage(big, {"provider": "claude"}, "0", output)


def test_the_workflow_writes_usage_into_the_stays_own_run_detail() -> None:
    usage = record(parsed(), TABLE)
    fakes = Fakes(
        script={"building": [{"outcome": "built", "detail": {"head": HEAD, "usage": usage}}]}
    )

    async def scenario() -> Any:
        async with kernel(fakes) as k:
            return await k.result(await k.start())

    assert asyncio.run(scenario())["state"] == "merged"
    left = [event for event in fakes.events if event.get("from_state") == "building"]
    assert left[0]["left_detail"] == {"usage": usage}  # on the building run as it closes
    # Not carried on to the next stay, and no other stay has usage it did not give.
    assert all("usage" not in call.get("detail", {}) for call in fakes.calls)
    others = [event for event in fakes.events if event.get("from_state") != "building"]
    assert all("usage" not in (event.get("left_detail") or {}) for event in others)
