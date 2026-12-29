"""What a review found, masked for who may answer the item (SY-DEC-049, amends R7).

A review's findings and a fix's answers stay on the item as their Jobs reported them: the workflow
matches a re-raised finding by its key and judges its scope by its anchor, so no mask touches
those records (R9). This loop of the kernel service, beside the findings filer, writes a copy of
their words (each finding's key, file and text, each answer's reason, a delivery review's reason)
to `sortyard.finding_words`,
and getItemFindings alone serves that copy. It is done here because this service can read what the
lanes' secrets are (it launches their Jobs) and the API cannot: every secret a lane file, a
provider template or the worker configuration names, each Secret imported whole and every value
the credential store still holds, replaced ones too, is masked, whether or not the Job that wrote
the text was given it, and so is every credential-shaped text (`sortyard.redaction`). When one of
them cannot be read nothing is copied: the API says the words are withheld, and the next pass
tries again. Once a replaced credential's old value is deleted, the words of a Job that began before
then may quote it and nothing can tell: those not copied before stay withheld. When that Job began
settles it, never when the item did (`Stays.began`).

A stay recorded before this loop existed is copied like any other. Values are held for one pass
and are never logged, raised or stored.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import re
import urllib.parse
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
from datetime import datetime
from typing import Any, NamedTuple

from psycopg.types.json import Jsonb

from sortyard import redaction
from sortyard.kernel.capabilities import Lane
from sortyard.lane.worker import WorkerConfig
from sortyard.services.command_run import TELLING, _forms, _Redactor
from sortyard.services.worker import SHOWN_AS_IS

log = logging.getLogger("sortyard.finding_words")

#: The lists of findings a stay's detail may hold (`sortyard.api.handlers.FOUND`).
LISTS = ("findings", "new", "noticed", "recorded", "outside")
#: Those of them a review Job's own stay gets as it ends; any other came with the stay's entry.
OWN = ("new", "noticed", "outside")
#: What says a detail holds a delivery review's result, whose reason is then a reviewer's words.
DISPOSED = "disposition"
#: What of a finding is copied, and the most characters of each text, counted once it is masked.
WORDS, LIMIT = ("key", "file", "text"), 4000
#: The stays one pass copies: the newest first, so a stopped item never waits for the old ones.
BATCH = 200
#: The characters a finding's key is cut to (`sortyard.services.worker._finding`), less the most
#: a suffix that made it unique took of them: a key this long may end in the start of a secret.
KEY_CUT = 76

#: The stays with words and no copy of them as they are now.
_DUE = (
    "SELECT r.workspace_id, r.item_id, r.sequence, md5(r.detail::text), r.detail"
    " FROM sortyard.item_run AS r LEFT JOIN sortyard.finding_words AS w"
    "   ON (w.workspace_id, w.item_id, w.sequence) = (r.workspace_id, r.item_id, r.sequence)"
    " WHERE r.detail ?| %s AND w.made_of IS DISTINCT FROM md5(r.detail::text)"
    " ORDER BY r.entered_at DESC LIMIT %s"
)
#: A copy made of the same detail already is kept: a secret known then may be gone now.
_KEEP = (
    "INSERT INTO sortyard.finding_words AS w"
    " (workspace_id, item_id, sequence, made_of, words) VALUES (%s, %s, %s, %s, %s)"
    " ON CONFLICT (workspace_id, item_id, sequence) DO UPDATE SET"
    " words = excluded.words, made_of = excluded.made_of, made_at = now()"
    " WHERE w.made_of <> excluded.made_of"
)
#: The last time the old value of a replaced credential was deleted.
_GONE = "SELECT max(gone_at) FROM sortyard.credential_gone"
_STAYS = (
    "SELECT sequence, state, dispatch, entered_at, detail FROM sortyard.item_run"
    " WHERE (workspace_id, item_id) = (%s, %s) AND sequence <= %s ORDER BY sequence"
)
#: What stands for a text that can no longer be cleared.
UNCLEARED = {"uncleared": True}

#: A `name=value` or `name: value` line of a structured secret.
_PAIR = re.compile(r"^[ \t]*(?:export )?[\"']?[\w.-]+[\"']?[ \t]*[=:][ \t]*(\S.*?)[ \t\r]*$", re.M)
#: The same wherever it stands in a line (a connection string's), and as a netrc file has it.
_INNER_PAIR = re.compile(r"[\w.-]+[\"']?\s*[=:]\s*[\"']?([^\s\"',;&]+)")
_NETRC = re.compile(r"\b(login|password|account)\s+(\S+)")
#: What parts a structured secret, and the least characters of a part that is taken for a secret
#: by its look alone (it holds a letter and a digit).
_APART, OPAQUE = re.compile(r"[\s\"'`=:,;@/?&#<>(){}\[\]|]+"), 12
_BASE64 = re.compile(r"[A-Za-z0-9+/_-]{8,}={0,2}")
#: A token's shape in a slug (lower case, every other character a dash), and the start of one
#: that a cut left at a text's end: too short for `redaction`'s own patterns.
_SLUG = re.compile(
    r"(?<![a-z0-9])(?:"
    r"(?:gh[pousr]|github-pat|glpat|sy[a-z]?|sk|xox[abposr])-(?:[a-z0-9]+-)*?[a-z0-9]{16,}[a-z0-9-]*"
    r"|(?:akia|asia)[a-z0-9]{16}|eyj[a-z0-9]{10,}[a-z0-9-]*"
    r"|begin-(?:[a-z0-9]+-)*?private-key.*)"
)
_CUT_TOKEN = re.compile(
    r"(?<![A-Za-z0-9_-])(?:gh[pousr]_|github_pat_|glpat-|sy[a-z]?_|sk-|xox[abposr]-|AKIA|ASIA|eyJ)"
    r"[A-Za-z0-9._-]{4,}\Z"
)


def constituents(value: bytes, depth: int = 6) -> Iterator[bytes]:
    """The secret `value` and each secret inside it: a text quotes a login document's token, or a
    database URL's password, on its own. Looked for in a JSON document, in `name=value` pairs, in
    both parts of a `user:password@`, in a netrc file, in base64 of these and, in whatever form is
    none of them, by what looks opaque. Each counts when it is long enough to tell (TELLING), and
    the password of an address or of a netrc file whatever its length."""
    if len(value.strip()) < TELLING:
        return
    yield value
    try:
        text = value.decode().strip()
    except UnicodeDecodeError:
        return
    if depth == 0:
        return

    def inner(said: str, password: bool = False) -> Iterator[bytes]:
        held = said.encode("utf-8", "surrogatepass")
        if password and len(held.strip()) < TELLING:
            yield held
        yield from constituents(held, depth - 1)

    try:
        left: list[Any] = [json.loads(text)]
    except (ValueError, RecursionError):
        left = []
    if left and isinstance(left[0], dict | list | str):
        while left:
            held = left.pop()
            if isinstance(held, dict):
                left += held.values()
            elif isinstance(held, list):
                left += held
            elif held is not None and not isinstance(held, bool):
                yield from inner(str(held))
        return
    for said in {*_PAIR.findall(text), *_INNER_PAIR.findall(text)}:
        yield from inner(said.strip("\"'"))
    for word in text.split():
        yield from _logins(word, inner)
    if "machine" in text or "default" in text:
        for called, said in _NETRC.findall(text):
            yield from inner(said, called == "password")
    apart = _APART.split(text)
    for part in apart if len(apart) > 1 else ():
        if len(part) >= OPAQUE and re.search(r"[A-Za-z]", part) and re.search(r"[0-9]", part):
            yield part.encode()
    if _BASE64.fullmatch(text):
        padded = text.rstrip("=") + "=" * (-len(text.rstrip("=")) % 4)
        try:
            shown = base64.b64decode(padded, altchars=b"-_" if set(text) & set("-_") else None)
            said = shown.decode()
        except (binascii.Error, ValueError):
            return
        if said.isprintable() or said.lstrip().startswith("{"):
            yield from inner(said)
            user, _, password = said.partition(":")  # as a registry's or a server's login is kept
            yield from (*inner(user), *inner(password))


def _logins(word: str, inner: Callable[..., Iterator[bytes]]) -> Iterator[bytes]:
    """The credentials a URL, or a `user:password@host`, carries: its password, its user (a token
    may stand there, with a password or none) and the values of its query."""
    scheme, _, rest = word.rpartition("://")
    # Up to the last `@` of the host's part, and of the whole: a password may hold a `/`.
    for held in {re.split(r"[/?#]", rest, maxsplit=1)[0], rest}:
        user, colon, password = held.rpartition("@")[0].partition(":")
        if not colon and not scheme:
            continue  # an address of a person, no login
        for said in {password, urllib.parse.unquote(password)} - {""}:
            yield from inner(said, True)
        for said in {user, urllib.parse.unquote(user)}:
            yield from inner(said)
    for _, said in urllib.parse.parse_qsl(rest.partition("?")[2]):
        yield from inner(said)


def _slug(text: str) -> str:
    """`text` as a finding's key would hold it (`sortyard.services.worker._finding`)."""
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


class Mask:
    """Takes the secret `values`, and all credential-shaped text, out of what a model wrote."""

    def __init__(self, values: Iterable[bytes]) -> None:
        parts = {part for value in values for part in constituents(value)}
        forms = _forms(parts)
        self._long = [form for form in forms if len(form) >= TELLING]
        self._short = self._words(form.decode("utf-8", "replace") for form in forms)
        slugs = {_slug(each.decode("utf-8", "replace")) for each in (*parts, *self._long)}
        by_size = sorted(slugs - {""}, key=len, reverse=True)
        self._slugs = [slug.encode() for slug in by_size if len(slug) >= TELLING]
        self._short_slugs = self._words(by_size)

    @staticmethod
    def _words(given: Iterable[str]) -> re.Pattern[str] | None:
        """The values too short to tell inside a longer word: taken out where they stand alone."""
        short = sorted({w for w in given if len(w.encode()) < TELLING}, key=len, reverse=True)
        some = "|".join(re.escape(word) for word in short)
        return re.compile(rf"(?<![A-Za-z0-9])(?:{some})(?![A-Za-z0-9])") if short else None

    @staticmethod
    def _without(
        text: str, forms: list[bytes], short: re.Pattern[str] | None, cut: bool = True
    ) -> str:
        """`text` less `forms`; when it may have been `cut`, less the start of one at its end."""
        data = text.encode("utf-8", "surrogatepass")
        redactor = _Redactor(forms)
        shown = redactor.feed(data, last=True) if cut else redactor.feed(data + b"\0", last=True)
        said = shown.decode("utf-8", "replace")
        said = said if cut else said.removesuffix("\0")
        return short.sub(redaction.MASK, said) if short else said

    def text(self, value: Any) -> str:
        said = self._without("" if value is None else str(value), self._long, self._short)
        said = _CUT_TOKEN.sub(redaction.MASK, str(redaction.masked(said)))
        return said[:LIMIT]

    def key(self, finding: Mapping[str, Any]) -> str:
        """A finding's key: a slug, so its secrets are looked for as slugs. `shown` is what the
        worker, which read the reviewer's own key, says of it: its masked form, or that it held
        nothing to mask. A slug that may hide a credential's syntax and of which nothing is said
        (an earlier worker's) cannot be cleared: a mask alone."""
        slug, shown = str(finding.get("key") or ""), str(finding.get("shown") or "")
        if not shown and redaction.slug_may_hide(slug):
            return redaction.MASK
        given = slug if shown in ("", SHOWN_AS_IS) else shown
        cut = len(given) >= KEY_CUT
        number = re.search(r"-\d+\Z", given) if cut else None  # what made a cut key unique
        base = given[: number.start()] if number else given
        said = _SLUG.sub(redaction.MASK, self._without(base, self._slugs, self._short_slugs, cut))
        said = self.text(said)
        return said if redaction.unreadable(said) or not number else said + number.group()

    def finding(self, found: Mapping[str, Any]) -> dict[str, str]:
        file = {"file": self.text(found["file"])} if found.get("file") else {}
        return {"key": self.key(found), **file, "text": self.text(found.get("text"))}


def reviewed(detail: Mapping[str, Any]) -> str | None:
    """The reason a delivery review gave, where `detail` holds its result: a person-only stop's own
    `reason` is a fixed message, and the reviewer's is beside it
    (`sortyard.lane.worker.REVIEW_REASON`)."""
    reason = detail.get("review_reason") or detail.get("reason")
    return reason if DISPOSED in detail and isinstance(reason, str) else None


def _said(detail: Mapping[str, Any]) -> Iterator[tuple[str, tuple[str, str], Any]]:
    """Each text a Job wrote in a stay's `detail`: the entry it is under, what names it from one
    stay to the next, and the finding or reason itself. Those of `OWN` first."""
    for name in sorted(LISTS, key=lambda name: name not in OWN):
        for found in detail[name] if isinstance(detail.get(name), list) else ():
            if isinstance(found, dict):
                yield name, ("finding", str(found.get("key"))), found
    answers = detail.get("answers")
    reasons = answers.get("reasons") if isinstance(answers, dict) else None
    for n, said in reasons.items() if isinstance(reasons, dict) else ():
        yield "answers", ("reason", str(n)), said
    if (reason := reviewed(detail)) is not None:
        yield DISPOSED, ("delivery", ""), reason


def _plain(said: Any) -> str:
    """The text of a finding or a reason as every copy of it is compared: a later stay may hold
    it with its credential shapes masked."""
    return str(redaction.masked(str((said.get("text") if isinstance(said, dict) else said) or "")))


class Stay(NamedTuple):
    sequence: int
    state: str
    dispatch: int | None
    entered_at: datetime
    detail: Mapping[str, Any]


class Stays(list[Stay]):
    """An item's stays, up to the one whose words are copied."""

    def began(self, named: tuple[str, str], said: Any) -> datetime:
        """When the Job that wrote `said` began. A stay carries what earlier Jobs wrote (a held
        review's findings, those a person sends on, the recorded ones a verify round answers), so
        it is looked for from the item's first stay: the first that holds it, whole or cut, has it
        from the Job of the stay before, or from its own when it is a review's (`OWN`)."""
        text = _plain(said)
        for n, stay in enumerate(self):
            for name, who, held in _said(stay.detail):
                other = _plain(held)
                cut = text and other and (text.startswith(other) or other.startswith(text))
                if who == named and (cut or text == other):
                    own = stay.state == "reviewing" and name in OWN
                    return self._first(self[n if own or n == 0 else n - 1])
        return self[0].entered_at  # held by no stay: as old as the item

    def _first(self, stay: Stay) -> datetime:
        """When the dispatch of `stay` was first entered: a request may have interrupted it."""
        if stay.dispatch is None:
            return stay.entered_at
        return min(each.entered_at for each in self if each.dispatch == stay.dispatch)


def words_of(
    detail: Mapping[str, Any], mask: Mask, known: Callable[[tuple[str, str], Any], bool]
) -> dict[str, Any]:
    """The words of a stay's `detail`, masked: each list of findings by its name, in its order
    (only what is a finding, as the API lists them), the `reasons` by the finding answered, and a
    delivery review's `reason`. One of which `known` says that not every secret it may quote is
    known is `UNCLEARED`."""
    made: dict[str, Any] = {name: [] for name in LISTS if isinstance(detail.get(name), list)}
    for name, named, said in _said(detail):
        shown: Any = UNCLEARED
        if known(named, said):
            shown = mask.finding(said) if isinstance(said, dict) else mask.text(said)
        if name in LISTS:
            made[name].append(shown)
        elif name == DISPOSED:
            made["reason"] = shown
        else:
            made.setdefault("reasons", {})[named[1]] = shown
    return made


def lane_secrets(
    config: WorkerConfig,
    lanes: Mapping[str, Lane],
    read: Callable[[str], Mapping[str, bytes] | None],
    stored: Callable[[], Iterable[Mapping[str, bytes]]] = tuple,
) -> list[bytes]:
    """The value of every secret the lanes know. `read` gives a Secret of the worker namespace
    (None: there is none of that name, so no Job was given it), `stored` the files of each
    credential value the store still holds; what either raises is the caller's:
    with one secret unread no text is clear."""
    templates = config.providers.values()
    names = {name for lane in lanes.values() for name in lane.secrets}
    names.update(config.secrets, *(template.secrets for template in templates))
    keys: dict[str, set[str] | None] = {}  # None: every key of it
    for name in names:
        secret, key = config.secret_ref(name)
        keys.setdefault(secret, set()).add(key)  # type: ignore[union-attr]
    keys.update({secret: None for template in templates for secret in template.env_from})
    found: list[bytes] = []
    for secret, wanted in sorted(keys.items()):
        held = read(secret) or {}
        found += [value for key, value in held.items() if wanted is None or key in wanted]
    for files in stored():
        found += files.values()
    return found


class FindingWords:
    """Copies the words of each stay that has findings or answers, masked."""

    def __init__(self, connect: Callable[[], Any], secrets: Callable[[], Sequence[bytes]]) -> None:
        self._connect, self._secrets = connect, secrets

    def run_pass(self) -> int:
        """One pass; how many stays' words were copied."""
        try:
            with self._connect() as conn:
                due = conn.execute(_DUE, ([*LISTS, "answers", DISPOSED], BATCH)).fetchall()
                if not due:
                    return 0  # the secrets are read only when there is a text to mask
                mask = Mask(self._secrets())
                # Read after the values: one deleted while they were read is among these.
                gone = conn.execute(_GONE).fetchone()[0]
                return sum(self._copy(conn, mask, gone, *stay) for stay in due)
        except Exception as error:  # the database or the cluster is away: the next pass
            log.warning("finding words pass failed: %s", type(error).__name__)
            return 0

    def _copy(
        self,
        conn: Any,
        mask: Mask,
        gone: datetime | None,
        tenant: str,
        item: str,
        sequence: int,
        made_of: str,
        detail: Any,
    ) -> bool:
        """Copy one stay's words, each of a Job that began before the last deletion of a replaced
        credential's value (`gone`) as one that cannot be cleared. A stay that cannot be copied
        never holds back the others."""
        try:
            with conn.transaction():
                stays = Stays()
                if gone is not None:
                    rows = conn.execute(_STAYS, (tenant, item, sequence)).fetchall()
                    stays.extend(Stay(*row) for row in rows)
                words = words_of(
                    detail, mask, lambda *said: gone is None or stays.began(*said) > gone
                )
                conn.execute(_KEEP, (tenant, item, sequence, made_of, Jsonb(words)))
        except Exception as error:
            log.warning("the words of %s/%s not copied: %s", item, sequence, type(error).__name__)
            return False
        return True

    async def run(
        self, interval: float, sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep
    ) -> None:
        while True:
            await asyncio.to_thread(self.run_pass)
            await sleep(interval)
