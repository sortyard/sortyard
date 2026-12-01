#!/usr/bin/env bash
# Console build check (SY-DEC-023), run from tests/test_console_build.py.
# Only when console/ or src/sortyard/console/static differ from the base (the merge-base with
# origin/main, or HEAD^ on main) does it run: npm ci, npm run build, vitest, and a check that
# the rebuilt bundle is the committed one. Otherwise it returns at once. With no base to compare
# against (a shallow clone), it assumes a change and runs.
set -euo pipefail

root="$(git rev-parse --show-toplevel)"
cd "$root"
paths=(console src/sortyard/console/static)

branch="$(git rev-parse --abbrev-ref HEAD)"
base=""
if [ "$branch" = "main" ]; then
  base="$(git rev-parse --verify -q 'HEAD^' || true)"
else
  base="$(git merge-base origin/main HEAD 2>/dev/null || true)"
fi

if [ -n "$base" ]; then
  changed="$(git diff --name-only "$base" -- "${paths[@]}"; git ls-files --others --exclude-standard -- "${paths[@]}")"
  if [ -z "$changed" ]; then
    echo "console-ci: console/ and static/ match the base; nothing to build"
    exit 0
  fi
else
  echo "console-ci: no base to compare with; building"
fi

cd console
npm ci
npm run build
npx vitest run
cd "$root"
static=src/sortyard/console/static
# Untracked rebuilt files are invisible to git diff; list them and fail, then compare to HEAD.
untracked="$(git ls-files --others --exclude-standard -- "$static")"
if [ -n "$untracked" ]; then
  echo "console-ci: the rebuild produced files that are not committed:" >&2
  echo "$untracked" >&2
  exit 1
fi
git diff --exit-code HEAD -- "$static"
echo "console-ci: the rebuilt bundle is the committed one"
