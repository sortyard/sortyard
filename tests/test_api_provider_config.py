"""Acceptance (SY-API-PROVIDER-CONFIG): each stage reports the provider it runs on, the policy
default until an admin stores another; only an admin writes, the write is audited."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tests.api_harness import Api, running_api
from tests.pg import requires_postgres


@pytest.fixture
def api() -> Iterator[Api]:
    yield from running_api()


DEFAULTS = {
    "build": ("claude", "opus", None),
    "fix": ("claude", "opus", None),
    "review": ("codex", "gpt-6.2-sol", "high"),
    "view": ("claude", "opus", None),
}


@requires_postgres
def test_defaults_then_an_admins_change_is_stored_audited_and_read_back(api: Api) -> None:
    for role in ("admin", "operator", "viewer", "conductor"):
        r = api.ws("GET", "/provider-config", role)
        assert r.status == 200, r.body
        assert [e["stage"] for e in r.body["items"]] == list(DEFAULTS)
        for e in r.body["items"]:
            assert (e["provider"], e["model"], e["effort"]) == DEFAULTS[e["stage"]]
            assert e["source"] == "default"
    body = {"provider": "codex", "model": "gpt-6.2-sol", "effort": "medium"}
    put = api.ws("PUT", "/provider-config/build", "admin", body)
    assert put.status == 200, put.body
    assert put.body["source"] == "stored" and put.body["effort"] == "medium"
    got = {e["stage"]: e for e in api.ws("GET", "/provider-config", "viewer").body["items"]}
    assert got["build"]["provider"] == "codex" and got["build"]["source"] == "stored"
    assert got["build"]["updated_by"] is not None
    assert got["fix"]["source"] == "default"
    again = api.ws(
        "PUT", "/provider-config/build", "admin", {"provider": "claude", "model": "opus"}
    )
    assert again.status == 200 and again.body["effort"] is None
    with api.db() as conn:
        rows = conn.execute(
            "SELECT doc -> 'before', doc -> 'after' FROM sortyard.audit_log"
            " WHERE doc -> 'object' ->> 'kind' = 'provider_config' ORDER BY doc ->> 'ts'"
        ).fetchall()
    assert len(rows) == 2
    assert rows[0][0]["provider"] == "claude" and rows[0][1]["provider"] == "codex"
    assert rows[1][0]["provider"] == "codex" and rows[1][1]["provider"] == "claude"


@requires_postgres
def test_only_an_admin_writes_and_bad_values_are_422(api: Api) -> None:
    ok = {"provider": "claude", "model": "opus"}
    for role in ("operator", "viewer", "conductor", "sensor"):
        assert api.ws("PUT", "/provider-config/fix", role, ok).status == 403, role
    assert api.call("PUT", "/v1/workspaces/ws-a/provider-config/fix", None, ok).status == 401
    for bad in (
        {"provider": "gemini", "model": "opus"},
        {"provider": "claude", "model": ""},
        {"provider": "claude", "model": "has space"},
        {"provider": "claude", "model": "opus", "effort": "max"},
        {"provider": "claude"},
        {"provider": "claude", "model": "opus", "extra": 1},
    ):
        assert api.ws("PUT", "/provider-config/fix", "admin", bad).status == 422, bad
    assert api.ws("PUT", "/provider-config/deploy", "admin", ok).status == 422
    items = api.ws("GET", "/provider-config", "admin").body["items"]
    assert all(e["source"] == "default" for e in items)
