import { describe, it, expect } from "vitest";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import {
  DEFAULT_PAGINATION_CONCURRENCY,
  VISIBLE_PIPELINE_STAGES,
  buildMergedCvJobsPage,
  fetchAllPaginatedItems,
  mergeCvJobsResponses,
  mergeCvStageJobs,
  normalizeVisibleStageId,
  parseCvOutcomeBreakdown,
  projectVisibleProgress,
  projectVisibleStages,
  resolveJobCvOutcome,
  resolveVisibleDefaultResultsStage,
  summarizeCvJobOutcomes,
} from "./cv-stage-projection";
import { StageCards } from "./components/StageCards";
import type { PipelineRunResource, RunJobItem, RunStageResource } from "../runs/types";

function baseStages(overrides: Partial<Record<string, Partial<RunStageResource>>> = {}): RunStageResource[] {
  const defaults: RunStageResource[] = [
    { stage_id: "enrichment", label: "Enrichment", ordinal: 1, status: "succeeded", results_available: true, recomputed_counts: { passed: 10, rejected: 0 } },
    { stage_id: "screening", label: "Screening", ordinal: 2, status: "succeeded", results_available: true, recomputed_counts: { passed: 8, rejected: 2 } },
    { stage_id: "shortlisting", label: "Shortlisting", ordinal: 3, status: "succeeded", results_available: true, recomputed_counts: { passed: 5, rejected: 3 } },
    { stage_id: "ranking", label: "Ranking", ordinal: 4, status: "succeeded", results_available: true, recomputed_counts: { passed: 3, rejected: 2 } },
    { stage_id: "cv-analysis", label: "CV Analysis", ordinal: 5, status: "succeeded", results_available: true, recomputed_counts: { passed: 3, rejected: 0 } },
    { stage_id: "cv-generation", label: "CV Generation", ordinal: 6, status: "succeeded", results_available: true, recomputed_counts: { passed: 3, rejected: 0 } },
  ];
  return defaults.map((stage) => ({
    ...stage,
    ...(overrides[stage.stage_id] || {}),
  }));
}

function baseRun(overrides: Partial<PipelineRunResource> = {}): PipelineRunResource {
  return {
    run_id: "run-proj-1",
    run_name: "Projection Run",
    backend_status: "succeeded",
    display_status: "Succeeded",
    created_at: "2026-12-05T10:00:00Z",
    counts: { total: 10, passed: 3, rejected: 7, skipped: 0, cvs_generated: 3 },
    progress: { completed: 6, total: 6 },
    capabilities: { inspect: true, cancel: false, archive: true, unarchive: false, delete: false, export: true },
    ...overrides,
  };
}

describe("visible run progress", () => {
  it.each(["running", "awaiting_continue"] as const)("ignores legacy future-stage skips while %s", (status) => {
    const run = baseRun({
      backend_status: status,
      progress: { completed: 4, total: 5 },
      stages: baseStages(Object.fromEntries(
        baseStages().map((stage) => [stage.stage_id, {
          status: stage.stage_id === "enrichment" ? "running" : "skipped",
          results_available: false,
        }])
      )),
    });
    expect(projectVisibleProgress(run)).toEqual({ completed: 0, total: 5 });
  });

  it("does not count an in-progress CV aggregate with some completed jobs", () => {
    const run = baseRun({ backend_status: "running" });
    const stages = projectVisibleStages(baseStages({
      "cv-generation": { status: "running" },
    }), { run });
    stages[4] = { ...stages[4], status: "partial" };
    expect(projectVisibleProgress(run, stages)).toEqual({ completed: 4, total: 5 });
  });

  it("clamps legacy progress to the visible stage count when stage details are absent", () => {
    expect(projectVisibleProgress(baseRun({ stages: [], progress: { completed: 8, total: 8 } }))).toEqual({
      completed: 5,
      total: 5,
    });
  });
});

function jobRow(id: string, overrides: Partial<RunJobItem> = {}): RunJobItem {
  return {
    run_job_id: id,
    job_id: id,
    title: `Job ${id}`,
    company: "Acme",
    current_stage_id: "cv-generation",
    status: "generated",
    result_bucket: "passed",
    ...overrides,
  };
}

describe("CV Stage Projection (CV Analysis + CV Generation -> CV Generation)", () => {
  it("projects 6 backend stages into 5 visible stages and maps cv-analysis defaults", () => {
    expect(VISIBLE_PIPELINE_STAGES.map((s) => s.stage_id)).toEqual([
      "enrichment",
      "screening",
      "shortlisting",
      "ranking",
      "cv-generation",
    ]);
    expect(normalizeVisibleStageId("cv-analysis")).toBe("cv-generation");
    expect(resolveVisibleDefaultResultsStage({ default_results_stage: "cv-analysis" })).toBe("cv-generation");

    const projected = projectVisibleStages(baseStages(), { run: baseRun() });
    expect(projected).toHaveLength(5);
    expect(projected.map((s) => s.stage_id)).toEqual([
      "enrichment",
      "screening",
      "shortlisting",
      "ranking",
      "cv-generation",
    ]);
    expect(projected[4].backend_stage_ids).toEqual(["cv-analysis", "cv-generation"]);
    expect(projected[4].recomputed_counts).toEqual({ passed: 3, rejected: 0 });

    const progress = projectVisibleProgress(baseRun(), projected);
    expect(progress).toEqual({ completed: 5, total: 5 });
  });

  it("handles analysis-running and generation-queued as visible Running", () => {
    const analysisRunning = projectVisibleStages(
      baseStages({
        "cv-analysis": { status: "running", results_available: false },
        "cv-generation": { status: "pending", results_available: false },
      }),
      { run: baseRun({ backend_status: "running" }) }
    );
    expect(analysisRunning[4].status).toBe("running");
    expect(analysisRunning[4].detail).toContain("CV Analysis running");
    expect(analysisRunning[4].backend_stage_ids).toEqual(["cv-analysis", "cv-generation"]);

    const generationQueued = projectVisibleStages(
      baseStages({
        "cv-analysis": { status: "succeeded", results_available: true },
        "cv-generation": { status: "pending", results_available: false },
      }),
      { run: baseRun({ backend_status: "running", counts: { total: 10, passed: 3, rejected: 7, skipped: 0, cvs_generated: 0 } }) }
    );
    expect(generationQueued[4].status).toBe("running");
    expect(generationQueued[4].detail).toContain("CV Generation queued");
  });

  it("handles accepted, review-required, and PDF-failed outcomes deterministically", () => {
    const accepted = projectVisibleStages(baseStages(), {
      run: baseRun(),
      cvJobs: [
        jobRow("j1", {
          current_cv_version_id: "v1",
          capabilities: { download_md: true, download_pdf: true, download_zip: true },
        }),
      ],
    });
    expect(accepted[4].status).toBe("succeeded");
    expect(accepted[4].display_label).toBe("Completed");

    const reviewRequired = projectVisibleStages(
      baseStages({ "cv-generation": { status: "partial", warnings: { review_required: true } } }),
      {
        run: baseRun({ counts: { total: 10, passed: 0, rejected: 7, skipped: 0, cvs_generated: 0 } }),
        cvJobs: [
          jobRow("j1", {
            status: "review_required",
            latest_cv_generation_status: "review_required",
            latest_cv_review_state: "review_required",
            capabilities: { review_cv: true, download_md: false, download_pdf: false, download_zip: true },
          }),
        ],
      }
    );
    expect(reviewRequired[4].status).toBe("partial");
    expect(reviewRequired[4].display_label).toBe("Review-required");

    const pdfFailed = projectVisibleStages(
      baseStages({ "cv-generation": { status: "warning" } }),
      {
        run: baseRun(),
        cvJobs: [
          jobRow("j1", {
            current_cv_version_id: "v1",
            latest_cv_generation_status: "pdf_failed",
            capabilities: { download_md: true, download_pdf: false, download_zip: true },
          }),
        ],
      }
    );
    expect(pdfFailed[4].status).toBe("succeeded");
    expect(pdfFailed[4].display_label).toBe("Completed");
    expect(pdfFailed[4].detail).toBe("CV available · PDF unavailable");
    expect(pdfFailed[4].breakdown).toMatchObject({
      total: 1,
      pdf_failed: 1,
      passed: 1,
      failed: 0,
      review_required: 0,
    });
  });

  it("handles historical analysis-only runs without inventing generated CVs", () => {
    const stagesWithoutGen = baseStages().filter((s) => s.stage_id !== "cv-generation");
    const analysisOnly = projectVisibleStages(stagesWithoutGen, {
      run: baseRun({ counts: { total: 10, passed: 3, rejected: 7, skipped: 0, cvs_generated: 0 } }),
      cvJobs: [
        jobRow("j1", {
          current_stage_id: "cv-analysis",
          stage_id: "cv-analysis",
          status: "passed",
          current_cv_version_id: null,
          experience_evidence_summary: { mode: "full", gaps: [] },
        }),
      ],
    });

    expect(analysisOnly[4].stage_id).toBe("cv-generation");
    expect(analysisOnly[4].status).toBe("succeeded");
    expect(analysisOnly[4].display_label).toBe("Completed");
    expect(analysisOnly[4].backend_stage_ids).toEqual(["cv-analysis"]);
    expect(analysisOnly[4].analysis_only).toBe(true);
    expect(analysisOnly[4].has_generated_cv).toBe(false);
    expect(analysisOnly[4].detail).toContain("Analysis only");
    expect(analysisOnly[4].recomputed_counts).toEqual({ passed: 1, rejected: 0 });
  });

  it("deduplicates mixed-job outcomes and avoids duplicate job counts", () => {
    const analysisJobs = [
      jobRow("j1", { current_stage_id: "cv-analysis", stage_id: "cv-analysis", status: "passed", experience_evidence_summary: { mode: "strict" } }),
      jobRow("j2", { current_stage_id: "cv-analysis", stage_id: "cv-analysis", status: "passed" }),
      jobRow("j3", { current_stage_id: "cv-analysis", stage_id: "cv-analysis", status: "failed", result_bucket: "rejected", reason_code: "insufficient_evidence" }),
    ];
    const generationJobs = [
      jobRow("j1", { current_cv_version_id: "v1", status: "generated", capabilities: { download_md: true, download_pdf: true, download_zip: true } }),
      jobRow("j2", { status: "review_required", latest_cv_generation_status: "review_required", result_bucket: "rejected" }),
    ];

    const merged = mergeCvStageJobs(analysisJobs, generationJobs);
    expect(merged).toHaveLength(3);
    expect(merged.find((j) => j.run_job_id === "j1")?.experience_evidence_summary?.mode).toBe("strict");
    expect(merged.find((j) => j.run_job_id === "j1")?.backend_stage_ids).toEqual(["cv-analysis", "cv-generation"]);
    expect(merged.find((j) => j.run_job_id === "j3")?.stage_id).toBe("cv-analysis");

    const response = mergeCvJobsResponses(
      { data: generationJobs, page: 1, page_size: 10, total_items: 2, total_pages: 1, meta: { run_id: "r1", stage: "cv-generation", result_bucket: "all", search: "", total_evaluated: 2, passed: 1, rejected: 1, skipped: 0 } },
      { data: analysisJobs, page: 1, page_size: 10, total_items: 3, total_pages: 1, meta: { run_id: "r1", stage: "cv-analysis", result_bucket: "all", search: "", total_evaluated: 3, passed: 2, rejected: 1, skipped: 0 } }
    );
    expect(response.meta?.total_evaluated).toBe(3);
    expect(response.meta?.passed).toBe(1);
    expect(response.meta?.rejected).toBe(2);

    const mixedProjected = projectVisibleStages(baseStages({ "cv-generation": { status: "partial" } }), {
      run: baseRun(),
      cvJobs: merged,
    });
    expect(mixedProjected[4].status).toBe("partial");
    expect(mixedProjected[4].recomputed_counts).toEqual({ passed: 1, rejected: 2 });
    expect(mixedProjected[4].breakdown?.total).toBe(3);
  });

  it("handles failed and skipped records cleanly", () => {
    const failed = projectVisibleStages(
      baseStages({
        "cv-analysis": { status: "failed" },
        "cv-generation": { status: "skipped", results_available: false },
      }),
      {
        run: baseRun({ backend_status: "failed", counts: { total: 10, passed: 0, rejected: 10, skipped: 0, cvs_generated: 0 } }),
        cvJobs: [jobRow("j1", { status: "failed", result_bucket: "rejected" })],
      }
    );
    expect(failed[4].status).toBe("failed");

    const partialWhenAnalysisFailedButJobSucceeded = projectVisibleStages(
      baseStages({
        "cv-analysis": { status: "failed" },
        "cv-generation": { status: "succeeded", results_available: true },
      }),
      {
        run: baseRun(),
        cvJobs: [
          jobRow("j1", {
            current_cv_version_id: "v1",
            status: "generated",
            capabilities: { download_md: true, download_pdf: true, download_zip: true },
          }),
        ],
      }
    );
    expect(partialWhenAnalysisFailedButJobSucceeded[4].status).toBe("partial");

    const skipped = projectVisibleStages(
      baseStages({
        "cv-analysis": { status: "skipped", results_available: false },
        "cv-generation": { status: "skipped", results_available: false },
      }),
      {
        run: baseRun({ counts: { total: 10, passed: 0, rejected: 0, skipped: 10, cvs_generated: 0 } }),
        cvJobs: [jobRow("j1", { status: "skipped", result_bucket: null })],
      }
    );
    expect(skipped[4].status).toBe("skipped");
  });

  it("renders StageCards with 5 visible stages and no duplicate CV Analysis card", () => {
    const markup = renderToStaticMarkup(
      React.createElement(StageCards, {
        stages: baseStages(),
        selectedStage: "cv-analysis",
        onSelectStage: () => {},
      })
    );

    expect(markup).toContain("CV Generation");
    expect(markup).not.toContain("CV Analysis");
    expect(markup).toContain('data-backend-stage-ids="cv-analysis,cv-generation"');
    expect(markup).toContain('aria-pressed="true"');
  });

  it("merges full populations before filtering, sorting, and pagination while keeping unfiltered totals", () => {
    const analysisJobs = [
      jobRow("j1", { stage_id: "cv-analysis", current_stage_id: "cv-analysis", title: "Alpha ML", ai_score: 0.91, status: "passed" }),
      jobRow("j2", { stage_id: "cv-analysis", current_stage_id: "cv-analysis", title: "Beta Data", ai_score: 0.85, status: "passed" }),
      jobRow("j3", { stage_id: "cv-analysis", current_stage_id: "cv-analysis", title: "Gamma Platform", ai_score: 0.72, status: "failed", result_bucket: "rejected" }),
      jobRow("j4", { stage_id: "cv-analysis", current_stage_id: "cv-analysis", title: "Delta Legacy", ai_score: 0.65, status: "passed", result_bucket: "passed" }),
    ];
    const generationJobs = [
      jobRow("j1", { title: "Alpha ML", ai_score: 0.91, status: "generated", current_cv_version_id: "v1", capabilities: { download_md: true, download_pdf: true, download_zip: true } }),
      jobRow("j2", { title: "Beta Data", ai_score: 0.85, status: "review_required", latest_cv_generation_status: "review_required", result_bucket: "rejected" }),
      jobRow("j5", { title: "Epsilon AI", ai_score: 0.95, status: "generated", current_cv_version_id: "v5", capabilities: { download_md: true, download_pdf: false, download_zip: true }, latest_cv_generation_status: "pdf_failed" }),
    ];

    const page1 = buildMergedCvJobsPage(generationJobs, analysisJobs, {
      page: 1,
      pageSize: 2,
      sort: "score_desc",
      resultBucket: "all",
    });
    expect(page1.population).toHaveLength(5);
    expect(page1.response.data.map((j) => j.run_job_id)).toEqual(["j5", "j1"]);
    expect(page1.response.total_items).toBe(5);
    expect(page1.response.total_pages).toBe(3);
    expect(page1.response.meta?.total_evaluated).toBe(5);
    expect(page1.response.meta?.passed).toBe(3);
    expect(page1.response.meta?.rejected).toBe(2);

    const page2 = buildMergedCvJobsPage(generationJobs, analysisJobs, {
      page: 2,
      pageSize: 2,
      sort: "score_desc",
      resultBucket: "all",
    });
    expect(page2.response.data.map((j) => j.run_job_id)).toEqual(["j2", "j3"]);
    expect(page2.response.data[0].backend_stage_ids).toEqual(["cv-analysis", "cv-generation"]);

    // Filtered + title-sorted query keeps unfiltered full-population meta & breakdown
    const filtered = buildMergedCvJobsPage(generationJobs, analysisJobs, {
      page: 1,
      pageSize: 2,
      sort: "title_asc",
      resultBucket: "passed",
      jobTitleInclude: ['"Alpha ML" OR "Epsilon AI"'],
    });
    expect(filtered.response.data.map((j) => j.run_job_id)).toEqual(["j1", "j5"]);
    expect(filtered.response.total_items).toBe(2);
    expect(filtered.response.meta?.total_evaluated).toBe(5);
    expect(filtered.response.meta?.passed).toBe(3);
    expect(filtered.response.meta?.rejected).toBe(2);
    expect(filtered.breakdown).toEqual({
      total: 5,
      passed: 3,
      rejected: 2,
      skipped: 0,
      accepted: 1,
      review_required: 1,
      pdf_failed: 1,
      failed: 1,
      analysis_only: 1,
      running: 0,
    });
  });

  it("keeps adjusted final ranking order rather than re-sorting raw AI scores", () => {
    const jobs = [
      jobRow("a", { ai_score: 0.91, ranking_score: 0.81, final_rank: 2, title: "Alpha" }),
      jobRow("b", { ai_score: 0.85, ranking_score: 0.85, final_rank: 1, title: "Beta" }),
    ];
    const page = buildMergedCvJobsPage(jobs, [], { page: 1, pageSize: 1, sort: "score_desc", resultBucket: "all" });
    expect(page.response.data.map(j => j.run_job_id)).toEqual(["b"]);
  });

  it("maps active+terminal coexistence and mixed review/failed to Partial and enforces mutually exclusive counters", () => {
    const jobs = [
      jobRow("j1", { status: "running", result_bucket: null }),
      jobRow("j2", { status: "review_required", latest_cv_generation_status: "review_required", result_bucket: "rejected" }),
      jobRow("j3", { status: "failed", result_bucket: "rejected" }),
      jobRow("j4", { status: "skipped", result_bucket: null }),
      jobRow("j5", { status: "generated", current_cv_version_id: "v5", capabilities: { download_md: true, download_pdf: true } }),
      jobRow("j6", { status: "generated", current_cv_version_id: "v6", capabilities: { download_cv: true } }),
      jobRow("j7", { stage_id: "cv-analysis", current_stage_id: "cv-analysis", status: "passed" }),
    ];
    const breakdown = summarizeCvJobOutcomes(jobs);
    expect(
      breakdown.running +
        breakdown.accepted +
        breakdown.pdf_failed +
        breakdown.review_required +
        breakdown.failed +
        breakdown.analysis_only +
        breakdown.skipped
    ).toBe(breakdown.total);
    expect(breakdown).toMatchObject({
      total: 7,
      running: 1,
      accepted: 1,
      pdf_failed: 1,
      review_required: 1,
      failed: 1,
      analysis_only: 1,
      skipped: 1,
    });

    const activeWithFailure = projectVisibleStages(
      baseStages({ "cv-generation": { status: "running" } }),
      {
        run: baseRun({ backend_status: "running" }),
        cvJobs: [
          jobRow("a1", { status: "running", result_bucket: null }),
          jobRow("a2", { status: "failed", result_bucket: "rejected" }),
        ],
      }
    );
    expect(activeWithFailure[4].status).toBe("partial");
    expect(activeWithFailure[4].display_label).toBe("Partial");

    const reviewAndFailed = projectVisibleStages(
      baseStages({ "cv-generation": { status: "partial" } }),
      {
        run: baseRun(),
        cvJobs: [
          jobRow("r1", { status: "review_required", latest_cv_generation_status: "review_required", result_bucket: "rejected" }),
          jobRow("f1", { status: "failed", result_bucket: "rejected" }),
        ],
      }
    );
    expect(reviewAndFailed[4].status).toBe("partial");
    expect(reviewAndFailed[4].display_label).toBe("Partial");
  });

  it("projects exhaustive OpenSpec combined CV status precedence across all pure and mixed populations", () => {
    const projectWithJobs = (
      cvJobs: RunJobItem[],
      stageOverrides: Partial<Record<string, Partial<RunStageResource>>> = {},
      runOverrides: Partial<PipelineRunResource> = {}
    ) =>
      projectVisibleStages(baseStages(stageOverrides), {
        run: baseRun(runOverrides),
        cvJobs,
      })[4];

    // 1. All skipped => Skipped
    const allSkipped = projectWithJobs(
      [
        jobRow("s1", { status: "skipped", result_bucket: null }),
        jobRow("s2", { status: "skipped", result_bucket: null }),
      ],
      { "cv-analysis": { status: "skipped" }, "cv-generation": { status: "skipped" } }
    );
    expect(allSkipped.status).toBe("skipped");
    expect(allSkipped.display_label).toBe("Skipped");
    expect(allSkipped.backend_stage_ids).toEqual(["cv-analysis", "cv-generation"]);

    // 2. All active/queued => Running
    const allActive = projectWithJobs(
      [
        jobRow("r1", { status: "running", result_bucket: null }),
        jobRow("r2", { status: "queued", result_bucket: null }),
      ],
      { "cv-generation": { status: "running" } },
      { backend_status: "running" }
    );
    expect(allActive.status).toBe("running");
    expect(allActive.display_label).toBe("Running");

    // 3. Active + accepted => Partial
    const activePlusAccepted = projectWithJobs(
      [
        jobRow("act1", { status: "queued", result_bucket: null }),
        jobRow("acc1", {
          status: "generated",
          current_cv_version_id: "v1",
          capabilities: { download_md: true, download_pdf: true, download_zip: true },
        }),
      ],
      { "cv-generation": { status: "running" } },
      { backend_status: "running" }
    );
    expect(activePlusAccepted.status).toBe("partial");
    expect(activePlusAccepted.display_label).toBe("Partial");
    expect(activePlusAccepted.breakdown).toMatchObject({ total: 2, running: 1, accepted: 1 });

    // 4. All failed => Failed (preserving diagnostics & backend IDs)
    const allFailed = projectWithJobs(
      [
        jobRow("f1", {
          status: "failed",
          result_bucket: "rejected",
          reason_code: "validation_error",
          failure_code: "grounding_mismatch",
        }),
      ],
      { "cv-generation": { status: "failed" } },
      { backend_status: "failed" }
    );
    expect(allFailed.status).toBe("failed");
    expect(allFailed.display_label).toBe("Failed");
    expect(allFailed.backend_stage_ids).toEqual(["cv-analysis", "cv-generation"]);

    // 5. All review-required => Review-required
    const allReviewRequired = projectWithJobs(
      [
        jobRow("rv1", {
          status: "review_required",
          latest_cv_generation_status: "review_required",
          pdf_status: "failed",
          result_bucket: "rejected",
        }),
      ],
      { "cv-generation": { status: "partial" } }
    );
    expect(allReviewRequired.status).toBe("partial");
    expect(allReviewRequired.display_label).toBe("Review-required");
    expect(allReviewRequired.breakdown).toMatchObject({
      total: 1,
      review_required: 1,
      pdf_failed: 0,
    });

    // 6. Failed + review => Partial
    const failedPlusReview = projectWithJobs(
      [
        jobRow("f1", { status: "failed", result_bucket: "rejected" }),
        jobRow("rv1", {
          status: "review_required",
          latest_cv_generation_status: "review_required",
          result_bucket: "rejected",
        }),
      ],
      { "cv-generation": { status: "partial" } }
    );
    expect(failedPlusReview.status).toBe("partial");
    expect(failedPlusReview.display_label).toBe("Partial");

    // 7. All PDF-unavailable accepted (treated as accepted MD without verified PDF, not failed/review) => Completed
    const allPdfUnavailableAccepted = projectWithJobs(
      [
        jobRow("pf1", {
          status: "generated",
          current_cv_version_id: "v1",
          latest_cv_generation_status: "pdf_failed",
          capabilities: { download_md: true, download_pdf: false, download_zip: true },
        }),
        jobRow("pf2", {
          status: "pdf_failed",
          current_cv_version_id: "v2",
          result_bucket: null,
        }),
      ],
      { "cv-generation": { status: "warning" } }
    );
    expect(allPdfUnavailableAccepted.status).toBe("succeeded");
    expect(allPdfUnavailableAccepted.display_label).toBe("Completed");
    expect(allPdfUnavailableAccepted.has_generated_cv).toBe(true);
    expect(allPdfUnavailableAccepted.breakdown).toMatchObject({
      total: 2,
      pdf_failed: 2,
      failed: 0,
      review_required: 0,
      passed: 2,
    });

    // 8. Verified PDF + PDF-unavailable accepted => Completed
    const mixedAccepted = projectWithJobs([
      jobRow("a1", {
        status: "generated",
        current_cv_version_id: "v1",
        capabilities: { download_md: true, download_pdf: true, download_zip: true },
      }),
      jobRow("pf1", {
        status: "generated",
        current_cv_version_id: "v2",
        latest_cv_generation_status: "pdf_failed",
        capabilities: { download_md: true, download_pdf: false, download_zip: true },
      }),
    ]);
    expect(mixedAccepted.status).toBe("succeeded");
    expect(mixedAccepted.display_label).toBe("Completed");

    // 9. All analysis-only => Completed (retains diagnostics, never invents CV)
    const allAnalysisOnlyStages = baseStages().filter((s) => s.stage_id !== "cv-generation");
    const allAnalysisOnly = projectVisibleStages(allAnalysisOnlyStages, {
      run: baseRun({ counts: { total: 2, passed: 2, rejected: 0, skipped: 0, cvs_generated: 0 } }),
      cvJobs: [
        jobRow("ao1", {
          stage_id: "cv-analysis",
          current_stage_id: "cv-analysis",
          status: "passed",
          current_cv_version_id: null,
          reason_code: "analysis_completed",
          experience_evidence_summary: { mode: "full", gaps: [] },
        }),
        jobRow("ao2", {
          stage_id: "cv-analysis",
          current_stage_id: "cv-analysis",
          status: "passed",
          current_cv_version_id: null,
        }),
      ],
    })[4];
    expect(allAnalysisOnly.status).toBe("succeeded");
    expect(allAnalysisOnly.display_label).toBe("Completed");
    expect(allAnalysisOnly.analysis_only).toBe(true);
    expect(allAnalysisOnly.has_generated_cv).toBe(false);
    expect(allAnalysisOnly.backend_stage_ids).toEqual(["cv-analysis"]);

    // 10. Accepted + skipped => Partial
    const acceptedPlusSkipped = projectWithJobs([
      jobRow("a1", {
        status: "generated",
        current_cv_version_id: "v1",
        capabilities: { download_md: true, download_pdf: true, download_zip: true },
      }),
      jobRow("s1", { status: "skipped", result_bucket: null }),
    ]);
    expect(acceptedPlusSkipped.status).toBe("partial");
    expect(acceptedPlusSkipped.display_label).toBe("Partial");
    expect(acceptedPlusSkipped.breakdown).toMatchObject({ total: 2, accepted: 1, skipped: 1 });

    // 11. Accepted + analysis-only => Partial (preserves diagnostics and backend IDs)
    const analysisDiagJob = jobRow("ao1", {
      stage_id: "cv-analysis",
      current_stage_id: "cv-analysis",
      status: "passed",
      current_cv_version_id: null,
      reason_code: "awaiting_generation",
      experience_evidence_summary: { mode: "strict", gaps: [{ requirement: "Kubernetes" }] },
    });
    const acceptedJob = jobRow("a1", {
      stage_id: "cv-generation",
      current_stage_id: "cv-generation",
      status: "generated",
      current_cv_version_id: "v1",
      capabilities: { download_md: true, download_pdf: true, download_zip: true },
    });
    const mergedAcceptedAndAnalysis = mergeCvStageJobs([analysisDiagJob], [acceptedJob]);
    expect(mergedAcceptedAndAnalysis.find((j) => j.run_job_id === "ao1")?.experience_evidence_summary?.gaps).toEqual([
      { requirement: "Kubernetes" },
    ]);
    expect(mergedAcceptedAndAnalysis.find((j) => j.run_job_id === "ao1")?.reason_code).toBe("awaiting_generation");

    const acceptedPlusAnalysisOnly = projectWithJobs(mergedAcceptedAndAnalysis, {
      "cv-generation": { status: "partial" },
    });
    expect(acceptedPlusAnalysisOnly.status).toBe("partial");
    expect(acceptedPlusAnalysisOnly.display_label).toBe("Partial");
    expect(acceptedPlusAnalysisOnly.backend_stage_ids).toEqual(["cv-analysis", "cv-generation"]);
    expect(acceptedPlusAnalysisOnly.breakdown).toMatchObject({
      total: 2,
      accepted: 1,
      analysis_only: 1,
    });
  });

  it("drains more than 200 pages with bounded concurrency and surfaces page errors", async () => {
    let active = 0;
    let maxActive = 0;
    const totalPages = 205;

    const items = await fetchAllPaginatedItems(
      async (page) => {
        active += 1;
        maxActive = Math.max(maxActive, active);
        await new Promise((resolve) => setTimeout(resolve, 0));
        active -= 1;
        return {
          data: [{ id: `row-${page}` }],
          page,
          page_size: 50,
          total_items: totalPages * 50,
          total_pages: totalPages,
        };
      },
      { pageSize: 50 }
    );

    expect(items).toHaveLength(totalPages);
    expect(items[0]).toEqual({ id: "row-1" });
    expect(items[204]).toEqual({ id: "row-205" });
    expect(maxActive).toBeLessThanOrEqual(DEFAULT_PAGINATION_CONCURRENCY);
    expect(maxActive).toBeGreaterThan(1);

    await expect(
      fetchAllPaginatedItems(async (page) => {
        if (page === 2) {
          throw new Error("Page 2 failed");
        }
        return {
          data: [{ id: `row-${page}` }],
          page,
          page_size: 50,
          total_items: 150,
          total_pages: 3,
        };
      })
    ).rejects.toThrow("Page 2 failed");
  });

  it("projects generation-only new runs (5 backend stages, no cv-analysis) accurately", () => {
    const newRunStages: RunStageResource[] = [
      { stage_id: "enrichment", label: "Enrichment", ordinal: 1, status: "succeeded", results_available: true },
      { stage_id: "screening", label: "Screening", ordinal: 2, status: "succeeded", results_available: true },
      { stage_id: "shortlisting", label: "Shortlisting", ordinal: 3, status: "succeeded", results_available: true },
      { stage_id: "ranking", label: "Ranking", ordinal: 4, status: "succeeded", results_available: true },
      { stage_id: "cv-generation", label: "CV Generation", ordinal: 5, status: "running", results_available: false },
    ];
    const activeRun = baseRun({
      backend_status: "running",
      progress: { completed: 4, total: 5 },
      stages: newRunStages,
    });
    const activeProjected = projectVisibleStages(newRunStages, {
      run: activeRun,
      cvJobs: [jobRow("g1", { status: "running", latest_cv_generation_status: "running" })],
    });
    expect(activeProjected).toHaveLength(5);
    expect(activeProjected[4].stage_id).toBe("cv-generation");
    expect(activeProjected[4].backend_stage_ids).toEqual(["cv-generation"]);
    expect(activeProjected[4].status).toBe("running");
    expect(activeProjected[4].display_label).toBe("Running");
    expect(projectVisibleProgress(activeRun, activeProjected)).toEqual({ completed: 4, total: 5 });

    const terminalStages: RunStageResource[] = newRunStages.map((s) =>
      s.stage_id === "cv-generation"
        ? { ...s, status: "partial", results_available: true, recomputed_counts: { passed: 2, rejected: 1 } }
        : s
    );
    const terminalRun = baseRun({
      backend_status: "succeeded",
      progress: { completed: 5, total: 5 },
      stages: terminalStages,
    });
    const terminalProjected = projectVisibleStages(terminalStages, {
      run: terminalRun,
      cvJobs: [
        jobRow("g1", {
          current_cv_version_id: "v1",
          capabilities: { download_md: true, download_pdf: true, download_zip: true, regenerate_cv: true },
        }),
        jobRow("g2", {
          current_cv_version_id: "v2",
          latest_cv_generation_status: "pdf_failed",
          capabilities: { download_md: true, download_pdf: false, download_zip: true, regenerate_cv: true },
        }),
        jobRow("g3", {
          status: "failed",
          result_bucket: "rejected",
          latest_cv_generation_status: "generation_failed",
          reason_code: "validation_failed",
          capabilities: { download_md: false, download_pdf: false, download_zip: false },
        }),
      ],
    });
    expect(terminalProjected).toHaveLength(5);
    expect(terminalProjected[4].backend_stage_ids).toEqual(["cv-generation"]);
    expect(terminalProjected[4].status).toBe("partial");
    expect(terminalProjected[4].display_label).toBe("Partial");
    expect(terminalProjected[4].recomputed_counts).toEqual({ passed: 2, rejected: 1 });
    expect(terminalProjected[4].breakdown).toMatchObject({
      total: 3,
      accepted: 1,
      pdf_failed: 1,
      failed: 1,
      analysis_only: 0,
    });
    expect(projectVisibleProgress(terminalRun, terminalProjected)).toEqual({ completed: 5, total: 5 });

    const markup = renderToStaticMarkup(
      React.createElement(StageCards, {
        stages: terminalStages,
        selectedStage: "cv-generation",
        onSelectStage: () => {},
        run: terminalRun,
      })
    );
    expect(markup).toContain('data-stage-id="cv-generation"');
    expect(markup).toContain('data-backend-stage-ids="cv-generation"');
    expect(markup).not.toContain("CV Analysis");
  });

  it("projects legacy analysis-only partial history without inventing generated CVs", () => {
    const legacyStages: RunStageResource[] = [
      { stage_id: "enrichment", label: "Enrichment", ordinal: 1, status: "succeeded", results_available: true },
      { stage_id: "screening", label: "Screening", ordinal: 2, status: "succeeded", results_available: true },
      { stage_id: "shortlisting", label: "Shortlisting", ordinal: 3, status: "succeeded", results_available: true },
      { stage_id: "ranking", label: "Ranking", ordinal: 4, status: "succeeded", results_available: true },
      { stage_id: "cv-analysis", label: "CV Analysis", ordinal: 5, status: "partial", results_available: true, recomputed_counts: { passed: 1, rejected: 1 } },
    ];
    const legacyJobs: RunJobItem[] = [
      jobRow("a1", {
        stage_id: "cv-analysis",
        current_stage_id: "cv-analysis",
        status: "passed",
        result_bucket: "passed",
        experience_evidence_summary: { professional_experience: { verified_requirement_ids: ["req-1"] } },
        capabilities: { bookmark: true },
      }),
      jobRow("a2", {
        stage_id: "cv-analysis",
        current_stage_id: "cv-analysis",
        status: "failed",
        result_bucket: "rejected",
        reason_code: "insufficient_evidence",
        capabilities: { bookmark: true },
      }),
    ];
    const projected = projectVisibleStages(legacyStages, {
      run: baseRun({
        backend_status: "failed",
        partial_completion: true,
        counts: { total: 10, passed: 1, rejected: 9, skipped: 0, cvs_generated: 0 },
        stages: legacyStages,
      }),
      cvJobs: legacyJobs,
    });
    expect(projected).toHaveLength(5);
    expect(projected[4].stage_id).toBe("cv-generation");
    expect(projected[4].backend_stage_ids).toEqual(["cv-analysis"]);
    expect(projected[4].status).toBe("partial");
    expect(projected[4].display_label).toBe("Partial");
    expect(projected[4].has_generated_cv).toBe(false);
    expect(projected[4].recomputed_counts).toEqual({ passed: 1, rejected: 1 });
    expect(projected[4].breakdown).toMatchObject({
      total: 2,
      analysis_only: 1,
      failed: 1,
      accepted: 0,
      pdf_failed: 0,
    });
  });

  it("projects complete analysis-plus-generation history and partially populated dual-stage history with deduplicated counts", () => {
    const analysisJobs: RunJobItem[] = [
      jobRow("j1", {
        stage_id: "cv-analysis",
        current_stage_id: "cv-analysis",
        status: "passed",
        experience_evidence_summary: { professional_experience: { verified_requirement_ids: ["r1"] } },
      }),
      jobRow("j2", {
        stage_id: "cv-analysis",
        current_stage_id: "cv-analysis",
        status: "passed",
      }),
      jobRow("j3", {
        stage_id: "cv-analysis",
        current_stage_id: "cv-analysis",
        status: "failed",
        result_bucket: "rejected",
        reason_code: "insufficient_evidence",
        failure_code: "EVIDENCE_GAP",
      }),
      jobRow("j4", {
        stage_id: "cv-analysis",
        current_stage_id: "cv-analysis",
        status: "passed",
        result_bucket: "passed",
      }),
    ];
    const generationJobs: RunJobItem[] = [
      jobRow("j1", {
        stage_id: "cv-generation",
        current_stage_id: "cv-generation",
        current_cv_version_id: "v1",
        capabilities: { download_md: true, download_pdf: true, download_zip: true, regenerate_cv: true },
      }),
      jobRow("j2", {
        stage_id: "cv-generation",
        current_stage_id: "cv-generation",
        current_cv_version_id: "v2",
        latest_cv_generation_status: "pdf_failed",
        capabilities: { download_md: true, download_pdf: false, download_zip: true, regenerate_cv: true },
      }),
      jobRow("j3", {
        stage_id: "cv-generation",
        current_stage_id: "cv-generation",
        status: "pending",
      }),
      jobRow("j5", {
        stage_id: "cv-generation",
        current_stage_id: "cv-generation",
        status: "review_required",
        latest_cv_generation_status: "review_required",
        result_bucket: "rejected",
        current_cv_version_id: null,
        cv_versions_count: 1,
        capabilities: { download_md: false, download_pdf: false, download_zip: true, regenerate_cv: false },
      }),
    ];

    const merged = mergeCvStageJobs(analysisJobs, generationJobs);
    expect(merged).toHaveLength(5);
    expect(merged.find((j) => j.run_job_id === "j1")?.experience_evidence_summary).toEqual({
      professional_experience: { verified_requirement_ids: ["r1"] },
    });
    expect(merged.find((j) => j.run_job_id === "j3")).toMatchObject({
      stage_id: "cv-analysis",
      status: "failed",
      reason_code: "insufficient_evidence",
      failure_code: "EVIDENCE_GAP",
      backend_stage_ids: ["cv-analysis", "cv-generation"],
    });
    expect(merged.find((j) => j.run_job_id === "j4")?.backend_stage_ids).toEqual(["cv-analysis"]);
    expect(merged.find((j) => j.run_job_id === "j5")?.backend_stage_ids).toEqual(["cv-generation"]);

    const projected = projectVisibleStages(
      baseStages({
        "cv-analysis": { status: "partial" },
        "cv-generation": { status: "partial" },
      }),
      {
        run: baseRun({ backend_status: "failed", partial_completion: true }),
        cvJobs: [...analysisJobs, ...generationJobs],
      }
    );
    expect(projected).toHaveLength(5);
    expect(projected[4].status).toBe("partial");
    expect(projected[4].display_label).toBe("Partial");
    expect(projected[4].backend_stage_ids).toEqual(["cv-analysis", "cv-generation"]);
    expect(projected[4].recomputed_counts).toEqual({ passed: 3, rejected: 2 });
    expect(projected[4].breakdown).toEqual({
      total: 5,
      passed: 3,
      rejected: 2,
      skipped: 0,
      accepted: 1,
      review_required: 1,
      pdf_failed: 1,
      failed: 1,
      analysis_only: 1,
      running: 0,
    });
  });

  it("parses complete backend meta.cv_outcomes and projects CV stage without per-job array draining", () => {
    expect(parseCvOutcomeBreakdown({})).toBeNull();
    expect(parseCvOutcomeBreakdown({ total: 5, accepted: 2 })).toBeNull();

    const parsed = parseCvOutcomeBreakdown({
      total: 120,
      passed: 95,
      rejected: 15,
      skipped: 5,
      accepted: 80,
      review_required: 10,
      pdf_failed: 10,
      failed: 5,
      analysis_only: 5,
      running: 5,
    });
    expect(parsed).toEqual({
      total: 120,
      passed: 95,
      rejected: 15,
      skipped: 5,
      accepted: 80,
      review_required: 10,
      pdf_failed: 10,
      failed: 5,
      analysis_only: 5,
      running: 5,
    });

    const projected = projectVisibleStages(
      baseStages({
        "cv-analysis": { status: "succeeded", results_available: true },
        "cv-generation": { status: "running", results_available: true },
      }),
      {
        run: baseRun({ backend_status: "running" }),
        cvBreakdown: parsed,
      }
    );
    expect(projected[4].breakdown).toEqual(parsed);
    expect(projected[4].status).toBe("partial");
    expect(projected[4].recomputed_counts).toEqual({ passed: 95, rejected: 15 });
  });

  it("projects independent content quality, termination context, and PDF status for canonical markdown outcomes", () => {
    const validatedPdfFailed = resolveJobCvOutcome(
      jobRow("v-pf", {
        status: "generated",
        latest_cv_generation_status: "pdf_failed",
        pdf_status: "failed",
        pdf_error_message: "Renderer timed out",
        current_cv_version_id: "cv-1",
        capabilities: { download_md: true, download_pdf: false, download_zip: true },
      })
    );
    expect(validatedPdfFailed).toMatchObject({
      contentQuality: "validated",
      qualityLabel: "Validated",
      pdfOutcome: "failed",
      pdfLabel: "PDF failed",
      pdfDetail: "Renderer timed out",
      downloadQualityTag: null,
    });

    const reviewBudgetExhaustedWithPdf = resolveJobCvOutcome(
      jobRow("rr-budget", {
        status: "review_required",
        latest_cv_generation_status: "review_required",
        termination_reason: "budget_exhausted",
        verdict: "REVISE",
        revision_count: 3,
        revision_budget: 3,
        pdf_status: "generated",
        current_cv_version_id: "cv-2",
        capabilities: { download_md: true, download_pdf: true, download_zip: true },
      })
    );
    expect(reviewBudgetExhaustedWithPdf).toMatchObject({
      contentQuality: "review_required",
      qualityLabel: "Review required",
      terminationContext: "Editorial budget exhausted after REVISE (3/3 rounds)",
      pdfOutcome: "ready",
      pdfLabel: "PDF ready",
      downloadQualityTag: "review-required",
    });

    const explicitReviewNoPdf = resolveJobCvOutcome(
      jobRow("rr-explicit", {
        status: "review_required",
        latest_cv_generation_status: "review_required",
        termination_reason: "validator_review_required",
        verdict: "REVIEW_REQUIRED",
        revision_count: 1,
        revision_budget: 3,
        pdf_status: "failed",
        current_cv_version_id: "cv-3",
        capabilities: { download_md: true, download_pdf: false, download_zip: true },
      })
    );
    expect(explicitReviewNoPdf).toMatchObject({
      contentQuality: "review_required",
      terminationContext: "Validator requested manual review (1/3 rounds)",
      pdfOutcome: "failed",
      pdfLabel: "PDF failed",
      downloadQualityTag: "review-required",
    });

    const notValidatedWithPdf = resolveJobCvOutcome(
      jobRow("nv-1", {
        status: "not_validated",
        latest_cv_generation_status: "not_validated",
        termination_reason: "validator_retries_exhausted",
        revision_count: 2,
        revision_budget: 3,
        pdf_status: "generated",
        current_cv_version_id: "cv-4",
        capabilities: { download_md: true, download_pdf: true, download_zip: true },
      })
    );
    expect(notValidatedWithPdf).toMatchObject({
      contentQuality: "not_validated",
      qualityLabel: "Not validated",
      terminationContext: "Validator technical retries exhausted (2/3 rounds)",
      pdfOutcome: "ready",
      pdfLabel: "PDF ready",
      downloadQualityTag: "not-validated",
    });

    const generationFailed = resolveJobCvOutcome(
      jobRow("gf-1", {
        status: "failed",
        latest_cv_generation_status: "generation_failed",
        reason_code: "no_usable_markdown",
        result_bucket: "rejected",
        current_cv_version_id: null,
        capabilities: { download_md: false, download_pdf: false, download_zip: false },
      })
    );
    expect(generationFailed).toMatchObject({
      contentQuality: "generation_failed",
      qualityLabel: "Generation failed",
      terminationContext: "No usable markdown",
      pdfOutcome: "unavailable",
      pdfLabel: "PDF unavailable",
      downloadQualityTag: null,
    });
  });

  it("summarizes and settles mixed batches containing validated, review_required, not_validated, pdf_failed, and failed items", () => {
    const mixedJobs: RunJobItem[] = [
      jobRow("m1", {
        status: "generated",
        current_cv_version_id: "v1",
        capabilities: { download_md: true, download_pdf: true, download_zip: true },
      }),
      jobRow("m2", {
        status: "review_required",
        latest_cv_generation_status: "review_required",
        termination_reason: "budget_exhausted",
        verdict: "REVISE",
        current_cv_version_id: "v2",
        capabilities: { download_md: true, download_pdf: true, download_zip: true },
      }),
      jobRow("m3", {
        status: "not_validated",
        latest_cv_generation_status: "not_validated",
        termination_reason: "validator_retries_exhausted",
        current_cv_version_id: "v3",
        capabilities: { download_md: true, download_pdf: false, download_zip: true },
      }),
      jobRow("m4", {
        status: "generated",
        latest_cv_generation_status: "pdf_failed",
        current_cv_version_id: "v4",
        capabilities: { download_md: true, download_pdf: false, download_zip: true },
      }),
      jobRow("m5", {
        status: "failed",
        latest_cv_generation_status: "generation_failed",
        result_bucket: "rejected",
        current_cv_version_id: null,
        capabilities: { download_md: false, download_pdf: false, download_zip: false },
      }),
    ];

    const breakdown = summarizeCvJobOutcomes(mixedJobs);
    expect(breakdown).toEqual({
      total: 5,
      passed: 4,
      rejected: 1,
      skipped: 0,
      accepted: 1,
      review_required: 1,
      not_validated: 1,
      pdf_failed: 1,
      failed: 1,
      analysis_only: 0,
      running: 0,
    });

    const settledStages = projectVisibleStages(
      baseStages({ "cv-generation": { status: "partial", results_available: true } }),
      {
        run: baseRun({ backend_status: "succeeded" }),
        cvJobs: mixedJobs,
      }
    );
    expect(settledStages[4].status).toBe("partial");
    expect(settledStages[4].display_label).toBe("Partial");
    expect(settledStages[4].has_generated_cv).toBe(true);
    expect(settledStages[4].detail).toContain("1 CV ready");
    expect(settledStages[4].detail).toContain("1 review required");
    expect(settledStages[4].detail).toContain("1 not validated");
    expect(settledStages[4].detail).toContain("1 PDF unavailable");
    expect(settledStages[4].detail).toContain("1 failed");
    expect(projectVisibleProgress(baseRun({ backend_status: "succeeded" }), settledStages)).toEqual({
      completed: 5,
      total: 5,
    });
  });

  it("keeps run/attempt lifecycle independent from known usable CV quality and PDF status, and preserves prior quality on later attempt failure", () => {
    const runningWithValidatedMdPdfFailed = resolveJobCvOutcome(
      jobRow("run-val-pf", {
        status: "running",
        latest_cv_generation_status: "running",
        content_quality: "validated",
        pdf_status: "failed",
        pdf_error_message: "Renderer crashed",
        current_cv_version_id: "cv-prior-1",
        capabilities: { download_md: true, download_pdf: false, download_zip: true },
      })
    );
    expect(runningWithValidatedMdPdfFailed).toMatchObject({
      contentQuality: "validated",
      qualityLabel: "Validated",
      pdfOutcome: "failed",
      pdfLabel: "PDF failed",
      pdfDetail: "Renderer crashed",
      lifecycleOutcome: "running",
      lifecycleLabel: "Attempt running",
    });

    const laterFailedPreservedValidated = resolveJobCvOutcome(
      jobRow("fail-val", {
        status: "failed",
        latest_cv_generation_status: "generation_failed",
        content_quality: "validated",
        last_attempt_error: "provider_timeout",
        pdf_status: "generated",
        current_cv_version_id: "cv-val-prior",
        capabilities: { download_md: true, download_pdf: true, download_zip: true },
      })
    );
    expect(laterFailedPreservedValidated).toMatchObject({
      contentQuality: "validated",
      qualityLabel: "Validated",
      pdfOutcome: "ready",
      pdfLabel: "PDF ready",
      lifecycleOutcome: "later_attempt_failed",
      lifecycleLabel: "Later attempt failed",
      lifecycleContext: "Later attempt failed (Provider timeout); preserved prior validated version",
    });

    const laterFailedPreservedReviewRequired = resolveJobCvOutcome(
      jobRow("fail-rr", {
        status: "failed",
        latest_cv_generation_status: "generation_failed",
        content_quality: "review_required",
        termination_reason: "budget_exhausted",
        verdict: "REVISE",
        revision_count: 3,
        revision_budget: 3,
        reason_code: "provider_timeout",
        pdf_status: "failed",
        current_cv_version_id: "cv-rr-prior",
        capabilities: { download_md: true, download_pdf: false, download_zip: true },
      })
    );
    expect(laterFailedPreservedReviewRequired).toMatchObject({
      contentQuality: "review_required",
      qualityLabel: "Review required",
      terminationContext: "Editorial budget exhausted after REVISE (3/3 rounds)",
      pdfOutcome: "failed",
      pdfLabel: "PDF failed",
      lifecycleOutcome: "later_attempt_failed",
      lifecycleLabel: "Later attempt failed",
      lifecycleContext: "Later attempt failed (Provider timeout); preserved prior review-required version",
      downloadQualityTag: "review-required",
    });

    const laterFailedPreservedNotValidated = resolveJobCvOutcome(
      jobRow("fail-nv", {
        status: "failed",
        latest_cv_generation_status: "generation_failed",
        content_quality: "not_validated",
        termination_reason: "validator_retries_exhausted",
        last_attempt_error: "Connection reset",
        pdf_status: "generated",
        current_cv_version_id: "cv-nv-prior",
        capabilities: { download_md: true, download_pdf: true, download_zip: true },
      })
    );
    expect(laterFailedPreservedNotValidated).toMatchObject({
      contentQuality: "not_validated",
      qualityLabel: "Not validated",
      terminationContext: "Validator technical retries exhausted",
      pdfOutcome: "ready",
      pdfLabel: "PDF ready",
      lifecycleOutcome: "later_attempt_failed",
      lifecycleLabel: "Later attempt failed",
      lifecycleContext: "Later attempt failed (Connection reset); preserved prior not-validated version",
      downloadQualityTag: "not-validated",
    });

    const breakdown = summarizeCvJobOutcomes([
      jobRow("fail-val", {
        status: "failed",
        latest_cv_generation_status: "generation_failed",
        content_quality: "validated",
        pdf_status: "generated",
        current_cv_version_id: "cv-val-prior",
        capabilities: { download_md: true, download_pdf: true, download_zip: true },
      }),
      jobRow("fail-rr", {
        status: "failed",
        latest_cv_generation_status: "generation_failed",
        content_quality: "review_required",
        pdf_status: "failed",
        current_cv_version_id: "cv-rr-prior",
        capabilities: { download_md: true, download_pdf: false, download_zip: true },
      }),
      jobRow("fail-nv", {
        status: "failed",
        latest_cv_generation_status: "generation_failed",
        content_quality: "not_validated",
        pdf_status: "generated",
        current_cv_version_id: "cv-nv-prior",
        capabilities: { download_md: true, download_pdf: true, download_zip: true },
      }),
    ]);
    expect(breakdown).toMatchObject({
      total: 3,
      passed: 3,
      rejected: 0,
      accepted: 1,
      review_required: 1,
      not_validated: 1,
      failed: 0,
    });
  });

  it("treats legacy pdf_failed rows with download_pdf=true as PDF ready without counting them as PDF unavailable, and surfaces pending PDF states", () => {
    const legacyValidPdfJob = jobRow("legacy-valid-pdf", {
      status: "generated",
      latest_cv_generation_status: "pdf_failed",
      content_quality: "validated",
      pdf_status: "generated",
      current_cv_version_id: "cv-legacy-valid",
      capabilities: { download_md: true, download_pdf: true, download_zip: true },
    });
    expect(resolveJobCvOutcome(legacyValidPdfJob)).toMatchObject({
      contentQuality: "validated",
      qualityLabel: "Validated",
      pdfOutcome: "ready",
      pdfLabel: "PDF ready",
      downloadQualityTag: null,
    });

    const pendingActiveJob = jobRow("pending-active", {
      status: "running",
      latest_cv_generation_status: "running",
      content_quality: "review_required",
      pdf_status: "pending",
      current_cv_version_id: "cv-pending-active",
      capabilities: { download_md: true, download_pdf: false, download_zip: true },
    });
    expect(resolveJobCvOutcome(pendingActiveJob)).toMatchObject({
      contentQuality: "review_required",
      pdfOutcome: "pending",
      pdfLabel: "PDF pending",
      pdfDetail: "PDF conversion in progress",
      lifecycleOutcome: "running",
      downloadQualityTag: "review-required",
    });

    const pendingInterruptedJob = jobRow("pending-interrupted", {
      status: "generated",
      latest_cv_generation_status: "generated",
      content_quality: "not_validated",
      pdf_status: "pending",
      current_cv_version_id: "cv-pending-int",
      capabilities: { download_md: true, download_pdf: false, download_zip: true },
    });
    expect(resolveJobCvOutcome(pendingInterruptedJob)).toMatchObject({
      contentQuality: "not_validated",
      pdfOutcome: "pending",
      pdfLabel: "PDF pending",
      pdfDetail: "PDF conversion pending; retry available",
      downloadQualityTag: "not-validated",
    });

    const breakdown = summarizeCvJobOutcomes([legacyValidPdfJob]);
    expect(breakdown).toMatchObject({
      total: 1,
      passed: 1,
      accepted: 1,
      pdf_failed: 0,
    });
  });
});
