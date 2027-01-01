"""Run with: python3 -m unittest discover -s tests -v (requires PyYAML, bash, zstd, jq, openssl)."""

from __future__ import annotations

import base64
import io
import os
from pathlib import Path
import plistlib
import re
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import check_update  # noqa: E402
import prepare_signing_key  # noqa: E402
import publish_release  # noqa: E402


def make_repodata_zst(index: dict, meta: dict | None = None) -> bytes:
    buf = io.BytesIO()
    meta_doc = meta if meta is not None else {"ignored": True}
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in (("index.plist", index), ("index-meta.plist", meta_doc)):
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

        with self.assertRaises(ValueError):
            check_update.parse_upstream_release({"tag_name": "v7.6.1", "assets": []})
        with self.assertRaises(ValueError):
            check_update.parse_upstream_release({"tag_name": None, "assets": []})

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


class SigningKeyTests(unittest.TestCase):
    def test_prepare_raw_escaped_quoted_and_base64_rsa_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.pem"
            subprocess.run(
                ["openssl", "genrsa", "-out", str(src), "2048"],
                check=True,
                capture_output=True,
            )
            raw_pem = src.read_text(encoding="ascii")
            escaped_quoted = '"' + raw_pem.replace("\n", "\\n") + '"'
            b64_pem = base64.b64encode(raw_pem.encode("ascii")).decode("ascii")

            for idx, variant in enumerate((raw_pem, escaped_quoted, b64_pem)):
                out = Path(tmp) / f"out_{idx}.pem"
                prepare_signing_key.prepare_key(variant, out, validate=True)
                mode = stat.S_IMODE(out.stat().st_mode)
                self.assertEqual(mode, 0o600)
                self.assertTrue(out.read_text(encoding="ascii").startswith("-----BEGIN"))

            bad_out = Path(tmp) / "bad.pem"
            for bad in ("", "not-a-key", base64.b64encode(b"hello").decode("ascii")):
                with self.assertRaises(ValueError):
                    prepare_signing_key.prepare_key(bad, bad_out, validate=True)
                self.assertFalse(bad_out.exists())

            enc = Path(tmp) / "enc.pem"
            subprocess.run(
                ["openssl", "genrsa", "-aes256", "-passout", "pass:secret", "-out", str(enc), "2048"],
                check=True,
                capture_output=True,
            )
            enc_out = Path(tmp) / "enc_out.pem"
            with self.assertRaises(ValueError):
                prepare_signing_key.prepare_key(enc.read_text(encoding="ascii"), enc_out, validate=True)
            self.assertFalse(enc_out.exists())


class PublishReleaseTests(unittest.TestCase):
    def test_collect_assets_requires_signed_repodata(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            pkgver = "ayugram-desktop-7.6.0_1"
            pkg = out / f"{pkgver}.x86_64.xbps"
            pkg.write_bytes(b"xbps")
            with self.assertRaises(ValueError):
                publish_release.collect_assets(out, pkgver)

            sig = out / f"{pkg.name}.sig2"
            sig.write_bytes(b"sig")
            with self.assertRaises(ValueError):
                publish_release.collect_assets(out, pkgver)

            repodata = out / "x86_64-repodata"
            repodata.write_bytes(b"repo")
            sums = out / "SHA256SUMS"
            sums.write_text("abc  x\n", encoding="utf-8")

            p, s, r, ordered = publish_release.collect_assets(out, pkgver)
            self.assertEqual((p, s, r), (pkg, sig, repodata))
            self.assertEqual([a.name for a in ordered], [pkg.name, sig.name, "x86_64-repodata", "SHA256SUMS"])

    def test_verify_repodata_and_live_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            pkgver = "ayugram-desktop-7.6.0_1"
            pkg = out / f"{pkgver}.x86_64.xbps"
            pkg.write_bytes(b"fake-xbps-bytes")
            sig = out / f"{pkg.name}.sig2"
            sig.write_bytes(b"fake-sig-bytes")
            pkg_sha = publish_release.sha256_bytes(pkg.read_bytes())

            signed_meta = {"public-key": b"pk", "signature-by": "owner/repo"}
            repodata_bytes = make_repodata_zst(
                {"ayugram-desktop": {"pkgver": pkgver, "filename-sha256": pkg_sha}},
                meta=signed_meta,
            )
            repodata = out / "x86_64-repodata"
            repodata.write_bytes(repodata_bytes)

            info = publish_release.verify_repodata_bytes(
                repodata_bytes,
                expected_pkgver=pkgver,
                expected_pkg_sha256=pkg_sha,
            )
            self.assertEqual(info, {"pkgver": pkgver, "signature_by": "owner/repo"})

            # Unsigned repodata must fail closed.
            unsigned_bytes = make_repodata_zst(
                {"ayugram-desktop": {"pkgver": pkgver, "filename-sha256": pkg_sha}},
                meta={},
            )
            with self.assertRaises(ValueError):
                publish_release.verify_repodata_bytes(
                    unsigned_bytes,
                    expected_pkgver=pkgver,
                    expected_pkg_sha256=pkg_sha,
                )

            # Live verification retries transient mismatch and passes once bytes match.
            calls = {"repo": 0}

            def fake_fetch(url: str, *, method: str = "GET", headers=None):
                if "x86_64-repodata" in url:
                    calls["repo"] += 1
                    return (200, b"stale" if calls["repo"] == 1 else repodata_bytes)
                return (206, b"f")

            verified = publish_release.verify_published_release(
                repo="owner/Ayugram4Void",
                tag="xbps-repo",
                pkg_path=pkg,
                sig_path=sig,
                repodata_path=repodata,
                expected_pkgver=pkgver,
                attempts=3,
                sleep_fn=lambda _s: None,
                fetch_fn=fake_fetch,
            )
            self.assertEqual(calls["repo"], 2)
            self.assertEqual(verified["pkgver"], pkgver)

    def test_superseded_asset_ids_and_release_body(self):
        existing = [
            {"id": 1, "name": "ayugram-desktop-7.5.4_1.x86_64.xbps"},
            {"id": 2, "name": "ayugram-desktop-7.5.4_1.x86_64.xbps.sig2"},
            {"id": 3, "name": "ayugram-desktop-7.6.0_1.x86_64.xbps"},
            {"id": 4, "name": "ayugram-desktop-7.6.0_1.x86_64.xbps.sig2"},
            {"id": 5, "name": "x86_64-repodata"},
            {"id": 6, "name": "other-tool-1.0_1.x86_64.xbps"},
        ]
        keep = {
            "ayugram-desktop-7.6.0_1.x86_64.xbps",
            "ayugram-desktop-7.6.0_1.x86_64.xbps.sig2",
            "x86_64-repodata",
        }
        pruned = publish_release.superseded_asset_ids(existing, keep)
        self.assertEqual(
            pruned,
            [
                ("ayugram-desktop-7.5.4_1.x86_64.xbps", 1),
                ("ayugram-desktop-7.5.4_1.x86_64.xbps.sig2", 2),
            ],
        )
        body = publish_release.build_release_body("bagaskara815/Ayugram4Void", "xbps-repo", "7.6.0", "1", "abc1234")
        self.assertIn("https://github.com/bagaskara815/Ayugram4Void/releases/download/xbps-repo", body)
        self.assertIn("sudo xbps-install -Syu", body)


class RepoConventionsTests(unittest.TestCase):
    def test_template_and_supporting_files(self):
        tpl = (ROOT / "srcpkgs/ayugram-desktop/template").read_text(encoding="utf-8")
        self.assertNotIn("libboost_regex", tpl)
        self.assertNotIn("8845d9d45ac754400e19cc2c706dba70a16ef0d5", tpl)
        self.assertIn('build_helper="qemu gir rust"', tpl)
        self.assertIn('build_wrksrc="AyuGramDesktop-${version}-full"', tpl)
        self.assertIn("-DTDESKTOP_CARGO=/usr/bin/cargo", tpl)
        self.assertIn("-DDESKTOP_APP_USE_PACKAGED_FONTS=ON", tpl)
        self.assertIn('export CARGO_HOME="$(readlink -f "$CARGO_HOME")"', tpl)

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
        self.assertNotIn("GITHUB_TOKEN", cfg_text)
        self.assertNotIn("git add -A", cfg_text)
        self.assertNotIn("source /tmp/", cfg_text)
        self.assertIn("GH_TOKEN", cfg_text)
        self.assertIn("XBPS_PRIVKEY", cfg_text)
        self.assertIn("xbps-rindex --sign", cfg_text)
        self.assertIn("xbps-rindex --sign-pkg", cfg_text)
        self.assertIn("--tag xbps-repo", cfg_text)
        self.assertIn("xbps-query -R", cfg_text)
        self.assertIn("openssl", cfg_text)

        for job in cfg["jobs"].values():
            for step in job.get("steps", []):
                if isinstance(step, dict) and "run" in step:
                    cmd = step["run"]["command"] if isinstance(step["run"], dict) else step["run"]
                    self.assertNotIn("nproc", cmd)

        build_job = cfg["jobs"]["build_and_release"]
        self.assertEqual(build_job["docker"][0]["image"], "ghcr.io/void-linux/void-buildroot-glibc:latest")
        steps = build_job["steps"]
        self.assertEqual(steps[0]["run"]["shell"], "/bin/sh -eu")
        self.assertNotIn("xbps-install -y bash", steps[0]["run"]["command"])
        self.assertIn("patch --version", steps[0]["run"]["command"])
        self.assertEqual(steps[1], "checkout")
        self.assertEqual(steps[2]["run"]["name"], "Preflight credentials and signing key")

        ci_jobs = cfg["workflows"]["ci-build"]["jobs"]
        build_entry = next(j["build_and_release"] for j in ci_jobs if isinstance(j, dict) and "build_and_release" in j)
        self.assertEqual(build_entry["requires"], ["test"])
        self.assertEqual(build_entry["filters"]["branches"]["only"], "main")


if __name__ == "__main__":
    unittest.main()
