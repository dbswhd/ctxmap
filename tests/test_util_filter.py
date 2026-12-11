"""The plumbing filter: a downstream body that is only a helper is dropped to its line.

`find`'s `## Downstream` and `focus`'s `## Depth 2` ship body heads when the
budget has room. That is right for the flow a query is about (`parse`,
`Node.walk` in a DOM module) and wrong for plumbing (`read_text`,
`AppConfig.resolve`, `retry_io`): 12 lines of helper that say nothing about the
question, in every answer. `query.util_reason` decides, and the definition line
stays either way.
"""
import pytest
from conftest import _git, write

from ctxmap import find, query, render, store

FSUTIL = '''def read_text(path):
    return retry_io(lambda: open(path).read())


def retry_io(fn, attempts=3):
    for _ in range(attempts):
        return fn()
'''

DOM = '''from app.fsutil import read_text


def parse_page(path):
    return build_tree(read_text(path))


def build_tree(text):
    tree = Tree(text)
    return tree.normalize()


class Tree:
    def __init__(self, text):
        self.text = text

    def normalize(self):
        return self.text.strip()
'''


@pytest.fixture()
def utilrepo(tmp_path):
    """A plumbing module (`fsutil.py`), a generic-name hub, and a domain chain."""
    root = tmp_path / "utilrepo"
    root.mkdir()
    _git(root, "init", "-q")
    write(root, "app/__init__.py", "")
    write(root, "app/fsutil.py", FSUTIL)
    write(root, "app/dom.py", DOM)

    # a generic name called for real from 6 files, and as `client.fetch(...)`
    # from 12 files that never import its definition: the name is generic
    write(root, "app/registry.py", "def fetch(key):\n    return key\n")
    for i in range(6):
        write(root, f"app/use{i}.py",
              f"from app.registry import fetch\n\n\ndef run{i}():\n    return fetch('k{i}')\n")
    for i in range(12):
        write(root, f"app/noise{i}.py",
              f"def step{i}(client):\n    return client.fetch('k')\n")

    # a distinctive domain name called from many files, all of them importers
    write(root, "app/parser.py", "def parse_document(text):\n    return text.strip()\n")
    for i in range(6):
        write(root, f"app/page{i}.py",
              f"from app.parser import parse_document\n\n\ndef load{i}(text):\n    return parse_document(text)\n")

    _git(root, "add", "-A")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
    conn = store.connect(root)
    store.update(root, conn)
    yield root, conn
    conn.close()


def _symbol(conn, name):
    return query.resolve(conn, name)[1]


# --------------------------------------------------------------------------- #
# the rule
# --------------------------------------------------------------------------- #
def test_plumbing_module_names():
    assert query.plumbing_module("app/fsutil.py")
    assert query.plumbing_module("app/config.py")
    assert query.plumbing_module("src/helpers.js")
    assert not query.plumbing_module("app/dom.py")
    assert not query.plumbing_module("app/parser.py")


def test_util_module_is_plumbing_whatever_its_fanout(utilrepo):
    _, conn = utilrepo
    assert query.util_reason(conn, _symbol(conn, "read_text")) == "util module"
    assert query.util_reason(conn, _symbol(conn, "retry_io")) == "util module"


def test_domain_symbol_is_kept(utilrepo):
    _, conn = utilrepo
    assert query.util_reason(conn, _symbol(conn, "build_tree")) is None
    assert query.util_reason(conn, _symbol(conn, "parse_page")) is None


def test_generic_name_hub_is_plumbing(utilrepo):
    """12 of 18 name-level callers are a same-named method on another type."""
    _, conn = utilrepo
    assert query.util_reason(conn, _symbol(conn, "fetch")).startswith("hub, ")


def test_distinctive_name_called_from_many_importers_is_kept(utilrepo):
    """`parse_document` has 6 production files too, but they all import it."""
    _, conn = utilrepo
    fan = query.call_fanout(conn, "parse_document", "app/parser.py")
    assert fan["files"] >= query.UTIL_FILES          # fan-out alone would have flagged it
    assert fan["related_callers"] == fan["callers"]  # ... but it is the real thing
    assert query.util_reason(conn, _symbol(conn, "parse_document")) is None


# --------------------------------------------------------------------------- #
# find / Downstream
# --------------------------------------------------------------------------- #
def test_downstream_drops_the_util_body_and_keeps_its_line(utilrepo):
    root, conn = utilrepo
    block = find._downstream_block(conn, _symbol(conn, "parse_page"), root=root, budget_left=2000)
    assert "→ read_text  app/fsutil.py:1" in block       # line number stays
    assert "util module, body skipped" in block
    assert "def read_text(path):" not in block           # body does not
    assert "retry_io" not in block.split("→ read_text")[1].split("\n")[0]


def test_downstream_body_budget_moves_on_to_the_domain_function(utilrepo):
    root, conn = utilrepo
    block = find._downstream_block(conn, _symbol(conn, "parse_page"), root=root, budget_left=2000)
    assert "1 body head" in block
    assert "1 util left as lines" in block
    assert "def build_tree(text):" in block
    assert "return tree.normalize()" in block


def test_downstream_util_filter_is_cheaper_than_the_body(utilrepo):
    root, conn = utilrepo
    symbol = _symbol(conn, "parse_page")
    filtered = find._downstream_block(conn, symbol, root=root, budget_left=2000)
    plain = find._downstream_block(conn, symbol)          # no root -> no bodies at all
    assert "def read_text" not in filtered
    assert render.count_tokens(filtered) < render.count_tokens(plain) + 200


def test_find_payload_end_to_end(utilrepo):
    root, conn = utilrepo
    payload = find.find_payload(root, conn, store.update(root, conn), "read_text", backend="python",
                                budget=18000)
    text = render.fit(payload, 18000)["text"]
    assert "## Downstream" in text
    assert "body skipped" in text


# --------------------------------------------------------------------------- #
# focus / Depth 2
# --------------------------------------------------------------------------- #
def test_depth2_leaves_the_util_as_a_name(utilrepo):
    root, conn = utilrepo
    symbol = _symbol(conn, "parse_page")
    callers = query._callers(conn, symbol["name"], symbol["id"], prefer_file=symbol["file"], strict=True)
    callees = query._callees(conn, symbol["id"])
    block = query._depth2(conn, callers, callees, prefer_file=symbol["file"], root=root,
                          budget_left=2000, limit=20)
    assert "read_text → retry_io" in block          # the name is still there
    assert "def retry_io(fn, attempts=3):" not in block
    assert "util left as names" in block


def test_depth2_still_ships_the_domain_body(utilrepo):
    root, conn = utilrepo
    payload = query.focus_payload(root, conn, "parse_page", store.update(root, conn), budget=18000)
    text = render.fit(payload, 18000)["text"]
    assert "### Tree.normalize" in text
    assert "return self.text.strip()" in text
