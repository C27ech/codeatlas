"""Real Python-frontend storage evidence for ordinary integer object fields.

Drives the existing evaluator once per alias condition and publishes:
- conditional return statements grounded in actual branch return results;
- per-field read observations with actual provider write operations/states;
- canonical state/read registries used by publication validation.

Older snapshots without the additive block remain readable.  No default field
value is invented for an uninitialised read.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from .engine import analyze_entry, OBJ


def _field_id(path: str, owner: Optional[str], field: Optional[str]) -> Optional[str]:
    if not owner or not field:
        return None
    return "field:%s:%s.%s" % (path, owner, field)


def _op_for(snapshot: Dict[str, Any], path: str, function: str, line: Any, col: Any,
            kind: str) -> Optional[str]:
    try:
        ln, cl = int(line), int(col)
    except (TypeError, ValueError):
        return None
    for op in snapshot.get("operations") or []:
        if (op.get("kind") == kind and op.get("function") == function
                and op.get("path") == path and op.get("line") == ln and op.get("col") == cl):
            return str(op.get("id"))
    # Fall back to matching path/function/line/kind only if unique (requested col
    # is not present in older synthetic operations).
    cands = [str(op.get("id")) for op in snapshot.get("operations") or []
             if op.get("kind") == kind and op.get("function") == function
             and op.get("path") == path and op.get("line") == ln]
    return cands[0] if len(cands) == 1 else None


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


def _is_plain_number(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _extract_branches(snapshot: Dict[str, Any], fn_name: str, path: str,
                      result: Dict[str, Any], guard: str,
                      multi: bool, ops=None) -> Dict[str, List[Dict[str, Any]]]:
    """Return field_id -> branches for one analysis entry run.

    All reads in the entry's inlined trace belong to this analysis context,
    including reads performed by helpers.  The entry identity is carried on
    every branch/state/read identity so two callers of one helper never share
    a state definition."""
    trace = result.get("field_trace") or []
    reads_meta = list(result.get("reads") or [])
    if not trace:
        return {}
    if ops is None:
        ops = {str(o.get('id')): o for o in snapshot.get('operations') or [] if isinstance(o, dict)}
    reads = [(i, e) for i, e in enumerate(trace) if e.get("kind") == "read"]
    if not reads:
        return {}
    writes = [(i, e) for i, e in enumerate(trace) if e.get("kind") == "write"]
    unknowns = [i for i, e in enumerate(trace) if e.get("kind") == "unknown"]
    entry_id = "fn:%s:%s" % (path, fn_name)
    by_field: Dict[str, List[Dict[str, Any]]] = {}
    for ridx, rv in reads:
        loc = str(rv.get("location") or "")
        ev_path = str(rv.get("path") or path)
        line, col = rv.get("line"), rv.get("col")
        read_caller = str(rv.get("caller") or fn_name)
        rmeta = next((m for m in reads_meta if m.get("line") == line and m.get("col") == col
                      and m.get("loc_key", loc) == loc
                      and m.get("caller") == read_caller), None)
        if rmeta is None:
            rmeta = next((m for m in reads_meta if m.get("line") == line and m.get("col") == col
                          and m.get("loc_key", loc) == loc), None)
        field_id = ((rmeta or {}).get("field_entity")
                    or _field_id(path, rv.get("owner_type"), rv.get("field")))
        if not field_id:
            continue
        returned = (rmeta or {}).get("returned_value", rv.get("value"))
        storage = (rmeta or {}).get("storage_value")
        read_op = _op_for(snapshot, ev_path, read_caller, line, col, "read")
        rop = ops.get(str(read_op)) if read_op else None
        read_ok = bool(rop is not None and rop.get("kind") == "read"
                       and rop.get("field_entity") == field_id
                       and rop.get("path") == path
                       and rop.get("line") == line and rop.get("col") == col)
        branch_guard = guard
        if not multi and read_ok:
            branch_guard = guard
        base_common = {
            "guard": branch_guard, "condition": branch_guard,
            "read_line": line, "read_col": col,
            "object_id": rv.get("object_id"), "location": loc,
            "field_id": field_id, "storage_value": storage,
            "return_value": result.get("result"),
            "entry_id": entry_id,
            "context_id": "ctx:%s:%s:%s" % (path, fn_name, branch_guard),
            "assumption_refs": list(result.get("assumptions") or []),
        }
        if not read_ok:
            # The read happens through a different module/type declaration than
            # the entry's field.  Same spelling is not proof of type identity:
            # retain a local unmodelled branch with a diagnostic, never a
            # confident provider or a build-wide failure.
            branch = dict(base_common)
            branch.update({
                "value": None, "provider_line": None, "provider_col": None,
                "provider_op": None, "provider_event": None, "provider_state": None,
                "read_op": None, "read_result": None, "read_value": returned,
                "unmodeled": True, "gaps": ["cross_file_type_identity"],
                "historical_read_op": read_op,
                "basis": "unsupported_context", "coverage": "partial",
            })
            by_field.setdefault(str(field_id), []).append(branch)
            continue
        read_seq = rv.get("read_seq")
        read_token = "value:%s:%s:%s:read:%s:%s:%s:%s" % (
            path, fn_name, guard if multi else "single", read_seq, line, col, read_caller)
        prev = [(wi, wv) for wi, wv in writes if wi < ridx and str(wv.get("location")) == loc]
        provider = prev[-1][1] if prev else None
        provider_idx = prev[-1][0] if prev else None
        barrier_after = (provider_idx is not None
                         and any(uk > provider_idx for uk in unknowns if uk < ridx))
        no_provider_unknown = provider is None and any(uk < ridx for uk in unknowns)
        provider_meta = None
        if provider is not None:
            p_path = str(provider.get("path") or ev_path)
            p_caller = str(provider.get("caller") or fn_name)
            provider_op = _op_for(snapshot, p_path, p_caller, provider.get("line"),
                                  provider.get("col"), "write")
            wop = ops.get(str(provider_op)) if provider_op else None
            provider_meta = (p_path, p_caller, provider_op, wop,
                             bool(wop is not None and wop.get("kind") == "write"
                                  and wop.get("field_entity") == field_id
                                  and wop.get("path") == path
                                  and wop.get("line") == provider.get("line")
                                  and wop.get("col") == provider.get("col")))
        if provider is not None and not barrier_after and provider_meta[4]:
            p_path, p_caller, provider_op, _wop, _ok = provider_meta
            p_value = _num_or_text(provider.get("value"))
            state_token = "state:%s:%s:%s:%s:%s:%s:%s" % (
                path, fn_name, guard if multi else "single", provider_idx, p_caller, loc, fn_name)
            branch = dict(base_common)
            branch.update({
                "value": p_value,
                "provider_line": provider.get("line"),
                "provider_col": provider.get("col"),
                "provider_op": provider_op,
                "provider_event": {
                    "entry_id": entry_id,
                    "event_seq": provider_idx,
                    "line": provider.get("line"), "col": provider.get("col"),
                    "path": p_path, "location": loc,
                    "object_id": provider.get("object_id"),
                    "value": p_value,
                    "post_write_version": provider.get("post_write_version"),
                    "writer_entry_id": "fn:%s:%s" % (p_path, p_caller),
                },
                "provider_state": state_token,
                "read_op": read_op, "read_result": read_token,
                "read_value": returned,
                "guard_ids": ["guard:%s:%s" % (path, guard)],
                "basis": "pre_store_value", "coverage": "closed", "gaps": [],
            })
        else:
            historical = None
            if provider is not None and provider_meta is not None:
                p_path, p_caller, provider_op, _wop, _ok = provider_meta
                historical = {
                    "provider_op": provider_op,
                    "provider_line": provider.get("line"),
                    "provider_col": provider.get("col"),
                    "provider_event_seq": provider_idx,
                    "value": _num_or_text(provider.get("value")),
                    "writer_entry_id": "fn:%s:%s" % (p_path, p_caller),
                }
            gaps = []
            unmodeled = False
            if provider is not None and not provider_meta[4]:
                gaps.append("cross_file_type_identity")
                unmodeled = True
            elif provider is not None:
                gaps.append("unknown_call_may_modify_field")
            else:
                gaps.append("entry_state_unknown")
                if no_provider_unknown:
                    gaps.append("unknown_call_before_read")
            out_guard = branch_guard
            if not multi and provider is None:
                out_guard = "symbolic_or_unknown"
            elif not multi and barrier_after:
                out_guard = "unknown_effect"
            elif not multi and unmodeled:
                out_guard = "unknown_effect"
            branch = dict(base_common)
            branch.update({
                "guard": out_guard, "condition": out_guard,
                "value": None,
                "provider_line": None, "provider_col": None, "provider_op": None,
                "provider_event": None, "provider_state": None,
                "historical_provider": historical,
                "read_op": read_op, "read_result": read_token,
                "read_value": returned,
                "context_id": "ctx:%s:%s:%s" % (path, fn_name, out_guard),
                "guard_ids": (["guard:%s:%s" % (path, out_guard)]
                              if out_guard not in ("symbolic_or_unknown", "unknown_effect") else []),
                "unmodeled": unmodeled,
                "entry": "symbolic_or_unknown",
                "basis": ("captured_read" if provider is not None else "entry_symbolic"),
                "coverage": "partial", "gaps": gaps,
            })
        by_field.setdefault(str(field_id), []).append(branch)
    return by_field

def _conditional_claims(snapshot: Dict[str, Any], fn_id: str, fn_name: str, path: str,
                        pair: Tuple[str, str], same_r: Any, distinct_r: Any,
                        assumption: Optional[Dict[str, Any]] = None) -> None:
    claims = snapshot.setdefault("claims", [])
    old = [c for c in claims if c.get("subject") == fn_id and c.get("predicate") == "normal_return"]
    template = old[0] if old else None
    claims[:] = [c for c in claims if not (c.get("subject") == fn_id and c.get("predicate") == "normal_return")]
    entries = []
    if assumption is not None:
        entries = [("assumed", assumption.get("assumption") or "assumption",
                    same_r if assumption.get("assumption") == "same_object" else distinct_r,
                    [assumption])]
    else:
        entries = [("same_object", "same_object", same_r,
                    [{"entry_id": "fn:%s:%s" % (path, fn_name), "assumption": "same_object",
                      "params": list(pair), "scope": {"snapshot": snapshot.get("id"), "path": path}}]),
                   ("distinct_objects", "distinct_objects", distinct_r,
                    [{"entry_id": "fn:%s:%s" % (path, fn_name), "assumption": "distinct_objects",
                      "params": list(pair), "scope": {"snapshot": snapshot.get("id"), "path": path}}])]
    for tag, guard, value, assumptions in entries:
        if value is None:
            continue
        base = dict(template or {})
        cid = "claim:normal:%s:%s:%s" % (fn_id, guard, tag)
        base.update({
            "id": cid, "subject": fn_id, "subject_type": "function",
            "predicate": "normal_return", "predicate_label": "条件正常返回值",
            "value": value, "summary": "条件返回 %s（%s；仅在具备对应别名/假设条件时成立）" % (value, guard),
            "strength": "conditional", "strength_label": "条件成立", "quantifier": "all",
            "coverage": "partial", "lifecycle": "active",
            "guard_ids": ["guard:%s:%s" % (path, guard)],
            "scope": {"entry": fn_name, "guard_ids": ["guard:%s:%s" % (path, guard)],
                      "alias_condition": guard},
            "observables": ["normal_return"], "basis": "rule",
            "assumptions": ["alias(%s,%s) == %s" % (pair[0], pair[1], guard)],
            "unknowns": [], "assertions": [], "counterexamples": [],
        })
        if not base.get("evidence"):
            base["evidence"] = [{"kind": "rule", "ref": "storage-evaluator-1",
                                 "label": "逐别名分支求值返回结果"}]
        claims.append(base)


def _drop_normal_claims(snapshot: Dict[str, Any], fn_id: str) -> None:
    claims = snapshot.setdefault("claims", [])
    claims[:] = [c for c in claims
                 if not (c.get("subject") == fn_id and c.get("predicate") == "normal_return")]


def _conservative_entity(snapshot: Dict[str, Any], ent: Dict[str, Any], fn_id: str,
                         reason: str) -> None:
    _drop_normal_claims(snapshot, fn_id)
    ent["result"] = None
    ent["status"] = "partial"
    ent.pop("condition", None)
    ent["summary"] = "部分结果：%s；不发布无条件返回数值或全称证明。" % reason
    unknowns = list(ent.get("unknowns") or [])
    item = {"kind": "alias_context", "message": reason}
    if item not in unknowns:
        unknowns.append(item)
    ent["unknowns"] = unknowns


def build_storage_evidence(snapshot: Dict[str, Any], source_programs: List[Dict[str, Any]],
                           alias_assumptions: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Evaluate real Python entries under alias conditions and publish consistent
    branch evidence.  Entry identity, conditions and real write events are kept
    distinct; helper call traces remain attached to the analysis entry."""
    alias_assumptions = alias_assumptions or {}
    op_index = {str(o.get('id')): o for o in snapshot.get('operations') or [] if isinstance(o, dict)}
    entries: List[Dict[str, Any]] = []
    by_entry: Dict[str, List[int]] = {}
    by_field: Dict[str, List[int]] = {}
    assumptions_used: List[Dict[str, Any]] = []
    states: Dict[str, Dict[str, Any]] = {}
    read_results: Dict[str, Dict[str, Any]] = {}
    fn_entities = {e.get("id"): e for e in snapshot.get("entities") or []
                   if e.get("kind") == "function"}
    funcs: List[Tuple[Dict[str, Any], Any, str, str, Any]] = []
    for sp in source_programs:
        program = sp.get("program")
        path = sp.get("path") or getattr(program, "path", "")
        if program is None:
            continue
        # Storage/alias evidence is the Python value-provider protocol; C struct
        # pointers and other languages keep their own (unknown/conservative)
        # semantics and must not be evaluated through Python alias assumptions.
        if getattr(program, "language", "python") != "python":
            continue
        for name, fn in program.functions.items():
            funcs.append((sp, program, path, name, fn))
    # A bare short name matching several source units is ambiguous; never
    # broadcast an explicit assumption to both.  Canonical fn:path:name works.
    for key in alias_assumptions:
        skey = str(key)
        if ":" in skey:
            continue
        hits = [x for x in funcs if x[3] == skey]
        if len(hits) > 1:
            raise ValueError("别名假设短名 %s 在多个文件/函数间存在歧义（歧义）；请使用规范 ID fn:path:name"
                             % skey)
    for _sp, program, path, name, fn in funcs:
        obj_params = [p for p in fn.params if p.kind == OBJ]
        if not obj_params:
            continue
        fn_id = "fn:%s:%s" % (path, name)
        field_types = [p.type_name for p in obj_params if p.type_name]
        if not field_types:
            continue
        pair = None
        if len(obj_params) == 2 and obj_params[0].type_name == obj_params[1].type_name:
            pair = (obj_params[0].name, obj_params[1].name)
        explicit = None
        for key in (name, fn_id):
            if key in alias_assumptions:
                explicit = alias_assumptions[key]
                break
        runs: List[Tuple[str, Optional[Dict[Any, str]], Optional[Dict[str, Any]]]] = []
        if explicit is not None:
            if isinstance(explicit, dict) and pair:
                kind = explicit.get(",".join(pair), explicit.get(tuple(pair), ""))
            else:
                kind = explicit if isinstance(explicit, str) else ""
            assume = {"entry_id": fn_id, "assumption": kind,
                      "params": list(pair or ()),
                      "scope": {"entry_id": fn_id, "snapshot": snapshot.get("id"), "path": path}}
            if kind in ("distinct", "distinct_objects", "separate"):
                runs = [("distinct_objects", {pair: "distinct"} if pair else None, assume)]
            elif kind in ("same", "same_object"):
                runs = [("same_object", {pair: "same"} if pair else None, assume)]
            else:
                runs = []
            if runs:
                assumptions_used.append(assume)
        elif pair:
            runs = [("same_object", {pair: "same"}, None),
                    ("distinct_objects", None, None)]
        else:
            runs = [("same_object", None, None)]
        field_branches: Dict[str, List[Dict[str, Any]]] = {}
        branch_results: List[Dict[str, Any]] = []
        assumption_for_entry: Optional[Dict[str, Any]] = None
        for guard, constraints, assume in runs:
            try:
                res = analyze_entry(program, name, alias_constraints=constraints,
                                    assertions_enabled=bool(snapshot.get("assertions_enabled", True)))
            except Exception as error:
                branch_results.append({"guard": guard, "result": None,
                                       "status": "analysis_error", "error": str(error)[:200],
                                       "assumptions": []})
                continue
            if assume is not None:
                assumption_for_entry = assume
            branch_results.append({"guard": guard, "result": res.get("result"),
                                   "status": res.get("status"),
                                   "assumptions": list(res.get("assumptions") or [])})
            grouped = _extract_branches(snapshot, name, path, res, guard, bool(pair), op_index)
            for fid, bs in grouped.items():
                field_branches.setdefault(fid, []).extend(bs)
        entry_unmodeled = any(b.get("unmodeled") for bs in field_branches.values() for b in bs)
        # Register canonical state/read definitions (independent of copies).
        for fid, bs in field_branches.items():
            for b in bs:
                if b.get("provider_state"):
                    state_rec = {
                        "entry_id": b["entry_id"], "guard": b["guard"],
                        "location": b.get("location"), "field_id": fid,
                        "provider_op": b.get("provider_op"),
                        "provider_line": b.get("provider_line"),
                        "provider_col": b.get("provider_col"),
                        "provider_event": b.get("provider_event"),
                        "value": b.get("value"),
                    }
                    old_rec = states.get(b["provider_state"])
                    if old_rec is not None and old_rec != state_rec:
                        raise ValueError("状态身份碰撞：不同定义共用 %s" % b["provider_state"])
                    states[b["provider_state"]] = state_rec
                if b.get("read_result"):
                    read_rec = {
                        "entry_id": b["entry_id"], "guard": b["guard"],
                        "field_id": fid, "read_op": b.get("read_op"),
                        "read_line": b.get("read_line"), "read_col": b.get("read_col"),
                        "location": b.get("location"),
                        "provider_state": b.get("provider_state"),
                        "value": b.get("value"),
                    }
                    old_read = read_results.get(b["read_result"])
                    if old_read is not None and old_read != read_rec:
                        raise ValueError("读取结果身份碰撞：不同定义共用 %s" % b["read_result"])
                    read_results[b["read_result"]] = read_rec
        for fid, bs in sorted(field_branches.items()):
            entry = {
                "entry_id": fn_id, "function": name, "path": path,
                "field_id": fid, "params": [p.name for p in fn.params],
                "object_params": [{"name": p.name, "type": p.type_name} for p in obj_params],
                "branches": bs,
                "branch_results": branch_results,
                "assumptions": [a for a in assumptions_used if a.get("entry_id") == fn_id],
                "conservative": bool(entry_unmodeled or len(obj_params) > 2),
                "rule": "storage-evaluator-1",
            }
            idx = len(entries)
            entries.append(entry)
            by_entry.setdefault(fn_id, []).append(idx)
            by_field.setdefault(fid, []).append(idx)
        ent = fn_entities.get(fn_id)
        if ent is None:
            continue
        # Cross-file type identity gaps or >2 object parameters are conservative:
        # remove unconditional numeric claims, keep diagnostic evidence.
        if entry_unmodeled:
            _conservative_entity(snapshot, ent, fn_id,
                                 "跨文件同名类型缺少身份等价证据，相关访问保留未决")
            continue
        if len(obj_params) > 2:
            _conservative_entity(snapshot, ent, fn_id,
                                 "三个及以上对象参数存在未建模别名组合，撤销无条件数值证明")
            continue
        if pair and branch_results:
            by_guard = {b["guard"]: b.get("result") for b in branch_results}
            same_r = by_guard.get("same_object")
            distinct_r = by_guard.get("distinct_objects")
            if assumption_for_entry is not None:
                kind = assumption_for_entry.get("assumption")
                chosen = same_r if kind == "same_object" else distinct_r
                if chosen is None:
                    _conservative_entity(snapshot, ent, fn_id,
                                         "显式假设分支未产生确定返回结果")
                    continue
                ent["result"] = chosen
                ent["status"] = "conditional"
                ent["summary"] = "在显式别名假设 %s 下返回 %s；默认视图不采用该假设。" % (kind, chosen)
                ent["condition"] = "alias(%s,%s) == %s" % (pair[0], pair[1], kind)
                _conditional_claims(snapshot, fn_id, name, path, pair,
                                    same_r if same_r is not None else chosen,
                                    distinct_r if distinct_r is not None else chosen,
                                    assumption=assumption_for_entry)
            elif same_r is None or distinct_r is None:
                _conditional_claims(snapshot, fn_id, name, path, pair, same_r, distinct_r)
                ent["result"] = None
                ent["status"] = "partial"
                ent.pop("condition", None)
                ent["summary"] = "存在未决别名分支；只保留可行分支的条件记录，不发布无条件数值。"
            elif same_r == distinct_r:
                ent["result"] = same_r
                ent.pop("condition", None)
                # Builder's default run is the distinct branch, so its closed
                # normal_return claim already carries this same value.
            else:
                ent["result"] = "if(alias(%s,%s),%s,%s)" % (
                    pair[0], pair[1], same_r, distinct_r)
                ent["status"] = "conditional"
                ent["condition"] = "alias(%s,%s)" % pair
                ent["summary"] = (
                    "条件返回 if(alias(%s,%s), %s, %s)；同址与分离假设下结果不同或含未知入口值，"
                    "无别名前提时不能发布为无条件单一数值。" % (pair[0], pair[1], same_r, distinct_r))
                _conditional_claims(snapshot, fn_id, name, path, pair, same_r, distinct_r)
        elif pair and not branch_results:
            _conservative_entity(snapshot, ent, fn_id, "别名分支求值未产生结果")
    return {"schema": "storage-evidence-1", "status": "recorded",
            "entries": entries, "by_entry": by_entry, "by_field": by_field,
            "assumptions": assumptions_used,
            "states": states, "read_results": read_results,
            "note": "真实 Python 入口逐别名分支求值；函数返回值仅由分支返回结果决定；provider 指向实际写操作/写后状态；分析入口/上下文条件纳入状态与读取身份；无初始契约读取保留 symbolic_or_unknown；跨文件同名类型与多对象参数保守未决。"}

def validate_storage_evidence(snapshot: Dict[str, Any]) -> List[str]:
    """Validate root storage evidence and every usage/packet copy against canonical
    state definitions and real operation endpoints."""
    errors: List[str] = []
    se = snapshot.get("storage_evidence")
    if not isinstance(se, dict):
        return ["missing storage_evidence block"]
    ents = {str(e.get("id")): e for e in snapshot.get("entities") or [] if isinstance(e, dict)}
    ops = {str(o.get("id")): o for o in snapshot.get("operations") or [] if isinstance(o, dict)}
    states = se.get("states") if isinstance(se.get("states"), dict) else {}
    reads = se.get("read_results") if isinstance(se.get("read_results"), dict) else {}
    entries = se.get("entries") if isinstance(se.get("entries"), list) else []
    if not isinstance(se.get("states"), dict) or not isinstance(se.get("read_results"), dict):
        errors.append("storage_evidence missing canonical states/read_results registry")
    view = {"states": se.get("states"), "read_results": se.get("read_results")}
    canonical: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            errors.append("storage_evidence entry #%d not object" % idx); continue
        eid = str(entry.get("entry_id") or "")
        fid = str(entry.get("field_id") or "")
        path = str(entry.get("path") or "")
        if eid not in ents or ents[eid].get("kind") != "function":
            errors.append("storage_evidence entry #%d missing function %s" % (idx, eid))
        if fid not in ents or ents[fid].get("kind") != "field":
            errors.append("storage_evidence entry #%d missing field %s" % (idx, fid))
        elif ents[fid].get("path") != path:
            errors.append("storage_evidence entry #%d field path mismatch" % idx)
        canonical[(eid, fid)] = entry
        if not isinstance(entry.get("branches"), list):
            errors.append("storage_evidence entry %s missing branches" % eid)
            continue
        for bi, b in enumerate(entry.get("branches") or []):
            where = "storage_evidence[%s/%s#%d]" % (eid, fid, bi)
            if not isinstance(b, dict):
                errors.append(where + " not object"); continue
            if b.get("field_id") != fid:
                errors.append(where + " field_id mismatch")
            # Read endpoint and canonical read-result identity.
            rop = b.get("read_op")
            op = ops.get(str(rop))
            if not rop or op is None or op.get("kind") != "read":
                errors.append(where + " read_op missing/wrong-kind")
            else:
                if (op.get("path") != path or op.get("line") != b.get("read_line")
                        or op.get("col") != b.get("read_col")):
                    errors.append(where + " read endpoint path/line/col mismatch")
                if op.get("field_entity") != fid:
                    errors.append(where + " read operation field mismatch")
            unmodeled_branch = bool(b.get("unmodeled")) or "cross_file_type_identity" in (b.get("gaps") or [])
            if b.get("read_result") is None and unmodeled_branch:
                rr = None
            else:
                rr = reads.get(str(b.get("read_result")))
                if rr is None:
                    errors.append(where + " read_result not in canonical registry")
            if rr is not None:
                for k, bk in (("guard", "guard"), ("field_id", "field_id"),
                              ("read_op", "read_op"), ("read_line", "read_line"),
                              ("read_col", "read_col"), ("location", "location")):
                    if rr.get(k) != b.get(bk):
                        errors.append(where + " read-result registry mismatch: %s" % k)
                        break
            pstate = b.get("provider_state")
            pop = b.get("provider_op")
            if pop is not None:
                wop = ops.get(str(pop))
                if wop is None or wop.get("kind") != "write":
                    errors.append(where + " provider_op missing or not a write")
                else:
                    if (wop.get("path") != path or wop.get("line") != b.get("provider_line")
                            or wop.get("col") != b.get("provider_col")):
                        errors.append(where + " provider endpoint mismatch")
                    if wop.get("field_entity") != fid:
                        errors.append(where + " provider field mismatch")
                    _opv = str(wop.get("value"))
                    _opnv = str(wop.get("new_value"))
                    if _opv.lstrip("-").isdigit() and _opnv.lstrip("-").isdigit():
                        if _opv != str(b.get("value")) or _opnv != str(b.get("value")):
                            errors.append(where + " provider value diverges from real write operation")
                        if b.get("storage_value") is not None and str(b.get("storage_value")) != _opv:
                            errors.append(where + " storage_value diverges from real write operation")
                st = states.get(str(pstate))
                if st is None:
                    errors.append(where + " provider_state not in canonical registry")
                else:
                    for k in ("guard", "field_id", "location", "provider_op", "provider_line",
                              "provider_col", "provider_event", "value"):
                        if st.get(k) != b.get(k):
                            errors.append(where + " canonical state mismatch: %s" % k)
                            break
                    if st.get("entry_id") != eid:
                        errors.append(where + " canonical state entry mismatch")
                if b.get("value") is None:
                    errors.append(where + " confident provider branch has no value")
            else:
                if pstate is not None:
                    errors.append(where + " provider_state without provider_op")
                if b.get("coverage") == "closed":
                    errors.append(where + " branch without provider cannot be closed")
                if b.get("historical_provider") is not None:
                    h = b["historical_provider"]
                    hop = ops.get(str(h.get("provider_op")))
                    if hop is None or hop.get("kind") != "write":
                        errors.append(where + " historical provider op invalid")
                    if h.get("provider_line") != (hop or {}).get("line"):
                        errors.append(where + " historical provider line mismatch")
            if not b.get("gaps") and (pop is None):
                errors.append(where + " unknown/blocked branch lacks gap reason")
    # by_field/by_entry indexes agree with entries and actual entities.
    bf = se.get("by_field") if isinstance(se.get("by_field"), dict) else {}
    be = se.get("by_entry") if isinstance(se.get("by_entry"), dict) else {}
    rebuilt_bf: Dict[str, List[int]] = {}
    rebuilt_be: Dict[str, List[int]] = {}
    for idx, (eid, fid) in enumerate(canonical):
        rebuilt_bf.setdefault(fid, []).append(idx)
        rebuilt_be.setdefault(eid, []).append(idx)
    if {k: list(v) for k, v in bf.items()} != rebuilt_bf:
        errors.append("storage_evidence.by_field index mismatch")
    if {k: list(v) for k, v in be.items()} != rebuilt_be:
        errors.append("storage_evidence.by_entry index mismatch")
    # Usage copies and packet copies must equal the canonical per-field entries.
    prep = snapshot.get("preprocess") if isinstance(snapshot.get("preprocess"), dict) else {}
    def expected_for(fid: str) -> List[Dict[str, Any]]:
        return [canonical[(e.get("entry_id"), fid)] for e in entries if e.get("field_id") == fid]
    for sid, u in (prep.get("usage") or {}).items():
        if not isinstance(u, dict) or u.get("subject_kind") != "field":
            continue
        got = u.get("storage_evidence") if isinstance(u.get("storage_evidence"), list) else []
        want = expected_for(sid) if sid in ents else []
        if got != want:
            errors.append("usage[%s].storage_evidence diverges from canonical field entries" % sid)
    for fid, pk in (prep.get("packets") or {}).items():
        if not isinstance(pk, dict) or "storage_evidence" not in pk:
            continue
        got = pk.get("storage_evidence") if isinstance(pk.get("storage_evidence"), list) else []
        want = expected_for(fid) if fid in ents else []
        if got != want:
            errors.append("packets[%s].storage_evidence diverges from canonical field entries" % fid)
    return errors
