"""`ctxmap ui`: read-only HTTP viewer over `.cache/ctxmap/index.db`."""
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from contextlib import closing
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
    assert "usage" not in data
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
    assert all(s["text"] in f["text"] if s["kept"] else not s["text"] for s in f["sections"])


def test_pack_retry_budget_is_bounded(server, monkeypatch):
    srv, repo = server
    monkeypatch.setattr(ui, "FOCUS_BUDGET", 60)
    url = f"/api/pack?repo={repo.name}&target=parse"
    for value in ("bad", "-1", "20"):
        _, first = get_json(srv, url + "&budget=" + value)
        assert first["budget"] == 60 and first["retry_budget"] == 120
    _, retry = get_json(srv, url + "&budget=120")
    assert retry["budget"] == 120 and first["tokens"] < retry["tokens"] <= 120
    _, maximum = get_json(srv, url + "&budget=999999")
    assert maximum["budget"] == ui.MAX_PACK_BUDGET and maximum["retry_budget"] is None
    _, overview = get_json(srv, f"/api/pack?repo={repo.name}&budget=2400")
    assert overview["budget"] == 2400 and overview["minimap"] is None


def test_minimap_uses_resolved_source_and_rejects_symlinks(indexed, tmp_path, monkeypatch):
    repo, conn, _ = indexed
    path = repo / "with space.py"
    path.write_text("\n\ndef shape():\n\tvalue = 3\n\n\treturn value\n")
    store.update(repo, conn)
    result = ui.pack(repo, "shape")
    assert result["resolved"] == {"file": path.name, "line": 3}
    assert result["minimap"] == {"start": 3, "end": 6, "included": [[3, 6]],
                                 "rows": [[0, 12], [4, 9], [0, 0], [4, 12]]}
    monkeypatch.setattr(ui, "MAX_MINIMAP_ROWS", 2)
    assert ui.pack(repo, "shape")["minimap"]["rows"] == [[0, 12], [4, 9]]
    other = tmp_path / "other.py"
    path.rename(other)
    path.symlink_to(other)
    assert ui.pack(repo, "shape")["minimap"] is None


def test_pack_only_exposes_the_rendered_part_of_truncated_source(indexed, monkeypatch):
    repo, conn, _ = indexed
    body = "    total += 12345\n" * 80
    (repo / "long.py").write_text("def long_fn():\n    total = 0\n" + body + "    return total\n")
    store.update(repo, conn)
    monkeypatch.setattr(ui, "FOCUS_BUDGET", 100)
    pack = ui.pack(repo, "long_fn")
    source = pack["sections"][0]
    assert source["truncated"] and source["kept"]
    assert source["text"] in pack["text"] and body not in source["text"]
    assert pack["tokens"] <= pack["budget"]
    shown = re.findall(r"^ *(\d+)\|", source["text"], re.M)
    assert pack["minimap"]["included"] == [[1, int(shown[-1])]]
    assert int(shown[-1]) < len(pack["minimap"]["rows"]) == 83
    assert "return total" not in json.dumps(pack)


def test_viewer_never_writes_to_the_index(server):
    srv, repo = server
    db = repo / ".cache" / "ctxmap" / "index.db"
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
    assert not (repo / ".cache" / "ctxmap" / "index.db-wal").exists()
    assert not (repo / ".cache" / "ctxmap" / "index.db-journal").exists()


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
    assert not (root / ".cache" / "ctxmap").exists(), "a missing index must not be created"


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


def test_graph_uses_the_confirmed_alias_destination(tmp_path):
    root = build_repo(tmp_path / "aliases", {
        "shop.py": "def total(): return 1\n",
        "other.py": "def total(): return 2\n",
        "client.py": ("from shop import total as charge\n"
                      "from absent import total as missing\n"
                      "def checkout(): return charge() + missing()\n"),
    })
    data = ui.graph(root)
    links = [(data["nodes"][edge["source"]]["name"], data["nodes"][edge["target"]]["file"])
             for edge in data["links"] if edge["kind"] == "calls"]
    assert links == [("checkout", "shop.py")]
    assert [row["name"] for row in node(data, "total", "shop.py")["callers"]] == ["checkout"]
    assert node(data, "total", "other.py")["callers"] == []
    assert [row["file"] for row in node(data, "checkout")["downstream"]] == ["shop.py"]


def test_graph_reads_one_snapshot(indexed, monkeypatch):
    root, conn, check = indexed
    conn.close()
    with closing(sqlite3.connect(ui.db_path(root))) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        counts = ui._counts

        def update_before_counts(reader):
            with writer:
                writer.execute("UPDATE meta SET value='999' WHERE key='count.symbols'")
            return counts(reader)

        monkeypatch.setattr(ui, "_counts", update_before_counts)
        assert ui.graph(root)["stats"]["symbols"] == check["symbols"]
        assert ui.graph(root)["stats"]["symbols"] == 999


def test_modified_files_preserve_git_paths(tmp_path, monkeypatch):
    tracked = "app/한 글.py"
    untracked = "새 디렉터리/공백.py"
    renamed = "app/이름 -> 바꿈.py"
    root = build_repo(tmp_path / "changes", {tracked: "x = 1\n", "before.py": "x = 1\n"})
    write(root, tracked, "x = 2\n")
    write(root, untracked, "x = 1\n")
    subprocess.run(["git", "-C", str(root), "mv", "before.py", renamed], check=True)
    monkeypatch.delenv("GIT_OPTIONAL_LOCKS", raising=False)
    index = root / ".git" / "index"
    mtime = index.stat().st_mtime_ns
    assert ui.modified_files(root) == {tracked, untracked, renamed}
    assert index.stat().st_mtime_ns == mtime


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


def test_viewer_drops_late_graph_and_pack_responses():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to execute viewer JavaScript")
    subprocess.run([node, "-", str(ui.STATIC_DIR / "ctxmap.js")], check=True, input=r"""
const assert = require("node:assert/strict");
const vm = require("node:vm");
const noop = () => {};
const elements = {};
const requests = [];
const sandbox = {
  document: {
    querySelector: (id) => elements[id] ??= {
      addEventListener: noop, setAttribute: noop, classList: {remove: noop},
      getContext: () => ({setTransform: noop, clearRect: noop}),
    },
    addEventListener: noop,
  },
  window: {matchMedia: () => ({addEventListener: noop})},
  getComputedStyle: () => ({getPropertyValue: () => ""}),
  ResizeObserver: class { observe() {} disconnect() {} },
  fetch: (url) => new Promise((resolve, reject) => requests.push({
    url, reject, finish: (data) => resolve({ok: true, json: async () => data}),
  })),
};
const js = require("node:fs").readFileSync(process.argv[2], "utf8");
vm.runInNewContext(js.replace('  window.addEventListener("load", init);', "  globalThis.viewer = {load, state, selectNode, renderPack};"), sandbox);
const {load, state, selectNode} = sandbox.viewer;
const graph = (repo) => ({available: true, nodes: [], links: [], repo});
const finishPack = (index, marker) => requests[index].finish({
  available: true, cmd: "map", budget: 100, sections: [{kept: true, tokens: 1, text: marker}],
});
const flush = () => new Promise(setImmediate);
(async () => {
  const first = load("A"), other = load("B"), latest = load("A");
  requests[2].finish(graph("latest graph"));
  await latest;
  requests[0].finish(graph("stale graph"));
  requests[1].reject(new Error("late failure"));
  await Promise.all([first, other]);
  assert.equal(state.data.repo, "latest graph");

  const next = load("B");
  requests[4].finish(graph("second repo"));
  await next;
  finishPack(5, "current map");
  await flush();
  finishPack(3, "stale map");
  await flush();
  assert.match(elements["#pack"].innerHTML, /current map/);
  assert.doesNotMatch(elements["#pack"].innerHTML, /stale map/);

  const symbol = {name: "total"};
  selectNode(symbol);
  selectNode(null);
  selectNode(symbol);
  assert.match(requests[8].url, /repo=B&target=total$/);
  finishPack(8, "current focus");
  await flush();
  finishPack(6, "stale focus");
  requests[7].reject(new Error("late map failure"));
  await flush();
  assert.match(elements["#pack"].innerHTML, /current focus/);

  const html = sandbox.viewer.renderPack({
    available: true, tokens: 99, budget: 100, retry_budget: 200,
    minimap: {start: 11, end: 13, rows: [[0, 10], [2, 4], [2, 6]], included: [[11, 12]]},
    sections: [{name: "source", kept: true, text: "## Source\n11| def total():\n12|   # <img src=x>"},
               {name: "tests", kept: false, tokens: 15}],
  }, {file: "a.py", line: 11, name: "total"});
  assert.match(html, /class="minimap"/);
  assert.match(html, /1줄 생략/);
  assert.match(html, /200 토큰으로 다시 보기/);
  assert.match(html, /토큰 한도로 테스트 제외/);
  assert.doesNotMatch(html, /<img/);
  assert.match(html, /&lt;img/);
})();
""", text=True, timeout=10)


# ---------- 최근 커밋의 변경 심볼 ----------

def commit(root: Path, message: str = "next") -> str:
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-qm", message], check=True, capture_output=True)
    return subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()


def reindex(root: Path) -> None:
    with closing(store.connect(root)) as conn:
        store.update(root, conn)


TWO = "def alpha():\n    return 1\n\n\ndef beta():\n    return 2\n"
CALLS = ("from app.two import alpha, beta\n\n\ndef use_alpha():\n    return alpha()\n\n\n"
         "def use_beta():\n    return beta()\n")
TESTS = ("from app.two import alpha, beta\n\n\ndef test_alpha():\n    assert alpha()\n\n\n"
         "def test_beta():\n    assert beta()\n")


def two_repo(tmp_path: Path) -> Path:
    return build_repo(tmp_path / "two", {"app/two.py": TWO, "app/use.py": CALLS, "tests/test_two.py": TESTS})


def symbols_of(found: dict) -> list[tuple]:
    return [(f["path"], s["qualname"], s["change"], s["id"] is not None) for f in found["files"] for s in f["symbols"]]


def test_changes_links_only_the_edited_function_to_its_callers_and_tests(tmp_path):
    root = two_repo(tmp_path)
    base = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    write(root, "app/two.py", TWO.replace("return 2", "return 3"))
    head = commit(root)
    reindex(root)
    srv = ui.make_server(root, "127.0.0.1", 0)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        _, found = get_json(srv, "/api/pack?repo=two&view=changes")
        assert (found["head"], found["base"]) == (head, base)
        assert symbols_of(found) == [("app/two.py", "beta", "changed", True)]
        assert found["web"] is None and found["stale"] == []
        sym = found["files"][0]["symbols"][0]
        _, data = get_json(srv, f"/api/graph?repo=two&max_nodes=4&pin={sym['id']}")
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)
    beta = next(n for n in data["nodes"] if n["id"] == sym["id"])
    # 호출자에는 테스트 함수도 든다(화면은 "관련 테스트"로 갈라 보인다). alpha 쪽은 하나도 안 온다
    assert [(c["name"], c["file"], c["line"]) for c in beta["callers"]] == [
        ("use_beta", "app/use.py", 8), ("test_beta", "tests/test_two.py", 8)]
    assert [(t["name"], t["file"]) for t in beta["tests"]] == [("test_beta", "tests/test_two.py")]


def test_changes_never_links_removed_renamed_or_stale_symbols(tmp_path):
    root = two_repo(tmp_path)
    write(root, "app/two.py", "def alpha():\n    return 1\n\n\ndef gamma():\n    return 2\n")
    write(root, "notes.go", "package x\n")
    commit(root)
    reindex(root)
    found = ui.changes(root)
    assert symbols_of(found) == [("app/two.py", "gamma", "added", True), ("app/two.py", "beta", "removed", False)]
    assert next(f for f in found["files"] if f["path"] == "notes.go")["note"] == "unsupported"

    write(root, "app/two.py", "def alpha():\n    return 10\n\n\ndef gamma():\n    return 2\n")  # HEAD와 다른 작업 트리
    reindex(root)
    found = ui.changes(root)
    two = next(f for f in found["files"] if f["path"] == "app/two.py")
    assert two["note"] == "stale" and "app/two.py" in found["stale"]
    assert all(s["id"] is None for s in two["symbols"])


def test_changes_covers_first_commit_renamed_file_and_pure_deletion(tmp_path):
    root = build_repo(tmp_path / "one", {"a.py": "def f():\n    x = 1\n    return 2\n"})
    first = ui.changes(root)
    assert first["base"] is None and symbols_of(first) == [("a.py", "f", "added", True)]

    write(root, "a.py", "def f():\n    return 2\n")  # 본문 안에서 지우기만 해도 그 함수가 바뀐 것
    commit(root)
    assert symbols_of(ui.changes(root))[0][1:3] == ("f", "changed")

    subprocess.run(["git", "-C", str(root), "mv", "a.py", "b.py"], check=True, capture_output=True)
    commit(root)
    renamed = ui.changes(root)["files"][0]
    assert (renamed["old_path"], renamed["path"], renamed["symbols"]) == ("a.py", "b.py", [])


def test_changes_links_to_github_only_for_commits_origin_already_has(tmp_path):
    root = two_repo(tmp_path)
    git = lambda *a: subprocess.run(["git", "-C", str(root), *a], check=True, capture_output=True)
    git("remote", "add", "origin", "https://user:s3cret@github.com/o/r.git")
    found = ui.changes(root)
    assert found["web"] is None and found["unpushed"]
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    found = ui.changes(root)
    assert found["web"] == "https://github.com/o/r" and "s3cret" not in json.dumps(found)
    git("remote", "set-url", "origin", "https://example.com/o/r.git")
    assert ui.changes(root)["web"] is None


def test_changes_outside_git_says_so(tmp_path):
    assert ui.changes(tmp_path) == {"available": False, "reason": "git"}


def test_changes_ambiguous_name_and_readonly(tmp_path):
    root = build_repo(tmp_path / "ambig", {
        "a.py": "def run():\n    return 1\n",
        "b.py": "def run():\n    return 2\n",
        "use_b.py": "from b import run\n\ndef call_b():\n    return run()\n",
        "tests/test_b.py": "from b import run\n\ndef test_b():\n    assert run() == 3\n",
    })
    write(root, "a.py", "def run():\n    return 3\n")
    commit(root)
    reindex(root)

    db_file = ui.db_path(root)
    git_index = root / ".git" / "index"
    before_db = (db_file.stat().st_mtime_ns, db_file.read_bytes())
    before_git = (git_index.stat().st_mtime_ns, git_index.read_bytes())

    found = ui.changes(root)
    assert symbols_of(found) == [("a.py", "run", "changed", True)]
    sym_id = found["files"][0]["symbols"][0]["id"]
    data = ui.graph(root, max_nodes=4, pin={sym_id})
    node = next(n for n in data["nodes"] if n["id"] == sym_id)
    assert node["file"] == "a.py"
    assert ui.pack(root, "run")["resolved"] == {"file": "b.py", "line": 1}

    assert (db_file.stat().st_mtime_ns, db_file.read_bytes()) == before_db
    assert (git_index.stat().st_mtime_ns, git_index.read_bytes()) == before_git
