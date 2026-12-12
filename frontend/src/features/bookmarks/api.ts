import { DateRange } from "../../components/DateRangeFilter";
import { apiClient } from "../../lib/api-client";
import {
  BookmarksPaginationEnvelope,
  SelectionContextPayload,
  SelectionPreviewResponse,
  SelectionExportPayload,
} from "./types";

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

function parseInteger(value: unknown, fallback: number, minimum: number): number {
  const parsed = typeof value === "number" ? value : Number.parseInt(String(value), 10);
  return Number.isFinite(parsed) && parsed >= minimum ? Math.floor(parsed) : fallback;
}

export function generateIdempotencyKey(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return "idem_bm_" + Math.random().toString(36).substring(2, 10) + Date.now().toString(36);
}

export async function fetchBookmarks(params?: {
  page?: number;
  page_size?: number;
  stage?: string;
  result?: string;
  search?: string;
  date_range?: DateRange | string;
  timezone?: string;
  signal?: AbortSignal;
}): Promise<BookmarksPaginationEnvelope> {
  const query = new URLSearchParams();
  if (params?.page) query.set("page", String(params.page));
  if (params?.page_size) query.set("page_size", String(params.page_size));
  if (params?.stage && params.stage !== "all") query.set("stage", params.stage);
  if (params?.result && params.result !== "all") query.set("result", params.result);
  if (params?.search) query.set("search", params.search);
  if (params?.date_range) query.set("date_range", params.date_range);
  if (params?.timezone) query.set("timezone", params.timezone);
  query.set("sort", "bookmarked_desc");

  const qs = query.toString();
  const path = `/bookmarks${qs ? `?${qs}` : ""}`;
  const res = params?.signal
    ? await apiClient.get<any>(path, { signal: params.signal })
    : await apiClient.get<any>(path);
  const payload = isRecord(res.data) ? res.data : {};
  const rawPage = isRecord(payload.page) ? payload.page : {};
  const data = Array.isArray(payload.data) ? payload.data : [];
  const pageSize = parseInteger(payload.page_size ?? rawPage.size ?? params?.page_size, 20, 1);
  const totalItems = parseInteger(payload.total_items ?? rawPage.total_items, data.length, 0);
  const pageNumber = parseInteger(
    rawPage.number ?? payload.page_number ?? (typeof payload.page === "number" ? payload.page : params?.page),
    1,
    1
  );
  return {
    data: data.map((item: any) => {
      if (!isRecord(item)) return item;
      const bookmarkData = { ...item };
      delete bookmarkData.rating;
      delete bookmarkData.interest_rating;
      delete bookmarkData.rating_contract_revision;
      if (isRecord(item.capabilities)) {
        const bookmarkCapabilities = { ...item.capabilities };
        delete bookmarkCapabilities.rate;
        delete bookmarkCapabilities.interest;
        bookmarkData.capabilities = bookmarkCapabilities;
      }
      return bookmarkData;
    }),
    page: pageNumber,
    page_size: pageSize,
    total_items: totalItems,
    total_pages: parseInteger(
      payload.total_pages ?? rawPage.total_pages,
      Math.max(1, Math.ceil(totalItems / pageSize)),
      1
    ),
    meta: isRecord(payload.meta) ? payload.meta : undefined,
  };
}

export async function previewBookmarkExport(
  body: SelectionContextPayload
): Promise<SelectionPreviewResponse> {
  const res = await apiClient.post<{ data: SelectionPreviewResponse }>(
    "/bookmarks/actions/export/preview",
    body
  );
  return (res.data as any)?.data || res.data;
}

export async function exportBookmarkSelection(
  body: SelectionExportPayload,
  idempotencyKey = generateIdempotencyKey()
): Promise<void> {
  const res = await apiClient.post<string>("/bookmarks/actions/export", body, {
    idempotencyKey,
    headers: { Accept: "text/csv" },
  });

  const blob = new Blob([res.data], { type: "text/csv" });
  if (typeof window !== "undefined" && typeof document !== "undefined") {
    const url = window.URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.style.display = "none";
    a.href = url;
    a.download = "fitcv-bookmarks.csv";
    document.body.appendChild(a);
    a.click();
    setTimeout(() => {
      document.body.removeChild(a);
      window.URL.revokeObjectURL(url);
    }, 100);
  }
}

export async function exportBookmarkFullSelection(
  body: SelectionExportPayload,
  idempotencyKey = generateIdempotencyKey()
): Promise<void> {
  return apiClient.download(
    "/bookmarks/actions/export.full.zip",
    "fitcv-bookmarks-full-export.zip",
    { method: "POST", body, idempotencyKey, headers: { Accept: "application/zip" } }
  );
}

export async function removeBookmarkSelection(
  body: SelectionContextPayload,
  idempotencyKey = generateIdempotencyKey()
): Promise<{ removed_count: number }> {
  const res = await apiClient.post<{ data: { removed_count: number } }>(
    "/bookmarks/actions/remove",
    body,
    { idempotencyKey }
  );
  return (res.data as any)?.data || res.data;
}
