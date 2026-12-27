import { useCallback, useEffect, useRef, useState } from 'react';
import { useAuth } from '@/context/AuthContext';
import { ApiClientError } from '@/lib/apiClient';
import type { OpsDelaysResponse, OpsMetricsResponse, SurgeSnapshot } from '@/types/ops';

const AUTO_REFRESH_INTERVAL_MS = 15_000;

export interface SectionState<T> {
  data: T | null;
  isLoading: boolean;
  errorStatus: number | null;
  errorMessage: string | null;
  lastUpdatedAt: Date | null;
}

function emptySection<T>(): SectionState<T> {
  return {
    data: null,
    isLoading: false,
    errorStatus: null,
    errorMessage: null,
    lastUpdatedAt: null,
  };
}

function extractError(err: unknown, fallback: string): { status: number | null; message: string; retryAfterSec: number | null } {
  if (err instanceof ApiClientError) {
    if (err.status === 429) {
      const retryAfterSec =
        typeof err.details?.retry_after_seconds === 'number' ? err.details.retry_after_seconds : 30;
      return {
        status: 429,
        message: `Rate limited (HTTP 429). Next allowed retry in ~${retryAfterSec}s.`,
        retryAfterSec,
      };
    }
    return { status: err.status || null, message: `${err.code}: ${err.message}`, retryAfterSec: null };
  }
  return {
    status: null,
    message: err instanceof Error ? err.message : fallback,
    retryAfterSec: null,
  };
}

export function useOpsDashboard(isAdmin: boolean) {
  const { authorizedFetch } = useAuth();
  const [metrics, setMetrics] = useState<SectionState<OpsMetricsResponse>>(emptySection);
  const [surge, setSurge] = useState<SectionState<SurgeSnapshot>>(emptySection);
  const [delays, setDelays] = useState<SectionState<OpsDelaysResponse>>(emptySection);
  const [delaysLimit, setDelaysLimit] = useState(100);
  const [autoRefresh, setAutoRefresh] = useState(false);

  const metricsInFlight = useRef(false);
  const surgeInFlight = useRef(false);
  const delaysInFlight = useRef(false);
  const rateLimitUntilRef = useRef(0);

  const fetchMetrics = useCallback(
    async (hydrateSurge = true) => {
      if (!isAdmin || metricsInFlight.current || Date.now() < rateLimitUntilRef.current) {
        return;
      }
      metricsInFlight.current = true;
      setMetrics((prev) => ({ ...prev, isLoading: true, errorMessage: null, errorStatus: null }));
      try {
        const data = await authorizedFetch<OpsMetricsResponse>('/api/support/ops/metrics', { method: 'GET' });
        const now = new Date();
        setMetrics({ data, isLoading: false, errorStatus: null, errorMessage: null, lastUpdatedAt: now });
        // Reuse the backend's embedded SurgeSnapshot to avoid a duplicate /ops/surge request on unified refreshes.
        if (hydrateSurge && data.surge) {
          setSurge({ data: data.surge, isLoading: false, errorStatus: null, errorMessage: null, lastUpdatedAt: now });
        }
      } catch (err) {
        const parsed = extractError(err, 'Unable to fetch operational metrics.');
        if (parsed.retryAfterSec) {
          rateLimitUntilRef.current = Date.now() + parsed.retryAfterSec * 1000;
        }
        setMetrics((prev) => ({ ...prev, isLoading: false, errorStatus: parsed.status, errorMessage: parsed.message }));
      } finally {
        metricsInFlight.current = false;
      }
    },
    [isAdmin, authorizedFetch],
  );

  const fetchSurge = useCallback(async () => {
    if (!isAdmin || surgeInFlight.current || Date.now() < rateLimitUntilRef.current) {
      return;
    }
    surgeInFlight.current = true;
    setSurge((prev) => ({ ...prev, isLoading: true, errorMessage: null, errorStatus: null }));
    try {
      const data = await authorizedFetch<SurgeSnapshot>('/api/support/ops/surge', { method: 'GET' });
      setSurge({ data, isLoading: false, errorStatus: null, errorMessage: null, lastUpdatedAt: new Date() });
    } catch (err) {
      const parsed = extractError(err, 'Unable to fetch surge snapshot.');
      if (parsed.retryAfterSec) {
        rateLimitUntilRef.current = Date.now() + parsed.retryAfterSec * 1000;
      }
      setSurge((prev) => ({ ...prev, isLoading: false, errorStatus: parsed.status, errorMessage: parsed.message }));
    } finally {
      surgeInFlight.current = false;
    }
  }, [isAdmin, authorizedFetch]);

  const fetchDelays = useCallback(
    async (limitOverride?: number) => {
      if (!isAdmin || delaysInFlight.current || Date.now() < rateLimitUntilRef.current) {
        return;
      }
      const targetLimit = limitOverride ?? delaysLimit;
      delaysInFlight.current = true;
      setDelays((prev) => ({ ...prev, isLoading: true, errorMessage: null, errorStatus: null }));
      try {
        const data = await authorizedFetch<OpsDelaysResponse>(`/api/support/ops/delays?limit=${targetLimit}`, {
          method: 'GET',
        });
        setDelays({ data, isLoading: false, errorStatus: null, errorMessage: null, lastUpdatedAt: new Date() });
      } catch (err) {
        const parsed = extractError(err, 'Unable to fetch delayed orders.');
        if (parsed.retryAfterSec) {
          rateLimitUntilRef.current = Date.now() + parsed.retryAfterSec * 1000;
        }
        setDelays((prev) => ({ ...prev, isLoading: false, errorStatus: parsed.status, errorMessage: parsed.message }));
      } finally {
        delaysInFlight.current = false;
      }
    },
    [isAdmin, authorizedFetch, delaysLimit],
  );

  const refreshAll = useCallback(() => {
    void Promise.allSettled([fetchMetrics(true), fetchDelays()]);
  }, [fetchMetrics, fetchDelays]);

  // Reset state when not admin; fetch once when admin becomes active.
  useEffect(() => {
    if (!isAdmin) {
      setMetrics(emptySection());
      setSurge(emptySection());
      setDelays(emptySection());
      setAutoRefresh(false);
      rateLimitUntilRef.current = 0;
      return;
    }
    refreshAll();
  }, [isAdmin, refreshAll]);

  // Single shared polling timer for the entire Operations Dashboard.
  useEffect(() => {
    if (!isAdmin || !autoRefresh) {
      return;
    }
    const id = window.setInterval(() => {
      if (document.visibilityState === 'visible') {
        refreshAll();
      }
    }, AUTO_REFRESH_INTERVAL_MS);
    return () => window.clearInterval(id);
  }, [isAdmin, autoRefresh, refreshAll]);

  const handleSetDelaysLimit = useCallback(
    (nextLimit: number) => {
      setDelaysLimit(nextLimit);
      if (isAdmin) {
        void fetchDelays(nextLimit);
      }
    },
    [isAdmin, fetchDelays],
  );

  const isAnyLoading = metrics.isLoading || surge.isLoading || delays.isLoading;

  return {
    metrics,
    surge,
    delays,
    delaysLimit,
    setDelaysLimit: handleSetDelaysLimit,
    autoRefresh,
    setAutoRefresh,
    isAnyLoading,
    refreshAll,
    refreshMetrics: () => void fetchMetrics(true),
    refreshSurge: () => void fetchSurge(),
    refreshDelays: () => void fetchDelays(),
  };
}
