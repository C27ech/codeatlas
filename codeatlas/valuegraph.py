"""Query helpers for the optional vg-1 value/state version extension.

Old snapshots are readable: a missing ``value_versions`` block is reported as
``not_recorded`` and is never interpreted as "zero accesses". All helpers are
read-only and operate on the published snapshot dict.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Tuple

SCHEMA = "vg-1"
VALUE_KINDS = ("value_version", "state_version", "storage_location")
REL_TYPES = ("DEFINES", "USES", "FLOWS_TO", "REFS", "READS", "WRITES",
             "VERSION_OF", "CONTENT", "STATE_IN", "STATE_OUT")


def extension_status(snapshot: Any) -> Dict[str, Any]:
    snap = snapshot if isinstance(snapshot, dict) else {}
    info = snap.get("value_versions")
    if not isinstance(info, dict):
        return {"schema": SCHEMA, "status": "not_recorded",
                "note": "该快照未记录值/状态版本扩展（旧版协议）；未记录不等于没有访问或状态变化。"}
    if info.get("schema") != SCHEMA:
        return {"schema": SCHEMA, "status": "not_recorded",
                "note": "快照的值版本扩展 schema 未知：%s；未按零访问解释。" % info.get("schema")}
    return dict(info)


def _index(snapshot: Any) -> Dict[str, Any]:
    snap = snapshot if isinstance(snapshot, dict) else {}
    ents = {str(e.get("id")): e for e in (snap.get("entities") or [])
            if isinstance(e, dict) and e.get("id")}
    ops = {str(o.get("id")): o for o in (snap.get("operations") or [])
           if isinstance(o, dict) and o.get("id")}
    rels = [r for r in (snap.get("relations") or []) if isinstance(r, dict)]
    out: Dict[str, List[Dict[str, Any]]] = {}
    inc: Dict[str, List[Dict[str, Any]]] = {}
    for r in rels:
        out.setdefault(str(r.get("source") or ""), []).append(r)
        inc.setdefault(str(r.get("target") or ""), []).append(r)
    return {"snap": snap, "entities": ents, "ops": ops, "relations": rels,
            "rel_out": out, "rel_in": inc,
            "values": [e for e in ents.values() if e.get("kind") == "value_version"],
            "states": [e for e in ents.values() if e.get("kind") == "state_version"],
            "locations": [e for e in ents.values() if e.get("kind") == "storage_location"]}


def _scope_matches(ent: Dict[str, Any], build_id: Optional[str] = None,
                   function: Optional[str] = None) -> bool:
    if build_id and str(ent.get("build_id") or "") != str(build_id):
        return False
    if function and str(ent.get("function") or "") != str(function):
        return False
    return True


def _short_op(op: Dict[str, Any]) -> Dict[str, Any]:
    return {"id": op.get("id"), "line": op.get("line"), "address": op.get("address"),
            "address_hex": op.get("address_hex"), "label": op.get("label"),
            "kind": op.get("kind"), "location": op.get("location"),
            "path": op.get("path"), "function": op.get("function"),
            "value": op.get("value"), "condition": list(op.get("condition") or []),
            "detail": op.get("detail")}


def _short_ent(ent: Dict[str, Any]) -> Dict[str, Any]:
    return {k: ent.get(k) for k in (
        "id", "kind", "name", "token", "value", "value_kind", "status", "width",
        "segments", "derived_from", "location_id", "state_kind", "version",
        "content_value_id", "content_token", "space", "register", "offset", "size",
        "function", "build_id", "architecture", "optimization", "guards",
        "defined_by_operation", "defined_by_line", "summary", "span", "location")}


def _find_values(idx: Dict[str, Any], target: str, *, build_id: Optional[str] = None,
                 function: Optional[str] = None, kind: str = "value_version") -> List[Dict[str, Any]]:
    t = str(target or "").strip()
    if not t:
        return []
    # A direct entity id is exact and never ambiguous.
    ent = idx["entities"].get(t)
    if ent is not None and ent.get("kind") == kind and _scope_matches(ent, build_id, function):
        return [ent]
    cands = []
    for e in idx["values"] if kind == "value_version" else idx["states"]:
        if not _scope_matches(e, build_id, function):
            continue
        if str(e.get("token") or "") == t or str(e.get("name") or "") == t:
            cands.append(e)
    return cands


def trace_value(snapshot: Any, target: str, *, build_id: Optional[str] = None,
                function: Optional[str] = None, direction: str = "both") -> Dict[str, Any]:
    """Trace one value version (or state version) to definitions/uses/flows.

    ``direction``: ``"up"`` (sources), ``"down"`` (consumers), ``"both"``.
    """
    status = extension_status(snapshot)
    if status.get("status") != "recorded":
        return {"found": False, "status": status.get("status"), "schema": SCHEMA,
                "note": status.get("note"), "query": target}
    idx = _index(snapshot)
    value_cands = _find_values(idx, target, build_id=build_id, function=function)
    if len(value_cands) > 1:
        return {"found": False, "status": "ambiguous", "schema": SCHEMA, "query": target,
                "candidates": [_short_ent(e) for e in value_cands],
                "note": "token %s 在多个值版本间不唯一（%d 个候选）；请给出构建/函数或完整实体 ID，不静默挑选首个。" % (
                    target, len(value_cands))}
    state_cands = _find_values(idx, target, build_id=build_id, function=function, kind="state_version")
    if len(state_cands) > 1:
        return {"found": False, "status": "ambiguous", "schema": SCHEMA, "query": target,
                "candidates": [_short_ent(e) for e in state_cands],
                "note": "token %s 在多个状态版本间不唯一（%d 个候选）；请给出构建/函数或完整实体 ID，不静默挑选首个。" % (
                    target, len(state_cands))}
    state_ent = state_cands[0] if state_cands else None
    ent = value_cands[0] if value_cands else None
    if state_ent is not None and ent is None:
        content = state_ent.get("content_value_id")
        ent = idx["entities"].get(str(content)) if content else None
    if ent is None and state_ent is None:
        return {"found": False, "status": "not_found", "schema": SCHEMA,
                "note": "未找到值/状态版本 %s%s；需要指定构建/函数或完整 token。" % (
                    target, ("（构建 %s，函数 %s）" % (build_id, function)) if (build_id or function) else ""),
                "query": target}
    anchor = state_ent or ent
    eid = str(anchor.get("id"))
    definitions = []
    uses = []
    # A state version is defined by STATE_OUT writes and consumed by STATE_IN
    # reads; a value version is defined by DEFINES and consumed by USES.
    type_def = "STATE_OUT" if state_ent is not None else "DEFINES"
    type_use = "STATE_IN" if state_ent is not None else "USES"
    for r in idx["rel_in"].get(eid, []):
        if r.get("type") == type_def:
            op = idx["ops"].get(str(r.get("source")))
            if op:
                definitions.append({"relation_id": r.get("id"), "op": _short_op(op),
                                    "qualifiers": r.get("qualifiers") or {}})
    for r in idx["rel_in"].get(eid, []):
        if r.get("type") == type_use:
            op = idx["ops"].get(str(r.get("source")))
            if op:
                uses.append({"relation_id": r.get("id"), "op": _short_op(op),
                             "qualifiers": r.get("qualifiers") or {}})

    def walk(start: str, backward: bool, max_nodes: int = 80) -> List[Dict[str, Any]]:
        seen = {start}
        queue: List[str] = [start]
        out: List[Dict[str, Any]] = []
        while queue and len(out) < max_nodes:
            cur = queue.pop(0)
            for r in (idx["rel_in"].get(cur, []) if backward else idx["rel_out"].get(cur, [])):
                if r.get("type") != "FLOWS_TO":
                    continue
                other = str(r.get("source") if backward else r.get("target"))
                if other in seen or other not in idx["entities"]:
                    continue
                seen.add(other)
                queue.append(other)
                out.append({"relation_id": r.get("id"), "entity": _short_ent(idx["entities"][other]),
                            "qualifiers": r.get("qualifiers") or {}, "scope": r.get("scope") or {}})
        return out

    upstream = walk(eid, True) if direction in ("up", "both") else []
    downstream = walk(eid, False) if direction in ("down", "both") else []
    states = []
    if state_ent is not None:
        states.append(_short_ent(state_ent))
    if ent is not None and ent.get("kind") == "value_version":
        for r in idx["rel_in"].get(str(ent.get("id")), []):
            if r.get("type") == "CONTENT":
                st = idx["entities"].get(str(r.get("source")))
                if st is not None and st.get("id") not in {x.get("id") for x in states}:
                    states.append(_short_ent(st))
    segments = list((ent or anchor).get("segments") or [])
    # Byte-range / projection contributors: a composite read state's content
    # segments name the write state, value token and source byte for each
    # covered interval.  Resolve them back to the ORIGINAL write operations,
    # never to the reading instruction.
    _scope_b = build_id or (state_ent or ent or {}).get("build_id")
    _scope_f = function or (state_ent or ent or {}).get("function")

    def _find_by_token(kind: str, token: Any) -> Optional[Dict[str, Any]]:
        if token in (None, ""):
            return None
        pool = idx["states"] if kind == "state_version" else idx["values"]
        for e in pool:
            if str(e.get("token") or "") != str(token):
                continue
            if _scope_b and str(e.get("build_id") or "") != str(_scope_b):
                continue
            if _scope_f and str(e.get("function") or "") != str(_scope_f):
                continue
            return e
        return None

    contributors: List[Dict[str, Any]] = []
    raw_content = ent if state_ent is None else (
        idx["entities"].get(str(state_ent.get("content_value_id")))
        if state_ent.get("content_value_id") else None)
    if raw_content is not None:
        by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for seg in raw_content.get("segments") or []:
            if not isinstance(seg, dict):
                continue
            ws = str(seg.get("write_state") or "")
            tok = str(seg.get("source") or "")
            if not ws:
                continue
            key = (ws, tok)
            item = by_key.get(key)
            if item is None:
                st_ent = _find_by_token("state_version", ws)
                val_ent = _find_by_token("value_version", tok) if tok and tok != "unknown" else None
                op_id = str(st_ent.get("defined_by_operation") or "") if st_ent is not None else ""
                op = idx["ops"].get(op_id) if op_id else None
                item = {
                    "write_state": ws,
                    "state_entity": str(st_ent.get("id")) if st_ent is not None else None,
                    "write_operation_id": op_id or None,
                    "write_operation": _short_op(op) if op is not None else None,
                    "value": tok or None,
                    "value_entity": str(val_ent.get("id")) if val_ent is not None else None,
                    "ranges": [],
                }
                by_key[key] = item
                contributors.append(item)
            item["ranges"].append({
                "start": seg.get("start"), "end": seg.get("end"),
                "source_byte": seg.get("source_byte"),
                "store_offset": seg.get("store_offset"),
                "store_size": seg.get("store_size"),
                "known_byte": seg.get("known_byte"),
            })
    return {"found": True, "status": "recorded", "schema": SCHEMA,
            "entity": _short_ent(ent) if ent is not None else None,
            "state": _short_ent(state_ent) if state_ent is not None else None,
            "definitions": definitions, "uses": uses,
            "upstream": upstream, "downstream": downstream,
            "states_containing_value": states,
            "segments": segments, "contributors": contributors,
            "note": "沿 DEFINES/USES/FLOWS_TO/CONTENT 追踪同一快照内的值版本；仅覆盖已记录符号路径，绑定/条件见 qualifiers 与 guards。"}


def trace_location(snapshot: Any, *, build_id: Optional[str] = None,
                   function: Optional[str] = None, space: Optional[str] = None,
                   offset: Optional[int] = None, size: Optional[int] = None,
                   location_key: Optional[str] = None) -> Dict[str, Any]:
    """Return locations with their state versions and raw read/write operations."""
    status = extension_status(snapshot)
    if status.get("status") != "recorded":
        return {"found": False, "status": status.get("status"), "schema": SCHEMA,
                "note": status.get("note"), "locations": []}
    idx = _index(snapshot)
    picked = []
    for loc in idx["locations"]:
        if not _scope_matches(loc, build_id, function):
            continue
        if space and str(loc.get("space") or "") != space:
            continue
        if offset is not None and loc.get("offset") != int(offset):
            continue
        if size is not None and loc.get("size") != int(size):
            continue
        if location_key and str(loc.get("location_key") or loc.get("name")) != str(location_key):
            continue
        picked.append(loc)
    results = []
    for loc in picked:
        lid = str(loc.get("id"))
        states = []
        for r in idx["rel_in"].get(lid, []):
            if r.get("type") == "VERSION_OF":
                st = idx["entities"].get(str(r.get("source")))
                if st:
                    states.append(_short_ent(st))
        reads = []
        writes = []
        for r in idx["rel_in"].get(lid, []):
            if r.get("type") not in ("READS", "WRITES"):
                continue
            op = idx["ops"].get(str(r.get("source")))
            if op is None:
                continue
            item = {"relation_id": r.get("id"), "op": _short_op(op),
                    "qualifiers": r.get("qualifiers") or {}, "condition": list(r.get("condition") or []),
                    "certainty": r.get("certainty")}
            (reads if r.get("type") == "READS" else writes).append(item)
        reads.sort(key=lambda x: (x["op"].get("line") or 0, x["op"].get("id") or ""))
        writes.sort(key=lambda x: (x["op"].get("line") or 0, x["op"].get("id") or ""))
        results.append({"location": _short_ent(loc), "states": states,
                        "reads": reads, "writes": writes})
    return {"found": bool(results), "status": "recorded", "schema": SCHEMA,
            "locations": results,
            "note": "原始访问按操作位置列出；同一位置的状态版本按 VERSION_OF/CONTENT/STATE_IN/STATE_OUT 关联，空列表只代表该版本未记录，不代表运行中未发生。"}


def function_value_graph(snapshot: Any, *, build_id: Optional[str] = None,
                         function: Optional[str] = None) -> Dict[str, Any]:
    """Return value-graph entities and relations filtered by build/function."""
    status = extension_status(snapshot)
    if status.get("status") != "recorded":
        return {"status": status.get("status"), "schema": SCHEMA, "note": status.get("note"),
                "values": [], "states": [], "locations": [], "relations": []}
    idx = _index(snapshot)
    vals = [_short_ent(e) for e in idx["values"] if _scope_matches(e, build_id, function)]
    sts = [_short_ent(e) for e in idx["states"] if _scope_matches(e, build_id, function)]
    locs = [_short_ent(e) for e in idx["locations"] if _scope_matches(e, build_id, function)]
    ids = {str(e["id"]) for e in vals + sts + locs}
    rels = []
    for r in idx["relations"]:
        if r.get("type") not in REL_TYPES:
            continue
        src, tgt = str(r.get("source")), str(r.get("target"))
        if src in ids or tgt in ids:
            if (build_id or function):
                # Keep relations whose endpoints belong to this scope where the
                # endpoint is a value-graph entity; op endpoints are checked by scope.
                sc = r.get("scope") or {}
                if sc.get("build_id") and build_id and sc.get("build_id") != build_id:
                    continue
                if sc.get("entry") and function and sc.get("entry") != function:
                    continue
            rels.append(r)
    return {"status": "recorded", "schema": SCHEMA, "values": vals, "states": sts,
            "locations": locs, "relations": rels, "counts": status.get("counts") or {},
            "note": status.get("note") or ""}
