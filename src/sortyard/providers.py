"""Provider kinds: the one policy of which stored credential kinds each harness runs on, and
which provider settings a lane may give as literal data (component 10; SY-310's first slice).

`KINDS` is the compatibility map: for each harness (the provider names provider_config and the
worker's provider templates use) the provider kinds it runs on, most preferred first, each with
the credential store kind that holds it. Everything else reads it: the credential precedence's
`STORE_KIND`, the kernel's check of the provider templates, getProviderConfig's `kinds`, and the
worker's model credential variables.

`ENDPOINTS` are the variables that point a harness at another endpoint than its vendor's. A
subscription (byos/*) never goes through a gateway or proxy: the agent of a Job on one gets
none of them, from the lane, a template's secrets or its imports (R1, `sortyard.lane.worker`).
A Job on an API key (byok/*) keeps them as configured.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

SUBSCRIPTION, API_KEY = "subscription", "api-key"
PROVIDER_KINDS = (SUBSCRIPTION, API_KEY)
#: The store kinds a subscription is held in start with this (byos/claude).
SUBSCRIPTION_STORE = "byos/"

#: harness -> its (provider kind, store kind) pairs, in order.
KINDS: Mapping[str, tuple[tuple[str, str], ...]] = {
    "claude": ((SUBSCRIPTION, "byos/claude"), (API_KEY, "byok/anthropic")),
    "codex": ((SUBSCRIPTION, "byos/codex"), (API_KEY, "byok/openai")),
}
HARNESSES = tuple(KINDS)

#: The variables that send a harness to another endpoint than its vendor's.
ENDPOINTS = frozenset(
    {
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_BEDROCK_BASE_URL",
        "ANTHROPIC_VERTEX_BASE_URL",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "OPENAI_BASE_URL",
    }
)
#: The only names a lane's [env] table may give, as literal values (R10): the endpoints and
#: the provider settings that are not one. Nothing that changes how the worker starts (PATH,
#: PYTHONPATH, loader or shell startup variables, a harness's executable, SORTYARD_*).
LANE_ENV = ENDPOINTS | {"ANTHROPIC_TRACE_LEVEL"}


def store_kinds(harness: str) -> tuple[str, ...]:
    """The store kinds `harness` runs on, in order; none for a name the map does not hold."""
    return tuple(store for _, store in KINDS.get(harness, ()))


def kinds_of(harness: str | None) -> list[dict[str, str]]:
    """`harness`'s pairs as getProviderConfig serves them; none for no harness (view)."""
    pairs = KINDS.get(harness or "", ())
    return [{"provider_kind": kind, "store_kind": store} for kind, store in pairs]


def is_subscription(store_kind: str) -> bool:
    """Whether `store_kind` (byos/claude) holds a subscription."""
    return store_kind.startswith(SUBSCRIPTION_STORE)


def unsupported(harness: str, credentials: Sequence[str]) -> list[str]:
    """The store kinds of a template named `harness` that its harness does not run on, in
    order; none for a template of a name the map does not hold (checked as any other)."""
    if harness not in KINDS:
        return []
    allowed = store_kinds(harness)
    return [kind for kind in credentials if kind not in allowed]


# Every variable a model agent reads a model credential from: the one list (R1). The estate
# agent (worker/agent.py) builds its own names from it (its Claude token, its Codex login, and
# every other one it drops before the agent starts), and the lane's source rule
# (sortyard.lane.worker `MODEL_NAMES`; data the kernel may read, SY-DEC-010) leaves off every
# entry under one of these names, or that reads a Secret and key one of them is read from
# here, under any alias. Never copied.
MODEL_CREDENTIAL_ENV: tuple[str, ...] = (
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CODEX_AUTH_JSON",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "OPENAI_API_KEY",
    "CODEX_API_KEY",
    "CODEX_ACCESS_TOKEN",
)
#: Those of them that hold a subscription's login, not an API key: `ENDPOINTS` never go with one.
SUBSCRIPTION_ENV = frozenset({"CLAUDE_CODE_OAUTH_TOKEN", "CODEX_AUTH_JSON", "CODEX_ACCESS_TOKEN"})
