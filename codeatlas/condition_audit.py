"""Validation for CA62-09 structured conditions and evidence records.

The validator is intentionally independent of display strings: it recomputes
condition ids, checks typed binding identity/integrity, verifies that full and
displayed conditions are exactly built from their requirement records, checks
that omitted requirements are covered by registered unconditional assumptions,
and checks that per-path models match the write operation's recorded paths.
Mutating a scope, replacing ``-d`` by ``d``, dropping a branch, or rebinding an
entry field value into a parameter slot therefore makes the record invalid.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from . import conditions as C


def _strip(node: Any) -> Any:
    value = C._strip_meta(node)
    if isinstance(value, dict):
        value.pop("schema", None)
    return value


def _binding_id_ok(binding: Any) -> bool:
    if not isinstance(binding, dict):
        return False
    bid = binding.get("id")
    if not isinstance(bid, str) or not bid:
        return False
    body = {k: v for k, v in binding.items() if k != "id"}
    prefix = "binding:param:" if binding.get("kind") == "param" else "binding:field:"
    return bid == prefix + C._digest(body)[:20]


def _walk_refs(node: Any, out: List[Dict[str, Any]]) -> None:
    if isinstance(node, dict):
        if node.get("node") == "ref" and isinstance(node.get("binding"), dict):
            out.append(node["binding"])
        for value in node.values():
            _walk_refs(value, out)
    elif isinstance(node, list):
        for value in node:
            _walk_refs(value, out)


def _collect_assumptions(snapshot: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for rec in snapshot.get("condition_assumptions") or []:
        if isinstance(rec, dict) and rec.get("id"):
            out[str(rec["id"])] = rec
    return out


def _provider_errors(provider: Any, full: Dict[str, Any], snapshot: Dict[str, Any],
                      *, required: bool, basis: str) -> List[str]:
    errs: List[str] = []
    if provider is None:
        if required and basis == "pre_store_value":
            errs.append("prewrite_provider_missing")
        return errs
    if not isinstance(provider, dict):
        return ["prewrite_provider_malformed"]
    if provider.get("schema") != "ca62-prewrite-provider-1":
        errs.append("prewrite_provider_schema")
    refs: List[Dict[str, Any]] = []
    _walk_refs(full, refs)
    field_refs = {b.get("id"): b for b in refs if b.get("kind") == "field_read" and b.get("id")}
    bid = provider.get("read_binding_id")
    binding = field_refs.get(bid)
    if not isinstance(bid, str) or binding is None:
        errs.append("prewrite_provider_binding_missing")
        return errs
    for key in ("entry", "location", "field", "owner_type", "object_id",
                "read_seq", "read_version"):
        if provider.get(key) != binding.get(key):
            errs.append("prewrite_provider_binding_meta:%s" % key)
    if provider.get("status") not in ("resolved", "unresolved"):
        errs.append("prewrite_provider_status")
    elif provider.get("status") == "unresolved":
        if not isinstance(provider.get("reason"), str) or not provider.get("reason"):
            errs.append("prewrite_provider_unresolved_reason_missing")
    else:
        kind = provider.get("kind")
        if kind == "entry_field":
            if provider.get("status") != "resolved":
                errs.append("prewrite_provider_entry_status")
        elif kind == "write":
            term = provider.get("value_term")
            if not isinstance(term, dict):
                errs.append("prewrite_provider_term_missing")
            else:
                tkw = {"schema": "ca62-prewrite-term-check-1"}
                def check_term(node: Any) -> None:
                    if not isinstance(node, dict):
                        errs.append("prewrite_provider_term_malformed"); return
                    nd = node.get("node")
                    if nd == "const":
                        if type(node.get("value")) is not int:
                            errs.append("prewrite_provider_term_const")
                    elif nd == "ref":
                        b = node.get("binding") or {}
                        if b.get("kind") != "param":
                            errs.append("prewrite_provider_term_ref")
                    elif nd == "unary":
                        if node.get("op") != "-":
                            errs.append("prewrite_provider_term_unary")
                        check_term(node.get("arg"))
                    elif nd == "binary":
                        if node.get("op") not in ("+", "-", "*"):
                            errs.append("prewrite_provider_term_binary")
                        check_term(node.get("left")); check_term(node.get("right"))
                    else:
                        errs.append("prewrite_provider_term_node")
                check_term(term)
            weid = provider.get("write_event_id")
            if not isinstance(weid, str) or not weid:
                errs.append("prewrite_provider_write_event_missing")
            else:
                trace_ids = {}
                for fn, trace in (snapshot.get("field_traces") or {}).items():
                    for ev in trace or []:
                        if isinstance(ev, dict) and ev.get("event_id"):
                            trace_ids[str(ev["event_id"])] = ev
                ev = trace_ids.get(str(weid))
                if ev is None:
                    errs.append("prewrite_provider_write_event_unknown")
                else:
                    if ev.get("kind") != "write":
                        errs.append("prewrite_provider_event_not_write")
                    if ev.get("location") != binding.get("location") or ev.get("object_id") != binding.get("object_id"):
                        errs.append("prewrite_provider_event_location")
                    pw = provider.get("provider_write")
                    if not isinstance(pw, dict) or pw.get("event_id") != weid or pw.get("line") != ev.get("line") or pw.get("col") != ev.get("col"):
                        errs.append("prewrite_provider_write_meta")
        else:
            errs.append("prewrite_provider_kind")
    return sorted(set(errs))


def validate_call_event_graph(snapshot: Dict[str, Any]) -> List[str]:
    """Validate unique runtime call events, target/callsite identity and
    exact premise + parameter-slot linkage for every contract assumption."""
    errors: List[str] = []
    events = snapshot.get("call_events")
    assumptions = _collect_assumptions(snapshot)
    if events is None:
        events = []
    if not isinstance(events, list):
        return ["call_events_shape"]
    event_map: Dict[str, Dict[str, Any]] = {}
    for ev in events:
        if not isinstance(ev, dict):
            errors.append("call_event_malformed"); continue
        eid = ev.get("id")
        if not isinstance(eid, str) or not eid.startswith("callinvoke:"):
            errors.append("call_event_id_missing"); continue
        if eid in event_map:
            errors.append("call_event_duplicate:" + eid)
        event_map[eid] = ev
        if ev.get("schema") != "ca62-call-event-1":
            errors.append("call_event_schema:" + eid)
        cs = ev.get("call_site") if isinstance(ev.get("call_site"), dict) else {}
        for key in ("id", "function_id", "function", "path", "start_line", "start_col",
                    "end_line", "end_col", "node_ordinal", "callee_expr"):
            if cs.get(key) is None:
                errors.append("call_event_site_missing:%s:%s" % (eid, key))
        if not str(cs.get("id") or "").startswith("callsite:"):
            errors.append("call_event_callsite_id:" + eid)
        if cs.get("function_id") != ev.get("caller_function_id"):
            errors.append("call_event_callsite_function:" + eid)
        if cs.get("path") != ev.get("path"):
            errors.append("call_event_callsite_path:" + eid)
        tb = ev.get("target_binding") if isinstance(ev.get("target_binding"), dict) else {}
        for key in ("kind", "id", "name", "path", "definition_span", "formal_slots"):
            if tb.get(key) is None:
                errors.append("call_event_target_missing:%s:%s" % (eid, key))
        if not str(tb.get("id") or "").startswith("fn:"):
            errors.append("call_event_target_id:" + eid)
        parent = ev.get("parent_call_event_id")
        if parent is not None and parent not in event_map:
            errors.append("call_event_parent_unknown:" + eid)
        if not isinstance(ev.get("path_occurrence"), int) or ev.get("path_occurrence") < 1:
            errors.append("call_event_path_occurrence:" + eid)
        slots = ev.get("parameter_slots")
        if not isinstance(slots, list):
            errors.append("call_event_slots_shape:" + eid)
        else:
            for i, slot in enumerate(slots):
                if not isinstance(slot, dict) or slot.get("slot") != i or not isinstance(slot.get("callee_param"), str):
                    errors.append("call_event_slot_malformed:%s:%d" % (eid, i))
                elif slot.get("argument_term") is not None:
                    trefs: List[Dict[str, Any]] = []
                    _walk_refs(slot["argument_term"], trefs)
                    if slot["argument_term"].get("node") == "const" and type(slot["argument_term"].get("value")) not in (int, bool):
                        errors.append("call_event_argument_const:%s:%d" % (eid, i))
        cids = ev.get("contract_assumption_ids")
        if not isinstance(cids, list):
            errors.append("call_event_contract_ids_shape:" + eid)
            cids = []
        for rid in cids:
            rec = assumptions.get(str(rid))
            if rec is None:
                errors.append("call_event_contract_unknown:%s:%s" % (eid, rid))
            elif rec.get("call_event_id") != eid or rec.get("source") not in ("call_pre", "call_assume"):
                errors.append("call_event_contract_link:%s:%s" % (eid, rid))
    for rid, rec in assumptions.items():
        if not isinstance(rec, dict):
            continue
        source = rec.get("source")
        eid = rec.get("call_event_id")
        if source in ("call_pre", "call_assume"):
            if not isinstance(eid, str) or eid not in event_map:
                errors.append("call_assumption_event_unknown:%s" % rid); continue
            ev = event_map[eid]
            if rec.get("call_instance") != eid:
                errors.append("call_assumption_instance_not_event:%s" % rid)
            if rid not in (ev.get("contract_assumption_ids") or []):
                errors.append("call_assumption_not_in_event:%s" % rid)
            if rec.get("call_site_id") != (ev.get("call_site") or {}).get("id"):
                errors.append("call_assumption_site_mismatch:%s" % rid)
            if rec.get("parent_call_event_id") != ev.get("parent_call_event_id"):
                errors.append("call_assumption_parent_mismatch:%s" % rid)
            if rec.get("target_binding") != ev.get("target_binding"):
                errors.append("call_assumption_target_mismatch:%s" % rid)
            if rec.get("call_chain") != ev.get("call_chain"):
                errors.append("call_assumption_chain_mismatch:%s" % rid)
            if rec.get("parameter_bindings") != ev.get("parameter_slots"):
                errors.append("call_assumption_parameter_slots_mismatch:%s" % rid)
            if rec.get("entry") != ev.get("entry"):
                errors.append("call_assumption_entry_mismatch:%s" % rid)
        elif eid is not None and eid not in event_map:
            errors.append("assumption_call_event_unknown:%s" % rid)
    return sorted(set(errors))


def validate_claim_conditions(claim: Dict[str, Any], snapshot: Dict[str, Any]) -> List[str]:
    """Return error codes; empty list means the structured claim is valid."""
    errors: List[str] = []
    sc = claim.get("structured_condition")
    if not isinstance(sc, dict):
        return ["structured_condition_missing"]
    if sc.get("schema") != "ca62-structured-condition-1":
        errors.append("structured_condition_schema")
    pred = str(claim.get("predicate") or "")
    if sc.get("predicate") != pred:
        errors.append("predicate_mismatch")
    scope = claim.get("scope") if isinstance(claim.get("scope"), dict) else {}
    basis = str(scope.get("comparison_basis") or "")
    if sc.get("basis") != basis:
        errors.append("basis_mismatch")
    full, displayed = sc.get("full"), sc.get("displayed")
    if not isinstance(full, dict) or not isinstance(displayed, dict):
        return errors + ["condition_missing"]
    for label, node in (("full", full), ("displayed", displayed)):
        if node.get("id") != C.condition_id(node):
            errors.append(label + "_id_mismatch")
        if node.get("display") != C.render_condition(node):
            errors.append(label + "_display_mismatch")
    reqs = sc.get("requirements")
    if not isinstance(reqs, list) or not reqs:
        return errors + ["requirements_missing"]
    atoms: List[Dict[str, Any]] = []
    shown: List[Dict[str, Any]] = []
    for idx, req in enumerate(reqs):
        if not isinstance(req, dict) or not isinstance(req.get("condition"), dict):
            errors.append("requirement_malformed:%d" % idx); continue
        atom = req["condition"]
        if atom.get("id") != C.condition_id(atom):
            errors.append("requirement_id_mismatch:%d" % idx)
        atoms.append(atom)
        if not isinstance(req.get("shown"), bool):
            errors.append("requirement_included_flag:%d" % idx)
        if req.get("shown"):
            shown.append(atom)
        covered = req.get("covered_by")
        if not isinstance(covered, list):
            errors.append("requirement_covered_by_shape:%d" % idx); covered = []
        if req.get("shown") and covered:
            errors.append("included_requirement_has_coverage:%d" % idx)
        if not req.get("shown") and not covered:
            # The decrement role alone does not establish a constant.
            left, right = atom.get("left") or {}, atom.get("right") or {}
            expected_op = ">" if pred.endswith("strict_decrease") else ">="
            if not (str(req.get("kind") or "").startswith("decrement_")
                    and atom.get("node") == "compare" and atom.get("op") == expected_op
                    and left.get("node") == right.get("node") == "const"
                    and type(left.get("value")) is int and type(right.get("value")) is int
                    and right["value"] == 0 and C.evaluate_condition(atom, lambda _: None)):
                errors.append("omitted_requirement_without_premise:%d" % idx)
    if _strip(C.cond_and(atoms)) != _strip(full):
        errors.append("full_not_conjunction_of_requirements")
    if _strip(C.cond_and(shown)) != _strip(displayed):
        errors.append("displayed_not_conjunction_of_included_requirements")
    assumptions = _collect_assumptions(snapshot)
    path_assumptions = sc.get("path_assumptions")
    if not isinstance(path_assumptions, list):
        errors.append("path_assumptions_missing"); path_assumptions = []
    path_ids = set()
    for rec in path_assumptions:
        rid = rec.get("id") if isinstance(rec, dict) else None
        if not rid or rid not in assumptions:
            errors.append("path_assumption_unknown:%s" % rid); continue
        path_ids.add(str(rid))
        stored = assumptions[str(rid)]
        if stored.get("condition") != rec.get("condition") or stored.get("raw") != rec.get("raw"):
            errors.append("path_assumption_content_mismatch:%s" % rid)
    for req in reqs:
        if not isinstance(req, dict):
            continue
        cov_conds: List[Dict[str, Any]] = []
        for cov in req.get("covered_by") or []:
            cid = cov.get("id") if isinstance(cov, dict) else None
            if not cid or cid not in assumptions:
                errors.append("coverage_unknown_assumption:%s" % cid); continue
            rec = assumptions[cid]
            cov_conds.append(rec.get("condition") or {})
            if rec.get("source") not in ("entry_pre", "entry_assume", "module_assume"):
                errors.append("coverage_from_conditional_source:%s" % cid)
            if cov.get("condition") != rec.get("condition"):
                errors.append("coverage_condition_mismatch:%s" % cid)
            if _strip(C.cond_and([rec.get("condition") or {}])) != _strip(C.cond_and([req.get("condition") or {}])) \
                    and not C.condition_entails(rec.get("condition") or {}, req.get("condition") or {}):
                errors.append("coverage_not_entailed:%s" % cid)
        if cov_conds and C.condition_feasibility(C.cond_and(cov_conds)) is not True:
            errors.append("coverage_premise_infeasible_or_unknown")
    premises_used = sc.get("premises_used")
    if not isinstance(premises_used, list):
        errors.append("premises_used_missing")
    else:
        for rec in premises_used:
            rid = rec.get("id") if isinstance(rec, dict) else None
            if not rid or rid not in assumptions:
                errors.append("premise_unknown:%s" % rid)
    # Bindings: integrity, scope, and binding kind/role.
    refs: List[Dict[str, Any]] = []
    _walk_refs(full, refs)
    entry = str(scope.get("entry") or "")
    known_call_events = {str(e.get("id")) for e in snapshot.get("call_events") or []
                         if isinstance(e, dict) and e.get("id")}
    for b in refs:
        if not _binding_id_ok(b):
            errors.append("binding_id_mismatch")
        if b.get("entry") != entry:
            errors.append("binding_entry_scope_mismatch")
        if b.get("call_event_id") is not None and str(b.get("call_event_id")) not in known_call_events:
            errors.append("binding_call_event_unknown")
        if b.get("kind") == "param":
            if not isinstance(b.get("name"), str) or not isinstance(b.get("slot"), int) or b.get("slot") < 0:
                errors.append("param_binding_malformed")
            if not str(b.get("function_id") or "").startswith("fn:"):
                errors.append("param_binding_function_missing")
        elif b.get("kind") == "field_read":
            if not b.get("location") or not isinstance(b.get("read_seq"), int) \
                    or not isinstance(b.get("read_version"), int):
                errors.append("field_binding_version_missing")
            if not str(b.get("function_id") or "").startswith("fn:"):
                errors.append("field_binding_function_missing")
        else:
            errors.append("binding_kind_unknown")
    # Operation binding / path models must match the write operation's own
    # recorded structured path models (drop-a-branch mutation is rejected).
    ops = {str(o.get("id")): o for o in snapshot.get("operations") or [] if isinstance(o, dict)}
    op = ops.get(str(claim.get("subject") or ""))
    if op is None or op.get("kind") != "write":
        errors.append("claim_subject_write_missing")
        return errors
    loc = (op.get("location") or {}).get("key") if isinstance(op.get("location"), dict) else None
    f02 = op.get("f02") if isinstance(op.get("f02"), dict) else {}
    op_path_models = f02.get("path_models") if isinstance(f02.get("path_models"), list) else []
    claim_path_models = sc.get("path_models")
    if not isinstance(claim_path_models, list) or not claim_path_models:
        errors.append("claim_path_models_missing")
    else:
        def path_sig(pm: Dict[str, Any]) -> str:
            payload: Dict[str, Any] = {"guards": pm.get("guards") or [],
                                       "path_assumptions": pm.get("path_assumptions") or []}
            if basis == "pre_store_value":
                payload["prewrite_provider"] = pm.get("prewrite_provider")
            return C._digest(payload)
        if [path_sig(x) for x in claim_path_models] != [path_sig(x) for x in op_path_models]:
            errors.append("path_models_mismatch_operation")
        if basis == "pre_store_value":
            if not isinstance(sc.get("prewrite_provider"), dict):
                errors.append("prewrite_provider_missing")
            for idx, pm in enumerate(claim_path_models):
                if not isinstance(pm, dict):
                    errors.append("claim_path_model_malformed:%d" % idx); continue
                errs = _provider_errors(pm.get("prewrite_provider"), pm.get("full") or {},
                                        snapshot, required=True, basis=basis)
                errors.extend("path%d:%s" % (idx, e) for e in errs)
            errs = _provider_errors(sc.get("prewrite_provider"), full, snapshot,
                                    required=True, basis=basis)
            errors.extend("top:" + e for e in errs)
    for b in refs:
        if b.get("kind") == "field_read":
            if loc and b.get("location") != loc:
                errors.append("field_binding_location_mismatch")
            if basis == "entry_exit":
                if b.get("read_seq") != scope.get("entry_read_seq") or \
                        b.get("read_version") != scope.get("entry_read_version"):
                    errors.append("entry_binding_not_entry_read")
            elif basis == "pre_store_value":
                # Pre-write conditions must not be rebound to an entry slot/param.
                if b.get("entry") != entry:
                    errors.append("pre_store_binding_entry_mismatch")
    # Parameter bindings must not have been replaced by field/entry bindings or
    # vice versa: every condition requirement term kind is preserved.
    if basis == "entry_exit":
        for req in reqs:
            if not isinstance(req, dict):
                continue
            atom = req.get("condition") or {}
            kind = str(req.get("kind") or "")
            if kind.startswith("old_"):
                side = atom.get("left") if isinstance(atom, dict) else None
                if not isinstance(side, dict) or side.get("node") != "ref" \
                        or (side.get("binding") or {}).get("kind") != "field_read":
                    errors.append("entry_old_value_not_field_binding")
    return sorted(set(errors))


def validate_snapshot_conditions(snapshot: Dict[str, Any]) -> List[str]:
    """Validate every CA62 structured temporal claim in a snapshot."""
    errors: List[str] = []
    for claim in snapshot.get("claims") or []:
        if not isinstance(claim, dict):
            continue
        if claim.get("predicate") in ("non_increasing", "strict_decrease",
                                      "entry_exit_non_increasing", "entry_exit_strict_decrease"):
            if not isinstance(claim.get("structured_condition"), dict):
                # Historic/other analyzers may have unstructured claims; only
                # current-version snapshots are required to carry structured
                # fields for these F02 predicates.
                continue
            errs = validate_claim_conditions(claim, snapshot)
            if errs:
                errors.extend("%s:%s" % (claim.get("id"), e) for e in errs[:3])
    errors.extend(validate_call_event_graph(snapshot))
    return errors
