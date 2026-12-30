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

usable() {
  [ -n "$1" ] && [ "$1" != "$zero" ] && git cat-file -e "$1^{commit}" 2>/dev/null &&
    git merge-base --is-ancestor "$1" HEAD
}

if ! usable "$previous"; then
  # main is strict. Another ref (a new or rewritten branch) is compared with where it left main.
  [ "$ref" != refs/heads/main ] ||
    fail "previous commit '$previous' of main ($event) is unknown or not an ancestor of HEAD (force push?)"
  previous="$(git merge-base origin/main HEAD)" || fail "$ref shares no history with main"
fi
printf '%s\n' "$previous"
