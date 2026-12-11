#!/usr/bin/env bash
# Regenerates the facts on docs/system/where-we-are.md. Read-only: it changes nothing on the
# cluster, GitHub or the board. It never reads Secrets and prints no credential. Its output does
# carry commit, pull request and board titles, image digests and command error lines: read it
# before pasting it anywhere public.
#
# Needs: kubectl and helm with the kube context below, gh signed in, python3, and (for the board
# section) a Plane API key in PLANE_API_KEY_FILE. Optional: sy-throughput on PATH for the ledger
# counts. A section whose tool or access is missing prints "unavailable" and the reason.
#
# What it cannot regenerate, and is written by hand on the page: the one-paragraph summary,
# "blocked on whom", and any cause of a failure (it shows that a keeper failed, not why).
set -u
CONTEXT="${SORTYARD_KUBE_CONTEXT:-pegasus-k3s-01}"
NS="${SORTYARD_NAMESPACE:-sortyard}"
REPO="${SORTYARD_REPO:-sortyard/sortyard}"
ESTATE="${SORTYARD_ESTATE_REPO:-noncelogic/estate-gitops}"
WORKER_PACKAGE="${SORTYARD_WORKER_PACKAGE:-/orgs/noncelogic/packages/container/walwarden-worker}"
PLANE_URL="${PLANE_URL:-https://plane.ts.noncelogic.com}"
PLANE_WS="${PLANE_WORKSPACE:-noncelogic}"
PLANE_PROJECT="${PLANE_PROJECT:-10d493fb-4cef-4ef1-ab70-a0aefca87d59}"
PLANE_API_KEY_FILE="${PLANE_API_KEY_FILE:-$HOME/.config/conductor/plane-api-key}"

# Runs a read-only command; on failure prints "unavailable" with its first error line only.
run() {
  local out
  if out=$("$@" 2>&1); then printf '%s\n' "$out"; else echo "unavailable: $(printf '%s' "$out" | head -n1)"; fi
}
k() { run kubectl --context "$CONTEXT" -n "$NS" "$@"; }

echo "# Sortyard live state, $(date -u +%Y-%m-%dT%H:%MZ)"

echo; echo "## Install ($CONTEXT, namespace $NS)"
if command -v helm >/dev/null && command -v kubectl >/dev/null; then
  run helm --kube-context "$CONTEXT" -n "$NS" history sortyard --max 3
  echo
  echo "Follower status (what is installed; ConfigMap sortyard-follower-status):"
  k get configmap sortyard-follower-status -o go-template='{{range $k, $v := .data}}  {{$k}}={{$v}}{{"\n"}}{{end}}'
  echo
  k get deploy -o custom-columns='DEPLOYMENT:.metadata.name,READY:.status.readyReplicas,IMAGE:.spec.template.spec.containers[0].image'
  echo
  echo "Lane worker images (ConfigMap sortyard-lanes):"
  k get configmap sortyard-lanes -o json | python3 -c '
import json, re, sys
try:
    data = json.load(sys.stdin).get("data", {})
except ValueError:
    print("  unavailable"); sys.exit()
for name, text in sorted(data.items()):
    for image in sorted(set(re.findall(r"[\w.\-/]+@sha256:[0-9a-f]{12}", text))):
        print(f"  {name}: {image}…")'
  echo
  k get cronjobs
  echo
  echo "Keeper and follower runs (newest last):"
  k get jobs --sort-by=.metadata.creationTimestamp \
    -o custom-columns='JOB:.metadata.name,CREATED:.metadata.creationTimestamp,SUCCEEDED:.status.succeeded,FAILED:.status.failed' \
    | grep -E 'JOB|keeper|follower' | tail -n 15
  echo
  echo "Pods not Running or Completed:"
  k get pods --no-headers | awk '$3!="Running" && $3!="Completed"{print "  "$1, $3}'
else
  echo "unavailable: helm or kubectl not found"
fi

echo; echo "## Ledger (last 24 h)"
if command -v sy-throughput >/dev/null; then
  run sy-throughput 24
else
  echo "unavailable: sy-throughput not on PATH (a lead tool outside this repo)"
fi

echo; echo "## GitHub: $REPO"
if command -v gh >/dev/null; then
  echo "main: $(run gh api "repos/$REPO/commits/main" --jq '.sha[0:8] + " " + (.commit.message|split("\n")[0])')"
  echo; echo "Open pull requests:"
  run gh pr list -R "$REPO" --state open --json number,title,updatedAt \
    --jq '.[] | "  #\(.number) \(.updatedAt[0:10]) \(.title)"'
  echo; echo "Merged, newest 15:"
  run gh pr list -R "$REPO" --state merged --limit 15 --json number,title,mergedAt,mergeCommit \
    --jq '.[] | "  #\(.number) \(.mergedAt[0:16]) \(.mergeCommit.oid[0:8]) \(.title)"'
  echo; echo "## Estate: $ESTATE"
  echo "Pinned (sortyard-onprem/source.yaml on main):"
  run gh api "repos/$ESTATE/contents/sortyard-onprem/source.yaml" -H 'Accept: application/vnd.github.raw' \
    | grep -E '^(commit|publish_run|smoke|doctrine|image|worker):' | sed -E 's/(sha256:[0-9a-f]{12})[0-9a-f]+/\1…/; s/^/  /'
  echo; echo "Open pull requests (a follower pin PR is titled 'sortyard-onprem: follow …'):"
  run gh pr list -R "$ESTATE" --state open --json number,title,updatedAt \
    --jq '.[] | "  #\(.number) \(.updatedAt[0:10]) \(.title)"'
  echo; echo "Worker image builds, newest 5:"
  run gh run list -R "$ESTATE" -w worker-image.yml -L 5
  echo; echo "Worker image package visibility: $(run gh api "$WORKER_PACKAGE" --jq .visibility)"
else
  echo "unavailable: gh not found"
fi

echo; echo "## Board: SORTYARD"
if [ -r "$PLANE_API_KEY_FILE" ]; then
  PLANE_API_KEY_FILE="$PLANE_API_KEY_FILE" PLANE_URL="$PLANE_URL" PLANE_WS="$PLANE_WS" \
  PLANE_PROJECT="$PLANE_PROJECT" python3 - <<'PY'
import collections, json, os, sys, time, urllib.error, urllib.parse, urllib.request

url = os.environ["PLANE_URL"].rstrip("/")
if urllib.parse.urlsplit(url).scheme != "https":
    sys.exit("unavailable: PLANE_URL must be https; the API key is not sent over plain HTTP")

class NoRedirect(urllib.request.HTTPRedirectHandler):
    # The API key header must never follow a redirect to another origin.
    def redirect_request(self, *args, **kwargs):
        return None

opener = urllib.request.build_opener(NoRedirect)
key = open(os.environ["PLANE_API_KEY_FILE"]).read().strip()
base = f'{url}/api/v1/workspaces/{os.environ["PLANE_WS"]}/projects/{os.environ["PLANE_PROJECT"]}/'

def get(path):
    for _ in range(6):  # the API answers 503 now and then
        try:
            req = urllib.request.Request(base + path, headers={"X-API-Key": key})
            return json.load(opener.open(req, timeout=30))
        except urllib.error.HTTPError as e:
            if e.code != 503:
                sys.exit(f"unavailable: the board answered HTTP {e.code}")
            time.sleep(3)
    sys.exit("unavailable: the board answered 503 six times; try again")

states = {s["id"]: s["name"] for s in get("states/")["results"]}
labels = {l["id"]: l["name"] for l in get("labels/")["results"]}
items, cursor = [], None
while True:
    page = get("issues/?per_page=100" + (f"&cursor={cursor}" if cursor else ""))
    items += page["results"]
    if not page.get("next_page_results"):
        break
    cursor = page["next_cursor"]
counts = collections.Counter(states.get(i["state"], "?") for i in items)
print(f"{len(items)} entries: " + ", ".join(f"{n} {s}" for s, n in counts.most_common()))
for state in ["In Progress", "In Review", "Todo", "Backlog"]:
    rows = sorted((i for i in items if states.get(i["state"]) == state), key=lambda i: i["sequence_id"])
    print(f"\n{state} ({len(rows)})")
    for i in rows:
        tags = ",".join(labels.get(x, x) for x in i.get("labels", []))
        print(f'  SORTYARD-{i["sequence_id"]} [{tags}] {i["name"][:110]}')
PY
else
  echo "unavailable: no Plane API key at $PLANE_API_KEY_FILE"
fi
