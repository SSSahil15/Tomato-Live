import { ArrowRight, BookOpen, ExternalLink, FileCode2, Lock, ShieldCheck, Terminal, Webhook } from 'lucide-react';
import { Link } from 'react-router-dom';
import { Badge } from '@/components/ui/badge';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { apiUrl } from '@/lib/apiUrl';

const GUIDE_SECTIONS = [
  { id: 'intro', label: 'Introduction' },
  { id: 'local-setup', label: 'Local Setup' },
  { id: 'docker', label: 'Docker Compose' },
  { id: 'auth', label: 'Authentication' },
  { id: 'orders', label: 'Orders & Lifecycle' },
  { id: 'dispatch', label: 'Dispatch & Offers' },
  { id: 'tracking', label: 'Tracking & SSE' },
  { id: 'webhooks', label: 'Payment Webhooks' },
  { id: 'errors', label: 'Errors & Troubleshooting' },
] as const;

export function GuidesPage() {
  return (
    <div className="flex flex-col gap-8">
      {/* Header */}
      <section className="rounded-lg border border-border bg-surface p-6 sm:p-8">
        <div className="flex flex-col gap-4">
          <div className="flex flex-wrap items-center gap-2">
            <Badge variant="primary">
              <BookOpen className="h-3.5 w-3.5" aria-hidden="true" />
              Developer Guides
            </Badge>
            <Badge variant="neutral">Verified against backend contracts</Badge>
          </div>
          <h1 className="text-3xl font-bold tracking-tight text-foreground">
            Architecture & Integration Guides
          </h1>
          <p className="max-w-3xl text-sm leading-relaxed text-muted-foreground sm:text-base">
            Practical documentation for running Tomato Live locally, authenticating requests, driving the order
            lifecycle, integrating SSE tracking, and verifying payment webhooks.
          </p>
          <div className="flex flex-wrap items-center gap-3 pt-1">
            <Link
              to="/reference"
              className="inline-flex h-9 items-center justify-center gap-2 rounded-md bg-primary px-3.5 text-sm font-medium text-primary-foreground transition-colors hover:opacity-90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              <FileCode2 className="h-4 w-4" aria-hidden="true" />
              <span>Interactive API Reference</span>
              <ArrowRight className="h-4 w-4" aria-hidden="true" />
            </Link>
            <a
              href={apiUrl('/docs')}
              className="inline-flex h-9 items-center justify-center gap-1.5 rounded-md border border-border bg-surface px-3.5 text-sm font-medium text-foreground transition-colors hover:bg-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              <span>Swagger (/docs)</span>
              <ExternalLink className="h-3.5 w-3.5 text-muted-foreground" aria-hidden="true" />
            </a>
            <a
              href={apiUrl('/redoc')}
              className="inline-flex h-9 items-center justify-center gap-1.5 rounded-md border border-border bg-surface px-3.5 text-sm font-medium text-foreground transition-colors hover:bg-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              <span>ReDoc (/redoc)</span>
              <ExternalLink className="h-3.5 w-3.5 text-muted-foreground" aria-hidden="true" />
            </a>
          </div>
        </div>
      </section>

      {/* Jump Navigation */}
      <nav aria-label="Guide sections" className="flex flex-wrap gap-2">
        {GUIDE_SECTIONS.map((sec) => (
          <a
            key={sec.id}
            href={`#${sec.id}`}
            className="rounded-md border border-border bg-surface px-3 py-1.5 text-xs font-medium text-muted-foreground transition-colors hover:border-primary/40 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            {sec.label}
          </a>
        ))}
      </nav>

      {/* 1. Intro */}
      <Card id="intro" className="scroll-mt-24">
        <CardHeader>
          <CardTitle className="text-lg">1. Introduction to Tomato Live</CardTitle>
          <CardDescription>
            Modular monolith built with FastAPI, PostgreSQL 16 (SQLAlchemy 2 async + Alembic), and Redis 7.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3 text-sm leading-relaxed text-muted-foreground">
          <p>
            The backend splits into two processes sharing PostgreSQL and Redis: the HTTP API (
            <code className="rounded bg-surface-muted px-1.5 py-0.5 font-mono text-xs text-foreground">
              uvicorn app.main:app
            </code>
            ) and a standalone async dispatch worker (
            <code className="rounded bg-surface-muted px-1.5 py-0.5 font-mono text-xs text-foreground">
              python -m app.worker
            </code>
            ). Dispatch never runs synchronously inside an HTTP request.
          </p>
          <p>
            Durable state changes commit to PostgreSQL together with rows in{' '}
            <code className="rounded bg-surface-muted px-1.5 py-0.5 font-mono text-xs text-foreground">
              outbox_events
            </code>
            . The worker publishes those events to Redis Streams / Pub/Sub with at-least-once delivery, bounded
            exponential backoff, and abandoned-claim recovery.
          </p>
        </CardContent>
      </Card>

      {/* 2. Local setup */}
      <Card id="local-setup" className="scroll-mt-24">
        <CardHeader>
          <div className="flex items-center gap-2">
            <Terminal className="h-4 w-4 text-primary" aria-hidden="true" />
            <CardTitle className="text-lg">2. Local Development Setup</CardTitle>
          </div>
          <CardDescription>Run the backend manually with Python 3.12+.</CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <pre className="overflow-x-auto rounded-md border border-border bg-background p-4 font-mono text-xs leading-relaxed text-foreground">
            <code>{`python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env

# Apply Alembic migrations (0001 -> 0005)
alembic upgrade head

# Terminal 1: API
uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips 127.0.0.1

# Terminal 2: Async dispatch worker
python -m app.worker`}</code>
          </pre>
          <p className="text-xs text-muted-foreground">
            To run the developer portal in dev mode alongside the backend, run{' '}
            <code className="rounded bg-surface-muted px-1 py-0.5 font-mono text-foreground">
              npm run dev
            </code>{' '}
            inside <code className="rounded bg-surface-muted px-1 py-0.5 font-mono text-foreground">portal/</code>.
            Vite proxies <code className="font-mono">/api</code>, <code className="font-mono">/health</code>,{' '}
            <code className="font-mono">/ready</code>, <code className="font-mono">/openapi.json</code>,{' '}
            <code className="font-mono">/docs</code>, and <code className="font-mono">/redoc</code> to{' '}
            <code className="font-mono">VITE_API_PROXY_TARGET</code> (default <code className="font-mono">http://localhost:8000</code>).
          </p>
        </CardContent>
      </Card>

      {/* 3. Docker Compose */}
      <Card id="docker" className="scroll-mt-24">
        <CardHeader>
          <CardTitle className="text-lg">3. Docker Compose Startup</CardTitle>
          <CardDescription>
            Starts PostgreSQL 16, Redis 7 (AOF + noeviction), one-shot Alembic migration, API, and worker.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3">
          <pre className="overflow-x-auto rounded-md border border-border bg-background p-4 font-mono text-xs leading-relaxed text-foreground">
            <code>{`cp .env.example .env
docker compose up --build -d
docker compose ps
curl http://localhost:8000/ready`}</code>
          </pre>
          <p className="text-xs text-muted-foreground">
            Production startups (<code className="font-mono">ENV=production</code>) require{' '}
            <code className="font-mono">EVAL_MODE=false</code>, a non-placeholder{' '}
            <code className="font-mono">JWT_SECRET</code> (≥ 32 chars), and a non-test{' '}
            <code className="font-mono">PAYMENT_WEBHOOK_SECRET</code> (≥ 24 chars).
          </p>
        </CardContent>
      </Card>

      {/* 4. Authentication */}
      <Card id="auth" className="scroll-mt-24">
        <CardHeader>
          <div className="flex items-center gap-2">
            <Lock className="h-4 w-4 text-primary" aria-hidden="true" />
            <CardTitle className="text-lg">4. API Authentication Overview</CardTitle>
          </div>
          <CardDescription>JWT Bearer tokens with role-based access control.</CardDescription>
        </CardHeader>
        <CardContent className="space-y-3 text-sm leading-relaxed text-muted-foreground">
          <ul className="list-inside list-disc space-y-1.5">
            <li>
              <code className="font-mono text-xs text-foreground">POST /api/auth/register</code> — Public (rate limited),
              accepts only <code className="font-mono text-xs">customer</code>,{' '}
              <code className="font-mono text-xs">restaurant</code>, or{' '}
              <code className="font-mono text-xs">rider</code>. Admin self-registration is rejected.
            </li>
            <li>
              <code className="font-mono text-xs text-foreground">POST /api/auth/token</code> — Exchanges email and
              password for a Bearer JWT.
            </li>
            <li>
              <code className="font-mono text-xs text-foreground">GET /api/auth/me</code> — Returns the current actor,
              role, and linked <code className="font-mono text-xs">rider_id</code> or{' '}
              <code className="font-mono text-xs">restaurant_id</code>.
            </li>
            <li>
              Administrators must be bootstrapped via{' '}
              <code className="font-mono text-xs text-foreground">python -m scripts.bootstrap_admin</code>.
            </li>
          </ul>
        </CardContent>
      </Card>

      {/* 5. Order Lifecycle */}
      <Card id="orders" className="scroll-mt-24">
        <CardHeader>
          <CardTitle className="text-lg">5. Order Creation & Lifecycle</CardTitle>
          <CardDescription>Idempotent creation and enforced state-machine transitions.</CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <pre className="overflow-x-auto rounded-md border border-border bg-background p-4 font-mono text-xs leading-relaxed text-foreground">
            <code>{`PLACED -> ACCEPTED -> READY -> PICKED_UP -> DELIVERED
  |          |         |
  +----------+---------+--> CANCELLED`}</code>
          </pre>
          <ul className="list-inside list-disc space-y-1.5 text-sm text-muted-foreground">
            <li>
              <code className="font-mono text-xs text-foreground">POST /api/orders</code> requires an{' '}
              <code className="font-mono text-xs">Idempotency-Key</code> header. Reusing the same key with a different
              payload returns <code className="font-mono text-xs">409 IDEMPOTENCY_KEY_REUSED</code>.
            </li>
            <li>
              Transitioning <code className="font-mono text-xs">PLACED → ACCEPTED</code> requires{' '}
              <code className="font-mono text-xs">payment_status == SUCCEEDED</code>.
            </li>
            <li>
              Marking an order <code className="font-mono text-xs">READY</code> stages a{' '}
              <code className="font-mono text-xs">dispatch_ready</code> outbox event for the worker.
            </li>
            <li>
              Cancelling one order in a pending batch supersedes the batch offer and requeues the surviving{' '}
              <code className="font-mono text-xs">READY</code> sibling via the outbox.
            </li>
          </ul>
        </CardContent>
      </Card>

      {/* 6. Dispatch */}
      <Card id="dispatch" className="scroll-mt-24">
        <CardHeader>
          <CardTitle className="text-lg">6. Rider Dispatch & Offer Workflow</CardTitle>
          <CardDescription>
            Global lock order: <code className="font-mono">Orders (sorted) → Riders (sorted) → DispatchOffers (sorted)</code>.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3 text-sm leading-relaxed text-muted-foreground">
          <ul className="list-inside list-disc space-y-1.5">
            <li>
              Worker queries Redis <code className="font-mono text-xs">GEOSEARCH</code> starting at{' '}
              <code className="font-mono text-xs">DISPATCH_MAX_CANDIDATES</code> (20) up to{' '}
              <code className="font-mono text-xs">DISPATCH_CANDIDATE_HARD_LIMIT</code> (200), excluding riders silent
              beyond <code className="font-mono text-xs">RIDER_OFFLINE_AFTER_SECONDS</code> (60s).
            </li>
            <li>
              Pending unexpired offers reserve rider capacity:{' '}
              <code className="font-mono text-xs text-foreground">
                reserved_load = active_load + pending_offers
              </code>
              .
            </li>
            <li>
              Offers expire after <code className="font-mono text-xs">DISPATCH_OFFER_TTL_SECONDS</code> (30s). Late
              accepts return <code className="font-mono text-xs">409 OFFER_EXPIRED</code> and stage a requeue via the
              outbox.
            </li>
            <li>
              <code className="font-mono text-xs text-foreground">POST /api/riders/{'{id}'}/offers/{'{offerId}'}/accept</code>{' '}
              and <code className="font-mono text-xs text-foreground">/decline</code> handle single offers and linked
              two-order batches atomically.
            </li>
          </ul>
        </CardContent>
      </Card>

      {/* 7. Tracking & SSE */}
      <Card id="tracking" className="scroll-mt-24">
        <CardHeader>
          <CardTitle className="text-lg">7. Tracking & Server-Sent Events (SSE)</CardTitle>
          <CardDescription>Subscribe-before-snapshot pattern with no held database session.</CardDescription>
        </CardHeader>
        <CardContent className="space-y-3 text-sm leading-relaxed text-muted-foreground">
          <p>
            Connect to{' '}
            <code className="rounded bg-surface-muted px-1.5 py-0.5 font-mono text-xs text-foreground">
              GET /api/orders/{'{order_id}'}/track
            </code>{' '}
            with an <code className="font-mono text-xs">Authorization: Bearer</code> header (preferred) or{' '}
            <code className="font-mono text-xs">?token=</code> query parameter.
          </p>
          <p>
            The server emits <code className="font-mono text-xs">snapshot</code>,{' '}
            <code className="font-mono text-xs">status_update</code>,{' '}
            <code className="font-mono text-xs">payment_update</code>,{' '}
            <code className="font-mono text-xs">dispatch_offer</code>,{' '}
            <code className="font-mono text-xs">rider_assigned</code>,{' '}
            <code className="font-mono text-xs">location_update</code>, and periodic{' '}
            <code className="font-mono text-xs">: keepalive</code> comments. Stale rider positions (missing or expired{' '}
            <code className="font-mono text-xs">last_seen</code>) are flagged{' '}
            <code className="font-mono text-xs">is_stale: true</code> and excluded from live ETA calculations.
          </p>
        </CardContent>
      </Card>

      {/* 8. Payment Webhooks */}
      <Card id="webhooks" className="scroll-mt-24">
        <CardHeader>
          <div className="flex items-center gap-2">
            <Webhook className="h-4 w-4 text-primary" aria-hidden="true" />
            <CardTitle className="text-lg">8. Payment Webhook Verification</CardTitle>
          </div>
          <CardDescription>
            Endpoint: <code className="font-mono">POST /api/payments/webhook</code>
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3 text-sm leading-relaxed text-muted-foreground">
          <pre className="overflow-x-auto rounded-md border border-border bg-background p-4 font-mono text-xs leading-relaxed text-foreground">
            <code>{`X-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>`}</code>
          </pre>
          <ul className="list-inside list-disc space-y-1.5">
            <li>Signature is verified against the exact raw request bytes before JSON parsing (constant-time compare).</li>
            <li>Timestamps outside <code className="font-mono text-xs">PAYMENT_WEBHOOK_TOLERANCE_SECONDS</code> (300s) return <code className="font-mono text-xs">401 SIGNATURE_EXPIRED</code>.</li>
            <li>Duplicate <code className="font-mono text-xs">id</code> values are ignored idempotently (<code className="font-mono text-xs">duplicate: true</code>).</li>
            <li><code className="font-mono text-xs">payment.succeeded</code> requires a positive <code className="font-mono text-xs">Decimal</code> amount matching the order total quantized to <code className="font-mono text-xs">0.01</code>.</li>
          </ul>
        </CardContent>
      </Card>

      {/* 9. Errors & Troubleshooting */}
      <Card id="errors" className="scroll-mt-24">
        <CardHeader>
          <div className="flex items-center gap-2">
            <ShieldCheck className="h-4 w-4 text-primary" aria-hidden="true" />
            <CardTitle className="text-lg">9. Error Responses & Troubleshooting</CardTitle>
          </div>
          <CardDescription>Consistent JSON error envelope across all endpoints.</CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <pre className="overflow-x-auto rounded-md border border-border bg-background p-4 font-mono text-xs leading-relaxed text-foreground">
            <code>{`{
  "error": {
    "code": "OFFER_EXPIRED",
    "message": "Offer has expired and can no longer be accepted",
    "details": { "expired_at": "2026-12-27T12:00:00+00:00" }
  }
}`}</code>
          </pre>
          <ul className="list-inside list-disc space-y-1.5 text-sm text-muted-foreground">
            <li><strong className="text-foreground">401 / 403:</strong> Missing/expired JWT, wrong role, or accessing another actor&apos;s order/rider.</li>
            <li><strong className="text-foreground">409:</strong> Illegal state transition, duplicate idempotency key with altered body, expired offer, already-assigned order, or rider at capacity.</li>
            <li><strong className="text-foreground">429:</strong> Rate limit exceeded — respect the <code className="font-mono text-xs">Retry-After</code> header.</li>
            <li><strong className="text-foreground">503:</strong> Backend dependency unavailable (<code className="font-mono text-xs">/ready</code> or fail-closed rate limiter when Redis is down).</li>
          </ul>
        </CardContent>
      </Card>
    </div>
  );
}
