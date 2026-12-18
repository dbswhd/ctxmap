"""Extract literal commands in transcript order. Never evaluate recorded code."""
import re
import shlex

# Keep quoted examples and stored function definitions opaque. Only inspect
# literal fields on calls, not variables, spread objects or computed strings.
_JS = re.compile(r'''//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`|\w+|[^\s]''', re.S)
_ESCAPES = {'n': '\n', 't': '\t', 'r': '\r', '\n': ''}


def _literal(token, stored=None):
    if token[:1] not in ('"', "'", '`') or len(token) < 2:
        return None
    if token.startswith('`'):
        if stored:
            token = re.sub(r"""\$\{load\((["'])(.*?)\1\)\}""",
                           lambda m: stored.get(m[2]) or '$UNKNOWN', token)
        token = re.sub(r'\$\{[^{}]*\}', '$UNKNOWN', token)
        if '${' in token:
            return None
    return re.sub(r'\\(.)', lambda m: _ESCAPES.get(m[1], m[1]), token[1:-1], flags=re.S)


def _fields(tokens, start):
    fields = {}
    depth = 0
    for i in range(start, len(tokens) - 2):
        if tokens[i] in ('{', '[', '('):
            depth += 1
        elif tokens[i] in ('}', ']', ')'):
            depth -= 1
            if not depth:
                break
        elif depth == 1 and tokens[i + 1] == ':' and tokens[i + 3:i + 4] in ([','], ['}']):
            fields[_literal(tokens[i]) or tokens[i]] = _literal(tokens[i + 2])
    return fields


def _argument(tokens, i, stored):
    """Resolve only whole literal arguments and known stored strings."""
    if tokens[i:i+3] == ['String', '.', 'raw'] and i+3 < len(tokens):
        raw = tokens[i+3]
        if raw.startswith('`') and '${' not in raw:
            return raw[1:-1], i+4
    if tokens[i:i+2] == ['load', '('] and tokens[i+3:i+4] == [')']:
        return stored.get(_literal(tokens[i+2])), i+4
    return (_literal(tokens[i], stored) if i < len(tokens) else None), i+1


def _wrapped(source, stored):
    tokens = [m[0] for m in _JS.finditer(source) if not m[0].startswith(('//', '/*'))]
    for i, tok in enumerate(tokens):
        if tok == 'store' and tokens[i+1:i+2] == ['('] and tokens[i+3:i+4] == [',']:
            key = _literal(tokens[i+2])
            if key is not None:
                value, end = _argument(tokens, i+4, stored)
                stored[key] = value if tokens[end:end+1] == [')'] else None
        elif tok == 'tools' and tokens[i+1:i+2] == ['.'] and tokens[i+3:i+5] == ['(', '{']:
            name = tokens[i+2]
            if name == 'exec_command' or name.startswith('mcp__ctxmap__'):
                yield from commands(name, _fields(tokens, i+4))
        elif (tok == 'eval' and tokens[i+1:i+4] == ['(', 'load', '(']
              and tokens[i+5:i+8] == [')', ')', '(']):
            cmd, end = _argument(tokens, i+8, stored)
            if cmd and tokens[end:end+1] in ([','], [')']):
                yield from _shell(cmd, '.')


# Strip output destinations before shlex treats the ampersand in 2>&1
# as a command boundary. Quoted and escaped operators are ordinary text.
_QUOTED = r"""'(?:[^']*)'|"(?:\\.|[^"\\])*"|\\."""
_OUTPUT = re.compile(
    rf"""(?:{_QUOTED})|(?P<redirect>(?:(?<!\S)\d+|&)?>>?\|?\s*(?:&[\d-]+|(?:{_QUOTED}|[^\s;&|()<>'"\\])+))"""
)
_HEREDOC = re.compile(r"""<<-?\s*['"]?(\w+)['"]?""")
_SEP = re.compile(r'[;&|()\n]+')
_KINDS = {'rg': 'search', 'grep': 'search', 'cat': 'raw_read', 'sed': 'raw_read',
          'head': 'raw_read', 'tail': 'raw_read', 'cd': 'cd'}


# Only inline a simple shell script written and immediately run in this batch.
_RUN_SCRIPT = re.compile(
    r"""(?m)^[ \t]*cat\s*>[ \t]*(?P<path>[\w$./-]+)[ \t]*<<[ \t]*['"]?(?P<tag>\w+)['"]?[ \t]*\n"""
    r"""(?P<body>[\s\S]*?)^(?P=tag)[ \t]*\n[ \t]*(?:bash|sh|zsh)[ \t]+(?P=path)[ \t]*$"""
)


def _segments(script):
    delimiter = None
    for line in script.replace('\\\n', '').splitlines():
        if delimiter:
            if line.strip() == delimiter:
                delimiter = None
            continue
        here = _HEREDOC.search(line)
        if here:
            delimiter = here[1]
            line = line[:here.start()]
        line = _OUTPUT.sub(lambda m: ' ' if m['redirect'] else m[0], line)
        lexer = shlex.shlex(line, posix=True, punctuation_chars=';&|()')
        lexer.whitespace_split = True
        words = []
        try:
            for token in lexer:
                if _SEP.fullmatch(token):
                    if words:
                        yield words, token
                    words = []
                else:
                    words.append(token)
        except ValueError:
            # Unclosed multi-line strings can contain examples on later lines.
            return
        if words:
            yield words, ''


def _shell(script, cwd):
    yield 'cwd', ['cwd', cwd or '.']
    piped = []
    script = _RUN_SCRIPT.sub(lambda m: m['body'], script)
    for argv, sep in _segments(script):
        while argv and (argv[0] in ('env', 'command', 'then', 'do') or re.match(r'^\w+=', argv[0])):
            argv = argv[1:]
        if not argv:
            piped = []
            continue
        cmd = argv[0].rsplit('/', 1)[-1]
        argv[0] = cmd
        if cmd == 'ctxmap' and argv[1:2] in (['read'], ['focus'], ['inspect']):
            if argv[1] == 'inspect' and len(argv) == 2:
                argv.extend(piped)
            options = argv[2:argv.index('--')] if '--' in argv else argv[2:]
            if not {'--help', '-h'}.intersection(options):
                yield argv[1], argv
        elif cmd in _KINDS:
            yield _KINDS[cmd], argv
        piped = []
        if sep == '|' and cmd == 'cat':
            piped = [word for word in argv[1:] if not word.startswith('-')]
        elif sep == '|' and argv[:2] == ['git', 'diff'] and '--' in argv:
            piped = argv[argv.index('--') + 1:]


def commands(name, args, stored=None):
    """Yield (kind, argv), including cwd resets before independent shells."""
    if name == 'exec' and isinstance(args, str):
        yield from _wrapped(args, {} if stored is None else stored)
        return
    if not isinstance(args, dict):
        return
    suffix = name.split('__')[-1]
    if suffix in ('ctxmap_focus', 'ctxmap_read', 'ctxmap_inspect'):
        kind = suffix[7:]
        value = args.get('target' if kind == 'focus' else 'path')
        yield kind, ['ctxmap', kind] + ([value] if isinstance(value, str) else [])
    elif name in ('Read', 'Glob', 'Grep'):
        keys = ('file_path',) if name == 'Read' else ('pattern', 'path')
        limit = ['-n', str(args['limit'])] if name == 'Read' and isinstance(args.get('limit'), int) else []
        yield ('raw_read' if name == 'Read' else 'search'), [name] + limit + [
            args[key] for key in keys if isinstance(args.get(key), str)]
    elif name in ('Bash', 'exec_command'):
        script = args.get('cmd') or args.get('command')
        if isinstance(script, str):
            yield from _shell(script, args.get('workdir'))
