#!/usr/bin/env bash
# Console build check (SY-DEC-023), run from tests/test_console_build.py.
# Only when console/ or src/sortyard/console/static differ from the base (the merge-base with
# origin/main, or HEAD^ on main) does it run: npm ci, npm run build, vitest, and a check that
# the rebuilt bundle is the committed one. Otherwise it returns at once. With no base to compare
# against (a shallow clone), it assumes a change and runs.
set -euo pipefail

root="$(git rev-parse --show-toplevel)"
cd "$root"
paths=(console src/sortyard/console/static spec/console-catalog.schema.json spec/console-catalog.cases.json)

on_main() {
  # On main: the branch is main, or a detached HEAD is origin/main itself.
  local br
  br="$(git symbolic-ref -q --short HEAD 2>/dev/null || true)"
  if [ -n "$br" ]; then
    [ "$br" = "main" ]
  else
    [ "$(git rev-parse -q --verify origin/main 2>/dev/null || true)" = "$(git rev-parse HEAD)" ]
  fi
}

find_base() {
  # On main the base is HEAD^; on any other branch it is the merge-base with origin/main.
  if on_main; then
    git rev-parse --verify -q 'HEAD^' 2>/dev/null || true
  else
    git merge-base origin/main HEAD 2>/dev/null || true
  fi
}

base="$(find_base)"
# actions/checkout fetches one commit, so the merge-base or HEAD^ may be missing: fetch the
# history (and origin/main) before falling back to a build.
if [ -z "$base" ] && [ "$(git rev-parse --is-shallow-repository)" = "true" ]; then
  git fetch -q --no-tags --unshallow origin '+refs/heads/main:refs/remotes/origin/main' 2>/dev/null || true
  base="$(find_base)"
fi

if [ -n "$base" ]; then
  changed="$(git diff --name-only "$base" -- "${paths[@]}"; git ls-files --others --exclude-standard -- console spec/console-catalog.schema.json spec/console-catalog.cases.json; git ls-files --others -- src/sortyard/console/static)"
  if [ -z "$changed" ]; then
    echo "console-ci: console/ and static/ match the base; nothing to build"
    exit 0
  fi
else
  echo "console-ci: no base to compare with; building"
fi

static=src/sortyard/console/static
# Rebuild outside the checkout: the build empties its output directory, which must not be a
# working tree holding files that are not committed yet.
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
cd console
npm ci
SORTYARD_CONSOLE_OUT="$work/built" npm run build
npx vitest run
cd "$root"
# Compare the rebuild to the index (a staged regenerated bundle passes), file by file. Files in
# the checkout that the index lacks are listed too; .gitignore'd ones are not exempt: they are
# missing from a clean checkout as well.
mkdir "$work/index"
git ls-files -z -- "$static" | xargs -0 -r git checkout-index --prefix="$work/index/" --
index="$work/index/$static"
mkdir -p "$index"
untracked="$(git ls-files --others -- "$static")"
if [ -n "$untracked" ]; then
  echo "console-ci: the checkout has files under $static that are not committed:" >&2
  echo "$untracked" >&2
  exit 1
fi
# diff -r follows symlinks and ignores the executable bit: compare file types and that bit too.
# Portable (no GNU find -printf) and fail closed: a failing inventory fails the comparison.
# Records are NUL-terminated (a name may hold a newline) and every stage's status is checked.
kinds() {
  local d="$1" out="$2" f t x
  local list="$out.list" recs="$out.recs"
  (cd "$d" && find . -mindepth 1 -print0) >"$list" || return 1
  (
    cd "$d" || exit 1
    while IFS= read -r -d '' f; do
      if [ -L "$f" ]; then t=l; elif [ -d "$f" ]; then t=d; elif [ -f "$f" ]; then t=f; else t=o; fi
      if [ -x "$f" ] && [ ! -d "$f" ]; then x=x; else x=-; fi
      printf '%s %s %s\0' "$t" "$x" "${f#./}"
    done <"$list"
  ) >"$recs" || return 1
  LC_ALL=C sort -z "$recs" >"$out" || return 1
}
same_kinds() {
  local n="$work/kinds.$RANDOM"
  kinds "$1" "$n.a" || { echo "console-ci: cannot inventory $1" >&2; return 1; }
  kinds "$2" "$n.b" || { echo "console-ci: cannot inventory $2" >&2; return 1; }
  cmp -s "$n.a" "$n.b" || { diff <(tr '\0' '\n' <"$n.a") <(tr '\0' '\n' <"$n.b") || true; return 1; }
}
if ! diff -r "$index" "$work/built" || ! same_kinds "$index" "$work/built"; then
  echo "console-ci: the rebuilt bundle differs from the committed one" >&2
  exit 1
fi
# The checkout itself (unstaged edits and deletions included) must be the rebuild too.
if ! diff -r "$root/$static" "$work/built" || ! same_kinds "$root/$static" "$work/built"; then
  echo "console-ci: the checkout's $static differs from the rebuilt bundle" >&2
  exit 1
fi
echo "console-ci: the rebuilt bundle is the committed one"
