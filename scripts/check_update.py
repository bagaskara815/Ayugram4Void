#!/usr/bin/env python3
"""Synchronize AyuGram Desktop template version, Rust dep pins, and Void ABI deps."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import tarfile
import urllib.error
import urllib.request

VOID_REPODATA_URL = "https://repo-default.voidlinux.org/current/x86_64-repodata"
AYUGRAM_LATEST_URL = "https://api.github.com/repos/AyuGram/AyuGramDesktop/releases/latest"
AYUGRAM_PREPARE_URL_TMPL = (
    "https://raw.githubusercontent.com/AyuGram/AyuGramDesktop/v{version}/Telegram/build/prepare/prepare.py"
)

# Order MUST match distfiles/checksum entries (index 1..6) in srcpkgs/ayugram-desktop/template.
RUST_DEPS = (
    ("tlottie", "_tlottie_commit", "tlottieRevision", "dkaraush/tlottie"),
    ("wallet-engine", "_wallet_engine_commit", "walletEngineRevision", "i582/wallet-engine"),
    ("tinyasr", "_tinyasr_commit", "tinyasrRevision", "dkaraush/tinyasr"),
    ("tinylid", "_tinylid_commit", "tinylidRevision", "dkaraush/tinylid"),
    ("tmath", "_tmath_commit", "tmathRevision", "desktop-app/tmath"),
    ("tmarkdown", "_tmarkdown_commit", "tmarkdownRevision", "desktop-app/tmarkdown"),
)

VERSION_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)*$")
UPSTREAM_VERSION_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)+$")
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
PKGNAME_RE = re.compile(r"^[A-Za-z0-9_+.-]+$")


def _headers(accept: str | None = None) -> dict[str, str]:
    headers = {"User-Agent": "ayugram4void-updater/1.0"}
    if accept:
        headers["Accept"] = accept
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def http_get_bytes(url: str, accept: str | None = None, timeout: int = 60) -> bytes:
    req = urllib.request.Request(url, headers=_headers(accept))
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def stream_sha256(url: str, timeout: int = 180) -> str:
    req = urllib.request.Request(url, headers=_headers())
    digest = hashlib.sha256()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        while chunk := resp.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def parse_dep_versions(text: str) -> dict[str, str]:
    deps: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ValueError(f"Invalid dep_versions line: {line!r}")
        pkg, ver = line.split("=", 1)
        if not PKGNAME_RE.fullmatch(pkg):
            raise ValueError(f"Invalid package name in dep_versions: {pkg!r}")
        if not VERSION_RE.fullmatch(ver):
            raise ValueError(f"Invalid version for {pkg!r}: {ver!r}")
        deps[pkg] = ver
    if not deps:
        raise ValueError("dep_versions contains no entries")
    return deps


def format_dep_versions(deps: dict[str, str]) -> str:
    header = [
        "# Tracked Void Linux runtime package versions (exact upstream version, without _rev).",
        "# Update checks compare these against repo-default.voidlinux.org/current/x86_64-repodata.",
        "# The xbps-src pre-configure hook compares these against packages installed in the build root.",
    ]
    lines = [f"{pkg}={deps[pkg]}" for pkg in sorted(deps)]
    return "\n".join(header + lines) + "\n"


def extract_void_dep_versions(repodata_zst: bytes, pkgs: list[str]) -> dict[str, str]:
    try:
        tar_bytes = subprocess.run(
            ["zstd", "-dc"],
            input=repodata_zst,
            capture_output=True,
            check=True,
        ).stdout
    except subprocess.CalledProcessError as exc:
        raise ValueError(f"Failed to decompress repodata with zstd: {exc.stderr.decode(errors='replace')}") from exc

    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as archive:
        member = archive.extractfile("index.plist")
        if member is None:
            raise ValueError("index.plist missing from repodata archive")
        index = plistlib.load(member)

    resolved: dict[str, str] = {}
    for pkg in pkgs:
        entry = index.get(pkg)
        if not isinstance(entry, dict) or "pkgver" not in entry:
            raise ValueError(f"Package {pkg!r} not found in Void index.plist")
        pkgver = entry["pkgver"]
        match = re.fullmatch(rf"{re.escape(pkg)}-([0-9]+(?:\.[0-9]+)*)_[0-9]+", pkgver)
        if not match:
            raise ValueError(f"Invalid pkgver for {pkg!r}: {pkgver!r}")
        resolved[pkg] = match.group(1)
    return resolved


def parse_upstream_release(payload: dict) -> tuple[str, str, str | None]:
    tag = payload.get("tag_name")
    if not isinstance(tag, str) or not tag:
        raise ValueError(f"Invalid release tag_name: {tag!r}")
    version = tag.removeprefix("v")
    if not UPSTREAM_VERSION_RE.fullmatch(version):
        raise ValueError(f"Invalid upstream version derived from {tag!r}: {version!r}")

    expected_name = f"AyuGramDesktop-{version}-full.tar.gz"
    asset = next((a for a in payload.get("assets", []) if a.get("name") == expected_name), None)
    if asset is None:
        raise ValueError(f"Release {tag} is missing required source tarball asset {expected_name}")
    url = asset.get("browser_download_url")
    if not isinstance(url, str) or not url.startswith("https://"):
        raise ValueError(f"Invalid browser_download_url for {expected_name}: {url!r}")

    digest = asset.get("digest")
    sha256: str | None = None
    if isinstance(digest, str) and digest.startswith("sha256:"):
        candidate = digest.removeprefix("sha256:").lower()
        if SHA256_RE.fullmatch(candidate):
            sha256 = candidate
    return version, url, sha256


def parse_prepare_rust_commits(prepare_py: str) -> dict[str, str]:
    commits: dict[str, str] = {}
    for _name, tpl_var, py_var, _repo in RUST_DEPS:
        match = re.search(rf"^{re.escape(py_var)}\s*=\s*['\"]([0-9a-f]{{40}})['\"]", prepare_py, re.MULTILINE)
        if not match:
            raise ValueError(f"Could not find {py_var} in prepare.py")
        commits[tpl_var] = match.group(1)
    return commits


def read_template_field(template_text: str, key: str) -> str:
    match = re.search(rf"^{re.escape(key)}=([^\s\"']+)", template_text, re.MULTILINE)
    if not match:
        raise ValueError(f"Missing field {key!r} in template")
    return match.group(1)


def read_template_checksums(template_text: str) -> list[str]:
    match = re.search(r'^checksum="([^"]+)"', template_text, re.MULTILINE)
    if not match:
        raise ValueError("Missing checksum block in template")
    checksums = [line.strip() for line in match.group(1).splitlines() if line.strip()]
    expected_count = 1 + len(RUST_DEPS)
    if len(checksums) != expected_count:
        raise ValueError(f"Expected {expected_count} checksums in template, got {len(checksums)}")
    for c in checksums:
        if not SHA256_RE.fullmatch(c):
            raise ValueError(f"Invalid SHA256 checksum in template: {c!r}")
    return checksums


def replace_template_field(template_text: str, key: str, value: str) -> str:
    updated, count = re.subn(
        rf"^{re.escape(key)}=.*$",
        f"{key}={value}",
        template_text,
        count=1,
        flags=re.MULTILINE,
    )
    if count != 1:
        raise ValueError(f"Failed to replace {key!r} in template (count={count})")
    return updated


def replace_template_checksums(template_text: str, checksums: list[str]) -> str:
    expected_count = 1 + len(RUST_DEPS)
    if len(checksums) != expected_count:
        raise ValueError(f"Expected {expected_count} checksums, got {len(checksums)}")
    block = 'checksum="' + "\n ".join(checksums) + '"'
    updated, count = re.subn(
        r'^checksum="[^"]+"',
        block,
        template_text,
        count=1,
        flags=re.MULTILINE,
    )
    if count != 1:
        raise ValueError(f"Failed to replace checksum block in template (count={count})")
    return updated


def compute_updates(
    *,
    template_text: str,
    current_deps: dict[str, str],
    latest_deps: dict[str, str],
    upstream_version: str,
    upstream_tarball_url: str,
    upstream_sha256: str | None,
    sync_rust: bool = False,
    fetch_prepare_fn=None,
    fetch_sha256_fn=None,
) -> tuple[str, dict[str, str], dict]:
    cur_version = read_template_field(template_text, "version")
    cur_rev_str = read_template_field(template_text, "revision")
    if not UPSTREAM_VERSION_RE.fullmatch(cur_version) or not re.fullmatch(r"[1-9][0-9]*", cur_rev_str):
        raise ValueError(f"Invalid current template version/revision: {cur_version!r} / {cur_rev_str!r}")
    cur_rev = int(cur_rev_str)

    if set(current_deps) != set(latest_deps):
        raise ValueError("Tracked dependency set mismatch between current and latest")

    dep_changes = {
        pkg: (current_deps[pkg], latest_deps[pkg])
        for pkg in sorted(current_deps)
        if current_deps[pkg] != latest_deps[pkg]
    }
    version_changed = cur_version != upstream_version

    new_template = template_text
    new_deps = dict(latest_deps)
    new_version = cur_version
    new_rev = cur_rev
    changed = False
    rust_changes: dict[str, tuple[str, str]] = {}

    if dep_changes:
        new_rev = cur_rev + 1
        new_template = replace_template_field(new_template, "revision", str(new_rev))
        changed = True

    if version_changed or sync_rust:
        if fetch_prepare_fn is None:
            fetch_prepare_fn = lambda ver: http_get_bytes(AYUGRAM_PREPARE_URL_TMPL.format(version=ver)).decode("utf-8")
        if fetch_sha256_fn is None:
            fetch_sha256_fn = stream_sha256

        prepare_py = fetch_prepare_fn(upstream_version)
        new_rust_commits = parse_prepare_rust_commits(prepare_py)
        checksums = read_template_checksums(new_template)

        cur_rust_commits = {tpl_var: read_template_field(new_template, tpl_var) for _, tpl_var, _, _ in RUST_DEPS}
        for idx, (_name, tpl_var, _py_var, repo) in enumerate(RUST_DEPS, start=1):
            old_sha = cur_rust_commits[tpl_var]
            new_sha = new_rust_commits[tpl_var]
            if not HEX40_RE.fullmatch(new_sha):
                raise ValueError(f"Invalid commit SHA for {tpl_var}: {new_sha!r}")
            if old_sha != new_sha:
                archive_url = f"https://github.com/{repo}/archive/{new_sha}.tar.gz"
                checksums[idx] = fetch_sha256_fn(archive_url)
                new_template = replace_template_field(new_template, tpl_var, new_sha)
                rust_changes[tpl_var] = (old_sha, new_sha)

        if version_changed:
            new_sha256 = upstream_sha256 or fetch_sha256_fn(upstream_tarball_url)
            if not SHA256_RE.fullmatch(new_sha256):
                raise ValueError(f"Invalid upstream tarball SHA256: {new_sha256!r}")
            checksums[0] = new_sha256
            new_version = upstream_version
            # Upstream release resets revision to 1 even if Void ABI deps changed at the same time.
            new_rev = 1
            new_template = replace_template_field(new_template, "version", new_version)
            new_template = replace_template_field(new_template, "revision", "1")
            changed = True
        elif rust_changes:
            if not dep_changes:
                new_rev = cur_rev + 1
                new_template = replace_template_field(new_template, "revision", str(new_rev))
            changed = True

        if version_changed or rust_changes:
            new_template = replace_template_checksums(new_template, checksums)

    summary_parts = []
    if version_changed:
        summary_parts.append(f"upstream {cur_version}->{new_version}")
    if dep_changes:
        summary_parts.append(
            "deps " + ", ".join(f"{pkg} {old}->{new}" for pkg, (old, new) in dep_changes.items())
        )
    if rust_changes:
        summary_parts.append("rust " + ", ".join(sorted(rust_changes)))
    summary = "; ".join(summary_parts) if summary_parts else "up to date"

    info = {
        "changed": changed,
        "version": new_version,
        "revision": new_rev,
        "dep_changes": dep_changes,
        "rust_changes": rust_changes,
        "summary": summary,
    }
    return new_template, new_deps, info


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pkg-dir", type=Path, default=Path("srcpkgs/ayugram-desktop"))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--sync-rust", action="store_true", help="Also verify 6 Rust pins when version is unchanged")
    parser.add_argument("--write-output", type=Path, help="Write key=value output file for CI")
    args = parser.parse_args(argv)

    template_path = args.pkg_dir / "template"
    deps_path = args.pkg_dir / "dep_versions"

    template_text = template_path.read_text(encoding="utf-8")
    current_deps = parse_dep_versions(deps_path.read_text(encoding="utf-8"))

    repodata = http_get_bytes(VOID_REPODATA_URL)
    latest_deps = extract_void_dep_versions(repodata, sorted(current_deps))

    release_payload = json.loads(
        http_get_bytes(AYUGRAM_LATEST_URL, accept="application/vnd.github+json").decode("utf-8")
    )
    upstream_version, tarball_url, upstream_sha256 = parse_upstream_release(release_payload)

    new_template, new_deps, info = compute_updates(
        template_text=template_text,
        current_deps=current_deps,
        latest_deps=latest_deps,
        upstream_version=upstream_version,
        upstream_tarball_url=tarball_url,
        upstream_sha256=upstream_sha256,
        sync_rust=args.sync_rust,
    )

    if info["changed"] and not args.dry_run:
        template_path.write_text(new_template, encoding="utf-8")
        deps_path.write_text(format_dep_versions(new_deps), encoding="utf-8")

    if args.write_output:
        args.write_output.write_text(
            json.dumps(info, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    print(json.dumps(info, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, urllib.error.URLError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
