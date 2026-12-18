"""Count turns where the trial rules applied, and whether ctxmap came first.

Reuses trial.py turn boundaries. Prints counts only, never paths or patterns.
"""
import argparse
import json
import os
import re
from collections import Counter
from pathlib import Path

if __package__:
    from .observe import instant
    from .trial import read
else:
    from observe import instant
    from trial import read

SOURCE = ('.py', '.js', '.ts', '.tsx', '.swift')
# Code-shaped names only: camelCase, PascalCase or snake_case. Plain words like `error` are log greps.
SHORT = 80  # a ranged read at or below this many lines counts as the rule's short-read exception
SYMBOL = re.compile(r'(?=\w*(?:[a-z][A-Z]|[A-Za-z]_[A-Za-z]))[A-Za-z_]\w{3,}|[A-Z][a-z]+[A-Z]\w*')
_lines = {}


def line_count(path):
    # shortcut: today's file length, not the length when the turn ran; files edited since then drift.
    if path not in _lines:
        _lines[path] = None
        # Orca worktrees are deleted after merge; fall back to the same path in the main checkout.
        m = re.match(r'(.*)/orca/workspaces/([^/]+)/[^/]+/(.+)', path)
        for candidate in [path] + ([f'{m[1]}/Projects/{m[2]}/{m[3]}'] if m else []):
            try:
                with open(candidate, 'rb') as f:
                    _lines[path] = sum(1 for _ in f)
                break
            except OSError:
                pass
    return _lines[path]


def long_reads(seq, threshold):
    """Raw reads of existing source files at or above the threshold, plus unknown-length ones."""
    hits, unknown = [], 0
    for i, e in enumerate(seq):
        if e.kind != 'raw_read':
            continue
        for f in e.files:
            if not f.endswith(SOURCE):
                continue
            n = line_count(f)
            if n is None:
                unknown += 1
            elif n >= threshold:
                hits.append((i, f))
    return hits, unknown


def symbol_searches(seq):
    """Searches for one bare identifier over a directory or several files."""
    hits = []
    for i, e in enumerate(seq):
        if e.kind != 'search' or not SYMBOL.fullmatch(e.pattern.replace(r'\b', '')):
            continue
        # A pathless grep reads a pipe, so only explicit directories or several files count (lower bound).
        scope = e.files
        if len(scope) > 1 or (scope and os.path.isdir(scope[0])):
            hits.append((i, e.pattern.replace(r'\b', '')))
    return hits


def classify(seq, threshold):
    out = Counter()
    reads, unknown = long_reads(seq, threshold)
    out['unknown_source_reads'] += unknown
    if reads:
        out['long_read_turns'] += 1
        first = reads[0][0]
        if any(e.kind == 'read' for e in seq[:first]):
            out['long_read_after_ctxmap_read'] += 1
        if any(e.kind == 'read' for e in seq):
            out['long_read_with_any_read'] += 1
        out['long_raw_reads'] += len(reads)
        wide = [i for i, _ in reads if not 0 < seq[i].span <= SHORT]
        if wide:
            out['wide_read_turns'] += 1
            if any(e.kind == 'read' for e in seq[:wide[0]]):
                out['wide_read_after_ctxmap_read'] += 1
        else:
            out['short_ranges_only_turns'] += 1
    searches = symbol_searches(seq)
    if searches:
        out['symbol_search_turns'] += 1
        first, name = searches[0]
        if any(e.kind == 'focus' for e in seq[:first]):
            out['symbol_search_after_focus'] += 1
        if any(e.kind == 'focus' for e in seq):
            out['symbol_search_with_any_focus'] += 1
        out['symbol_searches'] += len(searches)
    return out


def report(tasks, thresholds):
    result = {}
    for engine, seq, _, _ in tasks:
        stats = result.setdefault(engine, {'turns': 0, **{str(t): Counter() for t in thresholds}})
        stats['turns'] += 1
        for t in thresholds:
            stats[str(t)].update(classify(seq, t))
    return result


def _selftest():
    from trial_targets import Event
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        big = os.path.join(d, 'big.py')
        Path(big).write_text('x\n' * 400)
        seq = [Event('read', 0, (big,)), Event('raw_read', 1, (big,)),
               Event('search', 2, (d,), pattern='do_work'), Event('focus', 3, symbol='do_work')]
        assert not classify([Event('search', 0, (d,), pattern='error')], 300)['symbol_search_turns']
        assert not classify([Event('search', 0, (), pattern='do_work')], 300)['symbol_search_turns']
        c = classify(seq, 300)
        assert c['long_read_turns'] == c['long_read_after_ctxmap_read'] == 1, c
        assert c['symbol_search_turns'] == 1 and not c['symbol_search_after_focus'], c
        assert c['symbol_search_with_any_focus'] == 1, c
        assert not classify(seq, 500)['long_read_turns']
        assert c['wide_read_turns'] == c['wide_read_after_ctxmap_read'] == 1, c
        short = classify([Event('raw_read', 0, (big,), span=40)], 300)
        assert short['short_ranges_only_turns'] == 1 and not short['wide_read_turns'], short
        # One named file is a same-file lookup, not a cross-file relation search.
        assert not classify([Event('search', 0, (big,), pattern='do_work')], 300)['symbol_search_turns']


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--since', type=instant)
    parser.add_argument('--until', type=instant)
    parser.add_argument('--threshold', type=int, action='append')
    parser.add_argument('--selftest', action='store_true')
    parser.add_argument('files', nargs='*', type=Path)
    args = parser.parse_args()
    if args.selftest:
        _selftest()
        print('ok')
        raise SystemExit
    if not (args.since and args.until) or args.since >= args.until:
        parser.error('--since must precede --until')
    paths = args.files or [p for pattern in ('.claude/projects/*/*.jsonl', '.codex/sessions/**/*.jsonl')
                           for p in Path.home().glob(pattern)]
    print(json.dumps(report(read(paths, args.since, args.until, Counter()),
                            args.threshold or [300]), indent=2))
