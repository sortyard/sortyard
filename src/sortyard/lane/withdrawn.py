"""A withdrawn item's pull request is closed, with a comment giving the reason (12-08 trial).

Seen in the I123 trial: withdrawing an item left its pull request open, so the repository kept
a dozen open pull requests of work that had ended (#256, #252, #242, ...), each looking like
work in flight. Now a loop beside the observer finds each withdrawn item whose record left its
pull request open (`left_open.pull_state` "open" and its `pull_number`, as the record step
stores them) and acts on that pull request, by its number: it comments with why the item was
withdrawn, then closes it (the branch is kept: a re-admission may start from it). A pull request
found closed or merged by then is left as it is.

What was done is kept in `sortyard.withdrawn_pull` (migration 0028), one row per item: the
comment's delivery, so a retried close never posts it twice, and the end. Items withdrawn before
this existed are closed by the same pass, once. A GitHub error leaves the item for a later pass,
behind the items not tried as recently. Nothing is added to the item's timeline: its last Event
stays the one that ended it.

The same loop closes the pull request an attempt left when its item started over (SY-DEC-049):
the record step wrote it to `sortyard.attempt_pull` (migration 0061) with the branch and why, and
it is closed the same way, with one line that says so. Its branch is kept too. One that was merged
meanwhile put on the base what the new attempt builds again: that is escalated on the item, once.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from sortyard.kernel.ledger import Ledger
from sortyard.kernel.states import NOT_CLOSER
from sortyard.lane.github import GitHub, GitHubError, branch_of

log = logging.getLogger(__name__)

#: The most items one pass looks at; the rest wait for the next.
PASS_ITEMS = 20
#: The longest reason a comment quotes.
REASON_LIMIT = 2000

# The withdrawn items whose record left an open pull request and that are not done, the ones
# never tried first, then the least recently tried.
_OPEN_LEFT = (
    "SELECT r.workspace_id, r.item_id, r.detail->'left_open', e.doc->'facts'->'decision',"
    "       w.commented_at IS NOT NULL"
    " FROM sortyard.item AS i"
    " JOIN sortyard.item_run AS r"
    "   ON (r.workspace_id, r.item_id) = (i.workspace_id, i.id) AND r.state = i.state"
    " LEFT JOIN sortyard.event AS e ON e.id = r.event_id"
    " LEFT JOIN sortyard.withdrawn_pull AS w"
    "   ON (w.workspace_id, w.item_id) = (i.workspace_id, i.id)"
    " WHERE i.state = 'withdrawn' AND r.detail->'left_open'->>'pull_state' = 'open'"
    "   AND jsonb_typeof(r.detail->'left_open'->'pull_number') = 'number'"
    "   AND w.done_at IS NULL"
    " ORDER BY w.attempted_at NULLS FIRST, r.entered_at LIMIT %s"
)
_TRIED = (
    "INSERT INTO sortyard.withdrawn_pull (workspace_id, item_id, pull_number)"
    " VALUES (%s, %s, %s) ON CONFLICT (workspace_id, item_id) DO UPDATE SET attempted_at = now()"
)
_COMMENTED = (
    "UPDATE sortyard.withdrawn_pull SET commented_at = now()"
    " WHERE (workspace_id, item_id) = (%s, %s)"
)
_DONE = (
    "UPDATE sortyard.withdrawn_pull SET done_at = now(), closed = %s"
    " WHERE (workspace_id, item_id) = (%s, %s)"
)

# The same of the attempts that ended as their item started over.
_ATTEMPT_LEFT = (
    "SELECT workspace_id, item_id, attempt, repository, branch, reason, commented_at IS NOT NULL,"
    "       left_at < now() - %s::interval"
    " FROM sortyard.attempt_pull WHERE done_at IS NULL"
    " ORDER BY attempted_at NULLS FIRST, item_id, attempt LIMIT %s"
)
_ATTEMPT_SET = (
    "UPDATE sortyard.attempt_pull SET {set} WHERE (workspace_id, item_id, attempt) = (%s, %s, %s)"
)

#: How long after an attempt ended a branch with no pull request is still looked at: well past any
#: request to open one that was on its way, and GitHub's own listing of it.
SETTLED = "15 minutes"

Connect = Callable[[], Any]
#: The one redaction (sortyard.redaction.masked), handed in by the service: text with every
#: credential-shaped string replaced. Without one, no reason text is published.
Mask = Callable[[Any], Any]


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def reason_of(decision: Any, mask: Mask | None = None) -> str:
    """Why the item was withdrawn, from its withdrawing decision, masked by the one redaction:
    the person's reason when a request asked for it, else the question the decision answered
    (where the item was and what happened there)."""
    decision = _mapping(decision)
    question = _mapping(decision.get("question"))
    said = _mapping(question.get("request")).get("reason")
    if isinstance(said, str) and said.strip():
        return _shown(said.strip(), mask)
    evidence = _mapping(question.get("detail")).get("reason")
    if question.get("outcome") == NOT_CLOSER and isinstance(evidence, str):
        return _shown(f"no attempt came closer to merging: {evidence}.", mask)
    asked = _mapping(_mapping(question.get("detail")).get("question")) or question
    what = asked.get("outcome") or asked.get("action") or asked.get("cause") or "a decision"
    where = asked.get("state") or question.get("state") or "its last state"
    source = decision.get("source") or "the decision service"
    if asked.get("action") == "unanswered" or question.get("action") == "unanswered":
        return "Nobody answered its escalation by its limit."
    return _shown(f"Withdrawn by {source} after {where}: {what}.", mask)


def _shown(text: str, mask: Mask | None) -> str:
    if mask is None:
        return "(withheld: this kernel has no redaction to publish it through)"
    return str(mask(text))[:REASON_LIMIT]


def comment_of(item: str, branch: str, reason: str) -> str:
    return (
        f"Sortyard withdrew item `{item}`, so this pull request is closed without merging.\n\n"
        f"Reason: {reason}\n\n"
        f"The branch `{branch}` is kept: work admitted again under a new id may start from it."
    )


def started_over(item: str, attempt: int, branch: str, reason: str) -> str:
    return (
        f"Sortyard closed this pull request without merging: {reason}. Item `{item}` starts over"
        f" from the base as attempt {attempt + 1}; the branch `{branch}` is kept."
    )


class PullCloser:
    """Closes the open pull request each withdrawn item, and each attempt that ended as its item
    started over, left, with a comment giving why."""

    def __init__(self, github: GitHub, connect: Connect, mask: Mask | None = None) -> None:
        self._github, self._connect, self._mask = github, connect, mask

    def run_pass(self) -> int:
        """One pass; how many items were done (closed, or found closed already)."""
        try:
            with self._connect() as conn:
                rows = conn.execute(_OPEN_LEFT, (PASS_ITEMS,)).fetchall()
        except Exception as error:  # before migration 0028, or the database is away
            log.warning("withdrawn pull pass failed: %s", type(error).__name__)
            return 0
        done = 0
        for tenant, item, left, decision, commented in rows:
            try:
                done += self.close(str(tenant), str(item), left, decision, bool(commented))
            except GitHubError as error:
                log.warning("the pull request of %s not closed: %s", item, error)
            except Exception as error:
                log.warning("the pull request of %s not closed: %s", item, type(error).__name__)
        return done + self._attempts()

    def _attempts(self) -> int:
        """The pull requests of the attempts that ended; how many were done."""
        try:
            with self._connect() as conn:
                rows = conn.execute(_ATTEMPT_LEFT, (SETTLED, PASS_ITEMS)).fetchall()
        except Exception as error:  # before migration 0061, or the database is away
            log.warning("ended attempts' pull pass failed: %s", type(error).__name__)
            return 0
        done = 0
        for tenant, item, attempt, repository, branch, reason, commented, settled in rows:
            key = (tenant, item, attempt)
            try:
                self._set("attempted_at = now()", key)  # a failure puts it behind the others
                token = self._github.token(repository, {"pull_requests": "write"})
                found = self._github.find_pull(token, repository, branch)
                if found is None and not settled:
                    continue  # none yet: looked at again
                open_now = found is not None and found.open
                if found is not None and open_now:
                    if not commented:
                        said = started_over(item, attempt, branch, _shown(reason, self._mask))
                        self._github.comment(token, repository, found.number, said)
                        self._set("commented_at = now()", key)
                    self._github.close_pull(token, repository, found.number)
                elif found is not None and found.merged:
                    self._merged(tenant, item, attempt, f"{repository}#{found.number}")
                self._set("done_at = now(), closed = " + str(open_now).lower(), key)
                done += 1
            except GitHubError as error:
                log.warning("the pull request %s of %s left not closed: %s", branch, item, error)
            except Exception as error:
                why = type(error).__name__
                log.warning("the pull request %s of %s left not closed: %s", branch, item, why)
        return done

    def _merged(self, tenant: str, item: str, attempt: int, pull: str) -> None:
        """Escalate that the pull request of an attempt the item left was merged: one Event per
        attempt, on the item's stay as it is now, however often it is seen."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT sequence, state, reason FROM sortyard.item"
                " WHERE (workspace_id, id) = (%s, %s)",
                (tenant, item),
            ).fetchone()
        now = datetime.now(UTC).isoformat()
        stay = {"tenant": tenant, "item": item, "sequence": row[0], "state": row[1]}
        stay |= {"reason": row[2], "entered_at": now, "cause": "escalation"}
        said = f"attempt {attempt} was left, but its pull request {pull} was merged"
        episode = f"attempt-merged:{item}:{attempt}"
        Ledger(self._connect).escalate(stay, {"attempt_merged": said}, episode)

    def _set(self, what: str, key: tuple[Any, ...]) -> None:
        with self._connect() as conn:
            conn.execute(_ATTEMPT_SET.format(set=what), key)

    async def run(
        self, interval: float, sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep
    ) -> None:
        while True:
            await asyncio.to_thread(self.run_pass)
            await sleep(interval)

    def close(self, tenant: str, item: str, left: Any, decision: Any, commented: bool) -> int:
        left = _mapping(left)
        repository, number = str(left.get("repository") or ""), left.get("pull_number")
        if "/" not in repository or not isinstance(number, int):
            return 0
        branch = str(left.get("branch") or branch_of(item))
        with self._connect() as conn:  # tried now: a failure puts it behind the others
            conn.execute(_TRIED, (tenant, item, number))
        token = self._github.token(repository, {"pull_requests": "write"})
        found = self._github.pull(token, repository, number)  # the one the item left
        if found.open:
            if not commented:
                body = comment_of(item, branch, reason_of(decision, self._mask))
                self._github.comment(token, repository, number, body)
                with self._connect() as conn:
                    conn.execute(_COMMENTED, (tenant, item))
            self._github.close_pull(token, repository, number)
        with self._connect() as conn:
            conn.execute(_DONE, (found.open, tenant, item))
        return 1
