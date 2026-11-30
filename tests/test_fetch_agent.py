"""Tests for agents.fetch_agent using a local HTTP server (no internet)."""
from __future__ import annotations

import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agents import fetch_agent as fa

PDF = b"%PDF-1.4\n%fake test document\n"
GATE = b"<html><body>Are you 18 years of age or older?</body></html>"
JSON_DOC = b'{"docs": 8175}\n'
STATE = {"ratelimit_hits": 0}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body=b"", ctype="application/pdf", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = self.path
        if p == "/robots.txt":
            self._send(200, b"User-agent: *\nDisallow: /private/\n", "text/plain")
        elif p == "/ok.pdf":
            self._send(200, PDF)
        elif p == "/gate.pdf":
            self._send(200, GATE, "text/html")
        elif p == "/notpdf.pdf":
            self._send(200, b"hello world", "application/octet-stream")
        elif p == "/forbidden.pdf":
            self._send(403, b"<html>Access Denied</html>", "text/html")
        elif p == "/private/x.pdf":
            self._send(200, PDF)
        elif p == "/limited.pdf":
            STATE["ratelimit_hits"] += 1
            if STATE["ratelimit_hits"] == 1:
                self._send(429, b"slow down", "text/plain", {"Retry-After": "0"})
            else:
                self._send(200, PDF)
        elif p == "/redir.pdf":
            self._send(302, b"", "text/plain", {"Location": "http://evil.example/x.pdf"})
        elif p == "/cookie.pdf":
            if "ok=1" in (self.headers.get("Cookie") or ""):
                self._send(200, PDF)
            else:
                self._send(200, GATE, "text/html")
        elif p == "/metadata/item1":
            sha1 = hashlib.sha1(PDF).hexdigest()
            body = json.dumps({"files": [
                {"name": "a b.pdf", "size": str(len(PDF)), "md5": hashlib.md5(PDF).hexdigest(), "sha1": sha1},
                {"name": "bad.pdf", "size": "1", "sha1": "0" * 40},
                {"name": "__ia_thumb.jpg", "size": "1"},
            ]}).encode()
            self._send(200, body, "application/json")
        elif p in ("/download/item1/a%20b.pdf", "/download/item1/bad.pdf"):
            self._send(200, PDF)
        elif p == "/epstein-docs/epstein-docs.github.io/main/processing_index.json":
            self._send(200, JSON_DOC, "application/json")
        else:
            self._send(404, b"nope", "text/plain")


@pytest.fixture(scope="module")
def base():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


@pytest.fixture
def fx(tmp_path, base):
    return fa.Fetcher(
        tmp_path,
        allowed_hosts=("127.0.0.1",),
        min_delay=0,
        ia_base=base,
        gh_raw_base=base,
        max_retries=2,
    )


def test_fetch_writes_file_and_provenance(fx, base, tmp_path):
    rec = fx.fetch(base + "/ok.pdf", source_id="t")
    assert (tmp_path / "ok.pdf").read_bytes() == PDF
    assert rec["sha256"] == hashlib.sha256(PDF).hexdigest()
    side = json.loads((tmp_path / "ok.pdf.provenance.json").read_text())
    assert side["url"].endswith("/ok.pdf") and side["source_id"] == "t"
    assert "Cookie" not in json.dumps(side)
    assert fa.verify_download(tmp_path / "ok.pdf")["ok"] is True


def test_verify_detects_tampering(fx, base, tmp_path):
    fx.fetch(base + "/ok.pdf")
    (tmp_path / "ok.pdf").write_bytes(PDF + b"x")
    assert fa.verify_download(tmp_path / "ok.pdf")["ok"] is False


def test_html_gate_raises_human_action(fx, base, tmp_path):
    with pytest.raises(fa.HumanActionRequired) as ei:
        fx.fetch(base + "/gate.pdf")
    assert "mirror" in ei.value.instructions or "browser" in ei.value.instructions
    assert not (tmp_path / "gate.pdf").exists()


def test_403_raises_human_action_not_retry_loop(fx, base):
    with pytest.raises(fa.HumanActionRequired):
        fx.fetch(base + "/forbidden.pdf")


def test_non_pdf_body_rejected(fx, base):
    with pytest.raises(fa.HumanActionRequired):
        fx.fetch(base + "/notpdf.pdf")


def test_robots_disallow(fx, base):
    with pytest.raises(fa.RobotsDisallowed):
        fx.fetch(base + "/private/x.pdf")


def test_429_is_retried_with_backoff(fx, base):
    STATE["ratelimit_hits"] = 0
    assert fx.fetch(base + "/limited.pdf")["http_status"] == 200


def test_host_allowlist_and_redirect_check(fx, base):
    with pytest.raises(fa.HostNotAllowed):
        fx.fetch("https://example.com/x.pdf")
    with pytest.raises(fa.HostNotAllowed):
        fx.fetch(base + "/redir.pdf")
    with pytest.raises(fa.HostNotAllowed):
        fx.fetch("file:///etc/passwd")


def test_operator_cookie_is_sent_but_not_stored(tmp_path, base):
    f = fa.Fetcher(tmp_path, allowed_hosts=("127.0.0.1",), min_delay=0, cookies={"127.0.0.1": "ok=1"})
    f.fetch(base + "/cookie.pdf")
    assert "ok=1" not in (tmp_path / "cookie.pdf.provenance.json").read_text()
    with pytest.raises(fa.HumanActionRequired):
        fa.Fetcher(tmp_path / "n", allowed_hosts=("127.0.0.1",), min_delay=0).fetch(base + "/cookie.pdf")


def test_expected_hash_mismatch_removes_download(fx, base, tmp_path):
    with pytest.raises(fa.HashMismatch):
        fx.fetch(base + "/ok.pdf", expected={"sha256": "0" * 64})
    assert not (tmp_path / "ok.pdf").exists() and not (tmp_path / "ok.pdf.part").exists()


def test_archive_org_list_and_verified_get(fx, tmp_path):
    names = [f["name"] for f in fx.ia_list("item1")]
    assert names == ["a b.pdf", "bad.pdf"]
    rec = fx.ia_get("item1", "a b.pdf")
    assert rec["publisher_hash"]["verified"] is True and rec["source_id"] == "archive.org:item1"
    with pytest.raises(fa.HashMismatch):
        fx.ia_get("item1", "bad.pdf")
    with pytest.raises(fa.FetchError):
        fx.ia_get("item1", "missing.pdf")
    with pytest.raises(fa.FetchError):
        fx.ia_list("../etc")


def test_github_raw_get_and_derived_flag(fx, tmp_path):
    sha = hashlib.sha256(JSON_DOC).hexdigest()
    rec = fx.github_raw_get("epstein-docs", "processing_index.json", expected_sha256=sha)
    assert rec["derived"] is True
    assert rec["source_id"] == "github:epstein-docs/epstein-docs.github.io@main"
    assert rec["publisher_hash"]["verified"] is True
    assert (tmp_path / "processing_index.json").read_bytes() == JSON_DOC
    with pytest.raises(fa.FetchError):
        fx.github_raw_get("epstein-docs", "../secret")


def test_filename_sanitised(fx, base, tmp_path):
    fx.fetch(base + "/ok.pdf", name="../../evil name.pdf")
    assert (tmp_path / "evil_name.pdf").exists()


def test_doj_url_format():
    assert fa.doj_url(7, 9654) == "https://www.justice.gov/epstein/files/DataSet%207/EFTA00009654.pdf"


def test_cli_verify_and_sources(fx, base, tmp_path, capsys):
    fx.fetch(base + "/ok.pdf")
    assert fa._cli(["verify", str(tmp_path / "ok.pdf")]) == 0
    assert fa._cli(["sources"]) == 0
