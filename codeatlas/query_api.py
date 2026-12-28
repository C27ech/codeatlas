"""Structured read-only query executor (ca-query-1), reading published materials only.

This module deliberately does not import the Python/assembly evaluators,
snapshot builder, preprocessing runner, old natural-language search planner or
any model client.  A query may only select, combine and page through records
already present in the published snapshot/preprocess block.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import re
from typing import Any, Dict, List, Optional, Tuple

VERSION = "ca-query-1"
TOP_KEYS = {"v", "snapshot", "op", "args", "scope", "limit", "cursor"}
OPS = {"describe", "lookup", "walk", "match", "inspect", "impact", "diff"}
UNSUPPORTED = {"match", "impact", "diff"}
SCOPE_KEYS = {"entry_id", "build_id", "view_id", "path_edges", "guard_ids"}
EDGES = {"CALLS", "READS", "WRITES", "FLOWS_TO", "CONTAINS", "USES", "DEFINES",
         "STATE_IN", "STATE_OUT", "VERSION_OF", "CONTENT", "MAPS_TO"}
PARTS = {"source", "definition", "context", "support", "guards", "gaps", "effects", "alternatives"}
KINDS = {"function", "field", "file", "callsite", "group", "artifact", "operation",
         "value_version", "state_version", "symbol"}
EVIDENCE = {"verified", "partitioned"}
DOMAINS = {"math_int", "u32_mod", "u64_mod"}
NAMESPACES = {"symbol", "literal", "concept", "alias"}
MATCHES = {"exact", "prefix"}


def _err(snapshot: Any, code: str, message: str, request: Optional[Dict[str, Any]] = None,
         executed: bool = False, **extra: Any) -> Dict[str, Any]:
    out = {"snapshot": (request or {}).get("snapshot") if isinstance(request, dict) else snapshot,
           "status": "error", "error": code, "message": message, "executed": bool(executed),
           "applied": extra.pop("applied", {}), "unapplied": extra.pop("unapplied", {}),
           "rows": extra.pop("rows", []), "candidates": extra.pop("candidates", []),
           "gaps": extra.pop("gaps", []), "coverage": extra.pop("coverage", {"indexed": False, "closed": False}),
           "page": extra.pop("page", {"complete": False, "cursor": None})}
    out.update(extra)
    return out


def _nonempty_id(v: Any) -> bool:
    return isinstance(v, str) and 1 <= len(v) <= 256 and bool(v.strip())


def _id_list(v: Any, maxlen: int = 32, allow_empty: bool = False) -> bool:
    if not isinstance(v, list) or (not allow_empty and len(v) == 0) or len(v) > maxlen:
        return False
    if not all(_nonempty_id(x) for x in v):
        return False
    return len(set(v)) == len(v)


def validate_request(request: Any) -> Optional[str]:
    """Strict ca-query-1 shape validation; returns an error message or None."""
    if not isinstance(request, dict):
        return "request must be an object"
    if any(k not in TOP_KEYS for k in request):
        return "unknown request field: %s" % sorted(set(request) - TOP_KEYS)
    for k in ("v", "snapshot", "op", "args"):
        if k not in request:
            return "missing required field: %s" % k
    if request.get("v") != VERSION:
        return "unsupported protocol version"
    if not _nonempty_id(request.get("snapshot")):
        return "invalid snapshot id"
    op = request.get("op")
    if op not in OPS:
        return "invalid or unsupported op"
    args = request.get("args")
    if not isinstance(args, dict):
        return "args must be an object"
    if "scope" in request:
        sc = request["scope"]
        if not isinstance(sc, dict) or not sc:
            return "scope must be a non-empty object"
        if any(k not in SCOPE_KEYS for k in sc):
            return "unknown scope field"
        if "path_edges" in sc:
            if "view_id" not in sc:
                return "scope.path_edges requires scope.view_id"
            if not _id_list(sc.get("path_edges"), 64):
                return "invalid scope.path_edges"
        if "guard_ids" in sc and not _id_list(sc.get("guard_ids"), 32):
            return "invalid scope.guard_ids"
        for k in ("entry_id", "build_id", "view_id"):
            if k in sc and not _nonempty_id(sc[k]):
                return "invalid scope.%s" % k
    if "limit" in request:
        lim = request["limit"]
        if isinstance(lim, bool) or not isinstance(lim, int) or not (1 <= lim <= 100):
            return "limit must be an integer 1..100"
    if "cursor" in request:
        cur = request["cursor"]
        if not isinstance(cur, str) or not (1 <= len(cur) <= 2048):
            return "invalid cursor"
    if op == "describe":
        if args:
            return "describe takes no args"
        if any(k in request for k in ("scope", "limit", "cursor")):
            return "describe does not accept scope/limit/cursor"
    elif op == "lookup":
        if any(k not in {"any", "kinds"} for k in args):
            return "unknown lookup arg"
        any_terms = args.get("any")
        if not isinstance(any_terms, list) or not (1 <= len(any_terms) <= 12):
            return "lookup.any must be 1..12 terms"
        seen = set()
        for t in any_terms:
            if not isinstance(t, dict) or set(t) != {"namespace", "text", "match"}:
                return "lookup term must have namespace/text/match only"
            if t.get("namespace") not in NAMESPACES or t.get("match") not in MATCHES:
                return "invalid lookup namespace/match"
            txt = t.get("text")
            if not isinstance(txt, str) or not (1 <= len(txt) <= 256) or not txt.strip():
                return "invalid lookup text"
            key = json.dumps(t, sort_keys=True, ensure_ascii=False)
            if key in seen:
                return "duplicate lookup term"
            seen.add(key)
        if "kinds" in args:
            kinds = args["kinds"]
            if not _id_list(kinds, 10) or any(k not in KINDS for k in kinds):
                return "invalid lookup kinds"
    elif op == "walk":
        if any(k not in {"seeds", "edge", "direction", "evidence", "exclude_callers"} for k in args):
            return "unknown walk arg"
        for k in ("seeds", "edge", "direction", "evidence"):
            if k not in args:
                return "missing walk arg: %s" % k
        if not _id_list(args.get("seeds"), 32):
            return "invalid walk seeds"
        if args.get("edge") not in EDGES or args.get("direction") not in ("in", "out") \
                or args.get("evidence") not in EVIDENCE:
            return "invalid walk enum"
        if "exclude_callers" in args:
            if args.get("edge") != "CALLS" or args.get("direction") != "in":
                return "exclude_callers is only valid for CALLS/in"
            if not _id_list(args.get("exclude_callers"), 32):
                return "invalid exclude_callers"
        if request.get("limit") is not None and not (1 <= int(request["limit"]) <= 100):
            return "invalid limit"
    elif op == "inspect":
        if any(k not in {"ids", "parts"} for k in args):
            return "unknown inspect arg"
        if not _id_list(args.get("ids"), 32):
            return "invalid inspect ids"
        parts = args.get("parts")
        if not _id_list(parts, 8) or any(p not in PARTS for p in parts):
            return "invalid inspect parts"
    elif op == "match":
        pred = args.get("predicate")
        if pred == "strict_decrease":
            allowed = {"targets", "predicate", "basis", "quantifier", "domain", "evidence"}
            required = allowed
            if args.get("basis") not in ("pre_store_value", "captured_read", "entry_exit"):
                return "invalid or missing match basis"
        elif pred == "return_scale":
            allowed = {"targets", "predicate", "factor", "input_slot", "quantifier", "domain", "evidence"}
            required = allowed
            if isinstance(args.get("factor"), bool) or not isinstance(args.get("factor"), int) \
                    or not (-10000 <= args["factor"] <= 10000):
                return "invalid match factor"
            if isinstance(args.get("input_slot"), bool) or not isinstance(args.get("input_slot"), int) \
                    or not (0 <= args["input_slot"] <= 255):
                return "invalid match input_slot"
        else:
            return "invalid match predicate"
        if any(k not in allowed for k in args):
            return "unknown match arg"
        if any(k not in args for k in required):
            return "missing match arg"
        if not _id_list(args.get("targets"), 32):
            return "invalid match targets"
        if args.get("quantifier") not in ("conditions", "exists", "forall") \
                or args.get("domain") not in DOMAINS or args.get("evidence") not in EVIDENCE:
            return "invalid match enum"
    elif op == "impact":
        allowed = {"anchors", "observables"}
        if any(k not in allowed for k in args) or any(k not in args for k in allowed):
            return "impact requires anchors and observables"
        if not _id_list(args.get("anchors"), 32):
            return "invalid impact anchors"
        obs = args.get("observables")
        if not _id_list(obs, 8) or any(o not in {"return", "writes", "calls", "exceptions", "events",
                                                 "tests", "api", "labels"} for o in obs):
            return "invalid impact observables"
    elif op == "diff":
        allowed = {"against", "base_targets", "observables"}
        if any(k not in allowed for k in args) or any(k not in args for k in allowed):
            return "diff requires against, base_targets and observables"
        if not _nonempty_id(args.get("against")) or not _id_list(args.get("base_targets"), 32):
            return "invalid diff arguments"
        obs = args.get("observables")
        if not _id_list(obs, 8) or any(o not in {"return", "writes", "calls", "exceptions", "events",
                                                 "tests", "api", "labels"} for o in obs):
            return "invalid diff observables"
    return None


def _prep(snapshot: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(snapshot, dict):
        return None
    prep = snapshot.get("preprocess")
    return prep if isinstance(prep, dict) and prep.get("schema") == "prep-1" else None


def _index_tables(snapshot: Dict[str, Any], prep: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    ents = {str(e.get("id")): e for e in snapshot.get("entities") or [] if isinstance(e, dict) and e.get("id")}
    ops = {str(o.get("id")): o for o in snapshot.get("operations") or [] if isinstance(o, dict) and o.get("id")}
    rels = {str(r.get("id")): r for r in snapshot.get("relations") or [] if isinstance(r, dict) and r.get("id")}
    return ents, {"ops": ops, "rels": rels, "prep": prep,
                  "idx": prep.get("indexes") or {}}


def _page(rows: List[Dict[str, Any]], request: Dict[str, Any], snapshot_key: str,
          scope_hash: str = "default") -> Tuple[List[Dict[str, Any]], Dict[str, Any], Optional[str]]:
    limit = int(request.get("limit") or 50)
    start = 0
    if request.get("cursor"):
        try:
            raw = base64.urlsafe_b64decode(request["cursor"].encode()).decode()
            payload = json.loads(raw)
            if payload.get("snapshot") != snapshot_key:
                return [], {"complete": False, "cursor": None}, "cursor does not belong to this snapshot"
            if payload.get("scope", "default") != scope_hash:
                return [], {"complete": False, "cursor": None}, "cursor does not belong to this permission scope"
            start = int(payload.get("offset") or 0)
        except Exception:
            return [], {"complete": False, "cursor": None}, "invalid cursor"
    page_rows = rows[start:start + limit]
    complete = start + len(page_rows) >= len(rows)
    nxt = None
    if not complete:
        nxt = base64.urlsafe_b64encode(json.dumps({"snapshot": snapshot_key, "offset": start + len(page_rows),
                                                   "scope": scope_hash}).encode()).decode()
    return page_rows, {"complete": complete, "cursor": nxt, "total": len(rows),
                       "offset": start, "limit": limit}, None


def _locked_conflicts(request: Dict[str, Any], envelope: Optional[Dict[str, Any]]) -> List[str]:
    if not envelope:
        return []
    locked = envelope.get("locked") if isinstance(envelope, dict) else None
    if not isinstance(locked, dict):
        return []
    missing: List[str] = []
    args = request.get("args") if isinstance(request.get("args"), dict) else {}
    scope = request.get("scope") if isinstance(request.get("scope"), dict) else {}
    for key, val in locked.items():
        if key == "exclude_callers":
            cur = args.get("exclude_callers") or []
            if not set(val or []) <= set(cur):
                missing.append(key)
        elif key in ("entry_id", "view_id", "build_id"):
            if scope.get(key) != val:
                missing.append(key)
        elif key == "path_edges":
            if scope.get("path_edges") != val:
                missing.append(key)
        elif key == "seeds":
            if args.get("seeds") != val:
                missing.append(key)
        elif args.get(key) != val and scope.get(key) != val:
            missing.append(key)
    return missing


def _permission_spec(envelope: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not isinstance(envelope, dict):
        return None
    perm = envelope.get("permission")
    if not isinstance(perm, dict) or not perm:
        return None
    return perm


def _apply_permission(snapshot: Dict[str, Any], prep: Dict[str, Any],
                      permission: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any], str]:
    """Return filtered snapshot/preprocess for one permission scope and its scope hash."""
    allow_e = set(permission.get("allow_entity_ids") or permission.get("visible_entity_ids") or [])
    allow_o = set(permission.get("allow_operation_ids") or permission.get("visible_operation_ids") or [])
    allow_paths = set(permission.get("allow_paths") or permission.get("visible_paths") or [])
    raw_allow = set(permission.get("allow_ids") or permission.get("visible_ids") or [])
    ents0 = {str(e.get("id")): e for e in snapshot.get("entities") or [] if isinstance(e, dict) and e.get("id")}
    ops0 = {str(o.get("id")): o for o in snapshot.get("operations") or [] if isinstance(o, dict) and o.get("id")}
    for aid in raw_allow:
        if aid in ents0:
            allow_e.add(aid)
        elif aid in ops0:
            allow_o.add(aid)
    vis_ents = {eid: e for eid, e in ents0.items()
                if (eid in allow_e if allow_e or raw_allow else True)
                and (e.get("path") in allow_paths if allow_paths else True)}
    vis_ops = {oid: o for oid, o in ops0.items()
               if oid in allow_o or str(o.get("entity_id") or "") in vis_ents}
    if not allow_e and not raw_allow and not allow_o:
        vis_ops = {oid: o for oid, o in ops0.items() if o.get("path") in allow_paths} if allow_paths else {}
    vis_rels = {}
    for r in snapshot.get("relations") or []:
        if not isinstance(r, dict) or not r.get("id"):
            continue
        src, tgt = str(r.get("source") or ""), str(r.get("target") or "")
        if src in vis_ops or src in vis_ents:
            other = tgt
        elif tgt in vis_ops or tgt in vis_ents:
            other = src
        else:
            continue
        # Both endpoints that are entities/operations must be visible; strings
        # like directory nodes may be omitted only when not explicitly hidden.
        ok = True
        for endpoint in (src, tgt):
            if endpoint in ents0 and endpoint not in vis_ents:
                ok = False
            if endpoint in ops0 and endpoint not in vis_ops:
                ok = False
        if ok:
            vis_rels[str(r["id"])] = r
    # Filter published usage/checks/packets/evidence to visible endpoints.
    # JSON round trips expand the shared field × open-call complement.
    # Copy only the projection being filtered and restrict its backing table once.
    from .effect_views import Effects, Frontiers, attach_views
    prep2 = copy.deepcopy(prep)
    visible_tables = {}
    usage0 = prep2.get("usage") or {}
    usage: Dict[str, Any] = {}
    for sid, u in usage0.items():
        if sid not in vis_ents:
            continue
        if u.get("subject_kind") == "field":
            ro = [x for x in u.get("read_sites") or [] if x in vis_ops]
            wo = [x for x in u.get("write_sites") or [] if x in vis_ops]
            pc = [x for x in u.get("proved_call_site_ids") or [] if x in vis_ops]
            cc = [x for x in u.get("candidate_call_site_ids") or [] if x in vis_ops]
            # Recompute entry/event counters from visible field-trace events only.
            evs = [e for e in (u.get("event_refs") or []) if e.get("source_op") in set(ro)
                   and e.get("entry_id") in vis_ents]
            entries: Dict[str, int] = {}
            for ev in evs:
                entries[str(ev.get("entry_id"))] = entries.get(str(ev.get("entry_id")), 0) + 1
            u2 = dict(u)
            def _nm(x):
                return str((vis_ents.get(x) or {}).get("name") or x)
            direct_ids = [x for x in u.get("direct_reader_ids") or [] if x in vis_ents]
            caller_ids = [x for x in u.get("direct_reader_caller_ids") or [] if x in vis_ents]
            chain_ids = []
            for ch in u.get("known_chain_ids") or []:
                if all(x in vis_ents for x in ch):
                    chain_ids.append(list(ch))
            longest = max(chain_ids, key=len) if chain_ids else []
            u2.update({
                "read_sites": sorted(ro), "write_sites": sorted(wo),
                "read_entry_ids": sorted(entries), "read_entries": sorted(_nm(k) for k in entries),
                "read_events": sum(entries.values()),
                "event_refs": evs,
                "access_refs": sorted(ro + wo),
                "context_refs": sorted(entries),
                "provided_call_site_ids": sorted(pc), "candidate_call_site_ids": sorted(cc),
                "proved_call_sites": [x for x in u.get("proved_call_sites") or []],
                "candidate_call_sites": [x for x in u.get("candidate_call_sites") or []],
                "caller_refs": sorted(set(pc) | set(cc)),
                "direct_reader_ids": direct_ids,
                "direct_reader_functions": sorted(_nm(x) for x in direct_ids),
                "direct_reader_caller_ids": caller_ids,
                "direct_reader_callers": sorted(_nm(x) for x in caller_ids),
                "known_chain_ids": chain_ids,
                "known_chains": [[_nm(fid) for fid in ch] for ch in chain_ids],
                "known_chain_id": longest,
                "known_chain": [_nm(fid) for fid in longest],
                "storage_evidence": [],
                "raw_projection": {"read_sites": u.get("read_site_positions") or [],
                                   "write_sites": u.get("write_site_positions") or [],
                                   "read_entries": sorted(str((vis_ents.get(k) or {}).get("name") or k) for k in entries),
                                   "read_events": sum(entries.values()),
                                   "proved_call_sites": [x for x in u.get("proved_call_sites") or []],
                                   "candidate_call_sites": [x for x in u.get("candidate_call_sites") or []]},
            })
            effects = u.get('open_effects')
            if isinstance(effects, Effects):
                key = id(effects.table)
                if key not in visible_tables:
                    visible_tables[key] = tuple(r for r in effects.table if r[2] in vis_ops)
                attach_views(u2, visible_tables[key], effects.excluded.intersection(vis_ops), True)
                u2['frontiers'].before = []
            else:
                u2['effect_refs'] = [x for x in u.get('effect_refs') or [] if x in vis_ops]
                u2['open_effects'] = [e for e in effects or [] if e.get('op') in vis_ops]
                u2['open_effect_lines'] = [e.get('line') for e in u2['open_effects']]
                u2['frontiers'] = [f for f in u.get('frontiers') or []
                                   if (f.get('op') in vis_ops if f.get('op') else f.get('position') is None)]
                if 'unresolved' in u2:
                    u2['unresolved']['open_effects'] = u2['open_effects']
            u2["counters"] = {"read_sites": len(ro), "write_sites": len(wo),
                              "read_entries": len(entries), "read_events": sum(entries.values()),
                              "proved_call_sites": len(pc), "candidate_call_sites": len(cc),
                              "open_effects": len(u2["open_effects"])}
            for b in u.get("storage_evidence") or []:
                if (b.get("provider_op") in vis_ops or b.get("provider_op") is None) \
                        and (b.get("read_op") in vis_ops or b.get("read_op") is None):
                    if b.get("provider_op") is None and b.get("read_op") is None:
                        continue
                    u2["storage_evidence"].append(b)
            usage[sid] = u2
        else:
            u2 = dict(u)
            for k in ("incoming_call_ops", "outgoing_call_ops"):
                u2[k] = [x for x in u.get(k) or [] if x in vis_ops]
            u2["callee_refs"] = [x for x in u.get("callee_refs") or [] if x in vis_ents]
            u2["claim_refs"] = [x for x in u.get("claim_refs") or [] if x in (prep2.get("indexes") or {})]
            usage[sid] = u2
    prep2["usage"] = usage
    if isinstance(prep2.get('frontiers'), Frontiers):
        prep2['frontiers'] = Frontiers(usage, prep2['next_actions'])
    checks = []
    valid_ids = set(vis_ents) | set(vis_ops) | set(vis_rels)
    def _vis_ref(x: Any) -> bool:
        if not isinstance(x, str):
            return True
        if x in entities_all or x in operations_all or x in {r for r in (prep.get("indexes") or {}).get("relations_by_type", {})}:
            pass
        # Only IDs are filtered; natural-language/abstract descriptors stay.
        if x.startswith(("fn:", "op:", "field:", "file:", "rel:", "type:", "dir:")):
            return x in valid_ids
        return True

    entities_all = set(ents0)
    operations_all = set(ops0)
    for c in prep2.get("checks") or []:
        if c.get("subject_id") not in vis_ents:
            continue
        c2 = dict(c)
        c2["supports"] = [s for s in c.get("supports") or [] if s in valid_ids]
        req = c.get("requirement")
        if isinstance(req, dict):
            c2["requirement"] = {k: ([x for x in v if _vis_ref(x)] if isinstance(v, list) else v)
                                 for k, v in req.items()}
        c2["next_actions"] = [a for a in c.get("next_actions") or []
                              if not isinstance(a, dict) or not a.get("subject") or a.get("subject") in vis_ents]
        checks.append(c2)
    prep2["checks"] = checks
    by_subject_checks: Dict[str, List[Dict[str, Any]]] = {}
    for c in checks:
        by_subject_checks.setdefault(c.get("subject_id"), []).append(c)
    prep2["packets"] = {k: v for k, v in (prep2.get("packets") or {}).items() if k in vis_ents}
    for k, pk in prep2["packets"].items():
        u = usage.get(k) or {}
        cs = by_subject_checks.get(k, [])
        pk["support_refs"] = sorted({s for c in cs for s in c.get("supports") or [] if s in valid_ids})
        pk["checks"] = [c.get("check_id") for c in cs]
        pk["findings"] = [{"check_id": c.get("check_id"), "finding": c.get("finding"),
                           "coverage": c.get("coverage")} for c in cs]
        pk["gaps"] = sorted({m for c in cs for m in c.get("missing") or []})
        pk["next_actions"] = [a for c in cs for a in c.get("next_actions") or []]
        pk["read_entries"] = u.get("read_entries") or []
        pk["read_sites"] = u.get("read_sites") or []
        pk["write_sites"] = u.get("write_sites") or []
        pk["counters"] = u.get("counters") or {}
        pk["storage_evidence"] = u.get("storage_evidence") or []
    prep2["impact_base"] = {k: v for k, v in (prep2.get("impact_base") or {}).items() if k in vis_ents}
    for k, v in prep2["impact_base"].items():
        v["reverse_callers"] = [x for x in v.get("reverse_callers") or [] if x in vis_ops]
    idx = prep2.get("indexes") or {}
    for rtype, table in (idx.get("relations_by_type") or {}).items():
        for side in ("source", "target"):
            table[side] = {k: [rid for rid in rids if rid in vis_rels]
                           for k, rids in table.get(side, {}).items()
                           if k in vis_ents or k in vis_ops}
    idx["call_ops_by_target"] = {k: [x for x in v if x in vis_ops]
                                 for k, v in (idx.get("call_ops_by_target") or {}).items() if k in vis_ents}
    idx["owner_by_op"] = {k: v for k, v in (idx.get("owner_by_op") or {}).items() if k in vis_ops}
    idx["events_by_op"] = {k: v for k, v in (idx.get("events_by_op") or {}).items() if k in vis_ops}
    idx["field_reads"] = {k: v for k, v in (idx.get("field_reads") or {}).items() if k in vis_ents}
    idx["field_writes"] = {k: v for k, v in (idx.get("field_writes") or {}).items() if k in vis_ents}
    snap2 = dict(snapshot)
    snap2["entities"] = list(vis_ents.values())
    snap2["operations"] = list(vis_ops.values())
    snap2["relations"] = list(vis_rels.values())
    snap2["preprocess"] = prep2
    scope_hash = hashlib.sha256(json.dumps(permission, sort_keys=True, ensure_ascii=False,
                                           separators=(",", ":")).encode()).hexdigest()[:16]
    return snap2, prep2, scope_hash


def _scope_error(snapshot: Dict[str, Any], ents: Dict[str, Any], ops: Dict[str, Any],
                 rels: Dict[str, Any], prep: Dict[str, Any], scope: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    if not scope:
        return None
    if "entry_id" in scope:
        eid = scope["entry_id"]
        if eid not in ents:
            return "unresolved_id", "scope.entry_id 不存在：%s" % eid
        if (ents.get(eid) or {}).get("kind") != "function":
            return "invalid_query", "scope.entry_id 必须是函数入口实体，不能是 %s" % eid
    known_guards = set()
    def add_guards(x: Any) -> None:
        if isinstance(x, dict):
            for g in x.get("guard_ids") or []:
                known_guards.add(str(g))
            sc = x.get("scope") if isinstance(x.get("scope"), dict) else {}
            for g in sc.get("guard_ids") or []:
                known_guards.add(str(g))
    for c in (prep.get("checks") or []):
        add_guards(c)
    for cl in snapshot.get("claims") or []:
        add_guards(cl)
    se = snapshot.get("storage_evidence") if isinstance(snapshot.get("storage_evidence"), dict) else {}
    for ent in se.get("entries") or []:
        for b in ent.get("branches") or []:
            if isinstance(b, dict):
                for g in b.get("guard_ids") or []:
                    known_guards.add(str(g))
    for u in (prep.get("usage") or {}).values():
        if isinstance(u, dict):
            for ent in u.get("storage_evidence") or []:
                for b in (ent or {}).get("branches") or []:
                    if isinstance(b, dict):
                        for g in b.get("guard_ids") or []:
                            known_guards.add(str(g))
    for g in scope.get("guard_ids") or []:
        gid = str(g)
        if gid not in known_guards:
            if gid in ents or gid in ops or gid in rels:
                return "invalid_query", "scope.guard_ids 必须是 guard 身份，不能传入实体/操作/关系：%s" % gid
            return "unresolved_id", "scope.guard_ids 不存在：%s" % gid
    own = snapshot.get("ownership") if isinstance(snapshot.get("ownership"), dict) else {}
    own_views = set()
    if isinstance(own, dict):
        for v in own.get("views") or []:
            if isinstance(v, dict) and v.get("id"):
                own_views.add(str(v["id"]))
    if "view_id" in scope:
        vid = scope["view_id"]
        exists = vid in own_views or any((e.get("scope") or {}).get("view_id") == vid for e in ents.values())
        if not exists:
            return "unresolved_id", "scope.view_id 不存在：%s" % vid
    if "path_edges" in scope:
        pes = scope.get("path_edges")
        if not isinstance(pes, list) or not pes:
            return "invalid_query", "scope.path_edges 必须为非空关系 ID 数组"
        rel_objs: List[Dict[str, Any]] = []
        vid = scope.get("view_id")
        for pe in pes:
            rel = rels.get(str(pe))
            if rel is None:
                return "unresolved_id", "scope.path_edges 不存在：%s" % pe
            rel_objs.append(rel)
            if vid:
                sc = rel.get("scope") if isinstance(rel.get("scope"), dict) else {}
                q = rel.get("qualifiers") if isinstance(rel.get("qualifiers"), dict) else {}
                rv = str(sc.get("view_id") or q.get("view_id") or "")
                if rv != str(vid):
                    return "invalid_query", "path_edges 的关系 %s 不属于视图 %s" % (pe, vid)
        for a, b in zip(rel_objs, rel_objs[1:]):
            if str(a.get("target")) != str(b.get("source")):
                return "invalid_query", "scope.path_edges 不连续：%s 的终点不是下一边 %s 的起点" % (a.get("id"), b.get("id"))
    if "build_id" in scope:
        bid = scope["build_id"]
        builds = {str(b.get("id")) for b in snapshot.get("builds") or [] if isinstance(b, dict)}
        if bid not in builds and not any(e.get("build_id") == bid for e in ents.values()):
            return "unresolved_id", "scope.build_id 不存在：%s" % bid
    return None

def _reachable_functions(snapshot: Dict[str, Any], ops: Dict[str, Any], entry_id: str) -> set:
    seen = {entry_id}; queue = [entry_id]
    while queue:
        cur = queue.pop(0)
        for oid, op in ops.items():
            if op.get("kind") != "call" or op.get("entity_id") != cur:
                continue
            if str(op.get("target_closure") or "closed") != "closed":
                continue
            for t in op.get("targets") or []:
                tid = str(t.get("entity_id") or "")
                if tid and str(t.get("certainty") or "proved") == "proved" and tid not in seen:
                    seen.add(tid); queue.append(tid)
    return seen


def _query_hash(req: Dict[str, Any]) -> str:
    base = {k: req.get(k) for k in ("v", "snapshot", "op", "args", "scope", "limit") if k in req}
    return hashlib.sha256(json.dumps(base, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()[:16]


def _scoped_usage_for_entry(u: Dict[str, Any], entry_id: str, entry_name: str) -> Dict[str, Any]:
    out = dict(u)
    events = [e for e in (u.get("event_refs") or [])
              if isinstance(e, dict) and str(e.get("entry_id") or "") in (entry_id, entry_name)]
    out["event_refs"] = events
    hit = bool(events)
    out["read_entries"] = [entry_name] if hit else []
    out["read_entry_ids"] = [entry_id] if hit else []
    out["read_events"] = len(events)
    raw = dict(u.get("raw_projection") or {})
    raw["read_entries"] = [entry_name] if hit else []
    raw["read_events"] = len(events)
    out["raw_projection"] = raw
    out["direct_reader_ids"] = [entry_id] if hit else []
    out["direct_reader_callers"] = [entry_name] if hit else []
    if hit:
        out["known_chains"] = [[entry_name]]
        out["known_chain"] = [entry_name]
    else:
        out["known_chains"] = []
        out["known_chain"] = []
    out["scope"] = {"entry_id": entry_id, "entry_name": entry_name}
    return out


def _filter_storage_entries(entries: List[Dict[str, Any]], guard_req: set) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for e in entries:
        if not isinstance(e, dict):
            continue
        bs = []
        for b in e.get("branches") or []:
            if not isinstance(b, dict):
                continue
            bg = {str(x) for x in (b.get("guard_ids") or [])}
            if b.get("guard"):
                bg.add("guard:%s:%s" % (e.get("path") or "", b.get("guard")))
            if guard_req and not (guard_req <= bg):
                continue
            bs.append(b)
        if bs:
            ne = dict(e); ne["branches"] = bs; out.append(ne)
    return out


def _provider_consumers(se: Dict[str, Any], op_id: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for entry in se.get("entries") or []:
        for b in (entry or {}).get("branches") or []:
            if isinstance(b, dict) and b.get("provider_op") == op_id:
                out.append({"entry_id": entry.get("entry_id"),
                            "function": entry.get("function"), "path": entry.get("path"),
                            "field_id": entry.get("field_id"),
                            "read_result": b.get("read_result"), "read_op": b.get("read_op"),
                            "read_line": b.get("read_line"), "read_col": b.get("read_col"),
                            "guard": b.get("guard"), "guard_ids": b.get("guard_ids") or [],
                            "provider_state": b.get("provider_state"),
                            "value": b.get("value"), "context_id": b.get("context_id")})
    return out


def execute_query(snapshot: Dict[str, Any], request: Any,
                  envelope: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Execute one read-only query against already-published materials."""
    shape_error = validate_request(request)
    if shape_error:
        return _err(snapshot, "invalid_query", shape_error, request if isinstance(request, dict) else None)
    req: Dict[str, Any] = request
    op = req["op"]
    # Old snapshots are readable, but their legacy proof-bearing projections
    # are quarantined; query never promotes them to current facts.
    from .proof_policy import isolate_snapshot_for_current_use
    snapshot, _legacy_view = isolate_snapshot_for_current_use(snapshot)
    args = req.get("args") or {}
    scope = req.get("scope") or {}
    snap_name = req.get("snapshot")
    actual_sid = snapshot.get("id") if isinstance(snapshot, dict) else None
    if actual_sid is None or str(snap_name) != str(actual_sid):
        return _err(snapshot, "snapshot_mismatch",
                    "请求快照 %s 与所提供的发布快照 %s 不一致；拒绝跨版本回答" % (snap_name, actual_sid), req,
                    gaps=["snapshot_mismatch"])
    if op in UNSUPPORTED:
        return _err(snapshot, "unsupported", "操作 %s 尚未在首批只读接口中实现（B5 后续）" % op,
                    req, gaps=["unsupported_operation"], applied={"op": op})
    prep = _prep(snapshot)
    if prep is None:
        return _err(snapshot, "not_recorded",
                    "该快照未记录预处理/查询索引（旧版或仅入库）；未在查询内重新分析或补建",
                    req, gaps=["preprocess_not_recorded"])
    scope_hash = "default"
    perm = _permission_spec(envelope)
    if perm is not None:
        snapshot, prep, scope_hash = _apply_permission(snapshot, prep, perm)
        applied_permission = dict(perm)
    else:
        applied_permission = None
    ents, ctx = _index_tables(snapshot, prep)
    ops = ctx["ops"]
    rels = ctx["rels"]
    idx = ctx["idx"]
    qhash = _query_hash(req)
    cursor_scope = scope_hash + ":" + qhash
    serr = _scope_error(snapshot, ents, ops, rels, prep, scope)
    if serr is not None:
        return _err(snapshot, serr[0], serr[1], req, applied={})
    locked_missing = _locked_conflicts(req, envelope)
    if locked_missing:
        return _err(snapshot, "constraint_lost",
                    "会话锁定约束未在请求中保留：%s" % ", ".join(locked_missing), req,
                    unapplied={k: (envelope or {}).get("locked", {}).get(k) for k in locked_missing},
                    gaps=["locked_constraint_missing"])
    applied: Dict[str, Any] = {}
    if applied_permission is not None:
        applied["permission"] = applied_permission
    if scope:
        applied["scope"] = dict(scope)
    if op == "describe":
        ops_catalog = [
            {"op": "describe", "args": {}, "returns": ["ops", "coverage", "limits", "terms", "supported_domains", "profiles", "unsupported"]},
            {"op": "lookup", "args": {"any": "terms", "kinds": "optional kinds"},
             "returns": ["rows", "ids", "terms"]},
            {"op": "walk", "args": {"seeds": "ids", "edge": sorted(EDGES), "direction": ["in", "out"],
                                     "evidence": sorted(EVIDENCE),
                                     "exclude_callers": "CALLS/in only"},
             "returns": ["rows", "applied", "excluded", "coverage", "page"]},
            {"op": "inspect", "args": {"ids": "ids", "parts": sorted(PARTS)},
             "returns": ["rows", "materials", "usage", "checks"]},
        ]
        return {"snapshot": snap_name, "status": "ok", "op": "describe",
                "applied": {}, "unapplied": {},
                "ops": ops_catalog,
                "unsupported": [{"op": o, "reason": "B5 后续行为/维护能力"} for o in sorted(UNSUPPORTED)],
                "coverage": prep.get("manifest", {}).get("coverage") or {"closed": False},
                "limits": prep.get("manifest", {}).get("limits") or {"states": 2000, "depth": 8, "page": 50},
                "terms": {"core": {"ops": sorted(OPS - UNSUPPORTED), "edges": sorted(EDGES),
                                   "evidence": sorted(EVIDENCE), "domains": sorted(DOMAINS),
                                   "parts": sorted(PARTS)},
                          "project": [], "namespaces": sorted(NAMESPACES)},
                "supported_domains": sorted(DOMAINS),
                "profiles": [{"id": "struct", "description": "结构化只读查询（已发布索引/使用/检查）"}],
                "templates": prep.get("template_ids") or [],
                "rows": [], "candidates": [], "gaps": [],
                "page": {"complete": True, "cursor": None}}
    if op == "lookup":
        rows: List[Dict[str, Any]] = []
        for term in args["any"]:
            ns, text, mode = term["namespace"], term["text"], term["match"]
            for eid, ent in sorted(ents.items()):
                if "kinds" in args and ent.get("kind") not in args["kinds"]:
                    continue
                kind = ent.get("kind")
                if ns == "symbol":
                    candidates = [ent.get("name"), ent.get("qualified_name"), ent.get("path")]
                    if kind == "file":
                        candidates.append(ent.get("name"))
                    if kind == "operation":
                        candidates = [ent.get("id"), ent.get("label")]
                elif ns in ("concept", "alias"):
                    candidates = [ent.get("display_name")] + list(ent.get("aliases") or [])
                    candidates = [c for c in candidates if c]
                elif ns == "literal":
                    candidates = [ent.get("value")]
                else:
                    candidates = []
                for cand in candidates:
                    if not isinstance(cand, str):
                        continue
                    hit = (cand == text) if mode == "exact" else cand.startswith(text)
                    if hit:
                        rows.append({"id": eid, "kind": kind, "name": ent.get("name"),
                                     "namespace": ns, "matched_term": text,
                                     "match": mode, "score": "exact" if cand == text else "prefix"})
                        break
        # Dedupe preserving term order, then stable ID order within each term.
        seen = set(); uniq = []
        for r in rows:
            if r["id"] not in seen:
                seen.add(r["id"]); uniq.append(r)
        page_rows, page, perr = _page(uniq, req, str(snap_name), cursor_scope)
        if perr:
            return _err(snapshot, "invalid_query", perr, req)
        return {"snapshot": snap_name, "status": "ok", "op": "lookup",
                "applied": {"any": args["any"], **({"kinds": args["kinds"]} if "kinds" in args else {})},
                "unapplied": {}, "rows": page_rows, "ids": [r["id"] for r in page_rows],
                "candidates": [], "gaps": [], "coverage": prep.get("manifest", {}).get("coverage") or {},
                "page": page}
    if op == "walk":
        # Resolve/validate every explicit ID before reading edges.
        for sid in args["seeds"]:
            if sid not in ents and sid not in ops:
                return _err(snapshot, "unresolved_id", "seed 不存在：%s" % sid, req, applied=applied)
        for cid in args.get("exclude_callers") or []:
            if cid not in ents:
                return _err(snapshot, "unresolved_id", "exclude_callers 不存在：%s" % cid, req, applied=applied)
        edge = args["edge"]
        direction = args["direction"]
        evidence = args["evidence"]
        table = (idx.get("relations_by_type") or {}).get(edge) or {"source": {}, "target": {}}
        candidate_rel_ids: List[str] = []
        for sid in args["seeds"]:
            side = "target" if direction == "in" else "source"
            candidate_rel_ids.extend(table.get(side, {}).get(sid, []))
        candidate_rel_ids = sorted(set(candidate_rel_ids))
        if scope.get("path_edges"):
            allowed_path = {str(x) for x in scope["path_edges"]}
            last_rel = rels.get(str(scope["path_edges"][-1])) or {}
            if args["seeds"] and str(last_rel.get("target")) not in args["seeds"] \
                    and str(last_rel.get("source")) not in args["seeds"]:
                return _err(snapshot, "invalid_query",
                            "scope.path_edges 未连接到所查询 seed", req, applied=applied,
                            gaps=["path_not_connected"])
            candidate_rel_ids = [rid for rid in candidate_rel_ids if rid in allowed_path]
        entry_name = ""
        if "entry_id" in scope:
            entry_name = str((ents.get(scope["entry_id"]) or {}).get("name") or "")
            same_name = [eid for eid, e in ents.items()
                         if e.get("kind") == "function" and e.get("name") == entry_name]
            if len(same_name) > 1:
                return _err(snapshot, "invalid_query",
                            "scope.entry_id %s 的函数短名 %s 在多个文件间存在歧义；无法用短名作用域关系"
                            % (scope["entry_id"], entry_name), req, applied=applied,
                            gaps=["ambiguous_entry_scope"])
        exclude = set(args.get("exclude_callers") or [])
        rows: List[Dict[str, Any]] = []
        excluded: List[str] = []
        candidates: List[Dict[str, Any]] = []
        gaps: List[Dict[str, Any]] = []
        open_frontier: List[str] = []
        for rid in candidate_rel_ids:
            rel = rels.get(rid) or {}
            certainty = str(rel.get("certainty") or "")
            is_proved = certainty in ("proved", "verified")
            src, tgt = str(rel.get("source") or ""), str(rel.get("target") or "")
            if "entry_id" in scope:
                rsc = rel.get("scope") if isinstance(rel.get("scope"), dict) else {}
                rel_entry = str(rsc.get("entry") or rsc.get("function") or rsc.get("entry_id") or "")
                if rel_entry not in {entry_name, str(scope.get("entry_id") or "")}:
                    continue
            if edge == "CALLS":
                op = ops.get(src)
                owner = str((op or {}).get("entity_id") or "")
                row_id = src if direction == "in" else tgt
                if exclude and owner in exclude:
                    if direction == "in":
                        excluded.append(src)
                    continue
                if evidence == "verified" and not is_proved:
                    candidates.append({"id": src, "relation": rid, "grade": "candidate",
                                       "source": src, "target": tgt, "reason": "unverified_call_edge"})
                    continue
                span = [(op or {}).get("path") or (op or {}).get("file_id") or "",
                        (op or {}).get("line") or 0, (op or {}).get("col") or 0]
                row = {"id": row_id, "kind": "callsite",
                       "caller": owner, "target": tgt,
                       "source": row_id if direction == "out" else src, "span": span,
                       "support": [rid], "relation": rid,
                       "grade": "verified" if is_proved else "candidate", "certainty": certainty,
                       "context_handle": "%s-row-%s" % (snap_name, rid), "evidence": certainty}
                rows.append(row)
                continue
            # Generic oriented traversal: for in, seed=target and neighbor=source;
            # for out, seed=source and neighbor=target.  id/source always name
            # the neighbor object returned for the next hop.
            far = src if direction == "in" else tgt
            near = tgt if direction == "in" else src
            if evidence == "verified" and not is_proved:
                candidates.append({"id": far, "relation": rid, "grade": "candidate",
                                   "source": src, "target": tgt})
                continue
            fe = ents.get(far) or ops.get(far) or {}
            if far in ops:
                span = [str(fe.get("path") or ""), fe.get("line") or 0, fe.get("col") or 0]
            else:
                sp = fe.get("span") if isinstance(fe.get("span"), dict) else {}
                span = [str(fe.get("path") or ""), sp.get("start_line") or fe.get("line") or 0,
                        sp.get("start_col") or fe.get("col") or 1]
            row = {"id": far, "kind": fe.get("kind") or ("operation" if far in ops else "relation"),
                   "source": far, "target": near, "relation": rid, "support": [rid],
                   "grade": "verified" if is_proved else "candidate", "span": span,
                   "context_handle": "%s-row-%s" % (snap_name, rid)}
            rows.append(row)
        # Open / candidate call frontier when walking outgoing CALLS from a call
        # operation.  An open call cannot return a closed empty answer.
        if edge == "CALLS" and direction == "out":
            for sid in args["seeds"]:
                op = ops.get(sid)
                if op is None or op.get("kind") != "call":
                    continue
                tclosure = str(op.get("target_closure") or "")
                targets = op.get("targets") or []
                if tclosure != "closed" or not targets:
                    open_frontier.append(sid)
                    gaps.append({"kind": "open_call_effect", "op": sid,
                                 "callee": op.get("callee_name"),
                                 "note": "该调用没有闭合的已证目标；空结果不能解释为无影响"})
                for t in targets:
                    if str(t.get("certainty") or "proved") != "proved":
                        candidates.append({"id": sid, "relation": None, "grade": "candidate",
                                           "target": t.get("entity_id"),
                                           "reason": "unverified_call_edge"})
        seen_rows = set(); unique_rows = []
        for r in rows:
            key = (r.get("id"), r.get("relation"), r.get("source"), r.get("target"))
            if key in seen_rows:
                continue
            seen_rows.add(key); unique_rows.append(r)
        rows = unique_rows
        page_rows, page, perr = _page(rows, req, str(snap_name), cursor_scope)
        if perr:
            return _err(snapshot, "invalid_query", perr, req)
        if "exclude_callers" in args:
            applied["exclude_callers"] = args["exclude_callers"]
        unapplied = {k: v for k, v in locked_missing}
        if candidates:
            gaps.append({"kind": "unverified_edges", "count": len(candidates),
                         "note": "候选边未进入已核实集合"})
        scope_bits = []
        if "entry_id" in scope:
            scope_bits.append("entry:%s" % scope["entry_id"])
        if not scope_bits:
            scope_bits.append("global")
        return {"snapshot": snap_name, "status": "ok", "op": "walk",
                "applied": applied, "unapplied": unapplied,
                "rows": page_rows, "ids": [r["id"] for r in page_rows],
                "excluded": excluded, "excluded_ids": excluded,
                "candidates": candidates, "gaps": gaps,
                "coverage": {"scope": scope_bits, "indexed": True, "input_closed": False,
                             "closed": not candidates and not open_frontier
                             and not any(g.get("kind") in ("open_call_effect", "open_effect") for g in gaps)},
                "open_frontier": open_frontier, "page": page}
    if op == "inspect":
        return _inspect(snapshot, prep, req, ents, ops, rels, cursor_scope, _legacy_view, applied)
    return _err(snapshot, "unsupported", "操作 %s 尚未实现" % op, req)


def _inspect(snapshot, prep, req, ents, ops, rels, cursor_scope, _legacy_view, applied, line_reader=None):
    args, scope, snap_name = req['args'], req.get('scope') or {}, req['snapshot']
    ids = args["ids"]
    for iid in ids:
        if iid not in ents and iid not in ops:
            return _err(snapshot, "unresolved_id", "inspect id 不存在：%s" % iid, req, applied=applied)
    parts = set(args["parts"])
    guard_req = {str(g) for g in (scope.get("guard_ids") or [])}
    if guard_req:
        gnames = {g.rsplit(":", 1)[-1] for g in guard_req}
        if {"same_object", "distinct_objects"} <= gnames:
            return _err(snapshot, "invalid_query",
                        "互斥 guard 不能同时成立：%s" % ", ".join(sorted(guard_req)),
                        req, applied=applied, gaps=["conflicting_guards"])
    # Scope entry_id narrows materials/counts to functions reachable from the
    # scoped entry (and only operations owned there); hidden/out-of-scope
    # operation ids are rejected instead of silently shown.
    prep_use = prep
    if scope.get("entry_id"):
        reachable = _reachable_functions(snapshot, ops, scope["entry_id"])
        for iid in ids:
            if iid in ops and str(ops[iid].get("entity_id") or "") not in reachable:
                return _err(snapshot, "unresolved_id", "该操作不在指定入口范围：%s" % iid, req, applied=applied)
        allowed = set(reachable) | {iid for iid in ids if iid in ents}
        allowed |= {eid for eid, e in ents.items()
                    if e.get("kind") in ("field", "type", "file", "directory")}
        _fs, prep_use, _sh = _apply_permission(snapshot, prep, {"allow_entity_ids": sorted(allowed)})
    files = {str(f.get("path")): f for f in snapshot.get("files") or [] if isinstance(f, dict)}
    prep_usage = prep_use.get("usage") or {}
    prep_checks = prep_use.get("checks") or []
    packets = prep_use.get("packets") or {}
    rows: List[Dict[str, Any]] = []
    for iid in ids:
        if iid in ops:
            op = ops[iid]
            span = [op.get("path"), op.get("line"), op.get("col")]
            row: Dict[str, Any] = {"id": iid, "kind": op.get("kind"),
                                   "span": span, "target": op.get("callee_entity")}
            if not row["target"] and op.get("targets"):
                row["target"] = (op["targets"][0] or {}).get("entity_id")
            if "source" in parts:
                file_rec = files.get(str(op.get("path"))) or {}
                lines = str(file_rec.get("content") or "").splitlines()
                line_no = int(op.get("line") or 0)
                snippet = line_reader(op.get("path"),line_no) if line_reader else (lines[line_no - 1] if 0 < line_no <= len(lines) else "")
                row["source"] = {"span": span, "line_text": snippet,
                                 "path": op.get("path"), "file_id": op.get("file_id")}
            if "definition" in parts:
                row["definition"] = {"id": iid, "kind": op.get("kind"),
                                     "label": op.get("label")}
            if "support" in parts:
                row["support"] = sorted({r.get("id") for r in rels.values()
                                         if r.get("source") == iid or r.get("target") == iid})
            if "guards" in parts:
                row["guards"] = list(op.get("condition") or [])
            if "gaps" in parts:
                row["gaps"] = []
            if "alternatives" in parts:
                row["alternatives"] = []
            cons = _provider_consumers(snapshot.get("storage_evidence") or {}, iid)
            if cons:
                row["provider_consumers"] = cons
            rows.append(row)
            continue
        ent = ents[iid]
        u = prep_usage.get(iid)
        if scope.get("entry_id") and isinstance(u, dict) and u.get("subject_kind") == "field":
            scope_ent = ents.get(scope["entry_id"]) or {}
            u = _scoped_usage_for_entry(u, str(scope["entry_id"]),
                                        str(scope_ent.get("name") or ""))
        checks = [c for c in prep_checks if c.get("subject_id") == iid]
        packet = packets.get(iid)
        span_line = int((ent.get("span") or {}).get("start_line") or ent.get("line") or 0)
        span_col = int((ent.get("span") or {}).get("start_col") or ent.get("col") or 1)
        span = [ent.get("path"), span_line, span_col]
        row: Dict[str, Any] = {"id": iid, "kind": ent.get("kind"), "name": ent.get("name"),
                               "span": span}
        if "definition" in parts:
            row["definition"] = {"id": iid, "name": ent.get("name"),
                                 "qualified_name": ent.get("qualified_name"),
                                 "kind": ent.get("kind")}
        if "source" in parts:
            file_rec = files.get(str(ent.get("path"))) or {}
            lines = str(file_rec.get("content") or "").splitlines()
            snippet = line_reader(ent.get("path"),span_line) if line_reader else (lines[span_line - 1] if 0 < span_line <= len(lines) else "")
            row["source"] = {"span": span, "line_text": snippet, "path": ent.get("path")}
        if "guards" in parts:
            row["guards"] = []
        if "alternatives" in parts:
            row["alternatives"] = []
        if "support" in parts:
            row["support"] = [c.get("check_id") for c in checks]
            row["checks"] = checks
        if "context" in parts:
            if u is not None:
                row["usage"] = u
                row["context"] = {"counters": u.get("counters"),
                                  "read_entries": u.get("read_entries"),
                                  "unresolved": u.get("unresolved") or {}}
            else:
                row["usage"] = None
                row["context"] = {}
        if "effects" in parts:
            row["effects"] = {"open_effects": (u or {}).get("open_effects") or [],
                              "unresolved": (u or {}).get("unresolved") or {}}
        if "gaps" in parts:
            gset = set()
            for c in checks:
                gset.update(c.get("missing") or [])
            if u:
                for g in u.get("frontiers") or []:
                    gset.add(g.get("kind") if isinstance(g, dict) else str(g))
                for e in u.get("open_effects") or []:
                    gset.add("open_effect")
            row["gaps"] = sorted(gset)
        material_parts = parts & {"context", "support", "effects", "gaps"}
        if material_parts:
            if packet is not None:
                row["packet"] = packet
            se_entries = []
            for idx_e in ((snapshot.get("storage_evidence") or {}).get("by_entry") or {}).get(iid, []):
                try:
                    se_entries.append(snapshot["storage_evidence"]["entries"][idx_e])
                except (IndexError, TypeError):
                    pass
            if not se_entries:
                se_entries = list((u or {}).get("storage_evidence") or [])
            if guard_req:
                se_entries = _filter_storage_entries(se_entries, guard_req)
                if not se_entries:
                    return _err(snapshot, "invalid_query",
                                "指定 guard 与主体证据无相容分支", req,
                                applied=applied, gaps=["guards_incompatible"])
            # Only this field's branches when inspecting a field; a function
            # can expose its per-field entries as separate records.
            if se_entries:
                row["storage_evidence"] = se_entries
        rows.append(row)
    page_rows, page, perr = _page(rows, req, str(snap_name), cursor_scope)
    if perr:
        return _err(snapshot, "invalid_query", perr, req)
    out: Dict[str, Any] = {"snapshot": snap_name, "status": "ok", "op": "inspect",
           "applied": {"ids": ids, "parts": sorted(parts)}, "unapplied": {},
           "rows": page_rows, "candidates": [],
           "gaps": sorted({g for r in page_rows for g in r.get("gaps") or []}),
           "coverage": prep.get("manifest", {}).get("coverage") or {},
           "page": page}
    single = len(ids) == 1 and len(page_rows) == 1 and page_rows[0].get("id") == ids[0]
    if single:
        row0 = page_rows[0]
        if row0.get("span") is not None:
            out["span"] = row0.get("span")
        if row0.get("target") is not None:
            out["target"] = row0.get("target")
        if "context" in parts and row0.get("usage") is not None:
            out["usage"] = row0.get("usage")
        if "support" in parts and row0.get("checks") is not None:
            out["checks"] = row0.get("checks")
            out["materials"] = row0.get("checks")
        if "support" in parts and row0.get("storage_evidence") is not None:
            out["storage_evidence"] = row0.get("storage_evidence")
        if parts & {"context", "support", "effects", "gaps"} and row0.get("packet") is not None:
            out["packet"] = row0.get("packet")
        if row0.get("provider_consumers"):
            out["provider_consumers"] = row0.get("provider_consumers")
    if "support" in parts and isinstance(snapshot.get("proof_graph"), dict):
        from .proof_finalize import proof_view
        views: List[Dict[str, Any]] = []
        for row in page_rows:
            if not isinstance(row, dict):
                continue
            subj = None
            if row.get("kind") == "function":
                subj = row.get("id")
            elif row.get("entity_id"):
                subj = row.get("entity_id")
            if not subj:
                continue
            pv = proof_view(snapshot, subject_id=str(subj))
            if pv and (pv.get("assertions") or pv.get("legacy_dependencies")):
                row["proof_assertion_ids"] = [a["id"] for a in pv["assertions"]]
                row["proof_decisions"] = {a["id"]: a.get("decision") for a in pv["assertions"]}
                if pv.get("legacy_dependencies"):
                    row["proof_legacy_dependencies"] = [
                        {"id": d.get("id"), "claim_id": d.get("claim_id"),
                         "status": d.get("status"), "grants_proof": False}
                        for d in pv["legacy_dependencies"]]
                views.append(pv)
        if views:
            # Deduplicate by graph digest+first assertion key.
            uniq = []
            seen_v = set()
            for pv in views:
                key = (pv.get("graph_digest"), tuple(a["id"] for a in pv.get("assertions") or []),
                       tuple(d.get("id") for d in pv.get("legacy_dependencies") or []))
                if key not in seen_v:
                    seen_v.add(key); uniq.append(pv)
            out["proof_dependency"] = uniq[0] if len(uniq) == 1 else uniq
            first = uniq[0]
            out["support_groups"] = first.get("groups") or []
            out["proof_roots"] = first.get("roots") or []
            out["proof_chain"] = first.get("finite_chain") or []
            out["proof_settlement"] = first.get("settlement") or {}
    if isinstance(_legacy_view, dict) and _legacy_view.get("applies"):
        risks = [r.get("risk_id") for r in _legacy_view.get("risks") or []]
        out["legacy_rule_unverified"] = True
        out["proof_eligible"] = False
        out["risk_visible"] = True
        out["legacy_risk_ids"] = risks
        out["legacy_reason"] = _legacy_view.get("reason")
        for row in page_rows:
            if "storage_evidence" in row:
                row["legacy_rule_unverified"] = True
                row["proof_eligible"] = False
                row["legacy_risk_ids"] = risks
                row["risk_visible"] = True
        if "storage_evidence" in out:
            out["storage_evidence"] = page_rows[0].get("storage_evidence") if page_rows else out.get("storage_evidence")
    return out
