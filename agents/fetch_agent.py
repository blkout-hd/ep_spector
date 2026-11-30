"""
SPECTOR verified fetcher -- how agents retrieve public document releases.

Design rules (deliberate):
- Prefer archival mirrors with publisher-supplied checksums (archive.org) and
  open GitHub-hosted datasets (e.g. epstein-docs/epstein-docs.github.io) over
  origin sites protected by bot defences.
- Identify honestly (fixed User-Agent), honour robots.txt, rate-limit per host,
  back off on 429/5xx, and only talk to an allow-listed set of hosts
  (redirects are re-checked on every hop).
- Never solve CAPTCHAs, spoof browsers, rotate proxies or otherwise evade
  bot protection. When an age gate / CAPTCHA / WAF block page is detected the
  fetch stops with ``HumanActionRequired`` and tells the operator what to do.
  The only credential accepted is a cookie the *operator* obtained in their own
  browser (env ``SPECTOR_DOJ_COOKIE`` for justice.gov); it is never logged or
  written to provenance.
- Every download gets a ``<file>.provenance.json`` sidecar (URL, final URL,
  UTC time, status, sha256/md5/sha1, publisher hash + whether it matched).
  ``verify_download`` re-hashes the file against that sidecar later.

CLI:
    python -m agents.fetch_agent sources
    python -m agents.fetch_agent ia-list IDENTIFIER
    python -m agents.fetch_agent ia-get IDENTIFIER FILE [--out data/raw]
    python -m agents.fetch_agent gh-get SOURCE_OR_REPO PATH [--ref main] [--out data/raw]
    python -m agents.fetch_agent get URL [--out data/raw]
    python -m agents.fetch_agent doj DATASET EFTA_NUMBER [--out data/raw]
    python -m agents.fetch_agent verify PATH
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

USER_AGENT = "SPECTOR-fetch/1.0 (+https://github.com/blkout-hd/ep_spector)"

ALLOWED_HOSTS = (
    "archive.org",
    "justice.gov",
    "oversight.house.gov",
    "oversightdemocrats.house.gov",
    "huggingface.co",
    "hf.co",
    "courtlistener.com",
    "sec.gov",
    "githubusercontent.com",
    "epstein-docs.github.io",
    "akanthed.github.io",
)

# Archive.org identifiers from yung-megafone/Epstein-Files public index.
IA_COLLECTIONS = {
    "doj-ds1": "data-set-1",
    "doj-ds2": "data-set-2",
    "doj-ds3": "data-set-3",
    "doj-ds4": "data-set-4",
    "doj-ds5": "data-set-5",
    "doj-ds6": "data-set-6",
    "doj-ds7": "data-set-7",
    "doj-ds8": "data-set-8",
    "doj-ds10": "data-set-10",
    "doj-ds12": "data-set-12_202601",
    "oversight-nov-2025": "oversight-committee-additional-epstein-files",
    "oversight-7th": "Epstein_Estate_Documents_-_Seventh_Production",
}

# GitHub-hosted public datasets (derived OCR/indexes; no CAPTCHA/age gate).
GITHUB_SOURCES = {
    "epstein-docs": {
        "repo": "epstein-docs/epstein-docs.github.io",
        "ref": "main",
        "derived": True,
        "files": [
            "processing_index.json",
            "processed_results.json",
            "analyses.json",
            "dedupe.json",
            "dedupe_types.json",
        ],
    },
    "epstein-files-gallery": {
        "repo": "akanthed/epstein-files-gallery",
        "ref": "main",
        "derived": True,
        "files": ["README.md"],
    },
    "epstein-files-ocr": {
        "repo": "markramm/EpsteinFiles",
        "ref": "main",
        "derived": True,
        "files": ["DOCUMENT_SOURCES.md"],
    },
    "epstein-files-index": {
        "repo": "yung-megafone/Epstein-Files",
        "ref": "main",
        "derived": True,
        "files": ["README.md"],
    },
}

HF_DATASETS = ("Nikity/Epstein-Files",)

CHALLENGE_MARKERS = (
    b"captcha",
    b"are you 18",
    b"age verification",
    b"access denied",
    b"just a moment",
    b"cf-chk",
    b"unusual traffic",
    b"verify you are human",
    b"_abck",
)
LOCAL_HOSTS = ("127.0.0.1", "localhost")


class FetchError(Exception):
    """Generic fetch failure."""


class HostNotAllowed(FetchError):
    """URL (or a redirect hop) is outside the allow-list."""


class RobotsDisallowed(FetchError):
    """robots.txt forbids fetching this URL for our user agent."""


class HashMismatch(FetchError):
    """Downloaded bytes do not match the expected checksum."""


class HumanActionRequired(FetchError):
    """A CAPTCHA / age gate / WAF block was hit; a person must act."""

    def __init__(self, url: str, reason: str):
        self.url, self.reason = url, reason
        host = urllib.parse.urlparse(url).hostname or ""
        if host.endswith("justice.gov"):
            self.instructions = (
                "Open the URL in your own browser, complete the age confirmation, copy the "
                "request Cookie header into SPECTOR_DOJ_COOKIE, then retry. Alternatively "
                "fetch the same release from the archive.org mirror (ia-list / ia-get) or "
                "GitHub dataset (gh-get)."
            )
        else:
            self.instructions = (
                "Open the URL in your own browser to confirm access is permitted, or use an "
                "archival mirror (ia-list / ia-get) or GitHub dataset (gh-get)."
            )
        super().__init__(f"{reason}: {url}")


def _host_allowed(host: str, allowed: tuple[str, ...]) -> bool:
    return any(host == h or host.endswith("." + h) for h in allowed)


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, check):
        self._check = check

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self._check(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _challenge(body: bytes) -> bool:
    low = body[:65536].lower()
    return any(m in low for m in CHALLENGE_MARKERS)


def _safe_name(name: str) -> str:
    name = re.sub(r"[^A-Za-z0-9._-]", "_", urllib.parse.unquote(name).split("/")[-1])
    return name.lstrip(".") or "download.bin"


def doj_url(dataset: int, efta_number: int) -> str:
    """Canonical justice.gov URL for an EFTA document."""
    return f"https://www.justice.gov/epstein/files/DataSet%20{int(dataset)}/EFTA{int(efta_number):08d}.pdf"


class Fetcher:
    """Polite, allow-listed, hash-verifying downloader."""

    def __init__(
        self,
        out_dir: str | os.PathLike = "data/raw",
        allowed_hosts: tuple[str, ...] = ALLOWED_HOSTS,
        min_delay: Optional[float] = None,
        respect_robots: bool = True,
        cookies: Optional[dict[str, str]] = None,
        max_bytes: int = 2 * 1024**3,
        timeout: float = 60.0,
        max_retries: int = 3,
        ia_base: str = "https://archive.org",
        gh_raw_base: str = "https://raw.githubusercontent.com",
    ):
        self.out_dir = Path(out_dir)
        self.allowed_hosts = tuple(allowed_hosts)
        self.min_delay = float(os.environ.get("SPECTOR_FETCH_DELAY", 1.0)) if min_delay is None else min_delay
        self.respect_robots = respect_robots
        self.cookies = dict(cookies or {})
        if os.environ.get("SPECTOR_DOJ_COOKIE"):
            self.cookies.setdefault("justice.gov", os.environ["SPECTOR_DOJ_COOKIE"])
        self.max_bytes, self.timeout, self.max_retries = max_bytes, timeout, max_retries
        self.ia_base = ia_base.rstrip("/")
        self.gh_raw_base = gh_raw_base.rstrip("/")
        self._opener = urllib.request.build_opener(_SafeRedirect(self._check_url))
        self._last: dict[str, float] = {}
        self._robots: dict[str, Optional[urllib.robotparser.RobotFileParser]] = {}
        self._ia_meta: dict[str, dict] = {}

    # ---- guards -------------------------------------------------------
    def _check_url(self, url: str) -> str:
        p = urllib.parse.urlparse(url)
        host = p.hostname or ""
        if p.scheme not in ("http", "https") or (p.scheme == "http" and host not in LOCAL_HOSTS):
            raise HostNotAllowed(f"scheme not allowed: {url}")
        if not _host_allowed(host, self.allowed_hosts):
            raise HostNotAllowed(f"host not allow-listed: {host}")
        return host

    def _cookie_for(self, host: str) -> Optional[str]:
        for h, c in self.cookies.items():
            if host == h or host.endswith("." + h):
                return c
        return None

    def _wait(self, host: str) -> None:
        gap = time.monotonic() - self._last.get(host, 0.0)
        if gap < self.min_delay:
            time.sleep(self.min_delay - gap)
        self._last[host] = time.monotonic()

    def _robots_ok(self, url: str) -> bool:
        p = urllib.parse.urlparse(url)
        key = f"{p.scheme}://{p.netloc}"
        if key not in self._robots:
            rp = urllib.robotparser.RobotFileParser()
            try:
                req = urllib.request.Request(key + "/robots.txt", headers={"User-Agent": USER_AGENT})
                with self._opener.open(req, timeout=self.timeout) as r:
                    rp.parse(r.read(512_000).decode("utf-8", "replace").splitlines())
                self._robots[key] = rp
            except urllib.error.HTTPError as e:
                self._robots[key] = None if (e.code in (404, 410) or 400 <= e.code < 500 and e.code not in (401, 403)) else _DENY
            except (urllib.error.URLError, OSError):
                self._robots[key] = _DENY
        rp = self._robots[key]
        return True if rp is None else rp.can_fetch(USER_AGENT, url)

    # ---- transport ----------------------------------------------------
    def _open(self, url: str):
        host = self._check_url(url)
        if self.respect_robots and not self._robots_ok(url):
            raise RobotsDisallowed(f"robots.txt disallows {url} (or could not be read); use a mirror")
        headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
        cookie = self._cookie_for(host)
        if cookie:
            headers["Cookie"] = cookie
        for attempt in range(self.max_retries + 1):
            self._wait(host)
            try:
                return self._opener.open(urllib.request.Request(url, headers=headers), timeout=self.timeout)
            except urllib.error.HTTPError as e:
                body = e.read(65536) if e.fp else b""
                if _challenge(body) or e.code in (401, 403):
                    raise HumanActionRequired(url, f"HTTP {e.code} / bot protection or age gate") from e
                retryable = e.code == 429 or 500 <= e.code < 600
                if retryable and attempt < self.max_retries:
                    ra = e.headers.get("Retry-After", "")
                    time.sleep(min(float(ra), 60) if ra.replace(".", "", 1).isdigit() else min(2**attempt, 30))
                    continue
                raise FetchError(f"HTTP {e.code} for {url}") from e
            except urllib.error.URLError as e:
                if isinstance(e.reason, HostNotAllowed):
                    raise e.reason
                if attempt < self.max_retries:
                    time.sleep(min(2**attempt, 30))
                    continue
                raise FetchError(f"network error for {url}: {e.reason}") from e
        raise FetchError(f"gave up on {url}")

    def get_json(self, url: str, limit: int = 20 * 1024 * 1024) -> Any:
        with self._open(url) as r:
            data = r.read(limit + 1)
        if len(data) > limit:
            raise FetchError("JSON response too large")
        return json.loads(data.decode("utf-8"))

    # ---- download -----------------------------------------------------
    def fetch(
        self,
        url: str,
        name: Optional[str] = None,
        expected: Optional[dict[str, str]] = None,
        expect_pdf: Optional[bool] = None,
        source_id: Optional[str] = None,
        derived: bool = False,
    ) -> dict[str, Any]:
        """Download ``url`` into out_dir; returns the provenance record.

        ``expected`` maps an algorithm (sha256/sha1/md5) to the publisher's hash.
        """
        name = _safe_name(name or urllib.parse.urlparse(url).path)
        if expect_pdf is None:
            expect_pdf = name.lower().endswith(".pdf")
        self.out_dir.mkdir(parents=True, exist_ok=True)
        dest, part = self.out_dir / name, self.out_dir / (name + ".part")

        hashers = {a: hashlib.new(a) for a in ("sha256", "sha1", "md5")}
        size = 0
        with self._open(url) as resp:
            status, final_url = resp.status, resp.geturl()
            ctype = resp.headers.get("Content-Type", "")
            first = resp.read(65536)
            if "text/html" in ctype.lower() and not name.lower().endswith((".html", ".htm")):
                raise HumanActionRequired(final_url, "received an HTML page instead of a file")
            if expect_pdf and not first.startswith(b"%PDF"):
                raise HumanActionRequired(final_url, "response is not a PDF (block page?)")
            try:
                with open(part, "wb") as fh:
                    chunk = first
                    while chunk:
                        size += len(chunk)
                        if size > self.max_bytes:
                            raise FetchError(f"exceeds max_bytes ({self.max_bytes})")
                        for h in hashers.values():
                            h.update(chunk)
                        fh.write(chunk)
                        chunk = resp.read(1 << 20)
            except BaseException:
                part.unlink(missing_ok=True)
                raise

        digest = {a: h.hexdigest() for a, h in hashers.items()}
        publisher = None
        if expected:
            algo, want = next(iter(expected.items()))
            ok = digest[algo] == want.lower().strip()
            publisher = {"algo": algo, "value": want.lower().strip(), "verified": ok}
            if not ok:
                part.unlink(missing_ok=True)
                raise HashMismatch(f"{algo} mismatch for {url}: expected {want}, got {digest[algo]}")
        os.replace(part, dest)

        record = {
            "schema": 1,
            "file": dest.name,
            "url": url,
            "final_url": final_url,
            "retrieved_at": datetime.now(timezone.utc).isoformat(),
            "http_status": status,
            "content_type": ctype,
            "size": size,
            **digest,
            "publisher_hash": publisher,
            "source_id": source_id,
            "derived": derived,
            "fetcher": USER_AGENT,
        }
        Path(str(dest) + ".provenance.json").write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
        return record

    # ---- archive.org --------------------------------------------------
    def ia_list(self, identifier: str) -> list[dict[str, Any]]:
        """Files in an archive.org item with the publisher's md5/sha1."""
        if not re.fullmatch(r"[A-Za-z0-9._-]+", identifier):
            raise FetchError("invalid archive.org identifier")
        if identifier not in self._ia_meta:
            self._ia_meta[identifier] = self.get_json(f"{self.ia_base}/metadata/{identifier}")
        files = self._ia_meta[identifier].get("files", [])
        return [
            {"name": f["name"], "size": int(f.get("size", 0) or 0), "md5": f.get("md5"), "sha1": f.get("sha1")}
            for f in files
            if f.get("name") and not f["name"].startswith("__ia_thumb")
        ]

    def ia_get(self, identifier: str, filename: str) -> dict[str, Any]:
        """Download one item file and verify it against IA's published checksum."""
        entry = next((f for f in self.ia_list(identifier) if f["name"] == filename), None)
        if entry is None:
            raise FetchError(f"{filename} not found in archive.org item {identifier}")
        expected = {"sha1": entry["sha1"]} if entry["sha1"] else ({"md5": entry["md5"]} if entry["md5"] else None)
        url = f"{self.ia_base}/download/{identifier}/{urllib.parse.quote(filename)}"
        return self.fetch(url, name=filename, expected=expected, source_id=f"archive.org:{identifier}")

    # ---- github raw datasets ------------------------------------------
    def github_raw_get(
        self,
        source_or_repo: str,
        path: str,
        ref: Optional[str] = None,
        expected_sha256: Optional[str] = None,
    ) -> dict[str, Any]:
        """Download a file from a public GitHub dataset repo via raw.githubusercontent.com."""
        entry = GITHUB_SOURCES.get(source_or_repo)
        if entry:
            repo = entry["repo"]
            ref = ref or entry["ref"]
            derived = bool(entry.get("derived", True))
        else:
            if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", source_or_repo):
                raise FetchError(f"invalid GitHub repo or source key: {source_or_repo}")
            repo = source_or_repo
            ref = ref or "main"
            derived = True
        clean_path = path.lstrip("/")
        if not clean_path or ".." in clean_path.split("/"):
            raise FetchError(f"invalid repo path: {path}")
        url = f"{self.gh_raw_base}/{repo}/{urllib.parse.quote(ref)}/{urllib.parse.quote(clean_path)}"
        expected = {"sha256": expected_sha256} if expected_sha256 else None
        return self.fetch(
            url,
            name=clean_path,
            expected=expected,
            source_id=f"github:{repo}@{ref}",
            derived=derived,
        )

    def doj_get(self, dataset: int, efta_number: int) -> dict[str, Any]:
        """Fetch from justice.gov (needs the operator's own cookie; prefer mirrors)."""
        return self.fetch(doj_url(dataset, efta_number), source_id=f"justice.gov:DS{int(dataset)}")


class _Deny:
    def can_fetch(self, *_a, **_k) -> bool:
        return False


_DENY: Any = _Deny()


def verify_download(path: str | os.PathLike) -> dict[str, Any]:
    """Re-hash a downloaded file against its provenance sidecar."""
    p = Path(path)
    sidecar = Path(str(p) + ".provenance.json")
    if not p.is_file() or not sidecar.is_file():
        return {"ok": False, "error": "file or provenance sidecar missing"}
    rec = json.loads(sidecar.read_text())
    h, size = hashlib.sha256(), 0
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
            size += len(chunk)
    ok = h.hexdigest() == rec["sha256"] and size == rec["size"]
    return {
        "ok": ok,
        "sha256": h.hexdigest(),
        "expected_sha256": rec["sha256"],
        "publisher_hash_verified": (rec.get("publisher_hash") or {}).get("verified"),
        "source_id": rec.get("source_id"),
        "derived": rec.get("derived", False),
        "retrieved_at": rec.get("retrieved_at"),
    }


def _cli(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="agents.fetch_agent")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("sources")
    p = sub.add_parser("ia-list"); p.add_argument("identifier")
    p = sub.add_parser("ia-get"); p.add_argument("identifier"); p.add_argument("file"); p.add_argument("--out", default="data/raw")
    p = sub.add_parser("gh-get"); p.add_argument("source"); p.add_argument("path"); p.add_argument("--ref", default=None); p.add_argument("--out", default="data/raw")
    p = sub.add_parser("get"); p.add_argument("url"); p.add_argument("--out", default="data/raw")
    p = sub.add_parser("doj"); p.add_argument("dataset", type=int); p.add_argument("efta", type=int); p.add_argument("--out", default="data/raw")
    p = sub.add_parser("verify"); p.add_argument("path")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "sources":
            print(json.dumps({
                "archive_org": IA_COLLECTIONS,
                "github": GITHUB_SOURCES,
                "huggingface": HF_DATASETS,
                "allowed_hosts": ALLOWED_HOSTS,
            }, indent=2))
        elif a.cmd == "ia-list":
            print(json.dumps(Fetcher().ia_list(a.identifier), indent=2))
        elif a.cmd == "ia-get":
            print(json.dumps(Fetcher(a.out).ia_get(a.identifier, a.file), indent=2))
        elif a.cmd == "gh-get":
            print(json.dumps(Fetcher(a.out).github_raw_get(a.source, a.path, ref=a.ref), indent=2))
        elif a.cmd == "get":
            print(json.dumps(Fetcher(a.out).fetch(a.url), indent=2))
        elif a.cmd == "doj":
            print(json.dumps(Fetcher(a.out).doj_get(a.dataset, a.efta), indent=2))
        else:
            res = verify_download(a.path)
            print(json.dumps(res, indent=2))
            return 0 if res["ok"] else 1
        return 0
    except HumanActionRequired as exc:
        print(f"HUMAN ACTION REQUIRED: {exc}\n{exc.instructions}", file=sys.stderr)
        return 3
    except FetchError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(_cli())
