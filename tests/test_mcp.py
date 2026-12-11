"""MCP stdio server and call-graph noise filtering."""
import json
import subprocess

from conftest import write

from ctxmap import mcp_server, query, render, store


def test_mcp_initialize_and_tools_list():
    init = mcp_server._handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init["result"]["protocolVersion"]
    assert "tools" in init["result"]["capabilities"]
    assert "ctxmap_focus" in init["result"]["instructions"]
    listed = mcp_server._handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    names = {t["name"] for t in listed["result"]["tools"]}
    assert names == {"ctxmap_map", "ctxmap_focus", "ctxmap_find"}
    assert mcp_server._handle({"jsonrpc": "2.0", "id": 3, "method": "nope"})["error"]["code"] == -32601


def test_mcp_initialize_carries_instructions():
    """`instructions` is what an agent reads before picking a tool: name the tools and what they replace."""
    init = mcp_server._handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    text = init["result"]["instructions"]
    assert "Use Read first for a single config or document." in text
    assert isinstance(text, str) and text.strip()
    for tool in ("ctxmap_map", "ctxmap_focus", "ctxmap_find"):
        assert tool in text
    assert "grep" in text and "sed" in text  # says what to reach for instead
    assert "rg" in text and "re-read" in text  # and where ctxmap itself stays out of the way
    assert len(text) <= 700, "it ships on every initialize - keep it to a few sentences"


def test_mcp_tools_call_returns_text(indexed):
    repo, conn, check = indexed
    conn.close()
    res = mcp_server._handle({
        "jsonrpc": "2.0", "id": 4, "method": "tools/call",
        "params": {"name": "ctxmap_focus", "arguments": {"target": "parse", "root": str(repo), "budget": 600}},
    })
    text = res["result"]["content"][0]["text"]
    assert "def parse" in text
    assert res["result"]["isError"] is False


def test_mcp_find_tool_returns_symbol_pack(indexed):
    repo, conn, check = indexed
    conn.close()
    res = mcp_server._handle({
        "jsonrpc": "2.0", "id": 5, "method": "tools/call",
        "params": {
            "name": "ctxmap_find",
            "arguments": {"pattern": "normalize", "root": str(repo), "budget": 900},
        },
    })
    text = res["result"]["content"][0]["text"]
    assert "# ctxmap find" in text
    assert "def normalize" in text
    assert res["result"]["isError"] is False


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
