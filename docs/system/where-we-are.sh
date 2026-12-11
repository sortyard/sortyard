#!/usr/bin/env bash
# Regenerates the facts on docs/system/where-we-are.md. Read-only: it changes nothing on the
# cluster, GitHub or the board, and prints no Secret contents.
#
# Needs: kubectl and helm with the kube context below, gh signed in, curl, python3, and (for
# the board section) a Plane API key in PLANE_API_KEY_FILE. Each section is skipped with a
# note when its tool or access is missing.
set -u
CONTEXT="${SORTYARD_KUBE_CONTEXT:-pegasus-k3s-01}"
NS="${SORTYARD_NAMESPACE:-sortyard}"
REPO="${SORTYARD_REPO:-sortyard/sortyard}"
ESTATE="${SORTYARD_ESTATE_REPO:-noncelogic/estate-gitops}"
PLANE_URL="${PLANE_URL:-https://plane.ts.noncelogic.com}"
PLANE_WS="${PLANE_WORKSPACE:-noncelogic}"
PLANE_PROJECT="${PLANE_PROJECT:-10d493fb-4cef-4ef1-ab70-a0aefca87d59}"
PLANE_API_KEY_FILE="${PLANE_API_KEY_FILE:-$HOME/.config/conductor/plane-api-key}"

echo "# Sortyard live state, $(date -u +%Y-%m-%dT%H:%MZ)"

echo; echo "## Install ($CONTEXT, namespace $NS)"
if command -v helm >/dev/null && command -v kubectl >/dev/null; then
  helm --kube-context "$CONTEXT" -n "$NS" history sortyard --max 3 2>&1
  echo
  kubectl --context "$CONTEXT" -n "$NS" get deploy \
    -o custom-columns='DEPLOYMENT:.metadata.name,READY:.status.readyReplicas,IMAGE:.spec.template.spec.containers[0].image' 2>&1
  echo
  kubectl --context "$CONTEXT" -n "$NS" get cronjobs 2>&1
  echo
  echo "Pods not Running or Completed:"
  kubectl --context "$CONTEXT" -n "$NS" get pods --no-headers 2>&1 | awk '$3!="Running" && $3!="Completed"{print "  "$1, $3}'
  # The image digest is the install's identity; its revision label names the sortyard commit.
  img=$(kubectl --context "$CONTEXT" -n "$NS" get deploy sortyard-kernel \
    -o jsonpath='{.spec.template.spec.containers[0].image}' 2>/dev/null)
  echo; echo "Kernel image: ${img:-unknown}"
  echo "(The estate pin PR that installed it names its sortyard commit; see the estate section.)"
else
  echo "skipped: helm or kubectl not found"
fi

echo; echo "## GitHub: $REPO"
if command -v gh >/dev/null; then
  echo "main: $(gh api "repos/$REPO/commits/main" --jq '.sha[0:8] + " " + (.commit.message|split("\n")[0])' 2>&1)"
  echo; echo "Open pull requests:"
  gh pr list -R "$REPO" --state open --json number,title,updatedAt \
    --jq '.[] | "  #\(.number) \(.updatedAt[0:10]) \(.title)"' 2>&1
  echo; echo "Merged in the last 15:"
  gh pr list -R "$REPO" --state merged --limit 15 --json number,title,mergedAt,mergeCommit \
    --jq '.[] | "  #\(.number) \(.mergedAt[0:16]) \(.mergeCommit.oid[0:8]) \(.title)"' 2>&1
  echo; echo "## Estate pins: $ESTATE"
  gh pr list -R "$ESTATE" --state open --json number,title,updatedAt \
    --jq '.[] | "  #\(.number) \(.updatedAt[0:10]) \(.title)"' 2>&1
  echo; echo "Last merged follower pins:"
  gh pr list -R "$ESTATE" --state merged --limit 5 --search "sortyard-onprem: follow" \
    --json number,title,mergedAt --jq '.[] | "  #\(.number) \(.mergedAt[0:16]) \(.title)"' 2>&1
else
  echo "skipped: gh not found"
fi

echo; echo "## Board: SORTYARD (open entries)"
if [ -r "$PLANE_API_KEY_FILE" ]; then
  PLANE_API_KEY_FILE="$PLANE_API_KEY_FILE" PLANE_URL="$PLANE_URL" PLANE_WS="$PLANE_WS" \
  PLANE_PROJECT="$PLANE_PROJECT" python3 - <<'PY'
import json, os, time, urllib.request, urllib.error
key = open(os.environ["PLANE_API_KEY_FILE"]).read().strip()
base = f'{os.environ["PLANE_URL"]}/api/v1/workspaces/{os.environ["PLANE_WS"]}/projects/{os.environ["PLANE_PROJECT"]}/'
def get(path):
    for attempt in range(6):  # the API returns 503 now and then
        try:
            req = urllib.request.Request(base + path, headers={"X-API-Key": key})
            return json.load(urllib.request.urlopen(req, timeout=30))
        except urllib.error.HTTPError as e:
            if e.code != 503: raise
            time.sleep(3)
    raise SystemExit("board: 503 six times; try again")
states = {s["id"]: s["name"] for s in get("states/")["results"]}
labels = {l["id"]: l["name"] for l in get("labels/")["results"]}
items, cursor = [], None
while True:
    page = get("issues/?per_page=100" + (f"&cursor={cursor}" if cursor else ""))
    items += page["results"]
    if not page.get("next_page_results"): break
    cursor = page["next_cursor"]
order = ["In Progress", "In Review", "Todo", "Backlog"]
for state in order:
    rows = sorted((i for i in items if states.get(i["state"]) == state), key=lambda i: i["sequence_id"])
    print(f"\n{state} ({len(rows)})")
    for i in rows:
        tags = ",".join(labels.get(x, x) for x in i.get("labels", []))
        print(f'  SORTYARD-{i["sequence_id"]} [{tags}] {i["name"][:110]}')
PY
else
  echo "skipped: no Plane API key at $PLANE_API_KEY_FILE"
fi
