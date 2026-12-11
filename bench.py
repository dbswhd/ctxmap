"""Measure ctxmap on a repository and print a compact table.

Usage:
    .venv/bin/python bench.py                 # this repository
    .venv/bin/python bench.py path/to/repo    # any repository
    .venv/bin/python bench.py . --target fit --target update

Numbers reported: index size and build time, the cost of a no-change
incremental check, and how many tokens `focus` spends on a symbol compared with
reading every related file whole.  Results are written to `bench-results.json`
(git-ignored), which also keeps the rendered output of each target.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ctxmap import query, render, store  # noqa: E402

HERE = Path(__file__).resolve().parent
OUT = HERE / "bench-results.json"


def run_cli(*args: str, root: Path, env: dict | None = None) -> tuple[float, dict]:
    t0 = time.perf_counter()
    full_env = {**os.environ, "CTXMAP_NO_LOG": "1", **(env or {})}
    out = subprocess.run(
        [sys.executable, "-m", "ctxmap", *args, "--root", str(root), "--json"],
        capture_output=True, text=True, cwd=str(HERE), env=full_env,
    )
    wall = (time.perf_counter() - t0) * 1000.0
    data = json.loads(out.stdout) if out.stdout.strip().startswith("{") else {}
    return wall, data


def related_files(conn, name: str, prefer_file: str) -> list[str]:
    """The files `focus` actually reads out: definition, callers, tests."""
    files = {prefer_file}
    for kind in ("calls", "tests"):
        for (path,) in conn.execute(
            "SELECT DISTINCT s.file FROM edges e JOIN symbols s ON s.id=e.src_id"
            " WHERE e.kind=? AND e.dst_name=?", (kind, name)):
            files.add(path)
    return sorted(files)


def default_targets(conn) -> list[str]:
    names = [h["name"] for h in query.hubs(conn, limit=2)]
    names += [e["name"] for e in query.entry_points(conn, limit=2)]
    return list(dict.fromkeys(names))[:3]


def bench(root: Path, targets: list[str]) -> dict:
    root = root.resolve()
    db = store.db_path(root)
    if db.parent.exists():
        subprocess.run(["rm", "-rf", str(db.parent)], check=True)

    t0 = time.perf_counter()
    conn = store.connect(root)
    full = store.update(root, conn, full=True)
    full_wall = (time.perf_counter() - t0) * 1000.0
    db_bytes = db.stat().st_size
    chosen = targets or default_targets(conn)
    conn.close()

    walls, checks = [], []
    for _ in range(5):
        w, d = run_cli("map", root=root)
        walls.append(w)
        checks.append(d["check"]["total_ms"])

    out = {
        "repo": root.name,
        "root": str(root),
        "files": full["files"],
        "symbols": full["symbols"],
        "modules": full["modules"],
        "edges": full["edges"],
        "db_bytes": db_bytes,
        "db_kib": round(db_bytes / 1024, 1),
        "full_index_ms_reported": full["total_ms"],
        "full_index_ms_wall": round(full_wall, 1),
        "full_parse_ms": full["parse_ms"],
        "nochange_ms_reported_median": round(statistics.median(checks), 2),
        "nochange_ms_reported_min": round(min(checks), 2),
        "nochange_ms_wall_median": round(statistics.median(walls), 1),
        "tokenizer": render.tokenizer_name(),
        "targets": {},
    }

    conn = store.connect(root)
    for target in chosen:
        kind, obj, _cands = query.resolve(conn, target)
        if kind == "missing":
            continue
        payload = query.focus_payload(root, conn, target, store.update(root, conn))
        res = render.fit(payload, 1800)
        if kind == "symbol":
            prefer, name = obj["file"], obj["name"]
            span = obj["end_line"] - obj["start_line"] + 1
            line = obj["start_line"]
        else:
            prefer, name = obj, Path(obj).stem
            span = len(query.read_lines(root, obj))
            line = 1
        files = related_files(conn, name, prefer)
        baseline = sum(render.count_tokens("\n".join(query.read_lines(root, f))) for f in files)
        out["targets"][target] = {
            "kind": kind,
            "location": f"{prefer}:{line}",
            "lines": span,
            "focus_tokens": res["tokens"],
            "budget": res["budget"],
            "trimmed": res["trimmed"],
            "related_files": files,
            "related_file_tokens": baseline,
            "saving_pct": round(100 * (1 - res["tokens"] / baseline), 1) if baseline else None,
            "sample": res["text"],
        }
    conn.close()
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="Benchmark ctxmap.")
    ap.add_argument("roots", nargs="*", default=["."], help="repository roots (default: .)")
    ap.add_argument("--target", action="append", default=[], help="symbol to focus (repeatable)")
    args = ap.parse_args()

    results = [bench(Path(r), args.target) for r in args.roots]
    OUT.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")

    for r in results:
        print(f"\n== {r['repo']}  ({r['root']})")
        print(f"   files {r['files']} · symbols {r['symbols']} · edges {r['edges']} · db {r['db_kib']} KiB")
        print(f"   full index {r['full_index_ms_wall']:.0f} ms wall"
              f" ({r['full_index_ms_reported']:.0f} ms engine, parse {r['full_parse_ms']:.0f} ms)")
        print(f"   no-change check {r['nochange_ms_reported_median']:.1f} ms engine"
              f" / {r['nochange_ms_wall_median']:.0f} ms wall")
        for name, t in r["targets"].items():
            print(f"   focus {name:<20} {t['focus_tokens']:>5} tok vs {t['related_file_tokens']:>6} tok"
                  f" in {len(t['related_files'])} files  ({t['saving_pct']}% less)")
    print(f"\nwrote {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
