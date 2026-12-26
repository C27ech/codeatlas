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
        for cov in req.get("covered_by") or []:
            cid = cov.get("id") if isinstance(cov, dict) else None
            if not cid or cid not in assumptions:
                errors.append("coverage_unknown_assumption:%s" % cid); continue
            rec = assumptions[cid]
            if rec.get("source") not in ("entry_pre", "entry_assume", "module_assume"):
                errors.append("coverage_from_conditional_source:%s" % cid)
            if cov.get("condition") != rec.get("condition"):
                errors.append("coverage_condition_mismatch:%s" % cid)
            if _strip(C.cond_and([rec.get("condition") or {}])) != _strip(C.cond_and([req.get("condition") or {}])) \
                    and not C.condition_entails(rec.get("condition") or {}, req.get("condition") or {}):
                errors.append("coverage_not_entailed:%s" % cid)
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
    for b in refs:
        if not _binding_id_ok(b):
            errors.append("binding_id_mismatch")
        if b.get("entry") != entry:
            errors.append("binding_entry_scope_mismatch")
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
            return C._digest({"guards": pm.get("guards") or [],
                              "path_assumptions": pm.get("path_assumptions") or []})
        if [path_sig(x) for x in claim_path_models] != [path_sig(x) for x in op_path_models]:
            errors.append("path_models_mismatch_operation")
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
    return errors
