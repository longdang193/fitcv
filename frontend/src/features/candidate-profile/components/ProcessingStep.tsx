import React, { useEffect, useState, useRef, useCallback } from "react";
import { Button, LoadingState, ErrorState, LiveStatus } from "../../../components";
import { fetchCreationAttempt, retryAttempt } from "../api";
import { CreationAttempt } from "../types";

export interface CandidateProfileFailurePresentation {
  title: string;
  message: string;
  requiresProviderSetup: boolean;
}

export function getCandidateProfileFailurePresentation(
  failure?: CreationAttempt["failure"]
): CandidateProfileFailurePresentation {
  if (failure?.code === "candidate_profile_llm_unavailable") {
    return {
      title: "Provider setup required",
      message:
        "Candidate Profile cannot regenerate AI-assisted fields because its LLM route is unavailable. Open Provider Settings, verify a provider connection, add a validated model, set Default Route, then return and retry processing.",
      requiresProviderSetup: true,
    };
  }

  return {
    title: "Processing Failed",
    message: failure?.message || "Processing failed.",
    requiresProviderSetup: false,
  };
}

export function isCandidateProfileAttemptTerminal(
  attempt: CreationAttempt,
  targetStage?: string
): boolean {
  return (
    attempt.creation_status === "failed" ||
    attempt.creation_status === "succeeded" ||
    attempt.creation_status === "base_review" ||
    attempt.creation_status === "derived_review" ||
    attempt.creation_status === "ready_to_confirm" ||
    attempt.creation_status === "confirmed" ||
    attempt.next_action === "view_profile" ||
    attempt.next_action === "review_baseline" ||
    attempt.next_action === "review_derived" ||
    attempt.next_action === "confirm" ||
    (targetStage !== undefined && attempt.next_action === targetStage)
  );
}

export interface ProcessingStepProps {
  attemptId: string;
  targetStage?: "review_baseline" | "review_derived" | "confirm" | string;
  onReady: (attempt: CreationAttempt) => void;
  onCancel: () => void;
}

export const ProcessingStep: React.FC<ProcessingStepProps> = ({
  attemptId,
  targetStage,
  onReady,
  onCancel,
}) => {
  const [attempt, setAttempt] = useState<CreationAttempt | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [statusFetchError, setStatusFetchError] = useState<string | null>(null);
  const [isRetrying, setIsRetrying] = useState(false);
  const [statusMessage, setStatusMessage] = useState("Processing candidate document...");
  const pollTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const lifecycleRef = useRef({ generation: 0, controller: null as AbortController | null });
  const statusRetryCountRef = useRef(0);

  const isTerminalOrReady = useCallback(
    (data: CreationAttempt) => isCandidateProfileAttemptTerminal(data, targetStage),
    [targetStage]
  );

  const scheduleNextPoll = useCallback((generation: number, delayMs = 1000) => {
    if (lifecycleRef.current.generation !== generation) return;
    if (pollTimerRef.current) {
      clearTimeout(pollTimerRef.current);
    }
    pollTimerRef.current = setTimeout(async () => {
      if (lifecycleRef.current.generation !== generation) return;
      try {
        const data = await fetchCreationAttempt(attemptId, lifecycleRef.current.controller?.signal);
        if (lifecycleRef.current.generation !== generation) return;
        statusRetryCountRef.current = 0;
        setStatusFetchError(null);
        setAttempt(data);

        if (data.creation_status === "failed") {
          setError(data.failure?.message || "Processing failed.");
          setStatusMessage("Candidate profile processing failed.");
          return;
        }

        if (isTerminalOrReady(data)) {
          setStatusMessage("Ready for review!");
          onReady(data);
          return;
        }

        setStatusMessage(
          data.creation_status === "base_mapping" || data.creation_status === "extracting_base"
            ? "Extracting baseline document structure and locators..."
            : data.creation_status === "derived_claims" || data.creation_status === "deriving"
            ? "Inferring derived claims and evidence references..."
            : "Processing candidate document..."
        );

        const nextDelay =
          typeof data.poll_after_ms === "number" && data.poll_after_ms > 0
            ? data.poll_after_ms
            : 1000;
        scheduleNextPoll(generation, nextDelay);
      } catch (err: any) {
        if (lifecycleRef.current.generation !== generation || err?.name === "AbortError") return;
        statusRetryCountRef.current += 1;
        setStatusFetchError(err.message || "Failed to check processing status.");
        scheduleNextPoll(generation, Math.min(5000, 1000 * statusRetryCountRef.current));
      }
    }, delayMs);
  }, [attemptId, onReady, isTerminalOrReady]);

  useEffect(() => {
    lifecycleRef.current.controller?.abort();
    const generation = ++lifecycleRef.current.generation;
    const controller = new AbortController();
    lifecycleRef.current.controller = controller;
    setError(null);
    setStatusFetchError(null);
    setIsRetrying(false);
    statusRetryCountRef.current = 0;
    setStatusMessage("Processing candidate document...");

    async function initialPoll() {
      try {
        const data = await fetchCreationAttempt(attemptId, controller.signal);
        if (lifecycleRef.current.generation !== generation) return;
        statusRetryCountRef.current = 0;
        setStatusFetchError(null);
        setAttempt(data);

        if (data.creation_status === "failed") {
          setError(data.failure?.message || "Processing failed.");
          setStatusMessage("Candidate profile processing failed.");
          return;
        }

        if (isTerminalOrReady(data)) {
          setStatusMessage("Ready for review!");
          onReady(data);
          return;
        }

        setStatusMessage(
          data.creation_status === "base_mapping" || data.creation_status === "extracting_base"
            ? "Extracting baseline document structure and locators..."
            : data.creation_status === "derived_claims" || data.creation_status === "deriving"
            ? "Inferring derived claims and evidence references..."
            : "Processing candidate document..."
        );

        const nextDelay =
          typeof data.poll_after_ms === "number" && data.poll_after_ms > 0
            ? data.poll_after_ms
            : 1000;
        scheduleNextPoll(generation, nextDelay);
      } catch (err: any) {
        if (lifecycleRef.current.generation !== generation || err?.name === "AbortError") return;
        statusRetryCountRef.current += 1;
        setStatusFetchError(err.message || "Failed to check processing status.");
        scheduleNextPoll(generation, Math.min(5000, 1000 * statusRetryCountRef.current));
      }
    }

    initialPoll();

    return () => {
      lifecycleRef.current.generation += 1;
      controller.abort();
      if (pollTimerRef.current) {
        clearTimeout(pollTimerRef.current);
      }
    };
  }, [attemptId, scheduleNextPoll, onReady, isTerminalOrReady]);

  const handleRetry = async () => {
    if (!attempt) return;
    const generation = lifecycleRef.current.generation;
    setIsRetrying(true);
    setError(null);
    setStatusMessage("Retrying processing...");

    try {
      const res = await retryAttempt(attempt.attempt_id, attempt.revision);
      if (lifecycleRef.current.generation !== generation) return;
      setAttempt(res);
      setIsRetrying(false);

      if (res.creation_status === "failed") {
        setError(res.failure?.message || "Processing failed.");
        setStatusMessage("Candidate profile processing failed.");
        return;
      }

      if (isTerminalOrReady(res)) {
        setStatusMessage("Ready for review!");
        onReady(res);
        return;
      }

      setStatusMessage("Processing candidate document...");
      const nextDelay =
        typeof res.poll_after_ms === "number" && res.poll_after_ms > 0
          ? res.poll_after_ms
          : 1000;
      scheduleNextPoll(generation, nextDelay);
    } catch (err: any) {
      if (lifecycleRef.current.generation !== generation) return;
      setError(err.message || "Failed to retry processing.");
      setIsRetrying(false);
    }
  };

  const failurePresentation = getCandidateProfileFailurePresentation(attempt?.failure);

  return (
    <div className="table-card" style={{ padding: 48, textAlign: "center" }}>
      {!error ? (
        <div style={{ display: "flex", flexDirection: "column", alignItems: "center", gap: 16 }}>
          {statusFetchError && (
            <div className="notice error" role="status" style={{ width: "100%", maxWidth: 460 }}>
              Status refresh failed: {statusFetchError}. Retrying automatically.
            </div>
          )}
          <LoadingState message={statusMessage} />
          <p style={{ margin: 0, color: "var(--muted)", fontSize: 13, maxWidth: 460 }}>
            Deterministic document ingestion in progress. Source blocks are being registered and locators mapped.
          </p>
          <Button variant="secondary" onClick={onCancel} style={{ marginTop: 8 }}>
            Exit to Candidate Profiles
          </Button>
        </div>
      ) : (
        <div style={{ display: "flex", flexDirection: "column", alignItems: "center", gap: 16 }}>
          <ErrorState
            title={failurePresentation.title}
            message={failurePresentation.requiresProviderSetup ? failurePresentation.message : error}
            actionLabel={attempt ? (isRetrying ? "Retrying..." : "Retry Processing") : "Start New Upload"}
            onRetry={attempt ? handleRetry : onCancel}
          />
          {failurePresentation.requiresProviderSetup && (
            <a
              href="#/settings/api-providers"
              className="btn btn-primary"
              style={{ textDecoration: "none" }}
            >
              Open Provider Settings
            </a>
          )}
          <LiveStatus message={`Error: ${error}`} level="assertive" />
          <Button variant="secondary" onClick={onCancel}>
            Return to Candidate Profiles
          </Button>
        </div>
      )}
    </div>
  );
};
