import unittest

from docs.agent_ab.observe import instant, report, turns


class ObserveTest(unittest.TestCase):
    def test_claude(self):
        def reply(name, identifier, stop=None):
            return dict(type='assistant', message=dict(
                id='response', usage=dict(input_tokens=10, output_tokens=2, cache_read_input_tokens=7),
                stop_reason=stop, content=[dict(type='tool_use', name=name, id=identifier, input={})]))

        rows = [dict(type='user', message=dict(content='a.py 호출자')),
                reply('Read', '1'), reply('mcp__ctxmap__ctxmap_focus', '2'),
                dict(type='user', message=dict(content=[dict(type='tool_result')])),
                reply('Read', '3'), reply('Read', '3', 'end_turn')]
        self.assertEqual(list(turns(rows)), [('claude', 'a.py 호출자', ['Read', 'focus', 'Read'], 19)])

    def test_codex(self):
        def event(kind, **data):
            return dict(type='event_msg', payload=dict(type=kind, **data))

        rows = [dict(type='session_meta', payload={}), event('task_started'),
                dict(type='response_item', payload=dict(role='user', content=[dict(text='callers of a.ts')])),
                dict(type='response_item', payload=dict(type='custom_tool_call', name='exec',
                     input='tools.mcp__ctxmap__ctxmap_focus({}); tools.exec_command({cmd:"rg foo; rg bar"})')),
                dict(type='token_usage_record', payload=dict(turn_token_usage=dict(total_tokens=45))),
                dict(type='token_usage_record', payload=dict(turn_token_usage=dict(total_tokens=80))),
                event('token_count', info=dict(total_token_usage=dict(total_tokens=1000)))]
        self.assertEqual(list(turns(rows)), [])
        result = report(turns(rows + [event('task_complete')]))['codex']
        self.assertEqual(result['after_rg'], 2)
        self.assertEqual(result['focus_tokens_total'], 80)

    def test_selection(self):
        result = report(('claude', p, calls, None) for p, calls in [
            ('a.js 관련 테스트', ['rg', 'focus', 'Grep', 'focus', 'Read']),
            ('b.tsx 영향 범위', []), ('a.py ctxmap 호출자', ['focus']), ('a.py', ['focus'])])['claude']
        self.assertEqual(result['focus_rate'], 0.5)
        self.assertEqual(result['after_rg'], 0)
        self.assertEqual(result['after_Read'], 1)
        self.assertEqual(result['after_Grep'], 1)
        self.assertIsNone(result['focus_tokens_median'])

    def test_window(self):
        rows = [dict(type='user', timestamp='2026-12-14T09:00:00+09:00', message=dict(content='a.swift 사용처')),
                dict(type='assistant', message=dict(stop_reason='end_turn'))]
        boundary = instant('2026-12-14')
        self.assertEqual(report(turns(rows, since=boundary))['claude']['eligible'], 1)
        self.assertEqual(list(turns(rows, until=boundary)), [])
