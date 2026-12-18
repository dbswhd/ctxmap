"""Temporary non-blocking Claude Code reminders for the December read trial."""
import hashlib
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

END = datetime.fromisoformat("2026-12-22T03:01:00+09:00").timestamp()
SOURCE = (".py", ".js", ".ts", ".tsx", ".swift")
PROMPT = (
    "For long Python, JS, TS, TSX or Swift source (~300+ lines), first run "
    "`ctxmap read FILE --query SYMBOL` in Bash (omit --query if unknown). "
    "Check its output before a broad Read/cat/sed. Short targeted reads, searches "
    "and fallback on failure or missing context are fine."
)
REMINDER = (
    "For the next long source file, start with `ctxmap read FILE` in Bash. "
    "Do not re-read content already returned."
)


def wide_request(data):
    if __package__:
        from .trial_commands import commands
        from .trial_targets import events
    else:
        from trial_commands import commands
        from trial_targets import events
    args = data.get("tool_input") or {}
    if len(args.get("command", "")) > 16384:
        return False
    parsed = commands(data.get("tool_name"), args)
    for event in events(parsed, data["cwd"], 0):
        if event.kind == "read":
            return False
        if event.kind == "raw_read" and (event.span == 0 or (event.span or 0) > 80):
            if any(f.endswith(SOURCE) for f in event.files):
                return True
    return False


def reminder(data, cache, now):
    if now >= END:
        return None
    cwd = Path(data["cwd"])
    if not cwd.is_absolute() or not any((p / ".git").exists() for p in (cwd, *cwd.parents)):
        return None
    event = data["hook_event_name"]
    if event == "UserPromptSubmit":
        return PROMPT
    if event != "PreToolUse" or not data.get("session_id"):
        return None
    marker = cache / hashlib.sha256(data["session_id"].encode()).hexdigest()
    if marker.exists() or not wide_request(data):
        return None
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        marker.touch(mode=0o600, exist_ok=False)
    except FileExistsError:
        return None
    return REMINDER


def main():
    try:
        data = json.load(sys.stdin)
        message = reminder(data, Path.home() / ".cache/ctxmap/read-trial-20261219", time.time())
        if message:
            print(json.dumps({"hookSpecificOutput": {
                "hookEventName": data["hook_event_name"], "additionalContext": message,
            }}))
    except Exception:
        # Optional guidance must never interrupt a tool or prompt.
        return


if __name__ == "__main__":
    main()
