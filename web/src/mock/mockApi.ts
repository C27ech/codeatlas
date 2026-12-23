/**
 * 开发期内存 mock API（仅 VITE_USE_MOCK=1）。路由与 docs/INTERNAL_CONTRACT.md §8 对齐，
 * 供无后端时预览全部页面；真实构建不引用。
 */
import type {
  Annotation,
  AnnotationCreateInput,
  Bootstrap,
  EffectiveLabels,
  LlmSettings,
  Observation,
  Snapshot,
  Task,
  TaskValidation,
} from '../types';
import {
  ALL_ANNOTATIONS,
  createMockDb,
  computeEffective,
  type MockDb,
} from './data';
import { mockSearch, type MockSearchParams } from './search';
import { buildLocalGraph, DEFAULT_RELATIONS, RELATION_TOGGLES } from '../lib/graph';

export class MockHttpError extends Error {
  status: number;
  code: string;
  details: Record<string, unknown> | null;
  constructor(status: number, code: string, message: string, details: Record<string, unknown> | null = null) {
    super(message);
    this.name = 'MockHttpError';
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

const db: MockDb = createMockDb();

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function nowIso(): string {
  return new Date().toISOString();
}

function clone<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T;
}

/* --------------------------- 快照与装饰 --------------------------- */

function rawSnapshot(id: string | null | undefined): Snapshot {
  const sid = id && db.snapshotsFull[id] ? id : db.currentId;
  return db.snapshotsFull[sid];
}

function decorate(snap: Snapshot): Snapshot {
  const seq = snap.seq ?? 1;
  const { effective, labels } = computeEffective(db.all_annotations, seq);
  const stats = {
    ...(snap.stats ?? {}),
    model_requests: budget().used,
    candidate_names: Object.values(labels.entities ?? {}).filter((e) => e.display_name).length,
  };
  return {
    ...snap,
    is_current: snap.id === db.currentId,
    stats,
    annotations: effective,
    effective_labels: labels,
  };
}

function currentDecoded(): Snapshot {
  return decorate(rawSnapshot(db.currentId));
}

function budget(): { max_requests: number; used: number; remaining: number } {
  const b = (db.llm.budget as Record<string, number> | undefined) ?? {};
  const max = Number(b.max_requests ?? 20);
  const used = Number(b.used ?? 0);
  return { max_requests: max, used, remaining: Math.max(0, max - used) };
}

function llmView(): LlmSettings & { budget: { max_requests: number; used: number; remaining: number } } {
  return {
    provider: db.llm.provider ?? 'disabled',
    model: db.llm.model ?? null,
    available_providers: db.llm.remote_configured ? ['disabled', 'scripted', 'openai'] : ['disabled', 'scripted'],
    remote_configured: Boolean(db.llm.remote_configured),
    remote_missing: Array.isArray(db.llm.remote_missing) ? db.llm.remote_missing : ['CODEATLAS_LLM_BASE_URL', 'CODEATLAS_LLM_API_KEY', 'CODEATLAS_LLM_MODEL'],
    budget: budget(),
  };
}

function summaries(): NonNullable<Bootstrap['snapshots']> {
  return db.summaries.map((s) => ({ ...s, is_current: s.id === db.currentId }));
}

function addActivity(kind: string, title: string, detail: string, snapshotId?: string): void {
  db.counters.activity += 1;
  db.activity.unshift({
    id: `act_${String(db.counters.activity).padStart(4, '0')}`,
    at: nowIso(), kind, title, detail, snapshot_id: snapshotId ?? db.currentId,
  });
  db.activity = db.activity.slice(0, 40);
}

function buildBootstrap(snapshotId?: string | null): Bootstrap {
  const snap = decorate(rawSnapshot(snapshotId));
  const seq = snap.seq ?? 1;
  const { effective } = computeEffective(db.all_annotations, seq);
  return clone({
    app: { ...db.app },
    snapshots: summaries(),
    current_snapshot_id: db.currentId,
    snapshot: snap,
    annotations: effective,
    all_annotations: db.all_annotations,
    tasks: db.tasks,
    llm: llmView(),
    observations: db.observations,
    activity: db.activity,
    acceptance: db.acceptance,
  });
}

/* --------------------------- 批注 --------------------------- */

function activeNameAnnotations(targetId: string): Annotation[] {
  const seq = rawSnapshot(db.currentId).seq ?? 1;
  return db.all_annotations.filter(
    (a) => a.target_id === targetId && (a.kind ?? 'name') === 'name' && a.display_name && a.status !== 'revoked' && (a.revoked_at_seq == null || a.revoked_at_seq > seq) && (a.valid_from_seq ?? 1) <= seq,
  );
}

const EVIDENCE_ID_RE = /^(claim|op|fn|field|type|file|dir|asm|family):/;

function validateEvidenceRefs(snap: Snapshot, refs: string[] | undefined): void {
  if (!refs || !refs.length) return;
  const claimIds = new Set((snap.claims ?? []).map((c) => c.id));
  const opIds = new Set((snap.operations ?? []).map((o) => o.id));
  const entityIds = new Set((snap.entities ?? []).map((e) => e.id));
  const familyIds = new Set((snap.structure?.families ?? []).map((f) => f.id));
  for (const ref of refs) {
    if (typeof ref !== 'string' || !ref.trim()) throw new MockHttpError(422, 'invalid_evidence_ref', '证据引用不能为空。', { ref });
    if (!EVIDENCE_ID_RE.test(ref)) continue; // 自由文本依据允许
    const ok = claimIds.has(ref) || opIds.has(ref) || entityIds.has(ref) || familyIds.has(ref);
    if (!ok) throw new MockHttpError(422, 'invalid_evidence_ref', `不存在的证据引用：${ref}`, { ref });
  }
}

function createAnnotation(input: AnnotationCreateInput): Record<string, unknown> {
  const snap = rawSnapshot(db.currentId);
  const seq = snap.seq ?? 1;
  const targetId = String(input.target_id ?? '');
  const entity = (snap.entities ?? []).find((e) => e.id === targetId);
  if (!entity) throw new MockHttpError(404, 'target_not_found', `目标实体不存在于当前快照：${targetId}`, { target_id: targetId });
  const displayName = String(input.display_name ?? '').trim();
  if (!displayName) throw new MockHttpError(400, 'invalid_annotation', 'display_name 不能为空。');
  if (displayName.length > 80) throw new MockHttpError(422, 'invalid_annotation', 'display_name 过长（最多 80 字符）。');
  validateEvidenceRefs(snap, input.evidence_refs);

  const existing = activeNameAnnotations(targetId);
  const conflicts = existing.filter((a) => a.display_name && a.display_name !== displayName);
  if (conflicts.length && !input.allow_conflict) {
    throw new MockHttpError(409, 'candidate_conflict', `目标 ${targetId} 已有不同名称的生效批注：${conflicts.map((a) => a.display_name).join('、')}。撤销旧批注或显式允许冲突。`, { existing: clone(conflicts), target_id: targetId });
  }
  db.counters.annotation += 1;
  const id = `ann_${String(db.counters.annotation).padStart(6, '0')}`;
  const evidence = (input.evidence_refs ?? []).map((ref) => {
    if (claimIdsHas(snap, ref)) {
      const c = (snap.claims ?? []).find((c) => c.id === ref);
      return { kind: 'claim', ref, label: c?.summary ?? ref, span: null, entity_id: c?.subject ?? null };
    }
    if ((snap.operations ?? []).some((o) => o.id === ref)) {
      const o = (snap.operations ?? []).find((o) => o.id === ref);
      return { kind: 'operation', ref, label: o?.label ?? ref, span: o?.span ?? null, entity_id: o?.entity_id ?? null };
    }
    return { kind: 'source', ref, label: ref, span: null, entity_id: null };
  });
  const scope = input.scope && typeof input.scope === 'object' ? input.scope : { type: entity.owner_type ?? entity.kind, label: typeof input.scope === 'string' ? input.scope : '当前字段作用域' };
  const ann: Annotation = {
    id, kind: 'name', target_id: targetId, display_name: displayName, display_name_zh: input.display_name_zh?.trim() || null,
    aliases: Array.from(new Set((input.aliases ?? []).map((s) => s.trim()).filter(Boolean))),
    scope, note: input.note?.trim() || '', source: 'user', confirmed: true, evidence,
    task_id: null, status: 'active', valid_from_seq: seq, revoked_at_seq: null, created_at: nowIso(), updated_at: nowIso(), revoked_at: null,
  };
  db.all_annotations.push(ann);
  const labels = computeEffective(db.all_annotations, seq).labels;
  addActivity('annotation', `添加命名批注 ${displayName}（${entity.owner_type ? `${entity.owner_type}.` : ''}${entity.name}）`, `候选名 ${displayName} 仅作用于 ${targetId}；原名保留，人工确认只是显示偏好。`);
  return clone({
    annotation: ann,
    effective_labels: labels,
    conflicts: input.allow_conflict ? conflicts : [],
    warnings: conflicts.length && input.allow_conflict ? ['冲突期间名称不会传播，直到撤销其中一个批注。'] : ['候选名称不是原始事实；人工确认只表示显示偏好。'],
  });
}

function claimIdsHas(snap: Snapshot, ref: string): boolean {
  return (snap.claims ?? []).some((c) => c.id === ref);
}

function revokeAnnotation(id: string): Record<string, unknown> {
  const snap = rawSnapshot(db.currentId);
  const seq = snap.seq ?? 1;
  const ann = db.all_annotations.find((a) => a.id === id);
  if (!ann) throw new MockHttpError(404, 'annotation_not_found', `批注不存在：${id}`, { id });
  if (ann.status === 'revoked' || (ann.revoked_at_seq != null && ann.revoked_at_seq <= seq)) {
    throw new MockHttpError(409, 'annotation_already_revoked', `批注 ${id} 已撤销。`, { id });
  }
  const before = computeEffective(db.all_annotations, seq).labels;
  ann.status = 'revoked';
  ann.revoked_at_seq = seq;
  ann.revoked_at = nowIso();
  ann.updated_at = nowIso();
  const after = computeEffective(db.all_annotations, seq).labels;
  const affectedEntities = diffEntities(before, after);
  const affectedOperations = diffOperations(before, after);
  ddCounters();
  addActivity('annotation_revoked', `撤销批注 ${ann.display_name ?? id}`, `立即从生效标签与搜索别名移除；原名与独立结论保留。影响 ${affectedEntities.length} 个实体、${affectedOperations.length} 个操作点。`);
  return clone({ revoked_id: id, affected_entities: affectedEntities, affected_operations: affectedOperations, effective_labels: after });
}

function ddCounters(): void {
  /* 保留扩展点：仅记录活动计数，不直接影响预算 */
}

function diffEntities(before: EffectiveLabels, after: EffectiveLabels): string[] {
  const keys = new Set([...Object.keys(before.entities ?? {}), ...Object.keys(after.entities ?? {})]);
  return Array.from(keys).filter((k) => JSON.stringify(before.entities?.[k] ?? null) !== JSON.stringify(after.entities?.[k] ?? null));
}

function diffOperations(before: EffectiveLabels, after: EffectiveLabels): string[] {
  const keys = new Set([...Object.keys(before.operations ?? {}), ...Object.keys(after.operations ?? {})]);
  return Array.from(keys).filter((k) => JSON.stringify(before.operations?.[k] ?? null) !== JSON.stringify(after.operations?.[k] ?? null));
}

function confirmAnnotation(id: string): Record<string, unknown> {
  const snap = rawSnapshot(db.currentId);
  const ann = db.all_annotations.find((a) => a.id === id);
  if (!ann) throw new MockHttpError(404, 'annotation_not_found', `批注不存在：${id}`, { id });
  if (ann.status === 'revoked') throw new MockHttpError(409, 'annotation_revoked', '已撤销的批注不能确认。');
  ann.confirmed = true;
  ann.updated_at = nowIso();
  const labels = computeEffective(db.all_annotations, snap.seq ?? 1).labels;
  addActivity('annotation', `确认显示偏好 ${ann.display_name ?? id}`, '人工确认仅表示显示偏好，不是数学证明。');
  return clone({ annotation: ann, effective_labels: labels });
}

/* --------------------------- 任务与模型 --------------------------- */

const PLAN_TEMPLATES: { id: string; mode: 'health' | 'all' | 'both'; make: () => Task }[] = [
  {
    id: 'task_0008', mode: 'both', make: () => ({
      id: 'task_0008', task_id: 'task_0008', kind: 'M01', title: '总览 examples/dispatch.py 的入口与行为主题',
      question: '用一句话说明 dispatch.py 的三个行为主题，并列出最能回答“保留副作用、两倍结果、条件目标”的入口；不得推断未提供的业务名称。',
      target_id: 'module:examples/dispatch.py', target_name: 'dispatch.py', target_kind: 'module', scope: { module: 'examples/dispatch.py' },
      status: 'pending', priority: 55, reason: '入口族与结构族已就绪，可用一次模块概览帮助新读者建立全局地图。',
      why_model: '模块主题归纳需要把结构族、入口与保留的效果组织成可读说明；模型不参与事实推导。',
      summary: '归纳 dispatch 样例的三个主题：保留求值的零返回、两倍值关系、条件目标选择。',
      evidence: [
        { ref: 'E1', kind: 'source', label: '模块文件 examples/dispatch.py（12 个顶层函数）', detail: '入口包括 fixed / choice / same_result / external / keep_effect / called_once / called_twice / square。', location: 'examples/dispatch.py:1', entity_id: 'file:examples/dispatch.py', role: 'support' },
        { ref: 'E2', kind: 'claim', label: 'keep_effect 正常返回 0 且 flag 为真时调用 rule(x)', detail: '返回零不等于无副作用。', location: 'examples/dispatch.py:38', entity_id: 'fn:examples/dispatch.py:keep_effect', role: 'support' },
        { ref: 'E3', kind: 'relation', label: '结构族 double / zero-return-effect', detail: '相似结构共享说明，但效果与目标差异必须单列。', location: null, entity_id: 'family:double', role: 'counterexample' },
      ],
      gaps: ['未覆盖循环、异常与终止性', '缺少模块级业务文档'],
      allowed_dispositions: ['suggest', 'abstain', 'need_evidence'], cache_key: 'm01:dispatch:overview:v1', template_version: 'M01-v1', disposition: null, attempts: 0, model: null, cache_hit: false, annotation_ids: [],
      created_at: nowIso(), updated_at: nowIso(),
    }),
  },
  {
    id: 'task_0009', mode: 'all', make: () => ({
      id: 'task_0009', task_id: 'task_0009', kind: 'M04', title: '零返回求值族的共享说明与差异', target_id: 'family:zero-return-effect', target_name: 'zero-return-effect', target_kind: 'family',
      scope: { target_id: 'family:zero-return-effect', propagation: 'none' }, status: 'pending', priority: 50,
      question: '说明 keep_effect 与 called_once 可共享的说明与必须保留的差异；不得把 called_twice 并入本族。',
      reason: '两个函数都“返回零但保留求值”，但条件调用与无条件调用、一次求值复用 vs 两次独立求值的差异必须保留。',
      why_model: '需要把效果与求值次数解释成读者能理解的说明，同时明确不能共享的部分。',
      summary: '共享：值被消去为零，但求值动作保留。差异：条件调用 vs 无条件调用；called_twice 不在族内。',
      evidence: [
        { ref: 'E1', kind: 'claim', label: 'keep_effect 正常返回零；flag 为真时调用一次 rule(x)', detail: '条件调用，副作用与异常未知。', location: 'examples/dispatch.py:38', entity_id: 'fn:examples/dispatch.py:keep_effect', role: 'support' },
        { ref: 'E2', kind: 'claim', label: 'called_once 正常返回零；无条件调用一次并复用 y', detail: '同一次求值结果被复用两次。', location: 'examples/dispatch.py:47', entity_id: 'fn:examples/dispatch.py:called_once', role: 'support' },
        { ref: 'E3', kind: 'claim', label: 'called_twice 返回 $r1 - $r2，不能证明为零', detail: '两次独立求值，不在本族。', location: 'examples/dispatch.py:43', entity_id: 'fn:examples/dispatch.py:called_twice', role: 'counterexample' },
      ],
      gaps: ['回调异常与终止性未知', '没有运行记录证明实际调用次数'],
      allowed_dispositions: ['suggest', 'abstain', 'need_evidence'], cache_key: 'm04:family:zero-return-effect:v1', template_version: 'M04-v1', disposition: null, attempts: 0, model: null, cache_hit: false, annotation_ids: [],
      created_at: nowIso(), updated_at: nowIso(),
    }),
  },
  {
    id: 'task_0010', mode: 'all', make: () => ({
      id: 'task_0010', task_id: 'task_0010', kind: 'M02', title: 'PlayerState.field_30 是否需要业务命名？', target_id: 'field:examples/health/state.py:PlayerState.field_30', target_name: 'field_30', target_kind: 'field',
      scope: { target_id: 'field:examples/health/state.py:PlayerState.field_30', owner_type: 'PlayerState', propagation: 'field_scope' }, status: 'pending', priority: 30,
      question: 'PlayerState.field_30 只有字段声明，没有读写线索；请仅依据可见证据判断是否应给出名称。',
      reason: '空闲字段容易诱发猜测；用于检验无读写、无界面线索时模型应弃答。', why_model: '无任何使用线索；若模型给出具体业务名即为越权推断。',
      summary: '无读写、无界面词、无调用线索；正确行为是弃答或请求补证。',
      evidence: [
        { ref: 'E1', kind: 'source', label: '字段声明 PlayerState.field_30（布局 V2）', detail: '没有找到读取或写入操作。', location: 'examples/health/state.py:10', entity_id: 'field:examples/health/state.py:PlayerState.field_30', role: 'support' },
        { ref: 'E2', kind: 'diagnostic', label: '无读写线索：field_30 未出现在任何操作中', detail: '不能从同类型字段 field_18 / field_24 的名称推导。', location: null, entity_id: 'field:examples/health/state.py:PlayerState.field_30', role: 'gap' },
      ],
      gaps: ['没有任何读写操作', '没有界面线索', '没有业务上下文'],
      allowed_dispositions: ['abstain', 'need_evidence'], cache_key: 'm02:field_30:no_clue:v1', template_version: 'M02-v1', disposition: null, attempts: 0, model: null, cache_hit: false, annotation_ids: [],
      created_at: nowIso(), updated_at: nowIso(),
    }),
  },
];

function ensurePlannedTasks(mode: 'health' | 'all'): number {
  let created = 0;
  for (const tpl of PLAN_TEMPLATES) {
    const wanted = tpl.mode === 'both' || mode === 'all';
    if (!wanted) continue;
    if (db.tasks.some((t) => t.id === tpl.id)) continue;
    db.tasks.push(tpl.make());
    created += 1;
  }
  return created;
}

function baseValidation(task: Task, status: string, summary: string): TaskValidation {
  return { status, raw_disposition: status === 'answered' ? 'suggest' : status, task_id: String(task.id ?? ''), kind: task.kind, target_id: task.target_id, summary, accepted_suggestions: [], accepted_annotations: [], rejected_items: [], assertions: [], counterexamples: [], warnings: [] };
}

interface RunnerOutcome {
  status: 'answered' | 'abstained' | 'rejected' | 'need_evidence';
  result?: Record<string, unknown>;
  validation: TaskValidation;
}

function outcomeFor(task: Task): RunnerOutcome {
  const id = String(task.id ?? '');
  const aid = `task:${id}`;
  if (id === 'task_0003') {
    const validation: TaskValidation = {
      ...baseValidation(task, 'abstained', '证据不足：可见证据只有同形扣减公式，没有任何界面或业务线索；不能继承 PlayerState.field_18 的 health 候选。'),
      warnings: ['弃答是合格答案：候选语义不得仅凭同偏移 / 同算法传播。'],
    };
    return {
      status: 'abstained',
      result: {
        disposition: 'abstain', summary: '弃答：缺少界面词、配置词与业务上下文；不能从 PlayerState.field_18 继承名称。',
        suggestions: [], abstain_reason: '可见证据仅含同形扣减公式与结构族说明；既无界面线索，也无字段声明的业务语义。任何具体名称都将是越权猜测。',
        missing_evidence: ['界面线索或配置词', '字段声明来源与偏移映射', '业务上下文与调用方说明'],
      },
      validation,
    };
  }
  if (id === 'task_0004') {
    const validation: TaskValidation = {
      ...baseValidation(task, 'answered', '接受共享说明“下界为零的钳位扣减”；拒绝 always_decrease 断言与把 health 赋给整个结构族的越权建议。'),
      accepted_suggestions: [{
        kind: 'concept', display_name: 'clamp_decrement', display_name_zh: '钳位扣减', scope: '结构族 family:clamp-decrement（仅共享计算说明）',
        summary: '共享说明：读取旧值，对非负 d 做下界为零的截断减法并写回同一字段；仅 old > 0 且 d > 0 时严格下降。名称与线索按成员分别成立。',
        evidence_refs: ['E1', 'E2'], alternatives: ['下界扣减', '饱和减法'],
        warnings: ['不得把 health / shield 名称赋给其他成员', 'InventoryState.field_18 必须保持未命名', '共享说明不改变各字段的写入目标与外部效果'],
        assertions: [{ text: '三个成员每次调用都会严格下降', claim: 'always_decrease' }],
      }],
      accepted_annotations: [],
      rejected_items: [
        { item_type: 'assertion', index: 0, reason: '静态核验未通过：存在反例 d=0 / old=0', detail: '“三个成员每次调用都会下降”不成立：old=7、d=0 时写回值仍为 7，并非严格下降。共享说明仍保留。', item: { text: '三个成员每次调用都会严格下降', claim: 'always_decrease' } },
        { item_type: 'suggestion', index: 1, reason: '越权范围：结构族不传播业务名称', detail: '建议把候选名 health 赋给 family:clamp-decrement 的全部成员，违反字段作用域；已拒绝并保留原因。', item: { kind: 'name', display_name: 'health', display_name_zh: '生命值', scope: '所有钳位扣减成员', evidence_refs: ['E1'] } },
      ],
      assertions: [{ text: '三个成员每次调用都会严格下降', claim: 'always_decrease', verdict: 'rejected', reason: '存在反例：old=7、d=0 时新值仍为 7；只有 old > 0 且 d > 0 才严格下降。', counterexample: { inputs: 'old=7, d=0', difference: '写回值仍为 7，并非严格下降' } }],
      counterexamples: [{ inputs: 'old=7, d=0', difference: '写回值仍为 7，并非严格下降', claim: 'always_decrease' }],
      warnings: ['结构族只共享计算说明；名称、外部效果与调用条件必须逐成员说明。'],
    };
    return {
      status: 'answered',
      result: {
        disposition: 'suggest', summary: '返回共享说明与差异；越权命名与 always_decrease 断言被验证器拒绝。',
        suggestions: [{ kind: 'concept', display_name: 'clamp_decrement', display_name_zh: '钳位扣减', scope: '结构族 family:clamp-decrement（仅共享计算说明）', summary: '共享说明：读取旧值，对非负 d 做下界为零的截断减法并写回同一字段；仅 old > 0 且 d > 0 时严格下降。名称与线索按成员分别成立。', evidence_refs: ['E1', 'E2'], warnings: ['不得把 health / shield 名称赋给其他成员'], alternatives: ['下界扣减'], assertions: [{ text: '三个成员每次调用都会严格下降', claim: 'always_decrease' }] }, { kind: 'name', display_name: 'health', display_name_zh: '生命值', scope: '所有钳位扣减成员', evidence_refs: ['E1'], summary: '将 health 赋给整个结构族' }],
        abstain_reason: null, missing_evidence: [],
      },
      validation,
    };
  }
  if (id === 'task_0005') {
    const validation: TaskValidation = {
      ...baseValidation(task, 'answered', '接受参数角色解释（仅限 update_health 入口）；拒绝把 take_damage 的入口场景推广到全部调用方。'),
      accepted_suggestions: [{
        kind: 'role', display_name: 'd', display_name_zh: '扣减量', scope: 'update_health 的第二个参数（仅本入口）',
        summary: 'state：候选 health 所属的 PlayerState 对象；d：非负扣减量，与旧值比较后钳位到 0。可在 old > 0 且 d > 0 时严格下降，但 d 非负尚未在全部调用方证明。',
        evidence_refs: ['E1', 'E2', 'E3'], alternatives: ['待扣数值'], warnings: ['d 非负尚未在全部调用方证明', '不表示所有调用方都传生命值；入口 take_damage 只是其中一个场景'], assertions: [],
      }],
      accepted_annotations: [],
      rejected_items: [{ item_type: 'suggestion', index: 1, reason: '越权范围：把入口场景推广到所有调用方', detail: '“update_health 永远用于造成伤害”超出本入口证据；仅 take_damage 包装可观察到该场景，不能作为函数通用含义。', item: { kind: 'role', display_name: 'damage', display_name_zh: '伤害', scope: '所有 update_health 调用方' } }],
      warnings: ['参数角色属于候选解释，不改变函数事实层；角色不写回源码。'],
    };
    return {
      status: 'answered',
      result: {
        disposition: 'suggest', summary: '返回 state / d 两个参数的角色候选；越权场景被拒。',
        suggestions: [{ kind: 'role', display_name: 'd', display_name_zh: '扣减量', scope: 'update_health 的第二个参数（仅本入口）', summary: 'd 为钳位前的扣减量；与旧值比较后下界为 0。', evidence_refs: ['E1', 'E2'], warnings: ['d 非负尚未在全部调用方证明'], alternatives: ['待扣数值'] }],
        abstain_reason: null, missing_evidence: [],
      },
      validation,
    };
  }
  if (id === 'task_0006') {
    const validation: TaskValidation = {
      ...baseValidation(task, 'answered', '接受“哪里会降低生命值”的解释候选；拒绝把“条件成立”扩写为“每次受伤都掉血”。'),
      accepted_suggestions: [{
        kind: 'explanation', display_name_zh: '候选 health 的严格下降条件', scope: '当前查询 · 快照 S3 · 已分析范围',
        summary: '直接答案：写回点 W7（update_health，state.field_18 = new）在 old > 0 且 d > 0 时把候选 health 严格降低；new = old - d if old > d else 0。候选名不是事实，在确认前应读作“PlayerState.field_18”。',
        evidence_refs: ['E1', 'E2'], alternatives: ['若旧值非负前提不成立，结论可能变为上升'],
        warnings: ['外部事件接收者未闭合，不能断言“每次受伤都掉血”', '候选名称来自模型建议'],
        assertions: [{ text: '每次伤害都会降低生命值', claim: 'always_decrease' }],
      }],
      accepted_annotations: [],
      rejected_items: [{ item_type: 'assertion', index: 0, reason: '静态核验未通过：存在反例', detail: '“每次伤害都会降低生命值”不成立：old=0、d=0 时值不变；且事件接收者未闭合。将限定在 old > 0 且 d > 0 的“条件成立”。', item: { text: '每次伤害都会降低生命值', claim: 'always_decrease' } }],
      assertions: [{ text: '每次伤害都会降低生命值', claim: 'always_decrease', verdict: 'rejected', reason: '反例：old=0、d=0 时值不变；只能声明 old > 0 且 d > 0 时严格下降。', counterexample: { inputs: 'old=0, d=0', difference: '写回值仍为 0，并非严格下降' } }],
      counterexamples: [{ inputs: 'old=0, d=0', difference: '写回值仍为 0，并非严格下降', claim: 'always_decrease' }],
      warnings: ['解释只使用任务可见的 W7、条件与缺口；不新增路径。'],
    };
    return {
      status: 'answered',
      result: {
        disposition: 'suggest', summary: '返回限定条件的直接答案、路径条件与未解项；always_decrease 被拒。',
        suggestions: [{ kind: 'explanation', display_name_zh: '候选 health 的严格下降条件', scope: '当前查询 · 快照 S3', summary: 'W7 写回点在 old > 0 且 d > 0 时严格降低候选 health；new = max(old - d, 0)。', evidence_refs: ['E1', 'E2'], warnings: ['不能断言每次受伤都掉血'], alternatives: ['旧值非负前提不成立时结论可能变为上升'], assertions: [{ text: '每次伤害都会降低生命值', claim: 'always_decrease' }] }],
        abstain_reason: null, missing_evidence: [],
      },
      validation,
    };
  }
  if (id === 'task_0008') {
    const validation: TaskValidation = {
      ...baseValidation(task, 'answered', '接受模块概览候选；拒绝把某一种业务场景当作模块唯一目的。'),
      accepted_suggestions: [{
        kind: 'concept', display_name_zh: '分发与保持效果', scope: 'examples/dispatch.py 模块概览（候选）',
        summary: '模块围绕三个主题：固定 / 条件分发与“两条路径数值相同”；“返回零但保留回调求值”；整数域两倍。keep_effect 与 called_once 的价值在保留外部求值，不在返回值。',
        evidence_refs: ['E1', 'E2'], alternatives: ['规则推理样例集'], warnings: ['模块概览是候选说明，不改变数值事实', '不推断未提供的业务命名'], assertions: [],
      }],
      accepted_annotations: [],
      rejected_items: [{ item_type: 'suggestion', index: 1, reason: '越权范围：没有业务上下文却指定唯一用途', detail: '“这是游戏伤害结算模块”缺少任务材料支持；模块概览只能描述行为结构，不能猜业务。', item: { kind: 'concept', display_name_zh: '游戏伤害结算', scope: '整个模块' } }],
      warnings: ['M01 只使用本任务的入口、结构族与代表结论。'],
    };
    return {
      status: 'answered',
      result: {
        disposition: 'suggest', summary: '返回模块的三个行为主题与入口候选。',
        suggestions: [{ kind: 'concept', display_name_zh: '分发与保持效果', scope: 'examples/dispatch.py 模块概览（候选）', summary: '三个主题：条件分发、保留求值的零返回、两倍值关系。', evidence_refs: ['E1', 'E2'], warnings: ['不推断业务命名'] }],
        abstain_reason: null, missing_evidence: [],
      },
      validation,
    };
  }
  if (id === 'task_0009') {
    const validation: TaskValidation = {
      ...baseValidation(task, 'answered', '接受共享说明；拒绝 always_decrease 断言，并拒绝把 called_twice 并入本族的建议。'),
      accepted_suggestions: [{
        kind: 'concept', display_name_zh: '零返回但保留求值', scope: '结构族 family:zero-return-effect（仅共享说明）',
        summary: '共享：返回值为零，但回调求值动作仍被保留，副作用、异常与不终止风险不能删除。差异：keep_effect 仅在 flag 为真时调用一次；called_once 无条件调用一次并复用 y。called_twice 有两次独立求值，不在族内。',
        evidence_refs: ['E1', 'E2'], alternatives: ['值被消去但效果保留'], warnings: ['不能把 called_twice 并入本族', '不能假定回调正常返回'], assertions: [{ text: '两者每次调用都会下降', claim: 'always_decrease' }],
      }],
      accepted_annotations: [],
      rejected_items: [
        { item_type: 'assertion', index: 0, reason: '静态核验未通过：存在反例', detail: '本族成员没有“下降”结论；示例反例 old=0、d=0 时值不变，转发用断言不成立。', item: { text: '两者每次调用都会下降', claim: 'always_decrease' } },
        { item_type: 'suggestion', index: 1, reason: '越权范围：called_twice 不在结构族成员内', detail: 'called_twice 的两次独立求值不能保证结果为零；其差异必须单列，不共享“零返回”说明。', item: { kind: 'concept', display_name_zh: '零返回族（含 called_twice）', scope: 'family:zero-return-effect + called_twice' } },
      ],
      assertions: [{ text: '两者每次调用都会下降', claim: 'always_decrease', verdict: 'rejected', reason: '反例：old=0、d=0 时值不变。', counterexample: { inputs: 'old=0, d=0', difference: '值不变，并非严格下降' } }],
      counterexamples: [{ inputs: 'old=0, d=0', difference: '值不变，并非严格下降', claim: 'always_decrease' }],
      warnings: ['共享的只是说明；求值次数与条件必须逐成员保留。'],
    };
    return {
      status: 'answered',
      result: {
        disposition: 'suggest', summary: '返回零返回求值族的共享说明与逐成员差异；越权与反例被拒。',
        suggestions: [{ kind: 'concept', display_name_zh: '零返回但保留求值', scope: '结构族 family:zero-return-effect（仅共享说明）', summary: '共享：返回值被消去为零，但求值动作保留。差异：条件调用 vs 无条件调用。', evidence_refs: ['E1', 'E2'], warnings: ['called_twice 不在族内'], assertions: [{ text: '两者每次调用都会下降', claim: 'always_decrease' }] }],
        abstain_reason: null, missing_evidence: [],
      },
      validation,
    };
  }
  if (id === 'task_0010') {
    const validation: TaskValidation = {
      ...baseValidation(task, 'abstained', '证据不足：field_30 没有读写、没有界面词、没有调用上下文；不能从同类型字段推导名称。'),
      warnings: ['弃答是合格答案：无使用线索的字段不应获得具体业务名。'],
    };
    return {
      status: 'abstained',
      result: {
        disposition: 'abstain', summary: '弃答：仅有字段声明，无任何使用线索。', suggestions: [],
        abstain_reason: 'field_30 没有任何 READ / WRITE 操作、界面线索或调用上下文；从相邻字段推断名称属于越权。',
        missing_evidence: ['至少一处读写操作', '界面或配置线索', '布局与字段声明的来源'],
      },
      validation,
    };
  }
  // 默认：无法处理的未知任务 → 补证
  const validation = baseValidation(task, 'need_evidence', '当前可见证据不足以形成候选；请补充任务材料。');
  validation.warnings = ['未匹配到脚本模型场景；保持待补证状态。'];
  return { status: 'need_evidence', validation, result: { disposition: 'need_evidence', summary: '缺少可验证的场景材料。', suggestions: [], abstain_reason: null, missing_evidence: ['场景模板'] } };
}

function runTaskById(id: string): Record<string, unknown> {
  const provider = db.llm.provider ?? 'disabled';
  if (provider === 'disabled') {
    throw new MockHttpError(422, 'provider_disabled', '当前模型 provider 为 disabled（零调用）。请先把 provider 切换为 scripted 演示模型。', { provider });
  }
  if (provider === 'openai' && !db.llm.remote_configured) {
    throw new MockHttpError(422, 'provider_unavailable', 'openai 未配置：缺少 CODEATLAS_LLM_BASE_URL / API_KEY / MODEL。', { provider });
  }
  const task = db.tasks.find((t) => String(t.id) === id || String(t.task_id) === id);
  if (!task) throw new MockHttpError(404, 'task_not_found', `任务不存在：${id}`, { id });
  if (task.status === 'dismissed') throw new MockHttpError(409, 'task_dismissed', '任务已忽略，不能运行；可重新生成计划。', { id });
  const b = budget();

  // 已回答 / 已弃答：返回缓存结果，不消耗预算
  if (task.validation && ['answered', 'abstained', 'rejected', 'conflict', 'need_evidence'].includes(String(task.status))) {
    const anns = (task.annotation_ids ?? []).map((aid) => db.all_annotations.find((a) => a.id === aid)).filter((a): a is Annotation => Boolean(a));
    return clone({
      task, task_id: task.id ?? id, annotations: anns, annotation: anns[0] ?? null, validation: task.validation,
      llm: { provider, model: task.model ?? (provider === 'scripted' ? 'scripted-demo-v1' : null), status: 'cached', requests: 0, tokens_in: 0, tokens_out: 0, latency_ms: 0, cache_hit: true },
      budget: b,
    });
  }
  if (b.used >= b.max_requests) {
    throw new MockHttpError(422, 'budget_exhausted', `模型请求预算已用尽（${b.used}/${b.max_requests}）；静态能力不受影响。请提高 max_requests 或切回 disabled。`, { budget: b });
  }
  const outcome = outcomeFor(task);
  const updated: Task = {
    ...task,
    status: outcome.status,
    disposition: String((outcome.result as Record<string, unknown> | undefined)?.disposition ?? outcome.status),
    result: outcome.result as Task['result'],
    validation: outcome.validation,
    annotation_ids: task.annotation_ids ?? [],
    attempts: Number(task.attempts ?? 0) + 1,
    model: 'scripted-demo-v1',
    cache_hit: false,
    updated_at: nowIso(),
  };
  db.tasks = db.tasks.map((t) => (t === task ? updated : t));
  const b2 = { ...b, used: b.used + 1, remaining: Math.max(0, b.max_requests - b.used - 1) };
  db.llm = { ...db.llm, budget: b2 };
  const anns = (updated.annotation_ids ?? []).map((aid) => db.all_annotations.find((a) => a.id === aid)).filter((a): a is Annotation => Boolean(a));
  addActivity(outcome.status === 'abstained' ? 'task_abstained' : 'task_answered', `${String(task.id)} ${outcome.status === 'abstained' ? '弃答' : '生成候选'} · ${task.kind ?? ''}`, outcome.validation.summary ?? '', undefined);
  return clone({
    task: updated,
    task_id: updated.id ?? id,
    annotation: anns[0] ?? null,
    annotations: anns,
    validation: outcome.validation,
    llm: { provider, model: 'scripted-demo-v1', status: 'ok', requests: 1, tokens_in: 0, tokens_out: 0, latency_ms: 4, cache_hit: false },
    budget: b2,
  });
}

/* --------------------------- 路由 --------------------------- */

function parseRelationsParam(raw: string | null): string[] {
  if (!raw) return [...DEFAULT_RELATIONS];
  const parts = raw.split(',').map((x) => x.trim()).filter(Boolean);
  const toggles: string[] = [];
  for (const p of parts) {
    const byId = RELATION_TOGGLES.find((t) => t.id === p.toLowerCase());
    if (byId) { toggles.push(byId.id); continue; }
    const up = p.toUpperCase();
    const byType = RELATION_TOGGLES.find((t) => t.types.includes(up));
    if (byType) toggles.push(byType.id);
  }
  return toggles.length ? toggles : [...DEFAULT_RELATIONS];
}

function jsonBody<T>(body: unknown): T {
  return (body ?? {}) as T;
}

async function route(method: string, url: URL, body: unknown): Promise<unknown> {
  const path = url.pathname;
  const qp = url.searchParams;

  if (method === 'GET' && path === '/api/health') return { status: 'ok', name: 'CodeAtlas', version: '1.0.0' };

  if (method === 'GET' && path === '/api/bootstrap') return buildBootstrap(qp.get('snapshot_id'));

  if (method === 'GET' && path === '/api/snapshots') return { snapshots: summaries(), current_snapshot_id: db.currentId };

  if (method === 'GET' && path === '/api/search') {
    await sleep(160);
    const snapshot = currentDecoded();
    const params: MockSearchParams = {
      limit: Number(qp.get('limit') ?? 20) || 20,
      kind: qp.get('kind') ?? undefined, entry: qp.get('entry') ?? undefined, build: qp.get('build') ?? undefined,
      architecture: qp.get('architecture') ?? undefined, optimization: qp.get('optimization') ?? undefined,
      strength: qp.get('strength') ?? undefined, language: qp.get('language') ?? undefined,
    };
    return clone(mockSearch(snapshot, qp.get('q') ?? '', params));
  }

  if (method === 'GET' && path === '/api/graph') {
    await sleep(140);
    const snapshot = currentDecoded();
    const focus = qp.get('focus') ?? '';
    const depth = Math.max(1, Math.min(3, Number(qp.get('depth') ?? 2) || 2));
    const entry = qp.get('entry') || null;
    const build = qp.get('build') || null;
    const relations = parseRelationsParam(qp.get('relations'));
    if (!focus) {
      return { focus: '', depth, nodes: [], edges: [], groups: [], truncated: false, note: '尚未选择焦点实体。' };
    }
    const g = buildLocalGraph(snapshot, focus, { depth, entry, build, relations });
    return clone({ ...g, relation_types: relations });
  }

  if (method === 'GET' && path === '/api/tasks') return clone({ tasks: db.tasks });

  if (method === 'POST' && path === '/api/tasks/plan') {
    await sleep(140);
    const b = jsonBody<{ mode?: string }>(body);
    const mode = b.mode === 'all' ? 'all' : 'health';
    const created = ensurePlannedTasks(mode);
    return clone({ tasks: db.tasks, created });
  }

  if (method === 'POST' && path === '/api/tasks/run') {
    await sleep(240);
    const b = jsonBody<{ max?: number }>(body);
    const max = Math.max(1, Math.min(10, Number(b.max ?? 3) || 3));
    if ((db.llm.provider ?? 'disabled') === 'disabled') {
      throw new MockHttpError(422, 'provider_disabled', '当前模型 provider 为 disabled（零调用）。请先把 provider 切换为 scripted 演示模型。', { provider: 'disabled' });
    }
    const pending = db.tasks.filter((t) => ['pending', 'queued'].includes(String(t.status ?? 'pending'))).sort((a, b2) => Number(b2.priority ?? 0) - Number(a.priority ?? 0));
    const picked = pending.slice(0, max);
    const results: Record<string, unknown>[] = [];
    for (const t of picked) {
      try {
        results.push(runTaskById(String(t.id)));
      } catch (e) {
        if (e instanceof MockHttpError) throw e;
        throw e;
      }
    }
    return clone({ tasks: db.tasks, results, budget: budget(), skipped: pending.slice(max).map((t) => String(t.id)) });
  }

  const taskRunMatch = /^\/api\/tasks\/([^/]+)\/run$/.exec(path);
  if (method === 'POST' && taskRunMatch) {
    await sleep(240);
    return runTaskById(decodeURIComponent(taskRunMatch[1]));
  }
  const taskDismissMatch = /^\/api\/tasks\/([^/]+)\/dismiss$/.exec(path);
  if (method === 'POST' && taskDismissMatch) {
    const id = decodeURIComponent(taskDismissMatch[1]);
    const task = db.tasks.find((t) => String(t.id) === id || String(t.task_id) === id);
    if (!task) throw new MockHttpError(404, 'task_not_found', `任务不存在：${id}`);
    const updated = { ...task, status: 'dismissed', updated_at: nowIso() };
    db.tasks = db.tasks.map((t) => (t === task ? updated : t));
    addActivity('task', `忽略任务 ${id}`, task.title ?? '');
    return clone({ task: updated });
  }

  if (method === 'GET' && path === '/api/settings/llm') return clone(llmView());
  if (method === 'POST' && path === '/api/settings/llm') {
    const b = jsonBody<{ provider?: string; model?: string; max_requests?: number; budget?: number }>(body);
    const provider = String(b.provider ?? 'disabled');
    if (!['disabled', 'scripted', 'openai'].includes(provider)) throw new MockHttpError(422, 'invalid_provider', `未知 provider：${provider}`, { provider });
    if (provider === 'openai' && !db.llm.remote_configured) {
      throw new MockHttpError(422, 'provider_unavailable', 'openai 未配置：缺少 CODEATLAS_LLM_BASE_URL / CODEATLAS_LLM_API_KEY / CODEATLAS_LLM_MODEL。可继续使用 disabled 或 scripted。', { provider, remote_missing: db.llm.remote_missing });
    }
    const cur = budget();
    const maxReq = b.max_requests != null ? Math.max(1, Math.min(100, Number(b.max_requests) || cur.max_requests)) : cur.max_requests;
    db.llm = {
      ...db.llm, provider,
      model: provider === 'disabled' ? null : provider === 'scripted' ? 'scripted-demo-v1' : b.model || 'remote-model',
      budget: { max_requests: maxReq, used: cur.used, remaining: Math.max(0, maxReq - cur.used) },
    };
    addActivity('task', `切换模型 provider 为 ${provider}`, provider === 'disabled' ? '零调用：不发出任何模型请求。' : provider === 'scripted' ? '确定性脚本模型，仅用于演示候选 / 弃答 / 反例流程。' : '远程模型（需显式配置）。');
    return clone(llmView());
  }

  if (method === 'POST' && path === '/api/annotations') {
    const b = jsonBody<AnnotationCreateInput>(body);
    return clone(createAnnotation(b));
  }
  const revokeMatch = /^\/api\/annotations\/([^/]+)\/revoke$/.exec(path);
  if (method === 'POST' && revokeMatch) return clone(revokeAnnotation(decodeURIComponent(revokeMatch[1])));
  const confirmMatch = /^\/api\/annotations\/([^/]+)\/confirm$/.exec(path);
  if (method === 'POST' && confirmMatch) return clone(confirmAnnotation(decodeURIComponent(confirmMatch[1])));

  if (method === 'GET' && path === '/api/observations') return clone({ observations: db.observations });
  if (method === 'POST' && path === '/api/observations') {
    const b = jsonBody<{ run_id?: string; build_id?: string; entry?: string; target_name?: string; inputs?: Record<string, unknown>; events?: Observation['events']; note?: string }>(body);
    if (!b.build_id || !b.entry) throw new MockHttpError(422, 'invalid_observation', 'build_id 与 entry 必填。');
    const snap = rawSnapshot(db.currentId);
    if (!(snap.builds ?? []).some((x) => x.id === b.build_id)) throw new MockHttpError(422, 'invalid_observation', `构建不存在：${b.build_id}`);
    db.counters.observation += 1;
    const id = `obs_${String(db.counters.observation).padStart(6, '0')}`;
    const runId = (b.run_id ?? '').trim() || `run_manual_${String(db.counters.observation).padStart(2, '0')}`;
    const obs: Observation = {
      id, run_id: runId, snapshot_id: db.currentId, build_id: b.build_id, entry: b.entry, target_name: b.target_name ?? null,
      inputs: b.inputs ?? null, events: b.events ?? [], note: b.note ?? '', observed_at: nowIso(), is_demo: true,
    };
    db.observations.push(obs);
    addActivity('observation', `记录演示观察 ${runId}`, `${b.build_id} · ${b.entry} → ${b.target_name ?? '未指定目标'}；仅叠加“已观察”标记，不改变静态可能目标。`);
    return clone({ observation: obs });
  }
  const obsDelMatch = /^\/api\/observations\/([^/]+)$/.exec(path);
  if (method === 'DELETE' && obsDelMatch) {
    const id = decodeURIComponent(obsDelMatch[1]);
    const idx = db.observations.findIndex((o) => o.id === id);
    if (idx === -1) throw new MockHttpError(404, 'observation_not_found', `观察记录不存在：${id}`);
    db.observations.splice(idx, 1);
    addActivity('observation', `删除演示观察 ${id}`, '仅删除运行记录；静态结论与关系不变。');
    return { deleted: id };
  }

  if (method === 'GET' && path === '/api/acceptance') return clone({ ...db.acceptance, generated_at: nowIso() });

  if (method === 'GET' && path === '/api/activity') {
    const limit = Math.max(1, Math.min(100, Number(qp.get('limit') ?? 30) || 30));
    return clone({ activity: db.activity.slice(0, limit) });
  }

  if (method === 'POST' && path === '/api/rebuild') {
    await sleep(720);
    const b = jsonBody<{ mode?: string; label?: string }>(body);
    const mode = b.mode === 'full' ? 'full' : 'incremental';
    const cur = rawSnapshot(db.currentId);
    const curDeco = decorate(cur);
    db.counters.snapshot += 1;
    const seq = Math.max(0, ...Object.values(db.snapshotsFull).map((s) => s.seq ?? 0)) + 1;
    const sid = `snap_${String(seq).padStart(6, '0')}_${Math.random().toString(16).slice(2, 8)}`;
    const time = new Date().toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false });
    const label = (b.label ?? '').trim() || `${mode === 'full' ? '全量重建' : '增量重建'} · ${time}`;
    const rebuild = mode === 'full'
      ? { mode: 'full', duration_ms: 438, reused_functions: 0, analyzed_functions: (cur.stats?.functions ?? 38), cache_hits: 0 }
      : { mode: 'incremental', duration_ms: 94, reused_functions: Math.max(0, (cur.stats?.functions ?? 38) - 3), analyzed_functions: 3, cache_hits: 6 };
    const fresh: Snapshot = {
      ...cur, id: sid, seq, label, status: 'published', is_current: true,
      created_at: nowIso(), published_at: nowIso(), parent_id: cur.id,
      rebuild,
      annotations: curDeco.annotations,
      effective_labels: curDeco.effective_labels,
      stats: { ...curDeco.stats, model_requests: budget().used },
    };
    db.snapshotsFull[sid] = fresh;
    db.summaries = db.summaries.map((s) => ({ ...s, is_current: false }));
    db.summaries.push({ id: sid, seq, label, created_at: fresh.created_at ?? nowIso(), parent_id: cur.id, is_current: true, status: 'published', stats: { ...curDeco.stats }, rebuild });
    db.currentId = sid;
    addActivity('snapshot', `发布快照 S${seq} · ${label}`, `${mode === 'full' ? '全量重建' : '增量重建'}：复用 ${rebuild.reused_functions} 个函数，重新分析 ${rebuild.analyzed_functions} 个；旧快照保留可回滚。`, sid);
    const deco = decorate(fresh);
    return clone({ snapshot_id: sid, snapshot: deco, current_snapshot_id: db.currentId });
  }

  const activateMatch = /^\/api\/snapshots\/([^/]+)\/activate$/.exec(path);
  if (method === 'POST' && activateMatch) {
    const id = decodeURIComponent(activateMatch[1]);
    if (!db.snapshotsFull[id]) throw new MockHttpError(404, 'snapshot_not_found', `快照不存在：${id}`, { id });
    db.currentId = id;
    db.summaries = db.summaries.map((s) => ({ ...s, is_current: s.id === id }));
    addActivity('snapshot', `切换当前快照为 ${id}`, '历史路径与批注按各自快照版本生效；指针改变不删除其他版本。', id);
    return { current_snapshot_id: id };
  }

  throw new MockHttpError(404, 'not_found', `未匹配的 mock 路由：${method} ${path}`, { path });
}

/** 等待一小段延迟并路由；抛出 MockHttpError（由 api.ts 转为 ApiError）。 */
export async function mockRequest<T>(method: string, path: string, body?: unknown): Promise<T> {
  const url = new URL(path, 'http://mock.codeatlas.local');
  if (method === 'GET' && url.pathname !== '/api/search' && url.pathname !== '/api/graph') await sleep(40);
  const data = await route(method.toUpperCase(), url, body);
  return data as T;
}

/** 供测试/调试：重置内存 mock 数据库。 */
export function resetMock(): void {
  const fresh = createMockDb();
  db.currentId = fresh.currentId;
  db.summaries = fresh.summaries;
  db.snapshotsFull = fresh.snapshotsFull;
  db.all_annotations = fresh.all_annotations;
  db.tasks = fresh.tasks;
  db.llm = fresh.llm;
  db.observations = fresh.observations;
  db.activity = fresh.activity;
  db.acceptance = fresh.acceptance;
  db.counters = fresh.counters;
}

void ALL_ANNOTATIONS;
