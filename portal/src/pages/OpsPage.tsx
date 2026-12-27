import {
  Activity,
  Database,
  Lock,
  Pause,
  Play,
  RefreshCw,
  Server,
  ShieldAlert,
  Users,
} from 'lucide-react';
import { DelaysMonitorSection } from '@/components/DelaysMonitorSection';
import { SurgeMonitorSection } from '@/components/SurgeMonitorSection';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { useAuth } from '@/context/AuthContext';
import { useOpsDashboard } from '@/hooks/useOpsDashboard';

function formatBytes(bytes: number | null): string {
  if (bytes === null) {
    return 'Unavailable';
  }
  if (bytes < 1024) {
    return `${bytes} B`;
  }
  if (bytes < 1024 * 1024) {
    return `${(bytes / 1024).toFixed(1)} KB`;
  }
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function formatAge(seconds: number): string {
  if (seconds < 60) {
    return `${seconds}s`;
  }
  const mins = Math.floor(seconds / 60);
  const secs = seconds % 60;
  return `${mins}m ${secs}s`;
}

export function OpsPage() {
  const { isAuthenticated, user } = useAuth();
  const isAdmin = isAuthenticated && user?.role === 'admin';
  const ops = useOpsDashboard(isAdmin);

  const metrics = ops.metrics.data;
  const outboxEntries = metrics ? Object.entries(metrics.outbox_counts).sort(([a], [b]) => a.localeCompare(b)) : [];
  const memoryPct =
    metrics?.redis_memory.memory_utilization_ratio !== null &&
    metrics?.redis_memory.memory_utilization_ratio !== undefined
      ? Math.min(100, Math.round(metrics.redis_memory.memory_utilization_ratio * 1000) / 10)
      : null;

  return (
    <div className="flex flex-col gap-6">
      {/* Unified Header Toolbar */}
      <div className="flex flex-col justify-between gap-3 rounded-lg border border-border bg-surface p-5 sm:flex-row sm:items-center">
        <div className="space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <Activity className="h-4 w-4 text-primary" aria-hidden="true" />
            <h1 className="text-xl font-bold tracking-tight text-foreground">Live Operations Dashboard</h1>
            <Badge variant={isAdmin ? 'healthy' : 'warning'}>Admin only</Badge>
          </div>
          <p className="text-xs text-muted-foreground">
            Unified operational metrics, surge monitoring, and delivery delay classification backed by a single shared
            polling timer.
          </p>
        </div>

        {isAdmin && (
          <div className="flex flex-wrap items-center gap-2">
            <Button
              variant="outline"
              size="sm"
              onClick={() => ops.setAutoRefresh((prev) => !prev)}
              aria-pressed={ops.autoRefresh}
            >
              {ops.autoRefresh ? (
                <>
                  <Pause className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>Pause (15s)</span>
                </>
              ) : (
                <>
                  <Play className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>Auto-refresh</span>
                </>
              )}
            </Button>
            <Button variant="outline" size="sm" onClick={ops.refreshAll} disabled={ops.isAnyLoading}>
              <RefreshCw className={`h-3.5 w-3.5 ${ops.isAnyLoading ? 'animate-spin' : ''}`} aria-hidden="true" />
              <span>{ops.isAnyLoading ? 'Refreshing…' : 'Refresh all'}</span>
            </Button>
          </div>
        )}
      </div>

      {/* Section Jump Nav */}
      {isAdmin && (
        <nav aria-label="Operations sections" className="flex flex-wrap items-center gap-2">
          <a
            href="#ops-overview"
            className="rounded-md border border-border bg-surface px-3 py-1.5 text-xs font-medium text-muted-foreground transition-colors hover:border-primary/40 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            A. Operations Overview
          </a>
          <a
            href="#ops-surge"
            className="rounded-md border border-border bg-surface px-3 py-1.5 text-xs font-medium text-muted-foreground transition-colors hover:border-primary/40 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            B. Surge Monitoring
          </a>
          <a
            href="#ops-delays"
            className="rounded-md border border-border bg-surface px-3 py-1.5 text-xs font-medium text-muted-foreground transition-colors hover:border-primary/40 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            C. Delay Monitoring
          </a>
          {ops.metrics.lastUpdatedAt && (
            <span className="ml-auto font-mono text-[11px] text-muted-foreground" aria-live="polite">
              Last updated: {ops.metrics.lastUpdatedAt.toLocaleTimeString()}
              {ops.autoRefresh ? ' · auto-refresh (15s)' : ''}
            </span>
          )}
        </nav>
      )}

      {/* 401 — Unauthenticated */}
      {!isAuthenticated && (
        <Card>
          <CardHeader className="space-y-2">
            <div className="flex items-center gap-2">
              <Lock className="h-4 w-4 text-warning" aria-hidden="true" />
              <CardTitle className="text-base">Admin Sign-In Required (HTTP 401)</CardTitle>
            </div>
            <CardDescription className="text-sm">
              Sign in with an administrator account using the <strong>Sign in</strong> button in the header to view live
              operational metrics, surge status, and delayed orders.
            </CardDescription>
          </CardHeader>
        </Card>
      )}

      {/* 403 — Authenticated non-admin */}
      {isAuthenticated && !isAdmin && (
        <Card>
          <CardHeader className="space-y-2">
            <div className="flex items-center gap-2">
              <ShieldAlert className="h-4 w-4 text-primary" aria-hidden="true" />
              <CardTitle className="text-base">Access Denied (HTTP 403)</CardTitle>
            </div>
            <CardDescription className="text-sm">
              You are signed in as <code className="font-mono text-foreground">{user?.role}</code>. Operational
              endpoints are restricted strictly to <code className="font-mono text-foreground">admin</code> accounts.
            </CardDescription>
          </CardHeader>
        </Card>
      )}

      {/* Section A — Operations Overview */}
      {isAdmin && (
        <section id="ops-overview" aria-labelledby="ops-overview-heading" className="scroll-mt-24 space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 id="ops-overview-heading" className="text-base font-semibold text-foreground">
              A. Operations Overview
            </h2>
            <Button variant="ghost" size="sm" onClick={ops.refreshMetrics} disabled={ops.metrics.isLoading}>
              <RefreshCw
                className={`h-3.5 w-3.5 ${ops.metrics.isLoading ? 'animate-spin' : ''}`}
                aria-hidden="true"
              />
              <span>Refresh metrics</span>
            </Button>
          </div>

          {ops.metrics.errorMessage && (
            <div
              role="alert"
              className="rounded-lg border border-primary/30 bg-primary-subtle px-4 py-3 text-xs font-medium text-primary"
            >
              {ops.metrics.errorStatus ? `[HTTP ${ops.metrics.errorStatus}] ` : ''}
              {ops.metrics.errorMessage}
              {ops.metrics.lastUpdatedAt ? ' Showing previous snapshot.' : ''}
            </div>
          )}

          {!metrics && ops.metrics.isLoading && (
            <Card role="status" aria-live="polite" aria-busy="true">
              <CardContent className="flex items-center gap-3 py-10">
                <span
                  aria-hidden="true"
                  className="h-4 w-4 animate-spin rounded-full border-2 border-border border-t-primary"
                />
                <span className="text-sm text-muted-foreground">Loading operational metrics…</span>
              </CardContent>
            </Card>
          )}

          {metrics && (
            <div className="flex flex-col gap-4">
              <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
                <Card>
                  <CardHeader className="pb-2">
                    <CardDescription className="text-xs">Dispatch Stream Lag</CardDescription>
                    <CardTitle className="text-2xl font-bold">
                      {metrics.dispatch_stream_length < 0 ? 'Unavailable' : metrics.dispatch_stream_length}
                    </CardTitle>
                  </CardHeader>
                  <CardContent className="text-xs text-muted-foreground">
                    Redis Stream entries (<code className="font-mono">XLEN</code>)
                  </CardContent>
                </Card>

                <Card>
                  <CardHeader className="pb-2">
                    <CardDescription className="text-xs">Active Workers</CardDescription>
                    <CardTitle className="text-2xl font-bold">{metrics.active_workers}</CardTitle>
                  </CardHeader>
                  <CardContent className="text-xs text-muted-foreground">
                    Heartbeat keys observed in Redis
                  </CardContent>
                </Card>

                <Card>
                  <CardHeader className="pb-2">
                    <CardDescription className="text-xs">Offers (Pending / Expired)</CardDescription>
                    <CardTitle className="text-2xl font-bold">
                      {metrics.pending_offers}{' '}
                      <span className="text-base font-medium text-muted-foreground">/ {metrics.expired_offers}</span>
                    </CardTitle>
                  </CardHeader>
                  <CardContent className="text-xs text-muted-foreground">Current dispatch offer counts</CardContent>
                </Card>

                <Card>
                  <CardHeader className="pb-2">
                    <CardDescription className="text-xs">Riders (Online / Stale)</CardDescription>
                    <CardTitle className="text-2xl font-bold">
                      {metrics.online_riders}{' '}
                      <span className="text-base font-medium text-muted-foreground">/ {metrics.stale_riders}</span>
                    </CardTitle>
                  </CardHeader>
                  <CardContent className="flex items-center gap-1.5 text-xs text-muted-foreground">
                    <Users className="h-3.5 w-3.5" aria-hidden="true" />
                    <span>Fresh vs. past offline threshold</span>
                  </CardContent>
                </Card>
              </div>

              <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
                <Card>
                  <CardHeader className="pb-3">
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex items-center gap-2">
                        <Database className="h-4 w-4 text-primary" aria-hidden="true" />
                        <CardTitle className="text-sm">Transactional Outbox</CardTitle>
                      </div>
                      <Badge variant={metrics.oldest_pending_outbox_age_seconds > 60 ? 'warning' : 'neutral'}>
                        Oldest pending: {formatAge(metrics.oldest_pending_outbox_age_seconds)}
                      </Badge>
                    </div>
                    <CardDescription className="text-xs">Counts grouped by outbox event status.</CardDescription>
                  </CardHeader>
                  <CardContent>
                    {outboxEntries.length === 0 ? (
                      <p className="text-xs text-muted-foreground">No outbox events recorded yet.</p>
                    ) : (
                      <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
                        {outboxEntries.map(([status, count]) => (
                          <div key={status} className="rounded-md border border-border bg-background p-3">
                            <p className="font-mono text-[11px] font-medium text-muted-foreground">{status}</p>
                            <p className="mt-1 text-lg font-bold text-foreground">{count}</p>
                          </div>
                        ))}
                      </div>
                    )}
                  </CardContent>
                </Card>

                <Card>
                  <CardHeader className="pb-3">
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex items-center gap-2">
                        <Server className="h-4 w-4 text-primary" aria-hidden="true" />
                        <CardTitle className="text-sm">Redis Memory</CardTitle>
                      </div>
                      {memoryPct !== null && (
                        <Badge variant={memoryPct >= 80 ? 'warning' : 'healthy'}>{memoryPct}% used</Badge>
                      )}
                    </div>
                    <CardDescription className="text-xs">
                      Reported from Redis <code className="font-mono">INFO memory</code>.
                    </CardDescription>
                  </CardHeader>
                  <CardContent className="space-y-3">
                    <div className="grid grid-cols-2 gap-3 text-xs">
                      <div className="rounded-md border border-border bg-background p-3">
                        <p className="text-muted-foreground">Used Memory</p>
                        <p className="mt-1 font-mono text-sm font-semibold text-foreground">
                          {formatBytes(metrics.redis_memory.used_memory_bytes)}
                        </p>
                      </div>
                      <div className="rounded-md border border-border bg-background p-3">
                        <p className="text-muted-foreground">Max Memory</p>
                        <p className="mt-1 font-mono text-sm font-semibold text-foreground">
                          {metrics.redis_memory.maxmemory_bytes === 0
                            ? 'Unlimited'
                            : formatBytes(metrics.redis_memory.maxmemory_bytes)}
                        </p>
                      </div>
                    </div>
                    {memoryPct !== null && (
                      <div className="h-2 w-full overflow-hidden rounded-full bg-surface-muted" aria-hidden="true">
                        <div
                          className={`h-full transition-all ${memoryPct >= 80 ? 'bg-warning' : 'bg-healthy'}`}
                          style={{ width: `${memoryPct}%` }}
                        />
                      </div>
                    )}
                  </CardContent>
                </Card>
              </div>

              <Card>
                <CardHeader className="pb-3">
                  <CardTitle className="text-sm">
                    Worker Heartbeat Keys ({metrics.worker_heartbeats.length})
                  </CardTitle>
                  <CardDescription className="text-xs">Active Redis heartbeat keys detected via scan.</CardDescription>
                </CardHeader>
                <CardContent>
                  {metrics.worker_heartbeats.length === 0 ? (
                    <p className="text-xs text-muted-foreground">No active worker heartbeats found.</p>
                  ) : (
                    <ul className="space-y-1.5" role="list">
                      {metrics.worker_heartbeats.map((hb) => (
                        <li
                          key={hb}
                          className="break-all rounded border border-border bg-background px-2.5 py-1.5 font-mono text-[11px] text-foreground"
                        >
                          {hb}
                        </li>
                      ))}
                    </ul>
                  )}
                </CardContent>
              </Card>
            </div>
          )}
        </section>
      )}

      {/* Section B — Surge Monitoring */}
      {isAdmin && <SurgeMonitorSection state={ops.surge} onRefresh={ops.refreshSurge} />}

      {/* Section C — Delivery Delay Monitoring */}
      {isAdmin && (
        <DelaysMonitorSection
          state={ops.delays}
          limit={ops.delaysLimit}
          onLimitChange={ops.setDelaysLimit}
          onRefresh={ops.refreshDelays}
        />
      )}
    </div>
  );
}
