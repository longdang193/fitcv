import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  setJobBookmark,
  clearJobBookmark,
  previewRunJobExport,
  exportRunJobSelection,
} from "../features/job-evaluation/api";
import { apiClient } from "../lib/api-client";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { FitEvidenceDrawer } from "../features/job-evaluation/components/FitEvidenceDrawer";
import { PipelineOutcome } from "../features/job-evaluation/components/PipelineOutcome";
import { JobEvaluationTable } from "../features/job-evaluation/components/JobEvaluationTable";
import { RunJobItem } from "../features/runs/types";


describe("job evaluation slice and api", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("renders recommendation separately from professional evidence gaps", () => {
    const markup = renderToStaticMarkup(
      React.createElement(PipelineOutcome, {
        item: {
          result_bucket: "passed",
          status: "passed",
          evidence: {
            recommendation: "stretch",
            experience_evidence_summary: {
              gaps: [{ requirement: "commercial Power BI experience" }],
            },
          },
        },
      })
    );

    expect(markup).toContain("Recommendation: stretch");
    expect(markup).toContain("Evidence: 1 experience evidence gap");
  });



  it("shows authoritative ranking fit, adjusted score and required-language risk separately", () => {
    const markup = renderToStaticMarkup(React.createElement(PipelineOutcome, { item: {
      result_bucket: "passed", status: "passed", final_rank: 2, ranking_fit_label: "stretch",
      ai_score: 0.85, ranking_score: 0.75, language_penalty: 0.1,
      ranking_key_risks: ["Very good German required", "Other risk"],
    }}));
    expect(markup).toContain("Rank #2");
    expect(markup).toContain("Ranking fit: stretch");
    expect(markup).toContain("Ranking score: 0.75");
    expect(markup).toContain("AI: 0.85");
    expect(markup).toContain("language −0.10");
    expect(markup).toContain("Very good German required");
  });

  it("sets and clears job bookmark via PUT/DELETE endpoints", async () => {
    const putSpy = vi.spyOn(apiClient, "put").mockResolvedValueOnce({
      data: {
        data: { run_job_id: "job-1", bookmarked: true, bookmark_id: "bm-1" },
      },
      status: 200,
    } as any);

    const deleteSpy = vi.spyOn(apiClient, "delete").mockResolvedValueOnce({
      data: {
        data: { run_job_id: "job-1", bookmarked: false, bookmark_id: null },
      },
      status: 200,
    } as any);

    const setRes = await setJobBookmark("run-1", "job-1");
    expect(putSpy).toHaveBeenCalledWith("/runs/run-1/jobs/job-1/bookmark");
    expect(setRes.bookmarked).toBe(true);

    const clearRes = await clearJobBookmark("run-1", "job-1");
    expect(deleteSpy).toHaveBeenCalledWith("/runs/run-1/jobs/job-1/bookmark");
    expect(clearRes.bookmarked).toBe(false);
  });

  it("omits interest ratings from job evaluation while preserving job actions", () => {
    const markup = renderToStaticMarkup(
      React.createElement(JobEvaluationTable, {
        jobs: [{
          run_job_id: "job-2",
          job_id: "external-2",
          title: "Platform Engineer",
          company: "Acme",
          current_stage_id: "ranking",
          status: "evaluated",
          result_bucket: "passed",
          bookmarked: true,
          interest_rating: 5,
          capabilities: { bookmark: true, rate: true },
        }] as RunJobItem[],
        loading: false,
        page: 1,
        pageSize: 20,
        total: 1,
        onPageChange: () => undefined,
        onToggleBookmark: () => undefined,
        onChangeInterest: () => undefined,
        onInspectEvidence: () => undefined,
      } as any)
    );

    expect(markup).not.toContain("Application Interest");
    expect(markup).not.toContain("Rate 1 star");
    expect(markup).toContain("Platform Engineer");
    expect(markup).toContain('aria-label="Remove Platform Engineer from bookmarks"');
    expect(markup).toContain("Evidence");
  });

  it("handles preview and export of filtered run jobs", async () => {
    const mockPreview = {
      data: {
        data: {
          selected_count: 2,
          matched_count: 2,
          excluded_count: 0,
          matched_run_job_ids: ["job-1", "job-2"],
          excluded_run_job_ids: [],
          preview_revision: "prev-rev-123",
          expires_in_seconds: 300,
          expires_at: "2026-08-30T12:00:00Z",
        },
      },
      status: 200,
    };

    const postSpy = vi.spyOn(apiClient, "post").mockResolvedValueOnce(mockPreview as any);

    const preview = await previewRunJobExport("run-1", {
      selected_run_job_ids: ["job-1", "job-2"],
      stage: "screening",
      result: "passed",
    });

    expect(postSpy).toHaveBeenCalledWith("/runs/run-1/jobs/actions/export/preview", {
      selected_run_job_ids: ["job-1", "job-2"],
      stage: "screening",
      result: "passed",
    });
    expect(preview.matched_count).toBe(2);
    expect(preview.preview_revision).toBe("prev-rev-123");

    globalThis.fetch = vi.fn().mockResolvedValueOnce({
      ok: true,
      status: 200,
      blob: async () => new Blob(["col1,col2\nval1,val2"], { type: "text/csv" }),
    });

    // Mock URL and DOM APIs
    if (typeof window !== "undefined") {
      window.URL.createObjectURL = vi.fn().mockReturnValue("blob:mock-url");
      window.URL.revokeObjectURL = vi.fn();
    }

    await exportRunJobSelection("run-1", {
      selected_run_job_ids: ["job-1"],
      preview_revision: "prev-rev-123",
    });

    expect(globalThis.fetch).toHaveBeenCalled();
  });
  it("renders FitEvidenceDrawer with user-facing factor labels and status wording", () => {
    const mockJob: RunJobItem = {
      run_job_id: "job-1",
      job_id: "job-1",
      title: "Senior Backend Engineer",
      company: "Acme Corp",
      current_stage_id: "ranking",
      status: "rejected",
      result_bucket: "rejected",
      reason_code: "reranker_fit_below_threshold",
      attributes: {
        fit_factor_results: {
          evidence_ref: { artifact: "results.json" },
          pipeline_status: "ranked_no_cv",
          skip_is_terminal_rejection: false,
          reranker_fit: { passed: false, reason: "reranker_fit_below_threshold" },
        },
      },
    };

    const markup = renderToStaticMarkup(
      React.createElement(FitEvidenceDrawer, {
        job: mockJob,
        open: true,
        onClose: () => {},
      })
    );

    // Verify user-facing wording is present
    expect(markup).toContain("Evidence Reference");
    expect(markup).toContain("results.json");
    expect(markup).toContain("Pipeline Status");
    expect(markup).toContain("Ranked without CV");
    expect(markup).toContain("Skip Terminal Rejection");
    expect(markup).toContain("No");
    expect(markup).toContain("Reranker Fit");
    expect(markup).toContain("Reranker fit below threshold");

    // Verify technical underscore identifiers are NOT rendered directly as factor labels
    expect(markup).not.toContain("<span>evidence_ref</span>");
    expect(markup).not.toContain("<span>pipeline_status</span>");
    expect(markup).not.toContain("<span>skip_is_terminal_rejection</span>");
    expect(markup).not.toContain("<span>reranker_fit</span>");
  });

  it.each([
    ["review_required", "Review Required"],
    ["pending", "Pending"],
    ["cancelled", "Cancelled"],
  ] as const)("keeps %s lifecycle distinct from rejection", (status, label) => {
    const markup = renderToStaticMarkup(
      React.createElement(FitEvidenceDrawer, {
        job: {
          run_job_id: `job-${status}`,
          job_id: `job-${status}`,
          title: "Role",
          company: "Company",
          current_stage_id: "cv-generation",
          status,
          result_bucket: null,
          attributes: {},
        } as RunJobItem,
        open: true,
        onClose: () => {},
      })
    );

    expect(markup).toContain(label);
    expect(markup).not.toContain("Rejected / Screened Out");
    expect(markup).not.toContain("Candidate qualifications satisfy all required evaluation factors");
    expect(markup).toContain('role="status"');
    expect(markup).toContain('aria-live="polite"');
  });

  it("never renders non-valid score or unresolved lifecycle states as passed", () => {
    for (const [item, expectedLabel] of [
      [{ status: "passed", outcome_code: "shortlisted_not_scored", score_status: "unscored" }, "Shortlisted not scored"],
      [{ status: "passed", outcome_code: "ranking_unavailable", score_status: "unscored" }, "Ranking unavailable"],
      [{ status: "passed", latest_cv_attempt_status: "lifecycle_unresolved", lifecycle_unresolved: true }, "Lifecycle persistence unresolved"],
    ] as const) {
      const markup = renderToStaticMarkup(React.createElement(PipelineOutcome, { item }));
      expect(markup).toContain(expectedLabel);
      expect(markup).not.toContain(">Passed<");
    }
  });
});
