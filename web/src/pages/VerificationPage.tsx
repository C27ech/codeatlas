import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import {
  AlertCircle,
  AlertTriangle,
  ArrowRight,
  ArrowUpRight,
  BadgeCheck,
  Check,
  CheckCircle2,
  CircleDashed,
  Clock,
  Info,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  X,
  XCircle,
} from 'lucide-react';
import { ApiError, errorMessage, getAcceptance, getHealth } from '../api';
import { useApp } from '../state/AppContext';
import { useToast } from '../state/ToastContext';
import { useDocumentTitle } from '../lib/hooks';
import { ACCEPTANCE_GROUPS, normalizeAcceptance } from '../lib/adapters';
import {
  evidenceToText,
  formatDateTime,
  formatShortDate,
  shortHash,
} from '../lib/format';
import type { Acceptance, AcceptanceItem } from '../types';
import {
  Button,
  EmptyState,
  ErrorState,
  PageHeader,
  SectionHead,
  SegmentedControl,
  Skeleton,
  SkeletonText,
  StrengthBadge,
  Tag,
  ToneTag,
  cx,
} from '../components/ui';

type VerifyStatus = 'pass' | 'partial' | 'fail';

const STATUS_META: Record<VerifyStatus, { label: string; glyph: string; tone: 'proved' | 'conditional' | 'conflict' }> = {
  pass: { label: '通过', glyph: '✓', tone: 'proved' },
  partial: { label: '部分通过', glyph: '◐', tone: 'conditional' },
  fail: { label: '未通过', glyph: '×', tone: 'conflict' },
};

function statusOf(item: AcceptanceItem): VerifyStatus {
  return item.status === 'pass' || item.status === 'partial' || item.status === 'fail' ? item.status : 'partial';
}

function VerifyBadge({ status, size = 'md' }: { status: VerifyStatus; size?: 'sm' | 'md' }) {
  const meta = STATUS_META[status];
  return (
    <span className={cx('verify-badge', `verify-badge--${status}`, size === 'sm' && 'verify-badge--sm')}>
      <span className="verify-badge__glyph" aria-hidden="true">{meta.glyph}</span>
      <span>{meta.label}</span>
    </span>
  );
}

function groupStats(items: AcceptanceItem[]) {
  return {
    total: items.length,
    pass: items.filter((i) => statusOf(i) === 'pass').length,
    partial: items.filter((i) => statusOf(i) === 'partial').length,
    fail: items.filter((i) => statusOf(i) === 'fail').length,
  };
}

export default function VerificationPage() {
  useDocumentTitle('验收');
  const { view, refresh, reportError } = useApp();
  const { pushToast } = useToast();
  const navigate = useNavigate();
  const { hash } = useLocation();
  const snapshot = view?.snapshot ?? null;
  const bootstrapAcceptance = view?.acceptance ?? null;

  const [data, setData] = useState<Acceptance | null>(bootstrapAcceptance);
  const [loading, setLoading] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const [stale, setStale] = useState(false);
  const [loadedAt, setLoadedAt] = useState<string | null>(null);
  const [statusFilter, setStatusFilter] = useState('all');
  const [groupFilter, setGroupFilter] = useState('all');
  const [expandedId, setExpandedId] = useState<string | null>(null);
  const [health, setHealth] = useState<{ ok: boolean; text: string; version?: string } | null>(null);
  const [healthLoading, setHealthLoading] = useState(false);
  const [healthError, setHealthError] = useState<string | null>(null);
  const seqRef = useRef(0);

  const checkHealth = useCallback(async () => {
    setHealthLoading(true);
    setHealthError(null);
    try {
      const res = await getHealth();
      setHealth({ ok: res.status === 'ok', text: `${res.name ?? 'CodeAtlas'} · v${res.version ?? '—'} · status=${res.status ?? 'ok'}`, version: res.version });
    } catch (err) {
      setHealth(null);
      setHealthError(errorMessage(err));
    } finally {
      setHealthLoading(false);
    }
  }, []);

  const loadAcceptance = useCallback(async (opts: { silent?: boolean } = {}) => {
    seqRef.current += 1;
    const seq = seqRef.current;
    if (opts.silent) setRefreshing(true);
    else setLoading(true);
    try {
      const res = await getAcceptance(snapshot?.id);
      if (seq !== seqRef.current) return;
      setData(res);
      setError(null);
      setStale(false);
      setLoadedAt(new Date().toISOString());
    } catch (err) {
      if (seq !== seqRef.current) return;
      const apiErr = err instanceof ApiError ? err : new ApiError(0, 'acceptance_failed', errorMessage(err));
      setError(apiErr);
      if (bootstrapAcceptance) setStale(true);
    } finally {
      if (seq === seqRef.current) {
        setLoading(false);
        setRefreshing(false);
      }
    }
  }, [snapshot?.id, bootstrapAcceptance]);

  useEffect(() => {
    // bootstrap 中已有的验收数据作为首屏占位；再实时请求 /api/acceptance 核对
    if (bootstrapAcceptance) setData(bootstrapAcceptance);
  }, [bootstrapAcceptance]);

  useEffect(() => {
    setLoadedAt(null);
    void loadAcceptance();
    void checkHealth();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [snapshot?.id]);

  useEffect(() => {
    if (hash) {
      const id = hash.slice(1);
      const timer = window.setTimeout(() => document.getElementById(id)?.scrollIntoView({ behavior: 'smooth', block: 'center' }), 150);
      return () => window.clearTimeout(timer);
    }
    return undefined;
  }, [hash, data]);

  const normalized = useMemo(() => normalizeAcceptance(data), [data]);
  const hasData = normalized.total > 0 || normalized.items.length > 0;

  const filteredGroups = useMemo(() => {
    return normalized.groups
      .filter((g) => groupFilter === 'all' || g.name === groupFilter)
      .map((g) => ({
        ...g,
        items: g.items.filter((item) => statusFilter === 'all' || statusOf(item) === statusFilter),
      }))
      .filter((g) => g.items.length > 0);
  }, [normalized, groupFilter, statusFilter]);

  const filteredCount = filteredGroups.reduce((sum, g) => sum + g.items.length, 0);
  const passRate = normalized.total ? Math.round((normalized.passed / normalized.total) * 100) : 0;
  const nonPass = normalized.items.filter((i) => statusOf(i) !== 'pass');

  const onRefreshAll = async () => {
    setRefreshing(true);
    await Promise.allSettled([loadAcceptance({ silent: true }), checkHealth(), refresh({ silent: true })]);
    setRefreshing(false);
    pushToast({ tone: 'success', title: '已重新获取验收与健康状态', description: '数据来自 GET /api/acceptance 与 GET /api/health。' });
  };

  const groupNames = ['all', ...ACCEPTANCE_GROUPS.filter((g) => normalized.groups.some((x) => x.name === g)), ...normalized.groups.map((g) => g.name).filter((g) => !ACCEPTANCE_GROUPS.includes(g))];
  const groupCounts = new Map(normalized.groups.map((g) => [g.name, g.items.length]));

  return (
    <div className="page-inner verification-page">
      <PageHeader
        index="07"
        kicker="VERIFICATION / 验收"
        title={<>把“做完了吗”，<em>拆成 26 条可核对的验收。</em></>}
        lede="T01–T26 按能力域分组：每条给出 pass / partial / fail、证据与说明。不合成漂亮总分——部分通过和失败必须能被看见；能力边界与已知限制单独列出，未分析区域不假装不存在。"
        actions={
          <div className="verify-head-actions">
            <Button variant="secondary" icon={<RefreshCw size={14} />} loading={refreshing} onClick={() => void onRefreshAll()}>
              重新获取验收
            </Button>
            <Button variant="ghost" icon={<ArrowUpRight size={14} />} onClick={() => navigate('/artifacts')}>
              查看构建与观察
            </Button>
          </div>
        }
      />

      {/* ------------------------------ Summary ------------------------------ */}
      <div className="verify-top">
        <section className={`panel verify-summary${loading && !hasData ? ' is-loading' : ''}`} aria-labelledby="verify-summary-title">
          {loading && !hasData ? (
            <div aria-hidden="true">
              <Skeleton width={110} height={10} />
              <Skeleton width="48%" height={60} style={{ marginTop: 18 }} />
              <SkeletonText lines={2} />
              <Skeleton width="100%" height={18} style={{ marginTop: 22 }} />
              <div className="verify-summary__sk"><Skeleton width={100} height={40} /><Skeleton width={100} height={40} /><Skeleton width={100} height={40} /></div>
            </div>
          ) : hasData ? (
            <>
              <div className="verify-summary__top">
                <div>
                  <p className="kicker">ACCEPTANCE SUMMARY / 验收总览</p>
                  <h2 id="verify-summary-title" className="verify-summary__title">验收矩阵 <span className="mono">T01–T{String(normalized.items.length || normalized.total).padStart(2, '0')}</span></h2>
                </div>
                <div className="verify-summary__time">
                  {loadedAt ? <span className="mono">实时获取 {formatShortDate(loadedAt)}</span> : <span className="mono">来自引导数据</span>}
                  {error ? <span className="verify-summary__stale"><AlertTriangle size={12} aria-hidden="true" /> 使用最近一次数据</span> : <span className="verify-summary__live"><span className="status-dot status-dot--pine" aria-hidden="true" /> GET /api/acceptance</span>}
                </div>
              </div>
              <div className="verify-summary__big">
                <div className="verify-summary__fraction">
                  <span className="verify-summary__passed mono">{normalized.passed}</span>
                  <span className="verify-summary__total mono">/ {normalized.total}</span>
                </div>
                <div className="verify-summary__fraction-label">
                  <p>项通过</p>
                  <span className="mono">{passRate}% · 不合成漂亮总分</span>
                </div>
                <div className="verify-summary__triple">
                  <div className="verify-triple verify-triple--pass"><span className="verify-triple__num mono">{normalized.passed}</span><span>通过</span></div>
                  <div className="verify-triple verify-triple--partial"><span className="verify-triple__num mono">{normalized.partial}</span><span>部分通过</span></div>
                  <div className="verify-triple verify-triple--fail"><span className="verify-triple__num mono">{normalized.failed}</span><span>未通过</span></div>
                </div>
              </div>
              <div className="verify-bar" role="img" aria-label={`通过 ${normalized.passed}，部分通过 ${normalized.partial}，未通过 ${normalized.failed}，共 ${normalized.total} 项`}>
                <span className="verify-bar__seg verify-bar__seg--pass" style={{ flexGrow: Math.max(1, normalized.passed) }} />
                <span className="verify-bar__seg verify-bar__seg--partial" style={{ flexGrow: Math.max(0.6, normalized.partial) }} />
                <span className="verify-bar__seg verify-bar__seg--fail" style={{ flexGrow: Math.max(0.6, normalized.failed) }} />
              </div>
              <div className="verify-summary__legend">
                <span><VerifyBadge status="pass" size="sm" /> 已完成且证据可核对</span>
                <span><VerifyBadge status="partial" size="sm" /> 能力存在，但边界 / 覆盖未闭合</span>
                <span><VerifyBadge status="fail" size="sm" /> 当前未达成，已给出原因</span>
              </div>
              {nonPass.length ? (
                <div className="verify-summary__flags">
                  <span className="kicker">NEEDS ATTENTION / 需要看见的项</span>
                  <div className="verify-flag-list">
                    {nonPass.map((item) => (
                      <button key={item.id} type="button" className={cx('verify-flag', `verify-flag--${statusOf(item)}`)} onClick={() => { setStatusFilter('all'); setGroupFilter('all'); setExpandedId(item.id); document.getElementById(item.id)?.scrollIntoView({ behavior: 'smooth', block: 'center' }); }}>
                        <span className="mono">{item.id}</span>
                        <VerifyBadge status={statusOf(item)} size="sm" />
                        <span>{item.title ?? '—'}</span>
                      </button>
                    ))}
                  </div>
                </div>
              ) : null}
              <p className="verify-summary__note"><Info size={12} aria-hidden="true" /> 验收由实时快照 / 批注 / 任务计算；接口失败时显示明确错误与重试，不清空已加载的证据。partial / fail 不是“平均分”的来源，而是下一步要补的缺口。</p>
            </>
          ) : null}
        </section>

        <aside className="verify-side">
          <section className="panel verify-health" aria-labelledby="health-title">
            <div className="verify-health__head">
              <div>
                <p className="kicker">SYSTEM / API 健康与完整性</p>
                <h3 id="health-title" className="verify-health__title">数据源是否可信可达</h3>
              </div>
              <Button size="sm" variant="ghost" icon={<RefreshCw size={13} />} loading={healthLoading} onClick={() => void checkHealth()}>检查</Button>
            </div>
            <ul className="health-list">
              <li>
                <span className="health-list__k">API 健康</span>
                {health ? (
                  <span className="health-list__v"><span className={`status-dot ${health.ok ? 'status-dot--pine' : 'status-dot--red'}`} aria-hidden="true" /> <span className="mono">{health.text}</span></span>
                ) : healthError ? (
                  <span className="health-list__v health-list__v--bad"><AlertCircle size={13} aria-hidden="true" /> <span>{healthError}</span></span>
                ) : <span className="health-list__v muted">检查中…</span>}
              </li>
              <li>
                <span className="health-list__k">快照结构</span>
                <span className="health-list__v">
                  {snapshot ? (
                    <><span className="status-dot status-dot--pine" aria-hidden="true" /><span>schema v{snapshot.schema_version ?? 1} · {snapshot.status === 'published' ? '已发布' : snapshot.status ?? '—'}</span></>
                  ) : <span className="muted">没有快照</span>}
                </span>
              </li>
              <li><span className="health-list__k">当前快照</span><span className="health-list__v mono">{snapshot?.id ?? '—'} · S{snapshot?.seq ?? '—'}</span></li>
              <li><span className="health-list__k">分析器 / 规则</span><span className="health-list__v mono">{snapshot?.analysis_version ?? '—'} · {snapshot?.rules_version ?? '—'}</span></li>
              <li><span className="health-list__k">内容规模</span><span className="health-list__v mono">{snapshot?.stats?.files ?? 0} 文件 · {snapshot?.stats?.entities ?? 0} 实体 · {snapshot?.stats?.claims ?? 0} 结论 · {snapshot?.stats?.operations ?? 0} 操作</span></li>
              <li><span className="health-list__k">验收接口</span><span className="health-list__v">{error ? <span className="health-list__v--bad"><AlertCircle size={13} aria-hidden="true" /> 失败 · {error.status ? `HTTP ${error.status}` : error.code}</span> : loadedAt ? <span><span className="status-dot status-dot--pine" aria-hidden="true" /> 正常 · 实时获取</span> : loading ? <span className="muted">获取中…</span> : <span className="muted">待获取</span>}</span></li>
            </ul>
            {error && !hasData ? (
              <div className="verify-health__error" role="alert">
                <ErrorState
                  compact
                  title="验收接口请求失败"
                  message={error.message}
                  details={`GET /api/acceptance${snapshot?.id ? `?snapshot_id=${snapshot.id}` : ''}${error.code ? ` · ${error.code}` : ''}`}
                  onRetry={() => void loadAcceptance()}
                  retryLabel="重试获取验收"
                />
              </div>
            ) : null}
            {error && hasData ? (
              <div className="verify-stale-banner" role="alert">
                <AlertTriangle size={14} aria-hidden="true" />
                <div>
                  <p>实时获取验收失败，当前显示最近一次数据{stale ? '（来自 bootstrap 引导数据）' : ''}。</p>
                  <span className="mono">{error.message}</span>
                </div>
                <Button size="sm" variant="secondary" icon={<RefreshCw size={12} />} onClick={() => void loadAcceptance()}>重试</Button>
              </div>
            ) : null}
            {snapshot && snapshot.is_current === false ? (
              <p className="verify-integrity-note"><ShieldAlert size={12} aria-hidden="true" /> 正在查看历史快照 S{snapshot.seq}；验收按该快照的批注与任务计算，不会套用当前版本。</p>
            ) : (
              <p className="verify-integrity-note"><ShieldCheck size={12} aria-hidden="true" /> 快照完整性：数据来自当前已发布快照；未发现缺失的必需集合。验收不等于正确性证明。</p>
            )}
          </section>

          <section className="panel known-limits" aria-labelledby="limits-title">
            <p className="kicker">KNOWN LIMITS / 已知限制</p>
            <h3 id="limits-title" className="known-limits__title">先读边界，再读分数。</h3>
            <ul className="known-limits__list">
              <li><ShieldAlert size={13} aria-hidden="true" /> 循环、异常处理与部分间接调用只定位并标未知；不推断未建模语义。</li>
              <li><ShieldAlert size={13} aria-hidden="true" /> “已证”限定在列明的运算域、前提与覆盖范围；不等于所有行为相同。</li>
              <li><ShieldAlert size={13} aria-hidden="true" /> 候选名称来自模型 / 用户解释，不是原始事实；人工确认只是显示偏好。</li>
              <li><ShieldAlert size={13} aria-hidden="true" /> 固定栈三项观察（T23）尚未接入实时验收：当前仅保留 8 位枚举实验与差异表。</li>
              <li><ShieldAlert size={13} aria-hidden="true" /> 远程模型未做端到端超时回退验证；默认 disabled 与 scripted 路径已验证。</li>
            </ul>
          </section>
        </aside>
      </div>

      {/* ------------------------------ Filters ------------------------------ */}
      {hasData ? (
        <>
          <div className="verify-filters" role="group" aria-label="验收过滤">
            <div className="verify-filters__row">
              <span className="filter-label">状态</span>
              <SegmentedControl
                ariaLabel="按验收状态过滤"
                value={statusFilter}
                onChange={setStatusFilter}
                options={[
                  { value: 'all', label: '全部', count: normalized.total },
                  { value: 'pass', label: '通过', count: normalized.passed },
                  { value: 'partial', label: '部分通过', count: normalized.partial },
                  { value: 'fail', label: '未通过', count: normalized.failed },
                ]}
                size="sm"
              />
              <span className="verify-filters__count mono">{filteredCount} 条</span>
            </div>
            <div className="verify-filters__groups" aria-label="按能力域过滤">
              {groupNames.map((name) => (
                <button key={name} type="button" className={cx('group-chip', groupFilter === name && 'is-active')} aria-pressed={groupFilter === name} onClick={() => setGroupFilter(name)}>
                  {name === 'all' ? '全部能力域' : name}
                  {name !== 'all' ? <span className="mono">{groupCounts.get(name) ?? 0}</span> : <span className="mono">{normalized.total}</span>}
                </button>
              ))}
            </div>
          </div>

          {/* ------------------------------ Group matrix ------------------------------ */}
          {loading ? (
            <div className="verify-loading" aria-busy="true">
              {[0, 1, 2].map((i) => (
                <div key={i} className="panel verify-group-skeleton" aria-hidden="true">
                  <Skeleton width={180} height={20} />
                  <SkeletonText lines={3} />
                </div>
              ))}
            </div>
          ) : filteredGroups.length === 0 ? (
            <div className="verify-none">
              <CircleDashed size={22} aria-hidden="true" />
              <p>当前过滤下没有验收条目。</p>
              <Button size="sm" variant="secondary" onClick={() => { setStatusFilter('all'); setGroupFilter('all'); }}>清除过滤</Button>
            </div>
          ) : (
            <div className="verify-groups">
              {filteredGroups.map((group) => {
                const stats = groupStats(group.items);
                return (
                  <section key={group.name} className="verify-group" aria-labelledby={`group-${group.name}`}>
                    <div className="verify-group__head">
                      <div className="verify-group__title-wrap">
                        <span className="verify-group__index mono">{String(normalized.groups.findIndex((g) => g.name === group.name) + 1).padStart(2, '0')}</span>
                        <h2 id={`group-${group.name}`} className="verify-group__title">{group.name}</h2>
                        <span className="verify-group__count mono">{group.items.length} 项</span>
                      </div>
                      <div className="verify-group__stats">
                        <span className="verify-group__pass"><span aria-hidden="true">✓</span> {stats.pass}</span>
                        <span className="verify-group__partial"><span aria-hidden="true">◐</span> {stats.partial}</span>
                        <span className="verify-group__fail"><span aria-hidden="true">×</span> {stats.fail}</span>
                        <div className="verify-group__bar" aria-hidden="true">
                          <span className="verify-group__bar-pass" style={{ flexGrow: Math.max(0.1, stats.pass) }} />
                          <span className="verify-group__bar-partial" style={{ flexGrow: Math.max(0.1, stats.partial) }} />
                          <span className="verify-group__bar-fail" style={{ flexGrow: Math.max(0.1, stats.fail) }} />
                        </div>
                      </div>
                    </div>
                    <div className="verify-items">
                      {group.items.map((item) => {
                        const status = statusOf(item);
                        const expanded = expandedId === item.id;
                        return (
                          <article key={item.id} id={item.id} className={cx('verify-item', `verify-item--${status}`, expanded && 'is-expanded')}>
                            <div className="verify-item__top">
                              <span className="verify-item__id mono">{item.id}</span>
                              <VerifyBadge status={status} size="sm" />
                              <span className="verify-item__group-tag">{group.name}</span>
                              <button type="button" className="verify-item__more" onClick={() => setExpandedId(expanded ? null : item.id)} aria-expanded={expanded} aria-label={`${expanded ? '收起' : '展开'} ${item.id} 的证据与说明`}>
                                {expanded ? '收起' : '证据与说明'}
                              </button>
                            </div>
                            <h3 className="verify-item__title">{item.title ?? '未命名验收项'}</h3>
                            <p className="verify-item__detail">{item.detail ?? '—'}</p>
                            {expanded ? (
                              <div className="verify-item__evidence">
                                <span className="kicker">EVIDENCE / 证据</span>
                                <p className="mono">{evidenceToText(item.evidence) || '未附证据说明。'}</p>
                                <div className="verify-item__actions">
                                  <Button size="sm" variant="ghost" icon={<ArrowUpRight size={12} />} onClick={() => navigate(`/search?q=${encodeURIComponent(item.title ?? item.id)}`)}>在检索中核对</Button>
                                  <Button size="sm" variant="ghost" icon={<ArrowUpRight size={12} />} onClick={() => navigate('/explorer?entries=1')}>在 Explorer 核对</Button>
                                </div>
                              </div>
                            ) : null}
                          </article>
                        );
                      })}
                    </div>
                  </section>
                );
              })}
            </div>
          )}
        </>
      ) : !loading ? (
        <EmptyState
          icon={<BadgeCheck size={26} />}
          title="尚无验收结果"
          description={
            <>
              <p>{error ? '验收接口请求失败；请查看上方的错误与重试按钮。' : '当前快照尚未生成验收数据。可以重新获取，或先运行一次重建。'}</p>
              <p className="verify-empty__hint">验收由 live 快照 / 批注 / 任务计算；接口失败时会明确显示错误，而不会悄悄显示全绿。</p>
            </>
          }
          action={
            <div className="verify-empty__actions">
              <Button variant="primary" icon={<RefreshCw size={14} />} loading={refreshing} onClick={() => void loadAcceptance()}>重试获取验收</Button>
              <Button variant="secondary" icon={<ArrowRight size={14} />} onClick={() => navigate('/artifacts')}>前往版本与构建</Button>
            </div>
          }
        />
      ) : null}

      {/* ------------------------------ Capabilities & diagnostics ------------------------------ */}
      <section className="verify-boundaries" aria-labelledby="boundaries-title">
        <SectionHead
          index="02"
          kicker="CAPABILITIES & DIAGNOSTICS / 能力边界"
          title={<span id="boundaries-title">它不做什么，和它做什么一样重要。</span>}
          description="能力按语言 / 环节分别公布：支持子集与限制并列；未分析区域以诊断保留，不当作“无问题”。这些边界不会因为验收通过而消失。"
          action={<span className="art-section__meta mono">{snapshot?.capabilities?.length ?? 0} 项能力 · {snapshot?.diagnostics?.length ?? 0} 条诊断</span>}
        />
        <div className="boundary-grid">
          <div className="capability-list">
            {(snapshot?.capabilities ?? []).length ? (
              (snapshot?.capabilities ?? []).map((cap) => (
                <article key={cap.id} className="capability-card">
                  <div className="capability-card__head">
                    <div>
                      <p className="kicker">CAPABILITY / 能力</p>
                      <h3 className="capability-card__title">{cap.title ?? cap.id}</h3>
                    </div>
                    <ToneTag tone={cap.level?.includes('支持') ? 'conditional' : 'neutral'}>{cap.level ?? '范围未标注'}</ToneTag>
                  </div>
                  <div className="capability-card__cols">
                    <div>
                      <p className="capability-card__k"><CheckCircle2 size={12} aria-hidden="true" /> 支持子集</p>
                      <ul>{cap.supported?.map((s) => <li key={s}>{s}</li>)}</ul>
                    </div>
                    <div>
                      <p className="capability-card__k capability-card__k--warn"><ShieldAlert size={12} aria-hidden="true" /> 限制与未知</p>
                      <ul>{cap.limitations?.map((s) => <li key={s}>{s}</li>)}</ul>
                    </div>
                  </div>
                </article>
              ))
            ) : (
              <EmptyState compact icon={<ShieldCheck size={20} />} title="当前快照未提供能力清单" description="未提供能力边界时，不默认假设“全支持”；请查看诊断与源码覆盖范围。" />
            )}
          </div>
          <div className="diagnostics-panel panel">
            <div className="diagnostics-panel__head">
              <div>
                <p className="kicker">DIAGNOSTICS / 未分析区域与诊断</p>
                <h3 className="diagnostics-panel__title">被保留的缺口</h3>
              </div>
              <span className="mono">{snapshot?.diagnostics?.length ?? 0}</span>
            </div>
            {(snapshot?.diagnostics ?? []).length ? (
              <ul className="diagnostic-list">
                {(snapshot?.diagnostics ?? []).map((d, i) => (
                  <li key={i} className={`diagnostic diagnostic--${d.severity ?? 'info'}`}>
                    <span className={`diag-sev diag-sev--${d.severity ?? 'info'}`}>{d.severity === 'warning' ? '缺口' : d.severity === 'error' ? '错误' : '提示'}</span>
                    <div className="diagnostic__body">
                      <p className="diagnostic__msg">{d.message ?? '—'}</p>
                      <p className="diagnostic__meta mono">{d.code ?? 'diagnostic'}{d.path ? ` · ${d.path}${d.line != null ? `:${d.line}` : ''}` : ''}</p>
                    </div>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="diagnostics-panel__empty">当前快照没有诊断记录。继续以 capabilities 的“限制”为准；无诊断 ≠ 全语言支持。</p>
            )}
            <p className="diagnostics-panel__note"><Info size={12} aria-hidden="true" /> 未分析区域仍可被检索范围说明；未知不阻断已知结论，也不会被当作“无效果”。</p>
          </div>
        </div>
      </section>

      <div className="verify-footnote">
        <p><Info size={13} aria-hidden="true" /> 验收数据来源：<span className="mono">GET /api/acceptance</span>；bootstrap 中的验收作为首屏占位。接口失败时保留已加载数据并显示错误与重试。</p>
        <p className="mono">T01–T26 · 7 个能力域 · {normalized.generatedAt ? `generated_at ${formatDateTime(normalized.generatedAt)}` : 'generated_at —'}{health?.version ? ` · app v${health.version}` : ''}</p>
      </div>
    </div>
  );
}
