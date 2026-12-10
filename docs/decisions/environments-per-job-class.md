# Design: environments per job class (SORTYARD-294, `sy-environments-per-job-class`)

- **Status:** design of record for review (design-first ticket; local-agent, I120).
- **Component:** PLATFORM-VISION #14, Environment provisioning. Today: "Not yet separate.
  Baked into one worker image." (Surface: "Environment definitions, separate from the harness.")
- **Source:** FIX-CHECKLIST Class 4 — "Environments (toolchains, services, network, sandbox
  profile) are definitions per job class, not one worker image." Pairs with
  sy-worker-from-kernel-release (#291): a job's spec and its worker image come from one kernel
  release, with no shared live ConfigMap.
- **Problem evidence:** ANALYSIS-2026-12-09 Class 4 (18 Registry, 14 Environments, 2
  Orchestration) — "the system can't ship changes to itself"; and Class 5 (2 project agent layer,
  14 Environments) — "every repo needs its own groundwork." One worker image means every
  toolchain, service reach and sandbox setting is a code-and-rebuild change, and a per-repo need
  (a different toolchain, a service a lane calls) forces either a wider image for everyone or a
  hand-built lane image. The baked image is also where the sandbox profile lives today, so R10's
  remaining hardening (below) has no per-job-class home to land in.

## The one rule

**A job's environment — its toolchain, the services it may reach, its network stance, and its
sandbox profile — is a single versioned `environment` definition in the registry, selected by the
job's lane (its job class), pinned per item at admission like the state table, and composed onto
the worker image when the pod spec is built; the worker image stays the one thing the environment
is applied *to*, not the place the environment is defined.** One environment definition in one
place per job class, not one image for all of them, and not a per-item pod-spec patch.

## It is a registry kind, not a new mechanism

Following SY-DEC-040 and the precedent the dependency set set in #291 (`0023_dependency_sets.sql`),
`environment` is a new definition **kind** the registry carries — adopted per workspace or project,
versioned in `sortyard.workflow`, and pinned per item in `item_spec.definitions` / `item_pin`
(migration 0021). It is modelled on the two kinds that are genuinely *adopted per scope and
resolved project→workspace→image* — `state-table` and `decision-policy`
(`definitions.resolve`, `src/sortyard/definitions.py:486`) — not on the dependency set, which is
pinned but explicitly `LANE_FILE_ONLY` and never adopted (`definitions.py:51`, `resolve` returns
`default(kind)` for it). An environment is a thing an operator should tune per job class through
the API (component #14's surface is "Environment definitions, separate from the harness"), so it is
adoptable, unlike the dependency set.

The registry's `kind` CHECK is widened by a migration exactly as `0023_dependency_sets.sql` did it —
`ALTER TABLE sortyard.workflow DROP CONSTRAINT workflow_registry_document, ADD CONSTRAINT …
CHECK (doc ->> 'kind' IN ('state-table', 'decision-policy', 'dependency-set', 'environment') …)`
(`charts/sortyard/migrations/0023_dependency_sets.sql:11`) — with the same
`<kind>/workspace/<id>` / `<kind>/project/<id>` id rule (`definitions.definition_id`,
`definitions.py:422`). It is added to `KINDS` (the adoptable set, `definitions.py:53`), so
`resolve`/`adopt_definition_version` serve it as they serve the state table, and `ALL_KINDS` already
pins every kind at admission.

**One feasibility correction, load-bearing (surfaced in this doc's own review):** adding a kind to
`KINDS` is not sufficient on its own. `definitions.image_text` and `definitions.default`
(`definitions.py:391`,`:405`) branch only on `STATE_TABLE` and `DEPENDENCY_SET` today; every other
kind falls through to the decision-policy branch (`policy.load` / `_policy_record`,
`definitions.py:399`,`:414`). So `environment` needs its **own `image_text`/`default` branch** — a
shipped default environment text and its record parser — or `resolve`/`default("environment")`
would try to parse an environment as a decision policy. That branch (a default environment the
image ships, so the estate keeps working before any environment is adopted, exactly as the state
table ships one) is part of build step 1 below, not a free consequence of `KINDS` membership.

## What an environment definition IS

A record with four parts, each one of the surface words in the FIX-CHECKLIST line:

| Field | What it declares | Grounded in today's spec |
|---|---|---|
| `toolchain` | which in-worker tools and data a job of this class may rely on | the `IN_WORKER = (TOOL, CREDENTIAL, DATA)` need kinds (`capabilities.py:50`). Today a lane *names* a tool need and a preflight probe finds whether the one worker image has it (`Lane.declares`: "naming it declares it; the probe finds whether it is there", `capabilities.py:263`). The environment is where those tool/data needs are *declared and versioned*, so the probe checks the environment the job runs on, not one fixed image. |
| `services` | the services a job of this class may call (host/port reach) | the lane's `services: tuple[str, ...]` (`capabilities.py:251`) and the `[[services]]` entries of the lane file. The dependency set (#291) already owns `services` as a *capability-gap* concern; the environment owns the *runtime reach* (see "Relationship to #291" — one rule each, no overlap). |
| `network` | the pod's network stance (egress allow-list / isolation class) | **new** — there is no network field in the pod spec today (`manifest`, `worker.py:1222` sets `restartPolicy`/`automountServiceAccountToken` and volumes, no `NetworkPolicy` selector). This field is the named place a network stance lands, enforced by a NetworkPolicy the chart renders for the job's class. |
| `sandbox-profile` | the agent container's security context: `runAsUser`, `seccompProfile`, AppArmor annotation, on top of the invariant floor | the agent container's `securityContext = AGENT_SECURITY` (`worker.py:1210`), which today is the fixed dict `{runAsNonRoot, readOnlyRootFilesystem, allowPrivilegeEscalation: false}` (`worker.py:177`). The `sandbox-profile` field is **exactly the R10 target surface** (below): it is where `runAsUser: 10001`, an enforcing AppArmor profile, and a seccomp profile become per-job-class definition data instead of a hard-coded constant. |

The environment is **data**, resolved and pinned before the pod spec is built, never a field a job
or a person patches onto the manifest per item.

## How a job class selects one, and how it composes with the worker image

A **job class** today is the lane plus the stay's mode: the lane names the worker image
(`lane.worker_image.reference`, `worker.py:1197`) and the runner pool, and the stay's state maps to
a mode via `MODES = {"building": BUILD, "fixing": FIX, "fixing-checks": FIX, "reviewing": REVIEW}`
(`worker.py:151`). The environment is **adopted per workspace or project** (the registry scope),
and resolves to the item's project exactly as the state table does.

Honesty on "per job class" (the FIX-CHECKLIST word): the slice this design agrees selects the
environment at **lane/project scope**, not yet per `MODES` mode. That is a real narrowing of "per
job class" if a job class means lane+mode — and the design does not pretend otherwise. The reason
it is the right first slice: it is the exact granularity the state table, decision policy and
dependency set are already adopted and pinned at (project→workspace→image), so it lands on the
proven registry path with no new selection axis; and it already removes the Class 4/5 problem the
ticket names (a toolchain/service/network/sandbox change becomes a versioned definition, not an
image rebuild, and a repo with a different toolchain gets its own environment without a bespoke
image). The finer per-mode selection — a tighter sandbox for a reviewer than a builder within one
lane, keyed on `MODES` — is the one piece of "per job class" this pass does **not** deliver, named
as a follow-up in "What remains," not folded in silently.

Composition, in the one place the pod spec is assembled (`manifest`, `worker.py:1095`):

1. The **worker image stays the base** (`container()` sets `"image": lane.worker_image.reference`,
   `worker.py:1197`). The environment does **not** replace the image; it is applied onto it. The
   toolchain field says which in-worker tools/data the class relies on, checked by preflight
   against the image the environment pins — it does not swap the image.
2. The **sandbox-profile replaces the hard-coded `AGENT_SECURITY` dict**: where
   `agent["securityContext"] = dict(AGENT_SECURITY)` is set (`worker.py:1210`), the composer merges
   the pinned environment's `sandbox-profile` *onto an invariant floor* (the floor stays; see the
   R10 note). This is the only line of the manifest the environment changes in the security context.
3. The **network field renders a NetworkPolicy** selecting the job's pod labels (the manifest
   already labels the pod, `worker.py:1242`), reconciled by the chart — the pod spec itself gains no
   new field; the stance is a sibling object keyed to the pod's class.
4. The **services field** is reach the environment declares for that class; it rides the same
   preflight/probe path services already use.

So: image + environment → the composed pod. The image is one input; the environment is the per-class
input that today does not exist as data. The composer lives at `worker.py:1210` and the
image/label lines it already touches, so this is a bounded change to one function, not a new
mechanism.

## Relationship to #291, #18 and #3 (one rule each, no subsumption)

- **#291 sy-worker-from-kernel-release** owns: a job's spec and its worker image come from **one
  kernel release**, with **no shared live ConfigMap** — the *release discipline* that an image and
  the code that drives it move together. #294 owns: the *toolchain/services/network/sandbox* a class
  runs under is a **versioned definition selected per class**, not baked. #291 makes the image and
  spec come from one release; #294 makes what varies between classes a definition on top. They do
  not overlap: the dependency set (#291's registry kind) owns the lane's **capability-gap** keys
  (`defaults`, `repositories`, `secrets`, `services`, `check-limit`; `capabilities.py:445`,
  `SET_KEYS`) — *what preflight must prove a lane can reach before it dispatches*. The environment
  owns the **runtime provisioning** of the pod (toolchain applied, network enforced, sandbox set).
  `services` appears in both words but is one rule each: the dependency set proves the service is
  reachable at preflight; the environment is the stance the running pod is given. The build step
  below keeps the environment from re-declaring the dependency set's keys (no second source of truth
  for `services`).
- **#18 Definitions registry** owns: versioned, pinned definitions with rollout and rollback.
  #294 adds `environment` as one more kind under that one mechanism (adopt, version, pin, replay),
  not a parallel store. The registry's rule — a change is a new version that reaches new items only
  — is the environment's rule too.
- **#3 Runtime harness** owns: the agent's capabilities (tools, skills, plugins, sessions,
  compaction) and its config per job class. #294 owns the *environment the harness runs in*
  (toolchain availability, network, sandbox), not the harness's own config. The line: #3 is "what
  the agent can do"; #14 is "the box it does it in." The sandbox-profile is #14's because it is the
  pod's security context, the thing R10 hardens, not a harness setting.

## Doctrine review (design-first requires the review here)

- **One rule in one place:** the environment is defined once per job class as one registry kind,
  composed in one place (`manifest`/`worker.py:1210` and the image/label lines it already touches).
  It is not a per-item pod-spec patch and not a field a person edits on a manifest. The review's
  per-case-patch test is met: a design that listed "set runAsUser here, add an egress rule there"
  per item would be rejected; this is one definition selected per class. ✓
- **R1 (one credential, one place):** the environment must **not** become a second credential
  source. Its four fields are toolchain/services/network/sandbox — **none is a credential or a
  Secret reference.** R1's build-at-one-place-by-allow-list (`worker.py` `lane_secrets` /
  `env_from`, `worker.py:1209`,`:1211`) is untouched: credentials still come only from the lane's
  resolved slot. The design forbids any credential-bearing field on the environment kind: the four
  fields carry no Secret reference and no value, and a `secret:`/`credential:` entry in an
  environment is refused at load. (The dependency set *does* carry a `secrets` key — `SET_KEYS`,
  `capabilities.py:445` — but those are *capability-gap names* preflight proves a lane can read,
  never values; the environment kind deliberately omits even that name list, so there is no second
  place a secret name is declared.) The
  `IN_WORKER` set includes `CREDENTIAL` as a probe target, but the environment's `toolchain` field
  carries only `TOOL`/`DATA` needs, never `CREDENTIAL` — stated explicitly so the kind can never
  smuggle a second credential path. ✓
- **R10 (the agent can't change what judges it):** the `sandbox-profile` field is R10's target
  surface. Today `AGENT_SECURITY` (`worker.py:177`) sets `runAsNonRoot`,
  `readOnlyRootFilesystem` and `allowPrivilegeEscalation: false` on the agent container
  (`worker.py:1210`) — so those three are **already held**, not pending. R10's *not-yet* items are
  `runAsUser: 10001` on the worker agent container (set on the kernel Deployment, not the Job),
  an enforcing AppArmor profile, a seccomp profile, and memory-backed storage for the sealing key.
  This design gives the first three a per-job-class home (the `sandbox-profile` field) **without
  weakening the floor:** the three already-set keys are an **invariant floor the composer re-asserts
  after merging the profile** — a `sandbox-profile` can tighten (add `runAsUser`, an AppArmor
  profile, a seccomp profile) but **cannot set `runAsNonRoot: false`, `readOnlyRootFilesystem:
  false`, or `allowPrivilegeEscalation: true`**; those are refused at load as a policy guard
  (component #13), not tunable. This holds R10-*Current* and is the structure R10-*Target* lands in;
  this design does not itself ship AppArmor/seccomp/memory-backed-key — it provides the surface they
  attach to (see "What remains"). ✓
- **Advance only on observed state (INTENDED-USE):** the environment is resolved from the pinned
  definition and the lane, a pure function of stored state at admission — never a self-report. The
  toolchain's availability is still proven by the preflight probe against the composed environment
  (`Lane.declares`/preflight), so "the class has this tool" is observed, not asserted. ✓
- **Pins / versioning (SY-DEC-040):** `environment` is pinned per item in `item_pin` (migration
  0021, first-row-wins and immutable via the `immutable` trigger) and resolved
  project→workspace→image like the state table (`definitions.resolve`). A changed environment
  reaches **new items only**; a running item replays on its pinned version, so a sandbox or network
  change can never retroactively alter an in-flight job's box. Rollout/rollback is #18's version
  mechanism, unchanged. ✓

## What this pass builds vs. what remains (design-first honesty)

The agreed slice is **this design + its review**. The code slice it specifies, for a follow-up
build item (`sy-environment-kind` + `sy-environment-composer`, after this design is agreed, and
after #291's dependency-set kind lands since they share the registry-kind pattern):

1. **The `environment` registry kind** — schema (the four fields; a load-time refusal of any
   credential/Secret-bearing field, R1) + a migration widening the `kind` CHECK the way
   `0023_dependency_sets.sql` did, adding it to `KINDS` (adoptable) so `resolve` /
   `adoptDefinitionVersion` serve it, **and an `image_text`/`default` branch for `environment`**
   (`definitions.py:391`,`:405`) shipping a default environment so an unadopted scope resolves to it
   rather than mis-parsing it as a decision policy — the load-bearing code correction from this
   doc's review, not a free consequence of `KINDS` membership. Pinned via `ALL_KINDS` at admission
   (`item_pin`, 0021).
2. **The job-class → environment selector:** admission resolves the environment for the item's
   project (project→workspace→image, as the state table resolves) and pins it; the resolution is
   keyed on the lane (the job class), not on a per-item field.
3. **The pod-spec composer** in `manifest` (`worker.py`): merge `sandbox-profile` onto the
   invariant `AGENT_SECURITY` floor at `worker.py:1210` (floor re-asserted, tightening-only);
   render a NetworkPolicy from `network` keyed to the pod's labels; keep the worker image as the
   base (unchanged `lane.worker_image.reference`); route `toolchain`/`services` through the
   existing preflight/probe path, without re-declaring the dependency set's keys.
4. **Tests:** a job runs under its class's pinned environment; a `sandbox-profile` that tries to
   unset the R10 floor is refused at load; an environment with a credential field is refused at
   load (R1); an environment change reaches new items only (pins); the composed pod carries the
   merged security context and the rendered NetworkPolicy; the worker image is unchanged by the
   environment. The user-flow acceptance fails on the base where no `environment` kind exists.

**Remaining / not in this pass (named, not silently dropped):**
- **Per-*mode* environments** (a different sandbox for a reviewer than a builder within one lane,
  keyed on `MODES`) are a finer selection than per-project adoption; this pass selects per the
  registry scope (job class = lane's scope). The finer selection is a follow-up once the kind
  exists.
- **The actual R10 hardening content** — an enforcing AppArmor profile, a seccomp profile, and
  memory-backed storage for the sealing key — is the R10 change itself (sy-use-evidence-exec-window
  / #285 touches the exec window; the rootfs/profile work is R10's own item). This design provides
  the `sandbox-profile` surface they land in and the invariant floor they must not weaken; it does
  **not** author the profiles. R10-*Current* holds unchanged in the meantime.
- **The overlay mount substrate** (overlayfs vs. a composed copy) that layered-persistence (#303)
  left to "environment provisioning (#14)" is **acknowledged here as this component's concern but
  out of this pass** — this design is about the toolchain/services/network/sandbox definition, not
  the filesystem-overlay mount technology; that is a separate #14 item.
- **Multi-image lanes** (an environment selecting among several images rather than applying onto
  the lane's one) are out of scope: the worker image stays the lane's single base here, by the one
  rule. Changing that is #291's and a later #14 item's concern, not this one.
