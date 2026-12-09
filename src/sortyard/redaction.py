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
# session, invite and claim tokens among them: `sy_`, `sys_`, `syi_`, `syc_`), PEM private keys,
# `Authorization: <scheme> <value>`, and `<name naming a credential>=<value>` / `: <value>`.
# A detail holds whole job logs, so each pattern runs in time linear in the text: a scan over a
# run of name or token characters starts only where the run starts (the lookbehinds) and does not
# give back what it consumed (`++`, `{n,}+`), so no run is rescanned from each character in it.
_CREDENTIAL_TEXT = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}+|github_pat_[A-Za-z0-9_]{20,}+|glpat-[A-Za-z0-9_-]{20,}+"
    r"|sy[sic]?_[A-Za-z0-9_-]{20,}+|sk-[A-Za-z0-9_-]{20,}+|xox[abposr]-[A-Za-z0-9-]{10,}+|(?:AKIA|ASIA)[A-Z0-9]{16})"
    r"|(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{10,}+\.[A-Za-z0-9_-]{10,}+\.[A-Za-z0-9_-]{10,}+"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
    re.DOTALL,
)
_CREDENTIAL_PAIR = re.compile(
    r"(?i)(\bauthorization\b[\"']?\s*+[:=]\s*+[\"']?(?:(?:bearer|basic|token)\s+)?"
    r"|\b(?:bearer|basic)\s++(?=[A-Za-z0-9._~+/-]{8})"
    r"|(?<![A-Za-z0-9_.-])(?=[A-Za-z0-9_.-]*?(?:token|secret|password|passwd|credential|api[_-]?key))"
    r"[A-Za-z0-9_.-]++[\"']?\s*+[:=]\s*+)"
    r"(?!\*\*\*)(\"[^\"]*+\"?|'[^']*+'?|[^\s\"',;&]++)"
)
# A key naming a credential: its value is masked whatever it is.
_CREDENTIAL_KEY = re.compile(r"token|secret|password|credential|api[_-]?key|bearer", re.I)
# A count of tokens (`input_tokens`, `peak_context_tokens`, `max_tokens`): a name ending in the
# plural `tokens` whose value is a whole decimal number is a number of model tokens, not a
# credential, and is kept (the lead's direction of 2026-12-08: the worker's stats were masked in
# the kept log). Any other value under such a name, and every singular `token`, is masked as before.
_TOKEN_COUNT_NAME = re.compile(r"tokens[\"']?\s*+[:=]\s*+\Z", re.I)
_TOKEN_COUNT_KEY = re.compile(r"tokens\Z", re.I)
_WHOLE_NUMBER = re.compile(r"[0-9]{1,30}")


def _pair(match: re.Match[str]) -> str:
    """A credential pair with its value masked, or as it is when it is a count of tokens."""
    if _TOKEN_COUNT_NAME.search(match.group(1)) and _WHOLE_NUMBER.fullmatch(match.group(2)):
        return match.group(0)
    return match.group(1) + MASK


def masked(value: Any) -> Any:
    """`value` (a stored detail) with every credential-shaped string in it replaced by MASK."""
    if isinstance(value, str):
        return _CREDENTIAL_PAIR.sub(_pair, _CREDENTIAL_TEXT.sub(MASK, value))
    if isinstance(value, dict):
        return {
            masked(key): MASK
            if _CREDENTIAL_KEY.search(str(key))
            and value[key]
            and not (_TOKEN_COUNT_KEY.search(str(key)) and type(value[key]) is int)
            else masked(value[key])
            for key in value
        }
    if isinstance(value, list):
        return [masked(inner) for inner in value]
    return value


def need_name(value: Any) -> bool:
    """Whether `value` is a need in the shape of a name (`capabilities.plain_need`) whose name
    no pattern above masks, which may be stored and served as it is (anything else is withheld).
    The kind `credential:` itself reads as a pair, so the name alone is matched."""
    return plain_need(value) and masked(name := value.partition(":")[2] or value) == name
