"""Incremental `tests` links and counts must equal a full re-index after any edit."""
import contextvars
import random
import sqlite3

import pytest
from conftest import _git, write

from ctxmap import store


def dump(conn):
    """Everything the index says, with symbol ids replaced by what they identify."""
    where = "s.file, s.qualname, s.start_line"
    queries = (
        "SELECT path, lang FROM files",
        "SELECT file, name, qualname, kind, start_line, end_line, sig FROM symbols",
        f"SELECT {where}, e.dst_name, e.kind, e.line, e.member, e.owner FROM edges e LEFT JOIN symbols s ON s.id=e.src_id",
        f"SELECT {where}, a.dst_name, a.dst_module, a.line, a.kind FROM alias_calls a LEFT JOIN symbols s ON s.id=a.src_id",
        "SELECT key, value FROM meta WHERE key LIKE 'count.%' OR key LIKE 'entry:%'",
    )
    return [sorted(map(tuple, conn.execute(q)), key=repr) for q in queries]


def assert_matches_full(root, conn, result, tmp_path):
    fresh = tmp_path / "fresh.db"
    fresh.unlink(missing_ok=True)
    other = store.connect(root, path=fresh)
    try:
        full = store.update(root, other, full=True)
        assert dump(conn) == dump(other)
        assert {k: result[k] for k in store._COUNT_KEYS} == {k: full[k] for k in store._COUNT_KEYS}
    finally:
        other.close()


PATHS = ["a.py", "b.py", "pkg/c.py", "tests/test_a.py", "tests/test_b.py", "test_top.py"]
NAMES = ["alpha", "beta", "gamma", "delta"]


def source(rng):
    """A few definitions and calls over a small name pool, so names collide across files."""
    lines = []
    if rng.random() < .5:
        name = rng.choice(NAMES)
        lines.append(f"from a import {name}" + rng.choice(["", f" as other_{name}"]))
    for name in rng.sample(NAMES, rng.randrange(3)):
        lines += [f"def {name}():", f"    {rng.choice(NAMES)}(); other_{rng.choice(NAMES)}()"]
    lines += [f"def test_{rng.choice(NAMES)}():", f"    {rng.choice(NAMES)}(); {rng.choice(NAMES)}()"]
    if rng.random() < .3:
        lines += ["class Box:", f"    def {rng.choice(NAMES)}(self):", f"        self.{rng.choice(NAMES)}()"]
    return "\n".join(lines) + "\n"


def mutate(root, rng):
    present = [p for p in PATHS if (root / p).exists()]
    op = rng.choice(["write"] * 5 + ["delete", "rename", "ignore", "stage", "several"])
    if op == "delete" and present:
        (root / rng.choice(present)).unlink()
    elif op == "rename" and present:
        target = root / rng.choice(PATHS)
        target.parent.mkdir(exist_ok=True)
        (root / rng.choice(present)).rename(target)
    elif op == "ignore":
        write(root, ".gitignore", rng.choice(["", "a.py\n", "tests/\n", "pkg/\n"]))
    elif op == "stage":
        _git(root, "add", "-A")
    elif op == "several":
        for path in rng.sample(PATHS, 4):
            write(root, path, source(rng))
    else:
        write(root, rng.choice(PATHS), source(rng))


@pytest.mark.parametrize("seed", range(4))
def test_random_edits_match_a_full_reindex(tmp_path, seed):
    rng = random.Random(seed)
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    for path in PATHS:
        write(root, path, source(rng))
    session = store.UpdateSession(store.GitStatusListing())
    conn, second = store.connect(root), store.connect(root)  # two sessions sharing one index
    store.update(root, conn, session=session)
    linked = 0
    for step in range(60):
        mutate(root, rng)
        if step % 7 == 3:
            result = store.update(root, second)
        else:
            result = store.update(root, conn, session=session)
        assert_matches_full(root, conn, result, tmp_path)
        linked += conn.execute("SELECT COUNT(*) FROM edges WHERE kind='tests'").fetchone()[0]
    assert linked  # the scenario really exercised test links
    conn.close()
    second.close()


def test_links_follow_the_first_and_last_definition_outside_tests(tmp_path):
    write(tmp_path, "tests/test_x.py", "from a import thing\ndef test_thing():\n    thing()\n")
    write(tmp_path, "tests/helpers.py", "def other(): pass\n")
    conn = store.connect(tmp_path)

    def linked():
        result = store.update(tmp_path, conn)
        assert_matches_full(tmp_path, conn, result, tmp_path.parent)
        return conn.execute("SELECT COUNT(*) FROM edges WHERE kind='tests' AND dst_name='thing'").fetchone()[0]

    assert linked() == 0
    write(tmp_path, "a.py", "def thing(): pass\n")
    assert linked() == 1
    write(tmp_path, "b.py", "def thing(): return 1\n")
    assert linked() == 1
    (tmp_path / "a.py").unlink()
    assert linked() == 1  # b.py still defines it
    write(tmp_path, "b.py", "def renamed(): return 1\n")
    assert linked() == 0
    conn.close()


def test_failed_update_rolls_back_and_the_next_one_is_complete(indexed, tmp_path, monkeypatch):
    repo, conn, _ = indexed
    before = dump(conn)
    write(repo, "app/core.py", "def brand_new(): pass\n")

    def boom(*args):
        raise RuntimeError("boom")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_relink_tests", boom)
        with pytest.raises(RuntimeError):
            store.update(repo, conn)
    assert not conn.in_transaction
    assert dump(conn) == before
    assert_matches_full(repo, conn, store.update(repo, conn), tmp_path)


def test_rows_another_session_added_after_the_snapshot_are_not_kept(indexed, tmp_path, monkeypatch):
    repo, conn, _ = indexed
    write(repo, "app/core.py", "def brand_new(): pass\n")
    other, indexed_files = store.connect(repo), store._indexed_files
    raced = []

    def race(connection):
        known = indexed_files(connection)
        if connection is conn and not raced:  # between our first read and our write lock
            raced.append(True)
            extra = write(repo, "app/late.py", "def late(): pass\n")
            contextvars.Context().run(store.update, repo, other)  # another process: no shared listing
            extra.unlink()
        return known

    monkeypatch.setattr(store, "_indexed_files", race)
    result = store.update(repo, conn)
    other.close()
    assert raced and result["removed"] == 1
    assert_matches_full(repo, conn, result, tmp_path)


@pytest.mark.parametrize("commit_after_read", [0, 1], ids=["after-scan", "between-reads"])
def test_an_older_scan_does_not_remove_what_another_session_indexed(indexed, tmp_path, monkeypatch, commit_after_read):
    repo, conn, _ = indexed
    write(repo, "app/core.py", "def brand_new(): pass\n")
    other, indexed_files = store.connect(repo), store._indexed_files
    reads = []

    def race(connection):
        def add_and_index():
            write(repo, "app/late.py", "def late(): pass\n")
            contextvars.Context().run(store.update, repo, other)  # another process: no shared listing

        if connection is conn:
            reads.append(True)
            if commit_after_read == 0 and len(reads) == 1:
                add_and_index()
        known = indexed_files(connection)
        if connection is conn and commit_after_read == 1 and len(reads) == 1:
            add_and_index()
        return known

    monkeypatch.setattr(store, "_indexed_files", race)
    with store.share_listing():  # a request caches its listing; the rescan must not reuse it
        result = store.update(repo, conn)
    other.close()
    assert conn.execute("SELECT 1 FROM files WHERE path='app/late.py'").fetchone()
    assert_matches_full(repo, conn, result, tmp_path)


def test_failure_keeps_what_the_caller_already_wrote(indexed, monkeypatch):
    repo, conn, _ = indexed
    conn.execute("INSERT INTO meta(key, value) VALUES('mine', '1')")

    def boom(root):
        raise OSError("boom")

    monkeypatch.setattr(store, "tracked_files", boom)
    with pytest.raises(OSError):
        store.update(repo, conn)
    assert conn.execute("SELECT value FROM meta WHERE key='mine'").fetchone()[0] == "1"
    with pytest.raises(sqlite3.OperationalError):  # our savepoint must not linger inside theirs
        conn.execute("RELEASE ctxmap_update")
