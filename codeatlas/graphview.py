"""Read-only local neighbourhood graph derived from a snapshot for the Explorer."""
from __future__ import annotations

from collections import defaultdict, deque
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

DEFAULT_RELATION_TYPES = {"CALLS", "MAY_CALL", "TRANSFERS_TO", "READS", "WRITES", "MAPS_TO"}
ALL_RELATION_TYPES = {"CALLS", "MAY_CALL", "TRANSFERS_TO", "READS", "WRITES", "MAPS_TO",
                      "CONTAINS", "DECLARES", "EQUIV_FOR", "SIMILAR_TO", "REFERS_TO", "BINDS", "RETURNS_TO"}
CERTAINTY_RANK = {"proved": 0, "conditional": 1, "possible": 2, "candidate": 3, "unknown": 4}


def _op_kind_label(kind: str) -> str:
    return {"call": "调用点", "write": "写入点", "read": "读取点", "branch": "条件分支",
            "unknown": "未解点", "transfer": "转移", "select": "选择", "compute": "指令",
            "return": "返回", "event": "事件"}.get(kind, kind)


def build_graph(snapshot: Dict[str, Any], *, focus: Optional[str] = None, depth: int = 2,
                entry: Optional[str] = None, relation_types: Optional[Sequence[str]] = None,
                limit: int = 160) -> Dict[str, Any]:
    entities = {e["id"]: e for e in snapshot.get("entities", [])}
    ops = {o["id"]: o for o in snapshot.get("operations", [])}
    labels = (snapshot.get("effective_labels") or {})
    entity_labels = labels.get("entities") or {}
    op_labels = labels.get("operations") or {}
    depth = max(0, min(int(depth or 0), 6))
    allowed = set(DEFAULT_RELATION_TYPES)
    if relation_types:
        req = {str(t).strip().upper() for t in relation_types if str(t).strip()}
        if "ALL" in req or "*" in req:
            allowed = set(ALL_RELATION_TYPES)
        else:
            allowed = req & ALL_RELATION_TYPES
    # Pick a meaningful default focus for direct API calls.
    if not focus or (focus not in entities and focus not in ops):
        hubs = (snapshot.get("structure") or {}).get("hubs", {}).get("functions") or []
        if hubs:
            focus = hubs[0]["entity_id"]
        else:
            fns = [e["id"] for e in snapshot.get("entities", []) if e.get("kind") == "function"]
            focus = fns[0] if fns else None
    if not focus or (focus not in entities and focus not in ops):
        return {"focus": focus, "depth": depth, "nodes": [], "edges": [], "groups": [],
                "truncated": False, "note": "当前快照没有可展示的实体"}

    def rel_allowed(rel: Dict[str, Any]) -> bool:
        if rel.get("type") not in allowed:
            return False
        scope = rel.get("scope") or {}
        if entry and scope.get("entry") not in (None, "", entry):
            return False
        return True

    adj: Dict[str, Set[str]] = defaultdict(set)
    zero_adj: Dict[str, Set[str]] = defaultdict(set)
    edge_by_pair: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    for rel in snapshot.get("relations", []):
        if not rel_allowed(rel):
            continue
        s, t = rel.get("source"), rel.get("target")
        if not s or not t:
            continue
        if s not in entities and s not in ops:
            continue
        if t not in entities and t not in ops:
            continue
        adj[s].add(t)
        adj[t].add(s)
        edge_by_pair[(s, t)].append(rel)
    # Implicit ownership joins functions to their operations so a function
    # focus reaches call/read/write points; this is structural, not an evidence edge.
    owned: Dict[str, List[str]] = defaultdict(list)
    for op in snapshot.get("operations", []):
        owner = op.get("entity_id")
        if owner and owner in entities and op["id"] in ops:
            owned[owner].append(op["id"])
            # Ownership is structural and costs zero analysis hops: a depth-2
            # query from same_result reaches apply's operations and then the
            # conditional targets (same_result -> op -> apply -> op -> target).
            zero_adj[owner].add(op["id"])
            zero_adj[op["id"]].add(owner)

    focus_kind = "operation" if focus in ops else entities[focus].get("kind", "entity")
    visited: Set[str] = {focus}
    distance: Dict[str, int] = {focus: 0}
    q: deque = deque([focus])
    truncated = False
    while q:
        cur = q.popleft()
        dcur = distance[cur]
        # Zero-cost structural neighbours first.
        for nb in sorted(zero_adj.get(cur, ()), key=lambda n: (n not in entities, n)):
            if nb in visited:
                continue
            if len(visited) >= limit:
                truncated = True
                continue
            visited.add(nb)
            distance[nb] = dcur
            q.appendleft(nb)
        if dcur >= depth:
            continue
        for nb in sorted(adj.get(cur, ()), key=lambda n: (n not in entities, n)):
            if nb in visited:
                continue
            if len(visited) >= limit:
                truncated = True
                continue
            visited.add(nb)
            distance[nb] = dcur + 1
            q.append(nb)

    nodes: List[Dict[str, Any]] = []
    for nid in sorted(visited, key=lambda n: (n == focus, distance.get(n, 99), n)):
        if nid in ops:
            op = ops[nid]
            kind = op.get("kind", "operation")
            strength = op.get("strength") or ("unknown" if kind == "unknown" else "proved")
            badges = [_op_kind_label(kind)]
            if kind == "call":
                if op.get("target_closure") == "open":
                    badges.append("目标未闭合")
                elif op.get("target_closure") == "conditional":
                    badges.append("条件目标")
            if op.get("condition"):
                badges.append("条件")
            if op.get("address_hex"):
                badges.append(op["address_hex"])
            nodes.append({
                "id": nid, "kind": "operation", "operation_kind": kind,
                "label": op.get("label") or nid, "original_name": op.get("label") or nid,
                "language": op.get("language"), "status": "unknown" if strength == "unknown" else ("conditional" if strength == "conditional" else "modeled"),
                "strength": strength, "badges": badges[:4], "is_focus": nid == focus,
                "path": op.get("path"), "line": op.get("line"),
                "address": op.get("address"), "address_hex": op.get("address_hex"),
                "build_id": op.get("build_id"), "entity_id": op.get("entity_id"),
                "field_label": (op_labels.get(nid) or {}).get("field_label"),
                "call_targets": [t.get("name") for t in (op.get("targets") or []) if t.get("name")],
            })
            continue
        ent = entities[nid]
        kind = ent.get("kind", "entity")
        lab = entity_labels.get(nid) or {}
        has_candidate = bool(lab.get("display_name")) and not lab.get("has_conflict")
        display_name = lab.get("display_name") if has_candidate else None
        badges: List[str] = []
        if kind == "function":
            badges.append("函数")
            if ent.get("build_id"):
                badges.append(f"{str(ent.get('architecture') or '').upper()} {ent.get('optimization') or ''}".strip())
            if ent.get("status") == "unknown":
                badges.append("未解")
            elif ent.get("status") == "partial":
                badges.append("外部依赖")
        elif kind == "field":
            badges.append("字段")
            if has_candidate:
                badges.append("候选 " + str(display_name))
            elif lab.get("has_conflict"):
                badges.append("命名冲突")
        elif kind == "unknown_target":
            badges.append("未解目标")
        node = {
            "id": nid, "kind": kind, "label": display_name if display_name else ent.get("name", nid),
            "original_name": ent.get("name", nid), "candidate_name": display_name,
            "label_kind": "candidate" if display_name else "original",
            "display_name_zh": lab.get("display_name_zh") if has_candidate else None,
            "language": ent.get("language"), "status": ent.get("status", "modeled" if kind == "function" else "active"),
            "strength": "candidate" if has_candidate else ("unknown" if kind == "unknown_target" else ("conditional" if ent.get("status") == "partial" else "proved")),
            "badges": badges[:4], "is_focus": nid == focus,
            "path": ent.get("path"), "line": (ent.get("span") or {}).get("start_line"),
            "address": (ent.get("span") or {}).get("address", ent.get("entry_address")),
            "address_hex": (ent.get("span") or {}).get("address_hex", ent.get("entry_hex")),
            "build_id": ent.get("build_id"), "has_conflict": bool(lab.get("has_conflict")),
            "summary": ent.get("summary"),
        }
        nodes.append(node)

    edges: List[Dict[str, Any]] = []
    seen_edges: Set[str] = set()
    for a, b in edge_by_pair:
        if a not in visited or b not in visited:
            continue
        for rel in edge_by_pair[(a, b)]:
            if rel["id"] in seen_edges:
                continue
            seen_edges.add(rel["id"])
            edges.append({
                "id": rel["id"], "type": rel["type"], "source": rel["source"], "target": rel["target"],
                "label": rel.get("label") or rel["type"], "certainty": rel.get("certainty", "proved"),
                "condition": list(rel.get("condition") or []), "scope": rel.get("scope") or {},
                "qualifiers": rel.get("qualifiers") or {}, "implicit": False,
            })
    for owner, op_ids in owned.items():
        if owner not in visited:
            continue
        for oid in op_ids:
            if oid not in visited:
                continue
            eid = f"edge:owns:{owner}:{oid}"
            if eid in seen_edges:
                continue
            seen_edges.add(eid)
            edges.append({
                "id": eid, "type": "OWNS", "source": owner, "target": oid,
                "label": "包含操作", "certainty": "proved", "condition": [],
                "scope": {}, "qualifiers": {"structural": True}, "implicit": True,
            })
    edges.sort(key=lambda e: (0 if e["type"] != "OWNS" else 1, e["source"], e["target"], e["id"]))

    # Collapse recursive groups (SCCs) among reachable function nodes for optional display.
    fn_nodes = {n["id"] for n in nodes if n["kind"] == "function"}
    fadj: Dict[str, Set[str]] = defaultdict(set)
    for e in edges:
        if e["type"] in ("CALLS", "TRANSFERS_TO", "MAY_CALL"):
            s, t = e["source"], e["target"]
            if s in ops and t in fn_nodes:
                caller = ops[s].get("entity_id")
                if caller in fn_nodes:
                    fadj[caller].add(t)
    groups: List[Dict[str, Any]] = []
    index = 0
    stack: List[str] = []
    onstack: Set[str] = set()
    indices: Dict[str, int] = {}
    low: Dict[str, int] = {}
    sccs: List[List[str]] = []

    def strong(v: str) -> None:
        nonlocal index
        indices[v] = low[v] = index
        index += 1
        stack.append(v)
        onstack.add(v)
        for w in sorted(fadj.get(v, ())):
            if w not in indices:
                strong(w)
                low[v] = min(low[v], low[w])
            elif w in onstack:
                low[v] = min(low[v], indices[w])
        if low[v] == indices[v]:
            comp: List[str] = []
            while True:
                w = stack.pop()
                onstack.discard(w)
                comp.append(w)
                if w == v:
                    break
            sccs.append(comp)

    for v in sorted(fn_nodes):
        if v not in indices:
            strong(v)
    for comp in sccs:
        if len(comp) > 1 or (len(comp) == 1 and comp[0] in fadj.get(comp[0], ())):
            names = sorted(entities[c].get("name", c) for c in comp if c in entities)
            groups.append({"id": "group:rec:" + str(abs(hash(tuple(sorted(comp)))) % 10 ** 8),
                           "kind": "recursion", "label": "递归分量 · " + "、".join(names),
                           "members": sorted(comp), "count": len(comp)})
    note = "显示焦点附近的一跳/多跳关系；隐式 OWNS 边仅连接函数与其内部操作。"
    if entry:
        note += f" 已限定入口 {entry} 的调用上下文，未合并其他入口路径。"
    if truncated:
        note += f" 节点达到上限 {limit}，结果已截断；请缩小深度或改用具体焦点。"
    return {"focus": focus, "focus_kind": focus_kind, "depth": depth, "entry": entry,
            "nodes": nodes, "edges": edges, "groups": groups, "truncated": truncated, "note": note}
