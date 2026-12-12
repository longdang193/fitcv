import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React, { act } from "react";
import { createRoot, Root } from "react-dom/client";
import { renderToStaticMarkup } from "react-dom/server";
import {
  RunsListPage,
  buildRunsQueryKey,
  RunsPollingCoordinator,
  isRunTerminal,
} from "../features/runs/runs-list";
import { PipelineRunResource, RunBackendStatus } from "../features/runs/types";
import { apiClient, ApiClientError } from "../lib/api-client";
import runsListSource from "../features/runs/runs-list.tsx?raw";

function createRunsMountedDom() {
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
      return { nodeType: 3, nodeValue: String(t), data: String(t), ownerDocument: doc, parentNode: null };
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
    createElement(tag: string) {
      const node: any = {
        nodeType: 1,
        tagName: tag.toUpperCase(),
        nodeName: tag.toUpperCase(),
        children: [] as any[],
        childNodes: [] as any[],
        attributes: {} as Record<string, string>,
        style: {} as Record<string, any>,
        _listeners: {} as Record<string, Array<(ev: any) => void>>,
        ownerDocument: doc,
        parentNode: null as any,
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
          this._listeners[type] = (this._listeners[type] || []).filter((f: any) => f !== fn);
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
          return el === this || this.children.some((c: any) => c.contains(el));
        },
        querySelectorAll(selector: string) {
          const matches: any[] = [];
          const matchNode = (el: any): boolean => {
            if (selector.startsWith(".")) return (el.className || "").split(/\s+/).includes(selector.slice(1));
            if (selector.startsWith("#")) return el.id === selector.slice(1);
            return el.tagName.toLowerCase() === selector.toLowerCase();
          };
          const visit = (el: any) => {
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
      return Object.defineProperties(new FakeHTMLElement(), Object.getOwnPropertyDescriptors(node));
    },
  };
  return doc;
}

async function flushRunsPromises(rounds = 6) {
  for (let i = 0; i < rounds; i += 1) {
    await act(async () => {
      await Promise.resolve();
    });
  }
}

function createMockRun(runId: string, status: RunBackendStatus): PipelineRunResource {
  return {
    run_id: runId,
    run_name: "Run " + runId,
    backend_status: status,
    display_status: status,
    created_at: "2026-09-12T12:00:00Z",
    counts: { total: 10, passed: 5, rejected: 5, skipped: 0, cvs_generated: 2 },
    progress: { completed: 10, total: 10 },
    capabilities: {
      inspect: true,
      cancel: !isRunTerminal(status),
      archive: isRunTerminal(status),
      unarchive: false,
      delete: false,
      export: true,
    },
  };
}

describe("Runs List Polling and Query Identity", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  describe("buildRunsQueryKey", () => {
    it("builds canonical query identity string", () => {
      const key = buildRunsQueryKey("active", "python engineer", 2, 20);
      expect(key).toBe("active::python engineer::2::20::today");
      const rangeKey = buildRunsQueryKey("active", "python engineer", 2, 20, "7d");
      expect(rangeKey).toBe("active::python engineer::2::20::7d");
    });

    it("trims whitespace from search parameter", () => {
      const key1 = buildRunsQueryKey("active", "  lead dev  ", 1, 20);
      const key2 = buildRunsQueryKey("active", "lead dev", 1, 20);
      expect(key1).toBe("active::lead dev::1::20::today");
      expect(key1).toBe(key2);
    });

    it("distinguishes queries across lifecycle views, pages, and filters", () => {
      const activeKey = buildRunsQueryKey("active", "", 1, 20);
      const archivedKey = buildRunsQueryKey("archived", "", 1, 20);
      const p2Key = buildRunsQueryKey("active", "", 2, 20);
      const searchKey = buildRunsQueryKey("active", "data", 1, 20);
      const rangeKey = buildRunsQueryKey("active", "", 1, 20, "30d");

      expect(activeKey).not.toBe(archivedKey);
      expect(activeKey).not.toBe(p2Key);
      expect(activeKey).not.toBe(searchKey);
      expect(activeKey).not.toBe(rangeKey);
    });
  });

  describe("RunsPollingCoordinator", () => {
    afterEach(() => {
      vi.useRealTimers();
    });

    it("enforces single in-flight request and skips overlapping timer ticks", async () => {
      const activeQuery = "active::::1::20";
      let fetchCallCount = 0;
      let resolveFirstFetch: ((val: boolean) => void) | null = null;
      const skippedReasons: string[] = [];

      const coordinator = new RunsPollingCoordinator({
        getQueryKey: () => activeQuery,
        hasActiveRuns: () => true,
        isDocumentVisible: () => true,
        fetchRuns: () => {
          fetchCallCount += 1;
          return new Promise<boolean>((resolve) => {
            resolveFirstFetch = resolve;
          });
        },
        onPollSkipped: (reason) => {
          skippedReasons.push(reason);
        },
      });

      // Start initial poll tick
      const firstTickPromise = coordinator.triggerTick();
      expect(coordinator.isInFlight).toBe(true);
      expect(fetchCallCount).toBe(1);

      // Concurrent second tick must be skipped while first is pending
      const secondTickPromise = coordinator.triggerTick();
      expect(await secondTickPromise).toBe(false);
      expect(fetchCallCount).toBe(1);
      expect(skippedReasons).toContain("in_flight");

      // Resolve first request
      resolveFirstFetch!(true);
      expect(await firstTickPromise).toBe(true);
      expect(coordinator.isInFlight).toBe(false);

      // Subsequent tick now proceeds
      const thirdTickPromise = coordinator.triggerTick();
      expect(fetchCallCount).toBe(2);
      resolveFirstFetch!(true);
      expect(await thirdTickPromise).toBe(true);

      coordinator.destroy();
    });

    it("supersedes obsolete responses when query identity changes during delayed response", async () => {
      let currentQueryKey = "active::::1::20";
      let resolveFirst: ((val: boolean) => void) | null = null;
      let resolveSecond: ((val: boolean) => void) | null = null;

      const coordinator = new RunsPollingCoordinator({
        getQueryKey: () => currentQueryKey,
        hasActiveRuns: () => true,
        isDocumentVisible: () => true,
        fetchRuns: ({ queryKey }) => {
          if (queryKey === "active::::1::20") {
            return new Promise<boolean>((res) => {
              resolveFirst = res;
            });
          }
          return new Promise<boolean>((res) => {
            resolveSecond = res;
          });
        },
      });

      // First query in flight
      const req1Promise = coordinator.load({ showLoading: true, isPolling: false });
      expect(coordinator.isInFlight).toBe(true);

      // Query changes (e.g. user changes search/page)
      currentQueryKey = "active::backend::1::20";
      const req2Promise = coordinator.load({ showLoading: true, isPolling: false });

      // First (delayed) response resolves late
      resolveFirst!(true);
      const req1Result = await req1Promise;
      expect(req1Result).toBe(false); // Obsolete response ignored!

      // Second response resolves
      resolveSecond!(true);
      const req2Result = await req2Promise;
      expect(req2Result).toBe(true); // Newer response accepted!

      coordinator.destroy();
    });

    it("accepts only newest response when same query requests resolve out of order", async () => {
      const queryKey = "active::::1::20";
      let resolveFirst: ((value: string) => void) | null = null;
      let resolveSecond: ((value: string) => void) | null = null;
      const committed: string[] = [];
      const settled: number[] = [];

      const coordinator = new RunsPollingCoordinator({
        getQueryKey: () => queryKey,
        hasActiveRuns: () => true,
        fetchRuns: ({ showLoading }) => showLoading
          ? new Promise<string>((resolve) => { resolveFirst = resolve; })
          : new Promise<string>((resolve) => { resolveSecond = resolve; }),
        onResponse: (value) => committed.push(value as string),
        onSettled: ({ requestId }) => settled.push(requestId),
      });

      const first = coordinator.load({ showLoading: true });
      const second = coordinator.load({ showLoading: false });
      resolveSecond!("new");
      expect(await second).toBe(true);
      resolveFirst!("old");
      expect(await first).toBe(false);
      expect(committed).toEqual(["new"]);
      expect(settled).toEqual([2]);
      coordinator.destroy();
    });

    it("creates a live coordinator after StrictMode setup-cleanup-setup replay", async () => {
      let fetchCount = 0;
      const createCoordinator = () => new RunsPollingCoordinator({
        getQueryKey: () => "active::::1::20",
        hasActiveRuns: () => true,
        isDocumentVisible: () => true,
        fetchRuns: async () => {
          fetchCount += 1;
          return {};
        },
      });

      const firstSetup = createCoordinator();
      firstSetup.start();
      firstSetup.destroy();
      expect(firstSetup.isPolling).toBe(false);

      const secondSetup = createCoordinator();
      secondSetup.start();
      expect(secondSetup.isPolling).toBe(true);
      expect(await secondSetup.triggerTick()).toBe(true);
      expect(fetchCount).toBe(1);
      secondSetup.destroy();
    });

    it("pauses polling when tab is hidden and resumes on visibility restore", async () => {
      vi.useFakeTimers();
      let isVisible = true;
      let tickCount = 0;
      const skippedReasons: string[] = [];

      const coordinator = new RunsPollingCoordinator({
        getQueryKey: () => "active::::1::20",
        hasActiveRuns: () => true,
        isDocumentVisible: () => isVisible,
        fetchRuns: async () => {
          tickCount += 1;
          return true;
        },
        onPollSkipped: (reason) => {
          skippedReasons.push(reason);
        },
        cadenceMs: 1000,
      });

      coordinator.start();
      expect(coordinator.isPolling).toBe(true);

      // Advance 1s while visible -> tick runs
      await vi.advanceTimersByTimeAsync(1000);
      expect(tickCount).toBe(1);

      // Tab hidden
      isVisible = false;
      coordinator.sync();
      expect(coordinator.isPolling).toBe(false);

      // Advance 3s while hidden -> no new requests sent
      await vi.advanceTimersByTimeAsync(3000);
      expect(tickCount).toBe(1);

      // Tab becomes visible again -> resumes immediate request and restarts timer
      isVisible = true;
      coordinator.sync();
      await coordinator.triggerTick();
      expect(tickCount).toBe(2);

      await vi.advanceTimersByTimeAsync(1000);
      expect(tickCount).toBe(3);

      coordinator.destroy();
    });

    it("stops polling when all runs become terminal", async () => {
      const activeRun = createMockRun("run-active", "running");
      const doneRun = createMockRun("run-done", "succeeded");
      expect(isRunTerminal(activeRun.backend_status)).toBe(false);
      expect(isRunTerminal(doneRun.backend_status)).toBe(true);
      vi.useFakeTimers();
      let hasActive = true;
      let tickCount = 0;

      const coordinator = new RunsPollingCoordinator({
        getQueryKey: () => "active::::1::20",
        hasActiveRuns: () => hasActive,
        isDocumentVisible: () => true,
        fetchRuns: async () => {
          tickCount += 1;
          hasActive = false; // Run finished during this fetch
          return true;
        },
        cadenceMs: 1000,
      });

      coordinator.start();
      expect(coordinator.isPolling).toBe(true);

      await vi.advanceTimersByTimeAsync(1000);
      expect(tickCount).toBe(1);
      expect(coordinator.isPolling).toBe(false);

      // Subsequent time advances do not tick
      await vi.advanceTimersByTimeAsync(3000);
      expect(tickCount).toBe(1);

      coordinator.destroy();
    });

    it("cleans up timers and ignores responses on destroy", async () => {
      let resolveFetch: ((val: boolean) => void) | null = null;
      let fetchCalled = false;

      const coordinator = new RunsPollingCoordinator({
        getQueryKey: () => "active::::1::20",
        hasActiveRuns: () => true,
        isDocumentVisible: () => true,
        fetchRuns: () => {
          fetchCalled = true;
          return new Promise<boolean>((resolve) => {
            resolveFetch = resolve;
          });
        },
      });

      coordinator.start();
      const tickPromise = coordinator.triggerTick();
      expect(fetchCalled).toBe(true);

      // Destroy coordinator before fetch resolves
      coordinator.destroy();
      expect(coordinator.isPolling).toBe(false);

      // Resolve late fetch
      resolveFetch!(true);
      const result = await tickPromise;
      expect(result).toBe(false); // Ignored after destroy!

      // New ticks after destroy are rejected
      const nextTick = await coordinator.triggerTick();
      expect(nextTick).toBe(false);
    });

    it("reloads on dateRange changes while retaining stale-response protection during deep-link race", async () => {
      let activeRange = "today";
      let loading = true;
      const committed: string[] = [];
      let resolveToday: ((data: unknown) => void) | null = null;
      let resolve7d: ((data: unknown) => void) | null = null;

      const coordinator = new RunsPollingCoordinator({
        getQueryKey: () => `active::::1::20::${activeRange}`,
        hasActiveRuns: () => true,
        isDocumentVisible: () => true,
        fetchRuns: ({ queryKey }) => {
          if (queryKey === "active::::1::20::today") {
            return new Promise((resolve) => {
              resolveToday = resolve;
            });
          }
          return new Promise((resolve) => {
            resolve7d = resolve;
          });
        },
        onRequestStart: ({ showLoading }) => {
          if (showLoading) loading = true;
        },
        onResponse: (data) => {
          committed.push((data as { tag: string }).tag);
        },
        onSettled: ({ showLoading }) => {
          if (showLoading) loading = false;
        },
      });

      const req1 = coordinator.load({ showLoading: true, isPolling: false });
      expect(loading).toBe(true);

      activeRange = "7d";
      const req2 = coordinator.load({ showLoading: true, isPolling: false });

      resolveToday!({ tag: "stale-today-data" });
      expect(await req1).toBe(false);
      expect(committed).toEqual([]);

      resolve7d!({ tag: "fresh-7d-data" });
      expect(await req2).toBe(true);
      expect(committed).toEqual(["fresh-7d-data"]);
      expect(loading).toBe(false);

      coordinator.destroy();
    });
  });

  describe("RunsListPage Component Rendering", () => {
    it("renders page header, title, and New Run button", () => {
      const markup = renderToStaticMarkup(
        React.createElement(RunsListPage, {
          onSelectRun: () => {},
          view: "active",
          onViewChange: () => {},
          page: 1,
          onPageChange: () => {},
        })
      );

      expect(markup).toContain("Runs");
      expect(markup).toContain("Workspace");
      expect(markup).toContain("Trigger, monitor, cancel, and archive local runs.");
      expect(markup).toContain("New Run");
    });

    it("renders tabs for Active, Archived, and All Runs with search input and DateRangeFilter", () => {
      const markup = renderToStaticMarkup(
        React.createElement(RunsListPage, {
          onSelectRun: () => {},
          view: "active",
          onViewChange: () => {},
          page: 1,
          onPageChange: () => {},
          dateRange: "7d",
          onDateRangeChange: () => {},
        })
      );

      expect(markup).toContain("Active");
      expect(markup).toContain("Archived");
      expect(markup).toContain("All Runs");
      expect(markup).toContain("Search runs by ID, name, input...");
      expect(markup).toContain("role=\"radiogroup\"");
      expect(markup).toContain("Today");
      expect(markup).toContain("24h");
      expect(markup).toContain("7D");
      expect(markup).toContain("30D");
      expect(markup).toContain("All");
    });

    it("keeps DateRangeFilter in a right-aligned row separate from tabs and search", () => {
      expect(runsListSource).toMatch(
        /<div style=\{\{ marginBottom: 16,[\s\S]*?<Tabs[\s\S]*?<DateRangeFilter[\s\S]*?\/>\s*<\/div>\s*<form className="page-search-form"/
      );
    });

    it("offers explicit Show All path in empty state when dateRange is filtered", () => {
      const markup = renderToStaticMarkup(
        React.createElement(RunsListPage, {
          onSelectRun: () => {},
          view: "active",
          onViewChange: () => {},
          page: 1,
          onPageChange: () => {},
          dateRange: "today",
          onDateRangeChange: () => {},
          initialLoading: false,
        })
      );

      expect(markup).toContain("No active runs found for this date range.");
      expect(markup).toContain("Show All");
    });

    it("reloads query when dateRange changes by including dateRange in query effect dependencies", () => {
      expect(runsListSource).toMatch(/useEffect\(\(\)\s*=>\s*\{[\s\S]*?coordinatorRef\.current\?\.load[\s\S]*?\},\s*\[[^\]]*dateRange[^\]]*\]/);
    });
  });

  describe("RunsListPage Failure Settlement, Retry, and Query Isolation", () => {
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
      const doc = createRunsMountedDom();
      globalThis.document = doc;
      globalThis.window = globalThis as any;
      (globalThis as any).HTMLIFrameElement = function HTMLIFrameElement() {};
      (globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;
      return doc.createElement("div");
    }

    it("settles initial failure with Retry without empty state, preserves same-query data on refresh failure, and never shows prior-query data on changed-query failure", async () => {
      vi.useFakeTimers();
      const container = setupDom();
      let failPage1Initial = true;
      let failPage1Poll = false;
      let failPage2 = false;

      const runPage1 = createMockRun("run-p1", "running");
      runPage1.run_name = "Page One Active Run";
      const runPage2 = createMockRun("run-p2", "succeeded");
      runPage2.run_name = "Page Two Historical Run";

      vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
        const parsed = new URL(url, "http://localhost");
        const pageParam = Number(parsed.searchParams.get("page") || "1");
        if (pageParam === 1) {
          if (failPage1Initial) throw new Error("Initial runs load failed");
          if (failPage1Poll) throw new Error("Same-query refresh failed");
          return {
            data: {
              data: [runPage1],
              page: { number: 1, size: 20, total_items: 25, total_pages: 2 },
              meta: { active_count: 25, archived_count: 0, view: "active", search: "", server_time: "2026-12-01T10:00:00Z" },
            },
            status: 200,
          } as any;
        }
        if (pageParam === 2) {
          if (failPage2) throw new Error("Page 2 load failed");
          return {
            data: {
              data: [runPage2],
              page: { number: 2, size: 20, total_items: 25, total_pages: 2 },
              meta: { active_count: 25, archived_count: 0, view: "active", search: "", server_time: "2026-12-01T10:00:00Z" },
            },
            status: 200,
          } as any;
        }
        throw new Error(`Unexpected GET ${url}`);
      });

      const onPageChange = vi.fn();
      await act(async () => {
        root = createRoot(container);
        root.render(
          React.createElement(RunsListPage, {
            onSelectRun: () => {},
            view: "active",
            onViewChange: () => {},
            page: 1,
            onPageChange,
          })
        );
      });
      await flushRunsPromises();

      // 1. Initial failure settles loading, offers Retry, and does not show empty state
      expect(container.querySelector(".loading-state")).toBeNull();
      expect(container.textContent).not.toContain("No active runs found");
      expect(container.textContent).toContain("Initial runs load failed");
      const initialRetryBtn = container
        .querySelectorAll("button")
        .find((b: any) => b.textContent.trim() === "Retry");
      expect(initialRetryBtn).toBeDefined();

      // Retry succeeds -> renders page 1 run and clears error
      failPage1Initial = false;
      await act(async () => {
        initialRetryBtn!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushRunsPromises();

      expect(container.textContent).toContain("Page One Active Run");
      expect(container.textContent).not.toContain("Initial runs load failed");

      // 2. Same-query/page refresh failure preserves page 1 row and offers Retry
      failPage1Poll = true;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1000);
      });
      await flushRunsPromises();

      expect(container.textContent).toContain("Page One Active Run");
      expect(container.textContent).toContain("Same-query refresh failed");
      const refreshRetryBtn = container
        .querySelectorAll("button")
        .find((b: any) => b.textContent.trim() === "Retry");
      expect(refreshRetryBtn).toBeDefined();

      // Retry same-query clears error
      failPage1Poll = false;
      await act(async () => {
        refreshRetryBtn!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushRunsPromises();
      expect(container.textContent).toContain("Page One Active Run");
      expect(container.textContent).not.toContain("Same-query refresh failed");

      // 3. Page 2 fails -> NEVER shows Page One Active Run under page 2, settles loading, offers Retry
      failPage2 = true;
      await act(async () => {
        root!.render(
          React.createElement(RunsListPage, {
            onSelectRun: () => {},
            view: "active",
            onViewChange: () => {},
            page: 2,
            onPageChange,
          })
        );
      });
      await flushRunsPromises();

      expect(container.querySelector(".loading-state")).toBeNull();
      expect(container.textContent).not.toContain("Page One Active Run");
      expect(container.textContent).toContain("Page 2 load failed");
      const page2RetryBtn = container
        .querySelectorAll("button")
        .find((b: any) => b.textContent.trim() === "Retry");
      expect(page2RetryBtn).toBeDefined();

      // Retry page 2 succeeds
      failPage2 = false;
      await act(async () => {
        page2RetryBtn!.dispatchEvent({ type: "click", bubbles: true });
      });
      await flushRunsPromises();
      expect(container.textContent).toContain("Page Two Historical Run");
      expect(container.textContent).not.toContain("Page 2 load failed");
    });

    it("shows malformed success responses as response errors without misreporting HTTP 200", async () => {
      const container = setupDom();
      vi.spyOn(apiClient, "get").mockRejectedValue(
        new ApiClientError(200, "unexpected_redirect", "Request was redirected to HTML.")
      );

      await act(async () => {
        root = createRoot(container);
        root.render(React.createElement(RunsListPage, {
          onSelectRun: () => {},
          view: "active",
          onViewChange: () => {},
          page: 1,
          onPageChange: () => {},
        }));
      });
      await flushRunsPromises();

      const diagnostics = container.querySelector(".runs-error-diagnostics");
      expect(diagnostics?.textContent).toContain("Unexpected server response");
      expect(diagnostics?.textContent).toContain("unexpected_redirect");
      expect(diagnostics?.textContent).not.toContain("HTTP 200");
    });

    it("keeps HTTP failure and retry visible when the API error code is malformed", async () => {
      const container = setupDom();
      vi.spyOn(apiClient, "get").mockRejectedValue(
        new ApiClientError(500, { secret: "private" } as unknown as string, "Run list failed.")
      );

      await act(async () => {
        root = createRoot(container);
        root.render(React.createElement(RunsListPage, {
          onSelectRun: () => {},
          view: "active",
          onViewChange: () => {},
          page: 1,
          onPageChange: () => {},
        }));
      });
      await flushRunsPromises();

      const diagnostics = container.querySelector(".runs-error-diagnostics");
      expect(diagnostics?.textContent).toContain("HTTP error response");
      expect(diagnostics?.textContent).toContain("HTTP 500");
      expect(diagnostics?.textContent).not.toContain("private");
      const buttons = Array.from(container.querySelectorAll("button") as NodeListOf<HTMLButtonElement>);
      expect(buttons.some(button => button.textContent?.trim() === "Retry")).toBe(true);
    });
  });
});
