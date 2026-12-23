"""Multi-ownership DAG and path-scoped context helpers (design v0.3).

A member may have zero, one or many logical upper groups in the same view.
Ownership is stored only as individual ``CONTAINS`` relation records plus the
optional ``ownership`` block; no entity receives a single ``parent_id`` or a
global "primary owner". Paths are kept separately from entity identity.

The module is read-only. It never runs a target program or a model.
"""
from __future__ import annotations

import json
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

SCHEMA = "ca-ownership-1"
VIEW_DEFAULT = "function_map"
LOGICAL_KIND = "logical_group"
CATEGORY_GROUP = "功能分组"
CATEGORY_MEMBER = "功能归属"


def _as_text(value: Any, default: str = "") -> str:
    return value if isinstance(value, str) else ("" if value is None else str(value))


def _norm_evidence(raw: Any) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    seen: Set[str] = set()
    items = raw if isinstance(raw, list) else ([raw] if raw not in (None, "") else [])
    for item in items:
        if isinstance(item, dict):
            eid = _as_text(item.get("id") or item.get("ref") or item.get("label")).strip()
            label = _as_text(item.get("label") or item.get("title") or eid).strip()
        else:
            eid = _as_text(item).strip()
            label = eid
        if not eid or eid in seen:
            continue
        seen.add(eid)
        out.append({"id": eid, "label": label or eid})
    return out


def normalise_manifest(data: Any, source_path: str) -> Dict[str, Any]:
    """Validate one ``ca-ownership-1`` manifest. Returns a JSON-friendly dict.

    Only declarations are represented here; resolving members and checking
    cycles happens when the snapshot is built. Invalid manifest parts are
    reported and skipped, never guessed.
    """
    errors: List[str] = []
    if not isinstance(data, dict):
        return {"schema": SCHEMA, "source": source_path, "ok": False,
                "errors": ["ownership manifest 必须是 JSON 对象"], "groups": [],
                "memberships": [], "notes": [], "view": {"id": VIEW_DEFAULT, "title": "功能地图"}}
    schema = _as_text(data.get("schema") or SCHEMA)
    if schema != SCHEMA:
        errors.append("不支持的 ownership schema：%s" % schema)
    view_raw = data.get("view") if isinstance(data.get("view"), dict) else {}
    view_id = _as_text(view_raw.get("id") or data.get("view_id") or VIEW_DEFAULT).strip() or VIEW_DEFAULT
    view = {"id": view_id, "title": _as_text(view_raw.get("title") or view_id),
            "description": _as_text(view_raw.get("description") or "")}
    groups: List[Dict[str, Any]] = []
    seen_groups: Set[str] = set()
    for raw in data.get("groups") or []:
        if not isinstance(raw, dict):
            errors.append("groups 项不是对象")
            continue
        gid = _as_text(raw.get("id")).strip()
        if not gid:
            errors.append("group 缺少 id")
            continue
        if gid in seen_groups:
            errors.append("重复的 group id：%s" % gid)
            continue
        seen_groups.add(gid)
        parent = raw.get("parent")
        parent_id = _as_text(parent.get("id") if isinstance(parent, dict) else parent).strip() or None
        groups.append({"id": gid, "name": _as_text(raw.get("name") or gid), "parent": parent_id,
                       "summary": _as_text(raw.get("summary") or ""),
                       "supports": [{"manifest": source_path, "declaration": "group:%s" % gid}]})
    memberships: List[Dict[str, Any]] = []
    for idx, raw in enumerate(data.get("memberships") or []):
        if not isinstance(raw, dict):
            errors.append("memberships[%d] 不是对象" % idx)
            continue
        upper = _as_text(raw.get("upper") or raw.get("group")).strip()
        member = raw.get("member") if raw.get("member") is not None else raw.get("function")
        if not upper or member in (None, ""):
            errors.append("memberships[%d] 缺少 upper 或 member" % idx)
            continue
        mid = _as_text(raw.get("id") or "auto:%s:membership:%d" % (source_path, idx + 1))
        mev = _norm_evidence(raw.get("evidence"))
        memberships.append({
            "id": mid, "upper": upper, "member": member,
            "category": _as_text(raw.get("category") or CATEGORY_MEMBER),
            "evidence": mev,
            "supports": [{"manifest": source_path, "declaration": "membership:%s" % mid,
                          "evidence": [dict(e) for e in mev]}],
        })
    notes: List[Dict[str, Any]] = []
    for idx, raw in enumerate(data.get("context_notes") or data.get("notes") or []):
        if not isinstance(raw, dict):
            errors.append("context_notes[%d] 不是对象" % idx)
            continue
        text = _as_text(raw.get("note") or raw.get("text") or raw.get("summary")).strip()
        member = raw.get("member") if raw.get("member") is not None else raw.get("function")
        if not text or member in (None, ""):
            errors.append("context_notes[%d] 缺少 note 或 member" % idx)
            continue
        upper = raw.get("upper") or raw.get("group")
        upper_id = _as_text(upper).strip() or None
        nid = _as_text(raw.get("id") or "auto:%s:note:%d" % (source_path, idx + 1))
        notes.append({"id": nid, "upper": upper_id, "member": member, "note": text,
                      "evidence": _norm_evidence(raw.get("evidence")),
                      "context_scope": "shared" if upper_id is None else "upper",
                      "supports": [{"manifest": source_path, "declaration": "context_note:%s" % nid}]})
    return {"schema": SCHEMA, "source": source_path, "ok": not errors,
            "errors": errors, "view": view, "groups": groups,
            "memberships": memberships, "notes": notes}


def ownership_info(snapshot: Any) -> Dict[str, Any]:
    snap = snapshot if isinstance(snapshot, dict) else {}
    info = snap.get("ownership")
    if not isinstance(info, dict) or info.get("schema") != SCHEMA:
        return {"schema": SCHEMA, "status": "not_recorded", "views": [], "conflicts": [],
                "note": "该快照未记录逻辑归属扩展；未记录不等于节点没有上层或成员。"}
    return dict(info)


def _entities(snapshot: Any, kind: str) -> List[Dict[str, Any]]:
    return [e for e in (snapshot.get("entities") or [])
            if isinstance(e, dict) and e.get("kind") == kind]


def _short_ent(ent: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not ent:
        return None
    return {k: ent.get(k) for k in ("id", "kind", "name", "qualified_name", "view_id", "group_id",
                                    "summary", "supports", "member_id", "upper_id", "note",
                                    "evidence", "context_scope", "path")}


def _is_logical_contains(rel: Dict[str, Any], view_id: Optional[str] = None) -> bool:
    if _as_text(rel.get("type")) != "CONTAINS":
        return False
    q = rel.get("qualifiers") if isinstance(rel.get("qualifiers"), dict) else {}
    sc = rel.get("scope") if isinstance(rel.get("scope"), dict) else {}
    if _as_text(q.get("containment_kind")) != LOGICAL_KIND:
        return False
    rid = _as_text(q.get("view_id") or sc.get("view_id"))
    if view_id and rid != view_id:
        return False
    return True


def _edge_evidence(rel: Dict[str, Any]) -> List[Dict[str, str]]:
    q = rel.get("qualifiers") if isinstance(rel.get("qualifiers"), dict) else {}
    out: List[Dict[str, str]] = []
    seen: Set[str] = set()
    for sup in q.get("supports") or []:
        if not isinstance(sup, dict):
            continue
        for ev in _norm_evidence(sup.get("evidence")):
            if ev["id"] not in seen:
                seen.add(ev["id"])
                out.append(ev)
    for ev in _norm_evidence(q.get("evidence")):
        if ev["id"] not in seen:
            seen.add(ev["id"])
            out.append(ev)
    return out


def _edge_public(rel: Dict[str, Any]) -> Dict[str, Any]:
    q = rel.get("qualifiers") if isinstance(rel.get("qualifiers"), dict) else {}
    sc = rel.get("scope") if isinstance(rel.get("scope"), dict) else {}
    return {"id": rel.get("id"), "type": rel.get("type"), "source": rel.get("source"),
            "target": rel.get("target"), "label": rel.get("label"),
            "certainty": rel.get("certainty"), "view_id": q.get("view_id") or sc.get("view_id"),
            "category": q.get("category") or sc.get("category"),
            "containment_kind": q.get("containment_kind"), "supports": q.get("supports") or [],
            "evidence": _edge_evidence(rel), "span": rel.get("span"),
            "hierarchy_conflict": bool(q.get("hierarchy_conflict")),
            "qualifiers": q, "scope": sc}


def _effective_edges(snapshot: Any, view_id: Optional[str] = None,
                     excluded_edge_ids: Optional[Iterable[str]] = None,
                     include_conflict: bool = False) -> List[Dict[str, Any]]:
    excluded = {str(x) for x in (excluded_edge_ids or []) if x}
    out = []
    for r in snapshot.get("relations") or []:
        if not isinstance(r, dict) or not _is_logical_contains(r, view_id):
            continue
        if _as_text(r.get("id")) in excluded:
            continue
        if not include_conflict and (_as_text(r.get("certainty")) == "conflict"
                                     or bool((r.get("qualifiers") or {}).get("hierarchy_conflict"))):
            continue
        out.append(r)
    out.sort(key=lambda r: (_as_text(r.get("id")), _as_text(r.get("source")), _as_text(r.get("target"))))
    return out


def _group_entities(snapshot: Any, view_id: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    out = {}
    for e in _entities(snapshot, "group"):
        if view_id and _as_text(e.get("view_id")) != view_id:
            continue
        out[_as_text(e.get("id"))] = e
    return out


def _merge_supports(edges: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen: Set[str] = set()
    out: List[Dict[str, Any]] = []
    for edge in edges:
        q = edge.get("qualifiers") if isinstance(edge.get("qualifiers"), dict) else {}
        for sup in q.get("supports") or []:
            if not isinstance(sup, dict):
                continue
            key = json.dumps(sup, ensure_ascii=False, sort_keys=True)
            if key in seen:
                continue
            seen.add(key)
            out.append(dict(sup))
    out.sort(key=lambda s: (_as_text(s.get("manifest")), _as_text(s.get("declaration")), json.dumps(s, ensure_ascii=False, sort_keys=True)))
    return out


def _merge_evidence(edges: Sequence[Dict[str, Any]]) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    seen: Set[str] = set()
    for edge in edges:
        for ev in _edge_evidence(edge):
            if ev["id"] not in seen:
                seen.add(ev["id"])
                out.append(ev)
    return out


def direct_uppers(snapshot: Any, member_id: str, *, view_id: Optional[str] = None,
                  excluded_edge_ids: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
    """Return all effective direct logical uppers of ``member_id``, deduped by upper entity."""
    groups = _group_entities(snapshot, view_id)
    by_upper: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for edge in _effective_edges(snapshot, view_id, excluded_edge_ids):
        if _as_text(edge.get("target")) != str(member_id):
            continue
        if _as_text(edge.get("source")) not in groups:
            continue
        by_upper[_as_text(edge.get("source"))].append(edge)
    out = []
    for uid, edges in by_upper.items():
        upp = groups[uid]
        out.append({"upper": _short_ent(upp), "upper_id": uid, "view_id": _as_text(upp.get("view_id")),
                    "edges": [_edge_public(e) for e in edges],
                    "categories": sorted({_as_text((e.get("qualifiers") or {}).get("category")) for e in edges if e.get("qualifiers")}),
                    "supports": _merge_supports(edges), "evidence": _merge_evidence(edges)})
    out.sort(key=lambda x: x["upper_id"])
    return out


def group_members(snapshot: Any, upper_id: str, *, view_id: Optional[str] = None,
                  excluded_edge_ids: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
    """Return direct logical members of ``upper_id`` (deduped by member entity)."""
    ents = {e["id"]: e for e in (snapshot.get("entities") or []) if isinstance(e, dict) and e.get("id")}
    groups = _group_entities(snapshot, view_id)
    by_member: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for edge in _effective_edges(snapshot, view_id, excluded_edge_ids):
        if _as_text(edge.get("source")) != str(upper_id):
            continue
        tgt = _as_text(edge.get("target"))
        if tgt in ents:
            by_member[tgt].append(edge)
    out = []
    for mid, edges in by_member.items():
        ent = ents[mid]
        out.append({"member": _short_ent(ent), "member_id": mid, "member_kind": _as_text(ent.get("kind")),
                    "edges": [_edge_public(e) for e in edges],
                    "categories": sorted({_as_text((e.get("qualifiers") or {}).get("category")) for e in edges if e.get("qualifiers")}),
                    "supports": _merge_supports(edges), "evidence": _merge_evidence(edges)})
    out.sort(key=lambda x: x["member_id"])
    return out


def _path_key(view_id: Optional[str], edge_ids: Sequence[str]) -> str:
    """Stable machine navigation key: view + ordered relation ids.

    Display names are deliberately excluded, so renaming a group changes the
    breadcrumb but not the persisted selection/expansion key.
    """
    return "v:%s|e:%s" % (_as_text(view_id) or "*", ",".join(str(x) for x in edge_ids))


def _path_public(snapshot: Any, edge_seq: Sequence[Dict[str, Any]], *, groups: Dict[str, Dict[str, Any]],
                 member_id: str, from_id: Optional[str] = None,
                 full: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    ents = {e["id"]: e for e in (snapshot.get("entities") or []) if isinstance(e, dict) and e.get("id")}
    node_ids: List[str] = []
    if edge_seq:
        node_ids = [_as_text(edge_seq[0].get("source"))]
        for e in edge_seq:
            tgt = _as_text(e.get("target"))
            if tgt not in node_ids:
                node_ids.append(tgt)
    view_id = None
    for e in edge_seq:
        q = e.get("qualifiers") if isinstance(e.get("qualifiers"), dict) else {}
        sc = e.get("scope") if isinstance(e.get("scope"), dict) else {}
        view_id = _as_text(q.get("view_id") or sc.get("view_id"))
        if view_id:
            break
    nodes = []
    for nid in node_ids:
        ent = groups.get(nid) or ents.get(nid)
        nodes.append(_short_ent(ent) or {"id": nid, "name": nid, "kind": None})
    edge_ids = [_as_text(e.get("id")) for e in edge_seq]
    label = " → ".join(_as_text((n or {}).get("name") or (n or {}).get("id")) for n in nodes)
    rec: Dict[str, Any] = {
        "view_id": view_id,
        "member_id": str(member_id), "from_id": str(from_id) if from_id else None,
        "nodes": nodes, "node_ids": node_ids,
        "edges": [_edge_public(e) for e in edge_seq], "edge_ids": edge_ids,
        "categories": sorted({_as_text((e.get("qualifiers") or {}).get("category")) for e in edge_seq if e.get("qualifiers")}),
        "supports": _merge_supports(edge_seq), "evidence": _merge_evidence(edge_seq),
        "direct_upper_id": _as_text(edge_seq[-1].get("source")) if edge_seq else None,
        "root_id": node_ids[0] if node_ids else None,
        "path_label": label,
        "path_key": _path_key(view_id, edge_ids),
    }
    if from_id:
        rec["suffix"] = True
    if full is not None:
        rec["upstream_paths"] = [full]
    return rec


def _upstream_full_paths(snapshot: Any, fid: str, *, groups: Dict[str, Dict[str, Any]],
                         edges_eff: Sequence[Dict[str, Any]], max_depth: int,
                         max_paths: int) -> List[Dict[str, Any]]:
    """All effective root→fid paths through any views containing fid (for from_id context)."""
    pred: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for e in edges_eff:
        src, tgt = _as_text(e.get("source")), _as_text(e.get("target"))
        if src in groups:
            pred[tgt].append(e)
    for tgt in pred:
        pred[tgt].sort(key=lambda e: (_as_text(e.get("id")), _as_text(e.get("source"))))
    out: List[Dict[str, Any]] = []

    def walk(node: str, edges_rev: List[Dict[str, Any]], seen: Set[str]) -> None:
        if len(out) >= max_paths or len(edges_rev) > max_depth:
            return
        cands = [e for e in pred.get(node, []) if _as_text(e.get("source")) not in seen]
        if not cands:
            e_seq = list(reversed(edges_rev))
            if e_seq:
                out.append(_path_public(snapshot, e_seq, groups=groups, member_id=fid, from_id=None))
            return
        for e in cands:
            src = _as_text(e.get("source"))
            walk(src, edges_rev + [e], seen | {src})

    walk(str(fid), [], {str(fid)})
    # fid as a root (no upstream edges) still needs a full-path context marker.
    if not out:
        out.append({"view_id": next((_as_text((g or {}).get("view_id")) for g in groups.values()
                                     if _as_text((g or {}).get("id")) == str(fid)), None),
                    "member_id": str(fid), "nodes": [_short_ent(groups.get(str(fid))) or {"id": str(fid), "name": str(fid)}],
                    "node_ids": [str(fid)], "edge_ids": [], "edges": [], "path_label": str(fid),
                    "path_key": _path_key(next((_as_text((g or {}).get("view_id")) for g in groups.values()
                                                 if _as_text((g or {}).get("id")) == str(fid)), None), [])})
    return out


def _paths_bundle(snapshot: Any, member_id: str, *, view_id: Optional[str] = None,
                  from_id: Optional[str] = None, excluded_edge_ids: Optional[Iterable[str]] = None,
                  max_paths: Optional[int] = None, max_depth: Optional[int] = None
                  ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Return paths plus explicit completeness/limit metadata.

    * With ``from_id`` the start restriction is applied first: only paths
      starting at that node are traversed, then deduplicated by ordered edges
      (a shared suffix from the same start is one path).  Distinct full
      root→…→from_id paths are attached as ``upstream_paths`` so no upstream
      context is lost.
    * Without ``from_id`` all root→member paths are enumerated (bounded by
      max_paths/max_depth with explicit truncation metadata).  Counts are
      never silently capped.
    """
    limit = max(1, int(max_paths if max_paths is not None else 4096))
    depth_limit = max(1, int(max_depth if max_depth is not None else 256))
    groups = _group_entities(snapshot, view_id)
    edges_all = _effective_edges(snapshot, view_id, excluded_edge_ids)
    edges_eff = [e for e in edges_all if _as_text(e.get("source")) in groups]
    meta: Dict[str, Any] = {"complete": True, "truncated": False, "limit": limit, "max_depth": depth_limit,
                            "reason": None, "continuation": None, "depth_truncated": False}
    out: List[Dict[str, Any]] = []
    if from_id:
        fid = str(from_id)
        if fid not in groups:
            meta["reason"] = "起点 %s 不在当前逻辑分组视图中" % fid
            return [], meta
        # Forward traversal from the explicit start, independent of any
        # (possibly numerous) ancestors above it.
        out_adj: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for e in edges_eff:
            out_adj[_as_text(e.get("source"))].append(e)
        for src in out_adj:
            out_adj[src].sort(key=lambda e: (_as_text(e.get("id")), _as_text(e.get("target"))))
        suffix_edges: List[List[Dict[str, Any]]] = []
        stack: List[Tuple[str, List[Dict[str, Any]], Set[str]]] = [(fid, [], {fid})]
        while stack:
            node, e_seq, seen = stack.pop()
            if len(suffix_edges) >= limit:
                meta.update({"complete": False, "truncated": True,
                             "reason": "达到 max_paths=%d 上限，尚有未展开路径" % limit,
                             "continuation": "使用 from_id 限定更近的起点，或增大 max_paths 后继续查询。"})
                break
            outgoing = out_adj.get(node, [])
            # If the node is the requested member, record a zero-edge path only
            # when from_id==member is not meaningful; paths require ownership.
            for e in reversed(outgoing):
                tgt = _as_text(e.get("target"))
                if tgt in seen:
                    continue
                nseq = e_seq + [e]
                if tgt == str(member_id):
                    suffix_edges.append(nseq)
                    continue
                if tgt not in groups:
                    continue
                if len(nseq) >= depth_limit:
                    meta["depth_truncated"] = True
                    meta["complete"] = False
                    meta["truncated"] = True
                    meta["reason"] = "达到 max_depth=%d 上限；深层路径未完全展开" % depth_limit
                    meta["continuation"] = "使用 from_id 限定更近的起点，或增大 max_depth 后继续查询。"
                    continue
                stack.append((tgt, nseq, seen | {tgt}))
        # Deduplicate shared suffixes for the same requested start by ordered edges.
        seen_keys: Set[str] = set()
        for e_seq in suffix_edges:
            key = _path_key(next((_as_text((e.get("qualifiers") or {}).get("view_id") or (e.get("scope") or {}).get("view_id"))
                                  for e in e_seq), None),
                            [_as_text(e.get("id")) for e in e_seq])
            if key in seen_keys:
                continue
            seen_keys.add(key)
            pv = _path_public(snapshot, e_seq, groups=groups, member_id=member_id, from_id=fid)
            # Attach all full root→…→from_id contexts (kept separately from the
            # deduplicated suffix so the same suffix is not counted twice).
            fulls = _upstream_full_paths(snapshot, fid, groups=groups, edges_eff=edges_eff,
                                         max_depth=depth_limit, max_paths=limit)
            pv["upstream_paths"] = [{"path_key": f["path_key"], "view_id": f.get("view_id"),
                                     "node_ids": f.get("node_ids"), "edge_ids": f.get("edge_ids"),
                                     "path_label": f.get("path_label")} for f in fulls]
            pv["upstream_path_count"] = len(fulls)
            out.append(pv)
        out.sort(key=lambda p: (_as_text(p.get("view_id")), tuple(p.get("edge_ids") or []), tuple(p.get("node_ids") or [])))
        return out, meta

    # No explicit start: enumerate complete root→member paths separately per view.
    by_view_target: Dict[str, Dict[str, List[Dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    for e in edges_eff:
        q = e.get("qualifiers") if isinstance(e.get("qualifiers"), dict) else {}
        sc = e.get("scope") if isinstance(e.get("scope"), dict) else {}
        ev = _as_text(q.get("view_id") or sc.get("view_id"))
        by_view_target[ev][_as_text(e.get("target"))].append(e)
    for v in by_view_target:
        for tgt in by_view_target[v]:
            by_view_target[v][tgt].sort(key=lambda e: (_as_text(e.get("id")), _as_text(e.get("source"))))

    raw: List[List[Dict[str, Any]]] = []
    for v in sorted(by_view_target):
        pred = by_view_target[v]

        def walk(node: str, edges_rev: List[Dict[str, Any]], seen: Set[str]) -> None:
            nonlocal raw
            if len(raw) >= limit:
                return
            cands = [e for e in pred.get(node, []) if _as_text(e.get("source")) not in seen]
            if not cands:
                if edges_rev:
                    raw.append(list(reversed(edges_rev)))
                return
            for e in cands:
                if len(raw) >= limit:
                    return
                src = _as_text(e.get("source"))
                if len(edges_rev) + 1 >= depth_limit and pred.get(src):
                    meta["depth_truncated"] = True
                    meta["complete"] = False
                    meta["truncated"] = True
                    meta["reason"] = "达到 max_depth=%d 上限；深层路径未完全展开" % depth_limit
                    meta["continuation"] = "使用 from_id 限定更近的起点，或增大 max_depth 后继续查询。"
                walk(src, edges_rev + [e], seen | {src})

        walk(str(member_id), [], {str(member_id)})
    if len(raw) >= limit:
        # Did we hit the cap or exactly fill it? Be conservative unless no more
        # predecessor candidates remain (cheap check below).
        probed = False
        for v in sorted(by_view_target):
            pred = by_view_target[v]
            # if any path found could branch further, mark possibly truncated
            for e in pred.get(str(member_id), []):
                if _as_text(e.get("source")) not in {_as_text(x.get("source")) for x in []}:
                    probed = True
        # Simple sufficient condition for the common many-uppers shape:
        direct_candidates = [e for v in by_view_target for e in by_view_target[v].get(str(member_id), [])]
        raw_ids = {_as_text(p[-1].get("id")) if p else "" for p in raw}
        if any(_as_text(e.get("id")) not in raw_ids for e in direct_candidates):
            probed = True
        if probed or len(raw) >= limit:
            meta.update({"complete": False, "truncated": True,
                         "reason": "达到 max_paths=%d 上限，尚有未返回路径" % limit,
                         "continuation": "使用 from_id 限定起点（先限制再返回），或增大 max_paths 后继续查询。"})
    for seq in raw:
        out.append(_path_public(snapshot, seq, groups=groups, member_id=member_id, from_id=None))
    out.sort(key=lambda p: (_as_text(p.get("view_id")), tuple(p.get("node_ids") or []), tuple(p.get("edge_ids") or [])))
    return out, meta


def paths_to(snapshot: Any, member_id: str, *, view_id: Optional[str] = None,
             from_id: Optional[str] = None, excluded_edge_ids: Optional[Iterable[str]] = None,
             max_paths: Optional[int] = None, max_depth: Optional[int] = None) -> List[Dict[str, Any]]:
    """Effective logical paths; use :func:`paths_bundle` for truncation metadata."""
    return _paths_bundle(snapshot, member_id, view_id=view_id, from_id=from_id,
                         excluded_edge_ids=excluded_edge_ids, max_paths=max_paths,
                         max_depth=max_depth)[0]


def paths_bundle(snapshot: Any, member_id: str, **kwargs: Any) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Public wrapper returning ``(paths, completeness_metadata)``."""
    return _paths_bundle(snapshot, member_id, **kwargs)


def _notes_for(snapshot: Any, member_id: str, view_id: Optional[str] = None) -> List[Dict[str, Any]]:
    out = []
    for e in _entities(snapshot, "context_note"):
        if _as_text(e.get("member_id")) != str(member_id):
            continue
        if view_id and _as_text(e.get("view_id")) != view_id:
            continue
        out.append(e)
    out.sort(key=lambda e: (_as_text(e.get("upper_id") or ""), _as_text(e.get("id"))))
    return out


def context_view(snapshot: Any, member_id: str, *, view_id: Optional[str] = None,
                 excluded_edge_ids: Optional[Iterable[str]] = None,
                 from_id: Optional[str] = None, max_paths: Optional[int] = None,
                 max_depth: Optional[int] = None) -> Dict[str, Any]:
    """Path-aware contexts for a shared member, strictly scoped by view/path.

    * Without ``view_id`` all views are returned grouped by path; each path
      carries its own ``view_id`` and only receives notes of that view.
    * A shared note applies only to paths of its own view; an upper-scoped note
      applies only to paths of the same view that pass through that upper.
    * Evidence distinguishes path count, same-view sharing and cross-view
      sharing; counts are not mixed into a global responsibility summary.
    * Path completeness metadata is returned explicitly (limit/depth).
    """
    info = ownership_info(snapshot)
    if info.get("status") != "recorded":
        return {"status": "not_recorded", "schema": SCHEMA, "member": None,
                "direct_uppers": [], "paths": [], "notes": [], "shared_notes": [],
                "summary": {}, "evidence": [], "note": info.get("note")}
    ents = {e["id"]: e for e in (snapshot.get("entities") or []) if isinstance(e, dict) and e.get("id")}
    member = ents.get(str(member_id))
    direct = direct_uppers(snapshot, member_id, view_id=view_id, excluded_edge_ids=excluded_edge_ids)
    paths, meta = _paths_bundle(snapshot, member_id, view_id=view_id, from_id=from_id,
                                excluded_edge_ids=excluded_edge_ids, max_paths=max_paths,
                                max_depth=max_depth)
    notes = _notes_for(snapshot, member_id, view_id=view_id)
    valid_pairs: Set[Tuple[str, str]] = set()
    valid_views: Set[str] = set()
    for path in paths:
        pv = _as_text(path.get("view_id"))
        valid_views.add(pv)
        for nid in path["node_ids"][:-1]:
            valid_pairs.add((pv, nid))

    def note_public(note: Dict[str, Any]) -> Dict[str, Any]:
        return {"id": note.get("id"), "note": note.get("note"), "upper_id": note.get("upper_id"),
                "view_id": note.get("view_id"), "member_id": note.get("member_id"),
                "context_scope": note.get("context_scope") or ("shared" if not note.get("upper_id") else "upper"),
                "evidence": [dict(x) for x in (note.get("evidence") or [])],
                "supports": list(note.get("supports") or [])}

    active_notes = []
    for note in notes:
        nv = _as_text(note.get("view_id"))
        if view_id and nv != view_id:
            continue
        uid = _as_text(note.get("upper_id")).strip() or None
        if uid is None:
            # Shared within a view only: needs at least one effective path in
            # that same view. Never leak into another view.
            if nv not in valid_views:
                continue
        elif (nv, uid) not in valid_pairs:
            continue
        active_notes.append(note_public(note))

    path_views = []
    evidence_index: Dict[str, Dict[str, Any]] = {}

    def add_evidence(ev: Dict[str, str], path_key: str, path_view: str, source: str) -> None:
        eid = ev["id"]
        item = evidence_index.get(eid)
        if item is None:
            item = {"id": eid, "label": ev.get("label") or eid, "paths": [], "sources": [],
                    "views": [], "_path_views": {}}
            evidence_index[eid] = item
        if path_key not in item["paths"]:
            item["paths"].append(path_key)
        if path_view not in item["views"]:
            item["views"].append(path_view)
        if source not in item["sources"]:
            item["sources"].append(source)
        item["_path_views"][path_key] = path_view

    for path in paths:
        pkey = path.get("path_key") or _path_key(path.get("view_id"), path.get("edge_ids") or [])
        pv_id = _as_text(path.get("view_id"))
        node_ids = path["node_ids"]
        path_notes = []
        for note in active_notes:
            if _as_text(note.get("view_id")) != pv_id:
                continue
            uid = note.get("upper_id")
            if uid is None or uid in node_ids[:-1]:
                path_notes.append(note)
        edge_ev = path.get("evidence") or []
        for ev in edge_ev:
            add_evidence(ev, pkey, pv_id, "membership")
        note_ev: List[Dict[str, str]] = []
        seen_ne: Set[str] = set()
        for n in path_notes:
            for ev in n.get("evidence") or []:
                add_evidence(ev, pkey, pv_id, "note:" + _as_text(n.get("id")))
                if ev["id"] not in seen_ne:
                    seen_ne.add(ev["id"])
                    note_ev.append(ev)
        pv = dict(path)
        pv["path_key"] = pkey
        pv["notes"] = [dict(n) for n in path_notes]
        pv["note_evidence"] = note_ev
        all_ev: List[Dict[str, str]] = []
        seen_all: Set[str] = set()
        for ev0 in edge_ev + note_ev:
            if ev0["id"] not in seen_all:
                seen_all.add(ev0["id"])
                all_ev.append(ev0)
        pv["all_evidence"] = all_ev
        path_views.append(pv)

    evidence = []
    for eid in sorted(evidence_index):
        item = evidence_index[eid]
        pvs = list(item.pop("_path_views").values())
        item["views"] = sorted(item["views"])
        item["path_count"] = len(item["paths"])
        item["count"] = item["path_count"]  # retained compatibility: contribution per path
        item["shared"] = item["path_count"] > 1
        # Same-view sharing vs. explicit cross-view sharing are kept separate.
        per_view_counts: Dict[str, int] = defaultdict(int)
        for pv in pvs:
            per_view_counts[pv] += 1
        item["view_shared"] = any(c > 1 for c in per_view_counts.values())
        item["cross_view_shared"] = len(item["views"]) > 1
        item["paths"].sort()
        evidence.append(item)

    # Shared notes are within a view; keep view_id on each so a multi-view
    # default query cannot turn them into a global responsibility.
    shared_notes = [n for n in active_notes if n.get("upper_id") is None]
    shared_evidence = [e for e in evidence if e.get("shared")]
    same_view_shared_evidence = [e for e in evidence if e.get("view_shared")]
    cross_view_evidence = [e for e in evidence if e.get("cross_view_shared")]

    direct_views = sorted({_as_text(u.get("view_id")) for u in direct if u.get("view_id")})
    summary = {
        "direct_upper_count": len(direct),
        "direct_upper_views": direct_views,
        "path_count": len(path_views),
        "returned_path_count": len(path_views),
        "complete": bool(meta.get("complete", True)),
        "truncated": bool(meta.get("truncated", False)),
        "limit": meta.get("limit"),
        "max_depth": meta.get("max_depth"),
        "depth_truncated": bool(meta.get("depth_truncated", False)),
        "truncation_reason": meta.get("reason"),
        "continuation": meta.get("continuation"),
        "shared_note_count": len(shared_notes),
        "shared_evidence_count": len(shared_evidence),
        "view_shared_evidence_count": len(same_view_shared_evidence),
        "cross_view_shared_evidence_count": len(cross_view_evidence),
        "root_evidence_count": len(evidence),
        "shared_notes": [dict(n) for n in shared_notes],
        "shared_evidence": [dict(e) for e in shared_evidence],
        "view_shared_evidence": [dict(e) for e in same_view_shared_evidence],
        "cross_view_shared_evidence": [dict(e) for e in cross_view_evidence],
        "views": sorted(valid_views),
        "note": "摘要区分视图内共享说明、同视图多路径共同证据与显式跨视图共享证据；上级专属说明只在同视图且包含该上级的路径出现。",
    }
    for pv in path_views:
        upp = pv["nodes"][-2] if len(pv["nodes"]) >= 2 else {}
        pv["direct_upper"] = dict(upp) if isinstance(upp, dict) else None
    return {"status": "recorded", "schema": SCHEMA, "member": _short_ent(member),
            "member_id": str(member_id), "view_id": view_id,
            "direct_uppers": direct, "paths": path_views,
            "notes": [dict(n) for n in active_notes], "shared_notes": [dict(n) for n in shared_notes],
            "summary": summary, "evidence": evidence,
            "conflicts": list(info.get("conflicts") or []),
            "note_conflicts": list(info.get("note_conflicts") or []),
            "note": "节点身份唯一；直接上层与路径按关系记录。缺省视图按路径携带 view_id 分组，不把某一视图的说明或证据提升为全局职责。"}


def resolve_node(snapshot: Any, text: str, *, view_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Resolve a name/id to entities for ownership queries (group/function preferred)."""
    t = _as_text(text).strip()
    if not t:
        return []
    ents = [e for e in (snapshot.get("entities") or []) if isinstance(e, dict)]
    exact = [e for e in ents if _as_text(e.get("id")) == t]
    if exact:
        return exact
    named = [e for e in ents if _as_text(e.get("name")) == t
             and e.get("kind") in ("group", "function", "module", "type")]
    if not named:
        named = [e for e in ents if _as_text(e.get("name")).casefold() == t.casefold()
                 and e.get("kind") in ("group", "function", "module", "type")]
    if view_id:
        groups = [e for e in named if e.get("kind") == "group" and _as_text(e.get("view_id")) != view_id]
        named = [e for e in named if e not in groups]
    return sorted(named, key=lambda e: (0 if e.get("kind") == "group" else 1, _as_text(e.get("id"))))
