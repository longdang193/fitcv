import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { apiClient, ApiClientError, getApiErrorMessage } from "../lib/api-client";
import { buildRunsErrorDiagnostics, fetchRuns } from "../features/runs/api";

describe("api-client", () => {
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    vi.restoreAllMocks();
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
  });

  it("handles successful JSON requests with same-origin credentials", async () => {
    const mockData = { ready: true, mode: "local" };
    globalThis.fetch = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      headers: new Headers({
        "content-type": "application/json",
        ETag: 'W/"123"',
      }),
      json: async () => mockData,
    });

    const response = await apiClient.get<typeof mockData>("/healthz", {
      idempotencyKey: "idem-1",
      ifMatch: 'W/"123"',
    });

    expect(response.status).toBe(200);
    expect(response.data).toEqual(mockData);
    expect(response.etag).toBe('W/"123"');

    const [calledPath, calledInit] = (globalThis.fetch as any).mock.calls[0];
    expect(calledPath).toBe("/healthz");
    expect(calledInit.credentials).toBe("same-origin");
    expect(calledInit.headers["Idempotency-Key"]).toBe("idem-1");
    expect(calledInit.headers["If-Match"]).toBe('W/"123"');
  });

  it("parses standard ApiError envelopes on failure", async () => {
    const errorPayload = {
      error: {
        code: "candidate_profile_not_found",
        message: "Profile was not found",
        action: "Create a new candidate profile",
        field_errors: [{ field: "profile_id", code: "not_found", message: "Missing" }],
      },
    };

    globalThis.fetch = vi.fn().mockResolvedValue({
      ok: false,
      status: 404,
      statusText: "Not Found",
      headers: new Headers({ "content-type": "application/json" }),
      json: async () => errorPayload,
    });

    await expect(apiClient.get("/candidate-profiles/missing")).rejects.toSatisfy(
      (err: any) => {
        expect(err).toBeInstanceOf(ApiClientError);
        expect(err.status).toBe(404);
        expect(err.code).toBe("candidate_profile_not_found");
        expect(err.message).toBe("Profile was not found");
        expect(err.action).toBe("Create a new candidate profile");
        expect(err.fieldErrors).toHaveLength(1);
        return true;
      }
    );
  });

  it("keeps malformed API error codes from breaking Runs HTTP diagnostics", async () => {
    globalThis.fetch = vi.fn().mockResolvedValue({
      ok: false,
      status: 500,
      statusText: "Internal Server Error",
      headers: new Headers({ "content-type": "application/json" }),
      json: async () => ({ error: { code: { secret: "private" }, message: "Run list failed." } }),
    });

    let caught: unknown;
    try {
      await fetchRuns();
    } catch (error) {
      caught = error;
    }

    expect(caught).toBeInstanceOf(ApiClientError);
    expect(buildRunsErrorDiagnostics(caught)).toEqual(expect.objectContaining({
      kind: "http_error",
      status: 500,
      path: "/runs",
    }));
    expect(buildRunsErrorDiagnostics(caught)).not.toHaveProperty("code");
  });

  it("keeps HTTP status authoritative when an error uses a reserved response code", async () => {
    globalThis.fetch = vi.fn().mockResolvedValue({
      ok: false,
      status: 503,
      statusText: "Service Unavailable",
      headers: new Headers({ "content-type": "application/json" }),
      json: async () => ({ error: { code: "invalid_response_format", message: "Service unavailable." } }),
    });

    let caught: unknown;
    try {
      await fetchRuns();
    } catch (error) {
      caught = error;
    }

    expect(caught).toBeInstanceOf(ApiClientError);
    expect(buildRunsErrorDiagnostics(caught)).toMatchObject({
      kind: "http_error",
      status: 503,
      code: "invalid_response_format",
      path: "/runs",
    });
  });

  it("handles 204 No Content gracefully", async () => {
    globalThis.fetch = vi.fn().mockResolvedValue({
      ok: true,
      status: 204,
      headers: new Headers(),
    });

    const response = await apiClient.delete("/bookmarks/item-1");
    expect(response.status).toBe(204);
    expect(response.data).toBeNull();
  });

  it("preserves canonical retryable errors", async () => {
    globalThis.fetch = vi.fn().mockResolvedValue({
      ok: false,
      status: 409,
      statusText: "Conflict",
      headers: new Headers({ "content-type": "application/json" }),
      json: async () => ({
        error: {
          code: "cv_preview_pending",
          message: "CV preview is not ready.",
          retryable: true,
        },
      }),
    });

    await expect(apiClient.get("/cv-versions/pending/preview")).rejects.toMatchObject({
      code: "cv_preview_pending",
      retryable: true,
    });
  });

  it("normalizes canonical error message and action for notices", () => {
    expect(
      getApiErrorMessage(
        new ApiClientError(409, "revision_conflict", "Settings changed.", "Reload and retry."),
        "Fallback"
      )
    ).toBe("Settings changed. Reload and retry.");
    expect(getApiErrorMessage(new Error("Network failed"), "Fallback")).toBe("Network failed");
    expect(getApiErrorMessage({}, "Fallback")).toBe("Fallback");
  });

  it("rejects redirected HTML and non-JSON responses when JSON is expected", async () => {
    globalThis.fetch = vi.fn().mockResolvedValueOnce({
      ok: true,
      status: 200,
      redirected: true,
      headers: new Headers({ "content-type": "text/html; charset=utf-8" }),
      text: async () => "<!doctype html><html><body>Onboarding</body></html>",
    });

    await expect(apiClient.get("/runs/run-1")).rejects.toMatchObject({
      name: "ApiClientError",
      code: "unexpected_redirect",
    });

    globalThis.fetch = vi.fn().mockResolvedValueOnce({
      ok: true,
      status: 200,
      redirected: false,
      headers: new Headers({ "content-type": "text/plain" }),
      text: async () => "plain text",
    });

    await expect(apiClient.get("/runs/run-1")).rejects.toMatchObject({
      name: "ApiClientError",
      code: "invalid_response_format",
    });

    globalThis.fetch = vi.fn().mockResolvedValueOnce({
      ok: true,
      status: 200,
      headers: new Headers({ "content-type": "application/json" }),
      json: async () => {
        throw new SyntaxError("Unexpected token <");
      },
    });

    await expect(apiClient.get("/runs/run-1")).rejects.toMatchObject({
      name: "ApiClientError",
      code: "invalid_json_response",
    });
  });

  it("preserves body-read aborts and transport failures", async () => {
    const abort = new DOMException("The operation was aborted.", "AbortError");
    const bodyAbortFetch = vi.fn().mockResolvedValueOnce({
      ok: true,
      status: 200,
      headers: new Headers({ "content-type": "application/json" }),
      json: async () => { throw abort; },
    });
    globalThis.fetch = bodyAbortFetch;

    await expect(apiClient.get("/runs/run-1")).rejects.toBe(abort);
    expect(bodyAbortFetch).toHaveBeenCalledTimes(1);

    const transportFailure = new TypeError("Failed to fetch");
    const bodyFailureFetch = vi.fn().mockResolvedValueOnce({
      ok: true,
      status: 200,
      headers: new Headers({ "content-type": "application/json" }),
      json: async () => { throw transportFailure; },
    });
    globalThis.fetch = bodyFailureFetch;

    await expect(apiClient.get("/runs/run-1")).rejects.toBe(transportFailure);
    expect(bodyFailureFetch).toHaveBeenCalledTimes(1);

    const requestFailureFetch = vi.fn().mockRejectedValueOnce(transportFailure);
    globalThis.fetch = requestFailureFetch;
    await expect(apiClient.get("/runs/run-1")).rejects.toBe(transportFailure);
    expect(requestFailureFetch).toHaveBeenCalledTimes(1);
  });

  it("sends and retains a safe request ID when fetch is rejected", async () => {
    const failure = new TypeError("Failed to fetch");
    const requestFetch = vi.fn().mockRejectedValueOnce(failure);
    globalThis.fetch = requestFetch;

    await expect(apiClient.get("/runs")).rejects.toBe(failure);

    const requestOptions = requestFetch.mock.calls[0][1] as RequestInit;
    const headers = requestOptions.headers as Record<string, string>;
    const requestId = headers["X-Request-ID"];
    expect(requestId).toMatch(/^[a-f0-9]{32}$/);
    expect(failure).toHaveProperty("requestId", requestId);
  });
});
