"""`ctxmap hook install` / `uninstall`: putting the hook into three agents' configs.

Every test writes under `tmp_path` - no test may reach the real home directory - and the
point of each case is the same: a user's settings file comes back exactly as it was.  A
merge keeps unrelated keys, hooks and comments; a second install changes nothing; an
uninstall removes only entries whose command runs `ctxmap ... hook`; a file that does not
parse is reported instead of replaced.
"""
import json
import sys
import tomllib

from ctxmap import cli, hooks

CTXMAP = "/opt/bin/ctxmap"
START = "/opt/bin/ctxmap hook session-start"
STOP_CLAUDE = "/opt/bin/ctxmap hook stop --agent claude"
STOP_CODEX = ["/opt/bin/ctxmap", "hook", "stop", "--agent", "codex"]
START_ANTI = "/opt/bin/ctxmap hook session-start --agent antigravity"
STOP_ANTI = "/opt/bin/ctxmap hook stop --agent antigravity"


def _home(tmp_path):
    return tmp_path / "home"


def _install(home, *args) -> int:
    return cli.main(["hook", "install", "--home", str(home), *args])


def _uninstall(home, *args) -> int:
    return cli.main(["hook", "uninstall", "--home", str(home), *args])


def _write_json(path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _backups(path) -> list:
    return sorted(path.parent.glob(f"{path.name}.bak.*"))


# --------------------------------------------------------------------------- #
# Claude Code
# --------------------------------------------------------------------------- #
def test_claude_merges_keeps_every_other_hook_and_reverses(tmp_path, capsys):
    home = _home(tmp_path)
    settings = home / ".claude" / "settings.json"
    user_start = {"matcher": "startup", "hooks": [{"type": "command", "command": "echo hi"}]}
    user_post = {"hooks": [{"type": "command", "command": "prettier --write"}]}
    _write_json(settings, {
        "permissions": {"allow": ["Bash(ls:*)"]},
        "hooks": {"SessionStart": [user_start], "PostToolUse": [user_post]},
    })
    original = json.loads(settings.read_text(encoding="utf-8"))

    assert _install(home, "--agent", "claude", "--bin", CTXMAP) == 0
    doc = json.loads(settings.read_text(encoding="utf-8"))
    assert doc["permissions"] == original["permissions"]
    assert doc["hooks"]["PostToolUse"] == original["hooks"]["PostToolUse"]
    assert doc["hooks"]["SessionStart"][0] == user_start  # the user's hook stays first
    assert doc["hooks"]["SessionStart"][1] == {"hooks": [{"type": "command", "command": START}]}
    assert len(doc["hooks"]["SessionStart"]) == 2
    for event in ("PreCompact", "Stop"):
        assert doc["hooks"][event] == [{"hooks": [{"type": "command", "command": STOP_CLAUDE}]}]
    assert len(_backups(settings)) == 1
    assert "backup" in capsys.readouterr().out

    # idempotent: the second run rewrites nothing and backs nothing up again
    before = settings.read_text(encoding="utf-8")
    assert _install(home, "--agent", "claude", "--bin", CTXMAP) == 0
    assert settings.read_text(encoding="utf-8") == before
    assert len(_backups(settings)) == 1

    assert _uninstall(home, "--agent", "claude") == 0
    assert json.loads(settings.read_text(encoding="utf-8")) == original  # only our keys left


def test_claude_updates_an_old_ctxmap_entry_instead_of_adding_a_second(tmp_path):
    home = _home(tmp_path)
    settings = home / ".claude" / "settings.json"
    _write_json(settings, {"hooks": {"Stop": [{"hooks": [
        {"type": "command", "command": "/old/venv/bin/ctxmap hook stop --agent claude"},
    ]}]}})

    assert _install(home, "--agent", "claude", "--bin", CTXMAP) == 0
    doc = json.loads(settings.read_text(encoding="utf-8"))
    assert len(doc["hooks"]["Stop"]) == 1
    assert doc["hooks"]["Stop"][0]["hooks"][0]["command"] == STOP_CLAUDE


# --------------------------------------------------------------------------- #
# Codex CLI
# --------------------------------------------------------------------------- #
def test_codex_adds_notify_and_uninstall_restores_the_file_byte_for_byte(tmp_path):
    home = _home(tmp_path)
    cfg = home / ".codex" / "config.toml"
    original = '# my config\nmodel = "gpt-5"\n\n[profiles.fast]\nmodel = "o4-mini"\n'
    cfg.parent.mkdir(parents=True)
    cfg.write_text(original, encoding="utf-8")

    assert _install(home, "--agent", "codex", "--bin", CTXMAP) == 0
    text = cfg.read_text(encoding="utf-8")
    data = tomllib.loads(text)
    assert data["notify"] == STOP_CODEX
    assert data["model"] == "gpt-5"
    assert data["profiles"]["fast"]["model"] == "o4-mini"
    assert "# my config" in text  # comments survive the edit

    assert _install(home, "--agent", "codex", "--bin", CTXMAP) == 0
    assert cfg.read_text(encoding="utf-8") == text

    assert _uninstall(home, "--agent", "codex") == 0
    assert cfg.read_text(encoding="utf-8") == original


def test_codex_leaves_a_foreign_notify_alone_unless_forced(tmp_path, capsys):
    home = _home(tmp_path)
    cfg = home / ".codex" / "config.toml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text('model = "gpt-5"\nnotify = ["say", "done"]\n', encoding="utf-8")

    assert _install(home, "--agent", "codex", "--bin", CTXMAP) == 0
    assert 'notify = ["say", "done"]' in cfg.read_text(encoding="utf-8")
    assert "skipped" in capsys.readouterr().out
    assert not _backups(cfg)  # nothing was written, so there is nothing to back up

    assert _install(home, "--agent", "codex", "--bin", CTXMAP, "--force") == 0
    assert tomllib.loads(cfg.read_text(encoding="utf-8"))["notify"] == STOP_CODEX
    assert len(_backups(cfg)) == 1


def test_codex_replaces_a_multiline_notify_as_one_statement(tmp_path):
    home = _home(tmp_path)
    cfg = home / ".codex" / "config.toml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(
        'notify = [\n  "terminal-notifier",\n  "-message", "done",\n]\nmodel = "gpt-5"\n\n[tui]\nx = 1\n',
        encoding="utf-8",
    )

    assert _install(home, "--agent", "codex", "--bin", CTXMAP, "--force") == 0
    data = tomllib.loads(cfg.read_text(encoding="utf-8"))
    assert data["notify"] == STOP_CODEX
    assert data["model"] == "gpt-5"
    assert data["tui"] == {"x": 1}


# --------------------------------------------------------------------------- #
# Antigravity
# --------------------------------------------------------------------------- #
def test_antigravity_writes_flat_entries_and_keeps_the_existing_ones(tmp_path):
    home = _home(tmp_path)
    path = home / ".gemini" / "config" / "hooks.json"
    mine = {"type": "command", "command": "echo hi", "timeout": 3000}
    other = [{"type": "command", "command": "noop"}]
    _write_json(path, {"SessionStart": [mine], "Other": other})

    assert _install(home, "--agent", "antigravity", "--bin", CTXMAP) == 0
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert doc["SessionStart"][0] == mine
    ours = doc["SessionStart"][1]
    assert ours == {"type": "command", "command": START_ANTI, "timeout": 5000}
    assert "hooks" not in ours and "matcher" not in ours  # flat, not Claude's nested shape
    assert doc["Stop"] == [{"type": "command", "command": STOP_ANTI, "timeout": 5000}]
    assert doc["Other"] == other

    assert _uninstall(home, "--agent", "antigravity") == 0
    assert json.loads(path.read_text(encoding="utf-8")) == {"SessionStart": [mine], "Other": other}


# --------------------------------------------------------------------------- #
# safety: dry run, agent selection, broken files
# --------------------------------------------------------------------------- #
def test_dry_run_writes_nothing_and_creates_no_backup(tmp_path, capsys):
    home = _home(tmp_path)
    (home / ".claude").mkdir(parents=True)
    settings = home / ".claude" / "settings.json"

    assert _install(home, "--agent", "claude", "--dry-run", "--bin", CTXMAP) == 0
    assert not settings.exists()
    assert not list((home / ".claude").iterdir())  # not even a backup file
    out = capsys.readouterr().out
    assert "dry run" in out and "~/.claude/settings.json" in out and "SessionStart" in out

    settings.write_text('{"hooks": {}}\n', encoding="utf-8")
    before = settings.read_text(encoding="utf-8")
    assert _install(home, "--agent", "claude", "--dry-run", "--bin", CTXMAP) == 0
    assert settings.read_text(encoding="utf-8") == before
    assert not _backups(settings)

    assert _install(home, "--agent", "claude", "--bin", CTXMAP) == 0  # the real run writes
    assert len(_backups(settings)) == 1


def test_agent_all_touches_only_the_tools_installed_here(tmp_path, capsys):
    home = _home(tmp_path)
    (home / ".claude").mkdir(parents=True)

    assert _install(home, "--bin", CTXMAP) == 0
    assert (home / ".claude" / "settings.json").exists()
    assert not (home / ".codex").exists() and not (home / ".gemini").exists()
    out = capsys.readouterr().out
    assert "missing" in out and ".codex" in out and ".gemini" in out

    (home / ".gemini").mkdir()
    assert _install(home, "--bin", CTXMAP) == 0
    assert (home / ".gemini" / "config" / "hooks.json").exists()
    assert not (home / ".codex").exists()

    # naming one agent creates its directory, because that one was asked for
    assert _install(home, "--agent", "codex", "--bin", CTXMAP) == 0
    assert tomllib.loads((home / ".codex" / "config.toml").read_text(encoding="utf-8"))["notify"] == STOP_CODEX


def test_a_file_that_does_not_parse_is_reported_not_replaced(tmp_path, capsys):
    home = _home(tmp_path)
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text("{oops", encoding="utf-8")
    assert _install(home, "--agent", "claude", "--bin", CTXMAP) == 1
    assert settings.read_text(encoding="utf-8") == "{oops"
    assert "not valid JSON" in capsys.readouterr().out

    cfg = home / ".codex" / "config.toml"
    cfg.parent.mkdir()
    cfg.write_text("notify = [\n", encoding="utf-8")
    assert _install(home, "--agent", "codex", "--bin", CTXMAP) == 1
    assert cfg.read_text(encoding="utf-8") == "notify = [\n"


def test_home_and_command_fall_back_to_the_environment(tmp_path, monkeypatch):
    home = tmp_path / "envhome"
    (home / ".claude").mkdir(parents=True)
    monkeypatch.setenv("CTXMAP_HOME", str(home))
    monkeypatch.setattr(hooks.shutil, "which", lambda name: None)  # no ctxmap on the PATH

    result = hooks.install(agents="claude")[0]
    assert (result.agent, result.action) == ("claude", "installed")
    doc = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
    command = doc["hooks"]["SessionStart"][0]["hooks"][0]["command"]
    assert "-m ctxmap hook session-start" in command
    assert command.startswith(sys.executable)


def test_is_ours_recognises_every_spelling_the_three_agents_use():
    assert hooks.is_ours("/usr/local/bin/ctxmap hook stop")
    assert hooks.is_ours(["/opt/py", "-m", "ctxmap", "hook", "stop", "--agent", "codex"])
    assert hooks.is_ours("'/Users/me/my venv/ctxmap' hook session-start")
    assert not hooks.is_ours("/usr/bin/say done")
    assert not hooks.is_ours("ctxmap map")  # a ctxmap command, but not the hook
    assert not hooks.is_ours(None)
