# -*- coding: utf-8 -*-
"""Finalize real-snapshot claims into a settled proof-dependency graph.

This is the minimal end-to-end path required by v0.6.2 ch.27/28 steps 3-5:
source anchors + binding/closure roots + parametric rules + support groups +
premises + polynomial certificates -> one forward closure -> conflict/unknown
isolation -> projected claims/tags/families consumed by query/search/HTTP.

It is generic over a small Python project with direct calls and arithmetic
return expressions.  Unsupported functions remain outside the migrated proof
path (their pre-existing claims are not promoted by this module).
"""
from __future__ import annotations

import ast
import copy
import hashlib
import json
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from . import ANALYSIS_VERSION, RULES_VERSION
from . import engine
from .polynomial import compare_polynomials, PolyLimits

GRAPH_SCHEMA = "proof-graph-1"
BINDING_SCHEMA = "proof-binding-1"
RULE_REGISTRY: Dict[str, Dict[str, Any]] = {
    "return.direct_poly": {
        "id": "return.direct_poly", "version": 1,
        "inputs": ["definition", "binding", "normal_exits"],
        "predicates": ["normal_return", "return_scale"],
        "quantifier": "forall", "certificate": "poly-cert-1",
        "checker": "poly-replay-1", "budget": {"witness_atoms": 3, "terms": 4096},
        "positive_example": "scale(x)=x*2 under math_int with weighted root/certificate match",
        "negative_example": "x*2 vs x*3 or hidden/guarded exit without closure",
        "failure_reasons": ["missing_root", "unproved_closure", "certificate_replay_failed"],
    },
    "return.compose_call": {
        "id": "return.compose_call", "version": 1,
        "inputs": ["callee_return_premise", "definition", "binding", "normal_exits", "call_binding"],
        "predicates": ["normal_return", "return_scale"],
        "quantifier": "forall", "certificate": "poly-substitution-1",
        "checker": "poly-replay-1", "budget": {"witness_atoms": 3, "terms": 4096},
        "positive_example": "preview(x)=scale(x) with scale(x)=x*2 gives 2x; K3 scale(x)+x gives 3x",
        "negative_example": "callee premise refuted/unknown, wrong argument substitution or changed implementation",
        "failure_reasons": ["unresolved_premise", "argument_mapping_mismatch", "certificate_replay_failed"],
    },
    "call.count_exact": {
        "id": "call.count_exact", "version": 1,
        "inputs": ["definition", "call_events", "normal_exits"],
        "predicates": ["call_count"],
        "quantifier": "per_normal_execution", "certificate": "event-count-1",
        "checker": "direct-call-scan-1", "budget": {"events": 256},
        "positive_example": "preview has exactly one direct closed call to scale",
        "negative_example": "zero calls (K2) or unresolved/multiple call targets",
        "failure_reasons": ["event_unresolved", "coverage_open", "count_mismatch"],
    },
}
TAG_PROOF_DEPENDENT = {"returns_double", "returns_zero", "returns_constant", "returns_input",
                       "conditional_result", "pure_candidate", "strict_decrease", "clamp_decrement"}
DOMAIN_MAP = {"int": "math_int", "u32": "u32_mod", "math_int": "math_int", "u32_mod": "u32_mod"}


def _sha_json(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def _short(value: Any, n: int = 12) -> str:
    return _sha_json(value)[:n]


def proof_graph_digest(graph: Any) -> str:
    if not isinstance(graph, dict):
        return ""
    body = {k: v for k, v in graph.items() if k != "digest"}
    return _sha_json(body)


def _domain(ent: Dict[str, Any]) -> str:
    d = str(ent.get("domain") or "int")
    return "u32" if d in ("u32", "u32_mod") else "int"


def _poly_expr_val(text: Any) -> Optional[Any]:
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        tree = ast.parse(text.strip(), mode="eval")
    except Exception:
        return None
    def go(node: ast.AST) -> Optional[Any]:
        if isinstance(node, ast.Expression):
            return go(node.body)
        if isinstance(node, ast.Constant):
            if type(node.value) is int:
                return engine.lit(node.value)
            return None
        if isinstance(node, ast.Name):
            return engine.Val(engine.NUM, "param", node.id)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            inner = go(node.operand)
            return None if inner is None else engine.Val(engine.NUM, "unary", "-", (inner,))
        if isinstance(node, ast.BinOp):
            left, right = go(node.left), go(node.right)
            if left is None or right is None:
                return None
            op = {"Add": "+", "Sub": "-", "Mult": "*"}.get(type(node.op).__name__)
            if op is None:
                return None
            return engine.Val(engine.NUM, op, None, (left, right))
        return None
    return go(tree)


def _poly_equal(left_text: Any, right_text: Any, domain: str) -> Optional[Dict[str, Any]]:
    lv, rv = _poly_expr_val(left_text), _poly_expr_val(right_text)
    if lv is None or rv is None or domain not in ("int", "u32"):
        return None
    outcome = compare_polynomials(lv, rv, domain, PolyLimits(), search_witness=False)
    return outcome.as_dict()


def _source_for(snapshot: Dict[str, Any], ent: Dict[str, Any]) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    path = ent.get("path")
    for f in snapshot.get("files") or []:
        if isinstance(f, dict) and (f.get("path") == path or f.get("id") == ent.get("file_id")):
            return str(f.get("content") or ""), f
    return None, None


def _function_def(source: str, name: str) -> Optional[ast.FunctionDef]:
    try:
        tree = ast.parse(source)
    except Exception:
        return None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    return None


def _return_ast(fn: ast.AST) -> Optional[ast.AST]:
    for node in ast.walk(fn):
        if isinstance(node, ast.Return) and node.value is not None:
            return node.value
    return None


def _expr_text_from(node: ast.AST) -> str:
    try:
        return ast.unparse(node)
    except Exception:
        return ""


def _substitute_call(callee_fn: ast.AST, call: ast.Call, callee_name: str) -> Optional[str]:
    """Return the callee's return expression with formal parameters substituted."""
    ret = _return_ast(callee_fn)
    if ret is None:
        return None
    params = [a.arg for a in getattr(callee_fn, "args", ast.arguments()).args]
    if len(params) != len(call.args):
        return None
    env: Dict[str, ast.AST] = {}
    for p, arg in zip(params, call.args):
        env[p] = arg
    class Subst(ast.NodeTransformer):
        def visit_Name(self, node: ast.Name):
            if node.id in env:
                return ast.copy_location(env[node.id], node)
            return node
    new = Subst().visit(copy.deepcopy(ret))
    return _expr_text_from(ast.fix_missing_locations(new))


def _inline_call_in_caller(caller_ret: ast.AST, callee_name: str, callee_fn: ast.AST) -> Optional[str]:
    class Inline(ast.NodeTransformer):
        def visit_Call(self, node: ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == callee_name:
                sub = _substitute_call(callee_fn, node, callee_name)
                if sub is None:
                    return node
                try:
                    return ast.parse(sub, mode="eval").body
                except Exception:
                    return node
            return self.generic_visit(node)
    try:
        new = Inline().visit(copy.deepcopy(caller_ret))
        return _expr_text_from(ast.fix_missing_locations(new))
    except Exception:
        return None


def _param_names(fn: ast.AST) -> List[str]:
    return [a.arg for a in getattr(getattr(fn, "args", None), "args", [])]


def _factor_of(expr_text: Any, var: str, domain: str) -> Optional[int]:
    """Return k when expr is exactly k*variable in the declared domain.

    Purely syntactic prefilter + one canonical comparison: only one-variable
    integer arithmetic expressions with no calls/attributes/booleans enter the
    bounded polynomial path, so large multi-function projects stay cheap.
    """
    if not isinstance(expr_text, str) or not expr_text.strip():
        return None
    try:
        tree = ast.parse(expr_text.strip(), mode="eval")
    except Exception:
        return None
    names: Set[str] = set()
    allowed = (ast.Expression, ast.BinOp, ast.UnaryOp, ast.Name, ast.Constant,
               ast.Add, ast.Sub, ast.Mult, ast.USub, ast.UAdd, ast.Load)
    for node in ast.walk(tree):
        if not isinstance(node, allowed):
            return None
        if isinstance(node, ast.Name):
            names.add(node.id)
        if isinstance(node, ast.Constant) and type(node.value) is not int:
            return None
    if names != {var}:
        return None
    mod = 2 ** 32 if domain == "u32" else None
    def ev(node: ast.AST, x: int) -> Optional[int]:
        if isinstance(node, ast.Expression):
            return ev(node.body, x)
        if isinstance(node, ast.Constant):
            return int(node.value % mod) if mod is not None else int(node.value)
        if isinstance(node, ast.Name):
            return x % mod if mod is not None else x
        if isinstance(node, ast.UnaryOp):
            v = ev(node.operand, x)
            if v is None:
                return None
            if isinstance(node.op, ast.USub):
                v = -v
            if mod is not None:
                v %= mod
            return v
        if isinstance(node, ast.BinOp):
            a, b = ev(node.left, x), ev(node.right, x)
            if a is None or b is None:
                return None
            if isinstance(node.op, ast.Add):
                v = a + b
            elif isinstance(node.op, ast.Sub):
                v = a - b
            elif isinstance(node.op, ast.Mult):
                v = a * b
            else:
                return None
            return v % mod if mod is not None else v
        return None
    f0, f1 = ev(tree, 0), ev(tree, 1)
    if f0 is None or f1 is None:
        return None
    if mod is None:
        if f0 != 0:
            return None
        k = f1
    else:
        if f0 % mod != 0:
            return None
        k = f1 % mod
    if k > 32:
        return None
    val = _poly_expr_val(expr_text)
    v = engine.Val(engine.NUM, "param", var)
    target = engine.Val(engine.NUM, "literal", k) if k == 0 else engine.Val(
        engine.NUM, "*", None, (engine.Val(engine.NUM, "literal", k), v))
    if val is None:
        return None
    try:
        out = compare_polynomials(val, target, domain, PolyLimits(), search_witness=False)
    except Exception:
        return None
    return k if out.status == "equal" else None


def _source_root(ent: Dict[str, Any], file_rec: Dict[str, Any], func: Optional[ast.FunctionDef], stage: str) -> Dict[str, Any]:
    subj = ent["id"]
    span = ent.get("span") or {}
    if func is not None:
        span = {"start_line": getattr(func, "lineno", span.get("start_line")),
                "start_col": getattr(func, "col_offset", 0) + 1,
                "end_line": getattr(func, "end_lineno", span.get("end_line")),
                "end_col": getattr(func, "end_col_offset", 0) + 1}
    rid = "root:%s:%s:%s:%s-%s" % (subj, stage, str(file_rec.get("hash") or "")[:12],
                                  span.get("start_line"), span.get("end_line"))
    return {
        "id": rid, "kind": "source_anchor", "producer": {"kind": "source_file", "id": file_rec.get("id"),
        "path": file_rec.get("path"), "sha256": file_rec.get("hash")},
        "subject_id": subj, "path": file_rec.get("path"), "file_hash": file_rec.get("hash"),
        "span": span, "anchor_kind": stage, "lifecycle": "active",
        "trust_boundary": "source text exists at this anchor; behavior still needs a rule",
        "evidence_ids": ["%s:%s-%s" % (file_rec.get("path"), span.get("start_line"), span.get("end_line"))],
    }


def _binding_root(ent: Dict[str, Any], source_root_id: str, domain: str) -> Dict[str, Any]:
    params = list(ent.get("params") or [])
    sig = {"subject_id": ent["id"], "domain": domain, "params": params,
           "path": ent.get("path"), "source_root": source_root_id}
    return {
        "id": "root:%s:binding:%s" % (ent["id"], _short(sig)), "kind": "binding_contract",
        "producer": {"kind": "typed_contract", "rule": "binding.py_typed_v1"},
        "subject_id": ent["id"], "domain": domain, "params": params,
        "path": ent.get("path"), "source_root": source_root_id, "lifecycle": "active",
        "trust_boundary": "declared parameters and numeric domain; does not prove body behavior",
        "evidence_ids": [source_root_id],
    }


def _exit_root(ent: Dict[str, Any], claim: Dict[str, Any], domain: str) -> Dict[str, Any]:
    scope = claim.get("scope") if isinstance(claim.get("scope"), dict) else {}
    sig = {"subject_id": ent["id"], "observation": "return", "exit": "normal",
           "domain": domain, "quantifier": claim.get("quantifier") or "all",
           "coverage": claim.get("coverage") or "closed"}
    return {
        "id": "root:%s:normal_exits:%s" % (ent["id"], _short(sig)), "kind": "closure_record",
        "producer": {"kind": "normal_exit_coverage", "rule": "coverage.normal_exits_v1"},
        "subject_id": ent["id"], "domain": domain, "observation": "return", "exit": "normal",
        "quantifier": claim.get("quantifier") or "all", "coverage": claim.get("coverage"),
        "entry": scope.get("entry"), "lifecycle": "active",
        "trust_boundary": "records the claim's declared normal-return closure; only closed coverage supports forall reuse",
        "evidence_ids": [claim.get("id")],
    }


def _call_root(op: Dict[str, Any], subject_id: str) -> Dict[str, Any]:
    sig = {"op": op.get("id"), "from": subject_id, "to": op.get("callee_entity"),
           "args": op.get("args"), "param_map": op.get("param_map"),
           "target_closure": op.get("target_closure"), "span": op.get("span")}
    return {
        "id": "root:call:%s:%s" % (op.get("id"), _short(sig)), "kind": "call_binding",
        "producer": {"kind": "typed_call_edge", "rule": "call.direct_v1"},
        "subject_id": subject_id, "target_id": op.get("callee_entity"), "event_id": op.get("id"),
        "args": list(op.get("args") or []), "param_map": dict(op.get("param_map") or {}),
        "span": op.get("span"), "target_closure": op.get("target_closure"),
        "lifecycle": "active", "evidence_ids": [op.get("id")],
        "trust_boundary": "static direct target and argument map; call occurrence still needs event counting",
    }


def _assertion(aid: str, subject_id: str, predicate: Dict[str, Any], answer: Dict[str, Any],
               scope: Dict[str, Any], question_key: str, observation: str, domain_canonical: str,
               quantifier: str, carried_claim_id: Optional[str] = None) -> Dict[str, Any]:
    return {
        "id": aid, "subject_id": subject_id, "predicate": predicate, "answer": answer,
        "proposition": {"question_key": question_key, "subject_id": subject_id,
                        "domain": domain_canonical, "observation": observation,
                        "quantifier": quantifier, "scope": scope},
        "scope": scope, "domain": domain_canonical, "observation": observation,
        "quantifier": quantifier, "carried_claim_id": carried_claim_id,
        "lifecycle": "active",
    }


def _add_group(groups: Dict[str, Dict[str, Any]], assertions: Dict[str, Dict[str, Any]],
               roots: Dict[str, Dict[str, Any]], gid: str, rule_id: str, target: str,
               direction: str, scope_id: str, root_ids: Sequence[str], premise_ids: Sequence[str],
               certificate: Dict[str, Any], events: Sequence[str], watch: Sequence[str]) -> None:
    for rid in root_ids:
        if rid not in roots:
            raise ValueError("unregistered root " + rid)
    group = {
        "id": gid, "rule": {"id": rule_id, "version": RULE_REGISTRY[rule_id]["version"]},
        "target": target, "direction": direction, "scope_id": scope_id,
        "roots": [{"role": "root", "id": rid} for rid in root_ids],
        "root_ids": list(root_ids),
        "premises": [{"role": "callee_return" if rule_id == "return.compose_call" else "premise",
                      "assertion": pid,
                      "substitution": (certificate.get("substitution") if rule_id == "return.compose_call" else None)}
                     for pid in premise_ids],
        "premise_ids": list(premise_ids),
        "events": [{"role": "call_event" if rule_id != "call.count_exact" else "observed_call", "event": e}
                   for e in events],
        "event_ids": list(events),
        "certificate": certificate, "watch": list(watch),
        "lifecycle": "active",
        "direction_label": "supports" if direction == "+" else "refutes",
    }
    groups[gid] = group


def _kernel_groups(groups: Dict[str, Dict[str, Any]], revoked_groups: Set[str]) -> List[Dict[str, Any]]:
    out = []
    for gid, g in groups.items():
        if gid in revoked_groups:
            continue
        out.append({"id": gid, "target": g["target"], "direction": g.get("direction", "+"),
                    "roots": list(g.get("root_ids") or []),
                    "premises": list(g.get("premise_ids") or [])})
    return out


def _build_and_settle(snapshot: Dict[str, Any], revoked_roots: Iterable[str] = (),
                      revoked_groups: Iterable[str] = ()) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    functions = {e["id"]: e for e in snapshot.get("entities") or []
                 if isinstance(e, dict) and e.get("kind") == "function" and e.get("id")}
    claims_by_subject: Dict[str, List[Dict[str, Any]]] = {}
    for c in snapshot.get("claims") or []:
        if isinstance(c, dict) and c.get("subject") in functions:
            claims_by_subject.setdefault(c["subject"], []).append(c)
    ops = [o for o in snapshot.get("operations") or [] if isinstance(o, dict)]
    calls_from: Dict[str, List[Dict[str, Any]]] = {}
    called_targets: Set[str] = set()
    for o in ops:
        if o.get("kind") == "call" and o.get("entity_id") in functions:
            calls_from.setdefault(o["entity_id"], []).append(o)
            if o.get("callee_entity") in functions:
                called_targets.add(o["callee_entity"])
    # Source/binding/exit roots and normal-return assertions.
    roots: Dict[str, Dict[str, Any]] = {}
    assertions: Dict[str, Dict[str, Any]] = {}
    groups: Dict[str, Dict[str, Any]] = {}
    base_claims: Dict[str, Dict[str, Any]] = {}
    base_tags: Dict[str, List[str]] = {}
    claim_assertion: Dict[str, str] = {}
    normal_assertion: Dict[str, str] = {}
    factor_assertion: Dict[str, str] = {}
    source_info: Dict[str, Dict[str, Any]] = {}
    entity_core: Dict[str, Dict[str, Any]] = {}
    files_by_path = {str(f.get("path")): f for f in snapshot.get("files") or [] if isinstance(f, dict)}
    tree_cache: Dict[str, Optional[ast.AST]] = {}
    fn_cache: Dict[Tuple[str, str], Optional[ast.FunctionDef]] = {}
    for sid, ent in sorted(functions.items()):
        path = str(ent.get("path") or "")
        file_rec = files_by_path.get(path)
        if file_rec is None:
            continue
        source = str(file_rec.get("content") or "")
        if not source:
            continue
        if path not in tree_cache:
            try:
                tree_cache[path] = ast.parse(source)
            except Exception:
                tree_cache[path] = None
        tree = tree_cache.get(path)
        if tree is None:
            continue
        fkey = (path, str(ent.get("name") or ""))
        if fkey not in fn_cache:
            found = None
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == fkey[1]:
                    found = node
                    break
            fn_cache[fkey] = found
        fn = fn_cache.get(fkey)
        ret_ast = _return_ast(fn) if fn is not None else None
        if fn is None or ret_ast is None:
            continue
        domain = _domain(ent)
        canonical = "math_int" if domain == "int" else "u32_mod"
        src_root = _source_root(ent, file_rec, fn, "definition")
        roots[src_root["id"]] = src_root
        bind_root = _binding_root(ent, src_root["id"], domain)
        roots[bind_root["id"]] = bind_root
        nr_claim = next((c for c in claims_by_subject.get(sid, [])
                         if c.get("predicate") == "normal_return" and c.get("strength") == "proved"
                         and c.get("coverage") == "closed" and c.get("lifecycle", "active") == "active"), None)
        if nr_claim is None:
            continue
        base_claims[nr_claim["id"]] = copy.deepcopy(nr_claim)
        claim_result = str(nr_claim.get("value") or ent.get("result") or "")
        exit_root = _exit_root(ent, nr_claim, domain)
        roots[exit_root["id"]] = exit_root
        scope = {"entry": ent.get("name"), "domain": canonical, "coverage": nr_claim.get("coverage"),
                 "guards": [], "assumptions": ["env:math_int" if domain == "int" else "env:u32"]}
        param_names = _param_names(fn)
        entry_scope = dict(nr_claim.get("scope") or {})
        source_info[sid] = {"source": source, "file": file_rec, "fn": fn, "ret": ret_ast,
                            "domain": domain, "canonical": canonical, "param_names": param_names,
                            "source_root": src_root["id"], "binding_root": bind_root["id"],
                            "exit_root": exit_root["id"], "nr_claim": nr_claim,
                            "scope": scope, "entry_scope": entry_scope, "result": claim_result}
        # normal_return assertion (carries the existing claim identity)
        aid = "as:%s:normal_return:%s" % (sid, canonical)
        qkey = _sha_json({"subject": sid, "predicate": "normal_return", "expr": claim_result,
                          "domain": canonical, "quantifier": "forall", "scope": entry_scope})
        assertions[aid] = _assertion(
            aid, sid, {"kind": "normal_return", "expr_id": "expr:%s:normal_return" % _short(claim_result)},
            {"value": claim_result, "satisfies": True}, entry_scope, qkey, "return", canonical,
            "forall", carried_claim_id=nr_claim["id"])
        normal_assertion[sid] = aid
        claim_assertion[nr_claim["id"]] = aid
        # factor assertion where the return value is exactly k*x for one numeric param
        factor = None
        var = None
        if len(param_names) >= 1:
            # One numeric input: use the declared parameter name.
            var = param_names[0]
            factor = _factor_of(claim_result, var, domain)
        if factor is not None and var is not None:
            faid = "as:%s:return_scale:%s:%d" % (sid, canonical, factor)
            fscope = {"entry": ent.get("name"), "domain": canonical, "input_slot": 0,
                      "param": var, "coverage": nr_claim.get("coverage"), "guards": [],
                      "assumptions": list(scope["assumptions"])}
            fq = _sha_json({"subject": sid, "predicate": "return_scale", "input_slot": 0,
                            "factor": factor, "domain": canonical, "quantifier": "forall",
                            "scope": fscope})
            assertions[faid] = _assertion(
                faid, sid, {"kind": "return_scale", "input_slot": 0, "factor": factor,
                            "slot_map_id": "map:%s:%s" % (sid, var)},
                {"factor": factor, "param": var}, fscope, fq, "return", canonical, "forall")
            factor_assertion[sid] = faid
    # Build direct roots and composition groups per subject in deterministic order.
    for sid in sorted(source_info):
        info = source_info[sid]
        ent = functions[sid]
        domain = info["domain"]
        canonical = info["canonical"]
        nr_aid = normal_assertion[sid]
        f_aid = factor_assertion.get(sid)
        nr_claim = info["nr_claim"]
        result = info["result"]
        calls = sorted(calls_from.get(sid, []), key=lambda o: str(o.get("id")))
        # Find direct calls whose callee has an assertion already (normal / factor).
        compose: List[Tuple[Dict[str, Any], Dict[str, Any], str, str, str]] = []
        for op in calls:
            callee = op.get("callee_entity")
            if callee not in source_info or callee == sid:
                continue
            cinfo = source_info[callee]
            if str(op.get("target_closure") or "closed") != "closed":
                continue
            inlined = _inline_call_in_caller(info["ret"], str(functions[callee].get("name") or ""), cinfo["fn"])
            if not inlined:
                continue
            # The caller's engine result must agree with the source inlining.
            agree = _poly_equal(inlined, result, domain)
            if not agree or agree.get("status") != "equal":
                continue
            compose.append((op, cinfo, inlined, "ok", ""))
        if compose:
            # Compose only on resolved direct calls (one call chain; more calls
            # remain explicit in events and certificate but premise per call).
            op, cinfo, inlined, _, _ = compose[0]
            call_root = _call_root(op, sid)
            roots[call_root["id"]] = call_root
            callee_sid = cinfo["nr_claim"]["subject"]
            premise_nr = normal_assertion[callee_sid]
            factor_group_ok = False
            if f_aid and len(compose) == 1:
                factor = assertions[f_aid]["predicate"]["factor"]
                var = assertions[f_aid]["predicate"].get("param") or info["param_names"][0]
                target_expr = "%d * %s" % (factor, var)
                composed = _inline_call_in_caller(info["ret"], str(functions[callee_sid].get("name") or ""), cinfo["fn"])
                cert_f = {"type": "poly-substitution-1",
                          "inlined_expression": composed or inlined,
                          "target_expression": target_expr,
                          "callee_assertion": factor_assertion[callee_sid],
                          "poly_certificate": _poly_equal(composed or inlined, target_expr, domain),
                          "digest": _sha_json({"inlined": composed or inlined, "target": target_expr,
                                               "premise": factor_assertion[callee_sid]})}
                if cert_f["poly_certificate"] and cert_f["poly_certificate"].get("status") == "equal":
                    gid = "g:%s:return_scale:%d:compose" % (sid, factor)
                    _add_group(groups, assertions, roots, gid, "return.compose_call", f_aid, "+",
                               "scope:" + sid + ":normal", [info["source_root"], info["binding_root"],
                                                           info["exit_root"], call_root["id"]],
                               [factor_assertion[callee_sid]], cert_f, [op["id"]],
                               ["set:rule:return.compose_call:v1", "set:%s:definition_hash" % callee_sid,
                                "set:%s:call:target" % callee_sid])
                    factor_group_ok = True
            # normal_return composition certificate; once a factor assertion is
            # derived for the same proposition, a conflicting factor also
            # blocks the carried normal_return/claim projection.
            cert_nr = {"type": "poly-substitution-1",
                       "inlined_expression": inlined, "caller_result": result,
                       "callee_assertion": premise_nr,
                       "poly_certificate": _poly_equal(inlined, result, domain),
                       "digest": _sha_json({"inlined": inlined, "result": result,
                                            "premise": premise_nr})}
            if len(compose) == 1:
                gid = "g:%s:normal_return:compose" % sid
                premises_nr = [premise_nr] + ([f_aid] if factor_group_ok else [])
                _add_group(groups, assertions, roots, gid, "return.compose_call", nr_aid, "+",
                           "scope:" + sid + ":normal", [info["source_root"], info["binding_root"],
                                                       info["exit_root"], call_root["id"]],
                           premises_nr, cert_nr, [op["id"]],
                           ["set:rule:return.compose_call:v1", "set:%s:definition_hash" % callee_sid,
                            "set:%s:call:target" % callee_sid])
        else:
            # Direct local proof for normal_return and (when applicable) scale.
            factor_group_ok = False
            if f_aid:
                factor = assertions[f_aid]["predicate"]["factor"]
                var = assertions[f_aid]["predicate"].get("param") or info["param_names"][0]
                target_expr = "%d * %s" % (factor, var)
                cert_f = {"type": "poly-cert-1", "expression": result, "target_expression": target_expr,
                          "physical_domain": domain,
                          "poly_certificate": _poly_equal(result, target_expr, domain),
                          "digest": _sha_json({"subject": sid, "expr": result, "factor": factor,
                                               "domain": canonical})}
                if cert_f["poly_certificate"] and cert_f["poly_certificate"].get("status") == "equal":
                    gid = "g:%s:return_scale:%d:direct" % (sid, factor)
                    _add_group(groups, assertions, roots, gid, "return.direct_poly", f_aid, "+",
                               "scope:" + sid + ":normal", [info["source_root"], info["binding_root"], info["exit_root"]],
                               [], cert_f, [], ["set:rule:return.direct_poly:v1", "set:%s:definition_hash" % sid])
                    factor_group_ok = True
            direct_cert = _poly_equal(result, result, domain)
            if direct_cert and direct_cert.get("status") == "equal":
                cert_nr = {"type": "poly-cert-1",
                           "expression": result, "poly_certificate": direct_cert,
                           "digest": _sha_json({"subject": sid, "expr": result, "domain": canonical})}
                gid = "g:%s:normal_return:direct" % sid
                _add_group(groups, assertions, roots, gid, "return.direct_poly", nr_aid, "+",
                           "scope:" + sid + ":normal", [info["source_root"], info["binding_root"], info["exit_root"]],
                           [f_aid] if factor_group_ok else [], cert_nr, [],
                           ["set:rule:return.direct_poly:v1", "set:%s:definition_hash" % sid])
    # Event-count assertions: for functions that act as callers or targets of
    # direct calls, check exactly one call to each target actually called by
    # some function in this snapshot.
    for sid in sorted(source_info):
        info = source_info[sid]
        if not called_targets or sid in called_targets and not calls_from.get(sid):
            continue
        for callee in sorted(called_targets):
            if callee == sid or callee not in source_info:
                continue
            direct = [o for o in calls_from.get(sid, []) if o.get("callee_entity") == callee]
            # Only direct, closed-target calls are countable; other call ops
            # make absence/count assertions unsafe.
            total_calls = len(calls_from.get(sid, []))
            all_closed = all(str(o.get("target_closure") or "closed") in ("closed", "conditional")
                             for o in calls_from.get(sid, []))
            if not all_closed:
                continue
            count = len(direct)
            aid = "as:%s:call_count:%s:1" % (sid, callee)
            cscope = {"entry": functions[sid].get("name"), "target": callee,
                      "observation": "calls", "quantifier": "per_normal_execution",
                      "coverage": info["nr_claim"].get("coverage"), "guards": []}
            cq = _sha_json({"subject": sid, "target": callee, "predicate": "call_count",
                            "count": 1, "domain": "events", "scope": cscope})
            assertions[aid] = _assertion(
                aid, sid, {"kind": "call_count", "callee_id": callee, "count": 1},
                {"count": 1, "observed_direct_calls": count}, cscope, cq, "calls", "events",
                "per_normal_execution")
            scan_root_sig = {"subject": sid, "callee": callee, "ops": [o.get("id") for o in direct],
                             "all_ops": [o.get("id") for o in calls_from.get(sid, [])],
                             "all_closed": all_closed}
            srid = "root:%s:call_scan:%s:%s" % (sid, callee, _short(scan_root_sig))
            roots[srid] = {"id": srid, "kind": "call_event_scan", "subject_id": sid,
                           "target_id": callee, "operation_ids": [o.get("id") for o in direct],
                           "all_operation_ids": [o.get("id") for o in calls_from.get(sid, [])],
                           "count": count, "target_closure": "closed" if all_closed else "open",
                           "producer": {"kind": "direct_call_scan", "rule": "call.scan_v1"},
                           "lifecycle": "active", "trust_boundary": "direct call operations in this snapshot; indirect/unknown targets must be closed or absent"}
            certificate = {"type": "event-count-1", "subject": sid, "callee": callee,
                           "expected": 1, "observed": count,
                           "event_ids": [o.get("id") for o in direct],
                           "scanned_operation_ids": [o.get("id") for o in calls_from.get(sid, [])],
                           "all_targets_closed": all_closed,
                           "digest": _sha_json(scan_root_sig)}
            gid = "g:%s:call_count:%s:%s" % (sid, callee, "positive" if count == 1 else "counter")
            _add_group(groups, assertions, roots, gid, "call.count_exact", aid,
                       "+" if count == 1 else "-", "scope:%s:calls:%s" % (sid, callee),
                       [info["source_root"], info["exit_root"], srid], [], certificate,
                       [o.get("id") for o in direct],
                       ["set:rule:call.count_exact:v1", "set:%s:calls:%s:events" % (sid, callee)])
    # Only assertions with at least one constructive/refuting group are
    # migrated.  Unsupported functions stay on their pre-existing claims and
    # are not promoted, nor silently downgraded, by this minimal chain.
    grouped_targets = {g["target"] for g in groups.values()}
    orphans = [aid for aid in assertions if aid not in grouped_targets]
    for aid in orphans:
        assertions.pop(aid, None)
    normal_assertion = {k: v for k, v in normal_assertion.items() if v in assertions}
    factor_assertion = {k: v for k, v in factor_assertion.items() if v in assertions}
    claim_assertion = {k: v for k, v in claim_assertion.items() if v in assertions}
    # Drop factor/normal assertion ids from group premises if an orphan was removed.
    for g in groups.values():
        g["premise_ids"] = [p for p in (g.get("premise_ids") or []) if p in assertions]
        g["premises"] = [p for p in (g.get("premises") or []) if p.get("assertion") in assertions]

    # Settlement kernel: all roots available except explicit revocations.
    all_root_ids = sorted(roots)
    revoked_r = set(revoked_roots)
    revoked_g = set(revoked_groups)
    available_roots = [r for r in all_root_ids if r not in revoked_r]
    candidates = _kernel_groups(groups, revoked_g)
    from .proof_dependency import settle_dependency_graph
    settled = settle_dependency_graph(sorted(assertions), available_roots, candidates)
    decisions = dict(settled.decisions)
    # Record assertion outcomes, lifecycle and proof eligibility.
    conflict_assertions = [aid for aid, dec in decisions.items() if dec == "conflict"]
    for aid, a in assertions.items():
        dec = decisions.get(aid, "unknown")
        a["decision"] = dec
        a["proof_eligible"] = dec == "proved"
        a["lifecycle"] = "active" if dec in ("proved", "refuted") else "quarantined"
        a["group_ids"] = sorted(gid for gid, g in groups.items()
                                if g["target"] == aid and g["id"] not in revoked_g)
        a["conflict"] = dec == "conflict"
    for gid, g in groups.items():
        tgt = g["target"]
        dec = decisions.get(tgt, "unknown")
        g["status"] = ("retired" if gid in revoked_g else
                       "conflict" if dec == "conflict" else
                       "usable" if gid in set(settled.used_groups or []) else "blocked")
        g["eligible"] = gid in set(settled.finite_groups or [])
    # Reverse indexes, derived from the same forward tables.
    subj_assert: Dict[str, List[str]] = {}
    question_possible: Dict[str, List[str]] = {}
    question_assertions: Dict[str, List[str]] = {}
    assertion_groups: Dict[str, List[str]] = {}
    root_dependents: Dict[str, List[str]] = {}
    event_dependents: Dict[str, List[str]] = {}
    premise_dependents: Dict[str, List[str]] = {}
    rule_dependents: Dict[str, List[str]] = {}
    request_dependents: Dict[str, List[str]] = {}
    for aid, a in sorted(assertions.items()):
        subj_assert.setdefault(a["subject_id"], []).append(aid)
        qk = a["proposition"]["question_key"]
        question_assertions.setdefault(qk, []).append(aid)
        if decisions.get(aid) == "conflict":
            question_possible.setdefault(qk, []).extend(sorted(g for g in a["group_ids"]))
        else:
            question_possible.setdefault(qk, [])
        assertion_groups[aid] = sorted(g["id"] for g in groups.values() if g["target"] == aid)
    for gid, g in sorted(groups.items()):
        for rid in g.get("root_ids") or []:
            root_dependents.setdefault(rid, []).append(gid)
        for eid in g.get("event_ids") or []:
            event_dependents.setdefault(eid, []).append(gid)
        for pid in g.get("premise_ids") or []:
            premise_dependents.setdefault(pid, []).append(gid)
        rule_dependents.setdefault(g["rule"]["id"], []).append(gid)
        for w in g.get("watch") or []:
            request_dependents.setdefault(w, []).append(gid)
    consumers: Dict[str, List[str]] = {}
    for claim_id, aid in sorted(claim_assertion.items()):
        consumers.setdefault(aid, []).append("claim:" + claim_id)
    for fam in (snapshot.get("structure") or {}).get("families") or []:
        if not isinstance(fam, dict):
            continue
        for m in fam.get("members") or []:
            sid = m.get("entity_id") if isinstance(m, dict) else None
            aid = normal_assertion.get(sid)
            if aid:
                consumers.setdefault(aid, []).append("family:" + str(fam.get("id")))
    reverse = {
        "subject_to_assertions": {k: sorted(set(v)) for k, v in sorted(subj_assert.items())},
        "assertion_to_groups": {k: sorted(set(v)) for k, v in sorted(assertion_groups.items())},
        "root_to_dependent_groups": {k: sorted(set(v)) for k, v in sorted(root_dependents.items())},
        "event_to_dependent_groups": {k: sorted(set(v)) for k, v in sorted(event_dependents.items())},
        "premise_to_dependent_groups": {k: sorted(set(v)) for k, v in sorted(premise_dependents.items())},
        "set_rule_to_dependents": {k: sorted(set(v)) for k, v in sorted(request_dependents.items())},
        "rule_to_dependent_groups": {k: sorted(set(v)) for k, v in sorted(rule_dependents.items())},
        "question_to_assertions": {k: sorted(set(v)) for k, v in sorted(question_assertions.items())},
        "question_to_possible_conflicts": {k: sorted(set(v)) for k, v in sorted(question_possible.items())},
        "decision_to_consumers": {k: sorted(set(v)) for k, v in sorted(consumers.items())},
    }
    graph = {
        "schema": GRAPH_SCHEMA,
        "run": {"run_id": "run:proof:%s" % snapshot.get("id"), "project": (snapshot.get("workspace") or {}).get("name"),
                "snapshot_id": snapshot.get("id"), "analysis_version": ANALYSIS_VERSION,
                "rules_version": RULES_VERSION, "source_hash": snapshot.get("source_hash")},
        "rules": copy.deepcopy(RULE_REGISTRY),
        "assertions": assertions, "groups": groups, "roots": roots,
        "reverse": reverse,
        "settlement": {
            "schema": "proof-settlement-1", "decisions": decisions,
            "finite_groups": list(settled.finite_groups),
            "conflict_groups": list(settled.conflict_groups),
            "conflict_assertions": sorted(conflict_assertions),
            "used_groups": list(settled.used_groups), "cycles_removed": list(settled.cycles_removed),
            "revoked_roots": sorted(revoked_r), "revoked_groups": sorted(revoked_g),
            "available_roots": available_roots,
        },
        "projection_base": {"claims": base_claims, "entity_tags": base_tags,
                            "structure": copy.deepcopy(snapshot.get("structure")),
                            "equif_relations": [copy.deepcopy(r) for r in (snapshot.get("relations") or [])
                                                if isinstance(r, dict) and r.get("type") == "EQUIV_FOR"]},
        "claim_assertion": claim_assertion,
        "normal_assertions": normal_assertion, "factor_assertions": factor_assertion,
    }
    # Base maps are filled later from snapshot originals to keep revoke reversible.
    graph["_meta"] = {"root_count": len(roots), "group_count": len(groups), "assertion_count": len(assertions)}
    graph["digest"] = proof_graph_digest(graph)
    meta = {"claim_assertion": claim_assertion, "normal_assertion": normal_assertion,
            "factor_assertion": factor_assertion}
    return graph, meta


def verify_reverse_indexes(graph: Dict[str, Any]) -> List[str]:
    """Recompute every reverse index from forward records and compare."""
    errors: List[str] = []
    rev = graph.get("reverse") or {}
    assertions = graph.get("assertions") or {}
    groups = graph.get("groups") or {}
    def collect(exp):
        if rev.get(exp) != exp:
            errors.append("reverse_mismatch:" + exp)
    exp: Dict[str, Any] = {k: {} for k in ("subject_to_assertions", "assertion_to_groups",
                                           "root_to_dependent_groups", "event_to_dependent_groups",
                                           "premise_to_dependent_groups", "rule_to_dependent_groups",
                                           "set_rule_to_dependents", "question_to_assertions")}
    for aid, a in sorted(assertions.items()):
        exp["subject_to_assertions"].setdefault(a["subject_id"], []).append(aid)
        exp["question_to_assertions"].setdefault(a["proposition"]["question_key"], []).append(aid)
        exp["assertion_to_groups"].setdefault(aid, [])
    for gid, g in sorted(groups.items()):
        exp["assertion_to_groups"].setdefault(g["target"], []).append(gid)
        for rid in g.get("root_ids") or []:
            exp["root_to_dependent_groups"].setdefault(rid, []).append(gid)
        for eid in g.get("event_ids") or []:
            exp["event_to_dependent_groups"].setdefault(eid, []).append(gid)
        for pid in g.get("premise_ids") or []:
            exp["premise_to_dependent_groups"].setdefault(pid, []).append(gid)
        exp["rule_to_dependent_groups"].setdefault(g["rule"]["id"], []).append(gid)
        for w in g.get("watch") or []:
            exp["set_rule_to_dependents"].setdefault(w, []).append(gid)
    for key, val in exp.items():
        want = {k: sorted(set(v)) for k, v in sorted(val.items())}
        if rev.get(key) != want:
            errors.append("reverse_content_mismatch:" + key)
    # every fusion/root/premise must exist in forward tables
    for gid, g in groups.items():
        for rid in g.get("root_ids") or []:
            if rid not in (graph.get("roots") or {}):
                errors.append("dangling_root:%s:%s" % (gid, rid))
        for pid in g.get("premise_ids") or []:
            if pid not in assertions:
                errors.append("dangling_premise:%s:%s" % (gid, pid))
    return errors


def project_snapshot_from_graph(snapshot: Dict[str, Any], graph: Dict[str, Any]) -> Dict[str, Any]:
    """Project settled proof results into claims/tags/families/relations.

    The original projection base is stored in graph["projection_base"], so
    repeated settlement/revocation always starts from the same original facts
    (no null overwrite, no duplicated history prose).
    """
    base = graph.get("projection_base") or {}
    decisions = (graph.get("settlement") or {}).get("decisions") or {}
    assertions = graph.get("assertions") or {}
    claim_assertion = graph.get("claim_assertion") or {}
    factor_assert = graph.get("factor_assertions") or {}
    normal_assert = graph.get("normal_assertions") or {}
    out = dict(snapshot)
    base_claims = base.get("claims") or {}
    if isinstance(snapshot.get("claims"), list):
        claims = []
        for raw in snapshot.get("claims") or []:
            c = copy.deepcopy(raw)
            aid = claim_assertion.get(str(c.get("id")))
            if aid:
                dec = decisions.get(aid, "unknown")
                orig = base_claims.get(str(c.get("id"))) or raw
                # A conflicting/refuted numeric factor on the same carried
                # normal_return claim invalidates the claim too (cannot keep a
                # proved label after its numeric certificate conflicts).
                subj = str(c.get("subject") or "")
                faid = factor_assert.get(subj)
                if faid and decisions.get(faid) != "proved":
                    dec = decisions.get(faid, "unknown")
                c["proof_assertion_id"] = aid
                c["proof_decision"] = dec
                if faid:
                    c["proof_factor_assertion_id"] = faid
                if dec == "proved":
                    c["strength"] = orig.get("strength", "proved")
                    c["lifecycle"] = orig.get("lifecycle", "active")
                    c["proof_eligible"] = True
                    c["coverage"] = orig.get("coverage", c.get("coverage"))
                    c.pop("proof_gap", None)
                else:
                    c["legacy_original_strength"] = orig.get("strength")
                    c["strength"] = "unknown"
                    c["lifecycle"] = "quarantined"
                    c["proof_eligible"] = False
                    c["coverage"] = "unproved"
                    c["proof_gap"] = "proof_" + dec
                    gaps = list(orig.get("unknowns") or [])
                    if c["proof_gap"] not in gaps:
                        gaps.append(c["proof_gap"])
                    c["unknowns"] = gaps
            claims.append(c)
        out["claims"] = claims
    # Entity tags: restore original then strip proof-derived tags when the
    # function's normal-return/factor migration is not proved.
    base_tags = base.get("entity_tags") or {}
    if isinstance(snapshot.get("entities"), list):
        ents = []
        for raw in snapshot.get("entities") or []:
            e = copy.deepcopy(raw)
            if e.get("kind") == "function" and e.get("id") in base_tags:
                orig_tags = list(base_tags[e["id"]])
                n_aid = normal_assert.get(e["id"])
                f_aid = factor_assert.get(e["id"])
                keep_ok = True
                if n_aid and decisions.get(n_aid) != "proved":
                    keep_ok = False
                if f_aid and decisions.get(f_aid) != "proved":
                    keep_ok = False
                e["behavior_tags"] = list(orig_tags) if keep_ok else [
                    t for t in orig_tags if t not in TAG_PROOF_DEPENDENT]
                e["proof_eligible"] = bool(keep_ok)
                if n_aid:
                    e["proof_normal_return_assertion"] = n_aid
                if f_aid:
                    e["proof_factor_assertion"] = f_aid
                    e["proof_factor"] = assertions.get(f_aid, {}).get("predicate", {}).get("factor")
            ents.append(e)
        out["entities"] = ents
    # Structure/value families and equivalence relations: a family is proved
    # only when no member's migrated proof is invalid; otherwise quarantine its
    # confidence and equivalence links (raw base remains in projection_base).
    if isinstance(base.get("structure"), dict):
        st = copy.deepcopy(base["structure"])
        base_rels = base.get("relations") or []
        for fam in st.get("families") or []:
            if not isinstance(fam, dict):
                continue
            f_ok = True
            for m in fam.get("members") or []:
                sid = m.get("entity_id") if isinstance(m, dict) else None
                for aidmap in (normal_assert, factor_assert):
                    aid = aidmap.get(sid) if sid else None
                    if aid and decisions.get(aid) != "proved":
                        f_ok = False
            if fam.get("confidence") == "proved" and not f_ok:
                fam["legacy_original_confidence"] = fam.get("confidence")
                fam["confidence"] = "quarantined"
                fam["proof_eligible"] = False
                fam["proof_gap"] = "member_proof_not_usable"
                if not str(fam.get("shared_summary") or "").startswith("[证明撤回]"):
                    fam["shared_summary"] = "[证明撤回] 成员证明不完整或冲突，数值等价族不可作为当前证明；" + str(fam.get("shared_summary") or "")
        out["structure"] = st
    if isinstance(snapshot.get("relations"), list):
        equif_base = base.get("equif_relations")
        if not isinstance(equif_base, list):
            equif_base = [r for r in (base.get("relations") or []) if isinstance(r, dict)
                          and r.get("type") == "EQUIV_FOR"]
        equif_by_id = {str(r.get("id")): r for r in equif_base if isinstance(r, dict)}
        rels = []
        for raw in snapshot["relations"]:
            if not isinstance(raw, dict):
                rels.append(raw); continue
            base_rel = equif_by_id.get(str(raw.get("id"))) if raw.get("type") == "EQUIV_FOR" else None
            r = copy.deepcopy(base_rel if base_rel is not None else raw)
            if r.get("type") == "EQUIV_FOR":
                f_ok = True
                for sid in (r.get("source"), r.get("target")):
                    for aidmap in (normal_assert, factor_assert):
                        aid = aidmap.get(sid) if sid else None
                        if aid and decisions.get(aid) != "proved":
                            f_ok = False
                if not f_ok:
                    r["legacy_original_certainty"] = r.get("certainty")
                    r["certainty"] = "quarantined"
                    r["proof_eligible"] = False
                    r["proof_gap"] = "member_proof_not_usable"
            rels.append(r)
        out["relations"] = rels
    out["proof_graph"] = graph
    return out


def finalize_proof(snapshot: Dict[str, Any], *, revoked_roots: Iterable[str] = (),
                   revoked_groups: Iterable[str] = ()) -> Dict[str, Any]:
    """Build, settle, verify and project one real snapshot's proof graph."""
    out = copy.deepcopy(snapshot)
    # Preserve original base before any projection (called before preprocess).
    graph, meta = _build_and_settle(out, revoked_roots=revoked_roots, revoked_groups=revoked_groups)
    base = graph.setdefault("projection_base", {})
    base["claims"] = copy.deepcopy(meta["claim_assertion"]) if False else base.get("claims", {})
    # original claims for migrated normal_return ids
    base_claims = {}
    for c in out.get("claims") or []:
        if isinstance(c, dict) and c.get("id") in meta["claim_assertion"]:
            base_claims[str(c["id"])] = copy.deepcopy(c)
    base["claims"] = base_claims
    # entity tags snapshot for migrated function subjects
    migrated = set(meta["normal_assertion"]) | set(meta["factor_assertion"])
    base["entity_tags"] = {e["id"]: list(e.get("behavior_tags") or []) for e in out.get("entities") or []
                           if isinstance(e, dict) and e.get("id") in migrated}
    base["structure"] = copy.deepcopy(out.get("structure"))
    base["equif_relations"] = [copy.deepcopy(r) for r in (out.get("relations") or [])
                               if isinstance(r, dict) and r.get("type") == "EQUIV_FOR"]
    base.pop("relations", None)
    graph["digest"] = proof_graph_digest(graph)
    errs = verify_reverse_indexes(graph)
    if errs:
        raise RuntimeError("proof reverse indexes inconsistent: " + "; ".join(errs[:4]))
    out = project_snapshot_from_graph(out, graph)
    out["proof_summary"] = {
        "schema": "proof-summary-1", "graph_digest": graph["digest"],
        "assertions": len(graph["assertions"]), "groups": len(graph["groups"]),
        "roots": len(graph["roots"]),
        "decisions": dict((graph.get("settlement") or {}).get("decisions") or {}),
        "conflicts": list((graph.get("settlement") or {}).get("conflict_assertions") or []),
        "revoked_roots": list((graph.get("settlement") or {}).get("revoked_roots") or []),
        "consumers": "claims/tags/families/relations projected after settlement",
    }
    return out


def settle_snapshot_proof(snapshot: Dict[str, Any], *, revoked_roots: Optional[Iterable[str]] = None,
                          revoked_groups: Optional[Iterable[str]] = None,
                          extra_groups: Optional[Sequence[Dict[str, Any]]] = None,
                          replace: bool = False) -> Dict[str, Any]:
    """Re-settle an existing proof graph with revocation/failure overrides.

    Returns a new snapshot; the input snapshot is not modified.  Revocations
    are cumulative by default and applied to roots/groups by exact ID.
    """
    graph = copy.deepcopy((snapshot.get("proof_graph") if isinstance(snapshot, dict) else None) or {})
    if not graph.get("schema"):
        base = finalize_proof(snapshot)
        graph = copy.deepcopy(base["proof_graph"])
    old_roots = set(graph.get("revoked_roots") or (graph.get("settlement") or {}).get("revoked_roots") or [])
    old_groups = set(graph.get("revoked_groups") or (graph.get("settlement") or {}).get("revoked_groups") or [])
    new_roots = set(map(str, revoked_roots or []))
    new_groups = set(map(str, revoked_groups or []))
    roots_rev = new_roots if replace else old_roots | new_roots
    groups_rev = new_groups if replace else old_groups | new_groups
    # Ensure every revoked ID is known; unknown IDs are kept for auditability
    # but reported in settlement rather than silently ignored.
    graph["revoked_roots"] = sorted(roots_rev)
    graph["revoked_groups"] = sorted(groups_rev)
    # Re-run settlement on forward graph without rebuilding roots from scratch.
    assertions = graph.get("assertions") or {}
    groups = graph.get("groups") or {}
    # Additional registered evidence groups (e.g. a concrete counterexample or
    # a second independent support path).  They must point at existing
    # assertions/roots and use a registered rule; nothing self-signs here.
    for raw in extra_groups or []:
        if not isinstance(raw, dict) or not raw.get("id"):
            raise ValueError("extra group needs id")
        gid = str(raw["id"])
        if gid in (graph.get("roots") or {}):
            raise ValueError("extra group id collides with a root: " + gid)
        tgt = str(raw.get("target") or "")
        if tgt not in assertions:
            raise ValueError("extra group target is not a registered assertion: " + tgt)
        direction = str(raw.get("direction") or "+")
        if direction not in ("+", "-"):
            raise ValueError("extra group direction must be + or -")
        rule = raw.get("rule") if isinstance(raw.get("rule"), dict) else {"id": raw.get("rule_id")}
        rid = str((rule or {}).get("id") or (rule or {}).get("rule_id") or "")
        if rid not in RULE_REGISTRY:
            raise ValueError("extra group uses unregistered rule: " + rid)
        root_ids = [str(x) for x in (raw.get("root_ids") or [])]
        if not root_ids or any(r not in (graph.get("roots") or {}) for r in root_ids):
            raise ValueError("extra group needs existing registered roots")
        premise_ids = [str(x) for x in (raw.get("premise_ids") or [])]
        if any(p not in assertions for p in premise_ids):
            raise ValueError("extra group has an unresolved premise")
        cert = raw.get("certificate") if isinstance(raw.get("certificate"), dict) else {}
        if not cert or not cert.get("type"):
            raise ValueError("extra group needs a typed certificate")
        events = [str(x) for x in (raw.get("event_ids") or [])]
        watch = [str(x) for x in (raw.get("watch") or ["set:rule:%s:v1" % rid])]
        scope_id = str(raw.get("scope_id") or "scope:extra:" + gid)
        _add_group(groups, assertions, graph["roots"], gid, rid, tgt, direction, scope_id,
                   root_ids, premise_ids, copy.deepcopy(cert), events, watch)
        group = copy.deepcopy(groups[gid])
        group["payload"] = copy.deepcopy(raw.get("payload") or {})
        group["source"] = str(raw.get("source") or "registered-extra-evidence")
        groups[gid] = group
        # Extend reverse maps for the added forward group; settlement below
        # recomputes conflict-question entries.
        rev0 = graph.setdefault("reverse", {})
        rev0.setdefault("assertion_to_groups", {}).setdefault(tgt, []).append(gid)
        for r in root_ids:
            rev0.setdefault("root_to_dependent_groups", {}).setdefault(r, []).append(gid)
        for e in events:
            rev0.setdefault("event_to_dependent_groups", {}).setdefault(e, []).append(gid)
        for p in premise_ids:
            rev0.setdefault("premise_to_dependent_groups", {}).setdefault(p, []).append(gid)
        rev0.setdefault("rule_to_dependent_groups", {}).setdefault(rid, []).append(gid)
        for w in watch:
            rev0.setdefault("set_rule_to_dependents", {}).setdefault(w, []).append(gid)
    for key in ("assertion_to_groups", "root_to_dependent_groups", "event_to_dependent_groups",
                "premise_to_dependent_groups", "rule_to_dependent_groups", "set_rule_to_dependents"):
        rvmap = graph.setdefault("reverse", {}).get(key)
        if isinstance(rvmap, dict):
            for k in list(rvmap):
                rvmap[k] = sorted(set(rvmap[k]))
    all_roots = sorted((graph.get("roots") or {}).keys())
    available = [r for r in all_roots if r not in roots_rev]
    candidates = _kernel_groups(groups, groups_rev)
    from .proof_dependency import settle_dependency_graph
    settled = settle_dependency_graph(sorted(assertions), available, candidates)
    decisions = dict(settled.decisions)
    graph["settlement"] = {
        "schema": "proof-settlement-1", "decisions": decisions,
        "finite_groups": list(settled.finite_groups), "conflict_groups": list(settled.conflict_groups),
        "conflict_assertions": sorted(a for a, d in decisions.items() if d == "conflict"),
        "used_groups": list(settled.used_groups), "cycles_removed": list(settled.cycles_removed),
        "revoked_roots": sorted(roots_rev), "revoked_groups": sorted(groups_rev),
        "available_roots": available,
        "unknown_revoked_roots": sorted(r for r in roots_rev if r not in (graph.get("roots") or {})),
        "unknown_revoked_groups": sorted(g for g in groups_rev if g not in groups),
    }
    for aid, a in assertions.items():
        dec = decisions.get(aid, "unknown")
        a["decision"] = dec; a["proof_eligible"] = dec == "proved"
        a["lifecycle"] = "active" if dec in ("proved", "refuted") else "quarantined"
        a["conflict"] = dec == "conflict"
    for gid, g in groups.items():
        dec = decisions.get(g["target"], "unknown")
        g["status"] = ("retired" if gid in groups_rev else "conflict" if dec == "conflict"
                       else "usable" if gid in set(settled.used_groups or []) else "blocked")
        g["eligible"] = gid in set(settled.finite_groups or [])
    # Refresh conflict-focused reverse entries.
    rev = graph.get("reverse") or {}
    q_possible: Dict[str, List[str]] = {}
    for aid, a in assertions.items():
        qk = a["proposition"]["question_key"]
        if decisions.get(aid) == "conflict":
            q_possible.setdefault(qk, []).extend(sorted(g["id"] for g in groups.values() if g["target"] == aid))
        else:
            q_possible.setdefault(qk, [])
    rev["question_to_possible_conflicts"] = {k: sorted(set(v)) for k, v in sorted(q_possible.items())}
    graph["reverse"] = rev
    errs = verify_reverse_indexes(graph)
    if errs:
        raise RuntimeError("proof reverse indexes inconsistent after settlement: " + "; ".join(errs[:4]))
    graph["digest"] = proof_graph_digest(graph)
    out = project_snapshot_from_graph(copy.deepcopy(snapshot), graph)
    binding = out.get("proof_binding") if isinstance(out.get("proof_binding"), dict) else {}
    binding.update({"schema": BINDING_SCHEMA, "analysis_version": ANALYSIS_VERSION,
                    "rules_version": RULES_VERSION, "snapshot_id": out.get("id"),
                    "input_digest": out.get("source_hash") or "",
                    "proof_graph_digest": graph["digest"]})
    out["proof_binding"] = binding
    out["proof_summary"] = {
        "schema": "proof-summary-1", "graph_digest": graph["digest"],
        "assertions": len(assertions), "groups": len(groups), "roots": len(graph.get("roots") or {}),
        "decisions": decisions, "conflicts": list(graph["settlement"]["conflict_assertions"]),
        "revoked_roots": sorted(roots_rev), "revoked_groups": sorted(groups_rev),
        "consumers": "claims/tags/families/relations projected after settlement",
    }
    return out


def _refresh_graph_identity(snapshot: Dict[str, Any], new_id: str, new_seq: int,
                            old_id: str) -> Dict[str, Any]:
    graph = snapshot.get("proof_graph")
    if not isinstance(graph, dict):
        return snapshot
    run = graph.setdefault("run", {})
    run["snapshot_id"] = new_id
    run["run_id"] = "run:proof:%s" % new_id
    graph["digest"] = proof_graph_digest(graph)
    snapshot["id"] = new_id
    snapshot["seq"] = new_seq
    snapshot["parent_id"] = old_id
    snapshot["is_current"] = False
    snapshot["source_hash"] = snapshot.get("source_hash") or ""
    binding = snapshot.get("proof_binding") if isinstance(snapshot.get("proof_binding"), dict) else {}
    binding.update({"schema": BINDING_SCHEMA, "analysis_version": ANALYSIS_VERSION,
                    "rules_version": RULES_VERSION, "snapshot_id": new_id,
                    "input_digest": snapshot.get("source_hash") or "",
                    "proof_graph_digest": graph.get("digest")})
    snapshot["proof_binding"] = binding
    prep = snapshot.get("preprocess")
    if isinstance(prep, dict):
        def refresh_ids(obj):
            if isinstance(obj, dict):
                return {k: refresh_ids(v) for k, v in obj.items()}
            if isinstance(obj, list):
                return [refresh_ids(v) for v in obj]
            if obj == old_id:
                return new_id
            return obj
        snapshot["preprocess"] = refresh_ids(prep)
        snapshot["preprocess"].setdefault("manifest", {})["snapshot_id"] = new_id
    if isinstance(snapshot.get("proof_summary"), dict):
        snapshot["proof_summary"]["graph_digest"] = graph.get("digest")
    return snapshot


def revoke_snapshot_proof(snapshot: Dict[str, Any], *, root_ids: Iterable[str] = (),
                          group_ids: Iterable[str] = (), extra_groups: Optional[Sequence[Dict[str, Any]]] = None,
                          replace: bool = False, new_snapshot_id: Optional[str] = None,
                          new_seq: Optional[int] = None) -> Dict[str, Any]:
    """Public revocation/conflict entry: re-settle, project, and assign a new
    snapshot identity so the old publication remains readable and saveable.

    The returned snapshot can be passed directly to Store.save_snapshot without
    overwriting the prior version; old raw rows/claims stay untouched.
    """
    old_id = str(snapshot.get("id") or "snapshot")
    old_seq = int(snapshot.get("seq") or 0)
    settled = settle_snapshot_proof(snapshot, revoked_roots=root_ids, revoked_groups=group_ids,
                                    extra_groups=extra_groups, replace=replace)
    gdig = str((settled.get("proof_graph") or {}).get("digest") or "")[:8]
    sid = new_snapshot_id or ("%s:rev:%s" % (old_id, gdig))
    seq = (int(new_seq) if new_seq is not None else
           old_seq + 100000 + (int(gdig or "0" * 8, 16) % 800000000))
    settled = _refresh_graph_identity(settled, sid, seq, old_id)
    # Re-verify reverse indexes after identity refresh (graph digest changed).
    errs = verify_reverse_indexes(settled.get("proof_graph") or {})
    if errs:
        raise RuntimeError("proof graph invalid after revocation: " + "; ".join(errs[:4]))
    return settled


def add_proof_group(snapshot: Dict[str, Any], group: Dict[str, Any], *,
                    new_snapshot_id: Optional[str] = None,
                    new_seq: Optional[int] = None) -> Dict[str, Any]:
    """Add one registered support/refutation group and re-settle (new identity)."""
    old_id = str(snapshot.get("id") or "snapshot")
    old_seq = int(snapshot.get("seq") or 0)
    settled = settle_snapshot_proof(snapshot, extra_groups=[group])
    gdig = str((settled.get("proof_graph") or {}).get("digest") or "")[:8]
    sid = new_snapshot_id or ("%s:ev:%s" % (old_id, gdig))
    seq = (int(new_seq) if new_seq is not None else
           old_seq + 100000 + (int(gdig or "0" * 8, 16) % 800000000))
    return _refresh_graph_identity(settled, sid, seq, old_id)


def proof_view(snapshot: Dict[str, Any], *, subject_id: Optional[str] = None,
               assertion_id: Optional[str] = None, group_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Return a finite, explainable proof view for inspect/HTTP consumers."""
    graph = snapshot.get("proof_graph") if isinstance(snapshot, dict) else None
    if not isinstance(graph, dict) or graph.get("schema") != GRAPH_SCHEMA:
        return None
    assertions = graph.get("assertions") or {}
    groups = graph.get("groups") or {}
    roots = graph.get("roots") or {}
    decisions = (graph.get("settlement") or {}).get("decisions") or {}
    selected_assertions: Set[str] = set()
    if assertion_id and assertion_id in assertions:
        selected_assertions.add(assertion_id)
    elif group_id and group_id in groups:
        selected_assertions.add(groups[group_id]["target"])
    elif subject_id:
        rev = graph.get("reverse") or {}
        selected_assertions.update(rev.get("subject_to_assertions", {}).get(subject_id, []))
    # Include premise assertions and their groups transitively (for a chain).
    queue = list(selected_assertions)
    selected_groups: Set[str] = set()
    while queue:
        aid = queue.pop(0)
        for gid in (graph.get("reverse") or {}).get("assertion_to_groups", {}).get(aid, []):
            if gid in selected_groups:
                continue
            selected_groups.add(gid)
            for pid in groups.get(gid, {}).get("premise_ids") or []:
                if pid not in selected_assertions:
                    selected_assertions.add(pid)
                    queue.append(pid)
    selected_roots: Set[str] = set()
    for gid in selected_groups:
        selected_roots.update(groups.get(gid, {}).get("root_ids") or [])
    def slim_group(g: Dict[str, Any]) -> Dict[str, Any]:
        return {k: copy.deepcopy(v) for k, v in g.items() if k != "certificate"} | {
            "certificate_digest": (g.get("certificate") or {}).get("digest"),
            "certificate_type": (g.get("certificate") or {}).get("type"),
            "certificate": copy.deepcopy(g.get("certificate")),
        }
    out_assertions = []
    for aid in sorted(selected_assertions):
        a = copy.deepcopy(assertions.get(aid, {}))
        out_assertions.append(a)
    out_groups = [slim_group(groups[gid]) for gid in sorted(selected_groups) if gid in groups]
    out_roots = [copy.deepcopy(roots[rid]) for rid in sorted(selected_roots) if rid in roots]
    # One short finite chain for display: follow proved positive groups and
    # premise edges, without claiming global completeness.
    chain: List[str] = []
    seen_g: Set[str] = set()
    def walk_group(gid: str, depth: int = 0) -> None:
        if gid in seen_g or gid not in groups or depth > 12:
            return
        seen_g.add(gid)
        g = groups[gid]
        for pid in g.get("premise_ids") or []:
            for pgid in (graph.get("reverse") or {}).get("assertion_to_groups", {}).get(pid, []):
                if groups.get(pgid, {}).get("direction") == "+" and groups.get(pgid, {}).get("eligible"):
                    walk_group(pgid, depth + 1)
        chain.append(gid)
    for aid in sorted(selected_assertions):
        if decisions.get(aid) == "proved":
            for gid in (graph.get("reverse") or {}).get("assertion_to_groups", {}).get(aid, []):
                if groups.get(gid, {}).get("eligible"):
                    walk_group(gid)
    return {
        "schema": "proof-view-1", "graph_digest": graph.get("digest"),
        "settlement": copy.deepcopy(graph.get("settlement")),
        "assertions": out_assertions,
        "groups": out_groups,
        "roots": out_roots,
        "finite_chain": chain,
        "display_note": "有限证据链只展示一条已结算路径；其它组、反证与缺口在 assertions/groups/roots 中保留，资格与显示深度无关。",
    }


__all__ = ["RULE_REGISTRY", "GRAPH_SCHEMA", "BINDING_SCHEMA", "finalize_proof",
           "settle_snapshot_proof", "revoke_snapshot_proof", "add_proof_group", "proof_view",
           "proof_graph_digest", "verify_reverse_indexes", "project_snapshot_from_graph"]
