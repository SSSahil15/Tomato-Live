import { useCallback, useEffect, useRef, useState } from 'react';
import { apiUrl } from '@/lib/apiUrl';
import type {
  BackendHealthSnapshot,
  BackendHealthState,
  HealthResponse,
  ReadyResponse,
} from '@/types/health';

const POLL_INTERVAL_MS = 30_000;
const REQUEST_TIMEOUT_MS = 5_000;

interface InternalState {
  apiState: BackendHealthState;
  databaseState: BackendHealthState;
  redisState: BackendHealthState;
  overallState: BackendHealthState;
  serviceName: string | null;
  evalMode: boolean | null;
  lastCheckedAt: Date | null;
  errorMessage: string | null;
  isRefreshing: boolean;
}

const INITIAL_STATE: InternalState = {
  apiState: 'checking',
  databaseState: 'checking',
  redisState: 'checking',
  overallState: 'checking',
  serviceName: null,
  evalMode: null,
  lastCheckedAt: null,
  errorMessage: null,
  isRefreshing: false,
};

async function fetchWithTimeout(url: string, signal: AbortSignal): Promise<Response> {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
  const onParentAbort = () => controller.abort();
  signal.addEventListener('abort', onParentAbort, { once: true });

  try {
    return await fetch(url, {
      method: 'GET',
      headers: { Accept: 'application/json' },
      cache: 'no-store',
      signal: controller.signal,
    });
  } finally {
    window.clearTimeout(timer);
    signal.removeEventListener('abort', onParentAbort);
  }
}

function classifyError(error: unknown): { state: BackendHealthState; message: string } {
  if (error instanceof DOMException && error.name === 'AbortError') {
    return { state: 'disconnected', message: 'Request timed out after 5 seconds.' };
  }
  if (error instanceof TypeError) {
    return { state: 'disconnected', message: 'Unable to reach backend API.' };
  }
  return { state: 'error', message: error instanceof Error ? error.message : 'Unexpected health check error.' };
}

function mapCheckState(value: string | undefined): BackendHealthState {
  if (value === 'ok') {
    return 'healthy';
  }
  if (value === 'unavailable') {
    return 'degraded';
  }
  return 'error';
}

export function useBackendHealth(): BackendHealthSnapshot {
  const [state, setState] = useState<InternalState>(INITIAL_STATE);
  const activeControllerRef = useRef<AbortController | null>(null);

  const runCheck = useCallback(async () => {
    activeControllerRef.current?.abort();
    const controller = new AbortController();
    activeControllerRef.current = controller;

    setState((prev) => ({
      ...prev,
      isRefreshing: true,
      errorMessage: prev.lastCheckedAt ? prev.errorMessage : null,
    }));

    let apiState: BackendHealthState = 'checking';
    let serviceName: string | null = null;
    let evalMode: boolean | null = null;
    let databaseState: BackendHealthState = 'checking';
    let redisState: BackendHealthState = 'checking';
    let errorMessage: string | null = null;

    const [healthRes, readyRes] = await Promise.allSettled([
      fetchWithTimeout(apiUrl('/health'), controller.signal),
      fetchWithTimeout(apiUrl('/ready'), controller.signal),
    ]);

    if (controller.signal.aborted) {
      return;
    }

    if (healthRes.status === 'fulfilled') {
      const res = healthRes.value;
      if (res.ok) {
        try {
          const data = (await res.json()) as Partial<HealthResponse>;
          apiState = data.status === 'ok' ? 'healthy' : 'degraded';
          serviceName = typeof data.service === 'string' ? data.service : null;
          evalMode = typeof data.eval_mode === 'boolean' ? data.eval_mode : null;
        } catch {
          apiState = 'error';
          errorMessage = 'Invalid JSON received from /health.';
        }
      } else {
        apiState = 'error';
        errorMessage = `/health returned HTTP ${res.status}.`;
      }
    } else {
      const classified = classifyError(healthRes.reason);
      apiState = classified.state;
      errorMessage = classified.message;
    }

    if (readyRes.status === 'fulfilled') {
      const res = readyRes.value;
      if (res.ok || res.status === 503) {
        try {
          const data = (await res.json()) as Partial<ReadyResponse>;
          databaseState = mapCheckState(data.checks?.database);
          redisState = mapCheckState(data.checks?.redis);
          if (res.status === 503 && !errorMessage) {
            errorMessage = 'One or more dependencies reported unavailable.';
          }
        } catch {
          databaseState = 'error';
          redisState = 'error';
          errorMessage = errorMessage ?? 'Invalid JSON received from /ready.';
        }
      } else {
        databaseState = 'error';
        redisState = 'error';
        errorMessage = errorMessage ?? `/ready returned HTTP ${res.status}.`;
      }
    } else {
      const classified = classifyError(readyRes.reason);
      databaseState = classified.state;
      redisState = classified.state;
      errorMessage = errorMessage ?? classified.message;
    }

    const states = [apiState, databaseState, redisState];
    let overallState: BackendHealthState = 'healthy';
    if (states.every((s) => s === 'disconnected')) {
      overallState = 'disconnected';
    } else if (states.some((s) => s === 'disconnected')) {
      overallState = 'degraded';
    } else if (states.some((s) => s === 'error')) {
      overallState = 'error';
    } else if (states.some((s) => s === 'degraded')) {
      overallState = 'degraded';
    }

    setState({
      apiState,
      databaseState,
      redisState,
      overallState,
      serviceName,
      evalMode,
      lastCheckedAt: new Date(),
      errorMessage,
      isRefreshing: false,
    });
  }, []);

  useEffect(() => {
    void runCheck();

    const intervalId = window.setInterval(() => {
      if (document.visibilityState === 'visible') {
        void runCheck();
      }
    }, POLL_INTERVAL_MS);

    const onVisibilityChange = () => {
      if (document.visibilityState === 'visible') {
        void runCheck();
      }
    };
    document.addEventListener('visibilitychange', onVisibilityChange);

    return () => {
      window.clearInterval(intervalId);
      document.removeEventListener('visibilitychange', onVisibilityChange);
      activeControllerRef.current?.abort();
    };
  }, [runCheck]);

  return {
    ...state,
    refresh: () => {
      void runCheck();
    },
  };
}
