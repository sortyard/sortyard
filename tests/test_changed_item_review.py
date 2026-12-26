"""An item whose instructions are changed while it is built still gets its review
(sy-changed-item-is-reviewed; 2026-12-24: sy-console-sign-in-keeps-place stopped twice with no
review Job), and only on the provider and credential its run was resolved to (the findings of
its review run 12).

An item admitted with a role's token has no stage run, and its Jobs run on their provider's
declared secrets. A change-spec asked by an acting identity binds the item's next run to that
identity's principal, and its review inherits the binding: the run was resolved to the
workspace's stored Codex login though the deployment's codex template lists no stored kind, and
no review Job was made.

The flows go through the API (the credential, the item, the change-spec) and the kernel service
runs the item on the strict fakes of tests/runtime_harness.py. What a Job runs on is read from
the manifest the cluster was asked to make.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from typing import Any

import pytest

from tests.pg import requires_postgres

ITEM = "CHANGED-1"
STORED = "byos/codex/default"
DECLARED = 'secrets = ["CODEX_AUTH_JSON"]\n'
#: A codex template that names more than its login: another harness's token, a second key of its
#: own, an alias of the documented `models` Secret, and a whole-Secret import.
CROWDED = (
    'secrets = ["ANTHROPIC_API_KEY", "CODEX_AUTH_JSON", "OPENAI_API_KEY", "LLM_KEY", "TRACE"]\n'
    'env-from = ["everything"]\n'
    '[secrets]\nLLM_KEY = { secret = "models", key = "api-key" }\n'
    'TRACE = { secret = "trace-settings", key = "level" }\n'
)
#: A codex template whose login is declared under an alias, beside a gateway's endpoint.
ALIASED = (
    'secrets = ["LOGIN_DATA", "OPENAI_BASE_URL"]\n'
    '[secrets]\nLOGIN_DATA = { secret = "worker-login", key = "data" }\n'
    'CODEX_AUTH_JSON = { secret = "worker-login", key = "data" }\n'
    'OPENAI_BASE_URL = { secret = "trace-settings", key = "level" }\n'
)
#: One that declares, under the same alias, what is the deployment's Claude login.
FOREIGN = ALIASED.replace("CODEX_AUTH_JSON", "CLAUDE_CODE_OAUTH_TOKEN")
#: Ones that declare a provider setting and no credential, read from its default Secret.
ENDPOINT = 'secrets = ["OPENAI_BASE_URL"]\n'
ORGANIZATION = 'secrets = ["OPENAI_ORG_ID"]\n'
#: The same setting mapped to a Secret whose key is called as a credential's is, or is one's.
MAPPED = ORGANIZATION + '[secrets]\nOPENAI_ORG_ID = { secret = "%s", key = "%s" }\n'
ORGANIZATION_KEY = MAPPED % ("openai-org-id", "key")
ORGANIZATION_API_KEY = MAPPED % ("openai", "api-key")
ORGANIZATION_LOGIN = MAPPED % ("codex-auth-json", "CODEX_AUTH_JSON")
#: And read under a name that says nothing, from the Secret that is named for it.
ORGANIZATION_ALIAS = (
    'secrets = ["LLM"]\n[secrets]\nLLM = { secret = "openai-org-id", key = "key" }\n'
)
STORED_CLAUDE = 'credentials = ["byos/claude"]\n'
KINDS = (
    'credentials = ["byos/codex"]\n'
    'credential-paths = { "byos/codex" = "/home/worker/.codex/auth.json" }\n'
)


def _changed(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    codex: str,
    pin: str | None = None,
    switched: bool = False,
) -> dict[str, Any]:
    """An item admitted with a role's token, its spec changed by an acting identity while its
    build runs, driven until its review ended or it stopped for a person. ``codex``: what the
    deployment's codex template says of secrets and stored kinds. ``pin``: where the stored
    codex credential is pinned while the changed build runs ("stage": the review stage;
    "item"). ``switched``: claude runs on a declared secret too, and an owner configures the
    review stage on it right after the review's run was resolved on codex. Answers the review
    Job and its agent container (None: no review Job was made), the review stay's stage run, and
    the item's recorded runs."""
    from tests.runtime_harness import Service, drive, spec, world
    from tests.test_asks_acting import _issue
    from tests.test_credential_precedence import WS, _as, _people, _setting, _shared
    from tests.test_two_party_audit_runs import _identity
    from tests.worker_harness import agent_command

    seen: dict[str, Any] = {"agent": None}

    async def run() -> None:
        async with world(tmp_path, adopted=None, stored=True) as w:
            w.env["SORTYARD_CREDENTIAL_WORKSPACE"] = WS
            w.cluster.add_secret("codex-auth-json", {"CODEX_AUTH_JSON": "the-declared-login"})
            w.cluster.add_secret("trace-settings", {"level": "debug"})
            w.cluster.add_secret("worker-login", {"data": "a-login"})
            w.cluster.add_secret("claude-code-oauth-token", {"CLAUDE_CODE_OAUTH_TOKEN": "a-token"})
            w.cluster.add_secret("openai-org-id", {"OPENAI_ORG_ID": "org-1", "key": "org-1"})
            w.cluster.add_secret("openai", {"api-key": "org-1"})
            w.cluster.add_secret("openai-base-url", {"OPENAI_BASE_URL": "https://gateway.test"})
            build = agent_command(w.root, "commit:feature.txt", "build")
            review = agent_command(w.root, "review", "review")
            config = w.root / "worker.toml"
            config.write_text(
                f"{config.read_text()}[providers.claude]\nargv = {json.dumps(build)}\n"
                + ('secrets = ["CLAUDE_CODE_OAUTH_TOKEN"]\n' if switched else STORED_CLAUDE)
                + f"[providers.codex]\nargv = {json.dumps(review)}\n{codex}"
            )
            people = _people(w, ("olivia", "owner"), ("alice", "member"))
            assert _shared(w, people["olivia"][1], "codex", "subscription", "default") == STORED
            _shared(w, people["olivia"][1], "claude", "subscription")
            token = _issue(w.api, _identity(w, people["alice"][0], "agent"), monkeypatch, capsys)

            w.held.add(ITEM)  # its build Job runs until the change is asked
            assert w.admit(ITEM).status == 201
            create = w.cluster._create

            def created(resource: str, body: dict[str, Any]) -> Any:
                if resource == "job" and body["metadata"]["labels"].get(STAGE_LABEL) == "review":
                    pod = body["spec"]["template"]["spec"]
                    (seen["agent"],) = [c for c in pod["containers"] if c["name"] == "agent"]
                    seen["job"] = body
                return create(resource, body)

            monkeypatch.setattr(w.cluster, "_create", created)
            if switched:
                stage_runs = credential_precedence.stage_runs

                def then_switched(*given: Any) -> Any:
                    record = stage_runs(*given)

                    def stage_run(tenant: str, item: str, stage: str, *rest: Any) -> Any:
                        run = record(tenant, item, stage, *rest)
                        if stage == "review":
                            to = {"provider": "claude", "model": "opus"}
                            path = "/provider-config/review"
                            put = _as(w, people["olivia"][1], "PUT", path, to)
                            assert put.status == 200, put.body
                        return run

                    return stage_run

                monkeypatch.setattr(credential_precedence, "stage_runs", then_switched)
            service = Service(w)
            try:
                await drive(w, service, lambda: "building" in w.path(ITEM), "its build started")
                asked = {
                    "answer": "change-spec",
                    "reason": "the widget counts further",
                    "spec": spec("the widget counts to twenty"),
                }
                got = await asyncio.to_thread(
                    _as, w, token, "POST", f"/items/{ITEM}/requests", asked
                )
                assert got.status == 202, got.body
                await drive(w, service, lambda: w.path(ITEM).count("building") > 1, "built again")
                if pin is not None:
                    on = {"stage": "/credential-settings/review"}.get(
                        pin, f"/items/{ITEM}/credential-settings"
                    )
                    _setting(w, people["olivia"][1], on, STORED)
                w.held.clear()

                def over() -> bool:
                    path = w.path(ITEM)
                    return path[-1] in ("escalated", "merged") or (
                        "reviewing" in path and path[-1] != "reviewing"
                    )

                await drive(w, service, over, "its review ended")
                assert "reviewing" in w.path(ITEM), w.path(ITEM)
            finally:
                await service.kill()
            runs = _as(w, token, "GET", f"/items/{ITEM}/runs").body["items"]
            seen["runs"] = runs
            seen["run"] = next(r for r in runs if r["state"] == "reviewing")["detail"]["stage_run"]
            with w.connect() as conn:  # as the kernel recorded it: an item's reads withhold it
                (seen["stop"],) = conn.execute(
                    "SELECT detail ->> 'finding' FROM sortyard.item_run WHERE item_id = %s"
                    " AND from_state = 'reviewing' ORDER BY sequence LIMIT 1",
                    [ITEM],
                ).fetchone() or (None,)
            seen["left"] = next(r for r in runs if r.get("from_state") == "reviewing")

    from sortyard import credential_precedence
    from sortyard.lane.worker import STAGE_LABEL

    asyncio.run(run())
    # The cause: the change asked by an identity bound a run, and the review inherits it.
    assert seen["run"]["bound_by"] == "inherit" and seen["run"]["principal_id"], seen["run"]
    return seen


def _models(seen: dict[str, Any]) -> list[str]:
    """Every model credential the review Job's pod is given, in any container, by variable,
    whole-Secret import or mounted file (R1). The lane declares MODEL_API_KEY as well."""
    pod = seen["job"]["spec"]["template"]["spec"]
    found = []
    for one in (*pod["initContainers"], *pod["containers"]):
        for name, secret in _reads(one).items():
            if secret != "trace-settings":
                found.append(f"{name}={secret}")
        found += [f"import:{e['secretRef']['name']}" for e in one.get("envFrom", [])]
    return found + ["file" for v in pod["volumes"] if v["name"] == "credential"]


def _reads(agent: dict[str, Any]) -> dict[str, str]:
    """The Secret each of the agent's variables is read from."""
    return {
        e["name"]: e["valueFrom"]["secretKeyRef"]["name"]
        for e in agent.get("env", [])
        if "secretKeyRef" in (e.get("valueFrom") or {})
    }


@requires_postgres
@pytest.mark.parametrize("codex", [DECLARED, CROWDED], ids=["its login", "more than its login"])
def test_case_1_a_changed_items_review_runs_on_the_providers_declared_secret(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    codex: str,
) -> None:
    """CASE 1: codex configured without stored kinds, a byos/codex credential stored in the
    workspace: the changed item's review Job runs on CODEX_AUTH_JSON and is given no other
    model credential: not the lane's MODEL_API_KEY, nor another the template names or imports."""
    seen = _changed(tmp_path, monkeypatch, capsys, codex)
    assert seen["agent"] is not None, seen["left"]
    assert _models(seen) == ["CODEX_AUTH_JSON=codex-auth-json"]
    # What is no model credential still reaches it.
    assert ("TRACE" in _reads(seen["agent"])) == (codex == CROWDED)
    assert seen["left"]["state"] != "decision", seen["left"]
    # The run says what its Job ran on: no stored credential, and why none is lacking.
    run = seen["run"]
    assert (run["credential_id"], run["credential_reason"]) == (None, None), run
    assert "declared secrets" in run["credential_detail"], run


@requires_postgres
def test_case_1_a_login_declared_under_an_alias_never_goes_through_a_gateway(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """CASE 1 with the Codex login declared as LOGIN_DATA: the review Job runs on it alone, and
    the endpoint variable the template configures is left off, as beside CODEX_AUTH_JSON."""
    seen = _changed(tmp_path, monkeypatch, capsys, ALIASED)
    assert seen["agent"] is not None, seen["left"]
    assert _models(seen) == ["LOGIN_DATA=worker-login"]
    assert "OPENAI_BASE_URL" not in {e["name"] for e in seen["agent"]["env"]}


@requires_postgres
def test_case_2_a_provider_configured_for_the_stored_kind_uses_it(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """CASE 2: codex configured for byos/codex (and declaring its secret too): the review Job
    gets the stored credential and not the declared one."""
    seen = _changed(tmp_path, monkeypatch, capsys, DECLARED + KINDS)
    assert seen["agent"] is not None, seen["left"]
    assert _models(seen) == ["file"]
    assert seen["run"]["credential_id"] == STORED, seen["run"]


@requires_postgres
def test_case_3_a_provider_with_no_kind_and_no_declared_secret_stops_with_the_reason(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """CASE 3: neither a stored kind nor a declared secret: no review Job, and the item stops
    for a person with the reason."""
    seen = _changed(tmp_path, monkeypatch, capsys, "")
    assert seen["agent"] is None
    left = seen["left"]
    assert left["state"] == "decision", left
    assert seen["stop"] == (
        "no review Job: the review stage run resolved to a byos/codex credential, and"
        " kernel.worker.providers.codex runs on none of that kind"
    )
    assert seen["run"]["credential_id"] == STORED, seen["run"]


@requires_postgres
def test_case_3_another_providers_login_under_an_alias_is_no_declared_secret(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """CASE 3: all the codex template declares is read where the deployment keeps its Claude
    login: no review Job is given it, and the item stops for a person with the reason."""
    seen = _changed(tmp_path, monkeypatch, capsys, FOREIGN)
    assert seen["agent"] is None
    assert seen["left"]["state"] == "decision", seen["left"]
    assert "kernel.worker.providers.codex runs on none of that kind" in seen["stop"]


@requires_postgres
@pytest.mark.parametrize("pin", ["stage", "item"])
def test_a_pin_the_provider_is_not_configured_for_stops_with_its_reason(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    pin: str,
) -> None:
    """The CASE 1 template with the stored credential pinned, for the stage or the item: a pin
    never falls through to the declared secret, and the run records no credential and why."""
    seen = _changed(tmp_path, monkeypatch, capsys, DECLARED, pin)
    assert seen["agent"] is None
    assert seen["left"]["state"] == "decision", seen["left"]
    run = seen["run"]
    assert run["credential_id"] is None and run["credential_scope"] is None, run
    assert (run["credential_step"], run["credential_reason"]) == (f"{pin}_pin", "pin_unsupported")
    assert "no stored credential kind" in run["credential_detail"], run
    assert "pin_unsupported" in seen["stop"], seen["stop"]


@requires_postgres
def test_finding_0_a_review_never_runs_on_a_provider_its_run_was_not_resolved_on(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The review stage is configured on claude after the review's run was resolved on codex,
    both on declared secrets: no Job is given the Claude token, and the item stops for a person
    with the reason."""
    seen = _changed(tmp_path, monkeypatch, capsys, DECLARED, switched=True)
    assert seen["run"]["provider"] == "codex", seen["run"]
    assert seen["agent"] is None, _models(seen)
    assert seen["left"]["state"] == "decision", seen["left"]
    assert seen["stop"] == (
        "no review Job: the review stage run resolved to the declared secrets of codex, and the"
        " stage now runs on claude (the stage's provider changed since); retry"
    )


@requires_postgres
@pytest.mark.parametrize(
    "codex",
    [
        pytest.param(ENDPOINT, id="endpoint"),
        pytest.param(ORGANIZATION, id="organization"),
        pytest.param(ORGANIZATION_KEY, id="organization mapped to a key"),
        pytest.param(ORGANIZATION_API_KEY, id="organization mapped to an api-key"),
        pytest.param(ORGANIZATION_LOGIN, id="organization mapped to the login"),
        pytest.param(ORGANIZATION_ALIAS, id="organization under an alias"),
    ],
)
def test_finding_1_a_provider_setting_is_no_declared_credential(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    codex: str,
) -> None:
    """All the codex template declares is a setting of its provider's, under its default Secret and
    key or any the deployment maps it to: no review Job starts on
    it with no model credential, and the item stops for a person with the reason."""
    seen = _changed(tmp_path, monkeypatch, capsys, codex)
    assert seen["agent"] is None, _models(seen)
    assert seen["left"]["state"] == "decision", seen["left"]
    assert "kernel.worker.providers.codex runs on none of that kind" in seen["stop"]
