"""The release queue: one workflow per product takes merges on main and releases the newest
(HARNESS-V3 section 3.4 steps 1 and 2; SORTYARD-245; SY-DEC-018, SY-DEC-020).

The workflow (`RELEASE_WORKFLOW`, id `sortyard-release-<product>`, task queue
`sortyard-release`) runs on the kernel's engine (`sortyard.engine`) but is not the item
workflow: an item ends at merge, and nothing in the kernel starts, signals or waits on a
release. What a release learns of merges comes from GitHub: the watcher (`service.py`) reads the
head of the product's branch and signals it (`MERGE_SIGNAL`, `{"sha": ...}`).

The queue. Merges signalled while a release runs wait in the engine (a signal is kept until it
is read). When the release ends, the workflow takes every merge that arrived and releases the
newest (the last signalled); the others are superseded and are named in that release. A release
whose commit is already in an earlier release is not made again: such a commit is dropped from
the merges taken, and a newer one beside it is still released.

A release, in order:

1. **prepare**: walk the branch's first parents back from the candidate to the last release that
   succeeded (to the commit before the first release, before there is one; at most
   `walk-limit` commits). Every commit on the way is a merge, and its merged pull requests are
   the release's items. The commits not in any earlier release are the candidates it takes
   (the newest is its commit, the rest are superseded); the ones that were in a failed release
   since are carried. The walk runs on the commits, so a merge the watcher never saw is named.
   A walk that stops at `walk-limit` short of the last success fails the release as incomplete,
   before any dispatch: a release never names less than it carries.
2. **turn**: take the product's write turn. One workflow per product exists (its id), and it
   makes one release at a time; and before it dispatches, no run of the product's deploy
   workflow may be queued or in progress (SY-DEC-018: the handover, and canary applies under
   one concurrency group). Not free within `turn-limit-seconds`: the release fails.
3. **dispatch**: `workflow_dispatch` of the product's workflow on its `ref` with the inputs
   `stage` and `sha` (the candidate). It does not build: the dispatched stage does. One attempt,
   since a second dispatch would start a second run.
4. **await**: read the run until it completes, for at most `run-limit-seconds`, and read the
   image each site's job named. The release succeeded only when the run concluded `success`
   and every site of the product named exactly one image pinned by digest.
5. **record**: the release (commit, candidates, superseded, carried, items, run, images,
   outcome, reason, times) is handed to the recorder, and it is in the engine's history as that
   step's input.

A failed release (any step failed, a limit passed, the run did not succeed, an image is missing)
is recorded as failed and the workflow takes the next merge: nothing is retried and nothing
waits on a person. The workflow itself never fails.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from sortyard.engine import Context, LimitPassed, Registry, StepFailed
from sortyard.lane.github import GitHubError
from sortyard.release.config import Product
from sortyard.release.github import DIGEST_PINNED, ReleaseGitHub, Run

log = logging.getLogger("sortyard.release")

TASK_QUEUE = "sortyard-release"
RELEASE_WORKFLOW = "sortyard.release"
MERGE_SIGNAL = "sortyard.release.merge"
PREPARE_STEP = "sortyard.release.prepare"
TURN_STEP = "sortyard.release.turn"
DISPATCH_STEP = "sortyard.release.dispatch"
AWAIT_STEP = "sortyard.release.await"
RECORD_STEP = "sortyard.release.record"
SUCCEEDED, FAILED = "succeeded", "failed"
# How many released commits the workflow remembers, to know a merge it has released already.
REMEMBERED = 500
# The workflow's own bound on a step that bounds itself: the step's deadline, plus this.
MARGIN = timedelta(seconds=60)
# A step that waits keeps going this long at most on one attempt; the workflow's limit is what
# ends the wait. Long enough for any product's limit.
LONG_STEP = timedelta(hours=12)
SHA = 40

Recorder = Callable[[dict[str, Any]], None]


def workflow_id(product: str) -> str:
    """The release workflow of a product: one id, so one workflow, per product."""
    return f"sortyard-release-{product}"


def start_arg(product: Product) -> dict[str, Any]:
    return {"product": product.to_dict()}


def _empty() -> dict[str, Any]:
    return {"number": 0, "released": None, "good": None, "origin": None, "included": []}


def _when(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _shas(merges: list[Any]) -> list[str]:
    """The commits of merge signals, in arrival order; a payload that names none is dropped."""
    found = []
    for merge in merges:
        sha = merge.get("sha") if isinstance(merge, dict) else None
        if isinstance(sha, str) and len(sha) == SHA:
            found.append(sha)
    return found


async def release_workflow(ctx: Context, arg: Any) -> Any:
    product = Product.from_dict(arg["product"])
    state = {**_empty(), **(arg.get("state") or {})}
    while True:
        merges = ctx.drain_signals(MERGE_SIGNAL)
        if not merges:
            merges = [await ctx.wait_signal(MERGE_SIGNAL), *ctx.drain_signals(MERGE_SIGNAL)]
        queued = _shas(merges)
        # A commit released already (a head signalled again) is dropped, and only it: a newer
        # merge in the same batch is still released.
        fresh = [sha for sha in queued if sha not in state["included"]]
        if not fresh:
            continue
        record = await _release(ctx, product, state, fresh[-1], queued)
        included = [*state["included"], *record.get("candidates", [record["commit"]])]
        state = {
            "number": record["number"],
            "released": record["commit"],
            "good": record["commit"] if record["outcome"] == SUCCEEDED else state["good"],
            "origin": record.get("origin", state["origin"]),
            "included": included[-REMEMBERED:],
        }


async def _release(
    ctx: Context, product: Product, state: Mapping[str, Any], commit: str, queued: list[str]
) -> dict[str, Any]:
    config = product.to_dict()
    record: dict[str, Any] = {
        "product": product.product,
        "number": state["number"] + 1,
        "commit": commit,
        "queued": queued,
        "started_at": _when(ctx.now()),
        "run": None,
        "images": {},
    }
    outcome, reason = FAILED, ""
    try:
        record |= await ctx.step(
            PREPARE_STEP,
            {
                "product": config,
                "commit": commit,
                "released": state["released"],
                "good": state["good"],
                "origin": state["origin"],
            },
        )
        if record["truncated"]:
            # Fail closed: a release never names less than it carries, and a failed release
            # does not move the last success, so no item is lost from the records.
            reason = (
                f"incomplete: {product.walk_limit} commits back from {commit} the walk did not "
                f"reach the last release that succeeded ({record['since']}); the items of the "
                "commits before them are not recorded, so nothing is dispatched (raise "
                "walk-limit)"
            )
        else:
            turn = timedelta(seconds=product.turn_limit_seconds)
            free = await ctx.step(
                TURN_STEP,
                {"product": config, "until": _when(ctx.now() + turn)},
                limit=turn + MARGIN,
            )
            if free["busy"]:
                reason = (
                    f"no write turn within {turn}: runs of {product.workflow} still queued or in "
                    f"progress: {free['busy']}"
                )
            else:
                record["run"] = await ctx.step(DISPATCH_STEP, {"product": config, "commit": commit})
                limit = timedelta(seconds=product.run_limit_seconds)
                done = await ctx.step(
                    AWAIT_STEP,
                    {
                        "product": config,
                        "run": record["run"]["id"],
                        "until": _when(ctx.now() + limit),
                    },
                    limit=limit + MARGIN,
                )
                record["run"], record["images"] = done["run"], done["images"]
                outcome, reason = _judge(product, done, limit)
    except (StepFailed, LimitPassed) as error:
        reason = str(error)
    record |= {"outcome": outcome, "reason": reason, "ended_at": _when(ctx.now())}
    await ctx.step(RECORD_STEP, record)
    return record


def _judge(product: Product, done: Mapping[str, Any], limit: timedelta) -> tuple[str, str]:
    run = done["run"]
    if run["status"] != "completed":
        return FAILED, f"run {run['id']} did not finish within {limit} ({run['status']})"
    if run["conclusion"] != "success":
        return FAILED, f"run {run['id']} concluded {run['conclusion']}"
    images = done["images"]
    for site in product.sites:
        named = images.get(site, [])
        if len(named) != 1 or not DIGEST_PINNED.fullmatch(named[0]):
            return FAILED, (
                f"run {run['id']} succeeded but named {named or 'no image'} for site {site}: "
                "one image pinned by digest is required"
            )
    return SUCCEEDED, ""


def _until(text: str) -> float:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def register(
    registry: Registry,
    github: ReleaseGitHub,
    record: Recorder,
    *,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Put the release workflow and its steps on a worker's registry. `github` is the port;
    `record` gets every release when it ends and must persist it (it is retried until it
    returns)."""

    def prepare(arg: Mapping[str, Any]) -> dict[str, Any]:
        product = Product.from_dict(arg["product"])
        repository, commit = product.repository, arg["commit"]
        released, good, origin = arg["released"], arg["good"], arg["origin"]
        stop = good or origin
        chain: list[str] = []
        if released is None and stop is None:
            # The first release: only its own commit. The walk of every later one ends at the
            # commit before it.
            chain, origin, reached = [commit], github.first_parent(repository, commit), True
        else:
            sha: str | None = commit
            while sha is not None and sha != stop and len(chain) < product.walk_limit:
                chain.append(sha)
                sha = github.first_parent(repository, sha)
            reached = sha is None or sha == stop
        taken = chain[: chain.index(released)] if released in chain else chain
        merges = [{"sha": each, "pulls": list(github.pulls(repository, each))} for each in chain]
        return {
            "since": stop,
            "origin": origin,
            "truncated": not reached,
            "candidates": taken,
            "superseded": taken[1:],
            "carried": [each for each in chain if each not in taken],
            "merges": merges,
            "items": sorted({pull for merge in merges for pull in merge["pulls"]}),
        }

    def turn(arg: Mapping[str, Any]) -> dict[str, Any]:
        product = Product.from_dict(arg["product"])
        until = _until(arg["until"])
        while True:
            try:
                busy: list[int | str] = list(
                    github.unfinished_runs(product.repository, product.workflow)
                )
            except GitHubError as error:
                log.warning("turn of %s not read: %s", product.product, error)
                busy = ["unread"]  # unknown: not free
            # A read that returns after the deadline grants nothing: the turn was not free
            # within the limit.
            if clock() >= until:
                return {"busy": busy or ["the limit passed"]}
            if not busy:
                return {"busy": []}
            sleep(product.poll_seconds)

    def dispatch(arg: Mapping[str, Any]) -> dict[str, Any]:
        product = Product.from_dict(arg["product"])
        inputs = {"stage": product.stage, "sha": arg["commit"]}
        run = github.dispatch(product.repository, product.workflow, product.ref, inputs)
        return run.to_dict()

    def wait(arg: Mapping[str, Any]) -> dict[str, Any]:
        product = Product.from_dict(arg["product"])
        until = _until(arg["until"])
        run: Run | None = None
        while True:
            try:
                run = github.run(product.repository, int(arg["run"]))
            except GitHubError as error:
                log.warning("run %s of %s not read: %s", arg["run"], product.product, error)
            if (run is not None and run.finished) or clock() >= until:
                break
            sleep(product.poll_seconds)
        if run is None:
            raise GitHubError(0, "GET", f"run {arg['run']}", "never read")
        images = github.images(product.repository, run.id) if run.finished else {}
        return {"run": run.to_dict(), "images": images}

    def recorded(release: dict[str, Any]) -> None:
        record(release)

    registry.step(PREPARE_STEP, timeout=timedelta(minutes=10), max_attempts=5)(prepare)
    registry.step(TURN_STEP, timeout=LONG_STEP)(turn)
    registry.step(DISPATCH_STEP, timeout=timedelta(minutes=2), max_attempts=1)(dispatch)
    registry.step(AWAIT_STEP, timeout=LONG_STEP, max_attempts=5)(wait)
    registry.step(RECORD_STEP, timeout=timedelta(minutes=2))(recorded)
    registry.workflow(RELEASE_WORKFLOW)(release_workflow)
