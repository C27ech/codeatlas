import { useMemo } from 'react';
import { useNavigate } from 'react-router-dom';
import { ArrowRight, ArrowUpRight, Braces, CornerDownRight, MapPin, ShieldAlert } from 'lucide-react';
import type { Claim, Entity, Operation, SearchResult, Snapshot } from '../types';
import {
  evidenceLocationText,
  kindLabel,
  locationLabel,
  shortPath,
  strengthMeta,
} from '../lib/format';
import { accessiblePaths, buildLocalGraph, type GraphPath } from '../lib/graph';
import { Button, StrengthBadge, Tag, cx } from './ui';
import { CounterexampleList, EvidenceList, UnknownsList, evidenceKindLabel } from './EvidenceView';

function findClaim(snapshot: Snapshot, id?: string | null): Claim | null {
  if (!id) return null;
  return (snapshot.claims ?? []).find((c) => c.id === id) ?? null;
}

function findOp(snapshot: Snapshot, id?: string | null): Operation | null {
  if (!id) return null;
  return (snapshot.operations ?? []).find((o) => o.id === id) ?? null;
}

function findEntity(snapshot: Snapshot, id?: string | null): Entity | null {
  if (!id) return null;
  return (snapshot.entities ?? []).find((e) => e.id === id) ?? null;
}

function Snippet({ snapshot, path, line, col }: { snapshot: Snapshot; path?: string; line?: number | null; col?: number | null }) {
  const file = useMemo(() => {
    if (!path) return null;
    return (snapshot.files ?? []).find((f) => f.path === path || f.id === `file:${path}` || f.path.endsWith(`/${path}`)) ?? null;
  }, [snapshot, path]);
  if (!file || !file.content || line == null) {
    return (
      <div className="snippet snippet--empty">
        <p>没有可展示的原始片段{path ? `（位置：${path}${line != null ? `:${line}` : ''}）` : ''}。可在 Explorer 中按位置查看原始材料。</p>
      </div>
    );
  }
  const allLines = file.content.replace(/\r\n/g, '\n').split('\n');
  const start = Math.max(1, line - 2);
  const end = Math.min(allLines.length, line + (line === 1 ? 4 : 2));
  const rows = [];
  for (let n = start; n <= end; n++) rows.push({ n, text: allLines[n - 1] ?? '' });
  return (
    <div className="snippet">
      <div className="snippet__bar">
        <span className="mono snippet__path">{file.path}</span>
        <span className="snippet__tag">阅读视图 · 原始片段</span>
        <span className="mono snippet__loc">L{line}{col ? `:C${col}` : ''}</span>
      </div>
      <pre className="snippet__code" aria-label={`${file.path} 第 ${start} 至 ${end} 行`}>
        {rows.map((r) => (
          <span key={r.n} className={cx('snippet__line', r.n === line && 'is-hit')}>
            <span className="snippet__no mono" aria-hidden="true">{String(r.n).padStart(3, ' ')}</span>
            <span className="snippet__text mono">{r.text || ' '}</span>
          </span>
        ))}
      </pre>
      <p className="snippet__note">只展示命中上下文；折叠原因：视图聚焦当前问题。完整文件请在 Explorer 打开。</p>
    </div>
  );
}

function PathBlock({ paths, nodes }: { paths: GraphPath[]; nodes: Map<string, { label?: string }> }) {
  if (!paths.length) return null;
  return (
    <ul className="detail-paths">
      {paths.slice(0, 4).map((p, i) => {
        const conds = Array.from(new Set(p.edges.flatMap((e) => e.condition ?? [])));
        const certs = Array.from(new Set(p.edges.map((e) => strengthMeta(e.certainty).label)));
        return (
          <li key={i} className="detail-path">
            <span className="detail-path__chain">
              {p.nodes.map((id, idx) => (
                <span key={`${id}-${idx}`}>
                  {idx > 0 ? <span className="detail-path__arrow" aria-hidden="true">→</span> : null}
                  <span className="mono">{nodes.get(id)?.label ?? id.split(':').slice(-1)[0]}</span>
                </span>
              ))}
            </span>
            <span className="detail-path__meta">
              {conds.map((c) => <Tag key={c} tone="cobalt">{c}</Tag>)}
              {certs.map((c) => <span key={c} className="detail-path__cert">{c}</span>)}
            </span>
          </li>
        );
      })}
    </ul>
  );
}

export interface SearchDetailProps {
  result: SearchResult;
  snapshot: Snapshot;
  onClose?: () => void;
  showHeader?: boolean;
}

export function SearchDetail({ result, snapshot, showHeader = true }: SearchDetailProps) {
  const navigate = useNavigate();
  const claim = findClaim(snapshot, result.claim_id ?? (Array.isArray(result.claims) ? result.claims[0] : null) ?? null);
  const op = findOp(snapshot, result.operation_id);
  const entity = findEntity(snapshot, result.entity_id);
  const eff = result.entity_id ? snapshot.effective_labels?.entities?.[result.entity_id] : undefined;
  const location = result.location ?? null;
  const line = location?.line ?? op?.line ?? null;
  const path = location?.path ?? op?.path ?? entity?.path ?? null;

  const relatedClaims = useMemo(
    () => (result.entity_id ? (snapshot.claims ?? []).filter((c) => c.subject === result.entity_id && c.id !== claim?.id).slice(0, 3) : []),
    [snapshot, result.entity_id, claim?.id],
  );

  const localGraph = useMemo(() => {
    let g = null;
    if (result.entity_id && (snapshot.entities ?? []).some((e) => e.id === result.entity_id)) {
      g = buildLocalGraph(snapshot, result.entity_id, {
        depth: 2,
        entry: result.entry ?? null,
        build: result.build_id ?? null,
        relations: ['calls', 'reads', 'transfers'],
      });
    }
    const paths = g ? (g.paths ?? accessiblePaths(g, 6)) : [];
    return { paths, nodes: new Map((g?.nodes ?? []).map((n) => [n.id, n])) };
  }, [snapshot, result.entity_id, result.entry, result.build_id]);

  const conditions = useMemo(() => {
    const set = new Set<string>();
    for (const c of op?.condition ?? []) set.add(c);
    for (const c of result.conditions ?? []) set.add(c);
    for (const t of op?.targets ?? []) for (const c of t.condition ?? []) set.add(c);
    for (const p of claim?.scope?.preconditions ?? []) set.add(p);
    return Array.from(set);
  }, [op, claim, result.conditions]);

  const unknowns = useMemo(() => {
    const list = [...(result.gaps ?? []), ...(claim?.unknowns ?? []), ...(entity?.status === 'partial' ? ['外部回调 / 未建模语义可能影响结论'] : [])];
    return Array.from(new Set(list.filter(Boolean)));
  }, [result.gaps, claim, entity]);

  const openInExplorer = () => {
    const params = new URLSearchParams();
    if (result.entity_id) params.set('focus', result.entity_id);
    if (path) params.set('file', path);
    if (line != null) params.set('line', String(line));
    if (op) params.set('op', op.id);
    navigate(`/explorer?${params.toString()}`);
  };

  const displayName = result.display_name ?? (eff?.display_name ? `候选 ${eff.display_name}` : null);
  const strengthLabelText = result.strength_label ?? undefined;
  const hasCandidate = Boolean(displayName && displayName.startsWith('候选'));

  return (
    <div className="search-detail">
      {showHeader ? (
        <header className="search-detail__head">
          <p className="kicker">SELECTED FINDING / 选中命中</p>
          <div className="search-detail__kindline">
            <Tag tone="ink">{kindLabel(result.kind)}</Tag>
            <span className="mono search-detail__loc">
              <MapPin size={12} aria-hidden="true" /> {locationLabel(location) !== '—' ? locationLabel(location) : result.title}
            </span>
            <StrengthBadge strength={result.strength} label={strengthLabelText} />
          </div>
          <h2 className="search-detail__title">
            {result.title}
            {result.original_name && result.original_name !== result.title ? <span className="search-detail__orig">原名 {result.original_name}</span> : null}
          </h2>
          {displayName ? (
            <div className="search-detail__candidate">
              <span className="search-detail__candidate-name">{displayName}</span>
              {eff?.display_name_zh ? <span> · {eff.display_name_zh}</span> : null}
              <span className="search-detail__candidate-note">候选名称来自批注层，不是事实；原名与实体编号不变。</span>
            </div>
          ) : null}
        </header>
      ) : null}

      <div className="search-detail__behavior">
        <span className="detail-k">首屏结论</span>
        <p>{result.behavior ?? claim?.summary ?? op?.detail ?? '—'}</p>
      </div>

      <div className="detail-block">
        <div className="detail-block__head">
          <span className="detail-k">01 / 适用范围与条件</span>
        </div>
        <div className="detail-scope">
          <div className="detail-scope__row">
            <span className="detail-k2">范围</span>
            <span>{claim?.scope?.domain ? `运算域 ${claim.scope.domain}` : result.build_id ? `构建 ${result.build_id}` : `${kindLabel(result.kind)} · 当前快照`}{result.entry ? ` · 入口 ${result.entry}` : ''}{claim?.coverage ? ` · 覆盖 ${claim.coverage}` : ''}</span>
          </div>
          {claim?.scope?.entry ? (
            <div className="detail-scope__row">
              <span className="detail-k2">入口</span>
              <span className="mono">{claim.scope.entry}</span>
            </div>
          ) : null}
          {op?.binding_scope ? (
            <div className="detail-scope__row">
              <span className="detail-k2">绑定</span>
              <span className="mono">{JSON.stringify(op.binding_scope)}</span>
            </div>
          ) : null}
          {conditions.length ? (
            <div className="detail-scope__row">
              <span className="detail-k2">条件</span>
              <span className="detail-cond">
                {conditions.map((c) => <span key={c} className="cond-chip mono">{c}</span>)}
              </span>
            </div>
          ) : (
            <div className="detail-scope__row">
              <span className="detail-k2">条件</span>
              <span className="muted">无额外条件；结论只在列明域与覆盖范围内成立。</span>
            </div>
          )}
          {op?.targets?.length ? (
            <div className="detail-scope__row">
              <span className="detail-k2">目标</span>
              <span className="detail-targets">
                {op.targets.map((t, i) => (
                  <span key={i} className="detail-target">
                    <CornerDownRight size={12} aria-hidden="true" />
                    <span className="mono">{t.name ?? t.entity_id?.split(':').pop()}</span>
                    {t.condition?.length ? <span className="detail-target__cond">[{t.condition.join(' ∧ ')}]</span> : null}
                    <span className={`detail-target__cert detail-target__cert--${strengthMeta(t.certainty).tone}`}>{strengthMeta(t.certainty).label}</span>
                  </span>
                ))}
              </span>
            </div>
          ) : null}
          {op?.target_closure === 'open' ? (
            <div className="detail-scope__row">
              <span className="detail-k2">目标</span>
              <span className="detail-open"><ShieldAlert size={12} aria-hidden="true" /> 开放目标：{op.callee_name ?? '回调'} 的实现未提供，单列为未知，不补造目标。</span>
            </div>
          ) : null}
          {claim?.assumptions?.length ? (
            <div className="detail-scope__row">
              <span className="detail-k2">假设</span>
              <span>{claim.assumptions.join('；')}</span>
            </div>
          ) : null}
        </div>
      </div>

      {localGraph.paths.length ? (
        <div className="detail-block">
          <div className="detail-block__head">
            <span className="detail-k">02 / 调用与数据路径</span>
            <span className="detail-block__hint">从主体出发 · 最多 3 跳 · 依入口与构建限定</span>
          </div>
          <PathBlock paths={localGraph.paths} nodes={localGraph.nodes} />
          <p className="detail-block__foot">路径来自局部关系图；同一调用点在 fixed / choice / same_result / external 下的绑定不混拼。</p>
        </div>
      ) : null}

      <div className="detail-block">
        <div className="detail-block__head">
          <span className="detail-k">{localGraph.paths.length ? '03' : '02'} / 原始片段</span>
          <span className="detail-block__hint">保留原文与行号</span>
        </div>
        <Snippet snapshot={snapshot} path={path ?? undefined} line={line} col={location?.col ?? null} />
      </div>

      <div className="detail-block">
        <div className="detail-block__head">
          <span className="detail-k">{localGraph.paths.length ? '04' : '03'} / 证据、反例与缺口</span>
        </div>
        {claim ? (
          <div className="detail-claim">
            <div className="detail-claim__value">
              <span className="detail-k2">结论取值</span>
              <code className="mono">{claim.value ?? '—'}</code>
              {claim.predicate_label ? <span className="detail-claim__pred">{claim.predicate_label}</span> : null}
            </div>
            {claim.evidence?.length ? <EvidenceList items={claim.evidence} compact /> : null}
          </div>
        ) : null}
        {!claim && result.evidence?.length ? (
          <ul className="search-evidence">
            {result.evidence.map((e, i) => (
              <li key={i}>
                <span className="evidence-kind">{evidenceKindLabel(e.kind)}</span>
                {e.ref ? <span className="mono evidence-ref">{e.ref}</span> : null}
                <span>{e.label}</span>
                {e.location ? <span className="mono evidence-loc">{evidenceLocationText(e.location)}</span> : null}
              </li>
            ))}
          </ul>
        ) : null}
        <CounterexampleList items={claim?.counterexamples} />
        <UnknownsList items={unknowns} title="缺口 / 未知（与当前问题有关）" />
        {hasCandidate ? (
          <div className="detail-candidate-note">
            <Braces size={13} aria-hidden="true" />
            <p>“{eff?.display_name}”是候选名称（{eff?.source === 'model' ? '模型建议' : '批注'}）。候选用于召回与提问，不进入事实层；所有数学结论与原文位置独立于名称存在。</p>
          </div>
        ) : null}
      </div>

      {relatedClaims.length ? (
        <div className="detail-block">
          <div className="detail-block__head">
            <span className="detail-k">其他相关结论</span>
            <span className="detail-block__hint">{relatedClaims.length} 条</span>
          </div>
          <ul className="detail-related">
            {relatedClaims.map((c) => (
              <li key={c.id}>
                <StrengthBadge strength={c.strength} size="sm" />
                <span className="detail-related__pred">{c.predicate_label ?? c.predicate}</span>
                <span className="detail-related__summary">{c.summary}</span>
              </li>
            ))}
          </ul>
        </div>
      ) : null}

      <div className="search-detail__actions">
        <Button variant="primary" icon={<ArrowUpRight size={14} />} onClick={openInExplorer}>
          在 Explorer 中打开
        </Button>
        {result.entity_id ? (
          <Button variant="secondary" icon={<ArrowRight size={14} />} onClick={() => navigate(`/explorer?focus=${encodeURIComponent(result.entity_id ?? '')}`)}>
            查看实体关系
          </Button>
        ) : null}
        <span className="search-detail__actions-note mono">{shortPath(path ?? '—', 38)}{line != null ? `:${line}` : ''}</span>
      </div>
    </div>
  );
}
