import { resolveJobCvCapabilities } from "../cv-review/api";
import {
  PipelineRunResource,
  RunJobItem,
  RunProgress,
  RunStageId,
  RunStageResource,
  RunStageStatus,
} from "../runs/types";
import type { PaginationEnvelope } from "../runs/api";
import type { RunJobsPaginationMeta } from "../runs/types";
import { extractRequiredJobSkills } from "../runs/api";

export const VISIBLE_PIPELINE_STAGES: { stage_id: RunStageId; label: string; ordinal: number }[] = [
  { stage_id: "enrichment", label: "Enrichment", ordinal: 1 },
  { stage_id: "screening", label: "Screening", ordinal: 2 },
  { stage_id: "shortlisting", label: "Shortlisting", ordinal: 3 },
  { stage_id: "ranking", label: "Ranking", ordinal: 4 },
  { stage_id: "cv-generation", label: "CV Generation", ordinal: 5 },
];

const TERMINAL_STAGE_STATUSES = new Set<string>([
  "succeeded",
  "warning",
  "partial",
  "failed",
  "cancelled",
  "skipped",
]);

const ACTIVE_RUN_STATUSES = new Set<string>(["queued", "running", "cancelling"]);

export interface CvOutcomeBreakdown {
  total: number;
  passed: number;
  rejected: number;
  skipped: number;
  accepted: number;
  review_required: number;
  pdf_failed: number;
  failed: number;
  analysis_only: number;
  running: number;
}

export interface ProjectedRunStageResource extends RunStageResource {
  backend_stage_ids: RunStageId[];
  source_stages?: RunStageResource[];
  display_label?: string;
  detail?: string;
  analysis_only?: boolean;
  has_generated_cv?: boolean;
  breakdown?: CvOutcomeBreakdown;
}

export interface ProjectedRunJobItem extends RunJobItem {
  backend_stage_ids?: RunStageId[];
}

export function normalizeVisibleStageId(stageId?: string | null): RunStageId {
  const normalized = String(stageId || "").trim().toLowerCase();
  if (normalized === "cv-analysis" || normalized === "cv-generation") {
    return "cv-generation";
  }
  if (
    normalized === "enrichment" ||
    normalized === "screening" ||
    normalized === "shortlisting" ||
    normalized === "ranking"
  ) {
    return normalized;
  }
  return "ranking";
}

export function resolveVisibleDefaultResultsStage(
  run?: Pick<PipelineRunResource, "default_results_stage"> | null
): RunStageId {
  if (!run?.default_results_stage) return "ranking";
  return normalizeVisibleStageId(run.default_results_stage);
}

function normalizeStatus(value: unknown): string {
  return String(value || "").trim().toLowerCase();
}

function isAnalysisStageFailure(job: RunJobItem): boolean {
  const st = normalizeStatus(job.status);
  return st === "failed" || st === "rejected" || st === "blocked";
}

function isNonTerminalGenerationPlaceholder(job: RunJobItem): boolean {
  const st = normalizeStatus(job.status);
  return st === "pending" || st === "skipped";
}

/**
 * Merge cv-analysis and cv-generation job records into a single deduplicated list
 * keyed by run_job_id, retaining backend stage identifiers and analysis diagnostics
 * without duplicating counts or inventing CV output.
 */
export function mergeCvStageJobs(
  analysisJobs: RunJobItem[] = [],
  generationJobs: RunJobItem[] = []
): ProjectedRunJobItem[] {
  const analysisById = new Map<string, RunJobItem>();
  for (const job of analysisJobs) {
    if (job?.run_job_id && !analysisById.has(job.run_job_id)) {
      analysisById.set(job.run_job_id, job);
    }
  }

  const generationById = new Map<string, RunJobItem>();
  for (const job of generationJobs) {
    if (job?.run_job_id && !generationById.has(job.run_job_id)) {
      generationById.set(job.run_job_id, job);
    }
  }

  const orderedIds: string[] = [];
  const seen = new Set<string>();
  for (const job of generationJobs) {
    if (job?.run_job_id && !seen.has(job.run_job_id)) {
      seen.add(job.run_job_id);
      orderedIds.push(job.run_job_id);
    }
  }
  for (const job of analysisJobs) {
    if (job?.run_job_id && !seen.has(job.run_job_id)) {
      seen.add(job.run_job_id);
      orderedIds.push(job.run_job_id);
    }
  }

  const merged: ProjectedRunJobItem[] = [];
  for (const runJobId of orderedIds) {
    const genJob = generationById.get(runJobId);
    const analysisJob = analysisById.get(runJobId);
    if (genJob && analysisJob) {
      const preferAnalysisOutcome =
        isAnalysisStageFailure(analysisJob) && isNonTerminalGenerationPlaceholder(genJob);
      const primary = preferAnalysisOutcome ? analysisJob : genJob;
      const secondary = preferAnalysisOutcome ? genJob : analysisJob;
      const mergedItem: ProjectedRunJobItem = {
        ...secondary,
        ...primary,
        stage_id: primary.stage_id ?? (preferAnalysisOutcome ? "cv-analysis" : "cv-generation"),
        experience_evidence_summary:
          primary.experience_evidence_summary ?? analysisJob.experience_evidence_summary,
        evidence:
          primary.evidence && Object.keys(primary.evidence as object).length > 0
            ? primary.evidence
            : analysisJob.evidence,
        stage_summaries: primary.stage_summaries ?? analysisJob.stage_summaries,
        backend_stage_ids: ["cv-analysis", "cv-generation"],
      };
      if (mergedItem.reason_code == null && secondary.reason_code != null) {
        mergedItem.reason_code = secondary.reason_code;
      }
      if (mergedItem.failure_code == null && secondary.failure_code != null) {
        mergedItem.failure_code = secondary.failure_code;
      }
      merged.push(mergedItem);
    } else if (genJob) {
      merged.push({
        ...genJob,
        stage_id: genJob.stage_id ?? "cv-generation",
        backend_stage_ids:
          Array.isArray((genJob as ProjectedRunJobItem).backend_stage_ids) &&
          (genJob as ProjectedRunJobItem).backend_stage_ids!.length > 0
            ? (genJob as ProjectedRunJobItem).backend_stage_ids
            : ["cv-generation"],
      });
    } else if (analysisJob) {
      merged.push({
        ...analysisJob,
        stage_id: analysisJob.stage_id ?? "cv-analysis",
        backend_stage_ids:
          Array.isArray((analysisJob as ProjectedRunJobItem).backend_stage_ids) &&
          (analysisJob as ProjectedRunJobItem).backend_stage_ids!.length > 0
            ? (analysisJob as ProjectedRunJobItem).backend_stage_ids
            : ["cv-analysis"],
      });
    }
  }
  return merged;
}

export interface CvMergedQueryOptions {
  page?: number;
  pageSize?: number;
  resultBucket?: string;
  search?: string;
  sort?: "score_desc" | "title_asc";
  jobTitleInclude?: string[];
  jobTitleExclude?: string[];
  runId?: string;
}

export interface CvMergedPopulationResult {
  population: ProjectedRunJobItem[];
  breakdown: CvOutcomeBreakdown;
  response: PaginationEnvelope<ProjectedRunJobItem, RunJobsPaginationMeta>;
  fromMetaOutcomes?: boolean;
}

const CV_OUTCOME_KEYS: Array<keyof CvOutcomeBreakdown> = [
  "total",
  "passed",
  "rejected",
  "skipped",
  "accepted",
  "review_required",
  "pdf_failed",
  "failed",
  "analysis_only",
  "running",
];

/**
 * Parse backend `meta.cv_outcomes` into a complete `CvOutcomeBreakdown` when all
 * outcome fields are present as finite non-negative integers.
 */
export function parseCvOutcomeBreakdown(raw: unknown): CvOutcomeBreakdown | null {
  if (!raw || typeof raw !== "object") return null;
  const record = raw as Record<string, unknown>;
  for (const key of CV_OUTCOME_KEYS) {
    const val = record[key];
    if (typeof val !== "number" || !Number.isFinite(val) || val < 0) {
      return null;
    }
  }
  return {
    total: Number(record.total),
    passed: Number(record.passed),
    rejected: Number(record.rejected),
    skipped: Number(record.skipped),
    accepted: Number(record.accepted),
    review_required: Number(record.review_required),
    pdf_failed: Number(record.pdf_failed),
    failed: Number(record.failed),
    analysis_only: Number(record.analysis_only),
    running: Number(record.running),
  };
}

type TitleAst =
  | { operator: "term"; value: string }
  | { operator: "and" | "or"; left: TitleAst; right: TitleAst };

function isTitleOperatorAt(expr: string, idx: number, op: "AND" | "OR"): boolean {
  const end = idx + op.length;
  if (expr.slice(idx, end).toLowerCase() !== op.toLowerCase()) return false;
  const before = idx > 0 ? expr[idx - 1] : "";
  const after = end < expr.length ? expr[end] : "";
  const isWord = (ch: string) => /[a-z0-9_]/i.test(ch);
  return (!before || !isWord(before)) && (!after || !isWord(after));
}

function tokenizeTitleExpr(expr: string): Array<{ kind: string; value: string }> {
  const tokens: Array<{ kind: string; value: string }> = [];
  let buf = "";
  const flush = () => {
    const val = buf.trim().replace(/\s+/g, " ").toLowerCase();
    buf = "";
    if (val) tokens.push({ kind: "term", value: val });
  };
  let i = 0;
  while (i < expr.length) {
    const ch = expr[i];
    if (ch === '"') {
      flush();
      i += 1;
      let quoted = "";
      while (i < expr.length) {
        if (expr[i] === "\\" && i + 1 < expr.length) {
          quoted += expr[i + 1];
          i += 2;
          continue;
        }
        if (expr[i] === '"') {
          i += 1;
          break;
        }
        quoted += expr[i];
        i += 1;
      }
      const val = quoted.trim().replace(/\s+/g, " ").toLowerCase();
      if (val) tokens.push({ kind: "term", value: val });
      continue;
    }
    if (ch === ",") {
      flush();
      tokens.push({ kind: "or", value: "OR" });
      i += 1;
      continue;
    }
    if (ch === "(") {
      flush();
      tokens.push({ kind: "left_paren", value: ch });
      i += 1;
      continue;
    }
    if (ch === ")") {
      flush();
      tokens.push({ kind: "right_paren", value: ch });
      i += 1;
      continue;
    }
    if (isTitleOperatorAt(expr, i, "AND")) {
      flush();
      tokens.push({ kind: "and", value: "AND" });
      i += 3;
      continue;
    }
    if (isTitleOperatorAt(expr, i, "OR")) {
      flush();
      tokens.push({ kind: "or", value: "OR" });
      i += 2;
      continue;
    }
    buf += ch;
    i += 1;
  }
  flush();
  return tokens;
}

function parseTitleExpr(expr: string): TitleAst | null {
  const tokens = tokenizeTitleExpr(expr);
  if (tokens.length === 0) return null;
  let pos = 0;
  const peek = () => tokens[pos];
  const parsePrimary = (): TitleAst | null => {
    const tok = peek();
    if (!tok) return null;
    if (tok.kind === "term") {
      pos += 1;
      return { operator: "term", value: tok.value };
    }
    if (tok.kind !== "left_paren") return null;
    pos += 1;
    const inner = parseOr();
    if (!inner || peek()?.kind !== "right_paren") return null;
    pos += 1;
    return inner;
  };
  const parseAnd = (): TitleAst | null => {
    let left = parsePrimary();
    while (left && peek()?.kind === "and") {
      pos += 1;
      const right = parsePrimary();
      if (!right) return null;
      left = { operator: "and", left, right };
    }
    return left;
  };
  const parseOr = (): TitleAst | null => {
    let left = parseAnd();
    while (left && peek()?.kind === "or") {
      pos += 1;
      const right = parseAnd();
      if (!right) return null;
      left = { operator: "or", left, right };
    }
    return left;
  };
  const ast = parseOr();
  return ast && pos === tokens.length ? ast : null;
}

function evalTitleAst(ast: TitleAst, title: string): boolean {
  if (ast.operator === "term") {
    const escaped = ast.value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&").replace(/\\ /g, "\\s+");
    try {
      const re = new RegExp(`(?<!\\w)${escaped}(?!\\w)`, "i");
      return re.test(title);
    } catch {
      return title.toLowerCase().includes(ast.value);
    }
  }
  if (ast.operator === "and") {
    return evalTitleAst(ast.left, title) && evalTitleAst(ast.right, title);
  }
  return evalTitleAst(ast.left, title) || evalTitleAst(ast.right, title);
}

function matchesTitleFilters(
  title: unknown,
  includeKeywords: string[] = [],
  excludeKeywords: string[] = []
): boolean {
  const titleText = String(title || "").trim().replace(/\s+/g, " ");
  for (const raw of excludeKeywords) {
    const expr = raw.trim().replace(/\s+/g, " ").toLowerCase();
    if (!expr) continue;
    const ast = parseTitleExpr(expr);
    if (ast && evalTitleAst(ast, titleText)) return false;
  }
  const includes = includeKeywords
    .map((v) => v.trim().replace(/\s+/g, " ").toLowerCase())
    .filter(Boolean);
  if (includes.length > 0) {
    return includes.some((expr) => {
      const ast = parseTitleExpr(expr);
      return Boolean(ast && evalTitleAst(ast, titleText));
    });
  }
  return true;
}

function resolveJobResultBucket(job: RunJobItem): "passed" | "rejected" | "skipped" | null {
  const explicit = normalizeStatus(job.result_bucket);
  if (explicit === "passed" || explicit === "rejected" || explicit === "skipped") {
    return explicit;
  }
  const status = normalizeStatus(job.status);
  const genStatus = normalizeStatus(job.latest_cv_generation_status);
  if (status === "skipped") return "skipped";
  if (status === "pdf_failed" || genStatus === "pdf_failed") {
    return "passed";
  }
  if (
    status === "failed" ||
    status === "rejected" ||
    status === "blocked" ||
    genStatus === "generation_failed" ||
    genStatus === "validation_failed" ||
    genStatus === "persistence_failed"
  ) {
    return "rejected";
  }
  if (
    status === "review_required" ||
    genStatus === "review_required" ||
    normalizeStatus(job.latest_cv_review_state) === "review_required"
  ) {
    return resolveJobCvCapabilities(job).mdAvailable ? "passed" : "rejected";
  }
  if (
    status === "generated" ||
    genStatus === "generated" ||
    status === "accepted" ||
    genStatus === "accepted" ||
    status === "passed" ||
    resolveJobCvCapabilities(job).mdAvailable
  ) {
    return "passed";
  }
  return null;
}

function matchesSearchQuery(job: RunJobItem, search: string): boolean {
  const normalized = search.trim().toLowerCase();
  if (!normalized) return true;
  const snapshot = (job.source_snapshot || job.attributes || {}) as Record<string, unknown>;
  const skills = extractRequiredJobSkills(job);
  const searchable = [
    job.title,
    job.company,
    job.location ?? snapshot.location ?? snapshot.city,
    (job as any).work_mode ?? snapshot.work_mode ?? snapshot.workMode,
    (job as any).language ?? snapshot.language,
    (job as any).seniority ?? snapshot.seniority,
    (job as any).role_family ?? snapshot.role_family ?? snapshot.job_family ?? snapshot.roleFamily,
    (job as any).domain ?? snapshot.domain ?? snapshot.industry,
    skills.join(" "),
    (job as any).outcome_code,
    job.reason_code,
    job.status,
    job.latest_cv_generation_status,
  ]
    .map((v) => String(v || ""))
    .join(" ")
    .toLowerCase();
  return searchable.includes(normalized);
}

/**
 * Merge full CV Analysis and CV Generation populations before filtering,
 * sorting, and pagination. Unfiltered totals and outcome breakdown always
 * derive from the full deduplicated union.
 */
export function buildMergedCvJobsPage(
  generationJobs: RunJobItem[],
  analysisJobs: RunJobItem[],
  options: CvMergedQueryOptions = {}
): CvMergedPopulationResult {
  const population = mergeCvStageJobs(analysisJobs, generationJobs);
  const breakdown = summarizeCvJobOutcomes(population);

  const resultBucket = options.resultBucket || "all";
  const search = options.search || "";
  const sort = options.sort || "score_desc";
  const pageSize = Math.max(1, Number(options.pageSize || 10));
  const page = Math.max(1, Number(options.page || 1));

  const filtered = population.filter((job) => {
    if (!matchesSearchQuery(job, search)) return false;
    if (!matchesTitleFilters(job.title, options.jobTitleInclude, options.jobTitleExclude)) {
      return false;
    }
    if (resultBucket !== "all" && resolveJobResultBucket(job) !== resultBucket) {
      return false;
    }
    return true;
  });

  const sorted = [...filtered].sort((a, b) => {
    const titleA = String(a.title || "").toLowerCase();
    const titleB = String(b.title || "").toLowerCase();
    if (sort === "title_asc") {
      if (titleA !== titleB) return titleA.localeCompare(titleB);
      return String(a.run_job_id).localeCompare(String(b.run_job_id));
    }
    const scoreA = typeof a.ai_score === "number" && Number.isFinite(a.ai_score) ? a.ai_score : null;
    const scoreB = typeof b.ai_score === "number" && Number.isFinite(b.ai_score) ? b.ai_score : null;
    if (scoreA === null && scoreB !== null) return 1;
    if (scoreA !== null && scoreB === null) return -1;
    if (scoreA !== null && scoreB !== null && scoreA !== scoreB) return scoreB - scoreA;
    if (titleA !== titleB) return titleA.localeCompare(titleB);
    const urlA = String((a as any).source_url || (a as any).job_url || "");
    const urlB = String((b as any).source_url || (b as any).job_url || "");
    if (urlA !== urlB) return urlA.localeCompare(urlB);
    return String(a.run_job_id).localeCompare(String(b.run_job_id));
  });

  const totalItems = sorted.length;
  const totalPages = Math.max(1, Math.ceil(totalItems / pageSize));
  const offset = (page - 1) * pageSize;
  const pageData = sorted.slice(offset, offset + pageSize);

  return {
    population,
    breakdown,
    response: {
      data: pageData,
      page,
      page_size: pageSize,
      total_items: totalItems,
      total_pages: totalPages,
      meta: {
        run_id: options.runId || "",
        stage: "cv-generation",
        result_bucket: resultBucket,
        search,
        total_evaluated: breakdown.total,
        passed: breakdown.passed,
        rejected: breakdown.rejected,
        skipped: breakdown.skipped,
      },
    },
  };
}

export function mergeCvJobsResponses(
  generationRes: PaginationEnvelope<RunJobItem, RunJobsPaginationMeta>,
  analysisRes?: PaginationEnvelope<RunJobItem, RunJobsPaginationMeta> | null,
  options?: CvMergedQueryOptions
): PaginationEnvelope<ProjectedRunJobItem, RunJobsPaginationMeta> {
  if (!analysisRes) {
    const { response } = buildMergedCvJobsPage(generationRes.data || [], [], {
      page: generationRes.page,
      pageSize: generationRes.page_size,
      resultBucket: options?.resultBucket ?? generationRes.meta?.result_bucket,
      search: options?.search ?? generationRes.meta?.search,
      sort: options?.sort,
      jobTitleInclude: options?.jobTitleInclude,
      jobTitleExclude: options?.jobTitleExclude,
      runId: options?.runId ?? generationRes.meta?.run_id,
    });
    const allOnSinglePage = (generationRes.total_pages || 1) <= 1;
    if (allOnSinglePage) {
      return response;
    }
    return {
      ...generationRes,
      data: mergeCvStageJobs([], generationRes.data || []),
      meta: {
        ...(generationRes.meta || {}),
        stage: "cv-generation",
      } as RunJobsPaginationMeta,
    };
  }

  const allOnSinglePage =
    (generationRes.total_pages || 1) <= 1 && (analysisRes.total_pages || 1) <= 1;

  if (allOnSinglePage) {
    const { response } = buildMergedCvJobsPage(
      generationRes.data || [],
      analysisRes.data || [],
      {
        page: generationRes.page || analysisRes.page || 1,
        pageSize: generationRes.page_size || analysisRes.page_size || 10,
        resultBucket: options?.resultBucket ?? generationRes.meta?.result_bucket ?? analysisRes.meta?.result_bucket,
        search: options?.search ?? generationRes.meta?.search ?? analysisRes.meta?.search,
        sort: options?.sort,
        jobTitleInclude: options?.jobTitleInclude,
        jobTitleExclude: options?.jobTitleExclude,
        runId: options?.runId ?? generationRes.meta?.run_id ?? analysisRes.meta?.run_id,
      }
    );
    return {
      ...response,
      meta: {
        ...(analysisRes.meta || {}),
        ...(generationRes.meta || {}),
        ...response.meta,
      } as RunJobsPaginationMeta,
    };
  }

  const mergedData = mergeCvStageJobs(analysisRes.data || [], generationRes.data || []);
  const genTotal = generationRes.total_items || 0;
  const analysisTotal = analysisRes.total_items || 0;
  const primaryMeta = genTotal > 0 ? generationRes.meta : analysisRes.meta;
  const primaryTotal = Math.max(genTotal, analysisTotal, mergedData.length);
  return {
    data: mergedData,
    page: generationRes.page || analysisRes.page || 1,
    page_size: generationRes.page_size || analysisRes.page_size || 10,
    total_items: primaryTotal,
    total_pages: Math.max(generationRes.total_pages || 1, analysisRes.total_pages || 1, 1),
    meta: {
      ...(primaryMeta || {}),
      stage: "cv-generation",
      total_evaluated: Number(primaryMeta?.total_evaluated ?? primaryTotal),
      passed: Number(primaryMeta?.passed ?? 0),
      rejected: Number(primaryMeta?.rejected ?? 0),
      skipped: Number(primaryMeta?.skipped ?? 0),
    } as RunJobsPaginationMeta,
  };
}

function isJobPdfFailed(job: RunJobItem): boolean {
  const genStatus = normalizeStatus(job.latest_cv_generation_status);
  const pdfStatus = normalizeStatus(job.pdf_status);
  if (genStatus === "pdf_failed" || pdfStatus === "failed") {
    return true;
  }
  const caps = resolveJobCvCapabilities(job);
  return caps.mdAvailable && !caps.pdfAvailable;
}

type CvJobOutcomeCategory =
  | "running"
  | "accepted"
  | "pdf_failed"
  | "review_required"
  | "failed"
  | "analysis_only"
  | "skipped";

/**
 * Classify a single run-job into one mutually exclusive combined-stage bucket.
 * Precedence: active/queued -> skipped -> pdf_failed (accepted MD, PDF unavailable)
 * -> review-required -> failed -> PDF-unavailable MD -> accepted -> pending ->
 * analysis-only -> result_bucket fallback -> running.
 */
function classifyCvJobOutcome(job: RunJobItem): {
  category: CvJobOutcomeCategory;
  bucket: "passed" | "rejected" | "none";
} {
  const status = normalizeStatus(job.status);
  const genStatus = normalizeStatus(job.latest_cv_generation_status);
  const pdfStatus = normalizeStatus(job.pdf_status);
  const reviewState = normalizeStatus(job.latest_cv_review_state);
  const stageId = normalizeStatus(job.stage_id ?? job.current_stage_id);
  const caps = resolveJobCvCapabilities(job);
  const hasUsableMd = caps.mdAvailable;

  if (
    status === "running" ||
    status === "queued" ||
    status === "cancelling" ||
    genStatus === "running" ||
    genStatus === "queued" ||
    genStatus === "cancelling"
  ) {
    return { category: "running", bucket: "none" };
  }

  if (status === "skipped") {
    return { category: "skipped", bucket: "none" };
  }

  // Treat pdf_failed as accepted Markdown without verified PDF, never failed or review-only.
  if (status === "pdf_failed" || genStatus === "pdf_failed") {
    return { category: "pdf_failed", bucket: "passed" };
  }

  const isReviewRequired =
    status === "review_required" ||
    genStatus === "review_required" ||
    reviewState === "review_required" ||
    job.capabilities?.review_cv === true;
  if (isReviewRequired) {
    return {
      category: "review_required",
      bucket: hasUsableMd || job.result_bucket === "passed" ? "passed" : "rejected",
    };
  }

  const isFailed =
    status === "failed" ||
    status === "rejected" ||
    status === "blocked" ||
    genStatus === "generation_failed" ||
    genStatus === "validation_failed" ||
    genStatus === "persistence_failed";
  if (isFailed) {
    return { category: "failed", bucket: "rejected" };
  }

  if (pdfStatus === "failed" || isJobPdfFailed(job)) {
    return { category: "pdf_failed", bucket: "passed" };
  }

  if (
    status === "generated" ||
    genStatus === "generated" ||
    status === "accepted" ||
    genStatus === "accepted" ||
    hasUsableMd
  ) {
    return { category: "accepted", bucket: "passed" };
  }

  if (status === "pending") {
    return { category: "running", bucket: "none" };
  }

  if (stageId === "cv-analysis") {
    return {
      category: "analysis_only",
      bucket: job.result_bucket === "rejected" ? "rejected" : "passed",
    };
  }

  if (job.result_bucket === "passed" || status === "passed") {
    return { category: "accepted", bucket: "passed" };
  }

  if (job.result_bucket === "rejected") {
    return { category: "failed", bucket: "rejected" };
  }

  return { category: "running", bucket: "none" };
}

export function summarizeCvJobOutcomes(jobs: RunJobItem[]): CvOutcomeBreakdown {
  const seenIds = new Set<string>();
  const hasDuplicates = jobs.some((job) => {
    if (!job?.run_job_id) return false;
    if (seenIds.has(job.run_job_id)) return true;
    seenIds.add(job.run_job_id);
    return false;
  });

  const uniqueJobs = hasDuplicates
    ? mergeCvStageJobs(
        jobs.filter((j) => normalizeStatus(j.stage_id ?? j.current_stage_id) === "cv-analysis"),
        jobs.filter((j) => normalizeStatus(j.stage_id ?? j.current_stage_id) !== "cv-analysis")
      )
    : jobs.filter((j) => Boolean(j?.run_job_id));

  const breakdown: CvOutcomeBreakdown = {
    total: uniqueJobs.length,
    passed: 0,
    rejected: 0,
    skipped: 0,
    accepted: 0,
    review_required: 0,
    pdf_failed: 0,
    failed: 0,
    analysis_only: 0,
    running: 0,
  };

  for (const job of uniqueJobs) {
    const { category, bucket } = classifyCvJobOutcome(job);
    breakdown[category] += 1;
    if (bucket === "passed") {
      breakdown.passed += 1;
    } else if (bucket === "rejected") {
      breakdown.rejected += 1;
    }
  }

  return breakdown;
}

function hasWarningFlag(stage: RunStageResource | undefined, keys: string[]): boolean {
  if (!stage?.warnings || typeof stage.warnings !== "object") return false;
  for (const key of keys) {
    if (stage.warnings[key]) return true;
  }
  return false;
}

function formatCvBreakdownDetail(breakdown: CvOutcomeBreakdown): string {
  const parts: string[] = [];
  if (breakdown.running > 0) parts.push(`${breakdown.running} active`);
  if (breakdown.accepted > 0) parts.push(`${breakdown.accepted} CV ready`);
  if (breakdown.pdf_failed > 0) parts.push(`${breakdown.pdf_failed} PDF unavailable`);
  if (breakdown.review_required > 0) parts.push(`${breakdown.review_required} review required`);
  if (breakdown.failed > 0) parts.push(`${breakdown.failed} failed`);
  if (breakdown.analysis_only > 0) parts.push(`${breakdown.analysis_only} analysis only`);
  if (breakdown.skipped > 0) parts.push(`${breakdown.skipped} skipped`);
  return parts.join(" · ");
}

interface CombinedStatusProjection {
  status: RunStageStatus;
  displayLabel?: string;
  detail?: string;
  analysisOnly: boolean;
  hasGeneratedCv: boolean;
}

function resolveCombinedStatusFromBreakdown(
  breakdown: CvOutcomeBreakdown,
  ctx: {
    analysisStatus: string;
    genStatus: string;
    runIsActive: boolean;
    hasGeneratedCv: boolean;
  }
): CombinedStatusProjection {
  const { analysisStatus, genStatus, runIsActive, hasGeneratedCv } = ctx;
  const total = breakdown.total;
  const acceptedTotal = breakdown.accepted + breakdown.pdf_failed;
  const terminalCount = total - breakdown.running;
  const analysisDone =
    analysisStatus === "succeeded" ||
    analysisStatus === "warning" ||
    analysisStatus === "partial";
  const generationPendingOrQueued = genStatus === "queued" || genStatus === "pending";
  const stageActive =
    analysisStatus === "running" ||
    analysisStatus === "queued" ||
    genStatus === "running" ||
    genStatus === "queued";
  const generationQueuedAfterAnalysis = analysisDone && generationPendingOrQueued && runIsActive;

  // 1. All skipped => Skipped
  if (breakdown.skipped === total) {
    return {
      status: "skipped",
      displayLabel: "Skipped",
      analysisOnly: false,
      hasGeneratedCv: false,
    };
  }

  // 2. Active/queued jobs present
  if (breakdown.running > 0) {
    if (terminalCount > 0) {
      return {
        status: "partial",
        displayLabel: "Partial",
        detail: formatCvBreakdownDetail(breakdown),
        analysisOnly: false,
        hasGeneratedCv,
      };
    }
    return {
      status: "running",
      displayLabel: "Running",
      detail:
        analysisStatus === "running" || analysisStatus === "queued"
          ? "CV Analysis running"
          : genStatus === "queued"
          ? "CV Generation queued"
          : "CV Generation running",
      analysisOnly: false,
      hasGeneratedCv,
    };
  }

  // 3. Stage itself still active while terminal job outcomes exist => Partial
  if (stageActive) {
    return {
      status: "partial",
      displayLabel: "Partial",
      detail: formatCvBreakdownDetail(breakdown),
      analysisOnly: false,
      hasGeneratedCv,
    };
  }

  // 4. Generation queued after analysis in an active run
  if (generationQueuedAfterAnalysis) {
    if (
      acceptedTotal > 0 ||
      breakdown.failed > 0 ||
      breakdown.review_required > 0 ||
      breakdown.skipped > 0
    ) {
      return {
        status: "partial",
        displayLabel: "Partial",
        detail: formatCvBreakdownDetail(breakdown),
        analysisOnly: false,
        hasGeneratedCv,
      };
    }
    return {
      status: "running",
      displayLabel: "Running",
      detail: "CV Generation queued",
      analysisOnly: false,
      hasGeneratedCv: false,
    };
  }

  // 5. Without active jobs: all failed => Failed
  if (breakdown.failed === total) {
    return {
      status: "failed",
      displayLabel: "Failed",
      detail: `${breakdown.failed} job${breakdown.failed === 1 ? "" : "s"} failed`,
      analysisOnly: false,
      hasGeneratedCv,
    };
  }

  // 6. Without active jobs: all review-required => Review-required
  if (breakdown.review_required === total) {
    return {
      status: "partial",
      displayLabel: "Review-required",
      detail: `${breakdown.review_required} job${breakdown.review_required === 1 ? "" : "s"} require review`,
      analysisOnly: false,
      hasGeneratedCv,
    };
  }

  // 7. Any failed or review-required mixture with another outcome => Partial
  if (breakdown.failed > 0 || breakdown.review_required > 0) {
    return {
      status: "partial",
      displayLabel: "Partial",
      detail: formatCvBreakdownDetail(breakdown),
      analysisOnly: false,
      hasGeneratedCv,
    };
  }

  // 8. All accepted (verified PDF and/or accepted Markdown with PDF unavailable) => Completed
  if (acceptedTotal === total) {
    if (analysisStatus === "failed" || genStatus === "failed") {
      return {
        status: "partial",
        displayLabel: "Partial",
        detail: "Partial: generated CVs with stage failure",
        analysisOnly: false,
        hasGeneratedCv,
      };
    }
    let detail: string | undefined;
    if (breakdown.pdf_failed > 0 && breakdown.accepted === 0) {
      detail = "CV available · PDF unavailable";
    } else if (breakdown.pdf_failed > 0) {
      detail = `${breakdown.accepted} CV ready · ${breakdown.pdf_failed} PDF unavailable`;
    }
    return {
      status: "succeeded",
      displayLabel: "Completed",
      detail,
      analysisOnly: false,
      hasGeneratedCv: true,
    };
  }

  // 9. All analysis-only => Completed (never invents a generated CV)
  if (breakdown.analysis_only === total) {
    if (analysisStatus === "failed") {
      const status: RunStageStatus = breakdown.passed > 0 ? "partial" : "failed";
      return {
        status,
        displayLabel: status === "failed" ? "Failed" : "Partial",
        detail:
          status === "failed"
            ? "CV Analysis failed before generation"
            : "Analysis only · stage failed",
        analysisOnly: true,
        hasGeneratedCv: false,
      };
    }
    return {
      status: "succeeded",
      displayLabel: "Completed",
      detail: "Analysis only · no generated CV",
      analysisOnly: true,
      hasGeneratedCv: false,
    };
  }

  // 10. Every other mixture (e.g. accepted+skipped, accepted+analysis-only, analysis-only+skipped) => Partial
  return {
    status: "partial",
    displayLabel: "Partial",
    detail: formatCvBreakdownDetail(breakdown),
    analysisOnly: false,
    hasGeneratedCv,
  };
}

function combineCvStages(
  cvAnalysis: RunStageResource | undefined,
  cvGeneration: RunStageResource | undefined,
  options?: { run?: PipelineRunResource | null; cvJobs?: RunJobItem[]; cvBreakdown?: CvOutcomeBreakdown | null }
): ProjectedRunStageResource | null {
  const cvJobs = options?.cvJobs;
  const cvBreakdown = options?.cvBreakdown;
  if (!cvAnalysis && !cvGeneration && !cvBreakdown && (!cvJobs || cvJobs.length === 0)) {
    return null;
  }

  const backendStageIds: RunStageId[] = [];
  const sourceStages: RunStageResource[] = [];
  if (cvAnalysis) {
    backendStageIds.push("cv-analysis");
    sourceStages.push(cvAnalysis);
  }
  if (cvGeneration) {
    backendStageIds.push("cv-generation");
    sourceStages.push(cvGeneration);
  }

  const analysisStatus = normalizeStatus(cvAnalysis?.status);
  const genStatus = normalizeStatus(cvGeneration?.status);
  const runStatus = normalizeStatus(options?.run?.backend_status);
  const runIsActive = ACTIVE_RUN_STATUSES.has(runStatus);
  const breakdown =
    cvBreakdown ??
    (cvJobs && cvJobs.length > 0 ? summarizeCvJobOutcomes(cvJobs) : undefined);

  const mergedWarnings: Record<string, unknown> = {
    ...(cvAnalysis?.warnings || {}),
    ...(cvGeneration?.warnings || {}),
  };

  const resultsAvailable = Boolean(
    cvGeneration?.results_available ||
      cvAnalysis?.results_available ||
      (breakdown && breakdown.total > 0) ||
      (cvJobs && cvJobs.length > 0)
  );

  // Non-duplicated stage-level fallback counts when per-job array isn't supplied.
  const stageCounts = breakdown
    ? { passed: breakdown.passed, rejected: breakdown.rejected }
    : cvGeneration?.results_available
    ? {
        passed: Number(cvGeneration.recomputed_counts?.passed || 0),
        rejected:
          Number(cvAnalysis?.recomputed_counts?.rejected || 0) +
          Number(cvGeneration.recomputed_counts?.rejected || 0),
      }
    : cvAnalysis?.results_available
    ? {
        passed: Number(cvAnalysis.recomputed_counts?.passed || 0),
        rejected: Number(cvAnalysis.recomputed_counts?.rejected || 0),
      }
    : undefined;

  let status: RunStageStatus = "pending";
  let displayLabel: string | undefined;
  let detail: string | undefined;
  let analysisOnly = false;
  let hasGeneratedCv = Boolean(
    (breakdown && (breakdown.accepted > 0 || breakdown.pdf_failed > 0)) ||
      (options?.run?.counts?.cvs_generated && options.run.counts.cvs_generated > 0)
  );

  const analysisDone =
    analysisStatus === "succeeded" ||
    analysisStatus === "warning" ||
    analysisStatus === "partial";
  const generationPendingOrQueued = genStatus === "queued" || genStatus === "pending";

  if (breakdown && breakdown.total > 0) {
    const projected = resolveCombinedStatusFromBreakdown(breakdown, {
      analysisStatus,
      genStatus,
      runIsActive,
      hasGeneratedCv,
    });
    status = projected.status;
    displayLabel = projected.displayLabel;
    detail = projected.detail;
    analysisOnly = projected.analysisOnly;
    hasGeneratedCv = projected.hasGeneratedCv;
  } else if (analysisStatus === "running" || analysisStatus === "queued") {
    status = "running";
    displayLabel = "Running";
    detail = "CV Analysis running";
  } else if (genStatus === "running" || genStatus === "queued") {
    status = "running";
    displayLabel = "Running";
    detail = genStatus === "queued" ? "CV Generation queued" : "CV Generation running";
  } else if (analysisDone && generationPendingOrQueued && runIsActive) {
    status = "running";
    displayLabel = "Running";
    detail = "CV Generation queued";
  } else if (genStatus === "cancelled" || (!cvGeneration && analysisStatus === "cancelled")) {
    status = "cancelled";
    displayLabel = "Cancelled";
  } else if (
    (!cvGeneration ||
      ((genStatus === "pending" || (genStatus === "skipped" && analysisStatus !== "skipped")) &&
        !cvGeneration.results_available)) &&
    cvAnalysis &&
    !hasGeneratedCv
  ) {
    // Analysis-only historical or early-stopped run without per-job array
    analysisOnly = true;
    hasGeneratedCv = false;
    if (analysisStatus === "failed") {
      status = "failed";
      displayLabel = "Failed";
      detail = "CV Analysis failed before generation";
    } else if (analysisStatus === "skipped") {
      status = "skipped";
      displayLabel = "Skipped";
      detail = "CV Analysis skipped";
    } else if (analysisStatus === "partial" || analysisStatus === "warning") {
      status = analysisStatus as RunStageStatus;
      displayLabel = status === "partial" ? "Partial" : "Warning";
      detail = "Analysis only · no generated CV";
    } else if (analysisStatus === "succeeded") {
      status = "succeeded";
      displayLabel = "Completed";
      detail = "Analysis only · no generated CV";
    } else {
      status = (cvAnalysis.status || "pending") as RunStageStatus;
      displayLabel = status === "pending" ? "Pending" : "Completed";
      detail = "Analysis only · no generated CV";
    }
  } else {
    // Stage-level fallback without per-job array
    const pdfFailureWarning = hasWarningFlag(cvGeneration, [
      "pdf_failed",
      "pdf_unavailable",
      "render_failed",
    ]);
    const reviewWarning = hasWarningFlag(cvGeneration, ["review_required"]);

    if (
      (analysisStatus === "skipped" || !cvAnalysis) &&
      (genStatus === "skipped" || !cvGeneration)
    ) {
      status = "skipped";
      displayLabel = "Skipped";
    } else if (analysisStatus === "failed") {
      if (genStatus === "succeeded" || genStatus === "partial" || hasGeneratedCv) {
        status = "partial";
        displayLabel = "Partial";
      } else {
        status = "failed";
        displayLabel = "Failed";
      }
    } else if (genStatus === "failed") {
      status = hasGeneratedCv ? "partial" : "failed";
      displayLabel = hasGeneratedCv ? "Partial" : "Failed";
    } else if (reviewWarning) {
      status = "partial";
      displayLabel = "Review-required";
      detail = "Review required";
    } else if (pdfFailureWarning) {
      status = "succeeded";
      displayLabel = "Completed";
      detail = "CV available · PDF unavailable";
    } else if (genStatus === "partial" || analysisStatus === "partial") {
      status = "partial";
      displayLabel = "Partial";
    } else if (genStatus === "warning" || analysisStatus === "warning") {
      status = "warning";
      displayLabel = "Warning";
    } else if (genStatus === "succeeded") {
      status = "succeeded";
      displayLabel = "Completed";
    } else {
      status = (cvGeneration?.status || cvAnalysis?.status || "pending") as RunStageStatus;
    }
  }

  return {
    stage_id: "cv-generation",
    label: "CV Generation",
    ordinal: 5,
    status,
    warnings: mergedWarnings,
    results_available: resultsAvailable,
    recomputed_counts: stageCounts,
    backend_stage_ids: backendStageIds,
    source_stages: sourceStages,
    display_label: displayLabel,
    detail,
    analysis_only: analysisOnly,
    has_generated_cv: hasGeneratedCv,
    breakdown,
  };
}

/**
 * Project backend stages (including separate cv-analysis and cv-generation) into
 * the 5 visible pipeline stages while retaining backend stage identifiers.
 */
export function projectVisibleStages(
  stages: RunStageResource[] | undefined | null,
  options?: { run?: PipelineRunResource | null; cvJobs?: RunJobItem[]; cvBreakdown?: CvOutcomeBreakdown | null }
): ProjectedRunStageResource[] {
  const stageList = Array.isArray(stages) ? stages : [];
  const byId = new Map<string, RunStageResource>();
  for (const st of stageList) {
    if (st?.stage_id) {
      byId.set(st.stage_id, st);
    }
  }

  const result: ProjectedRunStageResource[] = [];
  for (const spec of VISIBLE_PIPELINE_STAGES) {
    if (spec.stage_id !== "cv-generation") {
      const match = byId.get(spec.stage_id);
      if (match) {
        result.push({
          ...match,
          ordinal: spec.ordinal,
          label: spec.label,
          backend_stage_ids: [match.stage_id],
          source_stages: [match],
        });
      }
      continue;
    }

    const combined = combineCvStages(
      byId.get("cv-analysis"),
      byId.get("cv-generation"),
      options
    );
    if (combined) {
      result.push(combined);
    }
  }

  return result;
}

export const DEFAULT_PAGINATION_CONCURRENCY = 4;

/**
 * Drain all pages of a paginated endpoint without a silent row cap while
 * bounding concurrent in-flight page requests.
 */
export async function fetchAllPaginatedItems<T, M = Record<string, unknown>>(
  fetchPage: (page: number) => Promise<PaginationEnvelope<T, M>>,
  options?: {
    pageSize?: number;
    concurrency?: number;
    signal?: AbortSignal;
    firstPage?: PaginationEnvelope<T, M>;
  }
): Promise<T[]> {
  if (options?.signal?.aborted) {
    const err = new Error("Aborted");
    err.name = "AbortError";
    throw err;
  }
  const defaultPageSize = Math.max(1, options?.pageSize ?? 50);
  const concurrency = Math.max(1, options?.concurrency ?? DEFAULT_PAGINATION_CONCURRENCY);
  const first = options?.firstPage ?? (await fetchPage(1));
  const items: T[] = [...(first.data || [])];
  const pageSizeUsed = Math.max(1, Number(first.page_size || defaultPageSize));
  const totalPages = Math.max(
    1,
    Number(first.total_pages || Math.ceil((first.total_items || items.length) / pageSizeUsed) || 1)
  );
  if (totalPages <= 1) {
    return items;
  }

  const remainingPages = Array.from({ length: totalPages - 1 }, (_, idx) => idx + 2);
  const results = new Array<T[]>(remainingPages.length);
  let nextIndex = 0;

  async function worker(): Promise<void> {
    while (nextIndex < remainingPages.length) {
      if (options?.signal?.aborted) {
        const err = new Error("Aborted");
        err.name = "AbortError";
        throw err;
      }
      const idx = nextIndex++;
      const res = await fetchPage(remainingPages[idx]);
      results[idx] = res.data || [];
    }
  }

  const workerCount = Math.min(concurrency, remainingPages.length);
  await Promise.all(Array.from({ length: workerCount }, () => worker()));
  for (const pageItems of results) {
    items.push(...pageItems);
  }
  return items;
}

export function projectVisibleProgress(
  run?: PipelineRunResource | null,
  visibleStages?: ProjectedRunStageResource[]
): RunProgress {
  const stages = visibleStages ?? projectVisibleStages(run?.stages, { run });
  if (stages.length > 0) {
    const completed = stages.filter((st) =>
      TERMINAL_STAGE_STATUSES.has(normalizeStatus(st.status))
    ).length;
    return {
      completed,
      total: stages.length,
    };
  }
  return {
    completed: Math.max(0, Math.min(
      Number(run?.progress?.completed || 0),
      Math.min(Number(run?.progress?.total || VISIBLE_PIPELINE_STAGES.length), VISIBLE_PIPELINE_STAGES.length)
    )),
    total: Math.min(Number(run?.progress?.total || VISIBLE_PIPELINE_STAGES.length), VISIBLE_PIPELINE_STAGES.length),
  };
}
