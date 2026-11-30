"""Tests for agents.file_verify and the MCP tool dispatcher (no mcp package needed)."""
from __future__ import annotations

import hashlib
import json
import os

import pytest

from agents import file_verify as fv


@pytest.fixture
def tree(tmp_path):
    (tmp_path / "a.txt").write_text("hello\n")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.py").write_text("one\ntwo\nthree\n")
    (tmp_path / ".env").write_text("SECRET=1\n")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("x")
    return tmp_path


def test_digests_match_known_values():
    d = fv.digests(b"hello\n")
    assert d["sha256"] == hashlib.sha256(b"hello\n").hexdigest()
    assert d["git_blob_sha"] == "ce013625030ba8dba906f756967f9e9ca394464a"
    assert d["size"] == 6


def test_read_verified_with_matching_hash(tree):
    sha = hashlib.sha256(b"hello\n").hexdigest()
    r = fv.read_verified(tree, "a.txt", expected_sha256=sha)
    assert r["verified"] is True and r["content"] == "hello\n"


def test_read_verified_without_pin_reports_none(tree):
    assert fv.read_verified(tree, "a.txt")["verified"] is None


def test_read_verified_mismatch_raises(tree):
    with pytest.raises(fv.VerificationError, match="mismatch"):
        fv.read_verified(tree, "a.txt", expected_sha256="0" * 64)


def test_line_range_keeps_whole_file_digest(tree):
    r = fv.read_verified(tree, "sub/b.py", start_line=2, end_line=3)
    assert r["content"] == "two\nthree\n"
    assert r["total_lines"] == 3 and r["start_line"] == 2 and r["end_line"] == 3
    assert r["sha256"] == hashlib.sha256(b"one\ntwo\nthree\n").hexdigest()


def test_invalid_line_range(tree):
    with pytest.raises(fv.VerificationError):
        fv.read_verified(tree, "a.txt", start_line=3, end_line=1)


def test_traversal_and_absolute_paths_rejected(tree):
    with pytest.raises(fv.PathEscapeError):
        fv.read_verified(tree, "../outside.txt")
    with pytest.raises(fv.PathEscapeError):
        fv.read_verified(tree, "/etc/passwd")


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlinks unsupported")
def test_symlink_escape_rejected(tree, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside") / "x.txt"
    outside.write_text("nope")
    try:
        os.symlink(outside, tree / "link.txt")
    except OSError:
        pytest.skip("cannot create symlink")
    with pytest.raises(fv.PathEscapeError):
        fv.read_verified(tree, "link.txt")


def test_secret_and_git_access_denied(tree):
    with pytest.raises(fv.VerificationError):
        fv.read_verified(tree, ".env")
    with pytest.raises(fv.VerificationError):
        fv.read_verified(tree, ".git/config")


def test_size_cap_and_binary(tree):
    (tree / "big.txt").write_text("x" * 100)
    with pytest.raises(fv.VerificationError, match="exceeds"):
        fv.read_verified(tree, "big.txt", max_bytes=10)
    (tree / "bin.dat").write_bytes(b"\xff\xfe\x00\x80")
    with pytest.raises(fv.VerificationError, match="UTF-8"):
        fv.read_verified(tree, "bin.dat")


def test_list_files_hides_secrets_and_vcs(tree):
    paths = {f["path"] for f in fv.list_files(tree)}
    assert paths == {"a.txt", "sub/b.py"}
    assert {f["path"] for f in fv.list_files(tree, pattern="*.py")} == {"sub/b.py"}


def test_manifest_roundtrip_and_detection(tree):
    m = fv.build_manifest(tree)
    assert m["file_count"] == 2
    assert fv.verify_manifest(tree, m)["ok"] is True

    (tree / "a.txt").write_text("changed\n")
    (tree / "new.txt").write_text("n")
    (tree / "sub" / "b.py").unlink()
    r = fv.verify_manifest(tree, m)
    assert r["ok"] is False
    assert r["modified"] == ["a.txt"]
    assert r["extra"] == ["new.txt"]
    assert r["missing"] == ["sub/b.py"]


def test_tampered_manifest_detected(tree):
    m = fv.build_manifest(tree)
    m["files"]["a.txt"]["sha256"] = "0" * 64
    r = fv.verify_manifest(tree, m)
    assert r["manifest_self_hash_ok"] is False and r["ok"] is False


def test_manifest_excludes_itself(tree):
    (tree / fv.MANIFEST_NAME).write_text(json.dumps(fv.build_manifest(tree)))
    assert fv.MANIFEST_NAME not in fv.build_manifest(tree)["files"]


def test_cli_manifest_then_verify(tree, tmp_path_factory):
    out = tmp_path_factory.mktemp("m") / "m.json"
    assert fv._cli(["manifest", "--root", str(tree), "--out", str(out)]) == 0
    assert fv._cli(["verify", "--root", str(tree), "--manifest", str(out)]) == 0
    (tree / "a.txt").write_text("tampered")
    assert fv._cli(["verify", "--root", str(tree), "--manifest", str(out)]) == 1


def test_mcp_dispatcher(tree, monkeypatch):
    from mcp_servers import file_verify_server as srv

    monkeypatch.setenv("SPECTOR_READ_ROOT", str(tree))
    assert srv.handle_tool("hash_file", {"path": "a.txt"})["size"] == 6
    assert srv.handle_tool("read_file", {"path": "a.txt"})["content"] == "hello\n"
    assert "error" in srv.handle_tool("read_file", {"path": "../x"})
    assert "error" in srv.handle_tool("read_file", {"path": ".env"})
    assert "error" in srv.handle_tool("nope", {})
    assert srv.handle_tool("list_files", {})["count"] == 2
