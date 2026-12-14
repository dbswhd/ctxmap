"""Replay the ctxmap calls of the A/B pilot against three MCP servers: the pilot's, #21 and this tree.

    python replay.py > replay-p1.json        # no model calls; needs tiktoken and rg

AB_WORK (default ~/.cache/ctxmap-ab) holds runs.jsonl, raw/, patches/ and the django and
click clones. The logs are only read: no logged shell command is executed. Every call runs
in a throwaway snapshot of the task's parent commit, over real MCP stdio.
"""
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
os.environ.setdefault("AB_WORK", str(Path.home() / ".cache/ctxmap-ab"))
sys.path[:0] = [str(HERE), str(REPO)]

import ab  # noqa: E402
import tiktoken  # noqa: E402
from ctxmap import find, store  # noqa: E402

BASE = "2a98cce"  # the server the pilot's B condition ran
PREV = "abf017e"  # #21: short answers, but a budget still selected the full pack
READ_ONLY = {"Read", "Grep", "Glob"}
ENC = tiktoken.get_encoding("cl100k_base")


def tokens(text):
    return len(ENC.encode(text, disallowed_special=()))


def logged_calls(run):
    """ctxmap calls of one raw log, joined to their results by tool-use id."""
    calls, order, requests = {}, [], []
    for line in (ab.WORK / "raw" / f"{run}.jsonl").read_text().splitlines():
        message = json.loads(line).get("message") or {}
        blocks = message.get("content")
        if not isinstance(blocks, list):
            continue
        if message.get("role") == "assistant" and message.get("id") not in requests:
            requests.append(message.get("id"))
        for block in blocks:
            if block.get("type") == "tool_use" and block["id"] not in calls:
                calls[block["id"]] = {"name": block["name"], "input": block["input"], "at": len(requests)}
                order.append(block["id"])
            elif block.get("type") == "tool_result" and block["tool_use_id"] in calls:
                body = block["content"]
                calls[block["tool_use_id"]]["result"] = body if isinstance(body, str) else "".join(
                    part.get("text", "") for part in body)
    dirty = False
    for use in order:
        call = calls[use]
        if call["name"].startswith("mcp__ctxmap__"):
            yield {**call, "tool": call["name"].rsplit("__", 1)[-1], "dirty": dirty,
                   "later_requests": len(requests) - call["at"]}
        elif call["name"] not in READ_ONLY:
            dirty = True  # the tree may no longer be the snapshot; report rather than guess


def ask(source, tool, arguments, cwd):
    """One call to `ctxmap serve` imported from `source`, over stdio."""
    messages = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                 "params": {"name": tool, "arguments": arguments}}]
    proc = subprocess.run(
        [sys.executable, "-m", "ctxmap", "serve", "--root", arguments["root"]], cwd=cwd,
        input="".join(json.dumps(m) + "\n" for m in messages), capture_output=True, text=True,
        check=True, env={**os.environ, "PYTHONPATH": str(source), "CTXMAP_NO_LOG": "1",
                         # the pilot's sandboxed server fitted budgets with the heuristic counter
                         "CTXMAP_TOKENIZER": "chars",
                         "PYTHONDONTWRITEBYTECODE": "1"})
    result = json.loads(proc.stdout.splitlines()[-1])["result"]
    if result["isError"]:
        raise RuntimeError(result["content"][0]["text"])
    return result["content"][0]["text"]


def listed_sizes(source, cwd):
    """Serialized size of what a server offers: its tool definitions and instructions."""
    messages = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
    proc = subprocess.run([sys.executable, "-m", "ctxmap", "serve"], cwd=cwd,
                          input="".join(json.dumps(m) + "\n" for m in messages), capture_output=True,
                          text=True, check=True, env={**os.environ, "PYTHONPATH": str(source),
                                                      "PYTHONDONTWRITEBYTECODE": "1"})
    init, listed = [json.loads(line)["result"] for line in proc.stdout.splitlines()]
    return {"tools_list_tokens": tokens(json.dumps(listed["tools"], ensure_ascii=False)),
            "instructions_tokens": tokens(init["instructions"])}


def stable(text):
    """Drop what legitimately differs between two runs: timings, the index line and the
    hash and date of the snapshot's own base commit."""
    text = re.sub(r"(?m)^\[(index|tokens)[^\n]*$", "", text)
    text = re.sub(r"(?m)^( +)[0-9a-f]{7,} \d{4}-\d\d-\d\d base$", r"\1base", text)
    return re.sub(r"\d+(\.\d+)?ms", "Nms", text).strip()


# --- what an answer still shows ----------------------------------------------

def shown_lines(text):
    """{path: line numbers} an answer points at, for both output shapes."""
    seen, path = {}, None
    for line in text.splitlines():
        if line.startswith("also: "):
            for item in line[6:].split(" · "):
                name, _, numbers = item.rpartition(":")
                numbers = re.sub(r"\(\+\d+\)", "", numbers)
                seen.setdefault(name, set()).update(int(n) for n in re.findall(r"\d+", numbers))
        elif match := re.match(r"## .*?· (\S+?)(?::\d+-\d+)? · \d+ hits? \(line ([^)]*)\)", line) or \
                re.match(r"## (\S+) · \d+ hits? \(line ([^)]*)\)", line):
            path = match[1]
            seen.setdefault(path, set()).update(int(n) for n in re.findall(r"\d+", match[2]))
        elif match := re.match(r"(?:### | {2}→ ).*?(\S+\.\w+):(\d+(?:,\d+)*)", line):
            seen.setdefault(match[1], set()).update(map(int, match[2].split(",")))
            path = None
        elif path and (match := re.match(r"\s*(\d+)\| ", line)):
            seen[path].add(int(match[1]))
        elif re.match(r"\S+\.\w+$", line):
            path = line  # compact file heading
            seen.setdefault(path, set())
        elif path and (match := re.match(r" {2}([\d,]+)(?:\(\+\d+\))?[ :]", line)):
            seen[path].update(int(n) for n in match[1].split(","))
        elif line.startswith("## "):
            path = None
    return seen


def patch_targets(diff):
    """{non-test path: old-side line numbers} of the lines a patch changes."""
    targets, path, old = {}, None, 0
    for line in diff.splitlines():
        if line.startswith("diff --git"):
            path = None
        elif line.startswith("--- "):
            name = line[6:]
            path = None if line.endswith("/dev/null") or name.startswith("tests/") else name
        elif match := re.match(r"@@ -(\d+)", line):
            old = int(match[1])
        elif path and line[:1] == "-" and not line.startswith("---"):
            targets.setdefault(path, set()).add(old)
            old += 1
        elif path and line[:1] == "+" and not line.startswith("+++"):
            targets.setdefault(path, set()).add(max(1, old - 1))
        elif line[:1] == " ":
            old += 1
    return targets


def kept(text, targets, symbols, hits):
    """Which answer files, symbols, matching lines and patch locations `text` names."""
    lines = shown_lines(text)
    return {
        "files": {p for p in targets if p in text},
        "symbols": {s for p, s in symbols if p in text and re.search(rf"(?<![\w.]){re.escape(s)}(?!\w)", text)},
        "hit_lines": {(h.path, h.line) for h in hits
                      if h.path in targets and h.line in lines.get(h.path, ())},
        # a changed line counts as located when a shown line is within 8 of it (find's own context)
        "patch_lines": {(p, n) for p, numbers in targets.items() for n in numbers
                        if any(abs(n - seen) <= 8 for seen in lines.get(p, ()))},
    }


def enclosing(snapshot, targets):
    conn = store.connect(snapshot)
    store.update(snapshot, conn)
    out = set()
    for path, numbers in targets.items():
        for n in numbers:
            row = conn.execute(
                "SELECT qualname FROM symbols WHERE file=? AND kind<>'module' AND ? BETWEEN start_line AND end_line"
                " ORDER BY end_line-start_line LIMIT 1", (path, n)).fetchone()
            if row:
                out.add((path, row[0]))
    conn.close()
    return out


# --- replay ------------------------------------------------------------------

def replay_call(call, run, task, sources, work):
    """Restore the snapshot at the path the run had: the root line counts against the budget."""
    snap = Path(call["input"]["root"])
    if snap.parent.parent != ab.RUNS or snap.parent.exists():
        raise SystemExit(f"will not restore over {snap}")
    try:
        ab.snapshot(task, snap)
        return measure(call, run, task, sources, work, snap)
    finally:
        shutil.rmtree(snap.parent, ignore_errors=True)


def measure(call, run, task, sources, work, snap):
    arguments = dict(call["input"])
    unbudgeted = {k: v for k, v in arguments.items() if k != "budget"}

    def answer(source, args):
        store_dir = snap / ".cache"
        if store_dir.exists():
            shutil.rmtree(store_dir)
        return ask(source, call["tool"], args, work)

    old_src, prev_src = sources
    texts = {"first": answer(old_src, arguments), "prev": answer(prev_src, arguments),
             "new": answer(REPO, arguments),
             "prev_detail": answer(prev_src, {**unbudgeted, "detail": True}),
             "detail": answer(REPO, {**arguments, "detail": True}),  # keeps the agent's own budget
             "detail_default": answer(REPO, {**unbudgeted, "detail": True})}

    fix = ab.git(ab.WORK / task["repo"], "diff", "--no-renames", task["fix"] + "~1", task["fix"]).decode()
    patch = (ab.WORK / "patches" / f"{run}.diff").read_text()
    targets = patch_targets(fix)
    for path, numbers in patch_targets(patch).items():
        targets.setdefault(path, set()).update(numbers)
    symbols = enclosing(snap, targets)
    hits = find.search(snap, call["input"]["pattern"]).hits if "pattern" in call["input"] else []
    seen = {name: kept(text, targets, symbols, hits) for name, text in texts.items()}

    def retention(name):
        was, now = seen["first"], seen[name]
        return {key: {"old": len(was[key]), "new": len(now[key]), "lost": len(was[key] - now[key])}
                for key in was}

    row = {
        "run": run, "task": task["id"], "tool": call["tool"],
        "query": call["input"].get("pattern") or call["input"].get("target"),
        "budget": call["input"].get("budget"), "later_requests": call["later_requests"],
        "tokens": {"logged": tokens(call["result"]), **{name: tokens(text) for name, text in texts.items()}},
        "first_matches_log": stable(texts["first"]) == stable(call["result"]),
        "kept_prev": retention("prev"), "kept_new": retention("new"),
        # what the pilot's answer had and neither the short answer nor that follow-up names
        "unrecovered": {follow: {key: len(seen["first"][key] - seen["new"][key] - seen[follow][key])
                                 for key in seen["first"]} for follow in ("detail", "detail_default")},
    }
    for name in ("prev", "new"):
        row[f"{name}_lost"] = any(v["lost"] for v in row[f"kept_{name}"].values())
    return row


def summarize(rows, column, base="first"):
    old = sum(r["tokens"][base] for r in rows)
    new = sum(column(r) for r in rows)
    return {"calls": len(rows), "before": old, "after": new, "saved": old - new,
            "saved_pct": round(100 * (old - new) / old, 1),
            "median_call_after": statistics.median(column(r) for r in rows),
            "max_call_after": max(column(r) for r in rows),
            "worse_calls": sum(column(r) > r["tokens"][base] for r in rows),
            # estimate only: every later request is assumed to carry the answer again
            "est_saved_x_later_requests": sum((r["tokens"][base] - column(r)) * r["later_requests"] for r in rows)}


def with_follow_up(name, follow):
    return lambda r: r["tokens"][name] + (r["tokens"][follow] if r[f"{name}_lost"] else 0)


COLUMNS = {
    "prev": lambda r: r["tokens"]["prev"],
    "prev_plus_detail_when_lost": with_follow_up("prev", "prev_detail"),
    "new": lambda r: r["tokens"]["new"],
    "new_plus_detail_when_lost": with_follow_up("new", "detail"),
    "new_plus_default_detail_when_lost": with_follow_up("new", "detail_default"),
    "new_plus_detail_always": lambda r: r["tokens"]["new"] + r["tokens"]["detail"],
}


def compare(rows):
    """Against the pilot's server, and what this tree adds on top of #21."""
    return {"vs_first": {name: summarize(rows, column) for name, column in COLUMNS.items()},
            "vs_prev": {name: summarize(rows, COLUMNS[name], "prev")
                        for name in ("new", "new_plus_detail_when_lost")}}


def main():
    runs = [json.loads(line) for line in (ab.WORK / "runs.jsonl").read_text().splitlines()]
    tasks = {t["id"]: t for t in ab.tasks()}
    rows, excluded = [], []
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp).resolve()
        sources = [work / "first", work / "prev"]
        for source, commit in zip(sources, (BASE, PREV)):
            source.mkdir()
            tar = ab.git(REPO, "archive", commit, "ctxmap")
            subprocess.run(["tar", "-x", "-C", str(source)], input=tar, check=True)
        sizes = {name: listed_sizes(source, work) for name, source in zip(("first", "prev", "new"), (*sources, REPO))}
        for r in runs:
            if r["cond"] != "B":
                continue
            found = list(logged_calls(r["run"]))
            if not found:
                excluded.append({"run": r["run"], "reason": "no ctxmap call"})
            for n, call in enumerate(found):
                if call["dirty"] or "result" not in call:
                    excluded.append({"run": r["run"], "call": n, "reason": "tree may differ or no result"})
                    continue
                rows.append(replay_call(call, r["run"], tasks[r["task"]], sources, work))
                print(rows[-1]["task"], rows[-1]["run"], rows[-1]["tokens"], file=sys.stderr)
    report = {
        "base": BASE, "prev": PREV, "tokenizer": "tiktoken:cl100k_base",
        "runs": sum(r["cond"] == "B" for r in runs), "excluded": excluded,
        "logged_total": sum(r["tokens"]["logged"] for r in rows),
        "first_matches_log": sum(r["first_matches_log"] for r in rows),
        "server_sizes": sizes,
        "totals": compare(rows),
        "explicit_budget_calls": compare([r for r in rows if r["budget"] is not None]),
        "by_task": {task: compare([r for r in rows if r["task"] == task])
                    for task in sorted({r["task"] for r in rows})},
        "kept": {kind: {key: {k: sum(r[kind][key][k] for r in rows) for k in ("old", "new", "lost")}
                        for key in rows[0][kind]} for kind in ("kept_prev", "kept_new")},
        "unrecovered_after_follow_up": {
            follow: {key: sum(r["unrecovered"][follow][key] for r in rows if r["new_lost"])
                     for key in rows[0]["unrecovered"][follow]} for follow in ("detail", "detail_default")},
        "calls": rows,
    }
    print(json.dumps(report, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
