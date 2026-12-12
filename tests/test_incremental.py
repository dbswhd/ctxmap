"""Incremental index behaviour: add / modify / delete / no-op."""
import sqlite3
import subprocess

import pytest

from conftest import write

from ctxmap import cli, langs, query, store


def _names(conn, rel):
    return {r[0] for r in conn.execute("SELECT name FROM symbols WHERE file=? AND kind<>'module'", (rel,))}


def test_non_database_index_recovers_without_deleting_usage(repo):
    db = store.db_path(repo)
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_bytes(b"not a sqlite database" * 20)
    log = write(repo, ".cache/ctxmap/usage.jsonl", '{"cmd":"map"}\n')
    _, conn, check = cli._open(str(repo))
    try:
        assert check["files"] == 5
        assert log.read_text() == '{"cmd":"map"}\n'
    finally:
        conn.close()


def test_busy_index_is_left_intact(indexed, monkeypatch):
    repo, owner, _ = indexed
    log = write(repo, ".cache/ctxmap/usage.jsonl", '{"cmd":"map"}\n')
    db = store.db_path(repo)
    before = db.stat().st_ino
    owner.execute("BEGIN IMMEDIATE")
    connect = store.connect

    def connect_without_wait(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.execute("PRAGMA busy_timeout=0")
        return conn

    monkeypatch.setattr(store, "connect", connect_without_wait)
    with pytest.raises(sqlite3.OperationalError) as error:
        cli._open(str(repo), full=True)
    assert error.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
    assert db.stat().st_ino == before
    assert log.read_text() == '{"cmd":"map"}\n'
    owner.rollback()


def test_corrupt_index_with_sqlite_sidecars_is_not_replaced(indexed):
    repo, owner, _ = indexed
    db = store.db_path(repo)
    assert owner.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    owner.execute("UPDATE meta SET value='789' WHERE key='count.symbols'")
    owner.commit()
    sidecar = db.with_name(db.name + "-wal")
    before = sidecar.read_bytes()
    with db.open("r+b") as handle:
        handle.write(b"not a sqlite database")
    with pytest.raises(sqlite3.DatabaseError, match="SQLite sidecars"):
        cli._open(str(repo))
    assert db.read_bytes().startswith(b"not a sqlite database")
    assert sidecar.read_bytes() == before


def test_empty_git_listing_does_not_index_ignored_files(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    write(tmp_path, ".git/info/exclude", "ignored.py\n")
    write(tmp_path, "ignored.py", "def ignored(): pass\n")
    assert store.tracked_files(tmp_path) == []


def test_symlink_replacement_is_removed_from_index(indexed, tmp_path):
    repo, conn, _ = indexed
    external = write(tmp_path, "external.py", "def external(): pass\n")
    local = repo / "app/other.py"
    local.unlink()
    local.symlink_to(external)
    assert query.read_lines(repo, "app/other.py") == []
    assert store.update(repo, conn)["removed"] == 1
    assert not _names(conn, "app/other.py")


def test_first_index_counts(indexed):
    repo, conn, check = indexed
    assert check["files"] == 5  # 4 python + README (README is not a code file)
    assert check["symbols"] >= 6
    assert check["edges"] > 0
    assert check["changed"] == 5
    assert {"parse", "normalize", "main"} <= _names(conn, "app/core.py")


def test_no_change_check_is_cheap_and_reports_zero(indexed):
    repo, conn, _ = indexed
    again = store.update(repo, conn)
    assert again["changed"] == 0
    assert again["parse_ms"] == 0.0
    assert again["total_ms"] < 500  # generous on CI; normally tens of ms


def test_modified_file_is_reindexed(indexed):
    repo, conn, _ = indexed
    write(repo, "app/core.py", '''def parse(text):
    return text


def brand_new(flag):
    return flag
''')
    again = store.update(repo, conn)
    assert again["changed"] == 1
    assert again["modified"] == 1
    names = _names(conn, "app/core.py")
    assert "brand_new" in names
    assert "normalize" not in names  # symbol removed with the old body
    # edges that pointed at the removed definition are gone too
    assert not conn.execute(
        "SELECT 1 FROM edges e JOIN symbols s ON s.id=e.src_id"
        " WHERE s.file='app/core.py' AND e.dst_name='normalize'"
    ).fetchone()


def test_deleted_file_drops_rows_and_edges(indexed):
    repo, conn, _ = indexed
    (repo / "app/other.py").unlink()
    again = store.update(repo, conn)
    assert again["removed"] == 1
    assert conn.execute("SELECT 1 FROM files WHERE path='app/other.py'").fetchone() is None
    assert conn.execute("SELECT 1 FROM symbols WHERE file='app/other.py'").fetchone() is None
    assert conn.execute(
        "SELECT 1 FROM edges e JOIN symbols s ON s.id=e.src_id WHERE s.file='app/other.py'"
    ).fetchone() is None


def test_tests_edge_links_test_to_target(indexed):
    repo, conn, _ = indexed
    rows = conn.execute(
        """
        SELECT s.file, s.qualname, e.dst_name, e.line
        FROM edges e JOIN symbols s ON s.id = e.src_id
        WHERE e.kind='tests' AND e.dst_name='parse'
        """
    ).fetchall()
    assert rows, "test file calling parse() should produce a tests edge"
    assert all(langs.is_test_path(r[0]) for r in rows)
    assert any("test_parse" in r[1] for r in rows)
    # a call edge from the test file is promoted, not duplicated as 'tests' from prod code
    kinds = {r[0] for r in conn.execute(
        "SELECT e.kind FROM edges e JOIN symbols s ON s.id=e.src_id"
        " WHERE s.file='app/core.py' AND e.dst_name='parse'")}
    assert "tests" not in kinds


def test_full_rebuild_matches_incremental(indexed):
    repo, conn, first = indexed
    again = store.update(repo, conn, full=True)
    assert again["symbols"] == first["symbols"]
    assert again["edges"] == first["edges"]


def test_index_from_older_extractor_is_rebuilt(tmp_path):
    from ctxmap import langs, store
    (tmp_path / "a.py").write_text("def f(d):\n    return d.get(1)\n")
    conn = store.connect(tmp_path)
    store.update(tmp_path, conn)
    conn.execute("INSERT INTO edges(src_id, dst_name, kind, line) VALUES(1, 'stale', 'calls', 1)")
    conn.execute("UPDATE meta SET value='1' WHERE key='extractor'")
    store.update(tmp_path, conn)
    assert conn.execute("SELECT COUNT(*) FROM edges WHERE dst_name IN ('stale', 'get')").fetchone()[0] == 0
    assert conn.execute("SELECT value FROM meta WHERE key='extractor'").fetchone()[0] == str(langs.EXTRACTOR)


def test_viewer_reads_an_index_from_before_the_member_column(tmp_path):
    import sqlite3
    from ctxmap import store, ui
    (tmp_path / "a.py").write_text("def f():\n    return g()\n\n\ndef g():\n    return 1\n")
    conn = store.connect(tmp_path)
    store.update(tmp_path, conn)
    conn.execute("ALTER TABLE edges DROP COLUMN member")
    conn.commit()
    conn.close()
    graph = ui.graph(tmp_path)
    names = {(graph["nodes"][l["source"]]["name"], graph["nodes"][l["target"]]["name"]) for l in graph["links"]}
    assert ("f", "g") in names
    conn = store.connect(tmp_path)  # the writer adds the column back
    assert "member" in {r[1] for r in conn.execute("PRAGMA table_info(edges)")}


def test_session_reuses_classification_but_checks_files_and_db(indexed, monkeypatch):
    repo, conn, _ = indexed
    session = store.UpdateSession()
    store.update(repo, conn, session=session)
    with monkeypatch.context() as patch:
        patch.setattr(langs, "detect_lang", lambda path: pytest.fail(f"reclassified {path}"))
        assert store.update(repo, conn, session=session)["changed"] == 0

    path = write(repo, "app/other.py", "def replacement(): pass\n")
    assert store.update(repo, conn, session=session)["modified"] == 1
    assert _names(conn, "app/other.py") == {"replacement"}

    with store.connect(repo) as other:
        path.unlink()
        store.update(repo, other)
    assert not _names(conn, "app/other.py")
    write(repo, "app/other.py", "def restored(): pass\n")
    assert store.update(repo, conn, session=session)["added"] == 1
    assert _names(conn, "app/other.py") == {"restored"}
    path.unlink()
    assert store.update(repo, conn, session=session)["removed"] == 1


def test_session_rechecks_directory_symlinks(indexed, tmp_path):
    repo, conn, _ = indexed
    session = store.UpdateSession()
    store.update(repo, conn, session=session)
    directory = repo / "app"
    moved = directory.rename(tmp_path / "outside")
    directory.symlink_to(moved, target_is_directory=True)
    assert store.update(repo, conn, session=session)["removed"] == 4
    assert not _names(conn, "app/core.py")
    directory.unlink()
    moved.rename(directory)
    assert store.update(repo, conn, session=session)["added"] == 4


def test_session_distinguishes_roots_with_identical_listings(tmp_path):
    session = store.UpdateSession()
    for name in ("first", "second"):
        root = tmp_path / name
        write(root, "main.py", f"def {name}(): pass\n")
        with store.connect(root) as conn:
            store.update(root, conn, session=session)
            assert _names(conn, "main.py") == {name}


@pytest.mark.parametrize("command", ["map", "find"])
def test_one_git_listing_per_request(repo, monkeypatch, command):
    calls = []
    run = subprocess.run

    def record(argv, *args, **kwargs):
        if "ls-files" in argv and "--cached" in argv:
            calls.append(argv)
        return run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", record)
    session = store.UpdateSession()

    def request():
        if command == "map":
            return cli._map_text(str(repo), 1200, session=session)
        return cli._find_text(str(repo), "fresh_marker", 1800, 3, 3, False, "python", session=session)

    request()
    assert len(calls) == 1
    write(repo, "app/extra.py", "def fresh_marker(): pass\n")
    write(repo, "new.go", "package main\n")
    result = request()
    assert len(calls) == 2
    assert result["check"]["added"] == 1
    assert ("go 1" if command == "map" else "fresh_marker") in result["text"]


def test_listing_context_resets_on_error_and_keeps_roots_separate(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    write(a, "a.py", "")
    write(b, "b.py", "")
    with pytest.raises(RuntimeError), store.share_listing():
        assert store.tracked_files(a) == ["a.py"]
        assert store.tracked_files(b) == ["b.py"]
        write(a, "other.py", "")
        raise RuntimeError("interrupted request")
    assert set(store.tracked_files(a)) == {"a.py", "other.py"}


def test_listing_decode_preserves_git_names_and_rechecks_same_length_paths(repo):
    old = write(repo, "app/한 글\n1.py", "")
    first = store.tracked_files(repo)
    assert "app/한 글\n1.py" in first
    first.clear()
    assert "app/한 글\n1.py" in store.tracked_files(repo)
    old.rename(repo / "app/한 글\n2.py")
    second = store.tracked_files(repo)
    assert "app/한 글\n1.py" not in second and "app/한 글\n2.py" in second
