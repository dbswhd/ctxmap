"""MCP stdio server and call-graph noise filtering."""
import json
import subprocess

from conftest import write

from ctxmap import handoff, mcp_server, query, render, store


def test_mcp_initialize_and_tools_list():
    init = mcp_server._handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init["result"]["protocolVersion"]
    assert "tools" in init["result"]["capabilities"]
    assert "ctxmap_focus" in init["result"]["instructions"]
    listed = mcp_server._handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    names = {t["name"] for t in listed["result"]["tools"]}
    assert names == {"ctxmap_map", "ctxmap_focus", "ctxmap_find", "handoff_read", "handoff_write"}
    assert mcp_server._handle({"jsonrpc": "2.0", "id": 3, "method": "nope"})["error"]["code"] == -32601


def test_mcp_initialize_carries_instructions():
    """`instructions` is what an agent reads before picking a tool: name the tools and what they replace."""
    init = mcp_server._handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    text = init["result"]["instructions"]
    assert "Use Read first for a single config or document." in text
    preview = text[:300]
    for cue in ("local policy", "ctxmap_focus", "callers", "tests", ".swift", "rg", "Read", "`root`",
                "ctxmap read", "ctxmap inspect", "unavailable", "incomplete"):
        assert cue in preview
    for tool in ("ctxmap_map", "ctxmap_focus", "ctxmap_find", "handoff_read", "handoff_write"):
        assert tool in text
    assert "grep" in text and "sed" in text  # says what to reach for instead
    assert "rg" in text and "re-read" in text  # and where ctxmap itself stays out of the way
    assert "beyond the header" in text and "--exit-code" in text
    assert len(text) <= 820, "it ships on every initialize - keep it to a few sentences"


def test_mcp_tools_call_returns_text(indexed):
    repo, conn, check = indexed
    conn.close()
    res = mcp_server._handle({
        "jsonrpc": "2.0", "id": 4, "method": "tools/call",
        "params": {"name": "ctxmap_focus", "arguments": {"target": "parse", "root": str(repo), "budget": 600, "detail": True}},
    })
    text = res["result"]["content"][0]["text"]
    assert "def parse" in text
    assert res["result"]["isError"] is False


def test_stdio_uses_configured_root_and_refreshes_source(repo, tmp_path, monkeypatch, capsys):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    write(elsewhere, "other.py", "def other():\n    return 'override'\n")
    monkeypatch.chdir(elsewhere)

    def request(number, target, root=None):
        arguments = {"target": target, "detail": True}
        if root is not None:
            arguments["root"] = str(root)
        return json.dumps({"method": "tools/call", "id": number,
                           "params": {"name": "ctxmap_focus", "arguments": arguments}})

    def stdin():
        yield request(1, "parse")
        assert not (elsewhere / ".cache" / "ctxmap").exists()
        write(repo, "app/core.py", "def parse(text):\n    return 'updated_value'\n")
        yield request(2, "parse")
        yield request(3, "other", elsewhere)

    monkeypatch.setattr(mcp_server.sys, "stdin", stdin())
    assert mcp_server.serve(str(repo)) == 0
    first, second, third = (json.loads(line)["result"]["content"][0]["text"]
                            for line in capsys.readouterr().out.splitlines())
    assert "return normalize(text)" in first
    assert "return 'updated_value'" in second
    assert "return 'override'" in third


def test_focus_method_only_lists_callers_of_its_owner(indexed):
    repo, conn, _ = indexed
    write(repo, "app/queues.py", """class QueueA:
    def run(self):
        return 1

    def start_a(self):
        return self.run()


class QueueB:
    def run(self):
        return 2

    def start_b(self):
        return self.run()
""")
    payload = query.focus_payload(repo, conn, "QueueA.run", store.update(repo, conn))
    callers = dict(payload["sections"])["callers"]
    assert "QueueA.start_a" in callers
    assert "QueueB.start_b" not in callers


def test_mcp_find_tool_returns_symbol_pack(indexed):
    repo, conn, check = indexed
    conn.close()
    res = mcp_server._handle({
        "jsonrpc": "2.0", "id": 5, "method": "tools/call",
        "params": {
            "name": "ctxmap_find",
            "arguments": {"pattern": "normalize", "root": str(repo), "budget": 900, "detail": True},
        },
    })
    text = res["result"]["content"][0]["text"]
    assert "# ctxmap find" in text
    assert "def normalize" in text
    assert res["result"]["isError"] is False


# --------------------------------------------------------------------------- #
# handoff_read / handoff_write: the note, from inside an MCP client
# --------------------------------------------------------------------------- #
def test_mcp_handoff_read_without_a_note_is_one_line(repo):
    res = mcp_server._call("handoff_read", {"root": str(repo)})
    text = res["content"][0]["text"]
    assert res["isError"] is False
    assert text.startswith("ctxmap handoff: no docs/HANDOFF.md")
    assert "\n" not in text


def test_mcp_handoff_write_then_read_reports_drift(repo):
    wrote = mcp_server._call("handoff_write", {
        "root": str(repo),
        "goal": "MCP handoff 툴 두 개",
        "next_step": "app/core.py에 summarize 추가",
        "files": ["app/core.py"],
        "decided": "노트는 docs/HANDOFF.md에 둔다",
    })
    assert wrote["isError"] is False
    assert "wrote docs/HANDOFF.md" in wrote["content"][0]["text"]
    note = (repo / "docs" / "HANDOFF.md").read_text(encoding="utf-8")
    assert "## 목표" in note and "## 정한 것" in note and "app/core.py" in note

    fresh = mcp_server._call("handoff_read", {"root": str(repo)})["content"][0]["text"]
    assert "nothing changed" in fresh
    assert 'next step "app/core.py에 summarize 추가"' in fresh

    write(repo, "app/core.py", "def parse(text):\n    return text.strip().lower()\n")
    stale = mcp_server._call("handoff_read", {"root": str(repo)})["content"][0]["text"]
    assert "[stale] 1 changed since" in stale
    assert "app/core.py" in stale


def test_mcp_handoff_write_keeps_the_sections_it_was_not_given(repo):
    mcp_server._call("handoff_write", {
        "root": str(repo), "goal": "목표 하나", "next_step": "다음 한 수 하나", "forbid": "main에 직접 커밋",
    })
    mcp_server._call("handoff_write", {
        "root": str(repo), "decided": "둘째 결정", "goal": "", "next_step": "", "files": [],
    })
    sections = handoff.parse_note((repo / "docs" / "HANDOFF.md").read_text(encoding="utf-8"))["sections"]
    assert sections["goal"] == "목표 하나"
    assert sections["next"] == "다음 한 수 하나"
    assert sections["never"] == "main에 직접 커밋"
    assert sections["decided"] == "둘째 결정"


def test_mcp_handoff_write_fills_the_file_list_from_git_when_omitted(repo):
    write(repo, "app/new.py", "def added():\n    return 1\n")
    res = mcp_server._call("handoff_write", {"root": str(repo), "goal": "새 파일"})
    assert res["isError"] is False
    note = (repo / "docs" / "HANDOFF.md").read_text(encoding="utf-8")
    assert "app/new.py" in note
    assert "docs/HANDOFF.md" not in note  # the note never lists itself as work


def test_mcp_handoff_write_outside_git_still_writes(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    res = mcp_server._call("handoff_write", {"root": str(plain), "goal": "git 없이"})
    assert res["isError"] is False
    assert "no git" in res["content"][0]["text"]
    assert (plain / "docs" / "HANDOFF.md").exists()


def test_cursor_execute_calls_are_not_call_edges(repo_ctx):
    repo, conn, check = repo_ctx
    rows = conn.execute(
        "SELECT s.file, e.line FROM edges e JOIN symbols s ON s.id=e.src_id"
        " WHERE e.kind='calls' AND e.dst_name='execute'"
    ).fetchall()
    assert rows, "real call to execute() should be recorded"
    from_service = [r for r in rows if r[0] == "app/service.py"]
    assert len(from_service) == 1, "only the bare execute() call counts; conn.execute(...) is dropped"


def test_callers_are_filtered_by_import_relatedness(repo_ctx):
    repo, conn, _ = repo_ctx
    payload = query.focus_payload(repo, conn, "execute", store.update(repo, conn))
    text = render.fit(payload, 2000)["text"]
    assert "## Callers" in text
    assert "run_query" in text           # imports app.db -> real caller
    assert "name-only matches hidden" in text  # the unrelated caller is reported, not shown


def test_focus_tiny_budget_still_keeps_source(repo_ctx):
    repo, conn, _ = repo_ctx
    res = render.fit(query.focus_payload(repo, conn, "execute", store.update(repo, conn)), 60)
    assert "def execute" in res["text"]
    assert res["tokens"] <= 90


def test_hidden_candidates_are_opt_in_and_separate(repo_ctx, capsys):
    from ctxmap import cli

    root, _, _ = repo_ctx
    args = ["focus", "execute", "--root", str(root)]
    cli.main(args)
    assert "other  app/unrelated.py:" not in capsys.readouterr().out
    cli.main(args + ["--show-hidden"])
    expanded = capsys.readouterr().out
    result = mcp_server._handle({
        "jsonrpc": "2.0", "id": 8, "method": "tools/call",
        "params": {"name": "ctxmap_focus", "arguments": {
            "target": "execute", "root": str(root), "show_hidden": True}},
    })
    for text in (expanded, result["result"]["content"][0]["text"]):
        callers, candidates = text.split("## Name-only candidates")
        assert "run_query" in callers and "other  app/unrelated.py" not in callers
        assert "unverified" in candidates and "other  app/unrelated.py:" in candidates


def test_relations_mcp_uses_one_session_and_refreshes_callers(repo, monkeypatch, capsys):
    sessions = []
    update = store.update

    def observe(*args, **kwargs):
        sessions.append(kwargs["session"])
        return update(*args, **kwargs)

    def requests():
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "ctxmap_focus", "arguments": {"target": "parse", "relations": True}}}
        yield json.dumps(msg)
        write(repo, "app/new.py", "from .core import parse\ndef new_caller(): return parse('x')\n")
        yield json.dumps(msg)

    monkeypatch.setattr(store, "update", observe)
    monkeypatch.setattr("sys.stdin", requests())
    assert mcp_server.serve(str(repo)) == 0
    before, after = [json.loads(line)["result"]["content"][0]["text"]
                     for line in capsys.readouterr().out.splitlines()]
    assert "new_caller" not in before and "new_caller" in after
    assert "## Source" not in after and render.count_tokens(after) <= 256
    assert len(sessions) == 2 and sessions[0] is sessions[1] and sessions[0] is not None
