"""The release queue's process: the engine worker of the release workflow, and the watcher that
tells each product's workflow about merges (SORTYARD-245, SY-DEC-020).

    sortyard-release queue [--once]

At start it starts each configured product's release workflow (`sortyard-release-<product>`;
one that is already running is left as it is). Then, every interval, the watcher reads the head
of each product's branch and signals it to that product's workflow when it differs from the
last head it signalled. It remembers only that last head, in memory: after a restart it signals
the head once more, and the workflow does not release a commit twice. Merges between two reads
are not lost: a release walks the commits back from its candidate (see `queue.py`).

Like the red-main observer (SY-DEC-014), it sits outside the counted kernel packages and does
not touch an item: the kernel imports nothing of it, and it reaches the kernel's engine only
through `sortyard.engine`, on its own task queue (`sortyard-release`).

Configuration, from the environment. A required setting that is missing exits with status 2 and
names it. Not deployed by the chart yet (a follow-up of SORTYARD-245).

  SORTYARD_ENGINE_TARGET            required  host:port of the workflow engine
  SORTYARD_ENGINE_NAMESPACE                   (default "default")
  SORTYARD_RELEASE_PRODUCTS         required  shipped product names (products/*.toml), or
                                              paths of product files, separated by commas
  SORTYARD_GITHUB_APP_ID            required  the GitHub App
  SORTYARD_GITHUB_APP_KEY_FILE      required  path of the App's private key (PEM)
  SORTYARD_GITHUB_API_URL                     (default https://api.github.com)
  SORTYARD_RELEASE_INTERVAL_SECONDS           seconds between reads of the heads (default 30)
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import pathlib
import signal
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from sortyard.engine import Engine, EngineUnavailable, Registry, WorkflowNotFound
from sortyard.lane.github import GitHubError
from sortyard.release import config as configs
from sortyard.release.config import Product
from sortyard.release.github import HttpReleaseGitHub, ReleaseGitHub
from sortyard.release.queue import (
    MERGE_SIGNAL,
    RELEASE_WORKFLOW,
    TASK_QUEUE,
    register,
    start_arg,
    workflow_id,
)

log = logging.getLogger("sortyard.release")

REQUIRED = (
    "SORTYARD_ENGINE_TARGET",
    "SORTYARD_RELEASE_PRODUCTS",
    "SORTYARD_GITHUB_APP_ID",
    "SORTYARD_GITHUB_APP_KEY_FILE",
)


def log_release(release: dict[str, Any]) -> None:
    """The recorder of the service: one JSON line per release in the log. The release is also
    in the engine's history, as the input of its record step."""
    log.info("release %s", json.dumps(release, sort_keys=True))


async def start(engine: Engine, products: Sequence[Product]) -> None:
    """Start each product's release workflow; one already started is left as it is."""
    for product in products:
        try:
            await engine.start(RELEASE_WORKFLOW, workflow_id(product.product), start_arg(product))
        except ValueError:
            log.info("the release workflow of %s is already started", product.product)


@dataclass
class Watcher:
    """Reads each product's branch head and signals a new one to the product's workflow."""

    github: ReleaseGitHub
    engine: Engine
    products: Sequence[Product]
    signalled: dict[str, str] = field(default_factory=dict)  # by product: the last head

    async def run_once(self) -> dict[str, str]:
        """One pass: by product, the head signalled in it."""
        sent: dict[str, str] = {}
        for product in self.products:
            try:
                head = await asyncio.to_thread(self.github.head, product.repository, product.branch)
            except GitHubError as error:
                log.warning("head of %s not read: %s", product.product, error)
                continue
            if self.signalled.get(product.product) == head:
                continue
            try:
                await self.engine.signal(workflow_id(product.product), MERGE_SIGNAL, {"sha": head})
            except (EngineUnavailable, WorkflowNotFound) as error:
                log.warning("merge %s of %s not signalled: %s", head, product.product, error)
                continue
            self.signalled[product.product] = head
            sent[product.product] = head
        return sent


def products_from(text: str) -> list[Product]:
    found = []
    for entry in filter(None, (each.strip() for each in text.split(","))):
        path = pathlib.Path(entry)
        found.append(configs.load_file(path) if path.suffix == ".toml" else configs.load(entry))
    names = [product.product for product in found]
    if not found or len(set(names)) != len(names):
        raise configs.ConfigError(f"products are named once each, at least one: {names}")
    return found


@dataclass(frozen=True)
class Settings:
    target: str
    namespace: str
    products: list[Product]
    github: HttpReleaseGitHub
    interval: float


def settings(env: Mapping[str, str]) -> Settings:
    """The settings from the environment; `ValueError` names what is wrong."""
    missing = [name for name in REQUIRED if not env.get(name)]
    if missing:
        raise ValueError(f"required settings missing: {', '.join(missing)}")
    github = HttpReleaseGitHub(
        env["SORTYARD_GITHUB_APP_ID"],
        pathlib.Path(env["SORTYARD_GITHUB_APP_KEY_FILE"]).read_bytes(),
        base_url=env.get("SORTYARD_GITHUB_API_URL") or "https://api.github.com",
    )
    return Settings(
        env["SORTYARD_ENGINE_TARGET"],
        env.get("SORTYARD_ENGINE_NAMESPACE") or "default",
        products_from(env["SORTYARD_RELEASE_PRODUCTS"]),
        github,
        float(env.get("SORTYARD_RELEASE_INTERVAL_SECONDS") or 30),
    )


async def serve(chosen: Settings, once: bool) -> None:
    engine = await Engine.connect(chosen.target, namespace=chosen.namespace, task_queue=TASK_QUEUE)
    registry = Registry()
    register(registry, chosen.github, log_release)
    await start(engine, chosen.products)
    watcher = Watcher(chosen.github, engine, chosen.products)
    if once:
        await watcher.run_once()
        return
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)
    worker = asyncio.create_task(engine.run_worker(registry))
    try:
        while not stop.is_set():
            await watcher.run_once()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), chosen.interval)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="sortyard-release queue", description=(__doc__ or "").split("\n")[0]
    )
    parser.add_argument("--once", action="store_true", help="start, signal once and exit")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    try:
        chosen = settings(os.environ)
    except (ValueError, OSError) as error:
        print(f"sortyard-release queue: {error}", file=sys.stderr)
        return 2
    try:
        asyncio.run(serve(chosen, args.once))
    except EngineUnavailable as error:
        print(f"sortyard-release queue: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
