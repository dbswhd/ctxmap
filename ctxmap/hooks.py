"""`ctxmap hook session-start`, and putting it into each agent's global config.

The hook only reads: in a repository that has a `docs/HANDOFF.md`, it prints the two-line
brief.  It never writes a note (the agent does that with `handoff_write`) and never
creates a file in a folder ctxmap was not already used in - it runs in every folder an
agent opens, home directory included.

  ~/.claude/settings.json        Claude Code   hooks.SessionStart
  ~/.gemini/config/hooks.json    Antigravity   flat SessionStart array
  ~/.codex/config.toml           Codex CLI     nothing; an old ctxmap `notify` is removed

Earlier versions also hooked Stop / PreCompact / Codex `notify` to write the note; install
and uninstall both take those entries out.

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
import select
import shlex
import shutil
import stat
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import gitx, handoff, store, usage

AGENTS = ("claude", "codex", "antigravity")

# The directory whose presence means "this agent is installed here".
CONFIG_DIRS = {"claude": ".claude", "codex": ".codex", "antigravity": ".gemini"}

# Claude reads hooks as `{event: [{"matcher": ..., "hooks": [{"type", "command"}]}]}`.
CLAUDE_EVENTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("SessionStart", ("session-start",)),
)
CLAUDE_LEGACY = ("PreCompact", "Stop")  # removed on install too

# Antigravity's file is the same event without the matcher/hooks nesting.
ANTIGRAVITY_EVENTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("SessionStart", ("session-start", "--agent", "antigravity")),
)
ANTIGRAVITY_LEGACY = ("Stop",)
ANTIGRAVITY_TIMEOUT_MS = 5000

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
    plan = [(e, t, remove) for e, t in CLAUDE_EVENTS] + [(e, (), True) for e in CLAUDE_LEGACY]
    for event, tail, drop in plan:
        target = _hook_cmd(argv, tail)
        groups = hooks.get(event)
        if groups is None:
            if drop:
                continue
            hooks[event] = [{"hooks": [{"type": "command", "command": target}]}]
            changed = True
            touched.append(event)
            continue
        if not isinstance(groups, list):
            return "skipped", f"`hooks.{event}` is not an array - left alone"
        found, moved = _claude_event(groups, target, drop)
        if not found and not drop:
            groups.append({"hooks": [{"type": "command", "command": target}]})
            moved = True
        if found or moved:
            touched.append(event)
        changed = changed or moved
        if drop and moved and not groups:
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
    plan = [(e, t, remove) for e, t in ANTIGRAVITY_EVENTS] + [(e, (), True) for e in ANTIGRAVITY_LEGACY]
    for event, tail, drop in plan:
        target = _hook_cmd(argv, tail)
        entries = holder.get(event)
        if entries is None:
            if drop:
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
            if drop:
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
        if not hit and not drop:
            entries.append({"type": "command", "command": target, "timeout": ANTIGRAVITY_TIMEOUT_MS})
            changed = True
        if hit or (not drop and entries):
            touched.append(event)
        if drop and hit and not entries:
            del holder[event]
    if remove and changed and not holder:
        doc.pop("hooks", None)
    if not changed:
        return ("absent", "no ctxmap hook entry") if remove else ("unchanged", "")
    return "changed", ", ".join(touched)


# --------------------------------------------------------------------------- #
# Codex CLI: one top-level `notify` in TOML
# --------------------------------------------------------------------------- #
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


def _sync_codex(text: str) -> tuple[str | None, str, str]:
    """Take out a `notify` an older ctxmap wrote; someone else's is left alone.
    (new text or None, action, detail).  Raises TOMLDecodeError on a broken file."""
    current = tomllib.loads(text).get("notify")
    if current is None:
        return None, "absent", "no notify"
    if not is_ours(current):
        return None, "absent", "notify is not ctxmap - left alone"
    return _toml_strip(text, "notify") or "", "changed", "notify (old ctxmap entry)"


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


def _sync_codex_agent(home: Path, dry_run: bool) -> Result:
    path = config_path("codex", home)
    if not path.exists():
        return Result("codex", path, "absent", "no config file")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return Result("codex", path, "error", f"{exc.strerror or exc} - left untouched")
    try:
        new, action, detail = _sync_codex(text)
    except (tomllib.TOMLDecodeError, ValueError) as exc:
        return Result("codex", path, "error", f"config.toml does not parse ({exc}) - left untouched")
    if new is None:
        return Result("codex", path, action, detail)
    try:
        backup = _write(path, new, dry_run)
    except OSError as exc:
        return Result("codex", path, "error", f"{exc.strerror or exc} - left untouched")
    return Result("codex", path, "removed", detail, backup)


# --------------------------------------------------------------------------- #
# public API
# --------------------------------------------------------------------------- #
def install(home: str | os.PathLike | None = None, agents: str = "all", bin_path: str = "",
            dry_run: bool = False) -> list[Result]:
    root = _home(home)
    argv = resolve_command(bin_path)
    picked, missing = _targets(agents, root)
    results = [
        _sync_codex_agent(root, dry_run)  # Codex gets no hook now; only an old one is removed
        if agent == "codex"
        else _sync_json_agent(agent, root, argv, False, dry_run)
        for agent in picked
    ]
    results.extend(
        Result(agent, config_path(agent, root), "missing",
               f"no {CONFIG_DIRS[agent]}/ in this home directory - `--agent {agent}` creates it")
        for agent in missing
        if agent != "codex"
    )
    return results


def uninstall(home: str | os.PathLike | None = None, agents: str = "all",
              dry_run: bool = False) -> list[Result]:
    root = _home(home)
    argv = resolve_command()
    picked, _ = _targets(agents, root)
    return [
        _sync_codex_agent(root, dry_run)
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


# --------------------------------------------------------------------------- #
# the hook itself: `ctxmap hook session-start`
# --------------------------------------------------------------------------- #
def _read_stdin() -> str:
    """The JSON a hook pipes in; empty when there is no stdin at all."""
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return ""
        try:  # a hook must never hang waiting for a payload that is not coming
            ready, _, _ = select.select([sys.stdin], [], [], 3.0)
            if not ready:
                return ""
        except (OSError, ValueError, TypeError):
            pass
        return sys.stdin.read()
    except (OSError, ValueError, AttributeError):
        return ""


def stdin_payload() -> dict:
    try:
        data = json.loads(_read_stdin().strip() or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _root_from(data: dict, fallback: str = "") -> Path:
    """The agent's cwd from the payload, pulled up to the repository root so the note
    is found at the top of the repo whichever subdirectory the agent started in."""
    base = Path(os.path.expanduser(fallback or ".")).resolve()
    raw = ""
    for key in ("cwd", "workspace", "project_dir", "projectDir", "root"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            raw = value.strip()
            break
    cand = Path(os.path.expanduser(raw)) if raw else base
    if raw and not cand.is_absolute():
        cand = base / cand
    top = gitx._run(cand, "rev-parse", "--show-toplevel")
    return Path(top) if top else cand


def run(event: str, agent: str = "claude", root: str = "") -> int:
    """Always exit 0 and never create a file: this runs in every folder an agent opens.

    `session-start` prints the brief when the repo has a note, and records the session id
    only where `.cache/ctxmap/` already exists.  `stop` is a no-op kept so a config an older
    ctxmap installed does not fail every turn until `ctxmap hook install` cleans it up.
    """
    try:
        if event != "session-start":
            if agent == "antigravity":
                print("{}")  # Antigravity treats a Stop hook without JSON as a failure
            return 0
        data = stdin_payload()
        where = _root_from(data, root)
        if store.index_dir(where).is_dir():
            usage.note_session(where, agent, data)
        text = handoff.brief(handoff.payload(where)) if (where / handoff.NOTE).is_file() else ""
        if agent == "antigravity":
            steps = [{"systemMessage": {"systemMessage": text}}] if text.strip() else []
            print(json.dumps({"injectSteps": steps}, ensure_ascii=False))
        elif text:
            print(text, end="")
    except Exception:  # noqa: BLE001 - a hook never fails, never traces back
        pass
    return 0
