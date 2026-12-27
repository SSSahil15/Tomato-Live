import {
  Activity,
  ArrowRight,
  Bot,
  Boxes,
  DatabaseZap,
  FileCode2,
  Flame,
  MapPin,
  Play,
  RefreshCw,
  Route,
  Terminal,
} from 'lucide-react';
import { Link, useOutletContext } from 'react-router-dom';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { apiUrl } from '@/lib/apiUrl';
import type { BackendHealthState } from '@/types/health';
import type { PortalOutletContext } from '@/types/layout';
import type { FeatureItem } from '@/types/portal';

const PLATFORM_FEATURES: readonly (FeatureItem & { icon: typeof Route })[] = [
  {
    id: 'dispatch',
    title: 'Intelligent dispatch',
    description:
      'Asynchronous worker assigns the nearest eligible online rider using Redis GEO search, capacity reservation on pending offers, and bounded retry backoff.',
    endpointHint: 'POST /api/riders/{id}/offers/{offerId}/accept',
    icon: Route,
  },
  {
    id: 'tracking',
    title: 'Real-time rider tracking',
    description:
      'High-frequency location ingestion with monotonic version checks, stale-location detection, ETA fallback, and Server-Sent Events streaming.',
    endpointHint: 'GET /api/orders/{id}/track',
    icon: MapPin,
  },
  {
    id: 'outbox',
    title: 'Transactional outbox',
    description:
      'Durable business events commit atomically with PostgreSQL state changes and publish asynchronously with at-least-once delivery and claim recovery.',
    endpointHint: 'outbox_events → dispatch:orders',
    icon: DatabaseZap,
  },
  {
    id: 'surge',
    title: 'Surge-aware assignment',
    description:
      'Cached demand-to-supply ratio tunes rider candidate priority during busy windows without altering customer order totals or pricing.',
    endpointHint: 'GET /api/support/ops/surge',
    icon: Flame,
  },
  {
    id: 'batching',
    title: 'Order batching',
    description:
      'Pairs two compatible unassigned READY orders with Haversine pickup and delivery detour checks, accepting or cancelling both atomically.',
    endpointHint: 'batch_id · batch_route_stops',
    icon: Boxes,
  },
  {
    id: 'support',
    title: 'AI-powered order support',
    description:
      'Deterministic tool-calling support answers status and delay questions strictly from recorded order, offer, and location facts.',
    endpointHint: 'POST /api/support/ask',
    icon: Bot,
  },
];

const QUICK_LINKS = [
  {
    title: 'API Reference',
    description: 'Interactive OpenAPI documentation powered by Scalar from live /openapi.json.',
    to: '/reference',
    icon: FileCode2,
    badge: 'Live',
    badgeVariant: 'healthy' as const,
  },
  {
    title: 'Playground',
    description: 'Interactive OpenAPI endpoint explorer, request builder, and response inspector.',
    to: '/playground',
    icon: Play,
    badge: 'Live',
    badgeVariant: 'healthy' as const,
  },
  {
    title: 'Live Operations',
    description: 'Admin-only dispatch queue, Redis memory, outbox, and surge overview.',
    to: '/ops',
    icon: Activity,
    badge: 'Live',
    badgeVariant: 'healthy' as const,
  },
] as const;

const STATE_DISPLAY: Record<
  BackendHealthState,
  { label: string; variant: 'healthy' | 'warning' | 'primary' | 'neutral' }
> = {
  checking: { label: 'Checking', variant: 'neutral' },
  healthy: { label: 'Healthy', variant: 'healthy' },
  degraded: { label: 'Not ready', variant: 'warning' },
  disconnected: { label: 'Disconnected', variant: 'warning' },
  error: { label: 'Error', variant: 'primary' },
};

export function OverviewPage() {
  const { health } = useOutletContext<PortalOutletContext>();

  const statusItems = [
    {
      label: 'API Service',
      endpoint: 'GET /health',
      state: health.apiState,
      detail:
        health.serviceName !== null
          ? `Service: ${health.serviceName}${health.evalMode !== null ? ` · eval_mode=${String(health.evalMode)}` : ''}`
          : health.errorMessage ?? 'Liveness probe checked via /health.',
    },
    {
      label: 'PostgreSQL',
      endpoint: 'GET /ready',
      state: health.databaseState,
      detail:
        health.databaseState === 'healthy'
          ? 'Database check returned ok (SELECT 1).'
          : health.databaseState === 'checking'
            ? 'Checking database readiness…'
            : health.errorMessage ?? 'Database check did not report ok.',
    },
    {
      label: 'Redis',
      endpoint: 'GET /ready',
      state: health.redisState,
      detail:
        health.redisState === 'healthy'
          ? 'Redis check returned ok (PING).'
          : health.redisState === 'checking'
            ? 'Checking Redis readiness…'
            : health.errorMessage ?? 'Redis check did not report ok.',
    },
  ];

  return (
    <div className="flex flex-col gap-10">
      {/* Hero */}
      <section aria-labelledby="hero-heading" className="rounded-lg border border-border bg-surface p-6 sm:p-8">
        <div className="flex flex-col gap-5">
          <div className="flex flex-wrap items-center gap-2">
            <Badge variant="primary">Tomato Live</Badge>
            <Badge variant="neutral">FastAPI · PostgreSQL 16 · Redis 7</Badge>
          </div>
          <div className="max-w-3xl space-y-3">
            <h1
              id="hero-heading"
              className="text-3xl font-bold tracking-tight text-foreground sm:text-4xl"
            >
              Developer Platform
            </h1>
            <p className="text-base leading-relaxed text-muted-foreground">
              Explore the Tomato Live order dispatch and live rider tracking backend. Inspect OpenAPI contracts,
              understand concurrency guarantees, and monitor dispatch operations from a single workspace.
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-3 pt-1">
            <Link
              to="/reference"
              className="inline-flex h-10 items-center justify-center gap-2 rounded-md bg-primary px-4 text-sm font-medium text-primary-foreground transition-colors hover:opacity-90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-surface"
            >
              <span>Explore API Reference</span>
              <ArrowRight className="h-4 w-4" aria-hidden="true" />
            </Link>
            <a
              href={apiUrl('/docs')}
              className="inline-flex h-10 items-center justify-center gap-2 rounded-md border border-border bg-surface px-4 text-sm font-medium text-foreground transition-colors hover:bg-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-surface"
            >
              <FileCode2 className="h-4 w-4" aria-hidden="true" />
              <span>Legacy Swagger (/docs)</span>
            </a>
          </div>
        </div>
      </section>

      {/* Live Backend Status */}
      <section aria-labelledby="status-heading" className="space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="space-y-0.5">
            <h2 id="status-heading" className="text-lg font-semibold tracking-tight text-foreground">
              Backend Status
            </h2>
            <p className="text-xs text-muted-foreground" aria-live="polite">
              {health.lastCheckedAt
                ? `Last checked ${health.lastCheckedAt.toLocaleTimeString()} · auto-refreshes every 30s`
                : 'Probing /health and /ready…'}
            </p>
          </div>
          <Button
            variant="outline"
            size="sm"
            onClick={health.refresh}
            disabled={health.isRefreshing}
          >
            <RefreshCw
              className={`h-3.5 w-3.5 ${health.isRefreshing ? 'animate-spin' : ''}`}
              aria-hidden="true"
            />
            <span>{health.isRefreshing ? 'Checking…' : 'Refresh'}</span>
          </Button>
        </div>
        <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
          {statusItems.map((item) => {
            const display = STATE_DISPLAY[item.state];
            return (
              <Card key={item.label}>
                <CardHeader className="pb-3">
                  <div className="flex items-center justify-between gap-2">
                    <CardTitle className="text-sm">{item.label}</CardTitle>
                    <Badge variant={display.variant}>{display.label}</Badge>
                  </div>
                  <code className="font-mono text-xs text-muted-foreground">{item.endpoint}</code>
                </CardHeader>
                <CardContent>
                  <p className="text-xs leading-relaxed text-muted-foreground">{item.detail}</p>
                </CardContent>
              </Card>
            );
          })}
        </div>
      </section>

      {/* Quick Navigation */}
      <section aria-labelledby="quick-nav-heading" className="space-y-4">
        <h2 id="quick-nav-heading" className="text-lg font-semibold tracking-tight text-foreground">
          Workspace Modules
        </h2>
        <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
          {QUICK_LINKS.map((item) => {
            const Icon = item.icon;
            return (
              <Link
                key={item.to}
                to={item.to}
                className="group block rounded-lg focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background"
              >
                <Card className="h-full transition-colors group-hover:border-primary/40">
                  <CardHeader>
                    <div className="mb-1 flex items-center justify-between gap-2">
                      <span className="flex h-9 w-9 items-center justify-center rounded-md bg-surface-muted text-foreground group-hover:bg-primary-subtle group-hover:text-primary">
                        <Icon className="h-4 w-4" aria-hidden="true" />
                      </span>
                      <Badge variant={item.badgeVariant}>{item.badge}</Badge>
                    </div>
                    <CardTitle>{item.title}</CardTitle>
                    <CardDescription>{item.description}</CardDescription>
                  </CardHeader>
                </Card>
              </Link>
            );
          })}
        </div>
      </section>

      {/* Core Capabilities */}
      <section aria-labelledby="features-heading" className="space-y-6">
        <div className="space-y-1.5">
          <h2 id="features-heading" className="text-lg font-semibold tracking-tight text-foreground">
            Core Platform Capabilities
          </h2>
          <p className="text-sm text-muted-foreground">
            Built around strict lock ordering, idempotency, and asynchronous event delivery.
          </p>
        </div>
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2 lg:grid-cols-3">
          {PLATFORM_FEATURES.map((feature) => {
            const Icon = feature.icon;
            return (
              <Card key={feature.id} className="flex flex-col">
                <CardHeader className="flex-1">
                  <span className="mb-1 flex h-9 w-9 items-center justify-center rounded-md border border-border bg-background text-primary">
                    <Icon className="h-4 w-4" aria-hidden="true" />
                  </span>
                  <CardTitle>{feature.title}</CardTitle>
                  <CardDescription>{feature.description}</CardDescription>
                </CardHeader>
                <CardContent className="pt-0">
                  <code className="block whitespace-normal break-all rounded bg-surface-muted px-2.5 py-1.5 font-mono text-[11px] leading-relaxed text-muted-foreground">
                    {feature.endpointHint}
                  </code>
                </CardContent>
              </Card>
            );
          })}
        </div>
      </section>

      {/* Getting Started */}
      <section aria-labelledby="getting-started-heading" className="space-y-4">
        <h2 id="getting-started-heading" className="text-lg font-semibold tracking-tight text-foreground">
          Getting Started
        </h2>
        <Card>
          <CardHeader>
            <div className="flex items-center gap-2">
              <Terminal className="h-4 w-4 text-primary" aria-hidden="true" />
              <CardTitle>Run the backend locally</CardTitle>
            </div>
            <CardDescription>
              Start PostgreSQL 16, Redis 7, migrations, the FastAPI server, and the async dispatch worker with Docker
              Compose. The legacy Swagger UI remains available at <code className="font-mono text-foreground">/docs</code>.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            <pre className="overflow-x-auto rounded-md border border-border bg-background p-4 font-mono text-xs leading-relaxed text-foreground">
              <code>{`cp .env.example .env
docker compose up --build -d
curl http://localhost:8000/ready`}</code>
            </pre>
            <div className="flex flex-wrap items-center gap-3">
              <a
                href={apiUrl('/redoc')}
                className="inline-flex h-9 items-center justify-center rounded-md border border-border bg-surface px-3 text-sm font-medium text-foreground transition-colors hover:bg-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background"
              >
                Open ReDoc (/redoc)
              </a>
              <a
                href={apiUrl('/openapi.json')}
                className="inline-flex h-9 items-center justify-center rounded-md border border-border bg-surface px-3 text-sm font-medium text-foreground transition-colors hover:bg-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background"
              >
                View OpenAPI JSON
              </a>
            </div>
          </CardContent>
        </Card>
      </section>
    </div>
  );
}
