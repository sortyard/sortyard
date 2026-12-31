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
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from sortyard.kernel.item import FIX_ROUNDS_SPENT
from sortyard.lane.github import GitHub, GitHubError, branch_of

log = logging.getLogger(__name__)

#: The most items one pass looks at; the rest wait for the next.
PASS_ITEMS = 20
#: The longest reason a comment quotes.
REASON_LIMIT = 2000

# The withdrawn items whose record left an open pull request and that are not done, the ones
# never tried first, then the least recently tried. An item withdrawn with its fix rounds spent
# is one by its rule, whatever its table calls the state.
_OPEN_LEFT = (
    "SELECT r.workspace_id, r.item_id, r.detail->'left_open', e.doc->'facts'->'decision',"
    "       w.commented_at IS NOT NULL, r.detail->>'rule'"
    " FROM sortyard.item AS i"
    " JOIN sortyard.item_run AS r"
    "   ON (r.workspace_id, r.item_id) = (i.workspace_id, i.id) AND r.state = i.state"
    " LEFT JOIN sortyard.event AS e ON e.id = r.event_id"
    " LEFT JOIN sortyard.withdrawn_pull AS w"
    "   ON (w.workspace_id, w.item_id) = (i.workspace_id, i.id)"
    " WHERE (i.state = 'withdrawn' OR (i.state_kind = 'terminal' AND r.detail->>'rule' = %s))"
    "   AND r.detail->'left_open'->>'pull_state' = 'open'"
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


#: All that is said on the pull request of an item withdrawn with its fix rounds spent
#: (sy-two-rounds-then-out): fixed words, nothing of what a review wrote.
SPENT_COMMENT = (
    "Sortyard closed this pull request: the change did not get through review in its fix rounds."
    " The branch is kept."
)


class PullCloser:
    """Closes the open pull request each withdrawn item left, with a comment giving why."""

    def __init__(self, github: GitHub, connect: Connect, mask: Mask | None = None) -> None:
        self._github, self._connect, self._mask = github, connect, mask

    def run_pass(self) -> int:
        """One pass; how many items were done (closed, or found closed already)."""
        try:
            with self._connect() as conn:
                rows = conn.execute(_OPEN_LEFT, (FIX_ROUNDS_SPENT, PASS_ITEMS)).fetchall()
        except Exception as error:  # before migration 0028, or the database is away
            log.warning("withdrawn pull pass failed: %s", type(error).__name__)
            return 0
        done = 0
        for tenant, item, left, decision, commented, rule in rows:
            try:
                done += self.close(str(tenant), str(item), left, decision, bool(commented), rule)
            except GitHubError as error:
                log.warning("the pull request of %s not closed: %s", item, error)
            except Exception as error:
                log.warning("the pull request of %s not closed: %s", item, type(error).__name__)
        return done

    async def run(
        self, interval: float, sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep
    ) -> None:
        while True:
            await asyncio.to_thread(self.run_pass)
            await sleep(interval)

    def close(
        self, tenant: str, item: str, left: Any, decision: Any, commented: bool, rule: Any = None
    ) -> int:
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
                body = (
                    SPENT_COMMENT
                    if rule == FIX_ROUNDS_SPENT
                    else comment_of(item, branch, reason_of(decision, self._mask))
                )
                self._github.comment(token, repository, number, body)
                with self._connect() as conn:
                    conn.execute(_COMMENTED, (tenant, item))
            self._github.close_pull(token, repository, number)
        with self._connect() as conn:
            conn.execute(_DONE, (found.open, tenant, item))
        return 1
