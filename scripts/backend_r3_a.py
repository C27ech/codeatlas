"""R3-A controlled corpus, independent strict truth and strict comparison.

Public interfaces used by ``scripts/check_backend_r3.py``:

* ``generate_cases(seed)`` -> list of controlled cases (120 base programs plus
  70 preservation/logic variants).  Expectations are computed from template
  parameters, never from the product frontend or from parsing the rendered
  source.
* ``split_cases(cases)`` -> ``{"dev": [...], "holdout": [...]}`` by stable
  hash of the family id (variants stay with their base family).
* ``strict_csharp_truth(source, path="<memory>")`` -> independent tree-sitter
  facts for branches, calls, writes, loop controls and owner declarations.
* ``strict_javascript_truth(source, path="<memory>")`` -> same for JS.
* ``verify_product_case(case, trace_ops)`` -> strict comparison of the public
  ``trace(evidence=True)`` operations against the independent expectation.
* ``negative_checks(cases)`` -> in-memory product-result mutations; every one
  must be rejected by ``verify_product_case``.
* ``run_controlled_cases(cases, workspace_root)`` -> optional helper that
  writes a fresh workspace, publishes it with ``Store.publish_workspace`` and
  runs each case through the public indexed query.  It is never used to build
  expectations.

No product frontend is imported by the truth oracle.  The optional runner
imports the product store only when explicitly called.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

try:
    from scripts.backend_r3_strict import _for_phases, _phase_ref
    from scripts.backend_r3_a_cases import (
        BASE_NAMES, GROUPS, SEEDS, canon_expr, generate_cases,
        normalize_expected, split_cases, strip_outer_parens,
    )
except ImportError:  # pragma: no cover - direct script execution
    _HERE = Path(__file__).resolve().parent
    if str(_HERE) not in sys.path:
        sys.path.insert(0, str(_HERE))
    from backend_r3_strict import _for_phases, _phase_ref
    from backend_r3_a_cases import (  # type: ignore
        BASE_NAMES, GROUPS, SEEDS, canon_expr, generate_cases,
        normalize_expected, split_cases, strip_outer_parens,
    )


# ---------------------------------------------------------------------------
# generic helpers
# ---------------------------------------------------------------------------

_CS_TYPE_NODES = {
    "class_declaration", "struct_declaration", "record_declaration",
    "record_struct_declaration", "interface_declaration", "enum_declaration",
}
_CS_FUNC_NODES = {
    "method_declaration", "constructor_declaration", "destructor_declaration",
    "operator_declaration", "conversion_operator_declaration",
    "local_function_statement",
}
_CS_LAMBDA_NODES = {"lambda_expression", "anonymous_method_expression"}
_CS_NAMESPACE_NODES = {"namespace_declaration", "file_scoped_namespace_declaration"}
_CS_ASSIGN_OPS = {"=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=",
                  "<<=", ">>=", "??="}
_JS_ASSIGN_OPS = {"=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=",
                  "<<=", ">>=", ">>=", "**=", "&&=", "||=", "??="}
_JS_FUNC_DECL_NODES = {"function_declaration", "generator_function_declaration"}
_JS_LAMBDA_NODES = {"arrow_function", "function_expression", "function"}


def _strip_generics(name: Any) -> str:
    s = str(name or "").strip().replace(" ", "")
    while "<" in s and ">" in s:
        stripped = re.sub(r"<[^<>]*>", "", s)
        if stripped == s:
            break
        s = stripped
    return re.sub(r"`\d+", "", s)


def _last_name(text: str) -> str:
    s = re.sub(r"<[^<>]*>", "", str(text or "")).strip()
    if not s:
        return ""
    for sep in ("?.", ".", "::", "->"):
        if sep in s:
            s = s.rsplit(sep, 1)[-1]
    s = s.strip()
    s = re.sub(r"<.*>$", "", s)
    return s


def _span_node(node) -> List[int]:
    return [node.start_point[0] + 1, node.start_point[1] + 1,
            node.end_point[0] + 1, node.end_point[1] + 1,
            node.start_byte, node.end_byte]


def _span_between(start: Dict[str, int], end: Dict[str, int]) -> List[int]:
    return [start["line"], start["col"], end["line"], end["col"],
            start["byte"], end["byte"]]


def _unique(items: Iterable[str]) -> List[str]:
    seen = set()
    out = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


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


def _forbidden_from_controls(controls: Sequence[Dict[str, Any]]) -> List[str]:
    out: List[str] = []
    for frame in controls:
        if frame.get("type") == "loop":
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


def _finish_must_not(fact: Dict[str, Any], controls: Sequence[Dict[str, Any]],
                     own_test: Optional[str] = None) -> None:
    candidates = _forbidden_from_controls(controls)
    if own_test:
        candidates.append(own_test)
    guards = {canon_expr(g.get("text", "")) for g in fact.get("guards") or []}
    fact["must_not_conditions"] = [
        c for c in _unique(canon_expr(c) for c in candidates) if c not in guards
    ]


class _Env:
    def __init__(self, scopes: Optional[List[Dict[str, bool]]] = None):
        self.scopes: List[Dict[str, bool]] = ([dict(s) for s in scopes]
                                              if scopes else [{}])

    def push(self) -> None:
        self.scopes.append({})

    def pop(self) -> None:
        if len(self.scopes) > 1:
            self.scopes.pop()

    def add(self, name: Optional[str]) -> None:
        if name:
            self.scopes[-1][str(name)] = True

    def has(self, name: str) -> bool:
        for scope in reversed(self.scopes):
            if name in scope:
                return True
        return False

    def clone(self) -> "_Env":
        return _Env(self.scopes)


# ---------------------------------------------------------------------------
# strict tree-sitter oracle
# ---------------------------------------------------------------------------

class _StrictOracle:
    """Independent AST walker for C#/JS control, call and write facts."""

    def __init__(self, source: str, path: str, lang: str):
        self.source = source
        self.path = path
        self.lang = lang
        self.data = source.encode("utf8")
        self.root = self._parse()
        self.fn_info: Dict[int, Dict[str, Any]] = {}
        self.fn_by_node: Dict[int, Dict[str, Any]] = {}
        self.used_owner_counts: Dict[str, int] = {}
        self.type_cache: Dict[int, set] = {}
        self.branch_seq = 0
        self.branches: List[Dict[str, Any]] = []
        self.calls: List[Dict[str, Any]] = []
        self.writes: List[Dict[str, Any]] = []
        self.controls: List[Dict[str, Any]] = []
        self.uncertain_spans: List[Dict[str, Any]] = []
        self.declarations: List[Dict[str, Any]] = []
        self.assign_owners()
        self.collect_errors()

    # -- parsing / text -------------------------------------------------
    def _parse(self):
        from tree_sitter import Language, Parser
        if self.lang == "csharp":
            import tree_sitter_c_sharp as grammar
        else:
            import tree_sitter_javascript as grammar
        parser = Parser(Language(grammar.language()))
        return parser.parse(self.data).root_node

    def text(self, node) -> str:
        if node is None:
            return ""
        data = node.text
        if data is None:
            return ""
        if isinstance(data, bytes):
            return data.decode("utf8", "replace")
        return str(data)

    def field(self, node, *names):
        if node is None:
            return None
        for name in names:
            child = node.child_by_field_name(name)
            if child is not None:
                return child
        return None

    def clean(self, node) -> bool:
        if node is None:
            return False
        if node.type == "ERROR" or node.is_missing:
            return False
        return not node.has_error

    def _node_start(self, node) -> Dict[str, int]:
        return {"line": node.start_point[0] + 1, "col": node.start_point[1] + 1,
                "byte": node.start_byte}

    def _node_end(self, node) -> Dict[str, int]:
        return {"line": node.end_point[0] + 1, "col": node.end_point[1] + 1,
                "byte": node.end_byte}

    # -- errors ---------------------------------------------------------
    def collect_errors(self) -> None:
        if not self.root.has_error:
            return
        found: List[Any] = []

        def scan(node):
            if node.type == "ERROR" or node.is_missing:
                found.append(node)
                return
            for child in node.children:
                scan(child)

        scan(self.root)
        seen = set()
        for node in found:
            key = (node.start_byte, node.end_byte, node.type)
            if key in seen:
                continue
            seen.add(key)
            sp = _span_node(node)
            self.uncertain_spans.append({
                "start_line": sp[0], "start_col": sp[1],
                "start_byte": sp[4], "end_line": sp[2],
                "end_col": sp[3], "end_byte": sp[5],
                "reason": "syntax_error" if node.type == "ERROR" else "missing_token",
            })

    # -- owner assignment ----------------------------------------------
    def _fn_decl_name(self, node) -> str:
        if self.lang == "csharp":
            nm = node.child_by_field_name("name") or node.child_by_field_name("operator")
            if nm is None:
                nm = node.child_by_field_name("type")
            return self.text(nm).strip()
        nm = node.child_by_field_name("name")
        return self.text(nm).strip()

    def _lambda_label(self, node) -> str:
        if self.lang == "csharp":
            parent = node.parent
            label = None
            if parent is not None and parent.type == "variable_declarator":
                nm = parent.child_by_field_name("name")
                if nm is not None:
                    label = self.text(nm).strip()
            if not label and parent is not None and parent.type == "assignment_expression":
                left = parent.child_by_field_name("left")
                if left is not None and left.type == "identifier":
                    label = self.text(left).strip()
            if label:
                return label
            prefix = "anonymous_method_expression" if node.type == "anonymous_method_expression" else "lambda_expression"
            return f"<{prefix}@{node.start_point[0] + 1}:{node.start_point[1] + 1}>"
        parent = node.parent
        label = None
        if parent is not None and parent.type == "variable_declarator":
            nm = parent.child_by_field_name("name")
            if nm is not None:
                label = self.text(nm).strip()
        if not label and parent is not None and parent.type == "assignment_expression":
            left = parent.child_by_field_name("left")
            if left is not None and left.type == "identifier":
                label = self.text(left).strip()
        if label:
            return label
        return f"<{node.type}@{node.start_point[0] + 1}:{node.start_point[1] + 1}>"

    def _register_owner(self, node, base: str, kind: str, name: str) -> Dict[str, Any]:
        count = self.used_owner_counts.get(base, 0) + 1
        self.used_owner_counts[base] = count
        if count == 1:
            key = base
        else:
            key = f"{base}@{node.start_point[0] + 1}:{node.start_point[1] + 1}"
        info = {
            "owner": key, "kind": kind, "name": name,
            "start_line": node.start_point[0] + 1,
            "start_col": node.start_point[1] + 1,
            "start_byte": node.start_byte,
            "end_line": node.end_point[0] + 1,
            "end_col": node.end_point[1] + 1,
            "end_byte": node.end_byte,
            "overload_index": count,
        }
        self.fn_info[node.id] = info
        self.fn_by_node[node.id] = info
        return info

    def assign_owners(self) -> None:
        ns0: List[str] = []
        if self.lang == "csharp":
            for child in self.root.named_children:
                if child.type == "file_scoped_namespace_declaration":
                    nm = child.child_by_field_name("name")
                    if nm is not None:
                        ns0 = [_strip_generics(self.text(nm))]
                    break
        self._visit_owners(self.root, ns0, [], None)

    def _visit_owners(self, node, ns_parts: List[str], type_parts: List[str],
                      parent_fn: Optional[str]) -> None:
        if node is None:
            return
        t = node.type
        if self.lang == "csharp":
            if t in _CS_NAMESPACE_NODES:
                if t == "file_scoped_namespace_declaration":
                    # Its name is a sibling of the declarations in this
                    # grammar; it is already prepended via ``ns0``.
                    for child in node.children:
                        self._visit_owners(child, ns_parts, type_parts, parent_fn)
                    return
                nm = node.child_by_field_name("name")
                new_ns = ns_parts + [_strip_generics(self.text(nm))]
                for child in node.children:
                    self._visit_owners(child, new_ns, type_parts, parent_fn)
                return
            if t in _CS_TYPE_NODES:
                nm = node.child_by_field_name("name")
                new_types = type_parts + [_strip_generics(self.text(nm))]
                for child in node.children:
                    self._visit_owners(child, ns_parts, new_types, parent_fn)
                return
            if t in ("method_declaration", "constructor_declaration",
                     "destructor_declaration", "operator_declaration",
                     "conversion_operator_declaration"):
                name = self._fn_decl_name(node)
                base = ".".join(p for p in (ns_parts + type_parts + [name]) if p)
                if not base:
                    base = name
                info = self._register_owner(node, base, "method", name)
                self.declarations.append(info)
                for child in node.children:
                    self._visit_owners(child, ns_parts, type_parts, info["owner"])
                return
            if t == "local_function_statement":
                name = self._fn_decl_name(node)
                base = f"{parent_fn}.{name}" if parent_fn else ".".join(
                    p for p in (ns_parts + type_parts + [name]) if p)
                info = self._register_owner(node, base, "local_function", name)
                self.declarations.append(info)
                for child in node.children:
                    self._visit_owners(child, ns_parts, type_parts, info["owner"])
                return
            if t == "accessor_declaration":
                body = node.child_by_field_name("body")
                if body is not None:
                    keyword = None
                    for child in node.children:
                        if child.type in ("get", "set", "init", "add", "remove"):
                            keyword = child.type
                            break
                    parent_decl = node.parent.parent if node.parent is not None else None
                    member = None
                    if parent_decl is not None:
                        if parent_decl.type == "indexer_declaration":
                            member = "Item"
                        else:
                            nm = parent_decl.child_by_field_name("name")
                            if nm is not None:
                                member = self.text(nm).strip()
                    name = f"{keyword}_{member}" if keyword and member else (keyword or "")
                    base = ".".join(p for p in (ns_parts + type_parts + [name]) if p)
                    info = self._register_owner(node, base, "accessor", name)
                    self.declarations.append(info)
                    for child in node.children:
                        self._visit_owners(child, ns_parts, type_parts, info["owner"])
                    return
            if t == "property_declaration":
                value = node.child_by_field_name("value")
                arrow = value if value is not None and value.type == "arrow_expression_clause" else None
                if arrow is None:
                    for child in node.named_children:
                        if child.type == "arrow_expression_clause":
                            arrow = child
                            break
                if arrow is not None:
                    nm = node.child_by_field_name("name")
                    name = "get_" + (self.text(nm).strip() if nm is not None else "")
                    base = ".".join(p for p in (ns_parts + type_parts + [name]) if p)
                    info = self._register_owner(node, base, "property_getter", name)
                    self.declarations.append(info)
                    for child in node.children:
                        self._visit_owners(child, ns_parts, type_parts, info["owner"])
                    return
            if t in _CS_LAMBDA_NODES:
                label = self._lambda_label(node)
                base = f"{parent_fn}.{label}" if parent_fn else label
                kind = "lambda" if t == "lambda_expression" else "anonymous_method"
                info = self._register_owner(node, base, kind, label)
                self.declarations.append(info)
                for child in node.children:
                    self._visit_owners(child, ns_parts, type_parts, info["owner"])
                return
            for child in node.children:
                self._visit_owners(child, ns_parts, type_parts, parent_fn)
        else:
            if t in _JS_FUNC_DECL_NODES:
                name = self._fn_decl_name(node)
                base = f"{parent_fn}.{name}" if parent_fn else name
                info = self._register_owner(node, base, "function", name)
                self.declarations.append(info)
                for child in node.children:
                    self._visit_owners(child, ns_parts, type_parts, info["owner"])
                return
            if t in ("arrow_function", "function_expression", "function"):
                label = self._lambda_label(node)
                base = f"{parent_fn}.{label}" if parent_fn else label
                info = self._register_owner(node, base, "lambda", label)
                self.declarations.append(info)
                for child in node.children:
                    self._visit_owners(child, ns_parts, type_parts, info["owner"])
                return
            if t in ("class_declaration", "class"):
                nm = node.child_by_field_name("name")
                new_types = type_parts + [self.text(nm).strip()] if nm is not None else type_parts
                for child in node.children:
                    self._visit_owners(child, ns_parts, new_types, parent_fn)
                return
            if t == "method_definition":
                name = self._fn_decl_name(node)
                base = f"{parent_fn}.{name}" if parent_fn else name
                info = self._register_owner(node, base, "method", name)
                self.declarations.append(info)
                for child in node.children:
                    self._visit_owners(child, ns_parts, type_parts, info["owner"])
                return
            for child in node.children:
                self._visit_owners(child, ns_parts, type_parts, parent_fn)

    # -- fields / parameters -------------------------------------------
    def _fields_of_type(self, type_node) -> set:
        if type_node.id in self.type_cache:
            return self.type_cache[type_node.id]
        names: set = set()
        body = type_node.child_by_field_name("body")
        container = body if body is not None else type_node
        for child in container.named_children:
            if child.type in ("field_declaration", "event_field_declaration"):
                for var in self._walk_type(child, "variable_declarator"):
                    nm = var.child_by_field_name("name")
                    if nm is not None:
                        names.add(self.text(nm).strip())
            elif child.type == "property_declaration":
                nm = child.child_by_field_name("name")
                if nm is not None:
                    names.add(self.text(nm).strip())
            elif child.type == "field_definition":
                nm = child.child_by_field_name("property") or child.child_by_field_name("name")
                if nm is not None:
                    names.add(self.text(nm).strip())
        self.type_cache[type_node.id] = names
        return names

    def _walk_type(self, node, typ: str) -> Iterable[Any]:
        for child in node.named_children:
            if child.type == typ:
                yield child
            yield from self._walk_type(child, typ)

    def _nearest_type(self, node):
        cur = node.parent
        while cur is not None:
            if cur.type in _CS_TYPE_NODES or cur.type in ("class_declaration", "class"):
                return cur
            cur = cur.parent
        return None

    def _param_names(self, node) -> List[str]:
        names: List[str] = []

        def scan(n):
            if n.type == "parameter":
                nm = n.child_by_field_name("name")
                if nm is not None:
                    names.append(self.text(nm).strip())
                return
            if n.type in ("identifier", "shorthand_property_identifier_pattern") and n.parent is not None and n.parent.type in ("formal_parameters", "arrow_function"):
                names.append(self.text(n).strip())
                return
            if n.type in ("assignment_pattern", "object_assignment_pattern"):
                left = n.child_by_field_name("left")
                if left is not None:
                    scan(left)
                return
            if n.type in ("rest_pattern", "rest_element"):
                for c in n.named_children:
                    scan(c)
                return
            if n.type in ("object_pattern", "array_pattern"):
                for c in n.named_children:
                    nm = c.child_by_field_name("name") or c.child_by_field_name("left")
                    if nm is not None and nm.type in ("identifier", "shorthand_property_identifier_pattern"):
                        names.append(self.text(nm).strip())
                    else:
                        scan(c)
                return
            for c in n.named_children:
                scan(c)

        if self.lang == "csharp":
            params = self.field(node, "parameters")
            if params is not None:
                for child in params.named_children:
                    if child.type == "parameter":
                        nm = child.child_by_field_name("name")
                        if nm is not None:
                            names.append(self.text(nm).strip())
        else:
            params = self.field(node, "parameters", "parameter")
            if params is not None:
                if params.type in ("identifier", "object_pattern", "array_pattern"):
                    scan(params)
                else:
                    for child in params.named_children:
                        scan(child)
        return names

    def _add_params(self, env: _Env, node) -> None:
        for name in self._param_names(node):
            env.add(name)

    # -- bound names for foreach targets -------------------------------
    def _bound_names(self, node) -> List[str]:
        if node is None:
            return []
        out: List[str] = []

        def scan(n):
            if n.type == "identifier":
                out.append(self.text(n).strip())
                return
            if n.type == "discard":
                return
            for c in n.named_children:
                scan(c)

        scan(node)
        return [x for x in out if x and x != "_"]

    # -- fact construction ---------------------------------------------
    def _new_branch(self, kind: str, node, test: Optional[str],
                    ctx: Dict[str, Any]) -> Dict[str, Any]:
        self.branch_seq += 1
        owner = ctx["owner"]
        fact = {
            "kind": kind, "id": f"b{self.branch_seq}",
            "line": node.start_point[0] + 1,
            "col": node.start_point[1] + 1,
            "byte": node.start_byte,
            "owner": owner["owner"] if owner else "<module>",
            "guards": [dict(g) for g in ctx["guards"]],
            "phase": ctx["phase"],
            "control_phase": self._control_phase(ctx["controls"]),
            "loop_context": [copy.deepcopy(f) for f in ctx["controls"] if f["type"] == "loop"],
            "switch_context": [copy.deepcopy(f) for f in ctx["controls"] if f["type"] == "switch"],
            "test": None if test is None else canon_expr(test),
            "regions": {}, "labels": [], "label_groups": [],
            "flags": {}, "iteration_var": None, "iterable": None,
            "uncertain": False, "uncertain_reason": None,
        }
        if test is None:
            fact["test_unknown"] = True
        self.branches.append(fact)
        return fact

    def _control_phase(self, controls: Sequence[Dict[str, Any]]) -> Optional[str]:
        if not controls:
            return None
        frame = controls[-1]
        return f"{frame['kind']}_{frame['phase']}"

    def _finish_fact(self, fact: Dict[str, Any], ctx: Dict[str, Any],
                     own_test: Optional[str] = None) -> Dict[str, Any]:
        owner = ctx["owner"]
        if owner is not None:
            fact["owner_span"] = copy.deepcopy(owner)
            fact["owner_label"] = fact["owner"]
            fact["owner_range"] = [owner.get("start_byte"), owner.get("end_byte")]
        else:
            fact["owner_label"] = fact["owner"]
            fact["owner_range"] = None
        fact["outer_conditions"] = [dict(g) for g in fact.get("guards") or []]
        _finish_must_not(fact, ctx["controls"], own_test)
        return fact

    def _record_call(self, node, callee_expr: str, callee_name: str,
                     args: List[str], ctx: Dict[str, Any]) -> Dict[str, Any]:
        owner = ctx["owner"]
        fact = {
            "kind": "call", "line": node.start_point[0] + 1,
            "col": node.start_point[1] + 1, "byte": node.start_byte,
            "owner": owner["owner"] if owner else "<module>",
            "callee_expr": callee_expr, "callee_name": callee_name,
            "args": list(args),
            "guards": [dict(g) for g in ctx["guards"]],
            "phase": ctx["phase"],
            "control_phase": self._control_phase(ctx["controls"]),
            "loop_context": [copy.deepcopy(f) for f in ctx["controls"] if f["type"] == "loop"],
            "switch_context": [copy.deepcopy(f) for f in ctx["controls"] if f["type"] == "switch"],
        }
        self._finish_fact(fact, ctx)
        self.calls.append(fact)
        return fact

    def _record_write(self, node, target, operator: str, ctx: Dict[str, Any]) -> Dict[str, Any]:
        owner = ctx["owner"]
        start = target if target is not None else node
        fact = {
            "kind": "write", "line": start.start_point[0] + 1,
            "col": start.start_point[1] + 1, "byte": start.start_byte,
            "owner": owner["owner"] if owner else "<module>",
            "lhs": self.text(target).strip() if target is not None else "",
            "operator": operator,
            "source": self.text(node).strip(),
            "guards": [dict(g) for g in ctx["guards"]],
            "phase": ctx["phase"],
            "control_phase": self._control_phase(ctx["controls"]),
            "loop_context": [copy.deepcopy(f) for f in ctx["controls"] if f["type"] == "loop"],
            "switch_context": [copy.deepcopy(f) for f in ctx["controls"] if f["type"] == "switch"],
        }
        self._finish_fact(fact, ctx)
        self.writes.append(fact)
        return fact

    def _record_control(self, node, kind: str, ctx: Dict[str, Any],
                        target: Optional[str] = None) -> None:
        owner = ctx["owner"]
        fact = {
            "kind": kind, "line": node.start_point[0] + 1,
            "col": node.start_point[1] + 1, "byte": node.start_byte,
            "owner": owner["owner"] if owner else "<module>",
            "guards": [dict(g) for g in ctx["guards"]],
            "phase": ctx["phase"],
            "control_phase": self._control_phase(ctx["controls"]),
            "loop_context": [copy.deepcopy(f) for f in ctx["controls"] if f["type"] == "loop"],
            "switch_context": [copy.deepcopy(f) for f in ctx["controls"] if f["type"] == "switch"],
        }
        if target is not None:
            fact["target"] = target
        self._finish_fact(fact, ctx)
        self.controls.append(fact)

    # -- expression/argument helpers ------------------------------------
    def _cs_args(self, node) -> List[str]:
        args_node = self.field(node, "arguments")
        if args_node is None:
            for child in node.named_children:
                if child.type == "argument_list":
                    args_node = child
                    break
        if args_node is None:
            return []
        args: List[str] = []
        for arg in args_node.named_children:
            if arg.type != "argument":
                continue
            # named argument: keep only the value, matching evidence inputs
            colon_idx = None
            for idx, child in enumerate(arg.children):
                if child.type == ":":
                    colon_idx = idx
                    break
            if colon_idx is not None:
                value = None
                for child in arg.children[colon_idx + 1:]:
                    if child.is_named:
                        value = child
                        break
                args.append(self.text(value).strip() if value is not None else "")
            else:
                args.append(self.text(arg).strip())
        return args

    def _js_args(self, node) -> List[str]:
        args_node = self.field(node, "arguments")
        if args_node is None:
            return []
        return [self.text(child).strip() for child in args_node.named_children
                if child.type != "comment"]

    # -- sequence exit analysis ----------------------------------------
    def _exit_analysis(self, node) -> Tuple[bool, List[Dict[str, Any]]]:
        """Mirror definite exit and implied fall-through conditions.

        A following sibling after ``if (cond) break;`` executes under
        ``cond == false``.  Only straight-line return/throw/break/continue and
        if statements whose arms are clean are considered; loops, switches
        and try/catch stay conservative (no implication).
        """
        if node is None or not self.clean(node):
            return False, []
        t = node.type
        if t in ("return_statement", "throw_statement", "break_statement",
                 "continue_statement"):
            return True, []
        if t in ("block", "statement_block", "else_clause"):
            pending: List[Dict[str, Any]] = []
            for child in node.named_children:
                exits, fall = self._exit_analysis(child)
                if exits:
                    return True, []
                pending.extend(fall)
            return False, pending
        if t == "if_statement":
            cond = self.field(node, "condition")
            if cond is None or not self.clean(cond):
                return False, []
            cons = self.field(node, "consequence")
            alt = self.field(node, "alternative")
            cons_exit, cons_fall = self._exit_analysis(cons)
            alt_exit, alt_fall = self._exit_analysis(alt) if alt is not None else (False, [])
            test = canon_expr(self.text(cond))
            if cons_exit and alt_exit:
                return True, []
            if cons_exit and not alt_exit:
                return False, [{"text": test, "taken": False}] + alt_fall
            if alt_exit and not cons_exit:
                return False, [{"text": test, "taken": True}] + cons_fall
            return False, []
        return False, []

    def _walk_sequence(self, node, ctx: Dict[str, Any]) -> None:
        guards = list(ctx["guards"])
        for child in node.named_children:
            child_ctx = dict(ctx, guards=list(guards))
            self._walk(child, child_ctx)
            exits, fall = self._exit_analysis(child)
            if exits:
                return
            for item in fall:
                if not any(g.get("text") == item.get("text")
                           and bool(g.get("taken")) == bool(item.get("taken"))
                           for g in guards):
                    guards.append(dict(item))

    # -- main walker ----------------------------------------------------
    def walk_all(self) -> None:
        ctx = {"guards": [], "controls": [], "phase": "top", "env": _Env(),
               "owner": None}
        self._walk_sequence(self.root, ctx)

    def _owner_from_ctx(self, ctx) -> Optional[Dict[str, Any]]:
        return ctx.get("owner")

    def _walk_children(self, node, ctx) -> None:
        for child in node.named_children:
            self._walk(child, ctx)

    def _walk_callable(self, node, ctx, kind: str) -> None:
        if self.lang == "csharp":
            owner = self.fn_info.get(node.id)
            capture = kind in ("lambda", "anonymous_method", "local_function")
            phase = "lambda_body" if kind == "lambda" else "method_body"
        else:
            owner = self.fn_info.get(node.id)
            capture = kind in ("lambda", "function_expression", "arrow_function")
            phase = "function_body" if kind == "function" else "lambda_body"
        env = ctx["env"].clone() if capture else _Env()
        if kind == "accessor":
            env.add("value")
        self._add_params(env, node)
        new_ctx = {
            "guards": [], "controls": [], "phase": phase,
            "env": env, "owner": owner,
        }
        self._walk_children(node, new_ctx)

    def _walk(self, node, ctx: Dict[str, Any]) -> None:
        if node is None:
            return
        t = node.type
        if t == "ERROR" or node.is_missing or t == "comment":
            return
        # Callable scopes reset guards/loops/switch contexts and environments.
        if self.lang == "csharp":
            if t in ("method_declaration", "constructor_declaration",
                     "destructor_declaration", "operator_declaration",
                     "conversion_operator_declaration", "local_function_statement"):
                self._walk_callable(node, ctx, "local_function" if t == "local_function_statement" else "method")
                return
            if t in ("lambda_expression", "anonymous_method_expression"):
                self._walk_callable(node, ctx, "lambda" if t == "lambda_expression" else "anonymous_method")
                return
            if t == "accessor_declaration":
                if node.child_by_field_name("body") is not None:
                    self._walk_callable(node, ctx, "accessor")
                else:
                    self._walk_children(node, ctx)
                return
            if t == "property_declaration":
                arrow = None
                for child in node.named_children:
                    if child.type == "arrow_expression_clause":
                        arrow = child
                        break
                if arrow is not None:
                    owner = self.fn_info.get(node.id)
                    env = _Env()
                    self._add_params(env, node)
                    new_ctx = {"guards": [], "controls": [],
                               "phase": "expression_body", "env": env,
                               "owner": owner}
                    self._walk_children(node, new_ctx)
                    return
        else:
            if t in _JS_FUNC_DECL_NODES or t == "method_definition":
                self._walk_callable(node, ctx, "function")
                return
            if t in ("arrow_function", "function_expression", "function"):
                self._walk_callable(node, ctx, t if t == "function" else "lambda")
                return

        # Controlled constructs
        if t == "if_statement":
            self._walk_if(node, ctx)
            return
        if t in ("conditional_expression", "ternary_expression"):
            self._walk_ternary(node, ctx)
            return
        if t == "while_statement":
            self._walk_while(node, ctx)
            return
        if t == "do_statement":
            self._walk_do(node, ctx)
            return
        if t == "for_statement":
            self._walk_for(node, ctx)
            return
        if t == "foreach_statement":
            self._walk_foreach(node, ctx)
            return
        if self.lang == "javascript" and t == "for_in_statement":
            self._walk_js_for_in(node, ctx)
            return
        if t == "switch_statement":
            self._walk_switch(node, ctx)
            return
        if t == "binary_expression":
            self._walk_binary(node, ctx)
            return
        if t in ("invocation_expression", "call_expression"):
            self._walk_call(node, ctx)
            return
        if t in ("object_creation_expression", "new_expression"):
            self._walk_new(node, ctx)
            return
        if t in ("assignment_expression", "augmented_assignment_expression"):
            self._walk_assignment(node, ctx)
            return
        if t in ("postfix_unary_expression", "prefix_unary_expression", "update_expression"):
            self._walk_update(node, ctx)
            return
        if t in ("break_statement", "continue_statement", "return_statement"):
            kind = t.replace("_statement", "")
            self._record_control(node, kind, ctx)
            # still walk return expression for calls
            self._walk_children(node, ctx)
            return
        if t == "goto_statement":
            target = None
            raw = self.text(node).strip()
            m = re.match(r"goto\s+(case|default)\s+(.+?);?$", raw, re.S)
            if m:
                kind = "goto_case" if m.group(1) == "case" else "goto_default"
                target = m.group(2).strip()
                self._record_control(node, kind, ctx, target=target)
            else:
                self._record_control(node, "goto", ctx)
            self._walk_children(node, ctx)
            return
        if t in ("block", "statement_block"):
            ctx["env"].push()
            self._walk_sequence(node, ctx)
            ctx["env"].pop()
            return
        if t == "else_clause":
            self._walk_sequence(node, ctx)
            return
        if t == "variable_declarator":
            nm = self.field(node, "name")
            self._walk_children(node, ctx)
            if nm is not None and nm.type == "identifier":
                ctx["env"].add(self.text(nm).strip())
            return
        if t == "for_statement" and False:
            return
        self._walk_children(node, ctx)

    # -- construct handlers --------------------------------------------
    def _walk_if(self, node, ctx) -> None:
        cond = self.field(node, "condition")
        test = self.text(cond).strip() if self.clean(cond) else None
        branch = self._new_branch("if", node, test, ctx)
        cond_region = _span_node(cond) if cond is not None else None
        if (self.lang == "javascript" and cond is not None
                and cond.type == "parenthesized_expression"):
            named = [c for c in cond.named_children if c.type != "comment"]
            if len(named) == 1:
                cond_region = _span_node(named[0])
        branch["regions"]["condition"] = cond_region
        if test is None:
            branch["uncertain"] = True
            branch["uncertain_reason"] = "syntax_partial"
        self._walk(cond, {**ctx, "phase": "if_test"})
        cons = self.field(node, "consequence")
        alt = self.field(node, "alternative")
        if cons is not None:
            branch["regions"]["consequence"] = _span_node(cons)
            guards = list(ctx["guards"])
            if test is not None:
                guards.append({"text": canon_expr(test), "taken": True})
            self._walk(cons, {**ctx, "guards": guards, "phase": "if_body"})
        if alt is not None:
            alt_region_node = alt
            if alt.type == "else_clause":
                inner = [c for c in alt.named_children if c.type != "comment"]
                if inner:
                    alt_region_node = inner[0]
            branch["regions"]["alternative"] = _span_node(alt_region_node)
            guards = list(ctx["guards"])
            if test is not None:
                guards.append({"text": canon_expr(test), "taken": False})
            self._walk(alt, {**ctx, "guards": guards, "phase": "else_body"})
        self._finish_fact(branch, ctx, test)

    def _walk_ternary(self, node, ctx) -> None:
        cond = self.field(node, "condition")
        test = self.text(cond).strip() if self.clean(cond) else None
        branch = self._new_branch("ternary", node, test, ctx)
        branch["regions"]["condition"] = _span_node(cond) if cond is not None else None
        if test is None:
            branch["uncertain"] = True
            branch["uncertain_reason"] = "syntax_partial"
        self._walk(cond, {**ctx, "phase": "ternary_test"})
        cons = self.field(node, "consequence")
        alt = self.field(node, "alternative")
        if cons is not None:
            branch["regions"]["consequence"] = _span_node(cons)
            guards = list(ctx["guards"])
            if test is not None:
                guards.append({"text": canon_expr(test), "taken": True})
            self._walk(cons, {**ctx, "guards": guards, "phase": "ternary_then"})
        if alt is not None:
            branch["regions"]["alternative"] = _span_node(alt)
            guards = list(ctx["guards"])
            if test is not None:
                guards.append({"text": canon_expr(test), "taken": False})
            self._walk(alt, {**ctx, "guards": guards, "phase": "ternary_else"})
        self._finish_fact(branch, ctx, test)

    def _loop_frame(self, kind: str, branch_id: str, phase: str,
                    test: Optional[str], *, condition_absent: bool = False,
                    condition_repeated: bool = False,
                    iteration_var: Optional[str] = None) -> Dict[str, Any]:
        frame = {"type": "loop", "kind": kind, "branch": branch_id,
                 "phase": phase, "test": test,
                 "condition_absent": bool(condition_absent)}
        if condition_repeated:
            frame["condition_repeated"] = True
        if iteration_var is not None:
            frame["iteration_var"] = iteration_var
        return frame

    def _walk_while(self, node, ctx) -> None:
        cond = self.field(node, "condition")
        test = self.text(cond).strip() if self.clean(cond) else None
        branch = self._new_branch("while", node, test, ctx)
        branch["head"] = "loop"
        branch["regions"]["condition"] = _span_node(cond) if cond is not None else None
        body = self.field(node, "body")
        if body is not None:
            branch["regions"]["body"] = _span_node(body)
        if test is None:
            branch["uncertain"] = True
            branch["uncertain_reason"] = "syntax_partial"
        else:
            branch["flags"] = {"zero_iterations": True, "condition_repeated": True}
        frame = self._loop_frame("while", branch["id"], "condition", canon_expr(test) if test is not None else None,
                                 condition_repeated=True)
        self._walk(cond, {**ctx, "controls": list(ctx["controls"]) + [frame],
                          "phase": "while_condition"})
        frame = dict(frame, phase="body")
        if body is not None:
            self._walk(body, {**ctx, "controls": list(ctx["controls"]) + [frame],
                              "phase": "while_body"})
        self._finish_fact(branch, ctx, test)

    def _walk_do(self, node, ctx) -> None:
        cond = self.field(node, "condition")
        test = self.text(cond).strip() if self.clean(cond) else None
        branch = self._new_branch("do", node, test, ctx)
        branch["head"] = "loop"
        body = self.field(node, "body")
        if body is not None:
            branch["regions"]["body"] = _span_node(body)
        if cond is not None:
            branch["regions"]["condition"] = _span_node(cond)
        if test is None:
            branch["uncertain"] = True
            branch["uncertain_reason"] = "syntax_partial"
        else:
            branch["flags"] = {"first_entry": "before_condition"}
        frame = self._loop_frame("do", branch["id"], "body", canon_expr(test) if test is not None else None)
        if body is not None:
            self._walk(body, {**ctx, "controls": list(ctx["controls"]) + [frame],
                              "phase": "do_body"})
        frame = dict(frame, phase="condition")
        self._walk(cond, {**ctx, "controls": list(ctx["controls"]) + [frame],
                          "phase": "do_condition"})
        self._finish_fact(branch, ctx, test)

    def _js_field_or_none(self, node, name: str):
        child = node.child_by_field_name(name)
        if child is None:
            return None
        if child.type == ";" or (child.type == "empty_statement" and self.lang == "javascript"):
            return None
        return child

    def _walk_for(self, node, ctx) -> None:
        if self.lang == "csharp":
            initializers, _, updates = _for_phases(node)
            cond = self.field(node, "condition")
        else:
            init = self._js_field_or_none(node, "initializer")
            cond = self._js_field_or_none(node, "condition")
            update = self.field(node, "increment") or self.field(node, "update")
            if update is not None and (update.type == ";" or update.type == "empty_statement"):
                update = None
            initializers = [] if init is None else [init]
            updates = [] if update is None else [update]
        cond_text = self.text(cond).strip() if cond is not None and self.clean(cond) else None
        if cond is None:
            test = ""
        elif cond_text is None:
            test = None
        else:
            test = cond_text
        branch = self._new_branch("for", node, test, ctx)
        branch["head"] = "loop"
        for name, items in (("init", initializers), ("update", updates)):
            if items:
                branch["regions"][name] = _phase_ref(items)
        if cond is not None:
            branch["regions"]["condition"] = _span_node(cond)
        body = self.field(node, "body")
        if body is not None:
            branch["regions"]["body"] = _span_node(body)
        if cond is None:
            branch["flags"] = {"condition_absent": True,
                               "condition_repeated": True}
            branch["test"] = ""
        elif cond_text is None:
            branch["uncertain"] = True
            branch["uncertain_reason"] = "syntax_partial"
        else:
            branch["flags"] = {"zero_iterations": True, "condition_absent": False,
                               "condition_repeated": True}
        if cond is None:
            test_c = ""
        elif cond_text is None:
            test_c = None
        else:
            test_c = canon_expr(cond_text)
        ctx["env"].push()
        frame = self._loop_frame("for", branch["id"], "init", test_c,
                                 condition_absent=(cond is None), condition_repeated=True)
        for init in initializers:
            self._walk(init, {**ctx, "controls": list(ctx["controls"]) + [frame],
                              "phase": "for_init"})
        frame = dict(frame, phase="condition")
        if cond is not None:
            self._walk(cond, {**ctx, "controls": list(ctx["controls"]) + [frame],
                              "phase": "for_condition"})
        frame = dict(frame, phase="update")
        for update in updates:
            self._walk(update, {**ctx, "controls": list(ctx["controls"]) + [frame],
                                "phase": "for_update"})
        frame = dict(frame, phase="body")
        if body is not None:
            self._walk(body, {**ctx, "controls": list(ctx["controls"]) + [frame],
                              "phase": "for_body"})
        ctx["env"].pop()
        self._finish_fact(branch, ctx, cond_text if cond is not None else "")

    def _walk_foreach(self, node, ctx) -> None:
        right = self.field(node, "right")
        left = self.field(node, "left")
        test = self.text(right).strip() if self.clean(right) else None
        branch = self._new_branch("foreach", node, test, ctx)
        branch["head"] = "loop"
        if right is not None:
            branch["regions"]["iterable"] = _span_node(right)
        if left is not None:
            branch["regions"]["target"] = _span_node(left)
        body = self.field(node, "body")
        if body is not None:
            branch["regions"]["body"] = _span_node(body)
        if test is None:
            branch["uncertain"] = True
            branch["uncertain_reason"] = "syntax_partial"
        else:
            branch["flags"] = {"zero_iterations": True}
        bound = self._bound_names(left)
        iter_var = self.text(left).strip() if left is not None else None
        branch["iteration_var"] = iter_var
        branch["iteration_var_names"] = bound or ([iter_var] if iter_var else [])
        branch["iterable"] = canon_expr(test) if test is not None else None
        frame = self._loop_frame("foreach", branch["id"], "iterable",
                                 canon_expr(test) if test is not None else None,
                                 iteration_var=iter_var)
        self._walk(right, {**ctx, "controls": list(ctx["controls"]) + [frame],
                           "phase": "foreach_iterable"})
        frame = dict(frame, phase="body")
        ctx["env"].push()
        for name in bound:
            ctx["env"].add(name)
        if body is not None:
            self._walk(body, {**ctx, "controls": list(ctx["controls"]) + [frame],
                              "phase": "foreach_body"})
        ctx["env"].pop()
        self._finish_fact(branch, ctx, test)

    def _walk_js_for_in(self, node, ctx) -> None:
        operator = None
        op_node = self.field(node, "operator")
        if op_node is not None and self.text(op_node).strip() in ("in", "of"):
            operator = self.text(op_node).strip()
        if operator is None:
            for child in node.children:
                if child.type in ("in", "of"):
                    operator = child.type
                    break
        if operator is None:
            raw = self.text(node)
            operator = "in" if re.search(r"\bin\b", raw) else "of"
        kind = "for_in" if operator == "in" else "foreach"
        right = self.field(node, "right")
        left = self.field(node, "left")
        test = self.text(right).strip() if self.clean(right) else None
        branch = self._new_branch(kind, node, test, ctx)
        branch["head"] = "loop"
        if right is not None:
            branch["regions"]["iterable"] = _span_node(right)
        if left is not None:
            branch["regions"]["target"] = _span_node(left)
        body = self.field(node, "body")
        if body is not None:
            branch["regions"]["body"] = _span_node(body)
        if test is None:
            branch["uncertain"] = True
            branch["uncertain_reason"] = "syntax_partial"
        else:
            branch["flags"] = {"zero_iterations": True}
        bound = self._bound_names(left)
        iter_var = self.text(left).strip() if left is not None else None
        branch["iteration_var"] = iter_var
        branch["iteration_var_names"] = bound or ([iter_var] if iter_var else [])
        branch["iterable"] = canon_expr(test) if test is not None else None
        iter_phase = "for_in_iterable" if kind == "for_in" else "foreach_iterable"
        body_phase = "for_in_body" if kind == "for_in" else "foreach_body"
        frame = self._loop_frame(kind, branch["id"], "iterable",
                                 canon_expr(test) if test is not None else None,
                                 iteration_var=iter_var)
        self._walk(right, {**ctx, "controls": list(ctx["controls"]) + [frame],
                           "phase": iter_phase})
        frame = dict(frame, phase="body")
        ctx["env"].push()
        for name in bound:
            ctx["env"].add(name)
        if body is not None:
            self._walk(body, {**ctx, "controls": list(ctx["controls"]) + [frame],
                              "phase": body_phase})
        ctx["env"].pop()
        self._finish_fact(branch, ctx, test)

    def _switch_label_info(self, section) -> Tuple[Dict[str, Any], List[Any]]:
        if self.lang == "csharp":
            raw = self.text(section)
            label_kind = "default" if section.children and section.children[0].type == "default" else "case"
            colon = None
            for idx, child in enumerate(section.children):
                if child.type == ":":
                    colon = idx
                    break
            code_nodes: List[Any] = []
            if colon is not None:
                for child in section.children[colon + 1:]:
                    if child.is_named and child.type not in ("comment",):
                        code_nodes.append(child)
            if label_kind == "default":
                text = ""
            else:
                first = section.children[0] if section.children else section
                if colon is not None:
                    colon_node = section.children[colon]
                    text = self.data[first.end_byte:colon_node.start_byte].decode("utf8", "replace").strip()
                else:
                    text = raw.lstrip()[4:].split(":", 1)[0].strip()
            label = {"kind": label_kind, "text": text,
                     "line": section.start_point[0] + 1,
                     "col": section.start_point[1] + 1}
            return label, code_nodes
        raw = self.text(section)
        label_kind = "default" if section.type == "switch_default" else "case"
        code_nodes: List[Any] = []
        colon_seen = False
        for child in section.children:
            if child.type == ":":
                colon_seen = True
                continue
            if colon_seen and child.is_named and child.type != "comment":
                code_nodes.append(child)
        if label_kind == "default":
            text = ""
        else:
            value = self.field(section, "value")
            text = self.text(value).strip() if value is not None else ""
        label = {"kind": label_kind, "text": text,
                 "line": section.start_point[0] + 1,
                 "col": section.start_point[1] + 1}
        return label, code_nodes

    def _walk_switch(self, node, ctx) -> None:
        selector = self.field(node, "value")
        sel_text = self.text(selector).strip() if self.clean(selector) else None
        branch = self._new_branch("switch", node, sel_text, ctx)
        branch["head"] = "switch"
        if selector is not None:
            branch["regions"]["selector"] = _span_node(selector)
        body = self.field(node, "body")
        if body is not None:
            branch["regions"]["body"] = _span_node(body)
        if sel_text is None:
            branch["uncertain"] = True
            branch["uncertain_reason"] = "syntax_partial"
        labels: List[Dict[str, Any]] = []
        groups: List[Dict[str, Any]] = []
        if body is not None:
            pending: List[Dict[str, Any]] = []
            for section in body.named_children:
                if self.lang == "csharp":
                    if section.type != "switch_section":
                        continue
                else:
                    if section.type not in ("switch_case", "switch_default"):
                        continue
                label, code_nodes = self._switch_label_info(section)
                labels.append(label)
                if code_nodes:
                    code_span = [code_nodes[0].start_point[0] + 1,
                                 code_nodes[0].start_point[1] + 1,
                                 code_nodes[-1].end_point[0] + 1,
                                 code_nodes[-1].end_point[1] + 1,
                                 code_nodes[0].start_byte, code_nodes[-1].end_byte]
                    group_labels = pending + [label]
                    pending = []
                    groups.append({"labels": [dict(x) for x in group_labels],
                                   "shared": len(group_labels) > 1,
                                   "code_span": code_span})
                else:
                    pending.append(label)
            if pending:
                groups.append({"labels": [dict(x) for x in pending],
                               "shared": len(pending) > 1,
                               "code_span": None})
        branch["labels"] = labels
        branch["label_groups"] = groups
        frame = {"type": "switch", "kind": "switch", "branch": branch["id"],
                 "phase": "selector", "selector": canon_expr(sel_text) if sel_text is not None else None,
                 "labels": labels}
        self._walk(selector, {**ctx, "controls": list(ctx["controls"]) + [frame],
                              "phase": "switch_selector"})
        frame = dict(frame, phase="body")
        if body is not None:
            self._walk(body, {**ctx, "controls": list(ctx["controls"]) + [frame],
                              "phase": "switch_body"})
        self._finish_fact(branch, ctx, sel_text)

    def _walk_binary(self, node, ctx) -> None:
        op = None
        op_node = self.field(node, "operator")
        if op_node is not None:
            op = self.text(op_node).strip()
        else:
            for child in node.children:
                if child.type in ("&&", "||"):
                    op = child.type
                    break
        left = self.field(node, "left")
        right = self.field(node, "right")
        if op in ("&&", "||") and left is not None and right is not None:
            self._walk(left, ctx)
            if self.clean(left):
                guard = {"text": canon_expr(self.text(left)), "taken": op == "&&"}
                self._walk(right, {**ctx, "guards": list(ctx["guards"]) + [guard]})
            else:
                self._walk(right, ctx)
            return
        self._walk_children(node, ctx)

    def _walk_call(self, node, ctx) -> None:
        fn = self.field(node, "function")
        callee = self.text(fn).strip() if fn is not None else ""
        name = _last_name(callee)
        args = self._cs_args(node) if self.lang == "csharp" else self._js_args(node)
        clean_node = self.clean(node)
        if clean_node and (callee or name):
            self._record_call(node, callee, name, args, ctx)
        self._walk_children(node, ctx)

    def _walk_new(self, node, ctx) -> None:
        if self.lang == "csharp":
            typ = self.field(node, "type")
            args_node = self.field(node, "arguments")
            args = self._cs_args(node)
        else:
            typ = self.field(node, "constructor")
            args = self._js_args(node)
        callee = self.text(typ).strip() if typ is not None else ""
        name = _last_name(callee)
        if self.clean(node) and callee:
            self._record_call(node, callee, name, args, ctx)
        self._walk_children(node, ctx)

    def _target_qualified(self, target, node, ctx) -> Optional[Any]:
        if target is None:
            return None
        while target.type == "parenthesized_expression":
            inner = None
            for child in target.named_children:
                inner = child
                break
            if inner is None:
                break
            target = inner
        t = target.type
        if self.lang == "csharp":
            if t == "member_access_expression":
                return target
            if t == "identifier":
                name = self.text(target).strip()
                if ctx["env"].has(name):
                    return None
                type_node = self._nearest_type(node)
                if type_node is not None and name in self._fields_of_type(type_node):
                    return target
            return None
        else:
            if t in ("member_expression", "subscript_expression"):
                return target
            if t == "identifier":
                name = self.text(target).strip()
                if ctx["env"].has(name):
                    return None
                type_node = self._nearest_type(node)
                if type_node is not None and name in self._fields_of_type(type_node):
                    return target
            return None

    def _assignment_op(self, node) -> str:
        op_node = self.field(node, "operator")
        if op_node is not None:
            return self.text(op_node).strip()
        allowed = _CS_ASSIGN_OPS if self.lang == "csharp" else _JS_ASSIGN_OPS
        for child in node.children:
            if child.type in allowed or self.text(child).strip() in allowed:
                return self.text(child).strip()
        return ""

    def _walk_assignment(self, node, ctx) -> None:
        left = self.field(node, "left")
        right = self.field(node, "right")
        op = self._assignment_op(node)
        if self.clean(node):
            target = self._target_qualified(left, node, ctx)
            if target is not None and op:
                self._record_write(node, target, op, ctx)
        if left is not None:
            self._walk(left, ctx)
        if right is not None:
            self._walk(right, ctx)

    def _walk_update(self, node, ctx) -> None:
        op = ""
        if self.lang == "csharp":
            for child in node.children:
                if child.type in ("++", "--"):
                    op = child.type
                    break
        else:
            op_node = self.field(node, "operator")
            if op_node is not None:
                op = self.text(op_node).strip()
            else:
                for child in node.children:
                    if child.type in ("++", "--"):
                        op = child.type
                        break
        target = None
        if self.lang == "csharp":
            operand = None
            for child in node.named_children:
                operand = child
                break
        else:
            operand = self.field(node, "argument")
            if operand is None:
                for child in node.named_children:
                    operand = child
                    break
        target = self._target_qualified(operand, node, ctx)
        if op and target is not None and self.clean(node):
            self._record_write(node, target, op, ctx)
        if operand is not None:
            self._walk(operand, ctx)

    # -- result ---------------------------------------------------------
    def result(self) -> Dict[str, Any]:
        def clean_list(items):
            out = []
            for fact in items:
                f = copy.deepcopy(fact)
                f.pop("_frame_forbidden", None)
                out.append(f)
            out.sort(key=lambda f: (f.get("byte", 0), f.get("kind", ""), f.get("col", 0)))
            return out

        branches = clean_list(self.branches)
        calls = clean_list(self.calls)
        writes = clean_list(self.writes)
        controls = clean_list(self.controls)
        owners = sorted((copy.deepcopy(v) for v in self.fn_info.values()),
                        key=lambda o: (o["start_byte"], o["kind"]))
        for b in branches:
            if "regions" in b:
                b["regions"] = {k: v for k, v in b["regions"].items() if v is not None}
        return {
            "language": self.lang,
            "path": self.path,
            "branches": branches,
            "calls": calls,
            "writes": writes,
            "controls": controls,
            "owners": owners,
            "declarations": copy.deepcopy(self.declarations),
            "uncertain_spans": copy.deepcopy(self.uncertain_spans),
            "partial": bool(self.uncertain_spans or self.root.has_error),
        }


def strict_csharp_truth(source: str, path: str = "<memory>") -> Dict[str, Any]:
    oracle = _StrictOracle(source, path, "csharp")
    oracle.walk_all()
    return oracle.result()


def strict_javascript_truth(source: str, path: str = "<memory>") -> Dict[str, Any]:
    oracle = _StrictOracle(source, path, "javascript")
    oracle.walk_all()
    return oracle.result()


# ---------------------------------------------------------------------------
# product trace normalisation / strict comparison
# ---------------------------------------------------------------------------

def _norm_ws_code(text: str) -> str:
    """Collapse whitespace outside string/char literals to one space.

    String and character literals are copied verbatim, so ``"a b"`` can never
    collapse to ``"ab"``; token separation outside literals is retained.
    """
    s = str(text or "").strip()
    out: List[str] = []
    quote = None
    verbatim = False
    i = 0
    pending_space = False
    while i < len(s):
        ch = s[i]
        if quote is not None:
            out.append(ch)
            if quote == '"' and verbatim:
                if ch == '"' and i + 1 < len(s) and s[i + 1] == '"':
                    out.append('"')
                    i += 2
                    continue
                if ch == '"':
                    quote = None
                    verbatim = False
            elif ch == "\\":
                if i + 1 < len(s):
                    out.append(s[i + 1])
                    i += 2
                    continue
            elif ch == quote:
                quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            if pending_space and out:
                out.append(" ")
            pending_space = False
            quote = ch
            verbatim = ch == '"' and i > 0 and s[i - 1] == "@"
            out.append(ch)
        elif ch.isspace():
            pending_space = True
        else:
            if pending_space and out:
                out.append(" ")
            pending_space = False
            out.append(ch)
        i += 1
    return "".join(out).strip()


def _norm_conditions(conditions: Any) -> Optional[List[Dict[str, Any]]]:
    if conditions is None:
        return None
    out = []
    for item in conditions:
        if isinstance(item, dict):
            out.append({"text": canon_expr(str(item.get("text") or "")),
                        "taken": bool(item.get("taken"))})
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            out.append({"text": canon_expr(str(item[0])), "taken": bool(item[1])})
        else:
            out.append({"text": canon_expr(str(item)), "taken": True})
    return out


def _extract_ops(trace_ops: Any) -> List[Dict[str, Any]]:
    """Accept a trace response, one row, or a list of operations/rows."""
    if trace_ops is None:
        return []
    if isinstance(trace_ops, dict):
        if "operations" in trace_ops:
            return [o for o in (trace_ops.get("operations") or []) if isinstance(o, dict)]
        if "rows" in trace_ops:
            out: List[Dict[str, Any]] = []
            for row in trace_ops.get("rows") or []:
                if isinstance(row, dict) and "operations" in row:
                    out.extend(o for o in (row.get("operations") or []) if isinstance(o, dict))
                elif isinstance(row, dict) and "kind" in row:
                    out.append(row)
            return out
        if "kind" in trace_ops and "line" in trace_ops:
            return [trace_ops]
        return []
    if isinstance(trace_ops, (list, tuple)):
        out = []
        for item in trace_ops:
            if isinstance(item, dict):
                if "operations" in item:
                    out.extend(o for o in (item.get("operations") or []) if isinstance(o, dict))
                elif "kind" in item and "line" in item:
                    out.append(item)
        return out
    return []


def _op_path(op: Dict[str, Any]) -> Optional[str]:
    ev = op.get("evidence") or {}
    site = ev.get("site") if isinstance(ev, dict) else None
    if isinstance(site, dict) and site.get("path"):
        return str(site.get("path"))
    if op.get("path"):
        return str(op.get("path"))
    return None


def _op_owner(op: Dict[str, Any], path: str) -> Optional[str]:
    if op.get("owner"):
        return str(op.get("owner"))
    if op.get("function"):
        return str(op.get("function"))
    caller = op.get("caller")
    if not caller:
        return None
    caller = str(caller)
    if caller.startswith("fn:"):
        rest = caller[3:]
        prefix = path + ":"
        if rest.startswith(prefix):
            return rest[len(prefix):]
        return rest
    if "::" in caller:
        return caller.split("::", 1)[1]
    return caller


def _op_site_coords(op: Dict[str, Any]) -> Tuple[Optional[int], Optional[int]]:
    ev = op.get("evidence") or {}
    site = ev.get("site") if isinstance(ev, dict) else None
    line = site.get("line") if isinstance(site, dict) else None
    col = site.get("col") if isinstance(site, dict) else None
    if line is None:
        line = op.get("line")
    if col is None:
        col = op.get("col")
    try:
        return int(line) if line is not None else None, int(col) if col is not None else None
    except (TypeError, ValueError):
        return None, None


def _top_coords(op: Dict[str, Any]) -> Tuple[Optional[int], Optional[int]]:
    try:
        line = int(op.get("line")) if op.get("line") is not None else None
        col = int(op.get("col")) if op.get("col") is not None else None
        return line, col
    except (TypeError, ValueError):
        return None, None


def _evidence(op: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    ev = op.get("evidence")
    return ev if isinstance(ev, dict) else None


def _product_conditions(op: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
    ev = _evidence(op)
    if isinstance(ev, dict) and isinstance(ev.get("conditions"), list):
        return _norm_conditions(ev.get("conditions"))
    if isinstance(op.get("guard_details"), list):
        return _norm_conditions(op.get("guard_details"))
    if isinstance(op.get("conditions"), list):
        return _norm_conditions(op.get("conditions"))
    return None


def _product_call_callee(op: Dict[str, Any]) -> Optional[str]:
    ev = _evidence(op)
    if isinstance(ev, dict):
        target = ev.get("target")
        if isinstance(target, dict) and target.get("text") is not None:
            return str(target.get("text")).strip()
    for key in ("callee_expr", "callee_name"):
        if op.get(key):
            return str(op.get(key)).strip()
    return None


def _product_call_args(op: Dict[str, Any]) -> Tuple[Optional[List[str]], Optional[str]]:
    ev = _evidence(op)
    if not isinstance(ev, dict):
        return None, "evidence_missing"
    inputs = ev.get("inputs")
    if inputs is None:
        if isinstance(op.get("args"), list):
            return [str(a).strip() for a in op["args"]], None
        return None, "inputs_missing"
    if not isinstance(inputs, list):
        return None, "inputs_missing"
    gaps = ev.get("gaps") or []
    if "inputs_truncated" in gaps:
        return None, "inputs_truncated"
    entries = []
    for idx, item in enumerate(inputs):
        if not isinstance(item, dict):
            continue
        if item.get("role") != "argument":
            continue
        arg_index = item.get("arg_index")
        if not isinstance(arg_index, int):
            arg_index = idx
        entries.append((arg_index, idx, str(item.get("text") or "").strip()))
    entries.sort(key=lambda x: (x[0], x[1]))
    return [text for _, _, text in entries], None


def _product_write_lhs(op: Dict[str, Any]) -> Optional[str]:
    ev = _evidence(op)
    if isinstance(ev, dict):
        target = ev.get("target")
        if isinstance(target, dict) and target.get("text") is not None:
            return str(target.get("text")).strip()
    for key in ("display", "lhs"):
        if op.get(key):
            return str(op.get(key)).strip()
    return None


def _scan_assignment_after(text: str, start: int) -> Optional[str]:
    ops = ["??=", "<<=", ">>=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "="]
    i = start
    quote = None
    depth = 0
    while i < len(text):
        ch = text[i]
        if quote is not None:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
            i += 1
            continue
        if ch in "([{":
            depth += 1
            i += 1
            continue
        if ch in ")]}":
            depth = max(0, depth - 1)
            i += 1
            continue
        if depth == 0:
            for op in ops:
                if text.startswith(op, i):
                    # Do not mistake ==, =>, <=, >=, != for assignment.
                    before = text[i - 1] if i > 0 else ""
                    after = text[i + len(op)] if i + len(op) < len(text) else ""
                    if op == "=" and (after == "=" or after == ">" or before in "!<>="):
                        continue
                    return op
        i += 1
    return None


def _write_op_from_text(text: str, lhs: str) -> Optional[str]:
    s = str(text or "").strip().rstrip(";").strip()
    if not s:
        return None
    for op in ("++", "--"):
        if s.startswith(op):
            return op
        if s.endswith(op):
            return op
    pos = s.find(lhs) if lhs else -1
    if pos >= 0:
        after = pos + len(lhs)
        op = _scan_assignment_after(s, after)
        if op:
            return op
        if s[after:].strip() in ("++", "--"):
            return s[after:].strip()
    op = _scan_assignment_after(s, 0)
    if op:
        return op
    if s.endswith("++"):
        return "++"
    if s.endswith("--"):
        return "--"
    return None


def _line_col_to_byte(source: str, line: int, col: int) -> Optional[int]:
    data = source.encode("utf8")
    starts = [0]
    for idx, b in enumerate(data):
        if b == 0x0A:
            starts.append(idx + 1)
    if line < 1 or line > len(starts):
        return None
    return starts[line - 1] + (col - 1)


def _product_write_source(op: Dict[str, Any], case: Dict[str, Any],
                          expected_lhs: str) -> Optional[str]:
    label = op.get("label")
    if isinstance(label, str) and label.strip():
        if not label.lstrip().startswith("写入 "):
            return label.strip()
    # Fall back to the source line beginning at the operation byte column.
    line, col = _op_site_coords(op)
    if line is None or col is None:
        return None
    source_lines = case.get("source", "").splitlines()
    if not (1 <= line <= len(source_lines)):
        return None
    line_bytes = source_lines[line - 1].encode("utf8")
    if not (1 <= col <= len(line_bytes) + 1):
        return None
    frag = line_bytes[col - 1:].decode("utf8", "replace")
    # Prefix update operator may sit just before the target column.
    before = line_bytes[:col - 1].decode("utf8", "replace").rstrip()
    if before.endswith("++") or before.endswith("--"):
        frag = before[-2:] + frag
    semis = _top_level_semicolon(frag)
    if semis >= 0:
        frag = frag[:semis]
    frag = frag.strip()
    return frag or None


def _top_level_semicolon(text: str) -> int:
    quote = None
    depth = 0
    i = 0
    while i < len(text):
        ch = text[i]
        if quote is not None:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
        elif ch in ('"', "'"):
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        elif ch == ";" and depth == 0:
            return i
        i += 1
    return -1


def _product_write_operator(op: Dict[str, Any], case: Dict[str, Any],
                            expected_lhs: str) -> Optional[str]:
    for key in ("operator",):
        if op.get(key):
            return str(op[key]).strip()
    ev = _evidence(op)
    if isinstance(ev, dict) and ev.get("operator"):
        return str(ev["operator"]).strip()
    shape = str(op.get("shape") or "")
    if shape:
        prefix = shape.split("(", 1)[0]
        if prefix.startswith("write:"):
            prefix = prefix[6:]
        if prefix in ("post++", "pre++"):
            return "++"
        if prefix in ("post--", "pre--"):
            return "--"
        if prefix in _CS_ASSIGN_OPS | _JS_ASSIGN_OPS:
            return prefix
    label = op.get("label")
    if isinstance(label, str) and label.strip() and not label.lstrip().startswith("写入 "):
        op_txt = _write_op_from_text(label, expected_lhs)
        if op_txt:
            return op_txt
    src = _product_write_source(op, case, expected_lhs)
    if src:
        return _write_op_from_text(src, expected_lhs)
    return None


def _product_branch_test(op: Dict[str, Any], control: Optional[Dict[str, Any]]) -> Optional[str]:
    if isinstance(control, dict) and control.get("test") is not None:
        return str(control.get("test"))
    ev = _evidence(op)
    if isinstance(ev, dict):
        value = ev.get("value")
        if isinstance(value, dict) and value.get("text") is not None:
            return str(value.get("text"))
    if op.get("test") is not None:
        return str(op.get("test"))
    return None


def _norm_regions(value: Any) -> Optional[Dict[str, List[int]]]:
    if not isinstance(value, dict):
        return None
    out: Dict[str, List[int]] = {}
    for key, span in value.items():
        if span is None:
            continue
        if isinstance(span, (list, tuple)) and len(span) == 6:
            try:
                out[str(key)] = [int(x) for x in span]
            except (TypeError, ValueError):
                return None
        else:
            return None
    return out


def _norm_labels(value: Any) -> Optional[List[Dict[str, Any]]]:
    if value is None:
        return []
    if not isinstance(value, list):
        return None
    out = []
    for item in value:
        if not isinstance(item, dict):
            return None
        try:
            out.append({
                "kind": str(item.get("kind") or ""),
                "text": str(item.get("text") or ""),
                "line": int(item.get("line")),
                "col": int(item.get("col")),
            })
        except (TypeError, ValueError):
            return None
    return out


def _control_phase_for(owner: str, line: int, col: int, source: str,
                       controls: List[Tuple[str, str, Dict[str, List[int]]]]) -> Optional[str]:
    byte = _line_col_to_byte(source, line, col)
    if byte is None:
        return None
    best = None
    for c_owner, c_kind, regions in controls:
        if c_owner != owner:
            continue
        for region, span in regions.items():
            start, end = span[4], span[5]
            if start <= byte < end:
                length = end - start
                if best is None or length < best[0]:
                    best = (length, f"{c_kind}_{region}")
    return best[1] if best is not None else None


def _fact_summary(fact: Dict[str, Any]) -> Dict[str, Any]:
    out = {"kind": fact.get("kind"), "line": fact.get("line"),
           "col": fact.get("col"), "owner": fact.get("owner")}
    for key in ("callee_expr", "lhs", "operator", "test", "path"):
        if fact.get(key) is not None:
            out[key] = fact.get(key)
    return out


def trace_from_expected(case: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Build a product-shaped trace from the independent expectation.

    Used only for self-tests and negative mutations; it is never used to
    define the expectation and is not read by the product.
    """
    path = case["path"]
    ops: List[Dict[str, Any]] = []

    def caller(owner: str) -> str:
        return f"fn:{path}:{owner}"

    def site(line: int, col: int) -> Dict[str, Any]:
        return {"path": path, "line": line, "col": col,
                "end_line": line, "end_col": col + 1}

    for fact in case["expected"].get("branches", []):
        kind = fact["kind"]
        line, col = fact["line"], fact["col"]
        ev: Dict[str, Any] = {
            "version": "ca-evidence-1", "site": site(line, col),
            "conditions": [dict(g) for g in fact.get("guards") or []],
            "value": {"text": fact.get("test", "")},
            "gaps": [], "more": False,
        }
        if kind in ("if", "ternary"):
            ev["target"] = {"text": fact.get("test", "")}
        else:
            control: Dict[str, Any] = {
                "kind": kind, "test": fact.get("test", ""),
                "head": fact.get("head") or ("switch" if kind == "switch" else "loop"),
                "regions": {k: list(v) for k, v in (fact.get("regions") or {}).items()},
            }
            for key, val in (fact.get("flags") or {}).items():
                control[key] = val
            if kind == "switch":
                control["labels"] = [dict(x) for x in fact.get("labels") or []]
            ev["control"] = control
        ops.append({
            "id": f"op:{path}:L{line}:C{col}:branch:1",
            "caller": caller(fact["owner"]), "kind": "branch",
            "label": "条件分支 · " + str(fact.get("test", "")),
            "path": path, "line": line, "col": col, "guards": [],
            "evidence": ev,
        })
    for fact in case["expected"].get("calls", []):
        line, col = fact["line"], fact["col"]
        args = list(fact.get("args") or [])
        inputs = [{
            "slot": f"arg{i}", "role": "argument", "arg_index": i,
            "text": arg, "named": False,
        } for i, arg in enumerate(args)]
        ev = {
            "version": "ca-evidence-1", "site": site(line, col),
            "target": {"text": fact.get("callee_expr") or fact.get("callee_name") or ""},
            "value": {"text": fact.get("callee_expr") or ""},
            "conditions": [dict(g) for g in fact.get("guards") or []],
            "inputs": inputs, "gaps": [], "more": False,
        }
        ops.append({
            "id": f"op:{path}:L{line}:C{col}:call:1",
            "caller": caller(fact["owner"]), "kind": "call",
            "label": "调用 " + str(fact.get("callee_expr") or "") + "(…)",
            "path": path, "line": line, "col": col, "guards": [],
            "evidence": ev,
        })
    for fact in case["expected"].get("writes", []):
        line, col = fact["line"], fact["col"]
        source = fact.get("source") or f"{fact.get('lhs')} {fact.get('operator')}"
        shape = f"{fact.get('operator')}(...)"
        if fact.get("operator") in ("++", "--"):
            shape = f"post{fact.get('operator')}(...)"
        ev = {
            "version": "ca-evidence-1", "site": site(line, col),
            "target": {"text": fact.get("lhs") or ""},
            "value": {"text": source},
            "conditions": [dict(g) for g in fact.get("guards") or []],
            "inputs": [], "gaps": [], "more": False,
        }
        ops.append({
            "id": f"op:{path}:L{line}:C{col}:write:1",
            "caller": caller(fact["owner"]), "kind": "write",
            "label": source, "shape": shape, "path": path,
            "line": line, "col": col, "guards": [],
            "source_line": " " * (max(1, col) - 1) + source + ";",
            "evidence": ev,
        })
    return ops


def _match_facts(expected: List[Dict[str, Any]], product: List[Dict[str, Any]],
                 keyfunc) -> Tuple[List[Tuple[int, int]], List[int], List[int]]:
    adjacency: List[List[int]] = []
    for exp in expected:
        key = keyfunc(exp, exp)
        adjacency.append([j for j, prod in enumerate(product) if keyfunc(exp, prod) == key])
    match_product = [-1] * len(product)
    matched_exp = [False] * len(expected)

    def augment(i: int, seen: List[bool]) -> bool:
        for j in adjacency[i]:
            if seen[j]:
                continue
            seen[j] = True
            if match_product[j] == -1 or augment(match_product[j], seen):
                match_product[j] = i
                return True
        return False

    for i in range(len(expected)):
        if augment(i, [False] * len(product)):
            matched_exp[i] = True
    pairs = sorted(((i, j) for j, i in enumerate(match_product) if i != -1),
                   key=lambda x: x[0])
    unmatched_exp = [i for i, ok in enumerate(matched_exp) if not ok]
    unmatched_prod = [j for j, i in enumerate(match_product) if i == -1]
    return pairs, unmatched_exp, unmatched_prod


def verify_product_case(case: Dict[str, Any], trace_ops: Any) -> Dict[str, Any]:
    """Compare public trace(evidence=True) operations with the truth table."""
    expected = case.get("expected") or {}
    path = case.get("path") or expected.get("path")
    source = case.get("source") or ""
    ops = _extract_ops(trace_ops)
    failures: List[Dict[str, Any]] = []
    lists: Dict[str, List[Dict[str, Any]]] = {
        "missing": [], "unexpected": [], "wrong_owner": [], "wrong_phase": [],
        "wrong_guards": [], "forbidden_conditions": [], "wrong_kind": [],
        "wrong_test": [], "wrong_control": [], "wrong_regions": [],
        "wrong_labels": [], "wrong_flags": [], "wrong_args": [],
        "wrong_callee": [], "wrong_lhs": [], "wrong_operator": [],
        "wrong_source": [], "missing_evidence": [], "coordinate_mismatch": [],
        "wrong_path": [], "duplicates": [],
    }

    def fail(code: str, message: str, fact: Dict[str, Any],
             expected_value: Any = None, actual_value: Any = None) -> None:
        entry = {"code": code, "message": message, "fact": _fact_summary(fact)}
        if expected_value is not None:
            entry["expected"] = expected_value
        if actual_value is not None:
            entry["actual"] = actual_value
        failures.append(entry)
        if code in lists:
            lists[code].append(entry)

    product: List[Dict[str, Any]] = []
    for op in ops:
        kind = op.get("kind")
        if kind not in ("branch", "call", "write"):
            continue
        line, col = _op_site_coords(op)
        top_line, top_col = _top_coords(op)
        ev = _evidence(op)
        info: Dict[str, Any] = {
            "raw": op, "kind": kind, "line": line, "col": col,
            "top_line": top_line, "top_col": top_col,
            "path": _op_path(op), "owner": _op_owner(op, path or ""),
            "evidence": ev, "control": None, "guards": None,
        }
        if line is None or col is None:
            fail("coordinate_mismatch", "operation has no usable coordinates",
                 {"kind": kind, "line": top_line, "col": top_col})
            continue
        if top_line is not None and top_col is not None:
            if (top_line, top_col) != (line, col):
                fail("coordinate_mismatch",
                     "top-level line/col and evidence.site disagree",
                     {"kind": kind, "line": line, "col": col},
                     [top_line, top_col], [line, col])
        info["guards"] = _product_conditions(op)
        if isinstance(ev, dict) and isinstance(ev.get("control"), dict):
            info["control"] = ev.get("control")
        product.append(info)

    # Product control regions (for phase attribution).
    controls_by_owner: List[Tuple[str, str, Dict[str, List[int]]]] = []
    for info in product:
        if info["kind"] != "branch" or not isinstance(info["control"], dict):
            continue
        ctl = info["control"]
        regions = _norm_regions(ctl.get("regions")) or {}
        controls_by_owner.append((info["owner"] or "", str(ctl.get("kind") or ""), regions))

    exp_branches = list(expected.get("branches", []))
    exp_calls = list(expected.get("calls", []))
    exp_writes = list(expected.get("writes", []))
    prod_branches = [p for p in product if p["kind"] == "branch"]
    prod_calls = [p for p in product if p["kind"] == "call"]
    prod_writes = [p for p in product if p["kind"] == "write"]

    def pos_key(exp: Dict[str, Any], prod: Dict[str, Any]):
        return (prod.get("line"), prod.get("col"))

    plain_key = lambda e, p: (p.get("line"), p.get("col"))

    def kind_pos_key(kind: str):
        return lambda e, p: (p.get("kind"), p.get("line"), p.get("col"))

    matched_all: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    for exp_list, prod_list, keyfunc, label in (
            (exp_branches, prod_branches, plain_key, "branch"),
            (exp_calls, prod_calls, kind_pos_key("call"), "call"),
            (exp_writes, prod_writes, kind_pos_key("write"), "write")):
        pairs, unmatched_exp, unmatched_prod = _match_facts(
            exp_list, prod_list, keyfunc)
        matched_all.extend((exp_list[i], prod_list[j]) for i, j in pairs)
        for i in unmatched_exp:
            entry = {"reason": "missing", **_fact_summary(exp_list[i]),
                     "path": path}
            # Missing entries do not have failure codes; they still fail ok.
            lists["missing"].append(entry)
        for j in unmatched_prod:
            prod = prod_list[j]
            is_dup = False
            for exp in exp_list:
                if label == "branch" and (exp.get("line"), exp.get("col")) == (prod.get("line"), prod.get("col")):
                    is_dup = True
                if label in ("call", "write") and (exp.get("line"), exp.get("col")) == (prod.get("line"), prod.get("col")):
                    is_dup = True
            partial = bool(case.get("allow_partial") or expected.get("partial"))
            if partial and not is_dup and prod.get("path") in (None, path):
                # Recovered syntax may surface extra operations outside the
                # controlled clean region; they are not counted against truth.
                lists.setdefault("ignored_unexpected", []).append(_fact_summary(prod))
                continue
            entry = {"reason": "duplicate_at_expected_position" if is_dup else "unexpected_operation",
                     **_fact_summary(prod), "path": prod.get("path")}
            lists["unexpected"].append(entry)
            if is_dup:
                lists["duplicates"].append(entry)

    for exp, prod in matched_all:
        prod_owner = prod.get("owner")
        if prod.get("path") not in (None, path):
            fail("wrong_path", "operation belongs to another path", exp,
                 path, prod.get("path"))
        if prod_owner != exp.get("owner"):
            fail("wrong_owner", "owner/caller declaration differs", exp,
                 exp.get("owner"), prod_owner)
        exp_guards = _norm_conditions(exp.get("guards") or [])
        prod_guards = prod.get("guards")
        if prod_guards is None:
            fail("missing_evidence", "evidence.conditions is missing", exp,
                 exp_guards, None)
        else:
            if prod_guards != exp_guards:
                fail("wrong_guards", "outer conditions differ", exp,
                     exp_guards, prod_guards)
        for cond in prod_guards or []:
            if cond["text"] in set(exp.get("must_not_conditions") or []):
                fail("forbidden_conditions",
                     "condition that must not exist is present", exp,
                     exp.get("must_not_conditions"), cond["text"])
        exp_phase = exp.get("control_phase")
        actual_phase = _control_phase_for(prod_owner or "",
                                          int(prod["line"]), int(prod["col"]),
                                          source, controls_by_owner)
        if actual_phase != exp_phase:
            fail("wrong_phase", "operation attributed to a different region",
                 exp, exp_phase, actual_phase)

        kind = exp.get("kind")
        if kind in ("branch", "if", "ternary", "for", "foreach", "while",
                    "switch", "do", "for_in"):
            ctl = prod.get("control")
            is_control_branch = kind not in ("if", "ternary")
            if is_control_branch:
                if not isinstance(ctl, dict):
                    fail("wrong_kind", "loop/switch branch lacks evidence.control",
                         exp, kind, None)
                    fail("wrong_control", "evidence.control missing", exp)
                    continue
                actual_kind = str(ctl.get("kind") or "")
                if actual_kind != kind:
                    fail("wrong_kind", "branch kind differs", exp, kind, actual_kind)
                # test
                actual_test = _product_branch_test(prod["raw"], ctl)
                if actual_test is None:
                    fail("wrong_test", "branch test missing", exp,
                         exp.get("test"), None)
                elif canon_expr(actual_test) != canon_expr(exp.get("test", "")):
                    fail("wrong_test", "branch test differs", exp,
                         exp.get("test"), canon_expr(actual_test))
                # control head
                exp_head = exp.get("head")
                actual_head = ctl.get("head")
                if exp_head is not None and actual_head != exp_head:
                    fail("wrong_control", "control head differs", exp,
                         exp_head, actual_head)
                # regions
                exp_regions = _norm_regions(exp.get("regions")) or {}
                actual_regions = _norm_regions(ctl.get("regions"))
                if actual_regions is None:
                    fail("wrong_regions", "control regions malformed", exp,
                         exp_regions, ctl.get("regions"))
                elif actual_regions != exp_regions:
                    fail("wrong_regions", "control regions differ", exp,
                         exp_regions, actual_regions)
                # flags
                for key, val in (exp.get("flags") or {}).items():
                    actual = ctl.get(key)
                    if isinstance(val, bool):
                        if val is True and actual is not True:
                            fail("wrong_flags", f"flag {key} must be true", exp,
                                 val, actual)
                        elif val is False and actual is True:
                            fail("wrong_flags", f"flag {key} must not be true", exp,
                                 val, actual)
                    elif actual != val:
                        fail("wrong_flags", f"flag {key} differs", exp, val, actual)
                exp_flags = exp.get("flags") or {}
                if kind in ("while", "foreach", "for_in", "switch") and ctl.get("condition_absent") is True:
                    fail("wrong_flags", "condition_absent set on a non-for loop", exp)
                if kind == "do" and ctl.get("zero_iterations") is True:
                    fail("wrong_flags", "do-while marked as zero-iteration", exp)
                if kind == "do" and ctl.get("condition_repeated") is False:
                    fail("wrong_flags", "do-while condition marked non-repeated", exp)
                if kind in ("for", "foreach", "while", "for_in") and ctl.get("zero_iterations") is False:
                    fail("wrong_flags", "loop marked as never zero-iteration", exp)
                # labels
                exp_labels = exp.get("labels") or []
                actual_labels = _norm_labels(ctl.get("labels")) if kind == "switch" else _norm_labels(ctl.get("labels"))
                if kind == "switch":
                    if actual_labels is None:
                        fail("wrong_labels", "switch labels malformed", exp,
                             exp_labels, ctl.get("labels"))
                    elif actual_labels != exp_labels:
                        fail("wrong_labels", "switch labels differ", exp,
                             exp_labels, actual_labels)
                else:
                    if actual_labels:
                        fail("wrong_labels", "unexpected labels on loop control",
                             exp, [], actual_labels)
                if ctl.get("uncertain_reason") and not exp.get("uncertain"):
                    fail("wrong_control", "control marked uncertain unexpectedly",
                         exp, None, ctl.get("uncertain_reason"))
            else:
                # if / ternary
                advertised = None
                if isinstance(ctl, dict) and ctl.get("kind"):
                    advertised = str(ctl.get("kind"))
                elif prod["raw"].get("branch_kind"):
                    advertised = str(prod["raw"].get("branch_kind"))
                elif isinstance(prod.get("evidence"), dict) and prod["evidence"].get("branch_kind"):
                    advertised = str(prod["evidence"].get("branch_kind"))
                if is_control_branch is False:
                    pass
                if isinstance(ctl, dict) and advertised not in ("if", "ternary", kind):
                    fail("wrong_kind", "advertised branch kind differs", exp,
                         kind, advertised)
                elif advertised is not None and advertised != kind:
                    # Trace payloads may not advertise if vs ternary; when
                    # they do, require an exact match.
                    fail("wrong_kind", "advertised branch kind differs", exp,
                         kind, advertised)
                actual_test = _product_branch_test(prod["raw"], ctl)
                if actual_test is None:
                    fail("wrong_test", "branch test missing", exp,
                         exp.get("test"), None)
                elif canon_expr(actual_test) != canon_expr(exp.get("test", "")):
                    fail("wrong_test", "branch test differs", exp,
                         exp.get("test"), canon_expr(actual_test))
            continue

        if kind == "call":
            actual_callee = _product_call_callee(prod["raw"])
            if actual_callee is None:
                fail("wrong_callee", "call callee missing", exp,
                     exp.get("callee_expr"), None)
            else:
                if canon_expr(actual_callee) != canon_expr(exp.get("callee_expr", "")):
                    fail("wrong_callee", "call callee differs", exp,
                         exp.get("callee_expr"), actual_callee)
                actual_name = _last_name(actual_callee)
                if actual_name != exp.get("callee_name"):
                    fail("wrong_callee", "call callee name differs", exp,
                         exp.get("callee_name"), actual_name)
            actual_args, arg_err = _product_call_args(prod["raw"])
            if actual_args is None:
                fail("wrong_args", f"call arguments unavailable: {arg_err}", exp,
                     exp.get("args"), None)
            else:
                norm_actual = [canon_expr(a) for a in actual_args]
                norm_exp = [canon_expr(a) for a in (exp.get("args") or [])]
                if norm_actual != norm_exp:
                    fail("wrong_args", "call arguments differ", exp,
                         exp.get("args"), actual_args)
        elif kind == "write":
            actual_lhs = _product_write_lhs(prod["raw"])
            if actual_lhs is None:
                fail("wrong_lhs", "write lhs missing", exp, exp.get("lhs"), None)
            elif actual_lhs.strip() != str(exp.get("lhs") or "").strip():
                fail("wrong_lhs", "write lhs differs", exp,
                     exp.get("lhs"), actual_lhs)
            actual_op = _product_write_operator(prod["raw"], case,
                                                str(exp.get("lhs") or ""))
            if actual_op is None:
                fail("wrong_operator", "write operator unavailable", exp,
                     exp.get("operator"), None)
            elif actual_op != exp.get("operator"):
                fail("wrong_operator", "write operator differs", exp,
                     exp.get("operator"), actual_op)
            actual_src = _product_write_source(prod["raw"], case,
                                               str(exp.get("lhs") or ""))
            if actual_src is None:
                fail("wrong_source", "write source unavailable", exp,
                     exp.get("source"), None)
            elif _norm_ws_code(actual_src) != _norm_ws_code(exp.get("source") or ""):
                fail("wrong_source", "write source/rhs differs", exp,
                     exp.get("source"), actual_src)

    # Anything not matched is already in missing/unexpected; ok requires all
    # comparison lists empty too.
    ok = not failures and not lists["missing"] and not lists["unexpected"]
    expected_controls = expected.get("controls") or []
    result = {
        "ok": bool(ok),
        "case_id": case.get("id"),
        "path": path,
        "failures": failures,
        "missing": lists["missing"],
        "unexpected": lists["unexpected"],
        "wrong_owner": lists["wrong_owner"],
        "wrong_phase": lists["wrong_phase"],
        "wrong_guards": lists["wrong_guards"],
        "forbidden_conditions": lists["forbidden_conditions"],
        "wrong_kind": lists["wrong_kind"],
        "wrong_test": lists["wrong_test"],
        "wrong_control": lists["wrong_control"],
        "wrong_regions": lists["wrong_regions"],
        "wrong_labels": lists["wrong_labels"],
        "wrong_flags": lists["wrong_flags"],
        "wrong_args": lists["wrong_args"],
        "wrong_callee": lists["wrong_callee"],
        "wrong_lhs": lists["wrong_lhs"],
        "wrong_operator": lists["wrong_operator"],
        "wrong_source": lists["wrong_source"],
        "missing_evidence": lists["missing_evidence"],
        "coordinate_mismatch": lists["coordinate_mismatch"],
        "wrong_path": lists["wrong_path"],
        "duplicates": lists["duplicates"],
        "ignored_unexpected": lists.get("ignored_unexpected", []),
        "counts": {
            "expected_branches": len(exp_branches),
            "expected_calls": len(exp_calls),
            "expected_writes": len(exp_writes),
            "expected_controls_source_only": len(expected_controls),
            "product_operations": len(product),
            "matched": len(matched_all),
        },
    }
    return result


# ---------------------------------------------------------------------------
# negative checks: mutate product-shaped results in memory, require rejection
# ---------------------------------------------------------------------------

def _clone_ops(case: Dict[str, Any]) -> List[Dict[str, Any]]:
    return copy.deepcopy(trace_from_expected(case))


def _find_case(cases: List[Dict[str, Any]], group: str, shape: str,
               variant_kind: str = "base") -> Optional[Dict[str, Any]]:
    for case in cases:
        if (case.get("group") == group and case.get("template") == shape
                and case.get("variant_kind") == variant_kind):
            return case
    return None


def _ops_of_kind(ops: List[Dict[str, Any]], kind: str) -> List[Dict[str, Any]]:
    return [o for o in ops if o.get("kind") == kind]


def _evidence_control(op: Dict[str, Any]) -> Dict[str, Any]:
    return (op.get("evidence") or {}).setdefault("control", {})


def _shift_op_copy(op: Dict[str, Any], delta_col: int = 2,
                   delta_line: int = 0) -> Dict[str, Any]:
    out = copy.deepcopy(op)
    out["line"] = int(out.get("line") or 1) + delta_line
    out["col"] = int(out.get("col") or 1) + delta_col
    out["id"] = f"{out.get('id', 'op')}-shifted"
    ev = out.get("evidence")
    if isinstance(ev, dict) and isinstance(ev.get("site"), dict):
        ev["site"]["line"] = out["line"]
        ev["site"]["col"] = out["col"]
    return out


def negative_checks(cases: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Run at least 12 classes of trace mutations against the strict comparator.

    Every mutation is applied to an in-memory copy built from the independent
    expectation (product-shaped); no frozen file is touched.
    """
    cases = list(cases)
    # The frozen full set always contains the base shapes.  If a caller passes
    # only a split subset, fall back to the deterministic generator so the
    # minimum set of negative classes is still exercised.
    needed = [
        ("cs_foreach", "basic_block"), ("cs_for", "minimal"),
        ("cs_while", "expr_body"), ("cs_switch", "shared_minimal"),
        ("cs_owner", "overloads_separate"), ("cs_foreach", "if_else"),
        ("cs_for", "minimal"), ("cs_combo", "string_space"),
        ("cs_combo", "write_ops"), ("cs_switch", "shared_minimal"),
    ]
    def _has(group, shape):
        return any(c.get("group") == group and c.get("template") == shape
                   and c.get("variant_kind") == "base" for c in cases)
    if any(not _has(g, sh) for g, sh in needed):
        known = {c.get("id") for c in cases}
        for extra in generate_cases(SEEDS[0]):
            if extra.get("variant_kind") == "base" and extra.get("id") not in known:
                cases.append(extra)
    out: List[Dict[str, Any]] = []

    def record(mid: str, mutation: str, case: Dict[str, Any],
               ops: List[Dict[str, Any]], expected_reason: str) -> None:
        res = verify_product_case(case, ops)
        codes = sorted({f.get("code") for f in res.get("failures") or []}
                       | ({"missing"} if res.get("missing") else set())
                       | ({"unexpected"} if res.get("unexpected") else set()))
        rejected = not res.get("ok")
        observed = ", ".join(codes) if codes else "ok"
        out.append({
            "id": mid, "mutation": mutation,
            "case_id": case.get("id"), "path": case.get("path"),
            "expected_reason": expected_reason,
            "observed_reason": observed,
            "observed_codes": codes,
            "rejected": bool(rejected),
            "exit_code": 0 if rejected else 1,
            "failure_count": len(res.get("failures") or []) + len(res.get("missing") or []) + len(res.get("unexpected") or []),
        })

    # 1 delete one foreach
    case = _find_case(cases, "cs_foreach", "basic_block")
    if case:
        ops = _clone_ops(case)
        ops = [o for o in ops if not (o.get("kind") == "branch"
                                      and _evidence_control(o).get("kind") == "foreach")]
        record("neg-delete-foreach", "删除一处 foreach 分支操作", case, ops,
               "missing foreach branch")

    # 2 duplicate an operation at the same position
    case = _find_case(cases, "cs_foreach", "basic_block")
    if case:
        ops = _clone_ops(case)
        calls = _ops_of_kind(ops, "call")
        if calls:
            dup = copy.deepcopy(calls[0])
            dup["id"] = str(dup.get("id")) + "-dup"
            ops.append(dup)
        record("neg-duplicate-same-position", "在同一坐标复制一条操作", case, ops,
               "unexpected duplicate")

    # 3 turn for into if
    case = _find_case(cases, "cs_for", "minimal")
    if case:
        ops = _clone_ops(case)
        for op in ops:
            if op.get("kind") == "branch":
                ctl = _evidence_control(op)
                if ctl.get("kind") == "for":
                    ctl["kind"] = "if"
                    break
        record("neg-for-as-if", "把 for 控制记录的 kind 改成 if", case, ops,
               "wrong_kind for loop branch")

    # 4 treat a collection expression as boolean truth
    case = _find_case(cases, "cs_foreach", "basic_block")
    if case:
        ops = _clone_ops(case)
        for op in ops:
            if op.get("kind") == "branch":
                ctl = _evidence_control(op)
                if ctl.get("kind") == "foreach":
                    ctl["kind"] = "while"
                    ctl["test"] = "true"
                    ev = op.setdefault("evidence", {})
                    ev["value"] = {"text": "true"}
            elif op.get("kind") == "call":
                ev = op.setdefault("evidence", {})
                ev.setdefault("conditions", []).append({"text": "xs", "taken": True})
        record("neg-collection-as-truth",
               "把 foreach 集合表达式当成布尔真（while true + xs 条件）", case, ops,
               "wrong_kind/wrong_test/forbidden_conditions/wrong_guards")

    # 5 attribute the test call to the body
    case = _find_case(cases, "cs_while", "expr_body")
    if case:
        ops = _clone_ops(case)
        calls = _ops_of_kind(ops, "call")
        test_call = next((c for c in calls if (c.get("evidence") or {}).get("target", {}).get("text") == "Test"), None)
        branch = next((o for o in ops if o.get("kind") == "branch"), None)
        if branch is not None and test_call is not None:
            ctl = _evidence_control(branch)
            # Drop the condition region and expand body to start at the test
            # call, so the test call is attributed to the loop body.
            test_line, test_col = _op_site_coords(test_call)
            body = ctl.get("regions", {}).get("body")
            if body:
                ctl["regions"] = {"body": [test_line, test_col, body[2], body[3], body[4], body[5]]}
                # recompute start byte approximately from test call position
                src = case.get("source", "")
                start_byte = _line_col_to_byte(src, test_line, test_col)
                if start_byte is not None:
                    ctl["regions"]["body"][4] = start_byte
        record("neg-test-call-as-body",
               "删除 while 条件区并把测试调用划入 body 区", case, ops,
               "wrong_phase/wrong_regions")

    # 6 default written as negation of the previous label
    case = _find_case(cases, "cs_switch", "shared_minimal")
    if case:
        ops = _clone_ops(case)
        for op in ops:
            if op.get("kind") == "call":
                target = (op.get("evidence") or {}).get("target", {}).get("text")
                if target == "Skip":
                    ev = op.setdefault("evidence", {})
                    ev.setdefault("conditions", []).append(
                        {"text": "!(Pick() == 1)", "taken": True})
        record("neg-default-as-negation",
               "给 default 区调用附加“上一标签取反”条件", case, ops,
               "forbidden_conditions/wrong_guards")

    # 7 drop one shared label
    case = _find_case(cases, "cs_switch", "shared_minimal")
    if case:
        ops = _clone_ops(case)
        for op in ops:
            if op.get("kind") == "branch":
                ctl = _evidence_control(op)
                if ctl.get("kind") == "switch" and len(ctl.get("labels") or []) >= 2:
                    ctl["labels"] = [x for x in ctl["labels"] if not (
                        x.get("kind") == "case" and x.get("text") == "1")]
                    break
        record("neg-missing-shared-label", "删除共享标签中的 case 1", case, ops,
               "wrong_labels")

    # 8 misattribute an operation to a same-name overload
    case = _find_case(cases, "cs_owner", "overloads_separate")
    if case:
        ops = _clone_ops(case)
        for op in ops:
            caller = str(op.get("caller") or "")
            if "@" in caller:
                first = caller.split("@", 1)[0]
                op["caller"] = first
                break
        record("neg-overload-wrong-owner", "把同名重载中的调用归到第一个重载", case, ops,
               "wrong_owner")

    # 9 omit the for update region (and therefore update phase)
    case = _find_case(cases, "cs_for", "minimal")
    if case:
        ops = _clone_ops(case)
        for op in ops:
            if op.get("kind") == "branch":
                ctl = _evidence_control(op)
                if ctl.get("kind") == "for":
                    ctl.get("regions", {}).pop("update", None)
                    break
        record("neg-missing-update-region", "删除 for 的 update 区域", case, ops,
               "wrong_regions/wrong_phase")

    # 10 swap positive/negative arms
    case = _find_case(cases, "cs_foreach", "if_else")
    if case:
        ops = _clone_ops(case)
        for op in ops:
            for cond in (op.get("evidence") or {}).get("conditions") or []:
                if cond.get("text") == "Flag(x)":
                    cond["taken"] = not bool(cond.get("taken"))
        record("neg-swap-arms", "互换 if/else 两臂条件的 taken 方向", case, ops,
               "wrong_guards")

    # 11 tamper with a space inside a string literal
    case = _find_case(cases, "cs_combo", "string_space")
    if case:
        ops = _clone_ops(case)
        for op in ops:
            if op.get("kind") == "call":
                ev = op.setdefault("evidence", {})
                for item in ev.get("inputs") or []:
                    if item.get("text") == '"a b"':
                        item["text"] = '"ab"'
        record("neg-string-space", "把字符串参数 \"a b\" 篡改为 \"ab\"", case, ops,
               "wrong_args")

    # 12 drop an old hit while adding a new one (count-preserving theft)
    case = _find_case(cases, "cs_for", "minimal")
    if case:
        ops = _clone_ops(case)
        calls = _ops_of_kind(ops, "call")
        if len(calls) >= 2:
            removed = calls[0]
            ops = [o for o in ops if o is not removed]
            ops.append(_shift_op_copy(removed, delta_col=40, delta_line=0))
        record("neg-drop-old-add-new",
               "删除旧命中并冒充新增一条同数量操作", case, ops,
               "missing old hit and unexpected new op")

    # 13 write operator / rhs substitution
    case = _find_case(cases, "cs_combo", "write_ops")
    if case:
        ops = _clone_ops(case)
        for op in ops:
            if op.get("kind") == "write":
                label = str(op.get("label") or "")
                if "+=" in label:
                    op["label"] = label.replace("+=", "=", 1)
                    ev = op.setdefault("evidence", {})
                    if isinstance(ev.get("value"), dict):
                        ev["value"]["text"] = ev["value"].get("text", "").replace("+=", "=", 1)
                    op["shape"] = "=(...)"
                    break
        record("neg-write-operator", "把写入运算符 += 改成 =", case, ops,
               "wrong_operator/wrong_source")

    # 14 change the branch test expression while keeping coordinates
    case = _find_case(cases, "cs_switch", "shared_minimal")
    if case:
        ops = _clone_ops(case)
        for op in ops:
            if op.get("kind") == "branch":
                ctl = _evidence_control(op)
                if ctl.get("kind") == "switch":
                    ctl["test"] = "Other()"
                    break
        record("neg-test-text", "只改控制测试表达式、不改坐标", case, ops,
               "wrong_test")

    # 15 delete the default call entirely (new-count masking)
    case = _find_case(cases, "cs_switch", "shared_minimal")
    if case:
        ops = _clone_ops(case)
        ops = [o for o in ops if not (
            o.get("kind") == "call"
            and (o.get("evidence") or {}).get("target", {}).get("text") == "Skip")]
        record("neg-delete-default-call", "删除 default 区调用但保留分支", case, ops,
               "missing default call")

    return out


# ---------------------------------------------------------------------------
# expectation-vs-strict-truth diagnostic and optional product runner
# ---------------------------------------------------------------------------

def compare_expected_to_truth(case: Dict[str, Any],
                              truth: Optional[Dict[str, Any]] = None) -> List[str]:
    """Return a list of mismatches between a case table and strict truth.

    Used by tests and ``selfcheck``.  Extra diagnostic keys in strict truth
    (label_groups code spans, owner spans, etc.) are intentionally ignored.
    """
    if truth is None:
        if case.get("language") == "javascript":
            truth = strict_javascript_truth(case["source"], case["path"])
        else:
            truth = strict_csharp_truth(case["source"], case["path"])
    exp = case.get("expected") or {}
    owner = case.get("query_owner")
    diffs: List[str] = []

    def norm_ctx(x):
        if isinstance(x, dict):
            return {k: norm_ctx(v) for k, v in x.items() if k != "code_span"}
        if isinstance(x, list):
            return [norm_ctx(v) for v in x]
        return x

    fields = {
        "branches": ["kind", "line", "col", "owner", "test", "guards", "phase",
                     "control_phase", "loop_context", "switch_context", "flags",
                     "iteration_var", "iteration_var_names", "iterable",
                     "labels", "label_groups", "must_not_conditions", "head",
                     "regions"],
        "calls": ["kind", "line", "col", "owner", "callee_expr", "callee_name",
                  "args", "guards", "phase", "control_phase", "loop_context",
                  "switch_context", "must_not_conditions"],
        "writes": ["kind", "line", "col", "owner", "lhs", "operator", "source",
                   "guards", "phase", "control_phase", "loop_context",
                   "switch_context", "must_not_conditions"],
        "controls": ["kind", "line", "col", "owner", "guards", "phase",
                     "control_phase", "loop_context", "switch_context", "target"],
    }
    for key, keys in fields.items():
        e_list = list(exp.get(key) or [])
        t_list = [f for f in truth.get(key) or [] if f.get("owner") == owner]
        if len(e_list) != len(t_list):
            diffs.append(f"{key}: expected {len(e_list)} got {len(t_list)}")
            continue
        for idx, (x, y) in enumerate(zip(e_list, t_list)):
            for field in keys:
                if field not in x and field not in y:
                    continue
                xv, yv = x.get(field), y.get(field)
                if field == "guards":
                    xv = [(g.get("text"), bool(g.get("taken"))) for g in xv or []]
                    yv = [(g.get("text"), bool(g.get("taken"))) for g in yv or []]
                elif field == "must_not_conditions":
                    xv, yv = sorted(xv or []), sorted(yv or [])
                elif field == "label_groups":
                    xv, yv = norm_ctx(xv), norm_ctx(yv)
                elif field in ("loop_context", "switch_context"):
                    xv, yv = norm_ctx(xv), norm_ctx(yv)
                if xv != yv:
                    diffs.append(f"{key}[{idx}].{field}: expected {xv!r} got {yv!r}")
    return diffs


def run_controlled_cases(cases: Sequence[Dict[str, Any]],
                         workspace_root: Any) -> Dict[str, Any]:
    """Optional product runner: write fresh sources, publish, trace, verify.

    ``workspace_root`` is created if needed.  Existing files are never
    overwritten with different content.  The SQLite database is created in a
    private temporary directory so the workspace holds only controlled files.
    This helper is for convenience/diagnostics; it is never used to derive
    expectations.
    """
    from codeatlas.store import Store

    root = Path(workspace_root)
    root.mkdir(parents=True, exist_ok=True)
    cases = list(cases)
    partial = any(bool(c.get("allow_partial")) for c in cases)
    for case in cases:
        target = root / case["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        data = case["source"].encode("utf8")
        if target.exists():
            if target.read_bytes() != data:
                raise FileExistsError(f"controlled path already has different content: {case['path']}")
        else:
            target.write_bytes(data)
    results: List[Dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="r3a-db-") as td:
        db = Path(td) / "index.sqlite3"
        store = Store(db, root)
        info = store.publish_workspace(allow_partial=partial)
        ro = Store(db, root, read_only=True)
        for case in cases:
            try:
                res = ro.query_indexed("trace", case["query_target"], limit=100,
                                       evidence=True)
                verdict = verify_product_case(case, res)
            except Exception as exc:  # noqa: BLE001 - diagnostic result
                verdict = {"ok": False, "case_id": case.get("id"),
                           "failures": [{"code": "runner_error",
                                         "message": f"{type(exc).__name__}: {exc}"}],
                           "missing": [], "unexpected": []}
            results.append({"id": case.get("id"), "ok": bool(verdict.get("ok")),
                            "result": verdict})
    return {
        "ok": all(r["ok"] for r in results),
        "published": info,
        "total": len(results),
        "passed": sum(1 for r in results if r["ok"]),
        "results": results,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _cli(argv: Optional[List[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="backend_r3_a.py",
                                     description="R3-A controlled corpus, strict truth and negative checks")
    sub = parser.add_subparsers(dest="cmd")
    p_self = sub.add_parser("selfcheck", help="generate + strict truth + baseline + negative checks")
    p_self.add_argument("--seed", type=int, action="append", default=None)
    p_self.add_argument("--json", action="store_true")
    p_gen = sub.add_parser("generate", help="write cases.jsonl and source files")
    p_gen.add_argument("--seed", type=int, default=SEEDS[0])
    p_gen.add_argument("--out", required=True)
    p_neg = sub.add_parser("negative", help="run the negative mutation checks")
    p_neg.add_argument("--seed", type=int, default=SEEDS[0])
    p_neg.add_argument("--json", action="store_true")
    p_strict = sub.add_parser("strict", help="print strict truth for one source file")
    p_strict.add_argument("file")
    p_strict.add_argument("--lang", choices=("csharp", "javascript"), default=None)
    args = parser.parse_args(argv)

    if args.cmd == "strict":
        path = Path(args.file)
        language = args.lang
        if language is None:
            language = "javascript" if path.suffix.lower() in (".js", ".mjs", ".cjs", ".jsx") else "csharp"
        source = path.read_text(encoding="utf8")
        fn = strict_javascript_truth if language == "javascript" else strict_csharp_truth
        print(json.dumps(fn(source, str(path)), ensure_ascii=False, indent=1))
        return 0

    if args.cmd == "generate":
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        cases = generate_cases(args.seed)
        workspace = out / "workspace"
        with (out / "cases.jsonl").open("w", encoding="utf8") as fh:
            for case in cases:
                fh.write(json.dumps(case, ensure_ascii=False) + "\n")
                target = workspace / case["path"]
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(case["source"].encode("utf8"))
        split = split_cases(cases)
        (out / "holdout.json").write_text(json.dumps({
            "seed": args.seed,
            "dev": [c["id"] for c in split["dev"]],
            "holdout": [c["id"] for c in split["holdout"]],
        }, ensure_ascii=False, indent=1), encoding="utf8")
        from collections import Counter
        summary = {
            "seed": args.seed, "total": len(cases),
            "groups": dict(Counter(c["group"] for c in cases)),
            "variant_kind": dict(Counter(c["variant_kind"] for c in cases)),
            "holdout_total": len(split["holdout"]),
            "holdout_base": sum(1 for c in split["holdout"] if c["variant_kind"] == "base"),
            "paths_unique": len({c["path"] for c in cases}) == len(cases),
            "source_unique": len({c["source"] for c in cases}) == len(cases),
        }
        print(json.dumps(summary, ensure_ascii=False, indent=1))
        return 0

    if args.cmd == "negative":
        cases = generate_cases(args.seed)
        checks = negative_checks(cases)
        if args.json:
            print(json.dumps(checks, ensure_ascii=False, indent=1))
        else:
            for item in checks:
                print(f"{item['id']}: rejected={item['rejected']} "
                      f"expected={item['expected_reason']} observed={item['observed_reason']}")
            print(f"rejected {sum(1 for x in checks if x['rejected'])}/{len(checks)}")
        return 0 if all(x["rejected"] for x in checks) else 1

    # default / selfcheck
    seeds = args.seed or list(SEEDS)
    report: Dict[str, Any] = {"seeds": {}, "negative": None, "ok": True}
    for seed in seeds:
        cases = generate_cases(seed)
        again = generate_cases(seed)
        deterministic = json.dumps(cases, ensure_ascii=False, sort_keys=True) == json.dumps(
            again, ensure_ascii=False, sort_keys=True)
        base = [c for c in cases if c["variant_kind"] == "base"]
        truth_bad = 0
        baseline_bad = 0
        for case in cases:
            diffs = compare_expected_to_truth(case)
            if diffs:
                truth_bad += 1
            if not verify_product_case(case, trace_from_expected(case))["ok"]:
                baseline_bad += 1
        split = split_cases(cases)
        report["seeds"][str(seed)] = {
            "total": len(cases), "base": len(base),
            "deterministic": deterministic,
            "truth_mismatch": truth_bad,
            "baseline_rejected": baseline_bad,
            "holdout_total": len(split["holdout"]),
            "holdout_base": sum(1 for c in split["holdout"] if c["variant_kind"] == "base"),
            "paths_unique": len({c["path"] for c in cases}) == len(cases),
            "source_unique": len({c["source"] for c in cases}) == len(cases),
        }
        if not deterministic or truth_bad or baseline_bad:
            report["ok"] = False
    neg = negative_checks(generate_cases(seeds[0]))
    report["negative"] = {
        "total": len(neg),
        "rejected": sum(1 for x in neg if x["rejected"]),
        "all_rejected": all(x["rejected"] for x in neg),
    }
    if not report["negative"]["all_rejected"]:
        report["ok"] = False
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    else:
        for seed, info in report["seeds"].items():
            print(f"seed {seed}: total={info['total']} base={info['base']} "
                  f"truth_mismatch={info['truth_mismatch']} "
                  f"baseline_rejected={info['baseline_rejected']} "
                  f"deterministic={info['deterministic']} "
                  f"holdout={info['holdout_total']} (base {info['holdout_base']})")
        print(f"negative: {report['negative']['rejected']}/{report['negative']['total']} rejected")
        print("OK" if report["ok"] else "FAILED")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(_cli())
