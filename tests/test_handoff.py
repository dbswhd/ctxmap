"""The handoff note: `docs/HANDOFF.md` written by a session, read by the next one.

What these tests pin down:

  * the note is a file, the baseline commit is recorded in `meta` *and* in the note,
    so deleting `.ctxmap/` does not lose it;
  * `stale` counts committed and uncommitted changes, `gone`/`new` compare the note's
    own path list, and the note file itself never shows up as work in progress;
  * the direction check notices that the "next step" the note names is already there;
  * `--auto` fills only what a transcript or payload really says, leaves a marker for
    judgment, prints instead of writing unless asked, and does not rewrite an
    unchanged note every Codex turn;
  * `--brief` stays inside a hook's budget (300 tokens, 12 lines);
  * `hook session-start`/`hook stop` never fail, and speak each agent's own dialect
    (plain text for Claude, nothing for Codex, JSON for Antigravity);
  * `hook stop` says one line through `systemMessage` once the context is past
    `CTXMAP_CONTEXT_WARN`, counts the main chain only, and stays silent under the
    limit, under `PreCompact`, with the warning off and on a transcript it cannot read.
"""
import io
import json
import subprocess

import pytest

from ctxmap import cli, handoff, render


def _git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def _commit(root, message="work"):
    _git(root, "add", "-A")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", message)


def _write(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture()
def root(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    _git(project, "init", "-q")
    _write(project, "app/core.py", "def parse(text):\n    return text.strip()\n")
    _write(project, "README.md", "# proj\n")
    _commit(project, "init")
    return project


def _log(root, entries, name="session.jsonl"):
    path = root / name
    path.write_text(
        "\n".join(e if isinstance(e, str) else json.dumps(e, ensure_ascii=False) for e in entries) + "\n",
        encoding="utf-8",
    )
    return str(path)


BODY = """## 목표
handoff 명령을 붙인다

## 다음 한 수
ctxmap/handoff.py 골격 만들기

## 건드린 파일
app/core.py
"""


# --------------------------------------------------------------------------- #
# reading, writing, baseline
# --------------------------------------------------------------------------- #
def test_read_without_note_is_one_short_line(root):
    res = handoff.payload(root)
    assert res["status"] == "no-note"
    assert handoff.render(res).count("\n") == 1
    assert cli.main(["handoff", "--root", str(root)]) == 0


def test_set_writes_seven_sections_and_records_the_baseline(root):
    res = handoff.write_note(root, BODY)
    text = (root / handoff.NOTE).read_text(encoding="utf-8")
    assert text.startswith("# HANDOFF\n<!-- commit: ")
    for _, heading, _ in handoff.SECTIONS:
        assert f"## {heading}" in text
    assert "handoff 명령을 붙인다" in text
    parsed = handoff.parse_note(text)
    assert parsed["commit"] == res["baseline"] != ""
    meta = handoff._meta(root)
    assert meta["handoff_commit"] == res["baseline"]
    assert meta["handoff_at"] == res["at"]


def test_set_keeps_sections_it_was_not_given(root):
    handoff.write_note(root, "## 목표\n목표 A\n\n## 금지\nforce push 금지\n")
    handoff.write_note(root, "## 다음 한 수\n다음 B\n")
    text = (root / handoff.NOTE).read_text(encoding="utf-8")
    assert "목표 A" in text and "force push 금지" in text and "다음 B" in text


def test_stdin_without_a_heading_is_refused(root, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO("그냥 산문"))
    assert cli.main(["handoff", "--root", str(root), "--set", "--stdin"]) == 2
    assert not (root / handoff.NOTE).exists()


def test_read_after_set_is_clean_and_check_exits_zero(root):
    handoff.write_note(root, BODY)
    res = handoff.payload(root)
    assert (res["stale"], res["gone"], res["new"]) == ([], [], [])
    out = handoff.render(res)
    assert "[stale] nothing changed" in out
    assert out.strip().splitlines()[-1].startswith("[check]")
    assert cli.main(["handoff", "--root", str(root), "--check"]) == 0


def test_baseline_comes_back_from_the_note_when_the_cache_is_gone(root):
    import shutil

    res = handoff.write_note(root, BODY)
    shutil.rmtree(root / ".ctxmap")
    again = handoff.payload(root)
    assert again["baseline"] == res["baseline"]
    assert again["baseline_source"] == "note"
    assert again["stale"] == []


# --------------------------------------------------------------------------- #
# stale / gone / new
# --------------------------------------------------------------------------- #
def test_uncommitted_and_untracked_changes_are_stale(root):
    handoff.write_note(root, BODY)
    _write(root, "app/core.py", "def parse(text):\n    return text.strip().lower()\n")
    _write(root, "app/handoff.py", "x = 1\n")
    res = handoff.payload(root)
    by_path = {r["path"]: r for r in res["stale"]}
    assert by_path["app/core.py"]["status"] == "M"
    assert by_path["app/core.py"]["added"] == 1 and by_path["app/core.py"]["removed"] == 1
    assert by_path["app/handoff.py"]["status"] == "??"
    assert by_path["app/handoff.py"]["added"] == 1
    assert [r["path"] for r in res["new"]] == ["app/handoff.py"]
    assert handoff.needs_attention(res)
    assert cli.main(["handoff", "--root", str(root), "--check"]) == 1


def test_committed_change_after_the_baseline_is_stale(root):
    handoff.write_note(root, BODY)
    _write(root, "app/core.py", "def parse(text):\n    return text\n")
    _commit(root, "change core")
    res = handoff.payload(root)
    assert res["commits_since"] == 1
    assert [r["path"] for r in res["stale"]] == ["app/core.py"]


def test_note_paths_missing_now_are_gone(root):
    handoff.write_note(root, "## 건드린 파일\napp/old.py\napp/core.py\n")
    res = handoff.payload(root)
    assert [r["path"] for r in res["gone"]] == ["app/old.py"]
    out = handoff.render(res)
    assert "[gone] 1 listed in the note, missing now" in out
    assert "app/core.py" not in [r["path"] for r in res["gone"]]


def test_gone_suggests_a_close_name_in_the_same_directory(root):
    _write(root, "app/handoff.py", "x = 1\n")
    handoff.write_note(root, "## 건드린 파일\napp/handof.py\napp/elsewhere.py\n")
    res = handoff.payload(root)
    near = {r["path"]: r["near"] for r in res["gone"]}
    assert near["app/handof.py"] == "app/handoff.py"
    assert near["app/elsewhere.py"] == ""  # nothing close enough in app/
    assert "did you mean app/handoff.py?" in handoff.render(res)


def test_no_self_noise_from_the_note_or_the_cache(root):
    """Writing the note changes `git status`; it must never come back as stale work."""
    res = handoff.write_note(root, BODY)
    _write(root, "app/core.py", "def parse(text):\n    return text\n")
    again = handoff.write_auto(root, "", {}, save=True)  # writes the note again
    assert again["written"]
    check = handoff.payload(root)
    paths = [r["path"] for r in check["stale"] + check["new"] + check["gone"]]
    assert handoff.NOTE not in paths
    assert not [p for p in paths if p.startswith(".ctxmap/")]
    assert paths == ["app/core.py"]
    assert handoff.NOTE not in handoff.note_files(again["sections"]["files"])
    assert res["baseline"]


# --------------------------------------------------------------------------- #
# direction check
# --------------------------------------------------------------------------- #
def test_direction_check_flags_a_next_step_already_in_the_tree(root):
    handoff.write_note(root, "## 다음 한 수\nctxmap/handoff.py 골격 만들기\n")
    _write(root, "ctxmap/handoff.py", "x = 1\n")
    res = handoff.payload(root)
    last = handoff.render(res, full=True).strip().splitlines()[-1]
    assert "already there" in last and "ctxmap/handoff.py" in last
    assert "next step names it" in handoff.render(res)


def test_direction_check_says_so_when_nothing_matches(root):
    handoff.write_note(root, "## 다음 한 수\nusage --sessions 표 만들기\n")
    res = handoff.payload(root)
    assert "not among the changed files" in handoff.render(res)


# --------------------------------------------------------------------------- #
# not a repository, capped output
# --------------------------------------------------------------------------- #
def test_not_a_git_directory_degrades_to_one_line(tmp_path):
    plain = tmp_path / "plain"
    _write(plain, "docs/HANDOFF.md", "# HANDOFF\n## 다음 한 수\n무엇이든\n")
    res = handoff.payload(plain)
    assert res["status"] == "not-git"
    assert len(handoff.render(res).strip().splitlines()) == 1
    assert handoff.check_line(res).startswith("ctxmap handoff:")
    assert cli.main(["handoff", "--root", str(plain), "--check"]) == 0


def test_default_output_is_capped_and_full_shows_everything(root):
    handoff.write_note(root, "## 건드린 파일\n" + "\n".join(f"app/m{i}.py" for i in range(3)))
    for i in range(10):
        _write(root, f"app/n{i}.py", "x = 1\n")
    res = handoff.payload(root)
    short = handoff.render(res).strip().splitlines()
    assert len(short) <= 12
    assert short[-1].startswith("[check]")
    assert "more lines" in "\n".join(short)
    assert len(handoff.render(res, full=True).strip().splitlines()) > 12


# --------------------------------------------------------------------------- #
# --auto
# --------------------------------------------------------------------------- #
def test_auto_reads_the_transcript_tail(root):
    log = _log(
        root,
        [
            {"type": "user", "message": {"role": "user", "content": "ctxmap에 handoff 명령을 붙여줘"}},
            {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "골격부터 만들겠습니다."}]}},
            {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "1", "content": "ok"}]}},
            {"type": "user", "message": {"role": "user", "content": "<system-reminder>ignore me</system-reminder>이어서 계속"}},
        ],
    )
    _write(root, "app/core.py", "def parse(text):\n    return text\n")
    res = handoff.write_auto(root, log, None, save=False)
    assert res["sections"]["goal"] == "이어서 계속"
    assert res["sections"]["done"] == "골격부터 만들겠습니다."
    assert "app/core.py" in res["sections"]["files"]
    assert res["sections"]["next"] == handoff.PLACEHOLDER
    assert res["sections"]["never"] == handoff.PLACEHOLDER
    assert not (root / handoff.NOTE).exists()  # printed, not saved


def test_auto_survives_a_broken_transcript(root):
    log = _log(
        root,
        [
            '{"type":"user","message":{"role":"user","content":"첫 목표"}}',
            "not json at all",
            '{"type":"user","mess',
        ],
    )
    res = handoff.write_auto(root, log, None, save=False)
    assert res["sections"]["goal"] == "첫 목표"


def test_auto_with_empty_or_missing_transcript_degrades(root):
    empty = root / "empty.jsonl"
    empty.write_text("", encoding="utf-8")
    res = handoff.write_auto(root, str(empty), None, save=False)
    assert res["sections"]["goal"] == handoff.PLACEHOLDER
    res = handoff.write_auto(root, str(root / "nope.jsonl"), None, save=False)
    assert res["sections"]["goal"] == handoff.PLACEHOLDER


def test_auto_print_does_not_write_and_write_does(root):
    log = _log(root, [{"type": "user", "message": {"role": "user", "content": "목표 하나"}}])
    assert cli.main(["handoff", "--root", str(root), "--auto", "--transcript", log]) == 0
    assert not (root / handoff.NOTE).exists()
    assert cli.main(["handoff", "--root", str(root), "--auto", "--transcript", log, "--write"]) == 0
    assert "목표 하나" in (root / handoff.NOTE).read_text(encoding="utf-8")
    assert handoff._meta(root)["handoff_commit"]


def test_auto_keeps_a_next_step_a_person_wrote(root):
    handoff.write_note(root, "## 다음 한 수\n사람이 쓴 다음 수\n")
    res = handoff.write_auto(root, "", None, save=False)
    assert res["sections"]["next"] == "사람이 쓴 다음 수"


def test_auto_preserves_read_only_sections(root):
    """`정한 것`/`금지`/`다음 한 수` are the last session's judgment: --auto keeps them,
    even across repeated runs and even when it rewrites the mechanical fields."""
    handoff.write_note(
        root,
        "## 다음 한 수\n사람이 쓴 다음 수\n\n## 정한 것\n노트는 파일로 둔다\n\n## 금지\nforce push 금지\n",
    )
    log = _log(root, [{"type": "user", "message": {"role": "user", "content": "새 목표"}}])
    first = handoff.write_auto(root, log, None, save=True)
    second = handoff.write_auto(root, log, None, save=True)
    text = (root / handoff.NOTE).read_text(encoding="utf-8")
    assert first["sections"]["next"] == "사람이 쓴 다음 수"
    assert second["sections"]["decided"] == "노트는 파일로 둔다"
    assert second["sections"]["never"] == "force push 금지"
    assert second["sections"]["goal"] == "새 목표"  # the mechanical field did move
    assert "force push 금지" in text and "노트는 파일로 둔다" in text


def test_auto_keeps_the_goal_when_the_session_changed_nothing(root):
    handoff.write_note(root, "## 목표\n인덱스 복구\n\n## 지금까지\n원인 찾음\n")
    hello = _log(root.parent, [
        {"type": "user", "message": {"role": "user", "content": "안녕"}},
        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "안녕하세요!"}]}},
    ])
    res = handoff.write_auto(root, hello, None, save=False)
    assert res["sections"]["goal"] == "인덱스 복구"
    assert res["sections"]["done"] == "원인 찾음"
    _write(root, "app/core.py", "x = 1\n")  # once work happens, the goal moves again
    res = handoff.write_auto(root, hello, None, save=False)
    assert res["sections"]["goal"] == "안녕"


# --------------------------------------------------------------------------- #
# --brief (what a SessionStart hook injects)
# --------------------------------------------------------------------------- #
def test_brief_is_four_lines_at_most_and_under_120_tokens(root):
    handoff.write_note(root, "## 다음 한 수\nctxmap/handoff.py 골격\n\n## 건드린 파일\napp/old.py\n")
    for i in range(6):
        _write(root, f"app/m{i}.py", "x = 1\n")
    res = handoff.payload(root)
    text = handoff.brief(res)
    lines = text.strip().splitlines()
    assert len(lines) <= 4
    assert lines[0].startswith(f"HANDOFF {res['baseline']}")
    assert "다음: ctxmap/handoff.py 골격" in lines[0]
    assert "변경 6" in text and "없어짐 1" in text and "새 파일 6" in text
    assert "ctxmap handoff" in text  # where to read the rest
    assert "m0.py" not in text  # counts only: names are one command away
    assert render.count_tokens(text) <= 120


def test_brief_shows_the_goal_when_the_next_step_is_only_a_placeholder(root):
    handoff.write_note(root, f"## 목표\nPR 병합 확인\n\n## 다음 한 수\n{handoff.PLACEHOLDER}\n")
    res = handoff.payload(root)
    first = handoff.brief(res).splitlines()[0]
    assert res["next_step"] == ""
    assert "목표: PR 병합 확인" in first and handoff.PLACEHOLDER not in first


def test_brief_is_silent_without_a_note(root):
    assert handoff.brief(handoff.payload(root)) == ""


# --------------------------------------------------------------------------- #
# hooks: three agents, three dialects
# --------------------------------------------------------------------------- #
def test_hook_session_start_prints_plain_text_for_claude(root, capsys):
    handoff.write_note(root, "## 다음 한 수\n무엇\n")
    assert cli.main(["hook", "session-start", "--root", str(root)]) == 0
    out = capsys.readouterr().out
    assert out.startswith("HANDOFF ")
    assert not out.lstrip().startswith("{")


def test_hook_antigravity_session_start_wraps_the_brief_in_json(root, capsys):
    handoff.write_note(root, "## 다음 한 수\n무엇\n")
    assert cli.main(["hook", "session-start", "--agent", "antigravity", "--root", str(root)]) == 0
    out = capsys.readouterr().out
    data = json.loads(out)
    assert data["injectSteps"][0]["systemMessage"]["systemMessage"].startswith("HANDOFF ")


def test_hook_antigravity_stop_prints_empty_object_and_writes(root, capsys, monkeypatch):
    payload = json.dumps({"conversationId": "conv-1", "cwd": str(root), "lastUserInput": "안티 목표"})
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    assert cli.main(["hook", "stop", "--agent", "antigravity"]) == 0
    assert capsys.readouterr().out.strip() == "{}"
    assert "안티 목표" in (root / handoff.NOTE).read_text(encoding="utf-8")


def test_hook_antigravity_session_start_without_a_note_injects_nothing(root, capsys):
    assert cli.main(["hook", "session-start", "--agent", "antigravity", "--root", str(root)]) == 0
    assert json.loads(capsys.readouterr().out) == {"injectSteps": []}


def test_hook_antigravity_stop_skips_while_not_fully_idle(root, capsys):
    payload = json.dumps({"conversationId": "conv-2", "cwd": str(root), "fullyIdle": False})
    assert cli.main(["hook", "stop", "--agent", "antigravity", payload]) == 0
    assert capsys.readouterr().out.strip() == "{}"
    assert not (root / handoff.NOTE).exists()


def test_hook_stop_codex_reads_the_argv_payload(root, capsys):
    payload = json.dumps(
        {
            "type": "agent-turn-complete",
            "thread-id": "thread-9",
            "cwd": str(root),
            "input-messages": ["코덱스 목표"],
            "last-assistant-message": "코덱스 요약",
        },
        ensure_ascii=False,
    )
    assert cli.main(["hook", "stop", "--agent", "codex", payload]) == 0
    assert capsys.readouterr().out == ""  # nobody reads Codex output: print nothing
    text = (root / handoff.NOTE).read_text(encoding="utf-8")
    assert "코덱스 목표" in text and "코덱스 요약" in text


def test_hook_codex_skip_when_unchanged(root):
    payload = json.dumps({"thread-id": "t1", "cwd": str(root), "input-messages": ["같은 목표"]})
    first = handoff.write_auto(root, "", json.loads(payload), save=True)
    assert first["written"]
    note = root / handoff.NOTE
    before = note.stat().st_mtime_ns
    second = handoff.write_auto(root, "", json.loads(payload), save=True)
    assert second["unchanged"] is True
    assert second["written"] is False
    assert note.stat().st_mtime_ns == before


def test_hook_stop_uses_the_payload_cwd_and_pulls_up_to_the_repo_root(root, capsys):
    payload = json.dumps({"thread-id": "t2", "cwd": str(root / "app"), "input-messages": ["서브디렉토리 목표"]})
    assert cli.main(["hook", "stop", "--agent", "codex", payload]) == 0
    capsys.readouterr()
    assert (root / handoff.NOTE).exists()
    assert not (root / "app" / "docs" / "HANDOFF.md").exists()


def test_hook_claude_stop_uses_transcript_path_from_stdin(root, monkeypatch, capsys):
    log = _log(root, [{"type": "user", "message": {"role": "user", "content": "stdin 목표"}}])
    payload = json.dumps({"session_id": "s-1", "cwd": str(root), "transcript_path": log})
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    assert cli.main(["hook", "stop"]) == 0
    assert capsys.readouterr().out == ""
    assert "stdin 목표" in (root / handoff.NOTE).read_text(encoding="utf-8")


def test_hook_never_fails_on_garbage(root):
    assert cli.main(["hook", "stop", "--agent", "codex", "--root", str(root), "{not json"]) == 0
    assert cli.main(["hook", "stop", "--agent", "codex", "--root", str(root)]) == 0
    assert cli.main(["hook", "session-start", "--agent", "antigravity", "--root", str(root)]) == 0


def test_hook_session_start_records_the_conversation_for_usage(root, monkeypatch, capsys):
    handoff.write_note(root, "## 다음 한 수\n무엇\n")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": "s-hook", "cwd": str(root)})))
    assert cli.main(["hook", "session-start"]) == 0
    capsys.readouterr()
    from ctxmap import usage

    assert usage.read_session(root) == {**usage.read_session(root), "id": "s-hook", "agent": "claude"}


# --------------------------------------------------------------------------- #
# hook stop: one line when the context is already past CTXMAP_CONTEXT_WARN
# --------------------------------------------------------------------------- #
def _request(total, side=False):
    """One assistant line of a Claude Code transcript: the three context columns."""
    return {
        "type": "assistant",
        "isSidechain": side,
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": "골격부터 만들었습니다."}],
            "usage": {
                "input_tokens": 2_000,
                "cache_creation_input_tokens": 3_000,
                "cache_read_input_tokens": total - 5_000,
                "output_tokens": 900,
            },
        },
    }


def _claude_stop(root, monkeypatch, capsys, log, event="Stop"):
    payload = {"session_id": "s-ctx", "cwd": str(root), "transcript_path": log, "hook_event_name": event}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    code = cli.main(["hook", "stop"])
    return code, capsys.readouterr().out


def test_hook_stop_is_silent_under_the_context_limit(root, monkeypatch, capsys):
    log = _log(root, [{"type": "user", "message": {"role": "user", "content": "목표"}}, _request(120_000)])
    code, out = _claude_stop(root, monkeypatch, capsys, log)
    assert code == 0
    assert out == ""
    assert (root / handoff.NOTE).exists()  # the note is still written


def test_hook_stop_says_one_line_past_the_context_limit(root, monkeypatch, capsys):
    log = _log(root, [{"type": "user", "message": {"role": "user", "content": "목표"}}, _request(164_200)])
    code, out = _claude_stop(root, monkeypatch, capsys, log)
    assert code == 0
    assert out.count("\n") == 1  # one line, and it is the whole of stdout
    data = json.loads(out)
    assert data["continue"] is True and data["suppressOutput"] is False
    assert set(data) == {"continue", "suppressOutput", "systemMessage"}  # a warning, never a decision
    line = data["systemMessage"]
    assert "164k" in line and ">150k" in line
    assert "/clear" in line and handoff.NOTE in line


def test_hook_stop_ignores_a_subagents_tokens(root, monkeypatch, capsys):
    main_under = _log(
        root,
        [_request(120_000), _request(400_000, side=True)],  # newest is a subagent's
        name="under.jsonl",
    )
    code, out = _claude_stop(root, monkeypatch, capsys, main_under)
    assert code == 0 and out == ""

    main_over = _log(
        root,
        [_request(160_000), _request(20_000, side=True)],
        name="over.jsonl",
    )
    code, out = _claude_stop(root, monkeypatch, capsys, main_over)
    assert code == 0 and "160k" in json.loads(out)["systemMessage"]


def test_hook_stop_under_precompact_says_nothing(root, monkeypatch, capsys):
    log = _log(root, [_request(400_000)])
    code, out = _claude_stop(root, monkeypatch, capsys, log, event="PreCompact")
    assert code == 0
    assert out == ""
    assert (root / handoff.NOTE).exists()


def test_hook_stop_context_warn_zero_turns_the_line_off(root, monkeypatch, capsys):
    monkeypatch.setenv("CTXMAP_CONTEXT_WARN", "0")
    log = _log(root, [_request(400_000)])
    code, out = _claude_stop(root, monkeypatch, capsys, log)
    assert code == 0 and out == ""


def test_hook_stop_context_warn_moves_the_limit(root, monkeypatch, capsys):
    monkeypatch.setenv("CTXMAP_CONTEXT_WARN", "200000")
    under = _log(root, [_request(164_200)], name="under.jsonl")
    assert _claude_stop(root, monkeypatch, capsys, under) == (0, "")

    over = _log(root, [_request(210_000)], name="over.jsonl")
    code, out = _claude_stop(root, monkeypatch, capsys, over)
    assert code == 0
    message = json.loads(out)["systemMessage"]
    assert "210k" in message and ">200k" in message


def test_hook_stop_survives_a_broken_or_missing_transcript(root, monkeypatch, capsys):
    broken = _log(
        root,
        [
            "not json at all",
            '{"type":"assistant","message":',
            '{"type":"assistant","isSidechain":false,"message":{"role":"user"}}',
            '{"type":"assistant","message":{"role":"assistant","usage":{}}}',
        ],
        name="broken.jsonl",
    )
    assert _claude_stop(root, monkeypatch, capsys, broken) == (0, "")
    assert _claude_stop(root, monkeypatch, capsys, str(root / "nope.jsonl")) == (0, "")


def test_hook_stop_context_line_is_claude_only(root, monkeypatch, capsys):
    log = _log(root, [_request(400_000)])
    payload = {
        "conversationId": "conv-ctx",
        "cwd": str(root),
        "transcriptPath": log,
        "hookEventName": "Stop",
        "fullyIdle": True,
    }
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    assert cli.main(["hook", "stop", "--agent", "antigravity"]) == 0
    assert capsys.readouterr().out.strip() == "{}"  # Antigravity's Stop has no such field

    payload = json.dumps({"thread-id": "t-ctx", "cwd": str(root), "input-messages": ["코덱스 목표"]})
    assert cli.main(["hook", "stop", "--agent", "codex", payload]) == 0
    assert capsys.readouterr().out == ""  # Codex reads no stdout at all


def test_latest_context_reads_the_newest_main_chain_request():
    from ctxmap import usage

    lines = [
        json.dumps(_request(10_000)),
        "garbage",
        json.dumps(_request(90_000, side=True)),
        "",
    ]
    assert usage.latest_context(lines) == 10_000
    assert usage.latest_context([]) == 0
    assert usage.latest_context(["garbage"]) == 0
