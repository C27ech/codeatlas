"""Controlled C#/JavaScript programs and independent expected facts for R3-A.

The generator writes the expectation table from template parameters *while*
rendering source.  It never calls the product frontend and never parses the
rendered source to derive expectations.  A small layout builder tracks exact
1-based lines, 1-based UTF-8 byte columns and 0-based byte offsets so that
reordering / renaming / comment / newline variants get updated coordinates
without hand editing the table.

Exports:: 

    generate_cases(seed) -> list[dict]
    normalize_expected(expected, renames=None) -> dict

The strict oracle and product comparator live in ``scripts/backend_r3_a.py``.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

SEEDS = (621301, 621302, 621303)
GROUPS = ("cs_foreach", "cs_for", "cs_while", "cs_switch",
          "cs_owner", "cs_combo", "js_regression")
GROUP_COUNTS = {"cs_foreach": 16, "cs_for": 16, "cs_while": 16,
                "cs_switch": 16, "cs_owner": 20, "cs_combo": 16,
                "js_regression": 20}
# Five preservation and five logic variants per group, attached to five
# distinct base families selected deterministically per group.
VARIANT_COUNT = 5

BASE_NAMES = {
    "Ns": "Demo", "C": "C", "Run": "Run",
    "Save": "Save", "Work": "Work", "Test": "Test", "Init": "Init",
    "Check": "Check", "Step": "Step", "Stop": "Stop", "Skip": "Skip",
    "Pick": "Pick", "First": "First", "Second": "Second", "Inner": "Inner",
    "Other": "Other", "Flag": "Flag", "Ready": "Ready", "Next": "Next",
    "More": "More", "D": "DoWork", "Visit": "Visit", "Log": "Log",
    "Record": "Record", "Note": "Note", "Sum": "Sum", "Pair": "Pair",
    "GetItems": "GetItems", "Items": "Items", "Numbers": "Numbers",
    "Filter": "Filter", "Use": "Use", "Handler": "Handler",
    "Register": "Register", "Unregister": "Unregister", "Empty": "Empty",
    "Minor": "Minor", "Major": "Major", "Helper": "Helper",
    "x": "x", "y": "y", "i": "i", "j": "j", "v": "v", "w": "w",
    "xs": "xs", "ys": "ys", "n": "n", "f": "f", "state": "state",
    "bag": "bag", "arr": "arr", "items": "items", "value": "value",
    "count": "count", "mode": "mode", "flag": "flag",
}


def _norm_source_text(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def strip_outer_parens(text: str) -> str:
    """Remove only balanced parentheses wrapping the whole expression.

    Whitespace and string contents are preserved; no global whitespace
    canonicalisation is applied anywhere in this module.
    """
    raw = str(text or "").strip()
    while raw.startswith("(") and raw.endswith(")"):
        depth = 0
        quote = None
        verbatim = False
        closes_at_end = False
        i = 0
        while i < len(raw):
            ch = raw[i]
            if quote is not None:
                if quote == '"' and verbatim:
                    if ch == '"' and i + 1 < len(raw) and raw[i + 1] == '"':
                        i += 2
                        continue
                    if ch == '"':
                        quote = None
                        verbatim = False
                elif ch == "\\":
                    i += 2
                    continue
                elif ch == quote:
                    quote = None
                i += 1
                continue
            if ch in ('"', "'"):
                quote = ch
                verbatim = ch == '"' and i > 0 and raw[i - 1] == "@"
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    closes_at_end = i == len(raw) - 1
                    break
            i += 1
        if not closes_at_end:
            break
        raw = raw[1:-1].strip()
    return raw


def canon_expr(text: str) -> str:
    return strip_outer_parens(text)


def _label_negation_candidates(selector: str, labels: Sequence[Dict[str, Any]]) -> List[str]:
    out: List[str] = []
    sel = canon_expr(selector)
    if not sel:
        return out
    for label in labels:
        if label.get("kind") != "case":
            continue
        lt = str(label.get("text") or "").strip()
        if re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*|\d+|\"[^\"]*\"|'[^']*'|null|true|false", lt):
            for cand in (f"!({sel} == {lt})", f"!({sel} != {lt})",
                         f"!({lt} == {sel})", f"({sel} != {lt})"):
                if cand not in out:
                    out.append(cand)
    return out


def _unique(seq: Iterable[str]) -> List[str]:
    seen = set()
    out = []
    for item in seq:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


class ProgramBuilder:
    """Tiny source writer with an expectation table computed alongside it."""

    def __init__(self, spec: Dict[str, Any], lang: str):
        self.spec = spec
        self.lang = lang
        self.nl = "\r\n" if spec.get("crlf") else "\n"
        self.indent_unit = "  "
        self.indent_level = 0
        self.buf: List[str] = []
        self.line_no = 1
        self.col = 1
        self.byte = 0
        self.char = 0
        self.guards: List[Dict[str, Any]] = []
        self.pending_stack: List[List[Dict[str, Any]]] = [[]]
        self.controls: List[Dict[str, Any]] = []
        self.phase = "top"
        self.owner = "<module>"
        self.owner_decl: Optional[Dict[str, Any]] = None
        self.type_prefix = ""
        self.type_stack: List[str] = []
        self.class_name = ""
        self.used_owner_counts: Dict[str, int] = {}
        self.owners: List[Dict[str, Any]] = []
        self.facts: Dict[str, List[Dict[str, Any]]] = {
            "branches": [], "calls": [], "writes": [], "controls": [],
        }
        self.uncertain_spans: List[Dict[str, Any]] = []
        self.branch_seq = 0
        self.allow_partial = bool(spec.get("allow_partial"))
        self.seed = int(spec.get("seed", 0))
        self.query_owner: Optional[str] = None

    # ------------------------------------------------------------------
    # layout primitives
    # ------------------------------------------------------------------
    def pos(self) -> Dict[str, int]:
        return {"line": self.line_no, "col": self.col, "byte": self.byte}

    def _emit_raw(self, text: str) -> None:
        if not text:
            return
        self.buf.append(text)
        for ch in text:
            b = len(ch.encode("utf8"))
            self.byte += b
            self.char += 1
            if ch == "\n":
                self.line_no += 1
                self.col = 1
            else:
                self.col += b

    def emit(self, text: str) -> None:
        if text is None:
            return
        text = str(text)
        parts = text.split("\n")
        for idx, part in enumerate(parts):
            if idx:
                self._emit_raw(self.nl)
            self._emit_raw(part)

    def emit_newline(self) -> None:
        self._emit_raw(self.nl)

    def emit_indent(self) -> None:
        if self.indent_level > 0:
            self._emit_raw(self.indent_unit * self.indent_level)

    def indent_up(self) -> None:
        self.indent_level += 1

    def indent_down(self) -> None:
        self.indent_level = max(0, self.indent_level - 1)

    def line(self, text: str = "") -> Dict[str, int]:
        """Emit an indented line; return the position of its first token."""
        self.emit_indent()
        start = self.pos()
        if text:
            parts = str(text).split("\n")
            self.emit(parts[0])
            for part in parts[1:]:
                self.emit_newline()
                self.emit_indent()
                self.emit(part)
        self.emit_newline()
        return start

    def line_at(self, text: str) -> Dict[str, int]:
        """Emit indented line and return the token start (after indentation)."""
        self.emit_indent()
        start = self.pos()
        self.emit(text)
        self.emit_newline()
        return start

    def blank_lines(self, count: int = 0) -> None:
        for _ in range(max(0, int(count))):
            self.emit_newline()

    def emit_comments(self, comments: Sequence[str]) -> None:
        for comment in comments or ():
            self.line("// " + str(comment))

    # ------------------------------------------------------------------
    # context / owner scopes
    # ------------------------------------------------------------------
    def n(self, key: str) -> str:
        base = BASE_NAMES.get(key, key)
        return self.spec.get("renames", {}).get(key, base)

    def _save_ctx(self):
        return (self.owner, self.owner_decl, self.guards, self.controls,
                self.phase, self.indent_level,
                [list(x) for x in self.pending_stack])

    def _restore_ctx(self, saved):
        (self.owner, self.owner_decl, self.guards, self.controls,
         self.phase, self.indent_level, self.pending_stack) = saved
        self.guards = list(self.guards)
        self.controls = list(self.controls)
        self.pending_stack = [list(x) for x in self.pending_stack]

    def _new_scope(self, kind: str, base: str, decl_pos: Dict[str, int],
                   name: str, suffix_pos: Optional[Dict[str, int]] = None) -> Dict[str, Any]:
        """Register an owner path compatible with the product convention.

        The first same-named declaration keeps the plain path; later ones get
        ``@line:col`` at their declaration/lambda start.
        """
        count = self.used_owner_counts.get(base, 0) + 1
        self.used_owner_counts[base] = count
        if count == 1:
            key = base
        else:
            sp = suffix_pos or decl_pos
            key = f"{base}@{sp['line']}:{sp['col']}"
        owner_decl = {
            "owner": key, "kind": kind, "name": name,
            "start_line": decl_pos["line"], "start_col": decl_pos["col"],
            "start_byte": decl_pos["byte"],
            "end_line": None, "end_col": None, "end_byte": None,
            "overload_index": count,
        }
        self.owners.append(owner_decl)
        return owner_decl

    def _begin_callable(self, kind: str, base: str, decl_pos: Dict[str, int],
                        name: str, suffix_pos: Optional[Dict[str, int]] = None,
                        phase: str = "method_body"):
        saved = self._save_ctx()
        owner_decl = self._new_scope(kind, base, decl_pos, name, suffix_pos)
        self.owner = owner_decl["owner"]
        self.owner_decl = owner_decl
        self.guards = []
        self.controls = []
        self.pending_stack = [[]]
        self.phase = phase
        return saved, owner_decl

    def _end_callable(self, saved, owner_decl, end_pos: Dict[str, int]):
        owner_decl["end_line"] = end_pos["line"]
        owner_decl["end_col"] = end_pos["col"]
        owner_decl["end_byte"] = end_pos["byte"]
        self._restore_ctx(saved)

    def _current_control_phase(self) -> Optional[str]:
        if not self.controls:
            return None
        frame = self.controls[-1]
        return f"{frame['kind']}_{frame['phase']}"

    def _frame_forbidden(self, controls: Sequence[Dict[str, Any]]) -> List[str]:
        out: List[str] = []
        for frame in controls:
            if frame["type"] == "loop":
                test = frame.get("test")
                if test:
                    out.append(test)
                if frame.get("condition_absent"):
                    out.append("true")
            else:
                sel = frame.get("selector")
                if sel:
                    out.append(sel)
                out.extend(_label_negation_candidates(sel or "", frame.get("labels") or []))
        return _unique(out)

    def _fact_context(self) -> Dict[str, Any]:
        loops = [copy.deepcopy(f) for f in self.controls if f["type"] == "loop"]
        switches = [copy.deepcopy(f) for f in self.controls if f["type"] == "switch"]
        eff_guards = [dict(g) for g in self.guards]
        for pending in self.pending_stack:
            eff_guards.extend(dict(g) for g in pending)
        return {
            "owner": self.owner,
            "owner_decl": self.owner_decl,
            "guards": eff_guards,
            "phase": self.phase,
            "control_phase": self._current_control_phase(),
            "loop_context": loops,
            "switch_context": switches,
            "_frame_forbidden": self._frame_forbidden(self.controls),
        }

    def _effective_guards(self) -> List[Dict[str, Any]]:
        out = [dict(g) for g in self.guards]
        for pending in self.pending_stack:
            out.extend(dict(g) for g in pending)
        return out

    def _patch_frame(self, frame: Dict[str, Any], **fields: Any) -> None:
        """Update facts already recorded for a loop/switch frame.

        Test expressions and switch labels are known only after their source
        text has been emitted; earlier facts (init/iterable/selector calls)
        carry deep copies of the frame, so patch them in place.
        """
        frame.update(fields)
        for key in ("branches", "calls", "writes", "controls"):
            for fact in self.facts.get(key, []):
                for ctx_key in ("loop_context", "switch_context"):
                    for item in fact.get(ctx_key) or []:
                        if (item.get("branch") == frame.get("branch")
                                and item.get("kind") == frame.get("kind")):
                            item.update(fields)

    def _finalize_fact_forbidden(self, fact: Dict[str, Any], own_test: Optional[str] = None):
        candidates = list(fact.pop("_frame_forbidden", []) or [])
        if own_test:
            candidates.append(own_test)
        guards = {canon_expr(g.get("text", "")) for g in fact.get("guards") or []}
        fact["must_not_conditions"] = [
            c for c in _unique(canon_expr(c) for c in candidates) if c not in guards
        ]

    # ------------------------------------------------------------------
    # calls, writes, controls
    # ------------------------------------------------------------------
    def call_expr(self, callee: str, args: Sequence[Any] = ()) -> str:
        """Emit a call expression and record its expected call fact."""
        start_char = self.char
        start = self.pos()
        ctx = self._fact_context()
        self.emit(callee)
        callee_name = callee.split(".")[-1].split("?.")[-1]
        arg_texts: List[str] = []
        self.emit("(")
        for idx, arg in enumerate(args):
            if idx:
                self.emit(", ")
            if callable(arg):
                arg_text = arg()
            else:
                arg_text = str(arg)
                self.emit(arg_text)
            arg_texts.append(arg_text)
        self.emit(")")
        fact = {
            "kind": "call", "line": start["line"], "col": start["col"],
            "byte": start["byte"], "owner": ctx["owner"],
            "owner_decl": ctx["owner_decl"], "callee_expr": callee,
            "callee_name": callee_name, "args": arg_texts,
            "guards": ctx["guards"], "phase": ctx["phase"],
            "control_phase": ctx["control_phase"],
            "loop_context": ctx["loop_context"],
            "switch_context": ctx["switch_context"],
            "_frame_forbidden": ctx["_frame_forbidden"],
        }
        self._finalize_fact_forbidden(fact)
        self.facts["calls"].append(fact)
        return self._expr_slice(start_char)

    def _expr_slice(self, start_char: int) -> str:
        # Joining only at call sites is fine for these small programs, but a
        # running concatenation is kept to avoid repeated joins.
        if not hasattr(self, "_joined_cache"):
            self._joined_cache = ""
            self._joined_len = 0
        whole = "".join(self.buf)
        self._joined_cache = whole
        self._joined_len = len(whole)
        return whole[start_char:]

    def write_expr(self, lhs: str, operator: str, rhs: Any = None,
                   *, postfix: bool = False) -> str:
        """Emit a write and record lhs/operator.  Supports ``lhs += rhs`` and ``lhs++``."""
        start_char = self.char
        start = self.pos()
        ctx = self._fact_context()
        self.emit(lhs)
        if postfix or operator in ("++", "--"):
            self.emit(operator)
            source = f"{lhs}{operator}"
        else:
            self.emit(f" {operator} ")
            if callable(rhs):
                rhs_text = rhs()
            else:
                rhs_text = str(rhs)
                self.emit(rhs_text)
            source = f"{lhs} {operator} {rhs_text}"
        fact = {
            "kind": "write", "line": start["line"], "col": start["col"],
            "byte": start["byte"], "owner": ctx["owner"],
            "owner_decl": ctx["owner_decl"], "lhs": lhs,
            "operator": operator, "source": source,
            "guards": ctx["guards"], "phase": ctx["phase"],
            "control_phase": ctx["control_phase"],
            "loop_context": ctx["loop_context"],
            "switch_context": ctx["switch_context"],
            "_frame_forbidden": ctx["_frame_forbidden"],
        }
        self._finalize_fact_forbidden(fact)
        self.facts["writes"].append(fact)
        return self._expr_slice(start_char)

    def stmt_call(self, callee: str, args: Sequence[Any] = ()) -> None:
        self.emit_indent()
        start = self.pos()
        expr = self.call_expr(callee, args)
        # call_expr emitted at current position; indentation was already sent.
        self.emit(";")
        self.emit_newline()

    def stmt_write(self, lhs: str, operator: str, rhs: Any = None,
                   *, postfix: bool = False) -> None:
        self.emit_indent()
        self.write_expr(lhs, operator, rhs, postfix=postfix)
        self.emit(";")
        self.emit_newline()

    def _record_control(self, kind: str, pos: Dict[str, int], target: Optional[str] = None):
        ctx = self._fact_context()
        fact = {
            "kind": kind, "line": pos["line"], "col": pos["col"],
            "byte": pos["byte"], "owner": ctx["owner"],
            "owner_decl": ctx["owner_decl"], "guards": ctx["guards"],
            "phase": ctx["phase"], "control_phase": ctx["control_phase"],
            "loop_context": ctx["loop_context"],
            "switch_context": ctx["switch_context"],
        }
        if target is not None:
            fact["target"] = target
        self.facts["controls"].append(fact)
        return fact

    def stmt_break(self) -> None:
        self.emit_indent()
        p = self.pos()
        self._record_control("break", p)
        self.emit("break;")
        self.emit_newline()

    def stmt_continue(self) -> None:
        self.emit_indent()
        p = self.pos()
        self._record_control("continue", p)
        self.emit("continue;")
        self.emit_newline()

    def stmt_return(self, expr_fn: Optional[Callable[[], str]] = None) -> None:
        self.emit_indent()
        p = self.pos()
        self._record_control("return", p)
        self.emit("return")
        if expr_fn is not None:
            self.emit(" ")
            expr_fn()
        self.emit(";")
        self.emit_newline()

    def stmt_goto_case(self, label_text: str) -> None:
        self.emit_indent()
        p = self.pos()
        self._record_control("goto_case", p, target=label_text)
        self.emit(f"goto case {label_text};")
        self.emit_newline()

    def inline_control(self, kind: str) -> None:
        """Emit ``break;``/``continue;``/``return;`` without indentation/newline."""
        p = self.pos()
        self._record_control(kind, p)
        self.emit(kind + ";")

    # ------------------------------------------------------------------
    # expressions with short-circuit guards
    # ------------------------------------------------------------------
    def and_expr(self, left_fn: Callable[[], str], right_fn: Callable[[], str]) -> str:
        start_char = self.char
        left = left_fn()
        self.emit(" && ")
        saved = [dict(g) for g in self.guards]
        self.guards.append({"text": canon_expr(left), "taken": True})
        right_fn()
        self.guards = saved
        return self._expr_slice(start_char)

    def or_expr(self, left_fn: Callable[[], str], right_fn: Callable[[], str]) -> str:
        start_char = self.char
        left = left_fn()
        self.emit(" || ")
        saved = [dict(g) for g in self.guards]
        self.guards.append({"text": canon_expr(left), "taken": False})
        right_fn()
        self.guards = saved
        return self._expr_slice(start_char)

    def group_expr(self, fn: Callable[[], str]) -> str:
        start_char = self.char
        self.emit("(")
        fn()
        self.emit(")")
        return self._expr_slice(start_char)

    def not_expr(self, fn: Callable[[], str]) -> str:
        start_char = self.char
        self.emit("!")
        fn()
        return self._expr_slice(start_char)

    def raw_expr(self, text: str) -> str:
        self.emit(text)
        return text

    # ------------------------------------------------------------------
    # branches
    # ------------------------------------------------------------------
    def _new_branch(self, kind: str, start: Dict[str, int], test: Optional[str],
                    *, phase: Optional[str] = None) -> Dict[str, Any]:
        self.branch_seq += 1
        ctx = self._fact_context()
        fact = {
            "kind": kind, "id": f"b{self.branch_seq}",
            "line": start["line"], "col": start["col"], "byte": start["byte"],
            "owner": ctx["owner"], "owner_decl": ctx["owner_decl"],
            "test": None if test is None else canon_expr(test),
            "guards": ctx["guards"],
            "phase": phase if phase is not None else ctx["phase"],
            "control_phase": ctx["control_phase"],
            "loop_context": ctx["loop_context"],
            "switch_context": ctx["switch_context"],
            "regions": {}, "labels": [], "label_groups": [],
            "flags": {}, "iteration_var": None, "iterable": None,
            "uncertain": False, "uncertain_reason": None,
            "_frame_forbidden": ctx["_frame_forbidden"],
        }
        if test is None:
            fact["test_unknown"] = True
        self.facts["branches"].append(fact)
        return fact

    def _finish_branch(self, fact: Dict[str, Any], own_test: Optional[str] = None):
        if own_test is not None:
            fact["test"] = canon_expr(own_test)
            fact.pop("test_unknown", None)
        self._finalize_fact_forbidden(fact, fact.get("test"))

    def block(self, fn: Callable[[], None]) -> None:
        self.emit("{")
        self.emit_newline()
        self.indent_up()
        self.pending_stack.append([])
        fn()
        self.pending_stack.pop()
        self.indent_down()
        self.emit_indent()
        self.emit("}")

    def if_stmt(self, cond_fn: Callable[[], str], then_fn: Callable[[], None],
                else_fn: Optional[Callable[[], None]] = None, *,
                inline: bool = False) -> None:
        if not inline:
            self.emit_indent()
        start = self.pos()
        branch = self._new_branch("if", start, None)
        self.emit("if (")
        cond_phase = self.phase
        self.phase = "if_test"
        test_start = self.pos()
        # Calls inside the test only inherit outer guards.
        cond_text = cond_fn()
        test_end = self.pos()
        branch["regions"]["condition"] = _span_dict(test_start, test_end)
        self.phase = cond_phase
        self.emit(")")
        self._finish_branch(branch, cond_text)
        saved_guards = [dict(g) for g in self.guards]
        saved_pending = self.pending_stack
        base_guards = self._effective_guards()
        self.emit(" ")
        cons_start = self.pos()
        self.guards = base_guards + [{"text": canon_expr(cond_text), "taken": True}]
        self.pending_stack = [[]]
        self.phase = "if_body"
        controls_before = len(self.facts["controls"])
        then_fn()
        then_exits = any(c.get("kind") in ("break", "continue", "return", "throw")
                         for c in self.facts["controls"][controls_before:])
        cons_end = self.pos()
        branch["regions"]["consequence"] = _span_dict(cons_start, cons_end)
        else_exits = False
        if else_fn is not None:
            self.emit(" else ")
            alt_start = self.pos()
            self.guards = base_guards + [{"text": canon_expr(cond_text), "taken": False}]
            self.pending_stack = [[]]
            self.phase = "else_body"
            before_else = len(self.facts["controls"])
            else_fn()
            else_exits = any(c.get("kind") in ("break", "continue", "return", "throw")
                             for c in self.facts["controls"][before_else:])
            alt_end = self.pos()
            branch["regions"]["alternative"] = _span_dict(alt_start, alt_end)
        self.guards = saved_guards
        self.pending_stack = saved_pending
        self.phase = cond_phase
        # An if with exactly one exiting arm implies the opposite condition
        # for the following statements in the current block sequence.
        if then_exits and not else_exits:
            self.pending_stack[-1].append({"text": canon_expr(cond_text), "taken": False})
        elif else_exits and not then_exits:
            self.pending_stack[-1].append({"text": canon_expr(cond_text), "taken": True})
        if not inline:
            self.emit_newline()

    def ternary(self, cond_fn: Callable[[], str],
                then_fn: Callable[[], str], else_fn: Callable[[], str]) -> str:
        start_char = self.char
        start = self.pos()
        branch = self._new_branch("ternary", start, None)
        outer_phase = self.phase
        self.phase = "ternary_test"
        test_start = self.pos()
        cond_text = cond_fn()
        test_end = self.pos()
        branch["regions"]["condition"] = _span_dict(test_start, test_end)
        self.phase = outer_phase
        self._finish_branch(branch, cond_text)
        saved_guards = [dict(g) for g in self.guards]
        saved_pending = self.pending_stack
        base_guards = self._effective_guards()
        self.emit(" ? ")
        self.guards = base_guards + [{"text": canon_expr(cond_text), "taken": True}]
        self.pending_stack = [[]]
        self.phase = "ternary_then"
        then_start = self.pos()
        then_fn()
        then_end = self.pos()
        branch["regions"]["consequence"] = _span_dict(then_start, then_end)
        self.guards = base_guards + [{"text": canon_expr(cond_text), "taken": False}]
        self.emit(" : ")
        self.phase = "ternary_else"
        else_start = self.pos()
        else_fn()
        else_end = self.pos()
        branch["regions"]["alternative"] = _span_dict(else_start, else_end)
        self.guards = saved_guards
        self.pending_stack = saved_pending
        self.phase = outer_phase
        return self._expr_slice(start_char)

    def while_loop(self, cond_fn: Callable[[], str], body_fn: Callable[[], None],
                   *, kind: str = "while") -> None:
        self.emit_indent()
        start = self.pos()
        branch = self._new_branch(kind, start, None)
        branch["head"] = "loop"
        outer_phase = self.phase
        outer_controls = list(self.controls)
        self.emit("while ")
        paren_pos = self.pos()
        self.emit("(")
        cond_start = paren_pos if self.lang == "javascript" else self.pos()
        self.phase = "while_condition"
        frame = {"type": "loop", "kind": kind, "branch": branch["id"],
                 "phase": "condition", "test": None, "condition_absent": False}
        self.controls = outer_controls + [frame]
        cond_text = cond_fn()
        cond_end = self.pos()
        self.emit(")")
        if self.lang == "javascript":
            cond_end = self.pos()
        branch["regions"]["condition"] = _span_dict(cond_start, cond_end)
        test_c = canon_expr(cond_text)
        frame["test"] = test_c
        frame["condition_repeated"] = True
        self._patch_frame(frame, test=test_c, condition_repeated=True)
        self._finish_branch(branch, cond_text)
        branch["flags"] = {"zero_iterations": True, "condition_repeated": True}
        self.phase = "while_body"
        self.emit(" ")
        body_start = self.pos()
        frame["phase"] = "body"
        self.controls = outer_controls + [frame]
        body_fn()
        body_end = self.pos()
        branch["regions"]["body"] = _span_dict(body_start, body_end)
        self.controls = outer_controls
        self.phase = outer_phase
        self.emit_newline()

    def do_while(self, body_fn: Callable[[], None], cond_fn: Callable[[], str]) -> None:
        self.emit_indent()
        start = self.pos()
        branch = self._new_branch("do", start, None)
        branch["head"] = "loop"
        outer_phase = self.phase
        outer_controls = list(self.controls)
        frame = {"type": "loop", "kind": "do", "branch": branch["id"],
                 "phase": "body", "test": None, "condition_absent": False}
        self.emit("do ")
        self.controls = outer_controls + [frame]
        self.phase = "do_body"
        body_start = self.pos()
        body_fn()
        body_end = self.pos()
        branch["regions"]["body"] = _span_dict(body_start, body_end)
        self.emit(" while ")
        paren_pos = self.pos()
        self.emit("(")
        cond_start = paren_pos if self.lang == "javascript" else self.pos()
        frame["phase"] = "condition"
        self.phase = "do_condition"
        self.controls = outer_controls + [frame]
        cond_text = cond_fn()
        cond_end = self.pos()
        self.emit(")")
        if self.lang == "javascript":
            cond_end = self.pos()
        branch["regions"]["condition"] = _span_dict(cond_start, cond_end)
        test_c = canon_expr(cond_text)
        frame["test"] = test_c
        self._patch_frame(frame, test=test_c)
        self._finish_branch(branch, cond_text)
        branch["flags"] = {"first_entry": "before_condition"}
        self.controls = outer_controls
        self.phase = outer_phase
        self.emit(";")
        self.emit_newline()

    def for_loop(self, init_fn: Optional[Callable[[], None]],
                 cond_fn: Optional[Callable[[], str]],
                 update_fn: Optional[Callable[[], None]],
                 body_fn: Callable[[], None],
                 *, init_includes_semicolon: bool = False) -> None:
        self.emit_indent()
        start = self.pos()
        branch = self._new_branch("for", start, None)
        branch["head"] = "loop"
        outer_phase = self.phase
        outer_controls = list(self.controls)
        frame = {"type": "loop", "kind": "for", "branch": branch["id"],
                 "phase": "init", "test": None, "condition_absent": cond_fn is None}
        self.emit("for (")
        init_semi_done = False
        if init_fn is not None:
            init_start = self.pos()
            self.controls = outer_controls + [frame]
            self.phase = "for_init"
            init_fn()
            if self.lang == "javascript" and init_includes_semicolon:
                self.emit(";")
                init_semi_done = True
            init_end = self.pos()
            branch["regions"]["init"] = _span_dict(init_start, init_end)
        if not init_semi_done:
            self.emit(";")
        self.emit(" ")
        if cond_fn is not None:
            cond_start = self.pos()
            self.controls = outer_controls + [frame]
            self.phase = "for_condition"
            frame["phase"] = "condition"
            cond_text = cond_fn()
            cond_end = self.pos()
            branch["regions"]["condition"] = _span_dict(cond_start, cond_end)
            frame["test"] = canon_expr(cond_text)
            frame["condition_repeated"] = True
            frame["condition_absent"] = False
            self._patch_frame(frame, test=canon_expr(cond_text),
                              condition_repeated=True, condition_absent=False)
            self._finish_branch(branch, cond_text)
            branch["flags"]["zero_iterations"] = True
            branch["flags"]["condition_repeated"] = True
            branch["flags"]["condition_absent"] = False
        else:
            self._finish_branch(branch, "")
            branch["flags"]["condition_absent"] = True
            branch["flags"]["condition_repeated"] = True
            frame["condition_repeated"] = True
            frame["test"] = ""
            self._patch_frame(frame, test="", condition_repeated=True,
                              condition_absent=True)
        self.emit(";")
        self.emit(" ")
        if update_fn is not None:
            update_start = self.pos()
            self.controls = outer_controls + [frame]
            self.phase = "for_update"
            frame["phase"] = "update"
            update_fn()
            update_end = self.pos()
            branch["regions"]["update"] = _span_dict(update_start, update_end)
        self.emit(") ")
        body_start = self.pos()
        self.controls = outer_controls + [frame]
        self.phase = "for_body"
        frame["phase"] = "body"
        body_fn()
        body_end = self.pos()
        branch["regions"]["body"] = _span_dict(body_start, body_end)
        self.controls = outer_controls
        self.phase = outer_phase
        self.emit_newline()

    def foreach_loop(self, target: str, iterable_fn: Callable[[], str],
                     body_fn: Callable[[], None], *,
                     target_type: Optional[str] = "var",
                     kind: str = "foreach",
                     iteration_var_names: Optional[List[str]] = None) -> None:
        self.emit_indent()
        start = self.pos()
        branch = self._new_branch(kind, start, None)
        branch["head"] = "loop"
        outer_phase = self.phase
        outer_controls = list(self.controls)
        frame = {"type": "loop", "kind": kind, "branch": branch["id"],
                 "phase": "iterable", "test": None, "condition_absent": False,
                 "iteration_var": target}
        if kind == "foreach" and self.lang != "javascript":
            self.emit("foreach (")
        else:
            self.emit("for (")
        if target_type:
            self.emit(target_type + " ")
        target_start = self.pos()
        self.emit(target)
        target_end = self.pos()
        branch["regions"]["target"] = _span_dict(target_start, target_end)
        if self.lang == "javascript":
            op = " in " if self.spec.get("_for_operator", "of") == "in" else " of "
            self.emit(op)
        else:
            self.emit(" in ")
        iter_start = self.pos()
        self.controls = outer_controls + [frame]
        self.phase = "foreach_iterable" if kind == "foreach" else "for_in_iterable"
        iter_text = iterable_fn()
        iter_end = self.pos()
        branch["regions"]["iterable"] = _span_dict(iter_start, iter_end)
        test_c = canon_expr(iter_text)
        frame["test"] = test_c
        self._patch_frame(frame, test=test_c)
        self._finish_branch(branch, iter_text)
        branch["flags"] = {"zero_iterations": True}
        branch["iteration_var"] = target
        branch["iteration_var_names"] = list(iteration_var_names or [target])
        branch["iterable"] = test_c
        self.emit(") ")
        body_start = self.pos()
        self.phase = "foreach_body" if kind == "foreach" else "for_in_body"
        frame["phase"] = "body"
        self.controls = outer_controls + [frame]
        body_fn()
        body_end = self.pos()
        branch["regions"]["body"] = _span_dict(body_start, body_end)
        self.controls = outer_controls
        self.phase = outer_phase
        self.emit_newline()

    def js_for_in_loop(self, target: str, iterable_fn: Callable[[], str],
                       body_fn: Callable[[], None], *, operator: str = "of",
                       target_kind: str = "const") -> None:
        self.spec["_for_operator"] = operator
        self.foreach_loop(target, iterable_fn, body_fn,
                          target_type=target_kind,
                          kind="for_in" if operator == "in" else "foreach")
        self.spec.pop("_for_operator", None)

    def switch_stmt(self, selector_fn: Callable[[], str],
                    sections: Sequence[Dict[str, Any]]) -> None:
        """Emit a switch.  Each section has ``labels`` [(kind,text)] and ``body``."""
        self.emit_indent()
        start = self.pos()
        branch = self._new_branch("switch", start, None)
        branch["head"] = "switch"
        outer_phase = self.phase
        outer_controls = list(self.controls)
        self.emit("switch ")
        paren_pos = self.pos()
        self.emit("(")
        sel_start = paren_pos if self.lang == "javascript" else self.pos()
        frame = {"type": "switch", "kind": "switch", "branch": branch["id"],
                 "phase": "selector", "selector": None, "labels": []}
        self.controls = outer_controls + [frame]
        self.phase = "switch_selector"
        sel_text = selector_fn()
        sel_end = self.pos()
        self.emit(")")
        if self.lang == "javascript":
            sel_end = self.pos()
        branch["regions"]["selector"] = _span_dict(sel_start, sel_end)
        test_c = canon_expr(sel_text)
        frame["selector"] = test_c
        self._finish_branch(branch, sel_text)
        self.emit(" ")
        body_start = self.pos()
        self.emit("{")
        self.emit_newline()
        self.indent_up()
        frame["phase"] = "body"
        self.phase = "switch_body"
        self.controls = outer_controls + [frame]
        labels_seen: List[Dict[str, Any]] = []
        groups: List[Dict[str, Any]] = []
        pending_labels: List[Dict[str, Any]] = []
        for section in sections:
            labels = section.get("labels") or []
            body = section.get("body")
            has_body = body is not None and bool(section.get("has_body", True))
            emitted_labels = []
            for kind, text in labels:
                self.emit_indent()
                lp = self.pos()
                if kind == "default":
                    self.emit("default:")
                    label = {"kind": "default", "text": "", "line": lp["line"], "col": lp["col"]}
                else:
                    self.emit("case ")
                    if callable(text):
                        label_text = text()
                    else:
                        label_text = str(text)
                        self.emit(label_text)
                    self.emit(":")
                    label = {"kind": "case", "text": str(label_text), "line": lp["line"], "col": lp["col"]}
                self.emit_newline()
                labels_seen.append(label)
                emitted_labels.append(label)
            if has_body and body is not None:
                self.indent_up()
                body()
                self.indent_down()
                group_labels = pending_labels + emitted_labels
                pending_labels = []
                groups.append({"labels": [dict(x) for x in group_labels],
                               "shared": len(group_labels) > 1})
            else:
                pending_labels.extend(emitted_labels)
        if pending_labels:
            groups.append({"labels": [dict(x) for x in pending_labels],
                           "shared": len(pending_labels) > 1})
        self.indent_down()
        self.emit_indent()
        self.emit("}")
        body_end = self.pos()
        branch["regions"]["body"] = _span_dict(body_start, body_end)
        self.emit_newline()
        branch["labels"] = labels_seen
        branch["label_groups"] = groups
        frame["labels"] = labels_seen
        self._patch_frame(frame, selector=test_c, labels=labels_seen)
        self.controls = outer_controls
        self.phase = outer_phase

    def inline_return(self, expr_fn: Callable[[], Any]) -> None:
        p = self.pos()
        self._record_control("return", p)
        self.emit("return ")
        if callable(expr_fn):
            expr_fn()
        else:
            self.emit(str(expr_fn))
        self.emit(";")

    def inline_write(self, lhs: str, operator: str, rhs: Any = None) -> None:
        self.write_expr(lhs, operator, rhs)
        self.emit(";")

    def cs_indexer_inline(self, index_params: str,
                          get_body: Optional[Callable[[], None]] = None,
                          set_body: Optional[Callable[[], None]] = None,
                          *, return_type: str = "int") -> None:
        self.emit_indent()
        self.emit(f"public {return_type} this[{index_params}] {{ ")
        if get_body is not None:
            start = self.pos()
            base = f"{self.type_prefix}.get_Item" if self.type_prefix else "get_Item"
            saved, owner_decl = self._begin_callable("accessor", base, start, "get_Item")
            self.emit("get { ")
            get_body()
            self.emit(" }")
            end = self.pos()
            self.emit(" ")
            self._end_callable(saved, owner_decl, end)
        if set_body is not None:
            start = self.pos()
            base = f"{self.type_prefix}.set_Item" if self.type_prefix else "set_Item"
            saved, owner_decl = self._begin_callable("accessor", base, start, "set_Item")
            self.emit("set { ")
            set_body()
            self.emit(" }")
            end = self.pos()
            self.emit(" ")
            self._end_callable(saved, owner_decl, end)
        self.emit("}")
        self.emit_newline()

    def cs_event_inline(self, event_name: str,
                        add_body: Callable[[], None],
                        remove_body: Callable[[], None],
                        *, event_type: str = "Action") -> None:
        self.emit_indent()
        self.emit(f"public event {event_type} {event_name} {{ ")
        for keyword, body in (("add", add_body), ("remove", remove_body)):
            start = self.pos()
            base = f"{self.type_prefix}.{keyword}_{event_name}"
            saved, owner_decl = self._begin_callable("accessor", base, start,
                                                    f"{keyword}_{event_name}")
            self.emit(f"{keyword} {{ ")
            body()
            self.emit(" }")
            end = self.pos()
            self.emit(" ")
            self._end_callable(saved, owner_decl, end)
        self.emit("}")
        self.emit_newline()

    # ------------------------------------------------------------------
    # declarations / wrappers
    # ------------------------------------------------------------------
    def cs_method(self, name: str, params: str,
                  body_fn: Callable[[], None], *, return_type: str = "void",
                  modifiers: str = "public") -> None:
        self.emit_indent()
        decl = self.pos()
        base = f"{self.type_prefix}.{name}" if self.type_prefix else name
        saved, owner_decl = self._begin_callable("method", base, decl, name)
        self.emit(f"{modifiers} {return_type} {name}({params}) {{")
        self.emit_newline()
        self.indent_up()
        body_fn()
        self.indent_down()
        self.emit_indent()
        self.emit("}")
        end = self.pos()
        self.emit_newline()
        self._end_callable(saved, owner_decl, end)

    def cs_constructor(self, params: str, body_fn: Callable[[], None],
                       *, modifiers: str = "public") -> None:
        cls = self.spec.get("renames", {}).get("C", BASE_NAMES["C"])
        self.emit_indent()
        decl = self.pos()
        base = f"{self.type_prefix}.{cls}" if self.type_prefix else cls
        saved, owner_decl = self._begin_callable("constructor", base, decl, cls)
        self.emit(f"{modifiers} {cls}({params}) {{")
        self.emit_newline()
        self.indent_up()
        body_fn()
        self.indent_down()
        self.emit_indent()
        self.emit("}")
        end = self.pos()
        self.emit_newline()
        self._end_callable(saved, owner_decl, end)

    def cs_local_function(self, name: str, params: str,
                          body_fn: Callable[[], None],
                          *, return_type: str = "void") -> None:
        self.emit_indent()
        decl = self.pos()
        base = f"{self.owner}.{name}" if self.owner else name
        saved, owner_decl = self._begin_callable("local_function", base, decl, name)
        self.emit(f"{return_type} {name}({params}) {{")
        self.emit_newline()
        self.indent_up()
        body_fn()
        self.indent_down()
        self.emit_indent()
        self.emit("}")
        end = self.pos()
        self.emit_newline()
        self._end_callable(saved, owner_decl, end)

    def cs_lambda_assigned(self, type_expr: str, var_name: str, params: str,
                           body_fn: Callable[[], Any], *,
                           expression_body: bool = False) -> None:
        self.emit_indent()
        self.emit(f"{type_expr} {var_name} = ")
        lam_start = self.pos()
        base = f"{self.owner}.{var_name}" if self.owner else var_name
        saved, owner_decl = self._begin_callable(
            "lambda", base, lam_start, var_name, suffix_pos=lam_start,
            phase="lambda_body")
        self.emit(f"({params}) => ")
        if expression_body:
            expr = body_fn()
            end = self.pos()
            self.emit(";")
            self.emit_newline()
        else:
            self.emit("{")
            self.emit_newline()
            self.indent_up()
            body_fn()
            self.indent_down()
            self.emit_indent()
            self.emit("}")
            end = self.pos()
            self.emit(";")
            self.emit_newline()
        self._end_callable(saved, owner_decl, end)

    def cs_inline_lambda(self, params: str, body_fn: Callable[[], Any], *,
                         expression_body: bool = False) -> str:
        start_char = self.char
        lam_start = self.pos()
        label = f"<lambda_expression@{lam_start['line']}:{lam_start['col']}>"
        base = f"{self.owner}.{label}" if self.owner else label
        saved, owner_decl = self._begin_callable(
            "lambda", base, lam_start, label, suffix_pos=lam_start,
            phase="lambda_body")
        self.emit(f"({params}) => ")
        if expression_body:
            body_fn()
            end = self.pos()
        else:
            self.emit("{")
            self.emit_newline()
            self.indent_up()
            body_fn()
            self.indent_down()
            self.emit_indent()
            self.emit("}")
            end = self.pos()
        self._end_callable(saved, owner_decl, end)
        return self._expr_slice(start_char)

    def cs_anonymous_method(self, params: str, body_fn: Callable[[], None]) -> str:
        start_char = self.char
        lam_start = self.pos()
        label = f"<anonymous_method_expression@{lam_start['line']}:{lam_start['col']}>"
        base = f"{self.owner}.{label}" if self.owner else label
        saved, owner_decl = self._begin_callable(
            "anonymous_method", base, lam_start, label, suffix_pos=lam_start,
            phase="method_body")
        self.emit(f"delegate({params}) ")
        self.emit("{")
        self.emit_newline()
        self.indent_up()
        body_fn()
        self.indent_down()
        self.emit_indent()
        self.emit("}")
        end = self.pos()
        self._end_callable(saved, owner_decl, end)
        return self._expr_slice(start_char)

    def cs_property(self, name: str, prop_type: str,
                    get_body: Optional[Callable[[], None]] = None,
                    set_body: Optional[Callable[[], None]] = None,
                    *, same_line: bool = False) -> None:
        self.emit_indent()
        decl = self.pos()
        self.emit(f"public {prop_type} {name} {{")
        if same_line:
            self.emit(" ")
        else:
            self.emit_newline()
            self.indent_up()
        if get_body is not None:
            self._cs_accessor("get", name, get_body, decl=None, same_line=same_line)
        if set_body is not None:
            self._cs_accessor("set", name, set_body, decl=None, same_line=same_line)
        if not same_line:
            self.indent_down()
            self.emit_indent()
        else:
            self.emit(" ")
        self.emit("}")
        self.emit_newline()

    def _cs_accessor(self, keyword: str, member_name: str,
                     body_fn: Callable[[], None], *, decl: Optional[Dict[str, int]],
                     same_line: bool) -> None:
        if same_line:
            self.emit(" ")
        else:
            self.emit_indent()
        start = self.pos()
        base = f"{self.type_prefix}.{keyword}_{member_name}" if self.type_prefix else f"{keyword}_{member_name}"
        saved, owner_decl = self._begin_callable("accessor", base, start, f"{keyword}_{member_name}")
        self.emit(f"{keyword} ")
        self.emit("{")
        self.emit_newline()
        self.indent_up()
        body_fn()
        self.indent_down()
        self.emit_indent()
        self.emit("}")
        end = self.pos()
        if same_line:
            pass
        else:
            self.emit_newline()
        self._end_callable(saved, owner_decl, end)

    def cs_indexer(self, index_params: str,
                   get_body: Optional[Callable[[], None]] = None,
                   set_body: Optional[Callable[[], None]] = None,
                   *, same_line: bool = False, return_type: str = "int") -> None:
        self.emit_indent()
        self.emit(f"public {return_type} this[{index_params}] {{")
        if same_line:
            self.emit(" ")
        else:
            self.emit_newline()
            self.indent_up()
        if get_body is not None:
            self._cs_accessor("get", "Item", get_body, decl=None, same_line=same_line)
        if set_body is not None:
            self._cs_accessor("set", "Item", set_body, decl=None, same_line=same_line)
        if not same_line:
            self.indent_down()
            self.emit_indent()
        else:
            self.emit(" ")
        self.emit("}")
        self.emit_newline()

    def cs_event_accessors(self, event_name: str,
                           add_body: Callable[[], None],
                           remove_body: Callable[[], None],
                           *, same_line: bool = False,
                           event_type: str = "Action") -> None:
        self.emit_indent()
        self.emit(f"public event {event_type} {event_name} {{")
        if same_line:
            self.emit(" ")
        else:
            self.emit_newline()
            self.indent_up()
        for keyword, body in (("add", add_body), ("remove", remove_body)):
            if same_line:
                self.emit(" ")
            else:
                self.emit_indent()
            start = self.pos()
            base = f"{self.type_prefix}.{keyword}_{event_name}"
            saved, owner_decl = self._begin_callable("accessor", base, start,
                                                    f"{keyword}_{event_name}")
            self.emit(f"{keyword} ")
            self.emit("{")
            self.emit_newline()
            self.indent_up()
            body()
            self.indent_down()
            self.emit_indent()
            self.emit("}")
            end = self.pos()
            if not same_line:
                self.emit_newline()
            self._end_callable(saved, owner_decl, end)
        if not same_line:
            self.indent_down()
            self.emit_indent()
        else:
            self.emit(" ")
        self.emit("}")
        self.emit_newline()

    def cs_arrow_property(self, name: str, prop_type: str,
                          expr_fn: Callable[[], str]) -> None:
        self.emit_indent()
        decl = self.pos()
        base = f"{self.type_prefix}.get_{name}"
        saved, owner_decl = self._begin_callable("property_getter", base, decl,
                                                f"get_{name}", phase="expression_body")
        self.emit(f"public {prop_type} {name} => ")
        expr_fn()
        end = self.pos()
        self.emit(";")
        self.emit_newline()
        self._end_callable(saved, owner_decl, end)

    def cs_arrow_method(self, name: str, params: str, return_type: str,
                        expr_fn: Callable[[], str]) -> None:
        self.emit_indent()
        decl = self.pos()
        base = f"{self.type_prefix}.{name}" if self.type_prefix else name
        saved, owner_decl = self._begin_callable("method", base, decl, name,
                                                phase="expression_body")
        self.emit(f"public {return_type} {name}({params}) => ")
        expr_fn()
        end = self.pos()
        self.emit(";")
        self.emit_newline()
        self._end_callable(saved, owner_decl, end)

    # JS declarations
    def js_function(self, name: str, params: str,
                    body_fn: Callable[[], None]) -> None:
        self.emit_indent()
        decl = self.pos()
        base = name if self.owner in ("<module>", "", None) else f"{self.owner}.{name}"
        saved, owner_decl = self._begin_callable("function", base, decl, name,
                                                phase="function_body")
        self.emit(f"function {name}({params}) {{")
        self.emit_newline()
        self.indent_up()
        body_fn()
        self.indent_down()
        self.emit_indent()
        self.emit("}")
        end = self.pos()
        self.emit_newline()
        self._end_callable(saved, owner_decl, end)

    def js_arrow_assigned(self, var_name: str, params: str,
                          body_fn: Callable[[], Any], *,
                          expression_body: bool = False) -> None:
        self.emit_indent()
        self.emit(f"const {var_name} = ")
        lam_start = self.pos()
        base = f"{self.owner}.{var_name}" if self.owner else var_name
        saved, owner_decl = self._begin_callable(
            "lambda", base, lam_start, var_name, suffix_pos=lam_start,
            phase="lambda_body")
        self.emit(f"({params}) => ")
        if expression_body:
            body_fn()
            end = self.pos()
            self.emit(";")
            self.emit_newline()
        else:
            self.emit("{")
            self.emit_newline()
            self.indent_up()
            body_fn()
            self.indent_down()
            self.emit_indent()
            self.emit("}")
            end = self.pos()
            self.emit(";")
            self.emit_newline()
        self._end_callable(saved, owner_decl, end)

    def js_function_expr_assigned(self, var_name: str, params: str,
                                  body_fn: Callable[[], None]) -> None:
        self.emit_indent()
        self.emit(f"const {var_name} = ")
        lam_start = self.pos()
        base = f"{self.owner}.{var_name}" if self.owner else var_name
        saved, owner_decl = self._begin_callable(
            "lambda", base, lam_start, var_name, suffix_pos=lam_start,
            phase="lambda_body")
        self.emit(f"function({params}) ")
        self.emit("{")
        self.emit_newline()
        self.indent_up()
        body_fn()
        self.indent_down()
        self.emit_indent()
        self.emit("}")
        end = self.pos()
        self.emit(";")
        self.emit_newline()
        self._end_callable(saved, owner_decl, end)

    def js_callback(self, kind: str, params: str,
                    body_fn: Callable[[], Any], *,
                    expression_body: bool = False) -> str:
        start_char = self.char
        lam_start = self.pos()
        label = f"<{kind}@{lam_start['line']}:{lam_start['col']}>"
        base = f"{self.owner}.{label}" if self.owner else label
        saved, owner_decl = self._begin_callable(
            "callback", base, lam_start, label, suffix_pos=lam_start,
            phase="lambda_body")
        if kind == "function_expression":
            self.emit(f"function({params}) ")
            self.emit("{")
            self.emit_newline()
            self.indent_up()
            body_fn()
            self.indent_down()
            self.emit_indent()
            self.emit("}")
            end = self.pos()
        else:
            self.emit(f"({params}) => ")
            if expression_body:
                body_fn()
                end = self.pos()
            else:
                self.emit("{")
                self.emit_newline()
                self.indent_up()
                body_fn()
                self.indent_down()
                self.emit_indent()
                self.emit("}")
                end = self.pos()
        self._end_callable(saved, owner_decl, end)
        return self._expr_slice(start_char)

    def bad(self, text: str) -> None:
        """Emit a locally malformed statement and mark an allow_partial span."""
        self.allow_partial = True
        self.emit_indent()
        start = self.pos()
        self.emit(text)
        end = self.pos()
        self.emit_newline()
        self.uncertain_spans.append({
            "start_line": start["line"], "start_col": start["col"],
            "start_byte": start["byte"], "end_line": end["line"],
            "end_col": end["col"], "end_byte": end["byte"],
            "reason": "injected_bad_syntax",
        })

    # ------------------------------------------------------------------
    # unit scaffolding
    # ------------------------------------------------------------------
    def begin_cs_unit(self) -> None:
        self.emit_comments(self.spec.get("comments", ()))
        self.blank_lines(self.spec.get("leading_blank_lines", 0))
        self.line("using System;")
        self.emit_comments(self.spec.get("post_using_comments", ()))
        self.blank_lines(self.spec.get("after_using_blank_lines", 0))
        ns = self.n("Ns")
        cls = self.n("C")
        self.line(f"namespace {ns} {{")
        self.indent_up()
        self.line(f"public class {cls} {{")
        self.indent_up()
        self.type_prefix = f"{ns}.{cls}"
        self.type_stack = [self.type_prefix]
        self.class_name = cls
        self.blank_lines(self.spec.get("class_blank_lines", 0))
        self.emit_comments(self.spec.get("class_comments", ()))

    def end_cs_unit(self) -> None:
        self.indent_down()
        self.line("}")
        self.indent_down()
        self.line("}")

    def finish(self) -> Dict[str, Any]:
        def clean_fact(fact: Dict[str, Any]) -> Dict[str, Any]:
            out = copy.deepcopy(fact)
            out.pop("_frame_forbidden", None)
            if "owner_decl" in out and isinstance(out["owner_decl"], dict):
                out["owner_span"] = copy.deepcopy(out["owner_decl"])
                out["owner_label"] = out.get("owner")
                out["owner_range"] = _owner_range(out["owner_decl"])
                out.pop("owner_decl", None)
            out["outer_conditions"] = [dict(g) for g in out.get("guards") or []]
            return out

        def keep(f: Dict[str, Any]) -> bool:
            return self.query_owner is None or f.get("owner") == self.query_owner

        branches = [clean_fact(f) for f in self.facts["branches"] if keep(f)]
        calls = [clean_fact(f) for f in self.facts["calls"] if keep(f)]
        writes = [clean_fact(f) for f in self.facts["writes"] if keep(f)]
        controls = [clean_fact(f) for f in self.facts["controls"] if keep(f)]
        for seq in (branches, calls, writes, controls):
            for fact in seq:
                frames = list(fact.get("loop_context") or []) + list(fact.get("switch_context") or [])
                own_test = fact.get("test") if fact.get("kind") in (
                    "if", "ternary", "for", "foreach", "while", "switch", "do", "for_in") and "test" in fact else None
                candidates = self._frame_forbidden(frames)
                if own_test:
                    candidates.append(own_test)
                guards = {canon_expr(g.get("text", "")) for g in fact.get("guards") or []}
                fact["must_not_conditions"] = [
                    c for c in _unique(canon_expr(c) for c in candidates) if c not in guards]
            seq.sort(key=lambda f: (f["byte"], f["kind"], f["col"]))
        return {
            "language": self.lang,
            "path": self.spec["path"],
            "branches": branches,
            "calls": calls,
            "writes": writes,
            "controls": controls,
            "owners": copy.deepcopy(self.owners),
            "uncertain_spans": copy.deepcopy(self.uncertain_spans),
            "partial": bool(self.allow_partial or self.spec.get("allow_partial")),
            "forbidden_conditions": [
                {"kind": f["kind"], "line": f["line"], "col": f["col"],
                 "owner": f["owner"], "conditions": list(f.get("must_not_conditions") or [])}
                for f in branches + calls + writes if f.get("must_not_conditions")
            ],
        }

    def rendered(self) -> str:
        return "".join(self.buf)


def _span_dict(start: Dict[str, int], end: Dict[str, int]) -> List[int]:
    """Product-compatible region reference.

    ``[start_line, start_col, end_line, end_col, start_offset, end_offset]``
    with 1-based line/UTF-8-byte columns and 0-based byte offsets.
    """
    return [start["line"], start["col"], end["line"], end["col"],
            start["byte"], end["byte"]]


def _owner_range(owner_decl: Optional[Dict[str, Any]]) -> Optional[List[int]]:
    if not owner_decl or owner_decl.get("start_byte") is None:
        return None
    return [owner_decl.get("start_byte"), owner_decl.get("end_byte")]


# Placeholder hooks populated below (generator/templates follow in this file).

# ---------------------------------------------------------------------------
# shared wrappers and variant helpers
# ---------------------------------------------------------------------------

BASE_NAMES.update({"JRun": "run", "JHelper": "helper"})

PRESERVE_RENAME_POOLS = (
    {"Run": "Execute", "C": "Box", "Ns": "Lab", "Save": "Persist",
     "x": "item", "xs": "values"},
    {"Run": "Handle", "C": "Shell", "Ns": "Suite", "Work": "Process",
     "JRun": "handle", "Save": "Keep"},
    {"Run": "Drive", "C": "Vessel", "Ns": "Area", "Test": "Probe",
     "Stop": "Halt", "Skip": "Bypass"},
    {"Run": "Perform", "C": "Frame", "Ns": "Zone", "Init": "Begin",
     "Check": "Verify", "Step": "Advance"},
    {"Run": "Apply", "C": "Node", "Ns": "Space", "Flag": "Mark",
     "Save": "WriteDown", "Pair": "Join"},
)


def _emit_cs_comments_inside(b: ProgramBuilder) -> None:
    comments = b.spec.get("body_comments") or ()
    if comments:
        b.emit_comments(comments)
    b.blank_lines(b.spec.get("body_leading_blank_lines", 0))


def cs_wrap(spec: Dict[str, Any], body_fn: Callable[[ProgramBuilder], None], *,
            params: str = "int[] xs, int n", extra_members: Optional[Callable[[ProgramBuilder], None]] = None,
            return_type: str = "void") -> ProgramBuilder:
    b = ProgramBuilder(spec, "csharp")
    b.begin_cs_unit()
    b.line(f"int seedPad = {int(spec.get('seed', 0)) % 1000};")
    if extra_members is not None:
        extra_members(b)
    method_name = b.n("Run")

    def wrapped() -> None:
        b.query_owner = b.owner
        _emit_cs_comments_inside(b)
        body_fn(b)

    b.cs_method(method_name, params, wrapped, return_type=return_type)
    b.end_cs_unit()
    return b


def js_wrap(spec: Dict[str, Any], body_fn: Callable[[ProgramBuilder], None], *,
            params: str = "xs, n", extra_functions: Optional[Callable[[ProgramBuilder], None]] = None) -> ProgramBuilder:
    b = ProgramBuilder(spec, "javascript")
    b.emit_comments(b.spec.get("comments", ()))
    b.blank_lines(b.spec.get("leading_blank_lines", 0))
    b.line(f"const seedPad = {int(spec.get('seed', 0)) % 1000};")
    if extra_functions is not None:
        extra_functions(b)
    fn_name = b.n("JRun")

    def wrapped() -> None:
        b.query_owner = b.owner
        _emit_cs_comments_inside(b)
        body_fn(b)

    b.js_function(fn_name, params, wrapped)
    return b


def _base_spec(seed: int, group: str, index: int, template: str,
               language: str, *, shape: str = "") -> Dict[str, Any]:
    ext = "js" if language == "javascript" else "cs"
    return {
        "seed": int(seed), "group": group, "index": index,
        "template": template, "shape": shape, "language": language,
        "path": f"a/{group}/{group}_{index + 1:02d}.{ext}",
        "renames": {}, "comments": [], "leading_blank_lines": 0,
        "body_comments": [], "crlf": False, "allow_partial": False,
        "logic": None, "variant_role": "base", "variant_of": None,
        "logic_change": None,
    }


def _seed_lit(spec: Dict[str, Any], base: int) -> int:
    digest = hashlib.sha256(f"{spec.get('seed')}:{spec.get('template')}:{spec.get('index')}".encode()).digest()
    return base + digest[0] % 5


# ---------------------------------------------------------------------------
# C# foreach templates (16 base programs)
# ---------------------------------------------------------------------------

def _tpl_cs_foreach(spec: Dict[str, Any]) -> ProgramBuilder:
    shape = spec["shape"]
    logic = spec.get("logic")
    x = None  # set inside body closure
    xs_name = "xs"

    def body(b: ProgramBuilder) -> None:
        x = b.n("x")
        xs = b.n("xs")
        ys = b.n("ys")
        Save, Work, Note = b.n("Save"), b.n("Work"), b.n("Note")
        Stop, Skip, Pair = b.n("Stop"), b.n("Skip"), b.n("Pair")
        Empty, GetItems, Numbers = b.n("Empty"), b.n("GetItems"), b.n("Numbers")
        Sum, Ready, Flag, Next = b.n("Sum"), b.n("Ready"), b.n("Flag"), b.n("Next")
        if shape == "basic_block":
            args = [x, str(_seed_lit(spec, 1))] if logic == "arg_change" else [x]
            def loop_body():
                b.block(lambda: b.stmt_call(Work, args))
            b.foreach_loop(x, lambda: b.raw_expr(xs), loop_body)
        elif shape == "empty_body":
            b.foreach_loop(x, lambda: b.raw_expr(xs), lambda: b.block(lambda: None))
        elif shape == "zero_iterations":
            b.foreach_loop(x, lambda: b.call_expr(Empty, []),
                           lambda: b.block(lambda: b.stmt_call(Save, [x])))
        elif shape == "nested_foreach":
            def inner():
                y = b.n("y")
                b.foreach_loop(y, lambda: b.raw_expr(ys),
                               lambda: b.block(lambda: b.stmt_call(Pair, [x, y])))
            b.foreach_loop(x, lambda: b.raw_expr(xs), lambda: b.block(inner))
        elif shape == "iterable_call":
            if logic == "move_to_test":
                def iterable():
                    return b.call_expr(Save, [lambda: b.call_expr(GetItems, [])])
                b.foreach_loop(x, iterable, lambda: b.block(lambda: None))
            else:
                b.foreach_loop(x, lambda: b.call_expr(GetItems, []),
                               lambda: b.block(lambda: b.stmt_call(Save, [x])))
        elif shape == "same_line_two":
            def body_fn():
                b.emit_indent()
                b.call_expr(Save, [x])
                b.emit("; ")
                b.call_expr(Note, [x])
                b.emit(";")
                b.emit_newline()
            b.foreach_loop(x, lambda: b.raw_expr(xs), lambda: b.block(body_fn))
        elif shape == "break":
            def loop_body():
                def then_fn():
                    b.block(lambda: b.stmt_break())
                def cond():
                    if logic == "negate":
                        return b.not_expr(lambda: b.call_expr(Stop, [x]))
                    return b.call_expr(Stop, [x])
                b.if_stmt(cond, then_fn)
                b.stmt_call(Save, [x])
            b.foreach_loop(x, lambda: b.raw_expr(xs), lambda: b.block(loop_body))
        elif shape == "continue":
            def loop_body():
                b.if_stmt(lambda: b.call_expr(Skip, [x]),
                          lambda: b.block(lambda: b.stmt_continue()))
                b.stmt_call(Save, [x])
            b.foreach_loop(x, lambda: b.raw_expr(xs), lambda: b.block(loop_body))
        elif shape == "return":
            def loop_body():
                b.if_stmt(lambda: b.call_expr(Stop, [x]),
                          lambda: b.block(lambda: b.stmt_return()))
                b.stmt_call(Save, [x])
            b.foreach_loop(x, lambda: b.raw_expr(xs), lambda: b.block(loop_body))
        elif shape == "deconstruct":
            a, bb = b.n("a"), b.n("b")
            b.foreach_loop(f"({a}, {bb})", lambda: b.call_expr(b.n("Pairs"), []),
                           lambda: b.block(lambda: b.stmt_call(Pair, [a, bb])),
                           target_type="var", iteration_var_names=[a, bb])
        elif shape == "typed":
            vals = b.n("Numbers")
            b.foreach_loop(x, lambda: b.call_expr(Numbers, []),
                           lambda: b.block(lambda: b.stmt_call(Sum, [x])),
                           target_type="int")
        elif shape == "expr_body":
            def loop_body():
                b.call_expr(Work, [x])
                b.emit(";")
            b.foreach_loop(x, lambda: b.raw_expr(xs), loop_body)
        elif shape == "if_else":
            def cond():
                if logic == "negate":
                    return b.not_expr(lambda: b.call_expr(Flag, [x]))
                return b.call_expr(Flag, [x])
            def then_body():
                if logic == "swap_arms":
                    b.stmt_call(Skip, [x])
                else:
                    b.stmt_call(Save, [x])
            def else_body():
                if logic == "swap_arms":
                    b.stmt_call(Save, [x])
                else:
                    b.stmt_call(Skip, [x])
            def loop_body():
                b.if_stmt(cond, lambda: b.block(then_body), lambda: b.block(else_body))
            b.foreach_loop(x, lambda: b.raw_expr(xs), lambda: b.block(loop_body))
        elif shape == "write_body":
            op = "+=" if logic == "operator_change" else "="
            def loop_body():
                b.emit_indent()
                b.write_expr(f"{b.n('state')}.{b.n('value')}", op,
                             lambda: b.call_expr(Next, [x]))
                b.emit(";")
                b.emit_newline()
            b.foreach_loop(x, lambda: b.raw_expr(xs), lambda: b.block(loop_body))
        elif shape == "bad_syntax":
            b.foreach_loop(x, lambda: b.raw_expr(xs),
                           lambda: b.block(lambda: b.stmt_call(Save, [x])))
            b.bad("int broken = ;")
        elif shape == "nested_if_while":
            def loop_body():
                def while_body():
                    b.block(lambda: b.stmt_call(Save, [x]))
                b.while_loop(lambda: b.call_expr(Ready, [x]), while_body)
            b.foreach_loop(x, lambda: b.raw_expr(xs), lambda: b.block(loop_body))
        else:
            raise ValueError(f"unknown cs_foreach shape {shape}")

    return cs_wrap(spec, body)


CS_FOREACH_SHAPES = [
    "basic_block", "empty_body", "zero_iterations", "nested_foreach",
    "iterable_call", "same_line_two", "break", "continue", "return",
    "deconstruct", "typed", "expr_body", "if_else", "write_body",
    "bad_syntax", "nested_if_while",
]

# ---------------------------------------------------------------------------
# C# for templates (16 base programs)
# ---------------------------------------------------------------------------

def _tpl_cs_for(spec: Dict[str, Any]) -> ProgramBuilder:
    shape = spec["shape"]
    logic = spec.get("logic")

    def body(b: ProgramBuilder) -> None:
        Save, Work, Note = b.n("Save"), b.n("Work"), b.n("Note")
        Init, Check, Step = b.n("Init"), b.n("Check"), b.n("Step")
        Stop, Skip, Pair = b.n("Stop"), b.n("Skip"), b.n("Pair")
        i, j, n = b.n("i"), b.n("j"), b.n("n")
        state_count = f"{b.n('state')}.{b.n('count')}"
        if shape == "minimal":
            def init():
                b.call_expr(Init, [])
            def update():
                b.call_expr(Step, [])
            def loop_body():
                b.if_stmt(lambda: b.call_expr(Stop, []),
                          lambda: b.block(lambda: b.stmt_break()))
                if logic != "move_to_test":
                    b.stmt_call(Save, [])
            if logic == "move_to_test":
                cond = lambda: b.call_expr(Save, [lambda: b.call_expr(Check, [])])
            else:
                cond = lambda: b.call_expr(Check, [])
            b.for_loop(init, cond, update, lambda: b.block(loop_body))
        elif shape == "classic":
            op = "<=" if logic == "cond_op" else "<"
            def init():
                b.emit(f"int {i} = 0")
            cond = lambda: b.raw_expr(f"{i} {op} {n}")
            def update():
                b.emit(f"{i}++")
            b.for_loop(init, cond, update,
                       lambda: b.block(lambda: b.stmt_call(Save, [i])))
        elif shape == "empty_body":
            def init():
                b.emit(f"int {i} = 0")
            cond = lambda: b.raw_expr(f"{i} < {n}")
            def update():
                b.emit(f"{i}++")
            b.for_loop(init, cond, update, lambda: b.block(lambda: None))
        elif shape == "zero_iterations":
            def init():
                b.emit(f"int {i} = 0")
            cond = lambda: b.raw_expr(f"{i} < 0")
            def update():
                b.emit(f"{i}++")
            b.for_loop(init, cond, update,
                       lambda: b.block(lambda: b.stmt_call(Save, [i])))
        elif shape == "empty_condition":
            def loop_body():
                b.call_expr(Work, [])
                b.emit(";")
            b.for_loop(None, None, None, loop_body)
        elif shape == "init_update_only":
            def init():
                b.call_expr(Init, [])
            def update():
                b.call_expr(Step, [])
            b.for_loop(init, None, update,
                       lambda: b.block(lambda: b.stmt_call(Save, [])))
        elif shape == "nested":
            def outer_init():
                b.emit(f"int {i} = 0")
            def outer_cond():
                return b.raw_expr(f"{i} < {n}")
            def outer_update():
                b.emit(f"{i}++")
            def outer_body():
                def inner_init():
                    b.emit(f"int {j} = 0")
                def inner_cond():
                    return b.raw_expr(f"{j} < {n}")
                def inner_update():
                    b.emit(f"{j}++")
                b.for_loop(inner_init, inner_cond, inner_update,
                           lambda: b.block(lambda: b.stmt_call(Pair, [i, j])))
            b.for_loop(outer_init, outer_cond, outer_update,
                       lambda: b.block(outer_body))
        elif shape == "header_calls":
            # A call with arguments in a C# for-initializer is ambiguous with a
            # variable declaration in tree-sitter; use a zero-argument call.
            b.for_loop(lambda: b.call_expr(Init, []),
                       lambda: b.call_expr(Check, [n]),
                       lambda: b.call_expr(Step, [n]),
                       lambda: b.block(lambda: b.stmt_call(Save, [n])))
        elif shape == "same_line_two":
            def init():
                b.emit(f"int {i} = 0")
            cond = lambda: b.raw_expr(f"{i} < {n}")
            def update():
                b.emit(f"{i}++")
            def loop_body():
                b.emit_indent()
                b.call_expr(Save, [i])
                b.emit("; ")
                b.call_expr(Note, [i])
                b.emit(";")
                b.emit_newline()
            b.for_loop(init, cond, update, lambda: b.block(loop_body))
        elif shape == "break":
            def init():
                b.emit(f"int {i} = 0")
            cond = lambda: b.raw_expr(f"{i} < {n}")
            def update():
                b.emit(f"{i}++")
            def loop_body():
                b.if_stmt(lambda: b.call_expr(Stop, [i]),
                          lambda: b.block(lambda: b.stmt_break()))
                b.stmt_call(Save, [i])
            b.for_loop(init, cond, update, lambda: b.block(loop_body))
        elif shape == "continue":
            def init():
                b.emit(f"int {i} = 0")
            cond = lambda: b.raw_expr(f"{i} < {n}")
            def update():
                b.emit(f"{i}++")
            def loop_body():
                b.if_stmt(lambda: b.call_expr(Skip, [i]),
                          lambda: b.block(lambda: b.stmt_continue()))
                b.stmt_call(Save, [i])
            b.for_loop(init, cond, update, lambda: b.block(loop_body))
        elif shape == "return":
            def init():
                b.emit(f"int {i} = 0")
            cond = lambda: b.raw_expr(f"{i} < {n}")
            def update():
                b.emit(f"{i}++")
            def loop_body():
                b.if_stmt(lambda: b.call_expr(Stop, [i]),
                          lambda: b.block(lambda: b.stmt_return()))
                b.stmt_call(Save, [i])
            b.for_loop(init, cond, update, lambda: b.block(loop_body))
        elif shape == "write_update":
            op = "=" if logic == "operator_change" else "+="
            def init():
                b.emit(f"int {i} = 0")
            cond = lambda: b.raw_expr(f"{i} < {n}")
            def update():
                b.emit(f"{i}++")
            def loop_body():
                b.emit_indent()
                b.write_expr(state_count, op,
                             lambda: b.call_expr(Step, [i]))
                b.emit(";")
                b.emit_newline()
            b.for_loop(init, cond, update, lambda: b.block(loop_body))
        elif shape == "if_else":
            def init():
                b.emit(f"int {i} = 0")
            cond = lambda: b.raw_expr(f"{i} < {n}")
            def update():
                b.emit(f"{i}++")
            def loop_body():
                def c():
                    if logic == "negate":
                        return b.not_expr(lambda: b.call_expr(Stop, [i]))
                    return b.call_expr(Stop, [i])
                def then_body():
                    if logic == "swap_arms":
                        b.stmt_call(Skip, [i])
                    else:
                        b.stmt_call(Save, [i])
                def else_body():
                    if logic == "swap_arms":
                        b.stmt_call(Save, [i])
                    else:
                        b.stmt_call(Skip, [i])
                b.if_stmt(c, lambda: b.block(then_body), lambda: b.block(else_body))
            b.for_loop(init, cond, update, lambda: b.block(loop_body))
        elif shape == "bad_syntax":
            def init():
                b.emit(f"int {i} = 0")
            cond = lambda: b.raw_expr(f"{i} < {n}")
            def update():
                b.emit(f"{i}++")
            b.for_loop(init, cond, update,
                       lambda: b.block(lambda: b.stmt_call(Save, [i])))
            b.bad("int broken = ;")
        elif shape == "expr_body":
            def loop_body():
                b.call_expr(Work, [])
                b.emit(";")
            b.for_loop(lambda: b.call_expr(Init, []),
                       lambda: b.call_expr(Check, []),
                       lambda: b.call_expr(Step, []),
                       loop_body)
        else:
            raise ValueError(f"unknown cs_for shape {shape}")

    return cs_wrap(spec, body)


CS_FOR_SHAPES = [
    "minimal", "classic", "empty_body", "zero_iterations",
    "empty_condition", "init_update_only", "nested", "header_calls",
    "same_line_two", "break", "continue", "return", "write_update",
    "if_else", "bad_syntax", "expr_body",
]


# ---------------------------------------------------------------------------
# C# while templates (16 base programs)
# ---------------------------------------------------------------------------

def _tpl_cs_while(spec: Dict[str, Any]) -> ProgramBuilder:
    shape = spec["shape"]
    logic = spec.get("logic")

    def body(b: ProgramBuilder) -> None:
        Test, B, Work, Save, Note = (b.n("Test"), b.n("B"), b.n("Work"),
                                     b.n("Save"), b.n("Note"))
        Stop, Skip, Next, Ready = (b.n("Stop"), b.n("Skip"), b.n("Next"),
                                   b.n("Ready"))
        Inner, Outer, Main = b.n("Inner"), b.n("Outer"), b.n("Main")
        Check, Step = b.n("Check"), b.n("Step")
        First, Second = b.n("First"), b.n("Second")
        xs = b.n("xs")
        if shape == "expr_body":
            if logic == "move_to_test":
                cond = lambda: b.and_expr(lambda: b.call_expr(Test, []),
                                          lambda: b.call_expr(B, []))
                loop_body = lambda: b.block(lambda: None)
            else:
                cond = lambda: b.call_expr(Test, [])
                def loop_body_expr():
                    b.call_expr(B, [])
                    b.emit(";")
                loop_body = loop_body_expr
            b.while_loop(cond, loop_body)
        elif shape == "block":
            b.while_loop(lambda: b.call_expr(Test, []),
                         lambda: b.block(lambda: b.stmt_call(B, [])))
        elif shape == "empty_body":
            b.while_loop(lambda: b.call_expr(Test, []),
                         lambda: b.block(lambda: None))
        elif shape == "zero_iterations":
            b.while_loop(lambda: b.raw_expr("false"),
                         lambda: b.block(lambda: b.stmt_call(Save, [])))
        elif shape == "nested":
            def inner_body():
                b.block(lambda: b.stmt_call(Work, []))
            def outer_body():
                b.while_loop(lambda: b.call_expr(Inner, []), inner_body)
            b.while_loop(lambda: b.call_expr(Outer, []),
                         lambda: b.block(outer_body))
        elif shape == "same_line_two":
            def loop_body():
                b.emit_indent()
                b.call_expr(Save, [])
                b.emit("; ")
                b.call_expr(Note, [])
                b.emit(";")
                b.emit_newline()
            b.while_loop(lambda: b.call_expr(Test, []), lambda: b.block(loop_body))
        elif shape == "test_args":
            if logic == "arg_change":
                test_arg = b.n("n")
                body_arg = b.n("n")
            else:
                test_arg = xs
                body_arg = xs
            b.while_loop(lambda: b.call_expr(Ready, [test_arg]),
                         lambda: b.block(lambda: b.stmt_call(Work, [body_arg])))
        elif shape == "break":
            def loop_body():
                b.if_stmt(lambda: b.call_expr(Stop, []),
                          lambda: b.block(lambda: b.stmt_break()))
                b.stmt_call(Save, [])
            b.while_loop(lambda: b.call_expr(Test, []), lambda: b.block(loop_body))
        elif shape == "continue":
            def loop_body():
                b.if_stmt(lambda: b.call_expr(Skip, []),
                          lambda: b.block(lambda: b.stmt_continue()))
                b.stmt_call(Save, [])
            b.while_loop(lambda: b.call_expr(Test, []), lambda: b.block(loop_body))
        elif shape == "return":
            def loop_body():
                b.if_stmt(lambda: b.call_expr(Stop, []),
                          lambda: b.block(lambda: b.stmt_return()))
                b.stmt_call(Save, [])
            b.while_loop(lambda: b.call_expr(Test, []), lambda: b.block(loop_body))
        elif shape == "short_circuit":
            flag = b.n("flag")
            def cond():
                return b.and_expr(lambda: b.raw_expr(flag),
                                  lambda: b.call_expr(Check, []))
            b.while_loop(cond, lambda: b.block(lambda: b.stmt_call(Save, [])))
        elif shape == "update_body":
            def loop_body():
                b.stmt_call(Save, [])
                b.stmt_call(Step, [])
            b.while_loop(lambda: b.call_expr(Next, []), lambda: b.block(loop_body))
        elif shape == "write_body":
            op = "=" if logic == "operator_change" else "="
            if logic == "operator_change":
                op = "+="
            def loop_body():
                b.emit_indent()
                b.write_expr(f"{b.n('state')}.{b.n('value')}", op,
                             lambda: b.call_expr(Next, []))
                b.emit(";")
                b.emit_newline()
            b.while_loop(lambda: b.call_expr(Test, []), lambda: b.block(loop_body))
        elif shape == "if_else":
            def cond():
                if logic == "negate":
                    return b.not_expr(lambda: b.call_expr(Test, []))
                return b.call_expr(Test, [])
            def then_body():
                if logic == "swap_arms":
                    b.stmt_call(Skip, [])
                else:
                    b.stmt_call(Save, [])
            def else_body():
                if logic == "swap_arms":
                    b.stmt_call(Save, [])
                else:
                    b.stmt_call(Skip, [])
            def loop_body():
                b.if_stmt(lambda: b.call_expr(b.n("Flag"), []),
                          lambda: b.block(then_body), lambda: b.block(else_body))
            b.while_loop(cond, lambda: b.block(loop_body))
        elif shape == "bad_syntax":
            b.while_loop(lambda: b.call_expr(Test, []),
                         lambda: b.block(lambda: b.stmt_call(Save, [])))
            b.bad("int broken = ;")
        elif shape == "or_condition":
            def cond():
                return b.or_expr(lambda: b.call_expr(First, []),
                                 lambda: b.call_expr(Second, []))
            b.while_loop(cond, lambda: b.block(lambda: b.stmt_call(Save, [])))
        else:
            raise ValueError(f"unknown cs_while shape {shape}")

    return cs_wrap(spec, body)


CS_WHILE_SHAPES = [
    "expr_body", "block", "empty_body", "zero_iterations",
    "nested", "same_line_two", "test_args", "break", "continue",
    "return", "short_circuit", "update_body", "write_body", "if_else",
    "bad_syntax", "or_condition",
]

# ---------------------------------------------------------------------------
# C# switch templates (16 base programs)
# ---------------------------------------------------------------------------

def _tpl_cs_switch(spec: Dict[str, Any]) -> ProgramBuilder:
    shape = spec["shape"]
    logic = spec.get("logic")

    def body(b: ProgramBuilder) -> None:
        Pick, Save, Work, Skip, Note = (b.n("Pick"), b.n("Save"), b.n("Work"),
                                        b.n("Skip"), b.n("Note"))
        First, Second, Next, Choose, Skip2 = (b.n("First"), b.n("Second"),
                                              b.n("Next"), b.n("Choose"), b.n("Skip"))
        Flag = b.n("Flag")
        n = b.n("n")
        if shape == "shared_minimal":
            if logic == "move_to_test":
                def selector():
                    return b.call_expr(Save, [lambda: b.call_expr(Pick, [])])
                sections = [
                    {"labels": [("case", "1"), ("case", "2")],
                     "body": lambda: b.stmt_break()},
                    {"labels": [("default", "")],
                     "body": lambda: b.stmt_call(Skip, []) + b.stmt_break() if False else _seq(b, lambda: b.stmt_call(Skip, []), lambda: b.stmt_break())},
                ]
            else:
                selector = lambda: b.call_expr(Pick, [])
                sections = [
                    {"labels": [("case", "1"), ("case", "2")],
                     "body": lambda: _seq(b, lambda: b.stmt_call(Save, []), lambda: b.stmt_break())},
                    {"labels": [("default", "")],
                     "body": lambda: _seq(b, lambda: b.stmt_call(Skip, []), lambda: b.stmt_break())},
                ]
            b.switch_stmt(selector, sections)
        elif shape == "three_cases":
            def case1():
                _seq(b, lambda: b.stmt_call(Second if logic == "swap_cases" else First, []), lambda: b.stmt_break())
            def case2():
                _seq(b, lambda: b.stmt_call(First if logic == "swap_cases" else Second, []), lambda: b.stmt_break())
            b.switch_stmt(lambda: b.call_expr(Pick, []), [
                {"labels": [("case", "1")], "body": case1},
                {"labels": [("case", "2")], "body": case2},
                {"labels": [("default", "")],
                 "body": lambda: _seq(b, lambda: b.stmt_call(Skip, []), lambda: b.stmt_break())},
            ])
        elif shape == "empty_switch":
            b.switch_stmt(lambda: b.call_expr(Pick, []), [])
        elif shape == "default_first":
            b.switch_stmt(lambda: b.call_expr(Pick, []), [
                {"labels": [("default", "")],
                 "body": lambda: _seq(b, lambda: b.stmt_call(Skip, []), lambda: b.stmt_break())},
                {"labels": [("case", "1")],
                 "body": lambda: _seq(b, lambda: b.stmt_call(Save, [1]), lambda: b.stmt_break())},
                {"labels": [("case", "2")],
                 "body": lambda: _seq(b, lambda: b.stmt_call(Next, [2]), lambda: b.stmt_break())},
            ])
        elif shape == "patterns":
            def pb():
                b.stmt_call(Save, ["n"])
                b.stmt_break()
            b.switch_stmt(lambda: b.call_expr(Pick, []), [
                {"labels": [("case", "int n")], "body": pb},
                {"labels": [("case", "string s")],
                 "body": lambda: _seq(b, lambda: b.stmt_call(Work, ["s"]), lambda: b.stmt_break())},
                {"labels": [("default", "")],
                 "body": lambda: _seq(b, lambda: b.stmt_call(Skip, []), lambda: b.stmt_break())},
            ])
        elif shape == "when":
            when_text = "int n when n <= 0" if logic == "cond_op" else "int n when n > 0"
            b.switch_stmt(lambda: b.call_expr(Pick, []), [
                {"labels": [("case", when_text)],
                 "body": lambda: _seq(b, lambda: b.stmt_call(Save, ["n"]), lambda: b.stmt_break())},
                {"labels": [("default", "")],
                 "body": lambda: _seq(b, lambda: b.stmt_call(Skip, []), lambda: b.stmt_break())},
            ])
        elif shape == "nested_switch":
            def inner():
                b.switch_stmt(lambda: b.call_expr(Choose, []), [
                    {"labels": [("case", "2")],
                     "body": lambda: _seq(b, lambda: b.stmt_call(Save, [2]), lambda: b.stmt_break())},
                    {"labels": [("default", "")],
                     "body": lambda: _seq(b, lambda: b.stmt_call(Skip, []), lambda: b.stmt_break())},
                ])
                b.stmt_break()
            b.switch_stmt(lambda: b.call_expr(Pick, []), [
                {"labels": [("case", "1")], "body": inner},
                {"labels": [("default", "")],
                 "body": lambda: _seq(b, lambda: b.stmt_call(Skip2, []), lambda: b.stmt_break())},
            ])
        elif shape == "same_line_two":
            def sb():
                b.emit_indent()
                b.call_expr(Save, [1])
                b.emit("; ")
                b.call_expr(Note, [1])
                b.emit(";")
                b.emit_newline()
                b.stmt_break()
            b.switch_stmt(lambda: b.call_expr(Pick, []), [
                {"labels": [("case", "1")], "body": sb},
                {"labels": [("default", "")],
                 "body": lambda: _seq(b, lambda: b.stmt_call(Skip, []), lambda: b.stmt_break())},
            ])
        elif shape == "when_call":
            def when_label():
                b.emit("int n when ")
                expr = b.call_expr(b.n("Check"), ["n"])
                return "int n when " + expr
            b.switch_stmt(lambda: b.call_expr(Pick, []), [
                {"labels": [("case", when_label)],
                 "body": lambda: _seq(b, lambda: b.stmt_call(Save, ["n"]), lambda: b.stmt_break())},
                {"labels": [("default", "")],
                 "body": lambda: _seq(b, lambda: b.stmt_call(Skip, []), lambda: b.stmt_break())},
            ])
        elif shape == "shared_three":
            b.switch_stmt(lambda: b.call_expr(Pick, []), [
                {"labels": [("case", "1"), ("case", "2"), ("case", "3")],
                 "body": lambda: _seq(b, lambda: b.stmt_call(Save, []), lambda: b.stmt_break())},
                {"labels": [("default", "")],
                 "body": lambda: _seq(b, lambda: b.stmt_call(Skip, []), lambda: b.stmt_break())},
            ])
        elif shape == "nested_if":
            def cond():
                if logic == "negate":
                    return b.not_expr(lambda: b.call_expr(Flag, []))
                return b.call_expr(Flag, [])
            def tb():
                if logic == "swap_arms":
                    b.stmt_call(Skip, [])
                else:
                    b.stmt_call(Save, [])
            def eb():
                if logic == "swap_arms":
                    b.stmt_call(Save, [])
                else:
                    b.stmt_call(Skip, [])
            def ib():
                b.if_stmt(cond, lambda: b.block(tb), lambda: b.block(eb))
                b.stmt_break()
            b.switch_stmt(lambda: b.call_expr(Pick, []), [
                {"labels": [("case", "1")], "body": ib},
                {"labels": [("default", "")],
                 "body": lambda: _seq(b, lambda: b.stmt_call(Next, []), lambda: b.stmt_break())},
            ])
        elif shape == "goto_case":
            def gb():
                b.stmt_goto_case("2")
            b.switch_stmt(lambda: b.call_expr(Pick, []), [
                {"labels": [("case", "1")], "body": gb},
                {"labels": [("case", "2")],
                 "body": lambda: _seq(b, lambda: b.stmt_call(Save, [2]), lambda: b.stmt_break())},
                {"labels": [("default", "")],
                 "body": lambda: _seq(b, lambda: b.stmt_call(Skip, []), lambda: b.stmt_break())},
            ])
        elif shape == "return_case":
            def rb():
                b.stmt_call(Save, [1])
                b.stmt_return()
            b.switch_stmt(lambda: b.call_expr(Pick, []), [
                {"labels": [("case", "1")], "body": rb},
                {"labels": [("default", "")],
                 "body": lambda: _seq(b, lambda: b.stmt_call(Skip, []), lambda: b.stmt_break())},
            ])
        elif shape == "pattern_shared":
            b.switch_stmt(lambda: b.call_expr(Pick, []), [
                {"labels": [("case", "int n when n > 0"), ("case", "1")],
                 "body": lambda: _seq(b, lambda: b.stmt_call(Save, [0]), lambda: b.stmt_break())},
                {"labels": [("default", "")],
                 "body": lambda: _seq(b, lambda: b.stmt_call(Skip, []), lambda: b.stmt_break())},
            ])
        elif shape == "bad_syntax":
            b.switch_stmt(lambda: b.call_expr(Pick, []), [
                {"labels": [("case", "1")],
                 "body": lambda: _seq(b, lambda: b.stmt_call(Save, [1]), lambda: b.stmt_break())},
                {"labels": [("default", "")],
                 "body": lambda: _seq(b, lambda: b.stmt_call(Skip, []), lambda: b.stmt_break())},
            ])
            b.bad("int broken = ;")
        elif shape == "default_pattern":
            b.switch_stmt(lambda: b.call_expr(Pick, []), [
                {"labels": [("default", "")],
                 "body": lambda: _seq(b, lambda: b.stmt_call(Skip, []), lambda: b.stmt_break())},
                {"labels": [("case", "int n when n > 0")],
                 "body": lambda: _seq(b, lambda: b.stmt_call(Save, ["n"]), lambda: b.stmt_break())},
            ])
        else:
            raise ValueError(f"unknown cs_switch shape {shape}")

    return cs_wrap(spec, body)


def _seq(b: ProgramBuilder, *fns: Callable[[], None]) -> None:
    for fn in fns:
        fn()


CS_SWITCH_SHAPES = [
    "shared_minimal", "three_cases", "empty_switch", "default_first",
    "patterns", "when", "nested_switch", "same_line_two", "when_call",
    "shared_three", "nested_if", "goto_case", "return_case",
    "pattern_shared", "bad_syntax", "default_pattern",
]

# ---------------------------------------------------------------------------
# C# owner declaration templates (20 base programs, one queried entry each)
# ---------------------------------------------------------------------------

def _begin_owner_unit(spec: Dict[str, Any]) -> ProgramBuilder:
    b = ProgramBuilder(spec, "csharp")
    b.begin_cs_unit()
    b.line(f"int seedPad = {int(spec.get('seed', 0)) % 1000};")
    return b


def _same_line_overloads(b: ProgramBuilder, logic: Optional[str]) -> None:
    """Two same-name methods on one physical line; only the queried one keeps facts."""
    Over = b.n("Over")
    Note = b.n("Note")
    base = f"{b.type_prefix}.{Over}"
    b.emit_indent()
    # First overload
    decl1 = b.pos()
    saved1, od1 = b._begin_callable("method", base, decl1, Over)
    if logic == "move_to_overload":
        b.query_owner = b.owner
        b.emit(f"public int {Over}(int x) {{ ")
        b.call_expr(Note, ["x"])
        b.emit("; ")
        b.inline_return("x")
        b.emit(" }")
    else:
        b.emit(f"public int {Over}(int x) {{ ")
        b.inline_return("x")
        b.emit(" }")
    end1 = b.pos()
    b._end_callable(saved1, od1, end1)
    b.emit(" ")
    # Second overload
    decl2 = b.pos()
    saved2, od2 = b._begin_callable("method", base, decl2, Over)
    if logic != "move_to_overload":
        b.query_owner = b.owner
        b.emit(f"public int {Over}(string s) {{ ")
        b.call_expr(Note, ["s"])
        b.emit("; ")
        b.inline_return("0")
        b.emit(" }")
    else:
        b.emit(f"public int {Over}(string s) {{ ")
        b.inline_return("0")
        b.emit(" }")
    end2 = b.pos()
    b._end_callable(saved2, od2, end2)
    b.emit_newline()


def _same_line_local_functions(b: ProgramBuilder, logic: Optional[str]) -> None:
    Run = b.n("Run")
    Loc = b.n("Loc")
    Note = b.n("Note")

    def run_body():
        b.query_owner = None
        b.emit_indent()
        base = f"{b.owner}.{Loc}"
        decl1 = b.pos()
        saved1, od1 = b._begin_callable("local_function", base, decl1, Loc)
        if logic == "move_to_overload":
            b.query_owner = b.owner
            b.emit(f"void {Loc}(int x) {{ ")
            b.call_expr(Note, ["x"])
            b.emit("; }")
        else:
            b.emit(f"void {Loc}(int x) {{ }}")
        end1 = b.pos()
        b._end_callable(saved1, od1, end1)
        b.emit(" ")
        decl2 = b.pos()
        saved2, od2 = b._begin_callable("local_function", base, decl2, Loc)
        if logic != "move_to_overload":
            b.query_owner = b.owner
            b.emit(f"void {Loc}(string s) {{ ")
            b.call_expr(Note, ["s"])
            b.emit("; }")
        else:
            b.emit(f"void {Loc}(string s) {{ }}")
        end2 = b.pos()
        b._end_callable(saved2, od2, end2)
        b.emit_newline()

    b.cs_method(Run, "int n", run_body)


def _same_line_nested_lambdas(b: ProgramBuilder) -> None:
    Run = b.n("Run")
    Work = b.n("Work")
    a, bb = b.n("a"), b.n("b")

    def run_body():
        b.emit_indent()
        outer_base = f"{b.owner}.{a}"
        decl_outer = b.pos()
        # Outer lambda declaration starts at its parameter, not at the type.
        b.emit(f"Action<int> {a} = ")
        lam_outer_start = b.pos()
        saved1, od1 = b._begin_callable("lambda", outer_base, lam_outer_start, a,
                                        suffix_pos=lam_outer_start, phase="lambda_body")
        b.emit("x => { ")
        b.emit(f"Action<int> {bb} = ")
        lam_inner_start = b.pos()
        inner_base = f"{b.owner}.{bb}"
        saved2, od2 = b._begin_callable("lambda", inner_base, lam_inner_start, bb,
                                        suffix_pos=lam_inner_start, phase="lambda_body")
        b.query_owner = b.owner
        b.emit("x => ")
        b.call_expr(Work, ["x"])
        end_inner = b.pos()
        b._end_callable(saved2, od2, end_inner)
        b.emit("; }")
        end_outer = b.pos()
        b._end_callable(saved1, od1, end_outer)
        b.emit(";")
        b.emit_newline()

    b.cs_method(Run, "int n", run_body)


def _tpl_cs_owner(spec: Dict[str, Any]) -> ProgramBuilder:
    shape = spec["shape"]
    logic = spec.get("logic")
    b = _begin_owner_unit(spec)
    Run = b.n("Run")
    Work, Note, Helper = b.n("Work"), b.n("Note"), b.n("Helper")
    Pair, Register, Unregister = b.n("Pair"), b.n("Register"), b.n("Unregister")
    f_name = b.n("f")
    if shape in ("indexer_get", "indexer_set", "indexer_same_line",
                 "property_set", "field_shadowing"):
        b.line(f"int {f_name};")

    if shape == "indexer_get":
        def get_body():
            b.query_owner = b.owner
            b.stmt_return(lambda: b.call_expr(Helper, [b.n("i")]))
        def set_body():
            b.stmt_write(f_name, "=", "value")
        b.cs_indexer(f"int {b.n('i')}", get_body, set_body)
    elif shape == "indexer_set":
        op = "+=" if logic == "operator_change" else "="
        def get_body():
            b.inline_return(lambda: b.call_expr(Helper, [f"{b.n('i')} + 1"]))
        def set_body():
            b.query_owner = b.owner
            b.inline_write(f_name, op, "value")
        b.cs_indexer_inline(f"int {b.n('i')}", get_body, set_body)
    elif shape == "indexer_same_line":
        def get_body():
            b.query_owner = b.owner
            b.inline_return(lambda: b.call_expr(Helper, [b.n("i")]))
        def set_body():
            b.inline_write(f_name, "=", "value")
        b.cs_indexer_inline(f"int {b.n('i')}", get_body, set_body)
    elif shape == "overloads_separate":
        Over = b.n("Over")
        def body1():
            if logic == "move_to_overload":
                b.query_owner = b.owner
                b.stmt_call(Note, ["x"])
            b.stmt_return(lambda: b.raw_expr("x"))
        def body2():
            if logic != "move_to_overload":
                b.query_owner = b.owner
                b.stmt_call(Note, ["s"])
            b.stmt_return(lambda: b.raw_expr("0"))
        b.cs_method(Over, "int x", body1, return_type="int")
        b.cs_method(Over, "string s", body2, return_type="int")
    elif shape == "overloads_same_line":
        _same_line_overloads(b, logic)
    elif shape == "local_function":
        Loc = b.n("Local")
        def local_body():
            b.query_owner = b.owner
            b.stmt_call(Work, [b.n("y")])
        def run_body():
            b.cs_local_function(Loc, f"int {b.n('y')}", local_body)
        b.cs_method(Run, "int n", run_body)
    elif shape == "local_functions_same_line":
        _same_line_local_functions(b, logic)
    elif shape == "lambda_assigned":
        a = b.n("a")
        def lam_body():
            b.query_owner = b.owner
            b.stmt_call(Work, ["s"])
        def run_body():
            b.cs_lambda_assigned("Action<string>", a, "string s", lam_body)
        b.cs_method(Run, "int n", run_body)
    elif shape == "lambda_inline":
        def lam_body():
            b.query_owner = b.owner
            b.stmt_call(Work, ["x"])
        def run_body():
            def builder_call():
                b.call_expr(b.n("Use"), [lambda: b.cs_inline_lambda("int x", lam_body)])
            b.emit_indent()
            builder_call()
            b.emit(";")
            b.emit_newline()
        b.cs_method(Run, "int n", run_body)
    elif shape == "anonymous_method":
        def lam_body():
            b.query_owner = b.owner
            b.stmt_call(Work, ["y"])
        def run_body():
            b.emit_indent()
            b.call_expr(b.n("Use"), [lambda: b.cs_anonymous_method("int y", lam_body)])
            b.emit(";")
            b.emit_newline()
        b.cs_method(Run, "int n", run_body)
    elif shape == "nested_lambdas":
        outer, inner = b.n("outer"), b.n("inner")
        def inner_body():
            b.query_owner = b.owner
            b.stmt_call(Pair, ["z", "w"])
        def outer_body():
            b.cs_lambda_assigned("Action<int>", inner, "int w", inner_body)
        def run_body():
            b.cs_lambda_assigned("Action<int>", outer, "int z", outer_body)
        b.cs_method(Run, "int n", run_body)
    elif shape == "nested_shadow_same_line":
        _same_line_nested_lambdas(b)
    elif shape == "nested_lambda_inline":
        outer = b.n("outer")
        def lam_inner_body():
            b.query_owner = b.owner
            b.stmt_call(Work, ["z + w"])
        def outer_body():
            b.emit_indent()
            b.call_expr(b.n("Use"), [lambda: b.cs_inline_lambda("int w", lam_inner_body)])
            b.emit(";")
            b.emit_newline()
        def run_body():
            b.cs_lambda_assigned("Action<int>", outer, "int z", outer_body)
        b.cs_method(Run, "int n", run_body)
    elif shape == "event_add":
        def add_body():
            b.query_owner = b.owner
            b.stmt_call(Register, ["value"])
        def remove_body():
            b.stmt_call(Unregister, ["value"])
        b.cs_event_accessors(b.n("E"), add_body, remove_body)
    elif shape == "event_same_line_remove":
        def add_body():
            b.stmt_call(Register, ["value"])
        def remove_body():
            b.query_owner = b.owner
            b.stmt_call(Unregister, ["value"])
        b.cs_event_inline(b.n("E"), add_body, remove_body)
    elif shape == "property_get":
        arg = str(_seed_lit(spec, 2)) if logic != "arg_change" else str(_seed_lit(spec, 7))
        def get_body():
            b.query_owner = b.owner
            b.stmt_return(lambda: b.call_expr(Helper, [arg]))
        def set_body():
            b.stmt_write(f_name, "=", "value")
        b.cs_property(b.n("P"), "int", get_body, set_body)
    elif shape == "property_set":
        def get_body():
            b.stmt_return(lambda: b.raw_expr(f_name))
        def set_body():
            b.query_owner = b.owner
            b.stmt_write(f_name, "=", "value")
        b.cs_property(b.n("P"), "int", get_body, set_body)
    elif shape == "arrow_property":
        def expr():
            b.query_owner = b.owner
            return b.call_expr(Helper, [str(_seed_lit(spec, 3))])
        b.cs_arrow_property(b.n("P"), "int", expr)
    elif shape == "field_shadowing":
        def run_body():
            b.query_owner = b.owner
            b.emit_indent()
            b.emit(f"{{ int {f_name} = 2; {f_name} = 3; ")
            b.write_expr(f"this.{f_name}", "=", "4")
            b.emit("; }")
            b.emit_newline()
            b.stmt_call(Work, [f_name])
        b.cs_method(Run, "int n", run_body)
    elif shape == "lambda_inside_if":
        Other, Flag, Skip = b.n("Other"), b.n("Flag"), b.n("Skip")
        a = b.n("a")
        def lam_body():
            b.query_owner = b.owner
            def c():
                if logic == "negate":
                    return b.not_expr(lambda: b.call_expr(Flag, []))
                return b.call_expr(Flag, [])
            def tb():
                if logic == "swap_arms":
                    b.stmt_call(Skip, ["x"])
                else:
                    b.stmt_call(Work, ["x"])
            def eb():
                if logic == "swap_arms":
                    b.stmt_call(Work, ["x"])
                else:
                    b.stmt_call(Skip, ["x"])
            b.if_stmt(c, lambda: b.block(tb), lambda: b.block(eb))
        def run_body():
            def then_fn():
                b.block(lambda: b.cs_lambda_assigned("Action<int>", a, "int x", lam_body))
            b.if_stmt(lambda: b.call_expr(Other, []), then_fn)
        b.cs_method(Run, "int n", run_body)
    else:
        raise ValueError(f"unknown cs_owner shape {shape}")

    b.end_cs_unit()
    return b


CS_OWNER_SHAPES = [
    "indexer_get", "indexer_set", "indexer_same_line", "overloads_separate",
    "overloads_same_line", "local_function", "local_functions_same_line",
    "lambda_assigned", "lambda_inline", "anonymous_method", "nested_lambdas",
    "nested_shadow_same_line", "nested_lambda_inline", "event_add",
    "event_same_line_remove", "property_get", "property_set",
    "arrow_property", "field_shadowing", "lambda_inside_if",
]

# ---------------------------------------------------------------------------
# C# combination and boundary templates (16 base programs)
# ---------------------------------------------------------------------------

CHINESE_RENAMES = {
    "Ns": "命名", "C": "容器", "Run": "运行", "Save": "保存",
    "Work": "处理", "Note": "备注", "Skip": "跳过", "Flag": "标志",
    "x": "项", "xs": "数组", "state": "状态", "value": "值",
    "count": "计数", "i": "索引", "n": "数量", "mode": "模式",
    "First": "第一", "Second": "第二",
}


def _tpl_cs_combo(spec: Dict[str, Any]) -> ProgramBuilder:
    shape = spec["shape"]
    logic = spec.get("logic")

    def body(b: ProgramBuilder) -> None:
        Save, Work, Note = b.n("Save"), b.n("Work"), b.n("Note")
        Skip, Flag, Stop, Ready = b.n("Skip"), b.n("Flag"), b.n("Stop"), b.n("Ready")
        First, Second, Third = b.n("First"), b.n("Second"), b.n("Third")
        Skip_call = b.n("Skip")
        x, xs, n, i = b.n("x"), b.n("xs"), b.n("n"), b.n("i")
        state_value = f"{b.n('state')}.{b.n('value')}"
        state_count = f"{b.n('state')}.{b.n('count')}"
        mode = b.n("mode")
        if shape == "chinese":
            b.line(f'string {mode} = "中 文";')
            b.foreach_loop(x, lambda: b.raw_expr(xs),
                           lambda: b.block(lambda: b.stmt_call(Save, [x, '"中 文"'])))
        elif shape == "crlf":
            def init():
                b.emit(f"int {i} = 0")
            cond = lambda: b.raw_expr(f"{i} < {n}")
            def update():
                b.emit(f"{i}++")
            def loop_body():
                b.if_stmt(lambda: b.call_expr(Flag, [i]),
                          lambda: b.block(lambda: b.stmt_call(Save, [i])),
                          lambda: b.block(lambda: b.stmt_call(Skip, [i])))
            b.for_loop(init, cond, update, lambda: b.block(loop_body))
        elif shape == "comment_quotes":
            def loop_body():
                b.stmt_call(Save, [x, '"a b"'])
            b.foreach_loop(x, lambda: b.raw_expr(xs), lambda: b.block(loop_body))
        elif shape == "string_space":
            literal = '"ab"' if logic == "string_tamper" else '"a b"'
            b.line(f"string {mode} = {literal};")
            def cond():
                return b.raw_expr(f'{mode} == {literal}')
            b.if_stmt(cond, lambda: b.block(lambda: b.stmt_call(Save, [literal])))
        elif shape == "short_and":
            if logic == "move_to_test":
                def cond():
                    return b.and_expr(
                        lambda: b.call_expr(First, []),
                        lambda: b.call_expr(Save, [lambda: b.call_expr(Second, [])]))
                b.if_stmt(cond, lambda: b.block(lambda: None))
            elif logic == "negate":
                def cond():
                    return b.and_expr(
                        lambda: b.not_expr(lambda: b.call_expr(First, [])),
                        lambda: b.call_expr(Second, []))
                b.if_stmt(cond, lambda: b.block(lambda: b.stmt_call(Save, [])))
            elif logic == "swap_arms":
                def cond():
                    return b.and_expr(lambda: b.call_expr(First, []),
                                      lambda: b.call_expr(Second, []))
                b.if_stmt(cond, lambda: b.block(lambda: b.stmt_call(Skip, [])),
                          lambda: b.block(lambda: b.stmt_call(Save, [])))
            else:
                def cond():
                    return b.and_expr(lambda: b.call_expr(First, []),
                                      lambda: b.call_expr(Second, []))
                b.if_stmt(cond, lambda: b.block(lambda: b.stmt_call(Save, [])))
        elif shape == "short_or":
            def cond():
                return b.or_expr(lambda: b.call_expr(First, []),
                                 lambda: b.call_expr(Second, []))
            b.if_stmt(cond, lambda: b.block(lambda: b.stmt_call(Save, [])),
                      lambda: b.block(lambda: b.stmt_call(Skip, [])))
        elif shape == "short_mixed":
            def cond():
                return b.or_expr(
                    lambda: b.and_expr(lambda: b.call_expr(First, []),
                                       lambda: b.call_expr(Second, [])),
                    lambda: b.call_expr(Third, []))
            b.if_stmt(cond, lambda: b.block(lambda: b.stmt_call(Save, [])))
        elif shape == "control_mix":
            Skip_fn, Done = b.n("Skip"), b.n("Done")
            def init():
                b.emit(f"int {i} = 0")
            for_cond = lambda: b.raw_expr(f"{i} < {n}")
            def update():
                b.emit(f"{i}++")
            def for_body():
                b.if_stmt(lambda: b.call_expr(Skip_fn, [i]),
                          lambda: b.block(lambda: b.stmt_continue()))
                b.if_stmt(lambda: b.call_expr(Stop, [i]),
                          lambda: b.block(lambda: b.stmt_break()))
                b.stmt_call(Save, [i])
            b.for_loop(init, for_cond, update, lambda: b.block(for_body))
            def while_body():
                b.if_stmt(lambda: b.call_expr(Done, []),
                          lambda: b.block(lambda: b.stmt_return()))
                b.stmt_call(Work, [])
            b.while_loop(lambda: b.call_expr(Ready, []), lambda: b.block(while_body))
        elif shape == "do_loop":
            cond_name = b.n("Other") if logic == "cond_change" else b.n("More")
            def cond():
                return b.and_expr(lambda: b.call_expr(cond_name, []),
                                  lambda: b.call_expr(b.n("Check"), []))
            b.do_while(lambda: b.block(lambda: b.stmt_call(b.n("D"), [])), cond)
        elif shape == "goto_case":
            def c1():
                b.stmt_goto_case("2")
            def c2():
                b.emit_indent()
                b.write_expr(state_value, "=", lambda: b.call_expr(Save, ["2"]))
                b.emit(";")
                b.emit_newline()
                b.stmt_break()
            b.switch_stmt(lambda: b.call_expr(b.n("Pick"), []), [
                {"labels": [("case", "1")], "body": c1},
                {"labels": [("case", "2")], "body": c2},
                {"labels": [("default", "")],
                 "body": lambda: _seq(b, lambda: b.stmt_call(Skip, []), lambda: b.stmt_break())},
            ])
        elif shape == "bad_node":
            b.if_stmt(lambda: b.call_expr(Flag, []),
                      lambda: b.block(lambda: b.stmt_call(Save, ["1"])),
                      lambda: b.block(lambda: b.stmt_call(Skip, ["2"])))
            b.bad("int broken = ;")
        elif shape == "ternary_string":
            b.line(f'string {mode} = "a b";')
            b.emit_indent()
            b.emit("int r = ")
            def then_fn():
                return b.call_expr(Save, ['"a b"'])
            def else_fn():
                return b.call_expr(Skip, ['"a b"'])
            b.ternary(lambda: b.raw_expr(f'{mode} == "a b"'), then_fn, else_fn)
            b.emit(";")
            b.emit_newline()
        elif shape == "write_ops":
            def loop_body():
                b.emit_indent()
                b.write_expr(state_value, "+=", lambda: b.call_expr(b.n("Next"), []))
                b.emit(";")
                b.emit_newline()
                b.emit_indent()
                b.write_expr(state_count, "++", postfix=True)
                b.emit(";")
                b.emit_newline()
            b.while_loop(lambda: b.call_expr(Ready, []), lambda: b.block(loop_body))
        elif shape == "nested_loop_switch":
            def loop_body():
                b.switch_stmt(lambda: b.call_expr(b.n("Select"), [x]), [
                    {"labels": [("case", "1")],
                     "body": lambda: _seq(b, lambda: b.stmt_call(Save, [x]), lambda: b.stmt_break())},
                    {"labels": [("default", "")],
                     "body": lambda: _seq(b, lambda: b.stmt_call(Skip, [x]), lambda: b.stmt_break())},
                ])
            b.foreach_loop(x, lambda: b.raw_expr(xs), lambda: b.block(loop_body))
        elif shape == "if_else_chain":
            def outer_then():
                b.stmt_call(Save, ["1"])
            def inner_if():
                b.if_stmt(lambda: b.call_expr(Second, []),
                          lambda: b.block(lambda: b.stmt_call(Skip, ["2"])),
                          lambda: b.block(lambda: b.stmt_call(Note, ["3"])),
                          inline=True)
            b.if_stmt(lambda: b.call_expr(First, []),
                      lambda: b.block(outer_then), inner_if)
        elif shape == "nested_ternary":
            b.line(f"bool a = {n} > 0;")
            b.line(f"bool b = {n} > 1;")
            b.emit_indent()
            b.emit("int r = ")
            def inner():
                return b.ternary(lambda: b.raw_expr("b"),
                                 lambda: b.call_expr(Save, ["1"]),
                                 lambda: b.call_expr(Skip, ["2"]))
            def outer_then():
                return b.group_expr(inner)
            b.ternary(lambda: b.raw_expr("a"), outer_then,
                      lambda: b.call_expr(Note, ["3"]))
            b.emit(";")
            b.emit_newline()
        else:
            raise ValueError(f"unknown cs_combo shape {shape}")

    return cs_wrap(spec, body)


CS_COMBO_SHAPES = [
    "chinese", "crlf", "comment_quotes", "string_space", "short_and",
    "short_or", "short_mixed", "control_mix", "do_loop", "goto_case",
    "bad_node", "ternary_string", "write_ops", "nested_loop_switch",
    "if_else_chain", "nested_ternary",
]

# ---------------------------------------------------------------------------
# JavaScript regression templates (20 base programs)
# ---------------------------------------------------------------------------

def _tpl_js(spec: Dict[str, Any]) -> ProgramBuilder:
    shape = spec["shape"]
    logic = spec.get("logic")

    def body(b: ProgramBuilder) -> None:
        save, work, note = b.n("Save"), b.n("Work"), b.n("Note")
        stop, skip, flag = b.n("Stop"), b.n("Skip"), b.n("Flag")
        init, check, step = b.n("Init"), b.n("Check"), b.n("Step")
        ready, next_fn = b.n("Ready"), b.n("Next")
        pick, first, second, other = b.n("Pick"), b.n("First"), b.n("Second"), b.n("Other")
        xs, n = b.n("xs"), b.n("n")
        if shape == "for_minimal":
            def init_fn():
                b.call_expr(init, [])
            def update_fn():
                b.call_expr(step, [])
            if logic == "move_to_test":
                def cond_fn():
                    return b.call_expr(save, [lambda: b.call_expr(check, [])])
                def loop_body():
                    b.if_stmt(lambda: b.call_expr(stop, []),
                              lambda: b.block(lambda: b.stmt_break()))
            else:
                cond_fn = lambda: b.call_expr(check, [])
                def loop_body():
                    b.if_stmt(lambda: b.call_expr(stop, []),
                              lambda: b.block(lambda: b.stmt_break()))
                    b.stmt_call(save, [])
            b.for_loop(init_fn, cond_fn, update_fn, lambda: b.block(loop_body))
        elif shape == "for_let":
            def init_fn():
                b.emit(f"let {b.n('i')} = 0")
            cond_fn = lambda: b.raw_expr(f"{b.n('i')} < {n}")
            def update_fn():
                b.emit(f"{b.n('i')}++")
            b.for_loop(init_fn, cond_fn, update_fn,
                       lambda: b.block(lambda: b.stmt_call(save, [b.n('i')])),
                       init_includes_semicolon=True)
        elif shape == "for_of":
            b.js_for_in_loop(b.n("x"), lambda: b.raw_expr(xs),
                             lambda: b.block(lambda: b.stmt_call(work, [b.n("x")])),
                             operator="of", target_kind="const")
        elif shape == "for_in":
            b.js_for_in_loop(b.n("k"), lambda: b.raw_expr("obj"),
                             lambda: b.block(lambda: b.stmt_call(b.n("Use"), [b.n("k")])),
                             operator="in", target_kind="const")
        elif shape == "while_test":
            b.while_loop(lambda: b.call_expr(b.n("Test"), []),
                         lambda: b.block(lambda: b.stmt_call(b.n("B"), [])))
        elif shape == "do_while":
            b.do_while(lambda: b.block(lambda: b.stmt_call(b.n("D"), [])),
                       lambda: b.call_expr(b.n("More"), []))
        elif shape == "switch_shared":
            b.switch_stmt(lambda: b.call_expr(pick, []), [
                {"labels": [("case", "1"), ("case", "2")],
                 "body": lambda: _seq(b, lambda: b.stmt_call(save, []), lambda: b.stmt_break())},
                {"labels": [("default", "")],
                 "body": lambda: _seq(b, lambda: b.stmt_call(skip, []), lambda: b.stmt_break())},
            ])
        elif shape == "switch_fallthrough":
            b.switch_stmt(lambda: b.call_expr(pick, []), [
                {"labels": [("case", "1")],
                 "body": lambda: b.stmt_call(b.n("First"), [])},
                {"labels": [("case", "2")],
                 "body": lambda: _seq(b, lambda: b.stmt_call(b.n("Second"), []), lambda: b.stmt_break())},
                {"labels": [("default", "")],
                 "body": lambda: _seq(b, lambda: b.stmt_call(skip, []), lambda: b.stmt_break())},
            ])
        elif shape == "switch_nested_if":
            def sb():
                b.if_stmt(lambda: b.call_expr(flag, []),
                          lambda: b.block(lambda: b.stmt_call(save, [])),
                          lambda: b.block(lambda: b.stmt_call(skip, [])))
                b.stmt_break()
            b.switch_stmt(lambda: b.call_expr(pick, []), [
                {"labels": [("case", "1")], "body": sb},
                {"labels": [("default", "")],
                 "body": lambda: _seq(b, lambda: b.stmt_call(note, []), lambda: b.stmt_break())},
            ])
        elif shape == "callback_function":
            def lam_body():
                b.query_owner = b.owner
                b.stmt_call(work, ["item"])
            def run_body():
                b.emit_indent()
                b.call_expr(f"{xs}.forEach",
                            [lambda: b.js_callback("function_expression", "item", lam_body)])
                b.emit(";")
                b.emit_newline()
            run_body()
        elif shape == "callback_arrow":
            def lam_body():
                b.query_owner = b.owner
                args = ["item", "item"] if logic == "arg_change" else ["item"]
                b.call_expr(work, args)
            def run_body():
                b.emit_indent()
                b.call_expr(f"{xs}.map",
                            [lambda: b.js_callback("arrow_function", "item", lam_body,
                                                   expression_body=True)])
                b.emit(";")
                b.emit_newline()
            run_body()
        elif shape == "arrow_assigned":
            f = b.n("f")
            def lam_body():
                b.query_owner = b.owner
                b.stmt_call(work, ["y"])
            b.js_arrow_assigned(f, "y", lam_body)
        elif shape == "function_expr_assigned":
            g = b.n("g")
            def lam_body():
                b.query_owner = b.owner
                b.stmt_call(work, ["z"])
            b.js_function_expr_assigned(g, "z", lam_body)
        elif shape == "short_and":
            def cond():
                if logic == "negate":
                    return b.and_expr(
                        lambda: b.not_expr(lambda: b.call_expr(first, [])),
                        lambda: b.call_expr(second, []))
                return b.and_expr(lambda: b.call_expr(first, []),
                                  lambda: b.call_expr(second, []))
            b.if_stmt(cond, lambda: b.block(lambda: b.stmt_call(save, [])))
        elif shape == "short_or":
            def cond():
                return b.or_expr(lambda: b.call_expr(first, []),
                                 lambda: b.call_expr(second, []))
            if logic == "swap_arms":
                b.if_stmt(cond, lambda: b.block(lambda: b.stmt_call(skip, [])),
                          lambda: b.block(lambda: b.stmt_call(save, [])))
            else:
                b.if_stmt(cond, lambda: b.block(lambda: b.stmt_call(save, [])),
                          lambda: b.block(lambda: b.stmt_call(skip, [])))
        elif shape == "if_else":
            def outer_then():
                b.stmt_call(save, ["1"])
            def inner_if():
                b.if_stmt(lambda: b.call_expr(other, []),
                          lambda: b.block(lambda: b.stmt_call(skip, ["2"])),
                          lambda: b.block(lambda: b.stmt_call(note, ["3"])),
                          inline=True)
            b.if_stmt(lambda: b.call_expr(flag, []),
                      lambda: b.block(outer_then), inner_if)
        elif shape == "ternary_expr":
            b.emit_indent()
            b.emit("const v = ")
            b.ternary(lambda: b.call_expr(flag, []),
                      lambda: b.call_expr(save, ["1"]),
                      lambda: b.call_expr(skip, ["2"]))
            b.emit(";")
            b.emit_newline()
        elif shape == "nested_ternary":
            b.line(f"const a = {n} > 0;")
            b.line(f"const b = {n} > 1;")
            b.emit_indent()
            b.emit("const v = ")
            def inner():
                return b.ternary(lambda: b.raw_expr("b"),
                                 lambda: b.call_expr(save, ["1"]),
                                 lambda: b.call_expr(skip, ["2"]))
            b.ternary(lambda: b.raw_expr("a"),
                      lambda: b.group_expr(inner),
                      lambda: b.call_expr(note, ["3"]))
            b.emit(";")
            b.emit_newline()
        elif shape == "loop_control":
            def init_fn():
                b.emit(f"let {b.n('i')} = 0")
            cond_fn = lambda: b.raw_expr(f"{b.n('i')} < {n}")
            def update_fn():
                b.emit(f"{b.n('i')}++")
            def loop_body():
                b.if_stmt(lambda: b.call_expr(stop, [b.n("i")]),
                          lambda: b.block(lambda: b.stmt_break()))
                b.if_stmt(lambda: b.call_expr(skip, [b.n("i")]),
                          lambda: b.block(lambda: b.stmt_continue()))
                b.stmt_call(save, [b.n("i")])
            b.for_loop(init_fn, cond_fn, update_fn, lambda: b.block(loop_body),
                       init_includes_semicolon=True)
        elif shape == "write_body":
            op = "=" if logic == "operator_change" else "+="
            def loop_body():
                b.emit_indent()
                b.write_expr("obj.value", op, lambda: b.call_expr(next_fn, []))
                b.emit(";")
                b.emit_newline()
                b.emit_indent()
                b.write_expr("obj.count", "++", postfix=True)
                b.emit(";")
                b.emit_newline()
            b.while_loop(lambda: b.call_expr(ready, []), lambda: b.block(loop_body))
        else:
            raise ValueError(f"unknown js shape {shape}")

    return js_wrap(spec, body)


JS_SHAPES = [
    "for_minimal", "for_let", "for_of", "for_in", "while_test",
    "do_while", "switch_shared", "switch_fallthrough", "switch_nested_if",
    "callback_function", "callback_arrow", "arrow_assigned",
    "function_expr_assigned", "short_and", "short_or", "if_else",
    "ternary_expr", "nested_ternary", "loop_control", "write_body",
]

# ---------------------------------------------------------------------------
# deterministic generation, families, split and normalisation
# ---------------------------------------------------------------------------

TEMPLATES = {
    "cs_foreach": _tpl_cs_foreach,
    "cs_for": _tpl_cs_for,
    "cs_while": _tpl_cs_while,
    "cs_switch": _tpl_cs_switch,
    "cs_owner": _tpl_cs_owner,
    "cs_combo": _tpl_cs_combo,
    "js_regression": _tpl_js,
}

GROUP_SHAPES = {
    "cs_foreach": CS_FOREACH_SHAPES,
    "cs_for": CS_FOR_SHAPES,
    "cs_while": CS_WHILE_SHAPES,
    "cs_switch": CS_SWITCH_SHAPES,
    "cs_owner": CS_OWNER_SHAPES,
    "cs_combo": CS_COMBO_SHAPES,
    "js_regression": JS_SHAPES,
}

PRESERVE_BASES = {
    "cs_foreach": [0, 2, 4, 6, 8],
    "cs_for": [0, 2, 4, 6, 8],
    "cs_while": [0, 2, 4, 6, 8],
    "cs_switch": [0, 2, 4, 6, 8],
    "cs_owner": [0, 4, 8, 11, 16],
    "cs_combo": [2, 3, 6, 12, 15],
    "js_regression": [0, 4, 6, 10, 16],
}

LOGIC_BASES = {
    "cs_foreach": [(12, "negate"), (12, "swap_arms"), (4, "move_to_test"),
                   (13, "operator_change"), (6, "negate")],
    "cs_for": [(0, "move_to_test"), (13, "negate"), (13, "swap_arms"),
               (12, "operator_change"), (1, "cond_op")],
    "cs_while": [(0, "move_to_test"), (13, "negate"), (13, "swap_arms"),
                 (12, "operator_change"), (6, "arg_change")],
    "cs_switch": [(0, "move_to_test"), (10, "negate"), (10, "swap_arms"),
                  (5, "cond_op"), (1, "swap_cases")],
    "cs_owner": [(3, "move_to_overload"), (19, "negate"), (19, "swap_arms"),
                 (1, "operator_change"), (15, "arg_change")],
    "cs_combo": [(4, "move_to_test"), (4, "negate"), (4, "swap_arms"),
                 (3, "string_tamper"), (8, "cond_change")],
    "js_regression": [(0, "move_to_test"), (13, "negate"), (14, "swap_arms"),
                      (10, "arg_change"), (19, "operator_change")],
}

PRESERVE_FLAVORS = (
    {"rename": True, "comment": False, "newline": False, "crlf": False},
    {"rename": False, "comment": True, "newline": False, "crlf": False},
    {"rename": False, "comment": False, "newline": True, "crlf": False},
    {"rename": True, "comment": True, "newline": False, "crlf": False},
    {"rename": True, "comment": True, "newline": True, "crlf": True},
)


def _apply_base_shape_settings(spec: Dict[str, Any]) -> None:
    """Attach shape-level source settings before the builder sees the spec."""
    shape = spec["shape"]
    group = spec["group"]
    if group == "cs_combo":
        if shape == "chinese":
            renames = dict(CHINESE_RENAMES)
            renames.update(spec.get("renames") or {})
            spec["renames"] = renames
            spec["comments"] = list(spec.get("comments") or []) + ['中文注释 "引号" // 非代码']
            spec["body_comments"] = list(spec.get("body_comments") or []) + ['循环前 "注释"']
        elif shape == "crlf":
            spec["crlf"] = True
        elif shape == "comment_quotes":
            spec["comments"] = list(spec.get("comments") or []) + [
                '"quoted" prefix // not code', "it's /* still comment */"]
            spec["class_comments"] = list(spec.get("class_comments") or []) + [
                '"class quote" and // tail']
            spec["body_comments"] = list(spec.get("body_comments") or []) + [
                'before loop "quoted"']


def make_base_specs(seed: int) -> List[Dict[str, Any]]:
    specs: List[Dict[str, Any]] = []
    for group in GROUPS:
        shapes = GROUP_SHAPES[group]
        assert len(shapes) == GROUP_COUNTS[group], (group, len(shapes))
        lang = "javascript" if group == "js_regression" else "csharp"
        template = group
        for index, shape in enumerate(shapes):
            spec = _base_spec(seed, group, index, template, lang, shape=shape)
            _apply_base_shape_settings(spec)
            specs.append(spec)
    return specs


def _render_case_record(spec: Dict[str, Any]) -> Tuple[Dict[str, Any], ProgramBuilder]:
    template = spec["template"]
    b = TEMPLATES[template](spec)
    source = b.rendered()
    expected = b.finish()
    owner = b.query_owner
    if not owner:
        raise AssertionError(f"case {spec.get('shape')} has no query owner")
    # A case must expose all expected facts through one public trace query.
    for key in ("branches", "calls", "writes", "controls"):
        for fact in expected[key]:
            if fact.get("owner") != owner:
                raise AssertionError(
                    f"fact owner {fact.get('owner')} != query owner {owner} "
                    f"in {spec['group']}/{spec['shape']}")
    digest = hashlib.sha256(source.encode("utf8")).hexdigest()
    expected["source_sha256"] = digest
    expected["path"] = spec["path"]
    expected["language"] = spec["language"]
    query_target = f"{spec['path']}::{owner}"
    case_id = spec["id"]
    family = spec.get("family") or case_id
    case = {
        "id": case_id,
        "family": family,
        "group": spec["group"],
        "template": spec["shape"],
        "language": spec["language"],
        "source": source,
        "path": spec["path"],
        "query_target": query_target,
        "query_targets": [query_target],
        "query_owner": owner,
        "expected": expected,
        "variant_of": spec.get("variant_of"),
        "variant_kind": spec.get("variant_role", "base"),
        "logic_changed": bool(spec.get("logic")),
        "logic_change": spec.get("logic"),
        "allow_partial": bool(expected.get("partial")),
        "seed": spec["seed"],
        "source_sha256": digest,
        "holdout": _is_holdout(family),
        "renames": dict(spec.get("renames") or {}),
    }
    return case, b


def _is_holdout(family: str) -> bool:
    """Stable id-hash split: every case in one family lands on one side."""
    digest = hashlib.sha256(("seed:" + family).encode("utf8")).hexdigest()
    return int(digest[:8], 16) % 5 == 0


def effective_names(spec: Dict[str, Any]) -> Dict[str, str]:
    names = {key: BASE_NAMES.get(key, key) for key in BASE_NAMES}
    names.update(spec.get("renames") or {})
    return names


def preserve_inverse_renames(base_spec: Dict[str, Any],
                             variant_spec: Dict[str, Any]) -> Dict[str, str]:
    base = effective_names(base_spec)
    variant = effective_names(variant_spec)
    keys = set(base) | set(variant)
    out = {}
    for key in keys:
        old = base.get(key, key)
        new = variant.get(key, key)
        if old != new:
            out[new] = old
    return out


_POS_KEYS = {"line", "col", "byte", "start_line", "start_col", "end_line",
             "end_col", "start_byte", "end_byte"}


def _rename_text(text: str, mapping: Dict[str, str]) -> str:
    if not isinstance(text, str) or not mapping:
        return text
    out = text
    for old in sorted(mapping, key=len, reverse=True):
        new = mapping[old]
        if not old:
            continue
        if re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", old):
            out = re.sub(r"(?<![A-Za-z0-9_])" + re.escape(old) + r"(?![A-Za-z0-9_])",
                         lambda m, _new=new: _new, out)
        else:
            out = out.replace(old, new)
    return out


def _normalize_value(value: Any, inverse: Dict[str, str], key: Optional[str] = None) -> Any:
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if k in _POS_KEYS:
                out[k] = "<pos>"
            elif k == "source_sha256":
                continue
            elif k == "path" and isinstance(v, str):
                out[k] = "<path>"
            elif k == "owner_range" and isinstance(v, list) and len(v) == 2 and all(isinstance(x, int) for x in v):
                out[k] = ["<pos>", "<pos>"]
            elif k in ("regions",) and isinstance(v, dict):
                out[k] = {rk: (_normalize_value(rv, inverse) if True else rv)
                          for rk, rv in v.items()}
            else:
                out[k] = _normalize_value(v, inverse, k)
        return out
    if isinstance(value, list):
        if len(value) == 6 and all(isinstance(x, int) for x in value):
            return ["<pos>"] * 6
        if key == "owner_range" and len(value) == 2 and all(isinstance(x, int) for x in value):
            return ["<pos>", "<pos>"]
        return [_normalize_value(v, inverse) for v in value]
    if isinstance(value, str):
        renamed = _rename_text(value, inverse)
        # Overload and inline-lambda owner labels embed @line:col coordinates.
        return re.sub(r"@\d+:\d+", "@<pos>", renamed)
    return value


def normalize_expected(expected: Dict[str, Any],
                       inverse_renames: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Normalize positions/path and rename identifiers back for variant comparison."""
    return _normalize_value(copy.deepcopy(expected), inverse_renames or {})


def _apply_preserve(spec: Dict[str, Any], base_spec: Dict[str, Any],
                    flavor: int, variant_id: str) -> Dict[str, Any]:
    out = copy.deepcopy(spec)
    rule = PRESERVE_FLAVORS[flavor]
    old_ext = ".js" if out["language"] == "javascript" else ".cs"
    out["path"] = (f"a/variants/preserve_{flavor}/{out['group']}/"
                   f"{out['group']}_{out['index'] + 1:02d}_v{flavor}{old_ext}")
    if rule["rename"]:
        renames = dict(out.get("renames") or {})
        renames.update(PRESERVE_RENAME_POOLS[flavor % len(PRESERVE_RENAME_POOLS)])
        out["renames"] = renames
    if rule["comment"]:
        out["comments"] = list(out.get("comments") or []) + [
            f'preserved variant {flavor} "comment" // not code',
            "second comment line"]
        out["body_comments"] = list(out.get("body_comments") or []) + [
            f'body comment {flavor} "quoted"']
    # Every preservation variant shifts source layout at least by one line
    # (comment or blank line), so its coordinates must be recomputed.
    out["leading_blank_lines"] = int(out.get("leading_blank_lines") or 0) + 1
    if rule["newline"]:
        out["body_leading_blank_lines"] = int(out.get("body_leading_blank_lines") or 0) + 1
        out["class_blank_lines"] = int(out.get("class_blank_lines") or 0) + 1
        out["after_using_blank_lines"] = int(out.get("after_using_blank_lines") or 0) + 1
    if rule["crlf"]:
        out["crlf"] = True
    out["variant_role"] = "preserve"
    out["variant_of"] = base_spec["id"]
    out["family"] = base_spec["id"]
    out["id"] = variant_id
    out["logic"] = None
    return out


def generate_cases(seed: int) -> List[Dict[str, Any]]:
    """Generate the deterministic controlled set for ``seed``.

    Base programs: 16 foreach + 16 for + 16 while + 16 switch + 20 owner +
    16 combined/boundary + 20 JS regression = 120.  For each group five
    preservation variants and five logic-changing variants are added.
    """
    if int(seed) not in SEEDS:
        # Extra seeds are allowed for diagnostics, deterministic in themselves.
        pass
    seed = int(seed)
    base_specs = make_base_specs(seed)
    for spec in base_specs:
        spec["id"] = f"r3a-{seed}-{spec['group']}-{spec['index'] + 1:02d}"
        spec["family"] = spec["id"]
        spec["variant_role"] = "base"

    cases: List[Dict[str, Any]] = []
    base_by_group: Dict[str, List[Dict[str, Any]]] = {g: [] for g in GROUPS}
    for spec in base_specs:
        case, _ = _render_case_record(spec)
        cases.append(case)
        base_by_group[spec["group"]].append(spec)

    for group in GROUPS:
        # preservation variants
        for flavor, base_index in enumerate(PRESERVE_BASES[group]):
            base_spec = base_by_group[group][base_index]
            variant_id = f"{base_spec['id']}-p{flavor}"
            variant_spec = _apply_preserve(base_spec, base_spec, flavor, variant_id)
            case, _ = _render_case_record(variant_spec)
            cases.append(case)
        # logic-change variants
        for k, (base_index, logic) in enumerate(LOGIC_BASES[group]):
            base_spec = base_by_group[group][base_index]
            variant_id = f"{base_spec['id']}-l{k}"
            variant_spec = copy.deepcopy(base_spec)
            old_ext = ".js" if variant_spec["language"] == "javascript" else ".cs"
            variant_spec["path"] = (f"a/variants/logic_{k}/{group}/"
                                    f"{group}_{base_index + 1:02d}_l{k}{old_ext}")
            variant_spec["logic"] = logic
            variant_spec["variant_role"] = "logic"
            variant_spec["variant_of"] = base_spec["id"]
            variant_spec["family"] = base_spec["id"]
            variant_spec["id"] = variant_id
            case, _ = _render_case_record(variant_spec)
            cases.append(case)
    return cases


def split_cases(cases: Sequence[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """Return ``{"dev": [...], "holdout": [...]}`` by stable family hash."""
    dev, holdout = [], []
    for case in cases:
        family = case.get("family") or case.get("id")
        if _is_holdout(family):
            holdout.append(case)
        else:
            dev.append(case)
    return {"dev": dev, "holdout": holdout}
