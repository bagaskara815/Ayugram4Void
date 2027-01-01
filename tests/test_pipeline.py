"""Run with: python3 -m unittest discover -s tests -v (requires PyYAML, bash, zstd, jq)."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import tarfile
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import check_update  # noqa: E402
import publish_release  # noqa: E402


def make_repodata_zst(index: dict) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in (("index.plist", index), ("index-meta.plist", {"ignored": True})):
            body = plistlib.dumps(data)
            info = tarfile.TarInfo(name)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    return subprocess.run(
        ["zstd", "-q", "-c"],
        input=buf.getvalue(),
        capture_output=True,
        check=True,
    ).stdout


def make_prepare_py(commits: dict[str, str]) -> str:
    return "\n".join(f"{py_var} = '{commits[tpl_var]}'" for _name, tpl_var, py_var, _repo in check_update.RUST_DEPS) + "\n"


class CheckUpdateTests(unittest.TestCase):
    def setUp(self):
        self.template_text = (ROOT / "srcpkgs/ayugram-desktop/template").read_text(encoding="utf-8")
        self.deps = check_update.parse_dep_versions(
            (ROOT / "srcpkgs/ayugram-desktop/dep_versions").read_text(encoding="utf-8")
        )
        self.cur_commits = {
            tpl_var: check_update.read_template_field(self.template_text, tpl_var)
            for _name, tpl_var, _py_var, _repo in check_update.RUST_DEPS
        }

    def test_extract_void_dep_versions(self):
        index = {
            "aaa": {"run_depends": ["qt6-core>=0"]},
            "abseil-cpp": {"pkgver": "abseil-cpp-20250512.1_1"},
            "ada": {"pkgver": "ada-3.4.4_1"},
            "libavcodec6": {"pkgver": "libavcodec6-6.1.6_5"},
            "libprotobuf-lite": {"pkgver": "libprotobuf-lite-36.2_1"},
            "libtd": {"pkgver": "libtd-1.8.66_1"},
            "qt6-core": {"pkgver": "qt6-core-6.11.2_1"},
        }
        got = check_update.extract_void_dep_versions(make_repodata_zst(index), sorted(self.deps))
        self.assertEqual(got["qt6-core"], "6.11.2")
        self.assertEqual(got["abseil-cpp"], "20250512.1")
        self.assertEqual(got["libprotobuf-lite"], "36.2")

    def test_extract_void_dep_versions_rejects_bad_data(self):
        with self.assertRaises(ValueError):
            check_update.extract_void_dep_versions(b"not-zstd", ["qt6-core"])
        bad_index = {"qt6-core": {"pkgver": "qt6-core-6x11x2_1"}}
        with self.assertRaises(ValueError):
            check_update.extract_void_dep_versions(make_repodata_zst(bad_index), ["qt6-core"])
        with self.assertRaises(ValueError):
            check_update.extract_void_dep_versions(make_repodata_zst({}), ["qt6-core"])

    def test_parse_upstream_release(self):
        sha = "a" * 64
        payload = {
            "tag_name": "v7.6.1",
            "assets": [
                {
                    "name": "AyuGramDesktop-7.6.1-full.tar.gz",
                    "browser_download_url": "https://github.com/AyuGram/AyuGramDesktop/releases/download/v7.6.1/AyuGramDesktop-7.6.1-full.tar.gz",
                    "digest": f"sha256:{sha}",
                }
            ],
        }
        self.assertEqual(check_update.parse_upstream_release(payload)[0], "7.6.1")
        self.assertEqual(check_update.parse_upstream_release(payload)[2], sha)

        payload_no_asset = {"tag_name": "v7.6.1", "assets": []}
        with self.assertRaises(ValueError):
            check_update.parse_upstream_release(payload_no_asset)

        payload_bad_tag = {"tag_name": None, "assets": []}
        with self.assertRaises(ValueError):
            check_update.parse_upstream_release(payload_bad_tag)

    def test_compute_updates_noop(self):
        new_tpl, new_deps, info = check_update.compute_updates(
            template_text=self.template_text,
            current_deps=self.deps,
            latest_deps=dict(self.deps),
            upstream_version=check_update.read_template_field(self.template_text, "version"),
            upstream_tarball_url="https://example.invalid/src.tar.gz",
            upstream_sha256="0" * 64,
        )
        self.assertFalse(info["changed"])
        self.assertEqual(new_tpl, self.template_text)
        self.assertEqual(new_deps, self.deps)

    def test_compute_updates_dep_bump_and_idempotence(self):
        bumped = dict(self.deps)
        bumped["libprotobuf-lite"] = "37.0"
        tpl1, deps1, info1 = check_update.compute_updates(
            template_text=self.template_text,
            current_deps=self.deps,
            latest_deps=bumped,
            upstream_version=check_update.read_template_field(self.template_text, "version"),
            upstream_tarball_url="https://example.invalid/src.tar.gz",
            upstream_sha256="0" * 64,
        )
        self.assertTrue(info1["changed"])
        self.assertEqual(info1["revision"], 2)
        self.assertIn("revision=2\n", tpl1)
        self.assertEqual(deps1["libprotobuf-lite"], "37.0")

        _tpl2, _deps2, info2 = check_update.compute_updates(
            template_text=tpl1,
            current_deps=deps1,
            latest_deps=bumped,
            upstream_version=check_update.read_template_field(tpl1, "version"),
            upstream_tarball_url="https://example.invalid/src.tar.gz",
            upstream_sha256="0" * 64,
        )
        self.assertFalse(info2["changed"])

    def test_compute_updates_upstream_resets_revision_and_updates_rust_pin(self):
        bumped_deps = dict(self.deps)
        bumped_deps["qt6-core"] = "6.12.0"
        new_commits = dict(self.cur_commits)
        new_commits["_tlottie_commit"] = "b" * 40
        new_tlottie_sha256 = "c" * 64
        new_src_sha256 = "d" * 64
        fetched_urls: list[str] = []

        def fake_sha256(url: str) -> str:
            fetched_urls.append(url)
            return new_tlottie_sha256

        new_tpl, new_deps, info = check_update.compute_updates(
            template_text=self.template_text,
            current_deps=self.deps,
            latest_deps=bumped_deps,
            upstream_version="7.7.0",
            upstream_tarball_url="https://example.invalid/src.tar.gz",
            upstream_sha256=new_src_sha256,
            fetch_prepare_fn=lambda _ver: make_prepare_py(new_commits),
            fetch_sha256_fn=fake_sha256,
        )
        self.assertTrue(info["changed"])
        self.assertEqual(info["version"], "7.7.0")
        self.assertEqual(info["revision"], 1)
        self.assertEqual(new_deps["qt6-core"], "6.12.0")
        self.assertEqual(len(fetched_urls), 1)
        self.assertIn("dkaraush/tlottie/archive/" + "b" * 40, fetched_urls[0])
        checksums = check_update.read_template_checksums(new_tpl)
        self.assertEqual(checksums[0], new_src_sha256)
        self.assertEqual(checksums[1], new_tlottie_sha256)

    def test_compute_updates_sync_rust_unchanged_version(self):
        new_commits = dict(self.cur_commits)
        new_commits["_tmath_commit"] = "e" * 40
        new_tpl, _deps, info = check_update.compute_updates(
            template_text=self.template_text,
            current_deps=self.deps,
            latest_deps=dict(self.deps),
            upstream_version=check_update.read_template_field(self.template_text, "version"),
            upstream_tarball_url="https://example.invalid/src.tar.gz",
            upstream_sha256="0" * 64,
            sync_rust=True,
            fetch_prepare_fn=lambda _ver: make_prepare_py(new_commits),
            fetch_sha256_fn=lambda _url: "f" * 64,
        )
        self.assertTrue(info["changed"])
        self.assertEqual(info["revision"], 2)
        self.assertEqual(check_update.read_template_checksums(new_tpl)[5], "f" * 64)


class DepsGuardTests(unittest.TestCase):
    def run_hook(self, marker_content: str, pkgs: dict[str, str]):
        with tempfile.TemporaryDirectory() as tmp:
            pkg_dir = Path(tmp) / "ayugram-desktop"
            pkg_dir.mkdir(parents=True)
            (pkg_dir / "dep_versions").write_text(marker_content, encoding="utf-8")
            hook_text = (ROOT / "scripts/ayugram-deps-guard.sh").read_text(encoding="utf-8")
            lines = [f'    {k}) echo "{v}" ;;' for k, v in pkgs.items()]
            shim = (
                "msg_error() { printf '%b' \"$1\" >&2; exit 1; }\n"
                "msg_normal() { printf '%b' \"$1\"; }\n"
                "xbps-query() {\n"
                "  [ \"$1\" = -r ] && [ \"$3\" = -p ] && [ \"$4\" = pkgver ] || exit 99\n"
                "  case \"$5\" in\n"
                + "\n".join(lines)
                + "\n    *) return 1 ;;\n"
                "  esac\n"
                "}\n"
            )
            return subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", shim + hook_text + "\nhook"],
                env={
                    **os.environ,
                    "pkgname": "ayugram-desktop",
                    "XBPS_MASTERDIR": "/",
                    "XBPS_SRCPKGDIR": tmp,
                },
                capture_output=True,
                text=True,
            )

    def test_guard_cases(self):
        ok_pkgs = {
            "abseil-cpp": "abseil-cpp-20250512.1_1",
            "ada": "ada-3.4.4_1",
            "libavcodec6": "libavcodec6-6.1.6_5",
            "libprotobuf-lite": "libprotobuf-lite-36.2_1",
            "libtd": "libtd-1.8.66_1",
            "qt6-core": "qt6-core-6.11.2_9",
        }
        marker = (ROOT / "srcpkgs/ayugram-desktop/dep_versions").read_text(encoding="utf-8")
        res = self.run_hook(marker, ok_pkgs)
        self.assertEqual(res.returncode, 0, res.stderr)

        mismatch = dict(ok_pkgs, **{"libprotobuf-lite": "libprotobuf-lite-35.1_1"})
        self.assertNotEqual(self.run_hook(marker, mismatch).returncode, 0)

        missing = dict(ok_pkgs)
        del missing["qt6-core"]
        self.assertNotEqual(self.run_hook(marker, missing).returncode, 0)

        self.assertNotEqual(self.run_hook("# only comments\n", ok_pkgs).returncode, 0)


class PublishReleaseTests(unittest.TestCase):
    def test_collect_assets_unsigned_and_signed(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            pkg = out / "ayugram-desktop-7.6.0_1.x86_64.xbps"
            pkg.write_bytes(b"xbps")
            sums = out / "SHA256SUMS"
            sums.write_text("abc  ayugram-desktop-7.6.0_1.x86_64.xbps\n", encoding="utf-8")
            self.assertEqual([p.name for p in publish_release.collect_assets(out)], [pkg.name, "SHA256SUMS"])

            sig = out / f"{pkg.name}.sig2"
            sig.write_bytes(b"sig")
            self.assertEqual(
                [p.name for p in publish_release.collect_assets(out)],
                [pkg.name, sig.name, "SHA256SUMS"],
            )

            extra = out / "other-1.0_1.x86_64.xbps"
            extra.write_bytes(b"dup")
            with self.assertRaises(ValueError):
                publish_release.collect_assets(out)


class RepoConventionsTests(unittest.TestCase):
    def test_template_and_supporting_files(self):
        tpl = (ROOT / "srcpkgs/ayugram-desktop/template").read_text(encoding="utf-8")
        self.assertNotIn("libboost_regex", tpl)
        self.assertNotIn("8845d9d45ac754400e19cc2c706dba70a16ef0d5", tpl)
        self.assertIn('build_helper="qemu gir rust"', tpl)
        self.assertIn('build_wrksrc="AyuGramDesktop-${version}-full"', tpl)
        self.assertIn("-DTDESKTOP_CARGO=/usr/bin/cargo", tpl)
        self.assertIn("-DDESKTOP_APP_USE_PACKAGED_FONTS=ON", tpl)

        distfiles_match = re.search(r'^distfiles="([^"]+)"', tpl, re.MULTILINE)
        self.assertIsNotNone(distfiles_match)
        distfiles = [line.strip() for line in distfiles_match.group(1).splitlines() if line.strip()]
        checksums = check_update.read_template_checksums(tpl)
        self.assertEqual(len(distfiles), len(checksums))
        self.assertEqual(len(distfiles), 1 + len(check_update.RUST_DEPS))

        self.assertTrue((ROOT / "srcpkgs/ayugram-desktop/files/tdesktop-rust.lib.rs").is_file())
        self.assertTrue((ROOT / "srcpkgs/ayugram-desktop/patches/fix-musl-x32-syscall-bit.patch").is_file())
        self.assertTrue((ROOT / "srcpkgs/ayugram-desktop/patches/widget-helper-cross.patch").is_file())

    def test_circleci_config_and_no_github_actions(self):
        self.assertFalse((ROOT / ".github/workflows").exists())
        cfg_text = (ROOT / ".circleci/config.yml").read_text(encoding="utf-8")
        cfg = yaml.safe_load(cfg_text)
        self.assertEqual(cfg["version"], 2.1)
        self.assertNotIn("musl", cfg_text)
        self.assertNotIn("binaries", cfg_text)
        self.assertNotIn("git add -A", cfg_text)
        self.assertNotIn("source /tmp/", cfg_text)
        for job in cfg["jobs"].values():
            for step in job.get("steps", []):
                if isinstance(step, dict) and "run" in step:
                    cmd = step["run"]["command"] if isinstance(step["run"], dict) else step["run"]
                    self.assertNotIn("nproc", cmd)

        build_job = cfg["jobs"]["build_and_release"]
        self.assertEqual(build_job["docker"][0]["image"], "ghcr.io/void-linux/void-glibc-full:latest")
        # Bootstrap tools step must run with /bin/sh before checkout (dash-safe).
        steps = build_job["steps"]
        self.assertEqual(steps[0]["run"]["shell"], "/bin/sh -eu")
        self.assertEqual(steps[1], "checkout")

        ci_jobs = cfg["workflows"]["ci-build"]["jobs"]
        build_entry = next(j["build_and_release"] for j in ci_jobs if isinstance(j, dict) and "build_and_release" in j)
        self.assertEqual(build_entry["requires"], ["test"])
        self.assertEqual(build_entry["filters"]["branches"]["only"], "main")


if __name__ == "__main__":
    unittest.main()
