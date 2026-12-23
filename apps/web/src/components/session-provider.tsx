"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";
import { usePathname, useRouter } from "next/navigation";
import { ApiError, apiRequest } from "@/lib/api-client";
import type { Membership, Session } from "@/lib/api-types";
import { AppShell } from "@/components/app-shell";
import { ErrorState, EmptyState } from "@/components/ui";

type SessionContextValue = {
  session: Session;
  merchant: Membership | null;
  csrfToken: string;
  permissions: string[];
  hasPermission: (permission: string) => boolean;
  updateSession: (session: Session | null) => void;
  refreshSession: () => void;
};
const SessionContext = createContext<SessionContextValue | null>(null);
let sessionLookup: Promise<Session> | null = null;

function lookupSession(): Promise<Session> {
  sessionLookup ??= apiRequest<Session>("/v1/auth/me");
  return sessionLookup;
}

export function resetSessionLookup() {
  sessionLookup = null;
}

export function useSessionContext(): SessionContextValue {
  const value = useContext(SessionContext);
  if (!value) throw new Error("Session context is unavailable");
  return value;
}

type LiveStatus = "Live" | "Polling" | "Offline";
type LiveContextValue = { status: LiveStatus; revision: number };
const LiveContext = createContext<LiveContextValue>({ status: "Offline", revision: 0 });
export function useLiveStatus(): LiveContextValue {
  return useContext(LiveContext);
}

function currentMerchantId(pathname: string): string | null {
  return /^\/m\/([^/]+)/.exec(pathname)?.[1] ?? null;
}

export function SessionProvider({ children }: { children: ReactNode }) {
  const router = useRouter();
  const pathname = usePathname();
  const [session, setSession] = useState<Session | null>(null);
  const [loadError, setLoadError] = useState<ApiError | null>(null);
  const [revision, setRevision] = useState(0);
  const [liveMerchantId, setLiveMerchantId] = useState<string | null>(null);
  const [browserOnline, setBrowserOnline] = useState(true);
  const merchantId = currentMerchantId(pathname);

  useEffect(() => {
    let mounted = true;
    lookupSession()
      .then((result) => {
        if (mounted) {
          setSession(result);
          setLoadError(null);
        }
      })
      .catch((error: unknown) => {
        resetSessionLookup();
        if (!mounted) return;
        const failure =
          error instanceof ApiError
            ? error
            : new ApiError(503, "api_unavailable", "LedgerFlow API is unavailable", "");
        setLoadError(failure);
        if (failure.status === 401)
          router.replace(`/login?reason=signed-out&returnTo=${encodeURIComponent(pathname)}`);
      });
    return () => {
      mounted = false;
    };
    // A layout stays mounted across dashboard navigation; this is one session lookup per tab.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    function expire() {
      resetSessionLookup();
      setSession(null);
      router.replace(
        `/login?reason=expired&returnTo=${encodeURIComponent(pathname + window.location.search)}`,
      );
    }
    window.addEventListener("ledgerflow:unauthorized", expire);
    return () => window.removeEventListener("ledgerflow:unauthorized", expire);
  }, [pathname, router]);

  useEffect(() => {
    const refreshNetwork = () => setBrowserOnline(navigator.onLine);
    window.addEventListener("online", refreshNetwork);
    window.addEventListener("offline", refreshNetwork);
    refreshNetwork();
    return () => {
      window.removeEventListener("online", refreshNetwork);
      window.removeEventListener("offline", refreshNetwork);
    };
  }, []);

  const merchant = session?.memberships.find((item) => item.merchant_id === merchantId) ?? null;
  useEffect(() => {
    if (!merchantId) return;
    let disposed = false;
    let terminal = false;
    let streamOpen = false;
    let retry = 0;
    let retryTimer: ReturnType<typeof setTimeout> | null = null;
    let source: EventSource | null = null;
    let changeTimer: ReturnType<typeof setTimeout> | null = null;
    const endpoint = `/api/lf/v1/merchants/${encodeURIComponent(merchantId)}/events`;

    function setPolling() {
      if (!disposed) setLiveMerchantId(null);
    }

    function retryConnection() {
      if (disposed || terminal || retryTimer) return;
      setPolling();
      const delay = Math.min(1000 * 2 ** retry, 30_000);
      retry += 1;
      retryTimer = setTimeout(() => {
        retryTimer = null;
        connect();
      }, delay);
    }

    async function checkSession() {
      try {
        const current = await apiRequest<Session>("/v1/auth/me");
        if (!disposed) setSession(current);
      } catch {
        // apiRequest emits the existing unauthorized event for a 401; other failures remain polling.
      }
    }

    function connect() {
      if (disposed || terminal) return;
      source?.close();
      const next = new EventSource(endpoint, { withCredentials: true });
      source = next;
      next.onopen = () => {
        if (disposed || source !== next) return;
        streamOpen = true;
        retry = 0;
        setLiveMerchantId(merchantId);
        // Re-read all active screens after a reconnect to close any event gap.
        setRevision((value) => value + 1);
      };
      next.addEventListener("change", () => {
        // One operation writes several events; read the screen once for all of them.
        if (disposed || source !== next || changeTimer) return;
        changeTimer = setTimeout(() => {
          changeTimer = null;
          if (!disposed) setRevision((value) => value + 1);
        }, 300);
      });
      next.addEventListener("closed", (event) => {
        if (disposed || source !== next) return;
        next.close();
        streamOpen = false;
        setPolling();
        const data = (event as MessageEvent<string>).data;
        let reason = "duration";
        try {
          const parsed: unknown = JSON.parse(data);
          if (
            parsed &&
            typeof parsed === "object" &&
            "reason" in parsed &&
            typeof parsed.reason === "string"
          )
            reason = parsed.reason;
        } catch {
          // An unrecognised close body is treated as a recoverable duration close.
        }
        if (reason === "session" || reason === "membership") {
          terminal = true;
          void checkSession();
        } else {
          // onopen has just reset the delay; a full server must not be asked every second.
          if (reason === "capacity") retry = 4;
          retryConnection();
        }
      });
      next.onerror = () => {
        if (disposed || source !== next) return;
        next.close();
        streamOpen = false;
        retryConnection();
      };
    }

    connect();
    const poll = setInterval(() => {
      if (!disposed && !streamOpen) setRevision((value) => value + 1);
    }, 5000);
    return () => {
      disposed = true;
      source?.close();
      if (retryTimer) clearTimeout(retryTimer);
      if (changeTimer) clearTimeout(changeTimer);
      clearInterval(poll);
    };
    // A single stream is owned by the current merchant.
  }, [merchantId]);

  const updateSession = useCallback((next: Session | null) => {
    if (!next) resetSessionLookup();
    setSession(next);
    setLoadError(null);
  }, []);
  // Memberships change while signed in, for example when a demo run creates its own merchant.
  const refreshSession = useCallback(() => {
    resetSessionLookup();
    lookupSession()
      .then(setSession)
      .catch(() => resetSessionLookup());
  }, []);
  const permissions = merchant?.permissions;
  const contextValue = useMemo<SessionContextValue | null>(
    () =>
      session
        ? {
            session,
            merchant,
            csrfToken: session.csrf_token,
            permissions: permissions ?? [],
            hasPermission: (permission: string) => permissions?.includes(permission) ?? false,
            updateSession,
            refreshSession,
          }
        : null,
    [merchant, permissions, refreshSession, session, updateSession],
  );
  const liveStatus: LiveStatus = !browserOnline
    ? "Offline"
    : merchant && liveMerchantId === merchant.merchant_id
      ? "Live"
      : merchant
        ? "Polling"
        : "Offline";

  if (!session) {
    return loadError ? (
      <main className="session-loading">
        <ErrorState
          title="Session unavailable"
          message={loadError.message}
          correlationId={loadError.correlationId || undefined}
        />
        <button
          className="button"
          type="button"
          onClick={() => {
            setLoadError(null);
            setSession(null);
            window.location.reload();
          }}
        >
          Try again
        </button>
      </main>
    ) : (
      <main className="session-loading" aria-live="polite">
        Loading session…
      </main>
    );
  }

  const pathMerchantId = currentMerchantId(pathname);
  const resolvedMerchant =
    session.memberships.find((item) => item.merchant_id === pathMerchantId) ?? null;
  let content = children;
  if (session.memberships.length === 0) {
    content = (
      <EmptyState title="No merchant assigned">
        Your account has no merchant membership. Ask an owner to add you before opening payment
        records.
      </EmptyState>
    );
  } else if (pathMerchantId && !resolvedMerchant) {
    content = (
      <EmptyState title="Merchant not available">
        This merchant is not included in your session. Choose an assigned merchant to continue.
      </EmptyState>
    );
  }

  return (
    <SessionContext.Provider value={contextValue}>
      <LiveContext.Provider value={{ status: liveStatus, revision }}>
        <AppShell
          userName={session.user.username}
          merchant={resolvedMerchant}
          memberships={session.memberships}
          sessionKind={session.session_kind}
          csrfToken={session.csrf_token}
          onSessionChange={updateSession}
        >
          {content}
        </AppShell>
      </LiveContext.Provider>
    </SessionContext.Provider>
  );
}
