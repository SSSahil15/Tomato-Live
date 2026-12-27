# Tomato Live Developer Portal

Optional React + TypeScript + Vite developer portal (built on top of the FastAPI backend).

## Docker Compose Usage

The `portal` service uses the Compose profile `portal`, so existing backend-only commands continue to work unchanged.

```bash
# 1. Start backend only (postgres, redis, migrate, api, worker)
docker compose up -d

# 2. Start portal (builds production unprivileged Nginx image; waits for api healthy)
docker compose --profile portal up --build -d portal

# 3. Start full stack (backend + portal)
docker compose --profile portal up --build -d

# 4. Stop only the portal (leaves backend and volumes running)
docker compose --profile portal stop portal
```

## Ports

| Service | Host Port (default) | Container Port | Notes |
| --- | --- | --- | --- |
| `api` | `${PORT:-8000}` | `${PORT:-8000}` | FastAPI (`/health`, `/ready`, `/docs`, `/redoc`, `/openapi.json`) |
| `portal` | `${PORTAL_PORT:-8080}` | `8080` | Unprivileged Nginx (`uid=101`), liveness at `/portal-health` |
| `postgres` | `127.0.0.1:5432` | `5432` | Internal/local dev only |
| `redis` | `127.0.0.1:6379` | `6379` | Internal/local dev only |

## Local Development (Vite Proxy)

```bash
cd portal
npm ci
npm run dev
```

Vite serves the portal on `http://localhost:5173` and proxies `/api`, `/health`, `/ready`, `/openapi.json`, `/docs`, and `/redoc` to `VITE_API_PROXY_TARGET` (default `http://localhost:8000`).

## Production Reverse Proxy

`portal/nginx.conf` serves the SPA and proxies backend paths same-origin to `http://api:8000` (using Docker's embedded DNS resolver `127.0.0.11`):

- `/api/orders/{id}/track` — unbuffered SSE streaming (`proxy_buffering off`, `proxy_cache off`, `gzip off`, `proxy_read_timeout 3600s`, `Authorization` forwarded)
- `/api/*` — REST API with `Authorization` header and full path/query preservation
- `/health`, `/ready`, `/openapi.json`, `/docs`, `/redoc` — backend probes and OpenAPI docs
- `/portal-health` — container-only liveness check
- All other routes — React SPA fallback to `/index.html`
