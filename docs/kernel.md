# Kernel service

`sortyard-kernel` takes an item from admitted to merged: it is the workflow engine's worker,
with every owner of the item state table, and the observer loop that asks GitHub and the
cluster how each item's outside work is going. The chart installs it with `kernel.enabled=true`
(which needs `engine.enabled=true`, the workflow engine server on Postgres): one Deployment, a
service account, and a Role in the worker namespace that grants what the worker Jobs' port
calls and nothing else. The API then mounts the lane files too and admits items
(`POST /v1/workspaces/{id}/items`).

When a project state table makes `merging` person-owned, the observer waits for GitHub to
confirm that someone merged the pull request. It acknowledges only the recorded green check's
pull request and head, with the admitted repository and base and the item's worker branch still
matching. This look requests pull-request read access and records the merge commit on the item's
terminal run.

What it runs on is values, mounted as files (`charts/sortyard/values.yaml`, `kernel.*`): the
lane capability files (`kernel.lanes`, format `src/sortyard/kernel/lane_example.toml`), the
decision policy (`kernel.decisionPolicy`) and how workers run (`kernel.worker`: the agent
command for build, fix and review). Every credential is a Secret you create and name; the
render fails when one is missing, and none is optional:

```sh
# The GitHub App the lanes' tokens are minted from: its id in the values, its key in a Secret.
kubectl create secret generic github-app --from-file=private-key.pem=<the App's private key file>
helm upgrade sortyard charts/sortyard --reuse-values \
  --set engine.enabled=true --set kernel.enabled=true \
  --set kernel.github.appId=<App id> --set kernel.github.appKeySecret=github-app \
  --set-file kernel.lanes.<lane>=<lane capability file> \
  --set-json 'kernel.worker.agents={"build":["<agent>","..."],"fix":["<agent>","..."],"review":["<agent>","..."]}'
kubectl logs -f deployment/sortyard-kernel
```

A repository can be served by an App of its own (SY-DEC-022): `kernel.github.apps` lists more
Apps, each with its id, key Secret (`appKeySecret`, `appKeySecretKey`, default
`private-key.pem`) and the repositories it serves (`owner/name` or `owner/*`; an exact name
beats `owner/*`). Every GitHub call for a repository it names, from the kernel and from the
red-main observer, is made as that App; every other repository keeps the App above. The render
and the services' start refuse a repository two Apps name and an App without its key.

```yaml
kernel:
  github:
    apps:
      - name: sortyard
        appId: "6000359"
        appKeySecret: sortyard-kernel-app
        repositories: ["sortyard/sortyard"]
```

Worker Jobs run in the release's cluster by default (`kernel.workers.namespace`, default the
release namespace). To run them in another cluster, set `kernel.workers.sameCluster=false` and
`kernel.workers.clusterSecret` to a Secret with the keys `server`, `token` and `ca.crt`: no
Role is rendered and the pod holds no token of its own cluster. One replica runs; a pod that
is deleted loses nothing, since the engine and Postgres hold every item's state.

In that other cluster the token's Role is yours to keep, and a Helm upgrade does not change
it. It must grant, in the worker namespace, exactly what the chart's own worker Role grants
(`tests/test_chart.py` holds this list to it):

<!-- remote-worker-role -->
```yaml
rules:
  - apiGroups: ["batch"]
    resources: ["jobs"]
    verbs: ["create", "get", "list", "patch", "delete"]
  - apiGroups: [""]
    resources: ["pods"]
    verbs: ["list", "patch"]
  - apiGroups: [""]
    resources: ["pods/log"]
    verbs: ["get"]
  - apiGroups: [""]
    resources: ["configmaps"]
    verbs: ["create", "get", "delete"]
  - apiGroups: [""]
    resources: ["secrets"]
    verbs: ["create", "get", "patch", "delete"]
```

Before upgrading to a release that reads a Job's rounds back from its brief, add `get` on
`configmaps` to that Role (earlier releases needed only `create` and `delete`). At a failover
the kernel reads the Job's brief ConfigMap when the Job has no `<job>-history` Secret, as every
Job made before rounds were kept has none. Without `get` that read is refused (403) and no
replacement is launched for the item until the Role grants it.

## Red-main observer

`sortyard-red-main` answers a red default branch of a lane repository with one triage item
(SY-V3-RED-MAIN-OWNED, DECISIONS.md SY-DEC-014). For each lane listed in `redMain.lanes` it
reads every repository the lane declares, as the GitHub App (actions and contents, read), and
looks at the newest finished run on the default branch, from a push, a schedule or a run by
hand, of each workflow whose file is on that branch. A red run newer than the lane's `since`,
with no open triage item for that repository and workflow, is admitted as an item on the lane
through the API; a later red run is recorded on that item as evidence; a green run before the
item merges withdraws it as moot. The item is then built, reviewed and merged like any other.

It acts as an operator of the lane's project: give it an operator and a role binding scoped to
that project (in the bootstrap file), and name the binding in the values. It issues itself
short-lived break-glass tokens for that binding from the database, each naming the accountable
human `onBehalfOf` gives (SY-DEC-028 (4).3).

```sh
helm upgrade sortyard charts/sortyard --reuse-values --set redMain.enabled=true \
  --set redMain.workspace=<workspace> \
  --set-json 'redMain.lanes=[{"lane":"<lane>","project":"<project>","roleBinding":"<binding>","onBehalfOf":"<human>","since":"<RFC 3339 time>"}]'
kubectl logs -f deployment/sortyard-red-main
```

## Feeder

`sortyard-feeder` keeps a lane busy without anyone there (owner intent I127). For each lane
listed in `feeder.lanes` it counts the lane's items that have not ended and, while that is under
the lane's `slots`, admits the project's next ready open backlog entry whose spec says `runner: platform` through the API
(`admitBacklogEntry`): rank order, every entry it waits on merged first. A refused admission is
kept in `sortyard.backlog_admit_refusal` with the API's reasons, and the entry is tried again
only once it changes (or after six hours). An entry a filer created (a principal whose
binding has the role filer) is not taken unless the lane says `takeFiled: true`: a filer may
file work but not start it. A lane not listed is never fed.

It acts as an operator of the lane's project, as the red-main observer does: a role binding
scoped to that project, and `onBehalfOf`, the accountable human its tokens name.

```sh
helm upgrade sortyard charts/sortyard --reuse-values --set feeder.enabled=true \
  --set feeder.workspace=<workspace> \
  --set-json 'feeder.lanes=[{"lane":"<lane>","project":"<project>","roleBinding":"<binding>","onBehalfOf":"<human>"}]'
kubectl logs -f deployment/sortyard-feeder
```
