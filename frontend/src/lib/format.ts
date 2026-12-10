const dateTimeFormatter = new Intl.DateTimeFormat(undefined, {
  year: "numeric",
  month: "short",
  day: "numeric",
  hour: "numeric",
  minute: "2-digit",
});

export function formatTimestamp(value: string | number | Date | null | undefined, fallback = "—"): string {
  if (value === null || value === undefined || value === "") return fallback;
  const date = value instanceof Date ? value : new Date(value);
  return Number.isNaN(date.getTime()) ? fallback : dateTimeFormatter.format(date);
}

export function formatIdentifier(value: string | null | undefined, hashLength = 8): string {
  if (!value || value.length <= hashLength) return value || "—";
  const separator = value.lastIndexOf("_");
  if (separator > 0 && separator < value.length - 1) {
    return `${value.slice(0, separator + 1)}${value.slice(separator + 1, separator + 1 + hashLength)}…`;
  }
  return `${value.slice(0, hashLength)}…`;
}

export function formatDisplayValue(value: unknown, fallback = "—"): string {
  if (value === null || value === undefined) return fallback;
  const text = String(value).trim();
  if (!text) return fallback;
  const readable = text.replace(/[_-]+/g, " ");
  if (text !== text.toUpperCase() || !/[A-Z]/.test(text)) return readable;
  const lowerCaseWords = new Set(["a", "an", "and", "for", "in", "of", "on", "or", "the", "to"]);
  let wordIndex = 0;
  return readable
    .toLowerCase()
    .split(/(\s+|[,/()&]+)/)
    .map((part) => {
      if (!/^[a-z]+$/.test(part)) return part;
      const isFirstWord = wordIndex++ === 0;
      if (!isFirstWord && lowerCaseWords.has(part)) return part;
      return part.length <= 3
        ? part.toUpperCase()
        : `${part[0].toUpperCase()}${part.slice(1)}`;
    })
    .join("");
}

export function formatSynonymIssueLocation(lines?: number[] | null): string {
  const validLines = Array.isArray(lines)
    ? lines.filter((line) => Number.isFinite(line) && line > 0)
    : [];
  if (validLines.length === 0) return "Policy-level";
  return `${validLines.length === 1 ? "Line" : "Lines"} ${validLines.join(", ")}`;
}

export function formatOutcomeCode(value: string | null | undefined): string {
  if (!value) return "";
  const trimmed = value.trim();
  if (!trimmed) return "";
  if (trimmed === "advanced") return "Advanced to next stage";
  return STATUS_VALUE_MAP[trimmed.toLowerCase()] || trimmed;
}

const STATUS_VALUE_MAP: Record<string, string> = {
  ranked_with_cv: "Ranked with CV",
  ranked_no_cv: "Ranked without CV",
  ranked_blocked_by_reranker_fit: "Blocked by reranker fit",
  blocked_by_reranker_fit: "Blocked by reranker fit",
  reranker_fit_below_threshold: "Reranker fit below threshold",
  scored_not_ranked: "Scored not ranked",
  shortlisted_not_scored: "Shortlisted not scored",
  ranked_skipped_fit_gate: "Skipped fit gate",
  valid: "Score valid",
  unscored: "Score unavailable",
  invalid: "Score invalid",
  ranking_unavailable: "Ranking unavailable",
  scoring_failed: "Scoring failed",
  ranking_failed: "Ranking failed",
  provider_failure: "Scoring provider failed",
  timeout: "Scoring timed out",
  validation_failure: "Scoring validation failed",
  enqueue_uncertain: "Enqueue uncertain",
  manual_cv_enqueue_uncertain: "Manual enqueue uncertain",
  lifecycle_unresolved: "Lifecycle persistence unresolved",
  lifecycle_persistence_failed: "Lifecycle persistence failed",
  artifact_persistence_failed: "Artifact persistence failed",
  insufficient_attributable_evidence: "Insufficient attributable evidence",
  manual_cv_rank_unavailable: "Final rank unavailable",
  manual_selection_rank_unavailable: "Final rank unavailable",
  manual_cv_persistence_failed: "Persistence failed",
};

const FACTOR_LABEL_MAP: Record<string, string> = {
  evidence_ref: "Evidence Reference",
  pipeline_status: "Pipeline Status",
  skip_is_terminal_rejection: "Skip Terminal Rejection",
  reranker_fit: "Reranker Fit",
};

export function formatFactorLabel(key: string | null | undefined): string {
  if (!key) return "";
  const trimmed = key.trim();
  const lower = trimmed.toLowerCase();
  if (FACTOR_LABEL_MAP[lower]) {
    return FACTOR_LABEL_MAP[lower];
  }
  if (/^[a-z0-9_-]+$/i.test(trimmed) && (trimmed.includes("_") || trimmed.includes("-"))) {
    const words = trimmed.split(/[_-]+/).filter(Boolean);
    return words.map((w) => w.charAt(0).toUpperCase() + w.slice(1).toLowerCase()).join(" ");
  }
  return trimmed;
}

export interface FormattedFactorValue {
  label: string;
  variant: "success" | "danger" | "neutral" | "info";
  reason?: string;
}

export function formatFactorValue(val: unknown): FormattedFactorValue {
  if (val === null || val === undefined) {
    return { label: "—", variant: "neutral" };
  }
  if (typeof val === "boolean") {
    return {
      label: val ? "Yes" : "No",
      variant: val ? "info" : "neutral",
    };
  }
  if (typeof val === "string") {
    const trimmed = val.trim();
    const formatted = STATUS_VALUE_MAP[trimmed.toLowerCase()] || formatOutcomeReason(trimmed) || trimmed;
    const lower = trimmed.toLowerCase();
    const isDanger =
      lower.includes("blocked") ||
      lower.includes("rejected") ||
      lower.includes("below") ||
      lower.includes("failed") ||
      lower.includes("invalid") ||
      lower.includes("unavailable") ||
      lower.includes("not_scored") ||
      lower.includes("unscored") ||
      lower.includes("unresolved");
    const isSuccess = lower.includes("passed") || lower.includes("with_cv") || lower === "ranked";
    return {
      label: formatted,
      variant: isDanger ? "danger" : isSuccess ? "success" : "neutral",
    };
  }
  if (typeof val === "number") {
    return { label: String(val), variant: "neutral" };
  }
  if (typeof val === "object") {
    const obj = val as Record<string, any>;
    if (typeof obj.passed === "boolean") {
      return {
        label: obj.passed ? "✓ Met" : "✕ Missing / Below threshold",
        variant: obj.passed ? "success" : "danger",
        reason: obj.reason ? formatOutcomeReason(obj.reason) : undefined,
      };
    }
    if (obj.artifact) {
      return {
        label: String(obj.artifact),
        variant: "neutral",
        reason: obj.reason ? formatOutcomeReason(obj.reason) : undefined,
      };
    }
    if (obj.status) {
      const statusStr = String(obj.status).trim();
      const formatted = STATUS_VALUE_MAP[statusStr.toLowerCase()] || formatOutcomeReason(statusStr) || statusStr;
      const lower = statusStr.toLowerCase();
      const isDanger =
      lower.includes("blocked") ||
      lower.includes("rejected") ||
      lower.includes("below") ||
      lower.includes("failed") ||
      lower.includes("invalid") ||
      lower.includes("unavailable") ||
      lower.includes("not_scored") ||
      lower.includes("unscored") ||
      lower.includes("unresolved");
      const isSuccess = lower.includes("passed") || lower.includes("with_cv") || lower === "ranked";
      return {
        label: formatted,
        variant: isDanger ? "danger" : isSuccess ? "success" : "neutral",
        reason: obj.reason ? formatOutcomeReason(obj.reason) : undefined,
      };
    }
    if (obj.text || obj.id) {
      return {
        label: String(obj.text || obj.id),
        variant: "neutral",
        reason: obj.reason ? formatOutcomeReason(obj.reason) : undefined,
      };
    }
    return {
      label: JSON.stringify(val),
      variant: "neutral",
    };
  }
  return { label: String(val), variant: "neutral" };
}

export function formatOutcomeReason(item: unknown): string {
  if (!item) return "";
  if (typeof item === "string") {
    const trimmed = item.trim();
    if (!trimmed) return "";
    const lower = trimmed.toLowerCase();
    if (STATUS_VALUE_MAP[lower]) return STATUS_VALUE_MAP[lower];
    if (/^[a-z0-9_-]+$/i.test(trimmed) && (trimmed.includes("_") || trimmed.includes("-"))) {
      const words = trimmed.split(/[_-]+/).filter(Boolean);
      return words.map((w, i) => i === 0 ? w.charAt(0).toUpperCase() + w.slice(1).toLowerCase() : w.toLowerCase()).join(" ");
    }
    return trimmed;
  }
  if (typeof item !== "object") return "";
  const obj = item as Record<string, any>;
  const evidence = (obj.evidence && typeof obj.evidence === "object") ? obj.evidence : {};
  const outcome = (obj.outcome && typeof obj.outcome === "object") ? obj.outcome : {};

  const candidate =
    outcome.detail ||
    obj.stage_outcome_reason ||
    evidence.stage_outcome_reason ||
    evidence.detail ||
    evidence.outcome?.detail ||
    obj.reason_detail ||
    obj.reject_reason ||
    obj.reason ||
    obj.reason_code ||
    evidence.reason_code ||
    "";

  if (typeof candidate !== "string") return "";
  const trimmed = candidate.trim();
  if (!trimmed) return "";
  const lower = trimmed.toLowerCase();
  if (STATUS_VALUE_MAP[lower]) return STATUS_VALUE_MAP[lower];

  if (/^[a-z0-9_-]+$/i.test(trimmed) && (trimmed.includes("_") || trimmed.includes("-"))) {
    const words = trimmed.split(/[_-]+/).filter(Boolean);
    return words.map((w, i) => i === 0 ? w.charAt(0).toUpperCase() + w.slice(1).toLowerCase() : w.toLowerCase()).join(" ");
  }
  return trimmed;
}
