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
import ctypes
import dataclasses
import hashlib
import json
import os
import pathlib
import time
from decimal import Decimal, localcontext
from typing import Any

import pytest

from sortyard.lane.worker import failed_usage, outcome_of
from sortyard.services import worker
from sortyard.usage import discovery, prices
from sortyard.usage.capture import capture
from sortyard.usage.parsers import codex
from sortyard.usage.parsers._json import money
from sortyard.usage.parsers.claude_code import ClaudeCodeParser
from sortyard.usage.parsers.codex import CodexParser
from sortyard.usage.ports import ModelTokens, Money, ParsedUsage, UsageUnreadable
from sortyard.usage.prices import PriceTable, PriceTableError, load, parse_table
from sortyard.usage.record import record, totals, writable
from tests.test_item_workflow import Fakes, kernel
from tests.usage_parser_fake import StrictUsageParser

FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "usage"
HEAD = "a" * 40
TABLE_TEXT = """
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
TABLE = parse_table(TABLE_TEXT)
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
    sonnet = ModelTokens("claude-sonnet-4-5-20250929", 1874, 28734, 2311459, 96120)
    haiku = ModelTokens("claude-haiku-4-5-20251001", 3120, 402, 0, 0)
    assert found == ParsedUsage(  # the second model's tokens are the stay's too
        provider="anthropic",
        model="claude-sonnet-4-5-20250929",
        input_tokens=1874 + 3120,
        output_tokens=28734 + 402,
        cache_read_tokens=2311459,
        cache_write_tokens=96120,
        wall_seconds=412.337,
        reported_cost=Money(Decimal("1.284511"), "USD"),
        billing="unknown",
        by_model=(sonnet, haiku),
    )
    usage = capture("claude", output, 0)  # through the entry point and the shipped table
    assert usage is not None and usage["cost"]["basis"] == "unclassified"
    assert usage["cost"]["amount"] == 1.284511  # kept, not recomputed
    assert usage["price_version"] == load().version and usage["list_equivalent"]["amount"] > 0
    # Each model at its own price: the list equivalent is the sum of the two.
    table = load()
    each = [table.price("anthropic", m.model) for m in (sonnet, haiku)]
    assert all(each)
    expected = Decimal(0) + sum(
        price.cost(m.input_tokens, m.output_tokens, m.cache_read_tokens, m.cache_write_tokens)
        for price, m in zip(each, (sonnet, haiku), strict=True)
        if price
    )
    assert usage["list_equivalent"]["amount"] == float(expected)  # not rounded
    one = ClaudeCodeParser().parse("claude", fixture("claude/subscription-2.1.331.json"), 0)
    assert one is not None and one.model == "claude-opus-4-5-20251101"


def test_codex_output_is_read_in_the_earlier_shape_and_exec_json_usage_is_unreadable() -> None:
    # Codex can drop a usage update from its exec --json stream without a warning: the last
    # usage seen may be short of the stay's, so it is never recorded as the stay's.
    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", fixture("codex/exec-0.172.0.jsonl"), 0)
    assert capture("codex", fixture("codex/exec-0.172.0.jsonl"), 0) is None
    earlier = CodexParser().parse("codex", fixture("codex/token-count-earlier.jsonl"), 0)
    assert earlier is not None and earlier.model is None and earlier.reported_cost is None
    assert (earlier.input_tokens, earlier.cache_read_tokens, earlier.output_tokens) == (
        9200,
        21000,
        1900,
    )
    # The model the launcher chose names the stay when the output does not.
    usage = capture("codex", fixture("codex/token-count-earlier.jsonl"), 0, model="gpt-5-codex")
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
    assert result["usage"]["input_tokens"] == 1874 + 3120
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


def test_a_reported_cost_below_the_millionth_is_kept_as_given() -> None:
    usage = record(parsed(reported_cost=Money(Decimal("0.0000004"), "USD")), TABLE)
    assert usage["cost"] == {"amount": 0.0000004, "currency": "USD", "basis": "reported"}


def test_a_duration_that_is_not_finite_gives_no_wall_time_and_usage_is_plain_json() -> None:
    for duration in ("1e400", "9" * 400):
        usage_line = '"usage":{"input_tokens":1,"output_tokens":2}'
        output = '{"type":"result","duration_ms":' + duration + "," + usage_line + "}"
        found = ClaudeCodeParser().parse("claude", output, 0)
        assert found is not None and found.wall_seconds is None
        usage = capture("claude", output, 0, wall_seconds=float("inf"))
        assert usage is not None and usage["wall_seconds"] is None
        json.dumps(usage, allow_nan=False)
    with pytest.raises(UsageUnreadable):
        parsed(wall_seconds=float("inf"))
    # A record carrying a number JSON cannot hold is left out of the detail, not written.
    result = {"outcome": "built", "head": HEAD, "usage": {"wall_seconds": float("inf")}}
    reply = outcome_of("building", json.dumps(result), 0.0)
    assert reply is not None and "usage" not in reply["detail"]


def test_codex_cache_writes_are_kept_and_its_default_zero_usage_is_none() -> None:
    turn = (
        '{"type":"thread.started","thread_id":"t"}\n'
        '{"type":"turn.completed","usage":{"input_tokens":1000,"cached_input_tokens":600,'
        '"cache_write_input_tokens":300,"output_tokens":50}}'
    )
    with pytest.raises(UsageUnreadable):  # measured exec --json usage: a drop is unseen
        CodexParser().parse("codex", turn, 0)
    zero = (
        '{"type":"thread.started","thread_id":"t"}\n'
        '{"type":"turn.completed","usage":{"input_tokens":0,"cached_input_tokens":0,'
        '"cache_write_input_tokens":0,"output_tokens":0}}'
    )
    assert CodexParser().parse("codex", zero, 0) is None
    assert capture("codex", zero, 0) is None


# Claude Code's result object says its subtype and whether it is an error (`_claude_result`).
RESULT = {"type": "result", "subtype": "success", "is_error": False}
CLAUDE_REVIEW = (
    '{"type":"result","subtype":"success","is_error":false,"duration_ms":1000,"result":'
    + json.dumps('Checked.\n{"verdict":"approve","checked":["x"],"evidence":["pytest: ok"]}')
    + ',"total_cost_usd":0.5,"usage":{"input_tokens":10,"output_tokens":20}}'
)
CODEX_REVIEW = (
    '{"type":"item.completed","item":{"id":"item_0","type":"agent_message","text":'
    + json.dumps('{"verdict":"approve","checked":["x"],"evidence":["pytest: ok"]}')
    + "}}\n"
    + '{"type":"turn.completed","usage":{"input_tokens":10,"cached_input_tokens":0,'
    '"output_tokens":20}}'
)


def test_the_verdict_is_read_from_the_clis_final_message_and_usage_from_the_output() -> None:
    verdict = worker._verdict(worker._answered(CLAUDE_REVIEW), HEAD)
    assert verdict == {"outcome": "approved", "head": HEAD}
    # Codex's exec --json stream may drop the final agent message unannounced: no verdict.
    assert worker._answered(CODEX_REVIEW) == ""
    with pytest.raises(worker.WorkerError):
        worker._verdict(worker._answered(CODEX_REVIEW), HEAD)
    said = worker._answered(CODEX_REVIEW, verdict=False)  # a fix's answer: its last message
    assert worker._verdict(said, HEAD) == {"outcome": "approved", "head": HEAD}
    assert worker._answered('plain text\n{"a": 1}') == 'plain text\n{"a": 1}'
    stuck = json.dumps({**RESULT, "result": '{"outcome":"stuck","reason":"why"}'})
    assert worker._stuck(worker._answered(stuck)) == "why"


def _sealed_stay(
    tmp_path: pathlib.Path, status: str, answer: str, seconds: str = "1.5"
) -> tuple[Any, Any]:
    work, state = tmp_path / "work", tmp_path / "state"
    work.mkdir()
    state.mkdir()
    key = "k" * 64
    (state / worker.RECORD).write_text(json.dumps({"before": HEAD, "seen": HEAD, "key": key}))
    digest = worker._digest(key, status, answer, seconds)
    sealed = {"status": status, "answer": answer, "seconds": seconds, "digest": digest}
    (work / worker.SENTINEL).write_text(json.dumps(sealed))
    return work, state


def test_a_failed_command_keeps_its_usage_and_the_worker_measures_wall_time(
    tmp_path: pathlib.Path,
) -> None:
    output = fixture("codex/token-count-earlier.jsonl")
    work, state = _sealed_stay(tmp_path, "1", output)
    brief = {"mode": "build", "branch": "b", "clone_url": "file:///x", "provider": "codex"}
    result = worker.push(brief, work, state)
    assert result["outcome"] == worker.FAILED
    assert result["reason"] == "WorkerError: the agent command exited 1"
    assert result["usage"]["output_tokens"] == 1900
    # Codex gives no duration: the worker's own measure is the stay's wall time.
    seconds = result["usage"]["wall_seconds"]
    assert isinstance(seconds, float) and 0 <= seconds < 60


def test_the_wall_time_is_the_commands_run_sealed_with_its_answer(
    tmp_path: pathlib.Path,
) -> None:
    """The command ran 30 seconds, its answer read an hour later, the containers started long
    before it: the stay's wall time is the 30 seconds `agent` sealed, never the wait for the
    report nor the worker's own startup and cleanup; seconds changed afterwards are no seal."""
    output = fixture("codex/token-count-earlier.jsonl")
    work, state = _sealed_stay(tmp_path, "1", output, seconds="30.0")
    now = time.time()
    os.utime(state / worker.RECORD, (now - 7200, now - 7200))
    os.utime(work / worker.SENTINEL, (now - 3600, now - 3600))
    brief = {"mode": "build", "branch": "b", "clone_url": "file:///x", "provider": "codex"}
    result = worker.push(brief, work, state)
    assert result["usage"]["wall_seconds"] == pytest.approx(30.0, abs=0.01)
    sealed = json.loads((work / worker.SENTINEL).read_text())
    (work / worker.SENTINEL).write_text(json.dumps({**sealed, "seconds": "1.0"}))
    with pytest.raises(worker.WorkerError):
        worker._sealed(work, "k" * 64)


def test_the_agent_entry_point_seals_the_commands_own_run(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`agent` times the command from its start to its exit: the cleanup after is not in it."""
    work = tmp_path / "work"
    (work / worker.CLONE_DIR).mkdir(parents=True)
    (work / worker.KEY).write_text("k" * 64)
    monkeypatch.setattr(worker, "_privileged", lambda _status: "")
    libc = type("Libc", (), {"prctl": staticmethod(lambda *_args: 0)})()
    monkeypatch.setattr(ctypes, "CDLL", lambda *_args, **_kwargs: libc)

    def run(*_args: Any) -> tuple[str, str]:
        time.sleep(0.2)
        return "0", "done"

    def cleanup() -> bool:
        time.sleep(1.0)
        return True

    monkeypatch.setattr(worker, "_run", run)
    monkeypatch.setattr(worker, "_kill_descendants", cleanup)
    worker.agent({"agent": ["true"], "mode": "build"}, work)
    status, answer, seconds, clipped = worker._sealed(work, "k" * 64)
    assert (status, answer, clipped) == ("0", "done", False)
    assert 0.2 <= seconds < 0.9


def test_a_string_jsonb_refuses_gives_no_usage_and_the_launcher_leaves_it_out() -> None:
    """jsonb refuses NUL and a lone surrogate even escaped: such a record would block the
    transition its stay's detail is written with, so the stay has no usage instead."""
    for model in ("claude\\u0000x", "claude\\ud800x"):
        output = (
            '{"type":"result","modelUsage":{"' + model + '":{"inputTokens":1,'
            '"outputTokens":2}},"usage":{"input_tokens":1,"output_tokens":2}}'
        )
        assert ClaudeCodeParser().parse("claude", output, 0) is not None  # read, not written
        assert capture("claude", output, 0) is None
        usage = {**record(parsed(), TABLE), "model": json.loads('"' + model + '"')}
        assert not writable(usage)
        result = {"outcome": "built", "head": HEAD, "usage": usage}
        reply = outcome_of("building", json.dumps(result), 0.0)
        assert reply is not None and "usage" not in reply["detail"]
    assert writable(record(parsed(), TABLE))


def test_json_lines_end_at_a_newline_only_not_at_a_unicode_line_separator() -> None:
    said = "line\u2028sep\x85next\x0cfeed"  # literal separators, valid inside a JSON string
    result = {**RESULT, "result": f"done {said}", "usage": {"input_tokens": 3}}
    output = json.dumps({"type": "system"}) + "\n" + json.dumps(result, ensure_ascii=False)
    output = output.replace('"input_tokens": 3', '"input_tokens": 3, "output_tokens": 4')
    found = ClaudeCodeParser().parse("claude", output, 0)
    assert found is not None and (found.input_tokens, found.output_tokens) == (3, 4)
    assert worker._answered(output) == f"done {said}"


def test_a_failed_job_with_usage_ends_the_stay_as_an_owner_that_failed_keeping_it() -> None:
    usage = record(parsed(), TABLE)
    failed = {"outcome": "failed", "reason": "WorkerError: the agent command exited 1"}
    reply = failed_usage(json.dumps({**failed, "usage": usage}))
    assert reply == {"outcome": "failed", "detail": {"usage": usage}}
    assert failed_usage(json.dumps(failed)) is None  # no usage: the limit and default apply
    assert failed_usage("not json") is None
    assert failed_usage(json.dumps({"outcome": "built", "head": HEAD, "usage": usage})) is None

    fakes = Fakes(script={"building": [reply]})

    async def scenario() -> Any:
        async with kernel(fakes) as k:
            return await k.result(await k.start())

    asyncio.run(scenario())
    left = [event for event in fakes.events if event.get("from_state") == "building"]
    assert left[0]["cause"] == "owner-failed" and left[0]["outcome"] is None
    assert left[0]["left_detail"] == {"usage": usage}  # kept on the failed building run


def test_codex_turns_cut_from_the_start_of_the_output_are_no_usage_not_a_part_of_it() -> None:
    """The worker keeps only the end of a long output: turns with no `thread.started` before
    them are a part of the stay's usage, which is not recorded as the whole."""
    whole = fixture("codex/exec-0.172.0.jsonl")
    cut = whole[whole.index('{"type":"turn.started"}', whole.index("turn.completed")) :]
    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", cut, 0)
    assert capture("codex", cut, 0) is None


def test_a_line_nested_too_deep_neither_loses_usage_nor_fails_a_build(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deep = "[" * 100_000 + "]" * 100_000
    nested = '{"a":' + deep + "}"
    output = fixture("claude/api-key-2.1.331.jsonl").rstrip("\n") + "\n" + nested
    assert ClaudeCodeParser().parse("claude", output, 0) is not None
    assert worker._answered(nested) == nested
    # A build reads nothing from its answer: its commits are pushed whatever its last line is.
    work, state = _sealed_stay(tmp_path, "0", output)
    pushed = {"outcome": "built", "head": HEAD}
    monkeypatch.setattr(worker, "_report", lambda *args: dict(pushed, whole=args[-1] == output))
    monkeypatch.setattr(worker, "_answered", lambda answer: pytest.fail("read in a build"))
    brief = {"mode": "build", "branch": "b", "clone_url": "file:///x", "provider": "claude"}
    result = worker.push(brief, work, state)
    assert result["outcome"] == "built" and result["whole"]
    assert result["usage"]["output_tokens"]


def test_a_line_with_a_number_past_decimals_range_loses_no_later_usage() -> None:
    """A log line holding a number `Decimal` cannot hold (`InvalidOperation`) is skipped like
    any other line that is not JSON: the usage the lines after it give is still read."""
    huge = '{"log":"x","n":1e99999999999999999999}'
    output = huge + "\n" + fixture("claude/api-key-2.1.331.jsonl")
    assert ClaudeCodeParser().parse("claude", output, 0) is not None
    assert capture("claude", output, 0) is not None


def test_a_review_whose_verdict_cannot_be_read_fails_keeping_its_usage(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = CLAUDE_REVIEW.replace("approve", "maybe")
    work, state = _sealed_stay(tmp_path, "0", output)
    monkeypatch.setattr(worker, "_token", lambda: "")
    brief = {"mode": "review", "branch": "b", "clone_url": "file:///x", "provider": "claude"}
    result = worker.push(brief, work, state)
    assert result["outcome"] == worker.FAILED
    assert result["reason"].startswith("WorkerError: ")
    assert result["usage"]["output_tokens"] == 20


def test_a_codex_final_turn_with_no_agent_message_answers_nothing_not_an_earlier_turns() -> None:
    """The verdict is the final turn's: an earlier turn's approval is never read as it."""
    approve = '{"verdict":"approve","checked":["x"],"evidence":["pytest: ok"]}'
    message = {"type": "item.completed", "item": {"type": "agent_message", "text": approve}}
    done = {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}
    lines = [{"type": "turn.started"}, message, done, {"type": "turn.started"}, done]
    output = "\n".join(json.dumps(line) for line in lines)
    assert worker._answered(output, verdict=False) == ""
    with pytest.raises(worker.WorkerError):
        worker._verdict(worker._answered(output, verdict=False), HEAD)
    # With no turn.started between them, an earlier turn's end bounds the final turn too.
    output = "\n".join(json.dumps(line) for line in [message, done, done])
    assert worker._answered(output, verdict=False) == ""
    # The final turn's own message is the answer.
    output = "\n".join(json.dumps(line) for line in [{"type": "turn.started"}, message, done])
    assert worker._verdict(worker._answered(output, verdict=False), HEAD)["outcome"] == "approved"


def test_a_verdict_or_stuck_line_holding_a_unicode_line_separator_is_read_whole() -> None:
    verdict = {"verdict": "approve", "checked": ["a\u2028b"], "evidence": ["pytest:\u2029ok"]}
    said = "reviewed\n" + json.dumps(verdict, ensure_ascii=False)
    assert worker._verdict(said, HEAD) == {"outcome": "approved", "head": HEAD}
    stuck = json.dumps({"outcome": "stuck", "reason": "why\u2028not"}, ensure_ascii=False)
    assert worker._stuck("done\n" + stuck) == "why\u2028not"


def test_an_agents_command_running_a_cli_a_parser_reads_has_its_usage() -> None:
    """A lane's `agents` command carries no provider in its brief: the program it runs names
    the parser when one is named so, and its stay's usage is read."""
    output = fixture("claude/api-key-2.1.331.jsonl")
    built = {"outcome": "built", "head": HEAD}
    brief = {"agent": ["/usr/local/bin/claude", "-p", "--output-format", "stream-json"]}
    assert worker._with_usage(built, brief, "0", output)["usage"]["provider"] == "anthropic"
    codex = fixture("codex/token-count-earlier.jsonl")
    assert "usage" in worker._with_usage(built, {"agent": ["codex", "exec"]}, "0", codex)
    assert "usage" not in worker._with_usage(built, {"agent": ["agent", "--build"]}, "0", output)


def test_installed_parsers_that_cannot_be_read_lose_no_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Malformed entry-point metadata is no usage: the result stands, with a provider named or
    not (an `agents` command's brief, whose CLI names its parser)."""

    def broken(**_: Any) -> Any:
        raise ValueError("malformed entry point metadata")

    monkeypatch.setattr("importlib.metadata.entry_points", broken)
    built = {"outcome": "built", "head": HEAD}
    output = fixture("claude/api-key-2.1.331.jsonl")
    assert worker._with_usage(dict(built), {"provider": "claude"}, "0", output) == built
    assert worker._with_usage(dict(built), {"agent": ["claude", "-p"]}, "0", output) == built


def test_a_reported_cost_with_more_digits_than_a_float_holds_is_kept_exactly() -> None:
    line = '{"type":"result","total_cost_usd":0.123456789012345678,'
    line += '"usage":{"input_tokens":1,"output_tokens":2}}'
    got = ClaudeCodeParser().parse("claude", line, 0)
    assert got is not None and got.reported_cost == Money(Decimal("0.123456789012345678"), "USD")
    usage = record(got, TABLE)
    assert usage["cost"]["exact"] == "0.123456789012345678"
    assert usage["cost"]["amount"] == 0.123456789012345678
    sent = json.loads(json.dumps(usage))  # as the worker's result carries it
    assert totals([sent])["unclassified"] == {"USD": Decimal("0.123456789012345678")}
    assert "exact" not in record(parsed(reported_cost=Money(Decimal("2.75"), "USD")), TABLE)["cost"]


def test_a_capacity_exit_with_no_capacity_line_fails_keeping_its_usage(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A capacity wait records none; an exit of its status without the capacity line is a
    failed result, and the usage its answer gives is kept."""
    monkeypatch.setattr(worker, "_token", lambda: "")
    brief = {"mode": "build", "branch": "b", "clone_url": "file:///x", "provider": "claude"}
    output = fixture("claude/api-key-2.1.331.jsonl")
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    work, state = _sealed_stay(tmp_path / "a", worker.CAPACITY_STATUS, output)
    result = worker.push(brief, work, state)
    assert result["outcome"] == worker.FAILED and result["usage"]["output_tokens"]
    waited = output + '\n{"capacity":{"reset":null}}'
    work, state = _sealed_stay(tmp_path / "b", worker.CAPACITY_STATUS, waited)
    result = worker.push(brief, work, state)
    assert result == {"outcome": "capacity", "head": HEAD, "reset": None}


def test_a_fix_whose_answer_is_nested_too_deep_is_not_stuck_and_goes_on_to_git(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A line too deep to decode is no stuck line (nor a capacity line): the fix goes on to
    push its commits, not failing on the line before git runs."""
    deep = '{"a":' + "[" * 100_000 + "]" * 100_000 + "}"
    assert worker._stuck("done\n" + deep) == ""
    with pytest.raises(worker.WorkerError):
        worker._capacity(deep, HEAD)

    def git(*args: Any, **kwargs: Any) -> str:
        raise worker.WorkerError("git reached")

    monkeypatch.setattr(worker, "git", git)
    monkeypatch.setattr(worker, "_token", lambda: "")
    work, state = _sealed_stay(tmp_path, "0", "done\n" + deep)
    brief = {"mode": "fix", "branch": "b", "clone_url": "file:///x", "history": []}
    assert worker.push(brief, work, state)["reason"] == "WorkerError: git reached"


def test_claude_model_usage_without_token_counts_keeps_the_aggregate_counts() -> None:
    line = {
        "type": "result",
        "usage": {"input_tokens": 5, "output_tokens": 7, "cache_read_input_tokens": 11},
        "modelUsage": {"claude-sonnet-4-5": {"costUSD": 0.01}},
    }
    got = ClaudeCodeParser().parse("claude", json.dumps(line), 0)
    assert got is not None
    assert (got.input_tokens, got.output_tokens, got.cache_read_tokens) == (5, 7, 11)
    assert got.model == "claude-sonnet-4-5" and got.by_model == ()


def test_codex_completed_turns_some_without_usage_are_unreadable_not_a_subtotal() -> None:
    lines = [
        {"type": "thread.started"},
        {"type": "turn.completed", "usage": {"input_tokens": 3, "output_tokens": 4}},
        {"type": "turn.completed"},
    ]
    output = "\n".join(json.dumps(line) for line in lines)
    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", output, 0)
    assert capture("codex", output, 0) is None


def test_a_total_keeps_an_exact_amount_past_the_default_decimal_digits() -> None:
    exact = "1." + "2" * 28  # 29 significant digits
    usage = {
        "billing": "unknown",
        "cost": {
            "amount": float(exact),
            "currency": "USD",
            "basis": "unclassified",
            "exact": exact,
        },
    }
    assert totals([usage])["unclassified"] == {"USD": Decimal(exact)}
    assert totals([usage, usage])["unclassified"] == {"USD": Decimal("2." + "4" * 28)}


def test_codex_a_measured_turn_beside_a_default_zero_turn_is_unreadable() -> None:
    lines = [
        {"type": "thread.started"},
        {"type": "turn.completed", "usage": {"input_tokens": 30, "output_tokens": 4}},
        {"type": "turn.completed", "usage": {"input_tokens": 0, "output_tokens": 0}},
    ]
    output = "\n".join(json.dumps(line) for line in lines)
    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", output, 0)
    assert capture("codex", output, 0) is None


def test_codex_exec_json_usage_is_unreadable_since_its_last_update_may_be_dropped() -> None:
    """0.172.0 fills each `turn.completed` usage from the token usage updates it saw: two turns
    of 100 and then 1000 input tokens in all may be short of the stay's, when the update after
    1000 was dropped with no warning (nothing here differs from a stream that dropped none)."""
    lines = [
        {"type": "thread.started"},
        {
            "type": "turn.completed",
            "usage": {
                "input_tokens": 100,
                "cached_input_tokens": 90,
                "cache_write_input_tokens": 5,
                "output_tokens": 1,
            },
        },
        {
            "type": "turn.completed",
            "usage": {
                "input_tokens": 1000,
                "cached_input_tokens": 600,
                "cache_write_input_tokens": 50,
                "output_tokens": 7,
            },
        },
    ]
    with pytest.raises(UsageUnreadable, match="without a warning"):
        CodexParser().parse("codex", "\n".join(json.dumps(line) for line in lines), 0)
    assert capture("codex", "\n".join(json.dumps(line) for line in lines), 0) is None


def test_claude_one_cost_only_model_takes_the_usage_counts_and_siblings_keep_theirs() -> None:
    line = {
        "type": "result",
        "usage": {"input_tokens": 5, "output_tokens": 70, "cache_read_input_tokens": 11},
        "modelUsage": {
            "claude-sonnet-4-5": {"costUSD": 0.01},
            "claude-haiku-4-5": {"inputTokens": 2, "outputTokens": 3, "costUSD": 0.001},
        },
    }
    got = ClaudeCodeParser().parse("claude", json.dumps(line), 0)
    assert got is not None
    assert (got.input_tokens, got.output_tokens, got.cache_read_tokens) == (7, 73, 11)
    assert got.model == "claude-sonnet-4-5"
    assert {m.model: m.output_tokens for m in got.by_model} == {
        "claude-sonnet-4-5": 70,
        "claude-haiku-4-5": 3,
    }


def test_claude_model_counts_are_read_without_a_usage_object() -> None:
    line = {
        "type": "result",
        "total_cost_usd": 0.02,
        "modelUsage": {"claude-sonnet-4-5": {"inputTokens": 4, "outputTokens": 6}},
    }
    got = ClaudeCodeParser().parse("claude", json.dumps(line), 0)
    assert got is not None
    assert (got.input_tokens, got.output_tokens, got.model) == (4, 6, "claude-sonnet-4-5")


def test_a_list_equivalent_below_the_millionth_is_kept_not_zero() -> None:
    one = parsed(
        model="claude-haiku-4-5",
        input_tokens=0,
        output_tokens=0,
        cache_read_tokens=1,
        cache_write_tokens=0,
    )
    made = record(one, prices.load(), bound="subscription")
    assert made["list_equivalent"]["amount"] == pytest.approx(1e-7)
    assert made["cost"]["amount"] == pytest.approx(1e-7)
    assert totals([made])["list_equivalent"] == {"USD": Decimal("0.0000001")}


@pytest.mark.parametrize(
    "ending",
    [
        [{"type": "turn.started"}, {"type": "turn.failed", "error": {"message": "stream cut"}}],
        [{"type": "turn.started"}],
    ],
)
def test_codex_turns_before_one_that_failed_or_never_completed_are_no_subtotal(
    ending: list[dict[str, object]],
) -> None:
    lines = [
        {"type": "thread.started"},
        {"type": "turn.started"},
        {"type": "turn.completed", "usage": {"input_tokens": 30, "output_tokens": 4}},
        *ending,
    ]
    output = "\n".join(json.dumps(line) for line in lines)
    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", output, 1)
    assert capture("codex", output, 1) is None


def test_claude_a_cost_only_side_model_does_not_take_the_main_models_usage() -> None:
    """`usage` is the complete main model's own counts: the cost-only model is a side model
    whose tokens are not in the output, not a second copy of the main model's."""
    line = {
        "type": "result",
        "usage": {
            "input_tokens": 5,
            "output_tokens": 70,
            "cache_read_input_tokens": 11,
            "cache_creation_input_tokens": 0,
        },
        "modelUsage": {
            "claude-sonnet-4-5": {
                "inputTokens": 5,
                "outputTokens": 70,
                "cacheReadInputTokens": 11,
                "cacheCreationInputTokens": 0,
            },
            "claude-haiku-4-5": {"costUSD": 0.001},
        },
    }
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", json.dumps(line), 0)


def test_claude_more_than_one_cost_only_model_is_unreadable_not_the_usage_alone() -> None:
    line = {
        "type": "result",
        "usage": {"input_tokens": 5, "output_tokens": 70},
        "modelUsage": {
            "claude-sonnet-4-5": {"costUSD": 0.01},
            "claude-haiku-4-5": {"costUSD": 0.001},
            "claude-opus-4-5": {"inputTokens": 1, "outputTokens": 2},
        },
    }
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", json.dumps(line), 0)


def test_claude_the_only_model_omitting_its_cache_counts_takes_the_usage_ones() -> None:
    line = {
        "type": "result",
        "usage": {
            "input_tokens": 5,
            "output_tokens": 7,
            "cache_read_input_tokens": 11,
            "cache_creation_input_tokens": 13,
        },
        "modelUsage": {"claude-sonnet-4-5": {"inputTokens": 5, "outputTokens": 7}},
    }
    got = ClaudeCodeParser().parse("claude", json.dumps(line), 0)
    assert got is not None
    assert (got.cache_read_tokens, got.cache_write_tokens, got.model) == (
        11,
        13,
        "claude-sonnet-4-5",
    )


@pytest.mark.parametrize("cut", ["no-task-complete", "task-started-after"])
def test_codex_earlier_shape_killed_before_task_complete_is_no_total(cut: str) -> None:
    """The earlier shape's last token count is the stay's total only once its task completed:
    a command killed before `task_complete` used tokens that count does not hold."""
    lines = fixture("codex/token-count-earlier.jsonl").splitlines()
    if cut == "no-task-complete":
        lines = [line for line in lines if "task_complete" not in line]
    else:
        lines.append('{"id":"1","msg":{"type":"task_started"}}')
    output = "\n".join(lines)
    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", output, 0)
    assert capture("codex", output, 0) is None


def test_claude_two_models_matching_usage_do_not_both_take_its_cache_counts() -> None:
    """Two models whose input and output counts are both `usage`'s, omitting their cache
    counts: which one `usage`'s cache counts are is not there, so they are not given to both."""
    line = {
        "type": "result",
        "usage": {
            "input_tokens": 5,
            "output_tokens": 7,
            "cache_read_input_tokens": 11,
            "cache_creation_input_tokens": 13,
        },
        "modelUsage": {
            "claude-sonnet-4-5": {"inputTokens": 5, "outputTokens": 7},
            "claude-haiku-4-5": {"inputTokens": 5, "outputTokens": 7},
        },
    }
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", json.dumps(line), 0)
    assert capture("claude", json.dumps(line), 0) is None


def test_claude_two_models_matching_usage_whose_cache_counts_are_zero_keep_their_usage() -> None:
    """Two models match `usage`'s input and output counts and omit their cache counts, and
    `usage`'s are 0: either way each model's are 0, so nothing is ambiguous."""
    line = {
        "type": "result",
        "usage": {
            "input_tokens": 5,
            "output_tokens": 7,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        },
        "modelUsage": {
            "claude-sonnet-4-5": {"inputTokens": 5, "outputTokens": 7},
            "claude-haiku-4-5": {"inputTokens": 5, "outputTokens": 7},
        },
    }
    got = ClaudeCodeParser().parse("claude", json.dumps(line), 0)
    assert got is not None
    assert (got.input_tokens, got.output_tokens, got.cache_read_tokens) == (10, 14, 0)
    assert capture("claude", json.dumps(line), 0) is not None


@pytest.mark.parametrize("omitted", ["input_tokens", "output_tokens"])
def test_claude_a_usage_lacking_a_count_keeps_the_models_counts(omitted: str) -> None:
    usage = {"input_tokens": 5, "output_tokens": 7, "cache_read_input_tokens": 11}
    del usage[omitted]
    line = {
        "type": "result",
        "usage": usage,
        "modelUsage": {"claude-sonnet-4-5": {"inputTokens": 5, "outputTokens": 7}},
    }
    got = ClaudeCodeParser().parse("claude", json.dumps(line), 0)
    assert got is not None
    assert (got.input_tokens, got.output_tokens, got.cache_read_tokens) == (5, 7, 11)


def test_claude_a_usage_lacking_a_count_and_no_models_is_unreadable() -> None:
    line = {"type": "result", "usage": {"input_tokens": 5}}
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", json.dumps(line), 0)


def test_claude_the_only_model_whose_count_usage_contradicts_is_unreadable() -> None:
    """No init event names a model, and `modelUsage` lists one: `usage` is that model's, and
    an input or output count the two give differently leaves which is the stay's not there
    (as when init names it), never the model's kept and `usage`'s dropped."""
    for usage in (
        {"input_tokens": 4, "output_tokens": 7, "cache_read_input_tokens": 11},
        {"input_tokens": 5, "output_tokens": 9, "cache_read_input_tokens": 11},
        {"input_tokens": 4, "cache_read_input_tokens": 11},  # partial
    ):
        line = {
            "type": "result",
            "usage": usage,
            "modelUsage": {"claude-sonnet-4-5": {"inputTokens": 5, "outputTokens": 7}},
        }
        with pytest.raises(UsageUnreadable):
            ClaudeCodeParser().parse("claude", json.dumps(line), 0)
    line["usage"] = {"input_tokens": 5, "output_tokens": 7, "cache_read_input_tokens": 11}
    got = ClaudeCodeParser().parse("claude", json.dumps(line), 0)
    assert got is not None and (got.input_tokens, got.cache_read_tokens) == (5, 11)


def test_claude_an_undated_init_model_is_its_dated_model_usage_name() -> None:
    """The init event names `claude-sonnet-4-5` and `modelUsage` lists it dated: one model,
    `usage`'s, counted once, beside the side model; not an unlisted main model plus a side."""
    init = {"type": "system", "subtype": "init", "model": "claude-sonnet-4-5"}
    result = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "usage": {"input_tokens": 5, "output_tokens": 70, "cache_read_input_tokens": 11},
        "modelUsage": {
            "claude-sonnet-4-5-20250929": {"inputTokens": 5, "outputTokens": 70},
            "claude-haiku-4-5-20251001": {"inputTokens": 3, "outputTokens": 2},
        },
    }
    output = json.dumps(init) + "\n" + json.dumps(result)
    got = ClaudeCodeParser().parse("claude", output, 0)
    assert got is not None and got.model == "claude-sonnet-4-5-20250929"
    assert (got.input_tokens, got.output_tokens, got.cache_read_tokens) == (8, 72, 11)
    assert sorted(m.model for m in got.by_model) == [
        "claude-haiku-4-5-20251001",
        "claude-sonnet-4-5-20250929",
    ]


def test_claude_a_dated_init_model_listed_undated_is_priced_by_its_dated_name() -> None:
    """The init event names `claude-sonnet-4-5-20250929` and `modelUsage` lists the undated
    alias: the model run is the dated one, priced by its own entry, never the alias's."""
    init = {"type": "system", "subtype": "init", "model": "claude-sonnet-4-5-20250929"}
    result = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "usage": {"input_tokens": 1_000_000, "output_tokens": 0},
        "modelUsage": {"claude-sonnet-4-5": {"inputTokens": 1_000_000, "outputTokens": 0}},
    }
    output = json.dumps(init) + "\n" + json.dumps(result)
    got = ClaudeCodeParser().parse("claude", output, 0)
    assert got is not None and got.model == "claude-sonnet-4-5-20250929"
    assert [m.model for m in got.by_model] == ["claude-sonnet-4-5-20250929"]
    entry = (
        '[[price]]\nprovider = "anthropic"\nmodel = "{}"\ninput = "{}"\noutput = 0\n'
        'cache_read = 0\ncache_write = 0\ncurrency = "USD"\nas_of = "2026-12-06"\n'
        'source = "s"\n'
    )
    table = parse_table(
        'version = "v"\n'
        + entry.format("claude-sonnet-4-5", "3")
        + entry.format("claude-sonnet-4-5-20250929", "7")
    )
    usage = record(got, table)
    assert usage["model"] == "claude-sonnet-4-5-20250929"
    assert usage["list_equivalent"]["amount"] == 7  # the dated entry's, not the alias's 3


def test_claude_a_partial_usage_gives_its_cache_counts_to_the_model_its_counts_match() -> None:
    """`usage` lacks its output count and there are two models omitting their cache counts:
    the one whose input count is `usage`'s takes its cache counts, the other 0, none dropped."""
    line = {
        "type": "result",
        "usage": {
            "input_tokens": 5,
            "cache_read_input_tokens": 11,
            "cache_creation_input_tokens": 13,
        },
        "modelUsage": {
            "claude-sonnet-4-5": {"inputTokens": 5, "outputTokens": 70},
            "claude-haiku-4-5": {"inputTokens": 3, "outputTokens": 2},
        },
    }
    got = ClaudeCodeParser().parse("claude", json.dumps(line), 0)
    assert got is not None
    assert (got.input_tokens, got.cache_read_tokens, got.cache_write_tokens) == (8, 11, 13)
    assert got.by_model[0] == ModelTokens("claude-sonnet-4-5", 5, 70, 11, 13)
    assert got.by_model[1] == ModelTokens("claude-haiku-4-5", 3, 2, 0, 0)


def test_claude_a_partial_usage_whose_cache_counts_fit_more_than_one_model_is_unreadable() -> None:
    line = {
        "type": "result",
        "usage": {"cache_read_input_tokens": 11},
        "modelUsage": {
            "claude-sonnet-4-5": {"inputTokens": 5, "outputTokens": 70},
            "claude-haiku-4-5": {"inputTokens": 3, "outputTokens": 2},
        },
    }
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", json.dumps(line), 0)
    line["usage"] = {"cache_read_input_tokens": 0}  # 0 either way: nothing ambiguous
    got = ClaudeCodeParser().parse("claude", json.dumps(line), 0)
    assert got is not None and got.cache_read_tokens == 0


def test_claude_stream_without_model_usage_names_the_init_events_model() -> None:
    lines = [
        {"type": "system", "subtype": "init", "model": "claude-sonnet-4-5-20250929"},
        {"type": "result", "usage": {"input_tokens": 5, "output_tokens": 7}},
    ]
    output = "\n".join(json.dumps(each) for each in lines)
    got = ClaudeCodeParser().parse("claude", output, 0)
    assert got is not None and got.model == "claude-sonnet-4-5-20250929"
    usage = capture("claude", output, 0)
    assert usage is not None and usage["model"] == "claude-sonnet-4-5-20250929"
    assert usage["cost"]["basis"] == "computed"  # priced at the model the stream named
    one = json.dumps(lines[1])  # `--output-format json` has no init event: no model named
    got = ClaudeCodeParser().parse("claude", one, 0)
    assert got is not None and got.model is None


def test_claude_a_cache_count_usage_omits_is_not_zero_against_the_main_models() -> None:
    """`usage` omits its cache-write count; the main model gives its own (13). The main
    model's counts are still `usage`'s, so the cost-only model is a side model whose tokens
    are not there, not a second copy of the main model's usage."""
    line = {
        "type": "result",
        "usage": {"input_tokens": 5, "output_tokens": 70, "cache_read_input_tokens": 11},
        "modelUsage": {
            "claude-sonnet-4-5": {
                "inputTokens": 5,
                "outputTokens": 70,
                "cacheReadInputTokens": 11,
                "cacheCreationInputTokens": 13,
            },
            "claude-haiku-4-5": {"costUSD": 0.001},
        },
    }
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", json.dumps(line), 0)
    del line["modelUsage"]["claude-haiku-4-5"]  # type: ignore[attr-defined]
    line["modelUsage"]["claude-opus-4-5"] = {"inputTokens": 1, "outputTokens": 2}  # type: ignore[index]
    got = ClaudeCodeParser().parse("claude", json.dumps(line), 0)
    assert got is not None
    assert got.by_model[0] == ModelTokens("claude-sonnet-4-5", 5, 70, 11, 13)
    assert got.by_model[1] == ModelTokens("claude-opus-4-5", 1, 2, 0, 0)
    sole = {
        "type": "result",
        "usage": {"input_tokens": 5, "output_tokens": 7},
        "modelUsage": {"claude-sonnet-4-5": {"cacheCreationInputTokens": 13, "costUSD": 0.1}},
    }
    got = ClaudeCodeParser().parse("claude", json.dumps(sole), 0)
    assert got is not None
    assert (got.input_tokens, got.output_tokens, got.cache_write_tokens) == (5, 7, 13)


def test_claude_a_partial_usage_and_the_only_model_complement_each_other() -> None:
    """`usage` gives the input count, the only model the output count: together they are the
    stay's counts, neither dropped."""
    line = {
        "type": "result",
        "usage": {"input_tokens": 5, "cache_read_input_tokens": 11},
        "modelUsage": {"claude-sonnet-4-5": {"outputTokens": 7, "costUSD": 0.01}},
    }
    got = ClaudeCodeParser().parse("claude", json.dumps(line), 0)
    assert got is not None
    assert got.by_model == (ModelTokens("claude-sonnet-4-5", 5, 7, 11, 0),)
    assert capture("claude", json.dumps(line), 0) is not None
    neither = {**line, "usage": {"cache_read_input_tokens": 11}}  # no input count anywhere
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", json.dumps(neither), 0)
    disagreeing = {
        **line,
        "modelUsage": {"claude-sonnet-4-5": {"inputTokens": 4, "outputTokens": 7}, "x": {}},
    }
    with pytest.raises(UsageUnreadable):  # the model lacking counts is not `usage`'s
        ClaudeCodeParser().parse("claude", json.dumps(disagreeing), 0)


@pytest.mark.parametrize("partial", [False, True])
def test_claude_cache_counts_no_model_matches_are_unreadable_not_zero(partial: bool) -> None:
    """Two models omit their cache counts and neither's counts are `usage`'s: `usage`'s 11
    cache reads are no model's to take, so they are unreadable, not recorded as 0."""
    usage = {"input_tokens": 9, "output_tokens": 70, "cache_read_input_tokens": 11}
    if partial:
        del usage["output_tokens"]
    line = {
        "type": "result",
        "usage": usage,
        "modelUsage": {
            "claude-sonnet-4-5": {"inputTokens": 5, "outputTokens": 70},
            "claude-haiku-4-5": {"inputTokens": 3, "outputTokens": 2},
        },
    }
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", json.dumps(line), 0)
    assert capture("claude", json.dumps(line), 0) is None
    usage["cache_read_input_tokens"] = 0
    # A `usage`, whole or partial, no model's counts are: the main model's are in none.
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", json.dumps(line), 0)
    usage["input_tokens"] = 5  # Sonnet's: it is `usage`'s, and the others keep their own
    usage["cache_read_input_tokens"] = 11
    line["modelUsage"]["claude-haiku-4-5"]["cacheReadInputTokens"] = 11  # type: ignore[index]
    got = ClaudeCodeParser().parse("claude", json.dumps(line), 0)
    assert got is not None and got.cache_read_tokens == 22  # Sonnet takes 11, Haiku its own


def test_claude_no_listed_model_has_usage_counts_is_no_subtotal() -> None:
    """`usage` counts the main model; when every listed model gives its own counts and none
    are `usage`'s, the main model's tokens are in no model: their sum is no stay's total."""
    line = {
        "type": "result",
        "usage": {
            "input_tokens": 40,
            "output_tokens": 900,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        },
        "modelUsage": {
            "claude-sonnet-4-5": {
                "inputTokens": 5,
                "outputTokens": 70,
                "cacheReadInputTokens": 0,
                "cacheCreationInputTokens": 0,
            },
            "claude-haiku-4-5": {
                "inputTokens": 3,
                "outputTokens": 2,
                "cacheReadInputTokens": 0,
                "cacheCreationInputTokens": 0,
            },
        },
    }
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", json.dumps(line), 0)
    assert capture("claude", json.dumps(line), 0) is None
    line["modelUsage"]["claude-sonnet-4-5"].update(  # type: ignore[index]
        inputTokens=40, outputTokens=900
    )
    got = ClaudeCodeParser().parse("claude", json.dumps(line), 0)
    assert got is not None and got.output_tokens == 902


def test_codex_earlier_shape_a_later_task_without_a_count_is_no_total() -> None:
    """A second task that completes without a token count of its own: the last count is the
    first task's total, not the stay's."""
    output = (
        fixture("codex/token-count-earlier.jsonl").rstrip("\n")
        + "\n"
        + "\n".join(
            [
                '{"id":"1","msg":{"type":"task_started"}}',
                '{"id":"1","msg":{"type":"agent_message","message":"Again."}}',
                '{"id":"1","msg":{"type":"task_complete","last_agent_message":"Done."}}',
            ]
        )
    )
    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", output, 0)
    assert capture("codex", output, 0) is None
    assert CodexParser().parse("codex", fixture("codex/token-count-earlier.jsonl"), 0)


def test_an_unquoted_toml_rate_keeps_its_digits_not_a_floats() -> None:
    exact = "1.234567890123456789"
    text = (
        'version = "v"\n[[price]]\nprovider = "p"\nmodel = "m"\n'
        f"input = {exact}\noutput = 2.5\ncache_read = 0.1\ncache_write = 3\n"
        'currency = "USD"\nas_of = "2026-12-06"\nsource = "s"\n'
    )
    price = parse_table(text).prices[0]
    assert price.input == Decimal(exact)
    assert (price.output, price.cache_read, price.cache_write) == (
        Decimal("2.5"),
        Decimal("0.1"),
        Decimal(3),
    )


def test_claude_aggregate_cache_counts_with_no_model_named_are_the_stays() -> None:
    model_usage: dict[str, object] | None
    for model_usage in (None, {}):
        line: dict[str, object] = {
            "type": "result",
            "usage": {
                "input_tokens": 5,
                "output_tokens": 7,
                "cache_read_input_tokens": 11,
                "cache_creation_input_tokens": 13,
            },
        }
        if model_usage is not None:
            line["modelUsage"] = model_usage
        got = ClaudeCodeParser().parse("claude", json.dumps(line), 0)
        assert got is not None and got.by_model == ()
        assert (got.cache_read_tokens, got.cache_write_tokens) == (11, 13)


@pytest.mark.parametrize(
    "warning",
    [
        {"type": "error", "message": "in-process app-server event stream lagged; dropped 2 events"},
        {
            "type": "item.completed",
            "item": {
                "id": "item_9",
                "type": "error",
                "message": "in-process app-server event stream lagged; dropped 2 events",
            },
        },
    ],
)
def test_a_codex_stream_that_dropped_events_has_no_verdict(warning: dict[str, object]) -> None:
    """The final agent message may be one of the dropped events: the last visible one is an
    earlier message, never read as the answer."""
    head, tail = CODEX_REVIEW.split("\n", 1)
    output = head + "\n" + json.dumps(warning) + "\n" + tail
    assert worker._answered(output) == ""
    assert worker._answered(CODEX_REVIEW) == ""  # no warning: still no verdict
    assert worker._answered(CODEX_REVIEW, verdict=False) != ""


def test_a_codex_fix_that_dropped_events_keeps_its_visible_stuck_answer_and_pushes_nothing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A review's verdict is none when Codex dropped events; a fix's visible stuck line is
    still the agent's word that it is stuck: the fix ends there, git never runs."""
    stuck = json.dumps({"outcome": "stuck", "reason": "needs a person"})
    lag = {"type": "error", "message": "in-process app-server event stream lagged; dropped 2"}
    output = "\n".join(
        [
            json.dumps({"type": "thread.started", "thread_id": "t"}),
            json.dumps({"type": "turn.started"}),
            json.dumps(lag),
            json.dumps(
                {"type": "item.completed", "item": {"type": "agent_message", "text": stuck}}
            ),
            json.dumps(
                {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 2}}
            ),
        ]
    )

    def git(*args: Any, **kwargs: Any) -> str:
        raise AssertionError("git reached: the fix would push")

    monkeypatch.setattr(worker, "git", git)
    monkeypatch.setattr(worker, "_token", lambda: "")
    work, state = _sealed_stay(tmp_path, "0", output)
    brief = {"mode": "fix", "branch": "b", "clone_url": "file:///x", "history": []}
    result = worker.push(brief, work, state)
    assert (result["outcome"], result["reason"]) == ("stuck", "needs a person")
    assert worker._answered(output) == ""  # a review reads no verdict from it


@pytest.mark.parametrize("partial", [False, True])
def test_claude_init_model_takes_usages_cache_counts_when_two_models_match(partial: bool) -> None:
    """Two models' counts are `usage`'s and both omit cache counts: the stream's init event
    names the main model, which `usage` counts, so its cache counts are that model's."""
    usage = {"input_tokens": 5, "output_tokens": 7, "cache_read_input_tokens": 11}
    if partial:
        del usage["output_tokens"]
    result = {
        "type": "result",
        "usage": usage,
        "modelUsage": {
            "claude-sonnet-4-5": {"inputTokens": 5, "outputTokens": 7},
            "claude-haiku-4-5": {"inputTokens": 5, "outputTokens": 7},
        },
    }
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", json.dumps(result), 0)
    init = {"type": "system", "subtype": "init", "model": "claude-haiku-4-5"}
    got = ClaudeCodeParser().parse("claude", json.dumps(init) + "\n" + json.dumps(result), 0)
    assert got is not None
    shares = {share.model: share.cache_read_tokens for share in got.by_model}
    assert shares == {"claude-haiku-4-5": 11, "claude-sonnet-4-5": 0}


def test_claude_cache_counts_another_model_gives_otherwise_are_unreadable() -> None:
    """No model's counts are `usage`'s; one gives its own cache reads (3), two omit theirs:
    `usage`'s 11 may be either omitting model's, so they are unreadable, not recorded as 0."""
    result = {
        "type": "result",
        "usage": {"input_tokens": 9, "output_tokens": 70, "cache_read_input_tokens": 11},
        "modelUsage": {
            "claude-sonnet-4-5": {"inputTokens": 5, "outputTokens": 70},
            "claude-haiku-4-5": {"inputTokens": 3, "outputTokens": 2},
            "claude-opus-4-5": {"inputTokens": 1, "outputTokens": 1, "cacheReadInputTokens": 3},
        },
    }
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", json.dumps(result), 0)


def _table(rate: str) -> PriceTable:
    return parse_table(
        'version = "v"\n[[price]]\nprovider = "anthropic"\nmodel = "m"\n'
        f'input = "{rate}"\noutput = 0\ncache_read = 0\ncache_write = 0\n'
        'currency = "USD"\nas_of = "2026-12-06"\nsource = "s"\n'
    )


def test_a_charge_keeps_every_digit_of_its_rate() -> None:
    """The default context rounds to 28 digits: a charge is computed exactly instead."""
    rate = "1." + "3" * 40
    table = _table(rate)
    assert table.prices[0].cost(3, 0, 0, 0) == Decimal("0.000003" + "9" * 40)
    usage = record(parsed(model="m", output_tokens=0, cache_read_tokens=0), table)
    assert Decimal(usage["list_equivalent"]["exact"]) == Decimal(rate)  # a million tokens
    shares = (ModelTokens("m", 1_000_000, 0, 0, 0), ModelTokens("m", 3, 0, 0, 0))
    usage = record(parsed(model="m", by_model=shares), table)
    with localcontext() as context:
        context.prec = 100
        expected = Decimal(rate) + Decimal(rate) * 3 / 10**6
    assert Decimal(usage["list_equivalent"]["exact"]) == expected


def test_a_total_keeps_a_small_exact_amount_beside_a_large_one() -> None:
    small = {"amount": 0.0, "currency": "USD", "basis": "unclassified", "exact": "1E-1000"}
    one = {"amount": 1.0, "currency": "USD", "basis": "unclassified"}
    got = totals([{"billing": "unknown", "cost": one}, {"billing": "unknown", "cost": small}])
    assert str(got["unclassified"]["USD"]) == "1." + "0" * 999 + "1"


def test_an_amount_with_digits_past_the_smallest_exponent_is_not_read() -> None:
    with pytest.raises(UsageUnreadable):
        money("1e-9001")
    assert money("1" + "0" * 9500 + "e-9500") == 1  # trailing zeros are no digits
    with pytest.raises(PriceTableError):
        _table("1e-9001")
    with pytest.raises(PriceTableError):
        _table("1e309")


@pytest.mark.parametrize("shape", ["earlier"])  # exec --json usage is unreadable (above)
def test_codex_cache_writes_fit_inside_uncached_input_turn_by_turn(shape: str) -> None:
    """Turn 1: 50 input, 100 cache writes counted apart (they do not fit in 50). Turn 2: 200
    input of which 10 are cache writes. Read from the running total (250 input, 110 writes),
    the writes would fit and 110 be taken out: the turns' own counts take out 10 only."""
    totals = [
        {"input_tokens": 50, "cached_input_tokens": 0, "cache_write_input_tokens": 100,
         "output_tokens": 1},
        {"input_tokens": 250, "cached_input_tokens": 0, "cache_write_input_tokens": 110,
         "output_tokens": 2},
    ]  # fmt: skip
    if shape == "current":
        lines: list[dict[str, Any]] = [{"type": "thread.started", "thread_id": "t"}]
        for total in totals:
            lines += [{"type": "turn.started"}, {"type": "turn.completed", "usage": total}]
    else:
        lines = [{"id": "0", "msg": {"type": "task_started"}}]
        before = dict.fromkeys(totals[0], 0)
        for total in totals:
            last = {key: total[key] - before[key] for key in total}  # one request apiece
            info = {"total_token_usage": total, "last_token_usage": last}
            before = total
            lines.append({"id": "0", "msg": {"type": "token_count", "info": info}})
        lines.append({"id": "0", "msg": {"type": "task_complete"}})
    got = CodexParser().parse("codex", "\n".join(json.dumps(line) for line in lines), 0)
    assert got is not None
    assert (got.input_tokens, got.cache_write_tokens, got.output_tokens) == (50 + 190, 110, 2)


@pytest.mark.parametrize("shape", ["current", "earlier"])
def test_a_lagged_codex_stream_that_wrote_to_the_cache_is_unreadable(shape: str) -> None:
    """Codex dropped events: a turn may be missing, its counts merged into the next turn's,
    where its separately counted cache writes would wrongly fit. Without writes, how turns
    combine changes nothing: the stay is still read."""
    lag = {"type": "error", "message": "in-process app-server event stream lagged; dropped 2"}

    def stream(writes: int) -> str:
        total = {"input_tokens": 250, "cached_input_tokens": 0,
                 "cache_write_input_tokens": writes, "output_tokens": 2}  # fmt: skip
        if shape == "current":
            lines: list[dict[str, Any]] = [
                {"type": "thread.started", "thread_id": "t"},
                lag,
                {"type": "turn.started"},
                {"type": "turn.completed", "usage": total},
            ]
        else:
            lines = [
                {"id": "0", "msg": {"type": "task_started"}},
                lag,
                {"id": "0", "msg": {"type": "token_count", "info": {"total_token_usage": total}}},
                {"id": "0", "msg": {"type": "task_complete"}},
            ]
        return "\n".join(json.dumps(line) for line in lines)

    for writes in (110, 0):  # with no writes too: a dropped usage update leaves it short
        with pytest.raises(UsageUnreadable):
            CodexParser().parse("codex", stream(writes), 0)


def test_claude_init_model_lacking_a_count_takes_usages_beside_a_matching_side_model() -> None:
    """`usage` lacks output; the init model lacks its output count and a side model's counts
    agree with `usage`'s too: the init event names `usage`'s model, so it takes `usage`'s."""
    result = {
        "type": "result",
        "usage": {"input_tokens": 5, "cache_read_input_tokens": 11},
        "modelUsage": {
            "claude-sonnet-4-5": {"outputTokens": 7},
            "claude-haiku-4-5": {"inputTokens": 5, "outputTokens": 3},
        },
    }
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", json.dumps(result), 0)
    init = {"type": "system", "subtype": "init", "model": "claude-sonnet-4-5"}
    got = ClaudeCodeParser().parse("claude", json.dumps(init) + "\n" + json.dumps(result), 0)
    assert got is not None
    shares = {s.model: (s.input_tokens, s.output_tokens, s.cache_read_tokens) for s in got.by_model}
    assert shares == {"claude-sonnet-4-5": (5, 7, 11), "claude-haiku-4-5": (5, 3, 0)}


def test_a_charge_past_the_largest_float_is_kept_exactly() -> None:
    """2e308 USD at an accepted rate: `amount` is the largest float, never infinity, and the
    record (tokens and charge) is kept, `exact` holding the charge."""
    table = _table("1e308")  # a million input tokens
    answer = parsed(model="m", input_tokens=2_000_000, output_tokens=0, cache_read_tokens=0)
    usage = captured(StrictUsageParser("claude", b"x", answer), "x", table)
    assert usage is not None and usage["input_tokens"] == 2_000_000
    assert Decimal(usage["list_equivalent"]["exact"]) == Decimal("2e308")
    assert usage["cost"]["amount"] == usage["list_equivalent"]["amount"] < float("inf")
    assert totals([usage])["billed"]["USD"] == Decimal("2e308")


def test_a_codex_review_stream_with_no_lag_warning_still_gives_no_verdict(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex can drop an agent message without a warning: a stale approval visible last is
    never read as the review's verdict; the review fails (its exec --json usage unreadable)."""
    work, state = _sealed_stay(tmp_path, "0", "\n".join(
        [json.dumps({"type": "thread.started", "thread_id": "t"}),
         json.dumps({"type": "turn.started"}), CODEX_REVIEW]))  # fmt: skip
    monkeypatch.setattr(worker, "_token", lambda: "")
    brief = {"mode": "review", "branch": "b", "clone_url": "file:///x", "provider": "codex"}
    result = worker.push(brief, work, state)
    assert result["outcome"] == worker.FAILED
    assert "usage" not in result


def test_an_earlier_shape_codex_stream_not_opening_with_its_task_start_is_unreadable() -> None:
    """The worker keeps only the end of a long output: a first count with no task start
    before it holds turns cut away, its cache writes split on their merged counts."""
    total = {"input_tokens": 250, "cached_input_tokens": 0, "cache_write_input_tokens": 110,
             "output_tokens": 2}  # fmt: skip
    info = {"total_token_usage": total, "last_token_usage": total}
    lines = [
        {"id": "0", "msg": {"type": "token_count", "info": info}},
        {"id": "0", "msg": {"type": "task_complete"}},
    ]
    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", "\n".join(json.dumps(line) for line in lines), 0)
    whole = [{"id": "0", "msg": {"type": "task_started"}}, *lines]
    got = CodexParser().parse("codex", "\n".join(json.dumps(line) for line in whole), 0)
    assert got is not None and got.cache_write_tokens == 110


def test_claude_init_model_lacking_a_count_takes_a_whole_usage_beside_a_matching_side_model() -> (
    None
):
    """`usage` gives every count; the init model lacks its output count and a side model's
    counts are `usage`'s too: the init event names `usage`'s model, which takes it."""
    result = {
        "type": "result",
        "usage": {
            "input_tokens": 5,
            "output_tokens": 7,
            "cache_read_input_tokens": 11,
            "cache_creation_input_tokens": 13,
        },
        "modelUsage": {
            "claude-sonnet-4-5": {"inputTokens": 5},
            "claude-haiku-4-5": {"inputTokens": 5, "outputTokens": 7},
        },
    }
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", json.dumps(result), 0)
    init = {"type": "system", "subtype": "init", "model": "claude-sonnet-4-5"}
    got = ClaudeCodeParser().parse("claude", json.dumps(init) + "\n" + json.dumps(result), 0)
    assert got is not None
    shares = {
        s.model: (s.input_tokens, s.output_tokens, s.cache_read_tokens, s.cache_write_tokens)
        for s in got.by_model
    }
    assert shares == {"claude-sonnet-4-5": (5, 7, 11, 13), "claude-haiku-4-5": (5, 7, 0, 0)}


@pytest.mark.parametrize("partial", [False, True])
def test_claude_sole_model_cache_counts_contradicting_usages_are_unreadable(partial: bool) -> None:
    """The only model's input and output are `usage`'s, and a cache count both give differs:
    which one is the stay's is not there, neither dropped for the other."""
    usage = {"input_tokens": 5, "output_tokens": 7, "cache_read_input_tokens": 11}
    if partial:
        del usage["output_tokens"]
    result = {
        "type": "result",
        "usage": usage,
        "modelUsage": {
            "claude-sonnet-4-5": {"inputTokens": 5, "outputTokens": 7, "cacheReadInputTokens": 3}
        },
    }
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", json.dumps(result), 0)
    result["modelUsage"]["claude-sonnet-4-5"]["cacheReadInputTokens"] = 11  # type: ignore[index]
    got = ClaudeCodeParser().parse("claude", json.dumps(result), 0)
    assert got is not None and got.cache_read_tokens == 11


def test_a_codex_fix_with_no_stuck_line_seen_pushes_nothing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex can drop its final agent message without a warning: when that was the stuck line,
    the visible answer says nothing of it, so a fix of that stream is not pushed."""
    output = "\n".join(
        json.dumps(line)
        for line in [
            {"type": "thread.started", "thread_id": "t"},
            {"type": "turn.started"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "Fixed."}},
            {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 2}},
        ]
    )

    def git(*args: Any, **kwargs: Any) -> str:
        raise AssertionError("git reached: the fix would push")

    monkeypatch.setattr(worker, "git", git)
    monkeypatch.setattr(worker, "_token", lambda: "")
    work, state = _sealed_stay(tmp_path, "0", output)
    brief = {"mode": "fix", "branch": "b", "clone_url": "file:///x", "history": []}
    result = worker.push(brief, work, state)
    assert result["outcome"] == worker.FAILED and "not pushed" in result["reason"]


@pytest.mark.parametrize(
    "notice",
    [
        {"id": "0", "msg": {"type": "model_reroute", "from_model": "a", "to_model": "b"}},
        {"id": "0", "msg": {"type": "warning", "message": "this request was routed to b"}},
        {"type": "item.completed", "item": {"type": "error", "message": "model rerouted: a -> b"}},
    ],
)
def test_a_codex_stream_rerouted_to_another_model_is_unreadable(notice: dict[str, Any]) -> None:
    """Codex moved the session to another model: its tokens are not all the model named's,
    and pricing them at the requested model would misprice them."""
    lines = fixture("codex/token-count-earlier.jsonl").rstrip("\n").split("\n")
    output = "\n".join([lines[0], json.dumps(notice), *lines[1:]])
    with pytest.raises(UsageUnreadable, match="rerouted"):
        CodexParser().parse("codex", output, 0)
    assert capture("codex", output, 0, model="gpt-5-codex") is None
    # An agent message that says the words is not a notice.
    said = {"id": "0", "msg": {"type": "agent_message", "message": "routed to b, rerouted"}}
    assert CodexParser().parse("codex", "\n".join([lines[0], json.dumps(said), *lines[1:]]), 0)


@pytest.mark.parametrize(
    "log",
    [
        {"level": "info", "message": "job routed to worker-3"},
        {"level": "info", "message": "request rerouted to the backup queue"},
        {"level": "error", "error": {"message": "job routed to worker-3"}},
        {"level": "info", "item": {"type": "error", "message": "routed to worker-3"}},
    ],
)
def test_a_log_saying_routed_is_no_codex_reroute(log: dict[str, Any]) -> None:
    """A JSON log line that says a job was routed somewhere is not Codex moving the session to
    another model: the stay's usage is still read."""
    lines = fixture("codex/token-count-earlier.jsonl").rstrip("\n").split("\n")
    plain = CodexParser().parse("codex", "\n".join(lines), 0)
    output = "\n".join([json.dumps(log), *lines])
    assert CodexParser().parse("codex", output, 0) == plain is not None


def test_claude_init_model_contradicting_usage_gives_no_other_model_its_cache_counts() -> None:
    """The init event names Sonnet, whose 3 cache reads contradict `usage`'s 11: Haiku, whose
    input and output match `usage`'s, does not take the 11 (14 recorded): unreadable."""
    result = {
        "type": "result",
        "usage": {"input_tokens": 5, "output_tokens": 7, "cache_read_input_tokens": 11},
        "modelUsage": {
            "claude-sonnet-4-5": {"inputTokens": 5, "outputTokens": 7, "cacheReadInputTokens": 3},
            "claude-haiku-4-5": {"inputTokens": 5, "outputTokens": 7},
        },
    }
    init = {"type": "system", "subtype": "init", "model": "claude-sonnet-4-5"}
    output = json.dumps(init) + "\n" + json.dumps(result)
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", output, 0)
    assert capture("claude", output, 0) is None


def test_a_reported_cost_past_a_floats_range_keeps_its_record() -> None:
    result = {
        "type": "result",
        "total_cost_usd": Decimal("1e309"),
        "usage": {"input_tokens": 5, "output_tokens": 7},
    }
    output = json.dumps(result, default=str).replace('"1E+309"', "1e309")
    found = ClaudeCodeParser().parse("claude", output, 0)
    assert found is not None and found.input_tokens == 5
    assert found.reported_cost == Money(Decimal("1e309"), "USD")
    usage = capture("claude", output, 0)
    assert usage is not None and Decimal(usage["cost"]["exact"]) == Decimal("1e309")
    assert totals([usage])["unclassified"]["USD"] == Decimal("1e309")
    assert money("1e9000") == Decimal("1e9000")
    with pytest.raises(UsageUnreadable):
        money("1e9001")


def test_a_legacy_codex_lag_notice_in_its_msg_envelope_makes_the_stay_unreadable() -> None:
    """The earlier shape carries Codex's notices in its `msg` envelope: a lag said there is a
    lag, and the last count may be short of the stay's."""
    total = {"input_tokens": 250, "cached_input_tokens": 0, "output_tokens": 2}
    for kind in ("error", "stream_error", "warning"):
        lines = [
            {"id": "0", "msg": {"type": "task_started"}},
            {"id": "0", "msg": {"type": kind, "message": "event stream lagged; dropped 3"}},
            {"id": "0", "msg": {"type": "token_count", "info": {"total_token_usage": total}}},
            {"id": "0", "msg": {"type": "task_complete"}},
        ]
        with pytest.raises(UsageUnreadable):
            CodexParser().parse("codex", "\n".join(json.dumps(line) for line in lines), 0)


def test_a_price_table_that_does_not_load_keeps_the_tokens_and_the_reported_cost() -> None:
    def broken() -> PriceTable:
        raise PriceTableError("the price file has no version")

    parsed = ParsedUsage(
        provider="anthropic", model="claude-sonnet-4-5", input_tokens=10, output_tokens=5,
        cache_read_tokens=1, cache_write_tokens=0, wall_seconds=None,
        reported_cost=Money(Decimal("0.25"), "USD"), billing="api",
    )  # fmt: skip
    fake = StrictUsageParser("claude", b"{}", parsed)
    got = capture("claude", "{}", 0, find=lambda _: fake, table=broken)
    assert got is not None
    assert (got["input_tokens"], got["output_tokens"], got["cache_read_tokens"]) == (10, 5, 1)
    assert got["cost"]["basis"] == "reported" and got["cost"]["amount"] == 0.25
    assert got["list_equivalent"] is None and "price_version" not in got
    unpriced = dataclasses.replace(parsed, reported_cost=None)
    fake = StrictUsageParser("claude", b"{}", unpriced)
    got = capture("claude", "{}", 0, find=lambda _: fake, table=broken)
    assert got is not None and got["input_tokens"] == 10
    assert got["cost"] == {"amount": None, "currency": None, "basis": "unknown"}


def test_claude_init_model_names_the_record_over_a_side_model_with_more_output() -> None:
    """The init event names Sonnet, the session's main model; Haiku wrote more output: the
    record is Sonnet's, Haiku's tokens kept apart."""
    result = {
        "type": "result",
        "usage": {"input_tokens": 5, "output_tokens": 7},
        "modelUsage": {
            "claude-sonnet-4-5": {"inputTokens": 5, "outputTokens": 7},
            "claude-haiku-4-5": {"inputTokens": 50, "outputTokens": 900},
        },
    }
    init = {"type": "system", "subtype": "init", "model": "claude-sonnet-4-5"}
    got = ClaudeCodeParser().parse("claude", json.dumps(init) + "\n" + json.dumps(result), 0)
    assert got is not None and got.model == "claude-sonnet-4-5"
    alone = ClaudeCodeParser().parse("claude", json.dumps(result), 0)
    # No init: `usage` counts the main model, and Sonnet's counts alone are `usage`'s.
    assert alone is not None and alone.model == "claude-sonnet-4-5"
    tied = {**result, "usage": {"input_tokens": 1, "output_tokens": 1}}
    tied["modelUsage"] = {  # no model's counts are `usage`'s alone: by output, as before
        "claude-sonnet-4-5": {"inputTokens": 1, "outputTokens": 1},
        "claude-haiku-4-5": {"inputTokens": 1, "outputTokens": 2},
    }
    tied["usage"] = {"input_tokens": 1}  # a partial usage: neither model's counts alone
    either = ClaudeCodeParser().parse("claude", json.dumps(tied), 0)
    assert either is not None and either.model == "claude-haiku-4-5"


def test_claude_without_init_the_model_with_usages_counts_names_the_record() -> None:
    """A single result, no init event: `usage` counts the main model, so the one model whose
    counts are all `usage`'s names the record, though a side model wrote more output."""
    result = {
        **RESULT,
        "usage": {"input_tokens": 5, "output_tokens": 7, "cache_read_input_tokens": 3},
        "modelUsage": {
            "claude-sonnet-4-5": {"inputTokens": 5, "outputTokens": 7, "cacheReadInputTokens": 3},
            "claude-haiku-4-5": {"inputTokens": 50, "outputTokens": 900},
        },
    }
    got = ClaudeCodeParser().parse("claude", json.dumps(result), 0)
    assert got is not None and got.model == "claude-sonnet-4-5"
    assert (got.input_tokens, got.output_tokens) == (55, 907)


def test_the_model_whose_counts_partial_usage_gives_names_a_run_without_init() -> None:
    """`usage` lacking an input count still counts the main model: with no init event, the one
    model whose counts it gives names the stay, not the side model with the most output."""
    result = {
        **RESULT,
        "usage": {"output_tokens": 7, "cache_read_input_tokens": 3},
        "modelUsage": {
            "claude-sonnet-4-5": {"inputTokens": 5, "outputTokens": 7},
            "claude-haiku-4-5": {"inputTokens": 50, "outputTokens": 900},
        },
    }
    got = ClaudeCodeParser().parse("claude", json.dumps(result), 0)
    assert got is not None and got.model == "claude-sonnet-4-5"
    assert (got.input_tokens, got.output_tokens) == (55, 907)


@pytest.mark.parametrize("mode", ["review", "fix"])
def test_a_claude_error_result_gives_no_verdict(mode: str) -> None:
    """A Claude result marked `is_error`, or with an `error_` subtype (`error_max_turns`) and
    `is_error` false, is no completed review (exit status 0 all the same):
    the approval its `result` holds is no verdict. A fix's stuck line in one is still read."""
    approve = '{"verdict":"approve","checked":["x"],"evidence":["pytest: ok"]}'
    stuck = '{"outcome":"stuck","reason":"why"}'
    said = approve if mode == "review" else stuck
    error = {"type": "result", "subtype": "error_max_turns", "is_error": True, "result": said}
    flagless = {**error, "is_error": False}  # an error subtype is an error all the same
    for result in (error, {**error, "subtype": "success"}, flagless):
        output = json.dumps(result)
        if mode == "review":
            assert worker._answered(output) == ""
            with pytest.raises(worker.WorkerError):
                worker._verdict(worker._answered(output), HEAD)
        else:
            assert worker._stuck(worker._answered(output, verdict=False)) == "why"


def test_an_earlier_shape_shutdown_after_the_completion_hides_no_answer() -> None:
    """`shutdown_complete` after the task's `task_complete` ends the session and carries no
    answer: the completion is still the last event read, its stuck answer or verdict kept."""
    start = {"id": "0", "msg": {"type": "task_started"}}
    shutdown = {"id": "1", "msg": {"type": "shutdown_complete"}}
    stuck = json.dumps({"outcome": "stuck", "reason": "why"})
    done = {"id": "0", "msg": {"type": "task_complete", "last_agent_message": stuck}}
    output = _legacy([start, _legacy_total(1, "0"), done, shutdown])
    assert not worker._legacy_unfinished(output)
    assert worker._stuck(worker._answered(output, verdict=False)) == "why"
    approve = json.dumps({"verdict": "approve", "head": HEAD})
    done = {"id": "0", "msg": {"type": "task_complete", "last_agent_message": approve}}
    output = _legacy([start, done, shutdown])
    assert worker._answered(output) == approve
    # A shutdown with no completion before it still leaves the task unfinished.
    assert worker._legacy_unfinished(_legacy([start, shutdown]))


def test_a_codex_cleanup_log_with_a_msg_object_drops_no_earlier_shape_usage() -> None:
    """A structured cleanup log with an object `msg` of its own (a level, a time) after the
    earlier-shape events is no Codex event: the stay's usage is still read."""
    stream = [{"id": "0", "msg": {"type": "task_started"}}, _legacy_total(1)]
    stream += [{"id": "0", "msg": {"type": "task_complete", "last_agent_message": "done"}}]
    want = CodexParser().parse("codex", _legacy(stream), 0)
    assert want is not None
    for log in (
        {"level": "info", "msg": {"type": "task_started", "text": "cleanup"}},
        {"level": "info", "msg": {"type": "token_count", "info": None}},
        {"level": "info", "msg": {"event": "cleanup"}},
    ):
        assert CodexParser().parse("codex", _legacy([*stream, log]), 0) == want
        assert CodexParser().parse("codex", _legacy([log, *stream]), 0) == want


@pytest.mark.parametrize("amount", ["1E-9001", "1E+9001", "1." + "1" * 9001])
def test_an_extension_parsers_charge_no_total_keeps_exactly_is_unreadable(amount: str) -> None:
    """Any parser's reported cost (an extension's, not read by the built-in parsers' reader)
    whose digits reach past what a total keeps exactly is unreadable, not rounded away."""
    with pytest.raises(UsageUnreadable):
        ParsedUsage(
            provider="x", model="m", input_tokens=1, output_tokens=1, cache_read_tokens=0,
            cache_write_tokens=0, wall_seconds=None, reported_cost=Money(Decimal(amount), "USD"),
            billing="api",
        )  # fmt: skip


@pytest.mark.parametrize("partial", [False, True])
def test_claude_main_models_cache_count_contradicting_usage_is_unreadable(partial: bool) -> None:
    """Sonnet's input and output are `usage`'s, so it is `usage`'s model, and its 3 cache reads
    contradict `usage`'s 11, every model giving its own: which is the stay's is not there."""
    usage: dict[str, int] = {"input_tokens": 5, "output_tokens": 7, "cache_read_input_tokens": 11}
    if partial:
        del usage["output_tokens"]
    result = {
        "type": "result",
        "usage": usage,
        "modelUsage": {
            "claude-sonnet-4-5": {"inputTokens": 5, "outputTokens": 7, "cacheReadInputTokens": 3},
            "claude-haiku-4-5": {"inputTokens": 1, "outputTokens": 1, "cacheReadInputTokens": 0},
        },
    }
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", json.dumps(result), 0)


def test_a_legacy_codex_agent_message_saying_lagged_is_no_lag_notice() -> None:
    lines = fixture("codex/token-count-earlier.jsonl").replace(
        '"Working on it."', '"The build lagged; working on it."'
    )
    assert "lagged" in lines
    got = CodexParser().parse("codex", lines, 0)
    assert got is not None and got.output_tokens == 1900


def test_a_legacy_codex_stream_opening_at_a_later_task_is_unreadable() -> None:
    """A cut output whose first surviving event starts a later task: its first count holds the
    earlier tasks' tokens too, not one interval's."""
    lines = fixture("codex/token-count-earlier.jsonl").replace('"id":"0"', '"id":"1"')
    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", lines, 0)


@pytest.mark.parametrize("bad", ["\\u0000", "\\udc80"])
def test_a_price_table_string_jsonb_refuses_is_no_table_and_the_tokens_stay(bad: str) -> None:
    text = (
        f'version = "v{bad}"\n'
        "[[price]]\n"
        'provider = "anthropic"\nmodel = "claude-sonnet-4-5"\ncurrency = "USD"\n'
        'as_of = "2026-01-01"\nsource = "x"\n'
        'input = "3"\noutput = "15"\ncache_read = "0.3"\ncache_write = "3.75"\n'
    )
    with pytest.raises(PriceTableError):
        parse_table(text)
    with pytest.raises(PriceTableError):
        parse_table(text.replace(f"v{bad}", "v1").replace('source = "x"', f'source = "x{bad}"'))
    parsed = ParsedUsage(
        provider="anthropic", model="claude-sonnet-4-5", input_tokens=10, output_tokens=5,
        cache_read_tokens=1, cache_write_tokens=0, wall_seconds=None,
        reported_cost=None, billing="api",
    )  # fmt: skip
    fake = StrictUsageParser("claude", b"{}", parsed)
    got = capture("claude", "{}", 0, find=lambda _: fake, table=lambda: parse_table(text))
    assert got is not None


def test_claude_init_model_modelusage_omits_keeps_usage_beside_the_side_model() -> None:
    """The init event names Sonnet; `modelUsage` lists only Haiku, whose counts are not
    `usage`'s: `usage` is Sonnet's, kept beside Haiku's own, and the record is Sonnet's."""
    result = {
        "type": "result",
        "usage": {
            "input_tokens": 5,
            "output_tokens": 7,
            "cache_read_input_tokens": 11,
            "cache_creation_input_tokens": 13,
        },
        "modelUsage": {"claude-haiku-4-5": {"inputTokens": 50, "outputTokens": 90}},
    }
    init = {"type": "system", "subtype": "init", "model": "claude-sonnet-4-5"}
    got = ClaudeCodeParser().parse("claude", json.dumps(init) + "\n" + json.dumps(result), 0)
    assert got is not None and got.model == "claude-sonnet-4-5"
    shares = {
        s.model: (s.input_tokens, s.output_tokens, s.cache_read_tokens, s.cache_write_tokens)
        for s in got.by_model
    }
    assert shares == {"claude-sonnet-4-5": (5, 7, 11, 13), "claude-haiku-4-5": (50, 90, 0, 0)}
    assert (got.input_tokens, got.output_tokens, got.cache_read_tokens) == (55, 97, 11)
    # Haiku's counts happen to be `usage`'s: the init event still names Sonnet, `usage`'s
    # model, and Haiku is a side model keeping its own counts beside Sonnet's.
    result["modelUsage"] = {"claude-haiku-4-5": {"inputTokens": 5, "outputTokens": 7}}
    got = ClaudeCodeParser().parse("claude", json.dumps(init) + "\n" + json.dumps(result), 0)
    assert got is not None and got.model == "claude-sonnet-4-5"
    shares = {
        s.model: (s.input_tokens, s.output_tokens, s.cache_read_tokens, s.cache_write_tokens)
        for s in got.by_model
    }
    assert shares == {"claude-sonnet-4-5": (5, 7, 11, 13), "claude-haiku-4-5": (5, 7, 0, 0)}


def test_claude_side_models_cache_count_is_no_contradiction_of_the_init_models_usage() -> None:
    """The init event names Sonnet, which gives a cost only: `usage` is Sonnet's. Haiku's input
    and output happen to be `usage`'s and its cache reads differ: no contradiction, Sonnet
    takes `usage`'s counts and Haiku keeps its own."""
    result = {
        "type": "result",
        "usage": {"input_tokens": 5, "output_tokens": 7, "cache_read_input_tokens": 11},
        "modelUsage": {
            "claude-sonnet-4-5": {"costUSD": 0.01},
            "claude-haiku-4-5": {"inputTokens": 5, "outputTokens": 7, "cacheReadInputTokens": 3},
        },
    }
    init = {"type": "system", "subtype": "init", "model": "claude-sonnet-4-5"}
    got = ClaudeCodeParser().parse("claude", json.dumps(init) + "\n" + json.dumps(result), 0)
    assert got is not None and got.model == "claude-sonnet-4-5"
    shares = {s.model: (s.input_tokens, s.output_tokens, s.cache_read_tokens) for s in got.by_model}
    assert shares == {"claude-sonnet-4-5": (5, 7, 11), "claude-haiku-4-5": (5, 7, 3)}


def test_a_command_stopped_at_its_limit_gives_the_parser_its_own_exit_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A status marked as stopped at its limit gives the parser the exit it carries (a SIGKILL
    is -9), never -1; only a status with no number is -1."""
    seen: list[int] = []

    def capture_(agent: str, stdout: str, exit_code: int, **_: Any) -> None:
        seen.append(exit_code)

    monkeypatch.setattr("sortyard.usage.capture.capture", capture_)
    for status in ("-9 (stopped at its limit)", "-15", "0", "with processes that could not be"):
        worker._with_usage({}, {"provider": "claude"}, status, "")
    assert seen == [-9, -15, 0, -1]


def test_an_agents_command_selecting_its_model_is_priced_at_it() -> None:
    """A lane's `agents` command records no model: the one its own argv selects names the
    record's model, so the stay is priced (Codex's output names none)."""
    output = fixture("codex/token-count-earlier.jsonl")
    for argv in (
        ["codex", "exec", "-m", "gpt-5"],
        ["codex", "exec", "--model=gpt-5"],
        ["codex", "-c", 'model="gpt-5"', "exec"],
    ):
        usage = worker._with_usage({}, {"agent": argv}, "0", output)["usage"]
        assert usage["model"] == "gpt-5" and usage["cost"]["basis"] == "computed"
    usage = worker._with_usage({}, {"agent": ["codex", "exec"]}, "0", output)["usage"]
    assert usage["model"] is None and usage["cost"]["amount"] is None


def test_claude_cache_only_usage_contradicting_the_init_models_is_unreadable() -> None:
    """`usage` gives cache reads alone (no input or output count); the init event names Sonnet,
    whose own cache reads differ: which is the stay's is not there, never Sonnet's kept and
    `usage`'s dropped."""
    result = {
        "type": "result",
        "usage": {"cache_read_input_tokens": 11},
        "modelUsage": {
            "claude-sonnet-4-5": {"inputTokens": 5, "outputTokens": 7, "cacheReadInputTokens": 3},
            "claude-haiku-4-5": {"inputTokens": 2, "outputTokens": 4, "cacheReadInputTokens": 0},
        },
    }
    init = {"type": "system", "subtype": "init", "model": "claude-sonnet-4-5"}
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", json.dumps(init) + "\n" + json.dumps(result), 0)
    result["usage"] = {"cache_read_input_tokens": 3}  # Sonnet's own: read
    got = ClaudeCodeParser().parse("claude", json.dumps(init) + "\n" + json.dumps(result), 0)
    assert got is not None and got.cache_read_tokens == 3


def test_codex_earlier_shape_middle_task_without_a_count_is_unreadable() -> None:
    """Three tasks, the middle one completing without a token count of its own: its turns
    would be merged into the third's difference, their cache writes placed on the sum."""

    def total(n: int) -> dict[str, Any]:
        return {"id": str(n - 1), "msg": {"type": "token_count", "info": {"total_token_usage": {
            "input_tokens": 100 * n, "cached_input_tokens": 0,
            "cache_write_input_tokens": 60 * n, "output_tokens": n},
            "last_token_usage": ONE_REQUEST}}}  # fmt: skip

    def task(n: int, counted: bool) -> list[dict[str, Any]]:
        start = {"id": str(n - 1), "msg": {"type": "task_started"}}
        done = {"id": str(n - 1), "msg": {"type": "task_complete"}}
        return [start, total(n), done] if counted else [start, done]

    whole = [*task(1, True), *task(2, True), *task(3, True)]
    got = CodexParser().parse("codex", "\n".join(json.dumps(e) for e in whole), 0)
    assert got is not None and got.cache_write_tokens == 180
    middle = [*task(1, True), *task(2, False), *task(3, True)]
    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", "\n".join(json.dumps(e) for e in middle), 0)


def test_a_model_name_past_the_record_limit_is_priced_by_its_whole_name() -> None:
    """The record cuts a long model name; the price is looked up by the whole one, so a model
    the table has no price for never takes the rate of another whose name its cut one is."""
    priced = "m" * 80
    table = _table("1")
    table = dataclasses.replace(table, prices=(dataclasses.replace(table.prices[0], model=priced),))
    usage = record(parsed(model=priced + "-unpriced", input_tokens=1_000_000), table)
    assert usage["model"] == priced and usage["list_equivalent"] is None
    assert (usage["cost"]["amount"], usage["cost"]["basis"]) == (None, "unknown")
    share = (ModelTokens(priced + "-unpriced", 1_000_000, 0, 0, 0),)
    usage = record(parsed(model=priced + "-unpriced", by_model=share), table)
    assert usage["cost"]["amount"] is None
    usage = record(parsed(model=priced, output_tokens=0, cache_read_tokens=0), table)
    assert usage["cost"]["amount"] == 1.0


def test_a_stuck_reason_holding_nul_or_a_lone_surrogate_is_still_stuck_and_writable() -> None:
    """jsonb holds no NUL nor lone surrogate: each is U+FFFD in the reason, which stays one."""
    line = json.dumps({"outcome": "stuck", "reason": "a\u0000b" + chr(0xD800)})
    claude = json.dumps({**RESULT, "result": line})
    assert worker._stuck(worker._answered(claude)) == "a�b�"
    assert worker._stuck(json.dumps({"outcome": "stuck", "reason": "\u0000"})) == "�"
    result = {"outcome": "stuck", "head": HEAD, "reason": "a\u0000b" + chr(0xD800)}
    reply = outcome_of("fixing", json.dumps(result), 0.0)
    assert reply is not None and reply["detail"]["reason"] == "a�b�"


def _legacy(events: list[dict[str, Any]]) -> str:
    return "\n".join(json.dumps(e) for e in events)


def _legacy_total(n: int, sub: str | None = None) -> dict[str, Any]:
    """Running total `n`, given by submission `sub` (task n's, "n - 1", by default)."""
    given = str(n - 1) if sub is None else sub
    return {"id": given, "msg": {"type": "token_count", "info": {"total_token_usage": {
        "input_tokens": 100 * n, "cached_input_tokens": 0,
        "cache_write_input_tokens": 60 * n, "output_tokens": n},
        "last_token_usage": ONE_REQUEST}}}  # fmt: skip


# The last usage of a count one request (one unit of `_legacy_total`) past the one before.
ONE_REQUEST = {"input_tokens": 100, "cached_input_tokens": 0, "cache_write_input_tokens": 60,
               "output_tokens": 1}  # fmt: skip


def test_codex_earlier_shape_task_boundaries_are_each_tasks_own() -> None:
    """An unfinished task before a later completed one, or a count only after a task
    completed, gives no task its own count: the stay is unreadable, not merged."""
    start = [{"id": str(n), "msg": {"type": "task_started"}} for n in range(3)]
    done = [{"id": str(n), "msg": {"type": "task_complete"}} for n in range(3)]
    unfinished = [start[0], _legacy_total(1), start[1], _legacy_total(2), done[1]]
    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", _legacy(unfinished), 0)
    late = [start[0], _legacy_total(1), done[0], start[1], done[1], _legacy_total(2)]
    late += [start[2], _legacy_total(3), done[2]]
    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", _legacy(late), 0)
    killed = [start[0], _legacy_total(1), done[0], start[1], {"id": "1", "msg": {
        "type": "token_count", "info": None}}]  # fmt: skip
    with pytest.raises(UsageUnreadable):  # the first task used tokens: not "no usage"
        CodexParser().parse("codex", _legacy(killed), 0)


def test_codex_earlier_shape_all_zero_placeholder_is_no_tasks_count() -> None:
    """A task whose only count is Codex's all-zero default measured nothing of its own."""
    zero = {"id": "1", "msg": {"type": "token_count", "info": {"total_token_usage": {
        "input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}}}}  # fmt: skip
    start = [{"id": str(n), "msg": {"type": "task_started"}} for n in range(3)]
    done = [{"id": str(n), "msg": {"type": "task_complete"}} for n in range(3)]
    stream = [start[0], _legacy_total(1), done[0], start[1], zero, done[1]]
    stream += [start[2], _legacy_total(3), done[2]]
    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", _legacy(stream), 0)
    only_zero = [start[0], {**zero, "id": "0"}, done[0]]
    assert CodexParser().parse("codex", _legacy(only_zero), 0) is None


def test_a_finding_holding_nul_or_a_lone_surrogate_is_writable() -> None:
    """jsonb holds no NUL nor lone surrogate: each is U+FFFD in a finding's text."""
    kept = worker._finding({"key": "k", "text": "a\u0000b" + chr(0xDC00)}, 100)
    assert kept["text"] == "a�b�"
    result = {"outcome": "findings", "head": HEAD, "finding": "k\u0000",
              "findings": [{"key": "k", "text": "a\u0000b" + chr(0xD800)}]}  # fmt: skip
    reply = outcome_of("reviewing", json.dumps(result), 0.0)
    assert reply is not None
    assert reply["detail"]["findings"][0]["text"] == "a�b�"
    assert reply["detail"]["finding"] == "k�"


def test_codex_earlier_shape_count_after_the_last_task_is_no_tasks_tokens() -> None:
    """A count after every task completed, moving the running total, holds tokens no task
    measured: the stay is unreadable, never that count's total; one repeating the last
    task's total changes nothing."""
    start = [{"id": str(n), "msg": {"type": "task_started"}} for n in range(2)]
    done = [{"id": str(n), "msg": {"type": "task_complete"}} for n in range(2)]
    stream = [start[0], _legacy_total(1), done[0], start[1], _legacy_total(2), done[1]]
    kept = CodexParser().parse("codex", _legacy(stream), 0)
    assert kept is not None and kept.output_tokens == 2
    assert CodexParser().parse("codex", _legacy([*stream, _legacy_total(2)]), 0) == kept
    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", _legacy([*stream, _legacy_total(5)]), 0)
    between = [start[0], _legacy_total(1), done[0], _legacy_total(4), start[1]]
    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", _legacy([*between, _legacy_total(5, "1"), done[1]]), 0)


def test_a_codex_lag_notice_after_the_final_turn_hides_no_stuck_answer(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lag notice written after `turn.completed` is not the stream's last event: the visible
    stuck answer is still read, and a fix with none seen is still not pushed."""
    stuck = json.dumps({"outcome": "stuck", "reason": "needs a person"})
    lag = {"type": "error", "message": "in-process app-server event stream lagged; dropped 2"}
    events = [
        {"type": "thread.started", "thread_id": "t"},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": stuck}},
        {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 2}},
        lag,
    ]
    output = "\n".join(json.dumps(event) for event in events)

    def git(*args: Any, **kwargs: Any) -> str:
        raise AssertionError("git reached: the fix would push")

    monkeypatch.setattr(worker, "git", git)
    monkeypatch.setattr(worker, "_token", lambda: "")
    brief = {"mode": "fix", "branch": "b", "clone_url": "file:///x", "history": []}
    (tmp_path / "stuck").mkdir()
    (tmp_path / "done").mkdir()
    work, state = _sealed_stay(tmp_path / "stuck", "0", output)
    result = worker.push(brief, work, state)
    assert (result["outcome"], result["reason"]) == ("stuck", "needs a person")
    events[2] = {"type": "item.completed", "item": {"type": "agent_message", "text": "Done."}}
    output = "\n".join(json.dumps(event) for event in events)
    work, state = _sealed_stay(tmp_path / "done", "0", output)
    result = worker.push(brief, work, state)
    assert result["outcome"] == "failed" and "not pushed" in result["reason"]


def test_claude_init_model_unlisted_with_a_partial_usage_is_unreadable() -> None:
    """The init event names Sonnet, which `modelUsage` lists not; `usage` lacks its output
    count and matches no listed model: Sonnet's tokens are not all there, and Haiku's alone
    are not the stay's."""
    result = {
        "type": "result",
        "usage": {"input_tokens": 5, "cache_read_input_tokens": 11},
        "modelUsage": {"claude-haiku-4-5": {"inputTokens": 50, "outputTokens": 90}},
    }
    init = {"type": "system", "subtype": "init", "model": "claude-sonnet-4-5"}
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", json.dumps(init) + "\n" + json.dumps(result), 0)
    result["usage"] = {"cache_read_input_tokens": 11}  # cache counts alone: no better
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", json.dumps(init) + "\n" + json.dumps(result), 0)


def test_claude_init_model_unlisted_without_a_usage_object_is_unreadable() -> None:
    """The init event names Sonnet, which `modelUsage` lists not, and the result has no `usage`
    at all: Sonnet's tokens are not there, and Haiku's subtotal is not the stay's."""
    result = {
        "type": "result",
        "modelUsage": {"claude-haiku-4-5": {"inputTokens": 50, "outputTokens": 90}},
    }
    init = {"type": "system", "subtype": "init", "model": "claude-sonnet-4-5"}
    output = json.dumps(init) + "\n" + json.dumps(result)
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", output, 0)
    assert capture("claude", output, 0) is None
    # Haiku named by init: its counts are the stay's.
    init["model"] = "claude-haiku-4-5"
    parsed = ClaudeCodeParser().parse("claude", json.dumps(init) + "\n" + json.dumps(result), 0)
    assert parsed is not None and (parsed.input_tokens, parsed.output_tokens) == (50, 90)


def test_claude_sole_model_contradicting_a_cache_only_usage_is_unreadable() -> None:
    """The only model gives 3 cache reads; `usage` gives 11 and no input or output count: which
    is the stay's is not there."""
    result = {
        "type": "result",
        "usage": {"cache_read_input_tokens": 11},
        "modelUsage": {
            "claude-sonnet-4-5": {"inputTokens": 5, "outputTokens": 7, "cacheReadInputTokens": 3}
        },
    }
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", json.dumps(result), 0)
    result["usage"] = {"cache_read_input_tokens": 3}
    got = ClaudeCodeParser().parse("claude", json.dumps(result), 0)
    assert got is not None and got.cache_read_tokens == 3


@pytest.mark.parametrize("partial", [False, True])
def test_claude_init_models_input_count_contradicting_usage_is_unreadable(partial: bool) -> None:
    """The init event names Sonnet, whose 5 input tokens `usage`'s 9 contradict: which is the
    stay's is not there, never Sonnet's kept and `usage`'s dropped."""
    usage: dict[str, int] = {"input_tokens": 9, "output_tokens": 7}
    if partial:
        del usage["output_tokens"]
    result = {
        "type": "result",
        "usage": usage,
        "modelUsage": {
            "claude-sonnet-4-5": {"inputTokens": 5, "outputTokens": 7},
            "claude-haiku-4-5": {"inputTokens": 2, "outputTokens": 4},
        },
    }
    init = {"type": "system", "subtype": "init", "model": "claude-sonnet-4-5"}
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", json.dumps(init) + "\n" + json.dumps(result), 0)
    usage["input_tokens"] = 5  # Sonnet's own: read
    got = ClaudeCodeParser().parse("claude", json.dumps(init) + "\n" + json.dumps(result), 0)
    assert got is not None and got.input_tokens == 7


def test_codex_earlier_shape_completion_of_another_submission_is_unreadable() -> None:
    """Submission 0's task starts and is measured; the completion that follows is submission
    1's: submission 0's task never completed, its counts may be short."""
    total = {"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 2}
    lines = [
        {"id": "0", "msg": {"type": "task_started"}},
        {"id": "0", "msg": {"type": "token_count", "info": {"total_token_usage": total}}},
        {"id": "1", "msg": {"type": "task_complete"}},
    ]
    output = "\n".join(json.dumps(line) for line in lines)
    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", output, 0)
    got = CodexParser().parse("codex", output.replace('"id": "1"', '"id": "0"'), 0)
    assert got is not None and got.input_tokens == 10


def test_the_wall_time_ends_at_the_commands_exit_not_after_its_output_is_drained(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Draining the command's queued output and flushing ours take time after it exited: the
    exit's time, seen before them, ends its run."""
    real = worker.AttestedOutput.collect

    def slow(self: Any, child: Any, timeout: float | None = None) -> bytes:
        answer = real(self, child, timeout)
        time.sleep(1.0)  # draining and flushing, after the exit was seen
        return answer

    monkeypatch.setattr(worker.AttestedOutput, "collect", slow)
    exits: list[float] = []
    status, _ = worker._run(
        ["sh", "-c", "sleep 3 & exit 0"], "", tmp_path, dict(os.environ), None, 1.0, exits
    )
    ended = time.monotonic()
    assert status == "0" and len(exits) == 1 and ended - exits[0] >= 0.9


def test_codex_earlier_shape_count_of_another_submission_is_not_the_open_tasks() -> None:
    """Submission 0's task is open; the measured count is submission 1's: it measures that
    submission's turns, so submission 0's task gave no count of its own."""
    total = {"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 2}
    lines = [
        {"id": "0", "msg": {"type": "task_started"}},
        {"id": "1", "msg": {"type": "token_count", "info": {"total_token_usage": total}}},
        {"id": "0", "msg": {"type": "task_complete"}},
    ]
    output = "\n".join(json.dumps(line) for line in lines)
    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", output, 0)
    got = CodexParser().parse("codex", output.replace('"id": "1"', '"id": "0"'), 0)
    assert got is not None and got.input_tokens == 10


def test_codex_earlier_shape_completion_of_another_submission_gives_no_verdict(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Submission 0's task started; the terminal completion is submission 1's: its message is
    not the started task's answer, so no verdict, and a fix is not pushed past it."""
    approve = json.dumps({"verdict": "approve", "findings": []})
    lines = [
        {"id": "0", "msg": {"type": "task_started"}},
        {"id": "1", "msg": {"type": "task_complete", "last_agent_message": approve}},
    ]
    output = "\n".join(json.dumps(line) for line in lines)
    assert worker._answered(output) == ""
    assert worker._answered(output.replace('"id": "1"', '"id": "0"')) == approve
    only = json.dumps(lines[1])  # no task started at all
    assert worker._answered(only) == ""

    def git(*args: Any, **kwargs: Any) -> str:
        raise AssertionError("git reached: the fix would push")

    monkeypatch.setattr(worker, "git", git)
    monkeypatch.setattr(worker, "_token", lambda: "")
    work, state = _sealed_stay(tmp_path, "0", output)
    brief = {"mode": "fix", "branch": "b", "clone_url": "file:///x", "history": []}
    result = worker.push(brief, work, state)
    assert result["outcome"] == "failed"


def test_a_codex_error_item_ending_the_stream_hides_no_stuck_answer(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An `item.completed` error after the final `turn.completed` is a notice, as a top-level
    one is: the stuck answer before it is still the fix's, and git never runs."""
    stuck = json.dumps({"outcome": "stuck", "reason": "needs a person"})
    error = {"type": "item.completed", "item": {"type": "error", "message": "stream lagged"}}
    output = "\n".join(
        [
            json.dumps({"type": "thread.started", "thread_id": "t"}),
            json.dumps({"type": "turn.started"}),
            json.dumps(
                {"type": "item.completed", "item": {"type": "agent_message", "text": stuck}}
            ),
            json.dumps(
                {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 2}}
            ),
            json.dumps(error),
        ]
    )

    def git(*args: Any, **kwargs: Any) -> str:
        raise AssertionError("git reached: the fix would push")

    monkeypatch.setattr(worker, "git", git)
    monkeypatch.setattr(worker, "_token", lambda: "")
    work, state = _sealed_stay(tmp_path, "0", output)
    brief = {"mode": "fix", "branch": "b", "clone_url": "file:///x", "history": []}
    result = worker.push(brief, work, state)
    assert (result["outcome"], result["reason"]) == ("stuck", "needs a person")


@pytest.mark.parametrize("line", ["null", '"text"', "[1, 2]", "3"])
def test_stdout_ending_with_json_that_is_no_object_is_reported(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, line: str
) -> None:
    """A last line that is JSON but no object is no event: the answer is read as text, and
    a review it gives no verdict is a failed result, never a report push could not make."""
    monkeypatch.setattr(worker, "git", lambda *a, **k: "")
    monkeypatch.setattr(worker, "_token", lambda: "")
    assert worker._events(line, verdict=True) == [line]
    assert worker._answered(line) == line
    work, state = _sealed_stay(tmp_path, "0", line)
    brief = {"mode": "review", "branch": "b", "clone_url": "file:///x"}
    result = worker.push(brief, work, state)
    assert result["outcome"] == "failed"


def _legacy_fix_pushes_nothing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, output: str
) -> dict[str, Any]:
    def git(*args: Any, **kwargs: Any) -> str:
        raise AssertionError("git reached: the fix would push")

    monkeypatch.setattr(worker, "git", git)
    monkeypatch.setattr(worker, "_token", lambda: "")
    work, state = _sealed_stay(tmp_path, "0", output)
    brief = {"mode": "fix", "branch": "b", "clone_url": "file:///x", "history": []}
    return worker.push(brief, work, state)


def test_an_earlier_shape_count_after_task_complete_hides_no_stuck_answer(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A token count repeated after `task_complete` carries no answer: the completion's stuck
    line is still the fix's, and git never runs."""
    stuck = json.dumps({"outcome": "stuck", "reason": "needs a person"})
    total = {"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 2}
    count = {"id": "0", "msg": {"type": "token_count", "info": {"total_token_usage": total}}}
    lines = [
        {"id": "0", "msg": {"type": "task_started"}},
        count,
        {"id": "0", "msg": {"type": "task_complete", "last_agent_message": stuck}},
        count,
    ]
    output = "\n".join(json.dumps(line) for line in lines)
    assert worker._answered(output) == stuck
    result = _legacy_fix_pushes_nothing(tmp_path, monkeypatch, output)
    assert (result["outcome"], result["reason"]) == ("stuck", "needs a person")


def test_an_earlier_shape_stream_not_ending_with_its_completion_pushes_no_fix(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An earlier-shape stream whose last event is not its task's completion holds no answer
    of that task: it may have been the stuck one, so the fix is not pushed."""
    lines = [
        {"id": "0", "msg": {"type": "task_started"}},
        {"id": "0", "msg": {"type": "agent_message", "message": "working"}},
    ]
    output = "\n".join(json.dumps(line) for line in lines)
    assert _legacy_fix_pushes_nothing(tmp_path, monkeypatch, output)["outcome"] == "failed"


def test_an_earlier_shape_start_and_completion_naming_no_submission_give_no_verdict(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither the start nor the completion names its submission: nothing ties them, so the
    completion's message is no verdict, and a fix is not pushed past it."""
    approve = json.dumps({"verdict": "approve", "findings": []})
    lines = [
        {"msg": {"type": "task_started"}},
        {"msg": {"type": "task_complete", "last_agent_message": approve}},
    ]
    output = "\n".join(json.dumps(line) for line in lines)
    assert worker._answered(output) == ""
    assert _legacy_fix_pushes_nothing(tmp_path, monkeypatch, output)["outcome"] == "failed"


@pytest.mark.parametrize("trailer", ["codex: session ended", "null", '"text"', "[1, 2]"])
@pytest.mark.parametrize("shape", ["exec", "earlier"])
def test_a_line_that_is_no_event_ending_codex_stream_hides_no_stuck_answer(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, trailer: str, shape: str
) -> None:
    """A plain log line or JSON that is no object after Codex's events carries no answer: the
    stream's own stuck line is still the fix's, and git never runs."""
    stuck = json.dumps({"outcome": "stuck", "reason": "needs a person"})
    if shape == "exec":
        events: list[dict[str, Any]] = [
            {"type": "thread.started", "thread_id": "t"},
            {"type": "turn.started"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": stuck}},
            {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}},
        ]
    else:
        events = [
            {"id": "0", "msg": {"type": "task_started"}},
            {"id": "0", "msg": {"type": "task_complete", "last_agent_message": stuck}},
        ]
    output = "\n".join([*(json.dumps(event) for event in events), trailer])
    assert worker._events(output, verdict=False) == output.split("\n")[:-1]
    result = _legacy_fix_pushes_nothing(tmp_path, monkeypatch, output)
    assert (result["outcome"], result["reason"]) == ("stuck", "needs a person")


@pytest.mark.parametrize("ident", ["", 0, 1, True, ["0"], {"id": "0"}])
def test_an_earlier_shape_submission_id_that_is_no_non_empty_string_gives_no_verdict(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, ident: Any
) -> None:
    """An empty or non-string submission id names no submission, even when the start and the
    completion carry equal ones: the completion's message is no verdict, and no fix is
    pushed past it."""
    approve = json.dumps({"verdict": "approve", "findings": []})
    lines = [
        {"id": ident, "msg": {"type": "task_started"}},
        {"id": ident, "msg": {"type": "task_complete", "last_agent_message": approve}},
    ]
    output = "\n".join(json.dumps(line) for line in lines)
    assert worker._answered(output) == ""
    assert _legacy_fix_pushes_nothing(tmp_path, monkeypatch, output)["outcome"] == "failed"


@pytest.mark.parametrize("bad", ['""', "null", "1"])
def test_a_later_legacy_codex_task_naming_no_submission_is_unreadable(bad: str) -> None:
    """A second task whose start, count and completion all carry one empty, missing or
    non-string submission id: they compare equal, but nothing ties them to one submission, so
    the count is not placed as that task's own."""
    first = fixture("codex/token-count-earlier.jsonl")
    second = first.replace('"id":"0"', '"id":"1"').replace(
        '"input_tokens":30200', '"input_tokens":40200'
    )
    last = '"last_token_usage":{"input_tokens":12000,"cached_input_tokens":9000,"output_tokens":700'
    assert last in second  # the second task's one request: what its total moved
    second = second.replace(last, last.replace("12000", "10000").replace("9000", "0")[:-3] + "0")
    named = CodexParser().parse("codex", first + second, 0)
    assert named is not None and named.input_tokens == 40200 - 21000
    unnamed = second.replace('"id":"1",', "" if bad == "null" else f'"id":{bad},')
    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", first + unnamed, 0)


def test_a_price_table_version_or_date_past_the_label_limit_is_no_table() -> None:
    """Kept whole in a priced record: two versions differing past a cut never share a name."""
    text = TABLE_TEXT
    with pytest.raises(PriceTableError):
        parse_table(text.replace('"test-1"', '"' + "v" * 81 + '"'))
    with pytest.raises(PriceTableError):
        parse_table(text.replace('"2026-12-01"', '"' + "2" * 81 + '"'))
    version = "v" * 80
    table = parse_table(text.replace('"test-1"', f'"{version}"'))
    assert table.version == version


@pytest.mark.parametrize(
    "trailer",
    ["claude: session ended", "null", '"text"', "[1, 2]", '{"level": "info", "msg": "done"}'],
)
def test_a_line_that_is_no_event_after_claudes_result_hides_no_stuck_answer(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, trailer: str
) -> None:
    """A plain log line or JSON that is no object after Claude Code's result carries no
    answer: the result's stuck line is still the fix's, and git never runs."""
    stuck = json.dumps({"outcome": "stuck", "reason": "needs a person"})
    result = {"type": "result", "subtype": "success", "is_error": False, "result": stuck}
    output = "\n".join([json.dumps(result), trailer])
    assert worker._events(output, verdict=False) == output.split("\n")[:-1]
    assert worker._answered(output, verdict=False) == stuck
    got = _legacy_fix_pushes_nothing(tmp_path, monkeypatch, output)
    assert (got["outcome"], got["reason"]) == ("stuck", "needs a person")


@pytest.mark.parametrize("message", ["null", "absent", "1", '""', '" \\n"'])
def test_an_earlier_shape_completion_with_no_message_pushes_no_fix(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, message: str
) -> None:
    """The task's own completion gives no `last_agent_message` (null, missing, no string): a
    stuck answer seen earlier may be its answer, so nothing proves the fix may be pushed, and
    the completion gives no verdict."""
    stuck = json.dumps({"outcome": "stuck", "reason": "needs a person"})
    complete: dict[str, Any] = {"type": "task_complete"}
    if message != "absent":
        complete["last_agent_message"] = json.loads(message)
    lines = [
        {"id": "0", "msg": {"type": "task_started"}},
        {"id": "0", "msg": {"type": "agent_message", "message": stuck}},
        {"id": "0", "msg": complete},
    ]
    output = "\n".join(json.dumps(line) for line in lines)
    assert worker._answered(output) == ""
    assert _legacy_fix_pushes_nothing(tmp_path, monkeypatch, output)["outcome"] == "failed"


def test_claude_a_side_model_matching_a_partial_usage_is_no_unlisted_init_model() -> None:
    """The init event names Sonnet, which modelUsage lists not; `usage` lacks its output count
    and Haiku's input count happens to be `usage`'s: Sonnet's tokens are not all there, never
    Haiku recorded as the stay."""
    result = {
        "type": "result",
        "usage": {"input_tokens": 5, "cache_read_input_tokens": 11},
        "modelUsage": {"claude-haiku-4-5": {"inputTokens": 5, "outputTokens": 7}},
    }
    init = {"type": "system", "subtype": "init", "model": "claude-sonnet-4-5"}
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", json.dumps(init) + "\n" + json.dumps(result), 0)


@pytest.mark.parametrize("partial", [False, True])
def test_claude_the_only_model_named_by_init_contradicting_usage_is_unreadable(
    partial: bool,
) -> None:
    """The init event names the only model, so `usage` is its own: an input count that
    differs from `usage`'s leaves which is the stay's not there. Without the init event too:
    the only model is `usage`'s either way."""
    usage: dict[str, int] = {"input_tokens": 4, "cache_read_input_tokens": 11}
    if not partial:
        usage["output_tokens"] = 7
    result = {
        "type": "result",
        "usage": usage,
        "modelUsage": {"claude-sonnet-4-5": {"inputTokens": 5, "outputTokens": 7}},
    }
    init = {"type": "system", "subtype": "init", "model": "claude-sonnet-4-5"}
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", json.dumps(init) + "\n" + json.dumps(result), 0)
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", json.dumps(result), 0)
    usage["input_tokens"] = 5  # agreeing: read
    got = ClaudeCodeParser().parse("claude", json.dumps(init) + "\n" + json.dumps(result), 0)
    assert got is not None and (got.input_tokens, got.cache_read_tokens) == (5, 11)


def test_a_standalone_stuck_answer_after_claudes_result_is_the_fixs_answer(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fix's stuck line printed on its own after an earlier Claude result is the final
    answer: it is no log line to trim, so the fix is stuck and git never runs."""
    stuck = json.dumps({"outcome": "stuck", "reason": "needs a person"})
    result = {"type": "result", "subtype": "success", "is_error": False, "result": "done"}
    output = "\n".join([json.dumps(result), stuck])
    assert worker._events(output, verdict=False) == output.split("\n")
    assert worker._answered(output, verdict=False) == output
    got = _legacy_fix_pushes_nothing(tmp_path, monkeypatch, output)
    assert (got["outcome"], got["reason"]) == ("stuck", "needs a person")


@pytest.mark.parametrize("claude", [False, True])
@pytest.mark.parametrize(
    "trailer", ["cleanup: removed the scratch files", '{"level": "info", "msg": "done"}']
)
def test_a_line_after_a_standalone_stuck_answer_pushes_no_fix(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, claude: bool, trailer: str
) -> None:
    """A cleanup log after the fix's own stuck line carries no answer: the stuck line is still
    the last read, so the fix is stuck and git never runs."""
    stuck = json.dumps({"outcome": "stuck", "reason": "needs a person"})
    result = {"type": "result", "subtype": "success", "is_error": False, "result": "done"}
    lines = [json.dumps(result)] if claude else ["working on it"]
    output = "\n".join([*lines, stuck, trailer])
    assert worker._events(output, verdict=False) == output.split("\n")[:-1]
    assert worker._stuck(worker._answered(output, verdict=False)) == "needs a person"
    got = _legacy_fix_pushes_nothing(tmp_path, monkeypatch, output)
    assert (got["outcome"], got["reason"]) == ("stuck", "needs a person")


@pytest.mark.parametrize(
    "log",
    [
        {"outcome": "ok", "msg": "cleanup done"},
        {"outcome": "stuck", "reason": " "},
        {"verdict": "logged"},
    ],
)
def test_a_json_log_keyed_like_an_answer_hides_no_stuck_answer(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, log: dict[str, Any]
) -> None:
    """A JSON cleanup log with an `outcome` or `verdict` key that is no answer (its outcome
    `ok`, a stuck line saying nothing, a verdict no review gives) is a log line: the Claude
    result's stuck line before it is still the fix's, and git never runs."""
    stuck = json.dumps({"outcome": "stuck", "reason": "needs a person"})
    result = {"type": "result", "subtype": "success", "is_error": False, "result": stuck}
    output = "\n".join([json.dumps(result), json.dumps(log)])
    assert worker._events(output, verdict=False) == output.split("\n")[:-1]
    assert worker._answered(output, verdict=False) == stuck
    got = _legacy_fix_pushes_nothing(tmp_path, monkeypatch, output)
    assert (got["outcome"], got["reason"]) == ("stuck", "needs a person")


def test_a_line_after_a_standalone_verdict_leaves_no_verdict() -> None:
    """A review's verdict is its answer's last line: one with a line after it is not read."""
    approve = json.dumps({"verdict": "approve"})
    output = "\n".join([approve, "cleanup: done"])
    assert worker._events(output, verdict=True) == output.split("\n")
    with pytest.raises(worker.WorkerError):
        worker._verdict(worker._answered(output), "abc")


def test_a_standalone_verify_after_claudes_result_is_the_reviews_answer() -> None:
    """A verify round's verdict printed on its own after an earlier Claude result approving
    everything is the final answer: the finding it marks unfixed stays unfixed."""
    approve = json.dumps(
        {"verdict": "verify", "fixed": {"k": True}, "new": [], "evidence": ["ran it"]}
    )
    final = json.dumps(
        {"verdict": "verify", "fixed": {"k": False}, "new": [], "evidence": ["ran it"]}
    )
    result = {"type": "result", "subtype": "success", "is_error": False, "result": approve}
    output = "\n".join([json.dumps(result), final])
    assert worker._events(output, verdict=True) == output.split("\n")
    got = worker._verdict(worker._answered(output), "abc", ["k"])
    assert (got["outcome"], got["fixed"]) == ("findings", "0")


@pytest.mark.parametrize(
    "log", [{"verdict": "approve"}, {"verdict": "findings"}, {"verdict": "verify"}]
)
def test_a_review_shaped_log_hides_no_fixs_stuck_answer(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, log: dict[str, Any]
) -> None:
    """A fix's answer is a stuck line: a cleanup object shaped like a review's verdict after
    Claude's result is a log line, and the result's stuck line is still the fix's."""
    stuck = json.dumps({"outcome": "stuck", "reason": "needs a person"})
    result = {"type": "result", "subtype": "success", "is_error": False, "result": stuck}
    output = "\n".join([json.dumps(result), json.dumps(log)])
    assert worker._events(output, verdict=False) == output.split("\n")[:-1]
    assert worker._answered(output, verdict=False) == stuck
    got = _legacy_fix_pushes_nothing(tmp_path, monkeypatch, output)
    assert (got["outcome"], got["reason"]) == ("stuck", "needs a person")


@pytest.mark.parametrize("where", ["after", "before"])
def test_an_earlier_shape_lag_notice_leaves_the_completion_no_verdict(
    where: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex warned that it dropped events: the started task's own final completion may be
    among them, so the approval visible is no verdict, and a fix is not pushed past it (a
    stuck line seen is still the fix's answer)."""
    approve = json.dumps({"verdict": "approve", "findings": []})
    lag = {"id": "0", "msg": {"type": "error", "message": "event stream lagged; dropped 2"}}
    done = {"id": "0", "msg": {"type": "task_complete", "last_agent_message": approve}}
    lines: list[dict[str, Any]] = [{"id": "0", "msg": {"type": "task_started"}}]
    lines += [done, lag] if where == "after" else [lag, done]
    output = "\n".join(json.dumps(line) for line in lines)
    assert worker._answered(output) == ""
    unlagged = "\n".join(json.dumps(line) for line in lines if line is not lag)
    assert worker._answered(unlagged) == approve
    assert _legacy_fix_pushes_nothing(tmp_path, monkeypatch, output)["outcome"] == "failed"
    stuck = json.dumps({"outcome": "stuck", "reason": "needs a person"})
    output = output.replace(json.dumps(approve)[1:-1], json.dumps(stuck)[1:-1])
    assert worker._answered(output, verdict=False) == stuck
    (tmp_path / "s").mkdir()
    result = _legacy_fix_pushes_nothing(tmp_path / "s", monkeypatch, output)
    assert (result["outcome"], result["reason"]) == ("stuck", "needs a person")


def test_an_earlier_shape_count_covering_more_than_its_last_usage_with_writes_is_unreadable() -> (
    None
):
    """A count's total less the one before covers two requests, its `last_token_usage` one:
    the writes of the merged requests would be placed on their sum. Without writes, or with
    a last usage that is the whole interval, the stay is read."""

    def stream(writes: int, last_input: int) -> str:
        total = {"input_tokens": 250, "cached_input_tokens": 0,
                 "cache_write_input_tokens": writes, "output_tokens": 2}  # fmt: skip
        last = {**total, "input_tokens": last_input}
        info = {"total_token_usage": total, "last_token_usage": last}
        return _legacy(
            [
                {"id": "0", "msg": {"type": "task_started"}},
                {"id": "0", "msg": {"type": "token_count", "info": info}},
                {"id": "0", "msg": {"type": "task_complete", "last_agent_message": "done"}},
            ]
        )

    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", stream(110, 200), 0)
    got = CodexParser().parse("codex", stream(110, 250), 0)
    assert got is not None and got.cache_write_tokens == 110
    got = CodexParser().parse("codex", stream(0, 200), 0)
    assert got is not None and got.input_tokens == 250


def test_an_earlier_shape_last_usage_with_writes_its_total_lacks_is_unreadable() -> None:
    """A completed task whose running total moved with no cache writes, while the count's
    `last_token_usage` gives some: the two contradict each other, and which is the stay's
    is not there."""
    total = {"input_tokens": 250, "cached_input_tokens": 0, "output_tokens": 2}
    last = {**total, "cache_write_input_tokens": 110}
    info = {"total_token_usage": total, "last_token_usage": last}
    stream = [
        {"id": "0", "msg": {"type": "task_started"}},
        {"id": "0", "msg": {"type": "token_count", "info": info}},
        {"id": "0", "msg": {"type": "task_complete", "last_agent_message": "done"}},
    ]
    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", _legacy(stream), 0)


@pytest.mark.parametrize(
    "trailer",
    [
        {"type": "result", "level": "info", "msg": "cleanup done"},
        {"type": "result", "result": "ok"},
        {"level": "info", "msg": {"step": "cleanup", "type": "done"}},
        {"id": "0", "level": "info", "msg": {"type": "task_complete"}},
        {"msg": {"type": "cleanup_done"}},
        {"id": "7", "msg": {"type": ["not", "a", "name"]}},
    ],
)
def test_a_json_log_tagged_result_or_holding_a_msg_object_hides_no_stuck_answer(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, trailer: dict[str, Any]
) -> None:
    """A cleanup log tagged `type: result` without Claude's `subtype` and `is_error`, or one
    whose `msg` is an object beside fields of its own, is no Claude result nor Codex event:
    the stuck line of Claude's result before it is still the fix's, and git never runs."""
    stuck = json.dumps({"outcome": "stuck", "reason": "needs a person"})
    output = "\n".join([json.dumps({**RESULT, "result": stuck}), json.dumps(trailer)])
    assert worker._events(output, verdict=False) == output.split("\n")[:-1]
    assert worker._answered(output, verdict=False) == stuck
    got = _legacy_fix_pushes_nothing(tmp_path, monkeypatch, output)
    assert (got["outcome"], got["reason"]) == ("stuck", "needs a person")


def test_claudes_usage_is_read_from_its_result_not_a_log_tagged_result_after_it() -> None:
    result = {**RESULT, "usage": {"input_tokens": 5, "output_tokens": 7}}
    log = {"type": "result", "usage": {"input_tokens": 500, "output_tokens": 700}}
    got = ClaudeCodeParser().parse("claude", json.dumps(result) + "\n" + json.dumps(log), 0)
    assert got is not None and (got.input_tokens, got.output_tokens) == (5, 7)


def test_an_earlier_shape_error_item_saying_lagged_leaves_the_completion_no_verdict(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An `item.completed` error saying the stream lagged is a lag notice: the earlier-shape
    completion before it is no verdict, and a fix is not pushed past it."""
    approve = json.dumps({"verdict": "approve", "findings": []})
    lag = {"type": "item.completed", "item": {"type": "error", "message": "stream lagged"}}
    lines = [
        {"id": "0", "msg": {"type": "task_started"}},
        {"id": "0", "msg": {"type": "task_complete", "last_agent_message": approve}},
        lag,
    ]
    output = "\n".join(json.dumps(line) for line in lines)
    assert worker._answered(output) == ""
    assert _legacy_fix_pushes_nothing(tmp_path, monkeypatch, output)["outcome"] == "failed"


def test_an_earlier_shape_count_with_writes_and_no_last_usage_is_unreadable() -> None:
    """Nothing shows the interval of a count with cache writes is one request when it gives
    no `last_token_usage`: its writes cannot be placed request by request."""
    count = _legacy_total(1)
    del count["msg"]["info"]["last_token_usage"]
    stream = [{"id": "0", "msg": {"type": "task_started"}}, count]
    stream.append({"id": "0", "msg": {"type": "task_complete"}})
    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", _legacy(stream), 0)


def test_an_earlier_shape_task_repeating_the_last_total_gives_no_count_of_its_own() -> None:
    """A second task whose only count repeats the first task's total (its last usage too)
    measured nothing of its own: its turns are not there, the stay unreadable."""
    start = [{"id": str(n), "msg": {"type": "task_started"}} for n in range(2)]
    done = [{"id": str(n), "msg": {"type": "task_complete"}} for n in range(2)]
    stream = [start[0], _legacy_total(1), done[0], start[1], _legacy_total(1, "1"), done[1]]
    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", _legacy(stream), 0)
    within = [start[0], _legacy_total(1), _legacy_total(1), done[0]]
    assert CodexParser().parse("codex", _legacy(within), 0) is not None


def test_claude_no_model_matching_a_partial_usage_is_unreadable() -> None:
    """`usage` gives 40 input tokens and no output count; neither listed model has 40: the
    main model's tokens are in none of them, never their subtotal recorded as the stay's."""
    result = {
        **RESULT,
        "usage": {"input_tokens": 40},
        "modelUsage": {
            "claude-sonnet-4-5": {"inputTokens": 30, "outputTokens": 7},
            "claude-haiku-4-5": {"inputTokens": 5, "outputTokens": 2},
        },
    }
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", json.dumps(result), 0)


def test_claude_an_unlisted_init_model_beside_a_cost_only_side_model_is_unreadable() -> None:
    """The init event names Sonnet, which modelUsage lists not; Haiku is listed with a cost
    only: `usage` is Sonnet's, never recorded as Haiku's, and Haiku's tokens are not there."""
    result = {
        **RESULT,
        "usage": {"input_tokens": 5, "output_tokens": 7},
        "modelUsage": {"claude-haiku-4-5": {"costUSD": 0.01}},
    }
    init = {"type": "system", "subtype": "init", "model": "claude-sonnet-4-5"}
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", json.dumps(init) + "\n" + json.dumps(result), 0)


def test_a_log_naming_a_model_does_not_override_the_launchers_codex_model() -> None:
    """Codex's events name no model: a prelude log line with a `model` field is no session's,
    and the stay is priced at the launcher's choice."""
    earlier = fixture("codex/token-count-earlier.jsonl")
    log = json.dumps({"level": "info", "model": "gpt-4o-mini", "msg": "starting"})
    found = CodexParser().parse("codex", log + "\n" + earlier, 0)
    assert found is not None and found.model is None
    usage = capture("codex", log + "\n" + earlier, 0, model="gpt-5")
    assert usage is not None and usage == capture("codex", earlier, 0, model="gpt-5")
    assert usage["model"] == "gpt-5"


def test_a_later_claude_session_without_a_result_leaves_the_earlier_result_no_verdict() -> None:
    """A second Claude session started after the first one's result (its init, its messages)
    and never gave a result: the first result's approval is no verdict of the review's."""
    approve = '{"verdict":"approve","checked":["x"],"evidence":["pytest: ok"]}'
    first = json.dumps({**RESULT, "result": approve})
    init = {"type": "system", "subtype": "init", "session_id": "s2", "model": "m"}
    said = {"type": "assistant", "session_id": "s2", "message": {"content": []}}
    for later in ([init], [init, said]):
        output = "\n".join([first, *(json.dumps(event) for event in later)])
        assert worker._answered(output) == ""
        with pytest.raises(worker.WorkerError):
            worker._verdict(worker._answered(output), HEAD)
    assert worker._answered(first) == approve


def test_claude_results_of_two_sessions_or_a_session_after_the_result_are_unreadable() -> None:
    """One command relaying two completed sessions: the last result is short of the stay's
    by the first's tokens. So too a session started after the result that gave none."""
    result = json.dumps({**RESULT, "usage": {"input_tokens": 5, "output_tokens": 7}})
    assert ClaudeCodeParser().parse("claude", result, 0) is not None
    init = json.dumps({"type": "system", "subtype": "init", "session_id": "s2"})
    for output in (result + "\n" + result, result + "\n" + init):
        with pytest.raises(UsageUnreadable):
            ClaudeCodeParser().parse("claude", output, 0)


def test_an_earlier_shape_last_usage_past_its_total_without_writes_is_unreadable() -> None:
    """A count without cache writes whose last request used more input than the running
    total moved: the two contradict each other."""
    total = {"input_tokens": 250, "cached_input_tokens": 0, "output_tokens": 2}
    info = {"total_token_usage": total, "last_token_usage": {**total, "input_tokens": 300}}
    stream = [
        {"id": "0", "msg": {"type": "task_started"}},
        {"id": "0", "msg": {"type": "token_count", "info": info}},
        {"id": "0", "msg": {"type": "task_complete", "last_agent_message": "done"}},
    ]
    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", _legacy(stream), 0)


def test_an_earlier_shape_prelude_before_the_first_task_is_read() -> None:
    """Codex's `session_configured`, or a token count with no data, before submission 0's
    start holds no tokens: the stay's usage is still read."""
    stream = [{"id": "0", "msg": {"type": "task_started"}}, _legacy_total(1)]
    stream += [{"id": "0", "msg": {"type": "task_complete", "last_agent_message": "done"}}]
    want = CodexParser().parse("codex", _legacy(stream), 0)
    assert want is not None
    for prelude in (
        {"id": "", "msg": {"type": "session_configured", "model": "gpt-5"}},
        {"id": "", "msg": {"type": "token_count", "info": None}},
    ):
        got = CodexParser().parse("codex", _legacy([prelude, *stream]), 0)
        assert got is not None and dataclasses.replace(got, model=None) == want
    with pytest.raises(UsageUnreadable):  # a measured count before the first start: cut
        CodexParser().parse("codex", _legacy([_legacy_total(1, "0"), *stream]), 0)


def test_a_claude_result_of_an_earlier_session_interleaved_with_a_later_one_is_no_verdict() -> None:
    """Init s1, init s2, then s1's result: s2 began and gave no result, so s1's approval is no
    verdict, and the usage (s2's tokens in no result) is unreadable."""
    approve = '{"verdict":"approve","checked":["x"],"evidence":["pytest: ok"]}'
    inits = [{"type": "system", "subtype": "init", "session_id": s, "model": "m"} for s in "12"]
    result = {**RESULT, "session_id": "1", "result": approve,
              "usage": {"input_tokens": 5, "output_tokens": 7}}  # fmt: skip
    output = "\n".join(json.dumps(event) for event in [*inits, result])
    assert worker._answered(output) == ""
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", output, 0)
    own = "\n".join(json.dumps(event) for event in [inits[0], result])
    assert worker._answered(own) == approve
    assert ClaudeCodeParser().parse("claude", own, 0) is not None


def test_earlier_shape_codex_sessions_are_each_their_own_and_name_their_model() -> None:
    """A second `session_configured` starts a running total of its own: the stay is
    unreadable. The one session's configured model names the stay."""
    configured = {"id": "", "msg": {"type": "session_configured", "model": "gpt-5-codex"}}
    task = [{"id": "0", "msg": {"type": "task_started"}}, _legacy_total(1, "0"),
            {"id": "0", "msg": {"type": "task_complete"}}]  # fmt: skip
    parsed = CodexParser().parse("codex", _legacy([configured, *task]), 0)
    assert parsed is not None and parsed.model == "gpt-5-codex"
    unnamed = {"id": "", "msg": {"type": "session_configured"}}
    parsed = CodexParser().parse("codex", _legacy([unnamed, *task]), 0)
    assert parsed is not None and parsed.model is None
    for twice in ([configured, *task, configured, *task], [configured, configured, *task]):
        with pytest.raises(UsageUnreadable):
            CodexParser().parse("codex", _legacy(twice), 0)


def test_an_earlier_shape_completion_across_a_new_session_is_no_verdict() -> None:
    """Submission 0 started, then a `session_configured` began another session (its ids
    numbered afresh), then a completion for id 0: it ties to no task of its session, so its
    approval is no verdict and its stuck line is no fix's answer."""
    approve = '{"verdict":"approve","checked":["x"],"evidence":["pytest: ok"]}'
    configured = {"id": "", "msg": {"type": "session_configured", "model": "gpt-5"}}
    started = {"id": "0", "msg": {"type": "task_started"}}
    done = {"id": "0", "msg": {"type": "task_complete", "last_agent_message": approve}}
    crossed = _legacy([configured, started, configured, done])
    assert worker._answered(crossed) == ""
    assert worker._legacy_unfinished(crossed)
    assert worker._answered(_legacy([configured, started, done])) == approve


def test_a_later_claude_session_event_after_the_result_is_unreadable() -> None:
    """An assistant (or other) event naming another session after the result: that session
    went on and gave no result, so its tokens are in none and the usage is unreadable."""
    result = {**RESULT, "session_id": "s1", "usage": {"input_tokens": 5, "output_tokens": 7}}
    assert ClaudeCodeParser().parse("claude", json.dumps(result), 0) is not None
    said = {"type": "assistant", "session_id": "s2", "message": {"content": []}}
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", json.dumps(result) + "\n" + json.dumps(said), 0)
    # The result's own session going on after it (a resumed turn, more tokens) is no less short.
    own = {**said, "session_id": "s1", "message": {"usage": {"input_tokens": 9}}}
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", json.dumps(result) + "\n" + json.dumps(own), 0)


@pytest.mark.parametrize(
    "kind",
    ["tool_progress", "rate_limit_event", "prompt_suggestion", "auth_status", "autocompact_state"],
)
def test_a_claude_tool_or_rate_limit_event_of_another_session_is_a_session_boundary(
    kind: str,
) -> None:
    """A `tool_progress` or `rate_limit_event` naming another session is that session's event
    as a message is: before the result it leaves the result no verdict and the usage
    unreadable, after the result the review is no verdict and the usage unreadable."""
    approve = '{"verdict":"approve","checked":["x"],"evidence":["pytest: ok"]}'
    result = {**RESULT, "session_id": "s1", "result": approve,
              "usage": {"input_tokens": 5, "output_tokens": 7}}  # fmt: skip
    other = {"type": kind, "session_id": "s2"}
    for events in ([other, result], [result, other]):
        output = "\n".join(json.dumps(event) for event in events)
        assert worker._answered(output) == ""
        with pytest.raises(UsageUnreadable):
            ClaudeCodeParser().parse("claude", output, 0)
    own = "\n".join(json.dumps(event) for event in [{**other, "session_id": "s1"}, result])
    assert worker._answered(own) == approve
    assert ClaudeCodeParser().parse("claude", own, 0) is not None


def test_a_structured_log_whose_error_says_lagged_is_no_dropped_codex_event() -> None:
    """A JSON log line with a nested `error.message` saying a replica lagged is no Codex
    notice: a complete earlier-shape transcript is still read."""
    done = {"id": "0", "msg": {"type": "task_complete", "last_agent_message": "done"}}
    stream = [{"id": "0", "msg": {"type": "task_started"}}, _legacy_total(1, "0"), done]
    want = CodexParser().parse("codex", _legacy(stream), 0)
    assert want is not None
    log = {"level": "warn", "error": {"message": "read replica lagged by 3s"}}
    assert CodexParser().parse("codex", _legacy([log, *stream]), 0) == want


@pytest.mark.parametrize("where", ["msg", "top"])
def test_a_notice_whose_nested_error_says_lagged_leaves_the_completion_no_verdict(
    where: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Codex notice saying its stream lagged in its nested `error.message` is a lag notice
    as one saying it in its `message`: the earlier-shape approval before it is no verdict."""
    approve = json.dumps({"verdict": "approve", "findings": []})
    notice = {"type": "error", "error": {"message": "event stream lagged; dropped 2"}}
    lag = {"id": "0", "msg": notice} if where == "msg" else notice
    lines = [
        {"id": "0", "msg": {"type": "task_started"}},
        {"id": "0", "msg": {"type": "task_complete", "last_agent_message": approve}},
        lag,
    ]
    output = "\n".join(json.dumps(line) for line in lines)
    assert worker._answered(output) == ""
    assert _legacy_fix_pushes_nothing(tmp_path, monkeypatch, output)["outcome"] == "failed"


def test_a_structured_log_whose_error_item_says_lagged_is_no_dropped_codex_event() -> None:
    """A JSON log line whose own `item` of type error says a replica lagged is no Codex error
    item: a complete earlier-shape transcript is still read."""
    done = {"id": "0", "msg": {"type": "task_complete", "last_agent_message": "done"}}
    stream = [{"id": "0", "msg": {"type": "task_started"}}, _legacy_total(1, "0"), done]
    want = CodexParser().parse("codex", _legacy(stream), 0)
    assert want is not None
    log = {"level": "warn", "item": {"type": "error", "message": "read replica lagged by 3s"}}
    assert CodexParser().parse("codex", _legacy([log, *stream]), 0) == want


def test_an_older_claude_session_result_repeated_after_a_later_one_is_no_verdict() -> None:
    """Init s2, s2's result, then s1's result repeated: the older session's approval is no
    final answer of the stay, so no verdict is read from it."""
    approve = '{"verdict":"approve","checked":["x"],"evidence":["pytest: ok"]}'
    init = {"type": "system", "subtype": "init", "session_id": "s2", "model": "m"}
    later = {**RESULT, "session_id": "s2", "result": '{"verdict":"findings"}'}
    replayed = {**RESULT, "session_id": "s1", "result": approve}
    for events in ([init, later, replayed], [later, replayed]):
        output = "\n".join(json.dumps(event) for event in events)
        assert worker._answered(output) == ""
    own = {**replayed, "session_id": "s2"}
    output = "\n".join(json.dumps(event) for event in [init, own])
    assert worker._answered(output) == approve


@pytest.mark.parametrize(
    "kind", ["rate_limit_event", "prompt_suggestion", "auth_status", "autocompact_state"]
)
def test_the_result_sessions_own_telemetry_after_it_hides_no_verdict(kind: str) -> None:
    """A rate-limit notice (or other telemetry) of the result's own session after it carries
    no answer: the result is still the review's verdict and the usage is read."""
    approve = '{"verdict":"approve","checked":["x"],"evidence":["pytest: ok"]}'
    result = {**RESULT, "session_id": "s1", "result": approve,
              "usage": {"input_tokens": 5, "output_tokens": 7}}  # fmt: skip
    own = {"type": kind, "session_id": "s1"}
    output = "\n".join(json.dumps(event) for event in [result, own])
    assert worker._answered(output) == approve
    assert ClaudeCodeParser().parse("claude", output, 0) is not None
    said = {"type": "assistant", "session_id": "s1", "message": {"content": []}}
    output = "\n".join(json.dumps(event) for event in [result, said])
    assert worker._answered(output) == ""  # the session went on: its result is not final


@pytest.mark.parametrize(
    "notice",
    [
        {"id": "0", "msg": {"type": "error", "error": {"message": "event stream lagged"}}},
        {"type": "item.completed",
         "item": {"type": "error", "error": {"message": "event stream lagged"}}},
    ],
)  # fmt: skip
def test_a_codex_notice_whose_nested_error_says_lagged_makes_the_usage_unreadable(
    notice: dict[str, Any],
) -> None:
    """A legacy notice or an error item saying its stream lagged in its nested `error.message`
    is a lag notice as one saying it in its `message`: the usage is unreadable."""
    done = {"id": "0", "msg": {"type": "task_complete", "last_agent_message": "done"}}
    stream = [{"id": "0", "msg": {"type": "task_started"}}, _legacy_total(1, "0"), done]
    assert CodexParser().parse("codex", _legacy(stream), 0) is not None
    with pytest.raises(UsageUnreadable, match="dropped"):
        CodexParser().parse("codex", _legacy([stream[0], notice, *stream[1:]]), 0)


@pytest.mark.parametrize(
    "log",
    [
        {"level": "info", "item": {"type": "job_reroute", "queue": "backup"}},
        {"type": "job_reroute", "queue": "backup"},
    ],
)
def test_a_log_with_a_reroute_type_is_no_codex_reroute(log: dict[str, Any]) -> None:
    """A structured log whose own `type`, or its nested item's, names a reroute is not Codex
    moving the session to another model: the stay's usage is still read."""
    lines = fixture("codex/token-count-earlier.jsonl").rstrip("\n").split("\n")
    plain = CodexParser().parse("codex", "\n".join(lines), 0)
    output = "\n".join([json.dumps(log), *lines])
    assert CodexParser().parse("codex", output, 0) == plain is not None


def test_claude_sessions_each_started_and_ended_in_order_give_the_last_ones_verdict() -> None:
    """Init s1, s1's result, init s2, s2's result: each session started and gave its result in
    order, so the last result is the review's verdict. A replayed result (an earlier `uuid`), or
    a resumed session's result naming no `uuid` of its own, is still none."""
    approve = '{"verdict":"approve","checked":["x"],"evidence":["pytest: ok"]}'
    init = {"type": "system", "subtype": "init", "model": "m"}
    first = {**RESULT, "session_id": "s1", "uuid": "a", "result": '{"verdict":"findings"}'}
    last = {**RESULT, "session_id": "s2", "uuid": "b", "result": approve}
    events = [{**init, "session_id": "s1"}, first, {**init, "session_id": "s2"}, last]
    output = "\n".join(json.dumps(event) for event in events)
    assert worker._answered(output) == approve
    rate = {"type": "rate_limit_event", "session_id": "s1"}  # s1's telemetry: still s1's
    output = "\n".join(json.dumps(event) for event in [*events[:2], rate, *events[2:]])
    assert worker._answered(output) == approve
    resumed = {**init, "session_id": "s1"}
    replay = [events[0], {**first, "result": approve}, resumed, {**first, "result": approve}]
    assert worker._answered("\n".join(json.dumps(event) for event in replay)) == ""
    unnamed = {key: value for key, value in first.items() if key != "uuid"}
    again = [events[0], unnamed, resumed, {**unnamed, "result": approve}]
    assert worker._answered("\n".join(json.dumps(event) for event in again)) == ""
    fresh = [events[0], first, resumed, {**first, "uuid": "c", "result": approve}]
    assert worker._answered("\n".join(json.dumps(event) for event in fresh)) == approve


def test_a_result_shaped_cleanup_status_without_a_result_hides_no_stuck_answer() -> None:
    """A cleanup object tagged `type: result`, `subtype: success`, `is_error: false` with no
    `result` text is no Claude result: the stuck answer before it is still the fix's."""
    stuck = json.dumps({**RESULT, "result": '{"outcome":"stuck","reason":"why"}'})
    output = stuck + "\n" + json.dumps(RESULT)
    assert worker._stuck(worker._answered(output, verdict=False)) == "why"


@pytest.mark.parametrize("kind", ["item.started", "item.updated", "item.completed"])
def test_a_codex_lag_error_item_at_any_stage_leaves_a_legacy_completion_no_verdict(
    kind: str,
) -> None:
    """An error item saying the stream lagged, whether started, updated or completed, says
    events were dropped: the earlier-shape completion is no verdict."""
    lag = {"type": kind, "item": {"type": "error", "message": "event stream lagged"}}
    assert worker._lagged(json.dumps(lag))
    log = {"type": kind, "item": {"type": "agent_message", "text": "lagged"}}
    assert not worker._lagged(json.dumps(log))


def test_a_clipped_answer_gives_no_usage_and_its_mark_is_sealed(tmp_path: pathlib.Path) -> None:
    """An answer clipped to its end may have lost an earlier session's result: no usage is
    read from it. The mark is sealed with the answer: dropping it is no seal."""
    output = fixture("codex/token-count-earlier.jsonl")
    work, state = _sealed_stay(tmp_path, "1", output)
    key = "k" * 64
    digest = worker._digest(key, "1", output, "1.5", True)
    sealed = {"status": "1", "answer": output, "seconds": "1.5", "digest": digest}
    (work / worker.SENTINEL).write_text(json.dumps({**sealed, "clipped": True}))
    brief = {"mode": "build", "branch": "b", "clone_url": "file:///x", "provider": "codex"}
    result = worker.push(brief, work, state)
    assert result["outcome"] == worker.FAILED and "usage" not in result
    (work / worker.SENTINEL).write_text(json.dumps(sealed))
    with pytest.raises(worker.WorkerError):
        worker._sealed(work, key)


def test_a_clipped_claude_review_gives_no_verdict(tmp_path: pathlib.Path) -> None:
    """An answer clipped to its end may have lost the first copy of a Claude result: its replay
    left in the answer is not proven the review's own, so it gives no verdict."""
    approve = '{"verdict":"approve","checked":["x"],"evidence":["pytest: ok"]}'
    replay = json.dumps({**RESULT, "session_id": "s1", "uuid": "a", "result": approve})
    assert worker._answered(replay) == approve
    assert worker._answered(replay, clipped=True) == ""


def test_a_claude_tool_use_summary_of_another_session_is_a_session_boundary() -> None:
    """A `tool_use_summary` naming a newer session is that session's event: after the result
    the review is no verdict and the usage unreadable; one of the result's own session before
    it changes neither."""
    approve = '{"verdict":"approve","checked":["x"],"evidence":["pytest: ok"]}'
    result = {**RESULT, "session_id": "s1", "result": approve,
              "usage": {"input_tokens": 5, "output_tokens": 7}}  # fmt: skip
    other = {"type": "tool_use_summary", "session_id": "s2", "summary": "ran tests"}
    for events in ([other, result], [result, other]):
        output = "\n".join(json.dumps(event) for event in events)
        assert worker._answered(output) == ""
        with pytest.raises(UsageUnreadable):
            ClaudeCodeParser().parse("claude", output, 0)
    own = "\n".join(json.dumps(event) for event in [{**other, "session_id": "s1"}, result])
    assert worker._answered(own) == approve
    assert ClaudeCodeParser().parse("claude", own, 0) is not None


def test_a_result_shaped_cleanup_status_after_the_result_keeps_its_usage() -> None:
    """A cleanup status tagged `type: result`, `subtype: success` with no `result` text is no
    second session: the result's usage before it is still read."""
    result = {**RESULT, "session_id": "s1", "result": "done",
              "usage": {"input_tokens": 5, "output_tokens": 7}}  # fmt: skip
    plain = ClaudeCodeParser().parse("claude", json.dumps(result), 0)
    output = json.dumps(result) + "\n" + json.dumps(RESULT)
    assert ClaudeCodeParser().parse("claude", output, 0) == plain is not None


def test_a_fix_with_a_later_claude_session_and_no_result_is_not_pushed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A zero-exit fix whose output ends with a later Claude session that gave no result never
    reaches git: that session's answer, a stuck one maybe, is not there."""

    def git(*args: Any, **kwargs: Any) -> str:
        raise worker.WorkerError("git reached")

    monkeypatch.setattr(worker, "git", git)
    monkeypatch.setattr(worker, "_token", lambda: "")
    result = json.dumps({**RESULT, "session_id": "s1", "result": "done"})
    later = json.dumps({"type": "system", "subtype": "init", "session_id": "s2", "model": "m"})
    brief = {"mode": "fix", "branch": "b", "clone_url": "file:///x", "history": []}
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    work, state = _sealed_stay(tmp_path / "a", "0", result + "\n" + later)
    reason = worker.push(brief, work, state)["reason"]
    assert reason.startswith("WorkerError:") and "git reached" not in reason
    rate = json.dumps({"type": "rate_limit_event", "session_id": "s1"})  # s1's own telemetry
    work, state = _sealed_stay(tmp_path / "b", "0", result + "\n" + rate)
    assert worker.push(brief, work, state)["reason"] == "WorkerError: git reached"


def test_claudes_startup_error_placeholder_records_no_usage() -> None:
    """An error result whose usage is all zeros, with no model listed and no cost, is the
    CLI's startup-error placeholder: it measured nothing, so no usage is recorded, not zeros."""
    zeros = {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 0,
             "cache_read_input_tokens": 0}  # fmt: skip
    failed = {"type": "result", "subtype": "success", "is_error": True, "result": "Invalid API key",
              "total_cost_usd": 0, "usage": zeros, "modelUsage": {}}  # fmt: skip
    assert ClaudeCodeParser().parse("claude", json.dumps(failed), 1) is None
    measured = {**failed, "usage": {**zeros, "input_tokens": 3}}
    assert ClaudeCodeParser().parse("claude", json.dumps(measured), 1) is not None


def test_a_clipped_earlier_shape_codex_answer_gives_no_verdict_and_pushes_no_fix() -> None:
    """An earlier-shape Codex output clipped to its end may have lost the notice that its stream
    lagged: its visible completion gives no verdict, and a fix with no stuck line seen in it is
    not pushed."""
    approve = '{"verdict":"approve","checked":["x"],"evidence":["pytest: ok"]}'
    started = {"id": "0", "msg": {"type": "task_started"}}
    done = {"id": "0", "msg": {"type": "task_complete", "last_agent_message": approve}}
    output = _legacy([started, done])
    assert worker._answered(output) == approve
    assert worker._answered(output, clipped=True) == ""
    assert not worker._legacy_unfinished(output)
    assert worker._legacy_unfinished(output, clipped=True)


def _fix_push(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, output: str) -> str:
    def git(*args: Any, **kwargs: Any) -> str:
        raise worker.WorkerError("git reached")

    monkeypatch.setattr(worker, "git", git)
    monkeypatch.setattr(worker, "_token", lambda: "")
    work, state = _sealed_stay(tmp_path, "0", output)
    brief = {"mode": "fix", "branch": "b", "clone_url": "file:///x", "history": []}
    return str(worker.push(brief, work, state)["reason"])


def test_a_fix_ending_in_an_interleaved_claude_result_is_not_pushed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Init s1, init s2, then s1's result: s2 gave no result, its answer a stuck one maybe, so
    the fix never reaches git; s1's own result alone does."""
    inits = [{"type": "system", "subtype": "init", "session_id": s, "model": "m"} for s in "12"]
    result = {**RESULT, "session_id": "1", "result": "done"}
    output = "\n".join(json.dumps(event) for event in [*inits, result])
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    reason = _fix_push(tmp_path / "a", monkeypatch, output)
    assert reason.startswith("WorkerError:") and "git reached" not in reason
    own = "\n".join(json.dumps(event) for event in [inits[0], result])
    assert _fix_push(tmp_path / "b", monkeypatch, own) == "WorkerError: git reached"


def test_a_fix_ending_in_a_claude_error_result_is_not_pushed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A zero-exit fix whose Claude result is an error one (`is_error`, or an `error_` subtype)
    never reaches git: a stuck answer seen before it is not overridden by it."""
    stuck = json.dumps({"outcome": "stuck", "reason": "needs a person"})
    for index, failed in enumerate(
        [
            {**RESULT, "is_error": True, "result": "done"},
            {"type": "result", "subtype": "error_max_turns", "is_error": False},
        ]
    ):
        (tmp_path / str(index)).mkdir()
        reason = _fix_push(tmp_path / str(index), monkeypatch, stuck + "\n" + json.dumps(failed))
        assert reason.startswith("WorkerError:") and "git reached" not in reason


def test_a_fix_ending_in_a_blank_claude_result_is_not_pushed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A zero-exit fix whose Claude success result is blank (empty or whitespace-only) never
    reaches git: it says nothing, so a standalone stuck answer before it is not superseded."""
    stuck = json.dumps({"outcome": "stuck", "reason": "needs a person"})
    for index, said in enumerate(["", "  \n\t "]):
        (tmp_path / str(index)).mkdir()
        blank = json.dumps({**RESULT, "result": said})
        reason = _fix_push(tmp_path / str(index), monkeypatch, stuck + "\n" + blank)
        assert reason.startswith("WorkerError:") and "git reached" not in reason
    (tmp_path / "done").mkdir()
    done = json.dumps({**RESULT, "result": "done"})
    assert _fix_push(tmp_path / "done", monkeypatch, stuck + "\n" + done) == (
        "WorkerError: git reached"
    )


def test_a_codex_error_item_started_or_updated_hides_no_stuck_answer() -> None:
    """An error item on `item.started` or `item.updated` after the final turn completed carries
    no answer: the turn's stuck line is still the fix's."""
    stuck = '{"outcome":"stuck","reason":"needs a person"}'
    turn = [
        {"type": "thread.started", "thread_id": "t"},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": stuck}},
        {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}},
    ]
    for kind in ("item.started", "item.updated"):
        error = {"type": kind, "item": {"type": "error", "message": "stream lagged"}}
        output = "\n".join(json.dumps(event) for event in [*turn, error])
        assert worker._stuck(worker._answered(output, verdict=False)) == "needs a person"


def test_a_fix_with_a_verdict_keyed_log_after_a_later_claude_session_is_not_pushed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cleanup log with a `verdict` key after a later Claude session that gave no result is a
    log line in a fix's output: it hides not that session, so the fix never reaches git."""

    def git(*args: Any, **kwargs: Any) -> str:
        raise worker.WorkerError("git reached")

    monkeypatch.setattr(worker, "git", git)
    monkeypatch.setattr(worker, "_token", lambda: "")
    result = json.dumps({**RESULT, "session_id": "s1", "result": "done"})
    later = json.dumps({"type": "system", "subtype": "init", "session_id": "s2", "model": "m"})
    log = json.dumps({"verdict": "approve", "msg": "cleanup"})
    assert worker._claude_unfinished("\n".join([result, later, log]))
    brief = {"mode": "fix", "branch": "b", "clone_url": "file:///x", "history": []}
    work, state = _sealed_stay(tmp_path, "0", "\n".join([result, later, log]))
    reason = worker.push(brief, work, state)["reason"]
    assert reason.startswith("WorkerError:") and "git reached" not in reason


def test_an_earlier_shape_repeated_total_with_another_last_usage_is_unreadable() -> None:
    """A count repeating the running total while its last usage is not the count's before is
    no repeat: the request it measured is in no total, so the stay is unreadable."""
    start = {"id": "0", "msg": {"type": "task_started"}}
    done = {"id": "0", "msg": {"type": "task_complete"}}
    other = _legacy_total(1)
    other["msg"]["info"]["last_token_usage"] = {**ONE_REQUEST, "output_tokens": 9}
    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", _legacy([start, _legacy_total(1), other, done]), 0)
    same = [start, _legacy_total(1), _legacy_total(1), done]
    assert CodexParser().parse("codex", _legacy(same), 0) is not None


def test_an_earlier_shape_repeated_total_outside_a_task_with_another_last_usage_is_unreadable() -> (
    None
):
    """A count after the task completed repeating its total with another last usage is no
    repeat outside a task either: the request it measured is in no total, unreadable."""
    start = {"id": "0", "msg": {"type": "task_started"}}
    done = {"id": "0", "msg": {"type": "task_complete"}}
    other = _legacy_total(1)
    other["msg"]["info"]["last_token_usage"] = {**ONE_REQUEST, "output_tokens": 9}
    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", _legacy([start, _legacy_total(1), done, other]), 0)
    same = [start, _legacy_total(1), done, _legacy_total(1)]
    assert CodexParser().parse("codex", _legacy(same), 0) is not None


def test_claude_an_undated_init_alias_of_two_dated_models_is_the_one_usage_counts() -> None:
    """Two dated models listed share the init event's undated alias: the one whose counts are
    `usage`'s is the init model, counted once; not the alias as a further model."""
    init = {"type": "system", "subtype": "init", "model": "claude-sonnet-4-5"}
    model_usage = {
        "claude-sonnet-4-5-20250929": {"inputTokens": 5, "outputTokens": 70},
        "claude-sonnet-4-5-20251120": {"inputTokens": 3, "outputTokens": 2},
    }
    result = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "usage": {"input_tokens": 5, "output_tokens": 70},
        "modelUsage": model_usage,
    }
    output = json.dumps(init) + "\n" + json.dumps(result)
    got = ClaudeCodeParser().parse("claude", output, 0)
    assert got is not None and got.model == "claude-sonnet-4-5-20250929"
    assert (got.input_tokens, got.output_tokens) == (8, 72)
    assert sorted(m.model for m in got.by_model) == [
        "claude-sonnet-4-5-20250929",
        "claude-sonnet-4-5-20251120",
    ]
    model_usage["claude-sonnet-4-5-20251120"] = {"inputTokens": 5, "outputTokens": 70}
    output = json.dumps(init) + "\n" + json.dumps(result)
    with pytest.raises(UsageUnreadable):
        ClaudeCodeParser().parse("claude", output, 0)


def test_a_resumed_claude_result_with_a_blank_uuid_gives_no_verdict() -> None:
    """A resumed session's result whose `uuid` is empty or blank names no result of its own:
    nothing tells it from a replay, so it gives no verdict."""
    approve = '{"verdict":"approve","checked":["x"],"evidence":["pytest: ok"]}'
    init = {"type": "system", "subtype": "init", "model": "m", "session_id": "s1"}
    first = {**RESULT, "session_id": "s1", "uuid": "a", "result": '{"verdict":"findings"}'}
    for blank in ("", "   "):
        again = [init, first, init, {**first, "uuid": blank, "result": approve}]
        assert worker._answered("\n".join(json.dumps(event) for event in again)) == ""
        unnamed = [
            init,
            {**first, "uuid": blank},
            init,
            {**first, "uuid": blank, "result": approve},
        ]
        assert worker._answered("\n".join(json.dumps(event) for event in unnamed)) == ""


def test_an_earlier_shape_completion_after_shutdown_is_no_verdict() -> None:
    """Submission 0 started, the session shut down, then a completion for id 0: it is no
    answer of the started task, so its approval is no verdict and its stuck line no answer."""
    approve = '{"verdict":"approve","checked":["x"],"evidence":["pytest: ok"]}'
    started = {"id": "0", "msg": {"type": "task_started"}}
    shutdown = {"id": "", "msg": {"type": "shutdown_complete"}}
    done = {"id": "0", "msg": {"type": "task_complete", "last_agent_message": approve}}
    crossed = _legacy([started, shutdown, done])
    assert worker._answered(crossed) == ""
    assert worker._legacy_unfinished(crossed)
    assert worker._answered(_legacy([started, done, shutdown])) == approve


def test_claude_a_dated_model_lacking_a_count_usage_gives_is_the_init_alias() -> None:
    """Two dated models share the init event's alias; the one whose output count is
    `usage`'s lacks an input count, which `usage` gives: it is the init model, not refused."""
    init = {"type": "system", "subtype": "init", "model": "claude-sonnet-4-5"}
    result = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "usage": {"input_tokens": 5, "output_tokens": 70},
        "modelUsage": {
            "claude-sonnet-4-5-20250929": {"outputTokens": 70},
            "claude-sonnet-4-5-20251120": {"inputTokens": 3, "outputTokens": 2},
        },
    }
    got = ClaudeCodeParser().parse("claude", json.dumps(init) + "\n" + json.dumps(result), 0)
    assert got is not None and got.model == "claude-sonnet-4-5-20250929"


def test_a_multi_model_record_dates_its_price_by_the_main_models_entry() -> None:
    """Models priced by entries of different dates: `price_as_of` is the main model's entry's,
    never a side model's, and each model's entry date is kept."""
    entry = (
        '[[price]]\nprovider = "anthropic"\nmodel = "{model}"\ninput = 1\noutput = 0\n'
        'cache_read = 0\ncache_write = 0\ncurrency = "USD"\nas_of = "{date}"\nsource = "s"\n'
    )
    table = parse_table(
        'version = "v"\n'
        + entry.format(model="side", date="2026-01-01")
        + entry.format(model="main", date="2026-12-01")
    )
    shares = (ModelTokens("side", 1, 0, 0, 0), ModelTokens("main", 2, 0, 0, 0))
    usage = record(parsed(model="main", input_tokens=3, by_model=shares), table)
    assert usage["price_as_of"] == "2026-12-01"
    assert usage["price_as_of_by_model"] == [
        {"model": "side", "as_of": "2026-01-01"},
        {"model": "main", "as_of": "2026-12-01"},
    ]


def test_an_earlier_shape_shutdown_before_the_completion_records_no_usage() -> None:
    """`shutdown_complete` before the task's `task_complete`: the session ended with its task
    open, so the completion after it is no task of that session's and no usage is recorded."""
    lines = fixture("codex/token-count-earlier.jsonl").rstrip("\n").split("\n")
    shutdown = json.dumps({"id": "", "msg": {"type": "shutdown_complete"}})
    crossed = "\n".join([*lines[:-1], shutdown, lines[-1]])
    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", crossed, 0)
    assert capture("codex", crossed, 0, model="gpt-5-codex") is None
    # After the completion it ends the session and changes nothing.
    ended = "\n".join([*lines, shutdown])
    got = CodexParser().parse("codex", ended, 0)
    assert got is not None and got.output_tokens == 1900
    # A task started after the session shut down is no task of that session's.
    again = "\n".join([*lines, shutdown, lines[0]])
    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", again, 0)


def test_price_dates_of_models_sharing_a_cut_name_are_each_kept() -> None:
    """Two priced models whose names share their first 80 characters, by entries of different
    dates: each date is kept, neither overwriting the other's."""
    stem = "m" * 90
    entry = (
        '[[price]]\nprovider = "anthropic"\nmodel = "{model}"\ninput = 1\noutput = 0\n'
        'cache_read = 0\ncache_write = 0\ncurrency = "USD"\nas_of = "{date}"\nsource = "s"\n'
    )
    table = parse_table(
        'version = "v"\n'
        + entry.format(model=stem + "a", date="2026-01-01")
        + entry.format(model=stem + "b", date="2026-12-01")
    )
    shares = (ModelTokens(stem + "a", 1, 0, 0, 0), ModelTokens(stem + "b", 2, 0, 0, 0))
    usage = record(parsed(model=stem + "b", input_tokens=3, by_model=shares), table)
    assert usage["price_as_of"] == "2026-12-01"
    rows = usage["price_as_of_by_model"]
    assert [(row["model"], row["as_of"]) for row in rows] == [
        (stem[:80], "2026-01-01"),
        (stem[:80], "2026-12-01"),
    ]
    # Each cut name carries its whole name's digest: the two rows' models are told apart.
    assert [row["model_sha256"] for row in rows] == [
        hashlib.sha256((stem + tail).encode()).hexdigest() for tail in ("a", "b")
    ]


def test_claude_a_cache_only_dated_model_is_the_init_alias_usage_counts() -> None:
    """Two dated models share the init alias; one gives only a cache count `usage` omits, the
    other counts `usage` contradicts: the cache-only one, whose input and output counts
    `usage` gives, is the init model, its usage recorded."""
    init = {"type": "system", "subtype": "init", "model": "claude-sonnet-4-5"}
    result = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": "done",
        "usage": {"input_tokens": 10, "output_tokens": 5},
        "modelUsage": {
            "claude-sonnet-4-5-20250929": {"cacheReadInputTokens": 7},
            "claude-sonnet-4-5-20240101": {"inputTokens": 99, "outputTokens": 1},
        },
    }
    out = "\n".join(json.dumps(event) for event in (init, result))
    got = ClaudeCodeParser().parse("claude", out, 0)
    assert got is not None and got.model == "claude-sonnet-4-5-20250929"


def test_a_log_with_a_nonstring_type_is_no_event() -> None:
    """A log line whose `type` is an array or object is no event: reading it raises nothing."""
    for kind in ([1], {"a": 1}):
        line = {"type": kind, "item": {"type": "error", "message": "lagged"}}
        assert not worker._exec_event(line) and not worker._codex_event(line)
        assert not worker._lagged(json.dumps(line))


def test_an_item_prefixed_log_is_no_codex_notice() -> None:
    """A log typed `item.saved` holding an error item saying its replica lagged, or a reroute
    item, is no Codex notice: the usage is kept, the answer not failed."""
    log = {"type": "item.saved", "item": {"type": "error", "message": "replica lagged"}}
    assert not worker._lagged(json.dumps(log))
    assert codex._notices(log) == []
    assert not codex._lagged([log])
    assert not codex._rerouted([{"type": "item.saved", "item": {"type": "job_reroute"}}])


def test_claude_a_cost_only_dated_model_is_the_init_alias_usage_counts() -> None:
    """Two dated models share the init alias; one gives only a cost, the other counts `usage`
    contradicts: the cost-only one, whose counts `usage` gives whole, is the init model."""
    init = {"type": "system", "subtype": "init", "model": "claude-sonnet-4-5"}
    result = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "usage": {"input_tokens": 5, "output_tokens": 70},
        "modelUsage": {
            "claude-sonnet-4-5-20250929": {"costUSD": 0.1},
            "claude-sonnet-4-5-20251120": {"inputTokens": 3, "outputTokens": 2},
        },
    }
    got = ClaudeCodeParser().parse("claude", json.dumps(init) + "\n" + json.dumps(result), 0)
    assert got is not None and got.model == "claude-sonnet-4-5-20250929"
    assert (got.input_tokens, got.output_tokens) == (8, 72)


def test_a_log_whose_type_begins_item_is_no_codex_stream() -> None:
    """An extension agent's output ending with a log line typed `item.saved` (or an `item.`
    event with no item) is no Codex `exec --json` stream: its fix is not held for a dropped
    Codex answer. Codex's own events still are."""
    for log in ({"type": "item.saved", "path": "x"}, {"type": "item.completed"}):
        output = "working\n" + json.dumps(log)
        assert not worker._codex_stream(output)
        assert worker._answered(output) == output
    item = {"id": "i", "type": "agent_message", "text": "done"}
    assert worker._codex_stream(json.dumps({"type": "item.completed", "item": item}))
    assert worker._codex_stream(json.dumps({"type": "turn.completed", "usage": {}}))


@pytest.mark.parametrize(
    "turn",
    [
        ['{"type":"turn.started"}'],
        ['{"type":"turn.started"}', '{"type":"turn.failed","error":{"message":"boom"}}'],
        ['{"type":"turn.started"}', '{"type":"turn.completed"}'],
    ],
)
def test_a_current_format_turn_after_earlier_shape_counts_is_unreadable(turn: list[str]) -> None:
    """A completed earlier-shape transcript followed by a current-format turn (unfinished,
    failed, or completed without usage): that turn's tokens are in none of the counts, so
    their total is no stay's."""
    output = fixture("codex/token-count-earlier.jsonl").rstrip("\n") + "\n" + "\n".join(turn)
    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", output, 0)
    assert capture("codex", output, 0) is None


def test_an_earlier_shape_completion_after_an_abort_is_no_verdict() -> None:
    """Submission 0 started, then `turn_aborted`, then a completion for id 0: the task was
    aborted, so the completion's approval is no verdict and its stuck line no answer."""
    approve = '{"verdict":"approve","checked":["x"],"evidence":["pytest: ok"]}'
    started = {"id": "0", "msg": {"type": "task_started"}}
    aborted = {"id": "0", "msg": {"type": "turn_aborted", "reason": "interrupted"}}
    done = {"id": "0", "msg": {"type": "task_complete", "last_agent_message": approve}}
    crossed = _legacy([started, aborted, done])
    assert worker._answered(crossed) == ""
    assert worker._legacy_unfinished(crossed)
    assert worker._answered(_legacy([started, done])) == approve


def test_an_earlier_shape_aborted_task_records_no_usage() -> None:
    """`turn_aborted` before the task's `task_complete`: the task never completed, so no usage
    is recorded from its counts."""
    lines = fixture("codex/token-count-earlier.jsonl").rstrip("\n").split("\n")
    aborted = json.dumps({"id": "0", "msg": {"type": "turn_aborted", "reason": "interrupted"}})
    crossed = "\n".join([*lines[:-1], aborted, lines[-1]])
    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", crossed, 0)
    assert capture("codex", crossed, 0, model="gpt-5-codex") is None
    assert CodexParser().parse("codex", "\n".join(lines), 0) is not None


def test_a_codex_warning_that_a_replica_lagged_drops_no_usage() -> None:
    """A Codex warning saying a read replica lagged says nothing of Codex's own event stream:
    the otherwise complete usage is still recorded."""
    lines = fixture("codex/token-count-earlier.jsonl").rstrip("\n").split("\n")
    warning = {"id": "0", "msg": {"type": "warning", "message": "read replica lagged by 3s"}}
    plain = CodexParser().parse("codex", "\n".join(lines), 0)
    warned = CodexParser().parse(
        "codex", "\n".join([*lines[:-1], json.dumps(warning), lines[-1]]), 0
    )
    assert plain is not None and warned == plain


@pytest.mark.parametrize(
    "history",
    [
        # A task started after the session shut down, with no new session configured.
        ["start0", "done0", "shutdown", "start1", "done1"],
        # A start while another task was open: the history ties no completion to its start.
        ["start0", "start1", "done1"],
        # A start reusing a submission id the session already used: a replay.
        ["start0", "done0", "start0", "done0"],
        # A completion of no open task before the last start.
        ["done1", "start0", "done0"],
    ],
)
def test_an_earlier_shape_completion_with_an_untied_task_history_is_no_verdict(
    history: list[str],
) -> None:
    """The whole earlier-shape task history is read, not only the nearest start: a completion
    after a history that ties no completion to its start gives no verdict."""
    approve = '{"verdict":"approve","checked":["x"],"evidence":["pytest: ok"]}'
    events = {
        "start0": {"id": "0", "msg": {"type": "task_started"}},
        "start1": {"id": "1", "msg": {"type": "task_started"}},
        "done0": {"id": "0", "msg": {"type": "task_complete", "last_agent_message": approve}},
        "done1": {"id": "1", "msg": {"type": "task_complete", "last_agent_message": approve}},
        "shutdown": {"id": "0", "msg": {"type": "shutdown_complete"}},
    }
    untied = _legacy([events[name] for name in history])
    assert worker._answered(untied) == ""
    assert worker._legacy_unfinished(untied)
    tied = _legacy([events[n] for n in ["start0", "done0", "start1", "done1"]])
    assert worker._answered(tied) == approve
    configured = {"id": "", "msg": {"type": "session_configured"}}
    resumed = [events[n] for n in ["start0", "done0", "shutdown"]]
    renewed = _legacy([*resumed, configured, events["start0"], events["done0"]])
    assert worker._answered(renewed) == approve


def test_a_codex_warning_that_a_replica_lagged_leaves_the_verdict() -> None:
    """A Codex notice saying a read replica lagged says nothing of Codex's own event stream:
    the earlier-shape approval before it is still the verdict."""
    approve = '{"verdict":"approve","checked":["x"],"evidence":["pytest: ok"]}'
    started = {"id": "0", "msg": {"type": "task_started"}}
    done = {"id": "0", "msg": {"type": "task_complete", "last_agent_message": approve}}
    warning = {"id": "0", "msg": {"type": "warning", "message": "read replica lagged by 3s"}}
    assert worker._answered(_legacy([started, done, warning])) == approve
    assert not worker._legacy_unfinished(_legacy([started, done, warning]))


def test_an_abort_naming_another_submission_ties_no_later_completion() -> None:
    """Task 0 open, an abort naming submission 1, then task 1 started and completed: what was
    aborted is not the open task, so the history is untied and gives no verdict. The open
    task's own abort still leaves a later task's completion its verdict."""
    approve = '{"verdict":"approve","checked":["x"],"evidence":["pytest: ok"]}'
    start = [{"id": str(n), "msg": {"type": "task_started"}} for n in range(2)]
    abort = [
        {"id": str(n), "msg": {"type": "turn_aborted", "reason": "interrupted"}} for n in range(2)
    ]
    done = {"id": "1", "msg": {"type": "task_complete", "last_agent_message": approve}}
    wrong = _legacy([start[0], abort[1], start[1], done])
    assert worker._answered(wrong) == ""
    assert worker._legacy_unfinished(wrong)
    assert worker._answered(_legacy([abort[0], start[1], done])) == ""
    assert worker._answered(_legacy([start[0], abort[0], start[1], done])) == approve


def test_a_current_format_turn_inside_an_earlier_shape_task_is_no_verdict() -> None:
    """A current-format turn between the task's start and its completion: that turn is no
    earlier-shape task's, so the completion is not proven the started task's answer."""
    approve = '{"verdict":"approve","checked":["x"],"evidence":["pytest: ok"]}'
    start = {"id": "0", "msg": {"type": "task_started"}}
    done = {"id": "0", "msg": {"type": "task_complete", "last_agent_message": approve}}
    turn: list[dict[str, Any]] = [
        {"type": "turn.started"},
        {"type": "turn.completed", "usage": {"input_tokens": 1}},
    ]
    mixed = _legacy([start, *turn, done])
    assert worker._answered(mixed) == ""
    assert worker._legacy_unfinished(mixed)
    assert worker._answered(_legacy([start, done])) == approve


def test_an_earlier_shape_task_reusing_a_submission_id_is_unreadable() -> None:
    """A second task started with submission id 0 again: a later count with that id ties to
    neither task alone, so the stay's usage is unreadable rather than inflated."""
    start = {"id": "0", "msg": {"type": "task_started"}}
    done = {"id": "0", "msg": {"type": "task_complete"}}
    once = _legacy([start, _legacy_total(1), done])
    assert CodexParser().parse("codex", once, 0) is not None
    again = _legacy([start, _legacy_total(1), done, start, _legacy_total(2, "0"), done])
    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", again, 0)


def test_an_extension_fix_ending_in_a_plain_turn_completed_log_is_pushed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An extension agent's fix whose output ends with a log typed `turn.completed` (no usage,
    or a provider other than Codex selected) is no Codex stream: it reaches git."""
    monkeypatch.setattr(worker, "git", lambda *a, **k: (_ for _ in ()).throw(
        worker.WorkerError("git reached")))  # fmt: skip
    monkeypatch.setattr(worker, "_token", lambda: "")
    log = '{"type":"turn.completed"}'
    assert not worker._codex_stream("done\n" + log)
    used = '{"type":"turn.completed","usage":{"input_tokens":1,"output_tokens":1}}'
    for name, provider, output, pushed in [
        ("a", None, "done\n" + log, True),
        ("b", "extension", "done\n" + used, True),
        ("c", "codex", "done\n" + used, False),
    ]:
        (tmp_path / name).mkdir()
        work, state = _sealed_stay(tmp_path / name, "0", output)
        brief = {"mode": "fix", "branch": "b", "clone_url": "file:///x", "history": []}
        if provider:
            brief["provider"] = provider
        reason = str(worker.push(brief, work, state)["reason"])
        assert (reason == "WorkerError: git reached") is pushed, reason


def test_a_plain_turn_completed_log_after_a_stuck_line_hides_no_stuck_answer(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fix's standalone stuck line followed by a cleanup log typed `turn.completed` (no usage):
    the log is no Codex event when the answer is read either, so the stuck line is the answer
    and the fix is not pushed."""
    monkeypatch.setattr(worker, "git", lambda *a, **k: (_ for _ in ()).throw(
        worker.WorkerError("git reached")))  # fmt: skip
    monkeypatch.setattr(worker, "_token", lambda: "")
    stuck = '{"outcome":"stuck","reason":"needs a spec change"}'
    output = stuck + '\n{"type":"turn.completed"}'
    assert worker._stuck(worker._answered(output, verdict=False))
    work, state = _sealed_stay(tmp_path, "0", output)
    brief = {"mode": "fix", "branch": "b", "clone_url": "file:///x", "history": []}
    result = worker.push(brief, work, state)
    assert result.get("reason") != "WorkerError: git reached", result


def test_a_plain_turn_completed_log_after_earlier_shape_counts_keeps_their_usage() -> None:
    """A completed earlier-shape transcript followed by a cleanup log typed `turn.completed`
    with no usage object: the log is no Codex turn (the worker's rule too), so the counts'
    usage is still the stay's."""
    earlier = fixture("codex/token-count-earlier.jsonl")
    expected = CodexParser().parse("codex", earlier, 0)
    assert expected is not None
    output = earlier.rstrip("\n") + '\n{"type":"turn.completed"}'
    assert CodexParser().parse("codex", output, 0) == expected


def test_an_extensions_usage_log_after_its_stuck_line_hides_no_stuck_answer(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-Codex extension's fix: a stuck line followed by a log typed `turn.completed`
    with a usage object. That agent prints no Codex event, so the log is trimmed, the stuck
    line is the answer, and the fix is not pushed."""
    monkeypatch.setattr(worker, "git", lambda *a, **k: (_ for _ in ()).throw(
        worker.WorkerError("git reached")))  # fmt: skip
    monkeypatch.setattr(worker, "_token", lambda: "")
    stuck = '{"outcome":"stuck","reason":"needs a spec change"}'
    output = stuck + '\n{"type":"turn.completed","usage":{"input_tokens":1}}'
    assert worker._stuck(worker._answered(output, verdict=False, codex=False))
    work, state = _sealed_stay(tmp_path, "0", output)
    brief = {
        "mode": "fix", "branch": "b", "clone_url": "file:///x", "history": [],
        "provider": "extension",
    }  # fmt: skip
    result = worker.push(brief, work, state)
    assert result.get("reason") != "WorkerError: git reached", result


def _brief_fix_push(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    output: str,
    clipped: bool = False,
    **brief: Any,
) -> str:
    def git(*args: Any, **kwargs: Any) -> str:
        raise worker.WorkerError("git reached")

    monkeypatch.setattr(worker, "git", git)
    monkeypatch.setattr(worker, "_token", lambda: "")
    monkeypatch.setattr(worker, "_sealed", lambda work, key: ("0", output, 1.0, clipped))
    record = {"key": "k", "before": HEAD, "seen": HEAD}
    (tmp_path / worker.RECORD).write_text(json.dumps(record))
    made = {"mode": "fix", "branch": "b", "clone_url": "file:///x", "history": [], **brief}
    return str(worker.push(made, tmp_path, tmp_path)["reason"])


def test_a_claude_fix_with_a_codex_shaped_log_after_an_unfinished_session_is_not_pushed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Claude agent prints no Codex event: a Codex-shaped cleanup log after a session's init
    that gave no result is a log line, and the unfinished session still holds the fix back."""
    init = {"type": "system", "subtype": "init", "session_id": "1", "model": "m"}
    log = {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}
    output = "\n".join(json.dumps(event) for event in [init, log])
    reason = _brief_fix_push(tmp_path, monkeypatch, output, provider="claude")
    assert reason.startswith("WorkerError:") and "git reached" not in reason
    assert worker._claude_unfinished(output, codex=False)
    stuck = {**RESULT, "session_id": "1", "result": "done"}
    done = "\n".join(json.dumps(event) for event in [init, stuck, log])
    assert not worker._claude_unproven(done, False, codex=False)


def test_a_later_claude_result_with_usage_and_no_text_gives_no_verdict_and_no_push(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second session's success result naming its session and usage but no text answered
    nothing: the first session's approval is not the verdict, and a fix is not pushed past it.
    A cleanup status with neither is still a log line."""
    approve = '{"verdict":"approve","checked":["x"],"evidence":["pytest: ok"]}'
    init = {"type": "system", "subtype": "init", "session_id": "1", "model": "m"}
    first = {**RESULT, "session_id": "1", "uuid": "u1", "result": approve}
    later = {**RESULT, "session_id": "2", "uuid": "u2", "usage": {"input_tokens": 1}}
    output = "\n".join(json.dumps(event) for event in [init, first, later])
    assert worker._answered(output) == ""
    reason = _brief_fix_push(tmp_path, monkeypatch, output, provider="claude")
    assert reason.startswith("WorkerError:") and "git reached" not in reason
    status = "\n".join(json.dumps(event) for event in [init, first, RESULT])
    assert worker._answered(status) == approve


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_a_clipped_fix_whose_tail_is_only_a_log_is_not_pushed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    """Only a cleanup log survived the clip: the CLI's final answer, a stuck one maybe, was in
    what was lost, so the fix is not pushed; unclipped, the same tail is pushed."""
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    output = '{"level":"info","message":"cleanup done"}'
    reason = _brief_fix_push(tmp_path / "a", monkeypatch, output, True, provider=provider)
    assert reason.startswith("WorkerError:") and "clipped" in reason
    plain = _brief_fix_push(tmp_path / "b", monkeypatch, output, provider=provider)
    assert plain == "WorkerError: git reached"


@pytest.mark.parametrize(
    "said", ["job routed to worker-3", "the job was rerouted to the backup queue"]
)
def test_a_codex_warning_that_a_job_was_routed_drops_no_usage(said: str) -> None:
    """A Codex warning that something other than the request or model was routed (a job, to a
    worker) is no model reroute: the stay's usage is still read."""
    lines = fixture("codex/token-count-earlier.jsonl").rstrip("\n").split("\n")
    plain = CodexParser().parse("codex", "\n".join(lines), 0)
    notice = {"id": "0", "msg": {"type": "warning", "message": said}}
    output = "\n".join([lines[0], json.dumps(notice), *lines[1:]])
    assert CodexParser().parse("codex", output, 0) == plain is not None


def test_a_bare_claude_result_resets_no_session_history(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A result with usage and no text answered nothing: the sessions before it that gave no
    result still hold the later result back from being the final answer (no verdict, no push).
    """
    approve = '{"verdict":"approve","checked":["x"],"evidence":["pytest: ok"]}'
    init = {"type": "system", "subtype": "init", "model": "m"}
    bare = {**RESULT, "session_id": "3", "uuid": "u3", "usage": {"input_tokens": 1}}
    final = {**RESULT, "session_id": "1", "uuid": "u1", "result": approve}
    events = [
        {**init, "session_id": "1"}, {**init, "session_id": "2"}, bare,
        {**init, "session_id": "1"}, final,
    ]  # fmt: skip
    output = "\n".join(json.dumps(event) for event in events)
    assert worker._answered(output) == ""
    done = output.replace(approve.replace('"', '\\"'), "done")
    assert worker._claude_unproven(done, False)
    reason = _brief_fix_push(tmp_path, monkeypatch, done, provider="claude")
    assert reason.startswith("WorkerError:") and "git reached" not in reason


def test_an_extensions_bare_result_log_hides_no_stuck_answer(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An extension prints no Claude result: its cleanup object typed `result`, a success with a
    session and usage but no text, is a log line, and the stuck line before it is the answer."""
    stuck = '{"outcome":"stuck","reason":"needs a person"}'
    log = {**RESULT, "session_id": "s", "usage": {"input_tokens": 1}}
    output = "\n".join([stuck, json.dumps(log)])
    said = worker._answered(output, verdict=False, codex=False, claude=False)
    assert worker._stuck(said) == "needs a person"
    assert not worker._claude_unproven(output, False, codex=False, claude=False)
    assert worker._claude_unproven(output, False)


def test_a_clipped_older_fix_brief_without_history_is_pushed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An older fix brief has no stuck outcome to give: a clipped output does not hold it back."""
    output = '{"level":"info","message":"cleanup done"}'
    monkeypatch.setattr(
        worker, "git", lambda *a, **k: (_ for _ in ()).throw(worker.WorkerError("git reached"))
    )
    monkeypatch.setattr(worker, "_token", lambda: "")
    monkeypatch.setattr(worker, "_sealed", lambda work, key: ("0", output, 1.0, True))
    record = {"key": "k", "before": HEAD, "seen": HEAD}
    (tmp_path / worker.RECORD).write_text(json.dumps(record))
    brief = {"mode": "fix", "branch": "b", "clone_url": "file:///x", "provider": "claude"}
    assert worker.push(brief, tmp_path, tmp_path)["reason"] == "WorkerError: git reached"


@pytest.mark.parametrize(
    "said", ["rerouted from gpt-5 to gpt-5-mini", "routed to o4-mini after a capacity error"]
)
def test_a_codex_warning_naming_the_model_it_was_rerouted_to_drops_usage(said: str) -> None:
    """A warning naming the model the session was routed to is a model reroute without the word
    model: the stay's tokens are not all the model named's, so its usage is unreadable."""
    lines = fixture("codex/token-count-earlier.jsonl").rstrip("\n").split("\n")
    notice = {"id": "0", "msg": {"type": "warning", "message": said}}
    output = "\n".join([lines[0], json.dumps(notice), *lines[1:]])
    with pytest.raises(UsageUnreadable):
        CodexParser().parse("codex", output, 0)
