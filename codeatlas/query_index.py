"""Read-only, persisted indexes built before the first query (P11a)."""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Optional


def build_index(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    entities = {str(e.get("id")): e for e in snapshot.get("entities") or [] if isinstance(e, dict) and e.get("id")}
    operations = {str(o.get("id")): o for o in snapshot.get("operations") or [] if isinstance(o, dict) and o.get("id")}
    claims = {str(c.get("id")): c for c in snapshot.get("claims") or [] if isinstance(c, dict) and c.get("id")}
    relations: Dict[str, Dict[str, Any]] = {}
    by_type: Dict[str, Dict[str, Dict[str, List[str]]]] = {}
    endpoint_errors: List[Dict[str, str]] = []
    for r in snapshot.get("relations") or []:
        if not isinstance(r, dict) or not r.get("id"):
            continue
        rid = str(r["id"])
        relations[rid] = r
        rtype = str(r.get("type") or "")
        src, tgt = str(r.get("source") or ""), str(r.get("target") or "")
        if rtype not in by_type:
            by_type[rtype] = {"source": {}, "target": {}}
        by_type[rtype]["source"].setdefault(src, []).append(rid)
        by_type[rtype]["target"].setdefault(tgt, []).append(rid)
        if rtype != "CONTAINS" and (src not in entities and src not in operations):
            endpoint_errors.append({"relation": rid, "endpoint": "source", "id": src})
        if tgt not in entities and tgt not in operations:
            endpoint_errors.append({"relation": rid, "endpoint": "target", "id": tgt})
    owner_by_op = {oid: str(op.get("entity_id") or "") for oid, op in operations.items()}
    op_by_id = operations
    field_reads: Dict[str, List[str]] = {}
    field_writes: Dict[str, List[str]] = {}
    for fid, ent in entities.items():
        if ent.get("kind") == "field":
            field_reads[fid] = []
            field_writes[fid] = []
    for oid, op in sorted(operations.items()):
        fid = op.get("field_entity")
        if fid in field_reads:
            if op.get("kind") == "read":
                field_reads[fid].append(oid)
            elif op.get("kind") == "write":
                field_writes[fid].append(oid)
    events_by_op: Dict[str, List[Dict[str, Any]]] = {}
    for fn_id, trace in (snapshot.get("field_traces") or {}).items():
        for ev in trace or []:
            oid = ev.get("source_op")
            if oid:
                events_by_op.setdefault(str(oid), []).append({
                    "entry_id": fn_id, "seq": ev.get("seq"), "kind": ev.get("kind"),
                    "line": ev.get("line"), "col": ev.get("col"),
                    "location": ev.get("location"), "object_id": ev.get("object_id"),
                    "caller": ev.get("caller"),
                })
    call_edges: Dict[str, List[str]] = {}
    call_targets: Dict[str, List[str]] = {}
    for oid, op in operations.items():
        if op.get("kind") != "call":
            continue
        for t in op.get("targets") or []:
            tid = str(t.get("entity_id") or "")
            if tid:
                call_edges.setdefault(tid, []).append(oid)
                call_targets.setdefault(oid, []).append(tid)
    call_ops_by_caller: Dict[str, List[str]] = {}
    ops_by_entity: Dict[str, List[str]] = {}
    claims_by_subject: Dict[str, List[str]] = {}
    for oid, op in operations.items():
        ent = str(op.get("entity_id") or "")
        if ent:
            ops_by_entity.setdefault(ent, []).append(oid)
            if op.get("kind") == "call":
                call_ops_by_caller.setdefault(ent, []).append(oid)
    for cid, cl in claims.items():
        subj = str(cl.get("subject") or "")
        if subj:
            claims_by_subject.setdefault(subj, []).append(cid)
    incoming: Dict[str, List[str]] = {}
    for rtype, table in by_type.items():
        for tgt, rids in table.get("target", {}).items():
            incoming.setdefault(tgt, []).extend(rids)
    index = {
        "schema": "query-index-1",
        "snapshot_id": snapshot.get("id"),
        "analysis_version": snapshot.get("analysis_version"),
        "entity_kinds": {},
        "operation_kinds": {},
        "relation_counts": {t: len(by_type[t]["target"]) for t in by_type},
        "relations_by_type": by_type,
        "owner_by_op": owner_by_op,
        "events_by_op": events_by_op,
        "field_reads": field_reads,
        "field_writes": field_writes,
        "call_ops_by_target": {k: sorted(set(v)) for k, v in call_edges.items()},
        "call_ops_by_caller": {k: sorted(set(v)) for k, v in call_ops_by_caller.items()},
        "ops_by_entity": {k: sorted(set(v)) for k, v in ops_by_entity.items()},
        "claims_by_subject": {k: sorted(set(v)) for k, v in claims_by_subject.items()},
        "call_targets_by_op": call_targets,
        "incoming_by_target": {k: sorted(set(v)) for k, v in incoming.items()},
        "endpoint_errors": endpoint_errors,
    }
    for eid, ent in entities.items():
        index["entity_kinds"].setdefault(str(ent.get("kind") or ""), []).append(eid)
    for oid, op in operations.items():
        index["operation_kinds"].setdefault(str(op.get("kind") or ""), []).append(oid)
    for k in index["entity_kinds"]:
        index["entity_kinds"][k].sort()
    for k in index["operation_kinds"]:
        index["operation_kinds"][k].sort()
    index["digest"] = hashlib.sha256(json.dumps({
        "relations": sorted(relations), "events": {k: len(v) for k, v in events_by_op.items()},
        "reads": field_reads, "writes": field_writes,
    }, sort_keys=True).encode("utf-8")).hexdigest()
    return index
