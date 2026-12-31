"""One redaction of credential-shaped text (audit of 2026-12-07, S1).

Every item read masks with it (`sortyard.api.handlers.redacted`), and the worker masks the tail
of a proof command's output with it before that output leaves the sandbox (T1): one set of
patterns, so no path serves or records less redacted text than another.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from typing import Any

from sortyard.kernel.capabilities import plain_need

MASK = "***"
# Credential-shaped text a check can print: provider tokens by their prefixes (Sortyard's own API,
# session, invite, claim and acting identity tokens among them: `sy_`, `sys_`, `syi_`, `syc_`,
# `sya_`; every `sy` prefix of one letter or none, so a token kind added later is masked too;
# tests/test_one_redaction.py holds every issuer's prefix to it), PEM private keys,
# `Authorization: <scheme> <value>`, and `<name naming a credential>=<value>` / `: <value>`.
# A detail holds whole job logs, so each pattern runs in time linear in the text: a scan over a
# run of name or token characters starts only where the run starts (the lookbehinds) and does not
# give back what it consumed (`++`, `{n,}+`), so no run is rescanned from each character in it.
# In quoted or escaped text (a line of JSON, a dict Python wrote) a newline is a backslash and an
# `n`, which stands against the word after it: a word begins right after such an escape too.
_ESCAPED = r"(?<=\\(?-i:[abfnrtv]))"
_WORD = rf"(?:\b|{_ESCAPED})"
# The same for a run of name or token characters, which starts only where the run does.
_TOKEN_RUN = rf"(?:(?<![A-Za-z0-9_-])|{_ESCAPED})"
_NAME_RUN = rf"(?:(?<![A-Za-z0-9_.-])|{_ESCAPED})"
# The label a credential follows: a scheme, or a name with its `=` or `:`. (JSON in JSON doubles
# the backslash, so a run of them is one.)
_ESCAPE = r"\\++(?-i:[abfnrtv])"
_SCHEME = rf"(?:bearer|basic)(?:\s|{_ESCAPE})++(?=[A-Za-z0-9._~+/-]{{8}})"
_AUTHORIZATION = r"authorization\b[\"']?\s*+[:=]"
_NAMED = (
    r"(?=[A-Za-z0-9_.-]*?(?:token|secret|password|passwd|credential|api[_-]?key))"
    r"[A-Za-z0-9_.-]++[\"']?\s*+[:=]"
)
# An unquoted value holds its backslashes, whatever letter follows (a password may have them),
# but ends at an escape with a label of its own after it: a value that took the next line's
# `Bearer` with it would leave that line's credential bare.
_BARE = (
    r"(?:[^\s\"',;&\\]"
    rf"|\\++(?!(?-i:[abfnrtv])\s*+(?:{_SCHEME}|{_AUTHORIZATION}|{_NAMED})))++"
)
_CREDENTIAL_TEXT = re.compile(
    _WORD
    + r"(?:gh[pousr]_[A-Za-z0-9]{20,}+|github_pat_[A-Za-z0-9_]{20,}+|glpat-[A-Za-z0-9_-]{20,}+"
    r"|sy[a-z]?_[A-Za-z0-9_-]{20,}+|sk-[A-Za-z0-9_-]{20,}+|xox[abposr]-[A-Za-z0-9-]{10,}+|(?:AKIA|ASIA)[A-Z0-9]{16})"
    r"|" + _TOKEN_RUN + r"eyJ[A-Za-z0-9_-]{10,}+\.[A-Za-z0-9_-]{10,}+\.[A-Za-z0-9_-]{10,}+"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
    re.DOTALL,
)
_CREDENTIAL_PAIR = re.compile(
    rf"(?i)({_WORD}{_AUTHORIZATION}\s*+[\"']?(?:(?:bearer|basic|token)(?:\s|{_ESCAPE})++)?"
    rf"|{_WORD}{_SCHEME}"
    rf"|{_NAME_RUN}{_NAMED}\s*+)"
    rf"(?!\*\*\*|{_SCHEME})(\"[^\"]*+\"?|'[^']*+'?|{_BARE})"
)
# Quoted text on a line (JSON, or what Python writes of a string), to its closing quote or, cut,
# to the line's end; an apostrophe inside a word opens none. `bare` is the text between, which is
# a part of quoted text itself when a quote in it is escaped.
_QUOTED = re.compile(
    r"\"(?P<double>(?:[^\"\\\n]|\\.)*+)(?P<end>\"?)"
    r"|(?:(?<!\w)|(?<=\bb))'(?P<single>(?:[^'\\\n]|\\.)*+)(?P<close>'?)"
    r"|(?P<bare>(?:[^\"'\\\n]|\\.|(?<=\w)(?<!\bb)')++)"
)
_ESCAPED_CHARACTER = re.compile(
    r"\\(?:u(?P<u>[0-9a-fA-F]{4})|x(?P<x>[0-9a-fA-F]{2})|(?P<one>[abfnrtv\"'\\/]))"
)
_CONTROLS = dict(zip("abfnrtv", "\a\b\f\n\r\t\v", strict=True))
# A key naming a credential: its value is masked whatever it is.
_CREDENTIAL_KEY = re.compile(r"token|secret|password|credential|api[_-]?key|bearer", re.I)
# The worker's counts of model tokens (sortyard.kernel.trace_ids.STATS): these names, exactly,
# as a quoted JSON key whose value is a whole decimal number, are numbers and not credentials,
# and are kept (lead direction 2026-12-08: the worker's stats were masked in the kept log). The
# value must end at a JSON delimiter (`,` `}` `]`, or the end), so a longer value is masked as
# before. Every other name holding `token`, plural or not, is masked as before.
TOKEN_COUNTS = frozenset(
    {
        "input_tokens",
        "output_tokens",
        "peak_context_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
    }
)
_TOKEN_COUNT_PAIR = re.compile(r'(?P<name>[a-z_]{1,40})"\s*+:\s*+')
_TOKEN_COUNT_VALUE = re.compile(r"(?P<count>[0-9]{1,30})(?P<close>[}\]]*+)")
_JSON_DELIMITER = frozenset(",}] \t\r\n")


def _kept(match: re.Match[str]) -> bool:
    """Whether a credential pair is a worker's token count, which is no credential."""
    named = _TOKEN_COUNT_PAIR.fullmatch(match.group(1))
    quoted = match.start() > 0 and match.string[match.start() - 1] == '"'
    value = _TOKEN_COUNT_VALUE.fullmatch(match.group(2))
    after = match.string[match.end() : match.end() + 1]
    return bool(
        quoted
        and named
        and named["name"] in TOKEN_COUNTS
        and value
        and (not after or after in _JSON_DELIMITER)
    )


def _decoded(text: str) -> tuple[str, list[int], list[int]]:
    """Quoted `text` as the text it stands for (one level of escapes read), and where each piece
    of that begins, in it and in `text`."""
    pieces, at, source, length, last = [], [0], [0], 0, 0
    for escape in _ESCAPED_CHARACTER.finditer(text):
        one, code = escape["one"], escape["u"] or escape["x"]
        plain = text[last : escape.start()]
        pieces += [plain, chr(int(code, 16)) if code else _CONTROLS.get(one, one)]
        length, last = length + len(plain) + 1, escape.end()
        at += [length - 1, length]
        source += [escape.start(), last]
    return "".join([*pieces, text[last:]]), at, source


def _credentials(text: str) -> list[tuple[int, int]]:
    """Where `text` holds credentials. Quoted text is read as what it stands for, at every depth
    (JSON in JSON): there an escaped newline ends a value and an escaped quote closes a name, and
    a doubled backslash is a password's own. Where that reading is not certain (the quote never
    closes, or never opened) the text is also read as it stands, and what either finds counts."""
    found = [match.span() for match in _CREDENTIAL_TEXT.finditer(text)]
    shown, last = [], 0
    for quoted in _QUOTED.finditer(text) if "\\" in text else ():
        kind = str(quoted.lastgroup)
        kind = {"end": "double", "close": "single"}.get(kind, kind)
        inner, start = quoted[kind], quoted.start(kind)
        if "\\" not in inner or (kind == "bare" and not re.search(r"\\[\"']", inner)):
            continue
        plain, at, source = _decoded(inner)
        if len(source) == 1:
            continue  # no escape in it: read below as it stands
        for begin, end in _credentials(plain):
            first, after = bisect_right(at, begin) - 1, bisect_right(at, end) - 1
            found.append(
                (
                    start + source[first] + begin - at[first],
                    start + source[after] + end - at[after],
                )
            )
        if quoted["end"] or quoted["close"]:  # read whole: not again, up to its last escape
            shown += [text[last:start], " " * source[-1]]
            last = start + source[-1]
    for match in _CREDENTIAL_PAIR.finditer("".join([*shown, text[last:]])):
        if not _kept(match):
            found.append(match.span(2))
    return found


def _masked_text(text: str) -> str:
    """`text` with each credential in it replaced by MASK, and the rest exactly as it was."""
    text = _CREDENTIAL_TEXT.sub(MASK, text)
    pieces: list[str] = []
    last = 0
    for start, end in sorted(_credentials(text)):
        if start > last or not pieces:
            pieces += [text[last:start], MASK]
        last = max(last, end)
    return "".join([*pieces, text[last:]])


def _count(key: Any, value: Any) -> bool:
    """Whether a detail's `key: value` is a worker's token count (a whole number, not a flag)."""
    return key in TOKEN_COUNTS and type(value) is int and value >= 0


def masked(value: Any) -> Any:
    """`value` (a stored detail) with every credential-shaped string in it replaced by MASK."""
    if isinstance(value, str):
        return _masked_text(value)
    if isinstance(value, dict):
        return {
            masked(key): MASK
            if _CREDENTIAL_KEY.search(str(key)) and value[key] and not _count(key, value[key])
            else masked(value[key])
            for key in value
        }
    if isinstance(value, list):
        return [masked(inner) for inner in value]
    return value


def holds_credential(text: str) -> bool:
    """Whether `text` holds a credential by its own shape (a provider's token, a private key),
    whatever name it is under."""
    return _CREDENTIAL_TEXT.search(text) is not None


def need_name(value: Any) -> bool:
    """Whether `value` is a need in the shape of a name (`capabilities.plain_need`) whose name
    no pattern above masks, which may be stored and served as it is (anything else is withheld).
    The kind `credential:` itself reads as a pair, so the name alone is matched."""
    return plain_need(value) and masked(name := value.partition(":")[2] or value) == name
