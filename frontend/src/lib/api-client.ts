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

export class ApiClientError extends Error {
  public readonly status: number;
  public readonly code: string;
  public readonly action?: string;
  public readonly fieldErrors?: FieldError[];
  public readonly details?: unknown;
  public readonly retryable?: boolean;

  constructor(
    status: number,
    code: string,
    message: string,
    action?: string,
    fieldErrors?: FieldError[],
    details?: unknown,
    retryable?: boolean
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
  }
}

export function getApiErrorMessage(error: unknown, fallback: string): string {
  if (error instanceof ApiClientError) {
    const rawMessage = error.message?.trim();
    const message = rawMessage && rawMessage.toUpperCase() !== "OK" ? rawMessage : "";
    const action = error.action?.trim();
    if (message && action) {
      const punctuatedMessage = /[.!?]$/.test(message) ? message : `${message}.`;
      return `${punctuatedMessage} ${action}`;
    }
    return message || action || fallback;
  }
  if (error instanceof Error && error.message) {
    const trimmed = error.message.trim();
    if (trimmed && trimmed.toUpperCase() !== "OK") return trimmed;
  }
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

function generateRequestId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.getRandomValues === "function") {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  }
  return Array.from({ length: 32 }, () => Math.floor(Math.random() * 16).toString(16)).join("");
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
  } = {}
): Promise<never> {
  const { fallbackCode, fallbackMessage, allowRawText = true } = options;
  let errorCode = fallbackCode || `http_${response.status}`;
  const rawStatusText = response.statusText?.trim() || "";
  const safeStatusText = rawStatusText && rawStatusText.toUpperCase() !== "OK" ? rawStatusText : "";
  let errorMessage = fallbackMessage || safeStatusText || `Request failed with status ${response.status}`;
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
      const text = (await response.text()).trim();
      const isHtml = contentType.toLowerCase().includes("text/html") || /^<(?:!doctype|html)\b/i.test(text);
      if (text && !isHtml && text.toUpperCase() !== "OK") {
        errorMessage = text;
      }
    }
  } catch {
    // Body parse failure; retain fallback message
  }

  throw new ApiClientError(response.status, errorCode, errorMessage, action, fieldErrors, details, retryable);
}

async function handleResponse<T>(
  response: Response,
  expectsJson = true
): Promise<ApiResponse<T>> {
  const etag = response.headers.get("ETag");

  if (!response.ok) {
    return throwResponseError(response);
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
    } catch (error) {
      // Only a JSON syntax failure means the server sent malformed JSON.
      // AbortError and stream/network failures must retain their identity so
      // callers can ignore superseded requests or report a transport error.
      if (!(error instanceof SyntaxError)) {
        throw error;
      }
      throw new ApiClientError(
        response.status,
        "invalid_json_response",
        "Server returned malformed JSON."
      );
    }
  }

  if (expectsJson) {
    throw new ApiClientError(
      response.status,
      response.redirected ? "unexpected_redirect" : "invalid_response_format",
      response.redirected
        ? "Request was redirected to an unexpected non-JSON page."
        : "Server returned a non-JSON response."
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
  const requestId = generateRequestId();
  const reqHeaders: Record<string, string> = {
    Accept: "application/json",
    ...headers,
    "X-Request-ID": requestId,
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

  try {
    const response = await fetch(path, fetchOptions);
    return await handleResponse<T>(response, expectsJson);
  } catch (error) {
    if (error instanceof Error && error.name !== "AbortError") {
      try {
        Object.defineProperty(error, "requestId", {
          value: requestId,
          configurable: true,
        });
      } catch {
        // Preserve the original transport or response error if it is immutable.
      }
    }
    throw error;
  }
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
