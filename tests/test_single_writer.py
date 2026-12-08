"""Acceptance (X2, P11): only the current stay of an item can move its branch, enforced on
GitHub's side.

When a later dispatch of an item is launched, the launcher first revokes at GitHub every
installation token an earlier Job of the item holds (its current one and those a refresh
replaced), and only then deletes that Job and makes the later one. A pod left over from the
earlier stay keeps whatever its mounted Secret said, and GitHub refuses it all the same. The
cluster is the strict fake cluster, GitHub the strict fake GitHub served over HTTP, and the
client the real `HttpGitHub`.
"""

from __future__ import annotations

import base64
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

import pytest

from sortyard.lane.github import GitHubError, Token
from sortyard.lane.jobs import KubeJobs
from sortyard.lane.worker import Launcher, job_name
from sortyard.services.red_main import ActionsGitHub
from tests.fake_github import APP_ID, KEY, PEM, FakeGitHub, FakeRepo, Refused, Seen, serving
from tests.test_lane_worker import TENANT, World, call, result, world

REPO = "walwarden/app"
BRANCH = "sortyard/ITEM-1"


@dataclass
class Stage:
    w: World
    fake: FakeGitHub
    port: ActionsGitHub
    repo: FakeRepo

    def launcher(self, jobs: KubeJobs | None = None) -> Launcher:
        cluster = self.w.cluster
        return Launcher(
            jobs=jobs or KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token),
            lookup=self.w.lookup,
            tokens=lambda repository, permissions: self.port.token(repository, permissions).value,
            config=self.w.config,
            clock=lambda: self.w.now,
            choose=self.w.choose,
            revoke=self.port.revoke,
        )

    def held(self, name: str) -> list[str]:
        """The tokens the Job's per-job Secret holds, as a pod that mounts it reads them."""
        data = self.w.cluster.objects[("secret", name)]["data"]
        return [
            line
            for key in ("token", "superseded")
            if key in data
            for line in base64.b64decode(data[key]).decode().splitlines()
            if line
        ]

    def jobs(self) -> list[str]:
        return [name for name in self.w.cluster.names("job") if name.startswith("sy-")]


@contextmanager
def stage() -> Iterator[Stage]:
    with world() as w:
        fake = FakeGitHub(APP_ID, KEY.public_key(), clock=lambda: w.now)
        with serving(fake) as url:
            port = ActionsGitHub(APP_ID, PEM, base_url=url, clock=lambda: w.now)
            yield Stage(w, fake, port, fake.repo(REPO))
        fake.verify()


def test_a_later_launch_revokes_every_earlier_token_before_its_job_is_made() -> None:
    """A push or API call with the token of an earlier stay's Job is refused by GitHub once a
    later dispatch of the item is launched, and the later Job is created only after that
    revocation."""
    with stage() as s:
        launcher = s.launcher()
        launcher.launch(call("ITEM-1", "building", 1, limit_seconds=1800.0))
        first = job_name(TENANT, "ITEM-1", 1)
        (original,) = s.held(first)
        # The Job runs past the token age: its token is refreshed, the replaced one kept.
        s.w.now += s.w.config.token_age + 1
        assert launcher.observe(call("ITEM-1", "building", 1)) is None
        refreshed, superseded = s.held(first)
        assert superseded == original and refreshed != original
        # What a pod of the first stay mounted: both tokens are live, and either can push.
        assert s.fake.live(original) and s.fake.live(refreshed)
        s.fake.push_with(original, s.repo, BRANCH)
        # Each revocation arrives while no Job of the later dispatch exists.
        later = job_name(TENANT, "ITEM-1", 2)
        seen_jobs: list[list[str]] = []

        def arriving(request: Seen) -> None:
            if request.operation == "apps/revoke-installation-access-token":
                seen_jobs.append(s.jobs())

        s.fake.arriving = arriving
        launcher.launch(call("ITEM-1", "reviewing", 2, limit_seconds=1800.0))
        assert len(seen_jobs) == 2 and all(later not in jobs for jobs in seen_jobs)
        assert later in s.jobs() and first not in s.jobs()
        # GitHub refuses both on every call, a push included, whatever the pod still holds.
        for token in (original, refreshed):
            assert not s.fake.live(token)
            with pytest.raises(Refused) as caught:
                s.fake.push_with(token, s.repo, BRANCH)
            assert caught.value.status == 401
            dead = Token(token, "", {"contents": "write"})
            with pytest.raises(GitHubError) as refused:
                s.port.refs(dead, REPO, "heads")
            assert refused.value.status == 401
        # The later Job's own token is live.
        assert all(s.fake.live(token) for token in s.held(later))
        assert s.w.cluster.violations == []


@pytest.mark.parametrize("answer", [401, 404])
def test_a_revocation_github_answers_401_or_404_counts_as_done(answer: int) -> None:
    """A revocation that GitHub answers 401 or 404 counts as done."""
    with stage() as s:
        launcher = s.launcher()
        launcher.launch(call("ITEM-1", "building", 1, limit_seconds=1800.0))
        s.fake.revoke_answers = [answer]  # expired, or revoked already
        launcher.launch(call("ITEM-1", "reviewing", 2, limit_seconds=1800.0))
        assert s.jobs() == [job_name(TENANT, "ITEM-1", 2)]
        assert s.fake.revoke_answers == []
        # Already revoked, GitHub answers 401 to a revocation as to anything: that is done too.
        (token,) = s.held(job_name(TENANT, "ITEM-1", 2))
        s.port.revoke(REPO, token)
        s.port.revoke(REPO, token)
        assert not s.fake.live(token)


@pytest.mark.parametrize("answer", [403, 500])
def test_any_other_revocation_failure_fails_the_launch_and_nothing_is_created(
    answer: int,
) -> None:
    """Any other revocation failure fails the launch and nothing is created; the retried
    launch revokes and goes on."""
    with stage() as s:
        launcher = s.launcher()
        launcher.launch(call("ITEM-1", "building", 1, limit_seconds=1800.0))
        first, later = job_name(TENANT, "ITEM-1", 1), job_name(TENANT, "ITEM-1", 2)
        (token,) = s.held(first)
        s.fake.revoke_answers = [answer]
        with pytest.raises(GitHubError) as failed:
            launcher.launch(call("ITEM-1", "reviewing", 2, limit_seconds=1800.0))
        assert failed.value.status == answer
        assert s.jobs() == [first] and s.held(first) == [token] and s.fake.live(token)
        assert ("secret", later) not in s.w.cluster.objects
        s.fake.violations.clear()  # a 500 is not in the published description: scripted here
        # The engine retries the launch: now it revokes, and only then makes the later Job.
        launcher.launch(call("ITEM-1", "reviewing", 2, limit_seconds=1800.0))
        assert s.jobs() == [later] and not s.fake.live(token)


def test_a_review_completes_on_the_reviewed_head_when_an_earlier_pod_pushes() -> None:
    """A review in progress completes on the reviewed head when a pod of an earlier stay tries
    to push after the review started."""
    with stage() as s:
        launcher = s.launcher()
        launcher.launch(call("ITEM-1", "building", 1, limit_seconds=1800.0))
        build = job_name(TENANT, "ITEM-1", 1)
        (mounted,) = s.held(build)
        reviewed = s.fake.push_with(mounted, s.repo, BRANCH)  # the build's push: the head
        # Its pod outlives the stay (as through a grace period) with the token it mounted.
        detail = {"head": reviewed}
        review = call("ITEM-1", "reviewing", 2, limit_seconds=1800.0, detail=detail)
        launcher.launch(review)
        # The review has started; the earlier pod pushes now, and GitHub refuses it.
        with pytest.raises(Refused) as caught:
            s.fake.push_with(mounted, s.repo, BRANCH)
        assert caught.value.status == 401
        assert s.repo.refs[f"refs/heads/{BRANCH}"] == reviewed
        name = job_name(TENANT, "ITEM-1", 2)
        s.w.cluster.finish(name, result("approved").replace("ab" * 20, reviewed))
        answered = launcher.observe(review)
        assert answered is not None and answered["outcome"] == "approved"
        assert s.repo.refs[f"refs/heads/{BRANCH}"] == reviewed


class _KeepsEarlier(KubeJobs):
    """A cluster client whose launch leaves the earlier Jobs: a later Job exists beside an
    earlier one still running with its Secret (as while an earlier launcher's delete waits)."""

    def delete_earlier(self, item: str, dispatch: int, revoke: object = None) -> None:
        return None


def test_refreshing_the_token_of_a_job_of_a_closed_stay_mints_nothing() -> None:
    """Refreshing the token of a Job of a closed stay mints nothing."""
    with stage() as s:
        launcher = s.launcher()
        build = call("ITEM-1", "building", 1, limit_seconds=1800.0)
        launcher.launch(build)
        cluster = s.w.cluster
        keeps = _KeepsEarlier(cluster.url, cluster.namespace, token=lambda: cluster.token)
        s.launcher(keeps).launch(call("ITEM-1", "reviewing", 2, limit_seconds=1800.0))
        before = s.fake.minted()
        s.w.now += s.w.config.token_age + 1
        # The earlier Job runs with its Secret, and a later dispatch's Job exists: no token.
        assert launcher.observe(build) is None
        assert s.fake.minted() == before
        # Its Secret gone with the later launch (the Job lingers): no token either.
        launcher.launch(call("ITEM-1", "reviewing", 3, limit_seconds=1800.0))
        assert launcher.observe(build) is None
        assert s.fake.minted() == [*before, *s.held(job_name(TENANT, "ITEM-1", 3))]
        # The current stay's Job is refreshed as before.
        s.w.now += s.w.config.token_age + 1
        launcher.observe(call("ITEM-1", "reviewing", 3))
        assert len(s.fake.minted()) == len(before) + 2


def test_a_refresh_whose_secret_went_meanwhile_revokes_the_token_it_minted() -> None:
    """A refresh racing the later launch: the Secret is gone when the token is written, so
    the token it minted is revoked, not left live with no one to revoke it."""
    with stage() as s:
        launcher = s.launcher()
        build = call("ITEM-1", "building", 1, limit_seconds=1800.0)
        launcher.launch(build)
        name = job_name(TENANT, "ITEM-1", 1)
        s.w.now += s.w.config.token_age + 1

        def arriving(request: Seen) -> None:  # the Secret goes between the read and the write
            if request.operation == "apps/create-installation-access-token":
                s.w.cluster.objects.pop(("secret", name), None)

        s.fake.arriving = arriving
        before = set(s.fake.minted())
        assert launcher.observe(build) is None
        (minted,) = set(s.fake.minted()) - before
        assert not s.fake.live(minted)
