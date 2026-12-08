"""A withdrawn item's pull request is closed, with a comment giving the reason (12-08 trial).

Seen in the I123 trial: withdrawing an item left its pull request open, so the repository kept
a dozen open pull requests of work that had ended (#256, #252, #242, ...), each looking like
work in flight. Now a loop beside the observer finds each withdrawn item whose record left its
pull request open (`left_open.pull_state` "open", as the record step stores it), comments on the
pull request with why the item was withdrawn, closes it (the branch is kept: a re-admission may
start from it), and appends one Event, transition `pull-closed`, to the item's timeline. That
Event is what marks the item done, so items withdrawn before this existed are closed by the same
pass, once. A pull request found closed or merged already is only recorded. A GitHub error
leaves the item for the next pass.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from psycopg.types.json import Jsonb

from sortyard.kernel.ledger import ACTOR, _digest
from sortyard.lane.github import GitHub, GitHubError, branch_of

log = logging.getLogger(__name__)

PULL_CLOSED = "pull-closed"
#: The most items one pass looks at; the rest wait for the next.
PASS_ITEMS = 20
#: The longest reason a comment quotes.
REASON_LIMIT = 2000

# The withdrawn items whose record left an open pull request and that have no pull-closed Event.
_OPEN_LEFT = (
    "SELECT r.workspace_id, r.item_id, r.detail->'left_open', e.doc->'facts'->'decision'"
    " FROM sortyard.item AS i"
    " JOIN sortyard.item_run AS r"
    "   ON (r.workspace_id, r.item_id) = (i.workspace_id, i.id) AND r.state = i.state"
    " LEFT JOIN sortyard.event AS e ON e.id = r.event_id"
    " WHERE i.state = 'withdrawn' AND r.detail->'left_open'->>'pull_state' = 'open'"
    "   AND NOT EXISTS (SELECT 1 FROM sortyard.event AS x"
    "     WHERE x.object_kind = 'item' AND x.object_id = i.id"
    "       AND x.workspace_id = i.workspace_id AND x.transition = %s)"
    " ORDER BY r.entered_at LIMIT %s"
)
_APPEND_ONCE = "INSERT INTO sortyard.event (doc) VALUES (%s) ON CONFLICT (id) DO NOTHING"

Connect = Callable[[], Any]


def reason_of(decision: Any) -> str:
    """Why the item was withdrawn, from its withdrawing decision: the person's reason when a
    request asked for it, else what the decision service decided on."""
    decision = decision if isinstance(decision, Mapping) else {}
    question = decision.get("question")
    question = question if isinstance(question, Mapping) else {}
    request = question.get("request")
    said = request.get("reason") if isinstance(request, Mapping) else None
    if isinstance(said, str) and said.strip():
        return said.strip()[:REASON_LIMIT]
    if question.get("action") == "unanswered":
        return "Nobody answered its escalation by its limit."
    source = decision.get("source")
    return f"The decision service withdrew it ({source or 'no reason recorded'})."


def comment_of(item: str, branch: str, reason: str) -> str:
    return (
        f"Sortyard withdrew item `{item}`, so this pull request is closed without merging.\n\n"
        f"Reason: {reason}\n\n"
        f"The branch `{branch}` is kept: work admitted again under a new id may start from it."
    )


class PullCloser:
    """Closes the open pull request each withdrawn item left, with a comment giving why."""

    def __init__(self, github: GitHub, connect: Connect) -> None:
        self._github, self._connect = github, connect

    def run_pass(self) -> int:
        """One pass; how many items were done (closed, or found closed already)."""
        try:
            with self._connect() as conn:
                rows = conn.execute(_OPEN_LEFT, (PULL_CLOSED, PASS_ITEMS)).fetchall()
        except Exception as error:
            log.warning("withdrawn pull pass failed: %s", type(error).__name__)
            return 0
        done = 0
        for tenant, item, left, decision in rows:
            try:
                done += self.close(str(tenant), str(item), left, decision)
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

    def close(self, tenant: str, item: str, left: Any, decision: Any) -> int:
        left = left if isinstance(left, Mapping) else {}
        repository = str(left.get("repository") or "")
        branch = str(left.get("branch") or branch_of(item))
        if "/" not in repository:
            return 0
        token = self._github.token(repository, {"pull_requests": "write"})
        found = self._github.find_pull(token, repository, branch)
        reason = reason_of(decision)
        closed = found is not None and found.open
        if found is not None and found.open:
            self._github.comment(token, repository, found.number, comment_of(item, branch, reason))
            self._github.close_pull(token, repository, found.number)
        facts = {
            "repository": repository,
            "branch": branch,
            "pull_number": found.number if found is not None else None,
            "closed": closed,  # false: it was closed or merged already, or there was none
            "reason": reason,
        }
        with self._connect() as conn:
            conn.execute(_APPEND_ONCE, [Jsonb(_event(tenant, item, facts))])
        return 1


def _event(tenant: str, item: str, facts: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": f"item-{_digest(tenant, item)}-{PULL_CLOSED}",
        "workspace_id": tenant,
        "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "actor": dict(ACTOR),
        "object": {"kind": "item", "id": item},
        "transition": {"name": PULL_CLOSED, "from": "withdrawn", "to": "withdrawn"},
        "facts": dict(facts),
        "refs": [],
    }
