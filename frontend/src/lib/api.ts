// In production the default is same-origin: /api/* is proxied to the backend
// by next.config.ts rewrites. Set NEXT_PUBLIC_API_URL to call the API directly.
const API_URL =
  process.env.NEXT_PUBLIC_API_URL ??
  (process.env.NODE_ENV === "production" ? "" : "http://localhost:8000");

/* Must match PUBLIC_CACHEABLE in backend/app/main.py. */
const PUBLIC_READS = new Set(["/api/services", "/api/stats/public", "/api/search", "/api/search/map"]);

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

function token(): string | null {
  if (typeof window === "undefined") return null;
  try {
    return localStorage.getItem("yf_token");
  } catch {
    return null;
  }
}

export function setToken(t: string | null) {
  try {
    if (t) localStorage.setItem("yf_token", t);
    else localStorage.removeItem("yf_token");
  } catch {
    /* storage unavailable */
  }
}

/* ---- AI shop-calling (driver gets quotes, picks one) ---------------------
   All three are flag-gated server-side: when shop_call_enabled is false the
   endpoints 404, so the UI only calls them when wo.shop_call_enabled is true. */

import type { WorkOrder, WoQuote } from "@/lib/workOrders";

export function getQuotes(woId: string, callType: "scheduled" | "roadside") {
  return api<WorkOrder>(`/api/fleet/work-orders/${woId}/get-quotes`, {
    method: "POST",
    body: { call_type: callType },
  });
}

export function listQuotes(woId: string) {
  return api<{ work_order_id: string; status: string; quotes: WoQuote[] }>(
    `/api/fleet/work-orders/${woId}/quotes`,
  );
}

export function driverAcceptQuote(woId: string, quoteId: string) {
  return api<WorkOrder>(
    `/api/fleet/work-orders/${woId}/driver-accept/${quoteId}`,
    { method: "POST" },
  );
}

export async function api<T>(
  path: string,
  opts: { method?: string; body?: unknown; params?: Record<string, string | number | boolean | undefined> } = {},
): Promise<T> {
  let url = `${API_URL}${path}`;
  if (opts.params) {
    const qs = new URLSearchParams();
    for (const [k, v] of Object.entries(opts.params)) {
      if (v !== undefined && v !== "" && v !== false) qs.set(k, String(v));
    }
    const s = qs.toString();
    if (s) url += `?${s}`;
  }
  const headers: Record<string, string> = {};
  const t = token();
  // Public directory reads go out anonymous so the CDN can serve them from cache.
  const isPublicRead = (opts.method ?? "GET") === "GET" && PUBLIC_READS.has(path.split("?")[0]);
  if (t && !isPublicRead) headers.Authorization = `Bearer ${t}`;
  if (opts.body !== undefined) headers["Content-Type"] = "application/json";

  const res = await fetch(url, {
    method: opts.method ?? "GET",
    headers,
    body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
    // Always hit the network: API data is dynamic, and a stale cached response
    // (e.g. an empty search result) must never be served from the browser cache.
    cache: "no-store",
  });
  if (res.status === 204) return undefined as T;
  let data: unknown = null;
  try {
    data = await res.json();
  } catch {
    /* no body */
  }
  if (!res.ok) {
    const detail =
      data && typeof data === "object" && "detail" in data
        ? typeof (data as { detail: unknown }).detail === "string"
          ? (data as { detail: string }).detail
          : "Request failed validation"
        : `Request failed (${res.status})`;
    throw new ApiError(res.status, detail);
  }
  return data as T;
}
