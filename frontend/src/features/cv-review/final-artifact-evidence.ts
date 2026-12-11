import { CvQualityWarningsEnvelope } from "./types";

/**
 * Verify that native PDF render proof metadata matches the canonical Markdown version
 * and carries valid cryptographic checksums and renderer identity (one or more pages).
 */
export function hasVerifiedNativePdfRender(
  evidence: CvQualityWarningsEnvelope | null | undefined,
  identity?: { artifactVersionId?: string | null; contentChecksum?: string | null }
): boolean {
  if (!evidence || evidence.evidence_state !== "passed") return false;
  if (!evidence.artifact_version_id || !/^[0-9a-f]{64}$/i.test(String(evidence.content_checksum || ""))) return false;
  if (identity?.artifactVersionId && evidence.artifact_version_id !== identity.artifactVersionId) return false;
  if (identity?.contentChecksum && evidence.content_checksum !== identity.contentChecksum) return false;
  const proof = evidence.render_proof;
  const pageCount = evidence.page_count ?? proof?.page_count;
  const artifactChecksum = evidence.artifact_checksum ?? proof?.artifact_checksum;
  const proofContentChecksum = String(proof?.content_sha256 || "").toLowerCase();
  return typeof pageCount === "number"
    && Number.isInteger(pageCount)
    && pageCount >= 1
    && String(proof?.render_status || "").toLowerCase() === "pass"
    && proofContentChecksum === String(evidence.content_checksum).toLowerCase()
    && /^[0-9a-f]{64}$/i.test(String(artifactChecksum || ""))
    && /^[0-9a-f]{64}$/i.test(String(proof?.template_sha256 || ""))
    && /^[0-9a-f]{64}$/i.test(String(proof?.render_config_fingerprint || ""))
    && Boolean(proof?.renderer_contract_version);
}

/**
 * Verify native render proof with the stricter one-page A4 target check.
 */
export function hasVerifiedNativeOnePageRender(
  evidence: CvQualityWarningsEnvelope | null | undefined,
  identity?: { artifactVersionId?: string | null; contentChecksum?: string | null }
): boolean {
  if (!hasVerifiedNativePdfRender(evidence, identity)) return false;
  const proof = evidence?.render_proof;
  const pageCount = evidence?.page_count ?? proof?.page_count;
  const pageFitStatus = evidence?.page_fit_status ?? proof?.page_fit_status;
  return pageCount === 1
    && ["pass", "passed"].includes(String(pageFitStatus || "").toLowerCase());
}
