# 14. Environment provisioning

**Checked against:** sortyard `c8cd61d4` (2026-12-10); estate-gitops `a45ec8b`. **State:** not
separate; one worker image per lane.

## What it should own

Each job's toolchain, services, network and sandbox profile, as definitions per job class,
separate from the harness.

## What exists today

- **One image per lane.** The lane file names one `worker_image` by digest
  ([`kernel/capabilities.py`](../../../src/sortyard/kernel/capabilities.py)); every container of every Job on that lane runs it.
- **The Sortyard image** ([`Dockerfile`](../../../Dockerfile)): Python 3.11, git, the console bundle, `USER 10001`.
  No agent.
- **The estate worker image** (estate `sortyard-worker/`): `FROM` the Sortyard image by digest,
  adding Node, Claude Code and Codex from a lock file, helm and Postgres 16 binaries for CI
  services in fix rounds, the `estate-agent` wrapper, the Landlock `estate-sandbox`, and a Codex
  deny-read rule. Built by `worker-image.yml` (SY-DEC-044) as
  `ghcr.io/noncelogic/walwarden-worker`.
- **Needs** a lane declares (tool, credential, service, secret, data) are probed against that
  image by probe Jobs ([`probe_manifest`](../../../src/sortyard/lane/worker.py#L2705)).
- **The pod's sandbox shape** is fixed in [`manifest()`](../../../src/sortyard/lane/worker.py#L1095): the `agent`
  container gets [`AGENT_SECURITY`](../../../src/sortyard/lane/worker.py#L177) (`runAsNonRoot`,
  `readOnlyRootFilesystem`, no privilege escalation), scratch emptyDirs, and memory-backed seal
  volumes; `automountServiceAccountToken: false`. `clone`, `push` and `witness` have no security
  context. There is no `runAsUser`, no seccomp profile, no AppArmor in this repo, and no
  NetworkPolicy on worker Jobs. The estate applies an AppArmor profile `sortyard-agent` that is
  unconfined plus `userns` (for Codex's sandbox), and a namespace network policy
  (`sortyard-onprem/network-policy.yaml`). **Not verified:** what that network policy allows
  worker pods.

## Built versus vision

Not built as a component. The design of record is
[`docs/decisions/environments-per-job-class.md`](../../decisions/environments-per-job-class.md)
(SORTYARD-294, #332): an `environment` registry kind (toolchain, services, network, sandbox
profile) pinned per item, merged onto an invariant `AGENT_SECURITY` floor, with the network
field rendered as a NetworkPolicy. That design's R10 section lists the memory-backed key as not
held; it has been held since #289.

Because the image is shared, a worker change cannot ship as an ordinary merge: it needs the
estate worker image rebuilt and published (see [Where we are](../where-we-are.md)).

## Doctrine

R10 (see the gap table in [Doctrine](../doctrine.md#r10-the-agent-cant-change-what-judges-it)).
R1: an environment must never be a credential source.

## Decisions and board

- SY-DEC-030 (console bundle in the image), SY-DEC-040, SY-DEC-044.
- Board: SORTYARD-294, SORTYARD-291 `sy-worker-from-kernel-release`, SORTYARD-293
  `sy-install-as-merge`, SORTYARD-286 `sy-replica-credential-namespace` (#319, merged 12-09,
  gave the smoke replica its own credential namespace; the board entry is still open, so check
  whether anything is left).
