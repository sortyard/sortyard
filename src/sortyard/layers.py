"""The layer stack: which layers a Job's context is composed from, in order, and which it may write.

(docs/decisions/layered-persistence.md, build step 1; sy-layered-persistence.) A stack is a TOML
text, `version = 1` and an ordered `[[layer]]` list, each with a `name`, a `source` (where the
layer comes from) and `writable`, and optionally the Job `modes` it is mounted for (absent: every
mode). It is a definitions-registry kind (`layer-stack`, `sortyard.definitions`): adopted per
workspace or project, pinned per item at admission, and the image's own stack
(src/sortyard/layer_stack.toml) is the default, loaded through the same check.

R10 holds here: the check is the one place that keeps layers 1-5 (org, project-agent, job-class,
workflow-phase, item) read-only to the agent. A stack is refused unless exactly repo and scratch
are writable, both are present, and every layer is known, named once and in the design's order.
"""

from __future__ import annotations

import pathlib
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

#: The layers a stack may name, lowest first: the design's order.
ORDER = ("org", "project-agent", "job-class", "workflow-phase", "item", "repo", "scratch")
#: The layers the agent may write, and every stack must hold.
WRITABLE = ("repo", "scratch")
#: The Job modes a layer may be mounted for (`sortyard.lane.worker`'s modes).
JOB_MODES = ("build", "fix", "review", "spec", "design", "design-review")
#: The stack format's version.
VERSION = 1
#: The image's stack.
IMAGE = pathlib.Path(__file__).with_name("layer_stack.toml")

_KEYS = {"name", "source", "writable", "modes"}


@dataclass(frozen=True)
class Layer:
    """One layer a Job gets: its name, where it comes from, and whether the agent may write it."""

    name: str
    source: str
    writable: bool


@dataclass(frozen=True)
class StackLayer:
    """One layer of a checked stack: a `Layer` and the modes it is mounted for (None: all)."""

    name: str
    source: str
    writable: bool
    modes: tuple[str, ...] | None = None


@dataclass(frozen=True)
class Stack:
    version: int
    layers: tuple[StackLayer, ...]


class StackError(ValueError):
    """The text is not a valid layer stack; `reasons` names every broken rule, by layer."""

    def __init__(self, reasons: list[str]) -> None:
        super().__init__("; ".join(reasons))
        self.reasons = reasons


def errors(text: str) -> list[str]:
    """Every broken rule of `text` as a layer stack (empty when it is valid)."""
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        return [f"not valid TOML: {error}"]
    found: list[str] = []
    odd = sorted(set(raw) - {"version", "layer"})
    if odd:
        found.append(f"unknown keys {odd}: a stack holds version and [[layer]]")
    version = raw.get("version")
    if type(version) is not int or version != VERSION:
        found.append(f"version: a stack states version = {VERSION}, not {version!r}")
    layers = raw.get("layer")
    if not isinstance(layers, list) or not layers:
        # No layer list at all: still name what is missing (repo and scratch), below.
        found.append("layer: a stack lists its layers as [[layer]] tables, lowest first")
        layers = []
    names: list[str] = []
    for index, layer in enumerate(layers):
        if not isinstance(layer, Mapping):
            found.append(f"layer {index + 1}: a layer is a table")
            continue
        name = layer.get("name")
        label = f"layer {name!r}" if isinstance(name, str) else f"layer {index + 1}"
        if name not in ORDER:
            found.append(f"{label}: unknown layer; a layer is one of {list(ORDER)}")
        elif name in names:
            found.append(f"{label}: named twice; each layer appears at most once")
        else:
            later = [n for n in names if ORDER.index(n) > ORDER.index(name)]
            if later:
                found.append(
                    f"{label}: out of order, after {later[-1]!r}; layers go in the order "
                    f"{list(ORDER)}"
                )
            names.append(name)
        extra = sorted(set(layer) - _KEYS)
        if extra:
            found.append(f"{label}: unknown keys {extra}")
        source = layer.get("source")
        if not isinstance(source, str) or not source.strip():
            found.append(f"{label}: source is a non-empty string naming where the layer comes from")
        writable = layer.get("writable")
        if not isinstance(writable, bool):
            found.append(f"{label}: writable is true or false")
        elif name in ORDER and writable != (name in WRITABLE):
            found.append(
                f"{label}: must be writable (the agent's workspace and scratch)"
                if name in WRITABLE
                else f"{label}: must be read-only; only {list(WRITABLE)} are writable to the "
                "agent (R10)"
            )
        if "modes" in layer:
            modes = layer["modes"]
            # An empty list mounts the layer for no mode; a repeated mode changes nothing.
            if not isinstance(modes, list) or any(m not in JOB_MODES for m in modes):
                found.append(
                    f"{label}: modes is a list of Job modes, each one of {list(JOB_MODES)}"
                )
    for name in WRITABLE:
        if name not in names:
            found.append(f"layer {name!r}: missing; every stack holds {list(WRITABLE)}")
    return found


def load(text: str) -> Stack:
    """The checked stack `text` holds; StackError naming every broken rule otherwise."""
    found = errors(text)
    if found:
        raise StackError(found)
    raw = tomllib.loads(text)
    return Stack(
        raw["version"],
        tuple(
            StackLayer(
                layer["name"],
                layer["source"],
                layer["writable"],
                tuple(layer["modes"]) if "modes" in layer else None,
            )
            for layer in raw["layer"]
        ),
    )


def image_text() -> str:
    return IMAGE.read_text()


def shipped() -> Stack:
    """The image's stack, through the same check as an adopted one."""
    return load(image_text())


def to_record(stack: Stack) -> dict[str, Any]:
    """The stack as a JSON-compatible record (its layers a list, so their order survives JSONB)."""
    return {
        "version": stack.version,
        "layers": [
            {
                "name": layer.name,
                "source": layer.source,
                "writable": layer.writable,
                **({"modes": list(layer.modes)} if layer.modes is not None else {}),
            }
            for layer in stack.layers
        ],
    }


def from_record(record: Mapping[str, Any]) -> Stack:
    layers: Sequence[Mapping[str, Any]] = record["layers"]
    return Stack(
        int(record["version"]),
        tuple(
            StackLayer(
                str(layer["name"]),
                str(layer["source"]),
                bool(layer["writable"]),
                tuple(layer["modes"]) if layer.get("modes") is not None else None,
            )
            for layer in layers
        ),
    )


def compose(record: Mapping[str, Any], mode: str) -> tuple[Layer, ...]:
    """The layers a Job of `mode` gets from a checked stack's record, lowest first: every layer
    whose modes include `mode` (or that has no modes key; an empty list includes it in none).
    Only repo and scratch are writable."""
    if mode not in JOB_MODES:
        raise ValueError(f"mode is one of {list(JOB_MODES)}")
    return tuple(
        Layer(layer.name, layer.source, layer.writable and layer.name in WRITABLE)
        for layer in from_record(record).layers
        if layer.modes is None or mode in layer.modes
    )
