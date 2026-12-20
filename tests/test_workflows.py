"""Acceptance: the images are published from main only, by commit, to the owner's ghcr.io.

`publish.yml` builds the repository Dockerfile and pushes it to the GitHub Container Registry
of the repository's owner, then builds the replica worker image (replica/worker) and the agent
worker image (worker/, a `worker-<commit>` tag of the same package) on the pushed image by
digest and pushes those too (the on-prem install, docs/install.md: every image an
install needs is public and no registry credential is stored). It pushes with the job's own
GITHUB_TOKEN, so these tests hold what keeps that safe: it never runs for a pull request, the
token can read the repository and write packages and nothing else, the job names the
environment limited to main and refuses any other ref, the token reaches two steps only, each
image is tagged with the commit and nothing else is pushed, and the token reaches `docker login`
on standard input.

Where a step is a script, the test runs the script itself, as the runner would (`bash -eo
pipefail`, the environment the job and the step give it), with a stand-in `docker` on PATH
that records every call and answers as told. No real docker, registry or network is used.
"""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import re
import subprocess
import sys
from typing import Any

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
PUBLISH = WORKFLOWS / "publish.yml"
EXPRESSION = re.compile(r"\$\{\{\s*(.*?)\s*\}\}")

COMMIT = "c0ffee" + "0123456789abcdef" * 2 + "00"
REGISTRY = "ghcr.io"
OWNER = "an-owner"
USERNAME = "a-push-user"
PASSWORD = "a-push-token"
REPOSITORY = f"{REGISTRY}/{OWNER}/sortyard"
WORKER_REPOSITORY = f"{REGISTRY}/{OWNER}/sortyard-replica-worker"
WORKER_TAGGED = f"{WORKER_REPOSITORY}:{COMMIT}"
WORKER_DIGEST = "sha256:" + "fedcba9876543210" * 4
WORKER_BY_DIGEST = f"{WORKER_REPOSITORY}@{WORKER_DIGEST}"
TAGGED = f"{REPOSITORY}:{COMMIT}"
AGENT_WORKER_TAGGED = f"{REPOSITORY}:worker-{COMMIT}"
AGENT_WORKER_DIGEST = "sha256:" + "13579bdf02468ace" * 4
AGENT_WORKER_BY_DIGEST = f"{REPOSITORY}@{AGENT_WORKER_DIGEST}"
DIGEST = "sha256:" + "0123456789abcdef" * 4
BY_DIGEST = f"{REPOSITORY}@{DIGEST}"
SECRETS = {"GITHUB_TOKEN": PASSWORD}

# The stand-in docker: records its arguments, the configuration directory it was given (and, for
# a login, its standard input), prints for `image inspect NAME` the repo digests it is told to
# that a daemon would list for NAME (NAME's own repository's, and any of another registry), or,
# when NAME is one FAKE_TAG_DIGESTS names exactly, the digest given for it (two tags of one
# repository are two images), and fails the one subcommand it is told to.
FAKE_DOCKER = """#!{python}
import json, os, sys
argv = sys.argv[1:]
call = {{"argv": argv, "config": os.environ.get("DOCKER_CONFIG")}}
if argv[:1] == ["login"]:
    call["stdin"] = sys.stdin.read()
with open(os.environ["FAKE_DOCKER_LOG"], "a") as log:
    log.write(json.dumps(call) + "\\n")
if argv[:2] == ["image", "inspect"]:
    inspected = argv[-1].rsplit(":", 1)[0]
    exact = dict(
        line.split(" ", 1) for line in os.environ.get("FAKE_TAG_DIGESTS", "").splitlines()
    )
    for line in os.environ.get("FAKE_REPO_DIGESTS", "").splitlines(keepends=True):
        repository = line.split("@", 1)[0]
        if not repository.startswith("ghcr.io/"):
            sys.stdout.write(line)
        elif repository == inspected and argv[-1] not in exact:
            sys.stdout.write(line)
    if argv[-1] in exact:
        sys.stdout.write(exact[argv[-1]] + "\\n")
sys.exit(1 if argv[:1] == [os.environ.get("FAKE_DOCKER_FAILS", "")] else 0)
"""


def workflow() -> dict[Any, Any]:
    data: dict[Any, Any] = yaml.safe_load(PUBLISH.read_text())
    return data


def job() -> dict[str, Any]:
    (only,) = workflow()["jobs"].values()
    made: dict[str, Any] = only
    return made


def steps() -> list[dict[str, Any]]:
    every: list[dict[str, Any]] = job()["steps"]
    return every


def scripts() -> list[dict[str, Any]]:
    return [step for step in steps() if "run" in step]


@dataclasses.dataclass
class Run:
    """One step's script, run."""

    code: int
    said: str
    calls: list[dict[str, Any]]

    def docker(self, *first: str) -> list[list[str]]:
        return [c["argv"] for c in self.calls if c["argv"][: len(first)] == list(first)]


class Runner:
    """Runs the job's scripts the way the hosted runner does, against the stand-in docker."""

    def __init__(self, tmp: pathlib.Path) -> None:
        self.tmp = tmp
        self.bin = tmp / "bin"
        self.bin.mkdir()
        fake = self.bin / "docker"
        fake.write_text(FAKE_DOCKER.format(python=sys.executable))
        fake.chmod(0o755)
        self.log = tmp / "docker.jsonl"
        self.output = tmp / "output"
        self.summary = tmp / "summary"
        for path in (self.log, self.output, self.summary):
            path.write_text("")
        self.context = {
            "github.sha": COMMIT,
            "github.repository_owner": OWNER,
            "github.repository": f"{OWNER}/sortyard",
            "github.actor": USERNAME,
            "github.ref": "refs/heads/main",
            **{f"secrets.{name}": value for name, value in SECRETS.items()},
        }
        self.ref = "refs/heads/main"
        self.by_step: dict[str, dict[str, str]] = {}

    def outputs(self) -> dict[str, str]:
        lines = [line.split("=", 1) for line in self.output.read_text().splitlines()]
        return {name: value for name, value in lines}

    def step_outputs(self, step_id: str) -> dict[str, str]:
        """What the step with this id wrote to GITHUB_OUTPUT, as Actions keeps it per step."""
        return self.by_step.get(step_id, {})

    def value(self, text: object) -> str:
        """A workflow value with its expressions resolved; an unknown expression is an error."""

        def resolved(match: re.Match[str]) -> str:
            name = match[1]
            output = re.fullmatch(r"steps\.(\w+)\.outputs\.(\w+)", name)
            if output:
                assert [s for s in steps() if s.get("id") == output[1]], name
                return self.step_outputs(output[1]).get(output[2], "")
            return self.context[name]

        return EXPRESSION.sub(resolved, str(text))

    def run(self, step: dict[str, Any], **env: str) -> Run:
        given = {**job().get("env", {}), **step.get("env", {})}
        environ = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "HOME": str(self.tmp),
            "GITHUB_REF": self.ref,
            "GITHUB_OUTPUT": str(self.output),
            "GITHUB_STEP_SUMMARY": str(self.summary),
            "FAKE_DOCKER_LOG": str(self.log),
            **{name: self.value(text) for name, text in given.items()},
            **env,
        }
        before = len(self.log.read_text().splitlines())
        written = len(self.output.read_text().splitlines())
        done = subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],
            env=environ,
            cwd=self.tmp,
            capture_output=True,
            text=True,
            timeout=60,
        )
        calls = [json.loads(line) for line in self.log.read_text().splitlines()[before:]]
        if "id" in step:
            new = [line.split("=", 1) for line in self.output.read_text().splitlines()[written:]]
            self.by_step[step["id"]] = {name: value for name, value in new}
        return Run(done.returncode, done.stdout + done.stderr, calls)

    def run_all(self, **env: str) -> list[tuple[dict[str, Any], Run]]:
        """The whole job: each script in order, a later one skipped after a failure unless it
        runs always."""
        done: list[tuple[dict[str, Any], Run]] = []
        failed = False
        for step in scripts():
            if failed and step.get("if") != "always()":
                continue
            ran = self.run(step, **env)
            failed = failed or ran.code != 0
            done.append((step, ran))
        return done


@pytest.fixture
def runner(tmp_path: pathlib.Path) -> Runner:
    return Runner(tmp_path)


def the_step(done: list[tuple[dict[str, Any], Run]], *first: str) -> tuple[dict[str, Any], Run]:
    """The one step whose script called `docker <first...>`."""
    (found,) = [(step, ran) for step, ran in done if ran.docker(*first)]
    return found


GOOD = {
    "FAKE_REPO_DIGESTS": (
        f"other.test/sortyard/sortyard@sha256:{'f' * 64}\n{BY_DIGEST}\n{WORKER_BY_DIGEST}\n"
    ),
    "FAKE_TAG_DIGESTS": f"{AGENT_WORKER_TAGGED} {AGENT_WORKER_BY_DIGEST}\n",
}


def test_publish_never_runs_for_a_pull_request() -> None:
    # PyYAML reads the bare key `on` as boolean True.
    on = workflow()[True]
    assert isinstance(on, dict) and set(on) == {"push", "workflow_dispatch"}
    assert on["push"] == {"branches": ["main"]}
    assert not on["workflow_dispatch"], "no inputs: nothing a caller chooses reaches the job"


def test_publish_reads_the_repository_writes_packages_and_runs_one_job_on_the_hosted_runner() -> (
    None
):
    assert workflow()["permissions"] == {"contents": "read", "packages": "write"}
    assert len(workflow()["jobs"]) == 1
    made = job()
    assert "permissions" not in made
    assert made["runs-on"] == "ubuntu-latest"
    assert not {"container", "services", "strategy", "if", "continue-on-error", "uses"} & set(made)


def test_the_job_runs_in_the_environment_limited_to_main() -> None:
    """The environment `publish` (a repository setting limits its deployment branches to main)."""
    assert job()["environment"] == "publish"


def test_one_publish_per_ref_at_a_time_and_a_running_one_is_never_cancelled() -> None:
    concurrency = workflow()["concurrency"]
    assert EXPRESSION.findall(concurrency["group"]) == ["github.ref"]
    assert concurrency["cancel-in-progress"] is False
    assert "concurrency" not in job()


def test_the_one_action_is_checkout_pinned_to_a_commit_without_its_credentials() -> None:
    (checkout,) = [step for step in steps() if "uses" in step]
    assert re.fullmatch(r"actions/checkout@[0-9a-f]{40}", checkout["uses"])
    assert checkout["with"] == {"persist-credentials": False}, "the pushed commit, no token kept"
    assert set(checkout) == {"uses", "with"}
    # It is the second step: only the settings check runs before the repository is there.
    assert steps().index(checkout) == 1


def test_values_reach_a_script_through_its_environment_only() -> None:
    for step in scripts():
        assert "${{" not in step["run"], step.get("name")
        assert set(step) <= {"name", "id", "env", "run", "if"}, step.get("name")
        assert "shell" not in step and "working-directory" not in step
    # No variable is read, the one secret is the job's own token, and the images go to the
    # owner's ghcr.io and nowhere else.
    text = PUBLISH.read_text()
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    used = set(EXPRESSION.findall(code))
    assert not {e for e in used if e.startswith("vars.")}
    assert {e for e in used if e.startswith("secrets.")} == {"secrets.GITHUB_TOKEN"}
    assert not [e for e in used if e.startswith(("inputs.", "github.event", "github.head_ref"))]
    env = job()["env"]
    assert env["REGISTRY"] == "ghcr.io"
    owner = "ghcr.io/${{ github.repository_owner }}"
    assert env["REPOSITORY"] == f"{owner}/sortyard"
    assert env["WORKER_REPOSITORY"] == f"{owner}/sortyard-replica-worker"
    # The agent worker is a tag of the sortyard package itself: as public as the image is.
    assert env["AGENT_WORKER_TAGGED"] == f"{owner}/sortyard:worker-${{{{ github.sha }}}}"


def test_the_token_reaches_the_settings_check_and_the_login_and_no_other_step(
    runner: Runner,
) -> None:
    done = runner.run_all(**GOOD)
    login, _ = the_step(done, "login")
    holders = [step for step in steps() if "secrets." in json.dumps(step)]
    assert holders == [steps()[0], login]
    for step in holders:
        assert step["env"]["GITHUB_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"
    assert "secrets." not in json.dumps({k: v for k, v in job().items() if k != "steps"})
    assert "secrets." not in json.dumps({k: v for k, v in workflow().items() if k != "jobs"})


def test_no_step_is_conditional_or_may_fail_except_the_logout(runner: Runner) -> None:
    done = runner.run_all(**GOOD)
    logout, _ = the_step(done, "logout")
    assert logout == steps()[-1] and logout["if"] == "always()"
    for step in steps():
        assert "continue-on-error" not in step and "timeout-minutes" not in step, step.get("name")
    for step in steps()[:-1]:
        assert "if" not in step, step.get("name")
        assert not re.search(r"\|\|\s*(true|:)", step.get("run", "")), step.get("name")


def test_the_settings_check_stops_the_job_before_anything_else(runner: Runner) -> None:
    check = steps()[0]
    assert "run" in check
    full = runner.run(check)
    assert full.code == 0 and not full.calls, full.said
    missing = runner.run(check, GITHUB_TOKEN="")
    assert missing.code != 0 and "::error::" in missing.said and "GITHUB_TOKEN" in missing.said
    assert not missing.calls
    # No value of the token is ever printed.
    assert PASSWORD not in full.said + missing.said
    # A run asked for by hand on another branch stops here too.
    runner.ref = "refs/heads/some-branch"
    other = runner.run(check)
    assert other.code != 0 and "::error::" in other.said and not other.calls


def test_the_whole_job_builds_and_pushes_three_images_each_tagged_with_the_commit(
    runner: Runner,
) -> None:
    done = runner.run_all(**GOOD)
    assert [ran.code for _, ran in done] == [0] * len(scripts()), [r.said for _, r in done]
    calls = [call for _, ran in done for call in ran.calls]
    order = [call["argv"][0] for call in calls]
    builds = [call["argv"] for call in calls if call["argv"][0] == "build"]
    assert len(builds) == 3
    first, worker, agent = builds

    def tags(build: list[str]) -> list[str]:
        return [build[i + 1] for i, word in enumerate(build) if word in ("-t", "--tag")]

    # The repository root's Dockerfile, under one name: the commit's.
    assert first[-1] == "." and not {"-f", "--file", "--push", "--build-arg"} & set(first)
    assert tags(first) == [TAGGED]
    # The replica worker, on the image pulled by its digest, under the commit's name.
    assert worker[-1] == "replica/worker" and not {"-f", "--file", "--push"} & set(worker)
    assert worker[worker.index("--build-arg") + 1] == f"BASE={BY_DIGEST}"
    assert tags(worker) == [WORKER_TAGGED]
    # The agent worker (worker/), on the same image by digest, labelled with that digest and
    # the commit, under the commit's worker tag of the sortyard package.
    assert agent[-1] == "worker" and not {"-f", "--file", "--push"} & set(agent)
    assert agent[agent.index("--build-arg") + 1] == f"BASE={BY_DIGEST}"
    assert f"org.opencontainers.image.base.digest={DIGEST}" in agent
    assert f"org.opencontainers.image.revision={COMMIT}" in agent
    assert tags(agent) == [AGENT_WORKER_TAGGED]
    source = f"org.opencontainers.image.source=https://github.com/{OWNER}/sortyard"
    for build in builds:
        assert not [w for w in build if w.startswith(("--file=", "-f=", "--tag=", "-t="))]
        assert source in build
    # Three pushes, of those names, and no other way of putting an image in a registry.
    pushes = [call["argv"] for call in calls if "push" in call["argv"]]
    assert pushes == [["push", TAGGED], ["push", WORKER_TAGGED], ["push", AGENT_WORKER_TAGGED]]
    assert not {"tag", "buildx", "manifest", "import", "load", "commit"} & set(order)
    assert not [call for call in calls if "--push" in call["argv"] or "imagetools" in call["argv"]]
    assert set(order) == {"build", "login", "push", "image", "pull", "run", "logout"}
    assert order.index("build") < order.index("login") < order.index("push")
    # The worker is built only after the pushed image was pulled and smoke-tested.
    assert order.index("pull") < len(order) - 1 - order[::-1].index("build")
    assert order[-1] == "logout" and calls[-1]["argv"] == ["logout", REGISTRY]


def test_the_login_token_is_read_from_standard_input_and_is_on_no_command_line(
    runner: Runner,
) -> None:
    done = runner.run_all(**GOOD)
    calls = [call for _, ran in done for call in ran.calls]
    (login,) = [call for call in calls if call["argv"][0] == "login"]
    assert login["stdin"] == PASSWORD
    assert login["argv"] == ["login", REGISTRY, "--username", USERNAME, "--password-stdin"]
    for call in calls:
        assert not [word for word in call["argv"] if PASSWORD in word], call["argv"]
    assert not [ran.said for _, ran in done if PASSWORD in ran.said]
    assert PASSWORD not in runner.output.read_text() + runner.summary.read_text()
    # A refused login stops the job before the push.
    (runner.tmp / "refused").mkdir()
    refused = Runner(runner.tmp / "refused")
    after = [call for _, ran in refused.run_all(FAKE_DOCKER_FAILS="login") for call in ran.calls]
    assert "push" not in [call["argv"][0] for call in after]


def test_the_digests_are_the_pushed_images_and_the_job_fails_when_there_is_none(
    runner: Runner,
) -> None:
    done = runner.run_all(**GOOD)
    push = [step for step, ran in done if ran.docker("push", TAGGED)]
    step, ran = next((s, r) for s, r in done if r.docker("image", "inspect", "--format"))
    assert scripts().index(step) == scripts().index(push[0]) + 1, "right after the push"
    (inspect,) = ran.docker("image", "inspect")
    assert inspect[-1] == TAGGED
    assert runner.outputs() == {
        "image": BY_DIGEST,
        "digest": DIGEST,
        "commit": COMMIT,
        "worker": WORKER_BY_DIGEST,
        "agent_worker": AGENT_WORKER_BY_DIGEST,
    }
    declared = {name: runner.value(text) for name, text in job()["outputs"].items()}
    assert declared == {
        "image": BY_DIGEST,
        "digest": DIGEST,
        "worker": WORKER_BY_DIGEST,
        "agent_worker": AGENT_WORKER_BY_DIGEST,
        "commit": COMMIT,
    }
    assert runner.summary.read_text().splitlines() == [
        f"image={BY_DIGEST}",
        f"worker={WORKER_BY_DIGEST}",
        f"agent_worker={AGENT_WORKER_BY_DIGEST}",
        f"commit={COMMIT}",
    ]
    (worker_step,) = [s for s in steps() if s.get("id") == "worker"]
    (agent_step,) = [s for s in steps() if s.get("id") == "agent_worker"]

    for none in (
        "",
        f"other.test/sortyard/sortyard@{DIGEST}\n",  # only another registry's
        f"{REPOSITORY}@sha256:{'0' * 63}\n",  # short
        f"{REPOSITORY}@sha512:{'0' * 128}\n",
        f"{REPOSITORY}:{COMMIT}\n",  # a tag
    ):
        for checked in (step, worker_step, agent_step):
            runner.output.write_text("")
            failed = runner.run(checked, FAKE_REPO_DIGESTS=none)
            assert failed.code != 0 and "::error::" in failed.said, none
            assert runner.output.read_text() == "", none
    runner.output.write_text("")
    assert runner.run(step, FAKE_DOCKER_FAILS="image").code != 0
    assert runner.output.read_text() == ""


def test_the_pushed_image_is_pulled_by_its_digest_with_no_local_copy_and_smoke_tested(
    runner: Runner,
) -> None:
    done = runner.run_all(**GOOD)
    step, ran = the_step(done, "pull", BY_DIGEST)
    digest_step = next(s for s in steps() if s.get("id") == "published")
    assert scripts().index(step) > scripts().index(digest_step)
    calls = [call["argv"] for call in ran.calls]
    # The local name is removed first, so the pull is of what the registry holds, and it is
    # pulled with an empty configuration: no credential, as an install pulls it.
    assert calls[:2] == [["image", "rm", TAGGED], ["pull", BY_DIGEST]]
    (pull,) = [c for c in ran.calls if c["argv"][0] == "pull"]
    assert pull["config"] and pull["config"] != str(runner.tmp / ".docker")
    assert not [c for c in ran.calls if c["argv"][0] == "login"]
    # The worker image too: its local name removed, then pulled by its digest with no credential.
    (worker,) = [r for s, r in done if s.get("id") == "worker"]
    order = [c["argv"] for c in worker.calls]
    assert order.index(["image", "rm", WORKER_TAGGED]) < order.index(["pull", WORKER_BY_DIGEST])
    (worker_pull,) = [c for c in worker.calls if c["argv"][0] == "pull"]
    assert worker_pull["config"] and worker_pull["config"] != str(runner.tmp / ".docker")
    # And the agent worker: removed, then pulled by its own digest with no credential.
    (agent,) = [r for s, r in done if s.get("id") == "agent_worker"]
    order = [c["argv"] for c in agent.calls]
    assert order.index(["image", "rm", AGENT_WORKER_TAGGED]) < order.index(
        ["pull", AGENT_WORKER_BY_DIGEST]
    )
    (agent_pull,) = [c for c in agent.calls if c["argv"][0] == "pull"]
    assert agent_pull["config"] and agent_pull["config"] != str(runner.tmp / ".docker")
    smokes = calls[2:]
    assert ["run", "--rm", BY_DIGEST, "sortyard-api", "--help"] in smokes
    assert ["run", "--rm", BY_DIGEST, "sh", "-c", "sortyard-kernel; test $? -eq 2"] in smokes
    assert all(call[:3] == ["run", "--rm", BY_DIGEST] for call in smokes), smokes
    # A pull, a removal or a smoke command that fails fails the step: nothing is swallowed.
    for failing in ("pull", "run", "image"):
        assert runner.run(step, FAKE_DOCKER_FAILS=failing).code != 0, failing
    # ... and a job whose pull fails reports no image in its summary and builds no worker.
    runner.summary.write_text("")
    again = runner.run_all(**GOOD, FAKE_DOCKER_FAILS="pull")
    assert [r.code for _, r in again if r.docker("pull")] == [1]
    assert runner.summary.read_text() == ""
    assert len([c for _, r in again for c in r.docker("build")]) == 1
    assert again[-1][1].docker("logout") == [["logout", REGISTRY]], "logged out all the same"


def test_a_pull_whose_empty_configuration_cannot_be_made_fails_and_pulls_nothing(
    runner: Runner,
) -> None:
    """An empty DOCKER_CONFIG would be docker's logged-in default: when the empty configuration
    cannot be made, the step fails before any pull, so no authenticated pull is reported as an
    anonymous one."""
    runner.run_all(**GOOD)
    fake = runner.bin / "mktemp"
    fake.write_text("#!/bin/sh\nexit 1\n")
    fake.chmod(0o755)
    pulling = [s for s in scripts() if "docker pull" in s["run"]]
    assert len(pulling) == 3
    for step in pulling:
        runner.output.write_text("")
        ran = runner.run(step, **GOOD)
        assert ran.code != 0, step.get("name")
        assert not ran.docker("pull"), step.get("name")
        assert runner.output.read_text() == "", step.get("name")


def test_every_ci_job_ends_within_an_hour_and_the_pull_request_path_within_20_minutes() -> None:
    """A hung test run fails rather than holding an item for GitHub's 6h default
    (sy-launch-path-hardening's run hung for hours on 2026-12-19): the full suite, off the pull
    request's path, at 60 minutes; every job a pull request runs at 20 (owner intent I150: a
    pull request's CI ends in under 20 minutes, and a regression fails it)."""
    data: dict[Any, Any] = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())
    for name, spec in data["jobs"].items():
        minutes = spec.get("timeout-minutes")
        assert type(minutes) is int and 1 <= minutes <= 60, name
        if name != "full-suite":
            assert minutes <= 20, name
    assert data["jobs"]["full-suite"]["timeout-minutes"] == 60
