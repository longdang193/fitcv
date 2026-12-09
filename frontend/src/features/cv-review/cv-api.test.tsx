import { describe, it, expect, vi, beforeEach } from "vitest";
import { apiClient } from "../../lib/api-client";
import {
  fetchCvVersions,
  fetchCvPreview,
  downloadCvVersion,
  downloadCvPdf,
  downloadJobCvArchive,
  formatQualityLabeledFilename,
  resolveJobCvCapabilities,
  regenerateCvVersion,
  generateManualCvVersion,
  retryCvPdf,
  fetchCvReviewResource,
  applyCvReviewAction,
} from "./api";
import type { RunJobItem } from "../runs/types";

describe("CV Review route and contracts", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("fetches ordered CV versions for a run job", async () => {
    const mockVersions = [
      {
        version_id: "cv-ver-2",
        run_id: "run-1",
        run_job_id: "job-1",
        job_url: "https://job.url",
        ordinal: 2,
        generation_status: "generated",
        content_checksum: "sha256-abc",
        content_length: 120,
        media_type: "text/markdown; charset=utf-8",
        filename: "cv-ver-2.md",
        parent_cv_version_id: "cv-ver-1",
        created_at: "2026-08-30T10:00:00Z",
        review_state: "approved",
        capabilities: { download: true, preview: true, regenerate: true },
      },
      {
        version_id: "cv-ver-1",
        run_id: "run-1",
        run_job_id: "job-1",
        job_url: "https://job.url",
        ordinal: 1,
        generation_status: "generated",
        content_checksum: "sha256-def",
        content_length: 100,
        media_type: "text/markdown; charset=utf-8",
        filename: "cv-ver-1.md",
        parent_cv_version_id: null,
        created_at: "2026-08-30T09:00:00Z",
        review_state: "none",
        capabilities: { download: true, preview: true, regenerate: true },
      },
    ];

    globalThis.fetch = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      headers: new Headers({ "content-type": "application/json" }),
      json: async () => ({ data: mockVersions }),
    } as any);

    const data = await fetchCvVersions("run-1", "job-1");
    expect(data).toHaveLength(2);
    expect(data[0].version_id).toBe("cv-ver-2");
    expect(data[0].ordinal).toBe(2);
    expect(data[0].parent_cv_version_id).toBe("cv-ver-1");
  });

  it("fetches preview bytes and validates checksum/media-type headers", async () => {
    const sampleMarkdown = "# Jane Doe\nSoftware Engineer";
    globalThis.fetch = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      headers: new Headers({
        "content-type": "text/markdown; charset=utf-8",
        "etag": '"sha-999"',
        "content-length": String(sampleMarkdown.length),
        "x-cv-version-id": "cv-ver-1",
        "content-disposition": "inline",
      }),
      text: async () => sampleMarkdown,
    } as any);

    const preview = await fetchCvPreview("cv-ver-1");
    expect(preview.version_id).toBe("cv-ver-1");
    expect(preview.content).toBe(sampleMarkdown);
    expect(preview.media_type).toContain("text/markdown");
    expect(preview.checksum).toBe("sha-999");
  });

  it("handles retryable 409 pending preview states", async () => {
    globalThis.fetch = vi.fn().mockResolvedValue({
      ok: false,
      status: 409,
      headers: new Headers({ "content-type": "application/json" }),
      json: async () => ({
        error: {
          code: "artifact_not_available",
          message: "CV preview is not available for this version.",
          retryable: true,
          action: "Wait for generation and retry.",
        },
      }),
    } as any);

    await expect(fetchCvPreview("cv-pending")).rejects.toMatchObject({
      status: 409,
      code: "artifact_not_available",
      retryable: true,
      action: "Wait for generation and retry.",
    });
  });

  it("triggers CV version download", async () => {
    globalThis.fetch = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      headers: new Headers({
        "content-type": "text/markdown",
        "content-disposition": 'attachment; filename="cv-custom.md"',
      }),
      blob: async () => new Blob(["# CV"]),
    } as any);

    await expect(downloadCvVersion("cv-123")).resolves.toBeUndefined();
  });

  it("requests CV regeneration with idempotency key", async () => {
    globalThis.fetch = vi.fn().mockResolvedValue({
      ok: true,
      status: 202,
      headers: new Headers({ "content-type": "application/json" }),
      json: async () => ({
        data: {
          action_id: "act-123",
          status: "queued",
          queue_job_id: "qjob-456",
        },
      }),
    } as any);

    const res = await regenerateCvVersion("run-1", "job-1", "cv-ver-1", "idem-key-1");
    expect(res.action_id).toBe("act-123");
    expect(res.status).toBe("queued");
  });

  it("uses canonical review resource and action routes with idempotency", async () => {
    const requests: Array<{ url: string; options?: any }> = [];
    globalThis.fetch = vi.fn().mockImplementation(async (url: string, options?: any) => {
      requests.push({ url, options });
      return {
        ok: true,
        status: url.endsWith("/actions") ? 202 : 200,
        headers: new Headers({ "content-type": "application/json" }),
        json: async () => ({
          data: {
            run_id: "run-1",
            run_job_id: "job-1",
             status: "review_required",
             review_revision: "revision-1",
             uncertainties: [{ uncertainty_id: "u-1", resolution_key: "skill:sql" }],
            allowed_actions: ["RESOLVE_WITH_ANSWER"],
          },
        }),
      };
    });

    const resource = await fetchCvReviewResource("run-1", "job-1");
    expect(resource.status).toBe("review_required");
    await applyCvReviewAction("run-1", "job-1", {
      review_item_id: "review-1",
      uncertainty_id: "u-1",
       resolution_key: "skill:sql",
       review_revision: "revision-1",
       action: "RESOLVE_WITH_ANSWER",
      answer_text: "Used SQL for four years.",
    }, "idem-review-1");
    expect(requests[0].url).toBe("/runs/run-1/jobs/job-1/cv-review");
    expect(requests[1].url).toBe("/runs/run-1/jobs/job-1/cv-review/actions");
    expect(requests[1].options.headers["Idempotency-Key"]).toBe("idem-review-1");
    expect(JSON.parse(requests[1].options.body).review_revision).toBe("revision-1");
  });

  it("uses root API routes for preview and download", async () => {
    let requestedUrl = "";
    globalThis.fetch = vi.fn().mockImplementation(async (url: string) => {
      requestedUrl = url;
      return {
        ok: true,
        status: 200,
        headers: new Headers({
          "content-type": "text/markdown; charset=utf-8",
          "etag": '"sha-999"',
          "content-length": "10",
          "x-cv-version-id": "cv-ver-base",
        }),
        text: async () => "content",
        blob: async () => new Blob(["content"]),
      };
    });

    await fetchCvPreview("cv-ver-base");
    expect(requestedUrl).toBe("/cv-versions/cv-ver-base/preview");

    await downloadCvVersion("cv-ver-base");
    expect(requestedUrl).toBe("/cv-versions/cv-ver-base/download");
  });

  it("downloads verified PDF and run-job ZIP archive via canonical routes", async () => {
    const downloadSpy = vi.spyOn(apiClient, "download").mockResolvedValue(undefined);

    await downloadCvPdf("cv-ver-1", "custom.pdf");
    expect(downloadSpy).toHaveBeenNthCalledWith(1, "/cv-versions/cv-ver-1/pdf", "custom.pdf");

    await downloadJobCvArchive("run-1", "job-1");
    expect(downloadSpy).toHaveBeenNthCalledWith(
      2,
      "/runs/run-1/jobs/job-1/cvs.zip",
      "fitcv-job-job-1-cvs.zip"
    );
  });

  it("rejects empty identifiers for MD, PDF, and ZIP downloads", async () => {
    await expect(downloadCvVersion("")).rejects.toThrow(/version ID/i);
    await expect(downloadCvPdf(" ")).rejects.toThrow(/version ID/i);
    await expect(downloadJobCvArchive("", "job-1")).rejects.toThrow(/Run ID/i);
    await expect(downloadJobCvArchive("run-1", "")).rejects.toThrow(/Run Job ID/i);
  });

  it("resolves MD, PDF, ZIP, and regenerate capabilities independently", () => {
    const baseJob: RunJobItem = {
      run_job_id: "job-1",
      job_id: "j-1",
      title: "Engineer",
      company: "Acme",
      current_stage_id: "cv-generation",
      status: "generated",
      result_bucket: "passed",
      current_cv_version_id: "cv-1",
      cv_versions_count: 2,
    };

    // Explicit all enabled
    expect(
      resolveJobCvCapabilities({
        ...baseJob,
        capabilities: { download_md: true, download_pdf: true, download_zip: true, regenerate_cv: true },
      })
    ).toMatchObject({
      mdAvailable: true,
      pdfAvailable: true,
      zipAvailable: true,
      regenerateAvailable: true,
    });

    // PDF failed / unavailable keeps MD and ZIP enabled
    expect(
      resolveJobCvCapabilities({
        ...baseJob,
        latest_cv_generation_status: "pdf_failed",
        capabilities: { download_md: true, download_pdf: false, download_zip: true, regenerate_cv: true },
      })
    ).toMatchObject({
      mdAvailable: true,
      pdfAvailable: false,
      zipAvailable: true,
      regenerateAvailable: true,
    });

    // Historical record lacking PDF proof does not invent verified PDF capability
    expect(
      resolveJobCvCapabilities({
        ...baseJob,
        capabilities: { download_cv: true, regenerate_cv: false },
      })
    ).toMatchObject({
      mdAvailable: true,
      pdfAvailable: false,
      zipAvailable: true,
      regenerateAvailable: false,
    });

    // Retained drafts only (no published current_cv_version_id) allows ZIP only
    expect(
      resolveJobCvCapabilities({
        ...baseJob,
        current_cv_version_id: null,
        cv_versions_count: 1,
        capabilities: { download_md: false, download_pdf: false, download_zip: true, regenerate_cv: false },
      })
    ).toMatchObject({
      mdAvailable: false,
      pdfAvailable: false,
      zipAvailable: true,
      regenerateAvailable: false,
    });
  });

  it("resolves review-required capabilities with and without a previously accepted version", () => {
    const baseReviewJob: RunJobItem = {
      run_job_id: "job-rr",
      job_id: "job-rr",
      job_url: "https://example.com/job/rr",
      title: "Staff Engineer",
      company: "Example",
      current_stage_id: "cv-generation",
      status: "review_required",
      latest_cv_generation_status: "review_required",
      result_bucket: "rejected",
      cv_versions_count: 1,
    };

    // Without a previously accepted version: MD/PDF unavailable with review-required reason; ZIP independent
    const draftOnly = resolveJobCvCapabilities({
      ...baseReviewJob,
      current_cv_version_id: null,
      capabilities: { download_md: false, download_pdf: false, download_zip: true, regenerate_cv: false },
    });
    expect(draftOnly).toMatchObject({
      mdAvailable: false,
      pdfAvailable: false,
      zipAvailable: true,
    });
    expect(draftOnly.mdUnavailableReason).toMatch(/review|accepted/i);
    expect(draftOnly.pdfUnavailableReason).toMatch(/review|accepted/i);

    // Without retained inventory either: all three unavailable
    const noArtifacts = resolveJobCvCapabilities({
      ...baseReviewJob,
      current_cv_version_id: null,
      cv_versions_count: 0,
      capabilities: { download_md: false, download_pdf: false, download_zip: false, regenerate_cv: false },
    });
    expect(noArtifacts).toMatchObject({
      mdAvailable: false,
      pdfAvailable: false,
      zipAvailable: false,
    });
    expect(noArtifacts.zipUnavailableReason).toBeTruthy();

    // With a previously accepted version: MD/PDF reflect the published version; ZIP remains independent
    const withAcceptedVersion = resolveJobCvCapabilities({
      ...baseReviewJob,
      current_cv_version_id: "cv-accepted-1",
      cv_versions_count: 2,
      result_bucket: "passed",
      capabilities: { download_md: true, download_pdf: true, download_zip: true, regenerate_cv: true },
    });
    expect(withAcceptedVersion).toMatchObject({
      mdAvailable: true,
      pdfAvailable: true,
      zipAvailable: true,
      regenerateAvailable: true,
    });

    // With accepted version whose PDF failed verification, and independent ZIP disabled
    const withAcceptedMdOnly = resolveJobCvCapabilities({
      ...baseReviewJob,
      current_cv_version_id: "cv-accepted-1",
      cv_versions_count: 2,
      result_bucket: "passed",
      capabilities: { download_md: true, download_pdf: false, download_zip: false, regenerate_cv: false },
    });
    expect(withAcceptedMdOnly).toMatchObject({
      mdAvailable: true,
      pdfAvailable: false,
      zipAvailable: false,
    });
    expect(withAcceptedMdOnly.pdfUnavailableReason).toBeTruthy();
  });

  it("preserves structured server error payloads on failed downloads", async () => {
    const jsonErrorResponse = (status: number, statusText: string, body: unknown) =>
      new Response(JSON.stringify(body), {
        status,
        statusText,
        headers: { "Content-Type": "application/json" },
      });

    vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(
        jsonErrorResponse(404, "Not Found", {
          error: {
            code: "pdf_not_found",
            message: "No verified PDF is available for this CV version.",
            action: "Download Markdown or ZIP instead.",
            retryable: false,
          },
        })
      )
      .mockResolvedValueOnce(
        jsonErrorResponse(409, "Conflict", {
          error: {
            code: "archive_integrity_error",
            message: "Retained artifact checksum mismatch.",
            action: "Regenerate the CV to rebuild retained artifacts.",
            retryable: false,
          },
        })
      );

    await expect(downloadCvPdf("cv-1")).rejects.toMatchObject({
      name: "ApiClientError",
      status: 404,
      code: "pdf_not_found",
      message: "No verified PDF is available for this CV version.",
      action: "Download Markdown or ZIP instead.",
      retryable: false,
    });

    await expect(downloadJobCvArchive("run-1", "job-1")).rejects.toMatchObject({
      name: "ApiClientError",
      status: 409,
      code: "archive_integrity_error",
      message: "Retained artifact checksum mismatch.",
      action: "Regenerate the CV to rebuild retained artifacts.",
      retryable: false,
    });
  });

  it("uses generic status fallback instead of raw non-JSON text on failed downloads", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response("Traceback (most recent call last): internal path /var/data/secret", {
        status: 500,
        statusText: "Internal Server Error",
        headers: { "Content-Type": "text/plain" },
      })
    );

    await expect(downloadCvVersion("cv-1")).rejects.toMatchObject({
      name: "ApiClientError",
      status: 500,
      code: "download_failed",
      message: "Failed to download file: Internal Server Error",
    });
  });

  it("labels unvalidated and review-required downloadable filenames without double-tagging", () => {
    expect(formatQualityLabeledFilename("cv-123.md", "validated")).toBe("cv-123.md");
    expect(formatQualityLabeledFilename("cv-123.md", "review_required")).toBe("cv-123-review-required.md");
    expect(formatQualityLabeledFilename("cv-123.pdf", "not_validated")).toBe("cv-123-not-validated.pdf");
    expect(formatQualityLabeledFilename("fitcv-job-j1-cvs.zip", "review_required")).toBe(
      "fitcv-job-j1-review-required-cvs.zip"
    );
    expect(formatQualityLabeledFilename("fitcv-job-j1-cvs.zip", "not_validated")).toBe(
      "fitcv-job-j1-not-validated-cvs.zip"
    );
    expect(formatQualityLabeledFilename("cv-123-review-required.md", "review_required")).toBe(
      "cv-123-review-required.md"
    );
  });

  it("applies quality-labeled filenames across MD, PDF, and ZIP downloads even when server Content-Disposition omits the status", async () => {
    const downloadSpy = vi.spyOn(apiClient, "download").mockResolvedValue(undefined);

    await downloadCvVersion("cv-rr-1", "cv-rr.md", { qualityStatus: "review_required" });
    expect(downloadSpy).toHaveBeenNthCalledWith(
      1,
      "/cv-versions/cv-rr-1/download",
      "cv-rr-review-required.md",
      expect.objectContaining({ filenameTransform: expect.any(Function) })
    );
    const mdTransform = downloadSpy.mock.calls[0][2]?.filenameTransform;
    expect(mdTransform?.("server-cv.md")).toBe("server-cv-review-required.md");

    await downloadCvPdf("cv-nv-1", "cv-nv.pdf", { qualityStatus: "not_validated" });
    expect(downloadSpy).toHaveBeenNthCalledWith(
      2,
      "/cv-versions/cv-nv-1/pdf",
      "cv-nv-not-validated.pdf",
      expect.objectContaining({ filenameTransform: expect.any(Function) })
    );
    const pdfTransform = downloadSpy.mock.calls[1][2]?.filenameTransform;
    expect(pdfTransform?.("fitcv-cv-1.pdf")).toBe("fitcv-cv-1-not-validated.pdf");

    await downloadJobCvArchive("run-1", "job-nv", { qualityStatus: "not_validated" });
    expect(downloadSpy).toHaveBeenNthCalledWith(
      3,
      "/runs/run-1/jobs/job-nv/cvs.zip",
      "fitcv-job-job-nv-not-validated-cvs.zip",
      expect.objectContaining({ filenameTransform: expect.any(Function) })
    );
    const zipTransform = downloadSpy.mock.calls[2][2]?.filenameTransform;
    expect(zipTransform?.("fitcv-job-job-nv-cvs.zip")).toBe("fitcv-job-job-nv-not-validated-cvs.zip");
  });

  it("enables MD, PDF, and ZIP independently for not_validated and review_required jobs with usable artifacts", () => {
    const notValidatedWithPdf = resolveJobCvCapabilities({
      run_job_id: "job-nv",
      job_id: "j-nv",
      title: "Data Engineer",
      company: "Acme",
      current_stage_id: "cv-generation",
      status: "not_validated",
      latest_cv_generation_status: "not_validated",
      result_bucket: "passed",
      current_cv_version_id: "cv-nv-1",
      cv_versions_count: 1,
      capabilities: { download_md: true, download_pdf: true, download_zip: true, regenerate_cv: true },
    });
    expect(notValidatedWithPdf).toMatchObject({
      mdAvailable: true,
      pdfAvailable: true,
      zipAvailable: true,
      regenerateAvailable: true,
    });

    const notValidatedWithoutMd = resolveJobCvCapabilities({
      run_job_id: "job-nv-empty",
      job_id: "j-nv-empty",
      title: "Data Engineer",
      company: "Acme",
      current_stage_id: "cv-generation",
      status: "not_validated",
      latest_cv_generation_status: "not_validated",
      result_bucket: "rejected",
      current_cv_version_id: null,
      cv_versions_count: 0,
      capabilities: { download_md: false, download_pdf: false, download_zip: false },
    });
    expect(notValidatedWithoutMd.mdAvailable).toBe(false);
    expect(notValidatedWithoutMd.mdUnavailableReason).toMatch(/validation/i);
  });

  it("enables PDF-only retry only when Markdown exists and PDF failed, and calls retry-pdf without upstream generation", async () => {
    const retryCapable = resolveJobCvCapabilities({
      run_job_id: "job-pdf-retry",
      job_id: "j-pdf-retry",
      title: "Backend Engineer",
      company: "Acme",
      current_stage_id: "cv-generation",
      status: "failed",
      result_bucket: "passed",
      latest_cv_generation_status: "generation_failed",
      content_quality: "review_required",
      pdf_status: "failed",
      pdf_error_message: "Renderer timed out",
      current_cv_version_id: "cv-rr-1",
      cv_versions_count: 2,
      capabilities: { download_md: true, download_pdf: false, download_zip: true, regenerate_cv: false },
    });
    expect(retryCapable).toMatchObject({
      mdAvailable: true,
      pdfAvailable: false,
      zipAvailable: true,
      retryPdfAvailable: true,
      regenerateAvailable: false,
    });

    const alreadyReady = resolveJobCvCapabilities({
      run_job_id: "job-pdf-ok",
      job_id: "j-pdf-ok",
      title: "Backend Engineer",
      company: "Acme",
      current_stage_id: "cv-generation",
      status: "generated",
      result_bucket: "passed",
      pdf_status: "generated",
      current_cv_version_id: "cv-ok-1",
      capabilities: { download_md: true, download_pdf: true, download_zip: true },
    });
    expect(alreadyReady.retryPdfAvailable).toBe(false);

    const noMarkdown = resolveJobCvCapabilities({
      run_job_id: "job-no-md",
      job_id: "j-no-md",
      title: "Backend Engineer",
      company: "Acme",
      current_stage_id: "cv-generation",
      status: "failed",
      result_bucket: "rejected",
      latest_cv_generation_status: "generation_failed",
      pdf_status: "failed",
      current_cv_version_id: null,
      capabilities: { download_md: false, download_pdf: false, download_zip: false },
    });
    expect(noMarkdown.retryPdfAvailable).toBe(false);

    const postSpy = vi.spyOn(apiClient, "post").mockResolvedValueOnce({
      data: {
        data: {
          version_id: "cv-rr-1",
          generation_status: "review_required",
          pdf_status: "generated",
          pdf_content_checksum: "a".repeat(64),
          evidence_state: "passed",
        },
      },
      status: 200,
    } as any);

    const result = await retryCvPdf("cv-rr-1");
    expect(postSpy).toHaveBeenCalledTimes(1);
    expect(postSpy).toHaveBeenCalledWith("/cv-versions/cv-rr-1/actions/retry-pdf");
    expect(result).toMatchObject({
      version_id: "cv-rr-1",
      generation_status: "review_required",
      pdf_status: "generated",
      evidence_state: "passed",
    });

    await expect(retryCvPdf("   ")).rejects.toThrow(/version ID/i);
  });

  it("keeps PDF capability aligned with download_pdf on legacy pdf_failed rows, multipage evidence, and pending PDF retry states", () => {
    const legacyPdfFailedWithValidBytes = resolveJobCvCapabilities({
      run_job_id: "job-legacy-valid-pdf",
      job_id: "j-legacy",
      title: "Senior Engineer",
      company: "Acme",
      current_stage_id: "cv-generation",
      status: "generated",
      latest_cv_generation_status: "pdf_failed",
      pdf_status: "generated",
      result_bucket: "passed",
      current_cv_version_id: "cv-legacy-1",
      cv_versions_count: 1,
      capabilities: { download_md: true, download_pdf: true, download_zip: true, regenerate_cv: true },
    });
    expect(legacyPdfFailedWithValidBytes).toMatchObject({
      mdAvailable: true,
      pdfAvailable: true,
      zipAvailable: true,
      retryPdfAvailable: false,
    });

    const multipageProofFallback = resolveJobCvCapabilities({
      run_job_id: "job-multipage",
      job_id: "j-multi",
      title: "Staff Engineer",
      company: "Acme",
      current_stage_id: "cv-generation",
      status: "generated",
      result_bucket: "passed",
      current_cv_version_id: "cv-multi-1",
      cv_versions_count: 1,
      final_artifact_evidence: {
        evidence_state: "passed",
        artifact_version_id: "cv-multi-1",
        content_checksum: "b".repeat(64),
        page_count: 2,
        page_fit_status: "fail",
        artifact_checksum: "a".repeat(64),
        render_proof: {
          render_status: "pass",
          page_count: 2,
          page_fit_status: "fail",
          artifact_checksum: "a".repeat(64),
          content_sha256: "b".repeat(64),
          template_sha256: "c".repeat(64),
          render_config_fingerprint: "d".repeat(64),
          renderer_contract_version: "fitcv_native_render_v1",
        },
      },
      capabilities: { download_md: true, download_zip: true },
    });
    expect(multipageProofFallback.pdfAvailable).toBe(true);

    const activePendingPdf = resolveJobCvCapabilities({
      run_job_id: "job-pdf-active-pending",
      job_id: "j-pending-1",
      title: "Engineer",
      company: "Acme",
      current_stage_id: "cv-generation",
      status: "running",
      latest_cv_generation_status: "running",
      content_quality: "validated",
      pdf_status: "pending",
      result_bucket: "passed",
      current_cv_version_id: "cv-pend-1",
      capabilities: { download_md: true, download_pdf: false, download_zip: true },
    });
    expect(activePendingPdf.pdfAvailable).toBe(false);
    expect(activePendingPdf.retryPdfAvailable).toBe(false);
    expect(activePendingPdf.pdfUnavailableReason).toMatch(/pending/i);

    const interruptedPendingPdf = resolveJobCvCapabilities({
      run_job_id: "job-pdf-interrupted-pending",
      job_id: "j-pending-2",
      title: "Engineer",
      company: "Acme",
      current_stage_id: "cv-generation",
      status: "generated",
      latest_cv_generation_status: "generated",
      content_quality: "validated",
      pdf_status: "pending",
      result_bucket: "passed",
      current_cv_version_id: "cv-pend-2",
      capabilities: { download_md: true, download_pdf: false, download_zip: true },
    });
    expect(interruptedPendingPdf.pdfAvailable).toBe(false);
    expect(interruptedPendingPdf.retryPdfAvailable).toBe(true);
    expect(interruptedPendingPdf.pdfUnavailableReason).toMatch(/pending.*retry/i);
  });

  it("exposes generateAvailable only when capabilities.cv_generate is true and no artifacts exist, and posts manual generation with reason", async () => {
    const outsideEligible = resolveJobCvCapabilities({
      run_job_id: "job-16",
      job_id: "job-16",
      job_url: "https://example.com/16",
      title: "Outside Cutoff ML Engineer",
      company: "Acme",
      current_stage_id: "ranking",
      status: "rejected",
      result_bucket: "rejected",
      ai_score: 0.72,
      score_status: "valid",
      final_rank: 16,
      final_top_n: 15,
      outside_final_top_n: true,
      current_cv_version_id: null,
      capabilities: { cv_generate: true, regenerate_cv: false },
    });
    expect(outsideEligible.generateAvailable).toBe(true);
    expect(outsideEligible.regenerateAvailable).toBe(false);

    const alreadyGenerated = resolveJobCvCapabilities({
      run_job_id: "job-16-done",
      job_id: "job-16-done",
      job_url: "https://example.com/16-done",
      title: "Outside Cutoff ML Engineer",
      company: "Acme",
      current_stage_id: "cv-generation",
      status: "generated",
      result_bucket: "passed",
      current_cv_version_id: "cv-manual-16",
      capabilities: { cv_generate: true, download_md: true, regenerate_cv: true },
    });
    expect(alreadyGenerated.generateAvailable).toBe(false);
    expect(alreadyGenerated.regenerateAvailable).toBe(true);

    const postSpy = vi.spyOn(apiClient, "post").mockResolvedValue({
      data: {
        data: {
          run_id: "run-1",
          run_job_id: "job-16",
          cv_version_id: "cv-manual-16",
          action_id: "act-manual-16",
          status: "queued",
          manual_selection: {
            selected: true,
            trigger: "manual_outside_top_n",
            reason: "Strategic hiring manager outreach",
            final_rank: 16,
            baseline_rank: 16,
            ai_score: 0.72,
          },
        },
      },
      status: 202,
    });

    await expect(generateManualCvVersion("run-1", "job-16", "   ")).rejects.toThrow(/reason/i);

    const result = await generateManualCvVersion(
      "run-1",
      "job-16",
      "  Strategic hiring manager outreach  ",
      "idem-manual-1"
    );
    expect(postSpy).toHaveBeenCalledWith(
      "/runs/run-1/jobs/job-16/cvs/actions/generate",
      { reason: "Strategic hiring manager outreach" },
      { idempotencyKey: "idem-manual-1" }
    );
    expect(result.status).toBe("queued");
    expect(result.manual_selection?.reason).toBe("Strategic hiring manager outreach");
  });
});
