"""Minimal MCP server over stdio: exposes ctxmap_map / ctxmap_focus / ctxmap_find as tools.

No SDK dependency on purpose - newline-delimited JSON-RPC 2.0 is enough for
Claude Desktop, Cursor and the MCP "stdio" transport used by most agents.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from . import cli

PROTOCOL_VERSION = "2024-11-05"
INSTRUCTIONS = (
    "Use ctxmap instead of grep/sed/cat for Python, JavaScript and TypeScript files "
    "(.py .pyi .js .jsx .mjs .cjs .ts .tsx), including the Python/JS part of a mixed-language repo. "
    "Pass the git repository root as `root`. "
    "Listing a file's defs/classes (grep '^def', grep -n 'class '): ctxmap_map. "
    "Reading one function or file with its callers and tests (grep -A60 'def x', sed -n a,bp file.py): ctxmap_focus. "
    "Finding where a name or pattern is used before an edit: ctxmap_find. "
    "Other languages (Swift, Go, ...) are not indexed: read those directly."
)

TOOLS = [
    {
        "name": "ctxmap_map",
        "description": "One-screen, token-budgeted map of a repository: entry points, hub symbols, modules, recent commits.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "root": {"type": "string", "description": "repository root", "default": "."},
                "budget": {"type": "integer", "default": 1200},
            },
        },
    },
    {
        "name": "ctxmap_focus",
        "description": "Context pack for one symbol or file: real source, caller/callee call-site snippets, mapped tests, git history.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "symbol name, qualname or file path"},
                "root": {"type": "string", "default": "."},
                "budget": {"type": "integer", "default": 1800},
            },
            "required": ["target"],
        },
    },
    {
        "name": "ctxmap_find",
        "description": "Text search (ripgrep-backed) packed per symbol: matching code, callers, 1-hop/2-hop tests.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "regular expression (smart-case)"},
                "root": {"type": "string", "default": "."},
                "budget": {"type": "integer", "default": 1800},
            },
            "required": ["pattern"],
        },
    },
]


def _call(name: str, args: dict) -> dict:
    root = args.get("root") or "."
    if name == "ctxmap_map":
        res = cli._map_text(root, int(args.get("budget", 1200)), source="mcp")
    elif name == "ctxmap_focus":
        res = cli._focus_text(root, args["target"], int(args.get("budget", 1800)), 6, 6, source="mcp")
    elif name == "ctxmap_find":
        res = cli._find_text(root, args["pattern"], int(args.get("budget", 1800)), 3, 3, False, "auto",
                             source="mcp")
    else:
        raise ValueError(f"unknown tool {name}")
    return {"content": [{"type": "text", "text": res["text"]}], "isError": res.get("kind") == "missing"}


def _handle(req: dict) -> dict | None:
    method = req.get("method")
    rid = req.get("id")
    params = req.get("params") or {}
    if method == "initialize":
        result = {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "ctxmap", "version": "0.1.0"},
            # Hosts that defer MCP tools show only bare names; this text is what makes an agent pick them.
            "instructions": INSTRUCTIONS,
        }
    elif method in ("notifications/initialized", "initialized"):
        return None
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        try:
            result = _call(params.get("name", ""), params.get("arguments") or {})
        except Exception as exc:  # report tool errors in-band
            result = {"content": [{"type": "text", "text": f"ctxmap error: {exc}"}], "isError": True}
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def serve(root: str = ".") -> int:
    sys.stderr.write(f"ctxmap MCP server ready (root={Path(root).resolve()})\n")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        resp = _handle(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(serve(sys.argv[1] if len(sys.argv) > 1 else "."))
