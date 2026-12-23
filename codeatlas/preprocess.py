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


def run_preprocess(snapshot: Dict[str, Any], *, batch_limit: Optional[int] = None,
                   cursor: int = 0) -> Dict[str, Any]:
    index = build_index(snapshot)
    entities = {str(e.get("id")): e for e in snapshot.get("entities") or [] if isinstance(e, dict)}
    field_ids = sorted(fid for fid, e in entities.items() if e.get("kind") == "field")
    usage_by_subject: Dict[str, Dict[str, Any]] = {}
    for fid in field_ids:
        usage_by_subject[fid] = collect_usage(index, snapshot, fid)
    # Function usage for reader/owner functions (used by inspect packets).
    fn_ids = sorted({str(o.get("entity_id")) for o in snapshot.get("operations") or []
                     if o.get("kind") in ("read", "write") and o.get("entity_id")})
    for fn in fn_ids:
        usage_by_subject[fn] = collect_usage(index, snapshot, fn)
    checklist = derive_checks(snapshot, index, usage_by_subject)
    all_checks = list(checklist.get("checks") or [])
    all_usage = usage_by_subject
    batch_meta: Optional[Dict[str, Any]] = None
    included_checks = all_checks
    if batch_limit is not None:
        limit = max(1, int(batch_limit))
        start = max(0, int(cursor))
        end = min(len(all_checks), start + limit)
        included_checks = all_checks[:end]
        used_subjects = {c.get("subject_id") for c in included_checks}
        all_usage = {sid: u for sid, u in usage_by_subject.items() if sid in used_subjects}
        complete = end >= len(all_checks)
        if not complete:
            batch_meta = {"cursor": end, "limit": limit, "total_checks": len(all_checks),
                          "remaining_checks": len(all_checks) - end, "complete": False}
            checklist = dict(checklist)
            checklist["checks"] = included_checks
            # Keep counts consistent with the published partial slice.
            checklist["summary"] = {
                "total": len(included_checks),
                "finished": sum(1 for c in included_checks if c.get("work_state") == "finished"),
                "blocked": 0, "pending": 0,
                "counterexamples": sum(1 for c in included_checks if c.get("finding") == "counterexample"),
                "closed": sum(1 for c in included_checks if c.get("coverage") == "closed"),
                "partial": sum(1 for c in included_checks if c.get("coverage") == "partial"),
            }
            checklist["next_actions"] = [a for c in included_checks for a in c.get("next_actions") or []]
        else:
            # Final resume chunk yields the same published shape as a full build.
            batch_meta = None
            all_usage = usage_by_subject
    # Packets: one compact directory per field (or per subject with checks).
    packets: Dict[str, Any] = {}
    for fid in field_ids:
        if fid not in all_usage:
            continue
        packets[fid] = _packet_for_field(snapshot, fid, all_usage[fid], included_checks)
    # Impact base: reverse callers/consumers available before any change spec.
    impact_base: Dict[str, Any] = {}
    for fn_id, ent in entities.items():
        if ent.get("kind") != "function":
            continue
        incoming = sorted(set((index.get("call_ops_by_target") or {}).get(fn_id, [])))
        consumers = sorted(set((index.get("relations_by_type") or {}).get("CALLS", {})
                               .get("source", {}).get(fn_id, [])))
        impact_base[fn_id] = {
            "change_review": "not_applicable", "change_scope": "no_change_spec",
            "base_impact_ready": True, "reverse_callers": incoming,
            "observable_exits": [], "tests": [], "write_anchors": [],
            "unknown_frontier": [], "reason": "未提出变更单；仅保存基础反向依赖",
        }
    # Capabilities by frontend/input role.
    files = snapshot.get("files") or []
    caps: Dict[str, Any] = {
        "python": {"available": True, "executed": any((f.get("language") == "python") for f in files),
                   "coverage": "partial", "supported": ["fields", "calls", "expressions"],
                   "unsupported": ["dynamic_method_dispatch", "globals", "full_alias_partitions"],
                   "gaps": ["real_lifecycle_events"]},
        "assembly": {"available": True, "executed": bool(snapshot.get("builds")),
                     "coverage": "partial", "supported": ["stack_slots", "register_versions", "byte_overlap"],
                     "unsupported": ["arbitrary_pointers", "device_memory", "lifecycle_events"],
                     "gaps": ["real_lifecycle_events"]},
    }
    for f in files:
        lang = str(f.get("language") or "unknown")
        if lang not in caps:
            caps[lang] = {"available": False, "executed": False, "coverage": "not_recorded",
                          "supported": [], "unsupported": ["frontend_not_available"],
                          "gaps": ["no_frontend_for_role"]}
    frontiers: List[Dict[str, Any]] = []
    for fid, u in all_usage.items():
        for fr in u.get("frontiers") or []:
            frontiers.append(dict(fr, subject=fid))
    frontiers.extend(checklist.get("next_actions") or [])
    manifest = {
        "schema": PREPROCESS_SCHEMA, "snapshot_id": snapshot.get("id"),
        "analysis_version": snapshot.get("analysis_version") or ANALYSIS_VERSION,
        "rules_version": snapshot.get("rules_version") or RULES_VERSION,
        "template_version": TEMPLATE_VERSION,
        "input_digest": snapshot.get("source_hash"),
        "partition_refs": [],
        "publish_state": "published" if batch_meta is None else "partial",
        "coverage": {
            "closed": False,
            "level": "partial",
            "note": "固定检查已对已建模范围执行；未解析调用、三引用别名、真实生命周期事件等前沿保持缺口，不能声称全工程覆盖闭合",
        },
        "limits": {"states": 2000, "depth": 8, "page": 50, "internal_requests": 0},
        "template_ids": checklist.get("template_ids") or [],
        "template_version_ids": checklist.get("template_ids") or [],
        "internal_requests": 0,
    }
    if batch_meta is not None:
        manifest["batch"] = batch_meta
        manifest["next_cursor"] = batch_meta["cursor"]
    dependencies = {
        "incoming": {fid: {"READS": sorted((index.get("relations_by_type") or {}).get("READS", {})
                                            .get("target", {}).get(fid, [])),
                           "WRITES": sorted((index.get("relations_by_type") or {}).get("WRITES", {})
                                            .get("target", {}).get(fid, []))}
                     for fid in field_ids},
        "source_set_digest": {fid: field_source_digest(snapshot, fid) for fid in field_ids},
        "snapshot_digest": snapshot.get("source_hash"),
    }
    preprocess = {
        "schema": PREPROCESS_SCHEMA,
        "manifest": manifest,
        "capabilities": caps,
        "indexes": index,
        "usage": all_usage,
        "checks": included_checks,
        "check_summary": checklist.get("summary"),
        "template_ids": checklist.get("template_ids") or [],
        "next_actions": checklist.get("next_actions") or [],
        "impact_base": impact_base,
        "packets": packets,
        "dependencies": dependencies,
        "frontiers": frontiers,
        "internal_requests": 0,
    }
    return preprocess


def validate_preprocess(snapshot: Dict[str, Any]) -> List[str]:
    """Validate every evidence endpoint/reference before publication; return errors."""
    errors: List[str] = []
    prep = snapshot.get("preprocess")
    if not isinstance(prep, dict):
        return errors
    entities = {str(e.get("id")) for e in snapshot.get("entities") or [] if isinstance(e, dict)}
    operations = {str(o.get("id")) for o in snapshot.get("operations") or [] if isinstance(o, dict)}
    claims = {str(c.get("id")) for c in snapshot.get("claims") or [] if isinstance(c, dict)}
    relations = {str(r.get("id")) for r in snapshot.get("relations") or [] if isinstance(r, dict)}
    valid = entities | operations | claims | relations

    def check_refs(where: str, refs: Any) -> None:
        for ref in refs or []:
            if str(ref) not in valid:
                errors.append("%s references missing evidence endpoint %s" % (where, ref))

    usage = prep.get("usage") or {}
    for sid, u in usage.items():
        if sid not in entities:
            errors.append("usage subject missing entity %s" % sid)
        check_refs("usage/%s.access_refs" % sid, u.get("access_refs"))
        check_refs("usage/%s.caller_refs" % sid, u.get("caller_refs"))
        check_refs("usage/%s.effect_refs" % sid, u.get("effect_refs"))
        for branch in u.get("storage_evidence") or []:
            for key in ("provider_op", "read_op"):
                if branch.get(key) and branch[key] not in operations:
                    errors.append("storage evidence %s missing %s" % (sid, key))
            for key in ("provider_state", "read_result"):
                if branch.get(key) and not str(branch[key]):
                    errors.append("storage evidence %s missing %s" % (sid, key))
    seen_checks = set()
    for c in prep.get("checks") or []:
        cid = c.get("check_id")
        if not cid or cid in seen_checks:
            errors.append("duplicate/empty check_id %s" % cid)
        seen_checks.add(cid)
        if c.get("subject_id") not in entities:
            errors.append("check %s subject missing %s" % (cid, c.get("subject_id")))
        check_refs("check/%s.supports" % cid, c.get("supports"))
    for fid, packet in (prep.get("packets") or {}).items():
        if fid not in entities:
            errors.append("packet subject missing %s" % fid)
        check_refs("packet/%s.support_refs" % fid, packet.get("support_refs"))
    index = prep.get("indexes") or {}
    for err in index.get("endpoint_errors") or []:
        errors.append("index endpoint error: %s" % err)
    manifest = prep.get("manifest") or {}
    if manifest.get("snapshot_id") and manifest.get("snapshot_id") != snapshot.get("id"):
        errors.append("manifest snapshot_id mismatch")
    # Partition references (if a future build uses external partitions): must resolve.
    for ref in manifest.get("partition_refs") or []:
        pid = ref.get("id") if isinstance(ref, dict) else ref
        partitions = snapshot.get("_partitions") or {}
        if str(pid) not in partitions and not snapshot.get("_partition_embedded"):
            errors.append("missing partition %s" % pid)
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
