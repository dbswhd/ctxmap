"""Structural line ranking for live files and recorded output fragments."""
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
