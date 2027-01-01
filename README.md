# ayugram4void

Personal Void Linux (`x86_64-glibc`) packaging for [AyuGram Desktop](https://github.com/AyuGram/AyuGramDesktop), built on GitHub Actions and published as a signed rolling `xbps-repo` GitHub Release (following the same repository hosting pattern as [bagaskara815/debport](https://github.com/bagaskara815/debport)).

Updated for AyuGram Desktop `7.6.0` with the Rust `tdesktop_rust` build pipeline, `distfiles` + SHA256 checksums, multi-dep ABI tracking, no `libboost_regex`, and no stale `codegen` pin.

## Quick Start (Install & Auto-Update)

Register the repository once, then install and update alongside the rest of Void Linux:

```sh
echo "repository=https://github.com/bagaskara815/Ayugram4Void/releases/download/xbps-repo" | sudo tee /etc/xbps.d/ayugram4void.conf
sudo xbps-install -Syu
sudo xbps-install -S ayugram-desktop
```

Accept the repository signing key fingerprint on first sync. After that, `sudo xbps-install -Syu` keeps `ayugram-desktop` up to date automatically.

> The GitHub repository must remain **public** so `xbps-install` can fetch signed release assets anonymously and standard `ubuntu-latest` GitHub Actions runners stay free with unlimited minutes.

## Build Locally (Void Linux)

```sh
git clone --depth=1 https://github.com/void-linux/void-packages.git
cp -r srcpkgs/ayugram-desktop void-packages/srcpkgs/
cd void-packages
./xbps-src binary-bootstrap
./xbps-src pkg ayugram-desktop
sudo xbps-install -R hostdir/binpkgs ayugram-desktop
```

## GitHub Actions Setup

All CI lives in [.github/workflows/build.yml](.github/workflows/build.yml) and [.github/workflows/update.yml](.github/workflows/update.yml) (no `binaries` git branch, no `upload-artifact` storage bloat, no expiring `BOT_PAT`).

### 1. Repository Settings

- **Visibility:** keep the repository **public** (required for anonymous `xbps-install` and free standard `ubuntu-latest` runners).
- **Workflow permissions:** go to *Settings -> Actions -> General -> Workflow permissions* and select **Read and write permissions** (required so `GITHUB_TOKEN` can commit template bumps and publish `xbps-repo` release assets).

### 2. Repository Secret

| Secret | Required | Purpose |
|---|---|---|
| `XBPS_PRIVKEY` | Yes | Unencrypted RSA private key (raw PEM or base64-encoded PEM) used by `xbps-rindex --sign` and `xbps-rindex --sign-pkg`. Same format as `debport`. |

To generate a fresh signing key if you do not want to reuse an existing one:

```sh
openssl genrsa -out xbps-priv.pem 4096
```

Do not commit `xbps-priv.pem`. Store its contents (or `base64 -w0 xbps-priv.pem`) in *Settings -> Secrets and variables -> Actions -> New repository secret* as `XBPS_PRIVKEY`.

### 3. How Automation Works

- **`update.yml`** runs daily at `06:00 UTC` (or manually via *Run workflow*, with optional `sync_rust`):
  - Compares Void's `x86_64-repodata` versions for all packages in `srcpkgs/ayugram-desktop/dep_versions` (`abseil-cpp`, `ada`, `libavcodec6`, `libprotobuf-lite`, `libtd`, `qt6-core`).
  - Compares the latest `AyuGram/AyuGramDesktop` release tag and source tarball digest.
  - Parses the 6 Rust dependency commit SHAs from `Telegram/build/prepare/prepare.py` when the upstream version changes (or when `sync_rust` is enabled).
  - Commits `template` and `dep_versions` using the built-in `GITHUB_TOKEN`, then chains directly into `build.yml` via `workflow_call` pointing at the newly pushed `commit_sha` (no expiring `BOT_PAT`).
- **`build.yml`** runs on `push` to `main` (`srcpkgs/**`, `scripts/**`, `.github/workflows/build.yml`), `workflow_dispatch`, and `workflow_call`:
  1. Runs `unittest` in `test`.
  2. In `build_and_release` (`ubuntu-latest`, 4 vCPU / 16 GB RAM, `timeout-minutes: 240`, default `BUILD_JOBS=4`): validates `XBPS_PRIVKEY`, frees unused runner disk space, restores `hostdir/sources` and `hostdir/cargo` via `actions/cache`, and compiles inside `ghcr.io/void-linux/void-buildroot-glibc:latest` **without** passing the signing key into the build container.
  3. Runs a separate signing container mounting only the normalized `0600` key read-only to `/signing_key`: `xbps-rindex -a`, `--sign`, `--sign-pkg`, local `xbps-query -R` check, and `SHA256SUMS`.
  4. Uploads new `.x86_64.xbps` and `.sig2` **before** swapping `x86_64-repodata`, verifies the live public `releases/download/xbps-repo` assets (byte-for-byte SHA256, `pkgver`, `filename-sha256`, signature metadata, anonymous HTTP `200`/`206`), and only then prunes superseded package versions.
  5. Skips `actions/upload-artifact` so Actions artifact storage stays at 0 MB.

> **First-run note:** if GitHub rejects creating the initial `xbps-repo` tag with `GITHUB_TOKEN` on the commit that adds `.github/workflows/*`, create the `xbps-repo` tag/release once manually in the GitHub UI targeting an earlier commit (e.g. `5be0ba9`); every subsequent run only updates that release and uploads assets using `GITHUB_TOKEN`.

## Local Validation

```sh
python3 -m unittest discover -s tests -v
python3 scripts/check_update.py --dry-run
```

Update the placeholder `maintainer=` field in `srcpkgs/ayugram-desktop/template` before publishing your fork.

## License

Packaging files in this repository are licensed under GPL-3.0 (see [LICENSE](LICENSE)). `files/tdesktop-rust.lib.rs` retains its `0BSD` SPDX header from Arch Linux / Void Linux.
