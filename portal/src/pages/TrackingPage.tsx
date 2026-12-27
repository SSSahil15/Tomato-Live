import {
  ChevronDown,
  ChevronRight,
  MapPin,
  Radio,
  RefreshCw,
  Square,
  Play,
} from 'lucide-react';
import { useState, type FormEvent } from 'react';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { useAuth } from '@/context/AuthContext';
import { useOrderTracking } from '@/hooks/useOrderTracking';
import type { SseConnectionState } from '@/types/tracking';

const STATE_BADGE: Record<
  SseConnectionState,
  { label: string; variant: 'healthy' | 'warning' | 'primary' | 'neutral'; dotClass: string }
> = {
  idle: { label: 'Idle', variant: 'neutral', dotClass: 'bg-muted-foreground' },
  connecting: { label: 'Connecting…', variant: 'neutral', dotClass: 'bg-muted-foreground animate-pulse' },
  connected: { label: 'Connected', variant: 'healthy', dotClass: 'bg-healthy' },
  reconnecting: { label: 'Reconnecting…', variant: 'warning', dotClass: 'bg-warning animate-pulse' },
  disconnected: { label: 'Disconnected', variant: 'neutral', dotClass: 'bg-muted-foreground' },
  auth_required: { label: 'Auth required', variant: 'warning', dotClass: 'bg-warning' },
  error: { label: 'Error', variant: 'primary', dotClass: 'bg-primary' },
};

function formatEta(etaSeconds: number | null): string {
  if (etaSeconds === null) {
    return '—';
  }
  if (etaSeconds <= 0) {
    return '0 min';
  }
  const mins = Math.floor(etaSeconds / 60);
  const secs = etaSeconds % 60;
  return mins > 0 ? `${mins}m ${secs}s` : `${secs}s`;
}

export function TrackingPage() {
  const { isAuthenticated, user } = useAuth();
  const tracking = useOrderTracking();
  const [orderIdInput, setOrderIdInput] = useState('');
  const [expandedIds, setExpandedIds] = useState<Set<string>>(() => new Set());

  const isActive =
    tracking.connectionState === 'connecting' ||
    tracking.connectionState === 'connected' ||
    tracking.connectionState === 'reconnecting';

  const badgeMeta = STATE_BADGE[tracking.connectionState];

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    setExpandedIds(new Set());
    tracking.start(orderIdInput);
  };

  const toggleExpand = (id: string) => {
    setExpandedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) {
        next.delete(id);
      } else {
        next.add(id);
      }
      return next;
    });
  };

  return (
    <div className="flex flex-col gap-6">
      {/* Header */}
      <div className="flex flex-col justify-between gap-3 rounded-lg border border-border bg-surface p-5 sm:flex-row sm:items-center">
        <div className="space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <Radio className="h-4 w-4 text-primary" aria-hidden="true" />
            <h1 className="text-xl font-bold tracking-tight text-foreground">Live Order Tracker</h1>
            <Badge variant={badgeMeta.variant} aria-live="polite">
              <span className={`h-1.5 w-1.5 rounded-full ${badgeMeta.dotClass}`} aria-hidden="true" />
              {badgeMeta.label}
              {tracking.connectionState === 'reconnecting' && tracking.retryAttempt > 0
                ? ` (${tracking.retryAttempt})`
                : ''}
            </Badge>
          </div>
          <p className="text-xs text-muted-foreground">
            Streams <code className="font-mono">GET /api/orders/{'{order_id}'}/track</code> via{' '}
            <code className="font-mono">fetch()</code> with your in-memory{' '}
            <code className="font-mono">Authorization: Bearer</code> header (never in URLs).
          </p>
        </div>
        {tracking.lastEventAt && (
          <p className="font-mono text-[11px] text-muted-foreground">
            Last event: {new Date(tracking.lastEventAt).toLocaleTimeString()}
          </p>
        )}
      </div>

      {/* Auth Warning */}
      {!isAuthenticated && (
        <div
          role="status"
          className="rounded-lg border border-warning/30 bg-warning-subtle px-4 py-3 text-xs text-warning"
        >
          Sign in with the order owner, assigned rider, restaurant, or admin account using the{' '}
          <strong>Sign in</strong> button in the header before starting tracking.
        </div>
      )}

      {/* Control Bar */}
      <Card>
        <CardContent className="pt-5">
          <form onSubmit={handleSubmit} className="flex flex-col gap-3 sm:flex-row sm:items-end">
            <div className="flex-1 space-y-1.5">
              <label htmlFor="track-order-id" className="text-xs font-medium text-foreground">
                Order ID
              </label>
              <input
                id="track-order-id"
                type="text"
                value={orderIdInput}
                onChange={(e) => setOrderIdInput(e.target.value)}
                placeholder="Enter an existing order ID (e.g. UUID)"
                className="flex h-10 w-full rounded-md border border-border bg-background px-3 py-2 font-mono text-xs text-foreground placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              />
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <Button type="submit" disabled={!orderIdInput.trim()}>
                <Play className="h-4 w-4" aria-hidden="true" />
                <span>Start Tracking</span>
              </Button>
              <Button type="button" variant="outline" onClick={tracking.stop} disabled={!isActive}>
                <Square className="h-3.5 w-3.5" aria-hidden="true" />
                <span>Stop</span>
              </Button>
              <Button
                type="button"
                variant="outline"
                onClick={tracking.reconnect}
                disabled={!tracking.activeOrderId || !isAuthenticated}
              >
                <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
                <span>Reconnect</span>
              </Button>
            </div>
          </form>

          {tracking.errorMessage && (
            <div
              role="alert"
              className="mt-4 rounded-md border border-primary/30 bg-primary-subtle px-3 py-2.5 text-xs font-medium text-primary"
            >
              {tracking.errorMessage}
            </div>
          )}
        </CardContent>
      </Card>

      {/* Current Order Snapshot */}
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
        <Card>
          <CardHeader className="pb-2">
            <CardDescription className="text-xs">Order Status</CardDescription>
            <CardTitle className="text-lg">{tracking.summary.status ?? '—'}</CardTitle>
          </CardHeader>
          <CardContent className="text-xs text-muted-foreground">
            Payment: <span className="font-mono text-foreground">{tracking.summary.paymentStatus ?? '—'}</span>
          </CardContent>
        </Card>

        <Card>
          <CardHeader className="pb-2">
            <CardDescription className="text-xs">Estimated ETA</CardDescription>
            <CardTitle className="text-lg">{formatEta(tracking.summary.etaSeconds)}</CardTitle>
          </CardHeader>
          <CardContent className="text-xs text-muted-foreground">
            {tracking.summary.riderLocation?.isStale
              ? 'Rider location is stale'
              : tracking.summary.etaSeconds !== null
                ? 'Derived from backend event'
                : 'Awaiting event data'}
          </CardContent>
        </Card>

        <Card>
          <CardHeader className="pb-2">
            <CardDescription className="text-xs">Assigned Rider</CardDescription>
            <CardTitle className="truncate font-mono text-sm">
              {tracking.summary.assignedRiderId ?? '—'}
            </CardTitle>
          </CardHeader>
          <CardContent className="text-xs text-muted-foreground">
            {user ? `Viewing as ${user.role}` : 'Unauthenticated'}
          </CardContent>
        </Card>

        <Card>
          <CardHeader className="pb-2">
            <CardDescription className="text-xs">Rider Location</CardDescription>
            <CardTitle className="flex items-center gap-1.5 text-sm">
              <MapPin className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
              {tracking.summary.riderLocation &&
              tracking.summary.riderLocation.lat !== null &&
              tracking.summary.riderLocation.lng !== null ? (
                <span className="font-mono text-xs">
                  {tracking.summary.riderLocation.lat.toFixed(5)}, {tracking.summary.riderLocation.lng.toFixed(5)}
                </span>
              ) : (
                <span>—</span>
              )}
            </CardTitle>
          </CardHeader>
          <CardContent className="text-xs text-muted-foreground">
            {tracking.summary.riderLocation ? (
              <span className="inline-flex items-center gap-1.5">
                <Badge variant={tracking.summary.riderLocation.isStale ? 'warning' : 'healthy'}>
                  {tracking.summary.riderLocation.locationSource ?? (tracking.summary.riderLocation.isStale ? 'stale' : 'live')}
                </Badge>
              </span>
            ) : (
              'No coordinates received'
            )}
          </CardContent>
        </Card>
      </div>

      {/* Event Inspector Timeline */}
      <Card>
        <CardHeader className="flex flex-row flex-wrap items-center justify-between gap-2 border-b border-border pb-3">
          <div>
            <CardTitle className="text-sm">Event Stream ({tracking.events.length})</CardTitle>
            <CardDescription className="text-xs">
              Chronological SSE events received from the backend.
            </CardDescription>
          </div>
          <p className="font-mono text-[11px] text-muted-foreground">
            Keepalives: {tracking.heartbeatCount}
            {tracking.lastHeartbeatAt ? ` (last ${new Date(tracking.lastHeartbeatAt).toLocaleTimeString()})` : ''}
          </p>
        </CardHeader>
        <CardContent className="pt-4">
          {tracking.events.length === 0 ? (
            <p className="rounded-md border border-dashed border-border py-10 text-center text-xs text-muted-foreground">
              {tracking.connectionState === 'idle'
                ? 'Enter an Order ID and click Start Tracking to open a live SSE stream.'
                : tracking.connectionState === 'connected'
                  ? 'Connected. Waiting for events…'
                  : 'No events received yet.'}
            </p>
          ) : (
            <ul className="space-y-2" role="list" aria-live="polite">
              {tracking.events.map((ev) => {
                const isExpanded = expandedIds.has(ev.id);
                return (
                  <li key={ev.id} className="rounded-md border border-border bg-background">
                    <button
                      type="button"
                      onClick={() => toggleExpand(ev.id)}
                      aria-expanded={isExpanded}
                      className="flex w-full items-center gap-2 px-3 py-2.5 text-left hover:bg-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                    >
                      {isExpanded ? (
                        <ChevronDown className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
                      ) : (
                        <ChevronRight className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
                      )}
                      <Badge variant={ev.event === 'location_update' ? 'healthy' : ev.event === 'snapshot' ? 'primary' : 'neutral'}>
                        {ev.event}
                      </Badge>
                      <span className="min-w-0 flex-1 truncate font-mono text-[11px] text-muted-foreground">
                        {ev.data && typeof ev.data.status === 'string' ? `status=${ev.data.status}` : ev.rawData}
                      </span>
                      <span className="shrink-0 font-mono text-[11px] text-muted-foreground">
                        {new Date(ev.receivedAt).toLocaleTimeString()}
                      </span>
                    </button>
                    {isExpanded && (
                      <pre className="overflow-x-auto border-t border-border bg-surface p-3 font-mono text-[11px] leading-relaxed text-foreground">
                        <code>{ev.data ? JSON.stringify(ev.data, null, 2) : ev.rawData}</code>
                      </pre>
                    )}
                  </li>
                );
              })}
            </ul>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
