"""Acceptance (sy-connector-registry, ROADMAP-2026-12-11 'Connectors', SORTYARD-335): connections
as records through the API, for the out direction SY-DEC-042 designs.

CASE 1-6 run over HTTP against the API service and a real Postgres (tests/api_harness.py). The
test channel adapter `fake` is installed under SY-DEC-042's entry point group
`sortyard.notify_channels` as tests/test_auth_adapter.py registers auth providers: by patching
`importlib.metadata.entry_points` for that group (the service runs in this process).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from importlib import metadata
from typing import Any

import pytest

from sortyard.api import auth, connections
from tests.api_harness import OTHER_WS, WS, Api, project, role_binding, running_api
from tests.pg import requires_postgres

ADMIN = {"kind": "operator", "id": "op-admin"}
TOKEN_VALUE = "xoxb-123456789012-abcdefghijklmnopqrstuvwx"


class FakeChannel:
    """The test channel adapter the entry point names (never loaded: the registry only checks
    that the name is installed)."""


@pytest.fixture(scope="module")
def api() -> Iterator[Api]:
    patch = pytest.MonkeyPatch()
    real = metadata.entry_points

    def entry_points(**kwargs: Any) -> Any:
        if kwargs.get("group") == connections.OUT_GROUP:
            return [
                metadata.EntryPoint(
                    "fake", "tests.test_api_connections:FakeChannel", connections.OUT_GROUP
                )
            ]
        return real(**kwargs)

    patch.setattr(metadata, "entry_points", entry_points)
    try:
        for handle in running_api():
            # Operator accounts confined to proj-a.
            for role in ("admin", "viewer"):
                handle.insert(
                    "operator",
                    {
                        "id": f"op-a-{role}",
                        "workspace_id": WS,
                        "subject": f"oidc|a-{role}",
                        "display_name": f"a-{role}",
                        "state": "active",
                    },
                )
                rb = role_binding(f"rb-a-{role}", "operator", f"op-a-{role}", role)
                rb["scope"] = {"kind": "project", "ref": "proj-a"}
                handle.insert("role_binding", rb)
                with handle.db() as conn:
                    handle.tokens[f"a-{role}"] = auth.issue_operator_token(
                        conn, rb["id"], on_behalf_of="test-operator"
                    ).token
            yield handle
    finally:
        patch.undo()


def body(**over: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "direction": "out",
        "connector": "fake",
        "scope": "workspace",
        "settings": {"ROOM": "ops"},
        "secrets": ["bot"],
    }
    doc.update(over)
    return {k: v for k, v in doc.items() if v is not None}


def put(api: Api, cid: str, role: str = "admin", **over: Any) -> Any:
    return api.ws("PUT", f"/connections/{cid}", role, body(**over))


def listed(api: Api, role: str = "viewer") -> dict[str, dict[str, Any]]:
    r = api.ws("GET", "/connections", role)
    assert r.status == 200, r.body
    return {c["id"]: c for c in r.body["items"]}


def stored(api: Api, cid: str) -> int:
    with api.db() as conn:
        row = conn.execute(
            "SELECT count(*) FROM sortyard.connection WHERE workspace_id = %s AND id = %s",
            [WS, cid],
        ).fetchone()
    assert row is not None
    return int(row[0])


def audits(api: Api, cid: str) -> list[dict[str, Any]]:
    with api.db() as conn:
        rows = conn.execute(
            "SELECT doc FROM sortyard.audit_log WHERE workspace_id = %s"
            " AND doc -> 'object' ->> 'kind' = 'connection' AND doc -> 'object' ->> 'id' = %s"
            " ORDER BY doc ->> 'ts'",
            [WS, cid],
        ).fetchall()
    return [r[0] for r in rows]


def events(api: Api, cid: str) -> int:
    with api.db() as conn:
        row = conn.execute(
            "SELECT count(*) FROM sortyard.event"
            " WHERE object_kind = 'connection' AND object_id = %s",
            [cid],
        ).fetchone()
    assert row is not None
    return int(row[0])


@requires_postgres
def test_case_1_an_admin_puts_a_connection_at_revision_1(api: Api) -> None:
    r = put(api, "team-chat")
    assert r.status == 201, r.body
    got = r.body
    assert (got["id"], got["revision"], got["owner"]) == ("team-chat", 1, ADMIN)
    assert (got["direction"], got["connector"], got["scope"]) == ("out", "fake", "workspace")
    assert got["project_id"] is None and got["enabled"] is True
    assert (got["settings"], got["secrets"]) == ({"ROOM": "ops"}, ["bot"])
    assert listed(api)["team-chat"] == got
    written = audits(api, "team-chat")
    assert len(written) == 1 and written[0]["action"] == "create"
    assert events(api, "team-chat") == 1


@requires_postgres
def test_case_2_a_write_carries_the_revision_it_read_else_409(api: Api) -> None:
    assert put(api, "case-2").status == 201
    again = put(api, "case-2", settings={"ROOM": "incidents"}, revision=1)
    assert again.status == 200, again.body
    assert (again.body["revision"], again.body["owner"]) == (2, ADMIN)
    assert again.body["settings"] == {"ROOM": "incidents"}
    before = (len(audits(api, "case-2")), events(api, "case-2"))
    stale = put(api, "case-2", settings={"ROOM": "stale"}, revision=1)
    assert stale.status == 409, stale.body
    blind = put(api, "case-2", settings={"ROOM": "blind"})
    assert blind.status == 409, blind.body
    assert (len(audits(api, "case-2")), events(api, "case-2")) == before
    now = listed(api)["case-2"]
    assert (now["revision"], now["settings"]) == (2, {"ROOM": "incidents"})


@requires_postgres
def test_case_2_a_later_write_keeps_the_owner(api: Api) -> None:
    created = put(api, "case-2-owner", scope="project", project_id="proj-a", role="a-admin")
    assert created.status == 201, created.body
    owner = created.body["owner"]
    assert owner == {"kind": "operator", "id": "op-a-admin"}
    later = put(api, "case-2-owner", scope="project", project_id="proj-a", revision=1)
    assert later.status == 200, later.body
    assert later.body["owner"] == owner and later.body["updated_by"] == ADMIN


@requires_postgres
def test_case_3_an_unknown_connector_or_another_direction_is_refused(api: Api) -> None:
    r = put(api, "case-3", connector="nosuch")
    assert r.status == 422, r.body
    assert "'nosuch'" in r.body["detail"] and "fake" in r.body["detail"]
    assert r.body["installed"] == ["fake"]
    for direction, reason in (("in", "inbound events"), ("tool", "job tools")):
        refused = put(api, "case-3", direction=direction)
        assert refused.status == 422, refused.body
        assert direction in refused.body["detail"] and reason in refused.body["detail"]
    assert stored(api, "case-3") == 0
    assert audits(api, "case-3") == [] and events(api, "case-3") == 0


@requires_postgres
def test_case_4_credential_shaped_settings_are_refused_without_their_value(api: Api) -> None:
    for settings in (
        {"ROOM": "ops", "BOT_TOKEN": "plain-looking-value-42"},
        {"ROOM": TOKEN_VALUE},
        {"ROOM": "ops", "URL": f"https://hooks.example/?token={TOKEN_VALUE}"},
    ):
        r = put(api, "case-4", settings=settings)
        assert r.status == 422, (settings, r.body)
        text = json.dumps(r.body)
        for value in settings.values():
            if value != "ops":
                assert value not in text
                assert TOKEN_VALUE[5:20] not in text
        assert "plain-looking" not in text
    assert stored(api, "case-4") == 0
    assert events(api, "case-4") == 0
    with api.db() as conn:
        rows = conn.execute("SELECT doc::text FROM sortyard.audit_log").fetchall()
    logged = "\n".join(r[0] for r in rows)
    assert "plain-looking" not in logged and TOKEN_VALUE[5:20] not in logged


GH_TOKEN = "ghp_" + "A1b2C3d4E5" * 4


@requires_postgres
def test_case_4_a_credential_named_key_is_refused_whatever_its_value(api: Api) -> None:
    for value in ("", "***"):
        r = put(api, "case-4-key", settings={"ROOM": "ops", "BOT_TOKEN": value})
        assert r.status == 422, (value, r.body)
        assert "BOT_TOKEN" in r.body["detail"]
    assert stored(api, "case-4-key") == 0 and events(api, "case-4-key") == 0


@requires_postgres
def test_case_4_no_credential_is_stored_or_reflected_from_any_named_string(api: Api) -> None:
    """A credential pasted into a settings key, a secret name, the connector, the connection id,
    the project id or a property name is refused 422, and no refusal or audit holds it."""
    refusals = [
        put(api, "case-4-any", settings={f"ROOM-{TOKEN_VALUE}": "ops"}),
        put(api, "case-4-any", secrets=["bot", GH_TOKEN]),
        put(api, "case-4-any", connector=GH_TOKEN),
        put(api, GH_TOKEN),
        api.ws("DELETE", f"/connections/{GH_TOKEN}", "admin"),
        put(api, "case-4-any", scope="project", project_id=GH_TOKEN),
        api.ws("PUT", "/connections/case-4-any", "admin", {**body(), GH_TOKEN: "x"}),
    ]
    for i, r in enumerate(refusals):
        assert r.status == 422, (i, r.body)
        text = json.dumps(r.body)
        assert TOKEN_VALUE[5:20] not in text and GH_TOKEN[4:20] not in text, text
    assert stored(api, "case-4-any") == stored(api, GH_TOKEN) == 0
    with api.db() as conn:
        rows = conn.execute("SELECT doc::text FROM sortyard.audit_log").fetchall()
        kept = conn.execute(
            "SELECT id, settings::text, secrets::text, connector,"
            " coalesce(project_id, '') FROM sortyard.connection"
        ).fetchall()
    logged = "\n".join(r[0] for r in rows) + "\n".join(" ".join(k) for k in kept)
    assert TOKEN_VALUE[5:20] not in logged and GH_TOKEN[4:20] not in logged


@requires_postgres
def test_a_project_scoped_connection_names_a_project_of_its_workspace(api: Api) -> None:
    api.insert("project", {**project("proj-other-ws"), "workspace_id": OTHER_WS})
    for pid in ("proj-nosuch", "proj-other-ws"):
        r = put(api, "case-proj", scope="project", project_id=pid)
        assert r.status == 422, (pid, r.body)
        assert pid in r.body["detail"]
    assert put(api, "case-proj", scope="project", project_id="proj-a").status == 201
    moved = put(api, "case-proj", scope="project", project_id="proj-nosuch", revision=1)
    assert moved.status == 422, moved.body
    assert listed(api)["case-proj"]["project_id"] == "proj-a"
    assert stored(api, "case-proj") == 1 and events(api, "case-proj") == 1


@requires_postgres
def test_case_5_only_admins_write_and_a_confined_admin_only_its_project(api: Api) -> None:
    assert put(api, "case-5").status == 201
    for role in ("operator", "viewer"):
        assert put(api, "case-5-new", role=role).status == 403
        assert api.ws("DELETE", "/connections/case-5", role).status == 403
    # A project-confined admin: not the workspace's connections, not another project's.
    assert put(api, "case-5-ws", role="a-admin").status == 403
    other = put(api, "case-5-b", role="a-admin", scope="project", project_id="proj-b")
    assert other.status == 403
    assert put(api, "case-5", role="a-admin", revision=1).status == 403
    assert (
        put(api, "case-5", role="a-admin", scope="project", project_id="proj-a", revision=1).status
        == 403
    )
    assert api.ws("DELETE", "/connections/case-5", "a-admin").status == 403
    assert put(api, "case-5-pb", scope="project", project_id="proj-b").status == 201
    moved = put(api, "case-5-pb", "a-admin", scope="project", project_id="proj-a", revision=1)
    assert moved.status == 403
    assert stored(api, "case-5-ws") == stored(api, "case-5-b") == stored(api, "case-5-new") == 0
    own = put(api, "case-5-a", role="a-admin", scope="project", project_id="proj-a")
    assert own.status == 201, own.body
    assert own.body["owner"] == {"kind": "operator", "id": "op-a-admin"}
    assert listed(api)["case-5"]["revision"] == 1


@requires_postgres
def test_case_6_a_confined_viewer_lists_its_project_and_delete_removes(api: Api) -> None:
    assert put(api, "case-6-ws").status == 201
    assert put(api, "case-6-a", scope="project", project_id="proj-a").status == 201
    assert put(api, "case-6-b", scope="project", project_id="proj-b").status == 201
    seen = listed(api, "a-viewer")
    assert "case-6-a" in seen
    assert all(c["scope"] == "project" and c["project_id"] == "proj-a" for c in seen.values())
    assert {"case-6-ws", "case-6-b"} & set(seen) == set()
    assert {"case-6-ws", "case-6-a", "case-6-b"} <= set(listed(api, "viewer"))

    gone = api.ws("DELETE", "/connections/case-6-a", "admin")
    assert gone.status == 204, gone.body
    assert "case-6-a" not in listed(api) and "case-6-a" not in listed(api, "a-viewer")
    trail = audits(api, "case-6-a")
    assert [a["action"] for a in trail] == ["create", "delete"]
    assert events(api, "case-6-a") == 2
    assert api.ws("DELETE", "/connections/case-6-a", "admin").status == 404
