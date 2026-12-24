"""ctxmap command line: index / map / focus / find / stats / usage / handoff / hook / serve (MCP over stdio) / ui."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import stat
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

from . import find, gitx, handoff, hooks, query, render, store, usage


def _open(root: str, full: bool = False, session: store.UpdateSession | None = None):
    root_path = Path(root).resolve()
    try:
        return _update_index(root_path, full, session)
    except sqlite3.DatabaseError as exc:
        if not store.is_corrupt(exc):
            raise

    db = store.db_path(root_path)
    # Only recovery contenders need this lock. Retry in case one already rebuilt.
    with closing(sqlite3.connect(db.with_suffix(".recovery"), timeout=30)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        try:
            return _update_index(root_path, full, session)
        except sqlite3.DatabaseError as exc:
            if not store.is_corrupt(exc):
                raise
            if any(db.with_name(db.name + suffix).exists() for suffix in ("-journal", "-wal", "-shm")):
                raise sqlite3.DatabaseError("cannot safely replace a corrupt index with SQLite sidecars") from exc
            print(f"[ctxmap] index unusable ({exc}); rebuilding from scratch", file=sys.stderr)
        with tempfile.TemporaryDirectory(dir=db.parent) as temp:
            replacement = Path(temp) / db.name
            with closing(store.connect(root_path, path=replacement)) as conn:
                check = store.update(root_path, conn, full=True)
            replacement.replace(db)
        return root_path, store.connect(root_path), check


def _update_index(root: Path, full: bool, session: store.UpdateSession | None):
    conn = store.connect(root)
    try:
        return root, conn, store.update(root, conn, full=full, session=session)
    except BaseException:
        conn.close()
        raise


@store.share_listing()
def _map_text(root: str, budget: int, full: bool = False, source: str = "cli",
              *, session: store.UpdateSession | None = None) -> dict:
    t0 = time.perf_counter()
    root_path, conn, check = _open(root, full, session)
    payload = query.map_payload(root_path, conn, check, check)
    out = render.fit(payload, budget, must_keep=0)
    out["check"] = check
    conn.close()
    usage.record(root_path, "map", target="", tokens=out["tokens"],
                 ms=(time.perf_counter() - t0) * 1000.0, source=source)
    return out


def _focus_text(root: str, target: str, budget: int, max_callers: int, max_callees: int,
                full: bool = False, source: str = "cli", show_hidden: bool = False,
                *, relations: bool = False, compact: bool = False,
               session: store.UpdateSession | None = None) -> dict:
    """`compact` answers a symbol with its locations; files and ranges still get their text."""
    t0 = time.perf_counter()
    root_path, conn, check = _open(root, full, session)

    def build(relations: bool, budget: int) -> dict:
        return query.focus_payload(root_path, conn, target, check, max_callers=max_callers,
                                   max_callees=max_callees, budget=budget,
                                   show_hidden=show_hidden, relations=relations, direct_tests_only=compact)

    short = min(budget, 256)  # a large budget does not grow the short answer
    payload = build(True, short) if compact else build(relations, budget)
    if compact and payload.get("kind") != "symbol":
        compact, payload = False, build(False, budget)
    out = render.fit(payload, short if compact else budget, telemetry=not compact)
    if compact:
        lines = []
        if payload["candidates"]:
            lines.append("also matched: " + ", ".join(
                f"{c['qualname']} {c['file']}:{c['start_line']}" for c in payload["candidates"][:3]))
        lines.append("detail=true for source")
        for line in lines:
            candidate = out["text"] + "\n" + line
            size = render.count_tokens(candidate)
            if size <= short:
                out["text"], out["tokens"] = candidate, size
    out["check"] = check
    out["target"] = payload.get("target")
    out["kind"] = payload.get("kind")
    conn.close()
    usage.record(root_path, "focus", target=target, tokens=out["tokens"],
                 ms=(time.perf_counter() - t0) * 1000.0, source=source)
    return out


@store.share_listing()
def _find_compact(root: str, pattern: str, budget: int, *, session: store.UpdateSession | None = None) -> dict:
    t0 = time.perf_counter()
    root_path, conn, _ = _open(root, False, session)
    found = find.search(root_path, pattern)
    text = find.compact_text(found, find.group_hits(conn, found, pattern), pattern,
                             min(budget, find.COMPACT_TOKENS))
    conn.close()
    tokens = render.count_tokens(text)
    usage.record(root_path, "find", target=pattern, tokens=tokens,
                 ms=(time.perf_counter() - t0) * 1000.0, source="mcp")
    return {"text": text, "tokens": tokens}


def cmd_map(args) -> int:
    res = _map_text(args.root, args.budget, args.full)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(res["text"])
    return 0


def _saved_relations() -> bool:
    """Only signal a saved report when stderr is a separate live channel."""
    try:
        return stat.S_ISREG(os.fstat(sys.stdout.fileno()).st_mode) and (
            sys.stderr.isatty() or stat.S_ISFIFO(os.fstat(sys.stderr.fileno()).st_mode)
        )
    except (AttributeError, OSError, ValueError):
        return False


def _relation_notice(result: dict) -> str:
    """Keep one visible caller and test, respecting the rendered budget."""
    if result["kind"] != "symbol":
        return "focus: symbol unresolved, check saved report"
    sites = {}
    section = None
    for line in result["text"].splitlines():
        if line.startswith("## "):
            section = line[3:].partition(" ")[0]
        elif line.startswith("### ") and section in ("Callers", "Tests"):
            sites.setdefault(section, line[4:][:120])
    parts = [f"{key}: {value}" for key, value in sites.items()]
    if result["trimmed"]:
        parts.append("trimmed")
    return "focus: " + (" · ".join(parts) or "no caller/test locations shown")


def cmd_focus(args) -> int:
    budget = args.budget if args.budget is not None else (256 if args.relations else 1800)
    res = _focus_text(args.root, args.target, budget, args.max_callers, args.max_callees, args.full,
                      show_hidden=args.show_hidden, relations=args.relations)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(res["text"])
        if args.relations and _saved_relations():
            print(_relation_notice(res), file=sys.stderr)
    return 0 if res.get("kind") != "missing" else 2


@store.share_listing()
def _find_text(root: str, pattern: str, budget: int, max_symbols: int, max_callers: int,
               ignore_case: bool, backend: str, full: bool = False, source: str = "cli",
               *, include_matches: bool = False, session: store.UpdateSession | None = None) -> dict:
    t0 = time.perf_counter()
    root_path, conn, check = _open(root, full, session)
    payload = find.find_payload(
        root_path, conn, check, pattern,
        max_symbols=max_symbols, max_callers=max_callers,
        ignore_case=ignore_case, backend=backend, budget=budget, include_matches=include_matches,
    )
    out = render.fit(payload, budget, must_keep=1)
    out["check"] = check
    for key in ("pattern", "hits", "groups", "files", "backend", "search_ms", "scanned"):
        out[key] = payload.get(key)
    if include_matches:
        out["matches"] = payload["matches"]
    conn.close()
    usage.record(root_path, "find", target=pattern, tokens=out["tokens"],
                 ms=(time.perf_counter() - t0) * 1000.0, source=source)
    return out


def cmd_find(args) -> int:
    try:
        res = _find_text(
            args.root, args.pattern, args.budget, args.max_symbols, args.max_callers,
            args.ignore_case, args.backend, args.full, include_matches=args.json,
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
    rows.extend(_usage_rows(_usage_records(_usage_roots(args.root))))
    print("\n".join(rows))
    conn.close()
    return 0


def _usage_roots(root: str) -> list[Path]:
    """Only `root` when given; otherwise this folder and the repository top, where `read`/`inspect` log."""
    base = Path(root).resolve()
    top = gitx.toplevel(base) if not root else ""
    return list(dict.fromkeys([base, Path(top).resolve()] if top else [base]))


def _usage_records(roots: list[Path]) -> list[dict]:
    if len(roots) == 1:
        return usage.read(roots[0])
    return sorted((row for root in roots for row in usage.read(root)), key=lambda r: str(r.get("ts") or ""))


def _usage_rows(records: list[dict]) -> list[str]:
    """The `usage` block of `stats`: how often, how big, how slow."""
    s = usage.summary(records)
    off = " · CTXMAP_NO_LOG set, logging off" if not usage.enabled() else ""
    if not s["runs"]:
        return [f"usage       0 calls (nothing logged yet - map/focus/find/read/inspect append to .cache/ctxmap/usage.jsonl{off})"]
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


def _session_span(group: dict) -> str:
    if not group["first"] or not group["last"]:
        return ""
    return f" · {group['first'][11:16]}-{group['last'][11:16]}"


def _session_rows(report: dict, current: str, detail: bool) -> list[str]:
    """The `sessions` block: one line by default, one line per session with --sessions."""
    if not report["count"]:
        if current:
            return [f"sessions    {current[:12]} · 0 calls in this session"]
        return ["sessions    none recorded (the SessionStart hook writes .cache/ctxmap/session)"]
    if not detail and not current:
        latest = report["list"][0]
        agent = latest["agent"] or "cli"
        return [
            f"sessions    {report['count']} · {report['calls']} calls · {report['tokens']:,} tok"
            f" · latest {agent} {latest['calls']} calls{_session_span(latest)}"
        ]
    out = [f"sessions    {report['count']} · {report['calls']} calls · {report['tokens']:,} tok"]
    for group in report["list"]:
        who = (group["id"] or "(none)")[:12]
        out.append(
            f"  {who:<12} {group['agent'] or 'cli':<12}{group['calls']:>4} calls"
            f" · {group['tokens']:>7,} tok{_session_span(group)}"
        )
    return out


def _big(n: int) -> str:
    """Token counts as a person reads them: `1.2M`, `61k`, `940`."""
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 10_000:
        return f"{n / 1000:.0f}k"
    return f"{n:,}"


def cmd_usage(args) -> int:
    roots = _usage_roots(args.root)
    rows = _usage_records(roots)
    # The SessionStart hook writes at the repository top, so a subfolder's file is only a fallback.
    current = next(filter(None, (usage.read_session(root).get("id") for root in reversed(roots))), "")
    if args.current and not current:
        print("ctxmap usage: no session recorded in .cache/ctxmap/session", file=sys.stderr)
    report = usage.sessions(rows, current if args.current else "")
    if args.json:
        print(json.dumps({"usage": usage.summary(rows), "sessions": report}, ensure_ascii=False, indent=2))
        return 0
    lines = _usage_rows(rows)
    lines.extend(_session_rows(report, current if args.current else "", args.sessions))
    print("\n".join(lines))
    return 0


def cmd_handoff(args) -> int:
    if args.brief:
        print(handoff.brief(handoff.payload(args.root)), end="")
        return 0
    if args.set:
        body = None
        if args.stdin:
            body = sys.stdin.read()
            if not body.strip():
                print("ctxmap handoff --stdin: no input", file=sys.stderr)
                return 2
            if not handoff.parse_note(body)["sections"]:
                headings = ", ".join(handoff.HEADINGS.values())
                print(f"ctxmap handoff --stdin: no recognised heading; expected one of: {headings}", file=sys.stderr)
                return 2
        res = handoff.write_note(args.root, body)
        if not res.get("written"):
            print(f"could not write {res['note']}: {res.get('error', 'unknown error')}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        bits = [f"wrote {res['note']}", f"baseline {res['baseline']}" if res["baseline"] else "no git - baseline not recorded"]
        if res["filled"]:
            bits.append(f"filled 건드린 파일 with {len(res['filled'])} path(s)")
        if res["blank"]:
            bits.append("blank: " + ", ".join(res["blank"]))
        print(" · ".join(bits))
        return 0
    res = handoff.payload(args.root)
    if args.check:
        print(handoff.check_line(res))
        return 1 if handoff.needs_attention(res) else 0
    if args.json:
        print(json.dumps({**res, "attention": handoff.needs_attention(res)}, ensure_ascii=False, indent=2))
        return 0
    print(handoff.render(res, args.full), end="")
    return 0


def cmd_hook(args) -> int:
    try:
        return hooks.run(args.event, args.agent, args.root)
    except Exception:  # noqa: BLE001 - a hook must never fail
        return 0


def cmd_hook_install(args) -> int:
    results = hooks.install(home=args.home or None, agents=args.agent, bin_path=args.bin,
                            dry_run=args.dry_run)
    print(hooks.render("install", hooks.resolve_command(args.bin), results,
                       args.dry_run, args.home or None))
    return 1 if any(r.action == "error" for r in results) else 0


def cmd_hook_uninstall(args) -> int:
    results = hooks.uninstall(home=args.home or None, agents=args.agent, dry_run=args.dry_run)
    print(hooks.render("uninstall", [], results, args.dry_run, args.home or None))
    return 1 if any(r.action == "error" for r in results) else 0


def cmd_serve(args) -> int:
    from .mcp_server import serve

    return serve(args.root, git_status=args.git_status)


def cmd_ui(args) -> int:
    # The viewer is imported here and nowhere else, so map/focus/find/serve never load
    # http.server, webbrowser or the rest of what it drags in.
    from .ui import serve as serve_ui

    return serve_ui(args.root, args.host, args.port, not args.no_open)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ctxmap", description="Token-budgeted code context packer for AI agents.")
    sub = p.add_subparsers(dest="cmd", required=True)

    def shared(root: str) -> argparse.ArgumentParser:
        flags = argparse.ArgumentParser(add_help=False)
        flags.add_argument("--root", default=root, help="repository root (default: .)")
        flags.add_argument("--full", action="store_true", help="rebuild the index from scratch")
        flags.add_argument("--json", action="store_true", help="machine-readable output")
        return flags

    common = shared(".")

    from .inspect_output import run
    for name, help_text in (("read", "structure-aware UTF-8 file preview"),
                            ("inspect", "group diagnostics and summarize git diffs")):
        view = sub.add_parser(name, help=help_text)
        if name == "read":
            view.add_argument("path")
            selector = view.add_mutually_exclusive_group()
            selector.add_argument("--query", help="prioritize matching lines and their context")
            selector.add_argument("--lines", help="exact 1-based START:END, bypasses budget")
        else:
            view.add_argument("path", nargs="?", default="-", help="file or - for stdin")
            view.add_argument("--exit-code", type=int, metavar="N",
                              help="show and return the producing command's exit status (0–255)")
        view.add_argument("--budget", type=int, default=2000, help="estimated tokens (min 128)")
        view.set_defaults(func=run)

    m = sub.add_parser("map", parents=[common], help="one-screen repository map")
    m.add_argument("--budget", type=int, default=1200, help="token budget (default 1200)")
    m.set_defaults(func=cmd_map)

    f = sub.add_parser("focus", parents=[common], help="source + callers/callees + tests for a symbol or file")
    f.add_argument("target", help="symbol name, qualname, file path or path:start-end")
    f.add_argument("--budget", type=int, help="token budget (default 1800, 256 with --relations)")
    f.add_argument("--relations", action="store_true", help="symbol callers, tests and callee names without source or Git history")
    f.add_argument("--max-callers", type=int, default=6)
    f.add_argument("--max-callees", type=int, default=6)
    f.add_argument("--show-hidden", action="store_true", help="list unverified name-only caller candidates separately")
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

    s = sub.add_parser("stats", parents=[shared("")], help="index counters")
    s.set_defaults(func=cmd_stats)

    us = sub.add_parser("usage", help="tokens and milliseconds spent, grouped by agent session")
    us.add_argument("--root", default="", help="repository root (default: . plus the repository top)")
    us.add_argument("--json", action="store_true", help="machine-readable output")
    us.add_argument("--sessions", action="store_true", help="one line per session, not just the latest")
    us.add_argument("--current", action="store_true", help="only the session in .cache/ctxmap/session")
    us.set_defaults(func=cmd_usage)

    h = sub.add_parser("handoff", help="session handoff note (docs/HANDOFF.md): read, --set, --brief, --check")
    h.add_argument("--root", default=".", help="repository root (default: .)")
    h.add_argument("--json", action="store_true", help="machine-readable output")
    h.add_argument("--full", action="store_true", help="print every changed file (default: 12 lines)")
    h.add_argument("--check", action="store_true", help="verdict only; exit 1 when the note is stale")
    h.add_argument("--set", action="store_true", help="write the note and record the baseline commit")
    h.add_argument("--stdin", action="store_true", help="read the note body from stdin (with --set)")
    h.add_argument("--brief", action="store_true", help="two lines, ~35 tokens, for a SessionStart hook")
    h.set_defaults(func=cmd_handoff)

    hook = sub.add_parser("hook", help="SessionStart hook for Claude Code and Antigravity; install/uninstall it")
    events = hook.add_subparsers(dest="event", required=True)
    for name, help_text in (
        ("session-start", "print the brief when the repo has a note (JSON for Antigravity)"),
        ("stop", "no-op, kept for configs an older ctxmap installed"),
    ):
        ev = events.add_parser(name, help=help_text)
        ev.add_argument("--agent", default="claude", choices=["claude", "codex", "antigravity"])
        ev.add_argument("--root", default="", help="repository root (default: the payload cwd)")
        ev.add_argument("rest", nargs="*", help=argparse.SUPPRESS)
        ev.set_defaults(func=cmd_hook)

    ins = events.add_parser("install", help="write `ctxmap hook` into each agent's global config")
    ins.add_argument("--agent", default="all", choices=["all", *hooks.AGENTS],
                     help="which agent (default: all of the ones installed in this home)")
    ins.add_argument("--bin", default="", help="path to the ctxmap executable (default: PATH, else this Python)")
    ins.add_argument("--dry-run", action="store_true", help="print what would change, write nothing")
    ins.add_argument("--home", default="", help="home directory to write under (default: ~)")
    ins.set_defaults(func=cmd_hook_install)

    uni = events.add_parser("uninstall", help="remove the ctxmap hook entries again, keeping every other hook")
    uni.add_argument("--agent", default="all", choices=["all", *hooks.AGENTS],
                     help="which agent (default: all of the ones installed in this home)")
    uni.add_argument("--dry-run", action="store_true", help="print what would change, write nothing")
    uni.add_argument("--home", default="", help="home directory to write under (default: ~)")
    uni.set_defaults(func=cmd_hook_uninstall)

    v = sub.add_parser("serve", parents=[common], help="MCP server over stdio")
    v.add_argument("--git-status", action="store_true",
                   help="experimental: let repeated focus requests list files from HEAD plus git status")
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
