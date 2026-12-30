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

# Succeeds only for a (digest, source ref) pair recorded as attested.
FAKE_GH = """#!/usr/bin/env python3
import hashlib, os, sys
args = sys.argv[1:]
assert args[:2] == ["attestation", "verify"], args
digest = hashlib.sha256(open(args[2], "rb").read()).hexdigest()
ref = args[args.index("--source-ref") + 1] if "--source-ref" in args else ""
path = os.path.join(os.environ["FIXTURES"], "attested")
attested = open(path).read().splitlines() if os.path.exists(path) else []
ok = any(line == f"{digest} {ref}" or (not ref and line.startswith(digest)) for line in attested)
sys.exit(0 if ok else 1)
"""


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

    def serve(self, url, data):
        from urllib.parse import quote

        (self.fixtures / quote(url, safe="")).write_bytes(data)

    def publish(self, product, version, channel="stable", current=True, attest=True):
        name = f"{product}-v{version}-{PLATFORM}.tar.gz"
        body = f"#!/bin/sh\necho '{product} {version}'\n".encode()
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
            info = tarfile.TarInfo(product)
            info.size, info.mode = len(body), 0o755
            tar.addfile(info, io.BytesIO(body))
        data = buffer.getvalue()
        tag = f"{product}-v{version}"
        url = f"{DOWNLOAD}/{tag}/{name}"
        self.serve(url, data)
        digest = hashlib.sha256(data).hexdigest()
        if attest:
            with open(self.fixtures / "attested", "a") as handle:
                handle.write(f"{digest} refs/tags/{tag}\n")
        manifest = self.manifests.setdefault(
            (product, channel),
            {"schema_version": 1, "product": product, "channel": channel, "current": None, "entries": []},
        )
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

    def install(self, *args, **kwargs):
        return self.run_script(INSTALL, *args, "--dir", str(self.dest), **kwargs)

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
        self.assertRefused(self.install("sis", "stable"), "not bound to this product")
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
        self.assertRefused(self.install("sis", "stable"), "withdrawn: test withdrawal")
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
        for tool in ("sh", "env", "uname", "mktemp", "rm", "cat", "awk", "python3", "sha256sum",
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
