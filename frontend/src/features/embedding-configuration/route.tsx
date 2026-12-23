import React, { useEffect, useState } from "react";
import { Button, StatusBadge } from "../../components";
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
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [feedback, setFeedback] = useState("");
  const [verified, setVerified] = useState<boolean | null>(null);
  const apply = (data: Settings) => { setSettings(data); setDraft(data.values); setVerified(null); };
  const load = async () => {
    const result = await apiClient.get<{ data: Settings }>("/settings/pipeline");
    apply(result.data.data);
  };
  const perform = async (action: () => Promise<void>) => {
    setBusy(true); setError(""); setFeedback(""); setVerified(null);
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
  const canTest = Boolean(settings && !dirty && draft[ENABLED] !== false && !settings.embedding_readiness?.degradation_reason);
  const save = () => void perform(async () => {
    if (!settings) return;
    const invalid = validateSemanticEmbeddingCombination(draft, capabilities);
    if (invalid) throw new Error(invalid);
    const result = await apiClient.patch<{ data: Settings }>("/settings/pipeline", { changes, expected_revision: settings.revision });
    apply(result.data.data); setFeedback("Embedding settings saved.");
  });
  const saveCredential = () => void perform(async () => {
    // Never echo, store in browser storage, or add credential text to settings patches.
    try { await apiClient.put("/settings/embedding/credential", { api_key: key }); }
    finally { setKey(""); }
    await load(); setFeedback("Embedding credential saved in local OS credential storage.");
  });
  const removeCredential = () => void perform(async () => {
    await apiClient.delete("/settings/embedding/credential"); await load(); setFeedback("Saved embedding credential removed.");
  });
  const test = () => void perform(async () => {
    if (!settings || !canTest) return;
    const result = await apiClient.post<{ data: { verified: boolean; detail: string; revision: string } }>("/settings/embedding/actions/test");
    if (result.data.data.revision !== settings.revision) { await load(); throw new Error("Settings changed. Review and test again."); }
    setVerified(result.data.data.verified); setFeedback(result.data.data.detail);
  });
  return <div className="content-container" style={{display:"flex", flexDirection:"column", gap:20}}>
    <div className="page-head"><div><p className="eyebrow">Settings</p><h2>Embedding Configuration</h2>
      <p>Configure and verify semantic evidence retrieval for job-to-profile matching.</p></div>
      <Button disabled={busy} onClick={() => void perform(load)}>Reload</Button></div>
    {error && <p role="alert">{error}</p>}
    {!settings ? <p>{busy ? "Loading Embedding Configuration…" : "Configuration could not be loaded."}</p> : <>
      <section className="card" style={{padding:20, display:"grid", gap:12}} aria-label="Saved embedding readiness">
        <h3>Saved configuration readiness</h3>
        {savedReadiness && <><StatusBadge status={savedReadiness.badgeStatus} label={savedReadiness.badgeLabel} />
          <p>{savedReadiness.readinessSummary}</p><p>{savedReadiness.degradationNotice}</p></>}
        <p>Readiness is checked without contacting providers. Run an explicit test to verify current connectivity and vector dimensions; the test uses only fixed sample text, not your profile or job data.</p>
        <Button disabled={busy || !canTest} onClick={test}>Test saved configuration</Button>
        {verified !== null && <StatusBadge status={verified ? "success" : "warn"} label={verified ? "Test passed" : "Test failed"} />}
        {dirty && <p>Save your changes before testing.</p>}
      </section>
      <section className="card" style={{padding:20, display:"grid", gap:12}} aria-label="Embedding model settings">
        <h3>Embedding model</h3>
        <label><input type="checkbox" checked={draft[ENABLED] !== false} disabled={busy} onChange={event => {setDraft({...draft,[ENABLED]:event.target.checked});setVerified(null);}} /> Enable semantic alignment</label>
        <label htmlFor="embedding-mode">Embedding backend</label>
        <select id="embedding-mode" value={mode} disabled={busy || !capabilities.modeEditable} onChange={event => {setDraft(applyEmbeddingModeChange(draft,event.target.value as "online" | "offline", capabilities));setVerified(null);}}>
          <option value="online">Google Gemini (online)</option><option value="offline">Sentence Transformers (offline)</option>
          {mode !== "online" && mode !== "offline" && <option value={mode}>Unsupported / test-only</option>}
        </select>
        <dl><dt>Model</dt><dd>{String(draft[MODEL] || "Not configured")}</dd><dt>Vector dimension</dt><dd>{String(draft[DIMENSION] || "Not configured")}</dd></dl>
        <p>Model and dimensions follow the supported backend contract. Offline mode uses locally available model files and does not download them during a run.</p>
        <Button variant="primary" disabled={busy || !dirty} onClick={save}>Save embedding settings</Button>
      </section>
      {mode === "online" && <section className="card" style={{padding:20, display:"grid", gap:12}} aria-label="Gemini embedding credential">
        <h3>Google Gemini API key</h3>
        <p>{source === "environment" ? "Configured by GEMINI_API_KEY environment variable (takes precedence)." : source === "credential_store" ? "Configured in local OS credential storage." : source === "credential_store_unavailable" ? "Local credential storage is unavailable. Configure GEMINI_API_KEY in the runtime environment or repair local credential storage." : "No embedding API key configured."}</p>
        <label htmlFor="embedding-key">New API key</label>
        <input id="embedding-key" type="password" autoComplete="new-password" value={key} disabled={busy} onChange={event => setKey(event.target.value)} />
        <p>Keys are stored in the OS credential store, never returned or shown. Existing GEMINI_API_KEY environment configuration has priority over the saved key.</p>
        <div style={{display:"flex",gap:10,flexWrap:"wrap"}}><Button variant="primary" disabled={busy || !key.trim() || dirty} onClick={saveCredential}>Save credential</Button><Button disabled={busy || dirty} onClick={removeCredential}>Remove saved credential</Button></div>
      </section>}
      {feedback && <p role="status">{feedback}</p>}
      <p>Semantic match weights and remaining pipeline settings are shared with <a href="#/settings/pipeline">Pipeline Settings</a>.</p>
    </>}
  </div>;
};

export const route = { id: "embedding-configuration", path: "#/settings/embedding-configuration", title: "Embedding Configuration", group: "settings" as const, order: 37, component: EmbeddingConfigurationPage };
export default route;
