"""The start and end markers every worker container prints (sy-launch-path-hardening, R4).

Each step of `sortyard-worker` (clone, agent, push, witness, probe) prints, as its first line,
a start marker naming its step and a nonce of its own run, and, as its last line, an end marker
with the same step and nonce and the digest of the result it reported (its termination message,
"" when it reports none). A container's log is complete only when it holds its start marker and,
after it, its matching end marker: a stream that ends cleanly without one (cut short, or a
container killed before its end line) is never read as the whole stream. A log with no start
marker at all is of a worker from before the markers, read as before.
"""

from __future__ import annotations

import hashlib
import re

# The annotation of a Job whose containers print the markers (every Job this kernel makes): a
# container of such a Job whose log does not end with its end marker is never read as whole. A
# Job without it was made before the markers and is read as before.
ANNOTATION = "sortyard.dev/end-markers"

START = "sortyard-worker: start"
END = "sortyard-worker: end"

_START = re.compile(r"^sortyard-worker: start (?P<step>[a-z-]+) (?P<nonce>[0-9a-f]{16})$")
_END = re.compile(
    r"^sortyard-worker: end (?P<step>[a-z-]+) (?P<nonce>[0-9a-f]{16})"
    r" sha256=(?P<digest>[0-9a-f]{64})$"
)

# A Kubernetes log line, each led by the RFC 3339 time it was printed and a space.
_STAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\S+ ")


def digest(step: str, nonce: str, result: str) -> str:
    """The digest an end marker carries: of the step, its run's nonce and its result."""
    return hashlib.sha256(f"{step}\n{nonce}\n{result}".encode()).hexdigest()


def start_line(step: str, nonce: str) -> str:
    return f"{START} {step} {nonce}"


def end_line(step: str, nonce: str, result: str) -> str:
    return f"{END} {step} {nonce} sha256={digest(step, nonce, result)}"


def _lines(text: str) -> list[str]:
    return [_STAMP.sub("", line, count=1).rstrip("\r") for line in text.split("\n")]


def started(text: str) -> bool:
    """Whether the stream holds a worker's start marker (a worker from before them has none)."""
    return any(_START.match(line) for line in _lines(text))


def complete(text: str, result: str | None = None) -> bool:
    """Whether the stream `text` (a container's log, with or without Kubernetes' time stamps)
    ended whole: its last start marker is followed by the end marker of the same step and run,
    and nothing but blank lines after it; with `result`, the end marker's digest is that of the
    result the step reported. A stream without its end marker is never complete."""
    lines = _lines(text)
    begun = None
    for index, line in enumerate(lines):
        if found := _START.match(line):
            begun = (index, found["step"], found["nonce"])
    if begun is None:
        return False
    index, step, nonce = begun
    tail = [line for line in lines[index + 1 :] if line.strip()]
    if not tail or not (ended := _END.match(tail[-1])):
        return False
    if (ended["step"], ended["nonce"]) != (step, nonce):
        return False
    return result is None or ended["digest"] == digest(step, nonce, result)


def ended(text: str, step: str) -> bool:
    """Whether the stream `text` (a read of a container's log to its end) ends with an end
    marker of `step`: its last line that is not blank. A read that was cut by its byte cap does
    not reach the end, so its caller never asks this of one."""
    tail = [line for line in _lines(text) if line.strip()]
    found = _END.match(tail[-1]) if tail else None
    return found is not None and found["step"] == step


def closing(text: str, step: str) -> tuple[str, str] | None:
    """The nonce and digest of the end marker of `step` the stream `text` ends with (its last
    line that is not blank), or None: it ends with none."""
    tail = [line for line in _lines(text) if line.strip()]
    found = _END.match(tail[-1]) if tail else None
    if found is None or found["step"] != step:
        return None
    return found["nonce"], found["digest"]


def opened(text: str, step: str, nonce: str) -> bool:
    """Whether the stream `text` holds the start marker of `step`'s run `nonce`."""
    for line in _lines(text):
        found = _START.match(line)
        if found and (found["step"], found["nonce"]) == (step, nonce):
            return True
    return False


# Exit codes of a container killed by a signal (SIGKILL, SIGTERM): what Kubernetes' terminated
# state shows of one its Job's deadline killed.
KILLED = frozenset({137, 143})
