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
        mid = _as_text(raw.get("id") or "%s->%s" % (upper, idx + 1))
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
        nid = _as_text(raw.get("id") or "note-%d" % (idx + 1))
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
        out.append({"upper": _short_ent(upp), "upper_id": uid, "edges": [_edge_public(e) for e in edges],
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


def paths_to(snapshot: Any, member_id: str, *, view_id: Optional[str] = None,
             from_id: Optional[str] = None, excluded_edge_ids: Optional[Iterable[str]] = None,
             max_paths: int = 128, max_depth: int = 32) -> List[Dict[str, Any]]:
    """All simple effective logical paths root→…→``member_id``.

    ``from_id`` restricts to paths passing through that node and slices them to
    start at it. A shared member reachable through two uppers yields two path
    records pointing at the same member entity and identity.
    """
    groups = _group_entities(snapshot, view_id)
    pred: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for edge in _effective_edges(snapshot, view_id, excluded_edge_ids):
        src, tgt = _as_text(edge.get("source")), _as_text(edge.get("target"))
        if src in groups:
            pred[tgt].append(edge)
    for tgt in pred:
        pred[tgt].sort(key=lambda e: (_as_text((groups.get(_as_text(e.get("source"))) or {}).get("name")),
                                      _as_text(e.get("source")), _as_text(e.get("id"))))

    raw_paths: List[List[Dict[str, Any]]] = []

    def walk(node: str, edges_rev: List[Dict[str, Any]], seen: Set[str]) -> None:
        if len(raw_paths) >= max_paths or len(edges_rev) > max_depth:
            return
        candidates = [e for e in pred.get(node, []) if _as_text(e.get("source")) not in seen]
        if not candidates:
            if edges_rev:
                raw_paths.append(list(reversed(edges_rev)))
            return
        for edge in candidates:
            src = _as_text(edge.get("source"))
            walk(src, edges_rev + [edge], seen | {src})

    walk(str(member_id), [], {str(member_id)})
    # A group that is itself a root/member with no incoming edge has no path;
    # only paths with at least one ownership edge are returned.
    out: List[Dict[str, Any]] = []
    for edges in raw_paths:
        node_ids: List[str] = [_as_text(edges[0].get("source"))]
        for e in edges:
            tgt = _as_text(e.get("target"))
            if tgt not in node_ids:
                node_ids.append(tgt)
        start_idx = 0
        if from_id:
            fid = str(from_id)
            if fid not in node_ids:
                continue
            start_idx = node_ids.index(fid)
            node_ids = node_ids[start_idx:]
            edges = edges[start_idx:]
        if not edges:
            continue
        nodes = []
        for nid in node_ids:
            ent = groups.get(nid) or next((x for x in (snapshot.get("entities") or [])
                                           if isinstance(x, dict) and x.get("id") == nid), None)
            nodes.append(_short_ent(ent) or {"id": nid, "name": nid, "kind": None})
        edge_ids_p = [_as_text(e.get("id")) for e in edges]
        path_label_p = " → ".join(_as_text((n or {}).get("name") or (n or {}).get("id")) for n in nodes)
        out.append({
            "view_id": view_id or next((g.get("view_id") for g in groups.values() if isinstance(g, dict)), None),
            "member_id": str(member_id), "from_id": str(from_id) if from_id else None,
            "nodes": nodes, "node_ids": node_ids,
            "edges": [_edge_public(e) for e in edges], "edge_ids": edge_ids_p,
            "categories": sorted({_as_text((e.get("qualifiers") or {}).get("category")) for e in edges if e.get("qualifiers")}),
            "supports": _merge_supports(edges), "evidence": _merge_evidence(edges),
            "direct_upper_id": _as_text(edges[-1].get("source")),
            "root_id": node_ids[0], "path_label": path_label_p,
            "path_key": path_label_p + " [" + ",".join(edge_ids_p) + "]",
        })
    out.sort(key=lambda p: (tuple(p["node_ids"]), tuple(p["edge_ids"])))
    return out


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
                 from_id: Optional[str] = None) -> Dict[str, Any]:
    """Path-aware contexts for a shared member.

    * Direct uppers are deduplicated by upper entity.
    * Every path keeps its own edge IDs, supports, notes and evidence.
    * A note scoped to one upper is included only on paths through that upper;
      a shared note (``upper_id is None``) applies to every path and to summary.
    * Root evidence reached by several paths is counted once in ``evidence``
      (``count`` records how many paths used it), while each path keeps its
      own evidence list.
    """
    info = ownership_info(snapshot)
    if info.get("status") != "recorded":
        return {"status": "not_recorded", "schema": SCHEMA, "member": None,
                "direct_uppers": [], "paths": [], "notes": [], "shared_notes": [],
                "summary": {}, "evidence": [], "note": info.get("note")}
    ents = {e["id"]: e for e in (snapshot.get("entities") or []) if isinstance(e, dict) and e.get("id")}
    member = ents.get(str(member_id))
    direct = direct_uppers(snapshot, member_id, view_id=view_id, excluded_edge_ids=excluded_edge_ids)
    paths = paths_to(snapshot, member_id, view_id=view_id, from_id=from_id, excluded_edge_ids=excluded_edge_ids)
    notes = _notes_for(snapshot, member_id, view_id=view_id)
    # A note survives while its scoping upper is still a direct/ancestor upper
    # of at least one effective path; shared notes always survive.
    valid_upper_ids: Set[str] = set()
    for path in paths:
        for nid in path["node_ids"][:-1]:
            valid_upper_ids.add(nid)

    def note_public(note: Dict[str, Any]) -> Dict[str, Any]:
        return {"id": note.get("id"), "note": note.get("note"), "upper_id": note.get("upper_id"),
                "view_id": note.get("view_id"), "member_id": note.get("member_id"),
                "context_scope": note.get("context_scope") or ("shared" if not note.get("upper_id") else "upper"),
                "evidence": [dict(x) for x in (note.get("evidence") or [])],
                "supports": list(note.get("supports") or [])}

    active_notes = []
    for note in notes:
        uid = _as_text(note.get("upper_id")).strip() or None
        if uid is not None and uid not in valid_upper_ids:
            # The scoping upper is not on any effective path (e.g. its
            # membership was revoked): the note is no longer applicable.
            continue
        active_notes.append(note_public(note))
    note_by_id = {n["id"]: n for n in active_notes}

    path_views = []
    evidence_index: Dict[str, Dict[str, Any]] = {}

    def add_evidence(ev: Dict[str, str], path_key: str, source: str) -> None:
        eid = ev["id"]
        item = evidence_index.get(eid)
        if item is None:
            item = {"id": eid, "label": ev.get("label") or eid, "paths": [], "sources": []}
            evidence_index[eid] = item
        if path_key not in item["paths"]:
            item["paths"].append(path_key)
        if source not in item["sources"]:
            item["sources"].append(source)

    for path in paths:
        pkey = path.get("path_key") or (path["path_label"] + " [" + ",".join(path["edge_ids"]) + "]")
        node_ids = path["node_ids"]
        applicable = []
        for note in active_notes:
            uid = note.get("upper_id")
            if uid is None or uid in node_ids[:-1]:
                applicable.append(note)
        # A note scoped to an upper that is not on this path must not appear.
        path_notes = [n for n in applicable if n.get("upper_id") is None or n.get("upper_id") in node_ids[:-1]]
        edge_ev = path.get("evidence") or []
        for ev in edge_ev:
            add_evidence(ev, pkey, "membership")
        note_ev: List[Dict[str, str]] = []
        seen_ne: Set[str] = set()
        for n in path_notes:
            for ev in n.get("evidence") or []:
                add_evidence(ev, pkey, "note:" + _as_text(n.get("id")))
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
        item["count"] = len(item["paths"])  # one contribution per path
        item["shared"] = item["count"] > 1
        item["paths"].sort()
        evidence.append(item)
    shared_notes = [n for n in active_notes if n.get("upper_id") is None]
    shared_evidence = [e for e in evidence if e.get("shared")]
    summary = {
        "direct_upper_count": len(direct),
        "path_count": len(path_views),
        "shared_note_count": len(shared_notes),
        "shared_evidence_count": len(shared_evidence),
        "root_evidence_count": len(evidence),
        "shared_notes": [dict(n) for n in shared_notes],
        "shared_evidence": [dict(e) for e in shared_evidence],
        "note": "全局摘要只列共享说明与多路径共同证据；上级专属说明只在包含该上级的路径上下文中出现。",
    }
    # `from_id` slices paths; direct uppers are still those of the member.
    # Attach path-specific direct upper names for display convenience.
    for pv in path_views:
        upp = pv["nodes"][-2] if len(pv["nodes"]) >= 2 else {}
        pv["direct_upper"] = dict(upp) if isinstance(upp, dict) else None
    return {"status": "recorded", "schema": SCHEMA, "member": _short_ent(member),
            "member_id": str(member_id), "view_id": view_id,
            "direct_uppers": direct, "paths": path_views,
            "notes": [dict(n) for n in active_notes], "shared_notes": [dict(n) for n in shared_notes],
            "summary": summary, "evidence": evidence,
            "conflicts": list(info.get("conflicts") or []),
            "note": "节点身份唯一；直接上层与路径按关系记录。共享节点保留全部路径，不把某条路径的专属说明提升为全局职责。"}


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
