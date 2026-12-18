"""Structural line ranking for live files and recorded output fragments."""
import shlex

import pytest

from ctxmap import read


def test_outline_precedes_body_and_keeps_source_order():
    lines = ["import os", "class C:", "    def run(self):", "        pass", "",
             "def final():", "    pass"]
    ranked = read.ranked_lines(lines, "demo.py")
    assert ranked[:3] == [1, 2, 5]
    assert sorted(ranked) == list(range(len(lines)))
    assert read.ranked_lines([], "") == []


def test_qualified_method_query_includes_body_without_sibling():
    lines = ["class C:", "    def other(self):", "        pass",
             "    def run(self):", "        a = 1", "        b = 2",
             "        return a + b", "    def after(self):", "        pass"]
    ranked = read.ranked_lines(lines, "demo.py", "c.RUN")
    assert ranked[0] == 3
    assert ranked.index(6) < ranked.index(7)


def test_body_match_promotes_enclosing_method_and_local_context():
    lines = ["class C {", "  other() { return 0; }", "  run() {",
             "    const a = 1;", "    const b = 2;", "    const c = 3;",
             "    return needle(a, b, c);", "  }", "}"]
    ranked = read.ranked_lines(lines, "demo.ts", "needle")
    assert ranked[:2] == [6, 2]
    assert ranked.index(5) < ranked.index(3) < ranked.index(1)
    assert ranked.index(7) < ranked.index(3)


def test_excerpt_without_path_and_markdown_sections():
    lines = ["noise", "# First", "more", "## Next", "text", "text", "last", "# End"]
    assert read.ranked_lines(lines, "a.md")[:3] == [1, 3, 7]
    ranked = read.ranked_lines(lines, "", "next")
    assert ranked[0] == 3
    assert ranked.index(6) < ranked.index(7)
    assert read.ranked_lines(["noise", "def last():"], "")[0] == 1


def test_large_input_skips_extraction(monkeypatch):
    monkeypatch.setattr(read, "_MAX_PARSE_CHARS", 10)
    monkeypatch.setattr(read.langs, "extract", lambda *_: pytest.fail("unexpected extraction"))
    lines = ["noise"] * 100 + ["async def work():", "    pass"]
    assert read.ranked_lines(lines, "demo.py")[0] == 100


def test_decorated_outline_prefers_definition_over_decorator():
    lines = ["@register(", "    'foo')", "async def work():", "    pass"]
    assert read.ranked_lines(lines, "demo.py")[0] == 2


def test_read_suggests_unambiguous_qualified_focus_within_budget():
    from ctxmap.inspect_output import preview
    from ctxmap.render import count_tokens

    source = "class C:\n    def run(self):\n        return 1\n" + "# padding\n" * 500
    out = preview(source, mode="read", path="a.py", query="RUN", budget=320)
    assert "ctxmap focus C.run --relations" in out.splitlines()[0]
    assert "2:     def run" in out
    assert count_tokens(out) <= 320
    assert "ctxmap focus" not in preview(source, mode="read", path="a.py", query="run", budget=128)
    assert "ctxmap focus" not in preview(source, mode="inspect", path="a.py", query="run")
    assert "ctxmap focus" not in preview(source, mode="read", path="a.md", budget=320)


def test_focus_hint_never_interpolates_arbitrary_queries_or_ambiguous_names():
    sections = {0: (3, "A.run"), 3: (6, "B.run")}
    for query in ("run", "ru", "run; echo bad", ""):
        assert not read.focus_hint(sections, query)
    assert "focus B.run --relations" in read.focus_hint(sections, "b.run")
    for name in ("evil;echo", "-foo", "a" * 65):
        assert not read.focus_hint({0: (2, name)}, name)
    assert not read.focus_hint({0: (2, "run"), 2: (4, "A.run")}, "run")
    assert not read.focus_hint({0: (2, "A.run")}, ".")


def test_focus_hint_omits_unrelated_or_ambiguous_body_matches():
    lines = ["class C:", "    def one(self):", "        return token",
             "    def two(self):", "        return token", "def sibling(): pass"]
    sections = read._sections(lines, "demo.py")
    for query in ("", "token", "absent"):
        assert not read.focus_hint(sections, query, lines=lines)


@pytest.mark.parametrize(("query", "target"), [
    ("", "Worker"), ("proc", "Worker.process"), ("retry limit", "Worker.process"),
])
def test_read_command_runs_suggested_focus(tmp_path, monkeypatch, capsys, query, target):
    from ctxmap import cli

    monkeypatch.chdir(tmp_path)
    (tmp_path / "worker.py").write_text(
        "class Worker:\n    def process(self):\n        return 'retry limit'\n"
        "    def stop(self): pass\n" + "# padding\n" * 500
    )
    (tmp_path / "client.py").write_text(
        "from worker import Worker\ndef start():\n    return Worker().process()\n"
    )
    args = ["read", "worker.py", "--budget", "320"]
    if query:
        args.extend(["--query", query])
    assert cli.main(args) == 0
    header = capsys.readouterr().out.splitlines()[0]
    command = shlex.split(header.split("callers/tests: ")[-1])
    assert command == ["ctxmap", "focus", target, "--relations"]
    assert cli.main(command[1:]) == 0
    result = capsys.readouterr().out
    assert f"# {target}  worker.py:" in result
    assert "client.py:" in result
