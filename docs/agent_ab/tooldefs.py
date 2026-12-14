"""What Claude Code and Codex put in a model request for ctxmap, without calling a model.

    python tooldefs.py            # needs tiktoken and the `claude` and `codex` CLIs

Each client runs with a throwaway config directory against a server on 127.0.0.1 that
records the request body and answers 400. No credentials of yours are read or sent.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import tiktoken

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from ctxmap import mcp_server  # noqa: E402

ENC = tiktoken.get_encoding("cl100k_base")
BODIES = []


class Record(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("content-length", 0)))
        try:
            BODIES.append(json.loads(body))
        except ValueError:
            pass  # compressed or not JSON: that client then reports no request
        self.send_response(400)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"error":{"type":"invalid_request_error","message":"recorded"}}')

    do_GET = lambda self: (self.send_response(404), self.end_headers())
    log_message = lambda self, *a: None


def size(value):
    return len(ENC.encode(json.dumps(value, ensure_ascii=False), disallowed_special=()))


def tools_of(body):
    """Claude sends `tools`; Codex sends them as an `additional_tools` input item."""
    items = body.get("input") if isinstance(body.get("input"), list) else []
    return body.get("tools", []) + [t for i in items if i.get("type") == "additional_tools" for t in i["tools"]]


def report(client, label):
    body = next((b for b in BODIES if tools_of(b)), None)
    if body is None:
        return {"client": client, "case": label, "captured": False}
    loaded = []
    for tool in tools_of(body):
        for inner in tool.get("tools", [tool]):  # Codex nests MCP tools in a namespace
            if "ctxmap" in f"{tool.get('name')} {inner.get('name')}" and not inner.get("defer_loading"):
                loaded.append(inner)
    return {"client": client, "case": label, "captured": True,
            "ctxmap_definitions_loaded": len(loaded), "ctxmap_definition_tokens": size(loaded) if loaded else 0,
            "server_named_without_definitions": not loaded and "ctxmap" in json.dumps(body, ensure_ascii=False)}


def run(cmd, env, cwd):
    BODIES.clear()
    try:
        subprocess.run(cmd, env=env, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, timeout=90)
    except subprocess.TimeoutExpired:
        pass


def main():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Record)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}"
    mcp = {"command": sys.executable, "args": ["-m", "ctxmap", "serve"],
           "env": {"PYTHONPATH": str(REPO), "CTXMAP_NO_LOG": "1"}}
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        base = {"PATH": os.environ["PATH"], "HOME": tmp, "TMPDIR": tmp}
        for label, extra in (("default", {}), ("ENABLE_TOOL_SEARCH=false", {"ENABLE_TOOL_SEARCH": "false"})):
            env = base | extra | {"CLAUDE_CONFIG_DIR": f"{tmp}/claude", "ANTHROPIC_BASE_URL": url,
                                  "ANTHROPIC_API_KEY": "dummy", "CLAUDE_CODE_MAX_RETRIES": "0",
                                  "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
            run(["claude", "-p", "hi", "--model", "claude-sonnet-5-5", "--setting-sources", "",
                 "--strict-mcp-config", "--mcp-config", json.dumps({"mcpServers": {"ctxmap": mcp}}),
                 "--no-session-persistence", "--max-turns", "1"], env, tmp)
            rows.append(report("claude", label))
        home = Path(tmp) / "codex"
        home.mkdir()
        cache = Path.home() / ".codex/models_cache.json"  # public model capabilities, no account data
        if cache.exists():
            shutil.copy(cache, home)
        model = "gpt-6.2-sol"
        (home / "config.toml").write_text(
            f'model = "{model}"\nmodel_provider = "mock"\n'
            f'[model_providers.mock]\nname = "mock"\nbase_url = "{url}/v1"\nwire_api = "responses"\n'
            'env_key = "MOCK_KEY"\nrequest_max_retries = 0\nstream_max_retries = 0\n'
            f'[mcp_servers.ctxmap]\ncommand = {json.dumps(mcp["command"])}\nargs = {json.dumps(mcp["args"])}\n'
            f'[mcp_servers.ctxmap.env]\nPYTHONPATH = {json.dumps(str(REPO))}\nCTXMAP_NO_LOG = "1"\n')
        run(["codex", "exec", "--skip-git-repo-check", "hi"],
            base | {"CODEX_HOME": str(home), "MOCK_KEY": "dummy"}, tmp)
        rows.append(report("codex", model))
    server.shutdown()
    versions = {c: subprocess.run([c, "--version"], capture_output=True, text=True).stdout.strip()
                for c in ("claude", "codex")}
    listed = mcp_server._handle({"id": 1, "method": "tools/list"})["result"]["tools"]
    assert len(listed) == 5  # deferral is the client's job; the server lists everything
    print(json.dumps({"versions": versions, "tokenizer": "tiktoken:cl100k_base",
                      "tools_list_tokens": size(listed), "instructions_tokens": size(mcp_server.INSTRUCTIONS),
                      "requests": rows}, indent=1))


if __name__ == "__main__":
    main()
