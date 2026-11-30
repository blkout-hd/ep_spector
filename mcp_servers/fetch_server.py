"""
SPECTOR MCP Server -- Verified Fetcher

Lets agents retrieve public document releases with provenance and checksum
verification. It never solves CAPTCHAs or evades bot protection: when a gate is
hit the tool returns ``human_action_required`` with instructions.

Tools:
    list_sources     Known mirrors/datasets (archive.org, GitHub, HF) and host allow-list
    ia_list          Files in an archive.org item (with publisher md5/sha1)
    ia_get           Download one archive.org file, verified against IA's checksum
    github_get       Download a file from a public GitHub dataset repo (e.g. epstein-docs)
    fetch_url        Download an allow-listed URL with provenance sidecar
    doj_file         Fetch an EFTA PDF from justice.gov (needs operator cookie)
    verify_download  Re-hash a downloaded file against its provenance sidecar

Env:
    SPECTOR_DATA_DIR     Download directory (default: <repo>/data/raw)
    SPECTOR_DOJ_COOKIE   Operator-supplied justice.gov cookie (never logged)
    SPECTOR_FETCH_DELAY  Minimum seconds between requests per host (default 1.0)
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agents.fetch_agent import (  # noqa: E402
    ALLOWED_HOSTS,
    GITHUB_SOURCES,
    HF_DATASETS,
    IA_COLLECTIONS,
    FetchError,
    Fetcher,
    HumanActionRequired,
    verify_download,
)

logger = logging.getLogger("spector.mcp.fetch")

try:
    from mcp.server import Server
    from mcp.server.stdio import stdio_server
    from mcp.types import TextContent, Tool

    MCP_AVAILABLE = True
except ImportError:
    MCP_AVAILABLE = False
    logger.warning("mcp package not installed; fetch_server unavailable")


def _data_dir() -> Path:
    return Path(os.environ.get("SPECTOR_DATA_DIR", Path(__file__).resolve().parents[1] / "data" / "raw"))


def _safe_target(rel: str) -> Path:
    root = _data_dir().resolve()
    target = (root / rel).resolve()
    if target != root and not target.is_relative_to(root):
        raise FetchError("path escapes data dir")
    return target


def handle_tool(name: str, arguments: dict[str, Any], fetcher: Fetcher | None = None) -> dict[str, Any]:
    """Dispatch a tool call; always returns a JSON-serialisable dict."""
    f = fetcher or Fetcher(_data_dir())
    try:
        if name == "list_sources":
            return {
                "archive_org": IA_COLLECTIONS,
                "github": GITHUB_SOURCES,
                "huggingface": list(HF_DATASETS),
                "allowed_hosts": list(ALLOWED_HOSTS),
            }
        if name == "ia_list":
            files = f.ia_list(arguments["identifier"])
            return {"identifier": arguments["identifier"], "count": len(files), "files": files[:500]}
        if name == "ia_get":
            return f.ia_get(arguments["identifier"], arguments["filename"])
        if name == "github_get":
            return f.github_raw_get(
                arguments["source"],
                arguments["path"],
                ref=arguments.get("ref"),
                expected_sha256=arguments.get("expected_sha256"),
            )
        if name == "fetch_url":
            return f.fetch(arguments["url"], name=arguments.get("filename"))
        if name == "doj_file":
            return f.doj_get(int(arguments["dataset"]), int(arguments["efta_number"]))
        if name == "verify_download":
            return verify_download(_safe_target(arguments["filename"]))
    except HumanActionRequired as exc:
        return {"error": "human_action_required", "reason": exc.reason, "url": exc.url, "instructions": exc.instructions}
    except (FetchError, KeyError, ValueError, OSError) as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}
    return {"error": f"Unknown tool: {name}"}


def create_server() -> "Server":
    if not MCP_AVAILABLE:
        raise RuntimeError("mcp package required")
    server = Server("spector-fetch")
    s = {"type": "string"}

    def tool(name: str, desc: str, props: dict, req: list[str]) -> "Tool":
        return Tool(name=name, description=desc, inputSchema={"type": "object", "properties": props, "required": req})

    @server.list_tools()
    async def list_tools():
        return [
            tool("list_sources", "List known mirrors/datasets (archive.org, GitHub, HF) and the host allow-list.", {}, []),
            tool("ia_list", "List files in an archive.org item with publisher checksums.", {"identifier": s}, ["identifier"]),
            tool("ia_get", "Download an archive.org file and verify it against IA's checksum.", {"identifier": s, "filename": s}, ["identifier", "filename"]),
            tool("github_get", "Download a file from a public GitHub dataset repo (e.g. epstein-docs) via raw.githubusercontent.com.", {"source": s, "path": s, "ref": s, "expected_sha256": s}, ["source", "path"]),
            tool("fetch_url", "Download an allow-listed URL (robots-respecting) with a provenance sidecar.", {"url": s, "filename": s}, ["url"]),
            tool("doj_file", "Fetch an EFTA PDF from justice.gov; needs SPECTOR_DOJ_COOKIE from the operator's browser.", {"dataset": {"type": "integer"}, "efta_number": {"type": "integer"}}, ["dataset", "efta_number"]),
            tool("verify_download", "Re-hash a downloaded file (relative to the data dir) against its provenance sidecar.", {"filename": s}, ["filename"]),
        ]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict[str, Any]):
        result = await asyncio.to_thread(handle_tool, name, arguments or {})
        return [TextContent(type="text", text=json.dumps(result, indent=2))]

    return server


async def main():
    server = create_server()
    async with stdio_server() as streams:
        await server.run(streams[0], streams[1], server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
