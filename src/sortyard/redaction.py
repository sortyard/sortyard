"""One redaction of credential-shaped text (audit of 2026-12-07, S1).

Every item read masks with it (`sortyard.api.handlers.redacted`), and the worker masks the tail
of a proof command's output with it before that output leaves the sandbox (T1): one set of
patterns, so no path serves or records less redacted text than another.
"""

from __future__ import annotations

import re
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
# The label a credential follows: a scheme, or a name with its `=` or `:`.
_SCHEME = r"(?:bearer|basic)\s++(?=[A-Za-z0-9._~+/-]{8})"
_AUTHORIZATION = r"authorization\b[\"']?\s*+[:=]"
_NAMED = (
    r"(?=[A-Za-z0-9_.-]*?(?:token|secret|password|passwd|credential|api[_-]?key))"
    r"[A-Za-z0-9_.-]++[\"']?\s*+[:=]"
)
# And a value ends where the next line begins: one that ran on over the escape would take the
# next line's label (`Bearer`) with it and leave that line's credential bare. An escape between
# a name and its value is a gap, as the newline it stands for is, unless a label of its own
# follows it. (JSON in JSON doubles the backslash, so a run of them is one.)
_ESCAPE = r"\\++(?-i:[abfnrtv])"
_GAP = rf"(?:\s|{_ESCAPE}(?!\s*+(?:{_SCHEME}|{_AUTHORIZATION}|{_NAMED})))"
_BARE = r"(?:[^\s\"',;&\\]|\\++(?!(?-i:[abfnrtv])))++"
_CREDENTIAL_TEXT = re.compile(
    _WORD
    + r"(?:gh[pousr]_[A-Za-z0-9]{20,}+|github_pat_[A-Za-z0-9_]{20,}+|glpat-[A-Za-z0-9_-]{20,}+"
    r"|sy[a-z]?_[A-Za-z0-9_-]{20,}+|sk-[A-Za-z0-9_-]{20,}+|xox[abposr]-[A-Za-z0-9-]{10,}+|(?:AKIA|ASIA)[A-Z0-9]{16})"
    r"|" + _TOKEN_RUN + r"eyJ[A-Za-z0-9_-]{10,}+\.[A-Za-z0-9_-]{10,}+\.[A-Za-z0-9_-]{10,}+"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
    re.DOTALL,
)
_CREDENTIAL_PAIR = re.compile(
    rf"(?i)({_WORD}{_AUTHORIZATION}{_GAP}*+[\"']?(?:(?:bearer|basic|token){_GAP}++)?"
    rf"|{_WORD}{_SCHEME}"
    rf"|{_NAME_RUN}{_NAMED}{_GAP}*+)"
    rf"(?!\*\*\*)(\"[^\"]*+\"?|'[^']*+'?|{_BARE})"
)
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


def _pair(match: re.Match[str]) -> str:
    """A credential pair with its value masked, or kept when it is a worker's token count."""
    named = _TOKEN_COUNT_PAIR.fullmatch(match.group(1))
    quoted = match.start() > 0 and match.string[match.start() - 1] == '"'
    value = _TOKEN_COUNT_VALUE.fullmatch(match.group(2))
    after = match.string[match.end() : match.end() + 1]
    if (
        quoted
        and named
        and named["name"] in TOKEN_COUNTS
        and value
        and (not after or after in _JSON_DELIMITER)
    ):
        return match.group(0)
    return match.group(1) + MASK


def _count(key: Any, value: Any) -> bool:
    """Whether a detail's `key: value` is a worker's token count (a whole number, not a flag)."""
    return key in TOKEN_COUNTS and type(value) is int and value >= 0


def masked(value: Any) -> Any:
    """`value` (a stored detail) with every credential-shaped string in it replaced by MASK."""
    if isinstance(value, str):
        return _CREDENTIAL_PAIR.sub(_pair, _CREDENTIAL_TEXT.sub(MASK, value))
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
