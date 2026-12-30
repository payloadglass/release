#!/usr/bin/env bash
# Print the commit that manifest history must be compared with, or fail. Never "no comparison".
# usage: history_base.sh <event> <previous-or-base-sha> <ref>
set -euo pipefail
event="$1" previous="$2" ref="$3"
zero="0000000000000000000000000000000000000000"

fail() {
  echo "::error::cannot check manifest history: $*" >&2
  exit 1
}

if [ "$event" = push ] && [ "$previous" = "$zero" ]; then
  # A new branch has no previous sha: compare with where it left main. main itself is never new.
  [ "$ref" != refs/heads/main ] || fail "main was created anew"
  previous="$(git merge-base origin/main HEAD)" || fail "the branch shares no history with main"
fi
[ -n "$previous" ] || fail "no previous commit given"
git cat-file -e "$previous^{commit}" 2>/dev/null || fail "$previous is unknown (history rewritten?)"
git merge-base --is-ancestor "$previous" HEAD || fail "$previous is not an ancestor of HEAD (force push?)"
printf '%s\n' "$previous"
