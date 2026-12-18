"""Conservative target matching for local trial logs. Never emit paths in reports."""
import os
import re
from collections import Counter
from dataclasses import dataclass


@dataclass(frozen=True)
class Event:
    kind: str
    batch: int
    files: tuple = ()
    symbol: str = ''
    pattern: str = ''
    exact_lines: bool = False
    relations: bool = False
    span: 'int | None' = None  # lines a raw read asked for; 0 means the whole file, -1 no lines, None unknown


def path_key(cwd, value):
    if not value or value == '-' or re.search(r'[$*?{}\[\]`]', value):
        return None
    if not os.path.isabs(value) and cwd is None:
        return None
    return os.path.normpath(os.path.join(cwd or '', value))


def positional(args, takes_value):
    result = []
    it = iter(args)
    for arg in it:
        if arg == '--':
            result.extend(it)
            break
        if arg in takes_value:
            next(it, None)
        elif not arg.startswith('-'):
            result.append(arg)
    return result


def events(parsed, base, batch):
    cwd = base
    for kind, argv in parsed:
        if kind in ('cwd', 'cd'):
            cwd = path_key(base if kind == 'cwd' else cwd, argv[-1]) if len(argv) > 1 else None
            continue
        files, symbol, pattern, exact, span = [], '', '', False, None
        if kind in ('focus', 'read', 'inspect'):
            args = argv[2:]
            exact = any(a == '--lines' or a.startswith('--lines=') for a in args)
            files = positional(args, {'--budget', '--query', '--lines', '--root',
                                      '--max-callers', '--max-callees', '--exit-code'})
            if kind == 'focus' and files:
                target = files[0]
                if re.fullmatch(r'[\w.]+', target) and not target.endswith(
                        ('.py', '.js', '.ts', '.tsx', '.swift')):
                    symbol, files = target, []
                else:
                    files = [re.sub(r':\d+-\d+$', '', target)]
        elif kind == 'search':
            args = positional(argv[1:], {'-g', '--glob', '-t', '--type', '-A', '-B', '-C',
                                         '--context', '-m', '--max-count', '--max-depth'})
            if args:
                pattern, files = args[0], args[1:]
        elif kind == 'raw_read' and argv:
            takes = {'head': {'-n', '-c', '--lines', '--bytes'}, 'tail': {'-n', '-c', '--lines', '--bytes'},
                     'Read': {'-n'}, 'sed': {'-e', '--expression'}}.get(argv[0], set())
            files = positional(argv[1:], takes)
            if argv[0] == 'sed' and not _sed_scripts(argv):
                files = files[1:]
            span = _span(argv)
        keys = tuple(key for f in files if (key := path_key(cwd, f)))
        yield Event(kind, batch, keys, symbol, pattern, exact,
                    kind == 'focus' and '--relations' in argv, span)


def _sed_scripts(argv):
    return [v for a, v in zip(argv[1:], argv[2:]) if a in ('-e', '--expression')]


def _span(argv):
    """Requested line count: 0 for the whole file, None when the command cannot be read statically."""
    cmd, args = argv[0], argv[1:]
    if cmd == 'cat':
        return 0
    if cmd == 'sed':
        quiet = any(a in ('--quiet', '--silent') or re.fullmatch(r'-[a-zA-Z]*n[a-zA-Z]*', a) for a in args)
        if not quiet:
            return 0  # without -n sed prints every line
        scripts = _sed_scripts(argv) or [a for a in args if not a.startswith('-')][:1]
        total = 0
        for part in (p.strip() for s in scripts for p in s.split(';') if p.strip()):
            m = re.fullmatch(r'(\d+)(?:,(\d+))?p', part)
            if not m:
                return None
            total += int(m[2] or m[1]) - int(m[1]) + 1
        return total or None
    if cmd in ('head', 'tail', 'Read'):
        if any(a in ('-c', '--bytes') or a.startswith(('-c', '--bytes=')) for a in args):
            return None  # byte counts say nothing about lines
        for i, a in enumerate(args):
            value = (args[i + 1] if a in ('-n', '--lines') and i + 1 < len(args) else
                     a[2:] if re.fullmatch(r'-n\+?\d+', a) else a[8:] if a.startswith('--lines=') else
                     a[1:] if cmd != 'Read' and re.fullmatch(r'-\d+', a) else None)
            if value is not None:
                if not value.isdigit():
                    return None  # tail -n +N reads to the end
                return int(value) or -1  # -1: asked for no lines
        return 0 if cmd == 'Read' else 10
    return None


def same_target(first, later):
    if set(first.files).intersection(later.files):
        return True
    if not first.symbol:
        return False
    if later.kind == 'focus':
        return first.symbol == later.symbol
    return later.kind == 'search' and bool(re.search(
        r'(?<!\w)' + re.escape(first.symbol) + r'(?!\w)', later.pattern.replace(r'\b', '')))


def followups(group, tool):
    totals = Counter()
    for seq, _, _ in group:
        sources = []
        relations = sum(e.relations for e in seq if e.kind == tool)
        totals['relations_calls'] += relations
        totals['relations_turns'] += bool(relations)
        flags = set()
        for event in seq:
            if event.kind not in ('raw_read', 'search', 'inspect', 'read', 'focus'):
                continue
            if any(src.batch != event.batch and same_target(src, event) for src in sources):
                flags.add('same_target_turns')
                flags.add('same_' + event.kind + '_turns')
                if event.kind in ('raw_read', 'search'):
                    flags.add('same_raw_or_search_turns')
                if event.kind == 'read' and event.exact_lines:
                    flags.add('same_lines_turns')
            if event.kind == tool and (event.files or event.symbol):
                sources.append(event)
        totals.update(flags)
        totals['trackable_calls'] += len(sources)
        totals['trackable_turns'] += bool(sources)
    result = {key: totals[key] for key in (
        'trackable_calls', 'trackable_turns', 'same_target_turns', 'same_raw_or_search_turns',
        'same_search_turns', 'same_raw_read_turns', 'same_read_turns', 'same_lines_turns',
        'same_inspect_turns', 'same_focus_turns')}
    if tool == 'focus':
        result.update(relations_calls=totals['relations_calls'], relations_turns=totals['relations_turns'])
    return result
