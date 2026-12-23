import type {
  Acceptance,
  AcceptanceItem,
  Annotation,
  Bootstrap,
  LlmProviderInfo,
  LlmRequestLog,
  LlmSettings,
  Task,
  TaskValidation,
  TaskValidationSuggestion,
} from '../types';
import {
  evidenceLocationText,
  evidenceToText,
  priorityInfo,
  taskKindLabel,
  taskStatusMeta,
  TASK_STATUS_META,
  type Tone,
} from './format';

/* ------------------------------------------------------------------ */
/*  LLM 设置                                                           */
/* ------------------------------------------------------------------ */

export interface NormalizedProvider {
  id: string;
  label: string;
  available: boolean;
  reason?: string;
}

const PROVIDER_LABELS: Record<string, string> = {
  disabled: '禁用（零调用）',
  scripted: '脚本模型（确定性演示）',
  openai: 'OpenAI 兼容（远程）',
};

export interface NormalizedBudget {
  max: number;
  used: number;
  remaining: number;
  tokensIn: number;
  tokensOut: number;
}

export interface NormalizedLlm {
  provider: string;
  model: string | null;
  providers: NormalizedProvider[];
  remoteConfigured: boolean;
  remoteMissing: string[];
  budget: NormalizedBudget;
  requests: LlmRequestLog[];
  raw: LlmSettings;
}

function availableProviderList(llm: LlmSettings | null | undefined, remoteConfigured: boolean): NormalizedProvider[] {
  const raw = llm?.available_providers ?? [];
  const map = new Map<string, LlmProviderInfo | string>();
  for (const item of raw) {
    if (typeof item === 'string') map.set(item, item);
    else if (item && typeof item === 'object') {
      const id = String(item.id ?? item.name ?? '');
      if (id) map.set(id, item);
    }
  }
  const ids = Array.from(new Set(['disabled', 'scripted', 'openai', ...map.keys()]));
  return ids
    .filter((id) => ['disabled', 'scripted', 'openai'].includes(id) || map.has(id))
    .map((id) => {
      const meta = map.get(id);
      const obj = typeof meta === 'object' && meta ? (meta as LlmProviderInfo) : null;
      let available = obj?.available ?? obj?.configured ?? true;
      let reason: string | undefined;
      if (id === 'disabled') {
        available = true;
        reason = '不发起任何模型请求';
      } else if (id === 'scripted') {
        available = obj?.available ?? true;
        reason = '确定性脚本回包，用于验收候选 / 弃答 / 反例流程';
      } else if (id === 'openai') {
        if (!remoteConfigured || !map.has('openai')) {
          available = false;
          reason = '未配置远程服务：缺少环境变量';
        } else {
          available = obj?.available ?? true;
          reason = '经配置允许后才会发送任务范围内材料';
        }
      }
      return { id, label: obj?.label ?? obj?.name ?? PROVIDER_LABELS[id] ?? id, available, reason };
    });
}

export function normalizeLlm(llmInput: LlmSettings | null | undefined): NormalizedLlm {
  const llm = llmInput ?? {};
  const remoteConfigured = Boolean(llm.remote_configured);
  const providers = availableProviderList(llm, remoteConfigured);
  const b = llm.budget;
  let budget: NormalizedBudget = { max: 20, used: 0, remaining: 20, tokensIn: 0, tokensOut: 0 };
  if (typeof b === 'number') {
    budget = { max: b, used: 0, remaining: b, tokensIn: 0, tokensOut: 0 };
  } else if (b && typeof b === 'object') {
    const rec = b as Record<string, unknown>;
    const max = Number(rec.max_requests ?? rec.limit ?? rec.max ?? 20) || 20;
    const used = Number(rec.used ?? rec.used_requests ?? rec.requests ?? 0) || 0;
    const remaining = rec.remaining != null ? Number(rec.remaining) : Math.max(0, max - used);
    budget = {
      max,
      used,
      remaining: Number.isFinite(remaining) ? remaining : Math.max(0, max - used),
      tokensIn: Number(rec.tokens_in ?? rec.tokensIn ?? 0) || 0,
      tokensOut: Number(rec.tokens_out ?? rec.tokensOut ?? 0) || 0,
    };
  }
  const rawReq = (llm.requests ?? llm.request_log ?? llm.log ?? []) as unknown;
  const requests = Array.isArray(rawReq) ? (rawReq as LlmRequestLog[]) : [];
  const remoteMissing = Array.isArray(llm.remote_missing)
    ? (llm.remote_missing as unknown[]).map(String)
    : ['CODEATLAS_LLM_BASE_URL', 'CODEATLAS_LLM_API_KEY', 'CODEATLAS_LLM_MODEL'];
  return {
    provider: String(llm.provider ?? 'disabled'),
    model: (llm.model as string | null | undefined) ?? null,
    providers,
    remoteConfigured,
    remoteMissing,
    budget,
    requests,
    raw: llm,
  };
}

/* ------------------------------------------------------------------ */
/*  任务                                                               */
/* ------------------------------------------------------------------ */

export interface NormalizedTaskEvidence {
  ref: string;
  kind: string;
  label: string;
  detail: string;
  location: string;
  role?: string;
}

export interface NormalizedTask {
  id: string;
  raw: Task;
  kind: string;
  kindLabel: string;
  title: string;
  question: string;
  targetId: string;
  targetName: string;
  targetKind: string;
  status: string;
  statusLabel: string;
  statusTone: Tone;
  statusHint: string;
  priorityValue: number;
  priorityLabel: 'high' | 'mid' | 'low';
  priorityText: string;
  why: string;
  reason: string;
  summary: string;
  scope: Record<string, unknown> | null;
  evidence: NormalizedTaskEvidence[];
  gaps: string[];
  validation: TaskValidation | null;
  disposition: string | null;
  annotations: Annotation[];
  attempts: number;
  model: string | null;
  cacheHit: boolean;
  createdAt: string;
  updatedAt: string;
  allowedDispositions: string[];
}

const PRIORITY_EXACT: Record<string, 'high' | 'mid' | 'low'> = { high: 'high', mid: 'mid', low: 'low', urgent: 'high' };
const PRIORITY_TEXT: Record<'high' | 'mid' | 'low', string> = { high: '高优先', mid: '中优先', low: '低优先' };

function normalizeTaskPriority(raw: unknown): { level: 'high' | 'mid' | 'low'; value: number } {
  let level: 'high' | 'mid' | 'low' = 'low';
  let value = 0;
  if (typeof raw === 'number' && Number.isFinite(raw)) {
    value = raw;
    level = raw >= 70 ? 'high' : raw >= 40 ? 'mid' : 'low';
  } else if (typeof raw === 'string') {
    const s = raw.trim().toLowerCase();
    if (s in PRIORITY_EXACT) level = PRIORITY_EXACT[s];
    else {
      value = Number(s) || 0;
      level = value >= 70 ? 'high' : value >= 40 ? 'mid' : 'low';
    }
    if (!value) value = level === 'high' ? 90 : level === 'mid' ? 60 : 30;
  }
  return { level, value };
}

export function resolveTaskId(task: Task): string {
  return String(task.id || task.task_id || task.cache_key || '');
}

export function normalizeTask(task: Task, annotations?: Annotation[]): NormalizedTask {
  const id = resolveTaskId(task);
  const kind = String(task.kind ?? '');
  const rawStatus = String(task.status ?? 'pending').toLowerCase();
  const meta = taskStatusMeta(rawStatus);
  const priority = normalizeTaskPriority(task.priority ?? 50);
  const validation = (task.validation ?? task.result?.validation ?? task.response ?? null) as TaskValidation | null;
  const anns: Annotation[] = [];
  if (Array.isArray(annotations)) {
    const ids = Array.isArray(task.annotation_ids) ? task.annotation_ids : [];
    for (const ann of annotations) if (ids.includes(ann.id)) anns.push(ann);
  }
  if (task.annotation && !anns.some((a) => a.id === task.annotation?.id)) anns.push(task.annotation);
  if (!anns.length && validation && Array.isArray(validation.accepted_annotations)) {
    for (const a of validation.accepted_annotations) {
      if (a && a.id) anns.push(a as Annotation);
    }
  }
  const evidence = (Array.isArray(task.evidence) ? task.evidence : []).map((ev, i) => ({
    ref: String(ev.ref ?? `E${i + 1}`),
    kind: String(ev.kind ?? 'source'),
    label: String(ev.label ?? evidenceToText(ev) ?? '证据'),
    detail: String(ev.detail ?? ''),
    location: ev.location ? evidenceLocationText(ev.location) || String(ev.location) : '',
    role: ev.role ? String(ev.role) : undefined,
  }));
  const disposition = (task.disposition as string | null | undefined) ?? validation?.status ?? null;
  return {
    id,
    raw: task,
    kind,
    kindLabel: taskKindLabel(kind),
    title: String(task.title ?? task.summary ?? task.question ?? '未命名补义任务'),
    question: String(task.question ?? ''),
    targetId: String(task.target_id ?? ''),
    targetName: String(task.target_name ?? task.target_id ?? ''),
    targetKind: String(task.target_kind ?? ''),
    status: rawStatus,
    statusLabel: meta.label,
    statusTone: meta.tone,
    statusHint: meta.hint,
    priorityValue: priority.value,
    priorityLabel: priority.level,
    priorityText: PRIORITY_TEXT[priority.level],
    why: String(task.why_model ?? task.why ?? task.reason ?? ''),
    reason: String(task.reason ?? ''),
    summary: String(task.summary ?? ''),
    scope: task.scope && typeof task.scope === 'object' ? (task.scope as Record<string, unknown>) : null,
    evidence,
    gaps: (Array.isArray(task.gaps) ? task.gaps : []).map(String),
    validation,
    disposition,
    annotations: anns,
    attempts: Number(task.attempts ?? 0) || 0,
    model: (task.model as string | null | undefined) ?? null,
    cacheHit: Boolean(task.cache_hit),
    createdAt: String(task.created_at ?? ''),
    updatedAt: String(task.updated_at ?? ''),
    allowedDispositions: Array.isArray(task.allowed_dispositions) ? task.allowed_dispositions.map(String) : [],
  };
}

export const TASK_STATUS_FILTERS: { id: string; label: string; match: (s: string) => boolean }[] = [
  { id: 'pending', label: '待处理', match: (s) => ['pending', 'queued', 'running'].includes(s) },
  { id: 'done', label: '已回应', match: (s) => ['answered', 'abstained', 'rejected', 'conflict', 'need_evidence', 'failed'].includes(s) },
  { id: 'dismissed', label: '已忽略', match: (s) => s === 'dismissed' },
];

export const TASK_STATUS_ALL = ['pending', 'answered', 'abstained', 'rejected', 'conflict', 'need_evidence', 'dismissed', 'failed'];

export function knownTaskStatuses(): string[] {
  return Object.keys(TASK_STATUS_META);
}

/** 从 validation 中提取展示用片段（对后端字段形状保持容错）。 */
export function validationSuggestions(validation: TaskValidation | null | undefined): TaskValidationSuggestion[] {
  if (!validation) return [];
  return Array.isArray(validation.accepted_suggestions) ? validation.accepted_suggestions : [];
}

export function validationRawSuggestions(task: Task): TaskValidationSuggestion[] {
  const result = task.result as TaskValidation | null | undefined;
  if (result && Array.isArray(result.accepted_suggestions)) return [];
  return [];
}

/* ------------------------------------------------------------------ */
/*  验收                                                               */
/* ------------------------------------------------------------------ */

export const ACCEPTANCE_GROUPS = [
  '输入与图',
  '数值与效果',
  '调用与路径',
  '补义与传播',
  '模型与边界',
  '版本与反馈',
  '汇编与跨架构',
];

export interface NormalizedAcceptance {
  items: AcceptanceItem[];
  passed: number;
  partial: number;
  failed: number;
  total: number;
  generatedAt: string | null;
  groups: { name: string; items: AcceptanceItem[] }[];
}

export function normalizeAcceptance(acc: Acceptance | null | undefined): NormalizedAcceptance {
  const items = Array.isArray(acc?.items) ? acc!.items : [];
  const passed = typeof acc?.passed === 'number' ? acc.passed : items.filter((i) => i.status === 'pass').length;
  const partial = typeof acc?.partial === 'number' ? acc.partial : items.filter((i) => i.status === 'partial').length;
  const failed = typeof acc?.failed === 'number' ? acc.failed : items.filter((i) => i.status === 'fail').length;
  const total = typeof acc?.total === 'number' ? acc.total : items.length;
  const groupsMap = new Map<string, AcceptanceItem[]>();
  for (const item of items) {
    const g = item.group || '未分组';
    const list = groupsMap.get(g) ?? [];
    list.push(item);
    groupsMap.set(g, list);
  }
  const orderedNames = [
    ...ACCEPTANCE_GROUPS.filter((g) => groupsMap.has(g)),
    ...Array.from(groupsMap.keys()).filter((g) => !ACCEPTANCE_GROUPS.includes(g)),
  ];
  return {
    items,
    passed,
    partial,
    failed,
    total,
    generatedAt: (acc?.generated_at as string | undefined) ?? null,
    groups: orderedNames.map((name) => ({ name, items: groupsMap.get(name) ?? [] })),
  };
}

/* ------------------------------------------------------------------ */
/*  Bootstrap 容错读取                                                  */
/* ------------------------------------------------------------------ */

export interface BootstrapView {
  raw: Bootstrap;
  snapshot: Bootstrap['snapshot'];
  annotations: Annotation[];
  allAnnotations: Annotation[];
  tasks: Task[];
  llm: NormalizedLlm;
  observations: Bootstrap['observations'];
  activity: Bootstrap['activity'];
  acceptance: Bootstrap['acceptance'];
  snapshots: Bootstrap['snapshots'];
}

export function viewBootstrap(raw: Bootstrap): BootstrapView {
  return {
    raw,
    snapshot: raw.snapshot ?? null,
    annotations: Array.isArray(raw.annotations) ? raw.annotations : [],
    allAnnotations: Array.isArray(raw.all_annotations) ? raw.all_annotations : Array.isArray(raw.annotations) ? raw.annotations : [],
    tasks: Array.isArray(raw.tasks) ? raw.tasks : [],
    llm: normalizeLlm(raw.llm),
    observations: Array.isArray(raw.observations) ? raw.observations : [],
    activity: Array.isArray(raw.activity) ? raw.activity : [],
    acceptance: raw.acceptance ?? null,
    snapshots: Array.isArray(raw.snapshots) ? raw.snapshots : [],
  };
}

/* ------------------------------------------------------------------ */
/*  活动文案                                                           */
/* ------------------------------------------------------------------ */

export const ACTIVITY_KIND_META: Record<string, { label: string; tone: Tone }> = {
  snapshot: { label: '快照', tone: 'conditional' },
  rebuild: { label: '重建', tone: 'conditional' },
  annotation: { label: '批注', tone: 'candidate' },
  annotation_revoked: { label: '撤销', tone: 'unknown' },
  task: { label: '补义', tone: 'observed' },
  task_answered: { label: '补义', tone: 'observed' },
  task_abstained: { label: '弃答', tone: 'unknown' },
  task_rejected: { label: '拒绝', tone: 'conflict' },
  observation: { label: '观察', tone: 'observed' },
  search: { label: '检索', tone: 'neutral' },
  validation: { label: '验收', tone: 'neutral' },
  tasks_planned: { label: '补义', tone: 'observed' },
  snapshot_published: { label: '快照', tone: 'conditional' },
  annotation_created: { label: '批注', tone: 'candidate' },
  observation_added: { label: '观察', tone: 'observed' },
  observation_deleted: { label: '观察', tone: 'unknown' },
  llm_settings: { label: '补义', tone: 'neutral' },
  settings: { label: '设置', tone: 'neutral' },
};

export function activityKindMeta(kind?: string | null): { label: string; tone: Tone } {
  if (!kind) return { label: '记录', tone: 'neutral' };
  const key = String(kind).toLowerCase();
  if (ACTIVITY_KIND_META[key]) return ACTIVITY_KIND_META[key];
  if (key.includes('task')) return { label: '补义', tone: 'observed' };
  if (key.includes('annotation')) return { label: '批注', tone: 'candidate' };
  if (key.includes('snapshot') || key.includes('rebuild')) return { label: '快照', tone: 'conditional' };
  if (key.includes('observation')) return { label: '观察', tone: 'observed' };
  return { label: String(kind), tone: 'neutral' };
}
