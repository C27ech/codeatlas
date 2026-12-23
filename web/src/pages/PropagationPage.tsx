import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import {
  AlertTriangle,
  ArrowRight,
  ArrowUpRight,
  Check,
  CheckCircle2,
  CornerDownRight,
  History,
  Info,
  PencilLine,
  Plus,
  RotateCcw,
  ShieldAlert,
  Sparkles,
  Tags,
  Undo2,
  X,
  XCircle,
} from 'lucide-react';
import { ApiError, createAnnotation, confirmAnnotation, revokeAnnotation } from '../api';
import { useApp } from '../state/AppContext';
import { useToast } from '../state/ToastContext';
import { useDocumentTitle } from '../lib/hooks';
import {
  formatDateTime,
  kindLabel,
  strengthMeta,
} from '../lib/format';
import type { Annotation, EffectiveOperationLabel, Entity, Operation, Snapshot } from '../types';
import {
  Button,
  Callout,
  ConfirmDialog,
  EmptyState,
  ErrorState,
  PageHeader,
  SectionHead,
  StrengthBadge,
  Tag,
  ToneTag,
  cx,
} from '../components/ui';
import { ClaimBlock } from '../components/EvidenceView';

interface EvidenceOption {
  ref: string;
  label: string;
  kind: string;
}

interface FormState {
  displayName: string;
  displayNameZh: string;
  aliases: string;
  scopeLabel: string;
  note: string;
  evidenceRefs: string[];
}

interface ConflictState {
  existing: Annotation[];
  payload: ReturnType<typeof buildPayload>;
}

interface RevokeReport {
  ann: Annotation;
  affectedEntities: string[];
  affectedOperations: string[];
  at: string;
}

function buildPayload(fieldId: string, entity: Entity | undefined, form: FormState) {
  const aliases = form.aliases.split(/[,，、\n]/).map((s) => s.trim()).filter(Boolean);
  return {
    target_id: fieldId,
    display_name: form.displayName.trim(),
    display_name_zh: form.displayNameZh.trim() || undefined,
    aliases,
    scope: {
      type: entity?.owner_type ?? entity?.kind ?? 'field',
      layout: 'V2',
      label: form.scopeLabel.trim() || '仅当前字段作用域',
    },
    note: form.note.trim(),
    evidence_refs: form.evidenceRefs,
    source: 'user' as const,
  };
}

function isActiveAt(ann: Annotation, seq: number): boolean {
  const from = ann.valid_from_seq ?? 1;
  const revokedAt = ann.revoked_at_seq;
  return from <= seq && (revokedAt == null || revokedAt > seq) && ann.status !== 'revoked';
}

function scopeText(scope: Annotation['scope']): string {
  if (!scope) return '未注明范围';
  if (typeof scope === 'string') return scope;
  return scope.label ?? [scope.type, scope.layout].filter(Boolean).join(' · ') ?? '未注明范围';
}

function deriveScope(snapshot: Snapshot, fieldId: string, field: Entity | undefined) {
  const eff = snapshot.effective_labels?.entities?.[fieldId];
  const annIds = new Set(eff?.annotation_ids ?? []);
  const ops = snapshot.operations ?? [];
  const inScope = new Set<string>();
  const reads: Operation[] = [];
  const writes: Operation[] = [];
  const roles: { op: Operation; label: string; index?: number; annIds: string[] }[] = [];
  for (const op of ops) {
    const effOp: EffectiveOperationLabel | undefined = snapshot.effective_labels?.operations?.[op.id];
    const directField = op.field_entity === fieldId || op.location?.entity_id === fieldId;
    const viaAnn = (effOp?.annotation_ids ?? []).some((id) => annIds.has(id));
    if ((op.kind === 'read' || op.kind === 'write') && directField) {
      inScope.add(op.id);
      if (op.kind === 'read') reads.push(op);
      else writes.push(op);
    }
    const roleList = effOp?.role_labels ?? [];
    for (const rl of roleList) {
      const bound = (rl.annotation_ids ?? []).filter((id) => annIds.has(id));
      if (bound.length) {
        inScope.add(op.id);
        roles.push({ op, label: rl.label, index: rl.index, annIds: bound });
      }
    }
    if (viaAnn && op.kind !== 'read' && op.kind !== 'write' && !roleList.length) {
      inScope.add(op.id);
      roles.push({ op, label: effOp?.field_label ?? '候选名称传播', annIds: effOp?.annotation_ids ?? [] });
    }
  }
  // 结构族 / 同名异主字段：明确列出不传播范围
  const excluded: { label: string; reason: string; id?: string }[] = [];
  const fields = (snapshot.entities ?? []).filter((e) => e.kind === 'field');
  for (const f of fields) {
    if (f.id !== fieldId && f.name === field?.name) {
      excluded.push({ id: f.id, label: f.owner_type ? `${f.owner_type}.${f.name}` : f.name, reason: '同名异主字段：身份不同，名称不传播' });
    }
  }
  for (const fam of snapshot.structure?.families ?? []) {
    const memberIds = (fam.members ?? []).map((m) => m.entity_id);
    if (memberIds.includes(fieldId)) {
      const others = (fam.members ?? []).filter((m) => m.entity_id !== fieldId).map((m) => m.name ?? m.entity_id.split(':').pop());
      excluded.push({ label: `结构族 ${fam.title ?? fam.id}（${others.join('、')}）`, reason: '共享的只是计算说明；业务名称按字段分别成立' });
    }
  }
  if (excluded.length < 1) {
    excluded.push({ label: '相似结构 / 通用函数参数', reason: '不按算法相似或形参名称传播' });
  }
  return { reads, writes, roles, inScope, excluded, eff };
}

function fieldEvidenceOptions(snapshot: Snapshot, fieldId: string, field: Entity | undefined, anns: Annotation[]): EvidenceOption[] {
  const out: EvidenceOption[] = [];
  const seen = new Set<string>();
  const push = (opt: EvidenceOption) => {
    if (!opt.ref || seen.has(opt.ref)) return;
    seen.add(opt.ref);
    out.push(opt);
  };
  for (const c of (snapshot.claims ?? []).filter((c) => c.subject === fieldId)) {
    push({ ref: c.id, label: `${c.predicate_label ?? '结论'} · ${c.summary ?? c.value ?? ''}`, kind: 'claim' });
  }
  for (const op of (snapshot.operations ?? []).filter((o) => o.field_entity === fieldId || o.location?.entity_id === fieldId)) {
    push({ ref: op.id, label: `操作 L${op.line ?? '—'} · ${op.label ?? op.kind}`, kind: 'operation' });
  }
  // 仅加入可被 API 校验通过的引用：已存在的 claim / operation id。
  // 批注旧证据中的 E1 / task_0001 等任务内编号不是快照证据引用，不能作为 evidence_refs 提交。
  const claimIdSet = new Set((snapshot.claims ?? []).map((c) => c.id));
  const opIdSet = new Set((snapshot.operations ?? []).map((o) => o.id));
  for (const a of anns) {
    for (const ev of a.evidence ?? []) {
      const ref = ev.ref ? String(ev.ref) : '';
      if (!ref || !(claimIdSet.has(ref) || opIdSet.has(ref))) continue;
      push({ ref, label: ev.label ?? ref, kind: ev.kind ?? 'source' });
    }
  }
  // 相关函数结论（例如 clamp_sub / update_health 的严格下降、下界与界面线索）
  const relatedFns = new Set<string>();
  for (const op of snapshot.operations ?? []) {
    if ((op.field_entity === fieldId || op.location?.entity_id === fieldId) && op.entity_id) relatedFns.add(op.entity_id);
  }
  const relatedPredicates = new Set(['write_effect', 'lower_bound', 'strict_decrease', 'non_increasing', 'clamp_lower_bound']);
  for (const c of snapshot.claims ?? []) {
    if (!c.subject || !relatedFns.has(c.subject)) continue;
    if (relatedPredicates.has(String(c.predicate)) || (c.predicate === 'external_effect' && /health_bar|shield_bar/.test(String(c.subject) + String(c.summary)))) {
      push({ ref: c.id, label: `${c.predicate_label ?? '结论'} · ${c.summary ?? c.value ?? ''}`, kind: 'claim' });
    }
  }
  void field;
  return out;
}

function defaultForm(fieldId: string, field: Entity | undefined, ann: Annotation | undefined, options: EvidenceOption[]): FormState {
  const scopeLabel = ann ? scopeText(ann.scope) : field?.owner_type ? `仅 ${field.owner_type} 字段（布局 V2）` : '仅当前字段作用域';
  const refs = (ann?.evidence ?? []).map((e) => String(e.ref ?? '')).filter((r) => r && options.some((o) => o.ref === r));
  const initialRefs = refs.length ? refs : options.filter((o) => o.kind === 'operation' || o.kind === 'claim').slice(0, 2).map((o) => o.ref);
  return {
    displayName: ann?.display_name ?? '',
    displayNameZh: ann?.display_name_zh ?? '',
    aliases: (ann?.aliases ?? []).join('、'),
    scopeLabel,
    note: ann?.note ?? '',
    evidenceRefs: initialRefs,
  };
}

export default function PropagationPage() {
  useDocumentTitle('语义命名');
  const { view, refresh, reportError } = useApp();
  const { pushToast } = useToast();
  const navigate = useNavigate();
  const [sp, setSp] = useSearchParams();
  const snapshot = view?.snapshot ?? null;
  const allAnnotations = view?.allAnnotations ?? [];
  const seq = snapshot?.seq ?? 1;
  const fields = useMemo(
    () => (snapshot?.entities ?? [])
      .filter((e) => e.kind === 'field')
      .slice()
      .sort((a, b) => Number(a.owner_type !== 'PlayerState') - Number(b.owner_type !== 'PlayerState') || a.name.localeCompare(b.name) || (a.owner_type ?? '').localeCompare(b.owner_type ?? '')),
    [snapshot],
  );
  const fieldParam = sp.get('field') ?? '';
  const selectedFieldId = fields.some((f) => f.id === fieldParam) ? fieldParam : (fields.find((f) => snapshot?.effective_labels?.entities?.[f.id]?.display_name)?.id ?? fields[0]?.id ?? '');
  const field = fields.find((f) => f.id === selectedFieldId);
  const eff = selectedFieldId ? snapshot?.effective_labels?.entities?.[selectedFieldId] : undefined;
  const fieldAnns = useMemo(() => allAnnotations.filter((a) => a.target_id === selectedFieldId), [allAnnotations, selectedFieldId]);
  const activeAnn = useMemo(
    () => fieldAnns.find((a) => (a.kind ?? 'name') === 'name' && a.status === 'active' && isActiveAt(a, seq) && a.display_name && eff?.display_name && a.display_name === eff.display_name),
    [fieldAnns, seq, eff],
  );
  const scope = useMemo(() => (snapshot && selectedFieldId ? deriveScope(snapshot, selectedFieldId, field) : null), [snapshot, selectedFieldId, field]);
  const evidenceOptions = useMemo(
    () => (snapshot && selectedFieldId ? fieldEvidenceOptions(snapshot, selectedFieldId, field, fieldAnns) : []),
    [snapshot, selectedFieldId, field, fieldAnns],
  );

  const [form, setForm] = useState<FormState>({ displayName: '', displayNameZh: '', aliases: '', scopeLabel: '', note: '', evidenceRefs: [] });
  const [formError, setFormError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [conflict, setConflict] = useState<ConflictState | null>(null);
  const [conflictBusy, setConflictBusy] = useState<string | null>(null);
  const [successNote, setSuccessNote] = useState<string | null>(null);
  const [correctingId, setCorrectingId] = useState<string | null>(null);
  const [revokeTarget, setRevokeTarget] = useState<Annotation | null>(null);
  const [revoking, setRevoking] = useState(false);
  const [actionBusyId, setActionBusyId] = useState<string | null>(null);
  const [lastRevoke, setLastRevoke] = useState<RevokeReport | null>(null);
  const formRef = useRef<HTMLDivElement | null>(null);

  // 字段切换时重置表单与冲突状态
  useEffect(() => {
    setForm(defaultForm(selectedFieldId, field, activeAnn, evidenceOptions));
    setConflict(null);
    setFormError(null);
    setCorrectingId(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedFieldId, activeAnn?.id, evidenceOptions.length]);

  const selectField = (id: string) => {
    const next = new URLSearchParams(sp);
    next.set('field', id);
    setSp(next, { replace: true });
    setLastRevoke(null);
    setSuccessNote(null);
  };

  const setField = <K extends keyof FormState>(key: K, value: FormState[K]) => {
    setForm((prev) => ({ ...prev, [key]: value }));
    setFormError(null);
    setSuccessNote(null);
  };

  const toggleEvidence = (ref: string) => {
    setForm((prev) => ({ ...prev, evidenceRefs: prev.evidenceRefs.includes(ref) ? prev.evidenceRefs.filter((r) => r !== ref) : [...prev.evidenceRefs, ref] }));
    setSuccessNote(null);
  };

  const resetForm = () => {
    setForm(defaultForm(selectedFieldId, field, activeAnn, evidenceOptions));
    setConflict(null);
    setFormError(null);
    setSuccessNote(null);
    setCorrectingId(null);
  };

  const submit = async (opts: { allowConflict?: boolean } = {}) => {
    if (!selectedFieldId) return;
    if (!form.displayName.trim()) {
      setFormError('请填写显示名（候选）。不需要命名时请保持原名，不要提交空名称。');
      return;
    }
    if (!form.evidenceRefs.length) {
      setFormError('请至少选择一条依据证据：候选名称需要可追溯的依据，不能只凭印象。');
      return;
    }
    const payload = buildPayload(selectedFieldId, field, form);
    setSubmitting(true);
    setFormError(null);
    setSuccessNote(null);
    try {
      const res = await createAnnotation(opts.allowConflict ? { ...payload, allow_conflict: true } : payload);
      setConflict(null);
      setCorrectingId(null);
      await refresh({ silent: true });
      const name = res.annotation?.display_name ?? payload.display_name;
      const hasConflict = Array.isArray(res.conflicts) && res.conflicts.length > 0;
      setSuccessNote(
        hasConflict
          ? `已创建批注 ${res.annotation?.id ?? ''}，但名称 “${name}” 与现有解释冲突：冲突期间不会传播，请撤销其中一个。`
          : `已应用候选 “${name}”${payload.display_name_zh ? `（${payload.display_name_zh}）` : ''}，仅作用于 ${field?.owner_type ?? ''}.${field?.name ?? ''}；传播范围已刷新。`,
      );
      pushToast({
        tone: hasConflict ? 'warning' : 'success',
        title: hasConflict ? '批注已创建，但处于冲突状态' : '命名候选已保存',
        description: hasConflict ? '冲突期间名称不会传播；撤销其中一个批注后自动恢复。' : '原名与实体编号保持不变；人工确认仅表示显示偏好。',
      });
    } catch (err) {
      if (err instanceof ApiError && err.status === 409 && err.code === 'candidate_conflict') {
        const existingRaw = (err.details?.existing ?? []) as unknown;
        const existing = (Array.isArray(existingRaw) ? existingRaw : existingRaw ? [existingRaw] : []) as Annotation[];
        setConflict({ existing, payload });
        setFormError(null);
        pushToast({ tone: 'warning', title: '检测到命名冲突', description: err.message });
      } else {
        setFormError(err instanceof Error ? err.message : '提交失败，请稍后重试。');
        reportError('保存命名候选失败', err);
      }
    } finally {
      setSubmitting(false);
    }
  };

  const resolveConflictAllow = async () => {
    setConflictBusy('allow');
    try {
      await submit({ allowConflict: true });
    } finally {
      setConflictBusy(null);
    }
  };

  const resolveConflictRevoke = async () => {
    if (!conflict) return;
    setConflictBusy('revoke');
    try {
      for (const ex of conflict.existing) {
        if (ex.id) await revokeAnnotation(ex.id);
      }
      setConflict(null);
      const payload = conflict.payload;
      const res = await createAnnotation(payload);
      await refresh({ silent: true });
      setCorrectingId(null);
      setSuccessNote(`已撤销旧批注并应用新候选 “${res.annotation?.display_name ?? payload.display_name}”；旧名称已从生效标签中移除。`);
      pushToast({ tone: 'success', title: '旧批注已撤销，新候选已生效', description: '由于只撤销同一目标上的旧名称，名称传播已恢复。' });
    } catch (err) {
      setFormError(err instanceof Error ? err.message : '处理冲突失败');
      reportError('解决冲突失败', err);
    } finally {
      setConflictBusy(null);
    }
  };

  const resolveConflictUseExisting = () => {
    if (!conflict?.existing?.length) return;
    const ex = conflict.existing[0];
    setForm((prev) => ({
      ...prev,
      displayName: ex.display_name ?? prev.displayName,
      displayNameZh: ex.display_name_zh ?? prev.displayNameZh,
      aliases: (ex.aliases ?? []).join('、'),
      scopeLabel: scopeText(ex.scope),
      note: ex.note ?? prev.note,
    }));
    setConflict(null);
    setFormError(null);
    setSuccessNote(`已改用现有批注 “${ex.display_name}”（${ex.id}）；修改变更前请先撤销它，或提交时选择允许冲突。`);
  };

  const doRevoke = async () => {
    if (!revokeTarget) return;
    setRevoking(true);
    try {
      const res = await revokeAnnotation(revokeTarget.id);
      await refresh({ silent: true });
      setLastRevoke({
        ann: revokeTarget,
        affectedEntities: res.affected_entities ?? [],
        affectedOperations: res.affected_operations ?? [],
        at: new Date().toISOString(),
      });
      setRevokeTarget(null);
      setConflict((cur) => (cur ? { ...cur, existing: cur.existing.filter((a) => a.id !== revokeTarget.id) } : cur));
      pushToast({ tone: 'success', title: `已撤销批注 ${revokeTarget.id}`, description: '立即从生效标签与搜索别名移除；原始名称、原文与独立结论保留。' });
      if (revokeTarget.id === activeAnn?.id) {
        setForm(defaultForm(selectedFieldId, field, undefined, evidenceOptions.filter((o) => !o.label.includes('已撤销'))));
      }
    } catch (err) {
      reportError('撤销批注失败', err);
    } finally {
      setRevoking(false);
    }
  };

  const doConfirm = async (ann: Annotation) => {
    setActionBusyId(ann.id);
    try {
      await confirmAnnotation(ann.id);
      await refresh({ silent: true });
      pushToast({ tone: 'success', title: `已确认显示偏好：${ann.display_name}`, description: '人工确认只表示显示偏好，不是数学证明；原始名称与实体编号不变。' });
    } catch (err) {
      reportError('确认批注失败', err);
    } finally {
      setActionBusyId(null);
    }
  };

  const startCorrect = (ann: Annotation) => {
    const active = isActiveAt(ann, seq);
    setForm({
      displayName: ann.display_name ?? '',
      displayNameZh: ann.display_name_zh ?? '',
      aliases: (ann.aliases ?? []).join('、'),
      scopeLabel: scopeText(ann.scope),
      note: ann.note ?? '',
      evidenceRefs: (ann.evidence ?? []).map((e) => String(e.ref ?? '')).filter(Boolean),
    });
    setCorrectingId(ann.id);
    setFormError(null);
    setSuccessNote(
      active
        ? `正在修正 ${ann.id}（${ann.display_name}）：提交新名称时若旧批注仍生效，会出现冲突面板；可撤销旧批注或显式允许冲突。`
        : `已载入 ${ann.id} 的值；该批注当前不在生效期，提交会创建新的用户批注。`,
    );
    if (ann.target_id && ann.target_id !== selectedFieldId && fields.some((f) => f.id === ann.target_id)) {
      selectField(ann.target_id);
    }
    window.setTimeout(() => {
      formRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' });
      formRef.current?.querySelector<HTMLInputElement>('input')?.focus();
    }, 80);
  };

  /* ------------------ 撤销残留检查（实时基于当前生效标签） ------------------ */
  const residue = useMemo(() => {
    if (!lastRevoke || !snapshot) return null;
    const id = lastRevoke.ann.id;
    const name = lastRevoke.ann.display_name ?? '';
    const labels = snapshot.effective_labels;
    const entityHits = Object.entries(labels?.entities ?? {}).filter(([, v]) => (v.annotation_ids ?? []).includes(id));
    const opHits: string[] = [];
    const roleHits: string[] = [];
    for (const [opId, label] of Object.entries(labels?.operations ?? {})) {
      if ((label.annotation_ids ?? []).includes(id)) opHits.push(opId);
      for (const rl of label.role_labels ?? []) if ((rl.annotation_ids ?? []).includes(id)) roleHits.push(`${opId}#${rl.index ?? 0}`);
    }
    const staleNameTargets = Object.entries(labels?.entities ?? {}).filter(([eid, v]) => name && v.display_name === name && (v.annotation_ids ?? []).every((a) => a === id) && eid === lastRevoke.ann.target_id);
    const opsInScope = lastRevoke.affectedOperations.filter((opId) => (snapshot.operations ?? []).some((o) => o.id === opId));
    return {
      entityHits,
      opHits,
      roleHits,
      staleNameTargets,
      affectedOpsStillInSnapshot: opsInScope.length,
      total: entityHits.length + opHits.length + roleHits.length + staleNameTargets.length,
    };
  }, [lastRevoke, snapshot]);

  const snapshotRail = view?.snapshots ?? [];
  const timeline = useMemo(
    () => allAnnotations.slice().sort((a, b) => String(b.created_at ?? '').localeCompare(String(a.created_at ?? ''))),
    [allAnnotations],
  );

  if (!snapshot) {
    return (
      <div className="page-inner">
        <PageHeader index="04" kicker="PROPAGATION / 语义命名" title="名字是候选，不是事实。" lede="当前没有可用的快照。" />
        <EmptyState icon={<Tags size={26} />} title="请先构建快照" description="命名候选、传播范围与批注历史都依附于某个快照版本。" action={<Button variant="primary" onClick={() => navigate('/artifacts')}>前往版本与构建</Button>} />
      </div>
    );
  }

  const hasConflict = Boolean(eff?.has_conflict);
  const effOpsCount = scope ? scope.reads.length + scope.writes.length + scope.roles.length : 0;

  return (
    <div className="page-inner propagation-page">
      <PageHeader
        index="04"
        kicker="PROPAGATION / 语义命名"
        title={<>名字是候选，<em>不是事实。</em></>}
        lede="一个字段的显示名只沿它自己的绑定传播：目标字段、READ / WRITE 操作与显式标注的参数角色。原名、实体编号、数学结论永远不动；同名异主字段、结构族与通用函数参数不继承名称。"
        actions={
          <div className="prop-head-actions">
            <Button variant="primary" icon={<Sparkles size={14} />} onClick={() => navigate('/enrichment?plan=1')}>
              运行脚本补义 <ArrowRight size={13} aria-hidden="true" />
            </Button>
            <Button variant="secondary" icon={<ArrowUpRight size={14} />} onClick={() => navigate('/search?q=' + encodeURIComponent('哪里会降低生命值？'))}>
              用别名检索验证
            </Button>
          </div>
        }
      />

      <section className="prop-rules ink-panel" aria-label="传播规则">
        <div className="prop-rules__lead">
          <p className="ink-panel__kicker">PROPAGATION CONTRACT / 传播契约</p>
          <p className="prop-rules__quote">“候选 ≠ 事实；原名仍保留。”</p>
        </div>
        <div className="prop-rules__item">
          <span className="prop-rules__num mono">01</span>
          <div><p className="prop-rules__title">按字段作用域传播</p><p>只到目标字段、READ / WRITE 与显式绑定的参数角色；不按字符串全局替换。</p></div>
        </div>
        <div className="prop-rules__item">
          <span className="prop-rules__num mono">02</span>
          <div><p className="prop-rules__title">冲突时冻结</p><p>同一目标上两个不同 display_name 同时生效 → has_conflict，两者均不传播。</p></div>
        </div>
        <div className="prop-rules__item">
          <span className="prop-rules__num mono">03</span>
          <div><p className="prop-rules__title">撤销即失效</p><p>从 effective_labels 与搜索别名立即移除；原文、数学结论与独立批注保留。</p></div>
        </div>
      </section>

      <div className="prop-grid">
        {/* ------------------------------ Field index ------------------------------ */}
        <aside className="prop-side" aria-label="字段索引与快照版本">
          <div className="panel prop-side__panel">
            <div className="prop-side__head">
              <span className="kicker">FIELDS / 字段索引</span>
              <span className="mono">{fields.length}</span>
            </div>
            <ul className="field-index">
              {fields.map((f) => {
                const e = snapshot.effective_labels?.entities?.[f.id];
                const count = allAnnotations.filter((a) => a.target_id === f.id).length;
                const active = f.id === selectedFieldId;
                return (
                  <li key={f.id}>
                    <button
                      type="button"
                      className={cx('field-index-row', active && 'is-active', e?.has_conflict && 'has-conflict')}
                      onClick={() => selectField(f.id)}
                      aria-current={active ? 'true' : undefined}
                    >
                      <span className="field-index-row__top">
                        <span className="field-index-row__owner mono">{f.owner_type}.{f.name}</span>
                        <span className="field-index-row__count mono">{count}</span>
                      </span>
                      <span className="field-index-row__state">
                        {e?.has_conflict ? (
                          <><StrengthBadge strength="conflict" size="sm" /><span>冲突 · 暂不传播</span></>
                        ) : e?.display_name ? (
                          <><StrengthBadge strength="candidate" size="sm" /><span className="field-index-row__cand">候选 {e.display_name}</span>{e.display_name_zh ? <span className="field-index-row__zh">{e.display_name_zh}</span> : null}</>
                        ) : (
                          <><StrengthBadge strength="unknown" size="sm" /><span>未命名 · 保持原名</span></>
                        )}
                      </span>
                      {e?.display_name_zh && !e.has_conflict ? (
                        <span className="field-index-row__aliases">{(e.aliases ?? []).slice(0, 4).join(' · ') || '—'}</span>
                      ) : (
                        <span className="field-index-row__aliases">{f.owner_type === 'InventoryState' ? '与 PlayerState.field_18 同偏移，独立作用域' : '尚无业务名候选'}</span>
                      )}
                    </button>
                  </li>
                );
              })}
            </ul>
            <p className="prop-side__note"><ShieldAlert size={12} aria-hidden="true" /> 未列出的实体没有生效命名候选；同偏移或同形不会自动获得名称。</p>
          </div>

          <div className="panel prop-side__panel">
            <div className="prop-side__head">
              <span className="kicker">VERSIONS / 版本时间线</span>
              <History size={13} aria-hidden="true" />
            </div>
            <ol className="version-rail">
              {snapshotRail.map((s, i) => {
                const current = s.id === view?.raw.current_snapshot_id;
                const viewing = s.id === snapshot.id;
                return (
                  <li key={s.id} className={cx('version-rail__item', current && 'is-current', viewing && 'is-viewing')}>
                    <span className="version-rail__dot" aria-hidden="true" />
                    <div className="version-rail__body">
                      <p className="version-rail__title">
                        <span className="mono">S{s.seq ?? i + 1}</span>
                        {current ? <span className="version-rail__badge">当前</span> : null}
                        {viewing && !current ? <span className="version-rail__badge version-rail__badge--view">正在查看</span> : null}
                      </p>
                      <p className="version-rail__label">{s.label ?? '未命名快照'}</p>
                      <p className="version-rail__meta mono">{formatDateTime(s.created_at)}{s.rebuild ? ` · 复用 ${s.rebuild.reused_functions ?? 0} / 分析 ${s.rebuild.analyzed_functions ?? 0}` : ''}</p>
                    </div>
                  </li>
                );
              })}
            </ol>
            <p className="prop-side__note">批注按 valid_from_seq / revoked_at_seq 生效；查看历史快照时，只显示当时有效的名称。</p>
            <button type="button" className="text-link prop-side__link" onClick={() => navigate('/artifacts')}>打开版本与构建 <ArrowRight size={13} aria-hidden="true" /></button>
          </div>
        </aside>

        {/* ------------------------------ Main dossier ------------------------------ */}
        <main className="prop-main">
          <section className="panel prop-dossier" aria-labelledby="field-title">
            <div className="prop-dossier__head">
              <div>
                <p className="kicker">FIELD DOSSIER / 字段档案</p>
                <h2 className="prop-dossier__name" id="field-title">
                  <span className="prop-dossier__owner mono">{field?.owner_type}.</span>
                  <span className="mono">{field?.name}</span>
                  <span className="prop-dossier__kind">{kindLabel(field?.kind)} · 原名保留</span>
                </h2>
                <p className="prop-dossier__path mono">{field?.path}:{field?.span?.start_line ?? '—'} · 布局 V2 · 偏移 {field ? (field.name === 'field_18' ? '0x18' : field.name === 'field_24' ? '0x24' : '—') : '—'}</p>
              </div>
              <div className="prop-dossier__status">
                {hasConflict ? (
                  <div className="prop-conflict-banner" role="alert">
                    <AlertTriangle size={15} aria-hidden="true" />
                    <div>
                      <p>命名冲突：当前有两个不同的生效名称</p>
                      <span>两者均不传播；撤销其中一个后自动恢复。原名 {field?.name} 保留。</span>
                    </div>
                  </div>
                ) : eff?.display_name ? (
                  <div className="prop-current">
                    <span className="kicker">EFFECTIVE LABEL / 当前生效标签</span>
                    <div className="prop-current__row">
                      <StrengthBadge strength="candidate" />
                      <span className="prop-current__name">{eff.display_name}</span>
                      <span className="prop-current__zh">{eff.display_name_zh}</span>
                      {eff.confirmed ? <ToneTag tone="proved">已确认显示偏好</ToneTag> : <ToneTag tone="candidate">模型 / 用户候选</ToneTag>}
                    </div>
                    <p className="prop-current__orig">原名 <span className="mono">{field?.owner_type}.{field?.name}</span> 与实体编号不变；显示名不写回源码。</p>
                  </div>
                ) : (
                  <div className="prop-current prop-current--empty">
                    <span className="kicker">EFFECTIVE LABEL / 当前生效标签</span>
                    <p className="prop-current__none">未命名 <span className="mono">{field?.owner_type}.{field?.name}</span> 保持原名；候选名称空缺。可在下方提交人工命名或运行脚本补义。</p>
                  </div>
                )}
              </div>
            </div>

            {eff?.aliases?.length ? (
              <div className="prop-aliases">
                <span className="prop-aliases__k">召回别名</span>
                {eff.aliases.map((a) => <span key={a} className="term-chip">{a}</span>)}
                <span className="prop-aliases__note">只用于搜索召回；别名不作为事实。{eff.has_conflict ? '冲突期间别名不传播。' : ''}</span>
              </div>
            ) : null}

            <div className="prop-dossier__summary">
              <p>{field?.summary ?? '（无字段摘要）'}</p>
              {activeAnn ? (
                <div className="prop-ann-quote">
                  <span className="kicker">批注说明</span>
                  <p>{activeAnn.note ?? '—'}</p>
                  <p className="prop-ann-quote__meta">
                    <span className="mono">{activeAnn.id}</span> · 来源 {activeAnn.source ?? '—'} · 生效自 S{activeAnn.valid_from_seq ?? 1} · 作用域 {scopeText(activeAnn.scope)} · 人工确认仅表示显示偏好，不是数学证明
                  </p>
                </div>
              ) : null}
            </div>
          </section>

          {/* Propagation preview */}
          <section className="panel prop-scope" aria-labelledby="scope-title">
            <SectionHead
              index="01"
              kicker="PROPAGATION PREVIEW / 传播范围预览"
              title={<span id="scope-title">这个名字究竟会出现在哪里？</span>}
              description={
                <>
                  依据当前 <code className="inline-code">effective_labels</code> 与 operations 的 READS / WRITES / role_labels 实时计算。
                  {eff?.display_name ? <> 显示名 “{eff.display_name}” 只影响以下 <b className="mono">{effOpsCount}</b> 个位置。</> : ' 当前没有生效名称：以下读写位置仍是“直连依据”，不携带候选名。'}
                </>
              }
            />
            <div className="scope-stats">
              <div className="scope-stat"><span className="scope-stat__num mono">{scope?.reads.length ?? 0}</span><span>读取 READ</span></div>
              <div className="scope-stat"><span className="scope-stat__num mono">{scope?.writes.length ?? 0}</span><span>写入 WRITE</span></div>
              <div className="scope-stat"><span className="scope-stat__num mono">{scope?.roles.length ?? 0}</span><span>参数角色 ROLE</span></div>
              <div className="scope-stat scope-stat--excluded"><span className="scope-stat__num mono">{scope?.excluded.length ?? 0}</span><span>明确不传播</span></div>
              <div className="scope-stat scope-stat--scope"><span className="scope-stat__num mono">1</span><span>字段作用域</span></div>
            </div>

            <div className="scope-columns">
              <div className="scope-col">
                <h3 className="scope-col__title"><span className="scope-dot scope-dot--read" aria-hidden="true" /> 读取 · READ <span className="mono">{scope?.reads.length ?? 0}</span></h3>
                {scope?.reads.length ? (
                  <ul className="scope-op-list">
                    {scope.reads.map((op) => {
                      const eo = snapshot.effective_labels?.operations?.[op.id];
                      return (
                        <li key={op.id}>
                          <button type="button" className="scope-op" onClick={() => navigate(`/explorer?focus=${encodeURIComponent(op.entity_id ?? '')}&op=${encodeURIComponent(op.id)}`)}>
                            <span className="scope-op__where mono">L{op.line ?? '—'}</span>
                            <span className="scope-op__body">
                              <span className="scope-op__label">{op.label ?? '读取字段'}</span>
                              <span className="scope-op__fn mono">{op.function ?? op.entity_id?.split(':').pop()}</span>
                              <span className="scope-op__labels">
                                {eo?.field_label ? <span className="scope-label">{eo.field_label}</span> : <span className="scope-label scope-label--muted">无候选标签</span>}
                                {eo?.role_labels?.map((rl, i) => <span key={i} className="scope-label scope-label--role">{rl.label}</span>)}
                              </span>
                              {op.condition?.length ? <span className="scope-op__cond mono">{op.condition.join(' ∧ ')}</span> : null}
                            </span>
                            <ArrowUpRight size={13} aria-hidden="true" />
                          </button>
                        </li>
                      );
                    })}
                  </ul>
                ) : <p className="scope-empty">没有读取操作被当前名称作用域覆盖。</p>}
              </div>

              <div className="scope-col">
                <h3 className="scope-col__title"><span className="scope-dot scope-dot--write" aria-hidden="true" /> 写入 · WRITE <span className="mono">{scope?.writes.length ?? 0}</span></h3>
                {scope?.writes.length ? (
                  <ul className="scope-op-list">
                    {scope.writes.map((op) => {
                      const eo = snapshot.effective_labels?.operations?.[op.id];
                      return (
                        <li key={op.id}>
                          <button type="button" className="scope-op" onClick={() => navigate(`/explorer?focus=${encodeURIComponent(op.entity_id ?? '')}&op=${encodeURIComponent(op.id)}`)}>
                            <span className="scope-op__where mono">L{op.line ?? '—'}</span>
                            <span className="scope-op__body">
                              <span className="scope-op__label">{op.label ?? '写入字段'}</span>
                              <span className="scope-op__fn mono">{op.function ?? op.entity_id?.split(':').pop()}</span>
                              <span className="scope-op__values mono">
                                {op.old_value ? <>旧 {op.old_value}</> : null}
                                {op.new_value ? <> → 新 {op.new_value}</> : null}
                                {op.condition?.length ? <> · 条件 {op.condition.join(' ∧ ')}</> : null}
                              </span>
                              <span className="scope-op__labels">
                                {eo?.field_label ? <span className="scope-label">{eo.field_label}</span> : <span className="scope-label scope-label--muted">无候选标签</span>}
                                {eo?.role_labels?.map((rl, i) => <span key={i} className="scope-label scope-label--role">{rl.label}</span>)}
                              </span>
                            </span>
                            <ArrowUpRight size={13} aria-hidden="true" />
                          </button>
                        </li>
                      );
                    })}
                  </ul>
                ) : <p className="scope-empty">没有写入操作被当前名称作用域覆盖。</p>}
              </div>
            </div>

            <div className="scope-roles">
              <h3 className="scope-col__title"><CornerDownRight size={13} aria-hidden="true" /> 调用参数角色 · role_labels <span className="mono">{scope?.roles.length ?? 0}</span></h3>
              {scope?.roles.length ? (
                <ul className="role-list">
                  {scope.roles.map((r, i) => (
                    <li key={`${r.op.id}-${i}`}>
                      <button type="button" className="role-row" onClick={() => navigate(`/explorer?focus=${encodeURIComponent(r.op.entity_id ?? '')}&op=${encodeURIComponent(r.op.id)}`)}>
                        <span className="mono role-row__where">{r.op.function}.L{r.op.line ?? '—'}</span>
                        <span className="role-row__op">{r.op.label ?? r.op.kind}</span>
                        <span className="role-row__arg mono">arg[{r.index ?? '—'}]</span>
                        <span className="scope-label scope-label--role">{r.label}</span>
                        {r.op.condition?.length ? <span className="mono scope-op__cond">{r.op.condition.join(' ∧ ')}</span> : null}
                        <ArrowUpRight size={12} aria-hidden="true" />
                      </button>
                    </li>
                  ))}
                </ul>
              ) : <p className="scope-empty">没有显式绑定的参数角色被当前名称作用域覆盖。通用函数形参不会因字段名而被全局标注。</p>}
              <p className="scope-roles__note"><Info size={12} aria-hidden="true" /> 参数角色来自操作上的显式 role_labels 与其 annotation_ids；不按名称字符串匹配其他调用方。</p>
            </div>

            <div className="scope-excluded">
              <h3 className="scope-col__title"><ShieldAlert size={13} aria-hidden="true" /> 明确不传播（边界检查）</h3>
              <ul className="excluded-list">
                {(scope?.excluded ?? []).map((x, i) => (
                  <li key={i}>
                    <span className="excluded-list__x" aria-hidden="true">×</span>
                    <span className="excluded-list__label mono">{x.label}</span>
                    <span className="excluded-list__reason">{x.reason}</span>
                  </li>
                ))}
              </ul>
              <p className="scope-excluded__note">
                即使 <span className="mono">InventoryState.field_18</span> 与 <span className="mono">PlayerState.field_18</span> 同偏移、同公式，它仍保持原名；结构族只共享说明，不共享名称。
              </p>
            </div>
          </section>

          {/* Form */}
          <section className="panel prop-form-panel" ref={formRef} aria-labelledby="form-title">
            <SectionHead
              index="02"
              kicker="ANNOTATE / 提交命名候选"
              title={<span id="form-title">{correctingId ? `修正批注 ${correctingId}` : activeAnn ? '修正或补充当前候选' : '给这个字段一个可追溯的候选名'}</span>}
              description="提交后写入批注层（source=user, confirmed=true）。人工确认只表示显示偏好，不是数学证明；显示名不写回源码，实体编号不变。"
              action={
                <div className="prop-form-head-actions">
                  {activeAnn ? <Button variant="ghost" size="sm" icon={<RotateCcw size={13} />} onClick={resetForm}>恢复当前值</Button> : null}
                  <Button variant="ghost" size="sm" icon={<Plus size={13} />} onClick={() => { setForm({ ...defaultForm(selectedFieldId, field, undefined, evidenceOptions), displayName: '', displayNameZh: '', aliases: '', note: '' }); setCorrectingId(null); setSuccessNote(null); setConflict(null); }}>新建空白</Button>
                </div>
              }
            />

            {successNote ? (
              <div className="prop-success" role="status">
                <CheckCircle2 size={15} aria-hidden="true" />
                <p>{successNote}</p>
                <button type="button" aria-label="关闭提示" onClick={() => setSuccessNote(null)}><X size={13} aria-hidden="true" /></button>
              </div>
            ) : null}

            {conflict ? (
              <div className="prop-conflict-box" role="alert">
                <div className="prop-conflict-box__head">
                  <AlertTriangle size={17} aria-hidden="true" />
                  <div>
                    <p className="prop-conflict-box__title">与现有生效批注冲突</p>
                    <p>同一目标上已存在不同的 display_name：<b className="mono">{conflict.existing.map((a) => a.display_name).join('、') || '现有批注'}</b>。默认不允许冲突；请选择以下处理方式。</p>
                  </div>
                </div>
                {conflict.existing.length ? (
                  <ul className="conflict-existing">
                    {conflict.existing.map((a) => (
                      <li key={a.id}>
                        <StrengthBadge strength="candidate" size="sm" />
                        <span className="conflict-existing__name">{a.display_name}</span>
                        {a.display_name_zh ? <span>{a.display_name_zh}</span> : null}
                        <span className="mono">{a.id}</span>
                        <span className="muted">{scopeText(a.scope)}</span>
                      </li>
                    ))}
                  </ul>
                ) : null}
                <div className="prop-conflict-box__actions">
                  <Button variant="primary" size="sm" loading={conflictBusy === 'revoke'} disabled={conflictBusy != null} icon={<Undo2 size={13} />} onClick={resolveConflictRevoke}>
                    撤销已有并采用新名称
                  </Button>
                  <Button variant="secondary" size="sm" loading={conflictBusy === 'allow'} disabled={conflictBusy != null} icon={<AlertTriangle size={13} />} onClick={resolveConflictAllow}>
                    允许冲突并提交
                  </Button>
                  <Button variant="ghost" size="sm" disabled={conflictBusy != null} onClick={resolveConflictUseExisting}>
                    改用已有名称
                  </Button>
                  <Button variant="ghost" size="sm" disabled={conflictBusy != null} onClick={() => setConflict(null)}>
                    取消
                  </Button>
                </div>
                <p className="prop-conflict-box__note">允许冲突后两个批注均生效 → <span className="mono">has_conflict: true</span>，两者均不传播；撤销其中一个后自动恢复。建议优先“撤销已有并采用新名称”。</p>
              </div>
            ) : null}

            <form
              className="prop-form"
              onSubmit={(e) => { e.preventDefault(); void submit(); }}
              noValidate
            >
              <div className="prop-form__fields">
                <div className="prop-form__row">
                  <div className="field">
                    <div className="field__label-row">
                      <label className="field__label" htmlFor="np-display-name">显示名（候选）<span className="field__req" aria-hidden="true"> *</span></label>
                      <span className="field__count">{form.displayName.length}/40</span>
                    </div>
                    <input
                      id="np-display-name"
                      className={cx('text-input mono', !form.displayName.trim() && formError?.includes('显示名') && 'has-error')}
                      value={form.displayName}
                      onChange={(e) => setField('displayName', e.target.value)}
                      placeholder="health"
                      maxLength={40}
                      autoComplete="off"
                      spellCheck={false}
                      aria-invalid={formError?.includes('显示名') || undefined}
                    />
                    <p className="field__hint">英文短名（建议 snake_case）。不覆盖原名；只作用于 <span className="mono">{field?.owner_type}.{field?.name}</span>。</p>
                  </div>
                  <div className="field">
                    <label className="field__label" htmlFor="np-display-zh">中文名</label>
                    <input
                      id="np-display-zh"
                      className="text-input"
                      value={form.displayNameZh}
                      onChange={(e) => setField('displayNameZh', e.target.value)}
                      placeholder="生命值"
                      maxLength={40}
                      autoComplete="off"
                    />
                    <p className="field__hint">面向读者的中文候选显示名，可留空。</p>
                  </div>
                </div>
                <div className="prop-form__row">
                  <div className="field">
                    <label className="field__label" htmlFor="np-aliases">别名</label>
                    <input
                      id="np-aliases"
                      className="text-input"
                      value={form.aliases}
                      onChange={(e) => setField('aliases', e.target.value)}
                      placeholder="生命值、血量"
                      autoComplete="off"
                    />
                    <p className="field__hint">用顿号 / 逗号分隔；仅用于搜索召回，不当作事实。</p>
                  </div>
                  <div className="field">
                    <label className="field__label" htmlFor="np-scope">作用范围</label>
                    <input
                      id="np-scope"
                      className="text-input"
                      value={form.scopeLabel}
                      onChange={(e) => setField('scopeLabel', e.target.value)}
                      placeholder="仅 PlayerState 字段（布局 V2）"
                      autoComplete="off"
                    />
                    <p className="field__hint">必须是字段作用域；不会传播到同名异主 / 结构族 / 通用参数。</p>
                  </div>
                </div>
                <div className="field">
                  <div className="field__label-row">
                    <label className="field__label" htmlFor="np-note">备注 / 命名理由</label>
                    <span className="field__count">{form.note.length}/240</span>
                  </div>
                  <textarea
                    id="np-note"
                    className="text-input"
                    rows={3}
                    value={form.note}
                    onChange={(e) => setField('note', e.target.value)}
                    placeholder="依据 read_health_bar 中的 health_bar 界面线索；不是原始字段名。"
                    maxLength={240}
                  />
                </div>

                <div className="field prop-form__evidence">
                  <div className="field__label-row">
                    <span className="field__label">选择依据证据<span className="field__req" aria-hidden="true"> *</span></span>
                    <span className="field__count">{form.evidenceRefs.length} / {evidenceOptions.length}</span>
                  </div>
                  {evidenceOptions.length ? (
                    <ul className="evidence-picker">
                      {evidenceOptions.map((opt) => {
                        const checked = form.evidenceRefs.includes(opt.ref);
                        return (
                          <li key={opt.ref}>
                            <button
                              type="button"
                              className={cx('evidence-option', checked && 'is-checked')}
                              onClick={() => toggleEvidence(opt.ref)}
                              aria-pressed={checked}
                            >
                              <span className="evidence-option__box" aria-hidden="true">{checked ? <Check size={11} /> : null}</span>
                              <span className="evidence-option__body">
                                <span className="evidence-option__label">
                                  <span className={`evidence-kind evidence-kind--${opt.kind}`}>{opt.kind === 'claim' ? '结论' : opt.kind === 'operation' ? '操作' : opt.kind === 'model' ? '模型' : opt.kind === 'rule' ? '规则' : '依据'}</span>
                                  {opt.label}
                                </span>
                                <span className="evidence-option__ref mono">{opt.ref}</span>
                              </span>
                            </button>
                          </li>
                        );
                      })}
                    </ul>
                  ) : (
                    <p className="field__hint">当前字段没有可选的 claim / 操作依据；可以先在 Explorer 或 Enrichment 生成证据，再回来命名。</p>
                  )}
                  <p className="field__hint">证据引用会随批注一起保存并校验；不存在 / 越权的引用会被 API 以 422 拒绝。</p>
                </div>

                {formError ? (
                  <div className="prop-form__error" role="alert"><XCircle size={14} aria-hidden="true" /><span>{formError}</span></div>
                ) : null}

                <div className="prop-form__foot">
                  <Button type="submit" variant="primary" loading={submitting} disabled={conflict != null} icon={<Check size={14} />}>
                    {activeAnn ? '提交修正批注' : '保存为命名候选'}
                  </Button>
                  <Button type="button" variant="ghost" onClick={resetForm} disabled={submitting}>重置</Button>
                  <span className="prop-form__hint">
                    <Info size={12} aria-hidden="true" /> 提交后刷新 effective_labels、操作标签与搜索别名；原名与数学结论不受影响。
                  </span>
                </div>
              </div>

              <aside className="prop-form__preview" aria-label="提交前影响预览">
                <p className="kicker">BEFORE YOU COMMIT / 提交前核对</p>
                <div className="form-preview">
                  <div className="form-preview__row">
                    <span>目标</span>
                    <code className="mono">{field?.owner_type}.{field?.name}</code>
                  </div>
                  <div className="form-preview__row">
                    <span>显示为</span>
                    <span className="form-preview__cand">{form.displayName.trim() ? `候选 ${form.displayName.trim()}` : '（待填写）'}{form.displayNameZh.trim() ? ` · ${form.displayNameZh.trim()}` : ''}</span>
                  </div>
                  <div className="form-preview__row">
                    <span>会改变</span>
                    <span>{scope ? `${Math.min(scope.reads.length, 1) + Math.min(scope.writes.length, 1)} 个读写操作` : '—'}{scope?.roles.length ? ` + ${scope.roles.length} 个参数角色` : ''} + 1 个字段标签</span>
                  </div>
                  <div className="form-preview__row">
                    <span>不会改变</span>
                    <span>原名 {field?.name}、实体编号、任何 claim / 数值结论、其他字段与结构族</span>
                  </div>
                  <div className="form-preview__row">
                    <span>冲突策略</span>
                    <span>默认冻结并返回 409；可查看已有 → 撤销 / 修正 / 显式允许冲突</span>
                  </div>
                </div>
                <div className="form-preview__rule" aria-hidden="true" />
                <p className="form-preview__quote">候选名称用于提问与阅读；被证实的只有数学与关系。</p>
              </aside>
            </form>
          </section>

          {lastRevoke ? (
            <section className={`panel residue-panel${residue && residue.total > 0 ? ' residue-panel--bad' : ''}`} aria-labelledby="residue-title">
              <SectionHead
                index="03"
                kicker="POST-REVOKE CHECK / 撤销后残留检查"
                title={<span id="residue-title">撤销 {lastRevoke.ann.display_name ? `“${lastRevoke.ann.display_name}”` : lastRevoke.ann.id} 后，是否还有残留？</span>}
                action={<Button size="sm" variant="ghost" icon={<X size={13} />} onClick={() => setLastRevoke(null)}>关闭</Button>}
              />
              <div className="residue-summary">
                <div className={`residue-badge${residue && residue.total > 0 ? ' is-bad' : ' is-ok'}`}>
                  {residue && residue.total > 0 ? <AlertTriangle size={16} aria-hidden="true" /> : <CheckCircle2 size={16} aria-hidden="true" />}
                  <span>{residue && residue.total > 0 ? `发现 ${residue.total} 处残留` : '未发现残留'}</span>
                </div>
                <p>
                  批注 <span className="mono">{lastRevoke.ann.id}</span> 于 {formatDateTime(lastRevoke.at)} 撤销 ·
                  影响 {lastRevoke.affectedEntities.length} 个实体、{lastRevoke.affectedOperations.length} 个操作点。
                  <span className="residue-summary__note">检查基于刷新后的 <code className="inline-code">effective_labels</code> 与操作标签计算。</span>
                </p>
              </div>
              <div className="residue-checks">
                <div className={`residue-check${residue && residue.entityHits.length ? ' is-bad' : ''}`}>
                  <span className="residue-check__k">实体标签引用已撤销批注</span>
                  <span className="residue-check__v mono">{residue?.entityHits.length ?? 0}</span>
                  <span className="residue-check__note">{residue?.entityHits.length ? residue.entityHits.map(([id]) => id).join(', ') : '0 个实体仍携带该 annotation_id'}</span>
                </div>
                <div className={`residue-check${residue && residue.opHits.length ? ' is-bad' : ''}`}>
                  <span className="residue-check__k">操作 field_label 引用</span>
                  <span className="residue-check__v mono">{residue?.opHits.length ?? 0}</span>
                  <span className="residue-check__note">{residue?.opHits.length ? residue.opHits.join(', ') : '无操作仍以该名称作为 field_label'}</span>
                </div>
                <div className={`residue-check${residue && residue.roleHits.length ? ' is-bad' : ''}`}>
                  <span className="residue-check__k">参数角色 role_labels 引用</span>
                  <span className="residue-check__v mono">{residue?.roleHits.length ?? 0}</span>
                  <span className="residue-check__note">{residue?.roleHits.length ? residue.roleHits.join(', ') : '无参数角色仍携带该批注 id'}</span>
                </div>
                <div className={`residue-check${residue && residue.staleNameTargets.length ? ' is-bad' : ''}`}>
                  <span className="residue-check__k">搜索别名仍返回旧名称</span>
                  <span className="residue-check__v mono">{residue?.staleNameTargets.length ?? 0}</span>
                  <span className="residue-check__note">别名为 effective_labels 的派生物；旧批注不再参与 → 旧别名不再召回</span>
                </div>
              </div>
              <div className="residue-preserved">
                <div><Check size={13} aria-hidden="true" /> 原始名称 <span className="mono">{field?.owner_type}.{field?.name}</span> 仍保留</div>
                <div><Check size={13} aria-hidden="true" /> 源码原文、实体编号、独立数学结论不受影响</div>
                <div><Check size={13} aria-hidden="true" /> 同字段其他有效批注（若有）恢复正常传播</div>
                <div><Check size={13} aria-hidden="true" /> 历史版本仍可查看已撤销批注记录</div>
              </div>
              <p className="residue-foot">
                若发现残留：请在 Explorer 检查操作标签，或重试刷新；不要用“全部替换”清理源码。<button type="button" className="inline-link" onClick={() => navigate('/explorer?focus=' + encodeURIComponent(selectedFieldId))}>到 Explorer 核对 <ArrowRight size={12} aria-hidden="true" /></button>
              </p>
            </section>
          ) : null}
        </main>

        {/* ------------------------------ Annotation history ------------------------------ */}
        <aside className="prop-history" aria-label="批注历史">
          <div className="panel prop-history__panel">
            <div className="prop-history__head">
              <div>
                <p className="kicker">ANNOTATION LEDGER / 批注历史</p>
                <h2 className="prop-history__title">版本与更正记录</h2>
              </div>
              <span className="mono prop-history__count">{allAnnotations.length}</span>
            </div>
            <p className="prop-history__hint">含已撤销与冲突批注。点击记录可载入修正表单；名称改动不会删除旧版本路径。</p>
            {timeline.length ? (
              <ol className="ann-timeline">
                {timeline.map((ann) => {
                  const active = isActiveAt(ann, seq);
                  const targetEff = ann.target_id ? snapshot.effective_labels?.entities?.[ann.target_id] : undefined;
                  const isTarget = ann.id === activeAnn?.id;
                  const isConflict = Boolean(ann.target_id && targetEff?.has_conflict && (targetEff.annotation_ids ?? []).includes(ann.id));
                  const isRevoked = ann.status === 'revoked' || (ann.revoked_at_seq != null && ann.revoked_at_seq <= seq);
                  const pendingFuture = (ann.valid_from_seq ?? 1) > seq;
                  const stateLabel = isRevoked ? '已撤销' : isConflict ? '冲突 · 暂不传播' : pendingFuture ? `S${ann.valid_from_seq} 起生效` : ann.confirmed ? '已确认显示偏好' : '生效 · 候选';
                  const tone = isRevoked ? 'unknown' : isConflict ? 'conflict' : pendingFuture ? 'candidate' : ann.confirmed ? 'proved' : 'candidate';
                  const targetName = ann.target_id?.split('.').pop() ?? ann.target_id?.split(':').pop() ?? '—';
                  const busy = actionBusyId === ann.id;
                  return (
                    <li key={ann.id} className={cx('ann-item', !active && 'is-inactive', isTarget && 'is-target', isConflict && 'is-conflict')}>
                      <div className="ann-item__rail" aria-hidden="true"><span className={`ann-item__dot ann-item__dot--${tone}`} /></div>
                      <div className="ann-item__body">
                        <div className="ann-item__top">
                          <span className="ann-item__name">
                            {ann.kind === 'note' ? '说明批注' : ann.display_name ?? '（无显示名）'}
                            {ann.display_name_zh ? <span className="ann-item__zh"> · {ann.display_name_zh}</span> : null}
                          </span>
                          <StrengthBadge strength={tone} label={stateLabel} size="sm" />
                        </div>
                        <p className="ann-item__target">
                          {ann.kind === 'note' ? '目标' : '命名目标'} <button type="button" className="inline-link mono" onClick={() => { if (ann.target_id && fields.some((f) => f.id === ann.target_id)) selectField(ann.target_id); }}>{ann.target_id ? (ann.target_id.includes('.') ? ann.target_id.split(':').pop() : ann.target_id) : '—'}</button>
                          {ann.target_id !== selectedFieldId && fields.some((f) => f.id === ann.target_id) ? <span className="ann-item__other">其他字段</span> : null}
                        </p>
                        {ann.note ? <p className="ann-item__note">{ann.note}</p> : null}
                        {ann.aliases?.length && ann.kind !== 'note' ? (
                          <div className="ann-item__aliases">{ann.aliases.map((a) => <span key={a} className="term-chip term-chip--sm">{a}</span>)}</div>
                        ) : null}
                        <p className="ann-item__meta mono">
                          {ann.id} · {ann.source ?? 'user'} · {formatDateTime(ann.created_at)}
                          {ann.valid_from_seq != null ? ` · 自 S${ann.valid_from_seq}` : ''}
                          {ann.revoked_at_seq != null ? ` · 撤销于 S${ann.revoked_at_seq}` : ''}
                        </p>
                        {active ? (
                          <div className="ann-item__actions">
                            {!ann.confirmed && ann.kind !== 'note' ? (
                              <button type="button" className="ann-action" disabled={busy} onClick={() => void doConfirm(ann)}>
                                <Check size={12} aria-hidden="true" /> {busy ? '处理中…' : '确认显示偏好'}
                              </button>
                            ) : null}
                            <button type="button" className="ann-action" onClick={() => startCorrect(ann)}>
                              <PencilLine size={12} aria-hidden="true" /> 修正
                            </button>
                            <button type="button" className="ann-action ann-action--danger" onClick={() => setRevokeTarget(ann)}>
                              <Undo2 size={12} aria-hidden="true" /> 撤销
                            </button>
                          </div>
                        ) : (
                          <div className="ann-item__actions">
                            <button type="button" className="ann-action" onClick={() => startCorrect(ann)}>
                              <PencilLine size={12} aria-hidden="true" /> 以此为基础修正
                            </button>
                            <span className="ann-item__inactive-note">{isRevoked ? '已撤销 · 原名与独立结论保留' : pendingFuture ? '当前快照尚未生效' : '未生效'}</span>
                          </div>
                        )}
                      </div>
                    </li>
                  );
                })}
              </ol>
            ) : (
              <EmptyState compact icon={<Tags size={20} />} title="尚无批注" description="提交第一个命名候选后，批注历史会出现在这里。" />
            )}
            <div className="prop-history__foot">
              <p><Info size={12} aria-hidden="true" /> 候选名与人工确认都不进入事实层。数学结论、实体身份与原文位置独立存在。</p>
              <Button size="sm" variant="secondary" icon={<Sparkles size={13} />} onClick={() => navigate('/enrichment?plan=1')}>
                前往模型补义
              </Button>
            </div>
          </div>
        </aside>
      </div>

      <ConfirmDialog
        open={Boolean(revokeTarget)}
        onClose={() => { if (!revoking) setRevokeTarget(null); }}
        onConfirm={() => void doRevoke()}
        loading={revoking}
        tone="danger"
        title={`撤销批注 ${revokeTarget?.display_name ? `“${revokeTarget.display_name}”` : revokeTarget?.id ?? ''}？`}
        description={
          <>
            <p>撤销立即生效：该批注从 <code className="inline-code">effective_labels</code>、操作标签与搜索别名中移除；历史版本与旧批注记录仍保留。</p>
            <ul className="confirm-list">
              <li>目标字段 <span className="mono">{revokeTarget?.target_id}</span> 回到原名或由同字段其他生效批注接管。</li>
              <li>原始名称、源码原文、数学结论与独立批注不受影响。</li>
              <li>可在批注历史中查看此记录，并以它为基础重新创建候选。</li>
            </ul>
          </>
        }
        confirmLabel="确认撤销"
      />
    </div>
  );
}
