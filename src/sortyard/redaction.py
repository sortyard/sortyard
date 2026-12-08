"""One redaction of credential-shaped text (audit of 2026-12-07, S1).

Every item read masks with it (`sortyard.api.handlers.redacted`), and the worker masks the tail
of a proof command's output with it before that output leaves the sandbox (T1): one set of
patterns, so no path serves or records less redacted text than another.
"""

from __future__ import annotations

import re
from typing import Any

MASK = "***"
# Credential-shaped text a check can print: provider tokens by their prefixes, PEM private keys,
# `Authorization: <scheme> <value>`, and `<name naming a credential>=<value>` / `: <value>`.
# A detail holds whole job logs, so each pattern runs in time linear in the text: a scan over a
# run of name or token characters starts only where the run starts (the lookbehinds) and does not
# give back what it consumed (`++`, `{n,}+`), so no run is rescanned from each character in it.
_CREDENTIAL_TEXT = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}+|github_pat_[A-Za-z0-9_]{20,}+|glpat-[A-Za-z0-9_-]{20,}+"
    r"|sk-[A-Za-z0-9_-]{20,}+|xox[abposr]-[A-Za-z0-9-]{10,}+|(?:AKIA|ASIA)[A-Z0-9]{16})"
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


def masked(value: Any) -> Any:
    """`value` (a stored detail) with every credential-shaped string in it replaced by MASK."""
    if isinstance(value, str):
        return _CREDENTIAL_PAIR.sub(lambda m: m.group(1) + MASK, _CREDENTIAL_TEXT.sub(MASK, value))
    if isinstance(value, dict):
        return {
            masked(key): MASK
            if _CREDENTIAL_KEY.search(str(key)) and value[key]
            else masked(value[key])
            for key in value
        }
    if isinstance(value, list):
        return [masked(inner) for inner in value]
    return value


# A need as a name (G3): what a worker reports missing, and what an item read serves under
# `need` and `needs`. A worker writes it, and may copy it from what a check printed, so it is
# taken only in the shape of a name (`kind:name`, or a kernel's own need word): no spaces, no
# quotes, at most 200 characters, no run of 20 or more letters and digits and at most 8 digits
# in all (a token, a key or a hash has them; a program, a variable, a service or a path does
# not), and no name the patterns above mask (the kind `credential:` itself reads as a pair).
_NEED_TEXT = re.compile(r"[A-Za-z0-9][A-Za-z0-9@_.:/+-]{0,199}")
_LONG_RUN = re.compile(r"[A-Za-z0-9]{20}")
MOST_DIGITS = 8


def need_name(value: Any) -> bool:
    """Whether `value` is a need in the shape of a name, which may be stored and served as it is
    (anything else is withheld)."""
    return (
        isinstance(value, str)
        and _NEED_TEXT.fullmatch(value) is not None
        and _LONG_RUN.search(value) is None
        and sum(c.isdigit() for c in value) <= MOST_DIGITS
        and masked(name := value.partition(":")[2] or value) == name
    )
