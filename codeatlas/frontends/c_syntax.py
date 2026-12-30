"""C lexical structure, local recovery and syntax-site extraction.

The C frontend is a *restricted* static reader: it never runs a preprocessor,
compiler, project command or analysed program.  This module provides the shared
lower layers used by :mod:`codeatlas.frontends.c_frontend`:

* a string/character/comment-aware scanner that preserves every source offset
  (UTF-8 is handled as Python text; line/column/offset are 1-based / 0-based
  Unicode code point coordinates, matching ``pycparser`` columns);
* top-level segment splitting and balanced-brace matching so one malformed
  function does not hide independent functions around it;
* fragment reparsing at absolute original coordinates and a conservative
  boundary policy for unclosed strings/comments/braces;
* exact expression/statement extents (pycparser only records start
  coordinates) and the structural operation sites (calls, member reads/writes,
  branches and guards with polarities).

Positions are always coordinates of the *original* text.  ``start_offset`` is
inclusive and ``end_offset``/``end_col`` are exclusive.
"""
from __future__ import annotations

import bisect
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from ..ir import (Expr, FieldModel, FunctionModel, Param, ProgramModel, Span, Stmt,
                  Target, TypeModel, const, name_ident, unknown_expr)

SYNTAX_SITES_VERSION = "c-syntax-sites-1"

_CONTROL_WORDS = {
    "if", "else", "for", "while", "do", "switch", "case", "default", "return",
    "break", "continue", "goto",
}
_KEYWORDS = {
    "auto", "break", "case", "char", "const", "continue", "default", "do", "double",
    "else", "enum", "extern", "float", "for", "goto", "if", "inline", "int", "long",
    "register", "restrict", "return", "short", "signed", "sizeof", "static", "struct",
    "switch", "typedef", "union", "unsigned", "void", "volatile", "while", "_Bool",
    "_Complex", "_Imaginary", "_Alignas", "_Alignof", "_Atomic", "_Generic",
    "_Noreturn", "_Static_assert", "_Thread_local",
}
_ATTRIBUTE_WORDS = {"__attribute__", "__declspec", "__asm__", "asm", "_Alignas"}
_NON_FUNCTION_BEFORE_PAREN = _CONTROL_WORDS | _ATTRIBUTE_WORDS | {
    "sizeof", "_Alignof", "_Generic", "typeof", "__typeof__",
}
_TYPE_LEADERS = {"struct", "union", "enum"}

_MULTI_OPS = (
    "...", "<<=", ">>=", "->", "++", "--", "<<", ">>", "<=", ">=", "==", "!=",
    "&&", "||", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "##",
)
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_NUMBER_RE = re.compile(
    r"(?:0[xX][0-9A-Fa-f]+(?:\.[0-9A-Fa-f]*)?[pP][+-]?[0-9]+[fFlL]?"
    r"|0[xX][0-9A-Fa-f]+[uUlL]*"
    r"|(?:[0-9]+\.[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?[fFlL]?"
    r"|[0-9]+[eE][+-]?[0-9]+[fFlL]?"
    r"|[0-9]+[uUlL]*)"
)
_LINE_SPLICE_RE = re.compile(r"\\\r?\n")


# ---------------------------------------------------------------------------
# Small coordinate helpers
# ---------------------------------------------------------------------------

def _line_starts(text: str) -> List[int]:
    starts = [0]
    for idx, ch in enumerate(text):
        if ch == "\n":
            starts.append(idx + 1)
    return starts


def _coord_at(line_starts: Sequence[int], text_len: int, offset: int) -> Tuple[int, int]:
    """Return (1-based line, 1-based column) for a character offset."""
    offset = max(0, min(int(offset), text_len))
    line = bisect.bisect_right(line_starts, offset)
    return line, offset - line_starts[line - 1] + 1


def _offset_at(line_starts: Sequence[int], text_len: int, line: int, col: int) -> int:
    """Convert a 1-based (line, col) to a clamped character offset."""
    try:
        line = int(line or 1)
    except (TypeError, ValueError):
        line = 1
    try:
        col = int(col or 1)
    except (TypeError, ValueError):
        col = 1
    if line < 1:
        line = 1
    if line > len(line_starts):
        return text_len
    offset = line_starts[line - 1] + max(col - 1, 0)
    return max(0, min(offset, text_len))


@dataclass
class Token:
    kind: str
    text: str
    start: int
    end: int
    line: int
    col: int
    end_line: int
    end_col: int


@dataclass
class LexResult:
    cleaned: str
    tokens: List[Token]
    line_starts: List[int]
    errors: List[Dict[str, Any]] = field(default_factory=list)
    preprocessor: Optional[int] = None


def _make_token(kind: str, text: str, start: int, end: int, line_starts: Sequence[int],
                text_len: int) -> Token:
    line, col = _coord_at(line_starts, text_len, start)
    end_line, end_col = _coord_at(line_starts, text_len, end)
    return Token(kind, text, start, end, line, col, end_line, end_col)


def _scan_source(text: str) -> LexResult:
    """Tokenize and blank comments while preserving all offsets/newlines.

    Scanning stops at the first lexical error (unterminated string/character
    or block comment) so later boundaries are never guessed.  A ``#`` outside
    strings/comments is recorded as a preprocessor directive boundary and stops
    the scan; callers turn it into an explicit fatal diagnostic.
    """
    line_starts = _line_starts(text)
    n = len(text)
    # pycparser 2.23 rejects a bare CR; blanking '\r' preserves every offset
    # and newline (CRLF line numbers stay identical) while keeping columns for
    # tokens on the line unchanged.
    out = [" " if ch == "\r" else ch for ch in text]
    if n and text[0] == "\ufeff":
        out[0] = " "
    tokens: List[Token] = []
    errors: List[Dict[str, Any]] = []
    i = 0
    while i < n:
        ch = text[i]
        if i == 0 and ch == "\ufeff":
            i += 1
            continue
        if ch in " \t\r\n\f\v":
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            j = i + 2
            while j < n and text[j] not in "\r\n":
                j += 1
            for k in range(i, j):
                if out[k] not in "\r\n":
                    out[k] = " "
            i = j
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            close = text.find("*/", i + 2)
            if close < 0:
                for k in range(i, n):
                    if out[k] not in "\r\n":
                        out[k] = " "
                line, col = _coord_at(line_starts, n, i)
                end_line, end_col = _coord_at(line_starts, n, n)
                errors.append({"kind": "unclosed_comment", "start": i, "end": n,
                               "line": line, "col": col, "end_line": end_line,
                               "end_col": end_col,
                               "message": "未闭合的块注释，后续边界不可信"})
                return LexResult("".join(out), tokens, line_starts, errors, None)
            end = close + 2
            for k in range(i, end):
                if out[k] not in "\r\n":
                    out[k] = " "
            i = end
            continue
        if ch == "#":
            return LexResult("".join(out), tokens, line_starts, errors, i)
        if ch in "\"'":
            quote = ch
            j = i + 1
            closed = False
            while j < n:
                c = text[j]
                if c == "\\":
                    if j + 1 < n:
                        j += 2
                        continue
                    j += 1
                    continue
                if c == quote:
                    j += 1
                    closed = True
                    break
                if c in "\r\n":
                    break
                j += 1
            if not closed:
                line, col = _coord_at(line_starts, n, i)
                end_line, end_col = _coord_at(line_starts, n, j)
                errors.append({"kind": "unclosed_string" if quote == '"' else "unclosed_char",
                               "start": i, "end": j, "line": line, "col": col,
                               "end_line": end_line, "end_col": end_col,
                               "message": ("未闭合的字符串字面量，后续边界不可信"
                                           if quote == '"' else "未闭合的字符字面量，后续边界不可信")})
                return LexResult("".join(out), tokens, line_starts, errors, None)
            tokens.append(_make_token("string" if quote == '"' else "char",
                                      text[i:j], i, j, line_starts, n))
            i = j
            continue
        ident = _IDENT_RE.match(text, i)
        if ident:
            j = ident.end()
            tokens.append(_make_token("ident", ident.group(0), i, j, line_starts, n))
            i = j
            continue
        number = _NUMBER_RE.match(text, i)
        if number:
            j = number.end()
            tokens.append(_make_token("number", number.group(0), i, j, line_starts, n))
            i = j
            continue
        matched = False
        for op in _MULTI_OPS:
            if text.startswith(op, i):
                j = i + len(op)
                tokens.append(_make_token("punct", op, i, j, line_starts, n))
                i = j
                matched = True
                break
        if matched:
            continue
        tokens.append(_make_token("punct" if ch in "{}()[];,.?:+-*/%&|^~!<>=@$\\" else "other",
                                  ch, i, i + 1, line_starts, n))
        i += 1
    return LexResult("".join(out), tokens, line_starts, errors, None)


def _match_groups(tokens: Sequence[Token]) -> List[int]:
    """Return matching bracket token index for ``()[]{}`` or -1 when unmatched."""
    pairs = {")": "(", "]": "[", "}": "{"}
    stack: List[int] = []
    match = [-1] * len(tokens)
    for idx, tok in enumerate(tokens):
        text = tok.text
        if text in "([{":
            stack.append(idx)
        elif text in ")]}":
            want = pairs[text]
            # Find the nearest matching opener; report unmatched closers as -1.
            depth = len(stack) - 1
            while depth >= 0 and tokens[stack[depth]].text != want:
                depth -= 1
            if depth < 0:
                continue
            opener = stack[depth]
            del stack[depth:]
            match[opener] = idx
            match[idx] = opener
    return match


# ---------------------------------------------------------------------------
# Token-level statement boundaries
# ---------------------------------------------------------------------------

class _TokenIndex:
    """Token array plus structural helpers (brackets, statement ends)."""

    def __init__(self, cleaned: str, tokens: Sequence[Token], line_starts: Sequence[int]):
        self.cleaned = cleaned
        self.tokens = list(tokens)
        self.line_starts = list(line_starts)
        self.text_len = len(cleaned)
        self.match = _match_groups(self.tokens)
        self.starts = [t.start for t in self.tokens]
        self._end_cache: Dict[int, int] = {}

    def offset_of(self, line: int, col: int) -> int:
        return _offset_at(self.line_starts, self.text_len, line, col)

    def coord_of(self, offset: int) -> Tuple[int, int]:
        return _coord_at(self.line_starts, self.text_len, offset)

    def span(self, start: int, end: int) -> Span:
        sl, sc = self.coord_of(start)
        el, ec = self.coord_of(end)
        return Span(sl, sc, el, ec, max(0, start), max(0, end))

    def token_at(self, offset: int) -> int:
        idx = bisect.bisect_left(self.starts, offset)
        if idx < len(self.starts) and self.starts[idx] == offset:
            return idx
        return -1

    def token_at_or_after(self, offset: int) -> int:
        return bisect.bisect_left(self.starts, offset)

    def node_start(self, node: Any) -> Optional[int]:
        coord = getattr(node, "coord", None)
        if coord is None:
            return None
        line = getattr(coord, "line", None) or 0
        col = getattr(coord, "column", None) or 0
        if line <= 0 or col <= 0:
            return None
        return self.offset_of(line, col)

    def node_tok(self, node: Any) -> Optional[int]:
        offset = self.node_start(node)
        if offset is None:
            return None
        idx = self.token_at(offset)
        return idx if idx >= 0 else None

    def paren_end(self, open_idx: int) -> Optional[int]:
        """Index just after the ``)`` matching the ``(`` at open_idx."""
        if open_idx < 0 or open_idx >= len(self.tokens):
            return None
        if self.tokens[open_idx].text != "(":
            return None
        close = self.match[open_idx]
        return close + 1 if close >= 0 else None

    def header_parens(self, start_idx: int) -> Optional[Tuple[int, int, int]]:
        """Find the first ``( ... )`` after a keyword; return (open, close, after)."""
        idx = start_idx + 1
        while idx < len(self.tokens):
            text = self.tokens[idx].text
            if text == "(":
                close = self.match[idx]
                if close < 0:
                    return None
                return idx, close, close + 1
            if text in (";", "{", "}"):
                return None
            idx += 1
        return None

    def stmt_end(self, start_idx: int) -> int:
        """Return the token index just after the statement starting at start_idx."""
        if start_idx in self._end_cache:
            return self._end_cache[start_idx]
        self._end_cache[start_idx] = len(self.tokens)  # cycle guard
        end = self._stmt_end_uncached(start_idx)
        self._end_cache[start_idx] = end
        return end

    def _stmt_end_uncached(self, start_idx: int) -> int:
        tokens = self.tokens
        n = len(tokens)
        if start_idx < 0 or start_idx >= n:
            return n
        text = tokens[start_idx].text
        if text == "{":
            close = self.match[start_idx]
            return (close + 1) if close >= 0 else n
        if text == "if":
            parens = self.header_parens(start_idx)
            if parens is None:
                return self._simple_end(start_idx)
            body_end = self.stmt_end(parens[2])
            if body_end < n and tokens[body_end].text == "else":
                return self.stmt_end(body_end + 1)
            return body_end
        if text in ("while", "for", "switch"):
            parens = self.header_parens(start_idx)
            if parens is None:
                return self._simple_end(start_idx)
            return self.stmt_end(parens[2])
        if text == "do":
            body_end = self.stmt_end(start_idx + 1)
            if body_end < n and tokens[body_end].text == "while":
                parens = self.header_parens(body_end)
                if parens is not None:
                    after = parens[2]
                    if after < n and tokens[after].text == ";":
                        return after + 1
                    return after
            return body_end
        if text == "case":
            colon = self._label_colon(start_idx + 1)
            return colon + 1 if colon is not None else self._simple_end(start_idx)
        if text == "default" and start_idx + 1 < n and tokens[start_idx + 1].text == ":":
            return start_idx + 2
        if self._is_plain_label(start_idx):
            return start_idx + 2
        return self._simple_end(start_idx)

    def _is_plain_label(self, idx: int) -> bool:
        tokens = self.tokens
        return (idx + 1 < len(tokens) and tokens[idx].kind == "ident"
                and tokens[idx].text not in _KEYWORDS and tokens[idx + 1].text == ":")

    def _label_colon(self, idx: int) -> Optional[int]:
        """Find the ':' ending a case label, skipping nested ()[]{} groups."""
        tokens = self.tokens
        n = len(tokens)
        while idx < n:
            text = tokens[idx].text
            if text == ":":
                return idx
            if text in "([{":
                close = self.match[idx]
                if close < 0:
                    return None
                idx = close + 1
                continue
            if text in (";", "}"):
                return None
            idx += 1
        return None

    def _simple_end(self, start_idx: int) -> int:
        tokens = self.tokens
        n = len(tokens)
        idx = start_idx
        while idx < n:
            text = tokens[idx].text
            if text in "([{":
                close = self.match[idx]
                if close < 0:
                    return n
                idx = close + 1
                continue
            if text == ";":
                return idx + 1
            if text == "}":
                return idx
            idx += 1
        return n

    def statement_ranges(self, open_idx: int, close_idx: int) -> List[Tuple[int, int, str]]:
        """List top-level statement token ranges inside a compound ``{...}``."""
        out: List[Tuple[int, int, str]] = []
        idx = open_idx + 1
        while idx < close_idx:
            text = self.tokens[idx].text
            if text == ";":
                idx += 1
                continue
            end = min(self.stmt_end(idx), close_idx)
            if end <= idx:
                end = idx + 1
            kind = text
            if text == "case":
                kind = "case"
            elif text == "default":
                kind = "default"
            elif self._is_plain_label(idx):
                kind = "label"
            out.append((idx, end, kind))
            idx = end
        return out


def _top_level_body_kind(tokens: Sequence[Token], start: int, open_idx: int) -> str:
    """Classify a top-level ``{...}`` group as function/type/init/block."""
    top = tokens[start:open_idx]
    if not top:
        return "block"
    # Any '=' outside nested groups means an initializer (or malformed header).
    depth = 0
    first_paren_before: Optional[str] = None
    has_type_keyword = False
    for j, tok in enumerate(top):
        text = tok.text
        if text in "([":
            if depth == 0 and text == "(" and first_paren_before is None:
                first_paren_before = top[j - 1].text if j > 0 else ""
            depth += 1
        elif text in ")]":
            depth = max(0, depth - 1)
        elif depth == 0 and text in _TYPE_LEADERS:
            has_type_keyword = True
        elif depth == 0 and text == "=":
            return "init"
    if first_paren_before is not None:
        if (first_paren_before not in _NON_FUNCTION_BEFORE_PAREN
                and first_paren_before not in _TYPE_LEADERS
                and first_paren_before != "typedef"):
            return "function"
        if first_paren_before in _ATTRIBUTE_WORDS or first_paren_before in _TYPE_LEADERS:
            # Attributes/type keywords at top level do not make a function
            # header.  A later identifier may still precede a parameter list
            # (handled below by scanning for any top-level function name).
            for j, tok in enumerate(top):
                if tok.text == "(" and j > 0:
                    name = top[j - 1].text
                    if (name not in _NON_FUNCTION_BEFORE_PAREN
                            and name not in _TYPE_LEADERS and name != "typedef"):
                        return "function"
    if has_type_keyword or (top and top[0].text == "typedef"):
        return "type"
    return "block"


@dataclass(eq=False)
class TopItem:
    start_tok: int
    end_tok: int            # exclusive
    kind: str               # function | declaration | block | unclosed | tail
    open_brace_tok: Optional[int] = None
    close_brace_tok: Optional[int] = None
    unclosed: bool = False


def _split_top_level(index: _TokenIndex) -> Tuple[List[TopItem], List[Tuple[int, int]]]:
    """Split tokens into top-level segments without trusting malformed syntax."""
    tokens = index.tokens
    n = len(tokens)
    items: List[TopItem] = []
    stray: List[Tuple[int, int]] = []
    i = 0
    while i < n:
        text = tokens[i].text
        if text == "}":
            stray.append((i, i + 1))
            i += 1
            continue
        if text == ";":
            i += 1
            continue
        start = i
        kind = "tail"
        open_brace: Optional[int] = None
        close_brace: Optional[int] = None
        unclosed = False
        brace_depth = 0
        paren_depth = 0
        bracket_depth = 0
        while i < n:
            text = tokens[i].text
            if text in "([":
                if text == "(":
                    paren_depth += 1
                else:
                    bracket_depth += 1
                i += 1
                continue
            if text in ")]":
                if text == ")":
                    paren_depth = max(0, paren_depth - 1)
                else:
                    bracket_depth = max(0, bracket_depth - 1)
                i += 1
                continue
            if text == "{":
                if brace_depth == 0:
                    group_kind = _top_level_body_kind(tokens, start, i)
                    close = index.match[i]
                    if group_kind == "function":
                        open_brace, close_brace = i, close
                        if close < 0:
                            unclosed = True
                            kind = "unclosed"
                            i = n
                            break
                        i = close + 1
                        kind = "function"
                        break
                    if group_kind == "block":
                        if close < 0:
                            unclosed = True
                            kind = "unclosed"
                            i = n
                            break
                        i = close + 1
                        kind = "block"
                        break
                    # type/init body: skip the group and keep looking for ';'
                    if close < 0:
                        unclosed = True
                        kind = "unclosed"
                        i = n
                        break
                    i = close + 1
                    continue
                brace_depth += 1
                i += 1
                continue
            if text == "}":
                if brace_depth > 0:
                    brace_depth -= 1
                    i += 1
                    continue
                break
            if text == ";" and brace_depth == 0 and paren_depth == 0 and bracket_depth == 0:
                i += 1
                kind = "declaration"
                break
            i += 1
        else:
            kind = "tail"
        if i == start:
            i += 1
            continue
        if kind == "tail" and start < i and i == n:
            # A trailing segment without ';' or a function body: malformed tail.
            kind = "tail"
        items.append(TopItem(start, i, kind, open_brace, close_brace, unclosed))
        if unclosed:
            break
    return items, stray


# ---------------------------------------------------------------------------
# pycparser fragment parsing and error coordinates
# ---------------------------------------------------------------------------

def _pycparser():
    from pycparser import c_ast as c, c_parser
    try:
        from pycparser.plyparser import ParseError
    except ModuleNotFoundError:  # pycparser 3 no longer ships the PLY module.
        from pycparser.c_parser import ParseError
    return c, c_parser, ParseError


def _parse_error_offset(error: Any, index: _TokenIndex, default: int = 0) -> int:
    """Recover a source offset from a pycparser exception message/coord."""
    coord = getattr(error, "coord", None)
    if coord is not None:
        line = getattr(coord, "line", None)
        col = getattr(coord, "column", None)
        if line and col:
            return index.offset_of(int(line), int(col))
    text = str(error)
    matches = re.findall(r":(\d+):(\d+):", text)
    if matches:
        line, col = matches[-1]
        return index.offset_of(int(line), int(col))
    return default


def _parse_text(source: str, filename: str = "<c>"):
    _c, c_parser, _ParseError = _pycparser()
    return c_parser.CParser().parse(source, filename=filename)


def _fragment_source(index: _TokenIndex, start: int, end: int, work: Optional[Sequence[str]] = None) -> str:
    text = index.cleaned if work is None else "".join(work)
    line, col = index.coord_of(start)
    return "\n" * (line - 1) + " " * (col - 1) + text[start:end]


def _parse_fragment(index: _TokenIndex, start: int, end: int,
                    work: Optional[Sequence[str]] = None, filename: str = "<c-fragment>"):
    return _parse_text(_fragment_source(index, start, end, work), filename=filename)


def _blank_work(work: List[str], index: _TokenIndex, start_tok: int, end_tok: int) -> bool:
    """Blank token range in a mutable source copy; return True if anything changed."""
    if start_tok >= end_tok:
        return False
    start = index.tokens[start_tok].start
    end = index.tokens[end_tok - 1].end
    changed = False
    for pos in range(start, end):
        if work[pos] not in "\r\n" and work[pos] != " ":
            work[pos] = " "
            changed = True
    return changed


def _gap_dict(index: _TokenIndex, path: str, stage: str, code: str,
              start: int, end: int, message: str, **extra: Any) -> Dict[str, Any]:
    line, col = index.coord_of(start)
    end_line, end_col = index.coord_of(max(end, start))
    gap = {"stage": stage, "code": code, "path": path, "line": line, "col": col,
           "end_line": end_line, "end_col": end_col, "message": message}
    gap.update(extra)
    return gap


def _token_gap(index: _TokenIndex, path: str, start_tok: int, end_tok: int,
               message: str, kind: str) -> Dict[str, Any]:
    start = index.tokens[start_tok].start
    end = index.tokens[max(start_tok, end_tok - 1)].end
    return _gap_dict(index, path, "recovery", "syntax-recovered", start, end, message,
                     kind=kind)


def _diagnostic_from_gap(gap: Dict[str, Any]) -> Dict[str, Any]:
    return {"severity": "warning", "code": "syntax-recovered", "path": gap["path"],
            "line": gap["line"], "col": gap["col"], "end_line": gap["end_line"],
            "end_col": gap["end_col"], "message": gap["message"],
            "stage": gap["stage"], "recoverable": True,
            "gap_kind": gap.get("kind") or gap.get("code")}


def _failed_diagnostic(path: str, line: int, col: int, end_line: int, end_col: int,
                       code: str, message: str) -> Dict[str, Any]:
    return {"severity": "error", "code": code, "path": path, "line": line,
            "col": col, "end_line": end_line, "end_col": end_col,
            "message": message, "stage": "parse"}


def _failed_gap(path: str, code: str, line: int, col: int, end_line: int,
                end_col: int, message: str) -> Dict[str, Any]:
    return {"stage": "parse", "code": code, "path": path, "line": line,
            "col": col, "end_line": end_line, "end_col": end_col,
            "message": message}


# ---------------------------------------------------------------------------
# Function/header recovery records
# ---------------------------------------------------------------------------

@dataclass
class TolerantHeader:
    name: str
    name_tok: int
    open_paren_tok: int
    close_paren_tok: int
    param_ranges: List[Tuple[int, int]]  # token ranges per parameter
    return_tokens: List[int]             # token indices for the return type
    suffix_start_tok: int                # tokens after ')' (attributes / gaps)
    void_params: bool = False


@dataclass
class FuncRecord:
    name: str
    item: Optional[TopItem]
    node: Any = None                     # parsed FuncDef AST (full/repaired)
    header_decl: Any = None              # prototype Decl AST (fallback)
    header: Optional[TolerantHeader] = None
    body_nodes: Optional[List[Tuple[Any, int, int]]] = None  # (AST stmt, open_tok, close_tok)
    body_open_tok: int = -1
    body_close_tok: int = -1
    recovered: bool = False
    header_recovered: bool = False
    parse_error: Optional[str] = None
    header_gap: Optional[Tuple[int, int, str]] = None
    body_gaps: List[Dict[str, Any]] = field(default_factory=list)
    blank_ranges: List[Tuple[int, int]] = field(default_factory=list)

    def is_callable(self) -> bool:
        return self.node is not None or self.header_decl is not None or self.header is not None


@dataclass
class RecoveryArtifacts:
    functions: List[FuncRecord] = field(default_factory=list)
    type_nodes: List[Any] = field(default_factory=list)
    gaps: List[Dict[str, Any]] = field(default_factory=list)
    whole_error: Any = None
    lexical_error: Optional[Dict[str, Any]] = None
    state: str = "ok"


def _is_attribute_suffix(index: _TokenIndex, start_tok: int, end_tok: int) -> bool:
    """Whether tokens after a function ')' are recognised attributes/asm only."""
    tokens = index.tokens
    idx = start_tok
    while idx < end_tok:
        text = tokens[idx].text
        if text not in _ATTRIBUTE_WORDS and text not in ("__attribute__", "__declspec",
                                                         "asm", "__asm__", "__asm"):
            return False
        idx += 1
        groups = 0
        while idx < end_tok and tokens[idx].text == "(":
            close = index.match[idx]
            if close < 0 or close >= end_tok:
                return False
            idx = close + 1
            groups += 1
        if groups == 0:
            return False
    return True


def _strip_header_prefix(index: _TokenIndex, start_tok: int, end_tok: int) -> Tuple[List[int], Optional[Tuple[int, int]]]:
    """Strip leading attributes and storage-class keywords from a header type."""
    tokens = index.tokens
    idx = start_tok
    attr_start: Optional[int] = None
    attr_end: Optional[int] = None
    while idx < end_tok:
        text = tokens[idx].text
        if text in _ATTRIBUTE_WORDS or text in ("__attribute__", "__declspec",
                                                "asm", "__asm__", "__asm"):
            if attr_start is None:
                attr_start = idx
            idx += 1
            groups = 0
            while idx < end_tok and tokens[idx].text == "(":
                close = index.match[idx]
                if close < 0 or close >= end_tok:
                    return [], (attr_start, idx)
                idx = close + 1
                groups += 1
            if groups == 0:
                return [], (attr_start, idx)
            attr_end = idx
            continue
        if text in ("static", "extern", "inline", "__inline", "__inline__", "register",
                    "auto", "_Noreturn"):
            idx += 1
            continue
        break
    attr_span = (attr_start, attr_end) if attr_start is not None and attr_end is not None else None
    return list(range(idx, end_tok)), attr_span


def _tolerant_header(index: _TokenIndex, item: TopItem) -> Optional[TolerantHeader]:
    """Structurally locate ``name(params)`` in a header pycparser rejected."""
    tokens = index.tokens
    start, brace = item.start_tok, item.open_brace_tok
    if brace is None or brace <= start:
        return None
    candidates: List[Tuple[int, int, int]] = []
    depth = 0
    idx = start
    while idx < brace:
        text = tokens[idx].text
        if text in "([{":
            if text == "(" and depth == 0:
                close = index.match[idx]
                if (close > idx and close < brace and idx > start
                        and tokens[idx - 1].kind == "ident"):
                    name = tokens[idx - 1].text
                    if (name not in _KEYWORDS and name not in _NON_FUNCTION_BEFORE_PAREN
                            and idx - 1 > start):
                        candidates.append((idx - 1, idx, close))
            depth += 1
        elif text in ")]}":
            depth = max(0, depth - 1)
        idx += 1
    if not candidates:
        return None
    name_tok, open_tok, close_tok = candidates[-1]
    name = tokens[name_tok].text
    # Known attribute/asm suffixes after the parameter list are tolerated;
    # any unknown suffix could be an unexpanded macro and is rejected.
    if close_tok + 1 < brace and not _is_attribute_suffix(index, close_tok + 1, brace):
        return None
    return_tokens, _attr = _strip_header_prefix(index, start, name_tok)
    if not return_tokens:
        return None
    # Parameter ranges split on top-level commas.
    params: List[Tuple[int, int]] = []
    if open_tok + 1 < close_tok:
        part_start = open_tok + 1
        idx = open_tok + 1
        while idx < close_tok:
            text = tokens[idx].text
            if text in "([{":
                close = index.match[idx]
                if close < 0 or close >= close_tok:
                    return None
                idx = close + 1
                continue
            if text == ",":
                params.append((part_start, idx))
                part_start = idx + 1
            idx += 1
        params.append((part_start, close_tok))
    if len(params) == 1:
        a, b = params[0]
        if b - a == 1 and tokens[a].text == "void":
            return TolerantHeader(name, name_tok, open_tok, close_tok, [], return_tokens,
                                  close_tok + 1, void_params=True)
    return TolerantHeader(name, name_tok, open_tok, close_tok, params, return_tokens,
                          close_tok + 1, void_params=False)


def _tolerant_param(tokens: Sequence[Token], a: int, b: int) -> Tuple[Optional[str], List[int]]:
    """Split a simple C parameter into (name, type token indices)."""
    if a >= b:
        return None, []
    # Drop leading attributes/qualifiers conservatively into the type tokens.
    last_ident: Optional[int] = None
    for idx in range(a, b):
        tok = tokens[idx]
        if tok.kind == "ident" and tok.text not in _KEYWORDS:
            last_ident = idx
    if last_ident is None or last_ident == a:
        return None, list(range(a, b))
    name = tokens[last_ident].text
    type_tokens = [idx for idx in range(a, last_ident)]
    return name, type_tokens


# ---------------------------------------------------------------------------
# Statement repair inside a malformed function
# ---------------------------------------------------------------------------

def _select_statement_range(index: _TokenIndex, ranges: Sequence[Tuple[int, int, str]],
                            open_idx: int, close_idx: int, p: int):
    tokens = index.tokens
    if not ranges:
        return None
    for a, b, kind in ranges:
        if tokens[a].start <= p <= tokens[b - 1].end:
            return a, b, kind
    prev = None
    for a, b, kind in ranges:
        if tokens[a].start > p:
            return prev if prev is not None else (a, b, kind)
        prev = (a, b, kind)
    return ranges[-1]


def _find_bad_region(index: _TokenIndex, body_open: int, body_close: int, p: int,
                     work: Optional[Sequence[str]] = None):
    """Choose the smallest trustworthy statement/group containing an error.

    Descends into nested braces but never descends into a single-statement
    control body (blanking the whole control statement is safer than leaving a
    header without its body).  Case/default groups are removed together so an
    unreadable case guard never silently turns its statements unconditional.
    """
    tokens = index.tokens
    best: Optional[Tuple[int, int]] = None
    for o in range(body_open + 1, body_close):
        if tokens[o].text != "{":
            continue
        c = index.match[o]
        if c < 0 or c > body_close:
            continue
        if tokens[o].start < p <= tokens[c].start:
            if best is None or o > best[0]:
                best = (o, c)
    if best is None:
        if tokens[body_open].start < p <= tokens[body_close].start:
            best = (body_open, body_close)
        else:
            return None
    chain = [best]
    while chain:
        o, c = chain[-1]
        ranges = index.statement_ranges(o, c)
        chosen = _select_statement_range(index, ranges, o, c, p)
        if chosen is not None:
            a, b, kind = chosen
            if kind in ("case", "default"):
                end = b
                for a2, b2, k2 in ranges:
                    if a2 < b:
                        continue
                    if k2 in ("case", "default"):
                        break
                    end = b2
                return a, end
            if work is not None:
                start = tokens[a].start
                end = tokens[b - 1].end
                if all(work[pos] in "\r\n " for pos in range(start, end)):
                    # Already blanked: escalate to the enclosing statement.
                    chosen = None
            if chosen is not None:
                return a, b
        parent = None
        for oo in range(body_open, o):
            if tokens[oo].text != "{":
                continue
            cc = index.match[oo]
            if cc >= c and (parent is None or oo > parent[0]):
                parent = (oo, cc)
        if parent is None:
            return None
        chain.append(parent)
    return None


def _shift_coords(node: Any, delta: int) -> None:
    """Recursively subtract ``delta`` from all AST node lines (wrapper parsing)."""
    if node is None:
        return
    coord = getattr(node, "coord", None)
    if coord is not None and getattr(coord, "line", 0) > 0:
        try:
            coord.line = max(1, int(coord.line) - delta)
        except Exception:
            pass
    children = getattr(node, "children", None)
    if children is None:
        return
    for _name, child in children():
        if isinstance(child, list):
            for item in child:
                if hasattr(item, "children"):
                    _shift_coords(item, delta)
        elif hasattr(child, "children"):
            _shift_coords(child, delta)


def _wrapper_parse(index: _TokenIndex, start_tok: int, end_tok: int):
    """Parse one top-level statement via a synthetic wrapper at original coords."""
    tokens = index.tokens
    start_off = tokens[start_tok].start
    end_off = tokens[end_tok - 1].end
    line, col = tokens[start_tok].line, tokens[start_tok].col
    text = index.cleaned[start_off:end_off]
    source = ("\n" * (line - 1) + "void __recover(void) {\n" + " " * (col - 1)
              + text + "\n}\n")
    tree = _parse_text(source, filename="<c-statement>")
    ext = list(tree.ext)
    if len(ext) != 1:
        return None
    fn = ext[0]
    _c, _cp, _pe = _pycparser()
    if not isinstance(fn, _c.FuncDef):
        return None
    _shift_coords(fn, 1)
    body = getattr(fn, "body", None)
    items = list(getattr(body, "block_items", None) or [])
    return items


def _recover_function(index: _TokenIndex, item: TopItem, path: str,
                      whole_error: Any) -> Tuple[Optional[FuncRecord], List[Dict[str, Any]]]:
    """Recover a malformed top-level function item conservatively."""
    tokens = index.tokens
    body_open, body_close = item.open_brace_tok, item.close_brace_tok
    gaps: List[Dict[str, Any]] = []
    if body_open is None or body_close is None or body_close < 0:
        return None, gaps
    header_end_off = tokens[body_open].start
    item_start_off = tokens[item.start_tok].start
    item_end_off = tokens[item.end_tok - 1].end
    header_decl = None
    tolerant = None
    # 1. Header as a prototype declaration (keeps exact pycparser positions).
    prototype_source = (_fragment_source(index, item_start_off, header_end_off) + ";")
    try:
        proto_tree = _parse_text(prototype_source, filename="<c-header>")
        ext = list(proto_tree.ext)
        _c, _cp, _pe = _pycparser()
        if len(ext) == 1 and isinstance(ext[0], _c.Decl) and isinstance(ext[0].type, _c.FuncDecl):
            header_decl = ext[0]
    except Exception:
        header_decl = None
    if header_decl is None:
        tolerant = _tolerant_header(index, item)
        if tolerant is None:
            gaps.append(_token_gap(index, path, item.start_tok, item.end_tok,
                                   "函数声明无法可靠识别；已保留为局部缺口，未伪造函数",
                                   "unparsed_function"))
            return None, gaps
    header_recovered = tolerant is not None
    header_gap = None
    if header_recovered:
        header_gap = (item.start_tok, body_open, "recover-header")
    # 2. Iterative statement repair when the header itself is pycparser-valid.
    repaired_node = None
    repaired_gaps: List[Dict[str, Any]] = []
    repaired_blank_ranges: List[Tuple[int, int]] = []
    if header_decl is not None:
        work = list(index.cleaned)
        attempts = 0
        ok = False
        while attempts < 80:
            attempts += 1
            try:
                tree = _parse_fragment(index, item_start_off, item_end_off, work=work,
                                       filename="<c-repaired>")
                ext = list(tree.ext)
                _c, _cp, _pe = _pycparser()
                if len(ext) == 1 and isinstance(ext[0], _c.FuncDef):
                    repaired_node = ext[0]
                    ok = True
                break
            except Exception as error:
                p = _parse_error_offset(error, index)
                if p < tokens[body_open].start or p > item_end_off:
                    break
                region = _find_bad_region(index, body_open, body_close, p, work=work)
                if region is None:
                    break
                a, b = region
                if not _blank_work(work, index, a, b):
                    break
                repaired_blank_ranges.append((a, b))
                repaired_gaps.append(_token_gap(
                    index, path, a, b,
                    "该处语句/片段无法解析，已在原位置留空；同一函数内其余语句保留",
                    "unparsed_statement"))
        if not ok:
            repaired_node = None
            repaired_gaps = []
    if repaired_node is not None:
        fn_name = None
        try:
            fn_name = repaired_node.decl.name
        except Exception:
            fn_name = None
        if not fn_name:
            return None, gaps
        record = FuncRecord(
            name=fn_name, item=item, node=repaired_node,
            body_open_tok=body_open, body_close_tok=body_close,
            recovered=True,
            parse_error="局部语法错误；已跳过无法解析的片段，仅保留其余可独立解析的语句",
            blank_ranges=repaired_blank_ranges,
        )
        gaps.extend(repaired_gaps)
        return record, gaps
    # 3. Structural fallback: recover body statements one by one.
    recovered_items: List[Tuple[Any, int, int]] = []
    ranges = index.statement_ranges(body_open, body_close)
    idx = 0
    while idx < len(ranges):
        a, b, kind = ranges[idx]
        if kind in ("case", "default"):
            # Keep the whole case group unreadable together; later cases are
            # still independent entries and can be recovered by the loop.
            end = b
            j = idx + 1
            while j < len(ranges):
                a2, b2, k2 = ranges[j]
                if k2 in ("case", "default"):
                    break
                end = b2
                j += 1
            gaps.append(_token_gap(index, path, a, end,
                                   "case/default 组无法解析；保留为缺口，未把其语句当作无条件执行",
                                   "unparsed_statements"))
            idx = j
            continue
        if kind == "label":
            gaps.append(_token_gap(index, path, a, b, "标签语句无法解析；保留为缺口",
                                   "unparsed_statement"))
            idx += 1
            continue
        try:
            items = _wrapper_parse(index, a, b)
        except Exception:
            items = None
        if items:
            for node in items:
                recovered_items.append((node, a, b))
        else:
            gaps.append(_token_gap(index, path, a, b,
                                   "该语句无法独立解析；保留为缺口，未猜测其操作",
                                   "unparsed_statement"))
        idx += 1
    parse_error = "局部语法错误；仅恢复函数声明与可独立解析的语句"
    if header_recovered:
        parse_error = "函数声明含受限解析器不识别的结构；仅按结构恢复声明与可解析语句"
    record = FuncRecord(
        name=(tolerant.name if tolerant is not None else header_decl.name),
        item=item, node=None, header_decl=header_decl, header=tolerant,
        body_nodes=recovered_items, body_open_tok=body_open, body_close_tok=body_close,
        recovered=True, header_recovered=header_recovered, parse_error=parse_error,
        header_gap=(header_gap[0], header_gap[1], header_gap[2]) if header_gap else None,
    )
    if header_recovered:
        gaps.append(_token_gap(
            index, path, header_gap[0], header_gap[1],
            "函数声明含属性/受限解析器不支持的写法；已按结构恢复名称、参数与函数体",
            "recovered_header"))
    return record, gaps


def _locate_body_tokens(index: _TokenIndex, start_tok: int, name_tok: Optional[int] = None):
    """Locate the body brace pair of a parsed top-level function."""
    tokens = index.tokens
    idx = start_tok
    n = len(tokens)
    if name_tok is None:
        name_tok = start_tok
    # Walk to the opening brace after the parameter list / suffix.
    while idx < n:
        text = tokens[idx].text
        if text == "(":
            close = index.match[idx]
            if close < 0:
                return None
            idx = close + 1
            continue
        if text == "{":
            close = index.match[idx]
            if close < 0:
                return None
            return idx, close
        if text == ";":
            return None
        idx += 1
    return None


def _parse_unit(index: _TokenIndex, path: str) -> Tuple[Optional[Any], Any]:
    """Parse the whole cleaned translation unit; return (tree, error)."""
    try:
        return _parse_text(index.cleaned, filename=path), None
    except Exception as error:
        return None, error


def _recover_lexical(index: _TokenIndex, path: str, lex: LexResult,
                     items: List[TopItem]) -> RecoveryArtifacts:
    """Recover complete items before an untrustworthy lexical error and stop."""
    art = RecoveryArtifacts(lexical_error=lex.errors[0] if lex.errors else None)
    err = lex.errors[0] if lex.errors else None
    error_start = int(err["start"]) if err else 0
    # Items whose tokens end before the lexical error may still be complete.
    complete: List[TopItem] = []
    broken_start_tok: Optional[int] = None
    for pos, item in enumerate(items):
        end_off = index.tokens[item.end_tok - 1].end if item.end_tok > item.start_tok else error_start
        last_text = index.tokens[item.end_tok - 1].text if item.end_tok > item.start_tok else ""
        terminated = item.kind in ("function", "block", "declaration") and last_text in (";", "}")
        if item.unclosed or end_off > error_start or not terminated:
            broken_start_tok = item.start_tok
            break
        complete.append(item)
    for item in complete:
        start = index.tokens[item.start_tok].start
        end = index.tokens[item.end_tok - 1].end
        try:
            tree = _parse_fragment(index, start, end, filename=path)
        except Exception as error:
            if item.kind == "function":
                record, gaps = _recover_function(index, item, path, error)
                art.gaps.extend(gaps)
                if record is not None:
                    art.functions.append(record)
                elif not gaps:
                    art.gaps.append(_token_gap(index, path, item.start_tok, item.end_tok,
                                               "顶层函数无法恢复；已保留为缺口",
                                               "unparsed_function"))
            else:
                art.gaps.append(_token_gap(index, path, item.start_tok, item.end_tok,
                                           "该顶层片段无法解析；已保留为局部缺口",
                                           "unparsed_segment"))
            continue
        _collect_ext(art, tree, item, path, index)
    if err:
        if broken_start_tok is not None:
            gstart = index.tokens[broken_start_tok].start
        else:
            gstart = error_start
        message = str(err.get("message") or "词法边界不可信")
        art.gaps.append(_gap_dict(index, path, "recovery", "syntax-recovered", gstart,
                                  len(index.cleaned),
                                  f"{message}；从该处起停止恢复，未猜测后续边界",
                                  kind=str(err.get("kind") or "lexical_error")))
    art.state = "partial" if (art.functions or art.type_nodes) else "failed"
    return art


def _collect_ext(art: RecoveryArtifacts, tree: Any, item: Optional[TopItem],
                 path: str, index: _TokenIndex) -> None:
    _c, _cp, _pe = _pycparser()
    ext = list(getattr(tree, "ext", None) or [])
    # Map FuncDef nodes to the supplied item when it is a function item.
    fn = None
    others = []
    for node in ext:
        if isinstance(node, _c.FuncDef):
            fn = node
        else:
            others.append(node)
    art.type_nodes.extend(others)
    if fn is not None:
        _append_func_record(art, fn, item, index)
    elif item is not None and item.kind == "function":
        # A fragment expected to be a function parsed as something else.
        art.gaps.append(_token_gap(index, path, item.start_tok, item.end_tok,
                                   "顶层函数片段未解析为函数定义；已保留为缺口",
                                   "unparsed_function"))


def _append_func_record(art: RecoveryArtifacts, node: Any, item: Optional[TopItem],
                        index: _TokenIndex) -> None:
    body_open = body_close = -1
    if item is not None and item.open_brace_tok is not None:
        body_open, body_close = item.open_brace_tok, item.close_brace_tok
    name = getattr(getattr(node, "decl", None), "name", None) or ""
    if (body_open < 0 or body_close < 0) and item is not None:
        located = _locate_body_tokens(index, item.start_tok)
        if located:
            body_open, body_close = located
    art.functions.append(FuncRecord(
        name=name, item=item, node=node, body_open_tok=body_open,
        body_close_tok=body_close if body_close is not None else -1,
        recovered=False,
    ))


def _recover_after_parse_error(index: _TokenIndex, path: str, whole_error: Any,
                               items: List[TopItem]) -> RecoveryArtifacts:
    art = RecoveryArtifacts(whole_error=whole_error)
    for item in items:
        start = index.tokens[item.start_tok].start
        end = index.tokens[item.end_tok - 1].end
        if item.unclosed:
            # Unclosed brace/group: boundaries after it are untrustworthy.
            art.gaps.append(_token_gap(
                index, path, item.start_tok, item.end_tok,
                "花括号未闭合，后续边界不可信；已停止恢复，未猜测后续函数",
                "unclosed_brace"))
            break
        try:
            tree = _parse_fragment(index, start, end, filename=path)
        except Exception as error:
            if item.kind == "function":
                record, gaps = _recover_function(index, item, path, error)
                art.gaps.extend(gaps)
                if record is not None:
                    art.functions.append(record)
                else:
                    # Keep a gap for the unparsed function as a whole when the
                    # helper already emitted a specific gap; otherwise add one.
                    if not gaps:
                        art.gaps.append(_token_gap(index, path, item.start_tok,
                                                   item.end_tok,
                                                   "顶层函数无法恢复；已保留为缺口，未伪造声明",
                                                   "unparsed_function"))
            else:
                art.gaps.append(_token_gap(
                    index, path, item.start_tok, item.end_tok,
                    "该顶层片段无法解析；已保留为局部缺口，未伪造声明",
                    "unparsed_segment"))
            continue
        _collect_ext(art, tree, item, path, index)
    art.state = "partial" if (art.functions or art.type_nodes) else "failed"
    if art.gaps:
        art.gaps.sort(key=lambda g: (g.get("line", 1), g.get("col", 1), g.get("end_line", 1)))
    return art


def _recover_whole_success(index: _TokenIndex, tree: Any) -> RecoveryArtifacts:
    """Build records/type nodes from a fully parsed translation unit."""
    _c, _cp, _pe = _pycparser()
    art = RecoveryArtifacts(state="ok")
    func_nodes = [n for n in tree.ext if isinstance(n, _c.FuncDef)]
    other_nodes = [n for n in tree.ext if not isinstance(n, _c.FuncDef)]
    art.type_nodes.extend(other_nodes)
    items, _stray = _split_top_level(index)
    fn_items = [it for it in items if it.kind == "function"]
    used = set()
    next_idx = 0
    for node in func_nodes:
        name = getattr(getattr(node, "decl", None), "name", None) or ""
        name_off = index.node_start(node)
        matched: Optional[TopItem] = None
        # Prefer a sequential item whose header contains the parsed function
        # name; fall back to containment by source offset.
        for j in range(next_idx, len(fn_items)):
            it = fn_items[j]
            if it in used:
                continue
            start_off = index.tokens[it.start_tok].start
            end_off = index.tokens[it.end_tok - 1].end
            if name_off is not None and start_off <= name_off <= end_off:
                matched = it
                used.add(it)
                next_idx = j + 1
                break
        if matched is None:
            for j, it in enumerate(fn_items):
                if it not in used:
                    matched = it
                    used.add(it)
                    next_idx = j + 1
                    break
        body_open = body_close = -1
        if matched is not None and matched.open_brace_tok is not None:
            body_open, body_close = matched.open_brace_tok, matched.close_brace_tok
        else:
            # Locate body tokens from the declarator name token.
            name_tok = index.token_at(name_off) if name_off is not None else None
            if name_tok is not None:
                located = _locate_body_tokens(index, name_tok)
                if located:
                    body_open, body_close = located
        art.functions.append(FuncRecord(
            name=name, item=matched, node=node, body_open_tok=body_open,
            body_close_tok=body_close if body_close is not None else -1,
            recovered=False))
    return art


# ---------------------------------------------------------------------------
# Exact source extents for pycparser nodes (start coords only in its AST)
# ---------------------------------------------------------------------------

_UNARY_PREFIX_OPS = {"!", "~", "-", "+", "*", "&", "++", "--", "__extension__"}
_UNARY_POSTFIX = {"p++": "++", "p--": "--"}


class ExtentResolver:
    """Resolve token extents for pycparser expressions and statements."""

    def __init__(self, index: _TokenIndex):
        self.index = index
        self.tokens = index.tokens
        self.match = index.match

    # -- helpers ---------------------------------------------------------
    def _tok_start(self, node: Any) -> Optional[int]:
        return self.index.node_tok(node)

    def _expand_parens(self, start: int, end: int, lo: int, hi: int) -> Tuple[int, int]:
        while start - 1 >= lo and end < hi:
            open_idx = start - 1
            if self.tokens[open_idx].text != "(":
                break
            if self.match[open_idx] != end:
                break
            start, end = open_idx, end + 1
        return start, end

    def _span_offsets(self, extent: Optional[Tuple[int, int]]) -> Optional[Tuple[int, int]]:
        if extent is None:
            return None
        a, b = extent
        if a < 0 or b <= a or b > len(self.tokens):
            return None
        return self.tokens[a].start, self.tokens[b - 1].end

    def text(self, extent: Optional[Tuple[int, int]]) -> str:
        offsets = self._span_offsets(extent)
        if offsets is None:
            return ""
        return self.index.cleaned[offsets[0]:offsets[1]]

    def to_span(self, extent: Optional[Tuple[int, int]]) -> Span:
        offsets = self._span_offsets(extent)
        if offsets is None:
            return Span()
        return self.index.span(offsets[0], offsets[1])

    def _split_commas(self, open_tok: int, close_tok: int) -> List[Tuple[int, int]]:
        parts: List[Tuple[int, int]] = []
        part_start = open_tok + 1
        idx = open_tok + 1
        while idx < close_tok:
            text = self.tokens[idx].text
            if text in "([{":
                close = self.match[idx]
                if close < 0 or close >= close_tok:
                    return []
                idx = close + 1
                continue
            if text == ",":
                parts.append((part_start, idx))
                part_start = idx + 1
            idx += 1
        if part_start < close_tok or parts:
            parts.append((part_start, close_tok))
        return parts

    # -- expressions -----------------------------------------------------
    def expr_extent(self, node: Any, lo: int, hi: int) -> Optional[Tuple[int, int]]:
        if node is None:
            return None
        _c, _cp, _pe = _pycparser()
        extent: Optional[Tuple[int, int]] = None
        if isinstance(node, _c.ID):
            tok = self._tok_start(node)
            if tok is not None:
                extent = (tok, tok + 1)
        elif isinstance(node, _c.Constant):
            tok = self._tok_start(node)
            if tok is None:
                return None
            end = tok + 1
            # C string literal prefixes (L"...", u8"...") and adjacent
            # concatenated string tokens form one literal token sequence.
            if (tok > lo and self.tokens[tok - 1].kind == "ident"
                    and self.tokens[tok - 1].text in ("L", "u", "U", "u8")
                    and self.tokens[tok - 1].end == self.tokens[tok].start):
                tok -= 1
            while end < hi and self.tokens[end].kind == "string" and self.tokens[end - 1].kind == "string":
                end += 1
            extent = (tok, end)
        elif isinstance(node, _c.UnaryOp):
            op = node.op or ""
            if op in ("sizeof", "_Alignof"):
                tok = self._tok_start(node)
                start_tok = tok
                if start_tok is None or self.tokens[start_tok].text not in ("sizeof", "_Alignof"):
                    # Find the nearest sizeof-like token before the operand.
                    child = node.expr
                    child_ext = self.expr_extent(child, lo, hi) if child is not None else None
                    operand_start = child_ext[0] if child_ext else None
                    if operand_start is None:
                        return None
                    for j in range(operand_start - 1, lo - 1, -1):
                        if self.tokens[j].text in ("sizeof", "_Alignof"):
                            start_tok = j
                            break
                    if start_tok is None:
                        return None
                child = node.expr
                if child is not None and isinstance(child, _c.Typename):
                    idx = start_tok + 1
                    if idx < hi and self.tokens[idx].text == "(":
                        close = self.match[idx]
                        if close < 0 or close >= hi:
                            return None
                        extent = (start_tok, close + 1)
                    else:
                        return None
                else:
                    child_ext = self.expr_extent(child, start_tok + 1, hi)
                    if child_ext is None:
                        return None
                    extent = (start_tok, child_ext[1])
            elif op in _UNARY_POSTFIX:
                child_ext = self.expr_extent(node.expr, lo, hi)
                if child_ext is None:
                    return None
                post = self.tokens[child_ext[1]] if child_ext[1] < hi else None
                if post is None or post.text != _UNARY_POSTFIX[op]:
                    # Sometimes pycparser exposes the operator differently.
                    end = child_ext[1]
                    if end < hi and self.tokens[end].text in ("++", "--"):
                        end += 1
                    extent = (child_ext[0], end)
                else:
                    extent = (child_ext[0], child_ext[1] + 1)
            elif op in _UNARY_PREFIX_OPS:
                # pycparser points at the operand, not at the prefix operator.
                child_ext = self.expr_extent(node.expr, lo, hi)
                if child_ext is None:
                    return None
                op_idx = child_ext[0] - 1
                if op_idx >= lo and self.tokens[op_idx].text == op:
                    extent = (op_idx, child_ext[1])
                else:
                    extent = (child_ext[0], child_ext[1])
            else:
                child_ext = self.expr_extent(node.expr, lo, hi)
                if child_ext is None:
                    return None
                extent = (child_ext[0], child_ext[1])
        elif isinstance(node, _c.BinaryOp):
            left = self.expr_extent(node.left, lo, hi)
            right = self.expr_extent(node.right, lo, hi)
            if left is None or right is None:
                return None
            if left[0] <= right[0]:
                extent = (left[0], right[1])
            else:
                extent = (right[0], left[1])
        elif isinstance(node, _c.TernaryOp):
            cond = self.expr_extent(node.cond, lo, hi)
            if cond is None:
                return None
            q = cond[1]
            if q >= hi or self.tokens[q].text != "?":
                return None
            depth = 0
            colon = None
            idx = q + 1
            while idx < hi:
                text = self.tokens[idx].text
                if text in "([{":
                    close = self.match[idx]
                    if close < 0 or close >= hi:
                        return None
                    idx = close + 1
                    continue
                if text == "?":
                    depth += 1
                elif text == ":":
                    if depth == 0:
                        colon = idx
                        break
                    depth -= 1
                idx += 1
            if colon is None:
                return None
            yes = self.expr_extent(node.iftrue, q + 1, colon) if node.iftrue is not None else None
            no = self.expr_extent(node.iffalse, colon + 1, hi) if node.iffalse is not None else None
            end = no[1] if no is not None else colon + 1
            extent = (cond[0], end)
        elif isinstance(node, _c.Assignment):
            left = self.expr_extent(node.lvalue, lo, hi)
            if left is None:
                return None
            op_idx = left[1]
            if op_idx >= hi:
                return None
            right = self.expr_extent(node.rvalue, op_idx + 1, hi)
            if right is None:
                return None
            extent = (left[0], right[1])
        elif isinstance(node, _c.FuncCall):
            callee = self.expr_extent(node.name, lo, hi)
            if callee is None:
                return None
            open_idx = callee[1]
            while open_idx < hi and self.tokens[open_idx].text != "(":
                open_idx += 1
            if open_idx >= hi:
                return None
            close = self.match[open_idx]
            if close < 0 or close >= hi:
                return None
            extent = (callee[0], close + 1)
        elif isinstance(node, _c.StructRef):
            base = self.expr_extent(node.name, lo, hi)
            if base is None:
                return None
            field_tok = self._tok_start(node.field)
            if field_tok is None:
                # Locate the field after the base.
                idx = base[1]
                while idx < hi and self.tokens[idx].text not in (".", "->"):
                    idx += 1
                if idx + 1 >= hi or self.tokens[idx + 1].kind != "ident":
                    return None
                field_tok = idx + 1
            extent = (base[0], field_tok + 1)
        elif isinstance(node, _c.ArrayRef):
            base = self.expr_extent(node.name, lo, hi)
            if base is None:
                return None
            open_idx = base[1]
            if open_idx >= hi or self.tokens[open_idx].text != "[":
                return None
            close = self.match[open_idx]
            if close < 0 or close >= hi:
                return None
            extent = (base[0], close + 1)
        elif isinstance(node, _c.Cast):
            tok = self._tok_start(node)
            if tok is None or tok >= hi or self.tokens[tok].text != "(":
                return None
            type_close = self.match[tok]
            if type_close < 0 or type_close >= hi:
                return None
            expr = self.expr_extent(node.expr, type_close + 1, hi)
            if expr is None:
                return None
            extent = (tok, expr[1])
        elif isinstance(node, _c.ExprList):
            exprs = list(node.exprs or [])
            if not exprs:
                return None
            first = self.expr_extent(exprs[0], lo, hi)
            last = self.expr_extent(exprs[-1], lo, hi)
            if first is None or last is None:
                return None
            extent = (first[0], last[1])
        elif isinstance(node, _c.InitList):
            tok = self._tok_start(node)
            if tok is None:
                tok = lo
            idx = tok
            while idx < hi and self.tokens[idx].text != "{":
                idx += 1
            if idx >= hi:
                return None
            close = self.match[idx]
            if close < 0 or close >= hi:
                return None
            extent = (idx, close + 1)
        elif isinstance(node, _c.CompoundLiteral):
            # No coordinates on CompoundLiteral; locate `(type){...}`.
            idx = lo
            while idx < hi and self.tokens[idx].text != "{":
                idx += 1
            if idx >= hi:
                return None
            close = self.match[idx]
            if close < 0 or close >= hi:
                return None
            open_paren = idx - 1
            depth = 0
            while open_paren >= lo:
                text = self.tokens[open_paren].text
                if text == ")":
                    depth += 1
                elif text == "(":
                    if depth == 0:
                        break
                    depth -= 1
                open_paren -= 1
            if open_paren < lo:
                return None
            extent = (open_paren, close + 1)
        elif isinstance(node, _c.NamedInitializer):
            return self.expr_extent(node.expr, lo, hi)
        else:
            tok = self._tok_start(node)
            if tok is None:
                return None
            extent = (tok, tok + 1)
        if extent is None:
            return None
        if extent[0] < lo:
            extent = (lo, extent[1])
        if extent[1] > hi:
            extent = (extent[0], hi)
        return self._expand_parens(extent[0], extent[1], lo, hi)

    # -- statements ------------------------------------------------------
    def stmt_extent(self, node: Any, open_tok: Optional[int] = None,
                    start_tok: Optional[int] = None) -> Optional[Tuple[int, int]]:
        _c, _cp, _pe = _pycparser()
        if node is None:
            return None
        if isinstance(node, _c.Compound):
            if open_tok is None:
                return None
            close = self.match[open_tok]
            if close < 0:
                return None
            return open_tok, close + 1
        tok = self.index.node_tok(node)
        if tok is None:
            tok = start_tok
        if tok is None:
            return None
        end = self.index.stmt_end(tok)
        return tok, end


# ---------------------------------------------------------------------------
# Type environment (structs, fields, local typedefs/aliases, callbacks)
# ---------------------------------------------------------------------------

_SCALAR_KINDS = {
    "unsigned": ("unsigned", "num"),
    "unsigned int": ("unsigned", "num"),
    "_Bool": ("_Bool", "bool"),
    "void": ("void", "void"),
}


class _TypeEnv:
    """File-local type facts collected from all trustworthy declarations."""

    def __init__(self, index: _TokenIndex, extents: ExtentResolver,
                 type_nodes: Sequence[Any]):
        self.index = index
        self.extents = extents
        self.types: Dict[str, TypeModel] = {}
        self.tag_aliases: Dict[str, str] = {}
        self.rule_aliases: set = set()
        self.aliases: Dict[str, Tuple[str, str]] = {}
        self.global_names: set = set()
        self.struct_descs: List[Tuple[str, Any, Any]] = []
        self.type_spans: Dict[str, Span] = {}
        self._collect(type_nodes)

    # -- helpers ---------------------------------------------------------
    @staticmethod
    def _struct_of(node: Any) -> Any:
        _c, _cp, _pe = _pycparser()
        typ = getattr(node, "type", node)
        if isinstance(typ, _c.TypeDecl):
            typ = typ.type
        if isinstance(typ, _c.Struct):
            return typ
        return None

    def _type_span(self, node: Any, struct: Any) -> Span:
        _c, _cp, _pe = _pycparser()
        tokens = self.index.tokens
        start_tok = None
        # Prefer the typedef keyword / struct keyword start.
        if isinstance(node, _c.Typedef):
            start_tok = self.index.node_tok(node)
        if start_tok is None:
            st_tok = self.index.node_tok(struct)
            if st_tok is not None:
                start_tok = st_tok
                for j in range(st_tok, max(-1, st_tok - 3), -1):
                    if tokens[j].text in ("struct", "union", "enum"):
                        start_tok = j
                        break
        if start_tok is None:
            start_tok = self.index.node_tok(node)
        if start_tok is None:
            return Span()
        # Find the closing brace, then the terminating ';'.
        idx = start_tok
        close = -1
        while idx < len(tokens):
            if tokens[idx].text == "{":
                close = self.index.match[idx]
                break
            if tokens[idx].text == ";":
                break
            idx += 1
        end_tok = start_tok + 1
        if close >= 0:
            end_tok = close + 1
            j = close + 1
            while j < len(tokens) and tokens[j].text != ";":
                if tokens[j].text in ("{", "("):
                    c2 = self.index.match[j]
                    if c2 < 0:
                        break
                    j = c2 + 1
                    continue
                j += 1
            if j < len(tokens) and tokens[j].text == ";":
                end_tok = j + 1
        else:
            end = self.index.stmt_end(start_tok)
            end_tok = max(start_tok + 1, end)
        return self.index.span(tokens[start_tok].start, tokens[end_tok - 1].end)

    def _collect(self, type_nodes: Sequence[Any]) -> None:
        _c, _cp, _pe = _pycparser()
        typedefs: List[Any] = []
        for node in type_nodes:
            if isinstance(node, _c.Typedef):
                typedefs.append(node)
                struct = self._struct_of(node)
                if struct is not None and getattr(struct, "decls", None):
                    key = node.name
                    if key and key not in self.types:
                        span = self._type_span(node, struct)
                        self.types[key] = TypeModel(key, [], span, "c")
                        self.type_spans[key] = span
                        self.struct_descs.append((key, struct, node))
                        tag = getattr(struct, "name", None)
                        if tag:
                            self.tag_aliases.setdefault(tag, key)
            elif isinstance(node, _c.Decl):
                struct = self._struct_of(node)
                if struct is not None and getattr(struct, "name", None) and getattr(struct, "decls", None):
                    key = struct.name
                    if key not in self.types:
                        span = self._type_span(node, struct)
                        self.types[key] = TypeModel(key, [], span, "c")
                        self.type_spans[key] = span
                        self.struct_descs.append((key, struct, node))
                        self.tag_aliases.setdefault(key, key)
                # Global variable names (not function prototypes/typedefs).
                if getattr(node, "name", None):
                    typ = node.type
                    is_func = isinstance(typ, _c.FuncDecl) or (
                        isinstance(typ, _c.TypeDecl) and isinstance(typ.type, _c.FuncDecl))
                    if not is_func:
                        self.global_names.add(node.name)
        # Valid callback typedefs: unsigned (*Name)(unsigned) and close forms.
        for node in typedefs:
            if not node.name:
                continue
            if self._callback_valid(node.type):
                self.rule_aliases.add(node.name)
        # Alias resolution (scalar, struct, callback names, pointer-to-struct).
        pending = {}
        for node in typedefs:
            if not node.name or node.name in self.rule_aliases:
                continue
            pending[node.name] = node
        for _ in range(12):
            changed = False
            for name, node in pending.items():
                if name in self.aliases:
                    continue
                resolved = self._resolve_alias_type(node.type, node)
                if resolved is not None:
                    self.aliases[name] = resolved
                    changed = True
            if not changed:
                break

    def _scalar(self, node: Any) -> Optional[str]:
        _c, _cp, _pe = _pycparser()
        if isinstance(node, _c.TypeDecl) and not node.quals and isinstance(node.type, _c.IdentifierType):
            raw = " ".join(node.type.names)
            pair = _SCALAR_KINDS.get(raw)
            return pair[1] if pair else None
        return None

    def _callback_valid(self, node: Any) -> bool:
        _c, _cp, _pe = _pycparser()
        if not isinstance(node, _c.PtrDecl) or node.quals:
            return False
        inner = node.type
        if not isinstance(inner, _c.FuncDecl):
            return False
        if self._scalar(inner.type) != "num":
            return False
        args = inner.args.params if inner.args else []
        if len(args) != 1 or isinstance(args[0], _c.EllipsisParam):
            return False
        arg = args[0]
        atype = getattr(arg, "type", None)
        return atype is not None and self._scalar(atype) == "num"

    def _resolve_alias_type(self, typ: Any, node: Any) -> Optional[Tuple[str, str]]:
        _c, _cp, _pe = _pycparser()
        if isinstance(typ, _c.TypeDecl):
            inner = typ.type
            if isinstance(inner, _c.IdentifierType):
                if typ.quals:
                    return None
                raw = " ".join(inner.names)
                if raw in _SCALAR_KINDS:
                    return (raw, _SCALAR_KINDS[raw][1])
                if raw in self.rule_aliases:
                    return (raw, "rule")
                if raw in self.types:
                    return (raw, "obj")
                if raw in self.tag_aliases:
                    return (self.tag_aliases[raw], "obj")
                if raw in self.aliases:
                    return self.aliases[raw]
                return None
            if isinstance(inner, _c.Struct):
                tag = inner.name or ""
                if node.name in self.types:
                    return (node.name, "obj")
                if tag in self.types:
                    return (tag, "obj")
                if tag in self.tag_aliases:
                    return (self.tag_aliases[tag], "obj")
                return None
            return None
        if isinstance(typ, _c.PtrDecl):
            inner = typ.type
            if isinstance(inner, _c.FuncDecl):
                if self._callback_valid(typ):
                    return (node.name, "rule")
                return None
            if isinstance(inner, _c.TypeDecl):
                base = inner.type
                if isinstance(base, _c.IdentifierType) and not inner.quals:
                    raw = " ".join(base.names)
                    if raw in self.types:
                        return (raw, "obj")
                    if raw in self.tag_aliases:
                        return (self.tag_aliases[raw], "obj")
                    if raw in self.aliases and self.aliases[raw][1] == "obj":
                        return self.aliases[raw]
                    if raw in _SCALAR_KINDS:
                        return None  # pointer to scalar stays unknown
                    if raw in self.rule_aliases:
                        return None
                if isinstance(base, _c.Struct):
                    tag = base.name or ""
                    if tag in self.types:
                        return (tag, "obj")
                    if tag in self.tag_aliases:
                        return (self.tag_aliases[tag], "obj")
            return None
        return None

    def fill_fields(self, conv: "_Converter") -> None:
        _c, _cp, _pe = _pycparser()
        for key, struct, _node in self.struct_descs:
            typ = self.types[key]
            fields: List[FieldModel] = []
            for decl in getattr(struct, "decls", None) or []:
                if not isinstance(decl, _c.Decl) or not decl.name:
                    continue
                tname, tkind = conv.type_info(decl.type)
                field_kind = tkind if tkind in ("num", "bool") else "unknown"
                tok = self.index.node_tok(decl)
                a = tok if tok is not None else self.index.node_tok(struct)
                b = None
                if a is not None:
                    b = self.index.stmt_end(a)
                fspan = (self.index.span(self.index.tokens[a].start,
                                         self.index.tokens[max(a, b - 1)].end)
                         if a is not None and b is not None and b > a else Span())
                fields.append(FieldModel(decl.name, tname, field_kind, fspan))
            typ.fields = fields


# ---------------------------------------------------------------------------
# pycparser AST -> restricted IR (numeric semantics preserved)
# ---------------------------------------------------------------------------

class _Unsupported(Exception):
    pass


class _Converter:
    def __init__(self, index: _TokenIndex, extents: ExtentResolver,
                 type_env: _TypeEnv, path: str):
        self.index = index
        self.extents = extents
        self.tokens = index.tokens
        self.match = index.match
        self.types = type_env.types
        self.tag_aliases = type_env.tag_aliases
        self.rule_aliases = set(type_env.rule_aliases)
        self.aliases = type_env.aliases
        self.path = path
        self.diagnostics: List[Dict[str, Any]] = []
        self._warned: set = set()
        self.blank_tokens: set = set()

    # -- diagnostics -----------------------------------------------------
    def _fallback_span(self, node: Any) -> Span:
        tok = self.index.node_tok(node)
        if tok is not None:
            return self.index.span(self.tokens[tok].start, self.tokens[tok].end)
        coord = getattr(node, "coord", None)
        line = getattr(coord, "line", 1) or 1
        col = getattr(coord, "column", 1) or 1
        return Span(line, col, line, col, 0, 0)

    def warn_unmodeled(self, span: Span, message: str) -> None:
        key = (span.start_line, span.start_col, message)
        if key in self._warned:
            return
        self._warned.add(key)
        self.diagnostics.append({
            "severity": "warning", "code": "c-unmodeled", "path": self.path,
            "line": span.start_line, "col": span.start_col,
            "end_line": span.end_line, "end_col": span.end_col,
            "message": message, "recoverable": False, "model_limited": True,
        })

    def warn_unsupported_span(self, span: Span, message: str) -> None:
        self.warn_unmodeled(span, message)

    # -- types -----------------------------------------------------------
    def type_info(self, node: Any) -> Tuple[str, str]:
        _c, _cp, _pe = _pycparser()
        if isinstance(node, _c.TypeDecl):
            if node.quals:
                return "", "unknown"
            inner = node.type
            if isinstance(inner, _c.IdentifierType):
                raw = " ".join(inner.names)
                if raw in _SCALAR_KINDS:
                    return _SCALAR_KINDS[raw]
                if raw in self.rule_aliases:
                    return raw, "rule"
                if raw in self.types:
                    return raw, "obj"
                if raw in self.tag_aliases:
                    return self.tag_aliases[raw], "obj"
                if raw in self.aliases:
                    target, kind = self.aliases[raw]
                    if kind == "obj":
                        return target, "obj"
                    return raw, kind
                return raw, "unknown"
            if isinstance(inner, _c.Struct):
                tag = inner.name or ""
                if tag in self.types:
                    return tag, "obj"
                if tag in self.tag_aliases:
                    return self.tag_aliases[tag], "obj"
                return ("struct " + tag).strip(), "unknown"
            if isinstance(inner, _c.Enum):
                tag = inner.name or ""
                return ("enum " + tag).strip(), "unknown"
            return "", "unknown"
        if isinstance(node, _c.PtrDecl):
            inner = node.type
            if isinstance(inner, _c.FuncDecl):
                args = inner.args.params if inner.args else []
                ret_name, ret_kind = self.type_info(inner.type)
                if ret_kind != "num" or len(args) != 1:
                    return "", "unknown"
                arg = args[0]
                atype = getattr(arg, "type", None)
                if atype is not None and self.type_info(atype)[1] == "num":
                    return "Rule", "rule"
                return "", "unknown"
            if isinstance(inner, _c.TypeDecl):
                base = inner.type
                if isinstance(base, _c.IdentifierType) and not inner.quals:
                    raw = " ".join(base.names)
                    if raw in self.types:
                        return raw, "obj"
                    if raw in self.tag_aliases:
                        return self.tag_aliases[raw], "obj"
                    if raw in self.aliases and self.aliases[raw][1] == "obj":
                        return self.aliases[raw][0], "obj"
                if isinstance(base, _c.Struct):
                    tag = base.name or ""
                    if tag in self.types:
                        return tag, "obj"
                    if tag in self.tag_aliases:
                        return self.tag_aliases[tag], "obj"
            return "", "unknown"
        if isinstance(node, _c.Struct):
            tag = node.name or ""
            if tag in self.types:
                return tag, "obj"
            if tag in self.tag_aliases:
                return self.tag_aliases[tag], "obj"
            return ("struct " + tag).strip(), "unknown"
        return "", "unknown"

    # -- expressions -----------------------------------------------------
    def expr(self, node: Any, lo: int, hi: int) -> Expr:
        _c, _cp, _pe = _pycparser()
        extent = self.extents.expr_extent(node, lo, hi)
        sp = self.extents.to_span(extent) if extent is not None else self._fallback_span(node)
        if node is None:
            return unknown_expr("缺少表达式", sp)
        if isinstance(node, _c.Constant):
            if node.type in ("int", "unsigned int", "long int", "unsigned long int",
                             "long long int", "unsigned long long int"):
                raw = node.value.strip()
                raw = re.sub(r"[uUlL]+$", "", raw)
                try:
                    if raw.lower().startswith("0x"):
                        val = int(raw, 16)
                    elif re.fullmatch(r"0[0-7]+", raw):
                        val = int(raw, 8)
                    elif re.fullmatch(r"0[0-9]+", raw):
                        self.warn_unmodeled(sp, f"非法八进制常量 {node.value}")
                        return unknown_expr(f"无法解析整数常量 {node.value}", sp)
                    else:
                        val = int(raw, 10)
                except ValueError:
                    self.warn_unmodeled(sp, f"无法解析整数常量 {node.value}")
                    return unknown_expr(f"无法解析整数常量 {node.value}", sp)
                return const(val, sp)
            self.warn_unmodeled(sp, f"未建模的常量类型 {node.type}")
            return unknown_expr(f"未建模的常量类型 {node.type}", sp)
        if isinstance(node, _c.ID):
            return name_ident(node.name, sp)
        if isinstance(node, _c.BinaryOp):
            op = node.op
            if op in ("+", "-", "*"):
                return Expr("binop", sp, op=op, args=(self.expr(node.left, lo, hi),
                                                      self.expr(node.right, lo, hi)))
            if op in ("==", "!=", "<", "<=", ">", ">="):
                return Expr("compare", sp, op=op, args=(self.expr(node.left, lo, hi),
                                                        self.expr(node.right, lo, hi)))
            if op in ("&&", "||"):
                return Expr("boolop", sp, op=("and" if op == "&&" else "or"),
                            args=(self.expr(node.left, lo, hi), self.expr(node.right, lo, hi)))
            self.warn_unmodeled(sp, f"未建模的二元运算 {op}；对应表达式保留为未知")
            return unknown_expr(f"未建模的二元运算 {op}", sp)
        if isinstance(node, _c.UnaryOp):
            if node.op == "-":
                return Expr("unary", sp, op="-", args=(self.expr(node.expr, lo, hi),))
            if node.op == "!":
                return Expr("unary", sp, op="not", args=(self.expr(node.expr, lo, hi),))
            if node.op == "+":
                return self.expr(node.expr, lo, hi)
            self.warn_unmodeled(sp, f"未建模的一元运算 {node.op}；对应表达式保留为未知")
            return unknown_expr(f"未建模的一元运算 {node.op}", sp)
        if isinstance(node, _c.TernaryOp):
            cond_ext = self.extents.expr_extent(node.cond, lo, hi)
            if cond_ext is None:
                return unknown_expr("无法定位三目条件", sp)
            q = cond_ext[1]
            colon = None
            depth = 0
            idx = q + 1 if q < hi and self.tokens[q].text == "?" else q
            while idx < hi:
                text = self.tokens[idx].text
                if text in "([{":
                    c2 = self.match[idx]
                    if c2 < 0 or c2 >= hi:
                        break
                    idx = c2 + 1
                    continue
                if text == "?":
                    depth += 1
                elif text == ":":
                    if depth == 0:
                        colon = idx
                        break
                    depth -= 1
                idx += 1
            if colon is None:
                self.warn_unmodeled(sp, "无法定位三目运算分支")
                return unknown_expr("未建模的三目表达式", sp)
            return Expr("ifexp", sp, args=(self.expr(node.cond, lo, hi),
                                           self.expr(node.iftrue, q + 1, colon),
                                           self.expr(node.iffalse, colon + 1, hi)))
        if isinstance(node, _c.FuncCall):
            callee_ext = self.extents.expr_extent(node.name, lo, hi)
            args = node.args.exprs if node.args is not None else []
            arg_extents = self._call_arg_extents(callee_ext, lo, hi)
            out_args = []
            for idx, arg in enumerate(args):
                a, b = arg_extents[idx] if idx < len(arg_extents) else (lo, hi)
                out_args.append(self.expr(arg, a, b))
            return Expr("call", sp, func=self.expr(node.name, lo, hi), args=tuple(out_args))
        if isinstance(node, _c.Cast):
            # The numeric subset has no representation change; read through the
            # operand while preserving its own expression location.
            tok = self.index.node_tok(node)
            expr_lo = lo
            if tok is not None and tok < hi and self.tokens[tok].text == "(":
                close = self.match[tok]
                if close >= 0 and close < hi:
                    expr_lo = close + 1
            return self.expr(node.expr, expr_lo, hi)
        if isinstance(node, _c.StructRef):
            if node.type in (".", "->") and isinstance(node.name, _c.ID):
                return Expr("attr", sp, args=(self.expr(node.name, lo, hi),),
                            attr=node.field.name)
            self.warn_unmodeled(sp, "仅支持单层字段读取 p->field / p.field；嵌套字段访问未建模")
            return unknown_expr("仅支持单层字段读取 p->field / p.field", sp)
        if isinstance(node, _c.Assignment):
            self.warn_unmodeled(sp, "赋值表达式未建模；仅作为独立语句处理")
            return unknown_expr("未建模的赋值表达式", sp)
        self.warn_unmodeled(sp, f"未建模的 C 表达式 {type(node).__name__}")
        return unknown_expr(f"未建模的 C 表达式 {type(node).__name__}", sp)

    def _call_arg_extents(self, callee_extent: Optional[Tuple[int, int]],
                          lo: int, hi: int) -> List[Tuple[int, int]]:
        if callee_extent is None:
            return []
        open_idx = callee_extent[1]
        while open_idx < hi and self.tokens[open_idx].text not in ("(", "{"):
            open_idx += 1
        if open_idx >= hi or self.tokens[open_idx].text != "(":
            return []
        close = self.match[open_idx]
        if close < 0 or close >= hi:
            return []
        return self.extents._split_commas(open_idx, close)

    # -- targets ---------------------------------------------------------
    def target(self, node: Any, lo: int, hi: int) -> Target:
        _c, _cp, _pe = _pycparser()
        sp = self.extents.to_span(self.extents.expr_extent(node, lo, hi)) if node is not None else Span()
        if node is None:
            return Target("unsupported", sp, reason="缺少赋值目标")
        if isinstance(node, _c.ID):
            return Target("name", sp, name=node.name)
        if (isinstance(node, _c.StructRef) and isinstance(node.name, _c.ID)
                and node.type in ("->", ".")):
            return Target("field", sp, base=node.name.name, field=node.field.name)
        return Target("unsupported", sp, reason="仅支持 C 局部变量或对象字段赋值")

    # -- statements ------------------------------------------------------
    def _span_tokens(self, start_tok: int, end_tok: int) -> Span:
        a = self.tokens[start_tok].start
        b = self.tokens[max(start_tok, end_tok - 1)].end
        return self.index.span(a, b)

    def _next_block_open(self, cursor: int, close_tok: int) -> Optional[int]:
        idx = max(0, cursor)
        while idx < close_tok and idx < len(self.tokens):
            if idx not in self.blank_tokens and self.tokens[idx].text == "{":
                return idx
            idx += 1
        return None

    def _seq(self, pairs: Sequence[Tuple[Any, Optional[int], Optional[int]]],
             open_tok: int, close_tok: int) -> List[Stmt]:
        out: List[Stmt] = []
        cursor = open_tok + 1 if open_tok >= 0 else 0
        for node, hint_a, hint_b in pairs:
            _c, _cp, _pe = _pycparser()
            if isinstance(node, _c.Compound):
                open_tok_i = hint_a if (hint_a is not None and hint_a < len(self.tokens)
                                        and self.tokens[hint_a].text == "{") else None
                if open_tok_i is None:
                    open_tok_i = self._next_block_open(cursor, close_tok)
                if open_tok_i is None:
                    body_stmts, end = self._stmt(node, cursor)
                else:
                    close = self.match[open_tok_i]
                    if close < 0 or close > close_tok + 1:
                        close = close_tok
                    sp = self._span_tokens(open_tok_i, close + 1)
                    body_stmts = [Stmt("block", sp, body=self._seq(
                        [(it, None, None) for it in (getattr(node, "block_items", None) or [])],
                        open_tok_i, close))]
                    end = close + 1
                if hint_b is not None:
                    end = max(end, hint_b)
                out.extend(body_stmts)
                cursor = max(cursor, end)
                continue
            start_hint = hint_a if hint_a is not None else cursor
            try:
                stmts, end = self._stmt(node, start_hint)
            except _Unsupported as error:
                sp = self._span_tokens(start_hint, start_hint + 1) if start_hint < len(self.tokens) else Span()
                self.warn_unmodeled(sp, str(error))
                stmts = [Stmt("unsupported", sp, reason=str(error))]
                end = start_hint + 1
            if hint_b is not None:
                end = max(end, hint_b)
            out.extend(stmts)
            cursor = max(cursor, end)
        return out

    def block_items(self, items: Sequence[Any], open_tok: int, close_tok: int) -> List[Stmt]:
        return self._seq([(it, None, None) for it in items], open_tok, close_tok)

    def _block_or_stmt(self, body_node: Any, hint_tok: int) -> Tuple[List[Stmt], int]:
        _c, _cp, _pe = _pycparser()
        if body_node is None:
            return [], hint_tok
        if isinstance(body_node, _c.Compound):
            open_tok = hint_tok if (hint_tok < len(self.tokens)
                                    and self.tokens[hint_tok].text == "{") else None
            if open_tok is None:
                open_tok = self._next_block_open(hint_tok, len(self.tokens))
            if open_tok is None:
                return [], hint_tok
            close = self.match[open_tok]
            if close < 0:
                return [], hint_tok
            sp = self._span_tokens(open_tok, close + 1)
            body = self.block_items(getattr(body_node, "block_items", None) or [], open_tok, close)
            return [Stmt("block", sp, body=body)], close + 1
        return self._stmt(body_node, hint_tok)

    def _stmt(self, node: Any, hint_tok: int) -> Tuple[List[Stmt], int]:
        _c, _cp, _pe = _pycparser()
        ntok = self.index.node_tok(node)
        start_tok = ntok
        expression_stmt = isinstance(node, (
            _c.UnaryOp, _c.BinaryOp, _c.TernaryOp, _c.Cast, _c.StructRef, _c.ArrayRef,
            _c.Assignment, _c.Constant, _c.ID, _c.ExprList, _c.FuncCall, _c.InitList,
            _c.CompoundLiteral, _c.NamedInitializer))
        if expression_stmt:
            # pycparser points at the operand of prefix unary operators (e.g.
            # the 'n' in `--n->value`); derive the real start from source
            # extent using a lower bound, and the end from the node's own
            # coordinate (recovered blank regions leave skipped tokens in the
            # token stream, so cursor hints must not decide statement ends).
            base = ntok if ntok is not None else hint_tok
            if base is None or base >= len(self.tokens):
                raise _Unsupported(f"无法定位语句 {type(node).__name__}")
            end_tok = self.index.stmt_end(base)
            lo = 0
            if hint_tok is not None and 0 <= hint_tok <= base:
                lo = hint_tok
            ext = self.extents.expr_extent(node, lo, max(lo, end_tok - 1))
            if ext is not None:
                start_tok = ext[0]
            elif ntok is not None:
                start_tok = ntok
            else:
                start_tok = hint_tok
        else:
            if start_tok is None:
                start_tok = hint_tok
            if start_tok is None or start_tok >= len(self.tokens):
                raise _Unsupported(f"无法定位语句 {type(node).__name__}")
            end_tok = self.index.stmt_end(start_tok)
        if end_tok <= start_tok:
            end_tok = start_tok + 1
        if end_tok > len(self.tokens):
            end_tok = len(self.tokens)
        sp = self._span_tokens(start_tok, end_tok)
        if isinstance(node, _c.Compound):
            close = self.match[start_tok] if self.tokens[start_tok].text == "{" else -1
            if close < 0:
                raise _Unsupported("复合语句花括号未闭合")
            body = self.block_items(getattr(node, "block_items", None) or [], start_tok, close)
            return [Stmt("block", self._span_tokens(start_tok, close + 1), body=body)], close + 1
        if isinstance(node, _c.EmptyStatement):
            return [], start_tok + 1
        if isinstance(node, _c.Decl):
            return self._decl_stmt(node, start_tok, end_tok), end_tok
        if isinstance(node, _c.Assignment):
            return [self._assignment_stmt(node, start_tok, end_tok)], end_tok
        if isinstance(node, _c.Return):
            if node.expr is None:
                val = const(None, sp)
            else:
                val = self.expr(node.expr, start_tok + 1, max(start_tok + 1, end_tok - 1))
            return [Stmt("return", sp, value=val)], end_tok
        if isinstance(node, _c.If):
            return [self._if_stmt(node, start_tok, end_tok)], end_tok
        if isinstance(node, _c.While):
            return [self._loop_stmt(node, start_tok, end_tok, "While")], end_tok
        if isinstance(node, _c.For):
            return [self._for_stmt(node, start_tok, end_tok)], end_tok
        if isinstance(node, _c.DoWhile):
            return [self._do_while_stmt(node, start_tok, end_tok)], end_tok
        if isinstance(node, _c.Switch):
            return [self._switch_stmt(node, start_tok, end_tok)], end_tok
        if isinstance(node, _c.Label):
            inner_stmts: List[Stmt] = []
            inner_end = start_tok + 2
            if node.stmt is not None:
                inner_stmts, inner_end = self._block_or_stmt(node.stmt, start_tok + 2)
            label_sp = self._span_tokens(start_tok, min(start_tok + 2, end_tok))
            return ([Stmt("unsupported", label_sp, reason=f"标签 {node.name} 尚未建模")] + inner_stmts,
                    max(inner_end, end_tok))
        if isinstance(node, _c.Goto):
            return [Stmt("unsupported", sp, reason=f"goto {node.name} 尚未建模")], end_tok
        if isinstance(node, _c.Break):
            return [Stmt("unsupported", sp, reason="break 语句尚未建模")], end_tok
        if isinstance(node, _c.Continue):
            return [Stmt("unsupported", sp, reason="continue 语句尚未建模")], end_tok
        if isinstance(node, _c.ExprList):
            out: List[Stmt] = []
            cursor = start_tok
            for sub in node.exprs or []:
                sub_ext = self.extents.expr_extent(sub, start_tok, max(start_tok, end_tok - 1))
                sub_start = sub_ext[0] if sub_ext is not None else cursor
                sub_end = sub_ext[1] if sub_ext is not None else end_tok
                if isinstance(sub, _c.Assignment):
                    out.append(self._assignment_stmt(sub, sub_start, sub_end))
                elif isinstance(sub, _c.UnaryOp):
                    out.append(self._update_or_expr_stmt(sub, sub_start, sub_end))
                else:
                    sub_sp = self._span_tokens(sub_start, sub_end)
                    out.append(Stmt("expr", sub_sp, value=self.expr(sub, sub_start, sub_end)))
                cursor = sub_end
            return out, end_tok
        if isinstance(node, _c.UnaryOp):
            return [self._update_or_expr_stmt(node, start_tok, end_tok)], end_tok
        if isinstance(node, _c.FuncCall):
            return [Stmt("expr", sp, value=self.expr(node, start_tok, max(start_tok, end_tok - 1)))], end_tok
        # Any other C expression statement.
        if isinstance(node, (_c.BinaryOp, _c.TernaryOp, _c.Cast, _c.StructRef, _c.ArrayRef,
                             _c.Constant, _c.ID, _c.InitList, _c.CompoundLiteral,
                             _c.NamedInitializer, _c.ExprList)):
            return [Stmt("expr", sp, value=self.expr(node, start_tok, max(start_tok, end_tok - 1)))], end_tok
        raise _Unsupported(f"未建模的 C 语句 {type(node).__name__}")

    def _decl_stmt(self, node: Any, start_tok: int, end_tok: int) -> List[Stmt]:
        _c, _cp, _pe = _pycparser()
        sp = self._span_tokens(start_tok, end_tok)
        out: List[Stmt] = []
        init = getattr(node, "init", None)
        if init is None:
            return out
        if node.name is None:
            raise _Unsupported("声明缺少名称")
        if isinstance(init, _c.InitList):
            raise _Unsupported("暂不支持聚合初始化")
        eq = None
        idx = start_tok
        while idx < end_tok:
            if self.tokens[idx].text == "=":
                eq = idx
                break
            if self.tokens[idx].text in "([{":
                c2 = self.match[idx]
                if c2 < 0:
                    break
                idx = c2 + 1
                continue
            idx += 1
        lo = (eq + 1) if eq is not None else start_tok
        hi = max(lo, end_tok - 1)
        out.append(Stmt("assign", sp,
                        target=Target("name", sp, name=node.name),
                        value=self.expr(init, lo, hi)))
        return out

    def _assignment_stmt(self, node: Any, start_tok: int, end_tok: int) -> Stmt:
        _c, _cp, _pe = _pycparser()
        sp = self._span_tokens(start_tok, end_tok)
        hi = max(start_tok, end_tok - 1)
        lval_ext = self.extents.expr_extent(node.lvalue, start_tok, hi)
        lval_end = lval_ext[1] if lval_ext is not None else start_tok
        op_tok = lval_end
        while op_tok < end_tok and self.tokens[op_tok].text not in (
                "=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>="):
            op_tok += 1
        rhs_lo = min(op_tok + 1, end_tok)
        target = self.target(node.lvalue, start_tok, hi)
        val = self.expr(node.rvalue, rhs_lo, hi)
        if node.op == "=":
            return Stmt("assign", sp, target=target, value=val)
        if node.op in ("+=", "-=", "*="):
            return Stmt("augassign", sp, target=target, op=node.op[0], value=val)
        self.warn_unmodeled(sp, f"复合赋值 {node.op} 未建模；仅保留目标和值表达式")
        return Stmt("unsupported", sp, target=target, value=val, op=node.op,
                    reason=f"未建模的复合赋值 {node.op}")

    def _update_or_expr_stmt(self, node: Any, start_tok: int, end_tok: int) -> Stmt:
        _c, _cp, _pe = _pycparser()
        sp = self._span_tokens(start_tok, end_tok)
        hi = max(start_tok, end_tok - 1)
        op = getattr(node, "op", "")
        if op in ("++", "--", "p++", "p--"):
            target = self.target(node.expr, start_tok, hi)
            if target.kind in ("name", "field"):
                delta = "+" if op.endswith("++") else "-"
                return Stmt("augassign", sp, target=target, op=delta,
                            value=const(1, sp))
            raise _Unsupported("自增/自减目标不支持")
        return Stmt("expr", sp, value=self.expr(node, start_tok, hi))

    def _if_stmt(self, node: Any, start_tok: int, end_tok: int) -> Stmt:
        _c, _cp, _pe = _pycparser()
        sp = self._span_tokens(start_tok, end_tok)
        parens = self.index.header_parens(start_tok)
        if parens is None:
            raise _Unsupported("无法定位 if 条件")
        open_tok, close_tok, body_start = parens
        test = self.expr(node.cond, open_tok + 1, close_tok)
        body, body_end = self._block_or_stmt(node.iftrue, body_start)
        orelse: List[Stmt] = []
        if node.iffalse is not None:
            else_start = body_end
            if else_start < len(self.tokens) and self.tokens[else_start].text == "else":
                else_start += 1
            orelse, _ = self._block_or_stmt(node.iffalse, else_start)
        return Stmt("if", sp, test=test, body=body, orelse=orelse)

    def _loop_stmt(self, node: Any, start_tok: int, end_tok: int, kind: str) -> Stmt:
        _c, _cp, _pe = _pycparser()
        sp = self._span_tokens(start_tok, end_tok)
        parens = self.index.header_parens(start_tok)
        if parens is None:
            raise _Unsupported("无法定位循环条件")
        open_tok, close_tok, body_start = parens
        test = self.expr(node.cond, open_tok + 1, close_tok) if node.cond is not None else None
        body, _ = self._block_or_stmt(node.stmt, body_start)
        reason = {"While": "while 循环尚未建模；保留条件与未解缺口",
                  "For": "for 循环尚未建模；保留条件与未解缺口",
                  "DoWhile": "do-while 循环尚未建模；保留条件与未解缺口"}[kind]
        return Stmt("loop", sp, test=test, body=body, reason=reason)

    def _for_stmt(self, node: Any, start_tok: int, end_tok: int) -> Stmt:
        _c, _cp, _pe = _pycparser()
        sp = self._span_tokens(start_tok, end_tok)
        parens = self.index.header_parens(start_tok)
        if parens is None:
            raise _Unsupported("无法定位 for 条件头")
        open_tok, close_tok, body_start = parens
        test = None
        if node.cond is not None:
            # Split header on ';' at top level.
            semis: List[int] = []
            idx = open_tok + 1
            while idx < close_tok:
                text = self.tokens[idx].text
                if text in "([{":
                    c2 = self.match[idx]
                    if c2 < 0 or c2 >= close_tok:
                        break
                    idx = c2 + 1
                    continue
                if text == ";":
                    semis.append(idx)
                idx += 1
            if len(semis) >= 2:
                test = self.expr(node.cond, semis[0] + 1, semis[1])
            else:
                test = self.expr(node.cond, open_tok + 1, close_tok)
        body, _ = self._block_or_stmt(node.stmt, body_start)
        return Stmt("loop", sp, test=test, body=body,
                    reason="for 循环尚未建模；保留条件与未解缺口")

    def _do_while_stmt(self, node: Any, start_tok: int, end_tok: int) -> Stmt:
        _c, _cp, _pe = _pycparser()
        sp = self._span_tokens(start_tok, end_tok)
        body_start = start_tok + 1
        body, body_end = self._block_or_stmt(node.stmt, body_start)
        test = None
        cond_tok = None
        if node.cond is not None:
            parens = self.index.header_parens(body_end) if body_end < len(self.tokens) else None
            if parens is not None:
                open_tok, close_tok, _after = parens
                test = self.expr(node.cond, open_tok + 1, close_tok)
                cond_tok = body_end
            else:
                test = self.expr(node.cond, start_tok + 1, max(start_tok + 1, end_tok - 1))
        return Stmt("loop", sp, test=test, body=body,
                    reason="do-while 循环尚未建模；保留条件与未解缺口")

    def _stmt_end_hint(self, node: Any, hint: int, close: int) -> int:
        _c, _cp, _pe = _pycparser()
        tokens = self.tokens
        if isinstance(node, _c.Compound):
            open_tok = hint if (0 <= hint < len(tokens) and tokens[hint].text == "{") else None
            if open_tok is None:
                open_tok = self._next_block_open(hint, close)
            if open_tok is None:
                return min(hint + 1, close)
            matched = self.match[open_tok]
            return matched + 1 if matched >= 0 else close
        tok = self.index.node_tok(node)
        start = tok if tok is not None else hint
        return min(self.index.stmt_end(start), close)

    def _switch_stmt(self, node: Any, start_tok: int, end_tok: int) -> Stmt:
        _c, _cp, _pe = _pycparser()
        sp = self._span_tokens(start_tok, end_tok)
        parens = self.index.header_parens(start_tok)
        if parens is None:
            raise _Unsupported("无法定位 switch 选择表达式")
        open_tok, close_tok, body_start = parens
        cond = self.expr(node.cond, open_tok + 1, close_tok)
        body = node.stmt
        cases: List[Stmt] = []
        if isinstance(body, _c.Compound):
            b_open = body_start if (body_start < len(self.tokens)
                                    and self.tokens[body_start].text == "{") else None
            if b_open is None:
                b_open = self._next_block_open(body_start, end_tok)
            if b_open is None:
                raise _Unsupported("无法定位 switch 语句体")
            b_close = self.match[b_open]
            if b_close < 0:
                raise _Unsupported("switch 语句体花括号未闭合")
            cursor = b_open + 1
            for item in body.block_items or []:
                if isinstance(item, (_c.Case, _c.Default)):
                    label_start = self.index.node_tok(item) or cursor
                    colon = (label_start + 1 if isinstance(item, _c.Default)
                             else self.index._label_colon(label_start + 1))
                    if colon is None:
                        raise _Unsupported("无法定位 case/default 标签")
                    label_test = (self.expr(item.expr, label_start + 1, colon)
                                  if isinstance(item, _c.Case) and item.expr is not None else None)
                    sub_cursor = colon + 1
                    sub_stmts: List[Stmt] = []
                    for sub in item.stmts or []:
                        try:
                            converted = self._seq(
                                [(sub, sub_cursor if (sub_cursor < len(self.tokens)
                                                      and self.tokens[sub_cursor].text == "{")
                                  else None, None)], max(0, sub_cursor - 1), b_close)
                        except _Unsupported as error:
                            ss = self._span_tokens(sub_cursor, min(sub_cursor + 1, len(self.tokens)))
                            self.warn_unmodeled(ss, str(error))
                            converted = [Stmt("unsupported", ss, reason=str(error))]
                        sub_stmts.extend(converted)
                        sub_end = self._stmt_end_hint(sub, sub_cursor, b_close)
                        sub_cursor = max(sub_cursor, sub_end)
                    case_end = max(sub_cursor, colon + 1)
                    case_sp = self._span_tokens(label_start, min(case_end, len(self.tokens)))
                    if isinstance(item, _c.Case):
                        label_text = self.extents.text(
                            self.extents.expr_extent(item.expr, label_start + 1, colon))
                        reason = "case " + (label_text or "?")
                    else:
                        reason = "default"
                    cases.append(Stmt("block", case_sp, test=label_test, body=sub_stmts,
                                      reason=reason))
                    cursor = sub_cursor
                else:
                    try:
                        converted = self._seq(
                            [(item, cursor if (cursor < len(self.tokens)
                                               and self.tokens[cursor].text == "{") else None,
                              None)], max(0, cursor - 1), b_close)
                    except _Unsupported as error:
                        ss = self._span_tokens(cursor, min(cursor + 1, len(self.tokens)))
                        self.warn_unmodeled(ss, str(error))
                        converted = [Stmt("unsupported", ss, reason=str(error))]
                    cases.extend(converted)
                    sub_end = self._stmt_end_hint(item, cursor, b_close)
                    cursor = max(cursor, sub_end)
        else:
            stmts, _ = self._block_or_stmt(body, body_start)
            cases = stmts
        return Stmt("unsupported", sp, test=cond, body=cases,
                    reason="switch 语句尚未建模；保留选择表达式、case 标签与分支体")


# ---------------------------------------------------------------------------
# Structural sites: calls, member reads/writes, branches, guards
# ---------------------------------------------------------------------------

def _negated(text: str) -> str:
    return "!(" + text + ")"


def _atom_condition(text: str) -> str:
    stripped = text.strip()
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(?:\s*(?:->|\.)\s*[A-Za-z_][A-Za-z0-9_]*)*", stripped):
        return stripped
    if re.fullmatch(r"[0-9]+[uUlL]*", stripped):
        return stripped
    return "(" + stripped + ")"


class _SiteWalker:
    def __init__(self, index: _TokenIndex, extents: ExtentResolver, name: str,
                 path: str, locals_set: Iterable[str], globals_set: Iterable[str]):
        self.index = index
        self.extents = extents
        self.tokens = index.tokens
        self.match = index.match
        self.name = name
        self.path = path
        self.locals = set(locals_set)
        self.globals = set(globals_set)
        self.sites: List[Dict[str, Any]] = []
        self._seen: set = set()
        self.blank_tokens: set = set()

    # -- guard bookkeeping ----------------------------------------------
    def _add_guard(self, guards: Tuple[str, ...], details: Tuple[Dict[str, Any], ...],
                   text: str, taken: bool, line: int):
        legacy = text if taken else _negated(text)
        detail = {"text": text, "taken": bool(taken), "line": int(line)}
        return guards + (legacy,), details + (detail,)

    def _guard_text(self, extent: Optional[Tuple[int, int]]) -> Tuple[str, int]:
        if extent is None:
            return "", 1
        text = self.extents.text(extent)
        return text, self.tokens[extent[0]].line

    # -- site emission ---------------------------------------------------
    def _emit(self, category: str, extent: Tuple[int, int], guards, details, **data) -> None:
        offsets = self.extents._span_offsets(extent)
        if offsets is None:
            return
        start, end = offsets
        key = (category, start, end)
        if key in self._seen:
            return
        self._seen.add(key)
        span = self.index.span(start, end)
        line, col = span.start_line, span.start_col
        site = {
            "category": category, "caller": self.name, "line": line, "col": col,
            "span": span.to_dict(), "guards": list(guards),
            "guard_details": [dict(d) for d in details],
            "op_key": f"{self.name}:{category}:{start}:{end}",
        }
        site.update(data)
        self.sites.append(site)

    def _span_tokens(self, start_tok: int, end_tok: int) -> Tuple[int, int]:
        return self.tokens[start_tok].start, self.tokens[max(start_tok, end_tok - 1)].end

    def _core_call_extent(self, node: Any, lo: int, hi: int) -> Optional[Tuple[int, int]]:
        _c, _cp, _pe = _pycparser()
        callee_ext = self.extents.expr_extent(node.name, lo, hi)
        if callee_ext is None:
            return None
        open_idx = callee_ext[1]
        while open_idx < hi and self.tokens[open_idx].text != "(":
            open_idx += 1
        if open_idx >= hi:
            return None
        close = self.match[open_idx]
        if close < 0 or close >= hi:
            return None
        return callee_ext[0], close + 1

    def _arg_extents(self, node: Any, lo: int, hi: int) -> List[Tuple[int, int]]:
        _c, _cp, _pe = _pycparser()
        args = list(node.args.exprs) if node.args is not None else []
        callee_ext = self.extents.expr_extent(node.name, lo, hi)
        parts: List[Tuple[int, int]] = []
        if callee_ext is not None:
            open_idx = callee_ext[1]
            while open_idx < hi and self.tokens[open_idx].text != "(":
                open_idx += 1
            if open_idx < hi:
                close = self.match[open_idx]
                if close >= 0 and close < hi:
                    parts = self.extents._split_commas(open_idx, close)
        out: List[Tuple[int, int]] = []
        for idx, arg in enumerate(args):
            bounds = parts[idx] if idx < len(parts) else (lo, hi)
            ext = self.extents.expr_extent(arg, bounds[0], bounds[1])
            out.append(ext if ext is not None else bounds)
        return out

    def _call_site(self, node: Any, lo: int, hi: int, guards, details) -> None:
        _c, _cp, _pe = _pycparser()
        core = self._core_call_extent(node, lo, hi)
        if core is None:
            return
        callee_ext = self.extents.expr_extent(node.name, lo, hi)
        callee_expr = self.extents.text(callee_ext)
        args = [self.extents.text(ext) for ext in self._arg_extents(node, lo, hi)]
        callee = node.name
        callee_name = ""
        receiver = ""
        callee_kind = "complex"
        indirect = True
        if isinstance(callee, _c.ID):
            callee_name = callee.name
            callee_kind = "identifier"
            indirect = callee.name in self.locals or callee.name in self.globals
        elif isinstance(callee, _c.StructRef) and isinstance(callee.field, _c.ID):
            base_ext = self.extents.expr_extent(callee.name, lo, hi)
            receiver = self.extents.text(base_ext)
            callee_name = callee.field.name
            callee_kind = "member"
            indirect = True
        elif isinstance(callee, _c.UnaryOp) and callee.op == "*":
            inner = callee.expr
            callee_kind = "deref"
            indirect = True
            if isinstance(inner, _c.ID):
                callee_name = inner.name
            elif isinstance(inner, _c.StructRef) and isinstance(inner.field, _c.ID):
                base_ext = self.extents.expr_extent(inner.name, lo, hi)
                receiver = self.extents.text(base_ext)
                callee_name = inner.field.name
        self._emit("call", core, guards, details, callee_expr=callee_expr,
                   callee_name=callee_name, receiver=receiver, args=args,
                   callee_kind=callee_kind, indirect=bool(indirect),
                   bindable=not indirect, candidates=[], basis="unresolved",
                   resolved=False, call_kind="syntactic")
        # Walk callee (a direct member callee is not reported as a separate
        # field read; its base still is) and argument expressions.
        if isinstance(callee, _c.StructRef):
            self._walk_expr(callee, lo, hi, guards, details, skip_root_member=True)
        else:
            self._walk_expr(callee, lo, hi, guards, details)
        for arg, ext in zip(list(node.args.exprs) if node.args is not None else [],
                            self._arg_extents(node, lo, hi)):
            self._walk_expr(arg, ext[0], ext[1], guards, details)

    def _member_info(self, node: Any, lo: int, hi: int):
        _c, _cp, _pe = _pycparser()
        base_ext = self.extents.expr_extent(node.name, lo, hi)
        field_tok = self.index.node_tok(node.field)
        if base_ext is None or field_tok is None:
            full = self.extents.expr_extent(node, lo, hi)
            if full is None:
                return None
            base_ext = base_ext or full
            if field_tok is None:
                field_tok = full[1] - 1
        core = (base_ext[0], field_tok + 1)
        display = self.extents.text(core)
        receiver = self.extents.text(base_ext)
        return core, display, receiver, node.field.name

    def _walk_target(self, target: Any, lo: int, hi: int, guards, details,
                     operator: str, source: str, *, update: bool = False) -> None:
        _c, _cp, _pe = _pycparser()
        if target is None:
            return
        if isinstance(target, _c.StructRef) and isinstance(target.field, _c.ID):
            info = self._member_info(target, lo, hi)
            if target.name is not None:
                self._walk_expr(target.name, lo, hi, guards, details)
            if info is None:
                return
            core, display, receiver, field = info
            if operator != "=":
                self._emit("read", core, guards, details, display=display,
                           receiver=receiver, field=field, operator=operator,
                           basis="unresolved", field_entity=None, loc_key=None,
                           candidates=[])
            self._emit("write", core, guards, details, display=display,
                       receiver=receiver, field=field, operator=operator,
                       source=source, basis="unresolved", field_entity=None,
                       loc_key=None, candidates=[])
            return
        # Non-field targets (locals, array elements, dereferences): local
        # variables do not create read/write sites, but nested calls and member
        # accesses used to compute the address are still structural facts.
        self._walk_expr(target, lo, hi, guards, details)

    def _walk_assignment(self, node: Any, lo: int, hi: int, guards, details) -> None:
        _c, _cp, _pe = _pycparser()
        full_ext = self.extents.expr_extent(node, lo, hi)
        hi = max(lo, hi)
        lval_ext = self.extents.expr_extent(node.lvalue, lo, hi)
        lval_end = lval_ext[1] if lval_ext is not None else lo
        op_tok = lval_end
        while op_tok < hi and self.tokens[op_tok].text not in (
                "=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>="):
            op_tok += 1
        rhs_lo = min(op_tok + 1, hi)
        source = self.extents.text(full_ext)
        op = node.op or "="
        self._walk_target(node.lvalue, lo, hi, guards, details, op, source)
        self._walk_expr(node.rvalue, rhs_lo, hi, guards, details)

    def _walk_update(self, node: Any, lo: int, hi: int, guards, details) -> None:
        full_ext = self.extents.expr_extent(node, lo, hi)
        op_raw = node.op or ""
        op = "++" if "++" in op_raw else "--"
        source = self.extents.text(full_ext)
        self._walk_target(node.expr, lo, hi, guards, details, op, source, update=True)

    def _walk_ternary(self, node: Any, lo: int, hi: int, guards, details) -> None:
        _c, _cp, _pe = _pycparser()
        cond_ext = self.extents.expr_extent(node.cond, lo, hi)
        if cond_ext is None:
            return
        cond_text, cond_line = self._guard_text(cond_ext)
        full_ext = self.extents.expr_extent(node, lo, hi)
        q = cond_ext[1]
        colon = None
        depth = 0
        idx = q + 1 if q < hi and self.tokens[q].text == "?" else q
        while idx < hi:
            text = self.tokens[idx].text
            if text in "([{":
                c2 = self.match[idx]
                if c2 < 0 or c2 >= hi:
                    break
                idx = c2 + 1
                continue
            if text == "?":
                depth += 1
            elif text == ":":
                if depth == 0:
                    colon = idx
                    break
                depth -= 1
            idx += 1
        statement_span = (self.index.span(*self.extents._span_offsets(full_ext)).to_dict()
                          if self.extents._span_offsets(full_ext) else None)
        self._emit("branch", cond_ext, guards, details, test=cond_text, kind="ternary",
                   condition_span=self.index.span(*self.extents._span_offsets(cond_ext)).to_dict(),
                   statement_line=cond_line, statement_span=statement_span)
        self._walk_expr(node.cond, lo, hi, guards, details)
        yes_guards, yes_details = self._add_guard(guards, details, cond_text, True, cond_line)
        no_guards, no_details = self._add_guard(guards, details, cond_text, False, cond_line)
        if node.iftrue is not None and colon is not None:
            yes_ext = self.extents.expr_extent(node.iftrue, q + 1, colon)
            bounds = yes_ext if yes_ext is not None else (q + 1, colon)
            self._walk_expr(node.iftrue, bounds[0], bounds[1], yes_guards, yes_details)
        if node.iffalse is not None and colon is not None:
            no_ext = self.extents.expr_extent(node.iffalse, colon + 1, hi)
            bounds = no_ext if no_ext is not None else (colon + 1, hi)
            self._walk_expr(node.iffalse, bounds[0], bounds[1], no_guards, no_details)

    def _walk_expr(self, node: Any, lo: int, hi: int, guards, details,
                   *, skip_root_member: bool = False) -> None:
        _c, _cp, _pe = _pycparser()
        if node is None:
            return
        if isinstance(node, _c.Constant):
            return
        if isinstance(node, _c.ID):
            return
        if isinstance(node, _c.FuncCall):
            self._call_site(node, lo, hi, guards, details)
            return
        if isinstance(node, _c.Assignment):
            self._walk_assignment(node, lo, hi, guards, details)
            return
        if isinstance(node, _c.UnaryOp):
            op = node.op or ""
            if op in ("++", "--", "p++", "p--"):
                self._walk_update(node, lo, hi, guards, details)
                return
            if op in ("sizeof", "_Alignof"):
                # Operands of sizeof/_Alignof are not evaluated; no operation
                # sites are invented for calls/member reads spelled there.
                return
            self._walk_expr(node.expr, lo, hi, guards, details)
            return
        if isinstance(node, _c.TernaryOp):
            self._walk_ternary(node, lo, hi, guards, details)
            return
        if isinstance(node, _c.BinaryOp):
            left_ext = self.extents.expr_extent(node.left, lo, hi)
            left_end = left_ext[1] if left_ext is not None else lo
            op_tok = left_end
            while op_tok < hi and self.tokens[op_tok].text == "(":
                op_tok += 1
            # Locate the operator token between the operands.
            right_ext = self.extents.expr_extent(node.right, lo, hi)
            if right_ext is not None:
                op_tok = left_end
                while op_tok < right_ext[0] and self.tokens[op_tok].text not in (
                        "&&", "||", ",", "+", "-", "*", "/", "%", "==", "!=", "<",
                        "<=", ">", ">=", "&", "|", "^", "<<", ">>", "=", "+=", "-=",
                        "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>="):
                    op_tok += 1
            left_hi = op_tok if op_tok <= hi else hi
            right_lo = min(op_tok + 1, hi)
            self._walk_expr(node.left, lo, max(lo, left_hi), guards, details)
            if node.op in ("&&", "||"):
                left_text, left_line = self._guard_text(left_ext)
                right_guards, right_details = self._add_guard(
                    guards, details, left_text, node.op == "&&", left_line)
                self._walk_expr(node.right, right_lo, hi, right_guards, right_details)
            else:
                self._walk_expr(node.right, right_lo, hi, guards, details)
            return
        if isinstance(node, _c.StructRef):
            if node.name is not None:
                self._walk_expr(node.name, lo, hi, guards, details)
            if skip_root_member:
                return
            if isinstance(node.field, _c.ID):
                info = self._member_info(node, lo, hi)
                if info is not None:
                    core, display, receiver, field = info
                    self._emit("read", core, guards, details, display=display,
                               receiver=receiver, field=field, operator="",
                               basis="unresolved", field_entity=None, loc_key=None,
                               candidates=[])
            return
        if isinstance(node, _c.Cast):
            tok = self.index.node_tok(node)
            expr_lo = lo
            if tok is not None and tok < hi and self.tokens[tok].text == "(":
                close = self.match[tok]
                if close >= 0 and close < hi:
                    expr_lo = close + 1
            self._walk_expr(node.expr, expr_lo, hi, guards, details)
            return
        if isinstance(node, _c.ArrayRef):
            base_ext = self.extents.expr_extent(node.name, lo, hi)
            self._walk_expr(node.name, lo, hi, guards, details)
            if base_ext is not None:
                open_idx = base_ext[1]
                if open_idx < hi and self.tokens[open_idx].text == "[":
                    close = self.match[open_idx]
                    if close >= 0 and close < hi:
                        self._walk_expr(node.subscript, open_idx + 1, close, guards, details)
            return
        if isinstance(node, _c.ExprList):
            parts = self.extents._split_commas(lo - 1, hi) if lo > 0 else []
            exprs = list(node.exprs or [])
            for idx, sub in enumerate(exprs):
                bounds = parts[idx] if idx < len(parts) else (lo, hi)
                ext = self.extents.expr_extent(sub, bounds[0], bounds[1])
                use = ext if ext is not None else bounds
                self._walk_expr(sub, use[0], use[1], guards, details)
            return
        if isinstance(node, _c.InitList):
            self._walk_initializer_list(node, lo, hi, guards, details)
            return
        if isinstance(node, _c.NamedInitializer):
            self._walk_expr(node.expr, lo, hi, guards, details)
            return
        if isinstance(node, _c.CompoundLiteral):
            self._walk_initializer_list(node.init, lo, hi, guards, details)
            return

    def _walk_initializer_list(self, node: Any, lo: int, hi: int, guards, details) -> None:
        _c, _cp, _pe = _pycparser()
        if node is None:
            return
        if isinstance(node, _c.InitList):
            exprs = list(node.exprs or [])
            open_tok = None
            idx = lo
            while idx < hi:
                if self.tokens[idx].text == "{":
                    open_tok = idx
                    break
                idx += 1
            if open_tok is not None:
                close = self.match[open_tok]
                parts = self.extents._split_commas(open_tok, close) if close >= 0 else []
            else:
                parts = []
            for idx2, sub in enumerate(exprs):
                bounds = parts[idx2] if idx2 < len(parts) else (lo, hi)
                ext = self.extents.expr_extent(sub, bounds[0], bounds[1])
                use = ext if ext is not None else bounds
                self._walk_expr(sub, use[0], use[1], guards, details)
            return
        if isinstance(node, _c.NamedInitializer):
            self._walk_expr(node.expr, lo, hi, guards, details)
            return
        self._walk_expr(node, lo, hi, guards, details)

    # -- statements ------------------------------------------------------
    def _walk_body(self, body_node: Any, hint_tok: int, guards, details):
        _c, _cp, _pe = _pycparser()
        if body_node is None:
            return hint_tok, [], False
        if isinstance(body_node, _c.Compound):
            open_tok = hint_tok if (hint_tok < len(self.tokens)
                                    and self.tokens[hint_tok].text == "{") else None
            if open_tok is None:
                open_tok = self._next_block_open(hint_tok)
            if open_tok is None:
                return hint_tok, [], False
            close = self.match[open_tok]
            if close < 0:
                return open_tok + 1, [], False
            pairs = [(it, None, None) for it in (getattr(body_node, "block_items", None) or [])]
            _end, exits, added = self._walk_block(pairs, open_tok, close, guards, details)
            return close + 1, added, exits
        return self._walk_stmt(body_node, hint_tok, guards, details)

    def _next_block_open(self, cursor: int) -> Optional[int]:
        idx = max(0, cursor)
        while idx < len(self.tokens):
            if idx not in self.blank_tokens and self.tokens[idx].text == "{":
                return idx
            idx += 1
        return None

    def _walk_stmt(self, node: Any, hint_tok: int, guards, details):
        _c, _cp, _pe = _pycparser()
        ntok = self.index.node_tok(node)
        start_tok = ntok
        expression_stmt = isinstance(node, (
            _c.UnaryOp, _c.BinaryOp, _c.TernaryOp, _c.Cast, _c.StructRef, _c.ArrayRef,
            _c.Assignment, _c.Constant, _c.ID, _c.ExprList, _c.FuncCall, _c.InitList,
            _c.CompoundLiteral, _c.NamedInitializer))
        if expression_stmt:
            base = ntok if ntok is not None else hint_tok
            if base is None or base >= len(self.tokens):
                return hint_tok + 1, [], False
            end_tok = self.index.stmt_end(base)
            lo = 0
            if hint_tok is not None and 0 <= hint_tok <= base:
                lo = hint_tok
            ext = self.extents.expr_extent(node, lo, max(lo, end_tok - 1))
            if ext is not None:
                start_tok = ext[0]
            elif ntok is not None:
                start_tok = ntok
            else:
                start_tok = hint_tok
        else:
            if start_tok is None:
                start_tok = hint_tok
            if start_tok is None or start_tok >= len(self.tokens):
                return hint_tok + 1, [], False
            end_tok = self.index.stmt_end(start_tok)
        if end_tok <= start_tok:
            end_tok = start_tok + 1
        if end_tok > len(self.tokens):
            end_tok = len(self.tokens)
        hi = max(start_tok, end_tok - 1)
        if isinstance(node, _c.Compound):
            close = self.match[start_tok] if self.tokens[start_tok].text == "{" else -1
            if close < 0:
                return end_tok, [], False
            pairs = [(it, None, None) for it in (getattr(node, "block_items", None) or [])]
            _end, exits, added = self._walk_block(pairs, start_tok, close, guards, details)
            return close + 1, added, exits
        if isinstance(node, (_c.EmptyStatement, _c.Break, _c.Continue, _c.Goto, _c.Pragma)):
            return end_tok, [], isinstance(node, (_c.Break, _c.Continue, _c.Goto))
        if isinstance(node, _c.Decl):
            init = getattr(node, "init", None)
            if init is not None:
                eq = None
                idx = start_tok
                while idx < end_tok:
                    if self.tokens[idx].text == "=":
                        eq = idx
                        break
                    if self.tokens[idx].text in "([{":
                        c2 = self.match[idx]
                        if c2 < 0:
                            break
                        idx = c2 + 1
                        continue
                    idx += 1
                lo = (eq + 1) if eq is not None else start_tok
                self._walk_expr(init, min(lo, hi), hi, guards, details)
            return end_tok, [], False
        if isinstance(node, _c.Assignment):
            self._walk_assignment(node, start_tok, hi, guards, details)
            return end_tok, [], False
        if isinstance(node, _c.Return):
            if node.expr is not None:
                self._walk_expr(node.expr, start_tok + 1, hi, guards, details)
            return end_tok, [], True
        if isinstance(node, _c.If):
            _end, post, exits = self._walk_if(node, start_tok, end_tok, guards, details)
            return end_tok, post, exits
        if isinstance(node, _c.While):
            post = self._walk_while(node, start_tok, guards, details)
            return end_tok, post, False
        if isinstance(node, _c.For):
            post = self._walk_for(node, start_tok, guards, details)
            return end_tok, post, False
        if isinstance(node, _c.DoWhile):
            post = self._walk_do(node, start_tok, hints_end=end_tok, guards=guards, details=details)
            return end_tok, post, False
        if isinstance(node, _c.Switch):
            self._walk_switch(node, start_tok, guards, details)
            return end_tok, [], False
        if isinstance(node, _c.Label):
            inner_exits = False
            if node.stmt is not None:
                _inner_end, _post, inner_exits = self._walk_body(node.stmt, start_tok + 2,
                                                                  guards, details)
            return end_tok, [], inner_exits
        if isinstance(node, _c.Case):
            cursor = start_tok + 1
            for sub in node.stmts or []:
                sub_end, _post, sub_exits = self._walk_stmt(sub, cursor, guards, details)
                cursor = max(cursor, sub_end)
                if sub_exits:
                    break
            return max(end_tok, cursor), [], False
        if isinstance(node, _c.Default):
            cursor = start_tok + 2
            for sub in node.stmts or []:
                sub_end, _post, sub_exits = self._walk_stmt(sub, cursor, guards, details)
                cursor = max(cursor, sub_end)
                if sub_exits:
                    break
            return max(end_tok, cursor), [], False
        # Expression statements (including updates, calls, ternaries, comma).
        self._walk_expr(node, start_tok, hi, guards, details)
        return end_tok, [], False

    def _walk_if(self, node: Any, start_tok: int, end_tok: int, guards, details):
        parens = self.index.header_parens(start_tok)
        if parens is None:
            return end_tok, [], False
        open_tok, close_tok, body_start = parens
        cond_ext = self.extents.expr_extent(node.cond, open_tok + 1, close_tok)
        cond_text, cond_line = self._guard_text(cond_ext)
        stmt_span = self.index.span(*self._span_tokens(start_tok, end_tok)).to_dict()
        cond_span = (self.index.span(*self.extents._span_offsets(cond_ext)).to_dict()
                     if cond_ext is not None and self.extents._span_offsets(cond_ext) else None)
        if cond_ext is not None:
            self._emit("branch", cond_ext, guards, details, test=cond_text, kind="if",
                       condition_span=cond_span, statement_line=self.tokens[start_tok].line,
                       statement_span=stmt_span)
        self._walk_expr(node.cond, open_tok + 1, close_tok, guards, details)
        yes_guards, yes_details = self._add_guard(guards, details, cond_text, True, cond_line)
        then_end, _then_post, then_exits = self._walk_body(node.iftrue, body_start,
                                                            yes_guards, yes_details)
        else_exits = False
        if node.iffalse is not None:
            else_start = then_end
            if else_start < len(self.tokens) and self.tokens[else_start].text == "else":
                else_start += 1
            no_guards, no_details = self._add_guard(guards, details, cond_text, False, cond_line)
            _else_end, _else_post, else_exits = self._walk_body(node.iffalse, else_start,
                                                                 no_guards, no_details)
        if then_exits and else_exits:
            return end_tok, [], True
        if then_exits and not else_exits:
            return end_tok, [(cond_text, False, cond_line)], False
        if else_exits and not then_exits:
            return end_tok, [(cond_text, True, cond_line)], False
        return end_tok, [], False

    def _walk_while(self, node: Any, start_tok: int, guards, details):
        parens = self.index.header_parens(start_tok)
        if parens is None:
            return []
        open_tok, close_tok, body_start = parens
        cond_ext = self.extents.expr_extent(node.cond, open_tok + 1, close_tok)
        cond_text, cond_line = self._guard_text(cond_ext)
        stmt_end = self.index.stmt_end(start_tok)
        if cond_ext is not None:
            cond_span = (self.index.span(*self.extents._span_offsets(cond_ext)).to_dict()
                         if self.extents._span_offsets(cond_ext) else None)
            self._emit("branch", cond_ext, guards, details, test=cond_text, kind="while",
                       condition_span=cond_span, statement_line=self.tokens[start_tok].line,
                       statement_span=self.index.span(*self._span_tokens(start_tok, stmt_end)).to_dict())
        self._walk_expr(node.cond, open_tok + 1, close_tok, guards, details)
        body_guards, body_details = self._add_guard(guards, details, cond_text, True, cond_line)
        self._walk_body(node.stmt, body_start, body_guards, body_details)
        if node.cond is not None and not self._contains_break(node.stmt):
            return [(cond_text, False, cond_line)]
        return []

    def _walk_for_header(self, start_tok: int):
        parens = self.index.header_parens(start_tok)
        if parens is None:
            return None
        open_tok, close_tok, body_start = parens
        semis: List[int] = []
        idx = open_tok + 1
        while idx < close_tok:
            text = self.tokens[idx].text
            if text in "([{":
                c2 = self.match[idx]
                if c2 < 0 or c2 >= close_tok:
                    break
                idx = c2 + 1
                continue
            if text == ";":
                semis.append(idx)
            idx += 1
        if len(semis) >= 2:
            return (open_tok, close_tok, body_start, open_tok + 1, semis[0],
                    semis[0] + 1, semis[1], semis[1] + 1, close_tok)
        return (open_tok, close_tok, body_start, open_tok + 1, close_tok,
                close_tok, close_tok, close_tok, close_tok)

    def _walk_for(self, node: Any, start_tok: int, guards, details):
        header = self._walk_for_header(start_tok)
        if header is None:
            return []
        (open_tok, close_tok, body_start, init_lo, init_hi, cond_lo, cond_hi,
         next_lo, next_hi) = header
        stmt_end = self.index.stmt_end(start_tok)
        # init
        init = node.init
        if init is not None:
            _c, _cp, _pe = _pycparser()
            if isinstance(init, _c.DeclList):
                for decl in init.decls or []:
                    if getattr(decl, "init", None) is not None:
                        self._walk_expr(decl.init, init_lo, init_hi, guards, details)
            else:
                self._walk_expr(init, init_lo, init_hi, guards, details)
        cond_ext = None
        cond_text, cond_line = "", 1
        if node.cond is not None:
            cond_ext = self.extents.expr_extent(node.cond, cond_lo, cond_hi)
            cond_text, cond_line = self._guard_text(cond_ext)
            if cond_ext is not None:
                cond_span = self.index.span(*self.extents._span_offsets(cond_ext)).to_dict()
                self._emit("branch", cond_ext, guards, details, test=cond_text, kind="for",
                           condition_span=cond_span, statement_line=self.tokens[start_tok].line,
                           statement_span=self.index.span(*self._span_tokens(start_tok, stmt_end)).to_dict())
            self._walk_expr(node.cond, cond_lo, cond_hi, guards, details)
        if node.cond is not None:
            loop_guards, loop_details = self._add_guard(guards, details, cond_text, True, cond_line)
        else:
            loop_guards, loop_details = guards, details
        if node.next is not None:
            self._walk_expr(node.next, next_lo, next_hi, loop_guards, loop_details)
        self._walk_body(node.stmt, body_start, loop_guards, loop_details)
        if node.cond is not None and not self._contains_break(node.stmt):
            return [(cond_text, False, cond_line)]
        return []

    def _walk_do(self, node: Any, start_tok: int, *, hints_end: int, guards, details):
        body_start = start_tok + 1
        _body_end, _post, _exits = self._walk_body(node.stmt, body_start, guards, details)
        parens = self.index.header_parens(_body_end)
        if parens is None:
            return []
        open_tok, close_tok, _after = parens
        cond_ext = self.extents.expr_extent(node.cond, open_tok + 1, close_tok)
        cond_text, cond_line = self._guard_text(cond_ext)
        if cond_ext is not None:
            cond_span = (self.index.span(*self.extents._span_offsets(cond_ext)).to_dict()
                         if self.extents._span_offsets(cond_ext) else None)
            self._emit("branch", cond_ext, guards, details, test=cond_text, kind="do",
                       condition_span=cond_span, statement_line=self.tokens[_body_end].line
                       if _body_end < len(self.tokens) else cond_line,
                       statement_span=self.index.span(*self._span_tokens(start_tok, hints_end)).to_dict())
        self._walk_expr(node.cond, open_tok + 1, close_tok, guards, details)
        if node.cond is not None and not self._contains_break(node.stmt):
            return [(cond_text, False, cond_line)]
        return []

    def _synth_guards(self, guards, details, active):
        if not active:
            return guards, details
        if any(len(alt) == 0 for alt in active):
            return guards, details
        if len(active) == 1:
            alt = active[0]
            if len(alt) == 1:
                d = alt[0]
                return self._add_guard(guards, details, d["text"], d["taken"], d["line"])
            out_g, out_d = guards, details
            for d in alt:
                out_g, out_d = self._add_guard(out_g, out_d, d["text"], d["taken"], d["line"])
            return out_g, out_d
        parts = []
        first_line = None
        for alt in active:
            rendered = []
            for d in alt:
                if first_line is None:
                    first_line = d["line"]
                rendered.append(d["text"] if d["taken"] else _negated(d["text"]))
            parts.append("(" + " && ".join(rendered) + ")")
        return self._add_guard(guards, details, " || ".join(parts), True, first_line or 1)

    def _walk_switch(self, node: Any, start_tok: int, guards, details) -> None:
        _c, _cp, _pe = _pycparser()
        parens = self.index.header_parens(start_tok)
        if parens is None:
            return
        open_tok, close_tok, body_start = parens
        selector_ext = self.extents.expr_extent(node.cond, open_tok + 1, close_tok)
        selector_text, selector_line = self._guard_text(selector_ext)
        stmt_end = self.index.stmt_end(start_tok)
        body = node.stmt
        cases: List[Any] = []
        if isinstance(body, _c.Compound):
            for item in body.block_items or []:
                if isinstance(item, (_c.Case, _c.Default)):
                    cases.append(item)
        # Case metadata first so the switch branch site can carry it.
        case_meta: List[Dict[str, Any]] = []
        case_alts: Dict[int, List[Dict[str, Any]]] = {}
        default_alt: List[Dict[str, Any]] = []
        selector_atom = _atom_condition(selector_text)
        for item in cases:
            label_start = self.index.node_tok(item) or start_tok
            colon = (label_start + 1 if isinstance(item, _c.Default)
                     else self.index._label_colon(label_start + 1))
            if colon is None:
                continue
            label_line = self.tokens[label_start].line
            if isinstance(item, _c.Case) and item.expr is not None:
                case_ext = self.extents.expr_extent(item.expr, label_start + 1, colon)
                case_text = self.extents.text(case_ext)
                case_meta.append({"text": case_text, "line": label_line})
                detail = {"text": f"{selector_atom} == {case_text}", "taken": True,
                          "line": label_line}
                case_alts[id(item)] = [detail]
                default_alt.append({"text": f"{selector_atom} == {case_text}",
                                    "taken": False, "line": label_line})
            else:
                case_meta.append({"text": "default", "line": label_line})
                case_alts[id(item)] = list(default_alt)
        if selector_ext is not None:
            cond_span = (self.index.span(*self.extents._span_offsets(selector_ext)).to_dict()
                         if self.extents._span_offsets(selector_ext) else None)
            self._emit("branch", selector_ext, guards, details, test=selector_text,
                       kind="switch", condition_span=cond_span,
                       statement_line=self.tokens[start_tok].line,
                       statement_span=self.index.span(*self._span_tokens(start_tok, stmt_end)).to_dict(),
                       cases=case_meta,
                       has_default=any(isinstance(x, _c.Default) for x in cases))
        self._walk_expr(node.cond, open_tok + 1, close_tok, guards, details)
        if not isinstance(body, _c.Compound):
            self._walk_expr(body, body_start, max(body_start, stmt_end - 1), guards, details)
            return
        b_open = body_start if (body_start < len(self.tokens)
                                and self.tokens[body_start].text == "{") else None
        if b_open is None:
            b_open = self._next_block_open(body_start)
        if b_open is None:
            return
        b_close = self.match[b_open]
        if b_close < 0:
            return
        active: List[List[Dict[str, Any]]] = []
        cursor = b_open + 1
        for item in body.block_items or []:
            if isinstance(item, (_c.Case, _c.Default)):
                label_start = self.index.node_tok(item) or cursor
                colon = (label_start + 1 if isinstance(item, _c.Default)
                         else self.index._label_colon(label_start + 1))
                if colon is None:
                    continue
                if isinstance(item, _c.Case):
                    active.append([dict(d) for d in case_alts.get(id(item), [])])
                    if item.expr is not None:
                        self._walk_expr(item.expr, label_start + 1, colon, guards, details)
                else:
                    active.append([dict(d) for d in default_alt])
                cursor = max(cursor, colon + 1)
                for sub in item.stmts or []:
                    if isinstance(sub, _c.Compound):
                        sub_open = cursor if (cursor < len(self.tokens)
                                              and self.tokens[cursor].text == "{") else None
                        if sub_open is None:
                            sub_open = self._next_block_open(cursor)
                        g, d = self._synth_guards(guards, details, active)
                        sub_end, post, sub_exits = self._walk_body(sub, sub_open or cursor, g, d)
                    else:
                        g, d = self._synth_guards(guards, details, active)
                        sub_end, post, sub_exits = self._walk_stmt(sub, cursor, g, d)
                    if post:
                        for alt in active:
                            for text, taken, line in post:
                                alt.append({"text": text, "taken": taken, "line": line})
                    if sub_exits:
                        active = []
                        cursor = max(cursor, sub_end)
                        break
                    cursor = max(cursor, sub_end)
            else:
                if isinstance(item, _c.Compound):
                    sub_open = cursor if (cursor < len(self.tokens)
                                          and self.tokens[cursor].text == "{") else None
                    if sub_open is None:
                        sub_open = self._next_block_open(cursor)
                    g, d = self._synth_guards(guards, details, active)
                    _sub_end, _post, _exits = self._walk_body(item, sub_open or cursor, g, d)
                    if _post:
                        for alt in active:
                            for text, taken, line in _post:
                                alt.append({"text": text, "taken": taken, "line": line})
                    if _exits:
                        active = []
                    cursor = max(cursor, _sub_end)
                else:
                    g, d = self._synth_guards(guards, details, active)
                    sub_end, post, sub_exits = self._walk_stmt(item, cursor, g, d)
                    if post:
                        for alt in active:
                            for text, taken, line in post:
                                alt.append({"text": text, "taken": taken, "line": line})
                    if sub_exits:
                        active = []
                    cursor = max(cursor, sub_end)

    def _contains_break(self, node: Any) -> bool:
        _c, _cp, _pe = _pycparser()
        if node is None:
            return False
        if isinstance(node, _c.Break):
            return True
        if isinstance(node, (_c.While, _c.For, _c.DoWhile, _c.Switch)):
            return False
        children = getattr(node, "children", None)
        if children is None:
            return False
        for _name, child in children():
            if isinstance(child, list):
                for item in child:
                    if self._contains_break(item):
                        return True
            elif self._contains_break(child):
                return True
        return False

    def _walk_block(self, pairs, open_tok: int, close_tok: int, guards, details):
        active_guards, active_details = guards, details
        added: List[Tuple[str, bool, int]] = []
        cursor = open_tok + 1
        any_exit = False
        for node, hint_a, hint_b in pairs:
            _c, _cp, _pe = _pycparser()
            if isinstance(node, _c.Compound):
                sub_open = hint_a if (hint_a is not None and hint_a < len(self.tokens)
                                      and self.tokens[hint_a].text == "{") else None
                if sub_open is None:
                    sub_open = self._next_block_open(cursor)
                if sub_open is None:
                    continue
                sub_close = self.match[sub_open]
                if sub_close < 0:
                    continue
                pairs2 = [(it, None, None) for it in (getattr(node, "block_items", None) or [])]
                _end, exits, sub_post = self._walk_block(pairs2, sub_open, sub_close,
                                                         active_guards, active_details)
                cursor = max(cursor, sub_close + 1)
                for text, taken, line in sub_post:
                    active_guards, active_details = self._add_guard(
                        active_guards, active_details, text, taken, line)
                    added.append((text, taken, line))
                if exits:
                    any_exit = True
                    break
                continue
            start_hint = hint_a if hint_a is not None else cursor
            sub_end, post, exits = self._walk_stmt(node, start_hint, active_guards, active_details)
            if hint_b is not None:
                sub_end = max(sub_end, hint_b)
            cursor = max(cursor, sub_end)
            for text, taken, line in post:
                active_guards, active_details = self._add_guard(
                    active_guards, active_details, text, taken, line)
                added.append((text, taken, line))
            if exits:
                any_exit = True
                break
        return cursor, any_exit, ([] if any_exit else added)

    def run(self, pairs, open_tok: int, close_tok: int) -> List[Dict[str, Any]]:
        self._walk_block(pairs, open_tok, close_tok, (), ())
        self.sites.sort(key=lambda s: (s["span"]["start_offset"], s["line"], s["col"]))
        return self.sites


# ---------------------------------------------------------------------------
# Function records -> ProgramModel + metadata
# ---------------------------------------------------------------------------

_C_POSITIONS = {
    "line_base": 1,
    "col_base": 1,
    "offset_base": 0,
    "offset_unit": "unicode-codepoint",
    "end_exclusive": True,
    "columns": "Unicode code points (matches pycparser columns; not UTF-8 bytes)",
}

_FUNCTION_ASSUMPTIONS = ["C 源码为无预处理指令的受限子集，unsigned 为 32 位按 2^32 取模"]
_PROGRAM_ASSUMPTIONS = ["unsigned 为 32 位，运算按 2^32 取模",
                        "C 源码有效，定义固定，未建模的语言行为会显式标未知"]


def _base_extra(state: str, gaps: Sequence[Dict[str, Any]] = ()) -> Dict[str, Any]:
    return {
        "syntax_state": state,
        "syntax_gaps": [dict(g) for g in gaps],
        "syntax_sites": {},
        "syntax": {},
        "syntax_functions": [],
        "syntax_types": {},
        "flows": {},
        "syntax_sites_version": SYNTAX_SITES_VERSION,
        "syntax_positions": dict(_C_POSITIONS),
        "rule_aliases": [],
    }


def _failed_program(path: str, source_hash: str, code: str, message: str,
                    line: int, col: int, end_line: int, end_col: int,
                    extra_gaps: Sequence[Dict[str, Any]] = ()) -> ProgramModel:
    diag = {"severity": "error", "code": code, "path": path, "line": line,
            "col": col, "end_line": end_line, "end_col": end_col,
            "message": message}
    gap = {"stage": "parse", "code": code, "path": path, "line": line, "col": col,
           "end_line": end_line, "end_col": end_col, "message": message}
    gaps = [gap]
    for item in extra_gaps:
        if isinstance(item, dict) and item not in gaps:
            gaps.append(dict(item))
    return ProgramModel(path=path, language="c", domain="u32", diagnostics=[diag],
                        source_hash=source_hash, extra=_base_extra("failed", gaps))


def _error_pos(index: _TokenIndex, error: Any) -> Tuple[int, int, int, int]:
    offset = _parse_error_offset(error, index)
    tok = index.token_at_or_after(offset)
    if tok < len(index.tokens):
        start = index.tokens[tok].start
        end = index.tokens[tok].end
        line, col = index.coord_of(start)
        end_line, end_col = index.coord_of(end)
        return line, col, end_line, end_col
    line, col = index.coord_of(offset)
    return line, col, line, col + 1


def _dedupe_gaps(gaps: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen: set = set()
    for gap in gaps:
        key = (gap.get("stage"), gap.get("code"), gap.get("line"), gap.get("col"),
               gap.get("end_line"), gap.get("end_col"), gap.get("message"))
        if key in seen:
            continue
        seen.add(key)
        out.append(dict(gap))
    out.sort(key=lambda g: (g.get("line", 1), g.get("col", 1), g.get("stage", ""),
                            g.get("code", "")))
    return out


def _classify_type_tokens(conv: _Converter, tokens: Sequence[Token],
                          indices: Sequence[int]) -> Tuple[str, str]:
    idxs = [i for i in indices if 0 <= i < len(tokens)]
    if not idxs:
        return "", "unknown"
    quals = False
    filtered: List[str] = []
    for i in idxs:
        text = tokens[i].text
        if text in ("const", "volatile", "restrict", "_Atomic", "register"):
            quals = True
            continue
        if text in _ATTRIBUTE_WORDS:
            continue
        filtered.append(text)
    pointer = False
    while filtered and filtered[-1] == "*":
        pointer = True
        filtered.pop()
    while filtered and filtered[0] == "*":
        pointer = True
        filtered.pop(0)
    raw = " ".join(filtered)
    if not raw:
        return "", "unknown"
    if quals:
        return raw, "unknown"
    if pointer:
        base = raw
        if base.startswith(("struct ", "union ")):
            base = base.split(None, 1)[1]
        target = None
        if base in conv.types:
            target = base
        elif base in conv.tag_aliases:
            target = conv.tag_aliases[base]
        elif base in conv.aliases and conv.aliases[base][1] == "obj":
            target = conv.aliases[base][0]
        if target is not None:
            return target, "obj"
        return raw, "unknown"
    if raw in _SCALAR_KINDS:
        return _SCALAR_KINDS[raw]
    if raw in conv.rule_aliases:
        return raw, "rule"
    if raw in conv.types:
        return raw, "obj"
    if raw in conv.tag_aliases:
        return conv.tag_aliases[raw], "obj"
    if raw in conv.aliases:
        target, kind = conv.aliases[raw]
        return (target if kind == "obj" else raw), kind
    return raw, "unknown"


def _collect_local_names(node: Any, out: set) -> None:
    """Collect function-scope variable/typedef names from statement ASTs."""
    _c, _cp, _pe = _pycparser()
    if node is None:
        return
    if isinstance(node, _c.Decl):
        if node.name:
            out.add(node.name)
        # Do not descend into node.type: struct field declarations are not
        # function locals.
        return
    if isinstance(node, _c.Typedef):
        if node.name:
            out.add(node.name)
        return
    if isinstance(node, _c.Compound):
        for item in node.block_items or []:
            _collect_local_names(item, out)
        return
    if isinstance(node, _c.If):
        _collect_local_names(node.iftrue, out)
        _collect_local_names(node.iffalse, out)
        return
    if isinstance(node, (_c.While, _c.DoWhile, _c.Switch)):
        _collect_local_names(node.stmt, out)
        return
    if isinstance(node, _c.For):
        init = node.init
        if isinstance(init, _c.DeclList):
            for decl in init.decls or []:
                _collect_local_names(decl, out)
        _collect_local_names(node.stmt, out)
        return
    if isinstance(node, (_c.Case, _c.Default)):
        for item in node.stmts or []:
            _collect_local_names(item, out)
        return
    if isinstance(node, _c.Label):
        _collect_local_names(node.stmt, out)
        return


def _function_name_token(index: _TokenIndex, record: FuncRecord, name: str) -> Optional[int]:
    tokens = index.tokens
    if record.item is None or not name:
        return None
    end_tok = record.body_open_tok if record.body_open_tok >= 0 else record.item.end_tok
    found: Optional[int] = None
    for idx in range(record.item.start_tok, min(end_tok, len(tokens))):
        if tokens[idx].kind == "ident" and tokens[idx].text == name:
            found = idx
    return found


def _build_metadata(index: _TokenIndex, record: FuncRecord, name: str, fn: FunctionModel,
                    sites: List[Dict[str, Any]], locals_set: set,
                    param_dicts: List[Dict[str, Any]]) -> Dict[str, Any]:
    tokens = index.tokens
    body_open = record.body_open_tok
    body_close = record.body_close_tok
    fspan = fn.span
    name_tok = _function_name_token(index, record, name)
    name_span = (index.span(tokens[name_tok].start, tokens[name_tok].end)
                 if name_tok is not None else Span(fspan.start_line, fspan.start_col,
                                                   fspan.start_line, fspan.start_col,
                                                   fspan.start_offset, fspan.start_offset))
    item_start = (tokens[record.item.start_tok].start
                  if record.item is not None and record.item.start_tok < len(tokens) else fspan.start_offset)
    header_end = (tokens[body_open].start if 0 <= body_open < len(tokens) else fspan.start_offset)
    body_end = (tokens[body_close].end if 0 <= body_close < len(tokens) else fspan.end_offset)
    header_span = index.span(item_start, max(item_start, header_end))
    body_span = index.span(header_end, max(header_end, body_end))
    return {
        "key": name, "name": name,
        "span": fspan.to_dict(),
        "decl_span": fspan.to_dict(),
        "name_span": name_span.to_dict(),
        "header_span": header_span.to_dict(),
        "body_span": body_span.to_dict(),
        "params": param_dicts,
        "return_kind": fn.return_kind,
        "return_type": fn.return_type,
        "recovered": bool(record.recovered or record.header_recovered),
        "parse_error": fn.parse_error,
        "parent": "", "namespace": "",
        "locals": {name_: "" for name_ in sorted(locals_set)},
        "sites": sites,
    }


def _report_function(meta: Dict[str, Any]) -> Dict[str, Any]:
    return {key: meta[key] for key in (
        "key", "name", "span", "decl_span", "name_span", "header_span", "body_span",
        "params", "return_kind", "return_type", "recovered", "parse_error")}


def _build_models(art: RecoveryArtifacts, index: _TokenIndex, extents: ExtentResolver,
                  path: str, state: str, source_hash: str) -> Tuple[ProgramModel, List[Dict[str, Any]]]:
    _c, _cp, _pe = _pycparser()
    type_env = _TypeEnv(index, extents, art.type_nodes)
    conv = _Converter(index, extents, type_env, path)
    type_env.fill_fields(conv)
    functions: Dict[str, FunctionModel] = {}
    metas: List[Dict[str, Any]] = []
    syntax_meta: Dict[str, Any] = {}
    flows: Dict[str, Any] = {}
    diagnostics: List[Dict[str, Any]] = list(conv.diagnostics)
    duplicate_errors: List[Dict[str, Any]] = []
    known_functions: set = set()
    for record in art.functions:
        if not record.is_callable():
            continue
        record_name = record.name
        if record.node is not None:
            decl = getattr(record.node, "decl", None)
            record_name = getattr(decl, "name", None) or record_name
        elif record.header_decl is not None:
            record_name = getattr(record.header_decl, "name", None) or record_name
        elif record.header is not None:
            record_name = record.header.name or record_name
        if record_name:
            known_functions.add(record_name)
    for record in art.functions:
        if not record.is_callable():
            continue
        blank_tokens: set = set()
        for a, b in getattr(record, "blank_ranges", ()) or ():
            blank_tokens.update(range(a, b))
        conv.blank_tokens = blank_tokens
        name = record.name
        header_decl = record.header_decl
        func_decl = None
        if record.node is not None:
            decl = getattr(record.node, "decl", None)
            func_decl = getattr(decl, "type", None)
            name = getattr(decl, "name", None) or name
        elif header_decl is not None:
            func_decl = getattr(header_decl, "type", None)
            name = getattr(header_decl, "name", None) or name
        elif record.header is not None:
            name = record.header.name
        if not name:
            continue
        # Function span: full declaration through the closing brace.
        tokens = index.tokens
        if record.item is not None and 0 <= record.body_close_tok < len(tokens):
            fspan = index.span(tokens[record.item.start_tok].start,
                               tokens[record.body_close_tok].end)
        else:
            tok = index.node_tok(record.node) if record.node is not None else None
            if tok is not None:
                fspan = index.span(tokens[tok].start, tokens[tok].end)
            else:
                fspan = Span()
        sig_errors: List[str] = []
        params: List[Param] = []
        param_dicts: List[Dict[str, Any]] = []
        ret_name, ret_kind = "", "unknown"
        if func_decl is not None and isinstance(func_decl, _c.FuncDecl):
            ret_name, ret_kind = conv.type_info(func_decl.type)
            args = func_decl.args.params if func_decl.args else []
            if (len(args) == 1 and isinstance(args[0], _c.Typename)
                    and conv.type_info(args[0].type)[1] == "void"):
                args = []
            for arg in args:
                if not isinstance(arg, _c.Decl) or not arg.name:
                    sig_errors.append("仅支持命名的固定参数")
                    continue
                tname, tkind = conv.type_info(arg.type)
                kind = tkind if tkind in ("num", "bool", "rule", "obj") else "unknown"
                if kind == "unknown":
                    sig_errors.append(f"不支持的参数类型 {tname or '未知'}")
                params.append(Param(arg.name, kind, tname or "unsigned",
                                    tname or "unsigned", len(params)))
        elif record.header is not None:
            header = record.header
            ret_name, ret_kind = _classify_type_tokens(conv, tokens, header.return_tokens)
            for a, b in header.param_ranges:
                pname, type_idxs = _tolerant_param(tokens, a, b)
                if pname is None:
                    sig_errors.append("仅支持命名的固定参数")
                    continue
                tname, tkind = _classify_type_tokens(conv, tokens, type_idxs)
                kind = tkind if tkind in ("num", "bool", "rule", "obj") else "unknown"
                if kind == "unknown":
                    sig_errors.append(f"不支持的参数类型 {tname or '未知'}")
                params.append(Param(pname, kind, tname or "unsigned",
                                    tname or "unsigned", len(params)))
        else:
            sig_errors.append("函数声明无法可靠识别")
        if ret_kind not in ("num", "bool", "void"):
            sig_errors.append(f"不支持的返回类型 {ret_name or '未知'}")
        err_parts: List[str] = []
        for part in sig_errors:
            if part not in err_parts:
                err_parts.append(part)
        if record.parse_error and record.parse_error not in err_parts:
            err_parts.append(record.parse_error)
        parse_error = "；".join(err_parts) if err_parts else None
        if name in functions:
            duplicate_errors.append({
                "severity": "error", "code": "c-duplicate-function", "path": path,
                "line": fspan.start_line, "col": fspan.start_col,
                "end_line": fspan.end_line, "end_col": fspan.end_col,
                "message": f"重复函数名 {name}；后续定义未覆盖前一个",
            })
            continue
        return_kind = ret_kind if ret_kind in ("num", "bool", "void") else "num"
        return_type = ret_name or "unsigned"
        # Convert body.
        body: List[Stmt] = []
        if record.node is not None and isinstance(getattr(record.node, "body", None), _c.Compound):
            b_open, b_close = record.body_open_tok, record.body_close_tok
            if b_open is None or b_open < 0:
                located = index.node_tok(record.node.body)
                if located is None:
                    b_open = -1
                else:
                    b_open = located
                if b_open >= 0:
                    b_close = index.match[b_open]
            if b_open >= 0 and b_close >= 0:
                body = conv.block_items(getattr(record.node.body, "block_items", None) or [],
                                        b_open, b_close)
        elif record.body_nodes is not None:
            b_open = record.body_open_tok if record.body_open_tok >= 0 else 0
            b_close = record.body_close_tok if record.body_close_tok >= 0 else len(tokens)
            body = conv._seq([(n, a, b) for n, a, b in record.body_nodes], b_open, b_close)
        if not body:
            body = [Stmt("nop", fspan)]
        fn = FunctionModel(
            name=name, params=params, return_kind=return_kind, return_type=return_type,
            body=body, span=fspan, domain="u32", language="c", doc="",
            preconditions=[], parse_error=parse_error,
        )
        fn.assumptions = list(_FUNCTION_ASSUMPTIONS)
        # Locals and warning for unsupported signatures.
        locals_set: set = {p.name for p in params}
        if record.node is not None and isinstance(getattr(record.node, "body", None), _c.Compound):
            _collect_local_names(record.node.body, locals_set)
        elif record.body_nodes:
            for node, _a, _b in record.body_nodes:
                _collect_local_names(node, locals_set)
        if sig_errors:
            conv.warn_unmodeled(fspan, "函数签名超出 C 数值子集：" + "；".join(sig_errors))
            diagnostics = list(conv.diagnostics)
        # Sites + ca-flow-1 facts.
        param_specs = _flow_param_specs(index, record, params, name)
        walker = _FlowSiteWalker(index, extents, name, path, locals_set,
                                 type_env.global_names, param_specs,
                                 known_functions=known_functions)
        walker.blank_tokens = blank_tokens
        pairs: List[Tuple[Any, Optional[int], Optional[int]]] = []
        if record.node is not None and isinstance(getattr(record.node, "body", None), _c.Compound):
            pairs = [(it, None, None) for it in (getattr(record.node.body, "block_items", None) or [])]
            b_open = record.body_open_tok if record.body_open_tok >= 0 else -1
            b_close = record.body_close_tok if record.body_close_tok >= 0 else -1
        elif record.body_nodes:
            pairs = [(n, a, b) for n, a, b in record.body_nodes]
            b_open = record.body_open_tok if record.body_open_tok >= 0 else 0
            b_close = record.body_close_tok if record.body_close_tok >= 0 else len(tokens)
        else:
            b_open, b_close = -1, -1
        if pairs and b_open >= 0 and b_close > b_open:
            sites = walker.run(pairs, b_open, b_close)
        else:
            sites = []
        functions[name] = fn
        param_dicts = [p.to_dict() for p in params]
        meta = _build_metadata(index, record, name, fn, sites, locals_set, param_dicts)
        if not (record.recovered or record.header_recovered) and (state == "ok" or sites):
            try:
                flow = walker.flow_dict()
            except Exception:
                flow = None
            if flow:
                flows[name] = flow
        metas.append(_report_function(meta))
        syntax_meta[name] = meta
    diagnostics = list(conv.diagnostics) + duplicate_errors
    # Serializable type metadata.
    syntax_types: Dict[str, Any] = {}
    for tname, typ in type_env.types.items():
        syntax_types[tname] = {
            "name": typ.name, "span": typ.span.to_dict(),
            "fields": [{"name": f.name, "type_name": f.type_name, "kind": f.kind,
                        "span": f.span.to_dict()} for f in typ.fields],
        }
    extra = _base_extra(state)
    extra.update({
        "syntax": syntax_meta,
        "syntax_sites": {name: meta["sites"] for name, meta in syntax_meta.items()},
        "syntax_functions": metas,
        "syntax_types": syntax_types,
        "flows": flows,
        "rule_aliases": sorted(type_env.rule_aliases),
    })
    if state == "ok":
        extra["syntax_gaps"] = []
    program = ProgramModel(
        path=path, language="c", domain="u32", functions=functions, types=type_env.types,
        assumptions=list(_PROGRAM_ASSUMPTIONS),
        diagnostics=diagnostics, source_hash=source_hash, extra=extra,
    )
    return program, metas


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------

def build_c_program(text: str, path: str = "<memory>") -> ProgramModel:
    """Parse C source, recover locally if needed, and attach syntax sites."""
    import hashlib

    source_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    try:
        _pycparser()
    except ImportError:
        message = "C 前端需要 pycparser（requirements.txt 中已声明）"
        return _failed_program(path, source_hash, "pycparser-missing", message, 1, 1, 1, 2)
    splice = _LINE_SPLICE_RE.search(text)
    if splice:
        line_starts = _line_starts(text)
        off = splice.start()
        line, col = _coord_at(line_starts, len(text), off)
        end_line, end_col = _coord_at(line_starts, len(text), off + 1)
        message = "C 输入含反斜杠续行；请提供已展开的预处理结果"
        return _failed_program(path, source_hash, "c-line-splice", message,
                              line, col, end_line, end_col)
    lex = _scan_source(text)
    if lex.preprocessor is not None:
        off = lex.preprocessor
        line, col = _coord_at(lex.line_starts, len(text), off)
        end_line, end_col = _coord_at(lex.line_starts, len(text), off + 1)
        message = "请提供不含预处理指令的 C 输入；预处理器未运行"
        return _failed_program(path, source_hash, "c-preprocessor", message,
                              line, col, end_line, end_col)
    index = _TokenIndex(lex.cleaned, lex.tokens, lex.line_starts)
    extents = ExtentResolver(index)
    items, _stray = _split_top_level(index)
    if lex.errors:
        art = _recover_lexical(index, path, lex, items)
        # Any stray closing braces before the lexical boundary are gaps too.
        err = lex.errors[0]
        error_message = str(err.get("message") or "词法边界不可信")
        if art.state == "failed" or not (art.functions or art.type_nodes):
            line, col = int(err.get("line", 1)), int(err.get("col", 1))
            end_line, end_col = int(err.get("end_line", line)), int(err.get("end_col", col))
            return _failed_program(path, source_hash, "c-syntax",
                                   f"C 解析失败：{error_message}", line, col,
                                   end_line, end_col, artifacts_gaps(art))
        program, _metas = _build_models(art, index, extents, path, "partial", source_hash)
        gaps = _dedupe_gaps(art.gaps)
        return _finalize_partial(program, gaps, path, source_hash, art)
    tree, whole_error = _parse_unit(index, path)
    if tree is not None:
        art = _recover_whole_success(index, tree)
        art.state = "ok"
        program, _metas = _build_models(art, index, extents, path, "ok", source_hash)
        return program
    art = _recover_after_parse_error(index, path, whole_error, items)
    art.whole_error_index = index  # type: ignore[attr-defined]
    if art.state == "failed" or not (art.functions or art.type_nodes):
        line, col, end_line, end_col = _error_pos(index, whole_error)
        message = f"C 解析失败：{whole_error}"
        return _failed_program(path, source_hash, "c-syntax", message, line, col,
                              end_line, end_col, artifacts_gaps(art))
    program, _metas = _build_models(art, index, extents, path, "partial", source_hash)
    gaps = _dedupe_gaps(art.gaps)
    return _finalize_partial(program, gaps, path, source_hash, art)


def artifacts_gaps(art: RecoveryArtifacts) -> List[Dict[str, Any]]:
    return _dedupe_gaps(art.gaps)


def _finalize_partial(program: ProgramModel, gaps: List[Dict[str, Any]], path: str,
                      source_hash: str, art: RecoveryArtifacts) -> ProgramModel:
    """Attach recovery gaps/warnings; downgrade to failed without structure."""
    if not program.functions and not program.types:
        # No trustworthy declarations survived: keep the historical error shape.
        if art.lexical_error:
            err = art.lexical_error
            line, col = int(err.get("line", 1)), int(err.get("col", 1))
            end_line, end_col = int(err.get("end_line", line)), int(err.get("end_col", col))
            message = f"C 解析失败：{err.get('message') or '词法边界不可信'}"
        elif art.whole_error is not None:
            # Use the first gap if it carries the concrete location.
            line = gaps[0]["line"] if gaps else 1
            col = gaps[0]["col"] if gaps else 1
            end_line = gaps[0]["end_line"] if gaps else line
            end_col = gaps[0]["end_col"] if gaps else col + 1
            message = f"C 解析失败：{art.whole_error}"
        else:
            line, col, end_line, end_col = 1, 1, 1, 2
            message = "C 解析失败：未恢复出可信的函数或类型结构"
        return _failed_program(path, source_hash, "c-syntax", message, line, col,
                              end_line, end_col, gaps)
    if not gaps:
        # A whole-file parse failure with no localised gap is still partial.
        line, col, end_line, end_col = 1, 1, 1, 2
        message = "存在未完整解析的片段"
        if art.whole_error is not None and program.extra.get("syntax_state") != "ok":
            if hasattr(art, "whole_error_index"):
                line, col, end_line, end_col = _error_pos(art.whole_error_index, art.whole_error)
            message = "全文件解析失败；已按独立片段恢复部分结构"
        gaps = [{"stage": "recovery", "code": "syntax-recovered", "path": path,
                 "line": line, "col": col, "end_line": end_line, "end_col": end_col,
                 "message": message, "kind": "unparsed_segment"}]
    warnings = [_diagnostic_from_gap(g) for g in gaps]
    program.diagnostics = warnings + [d for d in program.diagnostics
                                      if d.get("code") != "syntax-recovered"]
    program.extra["syntax_gaps"] = gaps
    program.extra["syntax_state"] = "partial"
    return program


def analyze_syntax(path: str, text: str) -> Dict[str, Any]:
    """Return structural C syntax facts (no proof claims) for one source text."""
    import copy

    program = build_c_program(text, path=path)
    extra = program.extra
    return {
        "version": SYNTAX_SITES_VERSION,
        "path": path,
        "language": "c",
        "state": extra.get("syntax_state", "failed"),
        "functions": copy.deepcopy(extra.get("syntax_functions") or []),
        "sites": copy.deepcopy(extra.get("syntax_sites") or {}),
        "types": copy.deepcopy(extra.get("syntax_types") or {}),
        "gaps": copy.deepcopy(extra.get("syntax_gaps") or []),
        "flows": copy.deepcopy(extra.get("flows") or {}),
        "diagnostics": copy.deepcopy(program.diagnostics),
        "positions": dict(extra.get("syntax_positions") or _C_POSITIONS),
    }


def syntax_sites(program: ProgramModel) -> Dict[str, List[Dict[str, Any]]]:
    """Return the per-function structural site map attached to a C model."""
    return (program.extra or {}).get("syntax_sites") or {}


# ---------------------------------------------------------------------------
# ca-flow-1 flow facts (R1) -- additive facts on top of the structural sites
# ---------------------------------------------------------------------------

FLOW_VERSION = "ca-flow-1"


def _flow_c_guards(details: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for detail in details or ():
        if isinstance(detail, dict):
            out.append({"text": str(detail.get("text") or ""),
                        "taken": bool(detail.get("taken", True)),
                        "line": int(detail.get("line") or 1)})
        else:
            out.append({"text": str(detail), "taken": True, "line": 1})
    return out


def _flow_param_specs(index: _TokenIndex, record: FuncRecord,
                      params: Sequence[Param], name: str = "") -> List[Dict[str, Any]]:
    """Locate each function parameter's name token in the original signature."""
    tokens = index.tokens
    specs: List[Dict[str, Any]] = []
    if not params:
        return specs
    body_open = record.body_open_tok if record.body_open_tok is not None else -1
    limit = body_open if 0 <= body_open <= len(tokens) else len(tokens)
    start = record.item.start_tok if record.item is not None else 0
    if name:
        name_tok = _function_name_token(index, record, name)
        if name_tok is not None:
            start = name_tok
    open_tok = None
    for tok_idx in range(start, min(limit, len(tokens))):
        if tokens[tok_idx].text == "(":
            open_tok = tok_idx
            break
    close_tok = None
    if open_tok is not None and open_tok < len(index.match):
        found = index.match[open_tok]
        close_tok = found if 0 <= found <= limit else limit
    for param in params:
        found = None
        if open_tok is not None and close_tok is not None:
            for tok_idx in range(open_tok + 1, close_tok):
                if tokens[tok_idx].kind == "ident" and tokens[tok_idx].text == param.name:
                    found = tok_idx
                    break
        if found is None:
            for tok_idx in range(start, min(limit, len(tokens))):
                if tokens[tok_idx].kind == "ident" and tokens[tok_idx].text == param.name:
                    found = tok_idx
                    break
        if found is None:
            specs.append({"name": param.name, "line": 1, "col": 1, "offset": 0})
        else:
            tok = tokens[found]
            specs.append({"name": param.name, "line": tok.line, "col": tok.col,
                          "offset": tok.start})
    return specs


class _FlowSiteWalker(_SiteWalker):
    """Structural walker that additionally records ca-flow-1 facts."""

    def __init__(self, index: _TokenIndex, extents: ExtentResolver, name: str,
                 path: str, locals_set: Iterable[str], globals_set: Iterable[str],
                 param_specs: Sequence[Dict[str, Any]],
                 known_functions: Iterable[str] = ()):
        _SiteWalker.__init__(self, index, extents, name, path, locals_set, globals_set)
        self.flow_param_specs = list(param_specs or [])
        self.flow_known_functions = set(known_functions or ())
        self.flow_params: List[Dict[str, Any]] = []
        self.flow_bindings: Dict[str, Dict[str, Any]] = {}
        self.flow_binding_order: List[str] = []
        self.flow_events: List[Dict[str, Any]] = []
        self.flow_sites: Dict[str, Any] = {}
        self.flow_site_info: Dict[Tuple[str, int, int], Dict[str, Any]] = {}
        self.flow_scopes: List[Dict[str, Any]] = []
        self.flow_seen_names: set = set()
        self.flow_loop_depth = 0
        self.flow_top_block = True
        self.flow_failed = False
        self.flow_seq = 0
        self._flow_init_params()

    # -- flow bookkeeping --------------------------------------------------
    def _flow_init_params(self) -> None:
        try:
            scope = {"id": "fn", "names": {}}
            self.flow_scopes.append(scope)
            for spec in self.flow_param_specs:
                name = str(spec.get("name") or "")
                if not name:
                    continue
                bid = "b:param:%s" % name
                self._flow_add_binding(bid, name, "param", spec.get("line", 1),
                                       spec.get("col", 1), spec.get("offset", 0), "fn")
                scope["names"][name] = bid
                self.flow_seen_names.add(name)
                self.flow_params.append({"name": name, "binding": bid,
                                         "line": int(spec.get("line", 1)),
                                         "col": int(spec.get("col", 1)),
                                         "offset": int(spec.get("offset", 0))})
        except Exception:
            self.flow_failed = True

    def _flow_add_binding(self, bid: str, name: str, kind: str, line: Any, col: Any,
                          offset: Any, scope: str, receiver: str = "",
                          field: str = "") -> str:
        if bid not in self.flow_bindings:
            self.flow_bindings[bid] = {
                "id": bid, "name": name, "kind": kind,
                "line": int(line or 1), "col": int(col or 1),
                "offset": int(offset or 0), "scope": scope,
                "receiver": receiver, "field": field, "escaped": False,
            }
            self.flow_binding_order.append(bid)
        return bid

    def _flow_resolve(self, name: str) -> Optional[str]:
        for scope in reversed(self.flow_scopes):
            bid = scope["names"].get(name)
            if bid:
                return bid
        if name in self.globals:
            bid = "b:global:%s" % name
            self._flow_add_binding(bid, name, "global", 1, 1, 0, "module")
            return bid
        return None

    def _flow_declare(self, name: str, line: int, col: int, offset: int) -> str:
        if not self.flow_scopes:
            self.flow_scopes.append({"id": "fn", "names": {}})
        scope = self.flow_scopes[-1]
        if name in scope["names"]:
            return scope["names"][name]
        if name in self.flow_seen_names:
            bid = "b:local:%s@%d" % (name, offset)
        else:
            bid = "b:local:%s" % name
        self._flow_add_binding(bid, name, "local", line, col, offset, scope["id"])
        scope["names"][name] = bid
        self.flow_seen_names.add(name)
        return bid

    def _flow_push_scope(self, token_index: int) -> None:
        start = self.tokens[token_index].start if 0 <= token_index < len(self.tokens) else 0
        self.flow_scopes.append({"id": "block:%d" % start, "names": {}})

    def _flow_pop_scope(self) -> None:
        if len(self.flow_scopes) > 1:
            self.flow_scopes.pop()

    def _flow_ensure_field(self, receiver: str, field: str, token_index: int) -> str:
        receiver = (receiver or "").strip()
        bid = "b:field:%s:%s" % (receiver, field)
        if bid not in self.flow_bindings:
            if 0 <= token_index < len(self.tokens):
                tok = self.tokens[token_index]
                line, col, offset = tok.line, tok.col, tok.start
            else:
                line, col, offset = 1, 1, 0
            self._flow_add_binding(bid, field, "field", line, col, offset, "fn",
                                   receiver=receiver, field=field)
        return bid

    def _flow_mark_escaped(self, bid: Optional[str]) -> None:
        if bid and bid in self.flow_bindings:
            self.flow_bindings[bid]["escaped"] = True

    def _flow_ref_pos(self, node: Any, lo: int, hi: int) -> Tuple[int, int, int, int]:
        ext = self.extents.expr_extent(node, lo, hi)
        if ext is not None and ext[0] < len(self.tokens):
            start_tok = self.tokens[ext[0]]
            end_tok = self.tokens[max(ext[0], ext[1] - 1)]
            return start_tok.line, start_tok.col, start_tok.start, end_tok.end
        coord = getattr(node, "coord", None)
        line = int(getattr(coord, "line", 1) or 1)
        col = int(getattr(coord, "column", 1) or 1)
        offset = self.index.offset_of(line, col)
        return line, col, offset, offset + 1

    def _flow_mark_address(self, node: Any, lo: int, hi: int) -> None:
        _c, _cp, _pe = _pycparser()
        if node is None:
            return
        if isinstance(node, _c.ID):
            self._flow_mark_escaped(self._flow_resolve(node.name))
        elif isinstance(node, _c.StructRef) and isinstance(node.field, _c.ID):
            info = self._member_info(node, lo, hi)
            if info is not None:
                core, _display, receiver, field = info
                self._flow_mark_escaped(self._flow_ensure_field(receiver, field, core[0]))
        elif isinstance(node, _c.ArrayRef):
            self._flow_mark_address(node.name, lo, hi)
        elif isinstance(node, _c.Cast):
            self._flow_mark_address(node.expr, lo, hi)
        elif isinstance(node, _c.UnaryOp) and (node.op or "") == "*":
            self._flow_mark_address(node.expr, lo, hi)

    def _flow_ref_append(self, refs: List[Dict[str, Any]], pos: Tuple[int, int, int, int],
                         name: str, display: str, binding: Optional[str], role: str,
                         arg_index: Optional[int]) -> None:
        line, col, offset, _end = pos
        refs.append({"name": name, "display": display, "binding": binding,
                     "offset": offset, "line": line, "col": col,
                     "role": role, "arg_index": arg_index})

    def _flow_expr_refs(self, node: Any, lo: int, hi: int, role: str = "value",
                        arg_index: Optional[int] = None) -> List[Dict[str, Any]]:
        refs: List[Dict[str, Any]] = []
        try:
            self._flow_collect_refs(node, lo, hi, role, arg_index, refs)
        except Exception:
            self.flow_failed = True
        return refs

    def _flow_collect_refs(self, node: Any, lo: int, hi: int, role: str,
                           arg_index: Optional[int], refs: List[Dict[str, Any]]) -> None:
        _c, _cp, _pe = _pycparser()
        if node is None:
            return
        if isinstance(node, _c.ID):
            pos = self._flow_ref_pos(node, lo, hi)
            self._flow_ref_append(refs, pos, node.name, node.name,
                                  self._flow_resolve(node.name), role, arg_index)
            return
        if isinstance(node, _c.StructRef):
            if isinstance(node.field, _c.ID):
                info = self._member_info(node, lo, hi)
                if info is not None:
                    core, display, receiver, field = info
                    bid = self._flow_ensure_field(receiver, field, core[0])
                    tok = self.tokens[core[0]]
                    end_tok = self.tokens[max(core[0], core[1] - 1)]
                    self._flow_ref_append(refs, (tok.line, tok.col, tok.start, end_tok.end),
                                          field, display, bid, role, arg_index)
            return
        if isinstance(node, _c.FuncCall):
            flat = role == "condition"
            callee_role = role if flat else "callee"
            arg_role = role if flat else "argument"
            callee = node.name
            if isinstance(callee, _c.ID):
                pos = self._flow_ref_pos(callee, lo, hi)
                self._flow_ref_append(refs, pos, callee.name, callee.name,
                                      self._flow_resolve(callee.name), callee_role, arg_index)
            elif isinstance(callee, _c.StructRef):
                info = self._member_info(callee, lo, hi)
                if info is not None:
                    core, display, receiver, field = info
                    bid = self._flow_ensure_field(receiver, field, core[0])
                    tok = self.tokens[core[0]]
                    end_tok = self.tokens[max(core[0], core[1] - 1)]
                    self._flow_ref_append(refs, (tok.line, tok.col, tok.start, end_tok.end),
                                          field, display, bid, callee_role, arg_index)
            else:
                self._flow_collect_refs(callee, lo, hi, callee_role, arg_index, refs)
            parts = self._arg_extents(node, lo, hi)
            args = list(node.args.exprs) if node.args is not None else []
            for idx, arg in enumerate(args):
                bounds = parts[idx] if idx < len(parts) else (lo, hi)
                slot = arg_index if arg_index is not None else idx
                self._flow_collect_refs(arg, bounds[0], bounds[1], arg_role, slot, refs)
            return
        if isinstance(node, _c.UnaryOp):
            op = node.op or ""
            if op in ("sizeof", "_Alignof"):
                return
            if op == "&":
                self._flow_mark_address(node.expr, lo, hi)
            self._flow_collect_refs(node.expr, lo, hi, role, arg_index, refs)
            return
        if isinstance(node, _c.BinaryOp):
            self._flow_collect_refs(node.left, lo, hi, role, arg_index, refs)
            self._flow_collect_refs(node.right, lo, hi, role, arg_index, refs)
            return
        if isinstance(node, _c.TernaryOp):
            self._flow_collect_refs(node.cond, lo, hi, role, arg_index, refs)
            self._flow_collect_refs(node.iftrue, lo, hi, role, arg_index, refs)
            self._flow_collect_refs(node.iffalse, lo, hi, role, arg_index, refs)
            return
        if isinstance(node, _c.Cast):
            self._flow_collect_refs(node.expr, lo, hi, role, arg_index, refs)
            return
        if isinstance(node, _c.ArrayRef):
            self._flow_collect_refs(node.name, lo, hi, role, arg_index, refs)
            self._flow_collect_refs(node.subscript, lo, hi, role, arg_index, refs)
            return
        if isinstance(node, _c.Assignment):
            self._flow_collect_refs(node.lvalue, lo, hi, role, arg_index, refs)
            self._flow_collect_refs(node.rvalue, lo, hi, role, arg_index, refs)
            return
        if isinstance(node, _c.ExprList):
            for sub in node.exprs or []:
                self._flow_collect_refs(sub, lo, hi, role, arg_index, refs)
            return
        if isinstance(node, (_c.InitList, _c.CompoundLiteral)):
            init = getattr(node, "init", None)
            if init is not None:
                self._flow_collect_refs(init, lo, hi, role, arg_index, refs)
            return
        if isinstance(node, _c.NamedInitializer):
            self._flow_collect_refs(node.expr, lo, hi, role, arg_index, refs)
            return
        if isinstance(node, _c.Constant):
            return
        for _name, child in node.children():
            if isinstance(child, list):
                for item in child:
                    if isinstance(item, _c.Node):
                        self._flow_collect_refs(item, lo, hi, role, arg_index, refs)
            elif isinstance(child, _c.Node):
                self._flow_collect_refs(child, lo, hi, role, arg_index, refs)

    def _flow_event(self, name: str, binding: str, kind: str, op: str, pos: Tuple[int, int, int, int],
                    target: str, rhs_text: str, details: Sequence[Dict[str, Any]],
                    refs: List[Dict[str, Any]], unknown: bool = False) -> None:
        line, col, offset, end = pos
        self.flow_events.append({
            "id": "pending", "binding": binding, "name": name, "kind": kind,
            "line": line, "col": col, "offset": offset, "end_offset": end,
            "op": op, "target": target, "rhs_text": rhs_text,
            "guards": _flow_c_guards(details), "loop": self.flow_loop_depth > 0,
            "try": False,
            "unknown": bool(unknown or self.flow_bindings.get(binding, {}).get("escaped")),
            "refs": refs, "_seq": self.flow_seq,
        })
        self.flow_seq += 1

    def _flow_receiver_escaped(self, receiver: str) -> bool:
        receiver = (receiver or "").strip()
        if not receiver:
            return False
        base = receiver.split("->")[0].split(".")[0].strip()
        bid = None
        for scope in reversed(self.flow_scopes):
            bid = scope["names"].get(base)
            if bid:
                break
        return bool(bid and self.flow_bindings.get(bid, {}).get("escaped"))

    # -- registration helpers for structural emitters ----------------------
    def _flow_register_branch(self, cond: Any, lo: int, hi: int, details: Any = ()) -> None:
        if cond is None:
            return
        try:
            ext = self.extents.expr_extent(cond, lo, hi)
            if ext is None:
                return
            refs = self._flow_expr_refs(cond, lo, hi, role="condition")
            text = self.extents.text(ext)
            self.flow_site_info[("branch", ext[0], ext[1])] = {
                "refs": refs, "target": {"binding": None, "display": text},
                "unknown": False,
            }
        except Exception:
            self.flow_failed = True

    def _emit(self, category: str, extent: Tuple[int, int], guards, details, **data) -> None:
        flow_refs = data.pop("flow_refs", None)
        flow_target = data.pop("flow_target", None)
        flow_unknown = data.pop("flow_unknown", False)
        offsets = self.extents._span_offsets(extent)
        before = len(self.sites)
        _SiteWalker._emit(self, category, extent, guards, details, **data)
        if len(self.sites) == before or offsets is None:
            return
        try:
            start, end = offsets
            payload = self.flow_site_info.pop((category, extent[0], extent[1]), None)
            if payload is None and category in ("read", "write"):
                display = str(data.get("display") or "")
                receiver = str(data.get("receiver") or "")
                field = str(data.get("field") or "")
                if display and field:
                    bid = self._flow_ensure_field(receiver, field, extent[0])
                    tok = self.tokens[extent[0]]
                    end_tok = self.tokens[max(extent[0], extent[1] - 1)]
                    ref = {"name": field, "display": display, "binding": bid,
                           "offset": tok.start, "line": tok.line, "col": tok.col,
                           "role": "target", "arg_index": None}
                    payload = {"refs": [ref], "target": {"binding": bid, "display": display},
                               "unknown": self._flow_receiver_escaped(receiver)}
            if payload is None:
                payload = {"refs": flow_refs or [], "target": flow_target or
                           {"binding": None, "display": str(data.get("display") or data.get("test") or "")},
                           "unknown": bool(flow_unknown)}
            site = self.sites[-1]
            line = int(site.get("line") or 1)
            col = int(site.get("col") or 1)
            self.flow_sites["%d:%d:%s" % (line, col, category)] = {
                "category": category, "line": line, "col": col,
                "guards": _flow_c_guards(details),
                "target": payload.get("target") or {"binding": None, "display": ""},
                "refs": payload.get("refs") or [],
                "loop": self.flow_loop_depth > 0, "try": False,
                "unknown": bool(payload.get("unknown")),
            }
        except Exception:
            self.flow_failed = True

    # -- scope hooks -------------------------------------------------------
    def run(self, pairs, open_tok: int, close_tok: int):
        self.flow_top_block = True
        try:
            for spec in self.flow_params:
                name = spec["name"]
                self._flow_event(name, spec["binding"], "param", "",
                                 (int(spec["line"]), int(spec["col"]), int(spec["offset"]),
                                  int(spec["offset"]) + len(name)), name, "", (), [])
        except Exception:
            self.flow_failed = True
        return _SiteWalker.run(self, pairs, open_tok, close_tok)

    def _walk_block(self, pairs, open_tok: int, close_tok: int, guards, details):
        pushed = False
        if self.flow_top_block:
            self.flow_top_block = False
        else:
            try:
                self._flow_push_scope(open_tok)
                pushed = True
            except Exception:
                self.flow_failed = True
        try:
            return _SiteWalker._walk_block(self, pairs, open_tok, close_tok, guards, details)
        finally:
            if pushed:
                self._flow_pop_scope()

    # -- calls -------------------------------------------------------------
    def _call_site(self, node: Any, lo: int, hi: int, guards, details) -> None:
        _c, _cp, _pe = _pycparser()
        try:
            core = self._core_call_extent(node, lo, hi)
        except Exception:
            core = None
        if core is None:
            _SiteWalker._call_site(self, node, lo, hi, guards, details)
            return
        try:
            refs = self._flow_expr_refs(node, lo, hi, role="value")
            callee = node.name
            callee_display = ""
            callee_binding = None
            indirect = True
            if isinstance(callee, _c.ID):
                callee_display = callee.name
                callee_binding = self._flow_resolve(callee.name)
                known_callable = bool(
                    callee_binding
                    and self.flow_bindings.get(callee_binding, {}).get("callable"))
                indirect = callee_binding is not None and not known_callable
                if indirect:
                    self._flow_mark_escaped(callee_binding)
            elif isinstance(callee, _c.StructRef) and isinstance(callee.field, _c.ID):
                info = self._member_info(callee, lo, hi)
                if info is not None:
                    core2, display, receiver, field = info
                    callee_display = display
                    callee_binding = self._flow_ensure_field(receiver, field, core2[0])
                    self._flow_mark_escaped(callee_binding)
            elif isinstance(callee, _c.UnaryOp) and callee.op == "*":
                inner = callee.expr
                if isinstance(inner, _c.ID):
                    callee_display = "*" + inner.name
                    callee_binding = self._flow_resolve(inner.name)
                    known_callable = bool(
                        callee_binding
                        and self.flow_bindings.get(callee_binding, {}).get("callable"))
                    if known_callable:
                        indirect = False
                    else:
                        self._flow_mark_escaped(callee_binding)
                elif isinstance(inner, _c.StructRef) and isinstance(inner.field, _c.ID):
                    info = self._member_info(inner, lo, hi)
                    if info is not None:
                        core2, display, receiver, field = info
                        callee_display = "*" + display
                        callee_binding = self._flow_ensure_field(receiver, field, core2[0])
                        self._flow_mark_escaped(callee_binding)
            self.flow_site_info[("call", core[0], core[1])] = {
                "refs": refs,
                "target": {"binding": callee_binding, "display": callee_display},
                "unknown": bool(indirect),
            }
            # Arguments whose address is taken (&slot) are escaped while refs
            # are collected; passing a value argument to an unresolved callee
            # does not by itself make that value's later reads unknown.
        except Exception:
            self.flow_failed = True
        _SiteWalker._call_site(self, node, lo, hi, guards, details)

    # -- targets / assignments --------------------------------------------
    def _walk_target(self, target: Any, lo: int, hi: int, guards, details,
                     operator: str, source: str, *, update: bool = False,
                     flow_rvalue: Any = None, flow_rvalue_bounds: Any = None) -> None:
        _c, _cp, _pe = _pycparser()
        try:
            if isinstance(target, _c.ID):
                bid = self._flow_resolve(target.name)
                if bid is not None:
                    if isinstance(flow_rvalue, _c.ID) \
                            and flow_rvalue.name in self.flow_known_functions:
                        self.flow_bindings[bid]["callable"] = True
                    pos = self._flow_ref_pos(target, lo, hi)
                    kind = "update" if (update or operator != "=") else "assign"
                    rhs_refs: List[Dict[str, Any]] = []
                    rhs_text = ""
                    if flow_rvalue is not None:
                        bounds = flow_rvalue_bounds or (lo, hi)
                        rhs_refs = self._flow_expr_refs(flow_rvalue, bounds[0], bounds[1],
                                                        role="value")
                        ext = self.extents.expr_extent(flow_rvalue, bounds[0], bounds[1])
                        rhs_text = self.extents.text(ext) if ext is not None else ""
                    self._flow_event(target.name, bid, kind, operator, pos, target.name,
                                     rhs_text, details, rhs_refs)
            elif isinstance(target, _c.StructRef) and isinstance(target.field, _c.ID):
                info = self._member_info(target, lo, hi)
                if info is not None:
                    core, display, receiver, field = info
                    bid = self._flow_ensure_field(receiver, field, core[0])
                    tok = self.tokens[core[0]]
                    end_tok = self.tokens[max(core[0], core[1] - 1)]
                    target_ref = {"name": field, "display": display, "binding": bid,
                                  "offset": tok.start, "line": tok.line, "col": tok.col,
                                  "role": "target", "arg_index": None}
                    rhs_refs = []
                    rhs_text = ""
                    if flow_rvalue is not None:
                        bounds = flow_rvalue_bounds or (lo, hi)
                        rhs_refs = self._flow_expr_refs(flow_rvalue, bounds[0], bounds[1],
                                                        role="value")
                        ext = self.extents.expr_extent(flow_rvalue, bounds[0], bounds[1])
                        rhs_text = self.extents.text(ext) if ext is not None else ""
                    kind = "update" if (update or operator != "=") else "assign"
                    unknown = self._flow_receiver_escaped(receiver)
                    self._flow_event(field, bid, kind, operator,
                                     (tok.line, tok.col, tok.start, end_tok.end),
                                     display, rhs_text, details, rhs_refs, unknown=unknown)
                    self.flow_site_info[("write", core[0], core[1])] = {
                        "refs": [target_ref] + rhs_refs,
                        "target": {"binding": bid, "display": display},
                        "unknown": bool(unknown),
                    }
            else:
                # Writes through pointers/array elements alias storage: keep
                # later reads honest by escaping the base binding.
                self._flow_mark_address(target, lo, hi)
        except Exception:
            self.flow_failed = True
        _SiteWalker._walk_target(self, target, lo, hi, guards, details, operator, source,
                                 update=update)

    def _walk_assignment(self, node: Any, lo: int, hi: int, guards, details) -> None:
        _c, _cp, _pe = _pycparser()
        full_ext = self.extents.expr_extent(node, lo, hi)
        hi = max(lo, hi)
        lval_ext = self.extents.expr_extent(node.lvalue, lo, hi)
        lval_end = lval_ext[1] if lval_ext is not None else lo
        op_tok = lval_end
        while op_tok < hi and self.tokens[op_tok].text not in (
                "=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>="):
            op_tok += 1
        rhs_lo = min(op_tok + 1, hi)
        source = self.extents.text(full_ext)
        op = node.op or "="
        self._walk_target(node.lvalue, lo, hi, guards, details, op, source,
                          flow_rvalue=node.rvalue, flow_rvalue_bounds=(rhs_lo, hi))
        self._walk_expr(node.rvalue, rhs_lo, hi, guards, details)

    def _walk_update(self, node: Any, lo: int, hi: int, guards, details) -> None:
        full_ext = self.extents.expr_extent(node, lo, hi)
        op_raw = node.op or ""
        op = "++" if "++" in op_raw else "--"
        source = self.extents.text(full_ext)
        self._walk_target(node.expr, lo, hi, guards, details, op, source, update=True)

    # -- declarations ------------------------------------------------------
    def _flow_name_token(self, name: str, start_tok: int, end_tok: int,
                         after: int = -1) -> Optional[int]:
        tokens = self.tokens
        lo = max(0, start_tok)
        hi = min(len(tokens), max(lo + 1, end_tok))
        found = None
        for idx in range(max(lo, after + 1), hi):
            tok = tokens[idx]
            if tok.kind == "ident" and tok.text == name:
                found = idx
                if idx + 1 >= hi or tokens[idx + 1].text in ("=", ",", ";", ")", "["):
                    break
        return found

    def _flow_decl(self, node: Any, start_tok: int, end_tok: int, guards, details,
                   after: int = -1) -> int:
        _c, _cp, _pe = _pycparser()
        name = getattr(node, "name", None)
        if not name:
            return after
        tok_idx = self._flow_name_token(name, start_tok, end_tok, after=after)
        if tok_idx is None:
            tok_idx = start_tok if 0 <= start_tok < len(self.tokens) else 0
        tok = self.tokens[tok_idx]
        bid = self._flow_declare(name, tok.line, tok.col, tok.start)
        init = getattr(node, "init", None)
        if isinstance(init, _c.ID) and init.name in self.flow_known_functions:
            self.flow_bindings[bid]["callable"] = True
        if init is not None:
            eq = None
            for idx in range(tok_idx + 1, min(len(self.tokens), max(tok_idx + 1, end_tok))):
                if self.tokens[idx].text == "=":
                    eq = idx
                    break
            lo = (eq + 1) if eq is not None else tok_idx + 1
            hi = min(len(self.tokens), max(lo + 1, end_tok))
            ext = self.extents.expr_extent(init, lo, hi)
            rhs_text = self.extents.text(ext) if ext is not None else ""
            refs = self._flow_expr_refs(init, lo, hi, role="value")
            self._flow_event(name, bid, "init", "=", (tok.line, tok.col, tok.start, tok.end),
                             name, rhs_text, details, refs)
        return tok_idx

    def _walk_stmt(self, node: Any, hint_tok: int, guards, details):
        _c, _cp, _pe = _pycparser()
        try:
            if isinstance(node, _c.Decl):
                ntok = self.index.node_tok(node)
                start_tok = ntok if ntok is not None else hint_tok
                end_tok = self.index.stmt_end(start_tok) if start_tok is not None else None
                if end_tok is not None:
                    self._flow_decl(node, start_tok, end_tok, guards, details)
            elif isinstance(node, _c.DeclList):
                ntok = self.index.node_tok(node)
                start_tok = ntok if ntok is not None else hint_tok
                end_tok = self.index.stmt_end(start_tok) if start_tok is not None else None
                if end_tok is not None:
                    after = start_tok
                    for decl in node.decls or []:
                        after = self._flow_decl(decl, start_tok, end_tok, guards, details,
                                                after=after)
        except Exception:
            self.flow_failed = True
        return _SiteWalker._walk_stmt(self, node, hint_tok, guards, details)

    # -- control flow hooks ------------------------------------------------
    def _walk_if(self, node: Any, start_tok: int, end_tok: int, guards, details):
        try:
            parens = self.index.header_parens(start_tok)
            if parens is not None:
                self._flow_register_branch(node.cond, parens[0] + 1, parens[1], details)
        except Exception:
            self.flow_failed = True
        return _SiteWalker._walk_if(self, node, start_tok, end_tok, guards, details)

    def _walk_while(self, node: Any, start_tok: int, guards, details):
        try:
            parens = self.index.header_parens(start_tok)
            if parens is not None:
                self._flow_register_branch(node.cond, parens[0] + 1, parens[1], details)
        except Exception:
            self.flow_failed = True
        self.flow_loop_depth += 1
        try:
            return _SiteWalker._walk_while(self, node, start_tok, guards, details)
        finally:
            self.flow_loop_depth -= 1

    def _walk_for(self, node: Any, start_tok: int, guards, details):
        _c, _cp, _pe = _pycparser()
        pushed = False
        try:
            self._flow_push_scope(start_tok)
            pushed = True
            init = node.init
            if isinstance(init, _c.DeclList):
                after = start_tok
                for decl in init.decls or []:
                    after = self._flow_decl(decl, start_tok + 1, self.index.stmt_end(start_tok),
                                            guards, details, after=after)
            elif isinstance(init, _c.Decl):
                self._flow_decl(init, start_tok + 1, self.index.stmt_end(start_tok),
                                guards, details)
        except Exception:
            self.flow_failed = True
        try:
            header = self._walk_for_header(start_tok)
            if header is not None and node.cond is not None:
                self._flow_register_branch(node.cond, header[5], header[6], details)
        except Exception:
            self.flow_failed = True
        self.flow_loop_depth += 1
        try:
            return _SiteWalker._walk_for(self, node, start_tok, guards, details)
        finally:
            self.flow_loop_depth -= 1
            if pushed:
                self._flow_pop_scope()

    def _walk_do(self, node: Any, start_tok: int, *, hints_end: int, guards, details):
        _body_end = start_tok + 1
        self.flow_loop_depth += 1
        try:
            _body_end, _post, _exits = self._walk_body(node.stmt, start_tok + 1, guards, details)
            parens = self.index.header_parens(_body_end)
            if parens is None:
                return []
            open_tok, close_tok, _after = parens
            cond_ext = self.extents.expr_extent(node.cond, open_tok + 1, close_tok)
            cond_text, cond_line = self._guard_text(cond_ext)
            if cond_ext is not None:
                self._flow_register_branch(node.cond, open_tok + 1, close_tok, details)
                cond_span = (self.index.span(*self.extents._span_offsets(cond_ext)).to_dict()
                             if self.extents._span_offsets(cond_ext) else None)
                self._emit("branch", cond_ext, guards, details, test=cond_text, kind="do",
                           condition_span=cond_span,
                           statement_line=self.tokens[_body_end].line
                           if _body_end < len(self.tokens) else cond_line,
                           statement_span=self.index.span(*self._span_tokens(start_tok, hints_end)).to_dict())
            self._walk_expr(node.cond, open_tok + 1, close_tok, guards, details)
            if node.cond is not None and not self._contains_break(node.stmt):
                return [(cond_text, False, cond_line)]
            return []
        except Exception:
            self.flow_failed = True
            return []
        finally:
            self.flow_loop_depth -= 1

    def _walk_ternary(self, node: Any, lo: int, hi: int, guards, details) -> None:
        try:
            cond_ext = self.extents.expr_extent(node.cond, lo, hi)
            if cond_ext is not None:
                self._flow_register_branch(node.cond, lo, hi, details)
        except Exception:
            self.flow_failed = True
        _SiteWalker._walk_ternary(self, node, lo, hi, guards, details)

    def _walk_switch(self, node: Any, start_tok: int, guards, details) -> None:
        try:
            parens = self.index.header_parens(start_tok)
            if parens is not None:
                self._flow_register_branch(node.cond, parens[0] + 1, parens[1], details)
        except Exception:
            self.flow_failed = True
        _SiteWalker._walk_switch(self, node, start_tok, guards, details)

    # -- output ------------------------------------------------------------
    def flow_dict(self) -> Optional[Dict[str, Any]]:
        if self.flow_failed:
            return None
        events = sorted(self.flow_events,
                        key=lambda item: (item["offset"], item["col"], item["line"],
                                          item.get("_seq", 0)))
        for index, event in enumerate(events):
            event["id"] = "ev:%s:%d:%d" % (self.name, index, event["offset"])
            event.pop("_seq", None)
        bindings = [dict(self.flow_bindings[bid]) for bid in self.flow_binding_order
                    if bid in self.flow_bindings]
        return {
            "version": FLOW_VERSION, "language": "c", "function": self.name,
            "params": list(self.flow_params), "bindings": bindings,
            "events": events, "sites": dict(self.flow_sites),
        }
