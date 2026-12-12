"""map / focus rendering, snippet content and budget trimming."""
import re
import subprocess

from conftest import write

from ctxmap import cli, query, render, store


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


def test_budget_counts_final_unicode_text_and_returns_only_fitted_sections():
    source = "## Source\n" + "토큰 예산 한글 테스트🚀\n" * 100
    payload = {"title": "# ctxmap focus", "subtitle": "root /example",
               "sections": [("source", source), ("file:{other}", "another section")],
               "footer": "[index] changed 1"}
    fitted = render.fit(payload, 100, details=True)
    kept = fitted["section_details"][0]
    assert kept["truncated"] and kept["kept"]
    assert kept["text"] in fitted["text"] and source not in fitted["text"]
    assert kept["tokens"] == render.count_tokens(kept["text"])
    assert fitted["tokens"] == render.count_tokens(fitted["text"]) <= 100
    assert render.fit(payload, 0)["text"] == ""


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


# --------------------------------------------------------------------------- #
# focus <file>: a short file is the file, not the file plus a copy of its outline
# --------------------------------------------------------------------------- #
def _reindex(repo, conn):
    conn.close()
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    conn = store.connect(repo)
    return conn, store.update(repo, conn)


SHORT_FILE = 'def alpha(x):\n    return step(x)\n\n\ndef step(x):\n    return x + 1\n' + "".join(
    f"# note {i}\n" for i in range(1, 40)
)


def test_short_file_focus_adds_one_index_line_not_an_outline(indexed):
    repo, conn, check = indexed
    write(repo, "app/short.py", SHORT_FILE)
    conn, check = _reindex(repo, conn)
    try:
        text = render.fit(query.focus_payload(repo, conn, "app/short.py", check), 1800)["text"]
    finally:
        conn.close()
    assert "## Symbols (2) · alpha:1 · step:5" in text   # names and lines, once
    assert "## Source · whole file" in text
    assert "def alpha(x):" in text and "return x + 1" in text
    # no signature table: every row of it would repeat a line of the source above
    assert not re.search(r"^  alpha\s+1-2\s", text, re.M)
    # title, root, the one index line and the source heading - nothing else in front
    assert len(text.split("## Source", 1)[0].splitlines()) <= 5


def test_short_file_focus_keeps_its_callers(indexed):
    """The diet buys room for the part only ctxmap can add."""
    repo, conn, check = indexed
    write(repo, "app/short.py", SHORT_FILE)
    conn, check = _reindex(repo, conn)
    try:
        text = render.fit(query.focus_payload(repo, conn, "app/short.py", check), 1800)["text"]
    finally:
        conn.close()
    assert "## Source · whole file" in text
    assert "## Callers" in text or "## Callees" in text or "## Depth 2" in text


def test_short_file_focus_keeps_the_source_under_a_tight_budget(indexed):
    """The pack may lose its tail, never the file it was asked about."""
    repo, conn, check = indexed
    write(repo, "app/short.py", SHORT_FILE)
    conn, check = _reindex(repo, conn)
    try:
        tight = render.fit(query.focus_payload(repo, conn, "app/short.py", check), 140)
    finally:
        conn.close()
    assert "def alpha(x):" in tight["text"]
    assert any(t.startswith("source") for t in tight["trimmed"])   # cut, not dropped


def test_long_file_focus_keeps_the_signature_outline(indexed):
    repo, conn, check = indexed
    body = 'def alpha(x):\n    return x\n\n\n' + "".join(f"def f{i}(x):\n    return x + {i}\n\n\n" for i in range(1, 50))
    write(repo, "app/long.py", body)
    conn, check = _reindex(repo, conn)
    try:
        text = render.fit(query.focus_payload(repo, conn, "app/long.py", check), 1800)["text"]
    finally:
        conn.close()
    assert re.search(r"^## Symbols \(\d+\)$", text, re.M)
    assert re.search(r"^  alpha\s+1-2\s+def alpha\(x\)", text, re.M)
    assert "whole file not sent" in text


def test_long_file_without_symbols_shows_its_head(indexed):
    """A module of assignments has no symbols to pack; an empty source block is no answer."""
    repo, conn, check = indexed
    write(repo, "app/consts.py", "".join(f"VALUE_{i} = {i}\n" for i in range(1, 140)))
    conn, check = _reindex(repo, conn)
    try:
        text = render.fit(query.focus_payload(repo, conn, "app/consts.py", check), 1800)["text"]
    finally:
        conn.close()
    assert "## Source · first 60 of 139 lines" in text
    assert "VALUE_1 = 1" in text
    assert "VALUE_62 = 62" not in text


def test_line_gutter_is_as_wide_as_the_file():
    lines = [f"line {i}" for i in range(1, 200)]
    assert query.numbered(lines, 1, 120).splitlines()[0].startswith("  1| ")
    assert query.numbered(lines, 1, 120).splitlines()[-1].startswith("120| ")
    short = [f"line {i}" for i in range(1, 11)]
    assert query.numbered(short, 1, 10).splitlines()[0].startswith(" 1| ")
    assert query.numbered(short, 1, 10).splitlines()[-1].startswith("10| ")
    # one width per file, so a window at line 8 lines up with one at line 150
    wide = [f"line {i}" for i in range(1, 1200)]
    assert query.numbered(wide, 8, 10).splitlines()[0].startswith("   8| ")


def test_tight_packs_signal_trimming_even_without_telemetry(monkeypatch):
    payload = {"title": "Trace", "subtitle": "경로",
               "sections": [("source", "한글 text 🚀\n" * 90), ("tests", "extra")]}
    for mode in ("auto", "chars"):
        monkeypatch.setattr(render, "_MODE", mode)
        monkeypatch.setattr(render, "_state", {"enc": None, "tried": False})
        for budget in (0, 1, 2, 4, 8, 16, 60, 140, 250):
            pack = render.fit(payload, budget)
            assert pack["trimmed"]
            assert pack["tokens"] == render.count_tokens(pack["text"]) <= budget
            if budget >= render.count_tokens("trimmed: …"):
                assert "trimmed:" in pack["text"]
            elif budget:
                assert "…" in pack["text"]


def test_long_symbol_keeps_caller_and_test_locations(indexed):
    repo, conn, _ = indexed
    write(repo, "app/long.py", "def calculate(value):\n" + "    value = value + 1\n" * 120 +
          "    return value\n")
    write(repo, "app/outer.py", "from . import long\ndef run():\n    return long.calculate(1)\n")
    write(repo, "tests/test_long.py", "from app.long import calculate\n"
          "def test_calc():\n    assert calculate(0) == 120\n")
    payload = query.focus_payload(repo, conn, "calculate", store.update(repo, conn))
    packed = render.fit(payload, 512, details=True)
    text = packed["text"]
    assert "def calculate" in text and "run  app/outer.py:3" in text
    assert "test_calc  tests/test_long.py:2" in text
    assert "trimmed: source(truncated)" in text and "--budget 1024" in text
    assert "callers(locations)" in packed["trimmed"] and "tests(locations)" in packed["trimmed"]
    assert text.count("```") == 2
    assert packed["tokens"] == render.count_tokens(text) <= 512
    assert all(s["text"] in text for s in packed["section_details"] if s["kept"])
    full = render.fit(payload, 5000)
    assert not full["trimmed"] and "assert calculate(0)" in full["text"]


def test_history_is_skipped_if_previous_sections_use_the_budget(indexed, monkeypatch):
    repo, conn, check = indexed
    calls = []
    monkeypatch.setattr(query.gitx, "file_log", lambda *args: calls.append(args))
    for target in ("parse", "app/core.py"):
        for budget in (0, 60):
            query.focus_payload(repo, conn, target, check, budget=budget)
    assert calls == []
    query.focus_payload(repo, conn, "parse", check, budget=5000)
    assert len(calls) == 1


def test_relations_avoids_source_and_history(indexed, monkeypatch, capsys):
    repo, conn, check = indexed

    def unexpected(*args):
        raise AssertionError("relations must not read source or history")

    monkeypatch.setattr(query, "read_lines", unexpected)
    monkeypatch.setattr(query.gitx, "file_log", unexpected)
    assert cli.main(["focus", "parse", "--root", str(repo), "--relations", "--json"]) == 0
    import json
    result = json.loads(capsys.readouterr().out)
    assert result["budget"] == 256 and result["tokens"] <= 256
    assert "## Source" not in result["text"] and "## Callers" in result["text"]
    assert "## Tests" in result["text"] and "normalize" in result["text"]
    assert cli.main(["focus", "app/core.py", "--relations", "--root", str(repo)]) == 2
    assert "require a symbol" in capsys.readouterr().out
