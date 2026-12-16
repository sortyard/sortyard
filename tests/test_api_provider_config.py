"""Acceptance: the provider configuration (owner intent I96), stored and served only.

- With nothing stored every stage reports its policy default; an admin's change is stored,
  audited and read back.
- An operator or viewer write is 403; an unknown provider or effort is 422.
- applied is false for a stage with no chart template (and always for view); a project-scoped
  admin gets 403 on update; concurrent updates audit their real previous values; a model with
  a trailing newline is 422.
- Every entry carries `kinds`, its provider's provider kinds with their store kinds
  (sortyard.providers): build on claude the claude pairs, review on codex the codex pairs, view
  none, whether applied or not.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from typing import Any

import pytest

from sortyard.api import auth
from tests.api_harness import WS, Api, role_binding, running_api
from tests.pg import requires_postgres

STAGES = ["build", "fix", "review", "view"]
DEFAULTS = {
    "build": ("claude", "opus", None),
    "fix": ("claude", "opus", None),
    "review": ("codex", "gpt-6.2-sol", "high"),
    "view": ("claude", "opus", None),
}


@pytest.fixture(scope="module")
def api() -> Iterator[Api]:
    for handle in running_api():
        handle.insert(
            "operator",
            {
                "id": "op-pc-admin",
                "workspace_id": WS,
                "subject": "oidc|pc-admin",
                "display_name": "pc-admin",
                "state": "active",
            },
        )
        rb = role_binding("rb-pc-admin", "operator", "op-pc-admin", "admin")
        rb["scope"] = {"kind": "project", "ref": "proj-a"}
        handle.insert("role_binding", rb)
        with handle.db() as conn:
            handle.tokens["project-admin"] = auth.issue_operator_token(
                conn, rb["id"], on_behalf_of="test-operator"
            ).token
        yield handle


def read(api: Api) -> dict[str, Any]:
    r = api.ws("GET", "/provider-config", "viewer")
    assert r.status == 200, r.body
    return {e["stage"]: e for e in r.body["items"]}


def audits(api: Api, stage: str) -> list[dict[str, Any]]:
    with api.db() as conn:
        rows = conn.execute(
            "SELECT doc FROM sortyard.audit_log"
            " WHERE doc -> 'object' ->> 'kind' = 'provider_config'"
            " AND doc -> 'object' ->> 'id' = %s ORDER BY doc ->> 'ts'",
            [stage],
        ).fetchall()
    return [row[0] for row in rows]


@requires_postgres
def test_defaults_then_an_admin_change_is_stored_audited_and_read_back(api: Api) -> None:
    got = read(api)
    assert list(got) == STAGES
    for stage, (provider, model, effort) in DEFAULTS.items():
        e = got[stage]
        assert (e["provider"], e["model"], e["effort"]) == (provider, model, effort)
        assert e["source"] == "default"
    put = api.ws(
        "PUT",
        "/provider-config/fix",
        "admin",
        {"provider": "codex", "model": "gpt-x", "effort": "low"},
    )
    assert put.status == 200, put.body
    assert put.body["source"] == "stored" and put.body["applied"] is False
    got = read(api)
    assert (got["fix"]["provider"], got["fix"]["model"], got["fix"]["effort"]) == (
        "codex",
        "gpt-x",
        "low",
    )
    assert got["fix"]["source"] == "stored" and got["build"]["source"] == "default"
    entries = audits(api, "fix")
    assert len(entries) == 1
    assert entries[0]["before"] == {"provider": "claude", "model": "opus", "effort": None}
    assert entries[0]["after"] == {"provider": "codex", "model": "gpt-x", "effort": "low"}


@requires_postgres
def test_only_admin_writes_and_bad_values_are_422(api: Api) -> None:
    body = {"provider": "claude", "model": "opus", "effort": None}
    for role in ("operator", "viewer", "conductor"):
        assert api.ws("PUT", "/provider-config/build", role, body).status == 403
    for bad in (
        {"provider": "gemini", "model": "m"},
        {"provider": "claude", "model": "m", "effort": "max"},
        {"provider": "claude", "model": ""},
        {"provider": "claude", "model": "has space"},
        {"provider": "claude"},
        {"provider": "claude", "model": "m", "extra": 1},
    ):
        assert api.ws("PUT", "/provider-config/build", "admin", bad).status == 422, bad
    assert api.ws("PUT", "/provider-config/deploy", "admin", body).status == 422
    assert read(api)["build"]["source"] == "default"


@requires_postgres
def test_applied_is_false_and_scope_and_newline_are_refused(api: Api) -> None:
    assert all(e["applied"] is False for e in read(api).values())
    body = {"provider": "claude", "model": "opus", "effort": "low"}
    r = api.call(
        "PUT",
        f"/v1/workspaces/{WS}/provider-config/view",
        token=api.tokens["project-admin"],
        body=body,
    )
    assert r.status == 403, r.body
    r = api.ws("PUT", "/provider-config/view", "admin", {**body, "model": "opus\n"})
    assert r.status == 422, r.body
    assert read(api)["view"]["source"] == "default"


@requires_postgres
def test_concurrent_updates_audit_their_real_previous_values(api: Api) -> None:
    models = [f"m{i}" for i in range(6)]
    barrier = threading.Barrier(len(models))

    def put(model: str) -> None:
        barrier.wait()
        r = api.ws("PUT", "/provider-config/review", "admin", {"provider": "codex", "model": model})
        assert r.status == 200, r.body

    threads = [threading.Thread(target=put, args=(m,)) for m in models]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    entries = audits(api, "review")
    assert len(entries) == len(models)
    befores = [e["before"]["model"] for e in entries]
    afters = [e["after"]["model"] for e in entries]
    assert befores.count("gpt-6.2-sol") == 1  # exactly one write replaced the default
    # Every other write replaced a value another write made: a chain, with no value replaced twice.
    assert sorted(b for b in befores if b != "gpt-6.2-sol") == sorted(
        afters[:0] + [a for a in afters if a != read(api)["review"]["model"]]
    )
    assert read(api)["review"]["model"] in afters


@requires_postgres
def test_stages_with_a_chart_template_are_applied_and_view_never_is(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SORTYARD_WORKER_PROVIDERS", "claude,codex")
    got = read(api)
    for stage in ("build", "fix", "review"):
        assert got[stage]["applied"] is True and got[stage]["reason"] is None
    assert got["view"]["applied"] is False and got["view"]["reason"] == "no view Jobs yet"
    monkeypatch.setenv("SORTYARD_WORKER_PROVIDERS", "claude")
    got = read(api)
    assert got["build"]["applied"] is True
    assert got["review"]["applied"] is False
    assert "kernel.worker.providers.codex" in got["review"]["reason"]
    assert "kernel.worker.agents.review" in got["review"]["reason"]
    monkeypatch.delenv("SORTYARD_WORKER_PROVIDERS")
    assert all(not e["applied"] and e["reason"] for e in read(api).values())


CLAUDE_KINDS = [
    {"provider_kind": "subscription", "store_kind": "byos/claude"},
    {"provider_kind": "api-key", "store_kind": "byok/anthropic"},
]
CODEX_KINDS = [
    {"provider_kind": "subscription", "store_kind": "byos/codex"},
    {"provider_kind": "api-key", "store_kind": "byok/openai"},
]


@requires_postgres
@pytest.mark.parametrize("providers", ["", "claude,codex"])
def test_each_entry_serves_its_providers_kinds(
    api: Api, monkeypatch: pytest.MonkeyPatch, providers: str
) -> None:
    monkeypatch.setenv("SORTYARD_WORKER_PROVIDERS", providers)
    got = read(api)
    assert got["build"]["provider"] == "claude" and got["build"]["kinds"] == CLAUDE_KINDS
    assert got["review"]["provider"] == "codex" and got["review"]["kinds"] == CODEX_KINDS
    assert got["view"]["kinds"] == []
    # A stored entry's kinds follow the provider it holds (fix may be stored by another test).
    want = {"claude": CLAUDE_KINDS, "codex": CODEX_KINDS}
    assert got["fix"]["kinds"] == want[got["fix"]["provider"]]
