#!/usr/bin/env sh
# Payload Glass installer. Resolves one product through one channel manifest, verifies the
# binding (product, channel, version, platform, sha256, attestation), and only then installs.
set -eu

REPO="payloadglass/release"
MANIFEST_BASE="https://raw.githubusercontent.com/$REPO/main/manifests"
SIGNER="$REPO/.github/workflows/attest.yml"
CHANNELS="stable preview evaluation"

# What each product installs. This is the only place it is declared; nothing else in an archive is
# installed. *_BIN goes into the install directory and every file listed must be at the archive root.
# *_PRIVATE is optional, may be anywhere in the archive, and goes into
# <dir>/../lib/payloadglass/<product>/, which is not on PATH.
SIS_BIN="sis sis-cdr-worker"
SIS_PRIVATE=""
ESTATE_BIN="estate"
ESTATE_PRIVATE="sis sis-cdr-worker"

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

Each product's binary must answer "<product> --version" with the line "<product> X.Y.Z".

Needs: curl, python3, sha256sum or shasum, and a logged-in GitHub CLI (gh).
USAGE
}

die() {
  echo "Error: $*" >&2
  echo "Nothing was installed." >&2
  exit 1
}

fetch() {
  curl --proto '=https' --tlsv1.2 -fsSL -o "$1" "$2"
}

# The --version contract: exit 0, and the first line is exactly "<product> <version>".
reported_version() {
  output="$("$1" --version </dev/null 2>/dev/null)" || return 0
  line="$(printf '%s\n' "$output" | sed -n 1p)"
  case "$line" in
    "$2 "*) printf '%s\n' "${line#"$2 "}" ;;
  esac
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
  case "$product" in
    sis) bin_files="$SIS_BIN" private_files="$SIS_PRIVATE" ;;
    estate) bin_files="$ESTATE_BIN" private_files="$ESTATE_PRIVATE" ;;
    *) usage >&2; die "name a product: sis or estate" ;;
  esac
  case "$channel" in
    stable | preview | evaluation) ;;
    *) usage >&2; die "name a channel: stable, preview or evaluation" ;;
  esac
  version="${version#v}"

  case "$(uname -s)/$(uname -m)" in
    Linux/x86_64 | Linux/amd64) platform="x86_64-unknown-linux-gnu" ;;
    Linux/aarch64 | Linux/arm64) platform="aarch64-unknown-linux-gnu" ;;
    Darwin/x86_64) platform="universal-apple-darwin x86_64-apple-darwin" ;;
    Darwin/arm64 | Darwin/aarch64) platform="universal-apple-darwin aarch64-apple-darwin" ;;
    MINGW* | MSYS* | CYGWIN* | Windows*)
      die "this installer does not support Windows. Follow 'Verify by hand' in https://github.com/$REPO#verify-by-hand" ;;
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

  # Every channel of this product: a version withdrawn in any of them is withdrawn.
  for name in $CHANNELS; do
    fetch "$tmp/$name.json" "$MANIFEST_BASE/$product/$name.json" ||
      die "could not fetch the $product $name manifest"
  done

  lib="$(python3 -I -c 'import os, sys; print(os.path.join(os.path.dirname(os.path.abspath(sys.argv[1])), "lib", "payloadglass", sys.argv[2]))' "$dir" "$product")"
  # The installed version is the newer of what this installer recorded and what the binary says.
  recorded=""
  if [ -f "$lib/version" ]; then recorded="$(cat "$lib/version")"; fi
  reported=""
  if [ -f "$dir/$product" ] && [ -x "$dir/$product" ]; then
    reported="$(reported_version "$dir/$product" "$product")"
    [ -n "$reported" ] || reported="unknown"
  fi

  python3 -I - "$tmp" "$product" "$channel" "$version" "$platform" \
    "$allow_downgrade" "$recorded" "$reported" "$CHANNELS" >"$tmp/resolved" <<'PY' || die "the manifests do not permit this install"
import json, re, sys

directory, product, channel, wanted, platforms, allow, recorded, reported, channels = sys.argv[1:]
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
    manifests = {}
    for name in channels.split():
        with open(f"{directory}/{name}.json", encoding="utf-8") as handle:
            manifest = json.load(handle)
        if manifest["schema_version"] != 1:
            refuse(f"the {name} manifest has an unknown schema version")
        if (manifest["product"], manifest["channel"]) != (product, name):
            refuse(f"the {name} manifest header names another product or channel")
        manifests[name] = manifest
    version = wanted or manifests[channel]["current"]
    if not version:
        refuse(f"{product} {channel} has no current version")
    if key(version) is None:
        refuse(f"invalid version: {version}")
    for platform in platforms.split():
        matches = [e for e in manifests[channel]["entries"] if (e["version"], e["platform"]) == (version, platform)]
        if matches:
            break
    if len(matches) != 1:
        refuse(f"{product} {channel} has no single entry for {version} on {platforms}")
    entry = matches[0]
    for name, manifest in manifests.items():
        for other in manifest["entries"]:
            if (other["version"], other["platform"]) != (version, platform):
                continue
            if other["status"] != "active":
                refuse(f"{product} {version} is {other['status']} in {name}: {other.get('withdrawn_reason', '')}")
            if (other["asset_name"], other["sha256"]) != (entry["asset_name"], entry["sha256"]):
                refuse(f"channels disagree about the bytes of {product} {version}: {channel} and {name}")
    tag = f"{product}-v{version}"
    name = entry["asset_name"]
    if (entry["product"], entry["channel"]) != (product, channel):
        refuse("entry is bound to another product or channel")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name) or not name.endswith(".tar.gz"):
        refuse(f"unusable asset name: {name}")
    url = f"https://github.com/payloadglass/release/releases/download/{tag}/{name}"
    if entry["url"] != url:
        refuse(f"entry url is not the release asset {name} under tag {tag}")
    if not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"]):
        refuse("entry has a malformed sha256")
    expected = {
        "repo": "payloadglass/release",
        "signer_workflow": "payloadglass/release/.github/workflows/attest.yml",
        "source_ref": f"refs/tags/{tag}",
    }
    if entry["attestation"] != expected:
        refuse("entry has no attestation reference bound to this release")
except (KeyError, TypeError, ValueError, AttributeError) as error:
    refuse(f"malformed manifest: {error!r}")

if allow != "1":
    for installed in (recorded, reported):
        if not installed:
            continue
        if key(installed) is None:
            refuse(f"cannot tell which {product} version is installed; use --allow-downgrade to replace it")
        if key(version) < key(installed):
            refuse(f"{version} is older than the installed {installed}; use --allow-downgrade to do this on purpose")

print(version, name, url, entry["sha256"], f"refs/tags/{tag}", platform, sep="\n")
PY

  { read -r version; read -r name; read -r url; read -r sha256; read -r source_ref; read -r platform; } <"$tmp/resolved"

  archive="$tmp/$name"
  fetch "$archive" "$url" || die "could not download $url"
  actual="$($hash_cmd "$archive" | awk '{ print $1 }')"
  [ "$actual" = "$sha256" ] || die "sha256 mismatch for $name (manifest $sha256, download $actual)"

  if [ "$skip_attestation" = 1 ]; then
    echo "WARNING: attestation NOT verified (--insecure-skip-attestation-check)" >&2
  else
    gh attestation verify "$archive" --repo "$REPO" --signer-workflow "$SIGNER" \
      --source-ref "$source_ref" >/dev/null ||
      die "attestation verification failed for $name (missing, not from $source_ref, or gh is not logged in or too old)"
  fi

  # The whole archive must be harmless; only the declared executables are taken from it.
  python3 -I - "$archive" "$tmp/unpacked" "$product" "$bin_files" "$private_files" <<'PY' || die "unusable archive"
import os, shutil, sys, tarfile

archive, out, product, bin_files, private_files = sys.argv[1:]


def refuse(message):
    sys.exit(f"Error: {message}")


wanted_bin, wanted_private, found = bin_files.split(), private_files.split(), {}
with tarfile.open(archive, "r:gz") as tar:
    for member in tar.getmembers():
        parts = [p for p in member.name.split("/") if p not in ("", ".")]
        if member.name.startswith("/"):
            refuse(f"absolute path in archive: {member.name!r}")
        if ".." in parts:
            refuse(f"parent traversal in archive: {member.name!r}")
        if member.isdir():
            continue
        if not member.isfile() or not parts:
            refuse(f"link or special file in archive: {member.name!r}")
        base = parts[-1]
        if len(parts) == 1 and base in wanted_bin:
            slot = ("bin", base)
        elif base in wanted_private:
            slot = ("private", base)
        else:
            continue
        if slot in found:
            refuse(f"two files in the archive claim to be {base}")
        found[slot] = member
    for name in wanted_bin:
        if ("bin", name) not in found:
            refuse(f"archive has no {name} at its root")
    for (kind, name), member in found.items():
        target = os.path.join(out, kind, name)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with tar.extractfile(member) as source, open(target, "wb") as handle:
            shutil.copyfileobj(source, handle)
        os.chmod(target, 0o755)
PY

  # The new binary must say it is what the manifest says it is.
  says="$(reported_version "$tmp/unpacked/bin/$product" "$product")"
  [ "$says" = "$version" ] ||
    die "$product --version in the archive does not print \"$product $version\""

  # All or nothing: stage next to each destination, rename into place, undo on any failure.
  python3 -I - "$tmp/unpacked" "$dir" "$lib" "$version" "$private_files" <<'PY' || die "installation failed; the previous files were restored"
import os, shutil, signal, sys, tempfile

unpacked, directory, lib, version, private_files = sys.argv[1:]


def stop(signum, frame):
    sys.exit(f"Error: interrupted by signal {signum}")


for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
    signal.signal(number, stop)

# (destination, staged source or None to remove)
plan = []
for kind, target in (("bin", directory), ("private", lib)):
    source = os.path.join(unpacked, kind)
    names = sorted(os.listdir(source)) if os.path.isdir(source) else []
    plan += [(os.path.join(target, n), os.path.join(source, n)) for n in names]
    if kind == "private":
        # A bundled component the new release no longer carries must not stay behind.
        stale = [n for n in private_files.split() if n not in names and os.path.lexists(os.path.join(lib, n))]
        plan += [(os.path.join(lib, n), None) for n in stale]
record = os.path.join(unpacked, "version")
with open(record, "w", encoding="utf-8") as handle:
    handle.write(version + "\n")
plan.append((os.path.join(lib, "version"), record))

for destination, _ in plan:
    if os.path.isdir(destination):
        sys.exit(f"Error: {destination} is a directory")

stages, staged, done = {}, [], []
try:
    for index, (destination, source) in enumerate(plan):
        parent = os.path.dirname(destination)
        if parent not in stages:
            os.makedirs(parent, exist_ok=True)
            stages[parent] = tempfile.mkdtemp(prefix=".pg-stage-", dir=parent)
        new = old = None
        if source:
            new = os.path.join(stages[parent], f"{index}.new")
            shutil.copy2(source, new)
        if os.path.lexists(destination):
            old = os.path.join(stages[parent], f"{index}.old")
            shutil.copy2(destination, old, follow_symlinks=False)
        staged.append((destination, new, old))
    for destination, new, old in staged:
        done.append((destination, old))
        if new:
            os.replace(new, destination)
        else:
            os.unlink(destination)
except BaseException as error:
    for destination, old in reversed(done):
        if old:
            os.replace(old, destination)
        elif os.path.lexists(destination):
            os.unlink(destination)
    sys.exit(f"Error: {error}")
finally:
    for stage in stages.values():
        shutil.rmtree(stage, ignore_errors=True)
PY

  echo "Installed $product $version ($channel, $platform) to $dir"
  if [ "$product" = estate ] && [ -f "$lib/sis" ]; then
    echo "Bundled sis is at $lib/sis; point Estate at it with ESTATE_SIS_BIN=$lib/sis"
  fi
}

main "$@"
