import React, { useState, useEffect, useRef, useCallback, useMemo } from "react";
import {
  Button,
  StatusBadge,
  StatusVariant,
  LoadingState,
  EmptyState,
  ErrorState,
  Dialog,
  Field,
} from "../../components";
import { formatDisplayValue, formatIdentifier, formatTimestamp } from "../../lib/format";
import { parsePipelineResultTitleFilters } from "./title-filters";
import {
  fetchRun,
  fetchRunJobs,
  extractRequiredJobSkills,
  fetchRunEvents,
  reconcileRun,
  recoverRunEvents,
  cancelRun,
  archiveRun,
  unarchiveRun,
  downloadDebugBundle,
  exportRunJobsCsv,
  exportRunJobsFull,
} from "../runs/api";
import {
  PipelineRunResource,
  RunJobItem,
  RunEventsPage,
  RunEventRecord,
  RunStageId,
  RunStageResource,
  isRunPollingActive,
} from "../runs/types";
import { setJobBookmark, clearJobBookmark } from "../job-evaluation/api";
import { PipelineOutcome } from "../job-evaluation/components/PipelineOutcome";
import {
  downloadCvVersion,
  downloadCvPdf,
  downloadJobCvArchive,
  generateManualCvVersion,
  regenerateCvVersion,
  retryCvPdf,
  resolveJobCvCapabilities,
  ResolvedJobCvCapabilities,
} from "../cv-review/api";
import { CvReviewUncertainty } from "../cv-review/types";
import { notificationStore } from "../../lib/notifications";
import { getApiErrorMessage } from "../../lib/api-client";
import {
  DEFAULT_PAGINATION_CONCURRENCY,
  VISIBLE_PIPELINE_STAGES,
  CvMergedPopulationResult,
  CvOutcomeBreakdown,
  ProjectedRunJobItem,
  fetchAllPaginatedItems,
  parseCvOutcomeBreakdown,
  projectVisibleProgress,
  projectVisibleStages,
  resolveJobCvOutcome,
  resolveVisibleDefaultResultsStage,
  summarizeCvJobOutcomes,
} from "./cv-stage-projection";
import { EventConsole } from "./components/EventConsole";
import { FilterTabs } from "./components/FilterTabs";

export interface RunDetailPageProps {
  runId: string;
  onBack: () => void;
  initialRun?: PipelineRunResource;
  initialJobs?: RunJobItem[];
}

export function getPendingCvReviewUncertainty(
  uncertainties: CvReviewUncertainty[]
): CvReviewUncertainty | undefined {
  return uncertainties.find((uncertainty) => {
    if (uncertainty.is_actionable !== undefined) return uncertainty.is_actionable;
    const resolutionStatus = String(uncertainty.resolution_status || uncertainty.resolution_action || "").toLowerCase();
    return ![
      "resolved_with_answer",
      "confirmed_omit",
      "override_block",
      "resolve_with_answer",
      "confirm_omit",
    ].includes(resolutionStatus);
  });
}

const statusMap: Record<string, { variant: StatusVariant; label: string }> = {
  queued: { variant: "neutral", label: "Queued" },
  running: { variant: "info", label: "Running" },
  awaiting_continue: { variant: "warn", label: "Awaiting Continue" },
  cancelling: { variant: "warn", label: "Cancelling" },
  succeeded: { variant: "success", label: "Succeeded" },
  failed: { variant: "danger", label: "Failed" },
  cancelled: { variant: "neutral", label: "Cancelled" },
};

const PAGE_SIZE_OPTIONS = [10, 20, 50];
export const RESULTS_FILTER_DEBOUNCE_MS = 1000;
const CV_POPULATION_PAGE_SIZE = 50;
const RECONCILE_THROTTLE_MS = 30_000;
const RECOVER_EVENTS_COOLDOWN_MS = 30_000;
const QUEUED_ORPHAN_ELIGIBLE_MS = 10_000;
const RUNNING_ORPHAN_ELIGIBLE_MS = 300_000;

export function isRunOrphanReconcileEligible(
  run: PipelineRunResource | null | undefined,
  nowMs = Date.now()
): boolean {
  if (!run) return false;
  if (
    run.backend_status !== "queued" &&
    run.backend_status !== "running" &&
    run.backend_status !== "cancelling"
  ) {
    return false;
  }
  const anchorRaw =
    run.backend_status === "running" || run.backend_status === "cancelling"
      ? run.started_at || run.created_at
      : run.created_at;
  if (!anchorRaw) return false;
  const anchorMs = Date.parse(anchorRaw);
  if (!Number.isFinite(anchorMs)) return false;
  const eligibleAfterMs =
    run.backend_status === "running" || run.backend_status === "cancelling"
      ? RUNNING_ORPHAN_ELIGIBLE_MS
      : QUEUED_ORPHAN_ELIGIBLE_MS;
  return nowMs - anchorMs >= eligibleAfterMs;
}

export function mergeRunEvents(
  existing: RunEventRecord[],
  incoming: RunEventRecord[]
): RunEventRecord[] {
  const byId = new Map<string, RunEventRecord>();
  for (const ev of existing) {
    if (ev?.event_id) {
      byId.set(ev.event_id, ev);
    }
  }
  for (const ev of incoming) {
    if (ev?.event_id) {
      byId.set(ev.event_id, ev);
    }
  }
  const merged = Array.from(byId.values());
  merged.sort((a, b) => {
    const rawA = String(a.time || (a as any).recorded_at || "");
    const rawB = String(b.time || (b as any).recorded_at || "");
    const msA = Date.parse(rawA);
    const msB = Date.parse(rawB);
    if (Number.isFinite(msA) && Number.isFinite(msB)) {
      if (msA !== msB) return msA - msB;
    } else if (rawA !== rawB) {
      return rawA < rawB ? -1 : 1;
    }
    if (a.event_id === b.event_id) return 0;
    return a.event_id < b.event_id ? -1 : 1;
  });
  return merged;
}

export function getCvStageStateKey(run: PipelineRunResource | null | undefined): string {
  if (!run) return "";
  const cvAnalysis = run.stages?.find((st) => st.stage_id === "cv-analysis");
  const cvGen = run.stages?.find((st) => st.stage_id === "cv-generation");
  const stageKey = (st?: RunStageResource) =>
    st
      ? `${st.status}:${st.results_available ? 1 : 0}:${st.recomputed_counts?.passed ?? ""}:${st.recomputed_counts?.rejected ?? ""}:${JSON.stringify(st.warnings || {})}`
      : "none";
  return `${run.run_id}|${run.backend_status}|${run.counts?.total ?? ""}|${run.counts?.cvs_generated ?? ""}|${run.counts?.passed ?? ""}|${run.counts?.rejected ?? ""}|${run.counts?.skipped ?? ""}|${stageKey(cvAnalysis)}|${stageKey(cvGen)}`;
}

async function fetchAllStageRunJobs(
  runId: string,
  stage: "cv-generation" | "cv-analysis",
  signal?: AbortSignal,
  firstPage?: Awaited<ReturnType<typeof fetchRunJobs>>
): Promise<RunJobItem[]> {
  return fetchAllPaginatedItems(
    (page) =>
      fetchRunJobs(runId, {
        page,
        page_size: CV_POPULATION_PAGE_SIZE,
        stage,
        result_bucket: "all",
        search: "",
        sort: "score_desc",
        signal,
      }),
    {
      pageSize: CV_POPULATION_PAGE_SIZE,
      concurrency: DEFAULT_PAGINATION_CONCURRENCY,
      signal,
      firstPage,
    }
  );
}

/**
 * Load a paginated page from the backend's canonical merged `cv-generation`
 * query (which includes `cv-analysis` fallback) and ensure the unfiltered
 * outcome breakdown reflects the full CV population without silent row caps.
 */
export async function loadMergedCvJobsPage(
  runId: string,
  options: {
    includeAnalysis?: boolean;
    page: number;
    pageSize: number;
    resultBucket: string;
    search: string;
    sort: "score_desc" | "title_asc";
    jobTitleInclude: string[];
    jobTitleExclude: string[];
    cachedPopulation?: RunJobItem[] | null;
    signal?: AbortSignal;
  }
): Promise<CvMergedPopulationResult> {
  const response = await fetchRunJobs(runId, {
    page: options.page,
    page_size: options.pageSize,
    stage: "cv-generation",
    result_bucket: options.resultBucket,
    search: options.search,
    sort: options.sort,
    job_title_include: options.jobTitleInclude,
    job_title_exclude: options.jobTitleExclude,
    signal: options.signal,
  });

  const serverBreakdown = parseCvOutcomeBreakdown(response.meta?.cv_outcomes);
  if (serverBreakdown !== null) {
    return {
      population: response.data || [],
      breakdown: serverBreakdown,
      response: {
        ...response,
        meta: response.meta ?? {
          run_id: runId,
          stage: "cv-generation",
          result_bucket: options.resultBucket,
          search: options.search,
          total_evaluated: serverBreakdown.total,
          cv_outcomes: serverBreakdown,
          passed: serverBreakdown.passed,
          rejected: serverBreakdown.rejected,
          skipped: serverBreakdown.skipped,
        },
      },
      fromMetaOutcomes: true,
    };
  }

  const isUnfiltered =
    options.resultBucket === "all" &&
    !options.search.trim() &&
    options.jobTitleInclude.length === 0 &&
    options.jobTitleExclude.length === 0;

  let population: ProjectedRunJobItem[];
  if (isUnfiltered && (response.total_pages || 1) <= 1) {
    population = response.data || [];
  } else if (Array.isArray(options.cachedPopulation)) {
    population = options.cachedPopulation;
  } else {
    const canReuseFirstPage =
      isUnfiltered && options.page === 1 && options.pageSize === CV_POPULATION_PAGE_SIZE;
    population = await fetchAllStageRunJobs(
      runId,
      "cv-generation",
      options.signal,
      canReuseFirstPage ? response : undefined
    );
  }

  const breakdown = summarizeCvJobOutcomes(population);
  return {
    population,
    breakdown,
    response: {
      ...response,
      meta: response.meta ?? {
        run_id: runId,
        stage: "cv-generation",
        result_bucket: options.resultBucket,
        search: options.search,
        total_evaluated: breakdown.total,
        passed: breakdown.passed,
        rejected: breakdown.rejected,
        skipped: breakdown.skipped,
      },
    },
    fromMetaOutcomes: false,
  };
}

export function isTerminalRunStatus(status: string): boolean {
  return ["succeeded", "failed", "cancelled"].includes(status);
}

export function resolveDefaultResultsStage(
  run?: Pick<PipelineRunResource, "default_results_stage"> | null
): RunStageId {
  return resolveVisibleDefaultResultsStage(run);
}

export function resolveActivePipelineStageLabel(events: RunEventRecord[]): string | null {
  for (const event of [...events].reverse()) {
    const stage = String(event.stage_id || "").toLowerCase().replace(/[_\s]+/g, "-");
    const stageId = stage.includes("enrich") ? "enrichment"
      : stage.includes("screen") ? "screening"
      : stage.includes("shortlist") ? "shortlisting"
      : stage.includes("rank") ? "ranking"
      : stage.includes("cv-generation") ? "cv-generation"
      : null;
    const stageDefinition = VISIBLE_PIPELINE_STAGES.find((item) => item.stage_id === stageId);
    if (stageDefinition) return stageDefinition.label;
  }
  return null;
}

export function shouldLoadRunJobs(run: PipelineRunResource | null): boolean {
  return run !== null;
}

export function retainEventCursor(
  requestCursor: string | null,
  nextCursor: string | null | undefined
): string | null {
  return nextCursor ?? requestCursor;
}

export function buildRunJobsQueryKey(
  runId: string,
  stage: string,
  resultBucket: string,
  search: string,
  sort: string,
  page: number,
  pageSize: number,
  jobTitleInclude: string[] = [],
  jobTitleExclude: string[] = []
): string {
  return `${runId}::${stage}::${resultBucket}::${search.trim()}::${jobTitleInclude.join(",")}::${jobTitleExclude.join(",")}::${sort}::${page}::${pageSize}`;
}

export function readJobResultRevision(value: unknown): number | null {
  return typeof value === "number" && Number.isInteger(value) && value >= 0 ? value : null;
}

export function shouldRefreshActivePollJobs(params: {
  run: PipelineRunResource | null | undefined;
  currentQueryKey: string;
  lastLoadedQueryKey: string | null;
  lastLoadedRevision: number | null;
  hasJobsError?: boolean;
  inFlightQueryKey?: string | null;
  inFlightStartedAtRevision?: number | null;
}): boolean {
  if (!params.run) return false;
  const runRevision = readJobResultRevision(params.run.job_result_revision);
  if (
    params.inFlightQueryKey === params.currentQueryKey &&
    runRevision !== null &&
    params.inFlightStartedAtRevision !== null &&
    params.inFlightStartedAtRevision !== undefined &&
    runRevision <= params.inFlightStartedAtRevision
  ) {
    return false;
  }
  if (params.hasJobsError) return true;
  if (runRevision === null) return true;
  if (params.lastLoadedQueryKey !== params.currentQueryKey) return true;
  if (params.lastLoadedRevision === null) return true;
  return runRevision > params.lastLoadedRevision;
}

export interface RunJobsMetaCounts {
  total_evaluated: number;
  passed: number;
  rejected: number;
  skipped: number;
}

interface CvPopulationCacheState {
  key: string;
  jobs: ProjectedRunJobItem[];
  authoritative: boolean;
}

/**
 * Build a concise visible/accessible explanation when one or more CV download formats are unavailable.
 */
function formatUnavailableCvFormatsNote(
  job: RunJobItem,
  caps: ResolvedJobCvCapabilities
): string | null {
  const unavailable: string[] = [];
  if (!caps.mdAvailable) unavailable.push("MD");
  if (!caps.pdfAvailable) unavailable.push("PDF");
  if (!caps.zipAvailable) unavailable.push("ZIP");
  if (unavailable.length === 0) return null;

  const status = String(job.status || "").trim().toLowerCase();
  const genStatus = String(job.latest_cv_generation_status || "").trim().toLowerCase();
  const reviewState = String(job.latest_cv_review_state || "").trim().toLowerCase();
  const explicitQuality = String(job.content_quality ?? job.quality_status ?? "").trim().toLowerCase();
  const isReviewRequired =
    status === "review_required" ||
    genStatus === "review_required" ||
    reviewState === "review_required" ||
    explicitQuality === "review_required";
  const isNotValidated =
    status === "not_validated" ||
    genStatus === "not_validated" ||
    explicitQuality === "not_validated";

  if (!caps.mdAvailable && !caps.pdfAvailable) {
    if (isReviewRequired) {
      return caps.zipAvailable
        ? "MD, PDF unavailable (review required; no accepted version published)."
        : "MD, PDF, ZIP unavailable (review required; no accepted version or retained artifacts).";
    }
    if (isNotValidated) {
      return caps.zipAvailable
        ? "MD, PDF unavailable (not validated; no usable version persisted)."
        : "MD, PDF, ZIP unavailable (not validated; no usable version or retained artifacts).";
    }
    return caps.zipAvailable
      ? "MD, PDF unavailable (no accepted version published)."
      : "MD, PDF, ZIP unavailable (no published CV version or retained artifacts).";
  }

  if (!caps.pdfAvailable && caps.mdAvailable) {
    const pdfStatus = String(job.pdf_status || "").trim().toLowerCase();
    const pdfFailed =
      pdfStatus === "failed" ||
      genStatus === "pdf_failed" ||
      status === "pdf_failed" ||
      Boolean(job.pdf_error_code) ||
      Boolean(job.pdf_error_message);
    if (pdfStatus === "pending" && !pdfFailed) {
      return caps.zipAvailable
        ? "PDF pending (conversion not completed yet; MD and ZIP remain available)."
        : "PDF pending, ZIP unavailable (conversion pending; no retained archive).";
    }
    if (pdfFailed) {
      return caps.zipAvailable
        ? "PDF failed (MD and ZIP remain available; retry PDF without regenerating)."
        : "PDF failed, ZIP unavailable (no verified PDF or retained archive).";
    }
    return caps.zipAvailable
      ? "PDF unavailable (no verified PDF for published version)."
      : "PDF, ZIP unavailable (no verified PDF or retained archive).";
  }

  if (!caps.zipAvailable) {
    return `${unavailable.join(", ")} unavailable (no retained artifacts for archive).`;
  }

  return `${unavailable.join(", ")} unavailable.`;
}

export const RunDetailPage: React.FC<RunDetailPageProps> = ({ runId, onBack, initialRun, initialJobs }) => {
  const validInitialRun = initialRun && initialRun.run_id === runId ? initialRun : null;
  const [runState, setRunState] = useState<PipelineRunResource | null>(validInitialRun);
  const [loading, setLoading] = useState(!validInitialRun);
  const [detailRefreshing, setDetailRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [actionNotice, setActionNotice] = useState<string | null>(null);
  const [actionInProgress, setActionInProgress] = useState(false);

  // Confirmation dialog
  const [confirmAction, setConfirmAction] = useState<"cancel" | "archive" | "unarchive" | null>(null);

  // CV Regenerate, PDF retry & download state
  const [regenerateJob, setRegenerateJob] = useState<RunJobItem | null>(null);
  const [regeneratePrompt, setRegeneratePrompt] = useState("");
  const [regenerating, setRegenerating] = useState(false);
  const [manualGenerateJob, setManualGenerateJob] = useState<RunJobItem | null>(null);
  const [manualGenerateReason, setManualGenerateReason] = useState("");
  const [manualGenerating, setManualGenerating] = useState(false);
  const [retryingPdfIds, setRetryingPdfIds] = useState<Record<string, boolean>>({});
  const [pdfRetryErrors, setPdfRetryErrors] = useState<Record<string, string>>({});
  const [cvDownloadErrors, setCvDownloadErrors] = useState<Record<string, string>>({});
  const [downloadingKey, setDownloadingKey] = useState<string | null>(null);
  const [selectedJobIds, setSelectedJobIds] = useState<string[]>([]);
  const pdfButtonRefs = useRef<Record<string, HTMLButtonElement | null>>({});
  const pendingPdfFocusJobIdRef = useRef<string | null>(null);

  const [jobs, setJobs] = useState<RunJobItem[]>(validInitialRun && initialJobs ? initialJobs : []);
  const [cvPopulationState, setCvPopulationState] = useState<CvPopulationCacheState | null>(() =>
    validInitialRun && resolveDefaultResultsStage(validInitialRun) === "cv-generation" && initialJobs
      ? { key: getCvStageStateKey(validInitialRun), jobs: initialJobs, authoritative: false }
      : null
  );
  const [cvBreakdown, setCvBreakdown] = useState<CvOutcomeBreakdown | null>(null);
  const [jobsLoading, setJobsLoading] = useState(false);
  const [jobsError, setJobsError] = useState<string | null>(null);
  const [jobsPage, setJobsPage] = useState(1);
  const [jobsTotal, setJobsTotal] = useState(0);
  const [jobsPageSize, setJobsPageSize] = useState(10);
  const [jobSort, setJobSort] = useState<"score_desc" | "title_asc">("score_desc");
  const [stageFilter, setStageFilter] = useState<RunStageId>(() => resolveDefaultResultsStage(validInitialRun));
  const [resultBucketFilter, setResultBucketFilter] = useState<string>("all");
  const [jobSearch, setJobSearch] = useState("");
  const [activeJobSearch, setActiveJobSearch] = useState("");
  const [jobTitleInclude, setJobTitleInclude] = useState("");
  const [jobTitleExclude, setJobTitleExclude] = useState("");
  const [activeJobTitleInclude, setActiveJobTitleInclude] = useState<string[]>([]);
  const [activeJobTitleExclude, setActiveJobTitleExclude] = useState<string[]>([]);
  const [jobsMeta, setJobsMeta] = useState<RunJobsMetaCounts | null>(null);

  // Events / Console State
  const [events, setEvents] = useState<RunEventRecord[]>([]);
  const [eventsLoading, setEventsLoading] = useState(true);
  const [eventsHasLoaded, setEventsHasLoaded] = useState(false);
  const [eventsRefreshing, setEventsRefreshing] = useState(false);
  const [eventsError, setEventsError] = useState<string | null>(null);
  const [hasMoreBefore, setHasMoreBefore] = useState(false);
  const [loadingOlderEvents, setLoadingOlderEvents] = useState(false);
  const [olderEventsError, setOlderEventsError] = useState<string | null>(null);
  const [eventsTotalCount, setEventsTotalCount] = useState<number | undefined>(undefined);
  const [pendingRecoveryCount, setPendingRecoveryCount] = useState(0);
  const [integrityConflictsCount, setIntegrityConflictsCount] = useState(0);
  const [recoveringEvents, setRecoveringEvents] = useState(false);
  const [finalRefreshError, setFinalRefreshError] = useState<string | null>(null);

  const afterCursorRef = useRef<string | null>(null);
  const beforeCursorRef = useRef<string | null>(null);
  const hasMoreBeforeRef = useRef(false);
  const olderLoadedRef = useRef(false);
  const eventsRef = useRef<RunEventRecord[]>([]);
  eventsRef.current = events;
  const eventsHasLoadedRef = useRef(false);
  const eventsLoadingRef = useRef(false);
  const lastEventTotalCountRef = useRef<number | null>(null);
  const lastPendingRecoveryCountRef = useRef(0);
  const lastRecoveryAttemptAtRef = useRef(0);
  const recoveryInFlightRef = useRef(false);
  const lastReconcileAtRef = useRef(0);
  const wasNonTerminalRef = useRef(Boolean(validInitialRun && !isTerminalRunStatus(validInitialRun.backend_status)));
  const loadedJobsQueryKeyRef = useRef<string | null>(null);
  const lastLoadedJobsRevisionRef = useRef<number | null>(null);
  const inFlightJobsRequestRef = useRef<{
    requestId: number;
    queryKey: string;
    startedAtRevision: number | null;
  } | null>(null);
  const jobsErrorRef = useRef<string | null>(jobsError);
  jobsErrorRef.current = jobsError;
  const pollTimerRef = useRef<number | null>(null);
  const searchDebounceRef = useRef<number | null>(null);
  const detailRequestIdRef = useRef(0);
  const detailSessionRef = useRef(0);
  const detailAbortRef = useRef<AbortController | null>(null);
  const jobsRequestIdRef = useRef(0);
  const jobsAbortRef = useRef<AbortController | null>(null);
  const eventsRequestIdRef = useRef(0);
  const eventsSessionRef = useRef(0);
  const olderEventsAbortRef = useRef<AbortController | null>(null);
  const pollInFlightRef = useRef(false);
  const mountedRef = useRef(true);
  const eventsAbortRef = useRef<AbortController | null>(null);
  const pollAbortRef = useRef<AbortController | null>(null);
  const jobsKeyRef = useRef("");
  const pollingSessionRef = useRef(0);
  const finalizationSessionRef = useRef(0);
  const finalJobsCompleteRef = useRef(false);
  const finalEventsCompleteRef = useRef(false);
  const terminalFinalizedRef = useRef(false);
  const stageFilterInitializedRef = useRef(Boolean(validInitialRun));
  const stageFilterPinnedRef = useRef(false);
  const activeRun = runState && runState.run_id === runId ? runState : null;
  const isRunIdentityPending = runState !== null && runState.run_id !== runId;
  const runRef = useRef(activeRun);
  runRef.current = activeRun;
  const stageFilterRef = useRef(stageFilter);
  stageFilterRef.current = stageFilter;
  const cvPopulationStateRef = useRef(cvPopulationState);
  cvPopulationStateRef.current = cvPopulationState;
  const loadJobsRef = useRef<
    (
      pageOverride?: number,
      overridePageSize?: number,
      quiet?: boolean,
      options?: { forceRefreshPopulation?: boolean }
    ) => Promise<boolean>
  >(async () => false);
  const invalidateCvPopulationCache = useCallback(() => {
    cvPopulationStateRef.current = null;
    setCvPopulationState(null);
  }, []);
  const updateRunState = useCallback((nextRun: PipelineRunResource | null) => {
    runRef.current = nextRun;
    setRunState(nextRun);
    const nextKey = getCvStageStateKey(nextRun);
    if (cvPopulationStateRef.current && cvPopulationStateRef.current.key !== nextKey) {
      cvPopulationStateRef.current = null;
      setCvPopulationState(null);
    }
    if (nextRun && !isTerminalRunStatus(nextRun.backend_status)) {
      wasNonTerminalRef.current = true;
    }
    if (!nextRun || !isTerminalRunStatus(nextRun.backend_status)) {
      terminalFinalizedRef.current = false;
      finalJobsCompleteRef.current = false;
      finalEventsCompleteRef.current = false;
    }
  }, []);

  useEffect(() => {
    const targetJobId = pendingPdfFocusJobIdRef.current;
    if (!targetJobId) return;
    const pdfBtn = pdfButtonRefs.current[targetJobId];
    if (pdfBtn && !pdfBtn.disabled && typeof pdfBtn.focus === "function") {
      pendingPdfFocusJobIdRef.current = null;
      pdfBtn.focus();
    }
  }, [jobs]);
  const clearStaleJobsState = useCallback(
    (options?: { clearPopulation?: boolean; clearError?: boolean; clearBreakdown?: boolean }) => {
      loadedJobsQueryKeyRef.current = null;
      lastLoadedJobsRevisionRef.current = null;
      setJobs([]);
      setJobsTotal(0);
      setJobsMeta(null);
      setSelectedJobIds([]);
      if (options?.clearBreakdown) {
        setCvBreakdown(null);
      }
      if (options?.clearPopulation) {
        cvPopulationStateRef.current = null;
        setCvPopulationState(null);
      }
      if (options?.clearError) {
        jobsErrorRef.current = null;
        setJobsError(null);
      }
    },
    []
  );
  const followResultsStage = useCallback((nextRun: PipelineRunResource) => {
    const initialized = stageFilterInitializedRef.current;
    stageFilterInitializedRef.current = true;
    if (stageFilterPinnedRef.current || (initialized && !nextRun.default_results_stage)) return false;
    const nextStage = resolveDefaultResultsStage(nextRun);
    if (nextStage === stageFilterRef.current) return false;
    stageFilterRef.current = nextStage;
    clearStaleJobsState({ clearPopulation: true, clearError: true, clearBreakdown: true });
    setStageFilter(nextStage);
    setResultBucketFilter("all");
    setJobsPage(1);
    return true;
  }, [clearStaleJobsState]);
  const cvStageStateKey = useMemo(() => getCvStageStateKey(activeRun), [activeRun]);
  const currentJobsQueryKey = useMemo(
    () =>
      buildRunJobsQueryKey(
        runId,
        stageFilter,
        resultBucketFilter,
        activeJobSearch,
        jobSort,
        jobsPage,
        jobsPageSize,
        activeJobTitleInclude,
        activeJobTitleExclude
      ),
    [runId, stageFilter, resultBucketFilter, activeJobSearch, jobSort, jobsPage, jobsPageSize, activeJobTitleInclude, activeJobTitleExclude]
  );
  const currentJobsQueryKeyRef = useRef(currentJobsQueryKey);
  currentJobsQueryKeyRef.current = currentJobsQueryKey;
  const runReady = shouldLoadRunJobs(activeRun);

  useEffect(() => {
    setCvPopulationState((prev) => (prev && prev.key === cvStageStateKey ? prev : null));
  }, [cvStageStateKey]);

  const isTerminal = useMemo(() => {
    return Boolean(activeRun && isTerminalRunStatus(activeRun.backend_status));
  }, [activeRun]);
  const isPollingActive = useMemo(() => {
    return Boolean(activeRun && isRunPollingActive(activeRun.backend_status));
  }, [activeRun]);
  const activeStageLabel = useMemo(
    () => isPollingActive ? resolveActivePipelineStageLabel(events) : null,
    [events, isPollingActive]
  );

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      detailAbortRef.current?.abort();
      jobsAbortRef.current?.abort();
      eventsAbortRef.current?.abort();
      olderEventsAbortRef.current?.abort();
      pollAbortRef.current?.abort();
    };
  }, []);

  // Debounce search input and reset page to 1 only when active filter values change
  useEffect(() => {
    if (searchDebounceRef.current) {
      clearTimeout(searchDebounceRef.current);
    }
    searchDebounceRef.current = window.setTimeout(() => {
      const nextSearch = jobSearch.trim();
      const nextInclude = parsePipelineResultTitleFilters(jobTitleInclude);
      const nextExclude = parsePipelineResultTitleFilters(jobTitleExclude);
      let changed = false;
      setActiveJobSearch((prev) => {
        if (prev === nextSearch) return prev;
        changed = true;
        return nextSearch;
      });
      setActiveJobTitleInclude((prev) => {
        if (prev.length === nextInclude.length && prev.every((v, i) => v === nextInclude[i])) {
          return prev;
        }
        changed = true;
        return nextInclude;
      });
      setActiveJobTitleExclude((prev) => {
        if (prev.length === nextExclude.length && prev.every((v, i) => v === nextExclude[i])) {
          return prev;
        }
        changed = true;
        return nextExclude;
      });
      if (changed) {
        setJobsPage(1);
      }
    }, RESULTS_FILTER_DEBOUNCE_MS);
    return () => {
      if (searchDebounceRef.current) clearTimeout(searchDebounceRef.current);
    };
  }, [jobSearch, jobTitleInclude, jobTitleExclude]);

  const loadRecentEventsRef = useRef<
    (options?: { isInitial?: boolean; session?: number; signal?: AbortSignal }) => Promise<RunEventsPage | null>
  >(async () => null);

  // Load main run detail
  const loadRunDetail = useCallback(async (
    isInitial = false,
    session = detailSessionRef.current,
    options?: { skipJobsRefreshOnStageChange?: boolean }
  ) => {
    detailAbortRef.current?.abort();
    const controller = typeof AbortController !== "undefined" ? new AbortController() : null;
    detailAbortRef.current = controller;
    const requestId = ++detailRequestIdRef.current;
    const ownsRequest = () => (
      mountedRef.current &&
      session === detailSessionRef.current &&
      requestId === detailRequestIdRef.current
    );
    if (isInitial && ownsRequest()) setLoading(true);
    else if (ownsRequest()) setDetailRefreshing(true);
    try {
      const prevCvStageKey = getCvStageStateKey(runRef.current);
      const res = await fetchRun(runId, controller?.signal);
      if (!ownsRequest()) return false;
      if (res.run_id !== runId) {
        throw new Error("Run details response did not match the requested run.");
      }
      const nextCvStageKey = getCvStageStateKey(res);
      updateRunState(res);
      const stageChanged = followResultsStage(res);
      setError(null);
      if (isInitial && !eventsHasLoadedRef.current && !eventsLoadingRef.current) {
        void loadRecentEventsRef.current({ isInitial: true, session: eventsSessionRef.current });
      }
      if (
        !isInitial &&
        !stageChanged &&
        !options?.skipJobsRefreshOnStageChange &&
        prevCvStageKey !== nextCvStageKey &&
        stageFilterRef.current === "cv-generation"
      ) {
        void loadJobsRef.current(undefined, undefined, false, { forceRefreshPopulation: true });
      }
      return true;
    } catch (err: any) {
      if (!ownsRequest() || err?.name === "AbortError") return false;
      setError(
        getApiErrorMessage(
          err,
          isInitial ? "Failed to load run details." : "Failed to refresh run details."
        )
      );
      return false;
    } finally {
      if (ownsRequest()) {
        if (isInitial) setLoading(false);
        setDetailRefreshing(false);
      }
    }
  }, [runId, updateRunState, followResultsStage]);

  // ponytail: guarded jobs fetcher rejecting stale responses by request identity; add response cache if switching stages is frequent.
  const loadJobs = useCallback(
    async (
      pageOverride?: number,
      overridePageSize?: number,
      quiet = false,
      options?: { forceRefreshPopulation?: boolean }
    ) => {
      const targetPage = pageOverride ?? jobsPage;
      const targetSize = overridePageSize ?? jobsPageSize;
      const queryKey = buildRunJobsQueryKey(
        runId,
        stageFilter,
        resultBucketFilter,
        activeJobSearch,
        jobSort,
        targetPage,
        targetSize,
        activeJobTitleInclude,
        activeJobTitleExclude
      );
      const isSameQueryRefresh = loadedJobsQueryKeyRef.current === queryKey;

      if (jobsAbortRef.current) {
        jobsAbortRef.current.abort();
      }
      const controller = typeof AbortController !== "undefined" ? new AbortController() : null;
      jobsAbortRef.current = controller;

      const requestId = ++jobsRequestIdRef.current;
      jobsKeyRef.current = queryKey;
      const currentRun = runRef.current;
      inFlightJobsRequestRef.current = {
        requestId,
        queryKey,
        startedAtRevision: readJobResultRevision(currentRun?.job_result_revision),
      };
      if (!isSameQueryRefresh) {
        clearStaleJobsState({ clearBreakdown: stageFilter !== "cv-generation" });
      }
      if (!quiet) setJobsLoading(true);
      if (!quiet) {
        jobsErrorRef.current = null;
        setJobsError(null);
      }

      try {
        const queryCvStageKey = getCvStageStateKey(currentRun);
        const cachedPopulation =
          !quiet &&
          !options?.forceRefreshPopulation &&
          cvPopulationStateRef.current?.authoritative === true &&
          cvPopulationStateRef.current?.key === queryCvStageKey
            ? cvPopulationStateRef.current.jobs
            : null;

        let res: Awaited<ReturnType<typeof fetchRunJobs>>;
        let fullCvPopulation: ProjectedRunJobItem[] | null = null;
        let usedMetaOutcomes = false;
        let resolvedCvBreakdown: CvOutcomeBreakdown | null = null;
        if (stageFilter === "cv-generation") {
          const merged = await loadMergedCvJobsPage(runId, {
            page: targetPage,
            pageSize: targetSize,
            resultBucket: resultBucketFilter,
            search: activeJobSearch,
            sort: jobSort,
            jobTitleInclude: activeJobTitleInclude,
            jobTitleExclude: activeJobTitleExclude,
            cachedPopulation,
            signal: controller?.signal,
          });
          res = merged.response;
          fullCvPopulation = merged.population;
          usedMetaOutcomes = Boolean(merged.fromMetaOutcomes);
          resolvedCvBreakdown = merged.breakdown;
        } else {
          res = await fetchRunJobs(runId, {
            page: targetPage,
            page_size: targetSize,
            stage: stageFilter,
            result_bucket: resultBucketFilter,
            search: activeJobSearch,
            sort: jobSort,
            job_title_include: activeJobTitleInclude,
            job_title_exclude: activeJobTitleExclude,
            signal: controller?.signal,
          });
          resolvedCvBreakdown = parseCvOutcomeBreakdown(res.meta?.cv_outcomes);
        }

        // Stale response rejection: only latest request identity may update jobs state
        if (!mountedRef.current || requestId !== jobsRequestIdRef.current || jobsKeyRef.current !== queryKey) {
          return false;
        }

        loadedJobsQueryKeyRef.current = queryKey;
        lastLoadedJobsRevisionRef.current = readJobResultRevision(res.meta?.job_result_revision);
        if (resolvedCvBreakdown !== null) {
          setCvBreakdown(resolvedCvBreakdown);
        } else if (stageFilter === "cv-generation") {
          setCvBreakdown(null);
        }
        if (stageFilter === "cv-generation") {
          if (usedMetaOutcomes) {
            cvPopulationStateRef.current = null;
            setCvPopulationState(null);
          } else if (fullCvPopulation !== null) {
            const latestCvStageKey = getCvStageStateKey(runRef.current);
            if (latestCvStageKey === queryCvStageKey) {
              const nextCvState: CvPopulationCacheState = {
                key: queryCvStageKey,
                jobs: fullCvPopulation,
                authoritative: true,
              };
              cvPopulationStateRef.current = nextCvState;
              setCvPopulationState(nextCvState);
            } else {
              cvPopulationStateRef.current = null;
              setCvPopulationState(null);
            }
          }
        }
        setJobs(res.data || []);
        jobsErrorRef.current = null;
        setJobsError(null);
        if (currentRun && isTerminalRunStatus(currentRun.backend_status)) {
          finalJobsCompleteRef.current = true;
          setFinalRefreshError((prev) => {
            if (!prev) return null;
            if (prev === "Final refresh failed for Jobs.") return null;
            if (prev === "Final refresh failed for Jobs and Events.") {
              return "Final refresh failed for Events.";
            }
            return prev;
          });
        }
        setJobsPage(res.page || targetPage);
        setJobsTotal(res.total_items || 0);
        if (res.meta) {
          setJobsMeta({
            total_evaluated: Number(res.meta.total_evaluated || 0),
            passed: Number(res.meta.passed || 0),
            rejected: Number(res.meta.rejected || 0),
            skipped: Number(res.meta.skipped || 0),
          });
        } else {
          setJobsMeta(null);
        }
        return true;
      } catch (err: any) {
        if (mountedRef.current && requestId === jobsRequestIdRef.current && jobsKeyRef.current === queryKey && err?.name !== "AbortError") {
          if (!isSameQueryRefresh) {
            clearStaleJobsState({ clearPopulation: true, clearBreakdown: true });
          }
          const nextJobsError = getApiErrorMessage(
            err,
            isSameQueryRefresh ? "Failed to refresh jobs." : "Failed to load jobs."
          );
          jobsErrorRef.current = nextJobsError;
          setJobsError(nextJobsError);
        }
        return false;
      } finally {
        if (inFlightJobsRequestRef.current?.requestId === requestId) {
          inFlightJobsRequestRef.current = null;
        }
        if (mountedRef.current && requestId === jobsRequestIdRef.current && jobsKeyRef.current === queryKey) {
          setJobsLoading(false);
        }
      }
    },
    [runId, jobsPage, jobsPageSize, stageFilter, resultBucketFilter, activeJobSearch, jobSort, activeJobTitleInclude, activeJobTitleExclude, clearStaleJobsState]
  );
  loadJobsRef.current = loadJobs;

  const recoverPendingEvents = useCallback(async (
    session = eventsSessionRef.current,
    options?: { force?: boolean }
  ): Promise<boolean> => {
    if (recoveryInFlightRef.current) return false;
    const now = Date.now();
    if (!options?.force && now - lastRecoveryAttemptAtRef.current < RECOVER_EVENTS_COOLDOWN_MS) {
      return false;
    }
    recoveryInFlightRef.current = true;
    lastRecoveryAttemptAtRef.current = now;
    setRecoveringEvents(true);
    try {
      const prevPending = lastPendingRecoveryCountRef.current;
      const recoveryRes = await recoverRunEvents(runId);
      if (!mountedRef.current || session !== eventsSessionRef.current) return false;
      lastPendingRecoveryCountRef.current = recoveryRes.pending;
      setPendingRecoveryCount(recoveryRes.pending);
      if (recoveryRes.recovered > 0 || recoveryRes.pending < prevPending) {
        await loadRecentEventsRef.current({ isInitial: false, session });
        return true;
      }
      return false;
    } catch {
      return false;
    } finally {
      recoveryInFlightRef.current = false;
      if (mountedRef.current) {
        setRecoveringEvents(false);
      }
    }
  }, [runId]);

  const applyEventResponseMetadata = useCallback((
    eventsRes: RunEventsPage,
    options: { updateBeforeCursor: boolean }
  ): { freshCount: number; lateReplayDetected: boolean } => {
    const existingIds = new Set(eventsRef.current.map((e) => e.event_id));
    const incoming = eventsRes.events || [];
    const freshCount = incoming.filter((e) => !existingIds.has(e.event_id)).length;
    if (incoming.length > 0 || !eventsHasLoadedRef.current) {
      setEvents((prev) => mergeRunEvents(prev, incoming));
    }

    if (options.updateBeforeCursor) {
      const nextBefore = eventsRes.before_cursor ?? null;
      const nextHasMoreBefore = Boolean(eventsRes.has_more_before && nextBefore);
      beforeCursorRef.current = nextBefore;
      hasMoreBeforeRef.current = nextHasMoreBefore;
      setHasMoreBefore(nextHasMoreBefore);
    }

    afterCursorRef.current = retainEventCursor(
      afterCursorRef.current,
      eventsRes.after_cursor ?? eventsRes.next_cursor
    );

    const prevTotal = lastEventTotalCountRef.current;
    const prevPending = lastPendingRecoveryCountRef.current;
    const currPending = eventsRes.pending_recovery_count ?? 0;
    const lateReplayDetected =
      (prevTotal !== null && eventsRes.total_count > prevTotal + freshCount) ||
      (prevPending > 0 && currPending < prevPending);

    lastEventTotalCountRef.current = eventsRes.total_count;
    lastPendingRecoveryCountRef.current = currPending;
    eventsHasLoadedRef.current = true;
    setEventsHasLoaded(true);
    setEventsTotalCount(eventsRes.total_count);
    setPendingRecoveryCount(currPending);
    setIntegrityConflictsCount(eventsRes.integrity_conflicts);
    setEventsError(null);
    if (runRef.current && isTerminalRunStatus(runRef.current.backend_status)) {
      finalEventsCompleteRef.current = true;
      setFinalRefreshError((prev) => {
        if (!prev) return null;
        if (prev === "Final refresh failed for Events.") return null;
        if (prev === "Final refresh failed for Jobs and Events.") {
          return "Final refresh failed for Jobs.";
        }
        return prev;
      });
    }

    return { freshCount, lateReplayDetected };
  }, []);

  const loadRecentEvents = useCallback(async (options?: {
    isInitial?: boolean;
    session?: number;
    signal?: AbortSignal;
  }): Promise<RunEventsPage | null> => {
    const isInitial = Boolean(options?.isInitial);
    const session = options?.session ?? eventsSessionRef.current;
    const requestId = ++eventsRequestIdRef.current;
    const ownsRequest = () => (
      mountedRef.current &&
      session === eventsSessionRef.current &&
      requestId === eventsRequestIdRef.current
    );
    if (!ownsRequest()) return null;
    if (isInitial) {
      eventsLoadingRef.current = true;
      setEventsLoading(true);
    } else {
      setEventsRefreshing(true);
    }
    try {
      const eventsRes = await fetchRunEvents(
        runId,
        { direction: "before", limit: 100 },
        100,
        options?.signal
      );
      if (!ownsRequest()) return null;
      applyEventResponseMetadata(eventsRes, {
        updateBeforeCursor: isInitial || !olderLoadedRef.current,
      });
      if ((eventsRes.pending_recovery_count ?? 0) > 0) {
        void recoverPendingEvents(session);
      }
      return eventsRes;
    } catch (err: any) {
      if (!ownsRequest() || err?.name === "AbortError") return null;
      setEventsError(
        getApiErrorMessage(
          err,
          eventsHasLoadedRef.current
            ? "Failed to refresh console events."
            : "Failed to load console events."
        )
      );
      return null;
    } finally {
      if (isInitial) {
        eventsLoadingRef.current = false;
      }
      if (ownsRequest()) {
        setEventsLoading(false);
        setEventsRefreshing(false);
      }
    }
  }, [runId, applyEventResponseMetadata, recoverPendingEvents]);
  loadRecentEventsRef.current = loadRecentEvents;

  // Poll new events incrementally using the default after cursor when available,
  // or refresh the recent window when exceeding the initial page without an after cursor.
  const pollEvents = useCallback(async (
    signal?: AbortSignal,
    session = eventsSessionRef.current
  ): Promise<RunEventsPage | null> => {
    if (!eventsHasLoadedRef.current) {
      return loadRecentEvents({ isInitial: true, session, signal });
    }
    const requestId = ++eventsRequestIdRef.current;
    const requestCursor = afterCursorRef.current;
    const useBeforeFallback = requestCursor === null && hasMoreBeforeRef.current;
    const ownsRequest = () => (
      mountedRef.current &&
      session === eventsSessionRef.current &&
      requestId === eventsRequestIdRef.current
    );
    if (!ownsRequest()) return null;
    setEventsRefreshing(true);
    try {
      const eventsRes = useBeforeFallback
        ? await fetchRunEvents(runId, { direction: "before", limit: 100 }, 100, signal)
        : await fetchRunEvents(runId, requestCursor, 100, signal);
      if (!ownsRequest()) return null;
      const { lateReplayDetected } = applyEventResponseMetadata(eventsRes, {
        updateBeforeCursor: useBeforeFallback && !olderLoadedRef.current,
      });
      if ((eventsRes.pending_recovery_count ?? 0) > 0) {
        void recoverPendingEvents(session);
      } else if (lateReplayDetected && !useBeforeFallback) {
        await loadRecentEvents({ isInitial: false, session, signal });
      }
      return eventsRes;
    } catch (err: any) {
      if (!ownsRequest() || err?.name === "AbortError") return null;
      setEventsError(getApiErrorMessage(err, "Failed to refresh console events."));
      return null;
    } finally {
      if (ownsRequest()) {
        setEventsRefreshing(false);
      }
    }
  }, [runId, loadRecentEvents, applyEventResponseMetadata, recoverPendingEvents]);

  const loadOlderEvents = useCallback(async () => {
    const cursor = beforeCursorRef.current;
    if (!cursor || loadingOlderEvents) return;
    const session = eventsSessionRef.current;
    olderEventsAbortRef.current?.abort();
    const controller = typeof AbortController !== "undefined" ? new AbortController() : null;
    olderEventsAbortRef.current = controller;
    setLoadingOlderEvents(true);
    setOlderEventsError(null);
    try {
      const eventsRes = await fetchRunEvents(
        runId,
        { cursor, limit: 100, direction: "before" },
        100,
        controller?.signal
      );
      if (!mountedRef.current || session !== eventsSessionRef.current) return;
      olderLoadedRef.current = true;
      applyEventResponseMetadata(eventsRes, { updateBeforeCursor: true });
      if ((eventsRes.pending_recovery_count ?? 0) > 0) {
        void recoverPendingEvents(session);
      }
    } catch (err: any) {
      if (!mountedRef.current || session !== eventsSessionRef.current || err?.name === "AbortError") return;
      setOlderEventsError(getApiErrorMessage(err, "Failed to load older console events."));
    } finally {
      if (mountedRef.current && session === eventsSessionRef.current) {
        setLoadingOlderEvents(false);
      }
    }
  }, [runId, loadingOlderEvents, applyEventResponseMetadata, recoverPendingEvents]);

  const refreshPausedCheckpoint = useCallback(async () => {
    await Promise.all([
      pollEvents(undefined, eventsSessionRef.current),
      loadJobs(undefined, undefined, true),
    ]);
  }, [pollEvents, loadJobs]);

  const finalizeTerminal = useCallback(async (session = finalizationSessionRef.current) => {
    if (!mountedRef.current || session !== finalizationSessionRef.current || terminalFinalizedRef.current) return;
    terminalFinalizedRef.current = true;
    setFinalRefreshError(null);
    const failures: string[] = [];

    if (!finalJobsCompleteRef.current) {
      let complete = await loadJobs(undefined, undefined, true);
      if (!complete && mountedRef.current && session === finalizationSessionRef.current) {
        complete = await loadJobs(undefined, undefined, true);
      }
      if (complete) finalJobsCompleteRef.current = true;
      else failures.push("Jobs");
    }

    if (!finalEventsCompleteRef.current) {
      if (mountedRef.current && session === finalizationSessionRef.current) {
        let eventsRes = await pollEvents(undefined, eventsSessionRef.current);
        if (!eventsRes && mountedRef.current && session === finalizationSessionRef.current) {
          eventsRes = await pollEvents(undefined, eventsSessionRef.current);
        }
        if (eventsRes) finalEventsCompleteRef.current = true;
        else failures.push("Events");
      }
    }

    if (mountedRef.current && session === finalizationSessionRef.current && failures.length > 0) {
      setFinalRefreshError(`Final refresh failed for ${failures.join(" and ")}.`);
    }
  }, [pollEvents, loadJobs]);

  // Initial load: detail and initial newest bounded Console page only (depends only on runId)
  useEffect(() => {
    const detailSession = ++detailSessionRef.current;
    const eventsSession = ++eventsSessionRef.current;
    ++finalizationSessionRef.current;
    eventsAbortRef.current?.abort();
    olderEventsAbortRef.current?.abort();
    const controller = typeof AbortController !== "undefined" ? new AbortController() : null;
    eventsAbortRef.current = controller;
    const matchingInitialRun = initialRun && initialRun.run_id === runId ? initialRun : null;
    terminalFinalizedRef.current = false;
    finalJobsCompleteRef.current = false;
    finalEventsCompleteRef.current = false;
    wasNonTerminalRef.current = Boolean(matchingInitialRun && !isTerminalRunStatus(matchingInitialRun.backend_status));
    loadedJobsQueryKeyRef.current = null;
    lastLoadedJobsRevisionRef.current = null;
    inFlightJobsRequestRef.current = null;
    afterCursorRef.current = null;
    beforeCursorRef.current = null;
    hasMoreBeforeRef.current = false;
    olderLoadedRef.current = false;
    eventsHasLoadedRef.current = false;
    eventsLoadingRef.current = true;
    lastEventTotalCountRef.current = null;
    lastPendingRecoveryCountRef.current = 0;
    lastRecoveryAttemptAtRef.current = 0;
    recoveryInFlightRef.current = false;
    lastReconcileAtRef.current = 0;
    eventsRequestIdRef.current += 1;
    setEvents([]);
    setEventsLoading(true);
    setEventsHasLoaded(false);
    setEventsRefreshing(false);
    setEventsError(null);
    setHasMoreBefore(false);
    setLoadingOlderEvents(false);
    setOlderEventsError(null);
    setEventsTotalCount(undefined);
    setPendingRecoveryCount(0);
    setIntegrityConflictsCount(0);
    setRecoveringEvents(false);
    setFinalRefreshError(null);
    setDetailRefreshing(false);
    setCvBreakdown(null);
    updateRunState(matchingInitialRun);
    stageFilterInitializedRef.current = Boolean(matchingInitialRun);
    stageFilterPinnedRef.current = false;
    const initialStage = resolveDefaultResultsStage(matchingInitialRun);
    stageFilterRef.current = initialStage;
    setStageFilter(initialStage);
    setLoading(!matchingInitialRun);
    if (!matchingInitialRun || !initialJobs) {
      clearStaleJobsState({ clearPopulation: true, clearError: true, clearBreakdown: true });
      setJobsPage(1);
    } else {
      const initialCvState: CvPopulationCacheState | null =
        resolveDefaultResultsStage(matchingInitialRun) === "cv-generation"
          ? { key: getCvStageStateKey(matchingInitialRun), jobs: initialJobs, authoritative: false }
          : null;
      cvPopulationStateRef.current = initialCvState;
      setCvPopulationState(initialCvState);
      jobsErrorRef.current = null;
      setJobsError(null);
    }
    setError(null);
    setActionNotice(null);
    setRetryingPdfIds({});
    setPdfRetryErrors({});

    void loadRunDetail(!matchingInitialRun, detailSession);
    void loadRecentEvents({ isInitial: true, session: eventsSession, signal: controller?.signal });

    return () => {
      detailSessionRef.current += 1;
      eventsSessionRef.current += 1;
      finalizationSessionRef.current += 1;
      detailRequestIdRef.current += 1;
      eventsRequestIdRef.current += 1;
      jobsRequestIdRef.current += 1;
      inFlightJobsRequestRef.current = null;
      controller?.abort();
      detailAbortRef.current?.abort();
      eventsAbortRef.current?.abort();
      olderEventsAbortRef.current?.abort();
      jobsAbortRef.current?.abort();
    };
  }, [runId, loadRunDetail, loadRecentEvents, updateRunState, clearStaleJobsState]);

  // Jobs request owner: only this effect triggers jobs fetching on search/filter/page identity
  useEffect(() => {
    if (!runReady) return;
    void loadJobs();
  }, [loadJobs, runReady]);

  useEffect(() => {
    if (activeRun && isTerminal && wasNonTerminalRef.current) {
      void finalizeTerminal();
    }
  }, [activeRun, isTerminal, finalizeTerminal]);

  // Single-flight polling loop for active runs; stops on terminal/paused status or unmount
  useEffect(() => {
    const pollingSession = ++pollingSessionRef.current;
    if (pollTimerRef.current) {
      clearInterval(pollTimerRef.current);
      pollTimerRef.current = null;
    }

    if (!activeRun || !isPollingActive) return;

    pollTimerRef.current = window.setInterval(async () => {
      if (pollInFlightRef.current) return;
      if (typeof document !== "undefined" && document.visibilityState !== "visible") return;

      pollInFlightRef.current = true;
      const controller = typeof AbortController !== "undefined" ? new AbortController() : null;
      pollAbortRef.current = controller;
      try {
        const currentRun = runRef.current;
        const now = Date.now();
        const shouldReconcile =
          isRunOrphanReconcileEligible(currentRun, now) &&
          now - lastReconcileAtRef.current >= RECONCILE_THROTTLE_MS;
        let updatedRun: PipelineRunResource;
        if (shouldReconcile) {
          lastReconcileAtRef.current = now;
          const rec = await reconcileRun(runId, controller?.signal);
          updatedRun = rec.run;
        } else {
          updatedRun = await fetchRun(runId, controller?.signal);
        }
        if (!mountedRef.current || pollingSession !== pollingSessionRef.current) return;
        if (updatedRun.run_id !== runId) {
          throw new Error("Run details response did not match the requested run.");
        }
        setError(null);
        if (isTerminalRunStatus(updatedRun.backend_status)) {
          if (pollTimerRef.current) {
            clearInterval(pollTimerRef.current);
            pollTimerRef.current = null;
          }
          updateRunState(updatedRun);
          if (!followResultsStage(updatedRun)) void finalizeTerminal();
          return;
        }

        updateRunState(updatedRun);
        const stageChanged = followResultsStage(updatedRun);
        if (!isRunPollingActive(updatedRun.backend_status)) {
          await refreshPausedCheckpoint();
          return;
        }
        await pollEvents(controller?.signal, eventsSessionRef.current);
        if (!mountedRef.current || pollingSession !== pollingSessionRef.current) return;
        const shouldRefreshJobs = shouldRefreshActivePollJobs({
          run: updatedRun,
          currentQueryKey: currentJobsQueryKeyRef.current,
          lastLoadedQueryKey: loadedJobsQueryKeyRef.current,
          lastLoadedRevision: lastLoadedJobsRevisionRef.current,
          hasJobsError: jobsErrorRef.current !== null,
          inFlightQueryKey: inFlightJobsRequestRef.current?.queryKey ?? null,
          inFlightStartedAtRevision: inFlightJobsRequestRef.current?.startedAtRevision ?? null,
        });
        if (!stageChanged && shouldRefreshJobs) {
          if (stageFilterRef.current !== "cv-generation") {
            invalidateCvPopulationCache();
          }
          await loadJobs(undefined, undefined, true);
        }
      } catch (err: any) {
        if (
          mountedRef.current &&
          pollingSession === pollingSessionRef.current &&
          err?.name !== "AbortError"
        ) {
          setError(getApiErrorMessage(err, "Failed to refresh run details."));
        }
      } finally {
        if (pollingSession === pollingSessionRef.current) {
          pollInFlightRef.current = false;
          if (pollAbortRef.current === controller) pollAbortRef.current = null;
        }
      }
    }, 2500);

    return () => {
      if (pollTimerRef.current) {
        clearInterval(pollTimerRef.current);
        pollTimerRef.current = null;
      }
      pollingSessionRef.current++;
      pollInFlightRef.current = false;
      pollAbortRef.current?.abort();
      pollAbortRef.current = null;
    };
  }, [runId, isPollingActive, pollEvents, finalizeTerminal, loadJobs, refreshPausedCheckpoint, updateRunState, invalidateCvPopulationCache, followResultsStage]);

  const handleRefresh = useCallback(async () => {
    const refreshDetailRequestId = detailRequestIdRef.current + 1;
    invalidateCvPopulationCache();
    const eventsPromise = eventsHasLoadedRef.current
      ? pollEvents(undefined, eventsSessionRef.current)
      : loadRecentEvents({ isInitial: true, session: eventsSessionRef.current });
    await loadRunDetail(false, detailSessionRef.current, { skipJobsRefreshOnStageChange: true });
    if (!mountedRef.current || detailRequestIdRef.current !== refreshDetailRequestId) {
      await eventsPromise;
      return;
    }
    await Promise.all([
      eventsPromise,
      loadJobsRef.current(undefined, undefined, false, { forceRefreshPopulation: true }),
    ]);
  }, [invalidateCvPopulationCache, pollEvents, loadRecentEvents, loadRunDetail]);

  // Handlers for actions
  const handleCancel = async () => {
    setActionInProgress(true);
    setActionNotice(null);
    try {
      const cancelledRun = await cancelRun(runId);
      setActionNotice(
        cancelledRun.backend_status === "cancelled"
          ? "Run cancelled."
          : "Cancellation request sent."
      );
      setConfirmAction(null);
      invalidateCvPopulationCache();
      await loadRunDetail(false, detailSessionRef.current, { skipJobsRefreshOnStageChange: true });
      if (mountedRef.current) {
        await loadJobsRef.current(undefined, undefined, false, { forceRefreshPopulation: true });
      }
      await pollEvents();
    } catch (err: any) {
      setError(err.message || "Failed to cancel run.");
    } finally {
      setActionInProgress(false);
    }
  };

  const handleArchive = async () => {
    setActionInProgress(true);
    setActionNotice(null);
    try {
      await archiveRun(runId);
      setActionNotice("Run archived.");
      setConfirmAction(null);
      await loadRunDetail(false);
    } catch (err: any) {
      setError(err.message || "Failed to archive run.");
    } finally {
      setActionInProgress(false);
    }
  };

  const handleUnarchive = async () => {
    setActionInProgress(true);
    setActionNotice(null);
    try {
      await unarchiveRun(runId);
      setActionNotice("Run restored to active.");
      setConfirmAction(null);
      await loadRunDetail(false);
    } catch (err: any) {
      setError(err.message || "Failed to restore run.");
    } finally {
      setActionInProgress(false);
    }
  };

  const handleDownloadDebugBundle = async () => {
    setActionInProgress(true);
    try {
      await downloadDebugBundle(runId);
    } catch (err: any) {
      setError(err.message || "Failed to download debug bundle.");
    } finally {
      setActionInProgress(false);
    }
  };

  const handleExportCsv = async () => {
    setActionInProgress(true);
    try {
      await exportRunJobsCsv(runId, {
        stage: stageFilter,
        result_bucket: resultBucketFilter,
        search: activeJobSearch,
        sort: jobSort,
        job_title_include: activeJobTitleInclude,
        job_title_exclude: activeJobTitleExclude,
      });
    } catch (err: any) {
      setError(err.message || "Failed to export jobs CSV.");
    } finally {
      setActionInProgress(false);
    }
  };

  const handleExportFull = async () => {
    setActionInProgress(true);
    try {
      await exportRunJobsFull(runId, {
        stage: stageFilter,
        result_bucket: resultBucketFilter,
        search: activeJobSearch,
        sort: jobSort,
        job_title_include: activeJobTitleInclude,
        job_title_exclude: activeJobTitleExclude,
      });
    } catch (err: any) {
      setError(err.message || "Failed to export full job data.");
    } finally {
      setActionInProgress(false);
    }
  };
  // Bookmark toggle
  const handleToggleBookmark = async (job: RunJobItem) => {
    const isBookmarked = Boolean(job.bookmarked);
    setJobs((prev) =>
      prev.map((j) => (j.run_job_id === job.run_job_id ? { ...j, bookmarked: !isBookmarked } : j))
    );
    try {
      if (isBookmarked) {
        await clearJobBookmark(runId, job.run_job_id);
      } else {
        await setJobBookmark(runId, job.run_job_id);
      }
    } catch (err: any) {
      setJobs((prev) =>
        prev.map((j) => (j.run_job_id === job.run_job_id ? { ...j, bookmarked: isBookmarked } : j))
      );
      notificationStore.notify({
        dedupe: "bm:err:" + job.run_job_id,
        type: "error",
        title: "Bookmark failed",
        message: err.message || "Could not update bookmark.",
      });
    }
  };

  const clearJobDownloadError = (runJobId: string) => {
    setCvDownloadErrors((prev) => {
      if (!(runJobId in prev)) return prev;
      const next = { ...prev };
      delete next[runJobId];
      return next;
    });
  };

  const handleDownloadCv = async (job: RunJobItem) => {
    const caps = resolveJobCvCapabilities(job);
    const versionId = String(job.current_cv_version_id || "");
    if (!caps.mdAvailable || !versionId) return;
    const { downloadQualityTag } = resolveJobCvOutcome(job);
    const key = `${job.run_job_id}:md`;
    clearJobDownloadError(job.run_job_id);
    setDownloadingKey(key);
    try {
      await downloadCvVersion(
        versionId,
        "cv-" + job.run_job_id.slice(0, 8) + ".md",
        downloadQualityTag ? { qualityStatus: downloadQualityTag } : undefined
      );
    } catch (err: any) {
      const message = getApiErrorMessage(err, "Could not download CV.");
      setCvDownloadErrors((prev) => ({ ...prev, [job.run_job_id]: message }));
      notificationStore.notify({
        dedupe: "cv:dl:err:" + versionId,
        type: "error",
        title: "Download failed",
        message,
      });
    } finally {
      setDownloadingKey((curr) => (curr === key ? null : curr));
    }
  };

  const handleDownloadCvPdf = async (job: RunJobItem) => {
    const caps = resolveJobCvCapabilities(job);
    const versionId = String(job.current_cv_version_id || "");
    if (!caps.pdfAvailable || !versionId) return;
    const { downloadQualityTag } = resolveJobCvOutcome(job);
    const key = `${job.run_job_id}:pdf`;
    clearJobDownloadError(job.run_job_id);
    setDownloadingKey(key);
    try {
      await downloadCvPdf(
        versionId,
        `cv-${job.run_job_id.slice(0, 8)}.pdf`,
        downloadQualityTag ? { qualityStatus: downloadQualityTag } : undefined
      );
    } catch (err: any) {
      const message = getApiErrorMessage(err, "PDF is not available for this CV.");
      setCvDownloadErrors((prev) => ({ ...prev, [job.run_job_id]: message }));
      notificationStore.notify({
        dedupe: "cv:pdf:err:" + versionId,
        type: "error",
        title: "PDF download failed",
        message,
      });
    } finally {
      setDownloadingKey((curr) => (curr === key ? null : curr));
    }
  };

  const handleDownloadCvArchive = async (job: RunJobItem) => {
    const caps = resolveJobCvCapabilities(job);
    if (!caps.zipAvailable) return;
    const { downloadQualityTag } = resolveJobCvOutcome(job);
    const key = `${job.run_job_id}:zip`;
    clearJobDownloadError(job.run_job_id);
    setDownloadingKey(key);
    try {
      await downloadJobCvArchive(
        runId,
        job.run_job_id,
        downloadQualityTag ? { qualityStatus: downloadQualityTag } : undefined
      );
    } catch (err: any) {
      const message = getApiErrorMessage(err, "Could not download CV archive.");
      setCvDownloadErrors((prev) => ({ ...prev, [job.run_job_id]: message }));
      notificationStore.notify({
        dedupe: "cv:zip:err:" + job.run_job_id,
        type: "error",
        title: "CV archive download failed",
        message,
      });
    } finally {
      setDownloadingKey((curr) => (curr === key ? null : curr));
    }
  };

  const handleRetryPdf = async (job: RunJobItem) => {
    const caps = resolveJobCvCapabilities(job);
    const versionId = String(job.current_cv_version_id || "").trim();
    if (!caps.retryPdfAvailable || !versionId || retryingPdfIds[job.run_job_id]) return;

    const session = detailSessionRef.current;
    const activeEl = typeof document !== "undefined" ? document.activeElement : null;
    const retryButtonFocused =
      activeEl !== null &&
      typeof (activeEl as HTMLElement).getAttribute === "function" &&
      (activeEl as HTMLElement).getAttribute("data-retry-pdf-job") === job.run_job_id;

    setRetryingPdfIds((prev) => ({ ...prev, [job.run_job_id]: true }));
    clearJobDownloadError(job.run_job_id);
    setPdfRetryErrors((prev) => {
      if (!(job.run_job_id in prev)) return prev;
      const next = { ...prev };
      delete next[job.run_job_id];
      return next;
    });

    try {
      await retryCvPdf(versionId);
      if (!mountedRef.current || detailSessionRef.current !== session) return;

      notificationStore.notify({
        dedupe: "cv:retry-pdf:" + versionId,
        type: "success",
        title: "PDF Ready",
        message: "PDF rendered from stored Markdown for " + (job.title || "job") + ".",
      });
      invalidateCvPopulationCache();
      await loadRunDetail(false, session, { skipJobsRefreshOnStageChange: true });
      if (mountedRef.current && detailSessionRef.current === session) {
        if (retryButtonFocused) {
          pendingPdfFocusJobIdRef.current = job.run_job_id;
        }
        await loadJobsRef.current(undefined, undefined, false, { forceRefreshPopulation: true });
      }
      if (mountedRef.current && detailSessionRef.current === session && retryButtonFocused) {
        const pdfBtn = pdfButtonRefs.current[job.run_job_id];
        if (pdfBtn && !pdfBtn.disabled && typeof pdfBtn.focus === "function") {
          pendingPdfFocusJobIdRef.current = null;
          pdfBtn.focus();
        }
      }
    } catch (err: any) {
      if (pendingPdfFocusJobIdRef.current === job.run_job_id) {
        pendingPdfFocusJobIdRef.current = null;
      }
      if (!mountedRef.current || detailSessionRef.current !== session) return;
      const message = getApiErrorMessage(err, "PDF retry failed. Keep using Markdown or inspect Console.");
      setPdfRetryErrors((prev) => ({ ...prev, [job.run_job_id]: message }));
      notificationStore.notify({
        dedupe: "cv:retry-pdf:err:" + versionId,
        type: "error",
        title: "PDF Retry Failed",
        message,
      });
    } finally {
      if (mountedRef.current && detailSessionRef.current === session) {
        setRetryingPdfIds((prev) => {
          if (!(job.run_job_id in prev)) return prev;
          const next = { ...prev };
          delete next[job.run_job_id];
          return next;
        });
      }
    }
  };

  // Open Regenerate Dialog
  const handleOpenRegenerate = (job: RunJobItem) => {
    setRegenerateJob(job);
    setRegeneratePrompt("");
  };

  // Confirm Regenerate
  const handleConfirmRegenerate = async () => {
    if (!regenerateJob) return;
    setRegenerating(true);
    try {
      await regenerateCvVersion(
        runId,
        regenerateJob.run_job_id,
        typeof regenerateJob.current_cv_version_id === "string" ? regenerateJob.current_cv_version_id : null
      );
      notificationStore.notify({
        dedupe: "cv:regen:" + regenerateJob.run_job_id,
        type: "success",
        title: "Regeneration Queued",
        message: "CV regeneration started for " + regenerateJob.title + ".",
      });
      setRegenerateJob(null);
      invalidateCvPopulationCache();
      await loadRunDetail(false, detailSessionRef.current, { skipJobsRefreshOnStageChange: true });
      if (mountedRef.current) {
        await loadJobsRef.current(undefined, undefined, false, { forceRefreshPopulation: true });
      }
    } catch (err: any) {
      notificationStore.notify({
        dedupe: "cv:regen:err:" + regenerateJob.run_job_id,
        type: "error",
        title: "Regeneration Failed",
        message: err.message || "Could not queue regeneration.",
      });
    } finally {
      setRegenerating(false);
    }
  };

  // Open Manual Generate Dialog (outside Top N)
  const handleOpenManualGenerate = (job: RunJobItem) => {
    setManualGenerateJob(job);
    setManualGenerateReason("");
  };

  // Confirm Manual Generate
  const handleConfirmManualGenerate = async () => {
    if (!manualGenerateJob) return;
    const trimmedReason = manualGenerateReason.trim();
    if (!trimmedReason) return;
    setManualGenerating(true);
    try {
      await generateManualCvVersion(runId, manualGenerateJob.run_job_id, trimmedReason);
      notificationStore.notify({
        dedupe: "cv:manual-gen:" + manualGenerateJob.run_job_id,
        type: "success",
        title: "Manual CV Generation Queued",
        message: "Stage 7 CV generation started for " + manualGenerateJob.title + " without altering ranking.",
      });
      setManualGenerateJob(null);
      setManualGenerateReason("");
      invalidateCvPopulationCache();
      await loadRunDetail(false, detailSessionRef.current, { skipJobsRefreshOnStageChange: true });
      if (mountedRef.current) {
        await loadJobsRef.current(undefined, undefined, false, { forceRefreshPopulation: true });
      }
    } catch (err: any) {
      notificationStore.notify({
        dedupe: "cv:manual-gen:err:" + manualGenerateJob.run_job_id,
        type: "error",
        title: "Manual CV Generation Failed",
        message: err.message || "Could not queue manual CV generation.",
      });
    } finally {
      setManualGenerating(false);
    }
  };

  // Helper to extract application URL safely
  const getJobApplicationUrl = (item: RunJobItem): string => {
    const rawUrl =
      item.source_url ||
      item.job_url ||
      (item.source_snapshot as any)?.job_url ||
      (item.source_snapshot as any)?.jobUrl ||
      (item.source_snapshot as any)?.applyUrl ||
      (item.source_snapshot as any)?.url ||
      "";
    if (!rawUrl || typeof rawUrl !== "string") {
      return "#";
    }
    const clean = rawUrl.trim();
    return clean.startsWith("http://") || clean.startsWith("https://") ? clean : "#";
  };

  // Format skills list with prototype 5 + overflow chip
  const renderSkillChips = (item: RunJobItem) => {
    const skillsList = extractRequiredJobSkills(item);
    if (skillsList.length === 0) {
      return <span style={{ color: "var(--muted)", fontSize: 12 }}>—</span>;
    }
    const visible = skillsList.slice(0, 5);
    const extra = skillsList.length - visible.length;
    return (
      <div className="skill-list">
        {visible.map((s, idx) => (
          <span key={idx} className="skill-chip">
            {s}
          </span>
        ))}
        {extra > 0 && <span className="skill-chip">+{extra} more</span>}
      </div>
    );
  };

  // Format job attributes
  const renderJobAttributes = (item: RunJobItem) => {
    const snapshot = (item.source_snapshot || item.attributes || {}) as Record<string, any>;
    const loc = item.location || snapshot.location || snapshot.city;
    const mode = snapshot.work_mode || snapshot.workMode || item.work_mode;
    const lang = snapshot.language || item.language;
    const sen = snapshot.seniority || item.seniority;
    const fam = snapshot.role_family || snapshot.job_family || snapshot.roleFamily || item.role_family;
    const dom = snapshot.domain || snapshot.industry || item.domain;

    const attrs = [
      ["Location", loc],
      ["Work Mode", mode],
      ["Language", lang],
      ["Seniority", sen],
      ["Job Family", fam],
      ["Domain", dom],
    ];
    const present = attrs.filter(([, value]) => value !== undefined && value !== null && String(value).trim());
    if (present.length === 0) return <span style={{ color: "var(--muted)", fontSize: 12 }}>No job attributes provided.</span>;

    return (
      <div className="job-attributes" style={{ minWidth: 0 }}>
        {present.map(([label, val]) => (
          <div key={label} className="job-attribute" style={{ minWidth: 0, overflowWrap: "anywhere", wordBreak: "break-word" }}>
            <span>{label}</span>
            <span style={{ fontSize: 12, fontWeight: 400, lineHeight: 1.4, overflowWrap: "anywhere", wordBreak: "break-word" }}>
              {formatDisplayValue(val)}
            </span>
          </div>
        ))}
      </div>
    );
  };

  // Pagination calculation
  const safeJobsTotal = Number.isFinite(jobsTotal) && jobsTotal >= 0 ? jobsTotal : 0;
  const safeJobsPageSize = Number.isFinite(jobsPageSize) && jobsPageSize > 0 ? jobsPageSize : 10;
  const safeJobsPage = Number.isFinite(jobsPage) && jobsPage > 0 ? jobsPage : 1;
  const totalPages = Math.max(1, Math.ceil(safeJobsTotal / safeJobsPageSize));
  const pageStart = safeJobsTotal ? (safeJobsPage - 1) * safeJobsPageSize + 1 : 0;
  const pageEnd = Math.min(safeJobsTotal, safeJobsPage * safeJobsPageSize);

  // Toggle select all visible jobs
  const isAllVisibleSelected = jobs.length > 0 && jobs.every((j) => selectedJobIds.includes(j.run_job_id));
  const isSomeVisibleSelected = !isAllVisibleSelected && jobs.some((j) => selectedJobIds.includes(j.run_job_id));

  const handleToggleSelectAllVisible = () => {
    if (isAllVisibleSelected) {
      const visibleIds = new Set(jobs.map((j) => j.run_job_id));
      setSelectedJobIds((prev) => prev.filter((id) => !visibleIds.has(id)));
    } else {
      const combined = new Set([...selectedJobIds, ...jobs.map((j) => j.run_job_id)]);
      setSelectedJobIds(Array.from(combined));
    }
  };
  const visibleStages = useMemo(
    () =>
      projectVisibleStages(activeRun?.stages, {
        run: activeRun,
        cvBreakdown:
          cvBreakdown && !(jobsError && loadedJobsQueryKeyRef.current !== currentJobsQueryKey)
            ? cvBreakdown
            : undefined,
        cvJobs:
          cvPopulationState && cvPopulationState.key === cvStageStateKey
            ? cvPopulationState.jobs
            : undefined,
      }),
    [activeRun, cvBreakdown, jobsError, currentJobsQueryKey, cvPopulationState, cvStageStateKey]
  );
  const visibleProgress = useMemo(
    () => projectVisibleProgress(activeRun, visibleStages),
    [activeRun, visibleStages]
  );
  const cvStageProjection = useMemo(
    () => visibleStages.find((st) => st.stage_id === "cv-generation") || null,
    [visibleStages]
  );
  const hasLoadedCurrentQuery = loadedJobsQueryKeyRef.current === currentJobsQueryKey;

  if (loading) {
    return <LoadingState message="Loading run details..." />;
  }

  if (isRunIdentityPending) {
    return <LoadingState message="Loading run details..." />;
  }

  if (error && !activeRun) {
    return (
      <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
        <Button variant="secondary" onClick={onBack} style={{ alignSelf: "flex-start" }}>
          ← Back to Runs
        </Button>
        <ErrorState
          title="Failed to load run details"
          message={error}
          actionLabel="Retry"
          onRetry={() => {
            void loadRunDetail(true, detailSessionRef.current);
          }}
          retrying={loading}
        />
      </div>
    );
  }

  if (!activeRun) {
    return (
      <EmptyState
        title="Run not found"
        description="The requested run could not be located."
        actionLabel="Back to Runs"
        onAction={onBack}
      />
    );
  }

  const run = activeRun;

  const runStatusCfg = statusMap[run.backend_status] || {
    variant: "neutral" as StatusVariant,
    label: run.display_status || run.backend_status,
  };
  const runStatusLabel = run.backend_status === "cancelled"
    ? runStatusCfg.label
    : run.display_status || runStatusCfg.label;

  // Extract input details
  const input = run.input;
  let parsedProfile: Record<string, any> | null = null;
  let parsedSources: any[] = [];
  if (input?.candidate_profile_json) {
    try { parsedProfile = JSON.parse(input.candidate_profile_json); } catch {}
  }
  const manifestSource = input?.jobs_manifest_json || input?.jobs_input_manifest_json;
  if (manifestSource) {
    try {
      const manifest = typeof manifestSource === "string" ? JSON.parse(manifestSource) : manifestSource;
      if (manifest.sources && Array.isArray(manifest.sources)) {
        parsedSources = manifest.sources;
      } else if (manifest.source_filenames && Array.isArray(manifest.source_filenames)) {
        parsedSources = manifest.source_filenames.map((name: string) => ({
          type: "upload",
          filename: name,
          record_count: input?.record_count ?? 0,
        }));
      }
    } catch {}
  } else if (Array.isArray(input?.sources)) {
    parsedSources = input.sources;
  }
  const candidateProfileObj = input?.candidate_profile;
  const profileName =
    candidateProfileObj?.name ||
    input?.candidate_profile_name ||
    parsedProfile?.name ||
    parsedProfile?.profile_name ||
    input?.candidate_profile_source ||
    "Candidate Profile";
  const profileRevision =
    candidateProfileObj?.revision ??
    input?.candidate_profile_revision ??
    parsedProfile?.revision;
  const profileIdValue =
    candidateProfileObj?.profile_id ||
    (input?.candidate_profile_id as string | undefined) ||
    (input?.profile_id as string | undefined) ||
    parsedProfile?.candidate_profile_id ||
    parsedProfile?.profile_id ||
    parsedProfile?.id ||
    (typeof input?.candidate_profile_source === "string" &&
    input.candidate_profile_source !== "default_config" &&
    input.candidate_profile_source !== "Upload"
      ? input.candidate_profile_source
      : undefined);
  const profileId = profileIdValue || "—";
  const profileState =
    parsedProfile?.archived || (candidateProfileObj as any)?.archived
      ? "Archived · historical reference"
      : "Active";
  const uploadFileName =
    input?.original_filename ||
    input?.upload_file_name ||
    input?.filename ||
    parsedSources.find((s: any) => s.type === "upload")?.filename ||
    "";
  const scanSources = parsedSources.filter((s: any) => s.type === "scan");

  return (
    <div className="content-container run-detail-page details-page-layout">
      {/* Top Header Navigation */}
      <div className="details-page-head">
        <a
          className="details-page-back"
          href="#/runs"
          onClick={(e) => {
            e.preventDefault();
            onBack();
          }}
        >
          ← Back to Runs
        </a>
        <div className="page-head">
          <div>
            <p className="eyebrow">Run Details</p>
            <h2>Run {run.run_name || run.run_id}</h2>
            <p>Review run inputs and pipeline results.</p>
          </div>

          <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}>
            <Button
              variant="secondary"
              onClick={() => {
                void handleRefresh();
              }}
              disabled={actionInProgress}
            >
              Refresh
            </Button>

            {run.debug_bundle?.status === "available" && (
              <Button
                variant="secondary"
                onClick={handleDownloadDebugBundle}
                disabled={actionInProgress}
              >
                Download Debug Bundle
              </Button>
            )}

            {run.capabilities.cancel && (
              <Button
                variant="danger"
                onClick={() => setConfirmAction("cancel")}
                disabled={actionInProgress}
              >
                Cancel Run
              </Button>
            )}

            {run.capabilities.archive && (
              <Button
                variant="secondary"
                onClick={() => setConfirmAction("archive")}
                disabled={actionInProgress}
              >
                Archive
              </Button>
            )}

            {run.capabilities.unarchive && (
              <Button
                variant="secondary"
                onClick={() => setConfirmAction("unarchive")}
                disabled={actionInProgress}
              >
                Restore
              </Button>
            )}
          </div>
        </div>
      </div>

      {actionNotice && (
        <div className="notice success" role="status">
          {actionNotice}
        </div>
      )}

      {error && (
        <div
          className="notice error"
          role="alert"
          style={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 12,
            flexWrap: "wrap",
          }}
        >
          <span>{error}</span>
          <Button
            size="compact"
            variant="secondary"
            onClick={() => {
              void handleRefresh();
            }}
            loading={detailRefreshing}
            disabled={actionInProgress || detailRefreshing}
          >
            Retry
          </Button>
        </div>
      )}

      {finalRefreshError && (
        <div className="notice error" role="alert">
          {finalRefreshError}
        </div>
      )}

      {/* Terminal / Recovery / Failure Banner */}
      {(run.backend_status === "failed" || run.backend_status === "cancelled" || (isTerminal && (run.partial_completion || run.errors?.code || (run.integrity_warnings && run.integrity_warnings.length > 0)))) && (
        <div className="notice danger" role="alert" style={{ display: "flex", flexDirection: "column", gap: 8 }}>
          <div style={{ fontWeight: 600, fontSize: 15 }}>
            {run.backend_status === "cancelled"
              ? "Run Cancelled"
              : run.backend_status === "failed"
              ? "Run Failed or Interrupted"
              : "Run Completed with Warnings / Partial Completion"}
          </div>
          {run.errors?.message && <div>{run.errors.message}</div>}
          {run.status_detail && <div style={{ fontSize: 13 }}>Detail: {run.status_detail}</div>}
          {run.partial_completion && (
            <div style={{ fontSize: 13 }}>
              Partial completion: evaluated stages and usable results have been retained and remain inspectable below.
            </div>
          )}
          {run.integrity_warnings && run.integrity_warnings.length > 0 && (
            <div style={{ fontSize: 12 }}>
              <strong>Integrity checks:</strong> {run.integrity_warnings.map((w) => w.code).join(", ")}
            </div>
          )}
        </div>
      )}
      {/* Section 1: Run Overview */}
      <details className="section-card collapsible-section drawer-section" open>
        <summary>
          <span className="section-heading">
            <strong>Run Overview</strong>
            <span>Current lifecycle information for this run.</span>
          </span>
          <span className="drawer-status">
            <StatusBadge status={runStatusCfg.variant} label={runStatusLabel} />
          </span>
        </summary>
        <div className="section-content drawer-section-content">
          <dl className="details-grid">
            <div className="detail-item">
              <dt>Run ID</dt>
              <dd title={run.run_id} style={{ overflowWrap: "anywhere", wordBreak: "break-word" }}>{formatIdentifier(run.run_id)}</dd>
            </div>
            <div className="detail-item">
              <dt>Run Name</dt>
              <dd style={{ overflowWrap: "anywhere", wordBreak: "break-word" }}>{run.run_name || <span title={run.run_id}>{formatIdentifier(run.run_id)}</span>}</dd>
            </div>
            <div className="detail-item">
              <dt>Created</dt>
              <dd style={{ overflowWrap: "anywhere", wordBreak: "break-word" }}>{formatTimestamp(run.created_at)}</dd>
            </div>
            <div className="detail-item">
              <dt>Started</dt>
              <dd style={{ overflowWrap: "anywhere", wordBreak: "break-word" }}>{formatTimestamp(run.started_at || run.created_at)}</dd>
            </div>
            <div className="detail-item">
              <dt>Finished</dt>
              <dd style={{ overflowWrap: "anywhere", wordBreak: "break-word" }}>{formatTimestamp(run.finished_at)}</dd>
            </div>
            <div className="detail-item">
              <dt>Status Detail</dt>
              <dd style={{ overflowWrap: "anywhere", wordBreak: "break-word" }}>{run.status_detail || "—"}</dd>
            </div>
            {run.stages && run.stages.length > 0 && (
              <div className="detail-item">
                <dt>Stage Progress</dt>
                <dd data-visible-progress={`${visibleProgress.completed}/${visibleProgress.total}`}>
                  {visibleProgress.completed} / {visibleProgress.total} stages
                </dd>
              </div>
            )}
          </dl>
        </div>
      </details>

      {/* Section 2: Run Input */}
      <details className="section-card collapsible-section drawer-section" open>
        <summary>
          <span className="section-heading">
            <strong>Run Input</strong>
            <span>Read-only inputs used when this run was triggered.</span>
          </span>
        </summary>
        <div className="section-content drawer-section-content">
          <dl className="details-grid run-input-details">
            <div className="detail-item">
              <dt>Job Input</dt>
              <dd style={{ overflowWrap: "anywhere", wordBreak: "break-word" }}>
                {uploadFileName && scanSources.length > 0
                  ? "Upload + Scan outputs"
                  : scanSources.length > 0
                  ? "Output from Scan"
                  : String(uploadFileName || (input?.jobs_input_source as string) || "Upload")}
              </dd>
            </div>
            {uploadFileName && (
              <div className="detail-item">
                <dt>Uploaded File</dt>
                <dd style={{ overflowWrap: "anywhere", wordBreak: "break-word" }}>{String(uploadFileName)}</dd>
              </div>
            )}
            {scanSources.length > 0 && (
              <div className="detail-item">
                <dt>Source Scans</dt>
                <dd style={{ overflowWrap: "anywhere", wordBreak: "break-word" }}>{scanSources.map((s: any) => s.scan_name || s.scan_id).join(", ")}</dd>
              </div>
            )}
            <div className="detail-item">
              <dt>Candidate Profile</dt>
              <dd style={{ overflowWrap: "anywhere", wordBreak: "break-word" }}>
                {profileIdValue ? (
                  <a
                    href={`#/candidate-profile/${encodeURIComponent(String(profileIdValue))}`}
                    className="run-id-link"
                    aria-label={`Open candidate profile ${profileName}`}
                  >
                    {profileName}
                  </a>
                ) : (
                  profileName
                )}
                {profileRevision ? ` (Rev ${profileRevision})` : ""}
              </dd>
            </div>
            <div className="detail-item">
              <dt>Profile ID</dt>
              <dd style={{ overflowWrap: "anywhere", wordBreak: "break-word" }}>
                {profileIdValue ? (
                  <a
                    href={`#/candidate-profile/${encodeURIComponent(String(profileIdValue))}`}
                    className="run-id-link"
                    aria-label={`Open candidate profile with ID ${profileIdValue}`}
                  >
                    {profileIdValue}
                  </a>
                ) : (
                  profileId
                )}
              </dd>
            </div>
            <div className="detail-item">
              <dt>Profile State</dt>
              <dd style={{ overflowWrap: "anywhere", wordBreak: "break-word" }}>{profileState}</dd>
            </div>
            <div className="detail-item">
              <dt>Configuration Snapshot</dt>
              <dd style={{ overflowWrap: "anywhere", wordBreak: "break-word" }}>Pipeline Settings and Synonyms captured when this run was triggered.</dd>
            </div>
          </dl>
        </div>
      </details>

      {/* Section 3: Pipeline Results */}
      <details className="section-card collapsible-section drawer-section" open>
        <summary>
          <span className="section-heading">
            <strong>Pipeline Results</strong>
            <span>Includes passed and rejected jobs evaluated at the selected stage.</span>
          </span>
        </summary>
        <div className="section-content drawer-section-content">
          {/* Stage Tabs Filter */}
          <div className="results-filters">
            <div className="stage-filter" style={{ width: "100%" }}>
              <FilterTabs
                className="pipeline-stage-tabs"
                items={VISIBLE_PIPELINE_STAGES.map(({ stage_id, label }) => ({ id: stage_id, label, dataAttribute: "data-pipeline-stage" }))}
                activeId={stageFilter}
                ariaLabel="Pipeline stages"
                panelId="run-results-panel"
                onChange={(stageId) => {
                  stageFilterPinnedRef.current = true;
                  const nextStage = stageId as RunStageId;
                  if (nextStage !== stageFilter) {
                    clearStaleJobsState({ clearPopulation: true, clearError: true });
                  }
                  setStageFilter(nextStage);
                  setResultBucketFilter("all");
                  setJobsPage(1);
                  setSelectedJobIds([]);
                }}
              />
            </div>
          </div>

          {/* Results Toolbar with Search, Summary Cards, and Export Button */}
          <div className="results-toolbar">
            <input
              className="field page-search-input results-search"
              id="jobResultsSearch"
              type="search"
              value={jobSearch}
              onChange={(e) => setJobSearch(e.target.value)}
              placeholder="Search jobs, attributes, skills, or outcomes"
              aria-label="Search pipeline results"
            />
            <label className="run-page-size" htmlFor="jobResultsTitleInclude">
              Include job titles
              <textarea
                id="jobResultsTitleInclude"
                className="field"
                rows={2}
                value={jobTitleInclude}
                onChange={(e) => setJobTitleInclude(e.target.value)}
                placeholder={'"AI" AND "Analytics"'}
                aria-label="Include job titles"
              />
            </label>
            <label className="run-page-size" htmlFor="jobResultsTitleExclude">
              Exclude job titles
              <textarea
                id="jobResultsTitleExclude"
                className="field"
                rows={2}
                value={jobTitleExclude}
                onChange={(e) => setJobTitleExclude(e.target.value)}
                placeholder={'"Duales" OR "Contractor"'}
                aria-label="Exclude job titles"
              />
            </label>
            <div className="results-toolbar-actions">
              <label className="run-page-size" htmlFor="jobResultsSort">
                Sort by:
                <select
                  id="jobResultsSort"
                  className="field"
                  value={jobSort}
                  onChange={(e) => {
                    setJobSort(e.target.value as "score_desc" | "title_asc");
                    setJobsPage(1);
                  }}
                >
                  <option value="score_desc">Relevance score</option>
                  <option value="title_asc">Title A–Z</option>
                </select>
              </label>
              <FilterTabs
                  className="pipeline-summary"
                  items={["all", "passed", "rejected"].map((id) => ({
                    id,
                    label: id === "all" ? "Total Evaluated" : id === "passed" ? "Passed" : "Rejected",
                    count:
                      (jobsError && !hasLoadedCurrentQuery) || !jobsMeta
                        ? undefined
                        : id === "all"
                        ? jobsMeta.total_evaluated
                        : id === "passed"
                        ? jobsMeta.passed
                        : jobsMeta.rejected,
                    countColor: id === "passed" ? "var(--success)" : id === "rejected" ? "var(--danger)" : undefined,
                    className: "summary-card",
                    dataAttribute: "data-pipeline-result",
                  }))}
                  activeId={resultBucketFilter}
                  ariaLabel="Pipeline result filter"
                  panelId="run-results-panel"
                  onChange={(id) => {
                    setResultBucketFilter(id as "all" | "passed" | "rejected");
                    setJobsPage(1);
                  }}
                />

              {run.capabilities.export && (
                <>
                  <Button
                    id="exportRunResults"
                    size="compact"
                    variant="secondary"
                    onClick={handleExportCsv}
                    disabled={actionInProgress}
                  >
                    Export CSV
                  </Button>
                  <Button
                    id="exportRunFullResults"
                    size="compact"
                    variant="secondary"
                    onClick={handleExportFull}
                    disabled={actionInProgress}
                  >
                    Export full data
                  </Button>
                </>
              )}
            </div>
          </div>
          {/* Run Panel with Selection Banner, Table, and Pagination */}
          <div className="run-panel" id="run-results-panel" role="tabpanel" aria-label="Pipeline results">
            {stageFilter === "cv-generation" && cvStageProjection && !(jobsError && !hasLoadedCurrentQuery) && !(jobsLoading && !hasLoadedCurrentQuery) && (
              <div
                className="cv-stage-summary"
                role="status"
                aria-live="polite"
                data-backend-stages={cvStageProjection.backend_stage_ids.join(",")}
              >
                <StatusBadge
                  status={
                    cvStageProjection.status === "succeeded"
                      ? "success"
                      : cvStageProjection.status === "running"
                      ? "info"
                      : cvStageProjection.status === "failed"
                      ? "danger"
                      : cvStageProjection.status === "partial" || cvStageProjection.status === "warning"
                      ? "warn"
                      : "neutral"
                  }
                  label={activeStageLabel ? `${activeStageLabel} in progress` : cvStageProjection.display_label || cvStageProjection.label}
                />
                {!activeStageLabel && cvStageProjection.status !== "running" && cvStageProjection.detail && (
                  <span className="cv-stage-summary-detail">{cvStageProjection.detail}</span>
                )}
                {cvStageProjection.breakdown ? (
                  <span className="cv-stage-summary-counts" data-total-jobs={cvStageProjection.breakdown.total}>
                    {[
                      `${cvStageProjection.breakdown.total} total`,
                      cvStageProjection.breakdown.running > 0 ? `${cvStageProjection.breakdown.running} active` : null,
                      cvStageProjection.breakdown.accepted > 0 ? `${cvStageProjection.breakdown.accepted} accepted` : null,
                      cvStageProjection.breakdown.pdf_failed > 0 ? `${cvStageProjection.breakdown.pdf_failed} PDF unavailable` : null,
                      cvStageProjection.breakdown.review_required > 0 ? `${cvStageProjection.breakdown.review_required} review required` : null,
                      (cvStageProjection.breakdown.not_validated ?? 0) > 0 ? `${cvStageProjection.breakdown.not_validated} not validated` : null,
                      cvStageProjection.breakdown.failed > 0 ? `${cvStageProjection.breakdown.failed} failed` : null,
                      cvStageProjection.breakdown.analysis_only > 0 ? `${cvStageProjection.breakdown.analysis_only} analysis-only` : null,
                      cvStageProjection.breakdown.skipped > 0 ? `${cvStageProjection.breakdown.skipped} skipped` : null,
                    ]
                      .filter(Boolean)
                      .join(" · ")}
                  </span>
                ) : cvStageProjection.recomputed_counts ? (
                  <span className="cv-stage-summary-counts">
                    {cvStageProjection.recomputed_counts.passed} passed · {cvStageProjection.recomputed_counts.rejected} rejected
                  </span>
                ) : null}
              </div>
            )}
            {selectedJobIds.length > 0 && (
              <div className="run-selection">
                <div className="run-selection-copy">
                  <strong>{selectedJobIds.length} job{selectedJobIds.length === 1 ? "" : "s"} selected</strong>
                  <span>Export applies only to selected jobs in the current stage and filters.</span>
                </div>
              </div>
            )}

            {jobsLoading && !hasLoadedCurrentQuery ? (
              <LoadingState message="Loading jobs..." />
            ) : jobsError && !hasLoadedCurrentQuery ? (
              <ErrorState
                title={stageFilter === "cv-generation" ? "Failed to load CV results" : "Failed to load pipeline jobs"}
                message={jobsError}
                actionLabel="Retry"
                onRetry={() => {
                  void loadJobs(jobsPage, undefined, false, { forceRefreshPopulation: true });
                }}
                retrying={jobsLoading}
              />
            ) : (
              <div className="table-card" aria-busy={jobsLoading || undefined} style={{ position: "relative" }}>
                {jobsLoading && <div style={{ position: "absolute", inset: 0, zIndex: 1, display: "grid", placeItems: "start center", paddingTop: 12, pointerEvents: "none" }}><LoadingState message="Refreshing..." /></div>}
                {jobsError && (
                  <div
                    className="notice error"
                    role="alert"
                    style={{
                      margin: 12,
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "space-between",
                      gap: 12,
                      flexWrap: "wrap",
                    }}
                  >
                    <span>{jobsError}</span>
                    <Button
                      size="compact"
                      variant="secondary"
                      onClick={() => {
                        void loadJobs(jobsPage, undefined, false, { forceRefreshPopulation: true });
                      }}
                      disabled={jobsLoading}
                    >
                      Retry
                    </Button>
                  </div>
                )}
                <div className="table-scroll" tabIndex={0} role="region" aria-label="Pipeline job results">
                  <table className="run-table jobs-table">
                    <thead>
                      <tr>
                        <th>
                          <input
                            id="selectAllJobResults"
                            type="checkbox"
                            aria-label="Select all visible job results"
                            checked={isAllVisibleSelected}
                            ref={(el) => {
                              if (el) el.indeterminate = isSomeVisibleSelected;
                            }}
                            onChange={handleToggleSelectAllVisible}
                          />{" "}
                          Job &amp; Actions
                        </th>
                        <th>Job Attributes</th>
                        <th>Required Skills</th>
                        <th>Pipeline Outcome</th>
                      </tr>
                    </thead>
                    <tbody>
                      {jobs.length === 0 ? (
                        <tr>
                          <td colSpan={4} style={{ textAlign: "center", padding: "32px 16px", color: "var(--muted)" }}>
                            No jobs match current filters.
                          </td>
                        </tr>
                      ) : (
                        jobs.map((item) => {
                          const appUrl = getJobApplicationUrl(item);
                          const jobTitle = item.title || "Job";
                          const cvCaps = resolveJobCvCapabilities(item);
                          const cvOutcome = resolveJobCvOutcome(item);
                          const isBookmarked = Boolean(item.bookmarked);
                          const isSelected = selectedJobIds.includes(item.run_job_id);
                          const showCvRowActions =
                            stageFilter === "cv-generation" ||
                            cvCaps.hasAnyArtifacts ||
                            cvCaps.mdAvailable ||
                            cvCaps.pdfAvailable ||
                            cvCaps.zipAvailable ||
                            cvCaps.retryPdfAvailable ||
                            cvCaps.regenerateAvailable;
                          const pdfBusy = downloadingKey === `${item.run_job_id}:pdf`;
                          const mdBusy = downloadingKey === `${item.run_job_id}:md`;
                          const zipBusy = downloadingKey === `${item.run_job_id}:zip`;
                          const retryingPdf = Boolean(retryingPdfIds[item.run_job_id]);
                          const pdfRetryError = pdfRetryErrors[item.run_job_id] || null;
                          const pdfRetryErrorId = pdfRetryError
                            ? `cv-retry-pdf-error-${item.run_job_id}`
                            : undefined;
                          const cvDownloadError = cvDownloadErrors[item.run_job_id] || null;
                          const cvDownloadErrorId = cvDownloadError
                            ? `cv-download-error-${item.run_job_id}`
                            : undefined;
                          const unavailableNote = formatUnavailableCvFormatsNote(item, cvCaps);
                          const unavailableNoteId = unavailableNote
                            ? `cv-unavailable-${item.run_job_id}`
                            : undefined;
                          const pdfAvailabilityState = cvCaps.pdfAvailable
                            ? "available"
                            : cvOutcome.pdfOutcome === "pending"
                            ? "pending"
                            : "unavailable";
                          const mdAvailabilityState = cvCaps.mdAvailable ? "available" : "unavailable";
                          const zipAvailabilityState = cvCaps.zipAvailable ? "available" : "unavailable";
                          const hasDownloadableArtifact =
                            cvCaps.mdAvailable || cvCaps.pdfAvailable || cvCaps.zipAvailable;
                          const downloadQualityNote =
                            hasDownloadableArtifact && cvOutcome.downloadQualityTag
                              ? cvOutcome.downloadQualityTag === "review-required"
                                ? "Downloads labeled review-required (review before external use)."
                                : "Downloads labeled not-validated (validation did not complete)."
                              : null;
                          const downloadQualityNoteId = downloadQualityNote
                            ? `cv-quality-note-${item.run_job_id}`
                            : undefined;

                          return (
                            <tr key={item.run_job_id} className={isSelected ? "is-selected" : undefined}>
                              <td>
                                <div className="job-primary">
                                  <div className="job-title-row">
                                    <input
                                      type="checkbox"
                                      data-job-result-select={item.run_job_id}
                                      aria-label={"Select " + (item.title || "job")}
                                      checked={isSelected}
                                      onChange={() =>
                                        setSelectedJobIds((prev) =>
                                          prev.includes(item.run_job_id)
                                            ? prev.filter((x) => x !== item.run_job_id)
                                            : [...prev, item.run_job_id]
                                        )
                                      }
                                    />
                                    <a
                                      className="job-title-link"
                                      href={appUrl !== "#" ? appUrl : undefined}
                                      target={appUrl !== "#" ? "_blank" : undefined}
                                      rel={appUrl !== "#" ? "noopener noreferrer" : undefined}
                                      title={item.title || "Untitled Job"}
                                    >
                                      {item.title || "Untitled Job"}
                                    </a>
                                  </div>

                                  {/* Bookmark */}
                                  <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                                    <button
                                      type="button"
                                      className="small-action bookmark-btn"
                                      aria-label={isBookmarked ? `Bookmarked — remove ${jobTitle}` : `Bookmark ${jobTitle}`}
                                      aria-pressed={isBookmarked}
                                      onClick={() => handleToggleBookmark(item)}
                                    >
                                      <svg viewBox="0 0 24 24" aria-hidden="true">
                                        <path d="M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z" />
                                      </svg>
                                      <span>{isBookmarked ? "Bookmarked" : "Bookmark"}</span>
                                    </button>
                                  </div>

                                  {/* Manual CV Generation outside Top N (when CV action strip is hidden) */}
                                  {!showCvRowActions && cvCaps.generateAvailable && (
                                    <div className="job-action-row" role="group" aria-label={`Manual CV actions for ${jobTitle}`}>
                                      <button
                                        type="button"
                                        className="small-action small-action-secondary"
                                        onClick={() => handleOpenManualGenerate(item)}
                                        aria-label={`Generate CV for ${jobTitle}`}
                                      >
                                        Generate CV
                                      </button>
                                    </div>
                                  )}

                                  {/* CV Actions */}
                                  {showCvRowActions && (
                                    <>
                                      <div className="job-action-row" role="group" aria-label={`CV actions for ${jobTitle}`}>
                                        <button
                                          ref={(el) => {
                                            if (el) {
                                              pdfButtonRefs.current[item.run_job_id] = el;
                                            } else {
                                              delete pdfButtonRefs.current[item.run_job_id];
                                            }
                                          }}
                                          type="button"
                                          className="small-action"
                                          onClick={() => handleDownloadCvPdf(item)}
                                          disabled={!cvCaps.pdfAvailable || pdfBusy}
                                          aria-busy={pdfBusy || undefined}
                                          title={
                                            cvCaps.pdfAvailable
                                              ? cvOutcome.downloadQualityTag
                                                ? `Download PDF (${cvOutcome.downloadQualityTag})`
                                                : undefined
                                              : cvCaps.pdfUnavailableReason
                                          }
                                          aria-describedby={
                                            [
                                              cvDownloadErrorId,
                                              !cvCaps.pdfAvailable ? unavailableNoteId : downloadQualityNoteId,
                                            ]
                                              .filter(Boolean)
                                              .join(" ") || undefined
                                          }
                                          aria-label={
                                            cvCaps.pdfAvailable
                                              ? `PDF download for ${jobTitle}`
                                              : cvOutcome.pdfOutcome === "pending"
                                              ? `PDF pending for ${jobTitle}`
                                              : `PDF unavailable for ${jobTitle}`
                                          }
                                        >
                                          PDF
                                        </button>
                                        <button
                                          type="button"
                                          className="small-action"
                                          onClick={() => handleDownloadCv(item)}
                                          disabled={!cvCaps.mdAvailable || mdBusy}
                                          aria-busy={mdBusy || undefined}
                                          title={
                                            cvCaps.mdAvailable
                                              ? cvOutcome.downloadQualityTag
                                                ? `Download Markdown (${cvOutcome.downloadQualityTag})`
                                                : undefined
                                              : cvCaps.mdUnavailableReason
                                          }
                                          aria-describedby={
                                            [
                                              cvDownloadErrorId,
                                              !cvCaps.mdAvailable ? unavailableNoteId : downloadQualityNoteId,
                                            ]
                                              .filter(Boolean)
                                              .join(" ") || undefined
                                          }
                                          aria-label={
                                            cvCaps.mdAvailable
                                              ? `MD download for ${jobTitle}`
                                              : `MD unavailable for ${jobTitle}`
                                          }
                                        >
                                          MD
                                        </button>
                                        <button
                                          type="button"
                                          className="small-action"
                                          onClick={() => handleDownloadCvArchive(item)}
                                          disabled={!cvCaps.zipAvailable || zipBusy}
                                          aria-busy={zipBusy || undefined}
                                          title={
                                            cvCaps.zipAvailable
                                              ? cvOutcome.downloadQualityTag
                                                ? `Download ZIP archive (${cvOutcome.downloadQualityTag})`
                                                : undefined
                                              : cvCaps.zipUnavailableReason
                                          }
                                          aria-describedby={
                                            [
                                              cvDownloadErrorId,
                                              !cvCaps.zipAvailable ? unavailableNoteId : downloadQualityNoteId,
                                            ]
                                              .filter(Boolean)
                                              .join(" ") || undefined
                                          }
                                          aria-label={
                                            cvCaps.zipAvailable
                                              ? `ZIP archive for ${jobTitle}`
                                              : `ZIP unavailable for ${jobTitle}`
                                          }
                                        >
                                          ZIP
                                        </button>
                                        {cvCaps.retryPdfAvailable && (
                                          <button
                                            type="button"
                                            className="small-action small-action-secondary"
                                            data-retry-pdf-job={item.run_job_id}
                                            onClick={() => handleRetryPdf(item)}
                                            disabled={retryingPdf}
                                            aria-busy={retryingPdf || undefined}
                                            title="Retry PDF rendering from stored Markdown without regenerating CV content"
                                            aria-describedby={pdfRetryErrorId ?? unavailableNoteId}
                                            aria-label={
                                              retryingPdf
                                                ? `Retrying PDF for ${jobTitle}`
                                                : `Retry PDF for ${jobTitle}`
                                            }
                                          >
                                            {retryingPdf ? "Retrying PDF..." : "Retry PDF"}
                                          </button>
                                        )}
                                        {cvCaps.regenerateAvailable && (
                                          <button
                                            type="button"
                                            className="small-action small-action-secondary"
                                            onClick={() => handleOpenRegenerate(item)}
                                            aria-label={`Regenerate CV for ${jobTitle}`}
                                          >
                                            Regenerate CV
                                          </button>
                                        )}
                                        {cvCaps.generateAvailable && (
                                          <button
                                            type="button"
                                            className="small-action small-action-secondary"
                                            onClick={() => handleOpenManualGenerate(item)}
                                            aria-label={`Generate CV for ${jobTitle}`}
                                          >
                                            Generate CV
                                          </button>
                                        )}
                                      </div>
                                      <div
                                        className="job-action-availability"
                                        data-cv-artifacts={`md:${mdAvailabilityState},pdf:${pdfAvailabilityState},zip:${zipAvailabilityState}`}
                                      >
                                        API artifacts: MD {mdAvailabilityState} · PDF {pdfAvailabilityState} · ZIP {zipAvailabilityState}
                                      </div>
                                      {cvDownloadError && (
                                        <div id={cvDownloadErrorId} className="job-action-retry-error" role="alert">
                                          {cvDownloadError}
                                        </div>
                                      )}
                                      {pdfRetryError && (
                                        <div id={pdfRetryErrorId} className="job-action-retry-error" role="alert">
                                          {pdfRetryError}
                                        </div>
                                      )}
                                      {downloadQualityNote && (
                                        <div id={downloadQualityNoteId} className="job-action-quality-note">
                                          {downloadQualityNote}
                                        </div>
                                      )}
                                      {unavailableNote && (
                                        <div id={unavailableNoteId} className="job-action-unavailable-note">
                                          {unavailableNote}
                                        </div>
                                      )}
                                    </>
                                  )}
                                </div>
                              </td>

                              <td>{renderJobAttributes(item)}</td>
                              <td>{renderSkillChips(item)}</td>
                              <td>
                                <PipelineOutcome
                                  item={item}
                                  showReviewTag
                                  mode={stageFilter === "cv-generation" ? "cv-generation" : "default"}
                                />
                              </td>
                            </tr>
                          );
                        })
                      )}
                    </tbody>
                  </table>
                </div>

                {/* Table Pagination per Prototype */}
                <div className="run-pagination">
                  <span>
                    Showing <strong>{pageStart}</strong> to <strong>{pageEnd}</strong> of <strong>{safeJobsTotal}</strong> results
                  </span>
                  <div className="run-pagination-controls">
                    <label className="run-page-size" htmlFor="jobResultsPageSize">
                      Rows:
                      <select
                        id="jobResultsPageSize"
                        className="field"
                        value={jobsPageSize}
                        onChange={(e) => {
                          const newSize = Number(e.target.value);
                          setJobsPageSize(newSize);
                          setJobsPage(1);
                        }}
                      >
                        {PAGE_SIZE_OPTIONS.map((size) => (
                          <option key={size} value={size}>
                            {size}
                          </option>
                        ))}
                      </select>
                    </label>

                    <div className="run-page-numbers" aria-label="Job results pagination">
                      <Button
                        size="compact"
                        variant="secondary"
                        disabled={jobsPage <= 1}
                        onClick={() => {
                          const p = jobsPage - 1;
                          setJobsPage(p);
                        }}
                        aria-label="Previous page"
                      >
                        ‹
                      </Button>
                      {Array.from({ length: totalPages }, (_, idx) => idx + 1)
                        .filter((p) => p === 1 || p === totalPages || Math.abs(p - jobsPage) <= 2)
                        .map((p, idx, arr) => {
                          const prev = arr[idx - 1];
                          const showGap = prev && p - prev > 1;
                          return (
                            <React.Fragment key={p}>
                              {showGap && <span className="run-page-gap" aria-hidden="true">…</span>}
                              <Button
                                size="compact"
                                variant={p === jobsPage ? "primary" : "secondary"}
                                onClick={() => {
                                  setJobsPage(p);
                                }}
                                aria-label={"Page " + p}
                                aria-current={p === jobsPage ? "page" : undefined}
                              >
                                {p}
                              </Button>
                            </React.Fragment>
                          );
                        })}
                      <Button
                        size="compact"
                        variant="secondary"
                        disabled={jobsPage >= totalPages}
                        onClick={() => {
                          const p = jobsPage + 1;
                          setJobsPage(p);
                        }}
                        aria-label="Next page"
                      >
                        ›
                      </Button>
                    </div>
                  </div>
                </div>
              </div>
            )}
          </div>
        </div>
      </details>

      {/* Section 4: Console Log */}
      <details className="section-card collapsible-section drawer-section">
        <summary>
          <span className="section-heading">
            <strong>Console Log</strong>
            <span>
              Canonical run events for troubleshooting. Clear View hides loaded events locally without deleting backend evidence.
            </span>
          </span>
        </summary>
        <div className="section-content drawer-section-content">
          <EventConsole
            key={activeRun.run_id}
            events={events}
            isLive={isPollingActive}
            onRefresh={() => {
              void pollEvents(undefined, eventsSessionRef.current);
            }}
            runId={run.run_id}
            onDownloadDebugBundle={run.debug_bundle?.status === "available" ? handleDownloadDebugBundle : undefined}
            loading={eventsLoading}
            hasLoaded={eventsHasLoaded}
            error={eventsError}
            refreshing={eventsRefreshing}
            onRetry={() => {
              if (eventsHasLoadedRef.current) {
                void pollEvents(undefined, eventsSessionRef.current);
              } else {
                void loadRecentEvents({ isInitial: true, session: eventsSessionRef.current });
              }
            }}
            hasMoreBefore={hasMoreBefore}
            loadingOlder={loadingOlderEvents}
            olderError={olderEventsError}
            onLoadOlder={() => {
              void loadOlderEvents();
            }}
            totalCount={eventsTotalCount}
            pendingRecoveryCount={pendingRecoveryCount}
            integrityConflicts={integrityConflictsCount}
            recoveringEvents={recoveringEvents}
            onRecoverEvents={() => {
              void recoverPendingEvents(eventsSessionRef.current, { force: true });
            }}
          />
        </div>
      </details>

      {/* CV Regenerate Prompt Dialog */}
      <Dialog
        open={regenerateJob !== null}
        onClose={() => setRegenerateJob(null)}
        title={regenerateJob ? "Regenerate CV for " + regenerateJob.title : "Regenerate CV"}
        description="This creates a new CV artifact for this job using verified Candidate Profile evidence."
        footer={
          <div style={{ display: "flex", gap: 10, justifyContent: "flex-end", width: "100%" }}>
            <Button variant="secondary" onClick={() => setRegenerateJob(null)} disabled={regenerating}>
              Cancel
            </Button>
            <Button variant="primary" onClick={handleConfirmRegenerate} loading={regenerating}>
              Regenerate CV
            </Button>
          </div>
        }
      >
        <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
          <Field
            label="Regeneration Guidance (Optional)"
            placeholder="Focus on data engineering and Python architecture experience..."
            value={regeneratePrompt}
            onChange={(e) => setRegeneratePrompt(e.target.value)}
          />
        </div>
      </Dialog>

      {/* Manual Stage 7 CV Generation Dialog (outside final Top N) */}
      <Dialog
        open={manualGenerateJob !== null}
        onClose={() => setManualGenerateJob(null)}
        title={manualGenerateJob ? "Generate CV for " + manualGenerateJob.title : "Generate CV"}
        description={
          manualGenerateJob
            ? `Runs Stage 7 CV generation directly for rank #${
                manualGenerateJob.final_rank ?? manualGenerateJob.baseline_rank ?? "?"
              }${
                manualGenerateJob.final_top_n ? ` (outside Top ${manualGenerateJob.final_top_n})` : ""
              }. Authoritative AI score and ranking order stay unchanged.`
            : undefined
        }
        footer={
          <div style={{ display: "flex", gap: 10, justifyContent: "flex-end", width: "100%" }}>
            <Button variant="secondary" onClick={() => setManualGenerateJob(null)} disabled={manualGenerating}>
              Cancel
            </Button>
            <Button
              variant="primary"
              onClick={handleConfirmManualGenerate}
              disabled={!manualGenerateReason.trim() || manualGenerating}
              loading={manualGenerating}
            >
              Generate CV
            </Button>
          </div>
        }
      >
        <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
          <label htmlFor="manualCvReasonInput" style={{ fontWeight: 600, fontSize: 13 }}>
            Reason for manual selection (required)
          </label>
          <textarea
            id="manualCvReasonInput"
            rows={3}
            placeholder="Explain why you want a tailored CV for this job outside Top N..."
            value={manualGenerateReason}
            onChange={(e) => setManualGenerateReason(e.target.value)}
            style={{ width: "100%", padding: 8, borderRadius: 6, border: "1px solid var(--border)" }}
          />
        </div>
      </Dialog>

      {/* Confirmation Dialog */}
      <Dialog
        open={confirmAction !== null}
        onClose={() => setConfirmAction(null)}
        title={
          confirmAction === "cancel"
            ? "Cancel Run?"
            : confirmAction === "archive"
            ? "Archive Run?"
            : "Restore Run?"
        }
        description={
          confirmAction === "cancel"
            ? "Are you sure you want to cancel run " + run.run_id + "? Current stage processing will be interrupted."
            : confirmAction === "archive"
            ? "Archiving run " + run.run_id + " will move it to historical archives."
            : "Restore run " + run.run_id + " to active workspace."
        }
        footer={
          <div style={{ display: "flex", justifyContent: "flex-end", gap: 8, width: "100%" }}>
            <Button
              variant="secondary"
              onClick={() => setConfirmAction(null)}
              disabled={actionInProgress}
            >
              Cancel
            </Button>
            <Button
              variant={confirmAction === "cancel" ? "danger" : "primary"}
              onClick={
                confirmAction === "cancel"
                  ? handleCancel
                  : confirmAction === "archive"
                  ? handleArchive
                  : handleUnarchive
              }
              disabled={actionInProgress}
            >
              {actionInProgress ? "Processing..." : "Confirm"}
            </Button>
          </div>
        }
      >
        <div style={{ fontSize: 14, overflowWrap: "anywhere", wordBreak: "break-word" }}>
          <span style={{ fontWeight: 600 }}>Run ID:</span> <span title={run.run_id}>{formatIdentifier(run.run_id)}</span>
          <br />
          <span style={{ fontWeight: 600 }}>Run Name:</span> <span>{run.run_name || "N/A"}</span>
        </div>
      </Dialog>

    </div>
  );
};
