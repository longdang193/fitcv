import { DateRange, DateRangeFilter, parseDateRange, getClientTimezone } from "../../components/DateRangeFilter";
import React, { useState, useEffect, useCallback, useRef } from "react";
import { BookmarksTable } from "./components/BookmarksTable";
import { FitEvidenceDrawer } from "../job-evaluation/components/FitEvidenceDrawer";
import {
  fetchBookmarks,
  removeBookmarkSelection,
  previewBookmarkExport,
  exportBookmarkSelection,
  exportBookmarkFullSelection,
  updateBookmarkInterest,
} from "./api";
import { BookmarkItem, BookmarksPaginationEnvelope } from "./types";
import { RunJobItem } from "../runs/types";
import { Button, Dialog, ErrorState } from "../../components";
import { getApiErrorMessage } from "../../lib/api-client";
import { notificationStore } from "../../lib/notifications";
import { FilterTabs } from "../run-detail/components/FilterTabs";
import {
  DEFAULT_PAGINATION_CONCURRENCY,
  VISIBLE_PIPELINE_STAGES,
  fetchAllPaginatedItems,
} from "../run-detail/cv-stage-projection";

export const SEARCH_DEBOUNCE_MS = 250;
const CV_BOOKMARK_POPULATION_PAGE_SIZE = 50;

export interface BookmarksRouteState {
  dateRange: DateRange;
  page: number;
  stage: string;
  search: string;
}

export function normalizeBookmarkStageFilter(stage?: string | null): string {
  const trimmed = String(stage || "").trim();
  if (!trimmed || trimmed.toLowerCase() === "all") {
    return "all";
  }
  const lower = trimmed.toLowerCase();
  if (lower === "cv-analysis" || lower === "cv-generation") {
    return "cv-generation";
  }
  return trimmed;
}

export function parseBookmarksRoute(hash: string): BookmarksRouteState {
  const queryIndex = hash.indexOf("?");
  const params = queryIndex >= 0 ? new URLSearchParams(hash.slice(queryIndex + 1)) : new URLSearchParams();
  const dateRange = parseDateRange(params.get("date_range"));
  const p = Number(params.get("page"));
  const page = Number.isInteger(p) && p > 0 ? p : 1;
  const stage = normalizeBookmarkStageFilter(params.get("stage"));
  const search = params.get("search") || "";
  return { dateRange, page, stage, search };
}

export function buildBookmarksQueryKey(
  stage: string = "all",
  search: string = "",
  page: number = 1,
  pageSize: number = 20,
  dateRange: DateRange = "today"
): string {
  return `${stage}::${search.trim()}::${page}::${pageSize}::${dateRange}`;
}

const PIPELINE_STAGES: { id: string; label: string }[] = [
  { id: "all", label: "All Jobs" },
  ...VISIBLE_PIPELINE_STAGES.map(({ stage_id, label }) => ({ id: stage_id, label })),
];

function normalizeBookmarkStatus(value: unknown): string {
  return String(value || "").trim().toLowerCase();
}

function isAnalysisBookmarkFailure(item: BookmarkItem): boolean {
  const status = normalizeBookmarkStatus(item.status);
  return status === "failed" || status === "rejected" || status === "blocked";
}

function isNonTerminalGenerationBookmark(item: BookmarkItem): boolean {
  const status = normalizeBookmarkStatus(item.status);
  return status === "pending" || status === "skipped";
}

function compareBookmarkedDesc(a: BookmarkItem, b: BookmarkItem): number {
  const timeA = Date.parse(a.bookmarked_at || "");
  const timeB = Date.parse(b.bookmarked_at || "");
  if (Number.isFinite(timeA) && Number.isFinite(timeB) && timeA !== timeB) {
    return timeB - timeA;
  }
  const rawA = String(a.bookmarked_at || "");
  const rawB = String(b.bookmarked_at || "");
  if (rawA !== rawB) {
    return rawB.localeCompare(rawA);
  }
  const bmCmp = String(a.bookmark_id || "").localeCompare(String(b.bookmark_id || ""));
  if (bmCmp !== 0) return bmCmp;
  return String(a.run_job_id || "").localeCompare(String(b.run_job_id || ""));
}

/**
 * Merge cv-analysis and cv-generation bookmarks by run_job_id so historical
 * analysis-only and generation records appear once under CV Generation.
 */
export function mergeCvStageBookmarks(
  analysisItems: BookmarkItem[] = [],
  generationItems: BookmarkItem[] = []
): BookmarkItem[] {
  const analysisById = new Map<string, BookmarkItem>();
  for (const item of analysisItems) {
    const key = item?.run_job_id || item?.bookmark_id;
    if (key && !analysisById.has(key)) {
      analysisById.set(key, item);
    }
  }

  const generationById = new Map<string, BookmarkItem>();
  for (const item of generationItems) {
    const key = item?.run_job_id || item?.bookmark_id;
    if (key && !generationById.has(key)) {
      generationById.set(key, item);
    }
  }

  const keys = new Set<string>([...generationById.keys(), ...analysisById.keys()]);
  const merged: BookmarkItem[] = [];
  for (const key of keys) {
    const genItem = generationById.get(key);
    const analysisItem = analysisById.get(key);
    if (genItem && analysisItem) {
      const preferAnalysisOutcome =
        isAnalysisBookmarkFailure(analysisItem) && isNonTerminalGenerationBookmark(genItem);
      const primary = preferAnalysisOutcome ? analysisItem : genItem;
      const secondary = preferAnalysisOutcome ? genItem : analysisItem;
      merged.push({
        ...secondary,
        ...primary,
        stage_id: primary.stage_id ?? (preferAnalysisOutcome ? "cv-analysis" : "cv-generation"),
        evidence:
          primary.evidence && Object.keys(primary.evidence).length > 0
            ? primary.evidence
            : analysisItem.evidence,
        skills:
          Array.isArray(primary.skills) && primary.skills.length > 0
            ? primary.skills
            : analysisItem.skills,
        backend_stage_ids: ["cv-analysis", "cv-generation"],
      });
    } else if (genItem) {
      merged.push({
        ...genItem,
        stage_id: genItem.stage_id ?? "cv-generation",
        backend_stage_ids:
          Array.isArray(genItem.backend_stage_ids) && genItem.backend_stage_ids.length > 0
            ? genItem.backend_stage_ids
            : ["cv-generation"],
      });
    } else if (analysisItem) {
      merged.push({
        ...analysisItem,
        stage_id: analysisItem.stage_id ?? "cv-analysis",
        backend_stage_ids:
          Array.isArray(analysisItem.backend_stage_ids) && analysisItem.backend_stage_ids.length > 0
            ? analysisItem.backend_stage_ids
            : ["cv-analysis"],
      });
    }
  }

  return merged.sort(compareBookmarkedDesc);
}

async function fetchAllStageBookmarks(
  stage: "cv-generation" | "cv-analysis",
  options: {
    search: string;
    date_range: DateRange;
    timezone?: string;
    signal?: AbortSignal;
  }
): Promise<BookmarkItem[]> {
  return fetchAllPaginatedItems(
    (page) =>
      fetchBookmarks({
        page,
        page_size: CV_BOOKMARK_POPULATION_PAGE_SIZE,
        stage,
        search: options.search,
        date_range: options.date_range,
        timezone: options.timezone,
        signal: options.signal,
      }),
    {
      pageSize: CV_BOOKMARK_POPULATION_PAGE_SIZE,
      concurrency: DEFAULT_PAGINATION_CONCURRENCY,
      signal: options.signal,
    }
  );
}

function formatStageFetchError(stageLabel: string, reason: unknown): Error {
  const detail = getApiErrorMessage(reason, "Request failed");
  return new Error(`Incomplete CV bookmarks: failed to load ${stageLabel} (${detail}).`);
}

export async function loadMergedCvBookmarks(options: {
  page: number;
  pageSize: number;
  search: string;
  date_range: DateRange;
  timezone?: string;
  signal?: AbortSignal;
}): Promise<BookmarksPaginationEnvelope & { population: BookmarkItem[] }> {
  const [genSettled, analysisSettled] = await Promise.allSettled([
    fetchAllStageBookmarks("cv-generation", options),
    fetchAllStageBookmarks("cv-analysis", options),
  ]);
  if (
    options.signal?.aborted ||
    (genSettled.status === "rejected" && genSettled.reason?.name === "AbortError") ||
    (analysisSettled.status === "rejected" && analysisSettled.reason?.name === "AbortError")
  ) {
    const err = new Error("Aborted");
    err.name = "AbortError";
    throw err;
  }
  if (genSettled.status === "rejected" && analysisSettled.status === "rejected") {
    throw genSettled.reason;
  }
  if (genSettled.status === "rejected") {
    throw formatStageFetchError("CV Generation", genSettled.reason);
  }
  if (analysisSettled.status === "rejected") {
    throw formatStageFetchError("CV Analysis", analysisSettled.reason);
  }
  const generationItems = genSettled.value;
  const analysisItems = analysisSettled.value;
  const population = mergeCvStageBookmarks(analysisItems, generationItems);
  const pageSize = Math.max(1, Number(options.pageSize || 20));
  const page = Math.max(1, Number(options.page || 1));
  const totalItems = population.length;
  const totalPages = Math.max(1, Math.ceil(totalItems / pageSize));
  const offset = (page - 1) * pageSize;
  return {
    data: population.slice(offset, offset + pageSize),
    page,
    page_size: pageSize,
    total_items: totalItems,
    total_pages: totalPages,
    population,
  };
}

export function resolveBookmarkActionStage(
  stageFilter: string,
  targetIds: string[],
  items: BookmarkItem[],
  stageByJobId?: ReadonlyMap<string, string[]>
): string | undefined {
  if (!stageFilter || stageFilter === "all") {
    return undefined;
  }
  if (stageFilter !== "cv-generation") {
    return stageFilter;
  }
  const itemById = new Map(items.map((item) => [item.run_job_id, item]));
  const stageLists = targetIds
    .map((id) => {
      const fromMap = stageByJobId?.get(id);
      if (fromMap && fromMap.length > 0) return fromMap;
      const item = itemById.get(id);
      if (Array.isArray(item?.backend_stage_ids) && item.backend_stage_ids.length > 0) {
        return item.backend_stage_ids;
      }
      return item?.stage_id ? [item.stage_id] : null;
    })
    .filter((list): list is string[] => Array.isArray(list) && list.length > 0);
  if (stageLists.length === 0 || stageLists.length !== targetIds.length) {
    return undefined;
  }
  if (stageLists.every((list) => list.includes("cv-generation"))) {
    return "cv-generation";
  }
  if (stageLists.every((list) => list.includes("cv-analysis"))) {
    return "cv-analysis";
  }
  return undefined;
}

export const BookmarksPage: React.FC = () => {
  const [bookmarks, setBookmarks] = useState<BookmarkItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [page, setPage] = useState(1);
  const [pageSize] = useState(20);
  const [total, setTotal] = useState(0);

  const [dateRange, setDateRange] = useState<DateRange>("today");
  const [stageFilter, setStageFilter] = useState("all");
  const [search, setSearch] = useState("");
  const [activeSearch, setActiveSearch] = useState("");

  const [selectedJobIds, setSelectedJobIds] = useState<string[]>([]);
  const [inspectingJob, setInspectingJob] = useState<RunJobItem | null>(null);

  const [confirmRemove, setConfirmRemove] = useState<{
    singleJobId?: string;
    singleTitle?: string;
    isBatch?: boolean;
  } | null>(null);
  const [actionInProgress, setActionInProgress] = useState(false);

  const searchDebounceRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const requestIdRef = useRef<number>(0);
  const isMountedRef = useRef<boolean>(true);
  const abortControllerRef = useRef<AbortController | null>(null);
  const cvStageMapRef = useRef<Map<string, string[]>>(new Map());

  useEffect(() => {
    isMountedRef.current = true;
    return () => {
      isMountedRef.current = false;
      if (searchDebounceRef.current) {
        clearTimeout(searchDebounceRef.current);
      }
      if (abortControllerRef.current) {
        abortControllerRef.current.abort();
      }
    };
  }, []);

  const updateUrl = useCallback((
    newDateRange: DateRange,
    newPage: number,
    newStage: string,
    newSearch: string
  ) => {
    const params = new URLSearchParams();
    if (newDateRange !== "today") params.set("date_range", newDateRange);
    if (newPage > 1) params.set("page", String(newPage));
    if (newStage && newStage !== "all") params.set("stage", newStage);
    if (newSearch) params.set("search", newSearch);

    const qs = params.toString();
    const newHash = qs ? `#/bookmarks?${qs}` : `#/bookmarks`;
    if (window.location.hash !== newHash) {
      window.location.hash = newHash;
    }
  }, []);

  useEffect(() => {
    const readHash = () => {
      const state = parseBookmarksRoute(window.location.hash || "#/bookmarks");
      setDateRange(state.dateRange);
      setPage(state.page);
      setStageFilter(state.stage);
      setSearch(state.search);
      setActiveSearch(state.search);
    };

    readHash();
    window.addEventListener("hashchange", readHash);
    return () => window.removeEventListener("hashchange", readHash);
  }, []);

  const handleDateRangeChange = (newRange: DateRange) => {
    setDateRange(newRange);
    setPage(1);
    setSelectedJobIds([]);
    updateUrl(newRange, 1, stageFilter, activeSearch);
  };

  const handleStageChange = (stageId: string) => {
    const normalizedStage = normalizeBookmarkStageFilter(stageId);
    setStageFilter(normalizedStage);
    setPage(1);
    setSelectedJobIds([]);
    updateUrl(dateRange, 1, normalizedStage, activeSearch);
  };

  const handlePageChange = (newPage: number) => {
    setPage(newPage);
    updateUrl(dateRange, newPage, stageFilter, activeSearch);
  };

  // Debounce search input and reset page to 1
  useEffect(() => {
    if (searchDebounceRef.current) {
      clearTimeout(searchDebounceRef.current);
    }
    searchDebounceRef.current = setTimeout(() => {
      const trimmed = search.trim();
      setActiveSearch(trimmed);
      setPage(1);
      updateUrl(dateRange, 1, stageFilter, trimmed);
    }, SEARCH_DEBOUNCE_MS);
    return () => {
      if (searchDebounceRef.current) {
        clearTimeout(searchDebounceRef.current);
      }
    };
  }, [search, dateRange, stageFilter, updateUrl]);

  // ponytail: guarded bookmark list loader rejecting stale responses by request identity; add LRU cache if stage hopping is frequent.
  const loadBookmarkList = useCallback(
    async (targetPage = 1) => {
      if (abortControllerRef.current) {
        abortControllerRef.current.abort();
      }
      const controller = typeof AbortController !== "undefined" ? new AbortController() : null;
      abortControllerRef.current = controller;

      const requestId = ++requestIdRef.current;
      const queryKey = buildBookmarksQueryKey(stageFilter, activeSearch, targetPage, pageSize, dateRange);
      const ownsRequest = () => (
        isMountedRef.current &&
        requestId === requestIdRef.current &&
        queryKey === buildBookmarksQueryKey(stageFilter, activeSearch, targetPage, pageSize, dateRange)
      );
      if (ownsRequest()) {
        setLoading(true);
        setLoadError(null);
      }
      try {
        let res: BookmarksPaginationEnvelope;
        if (stageFilter === "cv-generation") {
          const merged = await loadMergedCvBookmarks({
            page: targetPage,
            pageSize,
            search: activeSearch,
            date_range: dateRange,
            timezone: getClientTimezone(),
            signal: controller?.signal,
          });
          if (!ownsRequest()) {
            return false;
          }
          cvStageMapRef.current = new Map(
            merged.population.map((item) => [
              item.run_job_id,
              item.backend_stage_ids || (item.stage_id ? [item.stage_id] : []),
            ])
          );
          res = merged;
        } else {
          res = await fetchBookmarks({
            page: targetPage,
            page_size: pageSize,
            stage: stageFilter !== "all" ? stageFilter : undefined,
            search: activeSearch,
            date_range: dateRange,
            timezone: getClientTimezone(),
            signal: controller?.signal,
          });
          if (!ownsRequest()) {
            return false;
          }
          cvStageMapRef.current.clear();
        }
        setBookmarks(res.data || []);
        setPage(res.page || targetPage);
        setTotal(res.total_items || 0);
        return true;
      } catch (err: any) {
        if (!ownsRequest() || err?.name === "AbortError") {
          return false;
        }
        const message = getApiErrorMessage(err, "Failed to load bookmarks.");
        cvStageMapRef.current.clear();
        setBookmarks([]);
        setTotal(0);
        setLoadError(message);
        notificationStore.notify({
          dedupe: "req:load_bookmarks",
          type: "error",
          title: "Failed to load bookmarks",
          message,
        });
        return false;
      } finally {
        if (ownsRequest()) {
          setLoading(false);
        }
      }
    },
    [pageSize, stageFilter, activeSearch, dateRange]
  );

  useEffect(() => {
    loadBookmarkList(1);
  }, [loadBookmarkList]);

  const handleToggleSelectJob = (runJobId: string) => {
    setSelectedJobIds((prev) =>
      prev.includes(runJobId) ? prev.filter((id) => id !== runJobId) : [...prev, runJobId]
    );
  };

  const handleToggleSelectAll = () => {
    if (bookmarks.every((b) => selectedJobIds.includes(b.run_job_id))) {
      const visibleIds = new Set(bookmarks.map((b) => b.run_job_id));
      setSelectedJobIds((prev) => prev.filter((id) => !visibleIds.has(id)));
    } else {
      const combined = new Set([...selectedJobIds, ...bookmarks.map((b) => b.run_job_id)]);
      setSelectedJobIds(Array.from(combined));
    }
  };

  const handleInspect = (bm: BookmarkItem) => {
    const projectedJob: RunJobItem = {
      run_job_id: bm.run_job_id,
      job_id: bm.run_job_id,
      title: bm.title,
      company: bm.company,
      location: bm.location,
      current_stage_id: bm.stage_id || "screening",
      status: bm.status as any || "passed",
      result_bucket: (bm.result_bucket as any) || null,
      bookmarked: true,
      interest_rating: bm.rating,
      attributes: {
        reasons: bm.reason_code ? [bm.reason_code] : [],
        fit_factor_results: bm.evidence || {},
      },
    };
    setInspectingJob(projectedJob);
  };

  const handleChangeInterest = async (bookmark: BookmarkItem, newRating: number | null) => {
    const oldRating = bookmark.rating;
    setBookmarks((prev) =>
      prev.map((b) =>
        b.run_job_id === bookmark.run_job_id ? { ...b, rating: newRating } : b
      )
    );

    try {
      await updateBookmarkInterest(bookmark.run_id, bookmark.run_job_id, newRating);
    } catch (err: any) {
      setBookmarks((prev) =>
        prev.map((b) =>
          b.run_job_id === bookmark.run_job_id ? { ...b, rating: oldRating } : b
        )
      );
      notificationStore.notify({
        dedupe: `interest:err:${bookmark.run_job_id}`,
        type: "error",
        title: "Interest update failed",
        message: getApiErrorMessage(err, "Could not update interest rating."),
      });
    }
  };

  const handleConfirmRemove = async () => {
    if (!confirmRemove) return;
    setActionInProgress(true);
    const idsToRemove = confirmRemove.singleJobId
      ? [confirmRemove.singleJobId]
      : selectedJobIds;

    try {
      const actionStage = resolveBookmarkActionStage(
        stageFilter,
        idsToRemove,
        bookmarks,
        cvStageMapRef.current
      );
      const res = await removeBookmarkSelection({
        selected_run_job_ids: idsToRemove,
        stage: actionStage,
        search: activeSearch || undefined,
      });

      notificationStore.notify({
        dedupe: `action:remove_bookmarks:${Date.now()}`,
        type: "info",
        title: "Bookmarks removed",
        message: `Removed ${res.removed_count} bookmark(s).`,
      });

      setSelectedJobIds((prev) => prev.filter((id) => !idsToRemove.includes(id)));
      setConfirmRemove(null);
      await loadBookmarkList(page);
    } catch (err: any) {
      notificationStore.notify({
        dedupe: `error:remove_bookmarks:${Date.now()}`,
        type: "error",
        title: "Removal failed",
        message: getApiErrorMessage(err, "Failed to remove bookmark selection."),
      });
    } finally {
      setActionInProgress(false);
    }
  };

  const handleExport = async (full = false) => {
    setActionInProgress(true);
    try {
      const actionStage = resolveBookmarkActionStage(
        stageFilter,
        selectedJobIds,
        bookmarks,
        cvStageMapRef.current
      );
      const preview = await previewBookmarkExport({
        selected_run_job_ids: selectedJobIds,
        stage: actionStage,
        search: activeSearch || undefined,
      });

      const exportPayload = {
        selected_run_job_ids: selectedJobIds,
        stage: actionStage,
        search: activeSearch || undefined,
        preview_revision: preview.preview_revision,
      };
      if (full) {
        await exportBookmarkFullSelection(exportPayload);
      } else {
        await exportBookmarkSelection(exportPayload);
      }

      notificationStore.notify({
        dedupe: `action:export_bookmarks:${Date.now()}`,
        type: "info",
        title: "Bookmark export started",
        message: `Exporting ${preview.matched_count} bookmarks to ${full ? "full data ZIP" : "CSV"}.`,
      });
    } catch (err: any) {
      notificationStore.notify({
        dedupe: `error:export_bookmarks:${Date.now()}`,
        type: "error",
        title: "Export failed",
        message: getApiErrorMessage(err, "Failed to export bookmarks."),
      });
    } finally {
      setActionInProgress(false);
    }
  };

  const handleSelectRun = (runId: string) => {
    window.location.hash = `#/runs?run_id=${encodeURIComponent(runId)}`;
  };

  return (
    <div className="content-container">
      {/* Page Head */}
      <div className="page-head" style={{ marginBottom: 20 }}>
        <div>
          <p className="eyebrow">Workspace</p>
          <h2>Bookmarks</h2>
          <p>Review bookmarked jobs across runs using the same pipeline evidence as Run Details.</p>
        </div>
      </div>

      <div className="run-panel">
        {/* Pipeline Stage Tabs */}
        <FilterTabs
          className="pipeline-stage-tabs"
          items={PIPELINE_STAGES.map((stage) => ({ ...stage, dataAttribute: "data-bookmark-stage" }))}
          activeId={stageFilter}
          ariaLabel="Bookmark pipeline stages"
          panelId="bookmarkTablePanel"
          onChange={handleStageChange}
        />

        {/* Results Toolbar */}
        <div className="results-toolbar">
          <DateRangeFilter
            value={dateRange}
            onChange={handleDateRangeChange}
          />
          <input
            className="field page-search-input results-search"
            id="bookmarkSearch"
            type="search"
            value={search}
            onChange={(e) => {
              setSearch(e.target.value);
            }}
            placeholder="Search bookmarked jobs, runs, attributes, skills, or outcomes"
            aria-label="Search bookmarked jobs"
          />
          <div className="results-toolbar-actions">
            <Button
              id="exportBookmarks"
              type="button"
              variant="secondary"
              disabled={selectedJobIds.length === 0 || actionInProgress}
              onClick={() => handleExport(false)}
            >
              Export CSV
            </Button>
            <Button
              id="exportBookmarksFull"
              type="button"
              variant="secondary"
              disabled={selectedJobIds.length === 0 || actionInProgress}
              onClick={() => handleExport(true)}
            >
              Export full data
            </Button>
          </div>
        </div>

        {/* Run Selection Bar */}
        {selectedJobIds.length > 0 && (
          <div className="run-selection">
            <div className="run-selection-copy">
              <strong>
                {selectedJobIds.length} bookmarked job{selectedJobIds.length === 1 ? "" : "s"} selected
              </strong>
              <span>Export and Remove Bookmarks apply only to selected jobs in the current stage and search.</span>
            </div>
            <div className="run-selection-actions">
              <Button
                id="removeSelectedBookmarks"
                type="button"
                variant="danger"
                size="compact"
                disabled={actionInProgress}
                onClick={() => setConfirmRemove({ isBatch: true })}
              >
                Remove Bookmarks
              </Button>
            </div>
          </div>
        )}

        {/* Bookmarks Table Panel */}
        <div id="bookmarkTablePanel" role="tabpanel" aria-label="Bookmarked jobs">
          {loadError && !loading && bookmarks.length === 0 ? (
            <ErrorState
              title="Failed to load bookmarks"
              message={loadError}
              actionLabel="Retry"
              onRetry={() => void loadBookmarkList(page)}
              retrying={loading}
            />
          ) : (
            <>
              {loadError && (
                <div
                  className="notice error"
                  role="alert"
                  style={{
                    marginBottom: 16,
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    gap: 12,
                    flexWrap: "wrap",
                  }}
                >
                  <span>Failed to load bookmarks: {loadError}</span>
                  <Button variant="secondary" size="compact" onClick={() => void loadBookmarkList(page)} disabled={loading}>
                    Retry
                  </Button>
                </div>
              )}
              <BookmarksTable
                bookmarks={bookmarks}
                loading={loading}
                page={page}
                pageSize={pageSize}
                total={total}
                onPageChange={(p) => {
                  handlePageChange(p);
                  loadBookmarkList(p);
                }}
                selectedJobIds={selectedJobIds}
                onToggleSelectJob={handleToggleSelectJob}
                onToggleSelectAll={handleToggleSelectAll}
                onRemoveSingle={(bm) =>
                  setConfirmRemove({
                    singleJobId: bm.run_job_id,
                    singleTitle: bm.title,
                  })
                }
                onInspectEvidence={handleInspect}
                onChangeInterest={handleChangeInterest}
                onSelectRun={handleSelectRun}
                hasFilters={stageFilter !== "all" || Boolean(activeSearch) || dateRange !== "all"}
                dateRange={dateRange}
                onDateRangeChange={handleDateRangeChange}
              />
            </>
          )}
        </div>
      </div>

      {/* Removal Confirmation Dialog */}
      <Dialog
        open={confirmRemove !== null}
        onClose={() => setConfirmRemove(null)}
        title="Remove Bookmark?"
        description={
          confirmRemove?.singleTitle
            ? `Are you sure you want to remove "${confirmRemove.singleTitle}" from your bookmarks?`
            : `Are you sure you want to remove ${selectedJobIds.length} selected bookmarks?`
        }
        footer={
          <div style={{ display: "flex", justifyContent: "flex-end", gap: 8 }}>
            <Button
              variant="secondary"
              onClick={() => setConfirmRemove(null)}
              disabled={actionInProgress}
            >
              Cancel
            </Button>
            <Button
              variant="danger"
              onClick={handleConfirmRemove}
              disabled={actionInProgress}
            >
              {actionInProgress ? "Removing..." : "Remove"}
            </Button>
          </div>
        }
      >
        <p style={{ margin: 0, fontSize: 13, color: "var(--muted)" }}>
          Note: Removing a bookmark preserves the underlying job and run history. If an archived run is deleted later, associated bookmarks are automatically cleaned.
        </p>
      </Dialog>

      {/* Evidence Drawer */}
      <FitEvidenceDrawer
        job={inspectingJob}
        open={inspectingJob !== null}
        onClose={() => setInspectingJob(null)}
      />
    </div>
  );
};

export const route = {
  id: "bookmarks",
  path: "#/bookmarks",
  title: "Bookmarks",
  group: "workspace" as const,
  order: 50,
  component: BookmarksPage,
};

export default route;
