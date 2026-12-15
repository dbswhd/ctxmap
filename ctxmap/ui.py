"""`ctxmap ui`: a local, read-only graph viewer served to the browser.

Nothing here writes.  `.cache/ctxmap/index.db` is opened with `mode=ro` (a missing
file is not created, a missing `.cache/ctxmap/` directory is not made), `git status`
runs with `--no-optional-locks` so the git index is not refreshed behind the
user's back, and a failed read only turns into an empty screen.

Serving is plain `http.server` plus one JS/CSS pair in `ui_static/`.  This
module is imported only by `cli.cmd_ui`, so `map` / `focus` / `find` / `serve`
never load it.

Index shape it reads (the same tables ctxmap writes):
  symbols(id, file, name, qualname, kind, start_line, end_line, sig)
  edges(src_id, dst_name, kind, line)   kind: calls | imports | inherits | tests
  alias_calls(src_id, dst_name, dst_module, line, kind)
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

from . import gitx, langs, store

MAX_NODES = 180
MAX_LINKS = 1600
EDGE_KINDS = ("calls", "imports", "inherits", "tests")
NEIGHBOURS = 6  # callers / callees / tests carried to the inspector
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
MAP_BUDGET, FOCUS_BUDGET = 1200, 1800  # `ctxmap map` / `ctxmap focus`의 기본 예산과 같게
MAX_PACK_BUDGET = 14400
MAX_MINIMAP_ROWS = 2048
PINNED_NEIGHBOURS = 50  # 변경 심볼은 영향 확인이 목적이라 더 길게 싣는다
MAX_CHANGED_FILES = 100
STATIC_DIR = Path(__file__).resolve().parent / "ui_static"
STATIC_TYPES = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8"}


# ---------- 인덱스 읽기(읽기 전용) ----------

def db_path(root) -> Path:
    return Path(root) / store.INDEX_DIR / "index.db"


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
            if store.has_alias_index(conn):
                counts["edges"] += conn.execute("SELECT COUNT(*) FROM alias_calls").fetchone()[0]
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
    """`--root` 자신 + 같은 부모 디렉터리에서 `.cache/ctxmap/index.db`를 가진 형제 프로젝트.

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


def modified_files(root: Path, timeout: float = 2.0) -> set[str]:
    """`git status`에 나온 변경 파일 경로."""
    return {entry["path"] for entry in gitx._status_entries(root, timeout=timeout)}


def _resolve(name: str, by_name: dict[str, list[dict]], src_file: str = "", src_qual: str = "",
             member: bool = False) -> dict | None:
    """edge의 dst 이름을 심볼 하나로 푼다(`langs.pick_definition` 규칙). 정의가 없으면 같은 언어 계열의 모듈.

    엣지는 이름만 들고 있어서, 어느 클래스의 메서드인지 이름으로 가릴 수 없으면 선을 긋지 않는다.
    """
    picks = by_name.get(name)
    if not picks:
        return None
    hit = langs.pick_definition([s for s in picks if s["kind"] != "module"], src_file, src_qual, member)
    if hit:
        return hit
    fam = langs.family(src_file) if src_file else ""
    return next((s for s in picks if s["kind"] == "module" and (not fam or langs.family(s["file"]) == fam)), None)


def load_symbols(conn) -> tuple[list[dict], list[tuple]]:
    syms = [dict(r) for r in conn.execute(
        "SELECT id, file, name, qualname, kind, start_line, end_line, sig FROM symbols ORDER BY id")]
    # 읽기 전용이라 옛 색인(member 열 없음)을 고칠 수 없다: 그때는 0으로 읽는다
    member = "member" if "member" in {r[1] for r in conn.execute("PRAGMA table_info(edges)")} else "0"
    edges = [tuple(r) for r in conn.execute(
        f"SELECT src_id, dst_name, kind, line, {member} FROM edges WHERE kind IN (%s)" % ",".join("?" * len(EDGE_KINDS)),
        EDGE_KINDS)]
    return syms, edges


def _alias_edges(conn) -> list[tuple[int, int, str, int]]:
    from . import query

    if not store.has_alias_index(conn):
        return []
    definitions: dict[tuple[str, str, str], dict | None] = {}
    edges = []
    call_filter = " WHERE a.kind='calls'" if store.alias_kind_column(conn) else ""
    for source, name, module, line, file in conn.execute(
        "SELECT a.src_id, a.dst_name, a.dst_module, a.line, s.file "
        "FROM alias_calls a JOIN symbols s ON s.id = a.src_id" + call_filter
    ):
        key = (name, module, langs.family(file))
        if key not in definitions:
            definitions[key] = query._alias_definition(conn, *key)
        target = definitions[key]
        if target and source != target["id"]:
            edges.append((source, target["id"], "calls", line))
    return edges


def _pick(by_id: dict[int, dict], rank: list[dict], degree: dict[int, int],
          adjacency: dict[int, set[int]], modified: set[str], max_nodes: int,
          pin: set[int] = frozenset()) -> list[dict]:
    """허브(연결이 많은 심볼)와 수정 중 파일 심볼을 씨앗으로, 이웃을 넓혀 max_nodes까지 고른다.

    씨앗만 남기면 그래프가 점 구름처럼 흩어지므로, 고른 노드의 이웃부터 차례로 데려온다.
    """
    picked: dict[int, dict] = {}

    def take(sym: dict) -> bool:
        if sym["id"] in picked:
            return False
        picked[sym["id"]] = sym
        return True

    for sym in rank:  # 화면이 요청한 심볼(최근 커밋의 변경 심볼)은 반드시 싣는다
        if sym["id"] in pin and len(picked) < max_nodes:
            take(sym)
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


def graph(root, max_nodes: int = MAX_NODES, modified: set[str] | None = None,
          pin: set[int] = frozenset()) -> dict:
    """한 레포의 노드·선·스포트라이트용 이웃 목록. 색인이 없으면 available=False."""
    root = Path(root)
    db = db_path(root)
    if not db.is_file():
        return empty_graph(root, "missing")
    try:
        conn = _connect(db)
        try:
            conn.execute("BEGIN")
            syms, raw = load_symbols(conn)
            resolved = _alias_edges(conn)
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
    for src_id, dst_name, kind, line, member in raw:
        src = by_id.get(src_id)
        if not src:
            continue
        dst = _resolve(dst_name, by_name, src["file"], src["qualname"], member)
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
    picked = _pick(by_id, rank, degree, adjacency, modified, max(1, max_nodes), pin)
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
        cap = PINNED_NEIGHBOURS if s["id"] in pin else NEIGHBOURS
        nodes.append({
            "id": s["id"], "name": s["name"], "qualname": s["qualname"], "kind": s["kind"],
            "file": s["file"], "line": s["start_line"], "end_line": s["end_line"], "sig": s["sig"],
            "degree": degree[s["id"]], "in": len(in_edges.get(s["id"], ())),
            "modified": s["file"] in modified, "module": s["file"].rsplit(".", 1)[0],
            "callers": callers[:cap], "downstream": downstream[:cap],
            "tests": tests[:cap], "caller_count": len(callers), "downstream_count": len(downstream),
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


def pack(root, target: str = "", budget: int = 0) -> dict:
    """에이전트가 받을 글: 대상이 없으면 `ctxmap map`, 있으면 `ctxmap focus <target>`.

    색인은 읽기만 하고(`mode=ro`) 다시 만들지 않는다. 섹션마다 토큰과 예산 안에 들었는지를 같이 준다.
    """
    from . import query, render  # 팩을 볼 때만 필요하다

    root = Path(root)
    db = db_path(root)
    if not db.is_file():
        return {"available": False, "reason": "missing"}
    budget = max(FOCUS_BUDGET if target else MAP_BUDGET, min(budget, MAX_PACK_BUDGET))
    try:
        conn = _connect(db)
        try:
            conn.execute("BEGIN")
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
    fit = render.fit(payload, budget, must_keep=None if target else 0, details=True)
    sym = payload.get("symbol")
    retry = min(budget * 2, MAX_PACK_BUDGET) if fit["trimmed"] and budget < MAX_PACK_BUDGET else None
    return {"available": True, "cmd": "focus" if target else "map", "target": target,
            "kind": payload.get("kind"), "text": fit["text"], "tokens": fit["tokens"], "budget": budget,
            "sections": fit["section_details"], "retry_budget": retry,
            "resolved": {"file": sym["file"], "line": sym["start_line"]} if sym else None,
            "minimap": _minimap(root, sym, fit["section_details"]) if sym else None}


def _minimap(root: Path, sym: dict, sections: list[dict]) -> dict | None:
    """선택된 정의의 행 모양만 보내고, 실제 팩의 Source에 남은 행을 표시한다."""
    from . import query

    start, end = sym["start_line"], sym["end_line"]
    lines = query.read_lines(root, sym["file"])
    if not 1 <= start <= end <= len(lines):
        return None
    rows = []
    for line in lines[start - 1:min(end, start - 1 + MAX_MINIMAP_ROWS)]:
        visible = line[:160].expandtabs(4)[:160]
        rows.append([len(visible) - len(visible.lstrip()), len(visible.strip())])
    source = next((s["text"] for s in sections if s["name"] == "source"), "")
    # render.fit keeps a prefix. Only the source gutter, not caller snippets, counts.
    numbers = [int(n) for n in re.findall(r"^ *(\d+)\|", source, re.M)]
    return {"start": start, "end": end, "rows": rows,
            "included": [[numbers[0], numbers[-1]]] if numbers else []}


# ---------- 최근 커밋의 변경 심볼 ----------

def _git(root: Path, *args: str) -> str | None:
    """실패를 빈 출력과 구분한다(`gitx._run`은 둘 다 ""라 '변경 없음'으로 읽힐 수 있다)."""
    try:
        out = subprocess.run(["git", "--no-optional-locks", "--literal-pathspecs", "-C", str(root), *args],
                             capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.decode("utf-8", "replace") if out.returncode == 0 else None


def _github(url: str) -> str | None:
    """GitHub origin만 `https://github.com/owner/repo`로 다시 만든다(주소에 섞인 토큰은 버린다)."""
    m = re.fullmatch(r"(?:https://(?:[^/@]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/)"
                     r"([\w.-]+)/([\w.-]+?)(?:\.git)?/?", url.strip())
    return f"https://github.com/{m[1]}/{m[2]}" if m else None


def _symbols_at(root: Path, rev: str, path: str) -> tuple[list, list[str]] | None:
    """그 커밋의 파일에서 (심볼, 줄). 못 읽거나 못 풀면 None."""
    text = _git(root, "cat-file", "blob", f"{rev}:./{path}")
    if text is None:
        return None
    try:
        symbols, _ = langs.extract(text.encode(), langs.detect_lang(path), path)
    except Exception:
        return None
    return [s for s in symbols if s.kind != "module"], text.splitlines()


def _touched(root: Path, base: str, head: str, paths: list[str], symbols: list, lines: list[str]):
    """head 쪽에서 바뀐 줄을 품은 가장 안쪽 심볼들과, 어느 심볼에도 안 든 변경이 있는지."""
    patch = _git(root, "diff", "--relative", "-M", "--no-color", "--no-ext-diff", "--no-textconv",
                 "--unified=0", base, head, "--", *paths)
    if patch is None:
        return None
    hit, outside = {}, False
    for start, count in re.findall(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@", patch, re.M):
        start, count = int(start), int(count or 1)
        # 지우기만 한 덩어리는 start 줄과 그 다음 줄 사이다: 두 줄을 다 품은 심볼만 바뀐 것
        spans = [(n, n) for n in range(start, start + count)] if count else [(start, start + 1)]
        for first, last in spans:
            owners = [s for s in symbols if s.start_line <= first and s.end_line >= last]
            if owners:
                sym = min(owners, key=lambda s: s.end_line - s.start_line)
                hit[(sym.qualname, sym.start_line)] = sym
            elif not count or lines[first - 1].strip():
                outside = True
    return sorted(hit.values(), key=lambda s: s.start_line), outside


def _stale_files(conn, root: Path) -> set[str]:
    """색인한 뒤 내용이 달라진(또는 사라진) 파일. 이 파일들의 줄·선은 믿지 않는다."""
    stale = set()
    for row in conn.execute("SELECT path, mtime_ns, size FROM files"):
        try:
            st = (root / row["path"]).stat()
        except OSError:
            stale.add(row["path"])
            continue
        if (st.st_mtime_ns, st.st_size) != (row["mtime_ns"], row["size"]):
            stale.add(row["path"])
    return stale


def changes(root) -> dict:
    """HEAD 한 건을 첫 부모와 비교한 변경 심볼. git과 색인을 읽기만 한다."""
    root = Path(root)
    commit = _git(root, "cat-file", "commit", "HEAD")
    head = (_git(root, "rev-parse", "HEAD") or "").strip()
    if commit is None or not head:
        return {"available": False, "reason": "git"}
    header, _, message = commit.partition("\n\n")
    if re.search(r"^parent ", header, re.M):
        base = (_git(root, "rev-parse", "--verify", "HEAD^1") or "").strip()
        if not base:
            return {"available": False, "reason": "no-base"}  # shallow: 전부 새 파일로 보이게 하지 않는다
        diff_base = base
    else:
        base, diff_base = None, (_git(root, "hash-object", "-t", "tree", os.devnull) or "").strip()
    raw = _git(root, "diff", "--relative", "-M", "--name-status", "-z", diff_base, head)
    if raw is None:
        return {"available": False, "reason": "git"}

    fields, entries = iter(raw.split("\0")), []
    for status in fields:
        if status:
            old = next(fields)
            entries.append((status[0], old, next(fields) if status[0] in "RC" else old))

    conn, stale, indexed = None, set(), db_path(root).is_file()
    if indexed:
        try:
            conn = _connect(db_path(root))
            stale = _stale_files(conn, root)
        except sqlite3.Error:
            conn, indexed = None, False
    prefix = (_git(root, "rev-parse", "--show-prefix") or "").strip()
    # HEAD와 다른 작업 트리: 색인이 최신이어도 HEAD의 줄이 아니다 (git status는 저장소 최상위 기준 경로를 준다)
    stale |= {p[len(prefix):] for p in modified_files(root) if p.startswith(prefix)}

    files = []
    try:
        for status, old, path in entries[:MAX_CHANGED_FILES]:
            item = {"path": path, "old_path": old if old != path else None, "status": status,
                    "note": "", "symbols": [], "outside": False}
            files.append(item)
            if not langs.detect_lang(path) or (status != "A" and not langs.detect_lang(old)):
                item["note"] = "unsupported"
                continue
            new = None if status == "D" else _symbols_at(root, head, path)
            before = None if status == "A" else _symbols_at(root, diff_base, old)
            if (status != "D" and new is None) or (status != "A" and before is None):
                item["note"] = "unreadable"
                continue
            names = {s.qualname for s in new[0]} if new else set()
            old_names = {s.qualname for s in before[0]} if before else set()
            if new:
                touched = _touched(root, diff_base, head, [old, path], *new)
                if touched is None:
                    item["note"] = "unreadable"
                    continue
                item["outside"] = touched[1]
                if not indexed:
                    item["note"] = "no-index"
                elif path in stale:
                    item["note"] = "stale"
                for sym in touched[0]:
                    row = None
                    if not item["note"]:
                        row = conn.execute(
                            "SELECT id FROM symbols WHERE file=? AND qualname=? AND start_line=? AND kind<>'module'",
                            (path, sym.qualname, sym.start_line)).fetchone()
                    item["symbols"].append({
                        "name": sym.name, "qualname": sym.qualname, "line": sym.start_line,
                        "end_line": sym.end_line, "id": row["id"] if row else None,
                        "change": "changed" if sym.qualname in old_names else "added",
                    })
            for sym in before[0] if before else ():  # 지워졌거나 이름이 바뀐 것: 지금 노드에 잇지 않는다
                if sym.qualname not in names:
                    item["symbols"].append({"name": sym.name, "qualname": sym.qualname, "line": sym.start_line,
                                            "end_line": sym.end_line, "id": None, "change": "removed"})
    finally:
        if conn is not None:
            conn.close()

    origin = _github(_git(root, "remote", "get-url", "origin") or "")
    pushed = bool(origin and _git(root, "for-each-ref", "--count=1", "--contains", head, "refs/remotes/origin"))
    return {
        "available": True, "head": head, "base": base, "subject": message.split("\n", 1)[0],
        "files": files, "total_files": len(entries), "indexed": indexed, "stale": sorted(stale),
        # 고정 SHA 링크: 로컬 기록에서 origin에 있다고 확인된 커밋만(fetch하지 않는다)
        "web": origin if pushed else None, "prefix": prefix,
        "unpushed": bool(origin) and not pushed,
    }


# ---------- 화면 ----------

def render_page() -> bytes:
    """한 장짜리 화면. 왼쪽 그래프는 심볼을 고르는 곳, 오른쪽은 에이전트가 받는 팩. 데이터는 `/api/*`에서 받는다."""
    # 앞단(atlaas 중계·Cloudflare·브라우저)이 예전 JS/CSS를 쥐고 있지 않게, 내용이 바뀌면 주소도 바뀐다
    v = hashlib.sha1(b"".join((STATIC_DIR / n).read_bytes() for n in ("ctxmap.js", "ctxmap.css"))).hexdigest()[:10]
    return """<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light"><title>ctxmap</title>
<link rel="stylesheet" href="/static/ctxmap.css?v=__V__"><script src="/static/ctxmap.js?v=__V__" defer></script></head>
<body>
<svg width="0" height="0" aria-hidden="true" style="position:absolute">
<symbol id="i-file" viewBox="0 0 24 24"><path d="M5 3h9l5 5v13H5zM14 3v6h5"/></symbol>
<symbol id="i-copy" viewBox="0 0 24 24"><path d="M9 9h11v12H9zM15 6V3H4v12h2"/></symbol>
<symbol id="i-next" viewBox="0 0 24 24"><path d="m9 6 6 6-6 6"/></symbol>
</svg>
<header class="top">
<b class="mark"><svg viewBox="0 0 24 24" class="icon" aria-hidden="true">
<path d="M5 6L19 19M5 18L19 5"/><g fill="currentColor" stroke="none">
<circle cx="5" cy="6" r="2.7"/><circle cx="5" cy="18" r="2.7"/><circle cx="12" cy="12" r="2.7"/>
<circle cx="19" cy="5" r="2.7"/><circle cx="19" cy="19" r="2.7"/></g></svg>ctxmap</b>
<select id="repo" aria-label="저장소"></select>
<label class="search"><svg class="icon" aria-hidden="true" viewBox="0 0 24 24"><circle cx="10" cy="10" r="7"/><path d="m15 15 6 6"/></svg>
<input id="q" type="search" placeholder="심볼 검색" aria-label="심볼 검색, Enter로 이동" autocomplete="off" spellcheck="false">
<kbd id="match">/</kbd></label>
<button type="button" id="recent" aria-pressed="false"><svg class="icon" aria-hidden="true" viewBox="0 0 24 24">
<path d="M4 6a9 9 0 1 1-1 9M3 2v5h5M12 7v5l4 2"/></svg>최근 커밋</button>
</header>
<main>
<section class="stage">
<canvas id="graph" aria-label="심볼 그래프. 노드를 누르면 해당 심볼의 팩이 열립니다"></canvas>
<p class="hint" id="hint">불러오는 중…</p>
<div class="zoom">
<button type="button" id="out" aria-label="축소">−</button><span id="scale">100%</span>
<button type="button" id="in" aria-label="확대">+</button>
<button type="button" id="fit" aria-label="전체 보기"><svg class="icon" aria-hidden="true" viewBox="0 0 24 24">
<path d="M3 8V3h5M16 3h5v5M3 16v5h5M16 21h5v-5"/></svg></button>
</div>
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
        pin = {int(i) for i in (query.get("pin") or [""])[0].split(",") if i.isdecimal()}
        payload = graph(root, max(4, min(400, max_nodes)), modified_files(root), pin)
        payload.update(repo=repo["name"], display=repo["display"])
        return self._json(payload)

    def _pack(self, query):
        wanted = (query.get("repo") or [""])[0]
        repo = next((r for r in discover(self.server.root) if r["name"] == wanted), None)
        if repo is None:
            return self._json({"available": False, "reason": "unknown"})
        if (query.get("view") or [""])[0] == "changes":  # 앞단 중계가 아는 경로가 세 개뿐이라 pack에 싣는다
            return self._json(changes(Path(repo["path"])))
        try:
            budget = int((query.get("budget") or [0])[0])
        except ValueError:
            budget = 0
        return self._json(pack(Path(repo["path"]), (query.get("target") or [""])[0].strip(), budget))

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
