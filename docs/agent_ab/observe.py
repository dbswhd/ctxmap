"""Offline, aggregate-only audit of main-thread Claude and Codex turns."""
import argparse
import json
import re
import statistics
from collections import Counter, defaultdict
from pathlib import Path
from datetime import datetime, timezone

RELATION = re.compile(r"호출자|호출부|사용처|영향\s*범위|참조하는|관련\s*테스트|"
                      r"\b(callers?|call sites?|downstream|references|impact|related tests?)\b", re.I)
SOURCE = re.compile(r"\.(?:py|js|ts|tsx|swift)\b")
COMMAND = re.compile(r"(?:^|[;&|\n(])\s*(rg|ctxmap\s+(?:map|focus|find))\b")
WRAPPED = re.compile(r"""tools\.mcp__ctxmap__ctxmap_(map|focus|find)\s*\(|"""
                     r"""tools\.exec_command\s*\(\s*\{\s*["']?cmd["']?\s*:\s*([`'"])(.*?)\2""", re.S)


def calls(name, args):
    if name in ('Read', 'Grep'):
        yield name
    elif name.split('__')[-1] in ('ctxmap_focus', 'ctxmap_map', 'ctxmap_find'):
        yield name.split('_')[-1]
    elif name in ('Bash', 'exec_command'):
        for command in COMMAND.findall(args.get('cmd') or args.get('command', '')):
            yield command.split()[-1]
    elif name == 'exec':
        for tool, _, cmd in WRAPPED.findall(args):
            if tool:
                yield tool
            else:
                yield from calls('exec_command', {'cmd': cmd})


def instant(value):
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def turns(rows, since=None, until=None):
    include = True
    engine = 'claude'
    prompt = ''
    events = []
    usage = {}
    seen = set()
    complete = False
    baseline = cumulative = 0
    for row in rows:
        kind = row['type']
        data = row.get('payload', row.get('message', {}))
        tag = data.get('type')
        if kind == 'session_meta':
            if data.get('parent_thread_id'):
                return
            engine = 'codex'
        if row.get('isSidechain'):
            continue
        user = kind == 'user' and not row.get('isMeta') and not row.get('toolUseResult')
        if user or (kind == 'event_msg' and tag == 'task_started'):
            if user:
                content = data.get('content', '')
                if isinstance(content, list):
                    content = ' '.join(x['text'] for x in content if x['type'] == 'text')
                if not content or content.startswith('<'):
                    continue
            if prompt and complete and include:
                yield engine, prompt, events, sum(usage.values()) or None
            if since or until:
                start = instant(row['timestamp']) if row.get('timestamp') else None
                include = start is not None and (not since or since <= start) and (not until or start < until)
            prompt = content if user else ''
            events, usage, complete = [], {}, False
            baseline = cumulative
            continue
        if kind == 'assistant':
            if data.get('usage'):
                usage[data['id']] = sum(data['usage'].get(k, 0) for k in (
                    'input_tokens', 'output_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens'))
            complete = data.get('stop_reason') == 'end_turn'
            for part in data.get('content', []):
                if part['type'] == 'tool_use' and part['id'] not in seen:
                    seen.add(part['id'])
                    events.extend(calls(part['name'], part['input']))
        elif kind == 'response_item':
            if data.get('role') == 'user':
                for part in data.get('content', []):
                    value = part.get('text', '')
                    if not value.startswith(('# AGENTS.md', '<')):
                        prompt += value
            elif tag == 'function_call':
                events.extend(calls(data['name'], json.loads(data['arguments'])))
            elif tag == 'custom_tool_call' and data['name'] == 'exec':
                events.extend(calls('exec', data['input']))
        elif kind == 'token_usage_record':
            usage = {'turn': data['turn_token_usage']['total_tokens']}
        elif kind == 'event_msg' and tag == 'token_count' and data.get('info'):
            cumulative = data['info']['total_token_usage']['total_tokens']
            if prompt and 'turn' not in usage:
                usage['delta'] = cumulative - baseline
        elif kind == 'event_msg' and tag == 'task_complete':
            complete = True
    if prompt and complete and include:
        yield engine, prompt, events, sum(usage.values()) or None


def report(tasks):
    counts = defaultdict(Counter)
    tokens = defaultdict(list)
    for engine, prompt, events, total in tasks:
        group = counts[engine]
        group['complete'] += 1
        if 'ctxmap' in prompt.lower() or not (RELATION.search(prompt) and SOURCE.search(prompt)):
            continue
        group['eligible'] += 1
        used = 'focus' in events
        label = 'focus' if used else 'other'
        group[label] += 1
        if total and total > 0:
            tokens[engine, label].append(total)
        if used:
            after = events[events.index('focus') + 1:]
            for name in ('rg', 'Read', 'Grep'):
                group['after_' + name] += after.count(name)
    for engine, group in counts.items():
        group['focus_rate'] = group['focus'] / group['eligible'] if group['eligible'] else None
        for label in ('focus', 'other'):
            values = tokens[engine, label]
            group[label + '_tokens_n'] = len(values)
            group[label + '_tokens_total'] = sum(values) if values else None
            group[label + '_tokens_median'] = statistics.median(values) if values else None
    return counts


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('files', type=Path, nargs='+')
    parser.add_argument('--since', type=instant, help='inclusive ISO start, default timezone UTC')
    parser.add_argument('--until', type=instant, help='exclusive ISO end, default timezone UTC')
    args = parser.parse_args()
    if args.since and args.until and args.since >= args.until:
        parser.error('--since must precede --until')
    paths = sorted({p.resolve() for p in args.files if 'subagents' not in p.parts})

    def read():
        for path in paths:
            with path.open() as stream:
                yield from turns((json.loads(line) for line in stream if line.strip()), args.since, args.until)

    print(json.dumps(report(read()), indent=2))
