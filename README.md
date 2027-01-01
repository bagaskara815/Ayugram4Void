# ayugram4void

Personal Void Linux (`x86_64-glibc`) packaging for [AyuGram Desktop](https://github.com/AyuGram/AyuGramDesktop), built on CircleCI and published as a signed rolling `xbps-repo` GitHub Release (following the same repository hosting pattern as [bagaskara815/debport](https://github.com/bagaskara815/debport)).

Updated for AyuGram Desktop `7.6.0` with the Rust `tdesktop_rust` build pipeline, `distfiles` + SHA256 checksums, multi-dep ABI tracking, no `libboost_regex`, and no stale `codegen` pin.

## Quick Start (Install & Auto-Update)

Register the repository once, then install and update alongside the rest of Void Linux:

```sh
echo "repository=https://github.com/bagaskara815/Ayugram4Void/releases/download/xbps-repo" | sudo tee /etc/xbps.d/ayugram4void.conf
sudo xbps-install -Syu
sudo xbps-install -S ayugram-desktop
```

Accept the repository signing key fingerprint on first sync. After that, `sudo xbps-install -Syu` keeps `ayugram-desktop` up to date automatically.

> The GitHub repository must remain **public** so `xbps-install` can fetch signed release assets anonymously.

## Build Locally (Void Linux)

```sh
git clone --depth=1 https://github.com/void-linux/void-packages.git
cp -r srcpkgs/ayugram-desktop void-packages/srcpkgs/
cd void-packages
./xbps-src binary-bootstrap
./xbps-src pkg ayugram-desktop
sudo xbps-install -R hostdir/binpkgs ayugram-desktop
```

## CircleCI Setup

All CI lives in [.circleci/config.yml](.circleci/config.yml) (no GitHub Actions workflows, no `binaries` git branch).

### 1. Project Environment Variables

| Variable | Required | Purpose |
|---|---|---|
| `GH_TOKEN` | Yes | GitHub PAT with `Contents: read/write` (or classic `repo`) for publishing `xbps-repo` release assets and pushing scheduled update commits. |
| `XBPS_PRIVKEY` | Yes | Unencrypted RSA private key (raw PEM or base64-encoded PEM) used by `xbps-rindex --sign` and `xbps-rindex --sign-pkg`. Same format as `debport`. |

To generate a fresh signing key if you do not want to reuse an existing one:

```sh
openssl genrsa -out xbps-priv.pem 4096
```

Do not commit `xbps-priv.pem`. Store its contents (or `base64 -w0 xbps-priv.pem`) in CircleCI's `XBPS_PRIVKEY` environment variable.

### 2. Scheduled Update Check (Project Settings -> Triggers -> Scheduled Pipelines)

Create a daily scheduled pipeline on `main` with pipeline parameter:

```json
{ "check_upstream": true }
```

When `check_upstream` is `true`, CircleCI runs only the lightweight `check_upstream` job (`cimg/python:3.12`, `small`):
- Compares Void's `x86_64-repodata` versions for all packages in `srcpkgs/ayugram-desktop/dep_versions` (`abseil-cpp`, `ada`, `libavcodec6`, `libprotobuf-lite`, `libtd`, `qt6-core`).
- Compares the latest `AyuGram/AyuGramDesktop` release tag and source tarball digest.
- Parses the 6 Rust dependency commit SHAs from `Telegram/build/prepare/prepare.py` when the upstream version changes (or when triggered with `sync_rust: true`).
- Commits `template` and `dep_versions` to `main` via `GH_TOKEN`, which triggers `ci-build`.

### 3. Safe Rolling Release Flow

1. `Preflight` validates `GH_TOKEN` and `XBPS_PRIVKEY` before cloning `void-packages` or compiling.
2. Build runs without the signing key on disk.
3. After packaging, `xbps-rindex -a`, `--sign`, and `--sign-pkg` generate and sign `x86_64-repodata` and `*.sig2`, then `xbps-query -R` verifies local resolution.
4. `scripts/publish_release.py` uploads the new `.x86_64.xbps` and `.sig2` **before** swapping `x86_64-repodata`, verifies the live public `releases/download/xbps-repo` assets (byte-for-byte `x86_64-repodata` SHA256, `pkgver`, `filename-sha256`, signature metadata, and anonymous HTTP `200`/`206` checks), and **only then** deletes superseded `.x86_64.xbps` / `.sig2` assets.

### 4. Resource Class & Parallelism Notes

- Default is Docker `resource_class: large` (4 vCPU / 8 GB RAM, 20 credits/min) with `build_jobs: 3`.
- Parallel jobs are pinned via `build_jobs` instead of host CPU auto-detection (`nproc` in Docker executors reports host CPUs and causes OOM kills during C++/Rust linking).
- If linking hits OOM on `large`, trigger with `resource_class: "xlarge"` (8 vCPU / 16 GB RAM, 40 credits/min) and `build_jobs: 4` or `6` (or lower `build_jobs: 2` on `large`).
- CircleCI hard-limits any single job to 5 hours (`300m`).

## Local Validation

```sh
python3 -m unittest discover -s tests -v
python3 scripts/check_update.py --dry-run
```

Update the placeholder `maintainer=` field in `srcpkgs/ayugram-desktop/template` before publishing your fork.

## License

Packaging files in this repository are licensed under GPL-3.0 (see [LICENSE](LICENSE)). `files/tdesktop-rust.lib.rs` retains its `0BSD` SPDX header from Arch Linux / Void Linux.
