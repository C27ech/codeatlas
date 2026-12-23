"""Real Python-frontend storage evidence for ordinary integer object fields.

This adapter drives the existing Python evaluator on real source anchors, once
per alias condition, and publishes conditional values and their actual write
providers.  It never invents a default field value: read-only entry state stays
symbolic/unknown.  Frontend evidence is additive (`storage_evidence`) so older
snapshots remain readable without it.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from .engine import analyze_entry, OBJ


def _first_field_id(result: Dict[str, Any]) -> Optional[str]:
    for rec in result.get("reads") or []:
        if rec.get("field_entity"):
            return str(rec["field_entity"])
    for rec in result.get("writes") or []:
        if rec.get("field_entity"):
            return str(rec["field_entity"])
    return None


def _op_for(snapshot: Dict[str, Any], function: str, line: int, col: int, kind: str) -> Optional[str]:
    for op in snapshot.get("operations") or []:
        if (op.get("kind") == kind and op.get("function") == function
                and op.get("line") == line and op.get("col") == col):
            return str(op.get("id"))
    return None


def _num_or_text(text: Any) -> Any:
    if isinstance(text, bool) or text is None:
        return text
    if isinstance(text, (int, float)):
        return text
    raw = str(text)
    try:
        return int(raw)
    except ValueError:
        return raw


def _extract_branches(snapshot: Dict[str, Any], fn_name: str, path: str,
                      result: Dict[str, Any], guard: str) -> List[Dict[str, Any]]:
    trace = result.get("field_trace") or []
    reads_meta = [r for r in result.get("reads") or [] if r.get("caller") == fn_name]
    writes_meta = [r for r in result.get("writes") or [] if r.get("caller") == fn_name]
    if not trace:
        return []
    reads = [(i, e) for i, e in enumerate(trace) if e.get("kind") == "read" and e.get("caller") == fn_name]
    writes = [(i, e) for i, e in enumerate(trace) if e.get("kind") == "write" and e.get("caller") == fn_name]
    if not reads:
        return []
    # Evidence for every source read in this branch; the last read is the
    # return/exit observation used by the branch summary when it is the final read.
    out: List[Dict[str, Any]] = []
    for ridx, rv in reads:
        loc = rv.get("location")
        prev = [(wi, wv) for wi, wv in writes if wi < ridx and wv.get("location") == loc]
        rmeta = next((m for m in reads_meta if m.get("line") == rv.get("line")
                      and m.get("col") == rv.get("col") and m.get("loc_key", loc) == loc), None)
        returned = rmeta.get("returned_value") if rmeta else rv.get("value")
        storage = rmeta.get("storage_value") if rmeta else None
        provider = prev[-1][1] if prev else None
        provider_line = provider.get("line") if provider else None
        provider_col = provider.get("col") if provider else None
        provider_op = (_op_for(snapshot, fn_name, int(provider_line), int(provider_col or 1), "write")
                       if provider else None)
        read_op = _op_for(snapshot, fn_name, int(rv.get("line")), int(rv.get("col") or 1), "read")
        if provider is not None:
            # The branch value is the actual content written by the provider
            # (the read result identity above remains its own fresh version).
            value = _num_or_text(provider.get("value"))
            branch = {
                "guard": guard, "condition": guard,
                "value": value,
                "provider_line": provider_line,
                "provider_col": provider_col,
                "provider_op": provider_op,
                "provider_event": {"entry_id": result.get("entry_id") or "fn:%s:%s" % (path, fn_name),
                                   "event_seq": prev[-1][0], "line": provider_line,
                                   "location": loc, "object_id": provider.get("object_id"),
                                   "value": _num_or_text(provider.get("value")),
                                   "post_write_version": provider.get("post_write_version")},
                "provider_state": "state:%s:%s:%s" % (path, fn_name, prev[-1][0]),
                "read_line": rv.get("line"), "read_col": rv.get("col"),
                "read_op": read_op,
                "read_result": "value:%s:%s:read:%s" % (path, fn_name, rv.get("read_seq")),
                "read_value": returned,
                "object_id": rv.get("object_id"), "location": loc,
                "field_id": rmeta.get("field_entity") if rmeta else None,
                "storage_value": storage,
                "entry_id": "fn:%s:%s" % (path, fn_name),
                "context_id": "ctx:%s:%s:%s" % (path, fn_name, guard),
                "guard_ids": ["guard:%s:%s" % (path, guard)],
                "assumption_refs": list(result.get("assumptions") or []),
                "basis": "pre_store_value" if provider else "symbolic_or_unknown",
                "coverage": "closed" if provider else "partial",
                "gaps": [] if provider else ["entry_state_unknown"],
            }
        else:
            branch = {
                "guard": "symbolic_or_unknown", "condition": "symbolic_or_unknown",
                "value": None, "provider_line": None, "provider_col": None, "provider_op": None,
                "provider_event": None, "provider_state": None,
                "read_line": rv.get("line"), "read_col": rv.get("col"), "read_op": read_op,
                "read_result": "value:%s:%s:read:%s" % (path, fn_name, rv.get("read_seq")),
                "read_value": returned, "object_id": rv.get("object_id"), "location": loc,
                "field_id": rmeta.get("field_entity") if rmeta else None,
                "storage_value": storage, "entry": "symbolic_or_unknown",
                "entry_id": "fn:%s:%s" % (path, fn_name),
                "context_id": "ctx:%s:%s:entry" % (path, fn_name),
                "guard_ids": [], "assumption_refs": list(result.get("assumptions") or []),
                "basis": "entry_symbolic", "coverage": "partial",
                "gaps": ["entry_state_unknown", "no_field_contract"],
            }
        out.append(branch)
    return out


def build_storage_evidence(snapshot: Dict[str, Any], source_programs: List[Dict[str, Any]],
                           alias_assumptions: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Evaluate real Python entries under alias conditions and publish branch/provenance evidence."""
    alias_assumptions = alias_assumptions or {}
    entries: List[Dict[str, Any]] = []
    by_entry: Dict[str, List[int]] = {}
    by_field: Dict[str, List[int]] = {}
    assumptions_used: List[Dict[str, Any]] = []
    fn_entities = {e.get("id"): e for e in snapshot.get("entities") or []
                   if e.get("kind") == "function"}
    for sp in source_programs:
        program = sp.get("program")
        path = sp.get("path") or getattr(program, "path", "")
        if program is None:
            continue
        for name, fn in program.functions.items():
            obj_params = [p for p in fn.params if p.kind == OBJ]
            if not obj_params:
                continue
            fn_id = "fn:%s:%s" % (path, name)
            # Only ordinary declared object fields; methods/unknown signatures stay out.
            field_types = [p.type_name for p in obj_params if p.type_name]
            if not field_types:
                continue
            # Determine branch scenarios: two same-typed object params are
            # treated as an unresolved alias pair (both branches), unless an
            # explicit per-entry assumption was supplied.
            pair = None
            if len(obj_params) == 2 and obj_params[0].type_name == obj_params[1].type_name:
                pair = (obj_params[0].name, obj_params[1].name)
            explicit = None
            for key in (name, fn_id):
                if key in alias_assumptions:
                    explicit = alias_assumptions[key]
                    break
            if explicit is not None:
                # explicit may be "distinct_objects"/"same_object" or dict constraint.
                if isinstance(explicit, str):
                    kind = explicit
                elif isinstance(explicit, dict) and pair:
                    kind = explicit.get(",".join(pair), explicit.get(tuple(pair), ""))
                else:
                    kind = ""
                if kind in ("distinct", "distinct_objects", "separate"):
                    runs = [("distinct_objects", {pair: "distinct"} if pair else None)]
                    assumption = {"entry_id": fn_id, "assumption": "distinct_objects",
                                  "params": list(pair or ()), "scope": {"entry_id": fn_id,
                                  "snapshot": snapshot.get("id"), "path": path}}
                    assumptions_used.append(assumption)
                elif kind in ("same", "same_object"):
                    runs = [("same_object", {pair: "same"} if pair else None)]
                    assumption = {"entry_id": fn_id, "assumption": "same_object",
                                  "params": list(pair or ()), "scope": {"entry_id": fn_id,
                                  "snapshot": snapshot.get("id"), "path": path}}
                    assumptions_used.append(assumption)
                else:
                    runs = []
            elif pair:
                runs = [("same_object", {pair: "same"}), ("distinct_objects", None)]
            else:
                runs = [("same_object", None)]
            branches: List[Dict[str, Any]] = []
            branch_results: List[Dict[str, Any]] = []
            for guard, constraints in runs:
                try:
                    res = analyze_entry(program, name, alias_constraints=constraints)
                except Exception:
                    continue
                bs = _extract_branches(snapshot, name, path, res, guard)
                if not bs:
                    continue
                branches.extend(bs)
                branch_results.append({"guard": guard, "result": res.get("result"),
                                       "status": res.get("status"),
                                       "assumptions": list(res.get("assumptions") or [])})
            if not branches:
                continue
            field_id = next((b.get("field_id") for b in branches if b.get("field_id")), None)
            entry = {
                "entry_id": fn_id, "function": name, "path": path,
                "field_id": field_id, "params": [p.name for p in fn.params],
                "object_params": [{"name": p.name, "type": p.type_name} for p in obj_params],
                "branches": branches,
                "branch_results": branch_results,
                "assumptions": [a for a in assumptions_used if a.get("entry_id") == fn_id],
                "rule": "storage-evaluator-1",
            }
            idx = len(entries)
            entries.append(entry)
            by_entry.setdefault(fn_id, []).append(idx)
            if field_id:
                by_field.setdefault(field_id, []).append(idx)
            # Publish conditional return only when two branches differ in value;
            # equal values keep a single value while branch providers remain split.
            vals = [b.get("value") for b in branches if b.get("value") is not None]
            if pair and len(runs) > 1 and vals:
                if len({repr(v) for v in vals}) > 1:
                    expr = "if(alias(%s,%s), %s, %s)" % (pair[0], pair[1], vals[0], vals[1])
                    ent = fn_entities.get(fn_id)
                    if ent is not None:
                        ent["result"] = expr
                        ent["status"] = "conditional"
                        ent["condition"] = "alias(%s,%s)" % pair
                    entry["conditional_result"] = expr
                else:
                    ent = fn_entities.get(fn_id)
                    if ent is not None:
                        ent["result"] = str(vals[0])
    return {"schema": "storage-evidence-1", "status": "recorded",
            "entries": entries, "by_entry": by_entry, "by_field": by_field,
            "assumptions": assumptions_used,
            "note": "真实 Python 入口逐别名分支求值；provider 指向实际写操作/写后状态；无初始契约的读取保留 symbolic_or_unknown，不继承模型默认值。"}
