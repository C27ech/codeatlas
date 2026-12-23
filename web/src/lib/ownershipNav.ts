/**
 * Stable navigation state for multi-path ownership.
 *
 * Persisted entries are scoped to a snapshot, view and member. A path is
 * identified by its ordered relation ids (never by display names). When a
 * newer snapshot is loaded, state is revalidated against the new path set:
 * same edge sequence => restored (renamed groups keep selection); removed
 * edge => that entry alone is dropped; unrelated entries remain.
 */
import type { OwnershipPath } from '../types';

export const OWNERSHIP_NAV_STORAGE_PREFIX = 'codeatlas.ownership.nav.v1';

export interface StoredPathRef {
  path_key: string;
  edge_ids: string[];
}

export interface StoredOwnershipNav {
  version: 1;
  snapshot_id?: string;
  source_hash?: string;
  member_id: string;
  view_id: string | null;
  selection?: StoredPathRef & { node_id?: string | null };
  expanded?: StoredPathRef[];
}

export interface ReconcileResult {
  selectedPathKey: string | null;
  selectedNodeId: string | null;
  expandedPathKeys: string[];
  dropped: number;
}

export function ownershipNavStorageKey(memberId: string, viewId: string | null): string {
  return `${OWNERSHIP_NAV_STORAGE_PREFIX}:${memberId}:${viewId || '*'}`;
}

function sameEdges(a: unknown, b: unknown): boolean {
  if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    if (String(a[i]) !== String(b[i])) return false;
  }
  return true;
}

function findPath(paths: OwnershipPath[], ref: StoredPathRef | undefined): OwnershipPath | null {
  if (!ref) return null;
  const byKey = paths.find((p) => p.path_key === ref.path_key);
  if (byKey) return byKey;
  // Stable machine identity across display-name changes / rebuilt snapshots:
  // the ordered relation-id sequence (same view is implied by the path set).
  return paths.find((p) => sameEdges(p.edge_ids, ref.edge_ids)) || null;
}

export function reconcileOwnershipNav(stored: StoredOwnershipNav | null, paths: OwnershipPath[]): ReconcileResult {
  let dropped = 0;
  let selectedPathKey: string | null = null;
  let selectedNodeId: string | null = null;
  const expandedPathKeys: string[] = [];
  if (stored) {
    const sel = findPath(paths, stored.selection);
    if (sel) {
      selectedPathKey = sel.path_key;
      selectedNodeId = stored.selection?.node_id && sel.node_ids.includes(stored.selection.node_id)
        ? stored.selection.node_id
        : sel.node_ids[sel.node_ids.length - 1] ?? null;
    } else if (stored.selection) {
      dropped += 1;
    }
    const seen = new Set<string>();
    for (const item of stored.expanded || []) {
      const p = findPath(paths, item);
      if (p) {
        if (!seen.has(p.path_key)) expandedPathKeys.push(p.path_key);
        seen.add(p.path_key);
      } else {
        dropped += 1;
      }
    }
  }
  return { selectedPathKey, selectedNodeId, expandedPathKeys, dropped };
}

export function readStoredOwnershipNav(storage: Storage | null | undefined, memberId: string,
                                      viewId: string | null): StoredOwnershipNav | null {
  if (!storage || !memberId) return null;
  try {
    const raw = storage.getItem(ownershipNavStorageKey(memberId, viewId));
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<StoredOwnershipNav>;
    if (!parsed || parsed.version !== 1 || parsed.member_id !== memberId) return null;
    return parsed as StoredOwnershipNav;
  } catch {
    return null;
  }
}

export function writeStoredOwnershipNav(storage: Storage | null | undefined, value: StoredOwnershipNav): void {
  if (!storage) return;
  try {
    storage.setItem(ownershipNavStorageKey(value.member_id, value.view_id), JSON.stringify(value));
  } catch {
    // Storage may be unavailable/private; navigation still works in memory.
  }
}

export function makeStoredOwnershipNav(opts: {
  snapshotId?: string;
  sourceHash?: string;
  memberId: string;
  viewId: string | null;
  selectedPath?: OwnershipPath | null;
  selectedNodeId?: string | null;
  expandedPaths?: OwnershipPath[];
}): StoredOwnershipNav {
  const sel = opts.selectedPath;
  return {
    version: 1,
    snapshot_id: opts.snapshotId,
    source_hash: opts.sourceHash,
    member_id: opts.memberId,
    view_id: opts.viewId,
    selection: sel ? { path_key: sel.path_key, edge_ids: sel.edge_ids, node_id: opts.selectedNodeId ?? null } : undefined,
    expanded: (opts.expandedPaths || []).map((p) => ({ path_key: p.path_key, edge_ids: p.edge_ids })),
  };
}
