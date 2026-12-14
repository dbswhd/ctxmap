"""Query layer: turn the index into the two payloads `map` and `focus` render.

A payload is `{title, sections: [(name, text)], ...meta}`.  Sections are ordered
by priority (most valuable first); `render.fit` drops from the end until the
token budget is met, so a tight budget keeps the source body, then depth-1
neighbours, then tests, then depth-2 context.
"""
from __future__ import annotations

import re
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from . import gitx, langs, store
from .render import count_tokens

MAX_SOURCE_LINES = 140
SNIPPET_LINES = 12  # body head shown for a downstream definition when the budget has room
WHOLE_FILE_LINES = 120  # a file focus this short sends the file, not a pack of core symbols
FILE_HEAD_LINES = 60   # ... and a symbol-less file too long for that sends this many lines
_ALIAS_CHAIN = 3       # re-export hops `pkg/__init__.py` may stand between a call and its definition
_request_cache: ContextVar[dict | None] = ContextVar("request_cache", default=None)


@contextmanager
def request_cache():
    token = _request_cache.set({})
    try:
        yield
    finally:
        _request_cache.reset(token)


def read_lines(root: str | Path, rel: str) -> list[str]:
    key = ("lines", str(root), rel)
    cache = _request_cache.get()
    if cache is not None and key in cache:
        return cache[key]
    try:
        path = Path(root).resolve()
        store.source_stat(path, rel)
        lines = (path / rel).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    if cache is not None:
        cache[key] = lines
    return lines


def numbered(lines: list[str], start: int, end: int, width: int | None = None) -> str:
    """1-based inclusive slice with line numbers (matches what an editor shows).

    The gutter is as wide as the file's own last line, not a fixed five columns:
    a fixed width costs two characters a line on every pack under 1,000 lines,
    while the file's own width keeps every block of one output aligned.
    """
    start = max(1, start)
    end = min(len(lines), end)
    if end < start:
        return ""
    if width is None:
        width = max(2, len(str(len(lines))))
    return "\n".join(f"{i:>{width}}| {lines[i - 1]}" for i in range(start, end + 1))


def body_snippet(root: str | Path, definition: dict, max_lines: int = SNIPPET_LINES) -> str:
    """First `max_lines` lines of a definition, signature line included."""
    if not definition:
        return ""
    lines = read_lines(root, definition["file"])
    start = max(1, int(definition["start_line"]))
    end = min(int(definition["end_line"]), start + max_lines - 1)
    if end < start or not lines:
        return ""
    return numbered(lines, start, end)


def budget_left(budget: int | None, title: str, subtitle: str, sections: list[tuple[str, str]],
                reserve: int = 60) -> int | None:
    """Tokens still free after `sections` are laid out; None when no budget was given.

    Payload builders use this to decide whether a body snippet can ride along:
    too big and the whole section would be dropped by `render.fit`, so a tight
    budget keeps the cheap line-number form instead.
    """
    if not budget:
        return None
    used = count_tokens(title) + count_tokens(subtitle)
    for _, text in sections:
        used += count_tokens(text) + 1
    return budget - used - reserve


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("s" if n != 1 else "")


def _is_test_file(path: str) -> bool:
    return langs.is_test_path(path)


def _imports(conn: sqlite3.Connection, caller_file: str) -> set[str]:
    """Use the file and source indexes instead of loading every import in the repository."""
    cache = _request_cache.get()
    key = ("imports", conn, caller_file)
    if cache is not None and key in cache:
        return cache[key]
    modules = {r[0] for r in conn.execute(
        "SELECT e.dst_name FROM symbols s JOIN edges e ON s.id=e.src_id"
        " WHERE s.file=? AND e.kind='imports'", (caller_file,),
    )}
    if cache is not None:
        cache[key] = modules
    return modules


def _import_related(conn: sqlite3.Connection, caller_file: str, target_file: str) -> bool:
    """Heuristic: does `caller_file` import the module that defines the target?

    Cuts the biggest source of name-level false positives (every `db.execute(...)`
    looking like a call to a function named `execute`).
    """
    if caller_file == target_file:
        return True
    if caller_file.endswith(".swift") and target_file.endswith(".swift"):
        # shortcut: one Swift target sees every file without an import; treat the repo as one module
        # until targets are read from Package.swift / the Xcode project.
        return True
    tq = langs.module_qual(target_file)
    tl = tq.rsplit(".", 1)[-1]
    for d in _imports(conn, caller_file):
        if d.startswith(".") and caller_file.endswith((".py", ".pyi")):
            # Relative imports carry a package identity. A leaf-name match here
            # would also admit other/query.py for "from . import query".
            if not d.strip("."):
                continue
            path = langs._resolve_py_module(d, caller_file)
            if path:
                module = path.replace("/", ".").replace("-", "_")
                if tq == module or tq.startswith(module + "."):
                    return True
                continue
        if d == tq or d.rsplit(".", 1)[-1] == tl or tq.startswith(d + ".") or d.startswith(tq + "."):
            return True
    return False


def _support(conn: sqlite3.Connection, name: str, file: str) -> int:
    """How many distinct files call `name` while also importing `file`'s module."""
    return sum(
        1 for r in conn.execute(
            "SELECT DISTINCT s.file FROM edges e JOIN symbols s ON s.id=e.src_id"
            " WHERE e.kind='calls' AND e.dst_name=?", (name,)
        ) if r[0] != file and _import_related(conn, r[0], file)
    )


def _row(r) -> dict:
    return {k: r[k] for k in r.keys()}


# --------------------------------------------------------------------------- #
# plumbing filter - a downstream body that is only a helper is noise
# --------------------------------------------------------------------------- #
UTIL_FILES = 5            # a name called from this many production files is a hub
UTIL_CALLERS = 8          # ... or from this many production call sites
UTIL_IMPOSTOR_RATIO = 2.0  # name-level callers per caller that actually imports the definition
_PLUMBING_STEMS = {
    "util", "utils", "helper", "helpers", "common", "commons", "shared", "misc",
    "fsutil", "fileutil", "io", "paths", "config", "configs", "settings", "retry",
    "constants", "types", "errors", "log", "logging", "decorators",
}


def plumbing_module(path: str) -> bool:
    """Does `path` name a grab-bag module (`utils.py`, `fsutil.py`, `config.py`, ...)?

    A module named after its role rather than a domain object exists to be
    called from everywhere, so the body of what it defines rarely answers the
    question a downstream section is asked.
    """
    stem = path.rsplit("/", 1)[-1].rsplit(".", 1)[0].lower()
    return stem in _PLUMBING_STEMS or stem.endswith(("_util", "_utils", "_helpers", "_common", "_config"))


def call_fanout(conn: sqlite3.Connection, name: str, definition_file: str) -> dict:
    """Production callers of `name`: name-level, and restricted to real importers.

    The gap between the two counts is the impostor count. A name like
    `read_text`, `resolve` or `strip` is also a method on `Path`/`str`/whatever,
    so most name-level "callers" are not this definition at all - which is itself
    the signal that the name is generic and the definition is plumbing, while
    `parse` or `Node.walk` are called by the code that really imports them.
    """
    cache = _request_cache.get()
    key = ("fanout", conn, name, definition_file)
    if cache is not None and key in cache:
        return cache[key]
    files: set[str] = set()
    sites: set[int] = set()
    related_sites: set[int] = set()
    for src_id, file in conn.execute(
        "SELECT DISTINCT e.src_id, s.file FROM edges e JOIN symbols s ON s.id = e.src_id"
        " WHERE e.kind = 'calls' AND e.dst_name = ?",
        (name,),
    ):
        if _is_test_file(file):
            continue
        files.add(file)
        sites.add(src_id)
        if _import_related(conn, file, definition_file):
            related_sites.add(src_id)
    fan = {
        "files": len(files),
        "callers": len(sites),
        "related_callers": len(related_sites),
    }
    if cache is not None:
        cache[key] = fan
    return fan


def util_reason(conn: sqlite3.Connection, definition: dict) -> str | None:
    """Why a downstream definition's body is plumbing, or None when it is the flow.

    Two ways in, both cheap and both about being called, not about the code:

    * a plumbing module (`utils.py`, `fsutil.py`, `config.py` ...) - the body of
      `read_text` or `AppConfig.resolve` is the same helper whatever the query;
    * a high-frequency hub (>= 5 production files or >= 8 call sites) whose name
      is generic - most of those callers turn out to be a same-named method on
      another type (`Path.read_text`, `Path.resolve`), so the name says nothing
      about this flow. A distinctive function called from many files is left
      alone: `parse` and `Node.walk` in a DOM module are the chain a `find` was
      asked to follow.
    """
    if not definition:
        return None
    if plumbing_module(definition["file"]):
        return "util module"
    fan = call_fanout(conn, definition["name"], definition["file"])
    if fan["files"] < UTIL_FILES and fan["callers"] < UTIL_CALLERS:
        return None
    related = fan["related_callers"]
    if related and fan["callers"] / related < UTIL_IMPOSTOR_RATIO:
        return None
    return f"hub, {_plural(fan['files'], 'file')}"


# --------------------------------------------------------------------------- #
# map
# --------------------------------------------------------------------------- #
_ENTRY_NAMES = {"main", "cli", "app", "serve", "manage"}
_ENTRY_STEMS = {"main", "cli", "app", "__main__", "manage", "server", "run"}
_SWIFT_APP_RX = re.compile(r"\bstruct\s+\w+\s*:\s*(?:SwiftUI\.)?App\b")
WORKING_BOOST = 2.0  # hub weight added for a definition in a file `git status` reports


def entry_points(conn: sqlite3.Connection, limit: int = 6) -> list[dict]:
    guarded = {r[0][len("entry:"):] for r in conn.execute("SELECT key FROM meta WHERE key LIKE 'entry:%'")}
    rows = [_row(r) for r in conn.execute(
        "SELECT id, file, name, qualname, kind, start_line, end_line, sig FROM symbols WHERE kind<>'module'"
    )] + [_row(r) for r in conn.execute(
        "SELECT id, file, name, qualname, kind, start_line, end_line, sig FROM symbols WHERE kind='module'"
    )]
    scored: list[tuple[int, dict]] = []
    for r in rows:
        if _is_test_file(r["file"]):
            continue
        base = r["file"].rsplit("/", 1)[-1]
        stem = base.rsplit(".", 1)[0]
        score = 0
        if r["kind"] == "module":
            if base == "__main__.py":
                score += 5
            if r["file"] in guarded:
                score += 3
        elif r["kind"] == "function" and r["name"] in _ENTRY_NAMES:
            if r["file"] in guarded:
                score += 5
            if stem in _ENTRY_STEMS:
                score += 2
            if "/" not in r["file"]:
                score += 1
        elif r["kind"] == "class" and _SWIFT_APP_RX.search(r["sig"] or ""):
            score += 5  # `@main struct StudyApp: App` - SwiftUI's entry point
        elif r["kind"] == "class" and stem in _ENTRY_STEMS and "/" not in r["file"]:
            score += 1
        if score:
            scored.append((score, r))
    scored.sort(key=lambda x: (-x[0], len(x[1]["file"]), x[1]["start_line"]))
    seen: set[str] = set()
    out = []
    for _, r in scored:
        if r["file"] in seen:
            continue
        seen.add(r["file"])
        out.append(r)
        if len(out) >= limit:
            break
    return out


def hubs(conn: sqlite3.Connection, limit: int = 6,
         working: set[str] | frozenset[str] = frozenset()) -> list[dict]:
    """Most cross-file-called symbols; `files` counts caller files other than the definition's.

    Noise control: test callers are ignored, callers must be in the same
    language as the definition (kills `el.contains()` vs a Python `contains`),
    and short generic names defined in many places (`get`, `all`, `set`) are
    skipped when they score worse than a specific name.

    `working` holds the files currently under edit (`git status`); a hub defined
    there gets a weight boost so the area being worked on surfaces first.
    """
    tests = [r[0] for r in conn.execute("SELECT path FROM files") if _is_test_file(r[0])]
    skip, params = "", []
    if tests:
        skip = " AND s.file NOT IN (%s)" % ",".join("?" * len(tests))
        params = list(tests)
    rows = [
        _row(r) for r in conn.execute(
            f"""
            SELECT e.dst_name AS name,
                   COUNT(DISTINCT e.src_id) AS callers,
                   COUNT(*) AS refs,
                   (SELECT s2.file FROM symbols s2
                     WHERE s2.name = e.dst_name AND s2.kind <> 'module'
                     ORDER BY length(s2.qualname), s2.file LIMIT 1) AS def_file,
                   (SELECT s2.start_line FROM symbols s2
                     WHERE s2.name = e.dst_name AND s2.kind <> 'module'
                     ORDER BY length(s2.qualname), s2.file LIMIT 1) AS line,
                   (SELECT COUNT(*) FROM symbols s3
                     WHERE s3.name = e.dst_name AND s3.kind <> 'module') AS defs
            FROM edges e JOIN symbols s ON s.id = e.src_id
            WHERE e.kind IN ('calls', 'inherits'){skip}
            GROUP BY e.dst_name
            HAVING callers >= 2
            ORDER BY COUNT(DISTINCT s.file) DESC, callers DESC, refs DESC
            LIMIT 80
            """,
            params,
        )
        if r["def_file"]
    ]
    if not rows:
        return []
    names = [r["name"] for r in rows]
    marks = ",".join("?" * len(names))
    callers_by_name: dict[str, set[str]] = {}
    for dst, file in conn.execute(
        f"""
        SELECT e.dst_name, s.file FROM edges e JOIN symbols s ON s.id = e.src_id
        WHERE e.kind IN ('calls', 'inherits') AND e.dst_name IN ({marks}){skip}
        """,
        (*names, *params),
    ):
        callers_by_name.setdefault(dst, set()).add(file)

    scored = []
    for r in rows:
        if _is_test_file(r["def_file"]):
            continue  # a test helper (`Fake.next`) is never what the repo is built around
        def_lang = langs.detect_lang(r["def_file"])
        files = {
            f for f in callers_by_name.get(r["name"], ())
            if langs.detect_lang(f) == def_lang and _import_related(conn, f, r["def_file"])
        }
        if not files:
            continue
        specific = r["defs"] < 3 or len(r["name"]) > 7
        cross = files - {r["def_file"]}  # a helper only its own file calls is not a hub of the repo
        scored.append({**r, "files": len(cross), "specific": specific, "working": r["def_file"] in working})
    scored.sort(key=lambda r: (
        not r["files"],  # same-file-only names last: they fill a small repo's list, never lead it
        not r["specific"],
        -(r["files"] + (WORKING_BOOST if r["working"] else 0)),
        -r["callers"],
        len(r["name"]),
    ))
    return scored[:limit]


def modules(conn: sqlite3.Connection, limit: int = 7) -> list[dict]:
    sym_by_file = {r[0]: r[1] for r in conn.execute(
        "SELECT file, COUNT(*) FROM symbols WHERE kind <> 'module' GROUP BY file"
    )}
    edge_by_file = {r[0]: r[1] for r in conn.execute(
        "SELECT s.file, COUNT(*) FROM edges e JOIN symbols s ON s.id = e.src_id GROUP BY s.file"
    )}
    groups: dict[str, dict] = {}
    for (path,) in conn.execute("SELECT path FROM files"):
        key = path.split("/", 1)[0] if "/" in path else "(root)"
        if key not in groups:
            groups[key] = {"name": key, "files": 0, "symbols": 0, "edges": 0}
        g = groups[key]
        g["files"] += 1
        g["symbols"] += sym_by_file.get(path, 0)
        g["edges"] += edge_by_file.get(path, 0)
    return sorted(groups.values(), key=lambda g: (-g["symbols"], -g["files"]))[:limit]


# Source files ctxmap has no parser for: worth one line, or a Go service looks like its Python client.
_OTHER_SOURCE = {
    ".go", ".rs", ".java", ".kt", ".kts", ".scala", ".c", ".h", ".cc", ".cpp", ".hpp",
    ".m", ".mm", ".cs", ".rb", ".php", ".dart", ".lua", ".ex", ".exs", ".vue", ".svelte",
}


def unindexed(root: Path) -> list[tuple[str, int]]:
    """(extension, file count) for tracked source files no parser reads, most first."""
    counts: dict[str, int] = {}
    for path in store.tracked_files(root):
        ext = Path(path).suffix.lower()
        if ext in _OTHER_SOURCE and not store.vendored(path):
            counts[ext.lstrip(".")] = counts.get(ext.lstrip("."), 0) + 1
    return sorted(counts.items(), key=lambda kv: -kv[1])


@request_cache()  # `hubs` asks `_imports` once per candidate: without the cache, 500 table scans
def map_payload(root: str | Path, conn: sqlite3.Connection, counts: dict, check: dict) -> dict:
    root = Path(root).resolve()
    name = root.name
    h = gitx.head(root)
    title = (
        f"# ctxmap map · {name} · {counts['files']} files · {counts['symbols']} symbols · {counts['edges']} edges"
    )
    sub = f"root {root}" + (f" · HEAD {h[0]} {h[1]}" if h[0] else "")
    sections: list[tuple[str, str]] = []

    wt = gitx.working_tree(root)
    wt_code = [f for f in wt["files"] if langs.detect_lang(f["path"])]
    if wt_code:
        sections.append(("working tree", _working_tree_section(conn, wt, wt_code)))

    eps = entry_points(conn)
    if eps:
        out = []
        for r in eps:
            loc = f"{r['file']}:{r['start_line']}"
            label = "module" if r["kind"] == "module" else r["sig"]
            out.append(f"  {loc:<46} {label}")
        sections.append(("entry points", "## Entry points\n" + "\n".join(out)))

    hb = hubs(conn, working={f["path"] for f in wt_code if not f["deleted"]})
    if hb:
        out = []
        for r in hb:
            tag = f" ({r['defs']} defs)" if r["defs"] > 1 else ""
            touched = " · editing" if r.get("working") else ""
            out.append(
                f"  {r['name']:<26} {r['def_file']}:{r['line']}"
                f"  ← {_plural(r['files'], 'other file') if r['files'] else 'its own file only'}"
                f" · {r['callers']} calls{tag}{touched}"
            )
        sections.append(("hubs", "## Hubs (most called, name-level)\n" + "\n".join(out)))

    md = modules(conn)
    if md:
        out = [
            f"  {m['name']:<22} {m['files']:>3} file{' ' if m['files'] == 1 else 's'} "
            f"{m['symbols']:>4} symbols  {m['edges']:>5} edges"
            for m in md
        ]
        sections.append(("modules", "## Modules\n" + "\n".join(out)))

    skipped = unindexed(root)
    if skipped:
        listed = " · ".join(f"{ext} {n}" for ext, n in skipped[:4])
        sections.append(("not indexed", f"## Not indexed (no parser)\n  {listed}  - read these with rg / Read"))

    rc = gitx.recent_files(root, 5)
    if rc:
        out = []
        for c in rc:
            files = ", ".join(c["files"][:3]) + (" …" if c["n_files"] > 3 else "")
            out.append(f"  {c['hash']} {c['date']} {c['subject'][:60]}\n      {files}")
        sections.append(("recent commits", "## Recent commits\n" + "\n".join(out)))

    footer = (
        f"\n[index] incremental check {check['total_ms']:.1f}ms"
        f" · changed {check['changed']} · parse {check['parse_ms']:.1f}ms"
    )
    payload = {"title": title, "subtitle": sub, "sections": sections, "footer": footer, "kind": "map"}
    payload["working"] = {
        "files": len(wt_code),
        "non_code": len(wt["files"]) - len(wt_code),
        "insertions": sum(f["added"] for f in wt_code),
        "deletions": sum(f["removed"] for f in wt_code),
    }
    return payload


WT_MAX = 10
_WT_ORDER = {"M": 0, "A": 1, "R": 2, "C": 3, "??": 4, "UU": 5, "D": 6}


def _working_tree_section(conn: sqlite3.Connection, wt: dict, code: list[dict]) -> str:
    """The files `git status` calls dirty, ordered by state and churn.

    This is the first section of the map on purpose: when a file is half edited,
    the useful question is "what am I in the middle of", not "what is the
    architecture" - and a map cut short by the budget keeps this section.
    """
    syms = {r[0]: r[1] for r in conn.execute(
        "SELECT file, COUNT(*) FROM symbols WHERE kind<>'module' GROUP BY file"
    )}
    rows = sorted(code, key=lambda f: (
        _WT_ORDER.get(f["status"], 9), -(f["added"] + f["removed"]), f["path"]
    ))
    lines = []
    for f in rows[:WT_MAX]:
        churn = f"+{f['added']} −{f['removed']}" if (f["added"] or f["removed"]) else (
            "untracked" if f["untracked"] else ""
        )
        n = syms.get(f["path"])
        sym = _plural(n, "symbol") if n is not None else ("deleted" if f["deleted"] else "not indexed")
        lines.append(f"  {f['status']:<2} {f['path']:<40} {churn:<12} {sym}")
    if len(rows) > WT_MAX:
        lines.append(f"  … {len(rows) - WT_MAX} more changed code files")
    untracked = sum(1 for f in code if f["untracked"])
    head = (
        f"## Working tree ({_plural(len(code), 'code file')} changed"
        f" · +{sum(f['added'] for f in code)} −{sum(f['removed'] for f in code)}"
        + (f" · {untracked} untracked" if untracked else "")
        + " · git status)"
    )
    non_code = [f["path"] for f in wt["files"] if not langs.detect_lang(f["path"])]
    if non_code:
        shown = ", ".join(non_code[:4]) + (" …" if len(non_code) > 4 else "")
        lines.append(f"  (+{_plural(len(non_code), 'non-code change')}: {shown})")
    return head + "\n" + "\n".join(lines)


# --------------------------------------------------------------------------- #
# focus
# --------------------------------------------------------------------------- #
def resolve(conn: sqlite3.Connection, target: str) -> tuple[str, object, list[dict]]:
    t = target.strip().replace("\\", "/")
    files = [r[0] for r in conn.execute("SELECT path FROM files")]
    if t in files:
        return "file", t, []
    hits = [f for f in files if f.endswith("/" + t)]
    if hits:
        return "file", hits[0], [{"path": h} for h in hits[1:5]]

    def rank(rows):
        rows = sorted(rows, key=lambda r: (_is_test_file(r["file"]), len(r["qualname"]), r["file"]))
        if len(rows) > 1:  # prefer the definition that the name's callers actually import
            head = rows[:6]
            head.sort(key=lambda r: (-_support(conn, r["name"], r["file"]), _is_test_file(r["file"]), len(r["qualname"])))
            rows = head + rows[6:]
        return rows

    rows = rank([_row(r) for r in conn.execute(
        "SELECT * FROM symbols WHERE name=? AND kind<>'module'", (t,))])
    if not rows:
        rows = rank([_row(r) for r in conn.execute(
            "SELECT * FROM symbols WHERE qualname=? AND kind<>'module'", (t,))])
    if not rows:
        rows = rank([_row(r) for r in conn.execute(
            "SELECT * FROM symbols WHERE (qualname LIKE ? OR qualname LIKE ?) AND kind<>'module' LIMIT 40",
            (f"%.{t}", f"{t}.%"))])
    if not rows:
        rows = rank([_row(r) for r in conn.execute(
            "SELECT * FROM symbols WHERE name LIKE ? AND kind<>'module' LIMIT 40", (f"%{t}%",))])
    if not rows:
        return "missing", None, []
    return "symbol", rows[0], rows[1:6]


def _def_of(conn: sqlite3.Connection, name: str, prefer_file: str, member: bool = False) -> dict | None:
    rows = [_row(r) for r in conn.execute(
        "SELECT * FROM symbols WHERE name=? AND kind<>'module' LIMIT 20", (name,))]
    if not rows:
        return None
    rows.sort(key=lambda r: (r["file"] != prefer_file, _is_test_file(r["file"]), len(r["qualname"])))
    if rows[0]["file"] != prefer_file and len(rows) > 1:
        head = rows[:5]
        head.sort(key=lambda r: (r["file"] != prefer_file, -_support(conn, r["name"], r["file"]), len(r["qualname"])))
        rows = head + rows[5:]
    return langs.pick_definition(rows, prefer_file, member=member)


def _alias_module_file(conn: sqlite3.Connection, module: str, family: str) -> str | None:
    """The one file a module path names (`pkg/sub` -> `pkg/sub.py` / `pkg/sub/__init__.py`)."""
    if family == "python":
        paths = [module + ext for ext in (".py", ".pyi", "/__init__.py", "/__init__.pyi")]
    elif langs.detect_lang(module):
        paths = [module] if langs.family(module) == family else []
    else:
        paths = [module + suffix + ext for suffix in ("", "/index")
                 for ext, lang in langs.LANG_BY_EXT.items() if lang != "python"]
    if not paths:
        return None
    placeholders = ",".join("?" * len(paths))
    files = conn.execute(f"SELECT path FROM files WHERE path IN ({placeholders})", paths).fetchall()
    return files[0][0] if len(files) == 1 else None


def _alias_kind_filter(conn: sqlite3.Connection, alias: str = "e") -> str:
    """SQL guard that keeps import bindings out of a `calls` question.

    Empty on an index from before v6, where every `alias_calls` row was a call and the column
    does not exist yet - the viewer reads an old index read-only until a CLI call migrates it.
    """
    return f" AND {alias}.kind='calls'" if store.alias_kind_column(conn) else ""


def _alias_definition(conn: sqlite3.Connection, name: str, module: str, family: str,
                      hops: int = _ALIAS_CHAIN, seen: frozenset[str] = frozenset()) -> dict | None:
    """The definition a name imported `from module` ends up at, following re-exports.

    A package's `__init__.py` usually holds no definition of its own: it says `from .sub import
    fn`, and that statement is the only record of where `fn` really lives.  So when the module
    has no definition of the name, an unambiguous `from ... import name` there sends the lookup
    one hop further (`kind='imports'` rows).  Only a single distinct source is followed - two
    modules exporting the same name under it make the name say nothing - the chain stops after
    `_ALIAS_CHAIN` hops, and a file already visited ends it, so a circular re-export cannot loop.
    """
    file = _alias_module_file(conn, module, family)
    if file is None or file in seen:
        return None
    defs = conn.execute(
        "SELECT * FROM symbols WHERE file=? AND qualname=? AND kind<>'module' LIMIT 2",
        (file, name),
    ).fetchall()
    if len(defs) == 1:
        return _row(defs[0])
    if defs or hops <= 0 or not store.alias_kind_column(conn):
        return None
    sources = {
        row[0] for row in conn.execute(
            "SELECT a.dst_module FROM alias_calls a JOIN symbols s ON s.id=a.src_id"
            " WHERE s.file=? AND s.kind='module' AND a.kind='imports' AND a.dst_name=?",
            (file, name),
        )
    }
    if len(sources) != 1:
        return None
    return _alias_definition(conn, name, sources.pop(), family, hops - 1, seen | {file})


def _alias_callers(conn: sqlite3.Connection, symbol: dict) -> list[dict]:
    name, file = symbol["name"], symbol["file"]
    if symbol["qualname"] != name or symbol["kind"] == "module" or not store.has_alias_index(conn):
        return []
    rows = conn.execute(
        "SELECT e.line AS call_line, e.dst_module, s.id, s.file, s.name, s.qualname,"
        " s.kind, s.start_line, s.end_line, s.sig"
        " FROM alias_calls e JOIN symbols s ON s.id=e.src_id"
        " WHERE e.dst_name=? AND s.id<>?" + _alias_kind_filter(conn) +
        " ORDER BY s.file, e.line",
        (name, symbol["id"]),
    ).fetchall()
    destination = langs.family(file)
    resolved = {}
    out = []
    for row in rows:
        if langs.family(row["file"]) != destination:
            continue
        module = row["dst_module"]
        if module not in resolved:
            definition = _alias_definition(conn, name, module, destination)
            resolved[module] = definition is not None and definition["id"] == symbol["id"]
        if resolved[module]:
            out.append({**_row(row), "import_alias": True})
    return out


def _callers(conn: sqlite3.Connection, name: str, skip_id: int | None, exclude_tests: bool = True,
             prefer_file: str | None = None, strict: bool = False, stats: dict | None = None) -> list[dict]:
    rows = [_row(r) for r in conn.execute(
        """
        SELECT e.line AS call_line, s.*, e.*
        FROM edges e JOIN symbols s ON s.id = e.src_id
        WHERE e.kind = 'calls' AND e.dst_name = ? AND (? IS NULL OR s.id <> ?)
        ORDER BY s.file, e.line
        """,
        (name, skip_id, skip_id),
    )]
    target = conn.execute("SELECT * FROM symbols WHERE id=?", (skip_id,)).fetchone() if skip_id else None
    explicit = _alias_callers(conn, _row(target)) if target is not None else []
    method = target is not None and "." in target["qualname"]
    defs = [_row(r) for r in conn.execute(
        "SELECT * FROM symbols WHERE name=? AND kind<>'module' ORDER BY file, start_line, id", (name,),
    )] if method else []
    out, seen, dropped = [], {}, {}
    for r in explicit + rows:
        if exclude_tests and _is_test_file(r["file"]):
            continue
        if strict and prefer_file and not r.get("import_alias") and not _import_related(conn, r["file"], prefer_file):
            dropped.setdefault(r["id"], r)
            continue
        if method and not r.get("import_alias"):
            resolved = langs.pick_definition(defs, r["file"], r["qualname"], member=bool(r.get("member")),
                                             owner=r.get("owner") or "")
            if resolved is None or resolved["id"] != target["id"]:
                dropped.setdefault(r["id"], r)
                continue
        # Group only after resolving each receiver. One function can call
        # two different methods with the same name on separate lines.
        if r["id"] not in seen:
            seen[r["id"]] = set()
            out.append(r)
        seen[r["id"]].add(r["call_line"])
    for row in out:
        row["call_lines"] = sorted(seen[row["id"]])
    if stats is not None:
        rejected = [row for key, row in dropped.items() if key not in seen and not _is_test_file(row["file"])]
        stats["name_only"] = stats.get("name_only", 0) + len(rejected)
        if "candidates" in stats:
            stats["candidates"].extend(rejected)
    if prefer_file:
        want = langs.detect_lang(prefer_file)
        out.sort(key=lambda r: (not r.get("import_alias"), langs.detect_lang(r["file"]) != want,
                                r["file"], r["call_line"]))
    return out


def _callees(conn: sqlite3.Connection, src_id: int) -> list[dict]:
    sql = ("SELECT dst_name AS name, MIN(line) AS line, {member} AS member FROM edges"
           " WHERE src_id=? AND kind='calls' GROUP BY dst_name ORDER BY line")
    try:
        rows = conn.execute(sql.format(member="MIN(member)"), (src_id,))
    except sqlite3.OperationalError as exc:
        if str(exc) != "no such column: member":
            raise
        # The viewer can read an old index before a CLI or MCP call upgrades it.
        rows = conn.execute(sql.format(member="0"), (src_id,))
    out = [_row(row) for row in rows]
    if store.has_alias_index(conn):
        for row in conn.execute(
            "SELECT e.dst_name, e.dst_module, MIN(e.line), s.file FROM alias_calls e "
            "JOIN symbols s ON s.id=e.src_id WHERE e.src_id=?"
            + _alias_kind_filter(conn) +
            " GROUP BY e.dst_name, e.dst_module",
            (src_id,),
        ):
            name, module, line, file = row
            definition = _alias_definition(conn, name, module, langs.family(file))
            if definition:
                out.append({"name": name, "line": line, "member": False, "definition": definition})
        out.sort(key=lambda call: call["line"])
    return out


def _callee_definition(conn: sqlite3.Connection, call: dict, prefer_file: str) -> dict | None:
    return call.get("definition") or _def_of(conn, call["name"], prefer_file, call["member"])


def _tests(conn: sqlite3.Connection, name: str, limit: int = 4) -> list[dict]:
    rows = [_row(r) for r in conn.execute(
        """
        SELECT s.id, s.file, s.name, s.qualname, s.start_line, s.end_line, MIN(e.line) AS call_line
        FROM edges e JOIN symbols s ON s.id = e.src_id
        WHERE e.kind = 'tests' AND e.dst_name = ?
        GROUP BY s.id
        ORDER BY s.file, s.start_line LIMIT ?
        """,
        (name, limit),
    )]
    return rows


def _callers_up(conn: sqlite3.Connection, sym: dict, depth: int = 2,
                per_level: int = 10) -> list[tuple[dict, int]]:
    """Non-test callers up to `depth` hops up, as (caller, hop) pairs.

    A method borrows its class's callers at hop 1: `parse()` calling `Tree(...)`
    is what makes the parser run its `handle_starttag`, so for the purpose of
    finding the tests that exercise a handler, constructing the class is a call
    to the handler.
    """
    seen = {sym["id"]}
    frontier: list[dict] = [sym]
    if "." in sym.get("qualname", ""):
        class_name = sym["qualname"].rsplit(".", 1)[0]
        row = conn.execute(
            "SELECT * FROM symbols WHERE qualname=? AND kind='class'", (class_name,)
        ).fetchone()
        if row is not None:
            alias = _row(row)
            seen.add(alias["id"])
            frontier.append(alias)
    out: list[tuple[dict, int]] = []
    for hop in range(1, depth + 1):
        nxt: list[dict] = []
        for node in frontier:
            for caller in _callers(conn, node["name"], node["id"], exclude_tests=True):
                if caller["id"] in seen:
                    continue
                seen.add(caller["id"])
                out.append((caller, hop))
                nxt.append(caller)
        frontier = nxt[:per_level]
        if not frontier:
            break
    return out[: per_level * depth]


def tests_for(conn: sqlite3.Connection, sym: dict, limit: int = 6,
              max_distance: int = 3) -> list[dict]:
    """Tests that reach `sym`, closest first.

    distance 1 - the test calls the symbol directly;
    distance n - the test calls a function n-1 hops above the symbol
    (for a method, its class's callers count as one hop).  Direct tests always
    come first, so a budget cut never hides the cheapest test to run.
    """
    rows: list[dict] = []
    seen: set[int] = set()

    def add(row: dict, distance: int, caller: dict | None = None) -> None:
        if row["id"] in seen or len(rows) >= limit:
            return
        seen.add(row["id"])
        entry = {**row, "hop": distance}
        if caller is not None:
            entry["via"] = caller["qualname"]
            entry["via_file"] = caller["file"]
        rows.append(entry)

    for test in _alias_callers(conn, sym):
        if _is_test_file(test["file"]):
            add(test, 1)
    for test in _tests(conn, sym["name"], limit):
        add(test, 1)
    if max_distance >= 2 and len(rows) < limit:
        for caller, hop in _callers_up(conn, sym, depth=max_distance - 1):
            if len(rows) >= limit:
                break
            for test in _alias_callers(conn, caller):
                if _is_test_file(test["file"]):
                    add(test, hop + 1, caller)
            for test in _tests(conn, caller["name"], 3):
                add(test, hop + 1, caller)
    return rows


def _text_file_focus(root: Path, target: str) -> dict | None:
    """Preview an explicit Git worktree path that has no symbol pack."""
    target_path = root / target
    start, end = 1, FILE_HEAD_LINES
    try:
        if not target_path.is_file():
            match = re.fullmatch(r"(.+):([0-9]{1,9})(?:-([0-9]{1,9}))?", target)
            if not match:
                return None
            target_path = root / match[1]
            start = int(match[2])
            end = int(match[3] or match[2])
            if start < 1 or end < start:
                return None
        relative = target_path.relative_to(root)
        rel = relative.as_posix()
        parts = (part.casefold() for part in relative.parts)
        if any(
            part in (".git", ".ctxmap", ".cache", ".env") or part.startswith(".env.") for part in parts
        ):
            return None
        store.source_stat(root, rel)
        status = gitx.file_status(root, rel)
        if not status:
            return None
        source = target_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError, ValueError, RuntimeError):
        return None
    if any(ord(char) < 32 and char not in "\t\r\n" for char in source):
        return None

    lines = source.splitlines()
    end = min(end, start + FILE_HEAD_LINES - 1, len(lines))
    if start > max(1, len(lines)):
        return None
    label = f"lines {start}–{end} of {len(lines)}" if lines else "empty file"
    sections = [("source", f"## Source · {label}\n```text\n{numbered(lines, start, end)}\n```")]
    for title, patch in gitx.file_diffs(root, rel, status):
        if patch:
            patch_lines = patch.splitlines()
            snippet = "\n".join(patch_lines[:FILE_HEAD_LINES])
            if len(patch_lines) > FILE_HEAD_LINES:
                snippet += "\n… (more diff lines)"
            sections.append((f"{title.lower()} diff", f"## Git diff · {title}\n```diff\n{snippet}\n```"))
    return {
        "title": f"# ctxmap focus · file {rel} · text preview",
        "subtitle": f"root {root}",
        "sections": sections,
        "kind": "file",
        "target": target,
        "candidates": [],
        "symbols": 0,
        "must_keep": 1,
    }


def _add_history(root, rel, budget, title, sub, sections):
    # History is optional. Avoid spawning git when even a short entry cannot fit.
    if budget is not None and budget <= 0:
        return
    left = budget_left(budget, title, sub, sections, reserve=20)
    if left is not None and left <= 0:
        return
    log = gitx.file_log(root, rel, 3)
    if log:
        sections.append(("history", "## Recent changes\n" + "\n".join(
            f"  {c['hash']} {c['date']} {c['subject'][:70]}" for c in log)))


def _site(row):
    return f"{row['qualname']}  {row['file']}:" + ",".join(map(str, row["call_lines"]))


def _locations(callers, tests, max_callers, hint, *, relations=False):
    compact = {}
    if callers or hint:
        compact["callers"] = "\n".join([f"## Callers ({len(callers)}{hint})"] + [
            "### " + _site(c) for c in callers[:max_callers]
        ])
    if tests:
        lines = []
        for t in tests:
            if relations and t.get("call_lines"):
                lines.append("### " + _site(t) + " [direct]")
            else:
                label = "direct" if t.get("call_lines") else "related"
                lines.append(f"### {t['qualname']}  {t['file']}:{t['start_line']} [{label}]")
        compact["tests"] = "\n".join(["## Tests", *lines])
    return compact


def _caller_hint(name_only, hidden):
    if not name_only:
        return ""
    return f" · +{name_only} name-only matches" + ("" if hidden else " hidden")


def _candidates(hidden, max_callers):
    rows = _dedupe(hidden)
    places = [f"- {r['qualname']}  {r['file']}:{r['call_line']} → {r['dst_name']}"
              for r in rows[:max_callers]]
    return ("candidates", f"## Name-only candidates ({len(places)}/{len(rows)}, unverified)\n"
            + "\n".join(places))


@request_cache()
def focus_payload(
    root: str | Path,
    conn: sqlite3.Connection,
    target: str,
    check: dict,
    max_callers: int = 6,
    max_callees: int = 6,
    max_tests: int = 4,
    budget: int | None = None,
    show_hidden: bool = False,
    relations: bool = False,
    direct_tests_only: bool = False,
) -> dict:
    root = Path(root).resolve()
    kind, obj, candidates = resolve(conn, target)
    sections: list[tuple[str, str]] = []
    meta: dict = {"target": target, "kind": kind, "candidates": candidates}

    if relations and kind != "symbol":
        return {**meta, "kind": "missing", "title": "# ctxmap focus · relations require a symbol",
                "subtitle": target, "sections": [], "footer": ""}
    if kind == "missing":
        fallback = _text_file_focus(root, target.strip())
        if fallback:
            return fallback
        return {
            "title": f"# ctxmap focus · {target} · not found",
            "subtitle": f"root {root}",
            "sections": [],
            "footer": "",
            "kind": "focus",
            **meta,
        }

    if kind == "file":
        rel = obj
        lines = read_lines(root, rel)
        lang = langs.detect_lang(rel) or ""
        syms = [_row(r) for r in conn.execute(
            "SELECT * FROM symbols WHERE file=? AND kind<>'module' ORDER BY start_line", (rel,))]
        whole = len(lines) <= WHOLE_FILE_LINES
        title = f"# ctxmap focus · file {rel} · {len(syms)} symbols · {len(lines)} lines"
        sub = f"root {root}"
        meta["symbols"] = len(syms)
        # the section order is index, then source: the source is the one that has to
        # survive a tight budget, so both are kept (and cut) rather than dropped
        meta["must_keep"] = 2 if syms else 1

        if syms and whole:
            # the whole file already carries every signature, so repeat the names
            # once with the line each starts on - and leave the budget to callers
            index = " · ".join(f"{s['name']}:{s['start_line']}" for s in syms[:12])
            if len(syms) > 12:
                index += f" · …{len(syms) - 12} more"
            sections.append(("symbols", f"## Symbols ({len(syms)}) · {index}"))
        elif syms:
            outline = "\n".join(
                f"  {s['qualname']:<36} {s['start_line']:>4}-{s['end_line']:<4} {s['sig'][:78]}"
                for s in syms[:40]
            )
            if len(syms) > 40:
                outline += f"\n  … {len(syms) - 40} more symbols"
            sections.append(("symbols", f"## Symbols ({len(syms)})\n{outline}"))

        if whole:
            body = numbered(lines, 1, len(lines))
            sections.append(("source", f"## Source · whole file\n```{lang}\n{body}\n```"))
        elif not syms:
            # a doc or config file has no symbols to pack; its own opening lines are
            # more use than a "packed" heading standing over nothing
            body = numbered(lines, 1, FILE_HEAD_LINES)
            sections.append((
                "source",
                f"## Source · first {FILE_HEAD_LINES} of {len(lines)} lines\n```{lang}\n{body}\n…\n```",
            ))
        else:
            fan = {r[0]: r[1] for r in conn.execute(
                "SELECT e.dst_name, COUNT(DISTINCT e.src_id) FROM edges e"
                " JOIN symbols s ON s.id=e.src_id WHERE e.kind='calls' AND s.file=? GROUP BY e.dst_name",
                (rel,))}
            core = sorted(syms, key=lambda s: (-fan.get(s["name"], 0), -(s["end_line"] - s["start_line"])))[:3]
            blocks = []
            for s in core:
                end = min(s["end_line"], s["start_line"] + 45)
                blocks.append(f"### {s['qualname']}  {s['start_line']}-{s['end_line']}\n```{lang}\n{numbered(lines, s['start_line'], end)}\n```")
            sections.append((
                "source",
                f"## Source · {len(lines)} lines, 3 core symbols packed (whole file not sent)\n" + "\n".join(blocks),
            ))

        stats: dict = {"candidates": []} if show_hidden else {}
        callers: list[dict] = []
        for s in syms:
            for c in _callers(conn, s["name"], s["id"], prefer_file=rel, strict=True, stats=stats):
                c = dict(c)
                c["target_name"] = s["name"]
                callers.append(c)
        callees: list[dict] = []
        for s in syms[:6]:
            for c in _callees(conn, s["id"])[:3]:
                if _callee_definition(conn, c, rel):
                    callees.append({**c, "owner": s["name"]})
        tests: list[dict] = []
        for s in syms[:12]:
            tests.extend(tests_for(conn, s, limit=2, max_distance=2))
        sections.extend(
            _neighbour_sections(conn, root, callers, callees, max_callers, max_callees, prefer_file=rel,
                                name_only=stats.get("name_only", 0), hidden=stats.get("candidates"))
        )
        tests = _dedupe(tests)
        if tests:
            sections.append(("tests", _tests_section(root, tests[:max_tests])))
        _add_history(root, rel, budget, title, sub, sections)
        meta["symbol_list"] = [f"{s['qualname']}:{s['start_line']}" for s in syms[:12]]
    else:
        sym = obj
        rel = sym["file"]
        stats: dict = {"candidates": []} if show_hidden else {}
        sites = _callers(conn, sym["name"], sym["id"], exclude_tests=False,
                         prefer_file=rel, strict=True, stats=stats)
        callers = [c for c in sites if not _is_test_file(c["file"])]
        tests = [c for c in sites if _is_test_file(c["file"])][:max_tests]
        if not direct_tests_only and len(tests) < max_tests:
            direct = {t["id"] for t in tests}
            related = tests_for(conn, sym, limit=max_tests)
            tests.extend({**t, "related": True} for t in related if t["id"] not in direct)
            tests = tests[:max_tests]
        callees = _callees(conn, sym["id"])
        hidden = stats.get("candidates")
        compact = _locations(callers, tests, max_callers, _caller_hint(stats.get("name_only"), hidden),
                             relations=relations)
        if relations:
            sections.extend(compact.items())
            if hidden:
                sections.append(_candidates(hidden, max_callers))
            if callees:
                names = ", ".join(c["name"] for c in callees[:max_callees])
                sections.append(("callees", f"## Callees ({len(callees)} by name)\n{names}"))
            return {**meta, "title": f"# {sym['qualname']}  {rel}:{sym['start_line']}",
                    "subtitle": "", "sections": sections, "footer": "", "must_keep": 1}

        lines = read_lines(root, rel)
        start, end = sym["start_line"], sym["end_line"]
        end_capped = min(end, start + MAX_SOURCE_LINES - 1)
        body = numbered(lines, start, end_capped)
        if end > end_capped:
            body += f"\n      … ({end - end_capped} more lines)"
        lang = langs.detect_lang(rel) or ""
        title = f"# ctxmap focus · {sym['qualname']} ({sym['kind']}) · {rel}:{start}-{end} · {end - start + 1} lines"
        sub = f"{root / rel}\n{sym['sig']}"
        sections.append(("source", f"## Source\n```{lang}\n{body}\n```"))
        meta.update({"symbol": sym, "lines": len(lines)})

        sections.extend(_neighbour_sections(
            conn, root, callers, callees, max_callers, max_callees, prefer_file=rel,
            name_only=stats.get("name_only", 0), hidden=stats.get("candidates")))
        if tests:
            sections.append(("tests", _tests_section(root, tests)))
        meta["compact"] = compact
        _add_history(root, rel, budget, title, sub, sections)
        # depth 2 — compressed one-liners, first to be dropped under budget;
        # with room left over it carries 1-2 second-hop bodies too
        left = budget_left(budget, title, sub, sections, reserve=80)
        deep = _depth2(conn, callers, callees, prefer_file=rel, root=root, budget_left=left)
        if deep:
            sections.append(("depth-2", deep))

    footer = (
        f"\n[index] {check['total_ms']:.1f}ms · changed {check['changed']}"
        f" · {check['files']} files / {check['symbols']} symbols / {check['edges']} edges"
    )
    if candidates:
        cands = ", ".join(
            (c.get("qualname") or c.get("path") or "?") + (f" ({c['file']}:{c['start_line']})" if c.get("file") else "")
            for c in candidates[:5]
        )
        footer += f"\n[also matched] {cands}"
    return {"title": title, "subtitle": sub, "sections": sections, "footer": footer, "kind": "focus", **meta}


def _dedupe(rows: list[dict]) -> list[dict]:
    seen, out = set(), []
    for r in rows:
        if r["id"] in seen:
            continue
        seen.add(r["id"])
        out.append(r)
    return out


def _neighbour_sections(conn, root, callers, callees, max_callers, max_callees, prefer_file: str,
                        name_only: int = 0, hidden: list[dict] | None = None) -> list[tuple[str, str]]:
    """Depth-1 neighbours: caller call-sites as code, callees as signature and place."""
    out: list[tuple[str, str]] = []
    hint = _caller_hint(name_only, hidden)
    if callers:
        blocks = []
        unique_callers = _dedupe(callers)
        shown_callers = unique_callers[:max_callers]
        for c in shown_callers:
            lines = read_lines(root, c["file"])
            snip = numbered(lines, c["call_line"] - 3, c["call_line"] + 3)
            tag = f" [via {c['target_name']}]" if c.get("target_name") else ""
            if c.get("import_alias"):
                tag += " [import alias]"
            blocks.append(f"### {_site(c)} (call site){tag}\n```\n{snip}\n```")
        total = len(unique_callers)
        mixed = {bool(c.get("import_alias")) for c in shown_callers} == {False, True}
        heading = f"## Callers ({total}{hint})"
        if mixed:
            heading += "\nUnmarked calls are name-based candidates."
        text = heading + "\n" + "\n".join(blocks)
        if total > len(blocks):
            text += f"\n  … {total - len(blocks)} more callers (raise --max-callers)"
        out.append(("callers", text))
    elif name_only:  # every caller was a same-named call elsewhere: say so instead of no section
        out.append(("callers", f"## Callers (0{hint})"))
    if hidden:
        out.append(_candidates(hidden, max_callers))

    if callees:
        same, near, far, missing = [], [], [], []
        shown: set[tuple[str, str]] = set()
        pkg = prefer_file.split("/", 1)[0] if "/" in prefer_file else "(root)"
        for c in callees:
            d = _callee_definition(conn, c, prefer_file)
            key = c["name"], d["file"] if d else ""
            if key in shown:
                continue
            shown.add(key)
            if d is None:
                missing.append(c["name"])
            elif d["file"] == prefer_file:
                same.append((c, d))
            elif (d["file"].split("/", 1)[0] if "/" in d["file"] else "(root)") == pkg:
                near.append((c, d))
            else:
                far.append(d)
        blocks = []
        for c, d in (same + near)[:max_callees]:
            # A callee is a place to go next, not a body to read now: the signature and the
            # line range let the agent open it only if the query is about how it works.
            sig = " ".join((d.get("sig") or "").split())
            if len(sig) > 100:
                sig = sig[:100].rstrip() + "…"
            place = f"{d['qualname']}  {d['file']}:{d['start_line']}-{d['end_line']}"
            blocks.append(f"- {place}" + (f" — {sig}" if sig else ""))
        head = f"## Callees ({len(same) + len(near) + len(far) + len(missing)} by name, same-file first)"
        text = head + "\n" + "\n".join(blocks) if blocks else head
        rest = [d["qualname"] for d in far] + missing
        if rest:
            text += "\n  also called (name-level, not expanded): " + ", ".join(rest[:12])
        out.append(("callees", text))
    return out


def _tests_section(root, tests: list[dict]) -> str:
    blocks = []
    hops: dict[int, int] = {}
    for t in tests:
        hops[t.get("hop", 1)] = hops.get(t.get("hop", 1), 0) + 1
        lines = read_lines(root, t["file"])
        snip = numbered(lines, t["start_line"], min(t["end_line"], t["start_line"] + 11))
        via = "  [related]" if t.get("related") else ""
        if t.get("call_lines"):
            via = "  [direct calls: " + ",".join(map(str, t["call_lines"])) + "]"
        elif t.get("via"):
            via = f"  [related] [via {t['via']}]"
        blocks.append(
            f"### {t['qualname']}  {t['file']}:{t['start_line']}-{t['end_line']}{via}\n"
            f"```\n{snip}\n```"
        )
    label = " · ".join(f"{hop}-hop {n}" for hop, n in sorted(hops.items()))
    return f"## Tests ({len(tests)}{' · ' + label if label else ''})\n" + "\n".join(blocks)


def _depth2(conn, callers, callees, prefer_file: str, limit: int = 6,
            root: str | Path | None = None, budget_left: int | None = None) -> str | None:
    """One hop further out than the neighbour sections: names, plus bodies if the budget allows.

    At depth 2 a name and a line number often only raise the next question, so a
    roomy budget buys the first `SNIPPET_LINES` lines of up to two second-hop
    functions - and a tight one falls back to the compressed name list.  A
    function that is plumbing (`util_reason`) keeps its name but never its body:
    `retry_io` is not what the query was about, and 12 lines of it are 12 lines
    of noise.
    """
    out: list[str] = []
    seen = set()
    room = budget_left
    want_bodies = 2 if (root is not None and (room or 0) > 160) else 0
    bodies = 0
    utils = 0
    for c in _dedupe(callers)[:4]:
        for up in _callers(conn, c["name"], c["id"]):
            key = ("up", up["qualname"])
            if key in seen:
                continue
            seen.add(key)
            out.append(f"  {c['qualname']} ← {up['qualname']} ({up['file']}:{up['call_line']})")
            if len(out) >= limit:
                return _depth2_text(out, bodies, utils)
    for c in callees[:4]:
        d = _callee_definition(conn, c, prefer_file)
        if d is None:
            continue
        kids = [k for k in _callees(conn, d["id"])[:3] if _callee_definition(conn, k, prefer_file)]
        if not kids:
            continue
        out.append(f"  {d['qualname']} → " + ", ".join(k["name"] for k in kids))
        if bodies < want_bodies and root is not None:
            for k in kids:
                kd = _callee_definition(conn, k, prefer_file)
                if kd is None or kd["kind"] == "class" or kd["id"] in (d["id"],):
                    continue
                reason = util_reason(conn, kd)
                if reason:
                    utils += 1
                    continue
                text = body_snippet(root, kd)
                cost = count_tokens(text) + 8
                if room is not None and cost > room:
                    break
                lang = langs.detect_lang(kd["file"]) or ""
                end = min(kd["end_line"], kd["start_line"] + SNIPPET_LINES - 1)
                out.append(f"    ### {kd['qualname']}  {kd['file']}:{kd['start_line']}-{end}")
                out.append(f"    ```{lang}")
                out.extend("    " + ln for ln in text.splitlines())
                out.append("    ```")
                if room is not None:
                    room -= cost
                bodies += 1
                break
        if len(out) >= limit:
            break
    if not out:
        return None
    return _depth2_text(out, bodies, utils)


def _depth2_text(lines: list[str], bodies: int, utils: int = 0) -> str:
    head = (
        "## Depth 2 (names only)" if not bodies
        else f"## Depth 2 (names + {_plural(bodies, 'second-hop body')})"
    )
    if utils:
        head += f" · {_plural(utils, 'util')} left as names"
    return head + "\n" + "\n".join(lines)
