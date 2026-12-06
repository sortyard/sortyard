"""Codex's usage (`codex exec --json`).

Two shapes are read:

- current (`thread.started`, `turn.completed`, ...): each `{"type":"turn.completed","usage":
  {"input_tokens":..., "cached_input_tokens":..., "output_tokens":...}}` is the thread's
  running total at that turn's end (0.172.0 fills it from the token usage updates it saw), so
  the last completed turn's would be the stay's; but Codex can drop a usage update from this
  stream without a warning, leaving that total short of the stay's with nothing to show it:
  measured usage in this shape is unreadable, never recorded (Codex's default all-zero usage
  is still no usage, and the checks below still say why a stream is unreadable). The
  worker keeps only the end of a long output: the turns are all there only when
  `thread.started`, Codex's first event, is. Turns without it are a cut
  output, whose usage may be a part of the stay's: unreadable, not recorded as the whole,
  as is a stay where some completed turns give usage and others none, and one where a turn
  failed (`turn.failed`) or was started (`turn.started`) and never completed: that turn's
  tokens were used but are in no `turn.completed`;
- earlier (`{"id":..., "msg":{"type":"token_count","info":{"total_token_usage":{...}}}}`): the
  running total, read up to the last (each count's turn the difference), when the last task
  event is `task_complete`: a command killed before it (no `task_complete`, or a `task_started`
  after the last one) used tokens its last token count does not hold, so that count is
  unreadable, not the stay's total, as it is when the last task completed without a token count
  of its own (a `task_started` after the last count): that count is an earlier task's, not the
  whole stay's. Every task must give a count of its own: a middle task without one has its turns
  merged into the next count's difference, their cache writes placed on the sum. A task's own
  count is a measured one (not Codex's all-zero default) between its `task_started` and its
  `task_complete` (a count after it completed is none), and each task completes (its
  `task_complete` the same submission id as its `task_started`) before the next starts. A
  current-format turn (`turn.started`, `turn.completed`, `turn.failed`) beside these counts
  makes them unreadable: that turn's tokens are in none of them.

OpenAI counts cached input inside `input_tokens`: the record's input tokens are the uncached
part, and the cached part is `cache_read_tokens`. `cache_write_input_tokens` (0.172.0 writes it
in `turn.completed`) is `cache_write_tokens`, taken out of `input_tokens` as cached input is
when it fits there (kept apart otherwise), decided turn by turn on each turn's own counts (a
running total less the one before), never on the sum. When Codex dropped events (its `error`
warning that its event stream "lagged"), the stay is unreadable: a dropped usage update leaves
the last usage seen short of the stay's, and a missing turn's counts merged into the next one's
cannot have their cache writes placed turn by turn. When Codex rerouted the session to
another model (its `model_reroute` event or a notice that the request was routed to a fallback),
the stay is unreadable too: its tokens are not all the model named's. In the earlier shape
the output must open with its first task's start (`task_started`, of the first submission,
id "0"; a later task's start opens a cut output whose running total holds tasks not there),
after any prelude holding no tokens (`session_configured`, a token count with no data):
the worker keeps only the
end of a long output, and a cut one's first count holds turns that are not there. A usage
object of all zeros is Codex's default when it has no token usage data: it is no usage, not a
stay of zero tokens; a stay where some turns give it and others measured usage is unreadable, as
a stay where some turns give no usage is. Codex writes no model in these events (None: the
worker names the launcher's choice) and no cost; billing is `unknown`, since nothing in the
output says whether it ran on an API key or a ChatGPT plan.
"""

from __future__ import annotations

import re
from typing import Any

from sortyard.usage.parsers._json import count, objects
from sortyard.usage.ports import ParsedUsage, UsageUnreadable

PROVIDER = "openai"


NOTICES = ("error", "warning", "stream_error")  # the event types Codex says a notice in
# Codex's `item.` events (a log typed `item.saved` is none, its `item` no item of Codex's).
ITEM_EVENTS = ("item.started", "item.updated", "item.completed")
COUNTS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens")


def _counts(usage: Any) -> list[int]:
    if not isinstance(usage, dict):
        raise UsageUnreadable("a usage is not an object")
    return [
        count(usage, name, None if name in ("input_tokens", "output_tokens") else 0)
        for name in COUNTS
    ]


def _split(counts: list[int]) -> list[int] | None:
    """One usage object's counts as the record's (uncached input, cached, written, output);
    None for Codex's default object of all zeros (no token usage data, not zero tokens).
    Whether the cache writes fit inside the uncached input is decided on the counts given: one
    turn's (`_stay`), never a sum, where one turn's separate writes would fit in another's."""
    input_tokens, cached, written, output = counts
    if not any(counts):
        return None
    if cached > input_tokens:
        raise UsageUnreadable("more cached input tokens than input tokens")
    uncached = input_tokens - cached
    if written <= uncached:
        uncached -= written
    return [uncached, cached, written, output]


def _stay(totals: list[list[int]]) -> list[int]:
    """The stay's counts as the record's from running totals, in order: each turn's own counts
    (a total less the one before) split on their own, then summed. A total below the one
    before is not a running total: unreadable."""
    before, stay = [0, 0, 0, 0], [0, 0, 0, 0]
    for total in totals:
        turn = [now - then for now, then in zip(total, before, strict=True)]
        if any(part < 0 for part in turn):
            raise UsageUnreadable("a running total is below the one before it")
        split = _split(turn)
        if split is not None:
            stay = [mine + theirs for mine, theirs in zip(stay, split, strict=True)]
        before = total
    return stay


def _msg(event: dict[str, Any]) -> dict[str, Any] | None:
    """The `msg` of an earlier-shape Codex event: an object holding only its submission `id`
    and a `msg` object whose `type` is a string. A JSON log line with an object-valued `msg`
    and fields of its own (a level, a time) is no Codex event: None."""
    msg = event.get("msg")
    if not set(event) <= {"id", "msg"} or not isinstance(msg, dict):
        return None
    return msg if isinstance(msg.get("type"), str) else None


def _notices(event: dict[str, Any]) -> list[dict[str, Any]]:
    """Codex's notices in `event`: the event itself when it is one (an `error`, `warning` or
    `stream_error` event, or a failed turn), an `item.` event's error item, an earlier-shape
    `msg` envelope's notice. A structured log's own `item` or `error` is no notice of Codex's."""
    kind = event.get("type")
    item, msg = event.get("item"), _msg(event)
    found: list[dict[str, Any]] = []
    if kind in (*NOTICES, "turn.failed"):
        found.append(event)
    if kind in ITEM_EVENTS and isinstance(item, dict) and item.get("type") == "error":
        found.append(item)
    if isinstance(msg, dict) and msg.get("type") in NOTICES:
        found.append(msg)
    return found


def _said(notice: dict[str, Any]) -> list[str]:
    """What a notice says: its `message`, and its nested `error.message`."""
    error = notice.get("error")
    said = [notice.get("message"), error.get("message") if isinstance(error, dict) else None]
    return [text for text in said if isinstance(text, str)]


def _lagged(events: list[dict[str, Any]]) -> bool:
    """Whether Codex warned that it dropped events (a notice, `_notices`, whose message or
    nested `error.message` says its event stream lagged, "stream lagged"): a turn's events may
    be missing. Never an agent's own message, nor a log line's (which may say "lagged" itself),
    nor a notice that something else lagged (a read replica's lag drops no event of Codex's)."""
    return any(
        "stream lagged" in text
        for event in events
        for notice in _notices(event)
        for text in _said(notice)
    )


# A model's name in a notice (gpt-5, gpt-5-mini, o3, o4-mini, codex-mini-latest): a notice
# naming one it was routed to says it of the model even without the word "model".
MODEL_NAME = re.compile(r"\b(?:gpt-[\w.-]+|o\d(?:-[\w.-]+)?|codex-[\w.-]+|[\w.-]+-codex)\b", re.I)


def _rerouted(events: list[dict[str, Any]]) -> bool:
    """Whether Codex said it moved the session to another model (its `model_reroute` event, an
    `item.` event's reroute item, or a notice, `_notices`, that the request "was routed to" or
    "rerouted" to a fallback model, saying it of a model or of the request): some tokens are
    then another model's than the one named, priced at neither alone; a notice naming the model
    it was routed to (`MODEL_NAME`: "rerouted from gpt-5 to gpt-5-mini") says it of a model
    without the word. A log line's own `type`
    or `item` (a job's reroute, say) is none, nor is a notice that something else was routed
    (a job routed to a worker: no model's, no request's)."""
    for event in events:
        kind, item, msg = event.get("type"), event.get("item"), _msg(event)
        kinds = [
            kind if kind == "model_reroute" else None,
            item.get("type") if kind in ITEM_EVENTS and isinstance(item, dict) else None,
            msg.get("type")
            if isinstance(msg, dict) and msg.get("type") == "model_reroute"
            else None,
        ]
        if any(isinstance(found, str) and "reroute" in found for found in kinds):
            return True
        if any(
            ("rerouted" in text or "routed to" in text)
            and (
                "model" in text.lower()
                or "request" in text.lower()
                or MODEL_NAME.search(text) is not None
            )
            for notice in _notices(event)
            for text in _said(notice)
        ):
            return True
    return False


def _whole(totals: list[list[int]], events: list[dict[str, Any]]) -> list[int]:
    """`_stay`, refusing a lagged stream (a dropped event may be a usage update, the last
    usage seen then short of the stay's, or a turn whose writes are merged into the next) and
    a rerouted one (its tokens are not all the model named's)."""
    if _rerouted(events):
        raise UsageUnreadable(
            "Codex rerouted the session to another model: which model's the tokens are is not there"
        )
    if _lagged(events):
        raise UsageUnreadable(
            "Codex dropped events: the last usage seen may be short of the stay's, and a "
            "missing turn's cache writes cannot be placed turn by turn"
        )
    return _stay(totals)


def _parsed(split: list[int], model: str | None) -> ParsedUsage:
    uncached, cached, written, output = split
    return ParsedUsage(
        provider=PROVIDER,
        model=model,
        input_tokens=uncached,
        output_tokens=output,
        cache_read_tokens=cached,
        cache_write_tokens=written,
        wall_seconds=None,
        reported_cost=None,
        billing="unknown",
    )


def _covered(total: list[int], before: list[int], given: Any) -> None:
    """Check an earlier-shape count's interval against its own `last_token_usage`: the running
    total less the measured one before is the interval whose cache writes `_split` places on
    its own counts. When that interval holds writes and its count gives a last usage other
    than it, the snapshots are sparse (the total covers more requests than the last one, a
    count between them not written): the writes would be placed on the sum of requests,
    where one request's writes counted apart fit in another's input. Unreadable; so too when
    the count gives no last usage (missing or null): nothing shows the interval is one
    request. Without writes the split is the same on a sum: nothing more to check. A last usage
    giving more of any count than the interval (one request's tokens are in its interval's,
    with or without writes) contradicts it: which one is the stay's is not there."""
    interval = [now - then for now, then in zip(total, before or [0, 0, 0, 0], strict=True)]
    if isinstance(given, dict) and any(
        one > whole for one, whole in zip(_counts(given), interval, strict=True)
    ):
        raise UsageUnreadable(
            "a token count's last usage gives more tokens than its total moved: they contradict"
        )
    if not interval[2] or not any(interval):
        return
    if given is None or _counts(given) != interval:
        raise UsageUnreadable(
            "a token count's total covers more than its last usage: its cache writes cannot "
            "be placed request by request"
        )


def _measured(msg: dict[str, Any]) -> bool:
    """Whether an earlier-shape token count measured something: its `info` (null before any
    turn) gives a total usage that is not Codex's all-zero default."""
    found = msg.get("info")
    return isinstance(found, dict) and any(_counts(found.get("total_token_usage")))


def _named(event: dict[str, Any]) -> bool:
    """Whether the earlier-shape event names its submission: a non-empty string id."""
    return isinstance(event.get("id"), str) and bool(event["id"])


class CodexParser:
    def parse(self, agent: str, stdout: str, exit_code: int) -> ParsedUsage | None:
        events = list(objects(stdout))
        # Codex's exec events name no model: one a JSON object names (a log line's, say) is no
        # session's, and the launcher's choice the worker gives is the stay's (an earlier-shape
        # `session_configured` event names its session's, below).
        model = None
        # Codex's own completion always carries its turn's usage object: a plain log line
        # typed `turn.completed` without one (a cleanup log, say) is no turn of Codex's, the
        # worker's rule too (`_exec_event`), and makes no earlier-shape count unreadable.
        completed = [
            e
            for e in events
            if e.get("type") == "turn.completed" and isinstance(e.get("usage"), dict)
        ]
        turns = completed
        started = sum(1 for e in events if e.get("type") == "turn.started")
        unfinished = any(e.get("type") == "turn.failed" for e in events) or started > len(completed)
        if turns and unfinished:
            raise UsageUnreadable(
                "a turn failed or never completed: the completed turns' sum is not the stay's"
            )
        if turns and not any(e.get("type") == "thread.started" for e in events):
            raise UsageUnreadable(
                "the output was cut before its first turn: not every turn is there"
            )
        if turns:
            given = [_counts(turn["usage"]) for turn in turns]
            measured = [counts for counts in given if any(counts)]
            if not measured:
                return None  # every turn gave Codex's default usage: no token usage data
            if len(measured) != len(given):
                raise UsageUnreadable(
                    "a completed turn has Codex's default usage (no data): the measured "
                    "turns' sum is not the stay's"
                )
            # Each turn's usage is the thread's running total, which 0.172.0 fills from the
            # token usage updates it saw: one it dropped, with or without a warning that it
            # lagged, leaves the last usage short of the stay's, and nothing shows it did.
            _whole(measured, events)  # a lag warning or reroute notice says more, first
            raise UsageUnreadable(
                "Codex can drop a usage update from its exec --json stream without a warning: "
                "the last usage seen may be short of the stay's"
            )
        legacy = [e for e in events if _msg(e) is not None]  # a log's own `msg` object is none
        msgs = [e["msg"] for e in legacy]
        counts = [msg for msg in msgs if msg.get("type") == "token_count"]
        if not counts:
            return None
        running = []
        for each in counts:  # each count's running total, its turn's counts the difference
            found = each.get("info")
            if found is None:
                continue  # a token count before any turn: nothing used yet
            total = found.get("total_token_usage") if isinstance(found, dict) else None
            if not isinstance(total, dict):
                raise UsageUnreadable("the token count has no total usage")
            running.append(_counts(total))
        if not any(any(total) for total in running):
            return None  # no count measured anything (a count before any turn): nothing used
        if completed or started or any(e.get("type") == "turn.failed" for e in events):
            # A current-format turn beside the earlier shape's counts (started, failed, or
            # completed with or without usage): its tokens are in none of those counts, so
            # their running total is short of the stay's.
            raise UsageUnreadable(
                "a current-format turn beside earlier-shape token counts: their total is not "
                "the stay's"
            )
        tasks = [
            msg["type"] for msg in msgs if msg.get("type") in ("task_started", "task_complete")
        ]
        if not tasks or tasks[-1] != "task_complete":
            raise UsageUnreadable(
                "the task never completed: its last token count is not the stay's total"
            )
        configured = [i for i, msg in enumerate(msgs) if msg.get("type") == "session_configured"]
        opened = next(
            (i for i, m in enumerate(msgs) if m.get("type") in ("task_started", "task_complete")),
            len(msgs),
        )
        if len(configured) > 1 or any(i > opened for i in configured):
            # A second session (or one configured after a task began): its running total is
            # its own, not the first's continued, and their sum is not placed turn by turn.
            raise UsageUnreadable(
                "more than one Codex session: each session's running total is its own"
            )
        if configured:
            # The session's own configured model is the one its tokens are; one that names no
            # model (missing, empty, not a string) leaves the launcher's choice the stay's.
            named = msgs[configured[0]].get("model")
            model = named if isinstance(named, str) and named.strip() else None
        # Codex's prelude (its `session_configured`, a token count with no data before any
        # turn) holds no tokens: the first task event or measured count opens the stream.
        first = next(
            (
                e
                for e in legacy
                if e["msg"].get("type") in ("task_started", "task_complete")
                or (e["msg"].get("type") == "token_count" and _measured(e["msg"]))
            ),
        )
        if first["msg"].get("type") != "task_started" or first.get("id") != "0":
            # The worker keeps only the end of a long output: a stream not opening with its
            # first task's start (the first submission's, id "0") was cut, its first count
            # holding turns that are not there (a later task's running total among them).
            raise UsageUnreadable("the output was cut before its first task started")
        open_task = False  # whether a task started and has not completed
        own = False  # whether the open task gave a measured token count of its own
        last: list[int] = []  # the last measured running total a task gave
        task: Any = None  # the submission id of the open task's start
        prior: Any = None  # the last usage the last measured count gave
        shut = False  # whether the session shut down (`shutdown_complete`)
        used: set[Any] = set()  # the submission ids the tasks started with
        for event in legacy:
            msg = event["msg"]
            kind = msg.get("type")
            if kind == "token_count" and not _measured(msg):
                continue  # no count, or Codex's all-zero default: no data, no task's tokens
            if kind == "shutdown_complete":
                if open_task:
                    # The session ended with its task open: a completion after it completes
                    # no task of that session, and the task's tokens may be short in its counts.
                    raise UsageUnreadable(
                        "the session shut down before its task completed: its counts are not "
                        "the task's"
                    )
                shut = True
                continue
            if kind == "turn_aborted":
                # The open task was aborted (interrupted): it never completed, so a completion
                # after it is no answer of that task's, and its tokens may be short in its
                # counts (a request cut off may never have been counted).
                raise UsageUnreadable(
                    "a task was aborted: it never completed, its counts are not its turns'"
                )
            if shut and kind in ("task_started", "task_complete"):
                # A task event after the session ended belongs to no task of that session (a
                # count after it is outside every task: checked below like any other).
                raise UsageUnreadable(
                    f"a {kind} after the session shut down: it is no task of that session's"
                )
            if kind in ("task_started", "task_complete", "token_count") and not _named(event):
                # An empty, missing or non-string submission id names no submission: nothing
                # ties this start, count or completion to a task (two such ids would compare
                # equal and pass another submission's tokens off as the open task's).
                raise UsageUnreadable(
                    f"a {kind} names no submission: it cannot be placed in a task"
                )
            if kind == "task_complete" and open_task and event.get("id") != task:
                # Another submission's completion: the open task's own never came, so its
                # tokens may be short in its counts, and this one completes no task seen.
                raise UsageUnreadable(
                    "a task completed for another submission than the one started: the "
                    "started task never completed"
                )
            if kind == "task_started":
                task = event.get("id")
                if task in used:
                    # A start reusing a submission id a task already started with: a later
                    # count or completion with that id ties to neither task alone.
                    raise UsageUnreadable(
                        "a task started with a submission id already used: its counts cannot "
                        "be placed in one task"
                    )
                used.add(task)
                if open_task:
                    # A task that never completed before the next started: its tokens may
                    # be short in its counts, and a later total does not place them.
                    raise UsageUnreadable(
                        "a task never completed before the next started: its counts are not "
                        "its turns'"
                    )
                open_task, own = True, False
            elif kind == "task_complete":
                if not open_task or not own:
                    # A task that completed without a measured count of its own (a count
                    # after its completion, or Codex's all-zero default, is none) leaves its
                    # turns merged into the next count's difference, their cache writes
                    # placed on the sum, or an earlier task's total standing for the stay's.
                    raise UsageUnreadable(
                        "a task gave no token count of its own: its turns cannot be placed "
                        "turn by turn"
                    )
                open_task = False
            elif kind == "token_count":
                found = msg.get("info")
                total = _counts(found["total_token_usage"])
                if open_task and event.get("id") != task:
                    # Another submission's count while this task is open: it measures that
                    # submission's turns, not this task's, which then has no count of its own.
                    raise UsageUnreadable(
                        "a token count of another submission than the open task's: the task "
                        "gave no token count of its own"
                    )
                own_last = found.get("last_token_usage") if isinstance(found, dict) else None
                if total == last:
                    # The running total unmoved: a repeat of the count before (Codex repeats a
                    # count, its `last_token_usage` too), no measurement of this task's own. One
                    # whose last usage is not the count's before is no repeat: a request it
                    # measured is not in the total, or the two contradict. Unreadable, in a
                    # task or outside every task alike.
                    if isinstance(own_last, dict) and (
                        not isinstance(prior, dict) or _counts(own_last) != _counts(prior)
                    ):
                        raise UsageUnreadable(
                            "a token count repeats the running total with another last usage: "
                            "the two contradict"
                        )
                    continue
                if open_task:
                    _covered(total, last, own_last)
                    own, last, prior = True, total, own_last
                elif total != last:
                    # A count outside every task that moves the running total: its tokens are
                    # no task's, and taking them (or not) changes the stay's.
                    raise UsageUnreadable(
                        "a token count outside every task moved the running total: its "
                        "tokens are no task's"
                    )
        # A count outside every task repeats the last task's (checked above): it adds nothing.
        running = [total for total in running if any(total)]  # Codex's default: no data
        return _parsed(_whole(running, events), model)
