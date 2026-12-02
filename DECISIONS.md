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
    does not.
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

## SY-DEC-023 — Sortyard is multi-player: extensible authentication, principals and acting identities, shared and personal credentials, two-party audit (2026-12-02)

- **Context:** SORTYARD item `sy-identity-multiplayer-3` (design; origin: owner intent I98, as
  amended: subscription management is live in the dashboard first, Sortyard is multi-player,
  authentication is extensible). DESIGN.md names "auth provider (OIDC)" as installation config
  but only interim operator tokens (`sortyard-api --issue-operator-token`) exist for people.
  Sortyard is open source and depends on no estate identity service (no Appwrite, no other).
  Doc-only: this record changes no code; its "Build entries" section is applied to the backlog
  by the build lead after the merge.
- **Choice:**

  **(1) Extensible authentication.**
  1. An *auth provider adapter* is an extension point in the style of the credential store: a
     port (`sortyard.auth.ports.AuthProvider`) defined in core, adapters discovered as Python
     entry points (group `sortyard.auth_providers`), selected by name in configuration
     (`kernel.auth.provider`, `SORTYARD_AUTH_PROVIDER`, plus the adapter's own settings). Core
     code imports no provider SDK; an architecture-boundary test enforces it. The deployer
     picks the adapter; there is no estate default.
  2. Interface (all a core caller sees):
     - `begin(redirect_uri, state) -> AuthRequest` (adapters with no browser flow raise
       `NotInteractive`; the token-verifying adapter has none) and
       `complete(callback | bearer_token) -> Assertion`.
     - `Assertion` = `principal` (`issuer`, `subject`: the stable pair that is the principal's
       external identity; `display_name`, `email` and `email_verified` as hints only, never
       keys) + `second_factor` (`SecondFactor(asserted: bool, method: str | None,
       at: datetime | None, source: "claim" | "api")`) + `issued_at`, `expires_at`.
     - The adapter verifies signature, issuer, audience, expiry, nonce/state itself and returns
       only a verified `Assertion` or raises `AuthRefused(reason)`. Core never sees an
       unverified token.
  3. **A second factor is required whatever the adapter.** Core refuses a session whose
     `second_factor.asserted` is not true, and refuses to start with an adapter that declares
     it cannot assert one (`capabilities.second_factor = false`). There is no deployer switch
     to waive it. A provider that can only say "MFA is enabled for the user" without saying it
     was used for this sign-in does not count; the assertion must be about this sign-in.
  4. Built-in adapters: **generic OIDC** (the default; discovery document, authorization-code
     flow with PKCE, ID-token validation against the issuer's JWKS) and a **token-verifying
     adapter** for providers that issue signed tokens only (bearer JWT verified against the
     issuer's JWKS URL, with configured issuer, audience, algorithms allow-list). Both take a
     per-issuer **second-factor evidence rule**, which the deployer must configure (there is no
     default rule that accepts anything). A rule is one of: (a) `amr` contains the explicit
     `mfa` value (RFC 8176) *and the issuer is documented to emit it only for a multi-factor
     sign-in*; (b) `amr` lists at least two distinct methods from different factor kinds
     (`pwd` plus one of `otp`, `hwk`, `swk`, `sms`, `fpt`, ...), never one method alone;
     (c) `acr` **exactly equal** to a value in a configured allow-list (OIDC defines no
     ordering of `acr` values, so there is no "at or above"), accepted only when the rule
     records the issuer documentation showing that value is emitted solely after a
     multi-factor sign-in for *this* request; a value an application can merely request, or
     that can appear when no policy applied, is never evidence on its own; (d) a named issuer-specific
     claim or API result with its accepted values listed (as in the table below). A lone
     `otp`, `hwk` or `swk` in `amr`, any `acr` not in the allow-list, and any claim the rule
     does not name are not evidence: refused with the reason naming what was seen.
  5. Per-provider mapping (what reports the second factor; what happens if it cannot):

     | Provider | Adapter | Second factor reported by | When it cannot be reported |
     |---|---|---|---|
     | Firebase Auth | token-verifying, **ID tokens only** (JWKS of `securetoken`; issuer `https://securetoken.google.com/<project>`). Session cookies are out of scope and refused: they use issuer `https://session.firebase.google.com/<project>` and different signing keys, and would need their own rule. **Tenants:** Identity Platform tenants have separate user pools under the same issuer, so the same `sub` can be different people. The adapter reads the `firebase.tenant` claim: the deployer configures the trusted tenant ids (an empty id means the project-level pool); a token whose tenant is not in that list is refused, and the principal's external identity is (issuer, tenant, subject), with the tenant folded into the issuer part (`<issuer>#<tenant>`), so identities from different tenants never merge | `firebase.sign_in_second_factor` (e.g. `phone`, `totp`) present in the ID token; it exists only with Identity Platform multi-factor enabled | Plain Firebase Auth (no Identity Platform MFA) puts no such claim in the token: refused. The deployer must enable Identity Platform MFA, or pick another provider |
     | WorkOS | none built in: WorkOS documents no MFA claim in AuthKit access tokens and no `amr`/`acr` in Connect ID tokens, and its session API exposes no MFA-completion field (the session's `authMethod` says only how the session began) | Not reportable through the built-in adapters; no claim or session lookup is trusted, and MFA enforcement in AuthKit is not evidence | **Refused** on the built-in generic OIDC path (which consumes the Connect ID token, carrying no `amr`/`acr`). Fix: broker the upstream IdP (Entra, Okta) directly as its own issuer, or a deployer-supplied adapter (entry point) that performs WorkOS's documented backend MFA verification (challenge and verify of an auth factor bound to this session) and returns the assertion only after a successful verify; Sortyard builds no such adapter now |
     | Microsoft Entra | generic OIDC (v2.0 endpoint) | The optional `amr` claim must be added to the app registration's ID-token configuration (optional claims; otherwise v2.0 ID tokens may omit it). Accepted value: `amr` contains `mfa` **and** a first-factor method of its own, one of `pwd`, `fido` or `rsa`. A Temporary Access Pass can sign a user in by itself and Microsoft documents it as emitting `otp` plus `mfa` with no first-factor method: a token whose `amr` has `mfa` but none of `pwd`, `fido`, `rsa` (the TAP shape) is refused, because it is one factor presented as two. `ngcmfa`, `otp` or `pwd` alone are not accepted either. The `acrs` claim (Conditional Access authentication context; `acr` carries only `0` or `1` here) is **never evidence by itself**: Microsoft documents that an explicitly requested context id can appear in `acrs` even when no policy applied. It may only be required *in addition to* `amr` containing `mfa`, never in place of it | A tenant with no policy requiring MFA, an app registration without the `amr` optional claim, a token whose `amr` lacks `mfa`, a token whose `amr` is `mfa` with `otp` and no `pwd`/`fido`/`rsa` (Temporary Access Pass), or one whose `acrs` matches the configured context id without `mfa`: refused. Requiring MFA in the tenant alone is not enough; the claim must reach the ID token Sortyard verifies |
     | Google (Workspace / accounts) | generic OIDC (direct) | Google's OIDC endpoint returns `amr` in the ID token when it is enabled for the client and requested. The adapter configuration requests it (the `amr` claim in the authorization request, as Google documents) and the evidence rule accepts `amr` containing `mfa` (emitted for a qualifying multi-factor sign-in); nothing else Google reports is evidence | `amr` missing (not enabled or not requested), or present without `mfa`: refused, with the reason naming what was seen. The deployer enables it for the client, or federates Google behind a broker (Keycloak, Okta, Entra) that asserts the factor itself |
     | GitHub | none by default: GitHub's OAuth is not OIDC for users (the OIDC token GitHub issues is for Actions workloads only), and it reports no per-sign-in second-factor fact | Not reportable | Refused. The same broker route applies (a brokering IdP that federates GitHub and enforces MFA itself). A GitHub-specific adapter is not planned |

     Okta and Keycloak work through generic OIDC (`amr`/`acr` mapped as configured). The table
     is a documented mapping, not a certification: the deployer's evidence rule decides (and must
     satisfy item 4), and the refusal reason names the missing or insufficient claim.
  6. This replaces the interim operator tokens **for people** (the API cutover is build entry 8). Operator tokens stay for
     machine and bootstrap use (first admin, break-glass), are not sessions, and carry no
     principal. Sessions are short-lived and bound to one (issuer, subject); revoking a member
     ends sessions at the next refresh.

  **(2) Principal, acting identity, workspace.**
  1. A *member* is one accountable human **principal**, keyed by (issuer, subject). A principal
     acts directly or through any number of **acting identities** (digital twin, agent). The
     two are separate records: `principal(id, issuer, subject, …)` and
     `acting_identity(id, principal_id, kind, name, rights, revoked_at)`. An acting identity
     always belongs to exactly one principal; the principal answers for it.
  2. **Roles bind to the principal**, never to an acting identity: per workspace, one of
     `owner`, `admin`, `member`, `viewer` (these name rights over the workspace; they do not
     replace the kernel's existing operator/admin/grooming token roles, which stay for
     machine tokens). An acting identity carries a *rights* set that is checked as
     `effective = principal_rights ∩ identity_rights`. It can narrow only: a grant not held by
     the principal is ignored, and a later loss of the principal's role removes it from every
     acting identity at once. Creating an identity with a wider set is refused, not clipped
     silently.
  3. A **workspace** is a team of principals: membership (principal + role), invites (a
     single-use, expiring, role-carrying invite; the invitee must sign in through the
     configured adapter, so a second factor is already required), and removal (ends the
     principal's sessions and revokes their acting identities in that workspace). The last
     owner cannot be removed or demoted. "Member" below always means any human principal in
     the workspace; the role named `member` is written `role=member`.
  4. **Permissions by role** (a role never grants a right on a credential it cannot read):

     | Right | owner | admin | role=member | viewer |
     |---|---|---|---|---|
     | Invite, and the roles an invite may carry | yes: any role | yes: `admin`, `role=member`, `viewer` (never `owner`) | no | no |
     | Change a role / remove a principal | any to any role, last owner protected | only between `role=member` and `viewer` (source and destination both in that set); never to or from `admin` or `owner`, so never a promotion above `role=member` | no | no |
     | Set, rotate, remove **workspace-shared** credentials | yes | yes | no | no |
     | Set, rotate, remove **own personal** credentials | yes | yes | yes | no |
     | Act on another principal's personal credential (read, use, rotate, remove) | no | no | no | no |
     | Start build, fix, review stages | yes | yes | yes | no |
     | View (items, dashboards, logs, the credential list without secrets) | yes | yes | yes | yes |

     An invite never creates a role above the inviter's own, and a role change never moves
     anyone to a role above the changer's own (an admin cannot make an owner or another admin). Owners and admins hold personal
     credentials on the same terms as `role=member`; no role can read any secret back (use is
     by reference, through the credential store). Removing a principal deletes or disables
     their personal credentials in that workspace.
  5. Twins and agent teams are acting identities under a principal. The model admits them
     (`kind` is open); nothing for them is designed further or built now.

  **(3) Workspace-shared and personal credentials (BYOS subscriptions, BYOK API keys).**
  1. Both kinds exist at two scopes: **workspace** (shared) and **personal** (one principal's).
     Sortyard does not police providers' license terms: a workspace may share any subscription
     or key its owner puts in; that is the user's responsibility.
  2. **Settings.** Provider configuration per stage (`d272f7b`) stores only provider, model
     and effort. This record adds two optional settings, stored beside it per stage and per
     item: `credential_pin` (a credential id, by name in the UI) and `credential_kind`
     (`subscription` | `key` | `prefer_subscription`). Both are nullable: *unset* is
     distinct from an explicit `prefer_subscription`. **`credential_kind` resolves by the
     same specificity as pins:** the stage value if set; else the item value if set; else
     `prefer_subscription`. The values are never merged (item `key` with stage unset gives
     `key`; item `key` with stage `subscription` gives `subscription`; both unset gives
     `prefer_subscription`). A pin names a credential and thereby its provider, scope and
     kind, and then overrides `credential_kind` entirely.
  3. **Precedence, for one provider and one stage** (the first step that yields a usable
     credential decides): (a) the **stage** pin; else (b) the **item** pin (the more specific
     setting wins; the two are never merged); else (c) the bound principal's personal credential
     for the stage's provider; else (d) the workspace's shared credential for that provider;
     else (e) none: the stage does not start and the item reports which credential it lacks.
     In (c) and (d), `credential_kind` selects between subscription and key; with
     `prefer_subscription`, a subscription is used if present, else a key, within the scope.
     **An unusable pin never falls through:** a pin that is missing, revoked, expired,
     for another provider than the stage's, personal to another principal, or not permitted
     to the bound principal (role or narrowed rights) stops the stage before it starts with
     the reason named (`pin_missing`, `pin_revoked`, `pin_wrong_provider`, `pin_unauthorized`).
     A pin to a personal credential is valid only for its owner's runs. **A pin must name a
     credential of the run's own workspace** (shared, or personal to the bound principal in
     that workspace), checked on lookup; a credential of another workspace, even one the
     principal can use there, is `pin_unauthorized` with no fall through. There is also no
     silent fall through to another principal's personal credential or to a different provider.
  4. **Binding a run to an actor and principal.** Each stage run is bound once, when the run
     is created, by the first event that applies: *build*: the authorized **start** action
     (a person or acting identity with the start right; the item's admission when admitted
     to start unattended: the binding comes from the standing start authorization in 4.2 of
     (4), never from the system principal); *review*: the authorized **review start** action, or, when review
     starts automatically after build, the actor and principal the build was bound to (4a below); *fix*: the
     authorized fix or retry action, or, when started automatically from a failed check,
     a failed review or a **merge conflict** (the kernel's automatic entry into `fixing`),
     the actor and principal the failed or conflicted run was bound to (4a). The binding (actor, principal) is
     stored on the run and never recomputed. Unrelated item actions (comments, edits to
     other fields, a view, a pin change on another run, a move) never rebind a run or change
     the principal of the next run. Only a start, fix or retry action by an authorized
     principal creates a new run with a new binding; a retry by someone else binds to them
     (and uses their personal credential), and it is audited as such. Unattended runs
     (scheduled, resumed after a restart, automatic retry) reuse the stored binding; if that
     principal has since been removed, lost the start right, or the credential is gone, the
     run is held for an authorized principal to restart, not rebound by the system.
     **4a. What carries forward.** An automatic transition (review after build, fix after a
     failed check, failed review or merge conflict, retry, resume) inherits the *whole* binding: the same acting
     identity, the same principal and the same `standing_authorization_id` (when the run was
     bound through one, with its personal-credential restriction), never the principal alone. Before each such transition
     and each retry, the effective rights are recomputed now as `principal_rights ∩
     identity_rights` (never as of the original start): if the acting identity is revoked, or
     its narrowed rights no longer include the start right or access to the credential the
     resolver would choose (including a pin), or the principal is gone or lost the right, the
     transition does not run; the run is held for an authorized restart, and the hold is
     audited with the reason. A transition can therefore never use broader rights than the
     initiating identity holds at that moment.
  5. **Per stage:** *build*, *fix* and *review* resolve by the rule above using their own
     binding and the stage's provider configuration; a review stage resolves independently of
     the build stage, so a reviewer need not share the builder's credential. *View* (reading,
     dashboards, logs) uses no model credential. The resolved credential's id and scope,
     never its value, are recorded on the stage.
  6. A personal credential is used only on its owner's behalf: an acting identity of that
     principal may use it (within narrowed rights); no other principal's work does.
  7. The BYOS, BYOK and Providers screens ship **workspace-level first** and do not wait on
     this record; the personal scope and the precedence rule land later behind them.

  **(4) Two-party audit.** Every action, every credential use **and every read of a protected
  resource (view: item, run log, dashboard, credential list without secrets; action `read`,
  with resource id, no content)** writes the AuditLog entry with
  both `actor` (the acting identity, or the principal itself when acting directly) and
  `on_behalf_of` (the accountable human principal), plus the workspace and, for credential
  use, the credential id and scope. An action that runs under a run binding also records
  `run_id` and `acting_identity_id` (the run's bound acting identity, or null when the
  principal acted directly), so that two acting identities of one principal are told apart
  even when the same service account executes both runs. Neither field can be empty, for any caller, with these
  exact rules:
  1. **Machine tokens** (conductor, worker, sensor, grooming service accounts) are `actor`
     only. They carry no principal of their own, so each action they take on a run must
     carry the run's stored binding (3.4): the worker and conductor record `actor` = the
     service account, `on_behalf_of` = the principal the run is bound to, and the run's
     `acting_identity_id` and `run_id`; the credential use records the same. The worker receives the binding in the run it is
     given, not from the item's latest activity. A machine action with no run binding that
     is not a pre-run action (2) or on the bootstrap list (3) is refused, not recorded with an
     empty party.
  2. **Pre-run machine actions** (sensors such as the red-main observer, grooming,
     admission of items, housekeeping) happen before any run exists, so they have no run
     binding; they record `on_behalf_of` = the workspace's system principal, a reserved
     non-human record that cannot hold credentials, start stages or have roles; it makes the
     absence of a human explicit and queryable. They never use a personal credential, and
     they may create or admit an item but never start a stage. An item so admitted records
     `admitted_by` = system principal and carries no run binding. To be dispatched it
     acquires attribution in one of two ways: (a) a **standing start authorization**, which only the named principal
     can create: it is that principal's own consent, given in their own session (the principal
     themselves, or an acting identity of theirs holding the right) for the workspace's rule on
     which admitted items it covers, optionally naming one of their own acting identities whose
     narrowed rights then apply. **The authorization never widens its creator:** it records
     the creating identity (null when the principal created it directly) and its rights are
     `principal_rights ∩ creating_identity_rights ∩ named_identity_rights`, omitted terms
     being the principal's. An acting identity therefore cannot omit itself or name a broader
     identity to delegate more than it holds; a grant broader than the creating identity's
     needs the principal's direct consent in their own session, not through an acting identity. An owner or admin can *request* one from a principal, and can
     revoke any authorization, but can never name another principal in it. It covers the
     principal's personal credentials only if the principal says so in the authorization
     (`allow_personal_credentials`, default false); otherwise the resolver skips step (c) for those runs. A stage or item **pin** to a personal
     credential of such a run is not skipped: it is an unusable pin and stops the stage with
     `pin_unauthorized` (3.3), never a silent fall through to another credential. **Several
     authorizations (from different principals, or one principal's several) may cover the
     same item. Dispatch picks exactly one, deterministically: the earliest-created active
     (unrevoked, unexpired) authorization whose rule covers the item, ties broken by lowest
     id; never a union, and never by who acted last.** If that one is later unusable (revoked,
     expired, its principal removed) the run is held, and the system does not move to the next
     authorization, because that would change the audit principal and whose personal credential
     may be used; a new dispatch (a new run) re-selects among the active ones. At run
     creation the run is bound to that (actor, principal) and to the authorization's id; the
     binding stores `standing_authorization_id` beside actor, principal and acting identity, and the
     use is audited as such. Every automatic review, fix, retry and resume inherits the
     `standing_authorization_id` with the rest of the binding (3.4a) and, before it runs,
     re-reads the authorization: revoked or expired, it holds the run; it enforces
     `allow_personal_credentials` and the creator-bounded rights above on the resolver. It
     is revoked or held under 4a like any binding; or (b)
     with no such authorization, the item waits and an authorized person's start action binds
     the run. Without either, dispatch is refused. The system principal never becomes a run's
     principal.
  3. **Bootstrap and break-glass.** First-owner creation and break-glass use an operator
     token, which is not a session. Every such token is issued with a named human, with no
     exception: the issuing command requires `--on-behalf-of <principal>` (a principal id, or
     for the very first owner the identity the operator declares, stored as an unverified
     `declared` principal and flagged as such in the entry; the declaration includes the
     expected `issuer` and either a `verified_email` for that human or, for an issuer whose
     tokens carry no `email_verified` (the generic Entra ID-token path), the `expected_subject`:
     the subject exactly as the adapter reports it, which for Entra is the application-specific `sub`, NOT the directory object ID (`oid`) that Graph and the portal show. It is obtained with a supported probe, `sortyard auth whoami`: the human signs in through the configured adapter with an asserted second factor and the command prints the verified issuer and subject (the same values redemption compares), which the human passes to the operator out of band. The probe creates no principal, session or membership); the token records it and every
     action it takes copies it. A token issued without it is refused at issue. **First
     owner:** the bootstrap call creates the owner membership for the `declared` principal
     and a single-use, expiring claim code, and records `on_behalf_of` = that declared
     principal. The membership has no rights and no session until the declared human signs in
     through the configured adapter with an asserted second factor and presents the code.
     The code is delivered to that human out of band, and redemption succeeds only if the signed-in assertion's issuer
     equals the declared issuer and either its `email_verified` is true with `email` equal to the declared
     `verified_email` (the one place an email hint is compared, once, and never stored as a
     key), or the declaration has `expected_subject` and the assertion's subject equals it exactly (no
     email is read; an absent `email_verified` never counts as true); another MFA-authenticated account presenting the code is refused and counted
     against the code's attempt limit. The verified (issuer, subject) is then bound to the principal, the `declared` flag is
     cleared, and the binding is audited. An unclaimed or expired code leaves no usable
     owner. Operator-token actions are flagged `break_glass` in the entry and are the only
     entries a human can later reconcile.
  4. The ledger Event copies both fields.

- **Rejected options:**
  - *A built-in user database with passwords:* Sortyard would own credential storage and
    recovery; every deployer already has an identity system.
  - *A fixed list of providers in core (SDKs imported):* ties core to vendors and breaks the
    open-source, no-estate-dependency rule; the port plus entry points keeps SDKs out.
  - *Making the second factor optional or per-deployer waivable:* the owner required it
    whatever the adapter; a waiver would make the weakest install the default.
  - *Trusting "MFA enabled" account flags (Google, GitHub) as an assertion:* it says nothing
    about this sign-in.
  - *A GitHub-specific adapter:* GitHub gives no sign-in second-factor fact; brokering covers it.
  - *Roles on acting identities, or an identity that can exceed its principal:* untraceable
    privilege; narrowing-only intersection keeps one accountable human.
  - *Folding the principal and acting identity into one record:* a twin's rights and
    revocation could not be separate from the human's.
  - *Workspace-only credentials:* forces people to share personal subscriptions;
    *personal-only:* defeats shared team keys. Both scopes, personal first, was chosen.
  - *Exempting operator and service-account tokens from attribution (`on_behalf_of` = none):*
    the delegated worker actions and credential uses are where an accountable human matters
    most; an exemption leaves the largest class of actions unattributed. Binding every run to
    a principal, a reserved system principal for human-free work, and a named human for
    break-glass costs one field per entry and leaves no empty party.
  - *Choosing the principal as "whoever last acted on the item":* an unrelated action could
    change whose personal credential the next run uses; bind once at run creation.
  - *Merging item and stage pins, or falling through past an unusable pin:* silently runs
    on a credential the user did not choose.
  - *Accepting a single `amr` method or an `acr` ordering as a second factor:* one method
    can be one factor, and OIDC defines no `acr` order; issuer-specific evidence is required.
  - *Policing license terms in Sortyard:* out of scope and not enforceable; stated as the
    user's responsibility.
- **Not here:** twins and agent teams beyond admitting them as acting identities; the BYOS,
  BYOK and Providers screens (workspace-level, not waiting on this); SCIM or group sync; any
  agent product.
- **To reverse:** nothing here is built. Until the entries below land, operator tokens remain.

### Build entries

Applied to the backlog by the build lead after the merge. Project `sortyard`; each is ranked
ahead of `sy-console-access` and in this order (each depends only on earlier ones); each is small enough for one item. None for
agent products.

1. **`sy-auth-adapter-boundary`**: *Auth adapter boundary and generic OIDC adapter.*
   Outcome: `sortyard.auth` holds the `AuthProvider` port, `Assertion`/`SecondFactor` types,
   entry-point discovery (`sortyard.auth_providers`) and configuration selection; the generic
   OIDC adapter (discovery, code flow with PKCE, JWKS validation, `amr`/`acr`/custom-claim
   second-factor evidence rules per (1).4); a strict fake adapter for tests that fails on any unverified or
   second-factor-less assertion; core refuses a session without an asserted second factor and
   refuses an adapter that cannot assert one. Acceptance test: `tests/test_auth_adapter.py`
   (fake adapter accepted with a factor, refused without; OIDC adapter against a local test
   issuer; refused: a lone `otp`, `hwk` or `swk` in `amr`, an `acr` not in the allow-list or
   merely "higher", an unnamed claim, and no configured rule; accepted: `mfa`, or two distinct
   factor kinds, or an allow-listed `acr`; Entra `amr` without `mfa` refused, **an Entra token with `amr` `["otp","mfa"]` and no `pwd`/`fido`/`rsa` (Temporary Access Pass) refused, `["pwd","mfa"]` accepted; Google: the adapter requests `amr`, `mfa` accepted, `amr` missing or without `mfa` refused**, **including an Entra token whose `acrs`
   carries the configured context id but whose `amr` lacks `mfa` (a requested context with no
   applicable MFA policy)**; WorkOS refused on the built-in OIDC path: a Connect ID token with no `amr`/`acr` is
   refused with the missing-evidence reason; an AuthKit access token is not an input to this path at all) and an architecture-boundary test `tests/test_auth_boundary.py` that fails if any
   core module imports a provider SDK.
2. **`sy-auth-token-adapter`**: *Token-verifying adapter.* Outcome: the built-in adapter that
   verifies bearer JWTs against an issuer's JWKS (issuer, audience, algorithm allow-list,
   expiry, key rotation), with the configured second-factor claim mapping (Firebase's
   `firebase.sign_in_second_factor` documented as the example). Acceptance test:
   `tests/test_auth_token_adapter.py` (valid token with factor accepted; wrong issuer,
   audience, `alg: none`, expired, unknown `kid`, and missing factor each refused; Firebase
   mapping: a session-cookie token (issuer `session.firebase.google.com`) refused; a token with
   an untrusted `firebase.tenant` refused; the same `sub` in two trusted tenants yields two
   distinct principals).
3. **`sy-principals-acting-identities`**: *Principals, acting identities and workspaces.*
   Outcome: `principal`, `acting_identity`, workspace membership, invites and removal, roles
   bound to principals, narrowing-only effective rights, last-owner protection, and one
   `can(principal, identity, action, resource)` rights function (migration and API operations
   in `spec/openapi.json`). It depends only on items 1 and 2 (sessions). Acceptance test:
   `tests/test_principals.py` (an identity never exceeds its principal; widening refused;
   removal revokes sessions and identities; invite cannot grant above the inviter; last owner
   kept; every cell of the (2).4 permission table **except** the credential rows, which item 4
   tests against real credentials, including admins not inviting owners, **and an admin changing a role: `role=member` to
   `viewer` and back accepted; any change to `admin` or `owner`, or of an owner or admin,
   refused**).
4. **`sy-credential-precedence`**: *Credential precedence.* Outcome: workspace-shared and
   personal BYOS/BYOK credentials with the set/rotate/remove rights of (2) (the credential
   rows of the permission table, incl. nobody acting on another's personal credential), and a
   resolver that applies pin, personal, workspace, none per stage (build, fix, review; view
   uses none), recording credential id and scope on the stage; the `credential_pin` and
   `credential_kind` settings per stage and item; and the run binding of (3).4 stored on each
   run. Depends on item 3; needs no audit. Acceptance test: `tests/test_credential_precedence.py`
   (each step of the order; stage pin beats item pin; a missing, revoked, wrong-provider or
   unauthorized pin stops the stage with its reason and never falls through; no fall through
   to another principal's credential; review resolves independently of build; unrelated item
   actions never change the binding; a retry by another principal rebinds the run to them;
   an unattended run reuses the binding and is held when the principal was removed;
   a pin to a credential of another workspace, held by a principal who has access to both
   workspaces and otherwise passing the provider, ownership and permission checks, is refused
   with `pin_unauthorized` and does not fall through; an automatic fix entered on a merge
   conflict carries the same acting identity and standing authorization into credential
   resolution as one entered on a failed check; **rollout: this entry only stores and
   resolves bindings and does not enforce them: with `run_binding_required` off (the
   default until entry 7), queued and in-flight items with no binding still dispatch into
   preflight and build as today, tested end to end**; `credential_kind` cases: item `key` with stage unset resolves `key`; item `key` with stage
   `subscription` resolves `subscription`; both unset resolves `prefer_subscription`; a pin
   overrides kind; automatic review, fix, retry and resume inherit the actor and principal,
   and are held, with the reason stored on the run, when the acting identity is revoked, or
   narrowed below the start right or the credential's access, even while the principal still
   holds it). Audit of these events is item 5's.
5. **`sy-two-party-audit`**: *Two-party audit.* Outcome: every AuditLog entry and credential
   use carries `actor` and `on_behalf_of`, neither empty, per (4) (existing human operator tokens, until cutover, carry the reserved `legacy_operator` principal): direct actions, acting
   identities, service accounts carrying the run's bound principal, acting identity and
   `run_id`, the system principal for pre-run machine actions, copied to the ledger Event.
   Depends on items 3 and 4. Acceptance test: `tests/test_two_party_audit.py` (direct action,
   action through an acting identity, and credential use each record both parties; a worker
   action and credential use record the run's principal, acting identity and run id, and two
   acting identities of one principal executed by the same service account produce
   distinguishable entries; a sensor, grooming or admission action records the system
   principal and the item carries `admitted_by`; a retry by another principal and a hold
   with its reason are audited; a machine action with no binding and an entry with an empty
   party are refused; **during the transition, an ordinary human operator token still
   accepted on protected routes records `actor` = the token and `on_behalf_of` = the reserved
   `legacy_operator` principal, a non-human record flagged `legacy_operator` in the entry,
   so those routes keep working and are never refused or recorded with an empty party**;
   **a protected read (`getItem`) writes a `read` entry with both parties and no content**).
   Entry 6 replaces it with a named human at issue and entry 8 ends the routes.
6. **`sy-bootstrap-first-owner`**: *First owner and operator-token attribution.* Outcome: the
   bootstrap call and `--on-behalf-of` on every operator token per (4).3, with the
   `break_glass` flag. Depends on item 5. Acceptance test: `tests/test_first_owner.py`
   (an operator token issued without `--on-behalf-of` is refused; bootstrap and break-glass
   record the named human and the flag; first-owner creation records the declared human, who
   has no session until a signed-in, second-factor-asserted claim presents the code; **an
   Entra-shaped issuer (no `email_verified`) binds through `expected_subject` and is refused with only an
   email; a different MFA-authenticated account with the code, the right account without
   `email_verified` and no `expected_subject`, a wrong issuer, an expired or over-attempted code are each refused and
   leave no usable owner**; the right account binds its (issuer, subject) and clears
   `declared`; **for an Entra-shaped issuer the subject printed by `sortyard auth whoami` redeems
   the code, and the directory object ID (`oid`) entered as `expected_subject` is refused**).
7. **`sy-standing-start-authorization`**: *Standing start authorization.* Outcome: unattended
   dispatch of admitted items per (4).2(a). Depends on items 4 and 5. Acceptance test:
   `tests/test_standing_start.py` (dispatch binds to the authorization's (actor, principal);
   without one the item waits and dispatch is refused; **an owner or admin cannot create an
   authorization naming another principal, only request one; a principal's authorization
   without `allow_personal_credentials` never resolves their personal credential, and a
   stage or item pin to a personal credential stops the stage with `pin_unauthorized` and
   does not fall through; with it, both resolve; an acting identity cannot create an authorization
   broader than its own rights, by omitting itself or naming another identity; automatic review,
   fix, retry and resume carry the `standing_authorization_id`, keep its credential
   restriction, and are held when it is revoked; with several covering authorizations the
   earliest-created active one (lowest id on a tie) is chosen, whoever created the others,
   and when it is revoked the run is held, not moved to another; **activation: this entry
   sets `run_binding_required` on in the same change, with a migration: items queued with no
   binding wait for a standing authorization or a person's start, and runs in flight finish
   under their stored (legacy) binding; a test dispatches an item through preflight and
   build before the flip (entries 4 to 6) and after it with an authorization**).
8. **`sy-session-cutover`**: *Session cutover for people.* Outcome: every protected API route
   authorizes people by an MFA-asserted session bound to a principal; ordinary human operator
   tokens are no longer accepted on those routes (machine, bootstrap and break-glass tokens
   per (1).6 remain, with their attribution). Depends on items 1, 3 and 6. Acceptance test:
   `tests/test_session_cutover.py` (a protected route accepts a valid session and refuses a
   session without a second factor, an expired one, and an ordinary human operator token;
   machine tokens still work on machine routes; a break-glass token works and is flagged).
