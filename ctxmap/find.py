"""`find`: text hits grouped by the innermost symbol that contains them.

A search is one cheap pass (`rg --json` when ripgrep is on PATH, `git grep -n`
next, a plain regex walk over the tracked files last).  The index only answers
"which symbol owns this line", so no string table is stored: the hit set is
always fresh, and the structure around it comes from `.cache/ctxmap/index.db`.

Each matching symbol becomes a pack: the code around the hits, its callers, the
tests that reach it (1-hop, then 2-hop through those callers), and - for the top
symbol - what it calls two hops down, where the fix usually lives.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from . import langs, query, store

CONTEXT = 8            # lines kept around a hit inside a symbol
FILE_CONTEXT = 2       # ... and around a hit no symbol owns (docs, config, module level)
WHOLE_SYMBOL = 30      # a symbol - or a file-level group's whole file - this short is shown whole
MAX_SOURCE_LINES = 48  # hard cap per symbol body
DEFAULT_GLOBS = (
    "!**/node_modules/**",
    "!**/.venv/**",
    "!**/venv/**",
    "!**/dist/**",
    "!**/build/**",
    "!**/.ctxmap/**",
    "!**/.cache/ctxmap/**",
    "!**/*.min.js",
    "!**/*.map",
    "!**/*.lock",
    "!**/package-lock.json",
)


@dataclass(slots=True)
class Hit:
    path: str
    line: int
    text: str


@dataclass(slots=True)
class Search:
    hits: list[Hit]
    backend: str
    files: int
    ms: float


@dataclass
class Group:
    symbol: dict | None
    path: str
    hits: list[Hit] = field(default_factory=list)
    callers: int = 0
    name_hits: int = 0

    @property
    def label(self) -> str:
        return self.symbol["qualname"] if self.symbol else self.path

    @property
    def start(self) -> int:
        return self.symbol["start_line"] if self.symbol else min(h.line for h in self.hits)

    @property
    def hit_lines(self) -> str:
        shown = ", ".join(str(h.line) for h in self.hits[:6])
        return shown + (" …" if len(self.hits) > 6 else "")


# --------------------------------------------------------------------------- #
# search backends
# --------------------------------------------------------------------------- #
def _smart_case(pattern: str) -> bool:
    """Case-insensitive unless the pattern carries an uppercase letter."""
    return not any(ch.isupper() for ch in pattern)


def _rg_search(root: Path, pattern: str, rg: str, ignore_case: bool) -> Search:
    cmd = [rg, "--json", "--no-heading", "--line-number", "--no-messages"]
    cmd.append("-i" if ignore_case else "-S")
    for glob in DEFAULT_GLOBS:
        cmd.extend(["--glob", glob])
    cmd.extend(["--", pattern, "."])
    t0 = time.perf_counter()
    proc = subprocess.run(
        cmd, cwd=str(root), capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
    )
    if proc.returncode not in (0, 1):
        raise RuntimeError((proc.stderr or "").strip() or f"rg exited {proc.returncode}")
    hits, files = _parse_rg_json(proc.stdout, root)
    return Search(hits, "rg", files, (time.perf_counter() - t0) * 1000.0)


def _parse_rg_json(text: str, root: Path) -> tuple[list[Hit], int]:
    """Newline-delimited `rg --json` events -> hits plus the number of files searched."""
    hits: list[Hit] = []
    files = 0
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        kind = event.get("type")
        data = event.get("data") or {}
        if kind == "begin":
            files += 1
        elif kind == "summary":
            files = int((data.get("stats") or {}).get("searches") or files)
        elif kind == "match":
            path = (data.get("path") or {}).get("text") or ""
            rel = path.removeprefix("./")
            if os.path.isabs(rel):
                try:
                    rel = os.path.relpath(rel, root)
                except ValueError:
                    pass
            hits.append(Hit(
                rel.replace(os.sep, "/"),
                int(data.get("line_number") or 0),
                (data.get("lines") or {}).get("text", "").rstrip("\n"),
            ))
    return hits, files


_GIT_MATCH = re.compile(rb"([^\x00]+)\x00([0-9]+)\x00([^\n]*)\n")


def _git_search(root: Path, pattern: str, ignore_case: bool) -> Search | None:
    # -E: extended regex, the same dialect rg reads, so "normalize\\(text\\)" matches the
    # call rather than becoming a BRE group ("normalizetext").
    cmd = ["git", "-C", str(root), "grep", "-z", "-n", "-I", "-E", "--no-color", "--no-column", "--no-heading"]
    if ignore_case:
        cmd.append("-i")
    cmd.extend(["-e", pattern])
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode not in (0, 1):  # 1 = no match, everything else = not a work tree
        return None
    hits = [
        Hit(path.decode("utf-8", "replace"), int(line), text.decode("utf-8", "replace").removesuffix("\r"))
        for path, line, text in _GIT_MATCH.findall(proc.stdout)
    ]
    files = len({h.path for h in hits})
    return Search(hits, "git-grep", files, (time.perf_counter() - t0) * 1000.0)


def _python_search(root: Path, pattern: str, ignore_case: bool) -> Search:
    try:
        rx = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
    except re.error as exc:
        raise ValueError(f"invalid regular expression: {exc}") from exc
    t0 = time.perf_counter()
    hits: list[Hit] = []
    seen: set[str] = set()
    for rel in store.tracked_files(root):
        path = root / rel
        try:
            if store.source_stat(root, rel).st_size > 4_000_000:
                continue
            data = path.read_bytes()
        except OSError:
            continue
        if b"\0" in data:  # binary
            continue
        seen.add(rel)
        for number, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
            if rx.search(line):
                hits.append(Hit(rel, number, line))
    return Search(hits, "python", len(seen), (time.perf_counter() - t0) * 1000.0)


def search(root: str | Path, pattern: str, *, ignore_case: bool = False, backend: str = "auto") -> Search:
    """Run one search pass. `backend` is auto | rg | git | python."""
    root = Path(root).resolve()
    ic = ignore_case or _smart_case(pattern)
    if backend not in ("auto", "rg", "git", "python"):
        raise ValueError(f"unknown backend {backend!r}")
    if backend in ("auto", "rg"):
        rg = shutil.which("rg")
        if rg:
            return _rg_search(root, pattern, rg, ic)
        if backend == "rg":
            raise RuntimeError("rg is not on PATH; use --backend git or python")
    if backend in ("auto", "git"):
        found = _git_search(root, pattern, ic)
        if found is not None:
            return found
        if backend == "git":
            raise RuntimeError("git grep failed (not a git work tree?)")
    return _python_search(root, pattern, ic)


# --------------------------------------------------------------------------- #
# hits -> symbol groups
# --------------------------------------------------------------------------- #
def _symbols_at_hits(conn: sqlite3.Connection, hits: list[Hit]) -> dict:
    lines_by_file = defaultdict(set)
    for hit in hits:
        lines_by_file[hit.path].add(hit.line)
    result = {}
    for path, lines in lines_by_file.items():
        ordered = sorted(lines)
        for row in conn.execute(
            "SELECT * FROM symbols WHERE file=? AND kind<>'module'"
            " ORDER BY (end_line-start_line), start_line DESC, id", (path,),
        ):
            start = bisect_left(ordered, row["start_line"])
            end = bisect_right(ordered, row["end_line"])
            if start < end:
                symbol = query._row(row)
                for line in ordered[start:end]:
                    result.setdefault((path, line), symbol)
    return result


def group_hits(conn: sqlite3.Connection, found: Search, pattern: str = "") -> list[Group]:
    groups: dict[tuple, Group] = {}
    symbols = _symbols_at_hits(conn, found.hits)
    for hit in found.hits:
        symbol = symbols.get((hit.path, hit.line))
        key = ("symbol", symbol["id"]) if symbol else ("file", hit.path)
        group = groups.get(key)
        if group is None:
            group = groups[key] = Group(symbol, hit.path)
        group.hits.append(hit)
    words = [w.lower() for w in re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", pattern or "")]
    out = list(groups.values())
    for group in out:
        if not group.symbol:
            continue
        rows = conn.execute(
            "SELECT DISTINCT s.id, s.file FROM edges e JOIN symbols s ON s.id=e.src_id"
            " WHERE e.kind='calls' AND e.dst_name=?",
            (group.symbol["name"],),
        ).fetchall()
        group.callers = sum(
            1 for row in rows
            if row[0] != group.symbol["id"] and not langs.is_test_path(row[1])
        )
        name = group.symbol["qualname"].lower()
        group.name_hits = sum(1 for w in words if w in name)
    # production code first (then docs / files without a code symbol), a symbol named
    # after the search term outranks one that only mentions it in the body, then hit
    # count, wiring, and finally the tighter symbol
    out.sort(key=lambda g: (
        1 if langs.is_test_path(g.path) else 0,
        0 if g.symbol else 1,
        -g.name_hits,
        -len(g.hits),
        -g.callers,
        (g.symbol["end_line"] - g.symbol["start_line"]) if g.symbol else 10**6,
        g.path,
        g.start,
    ))
    return out


# --------------------------------------------------------------------------- #
# sections
# --------------------------------------------------------------------------- #
def _merge(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for start, end in sorted(ranges):
        if out and start <= out[-1][1] + 3:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


def _source_block(root: str | Path, group: Group) -> str:
    lines = query.read_lines(root, group.path)
    lang = langs.detect_lang(group.path) or ""
    hits = f"{len(group.hits)} hit{'s' if len(group.hits) != 1 else ''}"
    if group.symbol:
        # a hit inside a symbol: the symbol is the unit, so a short one comes whole
        # and a long one is cut around its hits with room to read the line in place
        sym = group.symbol
        start, end = sym["start_line"], sym["end_line"]
        head = f"## {sym['qualname']} · {group.path}:{start}-{end} · {hits} (line {group.hit_lines})"
        ranges = [(start, end)] if end - start + 1 <= WHOLE_SYMBOL else _merge(
            [(start, min(end, start + 1))]
            + [(max(start, h.line - CONTEXT), min(end, h.line + CONTEXT)) for h in group.hits]
        )
    else:
        # no symbol owns these hits: a README, a config file, or module-level code.
        # The hit line itself is the answer there, so two lines around it are
        # enough - a `find` in a doc should not cost more than `rg -n` on it.
        start, end = 1, len(lines)
        head = f"## {group.path} · {hits} (line {group.hit_lines})"
        ranges = [(start, end)] if end <= WHOLE_SYMBOL else _merge([
            (max(start, h.line - FILE_CONTEXT), min(end, h.line + FILE_CONTEXT))
            for h in group.hits
        ])
    kept: list[tuple[int, int]] = []
    used = 0
    for a, b in ranges:
        if used and used + (b - a + 1) > MAX_SOURCE_LINES:
            break
        kept.append((a, b))
        used += b - a + 1
    dropped = len(ranges) - len(kept)
    body = "\n      …\n".join(query.numbered(lines, a, b) for a, b in kept)
    if dropped:
        body += f"\n      … ({dropped} hit window{'s' if dropped != 1 else ''} not shown; raise --budget or --max-symbols)"
    return f"{head}\n```{lang}\n{body}\n```"


def _callers_block(root: str | Path, conn: sqlite3.Connection, group: Group, limit: int) -> str | None:
    if not group.symbol:
        return None
    rows = query._callers(
        conn, group.symbol["name"], group.symbol["id"],
        prefer_file=group.path, strict=True, stats={},
    )
    rows = query._dedupe(rows)
    if not rows:
        return None
    blocks = []
    for caller in rows[:limit]:
        lines = query.read_lines(root, caller["file"])
        snip = query.numbered(lines, caller["call_line"] - 3, caller["call_line"] + 3)
        blocks.append(
            f"### {caller['qualname']}  {caller['file']}:{caller['call_line']} (call site)\n"
            f"```\n{snip}\n```"
        )
    text = f"## Callers of {group.symbol['qualname']} ({len(rows)})\n" + "\n".join(blocks)
    hidden = len(rows) - len(blocks)
    if hidden:
        text += f"\n  … {hidden} more (raise --max-callers)"
    return text


def tests_block(root: str | Path, conn: sqlite3.Connection, symbol: dict, limit: int) -> str | None:
    tests = query.tests_for(conn, symbol, limit=limit)
    if not tests:
        return None
    return query._tests_section(root, tests)


def _downstream_block(conn: sqlite3.Connection, symbol: dict, root: str | Path | None = None,
                      budget_left: int | None = None) -> str | None:
    """Two hops down: definitions; a class reached on the way lists its methods.

    The last part matters more than it looks: a function that parses HTML calls
    `parse()`, which builds the `Tree` parser, and the handler that actually
    interprets the matched text is one of that class's methods.

    With `budget_left` to spare, the first (up to two) downstream functions ship
    their opening `query.SNIPPET_LINES` lines as well, so the logic is readable
    without a second `Read`; when it would not fit, the cheap line-number form
    is used instead of losing the section to `render.fit`.

    A function whose body is plumbing rather than the flow (`query.util_reason`)
    keeps its line and loses its body - `read_text`, `AppConfig.resolve` and the
    like are 12 lines of noise in every answer - and the body budget moves on to
    the next pick that is worth reading.
    """
    entries = query._callees(conn, symbol["id"])
    package = symbol["file"].split("/", 1)[0]
    picks: list[tuple[dict, int]] = []
    nested: dict[int, list[str]] = {}
    lines_used = 0
    for callee in entries:
        if len(picks) >= 4 or lines_used > 9:
            break
        definition = query._callee_definition(conn, callee, symbol["file"])
        if definition is None or definition["id"] == symbol["id"]:
            continue
        if langs.is_test_path(definition["file"]):
            continue
        if definition["file"].split("/", 1)[0] != package:
            continue
        picks.append((definition, callee["line"]))
        lines_used += 1
        children: list[str] = []
        for step in query._callees(conn, definition["id"])[:5]:
            nested_def = query._callee_definition(conn, step, definition["file"])
            if nested_def is None or nested_def["id"] in (symbol["id"], definition["id"]):
                continue
            if langs.is_test_path(nested_def["file"]):
                continue
            if nested_def["kind"] == "class":
                methods = [
                    query._row(r) for r in conn.execute(
                        "SELECT qualname, start_line FROM symbols WHERE qualname LIKE ?"
                        " AND kind IN ('method', 'function')"
                        " AND length(qualname) - length(replace(qualname, '.', '')) = 1"
                        " ORDER BY start_line",
                        (nested_def["qualname"] + ".%",),
                    )
                ]
                names = ", ".join(
                    f"{m['qualname'].rsplit('.', 1)[-1]}:{m['start_line']}" for m in methods[:6]
                )
                children.append(
                    f"    → {nested_def['qualname']}  {nested_def['file']}:{nested_def['start_line']}"
                    f"  (class; methods {names})" if names else
                    f"    → {nested_def['qualname']}  {nested_def['file']}:{nested_def['start_line']}  (class)"
                )
            else:
                children.append(
                    f"    → {nested_def['qualname']}  {nested_def['file']}:{nested_def['start_line']}"
                )
            lines_used += 1
            if lines_used > 9:
                break
        nested[definition["id"]] = children
    if not picks:
        return None

    bodies: dict[int, str] = {}
    utils: dict[int, str] = {}
    room = budget_left
    if root is not None and (budget_left is None or budget_left >= 140):
        for definition, _line in picks:
            if definition["kind"] == "class":
                continue
            reason = query.util_reason(conn, definition)
            if reason:
                utils[definition["id"]] = reason
        for definition, _line in picks:
            if len(bodies) >= 2 or (room is not None and room < 140):
                break
            if definition["kind"] == "class":
                continue
            if definition["id"] in utils:
                continue
            if definition["end_line"] < definition["start_line"]:
                continue
            text = query.body_snippet(root, definition)
            cost = query.count_tokens(text) + 6
            if room is not None and cost > room:
                continue
            bodies[definition["id"]] = text
            if room is not None:
                room -= cost

    out: list[str] = []
    for definition, line in picks:
        head = (
            f"  → {definition['qualname']}  {definition['file']}:{definition['start_line']}"
            f"  (called at line {line})"
        )
        if definition["id"] in utils:
            head += f"  · {utils[definition['id']]}, body skipped"
        out.append(head)
        body = bodies.get(definition["id"])
        if body:
            lang = langs.detect_lang(definition["file"]) or ""
            out.append(f"    ```{lang}")
            out.extend("    " + ln for ln in body.splitlines())
            out.append("    ```")
        out.extend(nested.get(definition["id"], []))
    if not bodies:
        head = "## Downstream (2 hops, definitions only; class methods listed, not all called)"
    else:
        head = (
            f"## Downstream (2 hops, {len(bodies)} body head{'s' if len(bodies) != 1 else ''}"
            f"; class methods listed, not all called)"
        )
    if utils:
        head = head.replace("; class methods", f", {len(utils)} util left as lines; class methods")
    return head + "\n" + "\n".join(out)


def _pattern_tests_block(groups: list[Group], skip: Group, limit: int = 4) -> str | None:
    tests = [g for g in groups if g is not skip and langs.is_test_path(g.path)]
    if not tests:
        return None
    total = len(tests)
    lines = []
    for group in tests[:limit]:
        name = group.symbol["qualname"] if group.symbol else "(module)"
        span = (
            f"{group.path}:{group.symbol['start_line']}-{group.symbol['end_line']}"
            if group.symbol else group.path
        )
        lines.append(f"  {span}  {name} · {len(group.hits)} hit{'s' if len(group.hits) != 1 else ''}")
    head = f"## Tests holding the pattern ({total})\n"
    head += "  (a regression test usually already contains the string that breaks)"
    return head + "\n" + "\n".join(lines)


# --------------------------------------------------------------------------- #
# compact answer: where the hits are, not the code around them
# --------------------------------------------------------------------------- #
COMPACT_TOKENS = 300
BARE_TOKENS = 60  # held back for locations of what does not fit with its text
SNIPPET_CHARS = 80


def _snippet(text: str, rx: re.Pattern | None) -> str:
    """One hit line, cut around the match rather than at its head."""
    text = text.strip()
    if len(text) <= SNIPPET_CHARS:
        return text
    match = rx.search(text) if rx else None
    start = max(0, min((match.start() if match else 0) - 20, len(text) - SNIPPET_CHARS))
    end = start + SNIPPET_CHARS
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


def _numbers(group: Group) -> str:
    more = len(group.hits) - 6
    return ",".join(str(h.line) for h in group.hits[:6]) + (f"(+{more})" if more > 0 else "")


def compact_text(found: Search, groups: list[Group], pattern: str,
                 limit: int = COMPACT_TOKENS) -> str:
    """Owner, path:line and the matching line for as many symbols as `limit` holds.

    Files take turns, so one busy file cannot hide the others.  What does not fit
    with its text is listed as a bare location, and the rest is counted.
    """
    nth: dict[str, int] = defaultdict(int)
    turns = []
    for rank, group in enumerate(groups):
        turns.append((nth[group.path], rank, group))
        nth[group.path] += 1
    order = [group for _, _, group in sorted(turns, key=lambda t: t[:2])]
    try:
        rx = re.compile(pattern, re.IGNORECASE if _smart_case(pattern) else 0)
    except re.error:
        rx = None
    files = len({g.path for g in groups})
    head = f'# find "{pattern}" · {len(found.hits)} hits · {len(groups)} symbols · {files} files'
    full: dict[str, list[str]] = {}
    bare: dict[str, list[str]] = {}
    shown: list[Group] = []

    def render_text() -> str:
        out = [head]
        for path, rows in full.items():
            out.append(path)
            out.extend(rows)
        if bare:
            out.append("also: " + " · ".join(f"{p}:{','.join(n)}" for p, n in bare.items()))
        if not groups:
            return "\n".join(out)
        hits = len(found.hits) - sum(min(len(g.hits), 6) for g in shown)
        if hits:
            lost = files - len({g.path for g in shown})
            out.append(f"omitted: {hits} hits, {len(groups) - len(shown)} symbols, {lost} files")
        out.append("more: detail=true (source, callers, tests) · ctxmap_focus target=<symbol|path:start-end>")
        return "\n".join(out)

    def row(group: Group) -> str:
        label = f" {group.symbol['qualname']}" if group.symbol else ""
        return f"  {_numbers(group)}{label}: {_snippet(group.hits[0].text, rx)}"

    for group in order:
        full.setdefault(group.path, []).append(row(group))
    shown.extend(order)
    everything = query.count_tokens(render_text()) <= limit
    if everything:
        return render_text()
    full.clear()
    shown.clear()
    for group in order:
        full.setdefault(group.path, []).append(row(group))
        shown.append(group)
        if query.count_tokens(render_text()) > limit - BARE_TOKENS:
            shown.pop()
            full[group.path].pop()
            if not full[group.path]:
                del full[group.path]
    for group in order:
        if group in shown:
            continue
        bare.setdefault(group.path, []).append(_numbers(group))
        shown.append(group)
        if query.count_tokens(render_text()) > limit:
            shown.pop()
            bare[group.path].pop()
            if not bare[group.path]:
                del bare[group.path]
    return render_text()


# --------------------------------------------------------------------------- #
# payload
# --------------------------------------------------------------------------- #
@query.request_cache()
def find_payload(
    root: str | Path,
    conn: sqlite3.Connection,
    check: dict,
    pattern: str,
    *,
    max_symbols: int = 3,
    max_callers: int = 3,
    max_tests: int = 3,
    ignore_case: bool = False,
    backend: str = "auto",
    found: Search | None = None,
    budget: int | None = None,
    include_matches: bool = True,
) -> dict:
    root = Path(root).resolve()
    found = found or search(root, pattern, ignore_case=ignore_case, backend=backend)
    groups = group_hits(conn, found, pattern)
    files = len({g.path for g in groups})
    title = (
        f'# ctxmap find · "{pattern}" · {len(found.hits)} hits in {len(groups)} symbols'
        f" · {files} files · {found.backend}"
    )
    meta = {
        "pattern": pattern,
        "hits": len(found.hits),
        "groups": len(groups),
        "files": files,
        "backend": found.backend,
        "search_ms": round(found.ms, 1),
        "scanned": found.files,
    }
    if include_matches:
        meta["matches"] = [
            {"path": g.path, "line": h.line, "symbol": g.label, "text": h.text}
            for g in groups for h in g.hits
        ]
    sections: list[tuple[str, str]] = []
    for index, group in enumerate(groups[:max_symbols]):
        sections.append((f"source:{group.label}", _source_block(root, group)))
        callers = _callers_block(root, conn, group, max_callers)
        if callers:
            sections.append((f"callers:{group.label}", callers))
        if group.symbol:
            tests = tests_block(root, conn, group.symbol, max_tests)
            if tests:
                sections.append((f"tests:{group.label}", tests))
            if index == 0:
                left = query.budget_left(budget, title, f"root {root}", sections, reserve=90)
                downstream = _downstream_block(conn, group.symbol, root=root, budget_left=left)
                if downstream:
                    sections.append(("downstream", downstream))
        if index == 0:
            pattern_tests = _pattern_tests_block(groups, group)
            if pattern_tests:
                sections.append(("tests-in-pattern", pattern_tests))

    # two compact lines: what was searched, then what the index check cost.  The
    # scanned-file count only says something new on a backend that scans everything.
    footer = (
        f"\n[search] {found.backend} · {len(found.hits)} hits · {len(groups)} symbols / {files} files"
    )
    if found.backend in ("rg", "python") and found.files != files:
        footer += f" · {found.files} scanned"
    footer += f" · {found.ms:.0f}ms"
    footer += (
        f"\n[index] {check['total_ms']:.1f}ms · changed {check['changed']}"
        f" · {check['files']} files / {check['symbols']} symbols"
    )
    if len(groups) > max_symbols:
        rest = ", ".join(
            f"{g.label} ({g.path}:{g.start}, {len(g.hits)})" for g in groups[max_symbols:max_symbols + 4]
        )
        footer += f"\n[more] {len(groups) - max_symbols} more: {rest}"

    payload = {
        "title": title,
        "subtitle": f"root {root}",
        "sections": sections,
        "footer": footer,
        "kind": "find",
        "must_keep": 1,
        **meta,
    }
    return payload
