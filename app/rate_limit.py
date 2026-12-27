"""Distributed Redis-backed rate limiting using atomic Lua scripts.

Fails closed (HTTP 503) if Redis is unavailable so outages never silently
disable rate limiting. Client IP extraction only trusts ``X-Forwarded-For``
when the direct peer IP is listed in ``TRUSTED_PROXY_IPS``.
"""
from dataclasses import dataclass
import logging
import math
import time

from fastapi import Request
from redis.asyncio import Redis
from redis.exceptions import ResponseError

from app.config import get_settings
from app.errors import AppError

logger = logging.getLogger("tomato.ratelimit")

# Atomic fixed-window counter with millisecond TTL.
# KEYS[1] = rate limit key
# ARGV[1] = window duration in milliseconds
# Returns: {current_count, remaining_ttl_ms}
_RATE_LIMIT_LUA = """
local current = redis.call('INCR', KEYS[1])
if current == 1 then
    redis.call('PEXPIRE', KEYS[1], ARGV[1])
end
local ttl = redis.call('PTTL', KEYS[1])
if ttl < 0 then
    redis.call('PEXPIRE', KEYS[1], ARGV[1])
    ttl = tonumber(ARGV[1])
end
return {current, ttl}
"""


@dataclass(frozen=True)
class RateLimitResult:
    allowed: bool
    limit: int
    remaining: int
    retry_after_seconds: int
    reset_at_unix: int


def extract_client_ip(request: Request) -> str:
    """Safely determine client IP, trusting forwarded headers only from configured proxies.

    Walks ``X-Forwarded-For`` right-to-left and returns the first IP that is not itself a
    configured trusted proxy. This prevents spoofing via client-supplied leftmost entries
    when behind a trusted reverse proxy chain.
    """
    settings = get_settings()
    peer_ip = request.client.host if request.client and request.client.host else "unknown"
    if not settings.is_trusted_proxy_ip(peer_ip):
        return peer_ip

    xff = request.headers.get("X-Forwarded-For")
    if xff:
        hops = [part.strip() for part in xff.split(",") if part.strip()]
        for hop in reversed(hops):
            if not settings.is_trusted_proxy_ip(hop):
                return hop
        if hops:
            return hops[0]

    x_real_ip = (request.headers.get("X-Real-IP") or "").strip()
    if x_real_ip:
        return x_real_ip
    return peer_ip


async def _atomic_increment_window(redis: Redis, key: str, window_ms: int) -> tuple[int, int]:
    try:
        count, ttl_ms = await redis.eval(_RATE_LIMIT_LUA, 1, key, window_ms)
        return int(count), int(ttl_ms)
    except ResponseError as exc:
        # Handle fakeredis environments without Lua (lupa) installed.
        # Real Redis 7 always supports EVAL natively.
        msg = str(exc).lower()
        if "unknown command" in msg or "lua" in msg or "lupa" in msg:
            pipe = redis.pipeline(transaction=True)
            pipe.incr(key)
            pipe.pttl(key)
            count, ttl_ms = await pipe.execute()
            count = int(count)
            ttl_ms = int(ttl_ms)
            if count == 1 or ttl_ms < 0:
                await redis.pexpire(key, window_ms)
                ttl_ms = window_ms
            return count, ttl_ms
        raise


async def check_rate_limit(
    redis: Redis,
    scope: str,
    identifier: str,
    limit: int,
    window_seconds: int,
) -> RateLimitResult:
    """Evaluate a distributed rate limit bucket in Redis.

    Raises AppError(503) if Redis cannot be reached (fail-closed).
    """
    window_ms = max(1000, int(window_seconds) * 1000)
    key = f"rl:{scope}:{identifier}"
    now = time.time()

    try:
        count, ttl_ms = await _atomic_increment_window(redis, key, window_ms)
    except Exception as exc:
        logger.error("Rate limiter Redis failure for scope=%s: %s", scope, exc)
        raise AppError(
            status_code=503,
            code="RATE_LIMITER_UNAVAILABLE",
            message="Rate limiting service is temporarily unavailable",
        ) from exc

    retry_after = max(1, int(math.ceil(ttl_ms / 1000.0)))
    reset_at = int(now + retry_after)
    allowed = count <= limit
    remaining = max(0, limit - count)
    return RateLimitResult(
        allowed=allowed,
        limit=limit,
        remaining=remaining,
        retry_after_seconds=retry_after,
        reset_at_unix=reset_at,
    )


async def enforce_rate_limit(
    redis: Redis,
    scope: str,
    identifier: str,
    limit: int,
    window_seconds: int,
) -> None:
    """Enforce rate limit if enabled; raise HTTP 429 with Retry-After headers when exceeded."""
    settings = get_settings()
    if not settings.rate_limit_enabled:
        return

    res = await check_rate_limit(
        redis=redis,
        scope=scope,
        identifier=identifier,
        limit=limit,
        window_seconds=window_seconds,
    )
    if not res.allowed:
        raise AppError(
            status_code=429,
            code="RATE_LIMITED",
            message="Too many requests. Please retry after the cooldown window.",
            details={
                "scope": scope,
                "limit": res.limit,
                "window_seconds": window_seconds,
                "retry_after_seconds": res.retry_after_seconds,
            },
            headers={
                "Retry-After": str(res.retry_after_seconds),
                "X-RateLimit-Limit": str(res.limit),
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(res.reset_at_unix),
            },
        )
