#!/usr/bin/env bash
# Refuse a release whose assets could be taken for the checksum file of an already released sis
# installer or `sis update`, which would let it install from this repository.
# usage: check-assets.sh <tag> <assets-directory>
#
# The names those match, case-insensitively (install.ps1 compares with -eq; sis update's
# find_checksum_asset): sha256sums, sha256sums.txt, sis-<tag>-checksums.txt, and any name containing
# "checksum" or "sha256" that ends in .txt, .sha256 or .sums.
set -euo pipefail
tag="$1" assets="$2"

fail() {
  echo "::error::$*" >&2
  exit 1
}

[[ "$tag" =~ ^(sis|estate)-v[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?$ ]] || fail "tag $tag is not <product>-vX.Y.Z"
product="${tag%%-v*}"

shopt -s nullglob dotglob
for path in "$assets"/*; do
  name="${path##*/}"
  [ "$name" != "SHA256SUMS.$product" ] || continue
  lower="$(printf '%s' "$name" | tr '[:upper:]' '[:lower:]')"
  match=""
  case "$lower" in
    sha256sums) match=1 ;;
    *checksum* | *sha256*)
      case "$lower" in *.txt | *.sha256 | *.sums) match=1 ;; esac
      ;;
  esac
  [ -z "$match" ] || fail "$name looks like a checksum file to released sis installers; use SHA256SUMS.$product"
done
