"""
SPECTOR verifiable file access.

Sandboxed, read-only file reading where every read returns cryptographic
digests so a caller can prove which bytes it saw:

- sha256 of the exact bytes returned (computed from the same buffer that is
  decoded, so there is no read/hash race)
- git blob SHA-1, comparable with the ``sha`` field GitHub's contents API
  reports (note: differs from the working tree if autocrlf rewrites endings)
- optional ``expected_sha256`` pinning: the read fails on mismatch
- a JSON manifest (``MANIFEST.sha256.json``) with a self-hash, plus
  ``verify_manifest`` reporting modified / missing / extra files

CLI:
    python -m agents.file_verify manifest [--root .] [--out MANIFEST.sha256.json]
    python -m agents.file_verify verify   [--root .] [--manifest MANIFEST.sha256.json]
    python -m agents.file_verify hash PATH [--root .]
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any, Optional

MAX_READ_BYTES = 5 * 1024 * 1024
MANIFEST_NAME = "MANIFEST.sha256.json"

_SECRET_PATTERNS = (".env", ".env.local", ".env.*.local", "*.pem", "*.key", "id_rsa*")
_SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules", ".mypy_cache", ".ruff_cache"}
_SKIP_FILES = ("*.pyc", "*.sqlite", "*.sqlite3", MANIFEST_NAME)


class VerificationError(Exception):
    """Raised when a read or verification cannot be completed safely."""


class PathEscapeError(VerificationError):
    """Raised when a path resolves outside the configured root."""


def _parts(rel: str) -> list[str]:
    return [p for p in rel.replace("\\", "/").split("/") if p]


def _is_secret(rel: str) -> bool:
    name = _parts(rel)[-1] if _parts(rel) else ""
    return any(fnmatch.fnmatch(name, pat) for pat in _SECRET_PATTERNS)


def _in_skipped_dir(rel: str) -> bool:
    return any(p in _SKIP_DIRS for p in _parts(rel)[:-1]) or (
        bool(_parts(rel)) and _parts(rel)[0] in _SKIP_DIRS
    )


def _is_skipped(rel: str) -> bool:
    name = _parts(rel)[-1] if _parts(rel) else ""
    return (
        _is_secret(rel)
        or _in_skipped_dir(rel)
        or any(fnmatch.fnmatch(name, pat) for pat in _SKIP_FILES)
    )


def digests(data: bytes) -> dict[str, Any]:
    """Return sha256, git blob sha and size for ``data``."""
    blob = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()  # noqa: S324 - git compat
    return {"sha256": hashlib.sha256(data).hexdigest(), "git_blob_sha": blob, "size": len(data)}


def resolve_safe(root: str | os.PathLike, rel: str) -> Path:
    """Resolve ``rel`` under ``root``; reject escapes, symlink escapes and secrets."""
    root_p = Path(root).resolve()
    if not rel or "\0" in rel:
        raise VerificationError("invalid path")
    target = (root_p / rel).resolve()
    if target != root_p and not target.is_relative_to(root_p):
        raise PathEscapeError(f"path escapes root: {rel}")
    rel_posix = target.relative_to(root_p).as_posix()
    if _is_secret(rel_posix):
        raise VerificationError(f"access to secret-like file denied: {rel_posix}")
    if _in_skipped_dir(rel_posix):
        raise VerificationError(f"access to excluded directory denied: {rel_posix}")
    return target


def digest_file(root: str | os.PathLike, rel: str) -> dict[str, Any]:
    """Digest a file under ``root`` without returning its content."""
    path = resolve_safe(root, rel)
    if not path.is_file():
        raise VerificationError(f"not a file: {rel}")
    if path.stat().st_size > MAX_READ_BYTES:
        raise VerificationError(f"file exceeds {MAX_READ_BYTES} bytes: {rel}")
    return {"path": Path(rel).as_posix(), **digests(path.read_bytes())}


def read_verified(
    root: str | os.PathLike,
    rel: str,
    expected_sha256: Optional[str] = None,
    start_line: int = 1,
    end_line: Optional[int] = None,
    max_bytes: int = MAX_READ_BYTES,
) -> dict[str, Any]:
    """Read a UTF-8 text file (optionally a line range) with proof of content.

    Digests always cover the *whole file*; ``verified`` is True/False when
    ``expected_sha256`` is given (mismatch raises) and None otherwise.
    """
    path = resolve_safe(root, rel)
    if not path.is_file():
        raise VerificationError(f"not a file: {rel}")
    if path.stat().st_size > max_bytes:
        raise VerificationError(f"file exceeds {max_bytes} bytes: {rel}")

    data = path.read_bytes()
    info = digests(data)
    verified: Optional[bool] = None
    if expected_sha256 is not None:
        verified = info["sha256"] == expected_sha256.lower().strip()
        if not verified:
            raise VerificationError(
                f"sha256 mismatch for {rel}: expected {expected_sha256}, got {info['sha256']}"
            )
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise VerificationError(f"not valid UTF-8 text: {rel}") from exc

    lines = text.splitlines(keepends=True)
    if start_line < 1 or (end_line is not None and end_line < start_line):
        raise VerificationError("invalid line range")
    selected = lines[start_line - 1 : end_line]
    return {
        "path": Path(rel).as_posix(),
        **info,
        "verified": verified,
        "total_lines": len(lines),
        "start_line": start_line,
        "end_line": start_line + len(selected) - 1 if selected else start_line - 1,
        "content": "".join(selected),
    }


def list_files(
    root: str | os.PathLike, rel: str = ".", pattern: str = "*", limit: int = 200
) -> list[dict[str, Any]]:
    """List non-secret files beneath ``rel`` (recursive), sorted by path."""
    root_p = Path(root).resolve()
    base = (root_p / rel).resolve()
    if base != root_p and not base.is_relative_to(root_p):
        raise PathEscapeError(f"path escapes root: {rel}")
    out: list[dict[str, Any]] = []
    for path in _walk(root_p, base):
        rel_posix = path.relative_to(root_p).as_posix()
        if fnmatch.fnmatch(path.name, pattern):
            out.append({"path": rel_posix, "size": path.stat().st_size})
            if len(out) >= limit:
                break
    return out


def _walk(root_p: Path, base: Path):
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for name in sorted(filenames):
            full = Path(dirpath) / name
            if full.is_symlink() or not full.is_file():
                continue
            rel = full.relative_to(root_p).as_posix()
            if _is_skipped(rel):
                continue
            yield full


def _canonical(files: dict[str, Any]) -> bytes:
    return json.dumps(files, sort_keys=True, separators=(",", ":")).encode("utf-8")


def build_manifest(root: str | os.PathLike) -> dict[str, Any]:
    """Hash every eligible file under ``root`` into a self-hashed manifest."""
    root_p = Path(root).resolve()
    files: dict[str, Any] = {}
    for path in _walk(root_p, root_p):
        info = digests(path.read_bytes())
        files[path.relative_to(root_p).as_posix()] = info
    return {
        "version": 1,
        "algorithm": "sha256",
        "file_count": len(files),
        "files": files,
        "manifest_sha256": hashlib.sha256(_canonical(files)).hexdigest(),
    }


def verify_manifest(root: str | os.PathLike, manifest: dict[str, Any]) -> dict[str, Any]:
    """Compare the tree under ``root`` with ``manifest``."""
    files = manifest.get("files", {})
    self_ok = hashlib.sha256(_canonical(files)).hexdigest() == manifest.get("manifest_sha256")
    current = build_manifest(root)["files"]
    missing = sorted(set(files) - set(current))
    extra = sorted(set(current) - set(files))
    modified = sorted(
        p for p in set(files) & set(current) if files[p]["sha256"] != current[p]["sha256"]
    )
    return {
        "ok": self_ok and not (missing or extra or modified),
        "manifest_self_hash_ok": self_ok,
        "checked": len(files),
        "missing": missing,
        "extra": extra,
        "modified": modified,
    }


def _cli(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="agents.file_verify")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("manifest", "verify", "hash"):
        p = sub.add_parser(name)
        p.add_argument("--root", default=".")
        if name == "manifest":
            p.add_argument("--out", default=MANIFEST_NAME)
        if name == "verify":
            p.add_argument("--manifest", default=MANIFEST_NAME)
        if name == "hash":
            p.add_argument("path")
    args = parser.parse_args(argv)

    try:
        if args.cmd == "manifest":
            manifest = build_manifest(args.root)
            Path(args.out).write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
            print(f"wrote {args.out}: {manifest['file_count']} files")
            return 0
        if args.cmd == "verify":
            manifest = json.loads(Path(args.manifest).read_text())
            result = verify_manifest(args.root, manifest)
            print(json.dumps(result, indent=2))
            return 0 if result["ok"] else 1
        print(json.dumps(digest_file(args.root, args.path), indent=2))
        return 0
    except (VerificationError, OSError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(_cli())
