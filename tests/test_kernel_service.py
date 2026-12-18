"""Acceptance (SY-V3-LANE-RUNTIME): the kernel service starts only on a complete configuration
and with every owner of the shipped table; its observer and its decision policy do what the
service relies on.

The settings, the assembly, the observer, the policy and the item workflow are real. The
observer test runs on the engine's development server and a fresh Postgres, with scripted
owners standing where the adapters would (the adapters themselves run in
tests/test_lane_runtime.py). Nothing here reaches GitHub or a cluster: assembling contacts
nothing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import pathlib
import shlex
import subprocess
import tempfile
import tomllib
from collections.abc import Iterator, Mapping
from dataclasses import replace
from typing import Any

import psycopg
import pytest
from cryptography.hazmat.primitives import serialization
from psycopg.rows import dict_row

from sortyard.api import permissions, view_requests
from sortyard.console import views
from sortyard.engine import Registry
from sortyard.engine.testing import local_engine, time_skipping_engine
from sortyard.kernel import policy, store
from sortyard.kernel.capabilities import Need
from sortyard.kernel.item import register, start_item
from sortyard.kernel.ledger import Ledger
from sortyard.kernel.observer import Observer
from sortyard.kernel.states import design_stage_text, load, shipped, spec_stage_text
from sortyard.kernel.store import Items
from sortyard.lane.github import RepositoryProbe
from sortyard.lane.runtime import build as runtime_build
from sortyard.services import kernel, view_agent
from sortyard.services.check_output import CheckOutput
from sortyard.services.github_apps import Apps
from tests.api_harness import WS, Api
from tests.fake_github import (
    APP_ID,
    KEY,
    OTHER_APP_ID,
    OTHER_KEY,
    OTHER_PEM,
    PEM,
    FakeGitHub,
    serving,
)
from tests.kernel_db import Connect, admitted, database
from tests.kernel_harness import SILENT, Owners, until
from tests.pg import requires_postgres
from tests.runtime_harness import LANE as LANE_TEXT
from tests.runtime_harness import world as runtime_world
from tests.verify_table import verify_table
from tests.worker_harness import LANE

ROOT = pathlib.Path(__file__).resolve().parent.parent
PASSWORD = "the-database-password-no-one-prints"
WORKER = """
[agents]
build = ["agent", "--build"]
fix = ["agent", "--fix"]
review = ["agent", "--review"]
[secrets]
MODEL_API_KEY = { secret = "models", key = "api-key" }
[services]
cluster-api = "http://cluster-api.test/healthz"
"""
# The shipped table's owners (the planning stage's `dependency-planner` among them, G3) and
# the preflight's `capability-checker`, which the runtime keeps for items on a table with it.
SHIPPED_OWNERS = sorted(
    {state.owner for state in shipped().states.values() if state.owner and not state.decision}
)
# The spec stage's writer is registered too, for a project table with a spec stage (SY-DEC-045).
TABLE_OWNERS = sorted(
    {state.owner for state in verify_table().states.values() if state.owner and not state.decision}
    | set(SHIPPED_OWNERS)
    # And the design workflow's designer and design reviewer (SY-DEC-046).
    | (
        {state.owner for state in load(spec_stage_text()).states.values() if state.owner}
        | {state.owner for state in load(design_stage_text()).states.values() if state.owner}
    )
    - {state.owner for state in shipped().states.values() if state.decision}
)


def environment(root: pathlib.Path) -> dict[str, str]:
    """A complete configuration, as a deployment mounts it."""
    (root / "lanes").mkdir()
    (root / "lanes" / "walwarden.toml").write_text(LANE_TEXT)
    (root / "worker.toml").write_text(WORKER)
    (root / "app.pem").write_bytes(PEM)
    (root / "kube-token").write_text("a-cluster-token\n")
    return {
        "SORTYARD_ENGINE_TARGET": "engine.test:7233",
        "SORTYARD_DATABASE_HOST": "db.test",
        "SORTYARD_DATABASE_NAME": "sortyard",
        "SORTYARD_DATABASE_USER": "sortyard",
        "SORTYARD_DATABASE_PASSWORD": PASSWORD,
        "SORTYARD_LANES_DIR": str(root / "lanes"),
        "SORTYARD_WORKER_CONFIG": str(root / "worker.toml"),
        "SORTYARD_GITHUB_APP_ID": APP_ID,
        "SORTYARD_GITHUB_APP_KEY_FILE": str(root / "app.pem"),
        "SORTYARD_JOBS_NAMESPACE": "lanes",
        "SORTYARD_KUBE_URL": "http://kube.test",
        "SORTYARD_KUBE_TOKEN_FILE": str(root / "kube-token"),
    }


def test_the_service_exits_non_zero_and_names_every_missing_required_setting(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A missing required setting stops the service before it starts, with what is missing
    named; there are no optional credentials, and no value is printed."""
    complete = environment(tmp_path)
    assert kernel.main([], env={}) == 2
    said = capsys.readouterr().err
    assert all(name in said for name in kernel.REQUIRED)
    for name in kernel.REQUIRED:
        without = {key: value for key, value in complete.items() if key != name}
        assert kernel.main([], env=without) == 2, name
        said = capsys.readouterr().err
        assert name in said and PASSWORD not in said
        assert not [other for other in kernel.REQUIRED if other != name and other in said]
    # Cluster access is required too: a token file for a named API server, or a pod's own.
    assert kernel.main([], env={**complete, "SORTYARD_KUBE_TOKEN_FILE": ""}) == 2
    assert "SORTYARD_KUBE_TOKEN_FILE" in capsys.readouterr().err
    outside = {k: v for k, v in complete.items() if not k.startswith("SORTYARD_KUBE")}
    assert kernel.main([], env=outside) == 2
    assert "SORTYARD_KUBE_URL" in capsys.readouterr().err
    # In a pod, the service account stands in for both.
    in_cluster = {**outside, "KUBERNETES_SERVICE_HOST": "10.0.0.1"}
    assert kernel.Settings.from_env(in_cluster).kube_url is None


def test_a_setting_that_is_present_and_wrong_stops_the_service_too(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    complete = environment(tmp_path)
    (tmp_path / "empty").mkdir()
    (tmp_path / "not-a-key.pem").write_text("not a key")
    (tmp_path / "no-reviewer.toml").write_text(WORKER.replace("review =", "# review ="))
    (tmp_path / "unknown.toml").write_text(WORKER + "\n[surprise]\nkey = 1\n")
    (tmp_path / "broken").mkdir()
    (tmp_path / "broken" / "lane.toml").write_text(LANE_TEXT.replace("slots = 2", "slots = 0"))
    (tmp_path / "policy.toml").write_text('version = 1\n[[rules]]\nanswer = "wait"\n')
    wrong = {
        "SORTYARD_GITHUB_APP_KEY_FILE": [
            str(tmp_path / "missing.pem"),
            str(tmp_path / "not-a-key.pem"),
        ],
        "SORTYARD_WORKER_CONFIG": [
            str(tmp_path / "no-reviewer.toml"),
            str(tmp_path / "unknown.toml"),
        ],
        "SORTYARD_LANES_DIR": [str(tmp_path / "empty"), str(tmp_path / "broken")],
        "SORTYARD_DECISION_POLICY": [str(tmp_path / "policy.toml")],
        "SORTYARD_OBSERVER_INTERVAL_SECONDS": ["0", "soon"],
        # An http://host:port proxy only, with no credential in it (said on stderr otherwise).
        "SORTYARD_OTLP_PROXY": ["socks5://tailnet:1055", "http://u:secret@tailnet:1055"],
    }
    for name, values in wrong.items():
        for value in values:
            assert kernel.main([], env={**complete, name: value}) == 2, (name, value)
            said = capsys.readouterr().err
            assert said.startswith("sortyard-kernel: ") and PASSWORD not in said, said


def test_the_service_registers_every_owner_of_the_shipped_table_and_refuses_one_missing(
    tmp_path: pathlib.Path,
) -> None:
    """Every owner the shipped table names has a function on the worker and, where its work
    ends outside the kernel, a look for the observer; an owner name with no owner registered
    is refused when the worker is put together."""
    settings = kernel.Settings.from_env(environment(tmp_path))
    # What a log line or a traceback shows of the settings holds no credential.
    shown = repr(settings)
    assert PASSWORD in settings.conninfo and PASSWORD not in shown
    assert PEM.decode().splitlines()[1] not in shown and "PRIVATE KEY" not in shown
    assert settings.interval == 15 and settings.worker.secret_ref("MODEL_API_KEY") == (
        "models",
        "api-key",
    )
    assert settings.worker.agents["review"] == ["agent", "--review"]
    assert set(settings.lanes) == {"walwarden"} and settings.lanes["walwarden"].slots == 2
    runtime = kernel.assemble(settings)
    assert sorted(runtime.owners) == TABLE_OWNERS
    runtime.register(Registry())  # nothing missing
    # The capability checker and dependency planner answer in their own steps.
    # The person observer only watches for an externally merged pull request.
    assert sorted(set(TABLE_OWNERS) - set(runtime.looks)) == [
        "capability-checker",
        "dependency-planner",
    ]
    assert runtime.owners["person"]({"state": "merging"}) is None
    for owner in SHIPPED_OWNERS:
        without = {name: fn for name, fn in runtime.owners.items() if name != owner}
        with pytest.raises(ValueError) as refused:
            replace(runtime, owners=without).register(Registry())
        assert owner in str(refused.value)


def with_apps(root: pathlib.Path, *apps: dict[str, Any]) -> dict[str, str]:
    """A complete configuration with more Apps; a key file is written for each that names
    none."""
    root.mkdir(exist_ok=True)
    for app in apps:
        if "key-file" not in app:
            app["key-file"] = str(root / f"{app['name']}.pem")
            pathlib.Path(app["key-file"]).write_bytes(OTHER_PEM)
    return {**environment(root), "SORTYARD_GITHUB_APPS": json.dumps(apps)}


def app(name: str, *repositories: str, **more: str) -> dict[str, Any]:
    return {"name": name, "app-id": OTHER_APP_ID, "repositories": list(repositories), **more}


def test_each_repository_is_served_by_the_app_that_names_it_and_the_rest_by_the_default(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A routed repository's token is minted by its own App, through the App's own
    installation; another owner's by the default App. The default App is not installed on the
    routed owner, so a token from the wrong App is refused by the fake. The port is the one
    the assembled kernel hands its lane runtime, and a lane operation (the preflight probe of
    a repository need) runs on it."""
    fake = FakeGitHub(APP_ID, KEY.public_key())
    fake.install(OTHER_APP_ID, OTHER_KEY.public_key(), "sortyard")
    handed: dict[str, Any] = {}

    def build(**given: Any) -> Any:
        handed.update(given)
        return runtime_build(**given)

    monkeypatch.setattr(kernel, "build", build)
    with serving(fake) as url:
        for name in ("sortyard/sortyard", "noncelogic/walwarden", "noncelogic/walwarden-ui"):
            fake.repo(name)
        env = with_apps(tmp_path, app("sortyard", "sortyard/sortyard"))
        settings = kernel.Settings.from_env({**env, "SORTYARD_GITHUB_API_URL": url})
        kernel.assemble(settings)
        github = handed["github"]
        lane = settings.lanes["walwarden"]
        routed = replace(
            lane, repositories={"sortyard/sortyard": next(iter(lane.repositories.values()))}
        )
        probed = RepositoryProbe(github)(Need.parse("repository:sortyard/sortyard"), routed)
        assert probed.passed, probed
        for repository, minter in (
            ("sortyard/sortyard", OTHER_APP_ID),
            ("noncelogic/walwarden", APP_ID),
            ("noncelogic/walwarden-ui", APP_ID),
        ):
            token = github.token(repository, {"contents": "read"})
            assert fake.minted_by[token.value] == minter, repository
            assert github.refs(token, repository, "heads/main")[0].name == "refs/heads/main"
    fake.verify()
    # An exact name beats owner/*; names compare without case; anything else is the default's.
    first, second, default = (CheckOutput(APP_ID, PEM) for _ in range(3))
    apps = Apps(default, {"one": (["sortyard/*"], first), "two": (["Sortyard/Sortyard"], second)})
    assert apps.of("sortyard/sortyard") is second and apps.of("SORTYARD/kernel") is first
    assert apps.of("noncelogic/sortyard") is default and Apps(default).of("a/b") is default


def test_an_overlapping_app_or_one_without_its_key_stops_the_service(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "bad.pem").write_text("not a key")
    locked = serialization.BestAvailableEncryption(b"a-password")
    (tmp_path / "locked.pem").write_bytes(
        OTHER_KEY.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, locked
        )
    )
    refused = {
        "sortyard/* is matched by two Apps: a and b": (
            app("a", "sortyard/*"),
            app("b", "noncelogic/x", "sortyard/*"),
        ),
        "SORTYARD/kernel is matched by two Apps: a and b": (
            app("a", "sortyard/kernel"),
            app("b", "SORTYARD/kernel"),
        ),
        "App a: cannot read its key": (app("a", "x/y", **{"key-file": "/missing.pem"}),),
        "SORTYARD_GITHUB_APPS: App a: ": (
            app("a", "x/y", **{"key-file": str(tmp_path / "bad.pem")}),
        ),
        "App a: its key: Password was not given": (
            app("a", "x/y", **{"key-file": str(tmp_path / "locked.pem")}),
        ),
        "App a needs app-id, key-file and repositories": (app("a"),),
        "'sortyard/x\\n' is not owner/name or owner/*": (app("a", "sortyard/x\n"),),
        "'sortyard' is not owner/name or owner/*": (app("a", "sortyard"),),
    }
    for number, (message, apps) in enumerate(refused.items()):
        assert kernel.main([], env=with_apps(tmp_path / str(number), *apps)) == 2, message
        said = capsys.readouterr().err
        assert message in said and "PRIVATE KEY" not in said, said


def test_sortyard_kernel_is_a_console_script_of_the_package() -> None:
    scripts = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["scripts"]
    assert scripts["sortyard-kernel"] == "sortyard.services.kernel:main"


def test_the_decision_policy_answers_what_a_rule_covers_and_nothing_else() -> None:
    """The decision step answers from the first matching rule; a question no rule covers gets
    no answer, so the item's default and then the table's apply. The shipped policy has three
    rules first, for an operator's withdraw and recheck requests and for an escalated item nobody
    answered by its limit (below), then a person's answers by role (D3), and answers nothing
    else.
    A file that cannot be read in full is refused."""
    # 3, and D3's: 13 answers an operator, 15 an admin; and the drain's start and resume, for each
    assert len(policy.shipped().rules) == 35
    assert policy.shipped().decide({"state": "building", "cause": "limit"}) is None
    loaded = policy.load(
        """
version = 1
[[rules]]
state = "building"
outcome = "no-change"
answer = "wait"
reverse = "ask for a rebuild"
[[rules]]
state = "building"
answer = "rebuild"
reverse = "ask to resume"
[[rules]]
cause = "limit"
action = "narrow-or-split"
answer = "wait"
reverse = "ask to resume"
"""
    )

    def answer(**question: Any) -> str | None:
        reply = loaded.decide(
            {"state": None, "cause": None, "outcome": None, "action": None, **question}
        )
        assert reply is None or set(reply) == {"answer", "reverse"}
        return None if reply is None else reply["answer"]

    assert answer(state="building", cause="outcome", outcome="no-change") == "wait"
    assert answer(state="building", cause="limit") == "rebuild"  # the first rule did not match
    assert answer(state="fixing", cause="limit", action="narrow-or-split") == "wait"
    assert answer(state="fixing", cause="limit") is None
    assert answer(state="merging", cause="request") is None
    # The shipped rule: a withdraw request with the role operator, and nothing near it.
    shipped_rule = policy.shipped().decide

    def asked(answer: str, **by: Any) -> dict[str, Any]:
        request = {"id": "req-1", "answer": answer, "reason": "moving", "by": by}
        return {"state": "building", "cause": "request", "request": request}

    granted = shipped_rule(asked("withdraw", kind="operator", id="op-1", role="operator"))
    assert granted is not None and granted["answer"] == "withdraw" and granted["reverse"]
    assert verify_table().state("decision").next["withdraw"] == "withdrawn"
    # An admin is granted every answer of a person (D3), on a request requestItemChange checked
    # against the item's question; one it did not check (an item whose table lists no answers,
    # such as one admitted before them) is decided as before.
    admins = asked("withdraw", kind="operator", id="op-1", role="admin")
    assert shipped_rule(admins) is None
    by_admin = shipped_rule({**admins, "request": {**admins["request"], "via": "answers"}})
    assert by_admin is not None and by_admin["answer"] == "withdraw"
    for refused in (
        asked("withdraw", kind="agent", id="sa-1", role="conductor"),
        asked("withdraw", kind="operator", id="operator"),
        asked("resume", kind="operator", id="op-1", role="operator"),
        {**asked("withdraw", role="operator"), "cause": "limit"},
        {"state": "building", "cause": "request", "request": "withdraw", "role": "operator"},
        {"state": "building", "cause": "request", "request": {"answer": "withdraw", "by": 7}},
    ):
        assert shipped_rule(refused) is None, refused
    # The second shipped rule (SY-V3-RED-FIXED-ON-BASE): an operator's recheck request.
    recheck = shipped_rule(asked("recheck", kind="operator", id="op-1", role="operator"))
    assert recheck is not None and recheck["answer"] == "recheck" and recheck["reverse"]
    assert verify_table().state("decision").next["recheck"] == "checking"
    admin_recheck = asked("recheck", kind="operator", id="op-1", role="admin")
    assert shipped_rule(admin_recheck) is None  # not checked against a question: as before
    checked = {**admin_recheck, "request": {**admin_recheck["request"], "via": "answers"}}
    assert shipped_rule(checked) is not None  # D3
    # The third (SY-V3-ESCALATION-FREES-SLOT): escalated past its limit is withdrawn; an
    # escalated item's other questions, and that action from another state, are not covered.
    unanswered = {"state": "escalated", "cause": "limit", "action": "unanswered"}
    defaulted = shipped_rule(unanswered)
    assert defaulted is not None and defaulted["answer"] == "withdraw" and defaulted["reverse"]
    for near in ({"state": "escalated", "cause": "request"}, {**unanswered, "state": "fixing"}):
        assert shipped_rule(near) is None, near
    # The two request keys work in any policy file, beside the others.
    by_role = policy.load(
        'version = 1\n[[rules]]\nrole = "admin"\nrequest = "rebuild"\nstate = "fixing"\n'
        'answer = "rebuild"\nreverse = "ask to resume"\n'
    )
    assert by_role.decide({**asked("rebuild", role="admin"), "state": "fixing"}) is not None
    assert by_role.decide(asked("rebuild", role="admin")) is None
    assert by_role.decide({**asked("rebuild", role="operator"), "state": "fixing"}) is None
    for broken in (
        "not toml [",
        "version = 2\nrules = []",
        "version = 1\nrules = 3",
        "version = 1\nsurprise = true",
        'version = 1\n[[rules]]\nanswer = "wait"',  # no way to reverse it
        'version = 1\n[[rules]]\nanswer = "wait"\nreverse = "x"\nwhen = "never"',
        'version = 1\n[[rules]]\nanswer = "wait"\nreverse = ""',
        'version = 1\n[[rules]]\nanswer = "wait"\nreverse = "x"\nstate = 3',
    ):
        with pytest.raises(ValueError):
            policy.load(broken)


def test_an_item_takes_the_policys_answer_and_falls_to_the_tables_default_without_one() -> None:
    """Through the real workflow: a build that changed nothing goes to the decision; with a
    rule the item waits, recorded as the policy's answer; with no rule it resumes, by the
    table's default."""
    rule = 'version = 1\n[[rules]]\nstate = "building"\noutcome = "no-change"\n'
    rule += 'answer = "wait"\nreverse = "send the item a rebuild request"\n'
    events: list[Mapping[str, Any]] = []
    owners = Owners(
        script={"building": [{"outcome": "no-change"}, {"outcome": "no-change"}, SILENT]}
    )

    async def scenario() -> None:
        for name, decide in (
            ("RULED", policy.load(rule).decide),
            ("UNRULED", policy.shipped().decide),
        ):
            registry = Registry()
            by_owner = {s.owner: owners.owner for s in verify_table().states.values() if s.owner}
            register(
                registry, owners=by_owner, decide=decide, record=events.append, table=verify_table()
            )
            async with time_skipping_engine() as skipping:
                worker = asyncio.create_task(skipping.engine.run_worker(registry))
                try:
                    identifier = await start_item(
                        skipping.engine, name, tenant="acme", table=verify_table()
                    )
                    await until(
                        lambda: skipping.engine.recorded(identifier),  # noqa: B023
                        lambda recorded: recorded.idle,
                        f"{name} at rest",
                    )
                finally:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(scenario())

    def decided(item: str) -> list[tuple[str, str, str]]:
        return [
            (event["decision"]["answer"], event["decision"]["source"], event["state"])
            for event in events
            if event["item"] == item and event.get("decision")
        ]

    assert decided("RULED") == [("wait", "policy", "waiting")]
    assert decided("UNRULED")[0] == ("resume", "table", "building")


@pytest.fixture
def connect() -> Iterator[Connect]:
    yield from database()


@requires_postgres
def test_one_look_that_raises_does_not_stop_the_pass_for_other_items(
    connect: Connect, caplog: pytest.LogCaptureFixture
) -> None:
    """A pass asks each open stay's owner; one that raises, or answers something that is not
    an outcome, is passed over and the other items are still reported."""
    lanes = {LANE.name: replace(LANE, slots=3)}
    owners = Owners(script={"building": [SILENT, SILENT, SILENT]})
    looked: list[str] = []
    broken = {"X": True}

    def look(stay: Mapping[str, Any]) -> Any:
        looked.append(stay["item"])
        if stay["item"] == "X" and broken["X"]:
            raise RuntimeError("the cluster did not answer")
        if stay["item"] == "Z":
            return "built"  # not a reply
        return {"outcome": "built", "detail": {"head": "ab" * 20}}

    async def scenario() -> None:
        registry = Registry()
        by_owner = {s.owner: owners.owner for s in verify_table().states.values() if s.owner}
        register(
            registry,
            owners=by_owner,
            decide=owners.decide,
            record=Ledger(connect).record,
            table=verify_table(),
        )
        items = Items(connect)

        async def states() -> dict[str, str]:
            with connect() as conn:
                return dict(conn.execute("SELECT id, state FROM sortyard.item").fetchall())

        async with local_engine() as local:
            worker = asyncio.create_task(local.engine.run_worker(registry))
            try:
                for item in "XYZ":
                    admitted(connect, lanes, item, lane=LANE.name)
                    await start_item(local.engine, item, tenant=WS, table=verify_table())
                await until(states, lambda s: set(s.values()) == {"building"}, "three builds")
                observer = Observer(local.engine, items.open_stays, {"executor": look})
                with caplog.at_level(logging.WARNING, logger="sortyard.kernel.observer"):
                    assert await observer.run_pass() == 1
                assert looked == ["X", "Y", "Z"]
                await until(states, lambda s: s["Y"] == "merged", "Y merged")
                assert (await states()) == {"X": "building", "Y": "merged", "Z": "building"}
                # Another pass, with the failure gone: X is reported; Z still says nothing.
                broken["X"] = False
                assert await observer.run_pass() == 1
                await until(states, lambda s: s["X"] == "merged", "X merged")
                assert (await states())["Z"] == "building"
                # An owner with no look is left to its limit; a pass over it sends nothing.
                assert await Observer(local.engine, items.open_stays, {}).run_pass() == 0
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(scenario())
    (warned,) = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert warned.args is not None and "X" in warned.args


def test_jobs_run_on_stored_credentials_only_with_the_kubernetes_store(
    tmp_path: pathlib.Path,
) -> None:
    """SY-DEC-031: the kernel reads the credentials of the kubernetes store (the Secrets a Job
    can reference), through its own cluster client; another store leaves Jobs on lane secrets."""
    from sortyard.services.credential_pool import StoreCredentialPool

    env = environment(tmp_path)
    settings = kernel.Settings.from_env(env)
    assert settings.credential_store == "kubernetes"
    jobs = settings.jobs()
    assert isinstance(kernel.credential_pool(settings, jobs), StoreCredentialPool)
    other = kernel.Settings.from_env({**env, "SORTYARD_CREDENTIAL_STORE": "vault"})
    assert kernel.credential_pool(other, other.jobs()) is None
    # The pool knows whose the store's credentials are (another workspace's are never used).
    assert settings.credential_workspace is None
    ours = kernel.Settings.from_env({**env, "SORTYARD_CREDENTIAL_WORKSPACE": "ws-estate"})
    assert ours.credential_workspace == "ws-estate"
    pool = kernel.credential_pool(ours, ours.jobs())
    assert pool is not None and pool._workspace == "ws-estate"


# --- the view agent (sy-kernel-view-agent-v2, owner intent I96) ----------------------------
# A person files a view request through the API; the kernel service (`kernel.serve`, as its
# console script runs it, configured from its environment) answers it with one Job on the fake
# cluster (contract-checked), and the answer is read back through the API.

VIEW_ENV = {
    "SORTYARD_VIEW_AGENT_IMAGE": "ghcr.io/sortyard/view-agent:test",
    "SORTYARD_VIEW_AGENT_COMMAND": '["view-agent", "--answer"]',
}
CATALOG_ID = views.CATALOG_ID


def view_spec(component: str = "Table", operation: str = "listItems") -> dict[str, Any]:
    return {
        "route": "/projects/{project_id}/my-board",
        "a2ui": [
            {"version": "1.0", "createSurface": {"surfaceId": "board", "catalogId": CATALOG_ID}},
            {
                "version": "1.0",
                "updateComponents": {
                    "surfaceId": "board",
                    "components": [
                        {"id": "root", "component": "Column", "children": ["items"]},
                        {
                            "id": "items",
                            "component": component,
                            "rows": {"@path": "/items/items"},
                            "columns": [{"key": "title", "header": "Title", "kind": "text"}],
                        },
                    ],
                },
            },
        ],
        "bindings": [
            {"path": "/items", "operation": operation, "params": {"project_id": "{project_id}"}}
        ],
    }


class ViewService:
    """The kernel service (`kernel.serve`) on the world, its view agent's loop paced by the
    test: `view_pass` lets it pass once more and waits for that pass to end. Every other loop
    of the service waits for ever after its first pass."""

    def __init__(self, world: Any, env: Mapping[str, str]) -> None:
        self._passes = 0
        self._go = asyncio.Event()
        settings = kernel.Settings.from_env({**world.env, **env})

        async def hold(interval: float) -> None:
            await asyncio.Event().wait()

        self._task = asyncio.create_task(
            kernel.serve(
                settings, sleep=hold, collect_sleep=hold, upkeep_sleep=hold, view_sleep=self._sleep
            )
        )

    async def _sleep(self, interval: float) -> None:
        self._passes += 1
        self._go.clear()
        await self._go.wait()

    async def view_pass(self) -> None:
        """The view agent's next pass, ended (the first is the one the service starts with)."""
        wanted = self._passes + 1
        if self._passes:
            self._go.set()
        until = asyncio.get_running_loop().time() + 30
        while self._passes < wanted:
            assert not self._task.done(), self._task
            assert asyncio.get_running_loop().time() < until, "the view agent made no pass"
            await asyncio.sleep(0.01)

    async def stop(self) -> None:
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)


def _ask(api: Api, prompt: str, base: str | None = None) -> str:
    body: dict[str, Any] = {"prompt": prompt}
    if base is not None:
        body["base_view_id"] = base
    filed = api.ws("POST", "/view-requests", "operator", body)
    assert filed.status == 201, filed.body
    return str(filed.body["id"])


def _read(api: Api, request_id: str) -> dict[str, Any]:
    got = api.ws("GET", f"/view-requests/{request_id}", "viewer")
    assert got.status == 200, got.body
    return dict(got.body)


def _view_jobs(cluster: Any) -> list[str]:
    return [n for n in cluster.names("job") if n.startswith(view_agent.JOB_PREFIX)]


def _kept(api: Api, request_id: str) -> list[dict[str, Any]]:
    """What the kernel kept of the request's Jobs before deleting them (R4)."""
    with psycopg.connect(api.conninfo) as conn, conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            "SELECT pod, unstarted, truncated, log, messages, workspace_id"
            " FROM sortyard.console_view_job"
            " WHERE request_id = %s",
            (request_id,),
        ).fetchall()


def _viewing(
    tmp_path: pathlib.Path,
    env: Mapping[str, str] = VIEW_ENV,
    before: Any = None,
) -> Any:
    """Run `scenario(world, service)` on a world whose kernel service has the view agent `env`
    configures; `before(world)` runs first (with the service not yet started)."""

    def run(scenario: Any) -> None:
        async def go() -> None:
            async with runtime_world(tmp_path) as world:
                if before is not None:
                    before(world)
                service = ViewService(world, env)
                try:
                    await scenario(world, service)
                finally:
                    await service.stop()
                assert world.cluster.violations == []

        asyncio.run(go())

    return run


@requires_postgres
def test_view_agent_case_1_one_unbound_job_per_pending_request(tmp_path: pathlib.Path) -> None:
    """A pending request launches exactly one view Job whose brief holds the prompt, the base
    view (the workspace's saved one, as getView serves it), the catalog and the bindable read
    operations, and whose environment and mounts hold no API token, no GitHub token and no
    stored credential; a later pass launches no second Job for it."""

    def saved_board(world: Any) -> None:
        saved = world.api.ws(
            "PUT", "/views/board", "operator", {"title": "Our board", "spec": view_spec()}
        )
        assert saved.status in (200, 201), saved.body

    async def scenario(world: Any, service: ViewService) -> None:
        api, cluster = world.api, world.cluster
        request_id = _ask(api, "A board of my items by state", base="board")
        await service.view_pass()
        await service.view_pass()
        name = view_agent.job_name(request_id)
        assert _view_jobs(cluster) == [name]
        # The brief: the prompt, the base view, the catalog and the bindable read operations.
        text = cluster.get("configmap", name)["data"]["brief.json"]
        held = json.loads(text)
        assert held["prompt"] == "A board of my items by state"
        served = api.ws("GET", "/views/board", "viewer").body
        assert held["base_view"]["title"] == "Our board" == served["title"]
        assert held["base_view"]["spec"] == served["spec"] == view_spec()
        assert held["catalog"]["id"] == CATALOG_ID
        assert set(held["catalog"]["components"]) == set(views.catalog_components())
        bindable = {op["operation"] for op in held["operations"]}
        assert "listItems" in bindable and "getItem" in bindable
        for name_ in bindable:
            op = permissions.OPERATIONS[name_]
            assert op.method == "GET" and "viewer" in op.roles
        assert "listPersonalCredentials" not in bindable and "createViewRequest" not in bindable
        # One deadline (R6): the brief's last line, the Job's environment, the Job's own record.
        job = cluster.get("job", name)
        container = job["spec"]["template"]["spec"]["containers"][0]
        deadline = {e["name"]: e["value"] for e in container["env"]}["SORTYARD_DEADLINE"]
        assert text.splitlines()[-1].strip() == f'"deadline": "{deadline}"}}'
        assert job["metadata"]["annotations"][view_agent.DEADLINE_ANNOTATION] == deadline
        assert "date -u" in held["rule"]
        # No API token, no GitHub token, no stored credential: no Secret named or mounted.
        pod = job["spec"]["template"]["spec"]
        assert pod["automountServiceAccountToken"] is False
        dumped = json.dumps(job)
        assert "secretKeyRef" not in dumped and "secretRef" not in dumped
        assert '"secret"' not in dumped
        assert all(token not in dumped for token in api.tokens.values())
        assert all(token not in dumped for token in world.fake.minted())
        for made in pod["containers"]:
            names = {e["name"] for e in made.get("env", ())}
            assert names == {"SORTYARD_BRIEF", "SORTYARD_DEADLINE", "SORTYARD_ANSWER"}
            assert "envFrom" not in made
        assert {v["name"] for v in pod["volumes"]} == {"brief", "tmp"}
        assert not [n for n in cluster.names("secret") if n.startswith(view_agent.JOB_PREFIX)]
        # Later passes launch no second Job for it.
        await service.view_pass()
        creates = [x for x in cluster.exchanges if x.method == "POST" and x.path.endswith("/jobs")]
        assert _view_jobs(cluster) == [name]
        assert sum(1 for x in creates if x.request["metadata"]["name"] == name) == 1
        assert _read(api, request_id)["state"] == "pending"

    _viewing(tmp_path, before=saved_board)(scenario)


DEEP = "[" * 3000 + "]" * 3000
WRITE_ANSWER = 'printf "%s" "$ANSWER" > "$SORTYARD_ANSWER"'


def _ran(
    cluster: Any,
    name: str,
    agent: str,
    *,
    finish: bool = True,
    message: str = "",
    **env: str,
) -> bytes:
    """The view Job's container runs: its command as the kernel made it (the wrapper), with the
    agent `sh -c agent` (given `env`) in place of the configured one; what it prints is the
    container's log, and it ends with the wrapper's exit status (`finish`)."""
    made = cluster.get("job", name)["spec"]["template"]["spec"]["containers"][0]
    command = made["command"]
    head = command[: command.index("sortyard-view") + 1]
    with tempfile.TemporaryDirectory() as scratch:
        given = {e["name"]: e["value"] for e in made["env"]}
        given[view_agent.ANSWER_ENV] = f"{scratch}/answer.json"  # its /tmp
        ran = subprocess.run(
            [*head, "/bin/sh", "-c", agent],
            env={"PATH": os.environ["PATH"], **given, **env},
            capture_output=True,
            timeout=120,
            check=False,
        )
    assert ran.stderr == b"", ran.stderr  # everything the agent printed is in its log
    cluster.write(name, view_agent.CONTAINER, ran.stdout.decode("latin-1"))
    if finish:
        cluster.finish(name, message, exit_code=ran.returncode, container=view_agent.CONTAINER)
    return ran.stdout


def _killed(cluster: Any, name: str, printed: str, message: str = "") -> None:
    """The view Job's container was killed at its deadline while the agent ran: the wrapper's
    start line and what it passed on are its log, and no end line."""
    cluster.write(name, view_agent.CONTAINER, view_agent.START_MARK + "\n" + printed)
    cluster.finish(name, message, container=view_agent.CONTAINER, running=["view"])
    cluster.fail(name, "DeadlineExceeded")


def test_view_agent_case_l_the_wrapper_bounds_the_log_at_its_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CASE L: the wrapper the Job runs prints its start line, the agent's combined standard
    output and error up to LOG_CAP bytes, then the LOG_TRUNCATED marker line when bytes were
    dropped, then the agent's answer file as one final answer line capped at ANSWER_CAP, and
    exits with the agent's status. The agent is never stopped by the cap: it runs to its end."""
    monkeypatch.setattr(view_agent, "LOG_CAP", 4096)
    monkeypatch.setattr(view_agent, "ANSWER_CAP", 2048)
    script = view_agent.wrapper()
    with tempfile.TemporaryDirectory() as scratch:
        answer = f"{scratch}/answer.json"
        agent = (
            "echo out; echo err >&2; head -c 50000 /dev/zero | tr '\\0' x;"
            ' printf "{\\n  \\"a\\": \\"%s\\"}" "$(head -c 5000 /dev/zero | tr "\\0" y)"'
            ' > "$SORTYARD_ANSWER"; touch "$SORTYARD_ANSWER.done"; exit 7'
        )
        ran = subprocess.run(
            ["/bin/sh", "-c", script, "sortyard-view", "/bin/sh", "-c", agent],
            env={"PATH": os.environ["PATH"], "SORTYARD_ANSWER": answer},
            capture_output=True,
            timeout=60,
            check=False,
        )
        assert pathlib.Path(answer + ".done").exists()  # it ran to its end
    assert ran.returncode == 7 and ran.stderr == b""
    lines = ran.stdout.split(b"\n")
    assert lines[0] == view_agent.START_MARK.encode()
    assert lines[1:3] == [b"out", b"err"]
    assert store.LOG_TRUNCATED.encode() in lines
    assert lines[-1] == b"" and lines[-2].startswith(view_agent.ANSWER_MARK.encode())
    assert len(lines[-2]) == len(view_agent.ANSWER_MARK) + 2048  # capped, one line
    assert len(ran.stdout) <= 4096 + 2048 + 200
    # Within the cap: no marker, and an answer kept whole on one line.
    with tempfile.TemporaryDirectory() as scratch:
        ran = subprocess.run(
            ["/bin/sh", "-c", script, "sortyard-view", "/bin/sh", "-c", WRITE_ANSWER],
            env={
                "PATH": os.environ["PATH"],
                "SORTYARD_ANSWER": f"{scratch}/a",
                "ANSWER": '{"a":\n1}',
            },
            capture_output=True,
            timeout=60,
            check=False,
        )
    assert ran.returncode == 0
    assert store.LOG_TRUNCATED.encode() not in ran.stdout
    assert ran.stdout.split(b"\n")[-2] == view_agent.ANSWER_MARK.encode() + b'{"a": 1}'


@requires_postgres
def test_view_agent_case_2_an_answer_is_recorded_only_if_it_passes_saveviews_check(
    tmp_path: pathlib.Path,
) -> None:
    """Each Job's answer (the file the agent wrote, printed by the wrapper as its log's final
    line, of any size up to ANSWER_CAP, larger than a termination message holds) goes through
    saveView's check: answered with the spec when it passes, failed with the reasons when not;
    one answer that cannot be checked holds up no other request."""
    overview = views.builtin_views()["overview"]["spec"]
    assert len(json.dumps(overview, separators=(",", ":"))) > 4096
    forged = "echo " + shlex.quote(view_agent.ANSWER_MARK + json.dumps(view_spec())) + "; "
    answers: list[tuple[str, str, str | None]] = [
        # (the agent's script, its answer, what a failure says, or None)
        (WRITE_ANSWER, json.dumps(view_spec()), None),
        (WRITE_ANSWER, json.dumps(overview, separators=(",", ":")), None),
        (WRITE_ANSWER, DEEP, "nested too deeply"),
        (WRITE_ANSWER, "a board, by state", "not JSON"),
        (WRITE_ANSWER, json.dumps(["not", "a", "spec"]), ""),
        (WRITE_ANSWER, json.dumps(view_spec(component="Marquee")), "not in Sortyard's catalog"),
        (WRITE_ANSWER, json.dumps(view_spec(operation="createViewRequest")), "a view only reads"),
        (
            WRITE_ANSWER,
            json.dumps(view_spec(operation="listPersonalCredentials")),
            "a viewer may not call",
        ),
        # An answer line the agent printed itself is not its answer: it wrote none.
        (forged + "true", "", "gave no answer"),
        (
            "{ printf '{\"a\": \"'; head -c 1100000 /dev/zero | tr '\\0' x; printf '\"}'; }"
            ' > "$SORTYARD_ANSWER"',
            "",
            f"cut at {view_agent.ANSWER_CAP} bytes",
        ),
    ]

    async def scenario(world: Any, service: ViewService) -> None:
        api, cluster = world.api, world.cluster
        asked = [_ask(api, f"View {n}") for n in range(len(answers))]
        await service.view_pass()
        for request_id, (agent, answer, _) in zip(asked, answers, strict=True):
            name = view_agent.job_name(request_id)
            _ran(cluster, name, "echo thinking about it; " + agent, ANSWER=answer)
        await service.view_pass()
        for request_id, (_, answer, says) in zip(asked, answers, strict=True):
            got = _read(api, request_id)
            if says is None:
                assert got["state"] == "answered", got
                assert got["answer_spec"] == json.loads(answer) and got["reasons"] is None
            else:
                assert got["state"] == "failed", got
                assert got["answer_spec"] is None and got["reasons"]
                assert any(says in reason for reason in got["reasons"]), got["reasons"]
            name = view_agent.job_name(request_id)
            assert name not in cluster.names("job")  # collected, then removed
            assert name not in cluster.names("configmap")
            # Its log was kept before the Job was deleted (R4).
            kept = _kept(api, request_id)
            assert len(kept) == 1 and kept[0]["unstarted"] is False, kept
            assert "thinking about it" in kept[0]["log"][view_agent.CONTAINER]
            assert kept[0]["workspace_id"] == WS

    _viewing(tmp_path)(scenario)


@requires_postgres
@pytest.mark.parametrize("how", ["deadline", "unscheduled", "exit", "late"])
def test_view_agent_case_3_a_failed_job_fails_the_request_and_is_removed(
    tmp_path: pathlib.Path, how: str
) -> None:
    """A Job that fails, passes its deadline (started or never scheduled), or answers after
    the deadline its brief gave, leaves the request failed with that reason; its log (or that
    it never started) is kept, and the Job is removed."""
    env = {**VIEW_ENV, "SORTYARD_VIEW_AGENT_DEADLINE_SECONDS": "1"} if how == "late" else VIEW_ENV
    want = {
        "deadline": "the view agent's Job passed its deadline (DeadlineExceeded)",
        "unscheduled": "the view agent's Job never started (DeadlineExceeded)",
        "exit": "the view agent's Job failed (BackoffLimitExceeded)",
        "late": "the view agent's Job passed its deadline (",
    }[how]

    async def scenario(world: Any, service: ViewService) -> None:
        api, cluster = world.api, world.cluster
        request_id = _ask(api, "Runs by day")
        await service.view_pass()
        name = view_agent.job_name(request_id)
        if how == "deadline":
            _killed(cluster, name, "working\n")
        elif how == "unscheduled":
            cluster.fail(name, "DeadlineExceeded")  # its pod never bound to a node
        elif how == "exit":
            _ran(cluster, name, "echo working; exit 3", message="it broke")
        else:
            _ran(
                cluster,
                name,
                "echo working; " + WRITE_ANSWER,
                finish=False,
                ANSWER=json.dumps(view_spec()),
            )
            await asyncio.sleep(1.5)
            cluster.finish(name, "", container=view_agent.CONTAINER)
        await service.view_pass()
        got = _read(api, request_id)
        assert got["state"] == "failed" and got["answer_spec"] is None, got
        assert any(reason.startswith(want) for reason in got["reasons"]), got["reasons"]
        assert name not in cluster.names("job") and name not in cluster.names("configmap")
        kept = _kept(api, request_id)
        assert len(kept) == 1, kept
        if how == "unscheduled":
            assert kept[0]["unstarted"] is True and kept[0]["log"] == {}
        else:
            assert kept[0]["unstarted"] is False
            assert "working" in kept[0]["log"][view_agent.CONTAINER]
        if how == "deadline":  # killed before its end line: kept so, marked, and released
            assert kept[0]["truncated"] is True
            text = kept[0]["log"][view_agent.CONTAINER]
            assert text.endswith("working\n" + view_agent.KILLED_MARK + "\n"), text

    _viewing(tmp_path, env)(scenario)


@requires_postgres
def test_view_agent_case_l_the_answer_is_the_wrappers_final_line_past_the_log_cap(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The answer is the wrapper's final line, printed after the capped log, so an answer
    larger than LOG_CAP arrives whole, and its line is ended by the protocol's newline alone (a
    U+2028 or U+0085 inside the JSON is part of it)."""
    monkeypatch.setattr(view_agent, "LOG_CAP", 1024)
    overview = views.builtin_views()["overview"]["spec"]
    broken = view_spec()
    broken["a2ui"][1]["updateComponents"]["components"][1]["columns"][0]["header"] = (
        "Title\u2028by\x85state"
    )
    answers = [
        json.dumps(overview, separators=(",", ":")),
        json.dumps(broken, ensure_ascii=False),
    ]
    assert len(answers[0]) > 4 * view_agent.LOG_CAP

    async def scenario(world: Any, service: ViewService) -> None:
        api, cluster = world.api, world.cluster
        asked = [_ask(api, f"View {n}") for n in range(len(answers))]
        await service.view_pass()
        for request_id, answer in zip(asked, answers, strict=True):
            name = view_agent.job_name(request_id)
            agent = "echo thinking about it; head -c 5000 /dev/zero | tr '\\0' x; "
            _ran(cluster, name, agent + WRITE_ANSWER, ANSWER=answer)
            cluster.printed = {  # as the kubelet keeps it: bytes, read back as UTF-8
                key: [(at, line.encode("latin-1").decode()) for at, line in lines]
                for key, lines in cluster.printed.items()
            }
        await service.view_pass()
        for request_id, answer in zip(asked, answers, strict=True):
            got = _read(api, request_id)
            assert got["state"] == "answered", got
            assert got["answer_spec"] == json.loads(answer)
            kept = _kept(api, request_id)
            assert len(kept) == 1 and kept[0]["truncated"] is True, kept
            text = kept[0]["log"][view_agent.CONTAINER]
            assert "thinking about it" in text and store.LOG_TRUNCATED in text
            assert view_agent.job_name(request_id) not in cluster.names("job")

    _viewing(tmp_path)(scenario)


@requires_postgres
@pytest.mark.parametrize("broke", ["unreadable", "broken", "no-start", "no-end", "cut-end"])
@pytest.mark.parametrize("how", ["answered", "exit"])
def test_view_agent_a_job_whose_log_cannot_be_read_whole_is_kept_until_it_is(
    tmp_path: pathlib.Path, how: str, broke: str
) -> None:
    """CASE L, R4: a Job is released only once the log of every container of it that started
    was read whole, in one read: one the cluster cannot give now (a 400), whose read breaks
    off before its end, or a log missing the wrapper's start line or (from a wrapper that was
    not killed) its whole end line (one cut by the end of the read is not), is never kept, and
    the Job stays for a later pass."""

    async def scenario(world: Any, service: ViewService) -> None:
        api, cluster = world.api, world.cluster
        request_id = _ask(api, "Runs by day")
        await service.view_pass()
        name = view_agent.job_name(request_id)
        pod = cluster._pod_of(name)["metadata"]["name"]
        agent = "echo working; " + (WRITE_ANSWER if how == "answered" else "exit 3")
        _ran(cluster, name, agent, ANSWER=json.dumps(view_spec()))
        key = (pod, view_agent.CONTAINER)
        whole = list(cluster.printed[key])
        if broke == "no-start":
            cluster.printed[key] = whole[1:]
        elif broke == "no-end":
            cluster.printed[key] = whole[:-1]
        elif broke == "cut-end":  # the end line cut by the end of the read: not its end
            at, last = whole[-1]
            assert last.startswith(view_agent.ANSWER_MARK) and last.endswith("\n")
            cluster.printed[key] = [*whole[:-1], (at, last[:-1])]
        else:
            (cluster.unreadable if broke == "unreadable" else cluster.broken).add(key)
        await service.view_pass()
        await service.view_pass()
        assert name in cluster.names("job") and _kept(api, request_id) == []
        assert _read(api, request_id)["state"] == ("pending" if how == "answered" else "failed")
        cluster.unreadable.discard(key)
        cluster.broken.discard(key)
        cluster.printed[key] = whole
        await service.view_pass()
        got = _read(api, request_id)
        assert got["state"] == ("answered" if how == "answered" else "failed"), got
        assert name not in cluster.names("job")
        kept = _kept(api, request_id)
        assert len(kept) == 1 and "working" in kept[0]["log"][view_agent.CONTAINER], kept

    _viewing(tmp_path)(scenario)


@requires_postgres
def test_view_agent_evidence_already_kept_is_never_overwritten(tmp_path: pathlib.Path) -> None:
    """R4: what a pass kept of a Job stands: a later pass (its delete refused the first time)
    whose read of the log fails does not replace it with an empty record."""

    async def scenario(world: Any, service: ViewService) -> None:
        api, cluster = world.api, world.cluster
        request_id = _ask(api, "Runs by day")
        await service.view_pass()
        name = view_agent.job_name(request_id)
        pod = cluster._pod_of(name)["metadata"]["name"]
        _ran(cluster, name, "echo working; " + WRITE_ANSWER, ANSWER=json.dumps(view_spec()))
        cluster.refuse_once[("PATCH", "pod", pod)] = 503
        await service.view_pass()
        assert _read(api, request_id)["state"] == "answered"
        assert name in cluster.names("job")
        first = _kept(api, request_id)
        assert len(first) == 1 and "working" in first[0]["log"][view_agent.CONTAINER]
        cluster.unreadable.add((pod, view_agent.CONTAINER))  # gone since
        await service.view_pass()
        assert name not in cluster.names("job")
        assert _kept(api, request_id) == first

    _viewing(tmp_path)(scenario)


@requires_postgres
@pytest.mark.parametrize("how", ["answered", "exit", "deadline"])
def test_view_agent_a_log_past_the_cap_is_kept_to_it_with_the_marker_before_delete(
    tmp_path: pathlib.Path, how: str
) -> None:
    """CASE L under the cap a dispatch's log has (`LOG_CAP`, with its `LOG_TRUNCATED` marker):
    an agent that printed more than LOG_CAP has its log cut at its source by the wrapper; one
    read after the Job ends (never asked for a prefix, `limitBytes`) keeps it, ending in the
    marker line (then the answer line) and marked truncated, before its Job is deleted, whether
    it answered, failed or passed its deadline; what came after is not kept by design."""
    agent = "echo first line; head -c 3000000 /dev/zero | tr '\\0' x; echo; echo the last line; "

    async def scenario(world: Any, service: ViewService) -> None:
        api, cluster = world.api, world.cluster
        request_id = _ask(api, "Runs by day")
        await service.view_pass()
        name = view_agent.job_name(request_id)
        pod = cluster._pod_of(name)["metadata"]["name"]
        if how == "answered":
            _ran(cluster, name, agent + WRITE_ANSWER, ANSWER=json.dumps(view_spec()))
        elif how == "exit":
            _ran(cluster, name, agent + "exit 3", message="it broke")
        else:  # killed at its deadline once the cap was passed: no end line
            printed = _ran(cluster, name, agent + "true", finish=False)
            cut = printed.index(store.LOG_TRUNCATED.encode()) + len(store.LOG_TRUNCATED) + 1
            cluster.printed[(pod, view_agent.CONTAINER)] = []
            cluster.write(name, view_agent.CONTAINER, printed[:cut].decode("latin-1"))
            cluster.finish(name, "", container=view_agent.CONTAINER, running=["view"])
            cluster.fail(name, "DeadlineExceeded")
        cluster.refuse_once[("PATCH", "pod", pod)] = 503  # the delete waits a pass
        await service.view_pass()
        assert name in cluster.names("job")  # not yet deleted, and already kept
        reads = [e for e in cluster.exchanges if e.path.endswith(f"/pods/{pod}/log")]
        assert len(reads) == 1 and reads[0].status == 200, reads  # one read, after it ended
        assert "limitBytes" not in reads[0].query and "sinceSeconds" not in reads[0].query
        kept = _kept(api, request_id)
        assert len(kept) == 1 and kept[0]["truncated"] is True, kept
        text = kept[0]["log"][view_agent.CONTAINER]
        assert (store.LOG_TRUNCATED + "\n") in text
        assert "first line" in text and "the last line" not in text
        assert len(text.encode()) <= store.LOG_CAP + view_agent.ANSWER_CAP + 200
        got = _read(api, request_id)
        assert got["state"] == ("answered" if how == "answered" else "failed"), got
        if how == "answered":
            assert got["answer_spec"] == view_spec()
        await service.view_pass()
        assert name not in cluster.names("job")
        assert _kept(api, request_id) == kept

    _viewing(tmp_path)(scenario)


@requires_postgres
def test_view_agent_a_log_of_nul_bytes_is_kept_within_the_cap(
    tmp_path: pathlib.Path,
) -> None:
    """The cap holds for the log as kept: a NUL (which Postgres cannot hold) is kept as one
    byte, so an agent printing more than LOG_CAP NUL bytes leaves a log no larger than the
    wrapper's, marked truncated, before its Job is released."""

    async def scenario(world: Any, service: ViewService) -> None:
        api, cluster = world.api, world.cluster
        request_id = _ask(api, "Runs by day")
        await service.view_pass()
        name = view_agent.job_name(request_id)
        printed = _ran(cluster, name, "head -c 3000000 /dev/zero; exit 3")
        await service.view_pass()
        assert name not in cluster.names("job")
        kept = _kept(api, request_id)
        assert len(kept) == 1 and kept[0]["truncated"] is True, [k["truncated"] for k in kept]
        text = kept[0]["log"][view_agent.CONTAINER]
        assert "\x00" not in text and text.endswith(view_agent.ANSWER_MARK + "\n")
        assert len(text.encode()) == len(printed) <= store.LOG_CAP + 200

    _viewing(tmp_path)(scenario)


@requires_postgres
def test_view_agent_a_log_within_the_cap_is_kept_whole_and_not_marked(
    tmp_path: pathlib.Path,
) -> None:
    """A log of exactly LOG_CAP bytes from the agent is kept whole, as printed: it is not cut,
    and carries no marker."""

    async def scenario(world: Any, service: ViewService) -> None:
        api, cluster = world.api, world.cluster
        request_id = _ask(api, "Runs by day")
        await service.view_pass()
        name = view_agent.job_name(request_id)
        body = f"head -c {store.LOG_CAP} /dev/zero | tr '\\0' b; exit 3"
        printed = _ran(cluster, name, body)
        await service.view_pass()
        assert name not in cluster.names("job")
        kept = _kept(api, request_id)
        assert len(kept) == 1 and kept[0]["truncated"] is False
        text = kept[0]["log"][view_agent.CONTAINER]
        assert text == printed.decode() and store.LOG_TRUNCATED not in text
        assert ("b" * store.LOG_CAP + "\n") in text

    _viewing(tmp_path)(scenario)


SECRET_BEARER = "abcdefghijklmnop1234567890"
SECRET_KEY_BODY = "MIIEowIBAAKCAQEAq1secretkeymaterial"


@requires_postgres
@pytest.mark.parametrize("how", ["answered", "exit", "deadline"])
def test_view_agent_credentials_the_agent_prints_are_stored_masked(
    tmp_path: pathlib.Path, how: str
) -> None:
    """CASE L: the kept evidence of a view Job is masked with the redaction dispatch logs use,
    the log as one block: an Authorization header, one whose value is on the next line, and a
    multiline private key the agent printed, and a credential in a termination message, are
    stored masked, whether the Job answered, failed or passed its deadline."""
    key = (
        "-----BEGIN RSA PRIVATE KEY-----\n"
        + SECRET_KEY_BODY
        + "\nmorekeymaterial\n-----END RSA PRIVATE KEY-----\n"
    )
    printed = (
        f"Authorization: Bearer {SECRET_BEARER}\n"
        + key
        + f"Authorization:\nBearer {SECRET_BEARER}x\n"
    )
    message = f"token=ghp_{SECRET_BEARER}"

    async def scenario(world: Any, service: ViewService) -> None:
        api, cluster = world.api, world.cluster
        request_id = _ask(api, "Runs by day")
        await service.view_pass()
        name = view_agent.job_name(request_id)
        say = 'printf "%s" "$PRINTED"; '
        if how == "answered":
            _ran(
                cluster,
                name,
                say + WRITE_ANSWER,
                message=message,
                PRINTED=printed,
                ANSWER=json.dumps(view_spec()),
            )
        elif how == "exit":
            _ran(cluster, name, say + "exit 3", message=message, PRINTED=printed)
        else:
            _killed(cluster, name, printed, message)
        await service.view_pass()
        assert name not in cluster.names("job")
        if how == "answered":
            assert _read(api, request_id)["state"] == "answered"
        kept = _kept(api, request_id)
        assert len(kept) == 1, kept
        stored = json.dumps(kept[0]["log"]) + json.dumps(kept[0]["messages"])
        assert SECRET_BEARER not in stored and SECRET_KEY_BODY not in stored, stored
        assert "morekeymaterial" not in stored, stored
        assert "Authorization: Bearer ***" in kept[0]["log"][view_agent.CONTAINER]
        assert view_agent.START_MARK in kept[0]["log"][view_agent.CONTAINER]

    _viewing(tmp_path)(scenario)


def _cri_size(log: bytes) -> int:
    """The bytes the kubelet's runtime writes of a container's output: each line (a longer one
    split every CRI_LINE_MAX bytes) with its header (CRI_LINE_HEADER bytes allowed)."""
    total = 0
    for line in log.split(b"\n"):
        parts = max(1, -(-len(line) // view_agent.CRI_LINE_MAX))
        total += len(line) + 1 + parts * view_agent.CRI_LINE_HEADER
    return total


def test_view_agent_case_l_the_serialized_log_stays_below_the_rotation_size() -> None:
    """CASE L bounds the log as the kubelet writes it, not only its payload: the wrapper caps
    lines (MAX_LINES) as well as bytes, so LOG_CAP + ANSWER_CAP + MAX_LINES CRI line headers
    (64 bytes allowed each) stays under 8 MiB, below the kubelet's 10 MiB rotation default, and
    an agent printing millions of short lines and a long answer leaves a log within it."""
    mib = 1 << 20
    assert view_agent.CRI_LINE_HEADER >= 64 and view_agent.MAX_LINES >= 20_000
    assert mib == view_agent.ANSWER_CAP and store.LOG_CAP == view_agent.LOG_CAP
    assert (
        view_agent.LOG_CAP + view_agent.ANSWER_CAP + view_agent.MAX_LINES * 64
        < view_agent.serialized_bound()
        <= view_agent.ROTATE_SAFE
        <= 8 * mib
        < 10 * mib
    )
    script = view_agent.wrapper()
    with tempfile.TemporaryDirectory() as scratch:
        agent = "seq 1 3000000; head -c 3000000 /dev/zero | tr '\\0' a > \"$SORTYARD_ANSWER\""
        ran = subprocess.run(
            ["/bin/sh", "-c", script, "sortyard-view", "/bin/sh", "-c", agent],
            env={"PATH": os.environ["PATH"], "SORTYARD_ANSWER": f"{scratch}/answer.json"},
            capture_output=True,
            timeout=300,
            check=False,
        )
    assert ran.returncode == 0 and ran.stderr == b""
    lines = ran.stdout.split(b"\n")
    assert lines[0] == view_agent.START_MARK.encode() and lines[1] == b"1"
    assert len(lines) <= view_agent.MAX_LINES + 6
    assert lines[view_agent.MAX_LINES] == str(view_agent.MAX_LINES).encode()
    assert store.LOG_TRUNCATED.encode() in lines
    assert lines[-2] == view_agent.ANSWER_MARK.encode() + b"a" * view_agent.ANSWER_CAP
    assert _cri_size(ran.stdout) <= view_agent.serialized_bound() <= view_agent.ROTATE_SAFE


def test_view_agent_case_l_the_wrapper_caps_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    """The wrapper passes at most MAX_LINES lines of the agent's output on, then the marker
    line, and the agent runs to its end."""
    monkeypatch.setattr(view_agent, "MAX_LINES", 50)
    with tempfile.TemporaryDirectory() as scratch:
        agent = 'seq 1 100000; touch "$SORTYARD_ANSWER.done"; exit 4'
        ran = subprocess.run(
            ["/bin/sh", "-c", view_agent.wrapper(), "sortyard-view", "/bin/sh", "-c", agent],
            env={"PATH": os.environ["PATH"], "SORTYARD_ANSWER": f"{scratch}/a"},
            capture_output=True,
            timeout=60,
            check=False,
        )
        assert pathlib.Path(f"{scratch}/a.done").exists()
    assert ran.returncode == 4
    lines = ran.stdout.split(b"\n")
    assert lines[1:51] == [str(n).encode() for n in range(1, 51)]
    assert lines[51] == store.LOG_TRUNCATED.encode() and b"51" not in lines
    assert lines[-2] == view_agent.ANSWER_MARK.encode() and len(lines) == 55


def _failing(directory: pathlib.Path, tool: str) -> str:
    """A PATH whose `tool` reads its input and fails, ahead of the real ones."""
    directory.mkdir(exist_ok=True)
    fake = directory / tool
    fake.write_text("#!/bin/sh\ncat >/dev/null\nexit 1\n")
    fake.chmod(0o755)
    return f"{directory}:{os.environ['PATH']}"


@pytest.mark.parametrize("tool", ["dd", "awk"])
def test_view_agent_case_l_the_wrapper_prints_no_answer_when_its_capture_failed(
    tmp_path: pathlib.Path, tool: str
) -> None:
    """CASE L: the wrapper prints its ANSWER line only when its capture of the agent's output
    succeeded; when the byte cap or the line cap fails, its end line is CAPTURE-FAILED and no
    answer is printed, and it still exits with the agent's status."""
    answer = tmp_path / "answer.json"
    agent = 'echo working; printf "%s" "$ANSWER" > "$SORTYARD_ANSWER"; exit 5'
    ran = subprocess.run(
        ["/bin/sh", "-c", view_agent.wrapper(), "sortyard-view", "/bin/sh", "-c", agent],
        env={
            "PATH": _failing(tmp_path / "bin", tool),
            "SORTYARD_ANSWER": str(answer),
            "ANSWER": json.dumps(view_spec()),
        },
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert ran.returncode == 5
    lines = ran.stdout.split(b"\n")
    assert lines[0] == view_agent.START_MARK.encode()
    assert lines[-1] == b"" and lines[-2] == view_agent.CAPTURE_FAILED.encode()
    assert view_agent.ANSWER_MARK.encode() not in ran.stdout


@requires_postgres
def test_view_agent_a_job_whose_capture_failed_is_kept_truncated_and_fails_the_request(
    tmp_path: pathlib.Path,
) -> None:
    """CASE L: a Job whose wrapper's capture failed ends with the CAPTURE-FAILED line and no
    answer, even when the agent wrote a valid one: its log is kept truncated, the request is
    failed with that reason, and the Job is released."""

    async def scenario(world: Any, service: ViewService) -> None:
        api, cluster = world.api, world.cluster
        request_id = _ask(api, "Runs by day")
        await service.view_pass()
        name = view_agent.job_name(request_id)
        _ran(
            cluster,
            name,
            "echo working; " + WRITE_ANSWER,
            ANSWER=json.dumps(view_spec()),
            PATH=_failing(tmp_path / "bin", "awk"),
        )
        await service.view_pass()
        got = _read(api, request_id)
        assert got["state"] == "failed" and got["answer_spec"] is None, got
        assert any("capture of its output failed" in r for r in got["reasons"]), got
        assert name not in cluster.names("job")
        kept = _kept(api, request_id)
        assert len(kept) == 1 and kept[0]["truncated"] is True, kept
        text = kept[0]["log"][view_agent.CONTAINER]
        assert text.endswith("\n" + view_agent.CAPTURE_FAILED + "\n"), text

    _viewing(tmp_path)(scenario)


@requires_postgres
@pytest.mark.parametrize("how", ["deadline", "signal"])
def test_view_agent_a_container_killed_before_its_end_line_is_kept_marked_and_released(
    tmp_path: pathlib.Path, how: str
) -> None:
    """R4, CASE L: a container killed at its deadline or by a signal (exit 128 or above) can
    never print the wrapper's end line, even part of an answer line printed when it was killed:
    what was read to its end is kept with the 'killed before its end line' marker, marked
    truncated, and the Job is released (never kept for ever); the request is failed."""

    async def scenario(world: Any, service: ViewService) -> None:
        api, cluster = world.api, world.cluster
        request_id = _ask(api, "Runs by day")
        await service.view_pass()
        name = view_agent.job_name(request_id)
        printed = "working\n" + view_agent.ANSWER_MARK + '{"rou'
        if how == "deadline":
            _killed(cluster, name, printed)
        else:
            cluster.write(name, view_agent.CONTAINER, view_agent.START_MARK + "\n" + printed)
            cluster.finish(name, "", exit_code=137, container=view_agent.CONTAINER)
        await service.view_pass()
        got = _read(api, request_id)
        assert got["state"] == "failed" and got["answer_spec"] is None, got
        assert name not in cluster.names("job")
        kept = _kept(api, request_id)
        assert len(kept) == 1 and kept[0]["truncated"] is True, kept
        text = kept[0]["log"][view_agent.CONTAINER]
        assert text.endswith(printed + "\n" + view_agent.KILLED_MARK + "\n"), text

    _viewing(tmp_path)(scenario)


@requires_postgres
@pytest.mark.parametrize("how", ["signal", "deadline"])
def test_view_agent_a_killed_container_with_its_end_line_but_no_start_line_is_kept(
    tmp_path: pathlib.Path, how: str
) -> None:
    """R4, CASE L: the killed-container exception is for a missing end line only. A container
    killed (exit 137, or at its deadline) whose log read has the wrapper's whole end line but
    not its start line lost its head: the read is incomplete, so the Job is kept for the next
    sweep and no evidence is committed (the request is failed with the Job's own reason, CASE 3,
    as for any Job that failed)."""

    async def scenario(world: Any, service: ViewService) -> None:
        api, cluster = world.api, world.cluster
        request_id = _ask(api, "Runs by day")
        await service.view_pass()
        name = view_agent.job_name(request_id)
        printed = "working\n" + view_agent.ANSWER_MARK + json.dumps(view_spec()) + "\n"
        cluster.write(name, view_agent.CONTAINER, printed)  # no start line
        if how == "signal":
            cluster.finish(name, "", exit_code=137, container=view_agent.CONTAINER)
        else:
            cluster.finish(name, "", container=view_agent.CONTAINER, running=["view"])
            cluster.fail(name, "DeadlineExceeded")
        await service.view_pass()
        assert _kept(api, request_id) == []  # no evidence committed from the headless read
        assert name in cluster.names("job")  # kept for the next sweep
        await service.view_pass()
        assert _kept(api, request_id) == [] and name in cluster.names("job")

    _viewing(tmp_path)(scenario)


@requires_postgres
def test_view_agent_an_interrupted_settlement_settles_later_from_the_answer_as_read(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The request is settled from the answer as the wrapper printed it, in the transaction
    that keeps the masked evidence: a pass interrupted after the evidence is written keeps
    neither (the Job stays), and the next pass settles it with the answer, even when an
    unfinished private key the agent printed makes the masked log lose the answer line."""
    real = view_requests.record_answer
    calls: list[Any] = []

    def interrupted(*args: Any, **kwargs: Any) -> Any:
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("interrupted after the evidence write")
        return real(*args, **kwargs)

    monkeypatch.setattr(view_requests, "record_answer", interrupted)

    async def scenario(world: Any, service: ViewService) -> None:
        api, cluster = world.api, world.cluster
        request_id = _ask(api, "Runs by day")
        await service.view_pass()
        name = view_agent.job_name(request_id)
        agent = 'printf "working\\n-----BEGIN RSA PRIVATE KEY-----\\nMIIEsecret\\n"; '
        _ran(cluster, name, agent + WRITE_ANSWER, ANSWER=json.dumps(view_spec()))
        await service.view_pass()
        assert len(calls) == 1
        assert _read(api, request_id)["state"] == "pending"
        assert _kept(api, request_id) == [] and name in cluster.names("job")
        await service.view_pass()
        got = _read(api, request_id)
        assert got["state"] == "answered" and got["answer_spec"] == view_spec(), got
        assert name not in cluster.names("job")
        kept = _kept(api, request_id)
        assert len(kept) == 1, kept
        text = kept[0]["log"][view_agent.CONTAINER]
        assert "working" in text and "MIIEsecret" not in text

    _viewing(tmp_path)(scenario)


@requires_postgres
def test_view_agent_case_3_a_job_still_running_past_its_cutoff_fails_and_is_stopped(
    tmp_path: pathlib.Path,
) -> None:
    """The cutoff the brief's last line gives decides for a Job still running too: past it,
    the request is failed as timed out and the Job is stopped then (not on Kubernetes' timer
    from its start), its log read once it ended, kept, and the Job removed."""
    env = {**VIEW_ENV, "SORTYARD_VIEW_AGENT_DEADLINE_SECONDS": "1"}

    async def scenario(world: Any, service: ViewService) -> None:
        api, cluster = world.api, world.cluster
        request_id = _ask(api, "Runs by day")
        await service.view_pass()
        name = view_agent.job_name(request_id)
        pod = cluster._pod_of(name)["metadata"]["name"]
        deadline = cluster.get("job", name)["metadata"]["annotations"][
            view_agent.DEADLINE_ANNOTATION
        ]
        last = cluster.get("configmap", name)["data"]["brief.json"].splitlines()[-1]
        assert deadline in last
        cluster.finish(name, "", container=view_agent.CONTAINER, running=["view"])
        cluster.write(name, view_agent.CONTAINER, view_agent.START_MARK + "\nworking\n")
        await asyncio.sleep(1.5)
        await service.view_pass()
        got = _read(api, request_id)
        assert got["state"] == "failed", got
        assert any(f"passed its deadline ({deadline})" in r for r in got["reasons"]), got
        # No read while it runs (CASE L): its log is read once, after it ended.
        assert not [e for e in cluster.exchanges if e.path.endswith(f"/pods/{pod}/log")]
        await service.view_pass()
        assert name not in cluster.names("job") and name not in cluster.names("configmap")
        kept = _kept(api, request_id)
        assert len(kept) == 1 and "working" in kept[0]["log"][view_agent.CONTAINER], kept

    _viewing(tmp_path, env)(scenario)


@requires_postgres
def test_view_agent_case_3_a_brief_that_cannot_be_published_fails_the_request_and_no_job_runs(
    tmp_path: pathlib.Path,
) -> None:
    """The brief is published before its Job is made: a launch the cluster refuses, or a brief
    larger than a ConfigMap holds, fails the request saying so, and no Job runs without one."""

    async def scenario(world: Any, service: ViewService) -> None:
        api, cluster = world.api, world.cluster
        cluster.refuse[("POST", "configmap")] = 403
        refused = _ask(api, "Refused")
        await service.view_pass()
        del cluster.refuse[("POST", "configmap")]
        got = _read(api, refused)
        assert got["state"] == "failed", got
        assert any("could not be launched" in r for r in got["reasons"]), got["reasons"]
        assert _view_jobs(cluster) == []
        # A base view too large for a brief (saved under its own id).
        big = view_spec()
        big["a2ui"][1]["updateComponents"]["components"][1]["columns"] = [
            {"key": "title", "header": "T" * 2000 + str(n), "kind": "text"} for n in range(500)
        ]
        saved = api.ws("PUT", "/views/big", "operator", {"title": "Big", "spec": big})
        assert saved.status in (200, 201), saved.body
        too_big = _ask(api, "Change it", base="big")
        await service.view_pass()
        got = _read(api, too_big)
        assert got["state"] == "failed", got
        assert any("brief is" in r for r in got["reasons"]), got["reasons"]
        assert _view_jobs(cluster) == []
        # A launch that goes through: its brief is there before its Job.
        fine = _ask(api, "Fine")
        await service.view_pass()
        name = view_agent.job_name(fine)
        order = [
            x.path.rsplit("/", 1)[-1]
            for x in cluster.exchanges
            if x.method == "POST" and x.request and x.request["metadata"]["name"] == name
        ]
        assert order == ["configmaps", "jobs"], order
        assert cluster.unstartable(name) == []

    _viewing(tmp_path)(scenario)


@requires_postgres
@pytest.mark.parametrize("lost", [0, 504], ids=["timeout", "5xx"])
def test_view_agent_a_job_made_by_a_create_whose_answer_was_lost_answers_its_request(
    tmp_path: pathlib.Path, lost: int
) -> None:
    """R4: a Job-create whose answer is lost (a timeout, a 5xx) may have made the Job. The
    kernel looks it up by its name before failing the request: the Job that was made is
    adopted, no second one is launched, and its valid answer leaves the request answered
    with the evidence kept, before the Job is deleted (the sweep never drops it unsettled).
    A create refused with the Job confirmed absent fails the request."""

    async def scenario(world: Any, service: ViewService) -> None:
        api, cluster = world.api, world.cluster
        request_id = _ask(api, "Runs by day")
        name = view_agent.job_name(request_id)
        cluster.lost[("POST", "job", name)] = lost
        await service.view_pass()
        assert ("POST", "job", name) not in cluster.lost  # the create was made, unanswered
        assert _read(api, request_id)["state"] == "pending"
        assert _view_jobs(cluster) == [name]
        # The multiline redaction would eat the answer line from the masked log: the
        # request is still answered from the answer as read.
        printed = "-----BEGIN RSA PRIVATE KEY-----\n" + SECRET_KEY_BODY + "\n"
        _ran(
            cluster,
            name,
            'printf "%s" "$PRINTED"; ' + WRITE_ANSWER,
            PRINTED=printed,
            ANSWER=json.dumps(view_spec()),
        )
        await service.view_pass()
        got = _read(api, request_id)
        assert got["state"] == "answered", got
        assert got["answer_spec"] == view_spec() and got["reasons"] is None
        posts = [
            x
            for x in cluster.exchanges
            if x.method == "POST" and x.path.endswith("/jobs") and x.request
        ]
        assert [x.request["metadata"]["name"] for x in posts] == [name]  # no second Job
        kept = _kept(api, request_id)
        assert len(kept) == 1 and kept[0]["unstarted"] is False, kept
        assert view_agent.START_MARK in kept[0]["log"][view_agent.CONTAINER]
        assert SECRET_KEY_BODY not in json.dumps(kept[0]["log"])
        assert name not in cluster.names("job") and name not in cluster.names("configmap")
        # Refused (a 4xx: the cluster answered that it made nothing): the request fails, no
        # Job runs, its brief is removed.
        refused = _ask(api, "Refused")
        other = view_agent.job_name(refused)
        cluster.refuse_once[("POST", "job", other)] = 403
        await service.view_pass()
        got = _read(api, refused)
        assert got["state"] == "failed", got
        assert any("could not be launched" in r for r in got["reasons"]), got["reasons"]
        assert other not in cluster.names("job") and other not in cluster.names("configmap")

    _viewing(tmp_path)(scenario)


@requires_postgres
@pytest.mark.parametrize("unanswered", ["timeout", "5xx"])
def test_view_agent_a_job_whose_create_lands_after_a_lookup_saw_nothing_answers_its_request(
    tmp_path: pathlib.Path, unanswered: str
) -> None:
    """R4: a Job-create whose outcome is not known (a timeout, a 5xx) leaves the request
    pending (launch-unconfirmed) with its brief kept, even when a lookup then finds no Job:
    the write may land later. When the Job of the request's name appears it is adopted, no
    second one is launched, and its valid answer leaves the request answered with the
    evidence kept."""

    async def scenario(world: Any, service: ViewService) -> None:
        api, cluster = world.api, world.cluster
        request_id = _ask(api, "Runs by day")
        name = view_agent.job_name(request_id)
        # Nothing made yet; the held create lands later all the same.
        cluster.late[("POST", "job", name)] = 0 if unanswered == "timeout" else 504
        await service.view_pass()
        assert ("job", name) in cluster.held_creates  # sent, not landed
        assert _read(api, request_id)["state"] == "pending"
        assert name in cluster.names("configmap") and _view_jobs(cluster) == []
        # Lookups find no Job: still pending, its brief kept, nothing launched again.
        await service.view_pass()
        await service.view_pass()
        assert _read(api, request_id)["state"] == "pending"
        assert name in cluster.names("configmap") and _view_jobs(cluster) == []
        # The create lands now; the Job is adopted and answers.
        cluster.commit("job", name)
        _ran(cluster, name, WRITE_ANSWER, ANSWER=json.dumps(view_spec()))
        await service.view_pass()
        got = _read(api, request_id)
        assert got["state"] == "answered", got
        assert got["answer_spec"] == view_spec() and got["reasons"] is None
        posts = [
            x
            for x in cluster.exchanges
            if x.method == "POST" and x.path.endswith("/jobs") and x.request
        ]
        assert [x.request["metadata"]["name"] for x in posts] == [name]  # no second Job
        kept = _kept(api, request_id)
        assert len(kept) == 1 and kept[0]["unstarted"] is False, kept
        assert view_agent.START_MARK in kept[0]["log"][view_agent.CONTAINER]
        assert name not in cluster.names("job") and name not in cluster.names("configmap")

    _viewing(tmp_path)(scenario)


@requires_postgres
def test_view_agent_a_launch_never_confirmed_fails_only_past_the_requests_deadline(
    tmp_path: pathlib.Path,
) -> None:
    """A Job-create answered with a 5xx whose Job never appears keeps the request pending and
    its brief until the request's own deadline; past it, with no Job ever seen, the request
    fails with launch-failed and only then is its brief deleted."""
    env = {**VIEW_ENV, "SORTYARD_VIEW_AGENT_DEADLINE_SECONDS": "2"}

    async def scenario(world: Any, service: ViewService) -> None:
        api, cluster = world.api, world.cluster
        request_id = _ask(api, "Runs by day")
        name = view_agent.job_name(request_id)
        cluster.refuse_once[("POST", "job", name)] = 503
        await service.view_pass()
        brief = cluster.get("configmap", name)
        deadline = brief["metadata"]["annotations"][view_agent.DEADLINE_ANNOTATION]
        assert deadline in brief["data"]["brief.json"].splitlines()[-1]
        await service.view_pass()
        assert _read(api, request_id)["state"] == "pending"
        assert name in cluster.names("configmap") and _view_jobs(cluster) == []
        await asyncio.sleep(3)
        await service.view_pass()
        got = _read(api, request_id)
        assert got["state"] == "failed", got
        assert any(
            r.startswith(view_agent.LAUNCH_FAILED) and deadline in r for r in got["reasons"]
        ), got["reasons"]
        assert name not in cluster.names("configmap") and _view_jobs(cluster) == []

    _viewing(tmp_path, env)(scenario)


@requires_postgres
def test_view_agent_case_3_with_no_view_agent_configured_a_request_fails_saying_so(
    tmp_path: pathlib.Path,
) -> None:
    async def scenario(world: Any, service: ViewService) -> None:
        request_id = _ask(world.api, "Anything")
        await service.view_pass()
        await service.view_pass()
        got = _read(world.api, request_id)
        assert got["state"] == "failed"
        assert got["reasons"] == [view_agent.NOT_CONFIGURED]
        assert _view_jobs(world.cluster) == []

    _viewing(tmp_path, {})(scenario)


def test_the_view_agent_is_configured_from_the_environment() -> None:
    assert view_agent.agent_from_env({}) is None
    found = view_agent.agent_from_env(
        {"SORTYARD_VIEW_AGENT_IMAGE": "img", "SORTYARD_VIEW_AGENT_COMMAND": '["a", "b"]'}
    )
    assert found == view_agent.Agent("img", ("a", "b"))
    with pytest.raises(ValueError):
        view_agent.agent_from_env(
            {"SORTYARD_VIEW_AGENT_IMAGE": "img", "SORTYARD_VIEW_AGENT_COMMAND": "a b"}
        )
