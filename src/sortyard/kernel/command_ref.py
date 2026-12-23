"""The commit a command item's ref names, found at its admission (sy-command-runs).

The API holds no GitHub credential, and the kernel service does: admission asks the kernel
through the engine, with one short workflow of its own, and answers only once it is told. The
item then runs that commit, wherever the branch moves to. A kernel that does not answer in time
is an error, never a commit guessed or left for later.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from sortyard.engine import Context, Engine, EngineUnavailable, LimitPassed, Registry, StepFailed

WORKFLOW, STEP = "sortyard.command.ref", "sortyard.command.ref.read"
#: One read's time, and all of them together: under what the API waits for the engine.
READ_TIMEOUT, LIMIT, ATTEMPTS = timedelta(seconds=6), timedelta(seconds=8), 3

#: The commit a ref (a branch, or a full commit id) names in a repository; None: it names none.
Resolve = Callable[[str, str], str | None]


async def _workflow(ctx: Context, arg: Any) -> dict[str, Any]:
    try:
        return {"commit": await ctx.step(STEP, arg, limit=LIMIT)}
    except (StepFailed, LimitPassed):  # the step's own words stay in the engine's history
        return {"unread": True}


def register(registry: Registry, resolve: Resolve) -> None:
    """Put the workflow and its one step on the kernel's worker."""

    def read(arg: Any) -> str | None:
        return resolve(str(arg["repository"]), str(arg["ref"]))

    registry.step(STEP, timeout=READ_TIMEOUT, max_attempts=ATTEMPTS)(read)
    registry.workflow(WORKFLOW)(_workflow)


async def ask(engine: Engine, repository: str, ref: str) -> str | None:
    """The commit `ref` names in `repository` now, as the kernel reads it; None when it names
    none. `EngineUnavailable` when it could not be read."""
    identifier = f"command-ref/{uuid.uuid4().hex}"
    await engine.start(WORKFLOW, identifier, {"repository": repository, "ref": ref})
    found = await engine.result(identifier)
    if "commit" not in found:
        raise EngineUnavailable("the kernel could not read the repository")
    return None if found["commit"] is None else str(found["commit"])
