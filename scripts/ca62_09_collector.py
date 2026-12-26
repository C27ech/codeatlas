#!/usr/bin/env python3
"""CA62-09 independent product collector.

Reads ONLY the answer-free inputs09 JSONL.  For each distinct source it builds
one real snapshot, saves it to a temporary SQLite database, reopens it, and
evaluates the product's own structured pre-store conditions under that row's
concrete before/params values.  It never executes the analysed source and never
computes max(0, old-d) or any oracle answer itself.

Candidate JSONL rows contain exactly: id, non_increasing, strict_decrease.
A boolean is emitted only when a validated product claim with a complete typed
condition and a feasible normal path is available for that concrete input;
otherwise the value is null (missing/abstained/uninterpretable).
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from codeatlas import conditions as C
from codeatlas.condition_audit import validate_call_event_graph, validate_claim_conditions, validate_snapshot_conditions
from codeatlas.pipeline import build_snapshot
from codeatlas.search import search_snapshot
from codeatlas.store import Store

PREDICATES = ("non_increasing", "strict_decrease")
TEMPORAL_PREDICATES = PREDICATES + ("entry_exit_non_increasing", "entry_exit_strict_decrease")


def _canonical(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def _read_rows(path: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    seen = set()
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict):
            raise ValueError("%s:%d row is not an object" % (path, lineno))
        rid = row.get("id")
        if not isinstance(rid, str) or not rid or rid in seen:
            raise ValueError("%s:%d missing/duplicate id" % (path, lineno))
        seen.add(rid)
        if not isinstance(row.get("source"), str) or not row.get("source"):
            raise ValueError("%s:%d missing source" % (path, lineno))
        for key in ("before", "params"):
            if not isinstance(row.get(key), dict):
                raise ValueError("%s:%d missing %s map" % (path, lineno, key))
        rows.append(row)
    return rows


def _group_key(row: Dict[str, Any]) -> Tuple[str, str, str, bool]:
    return (str(row.get("path") or "calc.py"), str(row.get("entry") or ""),
            row["source"], bool(row.get("assertions_enabled", True)))


def _source_file(root: Path, path: str) -> Path:
    relative = Path(path)
    if relative.is_absolute() or ".." in relative.parts or not relative.name:
        raise ValueError("a project-relative source path is required")
    return root / relative


def _build_group(key: Tuple[str, str, str, bool]) -> Dict[str, Any]:
    path, entry, source, enabled = key
    digest = _canonical({"path": path, "entry": entry, "source": source,
                         "assertions_enabled": enabled})
    with tempfile.TemporaryDirectory(prefix="ca62-09-") as td:
        root = Path(td) / "project"
        root.mkdir()
        target = _source_file(root, path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source, encoding="utf-8")
        snap = build_snapshot(root, mode="full", snapshot_id="ca62-09-" + digest[:10], seq=1,
                              assertions_enabled=enabled)
        db = Path(td) / "review.sqlite3"
        Store(db, root).save_snapshot(snap)
        reopened = Store(db, root).get_snapshot_raw()
        if reopened is None:
            raise RuntimeError("saved snapshot could not be reopened")
    # Fields relevant to the collector's evidence and reopen comparison.
    def projected(s: Dict[str, Any]) -> Dict[str, Any]:
        return {k: s.get(k) for k in ("id", "path", "entry", "claims", "condition_assumptions",
                                      "call_events", "operations", "entities", "field_traces",
                                      "temporal_bases", "assertions_enabled")}
    build_shape = projected({"id": snap.get("id"), "path": path, "entry": entry,
                             "claims": snap.get("claims"), "condition_assumptions": snap.get("condition_assumptions"),
                             "call_events": snap.get("call_events"),
                             "operations": snap.get("operations"), "entities": snap.get("entities"),
                             "field_traces": snap.get("field_traces"), "temporal_bases": snap.get("temporal_bases"),
                             "assertions_enabled": snap.get("assertions_enabled")})
    reopen_shape = projected(reopened)
    reopen_shape["path"] = path
    reopen_shape["entry"] = entry
    q = "写入前严格下降"
    search_build = [(r.get("title"), r.get("strength"), r.get("id"))
                    for r in search_snapshot(snap, q).get("results") or []]
    search_reopen = [(r.get("title"), r.get("strength"), r.get("id"))
                     for r in search_snapshot(reopened, q).get("results") or []]
    condition_errors = validate_snapshot_conditions(reopened)
    if condition_errors:
        raise RuntimeError("structured condition validation failed: " + "; ".join(condition_errors[:4]))
    return {"snapshot": reopened, "build_digest": _canonical(build_shape),
            "reopen_digest": _canonical(reopen_shape),
            "build_reopen_equal": _canonical(build_shape) == _canonical(reopen_shape),
            "search_build": search_build, "search_reopen": search_reopen,
            "search_stable": search_build == search_reopen, "source_sha256": hashlib.sha256(
                source.encode("utf-8")).hexdigest()}


def _normalize_field_map(raw: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(raw)
    for key, value in raw.items():
        if isinstance(key, str) and ":" in key:
            out.setdefault(key.replace(":", ".", 1), value)
        if isinstance(key, str) and "." in key:
            out.setdefault(key.replace(".", ":", 1), value)
    return out


def _collect_bindings(node: Any, out: Dict[str, Dict[str, Any]]) -> None:
    if isinstance(node, dict):
        if node.get("node") == "ref" and isinstance(node.get("binding"), dict):
            b = node["binding"]
            if b.get("id"):
                out[str(b["id"])] = b
        for value in node.values():
            _collect_bindings(value, out)
    elif isinstance(node, list):
        for value in node:
            _collect_bindings(value, out)


def _eval_value_term(term: Dict[str, Any], row: Dict[str, Any]) -> Any:
    """Evaluate only a small typed value term recovered from a direct write.

    This evaluates constants/params/unary-minus/add/sub/mul.  It never evaluates
    source strings, calls, max/min/clamp formulas, or the F02 expression.
    """
    if not isinstance(term, dict):
        raise ValueError("provider_term_invalid")
    node = term.get("node")
    if node == "const":
        value = term.get("value")
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("provider_const_not_integer")
        return value
    if node == "ref":
        binding = term.get("binding") or {}
        if binding.get("kind") != "param":
            raise ValueError("provider_ref_not_parameter")
        name = binding.get("name")
        if name not in row.get("params", {}):
            raise KeyError("provider_parameter_missing:%s" % name)
        val = row["params"][name]
        if isinstance(val, bool) or not isinstance(val, int):
            raise ValueError("provider_parameter_not_integer")
        return val
    if node == "unary":
        arg = _eval_value_term(term.get("arg"), row)
        if term.get("op") == "-":
            return -arg
        raise ValueError("provider_unary_unsupported")
    if node == "binary":
        op = term.get("op")
        a = _eval_value_term(term.get("left"), row)
        b = _eval_value_term(term.get("right"), row)
        if op == "+": return a + b
        if op == "-": return a - b
        if op == "*": return a * b
        raise ValueError("provider_binary_unsupported")
    raise ValueError("provider_term_node_unsupported")


def _providers_for_path(claim_sc: Dict[str, Any], pm: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    providers: Dict[str, Dict[str, Any]] = {}
    for provider in (claim_sc.get("prewrite_provider"), pm.get("prewrite_provider")):
        if isinstance(provider, dict):
            bid = provider.get("read_binding_id")
            if bid:
                # The path model's own provider has priority; never replace a
                # path-specific value with the primary/top-level provider.
                if provider is pm.get("prewrite_provider") or str(bid) not in providers:
                    providers[str(bid)] = provider
    return providers


def _binding_value(binding: Dict[str, Any], row: Dict[str, Any],
                   providers: Dict[str, Dict[str, Any]]) -> Tuple[Any, Dict[str, Any]]:
    kind = binding.get("kind")
    if kind == "param":
        name = binding.get("name")
        if name not in row.get("params", {}):
            raise KeyError("parameter value missing: %s" % name)
        return row["params"][name], {"kind": "param", "name": name}
    if kind == "field_read":
        bid = str(binding.get("id") or "")
        provider = providers.get(bid)
        if not isinstance(provider, dict):
            raise ValueError("field_read_no_path_value_provider")
        if provider.get("schema") != "ca62-prewrite-provider-1":
            raise ValueError("provider_schema_invalid")
        if provider.get("read_binding_id") != bid:
            raise ValueError("provider_binding_id_mismatch")
        for key in ("entry", "location", "field", "owner_type", "object_id",
                    "read_seq", "read_version"):
            if key in provider and provider.get(key) != binding.get(key):
                raise ValueError("provider_binding_meta_mismatch:%s" % key)
        if provider.get("status") != "resolved":
            raise ValueError("provider_unresolved:%s" % provider.get("reason"))
        pkind = provider.get("kind")
        if pkind == "entry_field":
            values = _normalize_field_map(row.get("before") or {})
            for key in (binding.get("location"), binding.get("display")):
                if key in values:
                    return values[key], {"kind": "entry_field", "location": binding.get("location"),
                                         "provider_reason": provider.get("reason"),
                                         "read_binding_id": bid,
                                         "read_seq": binding.get("read_seq"),
                                         "read_version": binding.get("read_version")}
            raise KeyError("entry field value missing for binding %s" % binding.get("location"))
        if pkind == "write":
            term = provider.get("value_term")
            if not isinstance(term, dict):
                raise ValueError("provider_value_term_missing")
            value = _eval_value_term(term, row)
            pw = provider.get("provider_write") or {}
            return value, {"kind": "write", "value_kind": provider.get("value_kind"),
                           "provider_event_id": provider.get("write_event_id"),
                           "write_line": pw.get("line"), "write_col": pw.get("col"),
                           "value_term": term, "value_text": pw.get("value_text"),
                           "read_binding_id": bid,
                           "read_seq": binding.get("read_seq"),
                           "read_version": binding.get("read_version")}
        raise ValueError("provider_kind_unsupported:%s" % pkind)
    raise KeyError("unsupported binding kind %s" % kind)


def _resolve_condition_bindings(conditions: Sequence[Any], row: Dict[str, Any],
                                 providers: Dict[str, Dict[str, Any]]):
    bindings: Dict[str, Dict[str, Any]] = {}
    for cond in conditions:
        _collect_bindings(cond, bindings)
    concrete: Dict[str, Any] = {}
    metas: Dict[str, Dict[str, Any]] = {}
    first_error: Optional[Exception] = None
    for bid, binding in bindings.items():
        try:
            concrete[bid], metas[bid] = _binding_value(binding, row, providers)
        except Exception as exc:
            if first_error is None:
                first_error = exc
    return bindings, concrete, metas, first_error


def _select_claim(snapshot: Dict[str, Any], row: Dict[str, Any], predicate: str) -> Optional[Dict[str, Any]]:
    entry = str(row.get("entry") or "")
    path = str(row.get("path") or "calc.py")
    fn_id = "fn:%s:%s" % (path, entry)
    fn = next((e for e in snapshot.get("entities") or []
               if isinstance(e, dict) and e.get("kind") == "function" and e.get("id") == fn_id), None)
    if fn is None:
        return None
    ops = {str(o.get("id")): o for o in snapshot.get("operations") or [] if isinstance(o, dict)}
    before_norm = _normalize_field_map(row["before"])
    candidates: List[Dict[str, Any]] = []
    for claim in snapshot.get("claims") or []:
        if not isinstance(claim, dict) or claim.get("predicate") != predicate:
            continue
        scope = claim.get("scope") if isinstance(claim.get("scope"), dict) else {}
        if scope.get("entry") != entry:
            continue
        if scope.get("comparison_basis") != "pre_store_value":
            continue
        op = ops.get(str(claim.get("subject") or ""))
        if not op or op.get("kind") != "write" or op.get("entity_id") != fn_id:
            continue
        loc = (op.get("location") or {}).get("key") if isinstance(op.get("location"), dict) else None
        display = op.get("display")
        if loc not in before_norm and display not in before_norm:
            continue
        if not isinstance(claim.get("structured_condition"), dict):
            continue
        candidates.append(claim)
    if len(candidates) != 1:
        return None
    claim = candidates[0]
    errors = validate_claim_conditions(claim, snapshot)
    if errors:
        raise ValueError("claim structured condition failed audit: %s: %s" % (claim.get("id"), errors[:3]))
    return claim


def _call_instances_for_claim(claim: Dict[str, Any], snapshot: Dict[str, Any],
                               bindings: Dict[str, Dict[str, Any]]) -> List[str]:
    sc = claim.get("structured_condition") or {}
    events = {str(e.get("id")): e for e in snapshot.get("call_events") or []
              if isinstance(e, dict) and e.get("id")}
    ids = set()
    for a in sc.get("path_assumptions") or []:
        if isinstance(a, dict):
            if a.get("call_event_id"):
                ids.add(str(a["call_event_id"]))
            if str(a.get("call_instance") or "").startswith("callinvoke:"):
                ids.add(str(a["call_instance"]))
    for pm in sc.get("path_models") or []:
        for a in pm.get("path_assumptions") or []:
            if isinstance(a, dict):
                if a.get("call_event_id"):
                    ids.add(str(a["call_event_id"]))
                if str(a.get("call_instance") or "").startswith("callinvoke:"):
                    ids.add(str(a["call_instance"]))
    for b in bindings.values():
        if b.get("call_event_id"):
            ids.add(str(b["call_event_id"]))
    return sorted(i for i in ids if i in events)


def _evaluate_claim(claim: Dict[str, Any], snapshot: Dict[str, Any], row: Dict[str, Any]) -> Dict[str, Any]:
    sc = claim["structured_condition"]
    full_fallback = sc["full"]
    path_models = sc.get("path_models") or [{
        "guards": [], "path_assumptions": sc.get("path_assumptions") or [],
        "full": full_fallback, "displayed": sc.get("displayed"),
        "premises_used": sc.get("premises_used") or [],
        "prewrite_provider": sc.get("prewrite_provider"),
    }]
    all_bindings: Dict[str, Dict[str, Any]] = {}
    all_meta: Dict[str, Dict[str, Any]] = {}
    path_results: List[Dict[str, Any]] = []
    for idx, pm in enumerate(path_models):
        full = pm.get("full") or full_fallback
        assumptions = pm.get("path_assumptions") or []
        providers = _providers_for_path(sc, pm)
        path_bindings: Dict[str, Dict[str, Any]] = {}
        path_meta: Dict[str, Dict[str, Any]] = {}
        # Evaluate assumptions first.  A concretely false assumption makes the
        # path infeasible even if another assumption is opaque/unavailable.
        assumption_details: List[Dict[str, Any]] = []
        known_false = False
        unknown_reason: Optional[str] = None
        for a in assumptions:
            cond = a.get("condition")
            bindings, concrete, metas, first_error = _resolve_condition_bindings([cond], row, providers)
            path_bindings.update(bindings); path_meta.update(metas)
            if first_error is not None:
                unknown_reason = type(first_error).__name__ + ":" + str(first_error)[:100]
                assumption_details.append({"assumption_id": a.get("id"), "source": a.get("source"),
                                           "raw": a.get("raw"), "condition_id": cond.get("id") if isinstance(cond, dict) else None,
                                           "value": None, "status": "unresolved",
                                           "error": type(first_error).__name__})
                continue
            try:
                lookup = lambda bid: concrete[bid]
                val = bool(C.evaluate_condition(cond, lookup))
            except Exception as exc:
                unknown_reason = type(exc).__name__ + ":" + str(exc)[:100]
                assumption_details.append({"assumption_id": a.get("id"), "source": a.get("source"),
                                           "raw": a.get("raw"), "condition_id": cond.get("id") if isinstance(cond, dict) else None,
                                           "value": None, "status": "unresolved",
                                           "error": type(exc).__name__})
                continue
            assumption_details.append({"assumption_id": a.get("id"), "source": a.get("source"),
                                       "raw": a.get("raw"), "condition_id": cond.get("id"),
                                       "value": val, "status": "passed" if val else "failed"})
            if not val:
                known_false = True
        path_result: Dict[str, Any] = {
            "path_index": idx, "guards": pm.get("guards") or [],
            "full_condition_id": full.get("id"),
            "prewrite_provider": pm.get("prewrite_provider") if isinstance(pm.get("prewrite_provider"), (dict, type(None))) else None,
            "assumptions": assumption_details,
        }
        if known_false:
            path_result.update({"feasible": False, "status": "infeasible",
                                "value": None, "error": None})
        elif unknown_reason is not None:
            path_result.update({"feasible": None, "status": "unresolved",
                                "value": None, "error": "assumption_unresolved:" + unknown_reason})
        else:
            # Feasible path: resolve the full condition's own typed bindings
            # and its own pre-write provider.  Bindings from a sibling path
            # are never substituted here.
            fb, concrete, metas, first_error = _resolve_condition_bindings([full], row, providers)
            path_bindings.update(fb); path_meta.update(metas)
            if first_error is not None:
                path_result.update({"feasible": True, "status": "unresolved",
                                    "value": None,
                                    "error": "binding_unresolved:" + type(first_error).__name__ + ":" + str(first_error)[:100]})
            else:
                try:
                    lookup = lambda bid: concrete[bid]
                    value = bool(C.evaluate_condition(full, lookup))
                    path_result.update({"feasible": True, "status": "resolved",
                                        "value": value, "error": None})
                except Exception as exc:
                    path_result.update({"feasible": True, "status": "unresolved",
                                        "value": None,
                                        "error": "condition_unresolved:" + type(exc).__name__ + ":" + str(exc)[:100]})
            path_result["binding_values"] = {
                bid: {"kind": path_bindings[bid].get("kind"),
                      "name": path_bindings[bid].get("name"),
                      "location": path_bindings[bid].get("location"),
                      "read_seq": path_bindings[bid].get("read_seq"),
                      "read_version": path_bindings[bid].get("read_version"),
                      "value": path_meta[bid].get("value", path_meta.get(bid, {}).get("value")) if isinstance(path_meta.get(bid), dict) and "value" in path_meta.get(bid, {}) else None,
                      "provider": path_meta.get(bid)}
                for bid in sorted(path_bindings)
            }
            # Fill concrete values after all bindings were resolved.
            for bid in path_result["binding_values"]:
                try:
                    path_result["binding_values"][bid]["value"], _ = _binding_value(
                        path_bindings[bid], row, providers)
                except Exception:
                    pass
        path_results.append(path_result)
        all_bindings.update(path_bindings)
        all_meta.update(path_meta)
    feasible_resolved = [p for p in path_results if p["status"] == "resolved"]
    unresolved_paths = [p for p in path_results if p["status"] == "unresolved"]
    value: Optional[bool] = None
    error: Optional[str] = None
    if unresolved_paths:
        error = str(unresolved_paths[0].get("error") or "path_unresolved")
    elif not feasible_resolved:
        error = "no_feasible_typed_path"
    else:
        values = {bool(p["value"]) for p in feasible_resolved}
        if len(values) != 1:
            error = "conflicting_feasible_path_values"
        else:
            value = next(iter(values))
    op = next(o for o in snapshot.get("operations") or []
              if isinstance(o, dict) and o.get("id") == claim.get("subject"))
    loc = (op.get("location") or {}).get("key") if isinstance(op.get("location"), dict) else None
    events = []
    for entry in (snapshot.get("field_traces") or {}).get(op.get("entity_id"), []) or []:
        if isinstance(entry, dict) and entry.get("location") == loc:
            events.append({k: entry.get(k) for k in ("seq", "kind", "caller", "line", "col",
                                                     "event_id", "read_seq", "read_version",
                                                     "pre_write_version", "post_write_version",
                                                     "value", "old_value", "new_value")})
    bindings_for_calls = dict(all_bindings)
    call_instances = _call_instances_for_claim(claim, snapshot, bindings_for_calls)
    event_index = {str(e.get("id")): e for e in snapshot.get("call_events") or []
                   if isinstance(e, dict) and e.get("id")}
    return {
        "claim_id": claim.get("id"), "predicate": claim.get("predicate"),
        "claim_value": claim.get("value"), "strength": claim.get("strength"),
        "coverage": claim.get("coverage"), "comparison_basis": sc.get("basis"),
        "condition_schema": sc.get("schema"), "full_condition_id": full_fallback.get("id"),
        "displayed_condition_id": sc.get("displayed", {}).get("id"),
        "condition_ids": [r.get("condition", {}).get("id") for r in sc.get("requirements") or []],
        "used_assumptions": [r.get("id") for r in sc.get("premises_used") or []],
        "path_assumptions": [a.get("id") for a in sc.get("path_assumptions") or []],
        "call_instances": call_instances,
        "call_events": [event_index[cid] for cid in call_instances],
        "path_binding_values": [
            {"path_index": p["path_index"], "status": p["status"],
             "guards": p.get("guards"),
             "binding_values": p.get("binding_values") or {},
             "full_condition_id": p.get("full_condition_id")}
            for p in path_results
        ],
        "binding_values": {bid: {"kind": all_bindings[bid].get("kind"),
                                 "name": all_bindings[bid].get("name"),
                                 "location": all_bindings[bid].get("location"),
                                 "read_seq": all_bindings[bid].get("read_seq"),
                                 "read_version": all_bindings[bid].get("read_version"),
                                 "call_event_id": all_bindings[bid].get("call_event_id"),
                                 "value": all_meta.get(bid, {}).get("value") if isinstance(all_meta.get(bid), dict) and "value" in all_meta.get(bid, {}) else None,
                                 "provider": all_meta.get(bid)}
                             for bid in sorted(all_bindings)},
        "operation": {"id": op.get("id"), "location": loc, "line": op.get("line"),
                      "col": op.get("col"), "function": op.get("function"),
                      "path": op.get("path")},
        "field_events": events,
        "paths": path_results,
        "feasible_paths": sum(1 for p in path_results if p["status"] == "resolved"),
        "value": value, "error": error,
    }


def collect(input_path: Path) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    rows = _read_rows(input_path)
    groups: Dict[Tuple[str, str, str, bool], Dict[str, Any]] = {}
    for row in rows:
        key = _group_key(row)
        if key not in groups:
            groups[key] = _build_group(key)
    evidence_groups: Dict[str, Any] = {}
    for key, info in groups.items():
        path, entry, source, enabled = key
        snap = info["snapshot"]
        relevant_claims = [c for c in snap.get("claims") or [] if isinstance(c, dict)
                           and c.get("predicate") in TEMPORAL_PREDICATES
                           and (c.get("scope") or {}).get("entry") == entry]
        op_ids = {c.get("subject") for c in relevant_claims}
        relevant_ops = [o for o in snap.get("operations") or []
                        if isinstance(o, dict) and o.get("id") in op_ids]
        evidence_groups[_canonical({"path": path, "entry": entry, "source_sha": info["source_sha256"],
                                    "enabled": enabled})] = {
            "schema": "ca62-09-source-evidence-1", "path": path, "entry": entry,
            "source": snap.get("files", [{}])[0].get("content") if snap.get("files") else None,
            "source_sha256": info["source_sha256"], "assertions_enabled": enabled,
            "snapshot_id": snap.get("id"), "analysis_version": snap.get("analysis_version"),
            "rules_version": snap.get("rules_version"), "build_digest": info["build_digest"],
            "reopen_digest": info["reopen_digest"], "build_reopen_equal": info["build_reopen_equal"],
            "search_build": info["search_build"], "search_reopen": info["search_reopen"],
            "search_stable": info["search_stable"],
            "condition_assumptions": snap.get("condition_assumptions") or [],
            "call_events": snap.get("call_events") or [],
            "claims": relevant_claims,
            "operations": relevant_ops,
            "field_traces_for_claims": {k: v for k, v in (snap.get("field_traces") or {}).items()
                                        if any(op.get("entity_id") == k for op in relevant_ops)},
        }
    answers: List[Dict[str, Any]] = []
    row_evidence: List[Dict[str, Any]] = []
    for row in rows:
        key = _group_key(row)
        info = groups[key]
        snap = info["snapshot"]
        ans: Dict[str, Any] = {"id": row["id"]}
        evrow: Dict[str, Any] = {"id": row["id"], "path": row.get("path"), "entry": row.get("entry"),
                                 "before": row["before"], "params": row["params"],
                                 "assertions_enabled": bool(row.get("assertions_enabled", True)),
                                 "source_group": _canonical({"path": key[0], "entry": key[1],
                                                             "source_sha": info["source_sha256"],
                                                             "enabled": key[3]}),
                                 "predicates": {}}
        for pred in PREDICATES:
            try:
                claim = _select_claim(snap, row, pred)
                if claim is None:
                    ans[pred] = None
                    evrow["predicates"][pred] = {"status": "no_claim_or_ambiguous", "value": None}
                    continue
                detail = _evaluate_claim(claim, snap, row)
                ans[pred] = detail["value"]
                evrow["predicates"][pred] = detail
            except Exception as exc:
                ans[pred] = None
                evrow["predicates"][pred] = {"status": "collector_rejected",
                                             "error": type(exc).__name__ + ":" + str(exc)[:120],
                                             "value": None}
        answers.append(ans)
        row_evidence.append(evrow)
    evidence = {
        "schema": "ca62-09-evidence-1", "inputs_sha256": hashlib.sha256(
            input_path.read_bytes()).hexdigest(), "rows": len(rows),
        "sources": len(groups), "groups": evidence_groups, "row_evaluations": row_evidence,
        "notes": [
            "Evaluation reads product claims after save/reopen; no max() or oracle truth is computed here.",
            "full condition is evaluated only when at least one typed path assumption set is feasible for the row.",
            "Display strings are never parsed; typed bindings and condition ids are validated before evaluation.",
        ],
    }
    return answers, evidence


def _fresh_condition_projection(source: str, path: str, entry: str, enabled: bool) -> Dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="ca62-09-validate-") as td:
        root = Path(td) / "project"
        root.mkdir()
        target = _source_file(root, path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source, encoding="utf-8")
        snap = build_snapshot(root, mode="full", snapshot_id="ca62-09-validate", seq=1,
                              assertions_enabled=enabled)
    claims = [c for c in snap.get("claims") or [] if isinstance(c, dict)
              and c.get("predicate") in TEMPORAL_PREDICATES
              and (c.get("scope") or {}).get("entry") == entry]
    return {"condition_assumptions": snap.get("condition_assumptions") or [],
            "call_events": snap.get("call_events") or [], "claims": claims}


def validate_evidence_document(doc: Any, *, deep_source: bool = True) -> List[str]:
    """Validate embedded claims and, by default, re-derive them from the source.

    Internal checks catch inconsistent ids, mutated bindings/scopes, bad
    coverage and missing branches.  The source-rooted pass catches a mutated
    condition that was given freshly hashed ids (for example changing ``-d``
    to ``d``) by rebuilding the snapshot from the embedded source and comparing
    the structured claims and typed assumptions.
    """
    errors: List[str] = []
    if not isinstance(doc, dict) or doc.get("schema") != "ca62-09-evidence-1":
        return ["evidence_schema_invalid"]
    groups = doc.get("groups")
    if not isinstance(groups, dict) or not groups:
        return ["evidence_groups_missing"]
    for gid, group in groups.items():
        if not isinstance(group, dict):
            errors.append("group_malformed:" + str(gid)); continue
        mini = {"condition_assumptions": group.get("condition_assumptions") or [],
                "call_events": group.get("call_events") or [],
                "operations": group.get("operations") or [],
                "claims": group.get("claims") or [],
                "entities": [], "field_traces": group.get("field_traces_for_claims") or {}}
        for claim in mini["claims"]:
            errs = validate_claim_conditions(claim, mini)
            if errs:
                errors.extend("%s:%s" % (claim.get("id"), e) for e in errs[:3])
        for err in validate_call_event_graph(mini):
            errors.append("%s:%s" % (gid, err))
        source = group.get("source")
        if deep_source and isinstance(source, str):
            if hashlib.sha256(source.encode("utf-8")).hexdigest() != group.get("source_sha256"):
                errors.append("group_source_sha_mismatch:" + str(gid))
                continue
            try:
                fresh = _fresh_condition_projection(source, str(group.get("path") or "calc.py"),
                                                    str(group.get("entry") or ""),
                                                    bool(group.get("assertions_enabled", True)))
            except Exception as exc:
                errors.append("group_source_reanalysis_failed:%s:%s" % (gid, type(exc).__name__))
                continue
            if _canonical(fresh["condition_assumptions"]) != _canonical(mini["condition_assumptions"]):
                errors.append("group_assumptions_differ_from_source:" + str(gid))
            if _canonical(fresh["claims"]) != _canonical(mini["claims"]):
                errors.append("group_claims_differ_from_source:" + str(gid))
            if _canonical(fresh.get("call_events") or []) != _canonical(mini["call_events"]):
                errors.append("group_call_events_differ_from_source:" + str(gid))
        elif deep_source:
            errors.append("group_source_missing_for_deep_validation:" + str(gid))
    # Validate every recorded row evaluation by re-evaluating the referenced
    # claim's typed path models/providers against the row's own concrete input.
    rows = doc.get("row_evaluations")
    if not isinstance(rows, list) or len(rows) != doc.get("rows"):
        errors.append("row_evaluations_shape_mismatch")
    elif isinstance(groups, dict):
        group_maps = {}
        claim_index = {}
        for gid, group in groups.items():
            gmap = {"condition_assumptions": group.get("condition_assumptions") or [],
                    "call_events": group.get("call_events") or [],
                    "operations": group.get("operations") or [],
                    "claims": group.get("claims") or [],
                    "entities": [], "field_traces": group.get("field_traces_for_claims") or {}}
            group_maps[str(gid)] = gmap
            for claim in gmap["claims"]:
                if isinstance(claim, dict):
                    claim_index[(str(gid), str(claim.get("id")))] = claim
        for row in rows:
            if not isinstance(row, dict):
                errors.append("row_evidence_malformed"); continue
            rid = row.get("id")
            preds = row.get("predicates") if isinstance(row.get("predicates"), dict) else {}
            gid = str(row.get("source_group"))
            if gid not in group_maps:
                errors.append("row_group_missing:%s" % rid)
            for pred in PREDICATES:
                if pred not in preds:
                    errors.append("row_predicate_missing:%s:%s" % (rid, pred)); continue
                detail = preds.get(pred)
                if not isinstance(detail, dict):
                    errors.append("row_predicate_malformed:%s:%s" % (rid, pred)); continue
                cid = detail.get("claim_id")
                if cid is None:
                    if detail.get("value") is not None:
                        errors.append("row_null_claim_value_present:%s:%s" % (rid, pred))
                    continue
                claim = claim_index.get((gid, str(cid)))
                if claim is None or claim.get("predicate") != pred:
                    errors.append("row_claim_ref_invalid:%s:%s" % (rid, pred)); continue
                sc = claim.get("structured_condition") or {}
                full = sc.get("full")
                if not isinstance(full, dict) or detail.get("full_condition_id") != full.get("id"):
                    errors.append("row_full_condition_id_mismatch:%s:%s" % (rid, pred)); continue
                try:
                    input_row = {"path": row.get("path"), "entry": row.get("entry"),
                                 "before": row.get("before") or {}, "params": row.get("params") or {},
                                 "assertions_enabled": row.get("assertions_enabled")}
                    recomputed = _evaluate_claim(claim, group_maps[gid], input_row)
                except Exception as exc:
                    errors.append("row_evaluation_unresolved:%s:%s:%s" % (rid, pred, type(exc).__name__)); continue
                if detail.get("value") != recomputed.get("value"):
                    errors.append("row_value_mismatch:%s:%s" % (rid, pred))
                if detail.get("feasible_paths") != recomputed.get("feasible_paths"):
                    errors.append("row_path_feasibility_mismatch:%s:%s" % (rid, pred))
                if detail.get("call_instances") != recomputed.get("call_instances"):
                    errors.append("row_call_instances_mismatch:%s:%s" % (rid, pred))
                stored_paths = detail.get("paths") or []
                new_paths = recomputed.get("paths") or []
                if len(stored_paths) != len(new_paths):
                    errors.append("row_path_model_count_mismatch:%s:%s" % (rid, pred))
                else:
                    for sp, np in zip(stored_paths, new_paths):
                        if sp.get("status") != np.get("status") or sp.get("value") != np.get("value") \
                                or sp.get("full_condition_id") != np.get("full_condition_id"):
                            errors.append("row_path_result_mismatch:%s:%s" % (rid, pred)); break
    return errors

def verify_input_evidence(doc: Any, input_path: Path) -> List[str]:
    """Replay the declared input independently of the supplied evidence."""
    if not isinstance(doc, dict) or doc.get("inputs_sha256") != hashlib.sha256(input_path.read_bytes()).hexdigest():
        return ["input_digest_mismatch"]
    _, replay = collect(input_path)
    errors = ["replay_mismatch:" + key for key in sorted(set(doc) | set(replay))
              if key not in doc or key not in replay or _canonical(doc[key]) != _canonical(replay[key])]
    return errors or validate_evidence_document(doc)


def main(argv: Any = None) -> int:
    ap = argparse.ArgumentParser(description="CA62-09 independent product condition collector")
    ap.add_argument("--input", type=Path, required=True)
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--evidence", type=Path,
                    help="optional structured evidence JSON path (validated before/after writing)")
    ap.add_argument("--validate-evidence", type=Path,
                    help="validate an existing evidence JSON document and exit")
    args = ap.parse_args(argv)
    try:
        if args.validate_evidence:
            doc = json.loads(args.validate_evidence.read_text(encoding="utf-8"))
            errs = verify_input_evidence(doc, args.input)
            print(json.dumps({"status": "pass" if not errs else "reject", "errors": errs[:20]},
                             ensure_ascii=False))
            return 0 if not errs else 1
        answers, evidence = collect(args.input)
        errs = validate_evidence_document(evidence)
        if errs:
            raise ValueError("evidence validation failed: " + "; ".join(errs[:5]))
        args.output.write_text("".join(
            json.dumps({"id": r["id"], "non_increasing": r["non_increasing"],
                        "strict_decrease": r["strict_decrease"]}, ensure_ascii=False,
                       separators=(",", ":")) + "\n" for r in answers), encoding="utf-8")
        if args.evidence:
            args.evidence.write_text(json.dumps(evidence, ensure_ascii=False, indent=1) + "\n",
                                     encoding="utf-8")
    except (OSError, ValueError, KeyError, RuntimeError, json.JSONDecodeError) as exc:
        print("ca62_09_collector: %s" % exc, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
