export type RunBackendStatus =
  | "queued"
  | "running"
  | "awaiting_continue"
  | "cancelling"
  | "cancelled"
  | "succeeded"
  | "failed";

export type RunDisplayStatus = "Running" | "Succeeded" | "Failed" | string;

export type RunLifecycle = "active" | "archived" | "all";

export function isRunPollingActive(status: string): boolean {
  return ["queued", "running", "cancelling"].includes(status);
}

export type RunStageId =
  | "enrichment"
  | "screening"
  | "shortlisting"
  | "ranking"
  | "cv-analysis"
  | "cv-generation";

export type RunStageStatus =
  | "pending"
  | "running"
  | "succeeded"
  | "warning"
  | "partial"
  | "failed"
  | "cancelled"
  | "skipped";

export type JobStageStatus =
  | "pending"
  | "passed"
  | "rejected"
  | "blocked"
  | "skipped"
  | "failed"
  | "review_required"
  | "not_validated"
  | "pdf_failed"
  | "generated"
  | string;

export type ResultBucket = "passed" | "rejected" | null;

export type ScoreStatus = "valid" | "unscored" | "invalid";

export interface RunCapabilities {
  inspect: boolean;
  cancel: boolean;
  archive: boolean;
  unarchive: boolean;
  delete: boolean;
  export: boolean;
}

export interface DebugBundleAvailability {
  run_id: string;
  status: "available" | "not_ready" | "unavailable";
  reason?: string | null;
  action?: string | null;
}

export interface RunCounts {
  total: number;
  passed: number;
  rejected: number;
  skipped: number;
  cvs_generated: number;
}

export interface RunProgress {
  completed: number;
  total: number;
}

export interface RunErrors {
  code?: string | null;
  message?: string | null;
}

export interface RunInputSource {
  type: "upload" | "scan";
  filename?: string;
  scan_id?: string;
  scan_name?: string;
  record_count?: number;
  sha256?: string;
  byte_length?: number;
}

export interface RunInputSummary {
  run_id?: string;
  original_filename?: string | null;
  media_type?: string | null;
  byte_length?: number | null;
  sha256?: string | null;
  record_count?: number | null;
  jobs_manifest_json?: string;
  jobs_input_manifest_json?: string;
  jobs_input_source?: string;
  candidate_profile_id?: string | null;
  candidate_profile_revision_id?: string | null;
  candidate_profile_revision?: number | string | null;
  candidate_profile_schema_version?: string | null;
  candidate_profile_checksum?: string | null;
  candidate_profile_name?: string | null;
  candidate_profile?: {
    profile_id?: string | null;
    revision_id?: string | null;
    revision?: number | string | null;
    schema_version?: string | null;
    checksum?: string | null;
    name?: string | null;
  } | null;
  candidate_profile_source?: string;
  candidate_profile_json?: string;
  settings_revision?: number | string | null;
  synonym_policy_bundle_revision_id?: string | null;
  synonym_policy_bundle_checksum?: string | null;
  run_input_contract_version?: string | null;
  created_at?: string | null;
  run_mode?: string;
  config_path?: string;
  sources?: RunInputSource[];
  [key: string]: unknown;
}

export interface RunStageResource {
  stage_id: RunStageId;
  label: string;
  ordinal: number;
  status: RunStageStatus;
  warnings?: Record<string, unknown>;
  results_available?: boolean;
  recomputed_counts?: {
    passed: number;
    rejected: number;
  };
}

export interface IntegrityWarning {
  code: string;
  stored?: Record<string, unknown>;
  recomputed?: Record<string, unknown>;
}

export interface PipelineRunResource {
  run_id: string;
  run_name: string;
  job_result_revision?: number;
  backend_status: RunBackendStatus;
  display_status: RunDisplayStatus;
  status_detail?: string | null;
  created_at: string;
  started_at?: string | null;
  finished_at?: string | null;
  archived_at?: string | null;
  counts: RunCounts;
  progress: RunProgress;
  warnings?: Record<string, unknown>;
  errors?: RunErrors;
  partial_completion?: boolean;
  input?: RunInputSummary | null;
  stages?: RunStageResource[];
  default_results_stage?: RunStageId | null;
  capabilities: RunCapabilities;
  integrity_warnings?: IntegrityWarning[];
  debug_bundle?: DebugBundleAvailability;
  links?: Record<string, string>;
}

export interface RunJobItem {
  run_job_id: string;
  job_id: string;
  title: string;
  company: string;
  skills_display?: string[];
  skills_display_source?: "required_skills" | "tech_stack" | "preferred_skills" | "unclassified" | null;
  location?: string;
  current_stage_id: string;
  status: JobStageStatus;
  result_bucket: ResultBucket;
  reason_code?: string | null;
  bookmarked?: boolean;
  bookmark_id?: string | null;
  current_cv_version_id?: string | null;
  cv_versions_count?: number;
  latest_cv_generation_status?: string | null;
  current_cv_generation_status?: string | null;
  preserved_cv_generation_status?: string | null;
  latest_cv_review_state?: string | null;
  content_quality?: string | null;
  quality_status?: string | null;
  termination_reason?: string | null;
  termination_context?: {
    reason?: string | null;
    verdict?: string | null;
    rounds_completed?: number | null;
    revision_count?: number | null;
    max_rounds?: number | null;
    revision_budget?: number | null;
    detail?: string | null;
    last_attempt_error?: string | null;
  } | null;
  last_attempt_error?: string | null;
  review_required_reason_code?: string | null;
  verdict?: string | null;
  revision_count?: number | null;
  revision_budget?: number | null;
  max_rounds?: number | null;
  pdf_status?: string | null;
  pdf_error_code?: string | null;
  pdf_error_message?: string | null;
  final_artifact_evidence?: Record<string, unknown> | null;
  stage_summaries?: Array<{ stage_id: RunStageId; status: string }>;
  ai_score?: number | null;
  ranking_score?: number | null;
  ranking_fit_label?: string | null;
  ranking_score_reasoning?: string | null;
  ranking_key_risks?: string[];
  language_penalty?: number | null;
  required_language_gap_fraction?: number | null;
  objective_credential_marks?: unknown[];
  score_status?: ScoreStatus | string | null;
  failure_code?: string | null;
  baseline_rank?: number | null;
  final_rank?: number | null;
  final_top_n?: number | null;
  outside_final_top_n?: boolean;
  manual_cv_selection?: {
    selected?: boolean;
    trigger?: string;
    reason?: string;
    actor?: string | null;
    selected_at?: string;
    outside_final_top_n?: boolean;
    configured_final_top_n?: number;
    baseline_rank?: number | null;
    final_rank?: number | null;
    ai_score?: number | null;
    cv_version_id?: string | null;
  } | null;
  attributes?: Record<string, unknown>;
  capabilities?: {
    bookmark?: boolean;
    cv_view?: boolean;
    cv_generate?: boolean;
    download_cv?: boolean;
    download_md?: boolean;
    download_pdf?: boolean;
    download_zip?: boolean;
    retry_pdf?: boolean;
    regenerate_cv?: boolean;
    regenerate?: boolean;
    review_cv?: boolean;
    [key: string]: unknown;
  };
  review_capability?: {
    available?: boolean;
    pending_count?: number;
  };
  experience_evidence_summary?: {
    mode?: "loose" | "full" | "strict" | string;
    capability?: { supported_requirement_ids?: string[] };
    professional_experience?: {
      verified_requirement_ids?: string[];
      unverified_requirement_ids?: string[];
    };
    gaps?: Array<{
      requirement_id?: string;
      requirement?: string;
      reasons?: string[];
      evidence_ids?: string[];
    }>;
  } | null;
  [key: string]: unknown;
}

export interface RunEventRecord {
  event_id: string;
  time: string;
  stage_id: string;
  level: "info" | "warning" | "error";
  operation: string;
  state: string;
  message: string;
  payload?: Record<string, unknown>;
  diagnostic_refs?: Record<string, unknown>;
}

export interface RunEventsPage {
  events: RunEventRecord[];
  next_cursor?: string | null;
  before_cursor?: string | null;
  after_cursor?: string | null;
  has_more_before?: boolean;
  has_more_after?: boolean;
  pending_recovery_count?: number;
  integrity_conflicts: number;
  total_count: number;
}

export interface RunReconcileResult {
  run: PipelineRunResource;
  reconciliation: "checked" | "throttled" | "not_eligible" | string;
}

export interface RunEventRecoveryResult {
  recovered: number;
  pending: number;
  diagnostics?: Array<{ conflict_id?: string; reason?: string }>;
}

export interface DeleteArchivedRunsPreview {
  requested_run_ids: string[];
  eligible_run_ids: string[];
  blocked_run_ids: string[];
  missing_run_ids: string[];
  state_tokens: string[];
  preview_revision: string;
}

export interface RunsPaginationMeta {
  active_count: number;
  archived_count: number;
  view: string;
  search: string;
  server_time: string;
}

export interface CvOutcomeTotals {
  total: number;
  passed: number;
  rejected: number;
  skipped: number;
  accepted: number;
  review_required: number;
  not_validated?: number;
  pdf_failed: number;
  failed: number;
  analysis_only: number;
  running: number;
}

export interface RunJobsPaginationMeta {
  run_id: string;
  stage: string;
  result_bucket: string;
  search: string;
  sort?: string;
  total_evaluated: number;
  job_result_revision?: number;
  cv_outcomes?: Partial<CvOutcomeTotals> | null;
  passed: number;
  rejected: number;
  skipped: number;
  job_title_include?: string[];
  job_title_exclude?: string[];
}
