"""Compare two long-lived ctxmap MCP servers and rg on a pinned Django checkout."""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
from ctxmap import render, store  # noqa: E402

DJANGO = "bc833e8883db4a333a6485d91637b78c85e2b13b"
# Direct production call sites manually checked against Django 5.2.1.
SITES = {
    "smart_split": {"django/contrib/admin/options.py:1234", "django/template/base.py:326"},
    "unescape_string_literal": {"django/contrib/admin/options.py:1236", "django/template/base.py:839"},
    "escapejs": {"django/template/defaultfilters.py:82"},
    "flatatt": {"django/contrib/admin/helpers.py:246", "django/forms/widgets.py:87"},
}


@contextmanager
def server(source, root, *flags, env=()):
    with subprocess.Popen(
        [sys.executable, "-m", "ctxmap", "serve", "--root", str(root), *flags],
        cwd=source, env={**os.environ, "PYTHONPATH": str(source), **dict(env)},
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    ) as proc:
        def request(name, relations=False):
            args = {"target": name} if name else {}
            if relations:
                args["relations"] = True
            msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "ctxmap_focus" if name else "ctxmap_map", "arguments": args}}
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()
            result = json.loads(proc.stdout.readline())["result"]
            text = result["content"][0]["text"]
            if result["isError"]:
                raise RuntimeError(text)
            if relations and "## Source" in text:
                raise RuntimeError("Server did not recognize relations")
            return text

        try:
            request("smart_split")  # index creation, imports, tokenizer and path-cache warmup
            yield request
        finally:
            proc.stdin.close()
            proc.wait(timeout=30)


# --edits: (name, untracked cache, relations). One mutation per step, applied to both copies.
SCENARIOS = [
    ("clean", "off", True), ("clean", "enabled", True), ("clean", "primed", True), ("clean", "primed", False),
    *[(name, cache, True) for name in ("save", "new_file", "new_dir", "staged", "mixed", "commit")
      for cache in ("off", "primed")],
]
SAVED = ["django/utils/version.py", "django/utils/dates.py", "django/core/signals.py", "django/http/cookie.py"]


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True)


def mutate(root, scenario, step):
    """The edit made just before one request. `mixed` is mostly saves with some of everything."""
    if scenario == "mixed":
        scenario = ("save", "save", "save", "new_file", "save", "staged", "save", "new_dir", "unstage", "drop_dir")[step % 10]
    path = root / SAVED[step % len(SAVED)]
    if scenario in ("save", "staged"):
        with path.open("a") as out:
            out.write(f"# step {step}\n")
    if scenario == "staged":
        git(root, "add", SAVED[step % len(SAVED)])
    elif scenario == "new_file":
        (root / f"django/utils/bench_{step}.py").write_text(f"def bench_{step}(): pass\n")
    elif scenario == "new_dir":
        (root / f"django/bench_dir_{step}").mkdir()
        (root / f"django/bench_dir_{step}/mod.py").write_text("def mod(): pass\n")
    elif scenario == "unstage":
        git(root, "reset", "-q")
    elif scenario == "drop_dir":
        for found in root.glob("django/bench_dir_*"):
            (found / "mod.py").unlink()
            found.rmdir()
    elif scenario == "commit":
        git(root, "-c", "user.name=bench", "-c", "user.email=bench@example.org",
            "commit", "-q", "--allow-empty", "-m", "bench")


def prepare(root, cache):
    git(root, "reset", "-q", "--hard", DJANGO)
    git(root, "clean", "-qfd", "-e", ".cache")
    git(root, "config", "core.untrackedCache", "false" if cache == "off" else "true")
    if cache != "enabled":
        git(root, "update-index", "--untracked-cache" if cache == "primed" else "--no-untracked-cache")
    if cache == "primed":
        for _ in range(3):
            time.sleep(1)  # directories must be older than the index to be cached
            git(root, "status")


def index_rows(root):
    """The whole index with symbol ids replaced by what they identify."""
    where = "s.file, s.qualname, s.start_line"
    conn = sqlite3.connect(root / ".cache/ctxmap/index.db")
    try:
        return [sorted(conn.execute(sql), key=repr) for sql in (
            "SELECT path, lang FROM files",
            "SELECT file, name, qualname, kind, start_line, end_line, sig FROM symbols",
            f"SELECT {where}, e.dst_name, e.kind, e.line, e.member, e.owner"
            " FROM edges e LEFT JOIN symbols s ON s.id=e.src_id",
            f"SELECT {where}, a.dst_name, a.dst_module, a.line, a.kind"
            " FROM alias_calls a LEFT JOIN symbols s ON s.id=a.src_id",
            "SELECT key, value FROM meta WHERE key LIKE 'count.%' OR key LIKE 'entry:%'",
        )]
    finally:
        conn.close()


def summary(times):
    return {"median_ms": round(statistics.median(times), 2),
            "p95_ms": round(sorted(times)[math.ceil(.95 * len(times)) - 1], 2)}


def edits(django, baseline, rounds, only, flags):
    rng = random.Random(42)
    with tempfile.TemporaryDirectory() as temp:
        temp = Path(temp).resolve()
        roots = {key: temp / key / "django" for key in ("old", "new")}
        for root in roots.values():
            subprocess.run(["git", "clone", "-q", django.as_uri(), str(root)], check=True)
        traces = {key: temp / f"{key}.trace" for key in roots}
        report = {"revision": DJANGO, "serve_flags": flags, "rounds": rounds, "tokenizer": render.tokenizer_name(),
                  "git": git(django, "version").strip(), "scenarios": []}
        with server(baseline, roots["old"], *flags, env={"GIT_TRACE2": str(traces["old"])}) as old, \
                server(HERE, roots["new"], *flags, env={"GIT_TRACE2": str(traces["new"])}) as new:
            servers = {"old": old, "new": new}
            for scenario, cache, relations in SCENARIOS:
                if only and scenario not in only:
                    continue
                for key, root in roots.items():
                    prepare(root, cache)
                    servers[key]("smart_split", relations)  # absorb the reset's reindexing
                times, tokens = {k: [] for k in roots}, {k: [] for k in roots}
                repeats = {k: [] for k in roots}  # same request again: the tree stays dirty, nothing new to parse
                full = dict.fromkeys(roots, 0)
                same = exact = listed = 0
                names = list(SITES)
                for step in range(rounds * len(names)):
                    name = names[step % len(names)]
                    for root in roots.values():
                        mutate(root, scenario, step)
                    bodies = {}
                    for key in rng.sample(list(roots), 2):
                        offset = traces[key].stat().st_size
                        start = time.perf_counter()
                        text = servers[key](name, relations)
                        times[key].append((time.perf_counter() - start) * 1000)
                        with traces[key].open() as log:
                            log.seek(offset)
                            full[key] += any(" start " in line and " ls-files " in line and " --cached " in line
                                             for line in log)
                        tokens[key].append(render.count_tokens(text))
                        start = time.perf_counter()
                        servers[key](name, relations)
                        repeats[key].append((time.perf_counter() - start) * 1000)
                        bodies[key] = text.partition("\n[index]")[0].replace(str(temp / key), "<root>")
                        block = re.search(r"^## Callers .*?(?=^## |\Z)", text, re.M | re.S)
                        found = set(re.findall(r"^### .*?  (django/[^:]+:\d+)", block[0], re.M)) if block else set()
                        exact += SITES[name] == found
                    same += bodies["old"] == bodies["new"]
                    # Listing equivalence on both copies, so the extra reads warm them equally.
                    for key, root in roots.items():
                        listing = store.GitStatusListing()
                        listing(root)
                        matched = listing(root) == store.tracked_files(root)
                        listed += matched and key == "new"
                # The baseline relinks everything on every change, so equal rows = a correct increment.
                same_index = index_rows(roots["old"]) == index_rows(roots["new"])
                samples = rounds * len(names)
                report["scenarios"].append({
                    "scenario": scenario, "untracked_cache": cache, "relations": relations, "n": samples,
                    **{key: {**summary(times[key]), "repeat": summary(repeats[key]),
                             "mean_tokens": round(statistics.mean(tokens[key]), 1)} for key in roots},
                    "fallback": {key: f"{full[key]}/{samples}" for key in roots}, "same_index": same_index,
                    "same_response": f"{same}/{samples}", "same_listing": f"{listed}/{samples}",
                    "exact_callers": f"{exact}/{2 * samples}",
                })
                print(json.dumps(report["scenarios"][-1]), file=sys.stderr, flush=True)
        print(json.dumps(report, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("django", type=Path)
    parser.add_argument("baseline", type=Path, help="directory containing the old ctxmap package")
    parser.add_argument("--rounds", type=int, default=10)
    parser.add_argument("--listing", action="store_true",
                        help="compare map and relations on two versions supporting --relations")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--git-status", action="store_true",
                      help="edit private clones while comparing both versions under `serve --git-status`")
    mode.add_argument("--edits", action="store_true", help="the same comparison with a plain `serve` on both")
    parser.add_argument("--only", action="append", help="with --edits/--git-status: run just this scenario (repeatable)")
    args = parser.parse_args()
    root = args.django.resolve()
    rev = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    if rev != DJANGO or args.rounds < 1:
        parser.error("Use Django 5.2.1 and at least one round")
    if not (args.baseline / "ctxmap/__main__.py").is_file():
        parser.error("Baseline package missing")
    if args.git_status or args.edits:
        flags = ["--git-status"] if args.git_status else []
        return edits(root, args.baseline.resolve(), args.rounds, args.only, flags)
    rng = random.Random(42)
    with server(args.baseline.resolve(), root) as old, server(HERE, root) as new:
        # rg returns lines only. Timing and cost omit interpretation and follow-up reads.
        def search(name):
            return subprocess.check_output(
                ["rg", "--no-config", "-n", "-g", "*.py", rf"\b{name}\(", "django"],
                cwd=root, text=True,
            )

        search("smart_split")
        methods = {"old": old, "full": new, "relations": lambda name: new(name, True), "rg": search}
        if args.listing:
            methods = {"old_map": old, "map": new, "old_relations": lambda name: old(name, True),
                       "relations": lambda name: new(name, True)}
        report = {"revision": rev, "rounds": args.rounds, "tokenizer": render.tokenizer_name()}
        elapsed = {key: [] for key in methods}
        tokens = {key: [] for key in methods}
        exact = dict.fromkeys(methods, 0)
        reference_map = None
        for _ in range(args.rounds):
            jobs = [(k, name) for k in methods for name in ([None] if k.endswith("map") else SITES)]
            rng.shuffle(jobs)
            for key, name in jobs:
                start = time.perf_counter()
                text = methods[key](name)
                elapsed[key].append((time.perf_counter() - start) * 1000)
                tokens[key].append(render.count_tokens(text))
                if name is None:
                    body = text.partition("\n[index]")[0]
                    if not body.startswith("# ctxmap map") or "## Modules" not in body:
                        raise RuntimeError("Incomplete map response")
                    if reference_map is None:
                        reference_map = body
                    elif body != reference_map:
                        raise RuntimeError("Map output changed between requests")
                    exact[key] += 1
                elif key == "rg":
                    # Raw text contains definitions and doctests. Count coverage only.
                    locations = set(re.findall(r"^(django/[^:]+:\d+):", text, re.M))
                    exact[key] += SITES[name] <= locations
                else:
                    block = re.search(r"^## Callers .*?(?=^## |\Z)", text, re.M | re.S)
                    locations = set(re.findall(r"^### .*?  (django/[^:]+:\d+)", block[0], re.M)) if block else set()
                    exact[key] += SITES[name] == locations
        for key, times in elapsed.items():
            report[key] = {
                "n": len(times), "median_ms": round(statistics.median(times), 2),
                "p95_ms": round(sorted(times)[math.ceil(.95 * len(times)) - 1], 2),
                "mean_tokens": round(statistics.mean(tokens[key]), 1),
                "covered" if key == "rg" else "exact": exact[key],
            }
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
