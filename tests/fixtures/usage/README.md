# Usage fixtures (SY-DEC-029 (6).4)

One file per output shape of an agent CLI, read by its usage parser in
`tests/test_usage_capture.py`, never a live call. `<agent>/` is the agent's name in the lane's
configuration (the entry point name in `sortyard.usage_parsers`).

These files were written by hand in the shapes the CLIs document for the versions in their
names (`claude -p --output-format json|stream-json`, Claude Code 2.1.331; `codex exec --json`,
codex-cli 0.172.0, and the earlier `token_count` event shape), not captured from a run: the
build had no credential to run one with. Replacing each with captured output (same name) is
the first follow-up; a CLI format change is a new fixture and a parser change.

- `claude/api-key-2.1.331.jsonl`: stream-json ending with the result object, a cost reported.
- `claude/subscription-2.1.331.json`: `--output-format json`, one result object.
- `claude/killed-2.1.331.jsonl`: stream-json cut before the result: no usage.
- `claude/unreadable-2.1.331.json`: a result object whose usage counts are not counts.
- `codex/exec-0.172.0.jsonl`: `turn.completed` events, two turns.
- `codex/token-count-earlier.jsonl`: the earlier event shape, a running `token_count` total.
- `codex/killed-0.172.0.jsonl`: cut before any turn completed: no usage.
