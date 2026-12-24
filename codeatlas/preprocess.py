"""Build-time preprocessing (P11a-d): indexes, fixed checks, usage packets and publication checks.

This module never calls a model.  It is invoked by pipeline.build_snapshot after
the base graph is built and before the snapshot is returned/saved.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Optional, Tuple

from . import ANALYSIS_VERSION, RULES_VERSION
from .checklist import derive_checks, field_source_digest
from .query_index import build_index
from .usage import collect_usage

PREPROCESS_SCHEMA = "prep-1"
TEMPLATE_VERSION = "checks-v0.6-1"


def _checksum(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def _packet_for_field(snapshot: Dict[str, Any], fid: str, usage: Dict[str, Any],
                      checks: List[Dict[str, Any]]) -> Dict[str, Any]:
    ent = next((e for e in snapshot.get("entities") or [] if e.get("id") == fid), {})
    related = [c for c in checks if c.get("subject_id") == fid]
    return {
        "subject_id": fid, "kind": "field", "path": ent.get("path"),
        "name": ent.get("name"), "original_name": ent.get("qualified_name") or ent.get("name"),
        "scope": {"snapshot": snapshot.get("id"), "path": ent.get("path")},
        "counters": usage.get("counters") or {},
        "read_entries": usage.get("read_entries") or [],
        "read_sites": usage.get("read_sites") or [],
        "write_sites": usage.get("write_sites") or [],
        "key_comparisons": [{"candidate": "候选业务名需独立证据；程序不判定业务用途"}],
        "checks": [c.get("check_id") for c in related],
        "findings": [{"check_id": c.get("check_id"), "finding": c.get("finding"),
                      "coverage": c.get("coverage")} for c in related],
        "support_refs": sorted({s for c in related for s in c.get("supports") or []}),
        "gaps": sorted({m for c in related for m in c.get("missing") or []}),
        "next_actions": [a for c in related for a in c.get("next_actions") or []],
        "storage_evidence": usage.get("storage_evidence") or [],
        "interpretation_refs": [],
    }


def _packet_for_subject(snapshot: Dict[str, Any], subject_id: str, usage: Dict[str, Any],
                        checks: List[Dict[str, Any]]) -> Dict[str, Any]:
    ent = next((e for e in snapshot.get("entities") or [] if e.get("id") == subject_id), {})
    related = [c for c in checks if c.get("subject_id") == subject_id]
    return {
        "subject_id": subject_id, "kind": ent.get("kind"), "path": ent.get("path"),
        "name": ent.get("name"), "original_name": ent.get("qualified_name") or ent.get("name"),
        "scope": {"snapshot": snapshot.get("id"), "path": ent.get("path")},
        "counters": usage.get("counters") or {},
        "read_entries": usage.get("read_entries") or [],
        "read_sites": usage.get("read_sites") or [],
        "write_sites": usage.get("write_sites") or [],
        "incoming_call_ops": usage.get("incoming_call_ops") or [],
        "outgoing_call_ops": usage.get("outgoing_call_ops") or [],
        "claim_refs": usage.get("claim_refs") or [],
        "checks": [c.get("check_id") for c in related],
        "findings": [{"check_id": c.get("check_id"), "finding": c.get("finding"),
                      "coverage": c.get("coverage")} for c in related],
        "support_refs": sorted({s for c in related for s in c.get("supports") or []}),
        "gaps": sorted({m for c in related for m in c.get("missing") or []}),
        "next_actions": [a for c in related for a in c.get("next_actions") or []],
        "storage_evidence": usage.get("storage_evidence") or [],
        "interpretation_refs": [],
    }


def _summary_for(checks: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "total": len(checks),
        "finished": sum(1 for c in checks if c.get("work_state") == "finished"),
        "blocked": sum(1 for c in checks if c.get("work_state") == "blocked"),
        "pending": sum(1 for c in checks if c.get("work_state") == "pending"),
        "counterexamples": sum(1 for c in checks if c.get("finding") == "counterexample"),
        "closed": sum(1 for c in checks if c.get("coverage") == "closed"),
        "partial": sum(1 for c in checks if c.get("coverage") == "partial"),
    }


def run_preprocess(snapshot: Dict[str, Any], *, batch_limit: Optional[int] = None,
                   cursor: int = 0,
                   requirements: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    index = build_index(snapshot)
    entities = {str(e.get("id")): e for e in snapshot.get("entities") or [] if isinstance(e, dict)}
    field_ids = sorted(fid for fid, e in entities.items() if e.get("kind") == "field")
    fn_ids = sorted(fid for fid, e in entities.items() if e.get("kind") == "function")
    other_ids = sorted(fid for fid, e in entities.items()
                       if e.get("kind") in ("value_version", "state_version", "storage_location"))
    subject_order = field_ids + fn_ids + other_ids
    usage_by_subject: Dict[str, Dict[str, Any]] = {}
    all_checks: List[Dict[str, Any]] = []
    processed_subjects: List[str] = []
    batch_meta: Optional[Dict[str, Any]] = None
    complete = True
    if batch_limit is not None:
        limit = max(1, int(batch_limit))
        start = max(0, int(cursor))
        target = start + limit
        complete = False
        for sid in subject_order:
            u = collect_usage(index, snapshot, sid)
            usage_by_subject[sid] = u
            processed_subjects.append(sid)
            part = derive_checks(snapshot, index, {sid: u}, subjects=[sid], requirements=requirements)
            all_checks.extend(part.get("checks") or [])
            if len(all_checks) >= target:
                break
        else:
            complete = len(all_checks) <= target
        included_checks = all_checks[:min(target, len(all_checks))]
        if complete:
            included_checks = all_checks
            batch_meta = None
        else:
            batch_meta = {"cursor": target, "limit": limit,
                          "checks_derived": len(all_checks),
                          "checks_published": len(included_checks),
                          "complete": False}
    else:
        for sid in subject_order:
            u = collect_usage(index, snapshot, sid)
            usage_by_subject[sid] = u
            processed_subjects.append(sid)
        # Full build derives all applicable checks in one pass (batch mode
        # derives only the subjects needed for the published prefix).
        part = derive_checks(snapshot, index, usage_by_subject, requirements=requirements)
        all_checks = list(part.get("checks") or [])
        included_checks = all_checks
    all_checks_sorted = sorted(all_checks, key=lambda c: (
        c.get("subject_id") or "", c.get("template_id") or "", c.get("observation") or "",
        c.get("check_id") or ""))
    included_checks = sorted(included_checks, key=lambda c: (
        c.get("subject_id") or "", c.get("template_id") or "", c.get("observation") or "",
        c.get("check_id") or ""))
    included_ids = {c.get("check_id") for c in included_checks}
    # Usage is published only for subjects whose checks were actually derived.
    all_usage = {sid: usage_by_subject[sid] for sid in processed_subjects if sid in usage_by_subject}
    # Packets: one compact directory per derived subject; partial packets list
    # only checks actually included in this published prefix.
    packets: Dict[str, Any] = {}
    checks_by_subject: Dict[str, List[Dict[str, Any]]] = {}
    for c in included_checks:
        checks_by_subject.setdefault(str(c.get("subject_id")), []).append(c)
    for sid in processed_subjects:
        u = all_usage.get(sid) or {}
        related = checks_by_subject.get(sid, [])
        ent = entities.get(sid) or {}
        if ent.get("kind") == "field":
            pk = _packet_for_field(snapshot, sid, u, included_checks)
            # Ensure partial slices never advertise unpublished check IDs.
            pk["checks"] = [c.get("check_id") for c in related]
            pk["findings"] = [{"check_id": c.get("check_id"), "finding": c.get("finding"),
                               "coverage": c.get("coverage")} for c in related]
            pk["support_refs"] = sorted({s for c in related for s in c.get("supports") or []})
            pk["gaps"] = sorted({m for c in related for m in c.get("missing") or []})
            pk["next_actions"] = [a for c in related for a in c.get("next_actions") or []]
            pk["storage_evidence"] = u.get("storage_evidence") or []
            packets[sid] = pk
        else:
            packets[sid] = _packet_for_subject(snapshot, sid, u, related)
    # Impact base (all functions): reverse callers, write anchors, open frontier.
    impact_base: Dict[str, Any] = {}
    rel_by_type = index.get("relations_by_type") or {}
    ops_by_id = {str(o.get("id")): o for o in snapshot.get("operations") or [] if isinstance(o, dict)}
    outgoing_by_fn: Dict[str, List[str]] = {}
    writes_by_fn: Dict[str, List[str]] = {}
    for oid, op in ops_by_id.items():
        fn = str(op.get("entity_id") or "")
        if op.get("kind") == "call":
            outgoing_by_fn.setdefault(fn, []).append(oid)
        elif op.get("kind") == "write":
            writes_by_fn.setdefault(fn, []).append(oid)
    claims_by_fn: Dict[str, List[str]] = {}
    for cl in snapshot.get("claims") or []:
        if isinstance(cl, dict) and cl.get("subject"):
            claims_by_fn.setdefault(str(cl["subject"]), []).append(str(cl.get("id")))
    for fn_id in fn_ids:
        incoming = sorted(set((index.get("call_ops_by_target") or {}).get(fn_id, [])))
        outgoing = sorted(outgoing_by_fn.get(fn_id, []))
        open_calls: List[str] = []
        candidate_calls: List[str] = []
        downstream: set = set()
        for oid in outgoing:
            op = ops_by_id.get(oid) or {}
            targets = op.get("targets") or []
            if str(op.get("target_closure") or "") != "closed" or not targets:
                open_calls.append(oid)
            elif any(str(t.get("certainty") or "proved") != "proved" for t in targets):
                candidate_calls.append(oid)
            for t in targets:
                if t.get("entity_id"):
                    downstream.add(str(t["entity_id"]))
        write_ops = sorted(writes_by_fn.get(fn_id, []))
        claim_ids = sorted(claims_by_fn.get(fn_id, []))
        impact_base[fn_id] = {
            "change_review": "not_applicable", "change_scope": "no_change_spec",
            "base_impact_ready": True, "reverse_callers": incoming,
            "callees": outgoing, "observable_exits": claim_ids,
            "tests": [], "write_anchors": write_ops,
            "unknown_frontier": open_calls + candidate_calls,
            "downstream": sorted(downstream),
            "reason": "未提出变更单；仅保存基础反向依赖、写锚点与未知前沿",
        }
    # Capabilities by actual frontend/role; unsupported roles stay visible.
    files = snapshot.get("files") or []
    langs = {str(f.get("language") or "") for f in files}
    paths = [str(f.get("path") or "") for f in files]
    py_exec = any(str(e.get("language") or "") == "python" for e in entities.values())
    c_exec = ("c" in langs) or any(p.endswith((".c", ".h")) for p in paths)
    asm_exec = bool(snapshot.get("builds")) or any(p.endswith((".s", ".asm", ".lst")) for p in paths)
    caps: Dict[str, Any] = {
        "python": {"available": "python" in langs or any(p.endswith(".py") for p in paths),
                   "executed": py_exec, "coverage": "partial",
                   "supported": ["fields", "calls", "expressions", "alias_branches"],
                   "unsupported": ["dynamic_method_dispatch", "globals", "full_alias_partitions",
                                   "real_lifecycle_events"],
                   "gaps": ["real_lifecycle_events"] if py_exec else []},
        "c": {"available": c_exec, "executed": c_exec, "coverage": "partial",
              "supported": ["functions", "returns", "arithmetic", "field_access"],
              "unsupported": ["arbitrary_pointers", "heap_lifecycle", "preprocessor"],
              "gaps": ["pointer_lifetime"] if c_exec else []},
        "assembly": {"available": asm_exec, "executed": asm_exec, "coverage": "partial",
                     "supported": ["stack_slots", "register_versions", "byte_overlap"],
                     "unsupported": ["arbitrary_pointers", "device_memory", "lifecycle_events"],
                     "gaps": ["real_lifecycle_events"] if asm_exec else []},
    }
    for lang in sorted(langs):
        if lang and lang not in caps:
            caps[lang] = {"available": False, "executed": False, "coverage": "not_recorded",
                          "supported": [], "unsupported": ["frontend_not_available"],
                          "gaps": ["no_frontend_for_role"]}
    frontiers: List[Dict[str, Any]] = []
    for sid in processed_subjects:
        for fr in (all_usage.get(sid) or {}).get("frontiers") or []:
            frontiers.append(dict(fr, subject=sid))
    frontiers.extend(a for c in included_checks for a in c.get("next_actions") or [])
    template_ids = sorted({c.get("template_id") for c in included_checks})
    manifest = {
        "schema": PREPROCESS_SCHEMA, "snapshot_id": snapshot.get("id"),
        "analysis_version": snapshot.get("analysis_version") or ANALYSIS_VERSION,
        "rules_version": snapshot.get("rules_version") or RULES_VERSION,
        "template_version": TEMPLATE_VERSION,
        "input_digest": snapshot.get("source_hash"),
        "partition_refs": [],
        "publish_state": "published" if batch_meta is None else "partial",
        "coverage": {
            "closed": False, "level": "partial",
            "note": "固定检查已对已建模范围执行；未解析调用、多引用别名、真实生命周期事件等前沿保持缺口，不能声称全工程覆盖闭合",
        },
        "limits": {"states": 2000, "depth": 8, "page": 50, "internal_requests": 0},
        "template_ids": template_ids, "template_version_ids": template_ids,
        "internal_requests": 0,
        "requirements_digest": hashlib.sha256(json.dumps(requirements or [], sort_keys=True,
                                                       ensure_ascii=False).encode("utf-8")).hexdigest()
        if requirements else None,
    }
    if batch_meta is not None:
        manifest["batch"] = batch_meta
        manifest["next_cursor"] = batch_meta["cursor"]
    dependencies = {
        "incoming": {fid: {"READS": sorted((rel_by_type.get("READS") or {})
                                            .get("target", {}).get(fid, [])),
                           "WRITES": sorted((rel_by_type.get("WRITES") or {})
                                            .get("target", {}).get(fid, []))}
                     for fid in field_ids},
        "source_set_digest": {fid: field_source_digest(snapshot, fid) for fid in field_ids},
        "function_dependencies": {fn: {"callers": impact_base.get(fn, {}).get("reverse_callers") or [],
                                       "callees": impact_base.get(fn, {}).get("callees") or [],
                                       "open_calls": impact_base.get(fn, {}).get("unknown_frontier") or [],
                                       "writes": impact_base.get(fn, {}).get("write_anchors") or []}
                                  for fn in fn_ids},
        "snapshot_digest": snapshot.get("source_hash"),
    }
    return {
        "schema": PREPROCESS_SCHEMA,
        "manifest": manifest,
        "capabilities": caps,
        "indexes": index,
        "usage": all_usage,
        "checks": included_checks,
        "check_summary": _summary_for(included_checks),
        "template_ids": template_ids,
        "next_actions": [a for c in included_checks for a in c.get("next_actions") or []],
        "impact_base": impact_base,
        "packets": packets,
        "dependencies": dependencies,
        "frontiers": frontiers,
        "internal_requests": 0,
    }

def validate_preprocess(snapshot: Dict[str, Any]) -> List[str]:
    """Validate all published preprocessing records and evidence before publication."""
    from .storage_frontend import validate_storage_evidence
    errors: List[str] = []
    prep = snapshot.get("preprocess")
    if not isinstance(prep, dict):
        return errors
    ents = {str(e.get("id")): e for e in snapshot.get("entities") or [] if isinstance(e, dict)}
    ops = {str(o.get("id")): o for o in snapshot.get("operations") or [] if isinstance(o, dict)}
    claims = {str(c.get("id")) for c in snapshot.get("claims") or [] if isinstance(c, dict)}
    rels = {str(r.get("id")): r for r in snapshot.get("relations") or [] if isinstance(r, dict)}
    entities, operations, relations = set(ents), set(ops), set(rels)
    valid = entities | operations | claims | relations
    required = ("manifest", "capabilities", "indexes", "usage", "checks", "packets",
                "impact_base", "dependencies")
    for key in required:
        if key not in prep:
            errors.append("preprocess missing required block: %s" % key)
    if prep.get("schema") != PREPROCESS_SCHEMA:
        errors.append("preprocess schema mismatch")

    def check_refs(where: str, refs: Any) -> None:
        for ref in refs or []:
            if str(ref) not in valid:
                errors.append("%s references missing evidence endpoint %s" % (where, ref))

    manifest = prep.get("manifest") if isinstance(prep.get("manifest"), dict) else {}
    if manifest.get("snapshot_id") != snapshot.get("id"):
        errors.append("manifest snapshot_id mismatch")
    if snapshot.get("source_hash") is not None and manifest.get("input_digest") != snapshot.get("source_hash"):
        errors.append("manifest input_digest does not match published source_hash")
    if manifest.get("analysis_version") not in (None, snapshot.get("analysis_version")):
        errors.append("manifest analysis_version mismatch")
    if manifest.get("rules_version") not in (None, snapshot.get("rules_version")):
        errors.append("manifest rules_version mismatch")
    inv = snapshot.get("inventory") if isinstance(snapshot.get("inventory"), dict) else {}
    if manifest.get("inventory_digest") and inv.get("digest") and manifest.get("inventory_digest") != inv.get("digest"):
        errors.append("manifest inventory_digest mismatch")
    for ref in manifest.get("partition_refs") or []:
        pid = ref.get("id") if isinstance(ref, dict) else ref
        if str(pid) not in (snapshot.get("_partitions") or {}) and not snapshot.get("_partition_embedded"):
            errors.append("missing partition %s" % pid)

    # Indexes and bidirectional relation tables must agree with the base graph.
    indexes = prep.get("indexes") if isinstance(prep.get("indexes"), dict) else {}
    if not indexes:
        errors.append("preprocess indexes block missing/not object")
    else:
        if indexes.get("schema") != "query-index-1":
            errors.append("indexes schema mismatch")
        if indexes.get("snapshot_id") not in (None, snapshot.get("id")):
            errors.append("indexes snapshot_id mismatch")
        for err in indexes.get("endpoint_errors") or []:
            errors.append("index endpoint error: %s" % err)
        rbt = indexes.get("relations_by_type") if isinstance(indexes.get("relations_by_type"), dict) else {}
        for rid, rel in rels.items():
            rtype = str(rel.get("type") or "")
            src, tgt = str(rel.get("source") or ""), str(rel.get("target") or "")
            table = rbt.get(rtype) if isinstance(rbt.get(rtype), dict) else {}
            if rid not in (table.get("source") or {}).get(src, []):
                errors.append("index missing forward edge %s (%s.%s)" % (rid, rtype, src))
            if rid not in (table.get("target") or {}).get(tgt, []):
                errors.append("index missing reverse edge %s (%s.%s)" % (rid, rtype, tgt))
        for rtype, table in rbt.items():
            if not isinstance(table, dict):
                continue
            for side, keypos in (("source", "source"), ("target", "target")):
                for key, rids in (table.get(side) or {}).items():
                    for rid in rids or []:
                        rel = rels.get(str(rid))
                        if rel is None or str(rel.get("type") or "") != rtype or str(rel.get(keypos) or "") != str(key):
                            errors.append("index dangling/mismatched edge %s in %s.%s[%s]" % (rid, rtype, side, key))
        for oid, owner in (indexes.get("owner_by_op") or {}).items():
            if oid not in operations:
                errors.append("index owner_by_op references missing operation %s" % oid)
            elif owner and owner not in entities:
                errors.append("index owner_by_op references missing entity %s" % owner)

    usage = prep.get("usage") if isinstance(prep.get("usage"), dict) else {}
    if not isinstance(prep.get("usage"), dict):
        errors.append("usage block missing/not object")
    for sid, u in usage.items():
        if sid not in entities:
            errors.append("usage subject missing entity %s" % sid)
        if not isinstance(u, dict):
            errors.append("usage[%s] not object" % sid); continue
        check_refs("usage/%s.access_refs" % sid, u.get("access_refs"))
        check_refs("usage/%s.caller_refs" % sid, u.get("caller_refs"))
        check_refs("usage/%s.effect_refs" % sid, u.get("effect_refs"))
        for ev in u.get("event_refs") or []:
            if isinstance(ev, dict) and ev.get("source_op") and ev.get("source_op") not in operations:
                errors.append("usage/%s event_refs missing op %s" % (sid, ev.get("source_op")))

    seen_checks = set()
    check_map: Dict[str, Dict[str, Any]] = {}
    checks = prep.get("checks") if isinstance(prep.get("checks"), list) else None
    if checks is None:
        errors.append("checks block missing/not list")
        checks = []
    for c in checks:
        if not isinstance(c, dict):
            errors.append("check record not object"); continue
        cid = c.get("check_id")
        if not cid or cid in seen_checks:
            errors.append("duplicate/empty check_id %s" % cid)
        seen_checks.add(cid)
        check_map[str(cid)] = c
        if c.get("subject_id") not in entities:
            errors.append("check %s subject missing %s" % (cid, c.get("subject_id")))
        check_refs("check/%s.supports" % cid, c.get("supports"))

    packets = prep.get("packets") if isinstance(prep.get("packets"), dict) else {}
    if not isinstance(prep.get("packets"), dict):
        errors.append("packets block missing/not object")
    for fid, packet in packets.items():
        if fid not in entities:
            errors.append("packet subject missing %s" % fid)
        if not isinstance(packet, dict):
            errors.append("packet[%s] not object" % fid); continue
        check_refs("packet/%s.support_refs" % fid, packet.get("support_refs"))
        for cid in packet.get("checks") or []:
            if str(cid) not in check_map:
                errors.append("packet[%s] references missing check %s" % (fid, cid))

    if not isinstance(prep.get("impact_base"), dict) or not isinstance(prep.get("dependencies"), dict) \
            or not isinstance(prep.get("capabilities"), dict):
        errors.append("preprocess impact_base/dependencies/capabilities missing/not object")

    # Every entity carrying storage evidence must validate against canonical states/reads.
    if snapshot.get("storage_evidence") is not None:
        errors.extend(validate_storage_evidence(snapshot))
    return errors

def diff_preprocess(old: Optional[Dict[str, Any]], new: Optional[Dict[str, Any]],
                    new_snapshot: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Incremental explanation: which source sets changed and must invalidate old checks."""
    old = old or {}
    new = new or {}
    ops = {}
    if isinstance(new_snapshot, dict):
        ops = {str(o.get("id")): o for o in new_snapshot.get("operations") or [] if isinstance(o, dict)}
    old_dep = (old.get("dependencies") or {}).get("source_set_digest") or {}
    new_dep = (new.get("dependencies") or {}).get("source_set_digest") or {}
    changed_subjects = sorted(set(old_dep) | set(new_dep))
    invalidated = [sid for sid in changed_subjects if old_dep.get(sid) != new_dep.get(sid)]
    old_checks = {c.get("check_id"): c for c in old.get("checks") or []}
    new_checks = {c.get("check_id"): c for c in new.get("checks") or []}
    counterexamples = []
    line = None
    for cid, c in new_checks.items():
        if c.get("finding") != "counterexample":
            continue
        old_c = old_checks.get(cid)
        if old_c is not None and old_c.get("supports") == c.get("supports") and old_c.get("finding") == "counterexample":
            continue
        counterexamples.append(c)
        if line is None:
            for op_id in c.get("supports") or []:
                op = ops.get(str(op_id))
                if op and isinstance(op.get("line"), int):
                    line = int(op["line"])
                    break
    return {"source_set_invalidated": bool(invalidated),
            "invalidated_subjects": invalidated,
            "counterexample_line": line,
            "counterexamples": [{"check_id": c.get("check_id"), "subject_id": c.get("subject_id"),
                                 "supports": c.get("supports")} for c in counterexamples]}
