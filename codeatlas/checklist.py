"""Automatic fixed-check templates C01-C07 (build-time, no model involvement)."""
from __future__ import annotations

import hashlib
from typing import Any, Dict, List, Optional, Sequence, Tuple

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


def _requirement_map(requirements: Optional[Sequence[Dict[str, Any]]]) -> Dict[Tuple[str, str], Dict[str, Any]]:
    out: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for req in requirements or []:
        if not isinstance(req, dict):
            continue
        sid = str(req.get("subject_id") or "")
        obs = str(req.get("observation") or "")
        if sid and obs:
            out[(sid, obs)] = dict(req)
    return out


def derive_checks(snapshot: Dict[str, Any], index: Dict[str, Any],
                  usage_by_subject: Dict[str, Dict[str, Any]],
                  subjects: Optional[Sequence[str]] = None,
                  requirements: Optional[Sequence[Dict[str, Any]]] = None) -> Dict[str, Any]:
    entities = {str(e.get("id")): e for e in snapshot.get("entities") or [] if isinstance(e, dict)}
    operations = {str(o.get("id")): o for o in snapshot.get("operations") or [] if isinstance(o, dict)}
    rels = {str(r.get("id")): r for r in snapshot.get("relations") or [] if isinstance(r, dict)}
    claims = {str(c.get("id")): c for c in snapshot.get("claims") or [] if isinstance(c, dict)}
    subj_filter = set(subjects) if subjects is not None else None
    req_map = _requirement_map(requirements)
    checks: List[Dict[str, Any]] = []

    field_ids = sorted(fid for fid, e in entities.items()
                       if e.get("kind") == "field" and (subj_filter is None or fid in subj_filter))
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
        open_effects = usage.get("open_effects") or []
        call_closed = bool(usage.get("call_coverage_closed"))
        decl = _relation_ids(index, "DECLARES", target=fid)
        access_rels = _relation_ids(index, "READS", target=fid) + _relation_ids(index, "WRITES", target=fid)
        call_rels = sorted({rid for cid in proved_calls + cand_calls
                            for rid in _relation_ids(index, "CALLS", source=cid)})
        checks.append(_base("C01", fid, "%s:identity" % fid, scope, "identity_and_scope",
                            {"declared_field": fid}, "supported", "partial", sorted(set([fid] + decl[:2])),
                            ["scope_closure"], ["incoming:DECLARES:%s" % fid]))
        # C02 all direct accesses.
        c02_support = reads + writes + access_rels[:8]
        c02_missing = ["scope_closure"]
        if cand_calls or open_effects:
            c02_missing.append("unresolved_scope")
        checks.append(_base("C02", fid, "%s:access" % fid, scope, "direct_access",
                            {"read_sites": reads, "write_sites": writes}, "supported", "partial",
                            [x for x in c02_support if x in entities or x in operations or x in rels],
                            c02_missing, ["incoming:READS:%s" % fid, "incoming:WRITES:%s" % fid]))
        # Direct reader set: default publishes only the observed set.  A uniqueness
        # hypothesis must be explicitly registered as a requirement in this build.
        explicit = req_map.get((fid, "direct_reader_functions"))
        assumed = readers[0] if readers else ""
        if explicit is not None and "only" in explicit:
            only = [str(x) for x in explicit.get("only") or []]
            extra_ops = []
            for rid in reads:
                op = operations.get(rid) or {}
                if str(op.get("entity_id") or "") not in only:
                    extra_ops.append(rid)
            direct_finding = "counterexample" if extra_ops else ("supported" if readers else "unknown")
            direct_cov = "closed" if extra_ops else "partial"
            direct_supports = [x for x in extra_ops if x in operations]
            direct_missing = [] if extra_ops else ["scope_closure"]
            direct_next = [] if extra_ops else [{"kind": "scope_closure", "subject": fid,
                                                 "needs": "scope",
                                                 "reason": "缺少范围闭合证明；未再发现不代表全范围唯一"}]
            requirement = {"only": only, "observed_readers": sorted(readers)}
        else:
            direct_finding = "supported" if readers else "unknown"
            direct_cov = "partial"
            direct_supports = [x for x in reads if x in operations]
            direct_missing = ["scope_closure"]
            direct_next = [] if readers else [{"kind": "reader_set", "subject": fid,
                                               "needs": "binding", "reason": "尚未得到直接读取者集合"}]
            requirement = {"observed_readers": sorted(readers)}
        checks.append(_base("C02", fid, "%s:direct_readers" % fid, scope,
                            "direct_reader_functions", requirement, direct_finding,
                            direct_cov, direct_supports, direct_missing,
                            ["incoming:READS:%s" % fid], direct_next))
        # C03 call contexts to/from readers and unresolved calls.
        c03_support = [x for x in (proved_calls + cand_calls + call_rels) if x in operations or x in rels]
        c03_missing = []
        if cand_calls:
            c03_missing.append("candidate_call_binding")
        if open_effects:
            c03_missing.append("unresolved_effect")
        if not call_closed and not c03_missing:
            c03_missing.append("scope_closure")
        if call_closed and not c03_missing:
            c03_missing.append("scope_closure")  # call closure is scoped, not global proof
        checks.append(_base("C03", fid, "%s:calls" % fid, scope, "call_context",
                            {"direct_readers": readers, "proved_call_sites": proved_calls,
                             "candidate_call_sites": list(usage.get("candidate_call_sites") or [])},
                            "supported" if (proved_calls or readers) else "unknown",
                            "closed" if call_closed and not c03_missing else "partial",
                            c03_support, c03_missing,
                            ["incoming:CALLS:%s" % rid for rid in readers[:4]],
                            [{"kind": "resolve_binding", "site": s, "needs": "binding"}
                             for s in sorted(usage.get("candidate_call_sites") or [])]
                            + [{"kind": "investigate_unknown_effect", "op": e.get("op"), "line": e.get("line"),
                                "needs": "effect_contract"} for e in open_effects[:4]]))
        # C04 value flow.
        flow_events = list(usage.get("event_refs") or [])
        checks.append(_base("C04", fid, "%s:value_flow" % fid, scope, "value_flow",
                            {"reads": reads, "writes": writes, "read_events": usage.get("read_events", 0)},
                            "supported", "partial", reads + writes,
                            ["value_destination_closure", "scope_closure"],
                            ["incoming:READS:%s" % fid, "incoming:WRITES:%s" % fid],
                            [{"kind": "value_flow_boundary", "subject": fid, "needs": "value_flow"}]))
        # C05 behavior/difference.
        behavior_support = []
        for fn in reader_ids + readers:
            for cid in index.get("claims_by_subject", {}).get(fn, []):
                c = claims.get(cid, {})
                if c.get("subject") == fn and c.get("predicate") in ("normal_return", "returns_zero",
                                                                    "returns_input", "returns_double"):
                    behavior_support.append(cid)
        behavior_support = sorted(set(behavior_support))
        checks.append(_base("C05", fid, "%s:behavior" % fid, scope, "behavior_and_difference",
                            {"entries": sorted(set(readers + reader_ids))},
                            "supported" if behavior_support else "unknown", "partial",
                            behavior_support, ["behavior_domain_closure", "scope_closure"],
                            ["incoming:CALLS:%s" % rid for rid in readers[:4]]))
        # C06 external clues: no external material indexed yet; record explicit gap.
        file_anchor = "file:" + str(ent.get("path") or "") if "file:" + str(ent.get("path") or "") in entities else None
        checks.append(_base("C06", fid, "%s:external_clues" % fid, scope, "external_clues",
                            {"source_anchors": [file_anchor] if file_anchor else []},
                            "unknown", "partial", [file_anchor] if file_anchor else [],
                            ["external_clue_index"], [],
                            [{"kind": "index_external_clues", "subject": fid,
                              "needs": "artifact_or_scope"}]))
        # C07 maintenance impact base (no change spec yet).
        caller_support = [x for x in proved_calls + cand_calls if x in operations]
        c7 = _base("C07", fid, "%s:impact_base" % fid, scope, "impact_base",
                   {"change_spec": None}, "supported", "partial",
                   caller_support + ([file_anchor] if file_anchor else []),
                   ["scope_closure", "test_mapping"],
                   ["incoming:CALLS:%s" % rid for rid in readers[:4]])
        c7["change_review"] = "not_applicable"; c7["change_scope"] = "no_change_spec"
        c7["base_impact_ready"] = True
        checks.append(c7)

    # Functions: every function gets identity/call/behavior/impact checks.
    function_ids = sorted(fid for fid, e in entities.items()
                          if e.get("kind") == "function" and (subj_filter is None or fid in subj_filter))
    for fn in function_ids:
        ent = entities[fn]
        scope = {"snapshot": snapshot.get("id"), "path": ent.get("path"), "subject": fn}
        incoming = list((index.get("call_ops_by_target") or {}).get(fn, []))
        outgoing = list((index.get("call_ops_by_caller") or {}).get(fn, []))
        open_calls = []
        candidate_calls = []
        for oid in outgoing:
            op = operations.get(oid) or {}
            targets = op.get("targets") or []
            if str(op.get("target_closure") or "") != "closed" or not targets:
                open_calls.append(oid)
            elif any(str(t.get("certainty") or "proved") != "proved" for t in targets):
                candidate_calls.append(oid)
        incoming_candidates = []
        for rid in _relation_ids(index, "CALLS", target=fn):
            rel = rels.get(rid) or {}
            if str(rel.get("certainty") or "") not in ("proved", "verified"):
                incoming_candidates.append(rid)
        claim_ids = sorted(index.get("claims_by_subject", {}).get(fn, []))
        write_ops = sorted(oid for oid in (index.get("ops_by_entity") or {}).get(fn, [])
                           if (operations.get(oid) or {}).get("kind") == "write")
        checks.append(_base("C01", fn, "%s:identity" % fn, scope, "identity_and_scope",
                            {"defined_function": fn}, "supported", "partial", [fn],
                            ["scope_closure"], []))
        c3_missing = []
        if open_calls:
            c3_missing.append("unresolved_effect")
        if candidate_calls or incoming_candidates:
            c3_missing.append("candidate_call_binding")
        if not c3_missing:
            c3_missing.append("scope_closure")
        c3_cov = "closed" if not open_calls and not candidate_calls and not incoming_candidates and (incoming or outgoing) else "partial"
        c3_finding = "unknown" if (open_calls or candidate_calls or incoming_candidates) else (
            "supported" if (incoming or outgoing) else "unknown")
        c3_next = ([{"kind": "investigate_unknown_effect", "op": oid, "needs": "effect_contract"}
                    for oid in open_calls]
                   + [{"kind": "resolve_binding", "op": oid, "needs": "binding"}
                      for oid in candidate_calls])
        checks.append(_base("C03", fn, "%s:call_context" % fn, scope, "call_context",
                            {"callers": incoming, "callees": outgoing,
                             "open_callees": open_calls},
                            c3_finding, c3_cov, incoming + outgoing,
                            c3_missing, ["incoming:CALLS:%s" % fn], c3_next))
        c5 = _base("C05", fn, "%s:behavior" % fn, scope, "behavior_and_difference",
                   {"claims": claim_ids}, "supported" if claim_ids else "unknown",
                   "partial", claim_ids, ["scope_closure"] if claim_ids else ["behavior_evidence"],
                   ["incoming:CALLS:%s" % fn])
        checks.append(c5)
        c7 = _base("C07", fn, "%s:impact_base" % fn, scope, "impact_base",
                   {"change_spec": None}, "supported", "partial",
                   incoming + outgoing + write_ops, ["scope_closure", "test_mapping"],
                   ["incoming:CALLS:%s" % fn])
        c7.update({"change_review": "not_applicable", "change_scope": "no_change_spec",
                   "base_impact_ready": True, "write_anchors": write_ops,
                   "unknown_frontier": open_calls + candidate_calls})
        checks.append(c7)

    # Other first-class value/state/storage subjects receive identity + flow checks.
    other_ids = sorted(fid for fid, e in entities.items()
                       if e.get("kind") in ("value_version", "state_version", "storage_location")
                       and (subj_filter is None or fid in subj_filter))
    for eid in other_ids:
        ent = entities[eid]
        scope = {"snapshot": snapshot.get("id"), "path": ent.get("path"), "subject": eid}
        rel_set = set()
        for _table in (index.get("relations_by_type") or {}).values():
            if isinstance(_table, dict):
                rel_set.update((_table.get("target") or {}).get(eid, []))
                rel_set.update((_table.get("source") or {}).get(eid, []))
        rels_in = sorted(rel_set)
        checks.append(_base("C01", eid, "%s:identity" % eid, scope, "identity_and_scope",
                            {"defined_entity": eid, "kind": ent.get("kind")}, "supported",
                            "partial", [eid] + rels_in[:6], ["scope_closure"], []))
        checks.append(_base("C04", eid, "%s:value_flow" % eid, scope, "value_flow",
                            {"entity": eid}, "supported", "partial",
                            rels_in[:10], ["value_destination_closure", "scope_closure"], []))
    checks.sort(key=lambda c: (c.get("subject_id") or "", c.get("template_id") or "",
                               c.get("observation") or "", c.get("check_id") or ""))
    template_ids = sorted({c.get("template_id") for c in checks})
    return {
        "schema": "checklist-1", "template_version": "checks-v0.6-1",
        "templates": TEMPLATES, "template_ids": template_ids, "checks": checks,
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
