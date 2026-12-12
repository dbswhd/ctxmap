"""Language extraction and token estimator unit tests."""
from ctxmap import langs, render


def test_python_symbols_and_edges():
    src = b'''import os
from app.llm import classify_error

class Worker(Base):
    def run(self, text):
        return classify_error(text)

def main():
    Worker().run("x")
'''
    syms, edges = langs.extract(src, "python", "pkg/mod.py")
    by_qual = {s.qualname: s for s in syms}
    assert by_qual["pkg.mod"].kind == "module"
    assert by_qual["Worker.run"].start_line == 5
    kinds = {(e.kind, e.dst_name) for e in edges}
    assert ("imports", "os") in kinds
    assert ("imports", "app.llm") in kinds
    assert ("inherits", "Base") in kinds
    assert ("calls", "classify_error") in kinds
    assert ("calls", "run") in kinds


def test_js_ts_extraction():
    src = b'''export function alpha(a) { return beta(a); }
const gamma = (q) => delta(q);
class Thing extends Base { ping() { this.pong(); } }
'''
    syms, edges = langs.extract(src, "javascript", "static/app.js")
    quals = {s.qualname for s in syms}
    assert {"alpha", "gamma", "Thing", "Thing.ping"} <= quals
    dsts = {(e.kind, e.dst_name) for e in edges}
    assert ("calls", "beta") in dsts
    assert ("calls", "pong") in dsts
    assert ("inherits", "Base") in dsts

    ts = b'import {x} from "./mod";\nexport async function load(): Promise<void> { await x(); }\n'
    syms, edges = langs.extract(ts, "typescript", "src/load.ts")
    assert any(s.name == "load" for s in syms)
    assert any(e.kind == "imports" and e.dst_name == "mod" for e in edges)


def test_test_paths_are_recognised():
    assert langs.is_test_path("tests/test_a.py")
    assert langs.is_test_path("test_service.py")
    assert langs.is_test_path("pkg/x_test.py")
    assert not langs.is_test_path("pkg/llm.py")
    assert not langs.is_test_path("app/contest.py")


def test_token_estimator_is_positive_and_monotonic():
    assert render.count_tokens("hello world") >= 2
    assert render.count_tokens("a" * 400) > render.count_tokens("a" * 40)
    assert render.tokenizer_name()


def test_builtin_methods_on_other_receivers_are_not_call_edges():
    src = b'''import os.path
import json as j

class Cache:
    def get(self, k):
        return self.store.get(k)

    def warm(self, d):
        d.get("a")
        ", ".join(d)
        os.path.join("a", "b")
        j.loads("{}")
        super().get(1)
        return self.get("b")
'''
    _, edges = langs.extract(src, "python", "pkg/cache.py")
    calls = sorted((e.dst_name, e.line, e.member) for e in edges if e.kind == "calls")
    # self./super(). calls are method calls; a call into a standard-library module is no edge at all
    assert calls == [("get", 13, True), ("get", 14, True), ("super", 13, False)]

    js = b'''import * as api from "./api";
class Store { load() { this.get(); m.get(1); [1].map(f); api.get(); } }
'''
    _, edges = langs.extract(js, "javascript", "static/store.js")
    assert sorted(e.dst_name for e in edges if e.kind == "calls") == ["get", "get"]  # this.get, api.get


def test_standard_library_calls_never_reach_a_repo_method():
    """`Path(__file__).resolve()` was wired to `AppConfig.resolve`; `datetime.now()` to a repo `now`."""
    src = b'''from pathlib import Path
import os, app.store as st
from datetime import datetime
from app.config import load

def f(store, p):
    Path(__file__).resolve()
    Path(p).parent.mkdir()
    p.resolve()
    datetime.now()
    os.getcwd()
    store.read()
    store.list_courses()
    st.save()
    load()
'''
    _, edges = langs.extract(src, "python", "pkg/f.py")
    calls = sorted((e.dst_name, e.member) for e in edges if e.kind == "calls")
    # store.read() is the accepted loss: `read` is a file method name; self.read() would stay
    assert calls == [("list_courses", True), ("load", False), ("save", False)]


def test_pick_definition_splits_same_named_methods_by_owner():
    d = lambda f, q: {"file": f, "qualname": q}
    dart, sec, fake = d("firm/dart.py", "Dart.get"), d("firm/sec.py", "Sec.get"), d("tests/test_dart.py", "Fake.get")
    # two classes elsewhere define get: `obj.get()` cannot tell which
    assert langs.pick_definition([dart, sec], "firm/run.py") is None
    # a test double does not make a production name ambiguous, and is never its target
    assert langs.pick_definition([dart, fake], "firm/run.py") is dart
    assert langs.pick_definition([fake], "firm/run.py") is None
    # a top-level function is what a bare call means
    top = d("firm/util.py", "get")
    assert langs.pick_definition([dart, sec, top], "firm/run.py") is top
    # the caller's own class first within its file
    a, b = d("m.py", "A.get"), d("m.py", "B.get")
    assert langs.pick_definition([a, b], "m.py", "B.load") is b
    # `obj.resolve()` is a method call: a top-level `resolve` is not its target
    fn, meth = d("app/query.py", "resolve"), d("app/paths.py", "Root.resolve")
    assert langs.pick_definition([fn], "app/ui.py", member=True) is None
    assert langs.pick_definition([fn, meth], "app/ui.py", member=True) is meth
    assert langs.pick_definition([fn], "app/query.py", member=True) is None  # same file too
    # never across languages
    assert langs.pick_definition([d("static/app.js", "readColors.get")], "ctxmap/query.py") is None


SWIFT = b'''import SwiftUI

protocol Store { func load(id: Int) -> Item }

final class LibraryStore: ObservableObject, Store {
    init(api: API) { self.api = api }
    func load(id: Int) -> Item { return api.fetch(id: id) }
    static func shared() -> LibraryStore { LibraryStore(api: .live) }
}

extension LibraryStore {
    func refresh() async throws { _ = try context.fetch(d); self.load(id: 1) }
}

struct ContentView: View {
    var body: some View {
        VStack { Text("hi").padding().onAppear { store.refresh() } }
    }
}

func topLevel(x: Int) -> Int { ExamScope.pages(x) + helper(x) }
'''


def test_swift_types_extensions_and_calls():
    syms, edges = langs.extract(SWIFT, "swift", "App/Library.swift")
    quals = {s.qualname: s.kind for s in syms}
    assert quals["LibraryStore"] == "class" and quals["ContentView"] == "class" and quals["Store"] == "class"
    assert quals["LibraryStore.init"] == quals["LibraryStore.refresh"] == "function"  # extension member
    assert list(quals).count("LibraryStore") == 1  # the extension is not a second symbol
    calls = {(syms[e.src].qualname, e.dst_name, e.member, e.owner) for e in edges if e.kind == "calls"}
    assert ("LibraryStore.refresh", "load", True, "") in calls  # self.load
    assert ("ContentView", "refresh", True, "") in calls
    assert ("topLevel", "pages", True, "ExamScope") in calls  # the receiver names the type
    assert ("topLevel", "helper", False, "") in calls
    names = {e.dst_name for e in edges if e.kind == "calls"}
    assert not names & {"padding", "onAppear", "VStack", "Text"}  # SwiftUI views and modifiers
    assert ("LibraryStore.refresh", "fetch", True, "") not in calls  # context.fetch is SwiftData's
    assert ("LibraryStore.load", "fetch", True, "") in calls  # api.fetch may be the repo's
    inherits = {e.dst_name for e in edges if e.kind == "inherits"}
    assert {"ObservableObject", "Store", "View"} <= inherits
    assert langs.is_test_path("Packages/Kit/Tests/KitTests/StoreTests.swift")


def test_a_type_named_receiver_picks_that_types_method():
    cands = [{"file": "A.swift", "qualname": "Models.pages"}, {"file": "B.swift", "qualname": "ExamScope.pages"}]
    assert langs.pick_definition(cands, "C.swift", "f", member=True) is None  # two classes: ambiguous
    assert langs.pick_definition(cands, "C.swift", "f", member=True, owner="ExamScope")["file"] == "B.swift"


def test_a_swiftui_app_is_an_entry_point(tmp_path):
    from ctxmap import query, store
    (tmp_path / "App").mkdir()
    (tmp_path / "App" / "StudyApp.swift").write_text(
        "import SwiftUI\n\n@main\nstruct StudyApp: App {\n    var body: some Scene { WindowGroup { V() } }\n}\n")
    (tmp_path / "App" / "Model.swift").write_text("struct Model { func run() {} }\n")
    conn = store.connect(tmp_path)
    store.update(tmp_path, conn)
    assert query.entry_points(conn)[0]["name"] == "StudyApp"
    conn.close()

