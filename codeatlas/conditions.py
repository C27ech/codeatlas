"""Typed, scoped condition records for CA62-09 (structured assumptions/proofs).

The IR is deliberately small and JSON-serialisable.  A *term* references an
explicitly scoped binding (entry parameter slot or field-read value version) or
an integer constant; a *condition* is a Boolean combination of comparisons.
Display strings are derived from the typed bindings and are never used as
identities.  This module also provides a conservative integer-bound implication
check used only to decide whether a proven unconditional premise covers a
required side-condition before it may be omitted from a displayed proof
condition (the complete condition is always retained separately).
"""
from __future__ import annotations

import ast
import hashlib
import json
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

CONDITION_SCHEMA = "ca62-condition-1"
BINDING_SCHEMA = "ca62-binding-1"
ASSUMPTION_SCHEMA = "ca62-assumption-1"
_OP_TEXT = {">=": "≥", ">": ">", "<=": "≤", "<": "<", "==": "=", "!=": "≠"}
_REVERSE_OP = {"<": ">", "<=": ">=", ">": "<", ">=": "<=", "==": "==", "!=": "!="}
_NEG_OP = {">=": "<", ">": "<=", "<=": ">", "<": ">=", "==": "!=", "!=": "=="}


def _digest(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _strip_meta(node: Any) -> Any:
    """Canonical structural content: no labels, display strings or ids."""
    if isinstance(node, dict):
        return {k: _strip_meta(v) for k, v in sorted(node.items())
                if k not in ("display", "label", "id", "raw", "source_text", "note")}
    if isinstance(node, list):
        return [_strip_meta(x) for x in node]
    return node


def term_const(value: Any) -> Dict[str, Any]:
    return {"node": "const", "value": value,
            "type": "bool" if isinstance(value, bool) else "int"}


def term_ref(binding: Dict[str, Any], label: str) -> Dict[str, Any]:
    return {"node": "ref", "binding": binding, "label": label}


def term_unary(op: str, arg: Dict[str, Any]) -> Dict[str, Any]:
    return {"node": "unary", "op": op, "arg": arg}


def term_binary(op: str, left: Dict[str, Any], right: Dict[str, Any]) -> Dict[str, Any]:
    return {"node": "binary", "op": op, "left": left, "right": right}


def compare(op: str, left: Dict[str, Any], right: Dict[str, Any]) -> Dict[str, Any]:
    return {"node": "compare", "op": op, "left": left, "right": right}


def bool_const(value: bool) -> Dict[str, Any]:
    return {"node": "bool_const", "value": bool(value)}


def cond_and(args: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    flat: List[Dict[str, Any]] = []
    for a in args:
        if isinstance(a, dict) and a.get("node") == "and":
            flat.extend(a.get("args") or [])
        elif a is not None:
            flat.append(a)
    if not flat:
        return bool_const(True)
    if len(flat) == 1:
        return flat[0]
    return {"node": "and", "args": flat}


def cond_or(args: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    flat: List[Dict[str, Any]] = []
    for a in args:
        if isinstance(a, dict) and a.get("node") == "or":
            flat.extend(a.get("args") or [])
        elif a is not None:
            flat.append(a)
    if not flat:
        return bool_const(False)
    if len(flat) == 1:
        return flat[0]
    return {"node": "or", "args": flat}


def cond_not(arg: Dict[str, Any]) -> Dict[str, Any]:
    if arg.get("node") == "not":
        return arg["arg"]
    return {"node": "not", "arg": arg}


def render_term(node: Dict[str, Any]) -> str:
    kind = node.get("node")
    if kind == "const":
        if isinstance(node.get("value"), bool):
            return "true" if node["value"] else "false"
        return str(node.get("value"))
    if kind == "ref":
        return str(node.get("label") or (node.get("binding") or {}).get("name") or "?")
    if kind == "unary":
        op = node.get("op")
        arg = render_term(node.get("arg") or {})
        if op == "-":
            return f"-{arg}"
        if op == "not":
            return f"not ({arg})"
        return f"{op}{arg}"
    if kind == "binary":
        return f"({render_term(node.get('left') or {})} {node.get('op')} {render_term(node.get('right') or {})})"
    return "<term>"


def render_condition(node: Dict[str, Any]) -> str:
    kind = node.get("node")
    if kind == "opaque":
        return "未解析前提 " + str(node.get("text", ""))
    if kind == "compare":
        return "%s %s %s" % (render_term(node.get("left") or {}), _OP_TEXT.get(node.get("op"), node.get("op")),
                             render_term(node.get("right") or {}))
    if kind == "and":
        return " 且 ".join(render_condition(x) for x in node.get("args") or [])
    if kind == "or":
        return " 或 ".join(render_condition(x) for x in node.get("args") or [])
    if kind == "not":
        inner = render_condition(node.get("arg") or {})
        if (node.get("arg") or {}).get("node") == "compare":
            return "not (%s)" % inner
        return "not (%s)" % inner
    if kind == "bool_const":
        return "true" if node.get("value") else "false"
    if kind == "truthy":
        return render_term(node.get("term") or {})
    return "<condition>"


def annotate(node: Dict[str, Any], *, prefix: str = "cond") -> Dict[str, Any]:
    """Attach content-derived ids and derived displays recursively."""
    out = json.loads(json.dumps(node, ensure_ascii=False))
    def walk(cur: Dict[str, Any]) -> None:
        for child_key in ("args",):
            for child in cur.get(child_key) or []:
                if isinstance(child, dict):
                    walk(child)
        for key in ("arg", "left", "right", "term"):
            if isinstance(cur.get(key), dict) and "node" in cur[key] and cur[key].get("node") in (
                    "compare", "and", "or", "not", "bool_const", "truthy"):
                walk(cur[key])
        cur.setdefault("schema", CONDITION_SCHEMA)
        structure = _strip_meta(cur)
        structure.pop("schema", None)
        cur["id"] = prefix + ":" + _digest(structure)[:20]
        cur["display"] = render_condition(cur)
    walk(out)
    return out


def condition_id(node: Dict[str, Any]) -> str:
    structure = _strip_meta(node)
    structure.pop("schema", None)
    return "cond:" + _digest(structure)[:20]


def _parse_ast(node: ast.AST, resolve_name: Callable[[str], Optional[Dict[str, Any]]]) -> Optional[Dict[str, Any]]:
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool):
            return term_const(node.value)
        if isinstance(node.value, int):
            return term_const(node.value)
        return None
    if isinstance(node, ast.Name):
        return resolve_name(node.id)
    if isinstance(node, ast.UnaryOp):
        if isinstance(node.op, ast.USub):
            arg = _parse_ast(node.operand, resolve_name)
            return term_unary("-", arg) if arg else None
        if isinstance(node.op, ast.UAdd):
            return _parse_ast(node.operand, resolve_name)
        return None
    if isinstance(node, ast.BinOp):
        op = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*"}.get(type(node.op))
        if op is None:
            return None
        left = _parse_ast(node.left, resolve_name)
        right = _parse_ast(node.right, resolve_name)
        if left is None or right is None:
            return None
        return term_binary(op, left, right)
    return None


def _parse_bool(node: ast.AST, resolve_name: Callable[[str], Optional[Dict[str, Any]]]) -> Optional[Dict[str, Any]]:
    if isinstance(node, ast.BoolOp):
        op = "and" if isinstance(node.op, ast.And) else "or"
        args = []
        for value in node.values:
            sub = _parse_bool(value, resolve_name)
            if sub is None:
                return None
            args.append(sub)
        return cond_and(args) if op == "and" else cond_or(args)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        sub = _parse_bool(node.operand, resolve_name)
        return cond_not(sub) if sub is not None else None
    if isinstance(node, ast.Compare):
        # Chained comparisons are the conjunction of adjacent pure comparisons
        # sharing each middle operand.  Every operand/operator must be in the
        # pure typed term language; calls, dynamic attributes, `is`/`in` etc.
        # make the ENTIRE comparison opaque (return None), never a partial one.
        if not node.ops or len(node.ops) != len(node.comparators):
            return None
        left_node: ast.AST = node.left
        parts: List[Dict[str, Any]] = []
        for op_node, right_node in zip(node.ops, node.comparators):
            op = {ast.Eq: "==", ast.NotEq: "!=", ast.Lt: "<", ast.LtE: "<=",
                  ast.Gt: ">", ast.GtE: ">="}.get(type(op_node))
            if op is None:
                return None
            left = _parse_ast(left_node, resolve_name)
            right = _parse_ast(right_node, resolve_name)
            if left is None or right is None:
                return None
            parts.append(compare(op, left, right))
            left_node = right_node
        return cond_and(parts) if parts else None
    if isinstance(node, ast.Constant) and isinstance(node.value, bool):
        return bool_const(node.value)
    if isinstance(node, ast.Name):
        ref = resolve_name(node.id)
        if ref is not None and ref.get("node") == "ref":
            return {"node": "truthy", "term": ref}
    return None


def parse_condition_text(text: Any, resolve_name: Callable[[str], Optional[Dict[str, Any]]]) -> Optional[Dict[str, Any]]:
    """Parse the documented restricted assumption language; unsupported -> None.

    Supported: integer/boolean constants, parameter names resolved by the
    caller to typed bindings, parentheses, unary minus/not, + - *, comparisons,
    and/or/not.  Anything else (unknown name, call, attribute, ternary, ...)
    returns None so the caller keeps the raw opaque premise and never uses it
    to drop a required condition.
    """
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        tree = ast.parse(text.strip(), mode="eval")
    except (SyntaxError, ValueError):
        return None
    node = _parse_bool(tree.body, resolve_name)
    if node is None:
        return None
    return annotate(node)


def assumption_record(condition: Dict[str, Any], *, raw: str, source: str,
                      entry: str, function_id: str, function_name: str, path: str,
                      call_instance: str, call_chain: Sequence[str] = (),
                      source_span: Optional[Dict[str, Any]] = None,
                      valid_from: str = "entry") -> Dict[str, Any]:
    base = {"schema": ASSUMPTION_SCHEMA, "condition": condition, "raw": raw,
            "source": source, "entry": entry, "function_id": function_id,
            "function": function_name, "path": path, "call_instance": call_instance,
            "call_chain": list(call_chain), "source_span": source_span,
            "valid_from": valid_from, "invalidation": "whole_path"}
    aid = "assumption:" + _digest({k: v for k, v in base.items() if k != "raw"})[:16]
    base["id"] = aid
    return base


def evaluate_term(term: Dict[str, Any], lookup: Callable[[str], Any]) -> Any:
    node = term.get("node")
    if node == "const":
        return term.get("value")
    if node == "ref":
        binding = term.get("binding") or {}
        return lookup(str(binding.get("id") or ""))
    if node == "unary":
        val = evaluate_term(term.get("arg") or {}, lookup)
        if term.get("op") == "-":
            return -int(val)
        if term.get("op") == "not":
            return not bool(val)
        raise ValueError("unsupported unary term")
    if node == "binary":
        left = evaluate_term(term.get("left") or {}, lookup)
        right = evaluate_term(term.get("right") or {}, lookup)
        op = term.get("op")
        if op == "+":
            return int(left) + int(right)
        if op == "-":
            return int(left) - int(right)
        if op == "*":
            return int(left) * int(right)
        raise ValueError("unsupported binary term")
    raise ValueError("unsupported term node")


def evaluate_condition(node: Dict[str, Any], lookup: Callable[[str], Any]) -> bool:
    kind = node.get("node")
    if kind == "bool_const":
        return bool(node.get("value"))
    if kind == "compare":
        left = evaluate_term(node.get("left") or {}, lookup)
        right = evaluate_term(node.get("right") or {}, lookup)
        op = node.get("op")
        if op == ">=":
            return left >= right
        if op == ">":
            return left > right
        if op == "<=":
            return left <= right
        if op == "<":
            return left < right
        if op == "==":
            return left == right
        if op == "!=":
            return left != right
        raise ValueError("unsupported comparison")
    if kind == "and":
        return all(evaluate_condition(x, lookup) for x in node.get("args") or [])
    if kind == "or":
        return any(evaluate_condition(x, lookup) for x in node.get("args") or [])
    if kind == "not":
        return not evaluate_condition(node.get("arg") or {}, lookup)
    if kind == "truthy":
        return bool(evaluate_term(node.get("term") or {}, lookup))
    raise ValueError("unsupported condition node")


# ---------------- conservative integer-bound implication ----------------
def _term_key(term: Dict[str, Any]) -> str:
    return _digest(_strip_meta(term))


def _negate_atom(node: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    kind = node.get("node")
    if kind == "bool_const":
        return bool_const(not node.get("value"))
    if kind == "compare":
        op = _NEG_OP.get(str(node.get("op")))
        if op is None:
            return None
        return {"node": "compare", "op": op,
                "left": node.get("left"), "right": node.get("right")}
    if kind == "truthy":
        # Rewrapping in "not" would feed the same node back into _dnf.
        return compare("==", node["term"], term_const(0))
    return None


def _negate(node: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    kind = node.get("node")
    if kind == "not":
        return node.get("arg")
    if kind == "and":
        parts = [_negate(x) for x in node.get("args") or []]
        return cond_or(parts) if all(x is not None for x in parts) else None
    if kind == "or":
        parts = [_negate(x) for x in node.get("args") or []]
        return cond_and(parts) if all(x is not None for x in parts) else None
    return _negate_atom(node)


def _dnf(node: Dict[str, Any]) -> Optional[List[List[Dict[str, Any]]]]:
    kind = node.get("node")
    if kind == "and":
        result: List[List[Dict[str, Any]]] = [[]]
        for child in node.get("args") or []:
            sub = _dnf(child)
            if sub is None:
                return None
            if len(result) * len(sub) > 256:
                return None
            result = [a + b for a in result for b in sub]
        return result
    if kind == "or":
        result = []
        for child in node.get("args") or []:
            sub = _dnf(child)
            if sub is None:
                return None
            result.extend(sub)
            if len(result) > 256:
                return None
        return result
    if kind == "not":
        neg = _negate(node.get("arg") or {})
        return _dnf(neg) if neg is not None else None
    if kind in ("compare", "bool_const", "truthy"):
        return [[node]]
    return None


def _const_value(term: Dict[str, Any]) -> Optional[int]:
    if term.get("node") == "unary" and term.get("op") == "-":
        child = _const_value(term.get("arg") or {})
        return -child if child is not None else None
    if term.get("node") == "const" and isinstance(term.get("value"), int) \
            and not isinstance(term.get("value"), bool):
        return int(term["value"])
    return None


def _atom_bounds(atom: Dict[str, Any]) -> Optional[Tuple[Dict[str, Any], Optional[int], Optional[int], Optional[int]]]:
    """Return (term, low_inclusive, high_inclusive, neq) for one atom."""
    if atom.get("node") == "truthy":
        atom = compare("!=", atom["term"], term_const(0))
    if atom.get("node") != "compare":
        return None
    op = atom.get("op")
    left, right = atom.get("left") or {}, atom.get("right") or {}
    lc, rc = _const_value(left), _const_value(right)
    if lc is not None and rc is not None:
        return None
    if rc is not None:
        term = left
        c = rc
    elif lc is not None:
        term = right
        c = lc
        op = _REVERSE_OP.get(str(op))
    else:
        return None
    while term.get("node") == "unary" and term.get("op") == "-":
        term = term["arg"]
        c = -c
        op = _REVERSE_OP.get(str(op))
    if term.get("node") != "ref":
        return None
    if op == ">=":
        return term, c, None, None
    if op == ">":
        return term, c + 1, None, None
    if op == "<=":
        return term, None, c, None
    if op == "<":
        return term, None, c - 1, None
    if op == "==":
        return term, c, c, None
    if op == "!=":
        return term, None, None, c
    return None


def _conjunction_implies_atom(conj: Sequence[Dict[str, Any]], target: Dict[str, Any]) -> bool:
    # Omission requires a feasible premise. Check *all* slots, including ones
    # not mentioned by the target. Only independent integer/boolean bounds
    # are supported here. Preserve the requirement for other expressions.
    bounds: Dict[str, Tuple[Optional[int], Optional[int], set]] = {}
    for atom in conj:
        if atom.get("node") == "bool_const":
            if atom.get("value") is not True:
                return False
            continue
        ab = _atom_bounds(atom)
        if ab is None:
            return False
        term, low, high, neq = ab
        key = _term_key(term)
        lo, hi, excluded = bounds.get(key, (None, None, set()))
        kind = (term.get("binding") or {}).get("type")
        if kind not in ("int", "bool"):
            return False
        if kind == "bool":
            lo = max(0, lo) if lo is not None else 0
            hi = min(1, hi) if hi is not None else 1
        if low is not None:
            lo = low if lo is None else max(lo, low)
        if high is not None:
            hi = high if hi is None else min(hi, high)
        if neq is not None:
            excluded.add(neq)
        bounds[key] = (lo, hi, excluded)
    for key, (lo, hi, excluded) in bounds.items():
        while lo is not None and lo in excluded:
            lo += 1
        while hi is not None and hi in excluded:
            hi -= 1
        if lo is not None and hi is not None and lo > hi:
            return False
        bounds[key] = (lo, hi, excluded)
    tb = _atom_bounds(target)
    if tb is None:
        # Structural membership or constant true.
        if target.get("node") == "bool_const":
            return bool(target.get("value"))
        if target.get("node") == "truthy":
            return any(a.get("node") == "truthy" and _strip_meta(a) == _strip_meta(target) for a in conj)
        return False
    target_term, tlow, thigh, tneq = tb
    tkey = _term_key(target_term)
    if tkey not in bounds:
        return False
    lo, hi, neqs = bounds[tkey]
    if tlow is not None and (lo is None or lo < tlow):
        return False
    if thigh is not None and (hi is None or hi > thigh):
        return False
    if tneq is not None:
        if lo is not None and lo > tneq:
            return True
        if hi is not None and hi < tneq:
            return True
        if tneq in neqs:
            return True
        return False
    return True


def condition_entails(premise: Dict[str, Any], target: Dict[str, Any]) -> bool:
    """Conservative integer-bound implication: premise => target.

    Only used to omit a required condition from the displayed proof condition
    after a proven premise covers it.  Unknown/ambiguous structures return
    False (keep the full condition).  An infeasible premise never justifies
    omission.  The complete condition is retained regardless.
    """
    if not isinstance(premise, dict) or not isinstance(target, dict):
        return False
    dnf = _dnf(premise)
    if not dnf:
        return False
    # Any infeasible disjunct is not evidence for the target; require every
    # feasible disjunct (or simply every disjunct) to imply target.
    if not all(_conjunction_implies_atom(conj, target) for conj in dnf):
        return False
    return True


def condition_feasibility(condition: Dict[str, Any]) -> Optional[bool]:
    """Conservative satisfiability for the integer bound fragment.

    Returns True if at least one DNF disjunct has consistent bounds, False if
    every disjunct is provably infeasible, and None if opaque/unsupported
    atoms prevent a conclusion.  Callers must not use an infeasible premise to
    omit a displayed side-condition.
    """
    if not isinstance(condition, dict):
        return None
    dnf = _dnf(condition)
    if dnf is None:
        return False if condition.get("node") == "bool_const" and condition.get("value") is False else None
    if not dnf:
        return False
    saw_unknown = False
    for conj in dnf:
        if not conj:
            return True
        bounds: Dict[str, Dict[str, Any]] = {}
        feasible = True
        for atom in conj:
            kind = atom.get("node")
            if kind == "bool_const":
                if atom.get("value") is False:
                    feasible = False
                    break
                continue
            if kind == "truthy":
                saw_unknown = True
                feasible = False
                break
            if kind != "compare":
                saw_unknown = True
                feasible = False
                break
            b = _atom_bounds(atom)
            if b is None:
                saw_unknown = True
                feasible = False
                break
            term, low, high, neq = b
            kind = (term.get("binding") or {}).get("type")
            if kind not in ("int", "bool"):
                saw_unknown = True
                feasible = False
                break
            key = _term_key(term)
            slot = bounds.setdefault(key, {"low": 0 if kind == "bool" else None,
                                           "high": 1 if kind == "bool" else None,
                                           "neq": set()})
            if low is not None:
                slot["low"] = low if slot["low"] is None else max(slot["low"], low)
            if high is not None:
                slot["high"] = high if slot["high"] is None else min(slot["high"], high)
            if neq is not None:
                slot["neq"].add(neq)
        if not feasible:
            continue
        for slot in bounds.values():
            lo, hi = slot["low"], slot["high"]
            if lo is not None and hi is not None and lo > hi:
                feasible = False; break
            if lo is not None and hi is not None and lo == hi and lo in slot["neq"]:
                feasible = False; break
        if feasible:
            return True
    return None if saw_unknown else False
