import { InputSummaryCard } from "../features/run-detail/components/InputSummaryCard";
import { RunDetailPage } from "../features/run-detail/run-detail-page";
import { PipelineRunResource, RunJobItem } from "../features/runs/types";
import { describe, it, expect, vi, beforeEach } from "vitest";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import {
  buildRunsErrorDiagnostics,
  fetchRuns,
  fetchRun,
  fetchRunStages,
  fetchRunJobs,
  fetchRunEvents,
  reconcileRun,
  recoverRunEvents,
  triggerRun,
  cancelRun,
  archiveRun,
  unarchiveRun,
  previewDeleteArchivedRuns,
  deleteArchivedRuns,
  downloadDebugBundle,
  exportRunJobsCsv,
  exportRunJobsFull,
  generateIdempotencyKey,
  extractRequiredJobSkills,
  extractJobSkillsDisplay,
} from "../features/runs/api";
import { JobSkillChips } from "../features/runs/job-skill-chips";
import { apiClient, ApiClientError } from "../lib/api-client";
import { discoverFeatureRoutes, matchRoute } from "../app/route-registry";
import { parseRunSourceIds, parseRunsRoute } from "../features/runs/route";
import { EventConsole } from "../features/run-detail/components/EventConsole";
import { PROVIDER_SETTINGS_HREF, RunErrorAction } from "../features/runs/new-run-dialog";
import {
  formatRunsErrorDiagnostics,
  isDistinctStatusDetail,
  isRunTerminal,
} from "../features/runs/runs-list";
import { isRunPollingActive } from "../features/runs/types";
import { DataTable } from "../components/table";

describe("runs feature route and api slice", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("classifies HTTP failures separately from malformed or redirected success responses", () => {
    expect(buildRunsErrorDiagnostics(
      new ApiClientError(500, "runs_list_failed", "Runs failed."),
      "/runs?search=private",
      "2026-12-12T12:00:00.000Z"
    )).toEqual({
      kind: "http_error",
      status: 500,
      code: "runs_list_failed",
      path: "/runs",
      occurredAt: "2026-12-12T12:00:00.000Z",
    });

    for (const code of ["invalid_json_response", "unexpected_redirect", "invalid_response_format"]) {
      const diagnostics = buildRunsErrorDiagnostics(
        new ApiClientError(200, code, "The response could not be read."),
        "/runs?search=private",
        "2026-12-12T12:00:00.000Z"
      );
      expect(diagnostics).toEqual({
        kind: "response_error",
        code,
        path: "/runs",
        occurredAt: "2026-12-12T12:00:00.000Z",
      });
      expect("status" in diagnostics).toBe(false);
    }

    expect(buildRunsErrorDiagnostics(
      new TypeError("Failed to fetch"),
      "/runs?search=private",
      "2026-12-12T12:00:00.000Z"
    )).toEqual({
      kind: "network_error",
      path: "/runs",
      occurredAt: "2026-12-12T12:00:00.000Z",
    });
  });

  it("labels rejected fetches as transport failures without assuming a proxy", () => {
    const failure = new TypeError("Failed to fetch");
    Object.defineProperty(failure, "requestId", { value: "a".repeat(32) });
    const diagnostics = buildRunsErrorDiagnostics(failure);

    expect(formatRunsErrorDiagnostics(diagnostics)).toContain("Network / transport failure");
    expect(formatRunsErrorDiagnostics(diagnostics)).not.toContain("proxy");
    expect(formatRunsErrorDiagnostics(diagnostics)).toContain(`Request ID: ${"a".repeat(32)}`);
  });

  it("classifies malformed Runs list payloads as unusable success responses", async () => {
    const invalidPayloads = [
      { data: [null], page: { number: 1, size: 20, total_items: 0, total_pages: 1 } },
      { data: [], page: { number: "first", size: 20, total_items: 0, total_pages: 1 } },
      { data: null, page: { number: 1, size: 20, total_items: 0, total_pages: 1 } },
    ];
    const getSpy = vi.spyOn(apiClient, "get");

    for (const payload of invalidPayloads) {
      getSpy.mockResolvedValueOnce({ data: payload, status: 200 } as any);
      let caught: unknown;
      try {
        await fetchRuns({ search: "private-query" });
      } catch (error) {
        caught = error;
      }

      expect(caught).toBeInstanceOf(ApiClientError);
      expect(buildRunsErrorDiagnostics(caught, "/runs?search=private-query")).toMatchObject({
        kind: "response_error",
        code: "invalid_response_format",
        path: "/runs",
      });
      expect(buildRunsErrorDiagnostics(caught, "/runs?search=private-query")).not.toHaveProperty("status");
    }
  });

  it("omits malformed and non-code API values from diagnostics", () => {
    const nonString = new ApiClientError(500, { secret: "private" } as unknown as string, "Server failed.");
    const arbitrary = new ApiClientError(500, "private request body <script>", "Server failed.");

    expect(buildRunsErrorDiagnostics(nonString)).toEqual(expect.objectContaining({
      kind: "http_error",
      status: 500,
      path: "/runs",
    }));
    expect(buildRunsErrorDiagnostics(nonString)).not.toHaveProperty("code");
    expect(buildRunsErrorDiagnostics(arbitrary)).not.toHaveProperty("code");
  });

  it("treats only completed run statuses as terminal", () => {
    expect(isRunTerminal("succeeded")).toBe(true);
    expect(isRunTerminal("failed")).toBe(true);
    expect(isRunTerminal("cancelled")).toBe(true);
    expect(isRunTerminal("queued")).toBe(false);
    expect(isRunTerminal("running")).toBe(false);
    expect(isRunTerminal("awaiting_continue")).toBe(false);
    expect(isRunTerminal("cancelling")).toBe(false);
  });

  it("hides status details that duplicate badge labels", () => {
    expect(isDistinctStatusDetail("succeeded", "Succeeded")).toBe(false);
    expect(isDistinctStatusDetail(" Succeeded ", "Succeeded")).toBe(false);
    expect(isDistinctStatusDetail("Processing screening", "Running")).toBe(true);
    expect(isDistinctStatusDetail(null, "Succeeded")).toBe(false);
    expect(isDistinctStatusDetail("awaiting_continue", "Awaiting Continue")).toBe(false);
  });

  it("polls only runs that can make execution progress", () => {
    expect(isRunPollingActive("queued")).toBe(true);
    expect(isRunPollingActive("running")).toBe(true);
    expect(isRunPollingActive("cancelling")).toBe(true);
    expect(isRunPollingActive("awaiting_continue")).toBe(false);
    expect(isRunPollingActive("succeeded")).toBe(false);
  });

  it("registers and matches runs feature route", () => {
    const routes = discoverFeatureRoutes();
    const runRoute = routes.find((r) => r.id === "runs");
    expect(runRoute).toBeDefined();
    expect(runRoute?.path).toBe("#/runs");
    expect(runRoute?.group).toBe("workspace");

    const matched = matchRoute("#/runs?view=archived", routes);
    expect(matched.id).toBe("runs");

    const matchedDetail = matchRoute("#/runs?run_id=run-101", routes);
    expect(matchedDetail.id).toBe("runs");
  });

  it("parses Runs route hash with date_range default and values", () => {
    expect(parseRunsRoute("#/runs")).toEqual({
      view: "active",
      page: 1,
      selectedRunId: null,
      dateRange: "today",
      initialScanIds: [],
    });

    expect(parseRunsRoute("#/runs?view=archived&page=2&date_range=7d&run_id=run-1")).toEqual({
      view: "archived",
      page: 2,
      selectedRunId: "run-1",
      dateRange: "7d",
      initialScanIds: [],
    });

    expect(parseRunsRoute("#/runs?date_range=invalid")).toEqual({
      view: "active",
      page: 1,
      selectedRunId: null,
      dateRange: "today",
      initialScanIds: [],
    });
  });

  it("fetches runs collection with date_range and timezone query parameters", async () => {
    const mockResponse = {
      data: {
        data: [],
        page: { number: 1, size: 20, total_items: 0, total_pages: 1 },
        meta: { active_count: 0, archived_count: 0, view: "active" },
      },
      status: 200,
    };

    const getSpy = vi.spyOn(apiClient, "get").mockResolvedValueOnce(mockResponse as any);

    await fetchRuns({
      view: "active",
      page: 1,
      page_size: 20,
      date_range: "30d",
      timezone: "Europe/Berlin",
    });

    expect(getSpy).toHaveBeenCalledWith(
      "/runs?view=active&page=1&page_size=20&date_range=30d&timezone=Europe%2FBerlin"
    );
  });

  it("parses scan IDs handed off from Scan outputs", () => {
    expect(parseRunSourceIds("#/runs?scan_ids=scan-1&scan_ids=scan%2F2&scan_ids=%20"))
      .toEqual(["scan-1", "scan/2"]);
  });

  it("generates unique idempotency keys", () => {
    const key1 = generateIdempotencyKey();
    const key2 = generateIdempotencyKey();
    expect(key1).toBeTruthy();
    expect(key2).toBeTruthy();
    expect(key1).not.toBe(key2);
  });

  it("links run readiness actions to provider settings and preserves action text", () => {
    expect(PROVIDER_SETTINGS_HREF).toBe("/app/#/settings/api-providers");
    expect(matchRoute(new URL(PROVIDER_SETTINGS_HREF, "http://localhost").hash, discoverFeatureRoutes()).id).toBe("api-providers");
    const markup = renderToStaticMarkup(
      React.createElement(RunErrorAction, {
        code: "local_readiness_required",
        action: "Configure an API provider before launching a run.",
      })
    );

    expect(markup).toBe(
      `<a href="${PROVIDER_SETTINGS_HREF}">Configure an API provider before launching a run.</a>`
    );
    expect(
      renderToStaticMarkup(
        React.createElement(RunErrorAction, { code: "local_readiness_required", action: null })
      )
    ).toBe(`<a href="${PROVIDER_SETTINGS_HREF}">Open provider settings</a>`);
    expect(
      renderToStaticMarkup(
        React.createElement(RunErrorAction, { code: "other_error", action: "Retry the request." })
      )
    ).toBe(`<a href="${PROVIDER_SETTINGS_HREF}">Retry the request.</a>`);
  });

  it("fetches runs collection with query parameters", async () => {
    const mockResponse = {
      data: {
        data: [
          {
            run_id: "run-001",
            run_name: "Production Run",
            backend_status: "running",
            display_status: "Running",
            status_detail: "Processing screening",
            created_at: "2026-08-30T12:00:00Z",
            counts: { total: 10, passed: 4, rejected: 1, skipped: 0, cvs_generated: 0 },
            progress: { completed: 5, total: 10 },
            capabilities: {
              inspect: true,
              cancel: true,
              archive: false,
              unarchive: false,
              delete: false,
              export: true,
            },
          },
        ],
        page: { number: 1, size: 20, total_items: 1, total_pages: 1 },
        meta: { active_count: 1, archived_count: 0, view: "active", search: "", server_time: "2026-08-30T12:00:00Z" },
      },
      status: 200,
    };

    const getSpy = vi.spyOn(apiClient, "get").mockResolvedValueOnce(mockResponse as any);

    const result = await fetchRuns({
      view: "active",
      search: "Production",
      page: 1,
      page_size: 20,
    });

    expect(getSpy).toHaveBeenCalledWith("/runs?view=active&search=Production&page=1&page_size=20");
    expect(result.data.length).toBe(1);
    expect(result.data[0].run_id).toBe("run-001");
    expect(result.data[0].counts.total).toBe(10);
  });

  it("normalizes canonical nested pagination for runs", async () => {
    vi.spyOn(apiClient, "get").mockResolvedValueOnce({
      data: {
        data: [{
          run_id: "run-1",
          run_name: "Run 1",
          backend_status: "succeeded",
          display_status: "Succeeded",
          created_at: "2026-09-04T00:00:00Z",
          counts: { total: 0, passed: 0, rejected: 0, cvs_generated: 0 },
          progress: { completed: 0, total: 0 },
          capabilities: {
            inspect: true, cancel: false, archive: true, unarchive: false, delete: false, export: true,
          },
        }],
        page: { number: 2, size: 20, total_items: 21, total_pages: 2 },
        meta: { active_count: 21, archived_count: 0, view: "active", search: "", server_time: "2026-09-04T00:00:00Z" },
      },
      status: 200,
    } as any);

    const result = await fetchRuns({ view: "active", page: 2, page_size: 20 });
    expect(result.page).toBe(2);
    expect(result.page_size).toBe(20);
    expect(result.total_items).toBe(21);
    expect(result.total_pages).toBe(2);
  });

  it("rejects malformed run rows before the list can render them", async () => {
    vi.spyOn(apiClient, "get").mockResolvedValueOnce({
      data: {
        data: [{
          run_id: "run-malformed",
          backend_status: "running",
          display_status: "Running",
          created_at: "2026-09-04T00:00:00Z",
          counts: { total: 0, passed: 0, rejected: 0, cvs_generated: 0 },
          progress: { completed: 0, total: 0 },
        }],
        page: { number: 1, size: 20, total_items: 1, total_pages: 1 },
      },
      status: 200,
    } as any);

    await expect(fetchRuns()).rejects.toThrow("Invalid runs response.");
  });

  it("rejects malformed display fields and nested source records before rendering", async () => {
    const validRun = {
      run_id: "run-validation",
      run_name: "Validation Run",
      backend_status: "running",
      display_status: "Running",
      created_at: "2026-09-04T00:00:00Z",
      counts: { total: 0, passed: 0, rejected: 0, cvs_generated: 0 },
      progress: { completed: 0, total: 0 },
      capabilities: {
        inspect: true, cancel: false, archive: false, unarchive: false, delete: false, export: true,
      },
    };
    const malformedRows = [
      { run_name: { text: "not a string" } },
      { status_detail: { text: "not a string" } },
      { input: { sources: [null] } },
      { input: { sources: [{ type: "upload", filename: { text: "not a string" } }] } },
      { debug_bundle: { run_id: "run-validation", status: ["available"] } },
    ];
    const getSpy = vi.spyOn(apiClient, "get");

    for (const malformed of malformedRows) {
      getSpy.mockResolvedValueOnce({
        data: {
          data: [{ ...validRun, ...malformed }],
          page: { number: 1, size: 20, total_items: 1, total_pages: 1 },
        },
        status: 200,
      } as any);

      await expect(fetchRuns()).rejects.toThrow("Invalid runs response.");
    }
  });

  it("fetches single run detail", async () => {
    const mockDetail = {
      data: {
        run_id: "run-002",
        run_name: "Single Run Detail",
        backend_status: "succeeded",
        display_status: "Succeeded",
        created_at: "2026-08-30T12:00:00Z",
        counts: { total: 5, passed: 5, rejected: 0, skipped: 0, cvs_generated: 5 },
        progress: { completed: 5, total: 5 },
        capabilities: {
          inspect: true,
          cancel: false,
          archive: true,
          unarchive: false,
          delete: false,
          export: true,
        },
        stages: [
          { stage_id: "enrichment", label: "Enrichment", ordinal: 1, status: "succeeded" },
          { stage_id: "screening", label: "Screening", ordinal: 2, status: "succeeded" },
          { stage_id: "shortlisting", label: "Shortlisting", ordinal: 3, status: "succeeded" },
          { stage_id: "ranking", label: "Ranking", ordinal: 4, status: "succeeded" },
          { stage_id: "cv-generation", label: "CV Generation", ordinal: 5, status: "succeeded" },
        ],
      },
      status: 200,
    };

    const getSpy = vi.spyOn(apiClient, "get").mockResolvedValueOnce(mockDetail as any);

    const res = await fetchRun("run-002");
    expect(getSpy).toHaveBeenCalledWith("/runs/run-002");
    expect(res.run_id).toBe("run-002");
    expect(res.stages?.length).toBe(5);
  });

  it("rejects malformed optional detail metadata instead of passing it to rendering", async () => {
    vi.spyOn(apiClient, "get").mockResolvedValueOnce({
      data: {
        data: {
          run_id: "run-bad-detail",
          backend_status: "succeeded",
          display_status: "Succeeded",
          created_at: "2026-09-04T00:00:00Z",
          counts: { total: 0, passed: 0, rejected: 0, cvs_generated: 0 },
          progress: { completed: 0, total: 0 },
          capabilities: {
            inspect: true, cancel: false, archive: true, unarchive: false, delete: false, export: true,
          },
          debug_bundle: { run_id: "run-bad-detail", status: "unexpected" },
        },
      },
      status: 200,
    } as any);

    await expect(fetchRun("run-bad-detail")).rejects.toThrow("Invalid run details response.");
  });

  it("fetches run stages endpoint", async () => {
    const mockStages = {
      data: [
        { stage_id: "enrichment", label: "Enrichment", ordinal: 1, status: "succeeded" },
        { stage_id: "screening", label: "Screening", ordinal: 2, status: "running" },
      ],
      status: 200,
    };

    const getSpy = vi.spyOn(apiClient, "get").mockResolvedValueOnce(mockStages as any);

    const res = await fetchRunStages("run-003");
    expect(getSpy).toHaveBeenCalledWith("/runs/run-003/stages");
    expect(res.length).toBe(2);
  });

  it("fetches run jobs with filter parameters", async () => {
    const mockJobsResponse = {
      data: {
        data: [
          {
            run_job_id: "job-1",
            job_id: "ext-1",
            title: "Software Engineer",
            company: "Acme",
            current_stage_id: "screening",
            status: "passed",
            result_bucket: "passed",
            bookmarked: false,
            rating: 5,
            interest_rating: 3,
            rating_contract_revision: "application-interest-v1",
            capabilities: { bookmark: true, rate: true, cv_generate: true },
            cv_versions_count: 1,
          },
        ],
        page: { number: 1, size: 50, total_items: 1, total_pages: 1 },
        meta: {
          run_id: "run-004",
          stage: "screening",
          result_bucket: "passed",
          search: "Software",
          sort: "score_desc",
          total_evaluated: 1,
          passed: 1,
          rejected: 0,
          skipped: 0,
        },
      },
      status: 200,
    };

    const getSpy = vi.spyOn(apiClient, "get").mockResolvedValueOnce(mockJobsResponse as any);

    const res = await fetchRunJobs("run-004", {
      page: 1,
      page_size: 50,
      stage: "screening",
      result_bucket: "passed",
      search: "Software",
      sort: "score_desc",
      job_title_include: ["AI", "Data Scientist"],
      job_title_exclude: ["duales"],
    });

    expect(getSpy).toHaveBeenCalledWith("/runs/run-004/jobs?page=1&page_size=50&search=Software&stage=screening&result_bucket=passed&sort=score_desc&job_title_include=AI&job_title_include=Data+Scientist&job_title_exclude=duales");
    expect(res.data.length).toBe(1);
    expect(res.data[0].title).toBe("Software Engineer");
    expect(res.data[0].bookmarked).toBe(false);
    expect(res.data[0].capabilities).toEqual({ bookmark: true, cv_generate: true });
    expect(res.data[0]).not.toHaveProperty("rating");
    expect(res.data[0]).not.toHaveProperty("interest_rating");
    expect(res.data[0]).not.toHaveProperty("rating_contract_revision");
  });

  it("normalizes nested job pagination and required skills aliases", async () => {
    const getSpy = vi.spyOn(apiClient, "get").mockResolvedValueOnce({
      data: {
        data: [{ required_skills: [{ name: "Python" }, "SQL"] }],
        page: { number: 2, size: 20, total_items: 41, total_pages: 3 },
      },
      status: 200,
    } as any);

    const result = await fetchRunJobs("run-normalized", { page: 2, page_size: 20 });

    expect(result.data[0].skills).toEqual(["Python", "SQL"]);
    expect(result.page).toBe(2);
    expect(result.page_size).toBe(20);
    expect(result.total_items).toBe(41);
    expect(result.total_pages).toBe(3);
    expect(getSpy).toHaveBeenCalledWith("/runs/run-normalized/jobs?page=2&page_size=20");
  });

  it("rejects invalid pagination metadata", async () => {
    vi.spyOn(apiClient, "get").mockResolvedValueOnce({
      data: {
        data: [{ required_skills: "Python; SQL\nAirflow" }],
        page: { number: Number.NaN, size: Number.NaN, total_items: Number.NaN, total_pages: Number.NaN },
      },
      status: 200,
    } as any);

    await expect(fetchRunJobs("run-finite")).rejects.toThrow("Invalid pagination envelope.");
  });

  it("fetches run events with cursor pagination", async () => {
    const mockEventsResponse = {
      data: {
        data: [
          {
            event_id: "ev-1",
            time: "2026-08-30T12:00:01Z",
            stage_id: "screening",
            level: "info",
            operation: "screening",
            state: "recorded",
            message: "Screening completed for 10 jobs",
          },
        ],
        meta: {
          run_id: "run-005",
          cursor: "c-0",
          next_cursor: "c-1",
          total_count: 1,
          integrity_conflicts: 0,
        },
      },
      status: 200,
    };

    const getSpy = vi.spyOn(apiClient, "get").mockResolvedValueOnce(mockEventsResponse as any);

    const res = await fetchRunEvents("run-005", "c-0", 100);
    expect(getSpy).toHaveBeenCalledWith("/runs/run-005/events?cursor=c-0&limit=100");
    expect(res.events.length).toBe(1);
    expect(res.next_cursor).toBe("c-1");
  });

  it("fetches recent and older run events with direction=before and recovery metadata", async () => {
    const getSpy = vi.spyOn(apiClient, "get")
      .mockResolvedValueOnce({
        data: {
          data: [
            {
              event_id: "ev-90",
              time: "2026-08-30T12:00:90Z",
              stage_id: "ranking",
              level: "info",
              operation: "ranking",
              state: "progress",
              message: "Latest batch",
            },
          ],
          meta: {
            run_id: "run-005",
            cursor: null,
            next_cursor: null,
            before_cursor: "b-90",
            has_more_before: true,
            has_more_after: false,
            pending_recovery_count: 2,
            total_count: 15,
            integrity_conflicts: 1,
          },
        },
        status: 200,
      } as any)
      .mockResolvedValueOnce({
        data: {
          data: [
            {
              event_id: "ev-1",
              time: "2026-08-30T12:00:01Z",
              stage_id: "enrichment",
              level: "info",
              operation: "enrichment",
              state: "progress",
              message: "Oldest exact tail",
            },
          ],
          meta: {
            run_id: "run-005",
            cursor: "b-90",
            next_cursor: null,
            before_cursor: null,
            has_more_before: false,
            has_more_after: false,
            pending_recovery_count: 0,
            total_count: 15,
            integrity_conflicts: 1,
          },
        },
        status: 200,
      } as any);

    const recent = await fetchRunEvents("run-005", { direction: "before", limit: 100 });
    expect(getSpy).toHaveBeenNthCalledWith(1, "/runs/run-005/events?limit=100&direction=before");
    expect(recent.before_cursor).toBe("b-90");
    expect(recent.has_more_before).toBe(true);
    expect(recent.has_more_after).toBe(false);
    expect(recent.pending_recovery_count).toBe(2);
    expect(recent.total_count).toBe(15);
    expect(recent.integrity_conflicts).toBe(1);

    const older = await fetchRunEvents("run-005", { cursor: "b-90", direction: "before", limit: 100 });
    expect(getSpy).toHaveBeenNthCalledWith(2, "/runs/run-005/events?cursor=b-90&limit=100&direction=before");
    expect(older.before_cursor).toBeNull();
    expect(older.has_more_before).toBe(false);
  });

  it("rejects malformed event direction/recovery metadata and supports reconcile and event recovery posts", async () => {
    vi.spyOn(apiClient, "get").mockResolvedValueOnce({
      data: {
        data: [],
        meta: {
          next_cursor: null,
          has_more_before: "yes",
          pending_recovery_count: 0,
          total_count: 0,
          integrity_conflicts: 0,
        },
      },
      status: 200,
    } as any);

    await expect(fetchRunEvents("run-bad-meta")).rejects.toThrow("Invalid events response.");

    const postSpy = vi.spyOn(apiClient, "post")
      .mockResolvedValueOnce({
        data: {
          data: {
            run_id: "run-rec-1",
            run_name: "Reconciled",
            backend_status: "failed",
            display_status: "Failed",
            created_at: "2026-08-30T12:00:00Z",
            counts: { total: 0, passed: 0, rejected: 0, skipped: 0, cvs_generated: 0 },
            progress: { completed: 0, total: 5 },
            capabilities: { inspect: true, cancel: false, archive: true, unarchive: false, delete: false, export: false },
          },
          meta: { reconciliation: "checked" },
        },
        status: 200,
      } as any)
      .mockResolvedValueOnce({
        data: { data: { recovered: 3, pending: 0, diagnostics: [] } },
        status: 200,
      } as any);

    const reconciled = await reconcileRun("run-rec-1");
    expect(postSpy).toHaveBeenNthCalledWith(1, "/runs/run-rec-1/reconcile");
    expect(reconciled.reconciliation).toBe("checked");
    expect(reconciled.run.backend_status).toBe("failed");

    const recovered = await recoverRunEvents("run-rec-1");
    expect(postSpy).toHaveBeenNthCalledWith(2, "/runs/run-rec-1/events/recover");
    expect(recovered).toEqual({ recovered: 3, pending: 0, diagnostics: [] });
  });

  it("triggers a new run with formData and idempotency key", async () => {
    const formData = new FormData();
    formData.append("profile_id", "prof-1");
    formData.append("run_name", "Test Trigger");

    const mockRun = {
      data: {
        run_id: "run-new-1",
        run_name: "Test Trigger",
        backend_status: "queued",
        display_status: "Running",
        created_at: "2026-08-30T12:00:00Z",
        counts: { total: 0, passed: 0, rejected: 0, skipped: 0, cvs_generated: 0 },
        progress: { completed: 0, total: 0 },
        capabilities: { inspect: true, cancel: true, archive: false, unarchive: false, delete: false, export: false },
      },
      status: 201,
    };

    const postSpy = vi.spyOn(apiClient, "post").mockResolvedValueOnce(mockRun as any);

    const res = await triggerRun(formData, "fixed-idem-key");
    expect(postSpy).toHaveBeenCalledWith("/runs", formData, { idempotencyKey: "fixed-idem-key" });
    expect(res.run_id).toBe("run-new-1");
  });

  it("triggers cancel, archive, and unarchive actions", async () => {
    const mockRun = {
      data: {
        run_id: "run-act-1",
        run_name: "Action Run",
        backend_status: "cancelling",
        display_status: "Running",
        capabilities: { inspect: true, cancel: false, archive: false, unarchive: false, delete: false, export: true },
      },
      status: 200,
    };

    const postSpy = vi.spyOn(apiClient, "post").mockResolvedValue(mockRun as any);

    await cancelRun("run-act-1");
    expect(postSpy).toHaveBeenCalledWith("/runs/run-act-1/actions/cancel");

    await archiveRun("run-act-1");
    expect(postSpy).toHaveBeenCalledWith("/runs/run-act-1/actions/archive");

    await unarchiveRun("run-act-1");
    expect(postSpy).toHaveBeenCalledWith("/runs/run-act-1/actions/unarchive");
  });

  it("handles preview and delete for archived runs", async () => {
    const mockPreview = {
      data: {
        requested_run_ids: ["run-arch-1"],
        eligible_run_ids: ["run-arch-1"],
        blocked_run_ids: [],
        missing_run_ids: [],
        state_tokens: ["token-1"],
        preview_revision: "prev-rev-1",
      },
      status: 200,
    };

    const mockDeleteResult = {
      data: {
        deleted_count: 1,
        run_ids: ["run-arch-1"],
      },
      status: 200,
    };

    const postSpy = vi
      .spyOn(apiClient, "post")
      .mockResolvedValueOnce(mockPreview as any)
      .mockResolvedValueOnce(mockDeleteResult as any);

    const preview = await previewDeleteArchivedRuns(["run-arch-1"]);
    expect(postSpy).toHaveBeenCalledWith("/runs/actions/delete-archived/preview", {
      run_ids: ["run-arch-1"],
    });
    expect(preview.eligible_run_ids).toEqual(["run-arch-1"]);

    const deleteRes = await deleteArchivedRuns(["run-arch-1"], preview.preview_revision, "idem-del");
    expect(postSpy).toHaveBeenCalledWith(
      "/runs/actions/delete-archived",
      { run_ids: ["run-arch-1"], preview_revision: "prev-rev-1" },
      { idempotencyKey: "idem-del" }
    );
    expect(deleteRes.deleted_count).toBe(1);
  });

  it("downloads debug bundle and exports CSV", async () => {
    const downloadSpy = vi.spyOn(apiClient, "download").mockResolvedValue(undefined);

    await downloadDebugBundle("run-dbg-1");
    expect(downloadSpy).toHaveBeenCalledWith("/runs/run-dbg-1/debug-bundle", "fitcv-run-run-dbg-1-debug.zip");

    await exportRunJobsCsv("run-dbg-1", {
      stage: "screening",
      result_bucket: "passed",
      search: "Engineer",
      sort: "title_asc",
      job_title_include: ["AI"],
      job_title_exclude: ["duales"],
    });
    expect(downloadSpy).toHaveBeenCalledWith(
      "/runs/run-dbg-1/jobs/export.csv?search=Engineer&stage=screening&result_bucket=passed&sort=title_asc&job_title_include=AI&job_title_exclude=duales",
      "fitcv-run-run-dbg-1-jobs.csv"
    );

    await exportRunJobsFull("run-dbg-1", {
      stage: "screening",
      result_bucket: "passed",
      search: "Engineer",
      sort: "title_asc",
      job_title_include: ["AI"],
      job_title_exclude: ["duales"],
    });
    expect(downloadSpy).toHaveBeenCalledWith(
      "/runs/run-dbg-1/jobs/export.full.zip?search=Engineer&stage=screening&result_bucket=passed&sort=title_asc&job_title_include=AI&job_title_exclude=duales",
      "fitcv-run-run-dbg-1-full-export.zip"
    );
  });

  it("keeps retained rows mounted while table refresh is busy", () => {
    const markup = renderToStaticMarkup(
      React.createElement(DataTable, {
        columns: [{ key: "name", header: "Name" }],
        data: [{ id: "run-1", name: "Retained run" }],
        keyField: "id",
        busy: true,
      })
    );

    expect(markup).toContain('aria-busy="true"');
    expect(markup).toContain("Retained run");
    expect(markup).toContain("Refreshing...");
  });
it("guards against invalid or object page parameter serialization in fetchRunJobs", async () => {
    const mockResponse = {
      data: {
        data: [],
        page: { number: 1, size: 10, total_items: 0, total_pages: 1 },
      },
      status: 200,
    };
    const getSpy = vi.spyOn(apiClient, "get").mockResolvedValue(mockResponse as any);

    // Test with object passed as page (e.g., event object or corrupted state)
    await fetchRunJobs("run-page-test", { page: {} as any });
    expect(getSpy).toHaveBeenCalledWith("/runs/run-page-test/jobs?page=1");
    expect(getSpy.mock.calls[0][0]).not.toContain("[object");

    getSpy.mockClear();

    // Test with valid number
    await fetchRunJobs("run-page-test", { page: 3 });
    expect(getSpy).toHaveBeenCalledWith("/runs/run-page-test/jobs?page=3");
  });

  it("labels technology evidence without converting it into required skills", () => {
    const item = { skills: [], required_skills: [], skills_display: ["AWS", "Azure"], skills_display_source: "tech_stack" };
    expect(extractRequiredJobSkills(item)).toEqual([]);
    expect(extractJobSkillsDisplay(item)).toEqual({ values: ["AWS", "Azure"], source: "tech_stack" });
    const markup = renderToStaticMarkup(React.createElement(JobSkillChips, { item }));
    expect(markup).toContain("Technologies mentioned");
    expect(markup).toContain("AWS");
    expect(markup).not.toContain("Required");
    expect(extractJobSkillsDisplay({skills: ["SQL"], skills_display: ["AWS"], skills_display_source: "tech_stack"})).toEqual({values:["AWS"], source:"tech_stack"});
  });

  it("does not recover mandatory skills from generic or stale fields on an explicitly optional row", () => {
    const item = { skills: ["stale generic"], required_skills: [], skills_display: ["AWS"], skills_display_source: "tech_stack",
      evidence: { skills: ["stale evidence"] }, source_snapshot: { required_skills: ["stale required"], skills: ["stale source"] } };
    expect(extractRequiredJobSkills(item)).toEqual([]);
    expect(extractJobSkillsDisplay(item)).toEqual({values:["AWS"], source:"tech_stack"});
    expect(extractRequiredJobSkills({required_skills: [], skills: ["generic"]})).toEqual([]);
    expect(extractRequiredJobSkills({required_skills_display: ["Docker"], required_skills_display_source: "tech_stack"})).toEqual([]);
  });

  it("preserves optional skill classification through fetchRunJobs and the shared run-table skill chips", async () => {
    const rows = [
      {skills: [], skills_display: ["AWS"], skills_display_source: "tech_stack", source_snapshot: {skills: ["AWS"]}},
      {skills: ["Rust"], required_skills: [], skills_display: ["Rust"], skills_display_source: "preferred_skills"},
      {source_snapshot: {skills: ["SQL"]}},
    ];
    vi.spyOn(apiClient, "get").mockResolvedValueOnce({data: {data: rows, page: {number: 1, size: 10, total_items: 3, total_pages: 1}}, status: 200} as any);
    const result = await fetchRunJobs("run-classified-skills");
    expect(result.data.map(i => [i.skills, i.required_skills])).toEqual([[[], []], [[], []], [[], []]]);
    expect(result.data[2].skills_display).toEqual(["SQL"]);
    expect(result.data[2].skills_display_source).toBe("unclassified");
    const markup = result.data.map(item => renderToStaticMarkup(React.createElement(JobSkillChips, {item})));
    expect(markup[0]).toContain("Technologies mentioned");
    expect(markup[1]).toContain("Preferred");
    expect(markup[0]).not.toContain("Required");
    expect(markup[1]).not.toContain("Required");
    expect(markup[2]).toContain("Skills (unclassified)");
    expect(markup[2]).not.toContain("Required");
  });

  it("extracts required skills consistently across canonical fields and evidence fallbacks", () => {
    // 1. From canonical required_skills array
    expect(extractRequiredJobSkills({ required_skills: ["TypeScript", "React"] })).toEqual(["TypeScript", "React"]);

    // 2. Generic top-level skills are display-only without source classification
    expect(extractRequiredJobSkills({ skills: ["Python", "FastAPI"] })).toEqual([]);
    expect(extractJobSkillsDisplay({ skills: ["Python", "FastAPI"] })).toEqual({values:["Python", "FastAPI"], source:"unclassified"});
    expect(extractRequiredJobSkills({ skills: ["Python"], skills_display_source: "required_skills" })).toEqual(["Python"]);

    // 3. Generic evidence.skills is display-only too
    expect(extractRequiredJobSkills({ evidence: { skills: ["Docker", "Kubernetes"] } })).toEqual([]);
    expect(extractJobSkillsDisplay({ evidence: { skills: ["Docker", "Kubernetes"] } })).toEqual({values:["Docker", "Kubernetes"], source:"unclassified"});

    // 4. Generic source_snapshot skills are display-only
    expect(extractRequiredJobSkills({ source_snapshot: { skills: ["SQL", "Postgres"] } })).toEqual([]);
    expect(extractJobSkillsDisplay({ source_snapshot: { skills: ["SQL", "Postgres"] } })).toEqual({values:["SQL", "Postgres"], source:"unclassified"});
    expect(extractRequiredJobSkills({ source_snapshot: { required_skills: ["SQL"] } })).toEqual(["SQL"]);
    expect(extractRequiredJobSkills({ required_skills_display: ["Azure"] })).toEqual([]);
    expect(extractJobSkillsDisplay({required_skills_display: ["Azure"]})).toEqual({values:["Azure"], source:"unclassified"});

    // 5. From semicolon/newline delimited string
    expect(extractRequiredJobSkills({ required_skills: "AWS; GCP\nTerraform" })).toEqual(["AWS", "GCP", "Terraform"]);

    // 6. Empty when no skills fields exist
    expect(extractRequiredJobSkills({})).toEqual([]);
  });

  it("renders profile ID as an accessible hyperlink in InputSummaryCard when present in contract", () => {
    const runWithProfileId: PipelineRunResource = {
      run_id: "run-p1",
      run_name: "Profile Test Run",
      backend_status: "succeeded",
      display_status: "Succeeded",
      created_at: "2026-08-30T10:00:00Z",
      counts: { total: 5, passed: 3, rejected: 2, skipped: 0, cvs_generated: 1 },
      progress: { completed: 5, total: 5 },
      capabilities: { inspect: true, cancel: false, archive: false, unarchive: false, delete: false, export: true },
      input: {
        candidate_profile_id: "prof-direct-123",
        candidate_profile_name: "Data Specialist",
        candidate_profile_source: "prof-direct-123",
        jobs_input_source: "Upload",
      },
    };

    const markup = renderToStaticMarkup(React.createElement(InputSummaryCard, { run: runWithProfileId }));
    expect(markup).toContain('href="#/candidate-profile/prof-direct-123"');
    expect(markup).toContain('aria-label="Open candidate profile with ID prof-direct-123"');
    expect(markup).toContain("prof-direct-123");
    // Stop bolding detail counts
    expect(markup).not.toContain("<strong>5</strong> Total");
    expect(markup).toContain("<span>5</span> Total");
  });

  it("extracts profile ID from structured candidate_profile input object and renders accessible link", () => {
    const runWithObjProfile: PipelineRunResource = {
      run_id: "run-p-obj",
      run_name: "Structured Object Run",
      backend_status: "succeeded",
      display_status: "Succeeded",
      created_at: "2026-08-30T10:00:00Z",
      counts: { total: 1, passed: 1, rejected: 0, skipped: 0, cvs_generated: 0 },
      progress: { completed: 1, total: 1 },
      capabilities: { inspect: true, cancel: false, archive: false, unarchive: false, delete: false, export: true },
      input: {
        candidate_profile: { profile_id: "prof-structured-obj-123", name: "Data Engineer" } as any,
        jobs_input_source: "Upload",
      },
    };

    const markup = renderToStaticMarkup(React.createElement(InputSummaryCard, { run: runWithObjProfile }));
    expect(markup).toContain('href="#/candidate-profile/prof-structured-obj-123"');
    expect(markup).toContain('aria-label="Open candidate profile with ID prof-structured-obj-123"');
  });

  it("renders slim run input summary fields without snapshot JSON", () => {
    const run: PipelineRunResource = {
      run_id: "run-slim-input",
      run_name: "Slim Input Run",
      backend_status: "succeeded",
      display_status: "Succeeded",
      created_at: "2026-08-30T10:00:00Z",
      counts: { total: 7, passed: 5, rejected: 2, skipped: 0, cvs_generated: 0 },
      progress: { completed: 7, total: 7 },
      capabilities: { inspect: true, cancel: false, archive: false, unarchive: false, delete: false, export: true },
      input: {
        original_filename: "jobs.csv",
        record_count: 7,
        jobs_manifest_json: JSON.stringify({
          sources: [{ type: "scan", scan_name: "LinkedIn Scan" }],
        }),
        candidate_profile: { profile_id: "prof-slim", name: "Platform Lead", revision: 3 },
      },
    };

    const markup = renderToStaticMarkup(React.createElement(InputSummaryCard, { run }));
    expect(markup).toContain("Platform Lead");
    expect(markup).toContain("Rev 3");
    expect(markup).toContain("LinkedIn Scan");
    expect(markup).toContain("Upload: jobs.csv");
    expect(markup).not.toContain("candidate_profile_json");
    expect(markup).not.toContain("jobs_snapshot_json");
  });

  it("extracts profile ID from JSON payload and renders accessible link in InputSummaryCard", () => {
    const runWithJsonProfile: PipelineRunResource = {
      run_id: "run-p2",
      run_name: "JSON Profile Run",
      backend_status: "succeeded",
      display_status: "Succeeded",
      created_at: "2026-08-30T10:00:00Z",
      counts: { total: 1, passed: 1, rejected: 0, skipped: 0, cvs_generated: 0 },
      progress: { completed: 1, total: 1 },
      capabilities: { inspect: true, cancel: false, archive: false, unarchive: false, delete: false, export: true },
      input: {
        candidate_profile_json: JSON.stringify({ profile_id: "prof-from-json", name: "Senior Dev" }),
        jobs_input_source: "Upload",
      },
    };

    const markup = renderToStaticMarkup(React.createElement(InputSummaryCard, { run: runWithJsonProfile }));
    expect(markup).toContain('href="#/candidate-profile/prof-from-json"');
    expect(markup).toContain('aria-label="Open candidate profile with ID prof-from-json"');
  });

  it("renders profile ID as an accessible hyperlink in RunDetailPage and wraps values without bolding", () => {
    const runForDetail: PipelineRunResource = {
      run_id: "run-detail-p3",
      run_name: "Detail Test",
      backend_status: "succeeded",
      display_status: "Succeeded",
      created_at: "2026-08-30T10:00:00Z",
      counts: { total: 1, passed: 1, rejected: 0, skipped: 0, cvs_generated: 1 },
      progress: { completed: 1, total: 1 },
      capabilities: { inspect: true, cancel: false, archive: false, unarchive: false, delete: false, export: true },
      input: {
        candidate_profile_id: "prof-link-999",
        candidate_profile_name: "Lead Architect",
        jobs_input_source: "Upload",
      },
    };

    const mockJob: RunJobItem = {
      run_job_id: "job-wrap-1",
      job_id: "J-001",
      title: "Staff Platform Engineer",
      company: "Cloud Corp",
      location: "FRANKFURT, HESSE, GERMANY",
      current_stage_id: "cv-generation",
      status: "generated",
      result_bucket: "passed",
      attributes: {
        salary: "EUR 120,000 - 150,000 + equity options",
        domain: "DISTRIBUTED INFRASTRUCTURE AND HIGH AVAILABILITY SYSTEMS",
      },
      capabilities: {},
    };

    vi.spyOn(apiClient, "get").mockImplementation((url: string) => {
      if (url.includes("/jobs")) {
        return Promise.resolve({
          data: {
            data: [mockJob],
            page: { number: 1, size: 10, total_items: 1, total_pages: 1 },
            meta: { total_evaluated: 1, passed: 1, rejected: 0, skipped: 0 },
          },
          status: 200,
        } as any);
      }
      if (url.includes("/events")) {
        return Promise.resolve({
          data: { data: [], meta: { next_cursor: null, total_count: 0, integrity_conflicts: 0 } },
          status: 200,
        } as any);
      }
      return Promise.resolve({ data: { data: runForDetail }, status: 200 } as any);
    });

    const markup = renderToStaticMarkup(
      React.createElement(RunDetailPage, { runId: "run-detail-p3", onBack: () => {}, initialRun: runForDetail, initialJobs: [mockJob] })
    );

    // Profile ID rendered as accessible hyperlink
    expect(markup).toContain('href="#/candidate-profile/prof-link-999"');
    expect(markup).toContain('aria-label="Open candidate profile with ID prof-link-999"');
    expect(markup).toContain("prof-link-999");

    // Detail values do not use bold <strong> tag in job attributes
    expect(markup).not.toContain("<strong>Distributed Infrastructure");
    expect(markup).toContain("Distributed Infrastructure and High Availability Systems");
    expect(markup).toContain("Frankfurt, Hesse, Germany");
    expect(markup).not.toContain(">LOCATION</span>");

    // Long values wrap without overflow
    expect(markup).toContain("overflow-wrap:anywhere");
    expect(markup).toMatch(/aria-selected="true"[^>]*>Ranking/);
  });

  it("renders fallback dash when profile ID is absent in RunDetailPage", () => {
    const runWithoutProfile: PipelineRunResource = {
      run_id: "run-detail-no-p",
      run_name: "No Profile Run",
      backend_status: "succeeded",
      display_status: "Succeeded",
      created_at: "2026-08-30T10:00:00Z",
      counts: { total: 0, passed: 0, rejected: 0, skipped: 0, cvs_generated: 0 },
      progress: { completed: 0, total: 0 },
      capabilities: { inspect: true, cancel: false, archive: false, unarchive: false, delete: false, export: false },
      input: {
        jobs_input_source: "Upload",
      },
    };

    vi.spyOn(apiClient, "get").mockResolvedValue({ data: { data: runWithoutProfile }, status: 200 } as any);

    const markup = renderToStaticMarkup(
      React.createElement(RunDetailPage, { runId: "run-detail-no-p", onBack: () => {}, initialRun: runWithoutProfile })
    );

    expect(markup).toContain("<dt>Profile ID</dt>");
    expect(markup).toContain("—");
    expect(markup).not.toContain('href="#/candidate-profile/undefined"');
  });

  it("renders active run details and incomplete console events safely", () => {
    const activeRun: PipelineRunResource = {
      run_id: "run-active-1",
      run_name: "Active Run",
      backend_status: "running",
      display_status: "Running",
      status_detail: "Processing enrichment",
      created_at: "2026-09-10T12:00:00Z",
      counts: { total: 10, passed: 2, rejected: 1, skipped: 7, cvs_generated: 0 },
      progress: { completed: 3, total: 10 },
      capabilities: { inspect: true, cancel: true, archive: false, unarchive: false, delete: false, export: true },
      integrity_warnings: [{ code: "run_count_mismatch" }],
    };

    const rawEvents: any[] = [{
      event_id: "ev-1",
      recorded_at: "2026-09-10T12:01:00Z",
      stage_id: "enrichment",
      operation: "enrichment",
      state: "running",
      message: "Enriching job batch",
    }];

    const markup = renderToStaticMarkup(
      React.createElement(
        "div",
        null,
        React.createElement(RunDetailPage, {
          runId: "run-active-1",
          onBack: () => {},
          initialRun: activeRun,
        }),
        React.createElement(EventConsole, {
          events: rawEvents,
          isLive: true,
          onRefresh: () => {},
          runId: "run-active-1",
        })
      )
    );

    expect(markup).toContain("<dt>Status Detail</dt>");
    expect(markup).toContain("Processing enrichment");
    expect(markup).not.toContain("Run Completed with Warnings");
    expect(markup).toContain("Enriching job batch");
  });

  it("preserves valid job_result_revision in fetchRun and fetchRunJobs and rejects malformed run revision", async () => {
    vi.spyOn(apiClient, "get")
      .mockResolvedValueOnce({
        data: {
          data: {
            run_id: "run-rev-0",
            run_name: "Revision Zero Run",
            job_result_revision: 0,
            backend_status: "running",
            display_status: "Running",
            created_at: "2026-12-01T10:00:00Z",
            counts: { total: 1, passed: 0, rejected: 0, skipped: 0, cvs_generated: 0 },
            progress: { completed: 0, total: 5 },
            capabilities: { inspect: true, cancel: true, archive: false, unarchive: false, delete: false, export: false },
          },
        },
        status: 200,
      } as any)
      .mockResolvedValueOnce({
        data: {
          data: [{ run_job_id: "rj-1", job_id: "j-1", title: "ML Engineer", company: "Acme", current_stage_id: "ranking", status: "passed", result_bucket: "passed" }],
          page: { number: 1, size: 10, total_items: 1, total_pages: 1 },
          meta: {
            run_id: "run-rev-0",
            stage: "ranking",
            result_bucket: "all",
            search: "",
            total_evaluated: 1,
            passed: 1,
            rejected: 0,
            skipped: 0,
            job_result_revision: 4,
          },
        },
        status: 200,
      } as any)
      .mockResolvedValueOnce({
        data: {
          data: {
            run_id: "run-rev-bad",
            run_name: "Bad Revision Run",
            job_result_revision: -1,
            backend_status: "running",
            display_status: "Running",
            created_at: "2026-12-01T10:00:00Z",
            counts: { total: 1, passed: 0, rejected: 0, skipped: 0, cvs_generated: 0 },
            progress: { completed: 0, total: 5 },
            capabilities: { inspect: true, cancel: true, archive: false, unarchive: false, delete: false, export: false },
          },
        },
        status: 200,
      } as any);

    const runRes = await fetchRun("run-rev-0");
    expect(runRes.job_result_revision).toBe(0);

    const jobsRes = await fetchRunJobs("run-rev-0");
    expect(jobsRes.meta?.job_result_revision).toBe(4);

    await expect(fetchRun("run-rev-bad")).rejects.toThrow("Invalid run details response.");
  });

});
