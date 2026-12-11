/**
 * FitCV API Client
 * Same-origin credentials, CSRF protection, standard error envelopes, CAS/ETag support,
 * safe text previews and file downloads.
 */

export interface FieldError {
  field: string;
  code: string;
  message: string;
}

export interface ApiErrorPayload {
  error: {
    code: string;
    message: string;
    details?: unknown;
    field_errors?: FieldError[];
    action?: string;
    retryable?: boolean;
  };
}

export type ApiErrorKind = "http_error" | "network_error" | "response_error" | "client_error";

export interface ApiErrorDiagnostics {
  kind: ApiErrorKind;
  method: string;
  path: string;
  occurredAt: string;
  status?: number;
  code?: string;
}

export function sanitizeRequestPath(path: string): string {
  const withoutHash = path.trim().split("#", 1)[0] ?? "";
  const withoutQuery = withoutHash.split("?", 1)[0] ?? "";
  let pathname = withoutQuery;
  if (/^https?:\/\//i.test(withoutQuery)) {
    try {
      pathname = new URL(withoutQuery).pathname;
    } catch {
      return "/";
    }
  }
  return (pathname || "/").replace(
    /(^|\/)[0-9a-f]{8}-[0-9a-f-]{27,}(?=\/|$)/gi,
    "$1[id]"
  );
}

export class ApiClientError extends Error {
  public readonly status: number;
  public readonly code: string;
  public readonly action?: string;
  public readonly fieldErrors?: FieldError[];
  public readonly details?: unknown;
  public readonly retryable?: boolean;
  public readonly path?: string;
  public readonly method?: string;
  public readonly occurredAt?: string;

  constructor(
    status: number,
    code: string,
    message: string,
    action?: string,
    fieldErrors?: FieldError[],
    details?: unknown,
    retryable?: boolean,
    path?: string,
    method?: string,
    occurredAt?: string
  ) {
    super(message);
    this.name = "ApiClientError";
    this.status = status;
    this.code = code;
    this.action = action;
    this.fieldErrors = fieldErrors;
    this.details = details;
    this.retryable = retryable ?? (
      details && typeof details === "object" && "retryable" in details && typeof (details as { retryable?: unknown }).retryable === "boolean"
        ? (details as { retryable: boolean }).retryable
        : undefined
    );
    this.path = path ? sanitizeRequestPath(path) : undefined;
    this.method = method?.toUpperCase();
    this.occurredAt = occurredAt;
  }
}

const NETWORK_ERROR_PATTERN =
  /failed to fetch|networkerror|network request failed|load failed|fetch failed|econnrefused|econnreset|err_connection|proxy/i;

function isNetworkFetchError(error: unknown): boolean {
  return error instanceof Error && NETWORK_ERROR_PATTERN.test(error.message);
}

export function buildApiErrorDiagnostics(
  error: unknown,
  fallback: { method: string; path: string },
  occurredAt = new Date().toISOString()
): ApiErrorDiagnostics {
  const apiError = error instanceof ApiClientError ? error : undefined;
  const path = sanitizeRequestPath(apiError?.path || fallback.path);
  const method = (apiError?.method || fallback.method || "GET").toUpperCase();
  const timestamp = apiError?.occurredAt || occurredAt;

  if (apiError && apiError.status >= 400) {
    return {
      kind: "http_error",
      method,
      path,
      occurredAt: timestamp,
      status: apiError.status,
      ...(apiError.code.trim() ? { code: apiError.code.trim() } : {}),
    };
  }
  if (isNetworkFetchError(error)) {
    return { kind: "network_error", method, path, occurredAt: timestamp };
  }
  return {
    kind: apiError ? "response_error" : "client_error",
    method,
    path,
    occurredAt: timestamp,
    ...(apiError && Number.isFinite(apiError.status) ? { status: apiError.status } : {}),
    ...(apiError?.code.trim() ? { code: apiError.code.trim() } : {}),
  };
}

export function getApiErrorMessage(error: unknown, fallback: string): string {
  if (error instanceof ApiClientError) {
    const message = error.message?.trim();
    const action = error.action?.trim();
    if (message && action) {
      const punctuatedMessage = /[.!?]$/.test(message) ? message : `${message}.`;
      return `${punctuatedMessage} ${action}`;
    }
    return message || action || fallback;
  }
  if (error instanceof Error && error.message) return error.message;
  return fallback;
}

export interface RequestOptions extends Omit<RequestInit, "body"> {
  body?: unknown;
  idempotencyKey?: string;
  ifMatch?: string;
  ifNoneMatch?: string;
  filenameTransform?: (resolvedFilename: string) => string;
  headers?: Record<string, string>;
}

export function generateIdempotencyKey(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `idem_${Math.random().toString(36).slice(2)}_${Date.now().toString(36)}`;
}

export interface ApiResponse<T> {
  data: T;
  status: number;
  etag?: string | null;
}

export function getCsrfToken(): string {
  if (typeof document === "undefined") {
    return "";
  }
  const match = document.cookie.match(/(?:^|;\s*)fitcv_csrf=([^;]*)/);
  return match ? decodeURIComponent(match[1]) : "";
}

async function throwResponseError(
  response: Response,
  options: {
    fallbackCode?: string;
    fallbackMessage?: string;
    allowRawText?: boolean;
    requestPath?: string;
    requestMethod?: string;
  } = {}
): Promise<never> {
  const {
    fallbackCode,
    fallbackMessage,
    allowRawText = true,
    requestPath,
    requestMethod,
  } = options;
  let errorCode = fallbackCode || `http_${response.status}`;
  const statusText = response.statusText.trim();
  let errorMessage = fallbackMessage || (
    statusText && statusText.toLowerCase() !== "ok"
      ? statusText
      : `Request failed with status ${response.status}`
  );
  let action: string | undefined;
  let fieldErrors: FieldError[] | undefined;
  let details: unknown;
  let retryable: boolean | undefined;

  try {
    const contentType = response.headers.get("content-type") || "";
    if (contentType.includes("application/json")) {
      const payload = (await response.json()) as ApiErrorPayload | { detail?: unknown };
      if ("error" in payload && payload.error) {
        errorCode = payload.error.code || errorCode;
        errorMessage = payload.error.message || errorMessage;
        action = payload.error.action;
        fieldErrors = payload.error.field_errors;
        details = payload.error.details;
        retryable = payload.error.retryable;
      } else if (allowRawText && "detail" in payload) {
        errorMessage = typeof payload.detail === "string" ? payload.detail : JSON.stringify(payload.detail);
      }
    } else if (allowRawText) {
      const text = await response.text();
      if (text.trim() && text.trim().toLowerCase() !== "ok") {
        errorMessage = text;
      }
    }
  } catch {
    // Body parse failure; retain fallback message
  }

  throw new ApiClientError(
    response.status,
    errorCode,
    errorMessage,
    action,
    fieldErrors,
    details,
    retryable,
    requestPath,
    requestMethod,
    new Date().toISOString()
  );
}

async function handleResponse<T>(
  response: Response,
  expectsJson = true,
  requestPath?: string,
  requestMethod?: string
): Promise<ApiResponse<T>> {
  const etag = response.headers.get("ETag");

  if (!response.ok) {
    return throwResponseError(response, { requestPath, requestMethod });
  }

  // 204 No Content
  if (response.status === 204) {
    return { data: null as unknown as T, status: response.status, etag };
  }

  const contentType = (response.headers.get("content-type") || "").toLowerCase();
  if (contentType.includes("application/json")) {
    try {
      const data = (await response.json()) as T;
      return { data, status: response.status, etag };
    } catch {
      throw new ApiClientError(
        response.status,
        "invalid_json_response",
        "Server returned malformed JSON.",
        undefined,
        undefined,
        undefined,
        undefined,
        requestPath,
        requestMethod,
        new Date().toISOString()
      );
    }
  }

  if (expectsJson) {
    throw new ApiClientError(
      response.status,
      response.redirected ? "unexpected_redirect" : "invalid_response_format",
      response.redirected
        ? "Request was redirected to an unexpected non-JSON page."
        : "Server returned a non-JSON response.",
      undefined,
      undefined,
      undefined,
      undefined,
      requestPath,
      requestMethod,
      new Date().toISOString()
    );
  }

  const textData = (await response.text()) as unknown as T;
  return { data: textData, status: response.status, etag };
}

export async function apiRequest<T = unknown>(
  path: string,
  options: RequestOptions = {}
): Promise<ApiResponse<T>> {
  const { body, idempotencyKey, ifMatch, ifNoneMatch, filenameTransform: _filenameTransform, headers = {}, ...rest } = options;

  const csrf = getCsrfToken();
  const reqHeaders: Record<string, string> = {
    Accept: "application/json",
    ...headers,
  };
  const acceptHeader = (reqHeaders.Accept || reqHeaders.accept || "").toLowerCase();
  const expectsJson =
    acceptHeader.includes("application/json") &&
    !acceptHeader.includes("*/*") &&
    !acceptHeader.includes("text/csv");

  if (csrf) {
    reqHeaders["X-FitCV-CSRF"] = csrf;
  }
  if (idempotencyKey) {
    reqHeaders["Idempotency-Key"] = idempotencyKey;
  }
  if (ifMatch) {
    reqHeaders["If-Match"] = ifMatch;
  }
  if (ifNoneMatch) {
    reqHeaders["If-None-Match"] = ifNoneMatch;
  }

  let finalBody: BodyInit | undefined;
  if (body !== undefined) {
    if (typeof body === "string" || body instanceof FormData || body instanceof Blob) {
      finalBody = body as BodyInit;
    } else {
      reqHeaders["Content-Type"] = "application/json";
      finalBody = JSON.stringify(body);
    }
  }

  const fetchOptions: RequestInit = {
    ...rest,
    credentials: "same-origin",
    headers: reqHeaders,
    body: finalBody,
  };

  const response = await fetch(path, fetchOptions);
  return handleResponse<T>(response, expectsJson, path, String(rest.method || "GET"));
}

export const apiClient = {
  get<T = unknown>(path: string, options?: RequestOptions): Promise<ApiResponse<T>> {
    return apiRequest<T>(path, { ...options, method: "GET" });
  },

  post<T = unknown>(path: string, body?: unknown, options?: RequestOptions): Promise<ApiResponse<T>> {
    return apiRequest<T>(path, { ...options, method: "POST", body });
  },

  put<T = unknown>(path: string, body?: unknown, options?: RequestOptions): Promise<ApiResponse<T>> {
    return apiRequest<T>(path, { ...options, method: "PUT", body });
  },

  patch<T = unknown>(path: string, body?: unknown, options?: RequestOptions): Promise<ApiResponse<T>> {
    return apiRequest<T>(path, { ...options, method: "PATCH", body });
  },

  delete<T = unknown>(path: string, options?: RequestOptions): Promise<ApiResponse<T>> {
    return apiRequest<T>(path, { ...options, method: "DELETE" });
  },

  async previewText(path: string): Promise<string> {
    const csrf = getCsrfToken();
    const headers: Record<string, string> = {
      Accept: "text/plain, text/markdown, */*",
    };
    if (csrf) {
      headers["X-FitCV-CSRF"] = csrf;
    }
    const res = await fetch(path, {
      method: "GET",
      credentials: "same-origin",
      headers,
    });
    if (!res.ok) {
      throw new ApiClientError(res.status, `preview_failed`, `Failed to preview text content: ${res.statusText}`);
    }
    return res.text();
  },

  async download(path: string, fallbackFilename?: string, options: RequestOptions = {}): Promise<void> {
    const {
      body,
      idempotencyKey,
      ifMatch,
      ifNoneMatch,
      filenameTransform,
      headers: extraHeaders = {},
      method = "GET",
      ...rest
    } = options;
    const csrf = getCsrfToken();
    const headers: Record<string, string> = { ...extraHeaders };
    if (csrf) {
      headers["X-FitCV-CSRF"] = csrf;
    }
    if (idempotencyKey) headers["Idempotency-Key"] = idempotencyKey;
    if (ifMatch) headers["If-Match"] = ifMatch;
    if (ifNoneMatch) headers["If-None-Match"] = ifNoneMatch;
    let finalBody: BodyInit | undefined;
    if (body !== undefined) {
      if (typeof body === "string" || body instanceof FormData || body instanceof Blob) {
        finalBody = body as BodyInit;
      } else {
        headers["Content-Type"] = "application/json";
        finalBody = JSON.stringify(body);
      }
    }
    const res = await fetch(path, {
      ...rest,
      method,
      credentials: "same-origin",
      headers,
      body: finalBody,
    });
    if (!res.ok) {
      await throwResponseError(res, {
        fallbackCode: "download_failed",
        fallbackMessage: `Failed to download file: ${res.statusText}`,
        allowRawText: false,
      });
    }

    const blob = await res.blob();
    let filename = fallbackFilename || "download";
    const disposition = res.headers.get("content-disposition");
    if (disposition && disposition.includes("filename=")) {
      const match = disposition.match(/filename[^;=\n]*=((['"]).*?\2|[^;\n]*)/);
      if (match && match[1]) {
        filename = match[1].replace(/['"]/g, "");
      }
    }
    if (filenameTransform) {
      filename = filenameTransform(filename);
    }

    if (typeof window !== "undefined" && typeof document !== "undefined") {
      const url = window.URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.style.display = "none";
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      setTimeout(() => {
        document.body.removeChild(a);
        window.URL.revokeObjectURL(url);
      }, 100);
    }
  },
};
