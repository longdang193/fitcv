export { PIPELINE_SECTIONS } from "./sections-def";
import React, { useState, useEffect, useCallback, useMemo, useRef } from "react";
import { Button, LoadingState, ErrorState } from "../../components";
import { apiClient } from "../../lib/api-client";
import { notificationStore } from "../../lib/notifications";
import { PipelineFieldDef, PipelineSectionId } from "./types";
import { PIPELINE_SECTIONS, buildFallbackDefaults } from "./sections-def";

export function normalizePipelineSectionId(sectionId?: PipelineSectionId): PipelineSectionId {
  if (sectionId === "cv-analysis") return "cv-generation";
  return sectionId || "overview";
}

export function validatePipelineSettingField(field: PipelineFieldDef, value: unknown): string | null {
  if (field.type !== "number") return null;
  if (value === "" || value === null || value === undefined) {
    return `${field.label} must be a valid number.`;
  }
  const num = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(num)) {
    return `${field.label} must be a valid number.`;
  }
  if (field.integer && !Number.isInteger(num)) {
    return `${field.label} must be a whole integer.`;
  }
  if (field.min !== undefined && num < field.min) {
    return `${field.label} must be at least ${field.min}.`;
  }
  if (field.max !== undefined && num > field.max) {
    return `${field.label} must be at most ${field.max}.`;
  }
  return null;
}

export function resolveEffectiveCvWorkflowLabel(data: any): string | undefined {
  return data ? "LangGraph (Researcher → Composer → Validator)" : undefined;
}

export interface PipelineSettingsDialogProps {
  open: boolean;
  onClose: () => void;
  onSaved?: (values: Record<string, any>) => void;
  initialSection?: PipelineSectionId;
  allowOfflineFallback?: boolean;
}

export function isExplicitOfflineOrMock(explicitFlag?: boolean): boolean {
  if (explicitFlag) return true;
  if (typeof window !== "undefined") {
    if ((window as any).__FITCV_MOCK__ || (window as any).__FITCV_OFFLINE__) return true;
    const search = window.location?.search || "";
    if (search.includes("mock=true") || search.includes("offline=true")) return true;
  }
  return false;
}

export const INCLUDED_SECTIONS_MANAGED_GROUP_KEYS: readonly string[] = [
  "cv_summary_enabled",
  "cv_education_enabled",
  "cv_experience_enabled",
  "cv_skills_enabled",
  "cv_certifications_enabled",
  "cv_projects_enabled",
  "cv_publications_enabled",
  "cv_languages_enabled",
];

function valuesEqual(left: unknown, right: unknown): boolean {
  return Array.isArray(left) || Array.isArray(right) ? JSON.stringify(left) === JSON.stringify(right) : left === right;
}

export function getDirtyChanges(baseValues: Record<string, any>, draftValues: Record<string, any>): Record<string, any> {
  const changes: Record<string, any> = {};
  for (const section of PIPELINE_SECTIONS) {
    for (const key of section.ownedKeys) {
      const equal = key === "rule_filter.selected_filters"
        ? JSON.stringify([...(baseValues[key] || [])].sort()) === JSON.stringify([...(draftValues[key] || [])].sort())
        : valuesEqual(baseValues[key], draftValues[key]);
      if (!equal) changes[key] = draftValues[key];
    }
  }
  return changes;
}

function toUniqueStrings(keys: unknown): string[] {
  if (!Array.isArray(keys) || keys.length === 0) return [];
  return [...new Set(keys.map((key) => String(key)))];
}

/**
 * Extracts managed setting groups from the backend `/settings/pipeline` schema
 * projection, falling back to the explicit CV Included Sections group when
 * schema group metadata is unavailable.
 */
export function extractManagedGroupsFromSchema(schema: unknown): string[][] {
  const groups: string[][] = [];
  const pages = (schema as any)?.pages;
  if (Array.isArray(pages)) {
    for (const page of pages) {
      const sections = page?.sections;
      if (!Array.isArray(sections)) continue;
      for (const section of sections) {
        const rows = section?.rows;
        if (!Array.isArray(rows)) continue;
        for (const row of rows) {
          if (row?.kind === "manage") {
            const rowKeys = toUniqueStrings(row.keys);
            if (rowKeys.length > 0) groups.push(rowKeys);
          }
          if (Array.isArray(row?.details_groups)) {
            for (const detailsGroup of row.details_groups) {
              const detailKeys = toUniqueStrings(detailsGroup?.keys);
              if (detailKeys.length > 0) groups.push(detailKeys);
            }
          }
        }
      }
    }
  }
  return groups.length > 0 ? groups : [[...INCLUDED_SECTIONS_MANAGED_GROUP_KEYS]];
}

/**
 * Expands dirty changes with current values for every key in any touched
 * managed group so `/settings/pipeline` receives complete groups without
 * submitting unrelated groups or untouched settings.
 */
export function buildPipelinePatchChanges(
  dirtyChanges: Record<string, any>,
  currentValues: Record<string, any>,
  managedGroups: readonly (readonly string[])[] = [INCLUDED_SECTIONS_MANAGED_GROUP_KEYS]
): Record<string, any> {
  const patchChanges: Record<string, any> = { ...dirtyChanges };
  const dirtyKeys = new Set(Object.keys(dirtyChanges));

  for (const groupKeys of managedGroups) {
    if (!groupKeys.some((key) => dirtyKeys.has(key))) {
      continue;
    }
    for (const key of groupKeys) {
      if (Object.prototype.hasOwnProperty.call(dirtyChanges, key)) {
        patchChanges[key] = dirtyChanges[key];
      } else if (currentValues[key] !== undefined) {
        patchChanges[key] = currentValues[key];
      }
    }
  }

  return patchChanges;
}

export const PipelineSettingsDialog: React.FC<PipelineSettingsDialogProps> = ({
  open,
  onClose,
  onSaved,
  initialSection = "overview",
  allowOfflineFallback,
}) => {
  const [activeSectionId, setActiveSectionId] = useState<PipelineSectionId>(() =>
    normalizePipelineSectionId(initialSection)
  );
  const [baseValues, setBaseValues] = useState<Record<string, any>>({});
  const [, setLatestServerValues] = useState<Record<string, any>>({});
  const [draftValues, setDraftValues] = useState<Record<string, any>>({});
  const [canonicalDefaults, setCanonicalDefaults] = useState<Record<string, any>>(() => buildFallbackDefaults());
  const [revision, setRevision] = useState<string>("");
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [conflictNotice, setConflictNotice] = useState<string | null>(null);
  const dialogRef = useRef<HTMLDialogElement>(null);
  const triggerRef = useRef<HTMLElement | null>(null);
  const wasOpenRef = useRef(false);
  const isBackdropMouseDownRef = useRef(false);
  const navRef = useRef<HTMLElement>(null);
  const baseValuesRef = useRef<Record<string, any>>({});
  const draftValuesRef = useRef<Record<string, any>>({});
  const revisionRef = useRef("");
  const managedGroupsRef = useRef<string[][]>([[...INCLUDED_SECTIONS_MANAGED_GROUP_KEYS]]);
  const loadedRef = useRef(false);
  const loadRef = useRef({ id: 0, controller: null as AbortController | null });

  baseValuesRef.current = baseValues;
  draftValuesRef.current = draftValues;
  revisionRef.current = revision;

  const handleNavKeyDown = (e: React.KeyboardEvent<HTMLButtonElement>, index: number) => {
    const isNext = e.key === "ArrowDown" || e.key === "ArrowRight";
    const isPrev = e.key === "ArrowUp" || e.key === "ArrowLeft";
    let nextIndex = -1;

    if (isNext) {
      e.preventDefault();
      nextIndex = (index + 1) % PIPELINE_SECTIONS.length;
    } else if (isPrev) {
      e.preventDefault();
      nextIndex = (index - 1 + PIPELINE_SECTIONS.length) % PIPELINE_SECTIONS.length;
    } else if (e.key === "Home") {
      e.preventDefault();
      nextIndex = 0;
    } else if (e.key === "End") {
      e.preventDefault();
      nextIndex = PIPELINE_SECTIONS.length - 1;
    }

    if (nextIndex !== -1 && navRef.current) {
      const tabs = navRef.current.querySelectorAll<HTMLButtonElement>('[role="tab"]');
      tabs[nextIndex]?.focus();
      setActiveSectionId(PIPELINE_SECTIONS[nextIndex].id);
    }
  };

  useEffect(() => {
    const dialog = dialogRef.current;
    if (open) {
      if (!wasOpenRef.current) {
        triggerRef.current = (document.activeElement as HTMLElement) || null;
        wasOpenRef.current = true;
      }
      if (dialog && !dialog.open) {
        if (typeof dialog.showModal === "function") {
          dialog.showModal();
        } else {
          dialog.setAttribute("open", "");
        }
      }
    } else if (wasOpenRef.current) {
      wasOpenRef.current = false;
      if (dialog && dialog.open) {
        if (typeof dialog.close === "function") {
          dialog.close();
        } else {
          dialog.removeAttribute("open");
        }
      }
      if (triggerRef.current && typeof triggerRef.current.focus === "function") {
        triggerRef.current.focus();
      }
      triggerRef.current = null;
    }
  }, [open]);

  useEffect(() => {
    return () => {
      if (wasOpenRef.current) {
        wasOpenRef.current = false;
        if (triggerRef.current && typeof triggerRef.current.focus === "function") {
          triggerRef.current.focus();
        }
        triggerRef.current = null;
      }
    };
  }, []);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;

    const handleCancel = (e: Event) => {
      e.preventDefault();
      onClose();
    };

    const handleMouseDown = (e: MouseEvent) => {
      if (e.target === dialog) {
        const rect = dialog.getBoundingClientRect();
        const isInDialog =
          rect.top <= e.clientY &&
          e.clientY <= rect.top + rect.height &&
          rect.left <= e.clientX &&
          e.clientX <= rect.left + rect.width;
        isBackdropMouseDownRef.current = !isInDialog;
      } else {
        isBackdropMouseDownRef.current = false;
      }
    };

    const handleClick = (e: MouseEvent) => {
      const wasBackdropMouseDown = isBackdropMouseDownRef.current;
      isBackdropMouseDownRef.current = false;

      if (!wasBackdropMouseDown || e.target !== dialog) {
        return;
      }

      const rect = dialog.getBoundingClientRect();
      const isInDialog =
        rect.top <= e.clientY &&
        e.clientY <= rect.top + rect.height &&
        rect.left <= e.clientX &&
        e.clientX <= rect.left + rect.width;
      if (!isInDialog) {
        onClose();
      }
    };

    dialog.addEventListener("cancel", handleCancel);
    dialog.addEventListener("mousedown", handleMouseDown);
    dialog.addEventListener("click", handleClick);
    return () => {
      dialog.removeEventListener("cancel", handleCancel);
      dialog.removeEventListener("mousedown", handleMouseDown);
      dialog.removeEventListener("click", handleClick);
    };
  }, [open, onClose]);

  const activeSection = useMemo(() => {
    return PIPELINE_SECTIONS.find((s) => s.id === activeSectionId) || PIPELINE_SECTIONS[0];
  }, [activeSectionId]);

  const loadSettings = useCallback(async ({ resolveDraft = false }: { resolveDraft?: boolean } = {}) => {
    const request = loadRef.current;
    request.controller?.abort();
    const controller = new AbortController();
    const requestId = ++request.id;
    request.controller = controller;
    setLoading(true);
    setLoadError(null);
    setError(null);
    setConflictNotice(null);
    try {
      const res = await apiClient.get<any>("/settings/pipeline", { signal: controller.signal });
      if (request.id !== requestId) return;
      const data = res.data?.data || res.data || {};
      const vals = data.values || {};
      const defs = data.defaults || {};
      const rev = data.revision || "";
      managedGroupsRef.current = extractManagedGroupsFromSchema(data.schema);

      const mergedDefaults = { ...buildFallbackDefaults(), ...defs };
      const effectiveWorkflowLabel = resolveEffectiveCvWorkflowLabel(data);
      const initialValues: Record<string, any> = {
        ...mergedDefaults,
        ...vals,
        ...(effectiveWorkflowLabel
          ? { "cv.workflow.effective_workflow": effectiveWorkflowLabel }
          : {}),
      };

      const isDirty = Object.keys(getDirtyChanges(baseValuesRef.current, draftValuesRef.current)).length > 0;
      const remoteChanged =
        rev !== revisionRef.current || JSON.stringify(initialValues) !== JSON.stringify(baseValuesRef.current);
      if (resolveDraft || !isDirty || !loadedRef.current) {
        setBaseValues(initialValues);
        setDraftValues(initialValues);
        setRevision(rev);
        setConflictNotice(null);
      } else if (remoteChanged) {
        setConflictNotice("Settings changed on the server while this draft was being edited. Reload to discard local edits and use the latest revision.");
      }
      setLatestServerValues(initialValues);
      setCanonicalDefaults(mergedDefaults);
      loadedRef.current = true;
    } catch (err: any) {
      if (request.id !== requestId || err?.name === "AbortError") return;
      if (isExplicitOfflineOrMock(allowOfflineFallback)) {
        const fallback = buildFallbackDefaults();
        managedGroupsRef.current = [[...INCLUDED_SECTIONS_MANAGED_GROUP_KEYS]];
        setBaseValues(fallback);
        setDraftValues(fallback);
        setLatestServerValues(fallback);
        setCanonicalDefaults(fallback);
        setRevision("");
        loadedRef.current = true;
      } else {
        setLoadError(err?.message || "Failed to load pipeline settings.");
      }
    } finally {
      if (request.id === requestId) setLoading(false);
    }
  }, [allowOfflineFallback]);

  useEffect(() => {
    if (open) {
      void loadSettings();
      if (initialSection) {
        setActiveSectionId(normalizePipelineSectionId(initialSection));
      }
    }
    return () => {
      loadRef.current.controller?.abort();
      loadRef.current.id += 1;
    };
  }, [open, loadSettings, initialSection]);

  const dirtyChanges = useMemo(() => getDirtyChanges(baseValues, draftValues), [baseValues, draftValues]);

  const dirtyCount = Object.keys(dirtyChanges).length;

  const handleFieldChange = (key: string, value: any) => {
    setDraftValues((prev) => {
      const next = { ...prev, [key]: value };
      const prefix = "evidence_retrieval.semantic_alignment.";
      const backendKey = prefix + "embedding_backend";
      const modelKey = prefix + "model";
      const dimensionKey = prefix + "embedding_dimension";
      const localDefault = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2";
      if (key === backendKey && value !== prev[backendKey]) {
        next[modelKey] = value === "google_gemini" ? "gemini-embedding-001" : localDefault;
        next[dimensionKey] = value === "google_gemini" ? 768 : 384;
      }
      if (key === modelKey && value !== prev[modelKey]) {
        next[backendKey] = value === "gemini-embedding-001" ? "google_gemini" : "sentence_transformers";
        next[dimensionKey] = value === "gemini-embedding-001" ? 768 : value === "BAAI/bge-m3" ? 1024 : 384;
      }
      return next;
    });
  };

  const handleMembershipToggle = (key: string, member: string, checked: boolean) => {
    setDraftValues((prev) => {
      const currentList: string[] = Array.isArray(prev[key]) ? [...prev[key]] : [];
      let updated: string[];
      if (checked) {
        updated = currentList.includes(member) ? currentList : [...currentList, member];
      } else {
        updated = currentList.filter((m) => m !== member);
      }
      return { ...prev, [key]: updated };
    });
  };

  const handleRestoreSectionDefaults = () => {
    if (typeof window !== "undefined" && typeof window.confirm === "function") {
      if (!window.confirm(`Restore defaults for ${activeSection.title}?`)) return;
    }
    setDraftValues((prev) => {
      const next = { ...prev };
      for (const key of activeSection.ownedKeys) {
        if (key === "rule_filter.selected_filters") {
          next[key] = canonicalDefaults[key] || [
            "seniority_mismatch",
            "missing_fit_context",
            "location_type_excluded",
            "contract_type_excluded",
            "experience_level_excluded",
          ];
        } else if (canonicalDefaults[key] !== undefined) {
          next[key] = canonicalDefaults[key];
        }
      }
      return next;
    });
  };

  const handleRestoreAllDefaults = () => {
    if (typeof window !== "undefined" && typeof window.confirm === "function") {
      if (!window.confirm("Restore defaults for all Pipeline settings?")) return;
    }
    setDraftValues((prev) => {
      const next = { ...prev };
      for (const section of PIPELINE_SECTIONS) {
        for (const key of section.ownedKeys) {
          if (key === "rule_filter.selected_filters") {
            next[key] = canonicalDefaults[key] || [
              "seniority_mismatch",
              "missing_fit_context",
              "location_type_excluded",
              "contract_type_excluded",
              "experience_level_excluded",
            ];
          } else if (canonicalDefaults[key] !== undefined) {
            next[key] = canonicalDefaults[key];
          }
        }
      }
      return next;
    });
  };

  const handleSave = async () => {
    if (dirtyCount === 0) {
      onClose();
      return;
    }

    for (const section of PIPELINE_SECTIONS) {
      for (const grp of section.groups) {
        for (const field of grp.fields) {
          if (field.key in dirtyChanges) {
            const validationError = validatePipelineSettingField(field, draftValuesRef.current[field.key]);
            if (validationError) {
              setError(validationError);
              setActiveSectionId(section.id);
              return;
            }
          }
        }
      }
    }

    setSaving(true);
    setError(null);
    setConflictNotice(null);
    loadRef.current.controller?.abort();
    loadRef.current.id += 1;
    const saveRequestId = loadRef.current.id;
    const saveRevision = revisionRef.current;
    const saveDraft = { ...draftValuesRef.current };
    const patchChanges = buildPipelinePatchChanges(dirtyChanges, saveDraft, managedGroupsRef.current);

    try {
      const res = await apiClient.patch<any>("/settings/pipeline", {
        changes: patchChanges,
        expected_revision: saveRevision || undefined,
      });
      if (loadRef.current.id !== saveRequestId) return;
      const data = res.data?.data || res.data || {};
      const newValues = data.values || saveDraft;
      const newRevision = data.revision || saveRevision;

      setBaseValues(newValues);
      setDraftValues(newValues);
      setLatestServerValues(newValues);
      if (newRevision) setRevision(newRevision);
      setConflictNotice(null);

      notificationStore.notify({
        dedupe: "pipeline:settings:saved",
        type: "success",
        title: "Pipeline Settings Saved",
        message: "Pipeline settings updated for future runs.",
      });

      if (onSaved) {
        onSaved(newValues);
      }
      onClose();
    } catch (err: any) {
      if (loadRef.current.id !== saveRequestId) return;
      if (err.status === 409 || err.code === "settings_revision_conflict") {
        setConflictNotice(
          err.message || "Pipeline settings changed since last read. Reload to view updated settings."
        );
      } else {
        setError(err.message || "Failed to save pipeline settings.");
      }
    } finally {
      setSaving(false);
    }
  };

  if (!open) return null;

  const isSemanticDisabled =
    activeSection.id === "shortlisting" &&
    draftValues["evidence_retrieval.semantic_alignment.enabled"] === false;

  return (
    <dialog
      ref={dialogRef}
      className="native-dialog pipeline-settings-dialog"
      aria-labelledby="pipeline-dialog-title"
      aria-describedby="pipeline-dialog-desc"
    >
      <div className="dialog-header pipeline-dialog-header">
        <div>
          <h2 id="pipeline-dialog-title" className="dialog-title">Pipeline Settings</h2>
          <p id="pipeline-dialog-desc" className="dialog-description">
            Configure matching run parameters, stages, and output defaults.
          </p>
        </div>
        <button
          type="button"
          className="dialog-close"
          onClick={onClose}
          aria-label="Close Pipeline Settings dialog"
        >
          ✕
        </button>
      </div>

      <div className="pipeline-settings-body">
        {/* Left sections navigation */}
        <nav
          ref={navRef}
          className="pipeline-settings-nav"
          aria-label="Pipeline settings sections"
          role="tablist"
          aria-orientation="vertical"
        >
          {PIPELINE_SECTIONS.map((sec, idx) => {
            const isSelected = sec.id === activeSectionId;
            return (
              <button
                key={sec.id}
                id={`pipeline-tab-${sec.id}`}
                type="button"
                role="tab"
                className={"pipeline-nav-item" + (isSelected ? " active" : "")}
                aria-selected={isSelected}
                aria-controls={`pipeline-panel-${sec.id}`}
                tabIndex={isSelected ? 0 : -1}
                onClick={() => setActiveSectionId(sec.id)}
                onKeyDown={(e) => handleNavKeyDown(e, idx)}
              >
                {sec.title}
              </button>
            );
          })}
        </nav>

        {/* Right content panel */}
        <div
          id={`pipeline-panel-${activeSectionId}`}
          className="pipeline-settings-content"
          role="tabpanel"
          aria-labelledby={`pipeline-tab-${activeSectionId}`}
          aria-label={activeSection.title}
        >
          {loading && !loadedRef.current ? (
            <div style={{ padding: 40 }}>
              <LoadingState message="Loading settings..." />
            </div>
          ) : loadError && !loadedRef.current ? (
            <div style={{ padding: 40 }}>
              <ErrorState
                title="Failed to Load Settings"
                message={loadError}
                actionLabel="Retry"
                onRetry={() => loadSettings()}
              />
            </div>
          ) : (
            <>
              {loading && <div role="status" style={{ color: "var(--muted)", fontSize: 13 }}>Refreshing settings...</div>}
              {loadError && <div role="alert" className="notice is-error" style={{ margin: "12px 0" }}>{loadError}</div>}
              <div className="section-panel-header">
                <div>
                  <p className="eyebrow">Pipeline Stage</p>
                  <h3>{activeSection.title}</h3>
                  <p>{activeSection.description}</p>
                </div>
                {activeSection.ownedKeys.length > 0 && (
                  <div>
                    <Button
                      variant="secondary"
                      size="compact"
                      onClick={handleRestoreSectionDefaults}
                      aria-label={"Restore Section Defaults for " + activeSection.title}
                    >
                      Restore Section Defaults
                    </Button>
                  </div>
                )}
              </div>

              {conflictNotice && (
                <div className="notice is-warning" role="alert" style={{ margin: "12px 0" }}>
                  <strong>Settings Conflict (409)</strong>
                  <p>{conflictNotice}</p>
                  <Button size="compact" variant="secondary" onClick={() => loadSettings({ resolveDraft: true })}>
                    Reload Latest Settings
                  </Button>
                </div>
              )}

              {error && (
                <div className="notice is-error" role="alert" style={{ margin: "12px 0" }}>
                  {error}
                </div>
              )}

              <div className="pipeline-groups-stack">
                {activeSection.groups.map((grp) => {
                  const groupIsDisabled =
                    activeSection.id === "shortlisting" &&
                    grp.title === "Match Methods" &&
                    isSemanticDisabled;
                  const disabledBannerId = groupIsDisabled
                    ? `pipeline-disabled-${activeSection.id}-${grp.title.toLowerCase().replace(/[^a-z0-9]+/g, "-")}`
                    : undefined;

                  return (
                    <details
                      key={grp.title}
                      className="section-card collapsible-section setting-section"
                      open={grp.defaultOpen ?? true}
                    >
                      <summary>
                        <span className="section-heading">
                          <strong>
                            {grp.title}
                            {grp.badge && (
                              <span className="setting-section-badge">{grp.badge}</span>
                            )}
                          </strong>
                          {grp.description && <span>{grp.description}</span>}
                        </span>
                      </summary>
                      <div className="section-content">
                        {groupIsDisabled && (
                          <div
                            id={disabledBannerId}
                            style={{ padding: "10px 22px", background: "var(--surface-2)", color: "var(--muted)", fontSize: 13 }}
                          >
                            Turn on Semantic Alignment to configure Match Methods.
                          </div>
                        )}
                        {grp.fields.map((field) => {
                          const controlId = "pipeline-setting-" + field.key.replace(/\./g, "-") + (field.member ? "-" + field.member : "");
                          const labelId = `${controlId}-label`;
                          const descId = `${controlId}-desc`;
                          const isMembership = field.type === "membership";
                          const isReadonly = field.type === "readonly";
                          const isBoolean = field.type === "boolean";
                          const isNumber = field.type === "number";
                          const isSelect = field.type === "select";

                          const isChecked = isMembership
                            ? (draftValues[field.key] || []).includes(field.member!)
                            : Boolean(draftValues[field.key]);

                          const numVal =
                            draftValues[field.key] !== undefined
                              ? draftValues[field.key]
                              : field.defaultValue ?? "";
                          const selectVal =
                            draftValues[field.key] !== undefined
                              ? draftValues[field.key]
                              : field.defaultValue ?? "";

                          const isFieldDisabled = groupIsDisabled;
                          const controlDescribedBy =
                            isFieldDisabled && disabledBannerId
                              ? `${disabledBannerId} ${descId}`
                              : descId;

                          return (
                            <div key={controlId} className={"setting-row" + (isFieldDisabled ? " is-disabled" : "")}>
                              <div>
                                {isReadonly ? (
                                  <span id={labelId}>
                                    <strong>{field.label}</strong>
                                  </span>
                                ) : (
                                  <label htmlFor={controlId}>
                                    <strong>{field.label}</strong>
                                  </label>
                                )}
                                <p id={descId}>{field.description}</p>
                              </div>
                              <div className="control">
                                {isMembership && (
                                  <label className="switch">
                                    <input
                                      id={controlId}
                                      type="checkbox"
                                      checked={isChecked}
                                      disabled={isFieldDisabled}
                                      onChange={(e) =>
                                        handleMembershipToggle(field.key, field.member!, e.target.checked)
                                      }
                                      aria-label={field.label}
                                      aria-describedby={controlDescribedBy}
                                    />
                                    <span className="track" aria-hidden="true" />
                                  </label>
                                )}

                                {isBoolean && (
                                  <label className="switch">
                                    <input
                                      id={controlId}
                                      type="checkbox"
                                      checked={isChecked}
                                      disabled={isFieldDisabled}
                                      onChange={(e) => handleFieldChange(field.key, e.target.checked)}
                                      aria-label={field.label}
                                      aria-describedby={controlDescribedBy}
                                    />
                                    <span className="track" aria-hidden="true" />
                                  </label>
                                )}

                                {isNumber && (
                                  <input
                                    id={controlId}
                                    type="number"
                                    className="field"
                                    min={field.min}
                                    max={field.max}
                                    step={field.step}
                                    value={numVal}
                                    disabled={isFieldDisabled}
                                    aria-invalid={validatePipelineSettingField(field, numVal) ? "true" : undefined}
                                    onChange={(e) => {
                                      const raw = e.target.value;
                                      if (raw === "") {
                                        handleFieldChange(field.key, "");
                                        return;
                                      }
                                      const v = Number(raw);
                                      handleFieldChange(field.key, Number.isFinite(v) ? v : raw);
                                    }}
                                    aria-label={field.label}
                                    aria-describedby={controlDescribedBy}
                                  />
                                )}

                                {isSelect && (
                                  <select
                                    id={controlId}
                                    className="field"
                                    value={selectVal}
                                    disabled={isFieldDisabled}
                                    onChange={(e) => handleFieldChange(field.key, e.target.value)}
                                    aria-label={field.label}
                                    aria-describedby={controlDescribedBy}
                                  >
                                    {selectVal && !(field.options || []).some((option) => option.value === selectVal) && (
                                      <option value={selectVal}>{selectVal} (configured)</option>
                                    )}
                                    {(field.options || []).map((option) => (
                                      <option key={option.value} value={option.value}>
                                        {option.label}
                                      </option>
                                    ))}
                                  </select>
                                )}

                                {isReadonly && (
                                  <span
                                    className="mirror-value"
                                    id={controlId}
                                    role="textbox"
                                    aria-readonly="true"
                                    tabIndex={0}
                                    aria-labelledby={labelId}
                                    aria-describedby={descId}
                                  >
                                    {field.readonlyValue ?? draftValues[field.key] ?? field.defaultValue}
                                  </span>
                                )}
                              </div>
                            </div>
                          );
                        })}
                      </div>
                    </details>
                  );
                })}
              </div>
            </>
          )}
        </div>
      </div>

      <div className="dialog-footer pipeline-dialog-footer">
        <div>
          <Button
            variant="secondary"
            onClick={handleRestoreAllDefaults}
            disabled={loading || saving || Boolean(loadError)}
            aria-label="Restore Defaults for all pipeline settings"
          >
            Restore Defaults
          </Button>
        </div>
        <div style={{ display: "flex", gap: 10, alignItems: "center" }}>
          {dirtyCount > 0 && !loadError && (
            <span style={{ fontSize: 13, color: "var(--muted)" }} aria-live="polite">
              {dirtyCount} {dirtyCount === 1 ? "setting" : "settings"} changed
            </span>
          )}
          <Button
            variant="secondary"
            onClick={onClose}
            disabled={saving}
          >
            Cancel
          </Button>
          <Button
            variant="primary"
            onClick={handleSave}
            disabled={loading || saving || Boolean(loadError)}
          >
            {saving ? "Saving..." : "Save"}
          </Button>
        </div>
      </div>
    </dialog>
  );
};
