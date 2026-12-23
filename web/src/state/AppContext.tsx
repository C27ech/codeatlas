import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import { ApiError, activateSnapshot as apiActivate, getBootstrap, isAbortError } from '../api';
import { viewBootstrap, type BootstrapView } from '../lib/adapters';
import type { Bootstrap } from '../types';
import { useToast } from './ToastContext';

const VIEW_STORAGE_KEY = 'codeatlas:viewed-snapshot';

interface AppContextValue {
  bootstrap: Bootstrap | null;
  view: BootstrapView | null;
  loading: boolean;
  refreshing: boolean;
  error: ApiError | null;
  viewedSnapshotId: string | null;
  lastUpdatedAt: number | null;
  refresh: (opts?: { silent?: boolean; snapshotId?: string | null }) => Promise<void>;
  viewSnapshot: (snapshotId: string) => Promise<void>;
  returnToCurrent: () => Promise<void>;
  activate: (snapshotId: string) => Promise<void>;
  reportError: (title: string, error: unknown) => void;
  reload: () => Promise<void>;
}

const AppContext = createContext<AppContextValue | null>(null);

function readStoredSnapshot(): string | null {
  try {
    return window.sessionStorage.getItem(VIEW_STORAGE_KEY);
  } catch {
    return null;
  }
}

function writeStoredSnapshot(id: string | null): void {
  try {
    if (id) window.sessionStorage.setItem(VIEW_STORAGE_KEY, id);
    else window.sessionStorage.removeItem(VIEW_STORAGE_KEY);
  } catch {
    /* sessionStorage 不可用时忽略 */
  }
}

export function AppProvider({ children }: { children: ReactNode }) {
  const { pushToast } = useToast();
  const [bootstrap, setBootstrap] = useState<Bootstrap | null>(null);
  const [viewedSnapshotId, setViewedSnapshotId] = useState<string | null>(() => readStoredSnapshot());
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const [lastUpdatedAt, setLastUpdatedAt] = useState<number | null>(null);
  const requestSeq = useRef(0);
  const abortRef = useRef<AbortController | null>(null);
  const viewedRef = useRef<string | null>(viewedSnapshotId);
  viewedRef.current = viewedSnapshotId;

  const load = useCallback(async (snapshotId: string | null, opts: { silent?: boolean; initial?: boolean } = {}) => {
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    requestSeq.current += 1;
    const seq = requestSeq.current;
    if (opts.initial) setLoading(true);
    else if (opts.silent) setRefreshing(true);
    try {
      const data = await getBootstrap(snapshotId, controller.signal);
      if (seq !== requestSeq.current) return;
      const actualViewed = data.current_snapshot_id && data.snapshot && data.snapshot.id !== data.current_snapshot_id ? data.snapshot.id : null;
      setBootstrap(data);
      setViewedSnapshotId(actualViewed);
      viewedRef.current = actualViewed;
      writeStoredSnapshot(actualViewed);
      setError(null);
      setLastUpdatedAt(Date.now());
    } catch (err) {
      if (isAbortError(err)) return;
      if (seq !== requestSeq.current) return;
      const apiErr = err instanceof ApiError ? err : new ApiError(0, 'unknown_error', err instanceof Error ? err.message : '加载失败');
      if (opts.initial || !bootstrap) {
        setError(apiErr);
      } else {
        pushToast({ tone: 'error', title: '刷新数据失败', description: apiErr.message });
      }
    } finally {
      if (seq === requestSeq.current) {
        setLoading(false);
        setRefreshing(false);
      }
    }
  }, [bootstrap, pushToast]);

  useEffect(() => {
    void load(readStoredSnapshot(), { initial: true });
    return () => abortRef.current?.abort();
    // 仅在挂载时加载；后续由显式 refresh / viewSnapshot 驱动
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const refresh = useCallback(async (opts: { silent?: boolean; snapshotId?: string | null } = {}) => {
    const target = opts.snapshotId !== undefined ? opts.snapshotId : viewedRef.current;
    await load(target, { silent: opts.silent ?? true });
  }, [load]);

  const viewSnapshot = useCallback(async (snapshotId: string) => {
    await load(snapshotId, { silent: false });
    window.scrollTo({ top: 0, behavior: 'smooth' });
  }, [load]);

  const returnToCurrent = useCallback(async () => {
    await load(null, { silent: false });
  }, [load]);

  const activate = useCallback(async (snapshotId: string) => {
    await apiActivate(snapshotId);
    await load(null, { silent: false });
    pushToast({ tone: 'success', title: '当前快照已切换', description: `快照指针已指向 ${snapshotId}；其他版本仍保留可回滚。` });
  }, [load, pushToast]);

  const reportError = useCallback((title: string, err: unknown) => {
    pushToast({ tone: 'error', title, description: err instanceof Error ? err.message : String(err) });
  }, [pushToast]);

  const value = useMemo<AppContextValue>(() => ({
    bootstrap,
    view: bootstrap ? viewBootstrap(bootstrap) : null,
    loading,
    refreshing,
    error,
    viewedSnapshotId,
    lastUpdatedAt,
    refresh,
    viewSnapshot,
    returnToCurrent,
    activate,
    reportError,
    reload: () => load(viewedRef.current, { initial: !bootstrap }),
  }), [bootstrap, loading, refreshing, error, viewedSnapshotId, lastUpdatedAt, refresh, viewSnapshot, returnToCurrent, activate, reportError, load]);

  return <AppContext.Provider value={value}>{children}</AppContext.Provider>;
}

export function useApp(): AppContextValue {
  const ctx = useContext(AppContext);
  if (!ctx) throw new Error('useApp 必须在 AppProvider 内使用');
  return ctx;
}
