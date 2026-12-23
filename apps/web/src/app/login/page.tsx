"use client";

import { useRouter } from "next/navigation";
import { useEffect, useState, type FormEvent } from "react";
import { apiRequest, ApiError } from "@/lib/api-client";
import type { Session } from "@/lib/api-types";
import { TextField, Button, ErrorState, ThemeToggle } from "@/components/ui";

function returnPath(): string {
  const value = new URLSearchParams(window.location.search).get("returnTo");
  return value?.startsWith("/") && !value.startsWith("//") ? value : "/";
}

export default function LoginPage() {
  const router = useRouter();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const [reason, setReason] = useState("");
  useEffect(() => {
    queueMicrotask(() =>
      setReason(new URLSearchParams(window.location.search).get("reason") ?? ""),
    );
  }, []);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending) return;
    setPending(true);
    setError(null);
    try {
      await apiRequest<Session>("/v1/auth/login", { method: "POST", body: { username, password } });
      router.replace(returnPath());
    } catch (caught) {
      setError(
        caught instanceof ApiError
          ? caught
          : new ApiError(503, "api_unavailable", "LedgerFlow API is unavailable", ""),
      );
    } finally {
      setPending(false);
    }
  }

  async function enterShowcase() {
    setPending(true);
    setError(null);
    try {
      await apiRequest<Session>("/v1/auth/showcase", { method: "POST" });
      router.replace("/");
    } catch (caught) {
      setError(
        caught instanceof ApiError
          ? caught
          : new ApiError(503, "api_unavailable", "LedgerFlow API is unavailable", ""),
      );
    } finally {
      setPending(false);
    }
  }

  return (
    <main className="login-page">
      <a className="skip-link" href="#login-form">
        Skip to sign in
      </a>
      <div className="login-theme">
        <ThemeToggle />
      </div>
      <section className="login-card">
        <div className="brand login-brand">
          <span className="brand-mark" aria-hidden="true">
            L
          </span>
          <span>LedgerFlow</span>
        </div>
        <div className="simulation-pill">
          <span className="simulation-dot" aria-hidden="true" />
          Simulation <span className="pill-divider">·</span> GBP
        </div>
        <h1>Sign in</h1>
        <p className="page-subtitle">Access your local payment operations workspace.</p>
        {reason === "expired" ? (
          <p className="inline-notice" role="status">
            Your session expired. Sign in again to continue.
          </p>
        ) : reason === "signed-out" ? (
          <p className="inline-notice" role="status">
            Sign in to open the requested page.
          </p>
        ) : null}
        {error ? (
          <ErrorState
            title="Sign in failed"
            message={error.message}
            correlationId={error.correlationId || undefined}
          />
        ) : null}
        <form id="login-form" onSubmit={submit}>
          <TextField
            label="Username"
            autoComplete="username"
            value={username}
            onChange={(event) => setUsername(event.target.value)}
            required
            autoFocus
          />
          <TextField
            label="Password"
            type="password"
            autoComplete="current-password"
            value={password}
            onChange={(event) => setPassword(event.target.value)}
            required
          />
          <Button type="submit" disabled={pending}>
            {pending ? "Signing in…" : "Sign in"}
          </Button>
        </form>
        <div className="showcase-entry">
          <p>Need read-only access?</p>
          <Button
            type="button"
            className="button-secondary"
            disabled={pending}
            onClick={enterShowcase}
          >
            Open read-only showcase
          </Button>
        </div>
        <p className="login-footnote">
          Local simulator only. No real payment credentials or funds are used.
        </p>
      </section>
    </main>
  );
}
