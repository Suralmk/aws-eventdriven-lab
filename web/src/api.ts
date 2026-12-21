import { useSyncExternalStore } from "react";

export const BASE_URL = (import.meta.env.VITE_API_BASE_URL || "https://eventdriven-api.sura.work").replace(/\/+$/, "");
export const API_KEY: string = import.meta.env.VITE_API_KEY || "";

export type Method = "GET" | "POST";

export interface Entry {
  id: number;
  method: Method;
  path: string;
  status: number | null; // null: the request never got a response
  ms: number;
  at: Date;
  request?: unknown;
  response: unknown;
}

export interface Result<T> {
  ok: boolean;
  status: number | null;
  data: T | null; // only when ok
  body: unknown; // what the API sent, even on an error
  error: string | null;
}

// ---- request trail: every call the console makes, newest first ----

let entries: Entry[] = [];
let nextId = 1;
const listeners = new Set<() => void>();

function emit() {
  listeners.forEach((fn) => fn());
}

export function clearTrail() {
  entries = [];
  emit();
}

export function useTrail(): Entry[] {
  return useSyncExternalStore(
    (fn) => {
      listeners.add(fn);
      return () => listeners.delete(fn);
    },
    () => entries,
  );
}

// ---- calls ----

/** FastAPI errors: `detail` is a string, or a list of validation errors (422). */
function describeError(status: number, body: unknown): string {
  const detail = (body as { detail?: unknown } | null)?.detail;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail
      .map((d: { loc?: unknown[]; msg?: string }) => {
        const field = (d.loc ?? []).filter((p) => p !== "body").join(".");
        return field ? `${field}: ${d.msg}` : d.msg;
      })
      .join("; ");
  }
  return `HTTP ${status}`;
}

export async function call<T>(method: Method, path: string, body?: unknown, opts: { quiet?: boolean } = {}): Promise<Result<T>> {
  const headers: Record<string, string> = {};
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (API_KEY) headers["X-API-Key"] = API_KEY;

  const started = performance.now();
  let status: number | null = null;
  let data: unknown = null;
  let error: string | null = null;

  try {
    const res = await fetch(BASE_URL + path, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    status = res.status;
    const text = await res.text();
    try {
      data = text ? JSON.parse(text) : null;
    } catch {
      data = text;
    }
    if (!res.ok) error = describeError(res.status, data);
  } catch {
    // fetch only throws when there is no response: offline, DNS, or CORS.
    error = `No response from ${BASE_URL}. The API is down, or it does not allow this origin (CORS_ORIGINS).`;
    data = { error };
  }

  if (!opts.quiet) {
    entries = [
      { id: nextId++, method, path, status, ms: Math.round(performance.now() - started), at: new Date(), request: body, response: data },
      ...entries,
    ].slice(0, 100);
    emit();
  }

  const ok = error === null;
  return { ok, status, data: ok ? (data as T) : null, body: data, error };
}

// ---- API shapes (app/schemas.py) ----

export type OrderStatus = "created" | "cancelled" | "paid";

export interface Order {
  order_id: string;
  customer_email: string;
  total: string | number;
  currency: string;
  status: OrderStatus;
  cancel_reason?: string | null;
  payment_id?: string | null;
  created_at: string;
  updated_at: string;
}

export interface OrderPage {
  items: Order[];
  next_token: string | null;
}

export interface PublishedEvent {
  event_id: string;
  event_type: string;
  message_id: string;
}

export interface Health {
  status: string;
  name: string;
  version: string;
  env: string;
}

export interface Ready {
  status: "ready" | "not_ready";
  checks: Record<string, string>;
}

export function newId(prefix: string) {
  const stamp = Date.now().toString(36).slice(-5);
  const rand = Math.random().toString(36).slice(2, 5);
  return `${prefix}-${stamp}${rand}`;
}
