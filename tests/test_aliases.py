import sqlite3

from ctxmap import query, store, ui


def test_python_alias_callers_use_the_imported_module(tmp_path):
    (tmp_path / "shop").mkdir()
    (tmp_path / "other").mkdir()
    for directory in ("shop", "other"):
        (tmp_path / directory / "prices.py").write_text("def compute_total(): return 42\n")
    (tmp_path / "shop" / "checkout.py").write_text('''from .prices import compute_total as charge
import shop.prices as pricing

def direct():
    return charge()

def namespace():
    return pricing.compute_total()

def scoped():
    from .prices import compute_total as local_charge
    return local_charge()

def shadows_argument(charge):
    return charge()

def shadows_assignment():
    charge = another_function
    return charge()

def equal_name_only():
    return compute_total()
''')
    (tmp_path / "test_prices.py").write_text('''from shop.prices import compute_total as charge
def test_total(): assert charge() == 42
''')
    with store.connect(tmp_path) as conn:
        check = store.update(tmp_path, conn)
        symbol = _symbol(conn, "shop/prices.py", "compute_total")
        assert [(row["name"], bool(row.get("import_alias"))) for row in _callers(conn, symbol)] == [
            ("direct", True), ("namespace", True), ("scoped", True), ("equal_name_only", False),
        ]
        assert [row["name"] for row in _callers(conn, _symbol(conn, "other/prices.py", "compute_total"))] == [
            "equal_name_only",
        ]
        assert [(row["name"], row["hop"]) for row in query.tests_for(conn, symbol)] == [("test_total", 1)]
        assert query.tests_for(conn, _symbol(conn, "other/prices.py", "compute_total")) == []
        callers = dict(query.focus_payload(tmp_path, conn, "shop/prices.py", check)["sections"])["callers"]
        assert callers.count("[import alias]") == 3
        assert "Unmarked calls are name-based candidates." in callers
        outgoing = dict(query.focus_payload(tmp_path, conn, "namespace", check)["sections"])["callees"]
        assert "shop/prices.py" in outgoing
        assert "other/prices.py" not in outgoing


def test_es_alias_callers_keep_source_paths_and_ignore_local_bindings(tmp_path):
    (tmp_path / "checkout").mkdir()
    for directory in ("primary", "secondary", "unrelated"):
        (tmp_path / directory).mkdir()
        (tmp_path / directory / "pricing.ts").write_text("export function total() { return 42; }\n")
    (tmp_path / "checkout" / "main.ts").write_text('''import { total as charge } from '../primary/pricing';
import { total as refund } from '../secondary/pricing.ts';
import type { total as typeOnly } from '../primary/pricing';
export function checkout() { return charge() - refund(); }
export function shadowsParam(charge: () => number) { return charge(); }
export function shadowsDestructuring(data: any) { const { charge } = data; return charge(); }
export function shadowsType() { return typeOnly(); }
''')
    with store.connect(tmp_path) as conn:
        store.update(tmp_path, conn)
        for directory in ("primary", "secondary"):
            symbol = _symbol(conn, f"{directory}/pricing.ts", "total")
            assert [(row["name"], row.get("import_alias")) for row in _callers(conn, symbol)] == [("checkout", True)]
        assert _callers(conn, _symbol(conn, "unrelated/pricing.ts", "total")) == []
        calls = query._callees(conn, _symbol(conn, "checkout/main.ts", "checkout")["id"])
        assert {call["definition"]["file"] for call in calls} == {"primary/pricing.ts", "secondary/pricing.ts"}


def test_old_indexes_are_readable_and_reindex_aliases_once(tmp_path):
    (tmp_path / "prices.py").write_text("def total(): return 42\n")
    client = tmp_path / "checkout.py"
    client.write_text("from prices import total as charge\ndef checkout(): return charge()\n")
    with store.connect(tmp_path) as conn:
        store.update(tmp_path, conn)
        conn.execute("DROP TABLE alias_calls")
        conn.execute("ALTER TABLE edges DROP COLUMN member")
        conn.execute("UPDATE meta SET value='3' WHERE key='extractor'")
    with sqlite3.connect(store.db_path(tmp_path).as_uri() + "?mode=ro", uri=True) as conn:
        conn.row_factory = sqlite3.Row
        assert _callers(conn, _symbol(conn, "prices.py", "total")) == []
    assert ui.pack(tmp_path, "total")["available"]
    with store.connect(tmp_path) as conn:
        assert store.update(tmp_path, conn)["changed"] == 2
        assert store.update(tmp_path, conn)["changed"] == 0
        symbol = _symbol(conn, "prices.py", "total")
        assert [row["name"] for row in _callers(conn, symbol)] == ["checkout"]
        client.write_text("def checkout(): return 0\n")
        assert store.update(tmp_path, conn)["modified"] == 1
        assert _callers(conn, symbol) == []


def test_from_import_submodule_alias_links_attribute_calls(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("")
    (tmp_path / "pkg" / "submod.py").write_text("def fn(): return 42\n")
    (tmp_path / "pkg" / "main.py").write_text('''from pkg import submod as sm

def via_alias():
    return sm.fn()
''')
    with store.connect(tmp_path) as conn:
        check = store.update(tmp_path, conn)
        symbol = _symbol(conn, "pkg/submod.py", "fn")
        assert [(row["name"], row.get("import_alias")) for row in _callers(conn, symbol)] == [("via_alias", True)]
        callers = dict(query.focus_payload(tmp_path, conn, "pkg/submod.py", check)["sections"])["callers"]
        assert callers.count("[import alias]") == 1
        calls = query._callees(conn, _symbol(conn, "pkg/main.py", "via_alias")["id"])
        assert [(call["name"], call["definition"]["file"]) for call in calls] == [("fn", "pkg/submod.py")]


def test_relative_from_import_submodule_alias_links_attribute_calls(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("")
    (tmp_path / "pkg" / "submod.py").write_text("def fn(): return 42\n")
    (tmp_path / "pkg" / "main.py").write_text('''from . import submod as sm

def via_alias():
    return sm.fn()
''')
    with store.connect(tmp_path) as conn:
        store.update(tmp_path, conn)
        symbol = _symbol(conn, "pkg/submod.py", "fn")
        assert [(row["name"], row.get("import_alias")) for row in _callers(conn, symbol)] == [("via_alias", True)]


def test_from_import_value_alias_attribute_calls_stay_unlinked(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("")
    (tmp_path / "pkg" / "thing.py").write_text("def fn(): return 42\ndef attr(): return 1\n")
    (tmp_path / "pkg" / "main.py").write_text('''from pkg import fn as f

def not_a_module_call():
    return f.attr()
''')
    with store.connect(tmp_path) as conn:
        check = store.update(tmp_path, conn)
        # `pkg/fn.py` does not exist, so the submodule reading is dropped and neither name is linked.
        assert _callers(conn, _symbol(conn, "pkg/thing.py", "attr")) == []
        assert _callers(conn, _symbol(conn, "pkg/thing.py", "fn")) == []
        assert query._callees(conn, _symbol(conn, "pkg/main.py", "not_a_module_call")["id"]) == []
        assert check["edges"] >= 1


def test_namespace_and_module_import_aliases_still_link(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("")
    (tmp_path / "pkg" / "submod.py").write_text("def fn(): return 42\n")
    (tmp_path / "pkg" / "main.py").write_text('''import pkg.submod as sm
from pkg.submod import fn as x

def via_namespace():
    return sm.fn()

def via_value():
    return x()
''')
    with store.connect(tmp_path) as conn:
        store.update(tmp_path, conn)
        symbol = _symbol(conn, "pkg/submod.py", "fn")
        assert [(row["name"], row.get("import_alias")) for row in _callers(conn, symbol)] == [
            ("via_namespace", True), ("via_value", True),
        ]


def test_attribute_call_before_the_import_is_not_linked(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("")
    (tmp_path / "pkg" / "submod.py").write_text("def fn(): return 42\n")
    (tmp_path / "pkg" / "main.py").write_text('''def early():
    return sm.fn()

from pkg import submod as sm
''')
    with store.connect(tmp_path) as conn:
        store.update(tmp_path, conn)
        # The alias edge needs the call to follow its import; the name-only candidate stays.
        # (the import binding itself is recorded as kind='imports', not as a call)
        assert conn.execute("SELECT COUNT(*) FROM alias_calls WHERE kind='calls'").fetchone()[0] == 0
        assert [(row["name"], bool(row.get("import_alias")))
                for row in _callers(conn, _symbol(conn, "pkg/submod.py", "fn"))] == [("early", False)]


def test_reexported_name_one_hop_is_followed_to_its_definition(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("from .sub import fn\n")
    (tmp_path / "pkg" / "sub.py").write_text("def fn(): return 42\n")
    (tmp_path / "main.py").write_text('''from pkg import fn as f

def run():
    return f()
''')
    with store.connect(tmp_path) as conn:
        check = store.update(tmp_path, conn)
        symbol = _symbol(conn, "pkg/sub.py", "fn")
        assert [(row["name"], row.get("import_alias")) for row in _callers(conn, symbol)] == [("run", True)]
        assert [(row["name"], row["hop"]) for row in query.tests_for(conn, symbol)] == []
        callers = dict(query.focus_payload(tmp_path, conn, "pkg/sub.py", check)["sections"])["callers"]
        assert callers.count("[import alias]") == 1
        calls = query._callees(conn, _symbol(conn, "main.py", "run")["id"])
        assert [(call["name"], call["definition"]["file"]) for call in calls] == [("fn", "pkg/sub.py")]


def test_reexport_chain_two_hops_is_followed(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("from .api import fn\n")
    (tmp_path / "pkg" / "api.py").write_text("from .core import fn\n")
    (tmp_path / "pkg" / "core.py").write_text("def fn(): return 42\n")
    (tmp_path / "main.py").write_text('''from pkg import fn as f

def run():
    return f()
''')
    with store.connect(tmp_path) as conn:
        store.update(tmp_path, conn)
        symbol = _symbol(conn, "pkg/core.py", "fn")
        assert [(row["name"], row.get("import_alias")) for row in _callers(conn, symbol)] == [("run", True)]
        calls = query._callees(conn, _symbol(conn, "main.py", "run")["id"])
        assert [(call["name"], call["definition"]["file"]) for call in calls] == [("fn", "pkg/core.py")]


def test_reexport_cycle_ends_without_a_definition(tmp_path):
    (tmp_path / "a.py").write_text("from b import fn\n")
    (tmp_path / "b.py").write_text("from a import fn\n")
    (tmp_path / "main.py").write_text('''from a import fn as f

def run():
    return f()
''')
    with store.connect(tmp_path) as conn:
        store.update(tmp_path, conn)
        assert query._alias_definition(conn, "fn", "a", "python") is None
        assert query._alias_definition(conn, "fn", "b", "python") is None
        assert query._callees(conn, _symbol(conn, "main.py", "run")["id"]) == []


def test_a_definition_in_the_module_wins_over_its_reexport(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text('''from .sub import fn

def fn():
    return 1
''')
    (tmp_path / "pkg" / "sub.py").write_text("def fn(): return 42\n")
    (tmp_path / "main.py").write_text('''from pkg import fn as f

def run():
    return f()
''')
    with store.connect(tmp_path) as conn:
        store.update(tmp_path, conn)
        assert [(row["name"], row.get("import_alias"))
                for row in _callers(conn, _symbol(conn, "pkg/__init__.py", "fn"))] == [("run", True)]
        assert _callers(conn, _symbol(conn, "pkg/sub.py", "fn")) == []


def test_two_reexport_sources_leave_the_name_unlinked(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("from .a import fn\nfrom .b import fn\n")
    (tmp_path / "pkg" / "a.py").write_text("def fn(): return 1\n")
    (tmp_path / "pkg" / "b.py").write_text("def fn(): return 2\n")
    (tmp_path / "main.py").write_text('''from pkg import fn as f

def run():
    return f()
''')
    with store.connect(tmp_path) as conn:
        store.update(tmp_path, conn)
        assert query._alias_definition(conn, "fn", "pkg", "python") is None
        assert _callers(conn, _symbol(conn, "pkg/a.py", "fn")) == []
        assert _callers(conn, _symbol(conn, "pkg/b.py", "fn")) == []


def test_import_bindings_never_show_up_as_callers_or_callees(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("from .sub import fn\n")
    (tmp_path / "pkg" / "sub.py").write_text("def fn(): return 42\n")
    (tmp_path / "importer.py").write_text("from pkg import fn\n")
    (tmp_path / "caller.py").write_text('''from pkg import fn as f

def run():
    return f()
''')
    with store.connect(tmp_path) as conn:
        store.update(tmp_path, conn)
        symbol = _symbol(conn, "pkg/sub.py", "fn")
        assert [(row["file"], row["name"]) for row in _callers(conn, symbol)] == [("caller.py", "run")]
        # the module symbol of a file that only imports the name is not a call site
        assert query._callees(conn, _symbol(conn, "importer.py", "importer")["id"]) == []
        assert [row["file"] for row in query.tests_for(conn, symbol)] == []


def _symbol(conn, file, name):
    return dict(conn.execute("SELECT * FROM symbols WHERE file=? AND name=?", (file, name)).fetchone())


def _callers(conn, symbol):
    return query._callers(conn, symbol["name"], symbol["id"], prefer_file=symbol["file"], strict=True)


def test_relative_module_calls_are_package_specific(tmp_path):
    from conftest import write

    write(tmp_path, "pkg/query.py", "def lookup(): pass\n")
    write(tmp_path, "pkg/actions.py", "from . import (store, query)\ndef direct(): query.lookup()\n")
    write(tmp_path, "pkg/sub/view.py", "def nested():\n    from .. import query\n    query.lookup()\n")
    write(tmp_path, "other/query.py", "def lookup(): pass\n")
    write(tmp_path, "other/actions.py", "from . import query\ndef unrelated(): query.lookup()\n")
    conn = store.connect(tmp_path)
    try:
        store.update(tmp_path, conn)
        for path, expected in [("pkg/query.py", {"direct", "nested"}), ("other/query.py", {"unrelated"})]:
            symbol = conn.execute("SELECT * FROM symbols WHERE file=? AND name='lookup'", (path,)).fetchone()
            rows = query._callers(conn, "lookup", symbol["id"], prefer_file=path, strict=True)
            assert {r["name"] for r in rows} == expected
    finally:
        conn.close()
