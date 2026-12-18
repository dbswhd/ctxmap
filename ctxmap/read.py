"""Rank original lines for budgeted reads without consulting the repo index."""
from __future__ import annotations

import re

from . import langs

# Avoid building a syntax tree and call graph for huge or generated inputs.
_MAX_PARSE_CHARS = 500_000
_HEADER = re.compile(
    r"\s*(?:#{1,6}\s+\S|\[[^\]]+\]\s*$|"
    r"(?:(?:export|default|public|private|static|async|pub)\s+)*"
    r"(?:(?:def|class|function|func|fn|struct|enum|interface|protocol|actor|trait|impl)\s+\w"
    r"|(?:let|const|var)\s+\w+\s*=.*=>))"
)


def _sections(lines: list[str], path: str) -> dict[int, tuple[int, str]]:
    """Map declaration rows to exclusive ends and qualified names."""
    lang = langs.detect_lang(path) if path else None
    if lang and len(lines) + sum(map(len, lines)) <= _MAX_PARSE_CHARS:
        try:
            symbols, _ = langs.extract("\n".join(lines).encode(), lang, path)
        except (ImportError, RecursionError, ValueError):
            # A truncated session excerpt or deeply nested input can fail to parse.
            symbols = []
        sections = {}
        for symbol in symbols:
            if symbol.kind == "module":
                continue
            start = symbol.start_line - 1
            # Python extraction includes the decorators in the source range.
            if lang == "python" and lines[start].lstrip().startswith("@"):
                start = next((i for i in range(start + 1, symbol.end_line)
                              if lines[i].lstrip().startswith(("def ", "async def ", "class "))), start)
            sections[start] = (symbol.end_line, symbol.qualname)
        if sections:
            return sections

    starts = [i for i, line in enumerate(lines) if _HEADER.match(line)]
    return {i: (end, "") for i, end in zip(starts, starts[1:] + [len(lines)])}


def _scoped_rows(lines, sections):
    """Yield each line with its innermost enclosing declaration, if any."""
    stack = []
    for i, line in enumerate(lines):
        while stack and sections[stack[-1]][0] <= i:
            stack.pop()
        if i in sections:
            stack.append(i)
        yield i, line, stack[-1] if stack else None


def focus_hint(sections: dict[int, tuple[int, str]], query: str, *, lines=None) -> str:
    """Offer one concrete local declaration, never a query or placeholder."""
    names = [name for _, name in sections.values() if name]
    if not names:
        return ""
    needle = query.strip().casefold()
    if not needle:
        matches = [name for name in names if "." not in name]
    else:
        # A bare name also matches methods, just as focus resolves simple names.
        candidates = [(name, (name if "." in needle else name.rsplit(".", 1)[-1]).casefold())
                      for name in names]
        matches = [name for name, key in candidates if key == needle]
        if not matches and not any(char.isalnum() for char in needle):
            return ""
        if not matches:
            matches = [name for name, key in candidates if needle in key]
        if not matches and lines is not None:
            owners = {scope for _, line, scope in _scoped_rows(lines, sections)
                      if needle in line.casefold()}
            if len(owners) == 1 and None not in owners:
                owner = sections[owners.pop()][1]
                matches = [name for name in names if name == owner]
    if len(matches) != 1:
        return ""
    target = matches[0]
    if len(target) > 64 or not all(part.isidentifier() for part in target.split(".")):
        return ""
    return f" · callers/tests: ctxmap focus {target} --relations"


def ranked_lines(lines: list[str], path: str, query: str = "", *, sections=None) -> list[int]:
    """Return every zero-based row once, most informative first, stable on ties."""
    if sections is None:
        sections = _sections(lines, path)
    needle = query.strip().casefold()
    scores = bytearray(len(lines))
    matched = set()
    for i, line, scope in _scoped_rows(lines, sections):
        if i in sections:
            scores[i] = max(scores[i], 3)
        elif line.strip():
            scores[i] = max(scores[i], 2 if i == 0 else 1)

        if not needle:
            continue
        named = i in sections and needle in sections[i][1].casefold()
        if named or needle in line.casefold():
            scores[i] = 8 if i in sections else 7
            start, stop = 0, len(lines)
            if scope is not None:
                start = scope
                stop = sections[start][0]
                matched.add(start)
            for j in range(max(start, i - 2), min(stop, i + 3)):
                scores[j] = max(scores[j], 5)

    # Expand each selected scope once, even for repeated hits and nested scopes.
    end = 0
    for i in range(len(lines)):
        if i in matched:
            scores[i] = max(scores[i], 6)
            end = max(end, sections[i][0])
        if i < end:
            scores[i] = max(scores[i], 4)
    return sorted(range(len(lines)), key=scores.__getitem__, reverse=True)
