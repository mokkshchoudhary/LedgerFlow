import { validateProxyPath } from "@/lib/proxy";

export class ApiError extends Error {
  readonly code: string;
  readonly correlationId: string;
  readonly status: number;
  constructor(status: number, code: string, message: string, correlationId: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.correlationId = correlationId;
  }
}

export type Intent = { idempotencyKey: string };
export function createIntent(): Intent {
  return { idempotencyKey: crypto.randomUUID() };
}

const csrfExemptSessionRoutes = new Set(["POST /v1/auth/login", "POST /v1/auth/showcase"]);

export type ApiResponse<T> = { data: T; status: number; headers: Headers };

export async function apiRequestWithMeta<T>(
  path: string,
  options: {
    method?: string;
    body?: unknown;
    csrfToken?: string;
    intent?: Intent;
    signal?: AbortSignal;
  } = {},
): Promise<ApiResponse<T>> {
  let parsedPath: URL;
  try {
    parsedPath = new URL(path, "http://ledgerflow.local");
  } catch {
    throw new TypeError("API path must be a safe /v1/ path");
  }
  if (
    parsedPath.origin !== "http://ledgerflow.local" ||
    !validateProxyPath(parsedPath.pathname.split("/").filter(Boolean))
  ) {
    throw new TypeError("API path must be a safe /v1/ path");
  }
  const method = options.method ?? "GET";
  const mutation = !["GET", "HEAD", "OPTIONS"].includes(method.toUpperCase());
  const csrfExempt = csrfExemptSessionRoutes.has(`${method.toUpperCase()} ${parsedPath.pathname}`);
  const headers = new Headers({ accept: "application/json" });
  if (options.body !== undefined) headers.set("content-type", "application/json");
  if (mutation && !csrfExempt) {
    if (!options.csrfToken) throw new TypeError("CSRF token is required for mutations");
    headers.set("x-csrf-token", options.csrfToken);
    if (options.intent) headers.set("idempotency-key", options.intent.idempotencyKey);
  }
  let response: Response;
  try {
    response = await fetch(`/api/lf${path}`, {
      method,
      headers,
      body: options.body === undefined ? undefined : JSON.stringify(options.body),
      credentials: "same-origin",
      cache: "no-store",
      signal: options.signal,
    });
  } catch {
    throw new ApiError(503, "api_unavailable", "LedgerFlow API is unavailable", "");
  }
  const correlationId = response.headers.get("x-correlation-id") ?? "";
  if (!response.ok) {
    const payload = (await response.json().catch(() => null)) as {
      error?: { code?: string; message?: string; correlation_id?: string };
    } | null;
    if (response.status === 401 && !csrfExempt && typeof window !== "undefined")
      window.dispatchEvent(new CustomEvent("ledgerflow:unauthorized"));
    throw new ApiError(
      response.status,
      payload?.error?.code ?? "request_failed",
      payload?.error?.message ?? "The request could not be completed",
      payload?.error?.correlation_id ?? correlationId,
    );
  }
  const data = response.status === 204 ? (undefined as T) : ((await response.json()) as T);
  return { data, status: response.status, headers: response.headers };
}

export async function apiRequest<T>(
  path: string,
  options: {
    method?: string;
    body?: unknown;
    csrfToken?: string;
    intent?: Intent;
    signal?: AbortSignal;
  } = {},
): Promise<T> {
  return (await apiRequestWithMeta<T>(path, options)).data;
}
