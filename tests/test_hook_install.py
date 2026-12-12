"""`ctxmap hook install` / `uninstall`: the SessionStart hook in Claude and Antigravity,
and the Stop / PreCompact / Codex `notify` entries older versions wrote taken back out.

Every test writes under `tmp_path` - no test may reach the real home directory - and the
point of each case is the same: a user's settings file comes back exactly as it was.  A
merge keeps unrelated keys, hooks and comments; a second install changes nothing; an
uninstall removes only entries whose command runs `ctxmap ... hook`; a file that does not
parse is reported instead of replaced.
"""
import json
import sys

from ctxmap import cli, hooks

CTXMAP = "/opt/bin/ctxmap"
START = "/opt/bin/ctxmap hook session-start"
STOP_CLAUDE = "/opt/bin/ctxmap hook stop --agent claude"
STOP_CODEX = ["/opt/bin/ctxmap", "hook", "stop", "--agent", "codex"]
START_ANTI = "/opt/bin/ctxmap hook session-start --agent antigravity"
STOP_ANTI = "/opt/bin/ctxmap hook stop --agent antigravity"
CODEX_OLD = 'notify = ["/opt/bin/ctxmap", "hook", "stop", "--agent", "codex"]\n'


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
    assert "Stop" not in doc["hooks"] and "PreCompact" not in doc["hooks"]
    assert len(_backups(settings)) == 1
    assert "backup" in capsys.readouterr().out

    # idempotent: the second run rewrites nothing and backs nothing up again
    before = settings.read_text(encoding="utf-8")
    assert _install(home, "--agent", "claude", "--bin", CTXMAP) == 0
    assert settings.read_text(encoding="utf-8") == before
    assert len(_backups(settings)) == 1

    assert _uninstall(home, "--agent", "claude") == 0
    assert json.loads(settings.read_text(encoding="utf-8")) == original  # only our keys left


def test_claude_install_removes_the_old_stop_and_precompact_entries(tmp_path):
    home = _home(tmp_path)
    settings = home / ".claude" / "settings.json"
    user_stop = {"hooks": [{"type": "command", "command": "say done"}]}
    _write_json(settings, {"hooks": {
        "Stop": [user_stop, {"hooks": [{"type": "command", "command": STOP_CLAUDE}]}],
        "PreCompact": [{"hooks": [{"type": "command", "command": STOP_CLAUDE}]}],
        "SessionStart": [{"hooks": [{"type": "command", "command": "/old/venv/bin/ctxmap hook session-start"}]}],
    }})

    assert _install(home, "--agent", "claude", "--bin", CTXMAP) == 0
    doc = json.loads(settings.read_text(encoding="utf-8"))
    assert doc["hooks"]["Stop"] == [user_stop]  # the user's Stop hook stays
    assert "PreCompact" not in doc["hooks"]
    assert doc["hooks"]["SessionStart"] == [{"hooks": [{"type": "command", "command": START}]}]

# --------------------------------------------------------------------------- #
# Codex CLI
# --------------------------------------------------------------------------- #
def test_codex_install_and_uninstall_remove_an_old_ctxmap_notify(tmp_path):
    home = _home(tmp_path)
    cfg = home / ".codex" / "config.toml"
    original = '# my config\nmodel = "gpt-5"\n\n[profiles.fast]\nmodel = "o4-mini"\n'
    cfg.parent.mkdir(parents=True)
    cfg.write_text('# my config\nmodel = "gpt-5"\n' + CODEX_OLD + '\n[profiles.fast]\nmodel = "o4-mini"\n', encoding="utf-8")

    assert _install(home, "--agent", "codex", "--bin", CTXMAP) == 0
    assert cfg.read_text(encoding="utf-8") == original
    assert len(_backups(cfg)) == 1

    assert _install(home, "--agent", "codex", "--bin", CTXMAP) == 0  # nothing left to do
    assert _uninstall(home, "--agent", "codex") == 0
    assert cfg.read_text(encoding="utf-8") == original
    assert len(_backups(cfg)) == 1


def test_codex_leaves_a_foreign_notify_alone(tmp_path):
    home = _home(tmp_path)
    cfg = home / ".codex" / "config.toml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text('model = "gpt-5"\nnotify = ["say", "done"]\n', encoding="utf-8")

    assert _install(home, "--agent", "codex", "--bin", CTXMAP) == 0
    assert _uninstall(home, "--agent", "codex") == 0
    assert cfg.read_text(encoding="utf-8") == 'model = "gpt-5"\nnotify = ["say", "done"]\n'
    assert not _backups(cfg)


# --------------------------------------------------------------------------- #
# Antigravity
# --------------------------------------------------------------------------- #
def test_antigravity_writes_flat_entries_and_keeps_the_existing_ones(tmp_path):
    home = _home(tmp_path)
    path = home / ".gemini" / "config" / "hooks.json"
    mine = {"type": "command", "command": "echo hi", "timeout": 3000}
    other = [{"type": "command", "command": "noop"}]
    _write_json(path, {"SessionStart": [mine], "Other": other,
                       "Stop": [{"type": "command", "command": STOP_ANTI, "timeout": 5000}]})

    assert _install(home, "--agent", "antigravity", "--bin", CTXMAP) == 0
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert doc["SessionStart"][0] == mine
    ours = doc["SessionStart"][1]
    assert ours == {"type": "command", "command": START_ANTI, "timeout": 5000}
    assert "hooks" not in ours and "matcher" not in ours  # flat, not Claude's nested shape
    assert "Stop" not in doc  # the old Stop entry is taken out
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
    assert "missing" in out and ".gemini" in out and ".codex" not in out  # Codex gets no hook

    (home / ".gemini").mkdir()
    assert _install(home, "--bin", CTXMAP) == 0
    assert (home / ".gemini" / "config" / "hooks.json").exists()
    assert not (home / ".codex").exists()

    # naming Codex does not create it: there is nothing to install there any more
    assert _install(home, "--agent", "codex", "--bin", CTXMAP) == 0
    assert not (home / ".codex").exists()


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
