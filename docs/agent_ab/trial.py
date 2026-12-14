"""Aggregate local main-thread turns by start time, without exporting transcripts."""
import argparse
import json
import re
from collections import Counter
from pathlib import Path
from statistics import median

if __package__:
    from .observe import instant
else:
    from observe import instant

TOOLS = ('focus', 'read', 'inspect')
COMMAND = re.compile(r'(?:^|[;&|\n(])\s*(?:ctxmap\s+(focus|read|inspect)|(rg|grep|cat|sed|head|tail))\b')
WRAPPED = re.compile(r"""tools\.mcp__ctxmap__ctxmap_(focus|read|inspect)\s*\(|"""
                     r"""tools\.exec_command\s*\(\s*\{\s*["']?cmd["']?\s*:\s*([`'"])(.*?)\2""", re.S)


def calls(name, args):
    suffix = name.split('__')[-1]
    if suffix in ('ctxmap_focus', 'ctxmap_read', 'ctxmap_inspect'):
        yield suffix[7:]
    elif name in ('Read', 'Grep', 'Glob'):
        yield 'raw_read' if name == 'Read' else 'search'
    elif name in ('Bash', 'exec_command') and isinstance(args, dict):
        for tool, raw in COMMAND.findall(args.get('cmd') or args.get('command') or ''):
            yield tool or ('search' if raw in ('rg', 'grep') else 'raw_read')
    elif name == 'exec' and isinstance(args, str):
        for tool, _, command in WRAPPED.findall(args):
            if tool:
                yield tool
            else:
                yield from calls('exec_command', {'cmd': command})


def turns(rows, since, until):
    start = end = None
    cumulative = 0
    for row in rows:
        if row.get('isSidechain'):
            continue
        kind = row.get('type')
        data = row.get('payload') or row.get('message') or {}
        if not isinstance(data, dict):
            continue
        tag = data.get('type')
        if kind == 'session_meta' and data.get('parent_thread_id'):
            return
        if kind == 'event_msg' and tag == 'token_count' and data.get('info'):
            cumulative = data['info']['total_token_usage']['total_tokens']
            if start and 'turn' not in usage:
                usage['delta'] = cumulative - baseline
        user = kind == 'user' and not row.get('isMeta') and not row.get('toolUseResult')
        if user:
            content = data.get('content', '')
            if isinstance(content, list):
                content = ''.join(p['text'] for p in content if p.get('type') == 'text')
            if not content or content.startswith('<'):
                continue
        if user or (kind == 'event_msg' and tag == 'task_started'):
            if start and end:
                yield engine, events, sum(usage.values()), (end - start).total_seconds()
            engine = 'claude' if user else 'codex'
            start = instant(row['timestamp']) if row.get('timestamp') else None
            if start and not since <= start < until:
                start = None
            end = None
            baseline = cumulative
            events, usage, seen = [], {}, set()
            turn_id = data.get('turn_id')
            continue
        if not start or (turn_id and data.get('turn_id', turn_id) != turn_id):
            continue
        if kind == 'assistant':
            if data.get('usage') and data.get('id'):
                usage[data['id']] = sum(data['usage'].get(k, 0) for k in (
                    'input_tokens', 'output_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens'))
            for part in data.get('content', []):
                if part['type'] == 'tool_use' and part['id'] not in seen:
                    seen.add(part['id'])
                    events.extend(calls(part['name'], part['input']))
            end = instant(row['timestamp']) if data.get('stop_reason') == 'end_turn' else None
        elif kind == 'response_item' and tag in ('function_call', 'custom_tool_call'):
            name = data.get('name', '')
            args = data.get('input')
            if name == 'exec_command':
                try:
                    args = json.loads(data['arguments'])
                except (KeyError, ValueError, TypeError):
                    continue
            events.extend(calls(name, args))
        elif kind == 'token_usage_record' and data.get('turn_token_usage'):
            usage = {'turn': data['turn_token_usage']['total_tokens']}
        elif kind == 'event_msg' and tag == 'task_complete':
            end = instant(row['timestamp'])
    if start and end:
        yield engine, events, sum(usage.values()), (end - start).total_seconds()


def summary(group):
    result = dict(turns=len(group))
    for key, values in [('tokens', [n for _, n, _ in group if n > 0]),
                        ('seconds', [s for _, _, s in group if s >= 0])]:
        result[key] = dict(n=len(values), total=sum(values) if values else None,
                           median=median(values) if values else None)
    return result


def report(tasks):
    result = {}
    groups = {'claude': [], 'codex': []}
    for engine, *task in tasks:
        groups[engine].append(task)
    for engine, group in groups.items():
        stats = result[engine] = {'all': summary(group)}
        stats['without'] = summary([t for t in group if not set(TOOLS).intersection(t[0])])
        for tool in TOOLS:
            used = [t for t in group if tool in t[0]]
            after = [Counter(e[e.index(tool) + 1:]) for e, _, _ in used]
            stats[tool] = dict(summary(used), calls=sum(e.count(tool) for e, _, _ in used),
                               searches=sum(c['search'] for c in after),
                               raw_reads=sum(c['raw_read'] for c in after),
                               fallback_proxy_turns=sum(bool(c['search'] or c['raw_read']) for c in after))
    return result


def read(paths, since, until, skipped):
    def rows(stream):
        for line in stream:
            try:
                yield json.loads(line)
            except ValueError:
                skipped['invalid_lines'] += 1

    for path in sorted({p.resolve() for p in paths if 'subagents' not in p.parts}):
        if path.stat().st_mtime < since.timestamp():
            continue
        with path.open() as stream:
            yield from turns(rows(stream), since, until)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--since', type=instant, required=True)
    parser.add_argument('--until', type=instant, required=True)
    parser.add_argument('files', nargs='*', type=Path)
    args = parser.parse_args()
    if args.since >= args.until:
        parser.error('--since must precede --until')
    paths = args.files or [p for pattern in ('.claude/projects/*/*.jsonl', '.codex/sessions/**/*.jsonl')
                           for p in Path.home().glob(pattern)]
    skipped = Counter()
    output = report(read(paths, args.since, args.until, skipped))
    print(json.dumps(dict(output, invalid_lines=skipped['invalid_lines']), indent=2))
