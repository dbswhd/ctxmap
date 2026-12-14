import unittest

from docs.agent_ab.trial import calls, instant, report, turns


def scan(rows):
    return report(turns(rows, instant('2026-12-15'), instant('2026-12-22')))


class TrialTest(unittest.TestCase):
    def test_claude_dedup_and_overlap(self):
        parts = [dict(type='tool_use', id=str(i), name=name, input={})
                 for i, name in enumerate(('Read', 'ctxmap_focus', 'Grep', 'mcp__ctxmap__ctxmap_read', 'Read'))]
        reply = dict(type='assistant', timestamp='2026-12-15T00:00:02Z',
                     message=dict(id='x', content=parts, stop_reason='end_turn',
                                  usage=dict(input_tokens=8, output_tokens=2, cache_read_input_tokens=10)))
        user = dict(type='user', timestamp='2026-12-15', message=dict(content='test'))
        stats = scan([user, reply, reply, user])['claude']
        self.assertEqual(stats['all']['tokens'], dict(n=1, median=20, total=20))
        self.assertEqual(stats['focus']['calls'], 1)
        self.assertEqual(stats['focus']['searches'], 1)
        self.assertEqual(stats['focus']['raw_reads'], 1)
        self.assertEqual(stats['read']['searches'], 0)
        self.assertEqual(stats['read']['fallback_proxy_turns'], 1)

    def test_codex(self):
        def event(tag, ts='2026-12-15', **extra):
            return dict(type='event_msg', timestamp=ts, payload=dict(type=tag, **extra))

        rows = [event('task_started'),
                dict(type='response_item', payload=dict(type='custom_tool_call', name='exec',
                     input='tools.mcp__ctxmap__ctxmap_inspect({});tools.exec_command({cmd:"rg x"})')),
                event('token_count', info=dict(total_token_usage=dict(total_tokens=40))),
                dict(type='token_usage_record', payload=dict(turn_token_usage=dict(total_tokens=35))),
                event('task_complete', '2026-12-15T00:01:00Z'),
                event('task_started', '2026-12-22'), event('task_complete', '2026-12-22')]
        stats = scan(rows)['codex']['inspect']
        self.assertEqual(stats['tokens']['total'], 35)
        self.assertEqual(stats['seconds']['median'], 60)
        self.assertEqual(stats['searches'], 1)
        self.assertEqual(scan(rows)['codex']['all']['turns'], 1)
        self.assertEqual(scan([dict(type='session_meta', payload=dict(parent_thread_id='a')),
                               *rows])['codex']['all']['turns'], 0)

    def test_commands(self):
        self.assertEqual(list(calls('Bash', dict(command='ctxmap read a.py; ctxmap inspect -- rg a'))),
                         ['read', 'inspect'])
        self.assertEqual(list(calls('exec', 'tools.exec_command({cmd: variable})')), [])
