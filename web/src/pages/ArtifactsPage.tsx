import { useCallback, useEffect, useMemo, useState } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import {
  ArrowRight,
  ArrowUpRight,
  Check,
  CheckCircle2,
  Clock,
  Copy,
  Eye,
  GitCompareArrows,
  History,
  Info,
  Layers,
  Map as MapIcon,
  Plus,
  RefreshCw,
  RotateCcw,
  ShieldAlert,
  Trash2,
  TriangleAlert,
  X,
} from 'lucide-react';
import { addObservation, deleteObservation, rebuildSnapshot, type ObservationInput } from '../api';
import { useApp } from '../state/AppContext';
import { useToast } from '../state/ToastContext';
import { useCopyToClipboard, useDocumentTitle } from '../lib/hooks';
import {
  formatDateTime,
  formatDuration,
  formatShortDate,
  hexAddress,
  shortHash,
} from '../lib/format';
import type { Build, Observation, Snapshot, SnapshotSummary } from '../types';
import {
  Button,
  Callout,
  ConfirmDialog,
  EmptyState,
  ErrorState,
  Modal,
  PageHeader,
  SectionHead,
  SelectField,
  Skeleton,
  StrengthBadge,
  Tag,
  TextField,
  ToneTag,
  cx,
} from '../components/ui';

const BUILD_ORDER = ['arm64-o0', 'arm64-o2', 'x86_64-o0', 'x86_64-o2'];

function sortBuilds(builds: Build[]): Build[] {
  return builds.slice().sort((a, b) => {
    const ia = BUILD_ORDER.indexOf(a.id);
    const ib = BUILD_ORDER.indexOf(b.id);
    return (ia === -1 ? 99 : ia) - (ib === -1 ? 99 : ib) || a.id.localeCompare(b.id);
  });
}

function buildLabel(builds: Build[], id?: string | null): string {
  return builds.find((b) => b.id === id)?.label ?? id ?? '—';
}

function archLabel(arch?: string | null): string {
  if (!arch) return '—';
  if (arch === 'arm64') return 'ARM64';
  if (arch === 'x86_64' || arch === 'x86-64') return 'x86-64';
  return arch;
}

interface EntryCompareRow {
  build: Build;
  entryHex: string;
  entryAddr: number | null;
  value: string;
  applyCalls: number;
  applyDetail: string;
  transfers: { name: string; condition: string[]; certainty?: string; address?: string | null }[];
  valueClaim?: { value?: string; strength?: string; text?: string };
  notes: string[];
  hasApply: boolean;
  lang: string;
}

function compareFunction(snapshot: Snapshot, builds: Build[], fnName: string): EntryCompareRow[] {
  const entities = snapshot.entities ?? [];
  const ops = snapshot.operations ?? [];
  const claims = snapshot.claims ?? [];
  const rows: EntryCompareRow[] = [];
  for (const build of builds) {
    const ent = entities.find((e) => e.kind === 'function' && e.build_id === build.id && e.name === fnName);
    if (!ent) continue;
    const buildOps = ops.filter((o) => o.entity_id === ent.id);
    const fnNames = new Set(entities.filter((e) => e.kind === 'function' && e.build_id === build.id).map((e) => e.name));
    const callOps = buildOps.filter((o) => o.kind === 'call');
    const applyOps = callOps.filter((o) => o.callee_name === 'apply' || (o.targets ?? []).some((t) => t.name === 'apply'));
    const transferOps = buildOps.filter((o) => ['select', 'transfer', 'branch', 'jump'].includes(String(o.kind)));
    const transfers: EntryCompareRow['transfers'] = [];
    for (const op of transferOps) {
      for (const t of op.targets ?? []) {
        if (!t.name) continue;
        // 只保留指向函数入口的转移；LBB 等基本块标签是内部分支，不是候选目标
        if (fnNames.size && !fnNames.has(t.name)) continue;
        transfers.push({ name: t.name, condition: t.condition ?? op.condition ?? [], certainty: t.certainty, address: op.span?.address_hex ?? op.address_hex ?? null });
      }
    }
    const valueClaim = claims.find((c) => c.subject === ent.id && (c.predicate === 'value_relation' || c.predicate === 'normal_return'));
    const presenceClaim = claims.find((c) => c.subject === ent.id && c.predicate === 'call_presence');
    const notes: string[] = [];
    if (presenceClaim?.summary) notes.push(presenceClaim.summary);
    const applyAddr = applyOps.map((o) => o.span?.address_hex ?? o.address_hex ?? '').filter(Boolean).join(', ');
    rows.push({
      build,
      entryHex: hexAddress(ent.entry_address, ent.entry_hex) ?? '—',
      entryAddr: ent.entry_address ?? null,
      value: ent.normal_return ?? ent.result ?? '—',
      applyCalls: applyOps.length,
      applyDetail: applyOps.length ? `${applyOps.length} 次${applyAddr ? ` · ${applyAddr}` : ''}` : '0 次 · 未经过 apply',
      transfers,
      valueClaim: valueClaim ? { value: valueClaim.value, strength: valueClaim.strength, text: valueClaim.summary } : undefined,
      notes,
      hasApply: applyOps.length > 0,
      lang: 'u32',
    });
  }
  return rows;
}

function targetsForEntry(snapshot: Snapshot, buildId: string, entryName: string): { name: string; condition: string[]; certainty?: string }[] {
  const entities = snapshot.entities ?? [];
  const ops = snapshot.operations ?? [];
  const ent = entities.find((e) => e.kind === 'function' && e.build_id === buildId && e.name === entryName);
  if (!ent) return [];
  type Acc = { name: string; condition: Set<string>; certainty?: string };
  const callMap = new Map<string, Acc>();
  const transferMap = new Map<string, Acc>();
  const flowMap = new Map<string, Acc>();
  const addTarget = (map: Map<string, Acc>, name: string, condition: string[] | undefined, certainty?: string) => {
    const cur = map.get(name) ?? { name, condition: new Set<string>(), certainty };
    for (const c of condition ?? []) cur.condition.add(c);
    if (!cur.certainty && certainty) cur.certainty = certainty;
    map.set(name, cur);
  };
  for (const op of ops) {
    if (op.entity_id !== ent.id) continue;
    const isCall = op.kind === 'call';
    const isTransfer = op.kind === 'transfer';
    for (const t of op.targets ?? []) {
      if (!t.name) continue;
      // 同一目标可能来自多个入口 / 条件；无 entries 字段时按当前入口处理
      const entries = (t as { entries?: string[] }).entries;
      if (Array.isArray(entries) && entries.length && !entries.includes(entryName)) continue;
      addTarget(isCall ? callMap : isTransfer ? transferMap : flowMap, t.name, t.condition?.length ? t.condition : op.condition, t.certainty);
    }
    if (isCall && op.callee_name && !(op.targets ?? []).length) addTarget(callMap, op.callee_name, op.condition, 'unknown');
  }
  // 有 apply 中间调用时（O0）静态可能目标就是被调函数；否则取条件尾转移的目标（选择点 csel 的 proved 目标合并进转移条件）
  const map = callMap.size ? callMap : transferMap.size ? transferMap : flowMap;
  return Array.from(map.values()).map((v) => ({ name: v.name, condition: Array.from(v.condition), certainty: v.certainty }));
}

/* ------------------------------ Observation card ------------------------------ */

function ObservationCard({
  obs,
  snapshot,
  builds,
  onDelete,
  deleting,
}: {
  obs: Observation;
  snapshot: Snapshot;
  builds: Build[];
  onDelete: () => void;
  deleting: boolean;
}) {
  const possible = useMemo(() => targetsForEntry(snapshot, obs.build_id ?? '', obs.entry ?? ''), [snapshot, obs.build_id, obs.entry]);
  const possibleNames = possible.map((p) => p.name);
  const observed = obs.target_name ?? null;
  const observedIsPossible = observed ? possibleNames.includes(observed) : null;
  const entries = builds.find((b) => b.id === obs.build_id)?.functions ?? [];
  const entryEntity = (snapshot.entities ?? []).find((e) => e.kind === 'function' && e.build_id === obs.build_id && e.name === obs.entry);
  return (
    <article className={`obs-card${observedIsPossible === false ? ' obs-card--outside' : ''}`}>
      <div className="obs-card__top">
        <div className="obs-card__id">
          <span className="mono">{obs.run_id ?? obs.id}</span>
          <ToneTag tone="observed" dot>已观察</ToneTag>
          {obs.is_demo ? <Tag>演示记录</Tag> : null}
          {observedIsPossible === false ? <ToneTag tone="conflict">不在静态可能集内</ToneTag> : null}
        </div>
        <div className="obs-card__time mono"><Clock size={12} aria-hidden="true" /> {formatDateTime(obs.observed_at ?? obs.created_at)}</div>
      </div>
      <div className="obs-card__route">
        <span className="obs-card__build">{buildLabel(builds, obs.build_id)}</span>
        <span className="obs-card__arrow" aria-hidden="true">·</span>
        <span className="mono obs-card__entry">{obs.entry}</span>
        <ArrowRight size={14} aria-hidden="true" />
        <span className="obs-card__target">
          {observed ?? '未指定目标'}
          {observedIsPossible ? <CheckCircle2 size={13} aria-hidden="true" className="obs-card__ok" /> : null}
        </span>
        {entryEntity?.entry_hex ? <span className="mono obs-card__addr">{entryEntity.entry_hex}</span> : null}
      </div>
      {obs.note ? <p className="obs-card__note">{obs.note}</p> : null}
      {obs.events?.length ? (
        <ol className="obs-events">
          {obs.events.map((ev, i) => (
            <li key={i}>
              <span className="obs-events__idx mono">{String(i + 1).padStart(2, '0')}</span>
              <span className="obs-events__kind mono">{ev.kind ?? 'event'}</span>
              {ev.address_hex ? <span className="obs-events__addr mono">{ev.address_hex}</span> : null}
              {ev.target ? <span className="obs-events__target mono">→ {ev.target}</span> : null}
              {(ev.label ?? ev.note) ? <span className="obs-events__note">{ev.label ?? ev.note}</span> : null}
            </li>
          ))}
        </ol>
      ) : null}
      <div className="obs-card__t18">
        <div className="obs-card__t18-col">
          <span className="kicker">STATIC POSSIBLE SET / 静态可能目标</span>
          <div className="obs-target-set">
            {possible.length ? possible.map((p) => (
              <span key={p.name} className={cx('obs-target', observed === p.name && 'is-observed')}>
                <span className="mono">{p.name}</span>
                {p.condition.length ? <span className="obs-target__cond mono">{p.condition.join(' ∧ ')}</span> : null}
                {p.certainty ? <span className="obs-target__cert">{p.certainty === 'conditional' ? '条件成立' : p.certainty === 'proved' ? '已证' : p.certainty}</span> : null}
                {observed === p.name ? <span className="obs-target__obs">本次已观察</span> : null}
              </span>
            )) : <span className="obs-target-set__none">该入口未记录静态目标；不据此推断</span>}
          </div>
        </div>
        <div className="obs-card__t18-col obs-card__t18-col--note">
          <span className="kicker">T18 / 单次轨迹 × 静态目标</span>
          <p>
            {observedIsPossible
              ? <>本次观察到 <b className="mono">{observed}</b>；静态可能目标仍完整保留为 {possibleNames.map((n) => <span key={n} className="mono">{n}</span>).reduce<React.ReactNode[]>((acc, el, i) => (i ? [...acc, '、', el] : [el]), [])}。一条轨迹不抹去其他路径，也不把“可能”改写为“已证”。</>
              : observedIsPossible === false
                ? <>本次目标 <b className="mono">{observed ?? '—'}</b> 不在当前入口的静态可能集合内；记录保留为外部输入，不采纳为静态结论。</>
                : '未指定观察目标；仅保留记录，不产生已观察边。'}
          </p>
        </div>
      </div>
      <div className="obs-card__foot">
        <span className="mono obs-card__raw">id {obs.id} · snapshot {obs.snapshot_id ?? '—'}</span>
        <Button size="sm" variant="ghost" icon={<Trash2 size={12} />} loading={deleting} onClick={onDelete}>
          删除演示记录
        </Button>
      </div>
    </article>
  );
}

/* ------------------------------ Page ------------------------------ */

export default function ArtifactsPage() {
  useDocumentTitle('版本与构建');
  const { view, bootstrap, viewedSnapshotId, refresh, reportError, viewSnapshot, returnToCurrent, activate } = useApp();
  const { pushToast } = useToast();
  const navigate = useNavigate();
  const { hash } = useLocation();
  const [copied, copy] = useCopyToClipboard();
  const snapshot = view?.snapshot ?? null;
  const snapshots = useMemo(() => (view?.snapshots ?? []).slice().sort((a, b) => (a.seq ?? 0) - (b.seq ?? 0)), [view?.snapshots]);
  const builds = useMemo(() => sortBuilds(snapshot?.builds ?? []), [snapshot]);
  const observations = view?.observations ?? [];
  const currentId = bootstrap?.current_snapshot_id;
  const isHistory = Boolean(snapshot && currentId && snapshot.id !== currentId);

  const [rebuilding, setRebuilding] = useState<'incremental' | 'full' | null>(null);
  const [confirmFull, setConfirmFull] = useState(false);
  const [activateTarget, setActivateTarget] = useState<SnapshotSummary | null>(null);
  const [activatingId, setActivatingId] = useState<string | null>(null);
  const [viewingBusyId, setViewingBusyId] = useState<string | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<Observation | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [obsOpen, setObsOpen] = useState(false);
  const [obsSaving, setObsSaving] = useState(false);
  const [obsError, setObsError] = useState<string | null>(null);
  const [formBuild, setFormBuild] = useState(builds[0]?.id ?? '');
  const [formEntry, setFormEntry] = useState('');
  const [formTarget, setFormTarget] = useState('');
  const [formNote, setFormNote] = useState('');
  const [formInputs, setFormInputs] = useState('{"flag": 1, "x": 21}');

  useEffect(() => {
    if (hash) {
      const id = hash.slice(1);
      const timer = window.setTimeout(() => document.getElementById(id)?.scrollIntoView({ behavior: 'smooth', block: 'start' }), 120);
      return () => window.clearTimeout(timer);
    }
    return undefined;
  }, [hash, snapshot?.id]);

  // 观察表单：随构建 / 入口变化重置可选值
  useEffect(() => {
    if (!builds.length) return;
    if (!builds.some((b) => b.id === formBuild)) setFormBuild(builds[0].id);
  }, [builds, formBuild]);
  const formBuildObj = builds.find((b) => b.id === formBuild) ?? null;
  const formEntryOptions = useMemo(() => {
    const funcs = formBuildObj?.functions ?? [];
    const names = funcs.map((f) => f.name).filter((n) => {
      const ent = (snapshot?.entities ?? []).find((e) => e.kind === 'function' && e.build_id === formBuild && e.name === n);
      return ent?.is_entry_candidate ?? ['same_result', 'split_same', 'choice', 'external'].includes(n);
    });
    return Array.from(new Set(names.length ? names : funcs.map((f) => f.name)));
  }, [formBuildObj, formBuild, snapshot]);
  useEffect(() => {
    if (formEntryOptions.length && !formEntryOptions.includes(formEntry)) {
      setFormEntry(formEntryOptions.includes('same_result') ? 'same_result' : formEntryOptions[0]);
    }
  }, [formEntryOptions, formEntry]);
  const formTargets = useMemo(() => (snapshot && formBuild && formEntry ? targetsForEntry(snapshot, formBuild, formEntry) : []), [snapshot, formBuild, formEntry]);
  useEffect(() => {
    const names = formTargets.map((t) => t.name);
    if (!names.length) setFormTarget('');
    else if (!names.includes(formTarget)) setFormTarget(names[0]);
  }, [formTargets, formTarget]);

  /* ------------------------------ Handlers ------------------------------ */

  const runRebuild = async (mode: 'incremental' | 'full') => {
    setRebuilding(mode);
    setConfirmFull(false);
    try {
      const res = await rebuildSnapshot(mode);
      await refresh({ silent: false, snapshotId: null });
      pushToast({
        tone: 'success',
        title: `${mode === 'full' ? '全量重建' : '增量重建'}完成 · S${res.snapshot?.seq ?? '?'}`,
        description: `新快照 ${res.snapshot_id} 已发布为当前；旧快照继续保留，可切换或回滚。${res.snapshot?.rebuild ? ` 复用 ${res.snapshot.rebuild.reused_functions ?? 0}，分析 ${res.snapshot.rebuild.analyzed_functions ?? 0}。` : ''}`,
      });
    } catch (err) {
      reportError('重建失败：当前已发布快照保持不变', err);
    } finally {
      setRebuilding(null);
    }
  };

  const doView = async (s: SnapshotSummary) => {
    if (s.id === currentId) {
      if (isHistory) {
        setViewingBusyId(s.id);
        try { await returnToCurrent(); } catch (err) { reportError('返回当前视图失败', err); } finally { setViewingBusyId(null); }
      }
      return;
    }
    setViewingBusyId(s.id);
    try { await viewSnapshot(s.id); } catch (err) { reportError('切换查看快照失败', err); } finally { setViewingBusyId(null); }
  };

  const doActivate = async () => {
    if (!activateTarget) return;
    const id = activateTarget.id;
    setActivatingId(id);
    try {
      await activate(id);
      setActivateTarget(null);
    } catch (err) {
      reportError('切换当前快照失败', err);
    } finally {
      setActivatingId(null);
    }
  };

  const doDeleteObservation = async () => {
    if (!deleteTarget) return;
    setDeleting(true);
    try {
      await deleteObservation(deleteTarget.id);
      await refresh({ silent: true });
      pushToast({ tone: 'info', title: `已删除演示记录 ${deleteTarget.run_id ?? deleteTarget.id}`, description: '仅删除运行记录；静态结论、关系与构建保持不变。' });
      setDeleteTarget(null);
    } catch (err) {
      reportError('删除观察记录失败', err);
    } finally {
      setDeleting(false);
    }
  };

  const openObsModal = () => {
    setObsError(null);
    setFormNote('');
    setFormInputs('{"flag": 1, "x": 21}');
    if (!formBuild && builds[0]) setFormBuild(builds[0].id);
    setObsOpen(true);
  };

  const submitObservation = async () => {
    setObsError(null);
    if (!formBuild || !formEntry) {
      setObsError('请选择构建与入口。');
      return;
    }
    let parsedInputs: Record<string, unknown> = {};
    if (formInputs.trim()) {
      try {
        const parsed = JSON.parse(formInputs);
        if (parsed == null || typeof parsed !== 'object' || Array.isArray(parsed)) throw new Error('not object');
        parsedInputs = parsed as Record<string, unknown>;
      } catch {
        setObsError('inputs 必须是 JSON 对象，例如 {"flag": 1, "x": 21}。');
        return;
      }
    }
    setObsSaving(true);
    try {
      const payload: ObservationInput = { build_id: formBuild, entry: formEntry, target_name: formTarget || undefined, note: formNote.trim() || undefined, inputs: parsedInputs };
      await addObservation(payload);
      await refresh({ silent: true });
      setObsOpen(false);
      pushToast({ tone: 'success', title: '已记录演示观察', description: '仅叠加“已观察”标记；静态可能目标集合保持不变。' });
    } catch (err) {
      setObsError(err instanceof Error ? err.message : '记录观察失败');
    } finally {
      setObsSaving(false);
    }
  };

  /* ------------------------------ Derived ------------------------------ */

  const compareSame = useMemo(() => (snapshot ? compareFunction(snapshot, builds, 'same_result') : []), [snapshot, builds]);
  const compareSplit = useMemo(() => (snapshot ? compareFunction(snapshot, builds, 'split_same') : []), [snapshot, builds]);
  const mapRelations = useMemo(() => (snapshot?.relations ?? []).filter((r) => String(r.type).toUpperCase() === 'MAPS_TO'), [snapshot]);
  const mapsByBuild = useMemo(() => {
    const map = new Map<string, { count: number; names: string[]; basis?: string; sample?: string }>();
    for (const r of mapRelations) {
      const b = String(r.scope?.build_id ?? '—');
      const name = r.source.split(':').pop() ?? r.source;
      const cur = map.get(b) ?? { count: 0, names: [], basis: undefined };
      cur.count += 1;
      cur.names.push(name);
      const q = (r.qualifiers ?? {}) as { basis?: string; object_hash_short?: string };
      cur.basis = q.basis ?? cur.basis;
      if (q.object_hash_short) cur.sample = q.object_hash_short;
      map.set(b, cur);
    }
    return map;
  }, [mapRelations]);
  const obsTargetPreview = formTargets.map((t) => `${t.name}${t.condition.length ? ` [${t.condition.join(' ∧ ')}]` : ''}`);

  if (!snapshot) {
    return (
      <div className="page-inner">
        <PageHeader index="06" kicker="ARTIFACTS / 版本与构建" title="同一份源码，四种编译视角。" lede="当前没有可用的快照。" />
        <EmptyState icon={<Layers size={26} />} title="还没有发布过快照" description="运行一次全量构建以创建 S1；构建不会执行被分析程序，也不会默认请求模型。" action={<Button variant="primary" icon={<RefreshCw size={14} />} loading={rebuilding === 'full'} onClick={() => void runRebuild('full')}>运行全量重建</Button>} />
        <ConfirmDialog open={confirmFull} onClose={() => setConfirmFull(false)} onConfirm={() => void runRebuild('full')} loading={rebuilding === 'full'} title="运行全量重建？" description="全量重建会清空缓存并重新分析全部输入，发布为新的已发布快照；失败不会替换既有当前快照。" confirmLabel="开始全量重建" />
      </div>
    );
  }

  const currentSummary = snapshots.find((s) => s.id === currentId);
  const viewingSeq = snapshot.seq ?? '?';
  const currentSeq = currentSummary?.seq ?? '?';

  return (
    <div className="page-inner artifacts-page">
      <PageHeader
        index="06"
        kicker="ARTIFACTS / 版本与构建"
        title={<>同一份源码，<em>四种编译视角。</em></>}
        lede="快照是结论的版本边界，构建是路径的真实差异。O0 经 apply 间接调用，O2 把中间层内联或消除：值关系可以相同，但调用层数、条件选择与真实地址必须分别保留。"
        actions={
          <div className="artifacts-head-actions">
            <Button variant="secondary" icon={<RefreshCw size={14} />} loading={rebuilding === 'incremental'} disabled={rebuilding === 'full' || isHistory} onClick={() => void runRebuild('incremental')} title={isHistory ? '正在查看历史快照；请先返回当前视图' : '复用未变函数的增量重建'}>
              增量重建
            </Button>
            <Button variant="primary" icon={<RotateCcw size={14} />} loading={rebuilding === 'full'} disabled={rebuilding === 'incremental' || isHistory} onClick={() => setConfirmFull(true)} title={isHistory ? '正在查看历史快照；请先返回当前视图' : '清空缓存并重新分析全部输入'}>
              全量重建
            </Button>
          </div>
        }
      />

      {isHistory ? (
        <p className="artifacts-history-note" role="status"><History size={14} aria-hidden="true" /> 正在只读查看历史快照 <span className="mono">S{viewingSeq}</span>（当前为 S{currentSeq}）。重建与“设为当前”会从当前快照出发；可先返回当前视图。</p>
      ) : null}

      {/* ------------------------------ 01 Timeline ------------------------------ */}
      <section className="art-section" aria-labelledby="timeline-title">
        <SectionHead
          index="01"
          kicker="SNAPSHOT HISTORY / 快照时间线"
          title={<span id="timeline-title">每一次发布，都保留可回滚的路径。</span>}
          description="快照是原子发布：旧版本不删除，批注按 valid_from_seq / revoked_at_seq 生效。切换当前 / 查看历史都不会改写过去版本中的结论与位置。"
          action={<span className="art-section__meta mono">{snapshots.length} 个快照 · 当前 S{currentSeq}</span>}
        />
        {snapshots.length ? (
          <div className="snap-timeline" role="list" aria-label="快照历史时间线">
            {snapshots.map((s, i) => {
              const current = s.id === currentId;
              const viewing = s.id === snapshot.id;
              const failed = s.status === 'failed';
              return (
                <article key={s.id} role="listitem" className={cx('snap-card', current && 'is-current', viewing && 'is-viewing', failed && 'is-failed')} aria-current={viewing ? 'true' : undefined}>
                  <div className="snap-card__rail" aria-hidden="true">
                    <span className="snap-card__dot" />
                    {i < snapshots.length - 1 ? <span className="snap-card__line" /> : null}
                  </div>
                  <div className="snap-card__body">
                    <div className="snap-card__top">
                      <div className="snap-card__seq">
                        <span className="mono snap-card__seq-num">S{s.seq ?? i + 1}</span>
                        {current ? <span className="snap-badge snap-badge--current">当前快照</span> : null}
                        {viewing ? <span className="snap-badge snap-badge--viewing">正在查看</span> : null}
                        {failed ? <span className="snap-badge snap-badge--failed">发布失败</span> : null}
                      </div>
                      <span className="mono snap-card__time">{formatShortDate(s.created_at)}</span>
                    </div>
                    <h3 className="snap-card__label">{s.label ?? '未命名快照'}</h3>
                    <p className="snap-card__id mono" title={s.id}>{s.id}</p>
                    <div className="snap-card__stats">
                      <span><b className="mono">{s.stats?.functions ?? '—'}</b> 函数</span>
                      <span><b className="mono">{s.stats?.relations ?? '—'}</b> 关系</span>
                      <span><b className="mono">{s.stats?.claims ?? '—'}</b> 结论</span>
                      <span><b className="mono">{s.stats?.operations ?? '—'}</b> 操作</span>
                    </div>
                    {s.rebuild ? (
                      <div className="snap-card__rebuild">
                        <span className="snap-card__rebuild-mode">{s.rebuild.mode === 'full' ? '全量' : s.rebuild.mode === 'incremental' ? '增量' : s.rebuild.mode ?? '重建'}</span>
                        <span>复用 <b className="mono">{s.rebuild.reused_functions ?? 0}</b></span>
                        <span>重新分析 <b className="mono">{s.rebuild.analyzed_functions ?? 0}</b></span>
                        <span>缓存命中 <b className="mono">{s.rebuild.cache_hits ?? 0}</b></span>
                        <span>耗时 <b className="mono">{formatDuration(s.rebuild.duration_ms)}</b></span>
                      </div>
                    ) : null}
                    <p className="snap-card__parent mono">{s.parent_id ? `parent → ${s.parent_id}` : 'root · 无父快照'}</p>
                    <div className="snap-card__actions">
                      {current ? (
                        <>
                          <Button size="sm" variant="ghost" icon={<Eye size={13} />} onClick={() => void doView(s)} disabled={viewingBusyId === s.id || !isHistory}>
                            {viewing ? '当前正在查看' : '返回当前'}
                          </Button>
                          <span className="snap-card__current-note"><CheckCircle2 size={13} aria-hidden="true" /> 已发布且为当前</span>
                        </>
                      ) : (
                        <>
                          <Button size="sm" variant={viewing ? 'primary' : 'secondary'} icon={<Eye size={13} />} loading={viewingBusyId === s.id} disabled={failed} onClick={() => void doView(s)}>
                            {viewing ? '正在查看此版本' : '查看此版本'}
                          </Button>
                          <Button size="sm" variant="secondary" icon={<RotateCcw size={13} />} disabled={failed || activatingId != null} onClick={() => setActivateTarget(s)}>
                            设为当前 / 回滚
                          </Button>
                        </>
                      )}
                    </div>
                  </div>
                </article>
              );
            })}
          </div>
        ) : (
          <EmptyState compact icon={<History size={20} />} title="暂无快照历史" description="运行一次重建以发布第一个快照。" />
        )}
        <div className="snap-timeline__foot">
          <span><Info size={12} aria-hidden="true" /> 全量重建强制清空重算（但仍保留旧快照）；失败不替换当前已发布快照。</span>
          <span className="mono">POST /api/rebuild · POST /api/snapshots/&#123;id&#125;/activate</span>
        </div>
      </section>

      {/* ------------------------------ 02 Build matrix ------------------------------ */}
      <section className="art-section" aria-labelledby="builds-title">
        <SectionHead
          index="02"
          kicker="BUILD MATRIX / 构建矩阵"
          title={<span id="builds-title">四份 Apple Clang 构建：同值，不同路。</span>}
          description="对象摘要、编译器、flags、入口地址与函数表均来自构建清单与真实 listing。地址是各自 __TEXT,__text 节内的偏移，不能跨构建引用；同名函数不因名称相同而合并。"
          action={<span className="art-section__meta mono">{builds.length} builds · 2 arch × 2 opt</span>}
        />
        <div className="build-grid">
          {builds.map((b) => {
            const same = b.functions?.find((f) => f.name === 'same_result');
            const split = b.functions?.find((f) => f.name === 'split_same');
            const asmEntity = (snapshot.entities ?? []).find((e) => e.id === same?.entity_id);
            return (
              <article key={b.id} id={`build-${b.id}`} className={cx('build-card', b.optimization === 'O2' && 'build-card--o2', b.is_default && 'is-default')}>
                <div className="build-card__top">
                  <div className="build-card__title">
                    <span className="build-card__opt mono">{b.optimization ?? '—'}</span>
                    <div>
                      <h3>{archLabel(b.architecture)} <span className="build-card__optname">{b.optimization === 'O2' ? '优化构建' : b.optimization === 'O0' ? '未优化构建' : '构建'}</span></h3>
                      <p className="build-card__id mono">{b.id} · {b.label ?? ''}</p>
                    </div>
                  </div>
                  <div className="build-card__badges">
                    {b.is_default ? <Tag tone="cobalt">默认</Tag> : null}
                    <ToneTag tone={b.optimization === 'O2' ? 'conditional' : 'neutral'}>{b.optimization ?? '—'} · {b.functions?.length ?? 0} 函数</ToneTag>
                  </div>
                </div>
                <dl className="build-meta">
                  <div>
                    <dt>对象摘要 · 前 12 位</dt>
                    <dd className="mono">
                      <button type="button" className="hash-copy" onClick={() => copy(b.object_hash_short ?? shortHash(b.object_hash, 12), b.id)} title={b.object_hash ?? ''}>
                        {b.object_hash_short ?? shortHash(b.object_hash, 12)}
                        {copied === b.id ? <Check size={11} aria-hidden="true" /> : <Copy size={11} aria-hidden="true" />}
                      </button>
                    </dd>
                  </div>
                  <div>
                    <dt>编译器</dt>
                    <dd className="mono build-meta__compiler" title={b.compiler ?? ''}>{b.compiler ?? '—'}</dd>
                  </div>
                  <div>
                    <dt>Flags</dt>
                    <dd className="mono build-meta__flags">{b.flags ?? '—'}</dd>
                  </div>
                  <div>
                    <dt>Section / 源码摘要</dt>
                    <dd className="mono">{b.section ?? '__TEXT,__text'} · {shortHash(b.source_hash, 12)}</dd>
                  </div>
                </dl>
                <div className="build-entries">
                  <div className="build-entries__head">
                    <span className="kicker">ENTRY ADDRESSES / 入口地址（十六进制偏移）</span>
                    <span className="mono">{b.functions?.length ?? 0} 个符号</span>
                  </div>
                  <div className="build-entries__chips">
                    {(b.functions ?? []).filter((f) => ['same_result', 'split_same', 'choice', 'external', 'apply'].includes(f.name)).map((f) => (
                      <button
                        key={`${b.id}-${f.name}`}
                        type="button"
                        className="entry-chip"
                        onClick={() => navigate(`/explorer?focus=${encodeURIComponent(f.entity_id ?? `asm:${b.id}:${f.name}`)}&build=${encodeURIComponent(b.id)}`)}
                        title={`在 Explorer 中聚焦 ${b.id} · ${f.name}（${f.entry_hex ?? '—'}）`}
                      >
                        <span className="entry-chip__name mono">{f.name}</span>
                        <span className="entry-chip__hex mono">{f.entry_hex ?? hexAddress(f.entry_address)}</span>
                      </button>
                    ))}
                  </div>
                  <p className="build-entries__note">点击地址芯片 → Explorer（自动限定此构建）。{asmEntity ? `same_result 正常返回 ${asmEntity.normal_return ?? '—'}（${asmEntity.domain ?? 'u32'}）。` : ''}</p>
                </div>
                <div className="build-card__foot">
                  <span className="mono">{b.listing_file_id ?? '—'}</span>
                  <Button size="sm" variant="ghost" icon={<ArrowUpRight size={13} />} onClick={() => navigate(`/explorer?focus=${encodeURIComponent(same?.entity_id ?? `asm:${b.id}:same_result`)}&build=${encodeURIComponent(b.id)}`)}>
                    在 Explorer 中查看构建
                  </Button>
                </div>
              </article>
            );
          })}
        </div>
      </section>

      {/* ------------------------------ 03 Compare ------------------------------ */}
      <section className="art-section" aria-labelledby="compare-title">
        <SectionHead
          index="03"
          kicker="CROSS-BUILD DIFFERENCE / 跨构建差异"
          title={<span id="compare-title">结果相同，不等于路径相同。</span>}
          description="对 same_result 与 split_same 逐构建对照：正常返回值、apply 中间调用、条件选择 / 转移，以及值关系结论。O2 的值关系仍可命中；被优化掉的 apply 不能补回来。"
        />
        <div className="compare-grid">
          {[
            { name: 'same_result', rows: compareSame, intro: '先按 flag 选函数，再经 apply 调用，或由 O2 直接尾转移。两条条件路径的结果相同，但目标不同。' },
            { name: 'split_same', rows: compareSplit, intro: '两个分支分别调用 apply，或由 O2 内联为一次两倍计算；没有目标选择。' },
          ].map((block) => (
            <div key={block.name} className="compare-block">
              <div className="compare-block__head">
                <div>
                  <p className="kicker">FUNCTION / 对照函数</p>
                  <h3 className="compare-block__title mono">{block.name}</h3>
                  <p className="compare-block__intro">{block.intro}</p>
                </div>
                <div className="compare-block__legend">
                  <span><i className="dot dot--fail" aria-hidden="true" /> 有 apply 中间调用</span>
                  <span><i className="dot dot--cobalt" aria-hidden="true" /> 无 apply · O2 值关系</span>
                </div>
              </div>
              <div className="compare-table-wrap">
                <table className="compare-table">
                  <thead>
                    <tr>
                      <th>构建</th>
                      <th>入口地址</th>
                      <th>正常返回 · 域</th>
                      <th>apply 中间调用</th>
                      <th>条件选择 / 转移</th>
                      <th>值关系结论</th>
                    </tr>
                  </thead>
                  <tbody>
                    {block.rows.map((row) => (
                      <tr key={`${block.name}-${row.build.id}`} className={row.hasApply ? 'compare-row--apply' : 'compare-row--inline'}>
                        <td>
                          <span className="compare-build">{row.build.label ?? row.build.id}</span>
                          <span className="mono compare-build__id">{row.build.id}</span>
                        </td>
                        <td><span className="mono compare-addr">{row.entryHex}</span></td>
                        <td><code className="mono compare-value">{row.value}</code><span className="compare-domain mono">{row.lang}</span></td>
                        <td>
                          {row.hasApply ? (
                            <span className="compare-apply compare-apply--yes"><span className="compare-apply__mark" aria-hidden="true">●</span> 有 · {row.applyDetail}</span>
                          ) : (
                            <span className="compare-apply compare-apply--no"><span className="compare-apply__mark" aria-hidden="true">○</span> 无 · {row.applyDetail}</span>
                          )}
                          {row.notes.filter((n) => /apply/.test(n)).slice(0, 1).map((n, i) => <span key={i} className="compare-note">{n}</span>)}
                        </td>
                        <td>
                          {row.transfers.length ? (
                            <div className="compare-transfers">
                              {row.transfers.map((t, i) => (
                                <span key={i} className="compare-transfer">
                                  <span className="mono">{t.address ?? ''}</span>
                                  <span className="mono">{t.name}</span>
                                  {t.condition.length ? <span className="compare-transfer__cond mono">{t.condition.join(' ∧ ')}</span> : null}
                                </span>
                              ))}
                            </div>
                          ) : (
                            <span className="compare-none">无目标选择 · {row.build.optimization === 'O2' ? '直接计算两倍' : '经调用层'}</span>
                          )}
                        </td>
                        <td>
                          {row.valueClaim ? (
                            <div className="compare-claim">
                              <StrengthBadge strength={row.valueClaim.strength} size="sm" />
                              <code className="mono">{row.valueClaim.value ?? row.value}</code>
                            </div>
                          ) : (
                            <div className="compare-claim"><StrengthBadge strength="proved" size="sm" /><code className="mono">{row.value}</code></div>
                          )}
                        </td>
                      </tr>
                    ))}
                    {block.rows.length === 0 ? (
                      <tr><td colSpan={6}><span className="muted">当前快照没有该函数的汇编构建记录。</span></td></tr>
                    ) : null}
                  </tbody>
                </table>
              </div>
            </div>
          ))}
        </div>
        <div className="compare-notes">
          <div className="compare-note-card"><span className="compare-note-card__k">可共享</span><p>u32 域内正常返回值 (2 × x) mod 2³²；同域同前提下的数值关系。</p></div>
          <div className="compare-note-card"><span className="compare-note-card__k">必须保留</span><p>O0 经 apply 的中间调用与 O2 的 +0x58 / +0x60（x86-64 为 0x74 / 0x7B）条件选择与尾转移；地址属于各自构建。</p></div>
          <div className="compare-note-card compare-note-card--bad"><span className="compare-note-card__k">不能做</span><p>把源码中的 apply 补回 O2 路径，或把同名函数跨构建合并；也不能只凭路径相似就宣称“完全相同”。</p></div>
        </div>
        <p className="compare-foot"><Info size={12} aria-hidden="true" /> 搜索“ARM64 O2 里哪里会调用 apply？”应返回 0 条并解释原因；搜索“哪里算两倍”仍命中 O2 的 same_result / split_same。地址取自 fixtures/asm 的真实 listing；未执行目标程序。</p>
      </section>

      {/* ------------------------------ 04 Observations ------------------------------ */}
      <section className="art-section" aria-labelledby="obs-title">
        <SectionHead
          index="04"
          kicker="OBSERVATIONS / 演示观察记录"
          title={<span id="obs-title">单次轨迹，不抹去静态可能。</span>}
          description="观察记录只叠加“已观察”标记：某次运行选择了哪个目标，不改变静态可能目标集合，也不把“可能”升级为“已证”。T18：对应运行出现已观察边，其他静态路径继续保留。"
          action={
            <div className="obs-head-actions">
              <span className="mono art-section__meta">{observations.length} 条记录</span>
              <Button size="sm" variant="primary" icon={<Plus size={13} />} onClick={openObsModal}>记录演示观察</Button>
            </div>
          }
        />
        {observations.length ? (
          <div className="obs-list">
            {observations.map((obs) => (
              <ObservationCard
                key={obs.id}
                obs={obs}
                snapshot={snapshot}
                builds={builds}
                onDelete={() => setDeleteTarget(obs)}
                deleting={deleting && deleteTarget?.id === obs.id}
              />
            ))}
          </div>
        ) : (
          <EmptyState
            compact
            icon={<Eye size={22} />}
            title="尚无演示观察记录"
            description="你可以手动记录一次演示运行：例如 ARM64 O2 · same_result 在 flag 为真时走到 twice。记录只标记“该次已观察”，静态可能目标仍为 twice 与 sum。"
            action={<Button variant="primary" size="sm" icon={<Plus size={13} />} onClick={openObsModal}>记录第一次演示观察</Button>}
          />
        )}
        <div className="obs-t18-statement">
          <div className="obs-t18-statement__head">
            <span className="kicker">T18 STATEMENT / 验收陈述</span>
            <ToneTag tone="observed" dot>已观察 ≠ 全部可能</ToneTag>
          </div>
          <p>
            当单次轨迹与通用静态目标集相遇：对应运行出现 <b>已观察</b> 边（带 run_id），静态 <b>可能</b> 目标保留；两者分别标注、不互相覆盖。
            例如 ARM64 O2 的 <span className="mono">same_result</span> 静态可能目标为 <span className="mono">twice</span>（flag 真）与 <span className="mono">sum</span>（flag 假）；
            {(() => {
              const demo = observations.find((o) => o.build_id === 'arm64-o2' && o.entry === 'same_result' && o.target_name);
              if (demo) {
                return <>演示运行 <span className="mono">{demo.run_id ?? demo.id}</span> 只观察到了 <span className="mono">{demo.target_name}</span>，另一条静态可能路径仍然保留。</>;
              }
              return <>当前快照尚无 ARM64 O2 · same_result 的演示记录；静态可能目标保持为 twice 与 sum，未被任何单次观察替代。</>;
            })()}
          </p>
          <p className="obs-t18-statement__note"><ShieldAlert size={12} aria-hidden="true" /> 没有运行记录时，只能给出可能条件，不能说“已执行”；观察记录不是静态证明，也不改变构建的调用存在性结论。</p>
        </div>
      </section>

      {/* ------------------------------ 05 MAPS_TO ------------------------------ */}
      <section className="art-section" aria-labelledby="maps-title">
        <SectionHead
          index="05"
          kicker="MAPPING BASIS / MAPS_TO 说明"
          title={<span id="maps-title">源码与制品之间，映射也要有依据。</span>}
          description="MAPS_TO 只表示“同一函数的源码 ↔ 制品对照”：依据构建清单、符号名与对象摘要建立。它不凭同名同形直接宣称等价，不跨构建传值，也不把地址借给别的构建。"
          action={<span className="art-section__meta mono">{mapRelations.length} 条映射</span>}
        />
        {mapRelations.length ? (
          <>
            <div className="maps-grid">
              {builds.map((b) => {
                const m = mapsByBuild.get(b.id);
                return (
                  <div key={b.id} className="maps-card">
                    <div className="maps-card__head">
                      <span className="maps-card__build">{b.label ?? b.id}</span>
                      <span className="mono">{m?.count ?? 0} 条</span>
                    </div>
                    <p className="maps-card__basis"><span className="kicker">依据</span> {m?.basis ?? '构建清单 + 符号名 + 对象摘要'}{m?.sample ? ` · ${m.sample}` : ''}</p>
                    <div className="maps-card__chips">
                      {(m?.names ?? []).map((n) => (
                        <button
                          key={`${b.id}-${n}`}
                          type="button"
                          className="map-chip mono"
                          onClick={() => navigate(`/explorer?focus=${encodeURIComponent(`asm:${b.id}:${n}`)}&build=${encodeURIComponent(b.id)}`)}
                          title={`在 Explorer 中查看 ${b.id} · ${n}`}
                        >
                          {n} <ArrowUpRight size={10} aria-hidden="true" />
                        </button>
                      ))}
                    </div>
                  </div>
                );
              })}
            </div>
            <div className="maps-notes">
              <div><CheckCircle2 size={14} aria-hidden="true" /><div><b>映射能说什么</b><p>这些符号来自同一份构建清单，其地址、调用层数与条件按各自构建保留；可以并排阅读。</p></div></div>
              <div><TriangleAlert size={14} aria-hidden="true" /><div><b>映射不能说什么</b><p>不能因为同符号 / 同形就认定行为等价，不能用源码的 apply 路径覆盖 O2 的消除，也不能把地址跨构建引用。</p></div></div>
              <div><GitCompareArrows size={14} aria-hidden="true" /><div><b>缺少映射时</b><p>只显示源码或制品各自可证的结论，并说明缺哪项对应；不用相似函数替代原位置。</p></div></div>
            </div>
          </>
        ) : (
          <EmptyState compact icon={<MapIcon size={22} />} title="当前快照没有 MAPS_TO 关系" description="没有建立源码 ↔ 制品映射时，不强行用相似函数替代；源码与汇编结论分别保留。" />
        )}
      </section>

      {/* ------------------------------ Modals ------------------------------ */}
      <ConfirmDialog
        open={confirmFull}
        onClose={() => { if (rebuilding !== 'full') setConfirmFull(false); }}
        onConfirm={() => void runRebuild('full')}
        loading={rebuilding === 'full'}
        title="运行全量重建？"
        description={
          <>
            <p>全量重建会清空分析缓存并重新分析全部输入，结果发布为<strong>新快照</strong>；旧版本继续保留。</p>
            <ul className="confirm-list">
              <li>当前快照 <span className="mono">{currentId}</span> 不会被删除，可随时切回。</li>
              <li>若重建失败，当前已发布快照保持不变。</li>
              <li>不会执行任何被分析程序，也不会默认请求模型。</li>
            </ul>
          </>
        }
        confirmLabel="开始全量重建"
      />

      <ConfirmDialog
        open={Boolean(activateTarget)}
        onClose={() => { if (activatingId == null) setActivateTarget(null); }}
        onConfirm={() => void doActivate()}
        loading={activatingId != null}
        title={`将 S${activateTarget?.seq ?? '?'} 设为当前快照？`}
        description={
          <>
            <p>快照指针将指向 <span className="mono">{activateTarget?.id}</span>（{activateTarget?.label}）。这是可回滚的切换：其他版本与批注历史继续保留。</p>
            <ul className="confirm-list">
              <li>当前快照指针从 S{currentSeq} 改为 S{activateTarget?.seq ?? '?'}；不会删除任何版本。</li>
              <li>批注按目标版本的生效规则展示；搜索与关系图以新当前快照为准。</li>
              <li>历史运行位置不会被套用到新模块上。</li>
            </ul>
          </>
        }
        confirmLabel={`设为当前（回滚 / 切换）`}
      />

      <ConfirmDialog
        open={Boolean(deleteTarget)}
        onClose={() => { if (!deleting) setDeleteTarget(null); }}
        onConfirm={() => void doDeleteObservation()}
        loading={deleting}
        tone="danger"
        title={`删除演示记录 ${deleteTarget?.run_id ?? deleteTarget?.id ?? ''}？`}
        description="只删除这条运行记录（已观察标记随记录消失）。静态结论、关系、构建与源码都不受影响；不会影响当前快照指针。"
        confirmLabel="删除记录"
      />

      <Modal
        open={obsOpen}
        onClose={() => { if (!obsSaving) setObsOpen(false); }}
        title="记录一次演示观察"
        eyebrow="ADD OBSERVATION / 手动演示记录"
        size="md"
        footer={
          <>
            <Button variant="ghost" onClick={() => setObsOpen(false)} disabled={obsSaving}>取消</Button>
            <Button variant="primary" loading={obsSaving} icon={<Plus size={14} />} onClick={() => void submitObservation()}>写入演示记录</Button>
          </>
        }
      >
        <p className="obs-modal__lede">记录“某次运行选择了哪个目标”。这是一条演示 / 手工观察，不是自动执行程序，也不改写静态可能目标。</p>
        <div className="obs-form">
          <div className="obs-form__row">
            <SelectField
              label="构建"
              value={formBuild}
              onChange={(v) => { setFormBuild(v); setObsError(null); }}
              options={builds.map((b) => ({ value: b.id, label: b.label ?? b.id }))}
              disabled={obsSaving}
            />
            <SelectField
              label="入口"
              value={formEntry}
              onChange={(v) => { setFormEntry(v); setObsError(null); }}
              options={formEntryOptions.map((n) => ({ value: n, label: n }))}
              disabled={obsSaving}
            />
          </div>
          <SelectField
            label="观察到的目标"
            value={formTarget}
            onChange={setFormTarget}
            options={formTargets.length ? formTargets.map((t) => ({ value: t.name, label: `${t.name}${t.condition.length ? `（${t.condition.join(' ∧ ')}）` : ''}` })) : [{ value: '', label: '该入口没有静态目标（不指定）' }]}
            hint={obsTargetPreview.length ? `当前入口的静态可能目标：${obsTargetPreview.join('；')}。选择其中一个即标记“本次已观察”，其余仍为可能。` : '该入口没有记录静态目标；记录不会产生已观察边。'}
            disabled={obsSaving || !formTargets.length}
          />
          <TextField
            label="说明（可选）"
            value={formNote}
            onChange={setFormNote}
            placeholder="例：演示轨迹：flag 非零经 +0x58 选择 twice，+0x60 尾转移。"
            maxLength={180}
            hint="说明该次观察的输入与经过；不要据此推断“每次都会走这里”。"
            disabled={obsSaving}
          />
          <TextField
            label="输入（JSON 对象，可选）"
            value={formInputs}
            onChange={setFormInputs}
            monospace
            prefix="inputs"
            hint='例如 {"flag": 1, "x": 21}；仅记录，不代表自动执行。'
            disabled={obsSaving}
          />
          {obsError ? <p className="obs-form__error" role="alert"><ShieldAlert size={13} aria-hidden="true" /> {obsError}</p> : null}
          <div className="obs-form__t18">
            <Info size={13} aria-hidden="true" />
            <p>T18：写入后对应运行出现已观察边；静态可能目标 {formTargets.length ? formTargets.map((t) => <span key={t.name} className="mono">{t.name}</span>).reduce<React.ReactNode[]>((acc, el, i) => (i ? [...acc, '、', el] : [el]), []) : '（未记录）'} 全部保留，不因一条轨迹而抹去。</p>
          </div>
        </div>
      </Modal>

      <div className="artifacts-footnote">
        <p><Info size={13} aria-hidden="true" /> 快照 = 结论的版本边界；构建 = 路径的真实差异；观察 = 该次运行的证据。三者分开标注，互不冒充。</p>
        <p className="mono">GET /api/observations · POST /api/observations · DELETE /api/observations/&#123;id&#125; · POST /api/rebuild</p>
      </div>
    </div>
  );
}
