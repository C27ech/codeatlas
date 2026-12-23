import { useMemo, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import {
  ArrowRight,
  ArrowUpRight,
  BadgeCheck,
  ChevronDown,
  Clock,
  FileCode2,
  History,
  Layers,
  RefreshCw,
  RotateCcw,
  ShieldAlert,
  Sparkles,
  Tags,
  Terminal,
} from 'lucide-react';
import { useApp } from '../state/AppContext';
import { useToast } from '../state/ToastContext';
import { useDocumentTitle } from '../lib/hooks';
import {
  activityKindMeta,
  normalizeAcceptance,
  normalizeTask,
  viewBootstrap,
} from '../lib/adapters';
import {
  formatDateTime,
  formatDuration,
  formatShortDate,
  hexAddress,
  kindLabel,
  langLabel,
  shortHash,
  strengthMeta,
  strengthSortKey,
  type Tone,
} from '../lib/format';
import { QUICK_QUESTIONS } from '../lib/nav';
import { rebuildSnapshot } from '../api';
import type { Claim, Entity } from '../types';
import {
  Button,
  ConfirmDialog,
  EmptyState,
  SectionHead,
  Skeleton,
  StrengthBadge,
  Tag,
  ToneTag,
  cx,
} from '../components/ui';
import { ClaimBlock } from '../components/EvidenceView';

const ENTRY_PRIORITY: Record<string, number> = {
  keep_effect: 100, same_result: 94, called_once: 90, update_health: 88, called_twice: 82,
  external: 78, choice: 74, split_same: 72, fixed: 66, take_damage: 62, update_shield: 57,
  update_inventory: 54, read_health_bar: 50, square: 46, twice: 40, apply: 36,
};

function entryScore(entity: Entity): number {
  const base = ENTRY_PRIORITY[entity.name] ?? 30;
  let bonus = 0;
  if (entity.language === 'python') bonus += 20;
  if (entity.build_id === 'arm64-o2') bonus += 16;
  if (entity.build_id === 'x86_64-o2') bonus += 10;
  if (entity.optimization === 'O0') bonus -= 6;
  if (entity.name === 'apply') bonus -= 20;
  return base + bonus;
}

function claimStrengthSummary(claims: Claim[]): { strength: string; label: string; count: number; tone: Tone }[] {
  const order = ['proved', 'conditional', 'observed', 'candidate', 'unknown', 'conflict'];
  const counts = new Map<string, number>();
  for (const c of claims) counts.set(String(c.strength ?? 'unknown'), (counts.get(String(c.strength ?? 'unknown')) ?? 0) + 1);
  return order.map((key) => ({ strength: key, label: strengthMeta(key).label, count: counts.get(key) ?? 0, tone: strengthMeta(key).tone }));
}

export default function DashboardPage() {
  useDocumentTitle('总览');
  const { view, bootstrap, refresh, reportError } = useApp();
  const { pushToast } = useToast();
  const navigate = useNavigate();
  const [confirmFull, setConfirmFull] = useState(false);
  const [rebuilding, setRebuilding] = useState<'incremental' | 'full' | null>(null);

  const snapshot = view?.snapshot ?? null;
  const stats = snapshot?.stats ?? {};
  const claims = snapshot?.claims ?? [];
  const entities = snapshot?.entities ?? [];
  const builds = snapshot?.builds ?? [];
  const allAnnotations = view?.allAnnotations ?? [];
  const tasks = view?.tasks ?? [];
  const activity = (view?.activity ?? []).slice().sort((a, b) => String(b.at ?? '').localeCompare(String(a.at ?? '')));
  const acceptance = useMemo(() => normalizeAcceptance(view?.acceptance), [view?.acceptance]);
  const modelRequests = stats.model_requests ?? view?.llm.budget.used ?? 0;
  const isHistory = Boolean(snapshot && bootstrap?.current_snapshot_id && snapshot.id !== bootstrap.current_snapshot_id);

  const strengthRows = useMemo(() => claimStrengthSummary(claims), [claims]);
  const totalClaims = strengthRows.reduce((sum, r) => sum + r.count, 0) || 1;

  const featuredClaims = useMemo(() => {
    const find = (suffix: string, predicates: string[]) => claims.find((c) => {
      const subj = String(c.subject ?? '');
      const pred = String(c.predicate ?? '');
      const subjOk = suffix.startsWith('asm:') || suffix.startsWith('fn:') ? subj.includes(suffix) : subj.endsWith(suffix);
      return subjOk && predicates.includes(pred);
    });
    const picks = [
      find(':keep_effect', ['normal_return']),
      find(':update_health', ['strict_decrease', 'write_effect', 'clamp_lower_bound', 'lower_bound']),
      find('asm:arm64-o2:same_result', ['normal_return', 'value_relation']),
      find(':probe_core', ['proof_gap']),
      find('asm:arm64-o2:same_result', ['assembly_transfer', 'call_presence']),
      find('asm:arm64-o2:split_same', ['normal_return', 'value_relation']),
    ].filter((c): c is Claim => Boolean(c));
    const fallback = [...claims]
      .filter((c) => c.predicate !== 'analysis_unknown')
      .sort((a, b) => strengthSortKey(a.strength) - strengthSortKey(b.strength))
      .slice(0, 10);
    const unique: Claim[] = [];
    const subjects = new Set<string>();
    for (const c of [...picks, ...fallback]) {
      if (unique.some((u) => u.id === c.id)) continue;
      if (unique.length < 4 && subjects.has(String(c.subject ?? '')) && picks.length >= 2) continue;
      unique.push(c);
      subjects.add(String(c.subject ?? ''));
      if (unique.length >= 4) break;
    }
    return unique.slice(0, 4);
  }, [claims]);

  const entries = useMemo(() => {
    const list = entities.filter((e) => e.is_entry_candidate && e.kind === 'function');
    return list.sort((a, b) => entryScore(b) - entryScore(a) || a.name.localeCompare(b.name));
  }, [entities]);
  const topEntries = entries.slice(0, 8);
  const asmEntryCount = entries.filter((e) => e.language === 'assembly').length;

  const candidateFields = useMemo(() => {
    const eff = snapshot?.effective_labels?.entities ?? {};
    return Object.entries(eff)
      .filter(([, v]) => v.display_name || v.has_conflict)
      .map(([id, v]) => ({ id, label: v, entity: entities.find((e) => e.id === id), anns: allAnnotations.filter((a) => (v.annotation_ids ?? []).includes(a.id)) }));
  }, [snapshot, entities, allAnnotations]);

  const pendingTasks = useMemo(
    () => tasks.map((t) => normalizeTask(t, allAnnotations)).filter((t) => ['pending', 'queued'].includes(t.status)).sort((a, b) => b.priorityValue - a.priorityValue),
    [tasks, allAnnotations],
  );
  const doneTaskCount = tasks.filter((t) => ['answered', 'abstained', 'rejected', 'conflict', 'need_evidence', 'failed'].includes(String(t.status))).length;
  const activeAnnCount = allAnnotations.filter((a) => a.status === 'active').length;
  const revokedAnnCount = allAnnotations.filter((a) => a.status === 'revoked').length;

  const languages = useMemo(() => {
    const map = new Map<string, { files: number; entities: number }>();
    for (const f of snapshot?.files ?? []) {
      const lang = f.language ?? 'text';
      const cur = map.get(lang) ?? { files: 0, entities: 0 };
      cur.files += 1;
      map.set(lang, cur);
    }
    for (const e of entities) {
      if (!e.language) continue;
      const cur = map.get(e.language) ?? { files: 0, entities: 0 };
      cur.entities += 1;
      map.set(e.language, cur);
    }
    return Array.from(map.entries()).sort((a, b) => b[1].entities - a[1].entities);
  }, [snapshot, entities]);

  const diagnostics = snapshot?.diagnostics ?? [];
  const warningCount = diagnostics.filter((d) => ['warning', 'error'].includes(String(d.severity))).length;

  const runRebuild = async (mode: 'incremental' | 'full') => {
    setRebuilding(mode);
    try {
      const res = await rebuildSnapshot(mode);
      await refresh({ silent: false, snapshotId: null });
      setConfirmFull(false);
      pushToast({
        tone: 'success',
        title: `${mode === 'full' ? '全量重建' : '增量重建'}完成 · S${res.snapshot?.seq ?? '?'}`,
        description: `新快照 ${res.snapshot_id} 已发布为当前；旧版本仍保留，可随时切换或回滚。`,
      });
    } catch (err) {
      setConfirmFull(false);
      reportError('重建失败：当前快照未被替换', err);
    } finally {
      setRebuilding(null);
    }
  };

  if (!snapshot) {
    return (
      <div className="page-inner">
        <SectionHead index="01" kicker="OBSERVATION BRIEF / 观察简报" title="还没有可观察的快照" description="工作区已连接，但当前没有已发布的快照。运行一次完整构建即可开始；构建失败不会替换既有已发布版本。" />
        <EmptyState
          icon={<Layers size={26} />}
          title="从一次完整构建开始"
          description="CodeAtlas 将扫描源码与汇编样例、生成实体、关系、结论与缺口。模型默认关闭，不发出任何请求。"
          action={<Button variant="primary" icon={<RefreshCw size={14} />} loading={rebuilding === 'full'} onClick={() => runRebuild('full')}>运行全量重建</Button>}
        />
        <ConfirmDialog
          open={confirmFull}
          onClose={() => setConfirmFull(false)}
          onConfirm={() => runRebuild('full')}
          loading={rebuilding === 'full'}
          title="运行全量重建？"
          description="全量重建会清空分析缓存、重新分析全部输入，并发布为新快照。旧快照仍保留，可切换回滚。"
          confirmLabel="开始全量重建"
        />
      </div>
    );
  }

  return (
    <div className="page-inner dashboard">
      {/* ------------------------------ Hero ------------------------------ */}
      <section className="dash-hero" aria-labelledby="dash-title">
        <div className="dash-hero__main">
          <div className="dash-hero__eyebrow">
            <span className="dash-hero__rule" aria-hidden="true" />
            <span className="kicker">OBSERVATION BRIEF / 观察简报</span>
            <span className="dash-hero__issue mono">No. {String(snapshot.seq ?? 1).padStart(3, '0')} · {formatShortDate(snapshot.created_at)}</span>
            {isHistory ? <span className="dash-hero__history"><History size={12} aria-hidden="true" /> 历史快照 · 只读</span> : null}
          </div>
          <h1 className="dash-hero__title" id="dash-title">
            把「读不懂」，
            <br />
            <em>变成可核对的事实。</em>
          </h1>
          <p className="dash-hero__lede">
            CodeAtlas 不运行被分析的程序，也不让模型替你下结论。它把源码、汇编与演示记录里的
            <strong> 行为、条件、证据与缺口 </strong>
            摊开在同一张观察台上——先看它凭什么这么说，再决定要不要相信。
          </p>
          <div className="dash-hero__actions">
            <Link to="/search" className="btn btn--primary btn--lg">
              <span className="btn__icon" aria-hidden="true"><Terminal size={15} /></span>
              <span className="btn__label">开始提问</span>
              <span className="btn__icon btn__icon--right" aria-hidden="true"><ArrowRight size={15} /></span>
            </Link>
            <Link to="/explorer" className="btn btn--secondary btn--lg">
              <span className="btn__icon" aria-hidden="true"><FileCode2 size={15} /></span>
              <span className="btn__label">沿关系阅读</span>
            </Link>
            <span className="dash-hero__hint">当答案说“已证”，点开证据可以逐条核对。</span>
          </div>
          <div className="dash-hero__foot">
            <span className="mono">分析器 {snapshot.analysis_version ?? '—'}</span>
            <span className="dash-hero__dot" aria-hidden="true">·</span>
            <span className="mono">规则 {snapshot.rules_version ?? '—'}</span>
            <span className="dash-hero__dot" aria-hidden="true">·</span>
            <span className="mono">source {shortHash(snapshot.source_hash, 12)}</span>
            <span className="dash-hero__dot" aria-hidden="true">·</span>
            <span className="mono">快照 {snapshot.id}</span>
          </div>
        </div>

        <aside className="dash-hero__aside ink-panel" aria-label="本版速览">
          <div className="ink-panel__top">
            <span className="ink-panel__kicker">THIS EDITION / 本版速览</span>
            <span className="ink-panel__seq mono">S{snapshot.seq ?? '—'}</span>
          </div>
          <p className="ink-panel__label">{snapshot.label ?? '未命名快照'}</p>
          <p className="ink-panel__desc">{snapshot.workspace?.description ?? '对当前工作区的静态语义观察。'}</p>
          <dl className="ink-panel__meta">
            <div><dt>发布</dt><dd className="mono">{formatDateTime(snapshot.published_at ?? snapshot.created_at)}</dd></div>
            <div><dt>状态</dt><dd><span className="ink-pulse" aria-hidden="true" /> {snapshot.status === 'published' ? '已发布 · 当前可核对' : snapshot.status ?? '已发布'}</dd></div>
            <div><dt>重建</dt><dd className="mono">{snapshot.rebuild?.mode === 'full' ? '全量' : '增量'} · 复用 {snapshot.rebuild?.reused_functions ?? 0} / 分析 {snapshot.rebuild?.analyzed_functions ?? 0} · {formatDuration(snapshot.rebuild?.duration_ms)}</dd></div>
            <div><dt>规模</dt><dd className="mono">{stats.files ?? 0} 文件 · {stats.entities ?? 0} 实体 · {builds.length} 构建</dd></div>
          </dl>
          <div className="ink-panel__divider" aria-hidden="true" />
          <div className="ink-panel__quote">
            <span className="ink-panel__quote-mark" aria-hidden="true">“</span>
            <p>候选不是事实；已观察不是全部可能；未知不等于无效果。</p>
          </div>
          <div className="ink-panel__actions">
            <Link to="/artifacts" className="ink-link">
              打开快照与构建 <ArrowUpRight size={13} aria-hidden="true" />
            </Link>
            <button type="button" className="ink-link ink-link--button" onClick={() => setConfirmFull(true)} disabled={rebuilding != null}>
              <RotateCcw size={13} aria-hidden="true" /> 重建快照
            </button>
          </div>
        </aside>
      </section>

      {/* ------------------------------ Quick questions ------------------------------ */}
      <section className="dash-quick" aria-labelledby="quick-title">
        <div className="dash-quick__head">
          <div>
            <p className="kicker">ASK THE SNAPSHOT / 快捷提问</p>
            <h2 id="quick-title" className="dash-quick__title">不知道从哪读起？先问一个具体问题。</h2>
          </div>
          <Link to="/search" className="text-link">打开完整检索 <ArrowRight size={13} aria-hidden="true" /></Link>
        </div>
        <div className="quick-grid">
          {QUICK_QUESTIONS.map((q, i) => (
            <button
              key={q.q}
              type="button"
              className="quick-card"
              onClick={() => navigate(`/search?q=${encodeURIComponent(q.q)}`)}
            >
              <span className="quick-card__index mono">{String(i + 1).padStart(2, '0')}</span>
              <span className="quick-card__body">
                <span className="quick-card__label">{q.label}</span>
                <span className="quick-card__note">{q.tag} · {q.note}</span>
              </span>
              <span className="quick-card__arrow" aria-hidden="true"><ArrowUpRight size={17} /></span>
            </button>
          ))}
        </div>
      </section>

      {/* ------------------------------ Stats band ------------------------------ */}
      <section className="stat-band" aria-label="快照统计">
        {[
          { k: '函数', en: 'FUNCTIONS', v: stats.functions ?? entities.filter((e) => e.kind === 'function').length, note: `${stats.files ?? 0} 个文件 · ${langsCount(languages)} 种语言` },
          { k: '关系', en: 'RELATIONS', v: stats.relations ?? snapshot.relations?.length ?? 0, note: '调用 / 读写 / 映射 / 相似' },
          { k: '结论', en: 'CLAIMS', v: stats.claims ?? claims.length, note: '每条保留证据、条件与缺口' },
          { k: '未知', en: 'UNKNOWNS', v: stats.unknowns ?? warningCount, note: `${warningCount} 条 warning 诊断` },
          { k: '汇编构建', en: 'ASM BUILDS', v: stats.assembly_builds ?? builds.length, note: 'ARM64 / x86-64 · O0 / O2' },
          { k: '模型请求', en: 'MODEL CALLS', v: modelRequests, note: modelRequests === 0 ? '默认 disabled · 零调用' : `预算 ${view?.llm.budget.used ?? 0} / ${view?.llm.budget.max ?? 20}` },
        ].map((s, i) => (
          <div className="stat-cell" key={s.k}>
            <div className="stat-cell__top">
              <span className="stat-cell__idx mono">{String(i + 1).padStart(2, '0')}</span>
              <span className="stat-cell__en">{s.en}</span>
            </div>
            <p className="stat-cell__num mono">{typeof s.v === 'number' ? s.v.toLocaleString('en-US') : s.v}</p>
            <p className="stat-cell__label">{s.k}</p>
            <p className="stat-cell__note">{s.note}</p>
          </div>
        ))}
      </section>

      <div className="dash-grid">
        {/* ------------------------------ Left column ------------------------------ */}
        <div className="dash-col dash-col--main">
          {/* Evidence strength */}
          <section className="panel evidence-panel" aria-labelledby="evidence-title">
            <SectionHead
              index="01"
              kicker="EVIDENCE LEDGER / 证据台账"
              title={<span id="evidence-title">这份快照的结论，分别有多硬？</span>}
              description="强度不是排序装饰：它限定结论的适用范围。颜色之外，形状与文字同时标注；任何“已证”都有其域与前提。"
            />
            <div className="ledger-strip" role="img" aria-label={`结论强度构成：${strengthRows.filter((r) => r.count > 0).map((r) => `${r.label} ${r.count} 条`).join('，')}`}>
              {strengthRows.filter((r) => r.count > 0).map((row) => (
                <div
                  key={row.strength}
                  className={`ledger-strip__seg ledger-strip__seg--${row.tone}`}
                  style={{ flexGrow: Math.max(row.count, 0.4) }}
                  title={`${row.label}：${row.count} 条`}
                >
                  <span className="ledger-strip__fill" aria-hidden="true" />
                  <span className="ledger-strip__text">{row.label} <b className="mono">{row.count}</b></span>
                </div>
              ))}
            </div>
            <div className="ledger-table">
              {strengthRows.map((row) => {
                const meta = strengthMeta(row.strength);
                return (
                  <div className={`ledger-row${row.count === 0 ? ' is-empty' : ''}`} key={row.strength}>
                    <div className="ledger-row__label">
                      <StrengthBadge strength={row.strength} />
                    </div>
                    <p className="ledger-row__hint">{meta.hint}</p>
                    <div className="ledger-row__bar" aria-hidden="true">
                      <span style={{ width: `${Math.round((row.count / totalClaims) * 100)}%` }} className={`ledger-row__fill ledger-row__fill--${row.tone}`} />
                    </div>
                    <span className="ledger-row__count mono">{row.count}</span>
                  </div>
                );
              })}
            </div>
            <div className="ledger-foot">
              <div className="ledger-foot__item">
                <span className="ledger-foot__k">观察范围</span>
                <div className="lang-bars">
                  {languages.map(([lang, counts]) => (
                    <div className="lang-bar" key={lang}>
                      <span className="lang-bar__name">{langLabel(lang)}</span>
                      <span className="lang-bar__track" aria-hidden="true"><i style={{ width: `${Math.max(6, Math.round((counts.entities / Math.max(1, entities.length)) * 100))}%` }} /></span>
                      <span className="lang-bar__num mono">{counts.entities}</span>
                    </div>
                  ))}
                </div>
              </div>
              <div className="ledger-foot__item ledger-foot__item--note">
                <ShieldAlert size={14} aria-hidden="true" />
                <p>未分析区域、循环与开放回调被保留为缺口：<Link to="/verification" className="inline-link">查看 {diagnostics.length} 条诊断与能力边界</Link>。未知不阻断已知结论。</p>
              </div>
            </div>
          </section>

          {/* Key claims */}
          <section className="panel claims-panel" aria-labelledby="claims-title">
            <SectionHead
              index="02"
              kicker="KEY ASSERTIONS / 关键断言"
              title={<span id="claims-title">先读这四条，再决定是否相信。</span>}
              description="点击任意一条展开证据、前提、缺口与反例。它们分别代表：已证值关系、条件成立的行为、跨构建的路径差异。"
              action={<Link to="/search?q=%E5%93%AA%E4%BA%9B%E5%9C%B0%E6%96%B9%E9%9C%80%E8%A6%81%E4%BC%98%E5%85%88%E7%A0%94%E7%A9%B6%EF%BC%9F" className="text-link">查看未知与缺口 <ArrowRight size={13} aria-hidden="true" /></Link>}
            />
            {featuredClaims.length ? (
              <div className="claims-stack">
                {featuredClaims.map((claim, i) => (
                  <div className="claims-stack__item" key={claim.id}>
                    <div className="claims-stack__index mono">{String(i + 1).padStart(2, '0')}</div>
                    <div className="claims-stack__body">
                      <div className="claims-stack__subject">
                        <button type="button" className="subject-link" onClick={() => navigate(`/explorer?focus=${encodeURIComponent(claim.subject ?? '')}`)}>
                          {claim.subject?.split(':').pop()}
                          <ArrowUpRight size={12} aria-hidden="true" />
                        </button>
                        <span className="claims-stack__subject-meta">
                          {claim.subject?.startsWith('asm:') ? claim.subject.split(':').slice(1, 3).join(' · ') : kindLabel(claim.subject_type ?? 'function')}
                          {claim.scope?.domain ? ` · ${claim.scope.domain}` : ''}
                        </span>
                      </div>
                      <ClaimBlock claim={claim} dense defaultOpen={i === 0} />
                    </div>
                  </div>
                ))}
              </div>
            ) : (
              <EmptyState compact title="尚无结论" description="当前快照没有可展示的结论；请先重建或查看诊断。" />
            )}
          </section>

          {/* Entry functions */}
          <section className="panel entries-panel" aria-labelledby="entries-title">
            <SectionHead
              index="03"
              kicker="ENTRY POINTS / 入口函数"
              title={<span id="entries-title">从哪里进入，决定先看到哪条路径。</span>}
              description={`共 ${entries.length} 个入口候选（其中 ${asmEntryCount} 个来自汇编构建）。入口与条件分开保留；同一源码函数在不同构建下的位置不同，不合并。`}
              action={<Link to="/explorer?entries=1" className="text-link">在 Explorer 查看全部 <ArrowRight size={13} aria-hidden="true" /></Link>}
            />
            <div className="entry-table-wrap">
              <table className="entry-table">
                <thead>
                  <tr>
                    <th>入口</th>
                    <th>位置 / 地址</th>
                    <th>域 · 构建</th>
                    <th>正常返回</th>
                    <th>状态</th>
                    <th aria-label="操作" />
                  </tr>
                </thead>
                <tbody>
                  {topEntries.map((e) => {
                    const evidenceCount = claims.filter((c) => c.subject === e.id).length;
                    const strength = e.language === 'assembly' ? 'proved' : e.status === 'partial' ? 'conditional' : e.status === 'unknown' ? 'unknown' : 'proved';
                    return (
                      <tr key={e.id} onClick={() => navigate(`/explorer?focus=${encodeURIComponent(e.id)}`)} className="entry-row">
                        <td>
                          <button type="button" className="entry-name" onClick={(ev) => { ev.stopPropagation(); navigate(`/explorer?focus=${encodeURIComponent(e.id)}`); }}>
                            <span className="entry-name__sym mono">{e.name}</span>
                            {e.is_entry_candidate ? <span className="entry-name__badge">入口</span> : null}
                          </button>
                          <span className="entry-name__meta">{e.signature ?? ''}</span>
                        </td>
                        <td>
                          <span className="mono entry-loc">{e.path}:{e.span?.start_line ?? '—'}</span>
                          {e.entry_hex ? <span className="entry-addr mono">{hexAddress(e.entry_address, e.entry_hex)}</span> : null}
                        </td>
                        <td>
                          <span className="mono entry-domain">{e.domain ?? '—'}</span>
                          {e.build_id ? <Tag tone="cobalt">{e.build_id}</Tag> : <span className="entry-domain__sub">{langLabel(e.language)}</span>}
                        </td>
                        <td><code className="entry-result mono">{e.normal_return ?? e.result ?? '未知'}</code></td>
                        <td>
                          <StrengthBadge strength={strength} size="sm" />
                          {evidenceCount > 0 ? <span className="entry-evidence">{evidenceCount} 条结论</span> : null}
                        </td>
                        <td className="entry-chevron"><ArrowUpRight size={14} aria-hidden="true" /></td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
            <p className="entries-foot">
              <span className="mono">TIP</span> 用 <kbd className="kbd">⌘K</kbd> / <kbd className="kbd">/</kbd> 可随时搜索任意函数、字段或问题；入口只是起点，不是“完整调用图”。
            </p>
          </section>
        </div>

        {/* ------------------------------ Right column ------------------------------ */}
        <div className="dash-col dash-col--side">
          {/* Rebuild & snapshot */}
          <section className="panel rebuild-panel" aria-labelledby="rebuild-title">
            <SectionHead
              index="04"
              kicker="SNAPSHOT & REBUILD / 快照与重建"
              title={<span id="rebuild-title">让结论跟着代码更新。</span>}
              description="增量重建复用未变函数；全量重建清空缓存。两者都发布为新快照，失败不替换当前版本。"
            />
            <div className="rebuild-meta">
              <div>
                <span className="mini-k">最近一次</span>
                <p className="rebuild-meta__val mono">{snapshot.rebuild?.mode === 'full' ? '全量重建' : '增量重建'} · {formatDuration(snapshot.rebuild?.duration_ms)}</p>
                <p className="rebuild-meta__sub">复用 <b className="mono">{snapshot.rebuild?.reused_functions ?? 0}</b> · 重新分析 <b className="mono">{snapshot.rebuild?.analyzed_functions ?? 0}</b> · 缓存命中 <b className="mono">{snapshot.rebuild?.cache_hits ?? 0}</b></p>
              </div>
              <div className="rebuild-ring" aria-hidden="true">
                <svg viewBox="0 0 64 64" width="64" height="64">
                  <circle cx="32" cy="32" r="27" fill="none" stroke="var(--rule)" strokeWidth="1.4" />
                  <circle cx="32" cy="32" r="27" fill="none" stroke="var(--cobalt)" strokeWidth="2.4" strokeDasharray={`${Math.min(1, ((snapshot.rebuild?.reused_functions ?? 0) + (snapshot.rebuild?.analyzed_functions ?? 0) ? (snapshot.rebuild?.reused_functions ?? 0) / Math.max(1, (snapshot.rebuild?.reused_functions ?? 0) + (snapshot.rebuild?.analyzed_functions ?? 0)) : 0)) * 169.6} 169.6`} transform="rotate(-90 32 32)" strokeLinecap="butt" />
                  <text x="32" y="30" textAnchor="middle" className="rebuild-ring__num">{snapshot.rebuild ? Math.round(((snapshot.rebuild.reused_functions ?? 0) / Math.max(1, (snapshot.rebuild.reused_functions ?? 0) + (snapshot.rebuild.analyzed_functions ?? 0))) * 100) : 0}%</text>
                  <text x="32" y="42" textAnchor="middle" className="rebuild-ring__label">复用</text>
                </svg>
              </div>
            </div>
            <div className="build-mini-grid">
              {builds.map((b) => (
                <Link key={b.id} to={`/artifacts#build-${b.id}`} className="build-mini">
                  <span className="build-mini__top">
                    <span className="build-mini__label">{b.label ?? b.id}</span>
                    <span className="build-mini__hash mono">{b.object_hash_short ?? shortHash(b.object_hash, 12)}</span>
                  </span>
                  <span className="build-mini__meta">
                    {b.functions?.find((f) => f.name === 'same_result')?.entry_hex ?? '—'} · {b.functions?.length ?? 0} 个函数
                  </span>
                </Link>
              ))}
            </div>
            <div className="rebuild-actions">
              <Button variant="primary" icon={<RefreshCw size={14} />} loading={rebuilding === 'incremental'} disabled={rebuilding === 'full' || isHistory} onClick={() => runRebuild('incremental')}>
                增量重建
              </Button>
              <Button variant="secondary" icon={<RotateCcw size={14} />} loading={rebuilding === 'full'} disabled={rebuilding === 'incremental' || isHistory} onClick={() => setConfirmFull(true)}>
                全量重建
              </Button>
              <Link to="/artifacts" className="text-link rebuild-actions__link">
                快照历史 <ArrowRight size={13} aria-hidden="true" />
              </Link>
            </div>
            {isHistory ? <p className="panel-note">正在查看历史快照：重建与回滚会从“当前快照”出发。请先返回当前视图。</p> : null}
          </section>

          {/* Activity */}
          <section className="panel activity-panel" aria-labelledby="activity-title">
            <SectionHead
              index="05"
              kicker="RECENT ACTIVITY / 最近活动"
              title={<span id="activity-title">观察台上刚刚发生了什么</span>}
              action={<span className="activity-panel__count mono">{activity.length} 条</span>}
            />
            {activity.length ? (
              <ol className="activity-list">
                {activity.slice(0, 6).map((item) => {
                  const meta = activityKindMeta(item.kind);
                  return (
                    <li key={item.id} className="activity-item">
                      <span className={`activity-item__dot activity-item__dot--${meta.tone}`} aria-hidden="true" />
                      <div className="activity-item__body">
                        <div className="activity-item__head">
                          <span className={`activity-item__kind activity-item__kind--${meta.tone}`}>{meta.label}</span>
                          <span className="activity-item__time mono">{formatShortDate(item.at)}</span>
                        </div>
                        <p className="activity-item__title">{item.title}</p>
                        {item.detail ? <p className="activity-item__detail">{item.detail}</p> : null}
                      </div>
                    </li>
                  );
                })}
              </ol>
            ) : (
              <EmptyState compact title="暂无活动记录" description="重建、批注或任务运行后会在此留下时间线。" />
            )}
          </section>

          {/* Annotations & tasks */}
          <section className="panel side-split" aria-label="批注与待办">
            <div className="side-split__col">
              <SectionHead
                index="06"
                kicker="CANDIDATE NAMES / 候选命名"
                title="名字是候选，不是事实"
                compact
              />
              {candidateFields.length ? (
                <ul className="candidate-list">
                  {candidateFields.map((c) => (
                    <li key={c.id}>
                      <Link to={`/propagation?field=${encodeURIComponent(c.id)}`} className="candidate-row">
                        <div className="candidate-row__top">
                          <span className="candidate-row__name">{c.label.has_conflict ? '冲突 · 暂不传播' : c.label.display_name}</span>
                          <StrengthBadge strength={c.label.has_conflict ? 'conflict' : 'candidate'} size="sm" />
                        </div>
                        <p className="candidate-row__meta">
                          <span className="mono">{c.entity?.owner_type ?? ''}.{c.entity?.name ?? c.id.split('.').pop()}</span>
                          {c.label.display_name_zh ? <span> · {c.label.display_name_zh}</span> : null}
                          {c.label.confirmed ? <span className="candidate-row__confirmed"> · 已确认显示偏好</span> : null}
                        </p>
                        <p className="candidate-row__scope">{candidateScopeLabel(c)}</p>
                      </Link>
                    </li>
                  ))}
                </ul>
              ) : (
                <p className="panel-note">当前没有生效的命名候选。到「语义命名」创建候选，或运行脚本模型生成建议。</p>
              )}
              <Link to="/propagation" className="text-link side-split__link">查看传播范围与撤销 <ArrowRight size={13} aria-hidden="true" /></Link>
            </div>
            <div className="side-split__col">
              <SectionHead
                index="07"
                kicker="OPEN TASKS / 补义待办"
                title="只在需要解释时问模型"
                compact
              />
              {pendingTasks.length ? (
                <ul className="todo-list">
                  {pendingTasks.slice(0, 3).map((t) => (
                    <li key={t.id}>
                      <Link to={`/enrichment?task=${encodeURIComponent(t.id)}`} className="todo-row">
                        <span className="todo-row__kind mono">{t.kind}</span>
                        <span className="todo-row__body">
                          <span className="todo-row__title">{t.title}</span>
                          <span className="todo-row__meta">{t.priorityText} · 可见证据 {t.evidence.length} 条 · 缺口 {t.gaps.length} 条</span>
                        </span>
                        <ArrowUpRight size={14} aria-hidden="true" />
                      </Link>
                    </li>
                  ))}
                </ul>
              ) : (
                <p className="panel-note">没有待处理任务。已有 {doneTaskCount} 条任务记录（已回应 / 弃答 / 忽略）。</p>
              )}
              <div className="side-split__stats">
                <span><b className="mono">{activeAnnCount}</b> 条生效批注</span>
                <span><b className="mono">{revokedAnnCount}</b> 条已撤销</span>
                <span><b className="mono">{pendingTasks.length}</b> 个待办</span>
              </div>
              <Link to="/enrichment" className="text-link side-split__link">打开补义工作台 <ArrowRight size={13} aria-hidden="true" /></Link>
            </div>
          </section>

          {/* Acceptance progress */}
          <section className="panel acceptance-mini" aria-labelledby="accept-mini-title">
            <div className="acceptance-mini__head">
              <div>
                <p className="kicker">ACCEPTANCE / 验收进度</p>
                <h3 id="accept-mini-title" className="acceptance-mini__title">
                  {acceptance.total ? <><span className="mono">{acceptance.passed}</span> / {acceptance.total} 项通过</> : '验收矩阵待载入'}
                </h3>
              </div>
              <Link to="/verification" className="btn btn--secondary btn--sm">
                验收矩阵 <ArrowRight size={13} aria-hidden="true" />
              </Link>
            </div>
            {acceptance.total ? (
              <>
                <div className="acceptance-bar" role="img" aria-label={`通过 ${acceptance.passed}，部分通过 ${acceptance.partial}，未通过 ${acceptance.failed}，共 ${acceptance.total}`}>
                  <span className="acceptance-bar__seg acceptance-bar__seg--pass" style={{ flexGrow: acceptance.passed }} />
                  <span className="acceptance-bar__seg acceptance-bar__seg--partial" style={{ flexGrow: acceptance.partial }} />
                  <span className="acceptance-bar__seg acceptance-bar__seg--fail" style={{ flexGrow: acceptance.failed }} />
                </div>
                <div className="acceptance-counts">
                  <span><i className="dot dot--pass" aria-hidden="true" /> 通过 <b className="mono">{acceptance.passed}</b></span>
                  <span><i className="dot dot--partial" aria-hidden="true" /> 部分 <b className="mono">{acceptance.partial}</b></span>
                  <span><i className="dot dot--fail" aria-hidden="true" /> 未通过 <b className="mono">{acceptance.failed}</b></span>
                  <span className="acceptance-counts__note">边界与限制明确列出，不合成漂亮总分</span>
                </div>
                {acceptance.groups.some((g) => g.items.some((i) => i.status !== 'pass')) ? (
                  <div className="acceptance-flags">
                    {acceptance.items.filter((i) => i.status !== 'pass').slice(0, 4).map((item) => (
                      <Link key={item.id} to={`/verification#${item.id}`} className="acceptance-flag">
                        <span className="mono">{item.id}</span>
                        <ToneTag tone={item.status === 'partial' ? 'conditional' : 'conflict'}>{item.status === 'partial' ? '部分' : '未通过'}</ToneTag>
                        <span>{item.title}</span>
                      </Link>
                    ))}
                  </div>
                ) : null}
              </>
            ) : (
              <p className="panel-note">验收数据尚未返回；打开验收页可重新获取并查看错误信息。</p>
            )}
          </section>

          {/* Reading key */}
          <section className="reading-key" aria-label="阅读约定">
            <p className="kicker">HOW TO READ / 编辑部读法</p>
            <div className="reading-key__grid">
              <div>
                <StrengthBadge strength="proved" />
                <p>在列明的域、前提与覆盖范围内成立。“已证”不等于“所有行为相同”。</p>
              </div>
              <div>
                <StrengthBadge strength="conditional" />
                <p>在某个入口、条件或观察项下成立；条件与路径一起保留，不混拼。</p>
              </div>
              <div>
                <StrengthBadge strength="candidate" />
                <p>模型或规则给出的解释候选，用于召回与提问；原始名称永远保留。</p>
              </div>
              <div>
                <StrengthBadge strength="unknown" />
                <p>未建模、未闭合或缺少材料。未知不是“无效果”，也不阻断已知结论。</p>
              </div>
            </div>
            <p className="reading-key__foot">
              <Clock size={12} aria-hidden="true" /> 最后同步：{formatDateTime(view?.activity?.[0]?.at ?? snapshot.created_at)} · 当前数据来自<Link to="/artifacts" className="inline-link">快照 S{snapshot.seq ?? '?'}</Link>
            </p>
          </section>
        </div>
      </div>

      <ConfirmDialog
        open={confirmFull}
        onClose={() => setConfirmFull(false)}
        onConfirm={() => runRebuild('full')}
        loading={rebuilding === 'full'}
        title="运行全量重建？"
        description={
          <>
            <p>全量重建会清空分析缓存并重新分析全部输入，结果发布为<strong>新快照</strong>，旧版本继续保留。</p>
            <ul className="confirm-list">
              <li>当前快照 <span className="mono">{snapshot.id}</span> 不会被删除，可随时切回。</li>
              <li>若重建失败，当前已发布快照保持不变。</li>
              <li>不会执行任何被分析程序，也不会默认请求模型。</li>
            </ul>
          </>
        }
        confirmLabel="开始全量重建"
      />
    </div>
  );
}

function langsCount(languages: [string, { files: number; entities: number }][]): number {
  return languages.filter(([lang]) => !['text', 'json', 'markdown'].includes(lang)).length;
}

function candidateScopeLabel(c: { anns: { scope?: unknown; status?: string }[]; entity?: { summary?: string }; label: { display_name_zh?: string | null } }): string {
  const active = c.anns.find((a) => a.status === 'active');
  const scope = active?.scope;
  if (scope && typeof scope === 'object') {
    const label = (scope as { label?: string }).label;
    if (label) return label;
  }
  if (typeof scope === 'string' && scope) return scope;
  return c.entity?.summary ?? '候选名称只作用于对应字段的绑定。';
}

void Skeleton;
void BadgeCheck;
void Sparkles;
void Tags;
void ChevronDown;
