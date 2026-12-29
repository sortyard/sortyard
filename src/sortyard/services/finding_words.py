"""What a review found, masked for who may answer the item (SY-DEC-049, amends R7).

A review's findings and a fix's answers stay on the item as their Jobs reported them: the workflow
matches a re-raised finding by its key and judges its scope by its anchor, so no mask touches
those records (R9). This loop of the kernel service, beside the findings filer, writes a copy of
their words (each finding's key, file and text, each answer's reason) to `sortyard.finding_words`,
and getItemFindings alone serves that copy. It is done here because this service can read what the
lanes' secrets are (it launches their Jobs) and the API cannot: every secret a lane file, a
provider template or the worker configuration names, each Secret imported whole and every value
the credential store still holds, replaced ones too, is masked, whether or not the Job that wrote
the text was given it, and so is every credential-shaped text (`sortyard.redaction`). When one of
them cannot be read nothing is copied: the API says the words are withheld, and the next pass
tries again. When a credential was replaced since the item began and its old value is deleted, the
item's words may quote it and nothing can tell: those not copied before then stay withheld.

A stay recorded before this loop existed is copied like any other. Values are held for one pass
and are never logged, raised or stored.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import re
import urllib.parse
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
from datetime import datetime
from typing import Any

from cryptography.exceptions import InvalidTag
from psycopg.types.json import Jsonb

from sortyard import redaction
from sortyard.kernel.capabilities import Lane
from sortyard.lane import sealed
from sortyard.lane.worker import WorkerConfig
from sortyard.services.command_run import TELLING, _forms, _Redactor
from sortyard.services.worker import SHOWN_AS_IS

log = logging.getLogger("sortyard.finding_words")

#: The lists of findings a stay's detail may hold (`sortyard.api.handlers.FOUND`).
LISTS = ("findings", "new", "noticed", "recorded", "outside")
#: What of a finding is copied, and the most characters of each text, counted once it is masked.
WORDS, LIMIT = ("key", "file", "text"), 4000
#: The stays one pass copies: the newest first, so a stopped item never waits for the old ones.
BATCH = 200
#: The characters a finding's key is cut to (`sortyard.services.worker._finding`), less the most
#: a suffix that made it unique took of them: a key this long may end in the start of a secret.
KEY_CUT = 76

#: The stays with words and no copy of them as they are now, or one made while the fix's whole
#: result was not kept yet (looked for again for a week, then left as it is).
_DUE = (
    "SELECT r.workspace_id, r.item_id, r.sequence, md5(r.detail::text), r.detail,"
    "   (SELECT min(b.entered_at) FROM sortyard.item_run AS b"
    "     WHERE (b.workspace_id, b.item_id) = (r.workspace_id, r.item_id))"
    " FROM sortyard.item_run AS r LEFT JOIN sortyard.finding_words AS w"
    "   ON (w.workspace_id, w.item_id, w.sequence) = (r.workspace_id, r.item_id, r.sequence)"
    " WHERE r.detail ?| %s"
    "   AND (w.made_of IS DISTINCT FROM md5(r.detail::text)"
    "     OR (NOT w.whole AND r.entered_at > now() - interval '7 days'))"
    " ORDER BY coalesce(w.whole, true) DESC, r.entered_at DESC LIMIT %s"
)
_KEEP = (
    "INSERT INTO sortyard.finding_words"
    " (workspace_id, item_id, sequence, made_of, words, whole) VALUES (%s, %s, %s, %s, %s, %s)"
    " ON CONFLICT (workspace_id, item_id, sequence) DO UPDATE SET"
    " made_of = excluded.made_of, words = excluded.words, whole = excluded.whole, made_at = now()"
)
#: The last time a credential was replaced whose old value the store holds no more.
_GONE = "SELECT max(replaced_at) FROM sortyard.credential_gone"
#: What stands for a stay's words that can no longer be cleared: a copy made of the same detail
#: while they could be is kept.
UNCLEARED = {"uncleared": True}
_WITHHOLD = (
    "INSERT INTO sortyard.finding_words AS w"
    " (workspace_id, item_id, sequence, made_of, words, whole) VALUES (%s, %s, %s, %s, %s, true)"
    " ON CONFLICT (workspace_id, item_id, sequence) DO UPDATE SET"
    " words = CASE WHEN w.made_of = excluded.made_of THEN w.words ELSE excluded.words END,"
    " made_of = excluded.made_of, whole = true, made_at = now()"
)
_RESULTS = (
    "SELECT kept.value ->> 'body' FROM sortyard.job_log AS l, jsonb_each(l.results) AS kept"
    " WHERE (l.workspace_id, l.item_id) = (%s, %s) AND kept.value ->> 'sha256' = %s"
)

#: A name in a structured secret that says its value is one, however short.
_NAMED = re.compile(r"token|secret|passw|pwd|credential|key|auth|bearer|cookie|\bpin\b", re.I)
_PAIR = re.compile(
    r"^[ \t]*(?:export )?[\"']?([\w.-]+)[\"']?[ \t]*[=:][ \t]*(\S.*?)[ \t\r]*$", re.M
)
#: The same wherever it stands in a line (a connection string's), and as a netrc file has it.
_INNER_PAIR = re.compile(r"([\w.-]+)[\"']?\s*[=:]\s*[\"']?([^\s\"',;&]+)")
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


def constituents(value: bytes, name: str = "", depth: int = 6) -> Iterator[bytes]:
    """The secret `value` and each secret inside it: a text quotes a login document's token, or a
    database URL's password, on its own. Looked for in a JSON document, in `name=value` pairs, in
    both parts of a `user:password@`, in a netrc file, in base64 of these and, in whatever form is
    none of them, by what looks opaque. What is found inside counts when it is long enough to tell
    or its name says it is a secret; `value` itself always does."""
    yield value
    try:
        text = value.decode().strip()
    except UnicodeDecodeError:
        return
    if not text or depth == 0:
        return

    def inner(said: str, called: str) -> Iterator[bytes]:
        if len(said.encode()) >= TELLING or (said and _NAMED.search(called)):
            yield from constituents(said.encode("utf-8", "surrogatepass"), called, depth - 1)

    try:
        left: list[tuple[str, Any]] = [(name, json.loads(text))]
    except (ValueError, RecursionError):
        left = []
    if left and isinstance(left[0][1], dict | list | str):
        while left:
            called, held = left.pop()
            if isinstance(held, dict):
                left += [(str(k), v) for k, v in held.items()]
            elif isinstance(held, list):
                left += [(called, v) for v in held]
            elif isinstance(held, str):
                yield from inner(held, called)
            elif held is not None and not isinstance(held, bool):
                yield from inner(str(held), called)
        return
    for called, said in {*_PAIR.findall(text), *_INNER_PAIR.findall(text)}:
        yield from inner(said.strip("\"'"), called)
    for word in text.split():
        yield from _logins(word, inner)
    if "machine" in text or "default" in text:
        for called, said in _NETRC.findall(text):
            yield from inner(said, called)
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
            yield from inner(said, name)
            if ":" in said:  # as a registry's or a server's login is kept: `user:password`
                yield from _logins(f"{said}@", inner)


def _logins(word: str, inner: Callable[[str, str], Iterator[bytes]]) -> Iterator[bytes]:
    """The credentials a URL, or a `user:password@host`, carries: its password, its user (a token
    may stand there, with a password or none) and the values of its query."""
    scheme, _, rest = word.rpartition("://")
    # Up to the last `@` of the host's part, and of the whole: a password may hold a `/`.
    for held in {re.split(r"[/?#]", rest, maxsplit=1)[0], rest}:
        user, colon, password = held.rpartition("@")[0].partition(":")
        if not colon and not scheme:
            continue  # an address of a person, no login
        for said in {password, urllib.parse.unquote(password)}:
            yield from inner(said, "password")
        for said in {user, urllib.parse.unquote(user)}:
            yield from inner(said, "")
    for called, said in urllib.parse.parse_qsl(rest.partition("?")[2]):
        yield from inner(said, called)


def _slug(text: str) -> str:
    """`text` as a finding's key would hold it (`sortyard.services.worker._finding`)."""
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


class Mask:
    """Takes the secret `values`, and all credential-shaped text, out of what a model wrote."""

    def __init__(self, values: Iterable[bytes]) -> None:
        parts = {part for value in values if value for part in constituents(value) if part.strip()}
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


def words_of(detail: Mapping[str, Any], reasons: Any, mask: Mask) -> dict[str, Any]:
    """The words of a stay's `detail`, masked: each list of findings by its name, in its order
    (only what is a finding, as the API lists them), and `reasons` by the finding answered."""
    made: dict[str, Any] = {}
    for name in LISTS:
        if isinstance(detail.get(name), list):
            made[name] = [
                {
                    "key": mask.key(found),
                    **({"file": mask.text(found["file"])} if found.get("file") else {}),
                    "text": mask.text(found.get("text")),
                }
                for found in detail[name]
                if isinstance(found, dict)
            ]
    if isinstance(reasons, dict):
        made["reasons"] = {str(n): mask.text(said) for n, said in reasons.items()}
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
                due = conn.execute(_DUE, ([*LISTS, "answers"], BATCH)).fetchall()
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
        began: datetime,
    ) -> bool:
        """Copy one stay's words, or say they cannot be cleared: a credential replaced (`gone`)
        since the item `began` may have been a Job's of it. One that cannot be copied never holds
        back the others."""
        try:
            with conn.transaction():
                if gone is not None and began <= gone:
                    conn.execute(_WITHHOLD, (tenant, item, sequence, made_of, Jsonb(UNCLEARED)))
                    return True
                reasons, whole = self._reasons(conn, tenant, item, detail)
                words = Jsonb(words_of(detail, reasons, mask))
                conn.execute(_KEEP, (tenant, item, sequence, made_of, words, whole))
        except Exception as error:
            log.warning("the words of %s/%s not copied: %s", item, sequence, type(error).__name__)
            return False
        return True

    @staticmethod
    def _reasons(conn: Any, tenant: str, item: str, detail: Mapping[str, Any]) -> tuple[Any, bool]:
        """A fix's reasons as its whole result has them, when its message was cut and names it
        (`full`), sealed by the worker (`sortyard.lane.sealed`), and whether they are final: not
        while the log collector has not kept that result yet. One it could not read back, or that
        does not open, leaves the reasons the message carried."""
        answers = detail.get("answers")
        answers = answers if isinstance(answers, Mapping) else {}
        said, digest = answers.get("reasons"), answers.get("full")
        if not isinstance(digest, str):
            return said, True
        kept = [row[0] for row in conn.execute(_RESULTS, (tenant, item, digest)).fetchall()]
        for body in kept:
            if body is not None and hashlib.sha256(body.encode()).hexdigest() == digest:
                try:
                    key = bytes.fromhex(answers["reasons_secret"])
                    return sealed.opened(json.loads(body)["answers"]["sealed"], key), True
                except (KeyError, TypeError, ValueError, InvalidTag):
                    return said, True
        return said, bool(kept)

    async def run(
        self, interval: float, sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep
    ) -> None:
        while True:
            await asyncio.to_thread(self.run_pass)
            await sleep(interval)
