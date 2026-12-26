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
from codeatlas.condition_audit import validate_claim_conditions, validate_snapshot_conditions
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
                                      "operations", "entities", "field_traces", "temporal_bases",
                                      "assertions_enabled")}
    build_shape = projected({"id": snap.get("id"), "path": path, "entry": entry,
                             "claims": snap.get("claims"), "condition_assumptions": snap.get("condition_assumptions"),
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


def _value_for_binding(binding: Dict[str, Any], row: Dict[str, Any],
                       snapshot: Dict[str, Any]) -> Any:
    kind = binding.get("kind")
    if kind == "param":
        name = binding.get("name")
        if name not in row["params"]:
            raise KeyError("parameter value missing: %s" % name)
        return row["params"][name]
    if kind == "field_read":
        values = _normalize_field_map(row["before"])
        loc = binding.get("location")
        display = binding.get("display")
        # "before" supplies entry state, not every subsequent version. With
        # no path-specific value provider, abstain on intervening effects.
        owner = "fn:%s:%s" % (row.get("path") or "calc.py", row["entry"])
        for event in (snapshot.get("field_traces") or {}).get(owner, []):
            if (event.get("kind") == "read" and event.get("location") == loc
                    and event.get("read_seq") == binding.get("read_seq")
                    and event.get("read_version") == binding.get("read_version")):
                break
            if event.get("kind") == "unknown" or (
                    event.get("kind") == "write" and (
                        event.get("location") == loc or (
                            event.get("owner_type") == binding.get("owner_type")
                            and event.get("field") == binding.get("field")))):
                raise ValueError("field read requires a post-entry provider")
        else:
            raise ValueError("field read version missing from entry trace")
        for key in (loc, display):
            if key in values:
                return values[key]
        raise KeyError("entry field value missing for binding %s" % loc)
    raise KeyError("unsupported binding kind %s" % kind)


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


def _evaluate_claim(claim: Dict[str, Any], snapshot: Dict[str, Any], row: Dict[str, Any]) -> Dict[str, Any]:
    sc = claim["structured_condition"]
    full = sc["full"]
    bindings: Dict[str, Dict[str, Any]] = {}
    _collect_bindings(full, bindings)
    path_models = sc.get("path_models") or []
    for pm in path_models:
        for a in pm.get("path_assumptions") or []:
            _collect_bindings(a.get("condition"), bindings)
    for a in sc.get("path_assumptions") or []:
        _collect_bindings(a.get("condition"), bindings)
    concrete: Dict[str, Any] = {}
    for bid, binding in bindings.items():
        concrete[bid] = _value_for_binding(binding, row, snapshot)

    def lookup(bid: str) -> Any:
        if bid not in concrete:
            raise KeyError("unbound condition value %s" % bid)
        return concrete[bid]

    path_results: List[Dict[str, Any]] = []
    for idx, pm in enumerate(path_models):
        assumptions = pm.get("path_assumptions") or []
        ok = True
        details = []
        for a in assumptions:
            cond = a.get("condition")
            try:
                val = C.evaluate_condition(cond, lookup)
            except Exception as exc:
                val = None
                ok = False
                details.append({"assumption_id": a.get("id"), "error": type(exc).__name__})
                continue
            details.append({"assumption_id": a.get("id"), "source": a.get("source"),
                            "raw": a.get("raw"), "condition_id": cond.get("id"),
                            "value": bool(val)})
            ok = ok and bool(val)
        path_results.append({"path_index": idx, "guards": pm.get("guards") or [],
                             "feasible": bool(ok), "assumptions": details})
    feasible = any(p["feasible"] for p in path_results)
    value: Optional[bool] = None
    error = None
    if feasible:
        try:
            value = bool(C.evaluate_condition(full, lookup))
        except Exception as exc:
            error = type(exc).__name__ + ":" + str(exc)[:80]
    else:
        error = "no_feasible_typed_path"
    op = next(o for o in snapshot.get("operations") or []
              if isinstance(o, dict) and o.get("id") == claim.get("subject"))
    loc = (op.get("location") or {}).get("key") if isinstance(op.get("location"), dict) else None
    events = []
    for entry in (snapshot.get("field_traces") or {}).get(op.get("entity_id"), []) or []:
        if isinstance(entry, dict) and entry.get("location") == loc:
            events.append({k: entry.get(k) for k in ("seq", "kind", "caller", "line", "col",
                                                     "read_seq", "read_version", "pre_write_version",
                                                     "post_write_version", "value", "old_value", "new_value")})
    return {
        "claim_id": claim.get("id"), "predicate": claim.get("predicate"),
        "claim_value": claim.get("value"), "strength": claim.get("strength"),
        "coverage": claim.get("coverage"), "comparison_basis": sc.get("basis"),
        "condition_schema": sc.get("schema"), "full_condition_id": full.get("id"),
        "displayed_condition_id": sc.get("displayed", {}).get("id"),
        "condition_ids": [r.get("condition", {}).get("id") for r in sc.get("requirements") or []],
        "used_assumptions": [r.get("id") for r in sc.get("premises_used") or []],
        "path_assumptions": [a.get("id") for a in sc.get("path_assumptions") or []],
        "call_instances": sorted({str(a.get("call_instance")) for a in sc.get("path_assumptions") or []}
                                 | {str(b.get("call_instance")) for b in bindings.values() if b.get("call_instance")}),
        "binding_values": {bid: {"kind": bindings[bid].get("kind"),
                                 "name": bindings[bid].get("name"),
                                 "location": bindings[bid].get("location"),
                                 "read_seq": bindings[bid].get("read_seq"),
                                 "read_version": bindings[bid].get("read_version"),
                                 "value": concrete[bid]} for bid in sorted(bindings)},
        "operation": {"id": op.get("id"), "location": loc, "line": op.get("line"),
                      "col": op.get("col"), "function": op.get("function"),
                      "path": op.get("path")},
        "field_events": events,
        "paths": path_results, "feasible_paths": sum(1 for p in path_results if p["feasible"]),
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
    return {"condition_assumptions": snap.get("condition_assumptions") or [], "claims": claims}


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
                "operations": group.get("operations") or [],
                "claims": group.get("claims") or [],
                "entities": [], "field_traces": group.get("field_traces_for_claims") or {}}
        for claim in mini["claims"]:
            errs = validate_claim_conditions(claim, mini)
            if errs:
                errors.extend("%s:%s" % (claim.get("id"), e) for e in errs[:3])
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
        elif deep_source:
            errors.append("group_source_missing_for_deep_validation:" + str(gid))
    # Validate every recorded row evaluation against its referenced claim and
    # concrete binding values (catches flipped booleans or rewritten values).
    rows = doc.get("row_evaluations")
    if not isinstance(rows, list) or len(rows) != doc.get("rows"):
        errors.append("row_evaluations_shape_mismatch")
    elif isinstance(groups, dict):
        claim_index = {}
        for gid, group in groups.items():
            for claim in (group.get("claims") or []) if isinstance(group, dict) else []:
                if isinstance(claim, dict):
                    claim_index[(str(gid), str(claim.get("id")))] = claim
        for row in rows:
            if not isinstance(row, dict):
                errors.append("row_evidence_malformed"); continue
            rid = row.get("id")
            preds = row.get("predicates") if isinstance(row.get("predicates"), dict) else {}
            if row.get("source_group") not in groups:
                errors.append("row_group_missing:%s" % rid)
            for pred in PREDICATES:
                detail = preds.get(pred)
                if not isinstance(detail, dict) or detail.get("value") is None:
                    continue
                cid = detail.get("claim_id")
                claim = claim_index.get((str(row.get("source_group")), str(cid)))
                if claim is None or claim.get("predicate") != pred:
                    errors.append("row_claim_ref_invalid:%s:%s" % (rid, pred)); continue
                sc = claim.get("structured_condition") or {}
                full = sc.get("full")
                if not isinstance(full, dict) or detail.get("full_condition_id") != full.get("id"):
                    errors.append("row_full_condition_id_mismatch:%s:%s" % (rid, pred)); continue
                vals = {str(k): v.get("value") for k, v in (detail.get("binding_values") or {}).items()
                        if isinstance(v, dict)}
                model_bindings = {}
                _collect_bindings(full, model_bindings)
                for pm in sc.get("path_models") or []:
                    for a in pm.get("path_assumptions") or []:
                        _collect_bindings(a.get("condition"), model_bindings)
                try:
                    lookup = lambda bid: vals[str(bid)]
                    feasible_models = []
                    for pm in sc.get("path_models") or []:
                        ok = all(bool(C.evaluate_condition(a.get("condition"), lookup))
                                 for a in (pm.get("path_assumptions") or []))
                        feasible_models.append(ok)
                    if any(feasible_models):
                        expected_value = bool(C.evaluate_condition(full, lookup))
                    else:
                        expected_value = None
                except Exception:
                    errors.append("row_evaluation_unresolved:%s:%s" % (rid, pred)); continue
                if detail.get("value") is not expected_value:
                    errors.append("row_value_mismatch:%s:%s" % (rid, pred))
                if detail.get("feasible_paths") != sum(1 for x in feasible_models if x):
                    errors.append("row_path_feasibility_mismatch:%s:%s" % (rid, pred))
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
