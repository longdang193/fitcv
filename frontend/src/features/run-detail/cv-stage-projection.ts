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
      merged.push({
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
      });
    } else if (genJob) {
      merged.push({
        ...genJob,
        stage_id: genJob.stage_id ?? "cv-generation",
        backend_stage_ids: ["cv-generation"],
      });
    } else if (analysisJob) {
      merged.push({
        ...analysisJob,
        stage_id: analysisJob.stage_id ?? "cv-analysis",
        backend_stage_ids: ["cv-analysis"],
      });
    }
  }
  return merged;
}

export function mergeCvJobsResponses(
  generationRes: PaginationEnvelope<RunJobItem, RunJobsPaginationMeta>,
  analysisRes?: PaginationEnvelope<RunJobItem, RunJobsPaginationMeta> | null
): PaginationEnvelope<ProjectedRunJobItem, RunJobsPaginationMeta> {
  if (!analysisRes) {
    const deduped = mergeCvStageJobs([], generationRes.data || []);
    return {
      ...generationRes,
      data: deduped,
    };
  }

  const mergedData = mergeCvStageJobs(analysisRes.data || [], generationRes.data || []);
  const genTotal = generationRes.total_items || 0;
  const analysisTotal = analysisRes.total_items || 0;

  // When both sets fit on a single page, compute exact deduplicated totals;
  // when paginated on the backend, avoid summing the two stage totals.
  const allOnSinglePage =
    (generationRes.total_pages || 1) <= 1 && (analysisRes.total_pages || 1) <= 1;

  if (allOnSinglePage) {
    const breakdown = summarizeCvJobOutcomes(mergedData);
    return {
      data: mergedData,
      page: 1,
      page_size: generationRes.page_size || analysisRes.page_size || 10,
      total_items: mergedData.length,
      total_pages: 1,
      meta: {
        ...(analysisRes.meta || {}),
        ...(generationRes.meta || {}),
        stage: "cv-generation",
        total_evaluated: breakdown.total,
        passed: breakdown.passed,
        rejected: breakdown.rejected,
        skipped: breakdown.skipped,
      } as RunJobsPaginationMeta,
    };
  }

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
  return caps.mdAvailable && job.capabilities?.download_pdf === false;
}

export function summarizeCvJobOutcomes(jobs: RunJobItem[]): CvOutcomeBreakdown {
  const uniqueJobs = mergeCvStageJobs(
    jobs.filter((j) => normalizeStatus(j.stage_id ?? j.current_stage_id) === "cv-analysis"),
    jobs.filter((j) => normalizeStatus(j.stage_id ?? j.current_stage_id) !== "cv-analysis")
  );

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
    const status = normalizeStatus(job.status);
    const genStatus = normalizeStatus(job.latest_cv_generation_status);
    const reviewState = normalizeStatus(job.latest_cv_review_state);
    const stageId = normalizeStatus(job.stage_id ?? job.current_stage_id);
    const caps = resolveJobCvCapabilities(job);
    const hasUsableMd = caps.mdAvailable;

    if (
      status === "running" ||
      status === "queued" ||
      genStatus === "running" ||
      genStatus === "queued"
    ) {
      breakdown.running += 1;
    } else if (status === "skipped") {
      breakdown.skipped += 1;
    } else if (
      status === "review_required" ||
      genStatus === "review_required" ||
      reviewState === "review_required" ||
      job.capabilities?.review_cv === true
    ) {
      breakdown.review_required += 1;
      if (hasUsableMd || job.result_bucket === "passed") {
        breakdown.passed += 1;
      } else {
        breakdown.rejected += 1;
      }
    } else if (
      status === "failed" ||
      status === "rejected" ||
      status === "blocked" ||
      genStatus === "generation_failed" ||
      genStatus === "validation_failed" ||
      genStatus === "persistence_failed"
    ) {
      breakdown.failed += 1;
      breakdown.rejected += 1;
    } else if (isJobPdfFailed(job)) {
      breakdown.pdf_failed += 1;
      breakdown.passed += 1;
    } else if (status === "generated" || genStatus === "generated" || hasUsableMd) {
      breakdown.accepted += 1;
      breakdown.passed += 1;
    } else if (stageId === "cv-analysis" && status === "passed") {
      breakdown.analysis_only += 1;
      breakdown.passed += 1;
    } else if (job.result_bucket === "passed" || status === "passed") {
      breakdown.accepted += 1;
      breakdown.passed += 1;
    } else if (job.result_bucket === "rejected") {
      breakdown.failed += 1;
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

function combineCvStages(
  cvAnalysis: RunStageResource | undefined,
  cvGeneration: RunStageResource | undefined,
  options?: { run?: PipelineRunResource | null; cvJobs?: RunJobItem[] }
): ProjectedRunStageResource | null {
  const cvJobs = options?.cvJobs;
  if (!cvAnalysis && !cvGeneration && (!cvJobs || cvJobs.length === 0)) {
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
  const breakdown = cvJobs && cvJobs.length > 0 ? summarizeCvJobOutcomes(cvJobs) : undefined;

  const mergedWarnings: Record<string, unknown> = {
    ...(cvAnalysis?.warnings || {}),
    ...(cvGeneration?.warnings || {}),
  };

  const resultsAvailable = Boolean(
    cvGeneration?.results_available ||
      cvAnalysis?.results_available ||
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

  const hasQueuedOrRunningJob = Boolean(breakdown && breakdown.running > 0);
  const analysisDone =
    analysisStatus === "succeeded" ||
    analysisStatus === "warning" ||
    analysisStatus === "partial";
  const generationPendingOrQueued = genStatus === "queued" || genStatus === "pending";

  // 1. Running precedence: analysis running or generation queued/running
  if (analysisStatus === "running" || analysisStatus === "queued") {
    status = "running";
    displayLabel = "Running";
    detail = "CV Analysis running";
  } else if (genStatus === "running" || genStatus === "queued") {
    status = "running";
    displayLabel = "Running";
    detail = genStatus === "queued" ? "CV Generation queued" : "CV Generation running";
  } else if (
    hasQueuedOrRunningJob ||
    (analysisDone && generationPendingOrQueued && runIsActive)
  ) {
    status = "running";
    displayLabel = "Running";
    detail = "CV Generation queued";
  } else if (
    (genStatus === "cancelled" || (!cvGeneration && analysisStatus === "cancelled")) &&
    (!breakdown || (breakdown.accepted === 0 && breakdown.pdf_failed === 0 && breakdown.review_required === 0))
  ) {
    status = "cancelled";
    displayLabel = "Cancelled";
  } else if (
    (!cvGeneration ||
      ((genStatus === "pending" || (genStatus === "skipped" && analysisStatus !== "skipped")) &&
        !cvGeneration.results_available)) &&
    cvAnalysis &&
    !hasGeneratedCv &&
    (!breakdown ||
      (breakdown.accepted === 0 &&
        breakdown.pdf_failed === 0 &&
        breakdown.review_required === 0))
  ) {
    // Analysis-only historical or early-stopped run
    analysisOnly = true;
    hasGeneratedCv = false;
    if (analysisStatus === "failed") {
      status = breakdown && breakdown.passed > 0 ? "partial" : "failed";
    } else if (analysisStatus === "skipped") {
      status = "skipped";
    } else if (analysisStatus === "partial" || analysisStatus === "warning") {
      status = analysisStatus as RunStageStatus;
    } else if (analysisStatus === "succeeded") {
      status = "succeeded";
    } else {
      status = (cvAnalysis.status || "pending") as RunStageStatus;
    }
    displayLabel = status === "failed" ? "Failed" : status === "skipped" ? "Skipped" : "Analysis Only";
    detail =
      status === "failed"
        ? "CV Analysis failed before generation"
        : status === "skipped"
        ? "CV Analysis skipped"
        : "Analysis only · no generated CV";
  } else if (breakdown && breakdown.total > 0) {
    // Authoritative per-job outcomes exist
    const hasPositiveCv = breakdown.accepted > 0 || breakdown.pdf_failed > 0;
    const hasUnresolved =
      breakdown.review_required > 0 || breakdown.failed > 0 || breakdown.analysis_only > 0;

    if (breakdown.skipped === breakdown.total) {
      status = "skipped";
      displayLabel = "Skipped";
    } else if (hasPositiveCv && hasUnresolved) {
      status = "partial";
      displayLabel = "Partial";
      const parts: string[] = [];
      if (breakdown.accepted > 0) parts.push(`${breakdown.accepted} CV ready`);
      if (breakdown.pdf_failed > 0) parts.push(`${breakdown.pdf_failed} PDF unavailable`);
      if (breakdown.review_required > 0) parts.push(`${breakdown.review_required} review required`);
      if (breakdown.failed > 0) parts.push(`${breakdown.failed} failed`);
      if (breakdown.analysis_only > 0) parts.push(`${breakdown.analysis_only} analysis only`);
      detail = parts.join(" · ");
    } else if (breakdown.review_required > 0) {
      status = "partial";
      displayLabel = "Review Required";
      detail = `${breakdown.review_required} job${breakdown.review_required === 1 ? "" : "s"} require review`;
    } else if (breakdown.pdf_failed > 0) {
      status = analysisStatus === "failed" || genStatus === "failed" ? "partial" : "warning";
      displayLabel = "CV Available · PDF Unavailable";
      detail = "CV available · PDF unavailable";
    } else if (breakdown.failed > 0) {
      status = "failed";
      displayLabel = "Failed";
      detail = `${breakdown.failed} job${breakdown.failed === 1 ? "" : "s"} failed`;
    } else if (breakdown.accepted > 0) {
      if (analysisStatus === "failed" || genStatus === "failed") {
        status = "partial";
        displayLabel = "Partial";
        detail = "Partial: generated CVs with stage failure";
      } else {
        status = "succeeded";
        displayLabel = "Succeeded";
      }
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
      displayLabel = "Review Required";
      detail = "Review required";
    } else if (pdfFailureWarning) {
      status = "warning";
      displayLabel = "CV Available · PDF Unavailable";
      detail = "CV available · PDF unavailable";
    } else if (genStatus === "partial" || analysisStatus === "partial") {
      status = "partial";
      displayLabel = "Partial";
    } else if (genStatus === "warning" || analysisStatus === "warning") {
      status = "warning";
      displayLabel = "Warning";
    } else if (genStatus === "succeeded") {
      status = "succeeded";
      displayLabel = "Succeeded";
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
  options?: { run?: PipelineRunResource | null; cvJobs?: RunJobItem[] }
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
    completed: Number(run?.progress?.completed || 0),
    total: Math.min(Number(run?.progress?.total || VISIBLE_PIPELINE_STAGES.length), VISIBLE_PIPELINE_STAGES.length),
  };
}
