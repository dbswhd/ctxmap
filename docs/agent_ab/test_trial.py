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


class TargetTest(unittest.TestCase):
    def log(self, *inputs):
        rows = [dict(type='session_meta', payload=dict(cwd='/repo')),
                dict(type='event_msg', timestamp='2026-12-15', payload=dict(type='task_started'))]
        rows.extend(dict(type='response_item', payload=dict(
            type='custom_tool_call', name='exec', input=source)) for source in inputs)
        rows.append(dict(type='event_msg', timestamp='2026-12-15', payload=dict(type='task_complete')))
        return scan(rows)['codex']

    def test_same_file_separate_batches(self):
        result = self.log(
            "eval(load('sh'))('cd src && ctxmap read x.py; cat x.py')",
            "eval(load('sh'))('cat x.py; rg x other/x.py')",
        )['read']
        self.assertEqual(result['trackable_turns'], 1)
        self.assertEqual(result['same_target_turns'], 0)
        self.assertEqual(result['fallback_proxy_turns'], 1)

    def test_replay_and_raw_read_overlap(self):
        result = self.log(
            "tools.exec_command({cmd:'ctxmap read --query x ./a.py',workdir:'/repo/src'})",
            "eval(load('s'))(String.raw`ctxmap read src/a.py --lines 1:4`)",
            "eval(load('s'))('sed -n 2p /repo/src/a.py; head -n 1 src/a.py')",
        )['read']
        self.assertEqual(result['calls'], 2)
        for key in ('same_target_turns', 'same_read_turns', 'same_lines_turns', 'same_raw_read_turns'):
            self.assertEqual(result[key], 1)

    def test_symbol_boundaries(self):
        first = "eval(load('s'))('ctxmap focus Alpha --relations')"
        result = self.log(first, "eval(load('s'))('rg AlphaBeta src')")['focus']
        self.assertEqual(result['same_target_turns'], 0)
        result = self.log(first, "eval(load('s'))('rg Alpha src')")['focus']
        self.assertEqual(result['same_search_turns'], 1)
        self.assertEqual(result['relations_turns'], 1)

    def test_stored_command_and_untraceable_inputs(self):
        result = self.log(
            "store('job', 'ctxmap inspect build.log > /tmp/out')",
            "eval(load('sh'))(load('job')); eval(load('sh'))('git diff | ctxmap inspect')",
            "eval(load('sh'))('ctxmap inspect $TMP; cat /tmp/out')",
            "eval(load('sh'))('tail build.log')",
        )['inspect']
        self.assertEqual(result['calls'], 3)
        self.assertEqual(result['trackable_calls'], 1)
        self.assertEqual(result['same_raw_read_turns'], 1)

    def test_loop_in_relocated_wrapper(self):
        result = self.log(
            """store("sh", `async(cmd)=>tools.exec_command({cmd:"cd /original; "+cmd})`)""",
            """store('sh',load('sh').replace('/original','/work'))""",
            """eval(load('sh'))('for f in a b; do ctxmap read src/$f.py; done')""",
            """tools.exec_command({cmd:'cat /original/src/a.py'})""",
            """tools.exec_command({cmd:'cat /work/src/b.py'})""",
        )['read']
        self.assertEqual(result['calls'], 1)
        self.assertEqual(result['same_raw_read_turns'], 1)
        other = self.log(
            """store("sh", `async(cmd)=>tools.exec_command({cmd,workdir:'/other'})`)""",
            """eval(load('sh'))('for f in a b; do ctxmap read src/$f.py; done')""",
            """tools.exec_command({cmd:'cat /repo/src/a.py'})""",
        )['read']
        self.assertEqual(other['same_raw_read_turns'], 0)
