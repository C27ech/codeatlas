import type { Strength } from '../types';

export type Tone = 'proved' | 'conditional' | 'observed' | 'candidate' | 'unknown' | 'conflict' | 'neutral' | 'cobalt';

export interface StrengthMeta {
  key: string;
  label: string;
  tone: Tone;
  /** 形状也区分强度：不只依赖颜色 */
  shape: 'solid' | 'half' | 'ring' | 'diamond' | 'hollow' | 'cross' | 'dash';
  hint: string;
}

export const STRENGTH_META: Record<string, StrengthMeta> = {
  proved: {
    key: 'proved',
    label: '已证',
    tone: 'proved',
    shape: 'solid',
    hint: '在列明的前提、运算域与覆盖范围内已证明',
  },
  conditional: {
    key: 'conditional',
    label: '条件成立',
    tone: 'conditional',
    shape: 'half',
    hint: '在某个条件、入口或域成立时才成立',
  },
  observed: {
    key: 'observed',
    label: '已观察',
    tone: 'observed',
    shape: 'ring',
    hint: '来自某次演示或运行记录，不代表所有可能路径',
  },
  candidate: {
    key: 'candidate',
    label: '候选',
    tone: 'candidate',
    shape: 'diamond',
    hint: '模型或规则给出的候选解释，不是事实',
  },
  possible: {
    key: 'possible',
    label: '可能',
    tone: 'conditional',
    shape: 'dash',
    hint: '存在可能路径，尚未闭合到确定目标',
  },
  unknown: {
    key: 'unknown',
    label: '未知',
    tone: 'unknown',
    shape: 'hollow',
    hint: '证据不足、未建模或超出当前分析范围',
  },
  conflict: {
    key: 'conflict',
    label: '冲突',
    tone: 'conflict',
    shape: 'cross',
    hint: '两个解释在该范围内相互冲突，暂不传播',
  },
};

export function strengthMeta(strength?: string | null): StrengthMeta {
  if (!strength) return { ...STRENGTH_META.unknown, label: '未标注' };
  return STRENGTH_META[String(strength).toLowerCase()] ?? { ...STRENGTH_META.unknown, label: '未标注' };
}

export const STRENGTH_ORDER: Strength[] = ['proved', 'conditional', 'observed', 'candidate', 'unknown', 'conflict'];

export const KIND_LABELS: Record<string, string> = {
  function: '函数',
  operation: '操作点',
  field: '字段',
  claim: '结论',
  file: '文件',
  family: '结构族',
  type: '类型',
  directory: '目录',
  unknown: '未知目标',
  unknown_target: '未知目标',
  query: '查询',
  group: '结构组',
  build: '构建',
  module: '模块',
  entry: '入口',
};

export function kindLabel(kind?: string | null): string {
  if (!kind) return '对象';
  return KIND_LABELS[kind] ?? kind;
}

const ENTITY_STATUS: Record<string, string> = {
  modeled: '已建模',
  partial: '部分建模',
  unknown: '未解',
  supported: '支持',
  unsupported: '不支持',
  stale: '已过期',
};

export function entityStatusLabel(status?: string | null): string {
  if (!status) return '状态未标注';
  return ENTITY_STATUS[status] ?? status;
}

export const LANGUAGE_LABELS: Record<string, string> = {
  python: 'Python',
  c: 'C',
  assembly: '汇编',
  ir: 'IR',
  json: 'JSON',
  markdown: 'Markdown',
  text: '文本',
};

export function langLabel(language?: string | null): string {
  if (!language) return '—';
  return LANGUAGE_LABELS[language] ?? language;
}

export const TASK_KIND_META: Record<string, { label: string; long: string }> = {
  M01: { label: 'M01 · 模块概览', long: '模块概览' },
  M02: { label: 'M02 · 实体命名', long: '实体命名' },
  M03: { label: 'M03 · 函数与参数角色', long: '函数与参数角色' },
  M04: { label: 'M04 · 结构族差异', long: '结构族差异' },
  M05: { label: 'M05 · 冲突复核', long: '冲突复核' },
  M06: { label: 'M06 · 搜索解释', long: '搜索解释' },
};

export function taskKindLabel(kind?: string | null): string {
  if (!kind) return '未分类任务';
  return TASK_KIND_META[kind]?.label ?? kind;
}

export const TASK_STATUS_META: Record<string, { label: string; tone: Tone; hint: string }> = {
  pending: { label: '待处理', tone: 'neutral', hint: '尚未运行' },
  queued: { label: '排队中', tone: 'conditional', hint: '已进入运行队列' },
  running: { label: '运行中', tone: 'conditional', hint: '正在请求补义' },
  answered: { label: '已回应', tone: 'proved', hint: '验证器已处理返回' },
  suggested: { label: '已建议', tone: 'proved', hint: '返回了候选，未写入事实层' },
  abstained: { label: '已弃答', tone: 'unknown', hint: '证据不足，模型拒绝给出名称' },
  rejected: { label: '已拒绝', tone: 'conflict', hint: '验证器拒绝了返回或其中的断言' },
  conflict: { label: '冲突', tone: 'conflict', hint: '与现有批注/解释冲突，待复核' },
  need_evidence: { label: '待补证', tone: 'candidate', hint: '缺少进一步材料' },
  dismissed: { label: '已忽略', tone: 'unknown', hint: '不再处理此任务' },
  failed: { label: '请求失败', tone: 'conflict', hint: '模型调用失败或未返回有效结果；静态能力不受影响' },
  error: { label: '出错', tone: 'conflict', hint: '请求或校验发生错误' },
};

export function taskStatusMeta(status?: string | null): { label: string; tone: Tone; hint: string } {
  if (!status) return { label: '待处理', tone: 'neutral', hint: '尚未运行' };
  return TASK_STATUS_META[String(status).toLowerCase()] ?? { label: String(status), tone: 'neutral', hint: '' };
}

export const TASK_PRIORITY_LABELS: Record<number, string> = { 3: '高', 2: '中', 1: '低', 0: '低' };

export function priorityInfo(priority?: number | string | null): { level: 'high' | 'mid' | 'low'; label: string } {
  let n = 0;
  if (typeof priority === 'number') n = priority;
  else if (typeof priority === 'string') {
    const lower = priority.toLowerCase();
    if (['high', 'urgent', 'p0'].includes(lower)) n = 3;
    else if (['normal', 'medium', 'mid', 'p1'].includes(lower)) n = 2;
    else if (['low', 'p2'].includes(lower)) n = 1;
    else n = Number(priority) || 0;
  }
  if (n >= 70) return { level: 'high', label: '高优先' };
  if (n >= 40) return { level: 'mid', label: '中优先' };
  return { level: 'low', label: '低优先' };
}

export function isTruthy(value: unknown): boolean {
  if (value === false || value === 0 || value === '' || value == null) return false;
  if (Array.isArray(value)) return value.length > 0;
  if (typeof value === 'object') return Object.keys(value as object).length > 0;
  return true;
}

export function asArray<T>(value: T | T[] | null | undefined): T[] {
  if (value == null) return [];
  return Array.isArray(value) ? value : [value];
}

/** 把 evidence 字段（字符串、数组、对象）压成可显示的一段文字。 */
export function evidenceToText(value: unknown): string {
  if (value == null) return '';
  if (typeof value === 'string') return value;
  if (Array.isArray(value)) return value.map(evidenceToText).filter(Boolean).join('；');
  if (typeof value === 'object') {
    const obj = value as Record<string, unknown>;
    const parts = [obj.label, obj.detail, obj.ref, obj.message, obj.note, obj.text]
      .filter((v): v is string => typeof v === 'string' && v.length > 0);
    if (parts.length) return parts.join(' · ');
    try {
      return JSON.stringify(value);
    } catch {
      return String(value);
    }
  }
  return String(value);
}

export function evidenceLocationText(location: unknown): string {
  if (!location) return '';
  if (typeof location === 'string') return location;
  if (typeof location === 'object') {
    const l = location as Record<string, unknown>;
    const path = typeof l.path === 'string' ? l.path : '';
    const line = typeof l.line === 'number' ? l.line : null;
    if (path && line != null) return `${path}:${line}`;
    if (path) return path;
    if (typeof l.label === 'string') return l.label;
  }
  return '';
}

export function shortHash(hash?: string | null, n = 12): string {
  if (!hash) return '—';
  return hash.length > n ? hash.slice(0, n) : hash;
}

export function formatDateTime(value?: string | null): string {
  if (!value) return '—';
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return value;
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export function formatShortDate(value?: string | null): string {
  if (!value) return '—';
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return value;
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export function formatDuration(ms?: number | null): string {
  if (ms == null || Number.isNaN(ms)) return '—';
  if (ms < 1000) return `${Math.round(ms)} ms`;
  return `${(ms / 1000).toFixed(ms < 10000 ? 2 : 1)} s`;
}

export function hexAddress(value?: number | null, hex?: string | null): string {
  if (hex) return hex.startsWith('0x') ? hex : `0x${hex}`;
  if (value == null) return '—';
  return `0x${value.toString(16).toUpperCase()}`;
}

export function shortPath(path?: string | null, max = 42): string {
  if (!path) return '—';
  if (path.length <= max) return path;
  const parts = path.split('/');
  const base = parts[parts.length - 1] ?? path;
  if (base.length >= max - 4) return `…${base.slice(-(max - 1))}`;
  const head = parts[0] ?? '';
  return `${head}/…/${base}`.slice(0, max);
}

export function basename(path?: string | null): string {
  if (!path) return '—';
  const parts = path.split('/');
  return parts[parts.length - 1] ?? path;
}

export function sanitizeDisplay(value: unknown): string {
  if (value == null) return '';
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  if (Array.isArray(value)) return value.map(sanitizeDisplay).filter(Boolean).join('、');
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

/** 用结构化的强度统计顺序。 */
export function countByStrength<T extends { strength?: string | null }>(items: T[] | undefined): Record<string, number> {
  const out: Record<string, number> = {};
  for (const item of items ?? []) {
    const key = String(item.strength ?? 'unknown').toLowerCase();
    out[key] = (out[key] ?? 0) + 1;
  }
  return out;
}

export function groupBy<T, K extends string>(items: T[], keyFn: (item: T) => K): Record<K, T[]> {
  return items.reduce((acc, item) => {
    const key = keyFn(item);
    (acc[key] ||= []).push(item);
    return acc;
  }, {} as Record<K, T[]>);
}

export function initials(name?: string | null): string {
  if (!name) return '·';
  const clean = name.replace(/^[a-z]+:/i, '');
  return clean.slice(0, 2).toUpperCase();
}

export function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value));
}

export function pluralCount(n: number, unit: string): string {
  return `${n} ${unit}`;
}

export function toNumber(value: unknown, fallback = 0): number {
  if (typeof value === 'number' && Number.isFinite(value)) return value;
  if (typeof value === 'string' && value.trim() !== '' && Number.isFinite(Number(value))) return Number(value);
  return fallback;
}

/** 构造安全的定位标签：优先 location.label，其次 path:line。 */
export function locationLabel(loc?: { path?: string; line?: number | null; col?: number | null; label?: string; address_hex?: string | null } | null): string {
  if (!loc) return '—';
  if (loc.label) return loc.label;
  if (loc.path && loc.line != null) return `${loc.path}:${loc.line}`;
  if (loc.path) return loc.path;
  if (loc.address_hex) return loc.address_hex;
  return '—';
}

export function strengthSortKey(strength?: string | null): number {
  const idx = STRENGTH_ORDER.indexOf(String(strength ?? '').toLowerCase() as Strength);
  return idx === -1 ? 99 : idx;
}
