#!/usr/bin/env python3
"""The P99 rule 6 cases, offline. `curl` and `gh` are stubs on PATH."""

import hashlib
import io
import json
import os
import pathlib
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import validate_manifests as validator  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
INSTALL = ROOT / "install/install.sh"
OLD_INSTALL = ROOT / "tests/fixtures/old-sis-install.sh"
SCHEMA = json.loads((ROOT / "schema/channel-manifest.schema.json").read_text())
DOWNLOAD = "https://github.com/payloadglass/release/releases/download"
RAW = "https://raw.githubusercontent.com/payloadglass/release/main/manifests"
API = "https://api.github.com/repos/payloadglass/release/releases"

if platform.system() == "Darwin":
    PLATFORM = "universal-apple-darwin"
elif platform.machine() in ("aarch64", "arm64"):
    PLATFORM = "aarch64-unknown-linux-gnu"
else:
    PLATFORM = "x86_64-unknown-linux-gnu"

FAKE_CURL = """#!/usr/bin/env python3
import os, shutil, sys, urllib.parse
args, out, url = sys.argv[1:], None, None
if args[:3] != ["--proto", "=https", "--tlsv1.2"] and "sis-install" not in " ".join(args):
    sys.exit(2)  # the new installer must pin the protocol; the old one predates that
args = args[3:] if args[:1] == ["--proto"] else args
while args:
    arg = args.pop(0)
    if arg == "-o": out = args.pop(0)
    elif arg == "-H": args.pop(0)
    elif arg.startswith("https://"): url = arg
path = os.path.join(os.environ["FIXTURES"], urllib.parse.quote(url, safe=""))
if not os.path.exists(path): sys.exit(22)
if out: shutil.copyfile(path, out)
else: sys.stdout.write(open(path).read())
"""

# Accepts exactly the command the installer must run (or the old installer's), and succeeds only
# for a (digest, source ref) pair recorded as attested.
FAKE_GH = """#!/usr/bin/env python3
import hashlib, os, sys
args = sys.argv[1:]
new = len(args) == 9 and args[:2] == ["attestation", "verify"] and args[3:8] == [
    "--repo", "payloadglass/release",
    "--signer-workflow", "payloadglass/release/.github/workflows/attest.yml",
    "--source-ref"]
old = len(args) == 5 and args[:2] == ["attestation", "verify"] and args[3:] == ["--repo", "payloadglass/release"]
if not (new or old):
    sys.exit("unexpected gh command")
digest = hashlib.sha256(open(args[2], "rb").read()).hexdigest()
path = os.path.join(os.environ["FIXTURES"], "attested")
attested = open(path).read().splitlines() if os.path.exists(path) else []
ok = any(line == f"{digest} {args[8]}" if new else line.startswith(digest) for line in attested)
sys.exit(0 if ok else 1)
"""

BINARIES = {"sis": ("sis", "sis-cdr-worker"), "estate": ("estate",)}


def script(name, version):
    return f"#!/bin/sh\necho '{name} {version}'\n".encode()


def tarball(members):
    """members: [(name, bytes) or a ready TarInfo]."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for member in members:
            if isinstance(member, tarfile.TarInfo):
                tar.addfile(member)
                continue
            info = tarfile.TarInfo(member[0])
            info.size, info.mode = len(member[1]), 0o755
            tar.addfile(info, io.BytesIO(member[1]))
    return buffer.getvalue()


class Case(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = pathlib.Path(temp.name)
        self.fixtures, self.bin, self.dest = (self.tmp / n for n in ("fixtures", "bin", "dest"))
        self.fixtures.mkdir()
        self.bin.mkdir()
        for name, body in (("curl", FAKE_CURL), ("gh", FAKE_GH)):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        self.manifests = {}
        for product in validator.PRODUCTS:
            for channel in validator.CHANNELS:
                self.manifests[(product, channel)] = {
                    "schema_version": 1, "product": product, "channel": channel, "current": None, "entries": []
                }
                self.save(product, channel)

    def serve(self, url, data):
        from urllib.parse import quote

        (self.fixtures / quote(url, safe="")).write_bytes(data)

    def publish(self, product, version, channel="stable", current=True, attest=True, members=None):
        name = f"{product}-v{version}-{PLATFORM}.tar.gz"
        if members is None:
            members = [(binary, script(binary, version)) for binary in BINARIES[product]]
        data = tarball(members)
        tag = f"{product}-v{version}"
        url = f"{DOWNLOAD}/{tag}/{name}"
        self.serve(url, data)
        digest = hashlib.sha256(data).hexdigest()
        if attest:
            with open(self.fixtures / "attested", "a") as handle:
                handle.write(f"{digest} refs/tags/{tag}\n")
        manifest = self.manifests[(product, channel)]
        entry = {
            "product": product,
            "channel": channel,
            "version": version,
            "platform": PLATFORM,
            "asset_name": name,
            "url": url,
            "sha256": digest,
            "attestation": {
                "repo": "payloadglass/release",
                "signer_workflow": "payloadglass/release/.github/workflows/attest.yml",
                "source_ref": f"refs/tags/{tag}",
            },
            "status": "active",
        }
        manifest["entries"].append(entry)
        if current:
            manifest["current"] = version
        self.save(product, channel)
        return entry

    def save(self, product, channel="stable"):
        manifest = self.manifests[(product, channel)]
        self.serve(f"{RAW}/{product}/{channel}.json", json.dumps(manifest).encode())

    def run_script(self, script, *args, path=None, **env):
        environment = {
            "PATH": path or f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(self.tmp),
            "FIXTURES": str(self.fixtures),
            **env,
        }
        return subprocess.run(["sh", str(script), *args], env=environment, capture_output=True, text=True)

    def install(self, *args, dest=None, **kwargs):
        return self.run_script(INSTALL, *args, "--dir", str(dest or self.dest), **kwargs)

    def state(self, product, dest=None):
        return (dest or self.dest) / ".payloadglass" / product

    def inject(self, body):
        """Run every python step of the installer after `body`, which may patch the standard library."""
        wrapper = self.tmp / "inject.py"
        wrapper.write_text(
            "import os, shutil, signal, sys\n" + body +
            "args = sys.argv[1:]\n"
            "args = args[1:] if args[:1] == ['-I'] else args\n"
            "if args[0] == '-c': code, sys.argv = args[1], ['-c'] + args[2:]\n"
            "else: code, sys.argv = sys.stdin.read(), args\n"
            "exec(compile(code, 'installer', 'exec'), {'__name__': '__main__'})\n")
        # The test's own curl and gh stubs keep using the real interpreter.
        for tool in ("curl", "gh"):
            text = (self.bin / tool).read_text()
            (self.bin / tool).write_text(text.replace("/usr/bin/env python3", sys.executable))
        stub = self.bin / "python3"
        stub.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{wrapper}" "$@"\n')
        stub.chmod(0o755)

    def assertInstalls(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def assertRefused(self, result, message):
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(message, result.stderr)

    def installed(self, product):
        path = self.dest / product
        if not path.exists():
            return None
        return subprocess.run([str(path)], capture_output=True, text=True).stdout.strip()


class MixedReleases(Case):
    def test_each_product_resolves_only_through_its_own_manifest(self):
        self.publish("sis", "0.74.0")
        self.publish("estate", "0.1.0")
        self.assertInstalls(self.install("sis", "stable"))
        self.publish("estate", "9.0.0")
        self.assertInstalls(self.install("sis", "stable"))
        self.assertInstalls(self.install("estate", "stable"))
        self.assertEqual(self.installed("sis"), "sis 0.74.0")
        self.assertEqual(self.installed("estate"), "estate 9.0.0")

    def test_publishing_to_evaluation_does_not_promote(self):
        self.publish("sis", "0.74.0")
        self.publish("sis", "0.75.0", channel="evaluation")
        self.assertInstalls(self.install("sis", "stable"))
        self.assertEqual(self.installed("sis"), "sis 0.74.0")
        self.assertRefused(self.install("sis", "stable", "0.75.0"), "no single entry")

    def test_another_products_entry_in_a_manifest_is_refused(self):
        estate = self.publish("estate", "0.1.0")
        self.publish("sis", "0.74.0")
        self.manifests[("sis", "stable")]["entries"] = [dict(estate, version="0.74.0", channel="stable")]
        self.save("sis")
        self.assertRefused(self.install("sis", "stable"), "entry is bound to another product or channel")
        self.assertIsNone(self.installed("sis"))


class Downgrade(Case):
    def test_downgrade_needs_an_explicit_flag(self):
        self.publish("sis", "0.74.0")
        self.publish("sis", "0.75.0")
        self.assertInstalls(self.install("sis", "stable"))
        self.manifests[("sis", "stable")]["current"] = "0.74.0"  # rollback
        self.save("sis")
        self.assertRefused(self.install("sis", "stable"), "older than the installed")
        self.assertRefused(self.install("sis", "stable", "0.74.0"), "older than the installed")
        self.assertEqual(self.installed("sis"), "sis 0.75.0")
        self.assertInstalls(self.install("sis", "stable", "--allow-downgrade"))
        self.assertEqual(self.installed("sis"), "sis 0.74.0")

    def test_a_binary_installed_by_other_means_is_not_downgraded(self):
        self.publish("sis", "0.74.0")
        self.dest.mkdir()
        (self.dest / "sis").write_text("#!/bin/sh\necho 'sis 0.80.0'\n")
        (self.dest / "sis").chmod(0o755)
        self.assertRefused(self.install("sis", "stable"), "older than the installed 0.80.0")

    def test_a_prerelease_is_older_than_its_release(self):
        self.publish("sis", "0.75.0")
        self.publish("sis", "0.75.0-rc.1", current=False)
        self.assertInstalls(self.install("sis", "stable"))
        self.assertRefused(self.install("sis", "stable", "0.75.0-rc.1"), "older than the installed")


class Refusals(Case):
    def test_withdrawn_version(self):
        entry = self.publish("sis", "0.74.0")
        entry.update(status="withdrawn", withdrawn_reason="test withdrawal")
        self.save("sis")
        self.assertRefused(self.install("sis", "stable"), "is withdrawn in stable: test withdrawal")
        self.assertRefused(self.install("sis", "stable", "0.74.0"), "withdrawn")
        self.assertIsNone(self.installed("sis"))

    def test_tampered_digest(self):
        entry = self.publish("sis", "0.74.0")
        self.serve(entry["url"], b"tampered")
        self.assertRefused(self.install("sis", "stable"), "sha256 mismatch")
        self.assertIsNone(self.installed("sis"))

    def test_missing_attestation(self):
        self.publish("sis", "0.74.0", attest=False)
        self.assertRefused(self.install("sis", "stable"), "attestation verification failed")
        self.assertIsNone(self.installed("sis"))

    def test_attestation_from_another_tag(self):
        entry = self.publish("sis", "0.74.0", attest=False)
        (self.fixtures / "attested").write_text(f"{entry['sha256']} refs/tags/estate-v0.74.0\n")
        self.assertRefused(self.install("sis", "stable"), "attestation verification failed")

    def test_skipping_the_attestation_is_explicit_and_loud(self):
        self.publish("sis", "0.74.0", attest=False)
        result = self.install("sis", "stable", "--insecure-skip-attestation-check")
        self.assertInstalls(result)
        self.assertIn("NOT verified", result.stderr)

    def test_without_gh(self):
        self.publish("sis", "0.74.0")
        tools = self.tmp / "tools"
        tools.mkdir()
        for tool in ("sh", "env", "uname", "mktemp", "rm", "cat", "awk", "sed", "python3", "sha256sum",
                     "shasum", "perl", "mkdir", "dirname", "cp", "mv"):
            found = shutil.which(tool)
            if found:
                os.symlink(os.path.realpath(found) if tool == "python3" else found, tools / tool)
        shutil.copy(self.bin / "curl", tools / "curl")
        self.assertRefused(self.install("sis", "stable", path=str(tools)), "GitHub CLI (gh) is required")
        self.assertIsNone(self.installed("sis"))

    def test_an_empty_channel(self):
        empty = (ROOT / "manifests/sis/stable.json").read_bytes()
        self.serve(f"{RAW}/sis/stable.json", empty)
        self.assertRefused(self.install("sis", "stable"), "no current version")


class OldInstallerAgainstNewHome(Case):
    """The sis installer published in payloadglass/sis-release, pointed at this repository."""

    def release(self, sums_name):
        tag = "sis-v0.74.0"
        name = f"sis-v0.74.0-{PLATFORM}.tar.gz"
        entry = self.publish("sis", "0.74.0")
        data = next(p for p in self.fixtures.iterdir() if p.name.endswith(name)).read_bytes()
        # The old installer extracts `sis` from a sis-v<version>-<target> archive.
        self.serve(f"{DOWNLOAD}/{tag}/{name}", data)
        self.serve(f"{DOWNLOAD}/{tag}/{sums_name}", f"{entry['sha256']}  {name}\n".encode())
        release = {
            "tag_name": tag,
            "name": tag,
            "assets": [
                {"name": n, "browser_download_url": f"{DOWNLOAD}/{tag}/{n}"} for n in (name, sums_name)
            ],
        }
        self.serve(f"{API}/latest", json.dumps(release).encode())
        self.serve(f"{API}?per_page=20", json.dumps([release]).encode())
        with open(self.fixtures / "attested", "a") as handle:
            handle.write(f"{entry['sha256']} \n")

    def old(self, *args, **env):
        return self.run_script(
            OLD_INSTALL, *args, SIS_GITHUB_REPO="payloadglass/release", SIS_INSTALL_DIR=str(self.dest), **env
        )

    def test_it_installs_nothing(self):
        self.release("SHA256SUMS.sis")
        for args, env in (
            ((), {}),
            ((), {"SIS_INSTALL_PRERELEASE": "1"}),
            ((), {"SIS_SKIP_ATTESTATION": "1"}),
            (("--version", "0.74.0"), {}),
        ):
            with self.subTest(args=args, env=env):
                self.assertNotEqual(self.old(*args, **env).returncode, 0)
                self.assertIsNone(self.installed("sis"))

    def test_control_the_checksum_file_name_is_what_stops_it(self):
        self.release("SHA256SUMS")
        self.assertInstalls(self.old())


class Estate(Case):
    def bundle(self, version="0.1.0", bundled="0.74.0", declare=True, ship=True, digest=None, says=None):
        sis = script("sis", says or bundled)
        members = [("estate", script("estate", version)), (".payloadglass-sis.version", b"0.0.1\n"),
                   ("LICENSE", b"licence\n")]
        if ship:
            members.append(("sis", sis))
        entry = self.publish("estate", version, members=members)
        if declare:
            entry["bundles"] = [
                {"product": "sis", "version": bundled, "sha256": digest or hashlib.sha256(sis).hexdigest()}]
            self.save("estate")
        return entry

    def released_sis(self, version="0.74.0"):
        return self.publish("sis", version, channel="preview")

    def refused(self, message):
        self.assertRefused(self.install("estate", "stable"), message)
        self.assertFalse((self.dest / "estate").exists())


class Allowlist(Estate):
    def test_estate_cannot_overwrite_an_installed_sis(self):
        self.publish("sis", "0.75.0")
        self.assertInstalls(self.install("sis", "stable"))
        self.released_sis()
        self.bundle()
        result = self.install("estate", "stable")
        self.assertInstalls(result)
        self.assertEqual(self.installed("sis"), "sis 0.75.0")
        self.assertEqual(sorted(p.name for p in self.dest.iterdir()),
                         [".payloadglass", "estate", "sis", "sis-cdr-worker"])
        bundled = self.state("estate") / "sis/sis"
        self.assertIn(f"ESTATE_SIS_BIN={bundled}", result.stdout)
        self.assertEqual(subprocess.run([str(bundled)], capture_output=True, text=True).stdout, "sis 0.74.0\n")
        self.assertEqual((self.state("sis") / "version").read_text(), "0.75.0\n")
        self.assertEqual((self.state("estate") / "version").read_text(), "0.1.0\n")

    def test_a_bundled_sis_that_is_no_longer_shipped_is_removed(self):
        self.released_sis()
        self.bundle()
        self.assertInstalls(self.install("estate", "stable"))
        self.publish("estate", "0.2.0")
        self.assertInstalls(self.install("estate", "stable"))
        self.assertFalse((self.state("estate") / "sis/sis").exists())

    def test_a_nested_executable_is_not_the_root_one(self):
        self.publish("sis", "0.74.0", members=[
            ("sub/sis", script("sis", "0.74.0")), ("sis-cdr-worker", script("sis-cdr-worker", "0.74.0"))])
        self.assertRefused(self.install("sis", "stable"), "archive has no sis at its root")
        self.assertFalse(self.dest.exists())

    def test_every_declared_executable_is_required(self):
        self.publish("sis", "0.74.0", members=[("sis", script("sis", "0.74.0"))])
        self.assertRefused(self.install("sis", "stable"), "archive has no sis-cdr-worker at its root")
        self.assertFalse(self.dest.exists())


class Bundles(Estate):
    def test_a_declared_bundle_of_a_released_sis_installs(self):
        self.released_sis()
        self.bundle()
        self.assertInstalls(self.install("estate", "stable"))

    def test_wrong_digest(self):
        self.released_sis()
        self.bundle(digest="0" * 64)
        self.refused("sha256 mismatch for the bundled sis")

    def test_wrong_version_output(self):
        self.released_sis()
        self.bundle(says="0.73.0")
        self.refused('sis --version in the archive does not print "sis 0.74.0"')

    def test_sis_version_that_was_never_released(self):
        self.bundle()
        self.refused("is not in any sis manifest")

    def test_sis_version_withdrawn_in_any_channel(self):
        self.publish("sis", "0.74.0")
        self.released_sis().update(status="withdrawn", withdrawn_reason="x")
        self.save("sis", "preview")
        self.bundle()
        self.refused("the bundled sis 0.74.0 is withdrawn in sis preview")

    def test_undeclared_bundle(self):
        self.released_sis()
        self.bundle(declare=False)
        self.refused("the manifest entry does not declare it")

    def test_declared_bundle_that_is_missing(self):
        self.released_sis()
        self.bundle(ship=False)
        self.refused("declares a bundled sis but the archive has none")

    def test_a_sis_manifest_that_cannot_be_fetched(self):
        self.released_sis()
        self.bundle()
        next(p for p in self.fixtures.iterdir() if p.name.endswith("sis%2Fevaluation.json")).unlink()
        self.refused("could not fetch the sis evaluation manifest")

    def test_a_sis_manifest_with_another_products_header(self):
        self.released_sis()
        self.bundle()
        self.manifests[("sis", "stable")]["product"] = "estate"
        self.save("sis")
        self.refused("the sis stable manifest header names another product or channel")

    def test_estate_without_a_bundle_does_not_need_the_sis_manifests(self):
        self.publish("estate", "0.1.0")
        for path in list(self.fixtures.iterdir()):
            if "%2Fsis%2F" in path.name:
                path.unlink()
        self.assertInstalls(self.install("estate", "stable"))

    def test_the_validator(self):
        self.released_sis()
        entry = self.bundle()
        products = lambda: {p: {c: self.manifests[(p, c)] for c in validator.CHANNELS} for p in validator.PRODUCTS}
        self.assertEqual(validator.check(self.manifests[("estate", "stable")], "estate", "stable", SCHEMA), [])
        self.assertEqual(validator.bundle_errors(products()), [])
        entry["bundles"][0]["version"] = "0.99.0"
        self.assertIn("which no sis manifest lists", " ".join(validator.bundle_errors(products())))
        sis = self.manifests[("sis", "preview")]["entries"][0]
        sis["bundles"] = entry["bundles"]
        self.assertTrue(validator.check(self.manifests[("sis", "preview")], "sis", "preview", SCHEMA))

    def test_the_validator_command_and_history_cover_bundles(self):
        entry = self.bundle()
        old = json.loads(json.dumps(self.manifests[("estate", "stable")]))
        new = json.loads(json.dumps(old))
        del new["entries"][0]["bundles"]
        self.assertTrue(validator.history_errors(old, new))
        other = dict(entry, channel="preview")
        del other["bundles"]
        self.assertIn("bind different bytes", " ".join(validator.cross_channel_errors(
            {"stable": old, "preview": dict(old, entries=[other])})))
        copy = self.tmp / "repo"
        shutil.copytree(ROOT, copy, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        (copy / "manifests/estate/stable.json").write_text(json.dumps(old))
        result = subprocess.run(
            [sys.executable, str(copy / "tests/validate_manifests.py")], capture_output=True, text=True)
        self.assertIn("which no sis manifest lists", result.stderr)

    def test_channels_that_disagree_about_the_bundle(self):
        self.released_sis()
        entry = self.bundle()
        other = dict(entry, channel="preview")
        del other["bundles"]
        self.manifests[("estate", "preview")]["entries"] = [other]
        self.save("estate", "preview")
        self.refused("channels disagree about the bytes")


class HostileArchives(Case):
    def refused(self, extra, message):
        good = [(b, script(b, "0.74.0")) for b in BINARIES["sis"]]
        self.publish("sis", "0.74.0", members=good + [extra])
        self.assertRefused(self.install("sis", "stable"), message)
        self.assertFalse(self.dest.exists())

    def special(self, kind, link=""):
        info = tarfile.TarInfo("extra")
        info.type, info.linkname = kind, link
        return info

    def test_parent_traversal(self):
        self.refused(("../x", b"x"), "parent traversal in archive")

    def test_absolute_path(self):
        self.refused(("/tmp/x", b"x"), "absolute path in archive")

    def test_symlink(self):
        self.refused(self.special(tarfile.SYMTYPE, "/etc/passwd"), "link or special file")

    def test_hardlink(self):
        self.refused(self.special(tarfile.LNKTYPE, "sis"), "link or special file")

    def test_character_device(self):
        self.refused(self.special(tarfile.CHRTYPE), "link or special file")

    def test_fifo(self):
        self.refused(self.special(tarfile.FIFOTYPE), "link or special file")

    def test_two_members_for_one_executable(self):
        self.refused(("sis", script("sis", "0.74.0")), "two files in the archive claim to be sis")


class Bindings(Case):
    def broken(self, message, **changes):
        entry = self.publish("sis", "0.74.0")
        entry.update(changes)
        self.save("sis")
        self.assertRefused(self.install("sis", "stable"), message)
        self.assertFalse(self.dest.exists())

    def test_url_under_another_products_tag(self):
        self.broken("entry url is not the release asset",
                    url=f"{DOWNLOAD}/estate-v0.74.0/sis-v0.74.0-{PLATFORM}.tar.gz")

    def test_asset_name_that_escapes(self):
        self.broken("unusable asset name", asset_name="../x.tar.gz", url=f"{DOWNLOAD}/sis-v0.74.0/../x.tar.gz")

    def test_entry_of_another_channel(self):
        self.broken("entry is bound to another product or channel", channel="preview")

    def test_attestation_reference_to_another_repository(self):
        self.broken("no attestation reference bound", attestation={
            "repo": "someone/else", "signer_workflow": "x", "source_ref": "refs/tags/sis-v0.74.0"})

    def test_manifest_header_of_another_product(self):
        self.publish("sis", "0.74.0")
        self.manifests[("sis", "preview")]["product"] = "estate"
        self.save("sis", "preview")
        self.assertRefused(self.install("sis", "stable"), "manifest header names another product or channel")


class CrossChannel(Case):
    def both(self):
        self.publish("sis", "0.74.0")
        other = self.publish("sis", "0.74.0", channel="preview")
        return other

    def errors(self):
        return validator.cross_channel_errors(
            {c: self.manifests[("sis", c)] for c in validator.CHANNELS})

    def test_withdrawn_in_another_channel(self):
        other = self.both()
        self.assertEqual(self.errors(), [])
        other.update(status="withdrawn", withdrawn_reason="bad build")
        self.save("sis", "preview")
        self.assertRefused(self.install("sis", "stable"), "is withdrawn in preview: bad build")
        self.assertFalse(self.dest.exists())
        self.assertIn("withdrawn in preview but active in stable", " ".join(self.errors()))

    def test_another_channel_binds_other_bytes(self):
        other = self.both()
        other["sha256"] = "0" * 64
        self.save("sis", "preview")
        self.assertRefused(self.install("sis", "stable"), "channels disagree about the bytes")
        self.assertIn("bind different bytes", " ".join(self.errors()))

    def test_the_validator_command_applies_the_cross_channel_rules(self):
        other = self.both()
        other["sha256"] = "0" * 64
        copy = self.tmp / "repo"
        shutil.copytree(ROOT, copy, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        for channel in ("stable", "preview"):
            path = copy / f"manifests/sis/{channel}.json"
            path.write_text(json.dumps(self.manifests[("sis", channel)]))
        result = subprocess.run(
            [sys.executable, str(copy / "tests/validate_manifests.py")], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("bind different bytes", result.stderr)


class DigestWithdrawal(Case):
    def alias(self, channel="preview"):
        """The same bytes again as another version, in another channel, withdrawn."""
        entry = self.publish("sis", "0.74.0")
        other = json.loads(json.dumps(entry))
        other.update(channel=channel, version="0.73.0", platform="x86_64-apple-darwin",
                     status="withdrawn", withdrawn_reason="bad bytes")
        self.manifests[("sis", channel)]["entries"].append(other)
        self.save("sis", channel)

    def test_the_installer(self):
        self.alias()
        self.assertRefused(self.install("sis", "stable"), "these bytes were withdrawn in preview")
        self.assertFalse(self.dest.exists())

    def test_the_validator(self):
        self.alias()
        errors = validator.cross_channel_errors({c: self.manifests[("sis", c)] for c in validator.CHANNELS})
        self.assertIn("with a sha256 withdrawn in preview", " ".join(errors))


class Transaction(Case):
    def upgrade(self):
        self.publish("sis", "0.74.0")
        self.assertInstalls(self.install("sis", "stable"))
        self.publish("sis", "0.75.0")

    def assertUntouched(self):
        self.assertEqual(self.installed("sis"), "sis 0.74.0")
        worker = subprocess.run([str(self.dest / "sis-cdr-worker")], capture_output=True, text=True)
        self.assertEqual(worker.stdout, "sis-cdr-worker 0.74.0\n")
        self.assertEqual((self.state("sis") / "version").read_text(), "0.74.0\n")
        self.assertEqual(list(self.tmp.rglob(".pg-stage-*")), [])

    def failing_replace(self, ending, then=""):
        """os.replace fails once on the way into place, for the destination with this ending."""
        self.inject(
            "real, failed = os.replace, []\n"
            "def replace(src, dst):\n"
            f"    if str(dst).endswith({ending!r}) and str(src).endswith('.new') and not failed:\n"
            "        failed.append(1); raise OSError('injected')\n"
            f"    {then or 'pass'}\n"
            "    real(src, dst)\n"
            "os.replace = replace\n")

    def test_a_failure_part_way_restores_every_file(self):
        self.upgrade()
        for ending in ("/sis-cdr-worker", "/version"):
            with self.subTest(failing=ending):
                self.failing_replace(ending)
                result = self.install("sis", "stable")
                self.assertRefused(result, "injected")
                self.assertIn("Nothing was installed.", result.stderr)
                self.assertUntouched()

    def test_a_failed_first_install_leaves_no_new_file(self):
        self.publish("sis", "0.74.0")
        self.failing_replace("/sis-cdr-worker")
        self.assertRefused(self.install("sis", "stable"), "injected")
        self.assertFalse((self.dest / "sis").exists())
        self.assertFalse((self.dest / "sis-cdr-worker").exists())
        self.assertFalse((self.state("sis") / "version").exists())

    def test_a_restore_that_fails_keeps_the_previous_files_and_says_so(self):
        self.upgrade()
        self.failing_replace("/version", then=
            "if str(src).endswith('.old') and str(dst).endswith('/sis-cdr-worker'): raise OSError('stuck')")
        result = self.install("sis", "stable")
        self.assertRefused(result, "could NOT be fully undone")
        self.assertNotIn("Nothing was installed", result.stderr)
        self.assertNotIn("previous files were restored", result.stderr)
        stage = next(self.dest.glob(".pg-stage-*"))
        self.assertIn(f"Previous files are kept in {stage}", result.stderr)
        self.assertIn(b"sis-cdr-worker 0.74.0", b"".join(p.read_bytes() for p in stage.glob("*.old")))
        self.assertEqual(self.installed("sis"), "sis 0.74.0", "the other restores still happen")

    def test_a_signal_mid_install_and_another_during_rollback(self):
        self.upgrade()
        self.inject(
            "real = os.replace\n"
            "def replace(src, dst):\n"
            "    real(src, dst)\n"
            "    os.kill(os.getpid(), signal.SIGTERM)\n"  # after every rename, including restores
            "os.replace = replace\n")
        self.assertRefused(self.install("sis", "stable"), "interrupted by signal 15")
        self.assertUntouched()

    def test_signals_are_already_ignored_when_the_first_one_starts_the_rollback(self):
        # A second signal between the handler raising and the rollback starting would skip the restore.
        self.upgrade()
        self.inject(
            "real, exit_ = os.replace, sys.exit\n"
            "def replace(src, dst):\n"
            "    real(src, dst)\n"
            "    if str(src).endswith('.new'): os.kill(os.getpid(), signal.SIGTERM)\n"
            "def leave(code=0):\n"
            "    if str(code).startswith('interrupted'):\n"
            "        state = [signal.getsignal(n) == signal.SIG_IGN for n in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)]\n"
            "        print('ignored', state, file=sys.stderr)\n"
            "    exit_(code)\n"
            "os.replace, sys.exit = replace, leave\n")
        self.assertRefused(self.install("sis", "stable"), "ignored [True, True, True]")
        self.assertUntouched()

    def test_a_signal_during_cleanup_after_success_is_not_a_failure(self):
        self.upgrade()
        self.inject(
            "real = shutil.rmtree\n"
            "def rmtree(path, **kwargs):\n"
            "    if '.pg-stage-' in str(path):\n"
            "        for pid in (os.getpid(), os.getppid()):\n"
            "            os.kill(pid, signal.SIGTERM); os.kill(pid, signal.SIGINT)\n"
            "    real(path, **kwargs)\n"
            "shutil.rmtree = rmtree\n")
        result = self.install("sis", "stable")
        self.assertInstalls(result)
        self.assertIn("Installed sis 0.75.0", result.stdout)
        self.assertEqual(list(self.tmp.rglob(".pg-stage-*")), [])

    def test_rollback_restores_a_symlink_as_a_symlink(self):
        self.upgrade()
        target = self.tmp / "elsewhere-sis"
        (self.dest / "sis").rename(target)
        (self.dest / "sis").symlink_to(target)
        before = target.read_bytes()
        self.failing_replace("/sis-cdr-worker")
        self.assertRefused(self.install("sis", "stable"), "injected")
        self.assertTrue((self.dest / "sis").is_symlink())
        self.assertEqual(os.readlink(self.dest / "sis"), str(target))
        self.assertEqual(target.read_bytes(), before)

    def test_a_directory_in_the_way_is_refused(self):
        self.upgrade()
        (self.dest / "sis-cdr-worker").unlink()
        (self.dest / "sis-cdr-worker").mkdir()
        self.assertRefused(self.install("sis", "stable"), "is a directory")
        self.assertEqual(self.installed("sis"), "sis 0.74.0")
        self.assertEqual(list((self.dest / "sis-cdr-worker").iterdir()), [])


class State(Case):
    def test_nothing_is_written_outside_the_install_directory(self):
        parent = self.tmp / "parent"
        parent.mkdir()
        (parent / "bin").mkdir()
        parent.chmod(0o555)
        self.addCleanup(parent.chmod, 0o755)
        self.publish("sis", "0.74.0")
        self.assertInstalls(self.install("sis", "stable", dest=parent / "bin"))
        self.assertEqual([p.name for p in parent.iterdir()], ["bin"])

    def test_two_install_directories_sharing_a_parent_are_independent(self):
        self.publish("sis", "0.74.0", current=False)
        self.publish("sis", "0.75.0")
        self.assertInstalls(self.install("sis", "stable", dest=self.tmp / "a"))
        self.assertInstalls(self.install("sis", "stable", "0.74.0", dest=self.tmp / "b"))

    def test_a_stale_record_without_a_binary_is_ignored(self):
        self.publish("sis", "0.74.0", current=False)
        self.publish("sis", "0.75.0")
        self.assertInstalls(self.install("sis", "stable"))
        (self.dest / "sis").unlink()
        self.assertInstalls(self.install("sis", "stable", "0.74.0"))

    def test_the_record_counts_even_if_the_binary_reports_something_older(self):
        for version in ("0.74.0", "0.74.5"):
            self.publish("sis", version, current=False)
        self.publish("sis", "0.75.0")
        self.assertInstalls(self.install("sis", "stable"))
        (self.dest / "sis").write_bytes(script("sis", "0.74.0"))
        self.assertRefused(self.install("sis", "stable", "0.74.5"), "older than the installed 0.75.0")

    def test_a_umask_that_allows_group_writes_does_not_lock_itself_out(self):
        self.publish("sis", "0.74.0")
        previous = os.umask(0o002)
        self.addCleanup(os.umask, previous)
        self.assertInstalls(self.install("sis", "stable"))
        self.assertInstalls(self.install("sis", "stable"))

    def hostile(self, message, prepare):
        self.publish("sis", "0.74.0")
        self.dest.mkdir()
        outside = self.tmp / "outside"
        outside.mkdir()
        prepare(self.dest / ".payloadglass", outside)
        self.assertRefused(self.install("sis", "stable"), message)
        self.assertFalse((self.dest / "sis").exists())
        self.assertEqual(list(outside.iterdir()), [])

    def test_symlinked_state(self):
        self.hostile("is a symlink", lambda state, outside: state.symlink_to(outside))

    def test_symlinked_product_state(self):
        def prepare(state, outside):
            state.mkdir(mode=0o755)
            (state / "sis").symlink_to(outside)

        self.hostile("is a symlink", prepare)

    def test_world_writable_state(self):
        def prepare(state, outside):
            state.mkdir()
            state.chmod(0o757)

        self.hostile("is writable by group or others", prepare)

    def test_group_writable_state(self):
        def prepare(state, outside):
            state.mkdir()
            state.chmod(0o775)

        self.hostile("is writable by group or others", prepare)

    def test_state_that_is_a_file(self):
        self.hostile("is not the expected kind of file", lambda state, outside: state.write_text(""))

    def test_state_of_another_user(self):
        def prepare(state, outside):
            state.mkdir(mode=0o755)
            self.inject("os.geteuid = lambda: 4242\n")

        self.hostile("is owned by another user", prepare)


class TemporaryDirectory(Case):
    def test_a_binary_that_cannot_be_executed_is_not_called_the_wrong_version(self):
        for body in (b"#!/nonexistent/interpreter\n", b"#!/bin/sh\nexit 126\n"):
            with self.subTest(body=body):
                self.manifests[("sis", "stable")]["entries"] = []
                self.publish("sis", "0.74.0", members=[("sis", body), ("sis-cdr-worker", body)])
                result = self.install("sis", "stable")
                self.assertRefused(result, "could not execute the downloaded sis")
                self.assertIn("set TMPDIR", result.stderr)
                self.assertNotIn("does not print", result.stderr)

    def test_tmpdir_is_honoured(self):
        self.publish("sis", "0.74.0")
        result = self.install("sis", "stable", TMPDIR=str(self.tmp / "missing"))
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.dest.exists())


class VersionContract(Case):
    def test_the_new_binary_must_report_the_manifest_version(self):
        for output in ("sis 0.73.0", "sis 0.74.0 (abc123)", "0.74.0", "SIS 0.74.0"):
            with self.subTest(output=output):
                self.manifests[("sis", "stable")]["entries"] = []
                self.publish("sis", "0.74.0", members=[
                    ("sis", f"#!/bin/sh\necho '{output}'\n".encode()),
                    ("sis-cdr-worker", script("sis-cdr-worker", "0.74.0"))])
                self.assertRefused(self.install("sis", "stable"), "does not print")
                self.assertFalse(self.dest.exists())

    def test_an_installed_binary_that_breaks_the_contract_is_not_replaced(self):
        self.publish("sis", "0.74.0")
        self.dest.mkdir()
        (self.dest / "sis").write_text("#!/bin/sh\necho 'sis 0.1.0'\nexit 2\n")
        (self.dest / "sis").chmod(0o755)
        self.assertRefused(self.install("sis", "stable"), "cannot tell which sis version")


WINDOWS = "x86_64-pc-windows-msvc"


class Platforms(unittest.TestCase):
    def test_every_schema_platform_has_a_documented_install_path(self):
        selected = set()
        for line in INSTALL.read_text().splitlines():
            if line.strip().endswith(";;") and 'platform="' in line:
                selected.update(line.split('platform="')[1].split('"')[0].split())
        documented = {}
        for line in (ROOT / "README.md").read_text().splitlines():
            cells = [c.strip() for c in line.strip("|").split("|")]
            if line.startswith("| `") and len(cells) == 3:
                documented[cells[0].strip("`")] = cells[2]
        self.assertEqual(set(SCHEMA["$defs"]["entry"]["properties"]["platform"]["enum"]), set(documented))
        self.assertEqual(selected, {p for p, path in documented.items() if path == "`install.sh`"})
        self.assertEqual({WINDOWS}, set(documented) - selected)


class Windows(Case):
    def add_windows_entry(self, version="0.74.0"):
        linux = self.publish("sis", version)
        name = f"sis-v{version}-{WINDOWS}.zip"
        entry = dict(linux, platform=WINDOWS, asset_name=name,
                     url=f"{DOWNLOAD}/sis-v{version}/{name}", sha256="1" * 64)
        # First, so that an installer that took any entry for the version would take this one.
        self.manifests[("sis", "stable")]["entries"].insert(0, entry)
        self.save("sis")
        return entry

    def test_a_manifest_with_a_windows_entry_validates(self):
        self.add_windows_entry()
        self.assertEqual(
            validator.check(self.manifests[("sis", "stable")], "sis", "stable", SCHEMA), [])

    def test_install_sh_ignores_it(self):
        self.add_windows_entry()
        self.assertInstalls(self.install("sis", "stable"))
        self.assertEqual(self.installed("sis"), "sis 0.74.0")

    def test_install_sh_refuses_to_run_on_windows(self):
        self.add_windows_entry()
        for system in ("MINGW64_NT-10.0-19045", "MSYS_NT-10.0", "CYGWIN_NT-10.0"):
            with self.subTest(system=system):
                uname = self.bin / "uname"
                uname.write_text(f"#!/bin/sh\n[ \"$1\" = -s ] && echo {system} || echo x86_64\n")
                uname.chmod(0o755)
                result = self.install("sis", "stable")
                self.assertRefused(result, "does not support Windows")
                self.assertIn("payloadglass/release#verify-by-hand", result.stderr)
                self.assertFalse(self.dest.exists())


class ReleaseAssets(Case):
    def check(self, name, tag="sis-v0.74.0"):
        assets = self.tmp / "assets"
        shutil.rmtree(assets, ignore_errors=True)
        assets.mkdir()
        (assets / f"sis-v0.74.0-{PLATFORM}.tar.gz").write_bytes(b"x")
        (assets / name).write_bytes(b"x")
        return subprocess.run(
            ["bash", str(ROOT / ".github/check-assets.sh"), tag, str(assets)], capture_output=True, text=True)

    def test_names_a_released_sis_client_would_match(self):
        for name in ("SHA256SUMS", "sha256sums", "Sha256Sums", "SHA256SUMS.txt", "sis-v0.74.0-checksums.txt",
                     "CHECKSUMS.TXT", "x.tar.gz.sha256", "release.sha256.sums", ".sha256sums.txt"):
            with self.subTest(name=name):
                self.assertNotEqual(self.check(name).returncode, 0)

    def test_allowed_names(self):
        for name, tag in (("SHA256SUMS.sis", "sis-v0.74.0"), ("SHA256SUMS.estate", "estate-v0.1.0"),
                          ("notices.txt", "sis-v0.74.0")):
            with self.subTest(name=name):
                self.assertInstalls(self.check(name, tag))

    def test_tag_without_a_product(self):
        self.assertNotEqual(self.check("SHA256SUMS.sis", "v0.74.0").returncode, 0)

    def test_attest_runs_the_check_before_attesting(self):
        workflow = (ROOT / ".github/workflows/attest.yml").read_text()
        self.assertLess(workflow.index(".github/check-assets.sh"), workflow.index("attest-build-provenance@"))


class HistoryBase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = temp.name
        self.git("init", "-q", "-b", "main")
        self.first = self.commit("one")
        self.second = self.commit("two")
        self.git("update-ref", "refs/remotes/origin/main", self.second)

    def git(self, *args):
        config = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
        return subprocess.run(["git", "-C", self.repo, *config, *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, message):
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def base(self, previous, ref="refs/heads/main", event="push"):
        return subprocess.run(["bash", str(ROOT / "tests/history_base.sh"), event, previous, ref],
                              cwd=self.repo, capture_output=True, text=True)

    def test_an_ancestor_is_used(self):
        self.assertEqual(self.base(self.first).stdout.strip(), self.first)

    def test_unknown_missing_or_zero_on_main_fails(self):
        for previous in ("1" * 40, "", "0" * 40):
            with self.subTest(previous=previous):
                self.assertNotEqual(self.base(previous).returncode, 0)

    def test_a_force_push_fails(self):
        self.git("reset", "-q", "--hard", self.first)
        self.commit("rewritten")
        self.assertNotEqual(self.base(self.second).returncode, 0)

    def test_another_ref_falls_back_to_where_it_left_main(self):
        self.git("checkout", "-q", "-b", "x")
        old = self.commit("work")
        self.git("reset", "-q", "--hard", self.second)
        self.commit("rewritten")
        for previous in (old, "1" * 40, ""):
            with self.subTest(previous=previous):
                self.assertEqual(self.base(previous, "refs/heads/x").stdout.strip(), self.second)

    def test_the_workflow_compares_the_manifests_with_that_commit(self):
        workflow = (ROOT / ".github/workflows/validate.yml").read_text()
        block = workflow.split("- name: Validate manifests", 1)[1].split("run: |\n", 1)[1]
        script_text = textwrap.dedent(block.split("      - name:", 1)[0])
        copy = self.tmp_copy()
        entry = {
            "product": "sis", "channel": "stable", "version": "0.74.0", "platform": WINDOWS,
            "asset_name": "a.zip", "url": f"{DOWNLOAD}/sis-v0.74.0/a.zip", "sha256": "1" * 64,
            "attestation": {"repo": "payloadglass/release",
                            "signer_workflow": "payloadglass/release/.github/workflows/attest.yml",
                            "source_ref": "refs/tags/sis-v0.74.0"},
            "status": "active"}
        path = copy / "manifests/sis/stable.json"
        empty = path.read_text()

        def run(*args):
            return subprocess.run(args, cwd=copy, check=True, capture_output=True, text=True).stdout.strip()

        def commit(text):
            path.write_text(text)
            run("git", "add", "-A")
            run("git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
                "commit", "-q", "--allow-empty", "-m", "x")
            return run("git", "rev-parse", "HEAD")

        run("git", "init", "-q", "-b", "main")
        listed = commit(json.dumps(dict(json.loads(empty), entries=[entry])))
        commit(empty)
        result = subprocess.run(
            ["bash", "-c", script_text], cwd=copy, capture_output=True, text=True,
            env=dict(os.environ, EVENT="push", PREVIOUS=listed, GITHUB_REF="refs/heads/main"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("entry removed", result.stderr)

    def tmp_copy(self):
        copy = pathlib.Path(self.repo) / "copy"
        shutil.copytree(ROOT, copy, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        return copy

    def test_a_new_branch_compares_with_main(self):
        self.commit("work")
        self.assertEqual(self.base("0" * 40, "refs/heads/x").stdout.strip(), self.second)

    def test_the_validator_refuses_an_unknown_base(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "tests/validate_manifests.py"), "--base", "1" * 40],
            capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("is not a known commit", result.stderr)


class Manifests(Case):
    def errors(self, product="sis", channel="stable"):
        return validator.check(self.manifests[(product, channel)], product, channel, SCHEMA)

    def test_repository_manifests_are_valid(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "tests/validate_manifests.py")], capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_binding_violations_are_rejected(self):
        entry = self.publish("sis", "0.74.0")
        self.assertEqual(self.errors(), [])
        for field, value in (("product", "estate"), ("url", f"{DOWNLOAD}/estate-v0.74.0/x.tar.gz")):
            original = entry[field]
            entry[field] = value
            self.assertTrue(self.errors(), field)
            entry[field] = original
        entry.update(status="withdrawn", withdrawn_reason="x")
        self.assertTrue(self.errors(), "current points at a withdrawn version")

    def test_history_is_permanent(self):
        entry = self.publish("sis", "0.74.0")
        old = json.loads(json.dumps(self.manifests[("sis", "stable")]))
        new = json.loads(json.dumps(old))
        new["entries"][0].update(status="withdrawn", withdrawn_reason="x")
        self.assertEqual(validator.history_errors(old, new), [])
        self.assertTrue(validator.history_errors(new, old), "reactivation")
        self.assertTrue(validator.history_errors(old, dict(old, entries=[])), "removal")
        self.assertTrue(
            validator.history_errors(old, dict(old, entries=[dict(entry, sha256="0" * 64)])), "rewrite"
        )


if __name__ == "__main__":
    unittest.main()
