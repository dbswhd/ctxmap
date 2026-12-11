"""ctxmap command line: index / map / focus / find / stats / usage / handoff / hook / serve (MCP over stdio) / ui."""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

from . import find, handoff, hooks, query, render, store, usage


def _open(root: str, full: bool = False):
    root_path = Path(root).resolve()
    try:
        return _update_index(root_path, full)
    except sqlite3.DatabaseError as exc:
        if not store.is_corrupt(exc):
            raise

    db = store.db_path(root_path)
    # Only recovery contenders need this lock. Retry in case one already rebuilt.
    with closing(sqlite3.connect(db.with_suffix(".recovery"), timeout=30)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        try:
            return _update_index(root_path, full)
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


def _update_index(root: Path, full: bool):
    conn = store.connect(root)
    try:
        return root, conn, store.update(root, conn, full=full)
    except BaseException:
        conn.close()
        raise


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
               ignore_case: bool, backend: str, full: bool = False, source: str = "cli",
               *, include_matches: bool = False) -> dict:
    t0 = time.perf_counter()
    root_path, conn, check = _open(root, full)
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


def _session_span(group: dict) -> str:
    if not group["first"] or not group["last"]:
        return ""
    return f" · {group['first'][11:16]}-{group['last'][11:16]}"


def _session_rows(report: dict, current: str, detail: bool) -> list[str]:
    """The `sessions` block: one line by default, one line per session with --sessions."""
    if not report["count"]:
        if current:
            return [f"sessions    {current[:12]} · 0 calls in this session"]
        return ["sessions    no session file - hooks are not writing one (.ctxmap/session)"]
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


def _claude_rows(report: dict) -> list[str]:
    """The `claude` block: what the agent's own logs say the context really cost.

    `usage.jsonl` counts what ctxmap handed over; only this half says whether those
    handovers landed in a conversation already carrying 200k tokens.
    """
    if not report.get("available"):
        return [
            f"claude      {report['dir']} not found - Claude Code keeps its session logs there"
            f" (--claude-dir or {usage.CLAUDE_ENV})"
        ]
    if not report["sessions"]:
        where = report["dir"] if report["scope"] == "all" else f"{report['dir']}/{report['scope']}"
        hint = "" if report["scope"] == "all" else " - try --all-repos"
        since = f" since {report['since']}" if report.get("since") else ""
        return [f"claude      0 sessions in {where}{since}{hint}"]

    sessions = report["sessions"]
    since = f" · since {report['since']}" if report.get("since") else ""
    out = [
        f"claude      {sessions:,} session{'s' if sessions != 1 else ''} · {report['requests']:,} requests"
        f" · avg {report['avg_context']:,} tok/request (median {report['median_context']:,}){since}"
    ]
    if report["sidechain_requests"]:
        side = report["sidechain_requests"]
        out.append(
            f"claude      subagent {side:,} request{'s' if side != 1 else ''}"
            f" · {_big(report['sidechain_context'])} tok - outside the buckets below"
        )
    out.append(
        f"claude      over 150k  {report['over']:,} requests ({report['over_requests_pct']:.1f}%)"
        f" · {report['over_context_pct']:.1f}% of {_big(report['context'])} context tokens"
    )
    for index, bucket in enumerate(report["buckets"]):
        lead = "claude ctx " if index == 0 else "           "
        out.append(
            f"{lead} {bucket['label']:>9}  {bucket['requests']:>5,} ({bucket['requests_pct']:>5.1f}%)"
            f" · {_big(bucket['context']):>7} tok"
        )
    if report["scope"] == "all" and len(report["projects"]) > 1:
        out.append(f"claude repo  {len(report['projects'])} projects, by context")
        for project in report["projects"][:5]:
            count = project["sessions"]
            out.append(
                f"  {project['name'][-34:]:<34}{count:>3} session{'s' if count != 1 else ' '}"
                f" · {project['requests']:>4} req · avg {project['avg_context']:>7,} tok"
            )
        if len(report["projects"]) > 5:
            out.append(f"  ... {len(report['projects']) - 5} more")
    latest = report.get("latest")
    if latest:
        out.append(
            f"claude last {latest['start'][:16]} · {latest['id'][:12]}"
            f" · {latest['requests']} req · avg {latest['avg_context']:,} tok"
        )
    unread = report.get("files_total", 0) - report.get("files", 0)
    if unread > 0:
        out.append(f"claude      {unread:,} older log files not read (newest {report['files']:,} first)")
    return out


def cmd_usage(args) -> int:
    root_path = Path(args.root).resolve()
    rows = usage.read(root_path)
    current = usage.read_session(root_path).get("id", "")
    if args.current and not current:
        print("ctxmap usage: no session recorded in .ctxmap/session - hooks are not writing one", file=sys.stderr)
    report = usage.sessions(rows, current if args.current else "")
    want_claude = bool(args.sessions or args.all_repos or args.since or args.claude_dir)
    claude = None
    if want_claude:
        claude = usage.claude_usage(
            root_path,
            claude_dir_override=args.claude_dir,
            all_repos=args.all_repos,
            since=args.since,
        )
    if args.json:
        payload = {"usage": usage.summary(rows), "sessions": report}
        if claude is not None:
            payload["claude"] = claude
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    lines = _usage_rows(root_path)
    lines.extend(_session_rows(report, current if args.current else "", args.sessions))
    if claude is not None:
        lines.extend(_claude_rows(claude))
    print("\n".join(lines))
    return 0


def cmd_handoff(args) -> int:
    if args.auto:
        res = handoff.write_auto(args.root, args.transcript, None, save=args.write)
        if args.json:
            print(json.dumps({k: v for k, v in res.items() if k != "text"}, ensure_ascii=False, indent=2))
        elif args.write:
            if res.get("written"):
                print(f"wrote {res['note']} · baseline {res['baseline'] or 'none'} · goal {'from the transcript' if res['goal'] else 'empty (placeholder left)'}")
            elif res.get("unchanged"):
                print(f"{res['note']} unchanged - not rewritten")
            else:
                print(f"could not write {res['note']}: {res.get('error', 'unknown error')}", file=sys.stderr)
                return 1
        else:
            print(res["text"], end="")
        return 0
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
        return handoff.hook(args.event, args.agent, args.rest, args.root)
    except Exception:  # noqa: BLE001 - a hook must never fail
        return 0


def cmd_hook_install(args) -> int:
    results = hooks.install(home=args.home or None, agents=args.agent, bin_path=args.bin,
                            dry_run=args.dry_run, force=args.force)
    print(hooks.render("install", hooks.resolve_command(args.bin), results,
                       args.dry_run, args.home or None))
    return 1 if any(r.action == "error" for r in results) else 0


def cmd_hook_uninstall(args) -> int:
    results = hooks.uninstall(home=args.home or None, agents=args.agent, dry_run=args.dry_run)
    print(hooks.render("uninstall", [], results, args.dry_run, args.home or None))
    return 1 if any(r.action == "error" for r in results) else 0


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

    us = sub.add_parser("usage", help="tokens and milliseconds spent, grouped by agent session")
    us.add_argument("--root", default=".", help="repository root (default: .)")
    us.add_argument("--json", action="store_true", help="machine-readable output")
    us.add_argument("--sessions", action="store_true", help="one line per session, not just the latest")
    us.add_argument("--current", action="store_true", help="only the session in .ctxmap/session")
    us.add_argument("--all-repos", action="store_true",
                    help="aggregate every Claude project's logs, not just this repository's")
    us.add_argument("--since", default="",
                    help="with --sessions: only Claude sessions that started on or after YYYY-MM-DD")
    us.add_argument("--claude-dir", default="",
                    help="Claude Code projects directory (default ~/.claude/projects, else CTXMAP_CLAUDE_PROJECTS)")
    us.set_defaults(func=cmd_usage)

    h = sub.add_parser("handoff", help="session handoff note (docs/HANDOFF.md): read, --set, --auto, --brief, --check")
    h.add_argument("--root", default=".", help="repository root (default: .)")
    h.add_argument("--json", action="store_true", help="machine-readable output")
    h.add_argument("--full", action="store_true", help="print every changed file (default: 12 lines)")
    h.add_argument("--check", action="store_true", help="verdict only; exit 1 when the note is stale")
    h.add_argument("--set", action="store_true", help="write the note and record the baseline commit")
    h.add_argument("--stdin", action="store_true", help="read the note body from stdin (with --set)")
    h.add_argument("--auto", action="store_true", help="fill the mechanical sections from a transcript or payload")
    h.add_argument("--transcript", default="", help="session log to read (jsonl); last 400 lines")
    h.add_argument("--write", action="store_true", help="with --auto: save the note instead of printing it")
    h.add_argument("--brief", action="store_true", help="two lines, ~35 tokens, for a SessionStart hook")
    h.set_defaults(func=cmd_handoff)

    hook = sub.add_parser("hook", help="hook entry point for Claude Code, Codex and Antigravity; install/uninstall it")
    events = hook.add_subparsers(dest="event", required=True)
    for name, help_text in (
        ("session-start", "print the brief (JSON for Antigravity), record the session id"),
        ("stop", "auto-write the handoff note, then one line past CTXMAP_CONTEXT_WARN"),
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
    ins.add_argument("--force", action="store_true",
                     help="codex only: replace an unrelated `notify` (after a backup)")
    ins.add_argument("--home", default="", help="home directory to write under (default: ~)")
    ins.set_defaults(func=cmd_hook_install)

    uni = events.add_parser("uninstall", help="remove the ctxmap hook entries again, keeping every other hook")
    uni.add_argument("--agent", default="all", choices=["all", *hooks.AGENTS],
                     help="which agent (default: all of the ones installed in this home)")
    uni.add_argument("--dry-run", action="store_true", help="print what would change, write nothing")
    uni.add_argument("--home", default="", help="home directory to write under (default: ~)")
    uni.set_defaults(func=cmd_hook_uninstall)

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
