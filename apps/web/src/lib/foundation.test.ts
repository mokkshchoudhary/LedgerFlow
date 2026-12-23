import { describe, expect, it, vi, afterEach } from "vitest";
import { formatMoney, parseMoney } from "./money";
import { formatUtcDate } from "./dates";
import { apiRequest, createIntent } from "./api-client";
import {
  originAllowed,
  selectProxyHeaders,
  setConfiguredClientAddress,
  validateProxyPath,
} from "./proxy";

afterEach(() => vi.unstubAllGlobals());

describe("money", () => {
  it("money never uses floating point", () => {
    expect(parseMoney("0.29")).toBe(29);
    expect(parseMoney("0.01") + parseMoney("0.29")).toBe(30);
    expect(formatMoney(parseMoney("0.01") + parseMoney("0.29"))).toBe("£0.30");
  });
  it("formats pence without floating point", () => {
    expect(formatMoney(12500)).toBe("£125.00");
    expect(formatMoney(-1, { signed: true })).toBe("−£0.01");
    expect(formatMoney(2_001_000, { signed: true })).toBe("+£20,010.00");
  });
  it("parses exact pounds and rejects excess precision and invalid values", () => {
    expect(parseMoney("125.5")).toBe(12550);
    expect(parseMoney("0.01")).toBe(1);
    expect(() => parseMoney("1.009")).toThrow();
    expect(() => parseMoney("0")).toThrow();
    expect(() => parseMoney("1e2")).toThrow();
  });
});

describe("dates", () => {
  it("formats the same UTC instant with an explicit requested zone", () => {
    expect(formatUtcDate("2026-01-15T09:00:00Z", "UTC")).toContain("UTC");
    expect(formatUtcDate("2026-01-15T09:00:00Z", "Europe/London")).toContain("GMT");
    expect(formatUtcDate("2026-01-15T09:00:07Z", "UTC", true)).toContain("09:00:07");
    expect(() => formatUtcDate("bad date")).toThrow("Invalid date");
  });
});

describe("API client", () => {
  it("allows only the two session POST routes without a CSRF token", async () => {
    const fetchMock = vi
      .fn()
      .mockImplementation(() => Promise.resolve(Response.json({ ok: true })));
    vi.stubGlobal("fetch", fetchMock);
    await apiRequest("/v1/auth/login", {
      method: "POST",
      body: { username: "operator", password: "password" },
    });
    await apiRequest("/v1/auth/showcase", { method: "POST" });
    expect(fetchMock.mock.calls[0][1].headers.get("x-csrf-token")).toBeNull();
    expect(fetchMock.mock.calls[1][1].headers.get("x-csrf-token")).toBeNull();
    await expect(apiRequest("/v1/auth/logout", { method: "POST" })).rejects.toThrow(
      "CSRF token is required",
    );
    await expect(apiRequest("/v1/auth/login/", { method: "POST" })).rejects.toThrow(
      "CSRF token is required",
    );
  });
  it("preserves a user intent idempotency key on retries", async () => {
    const fetchMock = vi
      .fn()
      .mockImplementation(() => Promise.resolve(Response.json({ ok: true })));
    vi.stubGlobal("fetch", fetchMock);
    const intent = createIntent();
    await apiRequest("/v1/payments", { method: "POST", body: {}, csrfToken: "token", intent });
    await apiRequest("/v1/payments", { method: "POST", body: {}, csrfToken: "token", intent });
    expect(fetchMock.mock.calls[0][1].headers.get("idempotency-key")).toBe(intent.idempotencyKey);
    expect(fetchMock.mock.calls[1][1].headers.get("idempotency-key")).toBe(intent.idempotencyKey);
    expect(fetchMock.mock.calls[0][1].headers.get("x-csrf-token")).toBe("token");
  });
  it("carries structured API errors and correlation id", async () => {
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValue(
          Response.json(
            { error: { code: "conflict", message: "Try again", correlation_id: "cor_123" } },
            { status: 409 },
          ),
        ),
    );
    await expect(apiRequest("/v1/payments")).rejects.toMatchObject({
      status: 409,
      code: "conflict",
      message: "Try again",
      correlationId: "cor_123",
    });
  });
});

describe("proxy policy", () => {
  it("allows only v1 paths and rejects traversal and encoded separators", () => {
    expect(validateProxyPath(["v1", "auth", "me"])).toBe("v1/auth/me");
    expect(validateProxyPath(["v2", "auth"])).toBeNull();
    expect(validateProxyPath(["metrics"])).toBeNull();
    expect(validateProxyPath(["v1", "..", "admin"])).toBeNull();
    expect(validateProxyPath(["v1", "%252e%252e"])).toBeNull();
    expect(validateProxyPath(["v1", "a%2fb"])).toBeNull();
  });
  it("strips Authorization and unrelated headers", () => {
    const selected = selectProxyHeaders(
      new Headers({
        authorization: "Bearer secret",
        cookie: "other=ignore; lf_session=x; theme=dark",
        "x-csrf-token": "y",
        "x-forwarded-host": "bad",
      }),
    );
    expect(selected.get("cookie")).toBe("lf_session=x");
    expect(selected.get("authorization")).toBeNull();
    expect(selected.get("x-forwarded-host")).toBeNull();
  });
  it("replaces a browser supplied configured client IP with the local peer address", () => {
    const forwarded = selectProxyHeaders(new Headers({ "x-client-address": "198.51.100.1" }));
    setConfiguredClientAddress(forwarded, "x-client-address", "127.0.0.1");
    expect(forwarded.get("x-client-address")).toBe("127.0.0.1");
  });
  it("requires a same-host Origin for mutations and supports configured public origin", () => {
    const make = (headers: Record<string, string>) =>
      new Request("http://internal:3000/api/lf/v1/auth/login", {
        method: "POST",
        headers: { host: "public.example:3100", ...headers },
      });
    expect(originAllowed(make({ origin: "http://public.example:3100" }))).toBe(true);
    expect(originAllowed(make({ origin: "https://other.example" }))).toBe(false);
    expect(originAllowed(make({}))).toBe(false);
    expect(
      originAllowed(make({ origin: "https://public.example" }), "https://public.example"),
    ).toBe(true);
  });
});
