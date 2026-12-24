"""Usage records: `map`/`focus`/`find` append to `.cache/ctxmap/usage.jsonl`; `stats` totals it.

The index is a cache that can be thrown away and rebuilt, so the log lives in its
own append-only file - these tests check it is written on every run (CLI and
MCP), survives a rebuilt index, and goes quiet under `CTXMAP_NO_LOG=1`.

The last block covers the other half of `--sessions`: Claude Code's own logs, which
say how large each request's context really was.  Fake `~/.claude/projects` trees
under `tmp_path` stand in for the real ones (an env var points at them).
"""
import io
import json
import subprocess
from types import SimpleNamespace



from ctxmap import cli, mcp_server, usage


def _records(repo) -> list[dict]:
    path = usage.log_path(repo)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _run_cli(repo) -> None:
    cli._map_text(str(repo), 1200)
    cli._focus_text(str(repo), "parse", 1800, 6, 6)
    cli._find_text(str(repo), "normalize", 1800, 3, 3, False, "python")


def test_every_command_appends_one_json_line(indexed):
    repo, conn, _ = indexed
    conn.close()
    _run_cli(repo)
    rows = _records(repo)
    assert [r["cmd"] for r in rows] == ["map", "focus", "find"]
    assert set(rows[0]) == {"ts", "cmd", "target", "tokens", "ms", "source"}
    assert rows[1]["target"] == "parse"
    assert rows[2]["target"] == "normalize"
    assert all(isinstance(r["tokens"], int) and r["tokens"] > 0 for r in rows)
    assert all(isinstance(r["ms"], int) and r["ms"] >= 0 for r in rows)
    assert {r["source"] for r in rows} == {"cli"}
    assert rows[0]["ts"][:2] == "20"  # ISO 8601 date-time, not a raw epoch


def test_mcp_calls_are_logged_with_source_mcp(indexed):
    repo, conn, _ = indexed
    conn.close()
    res = mcp_server._call("ctxmap_focus", {"target": "parse", "root": str(repo)})
    assert res["isError"] is False
    rows = _records(repo)
    assert len(rows) == 1
    assert rows[0]["cmd"] == "focus"
    assert rows[0]["source"] == "mcp"


def test_no_log_env_stops_writing(indexed, monkeypatch):
    repo, conn, _ = indexed
    conn.close()
    monkeypatch.setenv("CTXMAP_NO_LOG", "1")
    _run_cli(repo)
    assert not usage.log_path(repo).exists()


# --------------------------------------------------------------------------- #
# sessions: which agent conversation a run belongs to
# --------------------------------------------------------------------------- #
def test_session_from_payload_reads_each_agent_field():
    assert usage.session_from_payload("claude", {"session_id": "s-1"}) == "s-1"
    assert usage.session_from_payload("codex", {"thread-id": "t-1"}) == "t-1"
    assert usage.session_from_payload("codex", {"session_id": "s-2"}) == "s-2"
    assert usage.session_from_payload("antigravity", {"conversationId": "c-1"}) == "c-1"
    assert usage.session_from_payload("antigravity", {"session_id": "s-3"}) == "s-3"
    assert usage.session_from_payload("claude", {}) == ""
    assert usage.session_from_payload("claude", {"session_id": "  "}) == ""


def test_record_writes_session_and_agent_when_a_session_file_exists(indexed):
    repo, conn, _ = indexed
    conn.close()
    assert usage.note_session(repo, "codex", {"thread-id": "thread-7"}) == "thread-7"
    _run_cli(repo)
    rows = _records(repo)
    assert {r["session"] for r in rows} == {"thread-7"}
    assert {r["agent"] for r in rows} == {"codex"}


def test_record_keeps_the_session_when_a_payload_has_no_id(indexed):
    repo, conn, _ = indexed
    conn.close()
    usage.note_session(repo, "claude", {"session_id": "s-keep"})
    assert usage.note_session(repo, "claude", {}) == "s-keep"
    assert usage.read_session(repo)["agent"] == "claude"


def test_record_omits_session_without_a_session_file(indexed):
    repo, conn, _ = indexed
    conn.close()
    _run_cli(repo)
    assert set(_records(repo)[0]) == {"ts", "cmd", "target", "tokens", "ms", "source"}


def test_a_broken_session_file_does_not_break_logging(indexed):
    repo, conn, _ = indexed
    conn.close()
    usage.session_path(repo).parent.mkdir(parents=True, exist_ok=True)
    usage.session_path(repo).write_text("{not json", encoding="utf-8")
    _run_cli(repo)
    rows = _records(repo)
    assert len(rows) == 3
    assert all("session" not in r for r in rows)
    assert usage.read_session(repo) == {}


def test_usage_sums_tokens_per_session(indexed):
    repo, conn, _ = indexed
    conn.close()
    usage.note_session(repo, "claude", {"session_id": "s-a"})
    cli._map_text(str(repo), 1200)
    cli._focus_text(str(repo), "parse", 1800, 6, 6)
    usage.note_session(repo, "codex", {"thread-id": "t-b"})
    cli._find_text(str(repo), "normalize", 1800, 3, 3, False, "python")
    rows = _records(repo)
    report = usage.sessions(rows)
    assert report["count"] == 2
    by_id = {g["id"]: g for g in report["list"]}
    assert by_id["s-a"]["calls"] == 2
    assert by_id["s-a"]["agent"] == "claude"
    assert by_id["s-a"]["tokens"] == sum(r["tokens"] for r in rows if r.get("session") == "s-a")
    assert by_id["t-b"]["calls"] == 1
    assert by_id["t-b"]["first"] and by_id["t-b"]["first"] <= by_id["t-b"]["last"]
    assert {g["id"] for g in report["list"]} == {"s-a", "t-b"}
    assert usage.sessions(rows, only="s-a")["calls"] == 2


def test_no_log_only_accepts_off_values_that_mean_off(indexed, monkeypatch):
    repo, conn, _ = indexed
    conn.close()
    monkeypatch.setenv("CTXMAP_NO_LOG", "0")
    cli._map_text(str(repo), 1200)
    assert len(_records(repo)) == 1


def test_records_survive_a_rebuilt_index(indexed):
    repo, conn, _ = indexed
    conn.close()
    cli._map_text(str(repo), 1200)
    (repo / ".cache" / "ctxmap" / "index.db").unlink()          # cache gone, log stays
    cli._map_text(str(repo), 1200)
    assert (repo / ".cache" / "ctxmap" / "index.db").exists()
    assert [r["cmd"] for r in _records(repo)] == ["map", "map"]


def test_stats_reports_counts_and_mean_cost(indexed, capsys):
    repo, conn, _ = indexed
    conn.close()
    cli._map_text(str(repo), 1200)
    cli._map_text(str(repo), 1200)
    cli._find_text(str(repo), "normalize", 1800, 3, 3, False, "python")
    assert cli.main(["stats", "--root", str(repo)]) == 0
    out = capsys.readouterr().out
    assert "usage" in out
    assert "3 calls" in out
    assert "map" in out and "2 runs" in out
    assert "1 run " in out or "1 run\n" in out
    assert "avg" in out and "tok" in out and "ms" in out


def test_stats_says_zero_before_any_record(indexed, capsys):
    repo, conn, _ = indexed
    conn.close()
    assert cli.main(["stats", "--root", str(repo)]) == 0
    out = capsys.readouterr().out
    assert "0 calls" in out
    assert "map" in out  # the per-command lines are still shown, at 0


def test_malformed_lines_are_skipped(indexed):
    repo, conn, _ = indexed
    conn.close()
    path = usage.log_path(repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '{"ts": "2026-12-11T10:00:00+09:00", "cmd": "map", "target": "", "tokens": 600, "ms": 90, "source": "cli"}\n'
        "not json at all\n"
        '{"cmd": "find", "target": "x", "tokens": 100}\n',
        encoding="utf-8",
    )
    s = usage.summary(usage.read(repo))
    assert s["runs"] == 2
    assert s["by_cmd"]["map"]["tokens"] == 600
    assert s["by_cmd"]["focus"]["runs"] == 0
    assert s["sources"] == {"cli": 2}   # a missing `source` counts as the CLI


def test_record_survives_an_unwritable_log(indexed, monkeypatch):
    repo, conn, _ = indexed
    conn.close()

    def boom(*_a, **_k):
        raise OSError("read-only file system")

    monkeypatch.setattr(usage.Path, "mkdir", boom)
    assert usage.record(repo, "map", tokens=10, ms=5) is False   # never raises


# --------------------------------------------------------------------------- #
# read / inspect: logged in the repository around the working directory
# --------------------------------------------------------------------------- #
def _git_repo(path):
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    (path / "a.py").write_text("def run():\n    return 1\n" + "# padding\n" * 3000, encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "a.py"], check=True)
    return path


def test_read_and_inspect_are_logged_without_query_or_content(tmp_path, monkeypatch, capsys):
    repo = _git_repo(tmp_path)
    (repo / "sub").mkdir()
    monkeypatch.chdir(repo / "sub")
    assert cli.main(["read", "../a.py", "--query", "secretword"]) == 0
    assert cli.main(["read", "../a.py", "--lines", "1:2"]) == 0
    assert cli.main(["inspect", "../a.py", "--exit-code", "3"]) == 3
    monkeypatch.setattr("sys.stdin", SimpleNamespace(buffer=io.BytesIO(b"secretword\n")))
    assert cli.main(["inspect"]) == 0
    rows = _records(repo)
    assert [(r["cmd"], r["target"]) for r in rows] == [
        ("read", "../a.py"), ("read", "../a.py"), ("inspect", "../a.py"), ("inspect", "-")]
    assert all(r["tokens"] > 0 and r["source"] == "cli" for r in rows)
    assert "secretword" not in usage.log_path(repo).read_text(encoding="utf-8")
    status = subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True)
    assert status.stdout == "A  a.py\n"
    capsys.readouterr()
    assert cli.main(["usage", "--root", str(repo)]) == 0
    out = " ".join(capsys.readouterr().out.split())
    assert "read 2 runs" in out and "inspect 2 runs" in out


def test_read_logs_nothing_when_disabled_outside_git_or_on_error(tmp_path, monkeypatch, capsys):
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "a.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.chdir(plain)
    assert cli.main(["read", "a.py"]) == 0
    assert not (plain / ".cache").exists()
    repo = tmp_path / "repo"
    monkeypatch.chdir(_git_repo(repo))
    assert cli.main(["read", "missing.py"]) == 2
    monkeypatch.setenv("CTXMAP_NO_LOG", "1")
    assert cli.main(["read", "a.py"]) == 0
    assert not (repo / ".cache").exists()


def test_failed_logging_keeps_output_and_status(tmp_path, monkeypatch, capsysbinary):
    repo = _git_repo(tmp_path)
    monkeypatch.chdir(repo)
    (repo / ".cache").write_text("in the way", encoding="utf-8")
    assert cli.main(["read", "a.py", "--lines", "1:1"]) == 0
    assert cli.main(["inspect", "a.py", "--exit-code", "7"]) == 7
    captured = capsysbinary.readouterr()
    assert captured.out.startswith(b"def run():\ninspect ") and captured.err == b""


def test_read_never_moves_an_older_index_folder(tmp_path, monkeypatch, capsys):
    repo = _git_repo(tmp_path)
    (repo / ".ctxmap").mkdir()
    (repo / ".ctxmap" / "file").write_text("kept\n", encoding="utf-8")
    monkeypatch.chdir(repo)
    assert cli.main(["read", ".ctxmap/file"]) == 0
    assert (repo / ".ctxmap" / "file").exists() and not (repo / ".cache").exists()


def test_unexpected_logging_errors_and_invalid_git_files_are_harmless(tmp_path, monkeypatch, capsys):
    repo = _git_repo(tmp_path / "repo")
    monkeypatch.chdir(repo)
    assert usage.write_session(repo, "s")
    usage.session_path(repo).write_text("[" * 100000 + "]" * 100000, encoding="utf-8")
    assert cli.main(["inspect", "a.py", "--exit-code", "43"]) == 43
    assert capsys.readouterr().err == ""
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / ".git").touch()
    (broken / "a.txt").write_text("hi\n", encoding="utf-8")
    monkeypatch.chdir(broken)
    assert cli.main(["inspect", "a.txt"]) == 0
    assert not (broken / ".cache").exists()


def test_usage_from_a_subdirectory_includes_the_repository_log(tmp_path, monkeypatch, capsys):
    repo = _git_repo(tmp_path)
    (repo / "sub").mkdir()
    monkeypatch.chdir(repo / "sub")
    assert cli.main(["read", "../a.py"]) == 0
    usage.record(".", "focus", target="run", tokens=5)
    capsys.readouterr()
    assert cli.main(["usage", "--json"]) == 0
    by_cmd = json.loads(capsys.readouterr().out)["usage"]["by_cmd"]
    assert by_cmd["read"]["runs"] == by_cmd["focus"]["runs"] == 1
    assert usage.write_session(repo, "s-top")
    assert cli.main(["read", "../a.py"]) == 0
    capsys.readouterr()
    assert cli.main(["usage", "--json", "--current"]) == 0
    assert json.loads(capsys.readouterr().out)["sessions"]["calls"] == 1
    # A stale session file in the subfolder does not hide the repository's session.
    assert usage.write_session(repo / "sub", "s-stale")
    assert cli.main(["usage", "--json", "--current"]) == 0
    assert json.loads(capsys.readouterr().out)["sessions"]["calls"] == 1
    assert cli.main(["stats"]) == 0
    assert "read 2 runs" in " ".join(capsys.readouterr().out.split())
    # An explicit root reports only that folder, however it is spelled.
    for root in (".", "./", str(repo / "sub")):
        assert cli.main(["usage", "--json", "--root", root]) == 0
        assert json.loads(capsys.readouterr().out)["usage"]["by_cmd"]["read"]["runs"] == 0
        assert cli.main(["stats", "--root", root]) == 0
        assert "read 0 inspect 0" in " ".join(capsys.readouterr().out.split())


def test_repository_name_ending_in_a_space_keeps_its_own_log(tmp_path, monkeypatch, capsys):
    repo = _git_repo(tmp_path / "space ")
    monkeypatch.chdir(repo)
    assert cli.main(["read", "a.py"]) == 0
    assert [r["cmd"] for r in _records(repo)] == ["read"]
    assert not (tmp_path / "space").exists()
