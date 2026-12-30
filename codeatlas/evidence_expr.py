"""Bounded, language-aware expression nodes for evidence (ca-evidence-1).

This is intentionally a structural parser, not an evaluator or simplifier.  It
never folds constants, resolves types or claims cross-language equivalence; an
unparseable fragment is preserved verbatim as an ``unknown`` node.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

MAX_EXPR_CHARS = 1024
_PARSE_LIMIT = 4096

_PREC = {
    "??": 2, "||": 3, "or": 3, "&&": 4, "and": 4,
    "|": 5, "^": 6, "&": 7,
    "==": 8, "!=": 8, "===": 8, "!==": 8, "in": 8, "is": 8, "instanceof": 8,
    "is not": 8, "not in": 8,
    "<": 9, "<=": 9, ">": 9, ">=": 9,
    "<<": 10, ">>": 10, ">>>": 10,
    "+": 11, "-": 11,
    "*": 12, "/": 12, "%": 12, "//": 12,
    "**": 13,
}
_RIGHT_ASSOC = {"**"}


class _Fail(Exception):
    pass


_OPERATORS = sorted([
    "??=", "??", "?.", "===", "!==", ">>>", "<<=", ">>=", "**=", "||=", "&&=",
    "=>", "->", "::", "==", "!=", "<=", ">=", "&&", "||", "<<", ">>", "**",
    "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=",
    "+", "-", "*", "/", "%", "&", "|", "^", "~", "!", "<", ">", "?", "=",
    ".", ",", ":", "(", ")", "[", "]", "{", "}",
], key=len, reverse=True)
_NUM_RE = re.compile(r"(?:0[xX][0-9a-fA-F_]+[uUlL]*|0[bB][01_]+[uUlL]*|"
                     r"(?:\d[\d_]*(?:\.\d[\d_]*)?|\.\d[\d_]*)(?:[eE][+-]?\d[\d_]*)?[fFdDmMuUlL]*)")


def _scan_string(text: str, pos: int) -> int:
    n = len(text)
    i = pos
    at = False
    if i < n and text[i] == "@":
        at = True
        i += 1
    if i >= n:
        return n
    quote = text[i]
    if quote == "`":
        i += 1
        while i < n:
            if text[i] == "\\":
                i += 2
                continue
            if text[i] == "`":
                return i + 1
            i += 1
        return n
    triple = text[i:i + 3] == quote * 3
    delim = text[i:i + 3] if triple else quote
    i += len(delim)
    while i < n:
        if text.startswith(delim, i):
            return i + len(delim)
        if text[i] == "\\":
            i += 2
            continue
        if at and text.startswith(quote * 2, i):
            i += 2
            continue
        i += 1
    return n


def _tokenize(text: str) -> List[Tuple[str, str, int, int]]:
    out: List[Tuple[str, str, int, int]] = []
    pos = 0
    n = len(text)
    while pos < n:
        ch = text[pos]
        if ch.isspace():
            pos += 1
            continue
        if text.startswith("//", pos):
            nl = text.find("\n", pos)
            pos = n if nl < 0 else nl + 1
            continue
        if text.startswith("/*", pos):
            close = text.find("*/", pos + 2)
            pos = n if close < 0 else close + 2
            continue
        if ch == "@" and pos + 1 < n and text[pos + 1] in "\"'":
            end = _scan_string(text, pos)
            out.append(("string", text[pos:end], pos, end))
            pos = end
            continue
        if ch in "\"'`":
            end = _scan_string(text, pos)
            out.append(("string", text[pos:end], pos, end))
            pos = end
            continue
        if ch.isdigit() or (ch == "." and pos + 1 < n and text[pos + 1].isdigit()):
            m = _NUM_RE.match(text, pos)
            if m:
                out.append(("number", m.group(0), pos, m.end()))
                pos = m.end()
                continue
        if ch == "$" and pos + 1 < n and (text[pos + 1].isalnum() or text[pos + 1] in "_$"):
            end = pos + 2
            while end < n and (text[end].isalnum() or text[end] in "_$"):
                end += 1
            out.append(("name", text[pos:end], pos, end))
            pos = end
            continue
        if ch.isalpha() or ch == "_":
            end = pos + 1
            while end < n and (text[end].isalnum() or text[end] == "_"):
                end += 1
            out.append(("name", text[pos:end], pos, end))
            pos = end
            continue
        matched = None
        for op in _OPERATORS:
            if text.startswith(op, pos):
                matched = op
                break
        if matched is None:
            out.append(("op", ch, pos, pos + 1))
            pos += 1
        else:
            out.append(("op", matched, pos, pos + len(matched)))
            pos += len(matched)
    return out


class _ExprParser:
    def __init__(self, text: str):
        self.text = text
        self.toks = _tokenize(text)
        self.i = 0

    def peek(self, offset: int = 0):
        idx = self.i + offset
        return self.toks[idx] if 0 <= idx < len(self.toks) else None

    def take(self):
        tok = self.peek()
        if tok is None:
            raise _Fail("unexpected end")
        self.i += 1
        return tok

    def _node(self, kind: str, start: int, end: int, **extra) -> Dict[str, Any]:
        node: Dict[str, Any] = {"kind": kind, "text": self.text[start:end].strip()}
        node.update(extra)
        node.setdefault("_start", start)
        node.setdefault("_end", end)
        return node

    def parse(self) -> Dict[str, Any]:
        if not self.toks:
            return self._node("unknown", 0, len(self.text), children=[], reason="empty_expression")
        node = self.expr(1)
        if self.peek() is not None:
            raise _Fail("trailing tokens")
        return node

    def expr(self, min_prec: int) -> Dict[str, Any]:
        left = self.prefix()
        while True:
            tok = self.peek()
            if tok is None:
                break
            kind, value, start, end = tok
            # Postfix member/call/index/update binds tightest.
            if value in (".", "?.", "->"):
                self.take()
                name_tok = self.peek()
                if name_tok is None or name_tok[0] != "name":
                    # Keep generic member edges only when a concrete name exists.
                    raise _Fail("expected member name")
                self.take()
                left = self._node("member", left.get("_start", 0), name_tok[3],
                                  children=[left], name=name_tok[1], operator=value,
                                  _start=left.get("_start", 0), _end=name_tok[3])
                continue
            if value == "(":
                self.take()
                args = []
                while True:
                    nxt = self.peek()
                    if nxt is None:
                        raise _Fail("unclosed call")
                    if nxt[1] == ")":
                        self.take()
                        break
                    if nxt[1] == ",":
                        self.take()
                        continue
                    # Named argument forms (name: expr / name = expr) are kept
                    # as child nodes in source order; argument slots are store else.
                    args.append(self.expr(1))
                    nxt = self.peek()
                    if nxt is None:
                        raise _Fail("unclosed call")
                    if nxt[1] == ",":
                        self.take()
                        continue
                    if nxt[1] == ")":
                        self.take()
                        break
                    raise _Fail("call argument separator")
                call_end = self.toks[self.i - 1][3]
                left = self._node("call", left.get("_start", 0), call_end,
                                  children=[left] + args, _start=left.get("_start", 0),
                                  _end=call_end)
                continue
            if value == "[":
                self.take()
                index = self.expr(1)
                close = self.peek()
                if close is None or close[1] != "]":
                    raise _Fail("unclosed index")
                self.take()
                left = self._node("index", left.get("_start", 0), close[3],
                                  children=[left, index], _start=left.get("_start", 0),
                                  _end=close[3])
                continue
            if value in ("++", "--"):
                self.take()
                left = self._node("update", left.get("_start", 0), end,
                                  children=[left], operator=value, _start=left.get("_start", 0))
                continue
            # Python ternary: a if cond else b (lowest precedence).
            if kind == "name" and value == "if" and min_prec <= 1:
                self.take()
                cond = self.expr(2)
                else_tok = self.peek()
                if else_tok is None or else_tok[1] != "else":
                    raise _Fail("python ternary missing else")
                self.take()
                alt = self.expr(1)
                left = self._node("conditional", left.get("_start", 0), alt.get("_end", end),
                                  children=[cond, left, alt], syntax="python",
                                  _start=left.get("_start", 0), _end=alt.get("_end", end))
                continue
            # C-style ternary: cond ? yes : no
            if value == "?" and min_prec <= 1:
                self.take()
                yes = self.expr(1)
                colon = self.peek()
                if colon is None or colon[1] != ":":
                    raise _Fail("conditional missing colon")
                self.take()
                alt = self.expr(1)
                left = self._node("conditional", left.get("_start", 0), alt.get("_end", end),
                                  children=[left, yes, alt], syntax="c",
                                  _start=left.get("_start", 0), _end=alt.get("_end", end))
                continue
            op_text = value
            compound = False
            if kind == "name" and value == "not" and self.peek(1) is not None and self.peek(1)[1] == "in":
                op_text = "not in"
                compound = True
            elif kind == "name" and value == "is" and self.peek(1) is not None and self.peek(1)[1] == "not":
                op_text = "is not"
                compound = True
            prec = _PREC.get(op_text)
            if prec is None or prec < min_prec:
                break
            self.take()
            if compound:
                self.take()
            right = self.expr(prec if op_text in _RIGHT_ASSOC else prec + 1)
            end_pos = right.get("_end", end)
            left = self._node("binary", left.get("_start", 0), end_pos,
                              children=[left, right], operator=op_text,
                              _start=left.get("_start", 0), _end=end_pos)
        return left

    def prefix(self) -> Dict[str, Any]:
        tok = self.peek()
        if tok is None:
            raise _Fail("missing operand")
        kind, value, start, end = tok
        if kind == "string":
            self.take()
            return self._node("literal", start, end, literal_kind="string",
                              children=[], _start=start, _end=end)
        if kind == "number":
            self.take()
            return self._node("literal", start, end, literal_kind="number",
                              children=[], _start=start, _end=end)
        if kind == "name" and value in ("true", "false", "True", "False", "null", "None", "NULL"):
            self.take()
            return self._node("literal", start, end, literal_kind="null" if value in ("null", "None", "NULL") else "bool",
                              children=[], _start=start, _end=end)
        if kind == "name" and value in ("!", "not", "-", "+", "~", "await", "typeof", "void", "new"):
            self.take()
            if value == "new":
                target = self.expr(14)
                if target.get("kind") == "call":
                    target = dict(target)
                    target["constructor"] = True
                    target["text"] = self.text[start:target.get("_end", end)].strip()
                    target["_start"] = start
                    return target
                return self._node("unary", start, target.get("_end", end),
                                  children=[target], operator=value, _start=start, _end=target.get("_end", end))
            unary_min = 8 if value == "not" else (13 if value in ("-", "+") else 14)
            operand = self.expr(unary_min)
            return self._node("unary", start, operand.get("_end", end),
                              children=[operand], operator=value, _start=start, _end=operand.get("_end", end))
        if kind == "op" and value in ("!", "-", "+", "~"):
            self.take()
            unary_min = 13 if value in ("-", "+") else 14
            operand = self.expr(unary_min)
            return self._node("unary", start, operand.get("_end", end),
                              children=[operand], operator=value, _start=start, _end=operand.get("_end", end))
        if kind == "op" and value == "(":
            self.take()
            inner = self.expr(1)
            close = self.peek()
            if close is None or close[1] != ")":
                raise _Fail("unclosed parenthesis")
            self.take()
            # Preserve source parentheses in text while exposing the real node
            # kind (unary/binary/call/...) to readers.
            inner = dict(inner)
            inner["text"] = self.text[start:close[3]].strip()
            inner["parenthesized"] = True
            inner["_start"] = start
            inner["_end"] = close[3]
            return inner
        if kind in ("name",) or (kind == "op" and value == "$"):
            self.take()
            return self._node("reference", start, end, name=value, children=[],
                              _start=start, _end=end)
        raise _Fail("unsupported primary")


def parse_expression(text: Any, *, max_chars: int = MAX_EXPR_CHARS) -> Tuple[Dict[str, Any], bool]:
    """Return (node, truncated).  ``text`` is clipped to ``max_chars``."""
    raw = "" if text is None else str(text)
    truncated = len(raw) > max_chars
    shown = raw[:max_chars]
    node: Dict[str, Any]
    if len(raw) > _PARSE_LIMIT:
        node = {"kind": "unknown", "text": shown, "children": [], "reason": "expression_too_long"}
    else:
        try:
            node = _ExprParser(raw).parse()
        except (_Fail, RecursionError, ValueError):
            node = {"kind": "unknown", "text": shown, "children": [],
                    "reason": "unsupported_expression"}
    # Strip private offsets and clip every node text to max_chars.
    def clean(item: Any) -> Any:
        if not isinstance(item, dict):
            return item
        out = {}
        for key, val in item.items():
            if key in ("_start", "_end"):
                continue
            if key == "text" and isinstance(val, str):
                out[key] = val[:max_chars]
            elif key == "children" and isinstance(val, list):
                out[key] = [clean(child) for child in val]
            else:
                out[key] = val
        return out
    return clean(node), truncated


def classify(text: Any) -> str:
    node, _ = parse_expression(text)
    return str(node.get("kind") or "unknown")
