"""Deterministic usage aggregation from published index + snapshot facts."""
from __future__ import annotations

import hashlib
from typing import Any, Dict, List

from . import effect_views


def _pos(op: Dict[str, Any]) -> str:
    return "%s:%s" % (op.get("line"), op.get("col"))


class UsageContext:
    """One set of lookup tables per build, never shared between snapshots."""

    def __init__(self, snapshot):
        self.entities = {str(e.get("id")): e for e in snapshot.get("entities") or [] if isinstance(e, dict)}
        self.operations = {str(o.get("id")): o for o in snapshot.get("operations") or [] if isinstance(o, dict)}
        self.reverse = {}
        self.read_events = {}
        self.writes = {}
        self.calls = {}
        for oid, op in self.operations.items():
            if op.get("kind") != "call":
                continue
            owner = op.get("entity_id")
            for target in op.get("targets") or []:
                tid = target.get("entity_id")
                if tid:
                    self.calls.setdefault(tid, set()).add(oid)
                    if owner:
                        self.reverse.setdefault(tid, set()).add(owner)
        for fn_id, trace in (snapshot.get("field_traces") or {}).items():
            for ev in trace or []:
                src = ev.get("source_op")
                if ev.get("kind") == "write":
                    self.writes[src] = self.writes.get(src, 0) + 1
                elif ev.get("kind") == "read":
                    field = self.operations.get(src, {}).get("field_entity")
                    if field:
                        self.read_events.setdefault(field, []).append({
                            "entry_id": fn_id, "event_seq": ev.get("seq"), "source_op": src,
                            "line": ev.get("line"), "col": ev.get("col"), "location": ev.get("location")})
        self.effects = effect_views.open_call_table(self.operations.values())
        self.open_ids = {r[2] for r in self.effects}
        count = sum(e.get("kind") == "field" for e in self.entities.values())
        self.shared = len(self.effects) * count > effect_views.SHARE_AFTER


def upstream_chains(reader, reverse, cap=128):
    """Iterative DFS in the original lexical order, including the cycle boundary."""
    path = [reader]
    active = {reader}
    stack = [iter(sorted(reverse.get(reader, ())))]
    out = []
    while stack:
        caller = next(stack[-1], None)
        if caller is None:
            stack.pop()
            active.remove(path.pop())
        elif caller == path[-1]:
            # A self-edge was permitted once in the recursive traversal.
            out.append([caller] + path[::-1])
        elif caller not in active:
            callers = [x for x in sorted(reverse.get(caller, ())) if x not in active]
            if callers:
                path.append(caller)
                active.add(caller)
                stack.append(iter(callers))
            else:
                out.append([caller] + path[::-1])
        if len(out) >= cap:
            break
    return out or [[reader]]


def collect_usage(index: Dict[str, Any], snapshot: Dict[str, Any], subject_id: str, *,
                  context=None) -> Dict[str, Any]:
    ctx = context if context is not None else UsageContext(snapshot)
    entities = ctx.entities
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
        operations = ctx.operations
        read_ops = list(index.get("field_reads", {}).get(subject_id, []))
        write_ops = list(index.get("field_writes", {}).get(subject_id, []))
        event_refs = ctx.read_events.get(subject_id, [])
        entry_events = {ev["entry_id"] for ev in event_refs}
        def fn_name(fid):
            return str(entities[fid].get("name")) if fid in entities else fid
        read_entries = sorted(fn_name(fid) for fid in entry_events)
        read_entry_ids = sorted(entry_events)
        read_events = len(event_refs)
        reader_ids = list(dict.fromkeys(operations[oid]["entity_id"] for oid in sorted(read_ops)
                                       if operations.get(oid, {}).get("entity_id")))
        rev_callers = ctx.reverse
        direct_caller_ids = sorted({c for rid in reader_ids for c in rev_callers.get(rid, ())})
        PER_READER_PATH_BUDGET = 128
        TOTAL_PATH_BUDGET = 512
        known_chains = []
        paths_truncated = False
        path_frontiers: List[Dict[str, Any]] = []
        for rid in reader_ids:
            raw_chains = upstream_chains(rid, rev_callers, PER_READER_PATH_BUDGET)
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
        reader_set = set(reader_ids)
        observed = {oid for rid in reader_ids for oid in ctx.calls.get(rid, ())}
        excluded = frozenset(ctx.open_ids.intersection(observed))
        open_count = len(ctx.effects) - len(excluded)
        for oid in observed:
            op = operations[oid]
            certs = {t.get("certainty") or "proved" for t in op["targets"]
                     if t.get("entity_id") in reader_set}
            if ("proved" in certs and "candidate" not in certs and "conditional" not in certs
                    and op.get("target_closure") == "closed"):
                proved_sites.append(_pos(op))
                proved_ids.append(oid)
            else:
                candidate_sites.append(_pos(op))
                candidate_ids.append(oid)
        proved_sites = sorted(dict.fromkeys(proved_sites))
        candidate_sites = sorted(dict.fromkeys(candidate_sites))
        closed = not candidate_sites and not open_count and not paths_truncated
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
            "write_events": sum(ctx.writes.get(oid, 0) for oid in write_ops),
            "direct_reader_functions": sorted(fn_name(fid) for fid in reader_ids),
            "direct_reader_ids": reader_ids,
            "direct_reader_callers": sorted(fn_name(fid) for fid in direct_caller_ids),
            "direct_reader_caller_ids": direct_caller_ids,
            "known_chains": [[fn_name(fid) for fid in ch] for ch in known_chains],
            "known_chain_ids": [list(ch) for ch in known_chains],
            "known_chain": [fn_name(fid) for fid in (longest_chain or [])],
            "known_chain_id": list(longest_chain or []),
            "proved_call_sites": proved_sites,
            "candidate_call_sites": candidate_sites,
            "proved_call_site_ids": sorted(set(proved_ids)),
            "candidate_call_site_ids": sorted(set(candidate_ids)),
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
            "counters": {
                "read_sites": len(read_ops), "write_sites": len(write_ops),
                "read_entries": len(read_entries), "read_events": read_events,
                "proved_call_sites": len(proved_sites),
                "candidate_call_sites": len(candidate_sites),
                "open_effects": open_count,
            },
            "unresolved": {
                "candidate_call_sites": candidate_sites,
                "scope_closure": "missing" if not closed else "not_proven",
            },
            "source_set_digest": hashlib.sha256("|".join(sorted(read_ops)).encode()).hexdigest(),
        }
        effect_views.attach_views(usage, ctx.effects, excluded, ctx.shared)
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
