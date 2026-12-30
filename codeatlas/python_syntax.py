"""Structural Python syntax operations for G2/G3 (syntax evidence, no proofs).

The existing :mod:`codeatlas.python_structure` layer returns declarations, calls
and imports and is kept byte-for-byte compatible (its public result has a fixed
key set).  This module adds the operations needed by the unified evidence and
control-flow layers without changing that contract:

``analyze_file(path, text) -> dict``
    Everything ``python_structure.analyze_file`` returns, plus
    ``info["operations"]`` keyed by caller key (``""`` for module level) and
    every function key (including duplicate ``#2`` keys).  Runs under Python
    3.9 and 3.12; modern syntax is recovered through
    :mod:`codeatlas.python_compat` exactly as for ``analyze_file``.

``extract_operations(path, text) -> dict``
    Just the ``operations`` mapping (convenience; it still parses the source).

Operation categories
====================

Every site is a JSON-friendly dict sharing these fields::

    category          "call" | "read" | "write" | "branch"
    caller            caller key ("", "Class.method", "outer.inner", "foo#2", ...)
    caller_key        alias of caller (same convention as python_structure.calls)
    caller_qualname   source-level dotted name ("" at module level)
    line, col         1-based start of ``span`` (col = AST byte column + 1)
    end_line, end_col 1-based end
    span              {"start_line","start_col","end_line","end_col",
                       "start_offset","end_offset"}
    guards            legacy string guards, in evaluation order; false
                      conditions are written "!(<text>)"
    guard_details     [{"text","taken","line","kind","col"}, ...] -- see below
    op_key            f"{caller}:{category}:{start_offset}:{end_offset}"
    class_name / class_qualname / class_key
                      nearest enclosing class (None at module level), matching
                      python_structure.functions[*].class_*
    dead_code         True when the site is in a block proven unreachable by a
                      preceding return/raise (syntax is still reported)
    lambda_body       True when the site is inside a lambda body (the caller is
                      still the enclosing def, matching python_structure.calls;
                      the body is deferred, so enclosing guards are reset)
    ordinal           emission order (stable tie-breaker)
    index             position in the final sorted list for this caller

Offsets are UTF-8 **byte** offsets into the original text (including a UTF-8
BOM when present).  ``line``/``col`` follow the existing AST convention
(``col_offset + 1``, which is a byte column for non-ASCII lines), so
``text.encode("utf-8")[start_offset:end_offset].decode("utf-8")`` yields the
exact source slice for every site.  ``span`` for call sites has the same
line/col/end as the matching entry in ``info["calls"]`` (whose offsets remain 0).

Guard semantics
---------------

``guard_details`` entries are ``{"text", "taken", "line", "kind", "col"}``:
``text`` is the exact condition/pattern text (no surrounding parentheses),
``taken`` is the truth value the guarded site requires (``True`` = condition
holds, ``False`` = condition does not hold), ``line``/``col`` point at the
condition start and ``kind`` identifies where it came from:

``if`` / ``elif`` / ``else``
    Branch bodies carry the test text with ``taken=True``; ``elif`` and
    ``else`` bodies also carry earlier tests with ``taken=False``.  An ``else``
    or ``elif`` branch site itself carries the guards active before its header.
``ternary``
    ``IfExp`` body/orelse expressions carry the test with ``taken=True/False``.
``short_circuit``
    Right operands of ``and``/``or`` carry each earlier operand with
    ``taken=True`` (and) or ``False`` (or).
``case`` / ``match_guard``
    Case bodies require the pattern match (``taken=True``, text = pattern) and
    the case guard when present (``taken=True``).  Wildcard/capture patterns are
    irrefutable and contribute no pattern guard of their own.  Later cases carry
    earlier case conditions as ``taken=False`` (text is the pattern, the guard
    for an irrefutable capture with a guard, or ``"(<pattern>) and (<guard>)"``
    for a guarded non-irrefutable pattern).  Pattern/guard expressions are
    evaluated under the preceding case negations.
``early_exit``
    Statements following ``if cond: return/raise`` (with no fallthrough on the
    true path) carry the test with ``taken=False``; the dual ``if cond: ... else:
    return/raise`` carries ``taken=True``.  Chained ``elif`` tests accumulate.
``comprehension``
    Comprehension elements/iterables carry preceding ``if`` filters with
    ``taken=True``.

``guards`` is derived mechanically: ``text`` when ``taken`` else
``"!(<text>)"``.  No guard is invented for constructs not listed here (for
example loop conditions and ``try`` handlers are not encoded as guards).
Ambiguous syntax is represented as unreachable/deferred rather than guessed.

Category fields
===============

``call``
    All fields of the matching ``info["calls"]`` entry (``callee_spelling``,
    ``callee_name``, ``callee_base``, ``is_attribute``, counts, ``caller_key``,
    ...), plus: ``callee_expr`` (alias of ``callee_spelling``), ``receiver``
    (alias of ``callee_base`` or ``""``), ``callee_span``, ``args`` (exact texts
    of every argument in source order; keywords appear as ``name=value`` /
    ``**value``), ``positional_args``, ``keyword_args``
    (``{"name","text","display"}``; ``name`` is None for ``**``), ``arg_sites``
    (ordered per-argument spans/kind/value text), ``awaited`` (direct operand of
    ``await``), ``constructor`` (always False; Python has no ``new``) and
    binding hints (see below).  Calls in decorators, defaults, annotations and
    lambda bodies use the same caller attribution as python_structure.
``read`` / ``write``
    Explicit member/attribute accesses (``self.x``, ``obj.x``, ``module.attr``,
    chains ``self.store.count``).  ``receiver`` is the normalised spelling of
    the base expression, ``receiver_text`` the exact source slice, ``field`` the
    attribute name, ``display`` the exact full access text, ``operator`` the
    assignment operator (``"="``, ``"+="``, ``"for"``, ``"as"``, ``"del"``, or
    ``""`` for reads).  Writes additionally carry ``write_kind``
    (``assign|augassign|annassign|for|with|comprehension|delete``), ``source``
    (exact enclosing statement text), ``statement_span``, ``value_text`` and
    ``value_span``.  An attribute used directly as a call callee is *not* a
    read; its receiver expression is still traversed (so ``self.store.get()``
    yields a read of ``self.store`` and a call).  For augmented assignment the
    target attribute yields a read then a write (old value and new value).
    Dict/list patterns and pattern captures bind locals, never fields.  Writes
    through subscripts (``obj.arr[i] = ...``) are intentionally not emitted as
    field writes; ``obj.arr`` and ``i`` are still traversed for reads/calls.
    Annotation-only ``self.x: int`` is not a runtime write and emits no write
    (the annotation expression is traversed); ``self.x: int = 1`` is a write.
``branch``
    ``kind`` is ``if | elif | else | ternary | match | case``; ``test`` is the
    exact condition/subject/pattern text (``""`` for ``else``), ``test_span`` is
    the condition/pattern (or full ``IfExp``) span, and ``test_line``/``test_col``
    locate the condition.  ``if``/``elif``/``else``/``match``/``case`` site spans
    cover their header from keyword through the colon; ``ternary`` covers the
    whole ``IfExp``.  ``else`` sites exist so every branch construct is visible
    even though they have no test; their guards hold the preceding false tests.
    ``match``/``case`` add ``subject``/``subject_span``; cases add ``pattern``,
    ``pattern_span``, ``guard_expr`` (or None), ``guard_span`` and ``condition``
    (pattern, or ``"(<pattern>) and (<guard>)"``).

Scope and shadowing hints
=========================

Call and member sites carry ``receiver_binding`` (``local|enclosing|class|module|
unknown``), ``receiver_binding_kinds`` (e.g. ``["import"]``, ``["param"]``,
``["self_param"]``, ``["assign"]``, ``["pattern"]``), ``receiver_base``,
``receiver_is_local``, ``receiver_is_self`` and ``receiver_is_cls``.  Name
calls carry ``callee_binding``, ``callee_binding_kinds`` and
``callee_is_local_binding``.  A name bound by a parameter, assignment, pattern
capture, import, nested def/class or comprehension target is resolved with
static Python scoping: functions do not see class scopes, class bodies do not
see enclosing class scopes, and ``global``/``nonlocal`` declarations are
honoured.  ``receiver_is_self`` is true only when ``self`` resolves to a method's
own ``self`` parameter (not reassigned or pattern-bound anywhere in that scope;
``@staticmethod`` does not create one).  This is a syntax hint, not a type or
runtime binding proof.

Modern syntax
=============

``match``/``case``, type parameter lists, ``type`` aliases, ``except*`` and
other syntax accepted by Python 3.12 are analysed natively on 3.12 and through
the isolated child backend on 3.9.  Functions, classes and calls inside case
bodies are reported normally; pattern captures are tracked as locals; value
patterns such as ``case Color.RED`` are reads.  Syntactic fallthrough after a
``match`` is not encoded as a guard.
"""
from __future__ import annotations

import ast
import bisect
import io
import os
import sys
import tokenize
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from . import python_structure as _ps

__all__ = ["analyze_file", "extract_operations", "SITE_CATEGORIES"]

SITE_CATEGORIES = ("call", "read", "write", "branch")

_FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)
_MATCH_NODE = getattr(ast, "Match", None)
_TYPE_ALIAS_NODE = getattr(ast, "TypeAlias", None)
_TRY_STAR = getattr(ast, "TryStar", None)
_TRYS = (ast.Try, _TRY_STAR) if _TRY_STAR is not None else (ast.Try,)
_ASYNC_FOR = getattr(ast, "AsyncFor", None)
_FOR_NODES = (ast.For, _ASYNC_FOR) if _ASYNC_FOR is not None else (ast.For,)
_ASYNC_WITH = getattr(ast, "AsyncWith", None)
_WITH_NODES = (ast.With, _ASYNC_WITH) if _ASYNC_WITH is not None else (ast.With,)

_AUG_OPS = {
    ast.Add: "+=", ast.Sub: "-=", ast.Mult: "*=", ast.Div: "/=",
    ast.FloorDiv: "//=", ast.Mod: "%=", ast.Pow: "**=", ast.MatMult: "@=",
    ast.BitAnd: "&=", ast.BitOr: "|=", ast.BitXor: "^=",
    ast.LShift: "<<=", ast.RShift: ">>=",
}

_EMPTY_HINTS = {
    "receiver_base": None,
    "receiver_binding": "unknown",
    "receiver_binding_kinds": [],
    "receiver_is_local": False,
    "receiver_is_self": False,
    "receiver_is_cls": False,
}
_EMPTY_CALLEE_HINTS = {
    "callee_binding": "unknown",
    "callee_binding_kinds": [],
    "callee_is_local_binding": False,
}


# ---------------------------------------------------------------------------
# Guard helpers
# ---------------------------------------------------------------------------

def _guard_detail(text: str, taken: bool, line: Any, kind: str,
                  col: Any = None) -> Dict[str, Any]:
    detail: Dict[str, Any] = {
        "text": str(text),
        "taken": bool(taken),
        "line": int(line or 1),
        "kind": str(kind),
    }
    if col is not None:
        detail["col"] = int(col)
    return detail


def _guard_string(detail: Dict[str, Any]) -> str:
    text = str(detail.get("text") or "")
    return text if detail.get("taken", True) else "!(" + text + ")"


def _guard_strings(details: Iterable[Dict[str, Any]]) -> List[str]:
    return [_guard_string(detail) for detail in details]


def _node_line_col(node: Any) -> Tuple[int, int]:
    line = int(getattr(node, "lineno", 1) or 1)
    col = int(getattr(node, "col_offset", 0) or 0) + 1
    return line, col


# ---------------------------------------------------------------------------
# Static local bindings (for shadowing / receiver hints)
# ---------------------------------------------------------------------------

def _decorator_key(node: Any) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _collect_scope_bindings(nodes: Sequence[ast.AST], args: Any = None,
                            is_method: bool = False,
                            decorators: Sequence[ast.AST] = ()) -> Dict[str, List[str]]:
    """Collect statically bound names for one scope.

    Does not descend into nested function/class bodies; comprehensions do not
    leak their targets (Python 3) but ``:=`` inside them still binds the
    enclosing function.  Pattern capture names are ordinary function locals.
    """
    out: Dict[str, set] = {}

    def add(name: Any, kind: str) -> None:
        if not name:
            return
        out.setdefault(str(name), set()).add(kind)

    decorator_keys = {_decorator_key(dec) for dec in (decorators or ())}
    if args is not None:
        positional = list(getattr(args, "posonlyargs", []) or []) \
            + list(getattr(args, "args", []) or [])
        for index, arg in enumerate(positional):
            kind = "param"
            if is_method and index == 0 and "staticmethod" not in decorator_keys:
                if arg.arg == "self":
                    kind = "self_param"
                elif arg.arg == "cls":
                    kind = "cls_param"
            add(arg.arg, kind)
        vararg = getattr(args, "vararg", None)
        if vararg is not None:
            add(vararg.arg, "param")
        for arg in getattr(args, "kwonlyargs", []) or []:
            add(arg.arg, "param")
        kwarg = getattr(args, "kwarg", None)
        if kwarg is not None:
            add(kwarg.arg, "param")

    def target(node: Any, kind: str) -> None:
        if node is None:
            return
        if isinstance(node, ast.Name):
            add(node.id, kind)
        elif isinstance(node, (ast.Tuple, ast.List)):
            for element in node.elts:
                target(element, kind)
        elif isinstance(node, ast.Starred):
            target(node.value, kind)

    def pattern(node: Any) -> None:
        if node is None:
            return
        if isinstance(node, ast.MatchAs):
            if node.name:
                add(node.name, "pattern")
            pattern(node.pattern)
        elif isinstance(node, ast.MatchStar):
            if node.name:
                add(node.name, "pattern")
        elif isinstance(node, ast.MatchMapping):
            if node.rest:
                add(node.rest, "pattern")
            for sub in node.patterns:
                pattern(sub)
        elif isinstance(node, ast.MatchSequence):
            for sub in node.patterns:
                pattern(sub)
        elif isinstance(node, ast.MatchOr):
            for sub in node.patterns:
                pattern(sub)
        elif isinstance(node, ast.MatchClass):
            for sub in node.patterns:
                pattern(sub)
            for sub in node.kwd_patterns:
                pattern(sub)

    def expr_walrus(node: Any) -> None:
        if node is None or not isinstance(node, ast.AST):
            return
        if isinstance(node, ast.Lambda):
            for default in (node.args.defaults or []):
                expr_walrus(default)
            for default in (node.args.kw_defaults or []):
                if default is not None:
                    expr_walrus(default)
            return
        if isinstance(node, ast.NamedExpr):
            target(node.target, "walrus")
        for child in ast.iter_child_nodes(node):
            expr_walrus(child)

    def generic(node: Any) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.stmt):
                walk_stmt(child)
            elif isinstance(child, ast.expr):
                expr_walrus(child)
            elif isinstance(child, ast.AST):
                generic(child)

    def walk_stmt(node: Any) -> None:
        if node is None:
            return
        if isinstance(node, _FUNCTION_NODES):
            add(node.name, "def")
            for dec in node.decorator_list:
                expr_walrus(dec)
            for default in (node.args.defaults or []):
                expr_walrus(default)
            for default in (node.args.kw_defaults or []):
                if default is not None:
                    expr_walrus(default)
            return
        if isinstance(node, ast.ClassDef):
            add(node.name, "class")
            for dec in node.decorator_list:
                expr_walrus(dec)
            for base in node.bases:
                expr_walrus(base)
            for keyword in node.keywords:
                expr_walrus(keyword.value)
            return
        if isinstance(node, ast.Import):
            for alias in node.names:
                add(alias.asname or alias.name.split(".")[0], "import")
            return
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "*":
                    continue
                add(alias.asname or alias.name, "import")
            return
        if isinstance(node, ast.Assign):
            for item in node.targets:
                target(item, "assign")
            expr_walrus(node.value)
            return
        if isinstance(node, ast.AnnAssign):
            target(node.target, "assign")
            expr_walrus(node.annotation)
            if node.value is not None:
                expr_walrus(node.value)
            return
        if isinstance(node, ast.AugAssign):
            target(node.target, "assign")
            expr_walrus(node.value)
            return
        if isinstance(node, _FOR_NODES):
            target(node.target, "for")
            expr_walrus(node.iter)
            for sub in node.body:
                walk_stmt(sub)
            for sub in node.orelse:
                walk_stmt(sub)
            return
        if isinstance(node, _WITH_NODES):
            for item in node.items:
                expr_walrus(item.context_expr)
                if item.optional_vars is not None:
                    target(item.optional_vars, "with")
            for sub in node.body:
                walk_stmt(sub)
            return
        if isinstance(node, _TRYS):
            for sub in node.body:
                walk_stmt(sub)
            for handler in node.handlers:
                if handler.name:
                    add(handler.name, "except")
                if handler.type is not None:
                    expr_walrus(handler.type)
                for sub in handler.body:
                    walk_stmt(sub)
            for sub in node.orelse:
                walk_stmt(sub)
            for sub in node.finalbody:
                walk_stmt(sub)
            return
        if isinstance(node, ast.If):
            expr_walrus(node.test)
            for sub in node.body:
                walk_stmt(sub)
            for sub in node.orelse:
                walk_stmt(sub)
            return
        if isinstance(node, ast.While):
            expr_walrus(node.test)
            for sub in node.body:
                walk_stmt(sub)
            for sub in node.orelse:
                walk_stmt(sub)
            return
        if _MATCH_NODE is not None and isinstance(node, _MATCH_NODE):
            expr_walrus(node.subject)
            for case in node.cases:
                pattern(case.pattern)
                if case.guard is not None:
                    expr_walrus(case.guard)
                for sub in case.body:
                    walk_stmt(sub)
            return
        if isinstance(node, ast.Global):
            for name in node.names:
                add(name, "global")
            return
        if isinstance(node, ast.Nonlocal):
            for name in node.names:
                add(name, "nonlocal")
            return
        if isinstance(node, (ast.Expr, ast.Return, ast.Assert, ast.Raise, ast.Delete)):
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.expr):
                    expr_walrus(child)
                elif isinstance(child, ast.AST):
                    generic(child)
            return
        if _TYPE_ALIAS_NODE is not None and isinstance(node, _TYPE_ALIAS_NODE):
            name_node = getattr(node, "name", None)
            if isinstance(name_node, ast.Name):
                add(name_node.id, "type")
            expr_walrus(getattr(node, "value", None))
            for type_param in (getattr(node, "type_params", []) or []):
                expr_walrus(type_param)
            return
        generic(node)

    for item in (nodes or ()):
        walk_stmt(item)
    return {name: sorted(kinds) for name, kinds in out.items()}


# ---------------------------------------------------------------------------
# Source mapping (lines, exact text, UTF-8 byte offsets, tokens)
# ---------------------------------------------------------------------------

class _SourceMap:
    def __init__(self, original_text: str, source: str):
        self.original = original_text
        self.source = source
        self.bom_bytes = 3 if original_text.startswith("\ufeff") else 0
        self.full_bytes = original_text.encode("utf-8")
        self.source_bytes = source.encode("utf-8")
        starts = [0]
        for index, byte in enumerate(self.source_bytes):
            if byte == 10:
                starts.append(index + 1)
        self.line_starts = starts
        self.lines = source.split("\n")
        self.tokens: List[Tuple[str, int, int, int]] = self._tokenize()
        self.token_starts = [token[2] for token in self.tokens]

    def _offset_for_token(self, line: int, char_col: int) -> Optional[int]:
        if line < 1 or line > len(self.lines):
            return None
        text = self.lines[line - 1]
        col = max(0, min(int(char_col), len(text)))
        return (self.bom_bytes + self.line_starts[line - 1]
                + len(text[:col].encode("utf-8")))

    def _tokenize(self) -> List[Tuple[str, int, int, int]]:
        tokens: List[Tuple[str, int, int, int]] = []
        try:
            reader = io.StringIO(self.source).readline
            for token in tokenize.generate_tokens(reader):
                if token.type in (tokenize.ENCODING, tokenize.ENDMARKER,
                                  tokenize.NL, tokenize.NEWLINE, tokenize.INDENT,
                                  tokenize.DEDENT, tokenize.COMMENT):
                    continue
                start = self._offset_for_token(token.start[0], token.start[1])
                end = self._offset_for_token(token.end[0], token.end[1])
                if start is None or end is None:
                    continue
                tokens.append((token.string, token.type, start, end))
        except (tokenize.TokenError, IndentationError, UnicodeDecodeError):
            return []
        return tokens

    def offset_of(self, line: int, byte_col: int) -> int:
        line = int(line or 1)
        if line < 1:
            line = 1
        if line > len(self.line_starts):
            return self.bom_bytes + len(self.source_bytes)
        return self.bom_bytes + self.line_starts[line - 1] + int(byte_col or 0)

    def node_offsets(self, node: Any) -> Tuple[int, int]:
        line = int(getattr(node, "lineno", 1) or 1)
        col = int(getattr(node, "col_offset", 0) or 0)
        end_line = int(getattr(node, "end_lineno", None) or line)
        end_col = getattr(node, "end_col_offset", None)
        if end_col is None:
            end_col = col
        return self.offset_of(line, col), self.offset_of(end_line, int(end_col))

    def span(self, node: Any) -> Dict[str, int]:
        start_line = int(getattr(node, "lineno", 1) or 1)
        start_col = int(getattr(node, "col_offset", 0) or 0) + 1
        end_line = int(getattr(node, "end_lineno", None) or start_line)
        end_col_offset = getattr(node, "end_col_offset", None)
        if end_col_offset is None:
            end_col_offset = getattr(node, "col_offset", 0) or 0
        end_col = int(end_col_offset) + 1
        if end_col < 1:
            end_col = 1
        start_offset, end_offset = self.node_offsets(node)
        return {
            "start_line": start_line, "start_col": start_col,
            "end_line": end_line, "end_col": end_col,
            "start_offset": start_offset, "end_offset": end_offset,
        }

    def span_from_offsets(self, start: int, end: int) -> Dict[str, int]:
        start = max(0, min(int(start), len(self.full_bytes)))
        end = max(start, min(int(end), len(self.full_bytes)))

        def position(offset: int) -> Tuple[int, int]:
            relative = max(0, offset - self.bom_bytes)
            index = bisect.bisect_right(self.line_starts, relative) - 1
            if index < 0:
                index = 0
            if index >= len(self.line_starts):
                index = len(self.line_starts) - 1
            return index + 1, relative - self.line_starts[index] + 1

        start_line, start_col = position(start)
        end_line, end_col = position(end)
        return {
            "start_line": start_line, "start_col": start_col,
            "end_line": end_line, "end_col": end_col,
            "start_offset": start, "end_offset": end,
        }

    def text(self, node: Any) -> str:
        if node is None:
            return ""
        start, end = self.node_offsets(node)
        try:
            return self.full_bytes[start:end].decode("utf-8")
        except (UnicodeDecodeError, IndexError):
            return _ps._unparse(node) or ""

    def tokens_between(self, start: int, end: int) -> List[Tuple[str, int, int, int]]:
        lo = bisect.bisect_left(self.token_starts, start)
        hi = bisect.bisect_left(self.token_starts, end)
        found = []
        for token in self.tokens[lo:hi]:
            if token[2] >= start and token[3] <= end:
                found.append(token)
        return found

    def find_colon(self, after: int, before: int, fallback: int) -> Tuple[int, int]:
        for token in self.tokens_between(after, before):
            if token[0] == ":":
                return token[2], token[3]
        return fallback, fallback + 1

    def find_keyword_before(self, before: int, lower: int,
                            words: Sequence[str]) -> Optional[Tuple[str, int, int, int]]:
        lo = bisect.bisect_left(self.token_starts, lower)
        hi = bisect.bisect_right(self.token_starts, before)
        chosen = None
        for token in self.tokens[lo:hi]:
            if token[0] in words and token[2] >= lower and token[2] <= before:
                chosen = token
        return chosen


# ---------------------------------------------------------------------------
# Scope frames and unreachable/fallthrough analysis helpers
# ---------------------------------------------------------------------------

class _Scope:
    __slots__ = ("kind", "bindings", "parent")

    def __init__(self, kind: str, bindings: Dict[str, List[str]],
                 parent: Optional["_Scope"]):
        self.kind = kind
        self.bindings = bindings
        self.parent = parent


def _pattern_irrefutable(pattern: Any) -> bool:
    if pattern is None:
        return False
    if isinstance(pattern, ast.MatchAs):
        return pattern.pattern is None or _pattern_irrefutable(pattern.pattern)
    if isinstance(pattern, ast.MatchOr):
        return any(_pattern_irrefutable(sub) for sub in pattern.patterns)
    return False


# ---------------------------------------------------------------------------
# Site builder
# ---------------------------------------------------------------------------

class _SiteBuilder:
    def __init__(self, path: str, original_text: str, source: str,
                 info: Dict[str, Any], tree: ast.Module):
        self.path = path
        self.info = info
        self.tree = tree
        self.map = _SourceMap(original_text, source)

        self.operations: Dict[str, List[Dict[str, Any]]] = {}
        for key in [""] + [str(item.get("key")) for item in (info.get("functions") or [])]:
            self.operations.setdefault(key, [])
        self._ordinal = 0
        self._caller_stack: List[Tuple[str, str]] = []
        self._class_stack: List[Dict[str, Any]] = []
        self._stmt_stack: List[ast.AST] = []
        self._scope: Optional[_Scope] = None
        self._scope_stack: List[Optional[_Scope]] = []
        self._module_scope = _Scope(
            "module",
            _collect_scope_bindings(tree.body),
            None,
        )

        self._fn_key_by_span: Dict[Tuple[int, int, int, int], str] = {}
        for item in (info.get("functions") or []):
            span = item.get("span") or {}
            key = (span.get("start_line"), span.get("start_col"),
                   span.get("end_line"), span.get("end_col"))
            self._fn_key_by_span[key] = str(item.get("key"))
        self._class_by_span: Dict[Tuple[int, int, int, int], Dict[str, Any]] = {}
        for item in (info.get("classes") or []):
            span = item.get("span") or {}
            key = (span.get("start_line"), span.get("start_col"),
                   span.get("end_line"), span.get("end_col"))
            self._class_by_span[key] = item
        self._fallback_keys: set = set()

        self._call_lookup: Dict[Tuple[Any, ...], List[Dict[str, Any]]] = {}
        for call in (info.get("calls") or []):
            key = (call.get("caller_key"), call.get("line"), call.get("col"),
                   call.get("end_line"), call.get("end_col"))
            self._call_lookup.setdefault(key, []).append(call)

    # -- context helpers ---------------------------------------------------

    def _current_caller(self) -> Tuple[str, str]:
        if self._caller_stack:
            return self._caller_stack[-1]
        return "", ""

    def _current_class(self) -> Dict[str, Any]:
        if self._class_stack:
            return self._class_stack[-1]
        return {"class_name": None, "class_qualname": None, "class_key": None}

    def _current_statement(self) -> Tuple[str, Dict[str, int]]:
        if not self._stmt_stack:
            return "", {}
        node = self._stmt_stack[-1]
        return self.map.text(node), self.map.span(node)

    def _push_scope(self, kind: str, bindings: Dict[str, List[str]]) -> None:
        # Python scoping: class namespaces are not visible to nested functions
        # or nested class bodies.  The *actual* current scope is restored on
        # pop (it may be a class body), while the new scope's lookup parent
        # skips class scopes.
        self._scope_stack.append(self._scope)
        lookup_parent = self._scope
        while lookup_parent is not None and lookup_parent.kind == "class":
            lookup_parent = lookup_parent.parent
        self._scope = _Scope(kind, bindings, lookup_parent)

    def _pop_scope(self) -> None:
        if self._scope_stack:
            self._scope = self._scope_stack.pop()

    def _resolve_binding(self, name: Optional[str]) -> Tuple[Optional[_Scope], List[str]]:
        if not name:
            return None, []
        scope = self._scope
        hops = 0
        while scope is not None and hops < 64:
            kinds = scope.bindings.get(name)
            if kinds:
                if "global" in kinds and scope.kind == "function":
                    scope = self._module_scope
                    hops += 1
                    continue
                if "nonlocal" in kinds and scope.kind == "function":
                    scope = scope.parent
                    hops += 1
                    continue
                return scope, list(kinds)
            scope = scope.parent
            hops += 1
        return None, []

    def _binding_label(self, scope: Optional[_Scope]) -> str:
        if scope is None:
            return "unknown"
        if scope is self._module_scope or scope.kind == "module":
            return "module"
        if scope.kind == "class":
            return "class"
        if scope.kind == "comprehension":
            return "local"
        if scope is self._scope:
            return "local"
        return "enclosing"

    def _receiver_hints(self, base_name: Optional[str]) -> Dict[str, Any]:
        hints = dict(_EMPTY_HINTS)
        hints["receiver_binding_kinds"] = []
        hints["receiver_base"] = base_name
        if not base_name:
            return hints
        scope, kinds = self._resolve_binding(base_name)
        if scope is None:
            return hints
        binding = self._binding_label(scope)
        hints["receiver_binding"] = binding
        hints["receiver_binding_kinds"] = list(kinds)
        hints["receiver_is_local"] = binding in ("local", "enclosing")
        hints["receiver_is_self"] = kinds == ["self_param"]
        hints["receiver_is_cls"] = kinds == ["cls_param"]
        return hints

    def _callee_hints(self, name: Optional[str]) -> Dict[str, Any]:
        hints = dict(_EMPTY_CALLEE_HINTS)
        hints["callee_binding_kinds"] = []
        if not name:
            return hints
        scope, kinds = self._resolve_binding(name)
        if scope is None:
            return hints
        binding = self._binding_label(scope)
        hints["callee_binding"] = binding
        hints["callee_binding_kinds"] = list(kinds)
        hints["callee_is_local_binding"] = binding in ("local", "enclosing")
        return hints

    # -- emission ----------------------------------------------------------

    def _base(self, category: str, span: Dict[str, int],
              guards: Sequence[Dict[str, Any]], dead: bool,
              lambda_body: bool) -> Dict[str, Any]:
        self._ordinal += 1
        caller_key, caller_qualname = self._current_caller()
        class_info = self._current_class()
        details = [dict(item) for item in guards]
        return {
            "category": category,
            "caller": caller_key,
            "caller_key": caller_key,
            "caller_qualname": caller_qualname,
            "line": span["start_line"],
            "col": span["start_col"],
            "end_line": span["end_line"],
            "end_col": span["end_col"],
            "span": dict(span),
            "guards": _guard_strings(details),
            "guard_details": details,
            "op_key": "%s:%s:%s:%s" % (
                caller_key, category, span["start_offset"], span["end_offset"]),
            "class_name": class_info.get("class_name"),
            "class_qualname": class_info.get("class_qualname"),
            "class_key": class_info.get("class_key"),
            "dead_code": bool(dead),
            "lambda_body": bool(lambda_body),
            "ordinal": self._ordinal,
        }

    def _append(self, site: Dict[str, Any]) -> None:
        caller = site.get("caller") or ""
        self.operations.setdefault(caller, []).append(site)

    def _emit_branch(self, kind: str, test_text: str,
                     test_span: Optional[Dict[str, int]],
                     header_span: Dict[str, int],
                     guards: Sequence[Dict[str, Any]], dead: bool,
                     lambda_body: bool,
                     extra: Optional[Dict[str, Any]] = None) -> None:
        span = test_span if test_span else {}
        site = self._base("branch", header_span, guards, dead, lambda_body)
        site.update({
            "kind": kind,
            "test": test_text,
            "test_span": dict(span),
            "test_line": int(span.get("start_line", header_span["start_line"])),
            "test_col": int(span.get("start_col", header_span["start_col"])),
        })
        if extra:
            site.update(extra)
        self._append(site)

    def _emit_else(self, node: ast.If, token: Optional[Tuple[str, int, int, int]],
                   guards: Sequence[Dict[str, Any]], dead: bool,
                   lambda_body: bool) -> None:
        if token is not None:
            start = token[2]
            first_orelse = self.map.node_offsets(node.orelse[0])[0] \
                if node.orelse else self.map.node_offsets(node)[1]
            _colon_start, colon_end = self.map.find_colon(token[3], first_orelse, token[3])
            header_span = self.map.span_from_offsets(start, colon_end)
        else:
            start = self.map.node_offsets(node.orelse[0])[0] if node.orelse \
                else self.map.node_offsets(node)[0]
            header_span = self.map.span_from_offsets(start, start + 1)
        self._emit_branch("else", "", None, header_span, guards, dead, lambda_body)

    # -- entry -------------------------------------------------------------

    def build(self) -> Dict[str, List[Dict[str, Any]]]:
        self._scope = self._module_scope
        self._walk_block(self.tree.body, [], False, False)
        self._flush_unmatched_calls()
        for sites in self.operations.values():
            sites.sort(key=lambda item: (
                item["span"]["start_line"], item["span"]["start_col"],
                item["span"]["end_line"], item["span"]["end_col"],
                item.get("ordinal", 0)))
            for index, site in enumerate(sites):
                site["index"] = index
        return self.operations

    def _flush_unmatched_calls(self) -> None:
        """Defensive fallback: report any call node the walk did not reach."""
        leftovers: List[Dict[str, Any]] = []
        for bucket in self._call_lookup.values():
            leftovers.extend(bucket)
        for call in leftovers:
            line = int(call.get("line") or 1)
            col = int(call.get("col") or 1)
            end_line = int(call.get("end_line") or line)
            end_col = int(call.get("end_col") or col)
            start_offset = self.map.offset_of(line, col - 1)
            end_offset = self.map.offset_of(end_line, end_col - 1)
            span = self.map.span_from_offsets(start_offset, end_offset)
            caller_key = str(call.get("caller_key") or "")
            caller_qualname = str(call.get("caller_qualname") or "")
            saved_caller = self._caller_stack
            self._caller_stack = [(caller_key, caller_qualname)]
            try:
                site = self._base("call", span, [], False, False)
            finally:
                self._caller_stack = saved_caller
            for key, value in call.items():
                if key != "span":
                    site[key] = value
            site["span"] = span
            site.update({
                "caller": caller_key, "caller_key": caller_key,
                "caller_qualname": caller_qualname,
                "line": span["start_line"], "col": span["start_col"],
                "end_line": span["end_line"], "end_col": span["end_col"],
                "callee_expr": call.get("callee_spelling") or "",
                "receiver": call.get("callee_base") or "",
                "callee_span": {},
                "args": [], "positional_args": [], "keyword_args": [],
                "arg_sites": [], "awaited": False, "constructor": False,
                "guards": [], "guard_details": [],
            })
            site.update(_EMPTY_HINTS)
            site.update(_EMPTY_CALLEE_HINTS)
            self._append(site)

    # -- statements --------------------------------------------------------

    def _walk_block(self, statements: Sequence[ast.AST],
                    guards: Sequence[Dict[str, Any]], dead: bool,
                    lambda_body: bool) -> None:
        active = list(guards)
        unreachable = bool(dead)
        for statement in statements:
            self._walk_block_stmt(statement, active, unreachable, lambda_body)
            if unreachable:
                continue
            effect = self._fallthrough_after(statement)
            if effect == "dead":
                unreachable = True
            elif effect:
                active = active + list(effect)

    def _walk_block_stmt(self, statement: ast.AST,
                         guards: Sequence[Dict[str, Any]], dead: bool,
                         lambda_body: bool) -> None:
        self._stmt_stack.append(statement)
        try:
            self._walk_stmt(statement, guards, dead, lambda_body)
        finally:
            self._stmt_stack.pop()

    def _walk_stmt(self, node: ast.AST,
                   guards: Sequence[Dict[str, Any]], dead: bool,
                   lambda_body: bool) -> None:
        if isinstance(node, _FUNCTION_NODES):
            self._walk_function(node, guards, dead, lambda_body)
            return
        if isinstance(node, ast.ClassDef):
            self._walk_class(node, guards, dead, lambda_body)
            return
        if isinstance(node, ast.Return):
            if node.value is not None:
                self._walk_expr(node.value, guards, dead, False, lambda_body)
            return
        if isinstance(node, ast.Raise):
            if node.exc is not None:
                self._walk_expr(node.exc, guards, dead, False, lambda_body)
            if node.cause is not None:
                self._walk_expr(node.cause, guards, dead, False, lambda_body)
            return
        if isinstance(node, ast.Assign):
            value_text = self.map.text(node.value)
            for target in node.targets:
                self._walk_target(target, guards, dead, "=", "assign",
                                  value_text, node.value, lambda_body)
            self._walk_expr(node.value, guards, dead, False, lambda_body)
            return
        if isinstance(node, ast.AnnAssign):
            annotation = node.annotation
            if node.value is not None:
                self._walk_target(node.target, guards, dead, "=", "annassign",
                                  self.map.text(node.value), node.value, lambda_body)
            else:
                self._walk_target_side(node.target, guards, dead, lambda_body)
            if annotation is not None:
                self._walk_expr(annotation, guards, dead, False, lambda_body)
            if node.value is not None:
                self._walk_expr(node.value, guards, dead, False, lambda_body)
            return
        if isinstance(node, ast.AugAssign):
            operator = _AUG_OPS.get(type(node.op), "?=")
            self._walk_target(node.target, guards, dead, operator, "augassign",
                              self.map.text(node.value), node.value, lambda_body,
                              augmented_read=True)
            self._walk_expr(node.value, guards, dead, False, lambda_body)
            return
        if isinstance(node, ast.Expr):
            self._walk_expr(node.value, guards, dead, False, lambda_body)
            return
        if isinstance(node, ast.If):
            self._walk_if(node, guards, dead, lambda_body, kind="if", previous=())
            return
        if isinstance(node, _FOR_NODES):
            self._walk_expr(node.iter, guards, dead, False, lambda_body)
            self._walk_target(node.target, guards, dead, "for", "for",
                              self.map.text(node.iter), node.iter, lambda_body)
            self._walk_block(node.body, guards, dead, lambda_body)
            if node.orelse:
                self._walk_block(node.orelse, guards, dead, lambda_body)
            return
        if isinstance(node, ast.While):
            self._walk_expr(node.test, guards, dead, False, lambda_body)
            self._walk_block(node.body, guards, dead, lambda_body)
            if node.orelse:
                self._walk_block(node.orelse, guards, dead, lambda_body)
            return
        if isinstance(node, _WITH_NODES):
            for item in node.items:
                context_text = self.map.text(item.context_expr)
                self._walk_expr(item.context_expr, guards, dead, False, lambda_body)
                if item.optional_vars is not None:
                    self._walk_target(item.optional_vars, guards, dead, "as", "with",
                                      context_text, item.context_expr, lambda_body)
            self._walk_block(node.body, guards, dead, lambda_body)
            return
        if isinstance(node, _TRYS):
            self._walk_block(node.body, guards, dead, lambda_body)
            for handler in node.handlers:
                if handler.type is not None:
                    self._walk_expr(handler.type, guards, dead, False, lambda_body)
                self._walk_block(handler.body, guards, dead, lambda_body)
            if node.orelse:
                self._walk_block(node.orelse, guards, dead, lambda_body)
            if node.finalbody:
                self._walk_block(node.finalbody, guards, dead, lambda_body)
            return
        if _MATCH_NODE is not None and isinstance(node, _MATCH_NODE):
            self._walk_match(node, guards, dead, lambda_body)
            return
        if isinstance(node, ast.Delete):
            for target in node.targets:
                self._walk_target(target, guards, dead, "del", "delete",
                                  None, None, lambda_body)
            return
        if isinstance(node, ast.Assert):
            self._walk_expr(node.test, guards, dead, False, lambda_body)
            if node.msg is not None:
                self._walk_expr(node.msg, guards, dead, False, lambda_body)
            return
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.Global, ast.Nonlocal,
                             ast.Pass, ast.Break, ast.Continue)):
            return
        if _TYPE_ALIAS_NODE is not None and isinstance(node, _TYPE_ALIAS_NODE):
            for type_param in (getattr(node, "type_params", []) or []):
                self._walk_type_param(type_param, guards, dead, lambda_body)
            value = getattr(node, "value", None)
            if value is not None:
                self._walk_expr(value, guards, dead, False, lambda_body)
            return
        # Unknown statement node (future syntax): descend conservatively.
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.stmt):
                self._walk_block_stmt(child, guards, dead, lambda_body)
            elif isinstance(child, ast.expr):
                self._walk_expr(child, guards, dead, False, lambda_body)

    # -- function / class scopes ------------------------------------------

    def _ast_span_key(self, node: ast.AST) -> Tuple[int, int, int, int]:
        span = self.map.span(node)
        return (span["start_line"], span["start_col"], span["end_line"], span["end_col"])

    def _function_entry(self, node: ast.AST) -> Tuple[str, str]:
        key = self._fn_key_by_span.get(self._ast_span_key(node))
        if key:
            for item in (self.info.get("functions") or []):
                if item.get("key") == key:
                    return key, str(item.get("qualname") or key)
            return key, key
        caller_key, caller_qualname = self._current_caller()
        name = str(getattr(node, "name", "anonymous"))
        qualname = (caller_qualname + "." + name) if caller_qualname else name
        candidate = qualname
        index = 2
        while candidate in self._fallback_keys:
            candidate = "%s#%d" % (qualname, index)
            index += 1
        self._fallback_keys.add(candidate)
        return candidate, qualname

    def _class_entry(self, node: ast.ClassDef) -> Dict[str, Any]:
        entry = self._class_by_span.get(self._ast_span_key(node))
        if entry is not None:
            return {"class_name": entry.get("name"),
                    "class_qualname": entry.get("qualname"),
                    "class_key": entry.get("key")}
        current = self._current_class()
        if current.get("class_qualname"):
            qualname = current["class_qualname"] + "." + node.name
        else:
            qualname = node.name
        return {"class_name": node.name, "class_qualname": qualname,
                "class_key": qualname}

    def _walk_function(self, node: ast.AST,
                       guards: Sequence[Dict[str, Any]], dead: bool,
                       lambda_body: bool) -> None:
        is_method = self._scope is not None and self._scope.kind == "class"
        # Decorators, annotations, defaults and type parameters are evaluated
        # in the enclosing scope (before the def binds its name), exactly as
        # python_structure attributes their calls.
        for decorator in node.decorator_list:
            self._walk_expr(decorator, guards, dead, False, lambda_body)
        self._walk_arguments(node.args, guards, dead, lambda_body)
        if node.returns is not None:
            self._walk_expr(node.returns, guards, dead, False, lambda_body)
        for type_param in (getattr(node, "type_params", []) or []):
            self._walk_type_param(type_param, guards, dead, lambda_body)

        entry_key, entry_qualname = self._function_entry(node)
        bindings = _collect_scope_bindings(
            node.body, node.args, is_method=is_method,
            decorators=node.decorator_list,
        )
        self._push_scope("function", bindings)
        self._caller_stack.append((entry_key, entry_qualname))
        try:
            # A function body is deferred: guards active at the ``def`` site
            # do not hold when the function is later called.  Decorators,
            # defaults and annotations above *were* evaluated at definition
            # time and keep the enclosing guards.
            self._walk_block(node.body, [], dead, lambda_body)
        finally:
            self._caller_stack.pop()
            self._pop_scope()

    def _walk_class(self, node: ast.ClassDef,
                    guards: Sequence[Dict[str, Any]], dead: bool,
                    lambda_body: bool) -> None:
        for decorator in node.decorator_list:
            self._walk_expr(decorator, guards, dead, False, lambda_body)
        for base in node.bases:
            self._walk_expr(base, guards, dead, False, lambda_body)
        for keyword in node.keywords:
            self._walk_expr(keyword.value, guards, dead, False, lambda_body)
        for type_param in (getattr(node, "type_params", []) or []):
            self._walk_type_param(type_param, guards, dead, lambda_body)

        bindings = _collect_scope_bindings(node.body)
        self._push_scope("class", bindings)
        self._class_stack.append(self._class_entry(node))
        try:
            self._walk_block(node.body, guards, dead, lambda_body)
        finally:
            self._class_stack.pop()
            self._pop_scope()

    def _walk_arguments(self, args: Any,
                        guards: Sequence[Dict[str, Any]], dead: bool,
                        lambda_body: bool) -> None:
        positional = list(getattr(args, "posonlyargs", []) or []) \
            + list(getattr(args, "args", []) or [])
        for arg in positional:
            if arg.annotation is not None:
                self._walk_expr(arg.annotation, guards, dead, False, lambda_body)
        vararg = getattr(args, "vararg", None)
        if vararg is not None and vararg.annotation is not None:
            self._walk_expr(vararg.annotation, guards, dead, False, lambda_body)
        for arg in (getattr(args, "kwonlyargs", []) or []):
            if arg.annotation is not None:
                self._walk_expr(arg.annotation, guards, dead, False, lambda_body)
        kwarg = getattr(args, "kwarg", None)
        if kwarg is not None and kwarg.annotation is not None:
            self._walk_expr(kwarg.annotation, guards, dead, False, lambda_body)
        for default in (getattr(args, "defaults", []) or []):
            self._walk_expr(default, guards, dead, False, lambda_body)
        for default in (getattr(args, "kw_defaults", []) or []):
            if default is not None:
                self._walk_expr(default, guards, dead, False, lambda_body)

    def _walk_type_param(self, node: Any,
                         guards: Sequence[Dict[str, Any]], dead: bool,
                         lambda_body: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.expr):
                self._walk_expr(child, guards, dead, False, lambda_body)

    # -- control flow ------------------------------------------------------

    def _block_always_exits(self, statements: Sequence[ast.AST]) -> bool:
        for statement in statements:
            if self._stmt_always_exits(statement):
                return True
        return False

    def _stmt_always_exits(self, node: ast.AST) -> bool:
        if isinstance(node, (ast.Return, ast.Raise)):
            return True
        if isinstance(node, ast.If):
            return bool(node.orelse) and self._block_always_exits(node.body) \
                and self._block_always_exits(node.orelse)
        if isinstance(node, _WITH_NODES):
            return self._block_always_exits(node.body)
        if isinstance(node, _TRYS):
            if self._block_always_exits(node.finalbody):
                return True
            return self._block_always_exits(node.body) and all(
                self._block_always_exits(handler.body) for handler in node.handlers)
        if _MATCH_NODE is not None and isinstance(node, _MATCH_NODE):
            if not node.cases:
                return False
            if not any(_pattern_irrefutable(case.pattern) and case.guard is None
                       for case in node.cases):
                return False
            return all(self._block_always_exits(case.body) for case in node.cases)
        return False

    def _fallthrough_after(self, statement: ast.AST) -> Any:
        if self._stmt_always_exits(statement):
            return "dead"
        if isinstance(statement, ast.If):
            _dead, details = self._if_fallthrough(statement)
            return details or None
        return None

    def _cond_detail(self, node: ast.AST, taken: bool, kind: str,
                     line: Any = None) -> Dict[str, Any]:
        text = self.map.text(node)
        line_value = line if line is not None else getattr(node, "lineno", 1)
        return _guard_detail(text, taken, line_value, kind,
                             int(getattr(node, "col_offset", 0) or 0) + 1)

    def _orelse_keyword(self, node: ast.If) -> Optional[Tuple[str, int, int, int]]:
        if not node.orelse:
            return None
        body_end = self.map.node_offsets(node.body[-1])[1] if node.body \
            else self.map.node_offsets(node)[0]
        first_orelse_start = self.map.node_offsets(node.orelse[0])[0]
        token = self.map.find_keyword_before(first_orelse_start, body_end,
                                             ("elif", "else"))
        if token is not None:
            return token
        if len(node.orelse) == 1 and isinstance(node.orelse[0], ast.If):
            offset = first_orelse_start
            return ("elif", offset, offset + 4)
        offset = first_orelse_start
        return ("else", offset, offset + 4)

    def _is_elif(self, node: ast.If) -> bool:
        token = self._orelse_keyword(node)
        return token is not None and token[0] == "elif"

    def _else_token(self, node: ast.If) -> Optional[Tuple[str, int, int, int]]:
        token = self._orelse_keyword(node)
        if token is not None and token[0] == "else":
            return token
        return None

    def _if_fallthrough(self, node: ast.If) -> Tuple[bool, List[Dict[str, Any]]]:
        body_exits = self._block_always_exits(node.body)
        if not node.orelse:
            if body_exits:
                return False, [self._cond_detail(node.test, False, "early_exit")]
            return False, []
        token = self._orelse_keyword(node)
        is_elif = token is not None and token[0] == "elif"
        if is_elif and len(node.orelse) == 1 and isinstance(node.orelse[0], ast.If):
            child_dead, child_details = self._if_fallthrough(node.orelse[0])
            else_exits = child_dead
            else_details = child_details
        else:
            else_exits = self._block_always_exits(node.orelse)
            else_details = []
        if body_exits and else_exits:
            return True, []
        if body_exits and not else_exits:
            return False, [self._cond_detail(node.test, False, "early_exit")] \
                + list(else_details)
        if not body_exits and else_exits:
            return False, [self._cond_detail(node.test, True, "early_exit")]
        return False, []

    def _header_span(self, node: ast.AST, after_node: ast.AST,
                     first_body: ast.AST) -> Dict[str, int]:
        start = self.map.node_offsets(node)[0]
        after = self.map.node_offsets(after_node)[1]
        body_start = self.map.node_offsets(first_body)[0]
        _colon_start, colon_end = self.map.find_colon(after, body_start, start)
        return self.map.span_from_offsets(start, colon_end)

    def _walk_if(self, node: ast.If,
                 guards: Sequence[Dict[str, Any]], dead: bool,
                 lambda_body: bool, kind: str = "if",
                 previous: Sequence[Dict[str, Any]] = ()) -> None:
        entry = list(previous)
        test_text = self.map.text(node.test)
        test_span = self.map.span(node.test)
        test_line, test_col = _node_line_col(node.test)
        first_body = node.body[0] if node.body else node
        header_span = self._header_span(node, node.test, first_body)
        branch_guards = list(guards) + entry
        self._emit_branch(kind, test_text, test_span, header_span,
                          branch_guards, dead, lambda_body)
        self._walk_expr(node.test, branch_guards, dead, False, lambda_body)

        body_guards = branch_guards + [
            _guard_detail(test_text, True, test_line, kind, test_col)]
        self._walk_block(node.body, body_guards, dead, lambda_body)

        if not node.orelse:
            return
        token = self._orelse_keyword(node)
        if token is not None and token[0] == "elif" \
                and len(node.orelse) == 1 and isinstance(node.orelse[0], ast.If):
            next_previous = entry + [
                _guard_detail(test_text, False, test_line, "elif", test_col)]
            self._walk_if(node.orelse[0], guards, dead, lambda_body,
                          kind="elif", previous=next_previous)
            return
        else_guards = branch_guards + [
            _guard_detail(test_text, False, test_line, "else", test_col)]
        self._emit_else(node, self._else_token(node), else_guards, dead, lambda_body)
        if len(node.orelse) == 1 and isinstance(node.orelse[0], ast.If):
            # ``else: if ...`` is a real nested if, not an elif chain.
            self._walk_block_stmt(node.orelse[0], else_guards, dead, lambda_body)
        else:
            self._walk_block(node.orelse, else_guards, dead, lambda_body)

    def _case_token(self, case: Any, lower: int) -> Optional[Tuple[str, int, int, int]]:
        pattern_start = self.map.node_offsets(case.pattern)[0]
        return self.map.find_keyword_before(pattern_start, lower, ("case",))

    def _walk_match(self, node: Any,
                    guards: Sequence[Dict[str, Any]], dead: bool,
                    lambda_body: bool) -> None:
        subject_text = self.map.text(node.subject)
        subject_span = self.map.span(node.subject)
        first_body = node.cases[0].body[0] if node.cases and node.cases[0].body else node
        header_span = self._header_span(node, node.subject, first_body)
        subject_line, subject_col = _node_line_col(node.subject)
        self._emit_branch("match", subject_text, subject_span, header_span,
                          guards, dead, lambda_body,
                          extra={"subject": subject_text,
                                 "subject_span": dict(subject_span),
                                 "test_line": subject_line,
                                 "test_col": subject_col})
        self._walk_expr(node.subject, guards, dead, False, lambda_body)

        previous: List[Dict[str, Any]] = []
        last_end = self.map.node_offsets(node.subject)[1]
        irrefutable_seen = False
        for case in node.cases:
            pattern = case.pattern
            pattern_text = self.map.text(pattern)
            pattern_span = self.map.span(pattern)
            pattern_line, pattern_col = _node_line_col(pattern)
            guard_text = self.map.text(case.guard) if case.guard is not None else None
            guard_span = self.map.span(case.guard) if case.guard is not None else None
            irrefutable = _pattern_irrefutable(pattern)
            if guard_text is None:
                condition_text = pattern_text
            elif irrefutable:
                condition_text = guard_text
            else:
                condition_text = "(%s) and (%s)" % (pattern_text, guard_text)
            token = self._case_token(case, last_end)
            case_start = token[2] if token is not None else pattern_span["start_offset"]
            first_case_body = case.body[0] if case.body else node
            after = self.map.node_offsets(case.guard)[1] if case.guard is not None \
                else self.map.node_offsets(pattern)[1]
            body_start = self.map.node_offsets(first_case_body)[0]
            _colon_start, colon_end = self.map.find_colon(after, body_start, case_start)
            case_header = self.map.span_from_offsets(case_start, colon_end)

            case_dead = dead or irrefutable_seen
            case_guards = list(guards) + previous
            self._emit_branch(
                "case", pattern_text, pattern_span, case_header,
                case_guards, case_dead, lambda_body,
                extra={
                    "subject": subject_text,
                    "pattern": pattern_text,
                    "pattern_span": dict(pattern_span),
                    "guard_expr": guard_text,
                    "guard_span": dict(guard_span) if guard_span else {},
                    "condition": condition_text,
                    "test_line": pattern_line,
                    "test_col": pattern_col,
                })

            self._walk_pattern(pattern, case_guards, case_dead, lambda_body)
            # Wildcard/capture patterns are irrefutable: no condition is implied
            # by matching them, so only non-irrefutable patterns become guards.
            guard_guards = case_guards
            if not irrefutable:
                guard_guards = case_guards + [
                    _guard_detail(pattern_text, True, pattern_line,
                                  "case", pattern_col)]
            if case.guard is not None:
                self._walk_expr(case.guard, guard_guards, case_dead, False, lambda_body)
                guard_line, guard_col = _node_line_col(case.guard)
                body_guards = guard_guards + [
                    _guard_detail(guard_text or "", True, guard_line,
                                  "match_guard", guard_col)]
            else:
                body_guards = guard_guards
            self._walk_block(case.body, body_guards, case_dead, lambda_body)

            if irrefutable and case.guard is None:
                irrefutable_seen = True
            else:
                previous = previous + [
                    _guard_detail(condition_text, False, pattern_line,
                                  "case", pattern_col)]
            if case.body:
                last_end = self.map.node_offsets(case.body[-1])[1]

    def _walk_pattern(self, pattern: Any,
                      guards: Sequence[Dict[str, Any]], dead: bool,
                      lambda_body: bool) -> None:
        if pattern is None:
            return
        if isinstance(pattern, ast.MatchValue):
            self._walk_expr(pattern.value, guards, dead, False, lambda_body)
        elif isinstance(pattern, ast.MatchAs):
            self._walk_pattern(pattern.pattern, guards, dead, lambda_body)
        elif isinstance(pattern, ast.MatchSequence):
            for sub in pattern.patterns:
                self._walk_pattern(sub, guards, dead, lambda_body)
        elif isinstance(pattern, ast.MatchMapping):
            for key in pattern.keys:
                self._walk_expr(key, guards, dead, False, lambda_body)
            for sub in pattern.patterns:
                self._walk_pattern(sub, guards, dead, lambda_body)
        elif isinstance(pattern, ast.MatchClass):
            self._walk_expr(pattern.cls, guards, dead, False, lambda_body)
            for sub in pattern.patterns:
                self._walk_pattern(sub, guards, dead, lambda_body)
            for sub in pattern.kwd_patterns:
                self._walk_pattern(sub, guards, dead, lambda_body)
        elif isinstance(pattern, ast.MatchOr):
            for sub in pattern.patterns:
                self._walk_pattern(sub, guards, dead, lambda_body)

    # -- targets -----------------------------------------------------------

    def _walk_target_side(self, target: Any,
                          guards: Sequence[Dict[str, Any]], dead: bool,
                          lambda_body: bool) -> None:
        """Traverse a target's evaluated sub-expressions without a write site."""
        if target is None:
            return
        if isinstance(target, ast.Attribute):
            self._walk_expr(target.value, guards, dead, False, lambda_body)
        elif isinstance(target, ast.Subscript):
            self._walk_expr(target.value, guards, dead, False, lambda_body)
            self._walk_expr(target.slice, guards, dead, False, lambda_body)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for element in target.elts:
                self._walk_target_side(element, guards, dead, lambda_body)
        elif isinstance(target, ast.Starred):
            self._walk_target_side(target.value, guards, dead, lambda_body)

    def _walk_target(self, target: Any,
                     guards: Sequence[Dict[str, Any]], dead: bool,
                     operator: str, write_kind: str,
                     value_text: Optional[str], value_node: Any,
                     lambda_body: bool, augmented_read: bool = False) -> None:
        if target is None:
            return
        if isinstance(target, ast.Attribute):
            if augmented_read:
                self._emit_read(target, guards, dead, lambda_body,
                                operator=operator)
            self._emit_write(target, guards, dead, operator, write_kind,
                             value_text, value_node, lambda_body)
            self._walk_expr(target.value, guards, dead, False, lambda_body)
            return
        if isinstance(target, ast.Name):
            return
        if isinstance(target, ast.Starred):
            self._walk_target(target.value, guards, dead, operator, write_kind,
                              value_text, value_node, lambda_body, augmented_read)
            return
        if isinstance(target, (ast.Tuple, ast.List)):
            for element in target.elts:
                self._walk_target(element, guards, dead, operator, write_kind,
                                  value_text, value_node, lambda_body, augmented_read)
            return
        if isinstance(target, ast.Subscript):
            # Subscript writes are not reported as field writes; the receiver
            # and index expressions are still evaluated and may contain calls.
            self._walk_expr(target.value, guards, dead, False, lambda_body)
            self._walk_expr(target.slice, guards, dead, False, lambda_body)
            return
        self._walk_expr(target, guards, dead, False, lambda_body)

    # -- calls -------------------------------------------------------------

    def _receiver_spelling(self, node: Any) -> str:
        dotted = _ps._dotted(node)
        if dotted is not None:
            return dotted
        return _ps._unparse(node) or self.map.text(node)

    def _fallback_call_record(self, node: ast.Call, caller_key: str,
                              caller_qualname: str,
                              span: Dict[str, int]) -> Dict[str, Any]:
        spelling, callee_name, is_attribute, base = _ps._callee_parts(node.func)
        args = node.args
        keywords = node.keywords
        return {
            "caller_key": caller_key,
            "caller_qualname": caller_qualname,
            "callee_spelling": spelling,
            "callee_name": callee_name,
            "callee_base": base,
            "is_attribute": is_attribute,
            "line": span["start_line"],
            "col": span["start_col"],
            "end_line": span["end_line"],
            "end_col": span["end_col"],
            "span": span,
            "args_count": len(args) + len(keywords),
            "has_star_args": any(isinstance(arg, ast.Starred) for arg in args),
            "has_kwargs": any(keyword.arg is None for keyword in keywords),
            "positional_count": len(args),
            "keyword_count": len(keywords),
        }

    def _call_argument_data(self, node: ast.Call) -> Dict[str, Any]:
        positional: List[str] = []
        arg_sites: List[Dict[str, Any]] = []
        index = 0
        for arg in node.args:
            display = self.map.text(arg)
            if isinstance(arg, ast.Starred):
                kind = "starred"
                value_text = self.map.text(arg.value)
            else:
                kind = "positional"
                value_text = display
            positional.append(display)
            arg_sites.append({
                "index": index, "kind": kind, "name": None,
                "text": value_text, "display": display,
                "span": self.map.span(arg),
            })
            index += 1
        keyword_args: List[Dict[str, Any]] = []
        keyword_displays: List[str] = []
        for keyword in node.keywords:
            display = self.map.text(keyword)
            value_text = self.map.text(keyword.value)
            kind = "kwargs" if keyword.arg is None else "keyword"
            keyword_args.append({
                "name": keyword.arg, "text": value_text,
                "display": display, "kind": kind,
                "span": self.map.span(keyword),
            })
            keyword_displays.append(display)
            arg_sites.append({
                "index": index, "kind": kind, "name": keyword.arg,
                "text": value_text, "display": display,
                "span": self.map.span(keyword),
            })
            index += 1
        return {
            "args": positional + keyword_displays,
            "positional_args": positional,
            "keyword_args": keyword_args,
            "arg_sites": arg_sites,
        }

    def _emit_call(self, node: ast.Call,
                   guards: Sequence[Dict[str, Any]], dead: bool,
                   awaited: bool, lambda_body: bool) -> None:
        span = self.map.span(node)
        caller_key, caller_qualname = self._current_caller()
        lookup_key = (caller_key, span["start_line"], span["start_col"],
                      span["end_line"], span["end_col"])
        bucket = self._call_lookup.get(lookup_key)
        record = bucket.pop(0) if bucket else self._fallback_call_record(
            node, caller_key, caller_qualname, span)
        site = self._base("call", span, guards, dead, lambda_body)
        for key, value in record.items():
            if key not in ("span", "guards", "guard_details", "ordinal"):
                site[key] = value
        site["span"] = dict(span)
        site.update({
            "category": "call",
            "caller": caller_key,
            "caller_key": caller_key,
            "caller_qualname": caller_qualname,
            "line": span["start_line"], "col": span["start_col"],
            "end_line": span["end_line"], "end_col": span["end_col"],
            "callee_expr": site.get("callee_spelling") or "",
            "receiver": site.get("callee_base") or "",
            "callee_span": self.map.span(node.func),
            "awaited": bool(awaited),
            "constructor": False,
        })
        site.update(self._call_argument_data(node))
        if isinstance(node.func, ast.Attribute):
            receiver_node = node.func.value
            base_name = None
            dotted = _ps._dotted(receiver_node)
            if dotted:
                base_name = dotted.split(".")[0]
            site.update(self._receiver_hints(base_name))
            site.update(_EMPTY_CALLEE_HINTS)
        else:
            site.update(_EMPTY_HINTS)
            if isinstance(node.func, ast.Name):
                site.update(self._callee_hints(node.func.id))
            else:
                site.update(_EMPTY_CALLEE_HINTS)
        self._append(site)

        # Traverse operands after recording the call site itself.
        if isinstance(node.func, ast.Attribute):
            self._walk_expr(node.func.value, guards, dead, False, lambda_body)
        elif not isinstance(node.func, ast.Name):
            self._walk_expr(node.func, guards, dead, False, lambda_body)
        for arg in node.args:
            self._walk_expr(arg, guards, dead, False, lambda_body)
        for keyword in node.keywords:
            self._walk_expr(keyword.value, guards, dead, False, lambda_body)

    # -- reads / writes ----------------------------------------------------

    def _emit_read(self, node: ast.Attribute,
                   guards: Sequence[Dict[str, Any]], dead: bool,
                   lambda_body: bool, operator: str = "") -> None:
        span = self.map.span(node)
        receiver_node = node.value
        receiver_text = self._receiver_spelling(receiver_node)
        dotted = _ps._dotted(receiver_node)
        base_name = dotted.split(".")[0] if dotted else None
        site = self._base("read", span, guards, dead, lambda_body)
        site.update({
            "receiver": receiver_text,
            "receiver_text": self.map.text(receiver_node),
            "field": node.attr,
            "display": self.map.text(node),
            "operator": operator,
        })
        site.update(self._receiver_hints(base_name))
        self._append(site)

    def _emit_write(self, node: ast.Attribute,
                    guards: Sequence[Dict[str, Any]], dead: bool,
                    operator: str, write_kind: str,
                    value_text: Optional[str], value_node: Any,
                    lambda_body: bool) -> None:
        span = self.map.span(node)
        receiver_node = node.value
        receiver_text = self._receiver_spelling(receiver_node)
        dotted = _ps._dotted(receiver_node)
        base_name = dotted.split(".")[0] if dotted else None
        source, statement_span = self._current_statement()
        site = self._base("write", span, guards, dead, lambda_body)
        site.update({
            "receiver": receiver_text,
            "receiver_text": self.map.text(receiver_node),
            "field": node.attr,
            "display": self.map.text(node),
            "operator": operator,
            "write_kind": write_kind,
            "source": source,
            "statement_span": dict(statement_span),
            "value_text": value_text,
            "value_span": self.map.span(value_node) if value_node is not None else {},
        })
        site.update(self._receiver_hints(base_name))
        self._append(site)

    # -- expressions -------------------------------------------------------

    def _walk_expr(self, node: Any,
                   guards: Sequence[Dict[str, Any]], dead: bool,
                   awaited: bool, lambda_body: bool) -> None:
        if node is None:
            return
        if isinstance(node, ast.Call):
            self._emit_call(node, guards, dead, awaited, lambda_body)
            return
        if isinstance(node, ast.Attribute):
            self._emit_read(node, guards, dead, lambda_body)
            self._walk_expr(node.value, guards, dead, False, lambda_body)
            return
        if isinstance(node, ast.Await):
            self._walk_expr(node.value, guards, dead, True, lambda_body)
            return
        if isinstance(node, ast.Lambda):
            # Defaults are evaluated in the enclosing scope at lambda creation
            # time; the body has its own parameter scope and runs later.
            self._walk_arguments(node.args, guards, dead, lambda_body)
            bindings = _collect_scope_bindings(
                [ast.Expr(value=node.body)], node.args, is_method=False)
            self._push_scope("lambda", bindings)
            # Lambda bodies are deferred: enclosing path guards do not hold at
            # invocation time.  The caller attribution remains the enclosing
            # def, matching python_structure.calls.
            try:
                self._walk_expr(node.body, [], dead, False, True)
            finally:
                self._pop_scope()
            return
        if isinstance(node, ast.BoolOp):
            is_and = isinstance(node.op, ast.And)
            conditions: List[Dict[str, Any]] = []
            for index, value in enumerate(node.values):
                if index == 0:
                    self._walk_expr(value, guards, dead, False, lambda_body)
                else:
                    self._walk_expr(value, list(guards) + conditions, dead,
                                    False, lambda_body)
                text = self.map.text(value)
                line, col = _node_line_col(value)
                conditions.append(_guard_detail(text, is_and, line,
                                                "short_circuit", col))
            return
        if isinstance(node, ast.IfExp):
            test_text = self.map.text(node.test)
            test_span = self.map.span(node.test)
            test_line, test_col = _node_line_col(node.test)
            self._emit_branch(
                "ternary", test_text, test_span, self.map.span(node),
                guards, dead, lambda_body,
                extra={
                    "body_text": self.map.text(node.body),
                    "else_text": self.map.text(node.orelse),
                    "test_line": test_line, "test_col": test_col,
                })
            self._walk_expr(node.test, guards, dead, False, lambda_body)
            self._walk_expr(
                node.body, list(guards) + [
                    _guard_detail(test_text, True, test_line, "ternary", test_col)],
                dead, False, lambda_body)
            self._walk_expr(
                node.orelse, list(guards) + [
                    _guard_detail(test_text, False, test_line, "ternary", test_col)],
                dead, False, lambda_body)
            return
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            self._walk_comprehension(node, guards, dead, lambda_body)
            return
        if isinstance(node, ast.NamedExpr):
            self._walk_expr(node.value, guards, dead, False, lambda_body)
            return
        if isinstance(node, ast.Starred):
            self._walk_expr(node.value, guards, dead, False, lambda_body)
            return
        if isinstance(node, ast.Subscript):
            self._walk_expr(node.value, guards, dead, False, lambda_body)
            self._walk_expr(node.slice, guards, dead, False, lambda_body)
            return
        if isinstance(node, ast.BinOp):
            self._walk_expr(node.left, guards, dead, False, lambda_body)
            self._walk_expr(node.right, guards, dead, False, lambda_body)
            return
        if isinstance(node, ast.UnaryOp):
            self._walk_expr(node.operand, guards, dead, False, lambda_body)
            return
        if isinstance(node, ast.Compare):
            self._walk_expr(node.left, guards, dead, False, lambda_body)
            for comparator in node.comparators:
                self._walk_expr(comparator, guards, dead, False, lambda_body)
            return
        if isinstance(node, ast.JoinedStr):
            for value in node.values:
                self._walk_expr(value, guards, dead, False, lambda_body)
            return
        if isinstance(node, ast.FormattedValue):
            self._walk_expr(node.value, guards, dead, False, lambda_body)
            if node.format_spec is not None:
                self._walk_expr(node.format_spec, guards, dead, False, lambda_body)
            return
        if isinstance(node, ast.Dict):
            for key in node.keys:
                if key is not None:
                    self._walk_expr(key, guards, dead, False, lambda_body)
            for value in node.values:
                self._walk_expr(value, guards, dead, False, lambda_body)
            return
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            for element in node.elts:
                self._walk_expr(element, guards, dead, False, lambda_body)
            return
        if isinstance(node, ast.Slice):
            for part in (node.lower, node.upper, node.step):
                if part is not None:
                    self._walk_expr(part, guards, dead, False, lambda_body)
            return
        if isinstance(node, (ast.Yield, ast.YieldFrom)):
            if node.value is not None:
                self._walk_expr(node.value, guards, dead, False, lambda_body)
            return
        if isinstance(node, (ast.Name, ast.Constant)):
            return
        # Unknown expression node (future syntax): descend conservatively.
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.expr):
                self._walk_expr(child, guards, dead, False, lambda_body)
            elif isinstance(child, ast.keyword):
                self._walk_expr(child.value, guards, dead, False, lambda_body)

    def _walk_comprehension(self, node: Any,
                            guards: Sequence[Dict[str, Any]], dead: bool,
                            lambda_body: bool) -> None:
        generators = list(getattr(node, "generators", []) or [])
        if not generators:
            return
        # The first iterable is evaluated in the enclosing scope.
        self._walk_expr(generators[0].iter, guards, dead, False, lambda_body)

        target_bindings: Dict[str, set] = {}

        def collect_target(target: Any) -> None:
            if target is None:
                return
            if isinstance(target, ast.Name):
                target_bindings.setdefault(target.id, set()).add("comprehension")
            elif isinstance(target, (ast.Tuple, ast.List)):
                for element in target.elts:
                    collect_target(element)
            elif isinstance(target, ast.Starred):
                collect_target(target.value)

        for generator in generators:
            collect_target(generator.target)
        bindings = {name: sorted(kinds) for name, kinds in target_bindings.items()}
        self._push_scope("comprehension", bindings)
        try:
            filters: List[Dict[str, Any]] = []
            for index, generator in enumerate(generators):
                iter_guards = list(guards) + filters
                if index > 0:
                    self._walk_expr(generator.iter, iter_guards, dead, False,
                                    lambda_body)
                iter_text = self.map.text(generator.iter)
                self._walk_target(generator.target, iter_guards, dead,
                                  "for", "comprehension", iter_text,
                                  generator.iter, lambda_body)
                for condition in generator.ifs:
                    self._walk_expr(condition, list(guards) + filters, dead,
                                    False, lambda_body)
                    line, col = _node_line_col(condition)
                    filters.append(_guard_detail(self.map.text(condition), True,
                                                 line, "comprehension", col))
            final_guards = list(guards) + filters
            if isinstance(node, ast.DictComp):
                self._walk_expr(node.key, final_guards, dead, False, lambda_body)
                self._walk_expr(node.value, final_guards, dead, False, lambda_body)
            else:
                self._walk_expr(node.elt, final_guards, dead, False, lambda_body)
        finally:
            self._pop_scope()


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def _normalize_path(path: Any) -> str:
    if isinstance(path, os.PathLike):
        return os.fspath(path)
    if path is None:
        return ""
    return str(path)


def _normalize_text(text: Any) -> str:
    if text is None:
        return ""
    if isinstance(text, str):
        return text
    return str(text)


def _empty_operations(info: Dict[str, Any]) -> Dict[str, List[Any]]:
    operations: Dict[str, List[Any]] = {"": []}
    for item in (info.get("functions") or []):
        key = str(item.get("key") or "")
        if key:
            operations.setdefault(key, [])
    return operations


def analyze_file(path: str, text: str) -> Dict[str, Any]:
    """Return python_structure info plus per-caller structural operations.

    Output keeps every existing ``python_structure.analyze_file`` field and
    value unchanged; the only addition is ``info["operations"]``.  Modern
    Python syntax is recovered through the isolated Python 3.12 backend on
    pre-3.12 hosts, matching the 3.12 production entrypoint.
    """
    path = _normalize_path(path)
    text = _normalize_text(text)
    line_count = len(text.splitlines())
    source = text[1:] if text.startswith("\ufeff") else text
    try:
        tree = ast.parse(source, filename=path or "<unknown>")
    except SyntaxError as exc:
        message = str(exc).strip() or type(exc).__name__
        try:
            from . import python_compat
        except Exception:  # pragma: no cover - import of our own module failed
            python_compat = None
        if python_compat is not None \
                and python_compat.should_try_compat_for_syntax_error():
            try:
                bundle = python_compat.syntax_bundle(path, text)
                base = _ps._empty_info(path, line_count)
                for key, default in base.items():
                    if key not in bundle:
                        bundle[key] = default
                if not isinstance(bundle.get("operations"), dict):
                    bundle["operations"] = _empty_operations(bundle)
                if bundle.get("ok"):
                    return bundle
            except python_compat.CompatError:
                pass
        # Local structural recovery: neutralize only the broken block(s) while
        # preserving absolute positions and all independent declarations.
        try:
            from . import python_recovery
            tree, gaps, removed = python_recovery.recover_tree(source, path)
        except Exception:
            tree, gaps, removed = None, [], []
        if tree is not None and getattr(tree, "body", None):
            base = _ps._analyze_tree(path, source, tree, line_count)
            _ps._attach_recovery_stubs(base, source, path, removed)
            if base.get("functions") or base.get("classes") or base.get("calls"):
                base.update({
                    "partial": True,
                    "syntax_state": "partial",
                    "syntax_gaps": list(gaps),
                    "recovery_gaps": list(gaps),
                    "removed_blocks": list(removed),
                })
                builder = _SiteBuilder(path, text, source, base, tree)
                base["operations"] = builder.build()
                return base
        info = _ps._empty_info(path, line_count)
        info["error"] = message
        info["operations"] = _empty_operations(info)
        return info
    except (ValueError, TypeError, RecursionError) as exc:
        info = _ps._empty_info(path, line_count)
        info["error"] = str(exc).strip() or type(exc).__name__
        info["operations"] = _empty_operations(info)
        return info
    except MemoryError:
        info = _ps._empty_info(path, line_count)
        info["error"] = "MemoryError while parsing"
        info["operations"] = _empty_operations(info)
        return info

    # CPython 3.9 reports unreliable positions for expressions inside f-strings
    # with conversions/format specs/debug '=' or spanning multiple lines.  Route
    # affected files through the Python 3.12 backend so member/call/branch
    # positions (and byte offsets) are exact.
    if sys.version_info[:2] < (3, 12) and _ps._has_risky_fstrings(
            tree, (ast.Call, ast.Attribute, ast.IfExp)):
        try:
            from . import python_compat
            if python_compat.should_try_compat_for_syntax_error():
                bundle = python_compat.syntax_bundle(path, text)
                base = _ps._empty_info(path, line_count)
                for key, default in base.items():
                    bundle.setdefault(key, default)
                if not isinstance(bundle.get("operations"), dict):
                    bundle["operations"] = _empty_operations(bundle)
                return bundle
        except Exception:
            # The host parsed the file; if the optional 3.12 backend is
            # unavailable or fails, keep host analysis instead of failing.
            pass

    info = _ps._analyze_tree(path, source, tree, line_count)
    builder = _SiteBuilder(path, text, source, info, tree)
    info["operations"] = builder.build()
    return info


def extract_operations(path: str, text: str) -> Dict[str, List[Dict[str, Any]]]:
    """Return only the ``operations`` mapping (same parser/compat path)."""
    return analyze_file(path, text).get("operations") or {"": []}


# ---------------------------------------------------------------------------
# ca-flow-1 frontend flow facts (R1)
# ---------------------------------------------------------------------------

FLOW_VERSION = "ca-flow-1"


def _flow_guards(details: Any) -> List[Dict[str, Any]]:
    """Normalise guard details to the shared ``{text, taken, line}`` shape."""
    out: List[Dict[str, Any]] = []
    for item in details or ():
        if isinstance(item, dict):
            out.append({"text": str(item.get("text") or ""),
                        "taken": bool(item.get("taken", True)),
                        "line": int(item.get("line") or 1)})
        else:
            out.append({"text": str(item), "taken": True, "line": 1})
    return out


def _flow_binding_positions(stmts: Sequence[Any], map_: _SourceMap,
                            skip_node: Any = None) -> Dict[str, Tuple[int, int, int, int]]:
    """First binding position of every name bound directly in one scope."""
    positions: Dict[str, Tuple[int, int, int, int]] = {}

    def add_node(name: Any, node: Any) -> None:
        if not name or node is None:
            return
        line = int(getattr(node, "lineno", 0) or 0)
        if line <= 0:
            return
        col0 = int(getattr(node, "col_offset", 0) or 0)
        start = map_.offset_of(line, col0)
        end = map_.node_offsets(node)[1]
        positions.setdefault(str(name), (line, col0 + 1, start, max(start, end)))

    def add_target(node: Any) -> None:
        if node is None:
            return
        if isinstance(node, ast.Name):
            add_node(node.id, node)
        elif isinstance(node, (ast.Tuple, ast.List)):
            for element in node.elts:
                add_target(element)
        elif isinstance(node, ast.Starred):
            add_target(node.value)

    def add_pattern(node: Any) -> None:
        if node is None:
            return
        if isinstance(node, ast.MatchAs):
            if node.name:
                add_node(node.name, node)
            add_pattern(node.pattern)
        elif isinstance(node, ast.MatchStar):
            if node.name:
                add_node(node.name, node)
        elif isinstance(node, ast.MatchMapping):
            if node.rest:
                add_node(node.rest, node)
            for sub in node.patterns:
                add_pattern(sub)
        elif isinstance(node, ast.MatchSequence):
            for sub in node.patterns:
                add_pattern(sub)
        elif isinstance(node, ast.MatchOr):
            for sub in node.patterns:
                add_pattern(sub)
        elif isinstance(node, ast.MatchClass):
            for sub in node.patterns:
                add_pattern(sub)
            for sub in node.kwd_patterns:
                add_pattern(sub)

    def walk_expr(node: Any) -> None:
        if node is None:
            return
        if isinstance(node, ast.Lambda):
            # Defaults run in this scope; the body has its own lambda scope.
            for default in (node.args.defaults or ()):
                walk_expr(default)
            for default in (node.args.kw_defaults or ()):
                if default is not None:
                    walk_expr(default)
            return
        if isinstance(node, ast.NamedExpr):
            add_target(node.target)
            walk_expr(node.value)
            return
        if isinstance(node, ast.Call):
            walk_expr(node.func)
            for arg in node.args:
                walk_expr(arg)
            for keyword in node.keywords:
                walk_expr(keyword.value)
            return
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.expr):
                walk_expr(child)
            elif isinstance(child, ast.stmt):
                walk_stmt(child)

    def walk_stmt(node: Any) -> None:
        if node is None:
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node is not skip_node:
                add_node(node.name, node)
            return
        if isinstance(node, ast.ClassDef):
            if node is not skip_node:
                add_node(node.name, node)
            return
        if isinstance(node, ast.Import):
            for alias in node.names:
                add_node(alias.asname or alias.name.split(".")[0], node)
            return
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    add_node(alias.asname or alias.name, node)
            return
        if isinstance(node, ast.Assign):
            for target in node.targets:
                add_target(target)
            walk_expr(node.value)
            return
        if isinstance(node, ast.AnnAssign):
            add_target(node.target)
            walk_expr(node.annotation)
            walk_expr(node.value)
            return
        if isinstance(node, ast.AugAssign):
            add_target(node.target)
            walk_expr(node.value)
            return
        if isinstance(node, _FOR_NODES):
            add_target(node.target)
            walk_expr(node.iter)
            for sub in node.body:
                walk_stmt(sub)
            for sub in node.orelse:
                walk_stmt(sub)
            return
        if isinstance(node, _WITH_NODES):
            for item in node.items:
                walk_expr(item.context_expr)
                if item.optional_vars is not None:
                    add_target(item.optional_vars)
            for sub in node.body:
                walk_stmt(sub)
            return
        if isinstance(node, _TRYS):
            for sub in node.body:
                walk_stmt(sub)
            for handler in node.handlers:
                if handler.name:
                    add_node(handler.name, handler)
                walk_expr(handler.type)
                for sub in handler.body:
                    walk_stmt(sub)
            for sub in node.orelse:
                walk_stmt(sub)
            for sub in node.finalbody:
                walk_stmt(sub)
            return
        if isinstance(node, ast.If):
            walk_expr(node.test)
            for sub in node.body:
                walk_stmt(sub)
            for sub in node.orelse:
                walk_stmt(sub)
            return
        if isinstance(node, ast.While):
            walk_expr(node.test)
            for sub in node.body:
                walk_stmt(sub)
            for sub in node.orelse:
                walk_stmt(sub)
            return
        if _MATCH_NODE is not None and isinstance(node, _MATCH_NODE):
            walk_expr(node.subject)
            for case in node.cases:
                add_pattern(case.pattern)
                walk_expr(case.guard)
                for sub in case.body:
                    walk_stmt(sub)
            return
        if isinstance(node, ast.Return):
            walk_expr(node.value)
            return
        if isinstance(node, ast.Raise):
            walk_expr(node.exc)
            walk_expr(node.cause)
            return
        if isinstance(node, ast.Assert):
            walk_expr(node.test)
            walk_expr(node.msg)
            return
        if isinstance(node, ast.Expr):
            walk_expr(node.value)
            return
        if isinstance(node, ast.Delete):
            for target in node.targets:
                walk_expr(target)
            return
        if _TYPE_ALIAS_NODE is not None and isinstance(node, _TYPE_ALIAS_NODE):
            name_node = getattr(node, "name", None)
            if isinstance(name_node, ast.Name):
                add_node(name_node.id, name_node)
            walk_expr(getattr(node, "value", None))
            return
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.stmt):
                walk_stmt(child)
            elif isinstance(child, ast.expr):
                walk_expr(child)

    for statement in stmts or ():
        walk_stmt(statement)
    return positions


class _PosProxy:
    """Minimal node-like position carrier for class field bindings."""

    __slots__ = ("lineno", "col_offset", "end_lineno", "end_col_offset")

    def __init__(self, pos: Tuple[int, int, int, int]):
        self.lineno = pos[0]
        self.col_offset = max(0, pos[1] - 1)
        self.end_lineno = pos[0]
        self.end_col_offset = max(0, pos[2] - 1)


class _FlowFn:
    """One function key's ca-flow-1 facts (bindings, events, site refs)."""

    def __init__(self, builder: "_FlowBuilder", key: str, node: Any, entry: Dict[str, Any],
                 parent: Optional["_FlowFn"], class_info: Optional[Dict[str, Any]]):
        self.b = builder
        self.map = builder.map
        self.path = builder.path
        self.key = key
        self.node = node
        self.entry = entry
        self.parent = parent
        self.class_info = class_info
        self.support = builder.support
        self.bindings: Dict[str, Dict[str, Any]] = {}
        self.binding_order: List[str] = []
        self.binding_owners: Dict[str, "_FlowFn"] = {}
        self.params: List[Dict[str, Any]] = []
        self.param_ids: Dict[str, str] = {}
        self.param_nodes: List[Any] = []
        self.local_kinds: Dict[str, List[str]] = {}
        self.local_ids: Dict[str, str] = {}
        self.global_names: set = set()
        self.nonlocal_names: set = set()
        self.events: List[Dict[str, Any]] = []
        self.expr_by_span: Dict[Tuple[int, int], Any] = {}
        self.pattern_by_span: Dict[Tuple[int, int], Any] = {}
        self.scopes: List[Dict[str, Any]] = []
        self.loop_ranges: List[Tuple[int, int]] = []
        self.try_ranges: List[Tuple[int, int]] = []
        self.lambda_body_ranges: List[Tuple[int, int]] = []
        self.class_fields: Dict[str, Tuple[int, int, int, int]] = {}
        self.field_inits: List[Dict[str, Any]] = []
        self.alias_ids: set = set()
        self.seen_value: set = set()
        self.indexed = False
        self.seq = 0
        self._prepare()

    # -- positions / bindings ---------------------------------------------
    def pos(self, node: Any) -> Tuple[int, int, int, int]:
        line = int(getattr(node, "lineno", 1) or 1)
        col0 = int(getattr(node, "col_offset", 0) or 0)
        start = self.map.offset_of(line, col0)
        end = self.map.node_offsets(node)[1]
        return line, col0 + 1, start, max(start, end)

    def _add_binding(self, bid: str, name: str, kind: str, line: int, col: int,
                     offset: int, scope: str, receiver: str = "", field: str = "",
                     owner: Optional["_FlowFn"] = None) -> Dict[str, Any]:
        if bid in self.bindings:
            if owner is not None:
                self.binding_owners.setdefault(bid, owner)
            return self.bindings[bid]
        record = {
            "id": bid, "name": name, "kind": kind,
            "line": int(line or 1), "col": int(col or 1), "offset": int(offset or 0),
            "scope": scope, "receiver": receiver, "field": field, "escaped": False,
        }
        self.bindings[bid] = record
        self.binding_order.append(bid)
        self.binding_owners[bid] = owner if owner is not None else self
        return record

    def _add_param(self, arg: Any) -> None:
        name = str(getattr(arg, "arg", "") or "")
        if not name:
            return
        line, col, start, end = self.pos(arg)
        bid = "b:param:%s" % name
        self._add_binding(bid, name, "param", line, col, start, "fn")
        self.param_ids[name] = bid
        self.params.append({"name": name, "binding": bid, "line": line, "col": col,
                            "offset": start})

    def _add_local(self, name: str, line: int, col: int, offset: int, scope: str,
                   kind: str = "local", bid: Optional[str] = None) -> str:
        if bid is None:
            bid = "b:local:%s" % name
        self._add_binding(bid, name, kind, line, col, offset, scope)
        if kind == "local" and scope == "fn":
            self.local_ids[name] = bid
        return bid

    def _module_binding(self, name: str) -> str:
        bid = "b:global:%s" % name
        if bid not in self.bindings:
            pos = self.b.module_positions.get(name)
            if pos is None:
                line, col, start = 1, 1, 0
            else:
                line, col, start = pos[0], pos[1], pos[2]
            self._add_binding(bid, name, "global", line, col, start, "module")
        return bid

    def _capture_binding(self, outer: "_FlowFn", bid: str) -> str:
        if bid not in self.bindings:
            source = outer.bindings.get(bid)
            if source is None:
                return bid
            copy = dict(source)
            copy["scope"] = "fn:%s" % outer.key
            self.bindings[bid] = copy
            self.binding_order.append(bid)
            self.binding_owners[bid] = outer
        return bid

    def _ensure_field(self, receiver: str, field: str, node: Any) -> str:
        bid = "b:field:%s:%s" % (receiver, field)
        if bid not in self.bindings:
            line, col, start, _end = self.pos(node)
            owner = self.class_info.get("qualname") if (receiver == "self" and self.class_info) else None
            scope = ("class:%s" % owner) if owner else "fn"
            self._add_binding(bid, field, "field", line, col, start, scope,
                              receiver=receiver, field=field)
        return bid

    def _field_for_attr(self, node: Any) -> Optional[str]:
        """Resolve ``receiver.attr`` (dotted receivers only) to a field binding."""
        if not isinstance(node, ast.Attribute):
            return None
        base = node.value
        if isinstance(base, ast.Name):
            receiver = base.id
        elif isinstance(base, ast.Attribute):
            if self._field_for_attr(base) is None:
                return None
            receiver = _ps._dotted(base)
        else:
            return None
        receiver = _ps._dotted(base) if isinstance(base, ast.Attribute) else receiver
        if not receiver:
            return None
        return self._ensure_field(receiver, node.attr, node)

    # -- scope resolution --------------------------------------------------
    def _prepare(self) -> None:
        args = self.node.args
        positional = list(getattr(args, "posonlyargs", []) or []) + list(getattr(args, "args", []) or [])
        ordered = list(positional)
        vararg = getattr(args, "vararg", None)
        if vararg is not None:
            ordered.append(vararg)
        ordered.extend(list(getattr(args, "kwonlyargs", []) or []))
        kwarg = getattr(args, "kwarg", None)
        if kwarg is not None:
            ordered.append(kwarg)
        for arg in ordered:
            self._add_param(arg)
            self.param_nodes.append(arg)

        self.local_kinds = _collect_scope_bindings(
            self.node.body, self.node.args,
            is_method=bool(self.entry.get("is_method")),
            decorators=self.node.decorator_list,
        )
        positions = _flow_binding_positions(self.node.body, self.map)
        fallback = self.pos(self.node)
        for name, kinds in self.local_kinds.items():
            if name in self.param_ids:
                continue
            pos = positions.get(name) or (fallback[0], fallback[1], fallback[2], fallback[3])
            if "global" in kinds:
                self.global_names.add(name)
                bid = "b:global:%s" % name
                self._add_binding(bid, name, "global", pos[0], pos[1], pos[2], "module")
            elif "nonlocal" in kinds:
                self.nonlocal_names.add(name)
            else:
                bid = self._add_local(name, pos[0], pos[1], pos[2], "fn")
                if "def" in kinds or "class" in kinds:
                    self.bindings[bid]["callable"] = True
        if self.class_info is not None:
            self._collect_class_fields(self.class_info["node"])

    def _collect_class_fields(self, cls: Any) -> None:
        cached = self.b.class_field_cache.get(id(cls))
        if cached is not None:
            fields, inits = cached
            self.class_fields = dict(fields)
            self.field_inits = [dict(item) for item in inits]
            for name, pos in fields.items():
                self._ensure_field("self", name, _PosProxy(pos))
            return
        fields: Dict[str, Tuple[int, int, int, int]] = {}

        def record(name: str, node: Any) -> None:
            if name and name not in fields:
                fields[name] = self.pos(node)

        def walk_targets(node: Any) -> None:
            if node is None:
                return
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) \
                    and node.value.id == "self":
                record(node.attr, node)
                return
            if isinstance(node, (ast.Tuple, ast.List)):
                for element in node.elts:
                    walk_targets(element)
            elif isinstance(node, ast.Starred):
                walk_targets(node.value)

        def record_class_target(node: Any) -> None:
            if node is None:
                return
            if isinstance(node, ast.Name):
                record(node.id, node)
            elif isinstance(node, (ast.Tuple, ast.List)):
                for element in node.elts:
                    record_class_target(element)
            elif isinstance(node, ast.Starred):
                record_class_target(node.value)

        def scan_body(body: Sequence[Any]) -> None:
            for stmt in body:
                if isinstance(stmt, ast.ClassDef):
                    continue
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for sub in ast.walk(stmt):
                        targets: List[Any] = []
                        if isinstance(sub, ast.Assign):
                            targets = list(sub.targets)
                        elif isinstance(sub, (ast.AnnAssign, ast.AugAssign,
                                              ast.For, ast.AsyncFor)):
                            targets = [sub.target]
                        elif isinstance(sub, (ast.With, ast.AsyncWith)):
                            targets = [item.optional_vars for item in sub.items
                                       if item.optional_vars is not None]
                        for target in targets:
                            for node in ast.walk(target):
                                if isinstance(node, ast.Attribute) \
                                        and isinstance(node.value, ast.Name) \
                                        and node.value.id == "self":
                                    record(node.attr, node)
                    continue
                if isinstance(stmt, ast.Assign):
                    for target in stmt.targets:
                        record_class_target(target)
                        walk_targets(target)
                elif isinstance(stmt, ast.AnnAssign):
                    record_class_target(stmt.target)
                    walk_targets(stmt.target)
                elif isinstance(stmt, ast.AugAssign):
                    record_class_target(stmt.target)
                    walk_targets(stmt.target)

        scan_body(cls.body)
        for stmt in cls.body:
            if isinstance(stmt, ast.ClassDef):
                continue
            if isinstance(stmt, ast.Assign) and stmt.value is not None:
                for target in stmt.targets:
                    if isinstance(target, ast.Name) and target.id in fields:
                        self.field_inits.append({"name": target.id, "node": target,
                                                 "value": stmt.value, "op": "="})
            elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None \
                    and isinstance(stmt.target, ast.Name) and stmt.target.id in fields:
                self.field_inits.append({"name": stmt.target.id, "node": stmt.target,
                                         "value": stmt.value, "op": "="})
        self.class_fields = fields
        self.b.class_field_cache[id(cls)] = (dict(fields),
                                             [dict(item) for item in self.field_inits])
        for name, pos in fields.items():
            self._ensure_field("self", name, _PosProxy(pos))

    def _lookup_own(self, name: str) -> Optional[str]:
        if name in self.param_ids:
            return self.param_ids[name]
        if name in self.global_names:
            return self._module_binding(name)
        if name in self.nonlocal_names:
            return None
        return self.local_ids.get(name)

    def _resolve_parent(self, name: str) -> Tuple[Optional[str], Optional["_FlowFn"]]:
        current = self.parent
        hops = 0
        while current is not None and hops < 64:
            if name in current.local_kinds and "nonlocal" in current.local_kinds.get(name, []):
                current = current.parent
                hops += 1
                continue
            bid = current._lookup_own(name)
            if bid is not None:
                if name in current.global_names:
                    return self._module_binding(name), self
                return self._capture_binding(current, bid), current
            current = current.parent
            hops += 1
        return None, None

    def _resolve_class_name(self, name: str) -> Tuple[Optional[str], Optional["_FlowFn"]]:
        if name in self.class_fields:
            return self._ensure_field("self", name, _PosProxy(self.class_fields[name])), self
        if self.parent is not None:
            bid, owner = self.parent._lookup_from_child(name)
            if bid is not None:
                return bid, owner
        if name in self.b.module_names:
            return self._module_binding(name), self
        return None, None

    def _lookup_from_child(self, name: str) -> Tuple[Optional[str], Optional["_FlowFn"]]:
        if name in self.local_kinds and "nonlocal" in self.local_kinds.get(name, []):
            return self._resolve_parent(name)
        bid = self._lookup_own(name)
        if bid is not None:
            if name in self.global_names:
                return self._module_binding(name), self
            return bid, self
        if self.parent is not None:
            return self.parent._lookup_from_child(name)
        return None, None

    def resolve(self, name: str, offset: int, in_class: bool = False
                ) -> Tuple[Optional[str], Optional["_FlowFn"]]:
        if in_class:
            bid, owner = self._resolve_class_name(name)
            if bid is not None:
                return bid, owner
        # Innermost lambda/comprehension scope containing this offset wins.
        chosen = None
        chosen_span = None
        for scope in self.scopes:
            start, end = scope["start"], scope["end"]
            if start <= offset < end and name in scope["names"]:
                span = end - start
                if chosen_span is None or span < chosen_span:
                    chosen_span = span
                    chosen = scope
        if chosen is not None:
            return chosen["names"][name], self
        bid = self._lookup_own(name)
        if bid is not None:
            return bid, self
        if name in self.nonlocal_names:
            return self._resolve_parent(name)
        bid, owner = self._resolve_parent(name)
        if bid is not None:
            return bid, owner
        if name in self.b.module_names:
            return self._module_binding(name), self
        return None, None

    # -- indexing (expression spans, lambda/comprehension scopes) ----------
    def _scope_for_lambda(self, node: Any) -> None:
        start, end = self.map.node_offsets(node)
        body_start, body_end = self.map.node_offsets(node.body)
        if body_end > body_start:
            self.lambda_body_ranges.append((body_start, body_end))
        names: Dict[str, str] = {}
        args = node.args
        params = list(getattr(args, "posonlyargs", []) or []) + list(getattr(args, "args", []) or [])
        params += list(getattr(args, "kwonlyargs", []) or [])
        if getattr(args, "vararg", None) is not None:
            params.append(args.vararg)
        if getattr(args, "kwarg", None) is not None:
            params.append(args.kwarg)
        for arg in params:
            name = str(getattr(arg, "arg", "") or "")
            if not name:
                continue
            bid = "b:local:%s@lambda%d" % (name, start)
            if bid not in self.bindings:
                line, col, off, _end = self.pos(arg)
                self._add_local(name, line, col, off, "lambda:%d" % start, bid=bid)
            names[name] = bid

        def walrus_scan(expr: Any) -> None:
            if expr is None:
                return
            if isinstance(expr, ast.Lambda):
                return
            if isinstance(expr, ast.NamedExpr) and isinstance(expr.target, ast.Name):
                name = expr.target.id
                if name not in names:
                    bid = "b:local:%s@lambda%d" % (name, start)
                    if bid not in self.bindings:
                        line, col, off, _end = self.pos(expr.target)
                        self._add_local(name, line, col, off, "lambda:%d" % start, bid=bid)
                    names[name] = bid
                walrus_scan(expr.value)
                return
            for child in ast.iter_child_nodes(expr):
                if isinstance(child, ast.expr):
                    walrus_scan(child)

        walrus_scan(node.body)
        for default in (node.args.defaults or ()):
            walrus_scan(default)
        for default in (node.args.kw_defaults or ()):
            if default is not None:
                walrus_scan(default)
        self.scopes.append({"start": body_start, "end": body_end, "names": names,
                            "kind": "lambda"})

    def _scope_for_comprehension(self, node: Any) -> None:
        start, end = self.map.node_offsets(node)
        names: Dict[str, str] = {}

        def add_target(target: Any) -> None:
            if target is None:
                return
            if isinstance(target, ast.Name):
                name = target.id
                if name not in names:
                    bid = "b:local:%s@comp%d" % (name, start)
                    if bid not in self.bindings:
                        line, col, off, _end = self.pos(target)
                        self._add_local(name, line, col, off, "comp:%d" % start, bid=bid)
                    names[name] = bid
            elif isinstance(target, (ast.Tuple, ast.List)):
                for element in target.elts:
                    add_target(element)
            elif isinstance(target, ast.Starred):
                add_target(target.value)

        for generator in getattr(node, "generators", []) or []:
            add_target(generator.target)
        self.scopes.append({"start": start, "end": end, "names": names,
                            "kind": "comprehension"})
        self.loop_ranges.append((start, end))

    def index_nodes(self) -> None:
        if self.indexed:
            return
        self.indexed = True
        for stmt in self.node.body:
            self._index(stmt, True)

    def _index(self, node: Any, is_root: bool = False) -> None:
        if node is None:
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for decorator in node.decorator_list:
                self._index(decorator)
            self._index_args(node.args)
            if node.returns is not None:
                self._index(node.returns)
            for type_param in (getattr(node, "type_params", []) or []):
                self._index(type_param)
            if is_root:
                for stmt in node.body:
                    self._index(stmt)
            return
        if isinstance(node, ast.ClassDef):
            for decorator in node.decorator_list:
                self._index(decorator)
            for base in node.bases:
                self._index(base)
            for keyword in node.keywords:
                self._index(keyword.value)
            for type_param in (getattr(node, "type_params", []) or []):
                self._index(type_param)
            for stmt in node.body:
                self._index(stmt)
            return
        if isinstance(node, ast.Lambda):
            self._scope_for_lambda(node)
            self._index_args(node.args)
            self._index(node.body)
            return
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            self._scope_for_comprehension(node)
        if isinstance(node, _FOR_NODES) or isinstance(node, ast.While):
            start, end = self.map.node_offsets(node)
            self.loop_ranges.append((start, end))
        if isinstance(node, _TRYS):
            start, end = self.map.node_offsets(node)
            self.try_ranges.append((start, end))
        if isinstance(node, ast.expr):
            key = self.map.node_offsets(node)
            self.expr_by_span.setdefault(key, node)
        if _MATCH_NODE is not None and isinstance(node, _MATCH_NODE):
            for case in node.cases:
                self._index_pattern(case.pattern)
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.AST):
                self._index(child)

    def _index_args(self, args: Any) -> None:
        for default in (getattr(args, "defaults", []) or []):
            self._index(default)
        for default in (getattr(args, "kw_defaults", []) or []):
            if default is not None:
                self._index(default)
        for arg in (list(getattr(args, "posonlyargs", []) or [])
                    + list(getattr(args, "args", []) or [])
                    + list(getattr(args, "kwonlyargs", []) or [])):
            if getattr(arg, "annotation", None) is not None:
                self._index(arg.annotation)
        for special in (getattr(args, "vararg", None), getattr(args, "kwarg", None)):
            if special is not None and getattr(special, "annotation", None) is not None:
                self._index(special.annotation)

    def _index_pattern(self, pattern: Any) -> None:
        if pattern is None:
            return
        if isinstance(pattern, ast.AST):
            self.pattern_by_span.setdefault(self.map.node_offsets(pattern), pattern)
        for child in ast.iter_child_nodes(pattern):
            self._index_pattern(child)

    def flags_for(self, offset: int) -> Tuple[bool, bool]:
        in_lambda = any(start <= offset < end for start, end in self.lambda_body_ranges)
        if in_lambda:
            return False, False
        loop = any(start <= offset < end for start, end in self.loop_ranges)
        try_flag = any(start <= offset < end for start, end in self.try_ranges)
        return loop, try_flag

    # -- identifier refs ---------------------------------------------------
    def _append_ref(self, refs: List[Dict[str, Any]], node: Any, name: str, role: str,
                    arg_index: Optional[int], binding: Optional[str],
                    display: Optional[str] = None) -> None:
        line, col, start, _end = self.pos(node)
        refs.append({
            "name": name, "display": display if display is not None else name,
            "binding": binding, "offset": start, "line": line, "col": col,
            "role": role, "arg_index": arg_index,
        })

    def expr_refs(self, node: Any, role: str = "value", arg_index: Optional[int] = None,
                  in_class: bool = False) -> List[Dict[str, Any]]:
        refs: List[Dict[str, Any]] = []
        self._collect_refs(node, role, arg_index, refs, in_class)
        return refs

    def _collect_refs(self, node: Any, role: str, arg_index: Optional[int],
                      refs: List[Dict[str, Any]], in_class: bool = False) -> None:
        if node is None:
            return
        if isinstance(node, ast.Name):
            offset = self.pos(node)[2]
            bid, _owner = self.resolve(node.id, offset, in_class=in_class)
            self._append_ref(refs, node, node.id, role, arg_index, bid)
            return
        if isinstance(node, ast.Attribute):
            bid = self._field_for_attr(node)
            self._append_ref(refs, node, node.attr, role, arg_index, bid,
                             display=self.map.text(node))
            return
        if isinstance(node, ast.Call):
            flat = role == "condition"
            callee = node.func
            callee_role = "condition" if flat else "callee"
            arg_role = "condition" if flat else "argument"
            if isinstance(callee, ast.Attribute):
                self._collect_refs(callee.value, role, arg_index, refs, in_class)
                self._append_ref(refs, callee, callee.attr, callee_role, arg_index, None,
                                 display=self.map.text(callee))
            elif isinstance(callee, ast.Name):
                offset = self.pos(callee)[2]
                bid, _owner = self.resolve(callee.id, offset, in_class=in_class)
                self._append_ref(refs, callee, callee.id, callee_role, arg_index, bid)
            else:
                self._collect_refs(callee, callee_role, arg_index, refs, in_class)
            for index, arg in enumerate(node.args):
                slot = arg_index if arg_index is not None else index
                value = arg.value if isinstance(arg, ast.Starred) else arg
                self._collect_refs(value, arg_role, slot, refs, in_class)
            for offset_index, keyword in enumerate(node.keywords):
                slot = arg_index if arg_index is not None else len(node.args) + offset_index
                self._collect_refs(keyword.value, arg_role, slot, refs, in_class)
            return
        if isinstance(node, ast.Lambda):
            for default in (node.args.defaults or ()):
                self._collect_refs(default, role, arg_index, refs, in_class)
            for default in (node.args.kw_defaults or ()):
                if default is not None:
                    self._collect_refs(default, role, arg_index, refs, in_class)
            return
        if isinstance(node, ast.NamedExpr):
            self._collect_refs(node.value, role, arg_index, refs, in_class)
            return
        if isinstance(node, ast.IfExp):
            self._collect_refs(node.body, role, arg_index, refs, in_class)
            self._collect_refs(node.test, "condition" if role != "condition" else role,
                               arg_index, refs, in_class)
            self._collect_refs(node.orelse, role, arg_index, refs, in_class)
            return
        if isinstance(node, ast.BoolOp):
            for value in node.values:
                self._collect_refs(value, role, arg_index, refs, in_class)
            return
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if key is not None:
                    self._collect_refs(key, role, arg_index, refs, in_class)
                self._collect_refs(value, role, arg_index, refs, in_class)
            return
        if isinstance(node, ast.Starred):
            self._collect_refs(node.value, role, arg_index, refs, in_class)
            return
        if isinstance(node, ast.JoinedStr):
            for value in node.values:
                self._collect_refs(value, role, arg_index, refs, in_class)
            return
        if isinstance(node, ast.FormattedValue):
            self._collect_refs(node.value, role, arg_index, refs, in_class)
            if node.format_spec is not None:
                self._collect_refs(node.format_spec, role, arg_index, refs, in_class)
            return
        if isinstance(node, ast.Compare):
            self._collect_refs(node.left, role, arg_index, refs, in_class)
            for comparator in node.comparators:
                self._collect_refs(comparator, role, arg_index, refs, in_class)
            return
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.expr):
                self._collect_refs(child, role, arg_index, refs, in_class)
            elif isinstance(child, ast.keyword):
                self._collect_refs(child.value, role, arg_index, refs, in_class)

    # -- events ------------------------------------------------------------
    def _event_kind(self, binding: str, op: str, is_field: bool) -> str:
        if op not in ("=", ":="):
            return "update"
        if is_field:
            return "assign"
        record = self.bindings.get(binding)
        if record is not None and record["kind"] in ("param", "global"):
            return "assign"
        if binding in self.seen_value:
            return "assign"
        self.seen_value.add(binding)
        return "init"

    def _record_event(self, node: Any, target: str, binding: str, kind: str, op: str,
                      rhs_node: Any, rhs_text: str, guards: Sequence[Dict[str, Any]],
                      refs: Optional[List[Dict[str, Any]]] = None,
                      unknown: bool = False) -> Dict[str, Any]:
        line, col, start, end = self.pos(node)
        loop, try_flag = self.flags_for(start)
        if refs is None:
            refs = self.expr_refs(rhs_node, "value") if rhs_node is not None else []
        event = {
            "id": "pending", "binding": binding, "name": self.bindings.get(binding, {}).get("name", target),
            "kind": kind, "line": line, "col": col, "offset": start, "end_offset": end,
            "op": op, "target": target, "rhs_text": rhs_text,
            "guards": _flow_guards(guards), "loop": loop, "try": try_flag,
            "unknown": bool(unknown) or bool(self.bindings.get(binding, {}).get("escaped")),
            "refs": refs, "_seq": self.seq,
        }
        self.seq += 1
        self.events.append(event)
        owner = self.binding_owners.get(binding)
        if owner is not None and owner is not self and kind != "capture":
            capture = dict(event)
            capture.update({
                "id": "pending", "kind": "capture", "guards": [], "loop": False,
                "try": False, "unknown": True, "refs": [], "_seq": owner.seq,
            })
            owner.events.append(capture)
            owner.seq += 1
        return event

    def _emit_target(self, target: Any, guards: Sequence[Dict[str, Any]], op: str,
                     rhs_node: Any, rhs_text: str, forced_kind: Optional[str] = None) -> None:
        if target is None:
            return
        if isinstance(target, ast.Name):
            offset = self.pos(target)[2]
            bid, _owner = self.resolve(target.id, offset)
            if bid is None:
                return
            kind = forced_kind or self._event_kind(bid, op, False)
            self._record_event(target, target.id, bid, kind, op, rhs_node, rhs_text, guards)
            self._maybe_alias(bid, rhs_node)
            return
        if isinstance(target, ast.Attribute):
            display = self.map.text(target)
            bid = self._field_for_attr(target)
            if bid is None:
                line, col, start, _end = self.pos(target)
                bid = "b:unknown:%s@%d" % (display, start)
                self._add_binding(bid, display, "unknown", line, col, start, "fn")
            kind = forced_kind or self._event_kind(bid, op, True)
            self._record_event(target, display, bid, kind, op, rhs_node, rhs_text, guards)
            self._maybe_alias(bid, rhs_node)
            self._walk_target_exprs(target, guards)
            return
        if isinstance(target, ast.Starred):
            self._emit_target(target.value, guards, op, rhs_node, rhs_text, forced_kind)
            return
        if isinstance(target, (ast.Tuple, ast.List)):
            for element in target.elts:
                self._emit_target(element, guards, op, rhs_node, rhs_text, forced_kind)
            return
        if isinstance(target, ast.Subscript):
            self._walk_target_exprs(target, guards)
            return
        self._walk_target_exprs(target, guards)

    def _walk_target_exprs(self, target: Any, guards: Sequence[Dict[str, Any]]) -> None:
        if isinstance(target, ast.Attribute):
            self._walk_expr_events(target.value, guards)
        elif isinstance(target, ast.Subscript):
            self._walk_expr_events(target.value, guards)
            self._walk_expr_events(target.slice, guards)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for element in target.elts:
                self._walk_target_exprs(element, guards)
        elif isinstance(target, ast.Starred):
            self._walk_target_exprs(target.value, guards)

    def _maybe_alias(self, bid: Optional[str], rhs_node: Any) -> None:
        """Mark a local assigned a lambda/alias as an unknown callable."""
        if not bid or bid not in self.bindings or rhs_node is None:
            return
        if isinstance(rhs_node, ast.Lambda):
            self.bindings[bid]["escaped"] = True
            self.alias_ids.add(bid)
            return
        if isinstance(rhs_node, ast.Name):
            offset = self.pos(rhs_node)[2]
            rid, _owner = self.resolve(rhs_node.id, offset)
            if rid is not None and (self.bindings.get(rid, {}).get("escaped")
                                    or rid in self.alias_ids):
                self.bindings[bid]["escaped"] = True
                self.alias_ids.add(bid)

    def _walk_expr_events(self, node: Any, guards: Sequence[Dict[str, Any]]) -> None:
        if node is None:
            return
        if isinstance(node, ast.NamedExpr):
            self._emit_target(node.target, guards, ":=", node.value, self.map.text(node.value))
            self._walk_expr_events(node.value, guards)
            return
        if isinstance(node, ast.BoolOp):
            is_and = isinstance(node.op, ast.And)
            conditions: List[Dict[str, Any]] = []
            for index, value in enumerate(node.values):
                self._walk_expr_events(value, list(guards) + conditions)
                text = self.map.text(value)
                line, col = _node_line_col(value)
                conditions.append(_guard_detail(text, is_and, line, "short_circuit", col))
            return
        if isinstance(node, ast.IfExp):
            text = self.map.text(node.test)
            line, col = _node_line_col(node.test)
            self._walk_expr_events(node.test, guards)
            self._walk_expr_events(node.body, list(guards) + [
                _guard_detail(text, True, line, "ternary", col)])
            self._walk_expr_events(node.orelse, list(guards) + [
                _guard_detail(text, False, line, "ternary", col)])
            return
        if isinstance(node, ast.Lambda):
            for default in (node.args.defaults or ()):
                self._walk_expr_events(default, guards)
            for default in (node.args.kw_defaults or ()):
                if default is not None:
                    self._walk_expr_events(default, guards)
            return
        if isinstance(node, ast.Call):
            self._walk_expr_events(node.func, guards)
            for arg in node.args:
                self._walk_expr_events(arg.value if isinstance(arg, ast.Starred) else arg, guards)
            for keyword in node.keywords:
                self._walk_expr_events(keyword.value, guards)
            return
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.expr):
                self._walk_expr_events(child, guards)
            elif isinstance(child, ast.keyword):
                self._walk_expr_events(child.value, guards)

    def _walk_stmts(self, stmts: Sequence[Any], guards: Sequence[Dict[str, Any]]) -> None:
        active = list(guards)
        for stmt in stmts:
            self._walk_stmt(stmt, active)
            if self.support._stmt_always_exits(stmt):
                break
            if isinstance(stmt, ast.If):
                _dead, details = self.support._if_fallthrough(stmt)
                if details:
                    active = active + list(details)

    def _walk_if(self, node: ast.If, guards: Sequence[Dict[str, Any]],
                 previous: Sequence[Dict[str, Any]], kind: str) -> None:
        entry = list(previous)
        test_text = self.map.text(node.test)
        test_line, test_col = _node_line_col(node.test)
        branch_guards = list(guards) + entry
        self._walk_expr_events(node.test, branch_guards)
        body_guards = branch_guards + [
            _guard_detail(test_text, True, test_line, kind, test_col)]
        self._walk_stmts(node.body, body_guards)
        if not node.orelse:
            return
        token = self.support._orelse_keyword(node)
        if token is not None and token[0] == "elif" and len(node.orelse) == 1 \
                and isinstance(node.orelse[0], ast.If):
            next_previous = entry + [
                _guard_detail(test_text, False, test_line, "elif", test_col)]
            self._walk_if(node.orelse[0], guards, next_previous, "elif")
            return
        else_guards = branch_guards + [
            _guard_detail(test_text, False, test_line, "else", test_col)]
        if len(node.orelse) == 1 and isinstance(node.orelse[0], ast.If):
            self._walk_stmt(node.orelse[0], else_guards)
        else:
            self._walk_stmts(node.orelse, else_guards)

    def _pattern_captures(self, pattern: Any) -> List[Tuple[str, Any]]:
        out: List[Tuple[str, Any]] = []
        if pattern is None:
            return out
        if isinstance(pattern, ast.MatchAs):
            if pattern.name:
                out.append((pattern.name, pattern))
            out.extend(self._pattern_captures(pattern.pattern))
        elif isinstance(pattern, ast.MatchStar):
            if pattern.name:
                out.append((pattern.name, pattern))
        elif isinstance(pattern, ast.MatchMapping):
            if pattern.rest:
                out.append((pattern.rest, pattern))
            for sub in pattern.patterns:
                out.extend(self._pattern_captures(sub))
        elif isinstance(pattern, ast.MatchSequence):
            for sub in pattern.patterns:
                out.extend(self._pattern_captures(sub))
        elif isinstance(pattern, ast.MatchOr):
            for sub in pattern.patterns:
                out.extend(self._pattern_captures(sub))
        elif isinstance(pattern, ast.MatchClass):
            for sub in pattern.patterns:
                out.extend(self._pattern_captures(sub))
            for sub in pattern.kwd_patterns:
                out.extend(self._pattern_captures(sub))
        return out

    def _walk_pattern_exprs(self, pattern: Any, guards: Sequence[Dict[str, Any]]) -> None:
        if pattern is None:
            return
        if isinstance(pattern, ast.MatchValue):
            self._walk_expr_events(pattern.value, guards)
        elif isinstance(pattern, ast.MatchAs):
            self._walk_pattern_exprs(pattern.pattern, guards)
        elif isinstance(pattern, ast.MatchSequence):
            for sub in pattern.patterns:
                self._walk_pattern_exprs(sub, guards)
        elif isinstance(pattern, ast.MatchMapping):
            for key in pattern.keys:
                self._walk_expr_events(key, guards)
            for sub in pattern.patterns:
                self._walk_pattern_exprs(sub, guards)
        elif isinstance(pattern, ast.MatchClass):
            self._walk_expr_events(pattern.cls, guards)
            for sub in pattern.patterns:
                self._walk_pattern_exprs(sub, guards)
            for sub in pattern.kwd_patterns:
                self._walk_pattern_exprs(sub, guards)
        elif isinstance(pattern, ast.MatchOr):
            for sub in pattern.patterns:
                self._walk_pattern_exprs(sub, guards)

    def _walk_match(self, node: Any, guards: Sequence[Dict[str, Any]]) -> None:
        self._walk_expr_events(node.subject, guards)
        previous: List[Dict[str, Any]] = []
        irrefutable_seen = False
        for case in node.cases:
            pattern_text = self.map.text(case.pattern)
            pattern_line, pattern_col = _node_line_col(case.pattern)
            guard_text = self.map.text(case.guard) if case.guard is not None else None
            irrefutable = _pattern_irrefutable(case.pattern)
            if guard_text is None:
                condition_text = pattern_text
            elif irrefutable:
                condition_text = guard_text
            else:
                condition_text = "(%s) and (%s)" % (pattern_text, guard_text)
            case_dead = irrefutable_seen
            case_guards = list(guards) + previous
            self._walk_pattern_exprs(case.pattern, case_guards)
            guard_guards = case_guards
            if not irrefutable and not case_dead:
                guard_guards = case_guards + [
                    _guard_detail(pattern_text, True, pattern_line, "case", pattern_col)]
            if case.guard is not None:
                self._walk_expr_events(case.guard, guard_guards)
                guard_line, guard_col = _node_line_col(case.guard)
                body_guards = guard_guards + [
                    _guard_detail(guard_text or "", True, guard_line, "match_guard", guard_col)]
            else:
                body_guards = guard_guards
            for name, node in self._pattern_captures(case.pattern):
                bid, _owner = self.resolve(name, self.pos(node)[2])
                if bid is not None:
                    self._record_event(node, name, bid, "init", "=", None, pattern_text,
                                       body_guards)
            self._walk_stmts(case.body, body_guards)
            if irrefutable and case.guard is None:
                irrefutable_seen = True
            else:
                previous = previous + [
                    _guard_detail(condition_text, False, pattern_line, "case", pattern_col)]

    def _walk_stmt(self, stmt: Any, guards: Sequence[Dict[str, Any]]) -> None:
        if stmt is None:
            return
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for decorator in stmt.decorator_list:
                self._walk_expr_events(decorator, guards)
            for default in (stmt.args.defaults or ()):
                self._walk_expr_events(default, guards)
            for default in (stmt.args.kw_defaults or ()):
                if default is not None:
                    self._walk_expr_events(default, guards)
            for arg in (list(stmt.args.posonlyargs) + list(stmt.args.args)
                        + list(stmt.args.kwonlyargs)):
                if arg.annotation is not None:
                    self._walk_expr_events(arg.annotation, guards)
            if stmt.returns is not None:
                self._walk_expr_events(stmt.returns, guards)
            return
        if isinstance(stmt, ast.ClassDef):
            for decorator in stmt.decorator_list:
                self._walk_expr_events(decorator, guards)
            for base in stmt.bases:
                self._walk_expr_events(base, guards)
            for keyword in stmt.keywords:
                self._walk_expr_events(keyword.value, guards)
            return
        if isinstance(stmt, ast.Assign):
            text = self.map.text(stmt.value)
            for target in stmt.targets:
                self._emit_target(target, guards, "=", stmt.value, text)
            self._walk_expr_events(stmt.value, guards)
            return
        if isinstance(stmt, ast.AnnAssign):
            if stmt.value is not None:
                self._emit_target(stmt.target, guards, "=", stmt.value, self.map.text(stmt.value))
                self._walk_expr_events(stmt.value, guards)
            else:
                self._walk_target_exprs(stmt.target, guards)
            self._walk_expr_events(stmt.annotation, guards)
            return
        if isinstance(stmt, ast.AugAssign):
            self._emit_target(stmt.target, guards, _AUG_OPS.get(type(stmt.op), "?="),
                              stmt.value, self.map.text(stmt.value))
            self._walk_target_exprs(stmt.target, guards)
            self._walk_expr_events(stmt.value, guards)
            return
        if isinstance(stmt, ast.If):
            self._walk_if(stmt, guards, (), "if")
            return
        if isinstance(stmt, _FOR_NODES):
            self._walk_expr_events(stmt.iter, guards)
            self._emit_target(stmt.target, guards, "for", stmt.iter, self.map.text(stmt.iter),
                              forced_kind="assign")
            self._walk_stmts(stmt.body, guards)
            self._walk_stmts(stmt.orelse, guards)
            return
        if isinstance(stmt, ast.While):
            self._walk_expr_events(stmt.test, guards)
            self._walk_stmts(stmt.body, guards)
            self._walk_stmts(stmt.orelse, guards)
            return
        if isinstance(stmt, _WITH_NODES):
            for item in stmt.items:
                self._walk_expr_events(item.context_expr, guards)
                if item.optional_vars is not None:
                    self._emit_target(item.optional_vars, guards, "as", item.context_expr,
                                      self.map.text(item.context_expr), forced_kind="init")
            self._walk_stmts(stmt.body, guards)
            return
        if isinstance(stmt, _TRYS):
            self._walk_stmts(stmt.body, guards)
            for handler in stmt.handlers:
                self._walk_expr_events(handler.type, guards)
                if handler.name:
                    bid, _owner = self.resolve(handler.name, self.pos(handler)[2])
                    if bid is not None:
                        self._record_event(handler, handler.name, bid, "init", "as",
                                           None, "exception", guards)
                self._walk_stmts(handler.body, guards)
            self._walk_stmts(stmt.orelse, guards)
            self._walk_stmts(stmt.finalbody, guards)
            return
        if _MATCH_NODE is not None and isinstance(stmt, _MATCH_NODE):
            self._walk_match(stmt, guards)
            return
        if isinstance(stmt, ast.Delete):
            for target in stmt.targets:
                self._walk_target_exprs(target, guards)
            return
        if isinstance(stmt, (ast.Return, ast.Expr)):
            self._walk_expr_events(getattr(stmt, "value", None), guards)
            return
        if isinstance(stmt, ast.Raise):
            self._walk_expr_events(stmt.exc, guards)
            self._walk_expr_events(stmt.cause, guards)
            return
        if isinstance(stmt, ast.Assert):
            self._walk_expr_events(stmt.test, guards)
            self._walk_expr_events(stmt.msg, guards)
            return
        if _TYPE_ALIAS_NODE is not None and isinstance(stmt, _TYPE_ALIAS_NODE):
            self._walk_expr_events(getattr(stmt, "value", None), guards)
            return
        if isinstance(stmt, (ast.Import, ast.ImportFrom, ast.Global, ast.Nonlocal,
                             ast.Pass, ast.Break, ast.Continue)):
            return
        for child in ast.iter_child_nodes(stmt):
            if isinstance(child, ast.stmt):
                self._walk_stmt(child, guards)
            elif isinstance(child, ast.expr):
                self._walk_expr_events(child, guards)

    # -- field initializers / event driver ---------------------------------
    def build_field_inits(self) -> None:
        for init in self.field_inits:
            node = init["node"]
            bid = self._ensure_field("self", init["name"], node)
            refs = self.expr_refs(init["value"], "value", in_class=True)
            self._record_event(node, init["name"], bid, "field_init", "=",
                               init["value"], self.map.text(init["value"]), [], refs=refs)

    def build_events(self) -> None:
        self.index_nodes()
        self.build_field_inits()
        for arg, param in zip(self.param_nodes, self.params):
            self._record_event(arg, param["name"], param["binding"], "param", "",
                               None, "", [])
        self._walk_stmts(self.node.body, [])
        for target in (self.node.decorator_list if hasattr(self.node, "decorator_list") else []):
            self._walk_expr_events(target, [])

    # -- sites -------------------------------------------------------------
    def _target_ref(self, node: Any, binding: Optional[str], display: str,
                    role: str = "target") -> Dict[str, Any]:
        line, col, start, _end = self.pos(node)
        name = node.attr if isinstance(node, ast.Attribute) else display
        return {"name": name, "display": display, "binding": binding,
                "offset": start, "line": line, "col": col,
                "role": role, "arg_index": None}

    def _pattern_refs(self, pattern: Any, role: str = "condition") -> List[Dict[str, Any]]:
        refs: List[Dict[str, Any]] = []
        if pattern is None:
            return refs
        for child in ast.iter_child_nodes(pattern):
            if isinstance(child, ast.expr):
                refs.extend(self.expr_refs(child, role))
            elif isinstance(child, ast.AST):
                refs.extend(self._pattern_refs(child, role))
        return refs

    def build_sites(self, operations: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        self.index_nodes()
        sites: Dict[str, Any] = {}
        for op in operations or []:
            category = str(op.get("category") or "")
            if category not in ("write", "read", "call", "branch"):
                continue
            line = int(op.get("line") or 1)
            col = int(op.get("col") or 1)
            key = "%d:%d:%s" % (line, col, category)
            span = op.get("span") or {}
            start = int(span.get("start_offset") or 0)
            end = int(span.get("end_offset") or 0)
            loop, try_flag = self.flags_for(start)
            refs: List[Dict[str, Any]] = []
            target: Dict[str, Any] = {"binding": None, "display": ""}
            unknown = bool(op.get("lambda_body"))
            node = self.expr_by_span.get((start, end))
            if category == "call":
                if isinstance(node, ast.Call):
                    refs = self.expr_refs(node, "value")
                    callee = node.func
                    display = self.map.text(callee)
                    if isinstance(callee, ast.Name):
                        offset = self.pos(callee)[2]
                        bid, _owner = self.resolve(callee.id, offset)
                    else:
                        bid = None
                    target = {"binding": bid, "display": display}
                    callback_unknown = False
                    if bid is not None and self.bindings.get(bid, {}).get("escaped"):
                        unknown = True
                        callback_unknown = True
                    elif isinstance(callee, ast.Attribute) and isinstance(callee.value, ast.Name):
                        base_bid, _base_owner = self.resolve(
                            callee.value.id, self.pos(callee.value)[2])
                        if base_bid is not None and self.bindings.get(base_bid, {}).get("escaped"):
                            unknown = True
                            callback_unknown = True
                    if isinstance(callee, ast.Name) and bid is not None:
                        callee_binding = self.bindings.get(bid, {})
                        if (callee_binding.get("kind") in ("param", "local", "unknown")
                                and not callee_binding.get("callable")):
                            # Calling a parameter/local callable is an unknown
                            # callback: its arguments escape to that callback.
                            unknown = True
                            callback_unknown = True
                            callee_binding["escaped"] = True
                    if callback_unknown:
                        for ref in refs:
                            if ref.get("role") in ("argument", "value") and ref.get("binding"):
                                target_binding = self.bindings.get(ref["binding"])
                                if target_binding is not None:
                                    target_binding["escaped"] = True
                else:
                    target = {"binding": None,
                              "display": str(op.get("callee_spelling") or op.get("callee_expr") or "")}
            elif category in ("read", "write"):
                if isinstance(node, ast.Attribute):
                    bid = self._field_for_attr(node)
                    display = self.map.text(node)
                    target = {"binding": bid, "display": display}
                    refs = [self._target_ref(node, bid, display)]
                    if category == "write":
                        value_span = op.get("value_span") or {}
                        if value_span:
                            value_start = int(value_span.get("start_offset") or 0)
                            value_end = int(value_span.get("end_offset") or 0)
                            value_node = self.expr_by_span.get((value_start, value_end))
                            if value_node is not None:
                                refs.extend(self.expr_refs(value_node, "value"))
                else:
                    target = {"binding": None, "display": str(op.get("display") or "")}
            elif category == "branch":
                kind = str(op.get("kind") or "")
                test_text = str(op.get("test") or "")
                target = {"binding": None, "display": test_text}
                test_span = op.get("test_span") or {}
                test_node = None
                if test_span:
                    test_node = self.expr_by_span.get((
                        int(test_span.get("start_offset") or 0),
                        int(test_span.get("end_offset") or 0)))
                if kind in ("if", "elif", "ternary"):
                    if test_node is not None:
                        refs = self.expr_refs(test_node, "condition")
                elif kind == "match":
                    if test_node is not None:
                        refs = self.expr_refs(test_node, "condition")
                elif kind == "case":
                    pattern_node = None
                    if test_span:
                        pattern_node = self.pattern_by_span.get((
                            int(test_span.get("start_offset") or 0),
                            int(test_span.get("end_offset") or 0)))
                    if pattern_node is not None:
                        refs = self._pattern_refs(pattern_node, "condition")
                    guard_span = op.get("guard_span") or {}
                    if guard_span:
                        guard_node = self.expr_by_span.get((
                            int(guard_span.get("start_offset") or 0),
                            int(guard_span.get("end_offset") or 0)))
                        if guard_node is not None:
                            refs.extend(self.expr_refs(guard_node, "condition"))
            sites[key] = {
                "category": category, "line": line, "col": col,
                "guards": _flow_guards(op.get("guard_details")),
                "target": target, "refs": refs,
                "loop": bool(loop), "try": bool(try_flag), "unknown": bool(unknown),
            }
            if category == "branch" and kind in ("if", "elif", "ternary") \
                    and self.key in self.b.semantic_keys:
                # Semantic branch operations (typed functions) are placed at the
                # test expression start; the structural site sits on the header.
                # Keep an alias so both operation positions resolve to the same
                # facts and condition refs.
                if test_node is not None:
                    t_line, t_col, _t_off, _t_end = self.pos(test_node)
                    alias_key = "%d:%d:branch" % (t_line, t_col)
                    if alias_key not in sites:
                        alias = dict(sites[key])
                        alias["line"] = t_line
                        alias["col"] = t_col
                        sites[alias_key] = alias
        return sites

    # -- output ------------------------------------------------------------
    def binding_list(self) -> List[Dict[str, Any]]:
        ordered: List[str] = []
        seen: set = set()
        for param in self.params:
            bid = param["binding"]
            if bid not in seen:
                ordered.append(bid)
                seen.add(bid)
        for bid in self.binding_order:
            if bid not in seen:
                ordered.append(bid)
                seen.add(bid)
        return [dict(self.bindings[bid]) for bid in ordered if bid in self.bindings]

    def finish_events(self) -> List[Dict[str, Any]]:
        self.events.sort(key=lambda item: (item["offset"], item["col"], item["line"],
                                           item.get("_seq", 0)))
        for index, event in enumerate(self.events):
            event["id"] = "ev:%s:%d:%d" % (self.key, index, event["offset"])
            event.pop("_seq", None)
        return self.events


class _FlowBuilder:
    def __init__(self, path: str, original_text: str, source: str,
                 info: Dict[str, Any], tree: ast.Module,
                 operations: Optional[Dict[str, List[Dict[str, Any]]]] = None,
                 semantic_keys: Optional[Iterable[str]] = None):
        self.path = path
        self.info = info
        self.tree = tree
        self.support = _SiteBuilder(path, original_text, source, info, tree)
        self.map = self.support.map
        self.operations = operations
        self.semantic_keys = set(str(key) for key in (semantic_keys or ()))
        self.class_field_cache: Dict[int, Any] = {}
        self.module_names = _collect_scope_bindings(tree.body)
        self.module_positions = _flow_binding_positions(tree.body, self.map)
        self.span_to_key: Dict[Tuple[Any, ...], str] = {}
        for item in (info.get("functions") or []):
            span = item.get("span") or {}
            self.span_to_key[(span.get("start_line"), span.get("start_col"),
                              span.get("end_line"), span.get("end_col"))] = str(item.get("key"))
        self.entries: List[Dict[str, Any]] = []
        self.functions: Dict[str, _FlowFn] = {}
        self._discover(tree, None, [])

    def _span_key(self, node: Any) -> Tuple[Any, ...]:
        line, col, _start, _end = (int(getattr(node, "lineno", 1) or 1),
                                   int(getattr(node, "col_offset", 0) or 0) + 1,
                                   0, 0)
        span = self.map.span(node)
        return (span["start_line"], span["start_col"], span["end_line"], span["end_col"])

    def _discover(self, node: Any, parent_key: Optional[str],
                  class_stack: List[Dict[str, Any]]) -> None:
        if node is None:
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            key = self.span_to_key.get(self._span_key(node))
            if key:
                item = next((f for f in (self.info.get("functions") or [])
                             if str(f.get("key")) == key), {})
                class_info = class_stack[-1] if class_stack else None
                if not item.get("is_method"):
                    class_info = None
                self.entries.append({
                    "key": key, "node": node, "item": item,
                    "parent_key": parent_key if parent_key else None,
                    "class_info": class_info,
                })
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.stmt) and child in node.body:
                    self._discover(child, key or parent_key, [])
                elif isinstance(child, ast.AST) and not isinstance(child, ast.arguments):
                    # decorators, annotations and default expressions
                    self._discover(child, parent_key, class_stack)
            return
        if isinstance(node, ast.ClassDef):
            parent_qual = class_stack[-1]["qualname"] if class_stack else ""
            qualname = (parent_qual + "." + node.name) if parent_qual else node.name
            info = {"node": node, "qualname": qualname, "name": node.name}
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.stmt) and child in node.body:
                    self._discover(child, parent_key, class_stack + [info])
                elif isinstance(child, ast.AST) and not isinstance(child, ast.arguments):
                    self._discover(child, parent_key, class_stack)
            return
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.AST):
                self._discover(child, parent_key, class_stack)

    def build(self) -> Dict[str, Any]:
        if self.operations is None:
            self.operations = self.support.build()
        for entry in self.entries:
            item = entry["item"]
            if item.get("recovered") or item.get("declaration_only"):
                continue
            parent = self.functions.get(entry["parent_key"]) if entry["parent_key"] else None
            try:
                self.functions[entry["key"]] = _FlowFn(
                    self, entry["key"], entry["node"], item, parent, entry["class_info"])
            except Exception:
                continue
        for context in self.functions.values():
            try:
                context.build_events()
            except Exception:
                continue
        flows: Dict[str, Any] = {}
        for key, context in self.functions.items():
            try:
                sites = context.build_sites((self.operations or {}).get(key) or [])
                events = context.finish_events()
            except Exception:
                continue
            flows[key] = {
                "version": FLOW_VERSION,
                "language": "python",
                "function": key,
                "params": list(context.params),
                "bindings": context.binding_list(),
                "events": events,
                "sites": sites,
            }
        return flows


def flow_facts(path: str, text: str, *, tree: Optional[ast.Module] = None,
               source: Optional[str] = None, info: Optional[Dict[str, Any]] = None,
               operations: Optional[Dict[str, List[Dict[str, Any]]]] = None,
               semantic_keys: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """Return ca-flow-1 per-function flow facts for one Python source text."""
    path = _normalize_path(path)
    text = _normalize_text(text)
    if source is None:
        source = text[1:] if text.startswith("\ufeff") else text
    if tree is None:
        try:
            tree = ast.parse(source, filename=path or "<unknown>")
        except SyntaxError:
            return {}
    if info is None:
        info = _ps._analyze_tree(path, source, tree, len(text.splitlines()))
    if not info.get("ok"):
        return {}
    try:
        builder = _FlowBuilder(path, text, source, info, tree, operations,
                               semantic_keys=semantic_keys)
        return builder.build()
    except Exception:
        return {}


class _LazyFlowMap(dict):
    """Materialise ca-flow-1 facts for a clean Python file on first access.

    Snapshot builds do not persist or consult flow facts (the evidence layer
    reconstructs a file and asks its frontend on demand), so deferring the
    analysis keeps ordinary Python indexing close to AST-parse cost while
    ``program.extra["flows"]`` still behaves like a plain mapping.
    """

    def __init__(self, path: str, original_text: str, source: str,
                 semantic_keys: Optional[Iterable[str]] = None):
        dict.__init__(self)
        self._path = path
        self._original_text = original_text
        self._source = source
        self._semantic_keys = set(str(key) for key in (semantic_keys or ()))
        self._loaded = False
        self._loading = False

    def _ensure(self) -> None:
        if self._loaded or self._loading:
            return
        self._loading = True
        try:
            flows = flow_facts(self._path, self._original_text, source=self._source,
                               semantic_keys=self._semantic_keys)
        except Exception:
            flows = {}
        dict.update(self, flows or {})
        self._loaded = True
        self._loading = False

    def __getitem__(self, key: Any) -> Any:
        self._ensure()
        return dict.__getitem__(self, key)

    def get(self, key: Any, default: Any = None) -> Any:
        self._ensure()
        return dict.get(self, key, default)

    def __contains__(self, key: Any) -> bool:
        self._ensure()
        return dict.__contains__(self, key)

    def __iter__(self):
        self._ensure()
        return dict.__iter__(self)

    def __len__(self) -> int:
        self._ensure()
        return dict.__len__(self)

    def __bool__(self) -> bool:
        self._ensure()
        return dict.__len__(self) > 0

    def items(self):
        self._ensure()
        return dict.items(self)

    def keys(self):
        self._ensure()
        return dict.keys(self)

    def values(self):
        self._ensure()
        return dict.values(self)

    def copy(self) -> Dict[str, Any]:
        self._ensure()
        return dict.copy(self)

    def __repr__(self) -> str:
        self._ensure()
        return dict.__repr__(self)

    def __eq__(self, other: Any) -> bool:
        self._ensure()
        return dict.__eq__(self, other)

    def __ne__(self, other: Any) -> bool:
        return not self.__eq__(other)


def lazy_flow_facts(path: str, text: str, *, source: Optional[str] = None,
                    semantic_keys: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """Return a mapping that computes ca-flow-1 facts on first access."""
    original = _normalize_text(text)
    clean = source if source is not None else (
        original[1:] if original.startswith("\ufeff") else original)
    return _LazyFlowMap(_normalize_path(path), original, clean,
                        semantic_keys=semantic_keys)
