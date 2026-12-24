import type { DateRange } from "../../components/DateRangeFilter";
import { apiClient, ApiClientError } from "../../lib/api-client";
import {
  PipelineRunResource,
  RunStageResource,
  RunJobItem,
  RunEventsPage,
  RunEventRecord,
  RunReconcileResult,
  RunEventRecoveryResult,
  DeleteArchivedRunsPreview,
  RunLifecycle,
  RunsPaginationMeta,
  RunJobsPaginationMeta,
} from "./types";

export interface PaginationEnvelope<T, M = Record<string, unknown>> {
  data: T[];
  page: number;
  page_size: number;
  total_items: number;
  total_pages?: number;
  meta?: M;
}

export type RunsErrorKind = "http_error" | "network_error" | "response_error" | "client_error";

export interface RunsErrorDiagnostics {
  kind: RunsErrorKind;
  path: string;
  occurredAt: string;
  status?: number;
  code?: string;
  requestId?: string;
}

const NON_HTTP_RESPONSE_CODES = new Set([
  "invalid_json_response",
  "unexpected_redirect",
  "invalid_response_format",
]);
const SAFE_DIAGNOSTIC_CODE = /^[a-z][a-z0-9_]{0,63}$/;
const SAFE_REQUEST_ID = /^[a-zA-Z0-9_-]{1,64}$/;

function readSafeDiagnosticCode(value: unknown): string | undefined {
  return typeof value === "string" && SAFE_DIAGNOSTIC_CODE.test(value) ? value : undefined;
}

export function buildRunsErrorDiagnostics(
  error: unknown,
  fallbackPath = "/runs",
  occurredAt = new Date().toISOString()
): RunsErrorDiagnostics {
  const path = fallbackPath.split(/[?#]/, 1)[0] || "/";
  const rawRequestId = error instanceof Error
    ? (error as Error & { requestId?: unknown }).requestId
    : undefined;
  const requestId = typeof rawRequestId === "string" && SAFE_REQUEST_ID.test(rawRequestId)
    ? rawRequestId
    : undefined;
  const correlation = requestId ? { requestId } : {};
  if (error instanceof ApiClientError) {
    const code = readSafeDiagnosticCode(error.code);
    if (Number.isInteger(error.status) && error.status >= 400 && error.status <= 599) {
      return {
        kind: "http_error",
        path,
        occurredAt,
        status: error.status,
        ...correlation,
        ...(code ? { code } : {}),
      };
    }
    if (code && NON_HTTP_RESPONSE_CODES.has(code)) {
      return { kind: "response_error", path, occurredAt, code, ...correlation };
    }
    return { kind: "client_error", path, occurredAt, ...(code ? { code } : {}), ...correlation };
  }
  if (error instanceof TypeError || (error instanceof Error && /failed to fetch|network|connection|proxy/i.test(error.message))) {
    return { kind: "network_error", path, occurredAt, ...correlation };
  }
  return { kind: "client_error", path, occurredAt, ...correlation };
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isFiniteNonNegativeNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value) && value >= 0;
}

function isOptionalStringField(record: Record<string, unknown>, key: string): boolean {
  return record[key] === undefined || typeof record[key] === "string";
}

function isRunInputSource(value: unknown): boolean {
  if (
    !isRecord(value) ||
    (value.type !== "upload" && value.type !== "scan") ||
    !["filename", "scan_id", "scan_name", "sha256"].every((key) =>
      isOptionalStringField(value, key)
    )
  ) {
    return false;
  }
  return ["record_count", "byte_length"].every(
    (key) => value[key] === undefined || isFiniteNonNegativeNumber(value[key])
  );
}

export function validateRunDetailPayload(
  raw: unknown,
  expectedRunId?: string
): PipelineRunResource {
  const candidate = isRecord(raw) && "data" in raw ? raw.data : raw;
  if (!isRecord(candidate)) {
    throw new Error("Invalid run details response.");
  }
  if (
    typeof candidate.run_id !== "string" ||
    !candidate.run_id.trim() ||
    typeof candidate.backend_status !== "string" ||
    !candidate.backend_status.trim() ||
    typeof candidate.display_status !== "string" ||
    !candidate.display_status.trim() ||
    typeof candidate.created_at !== "string" ||
    !candidate.created_at.trim() ||
    typeof candidate.run_name !== "string" ||
    (candidate.status_detail !== undefined &&
      candidate.status_detail !== null &&
      typeof candidate.status_detail !== "string")
  ) {
    throw new Error("Invalid run details response.");
  }
  if (expectedRunId && candidate.run_id !== expectedRunId) {
    throw new Error("Run details response did not match the requested run.");
  }
  const counts = candidate.counts;
  const progress = candidate.progress;
  const capabilities = candidate.capabilities;
  if (
    !isRecord(counts) ||
    !isFiniteNonNegativeNumber(counts.total) ||
    !isFiniteNonNegativeNumber(counts.passed) ||
    !isFiniteNonNegativeNumber(counts.rejected) ||
    !isFiniteNonNegativeNumber(counts.cvs_generated) ||
    (counts.skipped !== undefined && !isFiniteNonNegativeNumber(counts.skipped))
  ) {
    throw new Error("Invalid run details response.");
  }
  if (
    !isRecord(progress) ||
    !isFiniteNonNegativeNumber(progress.completed) ||
    !isFiniteNonNegativeNumber(progress.total)
  ) {
    throw new Error("Invalid run details response.");
  }
  if (
    !isRecord(capabilities) ||
    typeof capabilities.inspect !== "boolean" ||
    typeof capabilities.cancel !== "boolean" ||
    typeof capabilities.archive !== "boolean" ||
    typeof capabilities.unarchive !== "boolean" ||
    typeof capabilities.delete !== "boolean" ||
    typeof capabilities.export !== "boolean"
  ) {
    throw new Error("Invalid run details response.");
  }
  if (
    candidate.stages !== undefined &&
    (!Array.isArray(candidate.stages) ||
      candidate.stages.some(
        (stage) =>
          !isRecord(stage) ||
          typeof stage.stage_id !== "string" ||
          typeof stage.status !== "string"
      ))
  ) {
    throw new Error("Invalid run details response.");
  }
  if (
    candidate.input !== undefined &&
    candidate.input !== null &&
    (!isRecord(candidate.input) ||
      (candidate.input.sources !== undefined &&
        (!Array.isArray(candidate.input.sources) ||
          candidate.input.sources.some((source) => !isRunInputSource(source)))))
  ) {
    throw new Error("Invalid run details response.");
  }
  const debugBundle = candidate.debug_bundle;
  if (
    debugBundle !== undefined &&
    debugBundle !== null &&
    (!isRecord(debugBundle) ||
      typeof debugBundle.run_id !== "string" ||
      typeof debugBundle.status !== "string" ||
      !["available", "not_ready", "unavailable"].includes(debugBundle.status))
  ) {
    throw new Error("Invalid run details response.");
  }
  if (
    candidate.job_result_revision !== undefined &&
    (typeof candidate.job_result_revision !== "number" ||
      !Number.isInteger(candidate.job_result_revision) ||
      candidate.job_result_revision < 0)
  ) {
    throw new Error("Invalid run details response.");
  }
  return candidate as unknown as PipelineRunResource;
}

function parseInteger(value: unknown, fallback: number, minimum: number): number {
  const parsed = typeof value === "number" ? value : Number.parseInt(String(value), 10);
  return Number.isFinite(parsed) && parsed >= minimum ? Math.floor(parsed) : fallback;
}

function readPage(payload: Record<string, unknown>): {
  number: number;
  size: number;
  total_items: number;
  total_pages: number;
} {
  const page = payload.page;
  if (!isRecord(page)) throw new Error("Invalid pagination envelope.");
  const number = page.number;
  const size = page.size;
  const total_items = page.total_items;
  const total_pages = page.total_pages;
  if (
    typeof number !== "number" || !Number.isInteger(number) || number < 1 ||
    typeof size !== "number" || !Number.isInteger(size) || size < 1 ||
    typeof total_items !== "number" || !Number.isInteger(total_items) || total_items < 0 ||
    typeof total_pages !== "number" || !Number.isInteger(total_pages) || total_pages < 1
  ) {
    throw new Error("Invalid pagination envelope.");
  }
  return {
    number,
    size,
    total_items,
    total_pages,
  };
}

function normalizeSkillValues(value: unknown): string[] {
  const values = Array.isArray(value) ? value : [value];
  return values.flatMap((skill) => {
    if (typeof skill === "string") {
      return skill.split(/[,;\n]+/).map((part) => part.trim()).filter(Boolean);
    }
    if (isRecord(skill)) {
      const label = skill.name ?? skill.skill ?? skill.title ?? skill.canonical;
      return typeof label === "string" ? [label.trim()].filter(Boolean) : [];
    }
    return [];
  });
}

export function generateIdempotencyKey(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return "idem_" + Math.random().toString(36).substring(2, 15) + Date.now().toString(36);
}

export async function fetchRuns(params?: {
  view?: RunLifecycle;
  search?: string;
  page?: number;
  page_size?: number;
  date_range?: DateRange | string;
  timezone?: string;
}): Promise<PaginationEnvelope<PipelineRunResource, RunsPaginationMeta>> {
  const query = new URLSearchParams();
  if (params?.view) query.set("view", params.view);
  if (params?.search) query.set("search", params.search);
  if (params?.page !== undefined && params?.page !== null) {
    query.set("page", String(parseInteger(params.page, 1, 1)));
  }
  if (params?.page_size) query.set("page_size", String(params.page_size));
  if (params?.date_range) query.set("date_range", params.date_range);
  if (params?.timezone) query.set("timezone", params.timezone);

  const qs = query.toString();
  const path = `/runs${qs ? `?${qs}` : ""}`;
  const res = await apiClient.get<any>(path);
  const payload = isRecord(res.data) ? res.data : null;
  const invalidResponse = () => new ApiClientError(
    res.status,
    "invalid_response_format",
    "Invalid runs response."
  );
  if (!payload || !Array.isArray(payload.data) || !payload.data.every((item) => {
    if (!isRecord(item)) return false;
    try {
      validateRunDetailPayload(item);
      return true;
    } catch {
      return false;
    }
  })) {
    throw invalidResponse();
  }
  let page: ReturnType<typeof readPage>;
  try {
    page = readPage(payload);
  } catch {
    throw invalidResponse();
  }
  return {
    data: payload.data as unknown as PipelineRunResource[],
    page: page.number,
    page_size: page.size,
    total_items: page.total_items,
    total_pages: page.total_pages,
    meta: isRecord(payload.meta) ? payload.meta as unknown as RunsPaginationMeta : undefined,
  };
}

export async function fetchRun(runId: string, signal?: AbortSignal): Promise<PipelineRunResource> {
  if (!runId || !runId.trim()) {
    throw new Error("Run ID is required.");
  }
  const path = `/runs/${encodeURIComponent(runId)}`;
  const res = signal
    ? await apiClient.get<{ data: PipelineRunResource }>(path, { signal })
    : await apiClient.get<{ data: PipelineRunResource }>(path);
  return validateRunDetailPayload(res.data, runId);
}

export async function fetchRunStages(runId: string): Promise<RunStageResource[]> {
  const res = await apiClient.get<{ data: RunStageResource[] }>(
    `/runs/${encodeURIComponent(runId)}/stages`
  );
  return (res.data as any)?.data || res.data;
}

type JobSkillsDisplay = { values: string[]; source: "required_skills" | "tech_stack" | "preferred_skills" | "unclassified" | null };
const NO_SKILLS: JobSkillsDisplay = { values: [], source: null };

function displaySkills(values: unknown, source: NonNullable<JobSkillsDisplay["source"]>): JobSkillsDisplay {
  const normalized = normalizeSkillValues(values);
  return normalized.length ? { values: normalized, source } : NO_SKILLS;
}

/** A classified or explicitly empty scope must not be reinterpreted via generic fields. */
function classifiedJobSkills(scope: Record<string, unknown>): JobSkillsDisplay | null {
  const source = scope.skills_display_source;
  if (source === "tech_stack" || source === "preferred_skills" || source === "unclassified") {
    return displaySkills(scope.skills_display, source);
  }
  if (source === null) return NO_SKILLS;
  const displaySource = scope.required_skills_display_source;
  const requiredValues = [scope.required_skills, scope.required_skills_canonical, scope.must_have_skills];
  // The legacy display helper may contain technology or keyword fallback even though its name says required.
  if (displaySource === "required_skills" || displaySource === "required_skill_entities") {
    requiredValues.push(scope.required_skills_display);
  }
  for (const value of requiredValues) {
    const display = displaySkills(value, "required_skills");
    if (display.values.length > 0) return display;
  }
  const ownsRequired = requiredValues.some(value => value !== undefined && value !== null);
  if (source === "required_skills" && !ownsRequired) {
    const display = displaySkills(scope.skills_display, "required_skills");
    return display.values.length ? display : displaySkills(scope.skills, "required_skills");
  }
  if (displaySource === "tech_stack" || displaySource === "preferred_skills") {
    return displaySkills(scope.required_skills_display, displaySource);
  }
  if (displaySource === "keywords") return displaySkills(scope.required_skills_display, "unclassified");
  return ownsRequired || displaySource !== undefined || source !== undefined ? NO_SKILLS : null;
}

/** Unclassified legacy skills remain visible, but are never promoted to mandatory requirements. */
export function extractJobSkillsDisplay(item: unknown): JobSkillsDisplay {
  if (!isRecord(item)) return NO_SKILLS;
  const scopes = [item, item.evidence, item.source_snapshot, item.attributes, item.job].filter(isRecord);
  for (const scope of scopes) {
    const classified = classifiedJobSkills(scope);
    if (classified !== null) return classified;
  }
  for (const scope of scopes) {
    for (const value of [scope.skills_display, scope.required_skills_display, scope.skills]) {
      const display = displaySkills(value, "unclassified");
      if (display.values.length) return display;
    }
  }
  return NO_SKILLS;
}

export function extractRequiredJobSkills(item: unknown): string[] {
  const display = extractJobSkillsDisplay(item);
  return display.source === "required_skills" ? display.values : [];
}

export function extractJobSkills(item: unknown): string[] {
  return extractRequiredJobSkills(item);
}

export async function fetchRunJobs(
  runId: string,
  params?: {
    page?: number;
    page_size?: number;
    search?: string;
    stage?: string;
    result_bucket?: string;
    sort?: "score_desc" | "title_asc";
    job_title_include?: string[];
    job_title_exclude?: string[];
    signal?: AbortSignal;
  }
): Promise<PaginationEnvelope<RunJobItem, RunJobsPaginationMeta>> {
  const query = new URLSearchParams();
  if (params?.page !== undefined && params?.page !== null) {
    query.set("page", String(parseInteger(params.page, 1, 1)));
  }
  if (params?.page_size !== undefined && params?.page_size !== null) {
    query.set("page_size", String(parseInteger(params.page_size, 10, 1)));
  }
  if (params?.search) query.set("search", params.search);
  if (params?.stage && params.stage !== "all") query.set("stage", params.stage);
  if (params?.result_bucket && params.result_bucket !== "all") query.set("result_bucket", params.result_bucket);
  if (params?.sort) query.set("sort", params.sort);
  for (const value of params?.job_title_include || []) query.append("job_title_include", value);
  for (const value of params?.job_title_exclude || []) query.append("job_title_exclude", value);

  const qs = query.toString();
  const path = `/runs/${encodeURIComponent(runId)}/jobs${qs ? `?${qs}` : ""}`;
  const res = params?.signal
    ? await apiClient.get<any>(path, { signal: params.signal })
    : await apiClient.get<any>(path);
  const payload = isRecord(res.data) ? res.data : null;
  if (!payload || !Array.isArray(payload.data) || !payload.data.every(isRecord)) {
    throw new Error("Invalid jobs response.");
  }
  const page = readPage(payload);
  return {
    data: (payload.data as RunJobItem[]).map((job: any) => {
      const display = extractJobSkillsDisplay(job);
      const skills = display.source === "required_skills" ? display.values : [];
      const jobData = { ...job };
      delete jobData.rating;
      delete jobData.interest_rating;
      delete jobData.rating_contract_revision;
      if (isRecord(job.capabilities)) {
        jobData.capabilities = { ...job.capabilities };
        delete jobData.capabilities.rate;
        delete jobData.capabilities.interest;
      }
      return {
        ...jobData,
        skills,
        required_skills: skills,
        skills_display: display.values,
        skills_display_source: display.source,
      };
    }),
    page: page.number,
    page_size: page.size,
    total_items: page.total_items,
    total_pages: page.total_pages,
    meta: isRecord(payload.meta)
      ? payload.meta as unknown as RunJobsPaginationMeta
      : undefined,
  };
}

export interface FetchRunEventsOptions {
  cursor?: string | null;
  limit?: number;
  direction?: "after" | "before";
  signal?: AbortSignal;
}

export async function fetchRunEvents(
  runId: string,
  cursorOrOptions?: string | null | FetchRunEventsOptions,
  limitArg = 100,
  signalArg?: AbortSignal
): Promise<RunEventsPage> {
  const opts: FetchRunEventsOptions =
    cursorOrOptions !== null && typeof cursorOrOptions === "object"
      ? cursorOrOptions
      : {
          cursor: cursorOrOptions,
          limit: limitArg,
          signal: signalArg,
        };
  const cursor = opts.cursor ?? null;
  const limit = opts.limit ?? limitArg ?? 100;
  const direction = opts.direction;
  const signal = opts.signal ?? signalArg;

  const query = new URLSearchParams();
  if (cursor) query.set("cursor", cursor);
  if (limit) query.set("limit", String(limit));
  if (direction === "before") query.set("direction", "before");

  const qs = query.toString();
  const path = `/runs/${encodeURIComponent(runId)}/events${qs ? `?${qs}` : ""}`;
  const res = signal
    ? await apiClient.get<unknown>(path, { signal })
    : await apiClient.get<unknown>(path);
  const data = isRecord(res.data) ? res.data : null;
  const meta = data && isRecord(data.meta) ? data.meta : null;
  if (
    !data ||
    !Array.isArray(data.data) ||
    !data.data.every((ev) => isRecord(ev) && typeof ev.event_id === "string" && ev.event_id.trim().length > 0) ||
    !meta
  ) {
    throw new Error("Invalid events response.");
  }
  if (
    (meta.next_cursor !== null && meta.next_cursor !== undefined && typeof meta.next_cursor !== "string") ||
    (meta.before_cursor !== null && meta.before_cursor !== undefined && typeof meta.before_cursor !== "string") ||
    (meta.after_cursor !== null && meta.after_cursor !== undefined && typeof meta.after_cursor !== "string") ||
    (meta.has_more_before !== undefined && typeof meta.has_more_before !== "boolean") ||
    (meta.has_more_after !== undefined && typeof meta.has_more_after !== "boolean") ||
    (meta.pending_recovery_count !== undefined &&
      (typeof meta.pending_recovery_count !== "number" ||
        !Number.isInteger(meta.pending_recovery_count) ||
        meta.pending_recovery_count < 0)) ||
    typeof meta.total_count !== "number" ||
    !Number.isInteger(meta.total_count) ||
    typeof meta.integrity_conflicts !== "number" ||
    !Number.isInteger(meta.integrity_conflicts)
  ) {
    throw new Error("Invalid events response.");
  }

  return {
    events: data.data as RunEventRecord[],
    next_cursor: (meta.next_cursor as string | null) ?? null,
    before_cursor: (meta.before_cursor as string | null) ?? null,
    after_cursor: (meta.after_cursor as string | null) ?? null,
    has_more_before: Boolean(meta.has_more_before),
    has_more_after: Boolean(meta.has_more_after),
    pending_recovery_count:
      typeof meta.pending_recovery_count === "number" ? meta.pending_recovery_count : 0,
    integrity_conflicts: meta.integrity_conflicts,
    total_count: meta.total_count,
  };
}

export async function reconcileRun(
  runId: string,
  signal?: AbortSignal
): Promise<RunReconcileResult> {
  const path = `/runs/${encodeURIComponent(runId)}/reconcile`;
  const res = signal
    ? await apiClient.post<{ data: PipelineRunResource; meta?: { reconciliation?: string } }>(
        path,
        undefined,
        { signal }
      )
    : await apiClient.post<{ data: PipelineRunResource; meta?: { reconciliation?: string } }>(path);
  const payload = isRecord(res.data) ? res.data : null;
  if (!payload || !isRecord(payload.data)) {
    throw new Error("Invalid reconcile response.");
  }
  const meta = isRecord(payload.meta) ? payload.meta : null;
  return {
    run: validateRunDetailPayload(payload.data, runId),
    reconciliation: typeof meta?.reconciliation === "string" ? meta.reconciliation : "checked",
  };
}

export async function recoverRunEvents(
  runId: string,
  signal?: AbortSignal
): Promise<RunEventRecoveryResult> {
  const path = `/runs/${encodeURIComponent(runId)}/events/recover`;
  const res = signal
    ? await apiClient.post<{ data: RunEventRecoveryResult }>(path, undefined, { signal })
    : await apiClient.post<{ data: RunEventRecoveryResult }>(path);
  const payload = isRecord(res.data) ? res.data : null;
  const data: Record<string, unknown> | null =
    payload && isRecord(payload.data) ? payload.data : payload;
  if (
    !data ||
    typeof data.recovered !== "number" ||
    typeof data.pending !== "number"
  ) {
    throw new Error("Invalid event recovery response.");
  }
  return {
    recovered: data.recovered,
    pending: data.pending,
    diagnostics: Array.isArray(data.diagnostics)
      ? (data.diagnostics as Array<{ conflict_id?: string; reason?: string }>)
      : undefined,
  };
}

export async function triggerRun(
  formData: FormData,
  idempotencyKey = generateIdempotencyKey()
): Promise<PipelineRunResource> {
  const res = await apiClient.post<{ data: PipelineRunResource }>(
    "/runs",
    formData,
    { idempotencyKey }
  );
  if (isRecord(res.data) && "error" in res.data && res.data.error) {
    throw new Error("Run launch response did not confirm run acceptance.");
  }
  const payload = isRecord(res.data) && "data" in res.data ? res.data.data : res.data;
  if (
    !isRecord(payload) ||
    typeof payload.run_id !== "string" ||
    !payload.run_id.trim() ||
    payload.backend_status === "failed"
  ) {
    throw new Error("Run launch response did not confirm run acceptance.");
  }
  return payload as unknown as PipelineRunResource;
}

export async function cancelRun(runId: string): Promise<PipelineRunResource> {
  const res = await apiClient.post<{ data: PipelineRunResource }>(
    `/runs/${encodeURIComponent(runId)}/actions/cancel`
  );
  return (res.data as any)?.data || res.data;
}

export async function archiveRun(runId: string): Promise<PipelineRunResource> {
  const res = await apiClient.post<{ data: PipelineRunResource }>(
    `/runs/${encodeURIComponent(runId)}/actions/archive`
  );
  return (res.data as any)?.data || res.data;
}

export async function unarchiveRun(runId: string): Promise<PipelineRunResource> {
  const res = await apiClient.post<{ data: PipelineRunResource }>(
    `/runs/${encodeURIComponent(runId)}/actions/unarchive`
  );
  return (res.data as any)?.data || res.data;
}

export async function previewDeleteArchivedRuns(
  runIds: string[]
): Promise<DeleteArchivedRunsPreview> {
  const res = await apiClient.post<{ data: DeleteArchivedRunsPreview }>(
    "/runs/actions/delete-archived/preview",
    { run_ids: runIds }
  );
  return (res.data as any)?.data || res.data;
}

export async function deleteArchivedRuns(
  runIds: string[],
  previewRevision: string,
  idempotencyKey = generateIdempotencyKey()
): Promise<{ deleted_count: number; run_ids: string[] }> {
  const res = await apiClient.post<{ data: { deleted_count: number; run_ids: string[] } }>(
    "/runs/actions/delete-archived",
    {
      run_ids: runIds,
      preview_revision: previewRevision,
    },
    { idempotencyKey }
  );
  return (res.data as any)?.data || res.data;
}

export async function downloadDebugBundle(runId: string): Promise<void> {
  return apiClient.download(
    `/runs/${encodeURIComponent(runId)}/debug-bundle`,
    `fitcv-run-${runId}-debug.zip`
  );
}

type RunJobsExportParams = {
  search?: string;
  stage?: string;
  result_bucket?: string;
  sort?: "score_desc" | "title_asc";
  job_title_include?: string[];
  job_title_exclude?: string[];
};

function buildRunJobsExportQuery(params?: RunJobsExportParams): string {
  const query = new URLSearchParams();
  if (params?.search) query.set("search", params.search);
  if (params?.stage && params.stage !== "all") query.set("stage", params.stage);
  if (params?.result_bucket && params.result_bucket !== "all") query.set("result_bucket", params.result_bucket);
  if (params?.sort) query.set("sort", params.sort);
  for (const value of params?.job_title_include || []) query.append("job_title_include", value);
  for (const value of params?.job_title_exclude || []) query.append("job_title_exclude", value);
  return query.toString();
}

export async function exportRunJobsCsv(runId: string, params?: RunJobsExportParams): Promise<void> {
  const qs = buildRunJobsExportQuery(params);
  const path = `/runs/${encodeURIComponent(runId)}/jobs/export.csv${qs ? `?${qs}` : ""}`;
  return apiClient.download(path, `fitcv-run-${runId}-jobs.csv`);
}

export async function exportRunJobsFull(runId: string, params?: RunJobsExportParams): Promise<void> {
  const qs = buildRunJobsExportQuery(params);
  const path = `/runs/${encodeURIComponent(runId)}/jobs/export.full.zip${qs ? `?${qs}` : ""}`;
  return apiClient.download(path, `fitcv-run-${runId}-full-export.zip`);
}
