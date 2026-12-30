#!/usr/bin/env sh
# Payload Glass installer. Resolves one product through one channel manifest, verifies the
# binding (product, channel, version, platform, sha256, attestation), and only then installs.
set -eu

REPO="payloadglass/release"
MANIFEST_BASE="https://raw.githubusercontent.com/$REPO/main/manifests"
SIGNER="$REPO/.github/workflows/attest.yml"

usage() {
  cat <<'USAGE'
Usage: install.sh <product> <channel> [version] [options]

  product   sis | estate
  channel   stable | preview | evaluation
  version   X.Y.Z (default: the manifest's "current" version)

Options:
  --dir <path>        Install directory (default: ~/.local/bin)
  --allow-downgrade   Permit installing a version older than the installed one
  --insecure-skip-attestation-check
                      Install WITHOUT verifying build provenance. The digest is still checked,
                      but the manifest is unsigned, so this removes the independent check.

Needs: curl, python3, sha256sum or shasum, and a logged-in GitHub CLI (gh).
USAGE
}

die() {
  echo "Error: $*" >&2
  echo "Nothing was installed." >&2
  exit 1
}

main() {
  product="" channel="" version="" allow_downgrade=0 skip_attestation=0
  dir="${HOME:-}/.local/bin"
  while [ "$#" -gt 0 ]; do
    case "$1" in
      -h | --help) usage; exit 0 ;;
      --dir) [ "$#" -ge 2 ] && [ -n "$2" ] || die "--dir needs a path"; dir="$2"; shift ;;
      --allow-downgrade) allow_downgrade=1 ;;
      --insecure-skip-attestation-check) skip_attestation=1 ;;
      -*) die "unknown option: $1" ;;
      *)
        if [ -z "$product" ]; then product="$1"
        elif [ -z "$channel" ]; then channel="$1"
        elif [ -z "$version" ]; then version="$1"
        else die "unexpected argument: $1"
        fi
        ;;
    esac
    shift
  done
  case "$product" in sis | estate) ;; *) usage >&2; die "name a product: sis or estate" ;; esac
  case "$channel" in
    stable | preview | evaluation) ;;
    *) usage >&2; die "name a channel: stable, preview or evaluation" ;;
  esac
  version="${version#v}"

  case "$(uname -s)/$(uname -m)" in
    Linux/x86_64 | Linux/amd64) platform="x86_64-unknown-linux-gnu" ;;
    Linux/aarch64 | Linux/arm64) platform="aarch64-unknown-linux-gnu" ;;
    Darwin/*) platform="universal-apple-darwin" ;;
    *) die "unsupported platform $(uname -s)/$(uname -m)" ;;
  esac

  command -v curl >/dev/null 2>&1 || die "curl is required"
  command -v python3 >/dev/null 2>&1 || die "python3 is required to read the manifest"
  if command -v sha256sum >/dev/null 2>&1; then hash_cmd="sha256sum"
  elif command -v shasum >/dev/null 2>&1; then hash_cmd="shasum -a 256"
  else die "sha256sum or shasum is required"
  fi
  if [ "$skip_attestation" = 0 ] && ! command -v gh >/dev/null 2>&1; then
    die "the GitHub CLI (gh) is required to verify the attestation. Install it and run 'gh auth login', or accept the risk with --insecure-skip-attestation-check"
  fi

  tmp="$(mktemp -d)"
  trap 'rm -rf "$tmp"' EXIT

  curl -fsSL -o "$tmp/manifest.json" "$MANIFEST_BASE/$product/$channel.json" ||
    die "could not fetch the $product $channel manifest"

  # The installed version is the newer of what this installer recorded and what the binary says.
  record="$dir/.payloadglass-$product.version"
  recorded=""
  if [ -f "$record" ]; then recorded="$(cat "$record")"; fi
  reported=""
  if [ -x "$dir/$product" ]; then
    reported="$("$dir/$product" --version 2>/dev/null | awk 'NR == 1 { print $NF }')" || reported=""
    reported="${reported#v}"
    [ -n "$reported" ] || reported="unknown"
  fi

  python3 -I - "$tmp/manifest.json" "$product" "$channel" "$version" "$platform" \
    "$allow_downgrade" "$recorded" "$reported" >"$tmp/resolved" <<'PY' || die "the manifest does not permit this install"
import json, re, sys

path, product, channel, wanted, platform, allow, recorded, reported = sys.argv[1:]
VERSION = re.compile(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-([0-9A-Za-z]+(?:[.-][0-9A-Za-z]+)*))?")


def refuse(message):
    sys.exit(f"Error: {message}")


def key(version):
    match = VERSION.fullmatch(version)
    if not match:
        return None
    pre = match.group(4)
    ids = [(0, int(p), "") if p.isdigit() else (1, 0, p) for p in pre.split(".")] if pre else []
    return (tuple(int(match.group(i)) for i in (1, 2, 3)), 0 if pre else 1, ids)


try:
    with open(path, encoding="utf-8") as handle:
        manifest = json.load(handle)
    if manifest["schema_version"] != 1:
        refuse("unknown manifest schema version")
    if (manifest["product"], manifest["channel"]) != (product, channel):
        refuse("the manifest is for another product or channel")
    version = wanted or manifest["current"]
    if not version:
        refuse(f"{product} {channel} has no current version")
    if key(version) is None:
        refuse(f"invalid version: {version}")
    matches = [e for e in manifest["entries"] if e["version"] == version and e["platform"] == platform]
    if len(matches) != 1:
        refuse(f"{product} {channel} has no single entry for {version} on {platform}")
    entry = matches[0]
    if entry["status"] != "active":
        refuse(f"{product} {version} is {entry['status']}: {entry.get('withdrawn_reason', '')}")
    tag = f"{product}-v{version}"
    name = entry["asset_name"]
    if (entry["product"], entry["channel"]) != (product, channel):
        refuse("entry is not bound to this product and channel")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name) or not name.endswith(".tar.gz"):
        refuse(f"unusable asset name: {name}")
    url = f"https://github.com/payloadglass/release/releases/download/{tag}/{name}"
    if entry["url"] != url:
        refuse("entry url is not bound to this product and version")
    if not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"]):
        refuse("entry has no valid sha256")
    expected = {
        "repo": "payloadglass/release",
        "signer_workflow": "payloadglass/release/.github/workflows/attest.yml",
        "source_ref": f"refs/tags/{tag}",
    }
    if entry["attestation"] != expected:
        refuse("entry has no attestation reference bound to this release")
except (KeyError, TypeError, ValueError) as error:
    refuse(f"malformed manifest: {error!r}")

if allow != "1":
    for installed in (recorded, reported):
        if not installed:
            continue
        if key(installed) is None:
            refuse(f"cannot tell which {product} version is installed; use --allow-downgrade to replace it")
        if key(version) < key(installed):
            refuse(f"{version} is older than the installed {installed}; use --allow-downgrade to do this on purpose")

print(version, name, url, entry["sha256"], f"refs/tags/{tag}", sep="\n")
PY

  { read -r version; read -r name; read -r url; read -r sha256; read -r source_ref; } <"$tmp/resolved"

  archive="$tmp/$name"
  curl -fsSL -o "$archive" "$url" || die "could not download $url"
  actual="$($hash_cmd "$archive" | awk '{ print $1 }')"
  [ "$actual" = "$sha256" ] || die "sha256 mismatch for $name (manifest $sha256, download $actual)"

  if [ "$skip_attestation" = 1 ]; then
    echo "WARNING: attestation NOT verified (--insecure-skip-attestation-check)" >&2
  else
    gh attestation verify "$archive" --repo "$REPO" --signer-workflow "$SIGNER" \
      --source-ref "$source_ref" >/dev/null ||
      die "attestation verification failed for $name (missing, not from $source_ref, or gh is not logged in or too old)"
  fi

  # Regular files only, no absolute or parent paths, no links.
  python3 -I - "$archive" "$tmp/unpacked" >"$tmp/files" <<'PY' || die "unsafe archive"
import os, shutil, sys, tarfile

with tarfile.open(sys.argv[1], "r:gz") as tar:
    for member in tar.getmembers():
        parts = [p for p in member.name.split("/") if p not in ("", ".")]
        if member.name.startswith("/") or ".." in parts or "\n" in member.name:
            sys.exit(f"Error: unsafe path in archive: {member.name!r}")
        if member.isdir():
            continue
        if not member.isfile() or not parts:
            sys.exit(f"Error: unsupported member in archive: {member.name!r}")
        target = os.path.join(sys.argv[2], *parts)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with tar.extractfile(member) as source, open(target, "wb") as out:
            shutil.copyfileobj(source, out)
        os.chmod(target, 0o755 if member.mode & 0o111 else 0o644)
        print("/".join(parts))
PY

  mkdir -p "$dir"
  while IFS= read -r file; do
    mkdir -p "$(dirname "$dir/$file")"
    cp -p "$tmp/unpacked/$file" "$dir/$file.new"
    mv -f "$dir/$file.new" "$dir/$file"
  done <"$tmp/files"
  printf '%s\n' "$version" >"$record"
  echo "Installed $product $version ($channel, $platform) to $dir"
}

main "$@"
