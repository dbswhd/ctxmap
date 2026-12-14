"""Aggregate Claude Code main transcripts locally. Requires tiktoken, Python 3.11+."""
import argparse
import hashlib
import json
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import tiktoken

KST = timezone(timedelta(hours=9))
USAGE = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")
TOOLS = {"Bash", "Read", "Edit", "Write", "Agent", "Glob", "Grep", "ToolSearch",
         "WebFetch", "WebSearch", "TaskOutput", "TaskCreate", "TaskUpdate", "TaskList"}


def category(name):
    if name in TOOLS:
        return name
    if name.startswith("mcp__"):
        return "ctxmap" if "__ctxmap__" in name else "other_mcp"
    return "other"


def bash_head(command):
    """Label by leading executable only, ignoring one initial cd and its separator."""
    command = re.sub(r"^cd [^;&\n]+(?:;|&&|\n)\s*", "", command.strip())
    head = command.split(maxsplit=1)[0] if command.strip() else ""
    allowed = {"rg", "grep", "sed", "cat", "head", "tail", "git", "ls", "find",
               "python3", "python", "node", "ssh", "wc", "gh", "awk"}
    return head if head in allowed else "other"


def digest(text):
    return hashlib.sha256(text.encode("utf-8", "replace")).digest()


def analyze(root, start, end, on_result=None):
    encode = tiktoken.get_encoding("cl100k_base").encode_ordinary
    stats, tools = Counter(), defaultdict(Counter)
    bash = defaultdict(Counter)
    usage = {}
    projects = set()
    for path in sorted(root.glob("*/*.jsonl")):
        calls, seen, lines = {}, set(), {}
        session_text, session_images = set(), set()
        active = False
        with path.open("rb") as f:
            for raw in f:
                if b'"message"' not in raw:
                    continue
                try:
                    event = json.loads(raw)
                except (ValueError, UnicodeError):
                    stats["malformed_rows"] += 1
                    continue
                if event.get("type") not in ("assistant", "user") or event.get("isSidechain"):
                    continue
                if not event.get("timestamp") or not start <= datetime.fromisoformat(event["timestamp"]) < end:
                    continue
                msg = event["message"]
                content = msg.get("content")
                blocks = content if isinstance(content, list) else []
                if event["type"] == "assistant":
                    if msg.get("model") == "<synthetic>":
                        continue
                    if msg.get("usage") and msg.get("id"):
                        stats["usage_rows"] += 1
                        usage[msg["id"]] = Counter({k: msg["usage"].get(k, 0) for k in USAGE})
                        active = True
                    for block in blocks:
                        if block.get("type") == "tool_use":
                            name, params = category(block["name"]), block["input"]
                            head = bash_head(params.get("command", "")) if name == "Bash" else None
                            calls[block["id"]] = (name, params.get("file_path"), head)
                    continue
                results = [b for b in blocks if b.get("type") == "tool_result"]
                if not results:
                    # A user message without a tool result starts a new comparison window.
                    seen.clear()
                    lines.clear()
                    continue
                for result in results:
                    active = True
                    tool, filename, head = calls.get(result["tool_use_id"], ("unmatched", None, None))
                    tally = tools[tool]
                    tally["count"] += 1
                    body = result.get("content", "")
                    if isinstance(body, list):
                        images = sum(b.get("type") == "image" for b in body)
                        for part in body:
                            if part.get("type") == "image" and part.get("source", {}).get("data"):
                                h = digest(part["source"]["data"])
                                stats["session_repeat_images"] += h in session_images
                                session_images.add(h)
                                stats["encoded_images"] += 1
                        text = "\n".join(b["text"] for b in body if b.get("type") == "text")
                    else:
                        images, text = 0, body or ""
                    n = len(encode(text))
                    if on_result:
                        on_result(tool, head, filename, text, images)
                    tally["images"] += images
                    tally["tokens"] += n
                    if head:
                        bash[head].update(count=1, tokens=n, over_2k_excess=max(0, n - 2000))
                    tally["over_4k_excess"] += max(0, n - 4000)
                    if n > 2000:
                        tally["over_2k_count"] += 1
                        tally["over_2k_excess"] += n - 2000
                    if images or result.get("is_error"):
                        continue
                    key = (tool, digest(text))
                    if n >= 128:
                        if key in session_text:
                            stats["session_exact"] += n - 32
                        session_text.add(key)
                    duplicate = key in seen and n >= 128
                    if duplicate:
                        tally["duplicates"] += 1
                        tally["duplicate_savings"] += n - 32
                    seen.add(key)
                    if tool == "Read" and filename:
                        repeated = []
                        for row in text.splitlines(keepends=True):
                            match = re.match(r"^ *(\d+)[\t→]", row)
                            if not match:
                                continue
                            loc = (filename, int(match[1]))
                            if lines.get(loc) == row:
                                repeated.append(row)
                            lines[loc] = row
                        if repeated and not duplicate:
                            size = len(encode("".join(repeated)))
                            if size >= 128:
                                tally["additional_overlap_results"] += 1
                                tally["additional_overlap_savings"] += size - 32
                        if re.search(r"^ *\d+[\t→]", text, re.M):
                            tally["numbered_reads"] += 1
        if active:
            projects.add(path.parent)
            stats["sessions"] += 1
    stats.update(projects=len(projects), messages=len(usage))
    totals = Counter()
    for item in usage.values():
        totals.update(item)
    return dict(start=start.isoformat(), end_exclusive=end.isoformat(), stats=stats,
                usage=totals, tools=tools, bash_by_leading_command=bash)


def midnight(day):
    return datetime.combine(date.fromisoformat(day), datetime.min.time(), KST)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=midnight, default="2026-12-08")
    parser.add_argument("--end", type=midnight, default="2026-12-15")
    args = parser.parse_args()
    print(json.dumps(analyze(Path.home() / ".claude/projects", args.start, args.end),
                     sort_keys=True, indent=2))
