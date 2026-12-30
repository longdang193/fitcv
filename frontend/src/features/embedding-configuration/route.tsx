import React, { useEffect, useState } from "react";
import { Button, ErrorState, LoadingState, Notice, StatusBadge } from "../../components";
import { apiClient, getApiErrorMessage } from "../../lib/api-client";
import {
  SEMANTIC_ALIGNMENT_ENABLED_KEY as ENABLED,
  SEMANTIC_ALIGNMENT_BACKEND_KEY as BACKEND,
  SEMANTIC_ALIGNMENT_MODEL_KEY as MODEL,
  SEMANTIC_ALIGNMENT_DIMENSION_KEY as DIMENSION,
  applyEmbeddingModeChange, extractSemanticSchemaCapabilities,
  inferEmbeddingMode, deriveSemanticReadinessView, validateSemanticEmbeddingCombination,
} from "../pipeline-settings/semantic-embedding";

const OWNED_KEYS = [ENABLED, BACKEND, MODEL, DIMENSION];
type Settings = { revision: string; values: Record<string, any>; schema: unknown; embedding_readiness: Record<string, any> };
export function embeddingChanges(saved: Record<string, any>, draft: Record<string, any>) {
  return Object.fromEntries(OWNED_KEYS.filter(key => draft[key] !== saved[key]).map(key => [key, draft[key]]));
}

export const EmbeddingConfigurationPage: React.FC = () => {
  const [settings, setSettings] = useState<Settings | null>(null);
  const [draft, setDraft] = useState<Record<string, any>>({});
  const [key, setKey] = useState("");
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState("");
  const [feedback, setFeedback] = useState("");
  const [feedbackVariant, setFeedbackVariant] = useState<"success" | "warn">("success");
  const apply = (data: Settings) => { setSettings(data); setDraft(data.values); setKey(""); setFeedbackVariant("success"); };
  const load = async () => {
    const result = await apiClient.get<{ data: Settings }>("/settings/pipeline");
    apply(result.data.data);
    return result.data.data;
  };
  const perform = async (action: () => Promise<unknown>) => {
    setBusy(true); setError(""); setFeedback(""); setFeedbackVariant("success");
    try { await action(); } catch (e) { setError(getApiErrorMessage(e, "Embedding configuration request failed.")); }
    finally { setBusy(false); }
  };
  useEffect(() => { void perform(load); }, []);
  const capabilities = extractSemanticSchemaCapabilities(settings?.schema);
  const changes = settings ? embeddingChanges(settings.values, draft) : {};
  const dirty = Object.keys(changes).length > 0;
  const savedReadiness = settings ? deriveSemanticReadinessView({values: settings.values, serverData: settings, capabilities}) : null;
  const mode = inferEmbeddingMode(draft);
  const source = settings?.embedding_readiness?.credential_source;
  const credentialConfigured = source === "credential_store" && settings?.embedding_readiness?.credential_configured === true;
  const credentialUnavailable = source === "credential_store_unavailable";
  const credentialPending = savedReadiness?.mode !== "online";
  const canTest = Boolean(settings && !dirty && savedReadiness?.enabled &&
    (savedReadiness.mode === "online" || savedReadiness.mode === "offline") &&
    !settings.embedding_readiness?.degradation_reason);
  const updateDraft = (values: Record<string, any>) => {
    setDraft(values); setKey(""); setError(""); setFeedback(""); setFeedbackVariant("success");
  };
  const discard = () => {
    if (settings) updateDraft(settings.values);
  };
  const save = () => void perform(async () => {
    if (!settings) return;
    const invalid = validateSemanticEmbeddingCombination(draft, capabilities);
    if (invalid) throw new Error(invalid);
    const result = await apiClient.patch<{ data: Settings }>("/settings/pipeline", { changes, expected_revision: settings.revision });
    apply(result.data.data); setFeedback("Embedding settings saved.");
  });
  const saveCredential = () => void perform(async () => {
    try { await apiClient.put("/settings/embedding/credential", { api_key: key }); }
    finally { setKey(""); }
    await load(); setFeedback("API key saved.");
  });
  const removeCredential = () => void perform(async () => {
    await apiClient.delete("/settings/embedding/credential"); await load(); setFeedback("Saved API key removed.");
  });
  const test = () => void perform(async () => {
    if (!settings || !canTest) return;
    const result = await apiClient.post<{ data: { verified: boolean; detail: string; revision: string } }>("/settings/embedding/actions/test");
    const refreshed = await load();
    if (Object.keys(embeddingChanges(settings.values, refreshed.values)).length) {
      throw new Error("Embedding settings changed. Review and test again.");
    }
    // Both pages render the persisted receipt. Keep the immediate message for
    // failures or concurrent changes without temporarily claiming verification.
    setFeedbackVariant(result.data.data.verified && refreshed.embedding_readiness.last_test_status === "passed" ? "success" : "warn");
    setFeedback(
      result.data.data.verified && refreshed.embedding_readiness.last_test_status !== "passed"
        ? "Test completed, but the result is no longer valid for the saved configuration. Review and test again."
        : result.data.data.detail
    );
  });

  return <div className="content-container">
    <div className="page-head embedding-page-head">
      <div><p className="eyebrow">Application</p><h2>Embedding Configuration</h2>
        <p>Configure and verify semantic evidence retrieval for job-to-profile matching.</p></div>
      <Button disabled={busy} onClick={() => void perform(load)}>Reload</Button>
    </div>
    {!settings ? (busy ? <LoadingState message="Loading Embedding Configuration..." />
      : <ErrorState title="Failed to load Embedding Configuration" message={error || "Configuration could not be loaded."} actionLabel="Retry" onRetry={() => void perform(load)} />)
      : <div className="embedding-stack">
      {error && <Notice variant="error">{error}</Notice>}
      {feedback && <Notice variant={feedbackVariant}>{feedback}</Notice>}
      <section className="section-card embedding-section" aria-labelledby="embedding-model-title">
        <h3 id="embedding-model-title">Embedding Model</h3>
        <p className="embedding-copy">Choose the embedding backend used to compare job requirements with candidate-profile evidence.</p>
        <div className="embedding-line">
          <div className="embedding-field-copy"><strong>Semantic Alignment</strong><small>Use embeddings for semantic matching in the pipeline.</small></div>
          <label className="switch"><input type="checkbox" aria-label="Enable semantic alignment" checked={draft[ENABLED] !== false} disabled={busy} onChange={event => updateDraft({...draft,[ENABLED]:event.target.checked})} /><span className="track" /></label>
        </div>
        <label className="field-group embedding-field">
          <span className="field-label">Embedding Backend</span>
          <select className="field-input" value={mode} disabled={busy || !capabilities.modeEditable} onChange={event => updateDraft(applyEmbeddingModeChange(draft,event.target.value as "online" | "offline", capabilities))}>
            <option value="online">Google Gemini (online)</option><option value="offline">Sentence Transformers (offline)</option>
            {mode !== "online" && mode !== "offline" && <option value={mode}>Unsupported / test-only</option>}
          </select>
        </label>
        <div className="embedding-fields">
          <div className="field-group"><span className="field-label" id="embedding-model-label">Model</span><div className="field-input embedding-model embedding-readonly" aria-labelledby="embedding-model-label">{String(draft[MODEL] || "Not configured")}</div></div>
          <div className="field-group"><span className="field-label" id="embedding-dimension-label">Vector Dimension</span><div className="field-input embedding-model embedding-readonly" aria-labelledby="embedding-dimension-label">{String(draft[DIMENSION] || "Not configured")}</div></div>
        </div>
        <p className="field-hint embedding-hint">{mode === "offline" ? "Uses locally available model files; no model download during a run. Model and dimensions are fixed." : "Model and dimensions are fixed by the supported backend contract."}</p>
        {savedReadiness?.schemaLockNotice && <Notice variant="info">{savedReadiness.schemaLockNotice}</Notice>}
        <div className="embedding-row"><span className="field-hint">{dirty ? "Unsaved changes. Save before testing." : "No unsaved changes."}</span>
          <div className="embedding-actions"><Button disabled={busy || !dirty} onClick={discard}>Discard</Button><Button variant="primary" disabled={busy || !dirty} onClick={save}>Save embedding settings</Button></div></div>
      </section>
      {mode === "online" && <section className="section-card embedding-section" aria-labelledby="embedding-credential-title">
        <div className="embedding-row"><h3 id="embedding-credential-title">Google Gemini API Key</h3><StatusBadge status={credentialPending ? "neutral" : credentialConfigured ? "success" : "warn"} label={credentialPending ? "Save backend first" : credentialUnavailable ? "Unavailable" : credentialConfigured ? "Configured" : "Not configured"} /></div>
        <p className="embedding-copy">{credentialPending ? "Save the online backend before managing the API key." : credentialUnavailable ? "Secure credential storage is unavailable. Retry after it becomes available." : credentialConfigured ? "API key configured. You can replace or remove it at any time." : "No API key configured. Add a key to enable online embeddings."}</p>
        <label className="field-group embedding-field"><span className="field-label">New API Key</span>
          <input className="field-input" type="password" autoComplete="new-password" value={key} disabled={busy || dirty || credentialUnavailable || credentialPending} onChange={event => setKey(event.target.value)} placeholder="Enter API key" />
          <small className="field-hint">Your key is stored securely on this device and is never displayed after saving.</small>
        </label>
        <div className="embedding-actions"><Button disabled={busy || dirty || !credentialConfigured} onClick={removeCredential}>Remove saved credential</Button><Button variant="primary" disabled={busy || !key.trim() || dirty || credentialUnavailable || credentialPending} onClick={saveCredential}>Save credential</Button></div>
      </section>}
      {savedReadiness && <section className="section-card embedding-section" aria-labelledby="embedding-readiness-title">
        <div className="embedding-row"><h3 id="embedding-readiness-title">Saved Configuration Readiness</h3>
          <StatusBadge status={savedReadiness.badgeStatus} label={savedReadiness.badgeLabel} /></div>
        <p className="embedding-copy">{savedReadiness.modeLabel} · {savedReadiness.model} · {savedReadiness.dimension ?? "Unknown"} dimensions</p>
        <Notice variant={savedReadiness.badgeStatus === "warn" ? "warn" : savedReadiness.badgeStatus === "success" ? "success" : "info"}>{savedReadiness.readinessSummary}</Notice>
        {savedReadiness.offlineScopeNotice && <p className="field-hint embedding-hint">{savedReadiness.offlineScopeNotice}</p>}
        <div className="embedding-row embedding-test-row"><p className="embedding-copy embedding-field-copy">{dirty ? "Save or discard model changes before testing the saved configuration." : "Test connectivity and vector dimensions using fixed sample text, not your profile or job data."}</p>
          <Button disabled={busy || !canTest} onClick={test}>Test saved configuration</Button></div>
        {savedReadiness.enabled && !settings.embedding_readiness?.degradation_reason && <p className="field-hint embedding-hint">If embeddings are unavailable, affected comparisons fall back to lexical retrieval.</p>}
      </section>}
      <p className="embedding-footer">Semantic match weights and other retrieval rules remain in <a href="#/settings/pipeline">Pipeline Settings</a>.</p>
    </div>}
  </div>;
};

export const route = { id: "embedding-configuration", path: "#/settings/embedding-configuration", title: "Embedding Configuration", group: "settings" as const, order: 37, component: EmbeddingConfigurationPage };
export default route;
