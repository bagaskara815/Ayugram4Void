#!/usr/bin/env python3
"""Publish a signed rolling xbps-repo GitHub Release and verify live assets."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import mimetypes
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_TAG = "xbps-repo"
REPODATA_NAME = "x86_64-repodata"
PKG_NAME = "ayugram-desktop"


def _headers(token: str | None = None, content_type: str | None = None) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "ayugram4void-publisher/2.0",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if content_type:
        headers["Content-Type"] = content_type
    return headers


def _request_json(method: str, url: str, token: str, payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = _headers(token, "application/json" if data is not None else None)
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=60) as resp:
        raw = resp.read()
        return json.loads(raw.decode("utf-8")) if raw else {}


def ensure_release(
    *,
    repo: str,
    tag: str,
    target_commitish: str,
    name: str,
    body: str,
    token: str,
) -> dict:
    api_base = f"https://api.github.com/repos/{repo}/releases"
    tag_url = f"{api_base}/tags/{urllib.parse.quote(tag, safe='')}"
    try:
        release = _request_json("GET", tag_url, token)
        return _request_json(
            "PATCH",
            f"{api_base}/{release['id']}",
            token,
            {"name": name, "body": body, "draft": False, "prerelease": False},
        )
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"GitHub API error checking release {tag}: HTTP {exc.code} {detail}") from exc

    return _request_json(
        "POST",
        api_base,
        token,
        {
            "tag_name": tag,
            "target_commitish": target_commitish,
            "name": name,
            "body": body,
            "draft": False,
            "prerelease": False,
        },
    )


def delete_asset(repo: str, asset_id: int, token: str) -> None:
    url = f"https://api.github.com/repos/{repo}/releases/assets/{asset_id}"
    req = urllib.request.Request(url, headers=_headers(token), method="DELETE")
    with urllib.request.urlopen(req, timeout=60):
        pass


def upload_asset(upload_url_template: str, path: Path, token: str) -> dict:
    base_url = upload_url_template.split("{", 1)[0]
    url = f"{base_url}?name={urllib.parse.quote(path.name, safe='')}"
    content_type = (
        "text/plain; charset=utf-8"
        if path.name == "SHA256SUMS"
        else (mimetypes.guess_type(path.name)[0] or "application/octet-stream")
    )
    data = path.read_bytes()
    headers = _headers(token, content_type)
    headers["Content-Length"] = str(len(data))
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=300) as resp:
        return json.loads(resp.read().decode("utf-8"))


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def verify_repodata_bytes(
    repodata_zst: bytes,
    *,
    expected_pkgver: str,
    expected_pkg_sha256: str,
) -> dict:
    try:
        tar_bytes = subprocess.run(
            ["zstd", "-dc"],
            input=repodata_zst,
            capture_output=True,
            check=True,
        ).stdout
    except subprocess.CalledProcessError as exc:
        raise ValueError(f"Failed to decompress {REPODATA_NAME}: {exc.stderr.decode(errors='replace')}") from exc

    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as archive:
        idx_file = archive.extractfile("index.plist")
        meta_file = archive.extractfile("index-meta.plist")
        if idx_file is None or meta_file is None:
            raise ValueError(f"{REPODATA_NAME} is missing index.plist or index-meta.plist")
        index = plistlib.load(idx_file)
        meta = plistlib.load(meta_file)

    if not meta.get("public-key") or not meta.get("signature-by"):
        raise ValueError(f"{REPODATA_NAME} is unsigned (missing public-key or signature-by in index-meta.plist)")

    entry = index.get(PKG_NAME)
    if not isinstance(entry, dict):
        raise ValueError(f"{PKG_NAME} missing from {REPODATA_NAME}")
    actual_pkgver = entry.get("pkgver")
    if actual_pkgver != expected_pkgver:
        raise ValueError(f"Repodata pkgver mismatch: expected {expected_pkgver!r}, got {actual_pkgver!r}")
    actual_sha = entry.get("filename-sha256")
    if actual_sha != expected_pkg_sha256:
        raise ValueError(f"Repodata filename-sha256 mismatch: expected {expected_pkg_sha256}, got {actual_sha}")
    return {"pkgver": actual_pkgver, "signature_by": meta.get("signature-by")}


def fetch_anonymous(url: str, *, method: str = "GET", headers: dict[str, str] | None = None) -> tuple[int, bytes]:
    req_headers = {"User-Agent": "ayugram4void-verifier/2.0", "Cache-Control": "no-cache"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers, method=method)
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.status, resp.read()


def verify_published_release(
    *,
    repo: str,
    tag: str,
    pkg_path: Path,
    sig_path: Path,
    repodata_path: Path,
    expected_pkgver: str,
    attempts: int = 5,
    sleep_fn=time.sleep,
    fetch_fn=fetch_anonymous,
) -> dict:
    base_url = f"https://github.com/{repo}/releases/download/{urllib.parse.quote(tag, safe='')}"
    local_repodata = repodata_path.read_bytes()
    local_repodata_sha = sha256_bytes(local_repodata)
    local_pkg_sha = sha256_bytes(pkg_path.read_bytes())

    last_err: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            cache_bust = f"?v={int(time.time())}-{attempt}"
            status, live_repodata = fetch_fn(f"{base_url}/{REPODATA_NAME}{cache_bust}")
            if status != 200:
                raise RuntimeError(f"HTTP {status} fetching live {REPODATA_NAME}")
            if sha256_bytes(live_repodata) != local_repodata_sha:
                raise RuntimeError(f"Live {REPODATA_NAME} does not match uploaded bytes yet")
            info = verify_repodata_bytes(
                live_repodata,
                expected_pkgver=expected_pkgver,
                expected_pkg_sha256=local_pkg_sha,
            )
            for asset_name in (pkg_path.name, sig_path.name):
                code, _ = fetch_fn(f"{base_url}/{urllib.parse.quote(asset_name, safe='')}", headers={"Range": "bytes=0-0"})
                if code not in (200, 206):
                    raise RuntimeError(f"HTTP {code} checking live asset {asset_name}")
            return info
        except (OSError, RuntimeError, ValueError, urllib.error.URLError) as exc:
            last_err = exc
            if attempt < attempts:
                sleep_fn(2 * attempt)
    raise RuntimeError(f"Post-publish verification failed for {base_url}: {last_err}") from last_err


def build_release_body(repo: str, tag: str, version: str, revision: str, short_sha: str) -> str:
    repo_url = f"https://github.com/{repo}/releases/download/{tag}"
    return (
        f"Rolling signed Void Linux (`x86_64-glibc`) XBPS repository for AyuGram Desktop.\n\n"
        f"Latest build: `ayugram-desktop-{version}_{revision}` (`{short_sha}`).\n\n"
        "### Register Once & Install\n"
        "```sh\n"
        f'echo "repository={repo_url}" | sudo tee /etc/xbps.d/ayugram4void.conf\n'
        "sudo xbps-install -Syu\n"
        "sudo xbps-install -S ayugram-desktop\n"
        "```\n"
        "Accept the repository signing key fingerprint on first sync. After that, "
        "`sudo xbps-install -Syu` keeps AyuGram Desktop updated with your system.\n\n"
        "> This repository must remain **public** so `xbps-install` can fetch signed assets anonymously.\n"
    )


def resolve_repo(explicit: str | None) -> str:
    if explicit:
        return explicit
    user = os.environ.get("CIRCLE_PROJECT_USERNAME")
    name = os.environ.get("CIRCLE_PROJECT_REPONAME")
    if user and name:
        return f"{user}/{name}"
    raise ValueError("Missing repository slug: pass --repo owner/name or run inside CircleCI")


def collect_assets(assets_dir: Path, expected_pkgver: str) -> tuple[Path, Path, Path, list[Path]]:
    expected_pkg = assets_dir / f"{expected_pkgver}.x86_64.xbps"
    xbps_files = sorted(assets_dir.glob("*.x86_64.xbps"))
    if xbps_files != [expected_pkg]:
        raise ValueError(
            f"Expected exactly [{expected_pkg.name}] in {assets_dir}, found: {[p.name for p in xbps_files]}"
        )
    sig_file = assets_dir / f"{expected_pkg.name}.sig2"
    if not sig_file.is_file() or sig_file.stat().st_size == 0:
        raise ValueError(f"Missing detached signature: {sig_file.name}; refusing unsigned xbps-repo publication")
    repodata_file = assets_dir / REPODATA_NAME
    if not repodata_file.is_file() or repodata_file.stat().st_size == 0:
        raise ValueError(f"Missing signed repository index: {REPODATA_NAME}")

    ordered_assets = [expected_pkg, sig_file, repodata_file]
    sums_file = assets_dir / "SHA256SUMS"
    if sums_file.is_file():
        ordered_assets.append(sums_file)
    return expected_pkg, sig_file, repodata_file, ordered_assets


def superseded_asset_ids(existing_assets: list[dict], keep_names: set[str]) -> list[tuple[str, int]]:
    to_delete: list[tuple[str, int]] = []
    for asset in existing_assets:
        name = asset.get("name", "")
        if name in keep_names:
            continue
        if name.startswith(f"{PKG_NAME}-") and (name.endswith(".x86_64.xbps") or name.endswith(".x86_64.xbps.sig2")):
            to_delete.append((name, int(asset["id"])))
    return to_delete


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", help="GitHub repository slug (owner/name)")
    parser.add_argument("--tag", default=DEFAULT_TAG)
    parser.add_argument("--version", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--assets-dir", type=Path, default=Path("out"))
    parser.add_argument("--skip-verify", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    repo = resolve_repo(args.repo)
    short_sha = args.sha[:7]
    expected_pkgver = f"{PKG_NAME}-{args.version}_{args.revision}"
    pkg_path, sig_path, repodata_path, assets = collect_assets(args.assets_dir, expected_pkgver)

    # Validate signed local repodata before touching GitHub.
    local_meta = verify_repodata_bytes(
        repodata_path.read_bytes(),
        expected_pkgver=expected_pkgver,
        expected_pkg_sha256=sha256_bytes(pkg_path.read_bytes()),
    )

    name = f"{args.tag} ({expected_pkgver})"
    body = build_release_body(repo, args.tag, args.version, args.revision, short_sha)

    if args.dry_run:
        print(
            json.dumps(
                {
                    "repo": repo,
                    "tag": args.tag,
                    "name": name,
                    "pkgver": local_meta["pkgver"],
                    "signature_by": local_meta["signature_by"],
                    "assets": [p.name for p in assets],
                },
                indent=2,
            )
        )
        return 0

    token = os.environ.get("GH_TOKEN", "")
    if not token:
        raise ValueError("GH_TOKEN environment variable is required to publish xbps-repo release")

    release = ensure_release(
        repo=repo,
        tag=args.tag,
        target_commitish=args.sha,
        name=name,
        body=body,
        token=token,
    )
    existing_assets = list(release.get("assets", []))
    existing_by_name = {a["name"]: int(a["id"]) for a in existing_assets}

    # Upload package and signature before swapping repodata so clients never see a dangling index.
    for asset in assets:
        if asset.name in existing_by_name:
            delete_asset(repo, existing_by_name[asset.name], token)
        uploaded = upload_asset(release["upload_url"], asset, token)
        print(f"Uploaded {asset.name} -> {uploaded.get('browser_download_url', '')}")

    if not args.skip_verify:
        verified = verify_published_release(
            repo=repo,
            tag=args.tag,
            pkg_path=pkg_path,
            sig_path=sig_path,
            repodata_path=repodata_path,
            expected_pkgver=expected_pkgver,
        )
        print(f"Verified live release: {verified['pkgver']} signed by {verified['signature_by']}")

    # Prune superseded package versions only after live verification passes.
    keep_names = {p.name for p in assets}
    for old_name, old_id in superseded_asset_ids(existing_assets, keep_names):
        delete_asset(repo, old_id, token)
        print(f"Pruned superseded asset: {old_name}")

    print(f"Published rolling xbps-repo: {release.get('html_url', args.tag)}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, ValueError, urllib.error.URLError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
