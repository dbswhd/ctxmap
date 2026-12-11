"""Usage log: `.ctxmap/usage.jsonl`, one JSON object per line.

The SQLite index next to it is a rebuildable cache - a corrupt file is deleted
and rebuilt without ceremony - so usage counts live in their own append-only
file and survive a reindex.  A record costs one short line and one `open("a")`:

    {"ts": "2026-12-11T20:31:02+09:00", "cmd": "find", "target": "section=",
     "tokens": 1703, "ms": 245, "source": "cli"}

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
CMDS = ("map", "focus", "find")
_OFF = {"1", "true", "yes", "on"}


def enabled() -> bool:
    """Is logging on? `CTXMAP_NO_LOG=1` (or true/yes/on) turns it off."""
    return os.environ.get("CTXMAP_NO_LOG", "").strip().lower() not in _OFF


def log_path(root: str | os.PathLike) -> Path:
    return Path(root).resolve() / ".ctxmap" / LOG_NAME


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
