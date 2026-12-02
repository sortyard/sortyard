"""Acceptance: the provider configuration (owner intent I96), stored and served only.

- With nothing stored every stage reports its policy default; an admin's change is stored,
  audited and read back.
- An operator or viewer write is 403; an unknown provider or effort is 422.
- applied is false for every stage; a project-scoped admin gets 403 on update; concurrent
  updates audit their real previous values; a model with a trailing newline is 422.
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
            handle.tokens["project-admin"] = auth.issue_operator_token(conn, rb["id"]).token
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
def test_a_stage_with_a_chart_template_is_applied_and_a_fallback_says_why(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SORTYARD_WORKER_PROVIDERS", "claude")
    got = read(api)
    assert got["build"]["applied"] is True and got["build"]["reason"] is None
    stage = next(s for s, e in got.items() if e["provider"] == "codex")
    assert got[stage]["applied"] is False
    assert "kernel.worker.providers.codex" in got[stage]["reason"]
    assert f"kernel.worker.agents.{stage}" in got[stage]["reason"]


@requires_postgres
def test_a_fallback_with_no_agents_command_says_the_jobs_fail(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SORTYARD_WORKER_PROVIDERS", "claude")
    monkeypatch.setenv("SORTYARD_WORKER_AGENTS", "build")
    got = read(api)
    stage = next(s for s, e in got.items() if e["provider"] == "codex")
    assert "no kernel.worker.agents." + stage in got[stage]["reason"]
    assert "Jobs fail" in got[stage]["reason"]
    monkeypatch.setenv("SORTYARD_WORKER_AGENTS", stage)
    assert "Jobs run kernel.worker.agents." + stage in read(api)[stage]["reason"]


@requires_postgres
def test_view_is_applied_like_any_stage_whose_provider_has_a_template(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SORTYARD_WORKER_PROVIDERS", "claude,codex")
    got = read(api)
    assert all(got[s]["applied"] is True for s in ("build", "fix", "review", "view"))
    monkeypatch.setenv("SORTYARD_WORKER_PROVIDERS", "codex")
    assert got["view"]["provider"] == "claude" and read(api)["view"]["applied"] is False
