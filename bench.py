"""Measure ctxmap on a repository and print a compact table.

Usage:
    .venv/bin/python bench.py --quality       # fixed retrieval tasks vs rg
    .venv/bin/python bench.py                 # this repository
    .venv/bin/python bench.py path/to/repo    # any repository
    .venv/bin/python bench.py . --target fit --target update

Numbers reported: index size and build time, the cost of a no-change
incremental check, and how many tokens `focus` spends on a symbol compared with
reading whole files with same-name edges (including unrelated hits).
The git-ignored `bench-results.json` also keeps each rendered target.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from contextlib import closing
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
    """Definition plus every file with a same-name call/test edge, even hidden hits."""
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


# Small executable Python corpus. Each call is one line below its def so the
# shell strategy needs only a local read, never an index or the answer key.
FIXTURE = {
    "shop/__init__.py": "",
    "shop/prices.py": """def discount(price):
    return price // 10

def subtotal(price):
    return price - discount(price)

def double(price):
    return price * 2
""",
    "shop/orders.py": """from .prices import subtotal, double as twice

def checkout(price):
    return subtotal(price)

def pair(price):
    return twice(price)
""",
    "other.py": """def subtotal(price, /):
    return price

def unrelated(price):
    return subtotal(price)
""",
    "test_shop.py": """from shop.prices import discount, subtotal
from shop.orders import checkout, pair

def test_discount():
    assert discount(20) == 2

def test_subtotal():
    assert subtotal(20) == 18

def test_checkout():
    assert checkout(20) == 18

def test_pair():
    assert pair(20) == 40
""",
}

# Direct production callers, tests within three hops.
GOLD = {
    "discount": ({"shop/prices.py:subtotal"},
                 {"test_shop.py:test_discount", "test_shop.py:test_subtotal", "test_shop.py:test_checkout"}),
    "subtotal": ({"shop/orders.py:checkout"},
                 {"test_shop.py:test_subtotal", "test_shop.py:test_checkout"}),
    "double": ({"shop/orders.py:pair"}, {"test_shop.py:test_pair"}),
}


def focus_task(root, conn, target, *, session=None):
    costs = []
    for budget in (256, 1800):
        check = store.update(root, conn, session=session)
        payload = query.focus_payload(root, conn, target, check, budget=budget, relations=True)
        result = render.fit(payload, budget)
        costs.append(result["tokens"])
        # This task asks for callers and tests only. Extra callee detail cannot change the answer.
        if not any(t.split("(")[0] in {"callers", "tests"} for t in result["trimmed"]):
            break
    callers, tests = set(), set()
    section = ""
    for line in result["text"].splitlines():
        if line.startswith("## "):
            section = line.split()[1]
        match = re.match(r"### (\w+) +([\w./]+\.py):\d+", line)
        if match and section in ("Callers", "Tests"):
            name, path = match.groups()
            if section == "Tests":
                tests.add(f"{path}:{name}")
            elif not name.startswith("test_"):
                callers.add(f"{path}:{name}")
    return callers, tests, costs


def rg_task(root, name):
    callers, tests, costs = set(), set(), []

    def search(words, production):
        pattern = r"\b(?:" + "|".join(sorted(words)) + r")\b"
        proc = subprocess.run(
            ["rg", "--no-config", "--sort", "path", "-n", "-H", "-g", "*.py", pattern],
            cwd=root, capture_output=True, text=True, stdin=subprocess.DEVNULL,
        )
        if proc.returncode not in (0, 1):
            raise RuntimeError(proc.stderr)
        if proc.stdout:
            costs.append(render.count_tokens(proc.stdout))
        aliases = set()
        for hit in proc.stdout.splitlines():
            path, number, line = hit.split(":", 2)
            aliases.update(re.findall(pattern + r" as (\w+)", line))
            if not line.startswith(" ") or not re.search(pattern + r"\(", line):
                continue
            i = int(number) - 1
            lines = (root / path).read_text(encoding="utf-8").splitlines()
            costs.append(render.count_tokens(f"{path}:{i}\n" + "\n".join(lines[i-1:i+1])))
            symbol = re.match(r"def (\w+)\(", lines[i - 1]).group(1)
            if symbol.startswith("test_"):
                tests.add(f"{path}:{symbol}")
            else:
                production.add(f"{path}:{symbol}")
        return aliases

    words = {name}
    for hop in range(3):
        production = callers if hop == 0 else set()
        aliases = search(words, production)
        if aliases:
            search(aliases, production)
        words = {s.split(":")[1] for s in production}
        if not words:
            break
    return callers, tests, costs


def score(expected, observed):
    gold_callers, gold_tests = expected
    callers, tests, costs = observed
    return {
        "callers": sorted(callers), "tests": sorted(tests),
        "caller_precision": len(callers & gold_callers) / max(1, len(callers)),
        "caller_recall": len(callers & gold_callers) / len(gold_callers),
        "test_recall": len(tests & gold_tests) / len(gold_tests),
        "task_success": callers == gold_callers and tests == gold_tests,
        "response_tokens": costs, "total_tokens": sum(costs),
    }


def edit_success(target, result):
    """Make price keyword-only and migrate calls in retrieved functions, then run the fixture."""
    selected = set(result["callers"]) | set(result["tests"])
    spelling = "twice" if target == "double" else target
    with tempfile.TemporaryDirectory() as directory:
        for path, source in FIXTURE.items():
            if path == "shop/prices.py":
                source = source.replace(f"def {target}(price):", f"def {target}(*, price):")
            lines = source.splitlines(keepends=True)
            for i, line in enumerate(lines):
                header = re.match(r"def (\w+)\(", line)
                if header and f"{path}:{header[1]}" in selected:
                    # The controlled fixture places each call immediately below its def.
                    lines[i + 1] = lines[i + 1].replace(f"{spelling}(", f"{spelling}(price=")
            file = Path(directory) / path
            file.parent.mkdir(exist_ok=True)
            file.write_text("".join(lines), encoding="utf-8")
        # Only execute the built-in fixture, never code from a benchmarked repository.
        check = """import sys
sys.path.insert(0, '.')
import other, test_shop
for name, test in vars(test_shop).items():
    if name.startswith('test_'):
        test()
assert other.unrelated(5) == 5
"""
        return subprocess.run([sys.executable, "-I", "-S", "-c", check], cwd=directory,
                              capture_output=True, timeout=10).returncode == 0


def quality(repeats=10):
    render.count_tokens("warm up tokenizer")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        for path, source in FIXTURE.items():
            file = root / path
            file.parent.mkdir(exist_ok=True)
            file.write_text(source, encoding="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        subprocess.run(["git", "add", "."], cwd=root, check=True)
        report = {"tokenizer": render.tokenizer_name(), "repeats": repeats}
        with closing(store.connect(root)) as conn:
            store.update(root, conn, full=True)
            session = store.UpdateSession()
            for method in ("focus", "rg"):
                elapsed, tasks = [], {}
                for name, expected in GOLD.items():
                    for run in range(repeats):
                        start = time.perf_counter()
                        observed = (focus_task(root, conn, name, session=session) if method == "focus"
                                    else rg_task(root, name))
                        elapsed.append((time.perf_counter() - start) * 1000)
                        if run == 0:
                            tasks[name] = score(expected, observed)
                for name, result in tasks.items():
                    result["edit_success"] = edit_success(name, result)
                metrics = ("caller_precision", "caller_recall", "test_recall", "task_success", "edit_success")
                report[method] = {
                    **{key: statistics.mean(t[key] for t in tasks.values()) for key in metrics},
                    "total_tokens": sum(t["total_tokens"] for t in tasks.values()),
                    "p95_ms": round(sorted(elapsed)[math.ceil(.95 * len(elapsed)) - 1], 2),
                    "tasks": tasks,
                }
        return report


def main() -> int:
    ap = argparse.ArgumentParser(description="Benchmark ctxmap.")
    ap.add_argument("roots", nargs="*", default=["."], help="repository roots (default: .)")
    ap.add_argument("--target", action="append", default=[], help="symbol to focus (repeatable)")
    ap.add_argument("--quality", action="store_true", help="compare fixed retrieval tasks with rg + line reads")
    args = ap.parse_args()
    if args.quality:
        if not shutil.which("rg"):
            ap.error("--quality requires ripgrep (rg) on PATH")
        data = json.dumps(quality(), indent=2)
        OUT.write_text(data, encoding="utf-8")
        print(data)
        return 0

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
                  f" in {len(t['related_files'])} whole candidate files  ({t['saving_pct']}% less)")
    print(f"\nwrote {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
