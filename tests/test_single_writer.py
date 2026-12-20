"""One writer per stay (plan item X2, P11), enforced on GitHub's side.

When the kernel launches a later dispatch of an item (the executor or reviewer owner's call), it
first revokes at GitHub every installation token the item's earlier Jobs were given, so a worker
pod left over from an earlier stay is refused by GitHub when it pushes, whatever its mounted
Secret still says; and a token is never minted again for a Job whose stay is closed.

The launcher, the jobs client and the GitHub client are real. Kubernetes is the strict fake API
server (`tests/fake_jobs.py`) and GitHub the strict fake (`tests/fake_github.py`), which models
revocation: a revoked token is refused on every call, a push included (`push_with`).
"""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import psycopg
import pytest

from sortyard.kernel.store import Items
from sortyard.lane.github import GitHubError, HttpGitHub, Token
from sortyard.lane.jobs import TOKEN_KEY, KubeJobs
from sortyard.lane.worker import Launcher, job_name
from tests.api_harness import WS
from tests.fake_github import APP_ID, KEY, PEM, FakeGitHub, FakeRepo, Refused, serving
from tests.kernel_db import Connect, admitted, database, enter
from tests.pg import requires_postgres
from tests.test_lane_worker import TENANT, World, call, result, world
from tests.worker_harness import LANE

MINT = "apps/create-installation-access-token"

REPO = "walwarden/app"
BRANCH = "sortyard/ITEM-1"


@dataclass
class Stays:
    """The item's open stay, as the kernel's records say: its dispatch (None: none open). The
    workflow moves an item (`close`) only when no one holds its row (`Items.holding_open`)."""

    open: dict[str, int | None] = field(default_factory=dict)
    row: threading.Lock = field(default_factory=threading.Lock)
    # Called as a hold is asked again (`Hold.still`): a test loses the hold's connection there.
    asking: Callable[[], None] = lambda: None
    lost: bool = False

    def __call__(self, tenant: str, item: str, dispatch: int) -> bool:
        return self.open.get(item) == dispatch

    held: list[FakeHold] = field(default_factory=list)  # the holds that have the row now

    @contextmanager
    def holding(self, tenant: str, item: str, dispatch: int) -> Iterator[FakeHold]:
        self.row.acquire()
        hold = FakeHold(self, self(tenant, item, dispatch), (tenant, item, dispatch))
        self.held.append(hold)
        try:
            yield hold
        finally:
            if hold in self.held:  # not lost on the way: its row is let go as it ends
                self.held.remove(hold)
                self.row.release()

    def drop(self) -> None:
        """PostgreSQL drops the connection of the hold that has the item's row (a restart or
        failover): that hold is lost, an error when asked again, and the row's lock goes with
        it, so the workflow may move the item and another launch may hold its next stay."""
        self.lost = True
        for hold in self.held:
            hold.lost = True
            self.row.release()
        self.held.clear()

    def close(self, item: str, then: Callable[[], None] = lambda: None) -> threading.Thread:
        """The workflow closes the item's stay, in its own transaction (a thread), and `then`
        records what it saw as it closed."""

        def move() -> None:
            with self.row:
                self.open[item] = None
                then()

        moving = threading.Thread(target=move)
        moving.start()
        return moving


@dataclass
class FakeHold:
    """`Items.holding_open`'s hold: asked again on its connection, an error once it is lost."""

    stays: Stays
    open: bool
    stay: tuple[str, str, int]
    lost: bool = False  # its connection, and with it the row's lock, is gone

    def __bool__(self) -> bool:
        return self.open

    def still(self) -> bool:
        self.stays.asking()
        if self.lost:
            raise psycopg.OperationalError("the connection to the server was lost")
        return self.open and self.stays(*self.stay)


@dataclass
class Yard:
    w: World
    fake: FakeGitHub
    repo: FakeRepo
    port: HttpGitHub
    stays: Stays

    def launcher(self) -> Launcher:
        """The launcher as the lane runtime builds it: tokens minted and revoked at GitHub."""
        w = self.w
        return Launcher(
            jobs=KubeJobs(w.cluster.url, w.cluster.namespace, token=lambda: w.cluster.token),
            lookup=w.lookup,
            tokens=lambda repository, permissions: self.port.token(repository, permissions).value,
            config=w.config,
            clock=lambda: w.now,
            choose=w.choose,
            revoke=self.port.revoke,
            current=self.stays,
            holding=self.stays.holding,
        )

    def dispatch(self, launcher: Launcher, state: str, number: int, **over: object) -> None:
        """The kernel opens the item's stay of `number` and calls its owner."""
        self.stays.open["ITEM-1"] = number
        assert launcher.launch(call("ITEM-1", state, number, **over)) is None

    def token_of(self, number: int) -> str:
        """The token a Job's pod reads from its mounted per-job secret."""
        return self.w.cluster.secret_value(job_name(TENANT, "ITEM-1", number), TOKEN_KEY)


@contextmanager
def yard() -> Iterator[Yard]:
    fake = FakeGitHub(APP_ID, KEY.public_key())
    repo = fake.repo(REPO)
    with world() as w, serving(fake) as url:
        yield Yard(w, fake, repo, HttpGitHub(APP_ID, PEM, base_url=url), Stays())
    fake.verify()


def refused(token: str, y: Yard) -> int:
    """The status GitHub answers a push of the item's branch with this token (0: it took it)."""
    try:
        y.fake.push_with(token, y.repo, BRANCH)
    except Refused as no:
        return no.status
    return 0


def test_an_earlier_stays_token_is_refused_by_github_once_a_later_dispatch_is_launched() -> None:
    """a push or API call with the token of an earlier stay's Job is refused by GitHub once a
    later dispatch of the item is launched, and the later Job is created only after that
    revocation"""
    with yard() as y:
        launcher = y.launcher()
        y.dispatch(launcher, "fixing", 3)
        first = y.token_of(3)
        assert refused(first, y) == 0  # the fix's own stay: its push is taken
        # The fix runs long: its token is replaced, and the replaced one is still live at GitHub.
        y.w.now += y.w.config.token_age
        assert launcher.observe(call("ITEM-1", "fixing", 3)) is None
        second = y.token_of(3)
        assert second != first and refused(first, y) == 0
        # The review is dispatched while the fix's pod still runs. At each revocation the
        # review's Job is not made yet.
        review = job_name(TENANT, "ITEM-1", 4)
        jobs_at_revoke: list[list[str]] = []
        y.fake.arriving = lambda seen: (
            jobs_at_revoke.append(y.w.cluster.names("job"))
            if seen.operation == "apps/revoke-installation-access-token"
            else None
        )
        y.dispatch(launcher, "reviewing", 4, limit_seconds=1800.0)
        assert len(jobs_at_revoke) == 2 and all(review not in names for names in jobs_at_revoke)
        assert review in y.w.cluster.names("job")
        # Every token the fix's pod was given is refused: on a push and on an API call.
        assert refused(first, y) == 401 and refused(second, y) == 401
        with pytest.raises(GitHubError) as no:
            y.port.find_pull(Token(second, "", {}), REPO, BRANCH)
        assert no.value.status == 401
        # The review's own token works.
        assert y.port.find_pull(Token(y.token_of(4), "", {}), REPO, BRANCH) is None


@pytest.mark.parametrize("status", [401, 404])
def test_a_revocation_github_answers_401_or_404_counts_as_done(status: int) -> None:
    """a revocation that GitHub answers 401 or 404 counts as done; any other revocation failure
    fails the launch and nothing is created (401 and 404: the launch goes on)"""
    with yard() as y:
        launcher = y.launcher()
        y.dispatch(launcher, "fixing", 3)
        y.fake.revoke_refused = status  # expired, or revoked already
        y.dispatch(launcher, "reviewing", 4, limit_seconds=1800.0)
        assert y.w.cluster.names("job") == [job_name(TENANT, "ITEM-1", 4)]


def test_any_other_revocation_failure_fails_the_launch_and_nothing_is_created() -> None:
    """a revocation that GitHub answers 401 or 404 counts as done; any other revocation failure
    fails the launch and nothing is created"""
    with yard() as y:
        launcher = y.launcher()
        y.dispatch(launcher, "fixing", 3)
        fix, review = job_name(TENANT, "ITEM-1", 3), job_name(TENANT, "ITEM-1", 4)
        y.fake.revoke_refused = 403
        with pytest.raises(GitHubError):
            y.dispatch(launcher, "reviewing", 4, limit_seconds=1800.0)
        # Nothing is made, and the earlier Job and its secret are left for the retry.
        assert y.w.cluster.names("job") == [fix] and fix in y.w.job_secrets()
        assert review not in y.w.cluster.names("secret")
        # The engine retries the launch: once GitHub revokes, the review is made.
        y.fake.revoke_refused = None
        y.dispatch(launcher, "reviewing", 4, limit_seconds=1800.0)
        assert y.w.cluster.names("job") == [review]
        assert refused(y.fake.minted()[0], y) == 401


def test_a_review_completes_on_its_head_when_an_earlier_stays_pod_pushes_after_it_began() -> None:
    """a review in progress completes on the reviewed head when a pod of an earlier stay tries
    to push after the review started"""
    with yard() as y:
        launcher = y.launcher()
        y.dispatch(launcher, "fixing", 3)
        late = y.token_of(3)  # what the fix's pod has mounted, and keeps after its Job is gone
        reviewed = y.fake.push_with(late, y.repo, BRANCH)
        review = call("ITEM-1", "reviewing", 4, limit_seconds=1800.0, detail={"head": reviewed})
        y.stays.open["ITEM-1"] = 4
        assert launcher.launch(review) is None
        # The fix's pod, outliving its Job, pushes after the review started: GitHub refuses it.
        assert refused(late, y) == 401
        assert y.repo.refs[f"refs/heads/{BRANCH}"] == reviewed
        y.w.cluster.finish(job_name(TENANT, "ITEM-1", 4), result("approved", head=reviewed))
        assert launcher.observe(review) == {"outcome": "approved", "detail": {"head": reviewed}}


def test_refreshing_the_token_of_a_job_of_a_closed_stay_mints_nothing() -> None:
    """refreshing the token of a Job of a closed stay mints nothing"""
    with yard() as y:
        launcher = y.launcher()
        y.dispatch(launcher, "fixing", 3)
        minted, held = len(y.fake.minted()), y.token_of(3)
        y.stays.open["ITEM-1"] = None  # the fix's stay closed; its Job still runs
        y.w.now += 10 * y.w.config.token_age
        assert launcher.observe(call("ITEM-1", "fixing", 3)) is None
        assert len(y.fake.minted()) == minted and y.token_of(3) == held
        # While the stay is open, the same poll replaces the token.
        y.stays.open["ITEM-1"] = 3
        assert launcher.observe(call("ITEM-1", "fixing", 3)) is None
        assert len(y.fake.minted()) == minted + 1 and y.token_of(3) != held


@pytest.mark.parametrize("during", ["mint", "write"])
def test_a_stay_closing_during_a_refresh_closes_after_it_and_nothing_is_minted_after(
    during: str,
) -> None:
    """refreshing the token of a Job of a closed stay mints nothing: the workflow closing the
    stay (with no later dispatch) while its Job's token is minted or written closes it only once
    the new token is in the pod's secret, and no token is minted after it closed"""
    with yard() as y:
        launcher = y.launcher()
        y.dispatch(launcher, "fixing", 3)
        held = y.token_of(3)
        y.w.now += y.w.config.token_age
        seen: dict[str, object] = {}
        closing: list[threading.Thread] = []

        def closed() -> None:
            seen.update(secret=y.token_of(3), minted=len(y.fake.minted()))

        def at_mint(arrived: object) -> None:
            if getattr(arrived, "operation", "") == MINT and not closing:
                closing.append(y.stays.close("ITEM-1", closed))

        jobs = launcher._jobs
        write = jobs.refresh_secret

        def writing(name: str, token: str, stamp: str) -> bool:
            if not closing:
                closing.append(y.stays.close("ITEM-1", closed))
            return write(name, token, stamp)

        if during == "mint":
            y.fake.arriving = at_mint
        else:
            jobs.refresh_secret = writing  # type: ignore[method-assign]
        assert launcher.observe(call("ITEM-1", "fixing", 3)) is None
        y.fake.arriving = None
        closing[0].join(timeout=30)
        assert not closing[0].is_alive() and y.stays.open["ITEM-1"] is None
        # It closed once the new token was written, and nothing was minted after.
        assert seen["secret"] == y.token_of(3) != held
        assert seen["minted"] == len(y.fake.minted())
        # A later refresh of the closed stay's Job mints nothing.
        y.w.now += 10 * y.w.config.token_age
        assert launcher.observe(call("ITEM-1", "fixing", 3)) is None
        assert seen["minted"] == len(y.fake.minted())


@pytest.mark.parametrize("during", ["mint", "write"])
def test_a_refresh_whose_hold_is_lost_has_its_token_revoked_and_a_later_launch_runs_alone(
    during: str,
) -> None:
    """a push or API call with the token of an earlier stay's Job is refused by GitHub once a
    later dispatch of the item is launched: when PostgreSQL drops the refresh's hold on the
    stay (a restart or failover) while its token is minted or written, and the item moves on and
    a later dispatch is launched and sweeps the Job's secret meanwhile, the refresh's token,
    left out of that sweep, is revoked; the earlier pod holds no live token"""
    with yard() as y:
        launcher, other = y.launcher(), y.launcher()  # `other`: another process's launcher
        y.dispatch(launcher, "fixing", 3)
        y.w.now += y.w.config.token_age
        minted = len(y.fake.minted())

        def lose() -> None:
            # The hold's connection is gone: the item moves on, and the review is launched.
            if not y.stays.lost:
                y.stays.drop()
                y.dispatch(other, "reviewing", 4, limit_seconds=1800.0)

        jobs = launcher._jobs
        write = jobs.refresh_secret

        def writing(name: str, token: str, stamp: str) -> bool:
            lose()  # the sweep reads the secret before this write lands
            return write(name, token, stamp)

        if during == "mint":
            y.stays.asking = lose  # lost as the mint returns, before the hold is asked again
        else:
            jobs.refresh_secret = writing  # type: ignore[method-assign]
        with pytest.raises(psycopg.OperationalError):
            launcher.observe(call("ITEM-1", "fixing", 3))
        assert len(y.fake.minted()) == minted + 2  # the refresh's token and the review's
        assert y.w.cluster.names("job") == [job_name(TENANT, "ITEM-1", 4)]
        review = y.token_of(4)
        assert all(refused(token, y) == 401 for token in y.fake.minted() if token != review)
        assert y.port.find_pull(Token(review, "", {}), REPO, BRANCH) is None  # live


def test_a_token_an_in_flight_refresh_publishes_after_the_review_read_the_secret_is_revoked_before_the_review_job_is_made() -> (  # noqa: E501
    None
):
    """a push or API call with the token of an earlier stay's Job is refused by GitHub once a
    later dispatch of the item is launched, and the later Job is created only after that
    revocation: when the refresh's locks are lost after it found the stay held (a PostgreSQL
    restart or failover), and its token reaches the fix's secret after the review's launch read
    that secret, the token is revoked at GitHub before the review's Job is made"""
    with yard() as y:
        launcher, other = y.launcher(), y.launcher()  # `other`: another process's launcher
        y.dispatch(launcher, "fixing", 3)
        y.w.now += y.w.config.token_age
        read, written, made = threading.Event(), threading.Event(), threading.Event()
        later: list[threading.Thread] = []
        live_at_create: list[list[str]] = []

        def at_revoke(seen: object) -> None:
            # The review's sweep has read the fix's secret: the refresh's write lands now.
            revoking = getattr(seen, "operation", "") == "apps/revoke-installation-access-token"
            if revoking and not read.is_set():
                read.set()
                written.wait(timeout=30)

        creating = other._jobs.launch

        def create(job: Mapping[str, Any], **kwargs: Any) -> bool:
            live_at_create.append([t for t in y.fake.minted() if refused(t, y) == 0])
            made.set()
            return creating(job, **kwargs)

        other._jobs.launch = create  # type: ignore[method-assign]
        jobs = launcher._jobs
        write = jobs.refresh_secret

        def asked() -> None:
            made.wait(timeout=30)

        def writing(name: str, token: str, stamp: str) -> bool:
            # Found held: then the hold's connection, and with it every lock, is lost; the item
            # moves on and the review is launched by another process while the token is written.
            y.stays.drop()
            # The refresh asks its hold again only once the review's Job is being made.
            y.stays.asking = asked
            y.stays.open["ITEM-1"] = 4
            review = call("ITEM-1", "reviewing", 4, limit_seconds=1800.0)
            later.append(threading.Thread(target=other.launch, args=(review,)))
            later[0].start()
            read.wait(timeout=30)
            try:
                return write(name, token, stamp)
            finally:
                written.set()

        jobs.refresh_secret = writing  # type: ignore[method-assign]
        y.fake.arriving = at_revoke
        with pytest.raises(psycopg.OperationalError):
            launcher.observe(call("ITEM-1", "fixing", 3))
        later[0].join(timeout=30)
        y.fake.arriving = None
        assert not later[0].is_alive()
        assert y.w.cluster.names("job") == [job_name(TENANT, "ITEM-1", 4)]
        # When the review's Job was made, no token the fix's pod was ever given was live.
        assert live_at_create == [[]]
        review = y.token_of(4)
        assert all(refused(token, y) == 401 for token in y.fake.minted() if token != review)


def test_a_refresh_whose_write_reply_is_lost_leaves_the_open_stays_pod_a_live_token() -> None:
    """refreshing the token of a Job of a closed stay mints nothing, and an open stay's Job is
    not left with a revoked token: a refresh whose write landed but whose reply was lost reads
    the secret back, and the pod's token is the live one its secret says is fresh"""
    with yard() as y:
        launcher = y.launcher()
        y.dispatch(launcher, "fixing", 3)
        y.w.now += y.w.config.token_age
        jobs = launcher._jobs
        write = jobs.refresh_secret

        def lost(name: str, token: str, stamp: str) -> bool:
            write(name, token, stamp)
            raise ConnectionResetError("the reply was lost")

        jobs.refresh_secret = lost  # type: ignore[method-assign]
        with contextlib.suppress(ConnectionResetError):
            launcher.observe(call("ITEM-1", "fixing", 3))
        jobs.refresh_secret = write  # type: ignore[method-assign]
        launcher.observe(call("ITEM-1", "fixing", 3))  # the next poll
        held = y.token_of(3)
        assert refused(held, y) == 0  # the pod pushes with a live token


def test_a_late_owner_call_of_a_closed_stay_makes_no_job_and_mints_no_token() -> None:
    """a push or API call with the token of an earlier stay's Job is refused by GitHub once a
    later dispatch of the item is launched: an owner call of the earlier dispatch that outlived
    its step, launching after the later one, makes no Job and mints no token"""
    with yard() as y:
        launcher = y.launcher()
        y.dispatch(launcher, "fixing", 3)
        y.dispatch(launcher, "reviewing", 4, limit_seconds=1800.0)
        minted = len(y.fake.minted())
        assert launcher.launch(call("ITEM-1", "fixing", 3)) is None  # the stale call
        assert y.w.cluster.names("job") == [job_name(TENANT, "ITEM-1", 4)]
        assert len(y.fake.minted()) == minted


def test_a_refresh_in_flight_finishes_before_a_later_launch_sweeps_and_its_token_is_refused() -> (
    None
):
    """a push or API call with the token of an earlier stay's Job is refused by GitHub once a
    later dispatch of the item is launched: a refresh that read the stay open while the later
    launch begins is written before that launch reads the Job's tokens, so it is revoked too"""
    with yard() as y:
        launcher = y.launcher()
        y.dispatch(launcher, "fixing", 3)
        y.w.now += y.w.config.token_age
        later: list[threading.Thread] = []

        def at_mint(seen: object) -> None:
            # The kernel moves the item on and launches the review while the refresh mints.
            if getattr(seen, "operation", "") == MINT and not later:
                y.stays.open["ITEM-1"] = 4
                review = call("ITEM-1", "reviewing", 4, limit_seconds=1800.0)
                later.append(threading.Thread(target=launcher.launch, args=(review,)))
                later[0].start()

        y.fake.arriving = at_mint
        assert launcher.observe(call("ITEM-1", "fixing", 3)) is None
        y.fake.arriving = None
        later[0].join(timeout=30)
        assert not later[0].is_alive()
        assert y.w.cluster.names("job") == [job_name(TENANT, "ITEM-1", 4)]
        review = y.token_of(4)
        assert all(refused(token, y) == 401 for token in y.fake.minted() if token != review)
        assert y.port.find_pull(Token(review, "", {}), REPO, BRANCH) is None  # live


def test_every_token_a_long_job_was_given_is_revoked_however_many_refreshes() -> None:
    """a push or API call with the token of an earlier stay's Job is refused by GitHub once a
    later dispatch of the item is launched, every token of the Job included"""
    with yard() as y:
        launcher = y.launcher()
        y.dispatch(launcher, "fixing", 3)
        for _ in range(12):
            y.w.now += y.w.config.token_age
            assert launcher.observe(call("ITEM-1", "fixing", 3)) is None
        given = y.fake.minted()
        assert len(given) == 13
        y.dispatch(launcher, "reviewing", 4, limit_seconds=1800.0)
        assert all(refused(token, y) == 401 for token in given)


@requires_postgres
def test_the_kernels_item_lock_holds_a_second_launcher_of_the_item_until_the_first_is_done() -> (
    None
):
    """a push or API call with the token of an earlier stay's Job is refused by GitHub once a
    later dispatch of the item is launched: the lane's launchers, in any process, hold the
    item's lock (`Items.serial`) one at a time, so no refresh lands inside a later sweep"""
    first, second = (Items(lambda: psycopg.connect("", autocommit=True)) for _ in range(2))
    entered = threading.Event()

    def other() -> None:
        with second.serial(TENANT, "ITEM-1"):
            entered.set()

    with first.serial(TENANT, "ITEM-1"):
        waiting = threading.Thread(target=other)
        waiting.start()
        assert not entered.wait(0.5)  # held off while the first holds the item's lock
        with second.serial(TENANT, "ITEM-2"):
            pass  # another item's lock is not held
    waiting.join(timeout=10)
    assert entered.is_set()


@pytest.fixture
def connect() -> Iterator[Connect]:
    yield from database()


@requires_postgres
def test_the_kernel_moves_an_item_only_once_a_refresh_holding_its_stay_open_is_done(
    connect: Connect,
) -> None:
    """refreshing the token of a Job of a closed stay mints nothing: the refresh holds the stay
    open in the kernel's records (`Items.holding_open`, the item's row), so the workflow's move
    of the item out of the stay waits until the new token is written, and a stay that has
    closed is not open to a later refresh"""
    admitted(connect, {LANE.name: LANE}, "R", lane=LANE.name)
    enter(connect, "R", "admitted")
    fixing = enter(connect, "R", "fixing")
    items = Items(connect)
    moved = threading.Event()

    def move() -> None:
        enter(connect, "R", "reviewing")  # the workflow's record step: the stay closes
        moved.set()

    with items.holding_open(WS, "R", fixing) as open_:
        assert open_
        moving = threading.Thread(target=move)
        moving.start()
        assert not moved.wait(0.5)  # held off while the refresh holds the stay open
        assert items.stay_open(WS, "R", fixing)
    moving.join(timeout=10)
    assert moved.is_set() and not items.stay_open(WS, "R", fixing)
    with items.holding_open(WS, "R", fixing) as open_:
        assert not open_


@requires_postgres
def test_a_hold_whose_connection_is_lost_says_so_when_asked_again(connect: Connect) -> None:
    """a push or API call with the token of an earlier stay's Job is refused by GitHub once a
    later dispatch of the item is launched: a refresh's hold on the stay (`Items.holding_open`)
    whose connection PostgreSQL drops, and with it the row's lock, fails when asked again, so
    the refresh revokes its token rather than leave it live outside a later launch's sweep"""
    admitted(connect, {LANE.name: LANE}, "R", lane=LANE.name)
    enter(connect, "R", "admitted")
    fixing = enter(connect, "R", "fixing")
    items = Items(connect)
    with pytest.raises(psycopg.OperationalError), items.holding_open(WS, "R", fixing) as hold:
        assert hold and hold.still()
        pid = hold._conn.info.backend_pid
        with connect() as admin:
            admin.execute("SELECT pg_terminate_backend(%s)", (pid,))
        enter(connect, "R", "reviewing")  # the row's lock went with the connection
        hold.still()
