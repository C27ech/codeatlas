import type {
  Claim,
  Entity,
  GraphEdge,
  GraphGroup,
  GraphNode,
  GraphResponse,
  Operation,
  Snapshot,
} from '../types';
import { strengthMeta } from './format';

export interface LocalGraphOptions {
  depth?: number;
  entry?: string | null;
  build?: string | null;
  relations?: string[] | null;
}

export interface LocalGraphResult extends GraphResponse {
  nodes: GraphNode[];
  edges: GraphEdge[];
  groups: GraphGroup[];
  paths?: GraphPath[];
}

export interface GraphPath {
  nodes: string[];
  edges: GraphEdge[];
  text: string;
}

/** 关系开关：id 是界面开关，types 对应 relation type 与派生的边类型。 */
export const RELATION_TOGGLES: { id: string; label: string; types: string[]; hint: string }[] = [
  { id: 'calls', label: '调用', types: ['CALLS', 'MAY_CALL'], hint: '调用点 → 目标函数 / 未知回调' },
  { id: 'reads', label: '读写', types: ['READS', 'WRITES'], hint: '操作点 → 字段' },
  { id: 'transfers', label: '转移', types: ['TRANSFERS_TO'], hint: '汇编条件选择 / 尾转移' },
  { id: 'maps', label: '映射', types: ['MAPS_TO'], hint: '汇编函数 ↔ 源码函数（附映射依据）' },
  { id: 'similar', label: '相似', types: ['SIMILAR_TO'], hint: '相似邻居：只说明结构，不是等价' },
  { id: 'contains', label: '包含', types: ['CONTAINS', 'DECLARES'], hint: '目录 / 文件 → 成员' },
];

export const DEFAULT_RELATIONS = ['calls', 'reads', 'transfers'];

export function relationTypesFor(toggleIds: string[] | null | undefined): Set<string> {
  const set = new Set<string>();
  const ids = toggleIds && toggleIds.length ? toggleIds : DEFAULT_RELATIONS;
  for (const t of RELATION_TOGGLES) if (ids.includes(t.id)) t.types.forEach((ty) => set.add(ty));
  return set;
}

const CERTAINTY_RANK: Record<string, number> = {
  proved: 0,
  observed: 1,
  conditional: 2,
  possible: 3,
  candidate: 4,
  unknown: 5,
};

function weakest(a?: string | null, b?: string | null): string {
  const ra = CERTAINTY_RANK[String(a ?? 'unknown')] ?? 5;
  const rb = CERTAINTY_RANK[String(b ?? 'unknown')] ?? 5;
  return ra >= rb ? String(a ?? 'unknown') : String(b ?? 'unknown');
}

export function nodeIdForEntity(entity: Entity): string {
  return entity.id;
}

export function unknownNodeId(label: string, scopeKey?: string | null): string {
  const safe = label.replace(/[^a-zA-Z0-9_一-龥.-]/g, '_');
  return `unknown:${scopeKey ? `${scopeKey}:` : ''}${safe}`;
}

function rawOpNodeId(op: Operation): string {
  return op.id;
}

interface BuildEdge {
  id?: string;
  type: string;
  source: string;
  target: string;
  label: string;
  certainty: string;
  condition: string[];
  scope: Record<string, unknown>;
  via?: string;
  addresses?: string[];
  opIds?: string[];
}

function opAddress(op: Operation): string | null {
  if (op.address_hex) return op.address_hex.startsWith('0x') ? op.address_hex : `0x${op.address_hex}`;
  if (op.address != null) return `+0x${Number(op.address).toString(16).toUpperCase()}`;
  return null;
}

function opWhere(op: Operation): string {
  if (op.line != null) return `L${op.line}`;
  const a = opAddress(op);
  return a ?? '·';
}

function entityFor(snapshot: Snapshot, entityMap: Map<string, Entity>, id: string | null | undefined): Entity | undefined {
  return id ? entityMap.get(id) : undefined;
}

function resolveTarget(
  snapshot: Snapshot,
  byId: Map<string, Entity>,
  byName: Map<string, Entity[]>,
  target: { entity_id?: string | null; name?: string },
  owner?: Entity,
): { id: string; entity?: Entity; unknownLabel?: string } {
  if (target.entity_id && byId.has(target.entity_id)) {
    return { id: target.entity_id, entity: byId.get(target.entity_id) };
  }
  if (target.entity_id && !byId.has(target.entity_id)) {
    const ent = byName.get(target.name ?? '')?.find((e) => e.id === target.entity_id) ?? byId.get(target.entity_id);
    if (ent) return { id: ent.id, entity: ent };
  }
  if (target.name) {
    // 优先同构建 / 同语言 / 同文件，避免把不同构建的同名函数悄悄合并
    const candidates = byName.get(target.name) ?? [];
    const sameBuild = candidates.find((e) => (e.build_id ?? null) === (owner?.build_id ?? null));
    const sameLang = candidates.find((e) => (e.language ?? null) === (owner?.language ?? null));
    const chosen = sameBuild ?? sameLang ?? candidates[0];
    if (chosen) return { id: chosen.id, entity: chosen };
    return { id: unknownNodeId(target.name, owner?.build_id ?? owner?.language), unknownLabel: target.name };
  }
  if (target.entity_id) {
    return { id: target.entity_id, unknownLabel: target.name ?? '未解析目标' };
  }
  return { id: unknownNodeId('未解析目标', owner?.build_id), unknownLabel: '未解析目标' };
}

function isTransferKind(kind?: string): boolean {
  if (!kind) return false;
  return ['select', 'transfer', 'branch', 'jump', 'tail_transfer', 'tail_call'].includes(kind);
}

function isCallKind(kind?: string): boolean {
  if (!kind) return false;
  return ['call', 'indirect_call', 'tail_call'].includes(kind);
}

/**
 * 客户端局部关系构图（/api/graph 失败时的回退，同时被开发 mock 复用）。
 * 从 snapshot.operations + snapshot.relations 推导以 focus 为中心、限定深度的局部图。
 */
export function buildLocalGraph(
  snapshot: Snapshot,
  focus: string,
  options: LocalGraphOptions = {},
): LocalGraphResult {
  const depth = Math.max(1, Math.min(3, options.depth ?? 2));
  const entry = options.entry || null;
  const build = options.build || null;
  const types = relationTypesFor(options.relations);
  const entities = snapshot.entities ?? [];
  const byId = new Map<string, Entity>(entities.map((e) => [e.id, e]));
  const byName = new Map<string, Entity[]>();
  for (const e of entities) {
    if (e.kind === 'function' || e.kind === 'field' || e.kind === 'type') {
      const list = byName.get(e.name) ?? [];
      list.push(e);
      byName.set(e.name, list);
    }
  }
  const ops = snapshot.operations ?? [];
  const rawEdges: BuildEdge[] = [];
  const unknownEntities = new Map<string, { id: string; label: string; kind: string }>();

  const addUnknown = (id: string, label: string) => {
    if (!unknownEntities.has(id)) unknownEntities.set(id, { id, label, kind: 'unknown' });
    return id;
  };

  const entryMatches = (op: Operation, owner?: Entity): boolean => {
    if (!entry) return true;
    const scope = op.binding_scope as Record<string, unknown> | null | undefined;
    const entries = scope?.entries;
    if (Array.isArray(entries) && entries.length) return entries.map(String).includes(entry);
    const bound = scope?.entry;
    if (typeof bound === 'string' && bound) return bound === entry;
    return owner?.name === entry;
  };

  const buildMatches = (op: Operation, owner?: Entity): boolean => {
    if (!build) return true;
    const b = op.build_id ?? owner?.build_id ?? null;
    return !b || b === build;
  };

  for (const op of ops) {
    const owner = entityFor(snapshot, byId, op.entity_id);
    if (op.entity_id && !owner) continue;
    if (!owner) continue;
    if (!entryMatches(op, owner)) continue;
    if (!buildMatches(op, owner)) continue;
    const scope: Record<string, unknown> = {
      entry: (op.binding_scope as Record<string, unknown> | null | undefined)?.entry ?? null,
      build_id: op.build_id ?? owner.build_id ?? null,
    };
    const cond = Array.isArray(op.condition) ? op.condition : [];
    const certainty = op.strength ?? 'unknown';
    const where = opWhere(op);

    if (isCallKind(op.kind)) {
      const allTargets = Array.isArray(op.targets) ? op.targets : [];
      const targets = entry ? allTargets.filter((t) => !Array.isArray((t as { entries?: unknown }).entries) || ((t as { entries?: unknown[] }).entries ?? []).map(String).includes(entry)) : allTargets;
      if (targets.length) {
        for (const t of targets) {
          const resolved = resolveTarget(snapshot, byId, byName, t, owner);
          if (resolved.unknownLabel) addUnknown(resolved.id, resolved.unknownLabel);
          const tcond = Array.isArray(t.condition) && t.condition.length ? t.condition : cond;
          rawEdges.push({
            type: 'CALLS',
            source: owner.id,
            target: resolved.id,
            label: `${where} · ${op.label ?? `调用 ${t.name ?? '目标'}`}`,
            certainty: t.certainty ?? certainty,
            condition: tcond,
            scope: { ...scope, line: op.line ?? null, address_hex: op.address_hex ?? null },
            via: op.id,
            opIds: [op.id],
            addresses: op.address_hex ? [op.address_hex] : [],
          });
        }
      } else {
        const name = op.callee_name ?? '未知回调';
        const targetId = addUnknown(unknownNodeId(name, owner.build_id ?? 'src'), `${name}（未知目标）`);
        rawEdges.push({
          type: 'CALLS',
          source: owner.id,
          target: targetId,
          label: `${where} · 调用 ${name}(…)`,
          certainty: 'unknown',
          condition: cond,
          scope: { ...scope, line: op.line ?? null, address_hex: op.address_hex ?? null, target_closure: op.target_closure ?? 'open' },
          via: op.id,
          opIds: [op.id],
          addresses: op.address_hex ? [op.address_hex] : [],
        });
      }
      continue;
    }

    if (isTransferKind(op.kind)) {
      const allTargets = Array.isArray(op.targets) ? op.targets : [];
      const targets = entry ? allTargets.filter((t) => !Array.isArray((t as { entries?: unknown }).entries) || ((t as { entries?: unknown[] }).entries ?? []).map(String).includes(entry)) : allTargets;
      for (const t of targets) {
        const resolved = resolveTarget(snapshot, byId, byName, t, owner);
        if (resolved.unknownLabel) addUnknown(resolved.id, resolved.unknownLabel);
        const tcond = Array.isArray(t.condition) && t.condition.length ? t.condition : cond;
        rawEdges.push({
          type: 'TRANSFERS_TO',
          source: owner.id,
          target: resolved.id,
          label: `${where} · ${tcond.length ? tcond.join(' ∧ ') : '转移'} → ${t.name ?? '目标'}`,
          certainty: t.certainty ?? certainty,
          condition: tcond,
          scope: { ...scope, line: op.line ?? null, address_hex: op.address_hex ?? null },
          via: op.id,
          opIds: [op.id],
          addresses: op.address_hex ? [op.address_hex] : [],
        });
      }
      continue;
    }

    if (op.kind === 'read' || op.kind === 'write') {
      const targetRaw = op.field_entity ?? op.location?.entity_id ?? null;
      if (!targetRaw) continue;
      let targetId = targetRaw;
      if (!byId.has(targetRaw)) {
        const name = op.location?.key ?? targetRaw.split(':').pop() ?? '字段';
        targetId = addUnknown(targetRaw.startsWith('unknown:') ? targetRaw : unknownNodeId(name, 'field'), name);
      }
      rawEdges.push({
        type: op.kind === 'read' ? 'READS' : 'WRITES',
        source: owner.id,
        target: targetId,
        label:
          op.kind === 'read'
            ? `${where} · 读取${op.location?.key ? ` ${op.location.key}` : ''}`
            : `${where} · 写回${op.location?.key ? ` ${op.location.key}` : ''}`,
        certainty,
        condition: cond,
        scope: { ...scope, line: op.line ?? null, address_hex: op.address_hex ?? null },
        via: op.id,
        opIds: [op.id],
        addresses: op.address_hex ? [op.address_hex] : [],
      });
    }
  }

  // 显式关系补充：映射 / 相似 / 包含等不来自 operations 的边。
  const derivedTypes = new Set(['CALLS', 'READS', 'WRITES', 'TRANSFERS_TO']);
  for (const rel of snapshot.relations ?? []) {
    const rtype = String(rel.type ?? '').toUpperCase();
    if (!types.has(rtype)) continue;
    // 来自 operation 的 CALLS/READS/WRITES 已由 operations 推导；避免重复。
    if (derivedTypes.has(rtype) && byId.get(rel.source)?.kind !== 'function' && byId.get(rel.target)?.kind !== 'function') continue;
    if (derivedTypes.has(rtype)) {
      const sourceIsFn = byId.get(rel.source)?.kind === 'function';
      const targetIsFn = byId.get(rel.target)?.kind === 'function' || byId.get(rel.target)?.kind === 'field';
      if (!sourceIsFn) continue;
      if (!targetIsFn && byId.has(rel.source)) continue;
    }
    const relBuild = rel.scope?.build_id ?? null;
    if (build && relBuild && relBuild !== build) continue;
    const relEntry = rel.scope?.entry ?? null;
    if (entry && relEntry && relEntry !== entry) continue;
    // 包含关系只在显式开启时纳入
    if (rtype === 'CONTAINS' || rtype === 'DECLARES') {
      if (!types.has(rtype)) continue;
    }
    let sourceId = rel.source;
    let targetId = rel.target;
    if (!byId.has(sourceId)) {
      if (sourceId.startsWith('op:')) {
        const op = ops.find((o) => o.id === sourceId);
        if (op) {
          sourceId = op.entity_id ?? sourceId;
        } else continue;
      } else {
        addUnknown(sourceId, rel.label ?? sourceId);
      }
    }
    if (!byId.has(targetId)) {
      if (targetId.startsWith('op:')) {
        const op = ops.find((o) => o.id === targetId);
        if (op) targetId = op.entity_id ?? targetId;
        else continue;
      } else {
        const guess = targetId.split(':').pop() ?? targetId;
        addUnknown(targetId, `${guess}（未知目标）`);
      }
    }
    const cond = Array.isArray(rel.condition) ? rel.condition : [];
    rawEdges.push({
      type: rtype,
      source: sourceId,
      target: targetId,
      label: rel.label ?? rtype,
      certainty: rel.certainty ?? 'unknown',
      condition: cond,
      scope: { ...(rel.scope ?? {}) },
      via: rel.id,
      opIds: [],
    });
  }

  // 过滤：未知目标可能来自被过滤掉的边，清理未引用的 unknown。
  const allNodeIds = new Set<string>();
  allNodeIds.add(focus);
  if (byId.has(focus)) allNodeIds.add(focus);
  for (const e of rawEdges) {
    allNodeIds.add(e.source);
    allNodeIds.add(e.target);
  }

  // 聚合：同一 (type, source, target) 的多条操作边合并，避免 apply 的多个入口绑定造成重复线。
  const grouped = new Map<string, BuildEdge & { labels: string[]; conditions: Set<string>; scopes: Record<string, unknown>[]; addresses: string[]; viaSet: Set<string> }>();
  for (const e of rawEdges) {
    const key = `${e.type}|${e.source}|${e.target}`;
    const existing = grouped.get(key);
    if (!existing) {
      grouped.set(key, {
        ...e,
        labels: [e.label],
        conditions: new Set(e.condition),
        scopes: [e.scope],
        addresses: e.addresses ?? [],
        viaSet: new Set(e.via ? [e.via] : []),
      });
    } else {
      existing.labels.push(e.label);
      e.condition.forEach((c) => existing.conditions.add(c));
      existing.scopes.push(e.scope);
      existing.addresses = Array.from(new Set([...(existing.addresses ?? []), ...(e.addresses ?? [])]));
      if (e.via) existing.viaSet.add(e.via);
      existing.certainty = weakest(existing.certainty, e.certainty);
    }
  }

  const mergedEdges: GraphEdge[] = Array.from(grouped.values()).map((g) => {
    const labels = Array.from(new Set(g.labels));
    const conditions = Array.from(g.conditions);
    const label = labels.length > 1 ? `${labels[0]} 等 ${labels.length} 处` : labels[0] ?? g.type;
    return {
      id: `e:${g.type}:${g.source}:${g.target}`,
      type: g.type,
      source: g.source,
      target: g.target,
      label,
      certainty: g.certainty,
      condition: conditions,
      scope: g.scope,
      _labels: labels,
      _opIds: Array.from(g.viaSet),
      _addresses: g.addresses,
    } as GraphEdge;
  });

  // BFS（无向遍历，限制节点数）
  const adj = new Map<string, Set<string>>();
  const addAdj = (a: string, b: string) => {
    if (!adj.has(a)) adj.set(a, new Set());
    adj.get(a)!.add(b);
  };
  for (const e of mergedEdges) {
    addAdj(e.source, e.target);
    addAdj(e.target, e.source);
  }
  const MAX_NODES = 28;
  const seen = new Set<string>([focus]);
  const order: string[] = [focus];
  let frontier: string[] = [focus];
  let truncated = false;
  for (let d = 0; d < depth; d++) {
    const next: string[] = [];
    for (const cur of frontier) {
      const neigh = Array.from(adj.get(cur) ?? []).sort((a, b) => {
        const ak = byId.get(a)?.kind === 'unknown' ? 1 : 0;
        const bk = byId.get(b)?.kind === 'unknown' ? 1 : 0;
        return ak - bk || a.localeCompare(b);
      });
      for (const n of neigh) {
        if (seen.has(n)) continue;
        if (order.length >= MAX_NODES) {
          truncated = true;
          continue;
        }
        seen.add(n);
        order.push(n);
        next.push(n);
      }
    }
    frontier = next;
    if (!frontier.length) break;
  }
  const kept = new Set(order);
  const finalEdges = mergedEdges.filter((e) => kept.has(e.source) && kept.has(e.target));

  const makeNode = (id: string): GraphNode => {
    const ent = byId.get(id);
    if (ent) {
      const badges: string[] = [];
      if (ent.kind === 'unknown_target') badges.push('未知目标');
      if (ent.is_entry_candidate) badges.push('入口');
      if (ent.build_id) badges.push(ent.build_id);
      if (ent.kind === 'field') {
        const eff = snapshot.effective_labels?.entities?.[id];
        const name = eff?.display_name;
        if (name) badges.push(`候选 ${name}`);
        if (ent.owner_type) badges.push(ent.owner_type);
      }
      return {
        id,
        label: ent.name,
        original_name: ent.name,
        kind: ent.kind === 'unknown_target' ? 'unknown' : ent.kind,
        language: ent.language ?? null,
        status: ent.status ?? null,
        strength: ent.kind === 'unknown_target' ? 'unknown' : ent.kind === 'field' ? (snapshot.effective_labels?.entities?.[id]?.display_name ? 'candidate' : null) : ent.status ?? null,
        badges,
        is_focus: id === focus,
        _entity: ent,
      } as GraphNode;
    }
    const un = unknownEntities.get(id);
    return {
      id,
      label: un?.label ?? id.split(':').pop() ?? id,
      original_name: null,
      kind: un?.kind ?? 'unknown',
      language: null,
      status: 'unknown',
      strength: 'unknown',
      badges: ['未闭合 / 未知'],
      is_focus: id === focus,
    };
  };

  const nodes = order.map(makeNode);

  // 组：结构族 + 有向环（SCC）+ 相似对
  const groups: GraphGroup[] = [];
  for (const fam of snapshot.structure?.families ?? []) {
    const memberIds = (fam.members ?? []).map((m) => m.entity_id).filter((id) => kept.has(id));
    if (memberIds.length >= 2) {
      groups.push({
        id: fam.id,
        label: fam.title ?? '结构族',
        kind: 'family',
        members: memberIds,
        entry: fam.members?.find((m) => kept.has(m.entity_id))?.name,
        exit: undefined,
      });
    }
  }
  for (const st of stronglyConnected(nodes.map((n) => n.id), finalEdges)) {
    if (st.length < 2) continue;
    groups.push({
      id: `cycle:${st.slice().sort().join('+')}`,
      label: `环 · ${st.map((id) => byId.get(id)?.name ?? id.split(':').pop()).join(' → ')}`,
      kind: 'cycle',
      members: st,
    });
  }
  if (types.has('SIMILAR_TO')) {
    for (const pair of snapshot.structure?.similar_pairs ?? []) {
      const a = pair.source;
      const b = pair.target;
      if (a && b && kept.has(a) && kept.has(b) && !groups.some((g) => g.members?.includes(a) && g.members?.includes(b))) {
        groups.push({
          id: `sim:${a}:${b}`,
          label: `相似组 · ${Math.round((pair.score ?? 0) * 100)}%`,
          kind: 'similar',
          members: [a, b],
        });
      }
    }
  }

  const result: LocalGraphResult = {
    focus,
    depth,
    nodes,
    edges: finalEdges,
    groups,
    truncated,
    note: truncated
      ? '节点数达到本地上限，已截断；请缩小深度或关闭部分关系。'
      : '由快照中的 operations 与 relations 在本地构图；未闭合目标以独立未知节点表示，不补造目标。',
  };
  result.paths = accessiblePaths(result, 12);
  return result;
}

/** Tarjan 强连通分量（用于环折叠）。 */
function stronglyConnected(ids: string[], edges: GraphEdge[]): string[][] {
  const adj = new Map<string, string[]>();
  for (const id of ids) adj.set(id, []);
  for (const e of edges) {
    if (e.source === e.target) continue;
    if (!adj.has(e.source) || !adj.has(e.target)) continue;
    adj.get(e.source)!.push(e.target);
  }
  let index = 0;
  const indices = new Map<string, number>();
  const low = new Map<string, number>();
  const onStack = new Set<string>();
  const stack: string[] = [];
  const out: string[][] = [];
  const strongconnect = (v: string) => {
    indices.set(v, index);
    low.set(v, index);
    index += 1;
    stack.push(v);
    onStack.add(v);
    for (const w of adj.get(v) ?? []) {
      if (!indices.has(w)) {
        strongconnect(w);
        low.set(v, Math.min(low.get(v)!, low.get(w)!));
      } else if (onStack.has(w)) {
        low.set(v, Math.min(low.get(v)!, indices.get(w)!));
      }
    }
    if (low.get(v) === indices.get(v)) {
      const comp: string[] = [];
      let w: string;
      do {
        w = stack.pop()!;
        onStack.delete(w);
        comp.push(w);
      } while (w !== v);
      out.push(comp);
    }
  };
  for (const id of ids) if (!indices.has(id)) strongconnect(id);
  return out;
}

/** 从 focus 出发的可访问路径（有向、最长 3 跳、不重复节点）。 */
export function accessiblePaths(graph: GraphResponse, limit = 12): GraphPath[] {
  const nodes = new Map((graph.nodes ?? []).map((n) => [n.id, n]));
  const edges = graph.edges ?? [];
  const out = new Map<string, GraphEdge[]>();
  for (const e of edges) {
    const list = out.get(e.source) ?? [];
    list.push(e);
    out.set(e.source, list);
  }
  const focus = graph.focus ?? '';
  const results: GraphPath[] = [];
  const allPaths: GraphPath[] = [];
  const makePath = (visited: string[], pathEdges: GraphEdge[]): GraphPath => {
    const names = visited.map((id) => nodes.get(id)?.label ?? id);
    const conds = Array.from(new Set(pathEdges.flatMap((e) => e.condition ?? [])));
    const certs = Array.from(new Set(pathEdges.map((e) => strengthMeta(e.certainty).label)));
    return {
      nodes: [...visited],
      edges: [...pathEdges],
      text: `${names.join(' → ')}${conds.length ? `　[${conds.join(' ∧ ')}]` : ''}${certs.length ? `　${certs.join(' / ')}` : ''}`,
    };
  };
  const walk = (current: string, visited: string[], pathEdges: GraphEdge[]) => {
    if (pathEdges.length > 0) {
      const path = makePath(visited, pathEdges);
      allPaths.push(path);
      // 优先“有意义”的终点（函数 / 字段 / 未知 / 折叠组），避免只列出停在操作点节点上的前缀路径
      const lastKind = nodes.get(current)?.kind;
      if (lastKind !== 'operation') results.push(path);
    }
    if (pathEdges.length >= 5) return;
    for (const e of out.get(current) ?? []) {
      if (visited.includes(e.target)) continue;
      walk(e.target, [...visited, e.target], [...pathEdges, e]);
    }
  };
  if (focus) walk(focus, [focus], []);
  const chosen = results.length ? results : allPaths;
  return chosen.slice(0, limit);
}

/** 图例：关系类型 → 展示名 / 提示。 */
export const EDGE_TYPE_LABELS: Record<string, string> = {
  CALLS: '调用',
  MAY_CALL: '可能调用',
  TRANSFERS_TO: '转移 / 选择',
  READS: '读取字段',
  WRITES: '写回字段',
  MAPS_TO: '源码 ↔ 制品映射',
  SIMILAR_TO: '结构相似',
  CONTAINS: '包含',
  DECLARES: '声明',
  BINDS: '参数绑定',
  RETURNS_TO: '返回',
  EQUIV_FOR: '等价观察',
  MEMBER_OF: '属于结构族',
  OBSERVED_AT: '运行观察',
  OWNS: '函数 → 内部操作',
  UNKNOWN: '未知关联',
};

export function edgeTypeLabel(type?: string | null): string {
  if (!type) return '关系';
  return EDGE_TYPE_LABELS[String(type).toUpperCase()] ?? type;
}

/** 按折叠组改写图（节点折叠为一个组节点，边重映射）。 */
export function collapseGraph(
  graph: GraphResponse,
  collapsedIds: string[],
): { nodes: GraphNode[]; edges: GraphEdge[]; collapsed: Set<string> } {
  const collapsed = new Set(collapsedIds);
  const groupsToCollapse = (graph.groups ?? []).filter((g) => collapsed.has(g.id) && (g.members?.length ?? 0) >= 2);
  if (!groupsToCollapse.length) return { nodes: graph.nodes ?? [], edges: graph.edges ?? [], collapsed };
  const memberToGroup = new Map<string, string>();
  for (const g of groupsToCollapse) for (const m of g.members ?? []) if (!memberToGroup.has(m)) memberToGroup.set(m, g.id);
  const nodes = (graph.nodes ?? []).filter((n) => !memberToGroup.has(n.id));
  for (const g of groupsToCollapse) {
    nodes.push({
      id: g.id,
      label: g.label ?? '折叠组',
      original_name: null,
      kind: g.kind === 'cycle' ? 'group' : 'group',
      language: null,
      status: null,
      strength: 'candidate',
      badges: [`折叠 ${g.members?.length ?? 0} 个节点`, g.kind === 'cycle' ? '环' : '结构组'],
      is_focus: false,
    });
  }
  const mapId = (id: string) => memberToGroup.get(id) ?? id;
  const merged = new Map<string, GraphEdge>();
  for (const e of graph.edges ?? []) {
    const source = mapId(e.source);
    const target = mapId(e.target);
    if (source === target) continue;
    const key = `${e.type}|${source}|${target}`;
    const existing = merged.get(key);
    if (!existing) {
      merged.set(key, { ...e, id: `ce:${key}`, source, target });
    } else {
      existing.certainty = weakest(existing.certainty, e.certainty);
      existing.condition = Array.from(new Set([...(existing.condition ?? []), ...(e.condition ?? [])]));
    }
  }
  return { nodes, edges: Array.from(merged.values()), collapsed };
}

/** 查找实体所属的 claim（用于证据侧栏）。 */
export function claimsForSubject(snapshot: Snapshot | null | undefined, subjectId?: string | null): Claim[] {
  if (!snapshot || !subjectId) return [];
  return (snapshot.claims ?? []).filter((c) => c.subject === subjectId);
}

/** 找某个 claim 的证据（若 evidence_ids 指向别的 claim，则拼接）。 */
export function evidenceForIds(snapshot: Snapshot | null | undefined, ids?: string[] | null): Claim[] {
  if (!snapshot || !ids?.length) return [];
  const map = new Map((snapshot.claims ?? []).map((c) => [c.id, c]));
  return ids.map((id) => map.get(id)).filter((c): c is Claim => Boolean(c));
}
