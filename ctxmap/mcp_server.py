"""Minimal MCP server over stdio: the three queries plus the handoff note as tools.

`ctxmap_map` / `ctxmap_focus` / `ctxmap_find` answer the question; `handoff_read` /
`handoff_write` are how a session that lives inside an MCP client (no shell to call
`ctxmap handoff`) still paws the last note up and leaves its own behind.

No SDK dependency on purpose - newline-delimited JSON-RPC 2.0 is enough for
Claude Desktop, Cursor and the MCP "stdio" transport used by most agents.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from . import cli, find, handoff, store

PROTOCOL_VERSION = "2024-11-05"
INSTRUCTIONS = (
    # Keep the decision point visible even in a truncated server description.
    "Follow local policy. Known .py/.js/.ts/.tsx/.swift symbol: ctxmap_focus for callers, tests or impact. "
    "Pass repo root as `root`. CLI: ctxmap read for long source, ctxmap inspect for large logs or diffs. "
    "Use rg or Read for simple lookups or if unavailable or incomplete. "
    "Inspect beyond the header for evidence. Pass the producer's status via --exit-code N. "
    "Optional: ctxmap_map for repo structure, ctxmap_find for search. No fixed sequence. "
    "find and symbol focus return locations; detail=true adds bodies. "
    "Never re-read a body ctxmap returned with Read, sed or grep. "
    "Use Read first for a single config or document. "
    "Other languages (Go, Rust, ...) are not indexed: read those directly. "
    "`handoff_read` at session start (skip it when the hook injected the brief), "
    "`handoff_write` before you stop."
)

TOOLS = [
    {
        "name": "ctxmap_map",
        "description": "One-screen, token-budgeted map of a repository: entry points, hub symbols, modules, recent commits.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "root": {"type": "string", "description": "repository root (defaults to the server root)"},
                "budget": {"type": "integer", "default": 1200},
            },
        },
    },
    {
        "name": "ctxmap_focus",
        "description": "A symbol returns its definition, caller lines, direct test calls and callee names. relations=true includes related tests. detail=true adds source, related tests and history. A file or path:start-end returns text.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "relations": {"type": "boolean", "default": False,
                              "description": "Symbol caller/test locations and callee names only. No source or history."},
                "show_hidden": {"type": "boolean", "default": False,
                                "description": "List unverified name-only caller candidates separately."},
                "target": {"type": "string", "description": "symbol name, qualname, file path or path:start-end"},
                "root": {"type": "string", "description": "repository root (defaults to the server root)"},
                "detail": {"type": "boolean", "default": False,
                           "description": "Full pack: source, snippets, history (1800 tokens)."},
                "budget": {"type": "integer",
                           "description": "Token cap only; bodies need detail=true."},
            },
            "required": ["target"],
        },
    },
    {
        "name": "ctxmap_find",
        "description": "Text search (ripgrep-backed) grouped per symbol: path:line, owner and the matching line, about 300 tokens. detail=true adds source, callers and tests.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "regular expression (smart-case)"},
                "root": {"type": "string", "description": "repository root (defaults to the server root)"},
                "detail": {"type": "boolean", "default": False,
                           "description": "Full pack: source, callers, tests, downstream (1800 tokens)."},
                "budget": {"type": "integer",
                           "description": "Token cap only; bodies need detail=true."},
            },
            "required": ["pattern"],
        },
    },
    {
        "name": "handoff_read",
        "description": (
            "The note the last session left in docs/HANDOFF.md: its next step, and every file that "
            "changed since it wrote that down. One line when there is no note."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"root": {"type": "string", "description": "repository root (defaults to the server root)"}},
        },
    },
    {
        "name": "handoff_write",
        "description": (
            "Write docs/HANDOFF.md before the session ends. A section you pass replaces that section; "
            "a section you leave out keeps what the last session wrote."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "root": {"type": "string", "description": "repository root (defaults to the server root)"},
                "goal": {"type": "string", "description": "목표: what this session set out to do"},
                "done": {"type": "string", "description": "지금까지: what is actually finished"},
                "next_step": {"type": "string", "description": "다음 한 수: the one next action"},
                "files": {
                    "anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}],
                    "description": "건드린 파일: paths; omit it and git fills the list",
                },
                "decided": {"type": "string", "description": "정한 것: decisions the next session must not reopen"},
                "open_items": {"type": "string", "description": "열린 것: questions still open"},
                "forbid": {"type": "string", "description": "금지: what must not be touched"},
            },
        },
    },
]

# MCP argument name -> the section key `handoff.SECTIONS` defines.  The headings and
# their order stay in handoff.py; these are only the names a tool call uses.
_SECTION_ARGS: tuple[tuple[str, str], ...] = (
    ("goal", "goal"),
    ("done", "done"),
    ("next_step", "next"),
    ("files", "files"),
    ("decided", "decided"),
    ("open_items", "open"),
    ("forbid", "never"),
)


def _cell(value) -> str:
    """One argument -> one section body. A path list goes in one per line, which is
    what `handoff.note_files` reads back out."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return "\n".join(str(v).strip() for v in value if str(v).strip())
    return str(value).strip()


def _note_body(args: dict) -> str:
    """Only the sections the caller actually filled: `write_note` keeps the rest from
    the note that is already there, so an omitted field can never erase it."""
    blocks = []
    for arg, key in _SECTION_ARGS:
        body = _cell(args.get(arg))
        if body:
            blocks.append(f"## {handoff.HEADINGS[key]}\n{body}")
    return "\n\n".join(blocks)


def _compact(args: dict) -> bool:
    """Locations are the default. Only detail=true adds bodies; a budget is just a cap."""
    return args.get("detail") is not True


def _call(name: str, args: dict, root: str = ".", *, session: store.UpdateSession | None = None,
          focus_session: store.UpdateSession | None = None) -> dict:
    root = args.get("root") or root
    if name == "ctxmap_map":
        res = cli._map_text(root, int(args.get("budget", 1200)), source="mcp", session=session)
    elif name == "ctxmap_focus":
        relations = args.get("relations") is True
        budget = int(args.get("budget", 256 if relations else 1800))  # text targets use it in both modes
        res = cli._focus_text(root, args["target"], budget, 6, 6, source="mcp",
                              relations=relations, compact=not relations and _compact(args),
                              session=focus_session or session,
                              show_hidden=args.get("show_hidden") is True)
    elif name == "ctxmap_find":
        if _compact(args):
            res = cli._find_compact(root, args["pattern"], int(args.get("budget", find.COMPACT_TOKENS)),
                                    session=session)
        else:
            res = cli._find_text(root, args["pattern"], int(args.get("budget", 1800)), 3, 3, False,
                                 "auto", source="mcp", session=session)
    elif name == "handoff_read":
        # `render` already says "no note yet" or "not a git repo" in one line: an empty
        # repository is an answer, not an error, so nothing here raises.
        text = handoff.render(handoff.payload(root))
        return {"content": [{"type": "text", "text": text.rstrip("\n")}], "isError": False}
    elif name == "handoff_write":
        note = handoff.write_note(root, _note_body(args))
        if not note.get("written"):
            return {"content": [{"type": "text", "text": f"ctxmap error: {note.get('error', 'could not write')}"}],
                    "isError": True}
        return {"content": [{"type": "text", "text": _written(note)}], "isError": False}
    else:
        raise ValueError(f"unknown tool {name}")
    return {"content": [{"type": "text", "text": res["text"]}], "isError": res.get("kind") == "missing"}


def _written(note: dict) -> str:
    """What went in, and which prompts are still blank - the last thing the agent can
    still fix before it stops."""
    step = " ".join((note.get("sections", {}).get("next") or "").split())
    if len(step) > 80:
        step = step[:77].rstrip() + "..."
    baseline = f"baseline {note['baseline']}" if note.get("baseline") else "no git - baseline not recorded"
    bits = [f"wrote {note['note']}", baseline]
    if step:
        bits.append(f"다음: {step}")
    if note.get("blank"):
        bits.append("blank: " + ", ".join(note["blank"]))
    return " · ".join(bits)


def _handle(req: dict, root: str = ".", *, session: store.UpdateSession | None = None,
            focus_session: store.UpdateSession | None = None) -> dict | None:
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
            result = _call(params.get("name", ""), params.get("arguments") or {}, root,
                           session=session, focus_session=focus_session)
        except Exception as exc:  # report tool errors in-band
            result = {"content": [{"type": "text", "text": f"ctxmap error: {exc}"}], "isError": True}
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def serve(root: str = ".", *, git_status: bool = False) -> int:
    root = str(Path(root).resolve())
    sys.stderr.write(f"ctxmap MCP server ready (root={root})\n")
    session = store.UpdateSession()
    # Opt-in, focus only: map and find list files on their own terms.
    focus_session = store.UpdateSession(store.GitStatusListing()) if git_status else session
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        resp = _handle(req, root, session=session, focus_session=focus_session)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(serve(sys.argv[1] if len(sys.argv) > 1 else "."))
