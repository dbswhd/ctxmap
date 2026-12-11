"""Put `ctxmap hook` into each agent's global config - and take it back out again.

`ctxmap hook session-start|stop` is the entry point every agent calls; this module is
what writes that call into the agent's own settings file:

  ~/.claude/settings.json        Claude Code   hooks.SessionStart / PreCompact / Stop
  ~/.codex/config.toml           Codex CLI     top-level `notify`
  ~/.gemini/config/hooks.json    Antigravity   flat SessionStart / Stop arrays

Three rules decide the shape of everything here:

  * A user's config is not ours to rewrite.  Unrelated keys, hooks, comments and table
    sections survive; only entries whose command runs `ctxmap ... hook` are touched, and
    a file that does not parse is reported instead of replaced.
  * The command is an absolute path.  A hook environment often has a PATH without the
    venv `ctxmap` lives in, so `shutil.which` first, `sys.executable -m ctxmap` after
    that; `--bin` overrides both.
  * Writing is reversible.  Every changed file is backed up next to itself as
    `<name>.bak.<timestamp>` and replaced atomically (temp file + `os.replace`), so an
    interrupted install leaves either the old file or the new one, never half of each.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import stat
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

AGENTS = ("claude", "codex", "antigravity")

# The directory whose presence means "this agent is installed here".
CONFIG_DIRS = {"claude": ".claude", "codex": ".codex", "antigravity": ".gemini"}

# Claude reads hooks as `{event: [{"matcher": ..., "hooks": [{"type", "command"}]}]}`.
CLAUDE_EVENTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("SessionStart", ("session-start",)),
    ("PreCompact", ("stop", "--agent", "claude")),
    ("Stop", ("stop", "--agent", "claude")),
)

# Antigravity's file is the same two events without the matcher/hooks nesting.
ANTIGRAVITY_EVENTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("SessionStart", ("session-start", "--agent", "antigravity")),
    ("Stop", ("stop", "--agent", "antigravity")),
)
ANTIGRAVITY_TIMEOUT_MS = 5000

# Codex calls `notify` with the event JSON appended to this argv.
CODEX_TAIL = ("hook", "stop", "--agent", "codex")

_MARK = {
    "installed": "+",
    "updated": "~",
    "removed": "-",
    "unchanged": "=",
    "absent": "=",
    "skipped": "!",
    "error": "!",
    "missing": ".",
}


@dataclass(frozen=True)
class Result:
    """What happened to one agent's config file."""
    agent: str
    path: Path
    action: str          # installed | updated | removed | unchanged | absent | skipped | error | missing
    detail: str = ""
    backup: Path | None = None


# --------------------------------------------------------------------------- #
# where things go
# --------------------------------------------------------------------------- #
def _home(home: str | os.PathLike | None = None) -> Path:
    """The home directory an install writes under; `--home` and CTXMAP_HOME override it."""
    given = home or os.environ.get("CTXMAP_HOME")
    if given:
        return Path(os.path.expanduser(str(given)))
    return Path.home()


def config_path(agent: str, home: Path) -> Path:
    if agent == "claude":
        return home / ".claude" / "settings.json"
    if agent == "codex":
        return home / ".codex" / "config.toml"
    return home / ".gemini" / "config" / "hooks.json"


def resolve_command(bin_path: str = "") -> list[str]:
    """The argv a hook runs.  Absolute, because a hook's PATH is usually empty."""
    if bin_path:
        return [os.path.expanduser(bin_path)]
    found = shutil.which("ctxmap")
    if found:
        return [found]
    return [sys.executable, "-m", "ctxmap"]


def _cmdline(argv: list[str]) -> str:
    return " ".join(shlex.quote(part) for part in argv)


def _hook_cmd(argv: list[str], tail: tuple[str, ...]) -> str:
    """`<cmd> hook <event> ...` - the whole command one entry holds."""
    return _cmdline(argv + ["hook", *tail])


def is_ours(command: object) -> bool:
    """True for a command that runs `ctxmap ... hook` (a str or a Codex argv list)."""
    if isinstance(command, (list, tuple)):
        parts = [str(p) for p in command]
    elif isinstance(command, str):
        try:
            parts = shlex.split(command)
        except ValueError:
            parts = command.split()
    else:
        return False
    return "hook" in parts and any("ctxmap" in part for part in parts)


def _targets(agents: str, root: Path) -> tuple[list[str], list[str]]:
    """(agents to touch, agents whose config directory is not there).

    `--agent all` (the default) only touches tools this machine already has; naming one
    agent directly creates its directory, because the user asked for that one.
    """
    if agents in AGENTS:
        return [agents], []
    present = [a for a in AGENTS if (root / CONFIG_DIRS[a]).is_dir()]
    return present, [a for a in AGENTS if a not in present]


# --------------------------------------------------------------------------- #
# files: backup, atomic write
# --------------------------------------------------------------------------- #
def _backup(path: Path) -> Path | None:
    if not path.exists():
        return None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(f"{path.name}.bak.{stamp}")
    n = 1
    while backup.exists():
        n += 1
        backup = path.with_name(f"{path.name}.bak.{stamp}-{n}")
    shutil.copy2(path, backup)
    return backup


def _write(path: Path, text: str, dry_run: bool) -> Path | None:
    """Back the file up, then replace it in one step.  Returns the backup path."""
    if dry_run:
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = _backup(path)
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.chmod(tmp, mode)  # settings.json can be 0600; keep it that way
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return backup


# --------------------------------------------------------------------------- #
# Claude Code: nested matcher groups
# --------------------------------------------------------------------------- #
def _claude_event(groups: list, target: str, remove: bool) -> tuple[bool, bool]:
    """(found, changed) for one event: update or drop our entry, keep every other one."""
    found = changed = False
    for group in list(groups):
        if not isinstance(group, dict):
            continue
        inner = group.get("hooks")
        if isinstance(inner, list):
            ours_entries = [e for e in inner if isinstance(e, dict) and is_ours(e.get("command"))]
            if not ours_entries:
                continue
            found = True
            if remove:
                inner[:] = [e for e in inner if not any(e is o for o in ours_entries)]
                changed = True
                if not inner:  # a group we emptied is not the user's any more
                    groups.remove(group)
                continue
            for entry in ours_entries:
                if entry.get("command") != target or entry.get("type") != "command":
                    entry["command"] = target
                    entry["type"] = "command"
                    changed = True
        elif is_ours(group.get("command")):
            # A flat entry where Claude expects a group: not what it reads, but ours.
            found = True
            if remove:
                groups.remove(group)
                changed = True
            elif group.get("command") != target or group.get("type") != "command":
                group["command"] = target
                group["type"] = "command"
                changed = True
    return found, changed


def _sync_claude(doc: dict, argv: list[str], remove: bool) -> tuple[str, str]:
    hooks = doc.get("hooks")
    if hooks is None:
        if remove:
            return "absent", ""
        hooks = doc["hooks"] = {}
    if not isinstance(hooks, dict):
        return "skipped", "`hooks` is not a JSON object - left alone"
    changed = False
    touched: list[str] = []
    for event, tail in CLAUDE_EVENTS:
        target = _hook_cmd(argv, tail)
        groups = hooks.get(event)
        if groups is None:
            if remove:
                continue
            hooks[event] = [{"hooks": [{"type": "command", "command": target}]}]
            changed = True
            touched.append(event)
            continue
        if not isinstance(groups, list):
            return "skipped", f"`hooks.{event}` is not an array - left alone"
        found, moved = _claude_event(groups, target, remove)
        if not found and not remove:
            groups.append({"hooks": [{"type": "command", "command": target}]})
            moved = True
        if found or moved:
            touched.append(event)
        changed = changed or moved
        if remove and moved and not groups:
            del hooks[event]
    if remove and changed and not hooks:
        del doc["hooks"]
    if not changed:
        return ("absent", "no ctxmap hook entry") if remove else ("unchanged", "")
    return "changed", "hooks " + ", ".join(touched)


# --------------------------------------------------------------------------- #
# Antigravity: flat arrays
# --------------------------------------------------------------------------- #
def _sync_antigravity(doc: dict, argv: list[str], remove: bool) -> tuple[str, str]:
    # Antigravity keeps the events at the top level; a file that wraps them in `hooks`
    # is edited where they already live rather than reshaped.
    holder = doc
    if isinstance(doc.get("hooks"), dict) and not any(k in doc for k, _ in ANTIGRAVITY_EVENTS):
        holder = doc["hooks"]
    changed = False
    touched: list[str] = []
    for event, tail in ANTIGRAVITY_EVENTS:
        target = _hook_cmd(argv, tail)
        entries = holder.get(event)
        if entries is None:
            if remove:
                continue
            holder[event] = [{"type": "command", "command": target, "timeout": ANTIGRAVITY_TIMEOUT_MS}]
            changed = True
            touched.append(event)
            continue
        if not isinstance(entries, list):
            return "skipped", f"`{event}` is not an array - left alone"
        hit = False
        for entry in list(entries):
            if not (isinstance(entry, dict) and is_ours(entry.get("command"))):
                continue
            hit = True
            if remove:
                entries.remove(entry)
                changed = True
                continue
            if entry.get("command") != target:
                entry["command"] = target
                changed = True
            if entry.get("type") != "command":
                entry["type"] = "command"
                changed = True
            if entry.get("timeout") is None:
                entry["timeout"] = ANTIGRAVITY_TIMEOUT_MS
                changed = True
        if not hit and not remove:
            entries.append({"type": "command", "command": target, "timeout": ANTIGRAVITY_TIMEOUT_MS})
            changed = True
        if hit or (not remove and entries):
            touched.append(event)
        if remove and hit and not entries:
            del holder[event]
    if remove and changed and not holder:
        doc.pop("hooks", None)
    if not changed:
        return ("absent", "no ctxmap hook entry") if remove else ("unchanged", "")
    return "changed", ", ".join(touched)


# --------------------------------------------------------------------------- #
# Codex CLI: one top-level `notify` in TOML
# --------------------------------------------------------------------------- #
def _toml_value(value: list[str]) -> str:
    # TOML basic strings take the same escapes JSON writes.
    return "[" + ", ".join(json.dumps(v, ensure_ascii=False) for v in value) + "]"


def _depth(line: str) -> int:
    """Bracket depth outside strings - enough to follow a multi-line array."""
    text = re.sub(r'"(?:[^"\\]|\\.)*"', "", line)
    return sum(text.count(c) for c in "[{") - sum(text.count(c) for c in "]}")


def _toml_span(lines: list[str], key: str) -> tuple[int, int] | None:
    """Line range of the top-level `key = ...` statement, which may span lines."""
    in_table = False
    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        if not in_table and stripped.startswith("["):
            in_table = True
            i += 1
            continue
        if not in_table and re.match(rf"{re.escape(key)}\s*=", stripped):
            j = i
            depth = _depth(lines[i])
            while depth > 0 and j + 1 < len(lines):
                j += 1
                depth += _depth(lines[j])
            return i, min(j + 1, len(lines))
        i += 1
    return None


def _toml_set(text: str, key: str, value: list[str]) -> str:
    """Write one top-level key, leaving comments, spacing and every table untouched."""
    lines = text.splitlines()
    stmt = f"{key} = {_toml_value(value)}"
    span = _toml_span(lines, key)
    if span:
        start, end = span
        return "\n".join(lines[:start] + [stmt] + lines[end:]) + "\n"
    # Root keys have to come before the first table header to stay at the root.
    at = next((i for i, line in enumerate(lines) if line.lstrip().startswith("[")), len(lines))
    head, tail = lines[:at], lines[at:]
    pad = [""] if head and head[-1].strip() else []
    return "\n".join(head + pad + [stmt] + ([""] + tail if tail else [])) + "\n"


def _toml_strip(text: str, key: str) -> str | None:
    """Remove one top-level key; None when it is not there."""
    lines = text.splitlines()
    span = _toml_span(lines, key)
    if not span:
        return None
    start, end = span
    rest = lines[:start] + lines[end:]
    if 0 < start < len(rest) and not rest[start - 1].strip() and not rest[start].strip():
        del rest[start]  # the statement had a blank line on each side; keep one
    while rest and not rest[0].strip():
        rest.pop(0)
    while rest and not rest[-1].strip():
        rest.pop()
    return ("\n".join(rest) + "\n") if rest else ""


def _short(value: object, width: int = 60) -> str:
    text = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
    return text if len(text) <= width else text[: width - 1] + "…"


def _sync_codex(text: str, argv: list[str], remove: bool, force: bool) -> tuple[str | None, str, str]:
    """(new text or None, action, detail).  Raises TOMLDecodeError on a broken file."""
    data = tomllib.loads(text)
    current = data.get("notify")
    ours = is_ours(current) if current is not None else False
    target = list(argv) + [*CODEX_TAIL]
    if remove:
        if current is None:
            return None, "absent", "no notify"
        if not ours:
            return None, "skipped", f"notify is not ctxmap ({_short(current)}) - left alone"
        new = _toml_strip(text, "notify") or ""
        return new, "changed", "notify"
    if current is not None and not ours and not force:
        return None, "skipped", (
            f"notify is already set ({_short(current)}) - left alone; --force replaces it after a backup"
        )
    if ours and list(current) == target:
        return None, "unchanged", ""
    new = _toml_set(text, "notify", target)
    if tomllib.loads(new).get("notify") != target:  # never write what we cannot read back
        return None, "error", "the edited TOML did not parse back - left alone"
    return new, "changed", "notify"


# --------------------------------------------------------------------------- #
# one agent
# --------------------------------------------------------------------------- #
def _sync_json_agent(agent: str, home: Path, argv: list[str], remove: bool, dry_run: bool) -> Result:
    path = config_path(agent, home)
    existed = path.exists()
    if not existed and remove:
        return Result(agent, path, "absent", "no config file")
    try:
        doc = json.loads(path.read_text(encoding="utf-8")) if existed else {}
    except OSError as exc:
        return Result(agent, path, "error", f"{exc.strerror or exc} - left untouched")
    except ValueError as exc:
        return Result(agent, path, "error", f"not valid JSON ({exc}) - left untouched")
    if not isinstance(doc, dict):
        return Result(agent, path, "error", "top level is not a JSON object - left untouched")
    sync = _sync_claude if agent == "claude" else _sync_antigravity
    try:
        action, detail = sync(doc, argv, remove)
    except Exception as exc:  # noqa: BLE001 - a config we cannot reason about is not ours to fix
        return Result(agent, path, "error", f"{exc} - left untouched")
    if action != "changed":
        return Result(agent, path, action, detail)
    try:
        backup = _write(path, json.dumps(doc, indent=2, ensure_ascii=False) + "\n", dry_run)
    except OSError as exc:
        return Result(agent, path, "error", f"{exc.strerror or exc} - left untouched")
    if remove:
        action = "removed"
    elif existed:
        action = "updated"
    else:
        action = "installed"
    return Result(agent, path, action, detail, backup)


def _sync_codex_agent(home: Path, argv: list[str], remove: bool, dry_run: bool, force: bool) -> Result:
    path = config_path("codex", home)
    existed = path.exists()
    if not existed and remove:
        return Result("codex", path, "absent", "no config file")
    try:
        text = path.read_text(encoding="utf-8") if existed else ""
    except OSError as exc:
        return Result("codex", path, "error", f"{exc.strerror or exc} - left untouched")
    try:
        new, action, detail = _sync_codex(text, argv, remove, force)
    except (tomllib.TOMLDecodeError, ValueError) as exc:
        return Result("codex", path, "error", f"config.toml does not parse ({exc}) - left untouched")
    if new is None:
        return Result("codex", path, action, detail)
    try:
        backup = _write(path, new, dry_run)
    except OSError as exc:
        return Result("codex", path, "error", f"{exc.strerror or exc} - left untouched")
    if remove:
        action = "removed"
    elif existed:
        action = "updated"
    else:
        action = "installed"
    return Result("codex", path, action, detail, backup)


# --------------------------------------------------------------------------- #
# public API
# --------------------------------------------------------------------------- #
def install(home: str | os.PathLike | None = None, agents: str = "all", bin_path: str = "",
            dry_run: bool = False, force: bool = False) -> list[Result]:
    root = _home(home)
    argv = resolve_command(bin_path)
    picked, missing = _targets(agents, root)
    results = [
        _sync_codex_agent(root, argv, False, dry_run, force)
        if agent == "codex"
        else _sync_json_agent(agent, root, argv, False, dry_run)
        for agent in picked
    ]
    results.extend(
        Result(agent, config_path(agent, root), "missing",
               f"no {CONFIG_DIRS[agent]}/ in this home directory - `--agent {agent}` creates it")
        for agent in missing
    )
    return results


def uninstall(home: str | os.PathLike | None = None, agents: str = "all",
              dry_run: bool = False) -> list[Result]:
    root = _home(home)
    argv = resolve_command()
    picked, _ = _targets(agents, root)
    return [
        _sync_codex_agent(root, argv, True, dry_run, False)
        if agent == "codex"
        else _sync_json_agent(agent, root, argv, True, dry_run)
        for agent in picked
    ]


def _tilde(path: Path, root: Path) -> str:
    try:
        return "~/" + str(path.relative_to(root))
    except ValueError:
        return str(path)


def render(verb: str, argv: list[str], results: list[Result],
           dry_run: bool = False, home: str | os.PathLike | None = None) -> str:
    root = _home(home)
    head = f"ctxmap hook {verb}"
    if dry_run:
        head += " (dry run - nothing is written)"
    if verb == "install":
        head += f" · command {_cmdline(argv)}"
    lines = [head]
    if not results:
        lines.append("  nothing to do - no ~/.claude, ~/.codex or ~/.gemini in this home directory")
    for r in results:
        line = f"  {_MARK.get(r.action, '?')} {r.agent:<12}{r.action:<10}{_tilde(r.path, root)}"
        if r.backup:
            line += f"  backup {_tilde(r.backup, root)}"
        if r.detail:
            line += f"  {r.detail}"
        lines.append(line)
    if dry_run and results:
        would = sum(r.action in ("installed", "updated", "removed") for r in results)
        lines.append(f"  {would} file(s) would change" if would else "  nothing to change")
    return "\n".join(lines)
