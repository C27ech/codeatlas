/**
 * CodeAtlas API 客户端。
 * 默认：同源相对路径 `/api/*`（生产由 Python 后端提供静态页面与 API）。
 * Mock：仅当编译期显式设置 VITE_USE_MOCK=1 时启用，位于 ./mock/mockApi；
 *       生产构建默认不包含 mock 分支，也不会改变真实 API 行为。
 */
import type {
  Acceptance,
  ActivityItem,
  Annotation,
  AnnotationCreateInput,
  AnnotationCreateResponse,
  Bootstrap,
  GraphResponse,
  LlmSettings,
  Observation,
  OwnershipResponse,
  RevokeResponse,
  SearchResponse,
  Snapshot,
  SnapshotSummary,
  Task,
  TaskValidation,
} from './types';

const API_BASE = (import.meta.env.VITE_API_BASE ?? '').replace(/\/+$/, '');
export const USE_MOCK = import.meta.env.VITE_USE_MOCK === '1';

export class ApiError extends Error {
  status: number;
  code: string;
  details: Record<string, unknown> | null;
  constructor(status: number, code: string, message: string, details: Record<string, unknown> | null = null) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

export function isAbortError(error: unknown): boolean {
  return Boolean(error && typeof error === 'object' && (error as { name?: string }).name === 'AbortError');
}

export function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  if (error instanceof Error) return error.message;
  return '发生未知错误，请稍后重试。';
}

function buildQuery(params: Record<string, string | number | boolean | null | undefined>): string {
  const sp = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value == null || value === '') continue;
    sp.set(key, String(value));
  }
  const qs = sp.toString();
  return qs ? `?${qs}` : '';
}

async function request<T>(method: 'GET' | 'POST' | 'DELETE', path: string, options: { body?: unknown; signal?: AbortSignal } = {}): Promise<T> {
  if (USE_MOCK) {
    const mod = await import('./mock/mockApi');
    try {
      return await mod.mockRequest<T>(method, path, options.body);
    } catch (error) {
      if (error instanceof mod.MockHttpError) {
        throw new ApiError(error.status, error.code, error.message, error.details);
      }
      throw error;
    }
  }
  let response: Response;
  try {
    response = await fetch(`${API_BASE}${path}`, {
      method,
      headers: {
        Accept: 'application/json',
        ...(options.body !== undefined ? { 'Content-Type': 'application/json' } : {}),
      },
      body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
      signal: options.signal,
      credentials: 'same-origin',
      cache: 'no-store',
    });
  } catch (error) {
    if (isAbortError(error)) throw error;
    throw new ApiError(0, 'network_error', '无法连接 CodeAtlas 分析服务。请确认后端已在 127.0.0.1:8765 启动，然后重试。', { path });
  }
  const text = await response.text();
  let payload: unknown = null;
  try {
    payload = text ? JSON.parse(text) : null;
  } catch {
    payload = null;
  }
  if (!response.ok) {
    const err = (payload as { error?: { code?: string; message?: string; details?: Record<string, unknown> | null } } | null)?.error;
    if (err) {
      throw new ApiError(response.status, err.code ?? 'http_error', err.message ?? `请求失败（HTTP ${response.status}）`, err.details ?? null);
    }
    throw new ApiError(
      response.status,
      'http_error',
      response.status === 404
        ? `接口不存在：${method} ${path}（请确认后端版本与前端一致）`
        : `分析服务返回了非 JSON 响应（HTTP ${response.status}）`,
      { path },
    );
  }
  if (payload == null) {
    throw new ApiError(response.status, 'empty_response', '分析服务返回了空响应。', { path });
  }
  return payload as T;
}

/* --------------------------- 读取 --------------------------- */

export function getHealth(signal?: AbortSignal): Promise<{ status?: string; name?: string; version?: string }> {
  return request('GET', '/api/health', { signal });
}

export function getBootstrap(snapshotId?: string | null, signal?: AbortSignal): Promise<Bootstrap> {
  return request('GET', `/api/bootstrap${buildQuery({ snapshot_id: snapshotId ?? undefined })}`, { signal });
}

export function getSnapshots(signal?: AbortSignal): Promise<{ snapshots: SnapshotSummary[]; current_snapshot_id: string | null }> {
  return request('GET', '/api/snapshots', { signal });
}

export interface SearchParams {
  q: string;
  snapshotId?: string | null;
  limit?: number;
  kind?: string;
  entry?: string;
  build?: string;
  architecture?: string;
  optimization?: string;
  strength?: string;
  language?: string;
  signal?: AbortSignal;
}

export function searchSnapshot(params: SearchParams): Promise<SearchResponse> {
  const { signal, ...rest } = params;
  return request('GET', `/api/search${buildQuery({
    q: rest.q,
    snapshot_id: rest.snapshotId ?? undefined,
    limit: rest.limit ?? 20,
    kind: rest.kind || undefined,
    entry: rest.entry || undefined,
    build: rest.build || undefined,
    architecture: rest.architecture || undefined,
    optimization: rest.optimization || undefined,
    strength: rest.strength || undefined,
    language: rest.language || undefined,
  })}`, { signal });
}

export interface GraphParams {
  focus: string;
  snapshotId?: string | null;
  depth?: number;
  entry?: string | null;
  relations?: string[] | null;
  build?: string | null;
  signal?: AbortSignal;
}

export function getGraph(params: GraphParams): Promise<GraphResponse> {
  const { signal, ...rest } = params;
  return request('GET', `/api/graph${buildQuery({
    focus: rest.focus,
    snapshot_id: rest.snapshotId ?? undefined,
    depth: rest.depth ?? 2,
    entry: rest.entry || undefined,
    build: rest.build || undefined,
    relations: rest.relations?.length ? rest.relations.join(',') : undefined,
  })}`, { signal });
}

export interface OwnershipParams {
  snapshotId?: string | null;
  memberId?: string | null;
  viewId?: string | null;
  fromId?: string | null;
  excludedEdgeIds?: string[] | null;
  signal?: AbortSignal;
}

export function getOwnership(params: OwnershipParams = {}): Promise<OwnershipResponse> {
  const { signal, ...rest } = params;
  return request('GET', `/api/ownership${buildQuery({
    snapshot_id: rest.snapshotId ?? undefined,
    member_id: rest.memberId || undefined,
    view_id: rest.viewId || undefined,
    from_id: rest.fromId || undefined,
    excluded_edge_ids: rest.excludedEdgeIds?.length ? rest.excludedEdgeIds.join(',') : undefined,
  })}`, { signal });
}

export function getTasks(snapshotId?: string | null, signal?: AbortSignal): Promise<{ tasks: Task[] }> {
  return request('GET', `/api/tasks${buildQuery({ snapshot_id: snapshotId ?? undefined })}`, { signal });
}

export function getLlmSettings(signal?: AbortSignal): Promise<LlmSettings> {
  return request('GET', '/api/settings/llm', { signal });
}

export function getObservations(snapshotId?: string | null, signal?: AbortSignal): Promise<{ observations: Observation[] }> {
  return request('GET', `/api/observations${buildQuery({ snapshot_id: snapshotId ?? undefined })}`, { signal });
}

export function getAcceptance(snapshotId?: string | null, signal?: AbortSignal): Promise<Acceptance> {
  return request('GET', `/api/acceptance${buildQuery({ snapshot_id: snapshotId ?? undefined })}`, { signal });
}

export function getActivity(limit = 30, signal?: AbortSignal): Promise<{ activity: ActivityItem[] }> {
  return request('GET', `/api/activity${buildQuery({ limit })}`, { signal });
}

/* --------------------------- 批注 --------------------------- */

export function createAnnotation(input: AnnotationCreateInput): Promise<AnnotationCreateResponse> {
  return request('POST', '/api/annotations', { body: input });
}

export function revokeAnnotation(id: string): Promise<RevokeResponse> {
  return request('POST', `/api/annotations/${encodeURIComponent(id)}/revoke`, { body: {} });
}

export function confirmAnnotation(id: string): Promise<{ annotation?: Annotation; effective_labels?: unknown }> {
  return request('POST', `/api/annotations/${encodeURIComponent(id)}/confirm`, { body: {} });
}

/* --------------------------- 任务与模型 --------------------------- */

export function planTasks(mode: 'health' | 'all' = 'health'): Promise<{ tasks: Task[]; created: number }> {
  return request('POST', '/api/tasks/plan', { body: { mode } });
}

export interface TaskRunResponse {
  task: Task;
  task_id?: string;
  annotations?: Annotation[];
  annotation?: Annotation | null;
  validation?: TaskValidation;
  llm?: Record<string, unknown>;
  budget?: Record<string, unknown>;
}

export function runTask(id: string): Promise<TaskRunResponse> {
  return request('POST', `/api/tasks/${encodeURIComponent(id)}/run`, { body: {} });
}

export function runTasks(max = 3): Promise<{ tasks: Task[]; results: (TaskRunResponse & { task_id?: string })[]; budget?: Record<string, unknown>; skipped?: string[] }> {
  return request('POST', '/api/tasks/run', { body: { max } });
}

export function dismissTask(id: string): Promise<{ task: Task }> {
  return request('POST', `/api/tasks/${encodeURIComponent(id)}/dismiss`, { body: {} });
}

export function setLlmSettings(input: { provider: string; model?: string; max_requests?: number }): Promise<LlmSettings> {
  return request('POST', '/api/settings/llm', { body: input });
}

/* --------------------------- 快照与观察 --------------------------- */

export function rebuildSnapshot(mode: 'incremental' | 'full', label?: string): Promise<{ snapshot_id: string; snapshot: Snapshot; current_snapshot_id: string }> {
  return request('POST', '/api/rebuild', { body: { mode, label: label?.trim() || undefined } });
}

export function activateSnapshot(id: string): Promise<{ current_snapshot_id: string }> {
  return request('POST', `/api/snapshots/${encodeURIComponent(id)}/activate`, { body: {} });
}

export interface ObservationInput {
  run_id?: string;
  build_id: string;
  entry: string;
  target_name?: string;
  inputs?: Record<string, unknown>;
  events?: { kind?: string; address?: number; address_hex?: string; target?: string; note?: string }[];
  note?: string;
}

export function addObservation(input: ObservationInput): Promise<{ observation: Observation }> {
  return request('POST', '/api/observations', { body: input });
}

export function deleteObservation(id: string): Promise<{ deleted: string }> {
  return request('DELETE', `/api/observations/${encodeURIComponent(id)}`);
}
