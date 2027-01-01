# ayugram4void

Personal Void Linux (`x86_64-glibc`) packaging for [AyuGram Desktop](https://github.com/AyuGram/AyuGramDesktop), built on CircleCI and published to GitHub Releases.

Based on patterns from [guincalo/ayugram-template-void](https://github.com/guincalo/ayugram-template-void) and Void's official [telegram-desktop](https://github.com/void-linux/void-packages/tree/master/srcpkgs/telegram-desktop) template, updated for AyuGram Desktop `7.6.0` (Rust `tdesktop_rust` pipeline, `distfiles` + SHA256 checksums, multi-dep ABI tracking, no `libboost_regex`, no stale `codegen` pin).

## Install from Releases

1. Download the `.x86_64.xbps` file and `SHA256SUMS` (plus `.sig2` if signing is enabled) from the GitHub **Releases** page.
2. Verify and install:

```bash
sha256sum -c SHA256SUMS
xbps-rindex -a ayugram-desktop-*.x86_64.xbps
sudo xbps-install --repository="$PWD" ayugram-desktop
```

To update later, replace the files in the same directory, re-run `xbps-rindex -a *.xbps`, and run:

```bash
sudo xbps-install --repository="$PWD" -u ayugram-desktop
```

## Build Locally (Void Linux)

```bash
git clone --depth=1 https://github.com/void-linux/void-packages.git
cp -r srcpkgs/ayugram-desktop void-packages/srcpkgs/
cd void-packages
./xbps-src binary-bootstrap
./xbps-src pkg ayugram-desktop
sudo xbps-install -R hostdir/binpkgs ayugram-desktop
```

## CircleCI Setup

All CI lives in [.circleci/config.yml](.circleci/config.yml) (no GitHub Actions workflows).

### 1. Environment Variables (Project Settings -> Environment Variables)

| Variable | Required | Purpose |
|---|---|---|
| `GITHUB_TOKEN` | Yes (for Releases & scheduled commits) | Fine-grained GitHub PAT with `Contents: read/write` scoped to your fork. |
| `XBPS_PRIV_KEY` | Optional | RSA private key PEM for detached `.xbps.sig2` signing via `xbps-rindex -S`. If omitted, packages ship unsigned with `SHA256SUMS`. |

### 2. Scheduled Update Check (Project Settings -> Triggers -> Scheduled Pipelines)

Create a daily scheduled pipeline on `main` with pipeline parameter:

```json
{ "check_upstream": true }
```

When `check_upstream` is `true`, CircleCI runs only the lightweight `check_upstream` job (`cimg/python:3.12`, `small`):
- Compares Void's `x86_64-repodata` versions for all packages in `srcpkgs/ayugram-desktop/dep_versions` (`abseil-cpp`, `ada`, `libavcodec6`, `libprotobuf-lite`, `libtd`, `qt6-core`).
- Compares the latest `AyuGram/AyuGramDesktop` release tag and tarball digest.
- Parses the 6 Rust dependency commit SHAs from `Telegram/build/prepare/prepare.py` when the upstream version changes (or when triggered with `sync_rust: true`).
- Commits `template` and `dep_versions` to `main` via `GITHUB_TOKEN`, which triggers the `ci-build` workflow.

### 3. Resource Class & Parallelism Notes

- Default is Docker `resource_class: large` (4 vCPU / 8 GB RAM, 20 credits/min) with `build_jobs: 3`.
- Never use `nproc` inside CircleCI Docker executors; it reports host CPUs rather than the container quota and causes OOM kills during C++/Rust linking.
- If linking hits OOM on `large`, trigger the pipeline with `resource_class: "xlarge"` (8 vCPU / 16 GB RAM, 40 credits/min) and `build_jobs: 4` or `6` (or lower `build_jobs: 2` on `large`).
- CircleCI hard-limits any single job to 5 hours (`300m`).

## Local Validation

```bash
python3 -m unittest discover -s tests -v
python3 scripts/check_update.py --dry-run
```

Update the placeholder `maintainer=` field in `srcpkgs/ayugram-desktop/template` before publishing your fork.

## License

Packaging files in this repository are licensed under GPL-3.0 (see [LICENSE](LICENSE)). `files/tdesktop-rust.lib.rs` retains its `0BSD` SPDX header from Arch Linux / Void Linux.
