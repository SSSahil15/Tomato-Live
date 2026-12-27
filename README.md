# Tomato Live

[![CI](https://github.com/SSSahil15/Tomato-Live/actions/workflows/ci.yml/badge.svg)](https://github.com/SSSahil15/Tomato-Live/actions/workflows/ci.yml)

Modular monolith backend for food order dispatch, payment webhook processing, and real-time rider tracking.

---

## Project Overview

Tomato Live models the backend of an on-demand food delivery platform running in a single city. It separates synchronous HTTP handling from asynchronous dispatch using a dedicated worker process backed by PostgreSQL and Redis:

- Customers place idempotent orders and subscribe to live order tracking over Server-Sent Events (SSE).
- Restaurants advance orders only after payment succeeds.
- A standalone dispatch worker assigns the nearest eligible online rider with available capacity, handling offer timeouts, retries, surge-aware prioritization, and optional two-order route batching.
- A deterministic, tool-calling support endpoint answers status and delay questions strictly from recorded database and Redis facts.

---

## Key Features

- **Role-Based JWT Auth:** `customer`, `restaurant`, `rider`, and `admin` roles with strict public registration rules (`admin` cannot self-register).
- **Idempotent Orders & State Machine:** `Idempotency-Key` enforcement with SHA-256 payload fingerprinting and validated order transitions.
- **Verified Payment Webhooks:** Raw-body HMAC-SHA256 signature verification, timestamp tolerance, event-ID idempotency, and exact `Decimal` amount matching.
- **Concurrency-Safe Dispatch:** Global row-lock ordering (`Orders → Riders → DispatchOffers`), capacity reservation on pending offers, atomic offer acceptance, and safe batch cancellation.
- **Transactional Outbox:** Durable business events committed atomically with database state changes and published asynchronously with at-least-once delivery.
- **Live Tracking & ETA:** High-frequency rider pings stored in Redis GEO and PostgreSQL with out-of-order rejection, stale-location detection, and SSE streaming.
- **Bonus Features:** Distributed Redis-backed rate limiting (fail-closed), priority-only surge scoring, and two-order Haversine route batching with simulation run isolation.

---

## Architecture Overview

```text
Clients (Customer / Restaurant / Rider / Admin)
                    │
                    ▼
          FastAPI API Service
       (uvicorn app.main:app)
        ├── Auth & RBAC (JWT)
        ├── Orders & State Machine
        ├── Payment Webhooks (HMAC)
        ├── Rider Location Ingestion
        ├── SSE Live Tracking
        └── Support & Ops Metrics
          │                │
          ▼                ▼
    PostgreSQL 16       Redis 7
  (orders, riders,   (GEO, Streams,
   offers, outbox)    Pub/Sub, RL)
          ▲                ▲
          │                │
      Async Dispatch Worker
       (python -m app.worker)
        ├── Outbox Publisher
        ├── Stream Consumer (XREADGROUP / XAUTOCLAIM)
        ├── Expired-Offer & Offline-Rider Sweeper
        └── Heartbeat Reporter
```

- **Global lock order:** `Orders (sorted ID) → Riders (sorted ID) → DispatchOffers (sorted ID)`.
- **No synchronous dispatch in HTTP requests:** Creating or marking an order `READY` stages a durable outbox event; the worker consumes it asynchronously from Redis Streams.
- **SSE connection hygiene:** The tracking endpoint subscribes to Redis Pub/Sub before reading the initial snapshot, then releases the database session before entering the streaming loop.

---

## Order Lifecycle

Orders move through a strict state machine enforced in [app/state_machine.py](./app/state_machine.py):

```text
PLACED ──► ACCEPTED ──► READY ──► PICKED_UP ──► DELIVERED
   │           │          │
   └───────────┴──────────┴──► CANCELLED
```

- `PLACED → ACCEPTED` requires `payment_status == SUCCEEDED`.
- `READY` stages a `dispatch_ready` event in `outbox_events` for asynchronous rider assignment.
- `CANCELLED` supersedes pending offers (including linked batch siblings), frees reserved capacity if applicable, and requeues any surviving unassigned `READY` batch sibling via the outbox.
- Illegal transitions return HTTP `409` with a consistent JSON error payload.

---

## Dispatch and Rider Assignment

Implemented in [app/services/dispatch.py](./app/services/dispatch.py), [app/services/surge.py](./app/services/surge.py), and [app/geo.py](./app/geo.py):

- **Nearest eligible rider:** Uses progressive Redis `GEOSEARCH` (starting at `DISPATCH_MAX_CANDIDATES=20`, expanding up to `DISPATCH_CANDIDATE_HARD_LIMIT=200`). Falls back to PostgreSQL only when Redis GEO returns no candidates.
- **Offline exclusion:** Riders silent beyond `RIDER_OFFLINE_AFTER_SECONDS` (default `60`s) are excluded and evicted from the GEO index.
- **Capacity reservation:** `reserved_load = active_load + count(unexpired PENDING offers)`. A rider is eligible only when `reserved_load < capacity`.
- **Offer expiration & late accepts:** Offers expire after `DISPATCH_OFFER_TTL_SECONDS` (default `30`s). Late accepts return HTTP `409 OFFER_EXPIRED` and cannot alter assignments.
- **Retry backoff:** Unassigned `READY` orders use persistent bounded exponential backoff (`orders.next_dispatch_retry_at`) to survive worker restarts and avoid flooding Redis Streams.
- **Two-order route batching (`BATCHING_ENABLED`):** Pairs compatible unassigned `READY` orders using straight-line Haversine pickup distance and delivery detour limits. Both orders are accepted, declined, expired, or cancelled together—never partially. Orders with a `simulation_run_id` only batch with the same simulation run.
- **Surge-aware prioritization (`SURGE_ENABLED`):** Uses a cached demand-to-supply ratio (excluding simulation orders) to adjust candidate priority scoring only. It never changes customer prices or order totals.

---

## Transactional Outbox and Reliability

Implemented in [app/services/outbox.py](./app/services/outbox.py) and driven by [app/worker.py](./app/worker.py):

- **Durable events via `outbox_events`:** Order creation `status_update`, status transitions `status_update`, payment webhook `payment_update`, `READY` dispatch jobs, batch sibling cancellation requeues, `decline_offer()` requeues, late-expiry `accept_offer()` requeues, `sweep_expired_offers()` requeues, and `retry_unassigned_ready_orders()` requeues are all committed in the same PostgreSQL transaction as the state change.
- **At-least-once delivery:** The publisher claims rows using `SELECT ... FOR UPDATE SKIP LOCKED`, performs Redis I/O outside any open write transaction, and commits each published row individually to minimize the crash window.
- **Retry & recovery:** Failed publications retry with bounded exponential backoff up to `OUTBOX_MAX_ATTEMPTS`. Abandoned `PROCESSING` claims are reclaimed after `OUTBOX_CLAIM_TIMEOUT_SECONDS`.
- **Stream consumer concurrency:** `WORKER_MAX_CONCURRENCY` bounds concurrent dispatch tasks using `asyncio.Semaphore`. Messages are acknowledged (`XACK`) only after successful processing, failed messages stay pending for `XAUTOCLAIM` recovery, and shutdown drains in-flight tasks.
- **Transient best-effort notifications:** High-frequency `location_update` pings ([app/services/locations.py](./app/services/locations.py)) and post-commit `dispatch_offer` / `rider_assigned` SSE hints bypass the outbox intentionally because authoritative state lives in PostgreSQL.

---

## Authentication and Security

- **JWT authentication:** Implemented in [app/security.py](./app/security.py) and [app/routers/auth.py](./app/routers/auth.py).
- **Public registration restriction:** `POST /api/auth/register` allows only `customer`, `restaurant`, and `rider`. Attempting to register as `admin` is rejected.
- **Admin bootstrap:** Create administrators only via the CLI script [scripts/bootstrap_admin.py](./scripts/bootstrap_admin.py).
- **Production fail-fast validation:** When `ENV=production`, startup rejects `EVAL_MODE=true`, missing/weak/placeholder `JWT_SECRET` (must be ≥ 32 chars), and missing/weak/test `PAYMENT_WEBHOOK_SECRET` (must be ≥ 24 chars, rejecting `whsec_aiopen_r2_test`). The worker skips JWT/webhook secret checks because it does not issue or verify tokens or webhooks.
- **CORS & proxy safety:** Wildcard CORS origins disable `allow_credentials`. `X-Forwarded-For` is trusted only from peers listed in `TRUSTED_PROXY_IPS`.
- **Rate limiting:** Atomic Redis-backed fixed-window rate limiting ([app/rate_limit.py](./app/rate_limit.py)) returns HTTP `429` with `Retry-After` headers and fails closed with HTTP `503` if Redis is unavailable. Rider location updates are keyed by authenticated `actor.id` so one rider cannot exhaust another rider's quota.

---

## Payment Webhook Verification

Implemented in [app/services/payments.py](./app/services/payments.py) and [app/routers/payments.py](./app/routers/payments.py):

- **Endpoint:** `POST /api/payments/webhook`
- **Signature header:** `X-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>`
- **Raw-body verification:** HMAC-SHA256 is computed over the exact raw request bytes before JSON parsing and compared in constant time.
- **Replay & timestamp protection:** Rejects timestamps outside `PAYMENT_WEBHOOK_TOLERANCE_SECONDS` (default `300`s).
- **Idempotency:** Duplicate `id` (`event_id`) deliveries return `ignored_duplicate` without re-processing payment state.
- **Exact `Decimal` validation:** `payment.succeeded` requires a positive finite amount matching the order total quantized to `0.01`.

---

## Location Tracking and ETA

- **Ingestion (`POST /api/riders/{id}/location`):** Persists latest coordinates in PostgreSQL and writes high-frequency updates to Redis GEO, `last_seen`, and metadata hashes.
- **Out-of-order protection:** Rejects pings with older timestamps or non-increasing `version` values.
- **Stale detection:** Redis GEO coordinates with missing or unparseable `last_seen` timestamps are always treated as stale (`is_stale: true`, `location_source: "last_known"`).
- **ETA fallback:** Live rider ETA is computed only from fresh coordinates using `RIDER_ASSUMED_SPEED_KMH`. Stale or missing rider positions fall back cleanly instead of reporting a misleading live ETA.
- **SSE streaming (`GET /api/orders/{id}/track`):** Authenticates strictly via `Authorization: Bearer <token>` header (query-parameter tokens are rejected), sends an initial snapshot plus live status, assignment, payment, and location events with periodic keepalives.

---

## Support API and Operational Metrics

- **`POST /api/support/ask`:** Grounded deterministic tool-calling support ([app/services/support.py](./app/services/support.py)) accessible to the order owner, assigned rider, or admin. Reports order status, timeline, dispatch attempts, location freshness (`is_stale`, `location_source`, `eta_source`), and delay classification (`PAYMENT_PENDING` respects `DELAY_PAYMENT_GRACE_SECONDS`). Never invents statuses or live ETAs.
- **`GET /api/support/ops/delays` (admin):** Bulk-loaded list of delayed active orders (no N+1 queries).
- **`GET /api/support/ops/surge` (admin):** Current cached surge demand snapshot.
- **`GET /api/support/ops/metrics` (admin):** Dispatch stream length, Redis memory stats (`used_memory_bytes`, `maxmemory_bytes`, `memory_utilization_ratio`), active worker heartbeats, outbox status counts and oldest pending age, pending/expired offers, online/stale rider counts, and surge state. Redis errors degrade gracefully without crashing the endpoint.
- **Probes:** `GET /health` (lightweight liveness), `GET /ready` (verifies PostgreSQL `SELECT 1` and Redis `PING`, returning `503` if unavailable), `GET /docs` (OpenAPI UI).

---

## Technology Stack

- **Language & Runtime:** Python 3.12+
- **Web Framework:** FastAPI, Uvicorn (standard), Pydantic v2, `pydantic-settings`
- **Database & Migrations:** PostgreSQL 16, SQLAlchemy 2 (async), `asyncpg`, Alembic
- **Cache, GEO, Queues & Pub/Sub:** Redis 7
- **Auth & HTTP:** PyJWT, HTTPX
- **Testing:** pytest, `pytest-asyncio`, `aiosqlite`, `fakeredis`
- **Containers & CI:** Docker, Docker Compose, GitHub Actions

---

## Repository Structure

```text
.
├── .dockerignore
├── .env.example
├── .github/workflows/
│   ├── ci.yml
│   └── portal-ci.yml
├── .gitignore
├── Dockerfile
├── README.md
├── alembic.ini
├── alembic/
│   ├── env.py
│   ├── script.py.mako
│   └── versions/
│       ├── 0001_initial_schema.py
│       ├── 0002_dispatch_retry_backoff.py
│       ├── 0003_dispatch_batches.py
│       ├── 0004_order_simulation_run_id.py
│       └── 0005_security_outbox_location_hardening.py
├── app/
│   ├── config.py
│   ├── db.py
│   ├── errors.py
│   ├── geo.py
│   ├── main.py
│   ├── models.py
│   ├── rate_limit.py
│   ├── redis_client.py
│   ├── schemas.py
│   ├── security.py
│   ├── state_machine.py
│   ├── worker.py
│   ├── routers/
│   │   ├── auth.py
│   │   ├── eval.py
│   │   ├── orders.py
│   │   ├── payments.py
│   │   ├── riders.py
│   │   └── support.py
│   └── services/
│       ├── auth.py
│       ├── dispatch.py
│       ├── locations.py
│       ├── orders.py
│       ├── outbox.py
│       ├── payments.py
│       ├── support.py
│       ├── surge.py
│       └── tracking.py
├── docker-compose.yml
├── portal/                         # Optional React + TypeScript + Vite Developer Portal
│   ├── Dockerfile
│   ├── nginx.conf
│   ├── package.json
│   ├── README.md
│   └── src/
├── pyproject.toml
├── requirements-dev.txt
├── requirements.txt
├── scripts/
│   ├── bootstrap_admin.py
│   └── simulate.py
└── tests/
    ├── conftest.py
    ├── test_api_contracts.py
    ├── test_bonus_features.py
    ├── test_dispatch_concurrency.py
    ├── test_post_push_hardening.py
    ├── test_production_hardening.py
    ├── test_security_reliability.py
    └── test_unit_core.py
```

---

## Prerequisites

- Python 3.12+
- Docker & Docker Compose (recommended for PostgreSQL 16 and Redis 7, or full stack)
- Git

---

## Installation and Local Setup

```bash
git clone https://github.com/SSSahil15/Tomato-Live.git
cd Tomato-Live

# Create and activate a virtual environment
python3.12 -m venv .venv
source .venv/bin/activate

# Install runtime and test dependencies
pip install -r requirements-dev.txt

# Copy environment template
cp .env.example .env
```

---

## Environment Configuration

All variables are defined in [.env.example](./.env.example) and loaded by [app/config.py](./app/config.py).

| Variable | Required | Dev Default | Notes / Production Guidance |
| --- | --- | --- | --- |
| `APP_NAME` | No | `Tomato Live` | Service display name |
| `ENV` | No | `development` | Set to `production` to enforce startup security checks |
| `DEBUG` | No | `false` | Keep `false` in production |
| `LOG_LEVEL` | No | `INFO` | Standard Python log level |
| `PORT` | No | `8000` | API bind, Compose port mapping, and container healthcheck port |
| `EVAL_MODE` | No | `false` | Enables `POST /api/eval/actors`; **must be `false` in production** |
| `ALLOWED_ORIGINS` | No | `http://localhost:3000,http://localhost:8000` | Comma-separated origins; avoid `*` with credentials |
| `DATABASE_URL` | Yes | `postgresql+asyncpg://tomato:tomato@localhost:5432/tomato` | Async PostgreSQL URL for API, worker, and Alembic |
| `REDIS_URL` | Yes | `redis://localhost:6379/0` | Redis connection URL |
| `REDIS_SOCKET_TIMEOUT_SECONDS` | No | `5.0` | Redis socket timeout |
| `REDIS_CONNECT_TIMEOUT_SECONDS` | No | `5.0` | Redis connect timeout |
| `REDIS_HEALTH_CHECK_INTERVAL_SECONDS` | No | `30` | Redis connection health-check interval |
| `JWT_SECRET` | Yes (prod) | *(placeholder in dev)* | Must be ≥ 32 random chars in production |
| `JWT_ALGORITHM` | No | `HS256` | JWT signing algorithm |
| `JWT_EXPIRE_MINUTES` | No | `1440` | Token lifetime in minutes |
| `PAYMENT_WEBHOOK_SECRET` | Yes (prod) | `whsec_aiopen_r2_test` | Evaluation default; **rejected in production** (≥ 24 chars required) |
| `PAYMENT_WEBHOOK_TOLERANCE_SECONDS` | No | `300` | Max allowed webhook timestamp skew |
| `DISPATCH_STREAM` | No | `dispatch:orders` | Redis Stream name |
| `DISPATCH_GROUP` | No | `dispatch-workers` | Redis consumer group name |
| `DISPATCH_CONSUMER` | No | *(auto)* | Unique per-worker consumer name (defaults to `worker-<host>-<pid>`) |
| `DISPATCH_SEARCH_RADIUS_KM` | No | `5.0` | Radius for candidate rider search |
| `DISPATCH_MAX_CANDIDATES` | No | `20` | Initial Redis `GEOSEARCH` window |
| `DISPATCH_CANDIDATE_HARD_LIMIT` | No | `200` | Maximum expanded `GEOSEARCH` candidate window |
| `DISPATCH_OFFER_TTL_SECONDS` | No | `30` | Pending offer expiration window |
| `DISPATCH_RETRY_BASE_SECONDS` | No | `10` | Initial retry backoff cooldown |
| `DISPATCH_RETRY_MAX_SECONDS` | No | `120` | Maximum retry backoff cooldown |
| `RIDER_OFFLINE_AFTER_SECONDS` | No | `60` | Silence threshold before rider is marked offline/stale |
| `WORKER_SWEEP_INTERVAL_SECONDS` | No | `1.0` | Worker sweeper cadence |
| `WORKER_CLAIM_IDLE_MS` | No | `30000` | Idle time before `XAUTOCLAIM` reclaims pending messages |
| `WORKER_HEARTBEAT_TTL_SECONDS` | No | `30` | Redis TTL for worker heartbeat keys |
| `WORKER_MAX_CONCURRENCY` | No | `4` | Max concurrent stream dispatch tasks per worker |
| `DELAY_PAYMENT_GRACE_SECONDS` | No | `120` | Grace period before pending payment is classified as delayed |
| `OUTBOX_BATCH_SIZE` | No | `50` | Max outbox rows claimed per publisher pass |
| `OUTBOX_MAX_ATTEMPTS` | No | `8` | Max publish attempts before marking `FAILED` |
| `OUTBOX_RETRY_BASE_SECONDS` | No | `5` | Initial outbox retry backoff |
| `OUTBOX_RETRY_MAX_SECONDS` | No | `120` | Maximum outbox retry backoff |
| `OUTBOX_CLAIM_TIMEOUT_SECONDS` | No | `60` | Age after which stale `PROCESSING` outbox claims are recovered |
| `RIDER_DEFAULT_CAPACITY` | No | `2` | Default concurrent orders per rider |
| `RIDER_ASSUMED_SPEED_KMH` | No | `25.0` | Assumed speed used for ETA calculation |
| `PREP_BUFFER_MINUTES` | No | `5` | Preparation buffer added to pre-pickup ETA |
| `RATE_LIMIT_ENABLED` | No | `true` | Enable Redis-backed rate limiting |
| `TRUSTED_PROXY_IPS` | No | `127.0.0.1` | Peers allowed to supply `X-Forwarded-For` |
| `RATE_LIMIT_AUTH_LOGIN` | No | `20` | Max login requests per window |
| `RATE_LIMIT_AUTH_REGISTER` | No | `10` | Max registration requests per window |
| `RATE_LIMIT_AUTH_WINDOW_SECONDS` | No | `60` | Auth rate-limit window |
| `RATE_LIMIT_ORDERS_CREATE` | No | `120` | Max order creations per window |
| `RATE_LIMIT_ORDERS_WINDOW_SECONDS` | No | `60` | Order rate-limit window |
| `RATE_LIMIT_RIDER_LOCATION` | No | `120` | Max rider location pings per window |
| `RATE_LIMIT_RIDER_LOCATION_WINDOW_SECONDS` | No | `60` | Location rate-limit window |
| `RATE_LIMIT_SUPPORT_ASK` | No | `30` | Max support queries per window |
| `RATE_LIMIT_SUPPORT_WINDOW_SECONDS` | No | `60` | Support rate-limit window |
| `RATE_LIMIT_PAYMENT_WEBHOOK` | No | `300` | Max webhook calls per window |
| `RATE_LIMIT_WEBHOOK_WINDOW_SECONDS` | No | `60` | Webhook rate-limit window |
| `SURGE_ENABLED` | No | `true` | Priority-only surge scoring |
| `SURGE_DEMAND_WINDOW_SECONDS` | No | `300` | Demand lookback window |
| `SURGE_MIN_READY_ORDERS` | No | `5` | Minimum ready orders before surge activates |
| `SURGE_RATIO_THRESHOLD` | No | `1.5` | Demand-to-supply ratio threshold |
| `SURGE_MAX_MULTIPLIER` | No | `3.0` | Cap on surge multiplier |
| `SURGE_DISTANCE_PENALTY_KM` | No | `1.5` | Load-balancing penalty weight under surge |
| `SURGE_CACHE_TTL_SECONDS` | No | `5` | Cache TTL for surge snapshots |
| `BATCHING_ENABLED` | No | `true` | Enable two-order route batching |
| `BATCH_MAX_PICKUP_DISTANCE_KM` | No | `1.0` | Max straight-line distance between pickups |
| `BATCH_MAX_DELIVERY_DETOUR_KM` | No | `1.5` | Max extra delivery detour allowed |
| `BATCH_CANDIDATE_LIMIT` | No | `15` | Max candidate partner orders evaluated |
| `LLM_PROVIDER` | No | `deterministic` | Optional; deterministic tool-calling is default |

Additionally, [docker-compose.yml](./docker-compose.yml) reads `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, `FORWARDED_ALLOW_IPS` (defaults to `127.0.0.1`), and `PORTAL_PORT` (defaults to `8080` when using `--profile portal`).

---

## Database Migrations

Single linear Alembic migration chain:

1. `0001_initial_schema` — Core tables, constraints, and partial unique indexes
2. `0002_dispatch_retry_backoff` — `orders.dispatch_retry_count`, `orders.next_dispatch_retry_at`
3. `0003_dispatch_batches` — `batch_id`, `batch_sequence`
4. `0004_order_simulation_run_id` — `orders.simulation_run_id` for simulation batch isolation
5. `0005_security_outbox_location_hardening` — `riders.last_location_version`, `orders.idempotency_fingerprint`, `batch_route_stops`, `outbox_events`

Apply migrations and verify revision:

```bash
alembic upgrade head
alembic current
```

---

## Running the API and Worker

Ensure PostgreSQL and Redis are running (for example, `docker compose up -d postgres redis`) and migrations are applied:

```bash
# Bootstrap an admin account (optional; public registration rejects 'admin')
ADMIN_EMAIL=<admin-email> ADMIN_PASSWORD=<strong-password-12+-chars> ADMIN_NAME="Ops Admin" \
  python -m scripts.bootstrap_admin

# Terminal 1: Start API
uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --proxy-headers --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-127.0.0.1}"

# Terminal 2: Start async dispatch worker
python -m app.worker
```

---

## Running Tests

Test fixtures in [tests/conftest.py](./tests/conftest.py) validate `TEST_DATABASE_URL` and `TEST_REDIS_URL` before running destructive setup (`drop_all` / `flushdb`): they reject `ENV=production`, non-local hosts, protected database names (`postgres`, `tomato`, `production`, `prod`, `main`, `default`), and Redis DB `0`.

```bash
# 1. Python compilation check
python -m compileall -q app tests scripts alembic

# 2. SQLite + fakeredis suite (PostgreSQL-only row-lock test skips cleanly)
pytest -v

# 3. PostgreSQL 16 + Redis 7 integration suite (dedicated test DB and Redis DB >= 1)
TEST_DATABASE_URL="postgresql+asyncpg://tomato:tomato@localhost:5432/tomato_test" \
TEST_REDIS_URL="redis://localhost:6379/1" \
pytest -v

# 4. Fresh migration verification (as run in CI)
DATABASE_URL="postgresql+asyncpg://tomato:tomato@localhost:5432/tomato_migrations" alembic upgrade head
DATABASE_URL="postgresql+asyncpg://tomato:tomato@localhost:5432/tomato_migrations" alembic current
```

GitHub Actions runs two workflows:
- [.github/workflows/ci.yml](./.github/workflows/ci.yml) — SQLite + `fakeredis` tests, PostgreSQL 16 + Redis 7 integration tests, and fresh database migration verification.
- [.github/workflows/portal-ci.yml](./.github/workflows/portal-ci.yml) — Path-filtered portal CI running `npm ci`, `npm run typecheck`, `npm run build`, `npm audit --audit-level=high`, and `docker build ./portal`.

> **Note:** `ruff`, `mypy`, and `pip-audit` are not currently configured in this repository or installed in CI.

---

## Developer Portal (Optional Bonus)

The repository includes an optional React 18 + TypeScript + Vite Developer Portal inside [portal/](./portal/) (see [portal/README.md](./portal/README.md)). It never replaces FastAPI's built-in `/docs`, `/redoc`, or `/openapi.json` endpoints, and the backend operates independently without it.

**Features:**
- **Overview (`/`):** Separate live `/health` and `/ready` dependency cards (auto-refresh every `30s`, paused when hidden, manual refresh).
- **API Reference (`/reference`):** Lazy-loaded **Scalar** OpenAPI reference backed by live `/openapi.json` (light/dark theme synced; cloud Ask AI and localhost Developer Tools disabled).
- **Playground (`/playground`):** Dynamic OpenAPI endpoint explorer, request builder, response inspector, and redacted cURL export (auto-attaches in-memory Bearer token).
- **Live Tracking (`/tracking`):** Authenticated `fetch()` SSE stream viewer (`Authorization: Bearer` header, never `?token=`) with multiline parsing, keepalive tracking, bounded backoff, and auto-abort on logout.
- **Support AI (`/support`):** Stateless inspector for `POST /api/support/ask` displaying grounded answers, delay classification, and all 5 backend tool calls (`get_order_details`, `get_order_timeline`, `get_dispatch_attempts`, `get_latest_rider_location`, `classify_delay_reason`).
- **Live Operations (`/ops`):** Admin-only dashboard backed by a single shared polling hook (`useOpsDashboard`) covering `/api/support/ops/metrics`, `/surge`, and `/delays`.
- **Architecture & Guides (`/guides`):** Integration docs covering setup, auth, state machine, dispatch, SSE, webhooks, and errors.

> **Security:** Access tokens (JWTs) are stored strictly in React memory (never in `localStorage`, `sessionStorage`, cookies, or URL query parameters). Refreshing the browser clears the session.

**Run locally with Vite dev server (Node 22 LTS):**

```bash
cd portal
npm ci
# Optional: override proxy target (default: http://localhost:8000)
# VITE_API_PROXY_TARGET=http://localhost:8000 npm run dev
npm run dev
```

Portal runs at `http://localhost:5173` and proxies `/api`, `/health`, `/ready`, `/openapi.json`, `/docs`, and `/redoc` to `VITE_API_PROXY_TARGET`.

---

## Docker Deployment

```bash
cp .env.example .env
# Edit .env with strong production secrets and ENV=production before deploying

# Backend only (default; postgres, redis, migrate, api, worker)
docker compose up --build -d

# Full stack (backend + optional Developer Portal on ${PORTAL_PORT:-8080})
docker compose --profile portal up --build -d

# Stop only the portal without affecting backend services or volumes
docker compose --profile portal stop portal

docker compose ps
```

Services defined in [docker-compose.yml](./docker-compose.yml):

- `postgres`: PostgreSQL 16 on the private `backend` network, bound to `${POSTGRES_BIND_HOST:-127.0.0.1}:5432`
- `redis`: Redis 7 with AOF, `--maxmemory 256mb --maxmemory-policy noeviction`, and optional `--requirepass "$REDIS_PASSWORD"` on the private `backend` network, bound to `${REDIS_BIND_HOST:-127.0.0.1}:6379`
- `migrate`: Runs `alembic upgrade head` once on `backend` before API and worker start
- `api`: Runs Uvicorn as non-root `appuser` connected to both `edge` and `backend`, with `/ready` healthcheck respecting `PORT` and forwarded headers restricted to `TRUSTED_PROXY_IPS` / `FORWARDED_ALLOW_IPS`
- `worker`: Runs `python -m app.worker` as non-root `appuser` on `backend` only, sharing Redis authentication settings with `api`
- `portal` *(optional, `profiles: ["portal"]`)*: Multi-stage pinned Node 22 LTS + unprivileged Nginx (`uid=101`, port `8080`) on `edge` **only** (cannot reach `postgres`, `redis`, or `worker` directly). Overwrites `X-Forwarded-For` with `$remote_addr` and proxies `/api/*`, `/api/orders/*/track` (unbuffered SSE), `/health`, `/ready`, `/openapi.json`, `/docs`, and `/redoc` same-origin to `http://api:${API_PORT}`. Container liveness is at `/portal-health`.

### HTTPS / TLS Termination & Production Exposure

- **TLS is NOT terminated by the FastAPI API or the portal Nginx container.** Both containers speak plain HTTP internally (`PORT`, default `8000`, and `8080` for Nginx) so local development works over HTTP without self-signed certificates.
- In production, **terminate HTTPS/TLS at an external load balancer or ingress reverse proxy** (for example, AWS ALB, Cloud Load Balancing, Cloudflare, Caddy, or Traefik), and forward traffic only to the public ingress service (`portal:8080` or `api:8000` when running backend-only).
- Never expose `postgres:5432`, `redis:6379`, or `worker` publicly.
- Set `TRUSTED_PROXY_IPS` (and `FORWARDED_ALLOW_IPS`) strictly to the exact IP address(es) or CIDR subnet of your trusted reverse proxy/load balancer — never `*` in production.
- Production startup (`ENV=production`) fails fast if `EVAL_MODE=true`, `TRUSTED_PROXY_IPS` contains `*` or an invalid entry, `DATABASE_URL` uses default/empty credentials, `REDIS_PASSWORD` / Redis URL password is missing or a placeholder, `JWT_SECRET` is weak/placeholder (`< 32` chars), or `PAYMENT_WEBHOOK_SECRET` is weak/placeholder (`< 24` chars).

### Dead-Letter Queue (DLQ) Inspection & Replay

Messages that fail `WORKER_MAX_RETRIES` (default `5`) times are persisted to `DISPATCH_DLQ_STREAM` (default `dispatch:orders:dlq`) **before** being acknowledged on the primary stream. Monitor `dispatch_dlq_length` on `GET /api/support/ops/metrics`.

```bash
# Inspect dead-lettered entries (does not modify the stream)
redis-cli XRANGE dispatch:orders:dlq - + COUNT 20

# After resolving the root cause, replay a single order safely back to the primary stream
redis-cli XADD dispatch:orders '*' order_id "<ORDER_ID>" reason "DLQ_REPLAY"
```

---

## API Documentation

Interactive OpenAPI docs are available at `http://localhost:8000/docs` (ReDoc at `/redoc`, schema at `/openapi.json`).

| Method | Path | Auth | Summary |
| --- | --- | --- | --- |
| `GET` | `/health` | Public | Lightweight liveness check |
| `GET` | `/ready` | Public | Dependency readiness check (`SELECT 1` + Redis `PING`) |
| `GET` | `/docs` | Public | OpenAPI / Swagger UI |
| `POST` | `/api/auth/register` | Public (rate limited) | Register `customer`, `restaurant`, or `rider` (`admin` rejected) |
| `POST` | `/api/auth/token` | Public (rate limited) | Login and receive JWT |
| `GET` | `/api/auth/me` | JWT | Current authenticated actor |
| `POST` | `/api/orders` | `customer` / `admin` (rate limited) | Create order (`Idempotency-Key` required; mismatch returns `409`) |
| `GET` | `/api/orders/{order_id}` | Owner / Assigned / Admin | Order details, ETA, and rider location freshness |
| `POST` | `/api/orders/{order_id}/status` | Role-gated | Legal state transition and batch cancellation |
| `GET` | `/api/orders/{order_id}/track` | JWT (`Authorization: Bearer` header only) | SSE live tracking stream |
| `POST` | `/api/riders/{rider_id}/location` | `rider` / `admin` (rate limited by `actor.id`) | Record rider location ping |
| `GET` | `/api/riders/{rider_id}/offers` | `rider` / `admin` | Active pending offers for the rider |
| `POST` | `/api/riders/{rider_id}/offers/{offer_id}/accept` | `rider` / `admin` | Atomically accept offer or linked 2-order batch |
| `POST` | `/api/riders/{rider_id}/offers/{offer_id}/decline` | `rider` / `admin` | Decline offer or linked batch and requeue via outbox |
| `POST` | `/api/payments/webhook` | `X-Signature` HMAC (rate limited) | Process signed payment event idempotently |
| `POST` | `/api/support/ask` | Owner / Assigned / Admin (rate limited) | Grounded support answer and delay classification |
| `GET` | `/api/support/ops/delays` | `admin` | Bulk-loaded delayed active orders |
| `GET` | `/api/support/ops/surge` | `admin` | Cached surge snapshot |
| `GET` | `/api/support/ops/metrics` | `admin` | Queue lag, Redis memory, outbox, workers, and rider freshness |
| `POST` | `/api/eval/actors` | `EVAL_MODE=true` (non-prod only) | Seed evaluation actors |

---

## Simulation and Performance Validation

With the API and worker running in a non-production environment with `EVAL_MODE=true`:

```bash
python scripts/simulate.py \
  --base-url http://localhost:8000 \
  --riders 100 \
  --orders 200 \
  --capacity 3 \
  --restaurants 10 \
  --wait-seconds 60
```

[scripts/simulate.py](./scripts/simulate.py) validates burst correctness invariants (assignment completeness, zero double assignments, capacity limits, batch containment via `simulation_run_id`, and distinct `409` error codes).

> **Performance note:** The 200-order / 100-rider simulation is a burst and correctness test. **Sustained 50,000 orders/day capacity is a target and has not been benchmarked** under prolonged load.

---

## Current Limitations

- Sustained 50,000 orders/day throughput has not yet been benchmarked.
- Route batching uses straight-line Haversine distance rather than road-network routing.
- Surge scoring is computed globally across non-simulation orders rather than partitioned by geographic zone.
- `ruff`, `mypy`, and `pip-audit` are not yet integrated into CI.
- Local Docker Compose binds PostgreSQL and Redis for development; production deployments should use managed or network-isolated database/Redis instances with TLS.

---

## Future Improvements

- Add `ruff`, `mypy`, and `pip-audit` checks to GitHub Actions.
- Run sustained peak-load benchmarks with documented hardware, traffic profiles, and p95/p99 latency targets.
- Partition surge scoring geographically (for example, by geohash or city zone).
- Integrate road-network distance/ETA routing for batching and live delivery estimates.
