import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import {
  ArrowRight,
  ArrowUpRight,
  BookOpen,
  Braces,
  ChevronRight,
  Copy,
  FileCode2,
  FileText,
  Folder,
  LocateFixed,
  Search,
  SlidersHorizontal,
  Tags,
  X,
} from 'lucide-react';
import { ApiError, errorMessage, getGraph, isAbortError } from '../api';
import { useApp } from '../state/AppContext';
import { useCopyToClipboard, useDocumentTitle } from '../lib/hooks';
import {
  DEFAULT_RELATIONS,
  RELATION_TOGGLES,
  buildLocalGraph,
  relationTypesFor,
} from '../lib/graph';
import {
  entityStatusLabel,
  formatDuration,
  hexAddress,
  kindLabel,
  langLabel,
  locationLabel,
  shortHash,
  strengthMeta,
  type Tone,
} from '../lib/format';
import type { Entity, GraphNode, GraphResponse, Operation, Snapshot } from '../types';
import {
  Button,
  EmptyState,
  ErrorState,
  PageHeader,
  SectionHead,
  SegmentedControl,
  SelectField,
  StrengthBadge,
  Tag,
  cx,
} from '../components/ui';
import { CodeViewer, CodeMarkerLegend, type CodeMarker } from '../components/CodeViewer';
import { GraphView } from '../components/GraphView';
import { ClaimBlock } from '../components/EvidenceView';
import OwnershipNavigator from '../components/OwnershipNavigator';

const LANGUAGE_OPTIONS = [
  { value: '', label: '全部语言' },
  { value: 'python', label: 'Python' },
  { value: 'c', label: 'C' },
  { value: 'assembly', label: '汇编' },
  { value: 'text', label: '文本 / 清单' },
];

const ENTRY_ORDER = ['same_result', 'fixed', 'choice', 'external', 'keep_effect', 'called_once', 'called_twice', 'update_health', 'take_damage', 'update_shield', 'split_same', 'square'];

function opTone(op: Operation): Tone {
  if (op.kind === 'write') return 'conditional';
  if (op.kind === 'read') return 'proved';
  if (op.kind === 'call') return 'cobalt';
  if (op.kind === 'transfer' || op.kind === 'select') return 'conditional';
  return strengthMeta(op.strength).tone;
}

function opWhere(op: Operation): string {
  if (op.line != null) return `L${op.line}`;
  if (op.span?.address_hex) return op.span.address_hex;
  if (op.address_hex) return op.address_hex;
  return '·';
}

export default function ExplorerPage() {
  useDocumentTitle('代码与关系');
  const { view, refresh, reportError } = useApp();
  const snapshot = view?.snapshot ?? null;
  const navigate = useNavigate();
  const [sp, setSp] = useSearchParams();
  const [copied, copy] = useCopyToClipboard();

  const entities = snapshot?.entities ?? [];
  const files = snapshot?.files ?? [];
  const operations = snapshot?.operations ?? [];
  const claims = snapshot?.claims ?? [];
  const builds = snapshot?.builds ?? [];

  const [sidebarQuery, setSidebarQuery] = useState('');
  const [langFilter, setLangFilter] = useState('');
  const [sidebarTab, setSidebarTab] = useState<'files' | 'entities'>('entities');
  const [showAllOps, setShowAllOps] = useState(false);
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);
  const [centerTab, setCenterTab] = useState<'ops' | 'evidence'>('ops');
  const [graph, setGraph] = useState<GraphResponse | null>(null);
  const [graphLoading, setGraphLoading] = useState(false);
  const [graphError, setGraphError] = useState<string | null>(null);
  const [graphFallback, setGraphFallback] = useState(false);
  const [graphNonce, setGraphNonce] = useState(0);
  const graphReq = useRef(0);
  const graphAbort = useRef<AbortController | null>(null);
  const workspaceRef = useRef<HTMLDivElement | null>(null);

  const entityById = useMemo(() => new Map(entities.map((e) => [e.id, e])), [entities]);
  const opById = useMemo(() => new Map(operations.map((o) => [o.id, o])), [operations]);
  const fileById = useMemo(() => new Map(files.map((f) => [f.id, f])), [files]);

  const defaultFocus = useMemo(() => {
    const fn = entities.filter((e) => e.kind === 'function');
    return (
      fn.find((e) => e.name === 'same_result' && e.language === 'python')?.id ??
      fn.find((e) => e.is_entry_candidate)?.id ??
      fn[0]?.id ??
      entities[0]?.id ??
      ''
    );
  }, [entities]);

  const defaultEntry = useMemo(() => {
    const names = Array.from(new Set(entities.filter((e) => e.kind === 'function' && e.is_entry_candidate).map((e) => e.name)));
    names.sort((a, b) => {
      const ia = ENTRY_ORDER.indexOf(a);
      const ib = ENTRY_ORDER.indexOf(b);
      return (ia === -1 ? 99 : ia) - (ib === -1 ? 99 : ib) || a.localeCompare(b);
    });
    return names;
  }, [entities]);

  const entryParam = sp.get('entry');
  const rawFocusParam = sp.get('focus') ?? '';
  const rawOpParam = sp.get('op') ?? '';
  const opParamOwner = rawOpParam ? opById.get(rawOpParam)?.entity_id ?? '' : '';
  const focus = rawFocusParam && entityById.has(rawFocusParam) ? rawFocusParam : opParamOwner && entityById.has(opParamOwner) ? opParamOwner : defaultFocus;
  const focusInvalid = Boolean(rawFocusParam && !entityById.has(rawFocusParam));
  const focusEntity = entityById.get(focus) ?? null;
  // 入口条件默认“自动”：焦点是入口候选时，只展示该入口下的路径（避免把 apply 的所有调用方混进同一张图）。
  // 选择“全部入口（可能分支）”会把 entry 显式设为 all；未选时同时展示可能分支的语义由该选项承担。
  const autoEntry = focusEntity?.is_entry_candidate ? focusEntity.name : '';
  const entryDisplay = entryParam == null ? '__auto' : entryParam === 'all' ? '' : entryParam;
  const effectiveEntry = entryDisplay === '__auto' ? autoEntry : entryDisplay;

  const build = sp.get('build') ?? '';
  const depthRaw = Number(sp.get('depth') ?? 2);
  const depth = Number.isFinite(depthRaw) ? Math.max(1, Math.min(3, Math.round(depthRaw))) : 2;
  const relRaw = sp.get('rel');
  const relToggles = useMemo(() => {
    if (relRaw == null) return [...DEFAULT_RELATIONS];
    const ids = relRaw.split(',').map((s) => s.trim()).filter((id) => RELATION_TOGGLES.some((t) => t.id === id));
    return ids.length ? ids : [...DEFAULT_RELATIONS];
  }, [relRaw]);
  const entriesOnly = sp.get('entries') === '1';
  const fileParam = sp.get('file') ?? '';
  const lineParamRaw = sp.get('line');
  const lineParam = lineParamRaw != null && lineParamRaw !== '' && Number.isFinite(Number(lineParamRaw)) ? Number(lineParamRaw) : null;
  const opParam = rawOpParam && opById.has(rawOpParam) ? rawOpParam : '';
  const selectedOp = opParam ? opById.get(opParam) ?? null : null;

  const patchParams = useCallback((patch: Record<string, string | number | null>, replace = true) => {
    const next = new URLSearchParams(sp);
    for (const [k, v] of Object.entries(patch)) {
      if (v == null || v === '') next.delete(k);
      else next.set(k, String(v));
    }
    setSp(next, { replace });
  }, [sp, setSp]);

  const selectFocus = useCallback((entity: Entity, opts: { keepFile?: boolean } = {}) => {
    const patch: Record<string, string | null> = { focus: entity.id, op: null, line: null };
    if (!opts.keepFile) patch.file = entity.path ?? null;
    patchParams(patch);
    setSelectedNodeId(null);
  }, [patchParams]);

  const openOwnershipEntity = useCallback((entityId: string) => {
    const ent = entityById.get(entityId);
    if (ent) selectFocus(ent);
  }, [entityById, selectFocus]);

  /* ------------------------------ Sidebar lists ------------------------------ */
  const filteredFiles = useMemo(() => {
    const q = sidebarQuery.trim().toLowerCase();
    return files
      .filter((f) => !langFilter || f.language === langFilter)
      .filter((f) => !q || `${f.path} ${f.title ?? ''}`.toLowerCase().includes(q))
      .sort((a, b) => a.path.localeCompare(b.path));
  }, [files, langFilter, sidebarQuery]);

  const fileGroups = useMemo(() => {
    const groups = new Map<string, typeof filteredFiles>();
    for (const f of filteredFiles) {
      const dir = f.path.includes('/') ? f.path.slice(0, f.path.lastIndexOf('/')) : '根目录';
      const list = groups.get(dir) ?? [];
      list.push(f);
      groups.set(dir, list);
    }
    return Array.from(groups.entries());
  }, [filteredFiles]);

  const fileFilterId = useMemo(() => {
    if (!fileParam) return null;
    return files.find((f) => f.path === fileParam || f.id === fileParam)?.id ?? `file:${fileParam}`;
  }, [fileParam, files]);

  const entityList = useMemo(() => {
    const q = sidebarQuery.trim().toLowerCase();
    const list = entities.filter((e) => {
      if (!['function', 'field'].includes(e.kind)) return false;
      if (fileFilterId && e.file_id !== fileFilterId) return false;
      if (langFilter && e.language !== langFilter) return false;
      if (build && e.build_id && e.build_id !== build) return false;
      if (entriesOnly && !e.is_entry_candidate) return false;
      if (q && !`${e.name} ${e.qualified_name ?? ''} ${e.owner_type ?? ''} ${e.summary ?? ''}`.toLowerCase().includes(q)) return false;
      return true;
    });
    return list.sort((a, b) => {
      const ae = Number(Boolean(a.is_entry_candidate));
      const be = Number(Boolean(b.is_entry_candidate));
      if (ae !== be) return be - ae;
      if (a.kind !== b.kind) return a.kind === 'function' ? -1 : 1;
      return (a.span?.start_line ?? 0) - (b.span?.start_line ?? 0) || a.name.localeCompare(b.name);
    });
  }, [entities, fileFilterId, langFilter, build, entriesOnly, sidebarQuery]);

  /* ------------------------------ Code file & markers ------------------------------ */
  const codeFilePath = fileParam || selectedOp?.path || focusEntity?.path || '';
  const codeFile = useMemo(() => {
    if (!codeFilePath) return null;
    return files.find((f) => f.path === codeFilePath || f.id === codeFilePath) ?? files.find((f) => f.path.endsWith(`/${codeFilePath}`)) ?? null;
  }, [files, codeFilePath]);

  const activeLine = lineParam ?? selectedOp?.line ?? null;

  const focusSpan = useMemo(() => {
    if (!focusEntity || !codeFile) return null;
    if (focusEntity.file_id !== codeFile.id) return null;
    return focusEntity.span ?? null;
  }, [focusEntity, codeFile]);

  const markers: CodeMarker[] = useMemo(() => {
    if (!codeFile) return [];
    const list: CodeMarker[] = [];
    for (const op of operations) {
      if (op.line == null) continue;
      const onFile = op.file_id === codeFile.id || op.path === codeFile.path;
      if (!onFile) continue;
      if (!['call', 'transfer', 'select', 'branch', 'read', 'write', 'unknown'].includes(String(op.kind))) continue;
      if (build && op.build_id && op.build_id !== build) continue;
      list.push({ id: op.id, line: op.line, kind: op.kind, strength: op.strength, label: op.label, tone: opTone(op) });
    }
    return list;
  }, [operations, codeFile, build]);

  const opsForScope = useMemo(() => {
    const scopeId = selectedOp?.entity_id ?? focus;
    if (!scopeId) return [];
    return operations
      .filter((o) => o.entity_id === scopeId)
      .slice()
      .sort((a, b) => (a.line ?? a.address ?? 0) - (b.line ?? b.address ?? 0) || a.id.localeCompare(b.id));
  }, [operations, selectedOp, focus]);
  const KEY_OP_KINDS = ['call', 'transfer', 'select', 'branch', 'read', 'write', 'unknown'];
  const keyOpsForScope = useMemo(() => opsForScope.filter((o) => KEY_OP_KINDS.includes(String(o.kind))), [opsForScope]);
  const shownOps = useMemo(() => {
    if (showAllOps) return opsForScope;
    return keyOpsForScope.length ? keyOpsForScope : opsForScope.slice(0, 14);
  }, [showAllOps, keyOpsForScope, opsForScope]);
  const hiddenOpsCount = Math.max(0, opsForScope.length - shownOps.length);

  // 选中的操作若属于其它函数（例如通过深链），以它为准展示所属函数的操作
  const scopeEntity = useMemo(() => {
    const id = selectedOp?.entity_id ?? focus;
    return entityById.get(id) ?? focusEntity;
  }, [selectedOp, focus, entityById, focusEntity]);

  const claimsForFocus = useMemo(() => claims.filter((c) => c.subject === scopeEntity?.id), [claims, scopeEntity]);
  const claimsForFocusEntity = useMemo(() => claims.filter((c) => c.subject === focusEntity?.id), [claims, focusEntity]);
  const selectedOpClaims = useMemo(() => {
    if (!selectedOp) return [];
    return (selectedOp.evidence_ids ?? []).map((id) => claims.find((c) => c.id === id)).filter(Boolean) as typeof claims;
  }, [selectedOp, claims]);
  const fileDiagnostics = useMemo(
    () => (snapshot?.diagnostics ?? []).filter((d) => codeFile && (d.path === codeFile.path || (d.path && d.path.endsWith(codeFile.path)))).slice(0, 4),
    [snapshot, codeFile],
  );

  /* ------------------------------ Graph fetch ------------------------------ */
  const relKey = relToggles.join(',');
  const relTypes = useMemo(() => Array.from(relationTypesFor(relToggles)), [relKey]);
  const fetchGraph = useCallback(async () => {
    if (!snapshot || !focus) {
      setGraph(null);
      return;
    }
    graphAbort.current?.abort();
    const controller = new AbortController();
    graphAbort.current = controller;
    graphReq.current += 1;
    const seq = graphReq.current;
    setGraphLoading(true);
    setGraphError(null);
    setGraphFallback(false);
    try {
      const res = await getGraph({
        focus,
        snapshotId: snapshot.id,
        depth,
        entry: effectiveEntry || null,
        build: build || null,
        relations: relTypes,
        signal: controller.signal,
      });
      if (seq !== graphReq.current) return;
      if (res && Array.isArray(res.nodes) && res.nodes.length > 0) {
        setGraph(res);
      } else {
        // 接口返回空图时尝试本地构图补齐；若仍为空，保留空图
        const local = buildLocalGraph(snapshot, focus, { depth, entry: effectiveEntry || null, build: build || null, relations: relToggles });
        if (local.nodes.length) { setGraph(local); setGraphFallback(true); } else setGraph(res ?? null);
      }
    } catch (err) {
      if (isAbortError(err) || controller.signal.aborted) return;
      if (seq !== graphReq.current) return;
      // /api/graph 失败：回退到客户端局部构图
      try {
        const local = buildLocalGraph(snapshot, focus, { depth, entry: effectiveEntry || null, build: build || null, relations: relToggles });
        if (local.nodes.length) {
          setGraph(local);
          setGraphFallback(true);
          setGraphError(null);
        } else {
          setGraph(null);
          setGraphError(err instanceof Error ? err.message : '关系图请求失败');
        }
      } catch (localErr) {
        setGraph(null);
        setGraphError(err instanceof Error ? err.message : errorMessage(err));
        void localErr;
      }
    } finally {
      if (seq === graphReq.current) setGraphLoading(false);
    }
  }, [snapshot, focus, depth, effectiveEntry, build, relKey]);

  useEffect(() => {
    void fetchGraph();
    return () => graphAbort.current?.abort();
  }, [fetchGraph, graphNonce]);

  useEffect(() => {
    // 焦点变化后，若选中的节点不在新图中则清除选择
    if (selectedNodeId && graph && !graph.nodes?.some((n) => n.id === selectedNodeId)) setSelectedNodeId(null);
  }, [graph, selectedNodeId]);

  useEffect(() => {
    setShowAllOps(false);
  }, [focus, selectedOp?.id]);

  /* ------------------------------ Handlers ------------------------------ */

  const selectFile = (path: string) => {
    const fileId = files.find((f) => f.path === path)?.id;
    const candidates = entities.filter((e) => e.file_id === fileId && e.kind === 'function');
    const rank = (name: string) => { const i = ENTRY_ORDER.indexOf(name); return i === -1 ? 99 : i; };
    const preferred = candidates.filter((e) => e.is_entry_candidate).sort((a, b) => rank(a.name) - rank(b.name) || a.name.localeCompare(b.name))[0]
      ?? candidates[0]
      ?? entities.find((e) => e.file_id === fileId && e.kind === 'field');
    patchParams({ file: path, line: null, op: null, ...(preferred ? { focus: preferred.id } : {}) });
    setSelectedNodeId(null);
    setSidebarTab('entities');
    setShowAllOps(false);
  };

  const clearFileFilter = () => patchParams({ file: null, line: null, op: null });

  const selectEntity = (e: Entity) => {
    selectFocus(e);
  };

  const selectOp = (op: Operation) => {
    patchParams({ op: op.id, file: op.path ?? fileParam ?? null, line: null, focus: op.entity_id ?? focus });
    setCenterTab('ops');
    setSelectedNodeId(null);
  };

  const clearOp = () => patchParams({ op: null, line: null });

  const onMarkerClick = (marker: CodeMarker) => {
    const op = opById.get(marker.id);
    if (op) selectOp(op);
  };

  const onSelectNode = (node: GraphNode | null) => {
    setSelectedNodeId(node?.id ?? null);
    if (node && node.kind !== 'unknown' && node.kind !== 'group' && entityById.has(node.id)) {
      setCenterTab('ops');
    }
  };

  const onRefocus = (node: GraphNode) => {
    const ent = entityById.get(node.id);
    if (ent) {
      selectFocus(ent);
      setCenterTab('ops');
      requestAnimationFrame(() => workspaceRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' }));
    } else {
      patchParams({ focus: node.id, op: null, line: null, file: null });
      setSelectedNodeId(null);
    }
  };

  const onLocateNode = (node: GraphNode) => {
    const ent = entityById.get(node.id);
    if (ent) {
      patchParams({ focus: ent.id, file: ent.path ?? null, op: null, line: null });
      setSelectedNodeId(null);
      requestAnimationFrame(() => workspaceRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' }));
    }
  };

  const onEntryChange = (value: string) => {
    patchParams({ entry: value === '__auto' ? null : value === 'all' ? 'all' : value });
    setSelectedNodeId(null);
  };

  const onBuildChange = (value: string) => {
    const patch: Record<string, string | null> = { build: value || null };
    if (value && focusEntity?.build_id && focusEntity.build_id !== value) {
      const candidate = entities.find((e) => e.kind === 'function' && e.build_id === value && e.is_entry_candidate && e.name === 'same_result')
        ?? entities.find((e) => e.kind === 'function' && e.build_id === value && e.is_entry_candidate)
        ?? entities.find((e) => e.build_id === value);
      if (candidate) {
        patch.focus = candidate.id;
        patch.file = candidate.path ?? null;
        patch.line = null;
        patch.op = null;
      }
    }
    patchParams(patch);
    setSelectedNodeId(null);
  };

  const toggleRelation = (id: string) => {
    let next = relToggles.includes(id) ? relToggles.filter((x) => x !== id) : [...relToggles, id];
    if (!next.length) next = [id]; // 始终至少保留一个关系，避免图失去意义
    patchParams({ rel: next.join(',') });
  };

  const clearGraphFilters = () => {
    patchParams({ entry: null, build: null, depth: '2', rel: null });
    setSelectedNodeId(null);
  };

  const clearSidebarFilters = () => {
    setSidebarQuery('');
    setLangFilter('');
    patchParams({ entries: null, file: null, line: null, op: null });
  };

  const graphFiltersActive = Boolean(entryParam != null || build || depth !== 2 || relKey !== DEFAULT_RELATIONS.join(',') || entriesOnly);
  const scopeClaims = selectedOp ? selectedOpClaims.length ? selectedOpClaims : claimsForFocus : claimsForFocusEntity;

  if (!snapshot) {
    return (
      <div className="page-inner">
        <PageHeader index="03" kicker="EXPLORER / 代码与关系" title="沿着一条线索，走到它的证据。" lede="还没有可阅读的快照。" />
        <EmptyState icon={<BookOpen size={26} />} title="请先构建快照" description="完成一次重建后，这里会显示文件、实体、原文与关系图。" action={<Button variant="primary" onClick={() => navigate('/artifacts')}>前往版本与构建</Button>} />
      </div>
    );
  }

  return (
    <div className="page-inner explorer-page">
      <PageHeader
        index="03"
        kicker="EXPLORER / 代码与关系"
        title={<>沿着一条线索，<em>走到它的证据。</em></>}
        lede="左侧选文件与实体，中间读原文与操作点，右侧核对焦点档案；下方自绘关系图把调用、读写、转移与未知目标摊开。地址、行号与条件都来自当前快照，不跨构建借位。"
        actions={<div className="explorer-head-actions"><Button size="sm" variant="secondary" icon={<Search size={13} />} onClick={() => navigate('/search?q=' + encodeURIComponent(focusEntity?.name ?? ''))}>在检索中提问该实体</Button></div>}
      />

      <div ref={workspaceRef} className="explorer-controls" role="group" aria-label="关系图限定与过滤">
        <div className="explorer-control">
          <span className="explorer-control__k">入口条件</span>
          <SelectField
            ariaLabel="关系图入口条件"
            value={entryDisplay}
            onChange={onEntryChange}
            options={[
              { value: '__auto', label: autoEntry ? `自动 · 当前入口 ${autoEntry}` : '自动 · 全部入口（可能分支）' },
              { value: 'all', label: '全部入口（可能分支）' },
              ...defaultEntry.map((n) => ({ value: n, label: `入口 · ${n}` })),
            ]}
          />
        </div>
        <div className="explorer-control">
          <span className="explorer-control__k">构建限定</span>
          <SelectField
            ariaLabel="关系图构建限定"
            value={build}
            onChange={onBuildChange}
            options={[{ value: '', label: '全部构建' }, ...builds.map((b) => ({ value: b.id, label: b.label ?? b.id }))]}
          />
        </div>
        <div className="explorer-control">
          <span className="explorer-control__k">图深度</span>
          <SegmentedControl
            ariaLabel="关系图深度"
            value={String(depth)}
            onChange={(v) => patchParams({ depth: v })}
            options={[{ value: '1', label: '1 跳' }, { value: '2', label: '2 跳' }, { value: '3', label: '3 跳' }]}
            size="sm"
          />
        </div>
        <div className="explorer-control explorer-control--relations">
          <span className="explorer-control__k">关系类型</span>
          <div className="rel-toggles">
            {RELATION_TOGGLES.map((t) => {
              const on = relToggles.includes(t.id);
              return (
                <button
                  key={t.id}
                  type="button"
                  className={cx('rel-toggle', on && 'is-on')}
                  aria-pressed={on}
                  title={t.hint}
                  onClick={() => toggleRelation(t.id)}
                >
                  <span className="rel-toggle__mark" aria-hidden="true">{on ? '●' : '○'}</span>
                  {t.label}
                </button>
              );
            })}
          </div>
        </div>
        <div className="explorer-control explorer-control--reset">
          {graphFiltersActive || fileParam || entriesOnly ? (
            <Button variant="ghost" size="sm" icon={<X size={13} />} onClick={() => { clearGraphFilters(); clearSidebarFilters(); }}>
              清除全部限定
            </Button>
          ) : (
            <span className="explorer-control__note"><SlidersHorizontal size={13} aria-hidden="true" /> 未选入口时同时展示可能分支；未选构建时各构建分开保留。</span>
          )}
        </div>
      </div>

      {focusInvalid ? (
        <p className="explorer-notice" role="status">
          链接中的焦点 <span className="mono">{rawFocusParam}</span> 不在当前快照中，已回退到默认入口 <span className="mono">{focusEntity?.name ?? '—'}</span>。
        </p>
      ) : null}

      <OwnershipNavigator snapshot={snapshot} focusEntity={focusEntity} onOpenEntity={openOwnershipEntity} />

      <div className="explorer-grid">
        {/* ------------------------------ Sidebar ------------------------------ */}
        <aside className="explorer-sidebar" aria-label="文件与实体索引">
          <div className="sidebar-head">
            <div className="sidebar-head__title">
              <span className="kicker">INDEX / 索引</span>
              <span className="sidebar-head__count mono">{filteredFiles.length} 文件 · {entityList.length} 实体</span>
            </div>
            <div className="sidebar-tabs" role="tablist" aria-label="索引视图">
              <button type="button" role="tab" aria-selected={sidebarTab === 'entities'} className={cx('sidebar-tab', sidebarTab === 'entities' && 'is-active')} onClick={() => setSidebarTab('entities')}>
                实体 <span className="mono">{entityList.length}</span>
              </button>
              <button type="button" role="tab" aria-selected={sidebarTab === 'files'} className={cx('sidebar-tab', sidebarTab === 'files' && 'is-active')} onClick={() => setSidebarTab('files')}>
                文件 <span className="mono">{filteredFiles.length}</span>
              </button>
              <span className="sidebar-tabs__hint">{sidebarTab === 'entities' ? '按函数 / 字段' : '按目录'}</span>
            </div>
            <div className="sidebar-search">
              <Search size={14} aria-hidden="true" />
              <input
                value={sidebarQuery}
                onChange={(e) => setSidebarQuery(e.target.value)}
                placeholder={sidebarTab === 'entities' ? '筛选函数、字段…' : '筛选文件…'}
                aria-label="筛选文件或函数"
                autoComplete="off"
                spellCheck={false}
              />
              {sidebarQuery ? (
                <button type="button" aria-label="清除筛选" onClick={() => setSidebarQuery('')}><X size={12} aria-hidden="true" /></button>
              ) : null}
            </div>
            <div className="sidebar-filters">
              <div className="sidebar-filter">
                <SelectField ariaLabel="按语言筛选" value={langFilter} onChange={setLangFilter} options={LANGUAGE_OPTIONS} />
              </div>
              {sidebarTab === 'entities' ? (
                <button
                  type="button"
                  className={cx('sidebar-toggle', entriesOnly && 'is-on')}
                  aria-pressed={entriesOnly}
                  onClick={() => patchParams({ entries: entriesOnly ? null : '1' })}
                >
                  {entriesOnly ? '✓ ' : ''}仅入口
                </button>
              ) : null}
            </div>
            {(sidebarQuery || langFilter || fileParam || entriesOnly) ? (
              <button type="button" className="sidebar-clear" onClick={clearSidebarFilters}>
                <X size={12} aria-hidden="true" /> 清除索引筛选
              </button>
            ) : null}
          </div>

          <div className="sidebar-scroll">
            {sidebarTab === 'files' ? (
              <div className="sidebar-section">
                {fileParam ? (
                  <button type="button" className="sidebar-file-pill" onClick={clearFileFilter}>
                    <span className="mono">{fileParam}</span>
                    <X size={11} aria-hidden="true" />
                  </button>
                ) : null}
                {fileGroups.length ? (
                  <div className="file-tree">
                    {fileGroups.map(([dir, list]) => (
                      <div key={dir} className="file-group">
                        <div className="file-group__dir">
                          <Folder size={13} aria-hidden="true" />
                          <span className="mono">{dir}</span>
                        </div>
                        {list.map((f) => {
                          const active = fileParam === f.path && !selectedOp;
                          const isAsm = f.language === 'assembly';
                          return (
                            <button
                              key={f.id}
                              type="button"
                              className={cx('file-row', active && 'is-active', fileParam === f.path && 'has-open-file')}
                              onClick={() => selectFile(f.path)}
                              title={f.path}
                            >
                              <span className="file-row__icon" aria-hidden="true">{f.language === 'text' || f.language === 'ir' ? <FileText size={13} /> : <FileCode2 size={13} />}</span>
                              <span className="file-row__main">
                                <span className="file-row__name">{f.title ?? f.path.split('/').pop()}</span>
                                <span className="file-row__meta mono">{langLabel(f.language)} · {f.lines ?? '—'} 行{isAsm && f.build_ids?.[0] ? ` · ${f.build_ids[0]}` : ''}</span>
                              </span>
                            </button>
                          );
                        })}
                      </div>
                    ))}
                  </div>
                ) : (
                  <p className="sidebar-empty">没有符合当前筛选的文件。</p>
                )}
                <p className="sidebar-empty">选一个文件会切换到「实体」并列出该文件内的函数 / 字段；清单与汇编原文会显示在阅读视图，操作点标记挂在对应行。</p>
              </div>
            ) : (
              <div className="sidebar-section">
                {fileParam ? (
                  <button type="button" className="sidebar-file-pill" onClick={clearFileFilter} title="取消文件筛选，显示全部实体">
                    <span className="mono">{fileParam}</span>
                    <X size={11} aria-hidden="true" />
                  </button>
                ) : null}
                <div className="sidebar-section__head">
                  <span className="sidebar-section__k">实体 {fileParam ? '· 当前文件' : ''}{entriesOnly ? '· 仅入口' : ''}{build ? ` · ${build}` : ''}</span>
                  <span className="sidebar-section__hint">{entityList.length}</span>
                </div>
                {entityList.length ? (
                  <div className="entity-list">
                    {entityList.map((e) => {
                      const isActive = e.id === focus;
                      const eff = e.kind === 'field' ? snapshot.effective_labels?.entities?.[e.id] : undefined;
                      return (
                        <button
                          key={e.id}
                          type="button"
                          className={cx('entity-row', isActive && 'is-active', e.kind === 'field' && 'entity-row--field')}
                          onClick={() => selectEntity(e)}
                          aria-current={isActive ? 'true' : undefined}
                        >
                          <span className={`entity-row__kind entity-row__kind--${e.kind}`} aria-hidden="true">{e.kind === 'field' ? 'F' : 'ƒ'}</span>
                          <span className="entity-row__main">
                            <span className="entity-row__name mono">
                              {e.owner_type ? `${e.owner_type}.` : ''}{e.name}
                            </span>
                            <span className="entity-row__meta">
                              {eff?.display_name ? <span className="entity-row__candidate">候选 {eff.display_name}</span> : null}
                              {eff?.has_conflict ? <span className="entity-row__candidate entity-row__candidate--conflict">冲突</span> : null}
                              {e.is_entry_candidate ? <span className="entity-row__entry">入口</span> : null}
                              <span className="mono">{e.build_id ? `${e.build_id}` : e.span?.start_line != null ? `L${e.span.start_line}` : kindLabel(e.kind)}</span>
                            </span>
                          </span>
                          {eff?.display_name ? <Tags size={12} aria-hidden="true" className="entity-row__tag" /> : null}
                        </button>
                      );
                    })}
                  </div>
                ) : (
                  <p className="sidebar-empty">
                    {fileParam ? '该文件没有可选实体（可能是清单、文本或 IR）；可点击上方 × 取消文件筛选，或切到「文件」再选。' : '没有符合当前筛选的实体。'}
                  </p>
                )}
              </div>
            )}
          </div>
          <div className="sidebar-foot">
            <span className="mono">{snapshot.files?.length ?? 0} 文件 · {snapshot.analysis_version ?? ''}</span>
            <span className="mono">schema {snapshot.schema_version ?? 1}</span>
          </div>
        </aside>

        {/* ------------------------------ Code + evidence ------------------------------ */}
        <section className="explorer-center" aria-label="代码阅读与操作点">
          <div className="code-panel">
            <div className="code-panel__head">
              <div className="code-panel__title">
                <span className="kicker">READING VIEW / 阅读视图</span>
                <h2>
                  {codeFile ? <span className="mono">{codeFile.path}</span> : '未选择文件'}
                  {focusEntity && codeFile && focusEntity.file_id !== codeFile.id ? (
                    <span className="code-panel__focus-sep">焦点 <button type="button" className="inline-link" onClick={() => { patchParams({ file: focusEntity.path ?? null, line: null, op: null }); }}>{focusEntity.name}</button></span>
                  ) : null}
                </h2>
              </div>
              <div className="code-panel__actions">
                {codeFile?.role === 'listing' ? <Tag>机器清单</Tag> : codeFile?.language === 'assembly' ? <Tag>汇编原文</Tag> : null}
                <CodeMarkerLegend />
                <Button
                  size="sm"
                  variant="ghost"
                  icon={copied === '定位已复制' ? undefined : <Copy size={13} />}
                  onClick={() => { copy(`${focus}${codeFile ? ` · ${codeFile.path}` : ''}${activeLine ? `:${activeLine}` : ''}`, '定位已复制'); }}
                >
                  {copied === '定位已复制' ? '定位已复制' : '复制定位'}
                </Button>
              </div>
            </div>
            {focusEntity && codeFile && focusEntity.file_id === codeFile.id ? (
              <div className="code-panel__target">
                <span className="code-panel__target-k">当前主体</span>
                <span className="mono code-panel__target-name">{focusEntity.name}</span>
                <span className="code-panel__target-meta">
                  {kindLabel(focusEntity.kind)}
                  {focusEntity.span?.start_line != null ? ` · L${focusEntity.span.start_line}–${focusEntity.span.end_line ?? focusEntity.span.start_line}` : ''}
                  {focusEntity.entry_hex ? ` · ${focusEntity.entry_hex}` : ''}
                  {focusEntity.is_entry_candidate ? ' · 入口候选' : ''}
                </span>
                {focusEntity.build_id ? <Tag tone="cobalt">{focusEntity.build_id}</Tag> : null}
                {focusEntity.language === 'assembly' ? <span className="code-panel__target-note">汇编地址为各自 __TEXT,__text 内的真实偏移；地址列显示在清单文件中，标记只挂在清单行。</span> : null}
              </div>
            ) : null}
            <CodeViewer
              file={codeFile}
              showHeader={false}
              highlightLines={activeLine != null ? [activeLine] : []}
              activeLine={activeLine}
              focusSpan={focusSpan}
              scrollToLine={activeLine ?? (focusEntity && codeFile && focusEntity.file_id === codeFile.id ? focusEntity.span?.start_line ?? null : null)}
              markers={markers}
              onMarkerClick={onMarkerClick}
              maxHeight={430}
              emptyText={fileParam ? '该文件在当前快照中没有可显示的文本内容。' : '当前焦点没有对应文件；请在左侧选择文件或实体。'}
              footerNote="阅读视图保留原文与行号；点击行号轨上的色点可查看操作点与依据，不修改源码。"
            />
            {fileDiagnostics.length ? (
              <div className="code-panel__diagnostics">
                {fileDiagnostics.map((d, i) => (
                  <p key={i}><span className={`diag-sev diag-sev--${d.severity ?? 'info'}`}>{d.severity === 'warning' ? '缺口' : d.severity ?? '提示'}</span><span className="mono">{d.path}:{d.line ?? '—'}</span> {d.message}</p>
                ))}
              </div>
            ) : null}
          </div>

          <div className="ops-panel">
            <div className="ops-panel__head">
              <div className="ops-tabs" role="tablist" aria-label="操作点与证据">
                <button type="button" role="tab" aria-selected={centerTab === 'ops'} className={cx('ops-tab', centerTab === 'ops' && 'is-active')} onClick={() => setCenterTab('ops')}>
                  操作点 <span className="mono">{opsForScope.length}</span>
                </button>
                <button type="button" role="tab" aria-selected={centerTab === 'evidence'} className={cx('ops-tab', centerTab === 'evidence' && 'is-active')} onClick={() => setCenterTab('evidence')}>
                  结论与证据 <span className="mono">{claimsForFocus.length}</span>
                </button>
              </div>
              <div className="ops-panel__scope">
                <span className="kicker">SCOPE</span>
                <span className="mono">{scopeEntity?.name ?? '—'}</span>
                {scopeEntity?.is_entry_candidate ? <span className="tag">入口</span> : null}
              </div>
            </div>

            {centerTab === 'ops' ? (
              opsForScope.length ? (
                <>
                <ul className="op-list">
                  {shownOps.map((op) => {
                    const isSel = selectedOp?.id === op.id;
                    const tone = opTone(op);
                    return (
                      <li key={op.id} className={cx('op-item', isSel && 'is-selected')}>
                        <button
                          type="button"
                          className="op-row"
                          onClick={() => (isSel ? clearOp() : selectOp(op))}
                          aria-expanded={isSel}
                        >
                          <span className="op-row__where mono">{opWhere(op)}</span>
                          <StrengthBadge strength={op.strength} size="sm" />
                          <span className={`op-row__kind op-row__kind--${tone}`}>{kindLabel(op.kind)}</span>
                          <span className="op-row__label">{op.label ?? op.detail ?? '操作点'}</span>
                          {op.condition?.length ? <span className="op-row__cond mono">{op.condition.join(' ∧ ')}</span> : null}
                          <span className="op-row__targets">
                            {op.targets?.length ? op.targets.map((t, i) => <span key={i} className="op-target mono">→ {t.name ?? t.entity_id?.split(':').pop()}</span>) : op.target_closure === 'open' ? <span className="op-target op-target--open">→ 未知目标</span> : null}
                          </span>
                          <ChevronRight size={14} className={cx('op-row__chev', isSel && 'is-open')} aria-hidden="true" />
                        </button>
                        {isSel ? (
                          <div className="op-detail">
                            <div className="op-detail__grid">
                              <div>
                                <span className="detail-k2">行为</span>
                                <p>{op.detail ?? op.label ?? '—'}</p>
                              </div>
                              {op.condition?.length ? (
                                <div>
                                  <span className="detail-k2">条件</span>
                                  <p>{op.condition.map((c) => <span key={c} className="cond-chip mono">{c}</span>)}</p>
                                </div>
                              ) : null}
                              {op.targets?.length ? (
                                <div>
                                  <span className="detail-k2">目标</span>
                                  <ul className="op-detail__targets">
                                    {op.targets.map((t, i) => (
                                      <li key={i}>
                                        <button type="button" className="inline-link mono" onClick={() => { const target = t.entity_id ? entityById.get(t.entity_id) : undefined; if (target) selectFocus(target); }}>
                                          → {t.name ?? t.entity_id}
                                        </button>
                                        {t.condition?.length ? <span className="mono cond-chip">{t.condition.join(' ∧ ')}</span> : null}
                                        <StrengthBadge strength={t.certainty} size="sm" />
                                      </li>
                                    ))}
                                  </ul>
                                </div>
                              ) : null}
                              {op.target_closure === 'open' ? (
                                <div>
                                  <span className="detail-k2">目标闭合</span>
                                  <p className="op-detail__open">开放目标（open）：{op.callee_name ?? '回调'} 的实现未提供；保留已知前缀，不补造目标。</p>
                                </div>
                              ) : null}
                              {op.args?.length || op.result || op.param_map ? (
                                <div>
                                  <span className="detail-k2">值流</span>
                                  <p className="mono op-detail__flow">{op.args?.length ? `args: ${op.args.join(', ')}` : ''}{op.result ? ` · result: ${op.result}` : ''}{op.param_map ? ` · param_map: ${JSON.stringify(op.param_map)}` : ''}</p>
                                </div>
                              ) : null}
                              {op.binding_scope ? (
                                <div>
                                  <span className="detail-k2">绑定范围</span>
                                  <p className="mono op-detail__flow">{JSON.stringify(op.binding_scope)}</p>
                                </div>
                              ) : null}
                              {op.role_labels?.length ? (
                                <div>
                                  <span className="detail-k2">参数角色（候选标签）</span>
                                  <ul className="mini-list">
                                    {op.role_labels.map((rl, i) => <li key={i}>arg[{rl.index ?? i}] · {rl.label}</li>)}
                                  </ul>
                                </div>
                              ) : null}
                            </div>
                            {selectedOpClaims.length ? (
                              <div className="op-detail__evidence">
                                <span className="detail-k2">支持此操作点的结论</span>
                                <div className="op-detail__claims">
                                  {selectedOpClaims.map((c) => <ClaimBlock key={c.id} claim={c} dense />)}
                                </div>
                              </div>
                            ) : null}
                            <div className="op-detail__foot">
                              <span className="mono op-detail__id">{op.id}</span>
                              <Button size="sm" variant="ghost" icon={<X size={12} />} onClick={clearOp}>收起操作点</Button>
                            </div>
                            {op.line != null ? (
                              <button type="button" className="op-detail__locate" onClick={() => { if (op.path) patchParams({ file: op.path, line: op.line ?? null, op: op.id }); }}>
                                <LocateFixed size={12} aria-hidden="true" /> 在阅读视图中定位 {op.path ?? codeFile?.path}:{op.line}
                              </button>
                            ) : null}
                          </div>
                        ) : null}
                      </li>
                    );
                  })}
                </ul>
                {hiddenOpsCount > 0 || (showAllOps && opsForScope.length > shownOps.length) ? (
                  <div className="ops-more">
                    <span>
                      已优先展示关键操作点（调用 / 读写 / 转移 / 分支 / 未知）。
                      {hiddenOpsCount > 0 ? ` 另有 ${hiddenOpsCount} 个 compute / return 操作未列出。` : ''}
                    </span>
                    <button type="button" className="text-link" onClick={() => setShowAllOps((v) => !v)}>
                      {showAllOps ? '收起计算操作' : `显示全部 ${opsForScope.length} 个操作点`} <ArrowRight size={12} aria-hidden="true" />
                    </button>
                  </div>
                ) : null}
                </>
              ) : (
                <EmptyState compact icon={<Braces size={20} />} title="这个函数没有记录操作点" description="可能是纯表达式函数、尚未建模，或来自未闭合的汇编区域。可切换到「结论与证据」查看已有结论。" />
              )
            ) : (
              <div className="evidence-tab">
                {scopeClaims.length ? (
                  scopeClaims.map((c) => <ClaimBlock key={c.id} claim={c} dense defaultOpen={claimsForFocus.length === 1} />)
                ) : (
                  <EmptyState compact icon={<Tags size={20} />} title="暂无结论" description="当前函数或操作点还没有可展示的结论；它可能仍是未建模区域。请查看诊断与关系图。" />
                )}
                {selectedOp && selectedOpClaims.length === 0 ? (
                  <p className="evidence-tab__note">选中的操作点没有关联 claim；其操作细节已在「操作点」标签中列出。</p>
                ) : null}
              </div>
            )}
          </div>
        </section>

        {/* ------------------------------ Focus dossier ------------------------------ */}
        <aside className="explorer-focus" aria-label="焦点档案">
          <div className="focus-head">
            <span className="kicker">FOCUS DOSSIER / 焦点档案</span>
            {focusEntity ? (
              <button type="button" className="focus-copy" onClick={() => copy(focusEntity.id, focusEntity.id)} title="复制实体编号">
                <Copy size={12} aria-hidden="true" /> {copied === focusEntity.id ? '已复制' : 'ID'}
              </button>
            ) : null}
          </div>
          {focusEntity ? (
            <>
              <div className="focus-title">
                <div className="focus-title__kindrow">
                  <span className={`focus-kind focus-kind--${focusEntity.kind}`}>{kindLabel(focusEntity.kind)}</span>
                  {focusEntity.is_entry_candidate ? <span className="tag tone-tag--conditional">入口候选</span> : null}
                  {focusEntity.build_id ? <Tag tone="cobalt">{focusEntity.build_id}</Tag> : null}
                  {focusEntity.language ? <Tag>{langLabel(focusEntity.language)}</Tag> : null}
                </div>
                <h2 className="focus-title__name mono">
                  {focusEntity.owner_type ? <span className="focus-title__owner">{focusEntity.owner_type}.</span> : null}{focusEntity.name}
                </h2>
                {focusEntity.qualified_name && focusEntity.qualified_name !== focusEntity.name ? <p className="focus-title__qual mono">{focusEntity.qualified_name}</p> : null}
                {(() => {
                  const eff = snapshot.effective_labels?.entities?.[focusEntity.id];
                  if (!eff) return null;
                  return (
                    <div className={cx('focus-candidate', eff.has_conflict && 'is-conflict')}>
                      <StrengthBadge strength={eff.has_conflict ? 'conflict' : 'candidate'} size="sm" />
                      <span className="focus-candidate__name">{eff.has_conflict ? '命名冲突 · 暂不传播' : eff.display_name}</span>
                      {eff.display_name_zh ? <span className="focus-candidate__zh">{eff.display_name_zh}</span> : null}
                      <span className="focus-candidate__orig">原名 <span className="mono">{focusEntity.name}</span> 保留</span>
                    </div>
                  );
                })()}
              </div>

              <p className="focus-summary">{focusEntity.summary ?? '（无摘要）'}</p>

              <dl className="focus-meta">
                {focusEntity.signature ? (
                  <div className="focus-meta__row focus-meta__row--wide">
                    <dt>签名</dt>
                    <dd className="mono">{focusEntity.signature}</dd>
                  </div>
                ) : null}
                <div className="focus-meta__row">
                  <dt>位置</dt>
                  <dd className="mono">{focusEntity.path ?? '—'}{focusEntity.span?.start_line != null ? `:${focusEntity.span.start_line}` : ''}{focusEntity.span?.end_line != null && focusEntity.span.end_line !== focusEntity.span.start_line ? `–${focusEntity.span.end_line}` : ''}</dd>
                </div>
                {focusEntity.entry_hex ? (
                  <div className="focus-meta__row">
                    <dt>入口地址</dt>
                    <dd className="mono">{hexAddress(focusEntity.entry_address, focusEntity.entry_hex)}{focusEntity.span?.section ? ` · ${focusEntity.span.section}` : ''}</dd>
                  </div>
                ) : null}
                {focusEntity.domain ? (
                  <div className="focus-meta__row">
                    <dt>运算域</dt>
                    <dd className="mono">{focusEntity.domain}</dd>
                  </div>
                ) : null}
                {focusEntity.status ? (
                  <div className="focus-meta__row">
                    <dt>建模状态</dt>
                    <dd>{entityStatusLabel(focusEntity.status)}</dd>
                  </div>
                ) : null}
                {focusEntity.normal_return != null ? (
                  <div className="focus-meta__row focus-meta__row--wide">
                    <dt>正常返回</dt>
                    <dd><code className="focus-return mono">{focusEntity.normal_return}</code></dd>
                  </div>
                ) : null}
              </dl>

              {focusEntity.metrics ? (
                <div className="focus-metrics" aria-label="实体度量">
                  {[
                    ['圈复杂度', focusEntity.metrics.cyclomatic],
                    ['分支', focusEntity.metrics.branches],
                    ['调用', focusEntity.metrics.calls],
                    ['外部调用', focusEntity.metrics.external_calls],
                    ['未知', focusEntity.metrics.unknowns],
                    ['行数', focusEntity.metrics.lines],
                  ].map(([k, v]) => (
                    <div key={String(k)} className="focus-metric">
                      <span className="focus-metric__num mono">{v ?? 0}</span>
                      <span className="focus-metric__k">{k}</span>
                    </div>
                  ))}
                </div>
              ) : null}

              {focusEntity.behavior_tags?.length || focusEntity.structure_tags?.length ? (
                <div className="focus-tags">
                  {(focusEntity.behavior_tags ?? []).map((t) => <span key={t} className="tag tag--ghost">{t}</span>)}
                  {(focusEntity.structure_tags ?? []).map((t) => <span key={t} className="tag">{t}</span>)}
                </div>
              ) : null}

              <div className="focus-actions">
                {focusEntity.kind === 'field' ? (
                  <Button size="sm" variant="secondary" icon={<Tags size={13} />} onClick={() => navigate(`/propagation?field=${encodeURIComponent(focusEntity.id)}`)}>
                    查看见名传播
                  </Button>
                ) : null}
                <Button size="sm" variant="secondary" icon={<Search size={13} />} onClick={() => navigate(`/search?q=${encodeURIComponent(focusEntity.name)}`)}>
                  检索该名称
                </Button>
                {focusEntity.path ? (
                  <Button size="sm" variant="ghost" icon={<LocateFixed size={13} />} onClick={() => { patchParams({ file: focusEntity.path ?? null, line: focusEntity.span?.start_line ?? null, op: null }); }}>
                    定位源码
                  </Button>
                ) : null}
              </div>

              {selectedOp ? (
                <div className="focus-selected-op">
                  <div className="focus-selected-op__head">
                    <span className="kicker">SELECTED OP / 选中操作</span>
                    <button type="button" className="focus-copy" onClick={clearOp} aria-label="清除选中操作"><X size={12} aria-hidden="true" /> 清除</button>
                  </div>
                  <p className="focus-selected-op__label">
                    <span className="mono">{opWhere(selectedOp)}</span> · {selectedOp.label ?? kindLabel(selectedOp.kind)}
                  </p>
                  <div className="focus-selected-op__meta">
                    <StrengthBadge strength={selectedOp.strength} size="sm" />
                    {selectedOp.condition?.length ? selectedOp.condition.map((c) => <span key={c} className="cond-chip mono">{c}</span>) : null}
                    {selectedOp.build_id ? <Tag tone="cobalt">{selectedOp.build_id}</Tag> : null}
                  </div>
                  <p className="focus-selected-op__detail">{selectedOp.detail ?? '—'}</p>
                  {selectedOpClaims.length ? (
                    <p className="focus-selected-op__claims">{selectedOpClaims.length} 条结论支持 · 在「操作点」标签展开查看证据</p>
                  ) : (
                    <p className="focus-selected-op__claims focus-selected-op__claims--muted">该操作点未关联 claim；以原始操作为准。</p>
                  )}
                </div>
              ) : null}

              {claimsForFocusEntity.length ? (
                <div className="focus-claims">
                  <div className="focus-claims__head">
                    <span className="kicker">CLAIMS / 焦点结论</span>
                    <span className="mono">{claimsForFocusEntity.length}</span>
                  </div>
                  {claimsForFocusEntity.slice(0, 3).map((c) => <ClaimBlock key={c.id} claim={c} dense />)}
                </div>
              ) : (
                <p className="focus-empty">这个焦点还没有结论。切换到「结论与证据」或查看下方关系图。</p>
              )}

              <div className="focus-id-block">
                <span className="kicker">STABLE ID / 稳定编号</span>
                <code className="mono focus-id-block__id">{focusEntity.id}</code>
                <p>编号不含显示名与批注：改名或撤销不会改变实体身份。</p>
              </div>
            </>
          ) : (
            <EmptyState compact title="未选择实体" description="在左侧选择一个函数或字段，焦点档案会显示它的身份、度量、结论与证据。" />
          )}
        </aside>
      </div>

      <GraphView
        graph={graph}
        loading={graphLoading}
        error={graphError}
        fallbackActive={graphFallback}
        focus={focus}
        selectedNodeId={selectedNodeId}
        onSelectNode={onSelectNode}
        onRefocus={onRefocus}
        onLocateNode={onLocateNode}
        onRetry={() => setGraphNonce((n) => n + 1)}
        depth={depth}
      />

      <section className="explorer-foot">
        <div className="explorer-foot__col">
          <p className="kicker">SCOPE / 当前限定</p>
          <p>
            焦点 <span className="mono">{focusEntity?.name ?? '—'}</span> ·
            入口 <span className="mono">{effectiveEntry || '全部（可能分支同时展示）'}</span> ·
            构建 <span className="mono">{build || '全部（分构建保留）'}</span> ·
            深度 <span className="mono">{depth}</span> ·
            关系 <span className="mono">{relToggles.join(', ')}</span>
          </p>
        </div>
        <div className="explorer-foot__col explorer-foot__col--note">
          <p className="kicker">READING CONTRACT / 阅读约定</p>
          <p>阅读视图 ≠ 源码改写；候选名 ≠ 事实；已观察 ≠ 全部可能路径。同一调用点在 fixed / choice / same_result / external 下的绑定不混拼；未闭合目标以独立未知节点保留。</p>
        </div>
      </section>
    </div>
  );
}
