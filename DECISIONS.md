# Sortyard — decision records

Decisions live here as records, not as prose inside other documents (premise policy: a premise that matters gets a decision record with an owner and a date).

## SY-DEC-001 — Tech stack (2026-11-07, decided by Joe)

Postgres-only persistence stands for the core: the 2026-11-23 amendment to
[SY-DEC-005](#sy-dec-005) records that SY-DEC-004's Appwrite amendment no longer applies to it.

- **Question:** implementation language(s) for the Sortyard backend.
- **Decision:** Python backend (one codebase; the six services as separate entry points; all-in-one single-pod profile for small installs, split services for larger ones). Console in TypeScript + React (Vite SPA, static files served by the API service). Postgres is the only database (state, event ledger, work queue — no Redis, no message broker). Data models generated from the Phase 0 JSON Schemas, so schema and implementation cannot drift. Strict typing enforced. Helm chart deployment; workers are language-agnostic Kubernetes Jobs.
- **Alternative considered:** Go backend. Rejected for v1: the working conductor/dispatcher logic is Python (thousands of proven lines), and Phase 1's shadow-mode comparison against the old conductor is only meaningful if the port stays close to the original; a rewrite risks silent behaviour drift in a language the estate doesn't use. Go's install-story advantages don't outweigh port fidelity for v1; revisit only if install weight demonstrably bites.
- **Source:** Sortyard design draft v6 §4a (~/workspace/harness-reboot/HARNESS-REBOOT-DRAFT-v6.md).

## SY-DEC-004 — Appwrite substrate (2026-11-15)

**No longer applies to the Sortyard core** (2026-11-23, [SY-DEC-005](#sy-dec-005) amendment):
the core stores to Postgres only. The record below is kept as provenance; products may still
use Appwrite for their auth.

- **Owner direction:** use the existing Appwrite substrate for persistence and auth unless a
  concrete requirement prevents it.
- **Planning decision:** Appwrite persistence, Auth and Teams are the preferred target; retain
  Sortyard's business authorization, scoped agent credentials and domain invariants. Python,
  React, schema-led models and Kubernetes workers remain the selected implementation stack.
- **Assessment:** no inherent atomicity or human-auth blocker was found in self-hosted2.6.1.
  Native transaction, append-only permission, replay and collaborator-isolation proofs are
  required before replacing the current store. Hybrid Auth+Postgres is an exception for a
  reproducible unsupported requirement, not the default.
- **Alternatives, evidence and migration order:**
  [Appwrite substrate assessment and plan](docs/decisions/appwrite-substrate.md).
- **Current implementation:** Postgres remains authoritative until the reviewed migration;
  this decision provisions no credentials, changes no live data and does not adopt Cloud-only
  OAuth-server features.

<a id="sy-dec-005"></a>

## SY-DEC-005 — Composed ecosystem control plane (2026-11-15), amended to the kernel scope (2026-11-23)

The 2026-11-23 amendment below governs. The November 15 decision that follows it is kept as
provenance; where they conflict, the amendment wins.

### Amendment — workflow kernel plus tracker view, Postgres only (2026-11-23)

- **Owner direction:** owner, 2026-11-23, on company/HARNESS-V3.md
  ([section 3.7 and the Decisions section](https://github.com/noncelogic/meta-harness/blob/main/company/HARNESS-V3.md)):
  "agree with all with caveats". That document's decision table applies the answer: Sortyard
  is re-scoped to the kernel plus the tracker view, and Appwrite is not part of the core. The
  owner's words on Appwrite, verbatim: "AppWrite was just a core foundation tech i had in mind
  to "speed up" saas development, it already handles auth, the idea was to minimize our decision
  space for common things any saas product needed. Not sure we needed appwrite for our harness,
  maybe it was just convenient at the time".
- **Decision:** this amendment supersedes the November 15 scope of SY-DEC-005. Sortyard is the
  workflow kernel plus the tracker view described in company/HARNESS-V3.md. The ecosystem
  control surface (the composed control plane over partner services below) is deferred.
- **Persistence:** the core stores to Postgres only. SY-DEC-004 no longer applies to the core;
  SY-DEC-001's Postgres-only rule stands. Products may still use Appwrite for their auth.
- **Engine:** a durable workflow engine is used behind one module instead of a hand-written
  one; the rest of the code reaches it only through that module.
- **Delivery:** delivery-plan increments MS1, MS2 and MS6 are deferred until the kernel runs one
  lane. The [delivery plan](docs/requirements/delivery-plan.md) and the
  [requirement catalog](docs/requirements/catalog.md) stay in the repository as reference,
  with no requirement or plan row changed; they are not the current build order.
- **Options considered:** keep the November 15 ecosystem scope with Appwrite (the superseded
  plan: execution only at MS3, after the resource kernel and connected project control);
  hand-write the workflow engine (owns durability and replay bugs the kernel does not need to
  own); the chosen kernel-first scope on Postgres with an engine behind one module.
- **How to reverse:** a later dated amendment to this record by the owner; the November 15 text
  and SY-DEC-004 remain below as the prior state. This record cancels and moves no board item.

### Original decision (2026-11-15, superseded by the amendment above)

- **Owner direction:** one control plane for the harness ecosystem, with both an operator
  UI and public APIs through which agents act on the operator's behalf.
- **Decision:** formalize scoped, versioned resources and relationships; route UI, REST,
  MCP and CLI through the same authorized actions. Retain each service's authority until
  an explicit single-writer handover. Standing delegation narrows live operator grants.
- **Boundaries:** CortexPlane owns outer goals/processes; Walwarden owns memory; Ranker
  owns ranking; Closer owns commitments. Existing policy families remain with the policy
  engine while Sortyard integrates inspection, evaluation and attributable scoped writes.
- **Alternatives:** a dashboard alone leaves agents and automation fragmented; copying all
  partner data and logic into Sortyard creates competing writers and loses owner semantics.
  A composed API provides one discoverable surface without either limitation.
- **Requirements and contracts:** [consolidated baseline](docs/requirements/README.md).
  Its capability catalog is planned, not evidence that handlers are installed.
- **Delivery:** connected project operations precede native execution replacement; reviewed
  CI/GitOps remains the release path. Appwrite qualification is substrate evidence, not
  authorization to migrate production state or retire meta-harness.

## SY-DEC-006 — First-class operating processes (2026-11-16)

- **Owner direction:** Sortyard goes beyond current Kubernetes harness/conductor/runner and
  meta-harness behavior. Triage/self-heal processes, seeded policies and responsible actors
  are first-class parts of the operator and delegated-agent control plane.
- **Decision:** add OperationalActor, OperationalProcessVersion and OperationalProcessRun,
  linking existing cases, attempts, agent runs, policy decisions and operations. Publish/adopt
  process versions through the existing definition registry; reuse existing controller/lease/
  operation execution machinery. A consumer must declare and test exact policy parameters.
- **Criteria:** visible responsibility and execution history; bounded authority/budgets;
  reproducible source versions; operator/agent parity; compatibility with existing owners.
- **Alternatives considered:** retaining current controller-specific loops with only status
  projections needs less model work but leaves cross-process ownership, configuration and
  budgets implicit. Extending WorkflowVersion alone reuses delivery stages but obscures
  event-driven incident correlation and long owner waits across several chains. The selected
  outer process model keeps delivery workflows and existing runtime components reusable.
- **Consequence:** reviewed seed templates require explicit owner/consumer/parameter binding
  before adoption/activation. They introduce no live policy writes, actor grants or direct
  cluster repair path. Independent review PASS is in the product evidence.
- **Contract:** [governed operating processes](docs/requirements/operating-processes.md).

## SY-DEC-007 — Durable workflow engine (2026-11-23)

- **Owner direction:** company/HARNESS-V3.md section 3.1 and decision 2, accepted by the owner
  on 2026-11-23 ("agree with all with caveats"): Temporal on Postgres behind one module, DBOS
  as the fallback, with the failure tests run before any kernel code depends on the engine.
- **Decision:** Temporal, behind `src/sortyard/engine/`, the only package that imports the SDK.
  The Temporal Python SDK 1.36.1 passed all four failure tests: a worker killed mid-step, a
  restart on changed step code, a seven-day timer, a signal sent while no worker runs. The
  fallback is not needed.
- **Not yet verified:** Temporal's server storing to our Postgres. The tests run the engine's
  development server (in-memory store) and its time-skipping test server; no server is deployed.
- **Options, results, what the tests showed and how to reverse:**
  [workflow engine record](docs/decisions/workflow-engine.md).

## SY-DEC-008 — Signing the GitHub App token: `cryptography` (2026-11-23)

- **Context:** the GitHub port (`src/sortyard/lane/github.py`, SY-V3-GITHUB-PORT) mints
  installation tokens as a GitHub App. GitHub accepts only a JSON web token signed RS256 with
  the App's RSA key for that, and the Python standard library has no RSA signing.
- **Options:**
  1. `cryptography` for the one signature; the token itself (two base64 JSON parts) is built
     by hand. One audited dependency with wheels for every platform the image builds on.
  2. `PyJWT[crypto]`: builds the token too, but brings `cryptography` anyway, so it is two
     dependencies for about ten lines saved.
  3. RSA PKCS#1 v1.5 written by hand on `pow()` with a hand-written PEM/DER reader: no
     dependency, but hand-written key parsing and signing in the path that holds the
     estate's most powerful credential.
  4. Calling the `openssl` binary: no Python dependency, but the image would need the binary
     and the key would pass through a child process.
- **Choice:** option 1, `cryptography>=42`, imported only by `src/sortyard/lane/github.py`.
- **Consequences:** one more runtime dependency in the image. The tests use the same library
  to make a throwaway key and, in the fake GitHub, to verify the client's signature with the
  public key. To reverse: replace the two `cryptography` calls in `HttpGitHub` (load the key,
  sign); nothing else imports it.

## SY-DEC-009 — A merge that never happens is decided, not re-armed for ever (2026-11-24)

- **Context:** HARNESS-V3 section 3.1 gives the default of `merging` at its 30-minute limit as
  "update the branch and re-arm", and the state table shipped it as `redispatch`. The merge
  adapter (SY-V3-GITHUB-PORT) waits while checks on the head to merge have not reported. Checks
  that never report therefore made `merging` redispatch every 30 minutes with no end: the one
  wait in the table that nothing bounded (SY-V3-LANE-RUNTIME).
- **Options:**
  1. Leave `redispatch`. Faithful to the section's wording, and an item can stay in `merging`
     for ever with nobody asked.
  2. `retry = N`, then `decision`, keeping the action `update-branch`. Each passed limit still
     updates the branch and re-arms; after N of them the decision step is asked, as it is for
     `building` and `checking`.
  3. Have the merge adapter answer `conflict` after its own count of looks. That puts a
     counter in an adapter that holds no state, and sends an item to `fixing` with nothing to
     fix.
- **Choice:** option 2 with N = 3: `default = { retry = 3, then = "decision", action =
  "update-branch" }` in `src/sortyard/kernel/item_states.toml`. Asked for by the build team's
  lead in the SY-V3-LANE-RUNTIME brief; it carries no owner decision.
- **Consequences:** `merging` is dispatched at most four times (two hours) before a decision.
  The decision's table default is `resume`, which returns the item to `merging`; the same
  question answered the same way a second time waits on a named need, as every repeated
  decision does. The first limits behave as section 3.1 says. The number 3 is the team's and
  provisional: it is one value in the data file, and changing it is a change to that file only.
  `tests/test_item_workflow.py` and `tests/test_state_table.py` hold the behaviour.

## SY-DEC-010 — What the kernel size budget counts (2026-11-24)

- **Context:** win criterion 10 of HARNESS-V3 section 5 is "Size of the hand-written kernel:
  under 5,000 lines, against 37,797 in the conductor; a new failure class adds a table row, not
  a module". Nothing said which files count or whether a comment counts, and nothing but the
  builders' own `wc -l` measured it. On main at `125e827` that count stood at 4,998, before
  the phase 2 release workflow is written (SY-V3-KERNEL-SIZE).
- **The baseline's count:** 37,797 is raw lines, comments, docstrings and blank lines
  included: `wc -l` over the 144 `.py` files under `control-plane/conductor` of k3s-harness at
  `66a72b6` whose path does not contain `test`. Recounted on 2026-11-24 from that commit
  (`git ls-tree -r`, then `git show` of each file into `wc -l`): 144 files, 37,797 lines.
- **Options:**
  1. Raw lines (`wc -l`) of the `.py` files of `engine`, `kernel` and `lane`. The same count
     as the baseline's, so the two numbers of the criterion compare like for like. It charges
     a line of explanation the same as a line of code.
  2. Budget code lines instead (a blank line, a comment line and a docstring not counted),
     with the raw figure beside it. Explaining why would cost nothing. Considered and not
     taken: it drops the figure from 4,998 to 3,445 on the same commit, which is a change of
     measure and not a reduction, and it would compare a code-line figure with a raw-line
     baseline. The build team does not loosen a win criterion the owner agreed by changing
     how it is measured.
  3. Count fewer packages (the lane adapters out, as "not kernel"). It makes the most room and
     measures the least: the adapters are hand-written and are where failure classes land.
  4. Count the shipped data files (`.toml`) too. It would charge a new state or policy rule
     against the budget, which is the opposite of what the criterion asks for (a table row,
     not a module).
- **Choice:** option 1, decided by the build team's lead.
  - **Counted:** every line of the `.py` files of `src/sortyard/engine`, `src/sortyard/kernel`
    and `src/sortyard/lane`, sub-packages included, as `wc -l` counts them.
  - **The budget:** that figure stays under 5,000. `tests/test_kernel_size.py` fails when it
    does not. *Superseded by SY-DEC-026 (2026-12-03): the figure is measured for the verdict
    and no test fails on it.*
  - **Reported beside it, gating nothing:** code lines, as `code_lines` in that file computes
    them with the standard library (`tokenize`, `ast`): the physical lines that hold a token
    of code. Blank lines, lines holding only a comment and docstrings (the string that opens
    a module, class or function) are left out; any other string is in, SQL included. A
    docstring that is executed (`exec(__doc__)`) would be left out too; nothing does that.
  - **Data files do not count:** `item_states.toml`, `decision_policy.toml` and
    `lane_example.toml` (260 lines today) are not Python and are where the criterion wants a
    new failure class to go. A counted package may hold `.py` and `.toml` files only; any
    other kind of file fails the test, so code cannot sit uncounted in a stub or a script.
  - **One place:** the rule as values (`COUNTED`, `MAY_IMPORT`, `DATA_SUFFIXES`, `BUDGET`) is
    in `tests/test_kernel_size.py`; the test fails when the rows marked counted in the
    tables below are not the packages it counts. `python -m tests.test_kernel_size` prints
    both figures by package.
- **What keeps kernel code inside the count, and what does not:**
  - A counted package may import only the standard library, the project's declared runtime
    dependencies (`pyproject.toml`) and the counted packages. Anything else fails the test:
    another `sortyard` package, a second package beside `sortyard` (and `src/` may hold only
    `sortyard`), `import sortyard` alone, and an `import_module` or `__import__` whose
    argument is not a literal. The list of other packages the kernel may import
    (`MAY_IMPORT`) is empty; an entry needs its reason here.
  - **The limit of that check:** it follows what the kernel imports, not what imports the
    kernel. `src/sortyard/services/kernel.py` imports `engine`, `kernel` and `lane` to start
    them, so kernel logic written in `services` would be counted by nothing and seen by no
    test here. The rule is therefore stated, and held by review: `services` holds wiring and
    entry points only (read settings, build the runtime, run it, exit codes). A state, an
    owner, an adapter, a decision or a retry belongs in a counted package. The same goes
    for `api`, which calls admission and the ledger. The sizes of the uncounted packages are
    given below so that growth there is visible.
  - Nothing is moved out of the counted packages to make room.
- **The figures.** On main at `125e827`, before this change:

  | Package | In the budget | Raw lines (`wc -l`) | Code lines |
  |---|---|---|---|
  | `src/sortyard/engine` | counted | 722 | 438 |
  | `src/sortyard/kernel` | counted | 2,715 | 1,917 |
  | `src/sortyard/lane` | counted | 1,561 | 1,090 |
  | Total counted | | 4,998 | 3,445 |

  After the duplication removed with this record (SY-V3-KERNEL-SIZE), on main at `9b637f1`:

  | Package | In the budget | Raw lines (`wc -l`) | Code lines |
  |---|---|---|---|
  | `src/sortyard/engine` | counted | 718 | 436 |
  | `src/sortyard/kernel` | counted | 2,690 | 1,878 |
  | `src/sortyard/lane` | counted | 1,553 | 1,076 |
  | Total counted | | 4,961 | 3,390 |
  | `src/sortyard/services` | not counted | 1,269 | 873 |
  | `src/sortyard/api` | not counted | 2,740 | 2,173 |
  | `src/sortyard/shadow` | not counted | 1,073 | 773 |
  | `src/sortyard/models` | not counted | 2,541 | 1,775 |

  `models` is 1,936 lines of generated code (`_generated.py`) and 605 hand-written.

  The duplication removed is 37 raw lines (55 code lines): field lists written out twice, a
  typed read repeated per call, one rule kept in three places. No behaviour changed and no
  existing test was edited. It is small because the code repeats little: a scan for any
  three lines repeated anywhere in the counted packages finds only import lines and the method
  signatures that a Protocol and its implementations share.
- **Consequences:**
  - **The room is 38 lines** (4,999 less 4,961). That is enough for small fixes and for
    nothing else. It is **not** enough for the phase 2 release workflow (canary, promote,
    prober, live marks, leased rollback; HARNESS-V3 section 3.4), and no refactor of this
    code makes it enough.
  - **Open, not decided here:** where the release workflow's code lives and whether it counts
    toward criterion 10. Section 3.4 makes it a workflow per product that starts where the
    item workflow ends; whether that is "the kernel" of the criterion is to be settled when
    phase 2 starts. Until then nothing is moved out of the counted packages to make room.
  - A line of explanation costs a line of budget. The answer to that is to remove what
    repeats, not to cut the explanation; a comment or docstring that says why stays.
  - To reverse: set the rule's values in `tests/test_kernel_size.py` and amend this record in
    the same change.

## SY-DEC-011 — What the Walwarden lane move accepts, and what guards a walwarden merge (2026-11-24)

- **Context:** declaring the estate walwarden lane (SORTYARD-197, noncelogic/estate-gitops
  pull request 5) left gaps between what the lane says and what really checks a change. Facts 1
  and 2 and the probe gap are in estate-gitops `sortyard-kernel/README.md` under "Known gaps";
  fact 3 is in SORTYARD-197's report on SORTYARD-179. The move of the lane (SORTYARD-179) needs
  each one either accepted for the move or fixed first. Facts, read 2026-11-24:
  1. The kernel requires `images.ci` to equal `images.worker` (`worker-image-is-ci-image`,
     `src/sortyard/kernel/capabilities.py`), so the lane repeats the worker image (Node 24) as
     its CI image. The real CI is not an image: the required check `gate1` of
     noncelogic/walwarden-context (strict) runs on `[self-hosted, aks]` runners with
     `setup-node` Node 22 and pnpm 10.28.2. Tests that need Docker, a database or a browser run
     in neither the worker nor `gate1`.
  2. noncelogic/walwarden has no branch protection and no pull-request CI. Its only workflow,
     `deploy.yml`, runs on every push to `main`. Its first job
     (`classifyProductionDeploymentScope.sh`) skips the rest when every changed path is on the
     repository's trusted canary list; otherwise it deploys production:
     - a gate job runs `npm run test:deploy`, `npm run test:deploy:azure` and `npm run typecheck`;
     - after the gate, `migrate` (`prisma migrate deploy` on the production database) runs
       beside the image build and **before** promote, with no rollback;
     - promote switches both sites, rolling the sites (not the database) back on a failed
       promote;
     - a live proof runs after promote; its failure rolls nothing back.

     The lane declares `checks = []` for walwarden, so the kernel merges a walwarden pull
     request on review alone. So does the legacy driver today: pull request 1166 of walwarden,
     merged by the conductor on 2026-11-23, carries only the old Vercel statuses, and the legacy
     pipeline is `PR ─▶ one review ─▶ auto-merge` (meta-harness `operations/task-pickup.md`,
     section 1). The lane sets `workflow-files = true`, so a pull request can also change
     `deploy.yml` itself, which the push then runs.
  3. The kernel does not tie a lane to a project. Admission checks that the lane exists and
     that the item's repository is one of the lane's (`src/sortyard/kernel/admission.py`), so
     an operator of another project could admit an item on the walwarden lane. Nothing does.
  4. The runner-pool probe checks only that the worker cluster answers for Jobs, not that a
     runner of the `aks` pool is there.
- **Options:** for the walwarden merge guard (fact 2), the one that decides whether the move
  can break the product:
  1. The lane waits on a check. There is no pull-request check to wait on; a declared check
     that never reports leaves every walwarden item in `merging` until its decision
     (SY-DEC-009). It needs a pull-request workflow in walwarden first.
  2. The review state is the guard, as under the legacy driver, with the deploy workflow after
     the merge as it is. This rests on the review verdict being the reviewer's own. The
     independent review of the estate worker image showed that code run during a review can
     write the verdict file (SORTYARD-194, SY-V3-REVIEW-ANSWER-SEALED), so a pull request
     could approve itself and go straight to the production database and sites, its own
     `deploy.yml` changes included.
  3. Hold the walwarden repository out of the lane (walwarden-context only). That splits the
     board across two systems, which section 6 of HARNESS-V3 and the brief rule out (a lane
     lives on one system at a time).
- **Choice:**
  - **Fact 2: option 2, gated on SORTYARD-194.** The walwarden lane is not moved to the kernel
    (`to-kernel --apply`) until SORTYARD-194 is Done. With the verdict sealed, the kernel's
    guard on a walwarden merge equals the legacy driver's: one independent review, which is
    also the only guard on a migration, on a change to `deploy.yml`, and on a change that
    passes the deploy gate but breaks the live sites. The stronger guard, option 1, is filed
    as WALWARDEN-189 (WW-PR-DEPLOY-GATE: the deploy gate, and the migrations on a throwaway
    database, run on every pull request). When it lands, the lane's walwarden entry declares
    that check by a reviewed estate-gitops change. It is not a precondition of the move,
    because it would hold the move for a guard the legacy driver does not have either.
  - **Fact 1: accepted for the move.** The image is not what gates a walwarden-context merge;
    `gate1` is, and GitHub requires it, so it runs on the same runners with Node 22 whichever
    system drives the item. A change that passes in the Node 24 worker but fails on Node 22
    turns `gate1` red and goes back to fixing; it cannot merge. The cost is a fix round, not a
    broken product. Filed as SORTYARD-201 (SY-V3-LANE-CI-NOT-AN-IMAGE), so the lane file stops
    stating a CI image it does not have.
  - **Fact 3: accepted for the move.** Only operators admit items, and the move tool admits
    under the project `walwarden`. Filed as SORTYARD-202 (SY-V3-LANE-PROJECT-BOUND).
  - **Fact 4: accepted for the move.** If the `aks` runners are gone, `gate1` never reports and
    walwarden-context items wait in `merging` until their decision (SY-DEC-009): a stall, not a
    broken product, and the same `gate1` stalls the legacy driver.
  - These are the build team's choices under the brief ("PLEASE PLEASE STOP BREAKING
    PRODUCTS", the owner, 2026-11-24); they carry no other owner decision.
- **Consequences:**
  - SORTYARD-179's real move waits on SORTYARD-194 and SORTYARD-203 Done, in addition to its
    rehearsal record and the announcement the move tool checks.
  - After the move, a walwarden pull request merges on one sealed review and is checked by the
    deploy workflow only after the merge, as today. A gate failure stops the deploy before the
    migration and promote and leaves `main` red; a bad migration or a live-proof failure is not
    rolled back by the workflow. The kernel has no red-main handling, and the legacy driver's
    `red-main` items are board items without a task spec, which the move tool reports
    `no-spec` and does not move (SORTYARD-203 gives them an owner before the move).
  - To reverse: move the lane back (`to-legacy`, until the day-28 verdict), or declare a check
    for walwarden once WALWARDEN-189 lands.

<a id="sy-dec-012"></a>

## SY-DEC-012 — The agent-ended sentinel and the review answer are sealed with a per-Job key (2026-11-24)

- **Context:** A worker Job's `agent` container ran the agent command and left the review
  answer (`agent-output`) and the exit status (`agent-done`) as plain files in the workspace
  volume, where `push` read them. The command, and code it runs (a review may run the
  repository's tests), runs as the same user and can write both. An independent review of the
  estate worker image showed a review whose command answered findings reported as `approved`
  (SY-V3-REVIEW-ANSWER-SEALED). The containers share only volumes; `push` holds the GitHub
  token; the kernel packages are at their size limit.
- **Options:**
  1. The entry point reports through the `agent` container's termination message and the
     launcher's observer combines it with `push`'s. The channel is the kubelet's, which is
     sound, but `push` runs beside `agent` and cannot read it: the verdict, and the decision
     to push, would move into the observer in `src/sortyard/lane`, which has no room, and
     `push` would still need a signal to start that the agent cannot write.
  2. Run the agent command as another user, so file permissions protect the files. The
     entry point runs as non-root user 10001 and the pod sets no security context; changing
     user needs root or a capability in the container, which is what the image avoids.
  3. Hold the answer in memory, kill the command's whole process tree, and only then write
     the files. With nothing of the agent's alive, nothing rewrites them afterwards; but a
     file written *before* the command ends is still read by `push`, which runs beside it,
     so this alone does not stop an early sentinel.
  4. Option 3, and the sentinel carries a digest (HMAC-SHA-256) keyed by a per-Job secret.
     `clone`, which runs before any agent code, makes the key, keeps it in the state volume
     for `push`, and leaves a copy in the workspace; the `agent` entry point reads it, deletes
     the file, and makes itself non-dumpable before the command starts.
- **Choice:** option 4, all of it in `src/sortyard/services/worker.py`, with the answer
  attributed by the kernel. The command's standard output is one end of a Unix socket pair,
  not a pipe: `/proc/<pid>/fd` cannot open a socket again, and with `SO_PASSCRED` every read
  names the process that wrote it, and the kernel never joins two writers' data in one read
  (a writer can claim another's pid only with CAP_SYS_ADMIN over our pid namespace). Only the
  command's own process's output is the answer; output of processes it gave the socket to is
  logged, not heard. Reading stops at what was queued when the command exited (its exit is
  seen without reaping it, so its pid cannot be reused meanwhile). Then every process it left
  is killed, until `waitpid` says the entry point (pid 1, or a child subreaper) has no child.
  The entry point is made non-dumpable, sets no-new-privileges for the command, and refuses
  to run it while holding CAP_SYS_PTRACE, CAP_SYS_ADMIN or CAP_DAC_READ_SEARCH, or any
  capability as a user who is not root. The answer is in the sentinel,
  under the digest; `agent-output` is gone. `push` reads the sentinel without following a
  link or blocking, and anything there without the digest is a failed result at once.
  Nothing changes in the Job manifest or the observer.
- **Consequences:** Code the command runs can make a build or review fail (a planted
  sentinel, a full volume, killing or stopping the entry point where it is not the
  container's first process, a process that cannot be killed within 20 seconds); it cannot
  make one succeed or approve by writing files or the answer stream. An agent command must
  write its answer from its own process. A wrapper that prints an answer it got from a program
  it runs is attested only as far as its own channel to that program, and a file or a pipe is
  not one (2026-11-24 review: one `os.rename` by the tests a reviewer ran forged an approval
  through the estate's wrapper, which read Claude Code's output from a file; a pipe is opened
  again through `/proc/<pid>/fd` under Yama `ptrace_scope` 1). So the wrapper `exec`s the
  program, or reads it through `AttestedOutput`, the same socket and `SO_PASSCRED` check as the
  worker's, and makes itself non-dumpable. Residual risk, stated: (a) the command's own process is not protected from
  code it runs: where the node allows same-user ptrace of an ancestor (Yama `ptrace_scope` 0,
  or no Yama), that code can drive the command process and so write its answer; and a command
  that reloads its configuration or code from files the agent's user can write, or that is
  persuaded by what it reads (prompt injection), answers as that content steers it. The
  worker attests who wrote the answer, not why. (b) A planted sentinel fails `push` at once
  while the agent container runs on to the Job's deadline or its own end. (c) When the
  sentinel cannot be written at all (volume full), or the entry point is killed or stopped,
  `push` waits for the Job's deadline. (d) The manifest sets no security context (it is in
  `src/sortyard/lane`, held for the kernel restructure): the refusal above makes a privileged
  agent container a failed result, not a forged one; dropping all capabilities and
  `allowPrivilegeEscalation: false` in the manifest are for a follow-up.
  `tests/test_worker_entry.py` holds the behaviour.

## SY-DEC-013 — Who owns the Walwarden board's alert and decision items after the lane move (2026-11-24)

- **Context:** the rehearsal of the Walwarden lane move (SORTYARD-179, estate-gitops pull
  request 8) reported 13 open WALWARDEN items `NOT MOVED`: 11 with no task spec (7, 8, 9, 11,
  13, 14, 15, 32, 148, 176, 187) and 177 and 188, held by a Plane link to 176
  (PREMISE-DECISIONS). After the move the legacy driver is off for the whole lane (`build: off`,
  `tasks: off`). Read 2026-11-24 in noncelogic/k3s-harness `control-plane/conductor` at
  `d3e7f6b`:
  1. plane-sync still projects a board whose driver has build off. Its product sync
     (`plane_sync_sweep._sync`, `plane_sync_sources.source_items`) is not gated on the driver,
     so the alert items `main is red: <workflow>`, `Scheduled run failing: <workflow>` and
     `Health: <repo>` are still opened on a red run and closed on a green one. On the SORTYARD
     board, whose build went off on 2026-11-23 at 09:53Z (meta-harness `0e11baf8`), plane-sync
     updated such items, and its stranded-build item, later that day (85, 86, 87 and 133,
     between 11:53Z and 22:19Z).
  2. The answer to a red run is gated on the driver: `queue_triage` returns at once for a board
     that is not driven (`plane_sync_red_main.py`), so no triage item, no CI-only re-run and no
     fix build follow. The file-verify sweep and the stranded-build ship step are gated the same
     way.
  3. The kernel has no red-main handling (SY-DEC-011).
- **Options:** for the answer to a red main or a failing scheduled run on a moved lane:
  1. Move now, and leave red runs shown on the board and answered by nobody until the kernel
     has red-main handling. A red `main` of walwarden-context turns `gate1` red on every pull
     request brought up to date (reasoning from `gate1` being required and strict, not an
     observed incident), so the whole lane would stall with no owner.
  2. Have the legacy conductor go on answering red runs for a board whose build is off. That is
     two systems driving one lane, which section 6 of HARNESS-V3 and the brief rule out.
  3. The kernel answers red runs on its own lanes (SORTYARD-204, SY-V3-RED-MAIN-OWNED: one triage
     item per red workflow, admitted on the lane, ended by a green run), and the move waits for
     it.
- **Choice:** option 3. The real `to-kernel --apply` of the walwarden lane waits for
  SORTYARD-204 Done, as it waits for SORTYARD-194 (SY-DEC-011). SORTYARD-204 is linked as a
  blocker of SORTYARD-179. Option 1 leaves a state with no owning service, against the owner's
  zero-stall mandate and "PLEASE PLEASE STOP BREAKING PRODUCTS" (2026-11-24). Option 2 breaks the
  one-system-per-lane rule. This is the build team's choice under the brief; it carries no other
  owner decision.
- **The 13 items, as decided on SORTYARD-203 (a board comment on each, 2026-11-24):**
  - 7, 8, 9, 11 and 148 are cancelled as stale: their workflows are no longer in the
    repositories (walwarden has only `deploy.yml`, walwarden-context only `ci.yml`), so they
    could never close themselves.
  - 13 (deploy) is done: three deploy runs on `main` succeeded after the failing hand-started
    run. 14 (a finished build with no pull request) and 187 (an invisible filing) are done: both
    named only WALWARDEN-170, which is cancelled. 32 (sitemap) is done: its live done-test
    passes.
  - 15 (`Health: walwarden`) stays on the board. plane-sync owns its state (fact 1). Its one
    failing line today is the hand-started deploy run of 2026-11-21, which plane-sync counts as
    the scheduled kind; the deploy runs on `main` after it are green, so it is not a red main and
    clears on the next successful hand-started deploy run (not dispatched for this: it deploys
    production). A new red run is answered by SORTYARD-204. 13 stays Done while plane-sync's
    cached copy of it is unchanged; if that cache is lost, it reopens on the same old run, with
    the same reading. The move tool reports 15 `NOT MOVED` (`no-spec`), named on SORTYARD-179
    with these owners. So is any later alert item the sync files.
  - 176 is decided (I42, no owner gates): the access to noncelogic/walwarden is provided by the
    kernel lane, which declares that repository and whose push probe passed (SORTYARD-197). 176 is
    closed. 177 and 188 state the dependency as the capability need
    `repository:noncelogic/walwarden`, which the kernel checks. They wait in Backlog, which the
    legacy release does not pick up; the legacy driver cannot build that repository anyway. The
    Plane link from 177 to 176 is removed. The move admits them.
- **Other open items found on the way:**
  - 174 (not one of the 13; it moved in the rehearsal) is cancelled as superseded by 177, so the
    inventory is built once.
  - 189 (WW-PR-DEPLOY-GATE, filed after the rehearsal) had a spec that did not parse as YAML; it
    is re-serialized unchanged, and the move admits it.
  - 4, 5 and 6 are projected pull requests the owner opened by hand (walwarden 1148, 1096 and
    1034, August 2026). They are not conductor work and stay with their author, but the move
    tool's drain waits for every started item, so it would never end: filed as SORTYARD-206
    (SY-V3-DRAIN-CONDUCTOR-WORK-ONLY). Closing them is not the build team's call.
  - The estate kernel has no project or operator for walwarden, on purpose until the move, so the
    to-kernel plan stops at its first kernel read (HTTP 403). Filed as SORTYARD-205
    (SY-V3-WALWARDEN-OPERATOR), applied as the move's first step.
- **Consequences:**
  - SORTYARD-179's real move waits on SORTYARD-194, 203, 204, 205 and 206 Done (each linked as
    a blocker of 179).
  - The board's alert items are only as current as plane-sync's projection. On 2026-11-24 the
    last five boards in the `repos.yaml` order, WALWARDEN and SORTYARD among them, had not been
    projected since 2026-11-23 about 22:19Z, because each pass spent its budget first. Filed on
    the harness board as HARNESS-4177 (PLANE-SYNC-TAIL-BOARDS-REACHED).
  - To reverse: drop SORTYARD-204 as a blocker of SORTYARD-179 with a new record here, or move
    the lane back (`to-legacy`). After a move back, 177 and 188 come back in Backlog; to build
    them under legacy, register noncelogic/walwarden in its control-plane registry.
- **Amendment (2026-11-25, SORTYARD-235, SY-V3-WALWARDEN-STRANDED-KINDS; origin: harness, not an
  owner ask; decided under INTENTS I42).**
  - **Context.** After the move (SORTYARD-179, finished about 03:05Z), `file_item.py check` found five
    open WALWARDEN items with no spec, of four kinds no record names an owner for: 14, 190, 194, 195
    and 196.
  - **The test for each kind.** Does a service exist that would end such an item on a moved board? It
    has to end the item with a Decision or an Escalation, within a limit. None does:
    - Fact 2 above: the legacy answers (triage, the stranded-build ship step, grooming) are gated
      off for a board that is not driven.
    - The red-main observer (SY-DEC-014) reads GitHub and the kernel, never Plane.
  - **Choice.** Each kind is closed with a comment that cites this record, because its producer is
    the legacy side and is off for walwarden.
  - **No kind goes into `OWNED`.** `OWNED` in estate-gitops `sortyard-lane/file_item.py` means an
    owner that ends the item. If one of these kinds is filed again on a moved board, the check lists
    it STRANDED and exits 1, so the item is seen and is not silently counted as owned. It stays that
    way until the check runs on its own and escalates (filed on the board as a follow-up).
  - **What was read, 2026-11-25, on the items themselves and on GitHub:**
    - **`<board>: finished builds with no PR (n)`** (14). The legacy stranded-build sweep, projected
      by plane-sync. Its one build is COND-170-fix1 of WALWARDEN-170, built 2026-11-22T15:18Z, and
      WALWARDEN-170 is cancelled. This record recorded 14 as done on 2026-11-24. It was reopened and
      last updated at 02:47Z on the 25th, during the move. With build off, no legacy builds are made
      for walwarden, and the kernel's builds end in a pull request or a hand-back of their own.
      Closed.
    - **`PREMISE-DECISIONS <board>: owner-gated blockers`** (190). Legacy grooming. Both of its needs
      are for building noncelogic/walwarden under the legacy driver: widening the legacy build job's
      token, and registering the repository in the legacy control-plane registry. Item 176 above
      settled the same need: the kernel lane provides access to that repository. With build off,
      neither need applies. Closed. A premise that matters to kernel work is filed as a spec through
      `file_item.py file`.
    - **`Serving revision unmeasured: <board>`** (194). The harness delivery-guarantee audit
      (DELIVERY-GUARANTEE-CHECK, INTENTS I67). It asks for a serving revision of
      noncelogic/walwarden-context. That repository has no deployment: the GitHub deployments API
      lists 0, and its workflows are only `ci.yml` and `deploy-queue.yml`, which verifies without
      deploying. So there is no serving revision to measure. The audit acting on a board with
      `tasks: off` is HARNESS-4203, the harness's own fix. Closed.
    - **`Defect <product> [<hash>]: <step> fails after merge`** (195, 196). The legacy triage of
      deploy-run failures, filed at 02:47Z during the move. 195 was the live proof's robots rule.
      196 was a runner timeout. The deploy runs on `main` for walwarden 1167 and 1168 both succeeded
      in full, live proof included: 45537556238 finished at 03:21Z and 45537732562 at 03:41Z. So
      neither defect is live. Closed. On a moved lane, a new red run on `main` is answered by the
      red-main observer (SORTYARD-234) as a kernel triage item. It is not answered by a board item.
  - **To reverse:** a new record here.

## SY-DEC-014 — The red-main observer sits outside the kernel and talks to it through the API (2026-11-24)

- **Context:** SORTYARD-204 (SY-V3-RED-MAIN-OWNED; SY-DEC-013 option 3) asks that a red default
  branch, or a failing scheduled run, of a lane repository be answered by exactly one kernel
  triage item. Win criterion 10 (HARNESS-V3 section 6) keeps the counted kernel (`engine`,
  `kernel`, `lane`) under 5,000 lines; on 2026-11-24 `main` counts 4,981, and those 19 lines are
  SORTYARD-190's. The lead's placement decision on SORTYARD-204 (2026-11-24, origin: harness,
  not an owner ask) puts the observer outside the counted packages.
- **Choice:** `sortyard-red-main` (`src/sortyard/services/red_main.py`), its own Deployment
  (`redMain.enabled`), is a client of the public API, as an operator tool is:
  - It reads GitHub as the App (one token per repository per pass, `actions: read` and
    `contents: read`) through the kernel's GitHub client, and admits triage items with
    `admitItem`, records evidence and withdraws with `requestItemChange`.
  - It owns only "is there an open triage item for this red workflow". The kernel owns the item
    once admitted, as any other. The deduplication key (repository, workflow) is in the item's
    spec (`incident`) and is read back through `getProjectQueue` and `getItem`; it needs no list
    of ended items (SORTYARD-192), since only an open item answers a red run.
  - An item's id is fixed by the run it answers (`red-main-<digest of repository and
    workflow>-<run id>`), so two observers, or one restarted mid-pass, admit one item: the API
    answers 200 to the same admission.
  - Evidence is a request with the answer `resume` and the run in its reason: it is put on the
    item's timeline, the shipped policy has no rule for it, and the decision state's default
    (`resume`) returns the item to the stay it was in, with the same dispatch and deadline
    (held by `tests/test_item_workflow.py`, "a request goes to the decision and the stay it
    interrupted carries on"). It is read back from the timeline, so a restarted observer does
    not record a run twice; a withdrawal is read back the same way, and one not granted (a
    binding whose role is not operator) is reported every pass, not asked again.
  - A failing run re-run green keeps its id and creation time; that run green ends the
    incident too.
  - The verdict is the newest run on the branch, in progress included, and only a run of the
    newest commit speaks for it. The estate drill (2026-11-24) admitted a second item for a red
    run that predated the merged fix while the merge commit's run was still in progress; the
    item was withdrawn as moot when that run went green, and the rule was changed.
  - A red run of a commit the branch has moved past is answered only after the new head has
    gone `HEAD_GRACE_SECONDS` (300) without a run of its own: the second estate drill admitted
    a second item 6 s after a fix merged, before GitHub listed the merge's run. A workflow that
    skips the new head (a path filter) is still answered, after the grace, measured from when
    the observer first read that head; on a repository whose head moves more often than the
    grace, such a red run waits until the head stays put.
  - A newest run that stays queued or waiting (an environment approval) holds the verdict until
    it ends; an open item meanwhile keeps the kernel's own limits. No limit of the observer's
    own ends that wait (review of sortyard/sortyard#42).
  - It gets its API token by issuing itself a short-lived operator token for the watched lane's
    role binding from the database, as `sortyard-api --issue-operator-token` does: it holds the
    database credential the API holds. A long-lived token kept in a Secret was the alternative;
    it would need rotating by hand and live for days.
- **What this changes in the rules:** AGENTS.md says `src/sortyard/services` holds wiring and
  entry points only. This module holds a decision (when a red run gets an item) and is the one
  recorded exception: it holds no item state, writes nothing but through the API, and could run
  anywhere an operator token reaches the API. Moving it into the kernel would cost about 300
  counted lines the budget does not have.
- **Limits, recorded:** the triage attempt limit and the CI-only re-run of CIH-001/002 are not
  in scope (ticket notes). A triage item withdrawn by hand while the run is still the newest red
  one is not admitted again (the API refuses a withdrawn id) until a newer red run. The agent
  that builds the fix gets the run's URL and head, not its log: the worker token cannot read
  Actions logs. A workflow deleted from the default branch leaves its open item to the kernel's
  own limits.
- **To reverse:** set `redMain.enabled=false`; open triage items are withdrawn by request like
  any item.

## SY-DEC-015 — The table answers a question once; churn and repeats go to a person (2026-11-28)

- **Context:** SORTYARD-252 (SY-V3-CHURN-BOUNDED; origin: harness, not an owner ask; authority:
  owner 2026-11-24 "what I dont want to happen for anything is standing still", INTENTS I62).
  Two live cases. WW-PR-DEPLOY-GATE-INITDB-CAUSE (2026-11-25) went reviewing, fixing, checking
  and reviewing about twelve times; twice fixing hit its repeat-finding limit and the table
  answered resume at once. WALWARDEN-226 and 230 (2026-11-27/28) failed every build: the repeat
  rule sent them to `waiting` on the need "a different answer", which no one owns; at its 24h
  limit the table answered resume, and resume went back to that wait, for ever, holding both
  lane slots. Nothing bounded the table's own answers, and nothing bounded the number of
  rounds: HARNESS-V3 section 3.6 says rounds "stop on evidence of repetition, never on a count",
  and the fixing limit did exactly that.
- **Choice** (`src/sortyard/kernel/item_states.toml`, `src/sortyard/kernel/item.py`):
  1. The table's own answer is given to a question (the state the item came from, the cause,
     the outcome and the action; not the detail, which changes with each finding) once in the
     item's life. Policy and the item's own default are not limited by this.
  2. `fixing` carries a round budget: `rounds = 6` on its repeat-finding limit. The seventh
     time the item enters fixing with a finding since a person last decided, the limit passes at
     once with the cause `rounds`, and the decision gets the action `narrow-or-split`. The table
     does not answer a question of cause `rounds`; a policy rule may.
  3. The table does not answer a question that comes from the wait on "a different answer".
  4. Each of those, like a decision that repeats straight after the same answer, gets the
     decision's on-repeat answer. In the shipped table that is now `escalate`, to the new state
     `escalated`: owner `person`, a wait on a named need (limit 24h; default: re-arm), reason
     `person-must-answer`. Entering it writes one escalation Event per stay
     (`sortyard.lane.runtime`), and the tracker view shows the state, owner and reason. Its
     owner dispatches nothing, so no model is called. Every way into it (a policy that answers
     `escalate` included) records the need and the question a person must answer; a request the
     table answers, which resumes the same stay, writes no second Event. A person answers with a
     decision request, as for any change; the shipped policy grants an operator's withdraw and
     recheck. Only a request policy grants starts the round budget again: a request the table
     answers (the red-main observer's evidence, a resume no rule grants) does not.
  5. These rules hold for a table of version 2 and later. The shipped table is now version 2; an
     item started on version 1 keeps the rules it ran on (next point).
- **Departures, recorded:** the round budget is a count, which section 3.6 rules out; the ticket
  asks for it and the live case shows rounds that each find something new can still loop. The
  "a different answer" wait of section 3.1's repeat rule is replaced, in the shipped table, by
  the person's wait. The numbers (6 rounds, 24h before re-arming the escalation) and the
  question key are the build team's and provisional: each is one value in the data file or one
  line in the workflow.
- **Consequences:** an item can no longer reach a decision more than once for the same reason
  with only the table answering. An escalated item holds its lane slot until a person answers
  (as any wait does). Items started before this change keep the table they started with
  (`from_record`), version 1, and with it the rules they ran on: their histories replay under
  the new code on the path they took (`tests/item_v1.py` is the code before this change, and a
  test replays its histories of both live cases under the new code). They are not bounded by
  this change: WALWARDEN-226 and 230 still need a person's withdraw or recheck by request.
  `tests/test_item_workflow.py`, `tests/test_state_table.py` and
  `tests/test_lane_runtime.py` hold the behaviour.
- **To reverse:** set `on-repeat = "wait"` and remove `rounds` in the table; the once-only rule
  is the `escalate` condition in `item_workflow`.

## SY-DEC-016 — A review that is never given is decided, not redispatched for ever (2026-11-28)

- **Context:** SORTYARD-251 (SY-V3-REVIEW-BOUNDED; origin: harness, found by the independent
  review of sortyard PR 57; authority: owner 2026-11-24 "what I dont want to happen for anything
  is standing still", INTENTS I62). HARNESS-V3 section 3.1 gives `reviewing`'s default as
  "dispatch the reviewer again", and the table shipped it as `redispatch` with no count. A
  reviewer whose answer is never a valid verdict was dispatched every 30 minutes for ever, a
  model call each time, and nothing was asked: the class SY-DEC-009 closed for `merging`.
- **Choice:** `default = { retry = 2, then = "decision", action = "review-failed" }` in
  `src/sortyard/kernel/item_states.toml`: the reviewer is dispatched again twice (each told the
  action), and a review still not given after three half hours goes to the decision with the
  action `review-failed`. The decision's table default is `resume`, which starts a fresh stay
  in `reviewing` with a fresh retry budget: three more dispatches. The same question then
  reaches the decision a second time, and the table does not answer it again: the item is
  escalated to a person (SY-DEC-015). With the shipped policy, a reviewer that never answers is
  dispatched six times over three hours before a person is asked, and not again after.
  A default that dispatches the owner again with no count (a redispatch, or a move back to the
  state itself) is kept only for a wait on a named need (today `escalated`), which an outside
  event ends; the table's header states that as a rule and `tests/test_state_table.py` holds
  both for the shipped table.
- **Departure, recorded:** section 3.1's wording has no count. The number 2 is the build team's
  and provisional; it is one value in the data file. No kernel code changed.
- **Consequences:** a reviewer that fails once and answers on the redispatch moves on as before.
  Items started before this change keep their table (`from_record`) and its unbounded
  redispatch. `tests/test_item_workflow.py` and `tests/test_state_table.py` hold the behaviour.

## SY-DEC-017 — A model account out of capacity parks the item until the reset (2026-11-28)

- **Context:** SORTYARD-258 (SY-V3-MODEL-CAPACITY-WAIT; origin: harness, the build lead, not an
  owner ask). A worker whose Claude Code account had hit its weekly limit failed in minutes; the
  kernel read the failed Job as no outcome, so the item spent the state's limit, a retry, two
  decisions and a repeat-wait, holding its lane slot (the walwarden lane, 2026-11-27/28). The
  ticket fixes the outcome; the numbers below are the build team's and provisional.
- **Choice:**
  - The agent command exits 75 (EX_TEMPFAIL) with `{"capacity":{"reset":...}}` as the last line
    of its own standard output; `sortyard-worker push` reports `capacity` with the reset (null
    when it is not an ISO 8601 time with an offset) and pushes nothing. The worker entry point
    now keeps the command's attested answer in every mode, not only in a review.
  - building, fixing and reviewing map `capacity` to `waiting` in the state table. The need
    `model-capacity` sets the wait's limit (`sortyard.kernel.preflight.capacity_wait`): the
    reset plus a **5 minute margin**; **1 hour** when no reset can be read; never more than
    **7 days**; a reset already passed waits the margin alone. The need also says what the
    passing of its limit stands for (`at_limit = "closed"` in its detail), so the item returns
    to preflight on its own durable timer: no decision, no retry spent, no repeat-wait. This is
    the one change to the generic workflow (three lines in `sortyard.kernel.item`): a by-need
    wait whose need names an outcome of the state takes that outcome at its limit.
  - **One escalation Event per lane episode**, not per item: the record step of a transition
    into a wait on model-capacity appends an escalation whose id is fixed by the tenant, the
    lane and the reset the worker gave (the hour the wait ends when none was given), so the
    first item of the lane to record it writes it and the rest append nothing. It names the
    lane, the reset and the end of the wait.
- **Its cost, accepted (build lead, 2026-11-28; capacity episodes are rare):** a fix or a review
  that meets the limit returns to preflight like a build, as the ticket says, and preflight's
  `ready` leads to building. The item is built again from its base branch: the work of the fix
  round is lost and the pull request's branch is replaced by the new build. **Follow-up option:**
  a `waiting` exit back to the stay the item came from (fixing or reviewing), which the loader
  would have to allow (today only a decision state may name `@origin`).
- **Review of sortyard/sortyard#59 (2026-11-28):**
  - The wait ends at the absolute `until` fixed when the result was seen (`_limit_for` takes a
    need's `until` before a duration), so an outcome delivered late does not lengthen it.
  - `close_gap` tells only the items that still wait on that gap item, so a retried close cannot
    end a later wait of another kind (model-capacity) early.
  - `push` gives the reset back in UTC in one short form; `at_limit` counts only when it equals
    one of the state's outcomes (any other JSON value is no outcome).
  - **Rollout:** an item keeps the table it started with. Items admitted before the release
    that carries this record have no `capacity` in building, fixing or reviewing; for them the
    outcome is one the state does not have, so they keep today's path (the limit, the retry,
    the decision), with no defect. Live workflows are not migrated. WALWARDEN-226 and
    WALWARDEN-230, waiting since 2026-11-27, are handled by hand after the reset.
- **Alternatives considered:** the need's observer look answering `closed` once the reset
  passed (no workflow change, but a stop that depends on the observer running, and a backstop
  limit after it); a separate state for capacity (the ticket names `waiting`).
- **To reverse:** remove `capacity` from the three states' `next`; a capacity result is then an
  outcome the state does not have, and the state's limit and default apply as before.

## SY-DEC-018 — The Walwarden release workflow canaries on Container Apps revisions (2026-11-28)

- **Context:** phase 2 of HARNESS-V3 (SORTYARD-245 to 250; origin: owner, phase 2 of the plan).
  Section 3.4 names Argo Rollouts for the canary, but Walwarden runs on Azure Container Apps
  (walwarden-web and walwarden-docs), not on Kubernetes, and its deploy.yml builds, migrates and
  promotes on every push to main. The plan leaves the mapping open, so the build lead ran one
  bounded design consult (Fable, 2026-11-28) and records its answer here. Provisional until the
  phase 2 exit evidence (SORTYARD-250).
- **Choice:**
  - Both apps move to multiple-revision mode. A release is a new revision at zero traffic with
    the label `canary`, probed at its label URL by the independent prober (SORTYARD-247), which
    asserts the commit served (`WALWARDEN_COMMIT_SHA`). No weighted canary traffic.
  - Promote and rollback are traffic changes on both apps together (both or neither), made by
    the release worker through ARM (`configuration.ingress.traffic`). A failed canary loses its
    label and the revision is deactivated.
  - Revisions are created by walwarden's deploy.yml (build, `prisma migrate deploy`, template
    apply), started by the release workflow by `workflow_dispatch` with `stage=canary` and the
    sha. One walwarden repo variable, `RELEASE_OWNER` (`deploy-yml` or `sortyard`), says who
    promotes: deploy.yml's promote and live jobs run only for `deploy-yml`, and the release
    worker refuses any traffic change unless it reads `sortyard`. No dual-write; moving back is
    flipping the variable.
  - Migrations run before the canary and must be expand-only (section 3.4, rule 8): the canary
    stage refuses a release with a destructive migration. A failed canary leaves expand
    migrations applied; nothing is migrated down.
  - The release code is `src/sortyard/release`, its own Temporal workflow on the same engine with
    its own task queue and Deployment. The kernel does not import it, so it is not counted
    (criterion 10, SY-DEC-010). It shares the engine module and reaches items through the API, as
    the red-main observer does (SY-DEC-014). Section 4 of the plan calls the release workflow
    kernel, so the day-28 verdict reports both sizes: counted kernel, and kernel plus release.
  - The release worker runs in aks-obs-01, namespace `sortyard`, under a user-assigned managed
    identity federated to its service account, with a custom role scoped to the two container
    apps (read, write, revisions read, activate and deactivate). ARM has no traffic-only action,
    so `write` is whole-app write; recorded as a limit. The GitHub App needs `actions: write` and
    variables read on walwarden.
  - The phase 2 broken-change drill runs on scratch apps (`walwarden-drill-web`,
    `walwarden-drill-docs`) from the same template, with no custom domains, under a separate
    product config, from a branch that is never merged. The port refuses any app not named in its
    product config.
- **Alternatives considered:** weighted canary traffic (real users on an unproven release, and at
  one or two replicas the prober is the only analysis); building in the release worker (it would
  duplicate the deployer identity's Key Vault, ACR and deployment rights in the kernel's
  cluster); running on the walwarden-deploy runner (lease timers and rollback would hang on a
  product CI runner, and the prober must be independent of product CI); a flagged zero-weight
  revision on the production app for the drill (the drill is the first proof that zero weight is
  safe).
- **Safety rules (from the independent review of PR 63):**
  - *Pinned traffic.* Before the first release under `sortyard`, both apps pin 100% to their
    known-good revision by name (no `latestRevision` rule). Every canary template apply passes
    those pins in, so a new revision never gets traffic by becoming ready. Zero weight is
    enforced by naming revisions, never by "latest".
  - *Not atomic, so reconciled.* ARM updates one app at a time, so "both or neither" is a
    target, not a transaction. Before the first write, the release workflow records the intended
    traffic of both apps durably (workflow state). It then writes and re-reads until both apps
    match. A worker restart resumes from the record and converges. A failure after the first app
    switches rolls that app back to its recorded previous target. The one permitted intermediate
    state is the switch window, with web and docs on different releases; it is recorded with its
    start and end. The phase 2 drill injects a failure after the first update and checks the
    final targets after a worker restart.
  - *Handover and serialization.* `RELEASE_OWNER` alone is not a lock. The flip to `sortyard` is
    a handover: after the flip, the release worker makes no write until no deploy.yml run for
    walwarden is queued or in progress (GitHub API). The flip back waits until no release
    workflow is in a write step. Per product, one release workflow holds the write turn. It never
    dispatches a canary apply while a promote or rollback of that product is in flight, and
    canary applies run under one deploy.yml concurrency group. The apply takes the current
    recorded targets as inputs, so it cannot overwrite a traffic change.
  - *An isolated drill path.* Scratch app names alone do not isolate the drill. The drill needs:
    an explicit deploy.yml stage (`stage=drill`) that the dispatch classifier allows from a named
    branch; a separate GitHub environment; an identity scoped to the scratch apps only; and a
    scratch database, not the production Key Vault connection string. These are walwarden-repo
    changes, listed with the other walwarden prerequisites on SORTYARD-246 and 250.
- **Not verified here:** whether walwarden-web does background work at start that a zero-weight
  revision would perform against production data; whether aks-obs-01 has the OIDC issuer and
  workload identity enabled.
- **To reverse:** finish or roll back any release in flight, deactivate canary revisions, run
  the handover (no release workflow in a write step), then set `RELEASE_OWNER=deploy-yml`.
  deploy.yml promotes as before: its promote pins the new revision by name at 100%, and the
  `traffic` parameter returns to latest-revision only after no canary revision is active.

## SY-DEC-019 — An escalated item gives its slot back and ends at its limit (2026-11-28)

- **Context:** SORTYARD-262 (SY-V3-ESCALATION-FREES-SLOT; origin: harness, coordinator
  2026-11-28; authority: INTENTS I68, I42, I62). The escalated state of SY-DEC-015 dispatched
  nothing but kept the item's lane slot, and at its 24h limit re-armed: a wait on a person held
  the lane still, for ever. WALWARDEN-226 and 230 hold both walwarden slots the same way on the
  version 1 table.
- **Choice** (state table version 3; `src/sortyard/kernel/item.py`, `lane/runtime.py`,
  `kernel/admission.py`, `kernel/decision_policy.toml`):
  1. Entering a person's state on a version 3 table, the record step deletes the item's slot
     grant, so the next queued item can be dispatched.
  2. A decision from that state whose answer sends the item back to work (rebuild, recheck,
     wait) goes to `admitted` first and on to the answered state once the scheduler dispatches
     it again: the item never works without a slot. An answer that ends it (withdraw) or keeps
     it with the person does not.
  3. escalated's default is `{ to = "decision", action = "unanswered" }`, and the shipped policy
     answers that question `withdraw`: the stop contract's default, recorded with the
     escalation's question. It is in the policy, not the table, because the decision state's
     table default is one answer for every question.
  4. The item's filer admits the work again under a new id with `replaces` naming the withdrawn
     one: the links of the items it blocked move to the new item in the admission transaction.
     Refused unless the replaced item ended unmerged and the new item's own blockers do not
     already wait on it (which would make it wait on itself).
  5. All of it holds for a table of version 3. Items started on version 1 or 2 keep the rules
     they ran on; replay tests of a version 1 and a version 2 history hold that.
- **Not here:** re-filing is the filer's step (for walwarden, whatever admits its items). Until
  it re-files with `replaces`, the items the withdrawn one blocked stay queued, named in the
  queue's `ended_blockers` and in getItem's `blocks`. The kernel cannot write the new spec.
- **Kernel size:** `InMemoryGapRegistry` moved from `sortyard.kernel.preflight` to
  `tests/gap_registry.py`. Nothing the kernel runs used it (the service runs `PgGapRegistry`);
  it is the contract tests' reference implementation. The state table's record round trip was
  written more compactly. No behaviour, spec line or test was dropped.
- **To reverse:** set the table back to version 2 (escalated re-arms, keeps its slot); remove
  the policy rule; `replaces` is optional and changes nothing when not given.

## SY-DEC-020 — The release queue: newest merge wins, the canary stage is dispatched (2026-11-28)

- **Context:** SORTYARD-245 (SY-V3-RELEASE-QUEUE; origin: owner, phase 2 of HARNESS-V3, section
  3.4 steps 1 and 2), as amended by its 2026-11-28 comment and SY-DEC-018: the release workflow
  does not build; it dispatches walwarden deploy.yml's canary stage. What SY-DEC-018 left to the
  build is recorded here.
- **Choice** (`src/sortyard/release/`):
  - One release workflow per product on the kernel's engine, id `sortyard-release-<product>`,
    task queue `sortyard-release`, configured by `products/<product>.toml` (walwarden first).
    One id per product is one workflow per product, and it makes one release at a time: that is
    the product's write turn. Before it dispatches, no run of the product's deploy workflow may
    be queued or in progress (GitHub API), which covers SY-DEC-018's handover and its one
    concurrency group; a turn not free within `turn-limit-seconds` fails the release.
  - Merges reach it as signals from a watcher (`service.py`) that reads the head of the branch;
    the engine keeps the signals that arrive while a release runs, and the workflow releases the
    last one. The release walks first parents from its commit back to the last release that
    succeeded, so a merge the watcher never saw, and the superseded ones, are named in it; the
    commits of failed releases since are carried into it. A release's items are the merged pull
    requests of those commits (GitHub's pull requests of a commit). The walk reads `walk-page`
    commits per step (default 100), as many steps as it takes, so a backlog larger than a page
    still releases and names every merge. Only a hard cap, `walk-cap` commits in all (default
    1,000), stops it short: the release fails as incomplete, before any dispatch, with the
    reason recorded, and the last success does not move, so no item drops out of the records.
    A commit signalled again is dropped from the merges taken; a newer one beside it still
    releases.
  - The dispatch is `workflow_dispatch` on the configured ref with `stage` and `sha`, asking for
    the run's id (`return_run_details`): `ref` must be a branch or a tag, so the candidate goes
    in the `sha` input. One attempt: a second dispatch would start a second run.
  - The write turn is free only on a read made before its deadline.
  - A run names its images in annotations titled `sortyard-release-image` (message: the site, a
    space, the image reference pinned by digest), read through the run's jobs. A release
    succeeded only when the run concluded `success` and every configured site named exactly one
    digest-pinned image, read from every page of the run's jobs and their annotations (more
    than ten pages fails the read; two references for one site fail the release). Anything else (a step out of attempts, a limit passed, the run not
    successful, an image missing) fails the release; nothing is retried, and the next merge
    releases.
  - The release record (commit, candidates, superseded, carried, items, run, images, outcome,
    reason, times) is the input of the record step, so it is in the engine's history; the
    service's recorder also writes it to its log as one JSON line.
  - `src/sortyard/release` imports `sortyard.engine` (SY-DEC-018: it shares the engine module)
    and `sortyard.lane.github` (the GitHub App client, rather than a second copy of it). The
    kernel imports nothing of it; `tests/test_kernel_size.py` holds both.
- **Gaps from the spec, and why:**
  - "Since the last live release": nothing is live yet (promote is SORTYARD-246 onwards), so
    the walk ends at the last release that *succeeded*. When promote lands it should end at the
    last promoted one.
  - The first release of a product names only its own commit: there is no earlier release to
    walk back to.
  - The workflow never ends, and the engine boundary has no continue-as-new, so its history
    grows by one release's events per release: 38, measured on the test engine. Temporal's
    default history limit (51,200 events, a warning from 10,240; server defaults, not checked
    on the estate's engine) is then about 1,300 releases away. A boundary primitive to roll the
    history over is a follow-up.
  - Walwarden's deploy.yml has no `stage` or `sha` input and writes no image annotation today,
    the GitHub App lacks actions write on walwarden, and nothing deploys the service: follow-ups
    (SORTYARD-246 and 250 list the walwarden prerequisites).
- **To reverse:** stop the service and terminate the product's release workflow; deploy.yml
  keeps deploying on push while `RELEASE_OWNER` is `deploy-yml`.

## SY-DEC-021 — The backlog is its own record, ranked until admission (2026-11-30)

- **Context:** SORTYARD-273 (SY-BACKLOG-ENTRIES; origin: owner, INTENTS I94, 2026-11-30:
  Sortyard keeps its own backlog, and Plane is at most an optional import). The kernel holds
  admitted items (`sortyard.item`, `item_spec`, `item_run`); work not yet admitted had no home
  in Sortyard. Admitting an entry is SORTYARD-274.
- **Choice** (migration `0006_backlog_entries.sql`; `src/sortyard/api/handlers.py`; six
  operations in `spec/openapi.json`):
  1. A backlog entry is its own pre-admission record, `sortyard.backlog_entry`, not the Phase-1
     Task. Task's claim and execution-binding states belong to the conductor model the kernel
     replaced, and its `lane_id` names Phase-1 Lane objects, not kernel lane capability files.
     An entry holds what admission takes (title, spec, lane, repository, base, risk tier,
     blocked_by) with lane, repository, base and risk tier allowed to be unknown yet; its id is
     the id its item is admitted under, so it must be one an item can take and not an existing
     item's. Like items, it has no §3 schema: typed columns, an API-defined response shape
     (`BacklogEntry`).
  2. Rank orders only a project's open entries. Links stay the only ordering of admitted items
     (company/HARNESS-V3.md section 3.2 in noncelogic/meta-harness: "links are the only
     ordering (owner, Nov 22)"); once admitted, an entry's rank orders nothing. Rank is a
     number written under a per-project advisory lock (as admitItem locks links): a new entry
     goes to the bottom, a move takes the midpoint of its new neighbours, and when they are
     closer than 1e-6 the project's open entries are renumbered in their order first (the
     ledger Event says how many). Ties, which the lock prevents among open entries, fall to the
     id, so the order is total.
  3. Every write is an AuditLog entry and a ledger Event (object kind `backlog_entry`). Admin and
     operator write within their scope; every reader of items reads; a grooming agent creates
     in its own project and does not rank, change or drop (the ticket's role rule, narrower
     than a grooming agent's Task rights); a grooming token confined to no project creates
     nowhere. Creating an id again is compared with the body the entry was created with (its
     sha256, stored as `created_hash`), not with the entry as since changed: the same body
     answers 200 with the entry as it is now, any other body 409. A drop's reason is in the
     audit entry and in the ledger Event's facts.
  4. Plane import lives outside this repository (HARNESS-V3 section 4, rule 1: the kernel
     imports nothing of ours). An imported entry names where it came from in `source` (free
     text, `plane:WALWARDEN-12`); nothing in `src/` or `charts/` knows Plane.
- **Not here:** admission from an entry (SORTYARD-274: it builds an `admission.Admission` from
  the entry and marks it `admitted`; until then nothing sets that state). `blocked_by` is
  stored as given and resolved at admission, so an import can name entries in any order.
  The spec is stored as written; admission checks it. An entry has no `needs` or milestone:
  admission's defaults apply unless SORTYARD-274 adds them.
- **To reverse:** stop routing the six operations; the table is unread by the kernel and can
  stay or be dropped by a later migration.
- **Landed since:** admission from an entry (SORTYARD-274, `admitBacklogEntry`) and the
  command line `sortyard-backlog` (SORTYARD-275; README, "Backlog").

## SY-DEC-022 — A repository's GitHub calls are made as the App that names it (2026-12-01)

- **Context:** SY-GITHUB-APP-PER-REPO (backlog entry `sy-github-app-per-repo`, project
  sortyard). The on-prem kernel must act on sortyard/sortyard as the sortyard org's own App
  (`sortyard-kernel`, installed only there), while the estate lanes keep the conductor App.
  The kernel had one App.
- **Choice:**
  1. `kernel.github.apps` (and `SORTYARD_GITHUB_APPS`, the JSON the chart renders from it)
     names more Apps, each with the repositories it serves: `owner/name` or `owner/*`. A
     repository's calls go to the App whose entry matches it, an exact name before `owner/*`
     (names compare without case, as GitHub's do), else to the default App. Two Apps naming
     the same entry is refused at render and at start; so is an App without its id or key.
  2. The router (`sortyard.services.github_apps.Apps`) implements the lane's `GitHub` port and
     holds one client per App. It lives in `sortyard.services`, not in a counted package
     (SY-DEC-010): it is deployment wiring, and the lane adapters see only the port.
  3. The default App's settings and values are unchanged: with no `apps` the chart renders
     the same manifests and the services behave as before.
- **Not here:** the release queue (`sortyard-release`) keeps one App.
- **To reverse:** leave `kernel.github.apps` empty.

## SY-DEC-023 — The console renders A2UI views with shadcn/ui components (2026-12-01)

- **Context:** DESIGN.md §6 (the pane of glass) and MILESTONES.md Phase 2 ("read-only glass")
  get their first code; owner intent I96 (Sortyard ships its dashboard).
- **Choice:** Views are A2UI (a2ui-project/a2ui, formerly google/A2UI, Apache-2.0) protocol
  v1.0, "current" in `specification/versions.json` since 2026-11-06 (v0.9.1 previous, v0.8
  deprecated), rendered by `@a2ui/react` 0.16.1 with `@a2ui/web_core` 0.16.1 (npm 2026-11-23;
  they render v0.9, v0.9.1 and v1.0); versions are pinned exactly. json-render
  (`@json-render/*` 0.23.2, 2026-11-19) is not chosen: its catalog is a Zod (TypeScript) schema,
  and the Sortyard API, which is Python, must validate a saved view before storing it, whereas
  A2UI's catalog and messages are JSON Schema, which the API already validates with
  jsonschema. assistant-ui (`@assistant-ui/react` 0.15.38, 2026-11-22) is a chat runtime, not a
  view format; MCP Apps (`@modelcontextprotocol/ext-apps` 2.0.4, 2026-10-27) ships HTML into an
  iframe, which is code, not data. Components are shadcn/ui (CLI shadcn 4.23.1, 2026-11-25)
  copied into `console/src/components/ui`, styled with Tailwind to the legacy console's Card
  look (k3s-harness control-plane/console: components/ui/card.tsx, badge.tsx, app-shell.tsx);
  shadcn's Trace and Code Block (changelog 2026-10-14) and the AI Elements Confirmation pattern
  are copied in where later entries use them: AI Elements is copy-in patterns with no package,
  and replaces AI SDK Elements (npm `ai-elements` 1.9.1, 2026-10-14), which shadcn will
  deprecate. The A2UI basic catalog is never registered (its Text renders markdown).
- **Toolchain:** `console/` holds the source (Vite, React 19, TypeScript, Tailwind 4, Vitest,
  `package-lock.json`, exact versions). `npm run build` writes `src/sortyard/console/static/`
  (index.html and hashed assets, each with a `.gz` sibling) and `MANIFEST.json`: the sha256 of
  every built file and `source_digest`, the sha256 over the console/ sources and
  package-lock.json. pyproject package-data ships `static/`.
- **Checks (no workflow change):** `tests/test_console_bundle.py` (every run, seconds) holds the
  committed files to MANIFEST.json, `source_digest` to the current console/ tree, and the
  gzipped total of everything shipped to 400 KiB. `tests/test_console_build.py` runs `scripts/console-ci.sh`,
  which, only when console/ or static/ differ from the base (merge-base with origin/main, HEAD^
  on main; no base, as in a shallow clone, counts as changed), runs `npm ci`, `npm run build`,
  `npx vitest run`, then compares the rebuild (made in a temporary directory) with both the index and the
  working tree under `static/`, and fails on any file there the index lacks, ignored ones
  included (an ignored `static/.DS_Store` alone also triggers the rebuild). With npm missing the
  test skips with the reason; with `CI=true` it fails. Node and npm come from the machine.
- **Measured:** `scripts/console-ci.sh` end to end took about 3.5 s here (warm npm cache, the
  placeholder page; the first build is `vite build` in about 0.1 s), far under the 3 minute
  limit that keeps `test` near its ~10 minute budget. The shipped gzipped total, counted as the test does (each file at its .gz sibling's size), is 199,524 bytes, about 195 KiB.
- **Not here:** no API route serves the page (it is a placeholder frame), and `@a2ui/react` is
  pinned but not yet imported.
- **To reverse:** delete `console/`, `src/sortyard/console/`, the two tests and the script.

## SY-DEC-024 — One full review per item; every later review verifies (2026-12-03)

- **Context:** The estate's review rule (owner intent I74, the standing rule since) is one Codex
  review, fix its findings, merge, no re-review. The kernel did otherwise: `reviewing` ran a full
  review of the whole diff on every round, so each round could find new edges and an item had no
  end. Evidence, 2026-12-02: sy-console-shell (sortyard/sortyard#114) and
  sy-fix-brief-check-output-10 (#110) both had green CI and reached the 12-round cap on review
  findings that were new each round (session edge cases; unbounded sizes and times), and both
  were narrowed and re-admitted by hand. The coordinator ruled on the review rule the same day.
- **Choice:** State table version 4 (`sortyard.kernel.item`; versions 1 to 3 replay on their
  own rules: the workflow takes the new path only when `table.version > 3`).
  1. The full review counts as spent only when it gives a verdict (approved or findings) that
     carried everything it found. A capacity wait, a passed limit, an unreadable result, or a
     result that dropped findings to fit (`dropped`) leaves the next reviewing stay a full
     review. The verdict's findings are the item's recorded set, which the workflow holds and
     writes into each reviewing stay's detail (`recorded`: none for the full review).
  2. Every later reviewing stay is a verify round. Its brief (`brief`, mode review, in
     `sortyard.lane.worker`) names the head checking found green, lists the recorded findings
     in order, and asks for each whether that commit fixes it, and for anything else noticed,
     with its kind (security, data-loss or other).
  3. A version 4 review is pinned to the head checking found green: the worker checks out
     exactly that commit (fetched by its id if the branch has moved), and if the branch is not
     at it when the agent ends it reports `moved`, which the table sends back to `checking` for
     the new head; no verdict for a stale commit is used. The launcher takes a result only for
     the pinned head, and for a verify stay only a verify report (a full review's result there,
     or a verify report for a full review, is no reply). Version 3 reviews are not pinned.
  4. The worker returns, per recorded key, "1" (reported fixed) or "0" in `fixed`, and the new
     findings in `new`; it drops no recorded key, and makes every finding key unique (among the
     answer's and against the recorded ones). The workflow decides (`_verified`): approved only
     when every recorded key is reported fixed (one not answered is not fixed) and no new
     finding is security or data loss. Such a one blocks, leads the fix round's findings (so the
     repeat-finding limit sees it) and joins the recorded set.
  5. Any other new finding is noticed and does not block the merge. The verify report and the
     noticed findings are kept on the reviewing stay's own run as it closes (`left_detail` of
     the next transition; migration 0010), with the count of ordinary ones that did not fit
     (`noticed_dropped`). Nothing is filed from the kernel: filing them as backlog entries is
     sy-review-findings-filed, a separate backlog entry.
  6. The verify result fits the 4,096-byte termination message by construction
     (`sortyard.services.worker`): one byte per recorded key (at most 1,000; a key past that is
     not answered, so not fixed), and new findings in 300-byte slots (key and a text clipped to
     180 bytes as JSON), security and data loss first. Blocking ones that find no slot are
     counted (`dropped`) in the last one, which blocks; and since the record is then not whole,
     the next reviewing stay is a full review, so the overflow is never cleared by a verify
     answer.
- **Not here:** the first review's depth, the repeat-finding limit and the round budget are
  unchanged; on version 4 they bound verify rounds that keep a recorded finding open.
- **Deploy:** a lane's worker image runs `sortyard-worker`; one older than this change cannot
  read a verify answer (its result fails, and the stay ends at its limit and default), so a
  lane's image is rebuilt from this change before its items reach a verify round.
- **To reverse:** set the table's version back to 3 for new items; items already on version 4
  keep the rules they started on.

## SY-DEC-026 — The kernel size is measured for the verdict, not gated per change (2026-12-03)

- **Context:** SY-DEC-010 put the HARNESS-V3 win criterion 10 figure (the hand-written kernel
  under 5,000 lines) into `tests/test_kernel_size.py` as a test every pull request had to pass,
  and item specs carried "net-zero" line rules on top. The criterion is a whole-project measure
  for the day-28 verdict, written by the harness, not a rule the owner set for each change. On
  2026-12-03 the count stood at 4,999 and the gate held back fix rounds, a refactor whose only
  aim was room, and every item that needed a line; the owner called the limit arbitrary.
- **Choice:** decided by the build team's coordinator (I42/I43).
  - SY-DEC-010 now only defines how the size is measured (what is counted and how), for the
    verdict. `tests/test_kernel_size.py` no longer fails on the figure: the budget test and the
    per-package "no larger than the base" test are removed; the measure and its rules (what is
    counted, what a counted package may import and hold) stay, and `python -m
    tests.test_kernel_size` prints the figure.
  - No item spec or review asks for net-zero lines or a line budget; the review brief says line
    counts are not findings.

## SY-DEC-027 — The shadow conductor and the release side are removed (2026-12-03)

- **Context:** neither runs anywhere. On the estate's install (pegasus, namespace `sortyard`)
  there is no shadow-conductor or release Deployment, CronJob or pod; the estate's values for it
  (estate-gitops `sortyard-onprem/values.yaml`) never enable `shadow`; the release side has only
  its command line, `sortyard-release`, and its one product, Walwarden, has its deploys on hold.
  Code that does not run still has to be read, kept green and carried through every change, and
  it is not proven by anything that runs. The coordinator decided the removal on 2026-12-03.
- **Choice:** removed, each part whole:
  - the shadow conductor: `src/sortyard/shadow/`, `src/sortyard/services/conductor.py` and the
    `sortyard-conductor` entry point (and so the `conductor` entry of the service registry and
    of `/v1/info`), the chart's `templates/shadow-conductor.yaml` and `shadow:` values, and the
    replica's fake Plane and pass log (`replica/fakes/fake_plane.py`, `fixtures.json`,
    `fakes.yaml`, the replica's `shadow:` values);
  - the release side: `src/sortyard/release/` (the prober, its contracts, the release queue and
    its products), the `sortyard-release` entry point and its package data, and its tests and
    fixtures (`tests/fake_site.py`, `tests/contracts/walwarden/`), with the five GitHub
    operations only its port called cut from the vendored GitHub fragment and the fake.
  What is still used moved, unchanged: `provisional_installation`, which the bootstrap command
  uses, is in `src/sortyard/services/api.py`, and keeps the name text it was first stored with
  (the bootstrap compares an existing installation field by field). The replica's smoke test now
  proves what runs: the API's health, readiness and services, the migrations, the engine
  answering the API pod, the kernel rolled out with a replica available, and an operator made by
  `sortyard-api --bootstrap` reading through the API (`replica/read.py`); the lane then reads
  each merged item back through the API.
- **Supersedes:** the shadow conductor of design §8 Phase 1 (SORTYARD-8; no record of its own);
  SY-DEC-018's release code (the release workflow in `src/sortyard/release` and the prober; its
  design for a Walwarden canary on Container Apps revisions stays the record to start from);
  SY-DEC-020 (the release queue). The database keeps its tables and ledger rows: the migrations
  that made `sortyard.decision_log` and the `shadow_*` events are released and immutable.
- **To reverse:** git history keeps all of it; restore the paths above from the commit before
  this one. The legacy estate deployment `sortyard-shadow` (estate-gitops `sortyard/`) is a
  render of chart commit `41f0ff1` with `shadow.enabled: false` and does not follow this chart.

## SY-DEC-028 — Onboarding: install, connect a repository, one starter item to a merge (2026-12-03)

- **Context:** sy-onboard-design-33 (owner intent I99, Sortyard's next capabilities). A new user
  has `docs/install.md` and the replica, then hand-made Apps, hand-written subscription and
  repository settings and a first item they must invent. Seven build entries follow
  (`sy-onboard-status-api`, `sy-onboard-github-app-manifest`, `sy-onboard-connect-repo`,
  `sy-onboard-first-item`, `sy-console-onboarding`, `sy-onboard-quickstart-doc`,
  `sy-onboard-goldfish`); this record settles what they share so they do not each decide it.
  Origin of the 15-minute figure: the harness (the build coordinator's default), not the owner's
  words; it is kept unless evidence changes it. This record is design only and adds no kernel lines.
- **Choice:**
  1. **The path and its bar.** The path is four steps: install (`docs/install.md`, or the
     replica); connect a repository; add a subscription (or a model key); watch one starter item
     reach a merged pull request. The bar is wall time from `helm install` returning to the merge
     of the starter item's pull request, cluster creation excluded: **15 minutes, provisional**,
     the build team's number until the goldfish run (point 5) measures it. The check is
     *continuous elapsed time* from `helm install` returning to the merge, including every wait
     inside that interval (image pulls, the user's own steps, CI, review); nothing inside it is
     excluded, and the doc does not get to move the start. The goldfish report states one of
     three outcomes: *met* (merge within 15 minutes), *missed* (merged, over 15 minutes, with
     the figure) or *not reached* (no merge, with where it stopped). A later record replaces
     the 15 minutes with the measured figure. Wall time, not step count, because waiting is
     what a newcomer feels. *Rejected:* a bar from cluster creation (cloud and
     hardware speed, not ours to bound); a bar of "N steps" (hides a slow step); no bar until
     measured (nothing to build the starter item's size against).
  2. **Connecting a repository with no hand-made App.** GitHub's App-manifest flow: the console
     posts a manifest (name, the permissions the lane needs, the API's callback URL) to
     GitHub, GitHub redirects back with a `code`, and the API exchanges it
     (`POST /app-manifests/{code}/conversions`) for the user's own App: id, private key, webhook
     secret. The id and key are written to the credential store (SY-SECRET-STORE; new slot kind
     `github`, name `app`, so `github/app`, with the id as a file next to the key, never read
     back by the API). The per-repository router of SY-DEC-022 (`sortyard.services.github_apps.Apps`)
     reads Apps from the store as well as from `kernel.github.apps`; an App is bound to a
     repository when the user installs it on it, and an entry in `kernel.github.apps` that
     names the same repository wins (the operator's file over the console), so SY-DEC-022's
     refusal of two Apps for one entry stays as it is. **The extension boundary** stays the
     lane's `GitHub` port (`sortyard.lane.github.GitHub`); the router remains an
     implementation of it in `sortyard.services` (SY-DEC-010), so no counted package learns
     where an App came from. **Install with no App.** The chart today requires an App id and key
     Secret before it renders the kernel (`charts/sortyard/templates/kernel.yaml`), so a user
     with no App cannot reach the console that creates one. The path therefore starts with no
     App: the chart gains a mode (`kernel.github.manifest: true`, set instead of `appId` and
     `appKeySecret`) in which the kernel renders and starts with no App and an empty Apps
     router, the console and `GET /v1/onboarding` are served, and the manifest flow is the only
     thing the user can do until an App exists. Once the credential is stored, the user enables
     the first repository from it (the connect step, point 4's binding). `kernel.github.apps`
     and the required-App rule stay for operators who bring their own. **Store write access.** Registering `github/app` in `sortyard.secrets.slots` is not
     enough, and the Role cannot be one that "creates only that Secret": Kubernetes RBAC cannot
     restrict `create` by resource name. So the store's existing pattern applies unchanged: in
     manifest mode the chart creates the `github/app` Secret (`sortyard-credential-github-app`)
     empty, with `helm.sh/resource-policy: keep`, as it does for the other credential kinds, and
     the API's Role gets `get`, `update` and `patch` on that name through `resourceNames`
     (`charts/sortyard/templates/api.yaml`), never `create` or `delete`. The router reads the
     credential through the store (a Secret filled after start is not mounted). *Rejected:* a
     namespace-wide `create` on Secrets (lets a compromised API mint any Secret).
     **Repository binding.** `github/app` holds App credentials only, and
     the port's `token` takes a repository, so the repository is bound separately: the connect
     step records, in the credential store's own non-secret slot metadata for `github/app`, the
     `owner/name` of the repository the App was installed on (the installation GitHub
     reports back on the callback). **Callback trust.** The callback is not trusted as given:
     the `state` parameter is a single-use value the API issued to that console session and
     checked on return, and the binding is recorded only after the API, as the new App (its
     own JWT), reads the installation and finds it on the account that owns the repository
     and the repository among the installation's repositories, and after GitHub's reported
     installer is checked to be the onboarding user's login. A callback that fails any of
     these binds nothing. That binding is the authority the router and the checklist
     read; it is not a second table and holds no secret. **Probe.** Check (b) is made by the
     router (it holds the key inside the kernel process), by minting a token for the bound
     repository through the port; the API returns only `done` and a `detail` without the key,
     so the key is never read back (write-only custody is unchanged). **Port signature:** one added method,
     `convert_manifest(code: str) -> AppCredentials`, where `AppCredentials` is
     `(app_id: int, slug: str, pem: bytes, webhook_secret: str, html_url: str)` with `pem` and
     `webhook_secret` kept out of `repr` as `Token.value` is. The call needs no installation
     token (the `code` is the credential), so it takes none. **Strict fake:**
     `tests/contracts/github` extended with that one operation (`OPERATIONS` in `extract.py`,
     the fragment re-cut), and `tests/fake_github.py` answers it only for a code it issued once
     and within an hour, and refuses any other call the fragment does not document (the fake's
     existing rule); the contract test holds fake and client to the fragment as for every other
     call. *Rejected:* a hand-made App from a doc (the step users abandon on; it is what this
     removes); a Sortyard-owned shared App (the product would hold every user's installation
     authority and private repositories' reach: against the credential custody rule of
     SY-SECRET-STORE and SY-DEC-022, where each repository's calls are made as the App that
     names it); a personal access token (long-lived, user-wide, not per repository); storing
     the key in the database (credentials live only in the store).
  3. **The first item.** A starter item whose spec changes one file the repository does not have,
     `SORTYARD.md` (a short note on what Sortyard did and how to remove it). Its build is one new
     file, its checks are the repository's own (and cannot fail on a file they do not read, so
     the item cannot break the repository), and its review is a one-file diff and so short
     (SY-DEC-024: one full review, then verifying). The connect step makes a backlog
     entry for it (SY-DEC-021), at the repository's lowest risk tier, with a body that names the
     one path and says to change nothing else. **Lane and admission.** Admission requires a lane
     that declares the connected repository (`src/sortyard/kernel/admission.py`). The connect
     step adds the repository to the starter lane's declared repositories (the chart's lane
     data, `kernel.lanes`, as the operator would; the chart ships one starter lane, with the
     build and review roles the item needs, in manifest mode), and the entry names that lane.
     The transition to a running item is made by the kernel's own admission pass (SY-DEC-021's
     admission of a backlog entry), not by the console or the user; if no lane declares the
     repository the entry stays in the backlog and checklist line (d) is false, saying so.
     **Model credential.** The credential added in step three must reach the build and review
     jobs: the credentials API writes the store, while the worker reads configured Secret
     references. The path depends on one of the two meeting: the worker config names the
     store's model-credential slot as its Secret reference (the store's default Kubernetes
     Secret is the one the Job mounts). Until that is so, checklist line (c) would be true while
     the jobs fail, so the line (c) reads done only when the store's slot is the one the worker
     config references. **CI eligibility.** "Cannot break the repository" holds only where the
     repository's checks run on a Markdown file or are absent by path filter in a way the lane
     accepts; see the open points under sy-onboard-first-item. *Rejected:* a README edit (the file
     exists, so the edit can conflict and review has content to argue about); a tiny
     code change (needs the repository's language and can fail its tests); a dry-run with no
     pull request (proves nothing about merge rights, which is what the user is checking); an
     item the user writes (that is the invention step this removes).
  4. **Onboarding state is computed, never stored.** A read, `GET /v1/onboarding`, answers
     a checklist from existing records: (a) repository connected (the `github/app` binding of point 2, or an
     entry of `kernel.github.apps`, names it); (b) the App reaches it (the router mints a token for that one
     repository now, by the port's `token`; the API reports only whether it could); (c) a subscription or key set (the credential store's
     `describe`/`list` for the model kinds: whether set, never a value); (d) a lane exists
     (the kernel's lane capability files); (e) the first item admitted (an item, past its backlog
     entry, in a running state: the kernel's admission pass has run it); (f) the first item merged (that item's pull request merged, from
     its `item_run`). Each line is `{id, done, detail}`, where `detail` never carries a
     credential value; a line that cannot be read (GitHub down) is `done: null`, not false.
     The console renders the list and holds none of it. Because nothing is stored, nothing
     can be out of step with what the user did by hand. *Rejected:* an `onboarding` table or
     flags (a second copy that drifts when a user connects by file or deletes an item); the
     console's own local state (lost on reload and invisible to the command line).
  5. **The goldfish bar.** A zero-context agent follows only the public docs (README,
     `docs/install.md` and the quickstart), with no repository checkout beyond what the docs
     tell it to clone, no access to this record or the build team's notes, and records the
     time per step, the wall time against point 1's bar, and each place it stopped, guessed or
     needed something the doc did not say (friction). The run happens on a fresh cluster and a
     fresh test repository, and its record is written to `docs/goldfish/` (as
     `phase-1-install-smoke.md` is). A step the agent could not do from the docs is a defect
     of the docs, fixed before the bar is stated as met. *Rejected:* a build-team member
     following the docs (carries context the docs omit); a scripted smoke test alone (the
     replica's smoke test already proves the install; it cannot find a missing sentence).
- **Agrees with:** SY-DEC-022 (the router and its refusal rule are unchanged; it gains a second
  source of Apps); SY-DEC-021 (the starter item is admitted from a backlog entry); SY-DEC-024
  (a one-file diff keeps the item's review short); SY-DEC-010 and SY-DEC-026 (the router stays
  outside the counted packages, and no line budget applies); SY-DEC-027 (the replica's smoke
  test stays the proof of install).
- **Not here:** the console's screens, the wording of the quickstart, and the starter
  item's exact text (each its build entry's); GitHub Enterprise Server hosts (the manifest
  flow is the same there but is not on this path).
- **To reverse:** a repository can still be connected by hand with `kernel.github.apps`; remove
  the manifest route and the store source of Apps and nothing else changes.

### Build entries

Spec amendments each entry needs before it is admitted (the build lead applies them after this
record merges). Detail an entry settles itself is listed as an open point.

- **sy-onboard-status-api:** amend its spec to point 4: `GET /v1/onboarding`, the six lines
  (`repository`, `app_reaches`, `credential`, `lane`, `first_item_admitted`, `first_item_merged`),
  `done` true, false or null, computed from existing records, no new table. Add the operation to
  `spec/openapi.json`. Open: the exact `detail` text and the `item_run` field that says merged;
  how one repository is chosen when several are connected (proposed: the newest). It reads the
  repository binding of point 2 and asks the router for check (b); it never reads the key.
- **sy-onboard-github-app-manifest:** amend its spec to point 2: the `convert_manifest` port
  method and `AppCredentials`; the fragment's new operation in `OPERATIONS` and the fake; the
  store slot `github/app` (kind `github` registered in `sortyard.secrets.slots`, files `id`
  and `key`, `webhook_secret`); the router reading the store as well as `kernel.github.apps`,
  the file winning on a tie; the chart's manifest mode (kernel starts with no App, empty Secret and a Role of get, update and patch by name) and the default store's write path for `github/app`; the repository binding
  stored as slot metadata. It depends on sy-secret-store (merged, #127). Open: the manifest's
  permission list, the callback route, the state parameter's storage and lifetime, and how the installer's login is read for the callback-trust check, when the router re-reads
  the store (per call or on change), the error codes when the code is expired or reused.
- **sy-onboard-connect-repo:** amend its spec: the connect step is the manifest conversion, the
  App's installation on the repository (GitHub's own install page, the link the console shows),
  and then check (b) of point 4; it also makes the starter backlog entry of point 3 only
  when the repository is connected. It enables the first repository from the stored credentials (the install on the
  repository, the binding), adds the repository to the starter lane's declared repositories, and
  names that lane in the entry; the kernel's admission pass (SY-DEC-021) admits it. Drop any
  wording about a hand-made App or a personal access token. Open: the repository's base branch and risk-tier defaults, the lane the entry names,
  how a repository with branch protection that requires a review is handled.
- **sy-onboard-first-item:** amend its spec to point 3: the item adds `SORTYARD.md` and changes
  nothing else; its checks are the repository's own; it is admitted from a backlog entry
  (SY-DEC-021) at the lowest risk tier. Open: the file's text, the item id scheme, what happens
  if `SORTYARD.md` already exists (proposed: the entry is not made and the checklist's line
  says why). The supported CI conditions: the repository's checks either run on a Markdown
  change and pass, or are path-filtered so they do not run; with no check run at all on the head
  the lane's automatic discovery (`src/sortyard/lane/github.py`) leaves the item pending, so
  the spec says either to declare the check names or to require one always-running check.
  The fresh goldfish repository's setup (default branch, a trivial always-running check,
  branch protection, the App installed) is also listed there and in sy-onboard-goldfish. It
  also depends on the worker config referencing the model-credential slot (point 3).
- **sy-console-onboarding:** amend its spec: it renders `GET /v1/onboarding` and starts the
  manifest flow (a form post to GitHub), holds no onboarding state, and handles `done: null` as
  "cannot tell". It depends on sy-onboard-status-api and sy-onboard-github-app-manifest, and
  on SY-DEC-023's A2UI views for rendering. It also shows the state before any App (manifest mode). Open: the layout, the polling interval.
- **sy-onboard-quickstart-doc:** amend its spec: one page, written to point 1's four steps and
  stating the 15-minute bar as provisional until sy-onboard-goldfish; it links `docs/install.md`
  and does not repeat it; it starts from an install with no App (manifest mode). Open: whether
  to say to pre-pull images (the clock still includes them).
- **sy-onboard-goldfish:** amend its spec to point 5: the run follows only the public docs,
  records per-step time, total continuous wall time from `helm install` returning to the merge
  and which of met, missed or not reached it is, and friction, and writes
  `docs/goldfish/onboarding.md`; it is the last of the seven and depends on all the others
  merged. Its finding states the measured figure, and the bar is replaced by it in a
  follow-on record. Open: which agent and model, the cluster to use, the fresh test repository's setup (CI
  conditions of sy-onboard-first-item).
