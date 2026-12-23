/**
 * 开发 mock 的轻量检索实现：只用于 VITE_USE_MOCK=1 的预览。
 * 真实检索由后端 search_snapshot 提供；本文件不参与生产构建。
 */
import type {
  Claim,
  Entity,
  Operation,
  SearchEvidence,
  SearchGroup,
  SearchResponse,
  SearchResult,
  Snapshot,
} from '../types';
import { evidenceLocationText, strengthMeta } from '../lib/format';

export interface MockSearchParams {
  limit?: number;
  kind?: string;
  entry?: string;
  build?: string;
  strength?: string;
  language?: string;
  architecture?: string;
  optimization?: string;
}

interface Ctx {
  snapshot: Snapshot;
  byId: Map<string, Entity>;
  byName: Map<string, Entity[]>;
  claimById: Map<string, Claim>;
  opById: Map<string, Operation>;
  claimsBySubject: Map<string, Claim[]>;
  eff: NonNullable<Snapshot['effective_labels']>;
}

function makeCtx(snapshot: Snapshot): Ctx {
  const entities = snapshot.entities ?? [];
  const byId = new Map(entities.map((e) => [e.id, e]));
  const byName = new Map<string, Entity[]>();
  for (const e of entities) {
    const list = byName.get(e.name) ?? [];
    list.push(e);
    byName.set(e.name, list);
  }
  const claimById = new Map((snapshot.claims ?? []).map((c) => [c.id, c]));
  const opById = new Map((snapshot.operations ?? []).map((o) => [o.id, o]));
  const claimsBySubject = new Map<string, Claim[]>();
  for (const c of snapshot.claims ?? []) {
    if (!c.subject) continue;
    const list = claimsBySubject.get(c.subject) ?? [];
    list.push(c);
    claimsBySubject.set(c.subject, list);
  }
  return { snapshot, byId, byName, claimById, opById, claimsBySubject, eff: snapshot.effective_labels ?? { entities: {}, operations: {} } };
}

function strengthLabel(s?: string | null): string {
  return strengthMeta(s).label;
}

function locFromRef(ref?: string | null): { path?: string; line?: number } | null {
  if (!ref) return null;
  const m = /^(.+?):(\d+)(?:-\d+)?$/.exec(ref);
  if (m) return { path: m[1], line: Number(m[2]) };
  return null;
}

function locLabel(loc?: { path?: string; line?: number | null; label?: string } | null): string {
  if (!loc) return '—';
  if (loc.label) return loc.label;
  if (loc.path && loc.line != null) return `${loc.path}:${loc.line}`;
  return loc.path ?? '—';
}

function claimEvidence(ctx: Ctx, c: Claim): SearchEvidence[] {
  return (c.evidence ?? []).slice(0, 4).map((e) => ({
    kind: e.kind,
    ref: e.ref,
    label: e.label,
    location: e.location ?? locFromRef(e.ref) ?? (e.span?.start_line != null && typeof e.ref === 'string' ? locFromRef(e.ref) : null),
  }));
}

function subjectInfo(ctx: Ctx, subjectId?: string | null): { entity?: Entity; display?: string | null; original?: string | null } {
  if (!subjectId) return {};
  const entity = ctx.byId.get(subjectId);
  if (!entity) return {};
  const eff = ctx.eff.entities?.[entity.id];
  let display: string | null = null;
  if (eff?.has_conflict) display = '冲突（暂不传播）';
  else if (eff?.display_name) display = `候选 ${eff.display_name}`;
  const original = entity.kind === 'field' ? (entity.owner_type ? `${entity.owner_type}.${entity.name}` : entity.name) : entity.name;
  return { entity, display, original };
}

function fromClaim(ctx: Ctx, c: Claim, reason: string, matchedBy: string[], extra: Partial<SearchResult> = {}): SearchResult {
  const info = subjectInfo(ctx, c.subject);
  const firstEv = (c.evidence ?? []).find((e) => e.span?.start_line != null && e.ref);
  const refLoc = locFromRef(c.evidence?.[0]?.ref);
  const spanLine = firstEv?.span?.start_line ?? null;
  const path = info.entity?.path ?? refLoc?.path ?? null;
  const line = spanLine ?? refLoc?.line ?? null;
  const buildId = (c.scope as Record<string, unknown> | undefined)?.build_id as string | undefined;
  return {
    id: `res:claim:${c.id}`,
    kind: 'claim',
    entity_id: c.subject ?? null,
    claim_id: c.id,
    title: info.entity?.name ?? c.subject ?? '结论',
    original_name: info.original ?? null,
    display_name: info.display ?? null,
    location: { path: path ?? undefined, line, label: path && line != null ? `${path}:${line}` : path ?? undefined },
    behavior: c.summary ?? c.predicate_label ?? '结论',
    strength: c.strength ?? 'unknown',
    strength_label: strengthLabel(c.strength),
    evidence: claimEvidence(ctx, c),
    gaps: c.unknowns ?? [],
    tags: [c.predicate ?? 'claim', 'claim', ...(info.entity?.behavior_tags?.slice(0, 2) ?? [])],
    score: 0.9,
    matched_by: matchedBy,
    reason,
    language: info.entity?.language ?? (path?.endsWith('.lst') || path?.endsWith('.s') ? 'assembly' : null),
    build_id: buildId ?? info.entity?.build_id ?? null,
    entry: ((c.scope as Record<string, unknown> | undefined)?.entry as string | undefined) ?? null,
    architecture: info.entity?.architecture ?? null,
    optimization: info.entity?.optimization ?? null,
    ...extra,
  };
}

function opGaps(ctx: Ctx, op: Operation): string[] {
  const gaps = new Set<string>();
  if (op.target_closure === 'open') gaps.add(`开放目标：${op.callee_name ?? '回调'} 的实现未提供`);
  if (op.strength === 'unknown') gaps.add('目标、异常或终止性未闭合');
  for (const id of op.evidence_ids ?? []) {
    const c = ctx.claimById.get(id);
    for (const u of c?.unknowns ?? []) gaps.add(u);
  }
  if (op.kind === 'write' && op.condition?.length) gaps.add('旧值非负尚未独立证明');
  return Array.from(gaps).slice(0, 3);
}

function opEvidence(ctx: Ctx, op: Operation): SearchEvidence[] {
  const out: SearchEvidence[] = [];
  const line = op.line ?? null;
  if (op.path) out.push({ kind: 'source', ref: `${op.path}:${line ?? ''}`, label: op.span?.address_hex ? `${op.span.address_hex} · ${op.label ?? '操作'}` : `原始操作：${op.label ?? op.kind}`, location: { path: op.path, line: line ?? undefined } });
  for (const id of op.evidence_ids ?? []) {
    const c = ctx.claimById.get(id);
    if (c) out.push({ kind: 'claim', ref: c.id, label: `${c.predicate_label ?? '结论'}：${c.summary ?? c.value ?? ''}` });
  }
  return out.slice(0, 3);
}

function fromOp(ctx: Ctx, op: Operation, reason: string, matchedBy: string[], extra: Partial<SearchResult> = {}): SearchResult {
  const owner = op.entity_id ? ctx.byId.get(op.entity_id) : undefined;
  const effOp = ctx.eff.operations?.[op.id];
  const effField = op.field_entity ? ctx.eff.entities?.[op.field_entity] : undefined;
  const fieldLabel = effOp?.field_label ?? (effField?.display_name ? `候选 ${effField.display_name}` : null);
  const roleLabel = effOp?.role_labels?.[0]?.label ?? null;
  const cond = op.condition?.length ? `条件 ${op.condition.join(' ∧ ')}` : '';
  const where = op.line != null ? `${op.path}:${op.line}` : op.span?.address_hex ? `${op.path}:${op.span.address_hex}` : op.path;
  const display = fieldLabel ?? roleLabel ?? (effField?.has_conflict ? '冲突（暂不传播）' : null);
  const original = op.location?.key ?? op.callee_name ?? null;
  const behavior = [op.detail ?? op.label ?? '', cond].filter(Boolean).join('；');
  return {
    id: `res:${op.id}`,
    kind: 'operation',
    entity_id: op.entity_id ?? null,
    operation_id: op.id,
    claim_id: op.evidence_ids?.[0] ?? null,
    title: owner?.name ?? op.function ?? op.entity_id ?? '操作点',
    original_name: original,
    display_name: display,
    location: this_loc(op),
    behavior: behavior || op.label || '操作点',
    strength: op.strength ?? 'unknown',
    strength_label: strengthLabel(op.strength),
    evidence: opEvidence(ctx, op),
    gaps: opGaps(ctx, op),
    tags: [op.kind, op.call_kind ?? '', op.field_entity ? 'field' : '', ...(owner?.behavior_tags?.slice(0, 2) ?? [])].filter(Boolean),
    score: 0.86,
    matched_by: matchedBy,
    reason,
    language: op.language ?? owner?.language ?? null,
    build_id: op.build_id ?? owner?.build_id ?? null,
    entry: ((op.binding_scope as Record<string, unknown> | null)?.entry as string | undefined) ?? op.function ?? null,
    architecture: owner?.architecture ?? null,
    optimization: owner?.optimization ?? null,
    ...extra,
  };
}

function this_loc(op: Operation): SearchResult['location'] {
  if (op.line != null) {
    return { path: op.path ?? undefined, line: op.line, col: op.col ?? null, address: op.address ?? null, address_hex: op.address_hex ?? null, label: `${op.path ?? ''}:${op.line}` };
  }
  if (op.span?.address_hex) {
    return { path: op.path ?? undefined, line: op.span.start_line ?? null, col: op.col ?? null, address: op.address ?? null, address_hex: op.address_hex ?? null, label: `${op.path ?? ''} · ${op.span.address_hex}` };
  }
  return { path: op.path ?? undefined, line: null, label: op.path ?? undefined };
}

function fromEntity(ctx: Ctx, entity: Entity, reason: string, matchedBy: string[], extra: Partial<SearchResult> = {}): SearchResult {
  const eff = ctx.eff.entities?.[entity.id];
  const claims = ctx.claimsBySubject.get(entity.id) ?? [];
  const isField = entity.kind === 'field';
  let display: string | null = null;
  if (isField) {
    if (eff?.has_conflict) display = '冲突（暂不传播）';
    else if (eff?.display_name) display = `候选 ${eff.display_name}`;
  }
  const gaps = Array.from(new Set(claims.flatMap((c) => c.unknowns ?? []))).slice(0, 3);
  let strength: string = 'proved';
  if (isField) strength = eff?.has_conflict ? 'conflict' : eff?.display_name ? 'candidate' : 'unknown';
  else if (entity.status === 'partial') strength = 'conditional';
  else if (entity.status === 'unknown') strength = 'unknown';
  const sourceEv: SearchEvidence[] = [];
  if (entity.path) sourceEv.push({ kind: 'source', ref: `${entity.path}:${entity.span?.start_line ?? 1}`, label: `原始定义：${entity.path}${entity.span?.start_line ? `:${entity.span.start_line}` : ''}`, location: { path: entity.path, line: entity.span?.start_line ?? undefined } });
  for (const c of claims.slice(0, 2)) sourceEv.push({ kind: 'claim', ref: c.id, label: `${c.predicate_label ?? '结论'}：${c.summary ?? c.value ?? ''}` });
  let behavior = entity.summary ?? '';
  if (isField) {
    behavior = eff?.display_name
      ? `${entity.owner_type ?? ''} 的字段，候选名 ${eff.display_name}${eff.display_name_zh ? `（${eff.display_name_zh}）` : ''}；原名 ${entity.name} 保留。`
      : eff?.has_conflict
        ? `${entity.owner_type ?? ''} 的字段；当前存在命名冲突，名称不传播。`
        : `${entity.owner_type ?? ''} 的字段，尚无业务命名候选；保持原名 ${entity.name}。`;
  }
  return {
    id: `res:entity:${entity.id}`,
    kind: entity.kind === 'field' ? 'field' : entity.kind,
    entity_id: entity.id,
    title: entity.name,
    original_name: isField ? (entity.owner_type ? `${entity.owner_type}.${entity.name}` : entity.name) : entity.name,
    display_name: display,
    location: { path: entity.path ?? undefined, line: entity.span?.start_line ?? null, label: entity.path ? `${entity.path}:${entity.span?.start_line ?? 1}` : entity.name, address_hex: entity.entry_hex ?? null },
    behavior,
    strength,
    strength_label: isField && eff?.has_conflict ? '冲突' : strengthLabel(strength),
    evidence: sourceEv,
    gaps,
    tags: [entity.kind, 'entity', ...(entity.behavior_tags?.slice(0, 3) ?? [])],
    score: 0.8,
    matched_by: matchedBy,
    reason,
    language: entity.language ?? null,
    build_id: entity.build_id ?? null,
    entry: entity.is_entry_candidate ? entity.name : null,
    architecture: entity.architecture ?? null,
    optimization: entity.optimization ?? null,
    ...extra,
  };
}

function fromFamily(ctx: Ctx, familyId: string, reason: string, matchedBy: string[]): SearchResult | null {
  const fam = (ctx.snapshot.structure?.families ?? []).find((f) => f.id === familyId);
  if (!fam) return null;
  const first = fam.members?.[0];
  return {
    id: `res:family:${fam.id}`,
    kind: 'family',
    entity_id: fam.id,
    title: fam.title ?? fam.id,
    original_name: first?.name ?? null,
    display_name: null,
    location: first ? { path: first.path, line: first.line ?? null, label: first.path ? `${first.path}:${first.line ?? 1}` : undefined } : null,
    behavior: fam.shared_summary ?? '结构族共享说明',
    strength: fam.confidence === 'proved' ? 'proved' : 'candidate',
    strength_label: strengthLabel(fam.confidence === 'proved' ? 'proved' : 'candidate'),
    evidence: [{ kind: 'rule', ref: fam.rule ?? 'structure', label: `共享规则 ${fam.rule ?? ''}` }],
    gaps: [fam.notes ?? '共享说明不等于可共享名称'].filter(Boolean),
    tags: ['family', 'structure', fam.kind ?? ''],
    score: 0.7,
    matched_by: matchedBy,
    reason,
    language: null,
  };
}

function fromFile(ctx: Ctx, path: string, reason: string, matchedBy: string[]): SearchResult {
  const file = (ctx.snapshot.files ?? []).find((f) => f.path === path || f.id === `file:${path}`);
  const content = file?.content ?? '';
  const firstLine = content.split('\n').findIndex((l) => l.trim().length > 0) + 1;
  return {
    id: `res:file:${path}`,
    kind: 'file',
    entity_id: `file:${path}`,
    title: path.split('/').pop() ?? path,
    original_name: path,
    display_name: null,
    location: { path, line: firstLine > 0 ? firstLine : 1, label: path },
    behavior: `文件 · ${path}（${file?.language ?? '未知语言'}，${file?.lines ?? '?'} 行）`,
    strength: 'proved',
    strength_label: '已证',
    evidence: [{ kind: 'source', ref: path, label: '原始文件位置', location: { path, line: 1 } }],
    gaps: [],
    tags: ['file', file?.language ?? ''],
    score: 0.5,
    matched_by: matchedBy,
    reason,
    language: file?.language ?? null,
  };
}

function excerptAt(content: string, line: number): string {
  return (content.split('\n')[line - 1] ?? '').trim();
}

function findLineInFiles(ctx: Ctx, needle: string): { path: string; line: number; entity?: Entity }[] {
  const out: { path: string; line: number; entity?: Entity }[] = [];
  for (const f of ctx.snapshot.files ?? []) {
    if (!f.content || f.language === 'text') continue;
    const lines = f.content.split('\n');
    for (let i = 0; i < lines.length; i++) {
      if (lines[i].includes(needle)) {
        const line = i + 1;
        const entity = (ctx.snapshot.entities ?? []).find((e) => e.kind === 'function' && e.file_id === f.id && e.span && line >= (e.span.start_line ?? 0) && line <= (e.span.end_line ?? 0));
        out.push({ path: f.path, line, entity });
        if (out.length >= 6) return out;
      }
    }
  }
  return out;
}

/* ------------------------------------------------------------------ */
/*  Query 规划                                                          */
/* ------------------------------------------------------------------ */

function finalize(
  query: string,
  ctx: Ctx,
  params: MockSearchParams,
  all: SearchResult[],
  groupDefs: { id: string; title: string; ids: string[] }[],
  parsed: SearchResponse['parsed'],
  coverageNote: string,
  suggestions: string[],
): SearchResponse {
  const limit = Math.max(1, Math.min(50, params.limit ?? 20));
  const kindFilter = (params.kind ?? '').toLowerCase();
  const buildFilter = params.build || '';
  const entryFilter = params.entry || '';
  const strengthFilter = params.strength || '';
  const langFilter = params.language || '';
  const activeFilters: string[] = [];
  if (kindFilter && kindFilter !== 'all') activeFilters.push(`类型=${kindFilter}`);
  if (buildFilter) activeFilters.push(`构建=${buildFilter}`);
  if (entryFilter) activeFilters.push(`入口=${entryFilter}`);
  if (strengthFilter) activeFilters.push(`强度=${strengthFilter}`);
  if (langFilter) activeFilters.push(`语言=${langFilter}`);
  if (params.architecture) activeFilters.push(`架构=${params.architecture}`);
  if (params.optimization) activeFilters.push(`优化=${params.optimization}`);

  let results = all.slice();
  // 去重（同 id 保留首次）
  const seen = new Set<string>();
  results = results.filter((r) => (seen.has(r.id) ? false : (seen.add(r.id), true)));

  results = results.filter((r) => {
    const tags = r.tags ?? [];
    const lang = String(r.language ?? '').toLowerCase();
    const build = String(r.build_id ?? '');
    if (kindFilter && kindFilter !== 'all') {
      if (kindFilter === 'behavior' || kindFilter === '行为') {
        if (!(r.kind === 'claim' || r.kind === 'function' || r.kind === 'family')) return false;
      } else if (kindFilter === 'call' || kindFilter === 'calls' || kindFilter === '调用') {
        if (!(tags.includes('call') || tags.includes('transfer') || tags.includes('select'))) return false;
      } else if (kindFilter === 'field' || kindFilter === 'fields' || kindFilter === '字段') {
        if (!(r.kind === 'field' || tags.includes('read') || tags.includes('write'))) return false;
      } else if (kindFilter === 'assembly' || kindFilter === '汇编') {
        if (!(lang === 'assembly' || r.build_id || tags.includes('assembly'))) return false;
      } else if (!(r.kind === kindFilter || tags.includes(kindFilter))) {
        return false;
      }
    }
    if (buildFilter && build !== buildFilter) return false;
    if (entryFilter) {
      const ent = String(r.entry ?? '');
      const viaTag = tags.includes(`entry:${entryFilter}`);
      if (ent !== entryFilter && !viaTag) return false;
    }
    if (strengthFilter && String(r.strength ?? '') !== strengthFilter) return false;
    if (langFilter && lang !== langFilter.toLowerCase()) return false;
    if (params.architecture && r.architecture !== params.architecture) return false;
    if (params.optimization && r.optimization !== params.optimization) return false;
    return true;
  });

  // 排序：已证 > 条件 > 已观察 > 候选 > 未知，同强度保持原顺序；精确原文命中保持原文顺序
  const order: Record<string, number> = { proved: 0, conditional: 1, observed: 2, candidate: 3, unknown: 4, conflict: 3 };
  if (parsed?.intent !== 'exact_source') {
    results = results
      .map((r, idx) => ({ r, idx }))
      .sort((a, b) => (order[String(a.r.strength)] ?? 5) - (order[String(b.r.strength)] ?? 5) || a.idx - b.idx)
      .map((x) => x.r);
  }

  const total = results.length;
  const truncated = total > limit;
  const shown = results.slice(0, limit);
  const shownIds = new Set(shown.map((r) => r.id));
  const groups: SearchGroup[] = groupDefs
    .map((g) => ({ id: g.id, title: g.title, results: g.ids.filter((id) => shownIds.has(id)) }))
    .filter((g) => (g.results?.length ?? 0) > 0);
  const groupedIds = new Set(groups.flatMap((g) => g.results ?? []));
  const rest = shown.filter((r) => !groupedIds.has(r.id)).map((r) => r.id);
  if (rest.length) groups.push({ id: 'more', title: '其他相关命中', results: rest });

  const notes: string[] = [coverageNote];
  if (activeFilters.length) notes.push(`已启用过滤：${activeFilters.join('、')}；清除过滤可重试。`);
  if (truncated) notes.push(`仅展示前 ${limit} 条（共 ${total} 条），未展示不表示不存在。`);
  const missingWarnings = (ctx.snapshot.diagnostics ?? []).filter((d) => d.severity === 'warning' || d.severity === 'error').length;
  if (missingWarnings) notes.push(`未分析区域：${missingWarnings} 条 warning 诊断（循环等），见 Verification 页。`);

  return {
    query,
    parsed: { ...(parsed ?? {}), filters: activeFilters.length ? { kind: kindFilter || undefined, build: buildFilter || undefined, entry: entryFilter || undefined, strength: strengthFilter || undefined, language: langFilter || undefined } : {} },
    groups,
    results: shown,
    total,
    coverage: { scope: `当前快照 S${ctx.snapshot.seq ?? '?'}`, note: notes.join(' '), truncated },
    suggestions,
  };
}

const SUGGESTIONS = [
  '哪些函数正常返回零但仍调用外部函数？',
  '哪里会降低生命值？',
  '哪里调用了 apply？',
  '哪些函数对所有支持输入都等于 x * 2？',
  'ARM64 O2 里哪里会调用 apply？',
  '哪些地方需要优先研究？',
];

export function mockSearch(snapshot: Snapshot, query: string, params: MockSearchParams = {}): SearchResponse {
  const ctx = makeCtx(snapshot);
  const q = query.trim();
  const ql = q.toLowerCase();
  const compact = ql.replace(/\s+/g, ' ');

  /* ---------- 0. 空查询 ---------- */
  if (!q) {
    return {
      query: '', parsed: { intent: 'empty', terms: [], explanation: '输入问题、符号、表达式或文件位置。' },
      groups: [], results: [], total: 0,
      coverage: { scope: `当前快照 S${snapshot.seq ?? '?'}`, note: '空查询不返回结果。', truncated: false },
      suggestions: SUGGESTIONS,
    };
  }

  const isAsm = /(arm64|aarch64|x86[_-]?64|x86|汇编|assembly|o0|o1|o2|o3|\bopt\b)/.test(ql);
  const wantsArmO2 = /(arm64|aarch64)[^。；]{0,18}o2|o2[^。；]{0,18}(arm64|aarch64)/.test(compact);
  const wantsX86O2 = /(x86[_-]?64|x86|amd64)[^。；]{0,18}o2|o2[^。；]{0,18}(x86[_-]?64|x86|amd64)/.test(compact);
  const wantsO0 = /\bo0\b|o0/.test(compact);
  const mentionsApply = /apply/.test(ql);
  const mentionsTwice = /twice|两倍/.test(ql);

  /* ---------- 1. 行为：正常返回零，但仍有外部调用 ---------- */
  if (/(零|zero|返回\s*0|恒零|等于\s*0)/.test(ql) && /(外部|回调|调用|副作用|call|effect|rule)/.test(ql)) {
    const ke = ctx.byName.get('keep_effect')?.[0];
    const co = ctx.byName.get('called_once')?.[0];
    const ct = ctx.byName.get('called_twice')?.[0];
    const c1 = (snapshot.claims ?? []).find((c) => c.id.startsWith('claim:fn:examples/dispatch.py:keep_effect:normal_return'));
    const c2 = (snapshot.claims ?? []).find((c) => c.id.startsWith('claim:fn:examples/dispatch.py:called_once:normal_return'));
    const c3 = (snapshot.claims ?? []).find((c) => c.id.startsWith('claim:fn:examples/dispatch.py:called_twice:normal_return'));
    const all: SearchResult[] = [];
    const directIds: string[] = [];
    const opIds: string[] = [];
    const excludedIds: string[] = [];
    if (c1) { const r = fromClaim(ctx, c1, '正常返回零，且 flag 为真时调用外部回调 rule(x)；调用条件保留。', ['zero_return', 'external_call', 'condition']); all.push(r); directIds.push(r.id); }
    if (c2) { const r = fromClaim(ctx, c2, '正常返回零，且无条件调用一次 rule(x)；同一次求值结果被复用。', ['zero_return', 'external_call', 'single_evaluation']); all.push(r); directIds.push(r.id); }
    if (ke) { const r = fromEntity(ctx, ke, '行为主体：正常返回零但仍保留回调求值。', ['zero_return', 'keep_effect']); all.push(r); directIds.push(r.id); }
    if (co) { const r = fromEntity(ctx, co, '行为主体：正常返回零；一次求值复用为 y。', ['zero_return', 'called_once']); all.push(r); directIds.push(r.id); }
    for (const op of snapshot.operations ?? []) {
      if (op.kind !== 'call') continue;
      if (op.entity_id !== ke?.id && op.entity_id !== co?.id) continue;
      const r = fromOp(ctx, op, '被保留的求值动作：正常返回零不代表无副作用。', ['call_preserved', 'external_call']);
      all.push(r); opIds.push(r.id);
    }
    if (c3) { const r = fromClaim(ctx, c3, '排除项：called_twice 正常返回 $r1 - $r2，不能证明为零。', ['excluded', 'two_evaluations']); all.push(r); excludedIds.push(r.id); }
    if (ct) { const r = fromEntity(ctx, ct, '排除项：两次独立调用不保证结果相同，因此不在恒零组。', ['excluded', 'two_evaluations']); all.push(r); excludedIds.push(r.id); }
    return finalize(
      query, ctx, params, all,
      [
        { id: 'direct', title: '直接命中', ids: directIds },
        { id: 'ops', title: '被保留的求值动作', ids: opIds },
        { id: 'excluded', title: '排除项 · 不能证明恒零', ids: excludedIds },
      ],
      { intent: 'zero_return_with_external_call', terms: ['返回零', '外部调用'], explanation: '按“正常返回值为零”与“存在被保留的外部调用”两个硬条件交集；called_twice 因不能证明为零被排除。' },
      '仅返回当前快照已分析范围；回调 rule 的实现、异常与外部写入未知，不影响“返回零且可能调用”的筛选。',
      ['在哪里调用 keep_effect？', 'called_once 的调用会不会被优化掉？', '哪里会降低生命值？'],
    );
  }

  /* ---------- 2. 生命周期/健康字段 ---------- */
  const healthish = /生命值|血量|血条|掉血|扣血|health|damage|盾|shield|inventory|库存|钳位|扣减|下界|严格下降|降低|下降/.test(ql);
  if (healthish && !isAsm) {
    const isInventory = /inventory|库存/.test(ql);
    const isShield = /shield|护盾|盾量/.test(ql);
    const isDecrease = /降低|下降|减少|掉血|扣血|修改|写|write|decrease|damage|扣减/.test(ql);
    const fieldId = isInventory ? 'field:examples/health/state.py:InventoryState.field_18' : isShield ? 'field:examples/health/state.py:PlayerState.field_24' : 'field:examples/health/state.py:PlayerState.field_18';
    const field = ctx.byId.get(fieldId);
    const ops = (snapshot.operations ?? []).filter((op) => {
      if (isInventory) return op.field_entity === fieldId || (op.kind === 'write' && op.path?.includes('rules.py') && op.function === 'update_inventory');
      if (isShield) return op.field_entity === fieldId;
      return op.field_entity === fieldId || (op.role_labels ?? []).some((rl) => rl.label.includes('health'));
    });
    const direct: SearchResult[] = [];
    const alt: SearchResult[] = [];
    const writeOp = ops.find((o) => o.kind === 'write');
    const readOps = ops.filter((o) => o.kind === 'read');
    const roleOps = ops.filter((o) => o.role_labels?.length);
    const writeClaim = (snapshot.claims ?? []).find((c) => c.subject === (isInventory ? 'fn:examples/health/rules.py:update_inventory' : isShield ? 'fn:examples/health/rules.py:update_shield' : 'fn:examples/health/rules.py:update_health') && c.predicate === 'write_effect');
    const lowerClaim = (snapshot.claims ?? []).find((c) => c.subject === 'fn:examples/health/rules.py:update_health' && c.predicate === 'lower_bound');
    const uiClaim = (snapshot.claims ?? []).find((c) => c.subject === 'fn:examples/health/rules.py:read_health_bar' && c.predicate === 'ui_clue');
    const familyRes = fromFamily(ctx, 'family:clamp-decrement', '同形结构族共享计算说明，但业务名按字段分别传播。', ['family', 'structure']);
    const label = isInventory ? 'InventoryState.field_18' : isShield ? '候选 shield' : '候选 health';
    const aliasReason = isInventory
      ? 'InventoryState.field_18 与 PlayerState.field_18 同偏移但无身份关系；不存在可传播的候选别名。'
      : `别名“${isShield ? '护盾' : '生命值'}”命中 ${fieldId}（${label}），沿 ${isDecrease ? 'WRITES' : 'READS / WRITES'} 定位到操作点。`;
    if (writeOp) direct.push(fromOp(ctx, writeOp, aliasReason + (isDecrease ? ' 写回点为 W7；old > d 时严格下降。' : ''), ['alias', 'write', 'decrease_claim'], { score: 0.97 }));
    if (writeClaim) direct.push(fromClaim(ctx, writeClaim, isDecrease ? '行为结论：写回后 old > 0 且 d > 0 时严格下降；否则钳位到 0。' : '字段写回效果与前提。', ['alias', 'write_effect', 'decrease_claim'], { score: 0.95 }));
    if (readOps.length) alt.push(fromOp(ctx, readOps[0], '读取旧值并参与钳位计算；旧值非负尚未独立证明。', ['alias', 'read', 'value_flow']));
    if (roleOps.length) {
      for (const op of roleOps.slice(0, 3)) alt.push(fromOp(ctx, op, op.role_labels?.[0]?.label ?? '字段值作为实参传入调用，按字段作用域标注参数角色。', ['alias', 'role', 'propagation']));
    }
    if (field) alt.push(fromEntity(ctx, field, isInventory ? '同偏移字段：保持原名；不继承 health 候选名。' : '语义候选：候选名称不是事实，原名保留；仅限 PlayerState 作用域。', ['alias', 'candidate_name'], { score: 0.92 }));
    if (uiClaim && !isShield && !isInventory) alt.push(fromClaim(ctx, uiClaim, '界面线索 health_bar：独立于字段原名的使用证据。', ['ui_clue', 'source']));
    if (lowerClaim && !isShield && !isInventory) alt.push(fromClaim(ctx, lowerClaim, '下界结论：新值不小于 0；严格下降需要 old > d > 0。', ['lower_bound', 'behavior']));
    if (familyRes && (isDecrease || /结构|族|钳位|扣减/.test(ql))) alt.push({ ...familyRes, reason: '结构族共享计算说明；不共享业务名称。' });
    if (isInventory) {
      const claim = (snapshot.claims ?? []).find((c) => c.subject === 'fn:examples/health/rules.py:update_inventory' && c.predicate === 'write_effect');
      if (claim) direct.push(fromClaim(ctx, claim, 'InventoryState.field_18 同样钳位写回；业务名未知，不继承 health。', ['write_effect', 'no_alias'], { score: 0.92 }));
    }
    if (isShield) {
      const claim = (snapshot.claims ?? []).find((c) => c.subject === 'fn:examples/health/rules.py:update_shield' && c.predicate === 'write_effect');
      if (claim) direct.push(fromClaim(ctx, claim, '别名“护盾”命中候选 shield（PlayerState.field_24），沿 WRITES 定位到写回点。', ['alias', 'write', 'decrease_claim'], { score: 0.95 }));
      if (field) alt.push(fromEntity(ctx, field, '语义候选：候选名称不是事实，原名 field_24 保留。', ['alias', 'candidate_name']));
    }
    if (!direct.length && !alt.length) {
      // 严格下降 / 下界 / 钳位：跨字段结果
      const claims = (snapshot.claims ?? []).filter((c) => c.predicate === 'write_effect' || c.predicate === 'lower_bound');
      for (const c of claims) direct.push(fromClaim(ctx, c, '按“钳位扣减 / 严格下降 / 下界为零”命中行为结论；业务名若存在则标为候选。', ['behavior', 'decrease_claim']));
      for (const op of snapshot.operations ?? []) if (op.kind === 'write') alt.push(fromOp(ctx, op, '写入点：写回值参与钳位扣减。', ['write', 'behavior']));
    }
    const ordered = [...direct, ...alt];
    return finalize(
      query, ctx, params, ordered,
      [
        { id: 'direct', title: '直接命中', ids: direct.map((r) => r.id) },
        { id: 'path', title: '传播范围 · 读取与参数角色', ids: alt.filter((r) => r.kind === 'operation').map((r) => r.id) },
        { id: 'candidate', title: '字段 · 语义候选与证据', ids: alt.filter((r) => r.kind !== 'operation').map((r) => r.id) },
      ],
      {
        intent: isDecrease ? 'decrease_writes' : 'field_lookup',
        terms: isInventory ? ['InventoryState.field_18'] : isShield ? ['护盾', '降低'] : ['生命值', '降低'],
        explanation: isInventory
          ? 'InventoryState.field_18 与 PlayerState.field_18 同偏移但属于不同 owner；仅命中库存字段的读写，不套用候选 health。'
          : `别名“${isShield ? '护盾' : '生命值'}”仅命中 ${isShield ? 'PlayerState.field_24（候选 shield）' : 'PlayerState.field_18（候选 health）'}，沿 WRITES / READS 与显式参数角色定位；未传播到 InventoryState.field_18 或结构族。`,
      },
      isInventory
        ? '业务名未知：字段保持 InventoryState.field_18；同形结构族不传播名称。生存范围仅限已分析示例。'
        : '候选名称来自模型建议，不是事实；显示名只作用于对应字段的绑定。旧值非负为前提，外部事件接收者未知。',
      ['哪些函数正常返回零但仍调用外部函数？', '哪里修改护盾？', 'InventoryState.field_18 叫什么？', '哪些函数对所有支持输入都等于 x * 2？'],
    );
  }

  /* ---------- 3. 汇编限定查询 ---------- */
  if (isAsm) {
    const buildSel = params.build || '';
    const builds = (snapshot.builds ?? []);
    const selectedBuilds = builds.filter((b) => {
      if (buildSel) return b.id === buildSel;
      if (wantsArmO2) return b.architecture === 'arm64' && b.optimization === 'O2';
      if (wantsX86O2) return b.architecture === 'x86_64' && b.optimization === 'O2';
      if (wantsO0) return b.optimization === 'O0';
      if (/arm64|aarch64/.test(ql)) return b.architecture === 'arm64';
      if (/x86/.test(ql)) return b.architecture === 'x86_64';
      return true;
    });
    const buildIds = new Set(selectedBuilds.map((b) => b.id));
    const building = selectedBuilds.map((b) => b.label ?? b.id).join(' / ') || '所限定构建';
    const isApplyQ = mentionsApply || /调用|call/.test(ql);
    const isDoubleQ = mentionsTwice || /两倍|2x|x\s*\*\s*2/.test(ql) || /值关系|返回/.test(ql);

    if (isApplyQ && !wantsO0 && selectedBuilds.length && selectedBuilds.every((b) => b.optimization === 'O2')) {
      return finalize(
        query, ctx, params, [],
        [],
        { intent: 'assembly_apply_call', terms: [building, 'apply 调用'], explanation: `${building}：same_result 与 split_same 都没有 apply 中间调用。O2 将 apply 内联消除：same_result 保留 +0x58 条件选择与 +0x60 尾转移（x86-64 为 0x74 / 0x7B），split_same 直接计算两倍（ARM64 0x80 LSL；x86-64 0xB4 LEA）。` },
        `在 ${building} 中按 CALLS→apply 检索：0 个结果。这是优化导致的真实缺失，而不是漏检；值关系仍可命中（可查“哪里算两倍”）。`,
        ['ARM64 O2 的 same_result 如何得到两倍？', '哪些构建里经 apply 调用 twice？', 'ARM64 O0 里哪里调用了 apply？'],
      );
    }
    if (isApplyQ) {
      const all: SearchResult[] = [];
      const direct: string[] = [];
      for (const op of snapshot.operations ?? []) {
        if ((op.kind === 'call' || op.kind === 'transfer') && op.targets?.some((t) => t.name === 'apply' || t.name === 'twice' || t.name === 'sum')) {
          if (op.build_id && !buildIds.has(op.build_id)) continue;
          const isApplyTarget = op.targets.some((t) => t.name === 'apply');
          if (!isApplyTarget) continue;
          const r = fromOp(ctx, op, `按 ${building} 限定：${op.kind === 'call' ? 'CALLS apply' : '条件转移'}，地址 ${op.span?.address_hex ?? op.address_hex ?? '—'}，保留条件 ${op.condition?.join(' ∧ ') || '无'}。`, ['assembly', 'call', 'apply', 'address']);
          all.push(r);
          direct.push(r.id);
        }
      }
      for (const c of snapshot.claims ?? []) {
        const subj = ctx.byId.get(c.subject ?? '');
        if (!subj?.build_id || !buildIds.has(subj.build_id)) continue;
        if (!/path_effect|call_presence|external_call/.test(c.predicate ?? '')) continue;
        if (!/apply|路径|调用/.test(`${c.summary} ${c.value}`)) continue;
        const r = fromClaim(ctx, c, `构建 ${subj.build_id}：${c.summary}`, ['assembly', 'path', 'apply']);
        all.push(r);
      }
      if (!all.length) {
        return finalize(query, ctx, params, [], [], { intent: 'assembly_apply_call', terms: [building, 'apply'], explanation: `${building} 的静态结果中没有 apply 中间调用记录。` }, `在 ${building} 中没有命中调用 apply 的操作；未闭合目标与诊断见 Verification。`, SUGGESTIONS);
      }
      return finalize(
        query, ctx, params, all,
        [{ id: 'direct', title: `${building} · apply 调用与转移`, ids: direct }, { id: 'claim', title: '路径与调用存在性结论', ids: all.filter((r) => r.kind === 'claim').map((r) => r.id) }],
        { intent: 'assembly_apply_call', terms: [building, 'apply 调用'], explanation: `${building} 中按地址与条件限定：O0 经 apply 间接调用；O2 无 apply 中间调用（这是被优化的真实路径差异）。` },
        '地址均为各自 __TEXT,__text 节内的真实偏移，不跨构建引用；给定 flag 条件时只保留可行分支。',
        ['ARM64 O2 里哪里会调用 apply？', 'same_result 在 ARM64 O2 里怎么返回两倍？', 'O0 的 apply 最后调用到谁？'],
      );
    }
    if (isDoubleQ || /两倍|double|值关系|same_result|split_same/.test(ql)) {
      const all: SearchResult[] = [];
      const fnIds: string[] = [];
      const claimIds: string[] = [];
      for (const e of snapshot.entities ?? []) {
        if (e.kind !== 'function' || !e.build_id || !buildIds.has(e.build_id)) continue;
        if (!(e.behavior_tags ?? []).includes('returns_double') && !['same_result', 'split_same', 'twice', 'sum', 'fixed'].includes(e.name)) continue;
        const r = fromEntity(ctx, e, `${e.optimization ?? ''} ${e.name} @ ${e.entry_hex ?? '—'}：${e.optimization === 'O2' ? 'O2 值关系保留' : 'O0 经 apply 中间调用'}。`, ['assembly', 'value_relation', 'two_times']);
        all.push(r);
        fnIds.push(r.id);
      }
      for (const c of snapshot.claims ?? []) {
        const subj = ctx.byId.get(c.subject ?? '');
        if (!subj?.build_id || !buildIds.has(subj.build_id)) continue;
        if (!/value_relation|call_presence/.test(c.predicate ?? '')) continue;
        const r = fromClaim(ctx, c, `构建 ${subj.build_id}：${c.summary}`, ['assembly', 'value_relation', 'claim']);
        all.push(r);
        claimIds.push(r.id);
      }
      return finalize(
        query, ctx, params, all,
        [{ id: 'direct', title: `${building} · 值关系与实现`, ids: fnIds }, { id: 'claim', title: '结论与调用存在性', ids: claimIds }],
        { intent: 'assembly_double', terms: [building, '两倍 / 值关系'], explanation: `${building}：ARM64 / x86-64 的 O2 都以 32 位域内 (2 × x) mod 2³² 返回；O2 无 apply 中间调用。O0 经 apply 中间调用，值关系相同但路径不同。` },
        '跨架构共享的是“u32 域内两倍”的值关系；地址、指令、调用层数按构建分别保留，不能互借。',
        ['ARM64 O2 里哪里会调用 apply？', 'same_result 的 flag 条件是什么？', 'Python 里哪些函数等于 x * 2？'],
      );
    }
    // 其他汇编查询：按实体名 / 符号匹配
    const all: SearchResult[] = [];
    const tokens = tokenize(ql);
    for (const e of snapshot.entities ?? []) {
      if (!e.build_id || !buildIds.has(e.build_id) || e.kind !== 'function') continue;
      if (tokens.some((t) => e.name.toLowerCase().includes(t))) {
        all.push(fromEntity(ctx, e, `构建 ${e.build_id} 的汇编函数 ${e.name}：${e.summary ?? ''}`, ['assembly', 'symbol']));
      }
    }
    if (!all.length) {
      return finalize(query, ctx, params, [], [], { intent: 'assembly_lookup', terms: [building], explanation: `在 ${building} 中没有按符号命中；可尝试 same_result、split_same、apply 或地址。` }, `已限定构建 ${building}；未命中符号。`, SUGGESTIONS);
    }
    return finalize(query, ctx, params, all, [{ id: 'direct', title: `${building} · 符号命中`, ids: all.map((r) => r.id) }], { intent: 'assembly_lookup', terms: [building], explanation: `在 ${building} 中按符号与行为标签命中；地址与条件按该构建保留。` }, '仅返回该构建的实体；不跨构建合并同名函数。', SUGGESTIONS);
  }

  /* ---------- 4. 两倍 / x * 2 ---------- */
  if (/\* *2|x\s*\*\s*2|x\s*\+\s*x|两倍|两倍|double|平方|square/.test(ql) && !/生命值|降低/.test(ql)) {
    const all: SearchResult[] = [];
    const direct: string[] = [];
    const symbols: string[] = [];
    for (const name of ['twice', 'add_self', 'fixed', 'same_result', 'choice', 'square']) {
      const e = ctx.byName.get(name)?.[0];
      if (e) { const r = fromEntity(ctx, e, /两倍|x\s*\*\s*2/.test(ql) ? `行为命中：正常返回 ${e.result ?? 'x * 2'}` : '符号/行为命中。', ['value_relation', /两倍|\* 2/.test(ql) ? 'two_times' : 'symbol']); all.push(r); direct.push(r.id); }
    }
    for (const c of snapshot.claims ?? []) {
      if (!['value_relation', 'external_call'].includes(c.predicate ?? '')) continue;
      if (!c.subject?.startsWith('fn:examples/dispatch.py:')) continue;
      if (!/(x \* 2|x \+ x|same_result|twice|add_self|fixed|choice)/.test(`${c.value} ${c.subject}`)) continue;
      if (c.subject?.endsWith(':choice')) continue;
      const r = fromClaim(ctx, c, '按行为索引命中：正常返回值与运算域、前提一并返回，不靠文本相似度。', ['behavior', 'value_relation']);
      all.push(r); symbols.push(r.id);
    }
    // 汇编值关系（分构建，不无条件合并）
    for (const c of snapshot.claims ?? []) {
      if (!c.subject?.startsWith('asm:') || c.predicate !== 'value_relation') continue;
      if (!/same_result:value_relation|split_same:value_relation/.test(c.id)) continue;
      if (!/arm64-o2|x86_64-o2/.test(c.id)) continue;
      const r = fromClaim(ctx, c, '汇编侧同值关系：u32 域内 2x mod 2³²；与 Python 精确整数域分开。', ['assembly', 'value_relation', 'domain']);
      all.push(r);
    }
    return finalize(
      query, ctx, params, all,
      [{ id: 'direct', title: '源码：返回值为 x 的两倍', ids: direct }, { id: 'claim', title: '结论与域限定', ids: symbols }, { id: 'asm', title: '汇编值关系（分构建）', ids: all.filter((r) => r.kind === 'claim' && r.entity_id?.startsWith('asm:')).map((r) => r.id) }],
      { intent: 'value_double', terms: ['x * 2', '两倍'], explanation: '行为索引命中：在各自运算域内正常返回 x * 2。Python 为精确整数域；C / 汇编为 u32（模 2³²）；choice 的 flag 假分支为 x + 10，不能无条件合并。' },
      '只把数值等价作为“正常返回值”的结论；路径、调用层数与效果差异仍按构建和入口分别保留。',
      ['哪些函数正常返回零但仍调用外部函数？', 'ARM64 O2 的 same_result 怎么算两倍？', '哪里调用了 apply？'],
    );
  }

  /* ---------- 5. 未知 / 优先研究 ---------- */
  if (/未知|未闭合|缺口|优先|研究|风险|unresolved|unknown/.test(ql)) {
    const all: SearchResult[] = [];
    const claims: string[] = [];
    const ops: string[] = [];
    for (const c of snapshot.claims ?? []) {
      if ((c.strength === 'unknown' || (c.unknowns?.length ?? 0) > 0) && /unknown|external_call|write_effect/.test(c.predicate ?? '')) {
        const r = fromClaim(ctx, c, '阻止回答的未知项：按影响范围列出；未知不等于无效果。', ['unknown', 'gap']);
        all.push(r); claims.push(r.id);
      }
    }
    for (const op of snapshot.operations ?? []) {
      if (op.target_closure === 'open' || op.strength === 'unknown') {
        const r = fromOp(ctx, op, '未闭合调用点：保留已知前缀，未知目标单列，不补造目标。', ['unknown', 'open_target']);
        all.push(r); ops.push(r.id);
      }
    }
    for (const c of snapshot.claims ?? []) {
      if (c.predicate === 'write_effect' && (c.unknowns?.length ?? 0) > 0) {
        const r = fromClaim(ctx, c, '前提缺口：旧值非负未独立证明；不把条件结论说成必然。', ['gap', 'precondition']);
        all.push(r); claims.push(r.id);
      }
    }
    return finalize(
      query, ctx, params, all.slice(0, 16),
      [{ id: 'direct', title: '未闭合目标与未知结论', ids: claims }, { id: 'ops', title: '需要补证的操作点', ids: ops }],
      { intent: 'unknowns', terms: ['未知', '待研究'], explanation: '按阻止回答的未解项聚合：外部回调目标、异常 / 终止性、旧值非负前提、未建模循环。' },
      '未知项按影响范围排序；下一条需要的材料已在缺口字段中给出。未知不代表没有副作用。',
      ['external 入口为什么是未知？', '哪些函数正常返回零但仍调用外部函数？', '哪里会降低生命值？'],
    );
  }

  /* ---------- 6. 精确文件 / 位置 / 表达式 ---------- */
  const pathMatch = /([\w./-]+\.(?:py|c|s|lst|json|md))(?::(\d+))?/.exec(q);
  if (pathMatch) {
    const path = pathMatch[1];
    const line = pathMatch[2] ? Number(pathMatch[2]) : null;
    const file = (snapshot.files ?? []).find((f) => f.path === path || f.path.endsWith(`/${path}`) || f.id === `file:${path}`);
    if (file) {
      const all: SearchResult[] = [fromFile(ctx, file.path, `文件路径命中 ${file.path}${line ? `:${line}` : ''}。`, ['path', 'source'])];
      const groupIds: string[] = [all[0].id];
      for (const e of snapshot.entities ?? []) {
        if (e.file_id !== file.id || e.kind !== 'function') continue;
        if (line != null && !(e.span && line >= (e.span.start_line ?? 0) && line <= (e.span.end_line ?? 0))) continue;
        const r = fromEntity(ctx, e, line != null ? `位置 ${file.path}:${line} 落在 ${e.name} 的定义范围内。` : `定义于 ${file.path} 的实体。`, ['path', 'definition']);
        all.push(r); groupIds.push(r.id);
      }
      if (line != null) {
        for (const op of snapshot.operations ?? []) {
          if (op.path === file.path && op.line === line) {
            const r = fromOp(ctx, op, `该行存在操作点：${op.label ?? op.kind}。`, ['path', 'line', 'operation']);
            all.push(r); groupIds.push(r.id);
          }
        }
      }
      return finalize(query, ctx, params, all, [{ id: 'direct', title: '位置命中', ids: groupIds }], { intent: 'exact_location', terms: [path, line ? String(line) : '文件'], explanation: `按文件路径${line != null ? `与行号 ${line}` : ''}定位；返回该位置的定义与操作点。` }, '精确位置命中只按原文位置排序；不混入模型相似结果。', SUGGESTIONS);
    }
  }

  const exactTokens = Array.from(q.matchAll(/`([^`]+)`/g)).map((m) => m[1]);
  const exactExpr = exactTokens[0] ?? (/x\s*\*\s*2|x\s*\+\s*x|\*\s*2/.test(q) ? (/x\s*\*\s*2/.test(q) ? 'x * 2' : /x\s*\+\s*x/.test(q) ? 'x + x' : '* 2') : null);
  if (exactExpr) {
    const hits = findLineInFiles(ctx, exactExpr);
    const all: SearchResult[] = [];
    const ids: string[] = [];
    for (const h of hits) {
      const e = h.entity;
      if (e) {
        const r = fromEntity(ctx, e, `原文精确命中 ${h.path}:${h.line} 的 “${excerptAt((snapshot.files ?? []).find((f) => f.path === h.path)?.content ?? '', h.line)}”。`, ['exact_source', 'expression'], { score: 0.99 });
        all.push(r); ids.push(r.id);
      }
    }
    const c = (snapshot.claims ?? []).find((cl) => cl.subject === 'fn:examples/dispatch.py:twice' && cl.predicate === 'value_relation');
    if (c && exactExpr.includes('*')) {
      const r = fromClaim(ctx, c, '同一表达式的行为结论：正常返回 x * 2（精确整数域）。', ['value_relation', 'expression']);
      all.push(r); ids.push(r.id);
    }
    if (all.length) {
      return finalize(query, ctx, params, all, [{ id: 'direct', title: '原文精确命中', ids }], { intent: 'exact_source', terms: [exactExpr, '原文精确'], explanation: `原文精确匹配 “${exactExpr}”：仅按原文位置排序；模型候选名不参与该组。` }, '精确原文命中不混入同义候选或行为推断；行为结论另列为同一结果集内的补充。', SUGGESTIONS);
    }
  }

  /* ---------- 7. 结构族 ---------- */
  if (/结构族|相似|结构|family|钳位|clamp|零返回/.test(ql) && !/生命值|apply/.test(ql)) {
    const all: SearchResult[] = [];
    const ids: string[] = [];
    for (const fam of snapshot.structure?.families ?? []) {
      if (/clamp|钳位|扣减/.test(ql) && /clamp/.test(fam.id)) { const r = fromFamily(ctx, fam.id, '结构族命中：共享计算说明；名称不随族传播。', ['family', 'behavior']); if (r) { all.push(r); ids.push(r.id); } }
      if (/零返回|zero|效果|effect/.test(ql) && /zero-return/.test(fam.id)) { const r = fromFamily(ctx, fam.id, '结构族命中：返回零但保留求值动作；called_twice 不在族内。', ['family', 'behavior']); if (r) { all.push(r); ids.push(r.id); } }
      if (/两倍|double/.test(ql) && /double/.test(fam.id)) { const r = fromFamily(ctx, fam.id, '结构族命中：两倍计算按域分组。', ['family', 'behavior']); if (r) { all.push(r); ids.push(r.id); } }
      if (!/clamp|钳位|扣减|零返回|zero|两倍|double/.test(ql)) { const r = fromFamily(ctx, fam.id, '结构族：共享说明与差异。', ['family', 'structure']); if (r) { all.push(r); ids.push(r.id); } }
    }
    for (const pair of snapshot.structure?.similar_pairs ?? []) {
      if (!/相似/.test(ql) && !ids.length) continue;
      const a = ctx.byId.get(pair.source);
      if (a && /钳位|similar|相似/.test(ql)) {
        let r = all.find((x) => x.entity_id === pair.target);
        if (!r) {
          r = fromEntity(ctx, ctx.byId.get(pair.target)!, `相似邻居（${Math.round((pair.score ?? 0) * 100)}%）：共享 ${pair.shared?.join('、') ?? '—'}；差异 ${pair.differences?.join('；') ?? '—'}。相似不等于等价，更不等于同名。`, ['similar', 'structure'], { strength: 'candidate', strength_label: '候选' });
          all.push(r);
        }
        ids.push(r.id);
      }
    }
    if (all.length) {
      return finalize(query, ctx, params, all, [{ id: 'direct', title: '结构族与相似邻居', ids: Array.from(new Set(ids)) }], { intent: 'structure_family', terms: ['结构族', /钳位|扣减/.test(ql) ? '钳位扣减' : '共享说明'], explanation: '结构族只共享计算说明，名称按字段作用域分别传播；相似度是候选依据，不是事实。' }, '结构族说明是候选机制：成员差异、写入目标与外部影响均单列；不得整组继承名称。', SUGGESTIONS);
    }
  }

  /* ---------- 8. 精确符号 / 名称（含 keep_effect、apply 以外的词） ---------- */
  const symTokens = q.match(/[A-Za-z_][A-Za-z0-9_]{2,}|[一-龥]{2,}/g) ?? [];
  const stop = new Set(['哪些', '哪里', '什么', '如何', '怎么', '是否', '所有', '输入', '函数', '支持', '等于', '正常', '返回', '调用', '外部', '可以', '需要', '优先', '研究', '查询', '看看', '一下', '这个', '那个', 'where', 'what', 'which', 'does', 'is', 'are', 'the', 'and', 'for', 'with', 'call', 'calls', 'function', 'functions', 'return', 'returns', 'but', 'still']);
  const tokens = symTokens.map((t) => t.toLowerCase()).filter((t) => !stop.has(t) && t.length >= 2);
  const all: SearchResult[] = [];
  const entityIds: string[] = [];
  const opIds: string[] = [];
  const claimIds: string[] = [];
  const seenE = new Set<string>();
  const seenO = new Set<string>();
  for (const tok of tokens) {
    for (const e of snapshot.entities ?? []) {
      if (seenE.has(e.id)) continue;
      if (['file', 'directory'].includes(e.kind)) continue;
      const hay = `${e.name} ${e.qualified_name ?? ''} ${e.path ?? ''} ${e.summary ?? ''} ${(e.behavior_tags ?? []).join(' ')}`.toLowerCase();
      if (hay.includes(tok)) {
        seenE.add(e.id);
        const r = fromEntity(ctx, e, `名称 / 摘要命中 “${tok}”` + (e.kind === 'field' ? '；候选名称仅作别名召回，原名保留。' : '。'), ['symbol', tok], { score: 0.72 });
        all.push(r); entityIds.push(r.id);
      }
      if (all.length > 12) break;
    }
    for (const c of snapshot.claims ?? []) {
      if (all.some((r) => r.claim_id === c.id)) continue;
      const hay = `${c.subject ?? ''} ${c.summary ?? ''} ${c.value ?? ''} ${c.predicate_label ?? ''} ${c.predicate ?? ''}`.toLowerCase();
      if (hay.includes(tok)) {
        const r = fromClaim(ctx, c, `结论命中 “${tok}”：${c.summary ?? c.value ?? ''}`, ['claim', tok], { score: 0.68 });
        all.push(r); claimIds.push(r.id);
        if (claimIds.length > 10) break;
      }
    }
    for (const op of snapshot.operations ?? []) {
      if (seenO.has(op.id)) continue;
      const hay = `${op.label ?? ''} ${op.detail ?? ''} ${op.callee_name ?? ''} ${op.function ?? ''} ${op.location?.key ?? ''} ${op.role_labels?.[0]?.label ?? ''}`.toLowerCase();
      if (hay.includes(tok)) {
        seenO.add(op.id);
        const r = fromOp(ctx, op, `操作命中 “${tok}”：${op.label ?? op.kind}`, ['operation', tok], { score: 0.64 });
        all.push(r); opIds.push(r.id);
        if (opIds.length > 12) break;
      }
    }
  }
  // 候选别名 / 中文别名召回
  for (const [id, eff] of Object.entries(ctx.eff.entities ?? {})) {
    const names = [eff.display_name, eff.display_name_zh, ...(eff.aliases ?? [])].filter(Boolean) as string[];
    if (names.some((n) => ql.includes(n.toLowerCase()))) {
      const e = ctx.byId.get(id);
      if (e && !all.some((r) => r.kind === 'field' && r.entity_id === id)) {
        const r = fromEntity(ctx, e, `候选别名命中：${names.map((n) => `“${n}”`).join(' / ')} → ${id}；候选不是事实，原名保留。`, ['alias', 'candidate_name'], { score: 0.85 });
        all.push(r); entityIds.unshift(r.id);
        for (const op of snapshot.operations ?? []) {
          if (op.field_entity === id && (op.kind === 'read' || op.kind === 'write') && !seenO.has(op.id)) {
            seenO.add(op.id);
            const ro = fromOp(ctx, op, `沿别名 “${names[0]}” 召回该字段的${op.kind === 'read' ? '读取' : '写入'}点。`, ['alias', op.kind], { score: 0.82 });
            all.push(ro); opIds.push(ro.id);
          }
        }
      }
    }
  }

  if (all.length) {
    return finalize(
      query, ctx, params, all.slice(0, 24),
      [{ id: 'direct', title: '直接命中', ids: [...entityIds, ...claimIds] }, { id: 'ops', title: '相关操作点', ids: opIds }],
      { intent: 'symbol_lookup', terms: tokens.length ? tokens : [q], explanation: `按符号 / 别名 / 摘要检索：${tokens.join('、') || q}；原文精确命中与候选别名分别计数。` },
      '模型候选别名仅用于召回，显示时与原名分栏；精确原文命中不混入同义召回。',
      SUGGESTIONS,
    );
  }

  /* ---------- 9. 无结果 ---------- */
  return finalize(
    query, ctx, params, [],
    [],
    { intent: 'unmatched', terms: tokens.length ? tokens : [q], explanation: `在当前快照 S${snapshot.seq ?? '?'} 的已分析范围内没有找到匹配 “${q}” 的原文、符号、结论或操作。` },
    `已检索：文件原文、实体名与候选别名、结论、操作标签、结构族。当前范围仅包含 5 个示例源码文件与 4 份汇编构建；未分析区域见 ${(snapshot.diagnostics ?? []).length} 条诊断。无结果不等于不存在，只表示本快照未覆盖。`,
    ['哪里会降低生命值？', '哪里调用了 apply？', '哪些地方需要优先研究？', 'remaining_health'],
  );
}

function tokenize(ql: string): string[] {
  const bits = ql.match(/[a-z_][a-z0-9_]{2,}/g) ?? [];
  return Array.from(new Set(bits.filter((b) => !['the', 'and', 'for', 'with', 'call', 'calls', 'where', 'does', 'which', 'o0', 'o2', 'arm64', 'aarch64', 'x86', 'x86_64', 'assembly'].includes(b))));
}
