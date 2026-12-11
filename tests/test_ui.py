"""`ctxmap ui`: read-only HTTP viewer over `.ctxmap/index.db`."""
import json
import re
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from conftest import write

from ctxmap import store, ui

PROJECT_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def server(indexed):
    repo, conn, _ = indexed
    conn.close()
    srv = ui.make_server(repo, "127.0.0.1", 0)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv, repo
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=5)


def get(srv, path):
    url = f"http://127.0.0.1:{srv.server_address[1]}{path}"
    with urllib.request.urlopen(url, timeout=10) as res:
        return res.status, res.headers.get("content-type", ""), res.read()


def get_json(srv, path):
    status, _, body = get(srv, path)
    return status, json.loads(body)


def test_repos_lists_the_indexed_root(server):
    srv, repo = server
    status, data = get_json(srv, "/api/repos")
    assert status == 200
    mine = next(r for r in data["repos"] if r["path"] == str(repo.resolve()))
    assert mine["available"] is True
    assert mine["symbols"] > 0 and mine["files"] > 0
    assert mine["mtime"]


def test_graph_returns_nodes_links_and_stats(server):
    srv, repo = server
    _, data = get_json(srv, f"/api/graph?repo={repo.name}")
    assert data["available"] is True
    assert data["repo"] == repo.name
    assert data["nodes"], "indexed repo should draw nodes"
    assert data["links"], "calls between app/core.py and app/other.py should draw lines"
    names = {n["name"] for n in data["nodes"]}
    assert {"parse", "normalize"} <= names
    assert data["stats"]["symbols"] > 0
    assert data["stats"]["nodes"] == len(data["nodes"])
    # 노드마다 인스펙터가 쓸 이웃 목록이 붙는다
    parse = next(n for n in data["nodes"] if n["name"] == "parse")
    assert [c["name"] for c in parse["callers"]] and "file" in parse["callers"][0]


def test_pack_is_what_the_agent_gets(server):
    """No target -> the `map` pack; a symbol -> its `focus` pack, with per-section tokens."""
    srv, repo = server
    _, m = get_json(srv, f"/api/pack?repo={repo.name}")
    assert m["available"] and m["cmd"] == "map" and m["budget"] == ui.MAP_BUDGET
    assert m["text"].startswith("# ctxmap map") and 0 < m["tokens"] <= m["budget"]
    assert "ui preview · read-only" in m["text"] and "incremental check" not in m["text"]

    _, f = get_json(srv, f"/api/pack?repo={repo.name}&target=parse")
    assert f["cmd"] == "focus" and f["budget"] == ui.FOCUS_BUDGET
    assert f["text"].startswith("# ctxmap focus · ") and "parse" in f["text"]
    assert f["sections"][0]["name"] == "source" and f["sections"][0]["kept"]
    assert all(s["tokens"] > 0 for s in f["sections"])
    assert f["resolved"]["file"].endswith(".py")

    _, missing = get_json(srv, "/api/pack?repo=no-such-repo")
    assert missing["available"] is False


def test_pack_drops_sections_past_the_budget(indexed, monkeypatch):
    repo, conn, _ = indexed
    monkeypatch.setattr(ui, "FOCUS_BUDGET", 60)
    f = ui.pack(repo, "parse")
    kept = [s["kept"] for s in f["sections"]]
    assert kept[0] and False in kept, "a tiny budget keeps the source and cuts the rest"
    assert kept == sorted(kept, reverse=True), "once a section is cut, everything below it is cut too"


def test_viewer_never_writes_to_the_index(server):
    srv, repo = server
    db = repo / ".ctxmap" / "index.db"
    git_index = repo / ".git" / "index"
    git_before = git_index.stat().st_mtime_ns if git_index.exists() else None
    before = (db.read_bytes(), db.stat().st_mtime_ns)
    get_json(srv, "/api/repos")
    get_json(srv, f"/api/graph?repo={repo.name}")
    get_json(srv, f"/api/pack?repo={repo.name}")  # map 팩은 git status를 부른다
    get_json(srv, f"/api/pack?repo={repo.name}&target=parse")
    after = (db.read_bytes(), db.stat().st_mtime_ns)
    assert after == before, "the index must be opened read-only"
    if git_before is not None:
        assert git_index.stat().st_mtime_ns == git_before, "git status must not refresh the git index"
    assert not (repo / ".ctxmap" / "index.db-wal").exists()
    assert not (repo / ".ctxmap" / "index.db-journal").exists()


def test_missing_repo_returns_an_empty_state(server):
    srv, _ = server
    status, data = get_json(srv, "/api/graph?repo=no-such-repo")
    assert status == 200
    assert data["available"] is False
    assert data["nodes"] == [] and data["links"] == []
    assert data["stats"]["nodes"] == 0


def test_root_without_index_returns_an_empty_state(tmp_path):
    root = tmp_path / "fresh"
    root.mkdir()
    (root / ".git").mkdir()  # a repo, but never mapped
    srv = ui.make_server(root, "127.0.0.1", 0)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        _, repos = get_json(srv, "/api/repos")
        assert [r["name"] for r in repos["repos"]] == ["fresh"]
        assert repos["repos"][0]["available"] is False
        status, data = get_json(srv, "/api/graph")
        assert status == 200
        assert data["available"] is False and data["reason"] == "missing"
        assert data["nodes"] == []
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)
    assert not (root / ".ctxmap").exists(), "a missing index must not be created"


def test_page_and_static_assets_load(server):
    srv, _ = server
    status, ctype, body = get(srv, "/")
    assert status == 200 and ctype.startswith("text/html")
    assert b'id="graph"' in body and b"/static/ctxmap.js" in body

    v = re.search(rb'/static/ctxmap\.js\?v=([0-9a-f]{10})"', body)  # 내용이 바뀌면 주소가 바뀌어 앞단 캐시를 건너뛴다
    assert v and f"/static/ctxmap.css?v={v.group(1).decode()}".encode() in body
    assert get(srv, f"/static/ctxmap.js?v={v.group(1).decode()}")[0] == 200
    status, ctype, js = get(srv, "/static/ctxmap.js")
    assert status == 200 and "javascript" in ctype
    assert b"/api/graph" in js and b"/api/pack" in js and b"/ctxmap/api" not in js

    status, ctype, css = get(srv, "/static/ctxmap.css")
    assert status == 200 and ctype.startswith("text/css")
    assert b"--blue" in css


def test_static_asset_paths_cannot_escape(server):
    srv, repo = server
    for path in ("/static/../ui.py", "/static/nope.js", "/static/ctxmap.txt"):
        with pytest.raises(urllib.error.HTTPError) as exc:
            get(srv, path)
        assert exc.value.code == 404


def test_ui_static_files_ship_with_the_package():
    assert (PROJECT_ROOT / "ctxmap" / "ui_static" / "ctxmap.js").is_file()
    assert (PROJECT_ROOT / "ctxmap" / "ui_static" / "ctxmap.css").is_file()
    conf = (PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'ctxmap = ["ui_static/*"]' in conf


def test_other_commands_do_not_import_the_viewer(repo):
    """`map`/`focus`/`find`/`serve` must not pay for http.server or the viewer."""
    code = (
        "import sys\n"
        "from ctxmap import cli\n"
        f"cli.main(['map', '--root', {json.dumps(str(repo))}, '--json'])\n"
        "print('UI_IMPORTED' if 'ctxmap.ui' in sys.modules else 'CLEAN')\n"
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=str(PROJECT_ROOT),
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip().endswith("CLEAN"), out.stdout[-500:]


# ---------- 그래프 정확성 ----------

def build_repo(root: Path, files: dict[str, str]) -> Path:
    """A committed repo with exactly the given files, indexed by ctxmap."""
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True, capture_output=True)
    for rel, text in files.items():
        write(root, rel, text)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-qm", "init"], check=True, capture_output=True)
    conn = store.connect(root)
    try:
        store.update(root, conn)
    finally:
        conn.close()
    return root


def node(data: dict, name: str, file: str | None = None) -> dict:
    return next(n for n in data["nodes"] if n["name"] == name and (file is None or n["file"] == file))


def test_edges_do_not_cross_language_families(tmp_path):
    """`get` in Python must not turn into `get` from a JS file (and the reverse)."""
    root = build_repo(tmp_path / "mixed", {
        "app/payload.py": "def load_value(payload):\n    return get(payload)\n",
        "app/helper.py": "def get(key):\n    return key\n",
        "app/missing.py": "def call_js_only(flag):\n    return render(flag)\n",
        "web/cache.js": "const cache = {};\n\nfunction get(key) {\n  return cache[key];\n}\n",
        "web/render.js": "function render(x) {\n  return x;\n}\n",
    })
    data = ui.graph(root)
    py_call = node(data, "load_value", "app/payload.py")
    assert [d["file"] for d in py_call["downstream"]] == ["app/helper.py"]
    # 같은 이름이 그 계열에 없으면 선을 긋지 않는다(모듈 엣지로 대신 잇지도 않는다)
    assert node(data, "call_js_only", "app/missing.py")["downstream"] == []
    js_call = node(data, "render", "web/render.js")
    assert js_call["callers"] == []  # Python의 render(flag)가 여기 붙으면 안 된다


def test_neighbour_lists_count_each_symbol_once(tmp_path):
    """The index has one `calls` edge per call site; the inspector lists the symbol once."""
    root = build_repo(tmp_path / "repeats", {
        "app/pairs.py": (
            "def target(x):\n    return x\n\n\n"
            "def caller(a, b, c):\n    target(a)\n    target(b)\n    target(c)\n"
        ),
    })
    data = ui.graph(root)
    callers = node(data, "target")["callers"]
    assert [(c["name"], c["file"]) for c in callers] == [("caller", "app/pairs.py")]
    assert node(data, "target")["caller_count"] == 1
    down = node(data, "caller")["downstream"]
    assert [(d["name"], d["file"]) for d in down] == [("target", "app/pairs.py")]
    assert node(data, "caller")["downstream_count"] == 1
    # 세 줄에서 불렀으니 엣지는 셋, 화면 목록은 하나
    caller_i = node(data, "caller")["id"]
    assert sum(1 for l in data["links"] if l["source"] == next(
        i for i, n in enumerate(data["nodes"]) if n["id"] == caller_i)) == 3


def test_viewer_drops_late_responses_after_a_repo_switch():
    """A slow `/api/graph` for repo A must not paint over repo B (fetch race)."""
    js = (ui.STATIC_DIR / "ctxmap.js").read_text(encoding="utf-8")
    load = js[js.index("async function load(name)"): js.index("function showEmpty")]
    guard = "if (state.repo !== name) return;"
    assert load.count(guard) == 2, "one guard after the await, one on the error path"
    assert load.index("await getJSON") < load.index(guard)
    assert load.index(guard) < load.index("state.data = data")
