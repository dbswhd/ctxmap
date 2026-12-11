"""Downstream body snippets: shipped when the budget has room, dropped to line numbers when not.

`find`'s `## Downstream` (and `focus`'s depth-2) used to print definition line
numbers only, which forces a second `Read` to see what the next function does.
With budget to spare they now carry the opening ~12 lines of one or two
downstream functions; a tight budget falls back to the cheap form instead of
losing the section.
"""
import pytest
from conftest import _git, write

from ctxmap import cli, find, query, render, store

URLS = '''def section_page_urls(course_id, n):
    base = build_base(course_id)
    return [f"{base}&section={i}" for i in range(1, n + 1)]


def build_base(course_id):
    host = host_of(course_id)
    scheme = "https"
    return f"{scheme}://learn.example/{host}/page"


def host_of(course_id):
    return "learnus" if course_id else "local"
'''

DOM = '''def parse(html):
    tree = Tree(html)
    tree.feed()
    return tree


class Tree:
    def __init__(self, html):
        self.html = html
        self.sections = []

    def feed(self):
        for line in self.html.splitlines():
            self.handle_starttag(line)

    def handle_starttag(self, tag):
        self.sections.append(tag.strip())
        return self.sections
'''


@pytest.fixture()
def chain(tmp_path):
    """section_page_urls -> build_base -> host_of, with parse -> Tree as a second chain."""
    root = tmp_path / "chain"
    root.mkdir()
    _git(root, "init", "-q")
    write(root, "app/__init__.py", "")
    write(root, "app/urls.py", URLS)
    write(root, "app/dom.py", DOM)
    write(root, "app/service.py", '''from app.urls import section_page_urls
from app.dom import parse


def fetch(course_id):
    return [parse(u) for u in section_page_urls(course_id, 3)]
''')
    write(root, "tests/test_urls.py", '''from app.urls import section_page_urls


def test_section_urls():
    assert section_page_urls(1, 2)[0].endswith("&section=1")
''')
    _git(root, "add", "-A")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
    conn = store.connect(root)
    check = store.update(root, conn)
    yield root, conn, check
    conn.close()


def _symbol(conn, name):
    return query.resolve(conn, name)[1]


# --------------------------------------------------------------------------- #
# find / Downstream
# --------------------------------------------------------------------------- #
def test_downstream_ships_a_body_when_budget_allows(chain):
    root, conn, _ = chain
    block = find._downstream_block(conn, _symbol(conn, "section_page_urls"), root=root, budget_left=2000)
    assert block.startswith("## Downstream (2 hops, 1 body head")
    assert "def build_base(course_id):" in block
    assert 'scheme = "https"' in block          # body lines, not just the definition line
    assert "→ host_of" in block                 # second hop still listed by name


def test_downstream_falls_back_to_line_numbers_without_budget(chain):
    root, conn, _ = chain
    block = find._downstream_block(conn, _symbol(conn, "section_page_urls"))
    assert block.startswith("## Downstream (2 hops, definitions only")
    assert "→ build_base  app/urls.py:6" in block
    assert "def build_base(course_id):" not in block
    assert "```" not in block


def test_downstream_snippet_shrinks_when_budget_is_short(chain):
    root, conn, _ = chain
    symbol = _symbol(conn, "section_page_urls")
    rich = find._downstream_block(conn, symbol, root=root, budget_left=2000)
    lean = find._downstream_block(conn, symbol, root=root, budget_left=20)
    assert "body head" in rich
    assert lean.startswith("## Downstream (2 hops, definitions only")
    assert render.count_tokens(lean) < render.count_tokens(rich)


def test_find_payload_renders_the_body_end_to_end(chain):
    root, conn, check = chain
    payload = find.find_payload(root, conn, check, "section=", backend="python", budget=18000)
    text = render.fit(payload, 18000)["text"]
    assert "## Downstream" in text
    assert "def build_base(course_id):" in text
    assert 'scheme = "https"' in text


def test_find_payload_keeps_the_cheap_downstream_at_a_tight_budget(chain):
    root, conn, check = chain
    payload = find.find_payload(root, conn, check, "section=", backend="python", budget=330)
    rendered = render.fit(payload, 330)
    assert "## Downstream (2 hops, definitions only" in rendered["text"]
    assert 'scheme = "https"' not in rendered["text"]


def test_cli_find_passes_the_budget_to_downstream(chain):
    root, _, _ = chain
    res = cli._find_text(str(root), "section=", 18000, 3, 3, False, "python")
    assert "def build_base(course_id):" in res["text"]


def test_one_line_downstream_function_still_ships_its_body(tmp_path):
    """A one-line function's whole body is the answer, so it is not skipped as "too short"."""
    root = tmp_path / "one_liner"
    root.mkdir()
    _git(root, "init", "-q")
    write(root, "app/__init__.py", "")
    write(root, "app/pages.py", '''def section_urls(course_id):
    return [link(course_id, i) for i in range(3)]


def link(course_id, i): return f"/{course_id}&section={i}"
''')
    _git(root, "add", "-A")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
    conn = store.connect(root)
    store.update(root, conn)
    block = find._downstream_block(conn, query.resolve(conn, "section_urls")[1], root=root, budget_left=2000)
    assert block.startswith("## Downstream (2 hops, 1 body head")
    assert 'def link(course_id, i): return f"/{course_id}&section={i}"' in block
    conn.close()


# --------------------------------------------------------------------------- #
# focus / Depth 2
# --------------------------------------------------------------------------- #
def test_focus_depth2_shows_a_second_hop_body(chain):
    root, conn, check = chain
    payload = query.focus_payload(root, conn, "section_page_urls", check, budget=18000)
    text = render.fit(payload, 18000)["text"]
    assert "## Depth 2 (names + 1 second-hop body)" in text
    assert "### host_of" in text
    assert 'return "learnus" if course_id else "local"' in text


def test_focus_depth2_is_names_only_without_budget(chain):
    root, conn, check = chain
    payload = query.focus_payload(root, conn, "section_page_urls", check)
    text = render.fit(payload, 18000)["text"]
    assert "## Depth 2 (names only)" in text
    assert "build_base → host_of" in text


def test_focus_depth2_body_respects_a_small_remainder(chain):
    root, conn, _ = chain
    symbol = _symbol(conn, "section_page_urls")
    callers = query._callers(conn, symbol["name"], symbol["id"], prefer_file=symbol["file"], strict=True)
    callees = query._callees(conn, symbol["id"])
    rich = query._depth2(conn, callers, callees, prefer_file=symbol["file"], root=root, budget_left=2000)
    lean = query._depth2(conn, callers, callees, prefer_file=symbol["file"], root=root, budget_left=30)
    assert "second-hop body" in rich
    assert lean.startswith("## Depth 2 (names only)")
    assert render.count_tokens(lean) < render.count_tokens(rich)
