import { StatusVariant } from "../../components";

export type EmbeddingMode = "online" | "offline";

export const SEMANTIC_ALIGNMENT_ENABLED_KEY = "evidence_retrieval.semantic_alignment.enabled";
export const SEMANTIC_ALIGNMENT_BACKEND_KEY = "evidence_retrieval.semantic_alignment.embedding_backend";
export const SEMANTIC_ALIGNMENT_MODEL_KEY = "evidence_retrieval.semantic_alignment.model";
export const SEMANTIC_ALIGNMENT_DIMENSION_KEY = "evidence_retrieval.semantic_alignment.embedding_dimension";

export const ONLINE_EMBEDDING_BACKEND = "google_gemini";
export const OFFLINE_EMBEDDING_BACKEND = "sentence_transformers";
export const DETERMINISTIC_TEST_BACKEND = "sqlite_deterministic_local";
export const DETERMINISTIC_TEST_MODEL = "hash-v1";

export interface EmbeddingModelCatalogEntry {
  model: string;
  label: string;
  mode: EmbeddingMode;
  backend: string;
  dimensions: readonly number[];
  defaultDimension: number;
}

export const EMBEDDING_MODEL_CATALOG: readonly EmbeddingModelCatalogEntry[] = [
  {
    model: "gemini-embedding-001",
    label: "gemini-embedding-001",
    mode: "online",
    backend: ONLINE_EMBEDDING_BACKEND,
    dimensions: [768],
    defaultDimension: 768,
  },
  {
    model: "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
    label: "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
    mode: "offline",
    backend: OFFLINE_EMBEDDING_BACKEND,
    dimensions: [384],
    defaultDimension: 384,
  },
];

export interface SemanticSchemaCapabilities {
  modeEditable: boolean;
  modelEditable: boolean;
  dimensionEditable: boolean;
  backendOptions?: string[];
  modelOptions?: string[];
  dimensionOptions?: number[];
  editableKeys: string[];
}

export interface SemanticReadinessPayload {
  mode?: string | null;
  backend?: string | null;
  model?: string | null;
  dimension?: number | null;
  credential_configured?: boolean | null;
  credential_verified?: boolean | null;
  last_test_status?: "passed" | "failed" | null;
  last_test_at?: string | null;
  local_files_available?: boolean | null;
  model_loading_verified?: boolean | null;
  ready?: boolean | null;
  status_label?: string | null;
  detail?: string | null;
  degradation_reason?: string | null;
  offline_scope_notice?: string | null;
}

export interface SemanticReadinessView {
  enabled: boolean;
  mode: EmbeddingMode | "test_only" | "unknown";
  modeLabel: string;
  backend: string;
  model: string;
  dimension: number | null;
  badgeStatus: StatusVariant;
  badgeLabel: string;
  readinessSummary: string;
  credentialSummary: string;
  offlineScopeNotice: string | null;
  degradationNotice: string;
  schemaLockNotice: string | null;
  inheritedValidationErrors: string[];
}

function findSchemaRowsByKey(schema: unknown): Record<string, any> {
  const rowsByKey: Record<string, any> = {};
  const pages = (schema as any)?.pages;
  if (!Array.isArray(pages)) return rowsByKey;
  for (const page of pages) {
    const sections = page?.sections;
    if (!Array.isArray(sections)) continue;
    for (const section of sections) {
      const rows = section?.rows;
      if (!Array.isArray(rows)) continue;
      for (const row of rows) {
        if (row?.key) {
          rowsByKey[String(row.key)] = row;
        }
        if (Array.isArray(row?.fields)) {
          for (const field of row.fields) {
            if (field?.key) {
              rowsByKey[String(field.key)] = field;
            }
          }
        }
      }
    }
  }
  return rowsByKey;
}

function isRowEditable(row: any): boolean {
  if (!row || typeof row !== "object") return false;
  const kind = String(row.kind || "direct");
  return kind !== "readonly" && kind !== "mirror";
}

function parseNumberOptions(raw: unknown): number[] | undefined {
  if (!Array.isArray(raw)) return undefined;
  const parsed = raw
    .map((item) => Number(item))
    .filter((num) => Number.isInteger(num) && num > 0);
  return parsed.length > 0 ? parsed : undefined;
}

function parseStringOptions(raw: unknown): string[] | undefined {
  if (!Array.isArray(raw)) return undefined;
  const parsed = raw.map((item) => String(item).trim()).filter(Boolean);
  return parsed.length > 0 ? parsed : undefined;
}

/**
 * Inspects the `/settings/pipeline` schema projection to determine which
 * canonical embedding contract fields are writable on the current backend.
 */
export function extractSemanticSchemaCapabilities(schema: unknown): SemanticSchemaCapabilities {
  const rowsByKey = findSchemaRowsByKey(schema);
  const backendRow = rowsByKey[SEMANTIC_ALIGNMENT_BACKEND_KEY];
  const modelRow = rowsByKey[SEMANTIC_ALIGNMENT_MODEL_KEY];
  const dimensionRow = rowsByKey[SEMANTIC_ALIGNMENT_DIMENSION_KEY];

  const modeEditable = isRowEditable(backendRow);
  const modelEditable = isRowEditable(modelRow);
  const dimensionEditable = isRowEditable(dimensionRow);

  const editableKeys: string[] = [];
  if (modeEditable) editableKeys.push(SEMANTIC_ALIGNMENT_BACKEND_KEY);
  if (modelEditable) editableKeys.push(SEMANTIC_ALIGNMENT_MODEL_KEY);
  if (dimensionEditable) editableKeys.push(SEMANTIC_ALIGNMENT_DIMENSION_KEY);

  return {
    modeEditable,
    modelEditable,
    dimensionEditable,
    backendOptions: parseStringOptions(backendRow?.options),
    modelOptions: parseStringOptions(modelRow?.options),
    dimensionOptions: parseNumberOptions(dimensionRow?.options),
    editableKeys,
  };
}

export function findCatalogEntryByModel(model: unknown): EmbeddingModelCatalogEntry | undefined {
  const normalized = String(model || "").trim();
  return EMBEDDING_MODEL_CATALOG.find((entry) => entry.model === normalized);
}

export function getBackendForEmbeddingMode(mode: EmbeddingMode): string {
  return mode === "offline" ? OFFLINE_EMBEDDING_BACKEND : ONLINE_EMBEDDING_BACKEND;
}

export function inferEmbeddingMode(values: Record<string, any>): EmbeddingMode | "test_only" | "unknown" {
  const rawBackend = String(values[SEMANTIC_ALIGNMENT_BACKEND_KEY] || "").trim().toLowerCase();
  if (rawBackend === ONLINE_EMBEDDING_BACKEND) return "online";
  if (rawBackend === OFFLINE_EMBEDDING_BACKEND) return "offline";
  if (rawBackend === DETERMINISTIC_TEST_BACKEND) return "test_only";

  const rawModel = String(values[SEMANTIC_ALIGNMENT_MODEL_KEY] || "").trim();
  if (!rawModel) return "online";
  const catalogEntry = findCatalogEntryByModel(rawModel);
  if (catalogEntry) return catalogEntry.mode;
  if (rawModel === DETERMINISTIC_TEST_MODEL) return "test_only";
  if (rawModel.startsWith("sentence-transformers/")) return "offline";
  return rawBackend ? "unknown" : "online";
}

export function getCompatibleModelsForMode(
  mode: EmbeddingMode,
  schemaModelOptions?: readonly string[]
): EmbeddingModelCatalogEntry[] {
  const byMode = EMBEDDING_MODEL_CATALOG.filter((entry) => entry.mode === mode);
  if (!schemaModelOptions || schemaModelOptions.length === 0) {
    return byMode;
  }
  const allowed = new Set(schemaModelOptions);
  const filtered = byMode.filter((entry) => allowed.has(entry.model));
  return filtered.length > 0 ? filtered : byMode;
}

export function getCompatibleDimensionsForModel(
  model: string,
  schemaDimensionOptions?: readonly number[]
): number[] {
  const entry = findCatalogEntryByModel(model);
  if (!entry) {
    return schemaDimensionOptions ? [...schemaDimensionOptions] : [];
  }
  if (!schemaDimensionOptions || schemaDimensionOptions.length === 0) {
    return [...entry.dimensions];
  }
  const allowed = new Set(schemaDimensionOptions);
  const filtered = entry.dimensions.filter((dim) => allowed.has(dim));
  return filtered.length > 0 ? filtered : [...entry.dimensions];
}

export function resolveEffectiveEmbeddingBackend(values: Record<string, any>): string {
  const explicit = String(values[SEMANTIC_ALIGNMENT_BACKEND_KEY] || "").trim();
  if (explicit) return explicit;
  const mode = inferEmbeddingMode(values);
  if (mode === "offline") return OFFLINE_EMBEDDING_BACKEND;
  if (mode === "test_only") return DETERMINISTIC_TEST_BACKEND;
  return ONLINE_EMBEDDING_BACKEND;
}

export function resolveEffectiveEmbeddingDimension(values: Record<string, any>): number | null {
  const raw = values[SEMANTIC_ALIGNMENT_DIMENSION_KEY];
  if (raw !== undefined && raw !== null && raw !== "") {
    const parsed = Number(raw);
    if (Number.isInteger(parsed) && parsed > 0) return parsed;
  }
  const model = String(values[SEMANTIC_ALIGNMENT_MODEL_KEY] || "").trim() || "gemini-embedding-001";
  const entry = findCatalogEntryByModel(model);
  return entry ? entry.defaultDimension : null;
}

export function applyEmbeddingModeChange(
  draft: Record<string, any>,
  nextMode: EmbeddingMode,
  capabilities: SemanticSchemaCapabilities
): Record<string, any> {
  const next = { ...draft };
  if (capabilities.modeEditable) {
    next[SEMANTIC_ALIGNMENT_BACKEND_KEY] = getBackendForEmbeddingMode(nextMode);
  }
  const compatibleModels = getCompatibleModelsForMode(nextMode, capabilities.modelOptions);
  const currentModel = String(next[SEMANTIC_ALIGNMENT_MODEL_KEY] || "");
  const selectedEntry =
    compatibleModels.find((entry) => entry.model === currentModel) || compatibleModels[0];
  if (selectedEntry) {
    if (capabilities.modelEditable) {
      next[SEMANTIC_ALIGNMENT_MODEL_KEY] = selectedEntry.model;
    }
    if (capabilities.dimensionEditable) {
      const compatibleDims = getCompatibleDimensionsForModel(
        selectedEntry.model,
        capabilities.dimensionOptions
      );
      const currentDim = Number(next[SEMANTIC_ALIGNMENT_DIMENSION_KEY]);
      next[SEMANTIC_ALIGNMENT_DIMENSION_KEY] = compatibleDims.includes(currentDim)
        ? currentDim
        : compatibleDims[0] ?? selectedEntry.defaultDimension;
    }
  }
  return next;
}

export function applyEmbeddingModelChange(
  draft: Record<string, any>,
  nextModel: string,
  capabilities: SemanticSchemaCapabilities
): Record<string, any> {
  const next = { ...draft };
  if (capabilities.modelEditable) {
    next[SEMANTIC_ALIGNMENT_MODEL_KEY] = nextModel;
  }
  const entry = findCatalogEntryByModel(nextModel);
  if (entry && capabilities.modeEditable) {
    next[SEMANTIC_ALIGNMENT_BACKEND_KEY] = entry.backend;
  }
  if (capabilities.dimensionEditable) {
    const compatibleDims = getCompatibleDimensionsForModel(
      nextModel,
      capabilities.dimensionOptions
    );
    const currentDim = Number(next[SEMANTIC_ALIGNMENT_DIMENSION_KEY]);
    if (!compatibleDims.includes(currentDim) && compatibleDims.length > 0) {
      next[SEMANTIC_ALIGNMENT_DIMENSION_KEY] = compatibleDims[0];
    }
  }
  return next;
}

export function validateSemanticEmbeddingCombination(
  values: Record<string, any>,
  capabilities: SemanticSchemaCapabilities
): string | null {
  if (!capabilities.modeEditable && !capabilities.modelEditable && !capabilities.dimensionEditable) {
    return null;
  }
  const backend = resolveEffectiveEmbeddingBackend(values);
  const model = String(values[SEMANTIC_ALIGNMENT_MODEL_KEY] || "").trim();
  const entry = findCatalogEntryByModel(model);
  if (!entry) {
    return model
      ? `Embedding model '${model}' is not supported by the current configuration.`
      : "Select a supported embedding model.";
  }
  if (capabilities.modeEditable && backend !== entry.backend) {
    return `Embedding model '${model}' is incompatible with backend '${backend}'.`;
  }
  if (capabilities.dimensionEditable) {
    const dimension = Number(values[SEMANTIC_ALIGNMENT_DIMENSION_KEY]);
    if (!Number.isInteger(dimension) || !entry.dimensions.includes(dimension)) {
      return `Embedding dimension '${values[SEMANTIC_ALIGNMENT_DIMENSION_KEY] ?? ""}' is unsupported for '${model}'.`;
    }
  }
  return null;
}

function resolveModeLabel(mode: EmbeddingMode | "test_only" | "unknown"): string {
  if (mode === "online") return "Online (Google Gemini)";
  if (mode === "offline") return "Offline (Local-Only)";
  if (mode === "test_only") return "Test-Only Deterministic (Non-Semantic)";
  return "Custom / Unrecognized";
}

export function deriveSemanticReadinessView(params: {
  values: Record<string, any>;
  serverData?: Record<string, any> | null;
  capabilities: SemanticSchemaCapabilities;
}): SemanticReadinessView {
  const { values, serverData, capabilities } = params;
  const enabled = values[SEMANTIC_ALIGNMENT_ENABLED_KEY] !== false;
  const savedReadiness: SemanticReadinessPayload | null =
    (serverData?.embedding_readiness ||
      serverData?.readiness?.embeddings ||
      serverData?.readiness?.embedding ||
      null) as SemanticReadinessPayload | null;

  const inheritedValidationErrors = Array.isArray(serverData?.validation_errors)
    ? serverData!.validation_errors.map((item: unknown) => String(item)).filter(Boolean)
    : [];

  const mode = inferEmbeddingMode(values);
  const backend = resolveEffectiveEmbeddingBackend(values);
  const model = String(values[SEMANTIC_ALIGNMENT_MODEL_KEY] || "gemini-embedding-001");
  const dimension = resolveEffectiveEmbeddingDimension(values);
  const modeLabel = resolveModeLabel(mode);
  // The dialog may show a draft. Never apply a saved test to a different
  // backend/model/dimension; missing fields are accepted for older responses.
  const readiness = savedReadiness &&
    (savedReadiness.backend == null || savedReadiness.backend === backend) &&
    (savedReadiness.model == null || savedReadiness.model === model) &&
    (savedReadiness.dimension == null || savedReadiness.dimension === dimension)
    ? savedReadiness : null;
  const lastTestAt = readiness?.last_test_at ? new Date(readiness.last_test_at) : null;
  const lastTestTime = lastTestAt && !Number.isNaN(lastTestAt.getTime())
    ? ` Last tested: ${lastTestAt.toLocaleString()}.` : "";


  const schemaLocked =
    !capabilities.modeEditable && !capabilities.modelEditable && !capabilities.dimensionEditable;
  const schemaLockNotice = schemaLocked
    ? "Mode, model, and dimension selection are currently read-only in the pipeline settings API schema."
    : null;

  const offlineScopeNotice =
    mode === "offline"
      ? readiness?.offline_scope_notice ||
        "Offline scope: Applies to semantic embeddings only. Other pipeline stages (Enrichment, Ranking, CV Generation) may still use remote LLM providers configured in API Providers and LLM Configuration."
      : null;

  if (!enabled) {
    return {
      enabled: false,
      mode,
      modeLabel,
      backend,
      model,
      dimension,
      badgeStatus: "neutral",
      badgeLabel: "Disabled · Lexical Only",
      readinessSummary:
        "Semantic Alignment is disabled. Embedding provider readiness is not required to run pipeline stages.",
      credentialSummary:
        mode === "offline"
          ? "No API credential required for offline embeddings."
          : "Online embedding credentials are not used while Semantic Alignment is turned off.",
      offlineScopeNotice,
      degradationNotice:
        "Runtime behavior: Shortlisting and CV Generation evidence retrieval use lexical matching only.",
      schemaLockNotice,
      inheritedValidationErrors,
    };
  }

  if (mode === "test_only" || mode === "unknown" || inheritedValidationErrors.length > 0) {
    return {
      enabled: true,
      mode,
      modeLabel,
      backend,
      model,
      dimension,
      badgeStatus: "warn",
      badgeLabel: "Incompatible · Lexical Fallback",
      readinessSummary:
        readiness?.detail ||
        "Saved or inherited embedding configuration cannot execute semantically; affected comparisons fall back to lexical retrieval without blocking independent jobs.",
      credentialSummary:
        mode === "offline"
          ? "Offline local-only embedding does not require an API key."
          : "Secret values are never returned or rendered on this page.",
      offlineScopeNotice,
      degradationNotice:
        "Runtime degradation: Incompatible or unavailable embedding settings degrade affected selection scopes consistently to lexical scoring while preserving independent job processing.",
      schemaLockNotice,
      inheritedValidationErrors,
    };
  }

  if (mode === "offline") {
    const filesAvail = readiness?.local_files_available;
    const loadVerified = readiness?.model_loading_verified;
    let badgeStatus: StatusVariant = "info";
    let badgeLabel = "Offline · Local-Only (Unverified)";
    let readinessSummary =
      "Local model files are loaded explicitly without implicit downloads or online embedding fallback; loading readiness has not been verified from this page.";

    if (filesAvail === false) {
      badgeStatus = "warn";
      badgeLabel = "Offline · Local Files Missing";
      readinessSummary =
        readiness?.detail ||
        "Local model files are missing. Offline mode will not download models or contact an online embedding provider; affected comparisons degrade to lexical retrieval.";
    } else if (readiness?.last_test_status === "failed") {
      badgeStatus = "warn";
      badgeLabel = "Offline · Last Test Failed";
      readinessSummary = (readiness?.detail || "The last offline embedding test failed. Retry the saved configuration test.") + lastTestTime;
    } else if (loadVerified === true || readiness?.ready === true) {
      badgeStatus = "success";
      badgeLabel = "Offline · Last Test Passed";
      readinessSummary =
        (readiness?.detail || "The last explicit test passed for this offline configuration. Current availability is not checked automatically.") + lastTestTime;
    } else if (filesAvail === true) {
      badgeStatus = "info";
      badgeLabel = "Offline · Files Present (Loading Unverified)";
      readinessSummary =
        readiness?.detail ||
        "Local model files are available, but model loading readiness has not been verified yet.";
    }

    return {
      enabled: true,
      mode,
      modeLabel,
      backend,
      model,
      dimension,
      badgeStatus,
      badgeLabel,
      readinessSummary,
      credentialSummary: "No online API credential required for offline embeddings.",
      offlineScopeNotice,
      degradationNotice:
        "Runtime degradation: If local model files are unavailable, loading fails, or inputs exceed model token limits, affected selection scopes fall back consistently to lexical scoring without contacting online embedding providers.",
      schemaLockNotice,
      inheritedValidationErrors,
    };
  }

  // Online mode
  const credConfigured = readiness?.credential_configured;
  const credVerified = readiness?.credential_verified;
  let badgeStatus: StatusVariant = "info";
  let badgeLabel = "Online · Readiness Unverified";
  let readinessSummary =
    "Provider connectivity is not verified from Pipeline Settings. Missing credentials or provider errors degrade safely to lexical retrieval.";
  let credentialSummary =
    "Online credential status is not exposed by the pipeline settings API; secret API key values are never fetched or rendered here.";

  if (credConfigured === false) {
    badgeStatus = "warn";
    badgeLabel = "Online · Credential Not Configured";
    readinessSummary =
      readiness?.detail ||
      "Required online embedding credentials are not configured. Runs continue independent processing using lexical retrieval.";
    credentialSummary =
      "Online embedding credentials are not configured (secret values are never displayed).";
  } else if (credConfigured === true && readiness?.last_test_status === "failed") {
    badgeStatus = "warn";
    badgeLabel = "Online · Last Test Failed";
    readinessSummary = (readiness?.detail || "The last embedding test failed. Retry the saved configuration test.") + lastTestTime;
    credentialSummary = "Online embedding credentials are configured (secret values are never returned or rendered).";
  } else if (credConfigured === true && (credVerified === true || readiness?.ready === true)) {
    badgeStatus = "success";
    badgeLabel = "Online · Last Test Passed";
    readinessSummary =
      (readiness?.detail || "The last explicit test passed for this configuration. Current availability is not checked automatically.") + lastTestTime;
    credentialSummary =
      "Online embedding credentials are configured (secret values are never returned or rendered).";
  } else if (credConfigured === true) {
    badgeStatus = "info";
    badgeLabel = "Online · Configured (Unverified)";
    readinessSummary =
      readiness?.detail ||
      "Credentials are configured, but provider connectivity has not been verified yet.";
    credentialSummary =
      "Online embedding credentials are configured (secret values are never returned or rendered).";
  }

  return {
    enabled: true,
    mode,
    modeLabel,
    backend,
    model,
    dimension,
    badgeStatus,
    badgeLabel,
    readinessSummary,
    credentialSummary,
    offlineScopeNotice: null,
    degradationNotice:
      "Runtime degradation: If credentials, connectivity, or provider requests fail—or inputs exceed model token limits—affected selection scopes fall back consistently to lexical retrieval without blocking independent jobs.",
    schemaLockNotice,
    inheritedValidationErrors,
  };
}
