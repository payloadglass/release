# Payload Glass releases

The shared public distribution home for Payload Glass products: **sis** and **estate**.

Existing sis installs are not affected: `sis update`, the sis install scripts and pinned asset URLs
keep using [`payloadglass/sis-release`](https://github.com/payloadglass/sis-release).

## Signing is deferred

Manifests here carry SHA-256 digests and build attestation references, and are **not signed**.
Anyone who can write to this repository can change a manifest.

An attestation here is made by [`attest.yml`](.github/workflows/attest.yml) when a release is
published. It shows that those bytes were published under that tag of this repository. It does
**not** show which source code or build produced them.

## For agents

Start at the manifest, not at the Releases page:

```
https://raw.githubusercontent.com/payloadglass/release/main/manifests/<product>/<channel>.json
```

- Products: `sis`, `estate`. Channels: `stable`, `preview`, `evaluation`.
- Format: [`schema/channel-manifest.schema.json`](schema/channel-manifest.schema.json).
- `current` is the version to install when the user names none; `null` means there is none.
- Never install an entry whose `status` is `withdrawn`, and never downgrade unless the user asks.
- Check the `sha256` and the attestation before running anything from a download.
- **Never resolve "latest" across this repository.** GitHub's latest release, the release list and
  tag order mix products and include versions no channel has promoted.

## Install (Linux and macOS)

Needs `curl`, `python3`, `sha256sum` or `shasum`, and a recent [GitHub CLI](https://cli.github.com)
logged in with `gh auth login`.

```sh
curl -fsSLO https://raw.githubusercontent.com/payloadglass/release/main/install/install.sh
sh install.sh sis stable            # the current stable sis
sh install.sh sis preview 0.75.0    # a named version from a channel
sh install.sh --help
```

No channel lists a version yet, so the installer currently refuses with "no current version".

It installs to `~/.local/bin` (`--dir` to change) and installs nothing unless the product, channel,
version, platform, digest and attestation all match. A version older than the installed one needs
`--allow-downgrade`. `--insecure-skip-attestation-check` exists for machines without `gh`; with
unsigned manifests it removes the only independent check.

## Verify by hand (including Windows)

Take the entry for your platform from the manifest, check `status` is `active`, download `url`, then:

```sh
sha256sum <asset_name>     # must equal the entry's sha256
gh attestation verify <asset_name> --repo payloadglass/release \
  --signer-workflow payloadglass/release/.github/workflows/attest.yml \
  --source-ref refs/tags/<product>-v<version>
```

## Publishing (maintainers)

1. The product's release workflow creates a **draft** release tagged `<product>-vX.Y.Z`. Each release
   carries one product. The checksum file is `SHA256SUMS.<product>`, never `SHA256SUMS`.
2. Verify the draft's files, then publish it in the GitHub UI. `attest.yml` attests the assets.
   Check that run succeeded.
3. Promote with a pull request that adds entries to `manifests/<product>/<channel>.json` and, to make
   it the default, sets `current`. Publishing alone promotes nothing.

**Withdraw** by setting `status` to `withdrawn` with a `withdrawn_reason`, in every channel that
lists the version, and moving `current` off it. Never delete or rewrite an entry. **Roll back** by
setting `current` to an older active version; installed machines move only with `--allow-downgrade`.

## Tests

```sh
pip install -r tests/requirements.txt
python3 tests/validate_manifests.py
python3 tests/run.py
```
