"""tree-sitter based symbol / edge extraction for Python, JavaScript, TypeScript and Swift.

Parsing each file yields:
  * symbols - the module itself plus every def/class/method (kind, line span, signature)
  * edges   - calls, imports, inherits  (src is an index into the symbol list)

Grammar coverage is deliberately shallow: we only need names and line numbers so
that `focus` can cut real snippets around call sites.
"""
from __future__ import annotations

import os
import posixpath
import re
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
    ".swift": "swift",
}

_TS_BUILDERS = {"typescript": "language_typescript", "tsx": "language_tsx"}
_PARSERS: dict[str, object] = {}


def detect_lang(path: str) -> str | None:
    ext = os.path.splitext(path)[1].lower()
    return LANG_BY_EXT.get(ext)


# Bump when extraction rules change: `store.update` rebuilds an index made by another version.
EXTRACTOR = 13


def family(path: str) -> str:
    """Languages a name may resolve across: `.py/.pyi` together, JS/TS together."""
    lang = detect_lang(path) or ""
    return "js" if lang in ("javascript", "typescript", "tsx") else lang


def pick_definition(cands: list[dict], src_file: str = "", src_qual: str = "", member: bool = False,
                    owner: str = "") -> dict | None:
    """Which same-named definition (`file`, `qualname`, in the caller's preferred order) a
    name-only call from `src_file`/`src_qual` points at, or None when the name cannot tell.

    Same file first, the caller's own class before other classes there. Elsewhere only the
    caller's language family, and test files only for test callers. A top-level function wins a
    bare call; a `member` call (`obj.run()`) only reaches methods, and methods of two or more
    classes are ambiguous - the name does not say which.
    """
    if member:
        cands = [c for c in cands if "." in c["qualname"]]
        named = [c for c in cands if owner and c["qualname"].rpartition(".")[0].rsplit(".", 1)[-1] == owner]
        if named:  # `ExamScope.pages(...)`: the receiver names the type
            cands = named
    same = [c for c in cands if c["file"] == src_file]
    if same:
        owner = src_qual.rpartition(".")[0]
        own = next((c for c in same if owner and c["qualname"].rpartition(".")[0] == owner), None)
        if own is not None:
            return own
        if member and len({c["qualname"].rpartition(".")[0] for c in same}) > 1:
            return None
        return same[0]
    pool = cands
    if src_file:
        fam = family(src_file)
        pool = [c for c in pool if family(c["file"]) == fam]
        if not is_test_path(src_file):
            pool = [c for c in pool if not is_test_path(c["file"])]
    top = [c for c in pool if "." not in c["qualname"]]
    if top:
        return top[0]
    if len({(c["file"], c["qualname"].rpartition(".")[0]) for c in pool}) > 1:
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
        or name.endswith(("tests.swift", "test.swift"))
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
    elif lang == "swift":
        import tree_sitter_swift as mod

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
    dst_module: str = ""
    owner: str = ""  # `Type.name()`: the type the receiver names, which picks between same-named methods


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
resolve exists is_file is_dir read_text write_text read_bytes write_bytes mkdir iterdir glob rglob
unlink stat relative_to with_suffix with_name with_stem as_posix as_uri touch rename expanduser
isoformat strftime timestamp total_seconds astimezone weekday isoweekday
close read write readline readlines flush seek tell fileno
debug info warning error exception critical log
send sendall recv communicate kill terminate poll submit cancel result
""".split())
# Second half (`resolve` ...): Path / datetime / file / logging / subprocess / futures methods.
# A repo class with `read` or `send` loses its `store.read()` edges to these; `self.read()` keeps
# them, and that trade beats wiring every `path.resolve()` to `AppConfig.resolve`.
_OWN_RECEIVERS = {"self", "cls", "this", "super", "super()"}


_LEAD_RX = re.compile(r"[A-Za-z_$][\w$]*")


def _member_call(name: str, receiver: str, bound: set[str],
                 std: set[str] = frozenset()) -> tuple[str, bool]:
    """`receiver.name(...)` -> (edge name, is a method call); name "" for a built-in type's method.

    `std` holds the names a standard-library import bound (`Path`, `datetime`, `os`): a call on
    them - `Path(p).resolve()`, `datetime.now()` - never reaches a definition in the repo."""
    lead = _LEAD_RX.match(receiver)
    if lead and lead.group(0) in std:
        return "", True
    if receiver.split(".", 1)[0] in bound:
        return name, False  # `json.loads()`: a function of an imported module
    if name in _BUILTIN_METHODS and receiver not in _OWN_RECEIVERS:
        return "", True
    return name, True


def _py_callee(node, source: bytes, bound: set[str] = frozenset(),
               std: set[str] = frozenset()) -> tuple[str, bool]:
    fn = node.child_by_field_name("function")
    if fn is None:
        return "", False
    if fn.type in ("identifier",):
        name = _text(fn, source)
        return ("" if name in std else name), False
    if fn.type == "attribute":
        name = _last_ident(fn, source)
        receiver = _text(fn.children[0], source) if fn.children else ""
        if receiver in _DB_RECEIVERS and name in _DB_METHODS:
            return "", True
        return _member_call(name, receiver, bound, std)
    return "", False


def _py_std_bound(node, source: bytes) -> list[str]:
    """Names an import binds to the standard library: `from pathlib import Path` -> Path."""
    if node.type == "import_from_statement":
        mod = node.child_by_field_name("module_name")
        root = _text(mod, source).split(".", 1)[0] if mod is not None else ""
        return _py_bound(node, source) if root in sys.stdlib_module_names else []
    out = []
    for ch in node.children_by_field_name("name"):  # `import os, app`: judge each module
        inner = ch.child_by_field_name("name") if ch.type == "aliased_import" else ch
        if inner is not None and _text(inner, source).split(".", 1)[0] in sys.stdlib_module_names:
            alias = ch.child_by_field_name("alias") if ch.type == "aliased_import" else None
            out.append(_text(alias, source) if alias is not None else _text(ch, source).split(".", 1)[0])
    return out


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
        module = _text(mod, source)
        out.append(module)  # first entry is the base for re-exports
        if not module.strip("."):  # from .. import query, store as db
            for child in node.children_by_field_name("name"):
                imported = child.child_by_field_name("name") or child
                out.append(module + _text(imported, source))
    return out


def _resolve_py_module(module: str, rel_path: str) -> str | None:
    """`from X import a` as the module path a file path can be built from, or None.

    Absolute imports are package-rooted (`from app.core import x` -> `app/core`); a relative
    import climbs `len(dots) - 1` directories above the importing file's own (`from .sub import`
    in `pkg/__init__.py` -> `pkg/sub`). Climbing above the root cannot be resolved here.
    """
    relative = len(module) - len(module.lstrip("."))
    if not relative:
        return posixpath.normpath(module.replace(".", "/"))
    parts = posixpath.dirname(rel_path).split("/") if "/" in rel_path else []
    if relative > len(parts):
        return None
    parts = parts[: len(parts) - relative + 1]
    tail = module[relative:].replace(".", "/")
    return "/".join(part for part in (*parts, tail) if part)


def _py_from_imports(node, source: bytes, rel_path: str) -> list[tuple[str, str]]:
    """`from X import a, b as c` -> [(imported name, resolved module path)] - one per name.

    What travels is the module each name is taken *from*, which is what a re-export chain needs:
    `pkg/__init__.py` holding `from .sub import fn` says "fn lives in pkg/sub", so a caller of
    `from pkg import fn` can be followed there.  The name recorded is the imported one, not the
    local alias: a bare `f()` call already carries the name it was imported under, and following
    an alias onward would need the mapping back that this table does not hold.
    """
    module = _py_import_targets(node, source)[:1]
    if not module:
        return []
    path = _resolve_py_module(module[0], rel_path)
    if not path:
        return []
    out: list[tuple[str, str]] = []
    for ch in node.children_by_field_name("name"):
        inner = ch.child_by_field_name("name") if ch.type == "aliased_import" else ch
        name = _text(inner, source) if inner is not None else ""
        if name and name != "*":
            out.append((name, path))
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
# Swift
# --------------------------------------------------------------------------- #
# shortcut: name-level like the rest - no type inference, so `x.load()` reaches any `load` method;
# SourceKit (Xcode's index) would resolve it, at the cost of a build. Upgrade if callers stay noisy.
_SWIFT_TYPES = {"class", "struct", "enum", "actor"}

# SwiftUI modifiers and Foundation / Combine / collection methods: on anything but self they are
# the framework's, and a name-only edge would make every view `.padding()` a caller of the repo's.
_SWIFT_NOISE = frozenset("""
padding frame background foregroundColor foregroundStyle font fontWeight bold italic opacity
offset overlay cornerRadius clipShape shadow border tint accentColor disabled hidden id tag
onAppear onDisappear onChange onTapGesture onReceive onSubmit onDelete onMove task refreshable
sheet fullScreenCover alert confirmationDialog popover navigationTitle navigationBarTitleDisplayMode
toolbar toolbarBackground navigationDestination searchable environment environmentObject
listStyle buttonStyle labelStyle pickerStyle textFieldStyle frame fixedSize layoutPriority
scaleEffect rotationEffect animation transition gesture simultaneousGesture contentShape
allowsHitTesting ignoresSafeArea safeAreaInset edgesIgnoringSafeArea lineLimit multilineTextAlignment
truncationMode keyboardType textContentType autocorrectionDisabled focused submitLabel
resizable aspectRatio scaledToFit scaledToFill renderingMode imageScale symbolRenderingMode
append insert remove removeAll removeFirst removeLast contains first last filter map compactMap
flatMap reduce sorted sort forEach enumerated reversed joined split prefix suffix dropFirst
dropLast firstIndex lastIndex allSatisfy min max count index isEmpty starts hasPrefix hasSuffix
replacingOccurrences components trimmingCharacters lowercased uppercased appending
data decode encode jsonObject write read close open fileExists createDirectory removeItem
contentsOfDirectory url path appendingPathComponent deletingLastPathComponent
sink store send assign receive eraseToAnyPublisher subscribe cancel
async sync asyncAfter post addObserver removeObserver set value object string integer bool
resume dataTask perform performAndWait
range rounded union intersection intersects insetBy offsetBy applying distance next init
""".split())
# SwiftUI / Foundation types built by a bare call: `Group { }` is SwiftUI's, not a repo `Group`.
_SWIFT_FRAMEWORK_TYPES = frozenset("""
Text Image Button Label Group VStack HStack ZStack LazyVStack LazyHStack LazyVGrid LazyHGrid
ForEach List Section Spacer Divider ScrollView ScrollViewReader GeometryReader NavigationStack
NavigationView NavigationLink TabView Toggle Picker Slider Stepper TextField SecureField TextEditor
Menu Form Grid GridRow Color Font Circle Rectangle RoundedRectangle Capsule Path AnyView EmptyView
ProgressView ShareLink Link Gauge Canvas TimelineView ViewThatFits ContentUnavailableView
URL Date Data UUID String Int Double Float Bool Array Dictionary Set CGFloat CGPoint CGSize CGRect
Task DispatchQueue JSONDecoder JSONEncoder NSError Result Binding State Published
""".split())
_SWIFT_OWN = {"self", "Self", "super"}
_TYPE_RX = re.compile(r"[A-Z]\w*")
_SWIFT_BINARY = {"additive_expression", "multiplicative_expression", "comparison_expression",
                 "equality_expression", "conjunction_expression", "disjunction_expression",
                 "nil_coalescing_expression", "range_expression", "infix_expression"}
# Receivers that are framework objects by name: `context.fetch` (SwiftData / Core Data),
# `FileManager.default.fileExists`. Matched on the receiver's first or last component.
_SWIFT_FRAMEWORK_RECEIVERS = frozenset("""
context modelContext mainContext viewContext backgroundContext container session urlSession
decoder encoder defaults userDefaults notificationCenter fileManager bundle queue
FileManager UserDefaults NotificationCenter URLSession Bundle ProcessInfo DispatchQueue Task
JSONDecoder JSONEncoder Date Calendar Locale NSWorkspace UIApplication NSApplication
""".split())


# A generic at the end of a tuple metatype, e.g. (Int, Result<[T], Error>).self,
# can make tree-sitter-swift consume subsequent declarations as call arguments.
_SWIFT_TUPLE_GENERIC = re.compile(rb"(\([\w., \t\[\]]+,[ \t]*[\w.]+)<[\w., \t\[\]?]+>(?=\)\.self\b)")


def _swift_recover(parser, root, source: bytes):
    # Mask only type arguments. Keep byte offsets and source lines for edge extraction.
    masked = _SWIFT_TUPLE_GENERIC.sub(lambda m: m[1] + b" " * (len(m[0]) - len(m[1])), source)
    if masked == source:
        return root

    def errors(node):
        return int(node.is_error or node.is_missing) + sum(errors(c) for c in node.children if c.has_error)

    candidate = parser.parse(masked).root_node
    return candidate if errors(candidate) < errors(root) else root


def _swift_type_name(node) -> str:
    n = node.child_by_field_name("name")
    return _ntext(n).split("<", 1)[0].strip() if n is not None else ""


def _defs_swift(node, prefix: str, acc: list) -> None:
    for ch in node.children:
        t = ch.type
        if t == "class_declaration":
            kind_node = ch.child_by_field_name("declaration_kind")
            kind = _ntext(kind_node)
            name = _swift_type_name(ch)
            if not name:
                continue
            if kind == "extension":  # members land under the type they extend, no second symbol
                _defs_swift(ch, name, acc)
                continue
            qual = _join(prefix, name)
            acc.append((ch, name, qual, "class", ch.start_point[0]))
            _defs_swift(ch, qual, acc)
        elif t == "protocol_declaration":
            name = _swift_type_name(ch)
            if name:
                qual = _join(prefix, name)
                acc.append((ch, name, qual, "class", ch.start_point[0]))
        elif t in ("function_declaration", "init_declaration"):
            name = "init" if t == "init_declaration" else _ntext(ch.child_by_field_name("name"))
            if name:
                qual = _join(prefix, name)
                acc.append((ch, name, qual, "function", ch.start_point[0]))
                _defs_swift(ch, qual, acc)
        else:
            _defs_swift(ch, prefix, acc)


def _swift_callee(node, source: bytes) -> tuple[str, bool, str]:
    """(edge name, is a method call, receiver type when the receiver is a bare type name)."""
    fn = node.children[0] if node.children else None
    # tree-sitter-swift reads `a + helper(x)` as `(a + helper)(x)`: the callee is the last operand
    while fn is not None and fn.type in _SWIFT_BINARY and fn.named_children:
        fn = fn.named_children[-1]
    if fn is None:
        return "", False, ""
    if fn.type == "simple_identifier":
        name = _text(fn, source)  # `helper(x)`, or `LibraryStore(api:)` building a type
        return ("" if name in _SWIFT_FRAMEWORK_TYPES else name), False, ""
    if fn.type != "navigation_expression":
        return "", False, ""
    suffix = fn.child_by_field_name("suffix")
    target = fn.child_by_field_name("target")
    name_node = next((c for c in (suffix.children if suffix else []) if c.type == "simple_identifier"), None)
    if name_node is None:
        return "", False, ""
    name = _text(name_node, source)
    receiver = _text(target, source) if target is not None else ""
    if receiver in _SWIFT_OWN:
        return name, True, ""
    lead = _LEAD_RX.match(receiver)
    if name in _SWIFT_NOISE or receiver.rsplit(".", 1)[-1] in _SWIFT_FRAMEWORK_RECEIVERS or (
            lead and lead.group(0) in _SWIFT_FRAMEWORK_RECEIVERS):
        return "", True, ""
    return name, True, (receiver if _TYPE_RX.fullmatch(receiver) else "")


def _swift_bases(node, source: bytes) -> list[str]:
    out = []
    for ch in node.children:
        if ch.type == "inheritance_specifier":
            out.append(_text(ch, source).split("<", 1)[0].strip())
    return out


_PY_SCOPES = {*_PY_DEFS, "lambda", "list_comprehension", "set_comprehension",
              "dictionary_comprehension", "generator_expression"}
_JS_SCOPES = {*_JS_FUNCS, *_JS_FUNC_VALUES, "generator_function", "method_definition"}
_DEFINITION_NAMES = {*_PY_DEFS, *_JS_FUNCS, "class_declaration", "enum_declaration",
                     "function_expression", "generator_function", "class"}
_BINDING_FIELDS = {
    "assignment": ("left",), "augmented_assignment": ("left",),
    "named_expression": ("name",), "for_statement": ("left",), "for_in_clause": ("left",),
    "for_in_statement": ("left",), "variable_declarator": ("name",),
    "catch_clause": ("parameter",), "arrow_function": ("parameter",),
}
_BINDING_PATTERNS = {
    "parameters", "lambda_parameters", "formal_parameters", "as_pattern_target", "case_pattern",
    "delete_statement",
}


def _binding_names(node, source: bytes):
    if node is None or node.type in {"attribute", "member_expression", "subscript", "subscript_expression"}:
        return
    if node.type in {"identifier", "type_identifier", "shorthand_property_identifier_pattern", "dotted_name"}:
        yield _text(node, source).split(".", 1)[0]
        return
    pattern_field = {
        "pair_pattern": "value", "assignment_pattern": "left", "object_assignment_pattern": "left",
        "default_parameter": "name", "typed_default_parameter": "name",
        "required_parameter": "pattern", "optional_parameter": "pattern",
    }.get(node.type)
    if pattern_field:
        yield from _binding_names(node.child_by_field_name(pattern_field), source)
    else:
        for child in node.named_children:
            if node.type != "typed_parameter" or child != node.child_by_field_name("type"):
                yield from _binding_names(child, source)


def _scopes(node, root, python: bool):
    scope_types = _PY_SCOPES if python else _JS_SCOPES
    current = node.parent
    while current is not None and current != root:
        if current.type in scope_types:
            yield current
        current = current.parent
    yield root


def _alias_import(node, source: bytes, rel_path: str, python: bool):
    name = _text(node.child_by_field_name("name"), source)
    local = _text(node.child_by_field_name("alias"), source)
    if not name or not local:
        return None
    if python:
        statement = node.parent
        module_node = statement.child_by_field_name("module_name")
        module = _text(module_node, source) if module_node else name
        relative = len(module) - len(module.lstrip("."))
        parts = posixpath.dirname(rel_path).split("/") if "/" in rel_path else []
        if relative > len(parts):
            return None
        if relative:
            parts = parts[:len(parts) - relative + 1]
        else:
            parts = []
        module = "/".join(parts + ([module[relative:].replace(".", "/")] if module[relative:] else []))
        # `from X import Y as Z` may bind Y as a submodule of X, so `Z.attr()` is an attribute
        # call on X/Y; `import X as Z` already points at the module itself. Which of Y's two
        # readings holds is unknown here, so both travel in the binding and the file lookup in
        # query._alias_definition drops the one that has no file.
        attr_module = module if not module_node else "/".join(part for part in (module, name) if part)
        return local, name if module_node else "", module, statement, attr_module
    statement = node.parent.parent.parent
    src = statement.child_by_field_name("source")
    module = _text(src, source)[1:-1]
    if not module.startswith(("./", "../")) or any(ch.type == "type" for ch in statement.children + node.children):
        return None
    module = posixpath.normpath(posixpath.join(posixpath.dirname(rel_path), module))
    return local, name, module, statement, ""  # a value alias: its attributes are not a module's


def _apply_aliases(root, source: bytes, rel_path: str, python: bool, imports: list, calls: list, edges: list[RawEdge]) -> None:
    # shortcut: only unconditional lexical imports with unambiguous bindings, until a language resolver is available.
    aliases = {}
    for node in imports:
        binding = _alias_import(node, source, rel_path, python)
        if binding is None:
            continue
        local, name, module, statement, attr_module = binding
        if python and module.split("/", 1)[0] in sys.stdlib_module_names:
            continue  # `import json as j`: j.loads() is the standard library, not a repo function
        scope = next(_scopes(statement, root, python))
        if statement.parent == root or (python and scope.type == "function_definition"
                                        and statement.parent == scope.child_by_field_name("body")):
            aliases[scope.id, local] = (name, module, node, statement.end_byte, attr_module)
    names = {name for _, name in aliases}
    if not names or root.has_error:
        return

    shadowed = set()
    stack = [root]
    while stack:
        node = stack.pop()
        stack.extend(node.named_children)
        t = node.type
        if t in {"aliased_import", "import_specifier", "namespace_import", "import_clause", "dotted_name"}:
            if t == "import_clause":
                bindings = [child for child in node.named_children if child.type == "identifier"]
            elif t == "dotted_name":
                parent = node.parent
                bindings = [node] if parent.type in {"import_statement", "import_from_statement"} and (
                    node != parent.child_by_field_name("module_name")) else []
            else:
                bindings = [node.child_by_field_name("alias") or node.child_by_field_name("name")]
                if t == "namespace_import":
                    bindings = node.named_children
        elif t in _DEFINITION_NAMES:
            bindings = [node.child_by_field_name("name")]
        elif t in _BINDING_PATTERNS:
            bindings = [node]
        elif t in _BINDING_FIELDS:
            bindings = [node.child_by_field_name(field) for field in _BINDING_FIELDS[t]]
        elif t in {"global_statement", "nonlocal_statement", "wildcard_import"}:
            affected = names if t == "wildcard_import" else names.intersection(_binding_names(node, source))
            for scope in _scopes(node, root, python):
                shadowed.update((scope.id, name) for name in affected)
            continue
        else:
            continue
        for target in bindings:
            for local in names.intersection(_binding_names(target, source)):
                scope = next(_scopes(node, root, python))
                if t in {"function_expression", "generator_function", "arrow_function"}:
                    scope = node
                key = scope.id, local
                if key not in aliases or aliases[key][2] != node:
                    shadowed.add(key)
                if t == "named_expression" and scope.type.endswith("comprehension"):
                    shadowed.update((outer.id, local) for outer in _scopes(scope, root, python))

    for index, owner, call in calls:
        fn = call.child_by_field_name("function") or call.child_by_field_name("constructor")
        if fn is None:
            continue
        if fn.type in {"identifier", "type_identifier"}:
            local, member = _text(fn, source), ""
        elif python and fn.type == "attribute":
            receiver = fn.child_by_field_name("object")
            if receiver is None or receiver.type != "identifier":
                continue
            local, member = _text(receiver, source), _text(fn.child_by_field_name("attribute"), source)
        else:
            continue
        if local not in names:
            continue
        # Class locals do not enclose Python method bodies.
        function_seen = False
        for scope in _scopes(call, root, python):
            if python and scope.type == "class_definition" and function_seen:
                continue
            function_seen |= scope.type in {"function_definition", "lambda"}
            key = scope.id, local
            if key in shadowed:
                break
            if key in aliases:
                name, module, _, after, attr_module = aliases[key]
                if member:
                    target = (member, attr_module) if python and attr_module else None
                else:
                    target = (name, module) if name else None
                if target is not None and (not python or call.start_byte >= after):
                    edge = RawEdge(owner, target[0], "calls", call.start_point[0] + 1, dst_module=target[1])
                    if index is None:
                        edges.append(edge)
                    else:
                        edges[index] = edge
                break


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
    elif lang == "swift":
        if root.has_error:
            root = _swift_recover(parser, root, source)
        _defs_swift(root, "", defs)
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
    std: set[str] = set()  # ... of those, the ones the standard library bound
    aliases, calls = [], []

    def walk(node, stack: list[int]) -> None:
        idx = index_of.get(node.id)
        if idx is not None:
            stack.append(idx)
        t = node.type
        row = node.start_point[0]
        owner = stack[-1] if stack else 0
        if lang == "swift":
            if t == "call_expression":
                nm, member, recv_type = _swift_callee(node, source)
                if nm:
                    edges.append(RawEdge(owner, nm, "calls", row + 1, member, owner=recv_type))
            elif t == "import_declaration":
                edges.append(RawEdge(owner, _text(node, source).split()[-1], "imports", row + 1))
            elif t == "class_declaration" and idx is not None:
                for b in _swift_bases(node, source):
                    edges.append(RawEdge(idx, b, "inherits", row + 1))
        elif lang == "python":
            if t == "call":
                nm, member = _py_callee(node, source, bound, std)
                calls.append((len(edges) if nm else None, owner, node))
                if nm:
                    edges.append(RawEdge(owner, nm, "calls", row + 1, member))
            elif t in ("import_statement", "import_from_statement"):
                bound.update(_py_bound(node, source))
                std.update(_py_std_bound(node, source))
                for m in _py_import_targets(node, source):
                    edges.append(RawEdge(owner, m, "imports", row + 1))
                if t == "import_from_statement":  # `import X` binds a module: no re-export name
                    for name, path in _py_from_imports(node, source, rel_path):
                        edges.append(RawEdge(owner, name, "imports", row + 1, dst_module=path))
            elif t == "class_definition":
                for b in _py_bases(node, source):
                    edges.append(RawEdge(idx if idx is not None else owner, b, "inherits", row + 1))
        else:
            if t in ("call_expression", "new_expression"):
                nm, member = _js_callee(node, source, bound)
                if nm:
                    calls.append((len(edges), owner, node))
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
        if t in {"aliased_import", "import_specifier"} and node.child_by_field_name("alias") is not None:
            aliases.append(node)
        for ch in node.children:
            walk(ch, stack)
        if idx is not None:
            stack.pop()

    walk(root, [])
    if aliases:
        _apply_aliases(root, source, rel_path, lang == "python", aliases, calls, edges)
    return symbols, edges
