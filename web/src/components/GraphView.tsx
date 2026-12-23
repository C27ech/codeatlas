import { useEffect, useMemo, useRef, useState } from 'react';
import { ArrowUpRight, Focus, LocateFixed, Network, RotateCcw, X } from 'lucide-react';
import type { GraphEdge, GraphGroup, GraphNode, GraphResponse } from '../types';
import {
  accessiblePaths,
  collapseGraph,
  edgeTypeLabel,
  type GraphPath,
} from '../lib/graph';
import { kindLabel, strengthMeta } from '../lib/format';
import { Button, EmptyState, ErrorState, Skeleton, cx } from './ui';

interface GraphViewProps {
  graph: GraphResponse | null;
  loading: boolean;
  error: string | null;
  fallbackActive?: boolean;
  focus: string;
  selectedNodeId: string | null;
  onSelectNode: (node: GraphNode | null) => void;
  onRefocus: (node: GraphNode) => void;
  onLocateNode?: (node: GraphNode) => void;
  onRetry: () => void;
  depth?: number;
}

interface LayoutNode {
  node: GraphNode;
  x: number;
  y: number;
  w: number;
  h: number;
  level: number;
}

const NODE_W = 138;
const NODE_H = 36;
const GAP_Y = 13;
const W = 960;
const MIN_H = 392;

const CERTAINTY_LABEL: Record<string, string> = {
  proved: '已证',
  conditional: '条件成立',
  observed: '已观察',
  possible: '可能',
  candidate: '候选',
  unknown: '未知',
  conflict: '冲突',
};

function certaintyTone(c?: string | null): string {
  const key = String(c ?? 'unknown').toLowerCase();
  if (key === 'proved') return 'proved';
  if (key === 'conditional' || key === 'possible') return 'conditional';
  if (key === 'observed') return 'observed';
  if (key === 'candidate') return 'candidate';
  if (key === 'conflict') return 'conflict';
  return 'unknown';
}

function truncate(label: string, max: number): string {
  if (label.length <= max) return label;
  return `${label.slice(0, max - 1)}…`;
}

function kindRank(node: GraphNode): number {
  switch (node.kind) {
    case 'function':
      return 0;
    case 'field':
      return 1;
    case 'operation':
      return 2;
    case 'family':
      return 3;
    case 'unknown':
    case 'unknown_target':
    case 'group':
      return 9;
    default:
      return 4;
  }
}

function isUnknownKind(kind?: string | null): boolean {
  return kind === 'unknown' || kind === 'unknown_target';
}

function nodeSubtitle(node: GraphNode): string {
  const badges = (node.badges ?? []).filter((b) => b && b !== '入口' && b !== '未知目标');
  if (isUnknownKind(node.kind)) return '未知目标 · 未闭合';
  if (node.kind === 'group') return badges[0] ?? '折叠组';
  const build = badges.find((b) => /o[0-3]$|arm|x86/i.test(b));
  const cand = badges.find((b) => b.startsWith('候选'));
  const opBadge = node.kind === 'operation' ? badges.find((b) => !/o[0-3]$|arm|x86/i.test(b) && !b.startsWith('候选')) : undefined;
  const bits: string[] = [opBadge ?? kindLabel(node.kind)];
  if (node.is_focus) bits.push('焦点');
  else if (build) bits.push(build);
  if (cand) bits.push(cand);
  return bits.join(' · ');
}

function computeLayout(graph: GraphResponse, focus: string): { nodes: LayoutNode[]; height: number; width: number } {
  const nodes = graph.nodes ?? [];
  const edges = graph.edges ?? [];
  const nodeIds = new Set(nodes.map((n) => n.id));
  const level = new Map<string, number>();
  const adj = new Map<string, { id: string; delta: number }[]>();
  const addAdj = (id: string, entry: { id: string; delta: number }) => {
    if (!adj.has(id)) adj.set(id, []);
    adj.get(id)!.push(entry);
  };
  for (const e of edges) {
    if (!nodeIds.has(e.source) || !nodeIds.has(e.target) || e.source === e.target) continue;
    addAdj(e.source, { id: e.target, delta: 1 });
    addAdj(e.target, { id: e.source, delta: -1 });
  }
  const start = nodeIds.has(focus) ? focus : nodes[0]?.id;
  if (start) {
    level.set(start, 0);
    const queue: string[] = [start];
    while (queue.length) {
      const cur = queue.shift()!;
      const lv = level.get(cur) ?? 0;
      for (const { id, delta } of adj.get(cur) ?? []) {
        if (level.has(id)) continue;
        level.set(id, Math.max(-6, Math.min(6, lv + delta)));
        queue.push(id);
      }
    }
  }
  for (const n of nodes) if (!level.has(n.id)) level.set(n.id, 0);
  const levels = Array.from(new Set(nodes.map((n) => level.get(n.id) ?? 0))).sort((a, b) => a - b);
  const columnCount = Math.max(1, levels.length);
  const nodeW = columnCount <= 5 ? NODE_W : columnCount === 6 ? 122 : 112;
  const canvasW = Math.max(W, 36 + Math.max(0, columnCount - 1) * 152 + nodeW);
  const xGap = columnCount > 1 ? (canvasW - 36 - nodeW) / (columnCount - 1) : 0;
  const byLevel = new Map<number, GraphNode[]>();
  for (const n of nodes) {
    const lv = level.get(n.id) ?? 0;
    const arr = byLevel.get(lv) ?? [];
    arr.push(n);
    byLevel.set(lv, arr);
  }
  let maxCount = 0;
  for (const arr of byLevel.values()) {
    arr.sort((a, b) => {
      if (a.is_focus !== b.is_focus) return a.is_focus ? -1 : 1;
      return kindRank(a) - kindRank(b) || (a.label ?? '').localeCompare(b.label ?? '');
    });
    maxCount = Math.max(maxCount, arr.length);
  }
  const needed = 48 + maxCount * (NODE_H + GAP_Y) + (maxCount > 0 ? 20 : 0);
  const height = Math.max(MIN_H, needed);
  const placed: LayoutNode[] = [];
  for (let i = 0; i < levels.length; i++) {
    const lv = levels[i];
    const arr = byLevel.get(lv) ?? [];
    const totalH = arr.length * NODE_H + Math.max(0, arr.length - 1) * GAP_Y;
    const startY = (height - totalH) / 2 + 4;
    arr.forEach((node, j) => {
      placed.push({
        node,
        x: 18 + i * xGap,
        y: startY + j * (NODE_H + GAP_Y),
        w: nodeW,
        h: NODE_H,
        level: lv,
      });
    });
  }
  return { nodes: placed, height, width: canvasW };
}

function edgePath(sp: LayoutNode, tp: LayoutNode): { d: string; lx: number; ly: number } {
  const sCy = sp.y + sp.h / 2;
  const tCy = tp.y + tp.h / 2;
  const sCx = sp.x + sp.w / 2;
  const tCx = tp.x + tp.w / 2;
  const leftward = tCx < sCx - 6;
  if (Math.abs(tCx - sCx) < 8 && Math.abs(tCy - sCy) > 8) {
    // 同列（多为回边 / 折叠边）：从右侧绕出
    const sx = sp.x + sp.w;
    const ex = tp.x + tp.w;
    const d = `M ${sx} ${sCy} C ${sx + 54} ${sCy}, ${ex + 54} ${tCy}, ${ex} ${tCy}`;
    return { d, lx: sx + 28, ly: (sCy + tCy) / 2 };
  }
  const startX = leftward ? sp.x : sp.x + sp.w;
  const endX = leftward ? tp.x + tp.w : tp.x;
  const dx = Math.max(30, Math.abs(endX - startX) * 0.46);
  const c1 = leftward ? startX - dx : startX + dx;
  const c2 = leftward ? endX + dx : endX - dx;
  return {
    d: `M ${startX} ${sCy} C ${c1} ${sCy}, ${c2} ${tCy}, ${endX} ${tCy}`,
    lx: (startX + endX) / 2,
    ly: (sCy + tCy) / 2 - 7,
  };
}

function PathRow({ path, nodes, onPick }: { path: GraphPath; nodes: Map<string, GraphNode>; onPick: (id: string) => void }) {
  const last = path.nodes[path.nodes.length - 1];
  const conds = Array.from(new Set(path.edges.flatMap((e) => e.condition ?? [])));
  const certs = Array.from(new Set(path.edges.map((e) => certaintyTone(e.certainty))));
  // 展示路径时折叠操作点节点：函数 → 目标函数 → …；操作条件仍保留在 meta 中。
  const chainNodes = path.nodes.filter((id, idx) => idx === 0 || idx === path.nodes.length - 1 || nodes.get(id)?.kind !== 'operation');
  const displayChain = chainNodes.length >= 2 ? chainNodes : path.nodes;
  const opLabels = path.nodes.map((id, idx) => ({ id, idx, node: nodes.get(id) })).filter((x) => x.node?.kind === 'operation' && x.idx !== 0 && x.idx !== path.nodes.length - 1);
  return (
    <li>
      <button type="button" className="graph-path" onClick={() => onPick(last)} title="点击定位到路径终点">
        <span className="graph-path__chain">
          {displayChain.map((id, i) => (
            <span key={`${id}-${i}`} className="graph-path__node">
              {i > 0 ? <span className="graph-path__arrow" aria-hidden="true">→</span> : null}
              <span className={cx(nodes.get(id)?.is_focus && 'is-focus')}>
                {(nodes.get(id)?.label ?? id.split(':').pop() ?? id).slice(0, 26)}
              </span>
            </span>
          ))}
        </span>
        {opLabels.length ? (
          <span className="graph-path__ops">
            {opLabels.map(({ node }) => `经由 ${truncate(node?.label ?? '操作点', 18)}`).join(' · ')}
          </span>
        ) : null}
        <span className="graph-path__meta">
          {conds.map((c) => <span key={c} className="graph-path__cond mono">{c}</span>)}
          {certs.map((c) => <span key={c} className={`graph-path__cert graph-path__cert--${c}`}>{CERTAINTY_LABEL[c] ?? c}</span>)}
        </span>
      </button>
    </li>
  );
}

export function GraphView({
  graph,
  loading,
  error,
  fallbackActive,
  focus,
  selectedNodeId,
  onSelectNode,
  onRefocus,
  onLocateNode,
  onRetry,
  depth,
}: GraphViewProps) {
  const [collapsedIds, setCollapsedIds] = useState<string[]>([]);
  const wrapRef = useRef<HTMLDivElement | null>(null);
  const [hoverEdge, setHoverEdge] = useState<string | null>(null);

  useEffect(() => {
    setCollapsedIds([]);
  }, [graph?.focus, focus]);

  const display = useMemo(() => {
    if (!graph) return { nodes: [], edges: [], collapsed: new Set<string>() };
    return collapseGraph(graph, collapsedIds);
  }, [graph, collapsedIds]);

  const displayGraph: GraphResponse = useMemo(() => ({
    focus: graph?.focus ?? focus,
    depth: graph?.depth ?? depth,
    nodes: display.nodes,
    edges: display.edges,
  }), [graph, display, focus, depth]);

  const layout = useMemo(() => computeLayout(displayGraph, focus), [displayGraph, focus]);
  const posMap = useMemo(() => new Map(layout.nodes.map((n) => [n.node.id, n])), [layout]);
  const nodeMap = useMemo(() => new Map((graph?.nodes ?? []).map((n) => [n.id, n])), [graph]);
  const displayNodeMap = useMemo(() => new Map(display.nodes.map((n) => [n.id, n])), [display]);

  const paths = useMemo(() => {
    if (!display.nodes.length) return [];
    const existing = (graph as GraphResponse & { paths?: GraphPath[] }).paths;
    if (!collapsedIds.length && Array.isArray(existing) && existing.length) {
      const ids = new Set(display.nodes.map((n) => n.id));
      const valid = existing.filter((p) => p.nodes.every((id) => ids.has(id)));
      if (valid.length) return valid;
    }
    return accessiblePaths(displayGraph, 10);
  }, [display, displayGraph, graph, collapsedIds]);

  const selectedNode = selectedNodeId ? displayNodeMap.get(selectedNodeId) ?? null : null;
  const activeId = selectedNodeId ?? focus;

  const neighbors = useMemo(() => {
    const set = new Set<string>();
    if (!activeId) return set;
    set.add(activeId);
    for (const e of display.edges) {
      if (e.source === activeId || e.target === activeId) {
        set.add(e.source);
        set.add(e.target);
      }
    }
    return set;
  }, [display.edges, activeId]);

  const groups: GraphGroup[] = graph?.groups ?? [];
  const toggleGroup = (id: string) => setCollapsedIds((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]));
  const selectedVisible = selectedNodeId && display.nodes.some((n) => n.id === selectedNodeId);

  if (loading && !graph) {
    return (
      <section className="graph-panel" aria-label="局部关系图" aria-busy="true">
        <div className="graph-panel__head">
          <div>
            <p className="kicker">LOCAL GRAPH / 关系图</p>
            <h2 className="graph-panel__title">正在沿关系查询局部图</h2>
          </div>
        </div>
        <div className="graph-skeleton" aria-hidden="true">
          <Skeleton width={138} height={36} />
          <Skeleton width={138} height={36} />
          <Skeleton width={138} height={36} />
          <Skeleton width={138} height={36} />
          <Skeleton width={138} height={36} />
        </div>
        <p className="graph-panel__loading-note"><RotateCcw size={13} className="spin" aria-hidden="true" /> 调用 GET /api/graph · 深度 {depth ?? 2} · 未闭合目标单列</p>
      </section>
    );
  }

  if (error && !graph) {
    return (
      <section className="graph-panel" aria-label="局部关系图">
        <div className="graph-panel__head">
          <div>
            <p className="kicker">LOCAL GRAPH / 关系图</p>
            <h2 className="graph-panel__title">关系图暂时无法载入</h2>
          </div>
        </div>
        <ErrorState
          compact
          title="局部关系图请求失败"
          message={error}
          details="已优先请求 /api/graph；若接口不可用，可重试或在页面顶部的入口/构建条件下重新选择焦点。"
          onRetry={onRetry}
        />
      </section>
    );
  }

  if (!graph || !display.nodes.length) {
    return (
      <section className="graph-panel" aria-label="局部关系图">
        <div className="graph-panel__head">
          <div>
            <p className="kicker">LOCAL GRAPH / 关系图</p>
            <h2 className="graph-panel__title">局部关系图</h2>
          </div>
        </div>
        <EmptyState
          compact
          icon={<Network size={22} />}
          title="还没有可展示的关系"
          description="在左侧选择一个函数或字段作为焦点。关系图先显示一跳/两跳邻域；未闭合目标会以独立未知节点出现，不补造目标。"
        />
      </section>
    );
  }

  const focusNode = nodeMap.get(focus) ?? nodeMap.get(graph.focus ?? '') ?? null;
  const edgeLabelLimit = 8;
  const labelEdges = display.edges
    .filter((e) => {
      const touchesFocus = e.source === focus || e.target === focus;
      const touchesSelected = selectedNodeId ? e.source === selectedNodeId || e.target === selectedNodeId : false;
      const hasMeaning = (e.condition?.length ?? 0) > 0 || String(e.type).toUpperCase() === 'MAPS_TO' || String(e.type).toUpperCase() === 'SIMILAR_TO' || certaintyTone(e.certainty) === 'unknown';
      return (touchesFocus || touchesSelected || (e.condition?.length ?? 0) > 0) && hasMeaning;
    })
    .slice(0, edgeLabelLimit);

  return (
    <section className="graph-panel" aria-label="局部关系图">
      <div className="graph-panel__head">
        <div>
          <div className="graph-panel__eyebrow">
            <span className="kicker">LOCAL GRAPH / 局部关系图</span>
            {fallbackActive ? <span className="graph-fallback-pill" title="GET /api/graph 不可用，已由快照的 operations 与 relations 在本地构造">本地回退构图</span> : null}
            {graph.truncated ? <span className="graph-truncated-pill">已截断</span> : null}
          </div>
          <h2 className="graph-panel__title">
            以 <span className="mono graph-panel__focus-name">{focusNode?.label ?? focus.split(':').pop()}</span> 为焦点的局部观察
          </h2>
        </div>
        <div className="graph-panel__head-meta">
          <span className="graph-stat"><b className="mono">{display.nodes.length}</b> 节点</span>
          <span className="graph-stat"><b className="mono">{display.edges.length}</b> 边</span>
          <span className="graph-stat">深度 <b className="mono">{graph.depth ?? depth ?? 2}</b></span>
          <Button size="sm" variant="ghost" icon={<RotateCcw size={13} />} onClick={onRetry}>刷新图</Button>
        </div>
      </div>

      <div className="graph-panel__grid">
        <div className="graph-canvas-wrap">
          <div className="graph-canvas" ref={wrapRef}>
            <svg
              viewBox={`0 0 ${layout.width} ${layout.height}`}
              className="graph-svg"
              role="img"
              aria-label={`以 ${focusNode?.label ?? focus} 为中心的局部关系图：${display.nodes.length} 个节点，${display.edges.length} 条边。下方提供同内容的可访问路径列表。`}
            >
              <defs>
                {[
                  ['proved', '#4A4B43'],
                  ['conditional', '#2748B8'],
                  ['observed', '#1E6B57'],
                  ['candidate', '#A9782A'],
                  ['unknown', '#8C8A7D'],
                  ['conflict', '#C8442A'],
                ].map(([tone, color]) => (
                  <marker key={tone} id={`g-arrow-${tone}`} viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse" markerUnits="userSpaceOnUse">
                    <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill={color} />
                  </marker>
                ))}
                <pattern id="g-hatch" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
                  <line x1="0" y1="0" x2="0" y2="6" stroke="#CFC8B7" strokeWidth="1" />
                </pattern>
              </defs>

              {/* 列背景轴：轻微的层级提示 */}
              {Array.from(new Set(layout.nodes.map((n) => n.level))).map((lv) => {
                const col = layout.nodes.find((n) => n.level === lv);
                if (!col) return null;
                return (
                  <line key={`axis-${lv}`} x1={col.x + col.w / 2} x2={col.x + col.w / 2} y1={22} y2={layout.height - 18} className="g-axis" aria-hidden="true" />
                );
              })}

              {/* 边 */}
              <g className="g-edges">
                {display.edges.map((e) => {
                  const sp = posMap.get(e.source);
                  const tp = posMap.get(e.target);
                  if (!sp || !tp) return null;
                  const { d, lx, ly } = edgePath(sp, tp);
                  const tone = certaintyTone(e.certainty);
                  const strong = e.source === activeId || e.target === activeId;
                  const dim = Boolean(selectedNodeId) && !strong;
                  const labelText = (e.condition ?? []).join(' ∧ ');
                  return (
                    <g
                      key={e.id}
                      className={cx('g-edge-group', strong && 'is-strong', dim && 'is-dim', hoverEdge === e.id && 'is-hover')}
                      onMouseEnter={() => setHoverEdge(e.id)}
                      onMouseLeave={() => setHoverEdge((cur) => (cur === e.id ? null : cur))}
                    >
                      <title>
                        {`${edgeTypeLabel(e.type)} · ${CERTAINTY_LABEL[tone] ?? tone}${(e.condition ?? []).length ? ` · 条件 ${(e.condition ?? []).join(' ∧ ')}` : ''}${e.label ? `\n${e.label}` : ''}`}
                      </title>
                      <path d={d} className={cx('g-edge', `g-edge--${tone}`)} markerEnd={`url(#g-arrow-${tone})`} />
                      <path d={d} className="g-edge__hit" />
                    </g>
                  );
                })}
              </g>

              {/* 边标签（仅焦点 / 选中节点的条件边） */}
              <g className="g-edge-labels" aria-hidden="true">
                {labelEdges.map((e) => {
                  const sp = posMap.get(e.source);
                  const tp = posMap.get(e.target);
                  if (!sp || !tp) return null;
                  const { lx, ly } = edgePath(sp, tp);
                  let text = (e.condition ?? []).join(' ∧ ');
                  if (!text) {
                    const t = String(e.type).toUpperCase();
                    text = t === 'MAPS_TO' ? '映射' : t === 'SIMILAR_TO' ? '相似' : certaintyTone(e.certainty) === 'unknown' ? '未知' : '';
                  }
                  if (!text) return null;
                  const textW = Math.min(120, text.length * 7 + 12);
                  return (
                    <g key={`label-${e.id}`} transform={`translate(${lx - textW / 2}, ${ly - 9})`} className="g-edge-label">
                      <rect width={textW} height={17} rx={1} fill="#F5F2EA" stroke="#D8D2C3" />
                      <text x={textW / 2} y={12} textAnchor="middle">{truncate(text, 15)}</text>
                    </g>
                  );
                })}
              </g>

              {/* 节点 */}
              <g className="g-nodes">
                {layout.nodes.map(({ node, x, y, w, h }) => {
                  const tone = isUnknownKind(node.kind) ? 'unknown' : node.kind === 'field' ? 'field' : node.kind === 'operation' ? 'operation' : node.kind === 'group' || node.kind === 'family' ? 'group' : 'function';
                  const isSelected = node.id === selectedNodeId;
                  const isFocus = node.id === focus || node.is_focus;
                  const dim = Boolean(selectedNodeId) && !neighbors.has(node.id) && !isFocus;
                  const label = truncate(node.label ?? node.id, w > 120 ? 17 : w > 112 ? 15 : 13);
                  return (
                    <g
                      key={node.id}
                      className={cx('g-node', `g-node--${tone}`, isFocus && 'is-focus', isSelected && 'is-selected', dim && 'is-dim')}
                      transform={`translate(${x}, ${y})`}
                      role="button"
                      tabIndex={0}
                      aria-label={`${node.label ?? node.id}，${kindLabel(node.kind)}${isFocus ? '，当前焦点' : ''}${isSelected ? '，已选中' : ''}。Enter 选择；双击设为焦点。`}
                      aria-pressed={isSelected}
                      onClick={() => onSelectNode(isSelected ? null : node)}
                      onDoubleClick={() => { if (!isUnknownKind(node.kind)) onRefocus(node); }}
                      onKeyDown={(ev) => {
                        if (ev.key === 'Enter' || ev.key === ' ') {
                          ev.preventDefault();
                          onSelectNode(isSelected ? null : node);
                        }
                      }}
                    >
                      <rect
                        className="g-node__box"
                        width={w}
                        height={h}
                        rx={2}
                        fill={tone === 'unknown' ? 'url(#g-hatch)' : tone === 'field' ? '#F0E7D2' : tone === 'operation' ? '#E9EDF8' : tone === 'group' ? '#EDE8DB' : '#FBF9F4'}
                      />
                      <circle cx={10} cy={h / 2} r={2.4} className={`g-node__dot g-node__dot--${tone}`} aria-hidden="true" />
                      <text x={18} y={15} className="g-node__label">{label}</text>
                      <text x={18} y={27} className="g-node__sub">{truncate(nodeSubtitle(node), w > 120 ? 20 : w > 112 ? 18 : 15)}</text>
                      {isFocus ? <path d={`M 0 0 L 8 0 L 0 8 Z`} className="g-node__corner" aria-hidden="true" /> : null}
                      {isSelected ? <rect x={-3.5} y={-3.5} width={w + 7} height={h + 7} rx={4} className="g-node__ring" aria-hidden="true" /> : null}
                    </g>
                  );
                })}
              </g>
            </svg>
          </div>
          <div className="graph-canvas__foot">
            <div className="graph-legend" aria-label="边线型图例">
              <span className="graph-legend__label">线型</span>
              <span><i className="legend-line legend-line--proved" aria-hidden="true" /> 已证</span>
              <span><i className="legend-line legend-line--conditional" aria-hidden="true" /> 条件成立</span>
              <span><i className="legend-line legend-line--observed" aria-hidden="true" /> 已观察</span>
              <span><i className="legend-line legend-line--candidate" aria-hidden="true" /> 候选</span>
              <span><i className="legend-line legend-line--unknown" aria-hidden="true" /> 未知 / 未闭合</span>
            </div>
            <div className="graph-legend" aria-label="节点图例">
              <span className="graph-legend__label">节点</span>
              <span><i className="legend-node legend-node--function" aria-hidden="true" /> 函数</span>
              <span><i className="legend-node legend-node--field" aria-hidden="true" /> 字段</span>
              <span><i className="legend-node legend-node--unknown" aria-hidden="true" /> 未知目标</span>
              <span><i className="legend-node legend-node--group" aria-hidden="true" /> 折叠组</span>
            </div>
          </div>
        </div>

        <aside className="graph-side">
          <div className="graph-side__block">
            <div className="graph-side__head">
              <h3 className="graph-side__title">可访问路径</h3>
              <span className="graph-side__count mono">{paths.length}</span>
            </div>
            <p className="graph-side__hint">从焦点出发的有向路径，最多 3 跳；条件与强度跟路径一起保留。点击路径定位到终点。</p>
            {paths.length ? (
              <ul className="graph-paths">
                {paths.map((p, i) => (
                  <PathRow key={i} path={p} nodes={displayNodeMap} onPick={(id) => onSelectNode(displayNodeMap.get(id) ?? null)} />
                ))}
              </ul>
            ) : (
              <p className="graph-side__empty">当前图中没有从焦点出发的可达路径。底下“未闭合 / 未知”节点仍可点击查看，不代表没有入边。</p>
            )}
          </div>

          {groups.length ? (
            <div className="graph-side__block">
              <div className="graph-side__head">
                <h3 className="graph-side__title">折叠组</h3>
                <span className="graph-side__count mono">{groups.length}</span>
              </div>
              <p className="graph-side__hint">结构族 / 环 / 相似组默认展开；折叠后组内边合并为组节点，避免高扇出遮挡。</p>
              <div className="graph-groups">
                {groups.map((g) => {
                  const active = collapsedIds.includes(g.id);
                  return (
                    <button
                      key={g.id}
                      type="button"
                      className={cx('graph-group-toggle', active && 'is-active')}
                      aria-pressed={active}
                      onClick={() => toggleGroup(g.id)}
                    >
                      <span className={cx('graph-group-toggle__box', active && 'is-active')} aria-hidden="true">{active ? '−' : '+'}</span>
                      <span className="graph-group-toggle__label">{g.label ?? g.id}</span>
                      <span className="graph-group-toggle__meta">{g.members?.length ?? 0} 个 · {active ? '已折叠' : '展开'}</span>
                    </button>
                  );
                })}
              </div>
            </div>
          ) : null}

          <div className="graph-side__block graph-side__block--selected">
            <div className="graph-side__head">
              <h3 className="graph-side__title">选中节点</h3>
              {selectedNode ? (
                <button type="button" className="graph-clear" onClick={() => onSelectNode(null)} aria-label="清除节点选择">
                  <X size={13} aria-hidden="true" /> 清除
                </button>
              ) : null}
            </div>
            {selectedVisible && selectedNode ? (
              <div className="graph-node-detail">
                <div className="graph-node-detail__name">
                  <span className={`graph-node-swatch graph-node-swatch--${selectedNode.kind ?? 'function'}`} aria-hidden="true" />
                  {selectedNode.label ?? selectedNode.id}
                  {selectedNode.is_focus || selectedNode.id === focus ? <span className="tag">焦点</span> : null}
                </div>
                <p className="graph-node-detail__meta">
                  {kindLabel(selectedNode.kind)}{selectedNode.language ? ` · ${selectedNode.language}` : ''}
                  {selectedNode.status ? ` · ${selectedNode.status}` : ''}
                  {selectedNode.strength ? ` · ${strengthMeta(selectedNode.strength).label}` : ''}
                </p>
                {selectedNode.badges?.length ? (
                  <div className="graph-node-detail__badges">
                    {selectedNode.badges.map((b) => <span key={b} className="tag">{b}</span>)}
                  </div>
                ) : null}
                {isUnknownKind(selectedNode.kind) ? (
                  <p className="graph-node-detail__note">未闭合目标：保持独立未知节点，不补造函数、位置或实现。可在操作点证据中查看缺口。</p>
                ) : null}
                <div className="graph-node-detail__actions">
                  {!isUnknownKind(selectedNode.kind) && selectedNode.id !== focus ? (
                    <Button size="sm" variant="primary" icon={<Focus size={13} />} onClick={() => onRefocus(selectedNode)}>
                      设为焦点
                    </Button>
                  ) : null}
                  {onLocateNode && !isUnknownKind(selectedNode.kind) ? (
                    <Button size="sm" variant="secondary" icon={<LocateFixed size={13} />} onClick={() => onLocateNode(selectedNode)}>
                      在代码中定位
                    </Button>
                  ) : null}
                </div>
                <p className="graph-node-detail__id mono" title={selectedNode.id}>{truncate(selectedNode.id, 46)}</p>
              </div>
            ) : (
              <div className="graph-side__empty graph-side__empty--selected">
                <ArrowUpRight size={15} aria-hidden="true" />
                <p>点击任意节点查看其身份、徽章与证据；双击函数节点可设为新焦点。键盘：Tab 聚焦节点后 Enter 选择。</p>
              </div>
            )}
          </div>
          {graph.note ? <p className="graph-note">{graph.note}</p> : null}
          {graph.truncated ? <p className="graph-note graph-note--warn">{graph.note ?? '节点数达到上限，图已截断；缩小深度或关闭部分关系后重试。'}</p> : null}
          <p className="graph-hint">提示：Enter 选择节点；双击或「设为焦点」重新构图。带虚线框的节点是未闭合目标，不补造实现。</p>
        </aside>
      </div>
    </section>
  );
}
