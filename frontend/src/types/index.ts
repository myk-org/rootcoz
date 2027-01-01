/* ------------------------------------------------------------------ */
/*  TypeScript types for API response shapes.                          */
/*                                                                     */
/*  The backend returns untyped dicts (not Pydantic response models),  */
/*  so auto-generation from the OpenAPI schema is not possible.        */
/*  These types ARE the contract definition for the frontend.          */
/*                                                                     */
/*  When modifying backend response shapes, update the corresponding   */
/*  types here. If the backend adds typed response models in the       */
/*  future, switch to auto-generated types (e.g. openapi-typescript).  */
/* ------------------------------------------------------------------ */

/** Shared status union matching the backend contract. */
export type AnalysisStatus = 'waiting' | 'pending' | 'running' | 'completed' | 'failed' | 'aborted'

/** Repository configuration entry used by analysis_repos, fix_target_repos, and legacy additional_repos. */
export interface RepoEntry {
  name?: string
  url: string
  ref?: string
}

// -- Auth -----------------------------------------------------------

export interface AuthUser {
  username: string
  role: string
  is_admin: boolean
  /** Effective reports access (true for admins; otherwise the stored DB flag). */
  can_view_reports: boolean
  can_use_server_providers: boolean
  can_use_free_providers: boolean
}

export interface UserIdentitySummary {
  provider: string
  display_name?: string
  email: string | null
  created_at: string
}

export interface AdminUser {
  username: string
  role: string
  status: 'active' | 'pending' | 'rejected'
  created_at: string
  last_seen: string | null
  /** Stored DB flag for reports access (orthogonal to role; admins ignore this). */
  can_view_reports: boolean
  can_use_server_providers: boolean
  /** Locked after too many consecutive failed logins; only an admin unlock clears it. */
  locked: boolean
  locked_at: string | null
  /** Admin-disabled: cannot log in until re-enabled; data stays intact. */
  disabled: boolean
  failed_login_count: number
  /** Linked SSO sign-in methods for this account (empty when API-key/password only). */
  identities?: UserIdentitySummary[]
  /** True when at least one linked identity may be unlinked (more than one linked). */
  identities_unlinkable?: boolean
  /** Whether the account has a local API key (false for keyless proxy accounts). */
  has_api_key?: boolean
}

/** GET /api/admin/users — one window of accounts plus the count of the whole match. */
export interface AdminUsersResponse {
  users: AdminUser[]
  total: number
  limit: number
  offset: number
}

export interface CreateUserRequest {
  username: string
  role: string
  can_view_reports?: boolean
  can_use_server_providers?: boolean
}

export interface CreateUserResponse {
  username: string
  api_key: string
  role: string
  /** Effective reports access (always true for admin role). */
  can_view_reports: boolean
}

export interface RotateKeyResponse {
  username: string
  new_api_key: string
}

export interface ChangeRoleResponse {
  username: string
  role: string
  api_key?: string
}

// -- Analysis domain ------------------------------------------------

export interface JiraMatch {
  key: string
  summary: string
  status: string
  priority: string
  url: string
  score: number
}

export interface ProductBugReport {
  title: string
  severity: string
  component: string
  description: string
  evidence: string
  /** Tracker-neutral search terms: they drive both the Jira and the GitHub search. */
  jira_search_keywords: string[]
  jira_matches: JiraMatch[]
  /** Already-filed GitHub issues. Absent on results stored before #501. */
  github_matches?: SimilarIssue[]
}

export interface CodeFix {
  file: string
  line: string
  change: string
  original_code?: string | null
  suggested_code?: string | null
}

export interface AnalysisDetail {
  /** Absent on legacy plain-text analyses stored before v2 (#397). */
  classification?: string
  pattern: string
  affected_tests: string[]
  details: string
  artifacts_evidence: string
  code_fix?: CodeFix
  product_bug_report?: ProductBugReport
}

export interface PeerRound {
  round: number
  ai_provider: string
  ai_model: string
  role: 'orchestrator' | 'peer'
  classification: string
  pattern: string
  details: string
  agrees_with_orchestrator: boolean | null
  /** Sanitized failure cause when this participant contributed no usable review. */
  error?: string | null
  /** Sanitized transient mid-turn warning on a turn that still produced a review. */
  warning?: string | null
  token_usage?: TokenUsageEntry | null
}

export interface PeerDebate {
  /** One debate execution; new on re-analysis. Absent on legacy results. */
  debate_id?: string
  consensus_reached: boolean
  rounds_used: number
  max_rounds: number
  ai_configs: AiConfig[]
  rounds: PeerRound[]
}

export interface SupersededBy {
  ai_provider: string
  ai_model: string
  timestamp: string
}

export interface PreviousAnalysis extends AnalysisDetail {
  _superseded_by?: SupersededBy | null
}

export interface FailureAnalysis {
  id: string
  test_name: string
  error: string
  /** Fallback display text when the source reported no message (backend `display_error`). */
  stack_trace?: string
  analysis: AnalysisDetail
  /** Why this failure has no real analysis (e.g. the AI answered without a
   *  classification). Explanatory only: an empty effective classification is
   *  what marks the row incomplete, so a reviewer override still completes it. */
  analysis_error?: string
  /** Anchor signature (frozen pre-v2 rules), stable for the life of the row. */
  error_signature: string
  /** Current-rules signature; absent on failures stored before those rules. */
  error_signature_v2?: string
  token_usage?: TokenUsageSummary | null
  /** Set when this failure was re-analyzed; `token_usage` then holds that attempt. */
  usage_attempt?: string
  peer_debate?: PeerDebate | null
  previous_analysis?: AnalysisDetail | null
  previous_analyses?: PreviousAnalysis[] | null
  reanalysis_status?: 'running' | 'failed' | null
  reanalysis_error?: string | null
  reanalyzed_with?: { ai_provider: string; ai_model: string } | null
}

export interface ChildJobAnalysis {
  id: string
  job_name: string
  build_number: number
  build_url?: string | null
  jenkins_url: string | null
  summary: string | null
  failures: FailureAnalysis[]
  failed_children: ChildJobAnalysis[]
  note: string | null
  all_groups_failed?: boolean
  passed_count?: number
  skipped_count?: number
  failed_count?: number
}

export interface CrossFailurePattern {
  pattern: string
  affected_tests: string[]
  suggested_root_cause: string
}

/** What one tracker's duplicate search did. A missing record means "not
 *  recorded" (results written before #501, or an analysis that failed before
 *  enrichment) — never "searched and found nothing". */
export interface TrackerSearch {
  /** True only when at least one search request actually succeeded, so
   *  `searched: true, candidates: 0` = looked and found none. */
  searched: boolean
  /** Why it did not search, why it searched partially, or ''. */
  reason: string
  /** What was searched: GitHub repository URLs, or [jira_project_key]. */
  scope: string[]
  keyword_sets: number
  candidates: number
  matches: number
}

export interface AnalysisResult {
  job_id: string
  job_name: string
  display_name?: string
  build_number: number | string
  build_id?: string
  build_url?: string | null
  jenkins_url: string | null
  status: AnalysisStatus
  summary: string
  ai_provider: string
  ai_model: string
  ai_thinking_level?: string
  failures: FailureAnalysis[]
  child_job_analyses: ChildJobAnalysis[]
  token_usage?: TokenUsageSummary
  error?: string
  source_warnings?: string[]
  cross_failure_patterns?: CrossFailurePattern[]
  failed_analysis_groups?: number
  progress_log?: Array<{ phase: string; timestamp: number; repos?: string[]; repo?: string; url?: string; ref?: string; reason?: string; state?: 'cloning' | 'cloned' | 'failed' | 'cancelled' }>
  cloning_repos?: string[]
  progress_phase?: string
  request_params?: {
    ai_provider: string
    ai_model: string
    ai_thinking_level?: string
    peer_ai_configs?: AiConfig[]
    peer_analysis_max_rounds?: number
    tests_repo_url?: string
    tests_repo_ref?: string
    issue_repo_url?: string
    pr_prompt?: string
    analysis_repos?: RepoEntry[]
    fix_target_repos?: RepoEntry[]
    fix_target_include_analysis_repos?: boolean
    additional_repos?: RepoEntry[]
    [key: string]: unknown
  }
  passed_count?: number
  skipped_count?: number
  failed_count?: number
  analysis_state?: 'submitted' | 'analyzed'
  analyzed_by?: string
  analyzed_at?: string
  /** Failures whose effective classification is empty (a reviewer override
   *  counts, so an override clears the failure from this total). */
  incomplete_count?: number
  /** Per-tracker duplicate search record. Optional: older results predate it. */
  tracker_search?: { jira: TrackerSearch; github: TrackerSearch }
  /** Per-job user and system tags (e.g. 're-analyze', submitter, custom tags). */
  tags?: string[]
  /** Optional WaiverDB waiver metadata attached to this job. */
  waiver?: WaiverConfig | null
}

// -- Dashboard ------------------------------------------------------

export type UserRole = 'viewer' | 'reviewer' | 'operator' | 'admin'

export interface DashboardJob {
  job_id: string
  build_url?: string | null
  jenkins_url: string | null
  status: AnalysisStatus
  created_at: string
  completed_at?: string | null
  analysis_started_at?: string | null
  reviewed_count: number
  comment_count: number
  job_name?: string
  display_name?: string
  build_number?: number
  build_id?: string
  failure_count?: number
  child_job_count?: number
  summary?: string
  error?: string
  tags?: string[]
  submitted_by?: string
  analyzed_by?: string
  passed_count?: number
  skipped_count?: number
  failed_count?: number
  analysis_state?: 'submitted' | 'analyzed'
  /** Failures with no usable classification. */
  incomplete_count?: number
}

export interface TestEntry {
  test_name: string
  duration: number
  status: 'passed' | 'skipped' | 'failed'
}

export interface TestEntriesResponse {
  entries: TestEntry[]
  total: number
  offset: number
  limit: number
  has_more: boolean
}

// -- Comments & Reviews ---------------------------------------------

export interface Comment {
  id: number
  job_id: string
  test_name: string
  child_job_name: string
  child_build_number: number
  comment: string
  username: string
  created_at: string
}

export interface ReviewState {
  reviewed: boolean
  username: string
  updated_at: string
  /** Immutable first-review moment (UTC ISO-8601); null before #566 rows. */
  reviewed_at?: string | null
}

export interface CommentsAndReviews {
  comments: Comment[]
  reviews: Record<string, ReviewState>
}

// -- Bug creation ---------------------------------------------------

export interface SimilarIssue {
  number: number | null
  key: string
  title: string
  url: string
  status: string
}

export interface PreviewIssueResponse {
  title: string
  body: string
  similar_issues: SimilarIssue[]
}

export interface IssueAttachmentUpload {
  filename: string
  data_b64: string
}

export type IssueAttachmentAvailabilityReason =
  | 'available'
  | 'public_base_url_required'
  | 'tracker_disabled'
  | 'browser_chat_unsupported'

export interface IssueAttachmentSurfaceCapability {
  available: boolean
  reason: IssueAttachmentAvailabilityReason
}

export interface IssueAttachmentsCapability {
  max_files: number
  max_file_bytes: number
  max_total_bytes: number
  max_run_bytes: number
  max_owner_bytes: number
  types: string[]
  report_github: IssueAttachmentSurfaceCapability
  report_gitlab?: IssueAttachmentSurfaceCapability
  report_jira: IssueAttachmentSurfaceCapability
  feedback: IssueAttachmentSurfaceCapability
  chat_ui: IssueAttachmentSurfaceCapability
  direct_chat: IssueAttachmentSurfaceCapability
}

export type IssueAttachmentDelivery =
  | 'hosted'
  | 'native_and_hosted'
  | 'fallback_only'
  | 'native_outcome_unknown'

export type IssueAttachmentDeliveryReason =
  | 'hosted'
  | 'native_attached'
  | 'native_refused'
  | 'native_unreachable'
  | 'native_outcome_unknown'
  | 'invalid_issue_key'

export interface IssueAttachmentFileSummary {
  filename: string
  id: string
  delivery: IssueAttachmentDelivery
  reason: IssueAttachmentDeliveryReason
}

export interface IssueAttachmentSummary {
  count: number
  types: string[]
  native_attached: number
  linked: number
  failed_count: number
  files: IssueAttachmentFileSummary[]
}

export interface CreateIssueResponse {
  url: string
  key: string
  number?: number | null
  title: string
  comment_id: number
  attachments?: IssueAttachmentSummary | null
}

// -- History --------------------------------------------------------

export interface FailureHistoryEntry {
  id: number
  job_id: string
  job_name: string
  build_number: number
  build_id?: string
  test_name: string
  error_message: string
  error_signature: string
  classification: string
  child_job_name: string
  child_build_number: number
  analyzed_at: string
}

export interface TestHistory {
  total_runs: number
  failures: number
  passes: number | null
  skipped?: number
  failure_rate: number | null
  first_seen: string | null
  last_seen: string | null
  last_classification: string
  classifications: Record<string, number>
  recent_runs: Array<{
    job_id: string
    job_name: string
    build_number: number
    build_id?: string
    classification: string
    analyzed_at: string
    child_job_name: string
    child_build_number: number
    error_message: string
  }>
  comments: Array<{ comment: string; username: string; created_at: string }>
  consecutive_failures: number
  note?: string
}

// -- Grouping -------------------------------------------------------

export interface GroupedFailure {
  signature: string
  tests: FailureAnalysis[]
  count: number
  id: string
}

// -- AI Config ------------------------------------------------------

export interface AiConfig {
  ai_provider: string
  ai_model: string
  thinking_level?: string
}

/** Model entry returned by GET /api/ai-models */
export interface AiModel {
  id: string
  name: string
  provider: string
  /** Catalog metadata only (e.g. `api` | `snapshot`); not sent on analyze.
   *  `snapshot` means the ID came from a bundled fallback catalog, not a live listing. */
  source?: string
  credential_sources?: Array<'user' | 'server'>
  verified?: boolean
  /** Admin-declared free pair — usable via server credentials with the
   *  free-providers grant even without the full server grant. */
  free?: boolean
  /** Whether the model supports configurable thinking/reasoning effort. */
  reasoning?: boolean
  /** False when the sidecar refuses to open a session for this id (a listed
   *  but undeclared model carries no token limits). Absent for unflagged
   *  providers, where nothing is claimed either way. */
  session_supported?: boolean
  /** Why a session cannot start; only ever set with `session_supported: false`. */
  session_unsupported_reason?: string
}

/** Response shape from GET /api/ai-models (no provider filter) */
export interface ProviderStatus {
  has_api_key?: boolean
  modelListingSupported?: boolean
  model_count?: number
}

export interface AiModelsResponse {
  providers: Record<string, AiModel[]>
  provider_status?: Record<string, ProviderStatus>
}

// -- Result wrapper (from GET /results/{jobId}) ---------------------

export interface TrackedInEntry {
  id: number
  tracked_in_url: string
  tracked_in_type: string
  tracked_in_by: string
}

/** Present only while the job waits for a free analysis slot (#544). */
export interface AnalysisQueue {
  /** 1-based place in the queue. */
  position: number
  running: number
  limit: number
  message: string
}

export interface ResultResponse {
  job_id: string
  graft_estimated_tokens_saved?: number
  build_url?: string | null
  jenkins_url: string | null
  status: AnalysisStatus
  error?: string
  result: AnalysisResult | null
  created_at: string
  completed_at?: string | null
  analysis_started_at?: string | null
  base_url: string | null
  result_url: string | null
  reanalyzed_from_job_id?: string
  /** IDs of re-analyses of this job, in enqueue order. */
  reanalyzed_to_job_ids?: string[]
  origin_job_name?: string
  /** Present only while this job waits for a free analysis slot. */
  queue?: AnalysisQueue
  /** Per-test tracked-in links (composite key → list of links). */
  tracked_in?: Record<string, TrackedInEntry[]>
  /** Effective metadata (per-analysis first, job_metadata fallback). */
  metadata?: JobMetadata | null
  /** Child job metadata keyed by child job_name. */
  child_metadata?: Record<string, JobMetadata>
  /** Optional WaiverDB waiver metadata attached to this job. */
  waiver?: WaiverConfig | null
  capabilities?: {
    github_issues_enabled: boolean
    gitlab_issues_enabled?: boolean
    llm_assisted_fix_enabled?: boolean
    gitlab_url?: string
    jira_issues_enabled: boolean
    issue_attachments: IssueAttachmentsCapability
    server_github_token?: boolean
    server_gitlab_token?: boolean
    server_jira_token?: boolean
    server_jira_email?: boolean
    server_jira_project_key?: string
    reportportal?: boolean
    reportportal_project?: string
    datadog?: boolean
    /** Available exporter plugins (`GET /api/exporters` entries, job-scoped). */
    exporters?: ExporterInfo[]
    feedback_enabled?: boolean
    greenwave_default_waiver_comment?: string
    ai_system_username?: string
    public_base_url?: string
  }
}

export type Capabilities = NonNullable<ResultResponse['capabilities']>

// -- Exporters ------------------------------------------------------

/** Entry of `GET /api/exporters` — also embedded in result `capabilities.exporters`. */
export interface ExporterInfo {
  name: string
  display_name: string
  enabled: boolean
  /** Escape hatch for the unreviewed-failure push gate. Absent on older
   *  servers — read as false so the gate stays on (matches backend default). */
  allow_unreviewed_push?: boolean
}

/** Generic POST /results/{job_id}/push/{plugin} response. */
export interface ExporterPushResult {
  success: boolean
  message: string
  pushed?: number
  skipped?: number
  waived?: number
  unmatched?: string[]
  errors?: string[]
  launch_id?: number | null
  details?: {
    waiver_ids?: number[]
    testcases?: string[]
    waived_testcases?: string[]
    failed_testcases?: string[]
    [key: string]: unknown
  }
}

// -- WaiverDB metadata ----------------------------------------------

export interface WaiverConfig {
  subject_type: string
  subject_identifier: string
  product_version: string
  testcases: string[]
}

export interface GreenwaveTestcaseStatus {
  testcase: string
  waived: boolean
  waiver_id: number | null
  username: string | null
  timestamp: string | null
  comment: string | null
}

export interface GreenwaveStatusResponse {
  job_id: string
  subject_type: string
  subject_identifier: string
  product_version: string
  testcases: GreenwaveTestcaseStatus[]
}

// -- Report Portal --------------------------------------------------

export interface ReportPortalPushResult {
  pushed: number
  /** Tests pushed under the TO INVESTIGATE fallback (they had no
   *  classification to map) — pushed, not skipped. Older servers omit it. */
  defaulted?: string[]
  /** Tests that were not pushed at all. */
  unmatched: string[]
  errors: string[]
  launch_id: number | null
}

// -- Datadog -------------------------------------------------------

/** Response of `POST /results/{jobId}/push/datadog` (generic exporter push). */
export interface DatadogPushResult {
  success: boolean
  message: string
  pushed: number
  total: number
  errors: string[]
  skipped: number
  /** Gauge series emitted by the metrics scoreboard push (older servers omit it). */
  series?: number
  /** Set when the events landed but the metric scoreboard push failed. */
  series_error?: string | null
}

// -- Comment enrichment ---------------------------------------------

export interface CommentEnrichment {
  type: 'github_pr' | 'github_issue' | 'jira'
  key: string
  status: string
}

// -- Token Usage ----------------------------------------------------

export interface TokenUsageEntry {
  provider: string
  model: string
  call_type: string
  credential_source?: 'user' | 'server' | 'unknown'
  input_tokens: number
  output_tokens: number
  cache_read_tokens: number
  cache_write_tokens: number
  total_tokens: number
  cost_usd: number | null
  duration_ms: number | null
  /** Whether the AI call succeeded. Null = legacy row, outcome unknown. */
  success?: boolean | null
  /** The recorded cost covers only some turns, so it is a lower bound. */
  cost_partial?: boolean
}

export interface TokenUsageSummary {
  credential_source?: 'user' | 'server' | 'mixed' | 'unknown'
  /** True when any recorded call's cost is a lower bound (some turn had no price). */
  cost_partial?: boolean
  total_input_tokens: number
  total_output_tokens: number
  total_cache_read_tokens: number
  total_cache_write_tokens: number
  total_tokens: number
  /** Floor of the total spend: unpriced calls count as $0, so a figure is
   *  always present. `cost_partial` says whether calls were excluded. */
  total_cost_usd: number | null
  total_duration_ms: number
  total_calls: number
  calls: TokenUsageEntry[]
}

export interface TokenUsagePeriod {
  calls: number
  /** Calls with a recorded price; below `calls` means `cost_usd` is a lower bound. */
  priced_calls: number
  /** True when some recorded call's cost covers only some turns. */
  cost_partial: boolean
  tokens: number
  input_tokens: number
  output_tokens: number
  cache_read_tokens?: number
  cache_write_tokens?: number
  cache_hit_pct?: number
  /** Null when any call has an unknown price — unavailable, never zero. */
  cost_usd: number | null
}

export interface TokenUsageDashboard {
  today: TokenUsagePeriod
  this_week: TokenUsagePeriod
  this_month: TokenUsagePeriod
  top_models: { model: string; calls: number; priced_calls: number; cost_partial: boolean; cost_usd: number | null }[]
  top_jobs: {
    job_id: string
    job_name?: string
    build_number?: number
    build_id?: string
    calls: number
    priced_calls: number
    cost_partial: boolean
    cost_usd: number | null
    cache_hit_pct?: number
    share_pct?: number
  }[]
}

export interface TokenUsageRecord {
  id: string
  job_id: string
  created_at: string
  ai_provider: string
  ai_model: string
  call_type: string
  credential_source?: 'user' | 'server' | 'unknown'
  input_tokens: number
  output_tokens: number
  cache_read_tokens: number
  cache_write_tokens: number
  total_tokens: number
  cost_usd: number | null
  duration_ms: number | null
  prompt_chars: number
  response_chars: number
}

// -- Job Metadata ---------------------------------------------------

export interface JobMetadata {
  job_name: string
  team: string | null
  tier: string | null
  version: string | null
  labels: string[]
}

export interface FilterMetadataOptionsResponse {
  teams: string[]
  tiers: string[]
  versions: string[]
  labels: string[]
}

export interface TagFacetOption {
  label: string
  tags: string[]
}

export interface TagFacet {
  id: string
  name: string
  options: TagFacetOption[]
}

export interface FilterFacetOption extends TagFacetOption {
  count: number
  missing_tags: string[]
}

export interface FilterFacet {
  id: string
  name: string
  options: FilterFacetOption[]
}

export interface FilterFacetsResponse {
  facets: FilterFacet[]
}

export interface DashboardJobWithMetadata extends DashboardJob {
  metadata?: JobMetadata | null
}

// -- Feedback -----------------------------------------------------

export interface FeedbackRequest {
  description: string
  console_errors: string[]
  failed_api_calls: { status: number; endpoint: string; error: string }[]
  page_state: { url?: string; active_filters?: string; report_id?: string }
  user_agent: string
  /** Optional per-request override; omitted = server default. */
  ai_provider?: string
  ai_model?: string
}

export interface FeedbackPreviewResponse {
  title: string
  body: string
  labels: string[]
  /** Server-RESOLVED pair used for the preview (never a raw client value). */
  ai_provider: string
  ai_model: string
  /** False when the non-AI fallback template was used instead. */
  ai_generated: boolean
}

export interface FeedbackCreateRequest {
  title: string
  body: string
  labels: string[]
  attachments?: IssueAttachmentUpload[]
}

export interface FeedbackCreateResponse {
  issue_url: string
  issue_number: number
  title: string
  attachments?: IssueAttachmentSummary | null
}

/** Dynamic option source keys accepted by GET /api/admin/settings rows. */
export type ServerSettingOptionSource = 'exporters' | 'providers' | 'users' | 'backup_destinations'

export interface DbBackupDestinationInfo {
  name: string
  display_name: string
  settings_fields: string[]
  configured: boolean
  config_error: string | null
}

export interface DbBackupEntry {
  filename: string
  size_bytes: number
  created_at: string
  destination: string
}

export interface DbBackupFilesResponse {
  destination: string
  configured: boolean
  config_error: string | null
  backups: DbBackupEntry[]
  total_count: number
  total_bytes: number
}

export interface DbBackupProbeResult {
  ok: boolean
  destination: string
  detail: string
  writable: boolean
  stored_count: number | null
  stored_bytes: number | null
}

export interface DbBackupRunResult {
  status: 'success' | 'failure' | 'skipped'
  trigger: 'scheduled' | 'manual'
  destination: string
  started_at: string
  finished_at: string
  duration_seconds: number
  filename: string | null
  size_bytes: number | null
  sha256: string | null
  pruned_filenames: string[]
  pruned_count: number
  stored_count: number | null
  stored_bytes: number | null
  error: string | null
  error_reason: string | null
}

export interface DbBackupStatus {
  enabled: boolean
  destination: string
  destination_display_name: string
  destination_configured: boolean
  destination_config_error: string | null
  schedule_mode: string
  interval_minutes: number
  interval_hours: number
  interval_days: number
  schedule_weekday: string
  schedule_time: string
  retention_count: number
  io_timeout_seconds: number
  next_run_at: string | null
  in_progress: boolean
  last_run_at: string | null
  last_scheduled_run_at: string | null
  last_success_at: string | null
  last_status: string | null
  last_trigger: string | null
  last_destination: string | null
  last_filename: string | null
  last_size_bytes: number | null
  last_duration_seconds: number | null
  last_error: string | null
  last_error_reason: string | null
  consecutive_failures: number
  total_failures: number
  stored_count: number | null
  stored_bytes: number | null
  alert_firing: boolean
  recent_runs?: Array<{
    id: number
    trigger: string
    destination: string
    status: string
    started_at: string
    finished_at: string
    duration_seconds: number
    filename: string | null
    size_bytes: number | null
    pruned_count: number
    error: string | null
    error_reason: string | null
  }>
}

/** Admin setting row returned by GET /api/admin/settings. */
export interface ServerSetting {
  key: string
  /** Human name for the row title (E2E-F27) — the machine key is secondary. */
  label: string
  env_var: string
  value: string
  default: string
  description: string
  type: 'string' | 'boolean' | 'integer'
  min?: number
  max?: number
  category: string
  sensitive: boolean
  /** Whether a value is stored at all (#379 E2E-F31). Older servers omit it. */
  is_set?: boolean
  restart_required: boolean
  source: 'default' | 'env' | 'db'
  updated_by: string
  updated_at: string
  has_env_var?: boolean
  env_var_value?: string
  // Enumerated-setting contract (#379): a fixed set of choices, or the name
  // of the set only another endpoint knows.
  options?: string[] | null
  options_source?: ServerSettingOptionSource | null
  multiple?: boolean
  allow_custom?: boolean
  /** True when the string setting edits as a multiline textarea (backend SettingSpec(multiline=True)). */
  multiline?: boolean
  jira_verified_method?: string
  server_only?: boolean
  derived?: boolean
  persistable?: boolean
  /** Canonical tab order index from the backend settings registry (#663). */
  category_order?: number
  /** Logical setting group from the backend registry (e.g. 'transcripts'). */
  group?: string
  /** Optional inline hint text from the backend registry. */
  hint?: string
  /** Value -> warning text map for non-obvious values (e.g. '0' waits forever). */
  value_traps?: Record<string, string>
  /**
   * Render only while the controlling setting holds one of these values
   * (#585, e.g. the Jira fields by `jira_auth_mode`). Older servers omit it,
   * so a missing field means "always visible".
   */
  visible_when?: { key: string; in: string[] }
  /**
   * Which SSO provider owns this row, when one does. Sent by the server from the
   * provider registry (`settings_fields`), so a provider this UI has never heard
   * of still reaches its own section — the frontend must not enumerate providers.
   */
  section?: string
  /** Display name for that section (the provider's own label). */
  section_label?: string
  /** Kept on API metadata for backward compatibility; the UI uses it only to mark SSO-provider sub-tabs (Auth & Security) for status badges. */
  section_collapsible?: boolean
}

/** Non-sensitive server settings returned by GET /api/default-server-settings. */
export interface DefaultServerSettings {
  // AI configuration
  ai_provider: string
  ai_model: string
  ai_thinking_level?: string
  free_models_max_thinking_level?: string
  ai_call_timeout: number
  // Source repositories
  tests_repo_url: string
  tests_repo_ref: string
  analysis_repos?: RepoEntry[]
  fix_target_repos?: RepoEntry[]
  fix_target_include_analysis_repos?: boolean
  additional_repos?: RepoEntry[]
  // Peer analysis
  peer_ai_configs: { ai_provider: string; ai_model: string; thinking_level?: string }[]
  peer_analysis_max_rounds: number
  // Jira
  enable_jira: boolean | null
  jira_enabled: boolean
  jira_url: string
  jira_project_key: string
  // Jenkins
  jenkins_url: string
  jenkins_ssl_verify: boolean
  jenkins_timeout: number
  jenkins_artifacts_max_size_mb: number
  get_job_artifacts: boolean
  wait_for_completion: boolean
  poll_interval_minutes: number
  max_wait_minutes: number
  // Prow
  prow_url: string
  gcs_bucket: string
}

/**
 * Shared shape of one GET /api/admin/server-status probe block.
 *
 * Every probe block carries its own `available` flag and a `reason` when it
 * could not read what it needs — those blocks must render as "not visible",
 * never as zeroes that look healthy.
 */
export interface ServerStatusProbeBlock {
  available: boolean
  reason?: string
}

/** The `disk` block: filesystem usage plus the pieces under the data dir. */
export interface ServerStatusDisk extends ServerStatusProbeBlock {
  used_bytes?: number
  capacity_bytes?: number
  used_ratio?: number | null
  filesystem_note?: string
  database_bytes?: number | null
  transcripts_bytes?: number | null
  /** Top-level `*.jsonl` files — the sidecar's pruning scope; null if unknown. */
  transcripts_files?: number | null
  /** Age of the oldest counted file; null when there are none or it is unknown. */
  transcripts_oldest_age_seconds?: number | null
  logs_bytes?: number | null
}

// -- Chat & Support Chat (#752) -----------------------------------

export interface ChatMessage {
  id: number
  job_id: string
  /** `system` rows are written by the server (an issue preview), never by a model. */
  role: 'user' | 'assistant' | 'system'
  content: string
  username: string
  ai_provider: string
  ai_model: string
  status: string
  created_at: string
}

export interface SupportChatConfig {
  enabled: boolean
  allow_writes: boolean
  provider: string
  model: string
  thinking_level?: string
  configured: boolean
}

export type SupportChatProposalStatus = 'pending' | 'applied' | 'cancelled' | 'expired'

export interface SupportChatProposal {
  id: string
  assistant_message_id: number | null
  setting_key: string
  setting_label?: string
  action: 'set' | 'reset'
  current_value: string | null
  current_source: string
  proposed_value: string | null
  restart_required: boolean
  value_trap: string
  reason: string
  status: SupportChatProposalStatus
  created_at: string
  expires_at: string
  resolved_at: string | null
}

export interface SupportChatHistoryPayload {
  messages: ChatMessage[]
  total?: number
  proposals: SupportChatProposal[]
  active_session_version: string
  active_session?: { ai_provider: string; ai_model: string; credential_source: string; thinking_level?: string } | null
  processing: boolean
  config: SupportChatConfig
}
