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

GRAPH_SCHEMA = "proof-graph-2"
BINDING_SCHEMA = "proof-binding-2"
RULE_REGISTRY: Dict[str, Dict[str, Any]] = {
    "return.direct_poly": {
        "id": "return.direct_poly", "version": 3,
        "inputs": ["definition", "binding", "normal_exits", "optional:return_value_premise"],
        "predicates": ["normal_return", "return_scale"],
        "quantifier": "forall", "certificate": "poly-cert-1",
        "checker": "poly-source-replay-2", "budget": {"witness_atoms": 3, "terms": 4096},
        "positive_example": "source-verified scale(x)=2*x; caller normal return then k*x factor from its own normal_return premise",
        "negative_example": "claim/source mismatch (2x vs 3x), empty certificate, wrong subject root, or return/factor mutual support",
        "failure_reasons": ["missing_root", "unproved_closure", "certificate_replay_failed"],
    },
    "return.compose_call": {
        "id": "return.compose_call", "version": 3,
        "inputs": ["all_callee_normal_return_premises", "definition", "binding", "normal_exits", "all_call_bindings"],
        "predicates": ["normal_return", "return_scale"],
        "quantifier": "forall", "certificate": "poly-substitution-1",
        "checker": "poly-substitution-replay-2", "budget": {"witness_atoms": 3, "terms": 4096},
        "positive_example": "direct call, local/relay alias and two-call expression each substitute callee normal_return at every call occurrence",
        "negative_example": "missing/extra premise, wrong argument or local binding, or callee premise refuted/unknown/revoked",
        "failure_reasons": ["unresolved_premise", "argument_mapping_mismatch", "certificate_replay_failed"],
    },
    "call.count_exact": {
        "id": "call.count_exact", "version": 3,
        "inputs": ["definition", "call_events", "normal_exits"],
        "predicates": ["call_count"],
        "quantifier": "per_normal_execution", "certificate": "event-count-paths-2",
        "checker": "entry-binding-trace-replay-3", "budget": {"events": 256, "bool_variables": 6, "paths": 64},
        "positive_example": "every feasible entry bool valuation replays through assignments/if-else/ternary with exactly one executed target call",
        "negative_example": "zero calls, a feasible entry valuation with non-one count, skipped ternary branch counted, overwritten condition ignored, or unresolved branch/target",
        "failure_reasons": ["event_unresolved", "coverage_open", "count_mismatch"],
    },
}
TAG_PROOF_DEPENDENT = {"returns_double", "returns_zero", "returns_constant", "returns_input",
                       "conditional_result", "pure_candidate", "strict_decrease", "clamp_decrement"}
# Legacy return dependencies govern returned-value behavior only; write/state
# tags (strict_decrease/clamp_decrement) come from separate storage claims and
# must not be stripped by a return-claim withdrawal.
LEGACY_RETURN_TAGS = {"returns_double", "returns_zero", "returns_constant", "returns_input",
                      "conditional_result", "pure_candidate"}
LEGACY_DEP_ENTITY_KEYS = ("behavior_tags", "proof_eligible", "proof_gap",
                          "proof_dependency_id", "proof_dependency_withdrawn_roots",
                          "proof_dependency_reasons")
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


def proof_material_digest(snapshot: Any) -> str:
    """Digest every source/proof input that gives a stored graph its meaning.

    Covers file contents, resolved call operations, function result/contract
    records, all claims, equivalence relations, structure families and
    explicit call-count target registrations.  It deliberately excludes the
    derived proof graph/summary/binding and preprocess payloads: these are
    validated/rebuilt separately.  Any post-save SQLite edit to source,
    operations, result, claim or target specs invalidates the binding.
    """
    if not isinstance(snapshot, dict):
        return ""
    from .source_pool import SourceRecord
    files = []
    for f in snapshot.get("files") or []:
        if not isinstance(f, dict):
            continue
        if isinstance(f, SourceRecord):
            digest_text = f.content_digest()
        else:
            content = f.get('content')
            digest_text = hashlib.sha256(content.encode()).hexdigest() if isinstance(content, str) else None
        files.append({
            "id": f.get("id"), "path": f.get("path"), "language": f.get("language"),
            "hash": f.get("hash"), "size": f.get("size"),
            "content_sha256": digest_text,
        })
    entity_keys = ("id", "kind", "name", "path", "language", "domain", "result",
                   "normal_return", "status", "params", "span", "summary",
                   "behavior_tags", "poly_signature", "proof_eligible",
                   "proof_normal_return_assertion", "proof_factor_assertion",
                   "proof_factor", "legacy_original_behavior_tags",
                   "proof_gap", "proof_dependency_id", "proof_dependency_withdrawn_roots",
                   "proof_dependency_reasons", "legacy_original_result", "legacy_rule_unverified")
    entities = [{k: e.get(k) for k in entity_keys if k in e}
                for e in snapshot.get("entities") or [] if isinstance(e, dict)]
    claims = [c for c in snapshot.get("claims") or [] if isinstance(c, dict)]
    operations = [o for o in snapshot.get("operations") or [] if isinstance(o, dict)]
    equif = [r for r in snapshot.get("relations") or []
             if isinstance(r, dict) and r.get("type") == "EQUIV_FOR"]
    families = (snapshot.get("structure") or {}).get("families") or []
    payload = {"files": files, "entities": entities, "operations": operations,
               "claims": claims, "equif_relations": equif, "families": families,
               "call_target_specs": _normalize_call_target_specs(snapshot),
               "condition_assumptions": snapshot.get("condition_assumptions") or [],
               "call_events": snapshot.get("call_events") or [],
               "assertions_enabled": snapshot.get("assertions_enabled", True)}
    # Hash exactly the legacy canonical JSON bytes, with bounded list buffers.
    digest = hashlib.sha256()
    def emit(value):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    digest.update(b"{")
    for pos, (key, value) in enumerate(sorted(payload.items())):
        if pos:
            digest.update(b",")
        digest.update(emit(key) + b":")
        if not isinstance(value, list):
            digest.update(emit(value))
            continue
        digest.update(b"[")
        for start in range(0, len(value), 128):
            if start:
                digest.update(b",")
            digest.update(emit(value[start:start + 128])[1:-1])
        digest.update(b"]")
    digest.update(b"}")
    return digest.hexdigest()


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


BUILTIN_NUMERIC_TYPES = ("int", "u32")


class _UnsupportedSource(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _seal_certificate(cert: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(cert)
    out["digest"] = _sha_json({k: v for k, v in out.items() if k != "digest"})
    return out


def _op_target(op: Dict[str, Any], functions: Dict[str, Any]) -> Optional[str]:
    direct = op.get("callee_entity")
    if isinstance(direct, str) and direct in functions:
        # A direct field must agree with the resolved targets when both exist.
        listed = {t.get("entity_id") for t in (op.get("targets") or [])
                  if isinstance(t, dict) and t.get("entity_id") in functions}
        if listed and direct not in listed:
            return None
        return direct
    listed = {t.get("entity_id") for t in (op.get("targets") or [])
              if isinstance(t, dict) and t.get("entity_id") in functions}
    if len(listed) == 1:
        return next(iter(listed))
    return None


def _free_names(node: ast.AST) -> Set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _subst_names(node: ast.AST, env: Dict[str, ast.AST]) -> ast.AST:
    class Subst(ast.NodeTransformer):
        def visit_Name(self, n: ast.Name):
            if n.id in env:
                return ast.copy_location(copy.deepcopy(env[n.id]), n)
            return n
    return ast.fix_missing_locations(Subst().visit(copy.deepcopy(node)))


def _straight_line_fragment(fn: ast.FunctionDef) -> bool:
    """A small pure fragment: local assignments then one final return.

    Control flow, loops, try/raise and expression statements with effects are
    deliberately outside this fragment.  Such functions are not promoted by
    the numeric proof minimizer; call counting has its own path analysis.
    """
    body = list(fn.body)
    while body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
            and isinstance(body[0].value.value, str):
        body.pop(0)
    if not body:
        return False
    for i, st in enumerate(body):
        if isinstance(st, ast.Pass):
            continue
        if isinstance(st, ast.Assign):
            if len(st.targets) != 1 or not isinstance(st.targets[0], ast.Name):
                return False
            continue
        if isinstance(st, ast.AnnAssign):
            if not isinstance(st.target, ast.Name) or st.value is None:
                return False
            continue
        if isinstance(st, ast.Return):
            # The return must be the last executable statement.
            return all(isinstance(rest, (ast.Pass,)) for rest in body[i + 1:]) and st.value is not None
        return False
    return False


def _inline_function_return(sid: str, ctx: Dict[str, Any], *, stack: Tuple[str, ...] = ()) -> Dict[str, Any]:
    """Rebuild a function's normal-return expression from actual source + ops.

    Local assignments and aliases are resolved; every direct call is matched
    to its resolved operation by source span and substituted with the callee's
    own source-derived return expression.  Each call occurrence keeps its
    operation ID, argument expressions and parameter map.  No claim value or
    previously cached proof text is consulted.
    """
    if sid in stack:
        return {"supported": False, "reason": "recursive_call_outside_fragment"}
    functions = ctx["functions"]
    info = ctx["source_info"][sid]
    fn = info["fn"]
    owner = sid
    params = list(info["param_names"])
    num_params = list(info["numeric_params"])
    if not _straight_line_fragment(fn):
        return {"supported": False, "reason": "control_flow_not_in_fragment"}
    local_env: Dict[str, ast.AST] = {}
    occurrences: List[Dict[str, Any]] = []

    def locate(call: ast.Call) -> Dict[str, Any]:
        key = (owner, getattr(call, "lineno", None), getattr(call, "col_offset", -1) + 1)
        ops = ctx["ops_by_loc"].get(key) or []
        if len(ops) != 1:
            # Some frontends record the call at the function-name expression
            # span; fall back only when the line has a single call op and its
            # callee name matches the AST name.
            line_ops = [o for o in ctx["ops_by_line"].get((owner, key[1]), [])
                        if isinstance(call.func, ast.Name) and o.get("callee_name") == call.func.id]
            if len(line_ops) > 1:
                # Disambiguate by closest column distance if needed.
                line_ops.sort(key=lambda o: abs(int((o.get("span") or {}).get("start_col") or 0) - key[2]))
                if len(line_ops) > 1 and abs(int((line_ops[0].get("span") or {}).get("start_col") or 0) - key[2]) == \
                        abs(int((line_ops[1].get("span") or {}).get("start_col") or 0) - key[2]):
                    line_ops = []
            if len(line_ops) != 1 or (ops and ops[0].get("id") not in {o.get("id") for o in line_ops}):
                raise _UnsupportedSource("unresolved_call_operation")
            ops = line_ops
        return ops[0]

    def inline_expr(node: ast.AST) -> ast.AST:
        if isinstance(node, ast.Constant):
            if type(node.value) is int:
                return copy.deepcopy(node)
            raise _UnsupportedSource("non_integer_constant")
        if isinstance(node, ast.Name):
            if node.id in local_env:
                return copy.deepcopy(local_env[node.id])
            if node.id in params:
                if node.id not in num_params:
                    raise _UnsupportedSource("boolean_or_non_numeric_parameter")
                return ast.copy_location(ast.Name(id=node.id, ctx=ast.Load()), node)
            raise _UnsupportedSource("free_name_or_global:" + node.id)
        if isinstance(node, ast.BinOp):
            left = inline_expr(node.left)
            right = inline_expr(node.right)
            op = {"Add": ast.Add, "Sub": ast.Sub, "Mult": ast.Mult}.get(type(node.op).__name__)
            if op is None:
                raise _UnsupportedSource("unsupported_expression_operator")
            return ast.copy_location(ast.BinOp(left=left, op=op(), right=right), node)
        if isinstance(node, ast.UnaryOp):
            inner = inline_expr(node.operand)
            if isinstance(node.op, ast.USub):
                op = ast.USub()
            elif isinstance(node.op, ast.UAdd):
                op = ast.UAdd()
            else:
                raise _UnsupportedSource("unsupported_unary_operator")
            return ast.copy_location(ast.UnaryOp(op=op, operand=inner), node)
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name):
                raise _UnsupportedSource("indirect_call_not_in_fragment")
            if node.keywords:
                raise _UnsupportedSource("keyword_call_not_in_fragment")
            op = locate(node)
            target = _op_target(op, functions)
            if not target:
                raise _UnsupportedSource("unresolved_or_ambiguous_call_target")
            if target not in ctx["source_info"] or target not in ctx["fragment_ok"]:
                raise _UnsupportedSource("callee_not_in_source_fragment")
            if str(op.get("strength") or "") not in ("proved", "verified") or op.get("condition"):
                raise _UnsupportedSource("conditional_call_in_straight_line_fragment")
            if str(op.get("target_closure") or "closed") != "closed":
                raise _UnsupportedSource("callee_target_closure_not_closed")
            args = [inline_expr(a) for a in node.args]
            callee = _inline_function_return(target, ctx, stack=stack + (sid,))
            if not callee.get("supported"):
                raise _UnsupportedSource("callee:" + str(callee.get("reason")))
            cparams = ctx["source_info"][target]["param_names"]
            if len(cparams) != len(args):
                raise _UnsupportedSource("argument_arity_mismatch")
            # Callee return may mention only its parameters; substitute them.
            leftover = _free_names(callee["expression_ast"]) - set(cparams)
            if leftover:
                raise _UnsupportedSource("callee_unresolved_names")
            env = {p: a for p, a in zip(cparams, args)}
            substituted = _subst_names(callee["expression_ast"], env)
            try:
                sub_text = _expr_text_from(substituted)
            except Exception:
                raise _UnsupportedSource("expression_serialization_failed")
            occurrences.append({
                "operation_id": op.get("id"), "callee_entity": target,
                "callee_name": str(functions[target].get("name") or ""),
                "callee_return_expression": callee["expression_text"],
                "arguments": [(_expr_text_from(a) if isinstance(a, ast.AST) else str(a)) for a in args],
                "parameter_map": {p: _expr_text_from(a) for p, a in zip(cparams, args)},
                "substituted_expression": sub_text,
            })
            return ast.copy_location(substituted, node)
        raise _UnsupportedSource("unsupported_expression:" + type(node).__name__)

    ret_expr = None
    covered_ops: List[str] = []
    try:
        for stmt in fn.body:
            if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) \
                    and isinstance(stmt.value.value, str):
                continue
            if isinstance(stmt, ast.Pass):
                continue
            if isinstance(stmt, ast.Assign):
                if len(stmt.targets) != 1 or not isinstance(stmt.targets[0], ast.Name):
                    raise _UnsupportedSource("unsupported_assignment_target")
                before = len(occurrences)
                local_env[stmt.targets[0].id] = inline_expr(stmt.value)
                active_ids = {o["operation_id"] for o in occurrences}
                covered_ops.extend(o["operation_id"] for o in occurrences)
                continue
            if isinstance(stmt, ast.AnnAssign):
                if not isinstance(stmt.target, ast.Name) or stmt.value is None:
                    raise _UnsupportedSource("unsupported_annassign")
                local_env[stmt.target.id] = inline_expr(stmt.value)
                covered_ops.extend(o["operation_id"] for o in occurrences)
                continue
            if isinstance(stmt, ast.Return):
                if stmt.value is None:
                    raise _UnsupportedSource("bare_return")
                ret_expr = inline_expr(stmt.value)
                covered_ops.extend(o["operation_id"] for o in occurrences)
                break
            raise _UnsupportedSource("unsupported_statement:" + type(stmt).__name__)
        if ret_expr is None:
            raise _UnsupportedSource("missing_return_expression")
        # The return-value dependency analysis distinguishes calls whose
        # results actually flow into the returned expression from results
        # overwritten by a later assignment or otherwise discarded.  Keep only
        # active occurrences; discarded calls remain independent call events
        # (call_count) and must not become premises of a numeric return proof.
        all_ops = {o.get("id") for o in ctx["calls_from"].get(sid, [])}
        dep = analyze_legacy_return_dependencies(sid, ctx)
        if dep.get("complete"):
            active_ops = set(dep.get("operations") or [])
            occurrences = [o for o in occurrences
                           if str(o.get("operation_id")) in active_ops]
            seen_ops = {o["operation_id"] for o in occurrences}
            if seen_ops - all_ops:
                raise _UnsupportedSource("call_occurrence_not_in_engine_operations")
        else:
            # Analysis incomplete: retain the conservative full-coverage
            # requirement (every recorded call must be accounted for).
            seen_ops = {o["operation_id"] for o in occurrences}
            if all_ops != seen_ops:
                raise _UnsupportedSource("call_operations_not_fully_accounted")
        expr_text = _expr_text_from(ast.fix_missing_locations(ret_expr))
        free = _free_names(ret_expr)
        if free - set(num_params):
            raise _UnsupportedSource("non_numeric_or_unknown_free_name")
        if _poly_expr_val(expr_text) is None:
            raise _UnsupportedSource("non_polynomial_return_expression")
        return {"supported": True, "expression_ast": ret_expr, "expression_text": expr_text,
                "occurrences": occurrences, "numeric_params": num_params,
                "all_call_ops": sorted(all_ops)}
    except _UnsupportedSource as exc:
        return {"supported": False, "reason": exc.reason}


_UNKNOWN = object()
MAX_CALL_PATH_BOOL_VARS = 6
MAX_CALL_PATH_VARIANTS = 64
CALL_PATH_CONDITION_MODEL = "entry-bindings-versioned-trace-v2"


def replay_call_trace(sid: str, callee: str, bindings: Dict[str, Any],
                      ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Deterministically execute a supported function for one entry valuation.

    This is the concrete replay used both to enumerate paths and to verify a
    stored certificate.  It interprets only straight-line statements, local
    assignments, if/else, boolean/not/bool-op/compare/ternary expressions,
    direct calls and arithmetic evaluation order.  Calls in unselected ternary
    or short-circuit branches are NOT executed.  Assignments bind a new value
    in the current path environment, so `flag=True`/`flag=not flag` are modeled
    as versions rather than as the entry name.  Any unsupported construct
    raises _UnsupportedSource (never a guessed zero).
    """
    info = ctx["source_info"].get(sid)
    if info is None:
        raise _UnsupportedSource("unknown_subject")
    fn = info["fn"]
    functions = ctx["functions"]
    bool_params = list(info.get("bool_params") or [])
    if not isinstance(bindings, dict) or set(bindings) != set(bool_params) \
            or any(type(v) is not bool for v in bindings.values()):
        raise _UnsupportedSource("entry_binding_shape_mismatch")
    if len(bool_params) > MAX_CALL_PATH_BOOL_VARS:
        raise _UnsupportedSource("entry_bool_variable_cap")
    env: Dict[str, Any] = {}
    for p in info.get("param_names") or []:
        env[str(p)] = bindings[str(p)] if p in bindings else _UNKNOWN
    events: List[str] = []
    branch_trace: List[Dict[str, Any]] = []
    owner = sid

    def locate_call(node: ast.Call) -> Dict[str, Any]:
        key = (owner, getattr(node, "lineno", None), getattr(node, "col_offset", -1) + 1)
        ops = ctx["ops_by_loc"].get(key) or []
        if len(ops) != 1:
            line_ops = [o for o in ctx["ops_by_line"].get((owner, key[1]), [])
                        if isinstance(node.func, ast.Name) and o.get("callee_name") == node.func.id]
            if len(line_ops) > 1:
                line_ops.sort(key=lambda o: abs(int((o.get("span") or {}).get("start_col") or 0) - key[2]))
                if abs(int((line_ops[0].get("span") or {}).get("start_col") or 0) - key[2]) == \
                        abs(int((line_ops[1].get("span") or {}).get("start_col") or 0) - key[2]):
                    line_ops = []
            if len(line_ops) != 1 or (ops and ops[0].get("id") not in {o.get("id") for o in line_ops}):
                raise _UnsupportedSource("unresolved_call_operation_in_replay")
            ops = line_ops
        return ops[0]

    def evaluate(node: ast.AST) -> Any:
        if isinstance(node, ast.Constant):
            if type(node.value) is bool:
                return node.value
            if type(node.value) is int:
                return node.value
            raise _UnsupportedSource("unsupported_constant_type")
        if isinstance(node, ast.Name):
            if node.id not in env:
                raise _UnsupportedSource("free_name_in_replay:" + node.id)
            return env[node.id]
        if isinstance(node, ast.UnaryOp):
            if isinstance(node.op, ast.Not):
                v = evaluate(node.operand)
                if type(v) is not bool:
                    raise _UnsupportedSource("boolean_condition_unknown")
                return not v
            if isinstance(node.op, (ast.USub, ast.UAdd)):
                v = evaluate(node.operand)
                if v is _UNKNOWN:
                    return _UNKNOWN
                if type(v) is not int and type(v) is not bool:
                    raise _UnsupportedSource("arithmetic_type_unsupported")
                return -int(v) if isinstance(node.op, ast.USub) else int(v)
            raise _UnsupportedSource("unsupported_unary_in_replay")
        if isinstance(node, ast.BinOp):
            a = evaluate(node.left)
            b = evaluate(node.right)
            op = type(node.op)
            if op not in (ast.Add, ast.Sub, ast.Mult):
                raise _UnsupportedSource("unsupported_arithmetic_in_replay")
            if a is _UNKNOWN or b is _UNKNOWN:
                return _UNKNOWN
            if (type(a) not in (int, bool)) or (type(b) not in (int, bool)):
                raise _UnsupportedSource("arithmetic_type_unsupported")
            if op is ast.Add:
                return a + b
            if op is ast.Sub:
                return a - b
            return a * b
        if isinstance(node, ast.BoolOp):
            if isinstance(node.op, ast.And):
                for value_node in node.values:
                    v = evaluate(value_node)
                    if type(v) is not bool:
                        raise _UnsupportedSource("boolean_condition_unknown")
                    if not v:
                        return False
                return True
            if isinstance(node.op, ast.Or):
                for value_node in node.values:
                    v = evaluate(value_node)
                    if type(v) is not bool:
                        raise _UnsupportedSource("boolean_condition_unknown")
                    if v:
                        return True
                return False
            raise _UnsupportedSource("unsupported_boolean_operator")
        if isinstance(node, ast.Compare):
            left = evaluate(node.left)
            for op_node, comparator in zip(node.ops, node.comparators):
                right = evaluate(comparator)
                if left is _UNKNOWN or right is _UNKNOWN:
                    raise _UnsupportedSource("comparison_operand_unknown")
                if type(left) not in (int, bool) or type(right) not in (int, bool):
                    raise _UnsupportedSource("comparison_type_unsupported")
                if isinstance(op_node, ast.Eq):
                    ok = left == right
                elif isinstance(op_node, ast.NotEq):
                    ok = left != right
                elif isinstance(op_node, ast.Lt):
                    ok = left < right
                elif isinstance(op_node, ast.LtE):
                    ok = left <= right
                elif isinstance(op_node, ast.Gt):
                    ok = left > right
                elif isinstance(op_node, ast.GtE):
                    ok = left >= right
                else:
                    raise _UnsupportedSource("unsupported_comparison_operator")
                if not ok:
                    return False
                left = right
            return True
        if isinstance(node, ast.IfExp):
            cond = evaluate(node.test)
            if type(cond) is not bool:
                raise _UnsupportedSource("ternary_condition_unknown")
            # Only the selected branch is evaluated; the other branch's calls
            # do not occur and must not be counted.
            return evaluate(node.body if cond else node.orelse)
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.keywords:
                raise _UnsupportedSource("indirect_or_keyword_call_in_replay")
            # Python evaluates callable, then arguments left-to-right, then
            # performs the call.  Our call event is recorded after arguments.
            args = [evaluate(a) for a in node.args]
            op = locate_call(node)
            if op.get("kind") != "call":
                raise _UnsupportedSource("call_operation_kind_mismatch")
            target = _op_target(op, functions)
            if target is None:
                raise _UnsupportedSource("unresolved_or_ambiguous_call_target")
            if str(op.get("target_closure") or "closed") not in ("closed", "conditional"):
                raise _UnsupportedSource("call_target_closure_open")
            if str(op.get("strength") or "") not in ("proved", "verified", "conditional"):
                raise _UnsupportedSource("call_strength_not_closed")
            eid = str(op.get("id") or "")
            if not eid:
                raise _UnsupportedSource("call_operation_missing_id")
            events.append(eid)
            return _UNKNOWN
        raise _UnsupportedSource("unsupported_expression_in_replay:" + type(node).__name__)

    def exec_block(stmts: Sequence[ast.stmt]) -> bool:
        for stmt in stmts:
            if isinstance(stmt, ast.Pass):
                continue
            if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) \
                    and isinstance(stmt.value.value, str):
                continue
            if isinstance(stmt, ast.Assign):
                value = evaluate(stmt.value)
                for tgt in stmt.targets:
                    if not isinstance(tgt, ast.Name):
                        raise _UnsupportedSource("non_name_assignment_in_replay")
                    env[tgt.id] = value
                continue
            if isinstance(stmt, ast.AnnAssign):
                if not isinstance(stmt.target, ast.Name) or stmt.value is None:
                    raise _UnsupportedSource("unsupported_annassign_in_replay")
                env[stmt.target.id] = evaluate(stmt.value)
                continue
            if isinstance(stmt, ast.Expr):
                evaluate(stmt.value)
                continue
            if isinstance(stmt, ast.If):
                cond = evaluate(stmt.test)
                if type(cond) is not bool:
                    raise _UnsupportedSource("branch_condition_unknown")
                branch_trace.append({"line": getattr(stmt, "lineno", 0),
                                     "condition": _expr_text_from(stmt.test),
                                     "value": cond})
                chosen = stmt.body if cond else stmt.orelse
                if exec_block(chosen):
                    return True
                continue
            if isinstance(stmt, ast.Return):
                if stmt.value is not None:
                    evaluate(stmt.value)
                return True
            raise _UnsupportedSource("unsupported_statement_in_replay:" + type(stmt).__name__)
        return False

    if not exec_block(fn.body):
        raise _UnsupportedSource("normal_fallthrough_without_return")
    all_ops = {str(o.get("id")) for o in ctx["calls_from"].get(sid, [])}
    if any(e not in all_ops for e in events) or len(set(events)) != len(events):
        raise _UnsupportedSource("event_sequence_invalid_in_replay")
    target_events = []
    for eid in events:
        op = ctx["ops_by_id"].get(eid) or {}
        if _op_target(op, functions) == callee:
            target_events.append(eid)
    conditions = ["L%d:%s=%s" % (tr["line"], tr["condition"], "true" if tr["value"] else "false")
                  for tr in branch_trace]
    return {
        "bindings": {k: bool(bindings[k]) for k in bool_params},
        "branch_trace": branch_trace,
        "conditions": conditions,
        "all_event_ids": list(events),
        "event_ids": target_events,
        "count": len(target_events),
    }


def analyze_call_paths(sid: str, callee: str, ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Enumerate all feasible entry boolean valuations by concrete replay.

    The feasible domain is the finite boolean parameter vector (bounded);
    numeric parameters are symbolic but may not influence supported branch
    conditions.  Paths are keyed by actual entry bindings, so assignments and
    aliases cannot masquerade as independent proof inputs.  Any unsupported
    syntax, unknown condition, ambiguous target, open closure, or path-cap
    overflow yields `supported=False` (no definite call-count claim).
    """
    import itertools
    info = ctx["source_info"].get(sid)
    if info is None:
        return {"supported": False, "reason": "unknown_subject"}
    bool_params = list(info.get("bool_params") or [])
    if len(bool_params) > MAX_CALL_PATH_BOOL_VARS:
        return {"supported": False, "reason": "entry_bool_variable_cap"}
    paths: List[Dict[str, Any]] = []
    try:
        for vals in itertools.product((False, True), repeat=len(bool_params)):
            bindings = dict(zip(bool_params, vals))
            paths.append(replay_call_trace(sid, callee, bindings, ctx))
    except _UnsupportedSource as exc:
        return {"supported": False, "reason": exc.reason}
    if not paths or len(paths) > MAX_CALL_PATH_VARIANTS:
        return {"supported": False, "reason": "no_feasible_paths_or_cap"}
    witness = next((p for p in paths if p["count"] != 1), None)
    all_ops = {str(o.get("id")) for o in ctx["calls_from"].get(sid, [])}
    visited = {e for p in paths for e in p["all_event_ids"]}
    # Any engine call not reachable in any supported concrete path means the
    # source/model coverage is not accounted for; stay undecided rather than
    # declaring a universal count over an incomplete event universe.
    dead_ops = sorted(all_ops - visited)
    return {
        "supported": True, "paths": paths,
        "all_paths_one": all(p["count"] == 1 for p in paths),
        "witness": witness, "unvisited_operations": dead_ops,
        "path_cap": MAX_CALL_PATH_VARIANTS, "condition_model": CALL_PATH_CONDITION_MODEL,
        "operations": sorted(ctx["calls_from"].get(sid, []), key=lambda o: str(o.get("id"))),
    }


CALL_TARGET_KEYS = ("proof_call_targets", "call_count_protections",
                    "previous_call_count_targets")


def _normalize_call_target_specs(snapshot: Dict[str, Any]) -> Dict[str, List[str]]:
    """Union and normalise explicit/protected/legacy caller->target registrations.

    Accepts either a mapping `{subject: [callee,...]}` or a list of
    `{subject_id, callee_id}` records.  All three carriers are additive; older
    and newer goals are both kept.  Ordering is sorted and duplicates removed.
    """
    explicit: Dict[str, Set[str]] = {}
    for key in CALL_TARGET_KEYS:
        raw = snapshot.get(key)
        if isinstance(raw, dict):
            for subj, tgts in raw.items():
                if isinstance(tgts, (list, tuple, set)):
                    explicit.setdefault(str(subj), set()).update(str(t) for t in tgts)
        elif isinstance(raw, list):
            for item in raw:
                if isinstance(item, dict) and item.get("subject_id") and item.get("callee_id"):
                    explicit.setdefault(str(item["subject_id"]), set()).add(str(item["callee_id"]))
                elif isinstance(item, dict):
                    for subj, tgts in item.items():
                        if isinstance(tgts, (list, tuple, set)):
                            explicit.setdefault(str(subj), set()).update(str(t) for t in tgts)
    return {k: sorted(v) for k, v in sorted(explicit.items()) if v}


def _select_count_targets(snapshot: Dict[str, Any], functions: Dict[str, Any], source_info: Dict[str, Any],
                          calls_from: Dict[str, List[Dict[str, Any]]], actual_by_subject: Dict[str, Set[str]],
                          called_targets: Set[str]) -> List[Tuple[str, str]]:
    """Select count goals without a caller×target Cartesian product.

    Rules:
    - always include the caller's actual direct targets plus explicit /
      protected / legacy-registered targets;
    - a caller with no actual calls gets zero-call goals only for explicit
      registrations, or when exactly one target is registered project-wide
      (the C-000 `outer` control and K2 preview->scale zero-call controls);
    - a leaf callee with no actual calls gets no goals unless explicitly
      registered;
    - projects with multiple called targets do NOT synthesize zero-call claims
      for every no-call function, so adding unrelated plain functions cannot
      create N² negative records.
    """
    explicit_norm = _normalize_call_target_specs(snapshot)
    explicit = {k: set(v) for k, v in explicit_norm.items()}
    pairs: List[Tuple[str, str]] = []
    for sid in sorted(source_info):
        if sid not in functions:
            continue
        actual = set(actual_by_subject.get(sid, set()))
        explicit_targets = {t for t in explicit.get(sid, set()) if t in functions and t != sid}
        if actual:
            targets = actual | explicit_targets
        elif explicit_targets:
            targets = explicit_targets
        elif len(called_targets) == 1 and sid not in called_targets:
            targets = {t for t in called_targets if t != sid}
        else:
            targets = set()
        for callee in sorted(targets):
            pairs.append((sid, callee))
    return pairs

MAX_LEGACY_DEP_STATES = 64


def _ops_at_call(owner: str, node: ast.AST, ctx: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Resolve the engine call operation(s) at an AST call source location."""
    key = (owner, getattr(node, "lineno", None), getattr(node, "col_offset", -1) + 1)
    ops = list(ctx.get("ops_by_loc", {}).get(key) or [])
    if len(ops) == 1:
        return ops
    line_ops = [o for o in ctx.get("ops_by_line", {}).get((owner, key[1]), [])
                if isinstance(getattr(node, "func", None), ast.Name)
                and o.get("callee_name") == node.func.id]
    if len(line_ops) > 1:
        line_ops.sort(key=lambda o: abs(int((o.get("span") or {}).get("start_col") or 0) - key[2]))
        if len(line_ops) > 1 and abs(int((line_ops[0].get("span") or {}).get("start_col") or 0) - key[2]) == \
                abs(int((line_ops[1].get("span") or {}).get("start_col") or 0) - key[2]):
            return line_ops  # ambiguous same-column: caller marks incomplete and retains all
    if len(line_ops) == 1:
        if ops and all(str(o.get("id")) != str(line_ops[0].get("id")) for o in ops):
            return line_ops + ops
        return line_ops
    return ops


def analyze_legacy_return_dependencies(sid: str, ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Static influence analysis for pre-existing (unmigrated) normal_return claims.

    Returns the operation IDs whose result values or selection tests can
    influence any normal return value, following local assignments/aliases
    with overwrite semantics.  Standalone expression results that are
    discarded do not flow to returns (though their call events remain).
    This analysis only identifies WHAT CAN INVALIDATE an old claim; it never
    proves a return value or grants eligibility.

    `complete=False` means syntax/control flow could not be accounted for;
    callers must treat the old conclusion as dependency-ambiguous and isolate
    it (never infer independence from an empty/partial set).
    """
    info = (ctx.get("source_info") or {}).get(sid)
    if info is None:
        return {"complete": False, "operations": [], "ambiguous": True,
                "reason": "missing_source_info"}
    fn = info["fn"]
    state = {"complete": True, "reason": None}

    def mark_incomplete(reason: str) -> None:
        if state["complete"]:
            state["reason"] = reason
        state["complete"] = False

    def visit_expr(node: Optional[ast.AST], env: Dict[str, Set[str]]) -> Set[str]:
        if node is None:
            return set()
        if isinstance(node, ast.Constant):
            return set()
        if isinstance(node, ast.Name):
            return set(env.get(node.id, set()))
        if isinstance(node, ast.Call):
            deps: Set[str] = set()
            # Evaluation order: callable (if non-name), args, keywords, then
            # the call result.  Function names themselves are not value deps.
            if not isinstance(node.func, ast.Name):
                deps |= visit_expr(node.func, env)
                mark_incomplete("indirect_or_attribute_call")
            else:
                mark_incomplete("call_func_name_evaluated_as_value") if node.func.id in env else None
            for arg in node.args:
                if isinstance(arg, ast.Starred):
                    deps |= visit_expr(arg.value, env)
                    mark_incomplete("starred_argument")
                else:
                    deps |= visit_expr(arg, env)
            if node.keywords:
                for kw in node.keywords:
                    deps |= visit_expr(kw.value, env)
                mark_incomplete("keyword_call")
            ops = _ops_at_call(sid, node, ctx)
            if len(ops) != 1:
                mark_incomplete("ambiguous_or_missing_call_operation")
            for op in ops:
                eid = str(op.get("id") or "")
                if eid:
                    deps.add(eid)
                target = _op_target(op, ctx["functions"])
                if target is None:
                    mark_incomplete("unresolved_call_target")
            return deps
        if isinstance(node, ast.BoolOp):
            deps: Set[str] = set()
            for val in node.values:
                deps |= visit_expr(val, env)
            return deps
        if isinstance(node, ast.IfExp):
            # The test selects which branch value is returned, so its call
            # results are dependencies of the resulting value.
            deps = set(visit_expr(node.test, env))
            deps |= visit_expr(node.body, env)
            deps |= visit_expr(node.orelse, env)
            return deps
        if isinstance(node, (ast.BinOp, ast.UnaryOp, ast.Compare, ast.Tuple,
                             ast.List, ast.Dict, ast.Set, ast.Subscript,
                             ast.Attribute, ast.JoinedStr, ast.FormattedValue)):
            # Value/selection taint: operations/containers merge the call-result
            # dependencies of their evaluated subexpressions.  Attribute or
            # subscript reads are state-dependent (covered by control/state
            # dependencies from assignments); they are not by themselves a
            # reason to treat the entire return dependency as unknown.
            deps: Set[str] = set()
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.expr):
                    deps |= visit_expr(child, env)
            return deps
        # Generic lambda/generator/comprehension/etc: conservatively inspect
        # children, mark incomplete so old call-influenced claims are isolated.
        deps: Set[str] = set()
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.expr):
                deps |= visit_expr(child, env)
        mark_incomplete("unsupported_expression:" + type(node).__name__)
        return deps

    returns: List[Set[str]] = []

    def walk_block(stmts: Sequence[ast.stmt], states: List[Tuple[Dict[str, Set[str]], Set[str]]]) -> List[Tuple[Dict[str, Set[str]], Set[str]]]:
        current = states
        for stmt in stmts:
            nxt: List[Tuple[Dict[str, Set[str]], Set[str]]] = []
            for env, ctrl in current:
                if isinstance(stmt, ast.Pass):
                    nxt.append((env, ctrl)); continue
                if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) \
                        and isinstance(stmt.value.value, str):
                    nxt.append((env, ctrl)); continue
                if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                    value_node = stmt.value
                    if value_node is None:
                        mark_incomplete("annotation_without_value"); nxt.append((env, ctrl)); continue
                    deps = visit_expr(value_node, env)
                    new_env = dict(env)
                    new_ctrl = set(ctrl)
                    targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                    for tgt in targets:
                        if isinstance(tgt, ast.Name):
                            # New value version: old binding (and its call-result
                            # dependencies) is overwritten on this path.
                            new_env[tgt.id] = set(deps)
                        elif isinstance(tgt, ast.Attribute):
                            # Mutating an object field can change a later
                            # attribute read.  Preserve call-result deps of the
                            # assigned value/target as path-state dependencies
                            # (plain p.n = 0 contributes none).
                            new_ctrl |= set(deps)
                            new_ctrl |= visit_expr(tgt.value, env)
                        elif isinstance(tgt, ast.Subscript):
                            new_ctrl |= set(deps)
                            new_ctrl |= visit_expr(tgt.value, env)
                            new_ctrl |= visit_expr(tgt.slice, env)
                        else:
                            mark_incomplete("non_name_assignment")
                    nxt.append((new_env, new_ctrl)); continue
                if isinstance(stmt, ast.Expr):
                    # Standalone call/expression: events occur, but a discarded
                    # numeric result does not flow into a returned value.
                    visit_expr(stmt.value, env)
                    nxt.append((env, ctrl)); continue
                if isinstance(stmt, ast.Return):
                    deps = visit_expr(stmt.value, env) | set(ctrl)
                    returns.append(set(deps))
                    continue  # this path returns; later statements do not run
                if isinstance(stmt, ast.If):
                    cond = visit_expr(stmt.test, env)
                    branch_states: List[Tuple[Dict[str, Set[str]], Set[str]]] = []
                    if stmt.body:
                        branch_states = walk_block(stmt.body, [(dict(env), ctrl | cond)])
                    else:
                        branch_states = [(dict(env), ctrl | cond)]
                    if stmt.orelse:
                        branch_states += walk_block(stmt.orelse, [(dict(env), ctrl | cond)])
                    else:
                        branch_states.append((dict(env), ctrl | cond))
                    nxt.extend(branch_states)
                    if len(nxt) > MAX_LEGACY_DEP_STATES:
                        mark_incomplete("state_cap_exceeded")
                        nxt = nxt[:MAX_LEGACY_DEP_STATES]
                    continue
                # Loops/try/with/raise/assert/augassign/imports/nested defs are
                # outside this influence analysis.  If the function also has
                # calls, the caller isolates its legacy claim as ambiguous.
                for node in ast.walk(stmt):
                    if isinstance(node, ast.Call):
                        for op in _ops_at_call(sid, node, ctx):
                            if op.get("id"):
                                pass
                mark_incomplete("unsupported_statement:" + type(stmt).__name__)
                nxt.append((env, ctrl))
            current = nxt
        return current

    try:
        remaining = walk_block(fn.body, [({}, set())])
    except Exception as exc:  # analyzer must fail closed, never crash analysis
        return {"complete": False, "operations": [], "ambiguous": True,
                "reason": "analysis_exception:" + type(exc).__name__}
    if not returns:
        # Fallthrough normal return None carries no call-result value; but
        # retain control dependencies conservatively if any unsupported path.
        returns = [set(ctrl) for _env, ctrl in remaining]
    all_deps: Set[str] = set()
    for deps in returns:
        all_deps |= deps
    ops = sorted(str(o.get("id")) for o in (ctx.get("calls_from") or {}).get(sid, [])
                 if o.get("id") and str(o.get("id")) in all_deps)
    # Include any dependency IDs (possibly operations not in calls_from, e.g.
    # mutation cases) only if they are actual known operation IDs.
    for did in sorted(all_deps):
        if did not in ops and did in (ctx.get("ops_by_id") or {}):
            ops.append(did)
    ops = sorted(ops)
    return {"complete": bool(state["complete"]), "operations": ops,
            "ambiguous": not bool(state["complete"]),
            "reason": state["reason"]}


def _expected_legacy_dependency_state(dep: Dict[str, Any], revoked_roots: Set[str],
                                      decisions: Dict[str, str],
                                      roots: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Evaluate an invalidation-only dependency from current revocation/settlement.

    Never returns a positive proof status: active simply means the carried
    legacy claim has not lost its tracked bases.  The dependency itself is not
    a certificate and cannot grant eligibility.
    """
    if dep.get("ambiguous") or dep.get("analysis") != "complete":
        return {"status": "withdrawn", "withdrawn_root_ids": [],
                "withdrawn_assertion_ids": [],
                "withdrawn_reasons": ["dependency_analysis_incomplete"]}
    bad_roots = sorted(str(r) for r in (dep.get("basis_root_ids") or [])
                       if str(r) in revoked_roots or (roots is not None and str(r) not in roots))
    bad_assertions = sorted(str(a) for a in (dep.get("premise_assertions") or [])
                            if decisions.get(str(a)) != "proved")
    reasons: List[str] = []
    for r in bad_roots:
        reasons.append("basis_root_revoked:" + r)
    for a in bad_assertions:
        reasons.append("premise_not_proved:" + a)
    if bad_roots or bad_assertions:
        return {"status": "withdrawn", "withdrawn_root_ids": bad_roots,
                "withdrawn_assertion_ids": bad_assertions, "withdrawn_reasons": reasons}
    return {"status": "active", "withdrawn_root_ids": [],
            "withdrawn_assertion_ids": [], "withdrawn_reasons": []}


def _build_and_settle(snapshot: Dict[str, Any], revoked_roots: Iterable[str] = (),
                      revoked_groups: Iterable[str] = ()) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    functions = {e["id"]: e for e in snapshot.get("entities") or []
                 if isinstance(e, dict) and e.get("kind") == "function" and e.get("id")}
    claims_by_subject: Dict[str, List[Dict[str, Any]]] = {}
    for c in snapshot.get("claims") or []:
        if isinstance(c, dict) and c.get("subject") in functions:
            claims_by_subject.setdefault(c["subject"], []).append(c)
    ops = [o for o in snapshot.get("operations") or [] if isinstance(o, dict)]
    ops_by_id: Dict[str, Dict[str, Any]] = {str(o.get("id")): o for o in ops if o.get("id")}
    calls_from: Dict[str, List[Dict[str, Any]]] = {}
    ops_by_loc: Dict[Tuple[str, int, int], List[Dict[str, Any]]] = {}
    ops_by_line: Dict[Tuple[str, int], List[Dict[str, Any]]] = {}
    called_targets: Set[str] = set()
    actual_by_subject: Dict[str, Set[str]] = {}
    for o in ops:
        if o.get("kind") != "call" or o.get("entity_id") not in functions:
            continue
        # Structural-index placeholders for pure unbound builtins (abs/max/min)
        # are not unresolved user calls; the numeric engine models them.
        if (o.get("syntactic") is True and o.get("call_kind") == "unknown"
                and o.get("callee_name") in ("abs", "max", "min")
                and o.get("callee_entity") is None):
            continue
        owner = str(o["entity_id"])
        calls_from.setdefault(owner, []).append(o)
        target = _op_target(o, functions)
        if target:
            called_targets.add(target)
            actual_by_subject.setdefault(owner, set()).add(target)
        span = o.get("span") if isinstance(o.get("span"), dict) else {}
        line = int(span.get("start_line") or o.get("line") or 0)
        col = int(span.get("start_col") or o.get("col") or 0)
        if line and col:
            ops_by_loc.setdefault((owner, line, col), []).append(o)
        if line:
            ops_by_line.setdefault((owner, line), []).append(o)
    roots: Dict[str, Dict[str, Any]] = {}
    assertions: Dict[str, Dict[str, Any]] = {}
    groups: Dict[str, Dict[str, Any]] = {}
    claim_assertion: Dict[str, str] = {}
    normal_assertion: Dict[str, str] = {}
    factor_assertion: Dict[str, str] = {}
    source_info: Dict[str, Dict[str, Any]] = {}
    fragment_ok: Dict[str, bool] = {}
    files_by_path = {str(f.get("path")): f for f in snapshot.get("files") or [] if isinstance(f, dict)}
    tree_cache: Dict[str, Optional[ast.AST]] = {}
    fn_cache: Dict[Tuple[str, str], Optional[ast.FunctionDef]] = {}
    for sid, ent in sorted(functions.items()):
        path = str(ent.get("path") or "")
        file_rec = files_by_path.get(path)
        if file_rec is None:
            continue
        if ent.get("domain") == "syntax":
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
        exit_root = _exit_root(ent, nr_claim, domain)
        roots[exit_root["id"]] = exit_root
        scope = {"entry": ent.get("name"), "domain": canonical, "coverage": nr_claim.get("coverage"),
                 "guards": [], "assumptions": ["env:math_int" if domain == "int" else "env:u32"]}
        entry_scope = dict(nr_claim.get("scope") or {})
        params_meta = [p for p in (ent.get("params") or []) if isinstance(p, dict) and p.get("name")]
        param_names = _param_names(fn)
        numeric_params = [str(p["name"]) for p in params_meta
                          if str(p.get("kind") or "") == "num" and p.get("name") in param_names]
        if not numeric_params:
            numeric_params = [p for p in param_names if p not in
                              {str(x["name"]) for x in params_meta if x.get("kind") == "bool"}]
        bool_params = [str(p["name"]) for p in params_meta
                       if str(p.get("kind") or "") == "bool" and p["name"] in param_names]
        source_info[sid] = {"source": source, "file": file_rec, "fn": fn, "ret": ret_ast,
                            "domain": domain, "canonical": canonical, "param_names": param_names,
                            "numeric_params": numeric_params, "bool_params": bool_params,
                            "source_root": src_root["id"], "binding_root": bind_root["id"],
                            "exit_root": exit_root["id"], "nr_claim": nr_claim,
                            "scope": scope, "entry_scope": entry_scope,
                            "result": str(ent.get("result") or nr_claim.get("value") or "")}
        frag = _straight_line_fragment(fn)
        fragment_ok[sid] = frag
    ctx = {"snapshot": snapshot, "functions": functions, "source_info": source_info,
           "fragment_ok": fragment_ok, "calls_from": calls_from, "ops_by_id": ops_by_id,
           "ops_by_loc": ops_by_loc, "ops_by_line": ops_by_line}
    # Rebuild candidate return expressions first.  A function whose direct
    # source expression cannot be reconstructed (indirect callbacks, ternary,
    # loops, etc.) is outside this migration fragment: its pre-existing claims
    # and tags are left untouched rather than silently promoted or downgraded.
    raw_inline: Dict[str, Dict[str, Any]] = {}
    for sid in sorted(fragment_ok):
        if not fragment_ok.get(sid):
            continue
        raw_inline[sid] = _inline_function_return(sid, ctx, stack=())
    migrated = [sid for sid in sorted(fragment_ok)
                if fragment_ok.get(sid) and raw_inline[sid].get("supported")]
    for sid in migrated:
        info = source_info[sid]
        nr_claim = info["nr_claim"]
        canonical = info["canonical"]
        provisional = str(nr_claim.get("value") or info.get("result") or "")
        aid = "as:%s:normal_return:%s" % (sid, canonical)
        qkey = _sha_json({"subject": sid, "predicate": "normal_return", "expr": provisional,
                          "domain": canonical, "quantifier": "forall", "scope": info["entry_scope"]})
        assertions[aid] = _assertion(
            aid, sid, {"kind": "normal_return", "expr_id": "expr:%s:normal_return" % _short(provisional)},
            {"value": provisional, "satisfies": False}, info["entry_scope"], qkey, "return", canonical,
            "forall", carried_claim_id=nr_claim["id"])
        normal_assertion[sid] = aid
        claim_assertion[nr_claim["id"]] = aid
    # Rebuild and verify every migrated return expression from source + ops.
    inline_results: Dict[str, Dict[str, Any]] = {}
    for sid in migrated:
        res = raw_inline[sid]
        info = source_info[sid]
        domain = info["domain"]
        canonical = info["canonical"]
        nr_claim = info["nr_claim"]
        claim_value = str(nr_claim.get("value") or info["result"] or "")
        ent_value = str(info.get("result") or "")
        normal_aid = normal_assertion[sid]
        proof_ready = False
        factor = None
        var = None
        if res.get("supported"):
            expr_text = str(res.get("expression_text") or "")
            claim_poly = _poly_equal(expr_text, claim_value, domain)
            entity_poly = _poly_equal(expr_text, ent_value, domain)
            if not (claim_poly and claim_poly.get("status") == "equal"
                    and entity_poly and entity_poly.get("status") == "equal"):
                res = {"supported": False, "reason": "producer_result_mismatch_with_source",
                       "expression_text": expr_text, "occurrences": res.get("occurrences") or []}
            else:
                proof_ready = True
                # Assertion answer follows the verified engine/source expression;
                # projection keeps the carried claim's original display value.
                assertions[normal_aid]["answer"] = {"value": claim_value, "normalized_expression": expr_text,
                                                    "satisfies": True}
                assertions[normal_aid]["predicate"]["expr_id"] = "expr:%s:normal_return" % _short(expr_text)
                assertions[normal_aid]["proposition"]["question_key"] = _sha_json(
                    {"subject": sid, "predicate": "normal_return", "expr": claim_value,
                     "domain": canonical, "quantifier": "forall", "scope": info["entry_scope"]})
                if len(info["numeric_params"]) == 1:
                    var = info["numeric_params"][0]
                    factor = _factor_of(expr_text, var, domain)
                if factor is not None and var is not None:
                    faid = "as:%s:return_scale:%s:%d" % (sid, canonical, factor)
                    slot_index = info["param_names"].index(var)
                    fscope = {"entry": info["fn"].name, "domain": canonical,
                              "input_slot": slot_index, "param": var,
                              "declared_slots": list(info["param_names"]),
                              "coverage": nr_claim.get("coverage"), "guards": [],
                              "assumptions": list(info["scope"]["assumptions"])}
                    fq = _sha_json({"subject": sid, "predicate": "return_scale",
                                    "input_slot": slot_index,
                                    "factor": factor, "domain": canonical, "quantifier": "forall",
                                    "scope": fscope})
                    assertions[faid] = _assertion(
                        faid, sid, {"kind": "return_scale", "input_slot": slot_index, "factor": factor,
                                    "slot_map_id": "map:%s:%s" % (sid, var)},
                        {"factor": factor, "param": var, "input_slot": slot_index},
                        fscope, fq, "return", canonical, "forall")
                    factor_assertion[sid] = faid
        if not proof_ready:
            # Keep a migrated (quarantinable) goal for this fragment with no
            # supporting group.  Its claim/tags must not remain proved downstream.
            assertions[normal_aid]["answer"] = {"value": claim_value, "satisfies": False,
                                                "proof_unavailable": str(res.get("reason") or "unknown")}
        info["proof_ready"] = proof_ready
        info["source_expression"] = str(res.get("expression_text") or "") if res.get("supported") else ""
        info["inline"] = res
        info["factor"] = factor
        info["factor_var"] = var
        inline_results[sid] = res

    # Normal-return proof groups: direct source, or all callee normal_return
    # premises plus every call occurrence/argument map/substitution.
    for sid in migrated:
        info = source_info[sid]
        aid = normal_assertion[sid]
        res = info["inline"]
        if not info.get("proof_ready"):
            continue
        occurrences = list(res.get("occurrences") or [])
        if occurrences:
            missing = [o for o in occurrences
                       if not o.get("callee_entity") or o["callee_entity"] not in normal_assertion]
            if missing:
                info["proof_ready"] = False
                assertions[aid]["answer"] = {"value": str(info["nr_claim"].get("value") or info["result"]),
                                             "satisfies": False, "proof_unavailable": "missing_callee_normal_assertion"}
                continue
            call_roots: List[str] = []
            occ_out: List[Dict[str, Any]] = []
            premise_ids: List[str] = []
            events: List[str] = []
            for occ in occurrences:
                op = ops_by_id.get(str(occ.get("operation_id") or ""))
                if op is None:
                    raise RuntimeError("missing call operation for inlined occurrence")
                croot = _call_root(op, sid)
                roots[croot["id"]] = croot
                call_roots.append(croot["id"])
                callee_sid = occ["callee_entity"]
                can = normal_assertion[callee_sid]
                premise_ids.append(can)
                events.append(str(op.get("id")))
                occ_out.append({
                    "operation_id": op.get("id"), "callee_entity": callee_sid,
                    "callee_normal_assertion": can,
                    "callee_return_expression": occ.get("callee_return_expression"),
                    "arguments": list(occ.get("arguments") or []),
                    "parameter_map": dict(occ.get("parameter_map") or {}),
                    "substituted_expression": occ.get("substituted_expression"),
                })
            expr_text = str(res.get("expression_text") or "")
            cert = _seal_certificate({
                "type": "poly-substitution-1", "subject": sid, "domain": info["canonical"],
                "physical_domain": info["domain"], "inlined_expression": expr_text,
                "caller_result": info["result"], "occurrences": occ_out,
                "poly_certificate": _poly_equal(expr_text, info["result"], info["domain"]),
            })
            gid = "g:%s:normal_return:compose" % sid
            root_ids = [info["source_root"], info["binding_root"], info["exit_root"]] + call_roots
            _add_group(groups, assertions, roots, gid, "return.compose_call", aid, "+",
                       "scope:" + sid + ":normal", root_ids, premise_ids, cert, events,
                       ["set:rule:return.compose_call:v3"] +
                       ["set:%s:definition_hash" % sid] +
                       ["set:call:%s" % e for e in events])
            groups[gid]["premises"] = [
                {"role": "callee_return", "assertion": o["callee_normal_assertion"],
                 "operation_id": o["operation_id"], "arguments": o["arguments"],
                 "parameter_map": o["parameter_map"],
                 "substitution": o["substituted_expression"]} for o in occ_out]
        else:
            expr_text = str(res.get("expression_text") or "")
            cert = _seal_certificate({
                "type": "poly-cert-1", "subject": sid, "domain": info["canonical"],
                "physical_domain": info["domain"], "expression": expr_text,
                "target_expression": info["result"],
                "poly_certificate": _poly_equal(expr_text, info["result"], info["domain"]),
            })
            gid = "g:%s:normal_return:direct" % sid
            _add_group(groups, assertions, roots, gid, "return.direct_poly", aid, "+",
                       "scope:" + sid + ":normal",
                       [info["source_root"], info["binding_root"], info["exit_root"]], [], cert, [],
                       ["set:rule:return.direct_poly:v3", "set:%s:definition_hash" % sid])

    # Factor scale proof is derived from the SAME subject's already-proved
    # normal_return premise.  It never feeds back into that normal_return group.
    for sid in migrated:
        if sid not in factor_assertion:
            continue
        info = source_info[sid]
        if not info.get("proof_ready"):
            continue
        aid = factor_assertion[sid]
        factor = int(info["factor"])
        var = info["factor_var"]
        normal_aid = normal_assertion[sid]
        expr_text = str(info["source_expression"] or "")
        target_expr = "%d * %s" % (factor, var)
        poly = _poly_equal(expr_text, target_expr, info["domain"])
        if not (poly and poly.get("status") == "equal"):
            continue
        cert = _seal_certificate({
            "type": "poly-cert-1", "subject": sid, "domain": info["canonical"],
            "physical_domain": info["domain"], "expression": expr_text,
            "target_expression": target_expr, "premise_normal_assertion": normal_aid,
            "input_slot": assertions[aid]["predicate"]["input_slot"],
            "param_name": var, "slot_map_id": assertions[aid]["predicate"]["slot_map_id"],
            "poly_certificate": poly,
        })
        has_occ = bool((info["inline"].get("occurrences") or []))
        gid = "g:%s:return_scale:%d:%s" % (sid, factor, "compose" if has_occ else "direct")
        _add_group(groups, assertions, roots, gid, "return.direct_poly", aid, "+",
                   "scope:" + sid + ":normal",
                   [info["source_root"], info["binding_root"], info["exit_root"]], [normal_aid], cert, [],
                   ["set:rule:return.direct_poly:v3", "set:%s:definition_hash" % sid,
                    "set:%s:normal_return" % sid])
        groups[gid]["premises"] = [{"role": "return_value", "assertion": normal_aid,
                                    "substitution": expr_text}]

    # Path-sensitive call-count assertions: actual targets, explicit legacy /
    # protection targets, plus zero-call controls for registered targets when
    # a caller has no actual call (K2 preview->scale and 27-row straight controls).
    count_pairs = _select_count_targets(snapshot, functions, source_info, calls_from,
                                        actual_by_subject, called_targets)
    for sid, callee in count_pairs:
        info = source_info.get(sid)
        if info is None:
            continue
        analysis = analyze_call_paths(sid, callee, ctx)
        if not analysis.get("supported"):
            continue
        nr_claim = info["nr_claim"]
        aid = "as:%s:call_count:%s:1" % (sid, callee)
        if aid in assertions:
            continue
        paths = analysis["paths"]
        all_one = bool(analysis["all_paths_one"])
        target_events: List[str] = []
        for p in paths:
            for e in p["event_ids"]:
                if e not in target_events:
                    target_events.append(e)
        event_set = sorted({e for p in paths for e in p["all_event_ids"]})
        all_ops = sorted({str(o.get("id")) for o in calls_from.get(sid, [])})
        cscope = {"entry": info["fn"].name, "target": callee,
                  "observation": "calls", "quantifier": "per_normal_execution",
                  "coverage": nr_claim.get("coverage"), "guards": [],
                  "condition_model": CALL_PATH_CONDITION_MODEL,
                  "bool_variables": list(info.get("bool_params") or []),
                  "path_cap": MAX_CALL_PATH_VARIANTS}
        cq = _sha_json({"subject": sid, "target": callee, "predicate": "call_count",
                        "count": 1, "domain": "events", "scope": cscope})
        assertions[aid] = _assertion(
            aid, sid, {"kind": "call_count", "callee_id": callee, "count": 1},
            {"count": 1, "satisfies": all_one,
             "observed_counts": sorted({p["count"] for p in paths})}, cscope, cq, "calls", "events",
            "per_normal_execution")
        scan_sig = {"subject": sid, "callee": callee, "paths": [copy.deepcopy(p) for p in paths],
                    "all_operation_ids": all_ops}
        srid = "root:%s:call_scan:%s:%s" % (sid, callee, _short(scan_sig))
        roots[srid] = {"id": srid, "kind": "call_event_scan", "subject_id": sid,
                       "target_id": callee, "operation_ids": all_ops,
                       "event_ids": sorted(event_set), "target_event_ids": target_events,
                       "paths": [copy.deepcopy(p) for p in paths],
                       "observed_counts": sorted({p["count"] for p in paths}),
                       "target_closure": "source_replayed",
                       "bool_variables": list(info.get("bool_params") or []),
                       "path_cap": MAX_CALL_PATH_VARIANTS,
                       "producer": {"kind": "entry_binding_trace_scan", "rule": "call.trace_scan_v3"},
                       "lifecycle": "active",
                       "trust_boundary": "source/operation concrete replay over bounded entry boolean valuations; unsupported control flow yields no count claim"}
        witness = None
        if not all_one:
            w = analysis.get("witness")
            if w is None:
                continue
            witness = {"expected": 1, "observed": w["count"],
                       "bindings": copy.deepcopy(w["bindings"]),
                       "branch_trace": copy.deepcopy(w["branch_trace"]),
                       "conditions": list(w["conditions"]),
                       "event_ids": list(w["event_ids"]), "count": w["count"]}
        cert = _seal_certificate({
            "type": "event-count-paths-2", "subject": sid, "callee": callee,
            "expected": 1, "paths": [copy.deepcopy(p) for p in paths], "witness": witness,
            "all_paths_one": all_one, "all_operation_ids": all_ops,
            "condition_model": CALL_PATH_CONDITION_MODEL,
            "bool_variables": list(info.get("bool_params") or []),
            "path_cap": MAX_CALL_PATH_VARIANTS,
            "unvisited_operations": list(analysis.get("unvisited_operations") or []),
        })
        gid = "g:%s:call_count:%s:%s" % (sid, callee, "positive" if all_one else "counter")
        _add_group(groups, assertions, roots, gid, "call.count_exact", aid,
                   "+" if all_one else "-", "scope:%s:calls:%s" % (sid, callee),
                   [info["source_root"], info["exit_root"], srid], [], cert, target_events,
                   ["set:rule:call.count_exact:v3", "set:%s:calls:%s:events" % (sid, callee)])

    # Legacy (unmigrated) normal-return claims may still be carried by the
    # snapshot.  Track WHICH call results can influence their returned value or
    # return-selection tests.  These records are invalidation-only: they can
    # withdraw a carried claim when its basis is revoked but never prove it.
    legacy_dependencies: Dict[str, Dict[str, Any]] = {}
    legacy_claim_dependencies: Dict[str, str] = {}
    drafts: Dict[str, Dict[str, Any]] = {}
    for sid in sorted(source_info):
        if sid in normal_assertion:
            continue  # migrated numeric assertions have explicit certificate chains
        if not calls_from.get(sid):
            continue  # no calls -> no call-result invalidation dependency to track
        info = source_info[sid]
        ana = analyze_legacy_return_dependencies(sid, ctx)
        complete = bool(ana.get("complete")) and not bool(ana.get("ambiguous"))
        observed_ops = sorted(str(o.get("id")) for o in calls_from.get(sid, []) if o.get("id"))
        ops = set(ana.get("operations") or []) if complete else set(observed_ops)
        direct: Set[str] = set()
        ambiguous = not complete
        for oid in sorted(ops):
            op = ops_by_id.get(oid)
            target = _op_target(op, functions) if isinstance(op, dict) else None
            if target:
                direct.add(target)
            else:
                ambiguous = True
        drafts[sid] = {"info": info, "claim": info["nr_claim"], "analysis": ana,
                       "complete": complete, "operations": sorted(ops),
                       "observed_operations": observed_ops, "direct": direct,
                       "ambiguous": ambiguous}

    memo_basis: Dict[str, Tuple[Set[str], Set[str], bool]] = {}

    def resolve_basis(cur: str, stack: Set[str]) -> Tuple[Set[str], Set[str], bool]:
        if cur in memo_basis:
            return memo_basis[cur]
        info_c = source_info.get(cur)
        if info_c is None:
            # Known callee without a source-anchored proved normal-return
            # claim (e.g. compiled/external legacy function): its numeric
            # basis cannot be mapped to proof roots here.  Keep it opaque and
            # do not invent an invalidation root or promote any conclusion; a
            # later premise assertion (if one exists) still guards the caller.
            return set(), set(), False
        basis = {info_c["source_root"], info_c["binding_root"], info_c["exit_root"]}
        premises: Set[str] = set()
        ambiguous = False
        draft_c = drafts.get(cur)
        if cur in normal_assertion:
            premises.add(normal_assertion[cur])
            # Its source/binding/exit roots are included above; deeper premise
            # satisfaction is reflected by the normal assertion's decision.
            memo_basis[cur] = (basis, premises, False)
            return memo_basis[cur]
        if draft_c is None:
            # Unmigrated callee with no calls: its value is call-independent;
            # its own definition/binding/closure roots still guard the basis.
            memo_basis[cur] = (basis, premises, False)
            return memo_basis[cur]
        ambiguous = bool(draft_c["ambiguous"])
        for callee in sorted(draft_c["direct"]):
            if callee == cur or callee in stack:
                ambiguous = True
                continue
            cr, cp, ca = resolve_basis(callee, stack | {cur})
            basis |= cr
            premises |= cp
            ambiguous = ambiguous or ca
            if callee in normal_assertion:
                premises.add(normal_assertion[callee])
        memo_basis[cur] = (basis, premises, ambiguous)
        return memo_basis[cur]

    for sid in sorted(drafts):
        draft = drafts[sid]
        basis, premises, ambiguous = resolve_basis(sid, set())
        if draft["ambiguous"]:
            ambiguous = True
        dep_id = "legdep:%s:normal_return" % sid
        analysis = draft["analysis"]
        ops = draft["operations"]
        if ambiguous:
            reason = "dependency_analysis_incomplete:" + str(analysis.get("reason") or "unresolved_basis")
        elif ops:
            reason = "return_value_or_selection_depends_on_call_results"
        else:
            reason = "call_results_discarded_or_unused_in_return"
        rec = {
            "schema": "legacy-return-dependency-1", "id": dep_id,
            "subject_id": sid, "claim_id": str(draft["claim"].get("id") or ""),
            "kind": "normal_return", "rule": "invalidation-only", "grants_proof": False,
            "analysis": "incomplete" if ambiguous else "complete",
            "ambiguous": bool(ambiguous),
            "operations": sorted(ops), "observed_call_operations": list(draft["observed_operations"]),
            "callees": sorted(draft["direct"]), "premise_assertions": sorted(premises),
            "basis_root_ids": sorted(basis),
            "reason": reason, "note": ("Tracked call-result/selection influence for an existing "
                                       "carried return claim. Withdrawal is invalidation only; "
                                       "this record never grants a proof or new eligibility."),
            "status": "active", "withdrawn_root_ids": [], "withdrawn_assertion_ids": [],
            "withdrawn_reasons": [],
        }
        legacy_dependencies[dep_id] = rec
        legacy_claim_dependencies[rec["claim_id"]] = dep_id

    # Settlement kernel: all roots available except explicit revocations.
    all_root_ids = sorted(roots)
    revoked_r = set(revoked_roots)
    revoked_g = set(revoked_groups)
    available_roots = [r for r in all_root_ids if r not in revoked_r]
    candidates = _kernel_groups(groups, revoked_g)
    from .proof_dependency import settle_dependency_graph
    settled = settle_dependency_graph(sorted(assertions), available_roots, candidates)
    decisions = dict(settled.decisions)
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
    for dep_id, rec in legacy_dependencies.items():
        st = _expected_legacy_dependency_state(rec, revoked_r, decisions, roots)
        rec.update(st)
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
            question_possible.setdefault(qk, []).extend(sorted(a["group_ids"]))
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
    subject_legacy: Dict[str, List[str]] = {}
    root_legacy: Dict[str, List[str]] = {}
    assertion_legacy: Dict[str, List[str]] = {}
    claim_legacy: Dict[str, List[str]] = {}
    for dep_id, rec in sorted(legacy_dependencies.items()):
        subject_legacy.setdefault(rec["subject_id"], []).append(dep_id)
        for rid in rec.get("basis_root_ids") or []:
            root_legacy.setdefault(rid, []).append(dep_id)
        for aid in rec.get("premise_assertions") or []:
            assertion_legacy.setdefault(aid, []).append(dep_id)
        if rec.get("claim_id"):
            claim_legacy.setdefault(rec["claim_id"], []).append(dep_id)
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
        "subject_to_legacy_dependencies": {k: sorted(set(v)) for k, v in sorted(subject_legacy.items())},
        "root_to_dependent_legacy_dependencies": {k: sorted(set(v)) for k, v in sorted(root_legacy.items())},
        "assertion_to_dependent_legacy_dependencies": {k: sorted(set(v)) for k, v in sorted(assertion_legacy.items())},
        "claim_to_legacy_dependencies": {k: sorted(set(v)) for k, v in sorted(claim_legacy.items())},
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
            "unknown_revoked_roots": sorted(r for r in revoked_r if r not in roots),
            "unknown_revoked_groups": sorted(g for g in revoked_g if g not in groups),
        },
        "revoked_roots": sorted(revoked_r), "revoked_groups": sorted(revoked_g),
        "projection_base": {"claims": {}, "entity_tags": {},
                            "structure": copy.deepcopy(snapshot.get("structure")),
                            "equif_relations": [copy.deepcopy(r) for r in (snapshot.get("relations") or [])
                                                if isinstance(r, dict) and r.get("type") == "EQUIV_FOR"],
                            "call_target_specs": _normalize_call_target_specs(snapshot)},
        "claim_assertion": claim_assertion,
        "normal_assertions": normal_assertion, "factor_assertions": factor_assertion,
        "legacy_dependencies": legacy_dependencies,
        "legacy_claim_dependencies": legacy_claim_dependencies,
    }
    graph["_meta"] = {"root_count": len(roots), "group_count": len(groups), "assertion_count": len(assertions)}
    graph["digest"] = proof_graph_digest(graph)
    meta = {"claim_assertion": claim_assertion, "normal_assertion": normal_assertion,
            "factor_assertion": factor_assertion,
            "legacy_claim_ids": set(legacy_claim_dependencies.keys()),
            "legacy_subjects": {rec["subject_id"] for rec in legacy_dependencies.values()},
            "legacy_dependencies": legacy_dependencies}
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
                                           "set_rule_to_dependents", "question_to_assertions",
                                           "subject_to_legacy_dependencies",
                                           "root_to_dependent_legacy_dependencies",
                                           "assertion_to_dependent_legacy_dependencies",
                                           "claim_to_legacy_dependencies")}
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
    for did, dep in sorted((graph.get("legacy_dependencies") or {}).items()):
        if not isinstance(dep, dict):
            errors.append("legacy_dependency_malformed:%s" % did); continue
        if str(dep.get("id") or "") != str(did):
            errors.append("legacy_dependency_id_mismatch:%s" % did)
        sid = str(dep.get("subject_id") or "")
        if not sid:
            errors.append("legacy_dependency_subject_missing:%s" % did); continue
        exp["subject_to_legacy_dependencies"].setdefault(sid, []).append(str(did))
        for rid in dep.get("basis_root_ids") or []:
            exp["root_to_dependent_legacy_dependencies"].setdefault(str(rid), []).append(str(did))
            if str(rid) not in (graph.get("roots") or {}):
                errors.append("legacy_dependency_dangling_root:%s:%s" % (did, rid))
        for aid in dep.get("premise_assertions") or []:
            exp["assertion_to_dependent_legacy_dependencies"].setdefault(str(aid), []).append(str(did))
            if str(aid) not in assertions:
                errors.append("legacy_dependency_dangling_premise:%s:%s" % (did, aid))
        cid = str(dep.get("claim_id") or "")
        if cid:
            exp["claim_to_legacy_dependencies"].setdefault(cid, []).append(str(did))
    if graph.get("legacy_claim_dependencies") != {
            k: sorted(set(v))[0] for k, v in sorted(exp["claim_to_legacy_dependencies"].items())}:
        errors.append("legacy_claim_dependency_mismatch")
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
    legacy_deps = graph.get("legacy_dependencies") or {}
    legacy_claim_deps = graph.get("legacy_claim_dependencies") or {}
    legacy_by_subject = {str(d.get("subject_id")): d for d in legacy_deps.values()
                         if isinstance(d, dict) and d.get("subject_id")}
    withdrawn_legacy_subjects = {str(d.get("subject_id")) for d in legacy_deps.values()
                                 if isinstance(d, dict) and d.get("status") != "active"}
    out = dict(snapshot)
    base_claims = base.get("claims") or {}
    if isinstance(snapshot.get("claims"), list):
        claims = []
        for raw in snapshot.get("claims") or []:
            cid = str(raw.get("id"))
            aid = claim_assertion.get(cid)
            # Re-project from the original claim, never from the previous
            # decision's quarantine markers or accumulated unknowns.
            dep_id = legacy_claim_deps.get(cid) if not aid else None
            if dep_id is not None:
                dep = legacy_deps.get(dep_id) or {}
                orig = base_claims.get(cid, raw)
                c = copy.deepcopy(orig)
                if dep.get("status") != "active":
                    # The carried legacy conclusion loses determinate status
                    # because an actual call-result/selection basis was revoked
                    # (or dependency analysis was incomplete).  This is NOT a
                    # counterexample and NOT a new proof; restore comes solely
                    # from the immutable original claim when bases are active.
                    c["legacy_original_strength"] = orig.get("strength")
                    if "proof_decision" in orig:
                        c.setdefault("legacy_original_proof_decision", orig.get("proof_decision"))
                    c["strength"] = "unknown"
                    c["lifecycle"] = "quarantined"
                    c["proof_eligible"] = False
                    c["coverage"] = "unproved"
                    c["proof_decision"] = "unknown"
                    c["proof_gap"] = "dependency_withdrawn"
                    c["proof_dependency_id"] = str(dep_id)
                    c["proof_dependency_withdrawn_roots"] = list(dep.get("withdrawn_root_ids") or [])
                    c["proof_dependency_withdrawn_assertions"] = list(dep.get("withdrawn_assertion_ids") or [])
                    c["proof_dependency_reasons"] = list(dep.get("withdrawn_reasons") or [])
                    gaps = list(orig.get("unknowns") or [])
                    for gap in ["proof_gap"] + ["dependency_withdrawn:" + str(x)
                                                for x in (dep.get("withdrawn_reasons") or [])]:
                        if gap not in gaps:
                            gaps.append(gap)
                    c["unknowns"] = gaps
                claims.append(c)
                continue
            orig = base_claims.get(cid, raw) if aid else raw
            c = copy.deepcopy(orig)
            if aid:
                dec = decisions.get(aid, "unknown")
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
        legacy_entity_fields = base.get("legacy_entity_fields") or {}
        for raw in snapshot.get("entities") or []:
            e = copy.deepcopy(raw)
            if e.get("kind") == "function" and e.get("id") in base_tags:
                orig_tags = list(base_tags[e["id"]])
                n_aid = normal_assert.get(e["id"])
                f_aid = factor_assert.get(e["id"])
                legacy_dep = legacy_by_subject.get(str(e.get("id")))
                if legacy_dep is not None:
                    # Restore original legacy fields first (no stale quarantine
                    # markers from a previous settlement), then withdraw tags
                    # only if this dependency is currently inactive.
                    orig_fields = legacy_entity_fields.get(str(e.get("id"))) or {}
                    for key in LEGACY_DEP_ENTITY_KEYS:
                        if key in orig_fields:
                            e[key] = copy.deepcopy(orig_fields[key])
                        else:
                            e.pop(key, None)
                    if legacy_dep.get("status") != "active":
                        e["behavior_tags"] = [t for t in orig_tags if t not in LEGACY_RETURN_TAGS]
                        e["proof_eligible"] = False
                        e["proof_gap"] = "dependency_withdrawn"
                        e["proof_dependency_id"] = str(legacy_dep.get("id") or "")
                        e["proof_dependency_withdrawn_roots"] = list(
                            legacy_dep.get("withdrawn_root_ids") or [])
                        e["proof_dependency_reasons"] = list(legacy_dep.get("withdrawn_reasons") or [])
                else:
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
                if sid and str(sid) in withdrawn_legacy_subjects:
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
                    if sid and str(sid) in withdrawn_legacy_subjects:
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
                   revoked_groups: Iterable[str] = (), _owned: bool = False) -> Dict[str, Any]:
    """A fresh unpublished pipeline snapshot needs no defensive deepcopy."""
    out = snapshot if _owned else copy.deepcopy(snapshot)
    # Preserve original base before any projection (called before preprocess).
    graph, meta = _build_and_settle(out, revoked_roots=revoked_roots, revoked_groups=revoked_groups)
    base = graph.setdefault("projection_base", {})
    base["claims"] = copy.deepcopy(meta["claim_assertion"]) if False else base.get("claims", {})
    # original claims for migrated normal_return ids
    base_claims = {}
    project_claim_ids = set(meta["claim_assertion"].keys()) | set(meta.get("legacy_claim_ids") or set())
    for c in out.get("claims") or []:
        if isinstance(c, dict) and str(c.get("id")) in project_claim_ids:
            base_claims[str(c["id"])] = copy.deepcopy(c)
    base["claims"] = base_claims
    # entity tags snapshot for migrated function subjects and legacy dependency
    # claims whose proof-dependent tags may need withdrawal/restoration.
    migrated = set(meta["normal_assertion"]) | set(meta["factor_assertion"]) \
        | set(meta.get("legacy_subjects") or set())
    base["entity_tags"] = {e["id"]: list(e.get("behavior_tags") or []) for e in out.get("entities") or []
                           if isinstance(e, dict) and e.get("id") in migrated}
    base["legacy_entity_fields"] = {
        str(e["id"]): {k: copy.deepcopy(e[k]) for k in LEGACY_DEP_ENTITY_KEYS if k in e}
        for e in out.get("entities") or []
        if isinstance(e, dict) and str(e.get("id")) in set(meta.get("legacy_subjects") or set())}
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
        "legacy_dependencies": len(graph.get("legacy_dependencies") or {}),
        "withdrawn_legacy_dependencies": sorted(
            did for did, dep in (graph.get("legacy_dependencies") or {}).items()
            if isinstance(dep, dict) and dep.get("status") != "active"),
        "consumers": "claims/tags/families/relations projected after settlement",
    }
    binding = out.get("proof_binding") if isinstance(out.get("proof_binding"), dict) else {}
    if binding:
        binding.update({
            "schema": BINDING_SCHEMA, "analysis_version": ANALYSIS_VERSION,
            "rules_version": RULES_VERSION, "snapshot_id": out.get("id"),
            "input_digest": out.get("source_hash") or "",
            "proof_graph_digest": graph["digest"],
            "material_digest": proof_material_digest(out),
        })
        out["proof_binding"] = binding
    return out


def _validate_extra_group(graph: Dict[str, Any], snapshot: Dict[str, Any],
                          raw: Any, *, allow_revoked_roots: bool = False) -> Dict[str, Any]:
    """Validate one externally appended support/refutation group.

    The same registered rule/version, target predicate, subject-owned roots,
    premises and certificate content are checked BEFORE the group enters the
    settlement kernel.  A `type` string, registered ID or matching digest alone
    is never enough: expression/event certificates are independently replayed.
    """
    if not isinstance(raw, dict):
        raise ValueError("extra group must be an object")
    gid = str(raw.get("id") or "").strip()
    if not gid:
        raise ValueError("extra group needs id")
    assertions = graph.get("assertions") or {}
    groups = graph.get("groups") or {}
    roots = graph.get("roots") or {}
    if gid in groups or gid in assertions or gid in roots:
        raise ValueError("extra group id collides with an existing record: " + gid)
    target = str(raw.get("target") or "")
    if target not in assertions:
        raise ValueError("extra group target is not a registered assertion: " + target)
    assertion = assertions[target]
    direction = raw.get("direction")
    if direction not in ("+", "-"):
        raise ValueError("extra group direction must be exactly + or -")
    scope_id = str(raw.get("scope_id") or "").strip()
    if not scope_id:
        raise ValueError("extra group needs explicit scope_id")
    rule_obj = raw.get("rule") if isinstance(raw.get("rule"), dict) else {}
    rid = str(rule_obj.get("id") or raw.get("rule_id") or "")
    graph_rules = graph.get("rules") if isinstance(graph.get("rules"), dict) else RULE_REGISTRY
    if rid not in RULE_REGISTRY or rid not in graph_rules:
        raise ValueError("extra group uses unregistered rule: " + rid)
    expected_version = int((graph_rules.get(rid) or RULE_REGISTRY[rid]).get("version") or 0)
    supplied_version = rule_obj.get("version", raw.get("rule_version"))
    if supplied_version is not None and (type(supplied_version) is not int or supplied_version != expected_version):
        raise ValueError("extra group rule version mismatch")
    root_ids_raw = raw.get("root_ids")
    if not isinstance(root_ids_raw, list) or not root_ids_raw:
        raise ValueError("extra group needs registered roots")
    root_ids = [str(x) for x in root_ids_raw]
    if len(set(root_ids)) != len(root_ids):
        raise ValueError("extra group has duplicate root")
    revoked_roots = set(graph.get("revoked_roots") or (graph.get("settlement") or {}).get("revoked_roots") or [])
    subject_id = str(assertion.get("subject_id") or "")
    chosen_roots = []
    for rid0 in root_ids:
        root = roots.get(rid0)
        if not isinstance(root, dict):
            raise ValueError("extra group references unknown root: " + rid0)
        if root.get("lifecycle", "active") != "active" or (rid0 in revoked_roots and not allow_revoked_roots):
            raise ValueError("extra group uses inactive/revoked root: " + rid0)
        if str(root.get("subject_id") or "") != subject_id:
            raise ValueError("cross-subject root for extra group: " + rid0)
        chosen_roots.append(root)
    kinds = [str(r.get("kind") or "") for r in chosen_roots]
    predicate = assertion.get("predicate") or {}
    pred_kind = str(predicate.get("kind") or "")
    if rid == "return.direct_poly":
        if pred_kind not in ("normal_return", "return_scale"):
            raise ValueError("return.direct_poly cannot prove predicate " + pred_kind)
        required = {"source_anchor", "binding_contract", "closure_record"}
        allowed = set(required)
        if direction != "+":
            raise ValueError("return.direct_poly only registers positive support; refutation needs a witnessed rule")
    elif rid == "return.compose_call":
        if pred_kind not in ("normal_return", "return_scale"):
            raise ValueError("return.compose_call cannot prove predicate " + pred_kind)
        required = {"source_anchor", "binding_contract", "closure_record", "call_binding"}
        allowed = set(required)
        if direction != "+":
            raise ValueError("return.compose_call only registers positive support")
    elif rid == "call.count_exact":
        if pred_kind != "call_count":
            raise ValueError("call.count_exact cannot prove predicate " + pred_kind)
        required = {"source_anchor", "closure_record", "call_event_scan"}
        allowed = set(required)
        if direction not in ("+", "-"):
            raise ValueError("invalid call count direction")
    else:
        raise ValueError("rule has no production validator: " + rid)
    if any(k not in allowed for k in kinds):
        raise ValueError("unexpected root role for extra group: " + ",".join(kinds))
    if any(k not in kinds for k in required):
        raise ValueError("missing required root role for extra group: " + ",".join(sorted(required - set(kinds))))
    premise_raw = raw.get("premise_ids") or []
    if not isinstance(premise_raw, list):
        raise ValueError("extra group premise_ids must be a list")
    premise_ids = [str(x) for x in premise_raw]
    if any(p not in assertions for p in premise_ids):
        raise ValueError("extra group has unresolved premise")
    cert = raw.get("certificate")
    if not isinstance(cert, dict):
        raise ValueError("extra group needs a typed certificate")
    expected_cert_type = str((RULE_REGISTRY[rid]).get("certificate") or "")
    if cert.get("type") != expected_cert_type:
        raise ValueError("extra group certificate type mismatch: %s != %s" % (cert.get("type"), expected_cert_type))
    domain = "int" if str(assertion.get("domain") or "") == "math_int" else "u32"
    # Check every duplicated premise requirement still exists; group premises
    # may repeat a shared callee assertion for distinct call positions.
    if rid in ("return.direct_poly", "return.compose_call"):
        if pred_kind == "normal_return":
            if rid == "return.direct_poly" and premise_ids:
                raise ValueError("direct normal_return proof must not take premises")
            if rid == "return.compose_call" and not premise_ids:
                raise ValueError("composed proof needs callee normal_return premises")
            expr = cert.get("expression") if rid == "return.direct_poly" else cert.get("inlined_expression")
            if not isinstance(expr, str) or not expr.strip():
                raise ValueError("certificate missing source expression")
            answer = str((assertion.get("answer") or {}).get("value") or "")
            result_text = str(cert.get("target_expression") if rid == "return.direct_poly" else cert.get("caller_result") or "")
            if not answer or not result_text:
                raise ValueError("certificate missing target expression")
            eq = _poly_equal(expr, answer, domain)
            eq2 = _poly_equal(expr, result_text, domain)
            pc = cert.get("poly_certificate")
            if not (isinstance(eq, dict) and eq.get("status") == "equal"
                    and isinstance(eq2, dict) and eq2.get("status") == "equal"
                    and isinstance(pc, dict) and pc.get("status") == "equal"):
                raise ValueError("certificate expression does not replay to the proposition")
            if rid == "return.direct_poly":
                if cert.get("subject") is not None and str(cert.get("subject")) != subject_id:
                    raise ValueError("certificate subject mismatch")
            else:
                occurrences = cert.get("occurrences")
                ops = {str(o.get("id")): o for o in (snapshot.get("operations") or []) if isinstance(o, dict)}
                if not isinstance(occurrences, list) or not occurrences:
                    raise ValueError("composed certificate needs call occurrences")
                if len(premise_ids) != len(occurrences):
                    raise ValueError("composed certificate premise/occurrence count mismatch")
                for occ, pid in zip(occurrences, premise_ids):
                    if not isinstance(occ, dict):
                        raise ValueError("malformed call occurrence")
                    op = ops.get(str(occ.get("operation_id") or ""))
                    if op is None or str(op.get("entity_id") or "") != subject_id:
                        raise ValueError("call occurrence operation not owned by subject")
                    if str(op.get("target_closure") or "closed") != "closed":
                        raise ValueError("call occurrence target closure not closed")
                    callee = occ.get("callee_entity")
                    if pid not in normal_assertion_ids_for(assertions, callee):
                        raise ValueError("callee premise does not match call occurrence")
                    if not isinstance(occ.get("substituted_expression"), str) or not occ.get("substituted_expression"):
                        raise ValueError("call occurrence missing substituted expression")
                    if not isinstance(occ.get("argument_expressions"), list) and not isinstance(occ.get("arguments"), list):
                        raise ValueError("call occurrence missing argument mapping")
                    if not isinstance(occ.get("parameter_map"), dict):
                        raise ValueError("call occurrence missing parameter map")
                    if isinstance(cert.get("subject"), str) and cert.get("subject") != subject_id:
                        raise ValueError("certificate subject mismatch")
        else:  # return_scale
            factor = predicate.get("factor")
            param = str(predicate.get("param") or (assertion.get("answer") or {}).get("param") or "")
            if type(factor) is not int or not param:
                raise ValueError("scale assertion lacks factor/parameter identity")
            expr = cert.get("expression") if rid == "return.direct_poly" else cert.get("inlined_expression")
            target_expr = str(cert.get("target_expression") or "")
            if not isinstance(expr, str) or not expr.strip() or not target_expr:
                raise ValueError("scale certificate missing expression or target")
            expected_target = "%d * %s" % (factor, param)
            eq = _poly_equal(expr, target_expr, domain)
            eq2 = _poly_equal(target_expr, expected_target, domain)
            pc = cert.get("poly_certificate")
            if not (isinstance(eq, dict) and eq.get("status") == "equal"
                    and isinstance(eq2, dict) and eq2.get("status") == "equal"
                    and isinstance(pc, dict) and pc.get("status") == "equal"):
                raise ValueError("scale certificate does not replay to the requested factor")
            ent0 = next((e for e in snapshot.get("entities") or []
                         if isinstance(e, dict) and e.get("id") == subject_id), None)
            decl_names = [str(p.get("name")) for p in ((ent0 or {}).get("params") or [])
                          if isinstance(p, dict) and p.get("name")]
            expected_slot = decl_names.index(param) if param in decl_names else -1
            if predicate.get("input_slot") != expected_slot:
                raise ValueError("scale predicate input_slot does not match declaration order: %s != %s"
                                 % (predicate.get("input_slot"), expected_slot))
            if cert.get("input_slot") not in (None, expected_slot) \
                    or cert.get("param_name") not in (None, param):
                raise ValueError("scale certificate slot/parameter binding mismatch")
            own_normal = str((graph.get("normal_assertions") or {}).get(subject_id) or "")
            if rid == "return.direct_poly":
                if premise_ids != [own_normal] or not own_normal:
                    raise ValueError("scale proof must take exactly its own normal_return premise")
                if str(cert.get("premise_normal_assertion") or "") != own_normal:
                    raise ValueError("scale certificate premise binding mismatch")
                subject_info = (snapshot.get("entities") or [])
            else:
                if premise_ids != [own_normal] or not own_normal:
                    raise ValueError("composed scale proof must take its own normal_return premise")
    else:  # call.count_exact
        if premise_ids:
            raise ValueError("call count proof must not take assertion premises")
        callee = str(predicate.get("callee_id") or "")
        if not callee or predicate.get("count") != 1:
            raise ValueError("call count assertion has invalid target/count")
        count_errors = _count_certificate_errors(snapshot, gid, subject_id, callee,
                                                 cert, direction)
        if count_errors:
            raise ValueError("call count certificate invalid: " + "; ".join(count_errors[:4]))
    # Digest, when serialized, must bind the exact content; recomputation above
    # remains authoritative regardless.
    digest = cert.get("digest")
    if digest is not None and digest != _seal_certificate(cert).get("digest"):
        raise ValueError("certificate digest does not bind its content")
    events_raw = raw.get("event_ids") or []
    if not isinstance(events_raw, list):
        raise ValueError("extra group event_ids must be a list")
    events = [str(e) for e in events_raw]
    ops = {str(o.get("id")): o for o in (snapshot.get("operations") or []) if isinstance(o, dict)}
    for e in events:
        op = ops.get(e)
        if op is None or str(op.get("entity_id") or "") != subject_id:
            raise ValueError("extra group event not an operation of the subject: " + e)
    watch = raw.get("watch")
    if watch is None:
        watch = ["set:rule:%s:v%d" % (rid, expected_version)]
    if not isinstance(watch, list) or any(not isinstance(x, str) or not x for x in watch):
        raise ValueError("extra group watch list malformed")
    return {"id": gid, "target": target, "direction": direction, "rule_id": rid,
            "scope_id": scope_id, "root_ids": root_ids, "premise_ids": premise_ids,
            "certificate": copy.deepcopy(cert), "events": events, "watch": [str(x) for x in watch],
            "raw": copy.deepcopy(raw)}


def normal_assertion_ids_for(assertions: Dict[str, Dict[str, Any]], subject: Any) -> Set[str]:
    return {aid for aid, a in assertions.items()
            if a.get("subject_id") == subject and (a.get("predicate") or {}).get("kind") == "normal_return"}


def settle_snapshot_proof(snapshot: Dict[str, Any], *, revoked_roots: Optional[Iterable[str]] = None,
                          revoked_groups: Optional[Iterable[str]] = None,
                          extra_groups: Optional[Sequence[Dict[str, Any]]] = None,
                          replace: bool = False,
                          allow_revoked_attachments: bool = False) -> Dict[str, Any]:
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
    # Additional registered evidence groups go through the same strict
    # validation as production builders before touching the settlement kernel.
    attachments = list(copy.deepcopy(graph.get("attachments") or []))
    for raw in extra_groups or []:
        valid = _validate_extra_group(graph, snapshot, raw,
                                      allow_revoked_roots=allow_revoked_attachments)
        gid = valid["id"]
        rid = valid["rule_id"]
        tgt = valid["target"]
        _add_group(groups, assertions, graph["roots"], gid, rid, tgt, valid["direction"],
                   valid["scope_id"], valid["root_ids"], valid["premise_ids"],
                   valid["certificate"], valid["events"], valid["watch"])
        group = copy.deepcopy(groups[gid])
        group["payload"] = copy.deepcopy(raw.get("payload") or {})
        group["source"] = str(raw.get("source") or "validated-extra-evidence")
        # Preserve repeated premise occurrences supplied by a validated caller.
        if isinstance(raw.get("premises"), list):
            group["premises"] = copy.deepcopy(raw["premises"])
        groups[gid] = group
        rev0 = graph.setdefault("reverse", {})
        rev0.setdefault("assertion_to_groups", {}).setdefault(tgt, []).append(gid)
        for r in valid["root_ids"]:
            rev0.setdefault("root_to_dependent_groups", {}).setdefault(r, []).append(gid)
        for e in valid["events"]:
            rev0.setdefault("event_to_dependent_groups", {}).setdefault(e, []).append(gid)
        for p in valid["premise_ids"]:
            rev0.setdefault("premise_to_dependent_groups", {}).setdefault(p, []).append(gid)
        rev0.setdefault("rule_to_dependent_groups", {}).setdefault(rid, []).append(gid)
        for w in valid["watch"]:
            rev0.setdefault("set_rule_to_dependents", {}).setdefault(w, []).append(gid)
        attachments.append({
            "id": gid, "target": tgt, "direction": valid["direction"],
            "rule_id": rid, "rule_version": RULE_REGISTRY[rid]["version"],
            "scope_id": valid["scope_id"], "root_ids": list(valid["root_ids"]),
            "premise_ids": list(valid["premise_ids"]),
            "certificate": copy.deepcopy(valid["certificate"]),
            "event_ids": list(valid["events"]), "watch": list(valid["watch"]),
            "premises": copy.deepcopy(group.get("premises") or []),
            "payload": copy.deepcopy(group.get("payload") or {}),
            "source": str(raw.get("source") or "validated-extra-evidence"),
        })
    if attachments:
        graph["attachments"] = attachments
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
    # Invalidation-only legacy return dependencies follow the same revocation
    # set and settled decisions as migrated assertions.
    for dep_id, dep in (graph.get("legacy_dependencies") or {}).items():
        if isinstance(dep, dict):
            dep.update(_expected_legacy_dependency_state(dep, roots_rev, decisions,
                                                         graph.get("roots") or {}))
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
                    "proof_graph_digest": graph["digest"],
                    "material_digest": proof_material_digest(out)})
    out["proof_binding"] = binding
    out["proof_summary"] = {
        "schema": "proof-summary-1", "graph_digest": graph["digest"],
        "assertions": len(assertions), "groups": len(groups), "roots": len(graph.get("roots") or {}),
        "decisions": decisions, "conflicts": list(graph["settlement"]["conflict_assertions"]),
        "revoked_roots": sorted(roots_rev), "revoked_groups": sorted(groups_rev),
        "legacy_dependencies": len(graph.get("legacy_dependencies") or {}),
        "withdrawn_legacy_dependencies": sorted(
            did for did, dep in (graph.get("legacy_dependencies") or {}).items()
            if isinstance(dep, dict) and dep.get("status") != "active"),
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
                    "proof_graph_digest": graph.get("digest"),
                    "material_digest": proof_material_digest(snapshot)})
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
    selected_subjects = {str(a.get("subject_id")) for a in out_assertions if a.get("subject_id")}
    if subject_id:
        selected_subjects.add(str(subject_id))
    legacy_deps = graph.get("legacy_dependencies") or {}
    selected_legacy_ids: Set[str] = set()
    for sid in selected_subjects:
        selected_legacy_ids.update((graph.get("reverse") or {}).get(
            "subject_to_legacy_dependencies", {}).get(sid, []) or [])
    out_legacy = [copy.deepcopy(legacy_deps[did]) for did in sorted(selected_legacy_ids)
                  if did in legacy_deps]
    return {
        "schema": "proof-view-1", "graph_digest": graph.get("digest"),
        "settlement": copy.deepcopy(graph.get("settlement")),
        "assertions": out_assertions,
        "legacy_dependencies": out_legacy,
        "groups": out_groups,
        "roots": out_roots,
        "finite_chain": chain,
        "display_note": "有限证据链只展示一条已结算路径；其它组、反证与缺口在 assertions/groups/roots 中保留，资格与显示深度无关。legacy_dependencies 仅登记旧返回结论的失效依赖，不授予证明。",
    }


def _version_tuple(text: Any) -> Tuple[int, ...]:
    out = []
    for part in str(text or "").replace("ca-", "").split("."):
        if part.isdigit():
            out.append(int(part))
    return tuple(out)


def _root_role_errors(graph: Dict[str, Any], g: Dict[str, Any], pred: Dict[str, Any]) -> List[str]:
    errors: List[str] = []
    gid = str(g.get("id") or "?")
    rid = str((g.get("rule") or {}).get("id") or "?")
    roots = graph.get("roots") or {}
    assertions = graph.get("assertions") or {}
    target = assertions.get(str(g.get("target") or "")) or {}
    subject = str(target.get("subject_id") or "")
    chosen = []
    for root_id in g.get("root_ids") or []:
        r = roots.get(str(root_id))
        if not isinstance(r, dict):
            errors.append("dangling_root:%s:%s" % (gid, root_id)); continue
        chosen.append(r)
        if str(r.get("subject_id") or "") != subject:
            errors.append("cross_subject_root:%s:%s" % (gid, root_id))
        if r.get("lifecycle", "active") != "active":
            errors.append("inactive_root:%s:%s" % (gid, root_id))
    kinds = [str(r.get("kind") or "") for r in chosen]
    if rid in ("return.direct_poly", "return.compose_call"):
        required = {"source_anchor", "binding_contract", "closure_record"}
        if rid == "return.compose_call":
            required.add("call_binding")
        if any(k not in required for k in kinds) or any(k not in kinds for k in required):
            errors.append("root_roles_mismatch:%s:%s" % (gid, ",".join(kinds)))
        if rid == "return.direct_poly" and pred.get("kind") == "normal_return":
            if g.get("premise_ids"):
                errors.append("direct_normal_has_premise:%s" % gid)
        if rid == "return.direct_poly" and pred.get("kind") == "return_scale":
            normal = str((graph.get("normal_assertions") or {}).get(subject) or "")
            if not normal or list(g.get("premise_ids") or []) != [normal]:
                errors.append("scale_premise_not_own_normal:%s" % gid)
    elif rid == "call.count_exact":
        required = {"source_anchor", "closure_record", "call_event_scan"}
        if any(k not in required for k in kinds) or any(k not in kinds for k in required):
            errors.append("count_root_roles_mismatch:%s:%s" % (gid, ",".join(kinds)))
        if pred.get("kind") != "call_count" or g.get("premise_ids"):
            errors.append("count_predicate_or_premise_invalid:%s" % gid)
        scan = next((r for r in chosen if r.get("kind") == "call_event_scan"), None)
        if scan is None or str(scan.get("target_id") or "") != str(pred.get("callee_id") or "") \
                or str(scan.get("subject_id") or "") != subject:
            errors.append("count_scan_binding_mismatch:%s" % gid)
    return errors


def _replay_context_from_snapshot(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """Build the minimal source+operation context for independent replay."""
    functions = {e["id"]: e for e in snapshot.get("entities") or []
                 if isinstance(e, dict) and e.get("kind") == "function" and e.get("id")}
    files = {str(f.get("path")): f for f in snapshot.get("files") or [] if isinstance(f, dict)}
    ops = [o for o in snapshot.get("operations") or [] if isinstance(o, dict)]
    ops_by_id = {str(o.get("id")): o for o in ops if o.get("id")}
    calls_from: Dict[str, List[Dict[str, Any]]] = {}
    ops_by_loc: Dict[Tuple[str, int, int], List[Dict[str, Any]]] = {}
    ops_by_line: Dict[Tuple[str, int], List[Dict[str, Any]]] = {}
    for o in ops:
        if o.get("kind") != "call" or o.get("entity_id") not in functions:
            continue
        # Structural-index placeholders for pure unbound builtins (abs/max/min)
        # are not unresolved user calls; the numeric engine models them.
        if (o.get("syntactic") is True and o.get("call_kind") == "unknown"
                and o.get("callee_name") in ("abs", "max", "min")
                and o.get("callee_entity") is None):
            continue
        owner = str(o["entity_id"])
        calls_from.setdefault(owner, []).append(o)
        span = o.get("span") if isinstance(o.get("span"), dict) else {}
        line = int(span.get("start_line") or o.get("line") or 0)
        col = int(span.get("start_col") or o.get("col") or 0)
        if line and col:
            ops_by_loc.setdefault((owner, line, col), []).append(o)
        if line:
            ops_by_line.setdefault((owner, line), []).append(o)
    source_info: Dict[str, Dict[str, Any]] = {}
    for sid, ent in functions.items():
        if ent.get("domain") == "syntax":
            continue
        f = files.get(str(ent.get("path") or ""))
        source = str(f.get("content") or "") if isinstance(f, dict) else ""
        if not source:
            continue
        try:
            tree = ast.parse(source)
        except Exception:
            continue
        fn = None
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                    and node.name == str(ent.get("name") or ""):
                fn = node; break
        if fn is None:
            continue
        params = [p for p in (ent.get("params") or []) if isinstance(p, dict) and p.get("name")]
        param_names = _param_names(fn)
        numeric = [str(p["name"]) for p in params if str(p.get("kind") or "") == "num"
                   and p["name"] in param_names]
        bools = [str(p["name"]) for p in params if str(p.get("kind") or "") == "bool"
                 and p["name"] in param_names]
        if not numeric:
            numeric = [p for p in param_names if p not in set(bools)]
        source_info[sid] = {"fn": fn, "param_names": param_names,
                            "numeric_params": numeric, "bool_params": bools}
    return {"functions": functions, "source_info": source_info, "calls_from": calls_from,
            "ops_by_id": ops_by_id, "ops_by_loc": ops_by_loc, "ops_by_line": ops_by_line}


def _count_certificate_errors(snapshot: Dict[str, Any], gid: str, subject: str, callee: str,
                              cert: Dict[str, Any], direction: str,
                              ctx: Optional[Dict[str, Any]] = None) -> List[str]:
    """Independently replay a call-count certificate from source + operations.

    The certificate's paths are never trusted as evidence of their own path
    conditions: each entry `bindings` is fed to `replay_call_trace`, which
    executes the original source/operation graph and yields the event order,
    counts and branch trace.  Complete entry-valuation coverage is required;
    a refutation witness must land on a feasible non-one replay, not merely be
    present in a list of counts.
    """
    import itertools
    errors: List[str] = []
    ctx = ctx or _replay_context_from_snapshot(snapshot)
    if cert.get("condition_model") != CALL_PATH_CONDITION_MODEL:
        errors.append("count_condition_model_mismatch:%s" % gid)
    info = ctx["source_info"].get(subject)
    if info is None:
        return errors + ["count_subject_source_missing:%s" % gid]
    bool_params = list(info.get("bool_params") or [])
    if len(bool_params) > MAX_CALL_PATH_BOOL_VARS:
        return errors + ["count_bool_variable_cap:%s" % gid]
    if cert.get("path_cap") != MAX_CALL_PATH_VARIANTS:
        errors.append("count_path_cap_mismatch:%s" % gid)
    if list(cert.get("bool_variables") or []) != bool_params:
        errors.append("count_bool_variable_list_mismatch:%s" % gid)
    expected_paths: List[Dict[str, Any]] = []
    try:
        for vals in itertools.product((False, True), repeat=len(bool_params)):
            bindings = dict(zip(bool_params, vals))
            expected_paths.append(replay_call_trace(subject, callee, bindings, ctx))
    except _UnsupportedSource as exc:
        return errors + ["count_source_replay_unsupported:%s:%s" % (gid, exc.reason)]
    stored_paths = cert.get("paths")
    if not isinstance(stored_paths, list) or len(stored_paths) != len(expected_paths):
        errors.append("count_path_coverage_mismatch:%s:expected=%d" % (gid, len(expected_paths)))
    else:
        for idx, (got, want) in enumerate(zip(stored_paths, expected_paths)):
            if got != want:
                errors.append("count_path_replay_mismatch:%s:path=%d" % (gid, idx))
    all_one = bool(expected_paths) and all(p["count"] == 1 for p in expected_paths)
    if cert.get("all_paths_one") is not all_one:
        errors.append("count_direction_or_flag_mismatch:%s" % gid)
    if (direction == "+") != all_one:
        errors.append("count_direction_mismatch:%s" % gid)
    all_ops = sorted({str(o.get("id")) for o in ctx["calls_from"].get(subject, [])})
    if sorted(str(x) for x in (cert.get("all_operation_ids") or [])) != all_ops:
        errors.append("count_all_operations_mismatch:%s" % gid)
    visited = sorted({e for p in expected_paths for e in p["all_event_ids"]})
    unvisited = sorted(set(all_ops) - set(visited))
    if sorted(str(x) for x in (cert.get("unvisited_operations") or [])) != unvisited:
        errors.append("count_unvisited_operations_mismatch:%s" % gid)
    witness = cert.get("witness")
    if all_one:
        if witness is not None:
            errors.append("positive_count_has_witness:%s" % gid)
    else:
        if not isinstance(witness, dict) or witness.get("expected") != 1:
            errors.append("count_refutation_witness_invalid:%s" % gid)
        else:
            wbind = witness.get("bindings")
            try:
                if not isinstance(wbind, dict) or set(wbind) != set(bool_params) \
                        or any(type(v) is not bool for v in wbind.values()):
                    raise _UnsupportedSource("witness_bindings_shape")
                replayed = replay_call_trace(subject, callee, wbind, ctx)
            except _UnsupportedSource:
                replayed = None
            if replayed is None or replayed["count"] == 1 \
                    or witness.get("observed") != replayed["count"] \
                    or witness.get("event_ids") != replayed["event_ids"] \
                    or witness.get("conditions") != replayed["conditions"] \
                    or witness.get("branch_trace") != replayed["branch_trace"]:
                errors.append("count_refutation_witness_invalid:%s" % gid)
    return errors


def _certificate_errors(graph: Dict[str, Any], snapshot: Dict[str, Any]) -> List[str]:
    errors: List[str] = []
    assertions = graph.get("assertions") or {}
    groups = graph.get("groups") or {}
    ops = {str(o.get("id")): o for o in snapshot.get("operations") or [] if isinstance(o, dict)}
    functions = {str(e.get("id")) for e in snapshot.get("entities") or []
                 if isinstance(e, dict) and e.get("kind") == "function"}
    replay_ctx: Optional[Dict[str, Any]] = None
    for gid, g in sorted(groups.items()):
        target = str(g.get("target") or "")
        a = assertions.get(target)
        if not isinstance(a, dict):
            errors.append("group_target_missing:%s" % gid); continue
        pred = a.get("predicate") or {}
        rule = g.get("rule") if isinstance(g.get("rule"), dict) else {}
        rid = str(rule.get("id") or "")
        cert = g.get("certificate")
        if not isinstance(cert, dict):
            errors.append("certificate_missing:%s" % gid); continue
        errors.extend(_root_role_errors(graph, g, pred))
        expected_version = int((RULE_REGISTRY.get(rid) or {}).get("version") or -1)
        if rid not in RULE_REGISTRY or rule.get("version") != expected_version:
            errors.append("rule_version_invalid:%s" % gid)
        expected_type = str((RULE_REGISTRY.get(rid) or {}).get("certificate") or "")
        if cert.get("type") != expected_type:
            errors.append("certificate_type_invalid:%s" % gid); continue
        if cert.get("digest") is not None and cert.get("digest") != _seal_certificate(cert).get("digest"):
            errors.append("certificate_digest_mismatch:%s" % gid)
        domain = "int" if str(a.get("domain") or "") == "math_int" else "u32"
        if rid in ("return.direct_poly", "return.compose_call"):
            if pred.get("kind") == "normal_return":
                answer = str((a.get("answer") or {}).get("value") or "")
                if rid == "return.direct_poly":
                    expr = cert.get("expression"); target_expr = cert.get("target_expression")
                    pc = cert.get("poly_certificate")
                    if not isinstance(expr, str) or not isinstance(target_expr, str) or not answer:
                        errors.append("certificate_fields_missing:%s" % gid); continue
                    eq1 = _poly_equal(expr, target_expr, domain)
                    eq2 = _poly_equal(expr, answer, domain)
                    if not (eq1 and eq1.get("status") == "equal" and eq2 and eq2.get("status") == "equal"
                            and isinstance(pc, dict) and pc.get("status") == "equal"):
                        errors.append("certificate_replay_failed:%s" % gid)
                    if cert.get("subject") not in (None, a.get("subject_id")) \
                            or cert.get("domain") not in (None, a.get("domain")):
                        errors.append("certificate_binding_mismatch:%s" % gid)
                else:
                    expr = cert.get("inlined_expression"); result = cert.get("caller_result")
                    pc = cert.get("poly_certificate"); occ = cert.get("occurrences")
                    if not isinstance(expr, str) or not isinstance(result, str) or not answer \
                            or not isinstance(occ, list) or not occ:
                        errors.append("compose_certificate_fields_missing:%s" % gid); continue
                    eq1 = _poly_equal(expr, result, domain); eq2 = _poly_equal(expr, answer, domain)
                    if not (eq1 and eq1.get("status") == "equal" and eq2 and eq2.get("status") == "equal"
                            and isinstance(pc, dict) and pc.get("status") == "equal"):
                        errors.append("compose_certificate_replay_failed:%s" % gid)
                    if len(occ) != len(g.get("premise_ids") or []):
                        errors.append("compose_premise_occurrence_mismatch:%s" % gid)
                    occ_events = []
                    for idx, o in enumerate(occ):
                        if not isinstance(o, dict):
                            errors.append("compose_occurrence_malformed:%s" % gid); continue
                        op = ops.get(str(o.get("operation_id") or ""))
                        if op is None or str(op.get("entity_id") or "") != str(a.get("subject_id") or ""):
                            errors.append("compose_operation_not_owned:%s:%s" % (gid, o.get("operation_id"))); continue
                        callee = str(o.get("callee_entity") or "")
                        can = str(o.get("callee_normal_assertion") or "")
                        if not callee or can not in normal_assertion_ids_for(assertions, callee) \
                                or can != str((g.get("premise_ids") or [])[idx] if idx < len(g.get("premise_ids") or []) else ""):
                            errors.append("compose_callee_premise_mismatch:%s:%s" % (gid, callee))
                        if not isinstance(o.get("substituted_expression"), str) or not o.get("substituted_expression") \
                                or not isinstance(o.get("parameter_map"), dict) or not isinstance(o.get("arguments"), list):
                            errors.append("compose_occurrence_content_missing:%s" % gid)
                        occ_events.append(str(o.get("operation_id")))
                    if [str(e) for e in g.get("event_ids") or []] != occ_events:
                        errors.append("compose_event_list_mismatch:%s" % gid)
                    if cert.get("domain") not in (None, a.get("domain")):
                        errors.append("compose_domain_binding_mismatch:%s" % gid)
            else:  # return_scale
                factor = pred.get("factor"); param = str(pred.get("param") or (a.get("answer") or {}).get("param") or "")
                expr = cert.get("expression") if rid == "return.direct_poly" else cert.get("inlined_expression")
                target_expr = cert.get("target_expression")
                pc = cert.get("poly_certificate")
                if type(factor) is not int or not param or not isinstance(expr, str) or not isinstance(target_expr, str):
                    errors.append("scale_certificate_fields_missing:%s" % gid); continue
                expected_target = "%d * %s" % (factor, param)
                eq1 = _poly_equal(expr, target_expr, domain)
                eq2 = _poly_equal(target_expr, expected_target, domain)
                if not (eq1 and eq1.get("status") == "equal" and eq2 and eq2.get("status") == "equal"
                        and isinstance(pc, dict) and pc.get("status") == "equal"):
                    errors.append("scale_certificate_replay_failed:%s" % gid)
                own_normal = str((graph.get("normal_assertions") or {}).get(str(a.get("subject_id") or "")) or "")
                if cert.get("premise_normal_assertion") not in (None, own_normal):
                    errors.append("scale_premise_binding_mismatch:%s" % gid)
                if cert.get("domain") not in (None, a.get("domain")):
                    errors.append("scale_domain_binding_mismatch:%s" % gid)
                ent0 = next((e for e in snapshot.get("entities") or []
                             if isinstance(e, dict) and e.get("id") == a.get("subject_id")), None)
                decl_names = [str(p.get("name")) for p in ((ent0 or {}).get("params") or [])
                              if isinstance(p, dict) and p.get("name")]
                expected_slot = decl_names.index(param) if param in decl_names else -1
                if pred.get("input_slot") != expected_slot:
                    errors.append("scale_declared_slot_mismatch:%s:%s!=%s" % (
                        gid, pred.get("input_slot"), expected_slot))
                if (a.get("answer") or {}).get("input_slot") != expected_slot:
                    errors.append("scale_answer_slot_mismatch:%s" % gid)
                if cert.get("input_slot") not in (None, expected_slot) \
                        or cert.get("param_name") not in (None, param):
                    errors.append("scale_certificate_slot_mismatch:%s" % gid)
                if ((a.get("proposition") or {}).get("scope") or {}).get("input_slot") \
                        not in (None, expected_slot):
                    errors.append("scale_scope_slot_mismatch:%s" % gid)
        elif rid == "call.count_exact":
            callee = str(pred.get("callee_id") or "")
            if pred.get("count") != 1 or not callee:
                errors.append("count_certificate_fields_missing:%s" % gid)
                continue
            if replay_ctx is None:
                replay_ctx = _replay_context_from_snapshot(snapshot)
            count_errors = _count_certificate_errors(snapshot, gid, str(a.get("subject_id") or ""),
                                                     callee, cert, str(g.get("direction") or ""),
                                                     ctx=replay_ctx)
            errors.extend(count_errors)
            scan = next((r for r in (graph.get("roots") or {}).values()
                         if isinstance(r, dict) and r.get("id") in (g.get("root_ids") or [])
                         and r.get("kind") == "call_event_scan"), None)
            if scan is None:
                errors.append("count_scan_root_missing:%s" % gid)
            elif scan.get("paths") != cert.get("paths") \
                    or scan.get("bool_variables") != cert.get("bool_variables") \
                    or scan.get("path_cap") != cert.get("path_cap"):
                errors.append("count_root_paths_mismatch:%s" % gid)
            ans = a.get("answer") or {}
            if ans.get("satisfies") is not bool(cert.get("all_paths_one")):
                errors.append("count_answer_satisfies_mismatch:%s" % gid)
    return errors


def _reconstruct_projection_base(snapshot: Dict[str, Any], graph: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """Build a lightweight original-base view (no full snapshot deep copy)."""
    errors: List[str] = []
    pbase = graph.get("projection_base")
    if not isinstance(pbase, dict):
        return None, ["projection_base_missing"]
    base: Dict[str, Any] = {k: snapshot.get(k) for k in
                            ("id", "seq", "analysis_version", "rules_version", "source_hash",
                             "workspace", "files", "operations")}
    base_claim_map = pbase.get("claims")
    if not isinstance(base_claim_map, dict):
        errors.append("projection_base_claims_missing"); base_claim_map = {}
    current_claims = snapshot.get("claims")
    if not isinstance(current_claims, list):
        errors.append("claims_not_list"); current_claims = []
    claims_out = []
    seen = set()
    for c in current_claims:
        if not isinstance(c, dict):
            claims_out.append(c); continue
        cid = str(c.get("id") or "")
        if cid in base_claim_map:
            orig = base_claim_map.get(cid)
            if not isinstance(orig, dict):
                errors.append("projection_base_claim_malformed:" + cid); claims_out.append(c); continue
            claims_out.append(copy.deepcopy(orig)); seen.add(cid)
        else:
            claims_out.append(dict(c))
    extra_base = sorted(set(map(str, base_claim_map)) - seen)
    if extra_base:
        errors.append("projection_base_claim_not_in_current:" + extra_base[0])
    base["claims"] = claims_out
    tags_base = pbase.get("entity_tags")
    if not isinstance(tags_base, dict):
        errors.append("projection_base_entity_tags_missing"); tags_base = {}
    ents_out = []
    for e in snapshot.get("entities") or []:
        if not isinstance(e, dict):
            ents_out.append(e); continue
        ne = dict(e)
        eid = str(ne.get("id") or "")
        if eid in tags_base:
            ne["behavior_tags"] = list(tags_base.get(eid) or [])
            for key in ("proof_eligible", "proof_normal_return_assertion", "proof_factor_assertion",
                        "proof_factor"):
                ne.pop(key, None)
            legacy_fields = pbase.get("legacy_entity_fields") or {}
            if eid in legacy_fields:
                orig_fields = legacy_fields.get(eid)
                if not isinstance(orig_fields, dict):
                    errors.append("projection_base_legacy_entity_fields_malformed:" + eid)
                else:
                    ne.pop("proof_gap", None)
                    ne.pop("proof_dependency_id", None)
                    ne.pop("proof_dependency_withdrawn_roots", None)
                    ne.pop("proof_dependency_reasons", None)
                    for key, val in orig_fields.items():
                        ne[key] = copy.deepcopy(val)
        ents_out.append(ne)
    base["entities"] = ents_out
    if isinstance(pbase.get("structure"), dict):
        base["structure"] = pbase["structure"]
    else:
        errors.append("projection_base_structure_missing")
    equif_base = pbase.get("equif_relations")
    if not isinstance(equif_base, list):
        errors.append("projection_base_equif_relations_missing"); equif_base = []
    eb = {str(r.get("id")): r for r in equif_base if isinstance(r, dict)}
    relations_out = []
    for r in snapshot.get("relations") or []:
        if not isinstance(r, dict):
            relations_out.append(r); continue
        if r.get("type") == "EQUIV_FOR":
            rid = str(r.get("id") or "")
            if rid not in eb:
                errors.append("projection_base_relation_missing:" + rid)
                relations_out.append(r); continue
            relations_out.append(eb[rid])
        else:
            relations_out.append(r)
    base["relations"] = relations_out
    specs = pbase.get("call_target_specs")
    if isinstance(specs, dict):
        base["proof_call_targets"] = copy.deepcopy(specs)
    elif specs is not None:
        errors.append("projection_base_call_target_specs_malformed")
    return base, errors


def _public_projection_errors(current: Dict[str, Any], expected: Dict[str, Any],
                              graph: Dict[str, Any]) -> List[str]:
    errors: List[str] = []
    exp_claims = {str(c.get("id")): c for c in expected.get("claims") or [] if isinstance(c, dict)}
    cur_claims = {str(c.get("id")): c for c in current.get("claims") or [] if isinstance(c, dict)}
    if set(exp_claims) != set(cur_claims):
        errors.append("claim_set_changed")
    claim_fields = ("subject", "predicate", "value", "strength", "coverage", "lifecycle",
                    "proof_eligible", "proof_assertion_id", "proof_decision",
                    "proof_factor_assertion_id", "proof_gap", "legacy_original_strength", "unknowns",
                    "proof_dependency_id", "proof_dependency_withdrawn_roots",
                    "proof_dependency_withdrawn_assertions", "proof_dependency_reasons",
                    "legacy_original_proof_decision")
    for cid in sorted(set(exp_claims) & set(cur_claims)):
        ec, cc = exp_claims[cid], cur_claims[cid]
        for f in claim_fields:
            if ec.get(f) != cc.get(f):
                errors.append("claim_projection_mismatch:%s:%s" % (cid, f))
                break
    migrated_entities = set((graph.get("normal_assertions") or {}).values()) and \
        {str(a.get("subject_id")) for a in (graph.get("assertions") or {}).values()
         if str(a.get("id") or "") in set((graph.get("normal_assertions") or {}).values())}
    migrated_entities |= set((graph.get("legacy_dependencies") or {}).keys() and
                             {str(d.get("subject_id")) for d in
                              (graph.get("legacy_dependencies") or {}).values()
                              if isinstance(d, dict) and d.get("subject_id")})
    exp_ent = {str(e.get("id")): e for e in expected.get("entities") or [] if isinstance(e, dict)}
    cur_ent = {str(e.get("id")): e for e in current.get("entities") or [] if isinstance(e, dict)}
    for sid in sorted(migrated_entities):
        ee, ce = exp_ent.get(sid), cur_ent.get(sid)
        if ee is None or ce is None:
            errors.append("entity_projection_missing:" + sid); continue
        for f in ("behavior_tags", "proof_eligible", "proof_normal_return_assertion",
                  "proof_factor_assertion", "proof_factor", "proof_gap", "proof_dependency_id",
                  "proof_dependency_withdrawn_roots", "proof_dependency_reasons"):
            if ee.get(f) != ce.get(f):
                errors.append("entity_projection_mismatch:%s:%s" % (sid, f)); break
    exp_fams = {str(f.get("id")): f for f in ((expected.get("structure") or {}).get("families") or [])
                if isinstance(f, dict)}
    cur_fams = {str(f.get("id")): f for f in ((current.get("structure") or {}).get("families") or [])
                if isinstance(f, dict)}
    for fid in sorted(set(exp_fams) & set(cur_fams)):
        for f in ("confidence", "proof_eligible", "proof_gap", "shared_summary", "legacy_original_confidence"):
            if exp_fams[fid].get(f) != cur_fams[fid].get(f):
                errors.append("family_projection_mismatch:%s:%s" % (fid, f)); break
    exp_eq = {str(r.get("id")): r for r in expected.get("relations") or []
              if isinstance(r, dict) and r.get("type") == "EQUIV_FOR"}
    cur_eq = {str(r.get("id")): r for r in current.get("relations") or []
              if isinstance(r, dict) and r.get("type") == "EQUIV_FOR"}
    for rid in sorted(set(exp_eq) & set(cur_eq)):
        for f in ("certainty", "proof_eligible", "proof_gap", "legacy_original_certainty"):
            if exp_eq[rid].get(f) != cur_eq[rid].get(f):
                errors.append("relation_projection_mismatch:%s:%s" % (rid, f)); break
    return errors


def _proof_snapshot_validation_uncached(snapshot: Any, *, deep: bool = True) -> List[str]:
    """Validate a candidate/current snapshot proof layer from forward records.

    Historical versions (< current) and minimal unversioned legacy fixtures
    remain readable under the legacy projection; future versions are rejected.
    A current-version snapshot must carry the matching graph + binding, valid
    roots/groups/certificates/reverse indexes, reproduce exact settlement
    decisions and projection, and (deep) recompute the whole graph from its
    declared source/operations and original projection base.
    """
    if not isinstance(snapshot, dict):
        return ["snapshot_not_object"]
    version = str(snapshot.get("analysis_version") or "")
    if version != str(ANALYSIS_VERSION):
        if version:
            try:
                if _version_tuple(version) > _version_tuple(ANALYSIS_VERSION):
                    return ["future_analysis_version:" + version]
            except Exception:
                return ["malformed_analysis_version:" + version]
        return []
    errors: List[str] = []
    graph = snapshot.get("proof_graph")
    binding = snapshot.get("proof_binding")
    if not isinstance(graph, dict):
        return ["missing_proof_graph"]
    if graph.get("schema") != GRAPH_SCHEMA:
        errors.append("invalid_proof_graph_schema")
    if not isinstance(binding, dict):
        errors.append("missing_proof_binding")
    else:
        if binding.get("schema") != BINDING_SCHEMA or binding.get("analysis_version") != ANALYSIS_VERSION \
                or binding.get("rules_version") != RULES_VERSION \
                or str(binding.get("snapshot_id") or "") != str(snapshot.get("id") or "") \
                or str(binding.get("input_digest") or "") != str(snapshot.get("source_hash") or ""):
            errors.append("proof_binding_fields_mismatch")
        if str(binding.get("proof_graph_digest") or "") != proof_graph_digest(graph):
            errors.append("proof_binding_digest_mismatch")
        if str(binding.get("material_digest") or "") != proof_material_digest(snapshot):
            errors.append("material_digest_mismatch")
    if graph.get("digest") != proof_graph_digest(graph):
        errors.append("graph_self_digest_mismatch")
    run = graph.get("run") if isinstance(graph.get("run"), dict) else {}
    if str(run.get("snapshot_id") or "") != str(snapshot.get("id") or "") \
            or str(run.get("analysis_version") or "") != ANALYSIS_VERSION \
            or str(run.get("rules_version") or "") != RULES_VERSION \
            or str(run.get("source_hash") or "") != str(snapshot.get("source_hash") or ""):
        errors.append("graph_run_identity_mismatch")
    assertions = graph.get("assertions"); groups = graph.get("groups"); roots = graph.get("roots")
    if not isinstance(assertions, dict) or not isinstance(groups, dict) or not isinstance(roots, dict):
        return errors + ["graph_tables_missing"]
    rules = graph.get("rules") if isinstance(graph.get("rules"), dict) else {}
    for rid, reg in RULE_REGISTRY.items():
        gr = rules.get(rid)
        if not isinstance(gr, dict) or gr.get("version") != reg.get("version"):
            errors.append("rule_registry_mismatch:" + rid)
    # Structural references.
    for rid, r in roots.items():
        if not isinstance(r, dict) or str(r.get("id") or "") != str(rid):
            errors.append("root_malformed:" + str(rid)); continue
        if r.get("kind") not in ("source_anchor", "binding_contract", "closure_record",
                                 "call_binding", "call_event_scan") or r.get("lifecycle", "active") != "active" \
                or not isinstance(r.get("subject_id"), str) or not r.get("subject_id"):
            errors.append("root_invalid:" + str(rid))
    for aid, a in assertions.items():
        if not isinstance(a, dict) or str(a.get("id") or "") != str(aid):
            errors.append("assertion_malformed:" + str(aid)); continue
        if a.get("subject_id") not in {e.get("id") for e in snapshot.get("entities") or []
                                       if isinstance(e, dict) and e.get("kind") == "function"}:
            errors.append("assertion_subject_missing:" + str(aid))
        if not isinstance(a.get("proposition"), dict) or not a["proposition"].get("question_key"):
            errors.append("assertion_proposition_missing:" + str(aid))
        if a.get("decision") not in ("proved", "refuted", "conflict", "unknown", "infeasible"):
            errors.append("assertion_decision_invalid:" + str(aid))
        cid = a.get("carried_claim_id")
        if cid is not None and cid not in {c.get("id") for c in snapshot.get("claims") or [] if isinstance(c, dict)}:
            errors.append("assertion_carried_claim_missing:" + str(aid))
    claim_assert = graph.get("claim_assertion")
    if not isinstance(claim_assert, dict):
        errors.append("claim_assertion_missing")
    else:
        for cid, aid in claim_assert.items():
            if aid not in assertions:
                errors.append("claim_assertion_dangling:" + str(cid))
        for sid, aid in (graph.get("normal_assertions") or {}).items():
            if aid not in assertions:
                errors.append("normal_assertion_dangling:" + str(sid))
        for sid, aid in (graph.get("factor_assertions") or {}).items():
            if aid not in assertions:
                errors.append("factor_assertion_dangling:" + str(sid))
    legacy_deps = graph.get("legacy_dependencies")
    legacy_claim_deps = graph.get("legacy_claim_dependencies")
    entity_ids = {e.get("id") for e in snapshot.get("entities") or []
                  if isinstance(e, dict) and e.get("kind") == "function"}
    claim_ids = {c.get("id") for c in snapshot.get("claims") or [] if isinstance(c, dict)}
    if not isinstance(legacy_deps, dict) or not isinstance(legacy_claim_deps, dict):
        errors.append("legacy_dependency_tables_missing")
        legacy_deps, legacy_claim_deps = {}, {}
    for did, dep in sorted(legacy_deps.items()):
        if not isinstance(dep, dict) or str(dep.get("id") or "") != str(did) \
                or dep.get("schema") != "legacy-return-dependency-1" \
                or dep.get("rule") != "invalidation-only" or dep.get("grants_proof") is not False:
            errors.append("legacy_dependency_malformed:" + str(did)); continue
        if dep.get("subject_id") not in entity_ids:
            errors.append("legacy_dependency_subject_missing:" + str(did))
        if dep.get("claim_id") not in claim_ids:
            errors.append("legacy_dependency_claim_missing:" + str(did))
        if legacy_claim_deps.get(dep.get("claim_id")) != did:
            errors.append("legacy_claim_dependency_mismatch:" + str(did))
        if dep.get("analysis") not in ("complete", "incomplete") \
                or type(dep.get("ambiguous")) is not bool:
            errors.append("legacy_dependency_analysis_state_invalid:" + str(did))
        if not isinstance(dep.get("basis_root_ids"), list) or \
                any(r not in roots for r in dep.get("basis_root_ids") or []):
            errors.append("legacy_dependency_root_ref_invalid:" + str(did))
        if not isinstance(dep.get("premise_assertions"), list) or \
                any(a not in assertions for a in dep.get("premise_assertions") or []):
            errors.append("legacy_dependency_premise_ref_invalid:" + str(did))
    for cid, did in sorted(legacy_claim_deps.items()):
        if did not in legacy_deps:
            errors.append("legacy_claim_dependency_dangling:" + str(cid))
    for gid, g in groups.items():
        if not isinstance(g, dict) or str(g.get("id") or "") != str(gid):
            errors.append("group_malformed:" + str(gid)); continue
        if g.get("target") not in assertions:
            errors.append("group_target_dangling:" + str(gid))
        rule = g.get("rule") if isinstance(g.get("rule"), dict) else {}
        rid = str(rule.get("id") or "")
        if rid not in RULE_REGISTRY or rule.get("version") != RULE_REGISTRY[rid].get("version"):
            errors.append("group_rule_invalid:" + str(gid))
        if g.get("direction") not in ("+", "-"):
            errors.append("group_direction_invalid:" + str(gid))
        if not isinstance(g.get("root_ids"), list) or not g.get("root_ids") or \
                any(r not in roots for r in g.get("root_ids") or []):
            errors.append("group_root_ref_invalid:" + str(gid))
        if not isinstance(g.get("premise_ids"), list) or any(p not in assertions for p in g.get("premise_ids") or []):
            errors.append("group_premise_ref_invalid:" + str(gid))
        if g.get("lifecycle", "active") != "active":
            errors.append("group_lifecycle_invalid:" + str(gid))
    reverse_errors = verify_reverse_indexes(graph)
    errors.extend(reverse_errors)
    # Recompute settlement from forward groups/roots and compare every field.
    revoked_r = set(graph.get("revoked_roots") or (graph.get("settlement") or {}).get("revoked_roots") or [])
    revoked_g = set(graph.get("revoked_groups") or (graph.get("settlement") or {}).get("revoked_groups") or [])
    available = sorted(r for r in roots if r not in revoked_r)
    from .proof_dependency import settle_dependency_graph
    settled = settle_dependency_graph(sorted(assertions), available, _kernel_groups(groups, revoked_g))
    expected_decisions = dict(settled.decisions)
    stored_settlement = graph.get("settlement") if isinstance(graph.get("settlement"), dict) else {}
    if stored_settlement.get("decisions") != expected_decisions:
        errors.append("settlement_decisions_mismatch")
    if list(stored_settlement.get("finite_groups") or []) != list(settled.finite_groups):
        errors.append("settlement_finite_groups_mismatch")
    if list(stored_settlement.get("conflict_groups") or []) != list(settled.conflict_groups):
        errors.append("settlement_conflict_groups_mismatch")
    exp_conf_assert = sorted(a for a, d in expected_decisions.items() if d == "conflict")
    if list(stored_settlement.get("conflict_assertions") or []) != exp_conf_assert:
        errors.append("settlement_conflict_assertions_mismatch")
    if list(stored_settlement.get("revoked_roots") or []) != sorted(revoked_r) \
            or list(stored_settlement.get("revoked_groups") or []) != sorted(revoked_g):
        errors.append("settlement_revocation_list_mismatch")
    if list(stored_settlement.get("available_roots") or []) != available:
        errors.append("settlement_available_roots_mismatch")
    for aid, a in assertions.items():
        dec = expected_decisions.get(str(aid), "unknown")
        if a.get("decision") != dec or a.get("proof_eligible") is not (dec == "proved") \
                or a.get("lifecycle") != ("active" if dec in ("proved", "refuted") else "quarantined") \
                or a.get("conflict") is not (dec == "conflict"):
            errors.append("assertion_decision_state_mismatch:" + str(aid)); break
    for did, dep in sorted((legacy_deps or {}).items()):
        if not isinstance(dep, dict):
            continue
        want_dep = _expected_legacy_dependency_state(dep, set(revoked_r), expected_decisions, roots)
        for key, val in want_dep.items():
            if dep.get(key) != val:
                errors.append("legacy_dependency_state_mismatch:%s:%s" % (did, key)); break
    for gid, g in groups.items():
        dec = expected_decisions.get(str(g.get("target")), "unknown")
        want_status = ("retired" if gid in revoked_g else "conflict" if dec == "conflict"
                       else "usable" if gid in set(settled.used_groups or []) else "blocked")
        if g.get("status") != want_status or g.get("eligible") is not (gid in set(settled.finite_groups or [])):
            errors.append("group_status_state_mismatch:" + str(gid)); break
    errors.extend(_certificate_errors(graph, snapshot))
    # Recompute reverse conflict-question map from forward tables.
    rev = graph.get("reverse") if isinstance(graph.get("reverse"), dict) else {}
    q_possible: Dict[str, List[str]] = {}
    for aid, a in assertions.items():
        qk = (a.get("proposition") or {}).get("question_key")
        if not qk:
            continue
        if expected_decisions.get(str(aid)) == "conflict":
            q_possible.setdefault(str(qk), []).extend(sorted(
                gid for gid, g in groups.items() if g.get("target") == aid and gid not in revoked_g))
        else:
            q_possible.setdefault(str(qk), [])
    want_q = {k: sorted(set(v)) for k, v in sorted(q_possible.items())}
    if rev.get("question_to_possible_conflicts") != want_q:
        errors.append("reverse_question_conflicts_mismatch")
    # Reconstruct the original base and verify public projection consistency.
    base, base_errors = _reconstruct_projection_base(snapshot, graph)
    errors.extend(base_errors)
    if base is not None:
        try:
            expected_quick = project_snapshot_from_graph(base, copy.deepcopy(graph))
            errors.extend(_public_projection_errors(snapshot, expected_quick, graph))
        except Exception as exc:
            errors.append("projection_recompute_exception:%s" % type(exc).__name__)
        if deep:
            try:
                # Recompute only the graph from the lightweight original base;
                # public projection was already compared above.  This avoids
                # copying the multi-megabyte preprocess/entity payloads twice.
                egraph, meta = _build_and_settle(
                    base, revoked_roots=sorted(revoked_r), revoked_groups=sorted(revoked_g))
                gpbase = egraph.setdefault("projection_base", {})
                gp_claim_ids = set(meta["claim_assertion"].keys()) | set(meta.get("legacy_claim_ids") or set())
                gpbase["claims"] = {str(c.get("id")): copy.deepcopy(c)
                                    for c in base.get("claims") or []
                                    if isinstance(c, dict) and str(c.get("id")) in gp_claim_ids}
                migrated = set(meta["normal_assertion"]) | set(meta["factor_assertion"]) \
                    | set(meta.get("legacy_subjects") or set())
                gpbase["entity_tags"] = {str(e.get("id")): list(e.get("behavior_tags") or [])
                                         for e in base.get("entities") or []
                                         if isinstance(e, dict) and str(e.get("id")) in migrated}
                gpbase["legacy_entity_fields"] = {
                    str(e.get("id")): {k: copy.deepcopy(e[k]) for k in LEGACY_DEP_ENTITY_KEYS if k in e}
                    for e in base.get("entities") or []
                    if isinstance(e, dict) and str(e.get("id")) in set(meta.get("legacy_subjects") or set())}
                gpbase["structure"] = copy.deepcopy(base.get("structure"))
                gpbase["equif_relations"] = [copy.deepcopy(r) for r in base.get("relations") or []
                                             if isinstance(r, dict) and r.get("type") == "EQUIV_FOR"]
                gpbase.pop("relations", None)
                egraph["digest"] = proof_graph_digest(egraph)
                attachments = graph.get("attachments") or []
                if attachments:
                    if not isinstance(attachments, list):
                        errors.append("attachments_malformed")
                    else:
                        tmp_snapshot = project_snapshot_from_graph(base, egraph)
                        tmp_snapshot["proof_binding"] = copy.deepcopy(snapshot.get("proof_binding") or {})
                        tmp_snapshot["proof_binding"]["proof_graph_digest"] = egraph.get("digest")
                        tmp_snapshot = settle_snapshot_proof(
                            tmp_snapshot, revoked_roots=sorted(revoked_r),
                            revoked_groups=sorted(revoked_g),
                            extra_groups=copy.deepcopy(attachments), replace=True,
                            allow_revoked_attachments=True)
                        egraph = tmp_snapshot.get("proof_graph") or {}
                if egraph.get("digest") != graph.get("digest"):
                    diff_keys = []
                    for key in sorted(set(egraph) | set(graph)):
                        if key == "digest":
                            continue
                        if egraph.get(key) != graph.get(key):
                            diff_keys.append(key)
                    errors.append("proof_graph_rebuild_mismatch:" + ",".join(diff_keys[:5]))
            except Exception as exc:
                errors.append("proof_graph_rebuild_exception:%s:%s" % (type(exc).__name__, str(exc)[:100]))
    return list(dict.fromkeys(errors))


_QUICK_VALIDATION_CACHE: Dict[str, Tuple[str, ...]] = {}
_QUICK_VALIDATION_ORDER: List[str] = []


def _quick_validation_fingerprint(snapshot: Any) -> str:
    if not isinstance(snapshot, dict):
        return "not-object"
    graph = snapshot.get("proof_graph")
    payload = {
        "analysis_version": snapshot.get("analysis_version"),
        "id": snapshot.get("id"),
        "source_hash": snapshot.get("source_hash"),
        "graph_actual_digest": proof_graph_digest(graph) if isinstance(graph, dict) else None,
        "binding": snapshot.get("proof_binding") if isinstance(snapshot.get("proof_binding"), dict) else None,
        "markers": snapshot.get("proof_validation_errors"),
        "material_digest": proof_material_digest(snapshot),
    }
    return _sha_json(payload)


def proof_snapshot_validation_errors(snapshot: Any, *, deep: bool = True) -> List[str]:
    """Public validator with a bounded quick-validation cache.

    Deep validation (save/activate/rebuild) always recomputes.  Quick read
    validation is cached by graph/binding identity plus every proof-bearing
    public projection field, so repeated search/query reads are cheap while a
    changed claim/tag/family/relation invalidates the cache key.
    """
    if deep:
        return _proof_snapshot_validation_uncached(snapshot, deep=True)
    key = _quick_validation_fingerprint(snapshot)
    cached = _QUICK_VALIDATION_CACHE.get(key)
    if cached is not None:
        return list(cached)
    errors = _proof_snapshot_validation_uncached(snapshot, deep=False)
    _QUICK_VALIDATION_CACHE[key] = tuple(errors)
    _QUICK_VALIDATION_ORDER.append(key)
    while len(_QUICK_VALIDATION_ORDER) > 96:
        old = _QUICK_VALIDATION_ORDER.pop(0)
        _QUICK_VALIDATION_CACHE.pop(old, None)
    return list(errors)


__all__ = ["RULE_REGISTRY", "GRAPH_SCHEMA", "BINDING_SCHEMA", "finalize_proof",
           "settle_snapshot_proof", "revoke_snapshot_proof", "add_proof_group", "proof_view",
           "proof_graph_digest", "verify_reverse_indexes", "project_snapshot_from_graph",
           "proof_snapshot_validation_errors"]
