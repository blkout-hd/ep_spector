"""
SPECTOR MCP Server -- Verified File Reader

Read-only, sandboxed file access where every response carries digests
(sha256 + git blob SHA) so clients can prove what they read.

Tools:
    list_files       List files under the root (secrets and VCS dirs hidden)
    hash_file        sha256 / git blob sha / size without returning content
    read_file        Read text (optionally a line range); pin with expected_sha256
    verify_manifest  Compare the tree with MANIFEST.sha256.json

Env:
    SPECTOR_READ_ROOT   Root directory to serve (default: repository root)
"""
from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agents.file_verify import (  # noqa: E402
    MANIFEST_NAME,
    VerificationError,
    digest_file,
    list_files,
    read_verified,
    verify_manifest,
)

logger = logging.getLogger("spector.mcp.file_verify")

try:
    from mcp.server import Server
    from mcp.server.stdio import stdio_server
    from mcp.types import TextContent, Tool

    MCP_AVAILABLE = True
except ImportError:
    MCP_AVAILABLE = False
    logger.warning("mcp package not installed; file_verify_server unavailable")


def _root() -> Path:
    return Path(os.environ.get("SPECTOR_READ_ROOT", Path(__file__).resolve().parents[1])).resolve()


def handle_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Dispatch a tool call; always returns a JSON-serialisable dict."""
    root = _root()
    try:
        if name == "list_files":
            files = list_files(
                root,
                arguments.get("path", "."),
                arguments.get("pattern", "*"),
                min(int(arguments.get("limit", 200)), 1000),
            )
            return {"root": root.name, "count": len(files), "files": files}
        if name == "hash_file":
            return digest_file(root, arguments["path"])
        if name == "read_file":
            return read_verified(
                root,
                arguments["path"],
                expected_sha256=arguments.get("expected_sha256"),
                start_line=int(arguments.get("start_line", 1)),
                end_line=arguments.get("end_line"),
            )
        if name == "verify_manifest":
            manifest_path = root / arguments.get("manifest_path", MANIFEST_NAME)
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            return verify_manifest(root, manifest)
    except (VerificationError, OSError, KeyError, ValueError) as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}
    return {"error": f"Unknown tool: {name}"}


def create_server() -> "Server":
    if not MCP_AVAILABLE:
        raise RuntimeError("mcp package required")

    server = Server("spector-file-verify")
    path_prop = {"type": "string", "description": "Path relative to the served root"}

    @server.list_tools()
    async def list_tools():
        return [
            Tool(
                name="list_files",
                description="List files under the served root (secrets/VCS dirs are hidden).",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "default": "."},
                        "pattern": {"type": "string", "default": "*"},
                        "limit": {"type": "integer", "default": 200},
                    },
                },
            ),
            Tool(
                name="hash_file",
                description="Return sha256, git blob SHA and size for a file.",
                inputSchema={
                    "type": "object",
                    "properties": {"path": path_prop},
                    "required": ["path"],
                },
            ),
            Tool(
                name="read_file",
                description=(
                    "Read a UTF-8 text file (optionally a line range). Response includes "
                    "whole-file sha256 and git blob SHA; set expected_sha256 to fail on mismatch."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "path": path_prop,
                        "expected_sha256": {"type": "string"},
                        "start_line": {"type": "integer", "default": 1},
                        "end_line": {"type": "integer"},
                    },
                    "required": ["path"],
                },
            ),
            Tool(
                name="verify_manifest",
                description="Compare the tree with MANIFEST.sha256.json; report modified/missing/extra.",
                inputSchema={
                    "type": "object",
                    "properties": {"manifest_path": {"type": "string", "default": MANIFEST_NAME}},
                },
            ),
        ]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict[str, Any]):
        result = handle_tool(name, arguments or {})
        return [TextContent(type="text", text=json.dumps(result, indent=2))]

    return server


async def main():
    server = create_server()
    async with stdio_server() as streams:
        await server.run(streams[0], streams[1], server.create_initialization_options())


if __name__ == "__main__":
    import asyncio

    asyncio.run(main())
