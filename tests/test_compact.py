"""MCP's default find/focus answer: locations only, the full pack on request."""
from conftest import write

from ctxmap import cli, find, mcp_server, render


def call(repo, name, **arguments):
    return mcp_server._call(name, {"root": str(repo), **arguments})["content"][0]["text"]


def test_find_is_compact_until_detail_is_asked(repo):
    short = call(repo, "ctxmap_find", pattern="normalize")
    assert "app/core.py\n" in short and "  5 parse: return normalize(text)" in short
    assert "```" not in short and "detail=true" in short
    full = call(repo, "ctxmap_find", pattern="normalize", detail=True)
    assert "def normalize(text):" in full and "```" in full
    assert call(repo, "ctxmap_find", pattern="normalize", budget=4000) == short
    assert render.count_tokens(call(repo, "ctxmap_find", pattern="normalize", budget=60)) <= 60


def test_find_cli_keeps_the_full_pack(repo, capsys):
    cli.main(["find", "normalize", "--root", str(repo)])
    assert "```" in capsys.readouterr().out


def test_find_no_hits(repo):
    text = call(repo, "ctxmap_find", pattern="absent_needle")
    assert "0 hits" in text and "omitted" not in text and "detail=true" not in text


def test_find_shares_the_room_between_files_and_counts_the_rest(repo):
    write(repo, "app/busy.py", "".join(f"def busy_{i}():\n    return 'needle {i}'\n\n" for i in range(60)))
    for i in range(3):
        write(repo, f"app/quiet{i}.py", f"def quiet_{i}():\n    return 'needle'\n")
    text = call(repo, "ctxmap_find", pattern="needle")
    assert render.count_tokens(text) <= find.COMPACT_TOKENS
    for i in range(3):
        assert f"app/quiet{i}.py" in text
    assert "63 hits · 63 symbols · 4 files" in text and "omitted: " in text
    assert "\nalso: app/busy.py:" in text
    shown = int(text.split("omitted: ")[1].split()[0])
    assert 0 < shown < 63


def test_find_multiple_hits_and_long_korean_line(repo):
    write(repo, "app/ko.py", "def 인사():\n    a = '" + "가" * 200 + " 안녕하세요 " + "나" * 200
          + "'\n    b = '안녕하세요'\n    return a, b\n")
    text = call(repo, "ctxmap_find", pattern="안녕하세요")
    assert "  2,3 인사: …" in text and "안녕하세요" in text.split("인사: ")[1]
    assert render.count_tokens(text) <= find.COMPACT_TOKENS


def test_focus_symbol_is_compact_and_files_and_ranges_are_not(repo):
    short = call(repo, "ctxmap_focus", target="parse")
    assert "app/core.py:4" in short and "handle  app/other.py:5" in short
    assert "## Source" not in short and "detail=true" in short
    assert "## Source" in call(repo, "ctxmap_focus", target="parse", detail=True)
    assert call(repo, "ctxmap_focus", target="parse", budget=4000) == short
    assert render.count_tokens(call(repo, "ctxmap_focus", target="parse", budget=60)) < render.count_tokens(short)
    assert "## Source" in call(repo, "ctxmap_focus", target="parse", detail=True, budget=900)
    bare = call(repo, "ctxmap_focus", target="parse", relations=True)
    assert "## Source" not in bare and "detail=true" not in bare
    assert "def parse(text):" in call(repo, "ctxmap_focus", target="app/core.py")
    assert "def parse(text):" in call(repo, "ctxmap_focus", target="app/core.py:4-6")
    assert "not found" in call(repo, "ctxmap_focus", target="nothing_at_all")
