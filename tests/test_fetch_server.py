"""Tests for the fetch MCP tool dispatcher (no mcp package, no internet)."""
from __future__ import annotations

from agents import fetch_agent as fa
from mcp_servers import fetch_server as srv

from tests.test_fetch_agent import PDF, base  # noqa: F401  (fixture reuse)


def _fx(tmp_path, base):
    return fa.Fetcher(tmp_path, allowed_hosts=("127.0.0.1",), min_delay=0, ia_base=base, gh_raw_base=base)


def test_list_sources():
    r = srv.handle_tool("list_sources", {})
    assert "archive.org" in r["allowed_hosts"]
    assert r["archive_org"]["doj-ds1"] == "data-set-1"
    assert "epstein-docs" in r["github"]


def test_gate_returns_human_action_required(tmp_path, base):
    r = srv.handle_tool("fetch_url", {"url": base + "/gate.pdf"}, _fx(tmp_path, base))
    assert r["error"] == "human_action_required" and r["instructions"]


def test_ia_roundtrip_and_verify(tmp_path, base, monkeypatch):
    monkeypatch.setenv("SPECTOR_DATA_DIR", str(tmp_path))
    f = _fx(tmp_path, base)
    assert srv.handle_tool("ia_list", {"identifier": "item1"}, f)["count"] == 2
    rec = srv.handle_tool("ia_get", {"identifier": "item1", "filename": "a b.pdf"}, f)
    assert rec["publisher_hash"]["verified"] and rec["file"] == "a_b.pdf"
    assert srv.handle_tool("verify_download", {"filename": rec["file"]})["ok"] is True


def test_github_get_tool(tmp_path, base, monkeypatch):
    monkeypatch.setenv("SPECTOR_DATA_DIR", str(tmp_path))
    f = _fx(tmp_path, base)
    rec = srv.handle_tool("github_get", {"source": "epstein-docs", "path": "processing_index.json"}, f)
    assert rec["derived"] is True and rec["file"] == "processing_index.json"


def test_errors_are_returned_not_raised(tmp_path, base, monkeypatch):
    monkeypatch.setenv("SPECTOR_DATA_DIR", str(tmp_path))
    f = _fx(tmp_path, base)
    assert "error" in srv.handle_tool("fetch_url", {"url": "https://example.com/x.pdf"}, f)
    assert "error" in srv.handle_tool("verify_download", {"filename": "../../etc/passwd"})
    assert "error" in srv.handle_tool("nope", {}, f)
