import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React, { act } from "react";
import { readFileSync } from "node:fs";
import { renderToStaticMarkup } from "react-dom/server";
import { createRoot, Root } from "react-dom/client";
import {
  RunDetailPage,
  RESULTS_FILTER_DEBOUNCE_MS,
  buildRunJobsQueryKey,
  getCvStageStateKey,
  getPendingCvReviewUncertainty,
  isTerminalRunStatus,
  loadMergedCvJobsPage,
  resolveDefaultResultsStage,
  retainEventCursor,
  shouldLoadRunJobs,
} from "./run-detail-page";
import { parsePipelineResultTitleFilters } from "./title-filters";
import { isRunPollingActive, PipelineRunResource, RunJobItem } from "../runs/types";
import { apiClient, ApiClientError } from "../../lib/api-client";
import { notificationStore } from "../../lib/notifications";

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

interface MiniElement {
  nodeType: number;
  tagName: string;
  nodeName: string;
  children: MiniElement[];
  childNodes: any[];
  attributes: Record<string, string>;
  style: Record<string, any>;
  _listeners: Record<string, Array<(ev: any) => void>>;
  _textContent?: string;
  ownerDocument: any;
  parentNode: any;
  type?: string;
  value?: string;
  defaultValue?: string;
  selected?: boolean;
  defaultSelected?: boolean;
  checked?: boolean;
  disabled?: boolean;
  indeterminate?: boolean;
  className?: string;
  id?: string;
  textContent: string;
  readonly options: MiniElement[];
  appendChild: (child: any) => any;
  insertBefore: (child: any, ref: any) => any;
  removeChild: (child: any) => any;
  setAttribute: (k: string, v: string) => void;
  getAttribute: (k: string) => string | null;
  removeAttribute: (k: string) => void;
  addEventListener: (type: string, fn: (ev: any) => void) => void;
  removeEventListener: (type: string, fn: (ev: any) => void) => void;
  dispatchEvent: (ev: any) => boolean;
  contains: (el: any) => boolean;
  querySelectorAll: (selector: string) => MiniElement[];
  querySelector: (selector: string) => MiniElement | null;
}

function createMountedTestDom() {
  const doc: any = {
    nodeType: 9,
    defaultView: globalThis,
    _listeners: {} as Record<string, Array<(ev: any) => void>>,
    activeElement: null,
    visibilityState: "visible",
    addEventListener(type: string, fn: (ev: any) => void) {
      (this._listeners[type] ||= []).push(fn);
    },
    removeEventListener(type: string, fn: (ev: any) => void) {
      this._listeners[type] = (this._listeners[type] || []).filter((f: any) => f !== fn);
    },
    createTextNode(t: string) {
      return {
        nodeType: 3,
        nodeValue: String(t),
        data: String(t),
        ownerDocument: doc,
        parentNode: null,
      };
    },
    createComment(t: string) {
      return { nodeType: 8, nodeValue: String(t), ownerDocument: doc, parentNode: null };
    },
    createElementNS(_ns: string, tag: string) {
      return doc.createElement(tag);
    },
    createDocumentFragment() {
      const frag = doc.createElement("#frag");
      frag.nodeType = 11;
      return frag;
    },
    createEvent() {
      return { initEvent() {} };
    },
    createElement(tag: string): MiniElement {
      const node: MiniElement = {
        nodeType: 1,
        tagName: tag.toUpperCase(),
        nodeName: tag.toUpperCase(),
        children: [],
        childNodes: [],
        attributes: {},
        style: {},
        _listeners: {},
        ownerDocument: doc,
        parentNode: null,
        get options(): MiniElement[] {
          return this.querySelectorAll("option");
        },
        get textContent(): string {
          if (this.childNodes.length === 0) return this._textContent ?? "";
          return this.childNodes
            .map((c: any) => (c.nodeType === 3 ? c.nodeValue : c.nodeType === 1 ? c.textContent : ""))
            .join("");
        },
        set textContent(val: string) {
          this._textContent = String(val);
          this.children = [];
          this.childNodes = val === "" ? [] : [doc.createTextNode(String(val))];
          if (this.childNodes[0]) this.childNodes[0].parentNode = this;
        },
        appendChild(child: any) {
          if (child.nodeType === 11) {
            for (const c of [...child.childNodes]) this.appendChild(c);
            return child;
          }
          child.parentNode = this;
          if (child.nodeType === 1) this.children.push(child);
          this.childNodes.push(child);
          return child;
        },
        insertBefore(child: any, ref: any) {
          if (child.nodeType === 11) {
            for (const c of [...child.childNodes]) this.insertBefore(c, ref);
            return child;
          }
          const idx = ref ? this.childNodes.indexOf(ref) : -1;
          if (idx === -1) return this.appendChild(child);
          child.parentNode = this;
          this.childNodes.splice(idx, 0, child);
          this.children = this.childNodes.filter((c: any) => c.nodeType === 1);
          return child;
        },
        removeChild(child: any) {
          this.children = this.children.filter((c: any) => c !== child);
          this.childNodes = this.childNodes.filter((c: any) => c !== child);
          child.parentNode = null;
          return child;
        },
        setAttribute(k: string, v: string) {
          this.attributes[k] = String(v);
          if (k === "class") this.className = String(v);
          if (k === "id") this.id = String(v);
          if (k === "disabled") this.disabled = true;
        },
        getAttribute(k: string) {
          if (k === "class") return this.className ?? this.attributes[k] ?? null;
          if (k === "id") return this.id ?? this.attributes[k] ?? null;
          return k in this.attributes ? this.attributes[k] : null;
        },
        removeAttribute(k: string) {
          delete this.attributes[k];
          if (k === "disabled") this.disabled = false;
        },
        addEventListener(type: string, fn: (ev: any) => void) {
          (this._listeners[type] ||= []).push(fn);
        },
        removeEventListener(type: string, fn: (ev: any) => void) {
          this._listeners[type] = (this._listeners[type] || []).filter((f) => f !== fn);
        },
        dispatchEvent(ev: any) {
          ev.target = ev.target || this;
          ev.currentTarget = this;
          ev.preventDefault = ev.preventDefault || (() => {});
          ev.stopPropagation = ev.stopPropagation || (() => {});
          for (const fn of this._listeners[ev.type] || []) fn(ev);
          if (this.parentNode && ev.bubbles !== false) this.parentNode.dispatchEvent(ev);
          return true;
        },
        contains(el: any) {
          return el === this || this.children.some((c) => c.contains(el));
        },
        querySelectorAll(selector: string) {
          const matches: MiniElement[] = [];
          const matchNode = (el: MiniElement): boolean => {
            if (selector.startsWith("[") && selector.endsWith("]")) {
              const inner = selector.slice(1, -1);
              const eqIdx = inner.indexOf("=");
              if (eqIdx === -1) return el.getAttribute(inner) !== null;
              const attr = inner.slice(0, eqIdx);
              const val = inner.slice(eqIdx + 1).replace(/^["']|["']$/g, "");
              return el.getAttribute(attr) === val;
            }
            if (selector.startsWith(".")) {
              const cls = selector.slice(1);
              return (el.className || "").split(/\s+/).includes(cls);
            }
            if (selector.startsWith("#")) {
              return el.id === selector.slice(1);
            }
            return el.tagName.toLowerCase() === selector.toLowerCase();
          };
          const visit = (el: MiniElement) => {
            for (const child of el.children) {
              if (matchNode(child)) matches.push(child);
              visit(child);
            }
          };
          visit(this);
          return matches;
        },
        querySelector(selector: string) {
          return this.querySelectorAll(selector)[0] || null;
        },
      };
      return node;
    },
  };
  return doc;
}

async function flushMountedPromises(rounds = 4) {
  for (let i = 0; i < rounds; i += 1) {
    await act(async () => {
      await Promise.resolve();
    });
  }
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
      expect(markup).not.toContain('data-stage-id="cv-analysis"');
      expect(markup).not.toContain('data-pipeline-stage="cv-analysis"');
      expect(markup).not.toContain(">CV Analysis<");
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

    it("keeps MD enabled and PDF disabled for historical CV without PDF proof, and ZIP-only for retained drafts", () => {
      const historicalJob: RunJobItem = {
        ...createMockJob("job-hist", "Historical Role"),
        current_cv_version_id: "cv-hist-1",
        cv_versions_count: 1,
        capabilities: { bookmark: true, rate: true, download_cv: true, regenerate_cv: false },
      };
      const retainedDraftOnlyJob: RunJobItem = {
        ...createMockJob("job-draft", "Draft Role"),
        current_cv_version_id: null,
        cv_versions_count: 2,
        status: "review_required",
        latest_cv_generation_status: "review_required",
        result_bucket: "rejected",
        capabilities: { bookmark: true, rate: true, download_md: false, download_pdf: false, download_zip: true, regenerate_cv: false },
      };
      const markup = renderToStaticMarkup(
        React.createElement(RunDetailPage, {
          runId: "run-hist-ui",
          onBack: () => {},
          initialRun: {
            ...createMockRun("run-hist-ui", "succeeded"),
            default_results_stage: "cv-generation",
          },
          initialJobs: [historicalJob, retainedDraftOnlyJob],
        })
      );

      expect(markup).toContain('aria-label="MD download for Historical Role"');
      expect(markup).toContain('aria-label="PDF unavailable for Historical Role"');
      expect(markup).toContain('aria-label="ZIP archive for Historical Role"');

      expect(markup).toContain('aria-label="MD unavailable for Draft Role"');
      expect(markup).toContain('aria-label="PDF unavailable for Draft Role"');
      expect(markup).toContain('aria-label="ZIP archive for Draft Role"');
      expect(markup).toContain('data-total-jobs="2"');
      expect(markup).toContain("1 PDF unavailable · 1 review required");
    });

    it("uses canonical cv-generation pagination without redundant cv-analysis fetches and computes full breakdown", async () => {
      const requestedUrls: string[] = [];
      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        requestedUrls.push(url);
        const parsed = new URL(url, "http://localhost");
        const stage = parsed.searchParams.get("stage");
        const bucket = parsed.searchParams.get("result_bucket") || "all";
        const page = Number(parsed.searchParams.get("page") || "1");
        expect(stage).toBe("cv-generation");

        if (bucket === "passed") {
          return {
            data: {
              data: [
                { ...createMockJob("j4", "Delta Analyst"), current_stage_id: "cv-analysis", stage_id: "cv-analysis", ai_score: 0.7, status: "passed" },
              ],
              page: { number: page, size: 2, total_items: 3, total_pages: 2 },
              meta: { run_id: "run-mp", stage: "cv-generation", result_bucket: "passed", search: "", total_evaluated: 4, passed: 3, rejected: 1, skipped: 0 },
            },
            status: 200,
          } as any;
        }

        const unfilteredPages: Record<number, RunJobItem[]> = {
          1: [
            { ...createMockJob("j3", "Gamma Scientist"), current_stage_id: "cv-generation", stage_id: "cv-generation", ai_score: 0.95, status: "generated", current_cv_version_id: "v3", capabilities: { download_md: true, download_pdf: false, download_zip: true }, latest_cv_generation_status: "pdf_failed", experience_evidence_summary: { mode: "strict" } },
            { ...createMockJob("j1", "Alpha Engineer"), current_stage_id: "cv-generation", stage_id: "cv-generation", ai_score: 0.9, status: "generated", current_cv_version_id: "v1", capabilities: { download_md: true, download_pdf: true, download_zip: true } },
          ],
          2: [
            { ...createMockJob("j2", "Beta Architect"), current_stage_id: "cv-generation", stage_id: "cv-generation", ai_score: 0.8, status: "review_required", latest_cv_generation_status: "review_required", result_bucket: "rejected" },
            { ...createMockJob("j4", "Delta Analyst"), current_stage_id: "cv-analysis", stage_id: "cv-analysis", ai_score: 0.7, status: "passed" },
          ],
        };
        return {
          data: {
            data: unfilteredPages[page] || [],
            page: { number: page, size: 50, total_items: 4, total_pages: 2 },
            meta: { run_id: "run-mp", stage: "cv-generation", result_bucket: "all", search: "", total_evaluated: 4, passed: 3, rejected: 1, skipped: 0 },
          },
          status: 200,
        } as any;
      });

      const result = await loadMergedCvJobsPage("run-mp", {
        page: 2,
        pageSize: 2,
        resultBucket: "passed",
        search: "",
        sort: "score_desc",
        jobTitleInclude: [],
        jobTitleExclude: [],
      });

      expect(requestedUrls.some((u) => u.includes("stage=cv-analysis"))).toBe(false);
      expect(requestedUrls.some((u) => u.includes("stage=cv-generation") && u.includes("page=2") && u.includes("result_bucket=passed"))).toBe(true);
      expect(result.population).toHaveLength(4);
      const j3 = result.population.find((j) => j.run_job_id === "j3");
      expect(j3?.experience_evidence_summary?.mode).toBe("strict");
      expect(result.population.find((j) => j.run_job_id === "j4")?.stage_id).toBe("cv-analysis");

      expect(result.response.data.map((j) => j.run_job_id)).toEqual(["j4"]);
      expect(result.response.total_items).toBe(3);
      expect(result.response.meta?.total_evaluated).toBe(4);
      expect(result.response.meta?.passed).toBe(3);
      expect(result.response.meta?.rejected).toBe(1);
      expect(result.breakdown).toMatchObject({
        total: 4,
        accepted: 1,
        pdf_failed: 1,
        review_required: 1,
        analysis_only: 1,
      });

      // Subsequent paginated query with cachedPopulation issues only 1 paginated request
      const countBeforeCached = requestedUrls.length;
      const page1Cached = await loadMergedCvJobsPage("run-mp", {
        page: 1,
        pageSize: 2,
        resultBucket: "passed",
        search: "",
        sort: "score_desc",
        jobTitleInclude: [],
        jobTitleExclude: [],
        cachedPopulation: result.population,
      });
      expect(requestedUrls.length - countBeforeCached).toBe(1);
      expect(page1Cached.breakdown).toEqual(result.breakdown);
    });

    it("surfaces errors when CV Generation population retrieval fails instead of returning partial results", async () => {
      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        const parsed = new URL(url, "http://localhost");
        const page = Number(parsed.searchParams.get("page") || "1");
        if (page === 2) {
          throw new Error("Upstream stage failure");
        }
        return {
          data: {
            data: [createMockJob("j1", "Alpha Engineer")],
            page: { number: 1, size: 50, total_items: 100, total_pages: 2 },
            meta: { run_id: "run-err", stage: "cv-generation", result_bucket: "all", search: "", total_evaluated: 100, passed: 100, rejected: 0, skipped: 0 },
          },
          status: 200,
        } as any;
      });

      await expect(
        loadMergedCvJobsPage("run-err", {
          page: 1,
          pageSize: 50,
          resultBucket: "all",
          search: "",
          sort: "score_desc",
          jobTitleInclude: [],
          jobTitleExclude: [],
        })
      ).rejects.toThrow("Upstream stage failure");
    });

    it("invalidates cached CV population key whenever backend CV stages or counts change", () => {
      const runningRun: PipelineRunResource = {
        ...createMockRun("run-stale-check", "running"),
        counts: { total: 10, passed: 5, rejected: 5, skipped: 0, cvs_generated: 1 },
        stages: [
          { stage_id: "cv-analysis", label: "CV Analysis", ordinal: 5, status: "succeeded", results_available: true, recomputed_counts: { passed: 5, rejected: 0 } },
          { stage_id: "cv-generation", label: "CV Generation", ordinal: 6, status: "running", results_available: true, recomputed_counts: { passed: 1, rejected: 0 } },
        ],
      };
      const completedRun: PipelineRunResource = {
        ...runningRun,
        backend_status: "succeeded",
        counts: { total: 10, passed: 5, rejected: 5, skipped: 0, cvs_generated: 5 },
        stages: [
          { stage_id: "cv-analysis", label: "CV Analysis", ordinal: 5, status: "succeeded", results_available: true, recomputed_counts: { passed: 5, rejected: 0 } },
          { stage_id: "cv-generation", label: "CV Generation", ordinal: 6, status: "succeeded", results_available: true, recomputed_counts: { passed: 5, rejected: 0 } },
        ],
      };

      expect(getCvStageStateKey(runningRun)).not.toBe(getCvStageStateKey(completedRun));

      const source = readFileSync(new URL("./run-detail-page.tsx", import.meta.url), "utf8");
      expect(source).toContain("cvPopulationState.key === cvStageStateKey");
      expect(source).not.toContain("MAX_CV_POPULATION_PAGES");
      expect(source).not.toContain("Promise.allSettled");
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

  describe("Mounted CV-Stage Loader Failure and Recovery", () => {
    const prevDoc = globalThis.document;
    const prevWindow = globalThis.window;
    const prevIframe = (globalThis as any).HTMLIFrameElement;
    const prevActEnv = (globalThis as any).IS_REACT_ACT_ENVIRONMENT;
    let root: Root | null = null;

    afterEach(async () => {
      vi.useRealTimers();
      if (root) {
        const mountedRoot = root;
        root = null;
        await act(async () => {
          mountedRoot.unmount();
        });
      }
      globalThis.document = prevDoc;
      globalThis.window = prevWindow;
      (globalThis as any).HTMLIFrameElement = prevIframe;
      (globalThis as any).IS_REACT_ACT_ENVIRONMENT = prevActEnv;
    });

    function setupDom() {
      const doc = createMountedTestDom();
      globalThis.document = doc;
      globalThis.window = globalThis as any;
      (globalThis as any).HTMLIFrameElement = function HTMLIFrameElement() {};
      (globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;
      return doc.createElement("div");
    }

    it("clears stale jobs, totals, meta, and CV population counters when switching to CV Generation fails and recovers on Retry", async () => {
      const container = setupDom();
      let failCvGeneration = true;

      const runWithCvStages: PipelineRunResource = {
        ...createMockRun("run-mounted-switch-err", "succeeded"),
        default_results_stage: "ranking",
        stages: [
          { stage_id: "enrichment", label: "Enrichment", ordinal: 1, status: "succeeded" },
          { stage_id: "screening", label: "Screening", ordinal: 2, status: "succeeded" },
          { stage_id: "shortlisting", label: "Shortlisting", ordinal: 3, status: "succeeded" },
          { stage_id: "ranking", label: "Ranking", ordinal: 4, status: "succeeded", results_available: true },
          {
            stage_id: "cv-analysis",
            label: "CV Analysis",
            ordinal: 5,
            status: "succeeded",
            results_available: true,
            recomputed_counts: { passed: 4, rejected: 1 },
          },
          {
            stage_id: "cv-generation",
            label: "CV Generation",
            ordinal: 6,
            status: "succeeded",
            results_available: true,
            recomputed_counts: { passed: 4, rejected: 1 },
          },
        ],
      };

      const cvJobs: RunJobItem[] = [
        {
          ...createMockJob("cv-j1", "Principal CV Engineer"),
          current_stage_id: "cv-generation",
          stage_id: "cv-generation",
          status: "generated",
          current_cv_version_id: "cv-v1",
          capabilities: { download_md: true, download_pdf: true, download_zip: true },
        },
        {
          ...createMockJob("cv-j2", "Staff CV Architect"),
          current_stage_id: "cv-generation",
          stage_id: "cv-generation",
          status: "generated",
          latest_cv_generation_status: "pdf_failed",
          current_cv_version_id: "cv-v2",
          capabilities: { download_md: true, download_pdf: false, download_zip: true },
        },
      ];

      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        if (url === "/runs/run-mounted-switch-err") {
          return { data: { data: runWithCvStages }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-mounted-switch-err/events")) {
          return { data: { data: [], meta: { next_cursor: null, total_count: 0, integrity_conflicts: 0 } }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-mounted-switch-err/jobs")) {
          const parsed = new URL(url, "http://localhost");
          const stage = parsed.searchParams.get("stage");
          if (stage === "ranking") {
            return {
              data: {
                data: [
                  createMockJob("rank-1", "Ranking Role One"),
                  createMockJob("rank-2", "Ranking Role Two"),
                ],
                page: { number: 1, size: 10, total_items: 2, total_pages: 1 },
                meta: { run_id: "run-mounted-switch-err", stage: "ranking", result_bucket: "all", search: "", total_evaluated: 2, passed: 1, rejected: 1, skipped: 0 },
              },
              status: 200,
            } as any;
          }
          if (stage === "cv-generation") {
            if (failCvGeneration) {
              throw new Error("CV stage loader failed");
            }
            return {
              data: {
                data: cvJobs,
                page: { number: 1, size: 10, total_items: 2, total_pages: 1 },
                meta: { run_id: "run-mounted-switch-err", stage: "cv-generation", result_bucket: "all", search: "", total_evaluated: 2, passed: 2, rejected: 0, skipped: 0 },
              },
              status: 200,
            } as any;
          }
        }
        throw new Error(`Unexpected GET ${url}`);
      });

      await act(async () => {
        root = createRoot(container);
        root.render(
          React.createElement(RunDetailPage, {
            runId: "run-mounted-switch-err",
            onBack: () => {},
            initialRun: runWithCvStages,
          })
        );
      });
      await flushMountedPromises();

      // Ranking stage loaded cleanly
      expect(container.textContent).toContain("Ranking Role One");
      expect(container.textContent).toContain("Showing 1 to 2 of 2 results");
      const allTabBefore = container.querySelector('[data-pipeline-result="all"]');
      expect(allTabBefore?.textContent).toContain("2");

      // Switch to CV Generation stage -> fails
      const cvTab = container.querySelector('[data-pipeline-stage="cv-generation"]');
      expect(cvTab).not.toBeNull();
      await act(async () => {
        cvTab!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();

      // Stale ranking jobs, totals, meta counts, and fallback stage counters must NOT remain
      expect(container.textContent).not.toContain("Ranking Role One");
      expect(container.textContent).not.toContain("Ranking Role Two");
      expect(container.textContent).not.toContain("Showing 1 to 2 of 2 results");
      expect(container.textContent).not.toContain("No jobs match current filters.");
      expect(container.querySelector(".cv-stage-summary")).toBeNull();
      expect(container.querySelector(".cv-stage-summary-counts")).toBeNull();

      const allTabOnErr = container.querySelector('[data-pipeline-result="all"]');
      const passedTabOnErr = container.querySelector('[data-pipeline-result="passed"]');
      const rejectedTabOnErr = container.querySelector('[data-pipeline-result="rejected"]');
      expect(allTabOnErr?.textContent).toBe("Total Evaluated");
      expect(passedTabOnErr?.textContent).toBe("Passed");
      expect(rejectedTabOnErr?.textContent).toBe("Rejected");

      // Recoverable error with Retry is displayed
      const errorState = container.querySelector(".error-state");
      expect(errorState).not.toBeNull();
      expect(errorState?.textContent).toContain("Failed to load CV results");
      expect(errorState?.textContent).toContain("CV stage loader failed");

      const retryButton = errorState?.querySelector("button");
      expect(retryButton?.textContent).toContain("Retry");

      // Retry succeeds
      failCvGeneration = false;
      await act(async () => {
        retryButton!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();

      expect(container.querySelector(".error-state")).toBeNull();
      expect(container.textContent).toContain("Principal CV Engineer");
      expect(container.textContent).toContain("Staff CV Architect");
      expect(container.textContent).toContain("Showing 1 to 2 of 2 results");
      expect(container.querySelector('[data-pipeline-result="all"]')?.textContent).toContain("2");
      expect(container.querySelector(".cv-stage-summary-counts")?.textContent).toContain("2 total");
      expect(container.querySelector(".cv-stage-summary-counts")?.textContent).toContain("1 accepted");
      expect(container.querySelector(".cv-stage-summary-counts")?.textContent).toContain("1 PDF unavailable");
    });

    it("clears cached CV population counters and stale jobs when a subsequent CV stage query fails and recovers on Retry", async () => {
      const container = setupDom();
      let failPassedBucket = true;

      const cvRun: PipelineRunResource = {
        ...createMockRun("run-mounted-cv-cache-err", "succeeded"),
        default_results_stage: "cv-generation",
        stages: [
          { stage_id: "cv-analysis", label: "CV Analysis", ordinal: 5, status: "succeeded", results_available: true },
          { stage_id: "cv-generation", label: "CV Generation", ordinal: 6, status: "succeeded", results_available: true },
        ],
      };

      const allCvJobs: RunJobItem[] = [
        {
          ...createMockJob("cv-a", "Accepted CV Role"),
          current_stage_id: "cv-generation",
          stage_id: "cv-generation",
          status: "generated",
          result_bucket: "passed",
          current_cv_version_id: "cv-a-1",
          capabilities: { download_md: true, download_pdf: true, download_zip: true },
        },
        {
          ...createMockJob("cv-b", "Review CV Role"),
          current_stage_id: "cv-generation",
          stage_id: "cv-generation",
          status: "review_required",
          latest_cv_generation_status: "review_required",
          result_bucket: "rejected",
          capabilities: { download_md: false, download_pdf: false, download_zip: true },
        },
      ];

      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        if (url === "/runs/run-mounted-cv-cache-err") {
          return { data: { data: cvRun }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-mounted-cv-cache-err/events")) {
          return { data: { data: [], meta: { next_cursor: null, total_count: 0, integrity_conflicts: 0 } }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-mounted-cv-cache-err/jobs")) {
          const parsed = new URL(url, "http://localhost");
          const bucket = parsed.searchParams.get("result_bucket") || "all";
          if (bucket === "passed") {
            if (failPassedBucket) {
              throw new Error("Filtered CV stage timeout");
            }
            return {
              data: {
                data: [allCvJobs[0]],
                page: { number: 1, size: 10, total_items: 1, total_pages: 1 },
                meta: { run_id: "run-mounted-cv-cache-err", stage: "cv-generation", result_bucket: "passed", search: "", total_evaluated: 2, passed: 1, rejected: 1, skipped: 0 },
              },
              status: 200,
            } as any;
          }
          return {
            data: {
              data: allCvJobs,
              page: { number: 1, size: 10, total_items: 2, total_pages: 1 },
              meta: { run_id: "run-mounted-cv-cache-err", stage: "cv-generation", result_bucket: "all", search: "", total_evaluated: 2, passed: 1, rejected: 1, skipped: 0 },
            },
            status: 200,
          } as any;
        }
        throw new Error(`Unexpected GET ${url}`);
      });

      await act(async () => {
        root = createRoot(container);
        root.render(
          React.createElement(RunDetailPage, {
            runId: "run-mounted-cv-cache-err",
            onBack: () => {},
            initialRun: cvRun,
          })
        );
      });
      await flushMountedPromises();

      expect(container.textContent).toContain("Accepted CV Role");
      expect(container.textContent).toContain("Review CV Role");
      expect(container.querySelector(".cv-stage-summary-counts")?.textContent).toContain("2 total · 1 accepted · 1 review required");

      // Filter to Passed -> fails
      const passedTab = container.querySelector('[data-pipeline-result="passed"]');
      await act(async () => {
        passedTab!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();

      expect(container.textContent).not.toContain("Accepted CV Role");
      expect(container.textContent).not.toContain("Review CV Role");
      expect(container.textContent).not.toContain("Showing 1 to 2 of 2 results");
      expect(container.querySelector(".cv-stage-summary-counts")).toBeNull();
      expect(container.querySelector('[data-pipeline-result="all"]')?.textContent).toBe("Total Evaluated");

      const errorState = container.querySelector(".error-state");
      expect(errorState?.textContent).toContain("Filtered CV stage timeout");
      const retryButton = errorState?.querySelector("button");
      expect(retryButton?.textContent).toContain("Retry");

      // Retry succeeds
      failPassedBucket = false;
      await act(async () => {
        retryButton!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();

      expect(container.querySelector(".error-state")).toBeNull();
      expect(container.textContent).toContain("Accepted CV Role");
      expect(container.textContent).not.toContain("Review CV Role");
      expect(container.textContent).toContain("Showing 1 to 1 of 1 results");
      expect(container.querySelector('[data-pipeline-result="all"]')?.textContent).toContain("2");
      expect(container.querySelector(".cv-stage-summary-counts")?.textContent).toContain("2 total · 1 accepted · 1 review required");
    });

    it("clears stale state when multi-page CV population load fails on page 2 after initial jobs and recovers on Retry", async () => {
      const container = setupDom();
      let failPage2 = true;

      const cvRun: PipelineRunResource = {
        ...createMockRun("run-mounted-multipage-err", "succeeded"),
        default_results_stage: "cv-generation",
        stages: [
          { stage_id: "cv-analysis", label: "CV Analysis", ordinal: 5, status: "succeeded", results_available: true, recomputed_counts: { passed: 2, rejected: 0 } },
          { stage_id: "cv-generation", label: "CV Generation", ordinal: 6, status: "succeeded", results_available: true, recomputed_counts: { passed: 2, rejected: 0 } },
        ],
      };

      const staleInitialJob: RunJobItem = {
        ...createMockJob("stale-cv", "Stale Initial CV Job"),
        current_stage_id: "cv-generation",
        stage_id: "cv-generation",
        status: "generated",
        current_cv_version_id: "v-stale",
      };

      const page1Job: RunJobItem = {
        ...createMockJob("cv-p1", "Page One CV Job"),
        current_stage_id: "cv-generation",
        stage_id: "cv-generation",
        status: "generated",
        current_cv_version_id: "v-1",
        capabilities: { download_md: true, download_pdf: true, download_zip: true },
      };

      const page2Job: RunJobItem = {
        ...createMockJob("cv-p2", "Page Two CV Job"),
        current_stage_id: "cv-generation",
        stage_id: "cv-generation",
        status: "generated",
        latest_cv_generation_status: "pdf_failed",
        current_cv_version_id: "v-2",
        capabilities: { download_md: true, download_pdf: false, download_zip: true },
      };

      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        if (url === "/runs/run-mounted-multipage-err") {
          return { data: { data: cvRun }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-mounted-multipage-err/events")) {
          return { data: { data: [], meta: { next_cursor: null, total_count: 0, integrity_conflicts: 0 } }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-mounted-multipage-err/jobs")) {
          const parsed = new URL(url, "http://localhost");
          const page = Number(parsed.searchParams.get("page") || "1");
          if (page === 2 && failPage2) {
            throw new Error("CV population page 2 failed");
          }
          return {
            data: {
              data: page === 1 ? [page1Job] : [page2Job],
              page: { number: page, size: 10, total_items: 2, total_pages: 2 },
              meta: { run_id: "run-mounted-multipage-err", stage: "cv-generation", result_bucket: "all", search: "", total_evaluated: 2, passed: 2, rejected: 0, skipped: 0 },
            },
            status: 200,
          } as any;
        }
        throw new Error(`Unexpected GET ${url}`);
      });

      await act(async () => {
        root = createRoot(container);
        root.render(
          React.createElement(RunDetailPage, {
            runId: "run-mounted-multipage-err",
            onBack: () => {},
            initialRun: cvRun,
            initialJobs: [staleInitialJob],
          })
        );
      });
      await flushMountedPromises();

      expect(container.textContent).not.toContain("Stale Initial CV Job");
      expect(container.textContent).not.toContain("Page One CV Job");
      expect(container.querySelector(".cv-stage-summary-counts")).toBeNull();
      expect(container.querySelector('[data-pipeline-result="all"]')?.textContent).toBe("Total Evaluated");

      const errorState = container.querySelector(".error-state");
      expect(errorState?.textContent).toContain("CV population page 2 failed");
      const retryButton = errorState?.querySelector("button");
      expect(retryButton?.textContent).toContain("Retry");

      failPage2 = false;
      await act(async () => {
        retryButton!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();

      expect(container.querySelector(".error-state")).toBeNull();
      expect(container.textContent).not.toContain("Final refresh failed for Jobs.");
      expect(container.textContent).toContain("Page One CV Job");
      expect(container.textContent).toContain("Showing 1 to 2 of 2 results");
      expect(container.querySelector('[data-pipeline-result="all"]')?.textContent).toContain("2");
      expect(container.querySelector(".cv-stage-summary-counts")?.textContent).toContain("2 total · 1 accepted · 1 PDF unavailable");
    });

    it("refreshes full merged CV population on manual Refresh while preserving ordinary filter/page cache reuse", async () => {
      const container = setupDom();
      const jobRequests: Array<{ bucket: string; page: number; pageSize: number }> = [];
      let updatedSource = false;

      const cvRun: PipelineRunResource = {
        ...createMockRun("run-mounted-refresh", "succeeded"),
        default_results_stage: "cv-generation",
        stages: [
          { stage_id: "ranking", label: "Ranking", ordinal: 4, status: "succeeded", results_available: true },
          { stage_id: "cv-analysis", label: "CV Analysis", ordinal: 5, status: "succeeded", results_available: true },
          { stage_id: "cv-generation", label: "CV Generation", ordinal: 6, status: "succeeded", results_available: true },
        ],
      };

      const job1Accepted: RunJobItem = {
        ...createMockJob("cv-r1", "Alpha Accepted Role"),
        current_stage_id: "cv-generation",
        stage_id: "cv-generation",
        status: "generated",
        result_bucket: "passed",
        current_cv_version_id: "v-r1",
        capabilities: { download_md: true, download_pdf: true, download_zip: true },
      };
      const job2Review: RunJobItem = {
        ...createMockJob("cv-r2", "Beta Review Role"),
        current_stage_id: "cv-generation",
        stage_id: "cv-generation",
        status: "review_required",
        latest_cv_generation_status: "review_required",
        result_bucket: "rejected",
        capabilities: { download_md: false, download_pdf: false, download_zip: true },
      };
      const job2Accepted: RunJobItem = {
        ...createMockJob("cv-r2", "Beta Accepted Role"),
        current_stage_id: "cv-generation",
        stage_id: "cv-generation",
        status: "generated",
        result_bucket: "passed",
        current_cv_version_id: "v-r2",
        capabilities: { download_md: true, download_pdf: true, download_zip: true },
      };
      const job3PdfFailed: RunJobItem = {
        ...createMockJob("cv-r3", "Gamma PDF Failed Role"),
        current_stage_id: "cv-generation",
        stage_id: "cv-generation",
        status: "generated",
        latest_cv_generation_status: "pdf_failed",
        result_bucket: "passed",
        current_cv_version_id: "v-r3",
        capabilities: { download_md: true, download_pdf: false, download_zip: true },
      };

      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        if (url === "/runs/run-mounted-refresh") {
          // Deliberately keep run-level cvStageStateKey unchanged to verify Refresh bypasses key-only caching
          return { data: { data: cvRun }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-mounted-refresh/events")) {
          return { data: { data: [], meta: { next_cursor: null, total_count: 0, integrity_conflicts: 0 } }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-mounted-refresh/jobs")) {
          const parsed = new URL(url, "http://localhost");
          const bucket = parsed.searchParams.get("result_bucket") || "all";
          const page = Number(parsed.searchParams.get("page") || "1");
          const pageSize = Number(parsed.searchParams.get("page_size") || "10");
          jobRequests.push({ bucket, page, pageSize });

          if (!updatedSource) {
            if (bucket === "passed") {
              return {
                data: {
                  data: [job1Accepted],
                  page: { number: 1, size: pageSize, total_items: 1, total_pages: 1 },
                  meta: { run_id: "run-mounted-refresh", stage: "cv-generation", result_bucket: "passed", search: "", total_evaluated: 2, passed: 1, rejected: 1, skipped: 0 },
                },
                status: 200,
              } as any;
            }
            return {
              data: {
                data: page === 1 ? [job1Accepted] : [job2Review],
                page: { number: page, size: pageSize, total_items: 2, total_pages: 2 },
                meta: { run_id: "run-mounted-refresh", stage: "cv-generation", result_bucket: "all", search: "", total_evaluated: 2, passed: 1, rejected: 1, skipped: 0 },
              },
              status: 200,
            } as any;
          }

          if (bucket === "passed") {
            return {
              data: {
                data: [job1Accepted, job3PdfFailed, job2Accepted],
                page: { number: 1, size: pageSize, total_items: 3, total_pages: 1 },
                meta: { run_id: "run-mounted-refresh", stage: "cv-generation", result_bucket: "passed", search: "", total_evaluated: 3, passed: 3, rejected: 0, skipped: 0 },
              },
              status: 200,
            } as any;
          }
          return {
            data: {
              data: page === 1 ? [job1Accepted, job3PdfFailed] : [job2Accepted],
              page: { number: page, size: pageSize, total_items: 3, total_pages: 2 },
              meta: { run_id: "run-mounted-refresh", stage: "cv-generation", result_bucket: "all", search: "", total_evaluated: 3, passed: 3, rejected: 0, skipped: 0 },
            },
            status: 200,
          } as any;
        }
        throw new Error(`Unexpected GET ${url}`);
      });

      await act(async () => {
        root = createRoot(container);
        root.render(
          React.createElement(RunDetailPage, {
            runId: "run-mounted-refresh",
            onBack: () => {},
            initialRun: cvRun,
          })
        );
      });
      await flushMountedPromises();

      expect(container.querySelector(".cv-stage-summary-counts")?.getAttribute("data-total-jobs")).toBe("2");
      expect(container.querySelector(".cv-stage-summary-counts")?.textContent).toContain("2 total · 1 accepted · 1 review required");
      expect(container.querySelector('[data-pipeline-result="all"]')?.textContent).toContain("2");

      // Ordinary filter navigation reuses the authoritative cached population (no re-drain)
      const beforeFilterReqs = jobRequests.length;
      const passedTab = container.querySelector('[data-pipeline-result="passed"]');
      await act(async () => {
        passedTab!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();

      expect(jobRequests.length - beforeFilterReqs).toBe(1);
      expect(container.textContent).toContain("Showing 1 to 1 of 1 results");
      expect(container.querySelector(".cv-stage-summary-counts")?.textContent).toContain("2 total · 1 accepted · 1 review required");

      // Source-stage population changes on backend -> manual Refresh forces full population refresh
      updatedSource = true;
      const beforeRefreshReqs = jobRequests.length;
      const refreshButton = container.querySelectorAll("button").find((btn: MiniElement) => btn.textContent.trim() === "Refresh");
      expect(refreshButton).toBeDefined();

      await act(async () => {
        refreshButton!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();

      const refreshReqs = jobRequests.slice(beforeRefreshReqs);
      expect(refreshReqs.some((r) => r.bucket === "all" && r.page === 2)).toBe(true);
      expect(container.querySelector(".cv-stage-summary-counts")?.getAttribute("data-total-jobs")).toBe("3");
      expect(container.querySelector(".cv-stage-summary-counts")?.textContent).toContain("3 total · 2 accepted · 1 PDF unavailable");
      expect(container.querySelector('[data-pipeline-result="all"]')?.textContent).toContain("3");
      expect(container.querySelector('[data-pipeline-result="passed"]')?.textContent).toContain("3");
      expect(container.textContent).toContain("Showing 1 to 3 of 3 results");
      expect(container.textContent).toContain("Gamma PDF Failed Role");
      expect(container.textContent).toContain("Beta Accepted Role");

      // Subsequent ordinary navigation back to Total Evaluated reuses the refreshed population cache
      const beforeAllTabReqs = jobRequests.length;
      const allTab = container.querySelector('[data-pipeline-result="all"]');
      await act(async () => {
        allTab!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();

      expect(jobRequests.length - beforeAllTabReqs).toBe(1);
      expect(container.querySelector(".cv-stage-summary-counts")?.textContent).toContain("3 total · 2 accepted · 1 PDF unavailable");
    });

    it("refreshes full merged CV population and counts after CV regeneration", async () => {
      const container = setupDom();
      let regenerated = false;
      const postCalls: string[] = [];

      const cvRun: PipelineRunResource = {
        ...createMockRun("run-mounted-regen", "succeeded"),
        default_results_stage: "cv-generation",
        stages: [
          { stage_id: "cv-analysis", label: "CV Analysis", ordinal: 5, status: "succeeded", results_available: true },
          { stage_id: "cv-generation", label: "CV Generation", ordinal: 6, status: "succeeded", results_available: true },
        ],
      };

      const initialPage1: RunJobItem = {
        ...createMockJob("cv-g1", "Primary CV Role"),
        current_stage_id: "cv-generation",
        stage_id: "cv-generation",
        status: "generated",
        result_bucket: "passed",
        current_cv_version_id: "v-g1",
        capabilities: { download_md: true, download_pdf: true, download_zip: true, regenerate_cv: true },
      };
      const initialPage2: RunJobItem = {
        ...createMockJob("cv-g2", "Secondary Review Role"),
        current_stage_id: "cv-generation",
        stage_id: "cv-generation",
        status: "review_required",
        latest_cv_generation_status: "review_required",
        result_bucket: "rejected",
        capabilities: { download_md: false, download_pdf: false, download_zip: true },
      };
      const regeneratedPage1: RunJobItem = {
        ...initialPage1,
        current_cv_version_id: "v-g1-new",
        latest_cv_generation_status: "pdf_failed",
        capabilities: { download_md: true, download_pdf: false, download_zip: true, regenerate_cv: true },
      };
      const regeneratedPage2: RunJobItem = {
        ...initialPage2,
        status: "generated",
        latest_cv_generation_status: "generated",
        result_bucket: "passed",
        current_cv_version_id: "v-g2-new",
        capabilities: { download_md: true, download_pdf: true, download_zip: true },
      };

      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        if (url === "/runs/run-mounted-regen") {
          return { data: { data: cvRun }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-mounted-regen/events")) {
          return { data: { data: [], meta: { next_cursor: null, total_count: 0, integrity_conflicts: 0 } }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-mounted-regen/jobs")) {
          const parsed = new URL(url, "http://localhost");
          const page = Number(parsed.searchParams.get("page") || "1");
          const pageSize = Number(parsed.searchParams.get("page_size") || "10");
          const row = regenerated
            ? page === 1
              ? regeneratedPage1
              : regeneratedPage2
            : page === 1
            ? initialPage1
            : initialPage2;
          return {
            data: {
              data: [row],
              page: { number: page, size: pageSize, total_items: 2, total_pages: 2 },
              meta: {
                run_id: "run-mounted-regen",
                stage: "cv-generation",
                result_bucket: "all",
                search: "",
                total_evaluated: 2,
                passed: regenerated ? 2 : 1,
                rejected: regenerated ? 0 : 1,
                skipped: 0,
              },
            },
            status: 200,
          } as any;
        }
        throw new Error(`Unexpected GET ${url}`);
      });

      vi.spyOn(apiClient, "post").mockImplementation(async (url: string) => {
        postCalls.push(url);
        regenerated = true;
        return { data: { data: { status: "queued" } }, status: 200 } as any;
      });

      await act(async () => {
        root = createRoot(container);
        root.render(
          React.createElement(RunDetailPage, {
            runId: "run-mounted-regen",
            onBack: () => {},
            initialRun: cvRun,
          })
        );
      });
      await flushMountedPromises();

      expect(container.querySelector(".cv-stage-summary-counts")?.textContent).toContain("2 total · 1 accepted · 1 review required");
      expect(container.querySelector('[aria-label="PDF download for Primary CV Role"]')).not.toBeNull();

      // Open Regenerate CV dialog and confirm
      const regenTrigger = container.querySelector('[aria-label="Regenerate CV for Primary CV Role"]');
      expect(regenTrigger).not.toBeNull();
      await act(async () => {
        regenTrigger!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();

      const dialog = container.querySelector("dialog");
      expect(dialog).not.toBeNull();
      const confirmRegenBtn = dialog!.querySelectorAll("button").find((btn: MiniElement) => btn.textContent.trim() === "Regenerate CV");
      expect(confirmRegenBtn).toBeDefined();

      await act(async () => {
        confirmRegenBtn!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises(6);

      expect(postCalls).toEqual(["/runs/run-mounted-regen/jobs/cv-g1/cvs/actions/regenerate"]);
      expect(container.querySelector('[aria-label="PDF unavailable for Primary CV Role"]')).not.toBeNull();
      expect(container.querySelector(".cv-stage-summary-counts")?.textContent).toContain("2 total · 1 accepted · 1 PDF unavailable");
      expect(container.querySelector('[data-pipeline-result="passed"]')?.textContent).toContain("2");
      expect(container.querySelector('[data-pipeline-result="rejected"]')?.textContent).toContain("0");
    });

    it("does not treat initialJobs as an authoritative population cache on mount", async () => {
      const container = setupDom();

      const pausedCvRun: PipelineRunResource = {
        ...createMockRun("run-mounted-initial-jobs", "awaiting_continue"),
        default_results_stage: "cv-generation",
        stages: [
          { stage_id: "cv-analysis", label: "CV Analysis", ordinal: 5, status: "succeeded", results_available: true },
          { stage_id: "cv-generation", label: "CV Generation", ordinal: 6, status: "succeeded", results_available: true },
        ],
      };

      const staleInitialJob: RunJobItem = {
        ...createMockJob("stale-init", "Stale Initial Job"),
        current_stage_id: "cv-generation",
        stage_id: "cv-generation",
        status: "generated",
        current_cv_version_id: "v-stale",
        capabilities: { download_md: true, download_pdf: true, download_zip: true },
      };

      const freshJob1: RunJobItem = {
        ...createMockJob("fresh-1", "Fresh Accepted Role"),
        current_stage_id: "cv-generation",
        stage_id: "cv-generation",
        status: "generated",
        current_cv_version_id: "v-fresh-1",
        capabilities: { download_md: true, download_pdf: true, download_zip: true },
      };

      const freshJob2: RunJobItem = {
        ...createMockJob("fresh-2", "Fresh PDF Failed Role"),
        current_stage_id: "cv-generation",
        stage_id: "cv-generation",
        status: "generated",
        latest_cv_generation_status: "pdf_failed",
        current_cv_version_id: "v-fresh-2",
        capabilities: { download_md: true, download_pdf: false, download_zip: true },
      };

      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        if (url === "/runs/run-mounted-initial-jobs") {
          return { data: { data: pausedCvRun }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-mounted-initial-jobs/events")) {
          return { data: { data: [], meta: { next_cursor: null, total_count: 0, integrity_conflicts: 0 } }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-mounted-initial-jobs/jobs")) {
          const parsed = new URL(url, "http://localhost");
          const page = Number(parsed.searchParams.get("page") || "1");
          const pageSize = Number(parsed.searchParams.get("page_size") || "10");
          return {
            data: {
              data: page === 1 ? [freshJob1] : [freshJob2],
              page: { number: page, size: pageSize, total_items: 2, total_pages: 2 },
              meta: { run_id: "run-mounted-initial-jobs", stage: "cv-generation", result_bucket: "all", search: "", total_evaluated: 2, passed: 2, rejected: 0, skipped: 0 },
            },
            status: 200,
          } as any;
        }
        throw new Error(`Unexpected GET ${url}`);
      });

      await act(async () => {
        root = createRoot(container);
        root.render(
          React.createElement(RunDetailPage, {
            runId: "run-mounted-initial-jobs",
            onBack: () => {},
            initialRun: pausedCvRun,
            initialJobs: [staleInitialJob],
          })
        );
      });
      await flushMountedPromises();

      expect(container.textContent).not.toContain("Stale Initial Job");
      expect(container.textContent).toContain("Fresh Accepted Role");
      expect(container.querySelector(".cv-stage-summary-counts")?.getAttribute("data-total-jobs")).toBe("2");
      expect(container.querySelector(".cv-stage-summary-counts")?.textContent).toContain("2 total · 1 accepted · 1 PDF unavailable");
      expect(container.querySelector('[data-pipeline-result="all"]')?.textContent).toContain("2");
    });

    it("refreshes CV population after stage updates occur while viewing another tab", async () => {
      vi.useFakeTimers();
      const container = setupDom();
      let stageUpdated = false;

      const runningCvRun: PipelineRunResource = {
        ...createMockRun("run-mounted-crosstab", "running"),
        default_results_stage: "cv-generation",
        counts: { total: 2, passed: 1, rejected: 0, skipped: 0, cvs_generated: 1 },
        stages: [
          { stage_id: "ranking", label: "Ranking", ordinal: 4, status: "succeeded", results_available: true },
          { stage_id: "cv-analysis", label: "CV Analysis", ordinal: 5, status: "succeeded", results_available: true, recomputed_counts: { passed: 2, rejected: 0 } },
          { stage_id: "cv-generation", label: "CV Generation", ordinal: 6, status: "running", results_available: true, recomputed_counts: { passed: 1, rejected: 0 } },
        ],
      };

      const completedCvRun: PipelineRunResource = {
        ...runningCvRun,
        backend_status: "succeeded",
        counts: { total: 2, passed: 2, rejected: 0, skipped: 0, cvs_generated: 2 },
        stages: [
          { stage_id: "ranking", label: "Ranking", ordinal: 4, status: "succeeded", results_available: true },
          { stage_id: "cv-analysis", label: "CV Analysis", ordinal: 5, status: "succeeded", results_available: true, recomputed_counts: { passed: 2, rejected: 0 } },
          { stage_id: "cv-generation", label: "CV Generation", ordinal: 6, status: "succeeded", results_available: true, recomputed_counts: { passed: 2, rejected: 0 } },
        ],
      };

      const cv1Accepted: RunJobItem = {
        ...createMockJob("ct-1", "First Accepted CV"),
        current_stage_id: "cv-generation",
        stage_id: "cv-generation",
        status: "generated",
        current_cv_version_id: "v-ct-1",
        capabilities: { download_md: true, download_pdf: true, download_zip: true },
      };
      const cv2Running: RunJobItem = {
        ...createMockJob("ct-2", "Second Active CV"),
        current_stage_id: "cv-generation",
        stage_id: "cv-generation",
        status: "running",
      };
      const cv2Accepted: RunJobItem = {
        ...createMockJob("ct-2", "Second Completed CV"),
        current_stage_id: "cv-generation",
        stage_id: "cv-generation",
        status: "generated",
        current_cv_version_id: "v-ct-2",
        capabilities: { download_md: true, download_pdf: true, download_zip: true },
      };

      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        if (url === "/runs/run-mounted-crosstab") {
          return { data: { data: stageUpdated ? completedCvRun : runningCvRun }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-mounted-crosstab/events")) {
          return { data: { data: [], meta: { next_cursor: null, total_count: 0, integrity_conflicts: 0 } }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-mounted-crosstab/jobs")) {
          const parsed = new URL(url, "http://localhost");
          const stage = parsed.searchParams.get("stage");
          if (stage === "ranking") {
            return {
              data: {
                data: [createMockJob("rank-ct", "Ranking Benchmark Role")],
                page: { number: 1, size: 10, total_items: 1, total_pages: 1 },
                meta: { run_id: "run-mounted-crosstab", stage: "ranking", result_bucket: "all", search: "", total_evaluated: 1, passed: 1, rejected: 0, skipped: 0 },
              },
              status: 200,
            } as any;
          }
          const jobsList = stageUpdated ? [cv1Accepted, cv2Accepted] : [cv1Accepted, cv2Running];
          return {
            data: {
              data: jobsList,
              page: { number: 1, size: 10, total_items: 2, total_pages: 1 },
              meta: { run_id: "run-mounted-crosstab", stage: "cv-generation", result_bucket: "all", search: "", total_evaluated: 2, passed: stageUpdated ? 2 : 1, rejected: 0, skipped: 0 },
            },
            status: 200,
          } as any;
        }
        throw new Error(`Unexpected GET ${url}`);
      });

      await act(async () => {
        root = createRoot(container);
        root.render(
          React.createElement(RunDetailPage, {
            runId: "run-mounted-crosstab",
            onBack: () => {},
            initialRun: runningCvRun,
          })
        );
      });
      await flushMountedPromises();

      expect(container.querySelector(".cv-stage-summary-counts")?.textContent).toContain("2 total · 1 active · 1 accepted");

      // Switch to Ranking tab
      const rankingTab = container.querySelector('[data-pipeline-stage="ranking"]');
      await act(async () => {
        rankingTab!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();
      expect(container.textContent).toContain("Ranking Benchmark Role");

      // Stage completes during polling while viewing Ranking
      stageUpdated = true;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2500);
      });
      await flushMountedPromises();

      // Switch back to CV Generation -> must display refreshed population & counts
      const cvTab = container.querySelector('[data-pipeline-stage="cv-generation"]');
      await act(async () => {
        cvTab!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();

      expect(container.textContent).toContain("Second Completed CV");
      expect(container.textContent).not.toContain("Second Active CV");
      expect(container.querySelector(".cv-stage-summary-counts")?.textContent).toContain("2 total · 2 accepted");
    });

    it("surfaces structured server download errors in notifications instead of discarding them", async () => {
      const container = setupDom();
      const notifySpy = vi.spyOn(notificationStore, "notify");

      const job: RunJobItem = {
        ...createMockJob("job-dl-err", "Download Error Role"),
        status: "generated",
        latest_cv_generation_status: "generated",
        current_cv_version_id: "cv-dl-1",
        cv_versions_count: 1,
        result_bucket: "passed",
        capabilities: {
          bookmark: true,
          rate: true,
          download_md: true,
          download_pdf: true,
          download_zip: true,
          regenerate_cv: false,
        },
      };

      const cvRun: PipelineRunResource = {
        ...createMockRun("run-dl-err", "succeeded"),
        default_results_stage: "cv-generation",
        stages: [
          { stage_id: "enrichment", label: "Enrichment", ordinal: 1, status: "succeeded", results_available: true },
          { stage_id: "screening", label: "Screening", ordinal: 2, status: "succeeded", results_available: true },
          { stage_id: "shortlisting", label: "Shortlisting", ordinal: 3, status: "succeeded", results_available: true },
          { stage_id: "ranking", label: "Ranking", ordinal: 4, status: "succeeded", results_available: true },
          { stage_id: "cv-generation", label: "CV Generation", ordinal: 5, status: "succeeded", results_available: true },
        ],
      };

      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        if (url.includes("/jobs")) {
          return {
            data: {
              data: [job],
              page: { number: 1, size: 10, total_items: 1, total_pages: 1 },
              meta: { run_id: "run-dl-err", stage: "cv-generation", result_bucket: "all", search: "", total_evaluated: 1, passed: 1, rejected: 0, skipped: 0 },
            },
            status: 200,
          } as any;
        }
        if (url.includes("/events")) {
          return { data: { data: [] }, status: 200 } as any;
        }
        return { data: { data: cvRun }, status: 200 } as any;
      });

      vi.spyOn(apiClient, "download").mockRejectedValueOnce(
        new ApiClientError(
          404,
          "pdf_not_found",
          "No verified PDF is available for this CV version.",
          "Download Markdown or ZIP instead."
        )
      );

      await act(async () => {
        root = createRoot(container);
        root.render(
          React.createElement(RunDetailPage, {
            runId: "run-dl-err",
            onBack: () => {},
            initialRun: cvRun,
          })
        );
      });
      await flushMountedPromises();

      const pdfBtn = container.querySelector('[aria-label="PDF download for Download Error Role"]');
      expect(pdfBtn).not.toBeNull();

      await act(async () => {
        pdfBtn!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();

      expect(notifySpy).toHaveBeenCalledWith(
        expect.objectContaining({
          type: "error",
          title: "PDF download failed",
          message: "No verified PDF is available for this CV version. Download Markdown or ZIP instead.",
        })
      );
    });
  });

  describe("Task 4.4 new-run and legacy-history projection parity", () => {
    it("renders generation-only new runs with 1 CV Generation stage, deduplicated counts, diagnostics, recovery links, and per-record actions", () => {
      const acceptedJob: RunJobItem = {
        ...createMockJob("gen-acc", "Staff ML Engineer"),
        stage_id: "cv-generation",
        current_stage_id: "cv-generation",
        current_cv_version_id: "cv-ver-1",
        cv_versions_count: 1,
        capabilities: {
          bookmark: true,
          rate: true,
          download_md: true,
          download_pdf: true,
          download_zip: true,
          regenerate_cv: true,
        },
      };
      const pdfFailedJob: RunJobItem = {
        ...createMockJob("gen-pdf-fail", "Platform Architect"),
        stage_id: "cv-generation",
        current_stage_id: "cv-generation",
        current_cv_version_id: "cv-ver-2",
        cv_versions_count: 1,
        latest_cv_generation_status: "pdf_failed",
        capabilities: {
          bookmark: true,
          rate: true,
          download_md: true,
          download_pdf: false,
          download_zip: true,
          regenerate_cv: true,
        },
      };
      const failedGenJob: RunJobItem = {
        ...createMockJob("gen-fail", "Data Lead"),
        stage_id: "cv-generation",
        current_stage_id: "cv-generation",
        status: "failed",
        result_bucket: "rejected",
        latest_cv_generation_status: "generation_failed",
        reason_code: "validation_failed",
        capabilities: {
          bookmark: true,
          rate: true,
          download_md: false,
          download_pdf: false,
          download_zip: false,
          regenerate_cv: false,
        },
      };

      const markup = renderToStaticMarkup(
        React.createElement(RunDetailPage, {
          runId: "run-gen-only",
          onBack: () => {},
          initialRun: {
            ...createMockRun("run-gen-only", "succeeded"),
            default_results_stage: "cv-generation",
            progress: { completed: 5, total: 5 },
            partial_completion: true,
            status_detail: "1 job failed during CV validation",
            integrity_warnings: [{ code: "cv_pdf_fallback_used", message: "PDF fallback used" } as any],
            debug_bundle: { status: "available" } as any,
            input: { candidate_profile_id: "prof-44" },
            stages: [
              { stage_id: "enrichment", label: "Enrichment", ordinal: 1, status: "succeeded", results_available: true },
              { stage_id: "screening", label: "Screening", ordinal: 2, status: "succeeded", results_available: true },
              { stage_id: "shortlisting", label: "Shortlisting", ordinal: 3, status: "succeeded", results_available: true },
              { stage_id: "ranking", label: "Ranking", ordinal: 4, status: "succeeded", results_available: true },
              { stage_id: "cv-generation", label: "CV Generation", ordinal: 5, status: "partial", results_available: true, recomputed_counts: { passed: 2, rejected: 1 } },
            ],
          },
          initialJobs: [acceptedJob, pdfFailedJob, failedGenJob],
        })
      );

      expect(markup).toContain("CV Generation");
      expect(markup).not.toContain('data-stage-id="cv-analysis"');
      expect(markup).not.toContain('data-pipeline-stage="cv-analysis"');
      expect(markup).not.toContain(">CV Analysis<");
      expect(markup).toContain('data-visible-progress="5/5"');
      expect(markup).toContain('data-backend-stages="cv-generation"');
      expect(markup).toContain('data-total-jobs="3"');
      expect(markup).toContain("3 total · 1 accepted · 1 PDF unavailable · 1 failed");
      expect(markup).toContain("Partial");
      expect(markup).toContain("cv_pdf_fallback_used");
      expect(markup).toContain("Download Debug Bundle");
      expect(markup).toContain("#/candidate-profile/prof-44");

      expect(markup).toContain('aria-label="PDF download for Staff ML Engineer"');
      expect(markup).toContain('aria-label="MD download for Staff ML Engineer"');
      expect(markup).toContain('aria-label="ZIP archive for Staff ML Engineer"');
      expect(markup).toContain('aria-label="Regenerate CV for Staff ML Engineer"');

      expect(markup).toContain('aria-label="PDF unavailable for Platform Architect"');
      expect(markup).toContain('aria-label="MD download for Platform Architect"');
      expect(markup).toContain('aria-label="ZIP archive for Platform Architect"');

      expect(markup).toContain('aria-label="PDF unavailable for Data Lead"');
      expect(markup).toContain('aria-label="MD unavailable for Data Lead"');
      expect(markup).toContain('aria-label="ZIP unavailable for Data Lead"');
      expect(markup).not.toContain('aria-label="Regenerate CV for Data Lead"');
    });

    it("renders legacy analysis-only partial history without generated CV actions while preserving diagnostics and recovery links", () => {
      const analysisPassed: RunJobItem = {
        ...createMockJob("ana-pass", "Legacy Analysis Role"),
        stage_id: "cv-analysis",
        current_stage_id: "cv-analysis",
        status: "passed",
        result_bucket: "passed",
        experience_evidence_summary: { gaps: [{ requirement: "Missing Kubernetes evidence" }] },
        capabilities: { bookmark: true, rate: true },
      };
      const analysisFailed: RunJobItem = {
        ...createMockJob("ana-fail", "Legacy Failed Role"),
        stage_id: "cv-analysis",
        current_stage_id: "cv-analysis",
        status: "failed",
        result_bucket: "rejected",
        reason_code: "insufficient_evidence",
        capabilities: { bookmark: true, rate: true },
      };

      const markup = renderToStaticMarkup(
        React.createElement(RunDetailPage, {
          runId: "run-legacy-ana",
          onBack: () => {},
          initialRun: {
            ...createMockRun("run-legacy-ana", "failed"),
            default_results_stage: "cv-analysis",
            partial_completion: true,
            status_detail: "Stopped after CV Analysis",
            errors: { code: "ANALYSIS_PARTIAL", message: "Analysis halted before generation" },
            debug_bundle: { status: "available" } as any,
            input: { candidate_profile_id: "prof-legacy" },
            stages: [
              { stage_id: "enrichment", label: "Enrichment", ordinal: 1, status: "succeeded", results_available: true },
              { stage_id: "screening", label: "Screening", ordinal: 2, status: "succeeded", results_available: true },
              { stage_id: "shortlisting", label: "Shortlisting", ordinal: 3, status: "succeeded", results_available: true },
              { stage_id: "ranking", label: "Ranking", ordinal: 4, status: "succeeded", results_available: true },
              { stage_id: "cv-analysis", label: "CV Analysis", ordinal: 5, status: "partial", results_available: true, recomputed_counts: { passed: 1, rejected: 1 } },
            ],
          },
          initialJobs: [analysisPassed, analysisFailed],
        })
      );

      expect(markup).toContain("CV Generation");
      expect(markup).not.toContain('data-stage-id="cv-analysis"');
      expect(markup).not.toContain('data-pipeline-stage="cv-analysis"');
      expect(markup).not.toContain(">CV Analysis<");
      expect(markup).toContain('data-visible-progress="5/5"');
      expect(markup).toContain('data-backend-stages="cv-analysis"');
      expect(markup).toContain('data-total-jobs="2"');
      expect(markup).toContain("2 total · 1 failed · 1 analysis-only");
      expect(markup).toContain("Partial");
      expect(markup).toContain("Analysis halted before generation");
      expect(markup).toContain("1 experience evidence gap");
      expect(markup).toContain("Download Debug Bundle");
      expect(markup).toContain("#/candidate-profile/prof-legacy");

      expect(markup).toContain('aria-label="PDF unavailable for Legacy Analysis Role"');
      expect(markup).toContain('aria-label="MD unavailable for Legacy Analysis Role"');
      expect(markup).toContain('aria-label="ZIP unavailable for Legacy Analysis Role"');
      expect(markup).not.toContain(">Regenerate CV</button>");
      expect(markup).toContain('aria-label="Bookmark Legacy Analysis Role"');
      expect(markup).toContain("Application Interest for Legacy Analysis Role");
    });

    it("renders complete analysis-plus-generation history and partially populated dual-stage history with deduplicated counts", () => {
      const completeDualMarkup = renderToStaticMarkup(
        React.createElement(RunDetailPage, {
          runId: "run-dual-complete",
          onBack: () => {},
          initialRun: {
            ...createMockRun("run-dual-complete", "succeeded"),
            default_results_stage: "cv-analysis",
            input: { candidate_profile_id: "prof-dual" },
            stages: [
              { stage_id: "enrichment", label: "Enrichment", ordinal: 1, status: "succeeded", results_available: true },
              { stage_id: "screening", label: "Screening", ordinal: 2, status: "succeeded", results_available: true },
              { stage_id: "shortlisting", label: "Shortlisting", ordinal: 3, status: "succeeded", results_available: true },
              { stage_id: "ranking", label: "Ranking", ordinal: 4, status: "succeeded", results_available: true },
              { stage_id: "cv-analysis", label: "CV Analysis", ordinal: 5, status: "succeeded", results_available: true },
              { stage_id: "cv-generation", label: "CV Generation", ordinal: 6, status: "succeeded", results_available: true },
            ],
          },
          initialJobs: [
            {
              ...createMockJob("dual-1", "Principal Engineer"),
              stage_id: "cv-generation",
              current_cv_version_id: "v-d1",
              cv_versions_count: 1,
              experience_evidence_summary: { professional_experience: { verified_requirement_ids: ["req-1"] } },
              capabilities: { bookmark: true, rate: true, download_md: true, download_pdf: true, download_zip: true, regenerate_cv: true },
            },
            {
              ...createMockJob("dual-2", "Solutions Architect"),
              stage_id: "cv-generation",
              current_cv_version_id: "v-d2",
              cv_versions_count: 1,
              capabilities: { bookmark: true, rate: true, download_md: true, download_pdf: true, download_zip: true, regenerate_cv: true },
            },
          ],
        })
      );

      expect(completeDualMarkup).toContain("CV Generation");
      expect(completeDualMarkup).not.toContain("CV Analysis");
      expect(completeDualMarkup).toContain('data-visible-progress="5/5"');
      expect(completeDualMarkup).toContain('data-backend-stages="cv-analysis,cv-generation"');
      expect(completeDualMarkup).toContain('data-total-jobs="2"');
      expect(completeDualMarkup).toContain("2 total · 2 accepted");
      expect(completeDualMarkup).toContain("Completed");
      expect(completeDualMarkup).toContain("Professional experience verified");
      expect(completeDualMarkup).toContain("#/candidate-profile/prof-dual");

      // Partially populated dual-stage history with duplicate run_job_ids across stages
      const partialDualJobs: RunJobItem[] = [
        {
          ...createMockJob("p1", "Accepted Dual"),
          stage_id: "cv-analysis",
          current_stage_id: "cv-analysis",
          status: "passed",
        },
        {
          ...createMockJob("p1", "Accepted Dual"),
          stage_id: "cv-generation",
          current_stage_id: "cv-generation",
          current_cv_version_id: "v-p1",
          cv_versions_count: 1,
          capabilities: { bookmark: true, rate: true, download_md: true, download_pdf: true, download_zip: true, regenerate_cv: true },
        },
        {
          ...createMockJob("p2", "Pdf Failed Dual"),
          stage_id: "cv-generation",
          current_stage_id: "cv-generation",
          current_cv_version_id: "v-p2",
          latest_cv_generation_status: "pdf_failed",
          capabilities: { bookmark: true, rate: true, download_md: true, download_pdf: false, download_zip: true, regenerate_cv: true },
        },
        {
          ...createMockJob("p3", "Analysis Failed Dual"),
          stage_id: "cv-analysis",
          current_stage_id: "cv-analysis",
          status: "failed",
          result_bucket: "rejected",
          reason_code: "insufficient_evidence",
          capabilities: { bookmark: true, rate: true },
        },
        {
          ...createMockJob("p4", "Analysis Only Partial"),
          stage_id: "cv-analysis",
          current_stage_id: "cv-analysis",
          status: "passed",
          result_bucket: "passed",
          capabilities: { bookmark: true, rate: true },
        },
        {
          ...createMockJob("p5", "Review Draft Partial"),
          stage_id: "cv-generation",
          current_stage_id: "cv-generation",
          status: "review_required",
          latest_cv_generation_status: "review_required",
          result_bucket: "rejected",
          current_cv_version_id: null,
          cv_versions_count: 1,
          capabilities: { bookmark: true, rate: true, download_md: false, download_pdf: false, download_zip: true, regenerate_cv: false },
        },
      ];

      const partialDualMarkup = renderToStaticMarkup(
        React.createElement(RunDetailPage, {
          runId: "run-dual-partial",
          onBack: () => {},
          initialRun: {
            ...createMockRun("run-dual-partial", "failed"),
            default_results_stage: "cv-generation",
            partial_completion: true,
            status_detail: "Partially populated dual-stage history",
            errors: { code: "PARTIAL_DUAL_STAGE", message: "Some jobs did not complete generation" },
            debug_bundle: { status: "available" } as any,
            input: { candidate_profile_id: "prof-partial" },
            stages: [
              { stage_id: "enrichment", label: "Enrichment", ordinal: 1, status: "succeeded", results_available: true },
              { stage_id: "screening", label: "Screening", ordinal: 2, status: "succeeded", results_available: true },
              { stage_id: "shortlisting", label: "Shortlisting", ordinal: 3, status: "succeeded", results_available: true },
              { stage_id: "ranking", label: "Ranking", ordinal: 4, status: "succeeded", results_available: true },
              { stage_id: "cv-analysis", label: "CV Analysis", ordinal: 5, status: "partial", results_available: true },
              { stage_id: "cv-generation", label: "CV Generation", ordinal: 6, status: "partial", results_available: true },
            ],
          },
          initialJobs: partialDualJobs,
        })
      );

      expect(partialDualMarkup).toContain("CV Generation");
      expect(partialDualMarkup).not.toContain("CV Analysis");
      expect(partialDualMarkup).toContain('data-visible-progress="5/5"');
      expect(partialDualMarkup).toContain('data-backend-stages="cv-analysis,cv-generation"');
      expect(partialDualMarkup).toContain('data-total-jobs="5"');
      expect(partialDualMarkup).toContain("5 total · 1 accepted · 1 PDF unavailable · 1 review required · 1 failed · 1 analysis-only");
      expect(partialDualMarkup).toContain("Partial");
      expect(partialDualMarkup).toContain("Some jobs did not complete generation");
      expect(partialDualMarkup).toContain("Download Debug Bundle");
      expect(partialDualMarkup).toContain("#/candidate-profile/prof-partial");

      expect(partialDualMarkup).toContain('aria-label="PDF download for Accepted Dual"');
      expect(partialDualMarkup).toContain('aria-label="Regenerate CV for Accepted Dual"');
      expect(partialDualMarkup).toContain('aria-label="PDF unavailable for Pdf Failed Dual"');
      expect(partialDualMarkup).toContain('aria-label="MD download for Pdf Failed Dual"');
      expect(partialDualMarkup).toContain('aria-label="ZIP archive for Review Draft Partial"');
      expect(partialDualMarkup).toContain('aria-label="MD unavailable for Review Draft Partial"');
      expect(partialDualMarkup).toContain('aria-label="ZIP unavailable for Analysis Only Partial"');
    });

    it("renders accessible unavailable explanations for review-required jobs with and without a prior accepted version", () => {
      const reviewDraftOnlyJob: RunJobItem = {
        ...createMockJob("job-rr-draft", "Draft Only Role"),
        status: "review_required",
        latest_cv_generation_status: "review_required",
        current_cv_version_id: null,
        cv_versions_count: 1,
        result_bucket: "rejected",
        bookmarked: false,
        rating: 3,
        capabilities: {
          bookmark: true,
          rate: true,
          download_md: false,
          download_pdf: false,
          download_zip: true,
          regenerate_cv: false,
        },
      };
      const reviewAcceptedMdOnlyJob: RunJobItem = {
        ...createMockJob("job-rr-accepted", "Accepted Prior Role"),
        status: "review_required",
        latest_cv_generation_status: "review_required",
        current_cv_version_id: "cv-accepted-1",
        cv_versions_count: 2,
        result_bucket: "passed",
        bookmarked: true,
        rating: 5,
        capabilities: {
          bookmark: true,
          rate: true,
          download_md: true,
          download_pdf: false,
          download_zip: true,
          regenerate_cv: true,
        },
      };

      const markup = renderToStaticMarkup(
        React.createElement(RunDetailPage, {
          runId: "run-rr-ui",
          onBack: () => {},
          initialRun: {
            ...createMockRun("run-rr-ui", "partial"),
            default_results_stage: "cv-generation",
          },
          initialJobs: [reviewDraftOnlyJob, reviewAcceptedMdOnlyJob],
        })
      );

      // Draft-only review_required: MD and PDF disabled with visible & aria-describedby unavailable explanation; ZIP enabled
      expect(markup).toContain('aria-label="MD unavailable for Draft Only Role"');
      expect(markup).toContain('aria-label="PDF unavailable for Draft Only Role"');
      expect(markup).toContain('aria-label="ZIP archive for Draft Only Role"');
      expect(markup).toContain('aria-describedby="cv-unavailable-job-rr-draft"');
      expect(markup).toContain('id="cv-unavailable-job-rr-draft"');
      expect(markup).toContain("MD, PDF unavailable");

      // Prior accepted version review_required: MD and ZIP enabled, only PDF disabled with visible explanation
      expect(markup).toContain('aria-label="MD download for Accepted Prior Role"');
      expect(markup).toContain('aria-label="ZIP archive for Accepted Prior Role"');
      expect(markup).toContain('aria-label="PDF unavailable for Accepted Prior Role"');
      expect(markup).toContain('aria-describedby="cv-unavailable-job-rr-accepted"');
      expect(markup).toContain('id="cv-unavailable-job-rr-accepted"');
      expect(markup).toContain("PDF unavailable");

      // Bookmark and interest controls remain intact
      expect(markup).toContain('aria-label="Bookmark Draft Only Role"');
      expect(markup).toContain('aria-label="Bookmarked — remove Accepted Prior Role"');
      expect(markup).toContain("Application Interest for Draft Only Role");
      expect(markup).toContain("Application Interest for Accepted Prior Role");
    });
  });
});
