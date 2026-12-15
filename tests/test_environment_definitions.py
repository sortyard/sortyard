"""Acceptance (sy-environments-per-job-class, build step 1 of
docs/decisions/environments-per-job-class.md): `environment` is a registry definition kind.

Through the definitions API on the running API and Postgres:

- CASE 1. The image ships a default environment; `/definitions/environment/default` answers it,
  and a project with nothing adopted resolves to it, never to a decision policy.
- CASE 2. A project's adoption is version 1; a project resolves its own, then its workspace's,
  then the image's.
- CASE 3. A credential or Secret-bearing field, or a toolchain entry of kind credential, is
  refused at check and at adopt with the field named, and no version is written (R1).
- CASE 4. A sandbox-profile that weakens the agent container's floor (AGENT_SECURITY) is refused
  with the key named; one that adds runAsUser 10001 is accepted (R10).
- CASE 5. An item pins the environment it was admitted under; a newer adoption changes only the
  items admitted after it.
"""

from __future__ import annotations

import tracemalloc
from collections.abc import Iterator
from typing import Any

import pytest

from sortyard import definitions as d
from sortyard.api import handlers
from sortyard.lane.worker import AGENT_SECURITY
from tests.api_harness import WS, Api, FakeStarts, running_api
from tests.fake_kernel_api import Contract
from tests.kernel_db import SPEC
from tests.pg import requires_postgres
from tests.worker_harness import LANE

CONTRACT = Contract()
BASE = "/definitions/environment"
NODE = """\
[[toolchain]]
kind = "tool"
name = "node"

[[services]]
host = "postgres.ci.svc"
port = 5432

[network]
egress = ["10.0.0.0/8"]

[sandbox-profile]
runAsUser = 10001
"""
PYTHON = NODE.replace('name = "node"', 'name = "python3.11"')
GO = NODE.replace('name = "node"', 'name = "go"')


@pytest.fixture
def starts() -> FakeStarts:
    return FakeStarts()


@pytest.fixture
def api(starts: FakeStarts) -> Iterator[Api]:
    yield from running_api(kernel=handlers.Kernel({LANE.name: LANE}, starts))


def conforms(method: str, path: str, reply: Any) -> None:
    """The reply of the real API is what spec/openapi.json documents."""
    found = CONTRACT.find(method, f"/v1/workspaces/{WS}{path.split('?')[0]}")
    assert found is not None, path
    assert CONTRACT.response_errors(found[0], reply.status, "application/json", reply.body) == []


def get(api: Api, path: str) -> Any:
    reply = api.ws("GET", path, "viewer")
    assert reply.status == 200, reply.body
    conforms("GET", path, reply)
    return reply.body


def adopt(api: Api, text: str, project: str | None = None) -> Any:
    body: dict[str, Any] = {"text": text, **({"project_id": project} if project else {})}
    return api.ws("POST", f"{BASE}/versions", "operator", body)


def check(api: Api, text: str) -> Any:
    reply = api.ws("POST", f"{BASE}/check", "operator", {"text": text})
    assert reply.status == 200, reply.body
    conforms("POST", f"{BASE}/check", reply)
    return reply.body


def effective(api: Api, project: str | None = None) -> Any:
    return get(api, BASE + (f"?project_id={project}" if project else ""))


def stored(api: Api) -> int:
    with api.db() as conn:
        row = conn.execute(
            "SELECT count(*) FROM sortyard.workflow WHERE doc ->> 'kind' = 'environment'"
        ).fetchone()
    assert row is not None
    return int(row[0])


def test_the_shipped_environment_passes_its_own_loader() -> None:
    shipped = d.default(d.ENVIRONMENT)
    assert shipped.text == d.environment_shipped_text()
    assert shipped.record == {
        "toolchain": [],
        "services": [],
        "network": {"egress": []},
        "sandbox-profile": {},
    }
    assert d.ENVIRONMENT in d.KINDS and d.ENVIRONMENT in d.ALL_KINDS


@requires_postgres
def test_case_1_the_default_environment_is_served_and_resolved(api: Api) -> None:
    default = get(api, f"{BASE}/default")
    assert default["kind"] == "environment"
    assert default["scope"] == "default" and default["version"] is None
    assert default["text"] == d.environment_shipped_text()
    assert default["record"] == dict(d.default(d.ENVIRONMENT).record)
    assert default["record"]["sandbox-profile"] == {}
    for project in ("proj-a", None):
        resolved = effective(api, project)
        assert resolved["kind"] == "environment" and resolved["scope"] == "default"
        assert resolved["text"] == default["text"]
        assert resolved["record"] == default["record"]  # the checked record, as served
        assert "[[rules]]" not in resolved["text"]  # never the decision policy's text


@requires_postgres
def test_case_2_adoption_is_version_1_and_resolves_project_workspace_image(api: Api) -> None:
    reply = adopt(api, NODE, "proj-a")
    assert reply.status == 201, reply.body
    assert reply.body["version"] == 1 and reply.body["scope"] == "project"
    first = d.check(d.ENVIRONMENT, NODE)[1]
    assert first is not None and first["toolchain"] == [{"kind": "tool", "name": "node"}]
    assert first["sandbox-profile"] == {"runAsUser": 10001}
    assert effective(api, "proj-a")["text"] == NODE
    assert effective(api, "proj-a")["record"] == first
    assert effective(api, "proj-b")["scope"] == "default"
    workspace = adopt(api, PYTHON)
    assert workspace.status == 201 and workspace.body["version"] == 1
    assert workspace.body["scope"] == "workspace"
    assert effective(api, "proj-a")["text"] == NODE  # the project's own first
    resolved = effective(api, "proj-b")  # then the workspace's
    assert (resolved["scope"], resolved["version"], resolved["text"]) == ("workspace", 1, PYTHON)
    assert effective(api)["text"] == PYTHON
    listed = get(api, f"{BASE}/versions?project_id=proj-a")
    assert [v["version"] for v in listed["items"]] == [1]
    followed = api.ws("POST", f"{BASE}/versions", "operator", {"follow": "default"})
    assert followed.status == 422, followed.body  # an environment is adopted by text alone
    assert any("does not follow the default" in e for e in followed.body["errors"])
    contract = CONTRACT.find("POST", f"/v1/workspaces/{WS}{BASE}/versions")
    assert contract is not None
    found = CONTRACT.response_errors(contract[0], 422, "application/problem+json", followed.body)
    assert found == []


#: A valid absolute data path longer than any whole-path limit (Need.parse takes its form).
LONG_PATH = "/srv/" + "/".join(["frames-of-the-nightly-build"] * 40)

GH_TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
REFUSED_CREDENTIALS = [
    ('[[toolchain]]\nkind = "credential"\nname = "anthropic"\n', "toolchain[0].kind"),
    ('[[services]]\nhost = "db"\nport = 5432\npassword = "x"\n', "services[0].password"),
    ('[[services]]\nhost = "db"\nport = 5432\nsecretRef = "db-creds"\n', "services[0].secretRef"),
    (
        '[sandbox-profile]\n[sandbox-profile.env]\nAPI_TOKEN = "x"\n',
        "sandbox-profile.env.API_TOKEN",
    ),
    ('[network]\negress = []\nauth = "bearer"\n', "network.auth"),
    ('secrets = ["claude"]\n', "secrets"),
    # A credential value the redaction recognizes, wherever it sits (named, never echoed).
    (f'[[toolchain]]\nkind = "tool"\nname = "{GH_TOKEN}"\n', "toolchain[0].name"),
    (f'[[toolchain]]\nkind = "data"\nname = "/srv/{GH_TOKEN}"\n', "toolchain[0].name"),
    (f'[[services]]\nhost = "{GH_TOKEN}"\nport = 1\n', "services[0].host"),
    (f'[network]\negress = ["{GH_TOKEN}"]\n', "network.egress[0]"),
    (f"[sandbox-profile]\n{GH_TOKEN} = 1\n", "sandbox-profile.***"),
    (f"toolchain = []\n# {GH_TOKEN}\n", "a comment"),
]


@requires_postgres
@pytest.mark.parametrize(("text", "field"), REFUSED_CREDENTIALS)
def test_case_3_a_credential_is_refused_with_the_field_named(
    api: Api, text: str, field: str
) -> None:
    checked = check(api, text)
    assert checked["ok"] is False
    assert any(field in error for error in checked["errors"]), checked
    reply = adopt(api, text, "proj-a")
    assert reply.status == 422, reply.body
    assert any(field in error for error in reply.body["errors"]), reply.body
    assert GH_TOKEN not in str(checked) and GH_TOKEN not in str(reply.body)  # never echoed
    assert stored(api) == 0
    assert effective(api, "proj-a")["scope"] == "default"


@requires_postgres
def test_case_3_a_deeply_nested_text_is_refused_not_crashed(api: Api) -> None:
    for text in (
        "[sandbox-profile]\nx = " + "[" * 30000 + "]" * 30000 + "\n",
        "[sandbox-profile]\nx = " + "{a = " * 9000 + "1" + "}" * 9000 + "\n",
        "[sandbox-profile]\n" + "x = " + "[" * 400 + "]" * 400 + "\n",
    ):
        checked = check(api, text)
        assert checked["ok"] is False and checked["errors"], checked
        reply = adopt(api, text, "proj-a")
        assert reply.status == 422, reply.body
    assert stored(api) == 0


def test_case_3_the_dependency_set_keys_and_undeclared_keys_are_refused() -> None:
    for text, named in [
        ('repositories = ["walwarden/app"]\n', "repositories"),
        ("check-limit = 30\n", "check-limit"),
        ('[[services]]\nname = "postgres"\n', "services[0].name"),
        ("[toolchain2]\nx = 1\n", "toolchain2"),
        ("[sandbox-profile]\nprivileged = true\n", "sandbox-profile.privileged"),
        ('[network]\negress = ["not-a-cidr"]\n', "network.egress[0]"),
        ('[network]\negress = ["fe80::%eth0/64"]\n', "network.egress[0]"),
        ('[network]\negress = ["10.0.0.1/8"]\n', "network.egress[0]"),
        ('[[toolchain]]\nkind = "data"\nname = "srv/frames"\n', "toolchain[0].name"),
        ('[[toolchain]]\nkind = "data"\nname = "/srv/../etc"\n', "toolchain[0].name"),
        ('[[toolchain]]\nkind = "tool"\nname = "/usr/bin/node"\n', "toolchain[0].name"),
        ('[[services]]\nhost = "db..example"\nport = 1\n', "services[0].host"),
        ('[[services]]\nhost = ".db"\nport = 1\n', "services[0].host"),
        ('[[services]]\nhost = "fe80::1%eth0"\nport = 1\n', "services[0].host"),
        ('[[services]]\nhost = "-db.example"\nport = 1\n', "services[0].host"),
        ('[[services]]\nhost = "db.example.."\nport = 1\n', "services[0].host"),
        ('[[services]]\nhost = "."\nport = 1\n', "services[0].host"),
        ('[network]\negress = ["10.0.0.0/255.0.0.0"]\n', "network.egress[0]"),
        ('[network]\negress = ["10.0.0.0/0.255.255.255"]\n', "network.egress[0]"),
        ('[network]\negress = ["10.0.0.0/ 8"]\n', "network.egress[0]"),
    ]:
        errors, record = d.check(d.ENVIRONMENT, text)
        assert record is None and any(named in e for e in errors), (text, errors)


def test_case_3_names_and_addresses_take_their_ordinary_forms() -> None:
    text = (
        '[[toolchain]]\nkind = "data"\nname = "/srv/frames"\n'
        '[[toolchain]]\nkind = "tool"\nname = "python3.11"\n'
        '[[services]]\nhost = "2001:db8::5"\nport = 5432\n'
        '[[services]]\nhost = "db.ci-1.svc"\nport = 5432\n'
        '[[services]]\nhost = "10.1.2.3"\nport = 6379\n'
        '[[services]]\nhost = "db.example."\nport = 5432\n'
        f'[[toolchain]]\nkind = "data"\nname = "{LONG_PATH}"\n'
        '[network]\negress = ["10.0.0.0/8", "2001:db8::/32"]\n'
    )
    errors, record = d.check(d.ENVIRONMENT, text)
    assert errors == [] and record is not None
    assert record["toolchain"][0] == {"kind": "data", "name": "/srv/frames"}
    assert record["network"]["egress"] == ["10.0.0.0/8", "2001:db8::/32"]
    assert record["services"][3]["host"] == "db.example."
    assert record["toolchain"][2] == {"kind": "data", "name": LONG_PATH}


def test_case_3_a_wide_and_deep_text_is_refused_within_a_fixed_memory_bound() -> None:
    """A text at the API's limit (256 KiB) that nests a long field path and repeats
    credential-named siblings under it: the refusal is bounded (count and bytes, with a note of
    what it left out) and the loader's peak memory is fixed, not the path times its siblings."""
    head = "[sandbox-profile." + ".".join(["a" * 300] * 60) + "]\n"
    lines = [head]
    size = len(head)
    while size < 256 * 1024 - 32:
        lines.append(f"token{len(lines)} = 1\n")
        size += len(lines[-1])
    text = "".join(lines)
    assert len(text) > 255 * 1024 and len(lines) > 15000
    tracemalloc.start()
    try:
        errors, record = d.check(d.ENVIRONMENT, text)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert record is None
    assert peak < 32 * 1024 * 1024, peak
    assert len(errors) <= d.DIAGNOSTIC_LIMIT + 1
    assert sum(len(e.encode()) for e in errors[:-1]) <= d.DIAGNOSTIC_BYTES
    assert "more refusals, not listed" in errors[-1]


WEAKENED = [
    (key, not floor) for key, floor in AGENT_SECURITY.items()
]  # runAsNonRoot false, readOnlyRootFilesystem false, allowPrivilegeEscalation true


@requires_postgres
@pytest.mark.parametrize(("key", "value"), WEAKENED)
def test_case_4_a_profile_that_weakens_the_floor_is_refused(
    api: Api, key: str, value: bool
) -> None:
    text = f"[sandbox-profile]\n{key} = {str(value).lower()}\n"
    checked = check(api, text)
    assert checked["ok"] is False
    assert any(f"sandbox-profile.{key}" in error for error in checked["errors"]), checked
    reply = adopt(api, text, "proj-a")
    assert reply.status == 422, reply.body
    assert any(f"sandbox-profile.{key}" in error for error in reply.body["errors"])
    assert stored(api) == 0


@requires_postgres
def test_case_4_a_profile_that_adds_run_as_user_10001_is_accepted(api: Api) -> None:
    text = (
        "[sandbox-profile]\nrunAsUser = 10001\nrunAsNonRoot = true\n"
        "readOnlyRootFilesystem = true\nallowPrivilegeEscalation = false\n"
    )
    assert check(api, text) == {"ok": True, "errors": []}
    reply = adopt(api, text, "proj-a")
    assert reply.status == 201, reply.body
    assert reply.body["version"] == 1
    assert check(api, "[sandbox-profile]\nrunAsUser = 0\n")["ok"] is False


def admit(api: Api, item: str) -> None:
    body = {
        "id": item,
        "project_id": "proj-a",
        "title": item,
        "lane": LANE.name,
        "repository": "walwarden/app",
        "spec": SPEC,
    }
    reply = api.ws("POST", "/items", "operator", body)
    assert reply.status == 201, reply.body


def pinned(api: Api, item: str) -> Any:
    reply = api.ws("GET", f"/items/{item}", "viewer")
    assert reply.status == 200, reply.body
    conforms("GET", f"/items/{item}", reply)
    timeline = api.ws("GET", f"/items/{item}/timeline", "viewer")
    conforms("GET", f"/items/{item}/timeline", timeline)
    assert timeline.body["definitions"]["environment"] == reply.body["definitions"]["environment"]
    with api.db() as conn:
        row = conn.execute(
            "SELECT definitions -> 'environment' FROM sortyard.item_spec WHERE item_id = %s",
            (item,),
        ).fetchone()
    assert row is not None and row[0] == reply.body["definitions"]["environment"]
    return reply.body["definitions"]["environment"]


@requires_postgres
def test_case_5_an_admitted_item_keeps_its_environment_version(api: Api) -> None:
    admit(api, "ITEM-0")
    assert pinned(api, "ITEM-0") == {
        "kind": "environment",
        "scope": "default",
        "project_id": None,
        "version": None,
    }
    assert adopt(api, NODE, "proj-a").status == 201
    admit(api, "ITEM-1")
    one = {"kind": "environment", "scope": "project", "project_id": "proj-a", "version": 1}
    assert pinned(api, "ITEM-1") == one
    newer = adopt(api, GO, "proj-a")
    assert newer.status == 201 and newer.body["version"] == 2
    admit(api, "ITEM-2")
    assert pinned(api, "ITEM-1") == one  # the item already admitted keeps version 1
    assert pinned(api, "ITEM-2") == {**one, "version": 2}
    assert pinned(api, "ITEM-0")["scope"] == "default"
