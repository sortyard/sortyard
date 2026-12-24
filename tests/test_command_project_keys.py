"""Acceptance (sy-command-project-keys): a project's own model key, for its commands alone.

A lane's `[[secrets]]` entry marked `commands = true` is the project's own key. Through the API and
the kernel service, on the runtime harness, as tests/test_command_runs.py:

- CASE 1. A command naming a marked GEMINI_API_KEY gets it; the same key unmarked (the same name,
  Secret and key, and a lane file without the mark alone) is refused before a Job runs.
- CASE 2. A marked entry that reads a Secret and key Sortyard itself runs on, under any name, is
  refused, and the reason names the entry and no value.
- CASE 3. A marked entry is never in the environment of a build, fix or review Job.
- CASE 4. The marked key's value is replaced in the output and kept out of the results.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import pathlib
from typing import Any

import pytest

from tests.pg import requires_postgres
from tests.runtime_harness import LANE, Service, World, drive, world
from tests.test_command_runs import (
    AGENTS,
    admit,
    command,
    ended,
    experiment,
    follow,
    on_branch,
    until,
)

#: The project's own model keys, each read from the Secret and key its name says. Each scenario
#: marks one and leaves the other unmarked, and runs both ways: only the mark tells them apart.
KEYS = {
    "GEMINI_API_KEY": ("gemini-api-key", "GEMINI_API_KEY", "project-gemini-key-7c1e"),
    "OPENROUTER_API_KEY": ("openrouter-api-key", "OPENROUTER_API_KEY", "project-router-key-9d2b"),
}
either_marked = pytest.mark.parametrize(
    ("marked", "unmarked"), [tuple(KEYS), tuple(reversed(KEYS))], ids=lambda name: name
)
#: Marked entries that read what Sortyard or an agent of it runs on: where each is read from.
TAKEN = {
    "OWN_KEY": ("sortyard-app", "private-key"),  # Sortyard's own Secret (own-secrets)
    "AGENTS_KEY": ("model-api-key", "MODEL_API_KEY"),  # the lanes' agents' model credential
    "TEMPLATE_KEY": ("spare", "value"),  # a provider template's, as SPARE
    "IMPORTED_KEY": ("imported", "value"),  # in a Secret a provider template imports whole
    "ELSEWHERE_KEY": ("elsewhere-token", "ELSEWHERE_TOKEN"),  # another lane's agents'
    "STORED_KEY": ("sortyard-credential-byok-openai-default", "OPENAI_API_KEY"),  # a stored one
}
OTHER = (
    LANE.replace('lane = "walwarden"', 'lane = "other"')
    + '\n[[secrets]]\nname = "ELSEWHERE_TOKEN"\n'
)


def lab(marked: str) -> str:
    """The lane, with `marked` and every TAKEN entry marked, and the other of KEYS not."""
    return LANE.replace('lane = "walwarden"', 'lane = "lab"') + "".join(
        f'\n[[secrets]]\nname = "{name}"\n' + "commands = true\n" * (name in {marked, *TAKEN})
        for name in (*KEYS, *TAKEN)
    )


WORKER = """
[providers.spare]
argv = ["spare"]
secrets = ["SPARE"]
env-from = ["imported"]
[secrets]
SPARE = { secret = "spare", key = "value" }
""" + "".join(
    f'{name} = {{ secret = "{secret}", key = "{key}" }}\n' for name, (secret, key) in TAKEN.items()
)
#: Uses its key as an experiment does, and is careless with it: prints it and writes it down.
PROGRAM = """
import hashlib, os, pathlib, sys
key = os.environ[sys.argv[1]]
print("calling the model with " + key, flush=True)
out = pathlib.Path("out")
out.mkdir()
(out / "digest.txt").write_text(hashlib.sha256(key.encode()).hexdigest())
(out / "debug.txt").write_text("key=" + key)
"""


def asks(secret: str) -> dict[str, Any]:
    return command("0", argv=["python3", "-c", PROGRAM, secret], secrets=[secret])


def configured(w: World) -> None:
    """The deployment's worker configuration and the Secrets its entries read."""
    config = w.root / "worker.toml"
    config.write_text(config.read_text() + WORKER)
    held = {secret: {key: value} for secret, key, value in KEYS.values()}
    for secret, key in TAKEN.values():
        if secret != "model-api-key":  # the harness's own
            held[secret] = {key: f"value-of-{secret}"}
    for name, data in held.items():
        w.cluster.add_secret(name, data)


@requires_postgres
@either_marked
def test_a_command_gets_the_projects_own_key_and_none_of_sortyards(
    tmp_path: pathlib.Path, marked: str, unmarked: str
) -> None:
    """CASES 1, 2 and 4."""

    async def scenario() -> None:
        lanes = {"lab": lab(marked), "other": OTHER}
        async with world(tmp_path, adopted=None, more_lanes=lanes) as w:
            follow(w)
            experiment(w)
            configured(w)
            service = Service(w)
            value = KEYS[marked][2]
            refused = [unmarked, *TAKEN]
            try:
                assert (await admit(w, "MARKED-1", asks(marked))).status == 201
                await until(w, service, "MARKED-1", "delivered")
                for name in refused:
                    item = f"NO-{name.replace('_', '-')}"
                    assert (await admit(w, item, asks(name))).status == 201
                    await until(w, service, item, "escalated")
                    said = w.api.ws("GET", f"/items/{item}", "viewer").body
                    reason = ended(w, item)["not_run"]
                    assert f"the secret {name} is" in reason, reason
                    assert ("is marked commands = true" in reason) == (name in TAKEN), reason
                    for held in ("value-of-", *(v for _, _, v in KEYS.values())):
                        assert held not in json.dumps(said)
            finally:
                await service.kill()
            assert [b["item"] for b in w.ran] == ["MARKED-1"]  # no refused one had a Job run
            detail = ended(w, "MARKED-1")
            files = on_branch(w, detail["results_branch"])
            digest = hashlib.sha256(value.encode()).hexdigest()
            assert files == {"out/digest.txt": digest}  # it had the key; what held it is left out
            assert detail["left_out"] == ["1 (credential)"]
            log = w.api.ws("GET", "/items/MARKED-1/log", "viewer")
            assert "calling the model with " in json.dumps(log.body), log.body
            assert value not in json.dumps(log.body)

    asyncio.run(scenario())


@requires_postgres
@either_marked
def test_a_marked_key_is_in_no_agents_job(
    tmp_path: pathlib.Path, marked: str, unmarked: str
) -> None:
    """CASE 3: an ordinary item of the same lane is built, fixed and reviewed without it, and with
    the unmarked one, as today."""

    async def scenario() -> None:
        lanes = {"lab": lab(marked), "other": OTHER}
        async with world(tmp_path, more_lanes=lanes) as w:
            configured(w)
            w.red_once.add("PLAIN-1")
            drawn: dict[str, set[str]] = {}

            def merged() -> bool:
                for name in w.cluster.names("job"):
                    job = w.cluster.get("job", name)
                    pod = job["spec"]["template"]["spec"]
                    stage = job["metadata"]["labels"].get("sortyard.dev/stage", "probe")
                    for container in (*pod.get("initContainers", ()), *pod["containers"]):
                        given = drawn.setdefault(stage, set())
                        given |= {e["name"] for e in container["env"] if "valueFrom" in e}
                state = w.states().get("PLAIN-1")
                assert state != "escalated", json.dumps(ended(w, "PLAIN-1"))
                return state == "merged"

            service = Service(w)
            try:
                assert w.admit("PLAIN-1", lane="lab").status == 201
                await drive(w, service, merged, "merged")
            finally:
                await service.kill()
            assert {"build", "fix", "review"} <= set(drawn), drawn
            for stage, names in drawn.items():
                assert not names & {marked, *TAKEN}, (stage, names)
                assert {"MODEL_API_KEY", unmarked} <= names, (stage, names)

    asyncio.run(scenario())


def test_what_a_marked_entry_may_read() -> None:
    """The mark skips the check by name alone; every other refusal stands, and no Job of an
    agent is given a marked name its provider template asks for."""
    from sortyard.kernel.capabilities import load
    from sortyard.lane.worker import Provider, WorkerConfig, command_manifest, manifest

    lane = load(lab("GEMINI_API_KEY"))
    asked = {"argv": ["true"], "limit": 1, "secrets": ["GEMINI_API_KEY"]}

    def given(source: tuple[str, str], clean: bool = True, **more: Any) -> dict[str, Any]:
        secrets = {"GEMINI_API_KEY": source, **more.pop("secrets", {})}
        config = WorkerConfig(
            agents=AGENTS, secrets=secrets, own_secrets=frozenset({"sortyard-app"}), **more
        )
        return command_manifest("job-1", lane, config, asked, clean=lambda s, k: clean)

    assert given(("lab", "api-key"))
    assert given(("lab-openai", "OPENAI_API_KEY"))  # named for a provider, and read by nothing
    aliased = {"OPENAI_API_KEY": ("lab", "api-key")}
    spare = {"spare": Provider(["spare"], secrets=["GEMINI_API_KEY"])}
    refused: list[tuple[tuple[str, str], dict[str, Any]]] = [
        (("lab", "api-key"), {"clean": False}),  # labelled a credential's, or unreadable
        (("lab", "api-key"), {"secrets": aliased}),  # the agents' own, under another name
        (("lab", "api-key"), {"providers": spare}),
        (("lab", "github-token"), {}),
        (("models", "gemini"), {}),
        (("sortyard-app", "anything"), {}),
    ]
    for source, more in refused:
        with pytest.raises(LookupError, match="GEMINI_API_KEY") as error:
            given(source, **more)
        assert source[0] not in str(error.value)
    chosen = {"provider": "spare", "agent": ["spare"], "secrets": ["GEMINI_API_KEY"]}
    job = manifest("job-2", lane, WorkerConfig(agents=AGENTS), 60, {}, chosen, lambda s, k: True)
    assert "GEMINI_API_KEY" not in json.dumps(job["spec"]["template"]["spec"])
