# 8. RPC (job control and steering)

**Checked against:** sortyard `c8cd61d4` (2026-12-10). **State:** partial.

## What it owns

Controlling and steering work in flight: a person's answers at stops, and requests that
interrupt a stay. In the vision it also owns pausing, redirecting and adding context to a
running agent; none of that exists.

## Surface

- **API:**
  - `requestItemChange` (`POST …/items/{id}/requests`, admin and operator, 202):
    [`request_item_change`](../../../src/sortyard/api/handlers.py#L3046).
  - `amendItem` (`POST …/items/{id}/inputs`): queued items only, otherwise 409 `in_work`.
  - `getItem` shows the open `question: {cause, answers}`; `listProjectAsks` lists open
    questions ranked by how much work each holds up ([`kernel/asks.py`](../../../src/sortyard/kernel/asks.py)).
- **Signal:** `sortyard.item.input` ([`INPUT_SIGNAL`](../../../src/sortyard/kernel/item.py#L96)), payload
  `{"kind": "request", "request": {...}}`.
- **Records:** audit `create item_request`; an answer that brings inputs writes a new
  `item_input` version and an item `update` event (`answer` or `amend`).
- **Answers:** `continue`, `choose`, `direct`, `waive`, `defer`, `accept-out-of-scope`,
  `change-spec`, `re-scope`, `relink`, `restart`, `withdraw`, `wait`, `recheck`, `add-to-set`,
  `proceed`, each allowed per cause by the table ([`kernel/item_states.toml:438`](../../../src/sortyard/kernel/item_states.toml#L438)) and per role
  by the policy.

## How it works today

1. **Checks.** The answer must fit the question's cause (422 lists those that do) and the pinned
   policy must grant it to the caller's role (403) ([`answer_checked`](../../../src/sortyard/api/handlers.py#L3135)).
   Under the shipped default policy only an admin may close a grave finding; an adopted policy may grant it to an operator.
2. **Inputs first.** `change-spec`, `re-scope` and `relink` write the new spec, scope or links
   as an input version; the signal is sent after commit. An amended spec goes through the spec
   shape check only, not feasibility or the bounded-spec check.
3. **Findings carry forward** with the answer, so none is dropped (R9).
4. **Interrupts.** A request while the item works records `interrupted` and moves the item to a
   decision with cause `request`, between Jobs. A request is bound to the stay it answered and
   is dropped once the item has moved on.
5. **Recheck needs a new head** (#323): a `recheck` on the same failed head is `no-progress`.
6. **Withdraw** ends the item; Jobs are collected first and its pull request is closed with a
   comment ([`PullCloser`](../../../src/sortyard/lane/withdrawn.py#L105)).
7. **Open questions** go to operators first and to admins too after 2 hours. Nothing delivers
   them to a channel: people read them in the console or the API.

## Built versus vision

Built: answers at stops and interrupts between Jobs. Not built:

- **steering in flight** (add context to or redirect a running agent): design of record
  [`steering-in-flight.md`](../../decisions/steering-in-flight.md), SORTYARD-301;
- **pause** and a control channel per running Job;
- **routine stops answered by rule through the API** (the concierge rule set): design
  [`concierge-routine-stops.md`](../../decisions/concierge-routine-stops.md), SORTYARD-302;
- **notifications** of open questions (SY-DEC-042; SORTYARD-320 to 329).

**Not verified:** whether withdrawing an item stops a still-running Job at once; the code
revokes its tokens and holds the delete until results are collected.

## Doctrine

R9 (findings carried through answers; whole review results or a person), R7 (run and stay
listings never serve a stay's detail).

## Decisions and board

- SY-DEC-015, SY-DEC-019, SY-DEC-028 (roles), SY-DEC-034, SY-DEC-040 (I117 amend-in-place),
  SY-DEC-042, SY-DEC-043.
- Board: SORTYARD-281 (recheck, done), SORTYARD-301, SORTYARD-302, SORTYARD-320 to 329.
