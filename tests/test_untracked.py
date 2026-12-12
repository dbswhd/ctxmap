"""New files that are not `git add`ed yet must be indexed, searched and focused.

`git ls-files --cached --others --exclude-standard` widens the scan to untracked
work while `.gitignore` still keeps generated output and secrets out.
"""
import subprocess

from conftest import _git, write

from ctxmap import cli, find, query, render, store


def _commit_all(root, message="commit"):
    _git(root, "add", "-A")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", message)


def _files(conn):
    return {r[0] for r in conn.execute("SELECT path FROM files")}


def _names(conn, rel):
    return {r[0] for r in conn.execute(
        "SELECT name FROM symbols WHERE file=? AND kind<>'module'", (rel,))}


def test_untracked_python_file_is_indexed(repo):
    write(repo, "app/fresh.py", '''def fresh_handler(value):
    return value + 1
''')
    status = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True
    ).stdout
    assert "app/fresh.py" in status and status.strip().startswith("??")  # really untracked

    conn = store.connect(repo)
    store.update(repo, conn)
    assert "app/fresh.py" in _files(conn)
    assert "fresh_handler" in _names(conn, "app/fresh.py")
    # a symbol that only exists in the untracked file resolves for focus
    assert query.resolve(conn, "fresh_handler")[0] == "symbol"
    conn.close()


def test_untracked_file_is_searchable_by_find(repo):
    write(repo, "app/fresh.py", '''def fresh_handler(value):
    marker_used_nowhere_else = "fresh_token"
    return value
''')
    conn = store.connect(repo)
    check = store.update(repo, conn)
    payload = find.find_payload(repo, conn, check, "fresh_token", backend="python")
    text = render.fit(payload, 1200)["text"]
    assert payload["hits"] == 1
    assert "## fresh_handler · app/fresh.py" in text
    conn.close()


def test_untracked_file_reaches_the_cli_focus(repo, capsys):
    write(repo, "app/fresh.py", '''def fresh_handler(value):
    return value + 1
''')
    assert cli.main(["focus", "fresh_handler", "--root", str(repo)]) == 0
    out = capsys.readouterr().out
    assert "def fresh_handler(value):" in out


def test_gitignored_file_stays_out(repo):
    write(repo, ".gitignore", "generated/\nsecret.py\n")
    _git(repo, "add", ".gitignore")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "ignore rules")
    write(repo, "generated/build.py", "def generated_symbol():\n    return 1\n")
    write(repo, "app/secret.py", "def secret_symbol():\n    return 2\n")
    write(repo, "app/kept.py", "def kept_symbol():\n    return 3\n")

    conn = store.connect(repo)
    store.update(repo, conn)
    files = _files(conn)
    assert "app/kept.py" in files        # untracked, not ignored -> indexed
    assert "generated/build.py" not in files
    assert "app/secret.py" not in files
    conn.close()


def test_untracked_file_removal_cleans_the_index(repo):
    write(repo, "app/temp.py", "def temp_symbol():\n    return 1\n")
    conn = store.connect(repo)
    store.update(repo, conn)
    assert "temp_symbol" in _names(conn, "app/temp.py")

    (repo / "app/temp.py").unlink()
    again = store.update(repo, conn)
    assert again["removed"] == 1
    assert "app/temp.py" not in _files(conn)
    assert query.resolve(conn, "temp_symbol")[0] == "missing"
    conn.close()


def test_untracked_file_made_edits_are_reindexed(repo):
    write(repo, "app/fresh.py", "def first_name():\n    return 1\n")
    conn = store.connect(repo)
    store.update(repo, conn)
    write(repo, "app/fresh.py", "def second_name():\n    return 2\n")
    again = store.update(repo, conn)
    assert again["changed"] == 1
    assert _names(conn, "app/fresh.py") == {"second_name"}
    conn.close()


def test_session_refreshes_untracked_and_ignore_rules(repo):
    session = store.UpdateSession()
    with store.connect(repo) as conn:
        store.update(repo, conn, session=session)
        path = write(repo, "app/new.py", "def fresh(): pass\n")
        assert store.update(repo, conn, session=session)["added"] == 1
        assert _names(conn, "app/new.py") == {"fresh"}
        exclude = write(repo, ".git/info/exclude", "app/new.py\n")
        assert store.update(repo, conn, session=session)["removed"] == 1
        assert "app/new.py" not in _files(conn)
        exclude.write_text("")
        assert store.update(repo, conn, session=session)["added"] == 1
        path.unlink()
        assert store.update(repo, conn, session=session)["removed"] == 1
