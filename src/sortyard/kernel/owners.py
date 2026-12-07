"""What each owner can report: its manifest (SY-DEC-040, the I117 amendment; rules level 10).

An owner is code: how work is done and how its result is read. Its manifest is what a state
table may rely on: the outcomes it reports and the data keys each carries. From rules level 10
the loader checks a table against these: every outcome a state's `next` names is one its owner
reports, every outcome its owner reports is handled, and a `requires` reads only a key its
outcome carries.

Keys that are new input by their nature (P2): a finding, a check's failure output, a person's
direction, a re-run the CI provider was asked for, and a named need. A `head` or a fixer's
`replies` are new only when a transition's `requires` makes them so.
"""

from __future__ import annotations

from collections.abc import Mapping

#: Data keys an outcome carries that are new input whenever they are carried.
SELF_NEW = frozenset({"finding", "failure", "direction", "rerun", "need"})
#: Data keys a `requires = { new = "<key>" }` can make new.
MADE_NEW = frozenset({"head", "replies"})

Manifest = Mapping[str, tuple[str, ...]]

_CAPACITY = ("head", "until")
_UNRUNNABLE = ("reason",)

#: By owner, and for an owner that works in more than one mode, by the state that names the mode
#: (`sortyard.lane.worker.MODES`): outcome -> the data keys it carries.
MANIFESTS: Mapping[str, Manifest | Mapping[str, Manifest]] = {
    "scheduler": {"dispatched": ()},
    "capability-checker": {"ready": (), "gap": ("need",)},
    "executor": {
        "building": {
            "built": ("head",),
            "no-change": ("head",),
            "capacity": _CAPACITY,
            "unrunnable": _UNRUNNABLE,
        },
        "fixing": {
            "fixed": ("head",),
            "no-change": ("head",),
            "stuck": ("head", "reason"),
            "capacity": _CAPACITY,
            "unrunnable": _UNRUNNABLE,
        },
    },
    "ci-adapter": {
        "green": ("head", "checks"),
        "red": ("head", "failure", "finding"),
        "dependency-unavailable": ("need",),
    },
    "reviewer": {
        "reviewing": {
            "approved": ("head",),
            "findings": ("head", "finding"),
            "moved": ("head",),
            "capacity": _CAPACITY,
            "unrunnable": _UNRUNNABLE,
        },
    },
    "merge-adapter": {"merged": ("head",), "conflict": ("head", "failure"), "moved": ("head",)},
    "need": {"closed": ("need",), "operational": ("rerun",)},
    "person": {"answered": ("direction",)},
}
#: What a decision's answers carry: a direction, whatever the answer.
ANSWER = ("direction",)


def manifest(owner: str | None, state: str) -> Manifest | None:
    """The manifest of `owner` working in `state`, or None when the owner has none here (a
    decision, or an owner in a mode it does not work in)."""
    found = MANIFESTS.get(owner or "")
    if found is None:
        return None
    first = next(iter(found.values()), ())
    if isinstance(first, Mapping):  # by mode
        moded = found.get(state)
        return moded if isinstance(moded, Mapping) else None
    return found  # type: ignore[return-value]
