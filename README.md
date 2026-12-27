# Tomato Live

Real-time food order dispatch, payment verification, and live rider tracking backend with an optional React Developer Portal.

[![Backend CI](https://github.com/SSSahil15/Tomato-Live/actions/workflows/ci.yml/badge.svg)](https://github.com/SSSahil15/Tomato-Live/actions/workflows/ci.yml)
[![Portal CI](https://github.com/SSSahil15/Tomato-Live/actions/workflows/portal-ci.yml/badge.svg)](https://github.com/SSSahil15/Tomato-Live/actions/workflows/portal-ci.yml)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![PostgreSQL 16](https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&logoColor=white)
![Redis 7](https://img.shields.io/badge/Redis-7-DC382D?logo=redis&logoColor=white)
![Node.js 24](https://img.shields.io/badge/Node.js-24-339933?logo=node.js&logoColor=white)

**Links:** [Repository](https://github.com/SSSahil15/Tomato-Live) · [Portal Guide](./portal/README.md) · [Environment Template](./.env.example)

Tomato Live is a backend-first, real-time food delivery order management and dispatch platform. It handles order lifecycle management, payment verification, automatic rider assignment, live location tracking, asynchronous processing, and operational monitoring.

---

## Project Overview

On-demand food delivery requires reliable coordination across four actors simultaneously:

- **Customers** place orders without risking duplicate charges and follow delivery progress in real time.
- **Restaurants** accept and prepare orders only after payment is cryptographically verified.
- **Riders** receive fair, capacity-safe delivery offers based on live proximity and availability.
- **Administrators** monitor queue health, delays, surge conditions, dead-lettered jobs, and rider freshness.

Reliable dispatch matters because naive synchronous assignment inside HTTP requests breaks under load, causes race conditions (double-assigned orders or overloaded riders), and loses work when Redis or a worker restarts. Tomato Live separates synchronous API requests from asynchronous dispatch using PostgreSQL as the source of truth, a transactional outbox for durable event delivery, and a dedicated worker consuming Redis Streams.

---

## Main Features — Core Backend

### 1. Authentication and Role-Based Access Control
- JWT authentication covering `customer`, `restaurant`, `rider`, and `admin` roles ([app/security.py](./app/security.py), [app/routers/auth.py](./app/routers/auth.py)).
- Public registration (`POST /api/auth/register`) strictly rejects `admin` self-registration; administrators are created only via [scripts/bootstrap_admin.py](./scripts/bootstrap_admin.py).
- **Why it matters:** Prevents privilege escalation and enforces strict resource ownership across orders, rider endpoints, and operations dashboards.

### 2. Order Management
- `Idempotency-Key` enforcement backed by SHA-256 payload fingerprinting (plus durable column comparison for legacy pre-`0005` rows with `NULL` fingerprints) in [app/services/orders.py](./app/services/orders.py).
- Validated order state machine (`PLACED → ACCEPTED → READY → PICKED_UP → DELIVERED`, plus legal `CANCELLED` transitions) in [app/state_machine.py](./app/state_machine.py).
- Customer data isolation strips cross-order batch metadata (`batch_id`, `batch_sequence`, `batch_route_stops`, sibling IDs) from customer and restaurant responses, SSE events, and support timelines.
- **Why it matters:** Prevents duplicate orders on network retries, blocks illegal state jumps with HTTP `409`, and protects customer privacy.

### 3. Payment Verification
- Raw-body HMAC-SHA256 signature verification via `X-Signature: t=<unix>,v1=<hex>` with constant-time comparison and configurable timestamp tolerance ([app/services/payments.py](./app/services/payments.py)).
- Event-ID idempotency and exact `Decimal` amount validation (`0.01` quantization).
- **Why it matters:** Prevents spoofed webhooks, replay attacks, double processing, and underpayment fraud.

### 4. Automatic Rider Dispatch
- Progressive Redis `GEOSEARCH` candidate discovery (`DISPATCH_MAX_CANDIDATES=20`, expanding up to `DISPATCH_CANDIDATE_HARD_LIMIT=200`) with automatic PostgreSQL fallback when Redis GEO has no candidates ([app/services/dispatch.py](./app/services/dispatch.py)).
- Eligibility checks exclude silent/offline riders (`RIDER_OFFLINE_AFTER_SECONDS=60`) and reserve capacity on unexpired pending offers (`reserved_load = active_load + unexpired PENDING offers < capacity`).
- Offer expiration (`DISPATCH_OFFER_TTL_SECONDS=30`), late-accept rejection (`409 OFFER_EXPIRED`), and persistent exponential retry backoff (`orders.next_dispatch_retry_at`).
- **Why it matters:** Prevents double assignment, never exceeds rider capacity, and recovers cleanly from timeouts or restarts.

### 5. Real-Time Tracking
- High-frequency rider pings persisted in PostgreSQL and updated atomically in Redis GEO, `last_seen`, and metadata hashes via a Lua script enforcing `(effective_ts, version)` monotonicity ([app/redis_client.py](./app/redis_client.py), [app/services/locations.py](./app/services/locations.py)).
- Missing or unparseable `last_seen` timestamps are always marked stale (`is_stale: true`, `location_source: "last_known"`), and live ETAs never use stale coordinates.
- Authenticated SSE streaming (`GET /api/orders/{id}/track`) subscribes to Redis Pub/Sub before reading the snapshot, closes the DB session before streaming, emits periodic keepalives, and enforces `Authorization: Bearer <token>` headers only ([app/services/tracking.py](./app/services/tracking.py)).
- **Why it matters:** Prevents out-of-order pings from jumping riders backward, avoids misleading live ETAs, and eliminates long-lived database session leaks.

### 6. Asynchronous Processing
- Separate API (`uvicorn app.main:app`) and worker (`python -m app.worker`) processes.
- Transactional outbox (`outbox_events`) commits state changes and outbound events together in PostgreSQL; the publisher claims rows with `SELECT ... FOR UPDATE SKIP LOCKED` and commits each published row individually ([app/services/outbox.py](./app/services/outbox.py)).
- Redis Streams consumer group driven by a bounded `asyncio.Queue` and a fixed pool of `WORKER_MAX_CONCURRENCY` worker coroutines, with explicit backpressure, graceful drain shutdown, and bounded `XAUTOCLAIM` recovery ([app/worker.py](./app/worker.py)).
- **Why it matters:** Keeps HTTP requests fast, guarantees at-least-once event delivery across Redis outages, and prevents unbounded memory growth during traffic spikes.

### 7. Support and Operations
- Deterministic, database-grounded tool-calling support (`POST /api/support/ask`) reports order details, timeline, dispatch attempts, location freshness, and delay classifications strictly from recorded facts ([app/services/support.py](./app/services/support.py)). It does not use an external LLM.
- Admin operational endpoints (`/api/support/ops/delays`, `/surge`, `/metrics`) expose SQL-threshold-filtered delayed orders, cached surge state, Redis stream `length`/`pending`/`lag`/`dlq_length`, outbox `PENDING` and stale `PROCESSING` ages, Redis memory, worker heartbeats, and `support_engine: "deterministic_rules"` ([app/routers/support.py](./app/routers/support.py)).
- **Why it matters:** Gives operators accurate, grounded visibility without fabricated metrics or N+1 queries.

---

## Bonus Features and Engineering Additions

The following capabilities extend the core backend and are clearly separated from mandatory requirements:

### 1. Two-Order Route Batching
- Pairs compatible unassigned `READY` orders using straight-line Haversine pickup distance (`BATCH_MAX_PICKUP_DISTANCE_KM`) and delivery detour limits (`BATCH_MAX_DELIVERY_DETOUR_KM`) inside [app/services/dispatch.py](./app/services/dispatch.py).
- Linked offers are accepted, declined, or expired atomically—preventing partial batch assignment. When one order in an accepted batch is cancelled ([app/services/orders.py](./app/services/orders.py)), both orders are detached cleanly so no active route retains cancelled coordinates.
- Orders tagged with `simulation_run_id` batch strictly within the same simulation run so evaluation runs never mix with historical orders.

### 2. Surge-Aware Dispatch
- Implemented in [app/services/surge.py](./app/services/surge.py) (excluding simulation orders).
- Computes a cached demand-to-supply ratio (`SURGE_CACHE_TTL_SECONDS`) and adjusts rider candidate priority scoring under high load (`SURGE_DISTANCE_PENALTY_KM`, `SURGE_MAX_MULTIPLIER`).
- **Priority only:** Never changes customer pricing or order totals.

### 3. Redis-Backed Rate Limiting
- Implemented in [app/rate_limit.py](./app/rate_limit.py) using atomic fixed-window Redis Lua scripts across API instances.
- Returns HTTP `429` with `Retry-After` and `X-RateLimit-*` headers, and fails closed with HTTP `503` if Redis is unavailable.
- Keys rider location updates by authenticated `actor.id` so one rider cannot exhaust another rider's quota.

### 4. Dead-Letter Queue (DLQ)
- Implemented in [app/worker.py](./app/worker.py) with a durable per-message Redis retry counter (`WORKER_MAX_RETRIES`, default `5`) that survives worker restarts.
- Uses an atomic Redis Lua script (`_MOVE_TO_DLQ_LUA`) to deduplicate via a 7-day marker, append safe metadata (`order_id`, `original_msg_id`, `attempts`, `error_type`, static `error_code`—never raw exception strings or payload fragments) to `DISPATCH_DLQ_STREAM`, `XACK` the primary message, and delete the retry counter in one step.
- Exposes `dispatch_dlq_length` on `GET /api/support/ops/metrics` with documented inspection and replay commands.

### 5. Optional Developer Portal
- Built with React 18, TypeScript, Vite, Tailwind CSS, and Scalar inside [portal/](./portal/) (see [portal/README.md](./portal/README.md)).
- Includes: **Overview** (separate `/health` and `/ready` probes), **API Reference** (lazy-loaded Scalar from live `/openapi.json`), **Playground** (OpenAPI explorer + POSIX-quoted redacted cURL export), **Live Tracking** (`fetch()` SSE viewer with `Retry-After` support and abort-on-logout), **Support Inspector**, **Admin Operations Dashboard**, and **Architecture & Guides**.
- **Optional bonus:** The backend operates completely independently without starting the portal. Access tokens are stored strictly in React memory (never `localStorage`, `sessionStorage`, cookies, or URL query parameters).

---

## System Architecture

```mermaid
flowchart LR
    subgraph Clients["Clients"]
        C["Customer"]
        R["Restaurant"]
        D["Rider"]
        A["Admin"]
    end

    subgraph Edge["Docker Network: edge"]
        P["Optional Developer Portal<br/>(React / Vite + Nginx :8080)"]
        API["FastAPI API Service<br/>(uvicorn app.main:app :8000)"]
    end

    subgraph Backend["Docker Network: backend (private)"]
        PG[("PostgreSQL 16<br/>(orders, riders, offers, outbox)")]
        RD[("Redis 7<br/>(GEO, Streams, DLQ, Pub/Sub, RL)")]
        W["Async Dispatch Worker<br/>(python -m app.worker)"]
    end

    C & R & D & A -->|"HTTP/HTTPS (external TLS)"| P
    C & R & D & A -.->|"Direct backend-only mode"| API
    P -->|"Same-origin proxy<br/>/api, /health, /ready, /docs"| API
    API --> PG
    API --> RD
    W -->|"Outbox publisher · Sweeper<br/>Bounded Queue + Worker Pool"| PG
    W -->|"XREADGROUP · XAUTOCLAIM<br/>Atomic DLQ · Heartbeat"| RD
```

> The optional Developer Portal connects **only** to the `edge` network and never has direct network access to PostgreSQL, Redis, or the worker.

---

## How the System Works

### Order Flow
1. Customer authenticates and obtains a JWT (`POST /api/auth/token`).
2. Customer submits `POST /api/orders` with an `Idempotency-Key` header.
3. Backend validates the payload, computes the SHA-256 fingerprint, persists the order in PostgreSQL, and stages a `status_update` outbox event.
4. Payment is verified via `POST /api/payments/webhook` using raw-body HMAC-SHA256 and exact `Decimal` matching.
5. Restaurant moves the order `PLACED → ACCEPTED → READY`.
6. Transitioning to `READY` stages a `dispatch_ready` event in `outbox_events` in the same DB transaction.
7. The worker publishes the outbox event to Redis Streams and consumes it via its bounded worker pool.
8. Nearest eligible online rider with available capacity receives a time-limited offer (or linked 2-order batch offer).
9. Rider accepts atomically (`POST /api/riders/{id}/offers/{offerId}/accept`).
10. Customer tracks live updates via authenticated SSE (`GET /api/orders/{id}/track`).
11. Rider picks up and delivers the order (`PICKED_UP → DELIVERED`), freeing rider capacity and triggering retry-cooldown resets in a separate short transaction.

### Dispatch Flow
- Progressive Redis `GEOSEARCH` discovers nearest candidates, expanding up to `DISPATCH_CANDIDATE_HARD_LIMIT` when nearest riders are full or offline.
- Candidate riders are locked in deterministic `Rider.id ASC` order in the PostgreSQL fallback path.
- Expired or declined offers release reservations immediately and requeue unassigned `READY` orders through the transactional outbox with exponential backoff.

### Reliable Event Flow

```mermaid
sequenceDiagram
    participant API as FastAPI API
    participant PG as PostgreSQL (outbox_events)
    participant Pub as Worker Outbox Publisher
    participant RS as Redis Streams
    participant Pool as Worker Fixed Pool
    participant DLQ as Redis DLQ Stream

    API->>PG: Commit state change + outbox row (1 txn)
    Pub->>PG: SELECT ... FOR UPDATE SKIP LOCKED
    Pub->>RS: XADD dispatch:orders
    Pub->>PG: Mark PUBLISHED (commit per event)
    RS->>Pool: XREADGROUP (bounded asyncio.Queue)
    alt Success
        Pool->>RS: XACK message + DEL retry key
    else Transient failure (attempts < max)
        Pool->>RS: INCR retry key (leave pending for XAUTOCLAIM)
    else Max retries reached
        Pool->>DLQ: Atomic Lua: dedup + XADD DLQ + XACK + DEL retry key
    end
```

---

## Technical Implementation Details

| Component | Implementation | Main Files |
| --- | --- | --- |
| API & Routing | FastAPI app factory, CORS guard, request IDs, `/health`, `/ready` | [app/main.py](./app/main.py), [app/routers/](./app/routers/) |
| Authentication | PBKDF2 password hashing, JWT issuance/verification, strict Bearer SSE auth | [app/security.py](./app/security.py), [app/services/auth.py](./app/services/auth.py) |
| Order Lifecycle | Idempotency fingerprints, state machine, batch detachment, customer redaction | [app/services/orders.py](./app/services/orders.py), [app/state_machine.py](./app/state_machine.py) |
| Dispatch | Progressive `GEOSEARCH`, DB fallback, capacity reservation, 2-order batching | [app/services/dispatch.py](./app/services/dispatch.py), [app/geo.py](./app/geo.py) |
| Transactional Outbox | `SKIP LOCKED` claims, per-event commit, abandoned-claim recovery | [app/services/outbox.py](./app/services/outbox.py) |
| Worker | Bounded `asyncio.Queue` + fixed pool, bounded `XAUTOCLAIM`, atomic Lua DLQ | [app/worker.py](./app/worker.py) |
| Payment Verification | Raw-body HMAC-SHA256, timestamp window, event idempotency, `Decimal` match | [app/services/payments.py](./app/services/payments.py), [app/routers/payments.py](./app/routers/payments.py) |
| Rider Location | Atomic Redis Lua `(ts, version)` monotonicity, DB-first commit, stale handling | [app/services/locations.py](./app/services/locations.py), [app/redis_client.py](./app/redis_client.py) |
| SSE Tracking | Pub/Sub subscribe before snapshot, DB session closed early, keepalives | [app/services/tracking.py](./app/services/tracking.py), [app/routers/orders.py](./app/routers/orders.py) |
| Surge | Cached demand-to-supply ratio, simulation-excluded priority scoring | [app/services/surge.py](./app/services/surge.py) |
| Rate Limiting | Atomic fixed-window Redis Lua, fail-closed `503`, trusted proxy CIDR check | [app/rate_limit.py](./app/rate_limit.py), [app/config.py](./app/config.py) |
| Support & Operations | Deterministic grounded tool-calling, SQL delay filter, stream/outbox/DLQ metrics | [app/services/support.py](./app/services/support.py), [app/routers/support.py](./app/routers/support.py) |
| Developer Portal | Optional React/Vite SPA, Nginx reverse proxy, POSIX-safe cURL, Node 24 tests | [portal/src/](./portal/src/), [portal/nginx.conf](./portal/nginx.conf), [portal/tests/](./portal/tests/) |

### Key Reliability & Security Decisions
- **Global lock ordering (`Orders → Riders → DispatchOffers`):** All multi-row transactions lock in sorted ascending ID order, and retry-cooldown resets run in a separate short transaction after commit to eliminate lock-order deadlocks.
- **Atomic batch assignment and cancellation:** Linked offers cannot be partially accepted; cancelling an accepted batch order detaches both orders cleanly while preserving the surviving sibling's assigned rider.
- **Customer-facing batch isolation:** `batch_id`, `batch_sequence`, `batch_route_stops`, and sibling IDs are redacted for `customer` and `restaurant` roles across REST responses, SSE events, and support timelines.
- **Bounded worker queue & fixed pool:** Replaces unbounded task spawning with an `asyncio.Queue` drained by `WORKER_MAX_CONCURRENCY` worker coroutines, pausing `XREADGROUP` when full so excess work stays safely in Redis Streams.
- **Atomic DLQ transition:** `_MOVE_TO_DLQ_LUA` prevents duplicate DLQ entries on crash between `XADD` and `XACK` and stores only safe error metadata (`error_type`, static `error_code`).
- **Trusted proxy handling:** `extract_client_ip()` trusts `X-Forwarded-For` only from IPs/CIDRs listed in `TRUSTED_PROXY_IPS` and walks right-to-left skipping trusted hops; Nginx overwrites `X-Forwarded-For` with `$remote_addr`.
- **Portal network isolation:** Docker Compose separates `edge` (`portal`, `api`) from `backend` (`api`, `worker`, `migrate`, `postgres`, `redis`).

---

## Technology Stack

| Layer | Technologies |
| --- | --- |
| **Backend** | Python 3.12+, FastAPI, SQLAlchemy 2 (async), Pydantic v2, Uvicorn, Alembic |
| **Data & Messaging** | PostgreSQL 16, Redis 7 (Streams, GEO, Pub/Sub, Lua) |
| **Frontend (Optional)** | React 18, TypeScript, Vite, Tailwind CSS, Scalar, Nginx |
| **Testing & DevOps** | pytest, `pytest-asyncio`, `fakeredis`, `aiosqlite`, Node.js 24 (`node:test`), Docker, Docker Compose, GitHub Actions |

---

## Project Structure

```text
.
├── .dockerignore
├── .env.example
├── .github/workflows/
│   ├── ci.yml                      # Backend CI (SQLite, PostgreSQL+Redis, fresh migrations)
│   └── portal-ci.yml               # Portal CI (Node 24, test, typecheck, build, audit, Docker)
├── .gitignore
├── Dockerfile
├── README.md
├── alembic.ini
├── alembic/versions/               # Migrations 0001 through 0005
├── app/
│   ├── config.py                   # Pydantic settings & production fail-fast validation
│   ├── db.py, errors.py, geo.py, main.py, models.py, rate_limit.py
│   ├── redis_client.py, schemas.py, security.py, state_machine.py, worker.py
│   ├── routers/                    # auth, eval, orders, payments, riders, support
│   └── services/                   # auth, dispatch, locations, orders, outbox, payments, support, surge, tracking
├── docker-compose.yml              # edge + backend networks, optional portal profile
├── portal/                         # Optional React + TypeScript + Vite Developer Portal
│   ├── Dockerfile                  # node:24-alpine builder + nginx-unprivileged (USER 101)
│   ├── nginx.conf                  # Same-origin proxy, unbuffered SSE, $remote_addr XFF
│   ├── package.json
│   ├── README.md
│   ├── src/
│   └── tests/                      # Node 24 native unit tests (cURL escaping & SSE parser)
├── pyproject.toml
├── requirements.txt
├── requirements-dev.txt
├── scripts/
│   ├── bootstrap_admin.py
│   └── simulate.py
└── tests/                          # Unit, contract, concurrency, and Phase 1–6 regression suites
```

---

## Installation and Local Setup

```bash
git clone https://github.com/SSSahil15/Tomato-Live.git
cd Tomato-Live

python3.12 -m venv .venv
source .venv/bin/activate

pip install -r requirements-dev.txt

cp .env.example .env
```

Review and configure `.env` before starting services (for local development the template defaults work out of the box; for `ENV=production`, strong secrets are strictly enforced).

---

## Environment Configuration

All variables are defined in [.env.example](./.env.example) and loaded by [app/config.py](./app/config.py).

| Variable | Required | Dev Default | Notes / Production Guidance |
| --- | --- | --- | --- |
| `APP_NAME` | No | `Tomato Live` | Service display name |
| `ENV` | No | `development` | Set to `production` to enforce startup security checks |
| `DEBUG` | No | `false` | Keep `false` in production |
| `LOG_LEVEL` | No | `INFO` | Standard Python log level |
| `PORT` | No | `8000` | API bind, Compose port mapping, healthcheck, and portal upstream port |
| `PORTAL_PORT` | No | `8080` | Host port for optional portal (`--profile portal`) |
| `EVAL_MODE` | No | `false` | Enables `POST /api/eval/actors`; **must be `false` in production** |
| `ALLOWED_ORIGINS` | No | `http://localhost:3000,http://localhost:8000,http://localhost:8080` | Comma-separated origins; never combine `*` with credentials |
| `POSTGRES_USER` | Yes (Compose) | `tomato` | Non-default user required in production |
| `POSTGRES_PASSWORD` | Yes (Compose) | `tomato` | Strong random password required in production |
| `POSTGRES_DB` | Yes (Compose) | `tomato` | PostgreSQL database name |
| `POSTGRES_BIND_HOST` | No | `127.0.0.1` | Host bind interface for PostgreSQL port `5432` |
| `DATABASE_URL` | Yes | `postgresql+asyncpg://tomato:tomato@localhost:5432/tomato` | Async PostgreSQL URL for API, worker, and Alembic |
| `REDIS_PASSWORD` | Yes (prod) | *(empty in dev)* | Enables `--requirepass` in Compose; required in production |
| `REDIS_BIND_HOST` | No | `127.0.0.1` | Host bind interface for Redis port `6379` |
| `REDIS_URL` | Yes | `redis://localhost:6379/0` | Redis connection URL |
| `REDIS_SOCKET_TIMEOUT_SECONDS` | No | `5.0` | Redis socket timeout |
| `REDIS_CONNECT_TIMEOUT_SECONDS` | No | `5.0` | Redis connect timeout |
| `REDIS_HEALTH_CHECK_INTERVAL_SECONDS` | No | `30` | Redis connection health-check interval |
| `JWT_SECRET` | Yes (prod) | *(placeholder in dev)* | Must be ≥ 32 random chars in production |
| `JWT_ALGORITHM` | No | `HS256` | JWT signing algorithm |
| `JWT_EXPIRE_MINUTES` | No | `1440` | Token lifetime in minutes (`> 0`) |
| `PAYMENT_WEBHOOK_SECRET` | Yes (prod) | `whsec_aiopen_r2_test` | Evaluation default; **rejected in production** (≥ 24 chars required) |
| `PAYMENT_WEBHOOK_TOLERANCE_SECONDS` | No | `300` | Max allowed webhook timestamp skew (`> 0`) |
| `TRUSTED_PROXY_IPS` | No | `127.0.0.1,172.16.0.0/12` | Exact IPs/CIDRs trusted for `X-Forwarded-For`; never `*` in production |
| `FORWARDED_ALLOW_IPS` | No | *(defaults to `TRUSTED_PROXY_IPS`)* | Passed to Uvicorn `--forwarded-allow-ips` |
| `DISPATCH_STREAM` | No | `dispatch:orders` | Primary Redis Stream name |
| `DISPATCH_DLQ_STREAM` | No | `dispatch:orders:dlq` | Dead-letter queue Redis Stream name |
| `DISPATCH_GROUP` | No | `dispatch-workers` | Redis consumer group name |
| `DISPATCH_CONSUMER` | No | *(auto)* | Unique per-worker consumer identity (`worker-<host>-<pid>`) |
| `DISPATCH_SEARCH_RADIUS_KM` | No | `5.0` | Radius for candidate rider search |
| `DISPATCH_MAX_CANDIDATES` | No | `20` | Initial Redis `GEOSEARCH` window |
| `DISPATCH_CANDIDATE_HARD_LIMIT` | No | `200` | Maximum expanded `GEOSEARCH` candidate window |
| `DISPATCH_OFFER_TTL_SECONDS` | No | `30` | Pending offer expiration window |
| `DISPATCH_RETRY_BASE_SECONDS` | No | `10` | Initial retry backoff cooldown |
| `DISPATCH_RETRY_MAX_SECONDS` | No | `120` | Maximum retry backoff cooldown (`>= base`) |
| `RIDER_OFFLINE_AFTER_SECONDS` | No | `60` | Silence threshold before rider is marked offline/stale (`> 0`) |
| `RIDER_DEFAULT_CAPACITY` | No | `2` | Default concurrent orders per rider |
| `RIDER_ASSUMED_SPEED_KMH` | No | `25.0` | Assumed speed used for ETA calculation |
| `PREP_BUFFER_MINUTES` | No | `5` | Preparation buffer added to pre-pickup ETA |
| `SSE_KEEPALIVE_SECONDS` | No | `15` | SSE keepalive comment interval (`> 0`) |
| `WORKER_SWEEP_INTERVAL_SECONDS` | No | `1.0` | Worker sweeper cadence |
| `WORKER_CLAIM_IDLE_MS` | No | `30000` | Idle time before `XAUTOCLAIM` reclaims pending messages |
| `WORKER_HEARTBEAT_TTL_SECONDS` | No | `30` | Redis TTL for worker heartbeat keys |
| `WORKER_MAX_CONCURRENCY` | No | `4` | Fixed worker pool size (`>= 1`) |
| `WORKER_MAX_RETRIES` | No | `5` | Attempts before atomic move to DLQ (`>= 1`) |
| `WORKER_QUEUE_MAXSIZE` | No | `0` | Bounded queue size (`0` = `max(WORKER_MAX_CONCURRENCY * 2, 1)`) |
| `WORKER_SHUTDOWN_TIMEOUT_SECONDS` | No | `15.0` | Graceful drain timeout on `SIGINT`/`SIGTERM` (`> 0`) |
| `DELAY_PAYMENT_GRACE_SECONDS` | No | `120` | Grace period before pending payment is delayed |
| `DELAY_ACCEPT_THRESHOLD_SECONDS` | No | `300` | Threshold for restaurant acceptance delay |
| `DELAY_READY_THRESHOLD_SECONDS` | No | `900` | Threshold for restaurant prep delay |
| `DELAY_DISPATCH_THRESHOLD_SECONDS` | No | `120` | Threshold for rider assignment delay |
| `DELAY_DELIVERY_THRESHOLD_SECONDS` | No | `1200` | Threshold for transit delay |
| `OUTBOX_BATCH_SIZE` | No | `50` | Max outbox rows claimed per publisher pass |
| `OUTBOX_MAX_ATTEMPTS` | No | `8` | Max publish attempts before marking `FAILED` |
| `OUTBOX_RETRY_BASE_SECONDS` | No | `5` | Initial outbox retry backoff |
| `OUTBOX_RETRY_MAX_SECONDS` | No | `120` | Maximum outbox retry backoff (`>= base`) |
| `OUTBOX_CLAIM_TIMEOUT_SECONDS` | No | `60` | Age after which stale `PROCESSING` outbox claims are recovered |
| `RATE_LIMIT_ENABLED` | No | `true` | Enable Redis-backed rate limiting |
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
| `LLM_PROVIDER` | No | `deterministic` | Set to `groq` with `LLM_API_KEY` for live Groq tool-calling AI; otherwise explicit deterministic fallback |
| `LLM_API_KEY` | No | *(empty)* | Groq API key (server-side only; never exposed to frontend) |
| `LLM_BASE_URL` | No | `https://api.groq.com/openai/v1` | OpenAI-compatible Chat Completions base URL |
| `LLM_MODEL` | No | `llama-3.3-70b-versatile` | Model used for dynamic tool-calling support responses |
| `LLM_TIMEOUT_SECONDS` | No | `20.0` | HTTP timeout for LLM provider requests |
| `LLM_MAX_TOOL_ROUNDS` | No | `4` | Max dynamic tool-calling rounds per turn (capped at `6`) |

**Production fail-fast checks (`ENV=production`):** Startup fails immediately if `EVAL_MODE=true`, `TRUSTED_PROXY_IPS` contains `*` or an invalid IP/CIDR, `DATABASE_URL` uses default/empty credentials, `REDIS_PASSWORD`/Redis URL password is missing or a placeholder, `JWT_SECRET` is weak/placeholder (`< 32` chars), or `PAYMENT_WEBHOOK_SECRET` is weak/placeholder (`< 24` chars). The worker skips JWT/webhook checks because it does not issue or verify tokens or webhooks.

---

## Running the Project

### Backend only (default)

```bash
docker compose up --build -d
docker compose ps
```

### Backend plus optional Developer Portal

```bash
docker compose --profile portal up --build -d

# Stop only the optional portal without touching backend services or volumes
docker compose --profile portal stop portal
```

### Service Endpoints

| Service / Endpoint | URL |
| --- | --- |
| API Base URL | `http://localhost:8000` |
| Swagger UI | `http://localhost:8000/docs` |
| ReDoc | `http://localhost:8000/redoc` |
| Liveness probe | `http://localhost:8000/health` |
| Readiness probe (`SELECT 1` + Redis `PING`) | `http://localhost:8000/ready` |
| Optional Developer Portal (when enabled) | `http://localhost:8080` |

### Manual Local Development (API & Worker)

With PostgreSQL and Redis running (`docker compose up -d postgres redis`) and migrations applied:

```bash
# Optional: bootstrap an admin account
ADMIN_EMAIL=<admin-email> ADMIN_PASSWORD=<strong-password-12+-chars> ADMIN_NAME="Ops Admin" \
  python -m scripts.bootstrap_admin

# Terminal 1: API
uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --proxy-headers --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-127.0.0.1}"

# Terminal 2: Async dispatch worker
python -m app.worker

# Terminal 3 (optional): Portal Vite dev server (Node.js 24)
cd portal && npm ci && npm run dev
```

---

## Database Migrations

Single linear Alembic migration chain:

1. `0001_initial_schema` — Core tables, constraints, and partial unique indexes
2. `0002_dispatch_retry_backoff` — `orders.dispatch_retry_count`, `orders.next_dispatch_retry_at`
3. `0003_dispatch_batches` — `batch_id`, `batch_sequence`
4. `0004_order_simulation_run_id` — `orders.simulation_run_id` for simulation batch isolation
5. `0005_security_outbox_location_hardening` — `riders.last_location_version`, `orders.idempotency_fingerprint`, `batch_route_stops`, `outbox_events`

```bash
alembic upgrade head
alembic current
```

---

## API Documentation

Interactive OpenAPI docs are served at `http://localhost:8000/docs` (ReDoc at `/redoc`, schema at `/openapi.json`).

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
| `POST` | `/api/orders/{order_id}/status` | Role-gated | Legal state transition and batch cancellation detachment |
| `GET` | `/api/orders/{order_id}/track` | JWT (`Authorization: Bearer` header only) | Authenticated SSE live tracking stream |
| `POST` | `/api/riders/{rider_id}/location` | `rider` / `admin` (rate limited by `actor.id`) | Record rider location ping |
| `GET` | `/api/riders/{rider_id}/offers` | `rider` / `admin` | Active pending offers for the rider |
| `POST` | `/api/riders/{rider_id}/offers/{offer_id}/accept` | `rider` / `admin` | Atomically accept offer or linked 2-order batch |
| `POST` | `/api/riders/{rider_id}/offers/{offer_id}/decline` | `rider` / `admin` | Decline offer or linked batch and requeue via outbox |
| `POST` | `/api/payments/webhook` | `X-Signature` HMAC (rate limited) | Process signed payment event idempotently |
| `POST` | `/api/support/ask` | Owner / Assigned / Admin (rate limited) | Deterministic grounded support answer and delay classification |
| `GET` | `/api/support/ops/delays` | `admin` | SQL-threshold-filtered delayed active orders |
| `GET` | `/api/support/ops/surge` | `admin` | Cached surge snapshot |
| `GET` | `/api/support/ops/metrics` | `admin` | Stream length/pending/lag/DLQ, Redis memory, outbox ages, workers, riders, `support_engine` |
| `POST` | `/api/eval/actors` | `EVAL_MODE=true` (non-prod only) | Seed evaluation actors |

---

## Testing and CI/CD

Test fixtures in [tests/conftest.py](./tests/conftest.py) validate `TEST_DATABASE_URL` and `TEST_REDIS_URL` before running destructive setup (`drop_all` / `flushdb`): they reject `ENV=production`, non-local hosts, protected database names (`postgres`, `tomato`, `production`, `prod`, `main`, `default`), and Redis DB `0`.

```bash
# 1. Python compilation check
python -m compileall -q app tests scripts alembic

# 2. SQLite + fakeredis suite (2 PostgreSQL-only row-lock tests skip cleanly)
pytest -v

# 3. PostgreSQL 16 + Redis 7 integration suite (dedicated test DB and Redis DB >= 1)
TEST_DATABASE_URL="postgresql+asyncpg://tomato:tomato@localhost:5432/tomato_test" \
TEST_REDIS_URL="redis://localhost:6379/1" \
pytest -v

# 4. Fresh migration verification
DATABASE_URL="postgresql+asyncpg://tomato:tomato@localhost:5432/tomato_migrations" alembic upgrade head
DATABASE_URL="postgresql+asyncpg://tomato:tomato@localhost:5432/tomato_migrations" alembic current

# 5. Portal unit tests, typecheck, and build (Node.js 24)
cd portal && npm test && npm run typecheck && npm run build
```

### GitHub Actions Workflows
- **Backend CI ([.github/workflows/ci.yml](./.github/workflows/ci.yml)):** Python 3.12 compilation, SQLite + `fakeredis` tests, PostgreSQL 16 + Redis 7 integration tests, and fresh database migration validation.
- **Portal CI ([.github/workflows/portal-ci.yml](./.github/workflows/portal-ci.yml)):** Path-filtered workflow on **Node.js 24** running `npm ci`, `npm test`, `npm run typecheck`, `npm run build`, `npm audit --audit-level=high`, and `docker build ./portal`.

> **Note:** `ruff`, `mypy`, and `pip-audit` are not currently configured in CI.

---

## Docker and Production Security

- **Compose profiles:** Backend-only (`docker compose up -d`) runs without the portal; add `--profile portal` to include Nginx and the React Developer Portal.
- **Network isolation:** `postgres`, `redis`, `migrate`, and `worker` attach solely to the private `backend` network. `portal` attaches solely to `edge`. Only `api` bridges both networks.
- **Non-root execution:** `api` and `worker` run as `appuser`; `portal` runs as `nginxinc/nginx-unprivileged` with explicit `USER 101`.
- **Redis authentication:** Set `REDIS_PASSWORD` in production so Compose starts Redis with `--requirepass` and authenticates the healthcheck, API, and worker identically.
- **Trusted proxy configuration:** Set `TRUSTED_PROXY_IPS` (and `FORWARDED_ALLOW_IPS`) strictly to your reverse-proxy/load-balancer IP or CIDR—never `*` in production.
- **External TLS termination:** Neither FastAPI nor portal Nginx terminates TLS; terminate HTTPS at an external load balancer or ingress proxy in production. If a load balancer sits in front of `portal`, configure Nginx `set_real_ip_from <lb-cidr>` and `real_ip_header X-Forwarded-For` so the true client IP is forwarded.
- **Exposure & persistence:** Local Compose binds PostgreSQL (`5432`) and Redis (`6379`) to `127.0.0.1` by default and persists data in named volumes (`postgres_data`, `redis_data`). Never expose database, Redis, or worker ports publicly in production.

### Dead-Letter Queue (DLQ) Inspection and Replay

```bash
# Inspect dead-lettered entries (read-only)
redis-cli XRANGE dispatch:orders:dlq - + COUNT 20

# After fixing the root cause, replay an order safely back to the primary stream
redis-cli XADD dispatch:orders '*' order_id "<ORDER_ID>" reason "DLQ_REPLAY"
```

---

## Simulation and Validation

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

[scripts/simulate.py](./scripts/simulate.py) validates burst correctness invariants (assignment completeness, zero double assignments, capacity enforcement, batch containment via `simulation_run_id`, and distinct `409` error codes).

> **Performance note:** The 200-order / 100-rider simulation is a burst and correctness test. **Sustained 50,000 orders/day capacity is a target and has not been benchmarked.**

---

## Current Limitations and Future Improvements

### Current Limitations
- Sustained 50,000 orders/day throughput has not yet been benchmarked.
- Route batching uses straight-line Haversine distance rather than road-network routing.
- Surge scoring is computed globally across non-simulation orders rather than partitioned by geographic zone.
- `ruff`, `mypy`, and `pip-audit` are not integrated into CI.
- HTTPS/TLS termination is handled externally rather than inside the application containers.

### Future Improvements
- Add `ruff`, `mypy`, `pip-audit`, and Trivy checks to GitHub Actions.
- Run sustained peak-load benchmarks with documented hardware, traffic profiles, and p95/p99 latency targets.
- Partition surge scoring geographically (for example, by geohash or city zone).
- Integrate road-network distance/ETA routing for batching and live delivery estimates.
- Support optional external LLM synthesis behind strict grounded tool-call validation if needed.
