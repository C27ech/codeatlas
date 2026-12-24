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
    req_digest = (hashlib.sha256(json.dumps(requirements or [], sort_keys=True,
                                             ensure_ascii=False).encode("utf-8")).hexdigest()
                  if requirements else None)
    if batch_limit is not None:
        limit = max(1, int(batch_limit))
        derived_checks: List[Dict[str, Any]] = []
        next_subject_index = 0
        published_count = 0
        if isinstance(cursor, dict):
            st = cursor
            if st.get("schema") != "prep-resume-1":
                raise ValueError("prep_cursor schema 不受支持")
            if st.get("input_digest") != snapshot.get("source_hash"):
                raise ValueError("prep_cursor 绑定的输入已变化（input_digest 不匹配）；请重新开始构建")
            if st.get("analysis_version") != (snapshot.get("analysis_version") or ANALYSIS_VERSION):
                raise ValueError("prep_cursor 绑定的分析版本已变化；请重新开始构建")
            if st.get("rules_version") != (snapshot.get("rules_version") or RULES_VERSION):
                raise ValueError("prep_cursor 绑定的规则版本已变化；请重新开始构建")
            if st.get("template_version") != TEMPLATE_VERSION or st.get("requirements_digest") != req_digest:
                raise ValueError("prep_cursor 绑定的模板/假设要求已变化；请重新开始构建")
            if st.get("snapshot_id") not in (None, snapshot.get("id")):
                raise ValueError("prep_cursor 绑定的快照 ID 不一致")
            try:
                next_subject_index = max(0, int(st.get("next_subject_index", 0)))
                published_count = max(0, int(st.get("published_count", 0)))
                derived_checks = list(st.get("derived_checks") or [])
            except (TypeError, ValueError):
                raise ValueError("prep_cursor 状态损坏")
            if len(derived_checks) < published_count:
                raise ValueError("prep_cursor 已发布检查数大于已推导检查数")
        else:
            legacy = max(0, int(cursor or 0))
            published_count = legacy
            # Legacy integer cursors can only rebuild the prefix; new tokens are
            # self-describing state records and never re-derive completed tasks.
            while next_subject_index < len(subject_order) and len(derived_checks) < legacy:
                sid = subject_order[next_subject_index]
                u = collect_usage(index, snapshot, sid)
                usage_by_subject[sid] = u
                part = derive_checks(snapshot, index, {sid: u}, subjects=[sid], requirements=requirements)
                derived_checks.extend(part.get("checks") or [])
                next_subject_index += 1
        target = published_count + limit
        while next_subject_index < len(subject_order) and len(derived_checks) < target:
            sid = subject_order[next_subject_index]
            u = collect_usage(index, snapshot, sid)
            usage_by_subject[sid] = u
            part = derive_checks(snapshot, index, {sid: u}, subjects=[sid], requirements=requirements)
            derived_checks.extend(part.get("checks") or [])
            next_subject_index += 1
        processed_subjects = list(subject_order[:next_subject_index])
        for sid in processed_subjects:
            if sid not in usage_by_subject:
                usage_by_subject[sid] = collect_usage(index, snapshot, sid)
        all_checks = list(derived_checks)
        included_checks = all_checks[:min(target, len(all_checks))]
        complete = (next_subject_index >= len(subject_order)
                    and len(derived_checks) <= target)
        if complete:
            included_checks = all_checks
            batch_meta = None
        else:
            cursor_state = {
                "schema": "prep-resume-1",
                "snapshot_id": snapshot.get("id"),
                "input_digest": snapshot.get("source_hash"),
                "analysis_version": snapshot.get("analysis_version") or ANALYSIS_VERSION,
                "rules_version": snapshot.get("rules_version") or RULES_VERSION,
                "template_version": TEMPLATE_VERSION,
                "requirements_digest": req_digest,
                "next_subject_index": next_subject_index,
                "published_count": len(included_checks),
                "derived_checks": derived_checks,
            }
            batch_meta = {"cursor": cursor_state, "limit": limit,
                          "checks_derived": len(derived_checks),
                          "checks_published": len(included_checks),
                          "complete": False}
    else:
        for sid in subject_order:
            u = collect_usage(index, snapshot, sid)
            usage_by_subject[sid] = u
            processed_subjects.append(sid)
        # Full build derives all applicable checks in one pass (batch mode
        # derives only uncompleted subjects and carries completed tasks in its
        # self-describing cursor state).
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
        "requirements_digest": req_digest,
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

def _validate_storage_derivation(snapshot: Dict[str, Any], prep: Dict[str, Any]) -> List[str]:
    errors: List[str] = []
    se = snapshot.get("storage_evidence")
    if not isinstance(se, dict):
        return ["missing storage_evidence block"]
    ents = {str(e.get("id")): e for e in snapshot.get("entities") or [] if isinstance(e, dict)}
    claims = [c for c in snapshot.get("claims") or [] if isinstance(c, dict)]
    by_fn: Dict[str, List[Dict[str, Any]]] = {}
    for e in se.get("entries") or []:
        if isinstance(e, dict):
            by_fn.setdefault(str(e.get("entry_id")), []).append(e)
    def compact(x: Any) -> str:
        return str(x).replace(" ", "")
    for fn, elist in by_fn.items():
        ent = ents.get(fn)
        if ent is None or ent.get("kind") != "function":
            errors.append("storage derivation missing function entity %s" % fn)
            continue
        base = elist[0]
        brs = base.get("branch_results") if isinstance(base.get("branch_results"), list) else []
        conservative = any(e.get("conservative") for e in elist) or any(
            b.get("unmodeled") or "cross_file_type_identity" in (b.get("gaps") or [])
            for e in elist for b in (e.get("branches") or []) if isinstance(b, dict))
        if conservative:
            continue
        for e in elist[1:]:
            if e.get("branch_results") != brs:
                errors.append("storage derivation branch_results inconsistent for %s" % fn)
                break
        normal = [c for c in claims if c.get("subject") == fn and c.get("predicate") == "normal_return"]
        cond = [c for c in normal if (c.get("scope") or {}).get("alias_condition")]
        br_by = {str(b.get("guard")): str(b.get("result")) if b.get("result") is not None else None
                 for b in brs if isinstance(b, dict)}
        path = str(base.get("path") or "")
        for c in cond:
            sc = c.get("scope") if isinstance(c.get("scope"), dict) else {}
            guard = str(sc.get("alias_condition") or "")
            token = "guard:%s:%s" % (path, guard)
            if list(c.get("guard_ids") or []) != [token] or list(sc.get("guard_ids") or []) != [token]:
                errors.append("claim %s guard condition/token inconsistent" % c.get("id"))
            if guard not in br_by:
                errors.append("claim %s guard %s missing branch_result" % (c.get("id"), guard))
            elif str(c.get("value")) != br_by.get(guard):
                errors.append("claim %s value diverges from branch_result[%s]" % (c.get("id"), guard))
        results = [b.get("result") for b in brs if isinstance(b, dict)]
        uncond = [c for c in normal if c not in cond and c.get("strength") != "conditional"]
        if results and all(r is not None for r in results):
            uniq = {str(r) for r in results}
            if len(uniq) == 1:
                for c in uncond:
                    if str(c.get("value")) != str(results[0]):
                        errors.append("claim %s value diverges from unconditional branch_result" % c.get("id"))
                expected = str(results[0])
            elif len(brs) == 2 and set(br_by) == {"same_object", "distinct_objects"}:
                opars = base.get("object_params") or []
                if len(opars) >= 2 and br_by.get("same_object") is not None and br_by.get("distinct_objects") is not None:
                    expected = "if(alias(%s,%s),%s,%s)" % (
                        opars[0].get("name"), opars[1].get("name"),
                        br_by["same_object"], br_by["distinct_objects"])
                else:
                    expected = None
                if not cond:
                    errors.append("differing branch results lack conditional normal_return claims for %s" % fn)
            else:
                expected = None
            if expected is not None and compact(ent.get("result")) != compact(expected):
                errors.append("entity %s result diverges from branch derivation (%s != %s)" % (
                    fn, ent.get("result"), expected))
    return errors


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

    # Packet directory and derived check coverage: no cross-subject check swaps,
    # no missing packet for an included subject; full published snapshots cover
    # every function and field with checks and material.
    checks_by_subject: Dict[str, List[Dict[str, Any]]] = {}
    for c in checks:
        if isinstance(c, dict) and c.get("subject_id"):
            checks_by_subject.setdefault(str(c.get("subject_id")), []).append(c)
    for sid in checks_by_subject:
        if sid not in packets:
            errors.append("missing packet for subject with published checks %s" % sid)
    for fid, packet in packets.items():
        if not isinstance(packet, dict):
            continue
        expected_ids = {str(c.get("check_id")) for c in checks_by_subject.get(str(fid), [])}
        got_ids = {str(x) for x in (packet.get("checks") or [])}
        if got_ids != expected_ids:
            errors.append("packet[%s].checks does not match its subject checks" % fid)
        for cid in got_ids:
            c = check_map.get(cid)
            if c is not None and str(c.get("subject_id")) != str(fid):
                errors.append("packet[%s] carries foreign check %s" % (fid, cid))
    full_published = (manifest.get("publish_state") == "published" and not manifest.get("batch"))
    if full_published:
        for fn_id, ent in ents.items():
            if ent.get("kind") != "function":
                continue
            if fn_id not in packets:
                errors.append("full publication missing packet for function %s" % fn_id)
            if not any(c.get("template_id") == "C01" for c in checks_by_subject.get(fn_id, [])):
                errors.append("full publication missing C01 check for function %s" % fn_id)
        for fid, ent in ents.items():
            if ent.get("kind") == "field" and fid not in packets:
                errors.append("full publication missing packet for field %s" % fid)

    # Impact base must agree with real call/write operations and claims.
    impact = prep.get("impact_base") if isinstance(prep.get("impact_base"), dict) else {}
    if isinstance(prep.get("impact_base"), dict):
        ops_by_id = {str(o.get("id")): o for o in snapshot.get("operations") or [] if isinstance(o, dict)}
        claims_by_fn: Dict[str, List[str]] = {}
        for cl in snapshot.get("claims") or []:
            if isinstance(cl, dict) and cl.get("subject"):
                claims_by_fn.setdefault(str(cl.get("subject")), []).append(str(cl.get("id")))
        call_out: Dict[str, List[str]] = {}
        write_ops_by_fn: Dict[str, List[str]] = {}
        for oid, op in ops_by_id.items():
            fn = str(op.get("entity_id") or "")
            if op.get("kind") == "call":
                call_out.setdefault(fn, []).append(oid)
            elif op.get("kind") == "write":
                write_ops_by_fn.setdefault(fn, []).append(oid)
        fn_ids = [fid for fid, e in ents.items() if e.get("kind") == "function"]
        for fn_id in fn_ids:
            item = impact.get(fn_id)
            if not isinstance(item, dict):
                errors.append("impact_base missing function %s" % fn_id); continue
            incoming = sorted({oid for oid, op in ops_by_id.items()
                               if op.get("kind") == "call"
                               and any(str(t.get("entity_id") or "") == fn_id for t in (op.get("targets") or []))})
            outgoing = sorted(call_out.get(fn_id, []))
            writes = sorted(write_ops_by_fn.get(fn_id, []))
            opens: List[str] = []
            cands: List[str] = []
            downstream: set = set()
            for oid in outgoing:
                op = ops_by_id.get(oid) or {}
                targets = op.get("targets") or []
                if str(op.get("target_closure") or "") != "closed" or not targets:
                    opens.append(oid)
                elif any(str(t.get("certainty") or "proved") != "proved" for t in targets):
                    cands.append(oid)
                for t in targets:
                    if t.get("entity_id"):
                        downstream.add(str(t["entity_id"]))
            for key, expected in (("reverse_callers", incoming), ("callees", outgoing),
                                  ("write_anchors", writes),
                                  ("observable_exits", sorted(claims_by_fn.get(fn_id, []))),
                                  ("unknown_frontier", sorted(opens + cands)),
                                  ("downstream", sorted(downstream))):
                if sorted(str(x) for x in (item.get(key) or [])) != expected:
                    errors.append("impact_base[%s].%s diverges from actual graph" % (fn_id, key))
        for k in impact:
            if k not in entities:
                errors.append("impact_base dangling subject %s" % k)

    # Index owner/table consistency: ownership must match operation entity and
    # no index entry may point to a missing operation.
    indexes = prep.get("indexes") if isinstance(prep.get("indexes"), dict) else {}
    if indexes:
        owner_by_op = indexes.get("owner_by_op") if isinstance(indexes.get("owner_by_op"), dict) else {}
        ops_by_id = {str(o.get("id")): o for o in snapshot.get("operations") or [] if isinstance(o, dict)}
        for oid, op in ops_by_id.items():
            owner = str(op.get("entity_id") or "")
            if owner and str(owner_by_op.get(oid)) != owner:
                errors.append("owner_by_op[%s] diverges from operation owner" % oid)
        for oid in owner_by_op:
            if oid not in ops_by_id:
                errors.append("owner_by_op dangling operation %s" % oid)

    # Usage events/chains must be derivable from real traces and call graph.
    usage = prep.get("usage") if isinstance(prep.get("usage"), dict) else {}
    if isinstance(prep.get("usage"), dict):
        traces = snapshot.get("field_traces") or {}
        ops_by_id = {str(o.get("id")): o for o in snapshot.get("operations") or [] if isinstance(o, dict)}
        for fid, ent in ents.items():
            if ent.get("kind") != "field":
                continue
            u = usage.get(fid)
            if u is None:
                if full_published:
                    errors.append("usage missing field %s" % fid)
                continue
            if not isinstance(u, dict):
                errors.append("usage[%s] not object" % fid); continue
            read_ops = sorted(oid for oid, op in ops_by_id.items()
                              if op.get("kind") == "read" and op.get("field_entity") == fid)
            write_ops = sorted(oid for oid, op in ops_by_id.items()
                               if op.get("kind") == "write" and op.get("field_entity") == fid)
            if sorted(u.get("read_sites") or []) != read_ops:
                errors.append("usage[%s].read_sites diverges from operations" % fid)
            if sorted(u.get("write_sites") or []) != write_ops:
                errors.append("usage[%s].write_sites diverges from operations" % fid)
            expected_events: List[Dict[str, Any]] = []
            for fn_id, trace in traces.items():
                for ev in trace or []:
                    if ev.get("kind") == "read" and ev.get("source_op") in read_ops:
                        expected_events.append({"entry_id": fn_id, "event_seq": ev.get("seq"),
                                                "source_op": ev.get("source_op"),
                                                "line": ev.get("line"), "col": ev.get("col"),
                                                "location": ev.get("location")})
            if u.get("event_refs") != expected_events:
                errors.append("usage[%s].event_refs diverge from field traces" % fid)
            reader_ids: List[str] = []
            for oid in read_ops:
                op = ops_by_id.get(oid) or {}
                eid = str(op.get("entity_id") or "")
                if eid and eid not in reader_ids:
                    reader_ids.append(eid)
            if list(u.get("direct_reader_ids") or []) != reader_ids:
                errors.append("usage[%s].direct_reader_ids diverge from read operations" % fid)
            rev: Dict[str, List[str]] = {}
            for oid, op in ops_by_id.items():
                if op.get("kind") != "call":
                    continue
                owner = str(op.get("entity_id") or "")
                for t in op.get("targets") or []:
                    tid = str(t.get("entity_id") or "")
                    if owner and tid and owner not in rev.setdefault(tid, []):
                        rev[tid].append(owner)
            expected_callers = sorted({c for rid in reader_ids for c in rev.get(rid, [])})
            if sorted(u.get("direct_reader_caller_ids") or []) != expected_callers:
                errors.append("usage[%s].direct_reader_caller_ids diverge from call graph" % fid)
            def _chains(fn: str, seen: tuple = (), cap: int = 128) -> List[List[str]]:
                if fn in seen:
                    return [[fn]]
                callers = [c for c in sorted(rev.get(fn, [])) if c not in seen]
                if not callers:
                    return [[fn]]
                out: List[List[str]] = []
                for c in callers:
                    for up in _chains(c, seen + (fn,), cap):
                        out.append(up + [fn])
                        if len(out) >= cap:
                            return out
                return out
            known: List[List[str]] = []
            for rid in reader_ids:
                for ch in _chains(rid, ()):
                    if len(ch) > 1 and ch not in known:
                        known.append(ch)
                    if len(known) >= 512:
                        break
                if len(known) >= 512:
                    break
            known.sort(key=lambda ch: (-len(ch), ch))
            if list(u.get("known_chain_ids") or []) != known:
                errors.append("usage[%s].known_chains diverge from call graph" % fid)
            name_of = {eid: str((ents.get(eid) or {}).get("name") or eid) for eid in ents}
            expected_names = [[name_of.get(x, x) for x in ch] for ch in known]
            if list(u.get("known_chains") or []) != expected_names:
                errors.append("usage[%s].known_chain names diverge from call graph" % fid)

    # Every entity carrying storage evidence must validate against canonical states/reads.
    if snapshot.get("storage_evidence") is None:
        errors.append("missing storage_evidence block for preprocess publication")
    else:
        errors.extend(validate_storage_evidence(snapshot))
        errors.extend(_validate_storage_derivation(snapshot, prep))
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
    # Beyond the direct-read source digest, compare published dependency-bearing
    # usage fields (upstream readers/chains, writes, call sites, open effects).
    # This turns new transitive callers or writers into invalidation while an
    # unrelated new function leaves the field material untouched.
    old_usage = old.get("usage") if isinstance(old.get("usage"), dict) else {}
    new_usage = new.get("usage") if isinstance(new.get("usage"), dict) else {}
    def _usage_fp(u: Any) -> str:
        if not isinstance(u, dict):
            return ""
        picked = {k: u.get(k) for k in (
            "read_sites", "write_sites", "read_entries", "read_entry_ids",
            "read_events", "write_events", "direct_reader_ids",
            "direct_reader_callers", "direct_reader_caller_ids",
            "known_chains", "proved_call_site_ids", "candidate_call_site_ids",
            "open_effects", "storage_evidence")}
        return hashlib.sha256(json.dumps(picked, sort_keys=True, ensure_ascii=False,
                                         default=str).encode("utf-8")).hexdigest()
    dependency_changes = []
    for sid in sorted(set(old_usage) | set(new_usage)):
        if _usage_fp(old_usage.get(sid)) != _usage_fp(new_usage.get(sid)):
            dependency_changes.append(sid)
            if sid not in invalidated:
                invalidated.append(sid)
    invalidated.sort()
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
            "dependency_changed_subjects": dependency_changes,
            "counterexample_line": line,
            "counterexamples": [{"check_id": c.get("check_id"), "subject_id": c.get("subject_id"),
                                 "supports": c.get("supports")} for c in counterexamples]}
