/**
 * CodeAtlas 内部契约（docs/INTERNAL_CONTRACT.md v1）的前端类型。
 * 所有字段均可容错读取：后端在兼容范围内新增/省略字段不应导致白屏。
 */

export type Strength = 'proved' | 'conditional' | 'observed' | 'candidate' | 'unknown' | 'conflict';
export type Certainty = Strength | 'possible';
export type TaskKind = 'M01' | 'M02' | 'M03' | 'M04' | 'M05' | 'M06';

export interface Span {
  start_line?: number | null;
  start_col?: number | null;
  end_line?: number | null;
  end_col?: number | null;
  start_offset?: number | null;
  end_offset?: number | null;
  address?: number | null;
  address_hex?: string | null;
  section?: string | null;
}

export interface Workspace {
  name?: string;
  root_name?: string;
  description?: string;
}

export interface SnapshotStats {
  files?: number;
  entities?: number;
  functions?: number;
  fields?: number;
  relations?: number;
  claims?: number;
  operations?: number;
  unknowns?: number;
  assembly_builds?: number;
  languages?: string[];
  model_requests?: number;
  candidate_names?: number;
  [key: string]: number | string[] | undefined;
}

export interface SourceFile {
  id: string;
  path: string;
  language?: string;
  role?: string;
  title?: string;
  lines?: number;
  hash?: string;
  size?: number;
  content?: string;
  build_ids?: string[];
  [key: string]: unknown;
}

export interface BuildFunction {
  name: string;
  entity_id?: string;
  entry_address?: number | null;
  entry_hex?: string | null;
}

export interface Build {
  id: string;
  label?: string;
  architecture?: string;
  optimization?: string;
  file_id?: string;
  listing_file_id?: string;
  object_hash?: string;
  object_hash_short?: string;
  source_file_id?: string;
  source_hash?: string;
  compiler?: string;
  flags?: string;
  section?: string;
  is_default?: boolean;
  functions?: BuildFunction[];
  [key: string]: unknown;
}

export interface Param {
  name?: string;
  kind?: string;
  type?: string;
  register?: string;
}

export interface EntityMetrics {
  cyclomatic?: number;
  branches?: number;
  calls?: number;
  external_calls?: number;
  reads?: number;
  writes?: number;
  unknowns?: number;
  lines?: number;
}

export interface Entity {
  id: string;
  kind: string;
  name: string;
  qualified_name?: string;
  path?: string;
  file_id?: string | null;
  language?: string | null;
  domain?: string | null;
  type?: string;
  owner_type?: string;
  owner_id?: string;
  span?: Span | null;
  signature?: string;
  params?: Param[];
  return_kind?: string;
  status?: string;
  result?: string | null;
  normal_return?: string | null;
  summary?: string;
  behavior_tags?: string[];
  structure_tags?: string[];
  metrics?: EntityMetrics;
  call_count?: number;
  caller_count?: number;
  is_entry_candidate?: boolean;
  build_id?: string | null;
  architecture?: string | null;
  optimization?: string | null;
  entry_address?: number | null;
  entry_hex?: string | null;
  fields?: string[];
  [key: string]: unknown;
}

export interface EntityRef {
  kind?: string;
  ref?: string;
  label?: string;
  span?: Span | null;
  entity_id?: string | null;
  location?: { path?: string; line?: number; col?: number } | null;
  [key: string]: unknown;
}

export interface EvidenceRef {
  kind?: string;
  ref?: string;
  label?: string;
  span?: Span | null;
  entity_id?: string | null;
  location?: { path?: string; line?: number; col?: number } | null;
  [key: string]: unknown;
}

export interface Claim {
  id: string;
  subject?: string;
  subject_type?: string;
  predicate?: string;
  predicate_label?: string;
  value?: string;
  summary?: string;
  strength?: Strength;
  quantifier?: string;
  coverage?: string;
  scope?: { entry?: string; domain?: string; preconditions?: string[]; [key: string]: unknown } | null;
  observables?: string[];
  basis?: string;
  evidence?: EvidenceRef[];
  assumptions?: string[];
  unknowns?: string[];
  counterexamples?: { inputs?: string; difference?: string; claim?: string }[];
  lifecycle?: string;
  derived_from?: string[];
  [key: string]: unknown;
}

export interface OperationTarget {
  entity_id?: string | null;
  name?: string;
  condition?: string[];
  certainty?: Certainty;
  [key: string]: unknown;
}

export interface RoleLabel {
  index?: number;
  label: string;
  annotation_ids?: string[];
}

export interface Operation {
  id: string;
  kind: string;
  entity_id?: string;
  function?: string;
  path?: string | null;
  file_id?: string | null;
  language?: string | null;
  span?: Span | null;
  line?: number | null;
  col?: number | null;
  label?: string;
  detail?: string;
  condition?: string[];
  strength?: Certainty;
  evidence_ids?: string[];
  callee_name?: string | null;
  callee_entity?: string | null;
  targets?: OperationTarget[];
  target_closure?: 'closed' | 'conditional' | 'open' | string;
  call_kind?: string;
  result?: string | null;
  effect?: boolean;
  args?: string[];
  param_map?: Record<string, string>;
  binding_scope?: Record<string, unknown> | null;
  address?: number | null;
  address_hex?: string | null;
  build_id?: string | null;
  location?: { key?: string; entity_id?: string } | null;
  field_entity?: string | null;
  value?: string | null;
  old_value?: string | null;
  new_value?: string | null;
  role_labels?: RoleLabel[];
  [key: string]: unknown;
}

export interface Relation {
  id: string;
  type: string;
  source: string;
  target: string;
  label?: string;
  certainty?: Certainty;
  span?: Span | null;
  condition?: string[];
  scope?: { entry?: string; build_id?: string | null; [key: string]: unknown } | null;
  qualifiers?: Record<string, unknown>;
  evidence_ids?: string[];
  [key: string]: unknown;
}

export interface FamilyMember {
  entity_id: string;
  name?: string;
  path?: string;
  line?: number;
  shared?: string[];
  differences?: string[];
}

export interface Family {
  id: string;
  title?: string;
  kind?: string;
  confidence?: string;
  rule?: string;
  shared_summary?: string;
  members?: FamilyMember[];
  notes?: string;
  [key: string]: unknown;
}

export interface SimilarPair {
  source: string;
  target: string;
  score?: number;
  dimensions?: Record<string, number>;
  shared?: string[];
  differences?: string[];
  [key: string]: unknown;
}

export interface Structure {
  families?: Family[];
  similar_pairs?: SimilarPair[];
  hubs?: {
    functions?: { entity_id: string; name?: string; in_degree?: number; out_degree?: number }[];
    fields?: { entity_id: string; name?: string; readers?: number; writers?: number }[];
  };
  [key: string]: unknown;
}

export interface Capability {
  id: string;
  title?: string;
  level?: string;
  supported?: string[];
  limitations?: string[];
  [key: string]: unknown;
}

export interface Diagnostic {
  severity?: string;
  code?: string;
  path?: string;
  line?: number;
  message?: string;
  [key: string]: unknown;
}

export interface RebuildInfo {
  mode?: string;
  duration_ms?: number;
  reused_functions?: number;
  analyzed_functions?: number;
  cache_hits?: number;
  [key: string]: unknown;
}

export interface AnnotationScope {
  type?: string;
  layout?: string;
  label?: string;
  [key: string]: unknown;
}

export interface Annotation {
  id: string;
  kind?: 'name' | 'role' | 'concept' | 'note' | string;
  target_id?: string;
  display_name?: string | null;
  display_name_zh?: string | null;
  aliases?: string[];
  scope?: AnnotationScope | string | null;
  note?: string;
  source?: string;
  confirmed?: boolean;
  evidence?: EvidenceRef[];
  task_id?: string | null;
  status?: 'active' | 'conflict' | 'revoked' | string;
  valid_from_seq?: number | null;
  revoked_at_seq?: number | null;
  created_at?: string;
  updated_at?: string | null;
  revoked_at?: string | null;
  [key: string]: unknown;
}

export interface EffectiveEntityLabel {
  display_name?: string | null;
  original_name?: string;
  kind?: string;
  source?: string;
  confirmed?: boolean;
  has_conflict?: boolean;
  display_name_zh?: string | null;
  aliases?: string[];
  annotation_ids?: string[];
  [key: string]: unknown;
}

export interface EffectiveOperationLabel {
  field_label?: string | null;
  role_labels?: RoleLabel[];
  annotation_ids?: string[];
  [key: string]: unknown;
}

export interface EffectiveLabels {
  entities?: Record<string, EffectiveEntityLabel>;
  operations?: Record<string, EffectiveOperationLabel>;
  [key: string]: unknown;
}

export interface Snapshot {
  schema_version?: number;
  id: string;
  seq?: number;
  label?: string;
  status?: string;
  is_current?: boolean;
  created_at?: string;
  published_at?: string;
  parent_id?: string | null;
  source_hash?: string;
  analysis_version?: string;
  rules_version?: string;
  workspace?: Workspace;
  stats?: SnapshotStats;
  files?: SourceFile[];
  builds?: Build[];
  entities?: Entity[];
  relations?: Relation[];
  operations?: Operation[];
  claims?: Claim[];
  structure?: Structure;
  capabilities?: Capability[];
  diagnostics?: Diagnostic[];
  rebuild?: RebuildInfo;
  annotations?: Annotation[];
  effective_labels?: EffectiveLabels;
  [key: string]: unknown;
}

export interface OwnershipEntityRef {
  id: string;
  name?: string;
  kind?: string;
  view_id?: string;
  group_id?: string;
  viewIds?: string[];
  direct_upper_count?: number;
  [key: string]: unknown;
}

export interface OwnershipEvidence {
  id: string;
  label?: string;
  paths?: string[];
  sources?: string[];
  views?: string[];
  count?: number;
  path_count?: number;
  shared?: boolean;
  view_shared?: boolean;
  cross_view_shared?: boolean;
  [key: string]: unknown;
}

export interface OwnershipNote {
  id: string;
  note: string;
  upper_id?: string | null;
  view_id?: string;
  context_scope?: string;
  evidence?: OwnershipEvidence[];
  [key: string]: unknown;
}

export interface OwnershipUpstreamPath {
  path_key: string;
  view_id?: string | null;
  node_ids?: string[];
  edge_ids?: string[];
  path_label?: string;
}

export interface OwnershipPath {
  view_id?: string | null;
  path_key: string;
  path_label: string;
  member_id?: string;
  from_id?: string | null;
  node_ids: string[];
  nodes: OwnershipEntityRef[];
  edge_ids: string[];
  direct_upper_id?: string | null;
  direct_upper?: OwnershipEntityRef | null;
  notes?: OwnershipNote[];
  note_evidence?: OwnershipEvidence[];
  all_evidence?: OwnershipEvidence[];
  evidence?: OwnershipEvidence[];
  supports?: unknown[];
  upstream_paths?: OwnershipUpstreamPath[];
  upstream_path_count?: number;
  [key: string]: unknown;
}

export interface OwnershipSummary {
  direct_upper_count?: number;
  path_count?: number;
  returned_path_count?: number;
  complete?: boolean;
  truncated?: boolean;
  depth_truncated?: boolean;
  truncation_reason?: string | null;
  continuation?: string | null;
  shared_note_count?: number;
  shared_evidence_count?: number;
  view_shared_evidence_count?: number;
  cross_view_shared_evidence_count?: number;
  shared_notes?: OwnershipNote[];
  shared_evidence?: OwnershipEvidence[];
  views?: string[];
  [key: string]: unknown;
}

export interface OwnershipView {
  id: string;
  title?: string;
  description?: string;
  manifests?: string[];
  [key: string]: unknown;
}

export interface OwnershipResponse {
  status: string;
  schema?: string;
  snapshot_id?: string;
  source_hash?: string;
  snapshot_seq?: number;
  snapshot_label?: string;
  member?: OwnershipEntityRef | null;
  member_id?: string;
  view_id?: string | null;
  views?: OwnershipView[];
  members?: OwnershipEntityRef[];
  direct_uppers?: Array<{ upper: OwnershipEntityRef; upper_id: string; view_id?: string; edges?: unknown[]; supports?: unknown[] }>;
  paths?: OwnershipPath[];
  notes?: OwnershipNote[];
  shared_notes?: OwnershipNote[];
  evidence?: OwnershipEvidence[];
  summary?: OwnershipSummary;
  note?: string;
  [key: string]: unknown;
}

export interface SnapshotSummary {
  id: string;
  seq?: number;
  label?: string;
  created_at?: string;
  parent_id?: string | null;
  is_current?: boolean;
  status?: string;
  stats?: SnapshotStats;
  rebuild?: RebuildInfo;
  [key: string]: unknown;
}

export interface EvidenceInput {
  ref?: string;
  kind?: string;
  label?: string;
  detail?: string;
  location?: string | { path?: string; line?: number } | null;
  entity_id?: string | null;
  [key: string]: unknown;
}

export interface TaskValidationSuggestion {
  kind?: string;
  display_name?: string;
  display_name_zh?: string;
  aliases?: string[];
  scope?: string;
  summary?: string;
  evidence_refs?: string[];
  alternatives?: string[];
  warnings?: string[];
  assertions?: { text?: string; claim?: string }[];
  [key: string]: unknown;
}

export interface TaskValidationAssertion {
  text?: string;
  claim?: string;
  verdict?: 'verified' | 'rejected' | 'unverified' | string;
  reason?: string;
  counterexample?: { inputs?: string; difference?: string } | null;
  [key: string]: unknown;
}

export interface TaskRejectedItem {
  item_type?: string;
  index?: number;
  reason?: string;
  detail?: string;
  item?: unknown;
  [key: string]: unknown;
}

export interface TaskValidation {
  status?: string;
  accepted_suggestions?: TaskValidationSuggestion[];
  accepted_annotations?: Partial<Annotation>[];
  rejected_items?: TaskRejectedItem[];
  assertions?: TaskValidationAssertion[];
  counterexamples?: { inputs?: string; difference?: string; claim?: string }[];
  warnings?: string[];
  summary?: string;
  raw_disposition?: string;
  task_id?: string;
  kind?: string;
  target_id?: string;
  error?: string;
  abstain_reason?: string | null;
  missing_evidence?: string[];
  [key: string]: unknown;
}

export interface Task {
  id?: string;
  task_id?: string;
  cache_key?: string;
  kind?: TaskKind | string;
  template_version?: string;
  title?: string;
  question?: string;
  target_id?: string;
  target_name?: string;
  target_kind?: string;
  scope?: Record<string, unknown>;
  status?: string;
  priority?: number | string;
  reason?: string;
  why?: string;
  summary?: string;
  evidence?: EvidenceInput[];
  evidence_ids?: string[];
  gaps?: string[];
  allowed_dispositions?: string[];
  template_title?: string;
  validation?: TaskValidation | null;
  annotation?: Annotation | null;
  response?: TaskValidation | null;
  result?: {
    validation?: TaskValidation;
    annotation?: Annotation | null;
    llm?: LlmSettings;
    disposition?: string | null;
    summary?: string;
    suggestions?: TaskValidationSuggestion[];
    abstain_reason?: string | null;
    missing_evidence?: string[];
    [key: string]: unknown;
  } | null;
  annotation_ids?: string[];
  disposition?: string | null;
  attempts?: number;
  model?: string | null;
  cache_hit?: boolean;
  snapshot_id?: string;
  why_model?: string;
  created_at?: string;
  updated_at?: string;
  [key: string]: unknown;
}

export interface LlmProviderInfo {
  id?: string;
  name?: string;
  label?: string;
  available?: boolean;
  reason?: string;
  configured?: boolean;
  [key: string]: unknown;
}

export interface BudgetInfo {
  limit?: number;
  max?: number;
  max_requests?: number;
  used?: number;
  used_requests?: number;
  requests?: number;
  remaining?: number;
  tokens?: number;
  tokens_in?: number;
  tokens_out?: number;
  [key: string]: unknown;
}

export interface LlmRequestLog {
  id?: string;
  at?: string;
  task_id?: string;
  kind?: string;
  provider?: string;
  model?: string;
  status?: string;
  tokens_in?: number;
  tokens_out?: number;
  duration_ms?: number;
  [key: string]: unknown;
}

export interface LlmSettings {
  provider?: string;
  model?: string | null;
  available_providers?: (string | LlmProviderInfo)[];
  remote_configured?: boolean;
  budget?: BudgetInfo | number | null;
  requests?: LlmRequestLog[];
  request_log?: LlmRequestLog[];
  log?: LlmRequestLog[];
  [key: string]: unknown;
}

export interface ObservationEvent {
  at?: number | string;
  kind?: string;
  label?: string;
  target?: string;
  address?: number;
  address_hex?: string;
  note?: string;
  [key: string]: unknown;
}

export interface Observation {
  id: string;
  run_id?: string;
  build_id?: string;
  entry?: string;
  target_name?: string | null;
  inputs?: Record<string, unknown> | string | null;
  events?: ObservationEvent[];
  note?: string;
  created_at?: string;
  observed_at?: string;
  is_demo?: boolean;
  snapshot_id?: string;
  [key: string]: unknown;
}

export interface ActivityItem {
  id: string;
  at?: string;
  kind?: string;
  title?: string;
  detail?: string;
  snapshot_id?: string | null;
  [key: string]: unknown;
}

export interface AcceptanceItem {
  id: string;
  title?: string;
  group?: string;
  status?: 'pass' | 'partial' | 'fail' | string;
  evidence?: string | string[] | Record<string, unknown> | null;
  detail?: string;
  [key: string]: unknown;
}

export interface Acceptance {
  items?: AcceptanceItem[];
  passed?: number;
  partial?: number;
  failed?: number;
  total?: number;
  [key: string]: unknown;
}

export interface AppInfo {
  name?: string;
  version?: string;
  [key: string]: unknown;
}

export interface Bootstrap {
  app?: AppInfo;
  snapshots?: SnapshotSummary[];
  current_snapshot_id?: string | null;
  snapshot?: Snapshot | null;
  annotations?: Annotation[];
  all_annotations?: Annotation[];
  tasks?: Task[];
  llm?: LlmSettings;
  observations?: Observation[];
  activity?: ActivityItem[];
  acceptance?: Acceptance | null;
  [key: string]: unknown;
}

/* ---------- 搜索 ---------- */

export interface SearchLocation {
  path?: string;
  line?: number | null;
  col?: number | null;
  end_line?: number | null;
  end_col?: number | null;
  address?: number | null;
  address_hex?: string | null;
  label?: string;
  [key: string]: unknown;
}

export interface SearchEvidence {
  kind?: string;
  ref?: string;
  label?: string;
  location?: { path?: string; line?: number; col?: number; address_hex?: string } | null;
  [key: string]: unknown;
}

export interface SearchResult {
  id: string;
  kind?: string;
  entity_id?: string | null;
  operation_id?: string | null;
  claim_id?: string | null;
  title?: string;
  original_name?: string | null;
  display_name?: string | null;
  location?: SearchLocation | null;
  behavior?: string;
  strength?: Strength | string;
  strength_label?: string;
  evidence?: SearchEvidence[];
  gaps?: string[];
  tags?: string[];
  score?: number;
  matched_by?: string[];
  reason?: string;
  highlight?: { location?: string; line?: number } | null;
  /** 部分后端实现可能附带的筛选维度 */
  entry?: string | null;
  build_id?: string | null;
  scope?: Record<string, unknown> | null;
  conditions?: string[];
  claims?: string[];
  name_status?: string;
  target?: string | null;
  target_entity_id?: string | null;
  [key: string]: unknown;
}

export interface SearchGroup {
  id: string;
  title?: string;
  results?: string[];
  [key: string]: unknown;
}

export interface SearchParsed {
  intent?: string;
  terms?: string[];
  filters?: Record<string, unknown>;
  explanation?: string;
  [key: string]: unknown;
}

export interface SearchResponse {
  query: string;
  parsed?: SearchParsed;
  groups?: SearchGroup[];
  results?: SearchResult[];
  total?: number;
  coverage?: { scope?: string; note?: string; truncated?: boolean; [key: string]: unknown } | null;
  suggestions?: string[];
  [key: string]: unknown;
}

/* ---------- 关系图 ---------- */

export interface GraphNode {
  id: string;
  label?: string;
  original_name?: string | null;
  kind?: string;
  language?: string | null;
  status?: string | null;
  strength?: string | null;
  badges?: string[];
  is_focus?: boolean;
  [key: string]: unknown;
}

export interface GraphEdge {
  id: string;
  type?: string;
  source: string;
  target: string;
  label?: string;
  certainty?: Certainty | string;
  condition?: string[];
  scope?: Record<string, unknown> | null;
  [key: string]: unknown;
}

export interface GraphGroup {
  id: string;
  label?: string;
  kind?: string;
  members?: string[];
  entry?: string;
  exit?: string;
  [key: string]: unknown;
}

export interface GraphResponse {
  focus?: string;
  depth?: number;
  nodes?: GraphNode[];
  edges?: GraphEdge[];
  groups?: GraphGroup[];
  truncated?: boolean;
  note?: string;
  [key: string]: unknown;
}

/* ---------- API 错误 ---------- */

export interface ApiErrorShape {
  error?: {
    code?: string;
    message?: string;
    details?: Record<string, unknown> | null;
  };
  [key: string]: unknown;
}

export interface AnnotationCreateInput {
  target_id: string;
  display_name: string;
  display_name_zh?: string;
  aliases?: string[];
  scope?: AnnotationScope | string | null;
  note?: string;
  evidence_refs?: string[];
  source?: string;
  allow_conflict?: boolean;
}

export interface AnnotationCreateResponse {
  annotation: Annotation;
  effective_labels?: EffectiveLabels;
  conflicts?: Annotation[];
  warnings?: string[];
  [key: string]: unknown;
}

export interface RevokeResponse {
  revoked_id?: string;
  affected_entities?: string[];
  affected_operations?: string[];
  effective_labels?: EffectiveLabels;
  [key: string]: unknown;
}
