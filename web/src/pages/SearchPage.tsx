import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import {
  ArrowRight,
  ArrowUpRight,
  BookOpen,
  CornerDownRight,
  Info,
  Search as SearchIcon,
  ShieldAlert,
  Sparkles,
  X,
} from 'lucide-react';
import { ApiError, errorMessage, isAbortError, searchSnapshot } from '../api';
import { useApp } from '../state/AppContext';
import { useDocumentTitle, useMediaQuery } from '../lib/hooks';
import { QUICK_QUESTIONS } from '../lib/nav';
import {
  evidenceLocationText,
  kindLabel,
  locationLabel,
  shortPath,
  strengthMeta,
} from '../lib/format';
import type { SearchGroup, SearchResponse, SearchResult, Snapshot } from '../types';
import {
  Button,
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
  cx,
} from '../components/ui';
import { SearchDetail } from '../components/SearchDetail';
import { evidenceKindLabel } from '../components/EvidenceView';

// 绑定后端 filters 语义：kind 是结果种类（function/operation/field/claim/...）；
// “行为”使用 claim，“调用”使用 operation；“汇编”通过 language=assembly 限定。
const KIND_OPTIONS = [
  { value: '', label: '全部' },
  { value: 'claim', label: '行为' },
  { value: 'operation', label: '调用' },
  { value: 'field', label: '字段' },
  { value: 'assembly', label: '汇编' },
];

const STRENGTH_OPTIONS = [
  { value: '', label: '全部强度' },
  { value: 'proved', label: '已证' },
  { value: 'conditional', label: '条件成立' },
  { value: 'observed', label: '已观察' },
  { value: 'candidate', label: '候选' },
  { value: 'unknown', label: '未知' },
];

function ResultCard({
  result,
  selected,
  onSelect,
  onOpenExplorer,
}: {
  result: SearchResult;
  selected: boolean;
  onSelect: () => void;
  onOpenExplorer: () => void;
}) {
  return (
    <article
      className={cx('result-card', selected && 'is-selected', `result-card--${strengthMeta(result.strength).tone}`)}
      onClick={onSelect}
    >
      <div className="result-card__top">
        <span className="result-card__kind">{kindLabel(result.kind)}</span>
        <button
          type="button"
          className="result-card__loc mono"
          onClick={(e) => { e.stopPropagation(); onOpenExplorer(); }}
          title="在 Explorer 中定位此位置"
        >
          {locationLabel(result.location)}
          <ArrowUpRight size={12} aria-hidden="true" />
        </button>
        <span className="result-card__strength">
          <StrengthBadge strength={result.strength} label={result.strength_label} />
        </span>
      </div>

      <div className="result-card__title-row">
        <button
          type="button"
          className="result-card__title"
          onClick={(e) => { e.stopPropagation(); onSelect(); }}
          aria-expanded={selected}
          aria-label={`查看 ${result.title} 的详细证据`}
        >
          {result.title}
        </button>
        {result.display_name ? (
          <span className="result-card__candidate">{result.display_name}</span>
        ) : null}
        {result.original_name && result.original_name !== result.title ? (
          <span className="result-card__orig">原名 <span className="mono">{result.original_name}</span></span>
        ) : null}
      </div>

      <p className="result-card__behavior">{result.behavior ?? '（无行为摘要）'}</p>

      {result.tags?.length ? (
        <div className="result-card__tags">
          {result.tags.slice(0, 5).map((t) => <span key={t} className="tag tag--ghost">{t}</span>)}
        </div>
      ) : null}

      {result.evidence?.length ? (
        <div className="result-card__evidence">
          <span className="result-card__k">证据</span>
          <ul>
            {result.evidence.slice(0, 3).map((ev, i) => (
              <li key={i}>
                <span className={`evidence-kind evidence-kind--${String(ev.kind ?? 'other').toLowerCase()}`}>{evidenceKindLabel(ev.kind)}</span>
                {ev.ref ? <span className="mono evidence-ref">{ev.ref}</span> : null}
                <span className="result-card__ev-label">{ev.label}</span>
                {ev.location && evidenceLocationText(ev.location) !== ev.ref ? <span className="mono result-card__ev-loc">{evidenceLocationText(ev.location)}</span> : null}
              </li>
            ))}
          </ul>
          {(result.evidence.length ?? 0) > 3 ? <span className="result-card__more-ev">另有 {result.evidence.length - 3} 条</span> : null}
        </div>
      ) : null}

      {result.gaps?.length ? (
        <div className="result-card__gaps">
          <ShieldAlert size={13} aria-hidden="true" />
          <span className="result-card__k">缺口</span>
          <span>{result.gaps.slice(0, 2).join('；')}{result.gaps.length > 2 ? `；等 ${result.gaps.length} 项` : ''}</span>
        </div>
      ) : null}

      {result.reason ? (
        <div className="result-card__reason">
          <span className="result-card__k">命中依据</span>
          <span>{result.reason}</span>
          {result.matched_by?.length ? (
            <span className="result-card__matched">
              {result.matched_by.slice(0, 4).map((m) => <span key={m} className="mono">{m}</span>)}
            </span>
          ) : null}
        </div>
      ) : null}

      <div className="result-card__foot">
        <button
          type="button"
          className={cx('text-link result-card__detail-toggle', selected && 'is-active')}
          onClick={(e) => { e.stopPropagation(); onSelect(); }}
        >
          {selected ? '详情已展开' : '查看分层详情'}
          <ArrowRight size={13} aria-hidden="true" />
        </button>
        <button
          type="button"
          className="text-link"
          onClick={(e) => { e.stopPropagation(); onOpenExplorer(); }}
        >
          在 Explorer 打开 <ArrowUpRight size={13} aria-hidden="true" />
        </button>
        <span className="result-card__id mono" title={result.id}>{shortPath(result.id, 34)}</span>
      </div>
    </article>
  );
}

function ResultSkeleton() {
  return (
    <div className="search-skeleton" aria-hidden="true">
      <div className="search-skeleton__summary">
        <Skeleton width={110} height={10} />
        <Skeleton width="56%" height={22} />
        <Skeleton width="82%" height={12} />
      </div>
      {[0, 1, 2].map((i) => (
        <div key={i} className="result-card result-card--skeleton">
          <div className="result-card__top">
            <Skeleton width={48} height={12} />
            <Skeleton width={160} height={12} />
            <Skeleton width={64} height={18} />
          </div>
          <Skeleton width="42%" height={22} style={{ marginTop: 10 }} />
          <SkeletonText lines={2} className="result-card__sk-text" />
          <div className="result-card__sk-tags">
            <Skeleton width={64} height={18} />
            <Skeleton width={82} height={18} />
            <Skeleton width={46} height={18} />
          </div>
          <SkeletonText lines={2} className="result-card__sk-text" />
        </div>
      ))}
      <span className="sr-only">正在检索当前快照…</span>
    </div>
  );
}

function FilterSelects({
  snapshot,
  entry,
  build,
  strength,
  onEntry,
  onBuild,
  onStrength,
}: {
  snapshot: Snapshot | null;
  entry: string;
  build: string;
  strength: string;
  onEntry: (v: string) => void;
  onBuild: (v: string) => void;
  onStrength: (v: string) => void;
}) {
  const entryOptions = useMemo(() => {
    const names = new Set<string>();
    for (const e of snapshot?.entities ?? []) {
      if (e.kind === 'function' && e.is_entry_candidate && e.name) names.add(e.name);
    }
    return [{ value: '', label: '全部入口' }, ...Array.from(names).sort().map((n) => ({ value: n, label: n }))];
  }, [snapshot]);
  const buildOptions = useMemo(
    () => [{ value: '', label: '全部构建' }, ...(snapshot?.builds ?? []).map((b) => ({ value: b.id, label: b.label ?? b.id }))],
    [snapshot],
  );
  return (
    <>
      <div className="filter-select">
        <SelectField ariaLabel="按入口过滤" value={entry} onChange={onEntry} options={entryOptions} />
      </div>
      <div className="filter-select">
        <SelectField ariaLabel="按构建过滤" value={build} onChange={onBuild} options={buildOptions} />
      </div>
      <div className="filter-select">
        <SelectField ariaLabel="按证据强度过滤" value={strength} onChange={onStrength} options={STRENGTH_OPTIONS} />
      </div>
    </>
  );
}

export default function SearchPage() {
  useDocumentTitle('搜索');
  const { view } = useApp();
  const snapshot = view?.snapshot ?? null;
  const navigate = useNavigate();
  const [sp, setSp] = useSearchParams();
  const isWide = useMediaQuery('(min-width: 1180px)');

  const q = sp.get('q') ?? '';
  const kind = sp.get('kind') ?? '';
  const entry = sp.get('entry') ?? '';
  const build = sp.get('build') ?? '';
  const strength = sp.get('strength') ?? '';
  const selParam = sp.get('sel') ?? '';

  const [input, setInput] = useState(q);
  const [data, setData] = useState<SearchResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const [nonce, setNonce] = useState(0);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const resultRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    setInput(q);
  }, [q]);

  // 运行检索（URL 是查询与过滤条件的唯一事实源）
  useEffect(() => {
    abortRef.current?.abort();
    if (!q.trim()) {
      setLoading(false);
      setError(null);
      setData(null);
      return;
    }
    const controller = new AbortController();
    abortRef.current = controller;
    setLoading(true);
    setError(null);
    (async () => {
      try {
        const res = await searchSnapshot({
          q,
          kind: kind && kind !== 'assembly' ? kind : undefined,
          language: kind === 'assembly' ? 'assembly' : undefined,
          entry: entry || undefined,
          build: build || undefined,
          strength: strength || undefined,
          snapshotId: snapshot?.id,
          limit: 20,
          signal: controller.signal,
        });
        if (controller.signal.aborted) return;
        setData(res);
        setLoading(false);
      } catch (err) {
        if (isAbortError(err) || controller.signal.aborted) return;
        setError(err instanceof ApiError ? err : new ApiError(0, 'search_failed', errorMessage(err)));
        setData(null);
        setLoading(false);
      }
    })();
    return () => controller.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [q, kind, entry, build, strength, snapshot?.id, nonce]);

  // 选中项与 URL / 视口同步
  useEffect(() => {
    if (!data) {
      setSelectedId(null);
      return;
    }
    const ids = new Set((data.results ?? []).map((r) => r.id));
    setSelectedId((prev) => {
      if (prev && ids.has(prev)) return prev;
      if (selParam && ids.has(selParam)) return selParam;
      if (isWide) return data.results?.[0]?.id ?? null;
      return null;
    });
  }, [data, selParam, isWide]);

  const results = data?.results ?? [];
  const byId = useMemo(() => new Map(results.map((r) => [r.id, r])), [results]);
  const selected = selectedId ? byId.get(selectedId) ?? null : null;

  const groups = useMemo(() => {
    if (!data) return [];
    const defined = (data.groups?.length ? data.groups : [{ id: 'all', title: '全部命中', results: results.map((r) => r.id) }]) as SearchGroup[];
    const seen = new Set<string>();
    const list = defined
      .map((g) => {
        const items = (g.results ?? []).map((id) => byId.get(id)).filter((r): r is SearchResult => Boolean(r) && !seen.has(r!.id));
        items.forEach((r) => seen.add(r.id));
        return { id: g.id, title: g.title ?? '命中', items };
      })
      .filter((g) => g.items.length);
    const rest = results.filter((r) => !seen.has(r.id));
    if (rest.length) list.push({ id: 'other', title: list.length ? '其他相关命中' : '命中', items: rest });
    return list;
  }, [data, results, byId]);

  const filtersActive = Boolean(kind || entry || build || strength);

  const setParams = useCallback((next: URLSearchParams, replace = false) => {
    setSp(next, { replace });
  }, [setSp]);

  const applyQuery = (nextQ: string) => {
    const trimmed = nextQ.trim();
    if (!trimmed) {
      inputRef.current?.focus();
      return;
    }
    const next = new URLSearchParams(sp);
    next.set('q', trimmed);
    next.delete('sel');
    const same = (sp.get('q') ?? '') === trimmed;
    setParams(next);
    setInput(trimmed);
    if (same) setNonce((n) => n + 1);
  };

  const onSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    applyQuery(input);
  };

  const setFilter = (key: 'kind' | 'entry' | 'build' | 'strength', value: string) => {
    const next = new URLSearchParams(sp);
    if (value) next.set(key, value);
    else next.delete(key);
    next.delete('sel');
    setParams(next);
  };

  const clearFilters = () => {
    const next = new URLSearchParams(sp);
    ['kind', 'entry', 'build', 'strength', 'sel'].forEach((k) => next.delete(k));
    setParams(next);
  };

  const ask = (question: string) => {
    const next = new URLSearchParams();
    next.set('q', question);
    setParams(next);
    setInput(question);
    window.scrollTo({ top: 0, behavior: 'smooth' });
  };

  const selectResult = (id: string | null) => {
    setSelectedId(id);
    const next = new URLSearchParams(sp);
    if (id) next.set('sel', id);
    else next.delete('sel');
    setParams(next, true);
  };

  const openExplorer = (r: SearchResult) => {
    const params = new URLSearchParams();
    if (r.entity_id) params.set('focus', r.entity_id);
    const path = r.location?.path ?? null;
    if (path) params.set('file', path);
    if (r.location?.line != null) params.set('line', String(r.location.line));
    if (r.operation_id) params.set('op', r.operation_id);
    navigate(`/explorer?${params.toString()}`);
  };

  const entryOptionsForLabel = entry;
  const coverageNote = data?.coverage?.note ?? '';
  const suggestions = (data?.suggestions?.length ? data.suggestions : QUICK_QUESTIONS.map((q2) => q2.q)).slice(0, 5);
  const quickVisible = QUICK_QUESTIONS.slice(0, 4);

  return (
    <div className="page-inner search-page">
      <PageHeader
        index="02"
        kicker="RETRIEVAL / 检索"
        title={<>提问，<em>而不是翻文件。</em></>}
        lede="把自然语言问题、符号、表达式或位置交给检索器：它先固定当前快照范围，再按证据强度分层返回操作点、条件、证据与缺口。模型相似度永远不能越过事实分组。"
      />

      <form className="search-form" role="search" onSubmit={onSubmit}>
        <span className="search-form__icon" aria-hidden="true"><SearchIcon size={22} /></span>
        <input
          ref={inputRef}
          className="search-form__input"
          value={input}
          onChange={(e) => setInput(e.target.value)}
          placeholder="问行为、找符号、定位字段，或贴一段表达式…"
          aria-label="搜索问题、符号、表达式或位置"
          autoComplete="off"
          spellCheck={false}
          enterKeyHint="search"
        />
        {input ? (
          <button type="button" className="search-form__clear" aria-label="清空输入" onClick={() => { setInput(''); inputRef.current?.focus(); }}>
            <X size={15} aria-hidden="true" />
          </button>
        ) : null}
        <Button type="submit" variant="primary" size="lg" loading={loading} icon={<ArrowRight size={15} />}>
          检索快照
        </Button>
      </form>

      <div className="search-quick-chips" aria-label="示例问题">
        <span className="search-quick-chips__label">例如</span>
        {quickVisible.map((q2) => (
          <button key={q2.q} type="button" className={cx('question-chip', q === q2.q && 'is-active')} onClick={() => ask(q2.q)}>
            {q2.label}
          </button>
        ))}
        <button type="button" className="question-chip question-chip--more" onClick={() => inputRef.current?.focus()}>
          <Sparkles size={12} aria-hidden="true" /> 也可以自己问
        </button>
      </div>

      <div className="filter-bar" role="group" aria-label="检索过滤器">
        <div className="filter-bar__kind">
          <span className="filter-label">范围</span>
          <SegmentedControl options={KIND_OPTIONS} value={kind} onChange={(v) => setFilter('kind', v)} ariaLabel="按结果范围过滤" size="sm" />
        </div>
        <div className="filter-bar__selects">
          <span className="filter-label">限定</span>
          <FilterSelects
            snapshot={snapshot}
            entry={entry}
            build={build}
            strength={strength}
            onEntry={(v) => setFilter('entry', v)}
            onBuild={(v) => setFilter('build', v)}
            onStrength={(v) => setFilter('strength', v)}
          />
          {filtersActive ? (
            <Button variant="ghost" size="sm" icon={<X size={13} />} onClick={clearFilters}>
              清除过滤
            </Button>
          ) : null}
        </div>
        <div className="filter-bar__legend" aria-label="强度图例">
          <span><StrengthBadge strength="proved" size="sm" /></span>
          <span><StrengthBadge strength="conditional" size="sm" /></span>
          <span><StrengthBadge strength="observed" size="sm" /></span>
          <span><StrengthBadge strength="candidate" size="sm" /></span>
          <span><StrengthBadge strength="unknown" size="sm" /></span>
        </div>
      </div>
      {filtersActive ? (
        <div className="filter-active-chips" aria-label="当前生效过滤">
          <span className="filter-active-chips__label">当前过滤</span>
          {kind ? <button type="button" className="filter-chip is-active" onClick={() => setFilter('kind', '')}>范围 · {KIND_OPTIONS.find((k) => k.value === kind)?.label ?? kind} <X size={11} aria-hidden="true" /></button> : null}
          {entry ? <button type="button" className="filter-chip is-active" onClick={() => setFilter('entry', '')}>入口 · <span className="mono">{entry}</span> <X size={11} aria-hidden="true" /></button> : null}
          {build ? <button type="button" className="filter-chip is-active" onClick={() => setFilter('build', '')}>构建 · <span className="mono">{build}</span> <X size={11} aria-hidden="true" /></button> : null}
          {strength ? <button type="button" className="filter-chip is-active" onClick={() => setFilter('strength', '')}>强度 · {STRENGTH_OPTIONS.find((s) => s.value === strength)?.label ?? strength} <X size={11} aria-hidden="true" /></button> : null}
          <span className="filter-active-chips__note">过滤会发送给检索器；无结果时会说明范围，不静默丢弃过滤。</span>
        </div>
      ) : null}

      {/* ------------------------------ Empty query / intake ------------------------------ */}
      {!q.trim() ? (
        <div className="search-intake">
          <div className="search-intake__main">
            <SectionHead
              index="01"
              kicker="START WITH A QUESTION / 从一个问题开始"
              title="先问“哪里、哪些、为什么”，再沿着证据往下读。"
              description="检索器不会只返回一个文件名或整段函数：它先解析意图与硬条件，再沿关系找到操作点、条件与入口，并把证据和缺口一起带回来。"
            />
            <div className="intake-steps">
              <div className="intake-step">
                <span className="intake-step__num mono">01</span>
                <h3>固定范围</h3>
                <p>当前快照、入口、构建与强度先定下来。未指定入口时，不假定某一次执行。</p>
              </div>
              <div className="intake-step">
                <span className="intake-step__num mono">02</span>
                <h3>识别意图</h3>
                <p>精确符号 / 行为筛选 / 调用路径 / 字段写入 / 未知缺口；别名只用于召回。</p>
              </div>
              <div className="intake-step">
                <span className="intake-step__num mono">03</span>
                <h3>沿图核实</h3>
                <p>把入口条件、参数绑定与操作点一路带过去；遇到未知就保留已知前缀。</p>
              </div>
            </div>
            <div className="intake-questions">
              <p className="kicker">TRY THESE / 可以直接点的问题</p>
              <div className="intake-question-grid">
                {QUICK_QUESTIONS.map((q2, i) => (
                  <button key={q2.q} type="button" className="intake-question" onClick={() => ask(q2.q)}>
                    <span className="intake-question__num mono">{String(i + 1).padStart(2, '0')}</span>
                    <span className="intake-question__body">
                      <span className="intake-question__label">{q2.label}</span>
                      <span className="intake-question__note">{q2.tag} — {q2.note}</span>
                    </span>
                    <ArrowUpRight size={16} aria-hidden="true" />
                  </button>
                ))}
              </div>
            </div>
          </div>
          <aside className="search-intake__aside">
            <div className="ink-panel intake-panel">
              <p className="ink-panel__kicker">HOW A RESULT READS / 结果怎么读</p>
              <p className="ink-panel__label">五层信息，<br />从结论回到原文。</p>
              <ol className="intake-reading">
                <li><b>位置</b><span>文件:行 / 操作点；构建限定用真实地址。</span></li>
                <li><b>主体</b><span>原名保留；候选名分栏显示，不冒充恢复原命名。</span></li>
                <li><b>一句话行为</b><span>主语、动作、对象与条件；必然 / 可能 / 该次观察分开。</span></li>
                <li><b>强度</b><span>已证 / 条件成立 / 已观察 / 候选 / 未知 / 冲突。</span></li>
                <li><b>证据与缺口</b><span>每条可核对；未知与反例不藏起来。</span></li>
              </ol>
              <div className="ink-panel__divider" aria-hidden="true" />
              <p className="intake-panel__scope">
                当前范围：<span className="mono">S{snapshot?.seq ?? '—'}</span> ·
                <span className="mono"> {snapshot?.stats?.claims ?? snapshot?.claims?.length ?? 0} 条结论</span> ·
                <span className="mono"> {snapshot?.builds?.length ?? 0} 份构建</span>
              </p>
              <p className="intake-panel__note">未分析区域不会假装不存在：诊断与能力边界在验收页单独列出。</p>
            </div>
          </aside>
        </div>
      ) : loading ? (
        <div className="search-layout">
          <div className="search-results"><ResultSkeleton /></div>
          <aside className="search-aside search-aside--skeleton" aria-hidden="true">
            <Skeleton width={100} height={10} />
            <Skeleton width="60%" height={24} style={{ marginTop: 14 }} />
            <SkeletonText lines={4} className="search-aside__sk" />
            <Skeleton width="100%" height={92} style={{ marginTop: 16 }} />
            <SkeletonText lines={3} className="search-aside__sk" />
          </aside>
        </div>
      ) : error ? (
        <div className="search-error-wrap">
          <ErrorState
            title="检索失败"
            message={error.message}
            details={`请求：GET /api/search?q=${encodeURIComponent(q)}${error.code ? ` · 错误码 ${error.code}` : ''}`}
            onRetry={() => setNonce((n) => n + 1)}
            retryLabel="重新检索"
          />
          <div className="search-error-extra">
            <p>检索接口不可用时，静态阅读照常可用：</p>
            <Button variant="secondary" icon={<BookOpen size={14} />} onClick={() => navigate('/explorer')}>直接打开 Explorer</Button>
            <Button variant="ghost" icon={<ArrowRight size={14} />} onClick={() => navigate('/verification')}>检查 API 状态</Button>
          </div>
        </div>
      ) : data ? (
        <>
          <section className="search-summary" aria-label="检索解析与覆盖范围">
            <div className="search-summary__main">
              <div className="search-summary__qline">
                <span className="kicker">PARSED / 解析</span>
                <p className="search-summary__q">“{data.query}”</p>
              </div>
              {data.parsed?.explanation ? <p className="search-summary__explain">{data.parsed.explanation}</p> : null}
              <div className="search-summary__terms">
                {data.parsed?.intent ? <span className="search-summary__intent"><span className="kicker">INTENT</span> <span className="mono">{data.parsed.intent}</span></span> : null}
                {(data.parsed?.terms ?? []).map((t, i) => <span key={`${t}-${i}`} className="term-chip mono">{t}</span>)}
                {entry ? <span className="term-chip term-chip--filter">入口 · <span className="mono">{entryOptionsForLabel}</span></span> : null}
                {build ? <span className="term-chip term-chip--filter">构建 · <span className="mono">{build}</span></span> : null}
              </div>
            </div>
            <div className="search-summary__count">
              <span className="search-summary__total mono">{data.total ?? results.length}</span>
              <span className="search-summary__count-label">条命中</span>
              <span className="search-summary__scope mono">{data.coverage?.scope ?? '当前快照'}</span>
              {data.coverage?.truncated ? <span className="search-summary__trunc">已截断 · 仅展示前 {results.length} 条</span> : null}
            </div>
          </section>
          {coverageNote ? (
            <p className="search-coverage-note">
              <Info size={13} aria-hidden="true" />
              <span>{coverageNote}</span>
            </p>
          ) : null}

          {results.length === 0 ? (
            <div className="search-empty">
              <EmptyState
                icon={<SearchIcon size={24} />}
                title="当前范围内没有命中"
                description={
                  <>
                    <p>{data.parsed?.explanation ?? `没有找到与“${q}”匹配的原文、符号、结论或操作。`}</p>
                    <p className="search-empty__hint">先看范围说明，再决定是改写问题还是清除过滤。无结果 ≠ 不存在：只表示当前快照的已分析范围内未覆盖。</p>
                  </>
                }
                action={
                  <div className="search-empty__actions">
                    {filtersActive ? <Button variant="primary" size="sm" onClick={clearFilters} icon={<X size={13} />}>清除过滤后重试</Button> : null}
                    <Button variant="secondary" size="sm" onClick={() => navigate('/explorer?entries=1')} icon={<BookOpen size={13} />}>直接去 Explorer 读入口</Button>
                    <Button variant="ghost" size="sm" onClick={() => navigate('/verification')} icon={<ArrowRight size={13} />}>查看未分析区域</Button>
                  </div>
                }
              />
              <div className="search-empty__suggest">
                <p className="kicker">MAYBE ASK / 换一种问法</p>
                <div className="search-empty__suggest-list">
                  {suggestions.map((s) => (
                    <button key={s} type="button" className="question-chip" onClick={() => ask(s)}>{s}</button>
                  ))}
                </div>
              </div>
            </div>
          ) : (
            <div className={cx('search-layout', !isWide && 'search-layout--narrow')}>
              <div className="search-results" ref={resultRef}>
                <div className="search-results__head">
                  <span className="kicker">RESULTS / 分层结果</span>
                  <span className="search-results__hint">点击标题或卡片查看分层详情；排序先资格后强度，模型相似度不越过证据分组。</span>
                </div>
                {groups.map((group, gi) => (
                  <section key={group.id} className="result-group" aria-label={group.title}>
                    <div className="result-group__head">
                      <span className="result-group__index mono">{String(gi + 1).padStart(2, '0')}</span>
                      <h2 className="result-group__title">{group.title}</h2>
                      <span className="result-group__count mono">{group.items.length} 条</span>
                      <span className="result-group__rule" aria-hidden="true" />
                    </div>
                    <div className="result-group__items">
                      {group.items.map((r) => (
                        <ResultCard
                          key={r.id}
                          result={r}
                          selected={selectedId === r.id}
                          onSelect={() => selectResult(r.id)}
                          onOpenExplorer={() => openExplorer(r)}
                        />
                      ))}
                    </div>
                  </section>
                ))}
                <div className="search-results__foot">
                  <p>
                    共 <b className="mono">{data.total ?? results.length}</b> 条命中，展示 <b className="mono">{results.length}</b> 条。
                    {data.coverage?.truncated ? ' 结果已截断；请加精确条件或过滤。' : ' 每条结论都可回到证据与原文位置。'}
                  </p>
                  <div className="search-suggestions">
                    <span className="kicker">RELATED / 继续追问</span>
                    {suggestions.map((s) => (
                      <button key={s} type="button" className="question-chip question-chip--sm" onClick={() => ask(s)}>{s} <CornerDownRight size={11} aria-hidden="true" /></button>
                    ))}
                  </div>
                </div>
              </div>

              {isWide ? (
                <aside className="search-aside" aria-label="选中命中详情">
                  <div className="search-aside__inner">
                    {selected ? (
                      <SearchDetail result={selected} snapshot={snapshot!} />
                    ) : (
                      <div className="search-aside__empty">
                        <p className="kicker">SELECT A FINDING / 选择一条命中</p>
                        <h3>右侧会展开分层详情。</h3>
                        <p>首屏结论、条件与路径、原始片段、证据与反例都会按层展开；也可以用键盘 Tab 到标题后 Enter 选择。</p>
                      </div>
                    )}
                  </div>
                </aside>
              ) : null}
            </div>
          )}
        </>
      ) : null}

      {/* 移动 / 平板：命中详情以可关闭抽屉呈现 */}
      {!isWide ? (
        <Modal
          open={Boolean(selected) && Boolean(data)}
          onClose={() => selectResult(null)}
          title={selected ? `命中详情 · ${selected.title}` : '命中详情'}
          eyebrow="SELECTED FINDING / 选中命中"
          size="lg"
          className="search-detail-modal"
        >
          {selected && snapshot ? <SearchDetail result={selected} snapshot={snapshot} showHeader={false} /> : null}
          <div className="search-detail-modal__foot">
            <Button variant="ghost" onClick={() => selectResult(null)}>关闭</Button>
            {selected ? <Button variant="primary" icon={<ArrowUpRight size={14} />} onClick={() => openExplorer(selected)}>在 Explorer 打开</Button> : null}
          </div>
        </Modal>
      ) : null}

      <div className="search-footnote">
        <p><Info size={13} aria-hidden="true" /> 检索范围仅限当前快照的已分析区域；未分析区域见 <button type="button" className="inline-link" onClick={() => navigate('/verification')}>诊断与能力边界</button>。</p>
        <p className="mono">GET /api/search · snapshot {snapshot?.id ?? '—'} · limit 20</p>
      </div>
    </div>
  );
}
