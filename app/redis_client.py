import json
import time
from typing import Any

from redis.asyncio import Redis

from app.config import get_settings

RIDER_GEO_KEY = "riders:geo"
RIDER_LAST_SEEN_PREFIX = "riders:last_seen:"
RIDER_META_PREFIX = "riders:meta:"
ORDER_CHANNEL_PREFIX = "orders:track:"

WORKER_HEARTBEAT_PREFIX = "workers:heartbeat:"

_redis_client: Redis | None = None


def _build_redis_client(url: str) -> Redis:
    settings = get_settings()
    return Redis.from_url(
        url,
        decode_responses=True,
        socket_timeout=settings.redis_socket_timeout_seconds,
        socket_connect_timeout=settings.redis_connect_timeout_seconds,
        health_check_interval=settings.redis_health_check_interval_seconds,
        retry_on_timeout=True,
    )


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
