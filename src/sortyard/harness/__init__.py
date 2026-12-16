"""The agent command contract: what `sortyard-worker agent` asks of the harness command it runs.

A harness is the command a brief names in `agent` (Claude Code or Codex through estate-agent,
worker/agent.py, or any other). `sortyard-worker` (src/sortyard/services/worker.py) runs it in
the clone with the brief text on standard input, and judges it by three things only, none of
which the command can reach once it runs (R10): its exit status, its attested answer (what its
own process wrote to standard output, never a file) and the stats file read once it and every
process it left are gone. This module names those terms; the worker takes them from here, and
`sortyard.harness.conformance` checks a harness command against them.

Exit statuses (text, as the sealed sentinel carries them):

- `DONE` (0): the work is done. A build or fix has its commits beyond where it started pushed
  (`built`/`fixed`), none is `no-change`; a review, spec or design answers on its last line.
- `FAILED` (1): the command failed; the result is failed and nothing is pushed.
- `USAGE` (2): the command was called wrongly (estate-agent's usage error); failed, nothing
  pushed.
- `CAPACITY` (75, EX_TEMPFAIL): the model account is out of capacity. The answer's last
  nonempty line must be the capacity line (below); the result is `capacity` at the head the
  agent started from, with the reset in UTC (none when unreadable), and nothing is pushed.
  Without the capacity line the result is failed.
- `LIMIT` (124, as timeout(1) gives): the command stopped at its limit by itself, or exited 124
  within the grace after SIGTERM. 124 vouches that its work is committed and its own credential
  check passed: a build or fix ending at its limit has its committed work pushed, and still
  reports a failed result naming the pushed head, so the next round starts from it (R5,
  SY-DEC-037). A command killed after its grace (any other exit once told to stop, or SIGKILL)
  is force-stopped: its work is not pushed and the result records it lost, and why (R5,
  *Current*).

Answer lines (the last nonempty line of the attested answer, one JSON object):

- capacity, on `CAPACITY`: `{"capacity":{"reset":"<ISO 8601 with offset>"}}`;
- a review's verdict: `{"verdict":"approve","checked":[...],"evidence":[...]}` or
  `{"verdict":"findings","findings":[{"key":"...","text":"..."}]}` (a verify round:
  `{"verdict":"verify","fixed":{...},"new":[...],"evidence":[...]}`);
- a fix that cannot go on: `{"outcome":"stuck","reason":"..."}`.

Stats: the command may write one JSON object to the file `SORTYARD_STATS_FILE` names. Only the
names in `STATS` holding whole numbers from 0 to `STAT_MAX` are kept; anything else is dropped.
The worker's own numbers (`duration_ms`, `agent_seconds`, `max_turns`, `max_tool_calls`) take
precedence over the command's.
"""

from __future__ import annotations

from sortyard.kernel.trace_ids import STAT_MAX, STATS

DONE = "0"
FAILED = "1"
USAGE = "2"
CAPACITY = "75"
LIMIT = "124"

STATUSES = {
    DONE: "done: commits beyond the start are pushed, none is no-change",
    FAILED: "failed: nothing is pushed",
    USAGE: "usage error: failed, nothing is pushed",
    CAPACITY: "out of capacity: the capacity line ends the answer; nothing is pushed",
    LIMIT: "stopped at its limit with its work committed and checked: pushed, still failed",
}
STATS_FILE_ENV = "SORTYARD_STATS_FILE"
CAPACITY_KEY, VERDICT_KEY, STUCK_OUTCOME = "capacity", "verdict", "stuck"

__all__ = [
    "CAPACITY",
    "CAPACITY_KEY",
    "DONE",
    "FAILED",
    "LIMIT",
    "STATS",
    "STATS_FILE_ENV",
    "STATUSES",
    "STAT_MAX",
    "STUCK_OUTCOME",
    "USAGE",
    "VERDICT_KEY",
]
