import asyncio
import json
import time
from typing import Any
from urllib.parse import urlparse

from redis.asyncio import Redis

from app.config import get_settings

RIDER_GEO_KEY = "riders:geo"
RIDER_LAST_SEEN_PREFIX = "riders:last_seen:"
RIDER_META_PREFIX = "riders:meta:"
ORDER_CHANNEL_PREFIX = "orders:track:"

WORKER_HEARTBEAT_PREFIX = "workers:heartbeat:"

_redis_client: Redis | None = None
_fakeredis_loc_lock: asyncio.Lock | None = None


def _get_fakeredis_loc_lock() -> asyncio.Lock:
    global _fakeredis_loc_lock
    if _fakeredis_loc_lock is None:
        _fakeredis_loc_lock = asyncio.Lock()
    return _fakeredis_loc_lock


def _build_redis_client(url: str) -> Redis:
    settings = get_settings()
    kwargs: dict[str, Any] = {
        "decode_responses": True,
        "socket_timeout": settings.redis_socket_timeout_seconds,
        "socket_connect_timeout": settings.redis_connect_timeout_seconds,
        "health_check_interval": settings.redis_health_check_interval_seconds,
        "retry_on_timeout": True,
    }
    parsed = urlparse(url)
    if not parsed.password and settings.redis_password:
        kwargs["password"] = settings.redis_password
    return Redis.from_url(url, **kwargs)


async def init_redis(url: str | None = None) -> Redis:
    global _redis_client
    redis_url = url or get_settings().redis_url
    _redis_client = _build_redis_client(redis_url)
    return _redis_client


def set_redis_client(client: Redis | None) -> None:
    global _redis_client
    _redis_client = client


def get_redis() -> Redis:
    global _redis_client
    if _redis_client is None:
        _redis_client = _build_redis_client(get_settings().redis_url)
    return _redis_client


async def close_redis() -> None:
    global _redis_client
    if _redis_client is not None:
        await _redis_client.aclose()
        _redis_client = None


def rider_last_seen_key(rider_id: str) -> str:
    return f"{RIDER_LAST_SEEN_PREFIX}{rider_id}"


def rider_meta_key(rider_id: str) -> str:
    return f"{RIDER_META_PREFIX}{rider_id}"


def order_track_channel(order_id: str) -> str:
    return f"{ORDER_CHANNEL_PREFIX}{order_id}"


def worker_heartbeat_key(consumer_name: str) -> str:
    return f"{WORKER_HEARTBEAT_PREFIX}{consumer_name}"


async def enqueue_dispatch_order(redis: Redis, order_id: str, reason: str = "READY") -> str:
    settings = get_settings()
    msg_id = await redis.xadd(
        settings.dispatch_stream,
        {
            "order_id": order_id,
            "reason": reason,
            "enqueued_at": str(time.time()),
        },
        maxlen=100_000,
        approximate=True,
    )
    return msg_id


async def publish_order_event(redis: Redis, order_id: str, event_type: str, payload: dict[str, Any]) -> None:
    envelope = {
        "event": event_type,
        "order_id": order_id,
        "timestamp": time.time(),
        "data": payload,
    }
    await redis.publish(order_track_channel(order_id), json.dumps(envelope, default=str))


async def ensure_stream_group(redis: Redis, stream: str, group: str) -> None:
    try:
        await redis.xgroup_create(stream, group, id="0", mkstream=True)
    except Exception as exc:
        if "BUSYGROUP" not in str(exc):
            raise


# Atomic rider location update: rejects older timestamps and equal-timestamp non-increasing versions.
# KEYS[1] = riders:geo
# KEYS[2] = riders:last_seen:<id>
# KEYS[3] = riders:meta:<id>
# ARGV[1] = rider_id
# ARGV[2] = lng
# ARGV[3] = lat
# ARGV[4] = effective_ts (float string)
# ARGV[5] = effective_iso
# ARGV[6] = version (int string)
# ARGV[7] = ttl_seconds
# ARGV[8] = heading (empty string if omitted)
# ARGV[9] = speed_mps (empty string if omitted)
_ATOMIC_LOCATION_LUA = """
local existing_ts = tonumber(redis.call('HGET', KEYS[3], 'last_seen_ts'))
local existing_ver = tonumber(redis.call('HGET', KEYS[3], 'version')) or 0
local new_ts = tonumber(ARGV[4])
local new_ver = tonumber(ARGV[6])

if existing_ts ~= nil then
    if new_ts < existing_ts then
        return 0
    end
    if new_ts == existing_ts and new_ver <= existing_ver then
        return 0
    end
end

redis.call('GEOADD', KEYS[1], tonumber(ARGV[2]), tonumber(ARGV[3]), ARGV[1])
redis.call('SET', KEYS[2], ARGV[5], 'EX', tonumber(ARGV[7]))
redis.call('HSET', KEYS[3],
    'lat', ARGV[3],
    'lng', ARGV[2],
    'last_seen_ts', ARGV[4],
    'last_seen_at', ARGV[5],
    'version', ARGV[6]
)
if ARGV[8] ~= '' then
    redis.call('HSET', KEYS[3], 'heading', ARGV[8])
end
if ARGV[9] ~= '' then
    redis.call('HSET', KEYS[3], 'speed_mps', ARGV[9])
end
redis.call('EXPIRE', KEYS[3], tonumber(ARGV[7]))
return 1
"""


async def atomic_update_rider_location(
    redis: Redis,
    *,
    rider_id: str,
    lat: float,
    lng: float,
    effective_ts: float,
    effective_iso: str,
    version: int,
    ttl_seconds: int,
    heading: float | None = None,
    speed_mps: float | None = None,
) -> bool:
    """Atomically write rider location to Redis only if strictly newer (ts, then version).

    Returns True if applied, False if rejected as stale/out-of-order.
    """
    from redis.exceptions import ResponseError

    geo_key = RIDER_GEO_KEY
    ls_key = rider_last_seen_key(rider_id)
    meta_k = rider_meta_key(rider_id)
    heading_str = "" if heading is None else str(heading)
    speed_str = "" if speed_mps is None else str(speed_mps)

    try:
        res = await redis.eval(
            _ATOMIC_LOCATION_LUA,
            3,
            geo_key,
            ls_key,
            meta_k,
            rider_id,
            str(lng),
            str(lat),
            str(effective_ts),
            effective_iso,
            str(version),
            str(ttl_seconds),
            heading_str,
            speed_str,
        )
        return int(res) == 1
    except ResponseError as exc:
        msg = str(exc).lower()
        if "unknown command" in msg or "lua" in msg or "lupa" in msg:
            # fakeredis fallback when lupa is not installed: serialize check+update with asyncio.Lock
            # so concurrent coroutines cannot interleave stale writes.
            async with _get_fakeredis_loc_lock():
                existing_ts_raw = await redis.hget(meta_k, "last_seen_ts")
                existing_ver_raw = await redis.hget(meta_k, "version")
                if existing_ts_raw is not None:
                    try:
                        existing_ts = float(existing_ts_raw)
                        existing_ver = int(existing_ver_raw) if existing_ver_raw is not None else 0
                        if effective_ts < existing_ts:
                            return False
                        if effective_ts == existing_ts and version <= existing_ver:
                            return False
                    except ValueError:
                        pass
                pipe = redis.pipeline(transaction=True)
                pipe.geoadd(geo_key, (lng, lat, rider_id))
                pipe.set(ls_key, effective_iso, ex=ttl_seconds)
                meta = {
                    "lat": str(lat),
                    "lng": str(lng),
                    "last_seen_ts": str(effective_ts),
                    "last_seen_at": effective_iso,
                    "version": str(version),
                }
                if heading is not None:
                    meta["heading"] = heading_str
                if speed_mps is not None:
                    meta["speed_mps"] = speed_str
                pipe.hset(meta_k, mapping=meta)
                pipe.expire(meta_k, ttl_seconds)
                await pipe.execute()
                return True
        raise
