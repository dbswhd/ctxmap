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
