"""map / focus rendering, snippet content and budget trimming."""
import subprocess

from conftest import write

from ctxmap import cli, query, render


def _indexed(repo):
    """Fresh conn + check for each test (cli helpers open their own)."""
    return repo


def test_map_lists_entry_points_hubs_and_modules(indexed):
    repo, conn, check = indexed
    payload = query.map_payload(repo, conn, check, check)
    text = render.fit(payload, 1200)["text"]
    assert "## Entry points" in text
    assert "app/cli.py" in text
    assert "## Hubs" in text
    assert "## Modules" in text
    assert "app" in text and "tests" in text
    assert text.startswith("# ctxmap map")


def test_focus_shows_real_source_and_caller_snippets(indexed):
    repo, conn, check = indexed
    payload = query.focus_payload(repo, conn, "parse", check)
    text = render.fit(payload, 1800)["text"]
    assert "def parse(text):" in text
    assert "return normalize(text)" in text            # body of the target
    assert "## Callers" in text
    assert "parse(payload)" in text                    # real call site in app/other.py
    assert "## Tests" in text
    assert "assert parse(\" A \") == \"a\"" in text      # real test snippet
    assert "## Recent changes" in text


def test_focus_by_file_and_missing_target(indexed):
    repo, conn, check = indexed
    by_file = render.fit(query.focus_payload(repo, conn, "app/other.py", check), 1500)["text"]
    assert "handle" in by_file and "def handle(payload):" in by_file
    missing = query.focus_payload(repo, conn, "no_such_symbol", check)
    assert missing["kind"] == "missing"


def test_focus_reports_candidates_for_ambiguous_names(indexed):
    repo, conn, check = indexed
    write(repo, "app/dup.py", "def parse(x):\n    return x\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)  # ctxmap scans tracked files
    from ctxmap import store

    store.update(repo, conn)
    payload = query.focus_payload(repo, conn, "parse", check)
    assert payload["candidates"], "second definition of parse should be reported"


def test_budget_trims_sections_and_reports_tokens(indexed):
    repo, conn, check = indexed
    full = render.fit(query.focus_payload(repo, conn, "parse", check), 4000)
    tight = render.fit(query.focus_payload(repo, conn, "parse", check), 120)
    assert full["tokens"] > tight["tokens"] or tight["trimmed"]
    assert tight["tokens"] <= 160  # header + truncated source stays close to budget
    assert tight["trimmed"], "tight budget must report what was cut"
    assert "def parse(text):" in tight["text"]  # the must-keep section survives


def test_budget_monotonic_on_map(indexed):
    repo, conn, check = indexed
    payload = query.map_payload(repo, conn, check, check)
    small = render.fit(payload, 120)
    big = render.fit(payload, 1200)
    assert small["tokens"] <= 160
    assert big["tokens"] >= small["tokens"]
    assert small["sections"] <= big["sections"]


def test_cli_map_and_focus_json(indexed, capsys, monkeypatch):
    repo, conn, check = indexed
    conn.close()
    assert cli.main(["map", "--root", str(repo), "--json"]) == 0
    out = capsys.readouterr().out
    assert '"text"' in out and "ctxmap map" in out
    assert cli.main(["focus", "parse", "--root", str(repo), "--json"]) == 0
    out = capsys.readouterr().out
    assert '"tokens"' in out
    assert cli.main(["stats", "--root", str(repo)]) == 0
