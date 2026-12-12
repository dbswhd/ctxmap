"""The handoff note: `docs/HANDOFF.md` written by a session, read by the next one.

What these tests pin down:

  * the note is a file, the baseline commit is recorded in `meta` *and* in the note,
    so deleting `.cache/ctxmap/` does not lose it;
  * `stale` counts committed and uncommitted changes, `gone`/`new` compare the note's
    own path list, and the note file itself never shows up as work in progress;
  * the direction check notices that the "next step" the note names is already there;
  * `--brief` stays inside a hook's budget (300 tokens, 12 lines);
  * `hook session-start` never fails, speaks each agent's dialect (plain text for
    Claude, JSON for Antigravity) and creates nothing in a folder without a note;
    `hook stop` is a no-op kept for configs an older ctxmap installed.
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
    shutil.rmtree(root / ".cache" / "ctxmap")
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
    again = handoff.write_note(root)  # writes the note again
    assert again["written"]
    check = handoff.payload(root)
    paths = [r["path"] for r in check["stale"] + check["new"] + check["gone"]]
    assert handoff.NOTE not in paths
    assert not [p for p in paths if p.startswith(".cache/ctxmap/")]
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



def test_hook_antigravity_session_start_without_a_note_injects_nothing(root, capsys):
    assert cli.main(["hook", "session-start", "--agent", "antigravity", "--root", str(root)]) == 0
    assert json.loads(capsys.readouterr().out) == {"injectSteps": []}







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


def test_hook_stop_is_a_no_op_for_old_configs(root, capsys):
    """Configs an older ctxmap installed still call `hook stop` every turn: it must
    succeed and write nothing until `hook install` takes the entry out."""
    payload = json.dumps({"thread-id": "t", "cwd": str(root), "input-messages": ["목표"]})
    assert cli.main(["hook", "stop", "--agent", "codex", payload]) == 0
    assert cli.main(["hook", "stop", "--agent", "claude", "--root", str(root)]) == 0
    assert capsys.readouterr().out == ""
    assert cli.main(["hook", "stop", "--agent", "antigravity", "--root", str(root)]) == 0
    assert capsys.readouterr().out.strip() == "{}"  # Antigravity wants JSON on Stop
    assert not (root / handoff.NOTE).exists()
    assert not (root / ".cache" / "ctxmap").exists()


def test_hook_session_start_creates_nothing_where_there_is_no_note(root, tmp_path, monkeypatch, capsys):
    """The hook runs in every folder an agent opens, home directory included."""
    plain = tmp_path / "plain"
    plain.mkdir()
    for where in (root, plain):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": "s", "cwd": str(where)})))
        assert cli.main(["hook", "session-start"]) == 0
        assert capsys.readouterr().out == ""
        assert not (where / "docs").exists()
        assert not (where / ".cache" / "ctxmap").exists()


def test_hook_session_start_pulls_a_subdirectory_up_to_the_repo_root(root, monkeypatch, capsys):
    handoff.write_note(root, "## 다음 한 수\n무엇\n")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"cwd": str(root / "app")})))
    assert cli.main(["hook", "session-start"]) == 0
    assert capsys.readouterr().out.startswith("HANDOFF ")
