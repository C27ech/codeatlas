"""Deterministic symbolic evaluation over the language-neutral IR.

The engine inlines known local functions, keeps opaque callbacks as effects with
unique result tokens, explores feasible branches, preserves guards and records
source-scoped reads/writes. It never runs or imports the analysed program and
never calls a language model.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from . import ANALYSIS_VERSION, RULES_VERSION
from . import conditions as _cond
from .ir import Expr, FunctionModel, ProgramModel, Span, Stmt, Target
from .polynomial import (
    PolyBudget, PolyError, PolyLimits, RESOURCE_REASONS, compare_polynomials,
    evaluate_polynomial, is_zero_polynomial, polynomial_equivalent as _canonical_equivalent,
    _terms as _canonical_terms,
)

import copy as _copy_mod


def _import_copy(value: Any) -> Any:
    return _copy_mod.deepcopy(value)


NUM, BOOL, RULE, OBJ, VOID = "num", "bool", "rule", "obj", "void"
BUILTINS = {"max", "min", "abs"}
MAX_PATHS = 64
MAX_EXEC = 30000
MAX_INLINE_DEPTH = 48


class AnalysisInputError(ValueError):
    """Invalid API usage such as binding an entry parameter to a non-rule."""


class EvalError(Exception):
    def __init__(self, message: str, span: Optional[Span] = None, kind: str = "unsupported"):
        super().__init__(message)
        self.message = message
        self.span = span
        self.kind = kind


@dataclass(frozen=True)
class Val:
    kind: str
    op: str
    value: Any = None
    args: Tuple["Val", ...] = ()
    meta: Tuple[Any, ...] = ()

    def __str__(self) -> str:
        if self.op == "literal":
            if self.value is None:
                return "void"
            if isinstance(self.value, bool):
                return "true" if self.value else "false"
            return str(self.value)
        if self.op in ("param", "fn", "result"):
            return str(self.value)
        if self.op == "field":
            if len(self.meta) >= 5 and self.meta[4] > 1:
                return f"{self.meta[2]}#v{self.meta[4]}"
            return str(self.meta[2]) if len(self.meta) >= 3 else f"field({self.value})"
        if self.op in ("+", "-", "*") and len(self.args) == 2:
            return f"({self.args[0]} {self.op} {self.args[1]})"
        if self.op == "unary" and self.args:
            if self.value == "-":
                return f"(-{self.args[0]})"
            if self.value == "not":
                return f"(!{self.args[0]})"
            return f"({self.value}{self.args[0]})"
        if self.op in ("max", "min", "abs"):
            return f"{self.op}({', '.join(str(a) for a in self.args)})"
        if self.op == "if" and len(self.args) == 3:
            return f"({self.args[0]} ? {self.args[1]} : {self.args[2]})"
        if self.op == "compare" and len(self.args) == 2:
            op = str(self.meta[0]) if self.meta else "=="
            return f"({self.args[0]} {op} {self.args[1]})"
        if self.op in ("==", "!=", "<", "<=", ">", ">=") and len(self.args) == 2:
            return f"({self.args[0]} {self.op} {self.args[1]})"
        if self.op in ("and", "or"):
            joiner = " && " if self.op == "and" else " || "
            return "(" + joiner.join(str(a) for a in self.args) + ")"
        if self.op == "unknown":
            return f"<unknown:{self.value}>"
        if self.args:
            return f"{self.op}({', '.join(str(a) for a in self.args)})"
        return str(self.value)


def lit(value: Any) -> Val:
    if isinstance(value, bool):
        return Val(BOOL, "literal", value)
    return Val(NUM, "literal", value)


def val_true() -> Val:
    return Val(BOOL, "literal", True)


def val_false() -> Val:
    return Val(BOOL, "literal", False)


def is_lit(v: Val, value: Any = None) -> bool:
    if v.op != "literal":
        return False
    return True if value is None else v.value == value


def is_zero(v: Val) -> bool:
    return v.op == "literal" and not isinstance(v.value, bool) and v.value == 0


def is_one(v: Val) -> bool:
    return v.op == "literal" and not isinstance(v.value, bool) and v.value == 1


def _poly_terms(val: Val, domain: str, atoms: Dict[Val, int]) -> Dict[Tuple[int, ...], int]:
    """Compatibility helper: bounded canonical terms using the caller's atom table.

    Internal callers that need to distinguish unsupported/over-budget from a
    true zero polynomial use :func:`compare_polynomials`; this legacy helper is
    retained for diagnostics and returns an empty table only for an actual zero.
    """
    if domain not in ("int", "u32"):
        return {}
    try:
        return _canonical_terms(val, domain, atoms, PolyBudget())
    except PolyError:
        return {}


def polynomial_equivalent(a: Val, b: Val, domain: str) -> bool:
    """Backward-compatible boolean: True only with a canonical equality proof."""
    return _canonical_equivalent(a, b, domain)


def _is_zero_poly(val: Val, domain: str) -> bool:
    return is_zero_polynomial(val, domain)


def polynomial_certificate(a: Any, b: Any, domain: str,
                           limits: Optional[PolyLimits] = None) -> Dict[str, Any]:
    """Structured equality certificate/unknown reason with bounded witness search."""
    return compare_polynomials(a, b, domain, limits=limits, search_witness=True).as_dict()


def verify_polynomial_witness(a: Any, b: Any, domain: str, bindings: Dict[str, int]) -> Optional[Dict[str, Any]]:
    """Independently evaluate a supplied concrete input in the product evaluator.

    Bindings must be strict integers in the declared domain (no bool/float/
    string coercion; u32 inputs are canonical unsigned representatives).
    Missing needed bindings or an input on which both sides are equal are not
    witnesses and return None.
    """
    if domain not in ("int", "u32") or not isinstance(bindings, dict):
        return None
    from .polynomial import _check_bindings
    if not _check_bindings(domain, bindings):
        return None
    lv = evaluate_polynomial(a, domain, bindings)
    rv = evaluate_polynomial(b, domain, bindings)
    if lv is None or rv is None or lv == rv:
        return None
    return {"bindings": dict(bindings), "left": lv, "right": rv}


def _shortest(a: Val, b: Val) -> Val:
    sa, sb = str(a), str(b)
    if len(sa) != len(sb):
        return a if len(sa) < len(sb) else b
    return a


@dataclass
class State:
    env: Dict[str, Val]
    env_types: Dict[str, str]
    heap: Dict[str, Val]
    guards: List[Tuple[Val, bool]] = field(default_factory=list)
    # Field locations whose current value may have been changed by an opaque call
    # after the last explicit read/write. A later explicit read clears the mark;
    # an F02 decrease claim cannot treat the stale heap value as the pre-store value.
    stale_locs: set = field(default_factory=set)
    # Per-path count of opaque calls. Field reads remember the epoch at which
    # they were captured, so an unused re-read cannot erase the historical
    # comparison basis of a value captured before an unknown call.
    unknown_epoch: int = 0
    # Known current field contents (separate from read-result versions).  A
    # literal written content can be returned by a subsequent read without
    # pretending the read did not create its own event/result identity.
    field_contents: Dict[str, Optional[Val]] = field(default_factory=dict)
    # Typed assumptions valid on this path (entry contracts, branch/assert
    # guards, call-site substitutions).  Raw legacy strings stay in guards /
    # session.assumptions for display; structured records are the only source
    # used to justify omitting a proven premise from a displayed condition.
    assumptions: List[Dict[str, Any]] = field(default_factory=list)

    # Share immutable event objects, never a sibling branch's event sequence.
    field_events: List[Dict[str, Any]] = field(default_factory=list)
    # Active parent chain of framework call events for this execution path.
    call_event_stack: List[str] = field(default_factory=list)
    # Concrete path prefixes at the last call join. Later events and assumptions
    # are common suffixes, appended lazily when the paths are needed.
    return_paths: Optional[List[Tuple[list, list, list]]] = None
    join_offsets: Tuple[int, int, int] = (0, 0, 0)

    def evidence_paths(self):
        if self.return_paths is None:
            yield self.field_events, self.assumptions, self.guards
            return
        e, a, g = self.join_offsets
        for events, assumptions, guards in self.return_paths:
            yield (events + self.field_events[e:], assumptions + self.assumptions[a:],
                   guards + self.guards[g:])

    def copy(self) -> "State":
        return State(dict(self.env), dict(self.env_types), dict(self.heap), list(self.guards),
                     set(self.stale_locs), int(self.unknown_epoch), dict(self.field_contents),
                     list(self.assumptions), list(self.field_events), list(self.call_event_stack),
                     self.return_paths, self.join_offsets)


@dataclass
class Session:
    program: ProgramModel
    entry: str
    domain: str
    modulus: Optional[int]
    effects: List[Dict[str, Any]] = field(default_factory=list)
    calls: List[Dict[str, Any]] = field(default_factory=list)
    reads: List[Dict[str, Any]] = field(default_factory=list)
    writes: List[Dict[str, Any]] = field(default_factory=list)
    branches: List[Dict[str, Any]] = field(default_factory=list)
    exceptions: List[Dict[str, Any]] = field(default_factory=list)
    unknowns: List[Dict[str, Any]] = field(default_factory=list)
    steps: List[str] = field(default_factory=list)
    rules_used: List[str] = field(default_factory=list)
    assumptions: List[str] = field(default_factory=list)
    structured_assumptions: List[Dict[str, Any]] = field(default_factory=list)
    call_events: List[Dict[str, Any]] = field(default_factory=list)
    proof_gaps: List[Dict[str, Any]] = field(default_factory=list)
    # Chronological field reads/writes/unknown interferences for temporal bases
    # (captured_read / pre_store_value / entry_exit). Internal Val refs are
    # consumed while building claims and are not serialized.
    field_events: List[Dict[str, Any]] = field(default_factory=list)
    counters: Dict[str, int] = field(default_factory=dict)
    read_seq: int = 0
    exec_count: int = 0

    def note(self, text: str, rule: Optional[str] = None) -> None:
        if text and text not in self.steps:
            self.steps.append(text)
        if rule and rule not in self.rules_used:
            self.rules_used.append(rule)

    def add_unknown(self, kind: str, message: str, span: Optional[Span]) -> None:
        item: Dict[str, Any] = {"kind": kind, "message": message, "span": span.to_dict() if span else None}
        if item not in self.unknowns:
            self.unknowns.append(item)


def _format_cond(v: Val) -> str:
    return str(v)


def _guard_strings(guards: Sequence[Tuple[Val, bool]]) -> List[str]:
    out: List[str] = []
    for test, expected in guards:
        s = _format_cond(test)
        text = s if expected else (s[1:] if s.startswith("!") else f"!{s}")
        if text not in out:
            out.append(text)
    return out


def _field_entity(program: ProgramModel, owner: str, field_name: str) -> Optional[str]:
    if owner and field_name:
        return f"field:{program.path}:{owner}.{field_name}"
    return None


def _arg_origins(program: ProgramModel, vals: Sequence[Val]) -> List[Optional[str]]:
    out: List[Optional[str]] = []
    for v in vals:
        if v.op == "field" and len(v.meta) >= 2:
            out.append(_field_entity(program, str(v.meta[0]), str(v.meta[1])))
        else:
            out.append(None)
    return out


def _expr_has_effectful_call(expr: Expr) -> bool:
    if expr.tag == "call":
        if expr.func is not None and expr.func.tag == "name" and expr.func.name in BUILTINS:
            return any(_expr_has_effectful_call(a) for a in expr.args)
        return True
    if expr.tag in ("binop", "compare", "boolop", "ifexp"):
        return any(_expr_has_effectful_call(a) for a in expr.args)
    if expr.tag == "unary":
        return any(_expr_has_effectful_call(a) for a in expr.args)
    if expr.tag == "let":
        return _expr_has_effectful_call(expr.args[0]) or _expr_has_effectful_call(expr.args[1])
    if expr.tag == "attr":
        return _expr_has_effectful_call(expr.args[0])
    return False


def _expr_text(expr: Expr) -> str:
    """Short human-readable spelling of an expression node for call labels."""
    if expr.tag == "name":
        return expr.name or "?"
    if expr.tag == "attr":
        return f"{_expr_text(expr.args[0])}.{expr.attr}" if expr.args else (expr.attr or "?")
    if expr.tag == "const":
        if isinstance(expr.value, bool):
            return "true" if expr.value else "false"
        return str(expr.value)
    if expr.tag == "call":
        name = _expr_text(expr.func) if expr.func else "?"
        return f"{name}({', '.join(_expr_text(a) for a in expr.args)})"
    if expr.tag == "binop":
        return f"({_expr_text(expr.args[0])} {expr.op} {_expr_text(expr.args[1])})"
    if expr.tag == "ifexp":
        return f"({_expr_text(expr.args[0])} ? {_expr_text(expr.args[1])} : {_expr_text(expr.args[2])})"
    return "<expr>"


class _Analyzer:
    def __init__(self, program: ProgramModel, entry: str, bindings: Optional[Dict[str, str]] = None,
                 alias_constraints: Optional[Dict[Any, str]] = None,
                 assertions_enabled: bool = True):
        self.program = program
        self.entry = entry
        self.assertions_enabled = bool(assertions_enabled)
        self.domain = program.domain
        self.modulus = 2 ** 32 if program.domain == "u32" else None
        self.session = Session(program=program, entry=entry, domain=program.domain, modulus=self.modulus)
        self.bindings = bindings or {}
        self.alias_constraints = alias_constraints or {}
        self.assumption_set = set()
        self.loc_versions: Dict[str, int] = {}
        self._callsite_ordinals: Dict[Tuple[Any, ...], int] = {}
        self._call_occurrences: Dict[Tuple[str, str], int] = {}
        self._call_event_counter: Dict[str, int] = {}
        self._field_event_counter = 0
        self._python_locals: Dict[str, set] = {}

    def _check_unbound_local(self, fn_name: str, name: str, span: Span) -> None:
        # Called only for names missing from the current path's environment.
        # Python binds assignment targets throughout the lexical function.
        if fn_name not in self._python_locals:
            fn, _ = self._function(fn_name)
            pending = list(fn.body) if fn and fn.language == 'python' else []
            names = set()
            while pending:
                stmt = pending.pop()
                if stmt.target and stmt.target.kind == 'name':
                    names.add(stmt.target.name)
                pending.extend(stmt.body)
                pending.extend(stmt.orelse)
            self._python_locals[fn_name] = names
        if name in self._python_locals[fn_name]:
            raise EvalError(f"未绑定的名称 {name}（局部赋值前读取）", span, "unbound_name")

    # ---------- assumptions ----------
    def add_assumption(self, text: str) -> None:
        text = text.strip()
        if text and text not in self.assumption_set:
            self.assumption_set.add(text)
            self.session.assumptions.append(text)

    def _function(self, name: str) -> Tuple[Optional[FunctionModel], Optional[str]]:
        """Resolve a local function or an explicitly imported function model."""
        fn = self.program.functions.get(name)
        if fn is not None:
            return fn, self.program.path
        imported = getattr(self.program, "imported_functions", None) or {}
        fn = imported.get(name)
        if fn is not None:
            return fn, (getattr(fn, "module_path", None) or self.program.path)
        return None, None

    def _fn_path(self, fn_name: str) -> str:
        fn, path = self._function(fn_name)
        return path or self.program.path

    def _explicit_import_binding(self, name: str) -> bool:
        """True when source explicitly imports this local name but no function
        model was resolved for it (it is NOT an unbound builtin)."""
        for imp in getattr(self.program, "imports", None) or []:
            if not isinstance(imp, dict):
                continue
            if imp.get("kind") == "from":
                local = imp.get("alias") or imp.get("name")
                if local == name:
                    return True
            elif imp.get("kind") == "import":
                module = str(imp.get("module") or "")
                local = imp.get("alias") or module.split(".")[0]
                if local == name:
                    return True
        return False

    # ---------- CA62-09 typed condition / assumption helpers ----------
    def _fn_entity_id(self, name: Optional[str] = None, path: Optional[str] = None) -> str:
        nm = name or self.entry
        return f"fn:{path or self._fn_path(nm)}:{nm}"

    def _param_binding(self, name: str, call_event_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        fn = self.program.functions.get(self.entry)
        if fn is None:
            return None
        for slot, p in enumerate(fn.params):
            if p.name == name:
                entry_id = self._fn_entity_id(self.entry)
                base = {"schema": _cond.BINDING_SCHEMA, "kind": "param", "name": name,
                        "type": "int" if p.kind == NUM else ("bool" if p.kind == BOOL else p.kind),
                        "entry": self.entry, "function_id": entry_id, "function": self.entry,
                        "path": self._fn_path(self.entry), "slot": slot,
                        "definition_span": fn.span.to_dict(), "call_instance": "entry"}
                if call_event_id:
                    base["call_event_id"] = call_event_id
                base["id"] = "binding:param:" + _cond._digest({k: v for k, v in base.items() if k != "id"})[:20]
                return base
        return None

    def _field_binding(self, val: Val, current_fn: Optional[str],
                       call_event_id: Optional[str] = None) -> Dict[str, Any]:
        meta = getattr(val, "meta", ()) or ()
        owner = str(meta[0]) if len(meta) > 0 else ""
        field = str(meta[1]) if len(meta) > 1 else ""
        display = str(meta[2]) if len(meta) > 2 else str(val)
        loc = str(val.value or (f"{display}" if display else ""))
        read_seq = meta[3] if len(meta) > 3 else None
        read_version = meta[4] if len(meta) > 4 else None
        epoch = meta[5] if len(meta) > 5 else None
        obj_id = loc.split(":", 1)[0] if ":" in loc else None
        fn_name = current_fn or self.entry
        base = {"schema": _cond.BINDING_SCHEMA, "kind": "field_read", "entry": self.entry,
                "function_id": self._fn_entity_id(fn_name), "function": fn_name,
                "path": self._fn_path(fn_name), "location": loc, "object_id": obj_id,
                "owner_type": owner, "field": field, "display": display,
                "read_seq": read_seq, "read_version": read_version, "epoch": epoch,
                "call_instance": "entry" if fn_name == self.entry else "inlined:" + fn_name}
        if call_event_id:
            base["call_event_id"] = call_event_id
        base["id"] = "binding:field:" + _cond._digest({k: v for k, v in base.items() if k != "id"})[:20]
        return base

    def _term_from_val(self, val: Val, label: Optional[str] = None,
                       current_fn: Optional[str] = None,
                       state: Optional[State] = None) -> Optional[Dict[str, Any]]:
        if val.op == "literal":
            if isinstance(val.value, (bool, int)):
                return _cond.term_const(val.value)
            return None
        event_id = (state.call_event_stack[-1]
                    if state is not None and getattr(state, "call_event_stack", None) else None)
        if val.op == "param":
            binding = self._param_binding(str(val.value), event_id)
            if binding is None:
                return None
            return _cond.term_ref(binding, label or ("参数 " + str(val.value)))
        if val.op == "field":
            binding = self._field_binding(val, current_fn, event_id)
            return _cond.term_ref(binding, label or binding.get("display") or "旧值")
        if val.op == "unary" and len(val.args) == 1:
            child = self._term_from_val(val.args[0], None, current_fn, state)
            if child is None:
                return None
            op = "-" if val.value == "-" else str(val.value)
            return _cond.term_unary(op, child)
        if val.op in ("+", "-", "*") and len(val.args) == 2:
            left = self._term_from_val(val.args[0], None, current_fn, state)
            right = self._term_from_val(val.args[1], None, current_fn, state)
            if left is None or right is None:
                return None
            return _cond.term_binary(val.op, left, right)
        return None

    def _condition_from_val(self, val: Val, current_fn: Optional[str] = None,
                            state: Optional[State] = None) -> Optional[Dict[str, Any]]:
        if val.op == "literal" and isinstance(val.value, bool):
            return _cond.bool_const(val.value)
        if val.op == "compare" and len(val.args) == 2:
            left = self._term_from_val(val.args[0], None, current_fn, state)
            right = self._term_from_val(val.args[1], None, current_fn, state)
            op = str(val.meta[0]) if val.meta else "=="
            if left is None or right is None:
                return None
            return _cond.annotate(_cond.compare(op, left, right))
        if val.op in ("==", "!=", "<", "<=", ">", ">=") and len(val.args) == 2:
            left = self._term_from_val(val.args[0], None, current_fn, state)
            right = self._term_from_val(val.args[1], None, current_fn, state)
            if left is None or right is None:
                return None
            return _cond.annotate(_cond.compare(val.op, left, right))
        if val.op == "unary" and val.value == "not" and val.args:
            child = self._condition_from_val(val.args[0], current_fn, state)
            return _cond.cond_not(child) if child is not None else None
        if val.op in ("and", "or") and val.args:
            parts = [self._condition_from_val(a, current_fn, state) for a in val.args]
            if all(x is not None for x in parts):
                joined = _cond.cond_and(parts) if val.op == "and" else _cond.cond_or(parts)
                return _cond.annotate(joined)
            return None
        term = self._term_from_val(val, None, current_fn, state)
        if term is not None:
            return _cond.annotate({"node": "truthy", "term": term})
        return None

    def _record_structured_assumption(self, state: State, record: Dict[str, Any]) -> None:
        if not isinstance(record, dict) or not record.get("id"):
            return
        if not any(a.get("id") == record["id"] for a in state.assumptions):
            state.assumptions.append(record)
        if not any(a.get("id") == record["id"] for a in self.session.structured_assumptions):
            self.session.structured_assumptions.append(record)

    def _init_entry_assumptions(self, state: State, fn: FunctionModel) -> None:
        entry_id = self._fn_entity_id(fn.name)

        def resolve(name: str) -> Optional[Dict[str, Any]]:
            if any(p.name == name for p in fn.params):
                binding = self._param_binding(name)
                if binding is not None:
                    return _cond.term_ref(binding, "参数 " + name)
            return None

        sources = [(note, "module_assume") for note in getattr(self.program, "assumptions", []) or []]
        sources += [(note, "entry_assume") for note in (fn.assumptions or [])]
        sources += [(pre, "entry_pre") for pre in (fn.preconditions or [])]
        for raw, source in sources:
            cond = _cond.parse_condition_text(raw, resolve)
            if cond is None:
                # An unparsed contract still limits applicability. Preserve
                # the obligation without using it to discharge any condition.
                cond = _cond.annotate({"node": "opaque", "text": raw})
            rec = _cond.assumption_record(
                cond, raw=raw, source=source, entry=self.entry, function_id=entry_id,
                function_name=fn.name, path=self._fn_path(fn.name), call_instance="entry",
                call_chain=[fn.name], source_span=fn.span.to_dict(), valid_from="entry")
            self._record_structured_assumption(state, rec)

    def _record_unmodeled_call_event(self, fn: FunctionModel, name: str, args: Sequence[Val],
                                     state: State, caller_fn: str, call_span: Optional[Span],
                                     callee_expr: Optional[str], stack: List[str],
                                     outcome: str, reason: str) -> Dict[str, Any]:
        """Keep the actually attempted call site/event for recursion/budget
        truncation even though no callee contract was inlined."""
        span_obj = call_span if call_span is not None else fn.span
        span_dict = span_obj.to_dict()
        caller_id = self._fn_entity_id(caller_fn)
        caller_path = self._fn_path(caller_fn)
        callsite_key = (caller_id, caller_path, span_dict.get("start_line"),
                        span_dict.get("start_col"), span_dict.get("end_line"),
                        span_dict.get("end_col"), callee_expr or name)
        node_ordinal = self._callsite_ordinals.get(callsite_key)
        if node_ordinal is None:
            node_ordinal = len([k for k in self._callsite_ordinals if k[0] == caller_id])
            self._callsite_ordinals[callsite_key] = node_ordinal
        callsite_id = "callsite:%s:%s:L%s:C%s-L%s:C%s:n%d:%s" % (
            caller_id, caller_path, span_dict.get("start_line"), span_dict.get("start_col"),
            span_dict.get("end_line"), span_dict.get("end_col"), node_ordinal,
            _cond._digest({"callee_expr": callee_expr or name})[:8])
        path_sig = _cond._digest({"guards": _guard_strings(state.guards),
                                  "assumptions": [a.get("id") for a in state.assumptions],
                                  "outcome": outcome})
        occ_key = (callsite_id, path_sig)
        path_occurrence = self._call_occurrences.get(occ_key, 0) + 1
        self._call_occurrences[occ_key] = path_occurrence
        parent_id = state.call_event_stack[-1] if state.call_event_stack else None
        target_fn_id = self._fn_entity_id(name, self._fn_path(name))
        chain_display = list(getattr(self, "_stack_now", []) or [caller_fn]) + [name]
        event_id = "callinvoke:" + _cond._digest({
            "entry": self.entry, "parent": parent_id, "callsite_id": callsite_id,
            "target": target_fn_id, "depth": len(stack), "path_occurrence": path_occurrence,
            "path_sig": path_sig, "outcome": outcome})[:24]
        parameter_slots = []
        for slot, (p, arg) in enumerate(zip(fn.params, args)):
            parameter_slots.append({
                "slot": slot, "callee_param": p.name, "callee_type": p.type_name or p.kind,
                "argument_term": self._term_from_val(arg, None, caller_fn, state),
                "argument_text": str(arg),
            })
        ev = {
            "schema": "ca62-call-event-1", "id": event_id,
            "entry": self.entry, "caller_fn": caller_fn, "caller_function_id": caller_id,
            "path": caller_path, "parent_call_event_id": parent_id, "depth": len(stack),
            "call_site": {
                "id": callsite_id, "function_id": caller_id, "function": caller_fn,
                "path": caller_path, "relative_path": caller_path,
                "start_line": span_dict.get("start_line"), "start_col": span_dict.get("start_col"),
                "end_line": span_dict.get("end_line"), "end_col": span_dict.get("end_col"),
                "span": span_dict, "node_ordinal": node_ordinal,
                "callee_expr": callee_expr or name,
            },
            "target_binding": {
                "kind": "function", "id": target_fn_id, "name": name,
                "path": self._fn_path(name), "definition_span": fn.span.to_dict(),
                "formal_slots": [{"slot": i, "name": p.name, "type": p.type_name or p.kind}
                                 for i, p in enumerate(fn.params)],
            },
            "display_chain": "->".join(chain_display), "call_chain": chain_display,
            "path_occurrence": path_occurrence, "call_occurrence": len(chain_display),
            "path_guards": _guard_strings(state.guards),
            "path_assumption_ids": [a.get("id") for a in state.assumptions],
            "parameter_slots": parameter_slots,
            "argument_terms": [slot["argument_term"] for slot in parameter_slots],
            "contract_assumption_ids": [], "outcome": outcome, "outcome_reason": reason,
        }
        self.session.call_events.append(ev)
        return ev

    def _call_contract_assumptions(self, fn: FunctionModel, name: str, args: Sequence[Val],
                                   current_fn: str, span: Optional[Span], state: State,
                                   call_event: Dict[str, Any]) -> List[Dict[str, Any]]:
        terms: Dict[str, Optional[Dict[str, Any]]] = {}
        for p, arg in zip(fn.params, args):
            terms[p.name] = self._term_from_val(arg, None, current_fn, state)

        def resolve(param_name: str) -> Optional[Dict[str, Any]]:
            return terms.get(param_name)

        chain = list(call_event.get("call_chain") or [])
        call_instance = str(call_event["id"])
        callee_id = self._fn_entity_id(name)
        event_slots = _import_copy(call_event.get("parameter_slots") or [])
        out: List[Dict[str, Any]] = []
        sources = [(pre, "call_pre") for pre in (fn.preconditions or [])] + \
                  [(note, "call_assume") for note in (fn.assumptions or [])]
        for idx, (raw, source) in enumerate(sources):
            cond = _cond.parse_condition_text(raw, resolve)
            if cond is None:
                cond = _cond.annotate({"node": "opaque", "text": raw})
            rec = _cond.assumption_record(
                cond, raw=raw, source=source, entry=self.entry, function_id=callee_id,
                function_name=name, path=self._fn_path(name), call_instance=call_instance,
                call_chain=chain, source_span=(span.to_dict() if span is not None else fn.span.to_dict()),
                valid_from="call")
            rec.update({
                "call_event_id": call_instance,
                "call_instance_display": str(call_event.get("display_chain") or "->".join(chain)),
                "display_chain": str(call_event.get("display_chain") or "->".join(chain)),
                "call_site_id": (call_event.get("call_site") or {}).get("id"),
                "parent_call_event_id": call_event.get("parent_call_event_id"),
                "target_binding": _import_copy(call_event.get("target_binding") or {}),
                "parameter_bindings": _import_copy(event_slots),
                "callee_premise_index": idx,
            })
            out.append(rec)
        return out

    @staticmethod
    def _relabel_term(term: Dict[str, Any], *, field_label: Optional[str] = None,
                      param_label: Optional[str] = None) -> Dict[str, Any]:
        out = copy.deepcopy(term) if False else __import__("copy").deepcopy(term)
        def walk(node: Any) -> None:
            if not isinstance(node, dict):
                return
            if node.get("node") == "ref":
                b = node.get("binding") or {}
                if b.get("kind") == "field_read" and field_label is not None:
                    node["label"] = field_label
                elif b.get("kind") == "param" and param_label is not None:
                    node["label"] = param_label
            for k in ("arg", "left", "right"):
                walk(node.get(k))
        walk(out)
        return out

    def _f02_condition_bundle(self, old_term_ir: Dict[str, Any], dec_term_ir: Dict[str, Any],
                              old_term_legacy: Dict[str, Any], dec_term_legacy: Dict[str, Any],
                              dec_text: str, dec_is_literal: bool, dec_literal: Any,
                              state_assumptions: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        """Build complete/displayed typed conditions for both F02 predicates."""
        c0 = _cond.term_const(0)
        entry_uncond_sources = {"entry_pre", "entry_assume", "module_assume"}
        uncond_all = [a for a in state_assumptions if a.get("source") in entry_uncond_sources]
        # Only supported typed unconditional assumptions can justify omitting a
        # displayed side-condition.  Opaque obligations remain registered in
        # state/snapshot (and block concrete evaluation), but do not erase a
        # valid simple premise.  Supported assumptions are combined as one
        # premise set: a jointly contradictory set must never justify omission.
        supported_uncond = [a for a in uncond_all
                            if isinstance(a.get("condition"), dict)
                            and a["condition"].get("node") != "opaque"]
        joint = (_cond.cond_and([a.get("condition") or {} for a in supported_uncond])
                 if supported_uncond else _cond.bool_const(True))
        joint_feasible = _cond.condition_feasibility(joint) if supported_uncond else True
        uncond = supported_uncond if joint_feasible is True else []

        def build(pred: str) -> Dict[str, Any]:
            if pred == "non_increasing":
                specs = [("old_lower_bound", ">=", old_term_ir, old_term_legacy, True),
                         ("decrement_lower_bound", ">=", dec_term_ir, dec_term_legacy, False)]
            else:
                specs = [("old_strict_positive", ">", old_term_ir, old_term_legacy, True),
                         ("decrement_strict_positive", ">", dec_term_ir, dec_term_legacy, False)]
            requirements: List[Dict[str, Any]] = []
            displayed_ir: List[Dict[str, Any]] = []
            full_ir: List[Dict[str, Any]] = []
            legacy: List[str] = []
            premises: List[Dict[str, Any]] = []
            for kind, op, term_ir, term_legacy, is_old in specs:
                atom_ir = _cond.annotate(_cond.compare(op, _import_copy(term_ir), _import_copy(c0)))
                atom_leg = _cond.annotate(_cond.compare(op, _import_copy(term_legacy), _import_copy(c0)))
                full_ir.append(atom_ir)
                covered: List[Dict[str, Any]] = []
                include = True
                if not is_old and dec_is_literal:
                    if pred == "non_increasing":
                        include = not (isinstance(dec_literal, int) and not isinstance(dec_literal, bool)
                                       and dec_literal >= 0)
                    else:
                        include = not (isinstance(dec_literal, int) and not isinstance(dec_literal, bool)
                                       and dec_literal > 0)
                elif not is_old:
                    for a in uncond:
                        if _cond.condition_entails(a.get("condition") or {}, atom_ir):
                            covered.append(a)
                    if covered:
                        include = False
                if include:
                    displayed_ir.append(atom_ir)
                    legacy.append(_cond.render_condition(atom_leg))
                for rec in covered:
                    if not any(x.get("id") == rec.get("id") for x in premises):
                        premises.append(rec)
                requirements.append({
                    "kind": kind, "condition": atom_ir,
                    "legacy_text": _cond.render_condition(atom_leg),
                    "shown": include,
                    "covered_by": [{"id": r.get("id"), "source": r.get("source"),
                                    "condition": r.get("condition"), "raw": r.get("raw")}
                                   for r in covered],
                })
            return {
                "full": _cond.annotate(_cond.cond_and(full_ir)),
                "displayed": _cond.annotate(_cond.cond_and(displayed_ir)),
                "legacy_texts": legacy, "requirements": requirements,
                "premises_used": premises,
            }
        return {"schema": "ca62-f02-conditions-1",
                "non_increasing": build("non_increasing"),
                "strict_decrease": build("strict_decrease"),
                "path_assumptions": __import__("copy").deepcopy(list(state_assumptions)),
                "full_condition_schema": _cond.CONDITION_SCHEMA}

    def _f02_terms_and_labels(self, old_val: Val, dec: Val, dec_text: str,
                              current_fn: Optional[str], blocked: bool,
                              state: Optional[State] = None) -> Dict[str, Any]:
        meta = getattr(old_val, "meta", ()) or ()
        field_name = str(meta[1]) if len(meta) > 1 else "字段"
        old_ir_label = ("读取时旧值" if blocked else "写前 " + field_name)
        old_ir = self._term_from_val(old_val, old_ir_label, current_fn, state)
        dec_ir = self._term_from_val(dec, None, current_fn, state)
        if old_ir is None or dec_ir is None:
            return {"supported": False}
        conflict = bool(dec.op == "param" and str(dec.value) in ("旧值", field_name, "t." + field_name))
        if conflict:
            old_legacy_label = "写前 " + field_name
            dec_legacy_label = "参数 " + str(dec.value)
        else:
            old_legacy_label = "读取时旧值" if blocked else "旧值"
            dec_legacy_label = dec_text if dec.op != "param" else str(dec.value)
        old_legacy = self._relabel_term(old_ir, field_label=old_legacy_label)
        dec_legacy = self._relabel_term(dec_ir, param_label=dec_legacy_label)
        return {"supported": True, "old_ir": old_ir, "dec_ir": dec_ir,
                "old_legacy": old_legacy, "dec_legacy": dec_legacy,
                "conflict": conflict, "old_legacy_label": old_legacy_label,
                "dec_legacy_label": dec_legacy_label, "field_name": field_name}

    # ---------- value helpers ----------
    def const(self, value: Any, span: Span) -> Val:
        if value is None:
            return Val(VOID, "literal", None)
        if isinstance(value, bool):
            return Val(BOOL, "literal", value)
        if isinstance(value, int):
            if self.modulus is not None:
                value = value % self.modulus
            return Val(NUM, "literal", value)
        raise EvalError(f"未建模的常量 {value!r}", span)

    def _next_field_val(self, base: Val, owner: str, field_name: str, display: str,
                        state: Optional[State] = None) -> Val:
        kind = NUM
        try:
            for f in self.program.types[owner].fields:
                if f.name == field_name:
                    kind = f.kind if f.kind in (NUM, BOOL) else NUM
                    break
        except KeyError:
            pass
        loc_key = f"{base.value}:{field_name}"
        self.session.read_seq += 1
        version = self.loc_versions.get(loc_key, 0) + 1
        self.loc_versions[loc_key] = version
        epoch = int(getattr(state, "unknown_epoch", 0)) if state is not None else 0
        return Val(kind, "field", loc_key, (base,),
                   (owner, field_name, display, self.session.read_seq, version, epoch))

    def _field_val(self, base: Val, owner: str, field_name: str, display: str,
                   state: Optional[State] = None) -> Val:
        # Backwards-compatible alias used by write registration; always creates a new version.
        return self._next_field_val(base, owner, field_name, display, state)

    @staticmethod
    def _f02_compared_field(rhs: Val, loc_key: str) -> Optional[Val]:
        """Return the field value actually compared inside max(0, left - d)."""
        if rhs.op != "max" or len(rhs.args) != 2:
            return None
        a, b = rhs.args
        other = b if a.op == "literal" and not isinstance(a.value, bool) and a.value == 0 else (
            a if b.op == "literal" and not isinstance(b.value, bool) and b.value == 0 else None)
        if other is None or other.op != "-" or len(other.args) != 2:
            return None
        left = other.args[0]
        if left.op == "field" and left.value == loc_key:
            return left
        return None

    @staticmethod
    def _field_read_epoch(val: Val) -> Optional[int]:
        if val.op == "field" and len(val.meta) > 5 and isinstance(val.meta[5], int):
            return int(val.meta[5])
        return None

    def _new_field_version(self, base: Val, owner: str, field_name: str, display: str,
                           state: Optional[State] = None) -> Val:
        return self._next_field_val(base, owner, field_name, display, state)

    def _lookup_field_kind(self, owner: str, field_name: str) -> Optional[str]:
        typ = self.program.types.get(owner)
        if typ is None:
            return None
        for f in typ.fields:
            if f.name == field_name:
                return f.kind
        return None

    # ---------- public analysis entry ----------
    def run(self) -> Dict[str, Any]:
        fn = self.program.functions.get(self.entry)
        if fn is None:
            raise AnalysisInputError(f"找不到入口函数 {self.entry}")
        # Entry assumptions are collected even when the function fails to analyze.
        for note in self.program.assumptions:
            self.add_assumption(note)
        for note in fn.assumptions:
            self.add_assumption(note)
        for pre in fn.preconditions:
            self.add_assumption(pre)
        try:
            if fn.parse_error:
                raise EvalError(fn.parse_error, fn.span, "unsupported_signature")
            if not self.bindings:
                pass
            args = self._entry_args(fn)
            # Optional explicit alias assumptions for this analysis run only.
            # Default is never distinct merely because parameter names differ.
            if self.alias_constraints:
                pidx = {p.name: i for i, p in enumerate(fn.params)}
                for pair, kind in self.alias_constraints.items():
                    names = list(pair) if isinstance(pair, (tuple, list)) else [x.strip() for x in str(pair).split(",")]
                    if len(names) != 2 or names[0] not in pidx or names[1] not in pidx:
                        raise AnalysisInputError(f"别名约束对象无效：{pair}")
                    if kind == "same":
                        i, j = pidx[names[0]], pidx[names[1]]
                        if args[i].kind != OBJ or args[j].kind != OBJ:
                            raise AnalysisInputError("same 约束只能用于对象参数")
                        args[j] = Val(OBJ, "obj", args[i].value, args[i].args, args[i].meta)
                        self.add_assumption(f"显式假设参数 {names[0]} 与 {names[1]} 指向同一对象（仅本次分析）")
                    elif kind == "distinct":
                        self.add_assumption(f"显式假设参数 {names[0]} 与 {names[1]} 指向相异对象（仅本次分析）")
                    else:
                        raise AnalysisInputError("alias constraint must be same/distinct")
            state = State({}, {}, {})
            self._init_entry_assumptions(state, fn)
            for param, value in zip(fn.params, args):
                state.env[param.name] = value
                if value.kind == OBJ:
                    state.env_types[param.name] = value.meta[0]
            for param, target in self.bindings.items():
                if param in [p.name for p in fn.params]:
                    pass
            result_val = self._invoke_named(fn.name, args, state, [], record_call=False)
            if not self.session.writes and not self.session.effects and not self.session.calls:
                pass
            return self._finish(fn, result_val, None)
        except EvalError as error:
            self.session.add_unknown(error.kind, error.message, error.span or fn.span)
            return self._finish(fn, None, error)
        except RecursionError:
            msg = "分析栈过深：递归或嵌套展开超过宿主限制，未把未完成当作已证"
            self.session.add_unknown("analysis_budget", msg, fn.span)
            return self._finish(fn, None, EvalError(msg, fn.span, "analysis_budget"))

    def _entry_args(self, fn: FunctionModel) -> List[Val]:
        param_names = {p.name for p in fn.params}
        for bname in self.bindings:
            if bname not in param_names:
                raise AnalysisInputError(f"绑定名称 {bname} 不是入口 {fn.name} 的参数")
        args: List[Val] = []
        for p in fn.params:
            if p.name in self.bindings:
                target = self.bindings[p.name]
                if p.kind != RULE:
                    raise AnalysisInputError(f"参数 {p.name} 不是 Rule 回调，不能绑定函数")
                if target not in self.program.functions:
                    raise AnalysisInputError(f"绑定的函数 {target} 不存在")
                tf = self.program.functions[target]
                if len(tf.params) != 1 or tf.params[0].kind != NUM or tf.return_kind != NUM:
                    raise AnalysisInputError(f"回调绑定 {target} 的签名不符合一元数值函数")
                self.add_assumption(f"假设入口参数 {p.name} 始终指向 {target}（仅本次分析）")
                args.append(Val(RULE, "fn", target))
            elif p.kind == RULE:
                args.append(Val(RULE, "param", p.name))
            elif p.kind == NUM:
                args.append(Val(NUM, "param", p.name))
            elif p.kind == BOOL:
                args.append(Val(BOOL, "param", p.name))
            elif p.kind == OBJ:
                args.append(Val(OBJ, "obj", p.name, (), (p.type_name,)))
            else:
                raise EvalError(f"参数 {p.name} 的类型 {p.type_name or '未知'} 不在建模范围内", fn.span, "unsupported_type")
        return args

    # ---------- expression evaluation ----------
    def eval_expr(self, expr: Expr, state: State, stack: List[str], current_fn: str) -> Val:
        self.session.exec_count += 1
        if self.session.exec_count > MAX_EXEC:
            raise EvalError("分析预算耗尽（表达式/语句步数超限），未完成部分保持未知", expr.span, "analysis_budget")
        tag = expr.tag
        if tag == "const":
            return self.const(expr.value, expr.span)
        if tag == "name":
            name = expr.name or ""
            if name in state.env:
                return state.env[name]
            self._check_unbound_local(current_fn, name, expr.span)
            resolved_fn, _resolved_path = self._function(name)
            if resolved_fn is not None:
                return Val(RULE, "fn", name)
            if name in ("True", "False", "None"):
                return {"True": val_true(), "False": val_false(), "None": Val(VOID, "literal", None)}[name]
            raise EvalError(f"未绑定的名称 {name}", expr.span, "unbound_name")
        if tag == "binop":
            left = self.eval_expr(expr.args[0], state, stack, current_fn)
            right = self.eval_expr(expr.args[1], state, stack, current_fn)
            return self.arithmetic(expr.op or "+", left, right, expr.span)
        if tag == "unary":
            val = self.eval_expr(expr.args[0], state, stack, current_fn)
            if expr.op == "-":
                if val.kind != NUM:
                    raise EvalError("一元负号需要数值", expr.span, "type_error")
                if val.op == "literal":
                    return self.const(-val.value, expr.span)
                if val.op == "unary" and val.value == "-":
                    return val.args[0]
                return Val(NUM, "unary", "-", (val,))
            if expr.op == "not":
                if val.kind not in (BOOL, NUM):
                    raise EvalError("逻辑非需要布尔值", expr.span, "type_error")
                if val.kind == BOOL and val.op == "literal":
                    return val_false() if val.value else val_true()
                if (val.kind == BOOL and val.op == "unary" and val.value == "not"
                        and val.args and val.args[0].kind == BOOL):
                    # Double negation restores a boolean operand only; a NUM
                    # operand was converted to truth (x != 0), never to x itself.
                    return val.args[0]
                if val.kind == NUM:
                    # Python `not <number>` yields bool; keep the truth relation
                    # explicit rather than returning the original number.
                    return Val(BOOL, "unary", "not", (val,))
                return Val(BOOL, "unary", "not", (val,))
            raise EvalError(f"未建模的一元运算 {expr.op}", expr.span)
        if tag == "compare":
            left = self.eval_expr(expr.args[0], state, stack, current_fn)
            right = self.eval_expr(expr.args[1], state, stack, current_fn)
            if left.kind not in (NUM, BOOL) or right.kind not in (NUM, BOOL):
                raise EvalError("比较需要数值或布尔值", expr.span, "type_error")
            if left.kind != right.kind:
                raise EvalError("比较两侧类型不同", expr.span, "type_error")
            if left.op == "literal" and right.op == "literal":
                op = expr.op or "=="
                lv, rv = left.value, right.value
                res = {"==": lv == rv, "!=": lv != rv, "<": lv < rv, "<=": lv <= rv,
                       ">": lv > rv, ">=": lv >= rv}.get(op)
                if res is None:
                    raise EvalError(f"未知比较 {op}", expr.span)
                self.session.note("常量比较折叠", "B01")
                return Val(BOOL, "literal", res)
            return Val(BOOL, "compare", None, (left, right), (expr.op or "==",))
        if tag == "boolop":
            if any(_expr_has_effectful_call(a) for a in expr.args):
                raise EvalError("短路布尔表达式中的调用尚未建模", expr.span, "short_circuit_effect")
            op = expr.op or "and"
            if op not in ("and", "or"):
                raise EvalError(f"未知布尔运算 {op}", expr.span)
            vals: List[Val] = []
            for idx, arg in enumerate(expr.args):
                v = self.eval_expr(arg, state, stack, current_fn)
                if v.kind not in (NUM, BOOL):
                    raise EvalError("布尔运算需要数值或布尔操作数", expr.span, "type_error")
                vals.append(v)
                if v.op == "literal":
                    truth = bool(v.value)
                    # Python and/or return the actual operand, not a coerced bool.
                    if op == "and" and not truth:
                        return v
                    if op == "or" and truth:
                        return v
                    continue
                # Unknown truth value: preserve this operand and every evaluated pure
                # operand after it. No constant equals the whole expression.
                rest = [self.eval_expr(a2, state, stack, current_fn) for a2 in expr.args[idx + 1:]]
                for r in rest:
                    if r.kind not in (NUM, BOOL):
                        raise EvalError("布尔运算需要数值或布尔操作数", expr.span, "type_error")
                kind = BOOL if all(x.kind == BOOL for x in [v] + rest) else NUM
                return Val(kind, op, None, tuple([v] + rest))
            if not vals:
                raise EvalError("布尔表达式缺少操作数", expr.span)
            # All operands were literals and none short-circuited: return the last one.
            return vals[-1]
        if tag == "ifexp":
            cond = self.eval_expr(expr.args[0], state, stack, current_fn)
            if cond.kind not in (BOOL, NUM):
                raise EvalError("条件需要布尔值或数值", expr.span, "type_error")
            if cond.op == "literal":
                chosen = expr.args[1] if bool(cond.value) else expr.args[2]
                return self.eval_expr(chosen, state.copy(), stack, current_fn)
            self.record_branch(cond, expr.args[0].span, state, current_fn, kind="ternary")
            yes_state = self.with_guard(state.copy(), cond, True, current_fn=current_fn,
                                        span=expr.span, source="ternary_guard")
            no_state = self.with_guard(state.copy(), cond, False, current_fn=current_fn,
                                       span=expr.span, source="ternary_guard")
            if yes_state is None or no_state is None:
                raise EvalError("三元条件在当前路径上不可满足", expr.span, "infeasible_branch")
            yes_val = self.eval_expr(expr.args[1], yes_state, stack, current_fn)
            no_val = self.eval_expr(expr.args[2], no_state, stack, current_fn)
            return self.make_if(cond, yes_val, no_val, expr.span)
        if tag == "call":
            return self.eval_call(expr, state, stack, current_fn)
        if tag == "attr":
            return self.eval_attr(expr, state, stack, current_fn, record=True)[0]
        if tag == "let":
            name = expr.name or ""
            value = self.eval_expr(expr.args[0], state, stack, current_fn)
            state.env[name] = value
            if value.kind == OBJ:
                state.env_types[name] = value.meta[0]
            return self.eval_expr(expr.args[1], state, stack, current_fn)
        if tag == "unknown":
            raise EvalError(f"未建模的表达式：{expr.reason or '未知操作'}", expr.span, "unsupported_expr")
        raise EvalError(f"未建模的表达式标签 {tag}", expr.span)

    def arithmetic(self, op: str, a: Val, b: Val, span: Span) -> Val:
        # Python bool is an int subtype in arithmetic, but a plain annotated
        # bool parameter stays outside the numeric proof domain in this M3
        # phase.  Only an explicit truth-conversion node produced by `not`
        # carries a numeric interpretation (e.g. `not not x`).
        if a.kind == BOOL and a.op == "unary" and a.value == "not":
            a = Val(NUM, "bool_as_int", None, (a,))
        if b.kind == BOOL and b.op == "unary" and b.value == "not":
            b = Val(NUM, "bool_as_int", None, (b,))
        if a.kind != NUM or b.kind != NUM:
            raise EvalError("算术运算需要两个普通整数", span, "type_error")
        if a.op == "literal" and b.op == "literal":
            x, y = a.value, b.value
            raw = {"+": x + y, "-": x - y, "*": x * y}[op]
            if self.modulus is not None:
                raw %= self.modulus
            self.session.note("常量折叠并按数值域取模" if self.modulus else "常量折叠", "B01")
            return Val(NUM, "literal", raw)
        if op == "+":
            if is_zero(b):
                self.session.note("消去加零", "B02")
                return a
            if is_zero(a):
                self.session.note("消去加零", "B02")
                return b
            if a == b:
                self.session.note("同一个值相加等于乘二", "B06")
                return Val(NUM, "*", None, (a, Val(NUM, "literal", 2)))
        elif op == "-":
            if a == b:
                self.session.note("同一个值相减等于零，保留取值动作", "B03")
                return Val(NUM, "literal", 0)
            if is_zero(b):
                self.session.note("消去减零", "B02")
                return a
            if is_zero(a):
                if b.op == "literal":
                    return self.const(-b.value, span)
                return Val(NUM, "unary", "-", (b,))
        elif op == "*":
            if is_zero(a) or is_zero(b):
                self.session.note("乘零只消去对值的依赖，保留求值中的未知调用", "B03")
                return Val(NUM, "literal", 0)
            if is_one(a):
                self.session.note("消去乘一", "B02")
                return b
            if is_one(b):
                self.session.note("消去乘一", "B02")
                return a
        return Val(NUM, op, None, (a, b))

    def _poly_outcome(self, a: Val, b: Val, *, record: bool = True):
        outcome = compare_polynomials(a, b, self.domain, search_witness=False)
        if record and outcome.status == "unknown" and outcome.reason in RESOURCE_REASONS:
            gap = {
                "kind": "polynomial_" + str(outcome.reason),
                "reason": outcome.reason,
                "message": outcome.message,
                "limits": dict(outcome.limits),
                "usage": dict(outcome.budget),
                "domain": outcome.domain,
            }
            if gap not in self.session.proof_gaps:
                self.session.proof_gaps.append(gap)
            self.session.note("多项式判等超出预算/不支持：%s；保留原分支与未决原因" % outcome.reason, "B09")
        return outcome

    def _poly_equal(self, a: Val, b: Val, *, record: bool = True) -> bool:
        return self._poly_outcome(a, b, record=record).status == "equal"

    def make_if(self, cond: Val, yes: Val, no: Val, span: Span) -> Val:
        if cond.op == "literal":
            chosen = yes if bool(cond.value) else no
            self.session.note("条件为常量，只保留可达分支的值", "B08")
            return chosen
        if yes == no:
            return yes
        if yes.kind != no.kind:
            raise EvalError("条件分支类型不同", span, "type_error")
        kind = yes.kind
        if kind == NUM and self._poly_equal(yes, no):
            chosen = _shortest(yes, no)
            self.session.note("两个分支在多项式规范形下相同，只投影数值并保留分支效果", "B09")
            return chosen
        return Val(kind, "if", None, (cond, yes, no))

    def _read_field(self, base: Val, owner: str, field_name: str, display: str,
                    loc_key: str, state: State, current_fn: str, line: int, col: int,
                    span: Optional[Dict[str, Any]] = None, record: bool = True) -> Val:
        """Unified field-read interface for ordinary reads and augmented-assignment LHS.

        Every call produces a fresh value/read result version and read event;
        reads never reuse a prior result's read identity, while the actual
        storage state is tracked separately by write events and version scans.
        """
        val = self._next_field_val(base, owner, field_name, display, state)
        state.heap[loc_key] = val
        was_stale = loc_key in state.stale_locs
        state.stale_locs.discard(loc_key)
        content = None if was_stale else state.field_contents.get(loc_key)
        # Reads keep a fresh value-version identity in formulas.  Direct field
        # returns materialize a known literal content in exec_return, where the
        # caller's observable result is unambiguous.
        result_val = val
        if not record:
            return result_val
        meta = getattr(val, "meta", ())
        self._record_field_event(state, {
            "kind": "read", "loc_key": loc_key, "display": display,
            "object_id": str(base.value), "owner_type": owner, "field": field_name,
            "read_seq": int(meta[3]) if len(meta) > 4 else None,
            "read_version": int(meta[4]) if len(meta) > 4 else None,
            "line": line, "col": col, "caller": current_fn,
            "epoch": int(state.unknown_epoch), "value": val,
            "path": self._fn_path(current_fn),
        })
        self.session.reads.append({
            "span": span if span is not None else {"start_line": line, "start_col": col,
                                                   "end_line": line, "end_col": col + 1,
                                                   "path": self._fn_path(current_fn)},
            "line": line, "col": col, "caller": current_fn, "entry": self.entry,
            "loc_key": loc_key, "display": display,
            "owner_type": owner, "field": field_name,
            "field_entity": _field_entity(self.program, owner, field_name),
            "value": str(val), "returned_value": str(result_val),
            "storage_value": str(content) if content is not None else None,
            "guards": _guard_strings(state.guards), "value_kind": result_val.kind,
        })
        return result_val

    def eval_attr(self, expr: Expr, state: State, stack: List[str], current_fn: str,
                  record: bool = True) -> Tuple[Val, Dict[str, Any]]:
        base = self.eval_expr(expr.args[0], state, stack, current_fn)
        if base.kind != OBJ:
            raise EvalError("属性读取需要具有已知类型的对象", expr.span, "unsupported_attr")
        owner = str(base.meta[0]) if base.meta else state.env_types.get(str(base.value), "")
        field_name = expr.attr or ""
        if not owner or self._lookup_field_kind(owner, field_name) is None:
            raise EvalError(f"对象类型 {owner or '未知'} 没有已声明字段 {field_name}", expr.span, "unknown_field")
        display = f"{base.value}.{field_name}"
        loc_key = f"{base.value}:{field_name}"
        # A new read is a new value version even without an intervening write;
        # only identical stable locals are reusable, not ambient storage reads.
        val = self._read_field(base, owner, field_name, display, loc_key, state, current_fn,
                               expr.span.start_line, expr.span.start_col,
                               expr.span.to_dict(), record=record)
        return val, {"base": base, "owner": owner, "field": field_name, "display": display, "loc_key": loc_key}

    # ---------- calls ----------
    def eval_call(self, expr: Expr, state: State, stack: List[str], current_fn: str) -> Val:
        func_expr = expr.func
        if func_expr is None:
            raise EvalError("调用缺少被调用表达式", expr.span, "type_error")
        # Scope before builtins: a local definition/import named max/min/abs shadows
        # the builtin. Only genuinely unbound builtins take the pure numeric path.
        resolved_before = None
        if func_expr.tag == "name" and func_expr.name not in state.env:
            self._check_unbound_local(current_fn, func_expr.name or "", func_expr.span)
            resolved_before, _rp = self._function(func_expr.name or "")
        # Built-in pure numeric helpers are modelled, not treated as external calls.
        if (func_expr.tag == "name" and func_expr.name in BUILTINS and func_expr.name not in state.env
                and resolved_before is None
                and not self._explicit_import_binding(func_expr.name or "")):
            return self.eval_builtin(func_expr.name or "", expr, state, stack, current_fn)
        # Unknown named functions (e.g. health_bar) are external opaque interfaces.
        if func_expr.tag == "name" and func_expr.name not in state.env and resolved_before is None:
            name = func_expr.name or "?"
            arg_vals = [self.eval_expr(a, state, stack, current_fn) for a in expr.args]
            reason = ("显式导入的同名函数未解析，不能当作内建 "
                      if self._explicit_import_binding(name) else "外部接口，实现与效果未提供")
            return self.opaque_call(name, name, arg_vals, state, expr.span, current_fn, stack,
                                    reason=reason, call_kind="external")
        if func_expr.tag == "attr":
            base_val = self.eval_expr(func_expr.args[0], state, stack, current_fn)
            arg_vals = [self.eval_expr(a, state, stack, current_fn) for a in expr.args]
            name = f"{base_val}.{func_expr.attr}"
            return self.opaque_call(name, name, arg_vals, state, expr.span, current_fn, stack,
                                    reason="方法调用尚未建模，作为外部未知调用保留", call_kind="external")
        target = self.eval_expr(func_expr, state, stack, current_fn)
        callee_expr = _expr_text(func_expr)
        arg_vals = [self.eval_expr(a, state, stack, current_fn) for a in expr.args]
        return self.invoke_target(target, arg_vals, callee_expr, state, expr.span, stack, current_fn,
                                  func_expr=func_expr)

    def eval_builtin(self, name: str, expr: Expr, state: State, stack: List[str], current_fn: str) -> Val:
        vals = [self.eval_expr(a, state, stack, current_fn) for a in expr.args]
        if name == "abs":
            if len(vals) != 1:
                raise EvalError("abs 需要 1 个数值实参", expr.span, "type_error")
            v = vals[0]
            if v.kind != NUM:
                raise EvalError("abs 需要数值", expr.span, "type_error")
            if v.op == "literal":
                return Val(NUM, "literal", abs(v.value))
            # Builtin integer identity: |−x| = |x| (x is a supported int).
            # This is NOT |−x| = x and does not assume x >= 0.
            if v.op == "unary" and v.value == "-" and len(v.args) == 1:
                v = v.args[0]
            # Nested absolute value is idempotent for integers.
            if v.op == "abs":
                return v
            return Val(NUM, "abs", None, (v,))
        if name in ("max", "min"):
            if len(vals) < 2:
                raise EvalError(f"{name} 至少需要 2 个数值实参", expr.span, "type_error")
            if any(v.kind != NUM for v in vals):
                raise EvalError(f"{name} 需要数值实参", expr.span, "type_error")
            if all(v.op == "literal" for v in vals):
                raw = max(v.value for v in vals) if name == "max" else min(v.value for v in vals)
                self.session.note("常量折叠", "B01")
                return Val(NUM, "literal", raw)
            if all(v == vals[0] for v in vals):
                return vals[0]
            return Val(NUM, name, None, tuple(vals))
        raise EvalError(f"未建模的内置函数 {name}", expr.span)

    def opaque_call(self, callee_name: str, callee_expr: str, arg_vals: List[Val], state: State,
                    span: Span, current_fn: str, stack: List[str], reason: str,
                    call_kind: str) -> Val:
        token = f"$r{len(self.session.effects) + 1}"
        when = _guard_strings(state.guards)
        arg_origins = _arg_origins(self.program, arg_vals)
        chain = list(stack) + [callee_name]
        self.session.calls.append({
            "callee_name": callee_name, "callee_expr": callee_expr, "caller": current_fn,
            "entry": self.entry, "line": span.start_line, "col": span.start_col,
            "span": span.to_dict(), "guards": when, "chain": chain, "args": [str(a) for a in arg_vals],
            "arg_origins": arg_origins, "resolved": False, "call_kind": call_kind,
            "target_closure": "open", "result": token, "effect": True,
            "op_key": f"{current_fn}:{span.start_line}:{span.start_col}:{callee_expr}",
            "reason": reason,
        })
        self.session.effects.append({
            "result": token, "call": f"{callee_expr}({', '.join(str(a) for a in arg_vals)})",
            "when": when, "reason": reason, "line": span.start_line, "col": span.start_col,
            "span": span.to_dict(), "caller": current_fn, "chain": list(stack) + [callee_expr],
            "callee": callee_name, "args": [str(a) for a in arg_vals],
        })
        # An unknown callback may write any field visible to it. Values already
        # read into heap are no longer proven to be the current pre-store value.
        state.stale_locs.update(state.heap.keys())
        state.stale_locs.update(state.field_contents.keys())
        for _lk in list(state.field_contents):
            state.field_contents[_lk] = None
        state.unknown_epoch = int(getattr(state, "unknown_epoch", 0)) + 1
        self._record_field_event(state, {
            "kind": "unknown", "loc_key": None, "display": None,
            "line": span.start_line, "col": span.start_col, "caller": current_fn,
            "epoch": int(state.unknown_epoch), "callee": callee_name,
            "path": self._fn_path(current_fn),
        })
        return Val(NUM, "result", token)

    def invoke_target(self, target: Val, args: List[Val], callee_expr: str, state: State,
                      span: Span, stack: List[str], current_fn: str,
                      func_expr: Optional[Expr] = None) -> Val:
        if target.kind != RULE:
            if target.kind == "unknown":
                raise EvalError(f"调用目标未确定：{target.value}", span, "unknown_target")
            raise EvalError(f"调用目标 {target} 不是函数", span, "type_error")
        if target.op == "if":
            cond, yes, no = target.args
            if cond.kind not in (BOOL, NUM):
                raise EvalError("函数选择条件类型不合法", span, "type_error")
            if cond.op == "literal":
                return self.invoke_target(yes if bool(cond.value) else no, args, callee_expr, state, span,
                                          stack, current_fn, func_expr)
            branch_span = func_expr.span if func_expr is not None else span
            self.record_branch(cond, branch_span, state, current_fn, kind="target")
            yes_state = self.with_guard(state.copy(), cond, True, current_fn=current_fn,
                                        span=branch_span, source="target_guard")
            no_state = self.with_guard(state.copy(), cond, False, current_fn=current_fn,
                                       span=branch_span, source="target_guard")
            if yes_state is None or no_state is None:
                raise EvalError("函数选择条件在当前路径上与已有前提矛盾", span, "infeasible_branch")
            yes_val = self.invoke_target(yes, args, callee_expr, yes_state, span, stack, current_fn, func_expr)
            no_val = self.invoke_target(no, args, callee_expr, no_state, span, stack, current_fn, func_expr)
            return self.make_if(cond, yes_val, no_val, span)
        if target.op == "fn":
            name = str(target.value)
            fn, target_path = self._function(name)
            if fn is None:
                return self.opaque_call(name, callee_expr, args, state, span, current_fn, stack,
                                        reason="目标函数不在当前输入中", call_kind="indirect")
            # stack holds the currently inlined caller chain; recursion is detected below in _invoke_named.
            if name in stack:
                self._record_unmodeled_call_event(fn, name, args, state, current_fn, span,
                                                  callee_expr, stack,
                                                  "recursive_call_opaque",
                                                  "递归调用，保留一次外部求值")
                return self.opaque_call(name, callee_expr, args, state, span, current_fn, stack,
                                        reason="递归调用，保留一次外部求值", call_kind="recursive")
            kind = "direct" if (func_expr is not None and func_expr.tag == "name" and func_expr.name == name) else "callback"
            # A callback parameter resolved by entry/inlining is still recorded as callback at source.
            if func_expr is not None and func_expr.tag == "name" and func_expr.name != name:
                # local variable or parameter name differing from target
                kind = "indirect"
                caller_fn, _cp = self._function(current_fn)
                caller_params = caller_fn.params if caller_fn is not None else []
                if func_expr.name in [p.name for p in caller_params if p.kind == RULE]:
                    kind = "callback"
            call_rec = self._record_call(name, callee_expr, current_fn, state, span, args,
                                         resolved=True, call_kind=kind, closure="closed",
                                         result=None, target_kind="local", target_path=target_path)
            if len(stack) + 1 > MAX_INLINE_DEPTH:
                self._record_unmodeled_call_event(fn, name, args, state, current_fn, span,
                                                  callee_expr, stack,
                                                  "inline_budget_exceeded",
                                                  "跨函数展开深度超过上限，未静默裁剪调用路径")
                raise EvalError("跨函数展开深度超过上限，未静默裁剪调用路径", span, "analysis_budget")
            result = self._invoke_named(name, args, state, stack, record_call=False,
                                        caller_fn=current_fn, call_span=span,
                                        callee_expr=callee_expr)
            call_rec["result"] = str(result)
            return result
        if target.op == "param":
            name = str(target.value)
            return self.opaque_call(name, callee_expr, args, state, span, current_fn, stack,
                                    reason="外部回调，目标与副作用未提供", call_kind="callback")
        if target.op == "result":
            raise EvalError("不透明的调用结果不能作为调用目标", span, "unknown_target")
        raise EvalError(f"未建模的调用目标 {target}", span, "unknown_target")

    def _record_call(self, name: str, callee_expr: str, current_fn: str, state: State, span: Span,
                     args: List[Val], resolved: bool, call_kind: str, closure: str,
                     result: Optional[str], target_kind: str,
                     target_path: Optional[str] = None) -> Dict[str, Any]:
        when = _guard_strings(state.guards)
        rec = {
            "callee_name": name, "callee_expr": callee_expr, "caller": current_fn,
            "entry": self.entry, "line": span.start_line, "col": span.start_col,
            "span": span.to_dict(), "guards": when,
            "chain": list(self._stack_now) + [name] if hasattr(self, "_stack_now") else [name],
            "args": [str(a) for a in args], "arg_origins": _arg_origins(self.program, args),
            "resolved": resolved, "call_kind": call_kind, "target_closure": closure,
            "result": result or "", "effect": False,
            "op_key": f"{current_fn}:{span.start_line}:{span.start_col}:{callee_expr}",
            "target_kind": target_kind, "target_path": target_path or self.program.path,
        }
        self.session.calls.append(rec)
        return rec

    def _invoke_named(self, name: str, args: List[Val], state: State, stack: List[str],
                      record_call: bool = False, caller_fn: Optional[str] = None,
                      call_span: Optional[Span] = None,
                      callee_expr: Optional[str] = None) -> Val:
        fn, _target_path = self._function(name)
        if fn is None:
            raise EvalError(f"找不到函数 {name}", None, "unknown_function")
        if len(args) != len(fn.params):
            raise EvalError(f"调用 {name} 的实参数量不匹配", fn.span, "type_error")
        if fn.parse_error:
            raise EvalError(f"{name}: {fn.parse_error}", fn.span, "unsupported_signature")
        for param, val in zip(fn.params, args):
            expected = param.kind
            if expected == NUM and val.kind != NUM:
                raise EvalError(f"调用 {name} 时参数 {param.name} 需要数值", fn.span, "type_error")
            if expected == BOOL and val.kind != BOOL:
                raise EvalError(f"调用 {name} 时参数 {param.name} 需要布尔值", fn.span, "type_error")
            if expected == RULE and val.kind != RULE:
                raise EvalError(f"调用 {name} 时参数 {param.name} 需要函数值", fn.span, "type_error")
            if expected == OBJ and val.kind != OBJ:
                raise EvalError(f"调用 {name} 时参数 {param.name} 需要对象", fn.span, "type_error")
        for pre in fn.preconditions:
            self.add_assumption(pre)
        for note in fn.assumptions:
            self.add_assumption(note)
        contract_records: List[Dict[str, Any]] = []
        call_event: Optional[Dict[str, Any]] = None
        if caller_fn is not None:
            span_obj = call_span if call_span is not None else fn.span
            span_dict = span_obj.to_dict()
            caller_id = self._fn_entity_id(caller_fn)
            caller_path = self._fn_path(caller_fn)
            callsite_key = (caller_id, caller_path, span_dict.get("start_line"),
                            span_dict.get("start_col"), span_dict.get("end_line"),
                            span_dict.get("end_col"), callee_expr or name)
            node_ordinal = self._callsite_ordinals.get(callsite_key)
            if node_ordinal is None:
                node_ordinal = len([k for k in self._callsite_ordinals if k[0] == caller_id])
                self._callsite_ordinals[callsite_key] = node_ordinal
            callsite_id = "callsite:%s:%s:L%s:C%s-L%s:C%s:n%d:%s" % (
                caller_id, caller_path, span_dict.get("start_line"), span_dict.get("start_col"),
                span_dict.get("end_line"), span_dict.get("end_col"), node_ordinal,
                _cond._digest({"callee_expr": callee_expr or name})[:8])
            path_sig = _cond._digest({"guards": _guard_strings(state.guards),
                                      "assumptions": [a.get("id") for a in state.assumptions]})
            occ_key = (callsite_id, path_sig)
            path_occurrence = self._call_occurrences.get(occ_key, 0) + 1
            self._call_occurrences[occ_key] = path_occurrence
            parent_id = state.call_event_stack[-1] if state.call_event_stack else None
            target_fn_id = self._fn_entity_id(name, self._fn_path(name))
            chain_display = list(getattr(self, "_stack_now", []) or [caller_fn]) + [name]
            event_id = "callinvoke:" + _cond._digest({
                "entry": self.entry, "parent": parent_id, "callsite_id": callsite_id,
                "target": target_fn_id, "depth": len(stack), "path_occurrence": path_occurrence,
                "path_sig": path_sig})[:24]
            parameter_slots = []
            for slot, (p, arg) in enumerate(zip(fn.params, args)):
                parameter_slots.append({
                    "slot": slot, "callee_param": p.name, "callee_type": p.type_name or p.kind,
                    "argument_term": self._term_from_val(arg, None, caller_fn, state),
                    "argument_text": str(arg),
                })
            call_event = {
                "schema": "ca62-call-event-1", "id": event_id,
                "entry": self.entry, "caller_fn": caller_fn, "caller_function_id": caller_id,
                "path": caller_path,
                "caller_definition": (self.program.functions.get(caller_fn).span.to_dict()
                                      if caller_fn in self.program.functions else None),
                "call_site": {
                    "id": callsite_id, "function_id": caller_id, "function": caller_fn,
                    "path": caller_path, "relative_path": caller_path,
                    "start_line": span_dict.get("start_line"), "start_col": span_dict.get("start_col"),
                    "end_line": span_dict.get("end_line"), "end_col": span_dict.get("end_col"),
                    "span": span_dict, "node_ordinal": node_ordinal,
                    "callee_expr": callee_expr or name,
                },
                "target_binding": {
                    "kind": "function", "id": target_fn_id, "name": name,
                    "path": self._fn_path(name), "definition_span": fn.span.to_dict(),
                    "formal_slots": [{"slot": i, "name": p.name, "type": p.type_name or p.kind}
                                     for i, p in enumerate(fn.params)],
                },
                "parent_call_event_id": parent_id, "depth": len(stack),
                "display_chain": "->".join(chain_display), "call_chain": chain_display,
                "path_occurrence": path_occurrence, "call_occurrence": len(chain_display),
                "path_guards": _guard_strings(state.guards),
                "path_assumption_ids": [a.get("id") for a in state.assumptions],
                "parameter_slots": parameter_slots,
                "argument_terms": [slot["argument_term"] for slot in parameter_slots],
                "contract_assumption_ids": [], "outcome": "inlined",
            }
            self.session.call_events.append(call_event)
            # Substitute the callee formal preconditions/assumptions with the
            # actual argument expressions and typed caller bindings.  These are
            # path assumptions after a normal return; raw display strings above
            # remain audit text and are never used as proof identities.
            contract_records = self._call_contract_assumptions(
                fn, name, args, caller_fn, call_span, state, call_event)
            call_event["contract_assumption_ids"] = [rec["id"] for rec in contract_records]
            for rec in contract_records:
                if not any(a.get("id") == rec["id"] for a in self.session.structured_assumptions):
                    self.session.structured_assumptions.append(rec)
        local_env = {p.name: v for p, v in zip(fn.params, args)}
        local_types = {p.name: v.meta[0] for p, v in zip(fn.params, args) if v.kind == OBJ}
        first_callee_event = len(self.session.field_events)
        callee_state = State(local_env, local_types, state.heap, list(state.guards),
                             set(state.stale_locs), int(state.unknown_epoch), state.field_contents,
                             list(state.assumptions) + list(contract_records), list(state.field_events),
                             list(state.call_event_stack) + ([call_event["id"]] if call_event else []),
                             state.return_paths, state.join_offsets)
        local_returns: List[Dict[str, Any]] = []
        new_stack = list(stack) + [name]
        old_stack = getattr(self, "_stack_now", None)
        self._stack_now = new_stack
        try:
            rest = self.exec_block(fn.body, [callee_state], new_stack, name, local_returns)
        finally:
            self._stack_now = old_stack
        if rest:
            if fn.return_kind == VOID:
                for st in rest:
                    local_returns.append({"value": Val(VOID, "literal", None), "guards": tuple(st.guards), "span": fn.span, "state": st})
            else:
                raise EvalError(f"{name} 存在未返回值就结束的正常路径", fn.span, "missing_return")
        if not local_returns:
            raise EvalError(f"{name} 没有正常返回路径（仅异常或不可达）", fn.span, "no_normal_return")
        # The caller still has one state. Keep all possible callee writes
        # as barriers until a path-sensitive return summary is available.
        callee_events = self.session.field_events[first_callee_event:]
        # A possible write is a barrier, not necessarily a provider. Never
        # select the last traversed sibling as the caller's definite value.
        ret_states = [r.get("state") for r in local_returns if isinstance(r.get("state"), State)]
        if caller_fn is not None and any(e['kind'] == 'write' for e in callee_events):
            definite = {e['event_id'] for e in callee_events if e['kind'] == 'write'}
            if len(ret_states) != len(local_returns):
                definite.clear()
            for st in ret_states:
                definite.intersection_update(e['event_id'] for e in st.field_events
                                             if not e.get('possible_only'))
            callee_events = [dict(e, possible_only=True)
                             if e['kind'] == 'write' and e['event_id'] not in definite else e
                             for e in callee_events]
        state.field_events.extend(callee_events)
        # Propagate merged effect state (stale locations + unknown-call epoch) back
        # into the caller. Heap is shared; local env bindings are not leaked.
        if ret_states:
            union_stale: set = set()
            max_epoch = int(state.unknown_epoch)
            for rst in ret_states:
                union_stale |= set(rst.stale_locs)
                max_epoch = max(max_epoch, int(rst.unknown_epoch))
            state.stale_locs |= union_stale
            state.unknown_epoch = max_epoch
        for rec in contract_records:
            self._record_structured_assumption(state, rec)
        if caller_fn is not None:
            paths = []
            for exit_state in ret_states:
                for events, assumptions, guards in exit_state.evidence_paths():
                    if len(paths) >= MAX_PATHS:
                        raise EvalError('跨调用路径合并超过预算', fn.span, 'analysis_budget')
                    paths.append((list(events), list(assumptions), list(guards)))
            if len(paths) == 1:
                # Even a straight-line helper may have its own nested obligations.
                for rec in paths[0][1]:
                    self._record_structured_assumption(state, rec)
            if len(paths) > 1 or (paths and paths[0][0] != state.field_events):
                state.return_paths = paths
                state.join_offsets = len(state.field_events), len(state.assumptions), len(state.guards)
        return self.merge_returns(local_returns)

    def merge_returns(self, returns: List[Dict[str, Any]]) -> Val:
        vals = [r["value"] for r in returns]
        if not vals:
            raise EvalError("没有可合并的返回值", None, "no_return")
        # Remove a common guard prefix shared by every return path.
        guards = [list(r["guards"]) for r in returns]
        prefix: List[Tuple[Val, bool]] = []
        if all(guards):
            for idx in range(min(len(g) for g in guards)):
                first = guards[0][idx]
                if all(g[idx] == first for g in guards):
                    prefix.append(first)
                else:
                    break
        trimmed = [g[len(prefix):] for g in guards]
        vals_unique: List[Val] = []
        for v in vals:
            if not any(v == u for u in vals_unique):
                vals_unique.append(v)
        if len(vals_unique) == 1:
            if len(set(str(v) for v in vals)) > 1:
                self.session.note("多个返回路径得到相同值", "B09")
            return vals_unique[0]
        # All numeric values equivalent under the selected domain.
        if all(v.kind == NUM for v in vals) and all(self._poly_equal(vals[0], v) for v in vals[1:]):
            chosen = min(vals, key=lambda v: (len(str(v)), str(v)))
            self.session.note("多条返回路径在多项式规范形下相同，只投影数值并保留分支效果", "B09")
            return chosen
        if len(returns) == 2:
            g0, g1 = trimmed[0], trimmed[1]
            if len(g0) == 1 and len(g1) == 1 and g0[0][0] == g1[0][0] and g0[0][1] != g1[0][1]:
                cond = g0[0][0]
                if g0[0][1]:
                    return self.make_if(cond, vals[0], vals[1], returns[0]["span"])
                return self.make_if(cond, vals[1], vals[0], returns[1]["span"])
        # Choose the last return with empty relative guards as fallback; otherwise build
        # a nested conditional for each earlier path. Conditions are simplified only by
        # the exact guard values recorded on that path.
        acc = vals[-1]
        for idx in range(len(returns) - 2, -1, -1):
            cond = self.guards_condition(trimmed[idx])
            if cond is None:
                continue
            acc = self.make_if(cond, vals[idx], acc, returns[idx]["span"])
        return acc

    def guards_condition(self, guards: Sequence[Tuple[Val, bool]]) -> Optional[Val]:
        if not guards:
            return None
        parts: List[Val] = []
        for test, expected in guards:
            if expected:
                parts.append(test)
            else:
                parts.append(Val(BOOL, "unary", "not", (test,)))
        if len(parts) == 1:
            return parts[0]
        return Val(BOOL, "and", None, tuple(parts))

    # ---------- branches & execution ----------
    def with_guard(self, state: State, test: Val, expected: bool, *,
                   current_fn: Optional[str] = None, span: Optional[Span] = None,
                   source: str = "branch_guard") -> Optional[State]:
        if test.op == "literal":
            if bool(test.value) == expected:
                return state
            return None
        for old_test, old_expected in state.guards:
            if old_test == test and old_expected != expected:
                return None
        state.guards.append((test, expected))
        fn_name = current_fn or self.entry
        cond = self._condition_from_val(test, fn_name, state)
        if cond is None:
            cond = _cond.annotate({'node': 'opaque', 'text': str(test)})
        if cond is not None:
            if not expected:
                cond = _cond.cond_not(cond)
            cond = _cond.annotate(cond)
            chain = list(getattr(self, "_stack_now", []) or [fn_name])
            event_id = state.call_event_stack[-1] if state.call_event_stack else None
            rec = _cond.assumption_record(
                cond, raw=str(test) if expected else "not (" + str(test) + ")",
                source=source, entry=self.entry, function_id=self._fn_entity_id(fn_name),
                function_name=fn_name, path=self._fn_path(fn_name),
                call_instance=event_id or "->".join(chain), call_chain=chain,
                source_span=(span.to_dict() if span is not None else None), valid_from="path")
            rec["call_event_id"] = event_id
            if event_id:
                rec["call_instance_display"] = "->".join(chain)
            self._record_structured_assumption(state, rec)
        return state

    def record_branch(self, cond: Val, span: Span, state: State, current_fn: str, kind: str = "if") -> None:
        self.session.branches.append({
            "span": span.to_dict(), "line": span.start_line, "col": span.start_col,
            "caller": current_fn, "entry": self.entry, "test": str(cond),
            "guards": _guard_strings(state.guards), "kind": kind,
            "op_key": f"{current_fn}:{span.start_line}:{span.start_col}:branch",
        })

    def exec_block(self, stmts: Sequence[Stmt], states: List[State], stack: List[str],
                   current_fn: str, frame_returns: List[Dict[str, Any]]) -> List[State]:
        current = states
        for stmt in stmts:
            if not current:
                break
            nxt: List[State] = []
            for st in current:
                nxt.extend(self.exec_stmt(stmt, st, stack, current_fn, frame_returns))
            current = nxt
            if len(current) > MAX_PATHS:
                raise EvalError(f"条件分叉超过 {MAX_PATHS} 条路径；未合并未知路径，标记为未完成分析",
                                stmt.span, "analysis_budget")
        return current

    def exec_stmt(self, stmt: Stmt, state: State, stack: List[str], current_fn: str,
                  frame_returns: List[Dict[str, Any]]) -> List[State]:
        self.session.exec_count += 1
        if self.session.exec_count > MAX_EXEC:
            raise EvalError("分析预算耗尽（语句步数超限）", stmt.span, "analysis_budget")
        tag = stmt.tag
        if tag == "nop":
            return [state]
        if tag == "block":
            return self.exec_block(stmt.body, [state], stack, current_fn, frame_returns)
        if tag == "unsupported":
            raise EvalError(stmt.reason or "未建模的语句", stmt.span, "unsupported_stmt")
        if tag == "loop":
            raise EvalError(stmt.reason or "循环尚未建模", stmt.span, "unsupported_loop")
        if tag == "assign":
            return [self.exec_assign(stmt, state, stack, current_fn)]
        if tag == "augassign":
            return [self.exec_augassign(stmt, state, stack, current_fn)]
        if tag == "return":
            val = self.eval_expr(stmt.value, state, stack, current_fn) if stmt.value is not None else Val(VOID, "literal", None)
            # A direct `return obj.field` can materialize known literal current
            # content (actual provider write), while reads used in formulas keep
            # their fresh field value-version identity.
            if stmt.value is not None and getattr(stmt.value, "tag", None) == "attr" and val.op == "field":
                loc = str(val.value)
                content = state.field_contents.get(loc) if loc not in state.stale_locs else None
                if content is not None and content.op == "literal":
                    val = content
            frame_returns.append({"value": val, "guards": tuple(state.guards), "span": stmt.span,
                                  "state": state})
            return []
        if tag == "expr":
            if stmt.value is not None:
                self.eval_expr(stmt.value, state, stack, current_fn)
            return [state]
        if tag == "if":
            test = self.eval_expr(stmt.test, state, stack, current_fn) if stmt.test is not None else val_false()
            if test.kind not in (BOOL, NUM):
                raise EvalError("if 条件需要布尔值或数值", stmt.test.span if stmt.test else stmt.span, "type_error")
            test_span = stmt.test.span if stmt.test is not None else stmt.span
            if test.op == "literal":
                self.session.note("条件为常量，只执行可达分支", "B08")
                branch = stmt.body if bool(test.value) else stmt.orelse
                return self.exec_block(branch, [state], stack, current_fn, frame_returns)
            self.record_branch(test, test_span, state, current_fn, kind="if")
            out: List[State] = []
            yes_state = self.with_guard(state.copy(), test, True, current_fn=current_fn,
                                        span=test_span, source="if_guard")
            no_state = self.with_guard(state.copy(), test, False, current_fn=current_fn,
                                       span=test_span, source="if_guard")
            if yes_state is not None:
                out.extend(self.exec_block(stmt.body, [yes_state], stack, current_fn, frame_returns))
            if no_state is not None:
                out.extend(self.exec_block(stmt.orelse, [no_state], stack, current_fn, frame_returns))
            return out
        if tag == "assert":
            if not self.assertions_enabled:
                # Disabled assertions neither filter paths nor become premises.
                return [state]
            test = self.eval_expr(stmt.test, state, stack, current_fn) if stmt.test is not None else val_false()
            if test.kind not in (BOOL, NUM):
                raise EvalError("assert 条件需要布尔值或数值", stmt.span, "type_error")
            self.add_assumption(f"断言 {test} 成立（正常返回前提）")
            if test.op == "literal":
                if bool(test.value):
                    return [state]
                raise EvalError("断言恒假，不存在正常返回路径", stmt.span, "assert_false")
            nxt = self.with_guard(state, test, True, current_fn=current_fn,
                                  span=stmt.span, source="assert_guard")
            return [nxt] if nxt is not None else []
        if tag == "raise":
            self.session.exceptions.append({
                "span": stmt.span.to_dict(), "line": stmt.span.start_line,
                "caller": current_fn, "entry": self.entry,
                "guards": _guard_strings(state.guards), "message": stmt.reason or "显式抛出异常",
            })
            return []
        raise EvalError(f"未建模的语句标签 {tag}", stmt.span, "unsupported_stmt")

    def _assign_name(self, state: State, name: str, val: Val) -> None:
        state.env[name] = val
        if val.kind == OBJ and val.meta:
            state.env_types[name] = str(val.meta[0])
        else:
            state.env_types.pop(name, None)

    @staticmethod
    def _field_meta(val: Any) -> Optional[Tuple[Any, ...]]:
        if getattr(val, "op", None) == "field" and getattr(val, "meta", None):
            return tuple(val.meta)
        return None

    @staticmethod
    def _meta_version(meta: Optional[Tuple[Any, ...]]) -> Optional[int]:
        return int(meta[4]) if meta and len(meta) > 4 and isinstance(meta[4], int) else None

    @staticmethod
    def _meta_read_seq(meta: Optional[Tuple[Any, ...]]) -> Optional[int]:
        return int(meta[3]) if meta and len(meta) > 3 and isinstance(meta[3], int) else None

    def _record_field_event(self, state: State, event: Dict[str, Any]) -> None:
        if not event.get("event_id"):
            self._field_event_counter += 1
            event["event_id"] = "fieldevent:%s:%06d" % (self.entry, self._field_event_counter)
        self.session.field_events.append(event)
        state.field_events.append(event)

    def _possible_alias_write_after_read(self, state: State, compared: Val, object_id: str, owner: str,
                                         field_name: str) -> bool:
        """True if a prior write to the same owner/field went through another
        object identity after the formula's read was captured.  We have no
        general alias proof, so a different object parameter of the same type
        is treated as a possible alias until proven distinct."""
        meta = self._field_meta(compared)
        if meta is None:
            return False
        read_seq = self._meta_read_seq(meta)
        events = state.field_events
        read_idx = None
        for idx, ev in enumerate(events):
            if (ev.get("kind") == "read" and ev.get("loc_key") == compared.value
                    and ev.get("read_seq") == read_seq
                    and ev.get("object_id") == object_id):
                read_idx = idx
                break
        if read_idx is None:
            return False
        for ev in events[read_idx + 1:]:
            if (ev.get("kind") == "write" and ev.get("owner_type") == owner
                    and ev.get("field") == field_name
                    and ev.get("object_id") not in (None, object_id)):
                return True
        return False

    def _write_after_read(self, state: State, compared: Optional[Val], loc_key: str, owner: str,
                          field_name: str) -> Optional[bool]:
        """Whether an actual field write occurred after the formula's captured read.

        Reads are value-result events, not storage changes: two independent reads
        of an unchanged field must not look like an intervening write.  Returns
        None when the read event cannot be located (caller falls back to metadata).
        """
        if compared is None:
            return False
        events = state.field_events
        ridx = None
        for i, ev in enumerate(events):
            if (ev.get("kind") == "read" and ev.get("loc_key") == loc_key
                    and ev.get("value") is compared):
                ridx = i
                break
        if ridx is None:
            return None
        for ev in events[ridx + 1:]:
            if ev.get("kind") == "write" and (
                    ev.get("loc_key") == loc_key
                    or (ev.get("owner_type") == owner and ev.get("field") == field_name)):
                return True
        return False

    def exec_assign(self, stmt: Stmt, state: State, stack: List[str], current_fn: str) -> State:
        target = stmt.target
        if target is None or stmt.value is None:
            raise EvalError("赋值缺少目标或值", stmt.span)
        rhs = self.eval_expr(stmt.value, state, stack, current_fn)
        if target.kind == "name":
            self._assign_name(state, target.name or "", rhs)
            return state
        if target.kind == "field":
            base_name = target.base or ""
            base_val = state.env.get(base_name)
            if base_val is None or base_val.kind != OBJ:
                raise EvalError(f"字段赋值基对象 {base_name} 不是已知对象", stmt.span, "unsupported_assign")
            owner = str(base_val.meta[0]) if base_val.meta else state.env_types.get(base_name, "")
            field_name = target.field or ""
            if self._lookup_field_kind(owner, field_name) is None:
                raise EvalError(f"对象类型 {owner or '未知'} 没有已声明字段 {field_name}", stmt.span, "unknown_field")
            # Object identity is carried by the OBJ value (t and an alias u=t
            # share the same value), so writes through aliases hit the same
            # field location; syntax variable names are display only.
            obj_id = str(base_val.value) if base_val.value not in (None, "") else base_name
            display = f"{base_name}.{field_name}"
            loc_key = f"{obj_id}:{field_name}"
            old_val = state.heap.get(loc_key)
            if old_val is None or old_val.op != "field":
                old_val = self._field_val(base_val, owner, field_name, display, state)
            compared = self._f02_compared_field(rhs, loc_key)
            f02_old = compared if compared is not None else old_val
            basis_epoch = self._field_read_epoch(f02_old)
            intervening_unknown = (loc_key in state.stale_locs
                                   or (basis_epoch is not None and basis_epoch < int(state.unknown_epoch)))
            # Version validation: F02 may only derive pre_store_value when the
            # formula's read is still the current pre-write value version.  An
            # explicit overwrite (or possible alias overwrite) invalidates that
            # equality while leaving the historical captured-read comparison.
            compared_meta = self._field_meta(compared) if compared is not None else None
            old_meta = self._field_meta(old_val)
            write_after = self._write_after_read(
                state, compared if compared is not None else old_val, loc_key, owner, field_name)
            if write_after is None:
                version_mismatch = bool(compared is not None and compared_meta != old_meta)
            else:
                version_mismatch = bool(write_after)
            possible_alias_before = self._possible_alias_write_after_read(
                state, compared if compared is not None else old_val, obj_id, owner, field_name)
            if possible_alias_before:
                version_mismatch = True
            intervening_write = bool(version_mismatch)
            read_version = self._meta_version(compared_meta if compared is not None else old_meta)
            pre_write_version = self._meta_version(old_meta)
            # Create the post-write version before emitting the event so the
            # event can record both pre- and post-write version identities.
            new_field_val = self._new_field_version(base_val, owner, field_name, display, state)
            post_write_version = self._meta_version(self._field_meta(new_field_val))
            write_record = {
                "span": stmt.span.to_dict(), "line": stmt.span.start_line, "col": stmt.span.start_col,
                "target_span": target.span.to_dict(),
                "caller": current_fn, "entry": self.entry, "loc_key": loc_key,
                "object_id": obj_id, "display": display, "owner_type": owner, "field": field_name,
                "field_entity": _field_entity(self.program, owner, field_name),
                "old_value": str(old_val), "new_value": str(rhs),
                "read_version": read_version, "pre_write_version": pre_write_version,
                "post_write_version": post_write_version,
                "guards": _guard_strings(state.guards), "effect": True,
            }
            f02 = self.detect_f02(f02_old, rhs, state, stmt.span,
                                  intervening_unknown=intervening_unknown,
                                  intervening_write=intervening_write,
                                  current_fn=current_fn)
            if f02:
                f02.update({
                    "location": loc_key, "object_id": obj_id, "owner_type": owner,
                    "field": field_name, "source_line": stmt.span.start_line,
                    "source_col": stmt.span.start_col,
                    "read_version": read_version, "pre_write_version": pre_write_version,
                    "post_write_version": post_write_version,
                    "read_seq": self._meta_read_seq(compared_meta if compared is not None else old_meta),
                    "version_match": not version_mismatch,
                    "possible_alias_before": possible_alias_before,
                })
                write_record["f02"] = f02
                self.session.note("识别下界为零的钳位扣减（F02 模式）；严格下降须满足相应条件", "F02")
            self._record_field_event(state, {
                "kind": "write", "loc_key": loc_key, "display": display,
                "object_id": obj_id, "owner_type": owner, "field": field_name,
                "line": stmt.span.start_line, "col": stmt.span.start_col,
                "caller": current_fn, "epoch": int(state.unknown_epoch),
                "read_version": read_version, "pre_write_version": pre_write_version,
                "post_write_version": post_write_version,
                "read_seq": self._meta_read_seq(compared_meta if compared is not None else old_meta),
                "f02": f02, "f02_old": f02_old, "old_value": old_val, "rhs": rhs,
                "path": self._fn_path(current_fn),
            })
            self.session.writes.append(write_record)
            state.heap[loc_key] = new_field_val
            state.field_contents[loc_key] = rhs
            state.stale_locs.discard(loc_key)
            return state
        raise EvalError(target.reason or "不支持的赋值目标", target.span, "unsupported_assign")

    def exec_augassign(self, stmt: Stmt, state: State, stack: List[str], current_fn: str) -> State:
        target = stmt.target
        if target is None or stmt.value is None:
            raise EvalError("复合赋值缺少目标或值", stmt.span)
        op = stmt.op or "+"
        if target.kind == "name":
            name = target.name or ""
            if name not in state.env:
                raise EvalError(f"复合赋值前未绑定 {name}", stmt.span, "unbound_name")
            old = state.env[name]
            rhs = self.eval_expr(stmt.value, state, stack, current_fn)
            new = self.arithmetic(op, old, rhs, stmt.span)
            self._assign_name(state, name, new)
            return state
        if target.kind == "field":
            # Python evaluation order: resolve the target object and read its
            # current value FIRST; then evaluate the RHS (which may mutate the
            # same object); then fetch the post-RHS pre-write state; finally
            # compute with the captured LHS value and write back.
            base_name = target.base or ""
            base_val = state.env.get(base_name)
            if base_val is None or base_val.kind != OBJ:
                raise EvalError(f"字段赋值基对象 {base_name} 不是已知对象", stmt.span, "unsupported_assign")
            owner = str(base_val.meta[0]) if base_val.meta else ""
            field_name = target.field or ""
            if self._lookup_field_kind(owner, field_name) is None:
                raise EvalError(f"对象类型 {owner or '未知'} 没有已声明字段 {field_name}", stmt.span, "unknown_field")
            obj_id = str(base_val.value) if base_val.value not in (None, "") else base_name
            display = f"{base_name}.{field_name}"
            loc_key = f"{obj_id}:{field_name}"
            captured_epoch = int(state.unknown_epoch)
            # Augmented assignment evaluates the target value BEFORE the RHS.
            # Use the shared field-read interface: distinct read event/result
            # version, observing current storage state (including any prior
            # hook/may-alias write), never reusing an older read's identity.
            old_val = self._read_field(
                base_val, owner, field_name, display, loc_key, state, current_fn,
                target.span.start_line, target.span.start_col, target.span.to_dict())
            old_meta = self._field_meta(old_val)
            # RHS may write the same object field (e.g. change(t)) or call an unknown helper.
            rhs = self.eval_expr(stmt.value, state, stack, current_fn)
            pre_val = state.heap.get(loc_key)
            if pre_val is None or pre_val.op != "field":
                pre_val = self._field_val(base_val, owner, field_name, display, state)
            pre_meta = self._field_meta(pre_val)
            new = self.arithmetic(op, old_val, rhs, stmt.span)
            new_field_val = self._new_field_version(base_val, owner, field_name, display, state)
            read_version = self._meta_version(old_meta)
            pre_version = self._meta_version(pre_meta)
            post_version = self._meta_version(self._field_meta(new_field_val))
            intervening_unknown = (loc_key in state.stale_locs
                                   or (read_version is not None and int(state.unknown_epoch) > captured_epoch))
            intervening_write = bool((old_meta or ()) != (pre_meta or ()))
            write_record = {
                "span": stmt.span.to_dict(), "line": stmt.span.start_line, "col": stmt.span.start_col,
                "target_span": target.span.to_dict(),
                "caller": current_fn, "entry": self.entry, "loc_key": loc_key,
                "object_id": obj_id, "display": display, "owner_type": owner, "field": field_name,
                "field_entity": _field_entity(self.program, owner, field_name),
                "old_value": str(pre_val), "new_value": str(new),
                "read_version": read_version, "pre_write_version": pre_version,
                "post_write_version": post_version,
                "guards": _guard_strings(state.guards), "effect": True,
            }
            f02 = self.detect_f02(old_val, new, state, stmt.span,
                                  intervening_unknown=intervening_unknown,
                                  intervening_write=intervening_write,
                                  current_fn=current_fn)
            if f02:
                f02.update({"location": loc_key, "object_id": obj_id, "owner_type": owner,
                            "field": field_name, "source_line": stmt.span.start_line,
                            "source_col": stmt.span.start_col,
                            "read_version": read_version, "pre_write_version": pre_version,
                            "post_write_version": post_version,
                            "read_seq": self._meta_read_seq(old_meta),
                            "version_match": not intervening_write, "possible_alias_before": False})
                write_record["f02"] = f02
                self.session.note("识别下界为零的钳位扣减（F02 模式）；严格下降须满足相应条件", "F02")
            self._record_field_event(state, {
                "kind": "write", "loc_key": loc_key, "display": display,
                "object_id": obj_id, "owner_type": owner, "field": field_name,
                "line": stmt.span.start_line, "col": stmt.span.start_col,
                "caller": current_fn, "epoch": int(state.unknown_epoch),
                "read_version": read_version, "pre_write_version": pre_version,
                "post_write_version": post_version,
                "read_seq": self._meta_read_seq(old_meta),
                "f02": f02, "f02_old": old_val, "old_value": pre_val, "rhs": new,
                "path": self._fn_path(current_fn),
            })
            self.session.writes.append(write_record)
            state.heap[loc_key] = new_field_val
            state.field_contents[loc_key] = new
            state.stale_locs.discard(loc_key)
            return state
        raise EvalError(target.reason or "不支持的复合赋值目标", target.span)

    # ---------- F02: clamped decrement ----------
    def _prewrite_provider(self, old_val: Val, old_term: Dict[str, Any], state: State,
                           current_fn: Optional[str]) -> Dict[str, Any]:
        """Resolve the concrete provider for a typed field_read binding.

        The result is derived ONLY from this execution path's recorded field
        events before that read: either the entry field state, or the most
        recent direct write whose RHS can be represented as a typed term.  An
        unknown call/callback or possible alias write that is not overwritten
        by a later direct write makes the value unavailable (no guessing).
        This is typed value recovery, never evaluation/reconstruction of the
        `max(0, old-d)` decrease formula.
        """
        binding = old_term.get("binding") if isinstance(old_term, dict) else None
        if not isinstance(binding, dict) or binding.get("kind") != "field_read":
            return {"schema": "ca62-prewrite-provider-1", "status": "unresolved",
                    "reason": "not_a_field_binding"}
        loc = str(binding.get("location") or "")
        field = str(binding.get("field") or "")
        owner = str(binding.get("owner_type") or "")
        obj = str(binding.get("object_id") or "")
        read_seq = binding.get("read_seq")
        read_version = binding.get("read_version")
        base = {"schema": "ca62-prewrite-provider-1",
                "read_binding_id": binding.get("id"),
                "entry": self.entry, "location": loc, "field": field,
                "owner_type": owner, "object_id": obj,
                "read_seq": read_seq, "read_version": read_version,
                "read_call_event_id": binding.get("call_event_id"),
                "path_guards": _guard_strings(state.guards),
                "path_assumption_ids": [a.get("id") for a in state.assumptions]}
        events = list(state.field_events)
        read_idx = None
        for idx, ev in enumerate(events):
            if (ev.get("kind") == "read" and ev.get("loc_key") == loc
                    and ev.get("read_seq") == read_seq
                    and ev.get("read_version") == read_version):
                read_idx = idx
                break
        if read_idx is None:
            base.update({"status": "unresolved", "reason": "field_read_event_not_found"})
            return base
        provider_write: Optional[Dict[str, Any]] = None
        unresolved_reason: Optional[str] = None
        for ev in events[:read_idx]:
            kind = ev.get("kind")
            if kind == "unknown":
                provider_write = None
                unresolved_reason = "unknown_call_before_read_may_change_field"
            elif kind == "write":
                if ev.get("loc_key") == loc and ev.get("object_id") == obj:
                    if ev.get('possible_only'):
                        provider_write = None
                        unresolved_reason = 'callee_write_path_not_resolved'
                    else:
                        provider_write = ev
                        unresolved_reason = None
                elif (ev.get("owner_type") == owner and ev.get("field") == field
                      and ev.get("object_id") not in (None, obj)):
                    provider_write = None
                    unresolved_reason = "possible_alias_write_before_read"
        if unresolved_reason is not None:
            base.update({"status": "unresolved", "reason": unresolved_reason})
            return base
        if provider_write is None:
            base.update({
                "status": "resolved", "kind": "entry_field",
                "location": loc, "field": field, "object_id": obj,
                "owner_type": owner,
                "reason": "no_field_write_or_unknown_before_read_since_entry",
            })
            return base
        rhs = provider_write.get("rhs")
        term = self._term_from_val(rhs, None, current_fn, None) if isinstance(rhs, Val) else None
        if term is None:
            base.update({"status": "unresolved", "reason": "provider_expression_unsupported",
                         "write_event_id": provider_write.get("event_id")})
            return base
        # Only self-contained parameter/constant typed expressions are accepted;
        # recovering another field read would require a second provider chain
        # and is deliberately left unresolved at this stage.
        refs: List[Dict[str, Any]] = []
        def walk(node: Any) -> None:
            if isinstance(node, dict):
                if node.get("node") == "ref" and isinstance(node.get("binding"), dict):
                    refs.append(node["binding"])
                for v in node.values():
                    walk(v)
            elif isinstance(node, list):
                for v in node:
                    walk(v)
        walk(term)
        if any(r.get("kind") != "param" for r in refs):
            base.update({"status": "unresolved", "reason": "provider_not_self_contained",
                         "write_event_id": provider_write.get("event_id")})
            return base
        kind = "literal" if isinstance(rhs, Val) and rhs.op == "literal" else "typed_expression"
        base.update({
            "status": "resolved", "kind": "write", "value_kind": kind,
            "value_term": term,
            "write_event_id": provider_write.get("event_id"),
            "provider_write": {"event_id": provider_write.get("event_id"),
                               "line": provider_write.get("line"),
                               "col": provider_write.get("col"),
                               "location": provider_write.get("loc_key"),
                               "object_id": provider_write.get("object_id"),
                               "display": provider_write.get("display"),
                               "pre_write_version": provider_write.get("pre_write_version"),
                               "post_write_version": provider_write.get("post_write_version"),
                               "value_text": str(rhs)},
            "reason": "direct_write_before_read_in_same_path",
        })
        return base

    def detect_f02(self, old_val: Val, new_val: Val, state: State, span: Span,
                   intervening_unknown: bool = False,
                   intervening_write: bool = False,
                   current_fn: Optional[str] = None) -> Optional[Dict[str, Any]]:
        if self.domain != "int":
            # Wrap-around unsigned subtraction cannot establish decrease from a max() shape alone.
            return None
        if new_val.op != "max" or len(new_val.args) != 2:
            return None
        a, b = new_val.args
        zero = None
        other = None
        if a.op == "literal" and not isinstance(a.value, bool) and a.value == 0:
            zero, other = a, b
        elif b.op == "literal" and not isinstance(b.value, bool) and b.value == 0:
            zero, other = b, a
        if zero is None or other.op != "-" or len(other.args) != 2:
            return None
        left, dec = other.args
        if left != old_val:
            return None
        if dec.kind != NUM:
            return None
        if dec.op == "literal" and not isinstance(dec.value, bool) and dec.value <= 0:
            # max(0, old - 0) is identity; negative decrement can increase.
            if dec.value < 0:
                return None
        dec_text = str(dec)
        blocked = bool(intervening_unknown or intervening_write)
        meta = getattr(old_val, "meta", ()) or ()
        field_name = str(meta[1]) if len(meta) > 1 else "字段"
        terms = self._f02_terms_and_labels(old_val, dec, dec_text, current_fn, blocked, state)
        if not terms.get("supported"):
            return None
        provider = self._prewrite_provider(old_val, terms["old_ir"], state, current_fn)
        dec_is_literal = bool(dec.op == "literal" and isinstance(dec.value, int)
                              and not isinstance(dec.value, bool))
        bundle = self._f02_condition_bundle(
            terms["old_ir"], terms["dec_ir"], terms["old_legacy"], terms["dec_legacy"],
            dec_text, dec_is_literal, dec.value if dec_is_literal else None, state.assumptions)
        noninc = list(bundle["non_increasing"]["legacy_texts"])
        strict = list(bundle["strict_decrease"]["legacy_texts"])
        template = {
            "schema": "ca62-f02-template-1",
            "field_name": field_name,
            "conflict": bool(terms["conflict"]),
            "dec_ir_term": _import_copy(terms["dec_ir"]),
            "dec_legacy_term": _import_copy(terms["dec_legacy"]),
            "dec_text": dec_text,
            "dec_is_literal": dec_is_literal,
            "dec_literal": dec.value if dec_is_literal else None,
            "dec_legacy_label": terms["dec_legacy_label"],
            "blocked": blocked,
        }
        f02: Dict[str, Any] = {
            "pattern": "clamp_decrement", "lower_bound": 0, "decrement": dec_text,
            "old_expr": str(old_val), "new_expr": str(new_val),
            "non_increasing_when": noninc, "strict_decrease_when": strict,
            "non_increasing_strength": "conditional",
            "strict_decrease_strength": "conditional",
            "proof_scope": "数学整数域，扣减前无回绕",
            "source_span": span.to_dict(), "line": span.start_line,
            "intervening_unknown": bool(intervening_unknown),
            "intervening_write": bool(intervening_write),
            "comparison_basis": "captured_read" if blocked else "pre_store_value",
            "coverage": "partial" if blocked else "closed",
            "condition_model": bundle,
            "condition_template": template,
            "prewrite_provider": provider,
            "path_assumptions": _import_copy(bundle["path_assumptions"]),
        }
        if state.return_paths is not None:
            alternatives = []
            for events, assumptions, guards in state.evidence_paths():
                path = state.copy()
                path.field_events, path.assumptions, path.guards = events, assumptions, guards
                path.return_paths = None
                alternatives.append({
                    'guards': _guard_strings(guards),
                    'path_assumptions': _import_copy(assumptions),
                    'prewrite_provider': self._prewrite_provider(old_val, terms['old_ir'], path, current_fn),
                })
            f02['callee_paths'] = alternatives
        if blocked:
            f02["coverage"] = "partial"
            unknowns: List[str] = []
            if intervening_unknown:
                unknowns.append("读取旧值之后、写回之前存在未展开调用，可能已修改同一字段；下降结论仅相对于所捕获的读取值（basis=captured_read），不相对写回前的当前值")
            if intervening_write:
                unknowns.append("读取旧值之后、写回之前该字段存在显式或可能别名写入覆盖；所捕获读取不等于写回前当前版本，只能相对历史读取值比较")
            unknowns.append("不能把所捕获读取当作写回前当前旧值；需证明写回前版本仍等于该读取，或按新值重算后才可断言相对当前值下降")
            f02["unknowns"] = unknowns
            f02["proof_scope"] = ("数学整数域，扣减前无回绕；仅相对读取时捕获的旧值，写回前当前值可能已被显式写入或未展开调用改变")
        return f02

    def _poly_signature(self, val: Val, fn: FunctionModel) -> Optional[Dict[str, int]]:
        """A domain-tagged polynomial normal form over the function's numeric params.

        Returns None for values containing conditions, opaque calls, max/min or other
        non-polynomial atoms. Constant/zero results yield {"1": c}.
        """
        if self.domain not in ("int", "u32"):
            return None
        atoms: Dict[Val, int] = {}
        try:
            poly = _canonical_terms(val, self.domain, atoms, PolyBudget())
        except PolyError as error:
            gap = {"kind": "polynomial_" + str(error.reason), "reason": error.reason,
                   "message": error.message, "detail": dict(error.detail),
                   "domain": self.domain}
            if gap not in self.session.proof_gaps:
                self.session.proof_gaps.append(gap)
            return None
        names: Dict[int, str] = {}
        numeric_params = {p.name for p in fn.params if p.kind == NUM}
        for atom, idx in atoms.items():
            if atom.kind == NUM and atom.op == "param" and atom.value in numeric_params:
                names[idx] = str(atom.value)
            elif atom.kind == BOOL and atom.op == "param":
                # Booleans are treated as 0/1 constants for the normal form only
                # when they are not part of a conditional; this is a conservative
                # equality signature, so boolean dependence is rejected.
                return None
            else:
                return None
        out: Dict[str, int] = {}
        for mon, coef in poly.items():
            if not mon:
                key = "1"
            else:
                counts: Dict[str, int] = {}
                for idx in mon:
                    nm = names.get(idx)
                    if nm is None:
                        return None
                    counts[nm] = counts.get(nm, 0) + 1
                key = "*".join(f"{nm}^{counts[nm]}" if counts[nm] > 1 else nm for nm in sorted(counts))
            if coef:
                out[key] = coef
        if not out:
            out["1"] = 0
        return out

    # ---------- temporal comparison bases (T32) ----------
    def _temporal_bases(self, fn: FunctionModel, error: Optional[EvalError]) -> List[Dict[str, Any]]:
        """Derive entry-exit claims for a straight-line field update.

        First T32 scope is deliberately narrow and conservative:
        - a single normal path (no explored branches/exceptions),
        - the first event on the field is a read at the function entry epoch,
        - the final field write is an F02 clamp-decrement using that entry read,
        - no unknown/opaque call occurs after the final write,
        - no later write to the same field occurs.
        Under those conditions entry value -> exit value is exact on the normal
        return path even if an unknown callback ran in between, because the
        final write overwrites the field. Captured-read and pre-store claims
        stay separate claims with distinct predicates/scopes.
        """
        if error is not None or self.session.branches or self.session.exceptions:
            return []
        events = list(self.session.field_events)
        if not events:
            return []
        by_loc: Dict[str, List[Tuple[int, Dict[str, Any]]]] = {}
        for idx, ev in enumerate(events):
            loc = ev.get("loc_key")
            if loc:
                by_loc.setdefault(str(loc), []).append((idx, ev))
        out: List[Dict[str, Any]] = []
        for loc, evs in by_loc.items():
            first_idx, first = evs[0]
            if first.get("kind") != "read" or int(first.get("epoch") or 0) != 0:
                continue
            writes = [(i, e) for i, e in evs if e.get("kind") == "write"]
            if not writes:
                continue
            last_widx, last_write = max(writes, key=lambda pair: pair[0])
            f02 = last_write.get("f02")
            if not isinstance(f02, dict) or not f02.get("pattern"):
                continue
            f02_old = last_write.get("f02_old")
            caller = last_write.get("caller")
            # The formula may use a later read result, provided that read observed
            # the same entry storage state (no write/unknown between the reads).
            ridx = None
            for i in range(first_idx, last_widx):
                ev0 = events[i]
                if ev0.get("kind") == "read" and ev0.get("value") is f02_old:
                    ridx = i
                    break
            if ridx is None:
                continue
            if any(events[i].get("kind") in ("write", "unknown") for i in range(first_idx + 1, ridx)):
                continue
            # Any unknown call after the last write may change the field before
            # exit; entry-exit direction is then not closed.
            if any(e.get("kind") == "unknown" for e in events[last_widx + 1:]):
                continue
            target_obj = first.get("object_id") or str(loc).split(":", 1)[0]
            ev_owner = first.get("owner_type") or ""
            ev_field = first.get("field") or (str(loc).split(":", 1)[1] if ":" in str(loc) else "")
            # A different object identity of the same owner type is only a
            # *possible* alias (we have no distinctness proof).  A write to
            # the same field through it after the final direct write means the
            # exit value is no longer known; an alias write before the entry
            # read means the first read is not an entry-state value.
            def _alias_write(seq: Sequence[Dict[str, Any]]) -> bool:
                for e in seq:
                    if (e.get("kind") == "write" and e.get("owner_type") == ev_owner
                            and e.get("field") == ev_field
                            and (e.get("object_id") or target_obj) != target_obj):
                        return True
                return False
            if _alias_write(events[:first_idx]) or _alias_write(events[last_widx + 1:]):
                continue
            entry_val = first.get("value")
            exit_val = last_write.get("rhs")
            template = f02.get("condition_template") if isinstance(f02.get("condition_template"), dict) else {}
            if not template or "dec_ir_term" not in template:
                continue
            entry_old_ir = self._term_from_val(entry_val, "入口值", caller)
            if entry_old_ir is None:
                continue
            entry_old_legacy = self._relabel_term(entry_old_ir, field_label="入口值")
            bundle = self._f02_condition_bundle(
                entry_old_ir, template["dec_ir_term"], entry_old_legacy,
                template["dec_legacy_term"], str(template.get("dec_text") or ""),
                bool(template.get("dec_is_literal")), template.get("dec_literal"),
                f02.get("path_assumptions") or [])
            strict = list(bundle["strict_decrease"]["legacy_texts"])
            noninc = list(bundle["non_increasing"]["legacy_texts"])
            common = {
                "comparison_basis": "entry_exit", "loc_key": loc,
                "entry_value": str(entry_val), "exit_value": str(exit_val),
                "entry_read_line": int(first.get("line") or 0),
                "write_line": int(last_write.get("line") or 0),
                "write_col": int(last_write.get("col") or 1),
                "entry_read_col": int(first.get("col") or 1),
                "decrement": f02.get("decrement"),
                "coverage": "closed",
                "location": loc,
                "object_id": target_obj,
                "entry_read_version": first.get("read_version"),
                "entry_read_seq": first.get("read_seq"),
                "final_read_version": last_write.get("read_version"),
                "pre_write_version": last_write.get("pre_write_version"),
                "post_write_version": last_write.get("post_write_version"),
                "source_line": last_write.get("line"),
                "source_col": last_write.get("col"),
                "assumptions": [
                    "正常返回路径（不计异常/不返回）",
                    "首事件为入口读，末次字段写为本写回；写回后无未知调用",
                    "首读前无对该字段的写入",
                    "无同字段的可能别名写入发生在入口读前或末次写后",
                ],
                "rule": "F02",
                "condition_model": bundle,
                "path_assumptions": _import_copy(bundle.get("path_assumptions") or []),
            }
            if strict:
                out.append({"predicate": "entry_exit_strict_decrease", "conditions": strict, **common})
            if noninc:
                out.append({"predicate": "entry_exit_non_increasing", "conditions": noninc, **common})
        return out

    def _serialize_field_trace(self) -> List[Dict[str, Any]]:
        """Public, JSON-safe chronological field event trace with version identities."""
        out: List[Dict[str, Any]] = []
        for seq, ev in enumerate(self.session.field_events):
            kind = ev.get("kind")
            item: Dict[str, Any] = {"seq": seq, "kind": kind, "caller": ev.get("caller"),
                                    "path": ev.get("path"), "line": ev.get("line"),
                                    "col": ev.get("col"), "epoch": ev.get("epoch"),
                                    "event_id": ev.get("event_id")}
            if kind in ("read", "write"):
                item.update({
                    "location": ev.get("loc_key"), "display": ev.get("display"),
                    "object_id": ev.get("object_id"), "owner_type": ev.get("owner_type"),
                    "field": ev.get("field"), "read_seq": ev.get("read_seq"),
                    "read_version": ev.get("read_version"),
                })
            if kind == "read":
                item["value"] = str(ev.get("value"))
                item["value_kind"] = getattr(ev.get("value"), "kind", None)
            elif kind == "write":
                item["value"] = str(ev.get("rhs"))
                item["old_value"] = str(ev.get("old_value"))
                item["new_value"] = str(ev.get("rhs"))
                item["pre_write_version"] = ev.get("pre_write_version")
                item["post_write_version"] = ev.get("post_write_version")
                f02 = ev.get("f02")
                if isinstance(f02, dict):
                    item.update({
                        "f02": True, "pattern": f02.get("pattern"),
                        "comparison_basis": f02.get("comparison_basis"),
                        "coverage": f02.get("coverage"),
                        "intervening_unknown": bool(f02.get("intervening_unknown")),
                        "intervening_write": bool(f02.get("intervening_write")),
                        "version_match": f02.get("version_match"),
                        "possible_alias_before": f02.get("possible_alias_before", False),
                        "old_expr": f02.get("old_expr"), "new_expr": f02.get("new_expr"),
                    })
                else:
                    item["f02"] = False
            elif kind == "unknown":
                item["callee"] = ev.get("callee")
            out.append(item)
        return out

    # ---------- finalisation ----------
    def _finish(self, fn: FunctionModel, result_val: Optional[Val], error: Optional[EvalError]) -> Dict[str, Any]:
        session = self.session
        # Detect a known proof gap: u32 conditional values that are equal on samples
        # with a 2^31 factor but not proven by coefficient comparison. We keep the
        # conditional expression and report the missing theorem instead of claiming equality.
        if result_val is not None and result_val.kind == NUM and result_val.op == "if" and self.domain == "u32":
            gap = self._detect_proof_gap(result_val)
            if gap:
                session.proof_gaps.append(gap)
                session.note("32 位模恒等式未由系数规则证明，保留条件并记录证明缺口", "B06")
        status = "unknown" if error is not None else ("partial" if (session.effects or session.exceptions or session.unknowns) else "modeled")
        result_str = str(result_val) if result_val is not None else None
        if error is not None:
            result_str = None
        calls = self._serialize_calls()
        effects = list(session.effects)
        reads = list(session.reads)
        writes = list(session.writes)
        tags = self._behavior_tags(result_val, status, error, calls, effects, reads, writes)
        metrics = {
            "cyclomatic": 1 + len({b["op_key"] for b in session.branches}),
            "branches": len({b["op_key"] for b in session.branches}),
            "calls": len({c["op_key"] for c in calls}),
            "external_calls": len(effects),
            "reads": len({f'{r["caller"]}:{r["span"]["start_line"]}:{r["span"]["start_col"]}:read' for r in reads}),
            "writes": len({f'{w["caller"]}:{w["span"]["start_line"]}:{w["span"]["start_col"]}:write' for w in writes}),
            "unknowns": len(session.unknowns), "lines": max(1, fn.span.end_line - fn.span.start_line + 1),
        }
        summary = self._summary(result_str, status, error, effects, writes, session.unknowns)
        poly_sig = self._poly_signature(result_val, fn) if result_val is not None and status != "unknown" else None
        result_obj: Dict[str, Any] = {
            "name": fn.name, "path": self.program.path, "language": self.program.language,
            "domain": self.domain, "span": fn.span.to_dict(), "params": [
                {"name": p.name, "kind": p.kind, "type": p.type_name or p.kind,
                 "annotation": p.annotation or p.type_name} for p in fn.params
            ],
            "return_kind": fn.return_kind, "signature": fn.signature(),
            "status": status, "result": result_str, "summary": summary,
            "reason": error.message if error is not None else None,
            "effects": effects, "calls": calls, "reads": reads, "writes": writes,
            "branches": session.branches, "exceptions": session.exceptions,
            "steps": session.steps, "rules_used": session.rules_used,
            "assumptions": session.assumptions, "unknowns": session.unknowns,
            "structured_assumptions": _import_copy(session.structured_assumptions),
            "call_events": _import_copy(session.call_events),
            "assertions_enabled": self.assertions_enabled,
            "proof_gaps": session.proof_gaps, "poly_signature": poly_sig,
            "behavior_tags": tags, "metrics": metrics,
            "is_entry_candidate": True,
            "temporal_bases": self._temporal_bases(fn, error),
            "field_trace": self._serialize_field_trace(),
            "analysis_version": ANALYSIS_VERSION, "rules_version": RULES_VERSION,
        }
        return result_obj

    def _serialize_calls(self) -> List[Dict[str, Any]]:
        # Records are already JSON-friendly. Ensure the call chain is accurate when
        # `_stack_now` was not set (direct opaque call paths).
        return list(self.session.calls)

    def _detect_proof_gap(self, val: Val) -> Optional[Dict[str, Any]]:
        _, yes, no = val.args
        if yes.kind != NUM or no.kind != NUM:
            return None
        atoms: Dict[Val, int] = {}
        try:
            budget = PolyBudget()
            py = _canonical_terms(yes, self.domain, atoms, budget)
            pn = _canonical_terms(no, self.domain, atoms, budget)
        except PolyError:
            return None
        diff: Dict[Tuple[int, ...], int] = dict(py)
        for m, c in pn.items():
            diff[m] = (diff.get(m, 0) - c) % (2 ** 32)
            if diff[m] == 0:
                diff.pop(m, None)
        if not diff:
            return None
        if not all(c % (2 ** 31) == 0 for c in diff.values()):
            return None
        if not any(len(m) >= 2 for m in diff):
            return None
        # The gap note is only a hint, never an equality claim. Probe a small set of
        # values to avoid reporting clearly false differences as possible identities.
        inv = {idx: atom for atom, idx in atoms.items()}
        count = len(inv)
        if count == 0 or count > 2:
            return None
        samples = [(0,), (1,), (2,), (3,), (5,)] if count == 1 else [(0, 0), (1, 1), (2, 3), (3, 2), (5, 7)]
        try:
            for sample in samples:
                total = 0
                for mon, coef in diff.items():
                    term = coef
                    for idx in mon:
                        term *= sample[idx]
                    total += term
                if total % (2 ** 32) != 0:
                    return None
        except Exception:
            return None
        return {
            "kind": "modular_identity_unproven",
            "subject": str(val),
            "message": "在 32 位无符号域中该条件分支的差可能在所有输入上为零（如 x(x-1)·2^31），但当前系数比较规则尚未证明；保留条件，不声称等价。",
            "retained": str(val), "rule": "B06 限制",
        }

    def _behavior_tags(self, result_val: Optional[Val], status: str, error: Optional[EvalError],
                       calls: List[Dict[str, Any]], effects: List[Dict[str, Any]],
                       reads: List[Dict[str, Any]], writes: List[Dict[str, Any]]) -> List[str]:
        tags: List[str] = []
        def add(t: str) -> None:
            if t not in tags:
                tags.append(t)
        if status == "unknown":
            add("unknown")
        if effects:
            add("has_external_call")
            if any(e.get("when") for e in effects):
                add("has_conditional_external_call")
            if any(not e.get("when") for e in effects):
                add("has_unconditional_external_call")
        if calls:
            add("has_calls")
        if reads:
            add("has_reads")
        if writes:
            add("has_writes")
        f02_writes = [w for w in writes if w.get("f02")]
        if f02_writes:
            add("clamp_decrement")
            if any(not (w["f02"].get("intervening_unknown") or w["f02"].get("intervening_write"))
                   for w in f02_writes):
                add("strict_decrease")
                add("conditional_strict_decrease")
            else:
                add("decrease_relative_to_captured_read")
        if result_val is not None and result_val.kind == NUM:
            if result_val.op == "literal" and not isinstance(result_val.value, bool):
                add("returns_constant")
                if result_val.value == 0:
                    add("returns_zero")
            if result_val.op == "if":
                add("conditional_result")
            # Double relation against any numeric entry parameter named x / first num parameter.
            num_params = [p for p in self.program.functions.get(self.entry, FunctionModel("", [], "", "", [], Span(), "", "")).params if p.kind == NUM]
            for p in num_params:
                pv = Val(NUM, "param", p.name)
                target = Val(NUM, "*", None, (pv, Val(NUM, "literal", 2)))
                if self._poly_equal(result_val, target):
                    add("returns_double")
                    break
                if result_val == pv:
                    add("returns_input")
                    break
            if status == "modeled" and not effects and not reads and not writes and not self.session.exceptions and not self.session.unknowns:
                add("pure_candidate")
        if self.session.proof_gaps:
            add("proof_gap")
        if self.session.exceptions:
            add("has_exception_path")
        if self.program.language == "assembly":
            add("assembly")
        return tags

    def _summary(self, result_str: Optional[str], status: str, error: Optional[EvalError],
                 effects: List[Dict[str, Any]], writes: List[Dict[str, Any]],
                 unknowns: List[Dict[str, Any]]) -> str:
        f02_writes = [w for w in writes if w.get("f02")]
        if status == "unknown":
            return f"当前规则无法给出正常返回值：{error.message if error else '存在未建模语义'}。"
        parts: List[str] = []
        if f02_writes:
            w = f02_writes[0]
            f02 = w["f02"]
            parts.append(f"写回 {w['display']}：{f02['new_expr']}（下界为零的钳位扣减）。")
            if f02.get("intervening_unknown") or f02.get("intervening_write"):
                why = []
                if f02.get("intervening_unknown"):
                    why.append("未展开调用")
                if f02.get("intervening_write"):
                    why.append("同字段显式/可能别名覆盖")
                parts.append(f"读取旧值与写回之间存在{'与'.join(why)}，可能已改变字段；只能相对读取时旧值成立：当 {' 且 '.join(f02['strict_decrease_when'])} 时，写入值严格小于所捕获的读取值；不能断言相对写回前当前值下降。正常返回表达式为 {result_str}。")
            else:
                parts.append(f"当 {' 且 '.join(f02['strict_decrease_when'])} 时严格下降；正常返回表达式为 {result_str}。")
        elif result_str is not None:
            parts.append(f"正常返回 {result_str}。")
        if status == "partial":
            if effects:
                parts.append("存在未展开调用，结果以这些调用正常返回为前提；外部写入、异常与终止性保持未知。")
            elif unknowns:
                parts.append("分析仍有关键缺口，结论仅在已列明的已覆盖范围内成立。")
        if "pure_candidate" in self._behavior_tags(None, "modeled", None, [], [], [], []):
            pass
        if f02_writes:
            return "".join(parts)
        if status == "modeled" and result_str is not None:
            pure = not self.session.effects and not self.session.reads and not self.session.writes and not self.session.exceptions and not self.session.unknowns
            if pure:
                parts.append("在已支持的语义范围内，正常返回不依赖外部写入或未知调用。")
        return "".join(parts)


def analyze_entry(program: ProgramModel, entry: str, bindings: Optional[Dict[str, str]] = None,
                  alias_constraints: Optional[Dict[Any, str]] = None,
                  assertions_enabled: bool = True) -> Dict[str, Any]:
    """Analyze one entry and return a JSON-friendly summary with claims inputs."""
    if program.domain == "syntax":
        from .syntax_index import syntax_report
        if entry not in program.functions:
            raise AnalysisInputError(f"未找到入口 {entry}")
        if bindings or alias_constraints:
            raise AnalysisInputError("语法索引不支持绑定或别名假设")
        return syntax_report(program, entry, assertions_enabled)
    return _Analyzer(program, entry, bindings, alias_constraints,
                     assertions_enabled=assertions_enabled).run()


def analyze_program(program: ProgramModel, bindings: Optional[Dict[str, str]] = None,
                    alias_constraints: Optional[Dict[Any, str]] = None) -> Dict[str, Dict[str, Any]]:
    """Analyze every function as an entry (general summaries)."""
    return {name: analyze_entry(program, name, bindings, alias_constraints) for name in program.functions}
