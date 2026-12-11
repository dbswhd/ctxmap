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

With `--sessions` the picture is completed from the other side: Claude Code's own
logs (`~/.claude/projects/<encoded-root>/*.jsonl`) say how large the context of
each request actually was, which is the number that decides when a session has to
be cut short.  `claude_usage()` aggregates them - `requestId` deduped, sidechains
counted apart, five context buckets - and never raises: no directory, a broken
line or a gigabyte of log all end as a smaller number, not an exception.

`latest_context()` answers the one number a `Stop` hook needs every turn: how
large the newest main-chain request in a transcript tail was.  Same `input +
cache_creation + cache_read` sum, read backwards so no log is parsed whole, with
`CTXMAP_CONTEXT_WARN` (default `150_000`, `0` = off) as the size worth one line
to the person.

Nothing here may break a query: a read-only checkout, a full disk or a garbled
line is swallowed (`CTXMAP_NO_LOG=1` switches logging off entirely, which is
what a benchmark wants when it compares wall-clock time).
"""
from __future__ import annotations

import json
import os
import statistics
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


# --------------------------------------------------------------------------- #
# Claude Code's own session logs: how big the context of a request really was
# --------------------------------------------------------------------------- #
# `.ctxmap/usage.jsonl` knows what ctxmap returned; only the agent's transcript
# knows what the agent then had in front of it.  A request's context is what it
# sent back to the model - input + the two cache columns - and that is the number
# that runs into the window, not the size of any one tool result.
CLAUDE_ENV = "CTXMAP_CLAUDE_PROJECTS"
CONTEXT_ENV = "CTXMAP_CONTEXT_WARN"  # the size a `Stop` hook mentions to the person
CLAUDE_LIMIT = 150_000  # "over" in the report: past this a request is paying for a window it rarely needs
CLAUDE_BUCKETS = (
    ("~50k", 0, 50_000),
    ("50~150k", 50_000, 150_000),
    ("150~300k", 150_000, 300_000),
    ("300~600k", 300_000, 600_000),
    ("600k~", 600_000, float("inf")),
)
CLAUDE_MAX_FILES = 400  # a year of logs is still one report: newest files first


def warn_limit() -> int:
    """The context size a `Stop` hook says one line about: `CTXMAP_CONTEXT_WARN`.

    `150_000` unless the environment names another whole number; `0` (or anything
    negative) turns the line off.  A value nobody can read as a number is not a reason
    to change behaviour, so it keeps the default.
    """
    raw = os.environ.get(CONTEXT_ENV, "").strip()
    if not raw:
        return CLAUDE_LIMIT
    try:
        return max(0, int(raw))
    except ValueError:
        return CLAUDE_LIMIT


def claude_dir(override: str = "") -> Path:
    """`--claude-dir`, else `CTXMAP_CLAUDE_PROJECTS`, else Claude Code's own default."""
    raw = (override or os.environ.get(CLAUDE_ENV, "")).strip()
    return Path(os.path.expanduser(raw)) if raw else Path.home() / ".claude" / "projects"


def project_key(root: str | os.PathLike) -> str:
    """Claude Code names a project folder after the path with its separators replaced:
    `/Users/me/proj` -> `-Users-me-proj`."""
    text = str(Path(root).resolve())
    return text.replace(os.sep, "-").replace("/", "-")


def _int(value) -> int:
    """Log fields are whatever the writer put there; anything odd counts as 0."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def claude_session(path: Path) -> dict | None:
    """One `*.jsonl` file -> what it cost, or None when it holds no request.

    A request is an assistant message carrying `usage`.  The same message is written
    more than once (a retry, a tool round trip continuing the same request), so
    `requestId` is the unit: the first line wins and the rest are counted as
    duplicates.  Subagent turns (`isSidechain`) are counted on their own - they share
    the window but do not describe the conversation's growth.
    """
    out = {
        "id": path.stem,
        "project": path.parent.name,
        "start": "",
        "end": "",
        "requests": 0,
        "sidechain_requests": 0,
        "duplicates": 0,
        "broken": 0,
        "context": 0,
        "sidechain_context": 0,
        "output": 0,
        "cache_read": 0,
        "contexts": [],
        "sidechain_contexts": [],
    }
    seen: set[str] = set()
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            out["broken"] += 1  # a half-written last line is normal
            continue
        if not isinstance(row, dict):
            out["broken"] += 1
            continue
        try:
            _read_claude_row(row, out, seen)
        except (TypeError, ValueError, AttributeError, KeyError):
            out["broken"] += 1  # a shape nobody expected: skip the line, keep the session
    if not out["requests"] and not out["sidechain_requests"]:
        return None
    return out


def _read_claude_row(row: dict, out: dict, seen: set[str]) -> None:
    """One parsed line into the session totals, or nothing when it carries no request."""
    ts = row.get("timestamp")
    if isinstance(ts, str) and ts:
        out["start"] = out["start"] or ts
        out["end"] = ts
    message = row.get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return
    usage = message.get("usage")
    if not isinstance(usage, dict) or not usage:
        return
    request = row.get("requestId") or message.get("id") or ""
    if isinstance(request, str) and request:
        if request in seen:
            out["duplicates"] += 1
            return
        seen.add(request)
    context = sum(
        _int(usage.get(key))
        for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    )
    side = bool(row.get("isSidechain"))
    out["sidechain_requests" if side else "requests"] += 1
    out["sidechain_context" if side else "context"] += context
    out["cache_read"] += _int(usage.get("cache_read_input_tokens"))
    out["output"] += _int(usage.get("output_tokens"))
    out["sidechain_contexts" if side else "contexts"].append(context)


def latest_context(lines: list[str]) -> int:
    """Context of the newest main-chain request in a transcript tail, 0 when unknown.

    A `Stop` hook asks this on every turn, so it walks backwards from the end and stops
    at the first assistant message carrying `usage`: `input + cache_creation +
    cache_read`, the same number `claude_session` totals.  `isSidechain` rows are
    subagent turns - they share the window but do not describe the conversation's own
    growth - and a broken line, a row without usage or an empty tail is just not the
    row we were looking for.
    """
    for line in reversed(lines or []):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("isSidechain"):
            continue
        message = row.get("message")
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        used = message.get("usage")
        if not isinstance(used, dict):
            continue
        total = sum(
            _int(used.get(key))
            for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
        )
        if total:
            return total
    return 0


def _claude_files(folder: Path) -> list[Path]:
    try:
        return sorted(folder.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return []


def _dedupe(sessions: list[dict]) -> tuple[list[dict], int]:
    """The same session copied into a second file is one session, not two: the
    signature is everything a copy would share."""
    seen: set[tuple] = set()
    kept: list[dict] = []
    for session in sessions:
        key = (session["start"], session["end"], session["requests"], session["cache_read"], session["output"])
        if session["start"] and key in seen:
            continue
        seen.add(key)
        kept.append(session)
    return kept, len(sessions) - len(kept)


def _mean(values: list[int]) -> int:
    return round(_avg([int(v) for v in values]))


def _median(values: list[int]) -> int:
    try:
        return int(statistics.median(values)) if values else 0
    except (statistics.StatisticsError, TypeError):
        return 0


def _share(part: int, whole: int) -> float:
    return round(part / whole * 100, 1) if whole else 0.0


def claude_usage(root: str | os.PathLike = ".", *, claude_dir_override: str = "",
                 all_repos: bool = False, since: str = "") -> dict:
    """Totals for the Claude logs a `usage --sessions` run reads.

    Scope is the project folder that encodes `root` unless `all_repos`, so one
    repository's history is not mixed with every other one on the machine.
    """
    base = claude_dir(claude_dir_override)
    key = project_key(root)
    report: dict = {
        "dir": str(base),
        "scope": "all" if all_repos else key,
        "available": base.is_dir(),
        "files": 0,
        "files_total": 0,
        "sessions": 0,
        "dropped": 0,
        "broken": 0,
        "duplicates": 0,
        "requests": 0,
        "sidechain_requests": 0,
        "context": 0,
        "sidechain_context": 0,
        "avg_context": 0,
        "median_context": 0,
        "max_context": 0,
        "over": 0,
        "over_requests_pct": 0.0,
        "over_context_pct": 0.0,
        "buckets": [],
        "projects": [],
        "latest": None,
        "since": since,
    }
    if not report["available"]:
        return report
    try:
        targets = sorted(base.iterdir()) if all_repos else [base / key]
    except OSError:
        targets = []
    paths = [path for folder in targets if folder.is_dir() for path in _claude_files(folder)]
    report["files_total"] = len(paths)
    paths = paths[:CLAUDE_MAX_FILES]
    report["files"] = len(paths)
    sessions = [s for s in (claude_session(p) for p in paths) if s]
    if since:
        sessions = [s for s in sessions if s["start"][:10] >= since]
    sessions, dropped = _dedupe(sessions)
    report["dropped"] = dropped
    report["sessions"] = len(sessions)
    report["broken"] = sum(s["broken"] for s in sessions)
    report["duplicates"] = sum(s["duplicates"] for s in sessions)
    report["requests"] = sum(s["requests"] for s in sessions)
    report["sidechain_requests"] = sum(s["sidechain_requests"] for s in sessions)
    report["context"] = sum(s["context"] for s in sessions)
    report["sidechain_context"] = sum(s["sidechain_context"] for s in sessions)
    contexts = [c for s in sessions for c in s["contexts"]]
    over = [c for c in contexts if c > CLAUDE_LIMIT]
    report["avg_context"] = _mean(contexts)
    report["median_context"] = _median(contexts)
    report["max_context"] = max(contexts) if contexts else 0
    report["over"] = len(over)
    report["over_requests_pct"] = _share(len(over), len(contexts))
    report["over_context_pct"] = _share(sum(over), sum(contexts))
    report["buckets"] = []
    for label, lo, hi in CLAUDE_BUCKETS:
        picked = [c for c in contexts if lo <= c < hi]
        report["buckets"].append(
            {
                "label": label,
                "requests": len(picked),
                "context": sum(picked),
                "requests_pct": _share(len(picked), len(contexts)),
                "context_pct": _share(sum(picked), sum(contexts)),
            }
        )
    by_project: dict[str, dict] = {}
    for session in sessions:
        group = by_project.setdefault(
            session["project"], {"name": session["project"], "sessions": 0, "requests": 0, "contexts": []}
        )
        group["sessions"] += 1
        group["requests"] += session["requests"]
        group["contexts"].extend(session["contexts"])
    report["projects"] = sorted(
        (
            {
                "name": g["name"],
                "sessions": g["sessions"],
                "requests": g["requests"],
                "avg_context": _mean(g["contexts"]),
                "context": sum(g["contexts"]),
            }
            for g in by_project.values()
        ),
        key=lambda g: g["context"],
        reverse=True,
    )
    newest = max(sessions, key=lambda s: s["start"] or "", default=None)
    if newest:
        report["latest"] = {
            "id": newest["id"],
            "project": newest["project"],
            "start": newest["start"],
            "requests": newest["requests"],
            "avg_context": _mean(newest["contexts"]),
        }
    return report
