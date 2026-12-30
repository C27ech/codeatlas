"""Bounded expression shapes for comparison, not evidence of equivalence.

Parse the common expression subset rather than rewriting source with regexes.
Allocate slots *after* parsing: Python's conditional puts its test second,
but that test must receive the same slots as in a C-style conditional.
"""
from functools import lru_cache
import re


_ASSIGN = set('= += -= *= /= %= &= |= ^= <<= >>= **= ??='.split())
_LEVEL = {op: level for level, group in enumerate((
    '??', '|| or', '&& and', '|', '^', '&', '== != === !==',
    '< <= > >=', '<< >> >>>', '+ -', '* / % //', '**',
), 2) for op in group.split()}
_PY_LEVEL = _LEVEL | dict.fromkeys(('==', '!=', '<', '<=', '>', '>='), 5) | {'|': 6, '^': 7, '&': 8}
_ALIAS = {'and': '&&', 'or': '||', 'not': '!'}
_ACCESS = {'name', '.', '->', '?.', 'index'}
_UPDATE = {'++', '--'}
_LITERAL = {'True': 'bool', 'False': 'bool', 'true': 'bool', 'false': 'bool',
            'None': 'null', 'null': 'null', 'NULL': 'null'}
_TOKEN = re.compile(r'''\s+|(?P<name>[^\W\d]\w*|\$[\w$]+)
    |(?P<num>(?:0[xX][\da-fA-F](?:_?[\da-fA-F])*|0[bB][01](?:_?[01])*|0[oO][0-7](?:_?[0-7])*
        |(?:\d(?:_?\d)*(?:\.(?:\d(?:_?\d)*)?)?|\.\d(?:_?\d)*)(?:[eE][+-]?\d(?:_?\d)*)?)
        (?:[fFdDmMn]|[uU][lL]{0,2}|[lL]{1,2}[uU]?)?)
    |(?P<str>"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*')
    |===|!==|>>>|<<=|>>=|\*\*=|\?\?=|\?\?|\?\.(?!\d)|->|\+\+|--|\*\*|//|<<|>>|&&|\|\|
    |[+*/%&|^!=<>-]=|[()\[\].,:?+*/%&|^!=<>~-]''', re.X)


class _Parser:
    def __init__(self, text, python):
        self.level = _PY_LEVEL if python else _LEVEL
        self.tokens = []
        pos = 0
        while pos < len(text):
            match = _TOKEN.match(text, pos)
            if not match or len(self.tokens) >= 256:
                raise ValueError
            pos = match.end()
            token = match[0]
            if token == '//' and not python:
                raise ValueError  # possibly a comment
            if not token.isspace():
                self.tokens.append((token, match.lastgroup))
        self.tokens.append(('', None))
        self.i = 0

    @property
    def peek(self):
        return self.tokens[self.i][0]

    def take(self, expected=None):
        token = self.peek
        if not token or (expected is not None and token != expected):
            raise ValueError
        self.i += 1
        return token

    def expr(self, minimum=1):
        kind = self.tokens[self.i][1]
        token = self.take()
        if token == '(':
            node = self.expr()
            self.take(')')
        elif token == 'await':
            node = ('await', self.expr(15))
        elif token == 'new':
            parts = []
            while True:
                if self.tokens[self.i][1] != 'name':
                    raise ValueError
                parts.append(self.take())
                if self.peek != '.':
                    break
                self.take('.')
            if self.peek != '(':
                raise ValueError
            node = ('constructor', '.'.join(parts))
        elif token in ('!', '~', '+', '-', 'not'):
            level = {'not': self.level['=='], '-': self.level['**'], '+': self.level['**']}.get(token, 15)
            node = (_ALIAS.get(token, token), self.expr(level))
        elif kind and token not in ('if', 'else', 'and', 'or', 'new', 'await', 'return', 'lambda'):
            node = (_LITERAL.get(token, kind), token)
        else:
            raise ValueError

        while self.peek:
            op = self.peek
            if op in ('.', '?.', '->'):
                self.take()
                if self.tokens[self.i][1] != 'name':
                    raise ValueError
                node = (op, node, ('field', self.take()))
            elif op == '[':
                self.take()
                node = ('index', node, self.expr())
                self.take(']')
            elif op == '(':
                self.take()
                args = []
                while self.peek != ')':
                    args.append(self.expr())
                    if self.peek != ',':
                        break
                    self.take()
                self.take(')')
                node = _call(node, args)
            elif op in ('?', 'if') and minimum == 1:
                self.take()
                other = self.expr(2 if op == 'if' else 1)
                self.take('else' if op == 'if' else ':')
                test, yes = (other, node) if op == 'if' else (node, other)
                node = ('?:', test, yes, self.expr())
            elif self.level.get(op, 0) >= minimum:
                self.take()
                right = self.expr(self.level[op] + (op not in ('**', '??')))
                node = (_ALIAS.get(op, op), node, right)
            else:
                break
        return node


def _call(fn, args):
    if fn[0] == 'constructor':
        return ('new:' + fn[1], *args)
    if fn[0] == 'name':
        return ('call:' + fn[1], *args)
    if fn[0] in ('.', '?.', '->'):
        return ('call' + fn[0] + fn[2][1], fn[1], *args)
    raise ValueError  # no stable terminal name for an indirect call


@lru_cache(maxsize=512)
def _parse(text, python, assignment=False):
    parser = _Parser(text, python)
    if assignment and parser.peek in _UPDATE:
        node = ('pre' + parser.take(), parser.expr())
    else:
        node = parser.expr()
        if assignment:
            op = parser.take()
            if op in _UPDATE:
                node = ('post' + op, node)
            elif op in _ASSIGN:
                node = (op, node, parser.expr())
            else:
                raise ValueError
    if parser.peek or (assignment and node[1][0] not in _ACCESS):
        raise ValueError
    return node


def _strip_generic_suffixes(text):
    """Remove attached C# generic argument lists from a callable spelling.

    Only a balanced ``<...>`` immediately attached to an identifier and followed
    by member/call punctuation (or end, for constructors) is treated as generic
    syntax.  Comparisons such as ``a < b`` are left untouched.
    """
    if not isinstance(text, str) or "<" not in text:
        return text
    out, i = [], 0
    while i < len(text):
        if (text[i] == "<" and i > 0 and (text[i - 1].isalnum() or text[i - 1] in "_$")):
            depth, j = 1, i + 1
            while j < len(text) and depth:
                if text[j] == "<":
                    depth += 1
                elif text[j] == ">":
                    depth -= 1
                j += 1
            if depth == 0:
                k = j
                while k < len(text) and text[k].isspace():
                    k += 1
                allowed = (k == len(text) or text[k] in ".("
                           or (text[k] == "?" and k + 1 < len(text) and text[k + 1] == "."))
                if allowed:
                    i = j
                    continue
        out.append(text[i])
        i += 1
    return "".join(out)


def _operation(op):
    kind = op['kind']
    python = op.get('language') in ('python', 'gdscript')
    remaining = 4096

    def parse(text, assignment=False):
        nonlocal remaining
        if isinstance(text, (int, float)):
            text = str(text)
        if not isinstance(text, str) or len(text) > remaining:
            raise ValueError
        remaining -= len(text)
        return _parse(text.strip().removesuffix(';') if assignment else text, python, assignment)

    if kind == 'branch':
        control = op.get('control')
        if not control:
            return parse(op['test'])
        if not isinstance(control, dict) or control.get('uncertain_reason'):
            raise ValueError
        head = control['kind']
        if head == 'for' and control.get('condition_absent'):
            return ('for', ('absent',))
        test = parse(op['test'])
        if head in ('while', 'do', 'for', 'foreach', 'for_in'):
            return (head, test)
        if head != 'switch' or len(control['labels']) > 128:
            raise ValueError
        labels = []
        for item in control['labels']:
            if item['kind'] == 'default':
                labels.append(('default',))
            elif item['kind'] == 'case':
                labels.append(('case', parse(item['text'])))
            else:
                raise ValueError
        return ('switch', test, *labels)
    if kind == 'call':
        args = op.get('args', [])
        if not isinstance(args, (tuple, list)) or len(args) > 128:
            raise ValueError
        name = op.get('callee_expr') or op['callee_name']
        if op.get('constructor'):
            name = _strip_generic_suffixes(name) if isinstance(name, str) else name
            if not isinstance(name, str) or not re.fullmatch(r'[\w$]+(?:\.[\w$]+)*', name):
                raise ValueError
            fn = ('constructor', name)
        else:
            fn = parse(_strip_generic_suffixes(name) if isinstance(name, str) else name)
        call = _call(fn, [parse(arg) for arg in args])
        return ('await', call) if op.get('awaited') else call
    if kind == 'read':
        target = parse(op.get('display') or op['source'])
        operator = op.get('operator')
        if target[0] not in _ACCESS or (operator and operator not in _ASSIGN and operator not in _UPDATE):
            raise ValueError
        return (operator, target) if operator else target
    if kind == 'write':
        if op.get('source'):
            return parse(op['source'], True)
        operator = op.get('operator') or '='
        target = parse(op['display'])
        if operator in _ASSIGN and target[0] in _ACCESS:
            return (operator, target, parse(op['new_value']))
    raise ValueError


def skeleton(op: dict) -> tuple[str, dict]:
    """Return (canonical structure, slot -> original spelling), or ('', {}) to skip.

    Local/receiver ($) and member (@) slots preserve repeated names within one
    operation. Typed constants (#) vary independently at each occurrence.
    """
    names, fields, slots = {}, {}, {}
    literal = 0

    def render(node):
        nonlocal literal
        tag = node[0]
        if tag in ('name', 'field'):
            table, prefix = (names, '$') if tag == 'name' else (fields, '@')
            slot = table.setdefault(node[1], prefix + str(len(table)))
            slots[slot] = node[1]
            return slot
        if tag in ('num', 'str', 'bool', 'null'):
            slot = '#' + str(literal)
            literal += 1
            slots[slot] = node[1]
            return tag + slot
        return tag + '(' + ','.join(map(render, node[1:])) + ')'

    try:
        return op['kind'] + ':' + render(_operation(op)), slots
    except (KeyError, TypeError, ValueError, RecursionError):
        return '', {}
