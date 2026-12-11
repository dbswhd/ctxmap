"""`find`: search backends, symbol grouping, and 1-hop / 2-hop test linking."""
import json
import os
import shutil
import sys
from pathlib import Path

import pytest
from conftest import _git, write

from ctxmap import cli, find, query, render, store


@pytest.fixture()
def find_ctx(indexed):
    repo, conn, check = indexed
    yield repo, conn, check
    conn.close()


def _payload(repo, conn, check, pattern, **kw):
    return find.find_payload(repo, conn, check, pattern, **kw)


def _text(repo, conn, check, pattern, budget=1800, **kw):
    return render.fit(_payload(repo, conn, check, pattern, **kw), budget)


# --------------------------------------------------------------------------- #
# backends
# --------------------------------------------------------------------------- #
def test_parse_rg_json_counts_files_and_hits(tmp_path):
    events = [
        {"type": "begin", "data": {"path": {"text": "app/core.py"}}},
        {"type": "match", "data": {
            "path": {"text": "./app/core.py"}, "line_number": 4,
            "lines": {"text": "def parse(text):\n"},
            "submatches": [{"start": 4, "end": 9}],
        }},
        {"type": "begin", "data": {"path": {"text": "app/cli.py"}}},
        {"type": "end", "data": {"path": {"text": "./app/cli.py"}}},
        {"type": "summary", "data": {"stats": {}}},
    ]
    hits, files = find._parse_rg_json("\n".join(json.dumps(e) for e in events), tmp_path)
    assert files == 2
    assert [(h.path, h.line, h.text) for h in hits] == [("app/core.py", 4, "def parse(text):")]


def test_search_backends_agree(find_ctx):
    repo, _, _ = find_ctx
    git = find.search(repo, "parse", backend="git")
    python = find.search(repo, "parse", backend="python")
    assert {(h.path, h.line) for h in git.hits} == {(h.path, h.line) for h in python.hits}
    assert git.backend == "git-grep" and python.backend == "python"
    if shutil.which("rg"):
        rg = find.search(repo, "parse", backend="rg")
        assert {(h.path, h.line) for h in rg.hits} == {(h.path, h.line) for h in git.hits}


def test_git_backend_reads_the_same_regex_dialect_as_rg(find_ctx):
    """git grep runs with -E: `\(..\)` is a literal paren, not a BRE group for "normalizetext"."""
    repo, _, _ = find_ctx
    pattern = r"normalize\(text\)"
    git = find.search(repo, pattern, backend="git")
    python = find.search(repo, pattern, backend="python")
    assert git.backend == "git-grep"
    assert {h.path for h in git.hits} == {"app/core.py"}
    assert {(h.path, h.line) for h in git.hits} == {(h.path, h.line) for h in python.hits}
    if shutil.which("rg"):
        rg = find.search(repo, pattern, backend="rg")
        assert {(h.path, h.line) for h in rg.hits} == {(h.path, h.line) for h in git.hits}


def test_smart_case_is_insensitive_without_uppercase(find_ctx):
    repo, _, _ = find_ctx
    lower = find.search(repo, "parse", backend="python")
    upper = find.search(repo, "PARSE", backend="python")
    assert lower.hits and not upper.hits


def test_rg_backend_matches_git_when_available(find_ctx, monkeypatch):
    venv_bin = str(Path(sys.executable).parent)
    monkeypatch.setenv("PATH", venv_bin + os.pathsep + os.environ.get("PATH", ""))
    if shutil.which("rg") is None:
        pytest.skip("ripgrep is not installed in this environment")
    repo, _, _ = find_ctx
    rg = find.search(repo, "parse", backend="rg")
    git = find.search(repo, "parse", backend="git")
    assert rg.backend == "rg"
    assert {(h.path, h.line) for h in rg.hits} == {(h.path, h.line) for h in git.hits}


def test_unknown_backend_is_rejected(find_ctx):
    repo, _, _ = find_ctx
    with pytest.raises(ValueError):
        find.search(repo, "parse", backend="nope")


def test_invalid_regex_fails_loudly(find_ctx):
    repo, _, _ = find_ctx
    with pytest.raises(ValueError, match="invalid regular expression"):
        find.search(repo, "(", backend="python")


# --------------------------------------------------------------------------- #
# grouping + sections
# --------------------------------------------------------------------------- #
def test_hits_group_into_innermost_symbols(find_ctx):
    repo, conn, _ = find_ctx
    found = find.search(repo, "return normalize", backend="python")
    groups = find.group_hits(conn, found, "return normalize")
    assert groups[0].label == "parse"
    assert groups[0].symbol["file"] == "app/core.py"
    assert len(groups[0].hits) == 1


def test_named_symbol_outranks_a_body_only_match(find_ctx):
    repo, conn, _ = find_ctx
    write(repo, "app/store.py", '''class Store:
    def save(self, payload):
        section = payload.get("section")
        return section
''')
    conn.close()
    _git(repo, "add", "-A")
    conn = store.connect(repo)
    store.update(repo, conn)
    found = find.search(repo, "section", backend="python")
    groups = find.group_hits(conn, found, "section")
    # both files contain "section"; only app/store.py has it in a symbol name
    assert groups[0].label.endswith("section") or groups[0].label == "Store.save"
    assert groups[0].path == "app/store.py"
    conn.close()


def test_second_hop_test_is_found_through_the_caller(find_ctx):
    repo, conn, check = find_ctx
    res = _text(repo, conn, check, "normalize")
    # normalize <- parse <- test_parse: no test calls normalize directly
    assert "## Tests" in res["text"]
    assert "2-hop" in res["text"]
    assert "[via parse]" in res["text"]
    assert "test_parse" in res["text"]


def test_tests_for_orders_direct_before_indirect(find_ctx):
    repo, conn, _ = find_ctx
    sym = query.resolve(conn, "normalize")[1]
    rows = query.tests_for(conn, sym)
    assert [r["hop"] for r in rows] == [2, 2]  # test_parse and test_normalize_indirect, both via parse
    assert all(r["via"] == "parse" for r in rows)


def test_direct_test_comes_first(find_ctx):
    repo, conn, _ = find_ctx
    sym = query.resolve(conn, "parse")[1]
    rows = query.tests_for(conn, sym)
    assert rows[0]["hop"] == 1
    assert rows[0]["qualname"] == "test_parse"


@pytest.mark.parametrize("backend", ["git", "python"])
def test_find_shows_source_and_call_site(find_ctx, backend):
    repo, conn, check = find_ctx
    # a regex: bare parens would be a group, so every backend must read `\(..\)` as literal parens
    text = _text(repo, conn, check, r"normalize\(text\)", backend=backend)["text"]
    assert "## parse" in text
    assert "def parse(text):" in text
    assert "## Callers of parse" in text
    assert "normalize(payload)" in text or "normalize(text)" in text


def test_pattern_inside_a_test_is_listed(find_ctx):
    repo, conn, check = find_ctx
    text = _text(repo, conn, check, "assert parse")["text"]
    assert "## Tests holding the pattern" in text
    assert "tests/test_core.py" in text


def test_find_respects_the_budget_and_keeps_the_source(find_ctx):
    repo, conn, check = find_ctx
    found = find.search(repo, "parse", backend="python")
    payload = find.find_payload(repo, conn, check, "parse", found=found)
    tight = render.fit(payload, 150, must_keep=1)
    assert "def parse(text):" in tight["text"]
    assert tight["tokens"] <= 180


def test_find_without_matches_is_empty(find_ctx):
    repo, conn, check = find_ctx
    payload = _payload(repo, conn, check, "no_such_identifier_anywhere")
    assert payload["hits"] == 0
    assert payload["sections"] == []


def test_git_backend_reads_colon_and_unicode_in_paths(repo):
    filename = "service:12:한글.txt"
    write(repo, filename, "other\nunique_git_match\n")
    _git(repo, "add", "--", filename)
    found = find.search(repo, "unique_git_match", backend="git")
    assert [(hit.path, hit.line, hit.text) for hit in found.hits] == [(filename, 2, "unique_git_match")]


def test_find_builds_raw_matches_only_when_requested(find_ctx):
    repo, conn, check = find_ctx
    payload = _payload(repo, conn, check, "normalize", backend="python", include_matches=False)
    assert payload["hits"] and "matches" not in payload
    result = cli._find_text(str(repo), "normalize", 1800, 3, 3, False, "python", include_matches=True)
    assert result["matches"] and result["hits"] == len(result["matches"])


def test_cli_find_prints_and_sets_exit_code(find_ctx, capsys):
    repo, _, _ = find_ctx
    assert cli.main(["find", "normalize", "--root", str(repo), "--backend", "python"]) == 0
    out = capsys.readouterr().out
    assert "# ctxmap find" in out and "def normalize" in out
    assert cli.main(["find", "zzz_missing", "--root", str(repo), "--backend", "python"]) == 1


# --------------------------------------------------------------------------- #
# output diet: a hit no symbol owns is a line and its neighbours, not a dump
# --------------------------------------------------------------------------- #
def _reindexed(repo, conn):
    conn.close()
    _git(repo, "add", "-A")
    conn = store.connect(repo)
    return conn, store.update(repo, conn)


GUIDE = (
    "# guide\n"
    + "".join(f"filler line {i}\n" for i in range(1, 40))
    + "needle here\n"
    + "".join(f"tail line {i}\n" for i in range(1, 20))
)


def test_doc_hit_keeps_two_lines_each_side(find_ctx):
    repo, conn, _ = find_ctx
    write(repo, "docs/guide.md", GUIDE)
    conn, check = _reindexed(repo, conn)
    try:
        payload = find.find_payload(repo, conn, check, "needle", backend="python", max_symbols=1)
        text = render.fit(payload, 1800)["text"]
    finally:
        conn.close()
    assert "## docs/guide.md · 1 hit (line 41)" in text
    assert "needle here" in text
    assert "filler line 39" in text and "filler line 38" in text
    assert "filler line 37" not in text            # 3 lines above is already too much
    assert "tail line 2" in text and "tail line 3" not in text
    assert "filler line 20" not in text             # and the rest of the file is not sent


def test_short_doc_hit_is_still_shown_whole(find_ctx):
    repo, conn, _ = find_ctx
    write(repo, "docs/tiny.md", "# tiny\ntext\nneedle\n" + "".join(f"line {i}\n" for i in range(1, 10)))
    conn, check = _reindexed(repo, conn)
    try:
        text = render.fit(
            find.find_payload(repo, conn, check, "needle", backend="python", max_symbols=1), 1800
        )["text"]
    finally:
        conn.close()
    assert "## docs/tiny.md · 1 hit" in text
    assert "line 9" in text                          # a file this short is cheaper whole


def test_doc_hit_windows_that_touch_are_merged(find_ctx):
    repo, conn, _ = find_ctx
    doc = "".join(f"filler {i}\n" for i in range(1, 20)) + "needle one\nneedle two\n" + "".join(
        f"tail {i}\n" for i in range(1, 20)
    )
    write(repo, "docs/adjacent.md", doc)
    conn, check = _reindexed(repo, conn)
    try:
        text = render.fit(
            find.find_payload(repo, conn, check, "needle", backend="python", max_symbols=1), 1800
        )["text"]
    finally:
        conn.close()
    assert "filler 19" in text and "needle one" in text and "tail 1" in text
    assert text.count("```") == 2                    # one window, not two overlapping ones


def test_find_footer_is_two_compact_lines(find_ctx):
    repo, conn, check = find_ctx
    text = _text(repo, conn, check, "normalize")["text"]
    meta = [ln for ln in text.splitlines() if ln.startswith(("[search]", "[index]", "[more]"))]
    assert meta[0].startswith("[search] ") and "hits" in meta[0] and "ms" in meta[0]
    assert meta[1].startswith("[index] ")
    assert len(meta) <= 3
    assert "incremental check" not in text
    assert "files searched" not in text
