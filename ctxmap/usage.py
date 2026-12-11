"""Usage log: `.ctxmap/usage.jsonl`, one JSON object per line.

The SQLite index next to it is a rebuildable cache - a corrupt file is deleted
and rebuilt without ceremony - so usage counts live in their own append-only
file and survive a reindex.  A record costs one short line and one `open("a")`:

    {"ts": "2026-12-11T20:31:02+09:00", "cmd": "find", "target": "section=",
     "tokens": 1703, "ms": 245, "source": "cli"}

`.ctxmap/session` (written by `ctxmap hook`) names the agent conversation a run
belongs to; when it exists, every record also carries `session` and `agent`, which
is what lets `ctxmap usage --sessions` total a conversation instead of a process.
A missing or unreadable session file drops both fields, so old logs still read.

Nothing here may break a query: a read-only checkout, a full disk or a garbled
line is swallowed (`CTXMAP_NO_LOG=1` switches logging off entirely, which is
what a benchmark wants when it compares wall-clock time).
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

LOG_NAME = "usage.jsonl"
SESSION_NAME = "session"
CMDS = ("map", "focus", "find")
_OFF = {"1", "true", "yes", "on"}


def enabled() -> bool:
    """Is logging on? `CTXMAP_NO_LOG=1` (or true/yes/on) turns it off."""
    return os.environ.get("CTXMAP_NO_LOG", "").strip().lower() not in _OFF


def log_path(root: str | os.PathLike) -> Path:
    return Path(root).resolve() / ".ctxmap" / LOG_NAME


# --------------------------------------------------------------------------- #
# session: which agent conversation a run belongs to
# --------------------------------------------------------------------------- #
# A hook writes `.ctxmap/session`, every later record reads it.  It is the only way
# `usage.jsonl` can tell one conversation from the next: the CLI itself has no idea
# which agent called it.  Codex has no session-start hook at all, so its Stop payload
# (the first `thread-id` it ever gives) opens the session as the turn ends; the calls
# of that first turn stay unattributed, which cannot be avoided from the outside.
def session_path(root: str | os.PathLike) -> Path:
    return Path(root).resolve() / ".ctxmap" / SESSION_NAME


def _stamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def read_session(root: str | os.PathLike) -> dict:
    """`{"id", "agent", "started"}`; empty when absent or unreadable."""
    try:
        raw = session_path(root).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return {}
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    sid = data.get("id")
    if not isinstance(sid, str) or not sid.strip():
        return {}
    return {
        "id": sid.strip(),
        "agent": str(data.get("agent") or ""),
        "started": str(data.get("started") or ""),
    }


def write_session(root: str | os.PathLike, session_id: str, agent: str = "") -> bool:
    path = session_path(root)
    entry = {"id": session_id, "agent": agent, "started": _stamp()}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(entry, ensure_ascii=False) + "\n", encoding="utf-8")
    except OSError:
        return False
    return True


def session_from_payload(agent: str, payload: dict) -> str:
    """The conversation id each agent puts in its hook payload."""
    if not isinstance(payload, dict):
        return ""
    keys = {
        "claude": ("session_id", "sessionId"),
        "codex": ("thread-id", "thread_id", "session_id"),
        "antigravity": ("conversationId", "conversation_id", "session_id"),
    }.get(agent, ("session_id",))
    for key in keys:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def note_session(root: str | os.PathLike, agent: str, payload: dict) -> str:
    """Remember the payload's conversation id.  An empty id never overwrites the file:
    a payload without one must not erase the session it belongs to."""
    sid = session_from_payload(agent, payload)
    previous = read_session(root)
    if not sid:
        return previous.get("id", "")
    if previous.get("id") == sid:
        return sid
    write_session(root, sid, agent)
    return sid


def record(root: str | os.PathLike, cmd: str, *, target: str = "", tokens: int = 0,
           ms: float = 0.0, source: str = "cli") -> bool:
    """Append one run. Returns False when logging is off or the write failed."""
    if not enabled():
        return False
    entry = {
        "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
        "cmd": cmd,
        "target": target,
        "tokens": int(tokens),
        "ms": int(round(ms)),
        "source": source,
    }
    session = read_session(root)
    if session.get("id"):
        entry["session"] = session["id"]
        entry["agent"] = session.get("agent") or "cli"
    path = log_path(root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        return False
    return True


def read(root: str | os.PathLike) -> list[dict]:
    """Every usable record, oldest first. A malformed line is skipped, not fatal."""
    rows: list[dict] = []
    try:
        with log_path(root).open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict) and entry.get("cmd"):
                    rows.append(entry)
    except OSError:
        return []
    return rows


def _avg(values: list) -> float:
    return sum(values) / len(values) if values else 0.0


def summary(rows: list[dict]) -> dict:
    """Totals a `stats` run prints: counts per command, mean tokens and ms."""
    by_cmd: dict[str, dict] = {}
    for cmd in CMDS:
        picks = [r for r in rows if r.get("cmd") == cmd]
        by_cmd[cmd] = {
            "runs": len(picks),
            "tokens": round(_avg([int(r.get("tokens") or 0) for r in picks])),
            "ms": round(_avg([float(r.get("ms") or 0) for r in picks])),
        }
    sources: dict[str, int] = {}
    for r in rows:
        key = str(r.get("source") or "cli")
        sources[key] = sources.get(key, 0) + 1
    return {
        "runs": len(rows),
        "by_cmd": by_cmd,
        "tokens": round(_avg([int(r.get("tokens") or 0) for r in rows])),
        "ms": round(_avg([float(r.get("ms") or 0) for r in rows])),
        "sources": sources,
        "first": rows[0].get("ts") if rows else None,
        "last": rows[-1].get("ts") if rows else None,
    }


def sessions(rows: list[dict], only: str = "") -> dict:
    """Calls grouped by the `session` the hook recorded, newest session first.

    Records written before hooks existed (or with no `.ctxmap/session`) have no id and
    land in one `(none)` group, so an old log still totals correctly.
    """
    groups: dict[str, dict] = {}
    for row in rows:
        key = str(row.get("session") or "")
        if only and key != only:
            continue
        group = groups.setdefault(
            key,
            {"id": key, "agent": str(row.get("agent") or ""), "calls": 0, "tokens": 0, "first": "", "last": ""},
        )
        group["calls"] += 1
        group["tokens"] += int(row.get("tokens") or 0)
        if not group["agent"]:
            group["agent"] = str(row.get("agent") or "")
        ts = str(row.get("ts") or "")
        if ts:
            group["first"] = min(group["first"], ts) if group["first"] else ts
            group["last"] = max(group["last"], ts) if group["last"] else ts
    ordered = sorted(groups.values(), key=lambda g: g["last"] or "", reverse=True)
    return {
        "count": len(ordered),
        "calls": sum(g["calls"] for g in ordered),
        "tokens": sum(g["tokens"] for g in ordered),
        "list": ordered,
    }
