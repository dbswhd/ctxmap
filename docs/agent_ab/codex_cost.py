"""Offline Codex main-session audit. Print aggregates only."""
import hashlib
import json
import re
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

import tiktoken

START = datetime.fromisoformat("2026-12-08T00:00:00+09:00")
END = datetime.fromisoformat("2026-12-15T00:00:00+09:00")
ENC = tiktoken.get_encoding("cl100k_base")


def size(s):
    return len(ENC.encode_ordinary(s))


def category(code):
    if "exec_command" not in code:
        for pattern, label in [
            ("view_image|image_gen", "image"), ("web__", "web"),
            ("apply_patch", "patch"), ("write_stdin", "process"),
            ("mcp__|ALL_TOOLS", "connector")]:
            if re.search(pattern, code):
                return label
        return "other_exec"
    flags = [name for name, pat in [
        ("test_build", r'\b(pytest|xcodebuild|swift test|npm (run |test)|unittest|pnpm|cargo test)\b'),
        ("search", r'\b(rg|grep|find)\s'),
        ("read", r'\b(sed|cat|head|tail|awk|less)\s'),
        ("git", r'\bgit\s'),
    ] if re.search(pat, code)]
    return "mixed" if len(flags) > 1 else (flags or ["shell_other"])[0]


def clean(text):
    # Ignore changing command metadata for comparison only.
    text = re.sub(r"^Script (?:completed|running[^\n]*)\nWall time [^\n]*\nOutput:\n?", "", text)
    if text.startswith("{") and '"chunk_id"' in text:
        try:
            obj = json.loads(text)
            obj = obj.get("value", obj)
            if "chunk_id" in obj and isinstance(obj.get("output"), str):
                return obj["output"]
        except (ValueError, AttributeError, TypeError):
            pass
    return text


class Replay:
    def __init__(self):
        self.full = set()
        self.blocks = {}
        self.images = set()

    def score(self, body):
        n = size(body)
        if n < 128:
            return 0, 0
        digest = hashlib.sha256(body.encode()).digest()
        if digest in self.full:
            return n - 32, n - 32
        self.full.add(digest)
        lines = body.splitlines(keepends=True)
        saving = i = 0
        while i + 5 <= len(lines):
            hit = self.blocks.get(tuple(lines[i:i+5]))
            if not hit:
                i += 1
                continue
            old, start = hit
            length = 5
            while (i+length < len(lines) and start+length < len(old)
                   and lines[i+length] == old[start+length]):
                length += 1
            cost = size("".join(lines[i:i+length]))
            if cost >= 128:
                saving += cost - 32
                i += length
            else:
                i += 1
        for j in range(len(lines)-4):
            self.blocks[tuple(lines[j:j+5])] = lines, j
        return 0, min(n, saving)


def audit(files, on_result=None):
    totals, usage = Counter(), Counter()
    groups = defaultdict(Counter)
    seen, calls, sessions, turns = set(), set(), set(), set()
    for path in files:
        if path.stat().st_mtime < START.timestamp():
            continue
        replay, names = Replay(), {}
        session_text, session_images = set(), set()
        with path.open() as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except ValueError:
                    totals["malformed"] += 1
                    continue
                p = event["payload"]
                kind, tag = event["type"], p.get("type")
                if kind == "session_meta":
                    if p.get("parent_thread_id") or isinstance(p.get("source"), dict) and "subagent" in p["source"]:
                        break
                    session = p["id"]
                stamp = datetime.fromisoformat(event["timestamp"])
                if not START <= stamp < END:
                    continue
                if kind == "token_usage_record":
                    key = p["response_id"]
                    if key in seen:
                        totals["duplicate_usage"] += 1
                        continue
                    seen.add(key)
                    sessions.add(session)
                    turns.add(p["turn_id"])
                    usage.update(p["usage"])
                if tag == "task_started" or kind == "compacted":
                    replay = Replay()
                if kind != "response_item":
                    continue
                if tag in ("custom_tool_call", "function_call"):
                    name = p["name"]
                    if name == "exec":
                        name = category(p["input"])
                    names[p["call_id"]] = name if name in {
                        "mixed", "read", "shell_other", "search", "test_build", "git", "image",
                        "web", "patch", "process", "connector", "other_exec", "wait", "js"
                    } else "other"
                if tag not in ("custom_tool_call_output", "function_call_output"):
                    continue
                if p["call_id"] in calls:
                    continue
                calls.add(p["call_id"])
                group = groups[names.get(p["call_id"], "unknown")]
                out = p["output"]
                parts = [{"text": out}] if isinstance(out, str) else out
                texts = []
                for part in parts:
                    if "text" in part:
                        texts.append(part["text"])
                    elif "image_url" in part:
                        h = hashlib.sha256(part["image_url"].encode()).digest()
                        totals["images"] += 1
                        totals["repeat_images"] += h in replay.images
                        replay.images.add(h)
                        totals["session_repeat_images"] += h in session_images
                        session_images.add(h)
                n = sum(map(size, texts))
                if on_result:
                    on_result(names.get(p["call_id"], "unknown"), texts)
                body = "\n".join(filter(None, map(clean, texts)))
                exact, overlap = replay.score(body)
                if size(body) >= 128:
                    digest = hashlib.sha256(body.encode()).digest()
                    if digest in session_text:
                        totals["session_exact"] += size(body) - 32
                    session_text.add(digest)
                row = dict(results=1, tokens=n, exact=exact, overlap=overlap,
                           over2k=int(n > 2000), long_tokens=n if n > 2000 else 0,
                           cap2k=max(n-2000, 0), cap4k=max(n-4000, 0))
                group.update(row)
                totals.update(row)
    totals.update(sessions=len(sessions), turns=len(turns), requests=len(seen))
    return dict(usage=usage, totals=totals, groups=groups)


if __name__ == "__main__":
    print(json.dumps(audit(sorted(Path.home().glob(".codex/sessions/*/*/*/*.jsonl"))), indent=2))
