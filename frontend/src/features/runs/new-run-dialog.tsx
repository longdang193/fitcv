import React, { useState, useEffect, useCallback, useRef } from "react";
import { Dialog, Button, Field, LoadingState } from "../../components";
import { fetchProfiles } from "../candidate-profile/api";
import { CandidateProfile } from "../candidate-profile/types";
import { RunSourceSelectionDialog } from "../scans/run-source-selection";
import { triggerRun, generateIdempotencyKey } from "./api";
import { ApiClientError, getApiErrorMessage } from "../../lib/api-client";

export const PROVIDER_SETTINGS_HREF = "/app/#/settings/api-providers";
const EMPTY_SCAN_IDS: string[] = [];

export type ProfileLoadStatus = "idle" | "loading" | "success" | "error";

export type RunLaunchErrorKind = "readiness" | "busy" | "uncertain_transport" | "rejected";

const READINESS_ERROR_CODES = new Set([
  "local_readiness_required",
  "local_readiness_unavailable",
]);

const BUSY_ERROR_CODES = new Set([
  "local_app_busy",
  "local_busy",
  "run_busy",
  "runs_busy",
  "executor_busy",
  "local_executor_busy",
  "worker_busy",
  "rejected_busy",
  "active_run_conflict",
  "concurrent_run_rejected",
  "idempotency_in_progress",
]);

const UNCERTAIN_TRANSPORT_ERROR_CODES = new Set([
  "unexpected_redirect",
  "invalid_response_format",
  "invalid_json_response",
  "run_enqueue_failed",
  "unconfirmed_run_acceptance",
]);

export function classifyRunLaunchError(err: unknown): {
  kind: RunLaunchErrorKind;
  message: string;
  code: string | null;
  action: string | null;
  showCheckRuns: boolean;
} {
  if (err instanceof ApiClientError) {
    if (READINESS_ERROR_CODES.has(err.code)) {
      return {
        kind: "readiness",
        message: err.message || "Local readiness is required before launching a run.",
        code: err.code,
        action: err.action || null,
        showCheckRuns: false,
      };
    }
    if (
      err.status === 429 ||
      BUSY_ERROR_CODES.has(err.code) ||
      (err.status === 409 && err.code === "http_409")
    ) {
      const detail = err.message?.trim();
      return {
        kind: "busy",
        message:
          "Another run is already active. Only one run is accepted at a time, so this launch was rejected (not queued)." +
          (detail ? ` (${detail})` : ""),
        code: err.code,
        action: err.action || null,
        showCheckRuns: true,
      };
    }
    if (err.status >= 500 || UNCERTAIN_TRANSPORT_ERROR_CODES.has(err.code)) {
      const detail = getApiErrorMessage(err, "Launch confirmation could not be verified.");
      return {
        kind: "uncertain_transport",
        message: `${detail} Check Runs to see whether the run started before making a deliberate retry.`,
        code: err.code,
        action: err.action || null,
        showCheckRuns: true,
      };
    }
    return {
      kind: "rejected",
      message: err.message || "Failed to trigger run.",
      code: err.code,
      action: err.action || null,
      showCheckRuns: false,
    };
  }

  const rawMessage =
    err instanceof Error && err.message
      ? err.message
      : "Launch outcome could not be confirmed due to a network or transport failure.";
  return {
    kind: "uncertain_transport",
    message: `${rawMessage}. Check Runs to see whether the run was accepted before making a deliberate retry.`,
    code: null,
    action: null,
    showCheckRuns: true,
  };
}

export function filterEligibleRunProfiles(profiles: CandidateProfile[]): CandidateProfile[] {
  return profiles.filter((profile) => profile?.capabilities?.use_for_run === true);
}

export interface RunErrorActionProps {
  code: string | null;
  action: string | null;
}

export const RunErrorAction: React.FC<RunErrorActionProps> = ({ code, action }) => {
  if (!READINESS_ERROR_CODES.has(code || "") && !action) {
    return null;
  }

  return (
    <a href={PROVIDER_SETTINGS_HREF}>
      {action || "Open provider settings"}
    </a>
  );
};

export interface NewRunDialogProps {
  open: boolean;
  onClose: () => void;
  onSuccess: (runId: string) => void;
  onCheckRuns?: () => void;
  initialScanIds?: string[];
}

export type SourceMode = "upload" | "scans" | "combined";

export const NewRunDialog: React.FC<NewRunDialogProps> = ({
  open,
  onClose,
  onSuccess,
  onCheckRuns,
  initialScanIds = EMPTY_SCAN_IDS,
}) => {
  // Profiles
  const [profiles, setProfiles] = useState<CandidateProfile[]>([]);
  const [profileLoadStatus, setProfileLoadStatus] = useState<ProfileLoadStatus>("idle");
  const [profilesError, setProfilesError] = useState<string | null>(null);
  const [selectedProfileId, setSelectedProfileId] = useState<string>("");
  const profilesRequestRef = useRef({ id: 0, controller: null as AbortController | null });
  const initialScanIdsRef = useRef<string[]>(initialScanIds);
  initialScanIdsRef.current = initialScanIds;
  const initialScanIdsKey = initialScanIds.join("\u0000");

  // Input source mode
  const [sourceMode, setSourceMode] = useState<SourceMode>("upload");

  // File upload state
  const [file, setFile] = useState<File | null>(null);

  // Scan outputs selection
  const [selectedScanIds, setSelectedScanIds] = useState<string[]>([]);
  const [isScanPickerOpen, setIsScanPickerOpen] = useState(false);

  // Run settings
  const [runName, setRunName] = useState("");

  // Form submission state
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [errorCode, setErrorCode] = useState<string | null>(null);
  const [errorAction, setErrorAction] = useState<string | null>(null);
  const [errorShowCheckRuns, setErrorShowCheckRuns] = useState(false);
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});
  const submitInFlightRef = useRef(false);
  const mountedRef = useRef(true);
  const openSessionRef = useRef(0);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const isCurrentRequest = (request: { id: number }, id: number) => request.id === id;

  const loadProfiles = useCallback(async () => {
    const request = profilesRequestRef.current;
    request.controller?.abort();
    const controller = new AbortController();
    const requestId = ++request.id;
    request.controller = controller;

    setProfileLoadStatus("loading");
    setProfilesError(null);

    try {
      const res = await fetchProfiles({
        view: "active",
        page: 1,
        page_size: 50,
        signal: controller.signal,
      });
      if (!isCurrentRequest(request, requestId) || controller.signal.aborted) {
        return;
      }

      const eligible = filterEligibleRunProfiles(res.data || []);
      setProfiles(eligible);
      setSelectedProfileId((prev) =>
        prev && eligible.some((profile) => profile.profile_id === prev)
          ? prev
          : (eligible[0]?.profile_id ?? "")
      );
      setProfileLoadStatus("success");
    } catch (err: unknown) {
      if (
        !isCurrentRequest(request, requestId) ||
        controller.signal.aborted ||
        (err as { name?: string })?.name === "AbortError"
      ) {
        return;
      }
      setProfiles([]);
      setSelectedProfileId("");
      setProfilesError(getApiErrorMessage(err, "Please try again."));
      setProfileLoadStatus("error");
    } finally {
      if (request.controller === controller) {
        request.controller = null;
      }
    }
  }, []);

  useEffect(() => {
    if (submitInFlightRef.current) return;
    openSessionRef.current += 1;
    if (!open) return;
    const scanIds = initialScanIdsRef.current;
    setError(null);
    setErrorCode(null);
    setErrorAction(null);
    setErrorShowCheckRuns(false);
    setFieldErrors({});
    setSubmitting(false);
    setFile(null);
    setSelectedScanIds([...scanIds]);
    setRunName("");
    setSourceMode(scanIds.length > 0 ? "scans" : "upload");
    setProfiles([]);
    setSelectedProfileId("");
    setProfilesError(null);
  }, [open, initialScanIdsKey]);

  useEffect(() => {
    if (!open) {
      profilesRequestRef.current.controller?.abort();
      profilesRequestRef.current.id += 1;
      profilesRequestRef.current.controller = null;
      setProfileLoadStatus("idle");
      setProfiles([]);
      setSelectedProfileId("");
      setProfilesError(null);
      return;
    }

    void loadProfiles();
    return () => {
      profilesRequestRef.current.controller?.abort();
      profilesRequestRef.current.id += 1;
      profilesRequestRef.current.controller = null;
    };
  }, [open, loadProfiles]);

  const handleFileChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const selected = e.target.files?.[0] || null;
    if (selected) {
      const ext = selected.name.substring(selected.name.lastIndexOf(".")).toLowerCase();
      if (ext !== ".json" && ext !== ".jsonl") {
        setFieldErrors((prev) => ({
          ...prev,
          jobs_file: "Only .json and .jsonl files are supported.",
        }));
        setFile(null);
        return;
      }
      if (selected.size > 50 * 1024 * 1024) {
        setFieldErrors((prev) => ({
          ...prev,
          jobs_file: "File size must not exceed 50 MB.",
        }));
        setFile(null);
        return;
      }
      setFieldErrors((prev) => {
        const next = { ...prev };
        delete next.jobs_file;
        return next;
      });
      setFile(selected);
      if (!runName) {
        const stem = selected.name.replace(/\.[^/.]+$/, "");
        setRunName(stem.slice(0, 120));
      }
    } else {
      setFile(null);
    }
  };

  const handleClose = () => {
    if (!submitInFlightRef.current) {
      onClose();
    }
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (submitInFlightRef.current) {
      return;
    }
    setError(null);
    setErrorCode(null);
    setErrorAction(null);
    setErrorShowCheckRuns(false);
    const errors: Record<string, string> = {};

    if (profileLoadStatus !== "success" || !selectedProfileId) {
      errors.profile_id = "An active Candidate Profile is required.";
    }

    if (sourceMode === "upload") {
      if (!file) {
        errors.jobs_file = "A jobs file (.json or .jsonl) is required.";
      }
    } else if (sourceMode === "scans") {
      if (selectedScanIds.length === 0) {
        errors.scan_ids = "Select at least one eligible Scan output.";
      }
    } else if (sourceMode === "combined") {
      if (!file && selectedScanIds.length === 0) {
        errors.jobs_file = "Provide an uploaded file or select at least one Scan.";
      }
    }

    if (runName && runName.length > 120) {
      errors.run_name = "Run name must be 120 characters or fewer.";
    }

    if (Object.keys(errors).length > 0) {
      setFieldErrors(errors);
      return;
    }

    const session = openSessionRef.current;
    submitInFlightRef.current = true;
    setSubmitting(true);
    try {
      const formData = new FormData();
      formData.append("profile_id", selectedProfileId);
      if (file && (sourceMode === "upload" || sourceMode === "combined")) {
        formData.append("jobs_file", file);
      }
      if (
        selectedScanIds.length > 0 &&
        (sourceMode === "scans" || sourceMode === "combined")
      ) {
        selectedScanIds.forEach((id) => {
          formData.append("scan_ids", id);
        });
      }
      if (runName.trim()) {
        formData.append("run_name", runName.trim());
      }
      formData.append("triggered_by", "admin");

      const idempotencyKey = generateIdempotencyKey();
      const res = await triggerRun(formData, idempotencyKey);
      if (!mountedRef.current || session !== openSessionRef.current) {
        return;
      }
      submitInFlightRef.current = false;
      setSubmitting(false);
      onSuccess(res.run_id);
      onClose();
    } catch (err: unknown) {
      if (!mountedRef.current || session !== openSessionRef.current) {
        return;
      }
      if (err instanceof ApiClientError && err.fieldErrors) {
        const mapped: Record<string, string> = {};
        err.fieldErrors.forEach((fe) => {
          mapped[fe.field] = fe.message;
        });
        setFieldErrors(mapped);
      }
      const classified = classifyRunLaunchError(err);
      setError(classified.message);
      setErrorCode(classified.code);
      setErrorAction(classified.action);
      setErrorShowCheckRuns(classified.showCheckRuns);
    } finally {
      submitInFlightRef.current = false;
      if (mountedRef.current && session === openSessionRef.current) {
        setSubmitting(false);
      }
    }
  };

  const selectedProfile = profiles.find((p) => p.profile_id === selectedProfileId) || null;
  const profileSummary = selectedProfile
    ? `${selectedProfile.profile_name || selectedProfile.display_name || selectedProfile.profile_id} (Rev ${selectedProfile.revision})`
    : "an active Candidate Profile";
  const jobInputSummary =
    sourceMode === "upload"
      ? file
        ? `uploaded file ${file.name}`
        : "an uploaded .json or .jsonl jobs file"
      : sourceMode === "scans"
      ? selectedScanIds.length > 0
        ? `${selectedScanIds.length} selected scan${selectedScanIds.length === 1 ? "" : "s"}`
        : "selected Scan outputs"
      : `${file ? `uploaded file ${file.name}` : "uploaded file (optional)"} and ${selectedScanIds.length} selected scan${selectedScanIds.length === 1 ? "" : "s"}`;

  return (
    <>
      <Dialog
        open={open}
        onClose={handleClose}
        title="Trigger New Run"
        description="Configure and launch a pipeline run with an active Candidate Profile and job sources."
        className="new-run-dialog"
        footer={
          <div style={{ display: "flex", justifyContent: "flex-end", gap: 8, width: "100%" }}>
            <Button variant="secondary" onClick={handleClose} disabled={submitting}>
              Cancel
            </Button>
            <Button
              variant="primary"
              onClick={handleSubmit}
              disabled={submitting || profileLoadStatus !== "success" || profiles.length === 0}
            >
              {submitting ? "Triggering..." : "Launch Run"}
            </Button>
          </div>
        }
      >
        <form onSubmit={handleSubmit} style={{ display: "flex", flexDirection: "column", gap: 16 }}>
          {error && (
            <div className="notice error" role="alert">
              <div>{error}</div>
              {(READINESS_ERROR_CODES.has(errorCode || "") || (!errorShowCheckRuns && errorAction) || errorShowCheckRuns) && (
                <div style={{ marginTop: 6, display: "flex", gap: 12, flexWrap: "wrap", alignItems: "center" }}>
                  {(READINESS_ERROR_CODES.has(errorCode || "") || (!errorShowCheckRuns && errorAction)) && (
                    <RunErrorAction code={errorCode} action={errorAction} />
                  )}
                  {errorShowCheckRuns && (
                    <a
                      href="#/runs"
                      onClick={() => {
                        onCheckRuns?.();
                        onClose();
                      }}
                    >
                      Check Runs
                    </a>
                  )}
                </div>
              )}
            </div>
          )}

          <div
            className="notice info new-run-guidance"
            role="note"
            data-testid="run-launch-guidance"
          >
            <div className="new-run-guidance-item">
              <strong>Execution policy:</strong> Only one run is accepted at a time. Launching while another run is active is rejected immediately, not queued.
            </div>
            <div className="new-run-guidance-item">
              <strong>Selected inputs &amp; processing time:</strong> This run evaluates {jobInputSummary} against {profileSummary}. Inputs are snapshotted at launch, and processing time scales with job count, pipeline stages, and AI model calls.
            </div>
          </div>

          {profileLoadStatus === "idle" || profileLoadStatus === "loading" ? (
            <LoadingState message="Loading candidate profiles..." />
          ) : profileLoadStatus === "error" ? (
            <div className="notice error" role="alert" data-testid="profile-load-error">
              <div
                style={{
                  display: "flex",
                  justifyContent: "space-between",
                  alignItems: "center",
                  gap: 12,
                  width: "100%",
                  flexWrap: "wrap",
                }}
              >
                <div>
                  <strong>Failed to load Candidate Profiles.</strong>{" "}
                  {profilesError && <span>{profilesError}</span>}
                </div>
                <Button
                  type="button"
                  size="compact"
                  variant="secondary"
                  onClick={() => void loadProfiles()}
                  disabled={submitting}
                >
                  Retry
                </Button>
              </div>
            </div>
          ) : profiles.length === 0 ? (
            <div className="notice warn" role="status" data-testid="profile-empty-warning">
              No active, confirmed Candidate Profiles found. Please create and confirm a Candidate Profile before launching a Run.
            </div>
          ) : (
            <div className="field-group">
              <label htmlFor="run-profile-select" className="field-label">
                Candidate Profile <span className="required-mark">*</span>
              </label>
              <select
                id="run-profile-select"
                className="field-input"
                value={selectedProfileId}
                onChange={(e) => setSelectedProfileId(e.target.value)}
                disabled={submitting}
                style={{ width: "100%", padding: "8px 12px" }}
              >
                {profiles.map((p) => (
                  <option key={p.profile_id} value={p.profile_id}>
                    {p.profile_name || p.display_name || p.profile_id} (Rev {p.revision}) — {p.lifecycle}
                  </option>
                ))}
              </select>
              {fieldErrors.profile_id && (
                <span className="field-error">{fieldErrors.profile_id}</span>
              )}
            </div>
          )}

          <div className="field-group">
            <label className="field-label">Job Input Source</label>
            <div className="run-source-options">
              <label className="run-source-option">
                <input
                  type="radio"
                  name="sourceMode"
                  value="upload"
                  checked={sourceMode === "upload"}
                  onChange={() => setSourceMode("upload")}
                  disabled={submitting}
                />
                <span>File Upload</span>
              </label>
              <label className="run-source-option">
                <input
                  type="radio"
                  name="sourceMode"
                  value="scans"
                  checked={sourceMode === "scans"}
                  onChange={() => setSourceMode("scans")}
                  disabled={submitting}
                />
                <span>Scan Outputs</span>
              </label>
              <label className="run-source-option">
                <input
                  type="radio"
                  name="sourceMode"
                  value="combined"
                  checked={sourceMode === "combined"}
                  onChange={() => setSourceMode("combined")}
                  disabled={submitting}
                />
                <span>Combined (File + Scans)</span>
              </label>
            </div>
          </div>

          {(sourceMode === "upload" || sourceMode === "combined") && (
            <div className="field-group">
              <label htmlFor="run-jobs-file" className="field-label">
                Jobs File (.json or .jsonl) {sourceMode === "upload" && <span className="required-mark">*</span>}
              </label>
              <input
                id="run-jobs-file"
                type="file"
                accept=".json,.jsonl,application/json"
                onChange={handleFileChange}
                disabled={submitting}
                className="field-input"
                style={{ width: "100%" }}
              />
              <span className="field-hint">
                Non-empty UTF-8 JSON array or JSONL file up to 50 MB.
              </span>
              {fieldErrors.jobs_file && (
                <span className="field-error">{fieldErrors.jobs_file}</span>
              )}
            </div>
          )}

          {(sourceMode === "scans" || sourceMode === "combined") && (
            <div className="field-group">
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 6 }}>
                <label className="field-label" style={{ margin: 0 }}>
                  Selected Scans ({selectedScanIds.length}) {sourceMode === "scans" && <span className="required-mark">*</span>}
                </label>
                <Button
                  type="button"
                  size="compact"
                  variant="secondary"
                  onClick={() => setIsScanPickerOpen(true)}
                  disabled={submitting}
                >
                  {selectedScanIds.length > 0 ? "Edit Selected Scans" : "Choose Scans"}
                </Button>
              </div>
              {selectedScanIds.length > 0 ? (
                <div
                  style={{
                    padding: "8px 12px",
                    background: "var(--surface-2)",
                    borderRadius: "var(--radius-sm)",
                    fontSize: 13,
                    display: "flex",
                    flexWrap: "wrap",
                    gap: 6,
                  }}
                >
                  {selectedScanIds.map((id) => (
                    <span
                      key={id}
                      style={{
                        background: "var(--surface)",
                        border: "1px solid var(--border)",
                        borderRadius: "var(--radius-sm)",
                        padding: "2px 8px",
                        display: "inline-flex",
                        alignItems: "center",
                        gap: 6,
                      }}
                    >
                      {id}
                      <button
                        type="button"
                        onClick={() =>
                          setSelectedScanIds((prev) => prev.filter((item) => item !== id))
                        }
                        style={{
                          border: "none",
                          background: "transparent",
                          cursor: "pointer",
                          padding: 0,
                          fontSize: 14,
                          lineHeight: 1,
                          color: "var(--muted)",
                        }}
                        aria-label={`Remove scan ${id}`}
                      >
                        ×
                      </button>
                    </span>
                  ))}
                </div>
              ) : (
                <span className="field-hint">
                  No Scans selected. Choose one or more succeeded Scans with usable outputs.
                </span>
              )}
              {fieldErrors.scan_ids && (
                <span className="field-error">{fieldErrors.scan_ids}</span>
              )}
            </div>
          )}

          <Field
            label="Run Name"
            placeholder="Defaults to input source name"
            value={runName}
            onChange={(e) => setRunName(e.target.value)}
            disabled={submitting}
            error={fieldErrors.run_name}
            hint="Optional. 120 characters maximum."
          />

        </form>
      </Dialog>

      <RunSourceSelectionDialog
        open={isScanPickerOpen}
        onClose={() => setIsScanPickerOpen(false)}
        selectedScanIds={selectedScanIds}
        onApply={(ids) => setSelectedScanIds(ids)}
      />
    </>
  );
};
