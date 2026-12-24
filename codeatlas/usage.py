"""Deterministic usage aggregation from published index + snapshot facts."""
from __future__ import annotations

import hashlib
from typing import Any, Dict, List, Optional


def _pos(op: Dict[str, Any]) -> str:
    return "%s:%s" % (op.get("line"), op.get("col"))


def _fn_name(snapshot: Dict[str, Any], fid: Optional[str]) -> str:
    if not fid:
        return ""
    ent = next((e for e in snapshot.get("entities") or [] if e.get("id") == fid), None)
    return str(ent.get("name")) if ent else fid


def collect_usage(index: Dict[str, Any], snapshot: Dict[str, Any], subject_id: str) -> Dict[str, Any]:
    entities = {str(e.get("id")): e for e in snapshot.get("entities") or [] if isinstance(e, dict)}
    subject = entities.get(subject_id)
    if subject is None:
        return {"subject": subject_id, "found": False, "error": "unresolved_id"}
    if subject.get("kind") not in ("field", "function"):
        rel_ids = []
        for _rtype, table in (index.get("relations_by_type") or {}).items():
            if not isinstance(table, dict):
                continue
            for side, key in (("source", subject_id), ("target", subject_id)):
                rel_ids.extend((table.get(side) or {}).get(key, []))
        rel_ids = sorted(set(rel_ids))
        claim_ids = list(index.get("claims_by_subject", {}).get(subject_id, []))
        return {
            "subject": subject_id, "subject_kind": subject.get("kind"),
            "relation_refs": rel_ids,
            "incoming_call_ops": [], "outgoing_call_ops": [], "callee_refs": [],
            "claim_refs": claim_ids,
            "counters": {"relations": len(rel_ids), "claims": len(claim_ids)},
            "unresolved": {}, "frontiers": [],
            "raw_projection": {"proved_call_sites": [], "candidate_call_sites": []},
        }
    if subject.get("kind") == "field":
        operations = {str(o.get("id")): o for o in snapshot.get("operations") or [] if isinstance(o, dict)}
        rels = {str(r.get("id")): r for r in snapshot.get("relations") or [] if isinstance(r, dict)}
        read_ops = list(index.get("field_reads", {}).get(subject_id, []))
        write_ops = list(index.get("field_writes", {}).get(subject_id, []))
        traces = snapshot.get("field_traces") or {}
        entry_events: Dict[str, int] = {}
        event_refs: List[Dict[str, Any]] = []
        for fn_id, trace in traces.items():
            n = 0
            for ev in trace or []:
                if ev.get("kind") != "read":
                    continue
                src = ev.get("source_op")
                if src in read_ops:
                    n += 1
                    event_refs.append({"entry_id": fn_id, "event_seq": ev.get("seq"),
                                       "source_op": src, "line": ev.get("line"),
                                       "col": ev.get("col"), "location": ev.get("location")})
            if n:
                entry_events[fn_id] = n
        read_entries = sorted(_fn_name(snapshot, fid) for fid in entry_events)
        read_entry_ids = sorted(entry_events)
        read_events = sum(entry_events.values())
        reader_ids = []
        for oid in sorted(read_ops):
            op = operations.get(oid)
            if op and op.get("entity_id"):
                eid = str(op.get("entity_id"))
                if eid not in reader_ids:
                    reader_ids.append(eid)
        # Function-level call graph (reverse: callee -> caller functions via call ops).
        rev_callers: Dict[str, List[str]] = {}
        for oid, op in operations.items():
            if op.get("kind") != "call":
                continue
            owner = str(op.get("entity_id") or "")
            for t in op.get("targets") or []:
                tid = str(t.get("entity_id") or "")
                if owner and tid and owner not in rev_callers.setdefault(tid, []):
                    rev_callers[tid].append(owner)
        direct_caller_ids = sorted({c for rid in reader_ids for c in rev_callers.get(rid, [])})
        # Enumerate simple chains from upstream roots to reader functions (bounded).
        def _all_upstream_chains(fn: str, seen: tuple = (), cap: int = 48) -> List[List[str]]:
            # Enumerate every bounded simple upstream path (root ... -> fn), not
            # just the first caller.  Back-edges stay as separate paths bounded
            # by the visited set.
            if fn in seen:
                return [[fn]]
            callers = [c for c in sorted(rev_callers.get(fn, [])) if c not in seen]
            if not callers:
                return [[fn]]
            out: List[List[str]] = []
            for c in callers:
                for up in _all_upstream_chains(c, seen + (fn,), cap):
                    out.append(up + [fn])
                    if len(out) >= cap:
                        return out
            return out
        PER_READER_PATH_BUDGET = 128
        TOTAL_PATH_BUDGET = 512
        known_chains = []
        paths_truncated = False
        path_frontiers: List[Dict[str, Any]] = []
        for rid in reader_ids:
            raw_chains = _all_upstream_chains(rid, (), PER_READER_PATH_BUDGET)
            if len(raw_chains) >= PER_READER_PATH_BUDGET:
                paths_truncated = True
                represented = {ch[0] for ch in raw_chains if ch}
                missing = [c for c in sorted(rev_callers.get(rid, [])) if c not in represented]
                path_frontiers.append({"kind": "path_budget_truncated", "reader": rid,
                                       "per_reader_budget": PER_READER_PATH_BUDGET,
                                       "missing_callers": missing,
                                       "continuation": {"reader": rid, "missing_callers": missing}})
            for ch in raw_chains:
                if len(ch) > 1 and ch not in known_chains:
                    known_chains.append(ch)
                if len(known_chains) >= TOTAL_PATH_BUDGET:
                    paths_truncated = True
                    path_frontiers.append({"kind": "total_path_budget_truncated",
                                           "total_budget": TOTAL_PATH_BUDGET,
                                           "reader": rid,
                                           "continuation": {"next_reader": rid}})
                    break
            if len(known_chains) >= TOTAL_PATH_BUDGET:
                break
        known_chains.sort(key=lambda ch: (-len(ch), ch))
        longest_chain = known_chains[0] if known_chains else []
        # Call sites to direct reader functions, separated by evidence strength.
        proved_sites: List[str] = []
        candidate_sites: List[str] = []
        proved_ids: List[str] = []
        candidate_ids: List[str] = []
        open_effects: List[Dict[str, Any]] = []
        reader_set = set(reader_ids)
        for oid, op in operations.items():
            if op.get("kind") != "call":
                continue
            targets = op.get("targets") or []
            tids = {str(t.get("entity_id") or "") for t in targets}
            if tids & reader_set:
                certs = {str(t.get("certainty") or "proved") for t in targets if t.get("entity_id") in reader_set}
                if "proved" in certs and "candidate" not in certs and "conditional" not in certs and str(op.get("target_closure")) == "closed":
                    proved_sites.append(_pos(op)); proved_ids.append(oid)
                else:
                    candidate_sites.append(_pos(op)); candidate_ids.append(oid)
            if not targets or str(op.get("target_closure") or "closed") == "open":
                if not (tids & reader_set):
                    open_effects.append({"line": op.get("line"), "col": op.get("col"),
                                         "op": oid, "callee": op.get("callee_name"),
                                         "reason": "外部/未解析调用保留未建模效果，不能虚构读取或宣称用途穷尽"})
        proved_sites = sorted(dict.fromkeys(proved_sites))
        candidate_sites = sorted(dict.fromkeys(candidate_sites))
        open_sorted = sorted(open_effects, key=lambda x: (x.get("line") or 0, x.get("col") or 0, x.get("op") or ""))
        closed = not candidate_sites and not open_sorted and not paths_truncated
        raw = {
            "read_sites": sorted(_pos(operations[o]) for o in read_ops if o in operations),
            "write_sites": sorted(_pos(operations[o]) for o in write_ops if o in operations),
            "read_entries": read_entries, "read_events": read_events,
            "proved_call_sites": proved_sites, "candidate_call_sites": candidate_sites,
        }
        usage = {
            "subject": subject_id,
            "subject_kind": "field",
            "read_sites": sorted(read_ops),
            "write_sites": sorted(write_ops),
            "read_site_positions": raw["read_sites"],
            "write_site_positions": raw["write_sites"],
            "read_entries": read_entries,
            "read_entry_ids": read_entry_ids,
            "read_events": read_events,
            "write_events": sum(1 for ev in (snapshot.get("field_traces") or {}).values()
                                for e in ev or [] if e.get("kind") == "write" and e.get("source_op") in write_ops),
            "direct_reader_functions": sorted(_fn_name(snapshot, fid) for fid in reader_ids),
            "direct_reader_ids": reader_ids,
            "direct_reader_callers": sorted(_fn_name(snapshot, fid) for fid in direct_caller_ids),
            "direct_reader_caller_ids": direct_caller_ids,
            "known_chains": [[_fn_name(snapshot, fid) for fid in ch] for ch in known_chains],
            "known_chain_ids": [list(ch) for ch in known_chains],
            "known_chain": [_fn_name(snapshot, fid) for fid in (longest_chain or [])],
            "known_chain_id": list(longest_chain or []),
            "open_effect_lines": [e.get("line") for e in sorted(open_effects,
                                  key=lambda x: (x.get("line") or 0, x.get("col") or 0,
                                                 x.get("op") or ""))],
            "proved_call_sites": proved_sites,
            "candidate_call_sites": candidate_sites,
            "proved_call_site_ids": sorted(set(proved_ids)),
            "candidate_call_site_ids": sorted(set(candidate_ids)),
            "open_effects": open_sorted,
            "call_coverage_closed": closed,
            "truncated": bool(paths_truncated),
            "paths_truncated": bool(paths_truncated),
            "path_budget": {"per_reader": PER_READER_PATH_BUDGET, "total": TOTAL_PATH_BUDGET,
                            "known_chains": len(known_chains)},
            "path_frontiers": path_frontiers,
            "raw_projection": raw,
            "access_refs": sorted(read_ops) + sorted(write_ops),
            "context_refs": read_entry_ids,
            "caller_refs": sorted(set(proved_ids) | set(candidate_ids)),
            "event_refs": event_refs,
            "value_refs": sorted({str(operations[o].get("id")) for o in read_ops + write_ops if o in operations}),
            "effect_refs": [e["op"] for e in open_sorted],
            "counters": {
                "read_sites": len(read_ops), "write_sites": len(write_ops),
                "read_entries": len(read_entries), "read_events": read_events,
                "proved_call_sites": len(proved_sites),
                "candidate_call_sites": len(candidate_sites),
                "open_effects": len(open_sorted),
            },
            "unresolved": {
                "candidate_call_sites": candidate_sites,
                "open_effects": open_sorted,
                "scope_closure": "missing" if not closed else "not_proven",
            },
            "frontiers": ([{"kind": "candidate_call", "position": p} for p in candidate_sites]
                          + [{"kind": "open_effect", "line": e["line"], "op": e["op"]} for e in open_sorted]
                          + list(path_frontiers)),
            "source_set_digest": hashlib.sha256("|".join(sorted(read_ops)).encode()).hexdigest(),
        }
        # Attach published storage-evidence branches (real frontend subset).
        se = snapshot.get("storage_evidence") or {}
        field_entries = []
        for idx in (se.get("by_field") or {}).get(subject_id, []):
            try:
                field_entries.append(se["entries"][idx])
            except (IndexError, TypeError):
                pass
        usage["storage_evidence"] = field_entries
        return usage
    # Function subject.
    fn_id = subject_id
    callers = list(index.get("call_ops_by_target", {}).get(fn_id, []))
    outgoing = list(index.get("call_ops_by_caller", {}).get(fn_id, []))
    incoming_calls = sorted(set(callers))
    claim_ids = list(index.get("claims_by_subject", {}).get(fn_id, []))
    return {
        "subject": subject_id, "subject_kind": subject.get("kind"),
        "incoming_call_ops": incoming_calls,
        "outgoing_call_ops": sorted(outgoing),
        "callee_refs": sorted(set(t for oid in outgoing for t in (index.get("call_targets_by_op", {}).get(oid) or []))),
        "claim_refs": claim_ids,
        "counters": {"incoming_call_ops": len(incoming_calls), "outgoing_call_ops": len(outgoing),
                     "claims": len(claim_ids)},
        "unresolved": {}, "frontiers": [],
        "raw_projection": {"proved_call_sites": [], "candidate_call_sites": []},
    }
