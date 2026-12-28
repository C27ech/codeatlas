"""Pure-standard-library GDScript 4 syntax frontend.

This module never imports or executes the analysed project and never imports
third-party parser packages.  It produces the same ``domain='syntax'``
ProgramModel shape as tree_frontend.py: types/fields, deterministic function
and lambda keys, imports, UTF-8 byte spans, and per-function syntax sites used
by syntax_index/publish_syntax.

Scope is structural indexing only: no runtime dispatch, type inference beyond
explicit annotations/constructor names, or numeric proofs are claimed.
"""
from __future__ import annotations

import hashlib
import re
from bisect import bisect_right
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from ..ir import (Expr, FieldModel, FunctionModel, Param, ProgramModel, Span, Stmt,
                  Target, TypeModel, const, name_ident, unknown_expr)


# ---------------------------------------------------------------------------
# Tokens, byte positions, lexical scanner
# ---------------------------------------------------------------------------

@dataclass
class _Tok:
    kind: str
    text: str
    value: Any
    start_char: int
    end_char: int
    start_byte: int
    end_byte: int
    line: int
    col: int
    end_line: int
    end_col: int
    indent: int


_NUMBER_RE = re.compile(
    r"(?:0[xX][0-9a-fA-F](?:_?[0-9a-fA-F])*"
    r"|0[bB][01](?:_?[01])*"
    r"|0[oO][0-7](?:_?[0-7])*"
    r"|(?:\d(?:_?\d)*(?:\.\d(?:_?\d)*)?|\.\d(?:_?\d)*)(?:[eE][+-]?\d(?:_?\d)*)?)"
)
_NAME_RE = re.compile(r"[^\W\d]\w*", re.UNICODE)

_OPERATORS = tuple(sorted({
    "**=", "<<=", ">>=", "==", "!=", "<=", ">=", "+=", "-=", "*=", "/=",
    "%=", "&=", "|=", "^=", ":=", "->", "&&", "||", "**", "<<", ">>", "..",
    "+", "-", "*", "/", "%", "&", "|", "^", "~", "!", "<", ">", "=", "?", ":",
    ",", ".", ";", "(", ")", "[", "]", "{", "}", "@", "$", "\\",
}, key=len, reverse=True))

_ESCAPE = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", '"': '"', "'": "'",
           "0": "\0", "a": "\a", "b": "\b", "f": "\f", "v": "\v"}


def _decode_string(inner: str, raw: bool) -> str:
    if raw:
        return inner
    out: List[str] = []
    i = 0
    while i < len(inner):
        ch = inner[i]
        if ch != "\\" or i + 1 >= len(inner):
            out.append(ch)
            i += 1
            continue
        nxt = inner[i + 1]
        if nxt in _ESCAPE:
            out.append(_ESCAPE[nxt]); i += 2; continue
        if nxt == "u" and i + 5 < len(inner):
            try:
                out.append(chr(int(inner[i + 2:i + 6], 16))); i += 6; continue
            except ValueError:
                pass
        if nxt == "U" and i + 9 < len(inner):
            try:
                out.append(chr(int(inner[i + 2:i + 10], 16))); i += 10; continue
            except ValueError:
                pass
        if nxt == "x" and i + 3 < len(inner):
            try:
                out.append(chr(int(inner[i + 2:i + 4], 16))); i += 4; continue
            except ValueError:
                pass
        out.append(nxt)
        i += 2
    return "".join(out)


def _string_value(tok: _Tok) -> str:
    txt = tok.text
    raw_prefix = ""
    if len(txt) > 1 and txt[0] in "r&^" and txt[1] in "\"'":
        raw_prefix, txt = txt[0], txt[1:]
    if not txt or txt[0] not in "\"'":
        return txt
    q = txt[0]
    if txt.startswith(q * 3) and txt.endswith(q * 3) and len(txt) >= 6:
        inner = txt[3:-3]
    else:
        inner = txt[1:-1]
    return _decode_string(inner, raw_prefix == "r")


class _Lexer:
    def __init__(self, text: str, path: str):
        self.text = text
        self.path = path
        self.n = len(text)
        self.byte_prefix = [0] * (self.n + 1)
        for i, ch in enumerate(text):
            self.byte_prefix[i + 1] = self.byte_prefix[i] + len(ch.encode("utf8"))
        self.line_starts: List[int] = [0]
        for i, ch in enumerate(text):
            if ch == "\n":
                self.line_starts.append(i + 1)
        self.line_indents: List[int] = []
        for start in self.line_starts:
            end = text.find("\n", start)
            line = text[start:end if end >= 0 else self.n]
            width = 0
            for ch in line:
                if ch == " ":
                    width += 1
                elif ch == "\t":
                    width += 4
                else:
                    break
            self.line_indents.append(width)
        self.tokens: List[_Tok] = []

    def _pos(self, idx: int) -> Tuple[int, int, int, int]:
        """Return (line, col, line_index, indent) for a char index."""
        if idx < 0:
            idx = 0
        if idx > self.n:
            idx = self.n
        li = bisect_right(self.line_starts, idx) - 1
        if li >= len(self.line_starts):
            li = len(self.line_starts) - 1
        start = self.line_starts[li]
        col = self.byte_prefix[idx] - self.byte_prefix[start] + 2  # caller subtracts 1
        return li + 1, col - 1, li, self.line_indents[li]

    def _tok(self, kind: str, start: int, end: int, value: Any = None) -> _Tok:
        line, col, _li, indent = self._pos(start)
        eli = bisect_right(self.line_starts, max(end - 1, start)) - 1
        if eli >= len(self.line_starts):
            eli = len(self.line_starts) - 1
        eline = eli + 1
        ecol = self.byte_prefix[end] - self.byte_prefix[self.line_starts[eli]] + 1
        return _Tok(kind, self.text[start:end], value, start, end,
                    self.byte_prefix[start], self.byte_prefix[end],
                    line, col, eline, ecol, indent)

    def _syntax_error(self, idx: int, message: str):
        line, col, _li, _ind = self._pos(idx)
        raise SyntaxError(f"{self.path}:{line}:{col} GDScript 语法错误：{message}",
                          (self.path, line, col, ""))

    def _scan_string(self, i: int) -> Tuple[int, str]:
        prefix = ""
        if self.text[i] in "r&^" and i + 1 < self.n and self.text[i + 1] in "\"'":
            prefix = self.text[i]
            i += 1
        q = self.text[i]
        triple = self.text.startswith(q * 3, i)
        if triple:
            j = i + 3
            while j < self.n:
                if self.text.startswith(q * 3, j):
                    return j + 3, prefix
                if self.text[j] == "\\" and j + 1 < self.n:
                    j += 2
                else:
                    j += 1
            self._syntax_error(i, "未闭合的多行字符串")
        j = i + 1
        while j < self.n:
            ch = self.text[j]
            if ch == "\\" and j + 1 < self.n:
                j += 2
                continue
            if ch == q:
                return j + 1, prefix
            if ch == "\n":
                self._syntax_error(i, "未闭合的字符串")
            j += 1
        self._syntax_error(i, "未闭合的字符串")

    def scan(self) -> List[_Tok]:
        text, n = self.text, self.n
        i = 0
        brackets: List[Tuple[str, int]] = []
        closing = {")": "(", "]": "[", "}": "{"}
        while i < n:
            ch = text[i]
            if ch in " \t\r":
                i += 1
                continue
            if ch == "\n":
                self.tokens.append(self._tok("NEWLINE", i, i + 1))
                i += 1
                continue
            if ch == "#":
                while i < n and text[i] != "\n":
                    i += 1
                continue
            if ch == "\\" and i + 1 < n and text[i + 1] in "\r\n":
                if text[i + 1] == "\r" and i + 2 < n and text[i + 2] == "\n":
                    i += 3
                else:
                    i += 2
                continue
            # String literal (optionally raw/StringName/NodePath prefixed).
            if ch in "\"'" or (ch in "r&^" and i + 1 < n and text[i + 1] in "\"'"):
                end, prefix = self._scan_string(i)
                rawtxt = text[i:end]
                val = _string_value(self._tok("STRING", i, end, rawtxt))
                self.tokens.append(self._tok("STRING", i, end, val))
                i = end
                continue
            # Identifier.
            m = _NAME_RE.match(text, i)
            if m:
                j = m.end()
                self.tokens.append(self._tok("NAME", i, j, m.group(0)))
                i = j
                continue
            # Number.
            m = _NUMBER_RE.match(text, i)
            if m:
                j = m.end()
                self.tokens.append(self._tok("NUMBER", i, j, m.group(0)))
                i = j
                continue
            # Operator / punctuation.
            op = None
            for cand in _OPERATORS:
                if text.startswith(cand, i):
                    op = cand
                    break
            if op is None:
                op = ch
            end = i + len(op)
            self.tokens.append(self._tok("OP", i, end, op))
            if op in "([{":
                brackets.append((op, i))
            elif op in ")]}":
                if not brackets or brackets[-1][0] != closing[op]:
                    self._syntax_error(i, f"括号不匹配：多余 {op!r}")
                brackets.pop()
            i = end
        if brackets:
            _op, at = brackets[-1]
            self._syntax_error(at, f"括号未闭合：{_op!r}")
        self.tokens.append(self._tok("EOF", n, n, None))
        return self.tokens


# ---------------------------------------------------------------------------
# Internal expression / statement AST nodes
# ---------------------------------------------------------------------------

@dataclass(init=False)
class _N:
    kind: str
    start: int
    end: int  # exclusive token index
    data: Dict[str, Any]

    def __init__(self, kind: str, start: int, end: int,
                 data: Optional[Dict[str, Any]] = None, **kwargs: Any):
        self.kind = kind
        self.start = start
        self.end = end
        self.data = dict(data or {})
        self.data.update(kwargs)


@dataclass
class _ClassInfo:
    owner: str
    simple_name: str
    span: Span
    header_token: int
    body_start: int
    body_end: int
    body_indent: int
    explicit_class_name: Optional[str] = None


@dataclass
class _PendingDef:
    key: str
    owner: str
    params: List[Param]
    return_type: str
    span: Span
    body_start: int
    body_end: int
    inline: bool
    parent: str
    is_lambda: bool
    token_start: int
    token_end: int
    synthetic: Optional[List[Dict[str, Any]]] = None
    capture_from: Optional[str] = None


def _script_class_name(path: str) -> str:
    stem = path.replace("\\", "/").rsplit("/", 1)[-1]
    if stem.lower().endswith(".gd"):
        stem = stem[:-3]
    parts = [p for p in re.split(r"[^0-9A-Za-z]+", stem) if p]
    if not parts:
        return "Script"
    name = "".join(p[:1].upper() + p[1:] for p in parts)
    if name[:1].isdigit():
        name = "_" + name
    return name


def _strip_quotes(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] in "\"'" and s[-1] == s[0]:
        return s[1:-1]
    return s


def _host_segment(value: str) -> str:
    out = []
    for ch in value:
        if ch.isalnum() or ch in "_$":
            out.append(ch)
        else:
            out.append("_")
    seg = "".join(out).strip("_")
    return seg or "item"


# ---------------------------------------------------------------------------
# Expression parser (recursive descent, only the structure needed for sites)
# ---------------------------------------------------------------------------

class _ExprParser:
    ASSIGN_OPS = {"=", "+=", "-=", "*=", "/=", "%=", "**=", "&=", "|=", "^=", "<<=", ">>="}
    BIN_PREC = {
        "or": 1, "||": 1, "and": 2, "&&": 2, "in": 3, "is": 3, "as": 3,
        "==": 4, "!=": 4, "<": 4, "<=": 4, ">": 4, ">=": 4,
        "|": 5, "^": 6, "&": 7, "<<": 8, ">>": 8,
        "+": 9, "-": 9, "*": 10, "/": 10, "%": 10, "**": 11,
    }

    def __init__(self, main: "Parser", idx: int, limit: int, owner: str,
                 caller_key: Optional[str], host_hint: Optional[str] = None):
        self.m = main
        self.toks = main.tokens
        self.text = main.text
        self.i = idx
        self.limit = min(limit, main.eof_idx)
        self.owner = owner
        self.caller_key = caller_key
        self.hosts: List[str] = [host_hint] if host_hint else []
        self.depth = 0

    @property
    def current_host(self) -> Optional[str]:
        return self.hosts[-1] if self.hosts else None

    def _skip_nl(self) -> None:
        while self.i < self.limit and self.toks[self.i].kind == "NEWLINE":
            self.i += 1

    def peek(self, skip_nl: Optional[bool] = None, offset: int = 0):
        if skip_nl is None:
            skip_nl = self.depth > 0
        i = self.i
        if skip_nl:
            while i < self.limit and self.toks[i].kind == "NEWLINE":
                i += 1
        k = i + offset
        if k >= self.limit:
            return None
        return self.toks[k]

    def advance(self, skip_nl: Optional[bool] = None):
        tok = self.peek(skip_nl)
        if tok is None:
            return None
        # advance past newlines skipped by peek
        while self.i < self.limit and self.toks[self.i] is not tok:
            self.i += 1
        self.i += 1
        return tok

    def _node(self, kind: str, start: int, end: int, **data) -> _N:
        if end < start:
            end = start
        return _N(kind, start, end, data)

    def parse_expr(self, host: Optional[str] = None) -> _N:
        if host is not None:
            self.hosts.append(host)
        try:
            return self._parse_assignment()
        finally:
            if host is not None:
                self.hosts.pop()

    def _parse_assignment(self) -> _N:
        left = self._parse_ternary()
        tok = self.peek()
        if tok is not None and tok.text in self.ASSIGN_OPS:
            op = tok.text
            self.advance()
            right = self._parse_assignment()
            return self._node("assign", left.start, right.end, op=op, left=left, right=right)
        return left

    def _parse_ternary(self) -> _N:
        consequent = self._parse_binary(0)
        tok = self.peek()
        if tok is not None and tok.text == "if":
            self.advance()
            condition = self._parse_binary(0)
            etok = self.peek()
            if etok is not None and etok.text == "else":
                self.advance()
                alternative = self._parse_ternary()
                return self._node("ternary", consequent.start, alternative.end,
                                  cond=condition, yes=consequent, no=alternative)
            # malformed ternary: keep the pieces without inventing an alternative
            return self._node("ternary", consequent.start, condition.end,
                              cond=condition, yes=consequent, no=None)
        return consequent

    def _peek_binary_op(self):
        tok = self.peek()
        if tok is None:
            return None, 0
        op = tok.text
        if op == "not" and self.peek(offset=1) is not None and self.peek(offset=1).text == "in":
            return "not in", 2
        if op == "is" and self.peek(offset=1) is not None and self.peek(offset=1).text == "not":
            return "is not", 2
        return op, 1

    def _parse_binary(self, minimum: int) -> _N:
        left = self._parse_unary()
        while True:
            op, count = self._peek_binary_op()
            if op is None:
                break
            prec = self.BIN_PREC.get(op)
            if prec is None or prec < minimum:
                break
            if count == 1:
                self.advance()
            else:
                self.advance()
                self.advance()
            right = self._parse_binary(prec + (0 if op == "**" else 1))
            left = self._node("binary", left.start, right.end, op=op, left=left, right=right)
        return left

    def _parse_unary(self) -> _N:
        tok = self.peek()
        if tok is not None and tok.text in {"not", "-", "+", "~", "await"}:
            op = tok.text
            start = self.i
            self.advance()
            operand = self._parse_unary()
            kind = "await" if op == "await" else "unary"
            return self._node(kind, start, operand.end if operand.end > operand.start else start + 1,
                              op=op, arg=operand)
        return self._parse_postfix()

    def _current_callee_name(self, callee: _N) -> str:
        if callee.kind == "name":
            return str(callee.data.get("name") or "")
        if callee.kind == "member":
            return str(callee.data.get("field") or "")
        return "call"

    def _parse_postfix(self) -> _N:
        node = self._parse_primary()
        while True:
            tok = self.peek()
            if tok is None:
                break
            if tok.text == ".":
                self.advance()
                nt = self.advance()
                if nt is None or nt.kind not in {"NAME", "NUMBER"}:
                    node = self._node("unknown", node.start, self.i, text="member")
                    continue
                field = nt.text
                node = self._node("member", node.start, self.i,
                                  base=node, field=field, field_token=self.i - 1,
                                  literal_key=False)
                continue
            if tok.text == "[":
                self.advance()
                self.depth += 1
                idx_expr = self.parse_expr()
                close_tok = self.peek()
                if close_tok is not None and close_tok.text == "]":
                    self.advance()
                self.depth -= 1
                if idx_expr.kind == "literal" and idx_expr.data.get("lit") == "str":
                    field = str(idx_expr.data.get("value"))
                    node = self._node("member", node.start, self.i,
                                      base=node, field=field, field_token=idx_expr.start,
                                      literal_key=True)
                else:
                    node = self._node("index", node.start, self.i, base=node, index=idx_expr)
                continue
            if tok.text == "(":
                open_i = self.i
                self.advance()
                self.depth += 1
                calc_name = self._current_callee_name(node)
                host_base = (self.current_host + "." + calc_name) if self.current_host else None
                args: List[str] = []
                arg_nodes: List[_N] = []
                arg_index = 0
                while True:
                    self._skip_nl()
                    cur = self.peek()
                    if cur is None or cur.text == ")":
                        break
                    arg_start = self.i
                    child_host = f"{host_base}[{arg_index}]" if host_base else None
                    arg = self.parse_expr(host=child_host)
                    if self.i <= arg_start:
                        self.i = min(arg_start + 1, self.limit)
                    arg_end = max(self.i, arg.start)
                    args.append(self.m._source(arg.start, arg.start if arg.end == arg.start else arg.end).strip())
                    arg_nodes.append(arg)
                    arg_index += 1
                    self._skip_nl()
                    nxt = self.peek()
                    if nxt is not None and nxt.text == ",":
                        self.advance()
                        continue
                    if nxt is not None and nxt.text == ")":
                        break
                    if nxt is None:
                        break
                    # tolerant recovery inside malformed argument lists
                    self.advance()
                close = self.peek()
                if close is not None and close.text == ")":
                    self.advance()
                self.depth -= 1
                node = self._node("call", node.start, self.i,
                                  callee=node, args=args, arg_nodes=arg_nodes)
                continue
            break
        return node

    def _parse_lambda(self) -> _N:
        func_i = self.i
        self.advance()  # func
        # Find the opening parenthesis on the same logical header (newlines allowed).
        j = self.i
        while j < self.limit and self.toks[j].kind == "NEWLINE":
            j += 1
        if j >= self.limit or self.toks[j].text != "(":
            return self._node("unknown", func_i, min(func_i + 1, self.limit), text="lambda")
        close = self.m._match_delim(j, "(", ")")
        if close is None:
            raise self.m._error_at(self.toks[func_i], "匿名函数参数括号未闭合")
        params = self.m._parse_params_tokens(j + 1, close)
        k = close + 1
        ret_type = ""
        colon = None
        arrow_seen = False
        ret_tokens: List[str] = []
        while k < self.limit:
            t = self.toks[k]
            if t.kind == "NEWLINE":
                k += 1
                continue
            if t.text == ":":
                colon = k
                break
            if t.text == "->":
                arrow_seen = True
                k += 1
                continue
            if arrow_seen:
                ret_tokens.append(t.text)
            elif t.text in {",", ")", "]", "}"}:
                break
            k += 1
        if colon is None:
            self.i = min(k, self.limit)
            return self._node("unknown", func_i, self.i, text="lambda")
        if ret_tokens:
            ret_type = self.m._source_from_text_tokens(ret_tokens)
        header_indent = self.toks[func_i].indent
        # Inline or indented block body?
        k2 = colon + 1
        saw_newline = False
        while k2 < self.limit and self.toks[k2].kind == "NEWLINE":
            saw_newline = True
            k2 += 1
        if k2 < self.limit and not saw_newline:
            body_start = colon + 1
            j2 = body_start
            local_depth = 0
            while j2 < self.limit:
                t = self.toks[j2]
                if t.kind == "NEWLINE" and local_depth == 0:
                    break
                if local_depth == 0 and t.text in {",", ")", "]", "}"}:
                    break
                if t.text in "([{":
                    local_depth += 1
                elif t.text in ")]}":
                    local_depth = max(0, local_depth - 1)
                j2 += 1
            body_end = j2
            inline = True
            self.i = j2
            last_idx = self.m._last_code_before(body_end, body_start)
            end_idx = (last_idx + 1) if last_idx is not None else min(colon + 1, self.limit)
        else:
            inline = False
            if k2 >= self.limit or self.toks[k2].indent <= header_indent:
                body_start = body_end = k2
                self.i = k2
                last_idx = colon
                end_idx = colon + 1
            else:
                body_start = k2
                body_end = self.m._find_block_end(body_start, header_indent, self.limit)
                self.i = body_end
                last_idx = self.m._last_code_before(body_end, body_start)
                end_idx = (last_idx + 1) if last_idx is not None else colon + 1
        key = self.m._register_lambda(func_i, end_idx, params, ret_type, body_start, body_end,
                                      inline, self.caller_key, self.owner, self.current_host)
        return self._node("lambda", func_i, max(end_idx, func_i + 1), key=key, params=params)

    def _parse_primary(self) -> _N:
        tok = self.peek()
        if tok is None:
            return self._node("unknown", self.i, self.i, text="")
        start = self.i
        if tok.kind == "NUMBER":
            self.advance()
            return self._node("literal", start, self.i, lit="num", value=tok.text)
        if tok.kind == "STRING":
            self.advance()
            return self._node("literal", start, self.i, lit="str", value=tok.value)
        if tok.kind == "NAME":
            text = tok.text
            if text == "func":
                return self._parse_lambda()
            self.advance()
            if text == "true":
                return self._node("literal", start, self.i, lit="bool", value=True)
            if text == "false":
                return self._node("literal", start, self.i, lit="bool", value=False)
            if text == "null":
                return self._node("literal", start, self.i, lit="null", value=None)
            return self._node("name", start, self.i, name=text)
        if tok.text in {"$", "%"}:
            j = start + 1
            parts = [tok.text]
            if j < self.limit and self.toks[j].kind in {"NAME", "STRING", "NUMBER"}:
                parts.append(self.toks[j].text)
                j += 1
            while j + 1 < self.limit and self.toks[j].text == "/" and self.toks[j + 1].kind in {"NAME", "NUMBER", "STRING"}:
                parts.extend(["/", self.toks[j + 1].text])
                j += 2
            self.i = j
            return self._node("path", start, j, text="".join(parts))
        if tok.text == "(":
            self.advance()
            self.depth += 1
            inner = self.parse_expr()
            close = self.peek()
            if close is not None and close.text == ")":
                self.advance()
            self.depth -= 1
            return self._node("paren", start, self.i, inner=inner)
        if tok.text == "[":
            self.advance()
            self.depth += 1
            elems: List[_N] = []
            idx = 0
            while True:
                self._skip_nl()
                cur = self.peek()
                if cur is None or cur.text == "]":
                    break
                child_host = f"{self.current_host}[{idx}]" if self.current_host else None
                before = self.i
                elem = self.parse_expr(host=child_host)
                elems.append(elem)
                idx += 1
                if self.i == before:
                    self.i = min(self.i + 1, self.limit)
                self._skip_nl()
                nxt = self.peek()
                if nxt is not None and nxt.text == ",":
                    self.advance()
                    continue
                if nxt is not None and nxt.text == "]":
                    break
                if nxt is None:
                    break
                self.advance()
            close = self.peek()
            if close is not None and close.text == "]":
                self.advance()
            self.depth -= 1
            return self._node("array", start, self.i, elements=elems)
        if tok.text == "{":
            self.advance()
            self.depth += 1
            entries: List[Tuple[Optional[str], str, _N]] = []
            dict_id_seg: Optional[str] = None
            while True:
                self._skip_nl()
                cur = self.peek()
                if cur is None or cur.text == "}":
                    break
                before = self.i
                key_text: Optional[str] = None
                if cur.kind == "STRING":
                    self.advance()
                    key_text = str(cur.value)
                elif cur.kind in {"NAME", "NUMBER"}:
                    self.advance()
                    key_text = cur.text
                else:
                    # non-literal computed dictionary key: parse/skip expression
                    self.parse_expr()
                    key_text = None
                separator = self.peek()
                if separator is not None and separator.text in (":", "="):
                    self.advance()
                base_host = self.current_host
                if dict_id_seg and not (base_host and (base_host == dict_id_seg or base_host.endswith("." + dict_id_seg))):
                    base_host = f"{base_host}.{dict_id_seg}" if base_host else dict_id_seg
                seg = _host_segment(key_text or f"key{len(entries)}")
                value_host = f"{base_host}.{seg}" if base_host else seg
                value = self.parse_expr(host=value_host)
                if (
                    dict_id_seg is None
                    and key_text in ("id", "key", "code")
                    and value.kind == "literal"
                    and value.data.get("lit") in ("str", "num")
                    and str(value.data.get("value") or "").strip()
                ):
                    dict_id_seg = _host_segment(str(value.data.get("value")).strip())
                entries.append((key_text, self.m._source(value.start, value.end).strip(), value))
                if self.i == before:
                    self.i = min(self.i + 1, self.limit)
                self._skip_nl()
                nxt = self.peek()
                if nxt is not None and nxt.text == ",":
                    self.advance()
                    continue
                if nxt is not None and nxt.text == "}":
                    break
                if nxt is None:
                    break
                self.advance()
            close = self.peek()
            if close is not None and close.text == "}":
                self.advance()
            self.depth -= 1
            return self._node("dict", start, self.i, entries=entries)
        # Tolerant fallback for unsupported syntax: consume one token, never crash.
        self.advance(skip_nl=False)
        return self._node("unknown", start, max(self.i, start + 1), text=tok.text)


# ---------------------------------------------------------------------------
# File structure parser
# ---------------------------------------------------------------------------

class Parser:
    def __init__(self, text: str, path: str, language: str = "gdscript", *, index_only: bool = False):
        self.text = text
        self.path = path
        self.language = language
        self.index_only = bool(index_only)
        self.tokens = _Lexer(text, path).scan()
        self.eof_idx = len(self.tokens) - 1
        data = text.encode("utf8")
        self.program = ProgramModel(path, language, "syntax",
                                    source_hash=hashlib.sha256(data).hexdigest())
        self.p = self.program
        self.extra = self.p.extra
        self.extra["syntax"] = {}
        self.extra["deferred_bare_members"] = []
        self.class_fields: Dict[str, Dict[str, FieldModel]] = {}
        self.inherits: Dict[str, Optional[str]] = {}
        self.pending: List[_PendingDef] = []
        self.pending_index = 0
        self.explicit_class_name: Optional[str] = None
        self.script_class: Optional[str] = None
        self.top_base: Optional[str] = None
        self.imports_seen: Set[Tuple[str, str]] = set()
        self.field_initializers: List[Dict[str, Any]] = []

    # ----- token / span helpers -----
    def _error_at(self, tok: _Tok, message: str):
        raise SyntaxError(f"{self.path}:{tok.line}:{tok.col} GDScript 语法错误：{message}",
                          (self.path, tok.line, tok.col, ""))

    def _span_tokens(self, start: int, end: int) -> Span:
        n = len(self.tokens)
        if start < 0:
            start = 0
        if start >= n:
            start = n - 1
        if end <= start:
            end = min(start + 1, n)
        if end > n:
            end = n
        s = self.tokens[start]
        e = self.tokens[end - 1]
        return Span(s.line, s.col, e.end_line, e.end_col, s.start_byte, e.end_byte)

    def _source(self, start: int, end: int) -> str:
        if end <= start or start < 0 or end > len(self.tokens):
            return ""
        return self.text[self.tokens[start].start_char:self.tokens[end - 1].end_char]

    def _source_from_text_tokens(self, parts: Sequence[str]) -> str:
        return " ".join(p for p in parts if p).strip()

    def _last_code_before(self, end: int, start: int) -> Optional[int]:
        i = min(end, len(self.tokens)) - 1
        while i >= max(0, start):
            if self.tokens[i].kind != "NEWLINE" and self.tokens[i].kind != "EOF":
                return i
            i -= 1
        return None

    def _match_delim(self, open_idx: int, open_ch: str, close_ch: str) -> Optional[int]:
        depth = 0
        for j in range(open_idx, min(len(self.tokens), self.eof_idx + 1)):
            t = self.tokens[j]
            if t.text == open_ch:
                depth += 1
            elif t.text == close_ch:
                depth -= 1
                if depth == 0:
                    return j
        return None

    def _line_next(self, i: int, end: int) -> int:
        j = i
        while j < end and self.tokens[j].kind != "NEWLINE":
            j += 1
        return min(j + 1, end) if j < end else end

    def _skip_newlines(self, i: int, end: int) -> int:
        while i < end and self.tokens[i].kind == "NEWLINE":
            i += 1
        return i

    def _find_block_end(self, body_start: int, header_indent: int, limit: int) -> int:
        i = body_start
        depth = 0
        while i < limit:
            t = self.tokens[i]
            if t.kind == "NEWLINE":
                j = i + 1
                while j < limit and self.tokens[j].kind == "NEWLINE":
                    j += 1
                if j >= limit:
                    return limit
                if depth == 0 and self.tokens[j].indent <= header_indent:
                    return j
                i += 1
                continue
            if t.text in "([{":
                depth += 1
            elif t.text in ")]}":
                if depth > 0:
                    depth -= 1
                elif t.indent <= header_indent:
                    return i
            i += 1
        return limit

    def _suite_after_colon(self, colon_idx: int, header_indent: int, limit: int):
        """Return (inline, body_start, body_end, next_idx, last_code_idx)."""
        nxt = colon_idx + 1
        if nxt < limit and self.tokens[nxt].kind != "NEWLINE":
            j = nxt
            depth = 0
            while j < limit:
                t = self.tokens[j]
                if t.kind == "NEWLINE" and depth == 0:
                    break
                if t.text in "([{":
                    depth += 1
                elif t.text in ")]}":
                    if depth > 0:
                        depth -= 1
                j += 1
            last = self._last_code_before(j, nxt)
            return True, nxt, j, j, last
        bs = self._skip_newlines(colon_idx + 1, limit)
        if bs >= limit or self.tokens[bs].indent <= header_indent:
            return False, bs, bs, bs, None
        be = self._find_block_end(bs, header_indent, limit)
        last = self._last_code_before(be, bs)
        return False, bs, be, be, last

    def _skip_annotations(self, i: int, end: int) -> int:
        while i < end and self.tokens[i].text == "@":
            j = i + 1
            if j < end and self.tokens[j].kind == "NAME":
                j += 1
            if j < end and self.tokens[j].text == "(":
                close = self._match_delim(j, "(", ")")
                if close is not None:
                    j = close + 1
            i = j
            # annotations can be stacked before a declaration or standalone
            if i < end and self.tokens[i].text == "@":
                continue
        return i

    def _logical_line_end(self, i: int, end: int) -> int:
        j = i
        depth = 0
        while j < end:
            t = self.tokens[j]
            if t.kind == "NEWLINE" and depth == 0:
                return j
            if t.text in "([{":
                depth += 1
            elif t.text in ")]}":
                depth = max(0, depth - 1)
            j += 1
        return end

    # ----- function / lambda metadata registration -----
    def _unique_key(self, base: str, tok: _Tok) -> str:
        if base not in self.p.functions:
            return base
        key = f"{base}@L{tok.line}:C{tok.col}"
        n = 2
        while key in self.p.functions:
            key = f"{base}@L{tok.line}:C{tok.col}:{n}"
            n += 1
        return key

    def _add_function(self, key_base: str, owner: str, params: List[Param],
                      return_type: str, span: Span, *, info_name: str,
                      parent: str, is_lambda: bool, body_start: int, body_end: int,
                      inline: bool, token_start: int, token_end: int,
                      synthetic: Optional[List[Dict[str, Any]]] = None,
                      capture_from: Optional[str] = None) -> str:
        key = self._unique_key(key_base, self.tokens[token_start])
        ret_kind = "void" if return_type == "void" else "unknown"
        fn = FunctionModel(key, params, ret_kind, return_type, [], span,
                           "syntax", self.language, class_name=owner or None)
        self.p.functions[key] = fn
        self.extra["syntax"][key] = {
            "name": info_name, "parent": parent if (is_lambda and parent) else "",
            "namespace": "", "locals": {p.name: p.type_name for p in params},
            "sites": [], "lambda": bool(is_lambda),
        }
        if is_lambda:
            self.extra["syntax"][key]["host"] = info_name
        self.pending.append(_PendingDef(
            key=key, owner=owner, params=params, return_type=return_type, span=span,
            body_start=body_start, body_end=body_end, inline=inline,
            parent=parent or "", is_lambda=is_lambda, token_start=token_start,
            token_end=token_end, synthetic=synthetic, capture_from=capture_from,
        ))
        return key

    def _register_lambda(self, func_i: int, end_idx: int, params: List[Param],
                         return_type: str, body_start: int, body_end: int,
                         inline: bool, caller_key: Optional[str], owner: str,
                         host_hint: Optional[str]) -> str:
        tok = self.tokens[func_i]
        host = host_hint or f"lambda@L{tok.line}:C{tok.col}"
        if caller_key:
            base = caller_key + "." + host
        else:
            base = host
        span = self._span_tokens(func_i, max(end_idx, func_i + 1))
        key = self._add_function(base, owner, params, return_type, span,
                                 info_name=base, parent=caller_key or "",
                                 is_lambda=True, body_start=body_start,
                                 body_end=body_end, inline=inline,
                                 token_start=func_i, token_end=max(end_idx, func_i + 1),
                                 capture_from=caller_key or None)
        return key

    def _parse_params_tokens(self, start: int, end: int) -> List[Param]:
        params: List[Param] = []
        idx = 0
        segs: List[Tuple[int, int]] = []
        seg_start = start
        depth = 0
        i = start
        while i < end:
            t = self.tokens[i]
            if t.text in "([{":
                depth += 1
            elif t.text in ")]}":
                depth = max(0, depth - 1)
            elif t.text == "," and depth == 0:
                segs.append((seg_start, i))
                seg_start = i + 1
            i += 1
        if seg_start < end:
            segs.append((seg_start, end))
        for seg_start, seg_end in segs:
            j = seg_start
            while j < seg_end and self.tokens[j].text in ("*", "**", "..."):
                j += 1
            if j >= seg_end:
                continue
            name_tok = None
            k = j
            while k < seg_end:
                t = self.tokens[k]
                if t.text == ":" or t.text == "=":
                    break
                if t.kind == "NAME" and name_tok is None and t.text not in {"var"}:
                    name_tok = t
                k += 1
            if name_tok is None:
                continue
            # optional : type
            typ = ""
            k = j
            while k < seg_end:
                t = self.tokens[k]
                if t.kind == "NAME" and t is name_tok:
                    k += 1
                    break
                if t.text == ":":
                    break
                k += 1
            if k < seg_end and self.tokens[k].text == ":":
                ts = k + 1
                te = ts
                depth = 0
                while te < seg_end:
                    t = self.tokens[te]
                    if t.text in "([{":
                        depth += 1
                    elif t.text in ")]}":
                        depth = max(0, depth - 1)
                    elif t.text == "=" and depth == 0:
                        break
                    te += 1
                if te > ts:
                    typ = self._source(ts, te).strip()
            idx = len(params)
            params.append(Param(name_tok.text, "unknown", typ, typ, idx))
        return params

    # ----- header scanning -----
    def _is_line_start(self, i: int) -> bool:
        if i <= 0:
            return True
        j = i - 1
        while j >= 0 and self.tokens[j].kind == "NEWLINE":
            return True
        return self.tokens[j].line != self.tokens[i].line

    def _scan_script_headers(self) -> None:
        i = 0
        end = self.eof_idx
        while i < end:
            t = self.tokens[i]
            if t.indent == 0 and self._is_line_start(i) and t.kind == "NAME":
                if t.text == "class_name":
                    j = i + 1
                    if j < end and self.tokens[j].kind == "NAME":
                        self.explicit_class_name = self.tokens[j].text
                        j += 1
                    # optional inline extends
                    if j < end and self.tokens[j].text == "extends":
                        raw, _ = self._parse_base_after(j + 1, end)
                        self.top_base = raw
                    i = self._logical_line_end(i, end) + 1
                    continue
                if t.text == "extends":
                    raw, _ = self._parse_base_after(i + 1, end)
                    self.top_base = raw
                    i = self._logical_line_end(i, end) + 1
                    continue
            i += 1

    def _parse_base_after(self, idx: int, end: int) -> Tuple[Optional[str], int]:
        if idx >= end:
            return None, idx
        line_end = self._logical_line_end(idx, end)
        if line_end <= idx:
            return None, idx
        raw = self._source(idx, line_end).strip()
        raw = _strip_quotes(raw)
        return raw or None, line_end

    # ----- class / member parsing -----
    def _ensure_type(self, owner: str, span: Span) -> None:
        if owner not in self.p.types:
            self.p.types[owner] = TypeModel(owner, [], span, self.language)
            self.class_fields.setdefault(owner, {})

    def parse(self) -> ProgramModel:
        self._scan_script_headers()
        self.script_class = self.explicit_class_name or _script_class_name(self.path)
        self._ensure_type(self.script_class, self._span_tokens(0, max(1, self.eof_idx)))
        self.inherits[self.script_class] = self.top_base
        self._parse_class_members(self.script_class, 0, self.eof_idx, 0, 0)
        # Recalculate primary type span over the complete source (empty files keep default).
        last = self._last_code_before(self.eof_idx, 0)
        first = self._skip_newlines(0, self.eof_idx)
        if first < self.eof_idx:
            self.p.types[self.script_class].span = self._span_tokens(first, (last + 1) if last is not None else first + 1)
        self._finalize_metadata()
        self._process_pending()
        # Ensure the syntax-metadata key invariant required by syntax_cache._pack/_unpack.
        if set(self.extra["syntax"]) != set(self.p.functions):
            for key in self.p.functions:
                self.extra["syntax"].setdefault(key, {
                    "name": key, "parent": "", "namespace": "", "locals": {}, "sites": []})
        self._finalize_metadata()
        return self.p

    def _outer_span_end(self, ind: int) -> int:
        return ind

    def _parse_class_members(self, owner: str, start: int, end: int, body_indent: int,
                             owner_token: int) -> int:
        i = start
        while i < end:
            i = self._skip_newlines(i, end)
            if i >= end:
                break
            tok = self.tokens[i]
            if tok.indent < body_indent:
                break
            if tok.indent > body_indent:
                # Continuation/lambda-body token belonging to a preceding member.
                i += 1
                continue
            member_start = i
            if tok.text == "@":
                i = self._skip_annotations(i, end)
                if i >= end:
                    break
                if self.tokens[i].kind == "NEWLINE":
                    i += 1
                    continue
                if self.tokens[i].indent != body_indent:
                    i = self._line_next(i, end)
                    continue
                tok = self.tokens[i]
            if tok.kind == "NAME" and tok.text == "class_name":
                i = self._line_next(i, end)
                continue
            if tok.kind == "NAME" and tok.text == "extends":
                raw, _ = self._parse_base_after(i + 1, end)
                if raw and not self.inherits.get(owner):
                    self.inherits[owner] = raw
                i = self._line_next(i, end)
                continue
            if tok.text == "static":
                if i + 1 < end and self.tokens[i + 1].text in ("func", "var", "const"):
                    i += 1
                    tok = self.tokens[i]
                else:
                    i = self._line_next(i, end)
                    continue
            if tok.text == "func":
                i = self._parse_function_decl(i, end, owner, body_indent, member_start)
                continue
            if tok.text in ("var", "const"):
                i = self._parse_field_decl(i, end, owner, body_indent, member_start,
                                           is_const=tok.text == "const")
                continue
            if tok.text == "signal":
                i = self._parse_signal_decl(i, end, owner, member_start)
                continue
            if tok.text == "class":
                i = self._parse_inner_class(i, end, owner, body_indent)
                continue
            if tok.text == "enum":
                i = self._skip_enum(i, end)
                continue
            if tok.text in ("pass", "break", "continue"):
                i = self._line_next(i, end)
                continue
            # Unknown class-level line: skip it (or balanced block) without failing the file.
            i = self._line_next(member_start, end)
        return i

    def _parse_inner_class(self, cls_idx: int, end: int, owner: str, body_indent: int) -> int:
        header_indent = self.tokens[cls_idx].indent
        j = cls_idx + 1
        if j >= end or self.tokens[j].kind != "NAME":
            return self._line_next(cls_idx, end)
        simple = self.tokens[j].text
        j += 1
        base: Optional[str] = None
        colon = None
        depth = 0
        while j < end:
            t = self.tokens[j]
            if t.kind == "NEWLINE":
                j += 1
                continue
            if t.text == "extends" and depth == 0:
                k = j + 1
                while k < end and self.tokens[k].text != ":" and self.tokens[k].kind != "NEWLINE":
                    k += 1
                if k > j + 1:
                    base = _strip_quotes(self._source(j + 1, k).strip())
                j = k
                continue
            if t.text == ":" and depth == 0:
                colon = j
                break
            if t.text in "([{":
                depth += 1
            elif t.text in ")]}":
                depth = max(0, depth - 1)
            j += 1
        if colon is None:
            return self._line_next(cls_idx, end)
        qualified = owner + "." + simple
        # Determine the inner body range using the class header indentation.
        inline, bs, be, next_i, last = self._suite_after_colon(colon, header_indent, end)
        body_span_end = (last + 1) if last is not None else colon + 1
        self._ensure_type(qualified, self._span_tokens(cls_idx, body_span_end))
        self.inherits[qualified] = base
        if inline:
            # Rare inline inner class: treat tokens as empty/ignored; do not crash.
            return next_i
        if bs < be:
            body_indent_inner = self.tokens[bs].indent
            k = bs
            # Internal Godot style: first indented line can be `extends Base`.
            k2 = self._skip_newlines(k, be)
            if k2 < be and self.tokens[k2].text == "extends" and self.tokens[k2].indent == body_indent_inner:
                raw, _ = self._parse_base_after(k2 + 1, be)
                if raw and not self.inherits.get(qualified):
                    self.inherits[qualified] = raw
                k = self._line_next(k2, be)
            self._parse_class_members(qualified, k, be, body_indent_inner, cls_idx)
            self.p.types[qualified].span = self._span_tokens(cls_idx, body_span_end)
        return be

    def _parse_function_decl(self, func_idx: int, end: int, owner: str,
                             body_indent: int, member_start: int) -> int:
        j = func_idx + 1
        if j >= end or self.tokens[j].kind != "NAME":
            self._error_at(self.tokens[func_idx], "func 缺少函数名")
        name = self.tokens[j].text
        j += 1
        if j >= end or self.tokens[j].text != "(":
            self._error_at(self.tokens[min(j, end - 1)], f"函数 {name} 缺少参数列表")
        close = self._match_delim(j, "(", ")")
        if close is None:
            self._error_at(self.tokens[func_idx], f"函数 {name} 参数括号未闭合")
        params = self._parse_params_tokens(j + 1, close)
        k = close + 1
        ret_type = ""
        colon = None
        saw_arrow = False
        ret_parts: List[str] = []
        while k < end:
            t = self.tokens[k]
            if t.kind == "NEWLINE":
                k += 1
                continue
            if t.text == ":" and not saw_arrow:
                colon = k
                break
            if t.text == ":" and saw_arrow:
                colon = k
                break
            if t.text == "->":
                saw_arrow = True
                k += 1
                continue
            if saw_arrow:
                ret_parts.append(t.text)
            elif t.text in ("pass", "func", "var", "const", "class", "signal"):
                break
            k += 1
        if colon is None:
            self._error_at(self.tokens[func_idx], f"函数 {name} 缺少冒号块")
        if saw_arrow and ret_parts:
            ret_type = self._source(close + 1, colon).strip()
            if ret_type.startswith("->"):
                ret_type = ret_type[2:].strip()
        inline, bs, be, next_i, last = self._suite_after_colon(colon, self.tokens[func_idx].indent, end)
        if inline:
            # inline named function bodies are uncommon but legal in this parser
            pass
        body_span_end = (last + 1) if last is not None else colon + 1
        span = self._span_tokens(member_start, body_span_end)
        key_base = owner + "." + name
        self._add_function(
            key_base, owner, params, ret_type, span, info_name=name, parent="",
            is_lambda=False, body_start=bs, body_end=be, inline=inline,
            token_start=member_start, token_end=body_span_end,
        )
        return next_i

    def _parse_field_decl(self, keyword_idx: int, end: int, owner: str,
                          body_indent: int, member_start: int, *, is_const: bool) -> int:
        keyword = self.tokens[keyword_idx].text
        header_indent = self.tokens[keyword_idx].indent
        idx = keyword_idx + 1
        is_class_level = True
        while idx < end:
            while idx < end and self.tokens[idx].kind == "NEWLINE":
                idx += 1
            if idx >= end:
                break
            name_tok = self.tokens[idx]
            if name_tok.kind != "NAME":
                return self._line_next(keyword_idx, end)
            name = name_tok.text
            idx += 1
            type_text = ""
            property_marker = False
            init_ast: Optional[_N] = None
            if idx < end and self.tokens[idx].text == ":":
                nxt = idx + 1
                if nxt >= end or self.tokens[nxt].kind == "NEWLINE":
                    property_marker = True
                    idx += 1
                else:
                    j = idx + 1
                    depth = 0
                    while j < end:
                        t = self.tokens[j]
                        if depth == 0 and (t.text in ("=", ":=", ",") or t.text == ":" or t.kind == "NEWLINE"):
                            break
                        if t.kind == "NEWLINE":
                            j += 1
                            continue
                        if t.text in "([{":
                            depth += 1
                        elif t.text in ")]}":
                            depth = max(0, depth - 1)
                        j += 1
                    if j > idx + 1:
                        type_text = self._source(idx + 1, j).strip()
                    idx = j
                    if idx < end and self.tokens[idx].text == ":":
                        property_marker = True
                        idx += 1
            if idx < end and self.tokens[idx].text in ("=", ":="):
                idx += 1
                ep = _ExprParser(self, idx, end, owner, None, host_hint=name)
                init_ast = ep.parse_expr()
                idx = ep.i
                if not type_text and init_ast is not None:
                    inferred = self._infer_expr_type(init_ast)
                    if inferred:
                        type_text = inferred
                if idx < end and self.tokens[idx].text == ":":
                    property_marker = True
                    idx += 1
            elif idx < end and self.tokens[idx].text == ":":
                property_marker = True
                idx += 1
            # Record class-level field (deduplicated by owner+name).
            self._ensure_type(owner, self._span_tokens(member_start, min(member_start + 1, end)))
            fields = self.class_fields.setdefault(owner, {})
            if name not in fields:
                fm = FieldModel(name, type_text, "unknown", name_tok_span(name_tok))
                fields[name] = fm
                self.p.types[owner].fields.append(fm)
            if init_ast is not None and is_class_level:
                self.field_initializers.append({"owner": owner, "name": name,
                                                "ast": init_ast, "token": keyword_idx,
                                                "is_const": is_const})
                self._record_import(name, init_ast, keyword_idx)
            if property_marker:
                idx = self._parse_property_accessors(idx, end, header_indent, owner, name,
                                                     type_text, name_tok, member_start)
                break
            if idx < end and self.tokens[idx].text == ",":
                idx += 1
                continue
            break
        # If an unexpected trailing token remains on the same class line, skip it.
        if idx < end and self.tokens[idx].kind != "NEWLINE":
            # A block-bodied lambda initializer returns at the next outer token;
            # if that token is already on a new line it begins the next member.
            if (self.tokens[idx].indent == header_indent
                    and idx > 0 and self.tokens[idx - 1].line == self.tokens[idx].line):
                idx = self._line_next(idx, end)
        return idx

    def _parse_signal_decl(self, sig_idx: int, end: int, owner: str, member_start: int) -> int:
        j = sig_idx + 1
        names: List[_Tok] = []
        while j < end:
            t = self.tokens[j]
            if t.kind == "NAME":
                names.append(t)
                j += 1
                if j < end and self.tokens[j].text == "(":
                    close = self._match_delim(j, "(", ")")
                    if close is None:
                        break
                    j = close + 1
                if j < end and self.tokens[j].text == ",":
                    j += 1
                    continue
                break
            break
        self._ensure_type(owner, self._span_tokens(sig_idx, max(sig_idx + 1, j)))
        fields = self.class_fields.setdefault(owner, {})
        for tok in names:
            if tok.text not in fields:
                fm = FieldModel(tok.text, "signal", "unknown", name_tok_span(tok))
                fields[tok.text] = fm
                self.p.types[owner].fields.append(fm)
        return self._line_next(sig_idx, end)

    def _skip_enum(self, enum_idx: int, end: int) -> int:
        j = enum_idx + 1
        if j < end and self.tokens[j].kind == "NAME":
            j += 1
        if j < end and self.tokens[j].text == "{":
            close = self._match_delim(j, "{", "}")
            if close is not None:
                return close + 1
        return self._line_next(enum_idx, end)

    def _parse_property_accessors(self, idx: int, end: int, prop_indent: int, owner: str,
                                  prop: str, prop_type: str, name_tok: _Tok,
                                  member_start: int) -> int:
        first = self._skip_newlines(idx, end)
        if first >= end or self.tokens[first].indent <= prop_indent:
            return first
        block_indent = self.tokens[first].indent
        j = first
        while j < end:
            j = self._skip_newlines(j, end)
            if j >= end or self.tokens[j].indent < block_indent:
                break
            if self.tokens[j].indent > block_indent:
                j = self._line_next(j, end)
                continue
            tok = self.tokens[j]
            if tok.text not in ("get", "set"):
                j = self._line_next(j, end)
                continue
            accessor = tok.text
            line_end = self._logical_line_end(j, end)
            # shorthand form: get = _get_x, set = _set_x (one or both on a line)
            k = j + 1
            shorthand_seen = False
            while k < line_end:
                t = self.tokens[k]
                if t.text in ("get", "set"):
                    accessor = t.text
                    accessor_tok_idx = k
                    k += 1
                    continue
                if t.text == "=":
                    k += 1
                    if k < line_end and self.tokens[k].kind == "NAME":
                        ref_tok = self.tokens[k]
                        ref_idx = k
                        self._add_shorthand_accessor(owner, prop, prop_type, accessor,
                                                    ref_tok, ref_idx, accessor_tok_idx if 'accessor_tok_idx' in locals() else j,
                                                    name_tok, member_start)
                        shorthand_seen = True
                        k += 1
                        if k < line_end and self.tokens[k].text == ",":
                            k += 1
                            continue
                        break
                    break
                k += 1
            if shorthand_seen:
                j = line_end
                continue
            # block accessor: optional params, then colon
            k = j + 1
            params: List[Param] = []
            if k < end and self.tokens[k].text == "(":
                close = self._match_delim(k, "(", ")")
                if close is not None:
                    params = self._parse_params_tokens(k + 1, close)
                    k = close + 1
            colon = None
            while k < end:
                t = self.tokens[k]
                if t.text == ":":
                    colon = k
                    break
                if t.kind == "NEWLINE":
                    break
                k += 1
            if colon is None:
                j = line_end
                continue
            inline, bs, be, next_i, last = self._suite_after_colon(colon, tok.indent, end)
            if accessor == "set" and not params:
                params = [Param("value", "unknown", prop_type, prop_type, 0)]
            elif accessor == "set":
                for param in params:
                    if not param.type_name and prop_type:
                        param.type_name = prop_type
                        param.annotation = prop_type
            func_name = accessor + "_" + prop
            ret_type = prop_type if accessor == "get" else "void"
            body_span_end = (last + 1) if last is not None else colon + 1
            span = self._span_tokens(j, body_span_end)
            self._add_function(owner + "." + func_name, owner, params, ret_type, span,
                               info_name=func_name, parent="", is_lambda=False,
                               body_start=bs, body_end=be, inline=inline,
                               token_start=j, token_end=body_span_end)
            j = next_i
        return j

    def _add_shorthand_accessor(self, owner: str, prop: str, prop_type: str,
                                accessor: str, ref_tok: _Tok, ref_idx: int,
                                header_idx: int, name_tok: _Tok, member_start: int) -> None:
        func_name = accessor + "_" + prop
        params = [Param("value", "unknown", prop_type, prop_type, 0)] if accessor == "set" else []
        ret_type = prop_type if accessor == "get" else "void"
        span = self._span_tokens(header_idx, min(ref_idx + 1, self.eof_idx))
        synthetic = [{"callee": ref_tok.text, "args": ["value"] if accessor == "set" else [],
                      "start": ref_idx, "end": ref_idx + 1}]
        self._add_function(owner + "." + func_name, owner, params, ret_type, span,
                           info_name=func_name, parent="", is_lambda=False,
                           body_start=0, body_end=0, inline=True,
                           token_start=ref_idx, token_end=ref_idx + 1,
                           synthetic=synthetic)

    def _infer_expr_type(self, node: Optional[_N]) -> str:
        if node is None:
            return ""
        if node.kind == "paren":
            return self._infer_expr_type(node.data.get("inner"))
        if node.kind == "literal":
            lit = node.data.get("lit")
            if lit == "bool":
                return "bool"
            if lit == "num":
                return "float" if any(ch in str(node.data.get("value")) for ch in ".eE") else "int"
            if lit == "str":
                return "String"
            return ""
        if node.kind == "call":
            callee = node.data.get("callee")
            if callee is not None and callee.kind == "name" and callee.data.get("name") in ("preload", "load"):
                return self._preload_type_text(node)
            if callee is not None and callee.kind == "member":
                base = callee.data.get("base")
                field = callee.data.get("field")
                if field == "new" and base is not None:
                    text = self._preload_type_text(base)
                    if text:
                        return text
                    return self._simple_type_text(base)
        return ""

    def _preload_type_text(self, node: Optional[_N]) -> str:
        if node is None or node.kind != "call":
            return ""
        callee = node.data.get("callee")
        if callee is None or callee.kind != "name" or callee.data.get("name") not in ("preload", "load"):
            return ""
        args = node.data.get("arg_nodes") or []
        if len(args) == 1 and args[0].kind == "literal" and args[0].data.get("lit") == "str":
            module = str(args[0].data.get("value") or "")
            if module and not module.startswith("uid://") and ("://" not in module or module.startswith("res://")):
                return module
        return ""

    def _simple_type_text(self, node: Optional[_N]) -> str:
        if node is None:
            return ""
        if node.kind == "name":
            return str(node.data.get("name") or "")
        if node.kind == "member":
            base = self._simple_type_text(node.data.get("base"))
            return (base + "." if base else "") + str(node.data.get("field") or "")
        if node.kind == "call":
            callee = node.data.get("callee")
            if callee is not None and callee.kind == "member" and callee.data.get("field") in ("new", "preload"):
                return self._simple_type_text(callee.data.get("base"))
        return ""

    def _record_import(self, alias: str, init_ast: Optional[_N], keyword_idx: int) -> None:
        if init_ast is None:
            return
        node = init_ast
        if node.kind == "paren":
            node = node.data.get("inner")
        if node is None or node.kind != "call":
            return
        callee = node.data.get("callee")
        if callee is None or callee.kind != "name" or callee.data.get("name") not in ("preload", "load"):
            return
        args = node.data.get("arg_nodes") or []
        if len(args) != 1 or args[0].kind != "literal" or args[0].data.get("lit") != "str":
            return
        module = str(args[0].data.get("value") or "")
        kind = str(callee.data.get("name"))
        if not module or module.startswith("uid://") or ("://" in module and not module.startswith("res://")):
            return
        marker = (alias, module)
        if marker in self.imports_seen:
            return
        self.imports_seen.add(marker)
        tok = self.tokens[keyword_idx] if keyword_idx < len(self.tokens) else self.tokens[0]
        self.p.imports.append({
            "kind": kind, "module": module, "alias": alias, "name": kind,
            "line": tok.line,
        })

    def _finalize_metadata(self) -> None:
        owner = self.script_class or _script_class_name(self.path)
        inherits = {k: v for k, v in self.inherits.items() if v is not None}
        field_types = {
            tname: {f.name: f.type_name for f in typ.fields}
            for tname, typ in self.p.types.items()
        }
        meta = {
            "class_name": self.explicit_class_name or "",
            "script_class": owner,
            "inherits": dict(inherits),
            "extends": self.top_base or "",
            "types": sorted(self.p.types),
            "field_types": {k: dict(v) for k, v in field_types.items()},
        }
        self.extra["gdscript"] = meta
        self.extra["class_name"] = self.explicit_class_name or None
        self.extra["script_class"] = owner
        self.extra["extends"] = self.top_base or None
        self.extra["inherits"] = dict(inherits)
        # Reserved stream-catalog metadata carrier (stream_build copies exports/reexports).
        self.extra["exports"] = {"__gdscript__": meta}
        self.extra["module_locals"] = {}


    # ----- body analysis -----
    def _process_pending(self) -> None:
        while self.pending_index < len(self.pending):
            pd = self.pending[self.pending_index]
            self.pending_index += 1
            self._analyze_function(pd)

    def _analyze_function(self, pd: _PendingDef) -> None:
        fm = self.p.functions[pd.key]
        meta = self.extra["syntax"][pd.key]
        if pd.synthetic is not None:
            emitter = _SiteEmitter(self, pd.key, pd.owner, set(meta["locals"]))
            for desc in pd.synthetic:
                caller_name = str(desc.get("callee") or "")
                emitter.emit("call", int(desc["start"]), int(desc["end"]), [],
                             callee_expr=caller_name, callee_name=caller_name,
                             awaited=False, receiver="", args=list(desc.get("args") or []),
                             constructor=False)
            if not self.index_only:
                # Represent wrapper bodies as a single expression call where possible.
                start = int(pd.synthetic[0]["start"]) if pd.synthetic else pd.token_start
                end = int(pd.synthetic[0]["end"]) if pd.synthetic else pd.token_start + 1
                fm.body = [Stmt("expr", self._span_tokens(start, end),
                                value=unknown_expr("synthetic_accessor", self._span_tokens(start, end)))]
            return
        bp = _BodyParser(self, pd)
        stmts, local_types = bp.parse()
        meta["locals"].update(local_types)
        local_names = set(meta["locals"].keys())
        # Captured locals from enclosing lambda/function scopes shadow class fields too.
        cap = pd.capture_from
        seen: Set[str] = set()
        while cap and cap in self.extra["syntax"] and cap not in seen:
            seen.add(cap)
            parent_meta = self.extra["syntax"][cap]
            local_names.update(parent_meta.get("locals", {}).keys())
            cap = parent_meta.get("parent") or ""
        if not self.index_only:
            fm.body = _to_ir_stmts(self, stmts)
        emitter = _SiteEmitter(self, pd.key, pd.owner, local_names)
        emitter.walk_stmts(stmts, [])



def name_tok_span(tok: _Tok) -> Span:
    return Span(tok.line, tok.col, tok.end_line, tok.end_col, tok.start_byte, tok.end_byte)


# ---------------------------------------------------------------------------
# Function body parser
# ---------------------------------------------------------------------------

class _BodyParser:
    def __init__(self, main: Parser, pd: _PendingDef):
        self.m = main
        self.pd = pd
        self.tokens = main.tokens
        self.owner = pd.owner
        self.caller_key = pd.key
        self.local_types: Dict[str, str] = {p.name: p.type_name for p in pd.params}

    def parse(self):
        start, end = self.pd.body_start, self.pd.body_end
        if start >= end:
            return [], self.local_types
        if self.pd.inline:
            base_indent = self.tokens[start].indent if start < len(self.tokens) else 0
            stmts, _ = self._parse_inline_suite(start, end, base_indent)
        else:
            base_indent = self.tokens[start].indent
            stmts, _ = self._parse_suite(start, end, base_indent)
        return stmts, self.local_types

    def _skip_newlines(self, i: int, end: int) -> int:
        while i < end and self.tokens[i].kind == "NEWLINE":
            i += 1
        return i

    def _line_next(self, i: int, end: int) -> int:
        j = i
        while j < end and self.tokens[j].kind != "NEWLINE":
            j += 1
        return min(j + 1, end) if j < end else end

    def _skip_annotations(self, i: int, end: int) -> int:
        while i < end and self.tokens[i].text == "@":
            j = i + 1
            if j < end and self.tokens[j].kind == "NAME":
                j += 1
            if j < end and self.tokens[j].text == "(":
                close = self.m._match_delim(j, "(", ")")
                if close is not None:
                    j = close + 1
            i = j
        return i

    def _parse_suite(self, start: int, end: int, base_indent: int):
        stmts: List[_N] = []
        i = start
        while i < end:
            i = self._skip_newlines(i, end)
            if i >= end:
                break
            t = self.tokens[i]
            if t.indent < base_indent:
                break
            if t.indent > base_indent:
                i = self._line_next(i, end)
                continue
            if t.text == "@":
                i2 = self._skip_annotations(i, end)
                if i2 >= end:
                    break
                if self.tokens[i2].kind == "NEWLINE":
                    i = i2 + 1
                    continue
                if self.tokens[i2].indent == base_indent:
                    i = i2
                    t = self.tokens[i]
                else:
                    i = self._line_next(i2, end)
                    continue
            before = i
            stmt, i = self._parse_statement(i, end, base_indent)
            if stmt is not None:
                stmts.append(stmt)
            if i <= before:
                i = self._line_next(before + 1, end) if before + 1 < end else end
            if i < end and self.tokens[i].text == ";":
                i += 1
                continue
            # A statement parser normally stops at NEWLINE; skip blank lines at loop top.
            if i < end and self.tokens[i].kind == "NEWLINE":
                continue
            if i < end and self.tokens[i].indent == base_indent:
                # Inline semicolon was not present, but next token starts a new line (recovery).
                continue
        return stmts, i

    def _parse_inline_suite(self, start: int, end: int, base_indent: int):
        stmts: List[_N] = []
        i = start
        while i < end:
            while i < end and self.tokens[i].kind == "NEWLINE":
                i += 1
            if i >= end:
                break
            before = i
            stmt, i = self._parse_statement(i, end, base_indent)
            if stmt is not None:
                stmts.append(stmt)
            if i <= before:
                i = min(before + 1, end)
            if i < end and self.tokens[i].text == ";":
                i += 1
                continue
            if i < end and self.tokens[i].kind == "NEWLINE":
                i += 1
                continue
            break
        return stmts, i

    def _parse_statement(self, i: int, end: int, base_indent: int):
        tok = self.tokens[i]
        text = tok.text
        if text == "if":
            return self._parse_if(i, end, base_indent)
        if text == "while":
            return self._parse_while(i, end, base_indent)
        if text == "for":
            return self._parse_for(i, end, base_indent)
        if text == "match":
            return self._parse_match(i, end, base_indent)
        if text in ("var", "const"):
            return self._parse_local_var(i, end)
        if text == "return":
            start = i
            j = i + 1
            if j < end and self.tokens[j].text in (";",) or (j < end and self.tokens[j].kind == "NEWLINE"):
                return _N("return", start, max(j, start + 1), expr=None), self._line_next(start, end)
            if j >= end:
                return _N("return", start, start + 1, expr=None), j
            ep = _ExprParser(self.m, j, end, self.owner, self.caller_key, host_hint=None)
            expr = ep.parse_expr()
            ni = ep.i
            node = _N("return", start, max(ni, start + 1), expr=expr)
            # consume remaining tokens on the same line (e.g. recovery) up to ;/newline
            if ni < end and self.tokens[ni].kind != "NEWLINE" and self.tokens[ni].text != ";":
                ni = self._line_next(ni, end)
            return node, ni
        if text in ("pass", "break", "continue"):
            return _N("pass", i, min(i + 1, end), text=text), self._line_next(i, end)
        if text == "func":
            # Local named function declaration: skip its block without corrupting the outer body.
            j = i + 1
            if j < end and self.tokens[j].kind == "NAME":
                j += 1
            if j < end and self.tokens[j].text == "(":
                close = self.m._match_delim(j, "(", ")")
                if close is not None:
                    j = close + 1
            colon = None
            while j < end:
                if self.tokens[j].text == ":":
                    colon = j
                    break
                if self.tokens[j].kind == "NEWLINE":
                    break
                j += 1
            if colon is not None:
                _inl, _bs, _be, next_i, _last = self.m._suite_after_colon(colon, tok.indent, end)
                return _N("pass", i, next_i, text="local_func"), next_i
            return _N("pass", i, i + 1, text="local_func"), self._line_next(i, end)
        if text in ("class", "enum"):
            if text == "enum":
                ni = self.m._skip_enum(i, end)
                return _N("pass", i, ni, text="enum"), ni
            return _N("pass", i, i + 1, text="class"), self._line_next(i, end)
        # Expression / assignment statement.
        host_hint = self._assignment_host_hint(i, end)
        ep = _ExprParser(self.m, i, end, self.owner, self.caller_key, host_hint=host_hint)
        expr = ep.parse_expr()
        ni = ep.i
        if ni <= i:
            ni = min(i + 1, end)
        if expr.kind == "assign":
            node = _N("assignstmt", expr.start, expr.end, expr=expr)
        else:
            node = _N("exprstmt", expr.start, ni, expr=expr)
        if ni < end and self.tokens[ni].kind != "NEWLINE" and self.tokens[ni].text != ";":
            # If the parser stopped on an unexpected token on the same line, skip
            # the remainder; a token on a later line starts the next statement.
            if (self.tokens[ni].indent == base_indent
                    and ni > 0 and self.tokens[ni - 1].line == self.tokens[ni].line):
                ni = self._line_next(ni, end)
        return node, ni

    def _assignment_host_hint(self, i: int, end: int) -> Optional[str]:
        # cards = {...}  /  self.CARDS = {...}  -> host path for hosted lambdas.
        j = i
        names: List[str] = []
        if j < end and self.tokens[j].kind == "NAME":
            names.append(self.tokens[j].text)
            j += 1
            while j + 1 < end and self.tokens[j].text == "." and self.tokens[j + 1].kind == "NAME":
                names.append(self.tokens[j + 1].text)
                j += 2
            if j < end and self.tokens[j].text in _ExprParser.ASSIGN_OPS:
                return names[-1] if names else None
            # also typed declaration-like? no
        return None

    def _suite_parse(self, colon: int, header_indent: int, end: int):
        inline, bs, be, next_i, last = self.m._suite_after_colon(colon, header_indent, end)
        if inline:
            body, _ = self._parse_inline_suite(bs, be, self.tokens[bs].indent if bs < be else header_indent)
        elif bs < be:
            body, _ = self._parse_suite(bs, be, self.tokens[bs].indent)
        else:
            body = []
        return body, next_i

    def _parse_if(self, i: int, end: int, base_indent: int):
        clauses: List[Dict[str, Any]] = []
        else_body: List[_N] = []
        j = i
        first = True
        while j < end:
            tok = self.tokens[j]
            if not first and tok.text not in ("elif", "else"):
                break
            if tok.text == "else":
                k = j + 1
                colon = None
                while k < end:
                    if self.tokens[k].text == ":":
                        colon = k
                        break
                    if self.tokens[k].kind == "NEWLINE":
                        break
                    k += 1
                if colon is None:
                    j = self._line_next(j, end)
                    break
                else_body, next_i = self._suite_parse(colon, tok.indent, end)
                j = next_i
                break
            # if / elif
            ep = _ExprParser(self.m, j + 1, end, self.owner, self.caller_key, host_hint=None)
            cond = ep.parse_expr()
            colon = ep.i
            if colon >= end or self.tokens[colon].text != ":":
                k = colon
                while k < end and self.tokens[k].kind != "NEWLINE":
                    if self.tokens[k].text == ":":
                        colon = k
                        break
                    k += 1
            if colon >= end or self.tokens[colon].text != ":":
                j = self._line_next(j, end)
                break
            cond_text = self.m._source(cond.start, cond.end).strip()
            body, next_i = self._suite_parse(colon, tok.indent, end)
            clauses.append({"kind": tok.text, "cond": cond, "text": cond_text,
                            "body": body, "site_start": j, "site_end": colon + 1})
            j = next_i
            k = j
            while k < end and self.tokens[k].kind == "NEWLINE":
                k += 1
            if k < end and self.tokens[k].text in ("elif", "else") and self.tokens[k].indent == tok.indent:
                j = k
                first = False
                continue
            break
        node_end = j if j > i else i + 1
        return _N("if", i, node_end, clauses=clauses, else_body=else_body), j

    def _parse_while(self, i: int, end: int, base_indent: int):
        ep = _ExprParser(self.m, i + 1, end, self.owner, self.caller_key, host_hint=None)
        cond = ep.parse_expr()
        colon = ep.i
        if colon >= end or self.tokens[colon].text != ":":
            k = colon
            while k < end and self.tokens[k].kind != "NEWLINE":
                if self.tokens[k].text == ":":
                    colon = k
                    break
                k += 1
        if colon >= end or self.tokens[colon].text != ":":
            return _N("pass", i, i + 1, text="while"), self._line_next(i, end)
        body, next_i = self._suite_parse(colon, self.tokens[i].indent, end)
        return _N("loop", i, max(next_i, i + 1), test=cond, body=body, reason="while"), next_i

    def _parse_for(self, i: int, end: int, base_indent: int):
        # for target(s) in iterable:
        j = i + 1
        depth = 0
        in_idx = None
        while j < end:
            t = self.tokens[j]
            if t.text in "([{":
                depth += 1
            elif t.text in ")]}":
                depth = max(0, depth - 1)
            elif t.text == "in" and depth == 0:
                in_idx = j
                break
            elif t.kind == "NEWLINE" and depth == 0:
                break
            j += 1
        if in_idx is None:
            return _N("pass", i, i + 1, text="for"), self._line_next(i, end)
        # Collect loop variable name(s) before `in` (ignoring `var`/type annotation).
        k = i + 1
        while k < in_idx:
            t = self.tokens[k]
            if t.kind == "NAME" and t.text not in ("var", "in"):
                self.local_types.setdefault(t.text, "")
            k += 1
        ep = _ExprParser(self.m, in_idx + 1, end, self.owner, self.caller_key, host_hint=None)
        iterable = ep.parse_expr()
        colon = ep.i
        if colon >= end or self.tokens[colon].text != ":":
            k = colon
            while k < end and self.tokens[k].kind != "NEWLINE":
                if self.tokens[k].text == ":":
                    colon = k
                    break
                k += 1
        if colon >= end or self.tokens[colon].text != ":":
            return _N("pass", i, i + 1, text="for"), self._line_next(i, end)
        body, next_i = self._suite_parse(colon, self.tokens[i].indent, end)
        return _N("loop", i, max(next_i, i + 1), test=iterable, body=body, reason="for"), next_i

    def _parse_match(self, i: int, end: int, base_indent: int):
        ep = _ExprParser(self.m, i + 1, end, self.owner, self.caller_key, host_hint=None)
        subject = ep.parse_expr()
        colon = ep.i
        if colon >= end or self.tokens[colon].text != ":":
            k = colon
            while k < end and self.tokens[k].kind != "NEWLINE":
                if self.tokens[k].text == ":":
                    colon = k
                    break
                k += 1
        if colon >= end or self.tokens[colon].text != ":":
            return _N("pass", i, i + 1, text="match"), self._line_next(i, end)
        _inl, bs, be, next_i, _last = self.m._suite_after_colon(colon, self.tokens[i].indent, end)
        cases: List[Dict[str, Any]] = []
        if bs < be:
            case_indent = self.tokens[bs].indent
            j = bs
            while j < be:
                j = self._skip_newlines(j, be)
                if j >= be or self.tokens[j].indent != case_indent:
                    break
                # find top-level colon for the case pattern
                k = j
                depth = 0
                case_colon = None
                while k < be:
                    t = self.tokens[k]
                    if t.text in "([{":
                        depth += 1
                    elif t.text in ")]}":
                        depth = max(0, depth - 1)
                    elif t.text == ":" and depth == 0:
                        case_colon = k
                        break
                    elif t.kind == "NEWLINE" and depth == 0:
                        break
                    k += 1
                if case_colon is None:
                    j = self._line_next(j, be)
                    continue
                # `var name` pattern bindings + optional `when` guard
                pj = j
                while pj < case_colon:
                    if self.tokens[pj].text == "var" and pj + 1 < case_colon and self.tokens[pj + 1].kind == "NAME":
                        self.local_types.setdefault(self.tokens[pj + 1].text, "")
                        pj += 2
                        continue
                    pj += 1
                guard = None
                for pj in range(j, case_colon):
                    if self.tokens[pj].text == "when":
                        gep = _ExprParser(self.m, pj + 1, case_colon, self.owner, self.caller_key, host_hint=None)
                        guard = gep.parse_expr()
                        break
                c_inline, c_bs, c_be, c_next, c_last = self.m._suite_after_colon(case_colon, self.tokens[j].indent, be)
                if c_inline:
                    cbody, _ = self._parse_inline_suite(c_bs, c_be, self.tokens[c_bs].indent if c_bs < c_be else case_indent)
                elif c_bs < c_be:
                    cbody, _ = self._parse_suite(c_bs, c_be, self.tokens[c_bs].indent)
                else:
                    cbody = []
                cases.append({"guard": guard, "body": cbody})
                j = c_next
        return _N("match", i, max(next_i, i + 1), subject=subject, cases=cases), next_i

    def _parse_local_var(self, i: int, end: int):
        keyword = self.tokens[i].text
        idx = i + 1
        decls: List[Dict[str, Any]] = []
        while idx < end:
            if self.tokens[idx].kind != "NAME":
                break
            name_tok = self.tokens[idx]
            name = name_tok.text
            idx += 1
            typ = ""
            init: Optional[_N] = None
            if idx < end and self.tokens[idx].text == ":":
                # type annotation (single colon; `:=` is an initializer operator)
                j = idx + 1
                depth = 0
                while j < end:
                    t = self.tokens[j]
                    if depth == 0 and (t.text in ("=", ":=", ",") or t.kind == "NEWLINE"):
                        break
                    if t.kind == "NEWLINE":
                        j += 1
                        continue
                    if t.text in "([{":
                        depth += 1
                    elif t.text in ")]}":
                        depth = max(0, depth - 1)
                    j += 1
                if j > idx + 1:
                    typ = self.m._source(idx + 1, j).strip()
                idx = j
            if idx < end and self.tokens[idx].text in ("=", ":="):
                idx += 1
                ep = _ExprParser(self.m, idx, end, self.owner, self.caller_key, host_hint=name)
                init = ep.parse_expr()
                idx = ep.i
                if not typ and init is not None:
                    inferred = self.m._infer_expr_type(init)
                    if inferred:
                        typ = inferred
            self.local_types[name] = typ
            decls.append({"name": name, "type": typ, "init": init, "name_token": name_tok})
            if idx < end and self.tokens[idx].text == ",":
                idx += 1
                continue
            break
        if idx < end and self.tokens[idx].kind != "NEWLINE" and self.tokens[idx].text != ";":
            if (self.tokens[idx].indent == self.tokens[i].indent
                    and idx > 0 and self.tokens[idx - 1].line == self.tokens[idx].line):
                idx = self._line_next(idx, end)
        node = _N("vardecl", i, max(idx, i + 1), decls=decls, keyword=keyword)
        return node, idx


# ---------------------------------------------------------------------------
# Site extraction
# ---------------------------------------------------------------------------

class _SiteEmitter:
    def __init__(self, main: Parser, caller: str, owner: str, local_names: Set[str]):
        self.m = main
        self.caller = caller
        self.owner = owner
        self.local_names = set(local_names)
        self.fields = main.class_fields.get(owner, {})
        # Bare identifiers not declared locally or in this class may name an
        # inherited field; only classes with an extends clause can resolve one.
        self.allow_deferred = bool(main.inherits.get(owner))

    def emit(self, category: str, start: int, end: int, guards: Sequence[str], **data) -> None:
        toks = self.m.tokens
        n = len(toks)
        if start < 0:
            start = 0
        if end <= start:
            end = min(start + 1, n)
        if end > n:
            end = n
        first = toks[start]
        span = self.m._span_tokens(start, end)
        site = {
            "category": category, "caller": self.caller, "line": first.line,
            "col": first.col, "span": span.to_dict(), "guards": list(guards),
            "op_key": f"{self.caller}:{category}:{span.start_offset}:{span.end_offset}",
        }
        site.update(data)
        self.m.extra["syntax"][self.caller]["sites"].append(site)

    def _defer_bare(self, category: str, name: str, node: _N,
                    guards: Sequence[str], *, operator: str = "",
                    source: Optional[str] = None) -> None:
        if not self.allow_deferred or not name:
            return
        if name in self.local_names or name in self.fields:
            return
        if name in {"self", "super", "class", "_", "true", "false", "null"}:
            return
        span = self.m._span_tokens(node.start, node.end)
        first = self.m.tokens[min(max(node.start, 0), len(self.m.tokens) - 1)]
        desc = {
            "caller": self.caller, "category": category, "field": name,
            "display": self._display(node), "line": first.line, "col": first.col,
            "span": span.to_dict(), "guards": list(guards), "operator": operator,
        }
        if source is not None:
            desc["source"] = source
        self.m.extra["deferred_bare_members"].append(desc)

    def walk_stmts(self, stmts: Sequence[_N], guards: Sequence[str]) -> None:
        for stmt in stmts:
            self.walk_stmt(stmt, guards)

    def walk_stmt(self, stmt: _N, guards: Sequence[str]) -> None:
        kind = stmt.kind
        if kind == "vardecl":
            for decl in stmt.data.get("decls") or []:
                init = decl.get("init")
                if init is not None:
                    self.walk_expr(init, guards)
            return
        if kind == "assignstmt":
            self.walk_assign(stmt.data["expr"], guards)
            return
        if kind == "exprstmt":
            self.walk_expr(stmt.data["expr"], guards)
            return
        if kind == "return":
            expr = stmt.data.get("expr")
            if expr is not None:
                self.walk_expr(expr, guards)
            return
        if kind == "if":
            negs: List[str] = []
            for clause in stmt.data.get("clauses") or []:
                cond = clause["cond"]
                text = clause["text"]
                self.emit("branch", clause["site_start"], clause["site_end"], guards,
                          test=text, kind=clause["kind"])
                self.walk_expr(cond, list(guards) + list(negs))
                self.walk_stmts(clause["body"], list(guards) + list(negs) + [text])
                negs.append("!(" + text + ")")
            if stmt.data.get("else_body"):
                self.walk_stmts(stmt.data["else_body"], list(guards) + list(negs))
            return
        if kind == "loop":
            test = stmt.data.get("test")
            if test is not None:
                self.walk_expr(test, guards)
            self.walk_stmts(stmt.data.get("body") or [], guards)
            return
        if kind == "match":
            self.walk_expr(stmt.data["subject"], guards)
            for case in stmt.data.get("cases") or []:
                if case.get("guard") is not None:
                    self.walk_expr(case["guard"], guards)
                self.walk_stmts(case.get("body") or [], guards)
            return

    def _display(self, node: _N) -> str:
        return self.m._source(node.start, node.end).strip()

    def _target_info(self, node: Optional[_N]):
        if node is None:
            return None
        if node.kind == "paren":
            return self._target_info(node.data.get("inner"))
        if node.kind == "member":
            base = node.data.get("base")
            field = node.data.get("field")
            return (self.m._source(base.start, base.end).strip(), field,
                    self._display(node))
        if node.kind == "name":
            name = str(node.data.get("name") or "")
            if name in self.fields and name not in self.local_names and name not in {"self", "super"}:
                return ("self", name, self._display(node))
            return None
        return None

    def _walk_target_prefix(self, node: Optional[_N], guards: Sequence[str]) -> None:
        if node is None:
            return
        if node.kind == "paren":
            self._walk_target_prefix(node.data.get("inner"), guards)
            return
        if node.kind == "member":
            base = node.data.get("base")
            self._walk_target_prefix(base, guards)
            return
        if node.kind == "name":
            self.walk_expr(node, guards)
            return
        self.walk_expr(node, guards)

    def walk_assign(self, expr: _N, guards: Sequence[str]) -> None:
        op = str(expr.data.get("op") or "=")
        left = expr.data.get("left")
        right = expr.data.get("right")
        rhs_src = self._display(right) if right is not None else ""
        if op != "=":
            # Compound assignment: 1 read + 1 expanded write with binary op.
            before_sites = len(self.m.extra["syntax"][self.caller]["sites"])
            self.walk_expr(left, guards)
            left_display = self._display(left)
            # The final LHS read carries the compound operator, matching the
            # C#/JS syntax contract; intermediate receiver reads keep operator="".
            for site in reversed(self.m.extra["syntax"][self.caller]["sites"][before_sites:]):
                if site.get("category") == "read" and site.get("display") == left_display:
                    site["operator"] = op
                    break
            deferred_target = False
            info = self._target_info(left)
            if (left.kind == "name" and info is None and self.allow_deferred
                    and str(left.data.get("name") or "") not in self.local_names
                    and str(left.data.get("name") or "") not in {"self", "super", "class", "_"}):
                # Inherited class field: read + write resolved by the linker.
                name = str(left.data.get("name") or "")
                for desc in reversed(self.m.extra.get("deferred_bare_members") or []):
                    if desc.get("caller") == self.caller and desc.get("category") == "read" and desc.get("field") == name:
                        desc["operator"] = op
                        break
                info = ("self", name, left_display)
                deferred_target = True
            if info is not None:
                receiver, field, display = info
                binop = {
                    "+=": "+", "-=": "-", "*=": "*", "/=": "/", "%=": "%",
                    "**=": "**", "&=": "&", "|=": "|", "^=": "^", "<<=": "<<", ">>=": ">>",
                }.get(op, op[:-1] if op.endswith("=") else op)
                source = f"{display} = {display} {binop} {rhs_src}".strip()
                if deferred_target:
                    self._defer_bare("write", field, left, guards, operator=op, source=source)
                else:
                    self.emit("write", left.start, left.end, guards, receiver=receiver,
                              field=field, display=display, operator=op, source=source)
            if right is not None:
                self.walk_expr(right, guards)
            return
        # Simple assignment: only base-chain reads; the final target is a write.
        if left.kind in {"name", "member", "paren"}:
            info = self._target_info(left)
            deferred_target = False
            if (left.kind == "name" and info is None and self.allow_deferred
                    and str(left.data.get("name") or "") not in self.local_names
                    and str(left.data.get("name") or "") not in {"self", "super", "class", "_"}):
                name = str(left.data.get("name") or "")
                info = ("self", name, self._display(left))
                deferred_target = True
            if left.kind == "member":
                self._walk_target_prefix(left.data.get("base"), guards)
            elif left.kind == "paren":
                inner = left.data.get("inner")
                if inner is not None and inner.kind == "member":
                    self._walk_target_prefix(inner.data.get("base"), guards)
            if info is not None:
                receiver, field, display = info
                source = f"{display} = {rhs_src}".strip()
                if deferred_target:
                    self._defer_bare("write", field, left, guards, operator=op, source=source)
                else:
                    self.emit("write", left.start, left.end, guards, receiver=receiver,
                              field=field, display=display, operator=op, source=source)
        elif left.kind == "index":
            self.walk_expr(left, guards)
        else:
            self.walk_expr(left, guards)
        if right is not None:
            self.walk_expr(right, guards)

    def walk_expr(self, node: Optional[_N], guards: Sequence[str], *, awaited: bool = False) -> None:
        if node is None:
            return
        kind = node.kind
        if kind in {"literal", "path"}:
            return
        if kind == "name":
            name = str(node.data.get("name") or "")
            if name in {"self", "super", "class", "_"} or name in self.local_names:
                return
            if name in self.fields:
                self.emit("read", node.start, node.end, guards, receiver="self",
                          field=name, display=self._display(node), operator="")
            else:
                self._defer_bare("read", name, node, guards, operator="")
            return
        if kind == "member":
            base = node.data.get("base")
            self.walk_expr(base, guards)
            self.emit("read", node.start, node.end, guards,
                      receiver=self.m._source(base.start, base.end).strip(),
                      field=str(node.data.get("field") or ""),
                      display=self._display(node), operator="")
            return
        if kind == "index":
            self.walk_expr(node.data.get("base"), guards)
            self.walk_expr(node.data.get("index"), guards)
            return
        if kind == "paren":
            self.walk_expr(node.data.get("inner"), guards, awaited=awaited)
            return
        if kind == "call":
            callee = node.data["callee"]
            receiver = ""
            if callee.kind == "member":
                base = callee.data.get("base")
                self.walk_expr(base, guards)
                receiver = self.m._source(base.start, base.end).strip()
                callee_name = str(callee.data.get("field") or "")
            elif callee.kind == "index":
                base = callee.data.get("base")
                idx = callee.data.get("index")
                self.walk_expr(base, guards)
                self.walk_expr(idx, guards)
                receiver = self.m._source(base.start, base.end).strip()
                callee_name = ""
            elif callee.kind == "name":
                callee_name = str(callee.data.get("name") or "")
            else:
                self.walk_expr(callee, guards)
                callee_name = self._display(callee)
            self.emit("call", node.start, node.end, guards,
                      callee_expr=self._display(callee), callee_name=callee_name,
                      awaited=bool(awaited), receiver=receiver,
                      args=list(node.data.get("args") or []), constructor=False)
            for arg in node.data.get("arg_nodes") or []:
                self.walk_expr(arg, guards)
            return
        if kind == "binary":
            self.walk_expr(node.data.get("left"), guards)
            self.walk_expr(node.data.get("right"), guards)
            return
        if kind == "unary":
            self.walk_expr(node.data.get("arg"), guards)
            return
        if kind == "await":
            arg = node.data.get("arg")
            self.walk_expr(arg, guards, awaited=bool(arg is not None and arg.kind == "call"))
            return
        if kind == "ternary":
            cond = node.data.get("cond")
            yes = node.data.get("yes")
            no = node.data.get("no")
            cond_text = self._display(cond) if cond is not None else ""
            self.emit("branch", node.start, node.end, guards, test=cond_text, kind="ternary")
            self.walk_expr(cond, guards)
            if yes is not None:
                self.walk_expr(yes, list(guards) + [cond_text])
            if no is not None:
                self.walk_expr(no, list(guards) + ["!(" + cond_text + ")"])
            return
        if kind == "array":
            for elem in node.data.get("elements") or []:
                self.walk_expr(elem, guards)
            return
        if kind == "dict":
            for _key, _txt, value in node.data.get("entries") or []:
                self.walk_expr(value, guards)
            return
        if kind == "lambda":
            return
        if kind == "assign":
            self.walk_assign(node, guards)
            return


# ---------------------------------------------------------------------------
# Lightweight IR projection (same shape as the other syntax frontends)
# ---------------------------------------------------------------------------

def _node_span(main: Parser, node: Optional[_N]) -> Span:
    if node is None:
        return Span()
    return main._span_tokens(node.start, node.end)


def _num_value(text: str):
    clean = text.replace("_", "")
    try:
        if clean.lower().startswith(("0x", "0b", "0o")):
            return int(clean, 0)
        if any(ch in clean for ch in ".eE"):
            return float(clean)
        return int(clean, 10)
    except ValueError:
        return text


def _to_ir_expr(main: Parser, node: Optional[_N]) -> Expr:
    if node is None:
        return unknown_expr("缺少表达式", Span())
    sp = _node_span(main, node)
    kind = node.kind
    if kind == "literal":
        lit = node.data.get("lit")
        if lit == "num":
            return const(_num_value(str(node.data.get("value"))), sp)
        if lit == "str":
            return const(str(node.data.get("value")), sp)
        return const(node.data.get("value"), sp)
    if kind == "name":
        return name_ident(str(node.data.get("name") or ""), sp)
    if kind == "member":
        return Expr("attr", sp, args=(_to_ir_expr(main, node.data.get("base")),),
                    attr=str(node.data.get("field") or ""))
    if kind == "call":
        return Expr("call", sp, func=_to_ir_expr(main, node.data.get("callee")),
                    args=tuple(_to_ir_expr(main, a) for a in node.data.get("arg_nodes") or []))
    if kind == "binary":
        op = str(node.data.get("op") or "")
        tag = ("compare" if op in {"==", "!=", "<", "<=", ">", ">=", "in", "not in", "is", "is not", "as"}
               else "boolop" if op in {"and", "or", "&&", "||"} else "binop")
        return Expr(tag, sp, op=op, args=(_to_ir_expr(main, node.data.get("left")),
                                          _to_ir_expr(main, node.data.get("right"))))
    if kind == "unary":
        return Expr("unary", sp, op=str(node.data.get("op") or ""),
                    args=(_to_ir_expr(main, node.data.get("arg")),))
    if kind == "ternary":
        return Expr("ifexp", sp, args=(_to_ir_expr(main, node.data.get("cond")),
                                       _to_ir_expr(main, node.data.get("yes")),
                                       _to_ir_expr(main, node.data.get("no"))))
    if kind == "paren":
        return _to_ir_expr(main, node.data.get("inner"))
    return unknown_expr(kind, sp)


def _to_ir_target(main: Parser, node: Optional[_N]) -> Target:
    if node is None:
        return Target("unsupported", Span(), reason="missing")
    if node.kind == "paren":
        return _to_ir_target(main, node.data.get("inner"))
    sp = _node_span(main, node)
    if node.kind == "name":
        return Target("name", sp, name=str(node.data.get("name") or ""))
    if node.kind == "member":
        base = node.data.get("base")
        return Target("field", sp, base=main._source(base.start, base.end).strip(),
                      field=str(node.data.get("field") or ""))
    return Target("unsupported", sp, reason=node.kind)


def _to_ir_stmts(main: Parser, stmts: Sequence[_N]) -> List[Stmt]:
    out: List[Stmt] = []
    for st in stmts:
        if st.kind == "vardecl":
            for decl in st.data.get("decls") or []:
                init = decl.get("init")
                if init is None:
                    continue
                sp = _node_span(main, init)
                out.append(Stmt("assign", sp, target=Target("name", sp, name=decl["name"]),
                                value=_to_ir_expr(main, init)))
            continue
        out.append(_to_ir_stmt(main, st))
    return out


def _to_ir_stmt(main: Parser, st: _N) -> Stmt:
    sp = _node_span(main, st)
    if st.kind == "assignstmt":
        expr = st.data["expr"]
        op = str(expr.data.get("op") or "=")
        tag = "assign" if op == "=" else "augassign"
        return Stmt(tag, sp, target=_to_ir_target(main, expr.data.get("left")),
                    op=None if op == "=" else op[:-1],
                    value=_to_ir_expr(main, expr.data.get("right")))
    if st.kind == "exprstmt":
        return Stmt("expr", sp, value=_to_ir_expr(main, st.data.get("expr")))
    if st.kind == "return":
        return Stmt("return", sp, value=_to_ir_expr(main, st.data.get("expr"))
                    if st.data.get("expr") is not None else None)
    if st.kind == "if":
        clauses = st.data.get("clauses") or []
        orelse = _to_ir_stmts(main, st.data.get("else_body") or [])
        for clause in reversed(clauses):
            body = _to_ir_stmts(main, clause.get("body") or [])
            orelse = [Stmt("if", sp, test=_to_ir_expr(main, clause["cond"]),
                           body=body, orelse=orelse)]
        return orelse[0] if orelse else Stmt("unsupported", sp, reason="if")
    if st.kind == "loop":
        return Stmt("loop", sp, test=_to_ir_expr(main, st.data.get("test"))
                    if st.data.get("test") is not None else None,
                    body=_to_ir_stmts(main, st.data.get("body") or []),
                    reason=str(st.data.get("reason") or "loop"))
    if st.kind == "match":
        return Stmt("unsupported", sp, reason="match")
    return Stmt("unsupported", sp, reason=st.kind)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def parse(text: str, path: str, language: str = "gdscript", *, index_only: bool = False) -> ProgramModel:
    """Parse one GDScript source string using only the Python standard library."""
    if language not in ("gdscript", "gd"):
        # The registry only routes .gd here; be strict rather than silently mislabelling.
        language = "gdscript"
    try:
        return Parser(text, path, language, index_only=index_only).parse()
    except RecursionError as exc:
        raise ValueError("GDScript 语法嵌套过深，未索引此文件") from exc
