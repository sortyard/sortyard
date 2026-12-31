"""What an item's reviews found, in counts, on its pull request (sy-review-result-on-the-pull).

Looking at a pull request on GitHub there was no sign that it was reviewed: the findings stay in
Sortyard, and a repository may be public, so their words must not go there. Now a loop beside the
observer keeps ONE comment on the pull request of each item that was reviewed, made when its first
review ends and edited after each later one: a line for each review (the commit, how many findings
by kind, and after a fix how many were answered and how many are open), then whether the item goes
on, waits for a person or merged, and a link to it in the console (`SORTYARD_CONSOLE_URL`).

**Nothing anyone wrote is in it** (R7), nor read for it. The stays come through the item's redacted
findings path (`handlers.finding_stays`), so no key, file or text of a finding, no reason and no
direction reaches this module: the text is made of fixed words from numbers, the kinds of
`KINDS`, states and commit ids. The rounds are the ones getItemFindings serves
(`handlers.finding_rounds`); which findings are open is told by their places in the lists the
kernel recorded. A finding is open until a review says a fix answered it or a person closed it,
those outside the item's scope too, which no fix is sent. With no key to compare, one that two
reviews each noticed outside it counts for each of them (`review_lines`).

**It holds nothing up.** No item waits for it and nothing is added to an item's timeline. When
GitHub refuses or is away the item goes on; the whole comment is written again when the item next
moves, or after `RETRY_AFTER`. `sortyard.review_comment` (migration 0061) keeps the comment's id
with the item, so an edit needs no search. Only a create that got no answer, or an edit GitHub
answered with 404, is looked for on the pull request, by this App's own login: another is made
only once the first is known not to be there, so there is never a second comment.

A lane file turns it off for a project (`review-comment-off`). It is not a kernel package
(SY-DEC-048): it reads the records the kernel keeps and writes through the kernel's GitHub port.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import urllib.parse
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import Any

from psycopg.rows import dict_row

from sortyard.api import handlers
from sortyard.kernel.capabilities import Lane
from sortyard.kernel.item import NEED, PERSON_OWNER
from sortyard.kernel.policy import FULL_REVIEW
from sortyard.lane.github import GitHub, GitHubError

log = logging.getLogger(__name__)

#: The kinds the comment names, in its order; a finding of any other, or of none, is `OTHER`.
OTHER = "other"
KINDS = ("security", "data-loss", OTHER)
#: What the comment begins with (not shown on GitHub): how one whose id was lost is found again.
MARKER = "<!-- sortyard:review-result -->"
#: The most items one pass writes for; the rest wait for the next.
PASS_ITEMS = 20
#: When a comment that failed is tried again though its item has not moved, and for how long.
RETRY_AFTER, RETRY_FOR = "10 minutes", "1 day"
#: The one pass at a time, over every kernel on this database (an advisory lock).
LOCK = "sortyard.review_comment"

# The items a review of which has ended that moved since the loop last looked at them, or whose
# comment failed. A decision is answered in the pass that asks it, so what it leads to is said.
_TO_WRITE = (
    "SELECT i.workspace_id, i.id, i.project_id, i.sequence, i.state, i.state_kind, i.owner,"
    "       s.repository, s.lane"
    " FROM sortyard.item AS i"
    " JOIN sortyard.item_spec AS s ON (s.workspace_id, s.item_id) = (i.workspace_id, i.id)"
    " LEFT JOIN sortyard.review_comment AS c"
    "   ON (c.workspace_id, c.item_id) = (i.workspace_id, i.id)"
    " WHERE (c.item_id IS NULL OR c.sequence < i.sequence"
    f"        OR (c.failed AND c.tried_at < now() - interval '{RETRY_AFTER}'"
    f"            AND i.entered_at > now() - interval '{RETRY_FOR}'))"
    "   AND i.state_kind <> 'decision'"
    "   AND EXISTS (SELECT 1 FROM sortyard.item_run AS r"
    "     WHERE (r.workspace_id, r.item_id) = (i.workspace_id, i.id)"
    "       AND r.from_state = 'reviewing')"
    " ORDER BY c.tried_at NULLS FIRST, i.entered_at LIMIT %s"
)
# Marked failed until it is done, so a kernel stopped in between tries it again.
_TRIED = (
    "INSERT INTO sortyard.review_comment AS c (workspace_id, item_id, sequence, failed)"
    " VALUES (%s, %s, %s, true) ON CONFLICT (workspace_id, item_id) DO UPDATE"
    " SET sequence = EXCLUDED.sequence, failed = true, tried_at = now()"
    " RETURNING c.pull_number, c.comment_id, c.creating, c.written"
)
_CREATING = (
    "UPDATE sortyard.review_comment SET pull_number = %s, comment_id = NULL, creating = %s"
    " WHERE (workspace_id, item_id) = (%s, %s)"
)
_WRITTEN = (
    "UPDATE sortyard.review_comment SET pull_number = %s, comment_id = %s, creating = false,"
    " written = %s, failed = false WHERE (workspace_id, item_id) = (%s, %s)"
)
_NOTHING = (
    "UPDATE sortyard.review_comment SET failed = false WHERE (workspace_id, item_id) = (%s, %s)"
)

Connect = Callable[[], Any]


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _kinds(findings: Iterable[Mapping[str, Any]]) -> Counter[str]:
    """How many of a round's findings are of each kind."""
    return Counter(each["kind"] or OTHER for each in findings)


def _counted(kinds: Mapping[str, int]) -> str:
    """` (1 security, 2 other)`; nothing for no finding."""
    said = [f"{kinds[kind]} {kind}" for kind in KINDS if kinds.get(kind)]
    return f" ({', '.join(said)})" if said else ""


def _places(value: Any, sent: Sequence[Any]) -> list[int]:
    """The places a review of a fix's diff recorded, of the findings `sent` to that fix."""
    places = value if isinstance(value, list) else []
    return [p for p in places if type(p) is int and 0 <= p < len(sent)]


def review_lines(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    """A line for each review of an item, from its redacted stays (`handlers.finding_stays`).

    What is open is kept as two groups. `asked`: the findings a fix is asked for, which each
    review tells anew: a verify round lists all that are left; a review of a fix's diff judges
    the ones sent to it by their places, and tells again those it raises again; any other
    review is what it found. `noticed`: those no fix is asked for, which stay; a review of the
    whole change tells them again, so each kind is then the larger of the two counts."""
    details = {row["sequence"]: _mapping(row["detail"]) for row in rows}
    causes = {row["sequence"]: row["cause"] for row in rows}
    lines: list[str] = []
    sent: list[dict[str, Any]] = []  # the last verdict's findings, which a fix is checked for
    asked: list[dict[str, Any]] = []
    noticed: Counter[str] = Counter()
    settled: set[int] = set()  # the places of the verify record already said to be fixed
    fixed = False  # a fix ended since the last review
    for each in handlers.finding_rounds(rows):
        if each["kind"] == "fix":
            fixed = True
            continue
        report, after = details[each["sequence"]], details.get(each["sequence"] + 1, {})
        cause = causes.get(each["sequence"] + 1)
        held, beside = each["findings"], _kinds(each.get("noticed", []))
        judged = _mapping(after.get("fix_diff"))
        answered: int | None = None  # how many of the findings sent to the fix it answered
        if judged:
            answered = len(_places(judged.get("answered"), sent))
            # Raised again, a finding is in this review's own lists, and counted there.
            again = _places(judged.get("unanswered"), sent)[len(held) + beside.total() :]
            asked = [sent[p] for p in [*again, *_places(judged.get("unknown"), sent)]] + held
        elif "recorded" in each:  # a verify round: its bits are of every fix so far
            now = {f["index"] for f in each["recorded"] if f["fixed"]}
            answered, settled, asked = len(now - settled), now, held
        elif cause != "limit":  # a plain retry's approval (its cause) is no verdict
            settled, asked = set(), held
        if report.get(FULL_REVIEW) is True:
            noticed |= beside
        else:
            noticed += beside
        # A finding a person closed (waived, deferred, accepted) after this review is not open.
        still = _kinds(f for f in asked if "closed" not in f) + noticed
        found = _kinds(held) + beside
        total = found.total()
        said = f"{total or 'no'} finding{'' if total == 1 else 's'}{_counted(found)}"
        if dropped := each.get("dropped"):
            said += f" and {dropped} more its report had no room for"
        if fixed or (answered is not None and sent):
            said += "; after the fix"
            said += f" {answered} answered," if answered is not None else ""
            said += f" {still.total()} still open{_counted(still)}"
        if closed := sum("closed" in f for f in held):
            said += f"; {closed} closed by a person"
        lines.append(f"- Review {len(lines) + 1} of {each['head'] or 'the change'}: {said}.")
        if cause != "limit":
            fixed = False
        if cause == "outcome":  # what the next review of a fix's diff numbers its places by
            sent = held
    return lines


def state_line(item: Mapping[str, Any], detail: Mapping[str, Any]) -> str:
    if item["state"] == "merged":
        return "Merged."
    if item["state_kind"] == "terminal":
        return "Closed without merging."
    if item["owner"] == PERSON_OWNER or detail.get("need") == NEED:
        return "It waits for a person."
    return "It goes on: no person is needed now."


def comment_of(
    item: Mapping[str, Any], rows: Sequence[Mapping[str, Any]], console: str
) -> str | None:
    """The whole comment of an item, from its redacted stays (`handlers.finding_stays`); None
    before a review of it gave a result."""
    lines = review_lines(rows)
    if not lines:
        return None
    parts = [MARKER, "**Sortyard reviewed this change**", "\n".join(lines)]
    parts.append(state_line(item, _mapping(rows[-1]["detail"])))
    where = f"{console}/console/items/{urllib.parse.quote(str(item['id']), safe='')}"
    parts.append(f"[Read the findings in the console]({where})")
    return "\n\n".join(parts)


def pull_of(rows: Sequence[Mapping[str, Any]]) -> int | None:
    """The item's pull request: the last one its stays name."""
    numbers = [_mapping(row["detail"]).get("pull") for row in rows]
    return next((n for n in reversed(numbers) if type(n) is int), None)


class ReviewCommenter:
    """Keeps the one comment of its reviews on each reviewed item's pull request."""

    def __init__(
        self,
        github: GitHub,
        connect: Connect,
        lanes: Mapping[str, Lane],
        console: str,
    ) -> None:
        self._github, self._connect, self._console = github, connect, console
        self._off = {(name, p) for name, lane in lanes.items() for p in lane.review_comment_off}

    def run_pass(self) -> int:
        """One pass; how many items it was done with."""
        done = 0
        try:
            with self._connect() as conn:  # held for the pass: the lock ends with it
                conn.autocommit = True
                taken = conn.execute(
                    "SELECT pg_try_advisory_lock(hashtextextended(%s, 0))", (LOCK,)
                ).fetchone()
                if not taken[0]:
                    return 0  # another kernel's pass
                with conn.cursor(row_factory=dict_row) as cursor:
                    items = cursor.execute(_TO_WRITE, (PASS_ITEMS,)).fetchall()
                for item in items:
                    try:
                        self.write(conn, item)
                        done += 1
                    except GitHubError as error:
                        log.warning("the review comment of %s not written: %s", item["id"], error)
                    except Exception as error:
                        what = type(error).__name__
                        log.warning("the review comment of %s not written: %s", item["id"], what)
        except Exception as error:  # before migration 0061, or the database is away
            log.warning("review comment pass failed: %s", type(error).__name__)
        return done

    async def run(
        self, interval: float, sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep
    ) -> None:
        while True:
            await asyncio.to_thread(self.run_pass)
            await sleep(interval)

    def write(self, conn: Any, item: Mapping[str, Any]) -> None:
        """Write the item's whole comment, unless it says so already."""
        name = (item["workspace_id"], item["id"])
        kept = conn.execute(_TRIED, (*name, item["sequence"])).fetchone()
        on_pull, comment, creating, written = kept
        rows = handlers.finding_stays(conn, *name)
        body, number = comment_of(item, rows, self._console), pull_of(rows)
        off = (item["lane"], item["project_id"]) in self._off
        if off or body is None or number is None:
            conn.execute(_NOTHING, name)
            return
        if number != on_pull:  # its first comment, or its work went on in another pull request
            comment, creating = None, False
        digest = hashlib.sha256(body.encode()).hexdigest()
        if comment is None or digest != written:
            comment = self._put(conn, name, item["repository"], number, comment, creating, body)
        conn.execute(_WRITTEN, (number, comment, digest, *name))

    def _put(
        self,
        conn: Any,
        name: tuple[Any, Any],
        repository: str,
        number: int,
        comment: int | None,
        creating: bool,
        body: str,
    ) -> int:
        """The id of the pull request's comment, which now says `body`."""
        token = self._github.token(repository, {"pull_requests": "write"})
        if comment is None and creating:  # made perhaps, and its answer lost
            comment = self._github.find_comment(token, repository, number, MARKER)
        if comment is not None:
            try:
                self._github.edit_comment(token, repository, comment, body)
                return comment
            except GitHubError as error:
                if error.status != 404:
                    raise
                # Deleted, or only refused: made again only when the pull request's comments,
                # read whole, do not have it. This raises when they cannot be read.
                found = self._github.find_comment(token, repository, number, MARKER, comment)
                if found == comment:
                    raise
                if found is not None:
                    self._github.edit_comment(token, repository, found, body)
                    return found
        conn.execute(_CREATING, (number, True, *name))
        try:
            return self._github.comment(token, repository, number, body)
        except GitHubError as error:
            if 400 <= error.status < 500:  # refused: none was made
                conn.execute(_CREATING, (number, False, *name))
            raise
