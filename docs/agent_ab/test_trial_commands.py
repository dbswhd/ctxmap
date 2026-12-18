import unittest

from docs.agent_ab.trial_commands import commands


class CommandsTest(unittest.TestCase):
    def test_literal_loop_targets_without_inflating_calls(self):
        script = """
            for f in a b; do ctxmap read src/$f.py --query key >tmp/$f; done
            for file in a.py src/{b,c}.py; do ctxmap read "$file" >tmp/$(basename "$file"); done
            for x in x y; do ctxmap read "${x}_test.py"; done
            for f in src/{a/{b,c}.py,d.ts}; do ctxmap read "$f"; done
        """
        self.assertEqual([a[2:] for k, a in commands('Bash', dict(command=script)) if k == 'read'],
                         [['src/a.py', 'src/b.py', '--query', 'key'],
                          ['a.py', 'src/b.py', 'src/c.py'], ['x_test.py', 'y_test.py'],
                          ['src/a/b.py', 'src/a/c.py', 'src/d.ts']])

    def test_no_loop_guessing(self):
        from docs.agent_ab.trial_targets import events
        for items, target in [('a.py *.py', '$f'), ('$paths', '$f'), ('a.py', "'$f'"),
                              ('a.py', '$file'), ('a.py', '$f_test.py'), ("'{a,b}.py'", '$f'),
                              ('{a,b}' * 12 + '.py', '$f'), ('{x,y.py', '$f')]:
            script = f'for f in {items}; do ctxmap read {target}; done; ctxmap read $f'
            result = list(events(commands('Bash', dict(command=script)), '/repo', 0))
            self.assertEqual([e.files for e in result], [(), ()], script)

    def test_wrapper_workdir_and_shell_prefix(self):
        import os
        from docs.agent_ab.trial_targets import events
        source = """
            store('dir', '/tmp/work')
            store('r', `async(cmd,n=123)=>tools.exec_command({cmd:'cd ~/repo || exit; '+cmd,n})`)
            eval(load('r'))('ctxmap read a.py')
            tools.exec_command({workdir:load('dir'),cmd:'cat a.py'})
            tools.exec_command({workdir:variable,cmd:'cat a.py'})
            tools.exec_command({cmd:"cd '~/repo'; cat a.py"})
            tools.exec_command({cmd:'cat a.py'})
        """
        self.assertEqual([e.files for e in events(commands('exec', source), '/base', 0)],
                         [(os.path.expanduser('~/repo/a.py'),), ('/tmp/work/a.py',), (),
                          ('/base/~/repo/a.py',), ('/base/a.py',)])

    def test_order_and_shell_boundaries(self):
        source = r"""
            await tools.exec_command({workdir:'/repo',cmd:"cd src && ctxmap read 'a b.py'\nsed -n '1,3p' 'a b.py'"})
            await tools.mcp__ctxmap__ctxmap_focus({root:repo, target:"Foo.bar"})
            await eval(load("run"))(`rg -n "Foo.bar" src | head -3`, 400)
            await tools.exec_command({"cmd": "cat c.py"})
        """
        self.assertEqual(list(commands('exec', source)), [
            ('cwd', ['cwd', '/repo']), ('cd', ['cd', 'src']),
            ('read', ['ctxmap', 'read', 'a b.py']),
            ('raw_read', ['sed', '-n', '1,3p', 'a b.py']),
            ('focus', ['ctxmap', 'focus', 'Foo.bar']),
            ('cwd', ['cwd', '.']), ('search', ['rg', '-n', 'Foo.bar', 'src']),
            ('raw_read', ['head', '-3']), ('cwd', ['cwd', '.']),
            ('raw_read', ['cat', 'c.py'])])

    def test_examples_dynamic_calls_and_comments(self):
        source = """
            // tools.exec_command({cmd:"ctxmap read fake.py"})
            store('r', 'tools.exec_command({cmd:"rg example"})')
            tools.exec_command({cmd: variable})
            tools.exec_command({cmd: 'cat ' + path})
            tools.exec_command({cmd:`echo 'ctxmap read fake.py; rg foo'
                python3 - <<'PY'
ctxmap inspect fake.log
PY
                rg foo # ; cat fake.py`})
        """
        self.assertEqual(list(commands('exec', source)),
                         [('cwd', ['cwd', '.']), ('search', ['rg', 'foo'])])

    def test_redirects_and_interpolation(self):
        source = """
            eval(load('r'))(`ctxmap read ${file} >tmp 2>&1; cat a.py>>"b c" 2> err
            ${load("init")}; ctxmap inspect build.log > out; rg 'x > y' f &>/dev/null`)
        """
        self.assertEqual(list(commands('exec', source)), [
            ('cwd', ['cwd', '.']), ('read', ['ctxmap', 'read', '$UNKNOWN']),
            ('raw_read', ['cat', 'a.py']), ('inspect', ['ctxmap', 'inspect', 'build.log']),
            ('search', ['rg', 'x > y', 'f'])])

    def test_skip_help(self):
        script = 'ctxmap focus --help; ctxmap read -h; ctxmap inspect -- cmd --help'
        self.assertEqual(list(commands('Bash', dict(command=script))), [
            ('cwd', ['cwd', '.']), ('inspect', ['ctxmap', 'inspect', '--', 'cmd', '--help'])])

    def test_piped_input(self):
        script = 'git diff -- a.py | ctxmap inspect; cat build.log | ctxmap inspect; ctxmap inspect'
        self.assertEqual([a for k, a in commands('Bash', dict(command=script)) if k == 'inspect'],
                         [['ctxmap', 'inspect', 'a.py'], ['ctxmap', 'inspect', 'build.log'],
                          ['ctxmap', 'inspect']])

    def test_inspect_exit_code_is_not_a_file(self):
        from docs.agent_ab.trial_targets import events
        script = 'ctxmap inspect --exit-code 1 build.log; ctxmap inspect --exit-code=2; ctxmap inspect --exit-code 7'
        result = list(events(commands('Bash', dict(command=script)), '/repo', 0))
        self.assertEqual([e.files for e in result], [('/repo/build.log',), (), ()])

    def test_direct(self):
        self.assertEqual(list(commands('Read', dict(file_path='a.py'))), [('raw_read', ['Read', 'a.py'])])
        self.assertEqual(list(commands('Grep', dict(pattern='foo', path='a.py'))),
                         [('search', ['Grep', 'foo', 'a.py'])])
        self.assertEqual(list(commands('mcp__ctxmap__ctxmap_read', dict(path='x'))),
                         [('read', ['ctxmap', 'read', 'x'])])
        self.assertEqual(list(commands('ctxmap_focus', {})), [('focus', ['ctxmap', 'focus'])])

    def test_inline_script_and_stored_template(self):
        source = """
            store('test','ctxmap inspect test.log')
            eval(load('s'))(`cd src; ${load('test')}`)
            eval(load('s'))(`cat >$D/check <<'SH'
ctxmap inspect check.log
SH
bash $D/check`)
        """
        self.assertEqual([a[-1] for k, a in commands('exec', source) if k == 'inspect'],
                         ['test.log', 'check.log'])

    def test_raw_read_span(self):
        from docs.agent_ab.trial_targets import events
        cases = [('Bash', dict(command="sed -n '880,1260p' a.py"), 381),
                 ('Bash', dict(command='head -40 a.py'), 40), ('Bash', dict(command='tail -n 5 a.py'), 5),
                 ('Bash', dict(command='cat a.py'), 0), ('Read', dict(file_path='/r/a.py', limit=60), 60),
                 ('Read', dict(file_path='/r/a.py'), 0), ('Bash', dict(command='head a.py'), 10),
                 ('Bash', dict(command='tail -n5 a.py'), 5), ('Bash', dict(command='head --lines=10 a.py'), 10),
                 ('Bash', dict(command="sed '1,3p' a.py"), 0), ('Bash', dict(command='tail -n +40 a.py'), None),
                 ('Bash', dict(command="sed -n -e '1,10p' -e '30,400p' a.py"), 381),
                 ('Bash', dict(command="sed -n '1,5p;9p' a.py"), 6), ('Bash', dict(command="sed -n '/x/p' a.py"), None),
                 ('Bash', dict(command='head -c 99999 a.py'), None), ('Bash', dict(command='head -n 0 a.py'), -1)]
        for name, args, span in cases:
            [event] = [e for e in events(commands(name, args), '/r', 0) if e.kind == 'raw_read']
            self.assertEqual((event.files, event.span), (('/r/a.py',), span), args)
