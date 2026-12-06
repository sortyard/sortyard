"""Claude Code's usage (`claude -p --output-format json` or `stream-json`).

The CLI ends its output with one result object, a line of JSON:
`{"type":"result", ..., "duration_ms":..., "total_cost_usd":..., "usage":{"input_tokens":...,
"output_tokens":..., "cache_read_input_tokens":..., "cache_creation_input_tokens":...},
"modelUsage":{"<model>":{"inputTokens":..., "costUSD":...}, ...}}`. The last such line is read;
an output with more than one (one command relaying two sessions), or with a session's `init`
after it (a session that gave no result), is unreadable: that result is not the stay's whole.

Fields: tokens from `modelUsage`, each model's share kept apart (a stay that used a second model
for small tasks has that model's tokens, priced at its own price), read even when `usage` is
absent or lacks an input or output count (a cache count a model omits is then `usage`'s for the
only model or the one whose counts match those `usage` gives, 0 for another, and unreadable when
more than one matches, the stream's init event names none of them, and those cache counts are
not 0, or when none matches, a model omits its own, and `usage`'s is not 0: dropped as 0
otherwise); `usage` counts the main model alone
(input tokens there exclude cache reads and writes, as the record's do; a count it omits is not
there, never 0 to compare a model's own with, and a model lacking a count `usage` gives takes it
from there when it is `usage`'s model), so a model whose counts are `usage`'s takes the cache
counts it omits from there (unless another model's counts are `usage`'s too and `usage`'s
omitted cache counts are not 0: which model they are is then not there, unreadable; the only
model is `usage`'s even when its counts differ, but when its input and output counts are
`usage`'s and a cache count both give differs, which is the stay's is not there: unreadable),
and when one model in `modelUsage` gives no
input or output count (a cost only, say), it takes `usage`'s and the others keep theirs, if the
counts it does give are `usage`'s and no other model already has `usage`'s (then `usage` is that
model's, and the one omitting counts a side model whose tokens are not there: unreadable, not a
part recorded as the whole, as when more than one model gives no counts; unless the stream's
init event names the model omitting counts: `usage` is then its, the others side models; and
when the init event names a model `modelUsage` lists not, `usage` is the init model's, kept
beside the side models listed, even one whose counts happen to be `usage`'s; a side model whose
input and output counts happen to be `usage`'s contradicts no cache count of the init model's;
the init event's model listed under its dated name, or undated, is that model, never two);
without `modelUsage` the tokens are `usage`'s, the model the one stream-json's `system` `init`
event names; the model named is the init event's when it is one of `modelUsage`'s (the
session's main model, even when a side model wrote more output), otherwise the one with the
most output tokens;
`wall_seconds` from `duration_ms` (a duration that is not a finite number is none);
`total_cost_usd` is the reported cost. Billing: Claude Code
reports a cost whether it runs on an API key or a subscription and says nothing of which, so
billing is `unknown` (its cost is `unclassified` until a run binding says otherwise).
"""

from __future__ import annotations

import math
import re
from decimal import Decimal
from typing import Any

from sortyard.usage.parsers._json import count, money, objects
from sortyard.usage.ports import ModelTokens, Money, ParsedUsage, UsageUnreadable

PROVIDER = "anthropic"


USAGE_FIELDS = (
    ("input_tokens", "input_tokens"),
    ("output_tokens", "output_tokens"),
    ("cache_read_tokens", "cache_read_input_tokens"),
    ("cache_write_tokens", "cache_creation_input_tokens"),
)


MODEL_FIELDS = (
    ("input_tokens", "inputTokens"),
    ("output_tokens", "outputTokens"),
    ("cache_read_tokens", "cacheReadInputTokens"),
    ("cache_write_tokens", "cacheCreationInputTokens"),
)


def _by_model(result: dict[str, Any]) -> list[tuple[str, dict[str, int]]]:
    """Each model in `modelUsage` with the counts it gives (a field it omits is not there:
    only a cost, say, gives none)."""
    models = result.get("modelUsage")
    if not isinstance(models, dict):
        return []
    found = []
    for name, used in models.items():
        if not isinstance(used, dict):
            raise UsageUnreadable(f"the usage of model {str(name)[:80]!r} is not an object")
        given = {mine: count(used, theirs) for mine, theirs in MODEL_FIELDS if theirs in used}
        found.append((str(name), given))
    return found


def _aggregate(usage: dict[str, Any]) -> dict[str, int]:
    """`usage`'s counts, each it omits 0 (the stay's counts when no model is named)."""
    given = _counts(usage)
    return {mine: given.get(mine, 0) for mine, _ in USAGE_FIELDS}


def _caches(usage: Any) -> dict[str, int]:
    """The cache counts a `usage` lacking an input or output count gives: the only model's
    (`usage` counts the main model, and the only one is it) when it omits its own."""
    if not isinstance(usage, dict):
        return {}
    return {
        mine: count(usage, theirs)
        for mine, theirs in (
            ("cache_read_tokens", "cache_read_input_tokens"),
            ("cache_write_tokens", "cache_creation_input_tokens"),
        )
        if theirs in usage
    }


def _main(matching: list[str], init: str | None, names: list[str]) -> list[str]:
    """The models whose counts are `usage`'s: the init event's model alone when it is one of
    more than one (stream-json names the session's main model, which `usage` counts), and none
    when the init event's model is one of `names` (those compared) whose counts are not
    `usage`'s: `usage` is that model's and contradicts it, so no other model takes `usage`'s
    cache counts for it (a model omitting them then leaves them in none: unreadable)."""
    if init in names and init not in matching:
        return []
    return [init] if len(matching) > 1 and init in matching else matching


def _with_usage(
    named: list[tuple[str, dict[str, int]]], aggregate: dict[str, int], init: str | None = None
) -> tuple[list[ModelTokens], str | None]:
    """The models' tokens when `usage` is there, and the model named when none gives counts.
    `usage` counts the main model; a cache count it omits is not there, so no model's count
    is compared with it (it is not 0 against which a model's own count would differ). A model
    giving its input and output counts keeps them; a
    cache count it omits is `usage`'s when its counts are `usage`'s (it is the main model), 0
    otherwise. At most one model may give no input or output count, and it takes `usage`'s
    only when the counts it does give are `usage`'s and no model giving its own already has
    `usage`'s (then `usage` is that model's, and the one omitting counts a side model): otherwise
    tokens used are not in the output, and the others' sum is not the stay's."""
    found, lacking = [], []
    giving = [
        (name, given)
        for name, given in named
        if "input_tokens" in given and "output_tokens" in given
    ]
    matching = [
        name
        for name, given in giving
        if all(aggregate[mine] == value for mine, value in given.items() if mine in aggregate)
    ]
    matching = _main(matching, init, [name for name, _ in giving])
    short = [name for name, given in named if (name, given) not in giving]
    if init is not None and named and init not in dict(named) and short:
        # The init event names the main model, which `usage` counts, and `modelUsage` lists it
        # not: a model listed without its input or output count (a cost only, say) is a side
        # model whose tokens are not there, never the main model `usage` is taken for.
        raise UsageUnreadable(
            f"model {short[0][:80]!r}, a side model of the init event's {init[:80]!r}, gives "
            "no input or output count: its tokens are not there"
        )
    if init is not None and named and init not in dict(named):
        # The init event names the main model, which `usage` counts, and `modelUsage` lists it
        # not: those listed are side models (one whose counts happen to be `usage`'s too), and
        # `usage` is the init event's model's, its tokens kept beside theirs.
        sides = [
            ModelTokens(model=name, **{mine: given.get(mine, 0) for mine, _ in MODEL_FIELDS})
            for name, given in named
        ]
        counted = {mine: aggregate.get(mine, 0) for mine, _ in MODEL_FIELDS}
        return [*sides, ModelTokens(model=init, **counted)], None
    if len(named) > 1 and not short and not matching:
        # `usage` counts the main model and no model listed has its counts: the main model's
        # tokens are in none of them, so their sum is a part of the stay's, not the whole.
        raise UsageUnreadable(
            "no model's counts are `usage`'s: the main model's tokens are not in modelUsage"
        )
    if len(short) == 1 and short[0] == init and init not in matching:
        matching = []  # the init event names the model lacking a count: it is `usage`'s
    for name, given in named:
        if "input_tokens" not in given or "output_tokens" not in given:
            lacking.append((name, given))
            continue
        main = name in matching or len(named) == 1  # the only model is `usage`'s
        if len(named) == 1:
            _agrees(name, given, aggregate, init)
        omitted = [mine for mine in aggregate if mine not in given]
        if main and len(matching) > 1 and any(aggregate[mine] for mine in omitted):
            raise UsageUnreadable(
                f"model {name[:80]!r} omits cache counts and more than one model's counts are "
                "`usage`'s: which one `usage`'s cache counts are is not there"
            )
        filled = {
            mine: given.get(mine, aggregate.get(mine, 0) if main else 0) for mine, _ in MODEL_FIELDS
        }
        found.append(ModelTokens(model=name, **filled))
    if len(named) > 1:
        _conflicting(giving, aggregate, matching, init, [name for name, _ in named])
    if not lacking:
        if named:  # no model named: the tokens are `usage`'s, its cache counts with them
            _taken(named, aggregate, bool(matching) or len(named) == 1)
        return found, None
    if len(lacking) > 1:
        raise UsageUnreadable("more than one model gives no counts: their tokens are not there")
    name, given = lacking[0]
    if any(aggregate[mine] != value for mine, value in given.items() if mine in aggregate):
        raise UsageUnreadable(
            f"model {name[:80]!r} gives counts that are not `usage`'s: its others are not there"
        )
    if name != init and any(
        all(getattr(m, mine) == value for mine, value in aggregate.items()) for m in found
    ):
        raise UsageUnreadable(
            f"`usage` counts another model: the tokens of model {name[:80]!r} are not there"
        )
    if not found and all(mine in aggregate for mine in given):
        return [], name  # the one model: its tokens are `usage`'s
    taken = {mine: given.get(mine, aggregate.get(mine, 0)) for mine, _ in MODEL_FIELDS}
    return [*found, ModelTokens(model=name, **taken)], None


def _with_partial(
    named: list[tuple[str, dict[str, int]]], usage: Any, init: str | None = None
) -> tuple[list[ModelTokens], str | None]:
    """The models' tokens when `usage` lacks an input or output count (or is absent) and every
    model gives both. `usage` counts the main model: a model whose counts match those `usage`
    does give (or the only model) takes the cache counts it omits from `usage`; another takes 0.
    When more than one model matches and `usage`'s omitted cache counts are not 0, which one
    they are is not there: unreadable, not dropped. One model may lack an input or output
    count that `usage` gives: it is then `usage`'s model (its counts must agree with `usage`'s,
    and no other model's may), and takes those counts from `usage`, the two complementing each
    other; a count neither gives is not there, unreadable."""
    given_usage = _counts(usage)
    caches = _caches(usage)
    named = _complemented(named, given_usage, init)
    if init is not None and init not in dict(named):
        # The init event names the main model, which `usage` counts, and `modelUsage` lists it
        # not (a model whose counts happen to match `usage`'s is still a side model): those
        # listed are side models, and the main model's own counts are partial in `usage`, or
        # not there at all when `usage` is absent: its tokens are not all there, and the side
        # models' sum is not the stay's.
        raise UsageUnreadable(
            f"model {init[:80]!r}, the init event's, is not in modelUsage and `usage` lacks a "
            "count or is absent: its tokens are not there"
        )
    matching = [
        name
        for name, given in named
        if all(given_usage[mine] == value for mine, value in given.items() if mine in given_usage)
    ]
    matching = _main(matching, init, [name for name, _ in named])
    if len(named) > 1 and not matching:
        # `usage` counts the main model and no model listed has the counts it gives: the main
        # model's tokens are in none of them, so their sum is a part of the stay's.
        raise UsageUnreadable(
            "no model's counts are `usage`'s: the main model's tokens are not in modelUsage"
        )
    found = []
    for name, given in named:
        main = name in matching or len(named) == 1
        if len(named) == 1:
            _agrees(name, given, {**given_usage, **caches}, init)
        omitted = [mine for mine in caches if mine not in given]
        if main and len(named) > 1 and len(matching) > 1 and any(caches[m] for m in omitted):
            raise UsageUnreadable(
                f"model {name[:80]!r} omits cache counts and more than one model's counts are "
                "`usage`'s: which one `usage`'s cache counts are is not there"
            )
        filled = {
            mine: given.get(mine, caches.get(mine, 0) if main else 0) for mine, _ in MODEL_FIELDS
        }
        found.append(ModelTokens(model=name, **filled))
    if len(named) > 1:
        _conflicting(named, {**given_usage, **caches}, matching, init, [n for n, _ in named])
    _taken(named, caches, bool(matching) or len(named) == 1)
    # The one model whose counts are `usage`'s is the main model, the stay's (not the one with
    # the most output, a side model's); with none or more than one, no match names it.
    return found, matching[0] if len(matching) == 1 else None


def _agrees(
    name: str, given: dict[str, int], usage: dict[str, int], init: str | None = None
) -> None:
    """Raise when the only model's input and output counts `usage` gives are `usage`'s (it is
    then exactly `usage`'s model) and a cache count both give differs: one of the two cache
    counts is wrong, and which is not there (neither is dropped for the other). When the init
    event names the only model, or names none (`usage` is then the only model's, there being
    no other), `usage` is its own: any count both give that differs (input or output as well
    as cache) leaves which is the stay's not there."""
    if init in (name, None) and any(
        mine in usage and usage[mine] != v for mine, v in given.items()
    ):
        raise UsageUnreadable(
            f"model {name[:80]!r}, `usage`'s, has a count `usage` contradicts: "
            "which is the stay's is not there"
        )
    shared = [mine for mine in ("input_tokens", "output_tokens") if mine in usage]
    if any(given.get(mine) != usage[mine] for mine in shared):
        return  # (a `usage` of cache counts alone is still the only model's: compared)
    for mine in ("cache_read_tokens", "cache_write_tokens"):
        if mine in given and mine in usage and given[mine] != usage[mine]:
            raise UsageUnreadable(
                f"model {name[:80]!r} has `usage`'s counts and a {mine} `usage` contradicts: "
                "which is the stay's is not there"
            )


def _conflicting(
    named: list[tuple[str, dict[str, int]]],
    usage: dict[str, int],
    matching: list[str],
    init: str | None,
    listed: list[str],
) -> None:
    """Raise when no model's counts are `usage`'s, yet a model's input and output counts
    (those `usage` gives) are `usage`'s, so it is `usage`'s model, and a cache count both give
    differs: which of the two is the stay's is not there, and neither is dropped for the other.
    When the init event names one of the models `listed` (one lacking counts too), `usage` is
    that model's: a side model whose input and output counts happen to be `usage`'s has its
    own cache counts, no contradiction of `usage`'s. A `usage` giving cache counts alone (no
    input or output count) is then still the init model's: a cache count of the init model's
    that it contradicts is unreadable, never the model's own kept and `usage`'s dropped."""
    if matching:
        return
    own = dict(named).get(init) if init in listed else None
    if own is not None and any(
        mine in usage and usage[mine] != value for mine, value in own.items()
    ):
        # `usage` is the init model's: a count of its own that `usage` contradicts (input or
        # output as well as cache) leaves which is the stay's not there.
        raise UsageUnreadable(
            f"model {str(init)[:80]!r}, the init event's, has a count `usage` contradicts: "
            "which is the stay's is not there"
        )
    shared = [mine for mine in ("input_tokens", "output_tokens") if mine in usage]
    if not shared and init not in listed:
        return  # no input or output count to say which model is `usage`'s
    mains = [
        (name, given)
        for name, given in named
        if all(mine in given and given[mine] == usage[mine] for mine in shared)
    ]
    if init in listed:
        mains = [(name, given) for name, given in mains if name == init]
    caches = ("cache_read_tokens", "cache_write_tokens")
    if mains and all(
        any(mine in given and mine in usage and given[mine] != usage[mine] for mine in caches)
        for _, given in mains
    ):
        raise UsageUnreadable(
            f"model {mains[0][0][:80]!r} has `usage`'s input and output counts and a cache "
            "count `usage` contradicts: which is the stay's is not there"
        )


def _taken(named: list[tuple[str, dict[str, int]]], usage: dict[str, int], main: bool) -> None:
    """Raise when a cache count `usage` gives (not 0) may be in no model: no model's counts are
    `usage`'s to take it, a model omits its own (it may be the one `usage`'s is, then recorded
    as 0 and dropped), and no model giving its own gives `usage`'s."""
    for mine in ("cache_read_tokens", "cache_write_tokens"):
        if not usage.get(mine) or main or all(mine in given for _, given in named):
            continue
        if not any(given.get(mine) == usage[mine] for _, given in named if mine in given):
            raise UsageUnreadable(
                f"`usage` gives {mine} and no model's counts are `usage`'s or give their own: "
                "which model's they are is not there"
            )


def _complemented(
    named: list[tuple[str, dict[str, int]]], given_usage: dict[str, int], init: str | None = None
) -> list[tuple[str, dict[str, int]]]:
    """`named` with the one model lacking an input or output count given `usage`'s. When
    another model's counts agree with `usage`'s too, the stream's init event names the main
    model, which `usage` counts: the lacking model takes them when it is that one."""
    lacking = [
        name for name, given in named if "input_tokens" not in given or "output_tokens" not in given
    ]
    if not lacking:
        return named
    if len(lacking) > 1:
        raise UsageUnreadable("more than one model gives no counts: their tokens are not there")
    agreeing = [
        name
        for name, given in named
        if all(given_usage[mine] == value for mine, value in given.items() if mine in given_usage)
    ]
    agreeing = _main(agreeing, init, [name for name, _ in named])
    name = lacking[0]
    given = dict(named)[name]
    if name not in agreeing or any(
        mine not in given and mine not in given_usage for mine in ("input_tokens", "output_tokens")
    ):
        raise UsageUnreadable(
            f"model {name[:80]!r} lacks counts `usage` does not give: its tokens are not there"
        )
    if len(agreeing) > 1:
        raise UsageUnreadable(
            f"model {name[:80]!r} lacks counts and another model's agree with `usage`'s: "
            "whose `usage`'s counts are is not there"
        )
    return [(each, {**given_usage, **mine} if each == name else mine) for each, mine in named]


def _counts(usage: Any) -> dict[str, int]:
    """The counts a `usage` object gives, by the record's names (those it omits not there)."""
    if not isinstance(usage, dict):
        return {}
    return {mine: count(usage, theirs) for mine, theirs in USAGE_FIELDS if theirs in usage}


def _same_model(
    init: str | None, named: list[tuple[str, dict[str, int]]], usage: Any = None
) -> str | None:
    """The init event's model by the name `modelUsage` lists it under: an alias without its
    date (`claude-sonnet-4-5`) is the one dated model listed (`claude-sonnet-4-5-20250929`),
    and a dated name the one listed without its date; the same model, never two. When more
    than one dated model listed shares the alias, the init event's is the one whose counts
    are `usage`'s (the main model's; a count it lacks given by `usage`); none or several
    such, which one is not there: the alias is none of them besides, never a further model
    counted again (unreadable)."""
    names = [name for name, _ in named]
    if init is None or init in names:
        return init
    dated = re.compile(r"-\d{8}$")
    same = [
        name
        for name in names
        if dated.sub("", name) == init or (dated.search(init) and dated.sub("", init) == name)
    ]
    if len(same) <= 1:
        return same[0] if same else init
    given_usage = _counts(usage)
    counts = dict(named)
    agreeing = [
        name
        for name in same
        if all(
            mine in counts[name] or mine in given_usage
            for mine in ("input_tokens", "output_tokens")
        )
        # `usage`'s when a count of its own is `usage`'s, or `usage` gives one it lacks (a
        # cost-only or cache-only entry, its input or output count `usage`'s).
        and (
            any(mine in given_usage for mine in counts[name])
            or any(mine not in counts[name] for mine in ("input_tokens", "output_tokens"))
        )
        and all(given_usage[m] == n for m, n in counts[name].items() if m in given_usage)
    ]
    if len(agreeing) != 1:
        raise UsageUnreadable(
            f"the init event's {init[:80]!r} names more than one dated model listed and the "
            "counts of not exactly one are `usage`'s: which one it ran is not there"
        )
    return agreeing[0]


def _dated_name(
    dated: str | None, init: str | None, named: list[tuple[str, dict[str, int]]]
) -> tuple[list[tuple[str, dict[str, int]]], str | None]:
    """`named` with the model `modelUsage` lists undated under the init event's dated name
    (`claude-sonnet-4-5-20250929`, not `claude-sonnet-4-5`), and the init model by it: the
    dated name is the model run, priced by its own entry (an alias may later name another
    model, or be priced apart); the table falls back to the undated entry when it has none."""
    if dated is None or init is None or dated == init or not re.search(r"-\d{8}$", dated):
        return named, init
    if re.sub(r"-\d{8}$", "", dated) != init or dated in dict(named):
        return named, init
    return [(dated if name == init else name, counts) for name, counts in named], dated


def _init_model(objects_: list[dict[str, Any]]) -> str | None:
    """The model the stream-json `system` `init` event names, the last one before the result
    (the session the result ends), when it names one."""
    model = None
    for found in objects_:
        if found.get("type") == "system" and found.get("subtype") == "init":
            named = found.get("model")
            model = named if isinstance(named, str) and named else None
    return model


def _seconds(duration: Any) -> float | None:
    if isinstance(duration, bool) or not isinstance(duration, int | float | Decimal):
        return None
    try:
        seconds = float(duration) / 1000
    except OverflowError:
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def _shaped(result: dict[str, Any]) -> bool:
    """Whether a `type: result` object has the shape of Claude Code's result: an `is_error`
    boolean and a `subtype` (`success`, or `error` and what failed)."""
    subtype = result.get("subtype")
    return (
        isinstance(result.get("is_error"), bool)
        and isinstance(subtype, str)
        and (subtype == "success" or subtype.startswith("error"))
    )


def _whole(result: dict[str, Any]) -> bool:
    """Whether a shaped result (`_shaped`) is a session's own: a successful one always carries
    its `result` text and its usage, so a cleanup status `success` with neither result text nor
    any usage (`usage`, `total_cost_usd`, `modelUsage`) is no second session."""
    return _shaped(result) and (
        result.get("subtype") != "success"
        or isinstance(result.get("result"), str)
        or any(key in result for key in ("usage", "total_cost_usd", "modelUsage"))
    )


# Claude Code's stream-json events that name their session (`session_id`) other than its
# result: a tool's progress, a rate-limit notice, a prompt suggestion, an auth or autocompact
# status names its session as a message does.
SESSION_EVENTS = (
    "system",
    "assistant",
    "user",
    "stream_event",
    "tool_progress",
    "rate_limit_event",
    "prompt_suggestion",
    "auth_status",
    "autocompact_state",
    "tool_use_summary",
)

# Claude Code's telemetry events: a rate-limit notice, a prompt suggestion, an auth or
# autocompact status carry no tokens; one of the result's own session after it adds none.
TELEMETRY = ("rate_limit_event", "prompt_suggestion", "auth_status", "autocompact_state")


def _placeholder(
    result: dict[str, Any], aggregate: dict[str, int], named: list[tuple[str, dict[str, int]]]
) -> bool:
    """Whether an error result's usage is Claude Code's startup-error placeholder: every count
    0, no model listed and no cost (absent or 0). The CLI failed before any request, so it
    measured nothing, and its zeros are no usage (none is recorded, not zeros)."""
    error = result.get("is_error") is True or str(result.get("subtype")).startswith("error")
    cost = result.get("total_cost_usd")
    no_cost = cost is None or (
        not isinstance(cost, bool) and isinstance(cost, int | float | Decimal) and cost == 0
    )
    return error and not named and no_cost and not any(aggregate.values())


class ClaudeCodeParser:
    def parse(self, agent: str, stdout: str, exit_code: int) -> ParsedUsage | None:
        read = list(objects(stdout))
        tagged = [i for i, found in enumerate(read) if found.get("type") == "result"]
        # Claude Code's own result says `is_error` and its `subtype`: an object tagged `result`
        # without them after it (a JSON cleanup log) is no result to read the usage from.
        shaped = [i for i in tagged if _shaped(read[i])]
        # A success-shaped cleanup status with no `result` text is no session's result either:
        # the session's own one, carrying its text, is read and counted.
        whole = [i for i in shaped if _whole(read[i])]
        last = max(whole or shaped or tagged, default=None)
        if last is None:
            return None
        if len(whole) > 1:
            # One command relaying two sessions: each result is its own session's, the last
            # one short of the stay's by the others' tokens and cost.
            raise UsageUnreadable(
                "more than one session's result: the last one is not the stay's whole usage"
            )
        if any(
            (found.get("type") == "system" and found.get("subtype") == "init")
            or (
                found.get("type") in SESSION_EVENTS
                and "session_id" in found
                and (
                    found.get("session_id") != read[last].get("session_id")
                    or found.get("type") not in TELEMETRY
                )
            )
            for found in read[last + 1 :]
        ):
            # A session started (its init) or went on (an event naming another session, or a
            # message of the result's own one: a resumed turn, its tokens counted after the
            # result) after the result and never gave its own: its tokens are in no result,
            # and the one there is short of the stay's. Only the result's own session's
            # telemetry after it carries no tokens.
            raise UsageUnreadable(
                "a session started after the result and gave none: its tokens are not there"
            )
        result = read[last]
        if any(
            found.get("type") in SESSION_EVENTS
            and "session_id" in found
            and found.get("session_id") != result.get("session_id")
            for found in read[:last]
        ):
            # Another session's events before the result (a session started, interleaved,
            # that never gave its own): its tokens are in no result, the one there short.
            raise UsageUnreadable(
                "another session's events precede the result: its tokens are not there"
            )
        usage = result.get("usage")
        cost = result.get("total_cost_usd")
        named = _by_model(result)
        init = _same_model(_init_model(read[:last]), named, usage)
        named, init = _dated_name(_init_model(read[:last]), init, named)
        sole: str | None = None
        matched: str | None = None  # partial `usage`: the one model whose counts are its
        aggregate: dict[str, int] = {}  # `usage`'s counts, when it gives them all
        partial = isinstance(usage, dict) and not (
            "input_tokens" in usage and "output_tokens" in usage
        )
        if not isinstance(usage, dict) or partial:
            if not named:
                if "total_cost_usd" not in result and not partial:
                    return None  # a result with no usage at all: nothing to read
                raise UsageUnreadable("the result object has no usage for the tokens it costs")
            found, matched = _with_partial(named, usage, init)
        else:
            aggregate = _counts(usage)
            if _placeholder(result, aggregate, named):
                return None  # the CLI failed before any request: it measured no usage
            found, sole = _with_usage(named, aggregate, init)
        models = tuple(sorted(found, key=lambda each: -each.output_tokens))
        model: str | None
        if models:
            counts = {mine: sum(getattr(m, mine) for m in models) for mine, _ in MODEL_FIELDS}
            # The stream's init event names the session's main model; when it is one of the
            # models, it is the stay's, whatever a side model's output count.
            names = [m.model for m in models]
            # Without it, `usage` counts the main model: the one model whose counts are all
            # `usage`'s is the stay's, not the one with the most output (a side model's).
            main = [
                m.model
                for m in models
                if aggregate and all(getattr(m, mine) == n for mine, n in aggregate.items())
            ]
            if init in names:
                model = init
            elif len(main) == 1:
                model = main[0]
            elif matched is not None:
                model = matched
            else:
                model = models[0].model
        else:
            assert isinstance(usage, dict)
            counts = _aggregate(usage)  # `usage` is the stay's: the one model's, or unnamed
            # Named by `modelUsage`'s one model, else by the stream's init event.
            model = sole or init
        return ParsedUsage(
            provider=PROVIDER,
            model=model,
            **counts,
            wall_seconds=_seconds(result.get("duration_ms")),
            reported_cost=None if cost is None else Money(money(cost), "USD"),
            billing="unknown",
            by_model=models,
        )
