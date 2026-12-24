"""The commit a command item's ref names, found at its admission (sy-command-runs).

The API holds no GitHub credential, and the kernel service does: admission asks the kernel
through the engine, with one short workflow of its own, and answers only once it is told. The
item then runs that commit, wherever the branch moves to. A kernel that does not answer in time
is an error, never a commit guessed or left for later.

For a command that keeps its files (sy-command-runs-resume) the same question asks the kernel
that is running whether it can keep them, too: the API may be rolled out before the kernel is, and
a kernel from before kept volumes would run the command with none. Such a kernel answers with the
commit alone, which is not a yes.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sortyard.engine import Context, Engine, EngineUnavailable, LimitPassed, Registry, StepFailed

WORKFLOW, STEP = "sortyard.command.ref", "sortyard.command.ref.read"
#: One read's time, and all of them together: under what the API waits for the engine.
READ_TIMEOUT, LIMIT, ATTEMPTS = timedelta(seconds=6), timedelta(seconds=8), 3

#: The commit a ref (a branch, or a full commit id) names in a repository; None: it names none.
Resolve = Callable[[str, str], str | None]
#: Why this kernel cannot keep a command's files; "": it can.
Keeps = Callable[[], str]


@dataclass(frozen=True)
class Found:
    """What the kernel answered: the commit the ref names (None: it names none) and, when asked,
    why it cannot keep the command's files ("": it can; None: it did not say, so it cannot)."""

    commit: str | None
    keep: str | None = None


async def _workflow(ctx: Context, arg: Any) -> dict[str, Any]:
    try:
        return {"commit": await ctx.step(STEP, arg, limit=LIMIT)}
    except (StepFailed, LimitPassed):  # the step's own words stay in the engine's history
        return {"unread": True}


def register(registry: Registry, resolve: Resolve, keeps: Keeps | None = None) -> None:
    """Put the workflow and its one step on the kernel's worker."""

    def read(arg: Any) -> Any:
        commit = resolve(str(arg["repository"]), str(arg["ref"]))
        if arg.get("keep") and keeps is not None:
            return {"commit": commit, "keep": keeps()}
        return commit

    registry.step(STEP, timeout=READ_TIMEOUT, max_attempts=ATTEMPTS)(read)
    registry.workflow(WORKFLOW)(_workflow)


async def ask(engine: Engine, repository: str, ref: str, keep: bool = False) -> Found:
    """The commit `ref` names in `repository` now, as the kernel reads it, and with `keep`
    whether that kernel keeps a command's files. `EngineUnavailable` when it could not be read."""
    identifier = f"command-ref/{uuid.uuid4().hex}"
    asked = {"repository": repository, "ref": ref, **({"keep": True} if keep else {})}
    await engine.start(WORKFLOW, identifier, asked)
    found = await engine.result(identifier)
    if "commit" not in found:
        raise EngineUnavailable("the kernel could not read the repository")
    said, kept = found["commit"], None
    if isinstance(said, dict):
        said, kept = said["commit"], str(said["keep"])
    return Found(None if said is None else str(said), kept)
