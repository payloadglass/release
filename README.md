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

On Windows, [verify by hand](#verify-by-hand).

Needs `curl`, `python3`, `sha256sum` or `shasum`, and a recent [GitHub CLI](https://cli.github.com)
logged in with `gh auth login`.

```sh
curl --proto '=https' --tlsv1.2 -fsSLO https://raw.githubusercontent.com/payloadglass/release/main/install/install.sh
sh install.sh sis stable            # the current stable sis
sh install.sh sis preview 0.75.0    # a named version from a channel
sh install.sh --help
```

No channel lists a version yet, so the installer currently refuses with "no current version".

It installs to `~/.local/bin` (`--dir` to change) and installs nothing unless the product, channel,
version, platform, digest and attestation all match. Only these files are installed:

| product | into the install directory | into `<dir>/.payloadglass/estate/sis/` (not on PATH) |
|---|---|---|
| sis | `sis`, `sis-cdr-worker` | |
| estate | `estate` | a bundled `sis` and `sis-cdr-worker`, if the manifest entry declares them |

Licences, notices and everything else stay in the archive. To use a bundled sis, set
`ESTATE_SIS_BIN` to the path the installer prints. The files are replaced together, and restored if
any step fails (a power cut or `kill -9` part way through is not covered). If restoring also fails,
the installer says so and names the directory holding the previous files.

The installer writes only inside the install directory; its record is in `<dir>/.payloadglass/`,
which it refuses to use if it is a symlink, belongs to another user or is group or world writable.
If your temporary directory is mounted `noexec`, set `TMPDIR` to one that is not.

### Bundled sis

An Estate entry that ships sis declares it:

```json
"bundles": [{ "product": "sis", "version": "0.74.0", "sha256": "<digest of the sis binary file>" }]
```

The installer refuses unless the bundled binary has that digest, prints `sis <version>`, and that
version is listed, and withdrawn nowhere, in the sis manifests. It also refuses an archive carrying
a sis the entry does not declare. The bundled files are covered by the attestation of the Estate
archive; the provenance of the original is sis's own release attestation. `sis-cdr-worker` is covered
by the Estate archive digest and attestation only. A version older than the installed one needs
`--allow-downgrade`. `--insecure-skip-attestation-check` exists for machines without `gh`; with
unsigned manifests it removes the only independent check.

## The `--version` contract

`<product> --version` must exit 0 and print `<product> X.Y.Z` (or `X.Y.Z-pre`) as its first line,
with nothing else on that line. The installer checks the new binary against the manifest's version
before installing it, and checks the installed one to refuse a downgrade. A release that does not
meet this cannot be installed.

## Platforms

Every platform a manifest may list has one supported install path:

| Platform | archive | install path |
|---|---|---|
| `x86_64-unknown-linux-gnu` | `.tar.gz` | `install.sh` |
| `aarch64-unknown-linux-gnu` | `.tar.gz` | `install.sh` |
| `universal-apple-darwin` | `.tar.gz` | `install.sh` |
| `aarch64-apple-darwin` | `.tar.gz` | `install.sh` |
| `x86_64-apple-darwin` | `.tar.gz` | `install.sh` |
| `x86_64-pc-windows-msvc` | `.zip` | [verify by hand](#verify-by-hand) |

## Verify by hand

This is the install path for Windows, and works anywhere. Take the entry for your platform from the
channel's manifest. Check that `status` is `active` in **every** channel of the product that lists
that version and platform, and do not replace a newer version unless you mean to. Download `url`,
check the digest and the attestation, and extract only if both pass.

Windows (PowerShell):

```powershell
(Get-FileHash -Algorithm SHA256 <asset_name>).Hash.ToLower()   # must equal the entry's sha256
gh attestation verify <asset_name> --repo payloadglass/release `
  --signer-workflow payloadglass/release/.github/workflows/attest.yml `
  --source-ref refs/tags/<product>-v<version>
if ($LASTEXITCODE -ne 0) { throw "attestation not verified: do not install" }
Expand-Archive <asset_name> -DestinationPath <new-empty-directory>
```

Linux and macOS (use `shasum -a 256` where there is no `sha256sum`):

```sh
sha256sum <asset_name>     # must equal the entry's sha256
gh attestation verify <asset_name> --repo payloadglass/release \
  --signer-workflow payloadglass/release/.github/workflows/attest.yml \
  --source-ref refs/tags/<product>-v<version>
```

## Publishing (maintainers)

1. The product's release workflow creates a **draft** release tagged `<product>-vX.Y.Z`. Each release
   carries one product. The checksum file is `SHA256SUMS.<product>`; `attest.yml` refuses any other
   name that looks like a checksum file.
2. Verify the draft's files, then publish it in the GitHub UI. `attest.yml` attests the assets.
   Check that run succeeded.
3. Promote with a pull request that adds entries to `manifests/<product>/<channel>.json` and, to make
   it the default, sets `current`. Publishing alone promotes nothing.

**Withdraw** by setting `status` to `withdrawn` with a `withdrawn_reason`, in every channel that
lists the version, and moving `current` off it (validation fails otherwise, and the installer refuses
a version withdrawn in any channel). A version and platform has the same bytes in every channel.
Withdrawal also follows the digest: a `sha256` withdrawn anywhere in a product's manifests is refused
under every version, platform alias and channel. Withdrawing a sis version also stops Estate entries
that bundle it from installing. Never delete or rewrite an entry. **Roll back** by
setting `current` to an older active version; installed machines move only with `--allow-downgrade`.

## Tests

```sh
pip install -r tests/requirements.txt
python3 tests/validate_manifests.py
python3 tests/run.py
```
