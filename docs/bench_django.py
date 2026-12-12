"""Compare two long-lived ctxmap MCP servers and rg on a pinned Django checkout."""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import statistics
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
from ctxmap import render  # noqa: E402

DJANGO = "bc833e8883db4a333a6485d91637b78c85e2b13b"
# Direct production call sites manually checked against Django 5.2.1.
SITES = {
    "smart_split": {"django/contrib/admin/options.py:1234", "django/template/base.py:326"},
    "unescape_string_literal": {"django/contrib/admin/options.py:1236", "django/template/base.py:839"},
    "escapejs": {"django/template/defaultfilters.py:82"},
    "flatatt": {"django/contrib/admin/helpers.py:246", "django/forms/widgets.py:87"},
}


@contextmanager
def server(source, root):
    with subprocess.Popen(
        [sys.executable, "-m", "ctxmap", "serve", "--root", str(root)],
        cwd=source, env={**os.environ, "PYTHONPATH": str(source)},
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("django", type=Path)
    parser.add_argument("baseline", type=Path, help="directory containing the old ctxmap package")
    parser.add_argument("--rounds", type=int, default=10)
    parser.add_argument("--listing", action="store_true",
                        help="compare map and relations on two versions supporting --relations")
    args = parser.parse_args()
    root = args.django.resolve()
    rev = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    if rev != DJANGO or args.rounds < 1:
        parser.error("Use Django 5.2.1 and at least one round")
    if not (args.baseline / "ctxmap/__main__.py").is_file():
        parser.error("Baseline package missing")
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
