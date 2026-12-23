import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import {
  AlertTriangle,
  ArrowRight,
  ArrowUpRight,
  Ban,
  Check,
  CheckCircle2,
  ChevronDown,
  CircleSlash,
  Clock,
  ExternalLink,
  Info,
  Layers,
  ListFilter,
  Play,
  RefreshCw,
  ShieldCheck,
  Sparkles,
  Square,
  Undo2,
  X,
  XCircle,
} from 'lucide-react';
import {
  ApiError,
  dismissTask,
  planTasks,
  runTask,
  runTasks,
  setLlmSettings,
  type TaskRunResponse,
} from '../api';
import { useApp } from '../state/AppContext';
import { useToast } from '../state/ToastContext';
import { useDocumentTitle } from '../lib/hooks';
import {
  normalizeTask,
  normalizeLlm,
  validationSuggestions,
  type NormalizedTask,
  type NormalizedLlm,
} from '../lib/adapters';
import {
  formatDateTime,
  formatShortDate,
  priorityInfo,
  sanitizeDisplay,
  taskKindLabel,
  type Tone,
} from '../lib/format';
import type { Annotation, Task, TaskValidation, TaskValidationAssertion, TaskValidationSuggestion } from '../types';
import {
  Button,
  Callout,
  ConfirmDialog,
  EmptyState,
  ErrorState,
  Modal,
  PageHeader,
  SectionHead,
  SegmentedControl,
  SelectField,
  Skeleton,
  SkeletonText,
  StrengthBadge,
  Tag,
  ToneTag,
  cx,
} from '../components/ui';
import { CounterexampleList, EvidenceList, UnknownsList } from '../components/EvidenceView';

/* ------------------------------ Provider meta ------------------------------ */

const PROVIDER_META: Record<string, { label: string; short: string; desc: string; badge: string }> = {
  disabled: { label: '禁用 · 零调用', short: 'disabled', desc: '默认。不发出任何模型请求；静态检索、阅读与验收仍全部可用。', badge: '零调用' },
  scripted: { label: '脚本模型 · 确定性演示', short: 'scripted', desc: '固定回包，用于验收候选 / 弃答 / 反例流程。不访问网络，结果仍只进入候选区。', badge: '演示' },
  openai: { label: 'OpenAI 兼容 · 远程', short: 'openai', desc: '仅在 base URL、API key、模型三项齐全时可选。只发送任务范围内允许的材料。', badge: '远程' },
};

const STATUS_OPTIONS = [
  { value: '', label: '全部状态' },
  { value: 'pending', label: '待处理' },
  { value: 'answered', label: '已回应' },
  { value: 'abstained', label: '已弃答' },
  { value: 'rejected', label: '被拒绝' },
  { value: 'conflict', label: '冲突' },
  { value: 'need_evidence', label: '待补证' },
  { value: 'dismissed', label: '已忽略' },
  { value: 'failed', label: '请求失败' },
];

const PRIORITY_FILTERS = [
  { value: '', label: '全部优先级' },
  { value: 'high', label: '高优先' },
  { value: 'mid', label: '中优先' },
  { value: 'low', label: '低优先' },
];

const TYPE_OPTIONS = [
  { value: '', label: '全部类型（M01–M06）' },
  { value: 'M01', label: 'M01 · 模块概览' },
  { value: 'M02', label: 'M02 · 实体命名' },
  { value: 'M03', label: 'M03 · 函数与参数角色' },
  { value: 'M04', label: 'M04 · 结构族差异' },
  { value: 'M05', label: 'M05 · 冲突复核' },
  { value: 'M06', label: 'M06 · 搜索解释' },
];

const PRIORITY_TONE: Record<string, Tone> = { high: 'conflict', mid: 'conditional', low: 'neutral' };

function finalStatus(task: NormalizedTask): string {
  const v = task.validation?.status;
  return v ?? task.status;
}

function suggestionTitle(s: TaskValidationSuggestion): string {
  if (s.display_name && s.display_name_zh) return `${s.display_name}（${s.display_name_zh}）`;
  if (s.display_name) return s.display_name;
  if (s.display_name_zh) return s.display_name_zh;
  return String(s.kind ?? '候选建议');
}

function assertionVerdictMeta(v?: string): { label: string; tone: Tone } {
  if (v === 'verified') return { label: '已核验', tone: 'proved' };
  if (v === 'rejected') return { label: '拒绝 · 有反例', tone: 'conflict' };
  return { label: '未核验', tone: 'unknown' };
}

/* ------------------------------ Task card ------------------------------ */

function TaskCard({
  task,
  expanded,
  onToggle,
  onRun,
  onDismiss,
  running,
  actionBusy,
  annotations,
  onNavigate,
  providerReady,
  highlight,
}: {
  task: NormalizedTask;
  expanded: boolean;
  onToggle: () => void;
  onRun: () => void;
  onDismiss: () => void;
  running: boolean;
  actionBusy: boolean;
  annotations: Annotation[];
  onNavigate: (to: string) => void;
  providerReady: boolean;
  highlight?: boolean;
}) {
  const validation = task.validation;
  const rawResult = (task.raw.result ?? null) as { disposition?: string; summary?: string; suggestions?: TaskValidationSuggestion[]; abstain_reason?: string | null; missing_evidence?: string[] } | null;
  const suggestions = validation ? validationSuggestions(validation) : (rawResult?.suggestions ?? []);
  const rejected = validation?.rejected_items ?? [];
  const assertions = validation?.assertions ?? [];
  const missing = rawResult?.missing_evidence ?? validation?.missing_evidence ?? [];
  const isDone = ['answered', 'abstained', 'rejected', 'conflict', 'need_evidence', 'failed'].includes(task.status);
  const isDismissed = task.status === 'dismissed';
  const status = finalStatus(task);
  const isAbstained = status === 'abstained';
  const isRejected = status === 'rejected';
  const isFailed = status === 'failed';
  const hasOutcome = Boolean(validation || rawResult);
  const anns = task.annotations.length ? task.annotations : annotations.filter((a) => Array.isArray(task.raw.annotation_ids) && task.raw.annotation_ids.includes(a.id));
  const [showRaw, setShowRaw] = useState(false);

  return (
    <article
      id={`task-${task.id}`}
      className={cx('task-card', expanded && 'is-expanded', highlight && 'is-highlight', `task-card--${status}`, isDismissed && 'is-dismissed')}
    >
      <div className="task-card__head">
        <button type="button" className="task-card__toggle" onClick={onToggle} aria-expanded={expanded} aria-controls={`task-body-${task.id}`}>
          <span className="task-card__kind mono">{task.kind || '—'}</span>
          <span className="task-card__heading">
            <span className="task-card__title">{task.title}</span>
            <span className="task-card__sub">
              <span className="mono">{task.targetName}</span>
              <span className="task-card__dot" aria-hidden="true">·</span>
              <span>{taskKindLabel(task.kind)}</span>
              <span className="task-card__dot" aria-hidden="true">·</span>
              <ToneTag tone={PRIORITY_TONE[task.priorityLabel]}>{task.priorityText}</ToneTag>
              <span className="task-card__id mono">{task.id}</span>
            </span>
          </span>
          <span className="task-card__status">
            <span className={`task-status task-status--${task.statusTone}`}>
              <span className="task-status__glyph" aria-hidden="true" />
              {task.statusLabel}
            </span>
            {expanded ? <ChevronDown size={16} aria-hidden="true" /> : <ChevronDown size={16} aria-hidden="true" className="task-card__chev" />}
          </span>
        </button>
      </div>

      {expanded ? (
        <div className="task-card__body" id={`task-body-${task.id}`}>
          <div className="task-card__grid">
            <div className="task-card__col task-card__col--why">
              <div className="task-k">
                <span className="kicker">WHY MODEL / 为什么需要模型</span>
              </div>
              <p className="task-question">{task.question || task.summary || '—'}</p>
              {task.why ? <p className="task-why">{task.why}</p> : null}
              <div className="task-target">
                <span className="kicker">TARGET / 目标</span>
                <button type="button" className="inline-link mono" onClick={() => onNavigate(`/explorer?focus=${encodeURIComponent(task.targetId)}`)}>
                  {task.targetId || '—'} <ArrowUpRight size={11} aria-hidden="true" />
                </button>
                {task.scope && Object.keys(task.scope).length ? <span className="task-target__scope mono">{sanitizeDisplay(task.scope).slice(0, 110)}</span> : null}
              </div>
              {task.gaps.length ? (
                <div className="task-gaps">
                  <span className="kicker">GAPS / 可见缺口</span>
                  <ul className="gap-list gap-list--inline gap-list--red">
                    {task.gaps.map((g, i) => <li key={i}>{g}</li>)}
                  </ul>
                </div>
              ) : null}
            </div>

            <div className="task-card__col task-card__col--evidence">
              <div className="task-evidence__head">
                <span className="kicker">VISIBLE EVIDENCE / 可见证据</span>
                <span className="mono">{task.evidence.length} 条 · 仅这些材料进入请求</span>
              </div>
              {task.evidence.length ? (
                <ul className="task-evidence">
                  {task.evidence.map((ev) => (
                    <li key={ev.ref} className={ev.role === 'counterexample' ? 'is-counter' : ev.role === 'gap' ? 'is-gap' : ''}>
                      <span className="task-evidence__ref mono">{ev.ref}</span>
                      <div className="task-evidence__body">
                        <p className="task-evidence__label">
                          <span className={`evidence-kind evidence-kind--${ev.kind}`}>{ev.kind === 'claim' ? '结论' : ev.kind === 'operation' ? '操作' : ev.kind === 'diagnostic' ? '诊断' : ev.kind === 'relation' ? '关系' : ev.kind === 'annotation' ? '批注' : '源码'}</span>
                          {ev.label}
                        </p>
                        {ev.detail ? <p className="task-evidence__detail">{ev.detail}</p> : null}
                        <p className="task-evidence__meta mono">
                          {ev.location ? <span>{ev.location}</span> : null}
                          {ev.role ? <span className={`task-evidence__role task-evidence__role--${ev.role}`}>{ev.role === 'counterexample' ? '反例 / 对照' : ev.role === 'gap' ? '缺口' : '支持'}</span> : null}
                        </p>
                      </div>
                    </li>
                  ))}
                </ul>
              ) : (
                <p className="task-evidence__empty">未附可见证据：模型不应该被要求猜测。</p>
              )}
            </div>
          </div>

          {/* Actions */}
          <div className="task-card__actions">
            {!isDone && !isDismissed ? (
              <>
                <Button
                  variant="primary"
                  size="sm"
                  icon={<Play size={13} />}
                  loading={running}
                  disabled={actionBusy || !providerReady}
                  onClick={onRun}
                  title={providerReady ? '运行这个任务；返回结果经校验后显示' : '请先把 provider 切换为 scripted 或可用的远程模型'}
                >
                  {providerReady ? '运行此任务' : '需先启用 provider'}
                </Button>
                <Button variant="ghost" size="sm" icon={<Ban size={13} />} disabled={actionBusy} onClick={onDismiss}>忽略任务</Button>
              </>
            ) : isDismissed ? (
              <span className="task-card__done-note"><CircleSlash size={13} aria-hidden="true" /> 此任务已被忽略；不会发出模型请求。</span>
            ) : (
              <>
                <span className="task-card__done-note">
                  <CheckCircle2 size={13} aria-hidden="true" /> 已处理 · 尝试 {task.attempts} 次{task.model ? ` · ${task.model}` : ''}{task.cacheHit ? ' · 缓存命中' : ''}
                </span>
                {!isFailed ? (
                  <Button variant="secondary" size="sm" icon={<RefreshCw size={13} />} loading={running} disabled={actionBusy || !providerReady} onClick={onRun}>
                    重新运行
                  </Button>
                ) : null}
              </>
            )}
            <Button variant="ghost" size="sm" icon={<ExternalLink size={13} />} onClick={() => onNavigate(`/explorer?focus=${encodeURIComponent(task.targetId)}`)}>
              在 Explorer 查看目标
            </Button>
            {anns.length ? (
              <Button variant="secondary" size="sm" icon={<Layers size={13} />} onClick={() => onNavigate(`/propagation?field=${encodeURIComponent(task.targetId)}`)}>
                查看候选批注 {anns.map((a) => a.id).join(' / ')}
              </Button>
            ) : null}
          </div>

          {/* Outcomes */}
          {hasOutcome ? (
            <div className="task-outcome">
              <div className="task-outcome__head">
                <div className="task-outcome__title">
                  <span className="kicker">VALIDATION RESULT / 校验结果</span>
                  <div className="task-outcome__verdict">
                    {isAbstained ? (
                      <><StrengthBadge strength="unknown" label="已弃答" /> <span>弃答是合格答案：证据不足时不得给出具体名称。</span></>
                    ) : isRejected ? (
                      <><StrengthBadge strength="conflict" label="已拒绝" /> <span>验证器拒绝了返回；拒绝原因与反例保留，静态能力不受影响。</span></>
                    ) : isFailed ? (
                      <><StrengthBadge strength="conflict" label="请求失败" /> <span>调用失败或未返回有效结果；可重试，或继续使用静态检索。</span></>
                    ) : status === 'need_evidence' ? (
                      <><StrengthBadge strength="candidate" label="待补证" /> <span>缺少可验证材料，任务保持待补证。</span></>
                    ) : status === 'conflict' ? (
                      <><StrengthBadge strength="conflict" label="冲突待复核" /> <span>与现有解释或批注冲突，未直接采纳。</span></>
                    ) : (
                      <><StrengthBadge strength="proved" label="已通过校验 · 仅候选" /> <span>通过校验的候选进入候选批注区（confirmed=false），不写事实层。</span></>
                    )}
                  </div>
                  {validation?.summary || rawResult?.summary ? <p className="task-outcome__summary">{validation?.summary ?? rawResult?.summary}</p> : null}
                </div>
                <div className="task-outcome__meta">
                  {validation?.raw_disposition ? <ToneTag tone="neutral">原始处置 · {String(validation.raw_disposition)}</ToneTag> : null}
                  {task.raw.disposition ? <ToneTag tone="neutral">disposition · {String(task.raw.disposition)}</ToneTag> : null}
                  {task.attempts ? <span className="mono">attempts {task.attempts}</span> : null}
                  {task.updatedAt ? <span className="mono">{formatDateTime(task.updatedAt)}</span> : null}
                </div>
              </div>

              {isAbstained ? (
                <div className="task-abstain">
                  <div className="task-abstain__icon" aria-hidden="true"><CircleSlash size={18} /></div>
                  <div>
                    <p className="task-abstain__title">弃答原因</p>
                    <p>{rawResult?.abstain_reason ?? validation?.abstain_reason ?? validation?.summary ?? '可见证据不足，模型保留弃答。'}</p>
                    {(missing.length > 0 || (validation?.warnings?.length ?? 0) > 0) ? (
                      <div className="task-abstain__missing">
                        {missing.length ? (
                          <>
                            <span className="kicker">MISSING EVIDENCE / 仍缺材料</span>
                            <div className="task-abstain__chips">{missing.map((m) => <span key={m} className="term-chip term-chip--warn">{m}</span>)}</div>
                          </>
                        ) : null}
                        {(validation?.warnings ?? []).map((w, i) => <p key={i} className="task-outcome__warning"><Info size={12} aria-hidden="true" /> {w}</p>)}
                      </div>
                    ) : null}
                  </div>
                </div>
              ) : null}

              {suggestions.length ? (
                <div className="task-suggestions">
                  <div className="task-outcome__subhead">
                    <span className="kicker">ACCEPTED CANDIDATES / 通过的候选</span>
                    <span className="mono">{suggestions.length}</span>
                    <span className="task-outcome__subnote">仅候选；不进入事实层</span>
                  </div>
                  {suggestions.map((s, i) => (
                    <div className="suggestion" key={i}>
                      <div className="suggestion__head">
                        <span className="suggestion__kind mono">{s.kind ?? 'suggestion'}</span>
                        <span className="suggestion__title">
                          {suggestionTitle(s)}
                          {s.display_name_zh && s.display_name ? <span className="suggestion__zh"> · {s.display_name_zh}</span> : null}
                        </span>
                        <StrengthBadge strength="candidate" size="sm" />
                        {s.scope ? <span className="suggestion__scope">范围：{s.scope}</span> : null}
                      </div>
                      {s.summary ? <p className="suggestion__summary">{s.summary}</p> : null}
                      {s.aliases?.length ? (
                        <div className="suggestion__row">
                          <span className="suggestion__row-k">别名</span>
                          <div className="suggestion__chips">{s.aliases.map((a) => <span key={a} className="term-chip term-chip--sm">{a}</span>)}</div>
                        </div>
                      ) : null}
                      {s.evidence_refs?.length ? (
                        <div className="suggestion__row">
                          <span className="suggestion__row-k">证据引用</span>
                          <div className="suggestion__chips">{s.evidence_refs.map((r) => <span key={r} className="evidence-ref mono">{r}</span>)}</div>
                        </div>
                      ) : null}
                      {s.alternatives?.length ? (
                        <div className="suggestion__row">
                          <span className="suggestion__row-k">替代解释</span>
                          <div className="suggestion__chips">{s.alternatives.map((a) => <span key={a} className="term-chip term-chip--sm term-chip--muted">{a}</span>)}</div>
                        </div>
                      ) : null}
                      {s.warnings?.length ? (
                        <div className="suggestion__row suggestion__row--warn">
                          <span className="suggestion__row-k"><AlertTriangle size={12} aria-hidden="true" /> 警告</span>
                          <span className="suggestion__warn-text">{s.warnings.join('；')}</span>
                        </div>
                      ) : null}
                      {i === suggestions.length - 1 && (anns.length > 0 || validation?.accepted_annotations?.length) ? (
                        <div className="suggestion__annotation">
                          <ShieldCheck size={13} aria-hidden="true" />
                          <span>已写入候选批注：{anns.length ? anns.map((a) => a.id).join('、') : (validation?.accepted_annotations ?? []).map((a) => a.id).join('、')}</span>
                          <Button variant="ghost" size="sm" onClick={() => onNavigate(`/propagation?field=${encodeURIComponent(task.targetId)}`)}>查看传播范围 <ArrowRight size={12} aria-hidden="true" /></Button>
                        </div>
                      ) : null}
                    </div>
                  ))}
                </div>
              ) : null}

              {assertions.length ? (
                <div className="task-assertions">
                  <div className="task-outcome__subhead">
                    <span className="kicker">ASSERTIONS / 待核实断言</span>
                    <span className="mono">{assertions.length}</span>
                    <span className="task-outcome__subnote">断言必须单独核验；不能随建议直接发布</span>
                  </div>
                  <ul className="assertion-list">
                    {assertions.map((a: TaskValidationAssertion, i) => {
                      const meta = assertionVerdictMeta(a.verdict);
                      return (
                        <li key={i} className={cx('assertion', a.verdict === 'rejected' && 'is-rejected')}>
                          <div className="assertion__top">
                            <StrengthBadge strength={a.verdict === 'verified' ? 'proved' : a.verdict === 'rejected' ? 'conflict' : 'unknown'} label={meta.label} size="sm" />
                            <span className="assertion__text">“{a.text ?? a.claim ?? '—'}”</span>
                            {a.claim ? <span className="assertion__claim mono">{a.claim}</span> : null}
                          </div>
                          {a.reason ? <p className="assertion__reason">{a.reason}</p> : null}
                          {a.counterexample ? (
                            <div className="assertion__counter">
                              <span className="assertion__counter-k">反例</span>
                              <code className="mono">{a.counterexample.inputs ?? '—'}</code>
                              <span>{a.counterexample.difference ?? ''}</span>
                            </div>
                          ) : null}
                        </li>
                      );
                    })}
                  </ul>
                  <CounterexampleList items={validation?.counterexamples} />
                </div>
              ) : null}

              {rejected.length ? (
                <div className="task-rejected">
                  <div className="task-outcome__subhead">
                    <span className="kicker">REJECTED ITEMS / 验证器拒绝项</span>
                    <span className="mono">{rejected.length}</span>
                    <span className="task-outcome__subnote">拒绝原因与原始条目不丢；基础候选 / 静态查询照常可用</span>
                  </div>
                  <ul className="rejected-list">
                    {rejected.map((r, i) => (
                      <li key={i} className="rejected-item">
                        <div className="rejected-item__top">
                          <span className="rejected-item__type mono">{r.item_type ?? 'item'}{r.index != null ? ` #${r.index}` : ''}</span>
                          <XCircle size={13} aria-hidden="true" />
                          <span className="rejected-item__reason">{r.detail ?? r.reason ?? '未通过校验'}</span>
                          {r.reason && r.reason !== r.detail ? <span className="rejected-item__code mono">{r.reason}</span> : null}
                        </div>
                        {r.detail && r.reason && r.reason !== r.detail ? <p className="rejected-item__detail mono">{r.reason}</p> : null}
                        {r.item != null ? <code className="rejected-item__raw mono">{sanitizeDisplay(r.item).slice(0, 260)}</code> : null}
                      </li>
                    ))}
                  </ul>
                </div>
              ) : null}

              {(validation?.warnings ?? []).length && !isAbstained ? (
                <div className="task-outcome__warnings">
                  {(validation?.warnings ?? []).map((w, i) => <p key={i} className="task-outcome__warning"><Info size={12} aria-hidden="true" /> {w}</p>)}
                </div>
              ) : null}

              <div className="task-outcome__foot">
                <span className="task-outcome__foot-note">
                  <ShieldCheck size={13} aria-hidden="true" /> 模型只给候选，不写事实层；候选批注 source=model、confirmed=false；验证器先于写库。
                </span>
                <button type="button" className="text-link task-raw-toggle" onClick={() => setShowRaw((v) => !v)} aria-expanded={showRaw}>
                  {showRaw ? '收起原始校验对象' : '查看原始校验对象'}
                </button>
              </div>
              {showRaw ? (
                <pre className="task-raw mono">{JSON.stringify({ validation: validation ?? null, result: rawResult }, null, 2).slice(0, 6000)}</pre>
              ) : null}
            </div>
          ) : (
            <div className="task-pending-note">
              <Info size={13} aria-hidden="true" />
              <span>尚未运行。此任务只会发送上面的 {task.evidence.length} 条可见证据；不会发送整个工程，也不会请求未经允许的材料。</span>
            </div>
          )}
        </div>
      ) : null}
    </article>
  );
}

/* ------------------------------ Page ------------------------------ */

export default function EnrichmentPage() {
  useDocumentTitle('模型补义');
  const { view, refresh, reportError } = useApp();
  const { pushToast } = useToast();
  const navigate = useNavigate();
  const [sp, setSp] = useSearchParams();
  const snapshot = view?.snapshot ?? null;
  const allAnnotations = view?.allAnnotations ?? [];
  const llm: NormalizedLlm = useMemo(() => normalizeLlm(view?.raw.llm), [view?.raw.llm]);

  const [tasks, setTasks] = useState<Task[]>([]);
  const [providerDraft, setProviderDraft] = useState(llm.provider);
  const [maxRequests, setMaxRequests] = useState(llm.budget.max);
  const [providerError, setProviderError] = useState<string | null>(null);
  const [applying, setApplying] = useState(false);
  const [planOpen, setPlanOpen] = useState(false);
  const [planMode, setPlanMode] = useState<'health' | 'all'>('health');
  const [planBusy, setPlanBusy] = useState(false);
  const [batchBusy, setBatchBusy] = useState(false);
  const [runningId, setRunningId] = useState<string | null>(null);
  const [actionBusyId, setActionBusyId] = useState<string | null>(null);
  const [dismissTarget, setDismissTarget] = useState<NormalizedTask | null>(null);
  const [dismissBusy, setDismissBusy] = useState(false);
  const [expandedId, setExpandedId] = useState<string | null>(null);
  const [typeFilter, setTypeFilter] = useState('');
  const [statusFilter, setStatusFilter] = useState('');
  const [priorityFilter, setPriorityFilter] = useState('');
  const [sortBy, setSortBy] = useState<'priority' | 'new'>('priority');
  const [runOutcomes, setRunOutcomes] = useState<Record<string, TaskRunResponse>>({});
  const [batchSummary, setBatchSummary] = useState<string | null>(null);
  const [highlightIds, setHighlightIds] = useState<string[]>([]);
  const handledPlanParam = useRef(false);

  useEffect(() => {
    setTasks(view?.tasks ?? []);
  }, [view?.tasks]);

  useEffect(() => {
    setProviderDraft(llm.provider);
    setMaxRequests(llm.budget.max);
  }, [llm.provider, llm.budget.max]);

  // 从命名页“运行脚本补义”跳转过来：直接打开计划对话框
  useEffect(() => {
    if (sp.get('plan') === '1' && !handledPlanParam.current) {
      handledPlanParam.current = true;
      setPlanOpen(true);
      const next = new URLSearchParams(sp);
      next.delete('plan');
      setSp(next, { replace: true });
    }
  }, [sp, setSp]);

  // 深链 ?task=...：展开并滚动
  useEffect(() => {
    const taskParam = sp.get('task');
    if (!taskParam) return;
    setExpandedId(taskParam);
    setTimeout(() => document.getElementById(`task-${taskParam}`)?.scrollIntoView({ behavior: 'smooth', block: 'center' }), 200);
  }, [sp]);

  const normalizedTasks: NormalizedTask[] = useMemo(
    () => tasks.map((t) => normalizeTask(t, allAnnotations)).map((t) => (runOutcomes[t.id]?.validation && !t.validation ? { ...t, validation: runOutcomes[t.id].validation ?? null } : t)),
    [tasks, allAnnotations, runOutcomes],
  );

  const counts = useMemo(() => {
    const c = { total: normalizedTasks.length, pending: 0, done: 0, abstained: 0, rejected: 0, dismissed: 0 };
    for (const t of normalizedTasks) {
      if (['pending', 'queued', 'running'].includes(t.status)) c.pending += 1;
      else if (t.status === 'dismissed') c.dismissed += 1;
      else if (t.status === 'abstained') { c.abstained += 1; c.done += 1; }
      else if (['rejected', 'failed', 'conflict'].includes(t.status)) { c.rejected += 1; c.done += 1; }
      else if (['answered', 'need_evidence'].includes(t.status)) c.done += 1;
    }
    return c;
  }, [normalizedTasks]);

  const filteredTasks = useMemo(() => {
    let list = normalizedTasks.filter((t) => {
      if (typeFilter && t.kind !== typeFilter) return false;
      if (statusFilter && t.status !== statusFilter) return false;
      if (priorityFilter && t.priorityLabel !== priorityFilter) return false;
      return true;
    });
    list = list.slice().sort((a, b) => {
      if (sortBy === 'priority') return b.priorityValue - a.priorityValue || a.createdAt.localeCompare(b.createdAt);
      return String(b.createdAt).localeCompare(String(a.createdAt));
    });
    return list;
  }, [normalizedTasks, typeFilter, statusFilter, priorityFilter, sortBy]);

  const requestRows = useMemo(() => {
    const taskLookup = new Map(normalizedTasks.map((t) => [t.id, t]));
    if (llm.requests.length) {
      return llm.requests.map((r) => {
        const tid = String(r.task_id ?? r.id ?? '—');
        const found = taskLookup.get(tid);
        return {
          id: tid,
          kind: String(r.kind ?? found?.kind ?? '—'),
          model: String(r.model ?? llm.model ?? '—'),
          status: String(r.status ?? found?.status ?? '—'),
          attempts: 1,
          at: String(r.at ?? ''),
        };
      });
    }
    return normalizedTasks
      .filter((t) => t.attempts > 0 || t.model)
      .map((t) => ({ id: t.id, kind: t.kind, model: t.model ?? '—', status: t.status, attempts: t.attempts, at: t.updatedAt }));
  }, [llm.requests, llm.model, normalizedTasks]);

  const providerReady = (llm.provider === 'scripted') || (llm.provider === 'openai' && llm.remoteConfigured);
  const providerAvailable = (id: string) => {
    const p = llm.providers.find((x) => x.id === id);
    if (!p) return id === 'disabled' || id === 'scripted';
    return p.available;
  };
  const providerChanged = providerDraft !== llm.provider || maxRequests !== llm.budget.max;
  const pendingReady = normalizedTasks.filter((t) => ['pending', 'queued'].includes(t.status)).length;

  /* ------------------------------ Actions ------------------------------ */

  const applyProvider = async (override?: { provider?: string }) => {
    const nextProvider = override?.provider ?? providerDraft;
    setProviderError(null);
    setApplying(true);
    try {
      const res = await setLlmSettings({ provider: nextProvider, max_requests: Math.max(1, Math.min(100, Number(maxRequests) || llm.budget.max)) });
      await refresh({ silent: true });
      const nextLlm = normalizeLlm(res);
      pushToast({
        tone: 'success',
        title: nextProvider === 'disabled' ? '已切回 disabled · 零调用' : nextProvider === 'scripted' ? '已启用脚本模型（确定性演示）' : '已应用远程模型设置',
        description: nextProvider === 'disabled' ? '不发出任何模型请求；静态能力不受影响。' : `预算 ${nextLlm.budget.max} 次，已用 ${nextLlm.budget.used} 次。模型只给候选，不写事实层。`,
      });
    } catch (err) {
      const msg = err instanceof ApiError ? err.message : '切换 provider 失败';
      setProviderError(msg);
      reportError('切换模型 provider 失败', err);
    } finally {
      setApplying(false);
    }
  };

  const openPlan = () => { setBatchSummary(null); setPlanOpen(true); };

  const doPlan = async () => {
    setPlanBusy(true);
    try {
      const res = await planTasks(planMode);
      setTasks(res.tasks ?? []);
      await refresh({ silent: true });
      setPlanOpen(false);
      pushToast({
        tone: res.created > 0 ? 'success' : 'info',
        title: res.created > 0 ? `已生成 ${res.created} 个补义任务` : '任务计划已是最新',
        description: res.created > 0 ? '同一快照 + 同一缓存键不会重复创建；按优先级安排运行。' : '幂等：相同快照与缓存键不重复创建任务。',
      });
    } catch (err) {
      reportError('生成任务计划失败', err);
    } finally {
      setPlanBusy(false);
    }
  };

  const runOne = async (t: NormalizedTask, opts: { silentToast?: boolean } = {}) => {
    setRunningId(t.id);
    setActionBusyId(t.id);
    setProviderError(null);
    try {
      const res = await runTask(t.id);
      setRunOutcomes((cur) => ({ ...cur, [t.id]: res }));
      setTasks((cur) => cur.map((x) => (String(x.id) === t.id ? res.task ?? x : x)));
      setExpandedId(t.id);
      await refresh({ silent: true });
      if (!opts.silentToast) {
        const status = res.task?.status ?? res.validation?.status ?? 'answered';
        const tone = status === 'answered' ? 'success' : status === 'abstained' || status === 'need_evidence' ? 'info' : 'warning';
        pushToast({
          tone: tone as 'success' | 'info' | 'warning',
          title: status === 'abstained' ? `${t.kind} · 模型弃答` : status === 'answered' ? `${t.kind} · 返回候选并通过校验` : `${t.kind} · ${status === 'rejected' ? '返回被拒绝' : status}`,
          description: res.validation?.summary ?? '详情见任务卡片；模型只给候选，不写事实层。',
        });
      }
      return res;
    } catch (err) {
      if (err instanceof ApiError && err.code === 'provider_disabled') {
        setProviderError(err.message);
        pushToast({ tone: 'warning', title: '当前 provider 为 disabled（零调用）', description: '请先把 provider 切换为 scripted 演示模型，再运行任务。' });
      } else {
        reportError('运行任务失败', err);
      }
      return null;
    } finally {
      setRunningId(null);
      setActionBusyId(null);
    }
  };

  const runBatch = async () => {
    if (!providerReady) {
      setProviderError('运行脚本模型前，请先将 provider 切换为 scripted（演示）。');
      return;
    }
    setBatchBusy(true);
    setBatchSummary(null);
    try {
      const res = await runTasks(3);
      const results = res.results ?? [];
      const outcomes: Record<string, TaskRunResponse> = {};
      for (const r of results) {
        const tid = String((r.task as Task | undefined)?.id ?? r.task_id ?? '');
        if (tid) outcomes[tid] = r;
      }
      setRunOutcomes((cur) => ({ ...cur, ...outcomes }));
      if (Array.isArray(res.tasks)) setTasks(res.tasks);
      await refresh({ silent: true });
      const ids = Object.keys(outcomes);
      setHighlightIds(ids);
      if (ids.length) setExpandedId(ids[0]);
      const abstained = Object.values(outcomes).filter((r) => (r.task?.status ?? r.validation?.status) === 'abstained').length;
      const answered = Object.values(outcomes).filter((r) => (r.task?.status ?? r.validation?.status) === 'answered').length;
      setBatchSummary(
        ids.length
          ? `本轮运行 ${ids.length} 个任务：${answered} 个返回候选、${abstained} 个弃答${res.skipped?.length ? `；另有 ${res.skipped.length} 个待处理任务未运行` : ''}。模型请求只计入预算，候选不写事实层。`
          : '没有待处理任务可运行；可先「生成任务计划」。',
      );
      pushToast({
        tone: ids.length ? 'success' : 'info',
        title: ids.length ? `脚本模型已运行 ${ids.length} 个任务` : '没有待处理任务',
        description: ids.length ? '请逐条核对候选、被拒断言、反例与弃答原因。' : '可先生成任务计划或查看已回应记录。',
      });
    } catch (err) {
      if (err instanceof ApiError && err.code === 'provider_disabled') {
        setProviderError(err.message);
        pushToast({ tone: 'warning', title: '当前 provider 为 disabled（零调用）', description: '请先把 provider 切换为 scripted 演示模型。' });
      } else {
        reportError('批量运行失败', err);
      }
    } finally {
      setBatchBusy(false);
    }
  };

  const doDismiss = async () => {
    if (!dismissTarget) return;
    setDismissBusy(true);
    try {
      const res = await dismissTask(dismissTarget.id);
      setTasks((cur) => cur.map((x) => (String(x.id) === dismissTarget.id ? res.task ?? x : x)));
      await refresh({ silent: true });
      setDismissTarget(null);
      pushToast({ tone: 'info', title: `已忽略任务 ${dismissTarget.id}`, description: '不会发出模型请求；记录与理由保留。' });
    } catch (err) {
      reportError('忽略任务失败', err);
    } finally {
      setDismissBusy(false);
    }
  };

  if (!snapshot) {
    return (
      <div className="page-inner">
        <PageHeader index="05" kicker="ENRICHMENT / 模型补义" title="只在需要解释时，才问模型。" lede="当前没有可用的快照。" />
        <EmptyState icon={<Sparkles size={26} />} title="请先构建快照" description="补义任务依附于快照版本与可见证据。" action={<Button variant="primary" onClick={() => navigate('/artifacts')}>前往版本与构建</Button>} />
      </div>
    );
  }

  return (
    <div className="page-inner enrichment-page">
      <PageHeader
        index="05"
        kicker="ENRICHMENT / 模型补义"
        title={<>只在需要解释时，<em>才问模型。</em></>}
        lede="程序先交付行为、条件、证据与缺口；模型只回答“这在工程里可能意味着什么”。它拿到的是任务单上列出的可见证据，返回的是候选与待核实断言——验证器先于写库，事实层永不被覆盖。"
        actions={
          <div className="enrich-head-actions">
            <Button variant="secondary" icon={<ListFilter size={14} />} onClick={openPlan}>生成任务计划</Button>
            <Button
              variant="primary"
              icon={<Sparkles size={14} />}
              loading={batchBusy}
              disabled={!providerReady || pendingReady === 0}
              onClick={() => void runBatch()}
              title={!providerReady ? '请先把 provider 切换为 scripted' : pendingReady === 0 ? '没有待处理任务' : '运行最多 3 个待处理任务'}
            >
              运行脚本模型{pendingReady ? ` · ${Math.min(3, pendingReady)} 条` : ''}
            </Button>
          </div>
        }
      />

      {/* Provider panel */}
      <section className="provider-panel ink-panel" aria-labelledby="provider-title">
        <div className="provider-panel__top">
          <div>
            <p className="ink-panel__kicker">MODEL PROVIDER / 补义引擎</p>
            <h2 id="provider-title" className="provider-panel__title">先决定是否允许调用，再谈任务。</h2>
            <p className="provider-panel__desc">默认 <span className="mono">disabled</span>：零请求、零网络。切换为 <span className="mono">scripted</span> 仅运行确定性演示回包；远程 <span className="mono">openai</span> 必须显式配置环境变量后才可选。</p>
          </div>
          <div className="provider-panel__budget">
            <div className="provider-budget__head">
              <span className="ink-panel__kicker">REQUEST BUDGET / 请求预算</span>
              <span className="mono provider-budget__nums">{llm.budget.used} / {llm.budget.max} 已用 · 余 {llm.budget.remaining}</span>
            </div>
            <div className="provider-budget__bar" role="img" aria-label={`模型请求预算：已用 ${llm.budget.used}，上限 ${llm.budget.max}，剩余 ${llm.budget.remaining}`}>
              <span style={{ width: `${Math.round((llm.budget.used / Math.max(1, llm.budget.max)) * 100)}%` }} />
            </div>
            <div className="provider-budget__meta">
              <span>当前 provider <b className="mono">{llm.provider}</b></span>
              <span>model <b className="mono">{llm.model ?? '—'}</b></span>
              <span>tokens <b className="mono">{llm.budget.tokensIn + llm.budget.tokensOut}</b></span>
            </div>
          </div>
        </div>

        <div className="provider-options" role="radiogroup" aria-label="模型 provider">
          {(['disabled', 'scripted', 'openai'] as const).map((id) => {
            const meta = PROVIDER_META[id];
            const p = llm.providers.find((x) => x.id === id);
            const available = providerAvailable(id);
            const selected = providerDraft === id;
            const isCurrent = llm.provider === id;
            return (
              <label
                key={id}
                className={cx('provider-option', selected && 'is-selected', !available && 'is-disabled', isCurrent && 'is-current')}
                title={!available ? p?.reason ?? '当前不可用' : undefined}
              >
                <input
                  type="radio"
                  name="provider"
                  value={id}
                  checked={selected}
                  disabled={!available || applying}
                  onChange={() => { setProviderDraft(id); setProviderError(null); }}
                />
                <span className="provider-option__radio" aria-hidden="true" />
                <span className="provider-option__body">
                  <span className="provider-option__head">
                    <span className="provider-option__label">{meta.label}</span>
                    <span className="provider-option__short mono">{meta.short}</span>
                    {isCurrent ? <span className="provider-option__badge provider-option__badge--current">当前</span> : null}
                    {!available ? <span className="provider-option__badge provider-option__badge--off"><X size={10} aria-hidden="true" /> 未配置</span> : <span className="provider-option__badge">{meta.badge}</span>}
                  </span>
                  <span className="provider-option__desc">{meta.desc}</span>
                  {!available && id === 'openai' ? (
                    <span className="provider-option__missing">
                      缺少：{(llm.remoteMissing.length ? llm.remoteMissing : ['CODEATLAS_LLM_BASE_URL', 'CODEATLAS_LLM_API_KEY', 'CODEATLAS_LLM_MODEL']).map((m) => <code key={m} className="mono">{m}</code>)}
                    </span>
                  ) : null}
                  {id === 'scripted' ? <span className="provider-option__missing provider-option__missing--hint">演示回包覆盖：命名候选、弃答、always_decrease 反例、越权拒绝。</span> : null}
                </span>
              </label>
            );
          })}
        </div>

        <div className="provider-panel__controls">
          <div className="provider-limit">
            <label htmlFor="provider-max" className="provider-limit__label">预算上限（请求次数）</label>
            <input
              id="provider-max"
              type="number"
              min={Math.max(1, llm.budget.used)}
              max={100}
              value={maxRequests}
              onChange={(e) => setMaxRequests(Math.max(1, Math.min(100, Number(e.target.value) || 1)))}
              className="provider-limit__input mono"
              disabled={applying}
            />
            <span className="provider-limit__hint">已用 {llm.budget.used} 次；调低不会撤销已用请求。</span>
          </div>
          <div className="provider-panel__apply">
            {providerError ? <p className="provider-panel__error" role="alert"><AlertTriangle size={13} aria-hidden="true" /> {providerError}</p> : null}
            <Button variant="primary" size="md" loading={applying} disabled={!providerChanged} icon={<Check size={14} />} onClick={() => void applyProvider()}>
              应用 provider 设置
            </Button>
            {!providerReady ? (
              <button type="button" className="provider-quick" onClick={() => void applyProvider({ provider: 'scripted' })} disabled={applying}>
                直接切换为 scripted <ArrowRight size={12} aria-hidden="true" />
              </button>
            ) : null}
          </div>
        </div>
      </section>

      {/* Summary strip */}
      <div className="enrich-stats" aria-label="补义任务统计">
        <div className="enrich-stat"><span className="enrich-stat__num mono">{counts.total}</span><span>任务总数</span></div>
        <div className="enrich-stat enrich-stat--pending"><span className="enrich-stat__num mono">{counts.pending}</span><span>待处理</span></div>
        <div className="enrich-stat enrich-stat--done"><span className="enrich-stat__num mono">{counts.done}</span><span>已处理</span></div>
        <div className="enrich-stat"><span className="enrich-stat__num mono">{counts.abstained}</span><span>弃答（合格答案）</span></div>
        <div className="enrich-stat"><span className="enrich-stat__num mono">{counts.rejected}</span><span>被拒 / 失败</span></div>
        <div className="enrich-stat"><span className="enrich-stat__num mono">{counts.dismissed}</span><span>已忽略</span></div>
        <div className="enrich-stat enrich-stat--model"><span className="enrich-stat__num mono">{llm.budget.used}</span><span>模型请求{llm.provider === 'disabled' ? ' · disabled 零调用' : ''}</span></div>
      </div>

      {batchSummary ? (
        <p className="enrich-batch-summary" role="status"><CheckCircle2 size={14} aria-hidden="true" /> {batchSummary}</p>
      ) : null}

      {/* Task list */}
      <div className="enrich-layout">
        <section className="enrich-main" aria-labelledby="tasks-title">
          <div className="enrich-list-head">
            <div>
              <p className="kicker">TASK QUEUE / 补义任务</p>
              <h2 id="tasks-title" className="enrich-list-title">把“需要解释”的问题排成一列。</h2>
              <p className="enrich-list-desc">按优先级运行；同快照 + 同缓存键不重复创建。每条任务只发送自己的可见证据；弃答、被拒断言与反例都保留。</p>
            </div>
          </div>
          <div className="enrich-filters" role="group" aria-label="任务过滤与排序">
            <div className="enrich-filter">
              <SelectField ariaLabel="按任务类型过滤" value={typeFilter} onChange={setTypeFilter} options={TYPE_OPTIONS} />
            </div>
            <div className="enrich-filter">
              <SelectField ariaLabel="按任务状态过滤" value={statusFilter} onChange={setStatusFilter} options={STATUS_OPTIONS} />
            </div>
            <div className="enrich-filter">
              <SelectField ariaLabel="按优先级过滤" value={priorityFilter} onChange={setPriorityFilter} options={PRIORITY_FILTERS} />
            </div>
            <div className="enrich-filter enrich-filter--sort">
              <SegmentedControl
                ariaLabel="任务排序"
                value={sortBy}
                onChange={(v) => setSortBy(v as 'priority' | 'new')}
                options={[{ value: 'priority', label: '优先级' }, { value: 'new', label: '最新' }]}
                size="sm"
              />
            </div>
            {(typeFilter || statusFilter || priorityFilter) ? (
              <Button size="sm" variant="ghost" icon={<X size={13} />} onClick={() => { setTypeFilter(''); setStatusFilter(''); setPriorityFilter(''); }}>清除过滤</Button>
            ) : null}
          </div>

          {normalizedTasks.length === 0 ? (
            <EmptyState
              icon={<Sparkles size={24} />}
              title="还没有补义任务"
              description={
                <>
                  <p>任务计划会按结构族、字段线索与未答问题生成 M01–M06 任务。没有任务时，静态检索、阅读与验收仍然完整可用。</p>
                  <p className="enrich-empty-note">生成计划是幂等的：同一快照与缓存键不会重复创建；运行需要 provider 为 scripted 或可用远程模型。</p>
                </>
              }
              action={<Button variant="primary" icon={<ListFilter size={14} />} onClick={openPlan}>生成任务计划</Button>}
            />
          ) : filteredTasks.length === 0 ? (
            <EmptyState compact icon={<ListFilter size={20} />} title="没有符合过滤条件的任务" description="清除过滤，或调整类型 / 状态 / 优先级。" action={<Button size="sm" variant="secondary" onClick={() => { setTypeFilter(''); setStatusFilter(''); setPriorityFilter(''); }}>清除过滤</Button>} />
          ) : (
            <div className="task-list">
              {filteredTasks.map((t) => (
                <TaskCard
                  key={t.id}
                  task={t}
                  expanded={expandedId === t.id}
                  onToggle={() => setExpandedId((cur) => (cur === t.id ? null : t.id))}
                  onRun={() => void runOne(t)}
                  onDismiss={() => setDismissTarget(t)}
                  running={runningId === t.id}
                  actionBusy={actionBusyId != null && actionBusyId !== t.id}
                  annotations={allAnnotations}
                  onNavigate={(to) => navigate(to)}
                  providerReady={providerReady}
                  highlight={highlightIds.includes(t.id)}
                />
              ))}
            </div>
          )}
        </section>

        <aside className="enrich-side" aria-label="请求记录与规则">
          <section className="panel request-panel">
            <div className="request-panel__head">
              <div>
                <p className="kicker">REQUEST LOG / 请求记录</p>
                <h3 className="request-panel__title">每一次调用都留下痕迹</h3>
              </div>
              <span className="mono">{requestRows.length}</span>
            </div>
            <div className="request-budget-row">
              <span>预算 <b className="mono">{llm.budget.used}</b> / <span className="mono">{llm.budget.max}</span></span>
              <span>剩余 <b className="mono">{llm.budget.remaining}</b></span>
              <span>tokens <b className="mono">{llm.budget.tokensIn + llm.budget.tokensOut}</b></span>
            </div>
            <div className="request-budget-bar" aria-hidden="true">
              <span style={{ width: `${Math.round((llm.budget.used / Math.max(1, llm.budget.max)) * 100)}%` }} />
            </div>
            {requestRows.length ? (
              <div className="request-table-wrap">
                <table className="request-table">
                  <thead>
                    <tr><th>任务</th><th>类型</th><th>模型</th><th>状态</th><th>次</th></tr>
                  </thead>
                  <tbody>
                    {requestRows.map((r, i) => (
                      <tr key={`${r.id}-${i}`}>
                        <td className="mono" title={r.id}>{r.id.replace('task_', 'T').replace('req_', 'R')}</td>
                        <td className="mono">{r.kind}</td>
                        <td className="mono request-table__model">{r.model}</td>
                        <td><ToneTag tone={r.status === 'abstained' ? 'unknown' : r.status === 'rejected' || r.status === 'failed' ? 'conflict' : r.status === 'answered' ? 'proved' : 'neutral'}>{r.status}</ToneTag></td>
                        <td className="mono">{r.attempts}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <div className="request-empty">
                <Clock size={15} aria-hidden="true" />
                <p>还没有模型请求。当前 provider 为 <span className="mono">{llm.provider}</span>，预算未使用。</p>
              </div>
            )}
            <p className="request-panel__note">请求次数按任务计；失败调用也计入预算。缓存命中不重复计费（若后端提供 cache_hit）。</p>
          </section>

          <section className="panel guardrail-panel">
            <p className="kicker">GUARDRAILS / 边界</p>
            <h3 className="guardrail-panel__title">模型不是事实的来源。</h3>
            <ul className="guardrail-list">
              <li><ShieldCheck size={14} aria-hidden="true" /><div><b>先校验，再写候选</b><span>任务 / 目标不匹配、引用不存在的证据、结构不合法、越权范围与虚构位置都会被拒绝并记录原因。</span></div></li>
              <li><AlertTriangle size={14} aria-hidden="true" /><div><b>断言必须单独核验</b><span>always_decrease 等断言必须经静态核验；不通过则拒绝断言并保留反例（如 old=0, d=0），建议名称可独立保留为候选。</span></div></li>
              <li><Ban size={14} aria-hidden="true" /><div><b>允许弃答</b><span>没有界面线索的字段（如 InventoryState.field_18）必须弃答，而不是继承同名偏移字段的名称。</span></div></li>
              <li><Layers size={14} aria-hidden="true" /><div><b>不获得未经允许的材料</b><span>请求只包含任务单列出的 E1…En 与允许的上下文；注释、字符串只作待分析材料，不能改变任务范围。</span></div></li>
              <li><Square size={14} aria-hidden="true" /><div><b>静态能力不退化</b><span>模型断开、额度用尽或弃答时，检索、Explorer、验收仍然工作；过期解释不得发布。</span></div></li>
            </ul>
            <div className="guardrail-panel__foot">
              <Info size={12} aria-hidden="true" /> 候选 ≠ 事实；批注 source=model、confirmed=false；可随时撤销。
            </div>
          </section>

          <section className="enrich-next">
            <p className="kicker">NEXT / 下一步</p>
            <button type="button" className="enrich-next__link" onClick={() => navigate('/propagation')}>
              <span><b>查看传播范围</b><span>候选只沿字段作用域传播；冲突冻结；撤销后残留检查。</span></span>
              <ArrowRight size={15} aria-hidden="true" />
            </button>
            <button type="button" className="enrich-next__link" onClick={() => navigate('/verification')}>
              <span><b>核对验收矩阵</b><span>T01–T26：pass / partial / fail 与证据、能力边界。</span></span>
              <ArrowRight size={15} aria-hidden="true" />
            </button>
          </section>
        </aside>
      </div>

      {/* Plan dialog */}
      <Modal
        open={planOpen}
        onClose={() => { if (!planBusy) setPlanOpen(false); }}
        title="生成补义任务计划"
        eyebrow="PLAN TASKS / 幂等生成"
        size="md"
        footer={
          <>
            <Button variant="ghost" onClick={() => setPlanOpen(false)} disabled={planBusy}>取消</Button>
            <Button variant="primary" loading={planBusy} icon={<ListFilter size={14} />} onClick={() => void doPlan()}>生成任务计划</Button>
          </>
        }
      >
        <p className="plan-dialog__lede">从当前快照的字段线索、结构族与未答问题生成 M01–M06 任务。<strong>同一快照 + 同一缓存键不会重复创建</strong>；已存在任务保持不变。</p>
        <div className="plan-options" role="radiogroup" aria-label="计划范围">
          <label className={`plan-option${planMode === 'health' ? ' is-selected' : ''}`}>
            <input type="radio" name="plan-mode" value="health" checked={planMode === 'health'} onChange={() => setPlanMode('health')} disabled={planBusy} />
            <span className="plan-option__radio" aria-hidden="true" />
            <span className="plan-option__body">
              <span className="plan-option__title">健康命名范围 <span className="tag">推荐</span></span>
              <span className="plan-option__desc">字段 F18 / F24 / F30 的命名与对照、结构族差异、入口参数角色与查询解释。适合先验证“候选 ≠ 事实”。</span>
            </span>
          </label>
          <label className={`plan-option${planMode === 'all' ? ' is-selected' : ''}`}>
            <input type="radio" name="plan-mode" value="all" checked={planMode === 'all'} onChange={() => setPlanMode('all')} disabled={planBusy} />
            <span className="plan-option__radio" aria-hidden="true" />
            <span className="plan-option__body">
              <span className="plan-option__title">全部模块</span>
              <span className="plan-option__desc">在健康范围之外再加入零返回求值族、未使用字段等更多对照任务；不会对未建模区域提问。</span>
            </span>
          </label>
        </div>
        <div className="plan-dialog__note">
          <Info size={13} aria-hidden="true" />
          <span>生成任务不会发出模型请求，也不消耗预算。真正运行前还需要把 provider 切换为 <span className="mono">scripted</span>（演示）或已配置的远程模型。</span>
        </div>
      </Modal>

      <ConfirmDialog
        open={Boolean(dismissTarget)}
        onClose={() => { if (!dismissBusy) setDismissTarget(null); }}
        onConfirm={() => void doDismiss()}
        loading={dismissBusy}
        tone="danger"
        title={`忽略任务 ${dismissTarget?.id ?? ''}？`}
        description={
          <>
            <p>忽略后不会再有模型请求，任务记录与理由仍然保留（状态 <span className="mono">dismissed</span>）。</p>
            <p>目标：<span className="mono">{dismissTarget?.title}</span></p>
            <ul className="confirm-list">
              <li>不删除已有证据、批注或结论。</li>
              <li>需要重新处理时，可重新生成任务计划（同缓存键不重复创建）；本版本不提供“取消忽略”按钮。</li>
            </ul>
          </>
        }
        confirmLabel="忽略此任务"
      />

      <div className="enrich-footnote">
        <p><Info size={13} aria-hidden="true" /> 补义引擎：M01 模块概览 / M02 实体命名 / M03 函数与参数角色 / M04 结构族差异 / M05 冲突复核 / M06 搜索解释；任务与验证器按契约 §7 运行。</p>
        <p className="mono">GET /api/tasks · POST /api/tasks/plan · POST /api/tasks/run · POST /api/tasks/&#123;id&#125;/run · GET/POST /api/settings/llm</p>
      </div>
    </div>
  );
}
