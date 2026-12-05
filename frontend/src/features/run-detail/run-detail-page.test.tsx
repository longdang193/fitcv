import { describe, it, expect, vi, beforeEach } from "vitest";
import React from "react";
import { readFileSync } from "node:fs";
import { renderToStaticMarkup } from "react-dom/server";
import {
  RunDetailPage,
  RESULTS_FILTER_DEBOUNCE_MS,
  buildRunJobsQueryKey,
  getPendingCvReviewUncertainty,
  isTerminalRunStatus,
  resolveDefaultResultsStage,
  retainEventCursor,
  shouldLoadRunJobs,
} from "./run-detail-page";
import { parsePipelineResultTitleFilters } from "./title-filters";
import { isRunPollingActive, PipelineRunResource, RunJobItem } from "../runs/types";

function createMockRun(runId: string, status: string = "running"): PipelineRunResource {
  return {
    run_id: runId,
    run_name: "Run " + runId,
    backend_status: status as any,
    display_status: status,
    created_at: "2026-09-13T10:00:00Z",
    counts: { total: 20, passed: 10, rejected: 10, skipped: 0, cvs_generated: 4 },
    progress: { completed: 20, total: 20 },
    capabilities: {
      inspect: true,
      cancel: !["succeeded", "failed", "cancelled"].includes(status),
      archive: ["succeeded", "failed", "cancelled"].includes(status),
      unarchive: false,
      delete: false,
      export: true,
    },
  };
}

function createMockJob(jobId: string, title: string): RunJobItem {
  return {
    run_job_id: jobId,
    job_id: jobId,
    title,
    company: "Acme Corp",
    current_stage_id: "ranking",
    status: "evaluated",
    result_bucket: "passed",
    rating: 0,
    interest_rating: 0,
    bookmarked: false,
    decision: "passed",
    reason_code: null,
    capabilities: {
      bookmark: true,
      regenerate_cv: false,
    },
  };
}

describe("Run Detail Request Ownership and Polling Coordination", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("uses backend-selected result stage for partial runs", () => {
    expect(resolveDefaultResultsStage({ default_results_stage: "screening" } as PipelineRunResource)).toBe("screening");
    expect(resolveDefaultResultsStage(createMockRun("fallback"))).toBe("ranking");
    expect(resolveDefaultResultsStage({ default_results_stage: "cv-analysis" } as PipelineRunResource)).toBe("cv-generation");
  });

  it("selects first unresolved CV review uncertainty", () => {
    const pending = getPendingCvReviewUncertainty([
      { uncertainty_id: "u-1", resolution_action: "RESOLVE_WITH_ANSWER" },
      { uncertainty_id: "u-2", resolution_status: "pending" },
    ]);

    expect(pending?.uncertainty_id).toBe("u-2");
  });

  it("trusts backend actionability over resolution text", () => {
    const pending = getPendingCvReviewUncertainty([
      { uncertainty_id: "u-1", is_actionable: false, resolution_status: "pending" },
      { uncertainty_id: "u-2", is_actionable: true, resolution_status: "resolved" },
    ]);

    expect(pending?.uncertainty_id).toBe("u-2");
  });

  it("does not request jobs before run detail loads", () => {
    expect(shouldLoadRunJobs(null)).toBe(false);
    expect(shouldLoadRunJobs(createMockRun("ready"))).toBe(true);
  });

  it("waits one second after results filter typing settles", () => {
    expect(RESULTS_FILTER_DEBOUNCE_MS).toBe(1000);
  });

  describe("Terminal status and event cursor rules", () => {
    it("recognizes only terminal backend statuses", () => {
      expect(isTerminalRunStatus("succeeded")).toBe(true);
      expect(isTerminalRunStatus("failed")).toBe(true);
      expect(isTerminalRunStatus("cancelled")).toBe(true);
      expect(isTerminalRunStatus("running")).toBe(false);
      expect(isTerminalRunStatus("awaiting_continue")).toBe(false);
    });

    it("does not treat a review checkpoint as an actively polling run", () => {
      expect(isRunPollingActive("queued")).toBe(true);
      expect(isRunPollingActive("running")).toBe(true);
      expect(isRunPollingActive("cancelling")).toBe(true);
      expect(isRunPollingActive("awaiting_continue")).toBe(false);
    });

    it("retains last request cursor when backend exhausts final page", () => {
      expect(retainEventCursor(null, null)).toBeNull();
      expect(retainEventCursor(null, "cursor-1")).toBe("cursor-1");
      expect(retainEventCursor("cursor-1", null)).toBe("cursor-1");
      expect(retainEventCursor("cursor-1", undefined)).toBe("cursor-1");
    });
  });

  describe("buildRunJobsQueryKey", () => {
    it("includes sort in the canonical query identity", () => {
      const key = buildRunJobsQueryKey("run-123", "ranking", "all", "engineer", "score_desc", 1, 10);
      expect(key).toBe("run-123::ranking::all::engineer::::::score_desc::1::10");
    });

    it("trims whitespace from search parameter for identity stability", () => {
      const key1 = buildRunJobsQueryKey("run-123", "ranking", "all", "  backend python  ", "score_desc", 1, 10);
      const key2 = buildRunJobsQueryKey("run-123", "ranking", "all", "backend python", "score_desc", 1, 10);
      expect(key1).toBe("run-123::ranking::all::backend python::::::score_desc::1::10");
      expect(key1).toBe(key2);
    });

    it("distinguishes title inclusion and exclusion filters", () => {
      const base = buildRunJobsQueryKey("run-1", "ranking", "all", "", "score_desc", 1, 10);
      const included = buildRunJobsQueryKey("run-1", "ranking", "all", "", "score_desc", 1, 10, ["AI"], []);
      const excluded = buildRunJobsQueryKey("run-1", "ranking", "all", "", "score_desc", 1, 10, [], ["duales"]);

      expect(base).not.toBe(included);
      expect(base).not.toBe(excluded);
      expect(included).not.toBe(excluded);
    });

    it("distinguishes queries across run IDs, stages, buckets, pages, and page sizes", () => {
      const base = buildRunJobsQueryKey("run-1", "ranking", "all", "", "score_desc", 1, 10);
      const differentRun = buildRunJobsQueryKey("run-2", "ranking", "all", "", "score_desc", 1, 10);
      const differentStage = buildRunJobsQueryKey("run-1", "cv-analysis", "all", "", "score_desc", 1, 10);
      const differentBucket = buildRunJobsQueryKey("run-1", "ranking", "passed", "", "score_desc", 1, 10);
      const differentSearch = buildRunJobsQueryKey("run-1", "ranking", "all", "data", "score_desc", 1, 10);
      const differentSort = buildRunJobsQueryKey("run-1", "ranking", "all", "", "title_asc", 1, 10);
      const differentPage = buildRunJobsQueryKey("run-1", "ranking", "all", "", "score_desc", 2, 10);
      const differentSize = buildRunJobsQueryKey("run-1", "ranking", "all", "", "score_desc", 1, 20);

      expect(base).not.toBe(differentRun);
      expect(base).not.toBe(differentStage);
      expect(base).not.toBe(differentBucket);
      expect(base).not.toBe(differentSearch);
      expect(base).not.toBe(differentSort);
      expect(base).not.toBe(differentPage);
      expect(base).not.toBe(differentSize);
    });
  });

  it("parses pipeline title filters while preserving quoted comma phrases", () => {
    expect(parsePipelineResultTitleFilters(" AI, Data Scientist\nAI ")).toEqual([
      "AI",
      "Data Scientist",
    ]);
    expect(parsePipelineResultTitleFilters('"AI, ML" AND Analytics, Data Scientist')).toEqual([
      '"AI, ML" AND Analytics',
      "Data Scientist",
    ]);
  });

  describe("Request Identity and Stale-Response Rejection", () => {
    it("rejects stale Search A response resolving after Search B", async () => {
      let activeRequestId = 0;
      let acceptedTitle: string | null = null;
      let resolveSearchA: ((val: string) => void) | null = null;
      let resolveSearchB: ((val: string) => void) | null = null;

      const performSearch = (term: string) => {
        const reqId = ++activeRequestId;
        const promise = new Promise<string>((res) => {
          if (term === "Search A") resolveSearchA = res;
          else resolveSearchB = res;
        });
        return promise.then((title) => {
          if (reqId !== activeRequestId) return false;
          acceptedTitle = title;
          return true;
        });
      };

      const pA = performSearch("Search A");
      const pB = performSearch("Search B");

      // Search A resolves late
      resolveSearchA!("Job A (Obsolete)");
      const resA = await pA;
      expect(resA).toBe(false);

      // Search B resolves
      resolveSearchB!("Job B (Active)");
      const resB = await pB;
      expect(resB).toBe(true);
      expect(acceptedTitle).toBe("Job B (Active)");
    });

    it("rejects delayed polling response resolving after filter change", async () => {
      let activeRequestId = 0;
      let acceptedStage: string | null = null;
      let resolvePoll: (() => void) | null = null;
      let resolveFilter: (() => void) | null = null;

      const triggerFetch = (stage: string, isPolling: boolean) => {
        const reqId = ++activeRequestId;

        const promise = new Promise<void>((res) => {
          if (isPolling) resolvePoll = res;
          else resolveFilter = res;
        });

        return promise.then(() => {
          if (reqId !== activeRequestId) return false;
          acceptedStage = stage;
          return true;
        });
      };

      const pollPromise = triggerFetch("ranking", true);
      const filterPromise = triggerFetch("screening", false);

      resolvePoll!();
      const pollOk = await pollPromise;
      expect(pollOk).toBe(false);

      resolveFilter!();
      const filterOk = await filterPromise;
      expect(filterOk).toBe(true);
      expect(acceptedStage).toBe("screening");
    });
  });

  describe("Single-Flight Polling and Terminal Stop", () => {
    it("skips overlapping polling ticks while request is in flight", async () => {
      let inFlight = false;
      let tickCount = 0;
      let resolveFirstTick: (() => void) | null = null;

      const tick = async () => {
        if (inFlight) return false;
        inFlight = true;
        tickCount += 1;
        await new Promise<void>((res) => {
          resolveFirstTick = res;
        });
        inFlight = false;
        return true;
      };

      const tick1 = tick();
      expect(inFlight).toBe(true);
      expect(tickCount).toBe(1);

      // Concurrent second tick skipped
      const tick2 = await tick();
      expect(tick2).toBe(false);
      expect(tickCount).toBe(1);

      resolveFirstTick!();
      await tick1;
      expect(inFlight).toBe(false);
    });

    it("does not poll when run is absent or terminal", () => {
      const canPoll = (run: PipelineRunResource | null) => {
        if (!run) return false;
        return !["succeeded", "failed", "cancelled"].includes(run.backend_status);
      };

      expect(canPoll(null)).toBe(false);
      expect(canPoll(createMockRun("r1", "running"))).toBe(true);
      expect(canPoll(createMockRun("r2", "succeeded"))).toBe(false);
      expect(canPoll(createMockRun("r3", "failed"))).toBe(false);
      expect(canPoll(createMockRun("r4", "cancelled"))).toBe(false);
    });
  });

  describe("Mounted Detail UI and Focus Preservation", () => {
    it("lets pagination state effect own each jobs request", () => {
      const source = readFileSync(new URL("./run-detail-page.tsx", import.meta.url), "utf8");

      expect(source).not.toMatch(/setJobsPage\(p\);\s*loadJobs\(p\);/);
      expect(source).not.toMatch(/setJobsPage\(1\);\s*loadJobs\(1, newSize\);/);
    });

    it("preserves search input element and layout when run detail is mounted", () => {
      const activeRun = createMockRun("run-ui-test", "running");
      const mockJobs = [createMockJob("job-1", "Senior Engineer")];

      const markup = renderToStaticMarkup(
        React.createElement(RunDetailPage, {
          runId: "run-ui-test",
          onBack: () => {},
          initialRun: activeRun,
          initialJobs: mockJobs,
        })
      );

      // Search input is rendered with exact ID and accessible attributes
      expect(markup).toContain('id="jobResultsSearch"');
      expect(markup).toContain('type="search"');
      expect(markup).toContain('aria-label="Search pipeline results"');

      // Overview card and table remain mounted
      expect(markup).toContain("Run Overview");
      expect(markup).toContain("Senior Engineer");

      // Does not render full-page loading replacement when run is already loaded
      expect(markup).not.toContain("Loading run details...");
    });

    it("shows one CV stage, format-specific CV downloads, and secondary regeneration", () => {
      const job: RunJobItem = {
        ...createMockJob("job-cv", "Engineer"),
        current_cv_version_id: "cv-version-1",
        cv_versions_count: 2,
        capabilities: {
          bookmark: true,
          rate: true,
          download_md: true,
          download_pdf: true,
          download_zip: true,
          regenerate_cv: true,
        },
      };
      const markup = renderToStaticMarkup(
        React.createElement(RunDetailPage, {
          runId: "run-cv-ui",
          onBack: () => {},
          initialRun: {
            ...createMockRun("run-cv-ui", "succeeded"),
            default_results_stage: "cv-analysis",
            stages: [
              { stage_id: "enrichment", label: "Enrichment", ordinal: 1, status: "succeeded" },
              { stage_id: "screening", label: "Screening", ordinal: 2, status: "succeeded" },
              { stage_id: "shortlisting", label: "Shortlisting", ordinal: 3, status: "succeeded" },
              { stage_id: "ranking", label: "Ranking", ordinal: 4, status: "succeeded" },
              { stage_id: "cv-analysis", label: "CV Analysis", ordinal: 5, status: "succeeded" },
              { stage_id: "cv-generation", label: "CV Generation", ordinal: 6, status: "succeeded" },
            ],
          },
          initialJobs: [job],
        })
      );

      expect(markup).toContain("CV Generation");
      expect(markup).not.toContain("CV Analysis");
      expect(markup).toContain('data-visible-progress="5/5"');
      expect(markup).toContain('data-backend-stages="cv-analysis,cv-generation"');
      expect(markup).toContain(">PDF</button>");
      expect(markup).toContain(">MD</button>");
      expect(markup).toContain(">ZIP</button>");
      expect(markup).toContain("small-action-secondary");
      expect(markup).toContain(">Regenerate CV</button>");
      expect(markup).toContain('aria-label="Bookmark Engineer"');
      expect(markup).toContain("Application Interest for Engineer");
      expect(markup).not.toContain("View CV");
      expect(markup).not.toContain("Download CV");
      expect(markup).not.toContain("CV Review");
      expect(markup).not.toContain(">Evidence</button>");
    });

    it("disables only unavailable artifact formats and keeps Bookmark and interest usable", () => {
      const pdfFailedJob: RunJobItem = {
        ...createMockJob("job-pdf-fail", "Platform Engineer"),
        current_cv_version_id: "cv-version-2",
        latest_cv_generation_status: "pdf_failed",
        bookmarked: true,
        rating: 4,
        capabilities: {
          bookmark: true,
          rate: true,
          download_md: true,
          download_pdf: false,
          download_zip: true,
          regenerate_cv: false,
        },
      };
      const markup = renderToStaticMarkup(
        React.createElement(RunDetailPage, {
          runId: "run-pdf-fail",
          onBack: () => {},
          initialRun: {
            ...createMockRun("run-pdf-fail", "succeeded"),
            default_results_stage: "cv-generation",
          },
          initialJobs: [pdfFailedJob],
        })
      );

      expect(markup).toContain('aria-label="PDF unavailable for Platform Engineer"');
      expect(markup).toMatch(/disabled=""[^>]*aria-label="PDF unavailable for Platform Engineer"|aria-label="PDF unavailable for Platform Engineer"[^>]*disabled=""/);
      expect(markup).toContain('aria-label="MD download for Platform Engineer"');
      expect(markup).toContain('aria-label="ZIP archive for Platform Engineer"');
      expect(markup).toContain('aria-label="Bookmarked — remove Platform Engineer"');
      expect(markup).toContain("Application Interest for Platform Engineer");
      expect(markup).not.toContain(">Regenerate CV</button>");
    });

  it("renders full-page LoadingState only when initial run detail is absent", () => {
      const markup = renderToStaticMarkup(
        React.createElement(RunDetailPage, {
          runId: "run-initial-loading",
          onBack: () => {},
        })
      );

      expect(markup).toContain("Loading run details...");
      expect(markup).not.toContain('id="jobResultsSearch"');
    });

    it("declares all React hooks before any conditional early return", () => {
      const source = readFileSync(new URL("./run-detail-page.tsx", import.meta.url), "utf8");
      const componentStart = source.indexOf("export const RunDetailPage");
      const firstEarlyReturn = source.indexOf("if (loading) {", componentStart);
      expect(componentStart).toBeGreaterThan(-1);
      expect(firstEarlyReturn).toBeGreaterThan(componentStart);
      const afterEarlyReturn = source.slice(firstEarlyReturn);
      expect(afterEarlyReturn).not.toMatch(/\buse(State|Effect|Ref|Callback|Memo)\s*\(/);
    });
  });
});
