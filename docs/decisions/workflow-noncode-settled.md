# Design of record: the non-code workflow (`sy-workflow-noncode-v4`, settled)

Settles all 14 review rounds (`sy-workflow-noncode` 2, `-v2` 4, `-v4` 8). Checked against sortyard `2a30761`.

## The one rule

**An item whose spec says `"workflow": "noncode"` runs grant → `drafting` → `delivery-review` →
`delivered` on its pinned table. It reaches `delivered` only through `accepted`. The kernel emits
`accepted` after it commits the review's stamp on the exact deliverable and input version the
review was launched on, inside that stay's own row hold.**

Place: `states.noncode_stage_text` and its validator `states.noncode_route_errors`. Built as SY-DEC-045 and SY-DEC-046 were: the change table customised per project (I112).
`GUARDED`, the merged terminal and pinning are unchanged. Where the design workflow has a
mechanism, non-code copies it. The ad-hoc path stays light (I140): no branch, PR, CI or fix round,
and one revision round.

## 1. Table

`noncode_stage_text(text=None)` works like `design_stage_text`. It applies to the shipped table or
to `design_stage_text()`, and sends the scheduler's single grant to `drafting`:

| State | Owner (holds slot) | Limit, default | Outcomes |
|---|---|---|---|
| `drafting` | `author` | 30m, `{to="decision"}` | `drafted`→`delivery-review`; `change`→the grant's former target; `needs-direction`→decision; `capacity`→`waiting` |
| `delivery-review` | `delivery-reviewer` | 30m, `{to="decision"}` | `accepted`→`delivered`; `revise`→`drafting`; `unaccepted`, `needs-direction`→decision; `capacity`→`waiting` |
| `delivered` | terminal, `lifecycle="delivered"` | | |

The generated table also changes the shared states:
- `checking`, `checking-after-fix` and `merging` gain `unrunnable="decision"` (§4).
- The decision's `not-by-table.outcomes` gains `needs-direction` and `unaccepted`.
- The answers by cause become `needs-direction=[continue,withdraw,wait]` and
  `unaccepted=[continue,direct,withdraw,wait]`, merged by cause when composed. This copies
  `DESIGN_ANSWERS_BY_CAUSE`.
- `item.fix_state` sends `unaccepted` to the asked state's `revise` target, as it does `UNAGREED`.

**Retry once, then a person.** At the first limit the decision gives its one table answer, `resume`
(`@origin`), which is the retry. The same question again, after the same answer, gets `on-repeat`,
which escalates (`item.item_workflow`'s escalation rule). The engine's `table_answered` memory is per
item, so a later limit in the same phase goes straight to a person. That is stricter, never looser. (Departs from `designing`'s `retry=1`: the review asked for one retry.)

**Validator.** The table half runs in `definitions._table_errors` at adoption, which covers authored
tables. The full check, table plus pinned policy, runs in `pin_for` at admission, which also covers
`follow`. It requires:
1. Every queue grant enters a slot-holding `author` state (the `designs_risky` test).
2. That state's `drafted` enters a `delivery-reviewer` state directly, whose `accepted` enters a
   non-initial terminal with lifecycle `delivered`.
3. No state with lifecycle `delivered` is initial or non-terminal, and its only incoming edge
   anywhere is that `accepted`, checked across `next`, `default.to`, retry `then` and the answers.
4. Both phases' default is exactly `{to=<decision>}`. The decision's table default is `resume`, with
   `resume`→`@origin` and `on-repeat`=`escalate`→a person state that releases the slot.
5. `Policy.decide`, tried on each non-request question either phase can raise, answers none of them.

Admission also refuses a `decision_default` on a marked spec. Delivery-phase stops are therefore
answered only by the table once, then by a checked person request.

## 2. Admission and the marker

`admission.noncode_reasons(spec, table)` runs first in `check()` for a marked spec, whatever its
runner. It refuses with three reasons:
- `noncode-holds`, when `declared_holds` names a rule. The spec of record settles CASE 8 this way: a
  held non-code spec is refused at admission, not stopped in drafting (its OUT OF SCOPE excludes such
  a stop), and held work goes through the change or design workflow.
- `no-noncode-stage`, when the table fails the validator.
- `reserved-deliverable`, a copy of `reserved-design`.

`consistency_reasons` asks a marked spec for no CASE or OUT OF SCOPE entries; its bound is its
`artifact:<name>` acceptance. `declared_holds` skips `deliverable`, as it skips `design`.
`designs_risky` also holds when the grant's `author` state sends `change` to a `designer` state. An
unmarked risky change is therefore still designed, and under the shipped composition it still gets
`needs-local-agent`.

**One input-write rule.** `write_inputs` is the single writer behind `amendItem` and
`answer_inputs`. For a marked item it takes the item row `FOR UPDATE`, as `amend_item` already does,
and then makes two checks under that lock:
- It refuses to add or remove the marker (`noncode-marker-fixed`), so no poll ever meets a changed
  marker.
- It refuses any write while the item's current stay is `drafting` or `delivery-review`.

The ledger opens a stay by updating that same row, so an input write is either committed before a
delivery stay opens, and that stay's launch reads it, or it is refused.

## 3. Jobs

`lane/worker.py` gains the modes `draft` and `delivery-review`. They go in `MODES`, `READ_ONLY` and
`UNBOUND`, on the review's `CHOICE_STAGE`, and are wired into `layers.JOB_MODES` (via
`Launcher._project_agent`), `worker/agent.py`, `services/worker.py` and the chart. This is
SY-DEC-046 points 7–8.

`Launcher.author` mirrors `design` and `specify`. In two cases it answers without a Job:
- An unmarked item gets `change`, as `not-risky` does.
- A marked item whose latest deliverable carries neither an `accepted` nor a `revised` stamp gets
  `drafted`. This is the capacity return: the item goes back to review of the same draft. The round
  lives on the deliverable, as `design.round` does, so the revision is not spent.

At launch the Job records the item's latest input version on its choice annotation. This is the
same annotation that already keeps the provider and model, and `Launcher.chosen` reads it back.

**R1 for unbound modes.** Governing R1 already requires every Job's environment to be allow-listed. Today `manifest()` enforces that only on the path where a credential is chosen, so `UNBOUND` modes are not filtered. This build changes the enforcement in `manifest()` and ships it with this build, because the build adds two `UNBOUND` modes:
- Every `UNBOUND` mode is filtered through `may_pass`, with or without a chosen credential.
- The source detection recognises `CODEX_AUTH_JSON`, the configured Secret/key pairs, and aliases
  classified by the pair they resolve to.
- Exactly one binding is then added: the review provider template's binding for the chosen provider.
- If there is no such binding, or more than one, the stay ends `needs-direction` before any Job is
  created.

R1's text drops "only when a credential is chosen".

## 4. One route rule

`admission.noncode_owner_ok(spec, owner)` holds when a marked item may enter a state with that
owner. The allowed owners are the planner, scheduler, need, author, delivery-reviewer, decision
service and person. The rule is applied on both sides:

- **API.** `answer_checked`, which has the row, the pinned table and the question, resolves each
  answer's route (`@asked`, `@fix`, `@origin`) and refuses with 422 any answer that leads elsewhere:
  `restart`, `rebuild`, `recheck`, `choose`, `waive`, `defer` and `accept-out-of-scope`.
  `question_answers` (getItem) lists the same set.
- **Engine.** In `lane/runtime.build`, the `owners` and `looks` maps wrap `executor`, `reviewer`,
  `ci-adapter` and `merge-adapter`. For a marked item each one answers `unrunnable` before any side
  effect. This is the SY-DEC-045 `ASK_UNBUILT` guard, lifted to the single owner map, and it catches
  policy, default, `@asked`, `@origin` and continuation routes alike.

`unrunnable` goes to the decision, which resumes once and then escalates. `waiting-on-base` and its
`base_green` poll are entered only from `checking`'s `red-on-base`, which a guarded owner never
emits, so they are unreachable. Planning is unchanged, as for design-stage items.

## 5. Results: one commit boundary

`Launcher._noncode_stop` copies `_design_stop`, `_design_of_record` and `_approved`. It runs in
`observe`, under `Launcher._serial`, and reads the result first, outside any hold:
- an inline result from the message, as `detail.get("design")` is read;
- an overflow result through `_whole_spec(key="deliverable")`;
- a malformed message, or a result that cannot be recovered whole, goes to `needs-direction`: a person's decision, never the table default (R9; see section 6).

It then bounds, redacts and checks the result. A draft's artifact must equal `artifact:<name>`, and a
review must name the draft dispatch its brief carried.

`runtime.write_deliverable` is the single writer. It opens `Items.holding_open(t, i, dispatch)`, and
`Hold` gains a `conn` accessor so the write runs on the hold's own transaction:
1. If the `Hold` is false, the stay has closed: nothing is written and no outcome is given.
2. Otherwise `admission.delivered(conn, …)` appends only when the latest input version equals the
   version recorded at launch (§3). It writes the draft (with `round` and `dispatch`), the
   `accepted: <review dispatch>` stamp, or the `revised` stamp. An identical replay returns its
   version.
3. The commit releases the `FOR SHARE` lock.

No advisory key: `_serial` serialises this one writer. Both closure orders hold.
- If the write commits first, the ledger's update of the row waits on the `FOR SHARE`, as
  `holding_open`'s contract says.
- If the closure commits first, the `Hold` is false.

Input writes cannot land during the stay (§2). A replacement `relinked` append makes the result
stale, and a version conflict rolls back and is observed again as stale. Recovery runs before the
hold; refresh and log foreign keys take share-compatible locks.

**Stale result.** A stale result writes nothing and gives no outcome. At the limit the stay makes
one retry on the latest inputs, in the same slot. A second miss escalates, and the existing rules
give the slot back. This is `_design_of_record`'s stale route.

**Interrupted dispatch.** The workflow takes a request only in `inputs.next`, after the launch's
`OWNER_STEP` has returned. A same-dispatch resume (`resume = interrupted`) therefore never follows a
launch still in progress. While a stay is closed, `_observe` skips refreshing its token and revokes
only when the Job has ended; on resume it observes again and writes. A launch that outlives its step
fails that step. The next dispatch's launch then sweeps the half-made Job under `_serial`.

**Delivery.** The stamp commits, then `accepted` is emitted and `delivered` recorded. The item end
takes the existing non-merged terminal path: the ledger record, a read-only pull lookup that finds
nothing because nothing was pushed, and `collect_all` retried, escalating a refused delete as for
any item. Stops name their phase and pinned version (I112).

## 6. Evidence: R4, R7, R8, R9

- **R9.** Both modes print `FULL_MARKER` with every result. A result that is unreadable, malformed
  or over the bound goes to `needs-direction`.
- **R4, cap.** `JobLogs.keep` keeps a result-container `FULL_MARKER` line past `LOG_CAP`. A truncated
  log is not `done` until it is complete. `_kept_to` checks the result container even on a
  truncated log.
- **R4, end of stream.** `Jobs.logs` reports whether each container's read reached EOF.
  `_read_pod`, which `collect` and `final_read` share, marks a Job drained only at EOF; a read cut at
  `READ_CAP`, short, or failed stays pending.
- **R4, in-flight create.** `_launch` opens the dispatch's log with the expected Job name under
  `_serial`, before the create. `collect` does not end that log until the Job is listed and drained,
  or the launch recorded that it made none. `collect_all` takes `_serial`.
- **R4, never-started.** `release` writes a `Launcher._note` line before `delete_collected` when the
  stage has no precedence run (`record_worker_acts` skips those stages).
- **Late review.** Even on a guard miss after withdrawal, the whole result is in the kept rows before
  `Launcher.release` deletes the Job, because release still requires drained.
- **R7.** The reviewer's prose is protected evidence in the kept rows. `get_item_log` serves the
  `agent` and result lines of `draft` and `delivery-review` dispatches as a fixed withheld notice
  (`REVIEW_TEXT_OWNERS`: an author can repeat the reason its revision brief carries).
  The review's bounded reason sits on its stay's detail, as the design review's does, and no read
  serves it: `getItemFindings` lists the review as a delivery-review round that says there is a
  reason, not the reason (lead decision 2026-12-29). The spec carries only the disposition and
  dispatch references.
- **R8.** The second author gets the first deliverable, and the reason goes in `FINDINGS_AS_DATA`.

## 7. Tests, unchanged, remaining

The tests are the spec's CASES 1–14, plus three more:
- inline and overflow results, live and after deletion, including a late one past the cap;
- the adoption, version and effective-definition responses validated against OpenAPI with
  `noncode-stage` in `Definition.follow`;
- both modes launched through the normal kernel launch path, `services/kernel` through
  `compose_layers`.

Unchanged: the registry, `GUARDED`, merged-only `blocked_by`, planning, scheduler and slot
accounting, `Ledger.record`, and `Launcher.release` as the only deleter.

Remaining, shared and named: `Jobs._release` after a crash between finalizer removal and the delete.
A retry can read an ended Job whose pod has vanished as `unstarted`. That is one defect in the
release path every mode uses, so it is fixed there under the one-rule test, not inside this item.

## Findings → answer → mechanism

| Finding (round) | Answer | Mechanism |
|---|---|---|
| Review bound to its exact draft and input version, stamp before `accepted` (v1 r1–2, v2 r1) | Version recorded at launch; stamp committed under the hold | `Launcher.chosen`; `Items.holding_open`; `admission.designed` shape |
| Recorder returns a committed route (v2 r1) | Not needed: only `accepted` enters `delivered` | validator; `item_workflow` dispatch check |
| `delivered` lifecycle on `withdrawn`, initial or non-terminal states; real path (v2 r2, v4 r2, r3, r5, r7) | Validator rules 1–3 | `states.noncode_route_errors`; `definitions._table_errors`; `pin_for` |
| Retry once, then a person; `redispatch`; policy answers (v4 r1, r8, v2 r3) | `{to=decision}`, one `resume`, then `on-repeat` escalates; rules 4–5 | `item_workflow` escalation; `Policy.decide` |
| Restart, recheck and policy routes into code work (v1 r1–2, v4 r1, r3) | One predicate, API plus owner guard | `answer_checked`; `runtime.build` owners; `ASK_UNBUILT` |
| Marker added late; wait-poll bypass (v1 r1, v2 r2) | Marker fixed; `base_green` unreachable | `write_inputs` |
| In-flight input writer without a lock; grant-changing `relink`; live answers (v2 r1, v4 r2, r4) | `FOR UPDATE` plus a stay recheck in the one writer | `amend_item` pattern in `write_inputs` |
| Holds text; CLI, chart and composer (v1 r1, v4 r5) | `declared_holds` skips `deliverable`; modes wired | `admission.declared_holds`; `layers.compose_layers` |
| Risky change admission through drafting (v1 r2, v2 r1) | `designs_risky` follows `change` | `admission.designs_risky` |
| CASE 8 (v2 r4) | `noncode-holds` first, as the spec settles | `admission.check` |
| R1 for unbound modes (v1 r1, v2 r1–2, v4 r1, r5) | `may_pass` always, plus one binding | `worker.manifest`, `may_pass` |
| Closure race; hold vs advisory key; one transaction (v4 r2, r4, r6, r7) | Hold's transaction, launch-version guard, no advisory key | `Items.holding_open`, `Hold` |
| Lock order; relinking; adapters' lock context (v2 r3, r4) | No new lock; stale on relink; recovery before the hold | `admission.relinked`; `_whole_spec` |
| Stale-result route and slot (v2 r4) | No outcome, limit, one retry, then a person | `_design_of_record` stale route |
| Planning probe; resume after grant (v2 r3) | Planning unchanged; author passes the draft of record | `Launcher.specify` precedent |
| Capacity resumes the same draft (v4 r6) | Author pass-through; round on the deliverable | `_design_of_record` round |
| Cap; capped `done`; digest result (v4 r2, r4) | Cap-exempt result line | `JobLogs.keep`; `LogCollector.collect` |
| Partial reads; EOF (v4 r1, r3) | Drained only at EOF, on the shared read | `Jobs.logs`; `_read_pod` |
| Never-started record (v4 r3) | Note before delete | `Launcher.release`, `_note` |
| In-flight create (v4 r5) | Expected-Job log; `collect_all` under `_serial` | `Launcher._launch`; `JobLogs.open` |
| Interrupted dispatch (v4 r8) | Requests are taken after the launch step; token kept while running | `item_workflow`; `Launcher._observe` |
| Late review evidence (v4 r8) | In kept rows before release | `JobLogs.keep`; `Launcher.release` |
| R7 findings-only path (v4 r6) | Log withheld; reason via findings | `get_item_log`; `get_item_findings` |
| OpenAPI `Definition.follow` (v4 r4) | Enum extended, responses validated | `definitions.FOLLOWS`; `spec/openapi.json` |
| Finalizer-crash release (v4 r7) | Shared R4 follow-up | `Jobs._release` |
