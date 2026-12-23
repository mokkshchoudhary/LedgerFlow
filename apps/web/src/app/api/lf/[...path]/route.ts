import { NextRequest } from "next/server";
import {
  originAllowed,
  selectProxyHeaders,
  setConfiguredClientAddress,
  validateProxyPath,
} from "@/lib/proxy";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";
type Context = { params: Promise<{ path: string[] }> };
const error = (status: number, code: string, message: string, correlationId = "cor_proxy") =>
  Response.json(
    { error: { code, message, correlation_id: correlationId } },
    { status, headers: { "x-correlation-id": correlationId, "cache-control": "no-store" } },
  );
async function forward(request: NextRequest, context: Context): Promise<Response> {
  const { path } = await context.params;
  const safePath = validateProxyPath(path);
  if (!safePath) return error(404, "not_found", "The requested API route was not found");
  if (!originAllowed(request, process.env.LEDGERFLOW_WEB_ORIGIN))
    return error(403, "origin_forbidden", "Cross-origin requests are not allowed");
  if (!new Set(["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]).has(request.method))
    return error(405, "method_not_allowed", "The request method is not supported");
  const base = process.env.LEDGERFLOW_API_URL ?? "http://127.0.0.1:8100";
  let target: URL;
  try {
    target = new URL(base);
    if (!/^https?:$/.test(target.protocol)) throw new Error();
  } catch {
    return error(503, "api_unavailable", "LedgerFlow API is unavailable");
  }
  target.pathname = `${target.pathname.replace(/\/$/, "")}/${safePath}`;
  target.search = request.nextUrl.search;
  try {
    const forwardedHeaders = selectProxyHeaders(request.headers);
    // This local-only application has no trusted ingress from which to read a socket IP.
    // Use the loopback peer address; never accept the header value supplied by a browser.
    setConfiguredClientAddress(
      forwardedHeaders,
      process.env.LEDGERFLOW_CLIENT_IP_HEADER,
      "127.0.0.1",
    );
    const upstream = await fetch(target, {
      method: request.method,
      headers: forwardedHeaders,
      body: ["GET", "HEAD"].includes(request.method) ? undefined : request.body, // @ts-expect-error Node fetch streaming request body requires duplex.
      duplex: "half",
      redirect: "manual",
      cache: "no-store",
      signal: request.signal,
    });
    const headers = new Headers();
    for (const name of [
      "content-type",
      "content-disposition",
      "cache-control",
      "x-correlation-id",
      "retry-after",
      "etag",
      "last-modified",
    ]) {
      const value = upstream.headers.get(name);
      if (value) headers.set(name, value);
    }
    const setCookies = upstream.headers.getSetCookie();
    for (const cookie of setCookies) headers.append("set-cookie", cookie);
    return new Response(upstream.body, { status: upstream.status, headers });
  } catch {
    return error(503, "api_unavailable", "LedgerFlow API is unavailable");
  }
}
export {
  forward as GET,
  forward as HEAD,
  forward as POST,
  forward as PUT,
  forward as PATCH,
  forward as DELETE,
  forward as OPTIONS,
};
