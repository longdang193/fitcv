import React from "react";
import { StatusBadge, StatusVariant } from "../../../components/status";
import { formatOutcomeCode, formatOutcomeReason } from "../../../lib/format";
import { resolveJobCvOutcome } from "../../run-detail/cv-stage-projection";
import type { RunJobItem } from "../../runs/types";

export interface PipelineOutcomeProps {
  item: {
    result_bucket?: string | null;
    status?: string | null;
    outcome_code?: string | null;
    reason_code?: string | null;
    stage_outcome_reason?: string | null;
    evidence?: any;
    outcome?: any;
    fit_classification?: string | null;
    ranking_fit_label?: string | null;
    experience_evidence_summary?: any;
    latest_cv_review_state?: string | null;
    cv_review_state?: string | null;
    [key: string]: unknown;
  };
  showReviewTag?: boolean;
  mode?: "default" | "cv-generation";
}

export const PipelineOutcome: React.FC<PipelineOutcomeProps> = ({
  item,
  showReviewTag = false,
  mode = "default",
}) => {
  const normalizedOutcomeCode = String(item.outcome_code ?? "").trim().toLowerCase();
  const normalizedReasonCode = String(item.reason_code ?? "").trim().toLowerCase();
  const normalizedScoreStatus = String((item as any).score_status ?? "").trim().toLowerCase();
  const normalizedAttemptStatus = String((item as any).latest_cv_attempt_status ?? "").trim().toLowerCase();
  const nonPassedRankingCodes = new Set([
    "ranking_unavailable",
    "shortlisted_not_scored",
    "scored_not_ranked",
    "scoring_failed",
    "ranking_failed",
    "unscored",
    "invalid",
  ]);
  const isUnresolvedLifecycle =
    normalizedOutcomeCode === "manual_cv_enqueue_uncertain" ||
    normalizedOutcomeCode === "enqueue_uncertain" ||
    normalizedOutcomeCode === "lifecycle_unresolved" ||
    normalizedOutcomeCode === "lifecycle_persistence_failed" ||
    normalizedAttemptStatus === "enqueue_uncertain" ||
    normalizedAttemptStatus === "lifecycle_unresolved" ||
    Boolean((item as any).lifecycle_unresolved);
  const isNonPassedScoreState =
    nonPassedRankingCodes.has(normalizedOutcomeCode) ||
    nonPassedRankingCodes.has(normalizedReasonCode) ||
    normalizedScoreStatus === "unscored" ||
    normalizedScoreStatus === "invalid";

  const isPassed =
    !isNonPassedScoreState &&
    !isUnresolvedLifecycle &&
    (item.result_bucket === "passed" || item.status === "passed");
  const isRejected =
    isNonPassedScoreState ||
    item.result_bucket === "rejected" ||
    item.status === "rejected" ||
    item.status === "failed" ||
    item.status === "generation_failed" ||
    item.status === "persistence_failed";
  const isSkipped = !isRejected && !isUnresolvedLifecycle && (item.result_bucket === "skipped" || item.status === "skipped");

  const badgeStatus: StatusVariant = isUnresolvedLifecycle
    ? "warn"
    : isPassed
    ? "success"
    : isRejected
    ? "danger"
    : isSkipped
    ? "neutral"
    : item.status === "running"
    ? "info"
    : "neutral";

  const label =
    formatOutcomeCode(item.outcome_code) ||
    (isUnresolvedLifecycle
      ? formatOutcomeCode(normalizedAttemptStatus || "lifecycle_unresolved")
      : isNonPassedScoreState
      ? formatOutcomeCode(normalizedReasonCode || normalizedScoreStatus || "ranking_unavailable")
      : isPassed
      ? "Passed"
      : isRejected
      ? "Rejected"
      : isSkipped
      ? "Skipped"
      : item.status
      ? item.status.charAt(0).toUpperCase() + item.status.slice(1)
      : "Pending");

  const reason = formatOutcomeReason(item);
  const evidence = item.evidence && typeof item.evidence === "object" ? item.evidence : {};
  const recommendation =
    item.fit_classification ||
    evidence.recommendation ||
    evidence.fit_classification ||
    item.outcome?.fit_classification;
  const evidenceSummary =
    item.experience_evidence_summary || evidence.experience_evidence_summary;
  const evidenceGaps = Array.isArray(evidenceSummary?.gaps) ? evidenceSummary.gaps : [];
  const evidenceVerdict = evidenceGaps.length
    ? `${evidenceGaps.length} experience evidence gap${evidenceGaps.length === 1 ? "" : "s"}`
    : evidenceSummary?.professional_experience?.verified_requirement_ids?.length
    ? "Professional experience verified"
    : null;
  const isStretch = Boolean(
    showReviewTag &&
      (item.latest_cv_review_state === "stretch" || (item as any).cv_review_state === "stretch")
  );

  const manualSelection =
    item && typeof (item as any).manual_cv_selection === "object"
      ? ((item as any).manual_cv_selection as Record<string, unknown>)
      : null;
  const isManuallySelected = Boolean(manualSelection && manualSelection.selected === true);
  const manualReason = isManuallySelected && typeof manualSelection?.reason === "string"
    ? manualSelection.reason.trim()
    : "";
  const rankNumber =
    typeof (item as any).final_rank === "number"
      ? ((item as any).final_rank as number)
      : typeof (item as any).baseline_rank === "number"
      ? ((item as any).baseline_rank as number)
      : null;
  const finalTopN = typeof (item as any).final_top_n === "number" ? ((item as any).final_top_n as number) : null;
  const rankingLabel = item.ranking_fit_label || evidence.ranking_fit_label;
  const adjustedScore = typeof item.ranking_score === "number" && Number.isFinite(item.ranking_score) ? item.ranking_score : null;
  const rawScore = typeof item.ai_score === "number" && Number.isFinite(item.ai_score) ? item.ai_score : null;
  const languagePenalty = typeof item.language_penalty === "number" && item.language_penalty > 0 ? item.language_penalty : null;
  const risks = Array.isArray(item.ranking_key_risks) ? item.ranking_key_risks.filter((risk): risk is string => typeof risk === "string" && Boolean(risk.trim())) : [];
  const outsideTopN = Boolean((item as any).outside_final_top_n);
  const rankAndManualMeta = (
    <>
      {rankNumber !== null && (
        <span className="rank-context">
          Rank #{rankNumber}
          {outsideTopN && finalTopN ? ` (outside Top ${finalTopN})` : ""}
        </span>
      )}
      {rankingLabel && <span className="rank-context">Ranking fit: {rankingLabel}</span>}
      {adjustedScore !== null && (
        <span className="rank-context" title={typeof item.ranking_score_reasoning === "string" ? item.ranking_score_reasoning : undefined}>
          Ranking score: {adjustedScore.toFixed(2)}
          {rawScore !== null && rawScore !== adjustedScore ? ` (AI: ${rawScore.toFixed(2)})` : ""}
          {languagePenalty !== null ? ` · language −${languagePenalty.toFixed(2)}` : ""}
        </span>
      )}
      {risks.length > 0 && <span className="outcome-reason" title={risks.join("\n")}>Risk: {risks[0]}{risks.length > 1 ? ` (+${risks.length - 1} more)` : ""}</span>}
      {isManuallySelected && (
        <div className="manual-cv-audit" data-manual-selection="true">
          <StatusBadge status="info" label="Manually selected" />
          {manualReason && <span className="manual-selection-reason">{manualReason}</span>}
        </div>
      )}
    </>
  );

  if (mode === "cv-generation") {
    const cvOutcome = resolveJobCvOutcome(item as RunJobItem);
    if (cvOutcome.contentQuality !== "analysis_only") {
      return (
        <div className="pipeline-outcome cv-generation-outcome">
          <div className="cv-outcome-axis" data-cv-quality={cvOutcome.contentQuality}>
            <StatusBadge status={cvOutcome.qualityVariant} label={cvOutcome.qualityLabel} />
            {cvOutcome.terminationContext && (
              <span className="cv-termination-context">{cvOutcome.terminationContext}</span>
            )}
          </div>
          {cvOutcome.pdfLabel && (
            <div className="cv-outcome-axis" data-cv-pdf={cvOutcome.pdfOutcome}>
              <StatusBadge status={cvOutcome.pdfVariant} label={cvOutcome.pdfLabel} />
              {cvOutcome.pdfDetail && (
                <span className="cv-pdf-detail">{cvOutcome.pdfDetail}</span>
              )}
            </div>
          )}
          {cvOutcome.lifecycleLabel && (
            <div className="cv-outcome-axis" data-cv-lifecycle={cvOutcome.lifecycleOutcome ?? undefined}>
              <StatusBadge status={cvOutcome.lifecycleVariant} label={cvOutcome.lifecycleLabel} />
              {cvOutcome.lifecycleContext && (
                <span className="cv-lifecycle-context">{cvOutcome.lifecycleContext}</span>
              )}
            </div>
          )}
          {rankAndManualMeta}
          {recommendation && <span className="recommendation-label">Recommendation: {recommendation}</span>}
          {evidenceVerdict && <span className="evidence-verdict">Evidence: {evidenceVerdict}</span>}
          {isStretch && <span className="cv-review-tag">Stretch review</span>}
        </div>
      );
    }
  }

  return (
    <div className="pipeline-outcome">
      <StatusBadge status={badgeStatus} label={label} />
      {rankAndManualMeta}
      {recommendation && <span className="recommendation-label">Recommendation: {recommendation}</span>}
      {evidenceVerdict && <span className="evidence-verdict">Evidence: {evidenceVerdict}</span>}
      {reason && <span className="outcome-reason">{reason}</span>}
      {isStretch && <span className="cv-review-tag">Stretch review</span>}
    </div>
  );
};
