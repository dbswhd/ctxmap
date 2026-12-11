"""Incremental index behaviour: add / modify / delete / no-op."""
from conftest import write

from ctxmap import langs, store


def _names(conn, rel):
    return {r[0] for r in conn.execute("SELECT name FROM symbols WHERE file=? AND kind<>'module'", (rel,))}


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
