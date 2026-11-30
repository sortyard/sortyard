# On-prem install proven on a fresh kind cluster (2026-11-30)

The install of [`docs/install.md`](../install.md), run against a cluster made by hand, with the
images the `publish` workflow pushed for commit `ff73bb9` (run 46423928466). Cluster: kind
v0.25.0, node `kindest/node:v1.31.2`, one node, its default StorageClass; made for this run and
deleted after it.

| | |
|---|---|
| Sortyard image | `ghcr.io/sortyard/sortyard@sha256:f53cf3032d7e67ae93f645e043eb71baa311f1c2aba4bded418276115cf9e056` |
| Replica worker image | `ghcr.io/sortyard/sortyard-replica-worker@sha256:92b433ddea4ead671efce6c6cdd1d774b43e5140628fc7da5d855af0e8ff7607` (`replica/worker` on that image, built and pushed by hand because the publish run stopped at its anonymous pull, below) |

**The packages were still private** (GHCR's default for a new package), so the node pulled them
with a registry credential in its containerd configuration. An install pulls them with none
once they are public; `publish.yml` checks exactly that, and its first run failed there
(docs/install.md, "Images", says what an operator does until then).

## 1. The smoke test (`replica.sh up` in an existing cluster)

`SORTYARD_REPLICA_CONTEXT=kind-sy-onprem`, both images by digest, namespace `sortyard-smoke`:

- the chart installed (API, Postgres, migration Job, engine and its schema Job, kernel, shadow);
  the cluster pulled every Sortyard pod's image by the digests above;
- smoke: `/healthz`, `/readyz`, `/v1/info`; 5 migrations; the engine answered on its schema
  (server 1.32.2); the shadow recorded both fake passes, read-only;
- lane: two items admitted through the API, each built by a worker Job, reviewed by a worker
  Job and merged on the fake GitHub, the second across a deletion of the kernel pod mid-build
  (`deleted pod/sortyard-kernel-… with replica-1796043914-b in 'building' (worker Jobs running: 1)`);
  both workflows stored by the engine in Postgres; the fake GitHub recorded no violation
  (38 requests, 12 tokens, 2 pushes).
- each item's states, read from `sortyard.item_run`:
  `admitted, preflight, building, checking, reviewing, merging, merged`.
- `replica.sh down` uninstalled the release and deleted `sortyard-smoke`; run against the
  namespace `sortyard` (not made by the script) it refused.

## 2. An estate install beside it

The estate's on-prem values (noncelogic/estate-gitops `sortyard-onprem/`, its `install.sh`) in
namespace `sortyard` of the same cluster, with its two Secrets made from 0600 files holding a
generated App key and a random token: Helm returned after the migration Job; API, Postgres,
engine, kernel and red-main observer Running; `/readyz` ready; `sortyard-api --bootstrap`
made the workspace and projects; the kernel served lanes `canary` and `walwarden`. Passes that
ran before the migration Job finished failed with "relation does not exist" and the next ones
did not. The red-main observer then reached GitHub and was refused (401: the App key was a
stand-in), as expected. No item ran on a real lane: that needs the real App key and a runner for
the lanes' checks.

Cluster deleted with `kind delete cluster --name sy-onprem`.
