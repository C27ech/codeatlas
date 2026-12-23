"""Automatic fixed-check templates C01-C07 (build-time, no model involvement)."""
from __future__ import annotations

import hashlib
from typing import Any, Dict, List, Optional, Tuple

TEMPLATES = ["C01", "C02", "C03", "C04", "C05", "C06", "C07"]
TITLES = {
    "C01": "identity_and_scope", "C02": "direct_access", "C03": "call_context",
    "C04": "value_flow", "C05": "behavior_and_difference", "C06": "external_clues",
    "C07": "maintenance_impact_base",
}


def _base(template: str, subject: str, check_id: str, scope: Dict[str, Any], observation: str,
          requirement: Any, finding: str, coverage: str, supports: List[str],
          missing: Optional[List[str]] = None, depends_on: Optional[List[str]] = None,
          next_actions: Optional[List[Dict[str, Any]]] = None,
          work_state: str = "finished") -> Dict[str, Any]:
    return {
        "template_id": template, "template_ref": "check:" + template, "title": TITLES[template],
        "check_id": check_id, "subject_id": subject, "scope": scope,
        "observation": observation, "requirement": requirement,
        "work_state": work_state, "coverage": coverage, "finding": finding,
        "supports": supports, "missing": list(missing or []),
        "depends_on": list(depends_on or []), "next_actions": list(next_actions or []),
        "interpretation_refs": [],
    }


def _relation_ids(index: Dict[str, Any], rtype: str, target: Optional[str] = None,
                  source: Optional[str] = None) -> List[str]:
    table = (index.get("relations_by_type") or {}).get(rtype) or {"source": {}, "target": {}}
    ids: List[str] = []
    if target:
        ids.extend(table.get("target", {}).get(target, []))
    if source:
        ids.extend(table.get("source", {}).get(source, []))
    return sorted(set(ids))


def derive_checks(snapshot: Dict[str, Any], index: Dict[str, Any],
                  usage_by_subject: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    entities = {str(e.get("id")): e for e in snapshot.get("entities") or [] if isinstance(e, dict)}
    operations = {str(o.get("id")): o for o in snapshot.get("operations") or [] if isinstance(o, dict)}
    rels = {str(r.get("id")): r for r in snapshot.get("relations") or [] if isinstance(r, dict)}
    claims = {str(c.get("id")): c for c in snapshot.get("claims") or [] if isinstance(c, dict)}
    checks: List[Dict[str, Any]] = []
    field_ids = sorted(fid for fid, e in entities.items() if e.get("kind") == "field")
    for fid in field_ids:
        ent = entities[fid]
        usage = usage_by_subject.get(fid) or {}
        if "subject" not in usage:
            continue
        scope = {"snapshot": snapshot.get("id"), "path": ent.get("path"), "subject": fid}
        reads = list(usage.get("read_sites") or [])
        writes = list(usage.get("write_sites") or [])
        readers = list(usage.get("direct_reader_ids") or [])
        reader_ids = list(usage.get("read_entry_ids") or [])
        proved_calls = list(usage.get("proved_call_site_ids") or [])
        cand_calls = list(usage.get("candidate_call_site_ids") or [])
        open_effects = list(usage.get("open_effects") or [])
        call_closed = bool(usage.get("call_coverage_closed"))
        decl = _relation_ids(index, "DECLARES", target=fid)
        access_rels = _relation_ids(index, "READS", target=fid) + _relation_ids(index, "WRITES", target=fid)
        call_rels = sorted({rid for cid in proved_calls + cand_calls
                            for rid in _relation_ids(index, "CALLS", source=cid)})
        missing_all = ["scope_closure"] if not call_closed or True else []
        s1 = sorted(set([fid] + decl[:2]))
        checks.append(_base("C01", fid, "%s:identity" % fid, scope, "identity_and_scope",
                            {"declared_field": fid}, "supported", "partial", s1,
                            ["scope_closure"], ["incoming:DECLARES:%s" % fid]))
        # C02 main access record.
        c02_support = reads + writes + access_rels[:8]
        c02_missing = ["scope_closure"]
        if cand_calls or open_effects:
            c02_missing.append("unresolved_scope")
        checks.append(_base("C02", fid, "%s:access" % fid, scope, "direct_access",
                            {"read_sites": reads, "write_sites": writes}, "supported", "partial",
                            [x for x in c02_support if x in entities or x in operations or x in rels],
                            c02_missing, ["incoming:READS:%s" % fid, "incoming:WRITES:%s" % fid]))
        # C02 uniqueness / direct-reader counterexample check (source-set dependent).
        assumed = readers[0] if readers else ""
        extra_ops = [r for r in reads if str((operations.get(r) or {}).get("entity_id")) != assumed]
        direct_finding = "counterexample" if extra_ops else ("supported" if readers else "unknown")
        c02_direct_missing = [] if extra_ops else ["scope_closure"]
        checks.append(_base("C02", fid, "%s:direct_readers" % fid, scope,
                            "direct_reader_functions",
                            {"only": [assumed] if assumed else []}, direct_finding,
                            "closed" if extra_ops else "partial",
                            [x for x in extra_ops if x in operations],
                            c02_direct_missing,
                            ["incoming:READS:%s" % fid],
                            [] if extra_ops else [{"kind": "scope_closure", "subject": fid,
                                                   "needs": "scope", "reason": "缺少范围闭合证明，不能仅凭未再发现就断言唯一"}]))
        # C03 calls / entry contexts.
        c03_support = [x for x in (proved_calls + cand_calls + call_rels) if x in operations or x in rels]
        c03_missing = []
        if cand_calls:
            c03_missing.append("candidate_call_binding")
        if open_effects:
            c03_missing.append("unresolved_effect")
        if not call_closed and not c03_missing:
            c03_missing.append("scope_closure")
        checks.append(_base("C03", fid, "%s:calls" % fid, scope, "call_context",
                            {"direct_readers": readers, "proved_call_sites": proved_calls},
                            "supported" if (proved_calls or readers) else "unknown",
                            "closed" if call_closed and not c03_missing else "partial",
                            c03_support, c03_missing,
                            ["incoming:CALLS:%s" % rid for rid in readers[:4]],
                            [{"kind": "resolve_binding", "site": s, "needs": "binding"}
                             for s in sorted(usage.get("candidate_call_sites") or [])]))
        # C04 value flow in/out.
        flow_events = list(usage.get("event_refs") or [])
        checks.append(_base("C04", fid, "%s:value_flow" % fid, scope, "value_flow",
                            {"reads": reads, "writes": writes}, "supported",
                            "partial", reads + writes,
                            ["value_destination_closure", "scope_closure"],
                            ["incoming:READS:%s" % fid, "incoming:WRITES:%s" % fid],
                            [{"kind": "value_flow_boundary", "subject": fid, "needs": "value_flow"}]))
        # C05 behavior / difference.
        behavior_support = []
        for fn in reader_ids + readers:
            for cid, c in claims.items():
                if c.get("subject") == fn and c.get("predicate") in ("normal_return", "returns_zero",
                                                                    "returns_input", "returns_double"):
                    behavior_support.append(cid)
        behavior_support = sorted(set(behavior_support))
        checks.append(_base("C05", fid, "%s:behavior" % fid, scope, "behavior_and_difference",
                            {"entries": sorted(set(readers + reader_ids))},
                            "supported" if behavior_support else "unknown", "partial",
                            behavior_support, ["behavior_domain_closure", "scope_closure"],
                            ["incoming:CALLS:%s" % rid for rid in readers[:4]]))
        # C06 external clues: none indexed yet; keep explicit gap.
        file_anchor = "file:" + str(ent.get("path") or "") if "file:" + str(ent.get("path") or "") in entities else None
        checks.append(_base("C06", fid, "%s:external_clues" % fid, scope, "external_clues",
                            {"source_anchors": [file_anchor] if file_anchor else []},
                            "unknown", "partial", [file_anchor] if file_anchor else [],
                            ["external_clue_index"],
                            [], [{"kind": "index_external_clues", "subject": fid,
                                  "needs": "artifact_or_scope"}]))
        # C07 maintenance impact base (no change spec yet).
        caller_support = [x for x in proved_calls + cand_calls if x in operations]
        checks.append(_base("C07", fid, "%s:impact_base" % fid, scope, "impact_base",
                            {"change_spec": None}, "supported", "partial",
                            caller_support + ([file_anchor] if file_anchor else []),
                            ["scope_closure", "test_mapping"],
                            ["incoming:CALLS:%s" % rid for rid in readers[:4]]))
        checks[-1]["change_review"] = "not_applicable"
        checks[-1]["change_scope"] = "no_change_spec"
        checks[-1]["base_impact_ready"] = True

    # Compact function-level checks for entries that participate in field usage.
    function_ids = sorted({fid for fid, e in entities.items() if e.get("kind") == "function"
                           and (fid in (index.get("call_ops_by_target") or {})
                                or any(c.get("subject") == fid for c in claims.values()))})
    for fn in function_ids[:120]:
        ent = entities[fn]
        scope = {"snapshot": snapshot.get("id"), "path": ent.get("path"), "subject": fn}
        incoming = list((index.get("call_ops_by_target") or {}).get(fn, []))
        outgoing = [oid for oid, op in operations.items() if op.get("entity_id") == fn and op.get("kind") == "call"]
        claim_ids = sorted(cid for cid, c in claims.items() if c.get("subject") == fn)
        checks.append(_base("C01", fn, "%s:identity" % fn, scope, "identity_and_scope",
                            {"defined_function": fn}, "supported", "closed", [fn], [], []))
        checks.append(_base("C03", fn, "%s:call_context" % fn, scope, "call_context",
                            {"callers": incoming, "callees": outgoing},
                            "supported" if (incoming or outgoing) else "unknown",
                            "closed" if outgoing or not incoming else "partial",
                            incoming + outgoing,
                            [] if outgoing or not incoming else ["caller_context"],
                            ["incoming:CALLS:%s" % fn]))
        checks.append(_base("C05", fn, "%s:behavior" % fn, scope, "behavior_and_difference",
                            {"claims": claim_ids}, "supported" if claim_ids else "unknown",
                            "partial", claim_ids, [] if claim_ids else ["behavior_evidence"],
                            ["incoming:CALLS:%s" % fn]))
        c7 = _base("C07", fn, "%s:impact_base" % fn, scope, "impact_base",
                   {"change_spec": None}, "supported", "partial", incoming + outgoing,
                   ["test_mapping"], ["incoming:CALLS:%s" % fn])
        c7["change_review"] = "not_applicable"; c7["change_scope"] = "no_change_spec"
        c7["base_impact_ready"] = True
        checks.append(c7)
    checks.sort(key=lambda c: (c.get("subject_id") or "", c.get("template_id") or "",
                               c.get("observation") or "", c.get("check_id") or ""))
    template_ids = sorted({c.get("template_id") for c in checks})
    return {
        "schema": "checklist-1",
        "template_version": "checks-v0.6-1",
        "templates": TEMPLATES,
        "template_ids": template_ids,
        "checks": checks,
        "summary": {
            "total": len(checks),
            "finished": sum(1 for c in checks if c.get("work_state") == "finished"),
            "blocked": sum(1 for c in checks if c.get("work_state") == "blocked"),
            "pending": sum(1 for c in checks if c.get("work_state") == "pending"),
            "counterexamples": sum(1 for c in checks if c.get("finding") == "counterexample"),
            "closed": sum(1 for c in checks if c.get("coverage") == "closed"),
            "partial": sum(1 for c in checks if c.get("coverage") == "partial"),
        },
        "next_actions": [a for c in checks for a in c.get("next_actions") or []],
        "blocked": [],
    }


def field_source_digest(snapshot: Dict[str, Any], field_id: str) -> str:
    read_ids = sorted(str(o.get("id")) for o in snapshot.get("operations") or []
                      if o.get("kind") == "read" and o.get("field_entity") == field_id)
    return hashlib.sha256("|".join(read_ids).encode()).hexdigest()
