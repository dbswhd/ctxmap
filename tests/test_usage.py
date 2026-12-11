"""Usage records: `map`/`focus`/`find` append to `.ctxmap/usage.jsonl`; `stats` totals it.

The index is a cache that can be thrown away and rebuilt, so the log lives in its
own append-only file - these tests check it is written on every run (CLI and
MCP), survives a rebuilt index, and goes quiet under `CTXMAP_NO_LOG=1`.

The last block covers the other half of `--sessions`: Claude Code's own logs, which
say how large each request's context really was.  Fake `~/.claude/projects` trees
under `tmp_path` stand in for the real ones (an env var points at them).
"""
import json

import pytest

from conftest import write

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
    (repo / ".ctxmap" / "index.db").unlink()          # cache gone, log stays
    cli._map_text(str(repo), 1200)
    assert (repo / ".ctxmap" / "index.db").exists()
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
# `usage --sessions` also reads Claude Code's own logs
# --------------------------------------------------------------------------- #
def _request(ts, rid, input_tokens=0, cache_write=0, cache_read=0, output=100, side=False):
    return {
        "timestamp": ts,
        "requestId": rid,
        "isSidechain": side,
        "message": {
            "role": "assistant",
            "id": rid,
            "usage": {
                "input_tokens": input_tokens,
                "cache_creation_input_tokens": cache_write,
                "cache_read_input_tokens": cache_read,
                "output_tokens": output,
            },
        },
    }


def _claude_log(folder, name, rows):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(
        "\n".join(r if isinstance(r, str) else json.dumps(r) for r in rows) + "\n",
        encoding="utf-8",
    )
    return path


@pytest.fixture()
def claude(tmp_path, repo, monkeypatch):
    """The project folder Claude Code would keep for `repo`, plus a second project."""
    base = tmp_path / "projects"
    folder = base / usage.project_key(repo)
    _claude_log(folder, "s-1.jsonl", [
        _request("2026-12-10T09:00:00Z", "r1", 100, 10_000, 30_000),   # 40,100 -> ~50k
        _request("2026-12-10T09:00:01Z", "r1", 100, 10_000, 30_000),   # same request, written twice
        _request("2026-12-10T09:05:00Z", "r2", 400, 20_000, 80_000),   # 100,400 -> 50~150k
        _request("2026-12-10T09:09:00Z", "r3", 900, 40_000, 210_000),  # 250,900 -> 150~300k
        _request("2026-12-10T09:10:00Z", "sc1", 50, 1_000, 20_000, side=True),
        "{\"half a lin",                                              # a torn last line
    ])
    _claude_log(folder, "s-2.jsonl", [
        _request("2026-12-11T11:00:00Z", "q1", 200, 30_000, 500_000),  # 530,200 -> 300~600k
        _request("2026-12-11T11:30:00Z", "q2", 100, 5_000, 900_000),   # 905,100 -> 600k~
    ])
    _claude_log(base / "-somewhere-else", "other.jsonl", [
        _request("2026-11-01T08:00:00Z", "o1", 0, 5_000, 25_000),
    ])
    monkeypatch.setenv(usage.CLAUDE_ENV, str(base))
    return base


def test_claude_project_key_encodes_the_root():
    assert usage.project_key("/Users/me/proj") == "-Users-me-proj"


def test_claude_usage_buckets_dedupe_and_sidechains(claude, repo):
    report = usage.claude_usage(repo)
    assert report["available"] is True
    assert report["sessions"] == 2          # only this repo's project folder
    assert report["requests"] == 5          # r1 counted once, the subagent request kept apart
    assert report["duplicates"] == 1
    assert report["broken"] == 1
    assert report["sidechain_requests"] == 1
    assert report["sidechain_context"] == 21_050
    assert report["context"] == 40_100 + 100_400 + 250_900 + 530_200 + 905_100
    assert report["avg_context"] == round(report["context"] / 5)
    assert report["max_context"] == 905_100
    counts = {b["label"]: b["requests"] for b in report["buckets"]}
    assert counts == {"~50k": 1, "50~150k": 1, "150~300k": 1, "300~600k": 1, "600k~": 1}
    assert [b["label"] for b in report["buckets"]] == ["~50k", "50~150k", "150~300k", "300~600k", "600k~"]


def test_claude_usage_reports_the_150k_share(claude, repo):
    report = usage.claude_usage(repo)
    assert report["over"] == 3                       # 250k, 530k, 905k
    assert report["over_requests_pct"] == 60.0
    over_tokens = 250_900 + 530_200 + 905_100
    assert report["over_context_pct"] == round(over_tokens / report["context"] * 100, 1)
    bucket_tokens = sum(b["context"] for b in report["buckets"])
    assert bucket_tokens == report["context"]        # every main-chain token lands in one bucket


def test_claude_usage_scope_since_and_all_repos(claude, repo):
    assert usage.claude_usage(repo)["sessions"] == 2
    assert usage.claude_usage(repo, all_repos=True)["sessions"] == 3
    assert usage.claude_usage(repo, since="2026-12-11")["sessions"] == 1
    assert usage.claude_usage(repo, since="2026-12-20")["sessions"] == 0
    assert usage.claude_usage(repo, claude_dir_override=str(claude))["sessions"] == 2


def test_claude_usage_without_a_log_directory_is_zero_not_an_error(tmp_path, repo):
    report = usage.claude_usage(repo, claude_dir_override=str(tmp_path / "nothing"))
    assert report["available"] is False
    assert report["sessions"] == 0 and report["requests"] == 0
    assert [b["requests"] for b in report["buckets"]] == [] or not report["buckets"]


def test_claude_session_ignores_a_file_with_nothing_usable(tmp_path):
    path = tmp_path / "empty.jsonl"
    path.write_text("not json\n{}\n[1,2]\n", encoding="utf-8")
    assert usage.claude_session(path) is None


def test_claude_session_survives_a_line_of_the_wrong_shape(tmp_path):
    """A field someone else wrote as a string is 0 tokens, not a traceback."""
    path = tmp_path / "odd.jsonl"
    path.write_text(
        json.dumps({"timestamp": "2026-12-10T00:00:00Z", "requestId": "a",
                    "message": {"role": "assistant", "usage": {"cache_read_input_tokens": "lots"}}}) + "\n"
        + json.dumps({"timestamp": "2026-12-10T00:01:00Z", "requestId": "b",
                      "message": {"role": "assistant", "usage": {"input_tokens": "x", "output_tokens": 5}}}) + "\n",
        encoding="utf-8",
    )
    session = usage.claude_session(path)
    assert session["requests"] == 2
    assert session["contexts"] == [0, 0]
    assert session["output"] == 5


def test_usage_sessions_prints_the_claude_block(claude, indexed, capsys):
    repo, conn, _ = indexed
    conn.close()
    assert cli.main(["usage", "--root", str(repo), "--sessions"]) == 0
    out = capsys.readouterr().out
    assert "claude" in out
    assert "2 sessions" in out and "5 requests" in out
    assert "over 150k" in out and "60.0%" in out
    assert "600k~" in out
    assert "subagent" in out


def test_usage_without_sessions_leaves_claude_out(claude, indexed, capsys):
    repo, conn, _ = indexed
    conn.close()
    assert cli.main(["usage", "--root", str(repo)]) == 0
    assert "claude" not in capsys.readouterr().out


def test_usage_all_repos_lists_projects(claude, indexed, capsys):
    repo, conn, _ = indexed
    conn.close()
    assert cli.main(["usage", "--root", str(repo), "--sessions", "--all-repos"]) == 0
    out = capsys.readouterr().out
    assert "3 sessions" in out
    assert "projects" in out
    assert "-somewhere-else" in out


def test_usage_json_carries_the_claude_report(claude, indexed, capsys):
    repo, conn, _ = indexed
    conn.close()
    assert cli.main(["usage", "--root", str(repo), "--sessions", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["claude"]["sessions"] == 2
    assert payload["claude"]["over"] == 3
    assert len(payload["claude"]["buckets"]) == 5
    assert payload["claude"]["latest"]["start"] == "2026-12-11T11:00:00Z"  # newest session by start


def test_usage_says_so_when_the_claude_directory_is_missing(tmp_path, indexed, capsys, monkeypatch):
    repo, conn, _ = indexed
    conn.close()
    monkeypatch.setenv(usage.CLAUDE_ENV, str(tmp_path / "nope"))
    assert cli.main(["usage", "--root", str(repo), "--sessions"]) == 0
    out = capsys.readouterr().out
    assert "not found" in out
    assert "CTXMAP_CLAUDE_PROJECTS" in out


def test_usage_says_so_when_this_repo_has_no_sessions(claude, tmp_path, indexed, capsys):
    repo, conn, _ = indexed
    conn.close()
    other = tmp_path / "other-repo"
    other.mkdir()
    assert cli.main(["usage", "--root", str(other), "--sessions"]) == 0
    out = capsys.readouterr().out
    assert "0 sessions" in out and "--all-repos" in out
