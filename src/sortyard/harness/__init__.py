"""The agent command contract: what `sortyard-worker agent` asks of the harness command it runs.

A harness is the command a brief names in `agent` (Claude Code or Codex through estate-agent,
worker/agent.py, or any other). `sortyard-worker` (src/sortyard/services/worker.py) runs it in
the clone with the brief text on standard input, and judges it by three things only, none of
which the command can reach once it runs (R10): its exit status, its attested answer (what its
own process wrote to standard output, never a file) and the stats file read once it and every
process it left are gone. This module names those terms; the worker takes them from here, and
`sortyard.harness.conformance` checks a harness command against them.

Exit statuses (text, as the sealed sentinel carries them):

- `DONE` (0): the work is done. For a build or fix, 0 vouches that the command's own
  credential check (estate-agent's guard) ran on the checkout's HEAD and passed before
  anything is pushed: the worker runs no check of its own yet (R5, *Current*). Its commits
  beyond where it started are then pushed (`built`/`fixed`) when Git accepts the update (else
  the result is failed and the remote is unchanged); with none, the result is `no-change`. A
  review, spec or design answers on its last line.
- `FAILED` (1): the command failed; the result is failed and nothing is pushed.
- `USAGE` (2): the command was called wrongly (estate-agent's usage error); failed, nothing
  pushed.
- `CAPACITY` (75, EX_TEMPFAIL): the model account is out of capacity. The answer's last
  nonempty line must be the capacity line (below); the result is `capacity` at the head the
  agent started from, with the reset in UTC (none when unreadable), and nothing is pushed.
  Without the capacity line the result is failed.
- `LIMIT` (124, as timeout(1) gives): the command stopped at its limit by itself, or exited 124
  within the grace after SIGTERM. 124 vouches that its work is committed and its own credential
  check passed: a build or fix ending at its limit is eligible to push its commits beyond where
  it started. Its result is failed all the same; it names the pushed head only when there was
  such a commit and Git accepted the update, so the next round starts from it (R5,
  SY-DEC-037). With nothing committed, or a push Git refused, nothing is pushed. A command
  killed after its grace (any other exit once told to stop, or SIGKILL) is force-stopped: its
  work is not pushed and the result records it lost, and why (R5, *Current*).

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
    DONE: "done, its own credential check passed: commits beyond the start are pushed if Git"
    " accepts them, none is no-change",
    FAILED: "failed: nothing is pushed",
    USAGE: "usage error: failed, nothing is pushed",
    CAPACITY: "out of capacity: the capacity line ends the answer; nothing is pushed",
    LIMIT: "stopped at its limit with its work committed and checked: commits beyond the start"
    " are eligible to push; failed, naming the head only when the push went through",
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

# Every variable a model agent reads a model credential from: the one list (R1). The estate
# agent (worker/agent.py) builds its own names from it (its Claude token, its Codex login, and
# every other one it drops before the agent starts), and the lane's source rule
# (sortyard.lane.worker `MODEL_NAMES`) leaves off every entry under one of these names, or that
# reads a Secret and key one of them is read from here, under any alias. Never copied.
MODEL_CREDENTIAL_ENV: tuple[str, ...] = (
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CODEX_AUTH_JSON",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "OPENAI_API_KEY",
    "CODEX_API_KEY",
    "CODEX_ACCESS_TOKEN",
)
