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
    span: int = 0  # lines a raw read asked for; 0 means the whole file or unknown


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
        files, symbol, pattern, exact, span = [], '', '', False, 0
        if kind in ('focus', 'read', 'inspect'):
            args = argv[2:]
            exact = any(a == '--lines' or a.startswith('--lines=') for a in args)
            files = positional(args, {'--budget', '--query', '--lines', '--root',
                                      '--max-callers', '--max-callees'})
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
            files = positional(argv[1:], {'-n', '-c', '--lines', '--bytes'}
                               if argv[0] in ('head', 'tail', 'Read') else set())
            if argv[0] == 'sed':
                files = files[1:]
            span = _span(argv)
        keys = tuple(key for f in files if (key := path_key(cwd, f)))
        yield Event(kind, batch, keys, symbol, pattern, exact,
                    kind == 'focus' and '--relations' in argv, span)


def _span(argv):
    for i, arg in enumerate(argv[1:], 1):
        if argv[0] == 'sed' and (m := re.fullmatch(r"(\d+)(?:,(\d+))?p", arg)):
            return int(m[2] or m[1]) - int(m[1]) + 1
        if argv[0] != 'sed' and arg == '-n' and argv[i + 1:i + 2] and argv[i + 1].isdigit():
            return int(argv[i + 1])
        if argv[0] in ('head', 'tail') and re.fullmatch(r'-\d+', arg):
            return int(arg[1:])
    return 0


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
