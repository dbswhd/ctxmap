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
SHORT = 80  # a ranged read at or below this many lines counts as the rule's short-read exception
# Code-shaped names only: camelCase, PascalCase or snake_case. Plain words like `error` are log greps.
SYMBOL = re.compile(r'(?=\w*(?:[a-z][A-Z]|[A-Za-z]_[A-Za-z]))[A-Za-z_]\w{3,}|[A-Z][a-z]+[A-Z]\w*')
FALLBACK = True
WORKTREE_MAP = {}
_lines = {}


def _candidates(path):
    yield path, 'direct'
    if not FALLBACK:
        return
    # Explicit roots take precedence over the Orca naming convention.
    for root in Path(path).parents:
        if root in WORKTREE_MAP:
            yield WORKTREE_MAP[root] / Path(path).relative_to(root), 'mapped'
            return
    m = re.match(r'(.*)/orca/workspaces/([^/]+)/[^/]+/(.+)', path)
    if m:
        yield f'{m[1]}/Projects/{m[2]}/{m[3]}', 'fallback'


def line_count(path):
    """(lines, 'direct' | 'fallback' | 'mapped') or (None, None)."""
    # shortcut: today's file length, not the length when the turn ran; files edited since then drift.
    if path not in _lines:
        _lines[path] = (None, None)
        for candidate, source in _candidates(path):
            try:
                if not os.path.isfile(candidate):
                    continue
                with open(candidate, 'rb') as f:
                    _lines[path] = (sum(1 for _ in f), source)
                break
            except OSError:
                pass
    n, source = _lines[path]
    return (None, None) if source != 'direct' and not FALLBACK else (n, source)


def long_reads(seq, threshold):
    """Raw reads of long source files as (index, path, source), and how many source reads had no length."""
    hits, unknown = [], 0
    for i, e in enumerate(seq):
        if e.kind != 'raw_read' or e.span == -1:
            continue
        for f in e.files:
            if not f.endswith(SOURCE):
                continue
            n, source = line_count(f)
            if n is None:
                unknown += 1
            elif n >= threshold:
                hits.append((i, f, source))
    return hits, unknown


def id_search_candidates(seq):
    """Searches for one code-shaped identifier over an existing directory or several files."""
    hits = []
    for i, e in enumerate(seq):
        name = e.pattern.replace(r'\b', '')
        if e.kind != 'search' or not SYMBOL.fullmatch(name):
            continue
        # A pathless grep reads a pipe; deleted directories also drop out here.
        scope = e.files
        if len(scope) > 1 or (scope and os.path.isdir(scope[0])):
            hits.append((i, name))
    return hits


def classify(seq, threshold, short=SHORT):
    out = Counter()
    reads, unknown = long_reads(seq, threshold)
    out['unknown_length_source_reads'] += unknown
    out['unknown_length_turns'] += bool(unknown)
    has_read = any(e.kind == 'read' for e in seq)
    if has_read and not reads:
        # Turns ctxmap read may have settled on its own; the opportunity denominator cannot see them.
        out['read_without_long_raw_turns'] += 1
        if unknown:
            out['read_without_long_unknown_length_turns'] += 1
        elif any(e.kind == 'raw_read' and e.span != -1 for e in seq):
            out['read_without_long_other_raw_turns'] += 1
        else:
            out['read_without_any_raw_turns'] += 1
    if reads:
        out['long_read_turns'] += 1
        out['long_read_with_any_read'] += has_read
        out['long_raw_reads'] += len(reads)
        wide = [(i, f, src) for i, f, src in reads if seq[i].span == 0 or (seq[i].span or 0) > short]
        if not wide:
            out['unknown_span_turns' if any(seq[i].span is None for i, _, _ in reads)
                else 'short_ranges_only_turns'] += 1
            return out | _ids(seq)
        i, f, src = wide[0]
        out['wide_read_turns'] += 1
        out['wide_fallback_turns'] += src != 'direct'
        out['wide_mapped_turns'] += src == 'mapped'
        before = [e for e in seq[:i] if e.kind == 'read']
        if before:
            out['wide_any_read_before'] += 1
            same = [e for e in before if f in e.files]
            if same:
                out['wide_same_file_read_before'] += 1
                out['wide_same_file_read_earlier_batch'] += any(e.batch != seq[i].batch for e in same)
            elif any(not e.files for e in before):
                out['wide_read_before_path_unknown'] += 1
            else:
                out['wide_read_before_other_file'] += 1
    return out | _ids(seq)


def _ids(seq):
    out = Counter()
    hits = id_search_candidates(seq)
    if hits:
        first, name = hits[0]
        out['id_search_candidate_turns'] += 1
        out['id_search_candidates'] += len(hits)
        focus = [e for e in seq[:first] if e.kind == 'focus']
        out['id_search_any_focus_before'] += bool(focus)
        out['id_search_same_symbol_focus_before'] += any(
            e.symbol == name or e.symbol.rsplit('.', 1)[-1] == name for e in focus)
    return out


def report(tasks, thresholds, short=SHORT):
    result = {}
    for engine, seq, _, _ in tasks:
        stats = result.setdefault(engine, {'turns': 0, **{str(t): Counter() for t in thresholds}})
        stats['turns'] += 1
        for t in thresholds:
            stats[str(t)].update(classify(seq, t, short))
    return result


def _selftest():
    from trial_targets import Event
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        big, other = os.path.join(d, 'big.py'), os.path.join(d, 'other.py')
        Path(big).write_text('x\n' * 400)
        seq = [Event('read', 0, (big,)), Event('raw_read', 1, (big,), span=0),
               Event('search', 2, (d,), pattern='do_work'), Event('focus', 3, symbol='do_work')]
        c = classify(seq, 300)
        assert c['wide_read_turns'] == c['wide_same_file_read_before'] == c['wide_same_file_read_earlier_batch'] == 1, c
        assert c['id_search_candidate_turns'] == 1 and not c['id_search_any_focus_before'], c
        assert not classify(seq, 500)['long_read_turns']
        # Same batch, other file and unknown path are kept apart from same-file compliance.
        c = classify([Event('read', 1, (big,)), Event('raw_read', 1, (big,), span=0)], 300)
        assert c['wide_same_file_read_before'] == 1 and not c['wide_same_file_read_earlier_batch'], c
        c = classify([Event('read', 0, (other,)), Event('raw_read', 1, (big,), span=0)], 300)
        assert c['wide_read_before_other_file'] == 1 and not c['wide_same_file_read_before'], c
        c = classify([Event('read', 0, ()), Event('raw_read', 1, (big,), span=0)], 300)
        assert c['wide_read_before_path_unknown'] == 1, c
        assert classify([Event('raw_read', 0, (big,), span=40)], 300)['short_ranges_only_turns'] == 1
        assert classify([Event('raw_read', 0, (big,), span=None)], 300)['unknown_span_turns'] == 1
        assert not classify([Event('raw_read', 0, (big,), span=-1)], 300)['long_read_turns']
        assert classify([Event('raw_read', 0, (big,), span=100)], 300, short=120)['short_ranges_only_turns'] == 1
        assert classify([Event('read', 0, (other,))], 300)['read_without_long_raw_turns'] == 1
        c = classify([Event('focus', 0, symbol='Foo.do_work'), Event('search', 1, (d,), pattern='do_work')], 300)
        assert c['id_search_same_symbol_focus_before'] == 1, c
        assert not classify([Event('search', 0, (d,), pattern='error')], 300)['id_search_candidate_turns']
        assert not classify([Event('search', 0, (), pattern='do_work')], 300)['id_search_candidate_turns']
        assert not classify([Event('search', 0, (big,), pattern='do_work')], 300)['id_search_candidate_turns']


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--since', type=instant)
    parser.add_argument('--until', type=instant)
    parser.add_argument('--threshold', type=int, action='append')
    parser.add_argument('--short', type=int, default=SHORT)
    fallback = parser.add_mutually_exclusive_group()
    fallback.add_argument('--no-fallback', action='store_true', help='skip main-checkout stand-ins for deleted worktrees')
    fallback.add_argument('--worktree-map', action='append', nargs=2, metavar=('OLD', 'CHECKOUT'),
                          help='use a verified checkout for missing files below OLD (repeatable)')
    parser.add_argument('--selftest', action='store_true')
    parser.add_argument('files', nargs='*', type=Path)
    args = parser.parse_args()
    if args.selftest:
        _selftest()
        print('ok')
        raise SystemExit
    if not (args.since and args.until) or args.since >= args.until:
        parser.error('--since must precede --until')
    FALLBACK = not args.no_fallback
    for old, checkout in args.worktree_map or []:
        old, checkout = Path(old).absolute(), Path(checkout).absolute()
        if not checkout.is_dir() or old in WORKTREE_MAP:
            parser.error('each OLD must be unique and CHECKOUT must be an existing directory')
        WORKTREE_MAP[old] = checkout
    paths = args.files or [p for pattern in ('.claude/projects/*/*.jsonl', '.codex/sessions/**/*.jsonl')
                           for p in Path.home().glob(pattern)]
    print(json.dumps(report(read(paths, args.since, args.until, Counter()),
                            args.threshold or [300], args.short), indent=2))
