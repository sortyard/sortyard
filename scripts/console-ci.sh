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

find_base() {
  if [ "$(git rev-parse --abbrev-ref HEAD)" = "main" ]; then
    git rev-parse --verify -q 'HEAD^' 2>/dev/null || true
  else
    git merge-base origin/main HEAD 2>/dev/null || true
  fi
}

base="$(find_base)"
# actions/checkout fetches one commit, so origin/main or HEAD^ may be missing: fetch the history
# (and origin/main) before falling back to a build.
if [ -z "$base" ] && [ "$(git rev-parse --is-shallow-repository)" = "true" ]; then
  git fetch -q --no-tags --unshallow origin '+refs/heads/main:refs/remotes/origin/main' 2>/dev/null || true
  base="$(find_base)"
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
# Untracked rebuilt files are invisible to git diff; list them and fail, then compare to the index, so a staged regenerated bundle passes.
# No --exclude-standard: .gitignore'd output (build/ directories) is missing from a clean checkout too.
untracked="$(git ls-files --others -- "$static")"
if [ -n "$untracked" ]; then
  echo "console-ci: the rebuild produced files that are not committed:" >&2
  echo "$untracked" >&2
  exit 1
fi
git diff --exit-code -- "$static"
echo "console-ci: the rebuilt bundle is the committed one"
