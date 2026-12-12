"""`map` surfaces the files under edit (`git status`) and prefers their hubs."""
import subprocess

from conftest import _git, write

from ctxmap import query, render, store


def _status(repo):
    return subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True
    ).stdout


def _section_names(payload):
    return [name for name, _ in payload["sections"]]


def test_clean_tree_has_no_working_tree_section(indexed):
    repo, conn, check = indexed
    payload = query.map_payload(repo, conn, check, check)
    assert "working tree" not in _section_names(payload)
    assert payload["working"]["files"] == 0


def test_map_lists_modified_and_untracked_files_first(indexed):
    repo, conn, check = indexed
    write(repo, "app/core.py", '''"""core helpers (edited)."""


def parse(text):
    return normalize(text)


def normalize(text):
    return " ".join(text.split()).lower()


def main(argv=None):
    return parse(" x ")
''')
    write(repo, "app/fresh.py", "def fresh_symbol():\n    return 1\n")
    store.update(repo, conn)
    assert "M app/core.py" in _status(repo).replace("  ", " ")
    assert "?? app/fresh.py" in _status(repo)

    payload = query.map_payload(repo, conn, check, check)
    names = _section_names(payload)
    assert names[0] == "working tree"  # first, so a short budget still keeps it

    text = render.fit(payload, 1200)["text"]
    assert "## Working tree (" in text
    assert "M  app/core.py" in text
    assert "?? app/fresh.py" in text
    assert "untracked" in text
    assert "3 symbols" in text  # the edited file's symbol count comes from the index
    assert payload["working"]["files"] == 2
    assert payload["working"]["insertions"] >= 1


def test_working_tree_survives_a_tight_budget(indexed):
    repo, conn, check = indexed
    write(repo, "app/core.py", "def parse(text):\n    return text\n")
    store.update(repo, conn)
    payload = query.map_payload(repo, conn, check, check)
    # The header carries the absolute tmp path (long on macOS), so size the budget from it.
    header = render.count_tokens(f"{payload['title']}\n{payload['subtitle']}\n")
    tight = render.fit(payload, header + 40)
    assert tight["trimmed"]  # still tight: something below the working tree was cut
    assert "## Working tree" in tight["text"]
    assert "app/core.py" in tight["text"]


def test_staged_change_is_reported_as_added(indexed):
    repo, conn, check = indexed
    write(repo, "app/staged.py", "def staged_symbol():\n    return 1\n")
    _git(repo, "add", "app/staged.py")
    store.update(repo, conn)
    payload = query.map_payload(repo, conn, check, check)
    text = render.fit(payload, 1200)["text"]
    assert "A  app/staged.py" in text


def test_deleted_file_is_marked_not_indexed(indexed):
    repo, conn, check = indexed
    (repo / "app/other.py").unlink()
    store.update(repo, conn)
    payload = query.map_payload(repo, conn, check, check)
    text = render.fit(payload, 1200)["text"]
    assert "D  app/other.py" in text


def test_hub_definitions_in_working_files_rank_first(tmp_path):
    root = tmp_path / "boost"
    root.mkdir()
    _git(root, "init", "-q")
    write(root, "lib/__init__.py", "")
    write(root, "lib/alpha.py", "def alpha(x):\n    return x\n")
    write(root, "lib/beta.py", "def beta(x):\n    return x\n")
    for i in (1, 2):
        write(root, f"callers/a{i}.py", f"from lib.alpha import alpha\n\n\ndef run_a{i}():\n    return alpha({i})\n")
    for i in (1, 2, 3):
        write(root, f"callers/b{i}.py", f"from lib.beta import beta\n\n\ndef run_b{i}():\n    return beta({i})\n")
    _git(root, "add", "-A")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")

    conn = store.connect(root)
    check = store.update(root, conn)
    plain = query.hubs(conn, working=frozenset())
    assert [h["name"] for h in plain][:2] == ["beta", "alpha"]  # more callers wins

    boosted = query.hubs(conn, working={"lib/alpha.py"})
    assert boosted[0]["name"] == "alpha"
    assert boosted[0]["working"] is True
    assert plain[0]["working"] is False

    # leave alpha.py dirty so the map has a working-tree section to tag
    write(root, "lib/alpha.py", "def alpha(x):\n    return x + 1\n")
    store.update(root, conn)

    payload = query.map_payload(root, conn, check, check)
    text = render.fit(payload, 1200)["text"]
    assert "## Working tree" in text and "lib/alpha.py" in text
    assert "## Hubs" in text
    assert "editing" in text  # the hub in the edited file is tagged
    conn.close()


def test_map_names_source_it_cannot_parse_and_skips_vendored_code(indexed):
    """A Go service beside a Python one must not look like a Python repo, and a committed
    minified bundle must not put its names in the hubs."""
    repo, conn, _ = indexed
    write(repo, "svc/main.go", "package main\n")
    write(repo, "svc/util.go", "package main\n")
    write(repo, "static/vendor/katex.js", "function setAttribute(){}\n")
    write(repo, "static/chart.min.js", "function h(){}\n")
    check = store.update(repo, conn)
    indexed_files = {r[0] for r in conn.execute("SELECT path FROM files")}
    assert "static/vendor/katex.js" not in indexed_files and "static/chart.min.js" not in indexed_files
    payload = query.map_payload(repo, conn, check, check)
    text = dict(payload["sections"])["not indexed"]
    assert "go 2" in text


def test_the_index_folder_ignores_itself(indexed):
    repo, _, _ = indexed
    assert (repo / ".cache" / "ctxmap" / ".gitignore").read_text(encoding="utf-8") == "*\n"
    assert ".cache" not in _status(repo)


def test_a_name_only_its_own_file_calls_does_not_lead_the_hubs(tmp_path):
    root = tmp_path / "small"
    root.mkdir()
    _git(root, "init", "-q")
    inner = "".join(f"def use{i}():\n    return h()\n\n\n" for i in range(6))
    write(root, "static/app.py", "def h():\n    return 1\n\n\n" + inner)
    write(root, "lib/core.py", "def shared():\n    return 1\n")
    for i in (1, 2):
        write(root, f"lib/u{i}.py", f"from lib.core import shared\n\n\ndef run{i}():\n    return shared()\n")
    conn = store.connect(root)
    check = store.update(root, conn)
    hubs = query.hubs(conn)
    assert [h["name"] for h in hubs][:2] == ["shared", "h"]  # 6 calls in one file rank below 2 files
    assert hubs[0]["files"] == 2 and hubs[1]["files"] == 0
    text = render.fit(query.map_payload(root, conn, check, check), 1200)["text"]
    assert "← 2 other files" in text and "← its own file only" in text
    conn.close()


def test_an_old_ctxmap_folder_moves_under_cache(tmp_path):
    old = tmp_path / ".ctxmap"
    old.mkdir()
    (old / "usage.jsonl").write_text('{"cmd":"map"}\n', encoding="utf-8")
    assert store.db_path(tmp_path) == tmp_path.resolve() / ".cache" / "ctxmap" / "index.db"
    assert not old.exists()
    assert (tmp_path / ".cache" / "ctxmap" / "usage.jsonl").read_text(encoding="utf-8") == '{"cmd":"map"}\n'
