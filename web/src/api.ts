/**
 * Minimal typed API helper definitions for CodeAtlas Web endpoints
 * (`/api/index/*`, `/api/query`, `/api/ownership`, `/api/rebuild`).
 */

export async function fetchJson<T>(path: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(path, {
    headers: { Accept: 'application/json', ...(init?.headers ?? {}) },
    ...init,
  });
  const data = await resp.json();
  if (!resp.ok) {
    throw new Error(data?.error?.message ?? `HTTP ${resp.status}`);
  }
  return data as T;
}

export function getIndexStatus(snapshotId?: string) {
  const qs = snapshotId ? `?snapshot_id=${encodeURIComponent(snapshotId)}` : '';
  return fetchJson(`/api/index/status${qs}`);
}

export function getOwnership(params: { snapshotId?: string; memberId?: string; viewId?: string } = {}) {
  const sp = new URLSearchParams();
  if (params.snapshotId) sp.set('snapshot_id', params.snapshotId);
  if (params.memberId) sp.set('member_id', params.memberId);
  if (params.viewId) sp.set('view_id', params.viewId);
  const qs = sp.toString();
  return fetchJson(`/api/ownership${qs ? `?${qs}` : ''}`);
}
