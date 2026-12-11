"""tree-sitter based symbol / edge extraction for Python, JavaScript and TypeScript.

One parse per file yields:
  * symbols - the module itself plus every def/class/method (kind, line span, signature)
  * edges   - calls, imports, inherits  (src is an index into the symbol list)

Grammar coverage is deliberately shallow: we only need names and line numbers so
that `focus` can cut real snippets around call sites.
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass

sys.setrecursionlimit(20000)

LANG_BY_EXT = {
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "tsx",
}

_TS_BUILDERS = {"typescript": "language_typescript", "tsx": "language_tsx"}
_PARSERS: dict[str, object] = {}


def detect_lang(path: str) -> str | None:
    ext = os.path.splitext(path)[1].lower()
    return LANG_BY_EXT.get(ext)


# Bump when extraction rules change: `store.update` rebuilds an index made by another version.
EXTRACTOR = 3


def family(path: str) -> str:
    """Languages a name may resolve across: `.py/.pyi` together, JS/TS together."""
    lang = detect_lang(path) or ""
    return "js" if lang in ("javascript", "typescript", "tsx") else lang


def pick_definition(cands: list[dict], src_file: str = "", src_qual: str = "", member: bool = False) -> dict | None:
    """Which same-named definition (`file`, `qualname`, in the caller's preferred order) a
    name-only call from `src_file`/`src_qual` points at, or None when the name cannot tell.

    Same file first, the caller's own class before other classes there. Elsewhere only the
    caller's language family, and test files only for test callers. A top-level function wins a
    bare call; a `member` call (`obj.run()`) only reaches methods, and methods of two or more
    classes are ambiguous - the name does not say which.
    """
    if member:
        cands = [c for c in cands if "." in c["qualname"]]
    same = [c for c in cands if c["file"] == src_file]
    if same:
        owner = src_qual.rpartition(".")[0]
        return next((c for c in same if owner and c["qualname"].rpartition(".")[0] == owner), same[0])
    pool = cands
    if src_file:
        fam = family(src_file)
        pool = [c for c in pool if family(c["file"]) == fam]
        if not is_test_path(src_file):
            pool = [c for c in pool if not is_test_path(c["file"])]
    top = [c for c in pool if "." not in c["qualname"]]
    if top:
        return top[0]
    if len({c["qualname"].rpartition(".")[0] for c in pool}) > 1:
        return None
    return pool[0] if pool else None


def is_test_path(path: str) -> bool:
    p = "/" + path.lower().lstrip("/")
    name = p.rsplit("/", 1)[-1]
    return (
        name.startswith("test_")
        or name.endswith("_test.py")
        or name.endswith(".test.js")
        or name.endswith(".test.ts")
        or name.endswith(".spec.ts")
        or "/tests/" in p
        or "/test/" in p
    )


def module_qual(rel_path: str) -> str:
    stem = os.path.splitext(rel_path)[0]
    return stem.replace("/", ".").replace("-", "_")


def _parser(lang: str):
    if lang in _PARSERS:
        return _PARSERS[lang]
    from tree_sitter import Language, Parser

    if lang == "python":
        import tree_sitter_python as mod

        capsule = mod.language()
    elif lang == "javascript":
        import tree_sitter_javascript as mod

        capsule = mod.language()
    else:
        import tree_sitter_typescript as mod

        capsule = getattr(mod, _TS_BUILDERS[lang])()
    parser = Parser(Language(capsule))
    _PARSERS[lang] = parser
    return parser


@dataclass(slots=True)
class RawSymbol:
    name: str
    qualname: str
    kind: str
    start_line: int
    end_line: int
    sig: str


@dataclass(slots=True)
class RawEdge:
    src: int  # index into extract()'s symbol list (0 = module)
    dst_name: str
    kind: str
    line: int
    member: bool = False  # `obj.name()` on an object, not a module: a method, never a top-level function


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _text(node, source: bytes) -> str:
    return source[node.start_byte : node.end_byte].decode("utf-8", "replace") if node else ""


def _ntext(node) -> str:
    return node.text.decode("utf-8", "replace") if node is not None and node.text else ""


def _join(prefix: str, name: str) -> str:
    return f"{prefix}.{name}" if prefix else name


def _header(lines: list[str], row: int, max_lines: int = 8, cut_body: bool = False) -> str:
    """Signature line(s): accumulate while brackets are unbalanced, optionally cut at the body opener."""
    if row >= len(lines):
        return ""
    while row < len(lines) and lines[row].strip().startswith("@"):
        row += 1
    if row >= len(lines):
        return ""
    buf: list[str] = []
    depth = 0
    for i in range(row, min(len(lines), row + max_lines)):
        line = lines[i].strip()
        if not line:
            break
        buf.append(line)
        depth += line.count("(") + line.count("[") - line.count(")") - line.count("]")
        if depth <= 0:
            break
    sig = " ".join(" ".join(buf).split())
    if cut_body:
        cuts = [sig.find(m) for m in (" {", " =>", "=>") if sig.find(m) > 0]
        if cuts:
            sig = sig[: min(cuts)]
    return sig.rstrip(" :")[:200]



def _last_ident(node, source: bytes) -> str:
    for ch in reversed(node.children or []):
        if ch.type in ("identifier", "property_identifier", "type_identifier"):
            return _text(ch, source)
    return ""


# --------------------------------------------------------------------------- #
# Python
# --------------------------------------------------------------------------- #
_PY_DEFS = {"function_definition": "function", "class_definition": "class"}


def _defs_py(node, prefix: str, acc: list, line_hint: int | None = None) -> None:
    for ch in node.children:
        if ch.type == "decorated_definition":
            _defs_py(ch, prefix, acc, line_hint=ch.start_point[0])
        elif ch.type in _PY_DEFS:
            name_node = ch.child_by_field_name("name")
            if name_node is None:
                continue
            name = _ntext(name_node)
            qual = _join(prefix, name)
            start = line_hint if line_hint is not None else ch.start_point[0]
            acc.append((ch, name, qual, _PY_DEFS[ch.type], start))
            _defs_py(ch, qual, acc)
        else:
            _defs_py(ch, prefix, acc)


# `db.execute(...)`-style cursor calls are the single biggest source of
# name-level false positives, so they are not recorded as call edges at all.
_DB_RECEIVERS = {"c", "conn", "connection", "cur", "cursor", "db", "database", "session", "sess"}
_DB_METHODS = {"execute", "executemany", "executescript", "fetchone", "fetchall", "fetchmany", "commit", "rollback"}


# Methods of the built-in containers and strings (Python dict/list/set/str, JS Array/Map/Set/
# String/Promise). Called on anything but self/cls/this or an imported module they belong to the
# built-in type, and a name-only edge would wire every `d.get()` to whichever class defines `get`.
_BUILTIN_METHODS = frozenset("""
get items keys values setdefault update pop popitem copy clear fromkeys
append extend insert remove index count sort reverse
add discard union intersection difference issubset issuperset
join split rsplit splitlines strip lstrip rstrip replace startswith endswith lower upper
format encode decode find rfind partition rpartition zfill ljust rjust casefold
isdigit isalpha isalnum isspace isupper islower
push shift unshift slice splice concat map filter forEach reduce some every findIndex
includes indexOf lastIndexOf flat flatMap fill at entries has set delete then catch finally
toString toFixed trim trimStart trimEnd padStart padEnd toLowerCase toUpperCase
startsWith endsWith charAt charCodeAt match matchAll localeCompare
""".split())
_OWN_RECEIVERS = {"self", "cls", "this", "super", "super()"}


def _member_call(name: str, receiver: str, bound: set[str]) -> tuple[str, bool]:
    """`receiver.name(...)` -> (edge name, is a method call); name "" for a built-in type's method."""
    if receiver.split(".", 1)[0] in bound:
        return name, False  # `json.loads()`: a function of an imported module
    if name in _BUILTIN_METHODS and receiver not in _OWN_RECEIVERS:
        return "", True
    return name, True


def _py_callee(node, source: bytes, bound: set[str] = frozenset()) -> tuple[str, bool]:
    fn = node.child_by_field_name("function")
    if fn is None:
        return "", False
    if fn.type in ("identifier",):
        return _text(fn, source), False
    if fn.type == "attribute":
        name = _last_ident(fn, source)
        receiver = _text(fn.children[0], source) if fn.children else ""
        if receiver in _DB_RECEIVERS and name in _DB_METHODS:
            return "", True
        return _member_call(name, receiver, bound)
    return "", False


def _py_bound(node, source: bytes) -> list[str]:
    """Names an import statement binds in the file: `import a.b` -> a, `x as y` -> y."""
    out = []
    for ch in node.children_by_field_name("name"):
        alias = ch.child_by_field_name("alias") if ch.type == "aliased_import" else None
        out.append(_text(alias, source) if alias is not None else _text(ch, source).split(".", 1)[0])
    return out


def _py_import_targets(node, source: bytes) -> list[str]:
    out: list[str] = []
    if node.type == "import_statement":
        for ch in node.children:
            if ch.type == "dotted_name":
                out.append(_text(ch, source))
            elif ch.type == "aliased_import":
                inner = ch.children[0] if ch.children else None
                if inner is not None:
                    out.append(_text(inner, source))
        return out
    mod = node.child_by_field_name("module_name")
    if mod is not None:
        out.append(_text(mod, source))
    for ch in node.children:
        if ch.type == "relative_import":
            txt = _text(ch, source).lstrip(".")
            if txt:
                out.append(txt)
    return out


def _py_bases(node, source: bytes) -> list[str]:
    for ch in node.children:
        if ch.type == "argument_list":
            names = []
            for arg in ch.children:
                if arg.type == "identifier":
                    names.append(_text(arg, source))
                elif arg.type == "attribute":
                    names.append(_last_ident(arg, source))
            return names
    return []


# --------------------------------------------------------------------------- #
# JavaScript / TypeScript
# --------------------------------------------------------------------------- #
_JS_FUNCS = {"function_declaration", "generator_function_declaration"}
_JS_FUNC_VALUES = {"arrow_function", "function_expression", "function"}


def _defs_js(node, prefix: str, acc: list) -> None:
    for ch in node.children:
        made = None
        t = ch.type
        if t in _JS_FUNCS:
            n = ch.child_by_field_name("name")
            if n is not None:
                made = (_ntext(n), "function")
        elif t == "class_declaration":
            n = ch.child_by_field_name("name")
            if n is not None:
                made = (_ntext(n), "class")
        elif t == "method_definition":
            n = ch.child_by_field_name("name")
            if n is not None:
                made = (_ntext(n), "method")
        elif t == "variable_declarator":
            n = ch.child_by_field_name("name")
            v = ch.child_by_field_name("value")
            if n is not None and v is not None and v.type in _JS_FUNC_VALUES:
                made = (_ntext(n), "function")
        if made is not None:
            name, kind = made
            qual = _join(prefix, name)
            acc.append((ch, name, qual, kind, ch.start_point[0]))
            _defs_js(ch, qual, acc)
        else:
            _defs_js(ch, prefix, acc)


def _js_callee(node, source: bytes, bound: set[str] = frozenset()) -> tuple[str, bool]:
    fn = node.child_by_field_name("function") or node.child_by_field_name("constructor")
    if fn is None:
        return "", False
    if fn.type in ("identifier", "type_identifier"):
        return _text(fn, source), False
    if fn.type == "member_expression":
        obj = fn.child_by_field_name("object")
        return _member_call(_last_ident(fn, source), _text(obj, source) if obj is not None else "", bound)
    return "", False


def _js_bound(node, source: bytes) -> list[str]:
    """Identifiers an import clause binds (default, `* as ns`, named)."""
    out, stack = [], [c for c in node.children if c.type == "import_clause"]
    while stack:
        n = stack.pop()
        if n.type == "identifier":
            out.append(_text(n, source))
        stack.extend(n.children)
    return out


def _js_bases(node, source: bytes) -> list[str]:
    for ch in node.children:
        if ch.type == "class_heritage":
            for sub in ch.children:  # grammars differ: bare identifier or an extends_clause
                if sub.type in ("identifier", "type_identifier", "member_expression"):
                    return [_last_ident(sub, source) or _text(sub, source)]
                if sub.type == "extends_clause":
                    for v in sub.children:
                        if v.type in ("identifier", "type_identifier", "member_expression"):
                            return [_last_ident(v, source) or _text(v, source)]
    return []


# --------------------------------------------------------------------------- #
# entry point
# --------------------------------------------------------------------------- #
def extract(source: bytes, lang: str, rel_path: str) -> tuple[list[RawSymbol], list[RawEdge]]:
    parser = _parser(lang)
    tree = parser.parse(source)
    root = tree.root_node
    text = source.decode("utf-8", "replace")
    lines = text.splitlines()
    qual_mod = module_qual(rel_path)
    module_name = qual_mod.rsplit(".", 1)[-1]

    symbols = [
        RawSymbol(module_name, qual_mod, "module", 1, max(1, len(lines)), f"module {rel_path}")
    ]
    defs: list = []
    if lang == "python":
        _defs_py(root, "", defs)
    else:
        _defs_js(root, "", defs)

    index_of: dict[int, int] = {}
    for node, name, qual, kind, start_row in defs:
        symbols.append(
            RawSymbol(
                name=name,
                qualname=qual,
                kind=kind,
                start_line=start_row + 1,
                end_line=node.end_point[0] + 1,
                sig=_header(lines, start_row, cut_body=lang != "python"),
            )
        )
        index_of[node.id] = len(symbols) - 1

    edges: list[RawEdge] = []
    bound: set[str] = set()  # imported names seen so far: `json.loads()` is a module call, not a method

    def walk(node, stack: list[int]) -> None:
        idx = index_of.get(node.id)
        if idx is not None:
            stack.append(idx)
        t = node.type
        row = node.start_point[0]
        owner = stack[-1] if stack else 0
        if lang == "python":
            if t == "call":
                nm, member = _py_callee(node, source, bound)
                if nm:
                    edges.append(RawEdge(owner, nm, "calls", row + 1, member))
            elif t in ("import_statement", "import_from_statement"):
                bound.update(_py_bound(node, source))
                for m in _py_import_targets(node, source):
                    edges.append(RawEdge(owner, m, "imports", row + 1))
            elif t == "class_definition":
                for b in _py_bases(node, source):
                    edges.append(RawEdge(idx if idx is not None else owner, b, "inherits", row + 1))
        else:
            if t in ("call_expression", "new_expression"):
                nm, member = _js_callee(node, source, bound)
                if nm:
                    edges.append(RawEdge(owner, nm, "calls", row + 1, member))
            elif t == "import_statement":
                bound.update(_js_bound(node, source))
                src = node.child_by_field_name("source")
                if src is not None:
                    mod = _text(src, source).strip("'\"`")
                    mod = mod.rsplit("/", 1)[-1] if mod.startswith(("./", "../", "@/")) else mod
                    edges.append(RawEdge(owner, mod, "imports", row + 1))
            elif t == "class_declaration":
                for b in _js_bases(node, source):
                    edges.append(RawEdge(idx if idx is not None else owner, b, "inherits", row + 1))
        for ch in node.children:
            walk(ch, stack)
        if idx is not None:
            stack.pop()

    walk(root, [])
    return symbols, edges
