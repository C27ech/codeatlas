import { Fragment, useCallback, useEffect, useMemo, useState } from 'react';
import { ChevronDown, ChevronRight, GitBranch, LocateFixed } from 'lucide-react';
import { errorMessage, getOwnership, isAbortError } from '../api';
import { cx } from './ui';
import {
  makeStoredOwnershipNav,
  readStoredOwnershipNav,
  reconcileOwnershipNav,
  writeStoredOwnershipNav,
} from '../lib/ownershipNav';
import type { Entity, OwnershipPath, OwnershipResponse, OwnershipView, Snapshot } from '../types';

interface OwnershipNavigatorProps {
  snapshot: Snapshot | null;
  focusEntity?: Entity | null;
  onOpenEntity?: (entityId: string) => void;
}

function memberViews(member: { views?: unknown; viewIds?: unknown } | undefined): string[] {
  const raw = member?.views ?? member?.viewIds;
  return Array.isArray(raw) ? raw.map(String) : [];
}

/**
 * Web delivery for T01-M2: a reader can expand two paths independently,
 * switch the selected path/breadcrumb node, highlight the current path, and
 * recover that state after reload / a rebuilt snapshot (validated by relation
 * ids, never display names).
 */
export default function OwnershipNavigator({ snapshot, focusEntity, onOpenEntity }: OwnershipNavigatorProps) {
  const [overview, setOverview] = useState<OwnershipResponse | null>(null);
  const [overviewError, setOverviewError] = useState<string | null>(null);
  const [selectedView, setSelectedView] = useState('');
  const [selectedMember, setSelectedMember] = useState('');
  const [context, setContext] = useState<OwnershipResponse | null>(null);
  const [contextLoading, setContextLoading] = useState(false);
  const [contextError, setContextError] = useState<string | null>(null);
  const [selectedPathKey, setSelectedPathKey] = useState<string | null>(null);
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);
  const [expandedKeys, setExpandedKeys] = useState<string[]>([]);
  const [restoreNote, setRestoreNote] = useState('');
  const [navReadyKey, setNavReadyKey] = useState('');

  const snapshotId = snapshot?.id ?? '';

  useEffect(() => {
    if (!snapshotId) {
      setOverview(null);
      return undefined;
    }
    let alive = true;
    const ac = new AbortController();
    setOverviewError(null);
    getOwnership({ snapshotId, signal: ac.signal })
      .then((res) => {
        if (!alive) return;
        setOverview(res);
        if (res.status !== 'recorded') return;
        const members = res.members ?? [];
        if (!members.length) {
          setSelectedMember('');
          return;
        }
        setSelectedMember((prev) => {
          if (focusEntity && members.some((m) => m.id === focusEntity.id)) return focusEntity.id;
          return members.some((m) => m.id === prev) ? prev : members[0].id;
        });
        setSelectedView((prev) => {
          const anyView = (res.views || []).some((v) => v.id === prev);
          if (prev && anyView) return prev;
          const focusMember = members.find((m) => m.id === focusEntity?.id);
          const prefix = memberViews(focusMember || members[0]);
          if (prefix.length) return prefix[0];
          return res.views?.[0]?.id ?? '';
        });
      })
      .catch((err) => {
        if (!alive || isAbortError(err)) return;
        setOverviewError(errorMessage(err));
      });
    return () => {
      alive = false;
      ac.abort();
    };
  }, [snapshotId, focusEntity]);

  // If the user focuses another owned function (e.g. clicking an entity in the
  // sidebar), keep the navigator in sync with that member when possible.
  useEffect(() => {
    if (!overview || overview.status !== 'recorded' || !focusEntity) return;
    const members = overview.members ?? [];
    if (members.some((m) => m.id === focusEntity.id) && selectedMember !== focusEntity.id) {
      setSelectedMember(focusEntity.id);
      const vs = memberViews(members.find((m) => m.id === focusEntity.id));
      if (vs.length && !vs.includes(selectedView)) setSelectedView(vs[0]);
    }
  }, [focusEntity, overview, selectedMember, selectedView]);

  useEffect(() => {
    if (!snapshotId || !overview || overview.status !== 'recorded' || !selectedMember) {
      setContext(null);
      return undefined;
    }
    let alive = true;
    const ac = new AbortController();
    setContextLoading(true);
    setContextError(null);
    getOwnership({ snapshotId, memberId: selectedMember, viewId: selectedView || null, signal: ac.signal })
      .then((res) => {
        if (!alive) return;
        setContext(res);
      })
      .catch((err) => {
        if (!alive || isAbortError(err)) return;
        setContextError(errorMessage(err));
        setContext(null);
      })
      .finally(() => {
        if (alive) setContextLoading(false);
      });
    return () => {
      alive = false;
      ac.abort();
    };
  }, [snapshotId, selectedMember, selectedView, overview]);

  const scopeKey = context?.status === 'recorded'
    ? `${context.snapshot_id ?? snapshotId}|${selectedMember}|${selectedView}`
    : '';

  useEffect(() => {
    if (!context || context.status !== 'recorded') return;
    const paths = context.paths ?? [];
    const stored = readStoredOwnershipNav(window.localStorage, selectedMember, selectedView || null);
    const rec = reconcileOwnershipNav(stored, paths);
    const defaultPath = paths[0] ?? null;
    const finalKey = rec.selectedPathKey ?? defaultPath?.path_key ?? null;
    const finalPath = paths.find((p) => p.path_key === finalKey) ?? null;
    setSelectedPathKey(finalKey);
    setSelectedNodeId(rec.selectedNodeId ?? finalPath?.node_ids?.[finalPath.node_ids.length - 1] ?? null);
    setExpandedKeys(rec.expandedPathKeys);
    const sameSnapshot = stored && stored.snapshot_id === (context.snapshot_id ?? snapshotId);
    if (rec.dropped > 0) setRestoreNote(`已清理 ${rec.dropped} 条失效路径状态；其余选择保留。`);
    else if (stored && !sameSnapshot && rec.selectedPathKey) setRestoreNote('已按关系编号跨快照核对并恢复原有选择。');
    else if (sameSnapshot && stored) setRestoreNote('已从上次阅读恢复展开与选中状态。');
    else setRestoreNote('');
    setNavReadyKey(`${context.snapshot_id ?? snapshotId}|${selectedMember}|${selectedView}`);
  }, [context, selectedMember, selectedView, snapshotId]);

  useEffect(() => {
    if (!context || context.status !== 'recorded') return;
    if (navReadyKey !== scopeKey) return;
    const paths = context.paths ?? [];
    const selectedPath = paths.find((p) => p.path_key === selectedPathKey) ?? null;
    const expandedPaths = expandedKeys
      .map((k) => paths.find((p) => p.path_key === k))
      .filter((p): p is OwnershipPath => Boolean(p));
    writeStoredOwnershipNav(window.localStorage, makeStoredOwnershipNav({
      snapshotId: context.snapshot_id ?? snapshotId,
      sourceHash: context.source_hash,
      memberId: selectedMember,
      viewId: selectedView || null,
      selectedPath: selectedPath,
      selectedNodeId,
      expandedPaths,
    }));
  }, [context, scopeKey, navReadyKey, selectedPathKey, selectedNodeId, expandedKeys, selectedMember, selectedView, snapshotId]);

  const paths = context?.paths ?? [];
  const selectedPath = useMemo(() => paths.find((p) => p.path_key === selectedPathKey) ?? null, [paths, selectedPathKey]);
  const members = overview?.members ?? [];
  const views: OwnershipView[] = overview?.views ?? [];
  const summary = context?.summary ?? {};

  const selectPath = useCallback((path: OwnershipPath, nodeId?: string | null) => {
    setSelectedPathKey(path.path_key);
    setSelectedNodeId(nodeId ?? path.node_ids[path.node_ids.length - 1] ?? null);
  }, []);

  const togglePath = useCallback((path: OwnershipPath) => {
    setExpandedKeys((prev) => (prev.includes(path.path_key)
      ? prev.filter((k) => k !== path.path_key)
      : [...prev, path.path_key]));
  }, []);

  const openNode = (nodeId: string) => {
    if (onOpenEntity) onOpenEntity(nodeId);
  };

  if (!snapshot) return null;
  if (overviewError) {
    return (
      <section className="ownership-nav" data-ownership-nav="error" aria-label="功能多路径导航">
        <p className="ownership-nav__error">多路径导航加载失败：{overviewError}</p>
      </section>
    );
  }
  if (!overview) return null;
  if (overview.status !== 'recorded') return null;
  if (!members.length) return null;

  return (
    <section className="ownership-nav" data-ownership-nav="multi-path" aria-label="功能多路径导航">
      <div className="ownership-nav__head">
        <div className="ownership-nav__title">
          <span className="kicker">MULTI-PATH / 多路径导航</span>
          <h3><GitBranch size={17} aria-hidden="true" /> 同一实体，多条功能路径</h3>
          <p className="ownership-nav__hint">
            路径按视图与有序关系编号区分，显示名只用于面包屑。展开、选中和节点位置保存在本机，并按快照与关系编号重新核对。
          </p>
        </div>
        <div className="ownership-nav__controls">
          {members.length > 1 ? (
            <label className="ownership-nav__field">
              成员
              <select
                aria-label="选择功能成员"
                value={selectedMember}
                onChange={(e) => {
                  const next = e.target.value;
                  setSelectedMember(next);
                  const vs = memberViews(members.find((m) => m.id === next));
                  if (vs.length && !vs.includes(selectedView)) setSelectedView(vs[0]);
                }}
              >
                {members.map((m) => (
                  <option key={m.id} value={m.id}>{m.name ?? m.id}{m.kind === 'function' ? ` · ${m.id}` : ''}</option>
                ))}
              </select>
            </label>
          ) : (
            <span className="ownership-nav__member">成员 <b className="mono">{members[0].name ?? members[0].id}</b></span>
          )}
          {views.length > 1 ? (
            <div className="ownership-nav__views" role="tablist" aria-label="功能归属视图">
              {views.map((v) => (
                <button
                  key={v.id}
                  type="button"
                  role="tab"
                  aria-selected={selectedView === v.id}
                  className={cx('ownership-view-tab', selectedView === v.id && 'is-active')}
                  onClick={() => setSelectedView(v.id)}
                >
                  {v.title ?? v.id}
                </button>
              ))}
            </div>
          ) : views.length === 1 ? (
            <span className="ownership-nav__view">视图 <b>{views[0].title ?? views[0].id}</b></span>
          ) : null}
        </div>
      </div>

      <div className="ownership-nav__summary" aria-live="polite">
        <span><b>{summary.direct_upper_count ?? context?.direct_uppers?.length ?? 0}</b> 个直接上层</span>
        <span><b>{summary.path_count ?? paths.length}</b> 条有效路径</span>
        <span><b>{summary.shared_evidence_count ?? 0}</b> 条同视图共同证据</span>
        {summary.cross_view_shared_evidence_count ? <span><b>{summary.cross_view_shared_evidence_count}</b> 条跨视图共享证据</span> : null}
        {summary.truncated ? (
          <span className="ownership-nav__warning" role="status">
            结果不完整：{summary.truncation_reason || '达到返回上限'}。{summary.continuation || ''}
          </span>
        ) : (
          <span className="ownership-nav__complete">完整：{summary.complete === false ? '否' : '是'}</span>
        )}
        {restoreNote ? <span className="ownership-nav__restore" data-restore-note="true">{restoreNote}</span> : null}
      </div>

      {contextLoading && !context ? <p className="ownership-nav__loading">正在加载路径…</p> : null}
      {contextError ? <p className="ownership-nav__error">路径加载失败：{contextError}</p> : null}
      {context && context.status === 'recorded' ? (
        <>
          {!paths.length ? (
            <p className="ownership-nav__empty">{context.note || '当前视图没有有效功能路径。'}</p>
          ) : (
            <div className="ownership-paths" role="list" aria-label="功能路径列表">
              {paths.map((path) => {
                const expanded = expandedKeys.includes(path.path_key);
                const selected = selectedPathKey === path.path_key;
                const bodyId = `ownership-path-body-${path.path_key.replace(/[^a-zA-Z0-9_-]/g, '_')}`;
                const activeNode = selectedNodeId && path.node_ids.includes(selectedNodeId)
                  ? selectedNodeId
                  : path.node_ids[path.node_ids.length - 1];
                const sharedIds = new Set((context.shared_notes ?? []).map((n) => n.id));
                return (
                  <article
                    key={path.path_key}
                    className={cx('ownership-path', expanded && 'is-expanded', selected && 'is-selected')}
                    role="listitem"
                    data-path-key={path.path_key}
                    data-expanded={expanded ? 'true' : 'false'}
                    data-selected={selected ? 'true' : 'false'}
                  >
                    <div className="ownership-path__row">
                      <button
                        type="button"
                        className="ownership-path__toggle"
                        aria-expanded={expanded}
                        aria-controls={bodyId}
                        aria-label={`${expanded ? '折叠' : '展开'}路径 ${path.path_label}`}
                        onClick={() => togglePath(path)}
                      >
                        {expanded ? <ChevronDown size={14} aria-hidden="true" /> : <ChevronRight size={14} aria-hidden="true" />}
                        {expanded ? '折叠' : '展开'}
                      </button>
                      <div className="ownership-path__crumbs" role="group" aria-label={`${path.path_label} 面包屑`}>
                        {path.nodes.map((node, idx) => (
                          <Fragment key={`${path.path_key}:${node.id}`}>
                            {idx > 0 ? <span className="ownership-path__sep" aria-hidden="true">→</span> : null}
                            <button
                              type="button"
                              className={cx('ownership-crumb', selected && activeNode === node.id && 'is-active')}
                              data-node-id={node.id}
                              aria-current={selected && activeNode === node.id ? 'true' : undefined}
                              title={node.kind === 'group' ? `逻辑组 ${node.id} · 点击定位` : `成员 ${node.id} · 点击定位`}
                              onClick={() => {
                                selectPath(path, node.id);
                                openNode(node.id);
                              }}
                            >
                              {node.name ?? node.id}
                            </button>
                          </Fragment>
                        ))}
                      </div>
                      <div className="ownership-path__meta">
                        <span className="ownership-path__upper">直接上层 <b>{path.direct_upper?.name ?? path.direct_upper_id ?? '—'}</b></span>
                        <span className="ownership-path__counts">{(path.notes ?? []).length} 条说明 · {(path.all_evidence ?? []).length} 条证据</span>
                        <button
                          type="button"
                          className={cx('ownership-path__pick', selected && 'is-on')}
                          aria-pressed={selected}
                          onClick={() => selectPath(path)}
                        >
                          {selected ? '已选路径' : '选此路径'}
                        </button>
                      </div>
                    </div>
                    {expanded ? (
                      <div className="ownership-path__body" id={bodyId}>
                        <div className="ownership-path__identity">
                          <span>路径标识 <code>{path.path_key}</code></span>
                          <span>视图 <code>{path.view_id ?? selectedView}</code></span>
                          {path.upstream_path_count ? <span>上游完整路径 <b>{path.upstream_path_count}</b> 条（当前仅显示去重后的后缀）</span> : null}
                        </div>
                        <div className="ownership-path__section">
                          <h4>路径节点与关系</h4>
                          <ol className="ownership-chain">
                            {path.nodes.map((node, idx) => (
                              <li key={`${path.path_key}:chain:${node.id}`}>
                                <button
                                  type="button"
                                  className={cx('ownership-crumb', selected && activeNode === node.id && 'is-active')}
                                  onClick={() => { selectPath(path, node.id); openNode(node.id); }}
                                >
                                  {node.name ?? node.id}
                                </button>
                                <span className="ownership-chain__kind">{node.kind === 'group' ? '逻辑组' : node.kind === 'function' ? '函数' : node.kind || '实体'}</span>
                                {idx < path.edge_ids.length ? <span className="ownership-chain__edge mono">关系 {path.edge_ids[idx]}</span> : null}
                              </li>
                            ))}
                          </ol>
                        </div>
                        <div className="ownership-path__section">
                          <h4>本路径说明 <span className="ownership-path__section-count">{(path.notes ?? []).length}</span></h4>
                          {(path.notes ?? []).length ? (
                            <ul className="ownership-notes">
                              {(path.notes ?? []).map((n) => (
                                <li key={n.id} className={cx('ownership-note', sharedIds.has(n.id) && 'is-shared')}>
                                  <span className="ownership-note__scope">{sharedIds.has(n.id) ? '视图内共享说明' : '该路径专属说明'}</span>
                                  <span className="ownership-note__text">{n.note}</span>
                                  <span className="ownership-note__ev mono">证据 {(n.evidence ?? []).map((e) => e.id).join('、') || '—'}</span>
                                </li>
                              ))}
                            </ul>
                          ) : <p className="ownership-path__none">该路径没有作用域说明。</p>}
                        </div>
                        <div className="ownership-path__section">
                          <h4>证据与完整性</h4>
                          <ul className="ownership-evidence">
                            {(path.all_evidence ?? []).map((ev) => {
                              const global = (context.evidence ?? []).find((e) => e.id === ev.id);
                              return (
                                <li key={ev.id}>
                                  <code>{ev.id}</code> <span>{ev.label ?? ''}</span>
                                  {global?.shared ? <em>多路径共同证据（计一次，经过 {global.count} 条路径）</em> : null}
                                  {global?.cross_view_shared ? <em>显式跨视图共享</em> : null}
                                  {global?.view_shared && !global?.cross_view_shared ? <em>同视图多路径共享</em> : null}
                                </li>
                              );
                            })}
                            {!(path.all_evidence ?? []).length ? <li>无声明证据。</li> : null}
                          </ul>
                          {path.upstream_paths?.length ? (
                            <p className="ownership-path__upstream">
                              上游完整路径：
                              {path.upstream_paths.map((u) => <code key={u.path_key}>{u.path_label ?? u.path_key}</code>)}
                            </p>
                          ) : null}
                        </div>
                        {onOpenEntity ? (
                          <button
                            type="button"
                            className="ownership-path__locate"
                            onClick={() => openNode(activeNode ?? path.node_ids[path.node_ids.length - 1])}
                          >
                            <LocateFixed size={13} aria-hidden="true" /> 在阅读视图中定位当前节点
                          </button>
                        ) : null}
                      </div>
                    ) : null}
                  </article>
                );
              })}
            </div>
          )}
          {selectedPath ? (
            <p className="ownership-nav__selected" aria-live="polite">
              当前选中：<b>{selectedPath.path_label}</b>
              {selectedNodeId ? <> · 节点 <code>{selectedNodeId}</code></> : null}
              <span className="ownership-nav__selected-key mono">{selectedPath.path_key}</span>
            </p>
          ) : null}
        </>
      ) : null}
    </section>
  );
}
