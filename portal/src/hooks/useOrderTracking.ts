import { useCallback, useEffect, useRef, useState } from 'react';
import { useAuth } from '@/context/AuthContext';
import { apiUrl } from '@/lib/apiUrl';
import { SseParser } from '@/lib/sseParser';
import type { ApiErrorEnvelope } from '@/types/auth';
import type {
  OrderTrackingSummary,
  RiderLocationView,
  SseConnectionState,
  TrackingEvent,
} from '@/types/tracking';

const MAX_RETRIES = 5;
const BASE_BACKOFF_MS = 1_000;
const MAX_BACKOFF_MS = 15_000;
const MAX_RETRY_AFTER_MS = 60_000;
const MAX_EVENTS_KEPT = 200;

export function parseRetryAfterMs(headerValue: string | null): number | null {
  if (!headerValue) {
    return null;
  }
  const trimmed = headerValue.trim();
  if (!trimmed) {
    return null;
  }
  if (/^\d+$/.test(trimmed)) {
    const secs = Number(trimmed);
    if (Number.isFinite(secs) && secs >= 0) {
      return Math.min(Math.max(secs * 1_000, 1_000), MAX_RETRY_AFTER_MS);
    }
  }
  const dateMs = Date.parse(trimmed);
  if (Number.isFinite(dateMs)) {
    const delta = dateMs - Date.now();
    return Math.min(Math.max(delta, 1_000), MAX_RETRY_AFTER_MS);
  }
  return null;
}

function extractLocation(raw: unknown): RiderLocationView | null {
  if (!raw || typeof raw !== 'object') {
    return null;
  }
  const obj = raw as Record<string, unknown>;
  const lat = typeof obj.lat === 'number' ? obj.lat : null;
  const lng = typeof obj.lng === 'number' ? obj.lng : null;
  if (lat === null || lng === null) {
    return null;
  }
  return {
    riderId: typeof obj.rider_id === 'string' ? obj.rider_id : null,
    lat,
    lng,
    lastSeenAt: typeof obj.last_seen_at === 'string' ? obj.last_seen_at : null,
    isStale: typeof obj.is_stale === 'boolean' ? obj.is_stale : null,
    locationSource: typeof obj.location_source === 'string' ? obj.location_source : null,
  };
}

function applyEventToSummary(
  prev: OrderTrackingSummary,
  eventName: string,
  payload: Record<string, unknown> | null,
): OrderTrackingSummary {
  if (!payload) {
    return prev;
  }

  const next: OrderTrackingSummary = { ...prev };

  if (typeof payload.id === 'string') {
    next.orderId = payload.id;
  } else if (typeof payload.order_id === 'string') {
    next.orderId = payload.order_id;
  }
  if (typeof payload.status === 'string') {
    next.status = payload.status;
  }
  if (typeof payload.payment_status === 'string') {
    next.paymentStatus = payload.payment_status;
  }
  if (typeof payload.assigned_rider_id === 'string') {
    next.assignedRiderId = payload.assigned_rider_id;
  } else if (typeof payload.rider_id === 'string' && (eventName === 'rider_assigned' || eventName === 'location_update')) {
    next.assignedRiderId = payload.rider_id;
  }
  if (typeof payload.eta_seconds === 'number' || payload.eta_seconds === null) {
    next.etaSeconds = payload.eta_seconds;
  }

  if (eventName === 'location_update') {
    const loc = extractLocation(payload);
    if (loc) {
      next.riderLocation = loc;
    }
  } else if ('rider_location' in payload) {
    const loc = extractLocation(payload.rider_location);
    if (loc) {
      next.riderLocation = loc;
    }
  }

  return next;
}

const EMPTY_SUMMARY: OrderTrackingSummary = {
  orderId: null,
  status: null,
  paymentStatus: null,
  assignedRiderId: null,
  etaSeconds: null,
  riderLocation: null,
};

export function useOrderTracking() {
  const { token, handleUnauthorized } = useAuth();
  const [connectionState, setConnectionState] = useState<SseConnectionState>('idle');
  const [activeOrderId, setActiveOrderId] = useState<string | null>(null);
  const [events, setEvents] = useState<TrackingEvent[]>([]);
  const [summary, setSummary] = useState<OrderTrackingSummary>(EMPTY_SUMMARY);
  const [lastEventAt, setLastEventAt] = useState<string | null>(null);
  const [lastHeartbeatAt, setLastHeartbeatAt] = useState<string | null>(null);
  const [heartbeatCount, setHeartbeatCount] = useState(0);
  const [retryAttempt, setRetryAttempt] = useState(0);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  const abortControllerRef = useRef<AbortController | null>(null);
  const retryTimerRef = useRef<number | null>(null);
  const runIdRef = useRef(0);
  const tokenRef = useRef<string | null>(token);
  const prevTokenRef = useRef<string | null>(token);
  tokenRef.current = token;

  const cleanupTimersAndAbort = useCallback(() => {
    if (retryTimerRef.current !== null) {
      window.clearTimeout(retryTimerRef.current);
      retryTimerRef.current = null;
    }
    if (abortControllerRef.current) {
      abortControllerRef.current.abort();
      abortControllerRef.current = null;
    }
  }, []);

  const stop = useCallback(() => {
    runIdRef.current += 1;
    cleanupTimersAndAbort();
    setRetryAttempt(0);
    setConnectionState((prev) => (prev === 'idle' ? 'idle' : 'disconnected'));
  }, [cleanupTimersAndAbort]);

  const connectInternal = useCallback(
    async (orderId: string, myRunId: number, attempt: number) => {
      if (runIdRef.current !== myRunId) {
        return;
      }

      const currentToken = tokenRef.current;
      if (!currentToken) {
        setConnectionState('auth_required');
        setErrorMessage('Sign in first so an Authorization Bearer token can be attached.');
        return;
      }

      cleanupTimersAndAbort();
      const controller = new AbortController();
      abortControllerRef.current = controller;

      setRetryAttempt(attempt);
      setConnectionState(attempt === 0 ? 'connecting' : 'reconnecting');
      setErrorMessage(null);

      const url = apiUrl(`/api/orders/${encodeURIComponent(orderId)}/track`);

      try {
        const response = await fetch(url, {
          method: 'GET',
          headers: {
            Accept: 'text/event-stream',
            Authorization: `Bearer ${currentToken}`,
          },
          cache: 'no-store',
          signal: controller.signal,
        });

        if (runIdRef.current !== myRunId || controller.signal.aborted) {
          return;
        }

        if (!response.ok) {
          let detail = `HTTP ${response.status}`;
          try {
            const errJson = (await response.json()) as ApiErrorEnvelope;
            if (errJson.error?.message) {
              detail = `${errJson.error.code ?? response.status}: ${errJson.error.message}`;
            }
          } catch {
            // Leave generic status detail
          }

          if (response.status === 401) {
            handleUnauthorized(`Session invalid or expired (${detail}). Please sign in again.`);
            setConnectionState('auth_required');
            setErrorMessage(`Session invalid or expired (${detail}). Please sign in again.`);
            return;
          }
          if (response.status === 403 || response.status === 404 || (response.status >= 400 && response.status < 500 && response.status !== 429)) {
            setConnectionState('error');
            setErrorMessage(detail);
            return;
          }

          // Retryable: 429 or 5xx (respect server Retry-After header when provided)
          if (attempt < MAX_RETRIES) {
            const retryAfterMs =
              response.status === 429 || response.status === 503
                ? parseRetryAfterMs(response.headers.get('Retry-After'))
                : null;
            const delay = retryAfterMs ?? Math.min(BASE_BACKOFF_MS * 2 ** attempt, MAX_BACKOFF_MS);
            setConnectionState('reconnecting');
            setErrorMessage(`${detail}. Retrying in ${Math.round(delay / 1000)}s…`);
            retryTimerRef.current = window.setTimeout(() => {
              void connectInternal(orderId, myRunId, attempt + 1);
            }, delay);
            return;
          }

          setConnectionState('error');
          setErrorMessage(`Failed after ${MAX_RETRIES} retries (${detail}).`);
          return;
        }

        if (!response.body) {
          setConnectionState('error');
          setErrorMessage('Streaming response body is unavailable in this browser.');
          return;
        }

        setConnectionState('connected');
        setRetryAttempt(0);

        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        const parser = new SseParser();

        try {
          while (runIdRef.current === myRunId && !controller.signal.aborted) {
            const { done, value } = await reader.read();
            if (done) {
              break;
            }
            const chunk = decoder.decode(value, { stream: true });
            const frames = parser.push(chunk);
            for (const frame of frames) {
              const ts = new Date().toISOString();
              if (frame.type === 'comment') {
                setLastHeartbeatAt(ts);
                setHeartbeatCount((c) => c + 1);
                continue;
              }
              let parsed: Record<string, unknown> | null = null;
              try {
                const json = JSON.parse(frame.data) as unknown;
                if (json && typeof json === 'object' && !Array.isArray(json)) {
                  parsed = json as Record<string, unknown>;
                }
              } catch {
                parsed = null;
              }
              const ev: TrackingEvent = {
                id: `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
                event: frame.event,
                receivedAt: ts,
                rawData: frame.data,
                data: parsed,
              };
              setLastEventAt(ts);
              setEvents((prev) => {
                const next = [...prev, ev];
                return next.length > MAX_EVENTS_KEPT ? next.slice(-MAX_EVENTS_KEPT) : next;
              });
              setSummary((prev) => applyEventToSummary(prev, frame.event, parsed));
            }
          }
        } finally {
          await reader.cancel().catch(() => {});
        }

        // Stream closed cleanly by server while still active
        if (runIdRef.current === myRunId && !controller.signal.aborted) {
          if (attempt < MAX_RETRIES) {
            const delay = Math.min(BASE_BACKOFF_MS * 2 ** attempt, MAX_BACKOFF_MS);
            setConnectionState('reconnecting');
            setErrorMessage(`Stream closed. Reconnecting in ${Math.round(delay / 1000)}s…`);
            retryTimerRef.current = window.setTimeout(() => {
              void connectInternal(orderId, myRunId, attempt + 1);
            }, delay);
          } else {
            setConnectionState('disconnected');
            setErrorMessage('Stream closed by server.');
          }
        }
      } catch (err) {
        if (runIdRef.current !== myRunId || controller.signal.aborted) {
          return;
        }
        const message = err instanceof Error ? err.message : 'Network error.';
        if (attempt < MAX_RETRIES) {
          const delay = Math.min(BASE_BACKOFF_MS * 2 ** attempt, MAX_BACKOFF_MS);
          setConnectionState('reconnecting');
          setErrorMessage(`Connection lost (${message}). Reconnecting in ${Math.round(delay / 1000)}s…`);
          retryTimerRef.current = window.setTimeout(() => {
            void connectInternal(orderId, myRunId, attempt + 1);
          }, delay);
        } else {
          setConnectionState('error');
          setErrorMessage(`Unable to maintain stream after ${MAX_RETRIES} retries (${message}).`);
        }
      }
    },
    [cleanupTimersAndAbort, handleUnauthorized],
  );

  const start = useCallback(
    (orderId: string) => {
      const trimmed = orderId.trim();
      if (!trimmed) {
        setErrorMessage('Enter a valid Order ID.');
        return;
      }
      runIdRef.current += 1;
      const myRunId = runIdRef.current;
      cleanupTimersAndAbort();
      setActiveOrderId(trimmed);
      setEvents([]);
      setSummary({ ...EMPTY_SUMMARY, orderId: trimmed });
      setLastEventAt(null);
      setLastHeartbeatAt(null);
      setHeartbeatCount(0);
      setErrorMessage(null);
      void connectInternal(trimmed, myRunId, 0);
    },
    [cleanupTimersAndAbort, connectInternal],
  );

  const reconnect = useCallback(() => {
    if (!activeOrderId) {
      return;
    }
    runIdRef.current += 1;
    const myRunId = runIdRef.current;
    cleanupTimersAndAbort();
    void connectInternal(activeOrderId, myRunId, 0);
  }, [activeOrderId, cleanupTimersAndAbort, connectInternal]);

  // Immediately abort any active SSE stream or pending retry when auth token is cleared (logout / 401).
  useEffect(() => {
    const hadToken = prevTokenRef.current !== null;
    prevTokenRef.current = token;
    if (hadToken && token === null) {
      runIdRef.current += 1;
      cleanupTimersAndAbort();
      setRetryAttempt(0);
      setConnectionState((prev) =>
        prev === 'connecting' || prev === 'connected' || prev === 'reconnecting'
          ? 'auth_required'
          : prev,
      );
      setErrorMessage((prev) => prev ?? 'Signed out. Active live stream was stopped.');
    }
  }, [token, cleanupTimersAndAbort]);

  useEffect(() => {
    return () => {
      runIdRef.current += 1;
      cleanupTimersAndAbort();
    };
  }, [cleanupTimersAndAbort]);

  return {
    connectionState,
    activeOrderId,
    events,
    summary,
    lastEventAt,
    lastHeartbeatAt,
    heartbeatCount,
    retryAttempt,
    errorMessage,
    start,
    stop,
    reconnect,
  };
}
