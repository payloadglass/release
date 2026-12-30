#!/usr/bin/env python3
"""Validate every channel manifest: the JSON Schema, then the rules a schema cannot express.

--base <git-ref> also checks that no entry present at that ref was removed or rewritten.
"""

import argparse
import json
import pathlib
import subprocess
import sys

import jsonschema

ROOT = pathlib.Path(__file__).resolve().parent.parent
PRODUCTS = ("sis", "estate")
CHANNELS = ("stable", "preview", "evaluation")
DOWNLOAD = "https://github.com/payloadglass/release/releases/download"


def check(manifest, product, channel, schema):
    errors = [e.message for e in jsonschema.Draft202012Validator(schema).iter_errors(manifest)]
    if errors:
        return errors
    if (manifest["product"], manifest["channel"]) != (product, channel):
        errors.append("product/channel do not match the file path")
    seen = set()
    for entry in manifest["entries"]:
        label = f"{entry['version']} {entry['platform']}"
        tag = f"{product}-v{entry['version']}"
        if (entry["product"], entry["channel"]) != (product, channel):
            errors.append(f"{label}: entry is bound to another product or channel")
        if entry["url"] != f"{DOWNLOAD}/{tag}/{entry['asset_name']}":
            errors.append(f"{label}: url must be the asset under tag {tag}")
        if entry["attestation"]["source_ref"] != f"refs/tags/{tag}":
            errors.append(f"{label}: attestation source_ref must be refs/tags/{tag}")
        key = (entry["version"], entry["platform"])
        if key in seen:
            errors.append(f"{label}: duplicate entry")
        seen.add(key)
    current = manifest["current"]
    if current is not None and not any(
        e["version"] == current and e["status"] == "active" for e in manifest["entries"]
    ):
        errors.append(f"current {current} has no active entry")
    return errors


def cross_channel_errors(manifests):
    """One product's channels must agree on the bytes and on withdrawal. manifests: {channel: manifest}."""
    errors, first, withdrawn, digests = [], {}, {}, {}
    for channel, manifest in sorted(manifests.items()):
        for entry in manifest["entries"]:
            key = (entry["version"], entry["platform"])
            seen_in, seen = first.setdefault(key, (channel, entry))
            bound = ("asset_name", "sha256", "bundles")
            if any(seen.get(k) != entry.get(k) for k in bound):
                errors.append(f"{key[0]} {key[1]}: {channel} and {seen_in} bind different bytes")
            if entry["status"] == "withdrawn":
                withdrawn.setdefault(key, channel)
                digests.setdefault(entry["sha256"], channel)
    for channel, manifest in sorted(manifests.items()):
        for entry in manifest["entries"]:
            key = (entry["version"], entry["platform"])
            if entry["status"] == "active" and key in withdrawn:
                errors.append(f"{key[0]} {key[1]}: withdrawn in {withdrawn[key]} but active in {channel}")
            elif entry["status"] == "active" and entry["sha256"] in digests:
                errors.append(
                    f"{key[0]} {key[1]}: active in {channel} with a sha256 withdrawn in {digests[entry['sha256']]}"
                )
    return errors


def bundle_errors(products):
    """A bundle must name a release its product lists for that platform, and an active one a release
    that is not withdrawn. products: {product: {channel: manifest}}."""
    errors = []
    for product, manifests in sorted(products.items()):
        for channel, manifest in sorted(manifests.items()):
            for entry in manifest["entries"]:
                for bundle in entry.get("bundles", []):
                    label = f"manifests/{product}/{channel}.json: {entry['version']} {entry['platform']}"
                    what = f"{bundle['product']} {bundle['version']}"
                    # The universal macOS build serves both architectures.
                    platforms = [entry["platform"]]
                    if entry["platform"].endswith("-apple-darwin"):
                        platforms.append("universal-apple-darwin")
                    all_entries = [
                        e for m in products.get(bundle["product"], {}).values() for e in m["entries"]
                    ]
                    listed = [
                        e for e in all_entries
                        if e["version"] == bundle["version"] and e["platform"] in platforms
                    ]
                    if not listed:
                        errors.append(f"{label}: no {bundle['product']} manifest lists {what} for this platform")
                        continue
                    withdrawn = {e["sha256"] for e in all_entries if e["status"] != "active"}
                    if entry["status"] == "active" and any(
                        e["status"] != "active" or e["sha256"] in withdrawn for e in listed
                    ):
                        errors.append(f"{label}: active, but bundles {what} which is withdrawn")
    return errors


def history_errors(old, new):
    """Entries are permanent: only active -> withdrawn may change (P99 rule 4)."""
    by_key = {(e["version"], e["platform"]): e for e in new["entries"]}
    errors = []
    for entry in old["entries"]:
        label = f"{entry['version']} {entry['platform']}"
        now = by_key.get((entry["version"], entry["platform"]))
        if now is None:
            errors.append(f"{label}: entry removed; mark it withdrawn instead")
            continue
        fixed = ("product", "channel", "asset_name", "url", "sha256", "attestation")
        if any(now[k] != entry[k] for k in fixed) or now.get("bundles") != entry.get("bundles"):
            errors.append(f"{label}: a published entry was rewritten")
        if entry["status"] == "withdrawn" and now["status"] != "withdrawn":
            errors.append(f"{label}: a withdrawn entry cannot be reactivated")
    return errors


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base")
    args = parser.parse_args()
    schema = json.loads((ROOT / "schema/channel-manifest.schema.json").read_text())
    jsonschema.Draft202012Validator.check_schema(schema)
    expected = {f"manifests/{p}/{c}.json" for p in PRODUCTS for c in CHANNELS}
    found = {p.relative_to(ROOT).as_posix() for p in (ROOT / "manifests").rglob("*") if p.is_file()}
    failures = [f"{p}: missing or unexpected manifest file" for p in sorted(expected ^ found)]
    if args.base:
        resolved = subprocess.run(
            ["git", "-C", str(ROOT), "cat-file", "-e", f"{args.base}^{{commit}}"], capture_output=True
        )
        if resolved.returncode != 0:
            failures.append(f"history: base {args.base} is not a known commit")
    valid = {}
    for path in sorted(expected & found):
        _, product, filename = path.split("/")
        channel = filename[: -len(".json")]
        manifest = json.loads((ROOT / path).read_text())
        errors = check(manifest, product, channel, schema)
        if not errors:
            valid.setdefault(product, {})[channel] = manifest
        if args.base and not errors:
            old = subprocess.run(
                ["git", "-C", str(ROOT), "show", f"{args.base}:{path}"], capture_output=True, text=True
            )
            if old.returncode == 0:
                errors = history_errors(json.loads(old.stdout), manifest)
        failures += [f"{path}: {e}" for e in errors]
    for product, manifests in sorted(valid.items()):
        failures += [f"manifests/{product}: {e}" for e in cross_channel_errors(manifests)]
    failures += bundle_errors(valid)
    for failure in failures:
        print(failure, file=sys.stderr)
    print(f"{len(expected & found)} manifests checked, {len(failures)} problems")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
