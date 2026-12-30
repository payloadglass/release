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
# <dir>/.payloadglass/<product>/sis/, which is not on PATH. It is only installed when the manifest
# entry declares it under "bundles". The installer writes nothing outside <dir>.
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
  output="$("$1" --version </dev/null 2>/dev/null)" || return
  line="$(printf '%s\n' "$output" | sed -n 1p)"
  case "$line" in
    "$2 "*) printf '%s\n' "${line#"$2 "}" ;;
  esac
}

# check_version <binary> <product> <version>
check_version() {
  status=0
  says="$(reported_version "$1" "$2")" || status=$?
  case "$status" in
    126 | 127) die "could not execute the downloaded $2 to check its version. If $(dirname "$tmp") is mounted noexec, set TMPDIR to a directory that allows execution" ;;
  esac
  [ "$status" = 0 ] && [ "$says" = "$3" ] || die "$2 --version in the archive does not print \"$2 $3\""
}

# open_to_others(info): may anyone but the invoking user write a directory with these stat results?
# Group write is allowed only for a user private group: the user's own primary group, named after
# them, with nobody else in it (the Ubuntu and Fedora default, where umask 002 gives mode 775).
DIRECTORY_RULE='
import grp, os, pwd, stat


def open_to_others(info):
    if info.st_mode & stat.S_IWOTH:
        return True
    if not info.st_mode & stat.S_IWGRP:
        return False
    try:
        user = pwd.getpwuid(os.geteuid())
        group = grp.getgrgid(info.st_gid)
    except KeyError:
        return True
    return not (
        info.st_uid == user.pw_uid
        and info.st_gid == user.pw_gid
        and group.gr_name == user.pw_name
        and not group.gr_mem
        and all(other.pw_name == user.pw_name for other in pwd.getpwall() if other.pw_gid == info.st_gid)
    )
'

# verified_download <file> <url> <sha256> <source_ref>: the checks every downloaded release passes.
verified_download() {
  fetch "$1" "$2" || die "could not download $2"
  actual="$($hash_cmd "$1" | awk '{ print $1 }')"
  [ "$actual" = "$3" ] || die "sha256 mismatch for ${1##*/} (manifest $3, download $actual)"
  if [ "$skip_attestation" = 1 ]; then
    echo "WARNING: attestation NOT verified (--insecure-skip-attestation-check)" >&2
  else
    gh attestation verify "$1" --repo "$REPO" --signer-workflow "$SIGNER" --source-ref "$4" >/dev/null ||
      die "attestation verification failed for ${1##*/} (missing, not from $4, or gh is not logged in or too old)"
  fi
}

# unpack <archive> <out> <root executables> <optional executables>
# The whole archive must be harmless; only the named executables are taken from it.
unpack() {
  python3 -I - "$1" "$2" "$3" "$4" <<'PY' || die "unusable archive"
import os, shutil, sys, tarfile

archive, out, bin_files, private_files = sys.argv[1:]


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
  case "$dir" in -*) dir="./$dir" ;; esac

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

  tmp="$(mktemp -d "${TMPDIR:-/tmp}/payloadglass.XXXXXX")"
  trap 'rm -rf "$tmp"' EXIT

  # Every channel of this product: a version withdrawn in any of them is withdrawn.
  for name in $CHANNELS; do
    fetch "$tmp/$name.json" "$MANIFEST_BASE/$product/$name.json" ||
      die "could not fetch the $product $name manifest"
  done

  # Sis manifests are only needed if an Estate entry bundles sis; the resolver refuses then.
  if [ "$product" = estate ]; then
    for name in $CHANNELS; do
      fetch "$tmp/sis-$name.json" "$MANIFEST_BASE/sis/$name.json" || rm -f "$tmp/sis-$name.json"
    done
  fi

  # Installer state lives inside the install directory and must not be someone else's to change.
  state="$dir/.payloadglass/$product"
  python3 -I - "$DIRECTORY_RULE" "$dir" "$dir/.payloadglass" "$state" "$state/sis" "$state/version" <<'PY' || die "refusing to install into $dir"
import os, stat, sys

exec(sys.argv[1])
directory, *paths = sys.argv[2:]
try:
    if open_to_others(os.stat(directory)):
        sys.exit(f"Error: the install directory {directory} is writable by group or others (chmod go-w it)")
except FileNotFoundError:
    pass
for index, path in enumerate(paths):
    try:
        info = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        continue
    wanted = stat.S_ISREG if index == len(paths) - 1 else stat.S_ISDIR
    if stat.S_ISLNK(info.st_mode):
        sys.exit(f"Error: {path} is a symlink")
    if info.st_uid != os.geteuid():
        sys.exit(f"Error: {path} is owned by another user")
    if open_to_others(info) if stat.S_ISDIR(info.st_mode) else info.st_mode & 0o022:
        sys.exit(f"Error: {path} is writable by group or others (chmod go-w it)")
    if not wanted(info.st_mode):
        sys.exit(f"Error: {path} is not the expected kind of file")
PY

  # The installed version is the newer of what this installer recorded and what the binary says.
  # A record without its binary is stale and ignored.
  recorded="" reported=""
  if [ -f "$dir/$product" ]; then
    if [ -f "$state/version" ]; then recorded="$(cat "$state/version")"; fi
    if [ -x "$dir/$product" ]; then
      reported="$(reported_version "$dir/$product" "$product")" || reported=""
      [ -n "$reported" ] || reported="unknown"
    fi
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


def check_withdrawn(product, version, platform, entry, manifests, channel):
    """No channel may have withdrawn this release or its bytes, or bind it to other bytes."""
    for name, manifest in manifests.items():
        for other in manifest["entries"]:
            if (other["version"], other["platform"]) != (version, platform):
                continue
            if other["status"] != "active":
                refuse(f"{product} {version} is {other['status']} in {name}: {other.get('withdrawn_reason', '')}")
            if (other["asset_name"], other["sha256"], other.get("bundles", [])) != (
                    entry["asset_name"], entry["sha256"], entry.get("bundles", [])):
                refuse(f"channels disagree about the bytes of {product} {version}: {channel} and {name}")
    # Withdrawn bytes stay withdrawn under any version, platform alias or channel.
    for name, manifest in manifests.items():
        for other in manifest["entries"]:
            if other["status"] != "active" and other["sha256"] == entry["sha256"]:
                refuse(f"these {product} bytes were withdrawn in {name} as {other['version']} {other['platform']}")


def check_binding(entry, product, channel, version):
    """The entry names this product and channel, and its file, URL and attestation belong to this version."""
    tag = f"{product}-v{version}"
    name = entry["asset_name"]
    if (entry["product"], entry["channel"]) != (product, channel):
        refuse("entry is bound to another product or channel")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name) or not name.endswith(".tar.gz"):
        refuse(f"unusable asset name: {name}")
    if entry["url"] != f"https://github.com/payloadglass/release/releases/download/{tag}/{name}":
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


def asset(entry):
    return (entry["asset_name"], entry["url"], entry["sha256"], entry["attestation"]["source_ref"])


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
    bundles = entry.get("bundles", [])
    check_withdrawn(product, version, platform, entry, manifests, channel)
    check_binding(entry, product, channel, version)

    bundle = None
    if bundles:
        if product != "estate" or len(bundles) != 1 or bundles[0]["product"] != "sis":
            refuse("only an estate entry may bundle, and only one sis")
        bundled = bundles[0]["version"]
        if key(bundled) is None:
            refuse("the bundled sis has a malformed version")
        sis = {}
        for name in channels.split():
            try:
                with open(f"{directory}/sis-{name}.json", encoding="utf-8") as handle:
                    sis[name] = json.load(handle)
            except OSError:
                refuse(f"could not fetch the sis {name} manifest to check the bundled sis")
            if (sis[name]["product"], sis[name]["channel"]) != ("sis", name):
                refuse(f"the sis {name} manifest header names another product or channel")
        # The universal macOS build serves both architectures.
        wanted_platforms = [platform] + (["universal-apple-darwin"] if platform.endswith("-apple-darwin") else [])
        listed = [
            (p, name, e) for p in wanted_platforms for name, m in sis.items() for e in m["entries"]
            if (e["version"], e["platform"]) == (bundled, p)
        ]
        if not listed:
            refuse(f"no sis manifest lists sis {bundled} for {platform}")
        for p, name, other in listed:
            if other["status"] != "active":
                refuse(f"the bundled sis {bundled} is withdrawn in sis {name}")
        source_platform, source_channel, source = listed[0]
        check_withdrawn("sis", bundled, source_platform, source, sis, source_channel)
        check_binding(source, "sis", source_channel, bundled)
        bundle = (bundled, source)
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

print(version, *asset(entry), platform, sep="\n")
print(*((bundle[0], *asset(bundle[1])) if bundle else ["-"] * 5), sep="\n")
PY

  {
    read -r version; read -r name; read -r url; read -r sha256; read -r source_ref; read -r platform
    read -r sis_version; read -r sis_name; read -r sis_url; read -r sis_sha256; read -r sis_source_ref
  } <"$tmp/resolved"

  verified_download "$tmp/$name" "$url" "$sha256" "$source_ref"
  unpack "$tmp/$name" "$tmp/unpacked" "$bin_files" "$private_files"

  if [ "$sis_version" = "-" ]; then
    [ ! -d "$tmp/unpacked/private" ] || die "the archive bundles sis but the manifest entry does not declare it"
  else
    bundled="$tmp/unpacked/private/sis" bundled_worker="$tmp/unpacked/private/sis-cdr-worker"
    [ -f "$bundled" ] || die "the manifest entry declares a bundled sis but the archive has none"
    # The bundle must be the released sis: fetch that release, verify it as a direct install would,
    # and compare the files.
    mkdir "$tmp/original"
    verified_download "$tmp/original/$sis_name" "$sis_url" "$sis_sha256" "$sis_source_ref"
    unpack "$tmp/original/$sis_name" "$tmp/original/unpacked" sis sis-cdr-worker
    cmp -s "$bundled" "$tmp/original/unpacked/bin/sis" ||
      die "the bundled sis is not the sis $sis_version release binary"
    worker="$tmp/original/unpacked/private/sis-cdr-worker"
    if [ -f "$worker" ]; then
      [ -f "$bundled_worker" ] || die "the bundle has no sis-cdr-worker but the sis $sis_version release ships one"
      cmp -s "$bundled_worker" "$worker" ||
        die "the bundled sis-cdr-worker is not the sis $sis_version release binary"
    else
      [ ! -f "$bundled_worker" ] || die "the bundle carries a sis-cdr-worker that sis $sis_version does not ship"
    fi
    check_version "$bundled" sis "$sis_version"
  fi

  # The new binary must say it is what the manifest says it is.
  check_version "$tmp/unpacked/bin/$product" "$product" "$version"

  # All or nothing: stage next to each destination, rename into place, undo on any failure. From here
  # the shell ignores signals; the step below handles them until the files are in place.
  # Its exit status: 0 installed, 1 nothing changed or everything restored, anything else unknown.
  trap '' INT TERM HUP QUIT
  status=0
  python3 -I - "$DIRECTORY_RULE" "$tmp/unpacked" "$dir" "$product" "$version" "$private_files" <<'PY' || status=$?
import os, signal, stat, sys

exec(sys.argv[1])
unpacked, directory, product, version, private_files = sys.argv[2:]
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)
done = []  # (destination directory fd, name, previous copy or None)


def ignore_signals():
    for number in SIGNALS:
        signal.signal(number, signal.SIG_IGN)


def stop(signum, frame):
    ignore_signals()  # a second signal must not interrupt the rollback
    sys.exit(f"interrupted by signal {signum}")


def private_to_us(fd, path):
    info = os.fstat(fd)
    if info.st_uid != os.geteuid():
        sys.exit(f"Error: {path} is owned by another user")
    if open_to_others(info):
        sys.exit(f"Error: {path} is writable by group or others (chmod go-w it)")


def open_install_dir():
    missing, path = [], os.path.abspath(directory)
    while not os.path.isdir(path):
        missing.append(path)
        path = os.path.dirname(path)
    for path in reversed(missing):
        os.mkdir(path)
        os.chmod(path, 0o755)  # whatever the umask
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    if open_to_others(os.fstat(fd)):
        sys.exit(f"Error: the install directory {directory} is writable by group or others (chmod go-w it)")
    return fd


def open_state_dir(parent, name, path):
    """Create or reuse one state directory, and check what was actually opened."""
    try:
        os.mkdir(name, 0o755, dir_fd=parent)
        created = True
    except FileExistsError:
        created = False
    try:
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    except OSError:
        sys.exit(f"Error: {path} is a symlink or not a directory")
    if created:
        os.fchmod(fd, 0o755)
    private_to_us(fd, path)
    return fd


def exists(fd, name):
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def write(fd, name, data, mode):
    handle = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=fd)
    with os.fdopen(handle, "wb") as out:
        out.write(data)
        os.fchmod(out.fileno(), mode)


def keep_previous(fd, name, stage, saved):
    info = exists(fd, name)
    if info is None:
        return None
    if stat.S_ISLNK(info.st_mode):
        os.symlink(os.readlink(name, dir_fd=fd), saved, dir_fd=stage)
    else:
        with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd), "rb") as source:
            write(stage, saved, source.read(), stat.S_IMODE(info.st_mode))
    return saved


def main():
    for number in SIGNALS:
        signal.signal(number, stop)

    # Open every directory first, each one checked as opened, and work only through those handles.
    root = open_install_dir()
    paths, fds = {root: directory}, {"": root}
    parent, parts = root, []
    wanted = [".payloadglass", product]
    if os.path.isdir(os.path.join(unpacked, "private")) or os.path.lexists(
            os.path.join(directory, ".payloadglass", product, "sis")):
        wanted.append("sis")
    for name in wanted:
        parts.append(name)
        path = os.path.join(directory, *parts)
        parent = open_state_dir(parent, name, path)
        fds[name], paths[parent] = parent, path

    # (destination directory fd, name, staged bytes and mode, or None to remove)
    plan = []

    def contents(path, mode=0o755):
        with open(path, "rb") as handle:
            return handle.read(), mode

    for kind, key in (("bin", ""), ("private", "sis")):
        source = os.path.join(unpacked, kind)
        names = sorted(os.listdir(source)) if os.path.isdir(source) else []
        plan += [(fds[key], n, contents(os.path.join(source, n))) for n in names]
        if kind == "private" and key in fds:
            # A bundled component the new release no longer carries must not stay behind.
            plan += [(fds[key], n, None) for n in private_files.split() if n not in names and exists(fds[key], n)]
    plan.append((fds[product], "version", ((version + "\n").encode(), 0o644)))

    for fd, name, _ in plan:
        info = exists(fd, name)
        if info and stat.S_ISDIR(info.st_mode):
            sys.exit(f"Error: {os.path.join(paths[fd], name)} is a directory")

    stages, staged, unrestored = {}, [], []  # stages: destination fd -> (stage name, stage fd)
    try:
        for index, (fd, name, data) in enumerate(plan):
            if fd not in stages:
                stage_name = ".pg-stage-" + os.urandom(8).hex()
                os.mkdir(stage_name, 0o700, dir_fd=fd)
                stages[fd] = (stage_name, os.open(stage_name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd))
            stage = stages[fd][1]
            new = None
            if data:
                new = f"{index}.new"
                write(stage, new, *data)
            staged.append((fd, name, new, keep_previous(fd, name, stage, f"{index}.old")))
        for fd, name, new, old in staged:
            done.append((fd, name, old))
            if new:
                os.replace(new, name, src_dir_fd=stages[fd][1], dst_dir_fd=fd)
            else:
                os.unlink(name, dir_fd=fd)
        ignore_signals()  # installed: nothing after this may report failure
    except BaseException as error:
        ignore_signals()
        for fd, name, old in reversed(done):
            try:
                if old:
                    os.replace(old, name, src_dir_fd=stages[fd][1], dst_dir_fd=fd)
                elif exists(fd, name):
                    os.unlink(name, dir_fd=fd)
            except BaseException as failure:
                unrestored.append(f"Error: could not restore {os.path.join(paths[fd], name)}: {failure}")
        if unrestored:
            print(f"Error: {error}", *unrestored, sep="\n", file=sys.stderr)
            os._exit(3)
        clean(stages)
        print(f"Error: {error}", file=sys.stderr)
        sys.exit(1)
    clean(stages)


def clean(stages):
    """Best effort: a failure to tidy up must not change what is reported."""
    for fd, (stage_name, stage) in stages.items():
        try:
            for name in os.listdir(stage):
                os.unlink(name, dir_fd=stage)
            os.rmdir(stage_name, dir_fd=fd)
        except OSError:
            pass


try:
    main()
except SystemExit:
    raise
except BaseException as error:
    print(f"Error: {error}", file=sys.stderr)
    os._exit(4 if done else 1)
PY
  case "$status" in
    0) ;;
    1) die "installation failed; the previous files were restored" ;;
    *)
      echo "Error: installation failed and was NOT undone (status $status). $dir may hold a mix of old and new files." >&2
      for kept in "$dir"/.pg-stage-* "$state"/.pg-stage-* "$state"/sis/.pg-stage-*; do
        [ ! -d "$kept" ] || echo "Previous files are kept in $kept" >&2
      done
      exit 1
      ;;
  esac

  echo "Installed $product $version ($channel, $platform) to $dir"
  if [ "$product" = estate ] && [ -f "$state/sis/sis" ]; then
    bundled="$(python3 -I -c 'import os, sys; print(os.path.abspath(sys.argv[1]))' "$state/sis/sis")" ||
      bundled="$state/sis/sis"
    echo "Bundled sis is at $bundled; point Estate at it with ESTATE_SIS_BIN=$bundled"
  fi
}

main "$@"
