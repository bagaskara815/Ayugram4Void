#!/usr/bin/env python3
"""Create or update a GitHub Release and upload built XBPS assets via REST API."""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
from pathlib import Path
import sys
import urllib.error
import urllib.parse
import urllib.request


def _headers(token: str, content_type: str | None = None) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "ayugram4void-publisher/1.0",
        "X-GitHub-Api-Version": "2022-11-28",
    }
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
            "generate_release_notes": True,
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
    content_type = "text/plain; charset=utf-8" if path.name == "SHA256SUMS" else (
        mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    )
    data = path.read_bytes()
    headers = _headers(token, content_type)
    headers["Content-Length"] = str(len(data))
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=300) as resp:
        return json.loads(resp.read().decode("utf-8"))


def build_release_body(version: str, revision: str, short_sha: str, signed: bool) -> str:
    sig_note = (
        "Detached `.xbps.sig2` signatures are included alongside `SHA256SUMS`."
        if signed
        else "This personal build is unsigned; verify integrity with `SHA256SUMS` before installing."
    )
    return (
        f"Automated Void Linux (`x86_64-glibc`) build of AyuGram Desktop `{version}_{revision}` (`{short_sha}`).\n\n"
        f"{sig_note}\n\n"
        "### Install / Update\n"
        "```bash\n"
        "sha256sum -c SHA256SUMS\n"
        "xbps-rindex -a ayugram-desktop-*.x86_64.xbps\n"
        'sudo xbps-install --repository="$PWD" ayugram-desktop\n'
        "```\n"
        "For updates, download the new `.xbps` into the same directory, re-run `xbps-rindex -a *.xbps`, "
        'and run `sudo xbps-install --repository="$PWD" -u ayugram-desktop`.\n'
    )


def resolve_repo(explicit: str | None) -> str:
    if explicit:
        return explicit
    user = os.environ.get("CIRCLE_PROJECT_USERNAME")
    name = os.environ.get("CIRCLE_PROJECT_REPONAME")
    if user and name:
        return f"{user}/{name}"
    raise ValueError("Missing repository slug: pass --repo owner/name or run inside CircleCI")


def collect_assets(assets_dir: Path) -> list[Path]:
    xbps_files = sorted(assets_dir.glob("*.x86_64.xbps"))
    if len(xbps_files) != 1:
        raise ValueError(f"Expected exactly one *.x86_64.xbps in {assets_dir}, found: {[p.name for p in xbps_files]}")
    assets = list(xbps_files)
    sig_file = assets_dir / f"{xbps_files[0].name}.sig2"
    if sig_file.is_file():
        assets.append(sig_file)
    sums_file = assets_dir / "SHA256SUMS"
    if sums_file.is_file():
        assets.append(sums_file)
    return assets


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", help="GitHub repository slug (owner/name)")
    parser.add_argument("--version", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--assets-dir", type=Path, default=Path("out"))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    repo = resolve_repo(args.repo)
    short_sha = args.sha[:7]
    tag = f"v{args.version}-r{args.revision}-{short_sha}"
    name = f"ayugram-desktop {args.version}_{args.revision} ({short_sha})"
    assets = collect_assets(args.assets_dir)
    signed = any(p.name.endswith(".sig2") for p in assets)
    body = build_release_body(args.version, args.revision, short_sha, signed=signed)

    if args.dry_run:
        print(json.dumps({"repo": repo, "tag": tag, "name": name, "assets": [p.name for p in assets]}, indent=2))
        return 0

    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        raise ValueError("GITHUB_TOKEN environment variable is required to publish GitHub Releases")

    release = ensure_release(
        repo=repo,
        tag=tag,
        target_commitish=args.sha,
        name=name,
        body=body,
        token=token,
    )
    existing = {a["name"]: a["id"] for a in release.get("assets", [])}
    for asset in assets:
        if asset.name in existing:
            delete_asset(repo, existing[asset.name], token)
        uploaded = upload_asset(release["upload_url"], asset, token)
        print(f"Uploaded {asset.name} -> {uploaded.get('browser_download_url', '')}")

    print(f"Published release: {release.get('html_url', tag)}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, ValueError, urllib.error.URLError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
