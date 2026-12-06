import { describe, it, expect } from "vitest";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import {
  VISIBLE_PIPELINE_STAGES,
  buildMergedCvJobsPage,
  mergeCvJobsResponses,
  mergeCvStageJobs,
  normalizeVisibleStageId,
  projectVisibleProgress,
  projectVisibleStages,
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
    expect(reviewRequired[4].display_label).toBe("Review Required");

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
    expect(pdfFailed[4].status).toBe("warning");
    expect(pdfFailed[4].display_label).toBe("CV Available · PDF Unavailable");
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
});
