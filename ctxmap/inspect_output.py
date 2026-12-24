"""Local, line-addressable previews of files and command output."""
from __future__ import annotations

import re
import shlex
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

from . import gitx, store, usage
from .render import count_tokens

ERROR = re.compile(r"\b(?:error|failed|failure|fatal|panic|exception|traceback|\w+(?:Error|Exception))\b", re.I)
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_HUNK = re.compile(r"^@@ -\d+(?:,(\d{1,12}))? \+\d+(?:,(\d{1,12}))? @@")
_VOLATILE = re.compile(r"^\s*(?:\[?\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\]?\s+)?|(?<!\w)0x[\da-fA-F]+\b")


def template(line):
    # Preserve numbers in diagnostics (status codes, line numbers, expected values).
    return _VOLATILE.sub("", _ANSI.sub("", line)).strip()


def inspect_lines(lines):
    groups, counts, diff, hunks = {}, Counter(), {}, []
    current = None
    old = new = 0
    for i, line in enumerate(lines):
        # Strip color, but retain the leading space on context lines.
        line = _ANSI.sub("", line) if "\x1b" in line else line
        patch = False
        if line.startswith("diff --git "):
            current = i
            old = new = 0
            diff[i] = [0, 0]
            patch = True
        elif current is not None and (hunk := _HUNK.match(line)):
            hunks.append(i)
            old, new = (int(n or 1) for n in hunk.groups())
            patch = True
        elif current is not None and (old or new):
            if line.startswith("+") and new:
                diff[current][0] += 1
                new -= 1
            elif line.startswith("-") and old:
                diff[current][1] += 1
                old -= 1
            elif line.startswith(" ") and old and new:
                old -= 1
                new -= 1
            elif not line.startswith("\\ No newline"):
                current = None
                old = new = 0
            patch = current is not None
        elif current is not None and line.startswith(("--- ", "+++ ", "rename from ", "rename to ",
                                                       "copy from ", "copy to ", "Binary files ")):
            patch = True
        # A runtime error following a patch must not merge with identical source text.
        key = template(line)
        if key:
            groups.setdefault((patch, key), i)
            counts[patch, key] += 1
    labels = {i: f"+{plus} -{minus}" for i, (plus, minus) in diff.items()}
    errors, repeats = [], []
    for (patch, key), i in groups.items():
        if not patch and ERROR.search(key):
            errors.append(i)
        if counts[patch, key] > 1:
            repeats.append(i)
            labels.setdefault(i, f"x{counts[patch, key]}")
    priority = errors + list(diff) + [0, len(lines)-1] + repeats + hunks
    for i in errors + hunks:
        priority.extend([i-1, i+1, i+2])
    priority.extend(range(max(0, len(lines)-8), len(lines)))
    priority.extend(groups.values())
    # Context windows and tail lines must not reintroduce grouped duplicates.
    representatives = set(groups.values())
    summary = ""
    if diff:
        added = sum(pair[0] for pair in diff.values())
        removed = sum(pair[1] for pair in diff.values())
        summary = f" · {len(diff)} file{'s' if len(diff) != 1 else ''} · +{added} -{removed}"
    summary += f" · {len(errors)} diagnostic candidate{'s' if len(errors) != 1 else ''}"
    if errors:
        summary += f" · first at line {errors[0]+1}"
    return [i for i in priority if i in representatives or i in diff], labels, set(errors), summary


def _complete(text, budget, exit_code):
    """Return None when the report needs a recoverable excerpt."""
    if count_tokens(text) > budget:
        return None
    if exit_code is None:
        return text
    lines = text.split("\n")
    if not text or text.endswith("\n"):
        lines.pop()
    summary = inspect_lines(lines)[3] if lines else " · 0 diagnostic candidates"
    report = f"inspect · exit {exit_code} · {len(lines)} line{'' if len(lines) == 1 else 's'}{summary}\n{text}"
    return report if count_tokens(report) <= budget else None


def preview(text, *, mode, path, budget=2000, query="", exit_code=None):
    """Return original text or a bounded preview. No disk access to the source."""
    complete = _complete(text, budget, exit_code)
    if complete is not None:
        return complete
    return _excerpt(text, mode, path, budget, query, exit_code)


def _excerpt(text, mode, path, budget, query, exit_code):
    status = "" if exit_code is None else f" · exit {exit_code}"
    lines = text.split("\n")
    if not text or text.endswith("\n"):
        lines.pop()
    hint = summary = count = ""
    places = []
    if mode == "read":
        from .read import _sections, focus_hint, match_summary, ranked_lines
        sections = _sections(lines, path)
        order, labels, diagnostics = ranked_lines(lines, path, query, sections=sections), {}, set()
        hint = focus_hint(sections, query, lines=lines)
        count, places = match_summary(lines, sections, query)
    else:
        order, labels, diagnostics, summary = inspect_lines(lines)
    if path.startswith("-"):
        path = "./" + path
    title = f"{mode}{status} · {len(lines)} lines"
    recovery = f" · full: ctxmap read {shlex.quote(path)} --lines 1:{len(lines)}"
    # The match outcome is short enough for the 32 tokens reserved below, so it always stays.
    heading = title + count + summary
    if summary and count_tokens(heading + recovery) + 32 > budget:
        # Preserve recovery for long paths that fit before summary fields were added.
        heading = title
    for shown in range(min(5, len(places)), 0, -1):
        more = f", +{len(places)-shown} more" if len(places) > shown else ""
        located = f"{count}: {', '.join(places[:shown])}{more}"
        if (count_tokens(title + located + recovery) + 32 <= budget
                and (shown == 1 or count_tokens(located) <= budget // 4)):
            heading = title + located
            break
    header = heading + recovery
    if count_tokens(title + recovery) + 32 > budget:
        raise ValueError("budget too small for source reference")
    rows = {}
    partial = set()
    if hint and (budget < 256 or count_tokens(header + hint) > budget // 3):
        hint = ""
    remaining = budget - count_tokens(header + hint) - (26 if diagnostics else 15)
    for i in dict.fromkeys(order):
        if remaining < 6:
            break
        if not 0 <= i < len(lines) or not lines[i].strip():
            continue
        prefix = f"{i+1}" + (f" [{labels[i]}]" if i in labels else "") + ": "
        row = prefix + lines[i].rstrip("\r") + "\n"
        cost = count_tokens(row)
        if cost > remaining:
            if remaining < 45 or (rows and i not in diagnostics):
                continue
            # Even a one-line minified file must leave a useful, marked excerpt.
            allowance = min(remaining, max(64, budget // 4)) if i in diagnostics else remaining
            lo, hi = 0, min(len(lines[i]), allowance * 16)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if count_tokens(prefix + lines[i][:mid] + " …[partial]\n") <= allowance:
                    lo = mid
                else:
                    hi = mid - 1
            hit = ERROR.search(lines[i]) if i in diagnostics else None
            if hit and hit.start() >= lo:
                start = max(0, hit.start() - 12)
                lo = min(lo, len(lines[i])-start)
                row = prefix + "…" + lines[i][start:start+lo] + " …[partial]\n"
            else:
                row = prefix + lines[i][:lo] + " …[partial]\n"
            partial.add(i)
            cost = count_tokens(row)
        rows[i] = row
        remaining -= cost
    while True:
        missing = len(diagnostics - (rows.keys() - partial))
        warning = f" · {missing} diagnostic groups incomplete" if missing else ""
        out = (f"{heading}{warning}{recovery} · {len(lines)-len(rows)} omitted{hint}\n"
               + "".join(rows[i] for i in sorted(rows)))
        if count_tokens(out) <= budget:
            return out
        if not rows:
            raise ValueError("budget too small for source reference")
        rows.popitem()


def _log(args, tokens, started):
    """Record the run in the repository around the working directory, if there is one."""
    try:
        ms = (time.perf_counter() - started) * 1000
        top = gitx.toplevel(".") if usage.enabled() else ""
        if not top:
            return
        folder = Path(top, store.INDEX_DIR)
        # Reading a file must not move an older `.ctxmap`; the next map/focus does that.
        if not folder.exists() and Path(top, store.OLD_INDEX_DIR).exists():
            return
        store.ignore_index_dir(folder)
        usage.record(top, args.cmd, target=args.path, tokens=tokens, ms=ms)
    except Exception:
        # The answer is already printed; logging must not change the exit status.
        pass


def run(args):
    started = time.perf_counter()
    status = getattr(args, "exit_code", None)
    try:
        if status is not None and not 0 <= status <= 255:
            raise ValueError("--exit-code must be between 0 and 255")
        if args.budget < 128:
            raise ValueError("--budget must be at least 128")
        piped = args.path == "-"
        source = None if piped else Path(args.path)
        data = sys.stdin.buffer.read() if piped else source.read_bytes()
        if b"\0" in data:
            raise ValueError("expected UTF-8 text, got binary input")
        text = data.decode("utf-8")
        if getattr(args, "lines", None):
            match = re.fullmatch(r"(\d+):(\d+)", args.lines)
            if not match:
                raise ValueError("--lines expects START:END")
            start, end = map(int, match.groups())
            rows = data.split(b"\n")
            if start < 1 or end < start or start > len(rows)-int(data.endswith(b"\n")):
                raise ValueError("invalid line range")
            part = b"\n".join(rows[start-1:end]) + (b"\n" if end < len(rows) else b"")
            sys.stdout.buffer.write(part)
            # shortcut: bytes/4, since tokenizing an unbounded range is slow; count properly if --lines cost matters.
            _log(args, len(part) // 4, started)
            return 0
        path = args.path
        result = _complete(text, args.budget, status)
        if result is None:
            if piped or not source.is_file():
                with tempfile.NamedTemporaryFile(prefix="ctxmap-", suffix=".txt", delete=False) as tmp:
                    tmp.write(data)
                    path = tmp.name
            result = _excerpt(text, args.cmd, path, args.budget, getattr(args, "query", None) or "", status)
        sys.stdout.buffer.write(result.encode("utf-8"))
        _log(args, count_tokens(result), started)
        return status or 0
    except (OSError, ValueError) as exc:
        print(f"ctxmap {args.cmd}: {exc}", file=sys.stderr)
        return status if status and 0 < status <= 255 else 2
