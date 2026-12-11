import React, { useState, useMemo } from "react";
import { Button, ErrorState, LoadingState } from "../../../components";
import { RunEventRecord } from "../../runs/types";

export interface EventConsoleProps {
  events: RunEventRecord[];
  isLive: boolean;
  onRefresh: () => void;
  runId?: string;
  onDownloadDebugBundle?: () => void;
  loading?: boolean;
  hasLoaded?: boolean;
  error?: string | null;
  refreshing?: boolean;
  onRetry?: () => void;
  hasMoreBefore?: boolean;
  loadingOlder?: boolean;
  olderError?: string | null;
  onLoadOlder?: () => void;
  totalCount?: number;
  pendingRecoveryCount?: number;
  integrityConflicts?: number;
  recoveringEvents?: boolean;
  onRecoverEvents?: () => void;
}

export const EventConsole: React.FC<EventConsoleProps> = ({
  events,
  isLive,
  onRefresh,
  runId = "",
  onDownloadDebugBundle,
  loading = false,
  hasLoaded = true,
  error = null,
  refreshing = false,
  onRetry,
  hasMoreBefore = false,
  loadingOlder = false,
  olderError = null,
  onLoadOlder,
  totalCount,
  pendingRecoveryCount = 0,
  integrityConflicts = 0,
  recoveringEvents = false,
  onRecoverEvents,
}) => {
  const [clearedEventIds, setClearedEventIds] = useState<Set<string>>(new Set());
  const [eventLevelFilter, setEventLevelFilter] = useState<string>("all");
  const [eventSearch, setEventSearch] = useState<string>("");
  const [expandedEventIds, setExpandedEventIds] = useState<Set<string>>(new Set());

  const isCleared = events.length > 0 && clearedEventIds.size > 0 && events.every((e) => clearedEventIds.has(e.event_id));

  const handleClearConsole = () => {
    if (isCleared) {
      setClearedEventIds(new Set());
    } else {
      setClearedEventIds(new Set(events.map((e) => e.event_id)));
    }
  };

  const handleToggleExpandEvent = (id: string) => {
    setExpandedEventIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const visibleEvents = useMemo(() => {
    return events.filter((e) => {
      if (clearedEventIds.has(e.event_id)) return false;
      if (eventLevelFilter !== "all" && (e.level || "info").toLowerCase() !== eventLevelFilter.toLowerCase()) return false;
      if (eventSearch.trim()) {
        const q = eventSearch.trim().toLowerCase();
        const text = `${e.operation} ${e.message} ${e.stage_id || ""}`.toLowerCase();
        if (!text.includes(q)) return false;
      }
      return true;
    });
  }, [events, clearedEventIds, eventLevelFilter, eventSearch]);

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
      <div className="console-toolbar">
        {isCleared ? (
          <p>Current view cleared. Backend evidence remains available.</p>
        ) : (
          <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
            {isLive && (
              <span
                style={{
                  fontSize: 11,
                  background: "var(--info-soft)",
                  color: "var(--info)",
                  padding: "2px 6px",
                  borderRadius: "var(--radius-pill)",
                  fontWeight: 600,
                }}
              >
                ● Live Streaming
              </span>
            )}
            <label htmlFor="eventLevelFilter" style={{ fontSize: 13, fontWeight: 600, color: "var(--text)" }}>
              Event level:
            </label>
            <select
              id="eventLevelFilter"
              value={eventLevelFilter}
              onChange={(e) => setEventLevelFilter(e.target.value)}
              className="field"
              style={{ fontSize: 12, padding: "4px 8px", width: "auto", minHeight: 32 }}
              aria-label="Filter events by level"
              title="Event level"
            >
              <option value="all">All event levels</option>
              <option value="info">Info</option>
              <option value="warning">Warning</option>
              <option value="error">Error</option>
            </select>

            <input
              type="search"
              placeholder="Search console..."
              value={eventSearch}
              onChange={(e) => setEventSearch(e.target.value)}
              className="field"
              style={{ fontSize: 12, padding: "4px 8px", width: 160, minHeight: 32 }}
              aria-label="Search console logs"
            />
          </div>
        )}

        <div className="console-actions">
          <Button
            size="compact"
            variant="secondary"
            onClick={handleClearConsole}
          >
            {isCleared ? "Show History" : "Clear View"}
          </Button>

          {onDownloadDebugBundle && (
            <Button
              size="compact"
              variant="secondary"
              onClick={onDownloadDebugBundle}
            >
              Download Debug Bundle
            </Button>
          )}

          <Button
            size="compact"
            variant="secondary"
            onClick={onRefresh}
            disabled={refreshing}
          >
            {refreshing ? "Refreshing..." : "Refresh Logs"}
          </Button>
        </div>
      </div>

      {pendingRecoveryCount > 0 && (
        <div
          className="notice warn"
          role="status"
          style={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 12,
            flexWrap: "wrap",
          }}
        >
          <span>
            {pendingRecoveryCount} event{pendingRecoveryCount === 1 ? "" : "s"} pending journal recovery.
          </span>
          {onRecoverEvents && (
            <Button
              size="compact"
              variant="secondary"
              onClick={onRecoverEvents}
              disabled={recoveringEvents}
            >
              {recoveringEvents ? "Recovering..." : "Recover Events"}
            </Button>
          )}
        </div>
      )}

      {integrityConflicts > 0 && (
        <div className="notice warn" role="status">
          {integrityConflicts} event integrity conflict{integrityConflicts === 1 ? "" : "s"} reported.
        </div>
      )}

      {error && (hasLoaded || events.length > 0) && (
        <div
          className="notice error"
          role="alert"
          style={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 12,
            flexWrap: "wrap",
          }}
        >
          <span>{error}</span>
          <Button
            size="compact"
            variant="secondary"
            onClick={onRetry || onRefresh}
            disabled={refreshing}
          >
            Retry
          </Button>
        </div>
      )}

      {olderError && (
        <div
          className="notice error"
          role="alert"
          style={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 12,
            flexWrap: "wrap",
          }}
        >
          <span>{olderError}</span>
          {onLoadOlder && (
            <Button
              size="compact"
              variant="secondary"
              onClick={onLoadOlder}
              disabled={loadingOlder}
            >
              Retry
            </Button>
          )}
        </div>
      )}

      {loading && !hasLoaded && events.length === 0 ? (
        <LoadingState message="Loading console events..." />
      ) : error && !hasLoaded && events.length === 0 ? (
        <ErrorState
          title="Failed to load console events"
          message={error}
          actionLabel="Retry"
          onRetry={onRetry || onRefresh}
          retrying={refreshing}
        />
      ) : (
        <div
          className="console-log"
          role="log"
          aria-live="polite"
          aria-label={`Console log for ${runId || "run"}`}
          tabIndex={0}
        >
          {hasMoreBefore && onLoadOlder && !isCleared && (
            <div
              style={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                gap: 8,
                paddingBottom: 8,
                marginBottom: 8,
                borderBottom: "1px solid var(--border-soft)",
                flexWrap: "wrap",
              }}
            >
              <Button
                size="compact"
                variant="secondary"
                onClick={onLoadOlder}
                disabled={loadingOlder}
              >
                {loadingOlder ? "Loading older events..." : "Load Older Events"}
              </Button>
              {typeof totalCount === "number" && (
                <span style={{ fontSize: 12, color: "var(--muted)" }}>
                  Showing {events.length} of {totalCount} events
                </span>
              )}
            </div>
          )}
          {visibleEvents.length === 0 ? (
            <div className="console-empty">
              {isCleared ? "Current view cleared. Backend evidence remains available." : "No console events in current view."}
            </div>
          ) : (
            visibleEvents.map((ev) => {
              const isExpanded = expandedEventIds.has(ev.event_id);
              return (
                <div key={ev.event_id} className="console-line">
                  <span className="console-time">
                    {ev.time || (ev as any).recorded_at ? new Date(ev.time || (ev as any).recorded_at).toLocaleTimeString() : "—"}
                  </span>
                  <span className="console-level" data-level={ev.level || "info"}>
                    {(ev.level || "info").toUpperCase()}
                  </span>
                  <span className="console-operation">
                    {ev.stage_id || ev.operation}
                  </span>
                  <span className="console-message">
                    {ev.message}
                    {ev.payload && Object.keys(ev.payload).length > 0 && (
                      <>
                        {" "}
                        <button
                          type="button"
                          onClick={() => handleToggleExpandEvent(ev.event_id)}
                          style={{
                            border: "none",
                            background: "transparent",
                            color: "var(--accent)",
                            cursor: "pointer",
                            fontSize: 11,
                            padding: 0,
                            textDecoration: "underline",
                          }}
                        >
                          {isExpanded ? "Hide data" : "Data"}
                        </button>
                      </>
                    )}
                    {isExpanded && ev.payload && (
                      <pre
                        style={{
                          margin: "4px 0 0 0",
                          padding: "6px 8px",
                          background: "#161b22",
                          border: "1px solid #30363d",
                          borderRadius: 4,
                          fontSize: 11,
                          color: "#c9d1d9",
                          overflowX: "auto",
                        }}
                      >
                        {JSON.stringify(ev.payload, null, 2)}
                      </pre>
                    )}
                  </span>
                </div>
              );
            })
          )}
        </div>
      )}
    </div>
  );
};
