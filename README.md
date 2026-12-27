# Tomato Live — Order Dispatch & Live Tracking Backend

Modular monolith backend for food order dispatch and live rider tracking.

Built with **Python 3.12**, **FastAPI**, **PostgreSQL 16**, **SQLAlchemy 2 (async)**, **Alembic**, **Redis 7 (GEO, Streams, Pub/Sub)**, **JWT**, **Pydantic v2**, and **Server-Sent Events (SSE)**.

---

## Architecture

- **API process (`uvicorn app.main:app`)**: JWT auth & RBAC, idempotent order creation (with SHA-256 request fingerprinting), payment webhook verification (raw-body HMAC-SHA256 + strict `Decimal` amount matching), high-frequency rider location ingestion (Redis GEO + monotonic out-of-order protection), SSE live tracking (subscribes before snapshot, closes DB session before streaming), Redis-backed rate limiting, grounded deterministic support API, and admin ops endpoints.
- **Transactional Outbox (`app/services/outbox.py`)**: Durable business events (order creation, payment updates, `READY` dispatch stream jobs, status updates, cancellation re-dispatch) are staged in `outbox_events` in the same PostgreSQL transaction and published by the worker with per-event commits, bounded exponential backoff, and abandoned-claim recovery.
- **Async Dispatch Worker (`python -m app.worker`)**: Consumes `dispatch:orders` with bounded concurrency (`WORKER_MAX_CONCURRENCY`), recovers abandoned pending messages via `XAUTOCLAIM`, publishes pending outbox rows, sweeps expired offers in global lock order (`Orders → Riders → DispatchOffers`), evicts riders silent >60s, and emits periodic heartbeats.

**Global lock order:** `Orders (sorted ID) → Riders (sorted ID) → DispatchOffers (sorted ID)`.

---

## Quick Start (Docker Compose)

```bash
cp .env.example .env
docker compose up --build -d
```

Services:
- **postgres**: PostgreSQL 16 (bound to `127.0.0.1:5432`)
- **redis**: Redis 7 with AOF and `--maxmemory 256mb --maxmemory-policy noeviction` (bound to `127.0.0.1:6379`)
- **migrate**: Runs `alembic upgrade head` (migrations `0001`–`0005`)
- **api**: FastAPI server on `http://localhost:${PORT:-8000}` (`/docs`, `/health`, `/ready`)
- **worker**: Standalone async dispatch worker (`python -m app.worker`)

---

## Manual Startup & Admin Bootstrap

```bash
# 1. Apply migrations (single linear head: 0005_security_outbox_hardening)
alembic upgrade head

# 2. Bootstrap an administrator account (public registration rejects 'admin')
ADMIN_EMAIL=<admin-email> ADMIN_PASSWORD=<strong-12+-char-password> ADMIN_NAME="Ops Admin" \
  python -m scripts.bootstrap_admin

# 3. Start API server
uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips ${FORWARDED_ALLOW_IPS:-127.0.0.1}

# 4. Start async dispatch worker (separate terminal)
python -m app.worker
```

---

## Environment Variables

Key settings (see [.env.example](file:///Users/sssa15/Downloads/Tomato/.env.example) for the complete list):

| Variable | Default | Description |
| --- | --- | --- |
| `ENV` | `development` | Set to `production` to enforce fail-fast security checks |
| `PORT` | `8000` | HTTP bind and compose exposed port |
| `EVAL_MODE` | `false` | Enables `POST /api/eval/actors` (forbidden when `ENV=production`) |
| `DATABASE_URL` | `postgresql+asyncpg://tomato:tomato@localhost:5432/tomato` | Async SQLAlchemy + Alembic URL |
| `REDIS_URL` | `redis://localhost:6379/0` | Redis connection URL |
| `JWT_SECRET` | *(placeholder in dev)* | Must be random >=32 chars when `ENV=production` |
| `PAYMENT_WEBHOOK_SECRET` | `whsec_aiopen_r2_test` | Eval default; rejected in `ENV=production` (must be >=24 chars) |
| `ALLOWED_ORIGINS` | `http://localhost:3000,http://localhost:8000` | Comma-separated CORS origins |
| `TRUSTED_PROXY_IPS` | `127.0.0.1` | Trusted peers allowed to supply `X-Forwarded-For` |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Trusted proxy IPs for Uvicorn `--proxy-headers` |
| `DISPATCH_MAX_CANDIDATES` | `20` | Initial Redis `GEOSEARCH` window (expands up to `DISPATCH_CANDIDATE_HARD_LIMIT=200`) |
| `WORKER_MAX_CONCURRENCY` | `4` | Max concurrent stream dispatch tasks per worker |
| `RATE_LIMIT_ENABLED` | `true` | Distributed Redis-backed rate limiting (fails closed with `503`) |
| `SURGE_ENABLED` | `true` | Priority-only surge scoring (never changes customer pricing) |
| `BATCHING_ENABLED` | `true` | Genuine two-order Haversine route batching |

---

## API Endpoints

| Method | Path | Auth | Notes |
| --- | --- | --- | --- |
| `GET` | `/health` | Public | Lightweight liveness probe |
| `GET` | `/ready` | Public | Dependency probe (`SELECT 1` + Redis `PING`, `503` on failure) |
| `GET` | `/docs` | Public | OpenAPI / Swagger UI |
| `POST` | `/api/auth/register` | Public (rate limited) | Allows `customer`, `restaurant`, `rider` only (`admin` rejected) |
| `POST` | `/api/auth/token` | Public (rate limited) | JWT login |
| `GET` | `/api/auth/me` | JWT | Current actor |
| `POST` | `/api/orders` | `customer`/`admin` (rate limited) | Requires `Idempotency-Key`; payload mismatch returns `409` |
| `GET` | `/api/orders/{id}` | Owner/Assigned/Admin | Returns `id`, `status`, `total`, `eta_seconds`, `rider_location` (`is_stale`, `location_source`) |
| `POST` | `/api/orders/{id}/status` | Role-gated | Legal state machine + atomic batch cancellation |
| `GET` | `/api/orders/{id}/track` | JWT (Header or `?token=`) | SSE stream (subscribes before snapshot, no held DB session) |
| `POST` | `/api/riders/{id}/location` | `rider`/`admin` (rate limited by `actor.id`) | Writes Redis GEO + monotonic version/timestamp ordering |
| `GET` | `/api/riders/{id}/offers` | `rider`/`admin` | Returns `{"offers": [{"offer_id", "order_id", "batch_id", "batch_route_stops", ...}]}` |
| `POST` | `/api/riders/{id}/offers/{offerId}/accept` | `rider`/`admin` | Atomic locked accept (single or 2-order batch) |
| `POST` | `/api/riders/{id}/offers/{offerId}/decline` | `rider`/`admin` | Declines offer or linked batch, releasing reserved slots |
| `POST` | `/api/payments/webhook` | `X-Signature` HMAC (rate limited) | Raw-body HMAC-SHA256, mandatory positive `Decimal` amount |
| `POST` | `/api/support/ask` | Owner/Assigned/Admin (rate limited) | Grounded tool-calling support & delay classification |
| `GET` | `/api/support/ops/delays` | `admin` | Bulk-loaded delayed orders list (no N+1) |
| `GET` | `/api/support/ops/surge` | `admin` | Cached surge demand snapshot |
| `GET` | `/api/support/ops/metrics` | `admin` | Queue lag, Redis memory, outbox counts/age, worker heartbeats, rider freshness |
| `POST` | `/api/eval/actors` | `EVAL_MODE=true` (non-prod only) | Test actor seeding hook |

---

## Testing & Safety Guards

Test fixtures in [tests/conftest.py](file:///Users/sssa15/Downloads/Tomato/tests/conftest.py) validate `TEST_DATABASE_URL` and `TEST_REDIS_URL` before running any destructive setup (`drop_all` / `flushdb`):
- Rejects `ENV=production`, non-local hosts, protected DB names (`postgres`, `tomato`, `production`, `prod`, `main`, `default`), and Redis DB `0`.

```bash
# 1. SQLite + fakeredis suite (PostgreSQL-only row-lock test skips cleanly)
.venv/bin/pytest -v

# 2. PostgreSQL 16 + Redis 7 integration suite (dedicated test DB & Redis DB >= 1)
TEST_DATABASE_URL="postgresql+asyncpg://tomato:tomato@localhost:5432/tomato_test" \
TEST_REDIS_URL="redis://localhost:6379/1" \
.venv/bin/pytest -v

# 3. 200-order / 100-rider burst simulation (requires EVAL_MODE=true in non-prod)
.venv/bin/python scripts/simulate.py --base-url http://localhost:8000 --riders 100 --orders 200 --capacity 3 --restaurants 10 --wait-seconds 60
```

---

## Migration Sequence

1. `0001_initial_schema` — Core tables, checks, and partial unique indexes
2. `0002_dispatch_retry_backoff` — `orders.dispatch_retry_count`, `orders.next_dispatch_retry_at`
3. `0003_dispatch_batches` — `batch_id`, `batch_sequence`
4. `0004_order_simulation_run_id` — `orders.simulation_run_id` (batch isolation)
5. `0005_security_outbox_hardening` — `riders.last_location_version`, `orders.idempotency_fingerprint`, `batch_route_stops`, `outbox_events`

---

## Known Limitations
- The 200-order / 100-rider simulation validates **correctness, batching, concurrency invariants, and burst handling**, **not** sustained 50,000 orders/day production capacity.
- Route batching uses straight-line Haversine distance as a fast heuristic, not turn-by-turn road routing.
- Surge scoring is currently global across non-simulation orders rather than partitioned by geohash/zone.
