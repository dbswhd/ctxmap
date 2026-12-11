"""ctxmap command line: index / map / focus / find / stats / serve (MCP over stdio) / ui."""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
import time
from pathlib import Path

from . import find, query, render, store, usage


def _open(root: str, full: bool = False):
    root_path = Path(root).resolve()
    conn = store.connect(root_path)
    try:
        check = store.update(root_path, conn, full=full)
    except sqlite3.DatabaseError as exc:  # corrupt cache -> rebuild once
        print(f"[ctxmap] index unusable ({exc}); rebuilding from scratch", file=sys.stderr)
        conn.close()
        shutil.rmtree(store.db_path(root_path).parent, ignore_errors=True)
        conn = store.connect(root_path)
        check = store.update(root_path, conn, full=True)
    return root_path, conn, check


def _map_text(root: str, budget: int, full: bool = False, source: str = "cli") -> dict:
    t0 = time.perf_counter()
    root_path, conn, check = _open(root, full)
    payload = query.map_payload(root_path, conn, check, check)
    out = render.fit(payload, budget, must_keep=0)
    out["check"] = check
    conn.close()
    usage.record(root_path, "map", target="", tokens=out["tokens"],
                 ms=(time.perf_counter() - t0) * 1000.0, source=source)
    return out


def _focus_text(root: str, target: str, budget: int, max_callers: int, max_callees: int,
                full: bool = False, source: str = "cli") -> dict:
    t0 = time.perf_counter()
    root_path, conn, check = _open(root, full)
    payload = query.focus_payload(root_path, conn, target, check, max_callers=max_callers,
                                  max_callees=max_callees, budget=budget)
    out = render.fit(payload, budget)
    out["check"] = check
    out["target"] = payload.get("target")
    out["kind"] = payload.get("kind")
    conn.close()
    usage.record(root_path, "focus", target=target, tokens=out["tokens"],
                 ms=(time.perf_counter() - t0) * 1000.0, source=source)
    return out


def cmd_map(args) -> int:
    res = _map_text(args.root, args.budget, args.full)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(res["text"])
    return 0


def cmd_focus(args) -> int:
    res = _focus_text(args.root, args.target, args.budget, args.max_callers, args.max_callees, args.full)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(res["text"])
    return 0 if res.get("kind") != "missing" else 2


def _find_text(root: str, pattern: str, budget: int, max_symbols: int, max_callers: int,
               ignore_case: bool, backend: str, full: bool = False, source: str = "cli") -> dict:
    t0 = time.perf_counter()
    root_path, conn, check = _open(root, full)
    payload = find.find_payload(
        root_path, conn, check, pattern,
        max_symbols=max_symbols, max_callers=max_callers,
        ignore_case=ignore_case, backend=backend, budget=budget,
    )
    out = render.fit(payload, budget, must_keep=1)
    out["check"] = check
    for key in ("pattern", "hits", "groups", "files", "backend", "search_ms", "scanned", "matches"):
        out[key] = payload.get(key)
    conn.close()
    usage.record(root_path, "find", target=pattern, tokens=out["tokens"],
                 ms=(time.perf_counter() - t0) * 1000.0, source=source)
    return out


def cmd_find(args) -> int:
    try:
        res = _find_text(
            args.root, args.pattern, args.budget, args.max_symbols, args.max_callers,
            args.ignore_case, args.backend, args.full,
        )
    except (RuntimeError, ValueError) as exc:
        print(f"ctxmap find: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(res["text"])
    return 0 if res.get("hits") else 1


def cmd_index(args) -> int:
    _, conn, check = _open(args.root, args.full)
    size = store.db_path(args.root).stat().st_size
    check = {**check, "db_bytes": size}
    conn.close()
    print(json.dumps(check, ensure_ascii=False, indent=2))
    return 0


def cmd_stats(args) -> int:
    root_path, conn, check = _open(args.root, args.full)
    rows = [
        f"root        {root_path}",
        f"index       {store.db_path(root_path)} ({store.db_path(root_path).stat().st_size / 1024:.0f} KiB)",
        f"files       {check['files']}",
        f"symbols     {check['symbols']}  (modules {check['modules']})",
        f"edges       {check['edges']}",
    ]
    for kind, n in conn.execute("SELECT kind, COUNT(*) FROM edges GROUP BY kind ORDER BY 2 DESC"):
        rows.append(f"  {kind:<10}{n}")
    rows.append(f"check       {check['total_ms']:.1f} ms (changed {check['changed']})")
    rows.extend(_usage_rows(root_path))
    print("\n".join(rows))
    conn.close()
    return 0


def _usage_rows(root_path: Path) -> list[str]:
    """The `usage` block of `stats`: how often, how big, how slow."""
    s = usage.summary(usage.read(root_path))
    off = " · CTXMAP_NO_LOG set, logging off" if not usage.enabled() else ""
    if not s["runs"]:
        return [f"usage       0 calls (nothing logged yet - map/focus/find append to .ctxmap/usage.jsonl{off})"]
    split = " · ".join(f"{k} {v}" for k, v in sorted(s["sources"].items()))
    out = [
        f"usage       {s['runs']:,} call{'s' if s['runs'] != 1 else ''}"
        f" · avg {s['tokens']:,} tok · avg {s['ms']:,} ms ({split}){off}",
    ]
    for cmd, row in s["by_cmd"].items():
        if not row["runs"]:
            out.append(f"  {cmd:<8}   0")
            continue
        out.append(
            f"  {cmd:<8}{row['runs']:>4} run{'s' if row['runs'] != 1 else ''} "
            f"· avg {row['tokens']:>6,} tok · avg {row['ms']:>5,} ms"
        )
    return out


def cmd_serve(args) -> int:
    from .mcp_server import serve

    return serve(args.root)


def cmd_ui(args) -> int:
    # The viewer is imported here and nowhere else, so map/focus/find/serve never load
    # http.server, webbrowser or the rest of what it drags in.
    from .ui import serve as serve_ui

    return serve_ui(args.root, args.host, args.port, not args.no_open)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ctxmap", description="Token-budgeted code context packer for AI agents.")
    sub = p.add_subparsers(dest="cmd", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", default=".", help="repository root (default: .)")
    common.add_argument("--full", action="store_true", help="rebuild the index from scratch")
    common.add_argument("--json", action="store_true", help="machine-readable output")

    m = sub.add_parser("map", parents=[common], help="one-screen repository map")
    m.add_argument("--budget", type=int, default=1200, help="token budget (default 1200)")
    m.set_defaults(func=cmd_map)

    f = sub.add_parser("focus", parents=[common], help="source + callers/callees + tests for a symbol or file")
    f.add_argument("target", help="symbol name, qualname, file path or path:start-end")
    f.add_argument("--budget", type=int, default=1800, help="token budget (default 1800)")
    f.add_argument("--max-callers", type=int, default=6)
    f.add_argument("--max-callees", type=int, default=6)
    f.set_defaults(func=cmd_focus)

    i = sub.add_parser("index", parents=[common], help="refresh the index and print stats")
    i.set_defaults(func=cmd_index)

    fd = sub.add_parser("find", parents=[common], help="text search, packed per symbol (ripgrep-backed)")
    fd.add_argument("pattern", help="regular expression (smart-case)")
    fd.add_argument("--budget", type=int, default=1800, help="token budget (default 1800)")
    fd.add_argument("--max-symbols", type=int, default=3, help="how many matching symbols to expand")
    fd.add_argument("--max-callers", type=int, default=3)
    fd.add_argument("-i", "--ignore-case", action="store_true", help="case-insensitive even with uppercase in the pattern")
    fd.add_argument("--backend", choices=["auto", "rg", "git", "python"], default="auto",
                    help="search backend (default: rg if installed, then git grep, then python)")
    fd.set_defaults(func=cmd_find)

    s = sub.add_parser("stats", parents=[common], help="index counters")
    s.set_defaults(func=cmd_stats)

    v = sub.add_parser("serve", parents=[common], help="MCP server over stdio")
    v.set_defaults(func=cmd_serve)

    u = sub.add_parser("ui", help="local read-only graph viewer in the browser")
    u.add_argument("--root", default=".", help="repository root (default: .)")
    u.add_argument("--host", default="127.0.0.1", help="bind address (default 127.0.0.1)")
    u.add_argument("--port", type=int, default=8765, help="port (default 8765; 0 picks a free one)")
    u.add_argument("--no-open", action="store_true", help="do not open a browser")
    u.set_defaults(func=cmd_ui)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd in ("map", "find") and args.budget <= 0:
        print("--budget must be positive", file=sys.stderr)
        return 2
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
