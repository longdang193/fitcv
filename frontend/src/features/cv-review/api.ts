import { apiClient, getCsrfToken, ApiClientError } from "../../lib/api-client";
import { RunJobItem } from "../runs/types";
import { hasVerifiedNativePdfRender } from "./final-artifact-evidence";
import {
  CvVersionResource,
  CvPreviewResult,
  CvPdfRetryResponseData,
  CvRegenerateResponseData,
  CvReviewActionRequest,
  CvReviewResource,
  CvQualityWarningsEnvelope,
} from "./types";

function unwrapData<T>(payload: T | { data: T }): T {
  return payload && typeof payload === "object" && "data" in payload
    ? (payload as { data: T }).data
    : payload as T;
}

/**
 * Fetch ordered list of CV versions for a specific run job
 */
export async function fetchCvVersions(
  runId: string,
  runJobId: string
): Promise<CvVersionResource[]> {
  const res = await apiClient.get<{ data: CvVersionResource[] } | CvVersionResource[]>(
    `/runs/${encodeURIComponent(runId)}/jobs/${encodeURIComponent(runJobId)}/cvs`
  );
  const payload = unwrapData(res.data);
  return Array.isArray(payload) ? payload : [];
}

/**
 * Fetch raw preview bytes for an immutable CV version.
 * Returns text content, media type, and checksum validation headers.
 */
export async function fetchCvPreview(versionId: string): Promise<CvPreviewResult> {
  const csrf = getCsrfToken();
  const headers: Record<string, string> = {
    Accept: "text/markdown, text/plain, */*",
  };
  if (csrf) {
    headers["X-FitCV-CSRF"] = csrf;
  }

  const response = await fetch(`/cv-versions/${encodeURIComponent(versionId)}/preview`, {
    method: "GET",
    credentials: "same-origin",
    headers,
  });

  if (!response.ok) {
    let errorCode = `http_${response.status}`;
    let errorMessage = response.statusText || `Request failed with status ${response.status}`;
    let action: string | undefined;
    let retryable: boolean | undefined;

    try {
      const contentType = response.headers.get("content-type") || "";
      if (contentType.includes("application/json")) {
        const payload = await response.json();
        if (payload && payload.error) {
          errorCode = payload.error.code || errorCode;
          errorMessage = payload.error.message || errorMessage;
          action = payload.error.action;
          retryable = payload.error.retryable;
        }
      } else {
        const text = await response.text();
        if (text) {
          errorMessage = text;
        }
      }
    } catch {
      // body parse fail
    }

    const error = new ApiClientError(
      response.status,
      errorCode,
      errorMessage,
      action,
      undefined,
      { retryable }
    );
    (error as any).retryable = retryable;
    throw error;
  }

  const content = await response.text();
  const mediaType = response.headers.get("content-type") || "text/markdown; charset=utf-8";
  const checksumHeader = response.headers.get("etag") || "";
  const checksum = checksumHeader.replace(/^"|"$/g, "");
  const contentLength = Number(response.headers.get("content-length")) || content.length;
  const returnedVersionId = response.headers.get("x-cv-version-id") || versionId;

  return {
    version_id: returnedVersionId,
    content,
    media_type: mediaType,
    checksum,
    content_length: contentLength,
  };
}

export function resolveQualityDownloadTag(
  qualityStatus?: string | null
): "review-required" | "not-validated" | null {
  const normalized = String(qualityStatus || "")
    .trim()
    .toLowerCase()
    .replace(/[\s_]+/g, "-");
  if (normalized === "review-required") return "review-required";
  if (normalized === "not-validated" || normalized === "unvalidated") return "not-validated";
  return null;
}

export function formatQualityLabeledFilename(
  filename: string,
  qualityStatus?: string | null
): string {
  const tag = resolveQualityDownloadTag(qualityStatus);
  if (!tag) return filename;
  const normalizedName = filename.toLowerCase();
  if (normalizedName.includes(tag) || normalizedName.includes(tag.replace("-", "_"))) {
    return filename;
  }
  if (normalizedName.endsWith("-cvs.zip")) {
    return `${filename.slice(0, -"-cvs.zip".length)}-${tag}-cvs.zip`;
  }
  const dotIdx = filename.lastIndexOf(".");
  if (dotIdx > 0) {
    return `${filename.slice(0, dotIdx)}-${tag}${filename.slice(dotIdx)}`;
  }
  return `${filename}-${tag}`;
}

export interface CvDownloadOptions {
  qualityStatus?: string | null;
}

/**
 * Trigger attachment download of CV version (Markdown)
 */
export async function downloadCvVersion(
  versionId: string,
  fallbackFilename?: string,
  options?: CvDownloadOptions
): Promise<void> {
  if (!versionId.trim()) {
    throw new Error("CV version ID is required for Markdown download.");
  }
  const baseFilename = fallbackFilename || `${versionId}.md`;
  const tag = resolveQualityDownloadTag(options?.qualityStatus);
  const path = `/cv-versions/${encodeURIComponent(versionId)}/download`;
  if (!tag) {
    await apiClient.download(path, baseFilename);
    return;
  }
  await apiClient.download(path, formatQualityLabeledFilename(baseFilename, tag), {
    filenameTransform: (resolved) => formatQualityLabeledFilename(resolved, tag),
  });
}

/**
 * Trigger attachment download of verified CV version PDF
 */
export async function downloadCvPdf(
  versionId: string,
  fallbackFilename?: string,
  options?: CvDownloadOptions
): Promise<void> {
  if (!versionId.trim()) {
    throw new Error("CV version ID is required for PDF download.");
  }
  const baseFilename = fallbackFilename || `${versionId}.pdf`;
  const tag = resolveQualityDownloadTag(options?.qualityStatus);
  const path = `/cv-versions/${encodeURIComponent(versionId)}/pdf`;
  if (!tag) {
    return apiClient.download(path, baseFilename);
  }
  return apiClient.download(path, formatQualityLabeledFilename(baseFilename, tag), {
    filenameTransform: (resolved) => formatQualityLabeledFilename(resolved, tag),
  });
}

/**
 * Trigger attachment download of run-job scoped CV ZIP archive
 */
export async function downloadJobCvArchive(
  runId: string,
  runJobId: string,
  options?: CvDownloadOptions
): Promise<void> {
  if (!runId.trim() || !runJobId.trim()) {
    throw new Error("Run ID and Run Job ID are required for ZIP archive download.");
  }
  const baseFilename = `fitcv-job-${runJobId}-cvs.zip`;
  const tag = resolveQualityDownloadTag(options?.qualityStatus);
  const path = `/runs/${encodeURIComponent(runId)}/jobs/${encodeURIComponent(runJobId)}/cvs.zip`;
  if (!tag) {
    return apiClient.download(path, baseFilename);
  }
  return apiClient.download(path, formatQualityLabeledFilename(baseFilename, tag), {
    filenameTransform: (resolved) => formatQualityLabeledFilename(resolved, tag),
  });
}

export interface ResolvedJobCvCapabilities {
  hasVersion: boolean;
  hasAnyArtifacts: boolean;
  mdAvailable: boolean;
  pdfAvailable: boolean;
  zipAvailable: boolean;
  retryPdfAvailable: boolean;
  regenerateAvailable: boolean;
  generateAvailable: boolean;
  mdUnavailableReason?: string;
  pdfUnavailableReason?: string;
  zipUnavailableReason?: string;
}

const NON_DOWNLOADABLE_MD_STATUSES = new Set([
  "pending",
  "running",
  "generation_failed",
  "validation_failed",
  "persistence_failed",
]);

const USABLE_CONTENT_QUALITIES = new Set([
  "validated",
  "accepted",
  "generated",
  "review_required",
  "not_validated",
]);

/**
 * Resolve per-format CV download, PDF-only retry, and regeneration availability independently from backend capabilities.
 * Never infers verified PDF availability on historical or unverified records.
 */
export function resolveJobCvCapabilities(job: RunJobItem): ResolvedJobCvCapabilities {
  const versionId = typeof job.current_cv_version_id === "string" ? job.current_cv_version_id.trim() : "";
  const hasVersion = Boolean(versionId);
  const versionsCount = typeof job.cv_versions_count === "number" ? job.cv_versions_count : 0;
  const hasAnyArtifacts = hasVersion || versionsCount > 0;
  const caps = job.capabilities || {};
  const jobStatus = String(job.status || "").trim().toLowerCase();
  const genStatus = String(job.latest_cv_generation_status || "").trim().toLowerCase();
  const pdfStatus = String(job.pdf_status || "").trim().toLowerCase();
  const reviewState = String(job.latest_cv_review_state || "").trim().toLowerCase();
  const explicitQuality = String(
    job.content_quality ??
      job.quality_status ??
      job.current_cv_generation_status ??
      job.preserved_cv_generation_status ??
      ""
  )
    .trim()
    .toLowerCase();
  const isReviewRequired =
    genStatus === "review_required" ||
    jobStatus === "review_required" ||
    reviewState === "review_required" ||
    explicitQuality === "review_required";
  const isNotValidated =
    genStatus === "not_validated" ||
    jobStatus === "not_validated" ||
    explicitQuality === "not_validated";

  const mdCapability =
    typeof caps.download_md === "boolean"
      ? caps.download_md
      : typeof caps.download_cv === "boolean"
      ? caps.download_cv
      : hasVersion && (USABLE_CONTENT_QUALITIES.has(explicitQuality) || !NON_DOWNLOADABLE_MD_STATUSES.has(genStatus));
  const mdAvailable = hasVersion && Boolean(mdCapability);

  let pdfAvailable = false;
  if (hasVersion) {
    if (caps.download_pdf === true) {
      pdfAvailable = true;
    } else if (caps.download_pdf === false) {
      pdfAvailable = false;
    } else if (job.final_artifact_evidence && typeof job.final_artifact_evidence === "object") {
      pdfAvailable = hasVerifiedNativePdfRender(
        job.final_artifact_evidence as CvQualityWarningsEnvelope,
        { artifactVersionId: versionId }
      );
    }
  }

  const zipAvailable =
    typeof caps.download_zip === "boolean"
      ? caps.download_zip
      : hasAnyArtifacts;

  const isActivelyGenerating =
    ["running", "queued", "cancelling"].includes(jobStatus) ||
    ["running", "queued", "cancelling"].includes(genStatus);
  const pdfFailedSignal =
    pdfStatus === "failed" ||
    genStatus === "pdf_failed" ||
    jobStatus === "pdf_failed" ||
    Boolean(job.pdf_error_code) ||
    Boolean(job.pdf_error_message);
  const pdfPendingRetryable = pdfStatus === "pending" && !isActivelyGenerating;
  const retryPdfAvailable =
    hasVersion &&
    mdAvailable &&
    !pdfAvailable &&
    (typeof caps.retry_pdf === "boolean"
      ? caps.retry_pdf
      : pdfFailedSignal || pdfPendingRetryable);

  const regenerateAvailable =
    typeof caps.regenerate_cv === "boolean"
      ? caps.regenerate_cv
      : typeof caps.regenerate === "boolean"
      ? caps.regenerate
      : hasAnyArtifacts;

  const generateAvailable =
    typeof caps.cv_generate === "boolean"
      ? caps.cv_generate && !hasAnyArtifacts && !hasVersion && !isActivelyGenerating
      : false;

  return {
    hasVersion,
    hasAnyArtifacts,
    mdAvailable,
    pdfAvailable,
    zipAvailable,
    retryPdfAvailable,
    regenerateAvailable,
    generateAvailable,
    mdUnavailableReason: mdAvailable
      ? undefined
      : !hasVersion && isReviewRequired
      ? "Markdown is unavailable because this draft requires review and no accepted version is published."
      : !hasVersion && isNotValidated
      ? "Markdown is unavailable because validation did not complete and no usable version was persisted."
      : "Markdown CV is not available for this job.",
    pdfUnavailableReason: pdfAvailable
      ? undefined
      : !hasVersion
      ? isReviewRequired
        ? "PDF is unavailable because this draft requires review and no accepted version is published."
        : isNotValidated
        ? "PDF is unavailable because no usable CV version was persisted."
        : "PDF is unavailable because no CV version is published."
      : pdfStatus === "pending"
      ? isActivelyGenerating
        ? "PDF conversion is pending for the latest CV version."
        : "PDF conversion is pending; retry PDF rendering without regenerating Markdown."
      : pdfFailedSignal
      ? "PDF conversion failed for the latest CV version."
      : "PDF is unavailable or failed conversion for the latest CV version.",
    zipUnavailableReason: zipAvailable
      ? undefined
      : "No retained CV artifacts are available for archive download.",
  };
}

/**
 * Retry rendering PDF from persisted canonical Markdown for an existing CV version
 * without triggering upstream generation or LLM stages.
 */
export async function retryCvPdf(versionId: string): Promise<CvPdfRetryResponseData> {
  if (!versionId.trim()) {
    throw new Error("CV version ID is required for PDF retry.");
  }
  const res = await apiClient.post<{ data: CvPdfRetryResponseData } | CvPdfRetryResponseData>(
    `/cv-versions/${encodeURIComponent(versionId)}/actions/retry-pdf`
  );
  return unwrapData(res.data);
}

/**
 * Request regeneration of CV for a run job with idempotent key
 */
export async function regenerateCvVersion(
  runId: string,
  runJobId: string,
  parentCvVersionId?: string | null,
  idempotencyKey?: string
): Promise<CvRegenerateResponseData> {
  const key = idempotencyKey || crypto.randomUUID();
  const res = await apiClient.post<{ data: CvRegenerateResponseData } | CvRegenerateResponseData>(
    `/runs/${encodeURIComponent(runId)}/jobs/${encodeURIComponent(runJobId)}/cvs/actions/regenerate`,
    { parent_cv_version_id: parentCvVersionId || null },
    { idempotencyKey: key }
  );
  return unwrapData(res.data);
}

export interface ManualCvGenerateResponseData extends CvRegenerateResponseData {
  manual_selection?: Record<string, unknown>;
}

/**
 * Trigger direct Stage 7 CV generation for a ranked job outside final_top_n
 * without altering ranking order or AI score.
 */
export async function generateManualCvVersion(
  runId: string,
  runJobId: string,
  reason: string,
  idempotencyKey?: string
): Promise<ManualCvGenerateResponseData> {
  const trimmedReason = String(reason || "").trim();
  if (!trimmedReason) {
    throw new Error("A non-empty reason is required to manually generate a CV.");
  }
  const key = idempotencyKey || crypto.randomUUID();
  const res = await apiClient.post<
    { data: ManualCvGenerateResponseData } | ManualCvGenerateResponseData
  >(
    `/runs/${encodeURIComponent(runId)}/jobs/${encodeURIComponent(runJobId)}/cvs/actions/generate`,
    { reason: trimmedReason },
    { idempotencyKey: key }
  );
  return unwrapData(res.data);
}

/**
 * Submit review decision and notes for a CV version with CAS ETag support.
 * Preserves and returns updated ETag for optimistic concurrency.
 */
export async function fetchCvReviewResource(
  runId: string,
  runJobId: string
): Promise<CvReviewResource> {
  const res = await apiClient.get<{ data: CvReviewResource } | CvReviewResource>(
    `/runs/${encodeURIComponent(runId)}/jobs/${encodeURIComponent(runJobId)}/cv-review`
  );
  return unwrapData(res.data);
}

export async function applyCvReviewAction(
  runId: string,
  runJobId: string,
  action: CvReviewActionRequest,
  idempotencyKey?: string
): Promise<CvReviewResource & { action_id?: string; regeneration_job_id?: string | null }> {
  const res = await apiClient.post<
    { data: CvReviewResource & { action_id?: string; regeneration_job_id?: string | null } }
    | (CvReviewResource & { action_id?: string; regeneration_job_id?: string | null })
  >(
    `/runs/${encodeURIComponent(runId)}/jobs/${encodeURIComponent(runJobId)}/cv-review/actions`,
    action,
    { idempotencyKey: idempotencyKey || crypto.randomUUID() }
  );
  return unwrapData(res.data);
}
