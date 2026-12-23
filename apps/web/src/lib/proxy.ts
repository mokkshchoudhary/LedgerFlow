const allowedHeaders = [
  "cookie",
  "x-csrf-token",
  "idempotency-key",
  "content-type",
  "accept",
  "last-event-id",
  "x-correlation-id",
] as const;

const mutationMethods = new Set(["POST", "PUT", "PATCH", "DELETE"]);

export function validateProxyPath(parts: string[]): string | null {
  if (parts.length === 0) return null;

  for (const part of parts) {
    let decoded: string;
    try {
      decoded = decodeURIComponent(part);
    } catch {
      return null;
    }

    if (
      !part ||
      decoded === "." ||
      decoded === ".." ||
      decoded.includes("/") ||
      decoded.includes("\\") ||
      /%2f|%5c|%2e/i.test(part)
    ) {
      return null;
    }
  }

  const path = parts.join("/");
  return /^v1(?:\/[a-zA-Z0-9_-]+)+$/.test(path) ? path : null;
}

export function selectProxyHeaders(source: Headers): Headers {
  const result = new Headers();
  for (const name of allowedHeaders) {
    const value = source.get(name);
    if (name === "cookie") {
      const sessionCookie = value
        ?.split(";")
        .map((cookie) => cookie.trim())
        .find((cookie) => cookie.startsWith("lf_session="));
      if (sessionCookie) result.set("cookie", sessionCookie);
    } else if (value !== null) {
      result.set(name, value);
    }
  }
  return result;
}

export function setConfiguredClientAddress(
  headers: Headers,
  headerName: string | undefined,
  address: string,
): void {
  if (!headerName) return;
  if (!/^[a-zA-Z0-9-]+$/.test(headerName)) return;
  if (
    [
      "cookie",
      "authorization",
      "x-csrf-token",
      "idempotency-key",
      "content-type",
      "accept",
      "host",
      "origin",
    ].includes(headerName.toLowerCase())
  )
    return;
  headers.set(headerName, address);
}

export function originAllowed(request: Request, configuredOrigin?: string): boolean {
  if (!mutationMethods.has(request.method.toUpperCase())) return true;

  const origin = request.headers.get("origin");
  const host = request.headers.get("host");
  if (!origin || !host) return false;

  try {
    const parsedOrigin = new URL(origin);
    const expectedOrigins = new Set([new URL(`${parsedOrigin.protocol}//${host}`).origin]);
    if (configuredOrigin) expectedOrigins.add(new URL(configuredOrigin).origin);
    return expectedOrigins.has(parsedOrigin.origin);
  } catch {
    return false;
  }
}
