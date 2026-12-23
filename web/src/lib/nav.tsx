import type { ReactNode } from 'react';
import { BadgeCheck, Layers, Network, Newspaper, Search, Sparkles, Tags } from 'lucide-react';

export interface NavItem {
  to: string;
  label: string;
  en: string;
  index: string;
  icon: ReactNode;
  keywords: string;
  blurb: string;
}

export const NAV_ITEMS: NavItem[] = [
  { to: '/', label: '总览', en: 'Overview', index: '01', icon: <Newspaper size={15} aria-hidden="true" />, keywords: 'dashboard overview 首页 概览 简报 状态', blurb: '当前快照的观察简报、关键断言与入口' },
  { to: '/search', label: '搜索', en: 'Search', index: '02', icon: <Search size={15} aria-hidden="true" />, keywords: 'search 检索 查询 问题 行为 调用 字段', blurb: '用问题、符号或表达式检索带证据的答案' },
  { to: '/explorer', label: '代码与关系', en: 'Explorer', index: '03', icon: <Network size={15} aria-hidden="true" />, keywords: 'explorer code graph 源码 阅读 关系图 调用 读写', blurb: '阅读原文并沿着局部关系图核对该操作' },
  { to: '/propagation', label: '语义命名', en: 'Propagation', index: '04', icon: <Tags size={15} aria-hidden="true" />, keywords: 'propagation labels 命名 批注 候选 传播 撤销 冲突 health', blurb: '候选名称、传播范围、冲突与撤销残留' },
  { to: '/enrichment', label: '模型补义', en: 'Enrichment', index: '05', icon: <Sparkles size={15} aria-hidden="true" />, keywords: 'enrichment llm 模型 provider 补义 任务 弃答 反例', blurb: '只在需要时请求模型，并逐项核验候选' },
  { to: '/artifacts', label: '版本与构建', en: 'Artifacts', index: '06', icon: <Layers size={15} aria-hidden="true" />, keywords: 'artifacts builds snapshots 构建 快照 汇编 重建 回滚 观察', blurb: '快照历史、增量重建、四份构建与观察记录' },
  { to: '/verification', label: '验收', en: 'Verification', index: '07', icon: <BadgeCheck size={15} aria-hidden="true" />, keywords: 'verification acceptance 验收 T01 T26 能力 边界 限制', blurb: 'T01–T26 验收矩阵、能力边界与诊断' },
];

export const QUICK_QUESTIONS: { label: string; q: string; tag: string; note: string }[] = [
  { label: '哪些函数正常返回零但仍调用外部函数？', q: '哪些函数正常返回零但仍调用外部函数？', tag: '行为筛选', note: '值被消去，但求值动作保留' },
  { label: '哪里会降低生命值？', q: '哪里会降低生命值？', tag: '字段写入', note: '别名 → 候选字段 → WRITES → 条件' },
  { label: '哪里调用了 apply？', q: '哪里调用了 apply？', tag: '调用路径', note: '调用点与入口绑定分开保留' },
  { label: '哪些函数对所有支持输入都等于 x * 2？', q: '哪些函数对所有支持输入都等于 x * 2？', tag: '值关系', note: '按运算域与覆盖范围作答' },
  { label: 'ARM64 O2 里哪里会调用 apply？', q: 'ARM64 O2 里哪里会调用 apply？', tag: '跨架构', note: '0 个结果也是一种真实答案' },
  { label: '哪些地方需要优先研究？', q: '哪些地方需要优先研究？', tag: '未知与缺口', note: '按阻止回答的未解项聚合' },
];
