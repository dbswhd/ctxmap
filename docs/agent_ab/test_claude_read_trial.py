import json

from docs.agent_ab import claude_read_trial as hook


def test_delivery_and_expiry(tmp_path, monkeypatch, capsys):
    import io
    data = dict(cwd=str(tmp_path), hook_event_name="UserPromptSubmit")
    assert hook.reminder(data, tmp_path, hook.END - 1) is None
    (tmp_path / ".git").touch()
    assert hook.reminder(data, tmp_path, hook.END) is None
    monkeypatch.setattr(hook.time, "time", lambda: hook.END - 1)
    monkeypatch.setattr(hook.sys, "stdin", io.StringIO(json.dumps(data)))
    hook.main()
    assert json.loads(capsys.readouterr().out) == {"hookSpecificOutput": {
        "hookEventName": "UserPromptSubmit", "additionalContext": hook.PROMPT}}


def test_bash_and_read(tmp_path):
    (tmp_path / ".git").mkdir()
    data = dict(cwd=str(tmp_path), session_id="example", hook_event_name="PreToolUse",
                tool_name="Bash")
    cache = tmp_path / "markers"

    def send(cmd):
        return hook.reminder(dict(data, tool_input={"command": cmd}), cache, hook.END - 1)

    for cmd in ("rg test a.py", "cat log.txt", "head -80 a.ts", "sed -n '21,100p' file.swift",
                "ctxmap read a.py; cat a.py", "cat $unknown.py"):
        assert send(cmd) is None
    assert send("rg name; sed -n '1,120p' src/app.swift") == hook.REMINDER
    assert send("cat src/app.swift") is None
    data.update(tool_name="Read", session_id="second", tool_input={"file_path": "a.tsx", "limit": 80})
    assert hook.reminder(data, cache, hook.END - 1) is None
    data["tool_input"]["limit"] = 81
    assert hook.reminder(data, cache, hook.END - 1) == hook.REMINDER
