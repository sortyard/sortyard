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

*Superseded by SY-DEC-048 (2026-12-20): no line count is kept; the import boundary below
stays, restated there.*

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
    (`MAY_IMPORT`) needs each entry's reason here. It holds one: `sortyard.providers`
    (sy-provider-kinds, 2026-12-16), the one map of which credential kinds each harness runs
    on and which provider settings a lane may give. It is data, imports nothing, and is read
    alike by the API, the credential precedence, the kernel's lane loading and the worker, so
    it has one place outside the kernel rather than a copy in it.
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

*Amended by SY-DEC-031: capacity is per stored credential, and an item waits only when every credential of its kinds is out of capacity.*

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
  round is lost and the pull request's branch is replaced by the new build. (Superseded by
  SY-DEC-037: a build whose branch holds commits beyond the base continues from that branch, so
  that work is kept.) **Follow-up option:**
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
- **Checks (no workflow change; superseded by SY-DEC-030, which builds the bundle in CI and the image instead of committing it):** `tests/test_console_bundle.py` (every run, seconds) holds the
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
- **Not here:** no API route serves the page (it is a placeholder frame).
- **Catalog (sy-console-catalog-core, sy-console-catalog-core-2):** `spec/console-catalog.schema.json`
  declares the only catalog (Column, Row, Card, Heading, Text, Stat, Badge, Link; TextValue, UrlValue
  and RouteValue types) and is the single source of prop constraints: ids, Link param names, tones,
  heading levels and the route list are read from it at run time (`components.tsx`, `text.tsx`).
  `console/src/catalog/registry.ts` registers it; model strings render only through
  `catalog/text.tsx` as React text nodes, and a Url is a link only for http/https.
  The catalog is enforced where the renderer reads, not on wire shapes: a component renders only
  the props its schema declares, picked by name, and its host element (`PlainHost`) never reads the
  node's other props, so `@accessibility` and any other undeclared prop cannot reach the DOM whatever
  message shape carried it (no envelope form is enumerated). A Link whose route is unknown, whose
  param is unused, repeated, badly named or unencodable renders as literal text and never throws.
  `spec/console-catalog.cases.json` is a table of valid and invalid components run through both the
  schema (`tests/test_console_catalog.py`) and the runtime validator (`catalog/schema.test.ts`).
  `inert.test.tsx` takes each registered component's Text, Url and Route prop paths from the schema
  and compares the whole rendered DOM with a benign one, for every message shape the bundled
  MessageProcessor accepts (top-level, inline createSurface, nested batch, normalized operations).
- **Bundle cap kept at 400 KiB:** the A2UI runtime (`@a2ui/web_core` MessageProcessor, zod,
  `@a2ui/react`) first took the total to 428,520 bytes. `console/vite.config.ts` now replaces the
  runtime's JSON-schema export path (zod-to-json-schema, its schema generator) and its v0.8/v0.9
  message schemas with stubs that throw or reject (the console renders v1.0 only), and the total is
  409,364 bytes (399.8 KiB) at sy-console-catalog-core-4's final head (merging main's Settings added weight; `console/vite.config.ts` also empties the unused v0.8/v0.9 standard $defs and the v0.8 message conversion), counted as `shipped_gzip_total` does
  (unchanged), under the 409,600-byte cap.
- **Amended (2026-12-03, sy-console-settings-byok): the cap counts the shipped payload once.**
  `shipped_gzip_total` counted every file at its `.gz` sibling's size and then counted each `.gz`
  again at its own size, so the gzipped payload was counted twice. The 409,364 and 409,468 byte
  totals above are that double count of about 205 KB. The cap was meant for what is shipped, so
  each file is now counted once: at its `.gz` sibling's size where it has one, else at its own size.
  A `<name>.gz` beside a shipped `<name>` is that file's compressed form and is not counted again.
  The 400 KiB cap is unchanged. With Settings › API keys the total is 206,989 bytes.
  `tests/test_console_bundle.py` proves that a file and its `.gz` are not both counted.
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

*Superseded by SY-DEC-048 (2026-12-20): the measure is removed too.*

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



## SY-DEC-028 — Sortyard is multi-player: extensible authentication, principals and acting identities, shared and personal credentials, two-party audit (2026-12-03)

- **Context:** SORTYARD item `sy-identity-multiplayer-32` (design; origin: owner intent I98, as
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
     to waive it (amended 2026-12-06, I114: one explicit waiver in the evidence rule, below). A provider that can only say "MFA is enabled for the user" without saying it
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
     does not name are not evidence: refused with the reason naming what was seen. **Every
     acceptance path, whichever rule the deployer picks, must also uphold the named provider's
     refusal conditions in the table below** (for Entra, an `mfa` value with no first-factor
     method of its own, the Temporary Access Pass shape, is refused even under rule (a)); a
     generic rule never overrides a provider-specific refusal. The exact claim values are an
     open point of build entry 1.
  5. Per-provider mapping (what reports the second factor; what happens if it cannot):

     | Provider | Adapter | Second factor reported by | When it cannot be reported |
     |---|---|---|---|
     | Firebase Auth | token-verifying, **ID tokens only** (JWKS of `securetoken`; issuer `https://securetoken.google.com/<project>`). Session cookies are out of scope and refused: they use issuer `https://session.firebase.google.com/<project>` and different signing keys, and would need their own rule. **Tenants:** Identity Platform tenants have separate user pools under the same issuer, so the same `sub` can be different people. The adapter reads the `firebase.tenant` claim: the deployer configures the trusted tenant ids (an empty id means the project-level pool); a token whose tenant is not in that list is refused, and the principal's external identity is (issuer, tenant, subject), with the tenant folded into the issuer part (`<issuer>#<tenant>`), so identities from different tenants never merge | `firebase.sign_in_second_factor` (e.g. `phone`, `totp`) present in the ID token; it exists only with Identity Platform multi-factor enabled | Plain Firebase Auth (no Identity Platform MFA) puts no such claim in the token: refused. The deployer must enable Identity Platform MFA, or pick another provider |
     | WorkOS | none built in: WorkOS documents no MFA claim in AuthKit access tokens and no `amr`/`acr` in Connect ID tokens, and its session API exposes no MFA-completion field (the session's `authMethod` says only how the session began) | Not reportable through the built-in adapters; no claim or session lookup is trusted, and MFA enforcement in AuthKit is not evidence | **Refused** on the built-in generic OIDC path (which consumes the Connect ID token, carrying no `amr`/`acr`). Fix: broker the upstream IdP (Entra, Okta) directly as its own issuer, or a deployer-supplied adapter (entry point) that performs WorkOS's documented backend MFA verification (challenge and verify of an auth factor bound to this session) and returns the assertion only after a successful verify; Sortyard builds no such adapter now |
     | Microsoft Entra | generic OIDC (v2.0 endpoint) | The optional `amr` claim, added to the app registration's ID-token configuration: accepted when it contains `mfa` together with a first-factor method of its own; a token whose `mfa` stands without one (the Temporary Access Pass shape) is one factor presented as two. `acrs` (authentication context) is never evidence by itself, only in addition to `amr` | A tenant with no MFA policy, an app registration without the `amr` optional claim, or an `amr` lacking `mfa`: refused. Exact `amr` values and edge cases are an open point of build entry 1 |
     | Google (Workspace / accounts) | generic OIDC (direct) | Google's OIDC endpoint returns `amr` in the ID token when it is enabled for the client and requested. The adapter configuration requests it (the `amr` claim in the authorization request, as Google documents) and the evidence rule accepts `amr` containing `mfa` (emitted for a qualifying multi-factor sign-in); nothing else Google reports is evidence | `amr` missing (not enabled or not requested), or present without `mfa`: refused, with the reason naming what was seen. The deployer enables it for the client, or federates Google behind a broker (Keycloak, Okta, Entra) that asserts the factor itself |
     | GitHub | none by default: GitHub's OAuth is not OIDC for users (the OIDC token GitHub issues is for Actions workloads only), and it reports no per-sign-in second-factor fact | Not reportable | Refused. The same broker route applies (a brokering IdP that federates GitHub and enforces MFA itself). A GitHub-specific adapter is not planned |

     Okta and Keycloak work through generic OIDC (`amr`/`acr` mapped as configured). The table
     is a documented mapping, not a certification: the deployer's evidence rule decides (and must
     satisfy item 4), and the refusal reason names the missing or insufficient claim.
  6. This replaces the interim operator tokens **for people** (the API cutover is build entry 8).
     Two kinds of token stay, kept distinct as on main: **service-account tokens** (conductor,
     worker, sensor, grooming) carry no principal; their attribution comes from the run's
     stored binding or the system principal (4). **Operator tokens** remain only for bootstrap
     and break-glass (first admin), are not sessions, and each names the accountable human
     (4.3). Sessions are short-lived and bound to one (issuer, subject); revoking a member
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
     silently. **Project scope is preserved:** session authorization keeps the project
     restrictions SY-DEC-021 puts on admin and operator backlog writes (a direct actor may
     write only within the project scope assigned to them); workspace roles add to that
     check and never lift it, and no amendment of SY-DEC-021 is made here. How existing
     accounts map to principals and scopes is an open point of build entry 8.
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
     kind, and then overrides `credential_kind` entirely. Where several named credentials
     match the same provider, scope and kind, an unpinned run keeps the credential store's
     existing `default_name` rule; further selection among matching names is an open point
     of build entry 4.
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
  4. **Binding a run to an actor and principal.** Each stage run is bound once, when it is
     created, to (acting identity or none, principal) by the authorized start, fix, retry or
     review-start action. An automatic transition (review after build, fix after a failed check,
     failed review or merge conflict, retry, resume) inherits the whole stored binding, never
     the principal alone, and is never rebound by an unrelated item action. Before each
     transition the effective rights are recomputed now (`principal_rights ∩ identity_rights`);
     if the identity is revoked or narrowed, or the principal is gone or lost the right, the run
     is held for an authorized restart and the hold is audited; the system never rebinds it. A
     retry by another principal binds to them and uses their personal credential. Items admitted
     with no human start are dispatched only through a standing start authorization (4.2).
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
  2. **Pre-run machine actions** (sensors, grooming, admission, housekeeping) happen before any
     run exists: they record `on_behalf_of` = the workspace's system principal, a reserved
     non-human record that cannot hold credentials, start stages or have roles. They may create or
     admit an item (`admitted_by` = system principal) but never start a stage. An admitted item
     is dispatched only by (a) a **standing start authorization**: the named principal's own
     consent, created in their own session, for a workspace rule on which admitted items it
     covers; it never widens its creator (rights are `principal ∩ creating identity ∩ named
     identity`, and an owner or admin can request or revoke one but never name another
     principal in it); personal credentials are covered only if the principal says so (default
     no, and a personal pin then stops the stage with `pin_unauthorized`); or (b) a person's
     start action. Without either, dispatch is refused. The run is bound to the authorization's
     id with the rest of the binding and re-reads it before each automatic transition. The
     system principal never becomes a run's principal. Open points (build entry 7): which
     authorization is chosen when several cover an item, held-run behaviour on revocation, and
     the authorization's rule language.
  3. **Bootstrap and break-glass.** First-owner creation and break-glass use an operator token,
     which is not a session. Every such token is issued for a named human
     (`--on-behalf-of`, required: a token without it is refused at issue); the first owner is
     stored as an unverified `declared` principal with a single-use, expiring claim code
     delivered out of band, and has no rights or session until that human signs in through the
     configured adapter with an asserted second factor and redeems the code against the
     declared issuer and a verified email or an expected subject (`sortyard auth whoami` prints
     the values redemption compares). (Amended 2026-12-06, I111: the matching sign-in itself
     redeems the claim; the code is optional. See the amendment below.) Operator-token actions are flagged `break_glass`. Open
     points (build entry 6): the exact redemption rules per issuer (an issuer with no
     `email_verified`, the Entra subject versus object id), attempt limits and expiry.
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
ahead of `sy-console-access`, in this order (each depends only on earlier ones), and is small
enough for one item. None for agent products. Detail a build entry settles is listed as its
open points; this record does not settle it.

1. **`sy-auth-adapter-boundary`**: *Auth adapter boundary and generic OIDC adapter.*
   Outcome: `sortyard.auth` holds the `AuthProvider` port, `Assertion`/`SecondFactor` types,
   entry-point discovery (`sortyard.auth_providers`) and configuration selection; the generic
   OIDC adapter (discovery, code flow with PKCE, JWKS validation, the per-issuer second-factor
   evidence rules of (1).4); a **strict fake adapter** that fails on any unverified or
   second-factor-less assertion; core refuses a session without an asserted second factor and
   refuses an adapter that cannot assert one. Acceptance test: `tests/test_auth_adapter.py`
   (fake adapter accepted with a factor, refused without; OIDC adapter against a local test
   issuer: accepted with `mfa` or two distinct factor kinds or an allow-listed `acr`; refused
   with a lone `otp`/`hwk`/`swk`, an unlisted `acr`, an unnamed claim, or no configured rule;
   WorkOS-shaped token with no `amr`/`acr` refused with the missing-evidence reason) and the
   architecture-boundary test `tests/test_auth_boundary.py`, which fails if any core module
   imports a provider SDK. Open points: Entra `amr` values (Temporary Access Pass shape,
   `acrs`), Google `amr` request and values, WorkOS refusal wording.
2. **`sy-auth-token-adapter`**: *Token-verifying adapter.* Outcome: the built-in adapter that
   verifies bearer JWTs against an issuer's JWKS (issuer, audience, algorithm allow-list,
   expiry, key rotation) with a configured second-factor claim mapping, Firebase's
   `firebase.sign_in_second_factor` as the example. Acceptance test:
   `tests/test_auth_token_adapter.py` (valid token with factor accepted; wrong issuer,
   audience, `alg: none`, expired, unknown `kid` and missing factor each refused; Firebase:
   session-cookie token and untrusted tenant refused, same `sub` in two tenants gives two
   principals). Open points: Firebase tenant and token-type edge cases, key-rotation timing.
3. **`sy-principals-acting-identities`**: *Principals, acting identities and workspaces.*
   Outcome: `principal`, `acting_identity`, membership, invites, removal, roles bound to
   principals, narrowing-only effective rights, last-owner protection and one
   `can(principal, identity, action, resource)` function (migration; API operations in
   `spec/openapi.json`). Depends on items 1 and 2 (sessions). Acceptance test:
   `tests/test_principals.py` (an identity never exceeds its principal; widening refused;
   removal revokes sessions and identities; an invite cannot grant above the inviter; last
   owner kept; every cell of the (2).4 table except the credential rows, which item 4 tests).
   Open points: admin role-change edge cases, invite expiry values.
4. **`sy-credential-precedence`**: *Credential precedence.* Outcome: workspace-shared and
   personal BYOS/BYOK credentials with the set/rotate/remove rights of (2), and a resolver
   applying pin, personal, workspace, none per stage (build, fix, review; view uses none),
   recording credential id and scope on the stage; `credential_pin` and `credential_kind`
   per stage and item; the run binding of (3).4 stored on each run and resolved, not
   enforced (no halting, no refusal; enforcement is entry 7). Depends on item 3. Acceptance test: `tests/test_credential_precedence.py`
   (each step of the order; stage pin beats item pin; an unusable pin stops the stage with its
   reason and never falls through; no fall through to another principal's credential or
   workspace; review resolves independently of build; `credential_kind` cases; automatic
   transitions inherit the stored binding). Open points: handling of runs with no binding
   (shared with entries 5 and 7), selection among several matching named credentials, the
   reason codes' exact names.
5. **`sy-two-party-audit`**: *Two-party audit.* Outcome: every AuditLog entry and credential
   use carries `actor` and `on_behalf_of`, neither empty, per (4), copied to the ledger Event:
   direct actions, acting identities, service accounts carrying the run's binding and
   `run_id`, the system principal for pre-run machine actions, protected reads. Depends on
   items 3 and 4. Acceptance test: `tests/test_two_party_audit.py` (direct action, action
   through an acting identity and credential use each record both parties; a worker action
   records the run's principal, identity and run id; two identities of one principal run by one
   service account are distinguishable; a sensor action records the system principal; an entry
   with an empty party is refused; a protected read writes a `read` entry). Refusing a
   machine action with no run binding is enforced in entry 7, not here. Open points:
   handling of runs with no binding (shared with entries 4 and 7), attribution of existing
   human operator tokens until cutover (a reserved `legacy_operator` principal is the
   candidate).
6. **`sy-bootstrap-first-owner`**: *First owner and operator-token attribution.* Outcome: the
   bootstrap call, `--on-behalf-of` on every bootstrap and break-glass operator token (service-account tokens are not operator tokens; they take attribution from the run or system principal) and the `break_glass` flag per
   (4).3, and `sortyard auth whoami`. Depends on item 5. Acceptance test:
   `tests/test_first_owner.py` (a token without `--on-behalf-of` refused; the declared human has
   no session until a signed-in, second-factor-asserted claim presents the code; a different
   account, a wrong issuer, an expired or over-attempted code each refused and leave no usable
   owner). Open points: per-issuer redemption (email versus expected subject, Entra `sub`
   versus `oid`), attempt limit.
7. **`sy-standing-start-authorization`**: *Standing start authorization.* Outcome: unattended
   dispatch of admitted items per (4).2, and enforcement of run binding: held runs when an identity is revoked or narrowed, and refusal
   of a machine action with no run binding. Depends on items 4 and 5. Acceptance test: `tests/test_standing_start.py` (dispatch binds to the
   authorization's principal; without one the item waits; an owner or admin cannot name
   another principal; an identity cannot create a broader authorization than its own rights;
   personal credentials only with `allow_personal_credentials`; automatic transitions carry
   the authorization id and are held on revocation; a revoked or narrowed identity halts the
   next transition; a machine action with no binding is refused). Open points: selection
   among several covering authorizations, rule language, handling of queued, in-flight and
   other legacy runs with no binding when enforcement starts (shared with entries 4 and 5).
8. **`sy-session-cutover`**: *Session cutover for people.* Outcome: every protected API route
   authorizes people by an MFA-asserted session bound to a principal; ordinary human operator
   tokens are no longer accepted there (machine, bootstrap and break-glass tokens remain, with
   attribution). Depends on items 1, 3 and 6. Acceptance test: `tests/test_session_cutover.py`
   (a valid session accepted; a session without a second factor, an expired one and a human
   operator token refused; machine tokens still work; break-glass works and is flagged; a direct actor's project scope
   per SY-DEC-021 still limits backlog writes). Open points: mapping of existing accounts
   to principals and project scopes.

**Applied ahead of entries 6 and 8 (2026-12-05, owner intent I111: console sign-in through the
identity provider).** `sy-console-oidc-signin` builds the browser half: `/v1/auth/start`,
`/v1/auth/callback` and `/v1/auth/sign-out` (`src/sortyard/api/signin.py`), the session held
as an HttpOnly SameSite=Strict cookie and accepted by the API beside bearer tokens, and the
console's "Sign in with <provider>" with the token field behind a break-glass link. From entry
6 it builds the first-owner claim (`sortyard-api --declare-owner`, migration 0018), settling
these open points for now: a claim declares an issuer and a subject or a verified email; a
declared subject must match exactly, else the email must be asserted verified and equal (case
folded); five mismatched presentations spend the code; a code lives 24 hours by default, at
most 7 days. From entry 8 it settles, for now, how a session acts on the §7 matrix: owner and
admin as `admin`, `role=member` as `operator`, viewer as `viewer`, the member's project scope
as a project-scoped binding's. Left to the entries: `--on-behalf-of` on operator tokens, the
`break_glass` flag and `sortyard auth whoami` (6); refusing ordinary human operator tokens (8).

- **Amendment (2026-12-06, owner intent I114: relax the auth requirements for now).** (1).3's
  "no deployer switch" is lifted for one explicit, deployer-chosen setting: the evidence rule's
  `accept_without_second_factor` (a stated reason; off unless set, so the default stays
  strict). Google sends `amr` with `mfa` only once the app's brand is verified; until then a
  rule carrying the waiver accepts a sign-in whose token evidences no second factor as
  `SecondFactor(asserted=False, waived=<reason>)`, never as a second factor, and the session
  records it (`principal_session.second_factor_asserted` false and `second_factor_waiver`,
  migration 0019) so those sessions can be found and ended when the waiver comes off. A token
  that does evidence one is still recorded as asserted. Every other check holds: the adapter's
  token checks, PKCE, nonce and state, membership, and the first-owner claim's matching. Core
  takes the waiver from the configured adapter's rule, never from the assertion alone; the
  WorkOS refusal and Entra's Temporary Access Pass shape are never waived; an invite's
  redemption still needs a second factor. The capability check (`require_capable`) has no
  waiver.

- **Amendment (2026-12-06, owner intent I111: first-owner sign-in is one click).** (4).3 and
  the 2026-12-05 application had the declared owner present the claim code at sign-in. The
  owner was declared for `ws-estate`, pressed "Sign in with Google" without the code, signed in,
  and was told the account was not a member. The owner on that experience: "this is kindof a
  trash experience"; fetching a code from a secret store and pasting it is the problem. Now a
  verified sign-in that matches the workspace's pending declaration redeems it by itself
  (`principals.claim_owner_on_sign_in`): same match as the code path (the declared issuer, plus
  the declared subject, or the declared email asserted verified), second factor or I114
  waiver, the claim unredeemed, unexpired and not spent, and the workspace still without an
  owner. The grant is audited as a code redemption is (`owner.claimed`, with `via: sign_in`
  or `via: code`). The code stays an optional path and works as before. A sign-in that does
  not match counts no attempt, so other people signing in cannot spend the claim, and grants
  nothing. While the declaration is open, that sign-in is told the workspace is waiting for its
  owner to sign in with a different account (`owner_pending`), never which account. An expired
  declaration is refused (`claim_expired`), and a workspace with an owner gets no automatic
  claim.

- **Amendment (2026-12-14, build entry 8 as built: `sy-session-cutover`, SORTYARD-319).** People
  reach protected API routes only through a signed-in session or a named break-glass operator
  token. Entry 8 as specced refused "ordinary human operator tokens"; entry 6 as built (#337,
  migrations 0033/0034) narrowed what that means: every operator token issued since is
  break-glass and names its accountable human (`issue_operator_token` always sets
  `break_glass` and `on_behalf_of`, and `renewSession` renews as such). So the cutover refuses
  only the unnamed ones: `auth.authenticate` answers no principal (401) for a human-role token
  (admin, operator, viewer, filer) whose row is not `break_glass` or names no `on_behalf_of`,
  the ordinary pre-entry-6 token. Issued and renewed break-glass tokens keep working, flagged
  as before; service-account tokens are unchanged. A session is refused when its row has
  `second_factor_asserted` false and no `second_factor_waiver` (`principals.live_session`); one
  recorded under the I114 waiver above is accepted, and expired, revoked and non-member
  sessions stay refused. Entry 8's open point, the mapping of existing accounts to principals
  and project scopes, needed no new mapping: sessions keep the 2026-12-05 application's
  `SESSION_ROLES` and the member's project scope, tokens keep entry 6's `on_behalf_of`. Not
  done here: checks of sessions' own beyond `SESSION_ROLES`, re-adding
  `operator_token_names_a_human` as a validated constraint, ending waived sessions when the
  waiver comes off, moving the estate's day-to-day tokens to sessions or service accounts.
  Deploy note: a live human-role token row that is not break-glass stops working on install.

## SY-DEC-029 — Usage is recorded per stay in the outcome, priced from a data file; a spent budget pauses dispatch (2026-12-03)

- **Context:** SORTYARD item `sy-spend-design-33` (design; origin: owner intent I99, Sortyard's
  next capabilities). Sortyard records no usage today: DESIGN.md puts "per-key budgets" in the
  agent's model policy (Joe, 2026-11-04: budgets live per API key, not in the product), and
  SY-DEC-017 only reacts to a model account that has run out. Owners now want to see and cap
  what a workspace spends. **Starting decision** (origin: harness, the build coordinator's
  default, not the owner's words; kept, no evidence changed it): usage is recorded in tokens and
  shown with a list-price money equivalent; budgets are set in that money equivalent;
  subscription usage counts at its list-price equivalent; a spent budget means no new
  admissions and no new stages (kept in full: point (5).2 gates admission as well as dispatch).
  Doc-only: this record changes no code; its "Build
  entries" section is applied to the backlog by the build lead after the merge.
- **Choice:**

  **(1) The usage record of one stay.**
  1. One record per stay (a building, fixing or reviewing stay; the view stage reports none).
     Fields: `provider`, `model`, `input_tokens`, `output_tokens`, `cache_read_tokens`,
     `cache_write_tokens`, `wall_seconds`, `cost` (`amount`, `currency`, `basis`: what the
     stay cost as money, for display), `list_equivalent` (`amount`, `currency`: the tokens
     priced at the table's list price, written for every stay whose model has a price; **the
     only amount a budget is charged**, point (5).1), `source` (`reported` or `computed`),
     `price_version` (when anything was priced).
  2. `cost.basis` is one of `reported` (the agent CLI reported a cost for the stay; kept as
     given, never recomputed; it may differ from list price, which is why it is not what a budget
     counts), `computed` (the tokens priced from the price table), `list_equivalent` (point 2
     below), `unclassified` (a cost was reported but the billing mode is unknown: kept as data,
     never totalled as billed money, point 2) or `unknown` (the model has no price in the table:
     tokens are kept, the amounts are null, and the stay counts for token budgets only).
  3. **The price table is a data file**, `src/sortyard/usage/prices.toml`: one entry per
     (provider, model) with `input`, `output`, `cache_read`, `cache_write` per million tokens, a
     `currency`, and `as_of` (the date of that price, per entry) with a `source` URL. The file
     has a `version`. A computed cost records the version and the entry's `as_of`, so a later
     price change never rewrites an earlier record's meaning. A model with several price tiers
     (long context) is a separate entry; which tier a stay used is an open point of the build entry.
  - **Rejected:** prices in code (every price change would be a code release); fetching prices
    from a provider at run time (a network dependency in cost recording, and a price that changes
    underneath a record); recomputing every cost from tokens even when the agent reports one (it
    discards a figure the provider already stands behind, and disagrees with the provider's bill);
    storing tokens only with no money figure (the owner asked for spend).

  **(2) Subscription (BYOS) use.** A subscription has no per-call price. A stay run on a
  subscription credential (SY-DEC-028 (3): credential kind `byos`) records tokens as usual and a
  cost with `basis = "list_equivalent"`: the tokens priced at the table's list price. It is
  never shown as billed money: every surface that shows it (API field, console, report) labels
  it "list-price equivalent" and totals it apart from `reported` and `computed` money (the total
  has two lines: billed-basis money, the `cost` of stays classified `api`, and list-price
  equivalent; `unclassified` amounts get a third line, "unclassified", and are in neither).
  **What a budget counts is one amount, `list_equivalent`,** for every stay, API or
  subscription, as the starting decision says (budgets are in the list-price money equivalent).
  An agent-reported API cost is displayed but is not charged to a budget, so a reported figure
  that differs from list price (discounts, tiers, batch) cannot make two stays of equal tokens
  pause work at different thresholds; the budget's view shows billed-basis money beside it.
  Departure from the starting decision: none; the earlier text of this record summed reported
  and list amounts, which is withdrawn. If the agent reports a cost on a subscription it is
  kept as data but is not billed money.
  **Classification.** A stay is `api` (billed) only if billing is established: before SY-DEC-028's
  run binding exists, only when the parser returns `billing = "api"`; after it, by the credential
  kind of the binding (`byok` is `api`, `byos` is subscription), which wins over the parser if
  they disagree (the parser's value is kept in the record). With `billing = "unknown"` and no
  binding, a reported cost is recorded `unclassified` and enters no billed-basis total, at
  capture or later; the stay's `list_equivalent` is still charged. Per-CLI mappings of output to
  `billing` are open points of `sy-usage-capture`.
  - **Rejected:** counting subscription use as zero (a subscription-heavy workspace would never
    hit a budget); counting only tokens (no single number across BYOK and BYOS); presenting the
    equivalent as spend (it is not billed, and an owner would read it as an invoice).

  **(3) Where usage lives.** In the stay's outcome detail, written by the worker's attested
  answer (SY-DEC-012, SY-DEC-017: the entry point already keeps the command's attested answer
  in every mode): the attested answer carries `usage` (what is parsed is stated in point (6).2: only
  attested input); the workflow records it in
  the stay's `item_run` detail as it records the outcome, as it does `recorded` for a review
  (SY-DEC-024). **No second truth:** there is no usage table and no running counter; every
  total (item, project, workspace, acting identity, period) is a query over `item_run` detail,
  recomputed on read. A stay that gave no usage (killed, capacity wait, unreadable answer)
  records none and counts as none; the record says `usage` absent, never zeros. Computed costs
  are written once with the stay (with `price_version`), so a total does not move when the
  price file changes. A report of usage is read-only and may be cached, but a cache is never
  read by the budget check.
  - **Rejected:** a `usage` table or counters beside `item_run` (two truths that drift; a replay
    of an item could not reproduce them); a ledger Event per stay for usage (the ledger records
    what happened to objects, and the stay's own row already says it); pricing at read time
    (totals would change with the price file).

  **(4) Attribution.** Each usage record names the **acting identity** and the **principal** of
  SY-DEC-028 (2): `acting_identity_id` (null when the principal acted directly) and
  `principal_id`, plus the credential id and scope that paid for the stay (SY-DEC-028 (3)),
  taken from the run's binding, which is what the stay already carries. **Until SY-DEC-028's
  build entries land**, the record names the **workspace** and the item's **admitting actor**
  (the operator or token that admitted it) and leaves identity and principal null; the build
  entry that adds the binding fills the fields for stays from then on and does not rewrite
  earlier ones. Budgets that name an acting identity (point 5) match nothing before then and
  are refused at creation with that reason.
  - **Rejected:** attributing to the credential only (a shared credential hides who spent);
    to the principal only (a digital twin's spend would be indistinguishable from its
    principal's own); inventing a principal for pre-multiplayer stays.

  **(5) Budgets.**
  1. A budget has a **scope** (`workspace`, `project`, or `acting_identity`; until
     SY-DEC-028 exists, `workspace` and `project`), a **period** (`month`, calendar month in
     UTC; the only period for now), and a **limit** in money (the list-price money equivalent
     of the starting decision, one currency per budget; each stay is charged its
     `list_equivalent`, point (2)) or in tokens (input + output; cache tokens are not counted).
     A budget is *spent* when the sum of its scope's stays this period is at or over its limit. Several budgets may cover one stay: the item is held if any is
     spent.
  2. **A spent budget pauses; it does not stop work in progress.** It gates two separate
     operations (SY-DEC-021 keeps admission and first dispatch apart), as the starting decision
     says:
     - *Admission.* A new admission (`admitBacklogEntry`, `admitItem`) whose scope is covered by
       a spent budget is refused with a budget-spent answer naming the budget and its reset;
       nothing is created, a backlog entry stays open and keeps its rank, and admission
       succeeds when the budget has room. It is a refusal of a request, not a need (no item
       exists to wait), and not a failure of the entry.
     - *Dispatch.* Before each dispatch of an already admitted item (a first build, and every
       fix or review round: the next stage boundary) the workflow checks the
       budgets covering the item. If one is spent, the item **waits on the need `budget`**, as
     it waits on `model-capacity` (SY-DEC-017): the need is a by-need wait the item holds until
     the period resets or its covering budgets all have room, whichever comes first. A stay already running
     finishes, and its usage counts. Nothing is escalated to a person's decision, failed or
     withdrawn for budget; no retry, repeat-wait or decision is spent (SY-DEC-015, SY-DEC-016).
  3. **The wait gives the stay back, not the work.** SY-DEC-017's accepted cost (a wait returns
     the item to preflight and rebuilds it, losing a fix round) must not apply: the budget check is
     a gate *before* the dispatch of the stage the item is about to run, not an outcome of a
     stay, so when the budget clears the item dispatches the *same* stage, with its branch and recorded
     findings intact. The table needs no `@origin` exit for this; how the gate is expressed
     (a pre-dispatch hold on the stage, not a new `waiting` outcome) is an open point of
     `sy-budget-need`. The item gives its lane slot back while it waits (as SY-DEC-019 does
     for an escalated item) so a budget hold does not stall the lane for other projects.
  4. **The need ends by itself.** Its limit is the start of the next period. Any budget write
     (a raised or lowered limit, an added or removed budget) triggers a recomputation for the
     items holding the need, through the gap registry that closes needs today; an item's need
     closes only when **every** budget covering it has room, so an increase still below current
     usage, or a new budget with room beside another spent one, leaves it held. The check is by
     recomputation (point (3)), so there is no stored "spent" flag to go stale.
  5. **One escalation Event per budget episode,** not per item (as SY-DEC-017 does per lane
     episode). An *episode* starts when a hold or refused admission finds the budget spent
     and none is open, and ends at the first of: the period resetting, the budget's limit
     being written (any change, up or down), or the budget being removed. Its Event id is the
     tenant, the budget, the period and the budget's `limit_revision` (a counter every limit
     write increments), so a $100 budget raised to $200 and lowered to $100 in one month opens a
     new episode with a new id each time, and deduplication holds only within an episode. The
     first item held (or request refused) writes it; the rest append nothing. It names the budget, its scope, the period, the limit and the
     amount spent, and the time the period resets.
  6. Budgets are written through the API by an owner or admin of the scope (SY-DEC-028's roles;
     until then operator and admin tokens within their project scope, SY-DEC-021), each write an
     AuditLog entry and a ledger Event. The budget record carries no spend.
  - **Rejected:** failing or escalating the item (the money is the owner's to raise; a held item
    loses nothing); killing a running stay (it wastes the money already spent and leaves the
    branch half done); a hard per-stay cap (a different feature: a stay's limit is the lane's
    deadline); a stored running total with a reset job (a second truth, and a missed reset job
    holds items for ever); per-API-key budgets in the agent's model policy (DESIGN.md, 2026-11-04:
    stays as the provider-side limit; this is the owner's view across keys); an alert per item
    (a flood: SY-DEC-015).

  **(6) The extension boundary.**
  1. A *usage parser* reads one agent CLI's attested output into the usage record of (1). Parsers are
     adapters behind a port in core, `sortyard.usage.ports.UsageParser`, discovered as Python
     entry points in the group **`sortyard.usage_parsers`**, selected by the agent's name in the
     lane's configuration (as auth providers are, SY-DEC-028 (1)). Core imports no agent CLI
     or provider SDK; an architecture-boundary test enforces it.
  2. **Port signature:**
     `parse(agent: str, stdout: str, exit_code: int) -> ParsedUsage | None`,
     where `ParsedUsage` is `provider`, `model`, the four token counts, `wall_seconds` (or
     null: the worker measures it), `reported_cost: Money | None` and `billing: "api" |
     "subscription" | "unknown"`. It returns `None` for output that carries no usage, and raises
     `UsageUnreadable(reason)` for output it recognises but cannot read; core records neither
     as zeros, and neither fails the stay (usage is evidence, not the outcome).
     **Attested input.** SY-DEC-012 seals only the command's own stdout and exit status
     (digest-keyed, other writers' output logged and not heard), so those are the only inputs
     the port takes: it has no `stderr`, and a parser must not read any file the agent can
     write. The usage the command's own process emits is attested as emitted by that Job's
     command, not as true: the command can understate its own usage, so usage is evidence for
     owners, not a security control, and a budget is not a defence against a hostile
     command (the provider-side key limit is). A CLI that reports usage only on stderr or in a
     file is not supported until the capture seals that channel too (open point of
     `sy-usage-capture`). Where parsing runs (in the entry point, which holds stdout before
     sealing, or in `push` from stdout kept under the digest) is also an open point, provided
     the parsed `usage` or its raw input is under the digest.
  3. **Strict fake** (`tests/usage_parser_fake.py`, the contract tests' reference
     implementation): it accepts only the exact recorded fixture bytes it was built with and
     fails the test on any other input, on a call with a wrong argument type, on a negative or
     non-integer count, and on a result that omits a field; a core path that parses output it did
     not hand the fake, or that treats `None` as zero, fails.
  4. Each shipped parser (first: Claude Code, Codex) is tested on **recorded fixtures**: real
     CLI output captured once and kept in `tests/fixtures/usage/<agent>/`, one per shape (API
     key, subscription, a killed run, a version that changed the format), never on a live call.
     A CLI format change is a new fixture and a parser change, not a core change.
  - **Rejected:** parsing in the worker image per agent without a port (adding an agent changes
    core); parsing in the kernel (the kernel reads no agent output); a plugin API over
    HTTP (the worker has the output already; a hop adds nothing).

- **Agreement with existing records:** SY-DEC-017 (the need `budget` follows `model-capacity`'s
  wait, but as a gate before dispatch, so it does not inherit that record's rebuild cost);
  SY-DEC-019 (a hold gives the slot back); SY-DEC-015/016 (nothing escalates per item or
  repeats); SY-DEC-012 (usage is part of the attested answer); SY-DEC-021 (project scope on
  budget writes); SY-DEC-024 (usage sits in a stay's detail beside `recorded`); SY-DEC-028
  (principal, acting identity, credential kind and the extension style); SY-DEC-026 (this
  adds kernel lines only in the build entries, which are measured, not gated per change).
  SY-DEC-017's rollout rule holds: an item keeps the table it started on; an item whose table has
  no budget gate is never held.
- **To reverse:** stop reading `usage` from the answer and remove the gate; the `usage` in
  existing `item_run` detail is ignored by older code. No table to drop.

### Build entries

Applied to the backlog by the build lead after the merge. Project `sortyard`; each is small
enough for one item and the order is the dependency order (each depends only on earlier
ones). None for agent products. Detail a build entry settles is listed as its open points;
this record does not settle it.

1. **`sy-usage-capture`**: *Usage record, price table and parser boundary.* Outcome: the
   `UsageParser` port, entry-point discovery (`sortyard.usage_parsers`), Claude Code and Codex
   parsers, `prices.toml` and its loader, the worker adding `usage` to its attested answer,
   the workflow writing it into the stay's detail (points (1), (2), (3), (6)); the strict fake.
   **Spec amendments:** the item's spec predates points (2) and (3) and must be edited so that
   it (a) records `list_equivalent` for every priced stay beside `cost`, with `cost.basis` one of
   `reported`, `computed`, `list_equivalent`, `unclassified`, `unknown`; (b) states the
   classification rule of point (2) (`api` only when established, `unclassified` for a reported
   cost with unknown billing, binding wins after SY-DEC-028); (c) says usage is written into the
   stay's `item_run` detail and that no usage table or counter exists; (d) names
   `src/sortyard/usage/prices.toml` with per-entry `as_of` and a file `version`; (e) gives the
   port as `parse(agent, stdout, exit_code)` with attested input only, and drops any stderr
   input; (f) removes any statement that recomputes a reported cost or presents a
   list-price equivalent as billed. Acceptance additions: a reported cost with unknown billing
   is in no billed-basis total; a reported API cost that differs from list leaves
   `list_equivalent` unchanged. Acceptance test: `tests/test_usage_capture.py` (reported
   cost kept; computed cost with `price_version`; no price gives `unknown` and a null amount;
   subscription gives `list_equivalent`; absent usage records none, not zeros; unreadable output
   does not fail the stay) and `tests/test_usage_boundary.py` (no core import of an agent CLI),
   with fixtures under `tests/fixtures/usage/`. Open points: per-provider token and cost field
   tables, price tiers, cache-write variants, how the worker measures `wall_seconds`, the
   `prices.toml` update procedure, where parsing runs and what capture or transport changes
   (keeping stdout under the digest, sealing another channel) the attested-input rule needs.
2. **`sy-usage-api`**: *Usage totals through the API.* Outcome: read operations in
   `spec/openapi.json` totalling usage by item, project, workspace, acting identity (when it
   exists) and period, recomputed from `item_run` (point (3)), billed-basis money and
   list-price equivalent shown as separate totals (point (2)). Depends on 1. **Spec
   amendment: any "spend" or "cost" field in the item's spec must split `list_equivalent`
   from the rest; none otherwise.** Acceptance test: `tests/test_usage_api.py` (totals equal a
   hand sum over `item_run`; a changed price file does not move a total; the two lines are
   never merged; scope respected). Open points: pagination, period boundaries and time zone
   display, currency mixing.
3. **`sy-budget-api`**: *Budget records.* Outcome: create, list, change and remove budgets
   (scope, period `month`, limit in money or tokens) with audit and ledger Event, per (5).1
   and (5).6; refuses an `acting_identity` scope until SY-DEC-028 exists. Depends on 2.
   **Spec amendment: where the spec says budgets per API key or in an agent's policy, restate
   as per workspace/project/identity (the provider-side key limit is unchanged).** Acceptance
   test: `tests/test_budget_api.py`. Open points: currency per budget, who may remove a
   budget that holds items, limit change semantics mid-period.
4. **`sy-budget-need`**: *The `budget` need and the pre-dispatch gate.* Outcome: the check
   before each dispatch of a stage, the need `budget`, the lane-slot release, the same-stage
   resume, the one escalation Event per budget episode (points (5).2 to (5).5). Depends on 3.
   **Spec amendment: the item's spec must say "a stay already running finishes", "fix or
   review waits at the next stage boundary" and "a new admission is refused while a covering
   budget is spent (the entry stays open)", that the need closes only when every covering
   budget has room after any budget write, and the episode rule of (5).5 with
   `limit_revision`; and must not say "escalated", "failed" or
   "withdrawn" for budget (and none of the retry, decision or repeat-wait counts moves).**
   State table: a new version, taken only by items started on it (as SY-DEC-017, SY-DEC-019).
   Acceptance test: `tests/test_budget_need.py` (a spent budget holds a first dispatch and a
   fix round; a running stay finishes; the item resumes the same stage with its branch;
   raising the limit closes the need; the period reset closes it; one escalation per budget
   episode and none per item; the lane slot is free during the wait; an older table's item is
   never held; two budgets, one spent; a raise below usage leaves the item held; raise then
   lower in one month gives two episode Events; admission refused with the entry kept open) plus a replay test of an older table's history. Open
   points: how the table expresses the gate, the refusal's exact code and
   shape at each admission entry point, races between two stays finishing at once.
5. **`sy-usage-identity`**: *Attribution to principal and acting identity.* Outcome: usage
   records carry `principal_id`, `acting_identity_id` and credential id and scope from the
   run's binding; `acting_identity` budgets enabled (point (4)). Depends on 4 and on
   SY-DEC-028 build entries 4 and 5 (`sy-credential-precedence`, `sy-two-party-audit`).
   **Spec amendment: until those land, the item's spec says workspace and admitting actor;
   no change to any SY-DEC-028 entry.** Acceptance test: `tests/test_usage_identity.py`
   (a stay run by an acting identity names it and its principal; a direct stay has a null
   identity; earlier records are not rewritten; an identity budget counts only its own
   stays). Open points: stays with no run binding, a revoked identity's earlier usage.
6. **`sy-console-usage`**: *Console: usage and budgets.* Outcome: the console shows totals
   and the budgets (spent, held items, reset), with the list-price equivalent labelled as
   such (point (2)); a budget set and raised from it. Depends on 2 and 3 (and 4 for the held
   items). **Spec amendment: the console's usage view must show billed-basis and
   list-price-equivalent money as separate lines, never one number; otherwise none.**
   Acceptance test: console tests (`console/`) for the labels, the two lines and a spent
   budget's held-items list. Open points: charts, export, a per-item usage panel.

## SY-DEC-030 — The console bundle is a build output, built in the image and in CI (2026-12-03)

- **Decision:** `src/sortyard/console/static/` (index.html, hashed assets, their `.gz`,
  MANIFEST.json, THIRD-PARTY-NOTICES.txt) leaves git and is gitignored. The Dockerfile's first
  stage (`console`, Node 24.22.3 pinned by digest) runs `npm ci` and `npm run build` in
  `console/`, and the Python stage installs the result as package data, so every image,
  publish.yml's included, carries the bundle. ci.yml's one `test` job sets up the same Node and
  runs `npm ci`, `npm run typecheck`, `npx vitest run` and `npm run build` before `pytest tests`;
  the console's own tests gate for the first time. Its image smoke asks the built image for
  `/console/` and the hashed asset that page names (both 200).
- **Why:** every console change committed the regenerated bundle, so any two console pull
  requests conflicted, and a conflicting pull request gets no CI run. Items on state tables
  older than v5 then escalated (sortyard #134, #137 and #140 on 2026-12-03).
- **Checks (amends SY-DEC-023's):** `tests/test_console_bundle.py` checks the built output: the
  manifest against the built files, a `.gz` for each, the source digest against `console/`, the
  gzip budget counted once (SY-DEC-023 as amended). Unbuilt, it skips and names the build;
  `SORTYARD_REQUIRE_CONSOLE=1` (ci.yml) makes that a failure. `tests/test_console_build.py` and
  `scripts/console-ci.sh`, which compared a rebuild with the committed bundle, are removed:
  nothing is committed to compare with. Without git (the image build), `manifest.mjs` digests
  every console file but `node_modules` and dotfiles; only the checkout's digest is compared.
- **Installs without the bundle:** `pip install` from git (estate-gitops CI, for its parsers)
  carries no console. `sortyard-api` starts and serves everything else, and `/console/` answers
  503 `console_not_built` with how to build it (`tests/test_console_static.py`).
- **To reverse:** commit `static/` again (drop it from .gitignore and .dockerignore) and bring
  back the rebuild comparison.

## SY-DEC-031 — Jobs run on the stored credentials, and capacity is per credential (2026-12-03)

- **Context:** Owner intent I106: "That should open up more build lanes and keep things moving if
  we hit a quota." A provider kind holds named credentials in the store (#127, #130). Until now
  no Job read them. Jobs took their model credential from fixed lane secrets, and a `capacity`
  outcome (SY-DEC-017) parked the item until that one account reset. This amends SY-DEC-017.
- **Choice:**
  - A provider template may name the credential kinds it runs on, most preferred first:
    `kernel.worker.providers.<p>.credentials`, e.g. `["byos/claude", "byok/anthropic"]`.
    A kind whose file is not an environment variable name is mounted at
    `credentialPaths.<kind>`.
  - When the store holds a usable credential of those kinds, the Job's agent container reads it
    by `secretKeyRef` from `sortyard-credential-<kind>`, key `<name>.<file>`. It is never copied,
    and is in no ConfigMap, brief or record. An env-named file (an API key, or
    byos/claude's `CLAUDE_CODE_OAUTH_TOKEN` since SY-CLAUDE-SIGNIN) becomes that variable, in place of the
    lane secret of the same name. Any other file is mounted read-only (`subPath`).
  - The Job's record (`sortyard.io/chosen`) names the slot and the write it ran on, never a value.
  - A template with no kinds, or a store with no credential of them, keeps the lane secrets, so
    an empty store changes nothing. Only the kubernetes store's credentials can be referenced
    this way. With another store, Jobs keep lane secrets.
  - **Capacity is per credential.** A `capacity` outcome of a Job that ran on a stored credential
    marks that credential out of capacity in `sortyard.credential_capacity` (migration 0014).
    The mark lasts until the worker's reset plus SY-DEC-017's margin, an hour when there is no
    reset, at most 7 days. The mark is bound to that write of the credential, so a rotation or a
    removal ends it. It is not recorded per lane or per account.
  - The order of choice is the kinds' order, then `default`, then by name.
  - The mark belongs to that write of the credential. Each write carries a new generation token
    (label `generation.sortyard.io/<name>`), so a rotation within the same second still counts.
    A late result from a write that has since been replaced marks nothing.
  - When another credential is usable, the same stage runs again at once on it, in place. The
    launcher starts Job `<job>-f<n>` for the same dispatch, with the stay's detail (head,
    findings) and what is left of its limit. The item stays in building, fixing or reviewing,
    with no outcome, no wait, no new round and no escalation. A review that runs out of quota
    is reviewed again, not rebuilt. One dispatch hands on at most 16 times.
  - Only when every credential of the kinds is out of capacity does the item wait. The wait
    lasts until the earliest mark ends, using the mark's own time with no second margin, and
    carries the `kinds`. A dispatch made meanwhile answers that wait at once, with no Job. The
    need owner ends the wait as soon as one of the kinds is usable again, for example after a
    rotation or a new credential.
  - A choice pinned for a launch (the stay's record reads it first) is checked again at launch.
    If its credential was marked since, the next one is used; the provider and model stay.
  - With a stored credential in use, no lane or template secret of the same purpose reaches
    the agent, so it cannot fall back on an account the marks do not see. "Same purpose" means
    the model credential variables of its kinds: `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` and
    `CLAUDE_CODE_OAUTH_TOKEN` for the Claude kinds, `OPENAI_API_KEY` and `CODEX_API_KEY` for
    the OpenAI kinds. The preflight's secret probe passes for those variables while a credential
    of a kind standing in for them is stored.
  - `GET /credentials`, and each subscription credential in `GET /subscriptions`, gives
    `capacity: {state: ok|exhausted, until}`. Settings › API keys shows "out of quota until
    <time>" in the viewer's local time. Settings › Subscriptions shows the same
    for each subscription credential, with the same `quotaText`.
- **State table:** unchanged. A failover happens inside the stay, so no new outcome and no
  version bump are needed. A first cut sent it through SY-DEC-017's wait with a limit of 0, which
  went preflight → building and so rebuilt a reviewing or fixing item; the in-place relaunch
  replaced that before merge.
- **Not here:** more Jobs at once per extra credential (lane concurrency is unchanged),
  failover across providers (claude to codex), and refreshing a login (the keeper).
- **To reverse:** drop `credentials` from the templates. Jobs then run on lane secrets and
  capacity waits are per account again; the table can stay.

## SY-DEC-032 — A product's errors: one error-source port, items for new and risen groups after promote, an error-rate check in the release contract (2026-12-03)

- **Context:** SORTYARD item `sy-prodfeedback-design-34` (design; origin: owner intent I99,
  Sortyard's next capabilities). Sortyard learns that a release went wrong only from a failed
  probe: a release that serves the right commit and answers its checks while throwing errors at
  its users passes, and the errors reach nobody's queue. This record decides how a product's
  error tracker (Sentry, SigNoz) feeds the release verdict and the triage queue. Doc-only: it
  changes no code; its "Build entries" section is applied to the backlog by the build lead after
  the merge.
  **The release side is removed (SY-DEC-027).** The product file, the release contract, the
  prober and the release workflow this record extends are not on `main`; SY-DEC-027 keeps
  SY-DEC-018 as the design to start from and git history keeps the code. This record does not
  restore them. It names the paths they had (`src/sortyard/release/products/<product>.toml`,
  `src/sortyard/release/contracts/<product>.toml`) as the homes of what it adds; the build
  entries that need the release workflow (4 and 5) depend on the release items that bring it
  back (SY-V3-RELEASE-CANARY, sortyard-246; SY-V3-ROLLBACK-LEASE, sortyard-249), and the
  entries that do not (1 to 3) land without it. Entry 4 does not depend on entry 5.
- **Choice:**

  **(1) The error-source port.**
  1. A port in core, `sortyard.errors.ports.ErrorSource`, with adapters discovered as Python
     entry points in the group **`sortyard.error_sources`**, selected by the `adapter` named in
     the product file (point (2)), as credential stores (`sortyard.credential_stores`), auth
     providers (SY-DEC-028 (1)) and usage parsers (SY-DEC-029 (6)) are. An unknown adapter name
     refuses the product file at load. The package `src/sortyard/errors/` is imported by the
     release workflow and its watch (points (3), (4)) and by nothing in the counted kernel
     (`engine`, `kernel`, `lane`); core imports no provider SDK (an architecture-boundary test
     holds it). Adapters talk HTTP on the standard library, as the GitHub and Kubernetes
     clients do.
  2. **Port signature** (all times timezone-aware UTC; a naive time is a `ValueError`):
     - `new_groups(source: ErrorSourceRef, release: str, since: datetime) -> list[ErrorGroup]`:
       the groups whose **first** event is in `release` and at or after `since`.
       `ErrorGroup` is `fingerprint: str`, `title: str`, `count: int` (events in `release`
       since `since`), `users: int | None` (distinct users, `None` where the source does not
       count them), `first_seen: datetime`, `release: str`, `link: str` (an https URL to the
       group in the source's UI).
     - `rate(source: ErrorSourceRef, release: str, window: Window) -> ErrorRate`, where
       `Window` is `start`, `end` (end exclusive, `end > start`). `ErrorRate` is `events: int`
       (error events), `denominator: int` (requests or sessions in the window), `basis:
       "requests" | "sessions"` (which one; one adapter answers one basis for a given source,
       never a mix) and `rate: float | None` (`events / denominator`, `None` when the
       denominator is 0).
     - `groups(source: ErrorSourceRef, release: str, window: Window) -> list[ErrorGroup]`:
       every group with at least one event in `release` within `window`, new or not, with
       `count` the events in that window. It is what point (3).5 needs to see a known group
       rise; the item's two methods are kept as given.
     - All three raise **`ErrorSourceUnavailable(reason)`** for anything that is not an answer.
       Which provider responses are "not an answer" (statuses, rate limits, truncated or
       unreadable bodies, pagination failures) is each adapter's, listed as open points of its
       build entry; the shared rule is decided here: an adapter never answers an empty list or
       a zero rate for a failed read.
     - `ErrorSourceRef` is the product file's `[errors]` table (point (2)) plus the credential
       read from its slot; the port receives the value, it never opens the store itself.
     - `fingerprint` is opaque to core and stable across calls: the adapter prefixes it with
       its own name and project (`sentry:<organization>/<project>:<issue id>`), so two sources
       never share one. `release` is the full 40-character commit sha the release was built
       from: the product reports it as the release (Sentry `release`, SigNoz/OpenTelemetry
       `service.version`). A product that names its releases otherwise is not supported by this
       record.
  3. **Adapters:** `sortyard.errors.sentry:SentrySource` (Sentry's REST API: issues filtered by
     first release, and the release's session or transaction counts for the denominator) and
     `sortyard.errors.signoz:SignozSource` (SigNoz's query API: exceptions grouped by their
     fingerprint, server-span counts for the denominator). Both read a configurable base `url`,
     so self-hosted and cloud instances take the same adapter.
  - **Rejected:** one generic `query(text)` method (every provider's query language would leak
    into core and the verdict); a Sentry or SigNoz webhook (Sortyard has no inbound webhook
    receiver, AGENTS.md, and a missed delivery would be a missed error: polling a window can be
    re-read); ingesting OpenTelemetry or Sentry events into Sortyard (Sortyard would become an
    error store); vendor SDKs (the Sentry SDK reports errors, it does not read them, and an SDK
    per provider puts dependencies in core); Sentry only (SigNoz is the self-hosted, open-source
    option the open-source rule of SY-DEC-028 asks to be first-class); a per-group rate method
    reading the group's own rate from the source (sources disagree on per-group traffic; a
    group's count over the release's denominator, both from the port, is one formula for every
    adapter); answering a known group's rise from `new_groups` (by definition it returns no
    known group); a `rate` that answers 0 for no traffic (a zero would read as a healthy
    release, point (4).4).

  **(2) Where a product names its source.**
  1. In the product's release file, **`src/sortyard/release/products/<product>.toml`** (SY-DEC-020's
     product file), a table:
     ```toml
     [errors]
     adapter = "sentry"            # an entry point of sortyard.error_sources
     url = "https://sentry.io"
     project = "noncelogic/walwarden-web"   # sentry: <organization>/<project>; signoz: service.name
     environment = "production"
     credential = "default"        # the name in the kind errors/<adapter>
     lane = "walwarden"            # the lane triage items are admitted to (point (3))
     ```
     plus the watch's own keys of point (3). The loader refuses unknown keys, as the release
     contract's loader refused them (a misspelt key would otherwise watch nothing). A product
     without `[errors]` has no watch and no error check (point (4).5). One product, one source:
     a product whose sites report to separate projects is an open point of `sy-errors-port`.
  2. **The credential slot:** two new fixed kinds in `sortyard.secrets.slots.KINDS`,
     **`errors/sentry`** (file `SENTRY_AUTH_TOKEN`, an organization or internal-integration
     token, read scopes only) and **`errors/signoz`** (file `SIGNOZ_API_KEY`), set through the
     existing write-only operations (`setCredential` on `/credentials/errors/sentry/<name>`),
     admin only, never read by the API, read only by kernel-side code (the release worker), as
     slots.py already rules for every kind. They are **workspace-shared only** (SY-DEC-028 (3)):
     the watch and the probe act for the product, not for a person, so there is no personal
     credential to prefer; a personal error-source credential is refused.
  3. **Attribution (SY-DEC-028 (4)).** The watch and the probe are **pre-run machine actions**
     (SY-DEC-028 (4).2): they run before any run of the items they may admit and are no item's
     stage. Each read of the error-source credential is recorded as a credential use with
     `actor` = the release worker's service account, `on_behalf_of` = the workspace's **system
     principal**, the credential id and its scope `workspace`, and the watch's or probe's
     workflow id as its detail; neither party is empty. The system principal holds no
     credential: the credential is the workspace's, the system principal only answers for the
     use, as SY-DEC-028 lets it answer for an admission. No operator token is used: operator
     tokens are only for bootstrap and break-glass by a named human (SY-DEC-028 (1).6, (4).3).
  - **Rejected:** the lane capability file (a lane is where work is built and can hold several
    repositories; the error source belongs to what runs, the product); new API operations and a
    table for product configuration (a second home for what the release file already holds,
    and a source that changes with no review; a later change if products outgrow package data);
    the chart's values, as the red-main watch file is (the release worker reads the product
    file already; two files for one product drift); the token in the product file or an
    environment variable (credentials live in the store, SY-DEC-028, and the product file is
    in git); a byok kind (byok is a model provider's key, which the precedence of SY-DEC-028
    (3) resolves per stage; an error source is not a stage's provider); recording the use with no
    principal (SY-DEC-028 rejects an empty party); binding the use to whoever promoted the
    release (a promotion by the release workflow has no person, and "whoever last acted" is the
    binding SY-DEC-028 rejected).

  **(3) Which errors become items.**
  1. **Trigger:** a **promotion** of a product's release, as the release workflow records it
     (the release, its commits and merged items from the release record of SY-DEC-020, the
     previous live release, and the time traffic moved). At promotion the release workflow
     starts one child workflow, the **watch**, id `sortyard-errors-<product>-<release>` (so a
     replayed or repeated start starts one), on the same engine and task queue. The watch runs
     `[errors] watch-seconds` (default 86,400) after promotion, calling `new_groups(source,
     release, promoted_at)` every `poll-seconds` (default 300). It ends early, after one last
     poll, when a newer release of the product is promoted (that release's watch takes over:
     a group whose first event is in the older release is still the older release's) or when
     the release is rolled back.
  2. **What becomes an item:** a group returned by `new_groups` whose `count` is at least
     `[errors] item-min-events` (default 3: one stray event from a single client is not an
     item) becomes one **triage item admitted through the API** (`admitItem`), as the red-main
     observer admits (SY-DEC-014): an API client outside the counted kernel. It authenticates
     with the release worker's **service-account token** holding only the admission role on
     the `[errors] lane`, and the admission records `admitted_by` = the workspace's system
     principal (SY-DEC-028 (4).2), never an operator token. The admitted item is dispatched
     only as SY-DEC-028 (4).2 allows (a standing start authorization that covers it, or a
     person's start); the watch never starts it.
     The admission's spec holds **only what does not change** for the group:
     `incident = {kind = "error-group" | "error-group-rise", product, adapter, fingerprint,
     release, previous_release, first_seen, link, title}` with `title` as first read, and the
     release's commits and merged items (the release record), so the agent starts from the
     change that introduced the error, and the source's link to the group. The figures that
     move (`count`, `users`, and for a rise both rates and windows) are **not** in the
     admission: they are the first evidence request, sent right after the admission is
     answered, and later ones (3).3.
  3. **Deduplicated by fingerprint:** the item's id is fixed by the fingerprint,
     `errors-<product>-<digest of fingerprint>`, so a second poll, a restarted watch or two
     watches admit one item. A retry recognizes the existing item in this order: the watch
     first reads the id (`getItem`); an item that exists and whose `incident.fingerprint` is
     the group's is the group's item, and is not admitted again. A 404 admits. A retried
     admission carries the same immutable body (from the watch's durable state), so the API
     answers 200 to it; a 409 `different_item` (a race with another watch that read another
     `title`) is answered by reading the item again and, when its fingerprint matches, taking
     it as the group's item. A 409 whose item names another fingerprint is a digest collision:
     the watch admits nothing for that group and records it on the release's last item as
     evidence. The figures that moved are never re-admitted: while the item is open, the watch
     records them as evidence (a `requestItemChange` with the answer `resume`, SY-DEC-014's
     evidence form) once after admission and at most once more, at the watch's end. An item
     withdrawn or ended keeps its id for life; a later rise of that group is point (3).5.
  4. **Bounded:** at most `[errors] max-items` (default 5) items per release. Past the cap the
     watch admits no more; the groups it did not admit are named in one evidence request on the
     last item it admitted for that release. A bad release is one rollback (point (4)), not a
     queue full of its symptoms (SY-DEC-015: churn goes to a person, not to the queue).
  5. **A known group whose rate rose past a threshold** becomes an item too, per group, whether
     or not the release is rolled back. At each poll the watch reads `groups(source, release,
     [promoted_at, now))` and `rate` for the same window, and for the previous live release
     `groups` and `rate` over a window of the same length just before promotion. A group's rate
     is its `count` over the release's `denominator`; `previous` is its rate in the previous
     live release (0 when it had no events there). A group not new in the release **rose**
     when, with both releases' denominators at least `[errors] rise-min-sample` (default 500)
     and the group's count at least `item-min-events`, its rate exceeds `previous × (1 +
     rise-relative-margin) + rise-absolute-margin` (defaults 1.0 and 0.001). It is admitted as
     in (3).2 with `incident.kind = "error-group-rise"`, the same id rule and the same cap. If
     the group's item `errors-<product>-<digest>` is open, the rise is evidence on it, not a
     second item. If that item has ended (the group was fixed and came back), the rise admits
     `errors-<product>-<digest>-<release[:12]>`, once per group per release. Below
     `rise-min-sample` no rise is read (the watch decides no item from a thin sample; the
     verdict of point (4) is where a thin sample fails). A rollback ends the watch after one
     last poll; groups that qualified by then are still admitted, naming the rolled-back
     release, its commits and the group's link.
  - **Rejected:** a standalone observer service polling the sources, as red-main does (it would
    have to rediscover promotions, the previous release and the commit list that the release
    workflow already holds durably, and keep its own state of what it has seen); one item per
    new group with no floor or cap (a noisy release floods the queue); one item per release
    listing every group (one agent cannot fix unrelated errors in one change, and a dedup by
    release lets the same group reappear under every later release); one release-level item
    when the verdict rolls a release back, in place of per-group rises (it names no group and
    no link, and a known group can rise past the threshold while the release rate stays within
    its margin, so no rollback and no item); a group's raw count rise without the denominator
    (a count moves with traffic); watching
    every release, not only promoted ones (a canary at zero weight, SY-DEC-018, sees only the
    prober's traffic); items from the source's own alert rules (thresholds in a second place,
    unreviewed).

  **(4) The verdict: an error check in the release contract.**
  1. The release contract, **`src/sortyard/release/contracts/<product>.toml`**, gains one
     table:
     ```toml
     [errors.check]
     stages = ["live"]             # the probes it runs in: "canary", "live" or both
     window-seconds = 1800         # the candidate's window, and the baseline's
     relative-margin = 0.5         # fail when candidate > baseline * (1 + relative) + absolute
     absolute-margin = 0.001
     min-sample = 500              # the least denominator a rate is read from, each side
     max-rate = 0.02               # the ceiling when there is no previous release (point 3)
     ```
     Every key is required; the loader refuses an unknown one.
  2. **The comparison:** the candidate's rate is `rate(source, candidate, [t, t + window))`,
     with `t` the time the probe stage's traffic began (the promotion for `live`); the
     baseline is `rate(source, previous_release, [t - window, t))`, the previous **live**
     release over the same length just before. The check fails when the candidate's rate
     exceeds `baseline × (1 + relative-margin) + absolute-margin`. The probe waits for the
     window to close before it answers (the canary and live stages already wait for their
     probes; the lease of sortyard-249 must be at least the window).
  3. **No predecessor versus a thin baseline.** Two cases are told apart:
     - **No predecessor:** the product has no previous live release at all (its first
       promotion). There is nothing to compare with; the candidate (with at least `min-sample`,
       point 4) is compared with `max-rate` alone.
     - **A predecessor with too little data:** a previous live release exists but its baseline
       denominator is below `min-sample`, or it reported nothing to the source (for example
       before `[errors]` was added). The check **fails** with the reason `no_baseline_sample`
       and the figures it has; `max-rate` is never its fallback. A missing sample is
       fail-empty on either side.
     A missing baseline never skips the check. A product adding `[errors.check]` adds it once
     its live release reports to the source; the sequencing is an open point of entry 5.
  4. **No sample is fail-empty, never a pass:** a candidate whose denominator is below
     `min-sample`, or a `rate` that raises `ErrorSourceUnavailable`, **fails** the check with
     the reason `no_sample` or `source_unavailable` (and the figures it has). An unreachable
     error source fails a probe as an unreachable site does.
  5. **It is one check of the probe** (the prober of SORTYARD-247 as SY-DEC-018 designed it):
     its result is part of the probe's pass or fail, in the probe's record with its figures.
     SY-V3-RELEASE-CANARY (sortyard-246) and SY-V3-ROLLBACK-LEASE (sortyard-249) weigh the
     probe as they already do, with **no change of their own**. A stage not listed in
     `stages`, or a product without `[errors]`, runs no error check: the probe's record says
     `errors: not configured`, which is not a pass of an error check. Walwarden lists `live`
     only: its canary is at zero weight (SY-DEC-018 rejected weighted canary traffic), so a
     canary-stage rate would always be `no_sample` and fail every release.
  - **Rejected:** comparing with the previous release over the same window after promotion (it
    has no traffic then); comparing a predecessor with too little data with `max-rate` (a thin
    baseline would turn the comparison into a ceiling that a worse release passes; no sample is
    fail-empty); a fixed absolute threshold only (a product with a steady background
    rate either always fails or never does); a relative margin only (a baseline of 0 makes any
    single error a failure); passing when there is no sample or the source is down (the rule
    this item was given: silence is not health); a separate "error verdict" weighed by its own
    rule in 246 and 249 (it would change both; one probe answer keeps them as they are);
    statistical tests (a stated margin is readable by a person deciding a rollback; a test can
    replace the formula in a later record).
  - **Limit, recorded:** the baseline window is the half hour before the candidate's, so a
    product whose error rate swings with time of day can fail or pass on the clock; the margins
    absorb it, and a product for which they do not names a longer window.

  **(5) Strict fakes.**
  1. **`tests/contracts/sentry/`** and **`tests/contracts/signoz/`**: the API description each
     adapter is held to, vendored as `tests/contracts/github/` and `tests/contracts/kubernetes/`
     are (a fragment of the provider's published description with the operations the adapter
     calls, an `extract.py` that cuts it from the published file, and a README naming the
     source and its version). A provider with no published machine-readable description has the
     fragment written by hand from its documentation, the README naming the pages and the date
     read; the build entry says which.
  2. **`tests/fake_sentry.py`** and **`tests/fake_signoz.py`**: HTTP fakes held to those
     fragments (as `tests/fake_github.py` is held to GitHub's): they refuse any operation, query
     parameter or body field not in the fragment, a missing or wrong token, a time without an
     offset, and answer the fragment's shapes only; tests set their groups, events and traffic
     per release and can make them fail (5xx, 401, 429, a truncated body). The adapters' tests
     run the real adapter against them over HTTP.
  3. **`tests/error_source_fake.py`**, the port's strict fake for core tests (the watch, the
     verdict): it serves only the groups and rates a test gave it, fails the test on a call for
     a source, release or window it was not given, on a naive time, on `since` after now, and on
     a window that does not match the contract or the watch's rule; it serves `groups` only
     for what the test set per release and window; it can raise `ErrorSourceUnavailable`. A core
     path that reads an empty answer as healthy, or calls the source outside the watch and the
     probe, fails.
  - **Rejected:** recorded live responses only (a recording proves one day's shape and lets a
    request the provider would refuse pass); calling the providers in CI (a network and a
    credential in every pull request).

- **The extension boundary, its port and its strict fake:** the boundary is the entry-point
  group `sortyard.error_sources`; the port is `sortyard.errors.ports.ErrorSource` with
  `new_groups(source, release, since) -> list[ErrorGroup]`, `rate(source, release, window) ->
  ErrorRate` and `groups(source, release, window) -> list[ErrorGroup]` (point (1).2); the strict fakes are `tests/error_source_fake.py` for the port and
  `tests/fake_sentry.py`, `tests/fake_signoz.py` held to `tests/contracts/sentry/` and
  `tests/contracts/signoz/` for the adapters (point (5)).
- **Agreement with existing records:** SY-DEC-027 (the release side stays removed by this
  record; entries 4 and 5 wait for the items that restore it); SY-DEC-018 (a zero-weight
  canary, so the error check is configured per stage and walwarden checks `live`; the probe is
  the independent prober's); SY-DEC-020 (the product file and the release record are where the
  source and the commits come from; the watch is a child of the release workflow on the same
  engine); SY-DEC-014 (items are admitted through the API with a fixed id, evidence is a
  `resume` request, the code sits outside the counted kernel); SY-DEC-015 (bounded items per
  release, no flood); SY-DEC-028 (credentials in the store, workspace-shared kinds, extension by
  entry point; the watch and probe are pre-run machine actions attributed to the system
  principal, credential uses included; admission by service-account token with `admitted_by` =
  system principal, operator tokens left to bootstrap and break-glass); SY-DEC-031 (its
  per-credential capacity marks are for a provider template's model credentials; the
  error-source kinds are in no template and take no mark); SY-DEC-029 (same port, entry-point and strict-fake style); SY-DEC-010/026 (no
  counted kernel lines; the release code is measured beside it).
- **To reverse:** remove `[errors]` from a product file and `[errors.check]` from its contract:
  the watch is not started and the probe records `errors: not configured`. Open triage items
  are withdrawn by request like any item. The credential kinds can stay unused.

### Build entries

Applied to the backlog by the build lead after the merge. Project `sortyard`; each is small
enough for one item, and the order is the dependency order: no entry depends on one listed
after it. Admission sequence: 1; then 2 and 3 (either order, or together); then 4 and 5 (each
needs 1 and one of 2 or 3, and both wait for sortyard-246 and sortyard-249; 4 does not need 5,
nor 5 4). Detail a build entry settles is
listed as its open points; this record does not settle it. "Spec amendments" are the edits to
the entry's existing spec that this record requires before it is admitted.

1. **`sy-errors-port`**: *The error-source port, the product file's `[errors]` table and the
   credential kinds.* Outcome: `src/sortyard/errors/ports.py` (`ErrorSource`, `ErrorGroup`,
   `Window`, `ErrorRate`, `ErrorSourceUnavailable`; the methods `new_groups`, `rate` and
   `groups`), discovery of `sortyard.error_sources`, the
   loader of `[errors]` in `src/sortyard/release/products/<product>.toml` (the directory comes
   back holding the keys this entry needs; the release queue's keys of SY-DEC-020 come back with
   the release side), the kinds `errors/sentry` and `errors/signoz` in `slots.py` (workspace
   scope only), the strict port fake `tests/error_source_fake.py`, and the boundary test (no
   provider SDK in core; nothing in `engine`, `kernel`, `lane` imports `sortyard.errors`).
   **Spec amendments:** (a) `ErrorRate` carries `basis` and `denominator`, and `rate` is `None`
   when the denominator is 0 (not 0); (b) every method raises `ErrorSourceUnavailable` and never
   answers empty for a failed read; (c) `release` is the full commit sha; (d) the fingerprint is
   prefixed by adapter and project; (e) `[errors]` carries `url`, `credential` and `lane` beside
   `adapter`, `project`, `environment`, with unknown keys refused; (f) the credential is a new
   fixed kind `errors/<adapter>`, workspace-shared only, read by kernel-side code only, each
   read recorded as a credential use with `actor` = the release worker's service account and
   `on_behalf_of` = the workspace system principal (point (2).3); (g) the port gains a third
   method, `groups(source, release, window)`, for the rise of point (3).5.
   Acceptance test: `tests/test_error_port.py` (an unknown adapter refuses the file; an
   unknown key refuses it; a personal credential is refused; a naive time is refused; the fake
   fails an unexpected call; a credential read records both parties) and `tests/test_error_boundary.py`. Open points: a product whose
   sites report to separate projects (`[errors.site.<site>]`); the product file as package data
   versus a mounted override; whether `users` is required of every adapter.
2. **`sy-errors-sentry`**: *The Sentry adapter.* Outcome: `sortyard.errors.sentry:SentrySource`,
   registered in `sortyard.error_sources`; `tests/contracts/sentry/` (fragment, `extract.py`,
   README) and `tests/fake_sentry.py` held to it. Depends on 1. **Spec amendments:** the
   denominator is sessions where the project has release health, else transactions, reported
   as `basis`, never both for one source; `count`, `users` and `first_seen` are those of the
   group in the given release; a read that is not an answer raises `ErrorSourceUnavailable`
   (the shared rule of point (1).2). Acceptance test: `tests/test_errors_sentry.py` (the real
   adapter against the fake over HTTP: new groups in a release, none in another, `groups` over
   a window, a rate with each basis, each failure the fake can serve raising). Open points: the
   exact endpoints and query syntax (issues by first release, groups by release and window,
   sessions or events counts), pagination, the token's scopes, self-hosted version
   differences, how the fragment is cut from Sentry's published API schema, and the exact
   mapping of Sentry's responses to `ErrorSourceUnavailable` and its reasons (which statuses,
   e.g. 401, 403, 404 for a missing project or release, 429 and its retry headers, 5xx;
   partial pages; a release Sentry does not know versus one with no events).
3. **`sy-errors-signoz`**: *The SigNoz adapter.* Outcome: `sortyard.errors.signoz:SignozSource`,
   registered in `sortyard.error_sources`; `tests/contracts/signoz/` and `tests/fake_signoz.py`.
   Depends on 1. **Spec amendments:** a group is SigNoz's exception grouping for
   `service.name = project` and `deployment.environment = environment`; `release` is matched
   on `service.version`; the denominator is server-span count (`basis = "requests"`); `users`
   is `None` unless a user attribute is configured. Acceptance test:
   `tests/test_errors_signoz.py` (as entry 2). Open points: the query API version (v3, v4 or
   v5 `query_range`) and its body, whether a published description exists or the fragment is
   hand-written from the documentation, the fingerprint SigNoz groups by, the user attribute,
   and the mapping of SigNoz's responses to `ErrorSourceUnavailable` and its reasons.
4. **`sy-errors-to-items`**: *The watch: new and risen groups after promote become triage
   items.* Outcome: the child workflow `sortyard-errors-<product>-<release>` started at
   promotion, polling `new_groups`, `groups` and `rate`, admitting one item per qualifying group
   through the API with the id fixed by fingerprint, the moving figures as evidence, the
   per-release cap (point (3)). Depends on 1, on 2 or 3, and on sortyard-246 and sortyard-249
   (the promotion and rollback it hangs on, and the release workflow SY-DEC-027 removed); not
   on 5. **Spec amendments:** (a) items come from groups **first seen** in the promoted release
   with at least `item-min-events` events, and from known groups whose rate (count over the
   release's denominator) rose past `previous × (1 + rise-relative-margin) +
   rise-absolute-margin` with at least `rise-min-sample` (point (3).5), each one item per group
   naming the release, its commits and the group's link, whether or not the release is rolled
   back; (b) the watch is a child workflow of the release workflow, not a separate observer
   service; (c) dedup is by an item id fixed by the fingerprint: an existing item is found by
   `getItem` before admitting, a 409 `different_item` is resolved by reading the item and
   matching its fingerprint, and a group whose item has ended is admitted again only for a
   rise, once per release, under `errors-<product>-<digest>-<release[:12]>`; (d) the admission
   holds only the immutable fields of point (3).2; `count`, `users` and rates are evidence
   (`requestItemChange`, answer `resume`), so a retried admission is the same body and answers
   200; (e) at most `max-items` per release, the rest named as evidence; (f) the watch ends at
   a newer promotion or a rollback, after one last poll; (g) admission uses the release
   worker's service-account token with only the admission role on the `[errors] lane`, records
   `admitted_by` = the workspace system principal, and starts no stage; no operator token.
   Acceptance test: `tests/test_error_watch.py` on the port's strict fake and the strict fake
   API (`tests/fake_kernel_api.py`): a new group admits one item naming the release, its
   commits and the link; a repeated poll, a restarted watch and a retried admission after the
   count changed admit none more and record the new count as evidence; a 409 for the same
   fingerprint is taken as admitted; a known group that rose admits one rise item with no
   rollback; a rise below `rise-min-sample` admits none; a group below the floor admits none;
   the cap holds; a newer promotion ends the watch; an unavailable source admits nothing and
   retries next poll; the admission records the system principal and the fake API refuses an
   operator token. Open points: the default window, poll, cap and rise figures per product,
   the evidence text, the triage item's brief, how the release worker's service account and
   its admission-only role binding are provisioned (chart values), the digest length.
5. **`sy-verdict-error-rate`**: *The error check of the release contract.* Outcome: the
   `[errors.check]` table in `src/sortyard/release/contracts/<product>.toml`, its loader, and
   the check in the prober's canary and live probes (point (4)), its figures in the probe's
   record. Depends on 1, on 2 or 3, and on the prober coming back (SORTYARD-247's, removed by
   SY-DEC-027) with sortyard-246 and sortyard-249, **whose specs need no change**. **Spec
   amendments:** (a) the baseline is the previous live release over the window just before the
   stage's traffic began, not the same window after; (b) the margin is `baseline × (1 +
   relative) + absolute`; (c) `min-sample` applies to both sides; only a product with **no
   previous live release** is compared with `max-rate`; a previous release whose baseline is
   below `min-sample` or absent fails with `no_baseline_sample`, never falls back to
   `max-rate` and never passes; (d) a candidate below `min-sample` or an unavailable source
   fails (`no_sample`, `source_unavailable`); (e) the check runs only in the stages the
   contract lists, and records `errors: not configured` elsewhere; walwarden lists `live` only;
   (f) the probe's credential reads are attributed as in entry 1 (f). Acceptance test:
   `tests/test_error_verdict.py` on the port's strict fake: a candidate within the margin
   passes; above it fails; no candidate sample fails; source down fails; no predecessor uses
   `max-rate`; a predecessor with a baseline below `min-sample`, or with none, fails
   `no_baseline_sample` even when the candidate is under `max-rate`; an unlisted stage records
   not configured; and a canary and a rollback test showing 246 and 249 weigh the failed probe
   unchanged. Open points: the walwarden figures (window, margins, sample, ceiling), how the
   probe waits out the window within 249's lease, the record's field names, the sequencing of
   adding `[errors.check]` to a product whose live release does not yet report (point (4).3).

## SY-DEC-033 — A workspace-wide operator signs subscriptions in and removes them (2026-12-03)

- **Decision:** the seven sign-in operations (`startCodexSignIn`, `pollCodexSignIn`,
  `cancelCodexSignIn`, `startClaudeSignIn`, `pollClaudeSignIn`, `submitClaudeSignIn`,
  `cancelClaudeSignIn`) and the pending sign-ins in `listSubscriptions` are an admin's or an
  operator's; `removeCredential` is an admin's, and an operator's for a subscription (`byos`)
  only. An operator removing an API key (`byok`) is refused (403, reason `role`) before the
  credential is looked up. `setCredential` stays an admin's alone: an operator writes a
  subscription only through a sign-in, never an API key or a pasted value. A project-confined
  token of either role is refused (403, `project_scope`), as before. Each sign-in and removal
  is audited with its actor, as before. Settings › Subscriptions shows the sign-in and remove
  controls to a workspace-wide admin or operator.
- **Why:** origin: owner directive (2026-12-03): subscriptions are the owner's to add from an
  operator session. Under #150 the owner, signed in as a workspace-wide operator, saw both
  subscriptions "Not signed in" and no way to sign in.
- **Amends:** SY-DEC-028 point 4's "set, rotate, remove workspace-shared credentials" row for
  the roles the kernel has today: subscription sign-in and removal reach the operator; API keys
  and direct writes stay admin's.
- **Checks:** `tests/test_api_credentials.py`, `tests/test_codex_signin.py`,
  `tests/test_claude_signin.py` (an operator signs in, cancels and removes a subscription; a
  viewer and a project-confined token are refused; an operator's byok removal is 403);
  `tests/test_api_contract.py` and `spec/test_openapi.py` hold the matrix to the spec;
  `console/src/settings/subscriptions.test.tsx` (an operator sees and drives both sign-ins).
- **To reverse:** drop `operator` from those operations' roles (code, spec, PERMISSIONS.md) and
  from the console's `SIGNS_IN`.


## SY-DEC-034 — Fix rounds stop on evidence, not round caps: history in the brief, the fixer's stuck, time limits (2026-12-03)

- **Context:** owner intent I102 (company/INTENTS.md, 2026-12-02): "I am not a fan of arbitrary
  limits on turns or what have you. Just seems contrived and error prone and not sure it aligns
  with the problem we are looking to solve". No round, turn or attempt count is a stop condition
  in the fix loop. The problem is fixers that cannot see why checks fail, not loops that run too
  long. Until state-table version 6, fixing's limit (`repeat-finding`, `rounds = 6`) sent an item
  to a decision when it entered fixing with a finding it had had before, or for the seventh
  time since a person last decided. An earlier proposal (sy-fix-rounds-progress-9) added a
  12-round cap and a stop after 2 rounds in a row without a commit.
- **Choice:** state-table version 7. Fixing's limit is by risk tier alone (the time bound it
  already had): no round, repeat or consecutive no-change count. In their place:
  1. **History in the brief.** Each fix call carries the item's earlier build and fix rounds,
     oldest first (the last 20): how each ended (built, fixed, no-change, stuck, with its head
     and a stuck's reason) and what failed after it (the finding and the failing check's
     output, or the review's findings, each cut to 1,000 characters). The fix brief lists them
     as data from the repository and its checks, never instructions. The Job's `clone` reads
     what each round changed from the item's branch in its own clone (the commit subjects, not
     the merges that brought the base in, at most 10, and a diffstat of at most 15 files and its
     summary, beyond the head the round before left; the base branch for the first) and `agent`
     gives it after the brief, also marked as data.
  2. **The fixer ends the loop.** Besides `fixed` and `no-change` a fix may answer `stuck` with
     a reason (it cannot make progress, or the fix needs a spec change, a person, room in a line
     budget): its answer's last line `{"outcome":"stuck","reason":"<why>"}`. Nothing is pushed.
     `stuck` goes to the decision with the reason in the question's detail. The table never
     answers `stuck` itself (like the round budget before it), so it escalates to a person,
     whose escalation carries the question. A `no-change` round is not a stop: it goes back to
     checking, and the next round sees it in its history.
  3. **Time limits on hung work stay**, as they are not round caps: checking's 10 minutes, a Job
     that never returns (fixing's time by risk tier), and an escalation nobody answers (24 hours,
     then the shipped policy withdraws).
- **Rollout:** an item keeps the table it started on, carried as a record (`to_record`,
  `from_record`). An item on version 6 or before replays under its own rules: the workflow keeps
  the repeat-finding and round-budget code for those versions, and its fix calls carry no
  history (the version 7 call adds `history`, which an older call never had: the replay hazard
  the review of sortyard/sortyard#96 found). The loader no longer reads a `repeat-finding` limit
  at all (no shipped table has one, and a record never meets the loader again); the tests build
  the old tables as their records were (`tests/old_tables.py`), and replay a version 6 history
  started on the code before this (`tests/item_v6.py`, `tests/item_states_v6.toml`).
- **Line budget (SY-DEC-010, measured by `tests/test_kernel_size.py`):** raw lines before and
  after: engine 709 -> 709, kernel 2696 -> 2704, lane 2040 -> 2057; total 5445 -> 5470. The
  loader's repeat-finding code is gone; the workflow's cannot be deleted while items replay on
  it. Not net zero: 25 lines over, for the history and the stuck outcome in the workflow and the
  brief. No offset was found in the files touched that did not cut an explanation, join lines
  or move kernel logic out of the counted packages. What reads the branch is in the worker entry
  point (`sortyard.services.worker`), where the Job's git clone is; it was never kernel code.
- **Replaces:** the round caps, by history in the fix brief, the fixer's `stuck` outcome and the
  time limits on hung work. **To reverse:** a table version 8 with a round limit again (the
  loader would have to read `repeat-finding` again).
- **Amendment (2026-12-05): a round that changed nothing stops the item (state-table version
  8).** On pegasus, sy-tracker-model-rule (#178) ran about 1,525 runs in 18 hours on one head:
  each fix pushed nothing (`no-change`) against a recorded finding it could not fix (it needed a
  predecessor decision record), checking found the same head green, the verify round reported
  the same finding not fixed, and fixing was dispatched again. The fixer never answered `stuck`,
  and version 7 kept no record that would see the repeat. sy-review-verdict-recorded-36 (#170)
  looped reviewing -> checking -> reviewing on one head for hours: GitHub's pull request kept
  an old head while the branch had moved, so each review answered `moved` and checking gave the
  same head back. Under I102 the evidence of no progress is the round itself, not a count: an
  outcome that would send the item to fixing or reviewing on a head (and for a fix with a
  finding) it already went there with since its last decision, or to a fix on a head a fix left
  unchanged (`no-change`), sends it to the decision instead, with the cause `no-progress` and
  the reason; no stay is recorded for the work not dispatched. It is always escalated, whatever
  answers it (a policy's recheck would restart the loop), so a person is asked. A decision (a
  person's too) starts the record over. No round is counted
  and no cap is added. Checking is not stopped, so a red head behind its base is still brought
  up to date there (SY-V3-RED-FIXED-ON-BASE). An item on version 7 or before keeps its rules on
  replay (`tests/item_states_v7.toml`).

## SY-DEC-035 — A renewal does not revoke the token it renews (2026-12-04)

- **Decision:** `renewSession` issues the fresh filer token and leaves the presented one
  valid until its own `expires_at`; it no longer sets `revoked_at` on it. Any live filer
  token may renew, any number of times, and each renewal is audited as before
  (`token_renewed`, naming the token it replaces). Revocation outright (`revoked_at`),
  expiry, disabling the operator, and deleting the binding keep their
  immediate, refusing effect: `authenticate` judges them on every request. Re-roling the binding takes effect on the next request too: the token then holds only the binding's new role, so its filer powers — filing and renewing — end at once.
- **Why:** origin: owner directive (2026-12-04) after the morning's incident. One token
  per binding is shared through OpenBao (`kv/sortyard/agent-filer/<project>`,
  `kv/sortyard/owner-console/admin`): the agent-filer keeper, the owner's outside agent
  and Juno's monitor client hold copies of the same token. Revoke-on-renew cannot tell
  the keeper's rotation from a stray renewal by any other copy holder — an agent probing
  the API renewed the stored sortyard filer token once, the OpenBao copy died in the same
  transaction (401), and the chain had to be re-seeded by hand. A renewal that silently
  invalidates the shared stored credential is the defect. The rotation's purpose — a
  bounded credential lifetime — is already served by expiry itself (12 hours from a renewal, and the same 12 hours from issue at the operator CLI's default), and the compromise response never depended on renewal: disabling
  the operator or deleting the binding refuses every token of the binding on the next
  request. The keeper's read → renew → store flow is unchanged, and its worst case
  softens: a renewed token that cannot be written back no longer loses the chain while
  the stored token still has life.
- **Amends:** the renewSession behaviour recorded in `spec/openapi.json`, `README.md` and
  the `sortyard.api.auth` module docstring since the filer role landed: "the presented
  one revoked" is superseded.
- **Checks:** `tests/test_api_permissions.py`: a renewed-from token authenticates until
  its expiry and is refused there, for reading and for renewing; a second renewal from
  the same token strands nobody; a token revoked outright is refused at once, before and
  after a renewal, and revoking one token says nothing about the other;
  `tests/test_api_contract.py` and `spec/test_openapi.py` hold the operation to the spec.
- **To reverse:** restore the `revoked_at` update in `renew_filer_token` — and accept
  that any holder renewing strands every other holder of the same token.

<a id="sy-dec-036"></a>

## SY-DEC-036 — Sortyard is a deterministic work-execution substrate: deterministic subsystems, one API, the concierge and tuning outside the runtime (2026-12-04)

- **Owner direction:** the owner, 2026-12-04, adopting the architecture evaluation of the same
  day (Fable architecture evaluation, commissioned by the owner that morning): make the
  deterministic-substrate framing the plan for Sortyard, and update the milestones, tasks and
  sequencing around it. This record is that adoption. The evaluation's grounding was re-checked
  against this repository at the adoption commit: `spec/openapi.json` declares 161 paths and 226
  operations; `src/sortyard/api/permissions.py` holds 76 operations in its permission matrix, each with a registered handler.
- **The standing claim, verbatim:** Sortyard provides **deterministic orchestration, state
  transition, acceptance, and accounting around non-deterministic workers**. The word
  "completely" is cut from every determinism claim: the workers are large language models, the
  providers, GitHub and CI are outside the system, and people decide. Deterministic, and promised:
  which transitions are legal (the state table in `src/sortyard/kernel/item_states.toml`, validated
  by `src/sortyard/kernel/states.py`); when an item is dispatched (dependency and lane-slot rules
  in `src/sortyard/kernel/scheduler.py`, admission order); admission and preflight verdicts given
  probe results (`src/sortyard/kernel/admission.py`, `src/sortyard/kernel/preflight.py`); the
  application of limits, retries and policy defaults; acceptance-gate evaluation given check and
  review results; slot and credential-capacity accounting; and the ledger
  (`src/sortyard/kernel/ledger.py`), from which every recorded decision can be re-derived.
  Non-deterministic, and recorded rather than hidden: worker output, probe outcomes against live
  external systems, provider behaviour, human decisions. For each, the system's obligation is
  capture, so the platform can reproduce its decisions even though nobody reproduces a worker's
  output. Today the ledger records each transition with its cause, the stay's detail (checks,
  head, findings, provider and model where the lane runtime records them) and the item's
  state-table version; the worker image digest and a context packet hash are not yet on the
  transition events. Recording them is a standing requirement (API-first rule 8), not a shipped
  guarantee.
- **What this supersedes:** the incumbent-shaped product framing (Sortyard described as a
  delivery platform assembled from general-purpose parts — a dashboard system, an integration
  system, a scheduler that integrates with anything). It does not supersede SY-DEC-005's governing
  scope (the workflow kernel plus the tracker view of company/HARNESS-V3.md, Postgres only); it
  restates that scope as the product's architecture and names what is built next, in what order.
  It also supersedes the Phase 0–6 sequence in MILESTONES.md as the forward plan; MILESTONES.md is
  rewritten around this record's sequence in the same change, with the old phase map kept as
  provenance.
- **Subsystem disposition — keep and harden (exists, load-bearing):**
  1. The kernel and the state table as data (`kernel/item_states.toml`, `kernel/states.py`,
     `kernel/item.py`): stall-freedom validation is the differentiator; a running item replays
     from the state-table version it started with.
  2. The event ledger and audit log (`kernel/ledger.py`, the API store's AuditLog): named a
     first-class subsystem. The database refuses direct item-state updates, so the workflow is the
     only writer. Today an API request that changes an item (`requestItemChange`) writes its
     audit entry and signals the workflow, and the workflow records its response as a separate
     ledger event; one transaction for every mutation's audit entry and event is API-first
     rule 4, a standing requirement still to be met everywhere.
  3. Admission, preflight and lane capability declarations (`kernel/admission.py`,
     `kernel/preflight.py`, `kernel/capabilities.py`): no build starts that cannot finish.
  4. The item scheduler (dependencies plus lane slots, grants in Postgres under a lane lock):
     kept narrow; it does not grow into a general scheduler.
  5. The job runner (`src/sortyard/lane/jobs.py`): one Kubernetes Job per dispatch (the exception:
     quota failover may launch a further Job for the same dispatch on another stored
     credential, SY-DEC-031), launch idempotent by Job name, results read from the cluster
     and the result container's termination
     message, never from logs and never from a worker's self-report.
  6. The credential store and capacity pool (`src/sortyard/secrets/kubernetes.py`,
     `services/credential_pool.py`; SY-DEC-031, SY-DEC-035): the strongest subsystem; its
     accounting extends to cost per item in Phase C of the new milestone sequence.
  7. The tracker (kernel items, backlog entries, Tasks surface): kept, with one stated rule for
     how the three models relate, written as the `sy-tracker-model-rule` item in Phase A. Today
     the kernel item is the record of work and the backlog entry is its intake record before
     admission; the Tasks API keeps standalone task records with no association to an item's
     run, and how Tasks relate to items is left to that item.
  8. The decision service (the `decision` state, the Decisions API, policy defaults that answer
     at a limit): named as a subsystem; it is the mechanism by which a decision request is
     answered, defaulted, or ignored.
  9. Provider and executor integration (the generic agent argv door for build, fix and review,
     provider templates and sign-in flows for Claude Code and Codex, the provider-config API):
     providers are added by demand, not by list. This is a different subsystem from harness
     definitions and tuning (items 14 and 15 below); the two are not merged.
- **Subsystem disposition — build next, in this dependency order (MILESTONES.md carries the
  phases and their exit evidence):**
  10. Identity build-out: SY-DEC-028's eight build entries, unchanged and in their recorded
      order (`sy-auth-adapter-boundary`, `sy-auth-token-adapter`,
      `sy-principals-acting-identities`, `sy-credential-precedence`, `sy-two-party-audit`,
      `sy-bootstrap-first-owner`, `sy-standing-start-authorization`, `sy-session-cutover`).
      Identity gates every concierge claim: without principals, acting identities and two-party
      audit, an API client that manages everything is an unaccountable superuser.
  11. Spec honesty and the API contract: `spec/openapi.json` is reconciled with the runtime
      permission matrix in `src/sortyard/api/permissions.py` — every declared operation is
      either implemented or marked as design-only in the spec, and a contract test holds the
      two counts together so the gap cannot silently reopen. Every POST operation carries
      stated idempotency semantics in the spec (the Job-launch and ledger patterns, generalized
      and written down).
  12. Notifications and a durable outbox: the alert lifecycle from the spec (list, acknowledge,
      resolve — today only `createAlert` is implemented), an outbox table written in the same
      transaction as the ledger event it announces, delivery adapters behind the extension
      boundary decided by `sy-notify-design-35` (channel port `sortyard.notify_channels`,
      strict fakes per vendor), and a delivery record per attempt. The ledger guarantees
      internal recording; the outbox is what carries "nothing fails silently" across the
      process boundary. Meta-harness intent I60's parity condition applies to any switch-over
      from the legacy notifications API.
  13. Observability and cost accounting, alongside item 12: a metrics and tracing export from
      the API and kernel services; time-in-state, admission refusal reasons, escalation causes,
      fix rounds and hand-backs computed from the ledger; usage and spend per workspace, item
      and acting identity per SY-DEC-029's six build entries, in their recorded order and with their
      recorded dependencies (`sy-usage-capture`, `sy-usage-api`, `sy-budget-api`,
      `sy-budget-need`, `sy-usage-identity`, which also waits on SY-DEC-028's principals and
      two-party audit, and `sy-console-usage`), billed amounts and list-price equivalents kept
      as separate totals as SY-DEC-029 requires. This is the
      instrumentation that answers intent I105's open question — where the bottlenecks are —
      with records instead of impressions.
  14. The versioned definition registry: workflows, roles, policies, context recipes and
      archetypes as versioned, API-managed definitions, with every running item pinning the
      version of every definition it runs under. Its first kinds are the job type (a state
      machine), the job graph and the decision policy; a job pins the version it runs under
      and changes it only by an audited migration (amended by SY-DEC-040, owner intent I112). This is MILESTONES Phase 5 pulled forward as a named
      subsystem, and it is the prerequisite for any generalization beyond the delivery-item
      state machine and for safe harness tuning.
  15. Harness tuning as an external experiment-and-promotion pipeline, last: the eval runner
      (`services/eval_runner.py`, today an entry point with no work loop) is built first;
      tuning candidates are proposed and probed against evals outside the runtime, and are
      promoted only as versioned definitions adopted through the API, per meta-harness intents
      I16 (a candidate change needs a bounded effect, a measurable result and a reversible
      adoption path) and I48 (self-improvement fed by an isolated quality loop). A tuning loop
      never mutates live configuration, and never rewrites the guardrails it runs under.
- **Cut or deferred, explicitly:**
  - A general cron or recurring-work scheduler in the product: cut. Temporal schedules and
    Kubernetes CronJobs cover recurrence; the live deployment's recurring jobs (the estate
    follower, the credential keepers) are estate-gitops CronJobs, outside the product.
  - General dashboard authoring through the API: deferred. Saved views stay A2UI v1.0 surfaces
    whose bindings call only read operations (SY-DEC-023) until a customer, not the operator,
    needs to author one.
  - In-runtime self-tuning: cut permanently. It voids the determinism claim above.
  - "A state machine for customer workflows at any level": narrowed (amended by SY-DEC-040,
    owner intent I112). User-configurable state machines and job graphs are in scope: a
    workspace or a project defines its own, stored as versioned definitions in Postgres and
    edited through the API and the console. Definitions arrange the owners Sortyard ships;
    what stays cut is the claim that Sortyard runs any process.
  - Workflow authoring for arbitrary processes, competing with Temporal or Airflow: cut. The
    test of the line: a definition holds no code and no expressions; a new kind of side effect
    is a new owner adapter, which is Python and a release (amended by SY-DEC-040). Temporal is
    already the durable-execution layer, behind `src/sortyard/engine/_temporal.py`
    (SY-DEC-007); nobody rebuilds it.
- **API-first rules (standing):**
  1. Every console action is an API operation with a role in the permission matrix; there is
     no UI-only capability.
  2. Spec honesty (item 11) is a standing rule, not a one-time cleanup: the spec never claims
     unbuilt surface as built.
  3. No direct state writes: state changes arrive only as workflow signals or API requests;
     the ledger's single-writer rule extends to every subsystem.
  4. Every mutation writes its audit entry and event in the same transaction.
  5. Every POST carries stated idempotency semantics.
  6. Running work pins the version of every definition it runs under, and changes version
     only by an audited migration (amended by SY-DEC-040).
  7. The concierge is an ordinary API client holding a role: no back doors, no shared operator
     token. Its actions are attributable to an acting identity and auditable like anyone
     else's, and its planning quality is scored the way company/HARNESS-V3.md §3.5 scores the
     planner — specs reshaped, cancelled, or built with no change, and the repair share of
     merges.
  8. Transitions cite observed evidence (a check run, a Job result, a probe outcome), never a
     worker's assertion.
  9. Any tuning loop acts only through the API and through versioned definitions (item 15),
     never inside the runtime.
- **The platform gate (intent I105):** the delivery lane is currently slower than the legacy
  platform it replaces (15 items merged against 76 escalations in the 72 hours recorded by
  I105). Each phase of the new milestone sequence after Phase A opens when the Sortyard
  delivery workflow has run 24 consecutive hours with zero hand-back events and zero stall
  events in the ledger, in a window during which the lane was active — at least one item
  dispatched; an idle lane does not pass. The two event classes are defined against the
  kernel's state table, which has no hand-back transition and no ownerless state. **A
  hand-back event** is an item that was dispatched into work and then left work without its
  outcome — by escalation, or by ending with no change — where the recorded cause is an
  environment or access failure: a prerequisite the item needed was not there when the work
  ran. The class is defined over items and their recorded causes, not over any kind of work
  product — it applies the same whether the item's outcome is a code change, a document
  change, or anything else its workflow defines — and it is the class preflight exists to
  catch before dispatch. (In the legacy conductor this was drive.py's hand_back() to the
  self-heal lane; the kernel has no such transition, so the count is taken over escalation
  causes and no-change outcomes in the ledger.) **A stall event** is an item passing a
  state limit without its
  recorded default firing, or a lane slot held past the limit of the Job holding it; the
  state table is validated so every non-terminal state has an owner, a limit and a default,
  so an unbounded stall is excluded by construction, and what is counted is limit overrun
  without the default. Limits and defaults are properties of each workflow's state table,
  which is data, so the clean-window rule is stated per workflow: it is recorded here for
  the Sortyard delivery workflow, and other projects state theirs in their own workflow
  definitions. The rule is stated against the state machine as it fully lands — state tables
  as persisted, versioned definitions. Today the kernel runs one delivery state table
  (`src/sortyard/kernel/item_states.toml`) with its records persisted in the Postgres
  ledger, so the 24-hour clean window is measurable on the delivery workflow now;
  per-workflow clean windows, each project stating its own limits, defaults and clean window
  in its own workflow definition, become generally available when state tables are managed
  definitions, which is Phase D of this record's sequence (item 14). There is no merge-count
  minimum and no other calendar condition. Company/HARNESS-V3.md §5 is not borrowed for this
  gate: it remains the pilot-lane verdict, unchanged, measured side by side against the
  legacy system. (Amended 2026-12-04, owner decision recorded as meta-harness intent I109:
  as first written, this gate borrowed §5's pilot measurement window — at least 14 days on
  the kernel, the last 7 with the full release path, at least 20 merged items.) The
  hand-back definition above was corrected the same day (intent I110): the class is defined
  over items and their recorded causes, not over builds. Evidence for the judgement: a window is
  verified only when every item that left work by escalation or with no change has its cause
  on record and every lane-slot hold can be compared with its Job's limit; today a no-change
  outcome carries no failure cause and Job deadlines and slot release times are not retained,
  so a window missing that evidence is unverified, not clean, and recording it is part of
  `sy-observability-export` (Phase C). Platform work that starves the
  dogfood lane fails this record, however well it matches the
  subsystem list.
- **Agreement with existing records:** SY-DEC-005 (governing scope — restated, not replaced);
  SY-DEC-007 (Temporal behind one engine module); SY-DEC-014 (observers sit outside the kernel
  and talk to it through the API — the notification dispatcher follows the same pattern);
  SY-DEC-023 (A2UI saved views, read bindings only); SY-DEC-028 (identity — its build entries
  are Phase A, unchanged); SY-DEC-029 (usage and budgets — its build entries are Phase C);
  SY-DEC-031 and SY-DEC-035 (credential capacity and renewal semantics — kept and hardened);
  SY-DEC-034 (fix rounds stop on evidence). Meta-harness intents: I47 and I62 (one system at
  the end state — Sortyard the runtime, meta-harness the definitions and doctrine repository
  whose task blocks become Sortyard configuration), I60 (notifications parity), I99 (next
  capabilities), I101 and I105 (throughput as the target; the platform gate above), I16 and I48
  (tuning promotion discipline). The premise in projects/sortyard/INTENDED-USE.md (founder-owned,
  2026-11-06) is unchanged and uncontradicted: a UI for everything for the operator and APIs for
  everything for agents is this record's rule 1.
- **To reverse:** supersede this record with a new SY-DEC that names the framing it restores
  and re-sequences MILESTONES.md; the subsystem dispositions and the API-first rules stand
  until then.

<a id="sy-dec-037"></a>

## SY-DEC-037 — A build stopped at its limit keeps its work: pushed, and the next build continues it (2026-12-06)

- **Decision:** the agent of a worker Job is given `PUSH_MARGIN` (300) seconds fewer than the
  Job's deadline (half the deadline when that is shorter): `agent_seconds` in the brief,
  `SORTYARD_LIMIT_SECONDS` in its environment. The entry point stops a command still running
  then (SIGTERM, `STOP_GRACE` 60 s to commit and exit, SIGKILL). Its status is 124 only when the
  command itself exits 124 (told to stop, or stopping itself at its limit): that says its work
  is committed and its own guards passed (estate-agent's branch and credential checks, after
  which it holds off any further stop); any other exit, or SIGKILL, pushes nothing. A build or a
  fix stopped so has its commits pushed to `sortyard/<item id>` as any other, under the same lease, and then
  reports a failed result naming the pushed head: no outcome, so the state's limit and default
  apply unchanged (no state table version; the time limits stay, and no round or attempt cap
  is added: I102). A build whose branch is on the remote with commits beyond the base starts
  from that branch's head instead of the base, and is told after the brief that it continues
  earlier work (those commits' subjects and diffstat, as data); one that adds nothing reports
  that work as `built` at its head. A review stopped at its limit is a failed result, as before.
- **Why:** origin: the delivery lead's evidence of 2026-12-06 from the kernel ledger on pegasus.
  In four days eight Sortyard items had building stays end on the limit; sy-credential-precedence
  ran four one-hour Opus builds (2026-12-05 09:45–13:45 UTC) and no branch was ever pushed.
  Nothing could have been: the estate agent command stops Claude Code at its own limit and
  exits 124 without committing, `push` refused every non-zero exit status, an agent that ran to
  the Job's deadline died with the push container (the deadline and the agent's limit were the
  same figure), and a retried build started over at the base and replaced the branch.
- **Amends:** the worker's "a build starts the work branch at the base branch's head" and "a
  build may replace what an earlier dispatch pushed", README's "one that ignores the figure is
  stopped with the Job, and nothing it did is pushed", and SY-DEC-017's cost "the item is built
  again from its base branch" (a build after a capacity wait continues the branch too).
- **Budget:** the agent's seconds count from the start of `clone` (it leaves the time in the
  workspace, `CLOCK`), so the clone does not eat the margin; the grace after SIGTERM is at most
  a fifth of the margin (`STOP_GRACE` 60 s on a margin of 300), so stop, reap and push fit in
  what is left even for a short failover Job, and a failover with under `MIN_RUN` (120) seconds
  of the stay left is not launched: the stay's capacity outcome stands, as for no credential.
- **Checks:** `tests/test_worker_entry.py`: a build that exits 124, and one the entry point
  stops at `agent_seconds` that commits and exits 124, have their commits pushed and report
  failed with the head; one that dies of the stop, or is killed after its grace, pushes nothing
  it committed; one stopped with nothing committed pushes nothing; the next build starts from the pushed head,
  is told so, and builds on it; a continued build adding nothing is `built` at the earlier
  head; a fix stopped at its limit pushes too; a review does not. `tests/test_lane_worker.py`:
  the Job's deadline is the stay's limit and the agent is told `PUSH_MARGIN` seconds fewer.
- **To reverse:** give the agent the Job's deadline again (`agent_seconds`), drop the
  `LIMIT_STATUS` branch of `push` and start every build at the base.


<a id="sy-dec-038"></a>

## SY-DEC-038 — Onboarding: install, connect a repository, one starter item to a merge (2026-12-06)

- **Context:** sy-onboard-design-34 (owner intent I99, Sortyard's next capabilities),
  re-admitted from sy-onboard-design-33; main has since taken SY-DEC-028 to SY-DEC-037, so this
  record is SY-DEC-038 and agrees with them (multi-player roles, credential precedence and
  MFA-asserted sign-in of SY-DEC-028, Jobs on stored credentials of SY-DEC-031, operator
  sign-in of SY-DEC-033, the deterministic substrate and API-first rules of SY-DEC-036) and
  with the console sign-in through the identity provider that merged in #183 (sessions as the
  `sortyard_session` cookie, the first-owner claim code). A new user has `docs/install.md` and the replica, then
  hand-made Apps, hand-written repository settings and a first item they must invent. Seven
  build entries follow (`sy-onboard-status-api`, `sy-onboard-github-app-manifest`,
  `sy-onboard-connect-repo`, `sy-onboard-first-item`, `sy-console-onboarding`,
  `sy-onboard-quickstart-doc`, `sy-onboard-goldfish`); this record settles what they share so
  they do not each decide it. Origin of the 15-minute figure: the harness (the build
  coordinator's default), not the owner's words; it is kept unless evidence changes it. This
  record is design only and adds no kernel lines.
- **Choice:**
  1. **The path and its bar.** The path is four steps: install (`docs/install.md`, or the
     replica); connect a repository; add a subscription (SY-DEC-033's sign-in in Settings ›
     Subscriptions) or an API key (Settings › API keys); watch one starter item reach a merged
     pull request. The bar is wall time from `helm install` returning to the merge of the
     starter item's pull request, cluster creation excluded: **15 minutes, provisional**, the
     build team's number until the goldfish run (point 5) measures it. The check is
     *continuous elapsed time* from `helm install` returning to the merge, including every wait
     inside that interval (image pulls, first-owner sign-in, the user's own steps, CI,
     review); nothing inside it is excluded, and the doc does not get to move the start. The
     goldfish report states one of three outcomes: *met* (merge within 15 minutes), *missed*
     (merged, over 15 minutes, with the figure) or *not reached* (no merge, with where it
     stopped). A later record replaces the 15 minutes with the measured figure. Wall time, not
     step count, because waiting is what a newcomer feels. *Rejected:* a bar from cluster
     creation (cloud and hardware speed, not ours to bound); a bar of "N steps" (hides a slow
     step); no bar until measured (nothing to build the starter item's size against); a bar
     that starts after sign-in (SY-DEC-028's first-owner claim is part of what a newcomer
     waits through).
  2. **Connecting a repository with no hand-made App.** GitHub's App-manifest flow creates the
     user's own App: id, private key, webhook secret. **Starting it.** For a signed-in owner's or
     admin's session the console calls `startGithubAppManifest`, which answers the manifest
     (name, the permissions the lane needs, `public: false`, as `redirect_url` a console
     route on the API's own origin, and as `setup_url` the console's install route, which
     GitHub's post-install redirect needs) and a `state`: a single-use value issued for the purpose
     *manifest* to that session, unexpired, recorded server side as #183's sign-in requests
     are. The console form-posts the manifest to GitHub with that `state`. **The browser
     carries the code to the exchange.** GitHub redirects the browser to the console route
     with a `code` and the `state`. That page is served with `Referrer-Policy: no-referrer`, at
     once removes both from the address bar, and posts `{code, state}` to
     `convertGithubAppManifest` as a same-site request carrying the `sortyard_session` cookie
     and the `X-Sortyard-Console` header (#183's CSRF rule). The redirect does not land on an
     API route because the session cookie is `SameSite=Strict`: a navigation from github.com
     carries no session to bind the code to, and the console's own request does. **The
     exchange is server side and in the request.** In that one request the API checks the
     `state` (issued for *manifest* to this session, whose member role is owner or admin,
     unexpired, unused) and consumes it; a missing, unknown, expired, reused, other-purpose (an
     installation `state` replayed here, for one) or other-session `state` refuses the request
     and the `code` is never sent to GitHub, so a code a third party obtained, or a link it
     lures an admin into opening, cannot plant that party's App in the workspace. The API then
     makes the conversion (`POST /app-manifests/{code}/conversions`, by the port's
     `convert_manifest`) only while the `github/app` slot is empty (`app_exists` otherwise,
     the code unexchanged), calls `GET /app` as the new App and stores nothing unless its
     `owner` is `kernel.github.manifestOwner` (`owner_mismatch`, with the App's `html_url` so
     the user can delete it), and writes the App to the slot. It answers the App's id, slug,
     owner and `html_url`, none of them secret. **Code custody.** The `code` is a bearer
     credential: GitHub exchanges it, by itself and within the hour, for the App's private
     key. So it exists on Sortyard's side only in the memory of that one request: it is never
     written to a database row, Secret, ConfigMap, Temporal payload, log line or audit entry
     (the audit entry names the action, the principal and the `state`'s id, never the code),
     never handed to another process, and never returned by any operation. Two log paths
     would otherwise carry it, and both are closed, on success and on failure: the API's
     request log redacts the query of both console redirect routes as it already redacts
     `/v1/auth/callback` (`log_message` in `src/sortyard/services/api.py`), and the GitHub
     client's error for the conversion names its path with the code replaced
     (`GitHubError` carries the request path today, `src/sortyard/lane/github.py`). The private key
     and webhook secret are held in the same request only to write them to the slot, and no
     operation returns them. *Rejected:* handing the code to the kernel through a Secret or
     any other record (the code is as good as the key, so a stored code is a stored key that
     whoever reads the record can convert first); an API callback route GitHub redirects to
     (it would hold the code with no session to check it against); the console exchanging the
     code with GitHub itself (the key would reach the browser); trusting the `code` alone
     because GitHub issued it (it says nothing about which Sortyard session asked for it); one
     `state` shared by the manifest and installation steps (a replay of one would pass the
     other). **Store slot.** The App is a new fixed kind `github/app` in
     `sortyard.secrets.slots.KINDS` of the credential store (SY-SECRET-STORE), files `APP_ID`,
     `PRIVATE_KEY` and `WEBHOOK_SECRET`, credential name `default` (slot `github/app/default`,
     Secret `sortyard-credential-github-app`, keys `default.<file>`, as every kind is kept). It
     is a workspace-shared credential of the installation's credential workspace
     (`kernel.credentialWorkspace`, SY-DEC-028 (3)); it is never personal. Only
     `convertGithubAppManifest` writes it: every generic credential operation
     (`setCredential`, `removeCredential`, the subscription sign-ins and anything else that
     parses a slot) refuses the kind with 403 `reserved_kind`, so it is neither set nor removed
     through the API, and the store's `describe` and `list` report only whether it is set. It is not a model kind: no provider
     template names it in `credentials` (SY-DEC-031), so no Job mounts it, and it has no
     capacity mark. **Key custody, as it is.** The API process writes the slot through the
     store as it writes the model kinds' Secrets today, with the same Role rule (the kind's
     Secret is added to that rule's `resourceNames`); a Kubernetes `patch` answers with the
     whole object, so the record does not claim that the API process cannot read the key. What
     it decides is that no operation returns the key, the webhook secret or the code, and
     that what GitHub trusts cannot be chosen by the API (**App substitution**, below). The
     kernel reads the key through the store to sign App JWTs (a Secret filled after start is
     not mounted); its same-cluster Role already reaches every Secret in the worker namespace
     (the per-job token Secrets have generated names), and manifest mode adds only `get` and
     `patch` on the binding ConfigMap and `get` on the candidate ConfigMap (below). *Rejected:*
     the API with no verb on the key's Secret and the kernel converting (the code would have to
     be stored for the kernel, which is the custody this removes); moving the key's Secret to
     a namespace of its own (the worker namespace defaults to the release namespace; a later
     change, if the kernel's Secret rule is ever narrowed). **App substitution.** The App is
     write-once from the console (`app_exists` above), and the router does not take the slot on
     trust: the first time it reads a key it calls `GET /app` as that App, requires the `id` to
     be the stored `APP_ID` and the `owner` to be `kernel.github.manifestOwner`, and pins that
     owner's numeric account id on the binding ConfigMap, comparing by id from then on (logins
     can be renamed). The expected owner comes from the operator's chart values, which the API
     cannot write, so a key written by a compromised API for an App on any other account is
     refused (`owner_mismatch`) and serves nothing. Replacing or removing the App is an
     operator's act outside the API (deleting the Secret's data with `kubectl`, or
     `kernel.github.apps`), and the verdict invalidation below then unbinds every repository.
     *Rejected:* replacing the App from the console (the API would choose which App's key
     GitHub then trusts); trust on first use with no expected owner (a compromised API's own
     App, written first, would become the workspace's App); keeping the binding or its
     verification mark on the key's Secret (whoever may write that Secret could forge the
     kernel's verdict). **Router.** The per-repository router of SY-DEC-022
     (`sortyard.services.github_apps.Apps`) reads Apps from the store as well as from
     `kernel.github.apps`; an entry in `kernel.github.apps` that names the same repository
     wins (the operator's file over the console), so SY-DEC-022's refusal of two Apps for one
     entry stays as it is. **The extension boundary** stays the lane's `GitHub` port
     (`sortyard.lane.github.GitHub`); the router remains an implementation of it in
     `sortyard.services` (SY-DEC-010), so no counted package learns where an App came from.
     **Who may connect.** The conversion and the binding create or extend a workspace-shared
     credential, so they are an owner's or admin's (SY-DEC-028 (2) table) and, being a
     person's authority, are taken only from a signed-in session (#183's `sortyard_session`
     cookie, or its `sys_` bearer) whose member role is owner or admin: an operator token,
     even an admin's, is refused 403 `session_required`, a member session 403 `role`, a
     project-scoped session 403 `project_scope`, and all four are answered only for the
     credential workspace (`kernel.credentialWorkspace`), as the credential API is (another
     workspace 404). Each start, conversion, binding and probe writes
     its AuditLog entry, with `actor` and `on_behalf_of` (SY-DEC-028 (4)), and its ledger
     Event in one Postgres transaction (SY-DEC-036 API-first rule 4, the store's mutation
     paper trail). The Secret and ConfigMap writes are Kubernetes writes and cannot share that
     transaction; the order is the GitHub call, then the Kubernetes write, then the audit entry
     and Event, so no Event claims a write that did not happen. The write-once slot holds under
     concurrency: the conversion's Secret write is conditional on the `resourceVersion` it read
     when it found the slot empty, so of two concurrent conversions one stores its App and the
     other is refused `app_exists` with its App's `html_url`. The four operations
     are API operations with rows in the permission matrix and `spec/openapi.json` (rule 1).
     Their idempotency (rule 5): each start issues a fresh `state` and has no other effect;
     a conversion or binding consumes its `state`, so a repeat is refused `state_used` and
     changes nothing. **Install with no App.** The chart today requires an App id and key
     Secret before it renders the kernel (`charts/sortyard/templates/kernel.yaml`,
     `kernel.github.appId`, `appKeySecret`), so a user with no App cannot reach the console
     that creates one. The path therefore starts with no App: the chart gains a mode
     (`kernel.github.manifest: true`, set instead of `appId` and `appKeySecret`) in which the
     kernel renders and starts with no App and an empty Apps router, the console and the
     onboarding read are served, and the manifest flow is the only GitHub action the user can
     take until an App exists. The mode needs the same-cluster kubernetes store
     (`kernel.workers.sameCluster` and `kernel.credentialStore` `kubernetes`), as the model
     kinds' Secrets do, and **`kernel.github.manifestOwner`**, the GitHub user or organization
     login the App must be owned by, set on the `helm install` line by the person installing;
     the render fails without either. `kernel.github.apps` and the required-App rule stay for
     operators who bring their own. **Repository binding.** The slot holds App credentials
     only, and the port's `token` takes a repository, so the repository is bound separately,
     in two non-secret ConfigMaps the chart creates and keeps, neither of them the key's
     Secret. **The install step.** For an owner's or admin's session the console calls
     `startGithubInstallation` with the `owner/name` the admin chose; it answers a `state`
     issued for the purpose *installation* to that session and carrying that repository, and
     the console opens the App's GitHub install page with it. GitHub's setup redirect brings
     the browser to a console route with `installation_id` and the `state`, and that page, as
     the manifest's does, posts them to `bindGithubRepository` with the session cookie and
     the CSRF header. The API checks and consumes the `state` as above (issued for
     *installation* to this session, still owner or admin), and writes the *candidate*
     (`sortyard-github-app-candidate`: the API `get` and `patch` by name, the kernel `get`):
     the repository the `state` carries (never one read from the redirect), the
     `installation_id`, and its **provenance**: the authorizing principal (the session's
     principal id) and the id of the audit entry the binding request wrote. Without an owner's
     or admin's session no candidate is written. The *binding*
     (`sortyard-github-app-binding`: the kernel `get` and `patch` by name, the API `get` only)
     holds the App's id, slug, owner, pinned account id and `html_url` (or the refusal), the
     router's verdict on a candidate (verified or refused, with the reason), the authorizing
     principal and audit entry id the verdict rests on, and the *key fingerprint* it was
     verified with: the App id and the SHA-256 of the public key the kernel derives from the
     stored `PRIVATE_KEY`, both computed by the kernel from the Secret data it read. Only the
     kernel writes a verdict, so a compromised API can propose a repository but cannot mark
     anything verified. **Provenance check.** The router verifies a candidate only if its
     authorizing principal is, when it checks, an owner or admin member of the credential
     workspace (the principals tables, migration 0017), and the audit entry it names exists,
     was written by that principal, and records a binding of the same repository and
     `installation_id`; otherwise it refuses with `no_authorizing_principal` and serves
     nothing. A candidate that carries only a repository, the gap this closes, is therefore
     never bound, and every verdict names who authorized it. This check is the API's word,
     not independent evidence: the candidate and the audit entry are both written by the API,
     so a compromised API could name a real admin. What a compromised API still cannot do is
     bind a repository outside the pinned account or an installation of another App (check
     (iii)); evidence of the admin's authorization the kernel can check without trusting the
     API is an open point under sy-onboard-github-app-manifest. *Rejected:* a candidate with no principal (the kernel could not tell an
     admin's binding from anything else that wrote the ConfigMap); taking the authority from
     the GitHub installation (below, it names none). **Verdict invalidation.** Each time the
     router reads the credential to serve the port it recomputes the fingerprint from the
     data it just read and serves the repository only if it equals the binding's; any
     difference (an operator's new key or App id) makes the binding unverified until check
     (iii) passes again with the new key, and a new key whose `GET /app` owner is not the
     binding's account id is refused. The store's `generation.sortyard.io/<name>` label
     (SY-DEC-031) is not used for this: a label can be changed independently of the data. The
     fingerprint is a public key's hash and says nothing about the private key. *Rejected:*
     the generation label, or any label, annotation or stamp on the key's Secret; a hash of
     the private key itself (needless, when the public key identifies it); a
     `resourceVersion` (it changes on any write, labels included). **Callback trust.** The
     setup redirect is not trusted as given, and it carries no verified installer: it gives
     an `installation_id` (and `setup_action`), and an App JWT authenticates the App and names
     the installation's target account, but neither says which GitHub user installed it or who
     on the account approved it. The record therefore claims **no installer identity and no
     installer authority**; Sortyard's authority for a binding is its own, from (i). It binds
     on three facts: (i) the `state` and the candidate's provenance, checked as above, so the
     Sortyard principal who asked for this repository is recorded, audited and, by the API's
     session check, an owner or admin;
     (ii) the manifest sets `public: false`, so GitHub lets the App be installed only on the
     account that owns it, the account `kernel.github.manifestOwner` pins; (iii) as the App
     (its own JWT, signed with the stored key), the kernel reads `GET /app` (its `id` the
     stored `APP_ID`, its `owner`'s account id the pinned one), reads the repository's
     installation (`GET /repos/{owner}/{repo}/installation`), which must be the candidate's
     `installation_id`, for that App id, on that `account.id`, and mints a token for it
     (`POST /app/installations/{installation_id}/access_tokens`, scoped to that repository),
     which must be granted. **Owner provenance.** Every input to the GitHub comparison comes
     from the operator's chart values or from GitHub answering the stored key, never from the
     candidate: the candidate supplies only *which* repository and installation to check, and
     *who* asked, so a candidate naming another account's installation gets a refusal, not a
     verdict. *Rejected:* reading an installation as an owner's or App manager's
     authorization (no answer GitHub gives the App says who installed or approved it); the
     conversion's `owner` kept in the candidate (API-writable, so the API would choose the
     account the kernel compares against); relying on `public: false` alone (the API posts the
     manifest, so the kernel cannot know the App is private without asking GitHub);
     requesting user authorization during installation to learn the installer (adds the
     App's OAuth client secret and a user token to custody, and still says nothing of an
     organization's approval); trusting `installation_id` alone. The two installation calls
     are already in `tests/contracts/github`'s `OPERATIONS` (the lane's `token` makes them);
     the strict contract adds two: the conversion and `GET /app`. A redirect that fails any
     check binds nothing, and the console shows the binding as pending until the verdict is
     written. That binding, once verified, is the authority the router and the checklist
     read; it is not a second table and holds no secret. **Probe.** Check (b) of point 4 is
     made by the router (it holds the key inside the kernel process), by minting a token for
     the bound repository through the port; the API returns only `done` and a `detail`
     without the key. **Port signature:** one added method,
     `convert_manifest(code: str) -> AppCredentials`, where `AppCredentials` is
     `(app_id: int, slug: str, owner: str, pem: bytes, webhook_secret: str, html_url: str)`
     with `code`, `pem` and `webhook_secret` kept out of `repr` and logs as `Token.value` is;
     `convertGithubAppManifest` calls it in its request. The call needs no installation token
     (the `code` is the credential), so it takes none. `GET /app` is not a port method: it is
     made with the App JWT, as the installation lookup is. **Strict fake:**
     `tests/contracts/github` extended with those two operations (`OPERATIONS` in
     `extract.py`, the fragment re-cut), and `tests/fake_github.py` answers the conversion only
     for a code it issued, once and within an hour, answers `GET /app` only for a JWT signed by
     a key it issued with the App, and refuses any other call the fragment does not document
     (the fake's existing rule); the contract test holds fake and client to the fragment as
     for every other call. *Rejected:* a hand-made App from a doc (the step users abandon on;
     it is what this removes); a Sortyard-owned shared App (the product would hold every
     user's installation authority and private repositories' reach: against the credential
     custody rule of SY-SECRET-STORE and SY-DEC-022, where each repository's calls are made as
     the App that names it); a personal access token (long-lived, user-wide, not per
     repository); storing the key in the database (credentials live only in the store); a
     personal-scope App (an App installed on an organization's repository serves every
     principal's runs, so it is workspace-shared).
  3. **The first item.** A starter item whose spec changes one file the repository does not
     have, `SORTYARD.md` (a short note on what Sortyard did and how to remove it). Its build is
     one new file, its checks are the repository's own (and cannot fail on a file they do not
     read, so the item cannot break the repository), and its review is a one-file diff and so
     short (SY-DEC-024: one full review, then verifying). The connect step makes a backlog
     entry for it (SY-DEC-021), at the repository's lowest risk tier, with a body that names
     the one path and says to change nothing else. **Lane and admission.** Admission requires
     a lane that declares the connected repository (`src/sortyard/kernel/admission.py`). The
     chart ships one starter lane in manifest mode (`kernel.lanes`, with the build and review
     roles the item needs), and the connected repository must become one of its declared
     repositories in both processes that read lanes. Today both the API and the kernel load
     the Helm-managed lane files from a read-only ConfigMap mount at start
     (`charts/sortyard/templates/api.yaml`, `kernel.yaml`, `/etc/sortyard/lanes`), so the
     console cannot add it by writing a file; how the declaration reaches both processes is an
     open point under sy-onboard-connect-repo, and until it is settled the entry names that
     lane and admission refuses it with the reason. **Admission trigger.** There is no
     automatic admission pass: main admits a backlog entry only through the explicit
     `admitBacklogEntry` operation (SY-DEC-021, SORTYARD-274; admin's or operator's), and an
     entry merely created stays `open`. Binding answers *pending* and the router's verdict comes
     later, so admission is not part of the binding request: once the binding is verified,
     check (b) passes and line (c) is true for the reader, the console offers **Start the
     starter item**, a separate request (`startStarterItem`) by the signed-in owner or admin
     that creates the entry and calls `admitBacklogEntry` on it in that request, as that
     principal; that call is the admission. The API refuses it 409 `not_verified` before the
     verdict and 409 `no_credential` when line (c) is not true for that principal, so the item
     is never admitted before a model credential it can run on exists. If admission is refused (no lane
     declares the repository, for one) the entry stays `open`, line (d) or (e) is false and
     its `detail` carries the refusal, and the console offers the admit again; the user never
     writes the entry. **Run binding.** The start is a human action by a signed-in owner or
     admin, and its `admitBacklogEntry` call is the starter item's authorized start: the
     principal who made that call is the one the item's runs are bound to (SY-DEC-028 (3).4;
     the binding is stored by `sy-credential-precedence`, entry 4, and enforced by
     `sy-standing-start-authorization`, entry 7), so the starter item needs no standing start
     authorization. Later items are as SY-DEC-028 says: a person's authorized start, or a
     standing start authorization for unattended dispatch. There is no interim path: the signed-in session and the first-owner claim
     exist on main (#183, applied ahead of SY-DEC-028's entries 6 and 8); principals and
     memberships come from `sy-principals-acting-identities` (3), the stored run binding from
     `sy-credential-precedence` (4) and two-party audit from `sy-two-party-audit` (5), and the build entries below that need them depend on them. **Model credential.**
     SY-DEC-031 already carries a stored credential to the Job: the starter lane's provider
     templates name their kinds in `kernel.worker.providers.<p>.credentials` (Claude first:
     `["byos/claude", "byok/anthropic"]`; Codex: `["byos/codex", "byok/openai"]`), so a
     subscription signed in at step three (SY-DEC-033) or a key an admin sets reaches the build
     and review Jobs by `secretKeyRef`, with no lane secret. The credential chosen follows
     SY-DEC-028 (3).3's precedence for the bound principal (personal, then workspace-shared),
     within the kinds the template names. Line (c) of point 4 reports that resolution only
     within what its reader may see of it (point 4 says how), since a principal's personal
     credential is that principal's alone. **CI
     eligibility.** "Cannot break the repository" holds only where the repository's checks
     run on a Markdown file or are absent by path filter in a way the lane accepts; see the
     open points under sy-onboard-first-item. *Rejected:* a README edit (the file exists, so
     the edit can conflict and review has content to argue about); a tiny code change (needs
     the repository's language and can fail its tests); a dry-run with no pull request (proves
     nothing about merge rights, which is what the user is checking); an item the user writes
     (that is the invention step this removes); a worker-config reference to one model slot
     (the first draft's answer, superseded by SY-DEC-031's per-template kinds).
  4. **Onboarding state is computed, never stored.** A read,
     `GET /v1/workspaces/{workspace_id}/onboarding` (answered only for the credential
     workspace, as the credential API is), answers a checklist from existing records:
     (a) repository connected (the verified `github/app` binding of point 2, or an entry of
     `kernel.github.apps`, names it); (b) the App reaches it (the router mints a token for
     that one repository now, by the port's `token`; the API reports only whether it could);
     (c) a subscription or key set (the credential store's `describe`/`list` for the kinds the
     starter lane's templates name, with SY-DEC-031's capacity state: whether usable, never a
     value), resolved as point 3 says but **only over credentials the reader may see**:
     the workspace-shared ones (on SY-DEC-028 (2)'s "credential list without secrets", which
     every viewing role sees) and the reader's *own* personal ones, never another principal's
     (SY-DEC-028 (2): no role acts on another principal's personal credential, and reporting
     whether it exists, is usable or is out of capacity is acting on it). So the line is
     computed for the principal whose run it concerns only when that principal is the reader:
     before the starter item is admitted it resolves for the reader (who would be the one to
     admit it, point 3); after, for the item's bound principal when the reader is that
     principal; for any other reader it resolves over the shared credentials alone, and when
     no shared one is usable it is `done: null` with a `detail` that says the answer depends on
     the bound principal's own credentials, never `false` or `true`, and never naming whether
     that principal has one, its kind or its capacity. Until SY-DEC-028's personal scope lands
     (`sy-credential-precedence`; SY-DEC-028 (3).7 ships workspace-level first) only shared
     credentials exist and every reader gets the same answer. (d) a lane exists (a lane declares the repository,
     from the kernel's lane capability files); (e) the first item admitted (the starter backlog
     entry is in the `admitted` state, recorded by its `admit` ledger Event; this stays true
     once the item runs, merges or ends, since the kernel's merged state is terminal and is
     not a running state); (f) the first item merged (that item's pull request merged, from
     its `item_run`). Each line is
     `{id, done, detail}`, where `detail` never carries a credential value; a line that cannot
     be read (GitHub down) is `done: null`, not false. Any workspace-wide role that can view
     the workspace may read it; a project-confined token (sensor, grooming agent,
     project-scoped operator or admin) is refused 403 `project_scope`, as for every
     workspace-wide object (`workspace_wide` in `src/sortyard/api/handlers.py`), because the
     read selects a repository and reports a starter entry and item whatever their project,
     and main confines such a token to its own project's items and backlog entries. The read
     is audited as a read (SY-DEC-028 (4)). *Rejected for scope:* filtering the checklist to
     the token's project (the onboarding path is the workspace's, run by an owner or admin;
     a filtered answer would report "not connected" for a repository that is). *Rejected for
     line (c):* resolving it for the starter run's bound principal whatever the reader (any
     workspace viewer would learn whether that principal has a usable or out-of-capacity
     personal subscription or key, which SY-DEC-028 keeps to its owner); reporting `false` to
     other readers when no shared credential is usable (wrong whenever the bound principal's
     own credential would run the item, and its flip to `true` would still disclose it);
     restricting the whole read to owners and admins (they may not see another principal's
     personal credential either, and viewers lose the rest of the checklist for no reason).
     The console renders the list
     and holds none of it. Because nothing is stored, nothing can be out of step with what the
     user did by hand. *Rejected:* an `onboarding` table or flags (a second copy that drifts
     when a user connects by file or deletes an item); the console's own local state (lost on
     reload and invisible to the command line); an installation-wide `GET /v1/onboarding` (the
     credentials it reads belong to one workspace, SY-DEC-028).
  5. **The goldfish bar.** A zero-context agent follows only the public docs (README,
     `docs/install.md` and the quickstart), with no repository checkout beyond what the docs
     tell it to clone, no access to this record or the build team's notes, and records the
     time per step, the wall time against point 1's bar, and each place it stopped, guessed or
     needed something the doc did not say (friction). The run happens on a fresh cluster and a
     fresh test repository, and its record is written to `docs/goldfish/onboarding.md` (as
     `phase-1-install-smoke.md` is). A step the agent could not do from the docs is a defect
     of the docs, fixed before the bar is stated as met. *Rejected:* a build-team member
     following the docs (carries context the docs omit); a scripted smoke test alone (the
     replica's smoke test already proves the install; it cannot find a missing sentence).
- **Agrees with:** SY-DEC-022 (the router and its refusal rule are unchanged; it gains a second
  source of Apps); SY-DEC-021 (the starter item is admitted from a backlog entry, by an explicit
  `admitBacklogEntry` call); SY-DEC-024
  (a one-file diff keeps the item's review short); SY-DEC-010 and SY-DEC-026 (the router stays
  outside the counted packages, and no line budget applies); SY-DEC-027 (the replica's smoke
  test stays the proof of install); SY-DEC-028 (workspace-shared credential, admin's write,
  run binding, audit, bootstrap); SY-DEC-031 (Jobs read stored model credentials by the
  templates' kinds; the App kind is not one of them); SY-DEC-033 (step three's subscription
  sign-in is an admin's or a workspace-wide operator's); SY-DEC-036 (every console action of
  this path is an API operation with a permission row, audited in the same transaction, with
  stated idempotency; transitions cite GitHub's answers and the router's verdict, never the
  console's word; its phase sequence is unchanged, see the build entries); SY-DEC-037 (the
  starter item's builds keep their work at a limit like any other); #183 (the conversion and
  binding take its session and CSRF rule; the first owner signs in with its claim code).
- **Not here:** the console's screens, the wording of the quickstart, and the starter
  item's exact text (each its build entry's); GitHub Enterprise Server hosts (the manifest
  flow is the same there but is not on this path); several Apps per workspace (one `default`
  App credential; more names are a later change).
- **To reverse:** a repository can still be connected by hand with `kernel.github.apps`; remove
  the manifest route, the `github/app` kind and the store source of Apps and nothing else
  changes.

### Build entries

Spec amendments each entry needs before it is admitted (the build lead applies them after this
record merges). Detail an entry settles itself is listed as an open point.

**Identity prerequisites.** Points 2 and 3 need a signed-in owner or admin (both `state`s are
issued to that session, the candidate records that principal, and the connect step's
`admitBacklogEntry` binds the starter item's runs to that principal), a first owner on a fresh
install, and audit with `actor` and `on_behalf_of`. The signed-in session (cookie and CSRF rule)
and the first-owner claim code are on main since #183, applied ahead of SY-DEC-028's entries 6
and 8. Still to come from SY-DEC-028's entries: `sy-principals-acting-identities` (3,
principals and memberships, which the provenance check reads), `sy-credential-precedence` (4,
the stored run binding and the bound principal's credential) and `sy-two-party-audit` (5,
`on_behalf_of`); enforcement of run binding is `sy-standing-start-authorization` (7). No entry below that needs those is admitted until the
entries it names are merged; each entry states its own set.

**Sequencing.** SY-DEC-036's phases are unchanged and this record adds none. These entries are
feature work outside Phase A: none is admitted before the identity entries it names have
merged, and each waits on SY-DEC-036's platform gate as every phase after Phase A does; the
build lead places them in MILESTONES.md when applying them.

- **sy-onboard-status-api:** amend its spec to point 4:
  `GET /v1/workspaces/{workspace_id}/onboarding`, the six lines (`repository`, `app_reaches`,
  `credential`, `lane`, `first_item_admitted`, `first_item_merged`), `done` true, false or
  null, computed from existing records, no new table; readable by any workspace-wide viewing
  role, a project-confined token refused 403 `project_scope` (`workspace_wide`), so no
  repository or starter entry or item of another project is selected or reported; audited as
  a read. Line (e) is the starter backlog entry's `admitted` state (its `admit` ledger Event),
  not a running item state, so it stays true after the merge. Add the operation to
  `spec/openapi.json` and its role row to `spec/PERMISSIONS.md`. It reads the verified repository
  binding of point 2 and asks the router for check (b); it never reads the key. Line (c) uses
  SY-DEC-031's capacity state and resolves only over credentials the reader may see: shared
  ones and the reader's own personal ones (before admission the reader is the one it
  concerns); after admission, for a reader who is not the starter item's bound principal, it
  reads shared credentials alone and is
  `done: null`, with a `detail` that names no personal credential, when none is usable; a
  test reads the checklist as another viewer while the bound principal's personal credential
  is set, unset and out of capacity, and gets the same answer each time. It depends on
  SY-DEC-028's `sy-two-party-audit` (its read entry carries `actor` and `on_behalf_of`); the
  per-reader personal step lands with `sy-credential-precedence`. Open: the exact `detail` text and the `item_run`
  field that says merged; how one repository is chosen when several are connected (proposed:
  the newest).
- **sy-onboard-github-app-manifest:** amend its spec to point 2: the four API operations
  (`startGithubAppManifest`, `convertGithubAppManifest`, `startGithubInstallation`,
  `bindGithubRepository`) in `spec/openapi.json` and `spec/PERMISSIONS.md`, each taken only from an
  owner's or admin's signed-in session (#183's cookie with its CSRF header, or its `sys_`
  bearer; an operator token 403 `session_required`, a member 403 `role`, a project-scoped
  session 403 `project_scope`), audited in the same transaction as its effect, a conversion or
  binding consuming its single-use, purpose-bound `state` (a repeat refused `state_used`); the
  console routes GitHub redirects to, served with `Referrer-Policy: no-referrer`, clearing
  `code`, `installation_id` and `state` from the address bar and posting them to the
  operation; the conversion made by `convertGithubAppManifest` in its request through the
  `convert_manifest` port method and `AppCredentials` (`code`, `pem` and `webhook_secret` out
  of `repr` and logs), only while the slot is empty (`app_exists`), stored only when `GET /app`
  as the new App names `kernel.github.manifestOwner` (`owner_mismatch` otherwise); the code
  never written to a database row, Secret, ConfigMap, Temporal payload, log line or audit
  entry and never returned, the key and webhook secret never returned (tests: a conversion
  with a bad, reused, other-purpose or other-session `state` makes no GitHub call; the code
  appears in no table, Secret, ConfigMap, log or response after a conversion; no operation's
  answer carries the key or webhook secret); the fragment's two new operations in
  `OPERATIONS` (the conversion and `GET /app`) and the fake; the kind `github/app` in
  `sortyard.secrets.slots.KINDS` (files `APP_ID`, `PRIVATE_KEY`, `WEBHOOK_SECRET`, name
  `default`), written only by the conversion, refused by `setCredential` and excluded from
  model-kind lists (`credentials` of a template, capacity, Settings › API keys and
  Subscriptions); the router reading the store as well as `kernel.github.apps`, the file
  winning on a tie, pinning the App owner's account id on first read and refusing a key whose
  App is not owned by `kernel.github.manifestOwner`; the chart's manifest mode (kernel starts
  with no App; requires the same-cluster kubernetes store and `kernel.github.manifestOwner`,
  the render failing without either; the kept key Secret added to the API's model-kind rule;
  the candidate and binding ConfigMaps, the API `get`/`patch` and the kernel `get` on the
  candidate, the kernel `get`/`patch` and the API `get` on the binding); the manifest's
  `public: false`; the candidate carrying the repository from the installation `state`, the
  `installation_id`, the authorizing principal and the binding request's audit entry id; the
  router verifying it only when that principal is an owner or admin member of the credential
  workspace and the audit entry matches (`no_authorizing_principal` otherwise), and only on
  GitHub's answers to the stored key (the App's `id` and pinned owner account id from
  `GET /app`, the repository's installation the candidate's `installation_id` for that App on
  that `account.id`, a token for it granted); the verdict, with its authorizing principal and
  the App id and public-key fingerprint, written only by the kernel to the binding ConfigMap,
  recomputed on every read and unverified on any difference (never the Secret's generation
  label); no installer identity or authority claimed. All four operations are answered only for the credential workspace, write their audit
  entry and ledger Event in one transaction after the Kubernetes write, and the conversion's
  Secret write is conditional on the empty slot's `resourceVersion` (`app_exists` to the
  loser of a race); every generic credential operation refuses `github/app` 403
  `reserved_kind`; the request log redacts both redirect routes' queries and the conversion's
  `GitHubError` names its path without the code (tests: a failed and a successful conversion
  leave the code in no log line). It depends on sy-secret-store (merged, #127), the session of
  #183 (merged), and SY-DEC-028's `sy-principals-acting-identities` (the memberships the
  provenance check reads) and `sy-two-party-audit` (`actor` and `on_behalf_of`). Open:
  evidence of the admin's authorization the kernel can check without trusting the API (the
  candidate and audit entry are the API's word); failure recovery and replay when the
  conversion succeeds at GitHub but the Secret write, or the audit entry after it, fails (the
  App exists on GitHub and the code is spent); the registration endpoint (a user's or an
  organization's new-App page) chosen from `kernel.github.manifestOwner`; the manifest's permission list, the console routes,
  the `state`s' storage and lifetime, when the router re-reads the store (watch or poll), how
  the kernel's verdict is audited against the authorizing principal, whether a binding is
  re-checked when its authorizing principal later loses owner or admin, the error codes when
  the code is expired or the verification fails, the ConfigMaps' exact key names.
- **sy-onboard-connect-repo:** amend its spec: the connect step is the manifest conversion, the
  App's installation on the repository (GitHub's own install page, the link the console shows),
  and then check (b) of point 4; it is an owner's or admin's action, and it is the starter
  item's authorized start (the item's runs bind to that principal, SY-DEC-028 (3).4). It
  enables the first repository from the stored credential (the install on the repository, the
  binding); after the verdict, `startStarterItem` (an API operation in `spec/openapi.json` and
  `spec/PERMISSIONS.md`, answered only for the credential workspace; a separate request by the owner's or
  admin's session, 409 `not_verified` before the verdict, 409 `no_credential` when line (c)
  is not true for that principal) makes the starter backlog entry of point 3, names the
  starter lane in it and calls `admitBacklogEntry` on it in that request as that principal:
  that explicit call is the admission and carries the authorized start (no automatic
  admission pass exists); a refused admission leaves the entry `open` with the reason on the
  checklist, and the console offers the start again. Drop
  any wording about a hand-made App, a personal access token or an `--on-behalf-of` interim
  binding. It depends on sy-onboard-github-app-manifest and sy-onboard-first-item, on the
  session and first-owner claim of #183 (merged), and on SY-DEC-028's
  `sy-principals-acting-identities` (principals and memberships), `sy-credential-precedence`
  (the run binding stored on the starter item's runs) and `sy-two-party-audit` (the binding,
  probe and admission audited with `actor` and `on_behalf_of`). Open: the request sequencing
  (how the console learns the verdict before offering the start, and what it shows when the
  verdict is a refusal); how credential readiness is judged for the start when the principal's
  credential is personal and out of capacity;  how the connected repository's declaration
  in the starter lane reaches both the API and the kernel, which today load Helm-managed lane
  files from a read-only ConfigMap mount at start (options to weigh: the console asking the
  user to run `helm upgrade` with the repository added, which counts against the bar; a lane
  source the processes re-read from the store or database; a starter lane that admits any
  repository with a verified `github/app` binding), and whether either process needs a
  restart to see it; the project the starter entry is made in; the repository's base branch
  and risk-tier defaults; how a repository with branch protection that requires a review is
  handled.
- **sy-onboard-first-item:** amend its spec to point 3: the item adds `SORTYARD.md` and
  changes nothing else; its checks are the repository's own; it is admitted from a backlog
  entry (SY-DEC-021) at the lowest risk tier; the starter lane's provider templates name
  their credential kinds (SY-DEC-031), so it runs on the stored subscription or key with no
  lane secret. Drop the dependency on a worker config that references one model slot. Its
  runs bind to the principal whose `admitBacklogEntry` admitted it, so it depends on
  SY-DEC-028's `sy-principals-acting-identities` (run binding) and, for its credential
  resolution by that principal, `sy-credential-precedence`. Open:
  the file's text, the item id scheme, what happens if `SORTYARD.md` already exists
  (proposed: the entry is not made and the checklist's line says why). The supported CI
  conditions: the repository's checks either run on a Markdown change and pass, or are
  path-filtered so they do not run; with no check run at all on the head the lane's automatic
  discovery (`src/sortyard/lane/github.py`) leaves the item pending, so the spec says either
  to declare the check names or to require one always-running check. The fresh goldfish
  repository's setup (default branch, a trivial always-running check, branch protection) is
  also listed there and in sy-onboard-goldfish; it has no App installed and no binding, since
  creating and installing the App is part of the timed path.
- **sy-console-onboarding:** amend its spec: it renders the onboarding read and starts the
  manifest flow (a form post to GitHub with the `state` from `startGithubAppManifest`, shown
  to an owner's or admin's session only) and the install step, serves the two redirect routes
  of point 2 (no referrer, `code`, `installation_id` and `state` cleared from the address bar
  and posted at once to the API, never kept in browser storage), holds no onboarding state, and handles `done: null` as "cannot tell"; line (c) links to Settings › Subscriptions
  (SY-DEC-033) and Settings › API keys. It also shows the state before any App (manifest
  mode) and a binding pending until the router's verification mark is set. It depends on
  sy-onboard-status-api, sy-onboard-github-app-manifest and sy-onboard-connect-repo, on #183's
  sign-in (the owner or admin it shows the flow to is a signed-in session, the first owner on
  a fresh install), and on SY-DEC-023's A2UI views for rendering. Open: the layout, the polling interval.
- **sy-onboard-quickstart-doc:** amend its spec: one page, written to point 1's four steps and
  stating the 15-minute bar as provisional until sy-onboard-goldfish; it links
  `docs/install.md` and does not repeat it; it starts from an install with no App (manifest
  mode, the `helm install` line setting `kernel.github.manifest` and the reader's own account
  as `kernel.github.manifestOwner`) and includes the first owner's sign-in (`sortyard-api --declare-owner` and the claim code, #183,
  through an MFA-asserting identity provider). Open: whether to say
  to pre-pull images (the clock still includes them); which provider the page leads with; how
  the replica exercises manifest mode (its values supply a preconfigured fake App today,
  `replica/values.yaml`).
- **sy-onboard-goldfish:** amend its spec to point 5: the run follows only the public docs,
  records per-step time, total continuous wall time from `helm install` returning to the merge
  and which of met, missed or not reached it is, and friction, and writes
  `docs/goldfish/onboarding.md`; it starts with no App and no binding (manifest mode, the App
  created and installed inside the timed path); it is the last of the seven and depends on all the others
  merged. Its finding states the measured figure, and the bar is replaced by it in a
  follow-on record. Open: which agent and model, the cluster to use, the fresh test
  repository's setup (CI conditions of sy-onboard-first-item), the identity provider the
  first-owner sign-in uses on a fresh install.

<a id="sy-dec-039"></a>

## SY-DEC-039 — Items, backlog entries and Tasks: one model per write (2026-12-06)

- **Context:** SY-TRACKER-MODEL-RULE (backlog entry `sy-tracker-model-rule`; SY-DEC-036
  keep/harden item 7). Three models of "a piece of work" stand in the repository at once: the
  kernel item (`sortyard.item`, `item_spec`, `item_run`, `item_link`; migrations 0003–0004),
  the backlog entry (`sortyard.backlog_entry`, SY-DEC-021) and the Phase-1 Task
  (`spec/task.schema.json`, DESIGN.md §3.3, the `/tasks` operations). SY-DEC-021 already kept
  the entry apart from the Task; nothing said how all three relate, so a caller could not tell
  which one a write belongs to, and the routed Task operations read as live work tracking that
  the kernel never reads.
  Drafted as SY-DEC-037 (PR #178); main has since taken SY-DEC-037 and SY-DEC-038, so this
  record is SY-DEC-039, and its claims were re-checked against main at that merge.
- **Decision — the rule:**
  1. **A backlog entry is work not yet admitted.** It is ranked, edited and dropped in
     `sortyard.backlog_entry` and nowhere else. Its writes: `createBacklogEntry`,
     `updateBacklogEntry`, `rankBacklogEntry`, `dropBacklogEntry` and `admitBacklogEntry`.
     Two of them take an open entry out of the ranked backlog, and they are not the same
     end: `dropBacklogEntry` marks it `dropped` with its reason and creates no item — the
     work is not done at all, and a dropped entry is never admitted afterwards
     (`admitBacklogEntry` refuses it); `admitBacklogEntry` marks it `admitted` and the work
     goes on as an item (point 2). Once dropped or admitted an entry is neither edited,
     ranked nor dropped again.
  2. **An entry becomes an item when, and only when, it is admitted — and creating the item
     is not the same write as admitting the entry.** `admitBacklogEntry` builds the admission
     from the entry (`sortyard.kernel.admission`) and either writes the item under the entry's
     own id or, when an item of that id was already admitted, reuses it under the ordinary
     admission check (`sortyard.kernel.admission`): an item of that id that ended without
     merging (withdrawn, or another terminal state that is not merged) is refused; one with
     different content is refused; an item with the same content is reused, a merged one
     included. Either way the entry is marked `admitted` and from then on orders nothing and
     holds no state of the item. An entry already `admitted` is not admitted again: a retried
     `admitBacklogEntry` answers the item it recorded, without running that check again
     (`sortyard.api.handlers`).
     `admitItem` writes an item with no entry, and may write one under the id of an entry
     that is still open: that creates the item and leaves the entry `open` — the entry is
     admitted only by a later `admitBacklogEntry`, which reuses the item
     (`tests/test_api_backlog.py`, an entry whose item was admitted already). So an item
     exists only by admission, and an entry stops being backlog work only by
     `admitBacklogEntry` (as work done) or `dropBacklogEntry` (as work not done). There is no
     write that turns an item back into an entry.
  3. **An item is admitted work, and each part of it has one writer.**
     - *Its spec* (`item_spec`: lane, repository, base, needs, outcome and acceptance) is
       written once, by admission, with the item row; nothing changes it afterwards — the
       table refuses every update and delete (migration 0004), and no request, transition or
       adapter writes it. A different spec is a new item under a new id (or one admitted
       with `replaces`).
     - *Its state and its runs' lifecycle* belong to the item workflow alone. Every state
       change, and every `item_run` row opened or closed, is one
       `sortyard.record_item_transition` call from the workflow (`sortyard.kernel.item`); a
       direct write of an item's state columns is refused. From outside, they are changed
       only by a request (`requestItemChange`), which the workflow answers as a decision.
     - *The detail of an open run* (`item_run.detail`, what a stay has observed so far) is
       written by the transition that opens or moves the stay and, between transitions, by
       the stay's own adapter: the merge adapter counts its refusals into the open merging
       stay through `sortyard.count_in_stay` (migration 0015; `sortyard.lane.runtime`). That
       update touches only the open row's detail — it opens, closes or moves no run and
       changes no state — and it is the one write to an item's runs outside a transition.
     Its order is its
     `blocked_by` links (`item_link`), never a rank. The links are not workflow-owned state:
     admission writes them — a new item's own links, and, when it is admitted with
     `replaces`, the `blocked_by` links of existing items that waited on the replaced item,
     which are moved to wait on the new one (`sortyard.kernel.admission`). That rewrite is the
     one change admission makes to an item it does not create; it moves no state and starts
     no run.
  4. **A Task is not a stored object.** Inside an item's run, "the task" is the item's spec
     (`item_spec`: the outcome and the needs the lane checks; `TaskNeeds` in
     `sortyard.kernel.preflight`) as handed to each work stay. Each stay is an `item_run` row,
     opened and closed by the workflow's transitions, so a Task has no state, no claim, no
     lease and no write of its own. The Phase-1 Task model — its state machine, claim, execution binding,
     Chain, StageRun and DecisionLog — belongs to the conductor the kernel replaced
     (SY-DEC-027 removed that conductor).
- **Surfaces the rule retires** (routed today unless marked design, and read by nothing in
  the kernel, the worker or the lane; their removal from `spec/openapi.json`,
  `sortyard.api.permissions.OPERATIONS`, `handlers.py` and the README is its own follow-up
  item, and until it lands they are retired surface, not a second work store). The console
  has no page of its own on them, but a saved view can bind to the read ones — `listTasks`,
  `getTask`, `listTaskDecisionLog`, `listDecisionLog`, `getDecisionLogEntry` and
  `getStageRunContextPacket` are in the console's bindable reads
  (`console/src/views/get-operations.json`), and the view page fetches a binding when it
  renders (`console/src/views/ViewPage.tsx`). The follow-up therefore also removes them from
  that list, and a saved view that still binds to one of them is not migrated: it keeps
  rendering, and that binding answers as a failed read (the route is gone), shown in the
  view like any other failed binding, until its author rebinds it to the item reads
  (`listItems`, `getItem`, `getItemTimeline`, `listItemRuns`, `getProjectQueue`). Until the
  follow-up lands such a binding reads the retired store, which the kernel never writes:
  - the Task operations: `listTasks`, `createTask`, `getTask`, `updateTask`,
    `markTaskReady`, `claimTask`, `advanceTask`, `handBackTask`, `blockTask`, `unblockTask`,
    `cancelTask`, `requeueTask`, `listTaskDecisionLog`, and the design-marked
    `resequenceTask`;
  - the DecisionLog reads `listDecisionLog` and `getDecisionLogEntry`: only `claimTask` and
    `handBackTask` write DecisionLog entries, so they retire with them (an item's decisions are
    in its timeline and the ledger);
  - the StageRun operations of a Task's Chain, `getStageRunContextPacket` and
    `submitStageRunResult`, with the design-marked Chain, StageRun and ExecutionBinding
    operations: a worker's brief and result reach the kernel through the item's run, not a
    StageRun;
  - the `build-worker` agent role and the `stage_run_id` field of
    `issueServiceAccountToken`: the role is confined to one existing StageRun, and its only
    work operations are the two StageRun operations above (beyond them it may call only
    `getSession`, which every role may call to read its own token), so it has nothing to do
    once they go. Until the
    follow-up lands, issuing a `build-worker` token stays as it is (it still needs an
    existing StageRun, which nothing in the kernel creates); the follow-up removes the role
    from `AGENT_ROLES` and the field from the request, and `issueServiceAccountToken` keeps
    its name and its other roles. Nothing in the kernel, the lane or the worker issues or
    presents a token of this role;
  - `instructIntegrator`: it takes a `task_id` and `chain_id`, and lands only a stored Task
    in `merging` state on its current Chain, so it cannot serve an item — an item is landed
    by its own workflow's merge stay, in its lane. It is retired with the Task operations,
    not kept as a legacy exception, and has no item replacement route; the Integrator
    object (`spec/integrator.schema.json`) is not removed by this rule;
  - `getPickupPreview` (design-marked, never routed): it is retired, not redefined around
    items. What it promised is a simulation of the conductor's next claims, with Task ids,
    DecisionLog inputs and ExecutionBinding state; the kernel has no claim to simulate — an
    item is dispatched by its lane's scheduler when its `blocked_by` links are clear and a
    slot is free. The order work runs in is read from `getProjectQueue` (link order, with
    each item's state, reason and ended blockers), and why one item waits from its timeline;
    no new preview route is added by this rule;
  - the `create_and_claim` refusal on service-account tokens and the `conductor` agent
    role's claim rights, which guard only `claimTask`; the follow-up removes them with it.
- **Surfaces the rule renames:** none. The item, backlog and admission operations keep their
  names; the kernel's use of "task" for an item's spec and needs (`TaskNeeds`,
  `Lane.needs_for`) is the meaning point 4 gives the word, and stays.
- **Kept, not touched by the rule:** `spec/task.schema.json` and the §3 `task` table stay
  until the follow-up removes the operations that read and write them; Decisions, lanes,
  policies, alerts and the Integrator object are outside this rule (its Task-bound
  instruction is not — it retires above).
- **Amends:** DESIGN.md §3.3's Task and Chain/Run objects (the new §3.3b states the rule
  there); SY-DEC-021 point 1, whose "not the Phase-1 Task" this record generalises.
- **To reverse:** a later record that gives the Task a stored lifecycle again must say which
  of the three models then owns an admitted piece of work's state; two writers of it is the
  defect this record removes.

## SY-DEC-040 — The job is the primitive: event-driven lifecycle, state machines and job graphs as adopted definitions (2026-12-06)

Owner intents I112 (the job model and user-configurable state machines and job graphs), I116
(dependency and blocker planning as an upfront, per-project stage) and I117 (this record is the
owner's, and only he amends it: "hopefully they won't get obliterated like the last revision we
tried to make"). Drafted as "SY-DEC-038" in meta-harness `company/SORTYARD-JOB-MODEL.md`; main
had taken SY-DEC-038 and SY-DEC-039 by its merge, so it is SY-DEC-040. A later design pass adds
workflow-level preventions for agent-only failure modes to it, as an amendment.

### Context

The owner (I112): "I am not a fan of this design. I tried to get a Fable 5.2 subagent on the
design making the primordial component of the system a job with an event driven lifecycle and
user configurable state machines as well as a job graph topology. I was worried I was
reinventing airflow or temporal for a moment but we need to be able to define these workflows
and job topologies across or customized for specific projects".

He clarified the same day: "I mean the toml files are probably fine but it just needs to be in
a database to be user configurable". So the format is not the complaint. Where the table
lives, and who may change it, is. That sets the first slice (section 5): today's tables, in
Postgres, per workspace or project, edited through the API and the console, versioned, with
running items pinned. The image's table becomes the default only.

What the code does today, and what is wrong with it:

- There is one kind of work, the item, with one state table (`kernel/item_states.toml`, version
  8) read from the image (`states.shipped()`). A table change is a release, and every project
  gets the same table. The only per-lane variation is a Python function
  (`states.with_checking_limit`).
- The table is not the whole machine. `kernel/item.py` holds rules keyed on state names,
  outcome names and table versions: the no-progress stop (`PROGRESS`, `worked`, `unchanged`,
  lines 307 and 656 to 668), the full-review and verify-round judgement (`_verified`), the fix
  history in the brief (`ROUNDS`, `KEPT`, `SAID`), the status probe at the checking limit, the
  slot handed back by a person-owned state, and which questions the table may answer itself.
  Each is gated by `table.version > N`, because a running item replays on the code as well as
  on its table.
- An item keeps the table it started on and can never leave it. A fix to the table does not
  reach the items already caught in the fault it fixes, and the old branches in `item.py` can
  never be deleted while one such item is alive.
- Composition is one relation, `blocked_by` (`sortyard.item_link`), read by the scheduler's
  query. Nothing is delivered across it: a queued item finds out by being asked again, and an
  item whose blocker was withdrawn stays queued with no limit.

What is already right and is kept: one generic workflow interprets data; the workflow already
moves only on a signal or a timer; every state has an owner, a limit, a default and a reason,
checked at load; Temporal sits behind `sortyard.engine` and nothing else imports it.

### How this fits SY-DEC-036

SY-DEC-036 (adopted 2026-12-04, intents I108 to I110) stands. This record is the design of its
item 14 for the kernel, and it amends four of its sentences.

- **Item 14, the definition registry, is where this lands.** The registry's first definition
  kinds are the three below (job type, graph, decision policy). Roles, context recipes and
  archetypes follow as SY-DEC-036 says.
- **The cut "workflow authoring for arbitrary processes, competing with Temporal or Airflow"
  stands, and this record says where the line is.** A definition arranges work that Sortyard's
  owners already know how to do. It holds no code, no expressions and no new side effects. A
  new kind of side effect is a new owner adapter, which is Python and a release.
- **The cut "a state machine for customer workflows at any level" is narrowed.** What stays cut
  is the claim that Sortyard runs any process. What I112 puts in is that a workspace or a
  project defines its own machines and graphs over the owner catalogue. SY-DEC-036 made
  generalization wait for "a second workflow family"; I112 replaces that condition: one family
  customized per project is reason enough.
- **The cron cut stands.** A graph trigger fires on a job's state, never on a clock. Recurrence
  stays outside the product and enters through the API.
- **API rule 6 ("running work pins the version of every definition it runs under") is kept and
  completed.** A job pins its version, and may change it only by an explicit, audited
  migration (below). Pinning without a way out is the weakness the owner named.
- **Sequence.** The first slice below is Phase D's registry for the state table and the
  decision policy, taken out of Phase D and placed directly after Phase A, ahead of the
  platform gate. Reason: the owner asked for it by name on 2026-12-05, and the gate (I109) is
  a clean 24 hours on the delivery state machine, whose faults today can only be corrected by a
  release. The rest of Phase D (roles, context recipes, archetypes, pinning for those) stays
  where it is, gated. **This is the one point in this record that changes how an owner rule is
  applied; it needs his word.**

**Applied to SY-DEC-036 in place** (#173 merged before this record; wording only, the plan is
unchanged, each change marked there "amended by SY-DEC-040"): item 14 names the job type, graph
and decision policy as the registry's first kinds and says a job pins the version it runs under
and changes it only by an audited migration; the two cuts that contradicted I112 ("a state
machine for customer workflows at any level" and "workflow authoring for arbitrary processes")
now say that user-configurable state machines and job graphs, per workspace and project, stored
as versioned definitions in Postgres, are in scope, that a definition holds no code and no
expressions, and that Sortyard still does not rebuild Temporal; API rule 6 adds "and changes
version only by an audited migration". MILESTONES.md Phase D moves
`sy-definitions-registry-store`, `sy-definitions-registry-api` and `sy-definitions-pinning`
into the first slice below, for the state table and the decision policy; Phase D keeps the same
three steps for roles, context recipes and archetypes, and "lane capability files become
registry definitions" stays there.

**The sequence point above is decided:** the owner asked for the slice by name (I112's
clarification, 2026-12-05: "the toml files are probably fine but it just needs to be in a
database to be user configurable"), and on 2026-12-06 asked for more of the same ("i am not
crazy about all this hard coded crap"); see "Amended 2026-12-06" at the end of this record.

### 1. The job

**A job is one unit of owned work with a durable lifecycle.** It has an id, a workspace and a
project, a type (a pinned definition version), inputs fixed at admission, a current state, the
data of its current stay, and edges to other jobs. It moves only when an event arrives.

The word collides with the Kubernetes Job an executor launches. From here a *job* is this
primitive; the other is a *worker pod*. `lane/jobs.py` is renamed when the legacy path is
removed, not before.

**Events.** One envelope: `{id, job, kind, name, stay, source, at, data}`. `source` is an
acting identity (SY-DEC-028). `stay` is the number of the stay the event answers, so a late
report from an earlier stay is dropped. An event id is applied once.

| Kind | Meaning | Who emits it |
|---|---|---|
| `outcome` | the state's owner reports a result | agents (through the worker pod's sealed result), the CI adapter, the merge adapter, the scheduler, the capability checker |
| `timer` | the stay's limit passed | the engine |
| `request` | someone asks for a decision answer | people and API clients, the concierge included |
| `edge` | a job this one has an edge to changed state | the other job's workflow |
| `migrate` | move to another definition version | an operator, through the API |

All but `timer` arrive through one API operation, `POST /jobs/{id}/events`, which authorizes
the source and signals the workflow. This is today's `send_outcome` and `send_request` (one
`INPUT_SIGNAL` with two kinds) given one envelope and two more kinds. An event never writes
state: the job's definition decides what it does with it (SY-DEC-036 rule 3).

**On Temporal.**

| Sortyard | Temporal | Note |
|---|---|---|
| job | one workflow execution, id `job:<len>:<workspace>:<id>` | as today |
| the interpreter | one generic workflow function | as today |
| event | signal, kept by the server until read | as today |
| limit | timer | as today |
| owner call, record, edge delivery | activities, retried and recorded | edge delivery is new |
| a long-lived job, and a migration | continue-as-new, carrying the job record | new: `Context.continue_as` in `sortyard.engine` |
| a job that spawns jobs | **not** child workflows | see below |

The interpreter's working state becomes one explicit JSON value, the *job record* (state, stay
number, entry data, kept data, retry counts, the progress memory, pending requests). Today it
is a dozen local variables of `item_workflow`. Made explicit, it can be carried across
continue-as-new. That bounds history: Temporal ends an execution at about 51,200 history
events (from general knowledge, not verified here), and item #178 ran 1,525 rounds in one
execution. It is also what makes migration possible.

**No Temporal child workflows.** A spawned job is admitted through the same admission as any
other and linked by an edge row. A child workflow would skip admission (spec check, lane,
slots), tie its history and cancellation to its parent's execution, break when the parent
continues-as-new on a new version, and only ever give a tree. Edges must be a graph, across
projects, and readable from Postgres by the tracker.

**What Temporal gives, and Sortyard does not rebuild:** durable execution and replay, timers,
signal buffering and ordering, activity retry and timeouts, task queues, the history store,
the visibility UI.

**What Sortyard adds:**

- the definition language and a validator that refuses a machine that can stall. Temporal will
  happily run a workflow that waits for ever;
- the owner catalogue: the adapters that build, check, review, merge, probe, schedule and ask
  a person;
- admission, lanes, slots and capability preflight;
- decisions, escalation, and who answered;
- the ledger and the tracker projection;
- edges between jobs, stored, validated and delivered;
- the registry: scopes, inheritance, versions, migration.

Sortyard adds no scheduler loop, no timer wheel, no retry machinery, no queue and no
general-purpose workflow language.

**Why not the others, and what is taken.**

| System | Why it is not this | Taken from it |
|---|---|---|
| Airflow | A DAG is a batch run on a schedule: acyclic, short, no identity between runs. A job is a long-lived thing people query, it waits days on a person, and its core is a cycle (fix, check, review). | The graph as declared data per project; fan-in rules (`all`, `any`); acyclicity, applied to the job graph only. |
| Argo Workflows | A run of pods; state lives in a cluster object; a person's decision is a bare suspend; nothing checks that a step has an exit. | Shared templates referenced by name and version from a project; work running as Kubernetes Jobs, which Sortyard already does. |
| Step Functions | The nearest: a JSON machine with waits, declared retries and a callback token. But a machine is a closed execution with no edges to others, no owners, no check that every wait is bounded, and it is a hosted service. | Retry and catch declared on the state; the callback pattern (the `outcome` event); choice rules as data, here a closed set of guards. |
| Temporal | It is the layer underneath. It runs code; it has no opinion on what a unit of delivery work is. | Everything in the table above. |

### 2. Definitions

**Three kinds:** a *job type* (a state machine), a *graph* (a topology, section 3), and a
*decision policy* (today's `decision_policy.toml`, unchanged in form).

**Format.** Today's TOML state table, kept. The registry stores the text as adopted and the
checked record (today's `to_record`). It arrives in two steps:

- **Step one (the first slice): the format exactly as it is.** The same keys, the same loader,
  the same workflow (`item.py`). Only where the table comes from changes.
- **Step two: a few keys are added** so that the rules now in Python can be written in the
  table. Nothing existing changes meaning. The example below shows them; everything not
  commented is today's format.

One field changes its reading in step one. The table's `version` is what `item.py` gates its
rules on (`table.version > 7`), so it is the *rules level* the table is written for, not a
count of edits. A stored definition states the level (8 today) and the registry numbers its
own versions separately. Step two calls the field `schema`.

A job type in step two is today's table plus a header and the added keys:

```toml
kind = "job-type"
name = "change"
schema = 1                                # the language level, not the content version
extends = "sortyard/change@1"             # optional: one parent, at a fixed version

[inputs]                                  # what admission requires of a job of this type
risk-tier = { one-of = ["low", "medium", "high"], default = "medium" }
repository = "repository"

[keep]                                    # data the job keeps across stays
recorded = "review-record"

[states.checking]
owner = "ci-adapter"
limit = { for = "10m", probe = true }     # at the limit the owner is asked once before the default
default = { retry = 1, then = "decision", action = "rerun-checks" }
reason = "checks-running"
next = { green = "reviewing", red = "fixing", dependency-unavailable = "waiting" }

[states.fixing]
owner = "executor"
with = { history = { of = ["building", "fixing"], keep = 20 } }   # what the owner is handed
limit = { by = "risk-tier", low = "30m", medium = "1h", high = "2h" }
default = { to = "decision", action = "narrow-or-split" }
reason = "fix-in-progress"
next = { fixed = "checking", no-change = "checking", capacity = "waiting", unrunnable = "decision", stuck = { to = "decision", ask = "person" } }

[states.fixing.progress]                  # the no-progress rule, as data
new = ["head", "finding"]                 # entering again with the same values is no progress
spent = { outcome = "no-change", by = ["head"] }   # a stay that ended no-change spends its head
otherwise = { to = "decision", cause = "no-progress", ask = "person" }

[states.reviewing.progress]
new = ["head"]
otherwise = { to = "decision", cause = "no-progress", ask = "person" }

[states.escalated]
owner = "person"
slot = "release"                          # the lane slot is given back on entry
```

`progress` is the whole of today's no-progress rule. The interpreter keeps, per state, the
value tuples the job entered with and the values a named outcome spent. Both are cleared by
any decision, which is what "since its last decision" means in SY-DEC-034. `ask = "person"`
says the table and the policy may not answer this question; it replaces the three places
`item.py` hard-codes that for `stuck`, `rounds` and `no-progress`.

**What is data and what is code.**

- *Data, in the definition:* states, transitions, limits, defaults, retries, progress guards,
  which questions go to a person, slot holding, what is kept across stays, what an owner is
  handed, edges and how failure crosses them.
- *Code, the interpreter:* the generic semantics only. It names no state, outcome or owner. A
  test holds that: the shipped definition with every name replaced by a random one behaves the
  same.
- *Code, the owners:* how work is done and how its result is read. Each owner publishes a
  manifest: the outcomes it can report, the data keys each carries, the `with` settings it
  takes. Owners are entry points (`sortyard.owners`), as auth providers are.
- *No expression language.* Guards are a closed set: `progress`, `retry`, `ask`, `probe`,
  `limit.by`, and the edge conditions of section 3. A new guard is a new `schema` level, which
  is code. That is the line against arbitrary workflow authoring.

Where each Python rule of today goes:

| Rule in `item.py` today | Becomes |
|---|---|
| no-progress stop (version 8) | `progress` on the state |
| `stuck`, the round budget and no-progress never answered by the table (version 2, 7, 8) | `ask = "person"` on the transition |
| status probe at the checking limit (version 5) | `limit.probe = true` |
| fix history in the brief (version 7) | `with.history` on the state |
| a person-owned state gives its slot back, and work resumes through the queue (version 3) | `slot = "release"`; the interpreter sends any job without a slot through its queue state |
| full review, then verify rounds; which new findings block (SY-DEC-024, `_verified`) | the reviewer owner judges and reports `approved` or `findings`; the record rides in `[keep]`; the blocking kinds are `with = { blocking = ["security", "data-loss"] }`. The judging stays in Sortyard's code, not the agent's (SY-DEC-036 rule 8) |
| the checking limit per lane (`with_checking_limit`) | a project definition that extends the shared one and sets the limit |
| which state clears a `blocked_by` link (`merged_states`) | the edge's `on` (section 3) |

**Where definitions live.** In the registry, in Postgres, in three scopes:

- `sortyard/…`, the library. It ships in the image as files and is adopted into the registry
  at install and upgrade. Read-only to users.
- the workspace;
- the project.

A project's job type `change` resolves project first, then workspace, then library. A
definition may `extend` one parent at a fixed version; a floating parent would let a library
upgrade change a project's machine unasked. The child's states merge over the parent's field
by field, it may add states and transitions, and it removes one with `remove`. The result is
validated whole, and the registry stores the resolved result, so a job pins one self-contained
record. When a parent gains a version the registry reports which children are behind; moving
is a new child version.

**Validation, at adoption.** A definition that fails gets no version. Today's loader rules
stay: every non-terminal state has an owner, a limit, a default and a reason; no state named
blocked; every state has an exit and a path to an end; every state is reachable; a decision
cannot lead to a decision. Added:

- every owner is in the catalogue, every outcome in `next` is one that owner can report, and
  every outcome it can report is handled. Today an unhandled outcome waits out the limit
  silently;
- every key a guard reads is carried by an outcome that leads to that state;
- **every cycle made only of work states contains a state with a `progress` guard.** Version 7
  of the item table fails this rule (fixing, checking, reviewing with no guard), which is the
  loop that ran 1,525 rounds. The version 8 behaviour passes; checked by hand, to be proved by
  the first build entry;
- a definition that `extends` resolves, and a version that accepts migrations maps every state
  of the versions it accepts.

**Versions and running jobs.** Each adoption is an immutable version, numbered per scope and
name, written through the API with its audit entry (SY-DEC-036 rules 4 and 6). A job pins the
resolved record at admission. When a definition changes:

- **new jobs** take the new version;
- **running jobs stay**, unless the adoption says `migrate = true` or an operator sends a
  `migrate` event to one job or to every job on named versions;
- a migrating job moves **when its current stay ends**, never mid-stay, by continue-as-new
  with its job record and the new definition. The new version declares
  `[migrate.from.<n>] states = { old = "new" }` for any state it renamed or removed; kept data
  is carried by name. The move is one ledger event with both versions and who asked.

Because the business rules are in the pinned record, a new rule changes no interpreter code,
so nothing replays differently. Interpreter changes are gated on `schema`, and a level is
deleted when no running job declares it, which the registry can answer.

### 3. The job graph

**Edges are rows** (`sortyard.job_edge`, replacing `item_link`), between two jobs of one
workspace, across projects if wanted. Two kinds, and the graph they form must be acyclic
(today's `LinkRefused`). State machines may cycle; the job graph may not.

- `after`: the target is not dispatched from its queue until the source reaches `on`, a state
  or a result of the source's type (`on = "merged"` is today's `blocked_by`). Several `after`
  edges are a fan-in; the target's type says `all` (the default) or `any`.
- `parent`: the source was spawned by the target and reports its end to it.

**Delivery.** When a job records a transition, its own workflow then runs one activity that
sends an `edge` event to each job with a matching edge. Temporal retries it, the event id
makes it idempotent, and the job does not end before it has run. No polling and no separate
outbox. A queued job that receives an `edge` event asks its scheduler again.

**A job spawning jobs** is two catalogue owners used as ordinary states, so fan-out and fan-in
obey the zero-stall rule like any other state:

```toml
[states.splitting]
owner = "spawner"
with = { type = "change", for-each = "parts", inputs = { spec = "part" } }
limit = "5m"
default = { to = "decision" }
next = { spawned = "joining" }

[states.joining]
owner = "children"
limit = "7d"
default = { to = "decision", action = "children-late" }
next = { all-done = "done", any-failed = "decision" }
```

The spawner admits each child through admission under an id derived from the parent's, so a
retry spawns nothing twice.

**Graph definitions** have the same scopes, inheritance and versions as job types:

```toml
kind = "graph"
name = "feature"

[nodes.design]
type = "design"
[nodes.build]
type = "change"
after = ["design"]
[nodes.docs]
type = "doc-change"
after = ["design"]
[nodes.release]
type = "release"
after = { all = ["build", "docs"], otherwise = "withdraw" }

[[triggers]]                               # standing rules of the project
when = { type = "change", enters = "merged" }
admit = { type = "release-note", inputs = { change = "@job" } }
```

Instantiating a graph admits all its nodes and edges in one transaction, or none. There is no
graph workflow: a graph instance is a row that groups its jobs for the tracker. A project
adopts at most one graph as its standing topology; its triggers are read at the adopted
version when the event happens, since they concern jobs that do not exist yet. Triggers fire
on job states only.

**Failure and decisions across edges.** A job never writes another job's state. What crosses
an edge is an event, and the receiving job's own definition and policy decide.

- **`after`, the source ends without reaching `on`** (withdrawn, say). The edge's `otherwise`
  applies to the target: `decide` (the default: the target goes to its decision state with the
  cause `upstream`), `withdraw`, or `ignore` (dispatch anyway). Today such a target stays
  queued for ever; that hole closes. An item admitted with `replaces` still takes over the
  edges of the one it replaces.
- **`parent`, a child ends badly.** The parent's join state gets `any-failed` and goes where
  its definition says, normally a decision.
- **`parent`, the parent is withdrawn.** Each child gets an `edge` event and goes to its
  decision with the cause `parent-ended`; the shipped policy answers withdraw.
- **Escalation does not cross.** An escalated child is one waiting child. The parent's join
  state has its own limit, and that limit's default is what reaches the parent's decision.

### 4. Today's item as a job type, and the migration

**`sortyard/change@1`** is the version 8 table with the forms of section 2: the states,
limits, defaults and reasons unchanged; `progress` on fixing and reviewing; `ask = "person"`
on `stuck`; `probe` on checking; `with.history` on fixing; `slot = "release"` on escalated;
the review record in `[keep]`. The item's API, its rows and its ledger events do not change: a
job of type `change` is an item row.

**Migration, with delivery running throughout.** Before any of the steps below, the first
slice (section 5) has already moved the table into the registry under the existing workflow.
Then:

1. **Beside, not instead.** The new interpreter is a new workflow type (`sortyard.job`,
   `kernel/job.py`). `item.py` is frozen at rules level 8: no level 9. Running items
   are untouched.
2. **Proved equal before use.** The scenarios of `tests/test_item_workflow.py` at version 8,
   and the transition sequences of finished items read from the ledger, are run through the
   new interpreter on `sortyard/change@1` and must give the same states and causes.
3. **One project first.** Admission starts new items of the Sortyard project as jobs; every
   other project keeps the legacy workflow. Then the rest, project by project, by a project
   setting.
4. **Legacy items drain.** Every legacy state but the queue is bounded by its limit. A legacy
   item in the queue holds no work and no memory, so it is restarted as a job in place. When
   no legacy workflow is running, `item.py`, the shipped table, `tests/old_tables.py` and the
   version files are deleted. That is the first time the version branches can go.
5. **Links become edges** when section 3 is built: each `item_link` row becomes an `after`
   edge with `on = "merged"`. The one deliberate change of behaviour is that an item queued
   behind a withdrawn one now gets a decision instead of waiting for ever.

**Today's loops and stalls, as configuration:**

| Seen | Expressed as |
|---|---|
| fix, check, verify on one head, 1,525 rounds (#178) | `progress` on fixing; and the validator refuses the table that allowed it |
| review answers `moved`, checking returns the same head (#170) | `progress` on reviewing |
| a fixer that cannot proceed | `stuck = { to = "decision", ask = "person" }` |
| a review never given, a merge that never happens | `default = { retry = N, then = "decision" }`, already data |
| the model account out of capacity | a need wait with `at_limit`, already data |
| an escalation nobody answers | the state's limit and a policy rule, already data |
| a lane whose CI needs 30 minutes | a project definition extending `sortyard/change` |
| a queued item whose blocker was withdrawn | the edge's `otherwise` |
| a fix to the table that does not reach the items in the fault | `migrate` |

### 5. The first slice

**Definitions in the database: user-editable, validated, versioned, with running items
pinned.** The slice ends with this true: an operator opens a project's state table in the
console, changes a limit or a transition, and saves; the project's next item runs under it,
with no release; items already running are untouched.

The slice changes no format and no workflow. `item.py` keeps interpreting, and an item already
carries its table as a record from its start, so pinning is what the kernel does today. What
changes is where admission gets the table (`states.shipped()` today) and who may write it.

Three consequences of keeping `item.py` are part of the slice, not left to be found:

- `item.py` keys some rules on the state names `checking`, `reviewing`, `fixing` and on the
  rules level. Until step two puts those rules in the table, the validator refuses a
  definition that drops one of those states, gives it another owner, or states a level other
  than the one the running code interprets. Everything else is the user's: limits, defaults,
  retries, transitions, reasons, added states.
- The owners a table names must exist. Today `register` checks the shipped table at worker
  start; a stored definition is checked against the same owner list when it is adopted.
- `merged_states(shipped())` is how the scheduler and the ledger know which state clears a
  `blocked_by` link. They read it from the blocker's own pinned table instead.

A stored definition in the slice is a whole table. `extends` (section 2) comes with step two;
until then a project's table starts as a copy of the default.

Each entry is one item. The first three are the entries of the same ids in
`projects/sortyard/tasks/plan.md`, narrowed to the state table and the decision policy.

**1. `sy-definitions-registry-store`** — state tables and decision policies as immutable
versions in Postgres, in workspace and project scope, with the image's files as the default.
- `tests/test_definitions_store.py`: adopting twice gives two versions, both readable as text
  and as record; an edit in place is refused; the adoption writes its audit entry and ledger
  event in the same transaction.
- A table the loader refuses, one that names an unknown owner, one at another rules level, or
  one that drops or re-owns `checking`, `reviewing` or `fixing` gets no version and leaves no
  row; the refusal names the state and the rule.
- A project's table resolves to the project's latest version, else the workspace's, else the
  image's; with nothing adopted the result is byte-for-byte the shipped file.

**2. `sy-definitions-registry-api`** — read, check and adopt through the API, with roles in
the permission matrix and the operations in the spec.
- `tests/test_definitions_api.py`: an operator adopts a table for a project and reads it back
  at each version, with who adopted it; a role without the permission is refused.
- A check-only request returns every broken rule and writes nothing.
- The image's default is readable through the API and cannot be written through it.
- Re-adopting an earlier version's text makes a new version with that content (the way back).

**3. `sy-definitions-pinning`** — admission resolves the item's project's table from the
registry and starts the item on it; the decision step resolves the project's policy.
- `tests/test_definitions_pinning.py`: two projects of one workspace, one with checking at 30
  minutes; an item admitted to each runs under its own, and each timeline names the
  definition scope and version.
- Adopting a new version changes the next admitted item only; an item in flight keeps its
  table through the adoption and through a worker restart.
- A lane's `check-limit` still applies on top, as today.
- An item blocked by an item of another project is released when that item reaches the
  merged state of its own table.
- Each recorded decision names the policy version that answered it.

**4. `sy-console-definitions`** — the console screen: a project's effective table and policy,
where each comes from (project, workspace or default), the version history, and an editor
that checks before it saves. Every action is one of entry 2's operations (SY-DEC-036 rule 1).
- On the drawn page: an operator changes building's limit for one project, sees the check
  pass, saves, and the page shows the new version and its author.
- A table with a state that has no exit shows the validator's message beside the editor and
  the save is refused.
- The page of a project with nothing adopted shows the default and says so.

**After the slice, in this order:**

1. Step two of the format, the new interpreter and admission by type (section 4, steps 1 to
   4). Its entries: `sy-job-definition-format` (the added keys, owner manifests, the cycle
   rule, `extends`, `sortyard/change@1`; proved by: version 8's behaviour loads, the same
   table without `progress` on fixing is refused naming the cycle);
   `sy-job-interpreter` (proved by: the version 8 scenarios of `tests/test_item_workflow.py`
   give the same states and causes, and still do with every name randomized);
   `sy-job-progress-and-review` (proved by: the #178 and #170 loops each stop at the first
   repeated round, from the table alone); `sy-job-admission-by-type` (proved by: an item
   admitted as a job goes to merged on the replica while a legacy item in flight finishes on
   `item.py`).
2. `migrate` and continue-as-new.
3. `job_edge`, edge delivery and `otherwise`.
4. The spawner and children owners.
5. Graph definitions and triggers.
6. Removal of the legacy workflow.

### Replaces, and how to reverse

- **Replaces:** the image-shipped table as the source of the machine; the version-gated rules
  in `item.py`; pin-for-life; `blocked_by` as the only relation. Amends SY-DEC-036 as listed.
  Supersedes the order of SY-DEC-034's rollout paragraph for jobs (a job's rules are in its
  record, not in versioned code).
- **How to reverse:** a dated amendment by the owner only (I117). No build entry, review or
  rewrite of another record narrows or cuts this one, as the 2026-12-04 rewrite of SY-DEC-036
  cut workflow authoring without an owner amendment. (Mechanically: until step 4 of the
  migration the legacy workflow is whole, and setting every project back to it runs new items
  as today; after step 4 reversal is a rebuild.)
- **Not verified in this design:** the Temporal history limit figure; that the ledger keeps
  enough of each transition's detail to rebuild event sequences for the equivalence test in
  migration step 2; that `spec/workflow.schema.json` (an ordered stage list, written before
  the kernel) has no remaining reader, which entry 3 must settle when it puts job types in the
  spec.

### Where the registry is stored

The registry is built on `sortyard.workflow`, the §3 Workflow definition table of migration
0001: rows keyed by (id, version), immutable, workspace-scoped. Nothing ever wrote or read it,
and its document was a pre-kernel stage list with no reader (the open question at the end of
section 5, settled here). Migration 0020 adds what the registry reads by (`kind`, `project_id`,
`number`) and refuses DELETE and TRUNCATE as well as UPDATE; `spec/workflow.schema.json` now
defines the document as one adopted version of a state table or a decision policy. There is
one registry: roles, context recipes and archetypes (still their own 0001 tables, unwired) move
into it with the rest of Phase D. The policy, prioritization-policy and sequencing-policy tables
are a different, older surface (the §3.5/§3.6 policy objects the API already serves) and are not
this registry.

### Amended 2026-12-06: the rules in code move into the table

The owner, on the first slice: "ugh, i am not crazy about all this hard coded crap :(". So
step two of the format (section 2: the rules now in `item.py` become keys a definition sets) is
not left until after the slice; it follows the slice's first three entries directly. The
decision policy is stored, scoped, resolved and pinned exactly as the state table is. Any rule
in `item.py` that decides an item's path becomes a table key, as `progress` does for the
no-progress rule; what still lives only in code afterwards is listed, with why it has to stay,
in the entry that lands it.

### Amended 2026-12-06: dependency planning is an upfront stage the project defines (I116)

The owner (I116): many failures came from worker Jobs missing something the agent needed;
"that dependency and blocker planning should probably be an upfront workflow so that never
happens and is very project dependent so absolutely shouldn't be hard coded". How the registry
carries it, without building it in this slice:

- **The stage is a state of the project's table.** Today's `preflight` (owner
  `capability-checker`) already sits before `building` and exercises the item's declared needs
  against its lane; a project's table may already move it, give it its own limit and default,
  or add states around it. A planning stage that resolves the job's dependencies (tools,
  services, credentials, data, prerequisite jobs) and then gets them ready or holds the job
  with the reason (a wait on a named need, which has its owner and limit) is the same shape: a
  state with an owner, a limit, a default and outcomes. A new kind of work in it (provisioning,
  say) is a new owner adapter, which is code and a release, as section 2 says of every owner.
- **The dependency set becomes data in the registry.** Today it is split between the item's
  `needs` (admission) and the lane's capability file (`defaults` and declared needs, the
  `sortyard-lanes` ConfigMap). It becomes a registry kind of its own, adopted per workspace or
  project and pinned at admission like the table and the policy: the registry's `kind` check
  (migration 0020) is widened by a migration when that kind lands. The lane capability file's
  move into the registry, already Phase D's, is where its `defaults` go.
- **Nothing in the slice rules it out.** A stored table may add states before `building`; the
  slice keeps only checking, reviewing and fixing fixed, and only until their rules are in the
  table. An item pins the whole record it was admitted under, so a planning stage added by a
  later version reaches new items only, as every other change does.

### Amended 2026-12-06: rules level 9, every path rule of `item.py` a table key

Built as owner-directed in "Amended 2026-12-06: the rules in code move into the table" above.
The item workflow reads its rules from the table from rules level 9 (`sortyard.kernel.item.Rules`,
`rules_of`); up to level 8 `rules_of` gives exactly the rules the code held, each from the
version that brought it, so running items replay unchanged. The shipped table is level 9
(from the second release, below): version 8 with those rules written as keys (`review`, `probe`, `history` and `[history]`,
`progress`, `slot = "release"`, and on the decision state `not-by-table` and `always-person`;
`src/sortyard/kernel/item_states.toml` says what each does). Proved equal: the version 8 table
and the level 9 table give the same rules (the round budget's cause aside, which no table from
version 7 can raise), the whole item-workflow suite runs on level 9 unchanged, and the #178,
#170, red-unchanged, stuck, blocking-verify and probe traces give the same stays, calls,
decisions and causes on both (`tests/test_rules_in_table.py`). At any level, `checking`,
`reviewing` and `fixing` stay, with their owners (the slice limit, which the I117 amendment
keeps).

**Rolled out in two releases, for rollback.** The release before level 9 reads only level 8: a
stored level 9 table would make it refuse that project's admissions after a rollback, and an
item started on one would not replay there (the estate follower's review of the first pin of
this change found both, 2026-12-06). So the first release reads level 9 and neither ships nor
stores it: the image table stays version 8 and the registry refuses to adopt a level 9 table,
by name. It still admits from a stored level 9 table, so that it is a safe rollback target for
the next release, which, once the first is the rollback floor, ships the level 9 table and
adopts level 9 tables with rule values of their own. Below level 9 a top-level `[history]` is
ignored, as the releases before ignored every top-level key they did not read. The commit
that first shipped level 9 (04e382e) was never installed: its pin was refused, and on
2026-12-06 the estate held no level 9 table or pin. It must not be installed while 854cd7f is a
rollback target.

The second release (sy-level9-adopt, 2026-12-06, with 3bbed37 as the rollback floor) ships the
level 9 table and adopts level 9 tables with rule values of their own, so a project changes
which finding kinds block, the progress guard, the probe and the history. The level the
registry adopts is a deployment setting, `SORTYARD_ADOPT_LEVEL` (chart `definitions.adoptLevel`;
empty adopts every level the image reads): a later level is read by one release and adopted by
moving the setting once that release is the rollback floor, which is a pin change, not a second
code release. A refusal under the setting names it; a setting that is no level adopts nothing.
A level 9 review call carries the table's blocking kinds (sent to the record and the owner,
kept out of what decisions read, so the workflow replays alike on the release before), and the
worker packs a verify report by them: findings of other kinds are ordinary, and the overflow
slot is marked with the item's first blocking kind, not `security`. The workflow blocks on the
overflow slot whatever kind it is marked. The blocking kinds a table may name are a subset of
`security` and `data-loss`: a lane's worker image is pinned on its own, and one before this
release keeps only those kinds on a finding, so another kind would reach the workflow bare and
pass. A later level adds kinds together with the image that carries them.

The loader refuses, at level 9, a `slot = "release"` state that leads anywhere but a decision, and a progress guard in a table
with no decision state; each decision state's `not-by-table` and `always-person` apply to that
state only, and an `unchanged-by` outcome spends a head only for the state that names it.

What still decides an item's path in code only, and why it stays:

- **The interpreter's zero-stall invariants:** an outcome the state does not know is not acted
  on (the item waits out the limit); a decision that comes straight back to the same answer
  gives the on-repeat answer; the table answers one question once; a request is put to the
  decision and keeps the stay it interrupted; a question from the wait on a different answer
  is never answered by the table. They are what makes any table that passes the validator
  unable to loop without a timer between rounds. A definition that could switch them off could
  run the 1,525-round loop again, so they are the interpreter's, not the table's (section 2:
  "the generic semantics only").
- **The verify-round judgement** (`_verified`: approved only when every recorded finding is
  reported fixed, a new finding of a blocking kind blocks and joins the record): SY-DEC-036
  rule 8 and SY-DEC-024 keep the judging in Sortyard's code, not the agent's. The kinds that
  block are the table's (`review.blocking`); which findings a verify round reports is
  SY-DEC-041's (the worker's brief).
- **Owner adapters that read a state's name:** the executor and the reviewer work in the mode
  of their state's name (`building`, `fixing`, `reviewing`: `sortyard.lane.worker.MODES`, which
  the registry enforces); a lane's check-limit replaces the limit of `checking`
  (`with_checking_limit`); a closed capability gap signals the item's `waiting` state (a table
  that renames it gets no such signal there, and the stay's limit still ends it); the `person`
  owner's stay raises the escalation Event. These are owners, code by design (section 2: "how
  work is done and how its result is read"); owner manifests, the next entry of this record,
  replace the names with what each owner declares.
- **Owners' outcome vocabularies** (`approved`, `findings`, `moved` from the reviewer; `built`,
  `fixed`, `no-change`, `stuck` from the executor): what an owner can report is the owner's;
  where each leads is the table's.
- **The level 8 branches of `rules_of`**, for items started on tables before level 9; they go
  when none is running (migration step 4 above).

### Amended 2026-12-06: workflow preventions (I117)

Design only. Origin: owner intents I117 (find the agent-only oddities and design workflow
answers ahead of time), I116 (dependency and blocker planning as an upfront, per-project stage)
and I115 (how Sortyard ships comes first). Evidence: the 7-day catalog
[`operations/sortyard-oddities-2026-12-06.md`](https://github.com/noncelogic/meta-harness/blob/main/operations/sortyard-oddities-2026-12-06.md)
(18 behaviours, `#1` to `#18` below, and the root causes of the 74 escalations). Read against
sortyard/sortyard main at `a72e257`.

**Where this lands.** The job model above merged as **SY-DEC-040**, not 038 (main had taken 038
and 039). Its header says a later pass adds the preventions as an amendment; this section is
that amendment's text. Its reversal rule is SY-DEC-040's: a dated owner amendment only.

**What a prevention is here.** Each one is a key of the job type (or of a definition the job
pins) with a shipped default in `sortyard/change`. Each removes the *path* to the behaviour:
the transition does not exist, or cannot be taken without the input a person would have had.
None is a detector that escalates after the fact. The `progress` guard of section 2 stays as
the validator's cycle rule, and after these keys it should never fire: a firing is a defect in
the definition, to be reported as one.

**The slice limit holds.** A definition cannot drop `checking`, `reviewing` or `fixing`, and
none of the keys below can empty them: every path from `building` to `merging` passes through
`checking` and `reviewing`, and `fixing` is reachable from both. A finding is closed without a
fix only by a recorded answer of an acting identity (P5), one finding at a time, never by a
standing setting.

**New forms.** These keys are one new `schema` level (section 2: a new guard is a new level,
which is code once and data afterwards). The closed set grows by: `requires` on a transition,
`enter` on a state, `limit.by = "check-history"`, `answers` on the fixing and decision states,
`ask` on a person-owned state, and the registry kinds `checks` and `dependency-set`. Still no
expressions.

#### Ranked by expected effect on time per merged item

Counts are the catalog's, 7 days to 2026-12-06. One item on table version 7
(sy-tracker-model-rule) accounts for 506 of each of `#1` to `#4`; version 8 already ends that
loop, by escalating. The figures in brackets leave that item out, and are what the prevention
removes on today's table. Effect on hours is inference from these counts: stay durations per
behaviour were not measured.

| Rank | Prevention | Oddities removed | Share of the 74 escalations | What goes away (7 d) | Steps |
|---|---|---|---|---|---|
| 1 | **P1. A fix round ends with a commit or an answer per finding** | #1, #2, #8 | review loop, 30 (with P2, P3) | 678 fix rounds with no commit [172 of 782, 22%]; 727 repeat sends of the same finding [222] | removes the `no-change` outcome |
| 2 | **P2. A stage is entered only on input it has not seen** | #3, #4 | review loop, 30 (with P1, P3) | 661 reviews of a reviewed head [155]; 917 check reads of an unchanged head [411]; the `no-progress` escalations of version 8 | removes two transitions |
| 3 | **P3. Findings are records with a lifecycle; a verify round sees only the open ones and the diff since the last review** | #5, #6, #8 | review loop, 30 (with P1, P2) | 265 fixed-then-reopened findings; recorded sets of 131 to 193 findings; 15 rounds restarted by one new finding | narrows the verify brief |
| 4 | **P4. Every ask has an addressee, and what holds the most work is asked and dispatched first** | #15, #17 | all 74 wait here | median 2.4 h in `escalated`, longest about 10 h; 67.7 h of 168 h with a free slot and a queued item (24 queued items behind 2 escalated ones) | none added |
| 5 | **P5. A person answers with a real option; a queued job is amended in place** | #13, #14 | 50 escalated items withdrawn by a person; 11 at the 24 h limit | 420 withdraw-and-re-admit of queued items (404 of 490 ids carry `-N`); 12 rebuilds after a decision | removes withdraw-and-re-admit |
| 6 | **P6. The checking limit comes from the CI's own history, and a running check is not late** | #11 | CI slower than the limit, 13 | 44 passed limits | none added |
| 7 | **P7. A red check enters fixing only with its failure output** | #9 | red CI with no output, 19 (output fixed in code 12-06) | every fix stay of those 19 items; stops the next recurrence (the 64 KB tail was the second) | none added |
| 8 | **P8. A red check is compared with the base, and an unrelated failure is not a fix** | #10 | flaky or unrelated CI, 4 | 4 items sent to fix code that was not at fault | one re-run, on a named test |
| 9 | **P9. Planning is the first stage: needs and prerequisite jobs are resolved and probed before the queue** | #18, part of #15 | missing runner dependency, 1 confirmed (at most 20 counted generously) | builds dispatched into a sandbox that cannot finish them | replaces `preflight`; one short agent read by default |
| 10 | **P10. The job's scope is an input the reviewer and fixer are handed** | #7 | inside the review loop | 61 fix rounds on one item for another repository's file | none added |
| 11 | **P11. One writer per stay, and work survives a limit or a decision** | #12, #16 | build lost at its limit, 7 (fixed 12-05, SY-DEC-037) | 39 discarded reviews (one item); 16 build limits; 12 rebuilds | none added |

P1 to P3 are one design in three keys and should ship together: P1 alone still lets a verify
round re-open what it closed, and P3 alone still lets a fix round say nothing. Together they
address the largest class (30 of 74, 41%). P6 to P8 address 36 of 74 (49%), of which 19 are
already fixed in code. P4 and P5 shorten every escalation that remains and remove the
withdrawals.

#### P1. A fix round ends with a commit or an answer per finding

A person asked to fix a review either pushes a fix or replies to the comment. The fixer today
may do neither and report `no-change`. The outcome is removed, and the fixer must answer each
thing it was handed.

```toml
[states.fixing]
owner = "executor"
next = { fixed = "checking", replied = "reviewing", needs-decision = "decision", missing-dependency = "waiting", unrelated-failure = "checking", capacity = "waiting", unrunnable = "decision" }
# no `no-change`, no bare `stuck`

[states.fixing.requires]
fixed = { changed = "head" }              # the outcome is taken only if the head differs from the stay's entry head
replied = { answered = "all" }            # every finding handed in carries an answer

[states.fixing.answers]                   # the closed set a fixer may give per finding
fixed = { carries = ["commit"] }
already-fixed = { carries = ["commit", "quote"] }      # where the current head already does it
outside-scope = { carries = ["reason"] }               # another repository, or outside the spec (P10)
disagree = { carries = ["reason"] }
needs-decision = { carries = ["question", "options"] } # a spec gap or a design choice: at least two options
cannot = { carries = ["reason", "tried"] }
```

- `fixed` with an unchanged head is not `fixed`. The interpreter treats it as an unreadable
  result: the state's default applies (dispatch once more, then a decision that names the
  owner's fault, not the item's).
- A round where some findings are fixed and others answered goes to `checking` with the
  answers kept (`[keep] replies`); the verify round reads them (P3).
- A round with answers and no commit goes to `reviewing` as `replied`. That is the only way to
  reach review without a new commit, and it is new input (P2).
- `needs-decision` and `cannot` go to the decision with the fixer's options (P5). A missing
  tool or credential goes to the wait on that need (P9), not to a person.
- For a red check, `unrelated-failure` names the failing test and goes to P8.
- **Replaces:** `no-change = "checking"`, `stuck = "decision"`, and the red-fixed-on-base
  detour through a no-change fix (SY-V3-RED-FIXED-ON-BASE), which P8's base comparison does
  before fixing is entered.

#### P2. A stage is entered only on input it has not seen

```toml
[states.checking.enter]
new = ["head"]                            # or a re-run the adapter actually requested (P8)

[states.reviewing.enter]
new = ["head", "replies"]                 # commits since the last verdict, or answers to open findings

[states.fixing.enter]
new = ["finding", "failure", "direction"] # an open finding, a failure output, or a person's direction (P5)
```

- **Validator, at adoption:** every transition into a state with `enter.new` must come from an
  outcome whose manifest carries one of those keys with a `requires` that makes it new. A table
  with `fixing → checking` on an outcome that may leave the head unchanged gets no version, and
  the refusal names the transition. Version 8 of the item table fails this (`no-change =
  "checking"`); that is the transition behind `#4`.
- **At run time** nothing is counted or compared after the fact: the transition that would
  repeat a stage does not exist. `checking` records one verdict per head; a second read of a
  head happens only as a re-run the CI provider was asked for.
- `recheck` as a person's answer becomes `update-from-base` (a new head) or `rerun-checks` (a
  requested re-run); a bare re-read is not an answer.

#### P3. Findings are records with a lifecycle; a verify round is scoped

A reviewer on a human team resolves a comment thread and does not open it again unless the
code under it changes. Today every round re-judges every stored text.

```toml
[keep.findings]
store = "full"                            # the whole text; today's 180-byte clip goes
anchor = "quote"                          # file and quoted code, re-located on each head; no line numbers
states = ["open", "fixed", "closed", "contested", "out-of-scope", "waived", "deferred"]

[states.reviewing.with]
first = "full"                            # SY-DEC-024: one full review per job
then = "verify"
verify = { judge = "open", diff = "since-last-review", replies = true }   # SY-DEC-041's `since`
blocking = ["security", "data-loss"]      # SY-DEC-024, unchanged
reopen = "anchor-changed"                 # a closed finding is judged again only if the diff since touches its anchor
noticed = "record"                        # a new finding outside the diff: kept on the run, not blocking (SY-DEC-041)
raise = { carries = ["quote-at-head"] }   # an open or re-raised finding must quote the current head

[states.reviewing.contest]
after = 1                                 # a finding answered by the fixer and raised again once is contested
to = "decision"                           # with the finding, both texts and the options of P5
```

- The verify brief lists only `open` findings, each with the fixer's answer beside it. `fixed`
  findings are pinned to the commit that fixed them and are not in the brief.
- A re-raise without a quote from the current head is not accepted as a finding (the reviewer's
  manifest requires it), which is what stops a stale text being re-sent (`#8`).
- `contest` is not a round cap (SY-DEC-034 stands: nothing counts rounds). It records that two
  parties disagree about one finding, which is the evidence SY-DEC-034 asks for, and it sends
  that one finding to a decision while the rest of the job continues.
- The recorded set can only grow by what the commits since the last review introduced
  (SY-DEC-041), and it shrinks as findings close and stay closed.

#### P4. Every ask has an addressee, and what holds the most work goes first

```toml
[states.escalated.ask]
to = ["role:operator", "role:admin"]      # the route, in order; SY-DEC-028 roles
reroute = "2h"                            # unanswered: the next in the route is asked as well
carries = ["question", "options", "recommendation", "held"]   # `held`: the jobs waiting behind this one
rank = "by-held"

[states.admitted]
order = "held-first"                      # among dispatchable jobs, the one most others wait on goes first
```

- **Validator:** a person-owned state with no `ask.to`, or an `ask = "person"` transition that
  leads to one, gets no version. An ask with nobody to receive it cannot be adopted.
- `held` is read from the `after` edges, transitively. The 24 queued items on 12-06 all sat
  behind two escalated ones; those two asks would have carried "holds 24" and ranked first.
- Delivery is the workspace's notification channel. Its design item (sy-notify-design) is
  itself one of the escalated items; until it ships, the ask is the console's ranked list.
- An unanswered ask keeps today's limit and default. What the default should be per cause is
  an open question below.

#### P5. A person answers with a real option; a queued job is amended in place

Today the answers are `resume`, `rebuild`, `recheck`, `wait` and `withdraw`, and the shipped
policy honours two from an operator. Every other decision is made by withdrawing.

```toml
[states.decision.answers.accept-out-of-scope]
takes = ["findings", "reason"]
does = ["finding.close:out-of-scope"]
follow-up = "optional"                    # admit a job for it in the project that owns the code
to = "@continue"

[states.decision.answers.waive]
takes = ["findings", "reason"]
does = ["finding.close:waived"]
to = "@continue"

[states.decision.answers.defer]
takes = ["findings"]
does = ["finding.close:deferred"]
follow-up = "required"                    # the finding becomes its own job, linked to this one
to = "@continue"

[states.decision.answers.choose]
takes = ["option"]                        # one of the options the asker listed
does = ["direction.set"]
to = "@origin"

[states.decision.answers.direct]
takes = ["instruction"]                   # when none of the listed options is right
does = ["direction.set"]
to = "@origin"

[states.decision.answers.change-spec]
takes = ["spec"]
does = ["inputs.amend:spec"]
review = "verify"                         # or "full": the project chooses whether a changed spec is reviewed whole
to = "@work"                              # fixing when a branch exists, building otherwise; the branch is kept

[states.decision.answers.re-scope]
takes = ["scope"]
does = ["inputs.amend:scope"]
to = "@work"

[states.decision.answers.relink]
takes = ["edges"]
does = ["edges.amend"]                    # refused if the graph would cycle
to = "@origin"

[states.decision.answers.restart]
takes = ["reason"]                        # today's `rebuild`: the only answer that discards the branch
to = "building"

[states.decision.causes]                  # which options each question offers; the asker may recommend one
contested-finding = ["accept-out-of-scope", "waive", "defer", "direct", "change-spec"]
needs-decision = ["choose", "direct", "change-spec", "re-scope"]
unknown-need = ["direct", "re-scope", "relink"]
limit = ["continue", "direct", "re-scope", "restart"]

[states.admitted.accepts]                 # requests applied in place to a queued job, with no decision
amend = ["spec", "scope", "edges", "priority"]
```

- `does` is a closed set of effects (close a finding, amend an input, amend edges, set a
  direction). `@continue` means the job goes where it would have gone had the finding not been
  open: to `merging` if none remain open, else `fixing`. `withdraw`, `wait` and `continue`
  (today's `resume`) stay.
- Every answer is one event with its acting identity, its reason and the previous value
  (SY-DEC-028). Who may give which answer is the decision policy's, as today: a rule per answer
  and role. The shipped policy lets an operator give all of them except `waive` on a blocking
  kind, which takes an admin. **Amended 2026-12-07 (independent audit, finding S4):** `defer`
  and `accept-out-of-scope` close a finding as surely as `waive`, so on a security or data-loss
  finding they take an admin too.
- **This amends section 1:** inputs are no longer fixed for life. They are fixed at admission
  and changed only by an `amend`, which writes a new input version and keeps the old one. A
  job in the queue has done no work, so `amend` applies at once and planning (P9) runs again
  if the spec or scope changed. A job in flight takes an amendment only as a decision answer.
- Withdraw-and-re-admit remains possible and is no longer needed for a changed spec, a changed
  link or a re-scope, which is what the 420 withdrawals and the `-N` ids were.

#### P6. The checking limit comes from the CI's own history

```toml
[states.checking.limit]
by = "check-history"
of = "required"                           # the required checks of the job's repository (the `checks` definition)
quantile = 0.95
over = 20                                 # the last 20 finished runs on this repository
times = 1.5
floor = "10m"                             # today's limit; used when there is too little history
ceiling = "60m"
start = "5m"                              # no run seen started for the head by then: the provider-status probe
running = "not-late"                      # a run the provider reports in progress is waited for, up to the ceiling
```

- The adapter already reads each run; its duration is recorded with the verdict and the limit
  is resolved from those rows when the stay begins. A project with a 12-minute or a 30-minute
  suite needs no setting.
- Two different waits were one limit: "CI has not started" (minutes, and a platform fault) and
  "CI is still running" (the suite's real length, and not a fault). They get `start` and the
  history-based limit.
- **Replaces:** `limit = "10m"`, the lane's `check-limit`, and `with_checking_limit` in Python.

#### P7. A red check enters fixing only with its failure output

```toml
[states.checking.requires]
red = { carries = ["failure"] }           # failure = { check, failed-tests, output }

[states.checking]
next = { green = "reviewing", red = "fixing", red-on-base = "waiting", output-unavailable = "decision" }

[checks.output]
keep = "failed-tests-and-context"         # located by the test report, not by a tail of the log
```

A red verdict the adapter cannot attach output to is not `red`. The adapter is asked again
(the state's retry), and a verdict that still has no output goes to a decision addressed to
the lane's resolver with the cause `output-unavailable`. The fixer is never dispatched blind,
and the fault is charged to the pipeline, not to the change.

#### P8. A red check is compared with the base; an unrelated failure is not a fix

```toml
kind = "checks"                           # a definition per project, pinned like the table
[repositories."owner/name"]
required = ["test"]                       # today in the lane capability file
quarantined = []                          # test ids whose failure does not make a head red; each names its maintenance job

[on-red]
compare-base = true                       # red on the base head as well: `red-on-base`, a wait on the need `base-green`,
                                          # then update from the base (a new head) and check again

[unrelated]                               # the fixer answered `unrelated-failure` and named the test
rerun = 1                                 # the adapter asks the CI provider for one re-run of that check
record = "flake-candidate"                # green on the re-run: a maintenance job is admitted for the test
then = "decision"                         # red again: a decision with the two outputs
```

- A re-run happens only on a named test and at most once, and a green re-run always files the
  test. The repository rule "never rerun just to seek a green result" (meta-harness AGENTS.md,
  testing model) is why the default is one and why it is tied to a filed flake; a project sets
  `rerun = 0` to forbid it. Whether one is acceptable is an open question below.
- The CI adapter must be able to request a re-run. Today it writes nothing to GitHub; that is
  one new adapter call (code, once).

#### P9. Planning is the first stage (I116)

SY-DEC-040's I116 amendment fixed the shape: the stage is a state of the project's table and
the dependency set is a registry kind. This is its content.

**What it resolves.** Two things, before the job takes a slot:

1. the job's **needs**: tools, services, credentials, data, repositories, the worker image and
   runner pool;
2. its **prerequisite jobs**: work that must merge first.

**Where the per-project set lives.** A registry definition of kind `dependency-set`, adopted
per workspace or project, versioned and pinned at admission like the table. It replaces the
lane capability file's `defaults`, `repositories`, `secrets` and `services` (the
`sortyard-lanes` ConfigMap).

**Withdrawn for now (2026-12-07, independent audit of the day's merges, finding S2).** The
adoption path that #216 and its unreviewed fix commit d5f3e845 shipped is removed: the registry
API does not serve or adopt `dependency-set` (an adoption is refused 422 naming the lane file),
the store refuses one, admission and the lane runtime use the lane capability file alone, and
sortyard-red-main watches the lane file's repositories. Items still pin the default ref (scope
default, the lane file). A row an earlier release stored is never read. The lane config is the
only source until this section is taken up again through review.

```toml
kind = "dependency-set"
name = "default"
extends = "workspace/default@3"
resolver = "platform"                     # who is handed a gap
gap-limit = "2h"

[always]                                  # probed for every job of the project
needs = ["worker-image", "runner-pool", "repository:owner/name", "tool:git"]

[needs."tool:docker"]
in = "worker"                             # probed inside a pod of the lane's worker image, with the stay's credentials
[needs."service:postgres"]
in = "worker"
[needs."credential:deploy-key"]
in = "worker"
[needs."data:demo-frames"]
in = "worker"

[groups.deploy]                           # a named bundle a spec or the planner can cite
needs = ["tool:docker", "tool:ssh", "credential:deploy-key", "service:cluster-api"]
```

Kinds today are worker-image, runner-pool, repository, secret and service. `tool`,
`credential` and `data` are added, each a probe adapter (code, once). The change that matters
for `#18` is `in = "worker"`: the probe runs in the sandbox the build will run in, so "the
image has no ssh client" is found by the probe and not by the agent an hour in.

**The stage.**

```toml
[states.planning]
initial = true
owner = "dependency-planner"
slot = "none"                             # runs before the queue and holds no lane slot
with = { set = "dependency-set", resolve = ["always", "declared", "spec"], prerequisites = true }
limit = "10m"
default = { to = "decision", action = "plan-failed" }
reason = "planning-dependencies"
next = { ready = "admitted", gap = "waiting", prerequisite = "admitted", unknown-need = "decision" }

[states.admitted]
recheck = { needs = "on-dispatch", older-than = "1h" }   # probes only, no agent
next = { dispatched = "building", gap = "waiting" }

[states.waiting]
next = { closed = "planning", operational = "checking" }
```

- `resolve` names where needs come from: `always` (the set), `declared` (the job's `needs`
  input, checked against the set at admission), and `spec` (one read-only agent read of the
  spec that names needs and groups from the set, and jobs this one must follow). A project
  that wants no agent in planning drops `spec`.
- `planning` replaces `preflight`: one stage resolves and probes. The job is not dispatched to
  a builder until it is `ready`.

**What holds a job, each with its reason on the job:**

| Hold | Where the job waits | Who ends it | Limit |
|---|---|---|---|
| a need whose probe failed | `waiting` on that named need; a gap item for the set's `resolver` (today's mechanism) | the gap item closing, which sends the job back to `planning` | the set's `gap-limit`, then a decision |
| a prerequisite job | the queue, behind an `after` edge the planner wrote (`on = "merged"`) | the edge event (section 3); the edge's `otherwise` if the prerequisite ends otherwise | none of its own: it is the prerequisite's, and P4 ranks that job first |
| a need the set does not know | a decision, cause `unknown-need`, with P5's options | a person or the policy: add it to the set (a new set version), re-scope, or direct the job to proceed without it | the ask's |

- A need found only during the work is the same wait: `missing-dependency` from building or
  fixing (P1) names the need, the job waits on it, and the gap item names the set so the fix is
  a new set version that reaches every later job.
- **Measured share (I116's open item):** 1 of 74 escalations is a confirmed missing runner
  dependency; at most 20 if the 19 no-output items are counted as input gaps, and those are
  P7's. The stage is ranked ninth on that evidence. It is in the design because the owner
  asked for it by name and because its cost is one stay that holds no slot.

#### P10. The job's scope is an input

```toml
[inputs]
scope = { repositories = "required", paths = "optional" }   # fixed at admission, amended only by P5

[states.reviewing.with]
scope = true                              # the brief names what this job may change
outside = "noticed"                       # a finding anchored outside the scope does not block; it is kept on the run
[states.fixing.with]
scope = true
```

A finding outside the scope can be turned into work by P5's `defer` or by a project trigger
(section 3) that admits a job in the owning project; it is never a fix round here.

#### P11. One writer per stay; work survives a limit or a decision

```toml
[states.building]
writes = "branch"
at-limit = "push-work"                    # SY-DEC-037, landed: the next build continues from what was pushed
[states.fixing]
writes = "branch"
[states.merging]
writes = "branch"                         # update from the base
[states.reviewing]
writes = "none"
```

- The right to push to the job's branch belongs to the current stay of a state that says
  `writes = "branch"`. It is issued when the stay opens and ends when it closes, so a worker
  pod from an earlier stay cannot move the branch under a review. The event envelope already
  drops a late *report* by its `stay` number; this does the same for a late *push*.
- After a decision, the answer `continue` keeps the branch and `restart` is the only answer
  that discards it (P5), so a rebuild is always someone's stated choice.
- The cause of the 39 discarded reviews (which actor pushed during review) is not in the
  catalog; this key assumes it was a pod of an earlier stay. See the open questions.

#### Each oddity, and what removes it

| # | Behaviour | Prevention |
|---|---|---|
| 1 | fix round with no commit | P1 |
| 2 | same finding sent to fixing again | P1, P3 (`contest`) |
| 3 | review of an already reviewed head | P2 |
| 4 | checks read again on an unchanged head | P2, P1 |
| 5 | finding fixed, then open again | P3 (`reopen`) |
| 6 | blocking set grows without end | P3, SY-DEC-041 |
| 7 | work asked for outside the repository | P10 |
| 8 | stale finding text re-raised | P3 (`raise`, replies), P1 |
| 9 | red CI fix with no failure output | P7 |
| 10 | fix of a flaky or unrelated failure | P8 |
| 11 | CI slower than the checking limit | P6 |
| 12 | build lost at its limit | P11 (SY-DEC-037) |
| 13 | rebuild after a decision | P5 (`continue`, `restart`), P11 |
| 14 | withdrawn and re-admitted under a new id | P5 |
| 15 | items waiting while a slot is free | P4, P9 |
| 16 | review discarded because the branch moved | P11 |
| 17 | escalation nobody is asked | P4 |
| 18 | sandbox lacks what the item needs | P9 |

#### Order of work

P1, P2 and P3 first, as one definition version of `sortyard/change`, since they depend on the
format's step two (owner manifests, `requires`) and on each other. P6 and P7 are independent of
those and of each other. P5's answers need the interpreter's decision step; `amend` on a queued
job needs only the API. P4 needs the route and `held`, both readable today. P9 needs the
`dependency-set` kind and the three probe kinds. P8 needs the adapter's re-run call. P10 and
P11 are keys on existing behaviour.

#### Open questions the records do not settle

1. **What an unanswered ask defaults to.** Today it is withdraw at 24 h (11 items this week).
   A default per cause (for a contested non-blocking finding, `defer`) would remove those, but
   no owner word or policy sets it. Kept as today.
2. **Re-running a check.** AGENTS.md's testing model says a flaky check is re-run only after an
   observed flake fix. P8's default is one re-run of a named test that also files the flake.
   If that is not acceptable the default is `rerun = 0` and an unrelated failure goes straight
   to a decision.
3. **Who moved the branch in the 39 discarded reviews.** The catalog gives the count, not the
   actor. If it was not a pod of an earlier stay, P11's `writes` key does not remove `#16`.
4. **Hours per behaviour.** The ranking rests on counts and escalation classes. Stay durations
   per behaviour, and what share of the 20.5 lane-hours per merge each takes, were not
   measured.
5. **The ask's roles.** SY-DEC-028 gives `operator` and `admin`; whether a project has a
   narrower role that should be asked first is not recorded.
6. **`ceiling = "60m"` and `floor = "10m"`** for the checking limit, the planning limit of 10
   minutes, and `reroute = "2h"` are this design's defaults and carry no owner decision.
7. **The agent read in planning** is on by default because I116 says the step "works out" what
   the job depends on. On the measured share (1 of 74) a project may reasonably turn it off;
   whether the shipped default should be off is the owner's.

#### Decisions on the open questions (harness, 2026-12-06)

Recorded by the harness that coordinates Sortyard, under I115 (shipping first), I116 and I117;
each is a default a project may change in its own definition, and the numbers are to be
revisited with ledger data.

1. **Q1, an unanswered ask:** today's default stays (withdraw at 24 h).
2. **Q2, re-running a check:** P8 defaults to `rerun = 0`, per the standing rule that a flaky
   check is re-run only after an observed flake fix; a project may set `rerun = 1`.
3. **Q3, who moved the branch in the 39 discarded reviews:** P11's actor assumption is checked
   against the records when P11 is built.
4. **Q5, the ask's roles:** read from SY-DEC-028's role list when P4 is built.
5. **Q6, the numbers** (`floor`, `ceiling`, the planning limit and the others proposed above):
   the proposed values are the defaults, harness defaults to be revisited with ledger data.
6. **Q7, planning:** the probes are on by default; the agent read of the spec is off by default
   (`resolve` without `spec`), and a project turns it on.

**Order of build (harness, under I115):** after the registry store, API and pinning, P1 to P3
together, as definition keys with these defaults, before the other preventions.

## SY-DEC-041 — A verify round blocks only on what the commits since the last review introduced (2026-12-06)

- **Context:** SY-DEC-024 made every review after the first a verify round, and let any new
  security or data-loss finding in it block and join the recorded set. Reviewers re-audit the
  whole change all the same, and label edge cases security or data loss, so the recorded set
  grows faster than the fixes clear it and the item never ends. Evidence from the ledger,
  2026-12-05 to 12-06 (item_run, reviewing stays with a verify report): sy-usage-capture, 61
  verify rounds, recorded set 131 to 191 findings, about 3 new blocking findings a round, never
  an all-fixed round; sy-observability-export, 54 rounds, recorded 40 to 82 in three hours,
  unfixed 5 to 24; sy-auth-adapter-boundary and sy-auth-token-adapter, 15 rounds in which every
  recorded finding was reported fixed and a new blocking finding alone sent the item back to
  fixing. Owner intent I115 (12-06): how Sortyard ships is the biggest problem.
- **Choice:** a verify round's brief (`brief`, mode review, `sortyard.lane.worker`) names the
  head the item's last review gave its verdict on (`since`: the last closed full review, or
  verify round with its report, from `item_run`; `Items.reviewed_head`) and says what changed
  since is `git diff <since> <head>`. A new finding blocks only when those commits introduced
  it; one in code they did not change, which an earlier review could have seen, is kind other:
  noticed, kept on the run, not blocking (SY-DEC-024 point 5). When that head is the one under
  review (a recheck with nothing added), every new finding is kind other. `since` rides in the
  brief and the worker's clone step fetches it by its id when a rebase left it on no branch;
  one git cannot read leaves the new findings judged as before. With no such head (the first
  verify round after the full review whose run does not hold one, or a value that is not a
  commit id) the brief is as before. The kernel and the state table are unchanged: the
  workflow still blocks on a new security or data-loss finding (`_verified`); what changes is
  which findings the reviewer reports with those kinds.
- **Not here:** recorded findings the fixer cannot fix within the item (another repository, a
  spec change) still need the fixer's stuck (SY-DEC-034) and a person.
- **To reverse:** drop `reviewed` from the launcher in `sortyard.lane.runtime`; the brief is
  then the SY-DEC-024 one.

<a id="sy-dec-042"></a>

## SY-DEC-042 — Notifications: a channel port outside the kernel, one-tap answers that move work forward or hold it, the console for anything destructive (2026-12-06)

- **Context:** SORTYARD item `sy-notify-design-34`, continued as `sy-notify-design-35` and
  `sy-notify-design-36` (design; origin: owner intent I99, Sortyard's next capabilities). The
  record was drafted as SY-DEC-031 and then SY-DEC-034 and is renumbered after main's
  SY-DEC-034..038; where SY-DEC-036 (item 12) and MILESTONES.md Phase B name the design
  "decided by `sy-notify-design-35`", they mean this record. Today a person learns that an item waits on them only by looking: the
  escalation Event of SY-DEC-015 is written to the ledger and shown in the tracker view, and
  the person answers with `requestItemChange` (an operator token, or a session after
  SY-DEC-028). The escalated state frees its slot and is withdrawn at its limit if nobody
  answers (SY-DEC-019), so an unread escalation loses work. **Starting decision** (origin:
  harness, the build coordinator's default, not the owner's words; kept, no evidence changed
  it): one-tap answers that move work forward or hold it (approve, retry, answer a question,
  hold) are accepted from a channel verified and bound to the member; anything destructive or
  security-related (withdraw, credential changes, role changes, overriding a gate) opens the
  console and needs a fresh second factor. Doc-only: this record changes no code; its "Build
  entries" section is applied to the backlog by the build lead after the merge.
- **Extension boundary, port and strict fake, in one place** (the detail is in the points):
  - **Boundary:** a *notification channel adapter*, in the style of the credential store and
    SY-DEC-028's auth providers: the port `sortyard.notify.ports.NotifyChannel` defined in
    `sortyard.notify` (outside the counted `engine`, `kernel` and `lane` packages, SY-DEC-010
    and SY-DEC-026), adapters discovered as Python entry points in the group
    **`sortyard.notify_channels`**, enabled by name in configuration
    (`notify.channels`, `SORTYARD_NOTIFY_CHANNELS`, plus each adapter's own settings, its
    secrets by reference to the credential store). Neither the kernel, the API nor the
    dispatcher's core imports a vendor SDK; an architecture-boundary test enforces it.
  - **Port signature:**
    `send(address: Address, notification: Notification) -> DeliveryRef`,
    `receive(request: InboundRequest) -> Answer` and
    `edit(ref: DeliveryRef, update: NotificationUpdate | Notification) -> None` (a
    `Notification` is the `fill` that puts the content into a content-free message, (2).5),
    plus a static
    `capabilities: ChannelCapabilities(buttons: bool, inbound: bool, edit: bool)`, (1).2;
    `receive` is called only on an adapter with `inbound`, `edit` only with `edit`. The
    `Address` given to `send` carries the binding's delivery `material` (for Web Push the
    subscription's `p256dh` and `auth`, (1).1), handed to the dispatcher only with the
    delivery row it has claimed ((5).2, (5).4). `Answer`
    carries `(notification_id, answer, address, interaction)`: the item's three fields plus
    the vendor's identifier of the press, so a vendor retry is told from a new tap ((4).4).
  - **Strict fakes:** one contract-verified fake per vendor API, under
    `tests/contracts/<vendor>/` with the vendor's published API description (or protocol
    test vectors) vendored beside it, as `tests/contracts/github/` holds GitHub's: `smtp`,
    `slack`, `telegram`, `webpush`, (6).
- **Choice:**

  **(1) The channel port.**
  1. Types (all a core caller sees; defined in `sortyard.notify.ports`):
     - `Address(channel: str, value: str, material: Mapping[str, str])`: what the adapter
       sends to and what it reads back from a verified inbound request. `value` is the
       identity of the address (what a binding is unique on, (3).1); `material` is the
       per-address delivery material the adapter needs to send to it and that is not the
       identity, stored with the binding and empty for a channel that needs none. Per
       built-in adapter: email, the mailbox (lower-cased, as verified); Slack,
       `"<team_id>/<user_id>"`; Telegram, the user's numeric id (`from.id`, never the
       `@username`, which can change hands); Web Push, the subscription's endpoint URL, with
       `material` the subscription's `p256dh` public key and `auth` secret (RFC 8291 §2.1:
       the sender cannot encrypt without both). An `Address` that `receive` builds carries
       an empty `material`; the API compares addresses on `(channel, value)` only.
     - `Notification(id, item, question, answers[], link, expires)`: `id` an opaque random
       128-bit value, unique per (notification, address) so that an answer names exactly one
       recipient; `item` (workspace, project, item id, title, state, reason); `question` (the
       escalation's question or the state's reason, plain text, marked as data), with the
       item's project, item id, title, state and reason and the question filled **only in
       the `Notification` given to `edit` as a `fill`**, on a channel with `inbound` and
       `edit` whose current `one_tap` is true, and empty in every `Notification` given to
       `send`, whose `item` carries only the workspace name ((2).5); `answers[]`,
       each `(answer, label, mode)` with `mode` `one_tap` or `console` ((4).3); `link`, the
       console URL of the item's decision (with the answer preselected for a `console`
       button) in a `fill`, and in a `send` the opaque console route
       `/notify/<notification id>?answer=<answer>`, which names no project or item and which
       the console resolves to the item's decision only for a session of the notification's
       own principal who may see the item when it is opened (anyone else sees not-found);
       `expires` ((4).4).
     - `DeliveryRef(channel, ref)`: the vendor's id for what was sent (SMTP `Message-ID`,
       Slack `channel` + `ts`, Telegram `chat_id` + `message_id`, the push service's
       `Location`), stored on the delivery row so the message can be edited when `edit` is
       true.
     - `NotificationUpdate(notification_id, link)`: that an ended group's message is
       closed; an adapter that applies it removes the buttons and shows the fixed text
       "This question is closed; open Sortyard to see what was decided" with `link`, and
       never adds a button. It carries **no outcome**: not the answer, not who gave it, not
       whether it expired or the item moved on ((2).4).
     - `Answer(notification_id, answer, address)`: built by the adapter only from a request
       whose vendor signature it has verified; `address` is the identity *the vendor* says
       acted (the Slack user who clicked, the Telegram user of the callback), never a value
       taken from the button payload. `Answer` also carries `interaction`, which names the
       press itself: an opaque string, the same for every vendor delivery (retry) of one press
       and different for a new press, taken by the adapter from the vendor's own identifier of
       that interaction; an adapter refuses to build an `Answer` without one. Which vendor
       field it is (or how it is derived from the signed request) is each inbound adapter's
       build entry; the API's use of it is (4).4.
     - `InboundRequest(headers, body, received_at)`: the raw HTTP request, so the adapter can
       verify a signature over the exact bytes.
  2. `send` delivers or raises `DeliveryFailed(reason, retryable: bool)`; it never blocks on
     an answer. `edit` applies a `NotificationUpdate`, or a `Notification` (the `fill`,
     rendered in place as `send` would render it, raising no new device notification), to
     the message a `DeliveryRef` names,
     or raises `DeliveryFailed` the same way (a message the vendor no longer has is a
     permanent failure, closed and not retried); the dispatcher calls it only on an adapter
     whose `capabilities.edit` is true, with a ref that adapter returned from `send`, (2).4.
     `receive` returns a verified `Answer` or raises `SignatureRefused(reason)` or
     `NotAnAnswer` (an inbound request that is not a button press, such as a Telegram text
     message); an adapter with `inbound = false` raises `NotInteractive`, and its
     notifications carry only `console` buttons (links). What "verified" means per vendor:
     - **Slack:** the signing-secret signature (`X-Slack-Signature`, `v0` HMAC-SHA256 over
       `v0:<X-Slack-Request-Timestamp>:<body>`), compared in constant time, the timestamp
       within five minutes; `user.id` and `team.id` from the payload are the address.
     - **Telegram:** the webhook's `X-Telegram-Bot-Api-Secret-Token` header equal to the
       secret set with `setWebhook`, compared in constant time; `callback_query.from.id` is
       the address. Telegram signs nothing else; the secret header is the whole of its
       verification, which is why (4).5 bounds what an answer can do.
     - **Email (SMTP)** and **Web Push** have no vendor inbound path and **cannot establish
       an acting identity**: nothing the vendor gives says who pressed. A MAC over the
       intended address and action proves only that the bearer holds the link, and an email
       link travels with a forwarded message (and is fetched by scanners); a push
       notification's action runs in whatever browser holds the subscription. So both
       adapters have `inbound = false` (`receive` raises `NotInteractive`), carry no MAC'd
       action, and every button they render, one-tap answers included, opens `link`: the
       console, where the answer is given by **the signed-in session** of whoever opens it
       (a one-tap answer there needs a session, not a fresh second factor, (4).5). A
       forwarded email or a shared browser therefore gives the reader the console's sign-in
       page, never an action audited as the addressee. Their bindings deliver only; they
       create no acting identity ((4).1).
  3. **Binding an address uses the same methods, and ends in the starting principal's
     session.** A principal starts a binding in a console session (which already carries an
     asserted second factor, SY-DEC-028 (1).3); the API creates a binding notification (kind
     `bind`, one answer `confirm`, expiring in minutes). For email, Slack and Web Push it is
     sent to the claimed address with `send`; for Telegram, which cannot message a user who
     has not started the bot, the console shows a deep link
     `https://t.me/<bot>?start=<notification id>` and the bot's `/start` update comes back
     through `receive`. **A Web Push endpoint is an untrusted destination until it is
     checked, and it is checked before anything is sent to it.** The subscription's
     endpoint URL comes from the browser of the session that starts the binding, so a
     session (or a script in it) can supply any URL, and the dispatcher, which sends the
     `bind` push before possession is established, would otherwise make a request of the
     session's choosing from inside the deployment's network. So the API operation that starts a binding, for a
     Web Push endpoint, refuses (422 `push_endpoint_refused`) unless the endpoint is `https`, on port
     443, with no userinfo, and its host is in `notify.webpush.push_services`, an allow-list
     of push-service hosts (shipped with the browser vendors' documented push services;
     a deployer may narrow it or add a self-hosted one), and the `bind` row is written only
     for an endpoint that passed. The adapter checks again at every `send` (the API's check
     and the claim are not the network): the host still in the allow-list, every resolved
     address public (no loopback, private, link-local, unique-local, multicast or
     cloud-metadata address), the connection made to the address it checked (no second
     resolution), redirects never followed, and a response body never read beyond the
     status and the `Location` it needs; a refused endpoint is a permanent failure marking
     the binding `failing` ((3).1). The `bind` push itself carries only the fixed text and
     `link` ((2).5). *Rejected:* proving possession before the first push (the push is the
     only proof Web Push has); an address filter alone with no allow-list (DNS rebinding
     defeats a check made apart from the connection, and any public host could still be
     made a target of the dispatcher's requests); trusting the endpoint because the
     browser produced it (the session's page or an extension controls what is submitted).
     **Possession** is proven per channel: for Slack and Telegram by
     `receive` returning `Answer(confirm)` for that notification from that address (for
     Telegram, the address is the one the vendor reports); for email and Web Push, which
     have no inbound path, by the `bind` message's link, which opens the console and is
     redeemed there by the session (its notification id, 128 random bits, is the secret).
     **Acceptance** is always the starting principal's own act: the binding goes live only
     when that principal, in a console session, accepts the proven address the console
     shows them (for Telegram, the vendor-reported id and name), so neither a forwarded
     email link nor the dispatcher alone can make a binding live. **Accepting a binding that
     creates an acting identity takes the step-up:** a live Slack or Telegram binding of a
     principal who may answer items is an acting identity that answers them and starts runs
     on the principal's credentials ((4).1), a security-related grant, so
     `acceptAddressBinding` for it requires a second factor within
     `notify.step_up_max_age` and otherwise refuses with 401 `step_up_required`, enforced by
     the API as every operation of (4).5 is; the session that started the binding an hour
     ago does not carry it. Accepting a delivery-only binding (email, Web Push, or a
     principal with no answer right, (4).1) creates no identity and needs only the session.
     **The confirmation has its own path, not the item-answer path.** Starting a binding
     writes a `pending` binding (no acting identity, no rights) and its `bind` notification
     with one `pending` delivery to the claimed address (none for Telegram). The dispatcher
     sends `bind` deliveries like any other ((5).2): a `bind` notification is the only kind
     that may be sent to a `pending` address, and an item notification never is. The
     dispatcher passes every verified `Answer` to one API operation,
     `submitNotificationAnswer`, which branches on the notification's kind: a `bind`
     notification takes the evidence branch (unexpired, unused, binding still `pending`,
     started by a principal still a member, answer `confirm`, the answering address equal to
     the claimed one, or for Telegram recorded as the address the vendor reported and
     refused if another principal holds it), which moves the binding from `pending` to
     `proven` and **does nothing else**: it creates no acting identity and makes nothing
     live. The principal's acceptance in their session (`acceptAddressBinding`, a session
     operation the `notifier` role cannot call) makes a `proven` binding live and, for a
     channel with `inbound`, creates its acting identity ((4).1); for email and Web Push the
     session's redemption of the link proves and accepts in one step. An `item`
     notification goes to the checks of (4).2. Neither branch can do the other's work: a
     `confirm` is never an item answer, and an item answer never needs or makes a binding.
  4. Built-in adapters: **email (SMTP**, STARTTLS or implicit TLS, credentials by
     reference), **Slack** (a bot token; `chat.postMessage` to the user's direct message,
     `chat.update` to mark stale; interactivity request URL), **Telegram** (Bot API:
     `sendMessage` with an inline keyboard, `editMessageText` for `edit` (the outcome text
     with no inline keyboard, so text and buttons change in one call; `editMessageReplyMarkup`
     alone cannot change the text), `answerCallbackQuery`, webhook with a secret token) and **Web Push** (RFC 8030 push, RFC 8291 `aes128gcm`
     payload encryption, RFC 8292 VAPID; actions in the console's service worker). Each is
     one module under `sortyard.notify.adapters` registered under the entry-point group; a
     deployer adds others (Matrix, Teams, SMS) the same way.

  **(2) What is sent.**
  1. Two event kinds, each read from the ledger ((5)):
     - `escalation`: an item enters `escalated`, with its question and need. **The trigger
       is the state-entry Event, not SY-DEC-015's escalation Event.** On main a person-owned
       stay records two Events in two transactions: the transition Event, written with the
       item row by `Ledger.record` (`record_item_transition`), and then, for a stay that is
       not resumed, the escalation Event `Ledger.escalate` appends after it
       (`src/sortyard/lane/runtime.py`, `src/sortyard/kernel/ledger.py`), whose id is the
       transition Event's id with `-escalation` appended and whose facts are the
       transition's detail plus `person_must_answer`. The transition Event exists whenever
       the stay does (a crash between the two transactions leaves no escalation Event), it
       is the one written with the item row the API reads, and it carries the question and
       need in its detail; so the canonical stay key is **the transition Event's `seq`**
       ((2).3), and the escalation Event is only a second announcement of the same stay
       that resolves to it.
     - `decision`: an item enters any state whose table `owner` is `person` other than
       `escalated` (none in the shipped table today; it covers a future person-owned state,
       such as a manual-approval gate, without a dispatcher change). The `decision` state
       itself, whose owner is the decision service and which the policy, the item's default
       or the table answer at once, is **not** notified.
     Event kinds are a closed list in `sortyard.notify`; a later kind (a spent budget of
     SY-DEC-029, a red main of SY-DEC-014) is added by its own item, not here.
  2. **Buttons are the answers a request could actually be granted**, not the decision state's
     full list: `requestItemChange` answers 202 when it has delivered the signal, and an answer
     the policy does not grant is not acted on. The API therefore computes, for an item in a
     person-owned state and **for each recipient** (not for the caller, which for the
     dispatcher is the `notifier` service account), `answerable`: the decision state's answers
     (today `resume`, `rebuild`, `recheck`, `wait`, `withdraw`) for which the workflow's own
     decision would apply exactly that answer to a request from that recipient, that is
     `Policy.decide` on the question the workflow would ask (state, cause `request`, the
     requested answer, the recipient's role), falling back as the workflow does to the item's
     default and the table's default, and kept only when the result equals the requested
     answer and the recipient's current rights and project scope (SY-DEC-021, SY-DEC-028
     (2).2) allow answering the item. **The role bridge:** a request from a person (session or
     channel) carries the principal's workspace role, `owner`, `admin`, `member` (written so
     for `role=member`) or `viewer`, in `request.by.role`, the key the policy's `role` already
     matches; a channel never carries `operator`, which stays the role of operator tokens
     (bootstrap and break-glass, SY-DEC-028 (1).6). The shipped policy grants requests only to
     `operator` today, so a person's tap would be granted nothing: `sy-notify-answer-api`
     adds shipped rules granting the one-tap answers to `owner`, `admin` and `member` and
     `withdraw` to `owner` and `admin` (through the console, (4).5), and a deployer's policy
     file narrows or widens the person grants as it does the operator's. **Until SY-DEC-028's
     workspace roles ship**, a person is bound by the kernel's human roles of today (`admin`,
     `operator`, `viewer`, `filer`), and SY-DEC-033 has the owner sign in as a workspace-wide
     `operator`. The bridge then maps the binding of the principal a channel is bound to:
     `admin` is carried as `admin`, a person's `operator` binding as `member` (with that
     binding's project scope), `viewer` as `viewer`, and `filer` is offered no answers. A
     console session keeps its binding's role as today, so a person operator's console
     withdraw stays what the shipped policy grants it (with the step-up of (4).5); only a
     channel request is mapped, and a channel still never carries `operator`. `answerable` is
     computed at sending for the buttons and again at the answer ((4).2); the workflow's
     bound ((4).2) is what guarantees the outcome. **An answer is offered only if it ends the
     stay:** its `next` target, with `@origin` resolved to the state the item came to the
     decision from, must not be the person-owned state the item is in. On main, `resume`
     from `escalated` targets `@origin`, which is `escalated` itself: it would return the
     item to the same stay with its original deadline, the question unanswered and the
     unanswered withdrawal of SY-DEC-019 still armed. So `resume` is **not offered in an
     escalated stay**; there "approve / carry on" is the answer that sends the work on,
     `recheck` (check the branch as it is) or `rebuild`, and a later person-owned state
     whose approval is a real answer (a manual-approval gate) brings its own answer and
     label with it. Each offered answer gets a label (rebuild as "Rebuild", recheck as
     "Approve / recheck", wait as "Hold", resume, where it ends the stay, as "Carry on",
     withdraw as "Withdraw…") and the `mode` of (4).3. An escalation question whose answers are named options offers
     those options, each mapped to one of these answers ("answer a question"). The
     notification also carries the console link, always.
  3. **Dedup per item and state:** one notification per (item, state, stay) per recipient
     address, the stay named by the ledger `seq` of the transition Event that entered the
     state ((2).1), never by the escalation Event's. **Every discovery path resolves to that
     key:** the SSE stream and `listEvents` deliver both Events, and the dispatcher passes
     either `seq` to `prepareNotifications`; the API resolves an escalation Event to its
     transition Event (same item, the id without its `-escalation` suffix) and prepares for
     that `seq`, so whichever of the two arrives first prepares the group and the other is
     answered 200 with the same group; an escalation Event whose transition Event is not the
     open stay's entering Event prepares nothing, and a capacity escalation (an episode id,
     no person-owned state) never resolves to a stay. Reconciliation (`listUnpreparedStays`,
     (5).2) returns the open stay's entering transition `seq` from the item record, and the
     outbox row of (5).6 is written in the transition Event's transaction and names that
     `seq`; no path keys on the escalation Event.
     **A stay is logical:** it begins with the Event that enters the person-owned state from
     another state and ends when the item is in another state with no return to the
     interrupted stay pending, or when a new entering Event begins a new stay. A request
     interrupts the stay with a decision pass (the item workflow's decision is a pass, not a
     stay, `src/sortyard/kernel/item.py`), and when the request changes nothing the
     interrupted stay carries on with its deadline: that is **the same logical stay**,
     whatever the pass recorded on the timeline. The API keeps, per item, the open logical
     stay's entering `seq`; an Event that records a pass or the resumption of an interrupted
     stay is not an entering Event, and `prepareNotifications` for it answers that no stay
     began there and prepares nothing. The
     notification group's id is fixed by that key (`notify-<digest of item, state and
     seq>`), as SY-DEC-014 fixes a triage item's id by its run, so a restarted dispatcher, or
     two, re-reading the stream prepare one group (the API answers 200 to the same prepare, (5).2). A
     request the table answers that resumes the same stay writes no new Event (SY-DEC-015) and
     so sends nothing. A *new* stay in the same state (a second escalation) sends again: it is
     a new question.
  4. When the logical stay ends ((2).3; a decision pass that resumes the stay ends nothing),
     the group expires at once ((4).4: the API refuses an answer whose stay has ended, and
     the workflow refuses one that reaches it late, (4).2).
     **The edit crosses the port as its own delivery work:** when a group ends (answered,
     expired, or the logical stay ended), the API, in the transaction that ends it, writes
     an `edit` delivery row, `pending`, beside each `sent` delivery whose channel has `edit`,
     carrying the stored `DeliveryRef` and the `NotificationUpdate`, which says only that
     the question is closed and links the console ((1).1). The dispatcher claims `edit` rows exactly as it claims `send`
     rows ((5).2: lease, attempts, outcome under the lease) and calls the adapter's
     `edit(ref, update)`; the buttons are removed. A channel without `edit` (email, Web
     Push) gets no edit row; its stale buttons open the console, which shows the item as it
     is. A closing edit of a message that never held content (no `fill` was ever claimed for
     its delivery, (2).5) not applied by its bound is closed, not retried for ever; a stale
     button still acts on nothing ((4).2). A closing edit of a delivery that **may hold
     content** ((2).5) removes content, so it is a content-removal edit like the `redact`
     and `strip` edits of (2).5: written as a pair, not closed by that bound, kept to their
     deadline of their own ((2).5).
     **An edit discloses nothing a recipient did not already have.** A claim hands the
     dispatcher a row's content, and the vendor call follows it by up to a lease; no check
     at the claim can cover a member's project access revoked in that interval, and the
     API cannot recall what the dispatcher already holds. So the edit is built to carry no
     decision: the recipient learns only that the question they were sent is closed, which
     the removed buttons and a stale press (answered with the fixed `closed` or `expired`
     text of (4).4, which also carries no outcome) would tell them anyway; what was decided and by whom is shown only in the console, under the
     reader's visibility when they read it. *Rejected:* an outcome-bearing edit ("granted
     by <name>: rebuild") re-checked at claim (the claim-to-call window above leaks it to a
     member who just lost the project); re-checking in the dispatcher just before the
     vendor call (narrows the window, does not close it, and the dispatcher is not the
     authority on access); no edit at all (stale buttons stay pressable-looking on the
     channels that can remove them).
  5. **What a sent message discloses, and the window after a recipient loses access.** A
     claim hands the dispatcher what it is to send, and the vendor call follows the claim;
     access lost between the two cannot be seen by the claim's check, and no vendor message
     can be unseen once delivered. The record therefore puts item content in a vendor call
     only where it can always be taken back, and orders the taking back after it:
     - **The first message carries no item content, on every channel.** An item `send`
       row's claim gives the dispatcher the notification id, the workspace name, the answer
       labels and the opaque `link` of (1).1, and no project, item id, title, state, reason
       or question; the adapter renders the fixed text "A Sortyard item needs your answer"
       with every answer as a `console` button (a link). For email, Web Push and a channel
       whose `one_tap` is false ((4).6) that content-free message is the whole
       notification, on every vendor surface: the question is shown only inside the
       console, under the reader's visibility when it is opened. **The Web Push service
       worker never fetches item content and never puts it in a notification:** it shows
       the payload's fixed text and opens `link` on a click, nothing more. A browser
       notification is rendered by the operating system outside the console's session (on
       a lock screen, in a notification centre and its history, mirrored to paired
       devices), stays there after the session ends or the member loses access, and Web
       Push has no `edit` to take it back, so a question fetched into it would be content
       outside the console that no redaction reaches. So a forwarded email, a mail store, a
       push service or a device's notification history, an ambiguous or duplicated send, or
       a member who has lost access holds no item content from a `send`. **A claimed `send`
       is therefore safe to deliver after the recipient loses access**: it carries nothing
       of the item (not even which project or item), and the only claim that ever carries
       item content is a `fill`, whose window and removal are bounded below.
     - **Content arrives only as an edit to a message whose `DeliveryRef` is recorded.** On
       a channel with `inbound` and `edit` (Slack, Telegram) whose current `one_tap` is
       true, recording a `send` row's `sent` outcome with its `DeliveryRef` writes, in that
       transaction, a `fill` `edit` row: the dispatcher, on claiming it, calls
       `edit(ref, notification)` with the full `Notification` (the item's title, reason and
       question, the answers with their modes, (1).1), and the adapter replaces the
       content-free message in place. A `fill` row is claimed under every check of an item
       `send` row ((5).2), the recipient's access, binding, preference, channel and
       `one_tap` included, and its claim carries `send_window` (below). Because the `DeliveryRef`
       is on record before any content is given to the dispatcher, **an ambiguous outcome
       never leaves content unredactable**: a `send` whose outcome is lost carried none (a
       resend at worst leaves a second content-free message with a console link), and a
       `fill` whose outcome is lost targets a ref the API already holds, so the redaction
       below edits it whether or not the fill was reported. An edit raises no new device
       notification on either vendor (Slack `chat.update`, Telegram `editMessageText`), so
       the only push-visible text is the fixed content-free one; the strict fake channel
       refuses a `send` carrying item content ((6).3), and each adapter's build entry
       confirms the vendor's no-notification-on-edit behaviour (Build entries 6 and 7).
     - **A hard deadline on the vendor call, on no wall clock.** Every `fill` claim returns
       `notify.send_window` (default **2 seconds**, shorter than the lease) as a duration, and
       the dispatcher measures it on its **monotonic clock from the moment it issued the
       claim request**, which precedes the claim transaction in real time: it does not begin
       the vendor call once `send_window` has elapsed since that moment, aborts any vendor
       call not answered within `notify.call_timeout` (default 15 seconds, also monotonic,
       from the call's start), and reports the attempt abandoned (`retryable`), so the row is
       claimed again and rechecked; a slow request or response only shortens its window.
       **A `fill` claim is the access check made just before the call, not a reservation
       taken ahead of it.** The dispatcher claims a `fill` row only when an adapter worker is
       free to begin that vendor call at once, one row per claim (never a batch of fills
       queued behind each other), so the API's locked eligibility check of the claim (the
       recipient's membership and project scope, the binding, the preference and the
       channel's `one_tap`, below) is at most `send_window` (2 seconds by default) older
       than the moment the call begins; a worker that cannot begin within it abandons the
       attempt, and the next claim checks access again. A revocation that commits before a
       fill's claim closes it `ineligible`; one that commits after can only meet a call
       that was cleared by the API at most `send_window` earlier, the same position as a
       message already on the wire when the change is made.
       **No bound of this record is a wall-clock reading, the dispatcher's or the
       database's:** neither the fill's deadline nor the time the edit that must follow it
       may begin is stored or compared as a timestamp, so a dispatcher or database clock that
       is slow, fast or stepped forward or back moves neither. The content of a `fill` claim
       reaches the vendor, if at all, within `send_window` plus `call_timeout` of the claim,
       which `notify.vendor_settle` (default 60 seconds, required to exceed `call_timeout` by
       at least `notify.settle_margin`, default 30 seconds, the allowance for a monotonic
       clock's rate error over the window and for the vendor's own queueing) bounds: every
       fill attempt lands, if at all, within **`notify.fill_hold`** = `send_window` plus
       `vendor_settle` of its claim, in elapsed time.
       **The durations a fill runs on are the claim's, not anyone's configuration at the
       time of the call.** The `fill` claim response carries `send_window`, `call_timeout`
       and the resulting `fill_hold` as the API computed them from the settings it held at
       that claim; the dispatcher enforces the claim's `send_window` and `call_timeout`,
       never its own configured values, and the API refuses to start or reload with
       `vendor_settle` less than `call_timeout` plus `settle_margin`. So a reload of either
       service between a claim and its call changes nothing about that attempt.
       **The elapsed clock counts suspension.** "Monotonic clock" in this record means a
       clock that never steps **and keeps counting while the host is suspended**: on Linux,
       where the image runs, `CLOCK_BOOTTIME` (`time.clock_gettime(time.CLOCK_BOOTTIME)`),
       **not** `CLOCK_MONOTONIC`, which is what Python's `time.monotonic()` reads and which
       stops while the host sleeps. A dispatcher suspended after its pre-call check and
       resumed later would otherwise see a few seconds elapsed where minutes or hours have
       passed, begin or finish the fill call after the trailing edit of (below) has landed,
       and restore the content the edit removed. The dispatcher reads `CLOCK_BOOTTIME` for
       every bound of this record (the fill's `send_window` and `call_timeout`, the trailing
       row's `fill_hold`) and refuses to start where it is not available; the API reads the
       same clock for the one elapsed bound it keeps (an access change's wait for
       in-flight fills, below) and refuses to start without it, so a suspended API host
       answers that change late, never early. Both clocks run
       while only the process is stopped (`SIGSTOP`, a cgroup freezer, scheduler
       starvation), so such a stop is counted either way. A stop that falls between the
       pre-call check and the moment the request leaves the process is not prevented by any
       check made before it, so the dispatcher **reads the clock again when the call returns
       or is aborted**: if more than `send_window` plus `call_timeout` has elapsed since it
       issued the claim request, the attempt may have reached the vendor after its window,
       and the dispatcher reports it `overran` (whatever the vendor answered). The API, in
       the transaction that records `overran`, treats it as a fill landing now: for every
       content-removal row already written for the delivery ((2).5 below) it writes a new
       trailing row of the same edit, so a removal that the late fill may have overtaken is
       applied again after it. **An `overran` report is never dropped:** the API accepts it
       for the attempt's claim whatever has happened to the row since (its lease lapsed, it
       was claimed again, closed `ineligible` or its delivery redacted), since the late
       landing is a fact about the vendor, not about the row; the dispatcher keeps an
       unrecorded `overran` in memory and retries it, claims nothing while one is
       unrecorded (it reports itself not ready), and on shutdown waits for it to be
       recorded before it exits.
       **An `overran` is applied by the process that made the late call, whatever the
       channel's state.** The channel may have been drained in the meantime (its removal
       rows applied, recorded `drained`, and deleted from both lists), so no other
       dispatcher may hold its adapter. But the dispatcher reporting `overran` made the call
       with that adapter and still holds it: **a dispatcher never unloads an adapter, on a
       reload or otherwise, while it holds an unrecorded attempt or an unrecorded `overran`
       of its channel, or an open trailing row bound to it (below)**, and it holds the
       adapter's secrets in memory for that long. When the channel is recorded `drained`
       **or `drained_reopened`** (any state in which it is absent from both lists), the API,
       in the transaction that records the `overran` (which locks the channel's state row),
       writes the new trailing rows **bound to the reporting dispatcher instance** (claimable
       only by it) and records the channel `drained_reopened`; the dispatcher claims and
       applies them, each after its whole `fill_hold`, before it reports ready again or exits
       on shutdown. Every late report is handled so, the first and each later one, from the
       same instance or another: a second `overran` arriving while the channel is already
       `drained_reopened` binds its rows to its own reporter, never leaves them unbound or
       bound to the first. Other dispatchers treat `drained_reopened` as `drained` for the
       configuration check (it stops none of them), and the API records the channel `drained`
       again only in a transaction that leaves **no content-removal row of the channel open
       and no delivery of it that may hold content** (the same condition that drains a
       `draining` channel, above), whichever instance a row is bound to; the state is
       derived under the channel row's lock from the channel's open rows and from its
       deliveries that may hold content, never from the rows of one report and never from
       the open-row count alone, so one instance finishing cannot end the state while
       another's bound rows are still open, and **a row closed `redact_failed` never drains
       a channel**: it closes the row, but its delivery still may hold content (no trailing
       row of it was applied or closed `gone`). On a `drained_reopened` channel such a
       close keeps the channel `drained_reopened` (the bound instance's duty for that row
       ends, so it may report ready, but the state does not), and the API raises an
       operator alert, written to the AuditLog, naming the channel and each delivery still
       holding content (whether a delivery still may hold content is read at its current
       landing count, below, so another reporter's row applied earlier for the same
       delivery does not clear it); on a `draining` channel the close keeps it `draining`, every
       dispatcher keeping its adapter, with the same alert. Either is settled only by an
       operator: the channel's name put back in (or kept in) `notify.draining_channels`
       with a re-run of its removal sweep (the recording of `draining` writes a new `strip`
       pair, with a new `notify.redact_deadline` and attempt count, for every delivery that
       may hold content, the failed ones included), or named in `notify.abandon_drain`,
       which closes its open rows `redact_abandoned` and records each delivery that may
       still hold content **`content_abandoned`** at its current landing count (written to
       the AuditLog with the delivery, recipient and count), the only record besides an
       applied or `gone` row that ends "may hold content"; the channel is recorded `drained`
       in that transaction. The abandonment accepts only the content landed by then: an
       `overran` recorded afterwards for an abandoned delivery raises its count, so it may
       hold content again, its new trailing rows are bound and applied as above, and the
       channel returns to `drained` only when they clear it or a new abandonment names it.
       Should the reporting process die before applying them,
       the rows stay open on a channel no adapter is loaded for: the API raises an operator
       alert naming the channel and writes it to the AuditLog, and the channel's name put
       back in `notify.draining_channels` (the API then records it `draining` and any
       dispatcher applies the rows) or in `notify.abandon_drain` (closed
       `redact_abandoned`, recorded) settles it. *Rejected:* binding only the rows of an
       `overran` that finds the channel `drained` (the second late report, finding it
       `drained_reopened`, would write rows no loaded adapter is bound to claim, and the
       first instance's rows being applied would record the channel `drained` with those
       rows still open); deriving `drained` from the open-row count alone (a reporter's
       trailing row closed `redact_failed` on a message still holding content would count
       as settled, and the last other row applied would record the channel `drained`, letting
       it leave both lists and its adapter be unloaded with that content unremoved and no
       record accepting it); treating `redact_failed` as an acceptance of the content (it is
       a failure raised to operators, not their decision; only `notify.abandon_drain`
       records the acceptance); refusing an `overran` for a
       drained channel (the late content would stay with no removal written); re-recording
       the channel `draining` (every dispatcher whose lists no longer name it would stop or
       turn not ready, halting every channel's notifications for one late call); holding
       `drained` until every fill claim of the channel has reported (a dispatcher killed with
       a claim open never reports, so a drain would never end without an abandon). What is left is a process killed outright after a late
       landing and before its `overran` is recorded (or, on a drained channel, before its
       bound trailing rows are applied); the record accepts it, as it accepts the pause. What no check can see is a host or virtual machine whose
       clock does not advance while it is paused and is not corrected on resume; the
       dispatcher is deployed only where the guest clock catches up on resume (a Kubernetes
       pod is never suspended; a VM live migration under `kvmclock` resumes with
       `CLOCK_BOOTTIME` advanced), and how the chart states that requirement is Build entry
       4's open point. *Rejected:* `CLOCK_MONOTONIC` / `time.monotonic()` (stops during
       host suspend, so a suspended dispatcher undercounts its window and its fill can
       land after the edit that should follow it); a wall clock (steps); relying on the
       pre-call check alone (a stop after it is unbounded).
     - **Claims and access changes serialize on the same guard rows as taps.** The claim of
       an item `send` or `fill` row locks the binding, the recipient's membership (role and
       project scope) and the API's recorded channel setting `SELECT … FOR SHARE` and runs
       its eligibility checks under those locks, as an answer submission does ((4).2);
       every operation that removes a member, narrows their role or project scope, revokes
       or removes a binding, or records a channel removed or turned to `one_tap = false`
       first writes the guard row it changes (an `UPDATE`, which waits for any claim holding
       its share lock to commit) and only then, in a later statement of the same
       transaction, runs the sweep below. Under read committed either the change commits
       first and the claim's locked re-read closes the row `ineligible`, or the claim commits
       first and the sweep sees it claimed; no claim can read the old access and escape a
       sweep that should have covered it.
     - **An access change completes only once no fill cleared before it can still begin.**
       The commit of the guard row stops every later claim, but a `fill` claimed just
       before it may begin its vendor call up to `send_window` after its claim request. So
       the operation that removes a member, narrows their role or project scope, or revokes
       or removes a binding is **not complete at its commit**: after the commit, and only if
       its sweep found a `fill` **attempt** of the recipient's deliveries that its own
       claimant has not reported (read from the `delivery_attempt` records of (5).2, not
       from the row's current state: an attempt whose lease lapsed, early or not, and was
       closed `lease_lapsed`, or whose row was since claimed again, returned to `pending`
       or closed `ineligible` by this very sweep, still counts, since its dispatcher may
       still be inside its `send_window` and begin the call), the API waits
       `send_window` (the longest any such attempt was handed, recorded on the attempt) plus
       `notify.clock_margin`
       (default 1 second, the allowance for the rate difference between the API's and the
       dispatcher's elapsed clocks over the window), measured on the API's `CLOCK_BOOTTIME`
       from the commit, or until every such attempt has been reported by its own claimant
       (whichever is sooner),
       and only then answers the request, records the change **effective** in the AuditLog
       (the commit time and the effective time both) and shows it done in the console. The
       wait is bounded by `send_window` (2 seconds by default) and never by a vendor or by a
       dispatcher that does not report. Every claim's request was issued before its claim
       transaction committed, which precedes the guard row's commit, so by the effective
       point every such fill has begun its call or will never begin it (its window measured
       on the dispatcher's boot clock has passed): **no vendor call carrying content begins
       after an access change is effective.** What a call begun before that point carries is
       a message already on the wire when the change takes effect, removed by the trailing
       redaction below; a dispatcher stopped between its pre-call check and the request
       leaving the process is the `overran` case above. The console reads, answer
       submissions and claims refuse the recipient from the commit; only the operation's
       answer and its "effective" record wait. *Rejected:* answering at the commit (a fill
       cleared just before it could begin its call after the requester was told access was
       gone); holding the commit itself until in-flight fills report (rejected below: it
       waits on a vendor or on a dispatcher that never reports); a dispatcher-side re-check
       before the call (below); waiting only for a `fill` row currently claimed and
       unreported (a forward step of the database clock lapses a lease early and the row
       returns to `pending`, then this sweep closes it, so no wait is taken while the
       lapsed claim's dispatcher may still begin its call within its window); bounding which
       unreported attempts count by their database claim time (the same clock step would
       exclude the very attempt at risk; the wait is bounded by `send_window` in any case,
       so an attempt of a dispatcher that died long ago costs an access change at most that
       bound).
     - **Redaction on access loss, ordered after the content.** The sweep, for the
       recipient's deliveries (the binding revoked or removed, or the principal's for items
       they may no longer see) on a channel with `edit`: closes every `pending` `fill` row
       `ineligible`; writes a `redact` `edit` row, carrying the fixed closed notice of
       (2).4's `NotificationUpdate`, for every delivery whose `DeliveryRef` is recorded
       (filled or not, the fill reported or not); and marks every claimed, unreported `send`
       row `redact_on_report`, so that recording its `sent` outcome writes a `redact` row and
       no `fill`. A `redact` row is **not** subject to the recipient's membership or binding
       (it removes content; it discloses none), and needs only the stored `DeliveryRef`,
       which the channel's bot can edit whatever the binding's state.
     - **An edit of a delivery never overtakes any fill that may still land, and the wait is
       elapsed time, not a due timestamp.** A fill attempt can reach the vendor after its
       outcome is reported: an attempt the dispatcher abandoned at `call_timeout` and
       reported `retryable`, one whose lease lapsed, or an earlier attempt of a fill whose
       later attempt was reported `sent`, may each still be applied up to `fill_hold` after
       its claim. So the bound is kept per delivery, not per unreported claim: each delivery
       records **`fill_claimed`**, set by its first `fill` claim in the claim's transaction
       (which locks the delivery row) and cleared by no outcome (not `sent`, not
       `retryable`, not a lapsed lease), and **`fill_hold_granted`**, the longest
       `fill_hold` any of its fill claims was handed (as a duration, computed from the
       settings the API held at that claim, above), raised by each fill claim in the same
       transaction and never lowered, so a reload that shortens `send_window` or
       `vendor_settle` after a fill was claimed under the longer values cannot shorten the
       wait that must follow that fill. Every `redact`, `strip` (below) or closing edit row
       is written in a transaction that locks the same delivery row, and a `fill` row is
       never claimed once any such row exists for its delivery (it is closed `ineligible`),
       so every fill claim of the delivery precedes that write in real time. When
       `fill_claimed` is set the edit is written twice: one row claimable at once, and a
       **trailing** row, also claimable at once, whose claim carries as its hold the
       greater of the delivery's `fill_hold_granted` and the current `fill_hold` (read at
       that claim, so a fill claimed under any earlier configuration is covered) as a
       duration, and a lease of that hold plus `call_timeout` plus the ordinary lease; below,
       "`fill_hold`" of a trailing row means that hold. The
       dispatcher that claims the trailing row waits `fill_hold` on its monotonic clock from
       the moment it received the claim response (after the row's write, so after every
       fill claim of the delivery) and only then begins the edit call. A crash, a retry or a
       lapsed lease (one lapsed early by a database clock stepped forward among them) is a
       new claim that waits the whole `fill_hold` again, never a remainder, so a failure can
       lengthen the wait and nothing can shorten it. Whatever order the vendor applies every
       fill attempt and the first edit, the trailing edit lands after all of them. Each
       delivery keeps a **landing count**, raised by one, under the delivery row's lock, by
       every `fill` claim of it and by every `overran` recorded for it (each a landing that
       may put content in the message); every trailing row records the count at its write,
       and a `content_abandoned` record records the count it accepts. A delivery **may hold
       content** from its first `fill` claim until a trailing row **written at its current
       landing count** is applied or closed `gone` (its content then **cleared**), or until
       `notify.abandon_drain` records it `content_abandoned` **at its current landing
       count** (the content accepted, not cleared); a row closed `redact_failed` ends
       neither, and a later landing undoes both: an `overran` recorded after a delivery was
       cleared or abandoned raises its count, so it **may hold content again** until a
       trailing row written by that report (or later) is applied or `gone`, or a new
       `notify.abandon_drain` accepts the new count. A trailing row written before the
       latest landing ends nothing, whether applied or not (it may have landed before the
       late fill), nor does an abandonment recorded before it (it accepted content that
       was there then, not content that landed after); the count, not a clock, orders
       them, since it moves only under the delivery row's lock. A delivery with no `fill`
       claim never held content. *Rejected:* `content_abandoned` as a delivery-wide terminal
       marker (an `overran` after the abandonment writes new trailing rows, and should they
       close `redact_failed` the delivery would still read as accepted, so the channel would
       be recorded `drained` with content no operator accepted); clearing a delivery by any
       of its trailing rows applied (on a `drained_reopened` channel one reporter's row,
       written before a second reporter's late landing, applied, and the second's row closed
       `redact_failed`, would read as cleared with the late content left); *also rejected:* a due time on the database clock (a
       claim's database reading plus `send_window` plus `vendor_settle`, the trailing row
       claimable from it): the fill is bounded in the dispatcher's elapsed time and the due
       time in database wall time, so a forward step of the database clock after the claim
       makes the trailing edit due, and applied, before a fill still in flight lands;
       retaining only `fill_claimed` and computing the hold from the configuration at the
       time the edit is written (a reload between the fill claim and the edit would hand the
       trailing row a shorter hold than the fill was granted).
     - **A content-removal edit keeps its own deadline.** A `redact` or `strip` row, or a closing
       edit of a delivery that may hold content (each row of a pair), is **not** closed by
       the notification's `expires`, the group's end, the closing edit's bound of (2).4 or the
       per-delivery attempt limit of (5).2, any of which could otherwise close the trailing
       row before its hold ends or before it lands. It is retried with backoff until it is
       applied, or until the vendor answers that the message no longer exists (closed
       `gone`: nothing is left to read), or until it has **both** passed
       `notify.redact_deadline` (default 7 days) after it was written **and** recorded at
       least `notify.redact_min_attempts` (default 20) attempts that reached the vendor's
       answer or the claim's `call_timeout` and failed, each for a trailing row only after
       its whole hold elapsed; a row that meets both is closed `redact_failed`, written to the
       AuditLog with the delivery and recipient, and raised to the deployment's owners and
       admins as an operator alert; its delivery still may hold content, so a channel with
       such a delivery is never recorded `drained` until an operator re-runs its sweep or
       abandons it (the drain rule below). The deadline is a database wall-clock reading and the
       attempt count is not, so a database clock stepped forward (or a dispatcher outage
       that let the days pass unclaimed) cannot close a removal row, the trailing one
       included, before it has been tried after its hold; a claim made before the row met
       both conditions is carried through its wait and its call, never cut off by them. Only
       a row's own `gone`, applied or `redact_failed` closes it: the first row of a pair
       answered `gone` does not close the trailing row, which still waits and tries (the
       vendor answers `gone` again if the message is truly gone). A blocked bot, a revoked
       vendor token or a vendor outage is retried, not taken as `gone`. *Rejected:* closing
       removal rows by the notification's `expires` or the ordinary retry limit (they end
       before the trailing hold, so the removal could expire before it was due); a deadline
       on wall time alone (a forward clock step or an outage closes it untried).
     - **A channel taken out of service keeps its adapter until its content is removed.**
       `notify.channels` names the channels that send; an adapter is loaded from the same
       entry-point group for a second list, `notify.draining_channels`, and a channel is
       taken out of service by moving its name from the first to the second, not by
       deleting it. For a draining channel the dispatcher loads the adapter and its
       secrets but uses it only for `redact`, `strip` and closing `edit` rows: it claims no
       `send`, `fill` or `bind` row for it, and passes any press its inbound endpoint
       verifies to the API, which answers `console_only` ((4).6). The API records the
       channel `draining` when it reads it there (the recording that runs the removal sweep:
       its `pending` fills closed, its claimed unreported `send` rows marked
       `strip_on_report`, its `valid` answer authorizations cancelled ((4).2), and a `strip`
       pair for every delivery of the channel whose `DeliveryRef` is recorded and that may
       hold content, **whatever its group's state**: open, used, expired or its stay ended,
       since a group's closing edit may still be pending, retrying or abandoned when the
       channel leaves service), and `drained` once no content-removal row of it is open and
       none of its deliveries may hold content.
       **A channel removed from configuration directly is drained, not dropped.** The API
       records every channel it reads in `notify.channels` as `enabled`. When it reads its
       configuration (at start and on reload) and a channel it records `enabled` is named in
       neither list, it records the channel `draining` in that transaction exactly as if it
       had been moved to `notify.draining_channels` (the same sweep), or `drained` at once
       when none of its deliveries may hold content and no content-removal row of it is open.
       The dispatcher reads the API's channel records, not only its own lists, at start, on
       every reload of its configuration and on every claim cycle: **any** channel the API
       records `enabled` or `draining` (anything but `drained`, whether or not it holds
       content at that moment) that the dispatcher's configuration names in neither list
       stops the dispatcher at start and fails a reload (the running adapters are kept,
       never unloaded by a reload), naming the channel and its open rows, as an unknown
       adapter name does (Build entry 1), whichever of the API and the dispatcher reads the
       new configuration first; found on a claim cycle (another API replica re-recorded it
       during a rollout), it marks the dispatcher not ready and raises an operator alert. The
       check is on the record's state and not on "holds content now", because an `enabled`
       channel with nothing filled yet can gain content from a `fill` claimed by a replica
       still on the old configuration while the new one runs without the adapter, after
       which no running dispatcher could apply the sweep's removal rows. So a channel leaves
       both lists only in the order enabled → `notify.draining_channels` (or the API's own
       direct-removal sweep above) → `drained`; the only way past the check is `notify.abandon_drain`
       naming the channel, which closes its open rows `redact_abandoned` and records each
       of its deliveries that may still hold content (one whose removal row closed
       `redact_failed` included) `content_abandoned` at its current landing count, each written to the AuditLog: an explicit, recorded acceptance that the content landed so far stays (a later `overran` makes the delivery hold content again, (2).5) (for a vendor
       workspace or bot that no longer exists). A channel may leave both lists once the API
       records it `drained`. *Rejected:* trusting the deployer to move a channel through
       `notify.draining_channels` (a channel deleted from `notify.channels` directly would
       unload its adapter with content left in its messages and no sweep run); checking
       only at dispatcher start, or only for channels holding content at that moment (a
       reload, or a fill claimed by an old replica during a rollout, would leave content no
       running dispatcher can remove).
     - **Turning a channel's `one_tap` off strips its content too** ((4).6): the
       transaction that records it closes the channel's `pending` `fill` rows and writes a
       `strip` `edit` pair (for an open group the content-free rendering above, the question
       still open and answered in the console; for an ended group the closed notice of
       (2).4) for every delivery of the channel whose `DeliveryRef` is recorded and that may
       hold content, **whatever its group's state**, ordered as above and kept to the same
       deadline. **The selection is "may hold content", not "filled" and not "open":** a
       delivery is stripped whether its fill was applied, is claimed, was reported
       `retryable` after an abandoned call (its row back to `pending` and closed by this very
       transaction) or lapsed, because any fill attempt begun may still land within
       `fill_hold` and the row's status cannot say whether one did; and whether its group is
       open or has ended, because a group's closing edit may not have been applied yet (still
       retrying, or for a delivery that never held content, closed by its bound), and an
       ended group's message is as readable as an open one's. A claimed, unreported `send` row of the
       channel is marked `strip_on_report`, so recording its `sent` outcome writes no
       `fill` (its content-free message needs no strip). The drain sweep of a channel
       taken out of service selects the same way. *Rejected:* stripping only deliveries
       with a claimed or applied fill (a fill reported `retryable` after a timed-out call is
       neither, yet its vendor call may still be applied after the setting changes);
       stripping only deliveries of open groups (a group ended while its closing edit was
       unapplied would keep its content in the channel after the setting changed or the
       channel was drained).
     **The residual, recorded:** on Slack and Telegram, a member who loses access may read a
     message filled before the change is effective (above), including one filled by a
     `fill` **claimed** before its commit (the claim committed first under the guard rows'
     share locks, so the sweep found it claimed; its vendor call begins, if at all, before
     the change is effective, since the operation waits out the `send_window` of every
     fill attempt its claimant has not reported, a lapsed one included, and
     lands up to `fill_hold` after the claim), until its `redact` edit is applied, which is one claim cycle for
     a reported fill and at most `fill_hold` after the redaction is written for any attempt
     that may still land, retried with backoff up to `notify.redact_deadline`. No `fill`
     claimed after the change commits carries content (its locked re-read closes it
     `ineligible`), and no `send` ever does; so the exposure is bounded in elapsed time by
     `fill_hold` plus one claim cycle and ends with the trailing `redact` applied after the
     late fill. That is the same exposure as a message read just before the revocation,
     which no revocation recalls (the dispatcher-side re-check before the call is rejected
     below). *Rejected* as well: holding the revoking transaction until every claimed
     fill's hold has passed (an admin's removal of a member would wait on a vendor, and a
     dispatcher that never reports would block it). A vendor that applies a request
     more than `vendor_settle` after the dispatcher abandoned it is outside what any sender
     can order, and a message a vendor will not let the bot edit for the whole deadline
     (the bot blocked, the workspace gone) or a drain the deployer abandons stays readable;
     the record accepts these, each recorded in the AuditLog and raised to the operators.
     *Rejected:* sending content in the first message and redacting by the recorded ref (a
     send whose outcome is lost leaves content at the vendor with no ref to edit, and Slack
     and Telegram offer no idempotency key or bot-side search to find it again); content-free
     messages on Slack and Telegram for good (a one-tap answer to a question the presser
     cannot read is a blind answer); a dispatcher-side access re-check before the vendor
     call (the dispatcher is not the authority on access, and the API's check made at the
     claim is already at most `send_window` before the call begins; a second round trip
     would move the check later by one network round trip and leave the same form of
     window between it and the call); a `send_window` of tens of seconds with fills
     claimed in batches ahead of free workers (the access check could then be half a
     minute older than the call that discloses the content); a fill deadline
     stored as a database timestamp and compared with the dispatcher's wall clock (a
     dispatcher clock behind the database's would begin a vendor call after that deadline
     and land a fill after the trailing redaction; NTP alone bounds the offset only by operations' discipline, and a stepped
     clock breaks it at once); one redact row
     claimed at once with no second pass (an in-flight fill landing after it would restore
     the content); a second pass only for a fill claimed and unreported (an attempt
     reported `retryable` after an abandoned call, then closed by the sweep, may still land
     after the first redaction); redactions under the delivery's ordinary expiry and
     attempt limit (the trailing pass, held `fill_hold`, could be closed before its hold
     ends, and a vendor outage near `expires` would leave content for good); unloading a
     channel's adapter with its removal from `notify.channels` (its redactions could never
     be applied); refusing for ever to start with an undrained channel missing (a deleted
     vendor workspace would stop every channel's notifications; the abandon is explicit and
     audited instead); an unordered claim and sweep (a claim reading the old membership
     while the sweep reads the row as still `pending` would let content through
     unredacted); holding every send until the next revocation sweep (delays every
     notification for a rare case and still cannot close the window); no redaction (a
     message filled in the window, and every earlier one, would stay readable to a removed
     member for good); the Web Push service worker fetching the question into the browser
     notification (the operating system keeps it outside the console session, on lock
     screens and in notification history, where no edit or redaction reaches).
  6. **The failure scenarios the review raised, each closed by a rule of this record** (a
     map, not new rules; each names the test that holds it):
     - *A claimed delivery, and the recipient loses project access before the vendor
       call.* A `send` carries no item content on any channel ((1).1, (2).5), so
       delivering it after the loss discloses nothing, and its `link` resolves to not-found
       for anyone who may not see the item. Only a `fill` carries the title, reason and
       question; its claim and the access change serialize on the guard rows ((2).5), so a
       fill claimed after the change is closed `ineligible`, and one claimed before it is
       removed by the sweep's trailing `redact`, which waits that fill's `fill_hold` and
       lands after it (the residual of (2).5). The fill's claim is that access check, taken
       one row at a time when a worker can call at once, so the call begins at most
       `send_window` (2 seconds by default) after access was last confirmed. Tests: Build entry 3 (a `redact` due after
       an in-flight fill is applied after it) and Build entry 4 (claim and revocation
       ordering).
     - *The vendor accepts a Slack or Telegram message but its outcome (and so its
       `DeliveryRef`) is lost.* What was accepted was a content-free `send`; content is
       written only by a `fill` row, which exists only once the `send` row's `sent`
       outcome and `DeliveryRef` are recorded, and which edits that recorded ref; a `fill`
       whose own outcome is lost targets a ref the API already holds, so the `redact` or
       `strip` edits it whether or not the fill was reported. An orphaned first message
       stays content-free for good and is never filled. Test: Build entry 3 (a crash after
       an ambiguous send leaves two content-free messages and no item content; a `fill`
       only by `edit` of a recorded ref).
     - *A channel set `one_tap = false` still discloses content.* The setting is a content
       setting, not only a button setting ((4).6): no `fill` row is written or claimed for
       the channel (the claim locks and re-reads the recorded setting), so its messages
       stay the content-free text, and recording the setting strips every delivery that
       may hold content, whatever its group's state ((2).5). Tests: Build entries 4, 6 and
       7 (with `one_tap = false` the message stays content-free).
     - *A dispatcher suspended between its pre-call check and the vendor call restores a
       removed fill.* Every elapsed-time bound is read on `CLOCK_BOOTTIME`, which counts
       suspension, never `CLOCK_MONOTONIC`; the clock is read again when the call returns
       and an attempt past `send_window` plus `call_timeout` is reported `overran`, which
       writes a new trailing removal after it ((2).5), a report the dispatcher retries until
       it is recorded, claiming nothing meanwhile, and the API records for the claim
       whatever has become of the row. Tests: Build entry 3 (the fake boot clock moved on
       and the fake `CLOCK_MONOTONIC` not: the fill is never sent; an `overran` refused at
       first is retried and recorded for a row closed since).
     - *A reopened drain's trailing row closes `redact_failed` and the channel is recorded
       `drained` with content left.* A channel is recorded `drained` only when no
       content-removal row of it is open **and** no delivery of it may hold content, and a
       row closed `redact_failed` leaves its delivery holding content, so the channel stays
       `drained_reopened` (or `draining`) with an operator alert naming the delivery, until
       a re-run sweep removes the content or `notify.abandon_drain` records it
       `content_abandoned` ((2).5). Whether a delivery still holds content is read at its
       landing count: only a trailing row written at or after its latest landing (a fill
       claim or a recorded `overran`) clears it, so one reporter's row applied for the same
       delivery before another's late landing clears nothing. Test: Build entry 3 (two
       reporters' rows for one delivery, the second written by a later `overran`, the
       second closed `redact_failed` and the first applied, leave the channel
       `drained_reopened`).
     - *An `overran` lands after `notify.abandon_drain` accepted a delivery's content.* The
       abandonment accepts the content at the delivery's landing count; the `overran` raises
       the count, so the delivery may hold content again, its bound trailing rows are
       written and the channel is recorded `drained_reopened`, and should they close
       `redact_failed` the channel stays there with an operator alert until a re-run sweep
       or a new abandonment ((2).5). Test: Build entry 3 (an abandoned delivery, then an
       `overran` whose trailing row closes `redact_failed`: the channel stays
       `drained_reopened` and is not reported `drained`).
     - *A deployer's table maps a one-tap answer name to a destructive transition.* The
       one-tap class is a set of transitions in the item's pinned table, not of answer
       names; a tap or a stale session carries a `bound` of the one-tap pairs that table
       satisfies, the workflow applies nothing outside it (`outside_bound`), and adopting
       a table needs a fresh second factor ((4).3, (4).5). Test: Build entry 4 (an item
       pinned to a table with `resume = "withdrawn"` is not withdrawn by a tap).

  **(3) Who receives it.**
  1. Each principal binds **verified addresses per channel** ((1).3): any number per channel,
     each an `address_binding(id, principal_id, workspace_id, channel, address, verified_at,
     revoked_at)`. An address is bound to at most one principal in an installation (a second
     binding of the same address is refused, not moved), so an inbound answer names one
     person. A binding is removed by its principal, by a workspace owner or admin (on removal
     from the workspace, SY-DEC-028 (2).3, every binding goes with the membership), and only
     by them. When the address stops answering (a hard bounce, a Slack user deactivated, a
     Telegram bot blocked, a push subscription 404 or 410) the delivery outcome the
     dispatcher reports marks the binding **`failing`**: nothing more is sent to it, the
     principal is told in the console's in-app list and by their other live bindings, and
     they remove or re-verify it. A reported failure never revokes a binding or its acting
     identity ((5).5).
  2. Each principal chooses, **per event kind, which channels** deliver it
     (`notify_preference(principal_id, workspace_id, event_kind, channels[])`); the default
     is no channel (opt-in), and the console's in-app list always shows them.
  3. Recipients of an event are the workspace's human principals who may answer the item
     (SY-DEC-028 (2).4: owner, admin and `role=member` within their project scope per
     SY-DEC-021; a `viewer` receives the notification, if they choose, with no buttons, only
     the link, through a delivery-only binding, (4).1). The run binding's principal (SY-DEC-028 (3).4) is always among them when they
     still hold the right. The system principal and acting identities other than channels
     receive nothing.

  **(4) How an answer acts.**
  1. **Two-party:** each live binding of a channel with `inbound` (Slack, Telegram) is an
     acting identity of its principal (SY-DEC-028 (2).1 and (2).5: `kind = "channel"`,
     created when the principal accepts the binding, (1).3, revoked with it), with the
     rights set `{answer_one_tap, start_stages}` **intersected with the principal's rights at
     acceptance**, `answer_one_tap` held only by a principal who may answer items (SY-DEC-028
     (2).4: owner, admin, `role=member`) and `start_stages` being SY-DEC-028 (2).4's "Start
     build, fix, review stages". The identity is never created wider than its principal
     (SY-DEC-028 (2).2 refuses that, rather than clipping it later). A principal who holds
     neither right (a `viewer`; a `filer` before SY-DEC-028's roles ship) gets a
     **delivery-only binding**: live for sending, with no acting identity, so a press from
     it is refused as a press from an address with no acting identity. A principal whose
     role later grows re-accepts the binding (with the step-up of (1).3) to get an identity;
     one whose role shrinks loses the rights at once through the intersection below. Email
     and Web Push bindings create no acting identity ((1).2). Effective rights are computed as SY-DEC-028 says,
     `principal_rights ∩ identity_rights`, at the moment of the answer, never at sending: a
     principal who lost the right since cannot answer.
     **A tap that starts work binds the run as SY-DEC-028 (3).4 says.** `rebuild` is a retry
     in that record's sense: the new stage run is bound, when the workflow creates it, to
     (the channel identity, the tapping principal), whoever started the item's earlier runs;
     a tap by another principal than the stored binding's therefore binds to the tapper and
     uses their credentials, never the earlier principal's personal one. Credential
     resolution is SY-DEC-028 (3).3 under that binding: the workspace's shared credentials
     the principal may use, or their own personal credential (an acting identity of the
     principal may use it, (3).6), within the effective rights; an unusable pin stops the
     stage before it starts with its named reason, as for a console retry. `recheck`, `wait`
     and `resume` start no stage run of their own and leave the stored binding as it is;
     the transitions that follow inherit it ((3).4). `answerable` ((2).2) offers `rebuild`
     only to a recipient whose effective rights through the channel include `start_stages`
     (so never to a `viewer`), and the outbox row carries the binding to the workflow with
     the request. A console answer binds the same way, with the session's identity.
  2. **The answer becomes `requestItemChange`, inside the API.** The dispatcher passes the
     verified `Answer` to one new API operation, `submitNotificationAnswer` (the dispatcher's
     service-account token, `notifier` role, may call it; nothing else may; a `bind`
     notification's answer takes the confirmation branch of (1).3 instead). The API, in one
     database transaction: finds the notification by `notification_id`; refuses it unless it
     is unexpired, of a group still open (neither in flight nor used), sent to exactly `answer.address`,
     whose binding is live and belongs to the principal, the item still in the group's state
     **and logical stay** (the entering Event's `seq` of (2).3), the channel still enabled
     with its current `one_tap` setting true ((4).6), with `answer.answer` among the
     recipient's `one_tap` answers and in its `answerable` set recomputed now ((2).2), and
     the press not already recorded ((4).4); records the press; marks
     the whole group **in flight** (one answer at a time; later presses are answered "an
     answer is being applied", the fixed `busy` reply of (4).4); and writes the request to an **outbox row** (request id, item,
     answer, reason `"<label> from <channel>"`, `by` with the principal's role, the stay, and
     the bound below), committed with the group's use or not at all. The workflow signal is
     sent **only after commit**, from that row, and retried from it until the engine accepts
     it (by the API answering the call and, after a crash, by a drain of unsent rows when the
     API starts and on a timer); the row is marked sent when the engine accepts the signal. So
     a rolled-back transaction sends nothing, a committed one is delivered at least once, and
     the workflow's existing once-per-request-id rule (`_Inputs` in the item workflow) makes
     a repeated signal a no-op. The request carries three fields an operator's request does
     not, and the item workflow honours them (a small change to the counted `kernel`
     package, made by `sy-notify-answer-api`):
     - **`stay`:** the stay it answers. The workflow puts the request to a decision only
       while the item is in that stay; a request that arrives, or is still queued, after the
       stay ended is recorded on the timeline as not granted (`stale`) and changes nothing,
       so a tap can never act on a later stay or a later escalation of the same item.
     - **`bound`:** the set of transitions the tap may produce, `{(answer.answer, target)}`,
       the answer with the target its one-tap pair names ((4).3), checked at submission
       against the item's pinned table. Whatever source the decision step takes (a policy
       rule that maps the request to another answer, the item's default, the table's
       default, the repeat or escalation rules), the workflow resolves the resulting answer
       to its target in the pinned table, and when that pair (answer and target) is not in
       `bound`, or the target is terminal, it applies no answer: the interrupted stay
       resumes as for a request that changed nothing, and the timeline records the request
       as not granted (`outside_bound`, with the answer and target the decision would have
       taken). The table cannot change under a queued tap: an item's pinned table changes
       only by a migration at the end of a stay (SY-DEC-040), which the `stay` check above
       already refuses. A tap therefore cannot end in `withdraw`, a gate override or any
       console-only transition, whatever the policy file, the defaults or the adopted table
       say.
     - **`authorization`:** the id of the tap's **authorization record**, written by the API
       in the submitting transaction beside the outbox row, `valid`, with the tap's
       `expires`, principal, binding and acting identity. The checks at submission hold only
       for that moment; what governs is the moment the workflow applies the answer. **A tap
       accepted but not yet applied is cancelled by any of these, committed before it is
       applied:** the binding revoked, `failing` or removed, or its acting identity revoked;
       the principal removed from the workspace, or their role or project scope narrowed so
       that `answer_one_tap` (or, for `rebuild`, `start_stages`) or the item's scope is lost
       ((4).1); the tap's channel removed from `notify.channels` or its `one_tap` turned off
       ((4).6). These are decided in commit order (below). **Expiry is not on that list and is
       not decided in commit order:** a tap is refused as expired when the consume statement
       of its authorization reads the clock at or after its effective deadline, and the record
       promises nothing about the time the consume commits (below, "Expiry is decided at the
       consume's clock reading"). Each API operation that makes one of
       the first three changes cancels, **in its own transaction**, every `valid`
       authorization of that binding, identity or principal (`valid` → `cancelled`, with the
       reason); a channel setting takes effect when the API records the setting it reads
       (at start and on reload, (4).6), and that transaction cancels the channel's `valid`
       authorizations. Expiry needs no writer.
       **Creation and cancellation serialize on guard rows.** Each authorization depends on
       four rows: the binding, its acting identity, the principal's membership (which holds
       the role and project scope) and the API's recorded setting of the channel. The
       submitting transaction locks all four (`SELECT … FOR SHARE`) and runs every check of
       (4).2 that reads them *under those locks*, then inserts the `valid` record; every
       operation that makes one of the changes above first writes the guard row it changes
       (an `UPDATE`, which takes the row lock and waits for any submission holding its share
       lock to commit) and only then, in a later statement of the same transaction, runs the
       `valid` → `cancelled` update. Under PostgreSQL's read-committed level each statement
       reads what was committed before it began, so either the change commits first and the
       submission's locked re-read sees it and refuses the tap, or the submission commits
       first and the change's cancel statement sees and cancels its record; no record can be
       created after a cancellation that should have covered it. The same order holds for a
       change whose writer is not entry 2 (a role narrowed by SY-DEC-028's operations): it
       writes the membership row before cancelling.
       **Consumption is one durable, repeatable result per request.** Before applying a
       tapped answer the workflow's decision step consumes the record through an activity,
       in one statement keyed by the request id: a `valid`, unexpired record becomes
       `applied` with `consumed_by` = the request id; an expired `valid` record becomes
       `cancelled` with reason `expired` in the same statement (unexpired and expired as
       defined below); and the statement returns
       the record's resulting state, so a retry of the same activity for the same request
       (its completion lost after the update committed) reads `applied` with its own
       request id, or the stored `cancelled` reason, and returns the same result. **The
       answer has won when the `applied` update commits:** from then no change can cancel it
       (only a `valid` record is cancelled), and the workflow applies it once the activity
       result is in its history, however many retries that takes. A record `applied` by
       another request id is refused as `cancelled` (`consumed`), which cannot happen with
       one request per authorization but is not left undefined. If the result is not
       `applied` the workflow applies no answer, the interrupted stay resumes, and the
       timeline records the request as not granted (`cancelled`, with the stored reason).
       So exactly one of a cancelling change of the list above and the answer wins, in commit
       order (both write the record's row, and the row lock orders them), and a queued hold
       can never apply after the change that should have stopped it. Expiry is the one cause
       outside that order, decided by a clock reading as the next paragraph defines.
       **Expiry is decided at the consume's clock reading; the record makes no promise about
       commit time.** No SQL statement can compare a deadline with its own commit time: the
       consume statement reads the database clock, and its commit follows. So the rule is
       stated on the reading, which is what can be implemented and tested, and nowhere does
       this record say that expiry cancels a tap "until it is applied" or "until the
       `applied` update commits". The rule: the consume runs as its own transaction of that
       one statement and treats the record as expired when the statement's
       `clock_timestamp()` is at or after the **effective deadline**, `expires −
       notify.consume_margin` (default 60 seconds); a `valid` record read before it becomes
       `applied`, one read at or after it becomes `cancelled` `expired`, and whichever the
       statement wrote is the durable result the retries described above return. A consume that
       fails or times out commits nothing, and its retry reads the clock again, so a retry
       at or after the effective deadline cancels the record. The submission check of (4).2
       and the outbox drain of an unsent row compare the same effective deadline with their
       own clock reading, so no path accepts what consumption would refuse. What expiry
       guarantees is therefore exactly: **no tap whose consume read the clock at or after
       `expires − notify.consume_margin` is applied.** It does not guarantee that the
       workflow applies an accepted tap before `expires` (the workflow applies it when the
       activity result is in its history, as for any answer), and nothing in this record
       relies on that: the API ends the group, writes its `edit` rows and refuses presses at
       `expires` by its own clock ((2).4, (4).4) whatever is in flight, which tells the
       recipients only that the question is closed; the margin makes the reading that
       accepts a tap fall at least `notify.consume_margin` before the `expires` the
       notification and the console show. What a stale application can never do is act on
       a later stay ((4).2 `stay`) or produce a console-only answer (`bound`); those are
       decided by the workflow, not by a clock. *Rejected:* `now()`
       (the transaction's start time, which makes the gap unbounded by the statement); a
       statement timeout offered as a bound on commit time (a timeout bounds the
       statement, not the commit that follows it, so the bound could not be relied on or
       tested);
       deciding expiry in the workflow from its own timer (it would put the notification's
       deadline into the counted `kernel` and race the record the same way); claiming
       commit-time exactness (PostgreSQL offers no commit-time predicate, so the claim
       could not be tested).
       **A cancellation settles an undispatched tap itself.** The transaction that cancels a
       record whose outbox row the engine has not yet accepted also, in that transaction,
       marks the outbox row `settled` (never sent again), stores the press's result as
       refused `cancelled` with the reason ((4).4), and returns the group to open, so its
       held `pending` deliveries ((5).2) become claimable again and other recipients' taps
       are taken; if the notification's own `expires` (not the effective deadline below) has
       passed the group ends instead, as (2).4 says. The outbox drain does the same for a
       row whose record has passed its effective deadline unsent: cancel with `expired`,
       settle, and **return the group to open unless the notification's `expires` has
       passed** at the drain's clock reading, ending it only then. The effective deadline
       decides only whether this one tap may still be applied; it does not end the question
       for the other recipients, whose held `pending` deliveries become claimable again and
       whose console answer stays open until `expires` (a tap in that last
       `consume_margin` is refused `expired`, as any submission past the effective deadline
       is, and its reply links the console). *Rejected:* ending the group when the drain
       settles an expired unsent tap (it would close the question up to `consume_margin`
       before `expires` and close every other recipient's held delivery unsent). A signal the engine accepted just before the row
       was settled reaches the workflow, whose consume step returns `cancelled`; reading
       back that refusal for a record already settled changes nothing. So no cancellation
       leaves a group in flight waiting for a workflow outcome that will not come. A console
       request carries no `authorization` (its session is checked when it is made, and a
       step-up's outcome by `bound`).
     **The group is used only by an answer that ends the stay.** When the workflow records
     the request's outcome on the timeline, the API reads it back: granted, the stay ends and
     the group ends with it ((2).4); not granted (`outside_bound`, a policy that grants
     nothing), the logical stay goes on (through the decision pass and back, (2).3) and the
     group **returns to open** (as it does for a tap recorded `cancelled` while its
     notifications are unexpired, or settled by its cancellation before dispatch, above),
     so a later press by any
     recipient (a retry after a refused carry-on) is still taken until `expires`. A request
     never leaves a group used while the item waits in the same stay.
     The decision policy sees it as a request from the principal's role, exactly as from the
     console. The AuditLog entry
     and ledger Event record `actor` = the channel acting identity, `on_behalf_of` = the
     principal (SY-DEC-028 (4)), the notification id, the channel and the delivery ref; the
     dispatcher's service account is recorded in the entry's detail as the transport, not as a
     party, since it relays an answer the vendor verified and decides nothing (this reads
     SY-DEC-028 (4).1, "machine tokens are actor only", as applying to what a machine does on
     its own account; no field is added). **The channel is never answered with what was
     decided.** The API reads the outcome back from the timeline, as SY-DEC-014's observer
     reads its requests back, but only to use or reopen the group (above) and to show it in
     the console and the in-app list, under the reader's visibility when they read it; the
     reply a press gets on the channel is one of the fixed, outcome-free replies of (4).4.
  3. **Which answers are one-tap.** The class is a data file in the API,
     `src/sortyard/api/notify_answers.toml`, **default deny**: an answer is `one_tap` only if
     listed. Shipped list: `resume`, `rebuild`, `recheck`, `wait` (approve, retry, answer a
     question by a mapped option, hold). Everything else is `console`: `withdraw`, and any
     answer a later table adds until it is classified. Credential changes, role changes,
     invites, standing start authorizations and overriding a gate are not item answers and
     are never offered in a notification at all; the console is their only door.
     **The class is of transitions, not of answer names.** Since SY-DEC-040 an item runs on
     the state table its project adopted and pinned at admission, and an adopted table may
     map any answer name to any state: `resume = "withdrawn"`, or `recheck = "merging"`
     (past the review and checks gates), passes the registry's validation. A list of names
     would let such a table turn a one-tap `resume` into a withdrawal or a gate override
     with no second factor. So each entry of the data file is a pair, the answer and the
     transition it must take: `resume → @origin`, `rebuild → building`,
     `recheck → checking`, `wait → waiting`, matched against the decision state's `next` in
     **the item's pinned table**, and the target must also be a non-terminal state of that
     table (or `@origin`). An answer whose target in the pinned table differs from its pair,
     or is terminal, is `console` for that item, whatever its name: it gets a console
     button, `submitNotificationAnswer` refuses a tap of it with `console_only`, and a
     session request for it needs a fresh second factor ((4).5). A project that renames
     `building` therefore loses one-tap `rebuild` until the data file lists its pair; that
     is the default-deny direction. The pairs, not the names, are what `bound` carries
     ((4).2) and what the workflow checks against the transition it would take, so a table
     cannot widen the class and a policy cannot reach a transition outside it. *Rejected:*
     the answer name alone (a configured table re-points it, above); a per-table `one_tap`
     flag on the transition (the table's author, a project admin, would then decide what
     skips step-up, and a table adopted without a fresh second factor could mark
     `withdraw` one-tap); a structural rule alone ("any non-terminal target") (it admits
     `recheck → merging`, a gate override with a non-terminal target).
     **The rule keys main's rules level 9 put in the table** ("Amended 2026-12-06: rules
     level 9, every path rule of `item.py` a table key": `review`, `probe`, `history`,
     `progress`, `slot = "release"`, and on a decision state `not-by-table` and
     `always-person`) do not change what a tap can do. A one-tap pair is checked against
     the decision state's `next` in the pinned table, and those keys choose no answer's
     target: they decide what an owner is handed, what blocks a verify round and whether
     the table may answer a decision itself, for every route into the state alike, so a
     table that loosens them (an empty `review.blocking`, a decision state without
     `always-person`) loosens the state for a console answer and an owner's outcome as much
     as for a tap, and is itself an adoption under a fresh second factor (below). Until
     the second step of that amendment, the registry adopts a level 9 table only with the
     image's rule values, so these keys cannot yet differ from the shipped ones at all.
     And because an
     adopted table or decision policy decides what each answer does, **adopting either
     through the registry (SY-DEC-040's `adoptDefinitionVersion` and the console's Settings > Workflows page) is a
     gate-override-class operation**: it needs a fresh second factor ((4).5), like the
     other operations that change what a person may make Sortyard do.
  4. **Single-use and expiring.** A group is used by its first answer the workflow grants,
     from any recipient ((4).2); later presses change nothing and get the fixed `closed`
     reply below.
     **A press is answered on the channel only with a fixed, outcome-free reply.** The reply
     `submitNotificationAnswer` gives (and the dispatcher passes to the vendor, the Slack
     response or Telegram's `answerCallbackQuery`) is one of a closed set of codes with
     fixed text, none of which carries an answer, a name, a policy reason or whether a
     request was granted: `received` ("Your answer was received; open Sortyard to see the
     outcome", for a tap accepted into the outbox), `busy` ("Another answer is being
     applied; open Sortyard or try again shortly", the group in flight), `closed` ("This
     question is closed; open Sortyard to see what was decided", the group used or its stay
     ended), `expired`, `console_only` ((4).6, with the link), and `refused` ("This answer
     can't be given from here; open Sortyard", for every refusal about the press itself: an
     address with no live binding or acting identity, an answer not in the recipient's
     one-tap or `answerable` set, a lost right). The reason of a refusal is recorded in the
     AuditLog and the press record, not sent. **The stored result of a press is that reply
     code, fixed when the press is checked and never updated with the workflow's outcome**,
     so a vendor's retry of a press, however late and whoever holds the old message then,
     gets back `received`, never "granted" or who answered. Who answered, with what, and
     whether it was granted is read only in the console, under the reader's visibility at
     the time, so an old button pressed by a member who has since lost the item's project
     (or by anyone holding their device) learns no more than the removed buttons say: the
     question is closed. *Rejected:* "already answered by <name> (<answer>)" for a later
     press and "granted" / "not granted: <reason>" for the tapper (both disclose the outcome
     to whoever presses an old button, past the reader's current visibility; re-checking
     visibility before replying has the claim-to-call window of (2).4 and a stored result
     returned to a retry would bypass it); a stored result updated with the outcome (a
     retried press would then carry it). `expires` is the earliest of: the logical stay ending ((2).3), the state's own
     limit (escalated: 24h, SY-DEC-015), and `notify.answer_ttl` (default 24h); a press after
     it is refused as expired. **Presses are deduplicated apart from the group's use.** A
     group can reopen ((4).2), so its state cannot tell a vendor's retry of a refused press
     from a deliberate new tap. `submitNotificationAnswer` records each press by
     `(channel, answer.interaction)`, unique, with the result it gave, in the transaction
     that checks it; a press already recorded returns that stored reply code and does nothing
     else, whether the group is now open, in flight or used. So a retried refused press is
     never taken as a new answer after the group reopens, a retried granted press never acts
     twice, and a new tap, which carries a new `interaction`, is checked as (4).2 says. The
     `bind` branch of (1).3 records presses the same way. Which vendor identifier is the
     `interaction` is each inbound adapter's build entry ((1).1).
  5. **No fresh second factor for a one-tap answer; a fresh one for every console answer.**
     A one-tap answer rests on the binding: the address was bound in a session with an
     asserted second factor and confirmed by possession of the address, and the one-tap
     classes can at worst move an item a step on or hold it, which a person can undo with
     the next answer (each table answer records how to reverse it). Requiring a sign-in per
     tap would make the channel a link to the console and lose the point of it. A
     `console`-mode button opens `link`; the console accepts that answer only from a session
     whose `second_factor.at` is within `notify.step_up_max_age` (default 5 minutes) and,
     when it is older, asks the auth adapter for a new sign-in and requires the new
     assertion's second factor (SY-DEC-028 (1).3). **That needs a port change, assigned
     here:** SY-DEC-028 (1).2 defines `begin(redirect_uri, state)` with no way to ask for a
     fresh sign-in. `sy-auth-adapter-boundary` (Build entry 10) adds an optional argument,
     `begin(redirect_uri, state, reauth: Reauth | None = None)`, `Reauth(max_age,
     requested_at)`, by which core asks the adapter for a sign-in that re-authenticates the
     user with a second factor no older than `max_age`; `complete` returns the `Assertion` as
     today, and core accepts it as step-up evidence only if `second_factor.asserted`,
     `second_factor.at` is at or after `requested_at` (bound to that request by `state`) and
     its `at_source` is `factor` (below), so an adapter that ignored the request cannot pass
     a stale factor off as fresh.
     **Freshness is judged only on the time a second factor was presented, never on a
     token's issuance time or a bare authentication time.** Main's OIDC evidence code fills `second_factor.at` from `auth_time` and, when
     the token has none, from `iat` (`_auth_time`, `src/sortyard/auth/evidence.py`); `iat`
     is when the token was minted, which a refresh or a silent re-issue moves forward
     without anyone presenting a factor, so a fallback `at` would let an old sign-in pass as
     a fresh one. **Nor is a generic authentication time enough.** `auth_time` says when the
     issuer last authenticated the user, not that a second factor was presented then: an
     issuer may re-prompt for a password while honouring a remembered device or an earlier
     MFA of its own session, and still report `amr` with `mfa` and a new `auth_time`, so an
     old factor would pass as fresh. Step-up therefore needs evidence that **the second
     factor itself was presented in that authentication**. `SecondFactor` gains
     `at_source: Literal["factor", "auth_time", "issued_at"] | None`, set by whoever fills
     `at`:
     - `factor` only when the issuer's configured **step-up rule** establishes that the
       factor was presented in the authentication `at` names: an issuer-specific rule in the
       adapter's evidence configuration, beside SY-DEC-028 (1).3's evidence rule and refused
       at configuration when the issuer's table row offers none, of one of two kinds: an
       `acr` (or Entra authentication-context) value **exactly equal** to one the deployer
       has configured the issuer to emit only for an authentication that presents a second
       factor every time, requested in the re-authentication (`acr_values` or a claims
       request) and present in the returned token, together with SY-DEC-028's factor
       evidence; or a provider API that reports the time of the factor's own use for this
       session (the adapter's call, made by core's request, never a token claim). A
       remembered-device or "MFA within the session" policy does not qualify, and the
       configuration names the issuer policy it relies on;
     - `auth_time` when only the authentication time was read (the `auth_time` claim, or
       the token adapter's configured `second_factor_at_claim`, which main's token adapter
       documents as when the sign-in happened, `src/sortyard/auth/token.py`, and which may
       not be set to `iat`);
     - `issued_at` when the evidence code fell back to `iat`.
     **Every freshness check of this record (the `reauth` acceptance above, the
     `notify.step_up_max_age` window below, the step-up of (1).3) accepts only an `at` whose
     `at_source` is `factor`; `auth_time`, `issued_at` or absent is no time at all: not
     fresh.** An issuer with no step-up rule configured cannot satisfy step-up: the
     operations that need it answer 403 `step_up_unavailable`, naming the missing
     configuration, rather than falling back to a weaker time, and the deployment's
     destructive and security-related actions stay with the operator token's flagged path
     (SY-DEC-028 (4).3) until it configures one. A session's
     `second_factor.at` stays as SY-DEC-028 records it for display and audit; only its
     use as step-up evidence is narrowed. A provider that returns no `auth_time` to a
     re-authentication request, or no step-up rule's evidence with it, therefore cannot
     satisfy step-up (OIDC Core requires `auth_time` when `max_age` is requested, and the
     step-up rule supplies what `auth_time` alone does not). An adapter
     with no browser flow (the token-verifying adapter) raises `NotInteractive` as it does
     for `begin` today; its sessions are refreshed by `complete(bearer_token)` with a new
     token, which counts as step-up under the same rule (its `at_source` must be `factor`,
     which for a token adapter means its configuration names a step-up `acr` the issuer
     emits only when the factor was presented, beside the authentication-time claim, never
     `iat`: a token reissued from a refresh token keeps its old `auth_time` and is not
     fresh), and its client obtains a re-authenticated token from its issuer. *Rejected:* removing the `iat` fallback from
     the evidence code (it changes what SY-DEC-028's sessions record for every sign-in, for
     a rule only step-up needs); accepting `iat` when `reauth` was requested (a provider that
     ignored `max_age` and silently re-issued would pass); requiring step-up by a fresh
     `Assertion` with `issued_at` after `requested_at` (the same flaw: issuance is not
     authentication); accepting a fresh `auth_time` with SY-DEC-028's factor evidence (the
     evidence may describe a factor the issuer remembered from an earlier authentication,
     so the time and the factor need not belong to the same ceremony); falling back to the
     session's sign-in factor when an issuer has no step-up rule (that is the stale factor
     step-up exists to refuse). How each provider is asked (OIDC `prompt=login`
     and `max_age`, issuer-specific claims challenges, re-authentication in a token issuer's
     SDK) is that entry's open point, not settled here. This step-up rule applies to every
     destructive or security-related action of the list in (4).3, whether it was reached
     from a notification or not, and **the API enforces it, not the console**: the human
     operations themselves (`requestItemChange` with an answer whose transition in the
     item's pinned table is not a one-tap pair of the data file, (4).3, the credential, role,
     invite, removal, standing-authorization and gate-override operations,
     `adoptDefinitionVersion` (a state table or decision policy, (4).3), and
     `acceptAddressBinding` when it creates an acting identity, (1).3)
     refuse a session whose `second_factor.at` is older than
     `notify.step_up_max_age` with 401 and a `step_up_required` problem, whatever client
     calls them; the console only reacts to that refusal by running the re-authentication.
     Service-account tokens cannot call these operations at all; an operator token
     (bootstrap and break-glass, SY-DEC-028 (4).3) is not a session and keeps its own
     flagged path, which this record does not widen. It adds to SY-DEC-028 and amends none of
     its decisions; the one interface change, the optional `reauth` argument of `begin`, is
     backward compatible (a call without it behaves as SY-DEC-028 says). The subscription sign-ins and `byos` removal that SY-DEC-033 opens to a workspace-wide
     operator are credential operations, so they need the same fresh second factor from an
     operator's session as from an admin's; SY-DEC-033's role matrix is unchanged.
     **Step-up is enforced on the applied outcome, not only on the requested answer.** A
     policy rule, the item's default or the table's default can turn a requested `resume`
     into `withdraw` ((4).2), so checking the request alone would let a stale session reach
     a destructive answer. Every `requestItemChange` from a human session therefore carries
     the same `bound` as a tap: with a fresh second factor (within
     `notify.step_up_max_age`), `bound` is every transition; without one, the request must
     name an answer whose transition in the item's pinned table is a one-tap pair of the
     data file ((4).3; else 401 `step_up_required`, above) and `bound` is the one-tap pairs
     that table satisfies. When the workflow's decision would apply a transition outside
     `bound` (an answer re-pointed by the adopted table included) it
     applies none, the stay resumes, and the timeline records `outside_bound` with
     `step_up_required` and the answer it would have taken; the console reads that back and
     offers the re-authentication, after which the person's request is sent again with
     the full bound. A console session and a channel tap are thus bounded by the same
     workflow check; only a session with a fresh second factor can end in `withdraw`.
  6. **Per channel, a deployer can narrow further:** `notify.channels.<name>.one_tap = false`
     makes every button of that channel a console link **and keeps item content out of
     it** (for a deployment that does not trust a channel's vendor; email and Web Push are
     console links always, (1).2). It is a content setting, not only a button setting: the
     adapter's `send` never carries content on any channel, and the `fill` is the only path
     by which a Slack or Telegram message gains the title, reason or question, so with
     `one_tap` false the channel's messages stay the content-free message of (2).5, exactly
     as an email's, no `fill` row is written or claimed for it (the claim of (5).2 locks
     and re-reads the recorded setting), and recording the setting closes its
     `pending` fills and writes a `strip` edit, ordered after any fill in flight, for every
     message of the channel whose `DeliveryRef` is recorded and that may hold content,
     whatever its group's state ((2).5). The setting is
     configuration the API reads (not a secret: the API still holds no channel secret and
     imports no adapter), and it is **enforced at the answer, on existing notifications
     too**: `submitNotificationAnswer` refuses a tap from a channel whose current `one_tap`
     is false, or which is no longer in `notify.channels`, with `console_only` (the channel
     is answered with the console link), whatever modes the notification was prepared or
     sent with; the claim of (5).2 renders a not-yet-sent notification's buttons with the
     current setting. The API records the channel settings it reads (at start and on
     reload) in the database (the guard row that claims and taps lock, (2).5, (4).2), and
     that transaction cancels the `valid` authorizations of a
     channel removed or turned off, so a tap accepted before the change and not yet applied
     is not applied either ((4).2, `authorization`). Turning it off therefore stops forged
     or genuine taps at once, without waiting for sent messages to expire. There is no setting to widen the one-tap class
     beyond the data file.

  **(5) The dispatcher is a service outside the kernel, reading the event stream through the
  API** (SY-DEC-014 pattern).
  1. `sortyard-notify`, its own Deployment (`notify.enabled`), in the package
     `sortyard.notify` (port, types, dispatcher loop, inbound HTTP endpoint, adapters): not in
     the counted packages and not in `src/sortyard/services`, which keeps only its entry
     point, so SY-DEC-014's recorded exception stays the only one.
  2. It reads `streamEvents` (SSE, the ledger `seq` as the event id) filtered to the
     escalation and person-state transitions, resuming after the highest `seq` among the
     notification groups prepared (read back through the API), so it keeps no state of its
     own; a gap is re-read with `listEvents`. **That cursor is only the fast path; discovery
     does not rest on it.** Ledger positions are assigned at insert and may become visible
     out of order (`charts/sortyard/migrations/0001_domain_and_ledger.sql`, the `event`
     table), so an Event with a lower `seq` can commit after a higher one was read and
     prepared, and a resume or gap re-read after that higher `seq` would skip it for good.
     **The API therefore reconciles by state:** `listUnpreparedStays` (a `notifier`
     operation) returns, from the API's own records in one snapshot, every item now in an
     open logical stay of a person-owned state ((2).3) whose entering Event has no prepared
     group, with that Event's `seq`. The dispatcher calls it at start, after every stream
     reconnect and on a timer (`notify.reconcile_interval`), and prepares each with the same
     idempotent `prepareNotifications`. An Event that became visible late is found by the
     next reconciliation for as long as its stay is open; one whose stay has already ended
     needs no notification (its group would expire at once, (2).4). The bound on how late
     such a notification is sent is the reconcile interval. **These routes are a prerequisite, not a
     given:** main declares `listEvents` and `streamEvents` in `spec/openapi.json` and
     `spec/PERMISSIONS.md` but the running API registers neither. `sy-notify-answer-api`
     serves both from the ledger (ordered by `seq`, `streamEvents` resuming from
     `Last-Event-ID`, `listEvents` paging by `after`), authorized as `spec/PERMISSIONS.md`
     lists plus the `notifier` role, and the dispatcher is not enabled before they are on
     main ((5).4, Build entries); at start the dispatcher refuses to run, naming the route,
     when the API answers it 404, so a deployment can never run with no event source. For each event it asks the API to **prepare**
     the group (`prepareNotifications(item, seq)`, idempotent, (2).3). The API, not the
     dispatcher, decides what is prepared: it refuses unless the item is now in a
     person-owned state entered by the Event at that `seq`, and computes the recipients from
     its own records ((3): roles, scope, preferences, live bindings) and each one's
     `answerable` ((2).2); in the same transaction it writes the group, one notification per
     recipient address and **one delivery row per notification, `pending`**. The dispatcher
     names only (item, seq); it cannot add a recipient, an address or an answer.
     **Sending is driven by the delivery rows, not by the event:** the dispatcher loops over
     `pending` deliveries (`claimDeliveries`, which gives each claimed row a lease, an
     attempt count and a lease id, so two dispatchers never hold the same row at once and a
     crashed one's rows return to `pending` when the lease lapses), calls `send`, and records
     the outcome under the lease (`sent` with the `DeliveryRef`, or the failure). A claimed
     row is returned with its target `Address`, including the binding's delivery `material`
     ((1).1), so the adapter can encrypt a Web Push message; the material is given only for
     a row the caller holds the lease on, never listed otherwise.
     **Every claim is an attempt with its own record.** The delivery row is the job (its
     kind, target, current state and attempt count); each claim also appends a
     `delivery_attempt` record (delivery, attempt number, lease id, claimed at, finished at,
     outcome `sent` with the `DeliveryRef`, `retryable`, `permanent` or `lease_lapsed`, and
     the error), written once and closed once: the outcome recorded under the lease closes
     it, and a lease that lapses unrecorded has its attempt closed `lease_lapsed` by the
     claim that takes the row next (or by the closing of the row). A `fill` attempt also
     records the `send_window` its claim was handed and whether **its own claimant has
     reported** it: a report sent under a lease that has since lapsed is still recorded on
     its attempt (`reported_late`, the outcome kept, the row not changed by it, except an
     `overran`, which acts as (2).5 says), so an access change's wait ((2).5) can tell an
     attempt whose dispatcher may still begin its call from one that has finished. The row's attempt count
     and last error are a summary of those records, never the only trace of an attempt.
     **Eligibility is checked again at every claim, not only at prepare:** `claimDeliveries`
     hands out a row only if, at that moment, it would still be prepared, and closes it
     `ineligible` with the reason otherwise, never returning it to the dispatcher; an item
     `send` or `fill` claim runs these checks under `FOR SHARE` locks on the binding, the
     membership and the recorded channel setting, so it serializes with the access changes
     and their sweep ((2).5). For an item `send` row (and a `fill` row, which also needs the
     channel's current `one_tap` true and no `redact`, `strip` or closing edit row of its
     delivery): the recipient still a member who may see the item (role and project
     scope, SY-DEC-021), the binding live (not `pending`, `proven`, `failing` or revoked),
     the principal's preference still choosing that channel for the event kind, the channel
     still enabled, the group not used and its logical stay not ended, and the
     notification unexpired; the notification's answers and each answer's mode are recomputed then
     (current `answerable` and the channel's current `one_tap`, (4).6), so what is sent is
     what the recipient may do now. **A group in flight is not a reason to close:** while a
     tap is being applied ((4).2) the group may still reopen, so an item `send` row of an
     in-flight group is neither handed out nor closed; it stays `pending` (its attempt count
     unchanged) and is claimable again when the group returns to open, and is closed only
     when the group is used or its stay ends (`ineligible`) or the notification expires
     (`expired`). For a `bind` row: the binding still `pending` and its
     starter still a member. For an `edit` row: the recipient still a member who may see the
     item now (role and project scope, SY-DEC-021, the same visibility check as a `send`
     row) and the binding not revoked; the edit carries no outcome ((2).4), so this check
     only stops writing to a removed member's message at all, and a revocation after the
     claim can at worst let a closed-question notice through. A `redact` or `strip` row, or a closing edit of a delivery that may hold content
     ((2).5), is the exception: it is handed out (a trailing row with its `fill_hold`) whatever the recipient's
     membership and binding, and whether or not its channel is draining, since it only
     removes content (a `fill` row is checked as a `send` row, above). A `fill` row is claimed one at a time and only when a worker can begin its call at once, and every `fill` claim carries `send_window` (default 2 seconds) as a duration ((2).5), and the
     dispatcher never begins a vendor call once it has elapsed on its monotonic clock
     since the claim request; an item `send` claim carries no
     item content, so it needs none. A retry, after a failure
     or a lapsed lease, is a new claim and is checked again, so a row queued before a
     member's removal discloses nothing after it. A crash
     after preparing and before sending leaves the rows `pending` and they are sent on
     resume; an event re-read finds the group prepared and adds nothing. **An ambiguous
     outcome** (a crash or timeout after `send` began, so the vendor may or may not have the
     message) is resent once the lease lapses, with the same notification id and, where the
     vendor offers it, the same idempotency handle (the same SMTP `Message-ID`, the Web Push
     `Topic`), so a duplicate is at worst a second content-free message with console links
     ((2).5); it cannot act twice because the group is single-use ((4).4), and it leaves no
     item content at the vendor without a recorded ref, because content is only ever sent
     by a `fill` to a recorded ref. An ambiguous `fill` is retried on the same ref while
     eligible, and redacted on that ref when not ((2).5). Attempts per delivery are bounded, and a
     delivery still unsent at `expires` is closed `expired`. A retryable failure is retried
     with backoff until `expires`, except a content-removal row (`redact`, `strip`, or a closing edit of a delivery
     that may hold content), which neither the attempt bound nor `expires` closes: it is
     retried until applied, `gone`, or `notify.redact_deadline` after it is written ((2).5); a permanent one marks the binding `failing` per (3).1 and
     never revokes it. `bind` deliveries of (1).3 and the `edit` rows of (2).4 go through the
     same rows (`claimDeliveries` returns each row's kind, `send` or `edit`, and an `edit`
     row's purpose: `fill`, `close`, `redact` or `strip`, (2).4, (2).5).
  3. It serves the inbound endpoint `/notify/<channel>/inbound` (the vendors' webhook and
     interactivity URLs, for adapters with `inbound` only; email and Web Push have none,
     (1).2), calls the adapter's `receive`, and passes the `Answer` to
     `submitNotificationAnswer`. It holds the channel secrets; the API holds none and
     imports no adapter.
  4. It authenticates to the API with a service-account token of a new machine role
     `notifier` (SY-DEC-028 (1).6), granted: read events and items; read the delivery rows
     and the bound address of each (not preferences or other principals' records), and the
     address's delivery `material` (the Web Push subscription keys, (1).1) only for a row
     it has claimed and holds the lease on; prepare
     a group for an (item, seq) and list unprepared open stays ((5).2); claim deliveries (`send` and `edit`) and record
     their outcomes, a permanent failure marking a binding `failing` and nothing else
     ((3).1); submit a verified answer, whose `bind` branch only records possession evidence
     on a `pending` binding ((1).3). Not granted: `requestItemChange`, any admission,
     `acceptAddressBinding` or any other write that makes, revokes or removes a binding or
     an acting identity, preferences, choosing recipients. These are the checks
     `sy-notify-addresses-api` and `sy-notify-answer-api` test. Its sends are pre-run machine actions attributed to
     the workspace's system principal (SY-DEC-028 (4).2). **There is no interim token:** the
     dispatcher is not deployed until the `notifier` role exists (`sy-notify-dispatcher`
     depends on it); an operator token, which can call `requestItemChange` and so withdraw,
     is never issued to it.
  5. **Blast radius, recorded honestly.** The dispatcher holds the vendor secrets, so a
     compromised dispatcher (or a leaked vendor secret) is trusted for exactly one claim, "the
     vendor says this address pressed this button", and the API can neither confirm nor
     refute that claim. The delivery rows it records are not evidence the API relies on: an
     answer is accepted on the notification the API itself prepared, whether or not a
     `sent` outcome was recorded. What it can do: forge, for an item now in a person-owned
     state, a one-tap answer from any recipient the API itself chose for that stay (any
     opted-in, bound principal who may answer it), and fabricate or suppress delivery
     outcomes (so people are not told), including reporting a permanent failure that marks
     a binding `failing` (sending to it stops until its principal re-verifies it: more
     suppression, not more authority), and recording possession evidence on a binding a
     principal started, which goes live only when that principal accepts it in a session
     ((1).3). What it cannot do, because the API and the workflow check it: answer an item
     not in a person-owned state or a stay that has ended, name a recipient or address the
     API did not choose, act as a principal without a live Slack or Telegram binding (email
     and Web Push answers are console sessions it never sees, (1).2), produce any answer
     outside the one-tap bound (no withdraw, whatever the policy says), answer a group
     twice, change a credential or a role, make a binding live, create, revoke or remove a
     binding or an acting identity, or call any other operation. A rebuild it forges starts
     a run bound to the forged-for principal's channel identity, within that principal's
     effective rights and credentials ((4).1), never wider. Every forged answer is on the
     timeline and the AuditLog, attributed to the channel identity, and reversible by the
     next answer. The residual risk, a forged approve or retry, is accepted for the one-tap
     class; a deployment that does not accept it sets `one_tap = false` per channel ((4).6).
     There is no email or push MAC key to hold: those channels answer through the console.
  6. **SY-DEC-036's outbox is this record's durable trigger and delivery trail, not a second
     mechanism beside it.** SY-DEC-036 (item 12) and MILESTONES.md Phase B give
     `sy-notify-outbox`: an outbox row written in the same transaction as the ledger Event it
     announces, and a delivery record per attempt. This record uses both, and adds no table
     of its own for either:
     - **Trigger.** The outbox row for an Event that enters a person-owned state names only
       (kind, item, seq), never recipients, addresses or answers, so writing it puts no
       notification logic where the Event is written. `listUnpreparedStays` ((5).2) returns
       the undrained outbox rows whose logical stay is still open, and `prepareNotifications`
       drains the row in the transaction that writes the group. **A row whose stay has ended
       has its own terminal drain, in the API:** the API's outbox drain (the one that resends
       request rows, (4).2, run at start and on a timer) finds every undrained trigger row
       whose logical stay is no longer open and drains it with nothing prepared ((2).4),
       recording `drained_ended`; `prepareNotifications` for such a row, if the dispatcher
       still asks, does the same. So a row whose Event was skipped by the stream cursor and
       whose stay ended before any reconciliation is still drained, by a path that needs no
       call from the dispatcher, and every row reaches a terminal state. Because the row
       commits with its Event, the out-of-order visibility of ledger `seq` ((5).2) cannot
       lose one: an Event that is visible has its row. The `streamEvents` cursor stays the fast path. Until
       `sy-notify-outbox` is on main the API reconciles from its own item records as (5).2
       says, so the dispatcher's entries do not wait on it to be built, only to be enabled
       with the outbox's guarantee.
     - **Delivery trail.** The delivery rows and their `delivery_attempt` records of (5).2
       are the outbox's delivery records: the row holds the target (binding and address),
       the attempt count, the last error and the time `sent`, as MILESTONES.md Phase B
       lists, and **every attempt keeps its own record** (attempt number, lease, times,
       outcome and error, a lapsed lease closed `lease_lapsed`), appended and never
       overwritten, so the trail per attempt that SY-DEC-036 asks for survives the row's
       reuse across claims; `edit` and `bind` rows are rows of the same table with attempts
       of the same kind. "Nothing fails silently" holds per row: an undrained
       outbox row, a delivery closed `expired`, `ineligible` or failed, and a binding marked
       `failing` are each visible through the API and in the console's in-app list.
     - **Alerts.** The alert lifecycle (list, acknowledge, resolve) that SY-DEC-036 puts with
       the outbox is not an event kind of this record ((2).1); an alert delivered through a
       channel is a later kind, added by its own item through the same port and rows.

  **(6) Strict fakes: one contract-verified fake per vendor API, under
  `tests/contracts/<vendor>/`.**
  1. Each fake is an HTTP (or SMTP) server the real adapter is run against, strict as
     `tests/fake_github.py` is: it refuses a request its vendored contract does not allow,
     answers only the shapes the contract documents, and fails the test on an unknown field,
     a missing required one or an unsigned call. A contract test holds the fake (and the
     adapter's requests through it) to the vendored description:
     - `tests/contracts/smtp/`: an SMTP server fake (RFC 5321 dialogue, STARTTLS, AUTH;
       RFC 5322 message checks: `Message-ID`, `Date`, `From` matching the configured sender,
       a `List-Unsubscribe` header pointing at the preference page) recording messages.
     - `tests/contracts/slack/`: Slack's published Web API description (the `chat.postMessage`,
       `chat.update`, `conversations.open` operations vendored) and the interactivity payload
       shape; the fake also signs interaction requests with a test signing secret, so
       `receive` is tested against real `v0` signatures, a stale timestamp and a bad one.
     - `tests/contracts/telegram/`: the Bot API methods used (`sendMessage`,
       `editMessageText`, `answerCallbackQuery`, `setWebhook`) and the `Update` /
       `CallbackQuery` shapes as documented, vendored as a schema; the fake sends updates with
       and without the secret header, and enforces `callback_data` at most 64 bytes.
     - `tests/contracts/webpush/`: a push service fake that requires a valid RFC 8292 VAPID
       JWT, decrypts the RFC 8291 `aes128gcm` body with the test subscription's private key
       (the RFCs' test vectors vendored), and answers 201, 404 and 410 on demand.
  2. Each fake records where its contract came from (URL and date) in the directory's
     README; refreshing it is a change like any other. Where a vendor sandbox exists, the
     same contract test may also run against it in the slow suite (`slow.yml`), never in the
     gate.
  3. A **strict fake channel adapter** (`tests/fake_notify_channel.py`) for the dispatcher's
     and API's tests: it refuses to build an `Answer` without a valid signature, records
     every `send` and `edit`, accepts a send to a `pending` address only for a `bind`
     notification, and fails a test that sends an item notification to a `pending`,
     `failing`, revoked or unknown address. It is configured with a `capabilities` value and
     holds to it: it refuses `receive` when `inbound` is false (raising `NotInteractive`)
     and `edit` when `edit` is false, refuses an `edit` whose `DeliveryRef` it did not
     return from `send` or whose `NotificationUpdate` adds a button, fails a test whose
     `send` carries an item's title, reason or question (content arrives only by a `fill`
     edit, (2).5), and records each applied update against its message in the order
     applied, so a test can assert that a `redact` landed after a fill. Every `Answer` it builds carries an `interaction`, and it can
     replay one press (same `interaction`) or make a new one, so (4).4's press record is
     tested. It can be told to fail a send or an edit retryably, permanently,
     or ambiguously (raise after recording), so the dispatcher's recovery of (5).2 is
     tested. The vendor fakes of (6).1 check the same `edit` calls against the vendored
     contract (`chat.update`, `editMessageText`), and each fake records the message as the
     vendor would then show it, so a test checks that the update's `text` is shown and no
     button is left.

- **Rejected options:**
  - *(1) Vendor SDKs in the dispatcher's core, or a fixed list of channels:* ties core to
    vendors and breaks the no-estate-dependency rule SY-DEC-028 follows; the port plus entry
    points keeps SDKs out and lets a deployer add a channel.
  - *(1) A `receive` that returns the button payload's address:* a forwarded message or a
    group chat would let anyone act as the addressee; the address must be the one the vendor
    verified.
  - *(1) MAC'd one-tap links for email and actions for Web Push:* the MAC binds the intended
    address, not the person who presses; a forwarded email or a shared browser would act,
    audited as the addressee. Those channels open the console, where the session acts.
  - *(1) An `edit` capability flag with no operation, the dispatcher reaching the vendor
    itself to edit:* the dispatcher's core would need vendor code; `edit(ref, update)` on the
    port keeps it in the adapter, and the fake can hold the dispatcher to it.
  - *(1) A binding made live by the vendor's confirm alone:* it would let a compromised
    dispatcher (or a forwarded email link) create an acting identity; acceptance is the
    starting principal's act in a session.
  - *(1) A separate binding method on the port:* binding is a notification answered with
    `confirm`; reusing `send`/`receive` keeps the port to two methods and the verification in
    one place.
  - *(1) Accepting any binding with the session that started it:* a live Slack or Telegram
    binding is an acting identity that answers items and starts runs on the principal's
    credentials; a stale or stolen session could grant one, so accepting a binding that
    creates an identity takes the step-up of (4).5.
  - *(1) An `Answer` with no interaction identifier:* the group reopens after a refused
    answer, so the API could not tell a vendor's retry of that press from a new tap; the
    port carries the vendor's identifier of the press, the adapter supplies it.
  - *(1) Keeping the Web Push subscription keys out of the port, the adapter fetching them
    itself:* the adapter would need a route to the API's binding records, outside the
    boundary; `Address.material` carries them with the claimed row only.
  - *(1) Putting the Web Push keys in `Address.value`:* the value is what a binding is unique
    on and what the API compares; secret material does not belong in an identity.
  - *(1) Accepting a Telegram username or an email display name as the address:* both are
    mutable or spoofable; numeric ids and verified mailboxes are not.
  - *(2) Notifying every entry to the `decision` state:* the decision service answers it at
    once almost always; people would be told about questions already answered.
  - *(2) Showing all of the decision state's answers as buttons:* `requestItemChange` accepts
    an answer the policy will not grant, so a button would do nothing visible; only
    `answerable` answers are shown.
  - *(2) Offering `resume` as "approve" in an escalated stay:* it targets `@origin`, which is
    `escalated` itself, so the item returns to the same stay, deadline and unanswered
    withdrawal; only answers that end the stay are offered.
  - *(2) Closing a group whenever the item leaves the state:* a request that is not granted
    passes through a decision and resumes the same stay; the group would close with the item
    still waiting and no button left. The logical stay governs closure.
  - *(2) Keying the stay by SY-DEC-015's escalation Event:* it is written in a second
    transaction after the state-entry Event, may be missing after a crash and is not written
    with the item row the API reconciles from; one key, the transition Event's `seq`, with
    the escalation Event resolved to it, keeps SSE, reconciliation and the outbox on one
    group.
  - *(2) Dedup per (item, state) alone:* silences a second escalation of the same item, a new
    question; the stay is part of the key.
  - *(2) Dedup in the dispatcher's memory or its own store:* lost on restart, or a second
    store outside the API; a fixed group id answered 200 on repeat needs neither.
  - *(3) Opt-out notifications (every channel on by default):* sends to addresses a member
    bound for one purpose; opt-in per event kind.
  - *(3) Workspace-level channels (a shared Slack channel as the recipient):* an answer from a
    shared channel names no accountable principal; recipients are principals, by their own
    bound addresses. A team channel may be added later as a `console`-only, no-buttons
    recipient.
  - *(4) The dispatcher calling `requestItemChange` itself:* it would need a role that can
    withdraw (the shipped policy grants an operator's withdraw), and the one-tap class would
    be enforced only by the dispatcher, outside the API; the API enforces it instead.
  - *(4) Checking the one-tap class only on the requested answer, in the API:* the policy may
    map a request to another answer and the item's or table's default applies when no rule
    matches, so an allowed tap could end in `withdraw`; the workflow bounds the outcome.
  - *(4) The API predicting the outcome and refusing a tap it would not like, with no bound
    in the workflow:* the policy file, the item's default and the item's state can change
    between the API's check and the workflow's decision; only the workflow knows the answer
    it applies, so the bound is checked there (the API's check stays, for the buttons and an
    early refusal).
  - *(4) Sending the workflow signal inside the database transaction:* a signal cannot be
    rolled back, so a rolled-back use would still act, and a signal lost after commit would
    leave a used group that did nothing; the outbox row is sent after commit and resent
    until accepted, and request ids make it idempotent.
  - *(4) A request with no stay:* the workflow keeps a request until it can be decided, so a
    tap delayed past the stay would act on a later stay; the stay is part of the request.
  - *(4) Step-up checked on the requested answer only:* a policy rule or a default can turn
    an allowed `resume` into `withdraw`; the human request carries a `bound` the workflow
    checks on the outcome, as a tap does.
  - *(4) A group used by the first accepted request:* a request the workflow does not grant
    leaves the item in its stay with no button left to press; the group is used only by a
    granted answer and reopens otherwise.
  - *(4) A rebuild tap running under the item's stored binding:* SY-DEC-028 (3).4 binds a
    retry to whoever authorizes it; running another principal's personal credential on a
    tap would break (3).6.
  - *(4) Channel identities with `{answer_one_tap}` only:* a tapped rebuild would start a run
    its acting identity has no right to start; the set names `start_stages` and stays
    narrower than the principal's.
  - *(4) Every inbound binding granting `{answer_one_tap, start_stages}`:* a viewer's binding
    would create an identity with rights its principal lacks, which SY-DEC-028 (2).2
    refuses; the set is intersected at acceptance and a principal with neither right gets a
    delivery-only binding.
  - *(4) `one_tap = false` applied only when buttons are rendered:* a notification prepared
    or sent before the change would still act, and its item content would stay in the
    channel; the API checks the current setting at the answer, writes no `fill` for the
    channel and strips every recorded message that may hold content, whatever its group's
    state ((2).5).
  - *(4) Checking a tap's authorization only at submission:* the request can wait in the
    outbox and the workflow after the check, so a revoked binding, a removed member, a
    disabled channel or an expired notification would still act; the authorization record
    is cancelled by those changes and consumed by the workflow, in commit order, with
    expiry decided at the consume statement's clock reading against `expires` less a
    margin.
  - *(4) Having the workflow recompute the principal's rights and channel settings itself:*
    it would put membership, roles and configuration into the counted `kernel`; the API
    cancels the record when they change and the workflow only consumes it.
  - *(4) Deduplicating vendor retries by the group's state:* a reopened group would take a
    retry of the refused press as a new tap; presses are recorded by their interaction.
  - *(5) A permanent delivery failure revoking the binding:* a compromised dispatcher could
    remove people's acting identities by reporting failures; it marks the binding
    `failing`, and only a person removes it.
  - *(5) Assuming the event routes exist:* main declares them but serves neither, so a
    dispatcher passing against its fake could run with no event source; the routes are
    built by `sy-notify-answer-api` and gate the dispatcher's enablement.
  - *(4) Step-up checked by the console only:* the API is public to every client; an
    unchecked operation would let any script skip it, so the API refuses without a fresh
    second factor.
  - *(4) A separate `confirmAddressBinding` operation for the dispatcher:* the dispatcher
    cannot tell a `bind` answer from an item answer without reading the notification; one
    operation that branches on the stored kind keeps the routing in the API.
  - *(2) `answerable` for the caller's role:* the caller is the dispatcher's service account,
    not the recipient; it is computed per recipient, through the role bridge of (2).2.
  - *(5) The dispatcher creating groups and choosing recipients:* a compromised dispatcher
    could notify, and then answer for, anyone about anything in a person-owned state; the
    API prepares groups from its own records and the dispatcher names only (item, seq).
  - *(5) Sending straight from the event, with dedup only on group creation:* a crash between
    creating the group and sending would skip the notification for good, and two
    dispatchers would both send; delivery rows with leases make sending resumable and
    single-holder.
  - *(5) An interim operator token for the dispatcher:* it can call `requestItemChange` and so
    withdraw, which voids the blast radius of (5).5; the dispatcher waits for its role.
  - *(4) Recording the dispatcher's service account as the actor:* the answer is the
    principal's, given through their channel; SY-DEC-028's two parties are the channel
    identity and the principal.
  - *(4) A fresh second factor for every one-tap answer:* every tap becomes a sign-in, the
    channel adds nothing over the console link; the one-tap class is bounded to answers a
    person can undo, which is what the starting decision accepts.
  - *(4) One-tap withdraw (with a confirm step in the channel):* withdraw ends the item and
    frees its slot; it is the destructive answer the starting decision sends to the console,
    and a confirm step in the same channel is the same factor twice.
  - *(4) A deployer switch to make withdraw or other answers one-tap:* the data file is
    default deny and narrowed per channel only; a widening switch would make the weakest
    install the default (as SY-DEC-028 rejected a second-factor waiver).
  - *(5) The dispatcher inside the kernel service, or the vendor webhooks in the API:* the
    kernel's budget (SY-DEC-026) and its rule of no vendor code; the API would hold vendor
    secrets and SDKs. The SY-DEC-014 pattern (an API client outside the counted packages)
    keeps both out.
  - *(5) Resuming after the highest prepared `seq` alone, or re-reading a fixed window below
    it:* `seq` is assigned at insert and may become visible out of order, and a slow
    transaction can outlast any window; reconciliation by open stay finds every stay still
    open, whatever order its Event became visible in.
  - *(5) Closing a delivery whose group is in flight:* a tap that is then not granted
    reopens the group with the question still waiting, and the other recipients' messages
    would be lost; such rows wait `pending` until the group reopens or ends.
  - *(5) One mutable delivery row as the only record of its attempts:* an attempt count and
    a last error lose every earlier outcome; each claim appends its own attempt record.
  - *(5) Checking a delivery's eligibility only at prepare:* a queued or retried row would
    reach a removed member, a revoked binding or a channel no longer chosen; the claim
    checks again.
  - *(5) The dispatcher polling `listEvents`:* the SSE stream exists; polling stays only as
    the gap repair.
  - *(5) A notification outbox or delivery table of this record's own, beside
    `sy-notify-outbox`'s:* two trails for one delivery would disagree; SY-DEC-036 already
    decided the outbox, and (5).6 uses it as the trigger and the delivery record.
  - *(5) Writing the notification group (recipients, addresses, answers) in the transaction
    of the Event itself:* it would put recipient choice, preferences and `answerable` where
    the Event is written, inside the kernel's path; the outbox row names only (kind, item,
    seq), and the API prepares the group from it ((5).6).
  - *(6) Mocks of the vendor client in unit tests only:* they agree with the adapter by
    construction; a fake held to the vendor's published description catches a wrong field or
    endpoint, as the GitHub and Kubernetes fakes do.
- **Agrees with:** SY-DEC-010 and SY-DEC-026 (`sortyard.notify` and the API are outside
  `engine`, `kernel`, `lane`; the only counted lines are the item workflow's `stay` and
  `bound` checks of (4).2, made by `sy-notify-answer-api` and measured for the verdict as
  SY-DEC-026 says, not gated; this record adds none); SY-DEC-014 (an API client service; fixed
  ids for idempotence; answers read back from the timeline); SY-DEC-015 and SY-DEC-019 (the
  state-entry Event of a person-owned stay is the trigger and SY-DEC-015's escalation
  Event that follows it resolves to the same stay, (2).1 and (2).3, a person answers by decision request, the
  unanswered escalation is still withdrawn at its limit by policy, and the notification
  expires with it); SY-DEC-021 (recipients and answers keep project scope); SY-DEC-028
  (channels are acting identities with rights intersected with the principal's at
  acceptance, never wider, and none for a principal with no answer right; two-party audit;
  a fresh second factor to accept a binding that creates an identity; adapters by entry point; a tapped rebuild binds its run to the tapper as (3).4
  says for a retry, and uses credentials by (3).3 and (3).6; the step-up rule of (4).5 is an
  addition, amending none of its points, and its one interface change, an optional
  `reauth` argument to (1).2's `begin`, is backward compatible and assigned to
  `sy-auth-adapter-boundary` as Build entry 10); SY-DEC-031 (a capacity failover happens inside the stay and a capacity wait
  is not person-owned, so neither notifies anyone; a spent-credential notice would be a later
  event kind); SY-DEC-032 (an item it creates for an error group is notified like any other
  item when it escalates or enters a person-owned state; the error source is a separate port
  and sends nothing itself); SY-DEC-033 (the role bridge maps today's `operator` binding of a
  person for channel requests, and its sign-in and removal operations take the step-up of
  (4).5); SY-DEC-034 (a fixer's `stuck` and a `no-progress` cause always escalate to a
  person: those escalations are notified like any other, the cause and reason in the
  notification's `question`, and a tapped `recheck` or `rebuild` is a person's decision,
  which starts SY-DEC-034's record over as any decision does; nothing here counts rounds);
  SY-DEC-036 (the dispatcher is outside the runtime's kernel and talks only to the API, rule
  1's "APIs for everything for agents" holds for every operation added here, and item 12's
  outbox is used as (5).6 says); SY-DEC-037 and SY-DEC-038 (no overlap: neither adds a
  person-owned state or an event kind); SY-DEC-040 (an item's adopted and pinned state table
  can re-point any answer, so the one-tap class is of answer-to-transition pairs checked
  against the pinned table, and adopting a state table or decision policy takes the step-up
  of (4).5, (4).3; a pinned table changes only at a stay's end, which the tap's `stay`
  already bounds, (4).2); SY-DEC-041 (no overlap).
- **Not here:** digests and quiet hours, escalation chains (notify a second person after a
  delay), free-text replies in a channel (the console takes those), a team channel recipient,
  other event kinds (spend, red main), mobile apps.
- **To reverse:** nothing here is built. `notify.enabled=false` stops the dispatcher and
  all sending (open `redact` and `strip` rows wait for it, under their own deadline); moving a channel
  from `notify.channels` to `notify.draining_channels` stops its sends and keeps its
  redactions until the API records it `drained`, and deleting it from both lists drains it
  the same way ((2).5); emptying the one-tap data file makes every button
  a console link.


### Build entries

Applied to the backlog by the build lead after the merge. Project `sortyard`. Order: 1, then
2, then 3 and 4 (either order), then 5 to 8 (any order), then 9; entry 10 (an amendment
to SY-DEC-028's `sy-auth-adapter-boundary`) lands before 2 and 4. **Entry 2 lands first among
the API entries because it owns the first slice of the answer path its tests need:** the
`notifier` machine role with its initial grants, `submitNotificationAnswer` with its `bind`
branch only, and `claimDeliveries` and outcome recording (with the attempt records of (5).2)
for `bind` rows. Entry 4 extends that role, that operation (the `item` branch) and those
delivery operations (item `send` and `edit` rows); it adds no second role or route. Every entry depends on
SY-DEC-028's `sy-principals-acting-identities` (acting identities of `kind = "channel"`) and
`sy-two-party-audit` for the attribution of (4).2; the step-up rules of entries 2 and 4 also
depend on
`sy-auth-adapter-boundary`, with entry 10's amendment (the `reauth` argument of `begin`,
(4).5), and `sy-session-cutover` (sessions carry `second_factor.at` and its `at_source`, (4).5).
Entry 3 is built against the strict fake API and runs with no interim token ((5).4): its
chart keeps `notify.enabled=false` until entry 2's `notifier` role, entry 4's operations and the
served `listEvents` and `streamEvents` routes ((5).2) are on main. Entries 3 and 4 use
SY-DEC-036's `sy-notify-outbox` (MILESTONES.md Phase B) as (5).6 says: they are built
without it (the API reconciles from its item records), and the dispatcher's chart is not
enabled in the dogfood deployment before `sy-notify-outbox` is on main, which Phase B's exit
evidence (an escalation producing an outbox row) requires anyway. Each entry's existing spec in the backlog predates this record;
**the amendments below are edits to that spec, applied before the entry is admitted**. Detail
a build entry settles is listed as its open points; this record does not settle it.

1. **`sy-adapters-loader`**: *One loader for entry-point adapters.* **Spec amendments:** add
   the group `sortyard.notify_channels` to the groups the loader discovers (beside
   `sortyard.credential_stores`, `sortyard.auth_providers`, `sortyard.usage_parsers`); a
   group may enable **several** adapters at once by a list of names (`notify.channels`),
   not only one selected by name, and the loader refuses to start when a named adapter is
   missing; it reads a static `capabilities` attribute from each adapter without
   instantiating vendor clients, and checks a channel adapter defines `send`, `receive`
   and `edit` (the port of (1)); the architecture-boundary test covers `sortyard.notify`
   (no vendor SDK imported outside `sortyard.notify.adapters`); **a second list,
   `notify.draining_channels`, whose adapters are loaded the same way (secrets included)
   for content-removal edits only** ((2).5), a name in both lists refused at start, and a channel the API records `enabled` or
   `draining` with content still to remove refused at start when neither list names it
   ((2).5). Acceptance
   addition: two channel adapters enabled together are both loaded; an unknown name stops
   start-up naming it; an adapter named only in `notify.draining_channels` is loaded.
   Open points: whether third-party adapters must declare a port version.
2. **`sy-notify-addresses-api`**: *Address bindings and preferences.* **Spec amendments:**
   bindings per (3).1 (one principal per address per installation; refused, not moved;
   states `pending`, `proven`, `live`, `failing`, revoked); binding started only from a
   session, writing a `pending` binding (no acting identity) with its `bind` notification
   and a `pending` delivery row for the dispatcher ((1).3, (5).2), a Web Push binding
   storing the subscription's `p256dh` and `auth` as the binding's delivery `material`
   ((1).1); **the `notifier` machine role** (SY-DEC-028 (1).6) with its initial grants:
   `claimDeliveries` and outcome recording under a lease for `bind` rows, each claim
   appending a `delivery_attempt` record and returning the target `Address` with its
   `material` only for the claimed row ((5).2, (5).4), and **`submitNotificationAnswer`
   with its `bind` branch only** (an `item` notification refused until entry 4 adds that
   branch); possession through that `bind` branch for Slack and Telegram (called by the
   `notifier` role with a verified `Answer(confirm)`; it requires a `pending` binding and
   the claimed address or, for Telegram, records the vendor-reported one, and only moves it
   to `proven`), or the session's redemption of the `bind` link for email and Web Push;
   **`acceptAddressBinding`**, a session operation of the starting principal only, makes a
   binding live and, for Slack and Telegram only, creates the acting identity of
   `kind = "channel"` with rights `{answer_one_tap, start_stages}` intersected with the
   principal's rights at acceptance ((4).1), revoked with the binding; a principal with
   neither right (a viewer) gets a **delivery-only binding** with no acting identity;
   email and Web Push bindings get none; **accepting a binding that creates an acting
   identity requires a second factor within `notify.step_up_max_age`, else 401
   `step_up_required`, enforced by the API** ((1).3, (4).5), while accepting a
   delivery-only binding needs only the session; a permanent delivery failure
   reported by the `notifier` role marks a binding `failing` (no more sends, the principal
   told) and never revokes it or its identity ((3).1); preferences per event kind and
   channel, opt-in ((3).2); the `notifier` role reads only delivery rows and their
   addresses, never preferences, and writes nothing here but possession evidence and
   `failing`; removal and revocation only by the principal (and removal by owner and
   admin); removal from a workspace removes its bindings; **every operation that revokes,
   removes or marks `failing` a binding or its identity, removes a member or narrows a role
   or scope cancels, in its own transaction, the `valid` answer authorizations of that
   binding, identity or principal** ((4).2), once entry 4 has made them, **writing the
   changed guard row (binding, identity or membership) before the cancel statement**, and
   settling any cancelled tap whose outbox row was not yet accepted (outbox row `settled`,
   press result refused, group reopened or, if its `expires` passed, ended), as (4).2 orders it; **the
   same operations, after writing the guard row and in that transaction, run the sweep of
   (2).5: close the recipient's `pending` `fill` rows, write a `redact` `edit` row for every
   delivery on an edit-capable channel with a recorded `DeliveryRef` (fill reported or
   not) to the binding revoked or removed, or to the principal for an item they may no
   longer see (twice when the delivery's `fill_claimed` is set, the second a trailing row held
   `fill_hold` on the claiming dispatcher's monotonic clock, whatever any fill attempt
   reported), and mark
   claimed, unreported `send` rows `redact_on_report`** ((2).5); **such an operation is
   answered, recorded effective in the AuditLog and shown done only after every `fill`
   attempt of the recipient's deliveries that its own claimant has not reported (read
   from the `delivery_attempt` records, a `lease_lapsed` attempt and one whose row the
   sweep just closed included, not from the rows' current state) has reported or the
   longest `send_window` they were handed plus `notify.clock_margin` (default 1 second, new) has elapsed on the API's
   `CLOCK_BOOTTIME` since its commit**, whichever is sooner, so no vendor call carrying
   content begins after the change is effective ((2).5); **a Web Push binding is started only for an endpoint
   that passes the destination check** (`https`, port 443, no userinfo, host in
   `notify.webpush.push_services`; else 422 `push_endpoint_refused`, and no `bind` row
   written, (1).3). Any spec text that binds an
   address by entering it (no confirmation), keys a Telegram binding by username, confirms
   a binding through the item-answer checks, makes a binding live without the principal's
   session, accepts a channel binding without step-up, gives a channel identity a right its
   principal lacks, or revokes one on a delivery failure is removed. Acceptance test:
   `tests/test_notify_addresses.py` (bind, prove and accept; proof from another address
   refused; a proof for a live or revoked binding refused; a proven binding not accepted
   creates no acting identity; `acceptAddressBinding` by the `notifier` role or another
   principal refused; a forwarded email `bind` link redeemed in another principal's session
   refused; a `confirm` sent as an item answer, or an item answer to a `bind` notification,
   refused; a second principal binding the same address refused; Telegram binding records
   the vendor-reported id; a reported permanent failure marks `failing` and leaves the
   acting identity; removal revokes the acting identity; an email binding has no acting
   identity; a viewer's Slack binding is live and delivery-only, with no acting identity,
   and a press from it refused; a member's channel identity holds both rights; accepting a
   Slack binding with an old second factor refused `step_up_required` and accepted after
   re-authentication, while accepting an email binding needs only the session; a repeated
   `bind` press (same interaction) returns its stored result; a Web Push endpoint on a
   host outside the allow-list, on `http`, another port or with userinfo (an internal
   address such as `https://169.254.169.254/` among them) refused with no `bind` row
   written; a member removed, or narrowed out of an item's project, gets a `redact` row
   for each Slack or Telegram message of that item with a recorded ref, a send claimed
   before the removal and reported `sent` after it gets one (and no `fill`) when reported,
   a fill claimed before the removal gets a trailing `redact` held `fill_hold`, a fill attempt reported `retryable` after an abandoned call and then
   closed by the removal still gets that second `redact`, and a fill whose outcome was
   never reported is still redacted on its ref; a removal that waits on a claim's share lock sweeps the row that claim took, and a
   claim that waits on a removal closes its row `ineligible`; a removal whose sweep finds a
   claimed, unreported `fill` is answered only after that fill reports or its 2 s
   `send_window` plus `clock_margin` has elapsed on the fake boot clock, with the
   AuditLog holding its commit and effective times, a removal made after the fake
   database clock is stepped forward so a fill's lease lapsed early (its attempt closed
   `lease_lapsed`, its row `pending` and closed by the sweep) waits the same way until
   that attempt's late report or the window, and a removal that finds no unreported
   attempt is answered at its commit; the `notifier` role cannot
   read preferences or make, revoke or remove bindings; a claimed Web Push `bind` row
   returns the subscription's `material` and an unclaimed row never does; a lapsed lease
   leaves a `lease_lapsed` attempt record beside the next claim's). Open points: binding expiry
   values, the API shapes, re-verification after a long time, the re-acceptance flow when
   a principal's role grows.
3. **`sy-notify-dispatcher`**: *The `sortyard-notify` service.* **Spec amendments:** the
   service per (5): package `sortyard.notify` (not `services`, which holds only its entry
   point), Deployment `notify.enabled`, reads `streamEvents` resuming from the prepared
   groups' highest `seq` as the fast path only, and **reconciles by state** through
   `listUnpreparedStays` at start, after every stream reconnect and every
   `notify.reconcile_interval`, preparing each open stay it returns ((5).2), so an Event
   that becomes visible below the cursor is still found; no state of its own; **depends on `sy-notify-answer-api` for the
   served `listEvents` and `streamEvents` routes** ((5).2) and refuses to start, naming
   the route, when the API answers it 404; event kinds `escalation` and `decision`
   (person-owned states other than `escalated`; the `decision` state never) per (2).1; it
   asks the API to prepare a group by (item, seq) only and never chooses recipients,
   addresses or answers ((5).2); it sends from `pending` delivery rows claimed under a lease,
   records each outcome under the lease (each claim an attempt with its own record,
   (5).2), passes the claimed row's `Address` with its `material` to `send`, resends an
   ambiguous one after the lease lapses
   with the same notification id and vendor idempotency handle, bounds attempts and closes
   unsent rows at `expires` ((5).2); `bind` deliveries and `edit` rows go through the same
   rows ((1).3, (2).4), an `edit` row calling the adapter's `edit(ref, update)` only on an
   adapter with `capabilities.edit`, a `fill` row calling `edit(ref, notification)` with
   the full `Notification` and every other `edit` row with its `NotificationUpdate`; a
   `fill` vendor call never begun once the claim's `send_window` has elapsed on the
   dispatcher's monotonic clock from the moment it issued the claim request, and aborted
   after the claim's `call_timeout` on the same clock (both durations taken from the claim
   response, never from the dispatcher's own configuration), never by comparing any timestamp with a wall clock; **the
   monotonic clock is `CLOCK_BOOTTIME`, which counts host suspension, never
   `CLOCK_MONOTONIC` or `time.monotonic()`**, and the dispatcher refuses to start without
   it; a `fill` attempt whose call returned or was aborted more than `send_window` plus
   `call_timeout` after its claim request is reported `overran` ((2).5); a trailing content-removal
   row's edit begun only after its `fill_hold` has elapsed on the same clock from the
   claim response, a new claim of it waiting the whole hold again ((2).5); a permanent failure is reported, marking the binding
   `failing`, never revoking it ((3).1); the inbound endpoint exists only for adapters with
   `inbound`;
   `notifier` machine role per (5).4 and **no interim operator token** (not deployed before
   the role exists); the inbound endpoint calls `receive` and only ever
   `submitNotificationAnswer`, never `requestItemChange`; the strict fake channel adapter of
   (6).3. Remove any spec text that puts the dispatcher in the kernel service, has it call
   `requestItemChange`, gives it an operator token, has it create groups or pick recipients,
   sends straight from the event, dedups by (item, state) alone, or relies on the `seq`
   cursor alone to discover events, or keeps a delivery or outbox table of its own beside
   `sy-notify-outbox`'s ((5).6). Acceptance test:
   `tests/test_notify_dispatcher.py`, against the strict fake API (`tests/fake_kernel_api.py`,
   extended) and the fake channel (one escalation sends once per address on its chosen
   channels; a crash after preparing and before sending sends on restart; a crash after an
   ambiguous send resends once with the same notification id and the fake vendor then
   holds two content-free messages and no item content; a `fill` is sent only by `edit` on
   a ref the fake API recorded; two dispatchers prepare one
   group and never hold the same delivery at once; a second escalation of the item sends
   again; leaving the state expires the group and its `edit` rows call `edit` with the
   stored ref, and no edit is asked of an adapter without `edit`; a permanent delivery
   failure marks the binding `failing`; start-up refused when the API serves no
   `streamEvents`; a `bind` delivery reaches a `pending` address and an item notification never
   does; nothing is sent for the `decision` state; an Event committed with a `seq` below
   one already prepared is prepared by the next reconciliation; a row the fake API closes
   `ineligible` at claim is never sent; a row held back while its group is in flight is
   sent after the group reopens; an escalation Event read before its transition Event
   prepares the same one group; a Web Push send is given the subscription's keys; a
   claimed `fill` row whose `send_window` has elapsed on the dispatcher's monotonic clock
   since it issued the claim (the fake monotonic clock moved on) is never sent and is
   reported for a new claim, and with the dispatcher's wall clock set an hour behind or
   ahead of the fake API's the same claim is still never sent after its window; with the
   fake API's database clock stepped forward an hour after a fill claim, the trailing
   `redact` still waits its whole `fill_hold` and lands after the in-flight fill, so the
   fake vendor ends showing the closed notice; a `redact` due after an in-flight fill is applied
   after it, so the fake vendor ends showing the closed notice; a `redact` row is applied by `edit` even after the
   recipient's binding was removed; a `redact` row is applied after the notification's
   `expires` and after the attempt bound a `send` row would have; a channel moved to
   `notify.draining_channels` gets no `send` or `fill` but its open `redact` rows are
   applied; a dispatcher started with neither list naming a channel the fake API reports
   `draining` with open rows refuses to start, naming it, and starts once
   `notify.abandon_drain` names it; a dispatcher whose lists name neither a channel the
   fake API records `enabled` with a delivery that may hold content refuses to start,
   naming it; a dispatcher whose lists name neither a channel the fake API records
   `enabled` with nothing filled refuses to start too, and a reload dropping such a channel
   is refused with the adapter kept; with the fake boot clock moved on and the fake
   `CLOCK_MONOTONIC` not (a host suspend), a claimed `fill` is never sent; the dispatcher
   claims a `fill` row only with an adapter worker free and one row per claim, and a fill
   whose worker cannot begin within the claim's 2 s `send_window` is abandoned, its next
   claim after a revocation closed `ineligible`; a fill call the
   fake holds past `send_window` plus `call_timeout` is reported `overran`, and an
   `overran` the fake API refuses at first is retried until recorded, the dispatcher
   claiming nothing and reporting not ready meanwhile, and recorded for a claim whose row
   has since been closed `ineligible`, writing the new trailing `redact`; an `overran`
   reported after its channel was recorded `drained` and deleted from both lists is
   recorded, the channel recorded `drained_reopened`, and the new trailing `redact`, bound
   to the reporting instance, is applied by that instance with the adapter it kept (a
   reload meanwhile does not unload it) before it reports ready, another dispatcher whose
   lists name neither list's channel staying ready; a second `overran` from another
   instance recorded while the channel is `drained_reopened` gets its rows bound to that
   instance, and the first instance's rows being applied leaves the channel
   `drained_reopened` until the second's are applied too; on a `drained_reopened` channel
   with two reporters' trailing rows for one delivery, the second written by a later
   `overran` and closed `redact_failed` (the fake vendor still showing content) and the
   first then applied, the channel stays `drained_reopened` (the first row, written at an
   earlier landing count, clears nothing), an
   operator alert names the channel and the delivery, a dispatcher dropping the channel
   from both lists is not told it is `drained`, and only a re-run sweep that applies the
   new `strip` or `notify.abandon_drain` (the delivery recorded `content_abandoned` in
   the AuditLog at its landing count) records it `drained`; a delivery recorded
   `content_abandoned` and then reported `overran` makes the channel `drained_reopened`
   again, and its new trailing row closed `redact_failed` keeps it there with an alert
   until a re-run sweep or a second abandonment; a `draining` channel whose only open row closes
   `redact_failed` stays `draining`, its adapter kept; a fill claimed
   with the claim's `send_window` and `call_timeout` and the dispatcher's configuration
   then reloaded with other values still runs on the claim's). **Content-removal edits** (`redact`, `strip`, and a closing edit of a delivery that
   may hold content) are claimed at once (a trailing row then held `fill_hold`), retried
   past `expires` and the attempt bound until applied, `gone`, or both
   `notify.redact_deadline` (default 7 days, new) after they are written and
   `notify.redact_min_attempts` (default 20, new) failed attempts, each of a trailing row
   after its whole hold, then closed `redact_failed` and raised to operators; the dispatcher loads
   `notify.draining_channels` for them ((2).5). The dispatcher never begins a vendor call for a
   claimed `fill` row after its `send_window`, measured on its monotonic clock from its
   claim request ((2).5). It never unloads an adapter, on a reload or otherwise, while it
   holds an unrecorded attempt or `overran` of that channel or an open trailing row bound
   to it, and it applies trailing rows bound to it (an `overran` on a `drained` channel)
   before it reports ready or exits ((2).5). Open
   points: backoff values, lease
   length and attempt limit, SSE reconnect, the reconcile interval, the `notifier` role's exact operation list in
   `spec/PERMISSIONS.md`, how a `redact_failed` alert reaches owners and admins, the
   redaction backoff values, how the chart states that the dispatcher runs only where its
   boot clock advances across a pause (a node never suspended; a VM whose guest clock
   catches up on resume) and how a platform without `CLOCK_BOOTTIME` is refused, how an
   operator re-runs the removal sweep of a channel already recorded `draining` whose
   removal failed (a channel kept in `notify.draining_channels` is not re-read as a
   change), and how the `redact_failed` alert for a draining channel is repeated until
   settled.
4. **`sy-notify-answer-api`**: *`answerable`, `submitNotificationAnswer` and step-up.* **Spec
   amendments:** `answerable` computed **per recipient** ((2).2): the workflow's own
   decision (policy, then item default, then table default) for a request of that answer
   from the recipient's role, kept only when it applies that answer and the recipient's
   current rights and scope allow it; `getItem` shows the caller's own; the **role bridge**:
   a person's request (session or channel) carries the principal's workspace role in
   `request.by.role` and never `operator`, and the shipped `decision_policy.toml` gains
   rules granting `resume`, `rebuild`, `recheck`, `wait` to `owner`, `admin` and `member`,
   and `withdraw` to `owner` and `admin`; until SY-DEC-028's roles ship, a channel request
   maps the bound principal's kernel binding (`admin` as `admin`, a person's `operator`,
   SY-DEC-033, as `member` with its scope, `viewer` as `viewer`, `filer` none) while a
   console session keeps its binding's role; the `notifier` role (made by entry 2) extended
   with these operations:
   `prepareNotifications(item, seq)` (the stay keyed by the state-entry transition Event's
   `seq`, an escalation Event's `seq` resolved to its transition Event so either prepares
   the same group, (2).1 and (2).3; the API checks the item is in that logical stay of a
   person-owned state and computes recipients, addresses and answers itself; idempotent,
   200 on repeat; an Event that records a decision pass or resumes an interrupted stay
   begins no stay, (2).3), **`listUnpreparedStays`** (every open logical stay of a
   person-owned state with no prepared group, from one snapshot, (5).2; once
   `sy-notify-outbox` is on main, read from its undrained rows, which
   `prepareNotifications` drains in the transaction that writes the group, (5).6), and
   **a terminal drain of trigger rows whose stay has ended**, run by the API's outbox drain
   at start and on a timer, draining each with nothing prepared (`drained_ended`) without
   any call from the dispatcher ((5).6),
   delivery rows kept as `sy-notify-outbox`'s delivery records (target, attempt count,
   last error, sent at), **each claim appending its own `delivery_attempt` record** with
   its outcome, a lapsed lease closed `lease_lapsed`, rather than a table of this record's
   own ((5).2, (5).6),
   `claimDeliveries` extended from entry 2's `bind` rows to item `send` and `edit` rows
   (**rechecking eligibility at every claim**, an item `send` or `fill` claim **under `FOR
   SHARE` locks on the binding, membership and recorded channel setting** ((2).5):
   membership, item scope,
   live binding, current preference, channel enabled, group not used and stay not ended,
   notification unexpired, answers and modes recomputed; **an item `send` claim carrying
   no item content on any channel**, and recording its `sent` outcome on a channel with
   `inbound` and `edit` whose `one_tap` is true writing a **`fill` `edit` row**, the only
   claim that carries the item's title, reason and question, claimed only with the
   channel's current `one_tap` true and no `redact`, `strip` or closing edit of its
   delivery, claimed one row at a time and only when an adapter worker can begin its call
   at once, and **carrying `send_window` as a duration** (`notify.send_window`, default 2 s, a
   new setting; `notify.call_timeout`, default 15 s, `notify.vendor_settle`, default 60 s,
   and `notify.settle_margin`, default 30 s, also new, `vendor_settle` refused at start
   unless it is at least `call_timeout` plus `settle_margin`), no fill or edit bound
   stored or compared as a wall-clock timestamp ((2).5); **each delivery's
   `fill_claimed`**, set by its first `fill` claim and cleared by no outcome, and
   **`fill_hold_granted`**, the longest `fill_hold` any of its fill claims was handed,
   raised by each fill claim and never lowered; a `fill` claim response carrying
   `send_window`, `call_timeout` and `fill_hold` as computed at that claim; a closing,
   `redact` or `strip` edit of such a delivery written twice under a lock on the
   delivery row, the second a **trailing** row whose claim carries as its hold the greater
   of `fill_hold_granted` and the current `fill_hold` (`send_window` plus
   `vendor_settle`) as a duration and a lease covering it; a fill attempt reported
   `overran` treated as a fill landing then, a new trailing row written for each
   content-removal row already written for the delivery; each delivery's **landing
   count**, raised under its row lock by every fill claim and every recorded `overran`,
   recorded on each trailing row at its write and on each `content_abandoned` record; a
   delivery **may hold content** from its first fill claim until a trailing row written at
   its current landing count is applied or closed `gone` or `notify.abandon_drain`
   records it `content_abandoned` at that count (a row closed `redact_failed` ends
   neither; a trailing row or abandonment at an earlier count ends nothing, so an
   `overran` after a delivery was cleared or abandoned makes it hold content again), and a closing edit of such a delivery is a content-removal edit, not
   closed by the closing bound; a
   `redact` or `strip` row handed out at once (a trailing row with its `fill_hold`) whatever the recipient's
   membership and binding and whether its channel is draining, never closed by `expires`
   or the attempt bound, only applied, its own `gone`, `redact_failed` once both
   `notify.redact_deadline` after it is written has passed and
   `notify.redact_min_attempts` failed attempts are recorded, or `redact_abandoned` by
   `notify.abandon_drain` ((2).5); an `overran` recorded for a channel recorded `drained`
   or `drained_reopened` writes its trailing rows bound to its own reporting dispatcher
   instance and records the channel `drained_reopened` (treated as `drained` by the
   configuration check) until no content-removal row of the channel is open and no
   delivery of it may hold content, whichever instance a row is bound to (the state derived
   under the channel row's lock from the channel's open rows and its deliveries that may
   hold content, never the open-row count alone), with an operator alert and an AuditLog entry if they are left
   open by an instance that ended; a row of a `draining` or `drained_reopened` channel
   closed `redact_failed` keeping the channel in that state, with an operator alert and an
   AuditLog entry naming the channel and each delivery still holding content, until the
   operator re-runs its sweep through `notify.draining_channels` (a new `strip` pair, with
   a new deadline and attempt count, for each delivery that may hold content) or names it
   in `notify.abandon_drain` (its open rows closed `redact_abandoned`, its deliveries that
   may hold content recorded `content_abandoned` at their current landing count, each in
   the AuditLog, the channel then `drained`, and returned to `drained_reopened` by a
   later `overran` of an abandoned delivery); the channel states `enabled`, `draining`, `drained_reopened` and `drained`
   recorded from `notify.channels` and `notify.draining_channels` (a channel recorded
   `enabled` and named in neither list recorded `draining`, its sweep run, or `drained`
   when nothing of it may hold content) (a channel there answered `console_only`,
   given no `send` or `fill`), readable by the `notifier` role; **an item `send` carrying
   only the workspace name and the opaque `/notify/<notification id>` link** ((1).1),
   and an operation resolving that link to the item's decision only for the
   notification's own principal who may see the item, else not-found; **a row of a group in flight
   neither handed out nor closed**, kept `pending` until the group reopens or ends; a `bind` row only while
   `pending` with its starter a member; an `edit` row only for a member who may still see
   the item (role and project scope, as for a `send` row) through an unrevoked binding;
   else the row closed `ineligible`, (5).2) and recording outcomes under a
   lease, and
   `submitNotificationAnswer`'s `item` branch beside entry 2's `bind` branch ((1).3); **the event routes `listEvents` and `streamEvents`**,
   declared in `spec/openapi.json` but not served on main, registered in the running API
   and read from the ledger in `seq` order (`streamEvents` as SSE with the `seq` as event id,
   resuming from `Last-Event-ID`; `listEvents` paging after a `seq`), authorized as
   `spec/PERMISSIONS.md` lists plus `notifier` ((5).2); **answers offered only if they end
   the stay** (`@origin` resolved; no `resume` in an escalated stay) ((2).2); on a group's
   end, `edit` delivery rows with the stored ref and an outcome-free `NotificationUpdate`
   (closed, with the link; no answer, no answerer, no reason) for each sent
   delivery of an `edit` channel ((2).4); for an item answer, every check of (4).2 in one
   transaction including the logical stay, a recomputed `answerable` and the channel's
   **current** `one_tap` setting (`console_only` when off, whatever the notification was
   prepared with, (4).6), the group put in flight, used only when the workflow grants the
   answer and reopened when it does not ((4).2, (4).4), the group closed only when the
   logical stay ends, not by a decision pass that resumes it ((2).3, (2).4), **each press
   recorded by `(channel, interaction)` with its result, a repeated press returning the
   stored result whatever the group's state** ((4).4), **the channel answered only with a
   fixed, outcome-free reply code** (`received`, `busy`, `closed`, `expired`,
   `console_only`, `refused`), stored with the press when it is checked and never updated
   with the workflow's outcome, the outcome read back only for the group and the console
   ((4).2, (4).4), and the request
   written to an **outbox row** in that transaction, signalled to the workflow only after
   commit and resent from the row until the engine accepts it (on the call, on API start
   and on a timer); **an answer authorization record** written `valid` in the same
   transaction, cancelled in their own transactions by a binding or identity revoked,
   removed or `failing`, a member removed or a role or scope narrowed (entry 2's
   operations), and the API's recording of a channel removed or turned `one_tap = false`
   (at start and reload; that transaction also closes the channel's `pending` fills,
   marks its claimed unreported `send` rows `strip_on_report`, and writes a `strip` edit
   for every delivery of the channel whose `DeliveryRef` is recorded and that may hold
   content, whatever its group's state, (2).5), all decided in commit order; and expired, decided not in commit
   order but by a clock reading, when the consume statement's `clock_timestamp()`, in a
   one-statement transaction, is at or after `expires − notify.consume_margin` (default
   60 s, a new setting), the same effective deadline used by the submission check and the
   outbox drain; the spec promises no tap consumed at or after that reading is applied and
   makes no promise about commit time or about the workflow applying a tap before
   `expires` ((4).2);
   **creation and cancellation serialized on the guard rows** (the submission locks the
   binding, identity, membership and channel-setting rows `FOR SHARE` and checks under
   them; a cancelling change writes its guard row before its cancel statement, (4).2);
   **a cancellation of an undispatched tap settled in its own transaction** (outbox row
   `settled`, press result refused `cancelled`, the group reopened, or ended if its
   `expires` passed, so its held deliveries are claimable), and an unsent row past its
   effective deadline settled by the outbox drain the same way (the group reopened unless
   its `expires` passed, never ended at the effective deadline); the
   item workflow (counted `kernel` lines, SY-DEC-026) honours the
   request's `stay` (decided only in that stay, else recorded `stale`), `bound` (an
   answer from any source outside it is not applied, the stay resumes, recorded
   `outside_bound`) and `authorization` (consumed by an activity in one statement keyed by
   the request id before a tapped answer is applied: `valid` and unexpired → `applied` with
   `consumed_by`, expired → `cancelled` `expired`, returning the resulting state, so a
   retried activity for the same request returns the same result; the answer has won when
   `applied` commits; not `applied`, no answer is applied, the stay resumes, recorded
   `cancelled` with the reason, and the group reopens if unexpired, a read-back for a
   record already settled changing nothing); the one-tap data file `src/sortyard/api/notify_answers.toml`, default
   deny, listing **answer-to-transition pairs**, shipping `resume → @origin`,
   `rebuild → building`, `recheck → checking`, `wait → waiting`, each matched against the
   decision state's `next` in the item's pinned table with a non-terminal target, an
   answer the pinned table re-points being `console` for that item ((4).3); audit `actor` = channel
   identity, `on_behalf_of` = principal, the service account as transport in the detail;
   **a tapped `rebuild` binds its new run to (channel identity, tapping principal)** per
   SY-DEC-028 (3).4, with credentials resolved by (3).3 and (3).6 within the effective
   rights, the binding carried on the outbox row; `recheck`, `wait` and `resume` keep the
   stored binding; `rebuild` offered only to a recipient with `start_stages` ((4).1);
   **step-up enforced by the API** ((4).5): `requestItemChange` with an answer whose
   pinned transition is not a one-tap pair, every credential, role, invite, removal,
   standing-authorization and gate-override operation, `adoptDefinitionVersion` (served by
   amending SY-DEFINITIONS-REGISTRY-API's operation; the console's Settings > Workflows
   page reacts to `step_up_required` as every console page does), and
   `acceptAddressBinding` when it creates an acting identity
   (served by entry 2), refuse a session whose second factor is older than
   `notify.step_up_max_age` with 401 `step_up_required`, whatever the client; **and on the
   outcome**: every tap and every human session request carries a `bound` of
   (answer, target) pairs (every transition with a fresh second factor, the one-tap pairs
   the pinned table satisfies without), the workflow resolves the answer its decision
   takes to its target in the pinned table, applies nothing outside `bound` or to a
   terminal target, and records `outside_bound` with the answer and target (and
   `step_up_required` for a session). Remove any spec text that accepts
   `withdraw` or a security action from a channel, lets a one-tap answer skip the
   principal's current rights, computes `answerable` for the caller's role only, sends the
   workflow signal inside the transaction, checks step-up only in the console or only on
   the requested answer, classifies one-tap by answer name alone, offers `resume` in an
   escalated stay, or runs a tapped rebuild
   under another principal's binding. Acceptance test: `tests/test_notify_answer.py` (a one-tap answer becomes a
   request on the item's timeline attributed to both parties; a second press, an expired
   one, one from another address, from a revoked binding, from a principal who lost the
   right, and `withdraw` each refused, the reason recorded in the AuditLog and the press
   record while the channel gets only the fixed reply code; a press on an old button
   after another recipient's answer was granted, and a vendor retry of a granted press
   after the presser lost the item's project, each get back a reply naming no answer, no
   answerer and no grant; an answer not in the data file refused; a policy rule mapping a tapped `resume` to `withdraw`, and an item default of
   `withdraw` with no matching rule, each leave the item in its stay, recorded
   `outside_bound`; an item pinned to an adopted table with `resume = "withdrawn"` or
   `recheck = "merging"` gets a console button for that answer, a tap of it refused
   `console_only`, a session's request for it without a fresh second factor refused
   `step_up_required`, and a tapped `wait` that a policy rule maps to that `resume` recorded
   `outside_bound`; `adoptDefinitionVersion` from a session with an old second factor
   refused `step_up_required`; a rolled-back submit sends no signal; a signal lost after commit is
   resent and acted on once; a tap that reaches the workflow after the stay ended is
   recorded `stale`; a member's and an owner's `answerable` differ as the policy says;
   `requestItemChange` with `withdraw` from a session with an old second factor, called
   directly without the console, refused `step_up_required` and accepted after
   re-authentication; a stale session's `resume` that a policy rule or the item default
   maps to `withdraw` leaves the item in its stay, recorded `outside_bound` with
   `step_up_required`, and the same request with a fresh second factor withdraws; no
   `resume` button in an escalated stay; a not-granted tap reopens the group and a later
   retry tap is taken; a group ended by an answer writes `edit` rows only for `edit`
   channels, and no `edit` row's update (as claimed by the dispatcher) contains the
   answer, the answerer or why the group ended; a rebuild tapped by a principal other than the stored binding's runs bound
   to the tapper with their credential, and one by a recipient without `start_stages` is
   not offered; `listEvents` and `streamEvents` served from the ledger, resumed from
   `Last-Event-ID`, readable by `notifier`; a request not granted that records a decision
   pass and returns to the original stay leaves the group open and prepares no new group,
   and a later tap in that stay is taken; a vendor retry of a refused press, delivered
   after the group reopened, returns the stored refusal and acts on nothing, while a new
   tap with a new interaction is taken; a tap from a channel whose `one_tap` was turned
   off after the notification was sent refused `console_only`; with a channel's `one_tap`
   false no `fill` row is written or claimed for it and its claimed `send` and every
   `edit` carry no title, reason or question; a claimed item `send` carries no project,
   item id, title, state, reason or question and its `link` names neither project nor
   item, and that link opened by another principal's session, or by the principal after
   losing the item's project, shows not-found; a fill attempt reported `retryable`
   before a revocation leaves `fill_claimed` set and the revocation writes a trailing
   `redact`; a fill attempt reported `retryable` (its row back to
   `pending`) when the channel's `one_tap` is turned off gets its `fill` row closed and a `strip` pair for its delivery, the second trailing; a delivery whose group ended and
   whose closing edit was never applied is still stripped when its channel's `one_tap` is
   turned off or the channel is drained; a channel deleted from `notify.channels` without
   being named in `notify.draining_channels` recorded `draining` on the API's next read,
   with its strip rows written; a fill claimed under `send_window` 30 s and
   `vendor_settle` 60 s, the settings then reloaded to 5 s and 20 s, and a `redact`
   written: its trailing row carries the 90 s hold; a trailing `redact` with the fake
   database clock stepped past `notify.redact_deadline` before any attempt is still
   claimed and applied, and is closed `redact_failed` only after its minimum attempts;
   the first row of a pair answered `gone` leaves the trailing row open; a fill reported
   `overran` after a `redact` was written gets a new trailing `redact`; an unsent tap past its effective deadline but before
   `expires`, settled by the outbox drain, reopens the group and another recipient's held
   delivery is then sent; a `redact` row due after `expires` is still claimed and
   applied; a delivery queued before
   the recipient's removal, or retried after it, closed `ineligible` and never sent; a
   `fill` claim racing a project-scope removal either commits first and is found by the
   removal's sweep (a trailing `redact` written for its delivery) or reads the removal and
   is closed `ineligible` with no content in its claim, never neither; an
   open stay whose entering Event became visible below a prepared `seq` returned by
   `listUnpreparedStays`; a tap accepted and then, before the workflow applies it, made
   stale by its binding's revocation, the principal's removal or loss of the right or the
   channel's `one_tap` turned off, recorded `cancelled` and
   not applied, while one applied before the change stands; a submission and a binding
   revocation run concurrently in both commit orders, and in neither is a `valid` record
   left after the revocation commits; a consume activity whose completion is lost after
   `applied` committed, retried for the same request, returns `applied` and the answer is
   applied once; a consume whose `clock_timestamp()` falls within `notify.consume_margin`
   of `expires` (the database clock set forward in the test) cancels the record `expired`
   and applies nothing, while one whose reading falls before it is `applied` even if the
   workflow applies it after `expires` (and the group, ended at `expires` by the API,
   stays ended); a tap cancelled before its signal is dispatched leaves no group in
   flight: its outbox row is never sent, the group reopens, and another recipient's held
   delivery is sent and their tap taken; an `edit` row for a recipient who lost the item's
   project but is still a workspace member closed `ineligible` and never sent; a trigger
   row whose Event was skipped by the cursor and whose stay ended before reconciliation
   drained `drained_ended` by the API's drain after a restart; a claim while another
   recipient's tap is in flight closes no row, and the rows are sent when a refusal
   reopens the group; an escalation Event and its transition Event prepare one group,
   whichever is read first; every claim of a row leaves its own attempt record; with
   `sy-notify-outbox` on main, an outbox row drained by
   `prepareNotifications` and an outbox row of an ended stay drained with nothing prepared).
   Open points: whether the outbox rows are read through `listUnpreparedStays` or a
   separate drain operation, exact error codes, the reason
   text format, the outbox drain interval, the policy rule encoding for several roles,
   step-up for API callers without a browser, how a role or scope change finds the
   authorizations it cancels, the lock order among the four guard rows, the `notifier` column in
   `spec/PERMISSIONS.md`, the SSE keep-alive and filter parameters, the `edit` attempt
   bound, the data file's syntax for an answer-to-transition pair, whether a workspace may
   add pairs for its own renamed states (default deny keeps them `console` until it does),
   whether the registry's second rules-level-9 step (project rule values) should show the
   adopting admin which one-tap pairs the table's rule keys make reach a release slot,
   and how the console's Settings > Workflows page shows which answers of a table are
   one-tap.
5. **`sy-notify-email`**: *SMTP channel adapter.* **Spec amendments:** address = verified
   mailbox; **email establishes no acting identity** ((1).2): `inbound = false`, `receive`
   raises `NotInteractive`, and every button, one-tap answers included, is a console link
   where the signed-in session answers; no MAC'd action link; the `bind` link opens the
   console and is redeemed and accepted by the starting principal's session ((1).3);
   `edit = false` (`edit` never called); a hard bounce is reported as a permanent failure
   and marks the binding `failing` ((3).1); `List-Unsubscribe` to the preference page; the
   strict SMTP fake under `tests/contracts/smtp/`; **the message carries no item content**
   (no title, reason or question: the fixed text, the workspace name, the answer labels
   and the console link, (2).5). Remove any spec text that acts on a
   link's GET or POST without a session, puts an item's title or question in an email, or
   attributes an email answer to the binding.
   Acceptance test: `tests/test_notify_email.py` against the fake (message shape; every
   button is a console link with no action token; `receive` raises `NotInteractive`; a
   forwarded message's link reaches only the sign-in page and acts as nobody; the message
   contains none of the item's title, reason or question; a `bind`
   link redeemed by another principal's session refused; a bounce marks `failing`). Open points:
   HTML and text templates, bounce detection (DSN parsing or provider webhook), sender domain
   alignment (SPF, DKIM) as deployment guidance.
6. **`sy-notify-slack`**: *Slack channel adapter.* **Spec amendments:** address =
   `team_id/user_id`; messages to the user's direct message only; `receive` verifies the `v0`
   signature with a five-minute timestamp window and takes the address from the payload's
   `user` and `team`, never from button values; `edit(ref, update)` by `chat.update`
   ((1).2, (2).4); a `confirm` only proves the address, the principal accepts in a session
   ((1).3); a press is answered with the API's fixed reply text only, never the outcome or
   the answerer ((4).4); a `redact` update is applied by the same `chat.update` ((2).5);
   **`send` posts only the content-free message (fixed text, console-link buttons) and the
   item's content and one-tap buttons arrive by `edit(ref, notification)` (`chat.update`,
   the `fill`), so no `chat.postMessage` carries item content and the push notification
   shows only the fixed text** ((2).5); **the `fill` comes only while the channel's
   current `one_tap` is true: with `notify.channels.slack.one_tap = false` the adapter is
   never given a `Notification` with content and the message stays the content-free one
   with console links, as an email's** ((4).6); a `strip` is the same `chat.update` back to the
   content-free rendering; the strict fake
   under `tests/contracts/slack/` held to Slack's published Web API description. Remove any
   spec text that posts actionable buttons to a shared channel. Acceptance test:
   `tests/test_notify_slack.py` (signed press accepted; stale or bad signature refused; a
   press by a user other than the addressee refused by the API; `edit` sends a contract-valid
   `chat.update` with no buttons for the stored ref; `send` posts no title, reason or
   question and a `fill` posts them by `chat.update` on the stored ref; with `one_tap`
   false the fake's message never shows title, reason or question; Slack's retry of one interaction
   yields the same `interaction`, a second click a new one). The adapter supplies the
   `Answer`'s `interaction` from Slack's identifier of the press ((1).1, (4).4). Open
   points: Slack app manifest and scopes, Enterprise Grid team ids, rate limits, confirming
   against Slack's documentation that `chat.update` raises no new mobile notification, which
   payload field is the `interaction` (and how retries are recognised, such as
   `X-Slack-Retry-Num`), which `chat.update` errors mean the message is `gone` (such as
   `message_not_found`, `channel_not_found`) and which are retried ((2).5).
7. **`sy-notify-telegram`**: *Telegram channel adapter.* **Spec amendments:** address = numeric
   `from.id`; binding by deep link `start=<notification id>` ((1).3); webhook secret token
   required and compared in constant time; `callback_data` fits 64 bytes (a short reference,
   not the full notification); `edit(ref, update)` by `editMessageText` on the stored
   `chat_id` and `message_id`, with `text` = the update's text and no inline keyboard, so
   one call shows the outcome and removes the buttons ((1).2, (2).4); never
   `editMessageReplyMarkup` alone, which cannot change the text; the strict fake checks
   `editMessageText` against the vendored contract and shows the message as edited;
   `answerCallbackQuery` carries the API's fixed reply text only, never the outcome or
   the answerer ((4).4), and a `redact` update is applied by the same `editMessageText`
   ((2).5); **`sendMessage` carries only the content-free message, and the item's content
   and inline keyboard arrive by `editMessageText` on the stored message (the `fill`), so
   the device notification shows only the fixed text; a `strip` is the same call back to
   the content-free rendering** ((2).5); **the `fill` comes only while the channel's
   current `one_tap` is true; with it false the message stays content-free** ((4).6); the deep-link `/start` only proves the vendor-reported id, which the
   principal accepts in a session ((1).3); the strict fake under
   `tests/contracts/telegram/`. Remove any spec text that keys on `@username` or uses
   long-polling `getUpdates` in production. Acceptance test: `tests/test_notify_telegram.py`
   (press with the secret accepted, without refused; deep-link binding proven, and live only
   after acceptance; 64-byte limit; `edit` sends a contract-valid `editMessageText` for the
   stored message, after which the fake shows the update's text and no button;
   `sendMessage` carries no title, reason or question and a `fill` carries them by
   `editMessageText`; with `one_tap` false the fake's message never shows title, reason
   or question; a redelivered update yields the same `interaction`, a second press a new one). The
   adapter supplies the `Answer`'s `interaction` from Telegram's identifier of the press
   ((1).1, (4).4). Open points: whether the keyboard is removed by omitting `reply_markup`
   or by an empty `inline_keyboard`, text formatting (`parse_mode`) and the 4096-character
   limit, the `callback_data` encoding, group-chat refusal wording,
   bot blocked detection, whether `callback_query.id` or `update_id` is the
   `interaction`, confirming that an edited message raises no new notification on
   Telegram's clients, which `editMessageText` errors mean the message is `gone` and
   which (a blocked bot among them) are retried ((2).5).
8. **`sy-notify-webpush`**: *Web Push channel adapter.* **Spec amendments:** address = the
   subscription endpoint, its `p256dh` and `auth` stored on the binding as the address's
   delivery `material` and passed to `send` in the claimed row's `Address` ((1).1, (5).2),
   the adapter encrypting each bind and item message with them (RFC 8291 §2.1); no other
   route to the binding's keys; subscription made in a
   signed-in console session and confirmed by a `bind` push whose click opens the console,
   where the starting principal's session redeems and accepts it ((1).3); RFC 8291 payload
   encryption and RFC 8292 VAPID (keys in the credential store); **Web Push establishes no
   acting identity** ((1).2): `inbound = false`, no MAC'd action, every action opens `link`
   in the console (`clients.openWindow`) where the signed-in session answers; `edit = false`;
   404 or 410 reported as a permanent failure, marking the binding `failing` ((3).1); the
   strict fake under `tests/contracts/webpush/` with the RFC test vectors; **the payload
   carries no item content** (the fixed text, the answer labels and the opaque `link`,
   (1).1), **and the service worker never fetches item content or shows any in a
   notification**: the notification shows the payload's fixed text, and a click opens
   `link` in the console, where the question is shown, (2).5);
   **the endpoint is an untrusted destination** ((1).3): the adapter, at every `send`,
   refuses a host outside `notify.webpush.push_services`, any scheme but `https`, any
   port but 443, and any resolved address that is not public (loopback, private,
   link-local, unique-local, multicast, cloud metadata), connects to the address it
   checked without resolving again, follows no redirect and reads no response body beyond
   the status and `Location`, reporting a refusal as a permanent failure. Remove any spec
   text that answers from the service worker without the console, has the service worker
   fetch an item's title, reason or question or put any in a browser notification, or
   sends to an endpoint that has not passed the destination check. Acceptance test:
   `tests/test_notify_webpush.py` (encrypted payload, made from the `material` of the
   `Address` given to `send`, decrypts in the fake; `send` with no `material` refused; a bad VAPID JWT
   refused by the fake; 410 marks `failing`; the payload carries no action token and every
   action is a console link; `receive` raises `NotInteractive`; the payload contains none
   of the item's title, reason or question; the service worker, given a payload, shows
   only its fixed text and makes no request to the API before a click; an endpoint whose host resolves to a loopback
   or private address, one answering with a redirect, and one outside the allow-list are
   each refused without a request reaching them). Open points: payload size limits per
   push service, the service worker's action UI per browser, VAPID key rotation, the
   shipped `notify.webpush.push_services` host list per browser vendor, and egress
   configuration guidance for the dispatcher's network.
9. **`sy-console-notify-settings`**: *Console: Settings › Notifications.* **Spec amendments:**
   the screen binds and removes addresses per channel (confirm flow, Telegram deep link, push
   subscribe), redeems email and push `bind` links and asks the principal to accept a
   proven address (showing the vendor-reported Telegram id and name), running the
   re-authentication when the API refuses that acceptance `step_up_required` ((1).3), and
   shows a viewer's binding as delivery-only ((4).1), lists them
   with pending, proven, live, `failing` and revoked state, and sets channels per event kind
   (opt-in); the item page opens with a `console`-mode answer preselected from a notification
   link (for email and Web Push every answer, one-tap included, is given here by the
   session, (1).2) and, when the API refuses an action `step_up_required` or the timeline
   records a request `outside_bound` with `step_up_required` ((4).5), runs the
   re-authentication and sends it again (the console does not decide when step-up is
   needed; the API and the workflow do), and shows `step_up_unavailable` as a deployment
   that has configured no step-up rule ((4).5), with no fallback; the in-app list of
   notifications, including a binding marked `failing` and the outcome of the principal's
   own channel taps, which the channel itself is never told ((4).4).
   It shows only channels enabled in `notify.channels` (a draining channel is shown as
   taken out of service, with no bind). The route `/notify/<notification id>` resolves
   through the API to the item's decision with the answer preselected, only for the
   notification's own principal who may see the item, and shows not-found otherwise
   ((1).1); the console's service worker shows a push's fixed text only ((2).5). Remove any spec text that offers
   withdraw without step-up or lets one principal edit another's bindings (owner and admin may
   only remove). Acceptance test: console tests (`console/`) for binding states and
   acceptance, the preference matrix, the preselected answer and the step-up prompt on
   both a refusal and an `outside_bound` outcome. Open points: layout in
   the catalog's components (SY-DEC-023), copy, the in-app list's retention.
10. **`sy-auth-adapter-boundary`** (SY-DEC-028's Build entry 1): *Auth adapter boundary.* Not
   one of this record's own entries; amended because the step-up of (1).3 and (4).5 needs
   a port change it owns. **Spec amendments:** the `AuthProvider` port's `begin` gains an
   optional argument, `begin(redirect_uri, state, reauth: Reauth | None = None)`,
   `Reauth(max_age, requested_at)`, asking the adapter for a sign-in that re-authenticates
   with a second factor no older than `max_age`; a call without it behaves as SY-DEC-028
   (1).2 says; core accepts the resulting `Assertion` as step-up evidence only when
   `second_factor.asserted`, `second_factor.at` is at or after `requested_at`, the
   request bound by `state`, and `at_source` is `factor`; **`SecondFactor` gains
   `at_source` (`factor`, `auth_time`, `issued_at`, or absent)**, `factor` set only when
   the issuer's configured **step-up rule** holds (an exactly-equal `acr` or
   authentication-context value the issuer is configured to emit only when a second factor
   is presented in that authentication, requested in the re-authentication and present
   in the token beside SY-DEC-028's factor evidence, or a provider API reporting the
   factor's own use; a configuration naming no such rule, or one the issuer's table row
   does not offer, refused), `auth_time` when only the authentication time was read, the
   OIDC evidence code setting `issued_at` when it falls back to `iat` (`_auth_time`,
   `src/sortyard/auth/evidence.py`) and the token adapter refusing a
   `second_factor_at_claim` of `iat`; every step-up freshness check accepts only
   `at_source` = `factor` ((4).5), and an issuer with no step-up rule makes the operations
   that need step-up answer 403 `step_up_unavailable`; so the session record
   (`sy-session-cutover`'s) stores `at_source` beside `second_factor.at`, admitted with this
   entry's follow-up if that one is already built; an adapter with no
   browser flow raises `NotInteractive` for
   `begin` as today, and a new bearer token passed to `complete` counts as step-up under
   the same rule; the strict fake adapter honours `reauth` and can be told to ignore it,
   so core's refusal of a stale factor is tested. If the entry is already built when this
   record is applied, the same text is admitted as a follow-up item before entries 2 and
   4. Acceptance addition (`tests/test_auth_adapter.py`): a `reauth` sign-in with a fresh
   factor is accepted as step-up; one whose `second_factor.at` predates `requested_at`
   (the adapter ignored the request) is refused; a `reauth` sign-in whose ID token has a
   fresh `iat` and no `auth_time` (the fake told to omit it) is refused as step-up while
   the sign-in itself still succeeds; a `reauth` sign-in with a fresh `auth_time` and `amr`
   with `mfa` but without the configured step-up `acr` (the fake told to model a
   remembered device) is refused as step-up; with no step-up rule configured, a fresh
   sign-in never satisfies step-up and the operation answers `step_up_unavailable`; a
   bearer token reissued with a new `iat` and its old `auth_time` does not satisfy
   step-up; `begin` without `reauth` is unchanged; a
   token adapter's `begin` with `reauth` raises `NotInteractive` and a re-authenticated
   bearer token (a fresh `auth_time` and the configured step-up `acr`) satisfies step-up.
   Open points: per provider, which step-up rule is offered (the issuer policy and `acr`
   or authentication-context value that forces a factor every time, or the provider API
   that reports the factor's use), the table rows that offer none; how the re-authentication is requested
   and proven (OIDC `prompt=login` and `max_age` with `auth_time`, Entra claims
   challenges, Google and WorkOS behaviour, Firebase re-authentication on the client),
   and whether `max_age` is honoured by every listed issuer.

## SY-DEC-043 — The one-pass workflow: local proof, one review, one fix round that answers every finding (2026-12-07)

- **Context:** overnight 2026-12-06 to 12-07 no Sortyard item merged. All four queue items were stuck in review loops:
  - two hit no-progress at green on an unchanged head (sy-queued-amend, sy-review-verdict-recorded-40);
  - one had a stale finding re-raised for three rounds although the fixer quoted the code that already did it (sy-held-first-and-ask);
  - one had two findings where fixing one reopened the other (sy-observability-export).

  On 12-06 one or two hand-driven Claude Code instances merged 13 pull requests while the three-slot queue merged 4. Owner intent I118 (12-07): "change the workflow to work as you would ... the only difference is that the system has to work locally". Owner intent I119: a shortfall is the job workflow or its parameters.
- **Choice:** a level 9 state table, `src/sortyard/kernel/item_states_one_pass.toml` (`states.one_pass_text`). It ships in the image beside the default and is adopted through the definition registry (SY-DEC-040) by the workspace or a project. The shipped default stays `item_states.toml` until the plan's A1 makes this one the default. The flow (the file's header has each transition):
  - **Build with local proof.** A build ends with proof made in the worker, never in a deployed environment. The proof is `{what, command, output}` for both the tests and the changed system started and exercised (Postgres 16 and helm via `estate-ci-services start`; no docker), and it is recorded on the item. Without both, the build is `unproven`, and a person decides.
  - **A red check before the review** goes to `fixing-checks`, a fix that must commit, and then back to `checking`, so the review is never skipped.
  - **One full review.** Green checks go to one full review. A full review names each finding's kind. When blocking findings do not all fit the result, one entry blocks for them.
  - **One fix round that answers every finding.** The fixer answers each finding:
    - `fixed`, only with a commit this round;
    - `already-fixed` or `stale`, with the code that does it;
    - `disagree`, with why;
    - `conflicts-with`, naming another finding handed in.

    A commit is `fixed`, and answers alone are `replied`; both go to `checking-after-fix`, then merging, with no verify review. A finding without a valid answer, or a security or data-loss finding not answered fixed, already fixed or stale, is `unresolved`, and a person decides. Every other answer is recorded on the item and does not block.
  - **Red after the fix.** A red check after the fix goes back to `fixing`. A fix with no commit and nothing to answer is `no-change`, and a person decides.
- **Not by the table:**
  - An operator's `recheck` or `rebuild` after the review leads where it always did, so checks and a review run again; that is the operator's choice. The table's own answer is `resume`.
  - A capacity wait in a fix goes back through the build, whose next review is a verify round of the recorded findings.
  - `moved` in merging (the branch brought up to date) goes to CI after the fix, then merging.
- **What it took in code:**
  - From level 9 an executor stay's detail names the outcomes its state takes (`outcomes`), and a Job started again on another credential is asked the same. The launcher asks a build for proof only when `unproven` is taken, and a fix for answers only when `replied` is taken; an older table is briefed as before.
  - The observer holds the stay's contract whatever worker image ran it: a bare `built` is `unproven`, and a fix without answers is `unresolved`.
  - The entry point reads the proof and the answers from the last line of the agent's answer that holds them (the estate wrapper may print a notice after). The answers travel as codes by the brief's order (`c<n>` names the other finding) with reasons beside them, cut to fit the termination message.
  - The API serves a proof as what was run and the answers as their codes: what a command printed and what a fixer wrote stay on the item's record.
  - The lane's check-limit applies to every CI state.
  - No rule moved into code: the flow is the table's.
- **Adopting it:** adopt this table at the workspace (or a project) once a release that carries it, and a worker image built on that release, are installed. Adopt more widely once the release before them is no longer a rollback target, because that release does not read `unproven`, `replied` or `unresolved`: after a rollback, an item on this table whose stay reports one of them waits out its limit and goes to a decision. Canary first.
- **Supersedes in PLAN-2026-12-06:**
  - R3 (verify scoped) is dropped, since there are no verify rounds.
  - R1 is reduced to recording findings and answers for history and the convergence measure.
  - A1 becomes "this table is the shipped default".
  - L2 (level 10 forms) is parked unless a later item needs it.
- **How to reverse:** adopt another table version for the workspace or project. Items already admitted keep the table they were pinned to.
- **Amendment (2026-12-07, plan item A1, sy-change-one-pass-default):** this table is the shipped default. `src/sortyard/kernel/item_states.toml` now holds it, under the key documentation the old default carried; `item_states_one_pass.toml` is gone and `states.one_pass_text` names the shipped text. A workspace or project that adopted nothing runs it from the next install. The table before it (fix, then a verify round of the recorded findings) is the test fixture `tests/item_states_verify.toml`: the workflow and runtime tests written for verify rounds, the no-progress stop and the version replays run on it, passed to the workflow or adopted through the registry as a deployment would. An item admitted under the old default keeps it. The suite hung with this table as the default because the runtime tests' scripted agent gave no proof and no answers, so every admitted item stopped at `unproven` or `unresolved` and the tests waited out their deadlines; the scripted agent now answers what a brief asks, and the end-to-end test of the default asserts the proof is recorded.
- **Amendment (2026-12-07, after batch 2 and 3 ran on the queue):** a finding the fixer leaves without a valid answer goes to a person only when it is a security or data-loss finding. Any other unanswered finding is recorded as unanswered (`-` in the answer codes, open in `getItemFindings`) and does not hold the item. Why: on the first nine queue items under W1, three (sy-single-writer twice, sy-red-on-base) stopped at `unresolved` on one design-judgment finding of no blocking kind, each answered by hand. Owner intent I118 puts only "an unfixed security or data-loss finding" with a person. A fix with no answers at all is held the same way: only its blocking findings are unresolved.
- **Amendment reverted (2026-12-07, independent audit of the day's merges, finding S3):** the amendment above is withdrawn. A finding the fixer leaves without a valid answer goes to a person again, whatever its kind; a fix round that answers nothing is not `replied`. The kernel side still judges every worker image's fix result alike (malformed codes count as unanswered) and keeps a full review's finding kinds only where the stay's table lists them, except a security or data-loss kind, which is kept whatever the table lists so that no scope sets the finding aside (the table's list still decides what blocks). Each answer code is judged for its finding: `u` answers a failing check only, and a conflict must name another finding handed in; any other code is unanswered. Separately (S3, #223): a security or data-loss finding is never outside an item's scope.
- **Amendment (2026-12-07, trust work T1, owner intent I120: proof the worker runs, not proof the model writes):** the model's printed proof line was the build's only evidence, and the independent audit of the day's merges found it was a claim nobody checked. Now:
  - A repository's lane file declares its proof commands: `proof = { tests = "...", system = "...", seconds = N }` on its `[[repositories]]` entry (`sortyard.kernel.capabilities.Proof`; `lane_example.toml`).
  - A Job of a build or fix whose state takes `unproven`, on a repository that declares proof, has a fourth container, `proof`, of the lane's worker image: no lane secret, no stored credential, no token, and not the agent's workspace; its environment is an allowlist (PATH, LANG, LC_ALL, TZ, a home and temporary directory of its own). Once the agent and every process it started are gone, the agent container's entry point empties the `handoff` volume of whatever the agent put there and hands the committed head over as a git bundle, sealed with a key `clone` gave it and the proof container (the agent could not read it). The proof container takes its keys out of their files, verifies the seal, fetches the bundle, empties the handoff, and only then runs each command (`sh -c`) in a fresh checkout of that head of its own, within the proof's seconds together. It records each one's exit status, the head and the end of its output (masked by the one redaction of S1, `sortyard.redaction`, before it is cut), kills what each left, and seals the result with a second key that only it and `push` hold.
  - `push` waits for the sealed proof (anything else in its place is passed over) and takes it only for the head it pushes; it is carried on every result of the build or fix. `built`, `fixed` and `replied` stand only when both commands exited 0 on that head; otherwise the result is `unproven` (the work is pushed all the same) and a person decides. A repository that declares no proof commands has every such build unproven. `fixing` and `fixing-checks` now take `unproven` (to a decision).
  - The observer holds the same rule whatever worker image reported (`capabilities.proven`): a proof without the worker's exit status and head, a red one, one of another head, or one of other commands than the lane declares for the repository is unproven; entries without an exit status (a model-printed proof) are not recorded. The termination message is `push`'s, a container no agent code runs in (SY-DEC-012): that is the attestation the kernel reads.
  - The agent is given the proof's seconds less, and is told the commands so it can run them first. Nothing the agent writes about a proof is read.
  - The API serves each proof entry's kind, command (masked), exit status and head; the output stays on the item's record (S1).
- **Amendment (2026-12-07, trust work T2, owner intent I120: "reviewed" means the commit the reviewer saw):** the audit of the day's merges found code written after the review (a fix round's commits) merged as reviewed: the merging stay's head was the fix's, and the merge adapter compared the pull request's head with it. Now:
  - The merge adapter reads the commit the item's last review gave its verdict on from the item's record (`Items.reviewed_commit`: the head of the stay a reviewing stay left for with the outcome approved or findings, as the ledger recorded it), not from the stay. It merges only that commit, or that commit with merges of the base alone on top, and the merge records it (`reviewed` on the merged stay).
  - Anything else is `unreviewed` (the shipped table: merging → reviewing), naming the reviewed commit as `since`. That review is told to review only the diff since, and gives a full verdict, never a verify round: its findings are the record from there. One review per new diff.
  - A table whose merging does not take `unreviewed` keeps reading the stay's head, as before (an adopted older table: the estate's scopes follow the shipped default).

## SY-DEC-044 — The estate worker image (ghcr.io/noncelogic/walwarden-worker) is built for every worker-touching pin, by a workflow the follower dispatches (2026-12-10; the original SY-DEC-032 number collided with the product-errors record on main)

- **Context:** the on-prem install follows sortyard main through estate-gitops' follower
  (`sortyard-onprem/follower.py`, README "Following main"). A pin whose range changed
  `src/sortyard/services/worker.py` was held: someone rebuilt `ghcr.io/sortyard/walwarden-worker`
  with `sortyard-worker/build.sh` on the new sortyard image, edited the digest in by hand and
  merged, so every worker-touching merge waited on a person. The coordinator asked for this to be
  removed with no new gate (origin: harness, 2026-12-03).
- **Choice:**
  - estate-gitops `.github/workflows/worker-image.yml` builds `sortyard-worker/` on a given
    sortyard image by digest (`workflow_dispatch` inputs `base`, `sortyard_commit`; a push to main
    under `sortyard-worker/**` builds on the pinned image) and pushes
    `ghcr.io/noncelogic/walwarden-worker:<sortyard commit>-<estate commit, 12>` with the run's own
    `GITHUB_TOKEN`. The image is labelled with its base's digest and the estate commit it built,
    and stays public (pulled with no credential, no pull secret).
  - When the worker entry point changed, the follower finds the run for that commit **on that
    base** (its run name carries both, so a republish on a new image builds again), or dispatches
    it with an installation token of `actions: write` alone. It waits up to 10 minutes and reads
    the image by the run's tag. It checks the manifest's sha256, both labels and an anonymous
    pull, then pins the worker with the rest (`source.yaml` `worker`, the lane files,
    `follower.yaml`) with no hold.
  - A build that failed, has not finished or does not check out keeps the hold, with the run's
    link and reason. The pull request's title and body are written again on every run from that
    run's facts, so nothing pins a stale worker and a cleared hold is never left standing.
- **Credential:** the workflow pushes with its own `GITHUB_TOKEN`. The image is
  `ghcr.io/noncelogic/walwarden-worker` — the **same organisation** as the pushing repository
  (`noncelogic/estate-gitops`), so the run's `GITHUB_TOKEN` creates and pushes the package and is
  granted admin on it with no further step. No personal token is stored. The earlier target
  `sortyard/walwarden-worker` needed estate-gitops granted Write across organisations ("Manage
  Actions access"), which **GitHub does not offer** — the picker lists only sortyard-org
  repositories, so no owner click can grant it (verified 2026-12-10). Moving the image into
  `noncelogic` removes that cross-organisation grant entirely. The one-time step that remains is
  the same for any new GHCR package: an admin of the **noncelogic** organisation sets the package
  public once (GHCR makes new packages private; container-package visibility has no REST API) so
  the cluster pulls it with no credential.
- **To reverse:** remove the dispatch from the follower; it holds worker-touching pins again,
  and the workflow can stay for builds by hand.

## SY-DEC-045 — The spec stage: an ask becomes a spec of record, in the item's slot, before any build (2026-12-14)

- **Context:** the design of record is docs/decisions/spec-stage.md (SORTYARD-283, sortyard#327).
  Owner intent I127 (no person in the loop for work to start) and the 12-13 registry rebuild:
  of 129 open backlog entries only 4 had a spec the queue could build, so the lead's own spec
  writing was the factory's limit.
- **Choice:**
  1. A project adopts the table `states.spec_stage_text()` gives: the shipped table with a
     `specifying` state, owned by the spec writer (`spec-writer`), between the scheduler's grant
     and the build. It holds the item's lane slot: the spec Job is real work, and Pegasus's
     limit is its processor, so it is bounded by the lane's slots like a build.
  2. An item admitted with a spec of record passes the stage at once, with no Job. An ask
     (`runner = "ask"`: an outcome and nothing else) is admitted only under a table with the
     stage (else `no-spec-stage`), and gets a read-only spec Job (mode `spec`): the clone at the
     base, the agent command's `spec` mode on Codex like a review (I74), on the review stage's
     provider and credential (`CHOICE_STAGE`). Its answer is `{"spec": {..}}` or
     `{"needs-spec": "<why>"}`; a spec too big for the termination message is printed whole to
     the Job's log and read back by its digest, as a review's findings are.
  3. The kernel, not the Job, holds the written spec to admission's three checks
     (`admission.spec_of_record_reasons`: `spec_reasons`, `feasibility_reasons`,
     `consistency_reasons` with its case-contradicts-scope rule) as a platform spec. One that
     passes is written as the item's next input version (`admission.specified`, idempotent),
     with `runner = "platform"` and the ask beside it; the build reads the latest version, so it
     never sees the ask. One that fails ends the stay `infeasible` (it names what is not there)
     or `needs-spec`, with the checks' reasons: a person decides (`change-spec`, `withdraw`,
     `wait`), and nothing is built on the ask.
  4. The feeder takes asks for a lane whose feeder entry says `take-asks = true`.
- **Differs from the design doc:** the doc put `specifying` before planning with
  `slot = "release"`. Here it follows the grant and holds the slot, so a person's `change-spec`
  goes to the build through the existing `@fix` rule with its slot, and asks are never started
  faster than the lane builds. The spec stage binds no credential-precedence run of its own.
- **Rollback:** a release before this one does not know the `spec-writer` owner, nor the
  follow value `spec-stage`. Before such a rollback, a project that follows or adopted the
  spec-stage table goes back to its earlier table, and every item pinned to the spec-stage table
  that has not passed `specifying` (queued ones too) is withdrawn first; the feeder file names
  `take-asks` only for a lane that takes asks, so an image-only rollback of a deployment with
  none is unaffected.
- **Guards (from the one review):** a build or fix Job is never made while the item's spec is
  still an ask (`UNRUNNABLE`), whatever answer sent it there (restart, say); a person's spec for an
  item admitted as an ask (change-spec, amendItem) is held to the same three checks; the stage
  writes only while the latest input is still the ask (a stale result never overwrites a
  person's), and only when its stay is still open; `takes_asks` holds only for a table whose
  grant leads to the spec writer; the written acceptance tests lose the user-flow flag, so the
  build writes the user-flow test that fails on the base (I123) rather than trust a test the
  model named; a spec Job takes no stored credential (its use would have no stage to be
  recorded under, SY-DEC-028).
- **To reverse:** adopt the project's earlier table again; asks are then refused at admission.

## SY-DEC-046 — The design workflow: a risky item is designed and its design reviewed, in its slot, before any build (2026-12-14)

- **Context:** the design of record is docs/decisions/design-workflow.md (SORTYARD-284,
  sortyard#329; FIX-CHECKLIST class 2). Risky items (credentials, evidence, chart, RBAC) looped
  through fix rounds, each closing one named instance while the next review found a narrower
  one; they converged only when a person supplied a single-rule design. Until now they were kept
  off the queue by a person's `runner: local-agent` tag.
- **Choice:**
  1. A project adopts the table `states.design_stage_text()` gives, or follows it
     (`follow: "design-stage"`, the image's default with the design workflow, so it never
     drifts): the shipped table with two states between the scheduler's grant and the build,
     `designing` (owner `designer`) and `design-review` (owner `design-reviewer`). Both hold
     the item's lane slot, as the build they precede does.
  2. **Routing by one rule** (`admission.declared_holds`): an item is risky when its spec
     declares a doctrine hold, R1 to R10, in its `holds` field (any shape) or on a `Holds:` line
     at the start of a line of any other text of the spec (RUNNER-DOCTRINE: "Holds: R1, R4" next
     to the cases). Prose that mentions a rule is not a hold, and "Holds: none" holds none. The
     designer sends an item that holds none on to its build at once, with no Job (`not-risky`);
     a risky one gets a read-only design Job.
  3. The design Job (agent mode `design`) answers `{"design": {rule, place, covers, doctrine,
     unchanged}}` or `{"needs-direction": "<why>"}`. The kernel holds the design to
     `admission.design_reasons`: one rule and the one place it lives (each one string), the
     cases it covers, the doctrine rules it touches (every rule the item holds among them) and
     what it does not change. One that passes is written onto the item's spec (`design`, with
     its `round`) as the next input version; one that fails ends the stay `needs-direction`.
  4. The design review Job (mode `design-review`) answers `approved` (to the build), `revise`
     (to the designer, which is told the review's reason) or `to-doctrine` (the design needs a
     rule the doctrine lacks: a person). One revision round, as the change workflow has one fix
     round: a `revise` of the second design is `unagreed`, a person's.
  5. `needs-direction`, `to-doctrine` and `unagreed` are never answered by the table; a person
     answers `continue` (the stage asked again: the designer after amending the spec, the review
     once the lead has added the rule to RUNNER-DOCTRINE), `withdraw` or `wait`. Doctrine is
     never amended by the workflow itself.
  6. Every design-workflow outcome names its phase (`designing`, `design-review`) and the rules
     the item holds (`holds`); the item's `stop` already names the phase and the pinned table
     version (I112).
  7. Both Jobs run read-only on the review's provider (Codex, I74), like the spec stage
     (SY-DEC-045): a read-only token, the clone at the base, nothing pushed, no stored credential
     and no credential-precedence run. The build and its fixes are briefed on the agreed design.
  8. The chart renders `kernel.worker.agents.design` and `agents.design-review` when given; a
     deployment with no design workflow needs neither.
- **Guards (from the one review):** a spec's `design` is the workflow's alone: admission and
  amendments refuse a spec that carries one (`reserved-design`), so its round, its dispatch and
  its approval are never a caller's. A review's approval is stamped on the design it approved
  (`approved`, the review's dispatch) as the next input version, and a build or fix is told it
  builds an agreed design only when that stamp is there. An approval must say what it checked;
  a design is bounded (texts, lists, the whole; no NUL) before it is written; a `Holds:` line
  with rules in code marks (`R1`) declares them. A design-workflow stay reads the spec when its
  Job ends: an amendment cannot land meanwhile (amendItem refuses an item in work), and a
  decision closes the stay first.
- **Differs from the design doc:** the doc made the design workflow a second workflow kind, with
  the registry generalized to accept a table that is not the change table. Here, as the spec
  stage did, it is the change table with two states before the build (I112: one family,
  customized per project), so the registry and pinning are unchanged. The doc routed risky items
  at admission once #280's refuse gate existed; that gate is not built, so routing is the
  designer's, by the declared holds, and admission is unchanged. `admission.designs_risky(table)`
  says whether a table routes risky items into the design workflow: the refuse gate
  (sy-route-risky-to-local-v2) refuses only under a table where it does not. The design
  workflow is not composed with the spec stage: a project follows one or the other.
- **Nothing changes** for a project that does not adopt it: the shipped table, admission and the
  feeder are as they were.
- **Rollback:** a release before this one does not know the `designer` or `design-reviewer`
  owners, nor the follow value `design-stage`. Before such a rollback, a project that follows or
  adopted the design table goes back to its earlier table, and every item pinned to the design
  table that has not passed `design-review` (queued ones too) is withdrawn first.
- **To reverse:** adopt the project's earlier table again; risky items are then built as before.

## SY-DEC-047 — The repository is licensed Apache-2.0 again; the FSL-1.1-ALv2 versions are also available under Apache-2.0 (2026-12-14)

- **Owner direction:** owner intent I130 (2026-12-14, meta-harness company/INTENTS.md):
  relicense sortyard/sortyard from FSL-1.1-ALv2 back to Apache-2.0.
- **Context:** the repository was Apache-2.0 until commit c68a500d (sortyard#15, 2026-11-23,
  SY-LICENSE-FSL), which licensed it FSL-1.1-ALv2 from that change on, keeping spec/ and earlier
  versions Apache-2.0. NONCE LOGIC LLC is the sole copyright holder of Sortyard's own work, so
  it can relicense that work alone.
- **Decision:**
  1. Sortyard's own work in the repository, spec/ included, is licensed under the Apache
     License, Version 2.0. Third-party files keep their own licences as their provenance records
     state (the vendored A2UI schemas in spec/a2ui, Apache-2.0; the console's bundled
     dependencies, listed in its third-party notices).
     `LICENSE` is the Apache 2.0 text (byte for byte the text kept as `LICENSE-APACHE` and
     `spec/LICENSE`); `LICENSE.md` (the FSL text) and `LICENSE-APACHE` are removed.
  2. Versions from commit c68a500d up to this change, published under FSL-1.1-ALv2, are now also
     available under the Apache License, Version 2.0; spec/ stayed Apache-2.0 throughout.
     Versions before c68a500d remain Apache-2.0. `NOTICE` and the README's Licence section say
     so.
  3. Distributions declare `License-Expression: Apache-2.0` and ship `LICENSE` and `NOTICE`
     (`pyproject.toml`); the image copies the same files. tests/test_license.py checks the sdist
     and the wheel built from it for those files, that metadata and that statement.
- **Supersedes:** the FSL-1.1-ALv2 terms introduced by c68a500d (SY-LICENSE-FSL), which had no
  decision record of its own. The catalog's licence requirement (Apache-2.0, DCO, licence scan)
  is unchanged and holds again as written.
- **To reverse:** a further relicensing needs a new owner decision and its own record; versions
  published under Apache-2.0 stay available under it.

## SY-DEC-048 — The kernel line budget is removed; the kernel's import boundary stays (2026-12-20)

- **Context:** SY-DEC-010 set the hand-written kernel's size (win criterion 10 of HARNESS-V3)
  as a line budget, and SY-DEC-026 turned it from a gate into a measure. The measure still
  lived in `tests/test_kernel_size.py`, and the review brief still told reviewers about line
  counts and size budgets. Over the last seven days of Pegasus data it cost no hours directly,
  but it drove trimming work and was cited in design reviews, and it caught nothing. The owner
  on line caps (I71): "That rule sucks"; under I148 (2026-12-19, "question every rule") a rule
  stays only if its payoff beats the delivery risk it creates.
- **Choice:** decided by the lead under I148 (sy-kernel-size-budget-remove).
  - No line count of the kernel is kept, printed or asserted. `tests/test_kernel_size.py` no
    longer measures raw or code lines and holds no budget value; no brief, review prompt or
    contributor doc mentions a kernel line budget, and a test holds that for the review briefs
    and `AGENTS.md`, `CLAUDE.md`, `CONTRIBUTING.md`, `DESIGN.md` and `README.md`.
  - The import boundary stays, as SY-DEC-010 defined it: the kernel is the packages marked
    kernel in the table below; a kernel package may import only the standard library, the
    project's declared runtime dependencies, the kernel packages and the packages `MAY_IMPORT`
    names (one: `sortyard.providers`, the provider kinds' one map, data that imports nothing);
    `src/` holds only `sortyard`; a kernel package holds only `.py` and `.toml` files. The limit
    of that check is unchanged: it does not see what imports the kernel, so `services` and
    `api` hold wiring and entry points only, held by review.

  | Package | Role |
  |---|---|
  | `src/sortyard/engine` | kernel |
  | `src/sortyard/kernel` | kernel |
  | `src/sortyard/lane` | kernel |

- **Supersedes:** SY-DEC-010's budget and measure (what was counted, the figures) and
  SY-DEC-026. Other size limits (results, logs, briefs) are not touched.
- **To reverse:** a new record, owner-approved, that states the payoff of a line cap.
