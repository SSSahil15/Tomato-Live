# Tomato Live — Order Dispatch & Live Tracking Backend

Production-style modular monolith backend for high-frequency food order dispatch and live rider tracking.

Built with **Python 3.12**, **FastAPI**, **PostgreSQL**, **SQLAlchemy 2 (async)**, **Alembic**, **Redis (GEO, Streams, Pub/Sub)**, **JWT**, **Pydantic v2**, and **Server-Sent Events (SSE)**.

---

## Architecture

```
                         ┌──────────────────────────────┐
  Clients / Riders ─────►│   FastAPI API Process        │
  Payment Webhooks ─────►│   (app.main:app)             │
  SSE Subscribers  ◄─────│   • Auth / RBAC (JWT)        │
                         │   • Orders & State Machine   │
                         │   • Webhook HMAC Verification│
                         │   • Location Ping Ingestion  │
                         │   • AI Support (Tool Calls)  │
                         └───┬──────────────────────┬───┘
                             │                      │
                    SQL / Tx │                      │ XADD / GEOADD / PUBLISH
                             ▼                      ▼
                  ┌──────────────────┐   ┌───────────────────────┐
                  │   PostgreSQL 16  │   │       Redis 7         │
                  │  • Orders        │   │  • GEO: riders:geo    │
                  │  • Riders        │   │  • Stream:            │
                  │  • Offers (UQ)   │   │    dispatch:orders    │
                  │  • PaymentEvents │   │  • Pub/Sub:           │
                  │  • OrderEvents   │   │    orders:track:{id}  │
                  └────────┬─────────┘   └──────────┬────────────┘
                           │                        │
                  Row Locks│                        │ XREADGROUP / GEOSEARCH
                           ▼                        ▼
                         ┌──────────────────────────────┐
                         │ Async Dispatch Worker Process│
                         │ (python -m app.worker)       │
                         │  • Consumes dispatch stream  │
                         │  • Finds nearest online rider│
                         │  • Creates 30s offers        │
                         │  • Sweeps expired offers     │
                         │  • Marks silent riders (>60s)│
                         └──────────────────────────────┘
```

**Core design rule:** Dispatch never executes synchronously inside an HTTP request. Transitioning an order to `READY` publishes a job to Redis Stream `dispatch:orders`, which the standalone worker process consumes asynchronously.

---

## Quick Start (Docker Compose)

```bash
cp .env.example .env
docker compose up --build
```

Services started:
- **postgres**: PostgreSQL 16 on `localhost:5432`
- **redis**: Redis 7 on `localhost:6379`
- **migrate**: Runs `alembic upgrade head`
- **api**: FastAPI server on `http://localhost:8000` (OpenAPI docs at `http://localhost:8000/docs`)
- **worker**: Standalone async dispatch worker (`python -m app.worker`)

---

## Exact Commands to Start API & Worker Manually

```bash
# 1. Start PostgreSQL and Redis (or use docker compose up -d postgres redis)
alembic upgrade head

# 2. Start API server
uvicorn app.main:app --host 0.0.0.0 --port 8000

# 3. Start async dispatch worker (separate terminal)
python -m app.worker
```

---

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `DATABASE_URL` | `postgresql+asyncpg://tomato:tomato@localhost:5432/tomato` | Async SQLAlchemy connection string |
| `DATABASE_SYNC_URL` | `postgresql://tomato:tomato@localhost:5432/tomato` | Sync URL used by Alembic |
| `REDIS_URL` | `redis://localhost:6379/0` | Redis connection URL |
| `JWT_SECRET` | *(change in prod)* | HMAC secret for JWT tokens |
| `EVAL_MODE` | `false` (`true` in `.env.example`) | Enables `POST /api/eval/actors` |
| `PAYMENT_WEBHOOK_SECRET` | `whsec_aiopen_r2_test` | Secret for HMAC-SHA256 webhook verification |
| `PAYMENT_WEBHOOK_TOLERANCE_SECONDS` | `300` | Max allowed clock skew / replay window |
| `DISPATCH_SEARCH_RADIUS_KM` | `5.0` | Radius for nearest-rider GEO search |
| `DISPATCH_OFFER_TTL_SECONDS` | `30` | Rider offer expiry window |
| `RIDER_OFFLINE_AFTER_SECONDS` | `60` | Silence duration before rider goes offline |
| `RIDER_ASSUMED_SPEED_KMH` | `25.0` | Assumed speed for ETA calculations |

---

## Order State Machine & Cancellation Rules

```
PLACED ──(payment SUCCEEDED, restaurant/admin)──► ACCEPTED
ACCEPTED ──(restaurant/admin, enqueues dispatch)──► READY
READY ──(assigned rider/admin)──► PICKED_UP
PICKED_UP ──(assigned rider/admin, frees rider load)──► DELIVERED
```

**Cancellation rules:**
- `PLACED → CANCELLED`: customer (owner), restaurant (owner), or admin.
- `ACCEPTED → CANCELLED`: restaurant (owner) or admin.
- `READY → CANCELLED`: restaurant (owner) or admin. Supersedes pending offers and releases rider capacity if already assigned.
- `PICKED_UP`, `DELIVERED`, `CANCELLED` → cannot transition to `CANCELLED` (`409 Conflict`).

---

## API Endpoints & Test Hooks

| Method | Path | Auth | Notes |
| --- | --- | --- | --- |
| `GET` | `/health` | Public | Health check |
| `GET` | `/docs` | Public | Swagger / OpenAPI UI |
| `POST` | `/api/auth/register` | Public | Register `customer`, `restaurant`, `rider`, or `admin` |
| `POST` | `/api/auth/token` | Public | Login and receive JWT |
| `GET` | `/api/auth/me` | JWT | Current actor info |
| `POST` | `/api/orders` | `customer`/`admin` | Requires `Idempotency-Key` header |
| `GET` | `/api/orders/{id}` | Owner/Assigned/Admin | Returns `id`, `status`, `total`, `eta_seconds`, `rider_location` |
| `POST` | `/api/orders/{id}/status` | Role-gated | Enforces legal state transitions |
| `GET` | `/api/orders/{id}/track` | JWT (Header or `?token=`) | SSE live tracking stream |
| `POST` | `/api/riders/{id}/location` | `rider`/`admin` | Writes Redis GEO + `last_seen`, notifies SSE subscribers |
| `GET` | `/api/riders/{id}/offers` | `rider`/`admin` | Returns `{"offers": [{"offer_id", "order_id", ...}]}` |
| `POST` | `/api/riders/{id}/offers/{offerId}/accept` | `rider`/`admin` | Atomic locked accept; returns `409` on expiry/race/capacity |
| `POST` | `/api/riders/{id}/offers/{offerId}/decline` | `rider`/`admin` | Declines offer and re-enqueues order |
| `POST` | `/api/payments/webhook` | `X-Signature` HMAC | Raw-body verification + idempotent `event_id` |
| `POST` | `/api/support/ask` | Owner/Assigned/Admin | Grounded deterministic tool-calling support & delay classification |
| `GET` | `/api/support/ops/delays` | `admin` | Ops view of currently delayed orders and classified reasons |
| `POST` | `/api/eval/actors` | `EVAL_MODE=true` | Seeds riders, restaurants, customers near `{lat, lng}` |

### Consistent Error Format

Every error (including validation errors, auth failures, and conflicts) returns:

```json
{
  "error": {
    "code": "OFFER_EXPIRED",
    "message": "Offer has expired and can no longer be accepted",
    "details": {}
  }
}
```

### Payment Webhook Signing

Header format:
```
X-Signature: t=<unix_seconds>,v1=<hex HMAC-SHA256(secret, "<t>.<raw_body>")>
```
Verified against the **exact raw request bytes** (`await request.body()`) using `hmac.compare_digest`. Re-serialized JSON is never trusted.

### SSE Tracking Usage

```bash
curl -N -H "Authorization: Bearer <TOKEN>" \
  http://localhost:8000/api/orders/<ORDER_ID>/track
```

Browser `EventSource` clients can pass `?token=<JWT>` as a query parameter. Events emitted:
- `snapshot`: immediate order state, rider location, and ETA
- `status_update`: order lifecycle transitions
- `rider_assigned`: rider assignment notification
- `location_update`: live rider coordinates with recalculated `eta_seconds`
- `payment_update`: payment status confirmation

---

## Walkthrough Explanations

### 1. How double assignment is prevented
Two independent layers enforce the invariant:
1. **Application/Transaction locking**: `accept_offer` acquires PostgreSQL row-level locks (`SELECT ... FOR UPDATE`) in a strict global order (`Order -> Rider -> DispatchOffer`) to prevent deadlocks. Inside the transaction it verifies `order.assigned_rider_id IS NULL`, `offer.status == 'PENDING'`, `offer.expires_at > now()`, and `rider.active_load < rider.capacity`, then assigns the order, increments `active_load`, and marks all competing offers `SUPERSEDED`.
2. **Database constraints**:
   - Partial unique index `uq_dispatch_offers_one_accepted_per_order` on `dispatch_offers (order_id) WHERE status = 'ACCEPTED'`.
   - `CHECK (active_load >= 0 AND active_load <= capacity)` on `riders`.

### 2. What happens when a rider accepts after the 30-second timeout
Inside the locked transaction, `accept_offer` checks `offer.expires_at <= now()`. Even if the background sweeper has not yet swept the row, the late accept is immediately rejected with `409 Conflict` (`OFFER_EXPIRED`), the offer row is marked `EXPIRED`, the assignment is NOT modified, and the order is re-enqueued to `dispatch:orders` for the next eligible rider.

### 3. How rider location writes scale
- High-frequency pings (every 5s per rider) write straight to **Redis GEO** (`riders:geo`), a per-rider `last_seen` key, and a metadata hash via a single non-transactional pipeline.
- Nearest-rider lookup is an `O(log(N) + M)` `GEOSEARCH` in memory.
- Live tracking fans out through **Redis Pub/Sub** only to subscribers currently watching the rider's active orders.
- Riders silent for more than 60 seconds are evicted from `riders:geo` and marked offline.

---

## Bonus Features

### 1. Distributed Redis-Backed Rate Limiting (`app/rate_limit.py`)
- Uses an atomic Redis Lua script (`INCR` + `PEXPIRE` + `PTTL`) across API replicas.
- Returns `429 Too Many Requests` with the standard `error` JSON envelope plus `Retry-After`, `X-RateLimit-Limit`, `X-RateLimit-Remaining`, and `X-RateLimit-Reset` headers.
- Fails closed (`503 RATE_LIMITER_UNAVAILABLE`) if Redis is unreachable.
- Only reads `X-Forwarded-For` when the direct peer IP is in `TRUSTED_PROXY_IPS`.
- Protects `POST /api/auth/token`, `POST /api/orders`, `POST /api/riders/{id}/location`, `POST /api/support/ask`, and `POST /api/payments/webhook` (generous default so legitimate webhook retries succeed).

### 2. Surge-Aware Assignment (`app/services/surge.py`)
- Calculates a cached demand-to-supply snapshot (`READY` unassigned orders within `SURGE_DEMAND_WINDOW_SECONDS` vs. available online riders).
- Activates surge mode when `ready_unassigned_orders >= SURGE_MIN_READY_ORDERS` and `demand_supply_ratio >= SURGE_RATIO_THRESHOLD`.
- **Priority only** (never alters customer order totals or pricing): during normal demand, selects strictly the nearest eligible rider; during surge, adds a bounded utilization penalty `SURGE_DISTANCE_PENALTY_KM * (reserved_load / capacity) * (surge_multiplier - 1.0)` to spread load across nearby free riders.
- Exposed to ops at `GET /api/support/ops/surge` (admin-only) and logged when surge activates or deactivates.

### 3. Two-Order Route Batching (`app/geo.py`, `app/services/dispatch.py`)
- Controlled by `BATCHING_ENABLED` (default `true`).
- Evaluates **all 4 valid pickup-before-dropoff permutations** for two `READY` unassigned orders (`A_pick->B_pick->A_drop->B_drop`, `A_pick->B_pick->B_drop->A_drop`, `B_pick->A_pick->A_drop->B_drop`, `B_pick->A_pick->B_drop->A_drop`).
- Compatible only when pickup distance `<= BATCH_MAX_PICKUP_DISTANCE_KM` and max per-order detour `<= BATCH_MAX_DELIVERY_DETOUR_KM`.
- Atomically reserves and assigns **both** orders in a single PostgreSQL transaction (sorted order lock order → rider lock → sorted offer lock order). If either order is cancelled, expired, or assigned concurrently, the entire batch fails/rolls back with **zero partial assignments**.
- Declining or expiring either offer in a batch releases both reserved slots and re-enqueues both orders.

---

## Testing & Simulator

```bash
# Run unit, API contract, and concurrency tests
pytest -v

# Run load simulator (200 orders, 100 moving riders)
python scripts/simulate.py --base-url http://localhost:8000 --riders 100 --orders 200
```
