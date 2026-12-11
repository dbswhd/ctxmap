"""`ctxmap ui`: a local, read-only graph viewer served to the browser.

Nothing here writes.  `.ctxmap/index.db` is opened with `mode=ro` (a missing
file is not created, a missing `.ctxmap/` directory is not made), `git status`
runs with `--no-optional-locks` so the git index is not refreshed behind the
user's back, and a failed read only turns into an empty screen.

Serving is plain `http.server` plus one JS/CSS pair in `ui_static/`.  This
module is imported only by `cli.cmd_ui`, so `map` / `focus` / `find` / `serve`
never load it.

Index shape it reads (the same tables ctxmap writes):
  symbols(id, file, name, qualname, kind, start_line, end_line, sig)
  edges(src_id, dst_name, kind, line)   kind: calls | imports | inherits | tests
Edges point at a name, so the viewer resolves each name to one symbol before
drawing a line.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import webbrowser
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

MAX_NODES = 180
MAX_LINKS = 1600
EDGE_KINDS = ("calls", "imports", "inherits", "tests")
NEIGHBOURS = 6  # callers / callees / tests carried to the inspector
USAGE_RECENT = 10
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
MAP_BUDGET, FOCUS_BUDGET = 1200, 1800  # `ctxmap map` / `ctxmap focus`의 기본 예산과 같게
STATIC_DIR = Path(__file__).resolve().parent / "ui_static"
STATIC_TYPES = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8"}


# ---------- 인덱스 읽기(읽기 전용) ----------

def db_path(root) -> Path:
    return Path(root) / ".ctxmap" / "index.db"


def _connect(path: Path):
    """`mode=ro` 연결: 파일이 없으면 sqlite가 새로 만들지 않는다."""
    conn = sqlite3.connect(f"file:{quote(str(path.resolve()))}?mode=ro", uri=True, timeout=1.5)
    conn.row_factory = sqlite3.Row
    return conn


def _counts(conn) -> dict[str, int]:
    """meta의 `count.*` 캐시를 먼저 읽고, 없으면 COUNT(*)로 센다(읽기만 한다)."""
    keys = ("files", "symbols", "edges")
    try:
        rows = {r["key"]: r["value"] for r in conn.execute(
            "SELECT key, value FROM meta WHERE key LIKE 'count.%'")}
    except Exception:
        rows = {}
    counts = {}
    for k in keys:
        try:
            counts[k] = int(rows.get(f"count.{k}") or 0)
        except (TypeError, ValueError):
            counts[k] = 0
    if not all(counts.values()):
        try:
            counts["files"] = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            counts["symbols"] = conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0]
            counts["edges"] = conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
        except Exception:
            pass
    return counts


def _short(path: Path) -> str:
    """홈 아래 경로는 `~/…`로 줄여 화면에 쓴다."""
    try:
        return "~/" + str(path.resolve().relative_to(Path.home()))
    except (ValueError, OSError):
        return str(path)


def _stamp(ts: float) -> str:
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="minutes")


def is_repo(root: Path) -> bool:
    """레포로 볼 디렉터리: `.git`이 있거나 ctxmap 색인이 이미 있다."""
    return (root / ".git").exists() or db_path(root).is_file()


def repo_info(root: Path) -> dict:
    db = db_path(root)
    info = {"name": root.name, "path": str(root.resolve()), "display": _short(root),
            "mtime": None, "available": False, "files": 0, "symbols": 0, "edges": 0}
    if not db.is_file():
        return info
    try:
        conn = _connect(db)
        try:
            info.update(_counts(conn))
        finally:
            conn.close()
    except Exception:
        return info
    info.update(available=True, mtime=_stamp(db.stat().st_mtime))
    return info


def discover(root) -> list[dict]:
    """`--root` 자신 + 같은 부모 디렉터리에서 `.ctxmap/index.db`를 가진 형제 프로젝트.

    색인이 아직 없는 루트도 `available: false`로 함께 준다. 그래야 화면이 그 레포를 고를 수 있고
    "ctxmap map을 한 번 돌리세요"라는 빈 상태 안내를 띄울 수 있다.
    """
    root = Path(root).resolve()
    roots: list[Path] = [root]
    try:
        for sibling in sorted(root.parent.iterdir(), key=lambda p: p.name.lower()):
            if sibling == root or sibling.name.startswith(".") or not sibling.is_dir():
                continue
            if db_path(sibling).is_file():
                roots.append(sibling)
    except OSError:
        pass
    repos, seen, names = [], set(), {}
    for base in roots:
        try:
            key = base.resolve()
        except OSError:
            continue
        if key in seen or (key != root and not is_repo(key)):
            continue
        seen.add(key)
        info = repo_info(key)
        # 같은 이름의 레포가 둘이면 화면에서만 구분되게 번호를 붙인다(API도 이 이름을 쓴다).
        if info["name"] in names:
            names[info["name"]] += 1
            info["name"] = f"{info['name']} ({names[info['name']]})"
        else:
            names[info["name"]] = 1
        repos.append(info)
    # 색인이 있는 레포를 먼저, 그 안에서는 이름 순으로(화면 첫 선택이 쓸모 있는 레포가 되게).
    return sorted(repos, key=lambda r: (not r["available"], r["name"].lower()))


def find_repo(name: str, root) -> dict | None:
    return next((r for r in discover(root) if r["name"] == name), None)


def modified_files(root: Path, timeout: float = 2.0) -> set[str]:
    """`git status --porcelain`으로 수정 중인 파일. `--no-optional-locks`라 git 인덱스를 쓰지 않는다."""
    try:
        done = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(root), "status", "--porcelain"],
            capture_output=True, timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    if done.returncode != 0:
        return set()
    files = set()
    for line in done.stdout.decode("utf-8", "replace").splitlines():
        if len(line) < 4:
            continue
        path = line[3:].strip()
        if " -> " in path:  # 이름 바뀐 파일은 새 이름으로
            path = path.split(" -> ", 1)[1]
        path = path.strip('"')
        if path and not path.endswith("/"):  # `git status`는 새 디렉터리를 `dir/`로 준다
            files.add(path)
    return files


def _family(path: str) -> str:
    """이름 해석이 넘나들 수 있는 언어 계열: `.py/.pyi`끼리, `.js/.jsx/.mjs/.cjs/.ts/.tsx`끼리."""
    ext = Path(path).suffix.lower()
    if ext in (".py", ".pyi"):
        return "python"
    if ext in (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"):
        return "js"
    return ext


def _resolve(name: str, by_name: dict[str, list[dict]], src_file: str = "") -> dict | None:
    """edge의 dst 이름을 심볼 하나로 푼다: 같은 파일 → 같은 언어 계열 → 그 안에서 모듈 순.

    엣지는 이름만 들고 있어서 `get`·`run`처럼 흔한 이름이 언어를 넘나든다. Python의 `dict.get()`이
    JS의 `get`에 이어지면 그래프가 거짓말을 하므로, 같은 파일에서 못 찾으면 같은 계열 후보만 본다.
    """
    picks = by_name.get(name)
    if not picks:
        return None
    for s in picks:
        if s["file"] == src_file and s["kind"] != "module":
            return s
    family = _family(src_file) if src_file else ""
    local = [s for s in picks if not family or _family(s["file"]) == family]
    for s in local:
        if s["kind"] != "module":
            return s
    for s in local:
        if s["kind"] == "module":
            return s
    return None


def load_symbols(conn) -> tuple[list[dict], list[tuple]]:
    syms = [dict(r) for r in conn.execute(
        "SELECT id, file, name, qualname, kind, start_line, end_line, sig FROM symbols ORDER BY id")]
    edges = [tuple(r) for r in conn.execute(
        "SELECT src_id, dst_name, kind, line FROM edges WHERE kind IN (%s)" % ",".join("?" * len(EDGE_KINDS)),
        EDGE_KINDS)]
    return syms, edges


def _pick(by_id: dict[int, dict], rank: list[dict], degree: dict[int, int],
          adjacency: dict[int, set[int]], modified: set[str], max_nodes: int) -> list[dict]:
    """허브(연결이 많은 심볼)와 수정 중 파일 심볼을 씨앗으로, 이웃을 넓혀 max_nodes까지 고른다.

    씨앗만 남기면 그래프가 점 구름처럼 흩어지므로, 고른 노드의 이웃부터 차례로 데려온다.
    """
    picked: dict[int, dict] = {}

    def take(sym: dict) -> bool:
        if sym["id"] in picked:
            return False
        picked[sym["id"]] = sym
        return True

    if modified:  # 수정 중인 파일의 심볼이 먼저
        for sym in rank:
            if len(picked) >= max_nodes:
                break
            if sym["file"] in modified:
                take(sym)
    for sym in rank[: max(12, max_nodes // 4)]:  # 허브 씨앗
        if len(picked) >= max_nodes:
            break
        take(sym)
    queue = deque(picked.values())
    while queue and len(picked) < max_nodes:
        current = queue.popleft()
        for nxt_id in sorted(adjacency.get(current["id"], ()), key=lambda i: (-degree[i], by_id[i]["file"])):
            if len(picked) >= max_nodes:
                break
            nxt = by_id[nxt_id]
            if take(nxt):
                queue.append(nxt)
    for sym in rank:  # 그래도 자리가 남으면 허브 순서대로
        if len(picked) >= max_nodes:
            break
        take(sym)
    return sorted(picked.values(), key=lambda s: (-degree[s["id"]], s["file"], s["start_line"]))


def empty_graph(root: Path, reason: str) -> dict:
    return {"available": False, "repo": Path(root).name, "path": str(Path(root).resolve()),
            "reason": reason, "nodes": [], "links": [], "files": [], "modified": [],
            "stats": {"files": 0, "symbols": 0, "edges": 0, "nodes": 0, "links": 0,
                      "total_symbols": 0, "truncated": False}}


def graph(root, max_nodes: int = MAX_NODES, modified: set[str] | None = None) -> dict:
    """한 레포의 노드·선·스포트라이트용 이웃 목록. 색인이 없으면 available=False."""
    root = Path(root)
    db = db_path(root)
    if not db.is_file():
        return empty_graph(root, "missing")
    try:
        conn = _connect(db)
        try:
            syms, raw = load_symbols(conn)
            counts = _counts(conn)
        finally:
            conn.close()
    except Exception:
        return empty_graph(root, "unreadable")

    modified = set(modified or ())
    by_id = {s["id"]: s for s in syms}
    by_name: dict[str, list[dict]] = {}
    for s in syms:
        by_name.setdefault(s["name"], []).append(s)

    # 이름으로 푼 엣지 (자기 자신으로 돌아오는 선은 버린다)
    resolved: list[tuple[int, int, str, int]] = []
    for src_id, dst_name, kind, line in raw:
        src = by_id.get(src_id)
        if not src:
            continue
        dst = _resolve(dst_name, by_name, src["file"])
        if dst and dst["id"] != src_id:
            resolved.append((src_id, dst["id"], kind, line))

    degree: dict[int, int] = {s["id"]: 0 for s in syms}
    out_edges: dict[int, list[tuple[int, str, int]]] = {}
    in_edges: dict[int, list[tuple[int, str, int]]] = {}
    for src_id, dst_id, kind, line in resolved:
        degree[src_id] += 1
        degree[dst_id] += 1
        out_edges.setdefault(src_id, []).append((dst_id, kind, line))
        in_edges.setdefault(dst_id, []).append((src_id, kind, line))

    adjacency: dict[int, set[int]] = {}
    for src_id, dst_id, _, _ in resolved:
        adjacency.setdefault(src_id, set()).add(dst_id)
        adjacency.setdefault(dst_id, set()).add(src_id)

    rank = sorted(syms, key=lambda s: (-degree[s["id"]], s["kind"] == "module", s["file"], s["start_line"]))
    picked = _pick(by_id, rank, degree, adjacency, modified, max(1, max_nodes))
    index = {s["id"]: i for i, s in enumerate(picked)}

    def brief(sym_id: int) -> dict:
        s = by_id[sym_id]
        return {"name": s["name"], "file": s["file"], "line": s["start_line"]}

    def uniq(rows: list[dict]) -> list[dict]:
        """호출 줄마다 엣지가 하나씩이라 같은 심볼이 여러 번 온다 - (name, file)로 접는다."""
        seen, out = set(), []
        for row in rows:
            key = (row["name"], row["file"])
            if key not in seen:
                seen.add(key)
                out.append(row)
        return out

    nodes = []
    for s in picked:
        callers = uniq([brief(i) for i, k, _ in in_edges.get(s["id"], ()) if k in ("calls", "imports", "inherits")])
        downstream = uniq([brief(i) for i, k, _ in out_edges.get(s["id"], ()) if k in ("calls", "imports", "inherits")])
        tests = uniq([brief(i) for i, k, _ in in_edges.get(s["id"], ()) if k == "tests"])
        nodes.append({
            "id": s["id"], "name": s["name"], "qualname": s["qualname"], "kind": s["kind"],
            "file": s["file"], "line": s["start_line"], "end_line": s["end_line"], "sig": s["sig"],
            "degree": degree[s["id"]], "in": len(in_edges.get(s["id"], ())),
            "modified": s["file"] in modified, "module": s["file"].rsplit(".", 1)[0],
            "callers": callers[:NEIGHBOURS], "downstream": downstream[:NEIGHBOURS],
            "tests": tests[:NEIGHBOURS], "caller_count": len(callers), "downstream_count": len(downstream),
            "test_count": len(tests),
        })

    links = sorted(
        ({"source": index[a], "target": index[b], "kind": kind, "line": line}
         for a, b, kind, line in resolved if a in index and b in index),
        key=lambda l: -(nodes[l["source"]]["degree"] + nodes[l["target"]]["degree"]),
    )[:MAX_LINKS]

    files = []
    for name in dict.fromkeys(n["file"] for n in nodes):
        files.append({"path": name, "symbols": sum(1 for n in nodes if n["file"] == name),
                      "modified": name in modified})
    files.sort(key=lambda f: (-f["symbols"], f["path"]))

    return {
        "available": True, "repo": root.name, "path": str(root.resolve()),
        "nodes": nodes, "links": links, "files": files,
        "modified": sorted(modified),
        "stats": {"files": counts.get("files", 0), "symbols": counts.get("symbols", 0),
                  "edges": counts.get("edges", 0), "nodes": len(nodes), "links": len(links),
                  "total_symbols": len(syms), "truncated": len(syms) > len(nodes)},
    }


def pack(root, target: str = "") -> dict:
    """에이전트가 받을 글: 대상이 없으면 `ctxmap map`, 있으면 `ctxmap focus <target>`.

    색인은 읽기만 하고(`mode=ro`) 다시 만들지 않는다. 섹션마다 토큰과 예산 안에 들었는지를 같이 준다.
    """
    from . import query, render  # 팩을 볼 때만 필요하다

    root = Path(root)
    db = db_path(root)
    if not db.is_file():
        return {"available": False, "reason": "missing"}
    budget = FOCUS_BUDGET if target else MAP_BUDGET
    try:
        conn = _connect(db)
        try:
            counts = _counts(conn)
            check = {"total_ms": 0.0, "changed": 0, "parse_ms": 0.0, **counts}
            payload = (query.focus_payload(root, conn, target, check, budget=budget) if target
                       else query.map_payload(root, conn, counts, check))
        finally:
            conn.close()
    except Exception:
        return {"available": False, "reason": "unreadable"}
    # ui는 색인을 갱신하지 않으므로 증분 검사 줄 대신 그 사실을 적는다
    payload["footer"] = re.sub(r"\[index\][^\n]*", "[index] ui preview · read-only, not re-indexed", payload["footer"])
    fit = render.fit(payload, budget, must_keep=None if target else 0)
    sections = [{"name": name, "text": text.strip("\n"), "tokens": render.count_tokens(text.strip("\n")) + 1,
                 "kept": name not in fit["trimmed"], "truncated": f"{name}(truncated)" in fit["trimmed"]}
                for name, text in payload["sections"] if text.strip("\n")]
    return {"available": True, "cmd": "focus" if target else "map", "target": target,
            "kind": payload.get("kind"), "text": fit["text"], "tokens": fit["tokens"], "budget": budget,
            "sections": sections, "resolved": _resolved(payload) if payload.get("kind") == "symbol" else None}


def _resolved(payload: dict) -> dict | None:
    """focus가 실제로 고른 정의(이름이 여럿일 때 화면에서 고른 것과 다를 수 있다)."""
    m = re.search(r"· (\S+?):(\d+)-(\d+)", payload.get("title", ""))
    return {"file": m.group(1), "line": int(m.group(2))} if m else None


def usage(root) -> dict:
    """`.ctxmap/usage.jsonl` 누적 사용량. 파일이 없거나 줄이 깨져도 조용히 0으로 센다."""
    counts = {"runs": 0, "tokens": 0.0, "ms": 0.0}
    by_cmd: dict[str, dict] = {}
    recent: deque = deque(maxlen=USAGE_RECENT)
    try:
        with (Path(root) / ".ctxmap" / "usage.jsonl").open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(entry, dict) or not entry.get("cmd"):
                    continue
                cmd = str(entry["cmd"])
                try:
                    tokens, ms = int(entry.get("tokens") or 0), float(entry.get("ms") or 0)
                except (TypeError, ValueError):
                    tokens, ms = 0, 0.0
                counts["runs"] += 1
                counts["tokens"] += tokens
                counts["ms"] += ms
                bucket = by_cmd.setdefault(cmd, {"runs": 0, "tokens": 0.0, "ms": 0.0})
                bucket["runs"] += 1
                bucket["tokens"] += tokens
                bucket["ms"] += ms
                recent.append({"ts": str(entry.get("ts") or ""), "cmd": cmd,
                               "target": str(entry.get("target") or ""), "tokens": tokens,
                               "ms": round(ms), "source": str(entry.get("source") or "cli")})
    except OSError:
        return {"runs": 0, "avg_tokens": 0, "avg_ms": 0, "by_cmd": {}, "recent": []}
    runs = counts["runs"]
    return {
        "runs": runs,
        "avg_tokens": round(counts["tokens"] / runs) if runs else 0,
        "avg_ms": round(counts["ms"] / runs) if runs else 0,
        "by_cmd": {cmd: {"runs": b["runs"],
                         "tokens": round(b["tokens"] / b["runs"]) if b["runs"] else 0,
                         "ms": round(b["ms"] / b["runs"]) if b["runs"] else 0}
                   for cmd, b in sorted(by_cmd.items())},
        "recent": list(recent)[::-1],
    }


# ---------- 화면 ----------

def render_page() -> bytes:
    """한 장짜리 화면. 왼쪽 그래프는 심볼을 고르는 곳, 오른쪽은 에이전트가 받는 팩. 데이터는 `/api/*`에서 받는다."""
    # 앞단(atlaas 중계·Cloudflare·브라우저)이 예전 JS/CSS를 쥐고 있지 않게, 내용이 바뀌면 주소도 바뀐다
    v = hashlib.sha1(b"".join((STATIC_DIR / n).read_bytes() for n in ("ctxmap.js", "ctxmap.css"))).hexdigest()[:10]
    return """<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light dark"><title>ctxmap</title>
<link rel="stylesheet" href="/static/ctxmap.css?v=__V__"><script src="/static/ctxmap.js?v=__V__" defer></script></head>
<body>
<main>
<section class="stage">
<header class="top">
<b class="mark">ctxmap</b>
<select id="repo" aria-label="레포"></select>
<input id="q" type="search" placeholder="심볼 이름 + Enter" aria-label="심볼 찾기" autocomplete="off" spellcheck="false">
</header>
<canvas id="graph" aria-label="심볼 그래프. 노드를 누르면 그 심볼의 focus 팩이 오른쪽에 나온다"></canvas>
<ul id="key" aria-label="노드 색: 파일" hidden></ul><p class="hint" id="hint">불러오는 중…</p>
</section>
<aside class="pack" id="pack" aria-live="polite"></aside>
</main>
</body></html>""".replace("__V__", v).encode()


def _asset(name: str) -> Path | None:
    """`ui_static/` 안의 파일만 준다(이름에 경로가 들어오면 거절)."""
    if not name or name.startswith(".") or "/" in name or "\\" in name:
        return None
    path = STATIC_DIR / name
    return path if path.suffix in STATIC_TYPES and path.is_file() else None


# ---------- HTTP ----------

class _Handler(BaseHTTPRequestHandler):
    server_version = "ctxmap-ui"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 요청마다 한 줄씩 찍지 않는다
        pass

    def do_GET(self):
        try:
            self._get()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _get(self):
        parsed = urlsplit(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            return self._send(200, render_page(), "text/html; charset=utf-8")
        if path == "/api/repos":
            return self._json({"repos": discover(self.server.root)})
        if path == "/api/graph":
            return self._graph(parse_qs(parsed.query))
        if path == "/api/pack":
            return self._pack(parse_qs(parsed.query))
        if path.startswith("/static/"):
            asset = _asset(path[len("/static/"):])
            if asset is None:
                return self._send(404, b"not found", "text/plain; charset=utf-8")
            return self._send(200, asset.read_bytes(), STATIC_TYPES[asset.suffix])
        if path == "/favicon.ico":
            return self._send(204, b"", "image/x-icon")
        return self._send(404, b"not found", "text/plain; charset=utf-8")

    def _graph(self, query):
        repos = discover(self.server.root)
        wanted = (query.get("repo") or [""])[0]
        if wanted:
            repo = next((r for r in repos if r["name"] == wanted), None)
        else:  # 이름을 안 줬으면 --root 자신, 그다음 색인이 있는 레포
            repo = (next((r for r in repos if r["path"] == str(self.server.root)), None)
                    or next((r for r in repos if r["available"]), None) or (repos[0] if repos else None))
        if repo is None:
            return self._json({**empty_graph(self.server.root, "unknown"), "error": "unknown repo", "repo": wanted})
        try:
            max_nodes = int((query.get("max_nodes") or [MAX_NODES])[0])
        except ValueError:
            max_nodes = MAX_NODES
        root = Path(repo["path"])
        payload = graph(root, max(4, min(400, max_nodes)), modified_files(root))
        payload.update(usage=usage(root), repo=repo["name"], display=repo["display"])
        return self._json(payload)

    def _pack(self, query):
        wanted = (query.get("repo") or [""])[0]
        repo = next((r for r in discover(self.server.root) if r["name"] == wanted), None)
        if repo is None:
            return self._json({"available": False, "reason": "unknown"})
        return self._json(pack(Path(repo["path"]), (query.get("target") or [""])[0].strip()))

    def _json(self, data, status: int = 200):
        body = json.dumps(data, ensure_ascii=False).encode()
        return self._send(status, body, "application/json; charset=utf-8")

    def _send(self, status: int, body: bytes, ctype: str, headers=()):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if body:
            self.wfile.write(body)


class UIServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, root):
        self.root = Path(root).resolve()
        super().__init__(address, _Handler)


def make_server(root, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> UIServer:
    """뷰어 서버를 만들기만 한다(테스트는 `server_address[1]`로 고른 포트를 읽는다)."""
    # 팩을 만들 때 gitx가 부르는 `git status`가 git index를 새로 쓰지 않게(`--no-optional-locks`와 같다)
    os.environ["GIT_OPTIONAL_LOCKS"] = "0"
    return UIServer((host, port), root)


def _open_later(url: str) -> None:
    try:
        webbrowser.open(url)
    except Exception:  # 헤드리스·브라우저 없음 → 주소만 알려 주고 계속 뜬다
        pass


def serve(root=".", host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
          open_browser: bool = True) -> int:
    """`ctxmap ui`: 뷰어를 띄우고 Ctrl-C까지 돈다. 포트가 잡혀 있으면 옆 번호로 넘어간다."""
    bind_error: OSError | None = None
    server: UIServer | None = None
    for candidate in ([port] if port == 0 else range(port, port + 10)):
        try:
            server = make_server(root, host, candidate)
            break
        except OSError as exc:
            bind_error = exc
    if server is None:
        print(f"ctxmap ui: cannot listen on {host}:{port} ({bind_error})", file=sys.stderr)
        return 2
    url = f"http://{host}:{server.server_address[1]}/"
    count = len(discover(root))
    print(f"ctxmap ui: {Path(root).resolve()} · {count} repo(s)\n           {url}   (Ctrl-C to stop)", flush=True)
    if open_browser:
        threading.Thread(target=_open_later, args=(url,), daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nctxmap ui: stopped")
    finally:
        server.server_close()
    return 0
