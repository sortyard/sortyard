# Design: the concierge answers routine stops by rule (SORTYARD-302, `sy-concierge-routine-stops`)

- **Status:** design of record for review (design-first ticket; local-agent, I120).
- **Component:** PLATFORM-VISION #11, User interface — "Dashboard and concierge, acting only
  through the API." Today: "console design waits on requirements (I115); **concierge not built**."
  Ties to #8 (RPC — "person answers at stops (direct, continue, change-spec, withdraw)") and
  #13 (Policy and identity — "machine principal for automation built, not merged").
- **Source:** FIX-CHECKLIST Class 6 — "The concierge answers routine stops (recheck after fresh CI,
  continue after a known flake) through the API, by rule."
- **Problem evidence:** ANALYSIS-2026-12-09 Class 6 (8 RPC, 11 Concierge, 7 Memory): "too many
  decisions need a person" — about 38 hand actions in two days, "8 RPC, 11 Concierge". A stop that a
  rule could answer sits in `decision` until a human sends `requestItemChange`, so a person is the
  only thing standing between a dispatched check and a known-good next step.

## The one rule

**The concierge is a rules engine that answers exactly the enumerated routine stops — and no others
— through the same decision API a person uses (`requestItemChange`), acting as its own principal
with its own role so its answer is attributed and audited like anyone else's, and it escalates to a
person any stop not in its finite, named rule set.** There is one concierge rule set, a finite list,
not an open heuristic; it adds no new decision path and no privileged back door — it is "an ordinary
API client holding a role" (SY-DEC-036 (7)) that happens to answer only the cases the list names.

## What a routine stop is — a finite, named list (not an open heuristic)

A **routine stop** is a member of a closed, enumerated set. This pass names exactly two, each keyed
to a `(decision cause, answer)` pair that already exists in the shipped table
(`src/sortyard/kernel/item_states.toml:438-451`), so the concierge invents no new outcome:

| Name | The stop it answers | Observed-state key | The answer it gives |
|---|---|---|---|
| `recheck-after-fresh-CI` | a check failed on a head that has since been superseded by a **new head** (a later commit the worker read back); the item is at a `request`/`unrelated-failure` decision whose answer list offers `recheck` | a commit id that is NOT the head the last check failed on (`failed_on` / `recheck_of`, `item.py:666-667`) exists on the branch | `recheck` → the item re-enters `checking` (`item_states.toml:430`, `recheck = "checking"`) |
| `continue-after-known-flake` | a check failed with an output matching a **registered known-flake signature**, and the item is at an `unrelated-failure` decision whose answer list offers `continue` | the failed check's output matches a signature in the flake registry (new; below) | `continue` → `@asked`, back to the state the question interrupted (`item_states.toml:430`, `continue = "@asked"`) |

The set is exactly these two. It is **data, not a predicate**: the concierge holds a list of named
rules, each a `(cause, matcher, answer)` triple, and answers a stop only if the stop's cause is in
the list AND its matcher fires on observed state. There is no "and anything else that looks safe"
branch — that is the FIX-CHECKLIST Class-1 discipline ("Open-ended specs … a guard with no finite
list of cases … are refused") applied to the concierge's own rule set: an open-ended guard is
refused for the concierge exactly as it is refused for a spec. Adding a third routine stop is a new
named entry in a later version of the list, reviewed, never an on-the-fly judgement.

## How the concierge recognises a routine stop — on observed state, never self-report

The concierge reads the item's **open question** through the same path a person's console does
(`getItem` exposes the open question's cause and offered answers;
`src/sortyard/api/handlers.py:2838-2839` builds `{"cause": …, "answers": list(policies.offered(…))}`
from the pinned table). It matches on:

1. **The decision cause**, from the pinned table — not a label the worker wrote. The cause is the
   workflow's, derived from observed outcomes (`src/sortyard/kernel/item.py:636` — "getItem and
   requestItemChange read them from the pinned table").
2. **Observed head state** for `recheck-after-fresh-CI`: a real new commit exists on the branch,
   distinct from the head the last check failed on. The head is a commit id the worker **read back**
   (`item.py:404-407`: "A round's head is a commit id the worker read back (40 hex digits, or 64 in
   a sha256 repository) and no longer"; `HEAD = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")`,
   `item.py:407`), recorded in the item history (`item.py:1111-1120`). The concierge reads this, it
   does not accept a head "from a detail at the length it arrives with" — the same guard the kernel
   itself applies.
3. **A matched flake signature** for `continue-after-known-flake`: the failed check's output matches
   a signature in the flake registry. The match is against the **recorded check output**, the same
   evidence the kernel keeps on the item's history finding (`item.py:1121-1124`, the finding/output
   kept after a round), never against a worker's claim "this was flaky".

If no rule's cause-and-matcher pair fires, the stop is **not** a routine stop and the concierge does
nothing (it escalates — below). Recognition is a pure function of (pinned cause, recorded head,
recorded output); it never consults a self-report.

### The new piece: the known-flake signature registry

**There is no flake concept in the codebase today** (zero hits for "flake"/"flaky" in `src`, `spec`,
`console`). `continue-after-known-flake` therefore depends on a new, small, auditable artifact: a
**flake-signature registry** — a versioned list of signatures (a test id + an output-pattern), each
with the evidence that made it known-flaky and the principal that added it. Keyed on the recorded
check output, matching is observed-state. It is a **registry definition kind** in the sense of
SY-DEC-040 (pinned, versioned, changed only by an audited write), so "known-flake" is a reviewed
fact, not a judgement the concierge makes at answer time. The concierge never promotes a signature
itself; a signature enters the registry only through review (the same "promoted only through review"
discipline layered persistence uses for lessons). **This registry is the load-bearing new build in
this item**; `recheck-after-fresh-CI` reuses only machinery that already exists.

## The answer is the same decision outcome a person would give — attributed to the concierge principal

The concierge answers through **`requestItemChange`** (`handlers.py:3016`), the identical endpoint
a person uses — `POST /v1/workspaces/{workspace_id}/items/{item_id}/requests`, body
`{answer, reason}`. It supplies the same `answer` string a person would (`recheck` or `continue`)
and a `reason` naming the rule that fired and the observed state it fired on. The handler already:

- marks a `recheck` answer as held to a new head — `if answer == RECHECK: request[NEW_HEAD] = True`
  (`handlers.py:3033-3034`), so even the concierge's `recheck` is *enforced by the kernel* to be
  held to a new head (below);
- records **who asked, with the role the token carries** — `"by": {**req.actor, "role":
  req.principal.role}` (`handlers.py:3048`) — into the request the decision policy reads, "so the
  decision policy may grant by role";
- writes an **audit entry** whether or not the workflow grants the answer (`handlers.py:3071-3081`,
  "The request is an operator's act: it is in the audit log whether or not the workflow grants it").

The concierge acts as **its own principal**, never the owner. This is SY-DEC-028's model: an action
carries an `actor` and an `on_behalf_of`; a machine action is on behalf of a reserved principal, not
a person (`src/sortyard/api/store.py`: `SYSTEM_PRINCIPAL = {"kind": "system", "id": "system"}`;
`on_behalf_of` "Never empty", `spec/common.schema.json`). SY-DEC-036 (7) states it directly: "The
concierge is an ordinary API client holding a role: no back doors, no shared operator token. Its
actions are attributable to an acting identity and auditable like anyone else's." The `request`
event is explicitly "people and API clients, **the concierge included**" (DECISIONS.md:3540). So the
concierge gets its own service-account token with a role, its answer is attributed to that identity
in the Event ledger and AuditLog (`actor` + `on_behalf_of` + `acting_identity_id`,
`spec/event.schema.json`, `spec/audit-log.schema.json`), and nothing it does is attributable to the
owner.

**This is gated on the automation principal (`sy-automation-principal`, Class 6 / #13).** The
FIX-CHECKLIST records it as "built, not merged." Until that principal and its role exist and are
merged, the concierge has no own-principal identity to act as — so this design's identity leg is
**gated on `sy-automation-principal` landing**, and the concierge must not ship before it (shipping
it on an operator or owner token is exactly the back door SY-DEC-036 (7) forbids). Named honestly,
not assumed.

## Anything outside the finite set escalates to a person (R9-style)

If the stop's cause is not in the concierge's list, or the matcher does not fire on observed state,
the concierge **does not answer** — the stop stays a human decision, exactly as today. This is the
R9 analog ("No finding is dropped … the item goes to a person"): a stop the concierge cannot
classify is not silently left and is not guessed at — it is left for a person, which is the current
behaviour, so the concierge can only ever *remove* human stops it is certain of, never *add* risk.

Two kernel guards make "the concierge can only help" structural, not a promise:

- **The no-new-head guard already refuses a bad recheck.** A `recheck` with no new head is turned
  into a `no-progress` decision by the kernel itself: `if fails and head == recheck_of:` →
  `cause = NO_PROGRESS`, reason "no new head: a recheck was asked, but head {head} is the one the
  last check failed on" (`item.py:1134-1143`). So even if the concierge's head-match were wrong, a
  `recheck` on the old head goes to a decision, not into a wasted fix round — the kernel enforces
  the FIX-CHECKLIST line `sy-recheck-needs-new-input`. The concierge's recognition and the kernel's
  enforcement agree; the kernel is the backstop.
- **`always-person` causes can never be table-answered, and so never concierge-answered.** The
  table marks `no-progress` and `output-unavailable` as `always-person`
  (`item_states.toml:426`; `item.py:801`: `escalate = … or question["cause"] in
  rules.always_person[state.name]  # no policy`). The concierge's list contains neither, by
  construction, so the two causes most likely to hide a real problem are outside its reach by the
  kernel's own rule, not merely by the list's good manners.

## The API surface (no new endpoint)

The concierge adds **no new API**. Its whole surface is:

| Call | Endpoint | Use |
|---|---|---|
| read the open question | `getItem` → `{cause, answers}` (`handlers.py:2838-2839`) | recognise a stop's cause + offered answers from the pinned table |
| read the item's head/output history | `getItem` item record (`history`, `item.py:657`, `1111-1124`) | the observed new-head / check-output the matcher keys on |
| answer the stop | `requestItemChange` `POST …/items/{item_id}/requests` (`handlers.py:3016`) | send `{answer, reason}`, attributed to its own principal + role (`handlers.py:3048`) |
| (new) read/write the flake registry | a new registry-kind read; writes are review-gated, not the concierge's | match a known-flake signature |

The one genuinely new surface is the flake-signature registry read; everything else is the existing
person surface, used by a non-person principal.

## Doctrine review (design-first requires the review here)

- **One rule in one place:** the concierge is defined once as a rules engine over a finite named
  list, answering through the one existing decision API. It is not a per-case patch on the decision
  handler; each routine stop is a named entry in one list, and the review of a new entry is the
  review of the list. ✓
- **Advance only on observed state (INTENDED-USE):** every rule fires on observed state — a real new
  head the worker read back (`item.py:404-407`), or a check output matching a registered signature
  (`item.py:1121-1124`) — never on a worker's self-report that "this was flaky" or "a new head
  exists." Recognition is a pure function of pinned cause + recorded head + recorded output. ✓
- **R9 (no finding dropped):** a stop the concierge cannot classify is left for a person (the
  current behaviour), never dropped or guessed. The `always-person` causes (`no-progress`,
  `output-unavailable`) are outside the list by construction and unanswerable by any non-person per
  the kernel (`item.py:801`). ✓
- **Two-party audit / R2 analog (SY-DEC-028, SY-DEC-036 (7)):** the concierge's answer carries its
  own `actor` and `on_behalf_of` (its principal, never the owner), lands in the AuditLog and Event
  ledger like any request (`handlers.py:3071-3081`; `spec/event.schema.json`,
  `spec/audit-log.schema.json`), and is subject to the decision policy by role (`handlers.py:3048`).
  "No back doors, no shared operator token" (SY-DEC-036 (7)). ✓ (gated on `sy-automation-principal`)
- **Finite list of cases (FIX-CHECKLIST Class 1):** the rule set is a closed, enumerated list of two
  named stops; an open-ended guard is refused for the concierge exactly as it is refused for a spec.
  A third case is a reviewed new list entry, never an on-the-fly judgement. ✓

## What this pass builds vs. what remains (design-first honesty)

The agreed slice is this design + its review. The code slice it specifies, for follow-up build items
(after this design is agreed and `sy-automation-principal` is merged):

0. **Prerequisite (not this item):** `sy-automation-principal` (Class 6 / #13, "built, not merged")
   must land, giving the concierge an own-principal service-account identity and role. Until then the
   concierge cannot ship — there is no principal for it to act as without borrowing the owner's,
   which SY-DEC-036 (7) forbids.
1. **The flake-signature registry**: a versioned registry-kind (SY-DEC-040) of `(test id,
   output-pattern)` signatures, each with its evidence and the principal that added it; written only
   through review, read by the matcher. The one load-bearing new artifact.
2. **The concierge rules engine**: a finite list of `(cause, matcher, answer)` triples —
   `recheck-after-fresh-CI` (`unrelated-failure`/`request` + observed new head → `recheck`) and
   `continue-after-known-flake` (`unrelated-failure` + matched signature → `continue`) — reading
   `getItem` and answering `requestItemChange`, attributed to its own principal.
3. **The escalate-by-default path**: any stop whose cause is not in the list, or whose matcher does
   not fire, is left untouched for a person (no code change to the decision handler; the concierge
   simply does not act).
4. Tests, as user-flow acceptance failing on the base where no concierge exists: a `recheck`-offering
   stop with a real new head is answered `recheck` by the concierge principal and the audit names that
   principal; a `recheck`-offering stop with no new head is NOT answered (and the kernel's no-new-head
   guard holds if it ever were); a check output matching a registered signature is answered `continue`;
   a stop with any cause not in the list (including `no-progress`/`output-unavailable`) is left for a
   person; the concierge never answers on an owner token.

**Remaining / not in this pass (named, not silently dropped):**
- **Steering mid-flight** (add context to / redirect a running job) is the other Class 6 RPC line
  (#8), a separate item; the concierge answers *stops*, it does not steer running work.
- **The concierge's planning/answer quality** (how often its answers are later reversed) is scored
  the way the planner is (SY-DEC-036 (7), "specs reshaped, cancelled, or built with no change"), an
  evals concern (#16), not settled here.
- **Which role the concierge principal holds, and the decision-policy grant that lets that role give
  `recheck`/`continue`,** is the identity/policy work owned by `sy-automation-principal` + the
  decision policy (DECISIONS.md "who may give which is the decision policy's, by role",
  `item_states.toml:436`); this design requires it exist, it does not define the policy's contents.
- **Growing the list** beyond the two named stops is deliberately out of scope: a new routine stop
  is a reviewed new entry in a later list version, never admitted inside this pass.
