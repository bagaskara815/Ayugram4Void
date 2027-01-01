#!/usr/bin/env python3
"""Normalize and validate XBPS_PRIVKEY (PEM or base64 PEM) into a 0600 file."""

from __future__ import annotations

import argparse
import base64
import os
from pathlib import Path
import re
import subprocess
import sys


def normalize_pem(raw_value: str) -> bytes:
    value = raw_value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        value = value[1:-1].strip()
    value = value.replace("\\n", "\n").replace("\\r", "").replace("\r", "")
    if not value:
        raise ValueError("XBPS_PRIVKEY is empty")

    if "BEGIN" in value:
        match = re.search(
            r"-----BEGIN ([A-Z0-9 ]+?)-----(.*?)-----END \1-----",
            value,
            re.DOTALL,
        )
        if not match:
            raise ValueError("XBPS_PRIVKEY has a PEM header without a matching footer")
        label = match.group(1)
        body = re.sub(r"\s+", "", match.group(2))
        if not body:
            raise ValueError("XBPS_PRIVKEY PEM body is empty")
        lines = [body[i : i + 64] for i in range(0, len(body), 64)]
        pem = f"-----BEGIN {label}-----\n" + "\n".join(lines) + f"\n-----END {label}-----\n"
        return pem.encode("ascii")

    compact = re.sub(r"\s+", "", value)
    try:
        decoded = base64.b64decode(compact, validate=True)
    except Exception as exc:
        raise ValueError(f"XBPS_PRIVKEY is neither PEM nor valid base64: {exc}") from exc
    if b"BEGIN" not in decoded:
        raise ValueError("XBPS_PRIVKEY base64 payload does not decode to a PEM key")
    # Normalize the decoded PEM as well (handles CRLF or odd wrapping).
    return normalize_pem(decoded.decode("ascii"))


def write_private_key(out_path: Path, pem_bytes: bytes) -> None:
    if out_path.exists():
        out_path.unlink()
    fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, pem_bytes)
    finally:
        os.close(fd)


def validate_rsa_key(key_path: Path) -> None:
    proc = subprocess.run(
        ["openssl", "rsa", "-in", str(key_path), "-passin", "pass:", "-noout"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise ValueError(
            "XBPS_PRIVKEY is not a usable unencrypted RSA private key (store raw PEM or base64 PEM)"
        )


def prepare_key(raw_value: str, out_path: Path, *, validate: bool = True) -> None:
    pem_bytes = normalize_pem(raw_value)
    write_private_key(out_path, pem_bytes)
    if validate:
        try:
            validate_rsa_key(out_path)
        except Exception:
            out_path.unlink(missing_ok=True)
            raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="Destination path for the 0600 PEM file")
    parser.add_argument("--env-var", default="XBPS_PRIVKEY")
    args = parser.parse_args(argv)

    raw_value = os.environ.get(args.env_var, "")
    if not raw_value:
        raise ValueError(f"{args.env_var} environment variable is required")

    prepare_key(raw_value, args.output, validate=True)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
