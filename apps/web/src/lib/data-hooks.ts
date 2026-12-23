"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { apiRequest, ApiError } from "@/lib/api-client";
import { usePathname } from "next/navigation";
import { createIntent, type Intent } from "@/lib/api-client";

type Snapshot<T> = { path: string | null; data?: T; error?: ApiError; loading: boolean };

export function useApiData<T>(path: string | null, refreshKey: number | string = 0) {
  const [snapshot, setSnapshot] = useState<Snapshot<T>>({ path: null, loading: false });
  const active = useRef<{ path: string; controller: AbortController } | null>(null);
  const currentPath = useRef<string | null>(null);
  const generation = useRef(0);
  const lastStartedAt = useRef(0);
  const refreshQueued = useRef(false);
  const refreshTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const seenRefresh = useRef<{ path: string | null; value: number | string }>({
    path: null,
    value: refreshKey,
  });
  const latestRefreshKey = useRef(refreshKey);
  const queueRef = useRef<(target: string) => void>(() => undefined);

  const run = useCallback((target: string) => {
    if (currentPath.current !== target) return;
    if (active.current?.path === target) {
      refreshQueued.current = true;
      return;
    }
    refreshQueued.current = false;
    const controller = new AbortController();
    const request = { path: target, controller };
    active.current = request;
    lastStartedAt.current = Date.now();
    setSnapshot((previous) => ({
      path: target,
      data: previous.path === target ? previous.data : undefined,
      loading: true,
    }));
    apiRequest<T>(target, { signal: controller.signal })
      .then((data) => {
        if (!controller.signal.aborted && currentPath.current === target)
          setSnapshot({ path: target, data, loading: false });
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted || currentPath.current !== target) return;
        const safeError =
          error instanceof ApiError
            ? error
            : new ApiError(503, "api_unavailable", "LedgerFlow API is unavailable", "");
        setSnapshot((previous) => ({
          path: target,
          data: previous.path === target ? previous.data : undefined,
          error: safeError,
          loading: false,
        }));
      })
      .finally(() => {
        if (active.current !== request) return;
        active.current = null;
        if (refreshQueued.current && currentPath.current === target) queueRef.current(target);
      });
  }, []);

  const queue = useCallback(
    (target: string) => {
      if (currentPath.current !== target) return;
      if (active.current?.path === target) {
        refreshQueued.current = true;
        return;
      }
      const wait = Math.max(0, 1250 - (Date.now() - lastStartedAt.current));
      if (wait === 0) {
        run(target);
        return;
      }
      if (refreshTimer.current) return;
      refreshTimer.current = setTimeout(() => {
        refreshTimer.current = null;
        if (currentPath.current === target && refreshQueued.current) run(target);
      }, wait);
    },
    [run],
  );
  useEffect(() => {
    latestRefreshKey.current = refreshKey;
    queueRef.current = queue;
  }, [queue, refreshKey]);

  useEffect(() => {
    const pathGeneration = ++generation.current;
    if (currentPath.current !== path) {
      active.current?.controller.abort();
      active.current = null;
      if (refreshTimer.current) clearTimeout(refreshTimer.current);
      refreshTimer.current = null;
      refreshQueued.current = false;
      currentPath.current = path;
      seenRefresh.current = { path, value: latestRefreshKey.current };
      lastStartedAt.current = 0;
      if (path)
        queueMicrotask(() => {
          if (generation.current === pathGeneration && currentPath.current === path) run(path);
        });
    }
    return () => {
      if (generation.current === pathGeneration) generation.current += 1;
      if (currentPath.current !== path) return;
      active.current?.controller.abort();
      active.current = null;
      currentPath.current = null;
      if (refreshTimer.current) clearTimeout(refreshTimer.current);
      refreshTimer.current = null;
      refreshQueued.current = false;
    };
  }, [path, run]);

  useEffect(() => {
    if (!path) return;
    if (seenRefresh.current.path !== path) {
      seenRefresh.current = { path, value: refreshKey };
      return;
    }
    if (seenRefresh.current.value === refreshKey) return;
    seenRefresh.current = { path, value: refreshKey };
    refreshQueued.current = true;
    queue(path);
  }, [path, queue, refreshKey]);

  const refetch = useCallback(() => {
    if (!currentPath.current) return;
    refreshQueued.current = true;
    queue(currentPath.current);
  }, [queue]);
  const current = snapshot.path === path;
  return {
    data: current ? snapshot.data : undefined,
    error: current ? snapshot.error : undefined,
    loading: Boolean(path) && (!current || snapshot.loading),
    refetch,
  };
}

export function merchantPath(merchantId: string, suffix: string): string {
  return `/v1/merchants/${encodeURIComponent(merchantId)}/${suffix.replace(/^\//, "")}`;
}

export function useAddressQuery() {
  const pathname = usePathname();
  const [search, setSearch] = useState("");
  useEffect(() => {
    const sync = () => setSearch(window.location.search);
    sync();
    window.addEventListener("popstate", sync);
    return () => window.removeEventListener("popstate", sync);
  }, [pathname]);
  const params = useMemo(() => new URLSearchParams(search), [search]);
  const update = useCallback(
    (changes: Record<string, string | null>, mode: "push" | "replace" = "push") => {
      const next = new URLSearchParams(window.location.search);
      for (const [key, value] of Object.entries(changes)) {
        if (value === null || value === "") next.delete(key);
        else next.set(key, value);
      }
      const query = next.toString();
      const address = `${pathname}${query ? `?${query}` : ""}`;
      if (mode === "push") window.history.pushState(null, "", address);
      else window.history.replaceState(null, "", address);
      setSearch(query ? `?${query}` : "");
    },
    [pathname],
  );
  return { params, update };
}

export function useLiveApiData<T>(path: string | null, revision: number) {
  return useApiData<T>(path, revision);
}

export function useIntentKey() {
  const intent = useRef<Intent | null>(null);
  const getIntent = useCallback(() => {
    intent.current ??= createIntent();
    return intent.current;
  }, []);
  const edited = useCallback(() => {
    intent.current = null;
  }, []);
  return { getIntent, edited };
}
