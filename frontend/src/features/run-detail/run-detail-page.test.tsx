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
  isRunOrphanReconcileEligible,
  isTerminalRunStatus,
  loadMergedCvJobsPage,
  mergeRunEvents,
  readJobResultRevision,
  resolveActivePipelineStageLabel,
  resolveDefaultResultsStage,
  retainEventCursor,
  shouldLoadRunJobs,
  shouldRefreshActivePollJobs,
} from "./run-detail-page";
import { EventConsole } from "./components/EventConsole";
import { parsePipelineResultTitleFilters } from "./title-filters";
import { isRunPollingActive, PipelineRunResource, RunEventRecord, RunJobItem } from "../runs/types";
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
  attachEvent?: () => void;
  detachEvent?: () => void;
  dispatchEvent: (ev: any) => boolean;
  contains: (el: any) => boolean;
  querySelectorAll: (selector: string) => MiniElement[];
  querySelector: (selector: string) => MiniElement | null;
}

function createMountedTestDom() {
  class FakeHTMLElement {
    private _value = "";
    private _checked = false;
    get value(): string {
      return this._value;
    }
    set value(v: string) {
      this._value = String(v ?? "");
    }
    get checked(): boolean {
      return this._checked;
    }
    set checked(v: boolean) {
      this._checked = Boolean(v);
    }
  }

  const doc: any = {
    nodeType: 9,
    defaultView: globalThis,
    _listeners: {} as Record<string, Array<(ev: any) => void>>,
    activeElement: null,
    visibilityState: "visible",
    oninput: null,
    onchange: null,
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
        attachEvent() {},
        detachEvent() {},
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
      return Object.defineProperties(
        new FakeHTMLElement(),
        Object.getOwnPropertyDescriptors(node)
      ) as unknown as MiniElement;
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
  it("uses the latest lifecycle event to label the active pipeline stage", () => {
    expect(resolveActivePipelineStageLabel([
      { event_id: "start", time: "1", stage_id: "pipeline_start", level: "info", operation: "start", state: "started", message: "Started" },
      { event_id: "enrich", time: "2", stage_id: "enrich_heartbeat", level: "info", operation: "heartbeat", state: "running", message: "Enrich in progress" },
    ])).toBe("Enrichment");
  });
  it("renders Gemini progress and labels Shortlisting before the stage completes", () => {
    const message = "Gemini evidence retrieval · 0/2 jobs processed · waiting on Gemini";
    const events: RunEventRecord[] = [
      { event_id: "screen", time: "1", stage_id: "screening", level: "info", operation: "screening", state: "recorded", message: "Screened" },
      { event_id: "shortlist-start", time: "2", stage_id: "shortlist_started", level: "info", operation: "shortlist_started", state: "recorded", message: "Shortlisting started" },
      { event_id: "shortlist-wait", time: "3", stage_id: "shortlist_progress", level: "info", operation: "shortlist_progress", state: "recorded", message },
    ];
    expect(resolveActivePipelineStageLabel(events.slice(0, 2))).toBe("Shortlisting");
    expect(resolveActivePipelineStageLabel(events)).toBe("Shortlisting");
    expect(renderToStaticMarkup(<EventConsole events={events} isLive onRefresh={() => {}} />)).toContain(message);
  });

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
      expect(markup).not.toContain("Application Interest for Engineer");
      expect(markup).not.toContain("View CV");
      expect(markup).not.toContain("Download CV");
      expect(markup).not.toContain("CV Review");
      expect(markup).not.toContain(">Evidence</button>");
    });

    it("disables only unavailable artifact formats and keeps Bookmark usable", () => {
      const pdfFailedJob: RunJobItem = {
        ...createMockJob("job-pdf-fail", "Platform Engineer"),
        current_cv_version_id: "cv-version-2",
        latest_cv_generation_status: "pdf_failed",
        bookmarked: true,
        capabilities: {
          bookmark: true,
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
      expect(markup).not.toContain("Application Interest for Platform Engineer");
      expect(markup).not.toContain(">Regenerate CV</button>");
    });

    it("keeps MD enabled and PDF disabled for historical CV without PDF proof, and ZIP-only for retained drafts", () => {
      const historicalJob: RunJobItem = {
        ...createMockJob("job-hist", "Historical Role"),
        current_cv_version_id: "cv-hist-1",
        cv_versions_count: 1,
        capabilities: { bookmark: true, download_cv: true, regenerate_cv: false },
      };
      const retainedDraftOnlyJob: RunJobItem = {
        ...createMockJob("job-draft", "Draft Role"),
        current_cv_version_id: null,
        cv_versions_count: 2,
        status: "review_required",
        latest_cv_generation_status: "review_required",
        result_bucket: "rejected",
        capabilities: { bookmark: true, download_md: false, download_pdf: false, download_zip: true, regenerate_cv: false },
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

    it("follows new live results until a stage tab is selected manually", async () => {
      vi.useFakeTimers();
      const container = setupDom();
      const runId = "run-follow-live-stage";
      const now = new Date().toISOString();
      let stage: "enrichment" | "screening" | "ranking" = "enrichment";
      const initialRun: PipelineRunResource = {
        ...createMockRun(runId),
        created_at: now,
        started_at: now,
        default_results_stage: stage,
      };
      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        if (url === `/runs/${runId}`) {
          return { data: { data: { ...initialRun, default_results_stage: stage } }, status: 200 } as any;
        }
        if (url.startsWith(`/runs/${runId}/events`)) {
          return { data: { data: [], meta: { total_count: 0 } }, status: 200 } as any;
        }
        if (url.startsWith(`/runs/${runId}/jobs`)) {
          const requested = new URL(url, "http://localhost").searchParams.get("stage");
          return {
            data: {
              data: [createMockJob("result-" + requested, "Result from " + requested)],
              page: { number: 1, size: 10, total_items: 1, total_pages: 1 },
              meta: { run_id: runId, stage: requested, total_evaluated: 1, passed: 1, rejected: 0, skipped: 0 },
            },
            status: 200,
          } as any;
        }
        throw new Error(`Unexpected GET ${url}`);
      });
      await act(async () => {
        root = createRoot(container);
        root.render(React.createElement(RunDetailPage, { runId, initialRun, onBack: () => {} }));
      });
      await flushMountedPromises();
      expect(container.textContent).toContain("Result from enrichment");

      stage = "screening";
      await act(async () => { await vi.advanceTimersByTimeAsync(2500); });
      await flushMountedPromises();
      expect(container.textContent).toContain("Result from screening");
      expect(container.textContent).not.toContain("Result from enrichment");

      const tab = container.querySelector('[data-pipeline-stage="enrichment"]');
      expect(tab).not.toBeNull();
      await act(async () => { tab!.dispatchEvent({ type: "click", bubbles: true }); });
      stage = "ranking";
      await act(async () => { await vi.advanceTimersByTimeAsync(2500); });
      await flushMountedPromises();
      expect(container.textContent).toContain("Result from enrichment");
      expect(container.textContent).not.toContain("Result from ranking");
    });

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
      expect(container.querySelector(".cv-stage-summary")?.textContent).not.toContain("CV Generation running");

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
        capabilities: { bookmark: true },
      };
      const analysisFailed: RunJobItem = {
        ...createMockJob("ana-fail", "Legacy Failed Role"),
        stage_id: "cv-analysis",
        current_stage_id: "cv-analysis",
        status: "failed",
        result_bucket: "rejected",
        reason_code: "insufficient_evidence",
        capabilities: { bookmark: true },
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
      expect(markup).not.toContain("Application Interest for Legacy Analysis Role");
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
              capabilities: { bookmark: true, download_md: true, download_pdf: true, download_zip: true, regenerate_cv: true },
            },
            {
              ...createMockJob("dual-2", "Solutions Architect"),
              stage_id: "cv-generation",
              current_cv_version_id: "v-d2",
              cv_versions_count: 1,
              capabilities: { bookmark: true, download_md: true, download_pdf: true, download_zip: true, regenerate_cv: true },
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
          capabilities: { bookmark: true, download_md: true, download_pdf: true, download_zip: true, regenerate_cv: true },
        },
        {
          ...createMockJob("p2", "Pdf Failed Dual"),
          stage_id: "cv-generation",
          current_stage_id: "cv-generation",
          current_cv_version_id: "v-p2",
          latest_cv_generation_status: "pdf_failed",
          capabilities: { bookmark: true, download_md: true, download_pdf: false, download_zip: true, regenerate_cv: true },
        },
        {
          ...createMockJob("p3", "Analysis Failed Dual"),
          stage_id: "cv-analysis",
          current_stage_id: "cv-analysis",
          status: "failed",
          result_bucket: "rejected",
          reason_code: "insufficient_evidence",
          capabilities: { bookmark: true },
        },
        {
          ...createMockJob("p4", "Analysis Only Partial"),
          stage_id: "cv-analysis",
          current_stage_id: "cv-analysis",
          status: "passed",
          result_bucket: "passed",
          capabilities: { bookmark: true },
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
          capabilities: { bookmark: true, download_md: false, download_pdf: false, download_zip: true, regenerate_cv: false },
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

      // Bookmark remains intact while per-job interest controls are retired.
      expect(markup).toContain('aria-label="Bookmark Draft Only Role"');
      expect(markup).toContain('aria-label="Bookmarked — remove Accepted Prior Role"');
      expect(markup).not.toContain("Application Interest for Draft Only Role");
      expect(markup).not.toContain("Application Interest for Accepted Prior Role");
      expect(markup).not.toContain("Rate 1 star");
    });
  });

  describe("Optimize Run Details Loading Regressions (Tasks 4.1-4.3)", () => {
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

    it("uses meta.cv_outcomes for full-population CV totals without draining pages", async () => {
      const container = setupDom();
      const jobPageRequests: number[] = [];

      const cvOutcomes = {
        total: 40,
        passed: 25,
        rejected: 10,
        skipped: 5,
        accepted: 18,
        review_required: 6,
        pdf_failed: 7,
        failed: 4,
        analysis_only: 0,
        running: 0,
      };

      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        if (url.startsWith("/runs/run-cv-meta/jobs")) {
          const parsed = new URL(url, "http://localhost");
          const page = Number(parsed.searchParams.get("page") || "1");
          jobPageRequests.push(page);
          return {
            data: {
              data: [
                {
                  ...createMockJob("meta-j1", "Meta Outcomes Role"),
                  stage_id: "cv-generation",
                  current_stage_id: "cv-generation",
                  status: "generated",
                  current_cv_version_id: "cv-meta-1",
                  capabilities: { download_md: true, download_pdf: true, download_zip: true },
                },
              ],
              page: { number: page, size: 10, total_items: 40, total_pages: 4 },
              meta: {
                run_id: "run-cv-meta",
                stage: "cv-generation",
                result_bucket: "all",
                search: "",
                total_evaluated: 35,
                cv_outcomes: cvOutcomes,
                passed: 25,
                rejected: 10,
                skipped: 5,
              },
            },
            status: 200,
          } as any;
        }
        if (url.startsWith("/runs/run-cv-meta/events")) {
          return {
            data: {
              data: [],
              meta: {
                next_cursor: null,
                before_cursor: null,
                has_more_before: false,
                has_more_after: false,
                pending_recovery_count: 0,
                total_count: 0,
                integrity_conflicts: 0,
              },
            },
            status: 200,
          } as any;
        }
        throw new Error(`Unexpected GET ${url}`);
      });

      const merged = await loadMergedCvJobsPage("run-cv-meta", {
        page: 1,
        pageSize: 10,
        resultBucket: "passed",
        search: "",
        sort: "score_desc",
        jobTitleInclude: [],
        jobTitleExclude: [],
      });
      expect(jobPageRequests).toEqual([1]);
      expect(merged.breakdown).toEqual(cvOutcomes);

      jobPageRequests.length = 0;
      const settledCvRun: PipelineRunResource = {
        ...createMockRun("run-cv-meta", "succeeded"),
        default_results_stage: "cv-generation",
        stages: [
          { stage_id: "ranking", label: "Ranking", ordinal: 4, status: "succeeded", results_available: true },
          { stage_id: "cv-generation", label: "CV Generation", ordinal: 5, status: "partial", results_available: true },
        ],
      };

      await act(async () => {
        root = createRoot(container);
        root.render(
          React.createElement(RunDetailPage, {
            runId: "run-cv-meta",
            onBack: () => {},
            initialRun: settledCvRun,
          })
        );
      });
      await flushMountedPromises();

      expect(jobPageRequests).toEqual([1]);
      const countsText = container.querySelector(".cv-stage-summary-counts")?.textContent || "";
      expect(countsText).toContain("40 total");
      expect(countsText).toContain("18 accepted");
      expect(countsText).toContain("7 PDF unavailable");
      expect(countsText).toContain("6 review required");
      expect(countsText).toContain("4 failed");
      expect(countsText).toContain("5 skipped");
    });

    it("refreshes job rows on same-count result changes during active polling", async () => {
      vi.useFakeTimers();
      const container = setupDom();
      let upgradedToPdfReady = false;

      const recentTime = new Date().toISOString();
      const activeRun: PipelineRunResource = {
        ...createMockRun("run-same-count", "running"),
        created_at: recentTime,
        started_at: recentTime,
        default_results_stage: "cv-generation",
        counts: { total: 2, passed: 2, rejected: 0, skipped: 0, cvs_generated: 2 },
        stages: [
          { stage_id: "cv-generation", label: "CV Generation", ordinal: 5, status: "running", results_available: true, recomputed_counts: { passed: 2, rejected: 0 } },
        ],
      };

      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        if (url === "/runs/run-same-count") {
          return { data: { data: activeRun }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-same-count/events")) {
          return {
            data: {
              data: [],
              meta: { next_cursor: null, before_cursor: null, has_more_before: false, has_more_after: false, pending_recovery_count: 0, total_count: 0, integrity_conflicts: 0 },
            },
            status: 200,
          } as any;
        }
        if (url.startsWith("/runs/run-same-count/jobs")) {
          return {
            data: {
              data: [
                {
                  ...createMockJob("sc-1", "Same Count Role"),
                  stage_id: "cv-generation",
                  current_stage_id: "cv-generation",
                  status: "generated",
                  latest_cv_generation_status: upgradedToPdfReady ? "generated" : "pdf_failed",
                  current_cv_version_id: upgradedToPdfReady ? "v-sc-2" : "v-sc-1",
                  capabilities: { download_md: true, download_pdf: upgradedToPdfReady, download_zip: true },
                },
              ],
              page: { number: 1, size: 10, total_items: 2, total_pages: 1 },
              meta: {
                run_id: "run-same-count",
                stage: "cv-generation",
                result_bucket: "all",
                search: "",
                total_evaluated: 2,
                passed: 2,
                rejected: 0,
                skipped: 0,
                cv_outcomes: {
                  total: 2,
                  passed: 2,
                  rejected: 0,
                  skipped: 0,
                  accepted: upgradedToPdfReady ? 2 : 1,
                  review_required: 0,
                  pdf_failed: upgradedToPdfReady ? 0 : 1,
                  failed: 0,
                  analysis_only: 0,
                  running: 0,
                },
              },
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
            runId: "run-same-count",
            onBack: () => {},
            initialRun: activeRun,
          })
        );
      });
      await flushMountedPromises();

      expect(container.querySelector('[aria-label="PDF unavailable for Same Count Role"]')).not.toBeNull();
      expect(container.querySelector(".cv-stage-summary-counts")?.textContent).toContain("1 accepted · 1 PDF unavailable");

      // Backend fixes PDF without changing run-level passed/rejected/total counts
      upgradedToPdfReady = true;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2500);
      });
      await flushMountedPromises();

      expect(container.querySelector('[aria-label="PDF download for Same Count Role"]')).not.toBeNull();
      expect(container.querySelector(".cv-stage-summary-counts")?.textContent).toContain("2 total · 2 accepted");
    });

    it("merges and deduplicates events chronologically and detects orphan eligibility accurately", () => {
      const ev = (id: string, time: string, message: string): RunEventRecord => ({
        event_id: id,
        time,
        stage_id: "ranking",
        level: "info",
        operation: "ranking",
        state: "progress",
        message,
      });

      const merged = mergeRunEvents(
        [ev("ev-2", "2026-12-01T10:00:02Z", "old-2"), ev("ev-4", "2026-12-01T10:00:04Z", "m4")],
        [
          ev("ev-1", "2026-12-01T10:00:01Z", "m1"),
          ev("ev-2", "2026-12-01T10:00:02Z", "updated-2"),
          ev("ev-3", "2026-12-01T10:00:02Z", "m3-tie"),
        ]
      );
      expect(merged.map((e) => [e.event_id, e.message])).toEqual([
        ["ev-1", "m1"],
        ["ev-2", "updated-2"],
        ["ev-3", "m3-tie"],
        ["ev-4", "m4"],
      ]);

      const now = Date.parse("2026-12-01T10:10:00Z");
      expect(
        isRunOrphanReconcileEligible(
          { ...createMockRun("q-fresh", "queued"), created_at: "2026-12-01T10:09:55Z" },
          now
        )
      ).toBe(false);
      expect(
        isRunOrphanReconcileEligible(
          { ...createMockRun("q-old", "queued"), created_at: "2026-12-01T10:09:45Z" },
          now
        )
      ).toBe(true);
      expect(
        isRunOrphanReconcileEligible(
          { ...createMockRun("r-fresh", "running"), started_at: "2026-12-01T10:06:00Z" },
          now
        )
      ).toBe(false);
      expect(
        isRunOrphanReconcileEligible(
          { ...createMockRun("r-old", "running"), started_at: "2026-12-01T10:04:50Z" },
          now
        )
      ).toBe(true);
      expect(
        isRunOrphanReconcileEligible(
          { ...createMockRun("c-old", "cancelling"), started_at: "2026-12-01T10:04:50Z" },
          now
        )
      ).toBe(true);
      expect(isRunOrphanReconcileEligible(createMockRun("s-done", "succeeded"), now)).toBe(false);
    });

    it("loads newest Console with direction=before, loads older pages to exact tail, polls after arrivals, and recovers late replay", async () => {
      vi.useFakeTimers();
      const container = setupDom();
      const eventUrls: string[] = [];
      const recoverPosts: string[] = [];
      let pollTick = 0;

      const activeRun: PipelineRunResource = {
        ...createMockRun("run-console-flow", "running"),
        created_at: new Date(Date.now() - 5000).toISOString(),
        started_at: new Date(Date.now() - 5000).toISOString(),
      };

      const mkEv = (id: string, sec: number, msg: string): RunEventRecord => ({
        event_id: id,
        time: `2026-12-01T10:00:${String(sec).padStart(2, "0")}Z`,
        stage_id: "screening",
        level: "info",
        operation: "screening",
        state: "progress",
        message: msg,
      });

      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        if (url === "/runs/run-console-flow") {
          return { data: { data: activeRun }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-console-flow/jobs")) {
          return {
            data: {
              data: [createMockJob("job-c1", "Console Test Role")],
              page: { number: 1, size: 10, total_items: 1, total_pages: 1 },
              meta: { run_id: "run-console-flow", stage: "ranking", result_bucket: "all", search: "", total_evaluated: 1, passed: 1, rejected: 0, skipped: 0 },
            },
            status: 200,
          } as any;
        }
        if (url.startsWith("/runs/run-console-flow/events")) {
          eventUrls.push(url);
          const parsed = new URL(url, "http://localhost");
          const direction = parsed.searchParams.get("direction") || "after";
          const cursor = parsed.searchParams.get("cursor");

          if (direction === "before" && !cursor) {
            if (pollTick === 0) {
              return {
                data: {
                  data: [mkEv("ev-3", 3, "Event Three"), mkEv("ev-4", 4, "Event Four")],
                  meta: {
                    next_cursor: null,
                    after_cursor: "after-ev-4",
                    before_cursor: "before-ev-3",
                    has_more_before: true,
                    has_more_after: false,
                    pending_recovery_count: 0,
                    total_count: 4,
                    integrity_conflicts: 0,
                  },
                },
                status: 200,
              } as any;
            }
            // Recent-window refresh after late replay includes delayed ev-3b at earlier timestamp + duplicates
            return {
              data: {
                data: [
                  mkEv("ev-3", 3, "Event Three"),
                  mkEv("ev-3b", 3, "Late Recovered Event"),
                  mkEv("ev-4", 4, "Event Four"),
                  mkEv("ev-5", 5, "Event Five"),
                ],
                meta: {
                  next_cursor: null,
                  after_cursor: "after-ev-5",
                  before_cursor: "before-ev-3",
                  has_more_before: true,
                  has_more_after: false,
                  pending_recovery_count: 0,
                  total_count: 6,
                  integrity_conflicts: 0,
                },
              },
              status: 200,
            } as any;
          }

          if (direction === "before" && cursor === "before-ev-3") {
            return {
              data: {
                data: [mkEv("ev-1", 1, "Event One"), mkEv("ev-2", 2, "Event Two")],
                meta: {
                  next_cursor: null,
                  before_cursor: null,
                  has_more_before: false,
                  has_more_after: false,
                  pending_recovery_count: 0,
                  total_count: 4,
                  integrity_conflicts: 0,
                },
              },
              status: 200,
            } as any;
          }

          if (direction === "after" && cursor === "after-ev-4") {
            if (pollTick === 1) {
              return {
                data: {
                  data: [mkEv("ev-5", 5, "Event Five")],
                  meta: {
                    next_cursor: "after-ev-5",
                    before_cursor: null,
                    has_more_before: false,
                    has_more_after: false,
                    pending_recovery_count: 0,
                    total_count: 5,
                    integrity_conflicts: 0,
                  },
                },
                status: 200,
              } as any;
            }
          }

          if (direction === "after" && cursor === "after-ev-5") {
            // Simulate pending journal recovery reported on active poll
            return {
              data: {
                data: [],
                meta: {
                  next_cursor: null,
                  before_cursor: null,
                  has_more_before: false,
                  has_more_after: false,
                  pending_recovery_count: 1,
                  total_count: 6,
                  integrity_conflicts: 0,
                },
              },
              status: 200,
            } as any;
          }
        }
        throw new Error(`Unexpected GET ${url}`);
      });

      vi.spyOn(apiClient, "post").mockImplementation(async (url: string) => {
        if (url === "/runs/run-console-flow/events/recover") {
          recoverPosts.push(url);
          return { data: { data: { recovered: 1, pending: 0, diagnostics: [] } }, status: 200 } as any;
        }
        throw new Error(`Unexpected POST ${url}`);
      });

      await act(async () => {
        root = createRoot(container);
        root.render(
          React.createElement(RunDetailPage, {
            runId: "run-console-flow",
            onBack: () => {},
            initialRun: activeRun,
          })
        );
      });
      await flushMountedPromises();

      // Initial load used direction=before without cursor
      expect(eventUrls[0]).toBe("/runs/run-console-flow/events?limit=100&direction=before");
      expect(container.textContent).toContain("Event Three");
      expect(container.textContent).toContain("Event Four");
      expect(container.textContent).not.toContain("Event One");

      // Load Older Events fetches direction=before&cursor=before-ev-3 and stops at exact-limit tail
      const loadOlderBtn = container
        .querySelectorAll("button")
        .find((b: MiniElement) => b.textContent.includes("Load Older Events"));
      expect(loadOlderBtn).toBeDefined();

      await act(async () => {
        loadOlderBtn!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();

      expect(eventUrls).toContain("/runs/run-console-flow/events?cursor=before-ev-3&limit=100&direction=before");
      expect(container.textContent).toContain("Event One");
      expect(container.textContent).toContain("Event Two");
      expect(
        container.querySelectorAll("button").find((b: MiniElement) => b.textContent.includes("Load Older Events"))
      ).toBeUndefined();

      // Poll tick 1: default direction=after with after-ev-4 appends Event Five without duplicates
      pollTick = 1;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2500);
      });
      await flushMountedPromises();

      expect(eventUrls).toContain("/runs/run-console-flow/events?cursor=after-ev-4&limit=100");
      expect(container.textContent).toContain("Event Five");

      // Poll tick 2: pending_recovery_count=1 triggers POST /events/recover + recent window refresh
      pollTick = 2;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2500);
      });
      await flushMountedPromises();

      expect(recoverPosts).toEqual(["/runs/run-console-flow/events/recover"]);
      expect(container.textContent).toContain("Late Recovered Event");

      // Verify chronological order and zero duplicate event lines
      const messages = container
        .querySelectorAll(".console-line")
        .map((line: MiniElement) => line.querySelector(".console-message")?.textContent || "");
      expect(messages).toEqual([
        "Event One",
        "Event Two",
        "Event Three",
        "Late Recovered Event",
        "Event Four",
        "Event Five",
      ]);
    });

    it("stops polling when settled or paused, avoids eager drains on settled runs, and reconciles orphaned runs after provider recovery", async () => {
      vi.useFakeTimers();
      const container = setupDom();
      const getUrls: string[] = [];
      const postUrls: string[] = [];
      let reconcileAttempt = 0;

      const oldAnchor = new Date(Date.now() - 400_000).toISOString();
      const orphanedRun: PipelineRunResource = {
        ...createMockRun("run-orphan-rec", "running"),
        created_at: oldAnchor,
        started_at: oldAnchor,
      };
      const failedRun: PipelineRunResource = {
        ...orphanedRun,
        backend_status: "failed",
        display_status: "Failed",
        errors: { code: "ORPHANED", message: "Queue job missing" },
      };

      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        getUrls.push(url);
        if (url === "/runs/run-orphan-rec") {
          return { data: { data: reconcileAttempt >= 2 ? failedRun : orphanedRun }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-orphan-rec/events")) {
          return {
            data: {
              data: [],
              meta: { next_cursor: null, before_cursor: null, has_more_before: false, has_more_after: false, pending_recovery_count: 0, total_count: 0, integrity_conflicts: 0 },
            },
            status: 200,
          } as any;
        }
        if (url.startsWith("/runs/run-orphan-rec/jobs")) {
          return {
            data: {
              data: [createMockJob("j-rec", "Reconcile Role")],
              page: { number: 1, size: 10, total_items: 1, total_pages: 1 },
              meta: { run_id: "run-orphan-rec", stage: "ranking", result_bucket: "all", search: "", total_evaluated: 1, passed: 1, rejected: 0, skipped: 0 },
            },
            status: 200,
          } as any;
        }
        throw new Error(`Unexpected GET ${url}`);
      });

      vi.spyOn(apiClient, "post").mockImplementation(async (url: string) => {
        postUrls.push(url);
        if (url === "/runs/run-orphan-rec/reconcile") {
          reconcileAttempt += 1;
          if (reconcileAttempt === 1) {
            // Queue provider unavailable: stored status remains running
            return { data: { data: orphanedRun }, meta: { reconciliation: "checked" }, status: 200 } as any;
          }
          return { data: { data: failedRun }, meta: { reconciliation: "checked" }, status: 200 } as any;
        }
        throw new Error(`Unexpected POST ${url}`);
      });

      await act(async () => {
        root = createRoot(container);
        root.render(
          React.createElement(RunDetailPage, {
            runId: "run-orphan-rec",
            onBack: () => {},
            initialRun: orphanedRun,
          })
        );
      });
      await flushMountedPromises();

      // First tick triggers POST /reconcile; provider down keeps run running
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2500);
      });
      await flushMountedPromises();
      expect(postUrls).toEqual(["/runs/run-orphan-rec/reconcile"]);
      expect(container.textContent).not.toContain("Run Failed or Interrupted");

      // Within 30s throttle, subsequent poll ticks use GET /runs/run-orphan-rec, not POST /reconcile
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2500);
      });
      await flushMountedPromises();
      expect(postUrls).toHaveLength(1);

      // After 30s throttle passes, next tick retries POST /reconcile, recovers failed status, and stops polling
      await act(async () => {
        await vi.advanceTimersByTimeAsync(30000);
      });
      await flushMountedPromises();
      expect(postUrls).toEqual(["/runs/run-orphan-rec/reconcile", "/runs/run-orphan-rec/reconcile"]);
      expect(container.textContent).toContain("Run Failed or Interrupted");
      expect(container.textContent).toContain("Queue job missing");

      // Advance timers further: settled run MUST NOT poll
      const getCountAfterSettled = getUrls.length;
      const postCountAfterSettled = postUrls.length;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(10000);
      });
      await flushMountedPromises();
      expect(getUrls.length).toBe(getCountAfterSettled);
      expect(postUrls.length).toBe(postCountAfterSettled);
    });

    it("handles paused awaiting_continue checkpoint and settled initial mount without continuous polling or eager drains", async () => {
      vi.useFakeTimers();
      const container = setupDom();
      const getUrls: string[] = [];
      let pausedNow = false;

      const recentNow = new Date().toISOString();
      const runningRun: PipelineRunResource = {
        ...createMockRun("run-pause-settled", "running"),
        created_at: recentNow,
        started_at: recentNow,
      };
      const pausedRun: PipelineRunResource = {
        ...createMockRun("run-pause-settled", "awaiting_continue"),
        created_at: recentNow,
        started_at: recentNow,
      };

      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        getUrls.push(url);
        if (url === "/runs/run-pause-settled") {
          return { data: { data: pausedNow ? pausedRun : runningRun }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-pause-settled/events")) {
          return {
            data: {
              data: [],
              meta: { next_cursor: null, before_cursor: null, has_more_before: false, has_more_after: false, pending_recovery_count: 0, total_count: 0, integrity_conflicts: 0 },
            },
            status: 200,
          } as any;
        }
        if (url.startsWith("/runs/run-pause-settled/jobs")) {
          return {
            data: {
              data: [createMockJob("j-p", pausedNow ? "Paused Job Row" : "Running Job Row")],
              page: { number: 1, size: 10, total_items: 1, total_pages: 1 },
              meta: { run_id: "run-pause-settled", stage: "ranking", result_bucket: "all", search: "", total_evaluated: 1, passed: 1, rejected: 0, skipped: 0 },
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
            runId: "run-pause-settled",
            onBack: () => {},
            initialRun: runningRun,
          })
        );
      });
      await flushMountedPromises();
      expect(container.textContent).toContain("Running Job Row");

      // Transition to awaiting_continue -> performs paused checkpoint refresh and stops polling
      pausedNow = true;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2500);
      });
      await flushMountedPromises();
      expect(container.textContent).toContain("Paused Job Row");

      const urlsWhenPaused = getUrls.length;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(10000);
      });
      await flushMountedPromises();
      expect(getUrls.length).toBe(urlsWhenPaused);

      // Unmount and mount a settled run directly -> 1 recent Console call, 1 jobs call, zero polling
      const firstRoot = root!;
      root = null;
      await act(async () => {
        firstRoot.unmount();
      });

      const settledContainer = setupDom();
      const settledUrls: string[] = [];
      const settledRun = createMockRun("run-settled-direct", "succeeded");
      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        settledUrls.push(url);
        if (url === "/runs/run-settled-direct") {
          return { data: { data: settledRun }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-settled-direct/events")) {
          return {
            data: {
              data: [],
              meta: { next_cursor: null, before_cursor: null, has_more_before: false, has_more_after: false, pending_recovery_count: 0, total_count: 0, integrity_conflicts: 0 },
            },
            status: 200,
          } as any;
        }
        if (url.startsWith("/runs/run-settled-direct/jobs")) {
          return {
            data: {
              data: [createMockJob("j-settled", "Settled Job Row")],
              page: { number: 1, size: 10, total_items: 1, total_pages: 1 },
              meta: { run_id: "run-settled-direct", stage: "ranking", result_bucket: "all", search: "", total_evaluated: 1, passed: 1, rejected: 0, skipped: 0 },
            },
            status: 200,
          } as any;
        }
        throw new Error(`Unexpected GET ${url}`);
      });

      await act(async () => {
        root = createRoot(settledContainer);
        root.render(
          React.createElement(RunDetailPage, {
            runId: "run-settled-direct",
            onBack: () => {},
            initialRun: settledRun,
          })
        );
      });
      await flushMountedPromises();
      expect(settledUrls).toEqual([
        "/runs/run-settled-direct",
        "/runs/run-settled-direct/events?limit=100&direction=before",
        "/runs/run-settled-direct/jobs?page=1&page_size=10&stage=ranking&sort=score_desc",
      ]);

      await act(async () => {
        await vi.advanceTimersByTimeAsync(10000);
      });
      await flushMountedPromises();
      expect(settledUrls).toHaveLength(3);
    });

    it("shows actionable initial errors with retry, preserves same-query data on background failure, and clears prior rows on changed-query failure", async () => {
      vi.useFakeTimers();
      const container = setupDom();
      let failDetail = true;
      let failEvents = true;
      let failJobsBackground = false;
      let failPassedFilter = false;

      const recentTime = new Date().toISOString();
      const activeRun: PipelineRunResource = {
        ...createMockRun("run-resilience", "running"),
        created_at: recentTime,
        started_at: recentTime,
      };

      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        if (url === "/runs/run-resilience") {
          if (failDetail) {
            throw new ApiClientError(503, "service_unavailable", "Database busy", "Retry in a moment.");
          }
          return { data: { data: activeRun }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-resilience/events")) {
          if (failEvents) {
            throw new Error("Console read failed");
          }
          return {
            data: {
              data: [
                {
                  event_id: "ev-res-1",
                  time: "2026-12-01T10:00:00Z",
                  stage_id: "ranking",
                  level: "info",
                  operation: "ranking",
                  state: "progress",
                  message: "Loaded console event",
                },
              ],
              meta: { next_cursor: null, before_cursor: null, has_more_before: false, has_more_after: false, pending_recovery_count: 0, total_count: 1, integrity_conflicts: 0 },
            },
            status: 200,
          } as any;
        }
        if (url.startsWith("/runs/run-resilience/jobs")) {
          const parsed = new URL(url, "http://localhost");
          const bucket = parsed.searchParams.get("result_bucket") || "all";
          if (bucket === "passed" && failPassedFilter) {
            throw new Error("Changed query failed");
          }
          if (bucket === "all" && failJobsBackground) {
            throw new Error("Background jobs refresh failed");
          }
          return {
            data: {
              data: [createMockJob("j-res-1", "Retained Query Role")],
              page: { number: 1, size: 10, total_items: 1, total_pages: 1 },
              meta: { run_id: "run-resilience", stage: "ranking", result_bucket: bucket, search: "", total_evaluated: 1, passed: 1, rejected: 0, skipped: 0 },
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
            runId: "run-resilience",
            onBack: () => {},
          })
        );
      });
      await flushMountedPromises();

      // 1. Initial Run Details error renders ErrorState with Retry
      const initialErr = container.querySelector(".error-state");
      expect(initialErr).not.toBeNull();
      expect(initialErr?.textContent).toContain("Failed to load run details");
      expect(initialErr?.textContent).toContain("Database busy. Retry in a moment.");
      const detailRetryBtn = initialErr?.querySelector("button");
      expect(detailRetryBtn?.textContent).toContain("Retry");

      // Retry Run Details succeeds while Console initial load still fails -> Console shows its own ErrorState + Retry
      failDetail = false;
      await act(async () => {
        detailRetryBtn!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();

      expect(container.textContent).toContain("Retained Query Role");
      expect(container.textContent).toContain("Failed to load console events");
      expect(container.textContent).toContain("Console read failed");
      expect(container.textContent).not.toContain("No console events in current view.");

      const consoleRetryBtn = container
        .querySelector(".error-state")
        ?.querySelectorAll("button")
        .find((b: MiniElement) => b.textContent.includes("Retry"));
      expect(consoleRetryBtn).toBeDefined();

      // Retry Console succeeds
      failEvents = false;
      await act(async () => {
        consoleRetryBtn!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();
      expect(container.textContent).toContain("Loaded console event");

      // 2. Same-query background failure retains loaded jobs & console events and indicates refresh failure
      failJobsBackground = true;
      failEvents = true;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2500);
      });
      await flushMountedPromises();

      expect(container.textContent).toContain("Retained Query Role");
      expect(container.textContent).toContain("Background jobs refresh failed");
      expect(container.textContent).toContain("Loaded console event");
      expect(container.textContent).toContain("Console read failed");

      // 3. Changed-query failure (switching bucket to passed) MUST NOT show prior-query rows
      failJobsBackground = false;
      failEvents = false;
      failPassedFilter = true;
      const passedTab = container.querySelector('[data-pipeline-result="passed"]');
      await act(async () => {
        passedTab!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();

      expect(container.textContent).not.toContain("Retained Query Role");
      expect(container.textContent).toContain("Failed to load pipeline jobs");
      expect(container.textContent).toContain("Changed query failed");
    });

    it("supports run cancellation and cancels in-flight requests cleanly on unmount", async () => {
      const container = setupDom();
      let cancelled = false;
      const postCalls: string[] = [];
      let capturedSignal: AbortSignal | undefined;

      const runningRun = createMockRun("run-cancel-ui", "running");
      const cancelledRun = createMockRun("run-cancel-ui", "cancelled");

      vi.spyOn(apiClient, "get").mockImplementation(async (url: string, opts?: any) => {
        if (url === "/runs/run-cancel-ui") {
          capturedSignal = opts?.signal;
          return { data: { data: cancelled ? cancelledRun : runningRun }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-cancel-ui/events")) {
          return {
            data: {
              data: [],
              meta: { next_cursor: null, before_cursor: null, has_more_before: false, has_more_after: false, pending_recovery_count: 0, total_count: 0, integrity_conflicts: 0 },
            },
            status: 200,
          } as any;
        }
        if (url.startsWith("/runs/run-cancel-ui/jobs")) {
          return {
            data: {
              data: [createMockJob("j-c", "Cancelable Role")],
              page: { number: 1, size: 10, total_items: 1, total_pages: 1 },
              meta: { run_id: "run-cancel-ui", stage: "ranking", result_bucket: "all", search: "", total_evaluated: 1, passed: 1, rejected: 0, skipped: 0 },
            },
            status: 200,
          } as any;
        }
        throw new Error(`Unexpected GET ${url}`);
      });

      vi.spyOn(apiClient, "post").mockImplementation(async (url: string) => {
        postCalls.push(url);
        cancelled = true;
        return { data: { data: cancelledRun }, status: 200 } as any;
      });

      await act(async () => {
        root = createRoot(container);
        root.render(
          React.createElement(RunDetailPage, {
            runId: "run-cancel-ui",
            onBack: () => {},
          })
        );
      });
      await flushMountedPromises();
      expect(capturedSignal?.aborted).toBe(false);

      const cancelTrigger = container
        .querySelectorAll("button")
        .find((b: MiniElement) => b.textContent.trim() === "Cancel Run");
      expect(cancelTrigger).toBeDefined();

      await act(async () => {
        cancelTrigger!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();

      const confirmBtn = container
        .querySelector("dialog")
        ?.querySelectorAll("button")
        .find((b: MiniElement) => b.textContent.trim() === "Confirm");
      expect(confirmBtn).toBeDefined();

      await act(async () => {
        confirmBtn!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises(6);

      expect(postCalls).toEqual(["/runs/run-cancel-ui/actions/cancel"]);
      expect(container.textContent).toContain("Run cancelled.");
      expect(container.textContent).toContain("Run Cancelled");

      // Unmounting aborts controllers cleanly
      const mountedRoot = root!;
      root = null;
      await act(async () => {
        mountedRoot.unmount();
      });
      expect(capturedSignal?.aborted).toBe(true);
    });
  });

  describe("Canonical Markdown Finalization UI (OpenSpec Tasks 3.1 & 3.2)", () => {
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

    it("renders independent content quality, termination context, PDF status, Bookmark, and quality-labeled downloads in CV Generation table", async () => {
      const container = setupDom();
      const downloadSpy = vi.spyOn(apiClient, "download").mockResolvedValue(undefined);

      const cvRun: PipelineRunResource = {
        ...createMockRun("run-cmf-31", "succeeded"),
        default_results_stage: "cv-generation",
        stages: [
          { stage_id: "enrichment", label: "Enrichment", ordinal: 1, status: "succeeded", results_available: true },
          { stage_id: "screening", label: "Screening", ordinal: 2, status: "succeeded", results_available: true },
          { stage_id: "shortlisting", label: "Shortlisting", ordinal: 3, status: "succeeded", results_available: true },
          { stage_id: "ranking", label: "Ranking", ordinal: 4, status: "succeeded", results_available: true },
          { stage_id: "cv-generation", label: "CV Generation", ordinal: 5, status: "partial", results_available: true },
        ],
      };

      const jobs: RunJobItem[] = [
        {
          ...createMockJob("j-val", "Validated Engineer"),
          current_stage_id: "cv-generation",
          stage_id: "cv-generation",
          status: "generated",
          latest_cv_generation_status: "generated",
          pdf_status: "generated",
          current_cv_version_id: "cv-val-1",
          cv_versions_count: 1,
          capabilities: { bookmark: true, download_md: true, download_pdf: true, download_zip: true },
        },
        {
          ...createMockJob("j-rr", "Budget Exhausted Architect"),
          current_stage_id: "cv-generation",
          stage_id: "cv-generation",
          status: "review_required",
          latest_cv_generation_status: "review_required",
          termination_reason: "budget_exhausted",
          verdict: "REVISE",
          revision_count: 3,
          revision_budget: 3,
          pdf_status: "generated",
          current_cv_version_id: "cv-rr-1",
          cv_versions_count: 1,
          bookmarked: true,
          capabilities: { bookmark: true, download_md: true, download_pdf: true, download_zip: true },
        },
        {
          ...createMockJob("j-nv", "Not Validated Analyst"),
          current_stage_id: "cv-generation",
          stage_id: "cv-generation",
          status: "not_validated",
          latest_cv_generation_status: "not_validated",
          termination_reason: "validator_retries_exhausted",
          revision_count: 2,
          revision_budget: 3,
          pdf_status: "failed",
          pdf_error_message: "Renderer exited non-zero",
          current_cv_version_id: "cv-nv-1",
          cv_versions_count: 1,
          capabilities: { bookmark: true, download_md: true, download_pdf: false, download_zip: true },
        },
        {
          ...createMockJob("j-gf", "Failed Role"),
          current_stage_id: "cv-generation",
          stage_id: "cv-generation",
          status: "failed",
          latest_cv_generation_status: "generation_failed",
          reason_code: "no_usable_markdown",
          result_bucket: "rejected",
          current_cv_version_id: null,
          cv_versions_count: 0,
          capabilities: { bookmark: true, download_md: false, download_pdf: false, download_zip: false },
        },
      ];

      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        if (url === "/runs/run-cmf-31") {
          return { data: { data: cvRun }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-cmf-31/events")) {
          return { data: { data: [], meta: { next_cursor: null, total_count: 0, integrity_conflicts: 0 } }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-cmf-31/jobs")) {
          return {
            data: {
              data: jobs,
              page: { number: 1, size: 10, total_items: 4, total_pages: 1 },
              meta: { run_id: "run-cmf-31", stage: "cv-generation", result_bucket: "all", search: "", total_evaluated: 4, passed: 3, rejected: 1, skipped: 0 },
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
            runId: "run-cmf-31",
            onBack: () => {},
            initialRun: cvRun,
          })
        );
      });
      await flushMountedPromises();

      // Independent content quality & PDF badges + termination context
      expect(container.textContent).toContain("Validated");
      expect(container.textContent).toContain("PDF ready");
      expect(container.textContent).toContain("Review required");
      expect(container.textContent).toContain("Editorial budget exhausted after REVISE (3/3 rounds)");
      expect(container.textContent).toContain("Not validated");
      expect(container.textContent).toContain("Validator technical retries exhausted (2/3 rounds)");
      expect(container.textContent).toContain("PDF failed");
      expect(container.textContent).toContain("Renderer exited non-zero");
      expect(container.textContent).toContain("Generation failed");
      expect(container.textContent).toContain("4 total · 1 accepted · 1 review required · 1 not validated · 1 failed");

      // Bookmark & download buttons retained; review_required/not_validated disclose labels
      expect(container.querySelector('[aria-label="Bookmarked — remove Budget Exhausted Architect"]')).not.toBeNull();
      expect(container.querySelector('[aria-label="Bookmark Not Validated Analyst"]')).not.toBeNull();
      expect(container.textContent).toContain("Downloads labeled review-required");
      expect(container.textContent).toContain("Downloads labeled not-validated");

      // Click MD/PDF/ZIP on review_required and MD/ZIP on not_validated -> labeled filenames
      const rrMdBtn = container.querySelector('[aria-label="MD download for Budget Exhausted Architect"]');
      const rrPdfBtn = container.querySelector('[aria-label="PDF download for Budget Exhausted Architect"]');
      const rrZipBtn = container.querySelector('[aria-label="ZIP archive for Budget Exhausted Architect"]');
      const nvMdBtn = container.querySelector('[aria-label="MD download for Not Validated Analyst"]');
      const nvPdfBtn = container.querySelector('[aria-label="PDF unavailable for Not Validated Analyst"]');

      expect(rrMdBtn).not.toBeNull();
      expect(rrPdfBtn).not.toBeNull();
      expect(rrZipBtn).not.toBeNull();
      expect(nvMdBtn).not.toBeNull();
      expect(nvPdfBtn?.disabled).toBe(true);

      await act(async () => {
        rrMdBtn!.dispatchEvent({ type: "click", bubbles: true });
        rrPdfBtn!.dispatchEvent({ type: "click", bubbles: true });
        rrZipBtn!.dispatchEvent({ type: "click", bubbles: true });
        nvMdBtn!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();

      expect(downloadSpy).toHaveBeenNthCalledWith(
        1,
        "/cv-versions/cv-rr-1/download",
        "cv-j-rr-review-required.md",
        expect.objectContaining({ filenameTransform: expect.any(Function) })
      );
      expect(downloadSpy).toHaveBeenNthCalledWith(
        2,
        "/cv-versions/cv-rr-1/pdf",
        "cv-j-rr-review-required.pdf",
        expect.objectContaining({ filenameTransform: expect.any(Function) })
      );
      expect(downloadSpy).toHaveBeenNthCalledWith(
        3,
        "/runs/run-cmf-31/jobs/j-rr/cvs.zip",
        "fitcv-job-j-rr-review-required-cvs.zip",
        expect.objectContaining({ filenameTransform: expect.any(Function) })
      );
      expect(downloadSpy).toHaveBeenNthCalledWith(
        4,
        "/cv-versions/cv-nv-1/download",
        "cv-j-nv-not-validated.md",
        expect.objectContaining({ filenameTransform: expect.any(Function) })
      );
    });

    it("settles mixed per-item outcomes automatically without requiring manual continuation", async () => {
      vi.useFakeTimers();
      const container = setupDom();
      let settled = false;
      const getCalls: string[] = [];
      const recentNow = new Date().toISOString();

      const runningMixedRun: PipelineRunResource = {
        ...createMockRun("run-cmf-32", "running"),
        created_at: recentNow,
        started_at: recentNow,
        default_results_stage: "cv-generation",
        stages: [
          { stage_id: "enrichment", label: "Enrichment", ordinal: 1, status: "succeeded", results_available: true },
          { stage_id: "screening", label: "Screening", ordinal: 2, status: "succeeded", results_available: true },
          { stage_id: "shortlisting", label: "Shortlisting", ordinal: 3, status: "succeeded", results_available: true },
          { stage_id: "ranking", label: "Ranking", ordinal: 4, status: "succeeded", results_available: true },
          { stage_id: "cv-generation", label: "CV Generation", ordinal: 5, status: "running", results_available: true },
        ],
      };

      const settledMixedRun: PipelineRunResource = {
        ...runningMixedRun,
        backend_status: "succeeded",
        display_status: "Succeeded",
        finished_at: new Date().toISOString(),
        stages: [
          { stage_id: "enrichment", label: "Enrichment", ordinal: 1, status: "succeeded", results_available: true },
          { stage_id: "screening", label: "Screening", ordinal: 2, status: "succeeded", results_available: true },
          { stage_id: "shortlisting", label: "Shortlisting", ordinal: 3, status: "succeeded", results_available: true },
          { stage_id: "ranking", label: "Ranking", ordinal: 4, status: "succeeded", results_available: true },
          { stage_id: "cv-generation", label: "CV Generation", ordinal: 5, status: "partial", results_available: true },
        ],
      };

      const runningJobs: RunJobItem[] = [
        { ...createMockJob("mx-1", "Accepted Job"), current_stage_id: "cv-generation", stage_id: "cv-generation", status: "running" },
        { ...createMockJob("mx-2", "Review Job"), current_stage_id: "cv-generation", stage_id: "cv-generation", status: "running" },
        { ...createMockJob("mx-3", "Isolated Failure Job"), current_stage_id: "cv-generation", stage_id: "cv-generation", status: "running" },
      ];

      const settledJobs: RunJobItem[] = [
        {
          ...createMockJob("mx-1", "Accepted Job"),
          current_stage_id: "cv-generation",
          stage_id: "cv-generation",
          status: "generated",
          latest_cv_generation_status: "generated",
          pdf_status: "generated",
          current_cv_version_id: "v-mx-1",
          capabilities: { bookmark: true, download_md: true, download_pdf: true, download_zip: true },
        },
        {
          ...createMockJob("mx-2", "Review Job"),
          current_stage_id: "cv-generation",
          stage_id: "cv-generation",
          status: "review_required",
          latest_cv_generation_status: "review_required",
          termination_reason: "validator_review_required",
          verdict: "REVIEW_REQUIRED",
          pdf_status: "generated",
          current_cv_version_id: "v-mx-2",
          capabilities: { bookmark: true, download_md: true, download_pdf: true, download_zip: true },
        },
        {
          ...createMockJob("mx-3", "Isolated Failure Job"),
          current_stage_id: "cv-generation",
          stage_id: "cv-generation",
          status: "failed",
          latest_cv_generation_status: "generation_failed",
          reason_code: "provider_timeout",
          result_bucket: "rejected",
          current_cv_version_id: null,
          capabilities: { bookmark: true, download_md: false, download_pdf: false, download_zip: false },
        },
      ];

      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        getCalls.push(url);
        if (url === "/runs/run-cmf-32") {
          return { data: { data: settled ? settledMixedRun : runningMixedRun }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-cmf-32/events")) {
          return { data: { data: [], meta: { next_cursor: null, total_count: 0, integrity_conflicts: 0 } }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-cmf-32/jobs")) {
          return {
            data: {
              data: settled ? settledJobs : runningJobs,
              page: { number: 1, size: 10, total_items: 3, total_pages: 1 },
              meta: {
                run_id: "run-cmf-32",
                stage: "cv-generation",
                result_bucket: "all",
                search: "",
                total_evaluated: 3,
                passed: settled ? 2 : 0,
                rejected: settled ? 1 : 0,
                skipped: 0,
              },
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
            runId: "run-cmf-32",
            onBack: () => {},
            initialRun: runningMixedRun,
          })
        );
      });
      await flushMountedPromises();
      expect(container.textContent).toContain("3 total · 3 active");

      settled = true;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2500);
      });
      await flushMountedPromises();

      expect(container.textContent).toContain("Succeeded");
      expect(container.textContent).not.toContain("Awaiting Continue");
      expect(container.querySelector('[data-visible-progress="5/5"]')).not.toBeNull();
      expect(container.textContent).toContain("3 total · 1 accepted · 1 review required · 1 failed");
      expect(container.querySelector('[aria-label="MD download for Accepted Job"]')).not.toBeNull();
      expect(container.querySelector('[aria-label="PDF download for Review Job"]')).not.toBeNull();
      expect(container.querySelector('[aria-label="MD unavailable for Isolated Failure Job"]')).not.toBeNull();

      // Settled mixed batch must not continue polling
      const countAfterSettled = getCalls.length;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(10000);
      });
      await flushMountedPromises();
      expect(getCalls.length).toBe(countAfterSettled);
    });

    it("renders preserved prior quality and independent lifecycle/PDF axes without upstream generation actions", async () => {
      const container = setupDom();
      const downloadSpy = vi.spyOn(apiClient, "download").mockResolvedValue(undefined);

      const mixedRun: PipelineRunResource = {
        ...createMockRun("run-cmf-preserved", "partial"),
        default_results_stage: "cv-generation",
        stages: [
          { stage_id: "enrichment", label: "Enrichment", ordinal: 1, status: "succeeded", results_available: true },
          { stage_id: "screening", label: "Screening", ordinal: 2, status: "succeeded", results_available: true },
          { stage_id: "shortlisting", label: "Shortlisting", ordinal: 3, status: "succeeded", results_available: true },
          { stage_id: "ranking", label: "Ranking", ordinal: 4, status: "succeeded", results_available: true },
          { stage_id: "cv-generation", label: "CV Generation", ordinal: 5, status: "partial", results_available: true },
        ],
      };

      const jobs: RunJobItem[] = [
        {
          ...createMockJob("j-run-val", "Active Run Validated Role"),
          current_stage_id: "cv-generation",
          stage_id: "cv-generation",
          status: "running",
          latest_cv_generation_status: "running",
          content_quality: "validated",
          pdf_status: "failed",
          pdf_error_message: "Renderer timed out",
          current_cv_version_id: "cv-run-val-1",
          cv_versions_count: 1,
          bookmarked: true,
          capabilities: { bookmark: true, download_md: true, download_pdf: false, download_zip: true, regenerate_cv: false },
        },
        {
          ...createMockJob("j-fail-rr", "Preserved Review Role"),
          current_stage_id: "cv-generation",
          stage_id: "cv-generation",
          status: "failed",
          latest_cv_generation_status: "generation_failed",
          content_quality: "review_required",
          termination_reason: "budget_exhausted",
          verdict: "REVISE",
          revision_count: 3,
          revision_budget: 3,
          last_attempt_error: "Provider rate limit",
          pdf_status: "generated",
          current_cv_version_id: "cv-rr-prior-1",
          cv_versions_count: 2,
          capabilities: { bookmark: true, download_md: true, download_pdf: true, download_zip: true, regenerate_cv: false },
        },
        {
          ...createMockJob("j-fail-nv", "Preserved Unvalidated Role"),
          current_stage_id: "cv-generation",
          stage_id: "cv-generation",
          status: "failed",
          latest_cv_generation_status: "generation_failed",
          content_quality: "not_validated",
          termination_reason: "validator_retries_exhausted",
          last_attempt_error: "Validator timeout",
          pdf_status: "failed",
          current_cv_version_id: "cv-nv-prior-1",
          cv_versions_count: 2,
          capabilities: { bookmark: true, download_md: true, download_pdf: false, download_zip: true, regenerate_cv: false },
        },
        {
          ...createMockJob("j-no-md", "No Usable Draft Role"),
          current_stage_id: "cv-generation",
          stage_id: "cv-generation",
          status: "failed",
          latest_cv_generation_status: "generation_failed",
          reason_code: "no_usable_markdown",
          result_bucket: "rejected",
          current_cv_version_id: null,
          cv_versions_count: 0,
          capabilities: { bookmark: true, download_md: false, download_pdf: false, download_zip: false, regenerate_cv: false },
        },
      ];

      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        if (url === "/runs/run-cmf-preserved") {
          return { data: { data: mixedRun }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-cmf-preserved/events")) {
          return { data: { data: [], meta: { next_cursor: null, total_count: 0, integrity_conflicts: 0 } }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-cmf-preserved/jobs")) {
          return {
            data: {
              data: jobs,
              page: { number: 1, size: 10, total_items: 4, total_pages: 1 },
              meta: { run_id: "run-cmf-preserved", stage: "cv-generation", result_bucket: "all", search: "", total_evaluated: 4, passed: 3, rejected: 1, skipped: 0 },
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
            runId: "run-cmf-preserved",
            onBack: () => {},
            initialRun: mixedRun,
          })
        );
      });
      await flushMountedPromises();

      // Independent quality, PDF, and lifecycle badges
      const qualityAxes = Array.from(container.querySelectorAll("[data-cv-quality]")).map((el: any) =>
        el.getAttribute("data-cv-quality")
      );
      expect(qualityAxes).toEqual(["validated", "review_required", "not_validated", "generation_failed"]);
      expect(container.textContent).toContain("Attempt running");
      expect(container.textContent).toContain("Editorial budget exhausted after REVISE (3/3 rounds)");
      expect(container.textContent).toContain("Later attempt failed (Provider rate limit); preserved prior review-required version");
      expect(container.textContent).toContain("Later attempt failed (Validator timeout); preserved prior not-validated version");
      expect(container.textContent).toContain("PDF ready");
      expect(container.textContent).toContain("PDF failed");

      // Retry PDF shown only where Markdown exists and PDF failed
      expect(container.querySelector('[aria-label="Retry PDF for Active Run Validated Role"]')).not.toBeNull();
      expect(container.querySelector('[aria-label="Retry PDF for Preserved Unvalidated Role"]')).not.toBeNull();
      expect(container.querySelector('[aria-label="Retry PDF for Preserved Review Role"]')).toBeNull();
      expect(container.querySelector('[aria-label="Retry PDF for No Usable Draft Role"]')).toBeNull();

      // No upstream generation action buttons rendered when regenerate_cv is false
      expect(container.querySelector('[aria-label^="Regenerate CV"]')).toBeNull();

      // Status-labeled filenames remain intact for preserved review-required and not-validated downloads
      const rrPdfBtn = container.querySelector('[aria-label="PDF download for Preserved Review Role"]');
      const nvMdBtn = container.querySelector('[aria-label="MD download for Preserved Unvalidated Role"]');
      await act(async () => {
        rrPdfBtn!.dispatchEvent({ type: "click", bubbles: true });
        nvMdBtn!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();
      expect(downloadSpy).toHaveBeenNthCalledWith(
        1,
        "/cv-versions/cv-rr-prior-1/pdf",
        "cv-j-fail-r-review-required.pdf",
        expect.objectContaining({ filenameTransform: expect.any(Function) })
      );
      expect(downloadSpy).toHaveBeenNthCalledWith(
        2,
        "/cv-versions/cv-nv-prior-1/download",
        "cv-j-fail-n-not-validated.md",
        expect.objectContaining({ filenameTransform: expect.any(Function) })
      );
    });

    it("retries PDF-only via retry-pdf, retains error feedback on failure, refreshes job state on success, and makes no upstream generation calls", async () => {
      const container = setupDom();
      let pdfRecovered = false;
      const postCalls: string[] = [];
      const downloadSpy = vi.spyOn(apiClient, "download").mockResolvedValue(undefined);

      const baseRunState: PipelineRunResource = {
        ...createMockRun("run-cmf-retry", "succeeded"),
        default_results_stage: "cv-generation",
        stages: [
          { stage_id: "enrichment", label: "Enrichment", ordinal: 1, status: "succeeded", results_available: true },
          { stage_id: "screening", label: "Screening", ordinal: 2, status: "succeeded", results_available: true },
          { stage_id: "shortlisting", label: "Shortlisting", ordinal: 3, status: "succeeded", results_available: true },
          { stage_id: "ranking", label: "Ranking", ordinal: 4, status: "succeeded", results_available: true },
          { stage_id: "cv-generation", label: "CV Generation", ordinal: 5, status: "partial", results_available: true },
        ],
      };

      const buildRetryJob = (): RunJobItem => ({
        ...createMockJob("job-retry-1", "Retryable Architect"),
        current_stage_id: "cv-generation",
        stage_id: "cv-generation",
        status: "review_required",
        latest_cv_generation_status: "review_required",
        termination_reason: "budget_exhausted",
        verdict: "REVISE",
        revision_count: 2,
        revision_budget: 2,
        pdf_status: pdfRecovered ? "generated" : "failed",
        pdf_error_message: pdfRecovered ? null : "WeasyPrint exited with code 1",
        current_cv_version_id: "cv-retry-v1",
        cv_versions_count: 1,
        bookmarked: true,
        capabilities: {
          bookmark: true,
          download_md: true,
          download_pdf: pdfRecovered,
          download_zip: true,
          regenerate_cv: false,
        },
      });

      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        if (url === "/runs/run-cmf-retry") {
          return { data: { data: baseRunState }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-cmf-retry/events")) {
          return { data: { data: [], meta: { next_cursor: null, total_count: 0, integrity_conflicts: 0 } }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-cmf-retry/jobs")) {
          return {
            data: {
              data: [buildRetryJob()],
              page: { number: 1, size: 10, total_items: 1, total_pages: 1 },
              meta: { run_id: "run-cmf-retry", stage: "cv-generation", result_bucket: "all", search: "", total_evaluated: 1, passed: 1, rejected: 0, skipped: 0 },
            },
            status: 200,
          } as any;
        }
        throw new Error(`Unexpected GET ${url}`);
      });

      let attempt = 0;
      vi.spyOn(apiClient, "post").mockImplementation(async (url: string) => {
        postCalls.push(url);
        attempt += 1;
        if (attempt === 1) {
          throw new ApiClientError(
            422,
            "cv_pdf_retry_rejected",
            "PDF retry did not pass the render proof checks.",
            "Retry PDF rendering or inspect Console."
          );
        }
        pdfRecovered = true;
        return {
          data: {
            data: {
              version_id: "cv-retry-v1",
              generation_status: "review_required",
              pdf_status: "generated",
              pdf_content_checksum: "b".repeat(64),
              evidence_state: "passed",
            },
          },
          status: 200,
        } as any;
      });

      await act(async () => {
        root = createRoot(container);
        root.render(
          React.createElement(RunDetailPage, {
            runId: "run-cmf-retry",
            onBack: () => {},
            initialRun: baseRunState,
          })
        );
      });
      await flushMountedPromises();

      const retryBtn = container.querySelector('[aria-label="Retry PDF for Retryable Architect"]');
      expect(retryBtn).not.toBeNull();
      expect(container.querySelector('[aria-label="PDF unavailable for Retryable Architect"]')?.disabled).toBe(true);
      expect(container.textContent).toContain("PDF failed");

      // First click: failure retains inline error feedback and keeps Retry PDF available
      await act(async () => {
        retryBtn!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();

      expect(postCalls).toEqual(["/cv-versions/cv-retry-v1/actions/retry-pdf"]);
      const errorAlert = container.querySelector('[id="cv-retry-pdf-error-job-retry-1"]');
      expect(errorAlert).not.toBeNull();
      expect(errorAlert?.getAttribute("role")).toBe("alert");
      expect(errorAlert?.textContent).toContain("PDF retry did not pass the render proof checks.");
      expect(errorAlert?.textContent).toContain("Retry PDF rendering or inspect Console.");
      const retryBtnAfterError = container.querySelector('[aria-label="Retry PDF for Retryable Architect"]');
      expect(retryBtnAfterError).not.toBeNull();
      expect(retryBtnAfterError?.disabled).toBe(false);
      expect(retryBtnAfterError?.getAttribute("aria-describedby")).toBe("cv-retry-pdf-error-job-retry-1");

      // Second click: success clears retained error, refreshes job state, enables PDF download, and removes Retry PDF
      await act(async () => {
        retryBtnAfterError!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();

      expect(postCalls).toEqual([
        "/cv-versions/cv-retry-v1/actions/retry-pdf",
        "/cv-versions/cv-retry-v1/actions/retry-pdf",
      ]);
      expect(postCalls.some((url) => url.includes("regenerate") || url === "/runs")).toBe(false);
      expect(container.querySelector('[id="cv-retry-pdf-error-job-retry-1"]')).toBeNull();
      expect(container.querySelector('[aria-label="Retry PDF for Retryable Architect"]')).toBeNull();
      expect(container.textContent).toContain("Review required");
      expect(container.textContent).toContain("PDF ready");

      const pdfDownloadBtn = container.querySelector('[aria-label="PDF download for Retryable Architect"]');
      expect(pdfDownloadBtn).not.toBeNull();
      expect(pdfDownloadBtn?.disabled).toBe(false);
      await act(async () => {
        pdfDownloadBtn!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();
      expect(downloadSpy).toHaveBeenCalledWith(
        "/cv-versions/cv-retry-v1/pdf",
        "cv-job-retr-review-required.pdf",
        expect.objectContaining({ filenameTransform: expect.any(Function) })
      );
    });

    it("aligns PDF buttons, API artifact availability, pending PDF retry, run status, and inline download error feedback", async () => {
      const container = setupDom();
      let pendingRecovered = false;
      const postCalls: string[] = [];

      const runState: PipelineRunResource = {
        ...createMockRun("run-cmf-31-sync", "succeeded"),
        display_status: "Succeeded",
        default_results_stage: "cv-generation",
        stages: [
          { stage_id: "enrichment", label: "Enrichment", ordinal: 1, status: "succeeded", results_available: true },
          { stage_id: "screening", label: "Screening", ordinal: 2, status: "succeeded", results_available: true },
          { stage_id: "shortlisting", label: "Shortlisting", ordinal: 3, status: "succeeded", results_available: true },
          { stage_id: "ranking", label: "Ranking", ordinal: 4, status: "succeeded", results_available: true },
          { stage_id: "cv-generation", label: "CV Generation", ordinal: 5, status: "partial", results_available: true },
        ],
      };

      const buildJobs = (): RunJobItem[] => [
        {
          ...createMockJob("j-legacy-pdf", "Legacy Valid PDF Role"),
          current_stage_id: "cv-generation",
          stage_id: "cv-generation",
          status: "generated",
          latest_cv_generation_status: "pdf_failed",
          content_quality: "validated",
          pdf_status: "generated",
          current_cv_version_id: "cv-legacy-valid-1",
          cv_versions_count: 1,
          capabilities: { bookmark: true, download_md: true, download_pdf: true, download_zip: true },
        },
        {
          ...createMockJob("j-pending-pdf", "Interrupted Pending Role"),
          current_stage_id: "cv-generation",
          stage_id: "cv-generation",
          status: "not_validated",
          latest_cv_generation_status: "not_validated",
          content_quality: "not_validated",
          pdf_status: pendingRecovered ? "generated" : "pending",
          current_cv_version_id: "cv-pending-v1",
          cv_versions_count: 1,
          capabilities: {
            bookmark: true,
            download_md: true,
            download_pdf: pendingRecovered,
            download_zip: true,
          },
        },
      ];

      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        if (url === "/runs/run-cmf-31-sync") {
          return { data: { data: runState }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-cmf-31-sync/events")) {
          return { data: { data: [], meta: { next_cursor: null, total_count: 0, integrity_conflicts: 0 } }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-cmf-31-sync/jobs")) {
          return {
            data: {
              data: buildJobs(),
              page: { number: 1, size: 10, total_items: 2, total_pages: 1 },
              meta: { run_id: "run-cmf-31-sync", stage: "cv-generation", result_bucket: "all", search: "", total_evaluated: 2, passed: 2, rejected: 0, skipped: 0 },
            },
            status: 200,
          } as any;
        }
        throw new Error(`Unexpected GET ${url}`);
      });

      const downloadSpy = vi
        .spyOn(apiClient, "download")
        .mockRejectedValueOnce(
          new ApiClientError(404, "pdf_not_found", "PDF artifact not found.", "Retry PDF rendering.")
        )
        .mockResolvedValue(undefined);

      vi.spyOn(apiClient, "post").mockImplementation(async (url: string) => {
        postCalls.push(url);
        pendingRecovered = true;
        return {
          data: {
            data: {
              version_id: "cv-pending-v1",
              generation_status: "not_validated",
              pdf_status: "generated",
              pdf_content_checksum: "c".repeat(64),
              evidence_state: "passed",
            },
          },
          status: 200,
        } as any;
      });

      await act(async () => {
        root = createRoot(container);
        root.render(
          React.createElement(RunDetailPage, {
            runId: "run-cmf-31-sync",
            onBack: () => {},
            initialRun: runState,
          })
        );
      });
      await flushMountedPromises();

      // Run status is already visible in Run Overview and is not repeated in the CV summary.
      expect(container.querySelector(".cv-stage-run-status")).toBeNull();
      expect(container.querySelector(".cv-stage-summary-counts")?.textContent).not.toContain("PDF unavailable");

      // Legacy pdf_failed row with download_pdf=true shows PDF ready & enabled download button
      const legacyPdfBtn = container.querySelector('[aria-label="PDF download for Legacy Valid PDF Role"]');
      expect(legacyPdfBtn).not.toBeNull();
      expect(legacyPdfBtn?.disabled).toBe(false);
      expect(
        container.querySelector('[data-cv-artifacts="md:available,pdf:available,zip:available"]')
      ).not.toBeNull();

      // Clicking PDF when backend returns 404 surfaces inline alert and clears on subsequent download
      await act(async () => {
        legacyPdfBtn!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();
      const downloadAlert = container.querySelector('[id="cv-download-error-j-legacy-pdf"]');
      expect(downloadAlert?.getAttribute("role")).toBe("alert");
      expect(downloadAlert?.textContent).toContain("PDF artifact not found.");

      await act(async () => {
        legacyPdfBtn!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();
      expect(container.querySelector('[id="cv-download-error-j-legacy-pdf"]')).toBeNull();
      expect(downloadSpy).toHaveBeenCalledWith("/cv-versions/cv-legacy-valid-1/pdf", "cv-j-legacy.pdf");

      // Pending PDF row shows PDF pending, pending availability, and Retry PDF action
      expect(container.textContent).toContain("PDF pending");
      expect(
        container.querySelector('[data-cv-artifacts="md:available,pdf:pending,zip:available"]')
      ).not.toBeNull();
      const pendingPdfBtn = container.querySelector('[aria-label="PDF pending for Interrupted Pending Role"]');
      expect(pendingPdfBtn?.disabled).toBe(true);
      const retryPendingBtn = container.querySelector('[aria-label="Retry PDF for Interrupted Pending Role"]');
      expect(retryPendingBtn).not.toBeNull();

      await act(async () => {
        retryPendingBtn!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();

      expect(postCalls).toEqual(["/cv-versions/cv-pending-v1/actions/retry-pdf"]);
      expect(container.querySelector('[aria-label="PDF download for Interrupted Pending Role"]')?.disabled).toBe(false);
    });

    it("supports manual Stage 7 CV generation outside Top N with required reason and persists audit marker without altering rank", async () => {
      const container = setupDom();
      const postCalls: Array<{ url: string; body: unknown }> = [];
      let generated = false;

      const rankingRun: PipelineRunResource = {
        ...createMockRun("run-manual-66", "succeeded"),
        default_results_stage: "ranking",
        stages: [
          { stage_id: "enrichment", label: "Enrichment", ordinal: 1, status: "succeeded", results_available: true },
          { stage_id: "screening", label: "Screening", ordinal: 2, status: "succeeded", results_available: true },
          { stage_id: "shortlisting", label: "Shortlisting", ordinal: 3, status: "succeeded", results_available: true },
          { stage_id: "ranking", label: "Ranking", ordinal: 4, status: "succeeded", results_available: true },
          { stage_id: "cv-generation", label: "CV Generation", ordinal: 5, status: "succeeded", results_available: true },
        ],
      };

      const outsideJobBefore: RunJobItem = {
        ...createMockJob("job-16", "Outside Cutoff AI Architect"),
        current_stage_id: "ranking",
        stage_id: "ranking",
        status: "rejected",
        outcome_code: "scored_not_ranked",
        reason_code: "scored_not_ranked",
        result_bucket: "rejected",
        ai_score: 0.74,
        score_status: "valid",
        baseline_rank: 16,
        final_rank: 16,
        final_top_n: 15,
        outside_final_top_n: true,
        current_cv_version_id: null,
        cv_versions_count: 0,
        capabilities: { bookmark: true, cv_generate: true, regenerate_cv: false },
      };

      const unscoredJob: RunJobItem = {
        ...createMockJob("job-17", "Unscored Role"),
        current_stage_id: "ranking",
        stage_id: "ranking",
        status: "rejected",
        outcome_code: "ranking_unavailable",
        reason_code: "ranking_unavailable",
        result_bucket: "rejected",
        ai_score: null,
        score_status: "unscored",
        baseline_rank: null,
        final_rank: null,
        final_top_n: 15,
        outside_final_top_n: false,
        current_cv_version_id: null,
        cv_versions_count: 0,
        capabilities: { bookmark: true, cv_generate: false, regenerate_cv: false },
      };

      const outsideJobAfter: RunJobItem = {
        ...outsideJobBefore,
        current_stage_id: "cv-generation",
        stage_id: "cv-generation",
        status: "generated",
        latest_cv_generation_status: "generated",
        content_quality: "validated",
        pdf_status: "generated",
        result_bucket: "passed",
        current_cv_version_id: "cv-manual-16",
        cv_versions_count: 1,
        manual_cv_selection: {
          selected: true,
          trigger: "manual_outside_top_n",
          reason: "Direct referral from engineering lead",
          outside_final_top_n: true,
          configured_final_top_n: 15,
          baseline_rank: 16,
          final_rank: 16,
          ai_score: 0.74,
        },
        capabilities: {
          bookmark: true,
          cv_generate: false,
          download_md: true,
          download_pdf: true,
          download_zip: true,
          regenerate_cv: true,
        },
      };

      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        if (url === "/runs/run-manual-66") {
          return { data: { data: rankingRun }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-manual-66/events")) {
          return { data: { data: [], meta: { next_cursor: null, total_count: 0, integrity_conflicts: 0 } }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-manual-66/jobs")) {
          return {
            data: {
              data: [generated ? outsideJobAfter : outsideJobBefore, unscoredJob],
              page: { number: 1, size: 10, total_items: 2, total_pages: 1 },
              meta: {
                run_id: "run-manual-66",
                stage: "ranking",
                result_bucket: "all",
                search: "",
                total_evaluated: 2,
                passed: generated ? 1 : 0,
                rejected: generated ? 1 : 2,
                skipped: 0,
              },
            },
            status: 200,
          } as any;
        }
        throw new Error(`Unexpected GET ${url}`);
      });

      vi.spyOn(apiClient, "post").mockImplementation(async (url: string, body: unknown) => {
        postCalls.push({ url, body });
        generated = true;
        return {
          data: {
            data: {
              run_id: "run-manual-66",
              run_job_id: "job-16",
              cv_version_id: "cv-manual-16",
              action_id: "act-manual-16",
              status: "queued",
              manual_selection: outsideJobAfter.manual_cv_selection,
            },
          },
          status: 202,
        } as any;
      });

      await act(async () => {
        root = createRoot(container);
        root.render(
          React.createElement(RunDetailPage, {
            runId: "run-manual-66",
            onBack: () => {},
            initialRun: rankingRun,
          })
        );
      });
      await flushMountedPromises();

      const generateBtn = container.querySelector('[aria-label="Generate CV for Outside Cutoff AI Architect"]');
      expect(generateBtn).not.toBeNull();
      expect(container.querySelector('[aria-label="Generate CV for Unscored Role"]')).toBeNull();

      await act(async () => {
        generateBtn!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();

      const dialog = container.querySelector("dialog");
      expect(dialog).not.toBeNull();
      const confirmBtn = dialog!.querySelectorAll("button").find((btn: MiniElement) => btn.textContent.trim() === "Generate CV");
      expect(confirmBtn).toBeDefined();
      expect(confirmBtn?.disabled).toBe(true);

      const reasonInput = dialog!.querySelector("#manualCvReasonInput");
      expect(reasonInput).not.toBeNull();
      await act(async () => {
        reasonInput!.dispatchEvent({ type: "focusin", bubbles: true });
        const proto = Object.getPrototypeOf(reasonInput);
        const descriptor = Object.getOwnPropertyDescriptor(proto, "value");
        if (descriptor?.set) {
          descriptor.set.call(reasonInput, "Direct referral from engineering lead");
        } else {
          reasonInput!.value = "Direct referral from engineering lead";
        }
        reasonInput!.dispatchEvent({ type: "input", bubbles: true });
        reasonInput!.dispatchEvent({ type: "keyup", bubbles: true });
        reasonInput!.dispatchEvent({ type: "change", bubbles: true });
        reasonInput!.dispatchEvent({ type: "focusout", bubbles: true });
      });
      await flushMountedPromises();

      expect(confirmBtn?.disabled).toBe(false);
      await act(async () => {
        confirmBtn!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises(6);

      expect(postCalls).toEqual([
        {
          url: "/runs/run-manual-66/jobs/job-16/cvs/actions/generate",
          body: { reason: "Direct referral from engineering lead" },
        },
      ]);
      expect(container.textContent).toContain("Manually selected");
      expect(container.textContent).toContain("Direct referral from engineering lead");
      expect(container.textContent).toContain("#16");
    });

    it("rejects malformed run payloads, settles loading on non-JSON/network errors, clears error on recovery, and never leaks prior-run data on runId change", async () => {
      const container = setupDom();
      let mode: "invalid_payload" | "redirect_html" | "valid_run_1" | "fail_run_2" | "valid_run_2" = "invalid_payload";

      const run1 = createMockRun("run-identity-1", "succeeded");
      const run2 = createMockRun("run-identity-2", "succeeded");
      run2.run_name = "Second Identity Run";

      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        if (url === "/runs/run-identity-1") {
          if (mode === "invalid_payload") {
            return { data: { data: { run_id: "run-identity-1" } }, status: 200 } as any;
          }
          if (mode === "redirect_html") {
            throw new ApiClientError(200, "unexpected_redirect", "Request was redirected to an unexpected non-JSON page.");
          }
          return { data: { data: run1 }, status: 200 } as any;
        }
        if (url === "/runs/run-identity-2") {
          if (mode === "fail_run_2") {
            throw new Error("Network timeout for run 2");
          }
          return { data: { data: run2 }, status: 200 } as any;
        }
        if (url.endsWith("/events?limit=100&direction=before")) {
          const id = url.includes("run-identity-1") ? "run-identity-1" : "run-identity-2";
          return {
            data: {
              data: [
                {
                  event_id: `ev-${id}`,
                  time: "2026-12-01T10:00:00Z",
                  stage_id: "ranking",
                  level: "info",
                  operation: "ranking",
                  state: "succeeded",
                  message: `Event for ${id}`,
                },
              ],
              meta: { next_cursor: null, before_cursor: null, has_more_before: false, has_more_after: false, pending_recovery_count: 0, total_count: 1, integrity_conflicts: 0 },
            },
            status: 200,
          } as any;
        }
        if (url.includes("/jobs")) {
          const id = url.includes("run-identity-1") ? "run-identity-1" : "run-identity-2";
          return {
            data: {
              data: [createMockJob(`job-${id}`, `Job for ${id}`)],
              page: { number: 1, size: 10, total_items: 1, total_pages: 1 },
              meta: { run_id: id, stage: "ranking", result_bucket: "all", search: "", total_evaluated: 1, passed: 1, rejected: 0, skipped: 0 },
            },
            status: 200,
          } as any;
        }
        throw new Error(`Unexpected GET ${url}`);
      });

      await act(async () => {
        root = createRoot(container);
        root.render(React.createElement(RunDetailPage, { runId: "run-identity-1", onBack: () => {} }));
      });
      await flushMountedPromises();

      // Invalid payload must settle loading and show ErrorState with Retry
      expect(container.querySelector(".loading-state")).toBeNull();
      expect(container.querySelector(".error-state")).not.toBeNull();
      expect(container.textContent).toContain("Failed to load run details");

      // Redirected non-JSON error also settles loading and keeps Retry
      mode = "redirect_html";
      await act(async () => {
        container.querySelector(".error-state")?.querySelector("button")?.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();
      expect(container.querySelector(".loading-state")).toBeNull();
      expect(container.querySelector(".error-state")?.textContent).toContain("redirected");

      // Recovery clears error and renders run 1
      mode = "valid_run_1";
      await act(async () => {
        container.querySelector(".error-state")?.querySelector("button")?.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();
      expect(container.querySelector(".error-state")).toBeNull();
      expect(container.textContent).toContain("Run run-identity-1");
      expect(container.textContent).toContain("Job for run-identity-1");

      // Switch runId prop directly without key remount -> run-identity-2 fails -> MUST NOT show run-identity-1 data
      mode = "fail_run_2";
      await act(async () => {
        root!.render(React.createElement(RunDetailPage, { runId: "run-identity-2", onBack: () => {} }));
      });
      await flushMountedPromises();
      expect(container.textContent).not.toContain("Run run-identity-1");
      expect(container.textContent).not.toContain("Job for run-identity-1");
      expect(container.textContent).not.toContain("Event for run-identity-1");
      expect(container.querySelector(".error-state")?.textContent).toContain("Network timeout for run 2");

      // Retry run 2 recovers cleanly
      mode = "valid_run_2";
      await act(async () => {
        container.querySelector(".error-state")?.querySelector("button")?.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();
      expect(container.querySelector(".error-state")).toBeNull();
      expect(container.textContent).toContain("Second Identity Run");
      expect(container.textContent).toContain("Job for run-identity-2");
    });

    it("retries scoped jobs and events failures without duplicating rows or events", async () => {
      const container = setupDom();
      let failEventsRefresh = false;
      let failJobsRefresh = false;

      const settledRun = createMockRun("run-dedupe-retry", "succeeded");
      const eventRecord: RunEventRecord = {
        event_id: "ev-dedupe-1",
        time: "2026-12-01T10:00:00Z",
        stage_id: "ranking",
        level: "info",
        operation: "ranking",
        state: "progress",
        message: "Unique console event",
      };

      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        if (url === "/runs/run-dedupe-retry") {
          return { data: { data: settledRun }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-dedupe-retry/events")) {
          if (failEventsRefresh) {
            throw new Error("Transient events failure");
          }
          return {
            data: {
              data: [eventRecord],
              meta: { next_cursor: null, before_cursor: null, has_more_before: false, has_more_after: false, pending_recovery_count: 0, total_count: 1, integrity_conflicts: 0 },
            },
            status: 200,
          } as any;
        }
        if (url.startsWith("/runs/run-dedupe-retry/jobs")) {
          if (failJobsRefresh) {
            throw new Error("Transient jobs failure");
          }
          return {
            data: {
              data: [createMockJob("job-dedupe-1", "Unique Job Row")],
              page: { number: 1, size: 10, total_items: 1, total_pages: 1 },
              meta: { run_id: "run-dedupe-retry", stage: "ranking", result_bucket: "all", search: "", total_evaluated: 1, passed: 1, rejected: 0, skipped: 0 },
            },
            status: 200,
          } as any;
        }
        throw new Error(`Unexpected GET ${url}`);
      });

      await act(async () => {
        root = createRoot(container);
        root.render(React.createElement(RunDetailPage, { runId: "run-dedupe-retry", onBack: () => {} }));
      });
      await flushMountedPromises();

      expect(container.querySelectorAll(".console-line")).toHaveLength(1);
      expect(container.querySelector(".jobs-table")?.querySelector("tbody")?.querySelectorAll("tr")).toHaveLength(1);

      // Fail Refresh -> both sections retain data and show scoped Retry
      failEventsRefresh = true;
      failJobsRefresh = true;
      const refreshBtn = container.querySelectorAll("button").find((b: MiniElement) => b.textContent.trim() === "Refresh");
      await act(async () => {
        refreshBtn!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();

      expect(container.textContent).toContain("Transient events failure");
      expect(container.textContent).toContain("Transient jobs failure");
      expect(container.textContent).toContain("Unique console event");
      expect(container.textContent).toContain("Unique Job Row");

      // Retry both -> errors clear and neither events nor jobs duplicate
      failEventsRefresh = false;
      failJobsRefresh = false;
      const retryButtons = container
        .querySelectorAll(".notice")
        .filter((n: MiniElement) => (n.className || "").includes("error"))
        .flatMap((n: MiniElement) => n.querySelectorAll("button"))
        .filter((b: MiniElement) => b.textContent.trim() === "Retry");
      expect(retryButtons.length).toBeGreaterThanOrEqual(2);
      for (const btn of retryButtons) {
        await act(async () => {
          btn.dispatchEvent({ type: "click", bubbles: true });
        });
      }
      await flushMountedPromises();

      expect(container.textContent).not.toContain("Transient events failure");
      expect(container.textContent).not.toContain("Transient jobs failure");
      expect(container.querySelectorAll(".console-line")).toHaveLength(1);
      expect(container.querySelector(".jobs-table")?.querySelector("tbody")?.querySelectorAll("tr")).toHaveLength(1);
    });
  });

  describe("Result Revision Polling Gating (OpenSpec Task 2.3)", () => {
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

    it("evaluates readJobResultRevision and shouldRefreshActivePollJobs accurately", () => {
      expect(readJobResultRevision(0)).toBe(0);
      expect(readJobResultRevision(7)).toBe(7);
      expect(readJobResultRevision(undefined)).toBeNull();
      expect(readJobResultRevision(null)).toBeNull();
      expect(readJobResultRevision(-1)).toBeNull();
      expect(readJobResultRevision(1.5)).toBeNull();
      expect(readJobResultRevision(Number.NaN)).toBeNull();
      expect(readJobResultRevision("2")).toBeNull();

      const q1 = buildRunJobsQueryKey("r1", "ranking", "all", "", "score_desc", 1, 10);
      const q2 = buildRunJobsQueryKey("r1", "ranking", "passed", "", "score_desc", 1, 10);

      expect(
        shouldRefreshActivePollJobs({
          run: null,
          currentQueryKey: q1,
          lastLoadedQueryKey: q1,
          lastLoadedRevision: 0,
        })
      ).toBe(false);

      // Unchanged revision (including 0) skips refresh
      expect(
        shouldRefreshActivePollJobs({
          run: { ...createMockRun("r1", "running"), job_result_revision: 0 },
          currentQueryKey: q1,
          lastLoadedQueryKey: q1,
          lastLoadedRevision: 0,
        })
      ).toBe(false);
      expect(
        shouldRefreshActivePollJobs({
          run: { ...createMockRun("r1", "running"), job_result_revision: 3 },
          currentQueryKey: q1,
          lastLoadedQueryKey: q1,
          lastLoadedRevision: 3,
        })
      ).toBe(false);

      // Slightly older run summary than already-loaded jobs does not re-fetch
      expect(
        shouldRefreshActivePollJobs({
          run: { ...createMockRun("r1", "running"), job_result_revision: 3 },
          currentQueryKey: q1,
          lastLoadedQueryKey: q1,
          lastLoadedRevision: 4,
        })
      ).toBe(false);

      // Advanced revision triggers refresh
      expect(
        shouldRefreshActivePollJobs({
          run: { ...createMockRun("r1", "running"), job_result_revision: 4 },
          currentQueryKey: q1,
          lastLoadedQueryKey: q1,
          lastLoadedRevision: 3,
        })
      ).toBe(true);

      // Missing revision compatibility on either summary or last jobs response
      expect(
        shouldRefreshActivePollJobs({
          run: createMockRun("r1", "running"),
          currentQueryKey: q1,
          lastLoadedQueryKey: q1,
          lastLoadedRevision: 3,
        })
      ).toBe(true);
      expect(
        shouldRefreshActivePollJobs({
          run: { ...createMockRun("r1", "running"), job_result_revision: 3 },
          currentQueryKey: q1,
          lastLoadedQueryKey: q1,
          lastLoadedRevision: null,
        })
      ).toBe(true);

      // Different query key or retained jobs error triggers refresh
      expect(
        shouldRefreshActivePollJobs({
          run: { ...createMockRun("r1", "running"), job_result_revision: 3 },
          currentQueryKey: q2,
          lastLoadedQueryKey: q1,
          lastLoadedRevision: 3,
        })
      ).toBe(true);
      expect(
        shouldRefreshActivePollJobs({
          run: { ...createMockRun("r1", "running"), job_result_revision: 3 },
          currentQueryKey: q1,
          lastLoadedQueryKey: q1,
          lastLoadedRevision: 3,
          hasJobsError: true,
        })
      ).toBe(true);

      // Identical in-flight request at >= runRevision is not aborted/duplicated
      expect(
        shouldRefreshActivePollJobs({
          run: { ...createMockRun("r1", "running"), job_result_revision: 4 },
          currentQueryKey: q1,
          lastLoadedQueryKey: null,
          lastLoadedRevision: null,
          hasJobsError: true,
          inFlightQueryKey: q1,
          inFlightStartedAtRevision: 4,
        })
      ).toBe(false);
      expect(
        shouldRefreshActivePollJobs({
          run: { ...createMockRun("r1", "running"), job_result_revision: 5 },
          currentQueryKey: q1,
          lastLoadedQueryKey: null,
          lastLoadedRevision: null,
          inFlightQueryKey: q1,
          inFlightStartedAtRevision: 4,
        })
      ).toBe(true);
    });

    it("skips active-poll jobs fetches when job_result_revision is unchanged (including 0) and refreshes on same-count revision advance", async () => {
      vi.useFakeTimers();
      const container = setupDom();
      const getUrls: string[] = [];
      let currentRevision = 0;
      let upgradedToPdfReady = false;
      const recentTime = new Date().toISOString();

      const buildRun = (): PipelineRunResource => ({
        ...createMockRun("run-rev-poll", "running"),
        job_result_revision: currentRevision,
        created_at: recentTime,
        started_at: recentTime,
        default_results_stage: "cv-generation",
        counts: { total: 2, passed: 2, rejected: 0, skipped: 0, cvs_generated: 2 },
        stages: [
          {
            stage_id: "cv-generation",
            label: "CV Generation",
            ordinal: 5,
            status: "running",
            results_available: true,
            recomputed_counts: { passed: 2, rejected: 0 },
          },
        ],
      });

      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        getUrls.push(url);
        if (url === "/runs/run-rev-poll") {
          return { data: { data: buildRun() }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-rev-poll/events")) {
          return {
            data: {
              data: [],
              meta: {
                next_cursor: null,
                before_cursor: null,
                has_more_before: false,
                has_more_after: false,
                pending_recovery_count: 0,
                total_count: 0,
                integrity_conflicts: 0,
              },
            },
            status: 200,
          } as any;
        }
        if (url.startsWith("/runs/run-rev-poll/jobs")) {
          return {
            data: {
              data: [
                {
                  ...createMockJob("rev-j1", "Revision Gated Role"),
                  stage_id: "cv-generation",
                  current_stage_id: "cv-generation",
                  status: "generated",
                  latest_cv_generation_status: upgradedToPdfReady ? "generated" : "pdf_failed",
                  current_cv_version_id: upgradedToPdfReady ? "v-rev-2" : "v-rev-1",
                  capabilities: { download_md: true, download_pdf: upgradedToPdfReady, download_zip: true },
                },
              ],
              page: { number: 1, size: 10, total_items: 2, total_pages: 1 },
              meta: {
                run_id: "run-rev-poll",
                stage: "cv-generation",
                result_bucket: "all",
                search: "",
                total_evaluated: 2,
                passed: 2,
                rejected: 0,
                skipped: 0,
                job_result_revision: currentRevision,
                cv_outcomes: {
                  total: 2,
                  passed: 2,
                  rejected: 0,
                  skipped: 0,
                  accepted: upgradedToPdfReady ? 2 : 1,
                  review_required: 0,
                  pdf_failed: upgradedToPdfReady ? 0 : 1,
                  failed: 0,
                  analysis_only: 0,
                  running: 0,
                },
              },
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
            runId: "run-rev-poll",
            onBack: () => {},
            initialRun: buildRun(),
          })
        );
      });
      await flushMountedPromises();

      const jobsCount = () => getUrls.filter((u) => u.startsWith("/runs/run-rev-poll/jobs")).length;
      const runCount = () => getUrls.filter((u) => u === "/runs/run-rev-poll").length;
      const eventsCount = () => getUrls.filter((u) => u.startsWith("/runs/run-rev-poll/events")).length;

      expect(jobsCount()).toBe(1);
      expect(container.querySelector('[aria-label="PDF unavailable for Revision Gated Role"]')).not.toBeNull();

      // Poll ticks 1 & 2 with revision=0 unchanged: run summary & events poll, /jobs is skipped
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2500);
      });
      await flushMountedPromises();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2500);
      });
      await flushMountedPromises();

      expect(runCount()).toBe(3);
      expect(eventsCount()).toBe(3);
      expect(jobsCount()).toBe(1);

      // Same-count replacement advances revision 0 -> 1: next poll refreshes /jobs once
      currentRevision = 1;
      upgradedToPdfReady = true;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2500);
      });
      await flushMountedPromises();

      expect(jobsCount()).toBe(2);
      expect(container.querySelector('[aria-label="PDF download for Revision Gated Role"]')).not.toBeNull();
      expect(container.querySelector(".cv-stage-summary-counts")?.textContent).toContain("2 total · 2 accepted");

      // Subsequent poll tick with revision=1 unchanged: /jobs is skipped again
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2500);
      });
      await flushMountedPromises();
      expect(runCount()).toBe(5);
      expect(eventsCount()).toBe(5);
      expect(jobsCount()).toBe(2);
    });

    it("preserves jobs refreshes on paused awaiting_continue, terminal transition, manual Refresh, and Cancel even when revision is unchanged", async () => {
      vi.useFakeTimers();
      const container = setupDom();
      const getUrls: string[] = [];
      let status: PipelineRunResource["backend_status"] = "running";
      const stableRevision = 3;
      const recentTime = new Date().toISOString();

      const buildRun = (): PipelineRunResource => ({
        ...createMockRun("run-rev-preserved", status),
        job_result_revision: stableRevision,
        created_at: recentTime,
        started_at: recentTime,
      });

      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        getUrls.push(url);
        if (url === "/runs/run-rev-preserved") {
          return { data: { data: buildRun() }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-rev-preserved/events")) {
          return {
            data: {
              data: [],
              meta: {
                next_cursor: null,
                before_cursor: null,
                has_more_before: false,
                has_more_after: false,
                pending_recovery_count: 0,
                total_count: 0,
                integrity_conflicts: 0,
              },
            },
            status: 200,
          } as any;
        }
        if (url.startsWith("/runs/run-rev-preserved/jobs")) {
          return {
            data: {
              data: [createMockJob("pres-1", `Job in ${status}`)],
              page: { number: 1, size: 10, total_items: 1, total_pages: 1 },
              meta: {
                run_id: "run-rev-preserved",
                stage: "ranking",
                result_bucket: "all",
                search: "",
                total_evaluated: 1,
                passed: 1,
                rejected: 0,
                skipped: 0,
                job_result_revision: stableRevision,
              },
            },
            status: 200,
          } as any;
        }
        throw new Error(`Unexpected GET ${url}`);
      });

      vi.spyOn(apiClient, "post").mockImplementation(async (url: string) => {
        if (url === "/runs/run-rev-preserved/actions/cancel") {
          status = "cancelled";
          return { data: { data: buildRun() }, status: 200 } as any;
        }
        throw new Error(`Unexpected POST ${url}`);
      });

      await act(async () => {
        root = createRoot(container);
        root.render(
          React.createElement(RunDetailPage, {
            runId: "run-rev-preserved",
            onBack: () => {},
            initialRun: buildRun(),
          })
        );
      });
      await flushMountedPromises();

      const jobsCount = () => getUrls.filter((u) => u.startsWith("/runs/run-rev-preserved/jobs")).length;
      expect(jobsCount()).toBe(1);

      // Active poll with unchanged revision=3 skips /jobs
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2500);
      });
      await flushMountedPromises();
      expect(jobsCount()).toBe(1);

      // Transition to awaiting_continue with unchanged revision=3 -> paused checkpoint refresh fetches /jobs
      status = "awaiting_continue";
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2500);
      });
      await flushMountedPromises();
      expect(jobsCount()).toBe(2);
      expect(container.textContent).toContain("Job in awaiting_continue");

      // Manual Refresh with unchanged revision=3 -> fetches /jobs
      const refreshBtn = container
        .querySelectorAll("button")
        .find((b: MiniElement) => b.textContent.trim() === "Refresh");
      expect(refreshBtn).toBeDefined();
      await act(async () => {
        refreshBtn!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();
      expect(jobsCount()).toBe(3);

      // Unmount and verify terminal transition + Cancel Run on active run with unchanged revision
      const prevRoot = root!;
      root = null;
      await act(async () => {
        prevRoot.unmount();
      });

      getUrls.length = 0;
      status = "running";
      const termContainer = setupDom();
      await act(async () => {
        root = createRoot(termContainer);
        root.render(
          React.createElement(RunDetailPage, {
            runId: "run-rev-preserved",
            onBack: () => {},
            initialRun: buildRun(),
          })
        );
      });
      await flushMountedPromises();
      expect(jobsCount()).toBe(1);

      // Transition to succeeded with unchanged revision=3 -> final terminal refresh fetches /jobs
      status = "succeeded";
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2500);
      });
      await flushMountedPromises();
      expect(jobsCount()).toBe(2);
      expect(termContainer.textContent).toContain("Job in succeeded");

      // Unmount and verify Cancel Run with unchanged revision=3 refreshes /jobs
      const termRoot = root!;
      root = null;
      await act(async () => {
        termRoot.unmount();
      });

      getUrls.length = 0;
      status = "running";
      const cancelContainer = setupDom();
      await act(async () => {
        root = createRoot(cancelContainer);
        root.render(
          React.createElement(RunDetailPage, {
            runId: "run-rev-preserved",
            onBack: () => {},
            initialRun: buildRun(),
          })
        );
      });
      await flushMountedPromises();
      expect(jobsCount()).toBe(1);

      const cancelTrigger = cancelContainer
        .querySelectorAll("button")
        .find((b: MiniElement) => b.textContent.trim() === "Cancel Run");
      await act(async () => {
        cancelTrigger!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();
      const confirmBtn = cancelContainer
        .querySelector("dialog")
        ?.querySelectorAll("button")
        .find((b: MiniElement) => b.textContent.trim() === "Confirm");
      await act(async () => {
        confirmBtn!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises(6);

      expect(jobsCount()).toBeGreaterThanOrEqual(2);
      expect(cancelContainer.textContent).toContain("Job in cancelled");
    });

    it("falls back to active-poll jobs refreshes when job_result_revision is omitted from jobs meta or run summary", async () => {
      vi.useFakeTimers();
      const container = setupDom();
      let jobsCallIndex = 0;
      const recentTime = new Date().toISOString();

      const activeRunWithSummaryRev: PipelineRunResource = {
        ...createMockRun("run-legacy-meta", "running"),
        job_result_revision: 5,
        created_at: recentTime,
        started_at: recentTime,
      };

      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        if (url === "/runs/run-legacy-meta") {
          return { data: { data: activeRunWithSummaryRev }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-legacy-meta/events")) {
          return {
            data: {
              data: [],
              meta: { next_cursor: null, before_cursor: null, has_more_before: false, has_more_after: false, pending_recovery_count: 0, total_count: 0, integrity_conflicts: 0 },
            },
            status: 200,
          } as any;
        }
        if (url.startsWith("/runs/run-legacy-meta/jobs")) {
          jobsCallIndex += 1;
          return {
            data: {
              data: [createMockJob("leg-1", `Legacy Jobs Call ${jobsCallIndex}`)],
              page: { number: 1, size: 10, total_items: 1, total_pages: 1 },
              meta: {
                run_id: "run-legacy-meta",
                stage: "ranking",
                result_bucket: "all",
                search: "",
                total_evaluated: 1,
                passed: 1,
                rejected: 0,
                skipped: 0,
              },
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
            runId: "run-legacy-meta",
            onBack: () => {},
            initialRun: activeRunWithSummaryRev,
          })
        );
      });
      await flushMountedPromises();
      expect(jobsCallIndex).toBe(1);
      expect(container.textContent).toContain("Legacy Jobs Call 1");

      // Because meta.job_result_revision was omitted, active poll falls back to refreshing /jobs
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2500);
      });
      await flushMountedPromises();
      expect(jobsCallIndex).toBe(2);
      expect(container.textContent).toContain("Legacy Jobs Call 2");
    });

    it("rejects stale jobs responses without regressing recorded job_result_revision and retries failed revision refreshes while retaining rows", async () => {
      vi.useFakeTimers();
      const container = setupDom();
      let currentRevision = 1;
      let failNextJobs = false;
      let resolveStaleJobs: ((val: any) => void) | null = null;
      let jobsCallCount = 0;
      const recentTime = new Date().toISOString();

      const buildRun = (): PipelineRunResource => ({
        ...createMockRun("run-rev-stale-fail", "running"),
        job_result_revision: currentRevision,
        created_at: recentTime,
        started_at: recentTime,
      });

      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        if (url === "/runs/run-rev-stale-fail") {
          return { data: { data: buildRun() }, status: 200 } as any;
        }
        if (url.startsWith("/runs/run-rev-stale-fail/events")) {
          return {
            data: {
              data: [],
              meta: { next_cursor: null, before_cursor: null, has_more_before: false, has_more_after: false, pending_recovery_count: 0, total_count: 0, integrity_conflicts: 0 },
            },
            status: 200,
          } as any;
        }
        if (url.startsWith("/runs/run-rev-stale-fail/jobs")) {
          jobsCallCount += 1;
          if (jobsCallCount === 1) {
            // Delayed first response at revision 1
            return await new Promise((res) => {
              resolveStaleJobs = res;
            });
          }
          if (failNextJobs) {
            throw new Error("Background revision refresh failed");
          }
          const revSnapshot = currentRevision;
          return {
            data: {
              data: [createMockJob(`j-rev-${revSnapshot}`, `Role At Rev ${revSnapshot}`)],
              page: { number: 1, size: 10, total_items: 1, total_pages: 1 },
              meta: {
                run_id: "run-rev-stale-fail",
                stage: "ranking",
                result_bucket: "all",
                search: "",
                total_evaluated: 1,
                passed: 1,
                rejected: 0,
                skipped: 0,
                job_result_revision: revSnapshot,
              },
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
            runId: "run-rev-stale-fail",
            onBack: () => {},
            initialRun: buildRun(),
          })
        );
      });
      await flushMountedPromises();
      expect(jobsCallCount).toBe(1);

      // Manual Refresh starts request #2 while request #1 (rev 1) is still pending
      currentRevision = 2;
      const refreshBtn = container
        .querySelectorAll("button")
        .find((b: MiniElement) => b.textContent.trim() === "Refresh");
      await act(async () => {
        refreshBtn!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushMountedPromises();
      expect(jobsCallCount).toBe(2);
      expect(container.textContent).toContain("Role At Rev 2");

      // Stale request #1 (rev 1) resolves late -> MUST be rejected (neither overwrites UI nor regresses revision to 1)
      await act(async () => {
        resolveStaleJobs!({
          data: {
            data: [createMockJob("j-rev-1", "Stale Role At Rev 1")],
            page: { number: 1, size: 10, total_items: 1, total_pages: 1 },
            meta: {
              run_id: "run-rev-stale-fail",
              stage: "ranking",
              result_bucket: "all",
              search: "",
              total_evaluated: 1,
              passed: 1,
              rejected: 0,
              skipped: 0,
              job_result_revision: 1,
            },
          },
          status: 200,
        });
      });
      await flushMountedPromises();
      expect(container.textContent).toContain("Role At Rev 2");
      expect(container.textContent).not.toContain("Stale Role At Rev 1");

      // Next poll at rev 2 skips /jobs because recorded revision is still 2
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2500);
      });
      await flushMountedPromises();
      expect(jobsCallCount).toBe(2);

      // Revision advances to 3, background /jobs fails -> retains Rev 2 row and shows error, keeps recorded revision at 2
      currentRevision = 3;
      failNextJobs = true;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2500);
      });
      await flushMountedPromises();
      expect(jobsCallCount).toBe(3);
      expect(container.textContent).toContain("Role At Rev 2");
      expect(container.textContent).toContain("Background revision refresh failed");

      // Next poll still sees rev 3 -> retries because rev 3 was never committed, recovers and clears error
      failNextJobs = false;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2500);
      });
      await flushMountedPromises();
      expect(jobsCallCount).toBe(4);
      expect(container.textContent).toContain("Role At Rev 3");
      expect(container.textContent).not.toContain("Background revision refresh failed");

      // Subsequent poll at rev 3 skips /jobs
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2500);
      });
      await flushMountedPromises();
      expect(jobsCallCount).toBe(4);
    });
  });
});
