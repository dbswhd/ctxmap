"""Incremental SQLite index: `.cache/ctxmap/index.db`.

Tables (as specified):
  files(path, mtime_ns, size, lang)
  symbols(id, file, name, qualname, kind, start_line, end_line, sig)
  edges(src_id, dst_name, kind, line, member)   kind in calls | imports | inherits | tests
  alias_calls(src_id, dst_name, dst_module, line, kind)   kind in calls | imports

The index is refreshed right before a query: `git ls-files --cached --others
--exclude-standard` gives the tracked set plus the new files that are not
`git add`ed yet (`.gitignore` still wins), stat() decides what changed, and only
those files are re-parsed. Each request shares a single file listing.
A change that keeps mtime and size (a `chmod` alone) is not seen until a full rebuild.
`ctxmap serve --git-status` may rebuild that listing for `focus` another way
(`GitStatusListing`); the stat() and SQLite checks are the same either way.
"""
from __future__ import annotations

import os
import re
import sqlite3
import stat
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path

from . import langs

SCHEMA = """
CREATE TABLE IF NOT EXISTS files(
    path TEXT PRIMARY KEY,
    mtime_ns INTEGER NOT NULL,
    size INTEGER NOT NULL,
    lang TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS symbols(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file TEXT NOT NULL,
    name TEXT NOT NULL,
    qualname TEXT NOT NULL,
    kind TEXT NOT NULL,
    start_line INTEGER NOT NULL,
    end_line INTEGER NOT NULL,
    sig TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_symbols_name ON symbols(name);
CREATE INDEX IF NOT EXISTS idx_symbols_file ON symbols(file);
CREATE INDEX IF NOT EXISTS idx_symbols_qual ON symbols(qualname);
CREATE TABLE IF NOT EXISTS edges(
    src_id INTEGER NOT NULL,
    dst_name TEXT NOT NULL,
    kind TEXT NOT NULL,
    line INTEGER NOT NULL,
    member INTEGER NOT NULL DEFAULT 0,
    owner TEXT NOT NULL DEFAULT '',
    UNIQUE(src_id, dst_name, kind, line)
);
CREATE INDEX IF NOT EXISTS idx_edges_dst ON edges(dst_name, kind);
CREATE INDEX IF NOT EXISTS idx_edges_src ON edges(src_id, kind);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""
ALIAS_SCHEMA = """
CREATE TABLE IF NOT EXISTS alias_calls(
    src_id INTEGER NOT NULL,
    dst_name TEXT NOT NULL,
    dst_module TEXT NOT NULL,
    line INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT 'calls',
    UNIQUE(src_id, dst_name, dst_module, line)
);
CREATE INDEX IF NOT EXISTS idx_alias_calls_dst ON alias_calls(dst_name);
CREATE INDEX IF NOT EXISTS idx_alias_calls_src ON alias_calls(src_id, kind);
"""

SKIP_DIRS = {
    ".git", ".hg", ".svn", ".venv", "venv", "env", "node_modules", "__pycache__",
    ".ctxmap", ".cache", ".mypy_cache", ".pytest_cache", ".ruff_cache", "dist", "build",
    ".next", "site-packages", "target",
}


INDEX_DIR = ".cache/ctxmap"  # under `.cache` so tools that sweep caches (Orca's worktree delete) skip it
OLD_INDEX_DIR = ".ctxmap"
SKIP_PREFIXES = (INDEX_DIR + "/", OLD_INDEX_DIR + "/")


def index_dir(root: str | os.PathLike) -> Path:
    """`<root>/.cache/ctxmap`, moving an older `<root>/.ctxmap` there the first time."""
    base = Path(root).resolve()
    new, old = base / INDEX_DIR, base / OLD_INDEX_DIR
    if old.is_dir() and not new.exists():
        try:
            new.parent.mkdir(parents=True, exist_ok=True)
            old.rename(new)
        except OSError:
            pass
    return new


def ignore_index_dir(path: Path) -> None:
    """Create the index folder and keep it out of `git status` without editing the repo's own file."""
    path.mkdir(parents=True, exist_ok=True)
    ignore = path / ".gitignore"
    if not ignore.exists():
        try:
            ignore.write_text("*\n", encoding="utf-8")
        except OSError:
            pass


def db_path(root: str | os.PathLike) -> Path:
    return index_dir(root) / "index.db"


def has_alias_index(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='alias_calls'").fetchone() is not None


def alias_kind_column(conn: sqlite3.Connection) -> bool:
    """Does `alias_calls` carry the `kind` column (index from v6 on)?"""
    return "kind" in {r[1] for r in conn.execute("PRAGMA table_info(alias_calls)")}


def connect(root: str | os.PathLike, *, path: Path | None = None) -> sqlite3.Connection:
    path = path if path is not None else db_path(root)
    ignore_index_dir(path.parent)
    conn = sqlite3.connect(path, timeout=10)
    try:
        _init_index(root, conn)
    except BaseException:
        conn.close()
        raise
    return conn


def is_corrupt(exc: sqlite3.DatabaseError) -> bool:
    return getattr(exc, "sqlite_errorcode", 0) & 0xff in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)


def _init_index(root: str | os.PathLike, conn: sqlite3.Connection) -> None:
    conn.row_factory = sqlite3.Row
    fresh = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='files'").fetchone() is None
    if fresh:
        conn.executescript(SCHEMA)
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('root', ?)", (str(Path(root).resolve()),))
        conn.commit()
    elif "member" not in {r[1] for r in conn.execute("PRAGMA table_info(edges)")}:
        conn.execute("ALTER TABLE edges ADD COLUMN member INTEGER NOT NULL DEFAULT 0")  # index from before v2
    if "owner" not in {r[1] for r in conn.execute("PRAGMA table_info(edges)")}:
        conn.execute("ALTER TABLE edges ADD COLUMN owner TEXT NOT NULL DEFAULT ''")  # index from before v10
    if not has_alias_index(conn):
        conn.executescript(ALIAS_SCHEMA)
        conn.execute("DELETE FROM meta WHERE key='extractor'")
        conn.commit()
    elif not alias_kind_column(conn):  # index from before v6: call aliases only
        conn.execute("ALTER TABLE alias_calls ADD COLUMN kind TEXT NOT NULL DEFAULT 'calls'")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_alias_calls_src ON alias_calls(src_id, kind)")
        conn.execute("DELETE FROM meta WHERE key='extractor'")
        conn.commit()
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA temp_store=MEMORY")


def source_stat(root: Path, rel: str) -> os.stat_result:
    """Stat a regular source file without accepting symlink paths."""
    path = root / rel
    if not path.is_relative_to(root) or Path(os.path.realpath(path)) != path:
        raise FileNotFoundError(rel)
    st = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(st.st_mode):
        raise FileNotFoundError(rel)
    return st


_VENDOR_DIRS = {"vendor", "vendors", "third_party", "third-party", "thirdparty", "external"}


def vendored(rel: str) -> bool:
    """Committed third-party code: a minified bundle or anything under `vendor/`.
    `.gitignore` does not cover it, and its names (`setAttribute`) would top the hubs."""
    parts = rel.split("/")
    name = parts[-1]
    return ".min." in name or "-min." in name or any(p in _VENDOR_DIRS for p in parts[:-1])


_listing: ContextVar[dict[Path, list[str]] | None] = ContextVar("file_listing", default=None)


@contextmanager
def share_listing():
    """Share one listing between the index and its consumer for this request only."""
    token = _listing.set({})
    try:
        yield
    finally:
        _listing.reset(token)


def tracked_files(root: str | os.PathLike) -> list[str]:
    root = Path(root)
    cache = _listing.get()
    if cache is None:
        return _list_files(root)
    if root not in cache:
        cache[root] = _list_files(root)
    return cache[root]


@lru_cache(maxsize=1)
def _decode_listing(raw: bytes) -> tuple[str, ...]:
    """Reuse parsing only for byte-identical Git responses, never the Git check."""
    return _indexable(raw.split(b"\0"))


def _indexable(raw: list[bytes]) -> tuple[str, ...]:
    """Git's NUL-split paths -> the listing: decoded, deduplicated, without our own index."""
    names = (name.decode("utf-8", "replace") for name in raw)
    return tuple(dict.fromkeys(name for name in names if name and not name.startswith(SKIP_PREFIXES)))


def _git(root: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(root), *args], env={**os.environ, "LC_ALL": "C"},
                          capture_output=True, check=True, timeout=30).stdout


def _list_files(root: Path) -> list[str]:
    """Files to index: git-known paths plus untracked ones that are not ignored.

    `--cached --others --exclude-standard` is `git ls-files` widened to files that
    exist on disk but were never `git add`ed: a brand-new module is searchable the
    moment it is saved, while `--exclude-standard` still honours .gitignore (and
    .git/info/exclude, core.excludesFile) so build output and secrets stay out.
    """
    try:
        out = _git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
        return list(_decode_listing(out))
    except FileNotFoundError:  # Git is optional for non-worktree indexing.
        pass
    except subprocess.CalledProcessError as exc:
        if b"not a git repository" not in exc.stderr:
            raise
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith("."))
        for fn in filenames:
            found.append(os.path.relpath(os.path.join(dirpath, fn), root).replace(os.sep, "/"))
    return sorted(found)


# Per-call options only, no config is written. fsmonitor off: `status` must not start its daemon.
# Submodules and replace refs: nothing may hide a staged change or alter the tree behind a commit id.
_STATUS = ("--no-optional-locks", "--no-replace-objects", "-c", "core.fsmonitor=false", "status",
           "--porcelain=v2", "-z", "--branch", "--no-ahead-behind", "--untracked-files=normal",
           "--no-renames", "--ignore-submodules=none")
_OID = re.compile(rb"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def _plain_worktree(root: Path) -> bool:
    """A repository's own main worktree root, not sparse and not redirected by the environment."""
    if os.environ.get("GIT_DIR") or os.environ.get("GIT_WORK_TREE"):
        return False
    try:
        if not stat.S_ISDIR((root / ".git").lstat().st_mode):
            return False  # linked worktree or submodule (.git file), or a symlinked .git
    except OSError:
        return False  # not a repository, or a directory inside one
    return not (root / ".git/info/sparse-checkout").exists()


def _is_directory(root: Path, raw: bytes) -> bool:
    """A directory now sits where the index has a file: status does not list what is inside."""
    path = root / os.fsdecode(raw)
    return path.is_dir() and not path.is_symlink()


class GitStatusListing:
    """`tracked_files` from the HEAD commit's tree plus this request's `git status`.

    Only that tree is kept between requests. The index is that tree plus and minus
    what status reports as staged, and a collapsed untracked directory is listed on
    its own. An unknown record or an error goes back to `git ls-files`, and so does
    the first request for a root.
    """

    def __init__(self) -> None:
        self._root: Path | None = None
        self._tree: tuple[bytes, list[bytes], tuple[str, ...]] | None = None

    def __call__(self, root: Path) -> list[str]:
        if root != self._root:
            self._root, self._tree = root, None
        elif _plain_worktree(root):
            try:
                files = self._from_status(root)
            except (OSError, subprocess.SubprocessError):
                files = None
            if files is not None:
                return files
        return tracked_files(root)

    def _from_status(self, root: Path) -> list[str] | None:
        oid, untracked, added, deleted, dirs = b"", [], set(), set(), []
        for record in _git(root, *_STATUS).split(b"\0"):
            if record.startswith(b"# branch.oid "):
                oid = record.removeprefix(b"# branch.oid ")
            elif record.startswith(b"? "):
                (dirs if record.endswith(b"/") else untracked).append(record[2:])
            elif record.startswith(b"1 "):  # 1 XY sub mH mI mW hH hI path
                fields = record.split(b" ", 8)
                xy, head_mode, index_mode, path = fields[1], fields[3], fields[4], fields[8]
                # intent-to-add shows as "DA" or "DD" after `rm --cached`: still in the index
                if xy.startswith(b"D") and index_mode == b"000000" and not xy.endswith(b"A"):
                    deleted.add(path)
                elif xy.endswith(b"A") or head_mode == b"000000":
                    added.add(path)
                if xy.endswith(b"D") and _is_directory(root, path):
                    dirs.append(path + b"/")
            elif record.startswith(b"u "):  # a conflicted path is in the index
                path = record.split(b" ", 10)[10]
                added.add(path)
                if _is_directory(root, path):
                    dirs.append(path + b"/")
            elif record and not record.startswith(b"# "):
                return None
        if not _OID.fullmatch(oid):  # "(initial)" before the first commit
            return None
        if self._tree is None or self._tree[0] != oid:
            raw = _git(root, "--no-replace-objects", "ls-tree", "--full-tree", "-rz", "--name-only", oid.decode())
            paths = raw.split(b"\0")
            self._tree = oid, paths, _indexable(paths)
        if dirs:  # status names only the directory; list just those
            raw = _git(root, "--literal-pathspecs", "ls-files", "-z", "--others", "--exclude-standard", "--", *dirs)
            untracked += filter(None, raw.split(b"\0"))
        tracked = self._tree[2]
        if added or deleted:  # byte order is the index's order
            tracked = _indexable(sorted((set(self._tree[1]) | added) - deleted))
        # ls-files prints untracked paths before the index, so keep that order.
        return list(dict.fromkeys((*_indexable(sorted(untracked)), *tracked)))


def _link_tests(conn: sqlite3.Connection) -> int:
    """Rebuild `tests` edges: a symbol in a test file that calls/imports a
    non-test symbol points at that symbol."""
    conn.execute("DELETE FROM edges WHERE kind='tests'")
    files = [r[0] for r in conn.execute("SELECT path FROM files")]
    tests = [f for f in files if langs.is_test_path(f)]
    if not tests:
        return 0
    marks = ",".join("?" * len(tests))
    cur = conn.execute(
        f"""
        INSERT OR IGNORE INTO edges(src_id, dst_name, kind, line)
        SELECT e.src_id, e.dst_name, 'tests', e.line
        FROM edges e
        JOIN symbols s ON s.id = e.src_id
        JOIN symbols d ON d.name = e.dst_name
        WHERE e.kind IN ('calls', 'imports')
          AND s.file IN ({marks}) AND d.file NOT IN ({marks})
        """,
        (*tests, *tests),
    )
    return cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0


def _defined_outside_tests(conn: sqlite3.Connection, name: str, below: int | None = None) -> bool:
    """Is there a definition of `name` outside test files (optionally only rows older than `below`)?"""
    sql = "SELECT file FROM symbols WHERE name=?" + ("" if below is None else " AND id<?")
    args = (name,) if below is None else (name, below)
    return any(not langs.is_test_path(r[0]) for r in conn.execute(sql, args))


def _relink_tests(conn: sqlite3.Connection, changed_tests: list[str], old_names: set[str],
                  new_names: set[str], first_id: int) -> tuple[int, int]:
    """`_link_tests` for what this update touched -> (rows added, rows removed).

    `old_names` / `new_names` are the names defined by the changed non-test files before
    and after. Rows from unchanged test files move only when a name starts or stops
    having a definition outside tests.
    """
    removed = added = 0
    gone = [(n,) for n in old_names if not _defined_outside_tests(conn, n)]
    if gone:
        removed = conn.executemany("DELETE FROM edges WHERE dst_name=? AND kind='tests'", gone).rowcount
    rows: list[tuple[int, str, int]] = []
    for name in new_names - old_names:
        if not _defined_outside_tests(conn, name, below=first_id):  # it had none until now
            rows += [
                (r[0], name, r[1]) for r in conn.execute(
                    "SELECT e.src_id, e.line, s.file FROM edges e JOIN symbols s ON s.id=e.src_id"
                    " WHERE e.dst_name=? AND e.kind IN ('calls','imports')", (name,))
                if langs.is_test_path(r[2])
            ]
    defined: dict[str, bool] = {}
    for rel in changed_tests:
        for src, name, line in conn.execute(
                "SELECT e.src_id, e.dst_name, e.line FROM symbols s JOIN edges e ON e.src_id=s.id"
                " WHERE s.file=? AND e.kind IN ('calls','imports')", (rel,)).fetchall():
            if name not in defined:
                defined[name] = _defined_outside_tests(conn, name)
            if defined[name]:
                rows.append((src, name, line))
    if rows:
        added = conn.executemany(
            "INSERT OR IGNORE INTO edges(src_id, dst_name, kind, line) VALUES(?,?,'tests',?)", rows
        ).rowcount
    return added, removed


class UpdateSession:
    """Reuse only path computations for the last listing, never filesystem or DB state."""

    def __init__(self, listing: Callable[[Path], list[str]] | None = None) -> None:
        self._listing = listing
        self._last: tuple[Path, list[str], list[tuple[str, Path, Path]]] | None = None

    def sources(self, root: Path) -> Iterator[tuple[str, os.stat_result]]:
        files = (self._listing or tracked_files)(root)
        last = self._last
        if last is not None and last[0] == root and last[1] == files:
            paths = last[2]
        else:
            paths = []
            for rel in files:
                if langs.detect_lang(rel) and not vendored(rel):
                    path = root / rel
                    if path.is_relative_to(root) and ".." not in path.parts:
                        paths.append((rel, path, path.parent))
            self._last = (root, files, paths)

        # Validate shared ancestors once per scan. The final component is never
        # followed, and update() rechecks the entire path before reading bytes.
        safe = {root: True}
        for rel, path, parent in paths:
            try:
                if parent not in safe:
                    pending = []
                    ancestor = parent
                    while ancestor not in safe:
                        pending.append(ancestor)
                        ancestor = ancestor.parent
                    valid = safe[ancestor]
                    for directory in reversed(pending):
                        valid = valid and stat.S_ISDIR(directory.lstat().st_mode)
                        safe[directory] = valid
                if not safe[parent]:
                    continue
                st = path.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                yield rel, st


def update(root: str | os.PathLike, conn: sqlite3.Connection, full: bool = False, *,
           session: UpdateSession | None = None) -> dict:
    """Bring the index up to date.  Params: full=True rebuilds everything.

    All or nothing: a failure leaves the connection with no half-written rows to commit.
    A transaction the caller already opened keeps what the caller wrote in it.
    """
    nested = conn.in_transaction
    if nested:
        conn.execute("SAVEPOINT ctxmap_update")
    try:
        return _update(root, conn, full, session)
    except BaseException:
        if nested:
            conn.execute("ROLLBACK TO ctxmap_update")
            conn.execute("RELEASE ctxmap_update")  # ROLLBACK TO keeps the savepoint open
        else:
            conn.rollback()
        raise


def _indexed_files(conn: sqlite3.Connection) -> dict[str, tuple[int, int]]:
    return {r["path"]: (r["mtime_ns"], r["size"]) for r in conn.execute("SELECT path, mtime_ns, size FROM files")}


def _update(root: str | os.PathLike, conn: sqlite3.Connection, full: bool, session: UpdateSession | None) -> dict:
    t0 = time.perf_counter()
    root = Path(root).resolve()
    made_by = conn.execute("SELECT value FROM meta WHERE key='extractor'").fetchone()
    if made_by is None or made_by[0] != str(langs.EXTRACTOR):  # edges from older rules are wrong
        full = True
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('extractor', ?)", (str(langs.EXTRACTOR),))
    if full:
        conn.execute("DELETE FROM edges")
        conn.execute("DELETE FROM alias_calls")
        conn.execute("DELETE FROM symbols")
        conn.execute("DELETE FROM files")
        conn.execute("DELETE FROM sqlite_sequence WHERE name='symbols'")

    def scan() -> dict[str, tuple[int, int]]:
        return {rel: (st.st_mtime_ns, st.st_size) for rel, st in (session or UpdateSession()).sources(root)}

    def commits_by_others() -> int:
        return conn.execute("PRAGMA data_version").fetchone()[0]

    version = commits_by_others()
    found = scan()

    def differences() -> tuple[dict, list[str], list[str]]:
        known = _indexed_files(conn)
        return known, [r for r, seen in found.items() if known.get(r) != seen], [p for p in known if p not in found]

    known, changed, removed = differences()
    if (changed or removed) and not conn.in_transaction:
        # Another session may have committed since that read: compare again under the write lock,
        # with a new scan if it did, or our older one would undo what it just indexed.
        conn.execute("BEGIN IMMEDIATE")
        if commits_by_others() != version:
            if (listed := _listing.get()) is not None:
                listed.clear()
            found = scan()
        known, changed, removed = differences()
    # A first or forced index rebuilds links and counts in one pass; later updates adjust them.
    rebuild = full or not known
    stats = {"added": sum(1 for p in changed if p not in known),
             "modified": sum(1 for p in changed if p in known), "removed": len(removed)}

    delta = dict.fromkeys(_COUNT_KEYS, 0)
    base = counters(conn) if (changed or removed) and not rebuild else {}  # before any delete
    old_names: set[str] = set()
    new_names: set[str] = set()

    for rel in changed + removed:
        ids = []
        for symbol_id, name, kind in conn.execute("SELECT id, name, kind FROM symbols WHERE file=?", (rel,)):
            ids.append((symbol_id,))
            delta["modules" if kind == "module" else "symbols"] -= 1
            if not langs.is_test_path(rel):
                old_names.add(name)
        if ids:
            for sql in ("DELETE FROM edges WHERE src_id=?", "DELETE FROM alias_calls WHERE src_id=? AND kind='calls'"):
                delta["edges"] -= conn.executemany(sql, ids).rowcount
            conn.executemany("DELETE FROM alias_calls WHERE src_id=?", ids)
        conn.execute("DELETE FROM symbols WHERE file=?", (rel,))
        delta["files"] -= conn.execute("DELETE FROM files WHERE path=?", (rel,)).rowcount
        conn.execute("DELETE FROM meta WHERE key = ?", (f"entry:{rel}",))

    next_id = first_id = conn.execute("SELECT COALESCE(MAX(id), 0) FROM symbols").fetchone()[0] + 1

    parse_ms = 0.0
    for rel in changed:
        fp = root / rel
        lang = langs.detect_lang(rel)
        try:
            st = source_stat(root, rel)
            data = fp.read_bytes()
        except OSError:
            continue
        t1 = time.perf_counter()
        try:
            syms, edges = langs.extract(data, lang, rel)
        except Exception:  # unparsable file -> keep going, record as module only
            syms, edges = langs.extract(b"", lang, rel)
        parse_ms += (time.perf_counter() - t1) * 1000.0
        ids = list(range(next_id, next_id + len(syms)))
        next_id += len(syms)
        conn.executemany(
            "INSERT INTO symbols(id, file, name, qualname, kind, start_line, end_line, sig)"
            " VALUES(?,?,?,?,?,?,?,?)",
            [
                (ids[i], rel, s.name, s.qualname, s.kind, s.start_line, s.end_line, s.sig)
                for i, s in enumerate(syms)
            ],
        )
        for symbol in syms:
            delta["modules" if symbol.kind == "module" else "symbols"] += 1
        if not langs.is_test_path(rel):
            new_names.update(symbol.name for symbol in syms)
        rows, aliases = [], []
        for e in edges:
            src = ids[e.src] if 0 <= e.src < len(ids) else (ids[0] if ids else None)
            if src is not None:
                if e.dst_module:
                    aliases.append((src, e.dst_name, e.dst_module, e.line, e.kind))
                else:
                    rows.append((src, e.dst_name, e.kind, e.line, int(e.member), e.owner))
        if rows:
            delta["edges"] += conn.executemany(
                "INSERT OR IGNORE INTO edges(src_id, dst_name, kind, line, member, owner) VALUES(?,?,?,?,?,?)", rows
            ).rowcount
        for calls in (True, False):  # only call aliases count as edges
            batch = [a for a in aliases if (a[4] == "calls") is calls]
            if batch:
                inserted = conn.executemany(
                    "INSERT OR IGNORE INTO alias_calls(src_id, dst_name, dst_module, line, kind) VALUES(?,?,?,?,?)",
                    batch,
                ).rowcount
                delta["edges"] += inserted if calls else 0
        delta["files"] += conn.execute(
            "INSERT OR REPLACE INTO files(path, mtime_ns, size, lang) VALUES(?,?,?,?)",
            (rel, st.st_mtime_ns, st.st_size, lang),
        ).rowcount
        # a top-level `if __name__ == "__main__"` guard marks a real entry point
        conn.execute("DELETE FROM meta WHERE key = ?", (f"entry:{rel}",))
        if b"__name__" in data and b"__main__" in data:
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, '1')", (f"entry:{rel}",))

    rebuilt_tests = 0
    if full or (rebuild and changed):
        rebuilt_tests = _link_tests(conn)
        counts = recount(conn)
    elif changed or removed:
        changed_tests = [rel for rel in changed if langs.is_test_path(rel)]
        rebuilt_tests, dropped = _relink_tests(conn, changed_tests, old_names, new_names, first_id)
        delta["edges"] += rebuilt_tests - dropped
        counts = {k: base[k] + delta[k] for k in _COUNT_KEYS}
        _save_counts(conn, counts)
    else:
        counts = counters(conn)
    conn.commit()
    return {
        "root": str(root),
        "changed": len(changed),
        **stats,
        "rebuilt_tests": rebuilt_tests,
        "parse_ms": round(parse_ms, 2),
        "total_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        **counts,
    }


_COUNT_KEYS = ("files", "symbols", "modules", "edges")


def recount(conn: sqlite3.Connection) -> dict[str, int]:
    """Expensive full counts - run only after the index actually changed."""
    files = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    symbols = conn.execute("SELECT COUNT(*) FROM symbols WHERE kind<>'module'").fetchone()[0]
    modules = conn.execute("SELECT COUNT(*) FROM symbols WHERE kind='module'").fetchone()[0]
    edges = conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
    if has_alias_index(conn):
        # call aliases are edges; import bindings only say where a re-exported name comes from,
        # and the statement already counts once in `edges`
        kind = " WHERE kind='calls'" if alias_kind_column(conn) else ""
        edges += conn.execute(f"SELECT COUNT(*) FROM alias_calls{kind}").fetchone()[0]
    counts = {"files": files, "symbols": symbols, "modules": modules, "edges": edges}
    _save_counts(conn, counts)
    return counts


def _save_counts(conn: sqlite3.Connection, counts: dict[str, int]) -> None:
    conn.executemany(
        "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
        [(f"count.{k}", str(v)) for k, v in counts.items()],
    )


def counters(conn: sqlite3.Connection) -> dict[str, int]:
    """O(1) read of counts cached in `meta` (keeps the no-change path fast)."""
    rows = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta WHERE key LIKE 'count.%'")}
    if all(f"count.{k}" in rows for k in _COUNT_KEYS):
        return {k: int(rows[f"count.{k}"]) for k in _COUNT_KEYS}
    return recount(conn)
