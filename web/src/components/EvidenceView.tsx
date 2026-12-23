import { useState, type ReactNode } from 'react';
import { ChevronDown, FileText, Scale, ShieldAlert, Sparkles } from 'lucide-react';
import type { Claim, EvidenceRef } from '../types';
import { evidenceLocationText, strengthMeta } from '../lib/format';
import { StrengthBadge, cx } from './ui';

const EVIDENCE_KIND: Record<string, string> = {
  source: '源码',
  rule: '规则',
  derivation: '推导',
  contract: '契约',
  observation: '观察',
  annotation: '批注',
  model: '模型',
  claim: '结论',
  operation: '操作',
  relation: '关系',
  diagnostic: '诊断',
  task: '任务',
  doc: '文档',
};

export function evidenceKindLabel(kind?: string | null): string {
  if (!kind) return '依据';
  return EVIDENCE_KIND[kind.toLowerCase()] ?? kind;
}

export function EvidenceList({
  items,
  limit,
  compact,
  emptyText = '未附证据引用。',
}: {
  items?: EvidenceRef[] | null;
  limit?: number;
  compact?: boolean;
  emptyText?: string;
}) {
  const list = items ?? [];
  if (!list.length) return <p className="evidence-empty">{emptyText}</p>;
  const shown = limit ? list.slice(0, limit) : list;
  const rest = list.length - shown.length;
  return (
    <ul className={cx('evidence-list', compact && 'evidence-list--compact')}>
      {shown.map((ev, idx) => {
        const loc = evidenceLocationText(ev.location) || (ev.span?.start_line ? `${ev.ref ?? ''}` : '');
        return (
          <li key={`${ev.ref ?? ev.kind ?? 'ev'}-${idx}`} className="evidence-item">
            <span className={`evidence-kind evidence-kind--${String(ev.kind ?? 'other').toLowerCase()}`}>{evidenceKindLabel(ev.kind)}</span>
            {ev.ref ? <span className="evidence-ref mono">{ev.ref}</span> : null}
            <span className="evidence-label">{ev.label ?? ''}</span>
            {loc && loc !== ev.ref ? <span className="evidence-loc mono">{loc}</span> : null}
          </li>
        );
      })}
      {rest > 0 ? <li className="evidence-more">另有 {rest} 条证据（在详情中展开）</li> : null}
    </ul>
  );
}

export function UnknownsList({ items, title = '缺口 / 未知', tone = 'default' }: { items?: (string | undefined | null)[] | null; title?: string; tone?: 'default' | 'red' | 'inline' }) {
  const list = (items ?? []).filter((x): x is string => Boolean(x && String(x).trim()));
  if (!list.length) return null;
  return (
    <div className={cx('gap-list', tone === 'red' && 'gap-list--red', tone === 'inline' && 'gap-list--inline')}>
      {tone !== 'inline' ? (
        <p className="gap-list__title">
          <ShieldAlert size={13} aria-hidden="true" />
          {title}
          <span className="gap-list__count">{list.length}</span>
        </p>
      ) : null}
      <ul>
        {list.map((item, i) => (
          <li key={i}>{item}</li>
        ))}
      </ul>
    </div>
  );
}

export function CounterexampleList({ items, title = '反例' }: { items?: { inputs?: string; difference?: string; claim?: string }[] | null; title?: string }) {
  const list = items ?? [];
  if (!list.length) return null;
  return (
    <div className="counterexample-list">
      <p className="counterexample-list__title">
        <Scale size={13} aria-hidden="true" />
        {title}
        <span className="gap-list__count">{list.length}</span>
      </p>
      {list.map((item, i) => (
        <div className="counterexample" key={i}>
          <div className="counterexample__input">
            <span className="counterexample__k">输入</span>
            <code className="mono">{item.inputs ?? '—'}</code>
          </div>
          <div className="counterexample__diff">
            <span className="counterexample__k">差异</span>
            <span>{item.difference ?? '—'}</span>
          </div>
          {item.claim ? <span className="counterexample__claim mono">{item.claim}</span> : null}
        </div>
      ))}
    </div>
  );
}

/** 可展开的结论块：用于仪表盘、Explorer 证据栏与搜索详情。 */
export function ClaimBlock({ claim, defaultOpen = false, dense = false }: { claim: Claim; defaultOpen?: boolean; dense?: boolean }) {
  const [open, setOpen] = useState(defaultOpen);
  const tone = strengthMeta(claim.strength).tone;
  const hasDetails = Boolean(
    claim.value || claim.scope || claim.assumptions?.length || claim.unknowns?.length || claim.evidence?.length || claim.counterexamples?.length,
  );
  return (
    <article className={cx('claim-block', `claim-block--${tone}`, dense && 'claim-block--dense', open && 'is-open')}>
      <button
        type="button"
        className="claim-block__head"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        disabled={!hasDetails}
      >
        <span className="claim-block__lead">
          <span className="claim-block__pred">{claim.predicate_label ?? claim.predicate ?? '结论'}</span>
          <StrengthBadge strength={claim.strength} />
        </span>
        <span className="claim-block__summary">{claim.summary ?? claim.value ?? '（无摘要）'}</span>
        {hasDetails ? <ChevronDown size={15} className={cx('claim-block__chev', open && 'is-open')} aria-hidden="true" /> : null}
      </button>
      {open && hasDetails ? (
        <div className="claim-block__body">
          {claim.value ? (
            <div className="claim-block__value-row">
              <span className="claim-block__k">取值 / 结论</span>
              <code className="claim-block__value mono">{claim.value}</code>
            </div>
          ) : null}
          <dl className="claim-meta">
            {claim.quantifier ? (
              <div>
                <dt>量词</dt>
                <dd className="mono">{claim.quantifier}</dd>
              </div>
            ) : null}
            {claim.coverage ? (
              <div>
                <dt>覆盖</dt>
                <dd className="mono">{claim.coverage}</dd>
              </div>
            ) : null}
            {claim.basis ? (
              <div>
                <dt>依据</dt>
                <dd className="mono">{claim.basis}</dd>
              </div>
            ) : null}
            {claim.scope?.domain ? (
              <div>
                <dt>运算域</dt>
                <dd className="mono">{claim.scope.domain}</dd>
              </div>
            ) : null}
            {claim.scope?.entry ? (
              <div>
                <dt>入口</dt>
                <dd className="mono">{claim.scope.entry}</dd>
              </div>
            ) : null}
            {claim.lifecycle ? (
              <div>
                <dt>生命周期</dt>
                <dd className="mono">{claim.lifecycle}</dd>
              </div>
            ) : null}
          </dl>
          {claim.scope?.preconditions?.length ? (
            <div className="claim-block__pre">
              <span className="claim-block__k">前提</span>
              <ul className="mini-list">
                {claim.scope.preconditions.map((p, i) => (
                  <li key={i}>{p}</li>
                ))}
              </ul>
            </div>
          ) : null}
          {claim.assumptions?.length ? (
            <div className="claim-block__pre">
              <span className="claim-block__k">假设</span>
              <ul className="mini-list">
                {claim.assumptions.map((p, i) => (
                  <li key={i}>{p}</li>
                ))}
              </ul>
            </div>
          ) : null}
          <UnknownsList items={claim.unknowns} />
          <CounterexampleList items={claim.counterexamples} />
          {claim.evidence?.length ? (
            <div className="claim-block__evidence">
              <span className="claim-block__k">证据与规则</span>
              <EvidenceList items={claim.evidence} compact />
            </div>
          ) : null}
        </div>
      ) : null}
    </article>
  );
}

/** 轻量的“为什么可信”条：给页面顶部用。 */
export function EvidencePrinciple({ children }: { children?: ReactNode }) {
  return (
    <p className="evidence-principle">
      <span className="evidence-principle__mark" aria-hidden="true"><FileText size={13} /></span>
      {children ?? '每条结论都保留依据、条件与缺口；模型建议只进入候选区，不写入事实层。'}
    </p>
  );
}

export function ModelOnlyMark() {
  return (
    <span className="model-only-mark" title="模型只给候选；人工确认只表示显示偏好，不是数学证明">
      <Sparkles size={12} aria-hidden="true" /> 仅候选
    </span>
  );
}
