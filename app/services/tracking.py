"""Live order tracking via Server-Sent Events (SSE).

Fixes both the subscription race and long-lived DB session leak:
1. Subscribe to Redis Pub/Sub FIRST so no event published during snapshot read is missed.
2. Open a short-lived DB session ONLY to authenticate access and fetch the snapshot.
3. Close the DB session BEFORE entering the streaming loop.
"""
import asyncio
from collections.abc import AsyncGenerator
import json

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_session_factory
from app.redis_client import order_track_channel
from app.security import Actor
from app.services.orders import get_order_by_id, sanitize_batch_payload


def format_sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


async def stream_order_tracking(
    db: AsyncSession | None,
    redis: Redis,
    actor: Actor,
    order_id: str,
    max_events: int | None = None,
) -> AsyncGenerator[str, None]:
    settings = get_settings()
    channel = order_track_channel(order_id)

    # 1. Subscribe BEFORE reading snapshot so events emitted in between are buffered.
    pubsub = redis.pubsub()
    await pubsub.subscribe(channel)
    keepalive_interval = max(1, settings.sse_keepalive_seconds)

    try:
        # 2. Fetch snapshot using either caller-provided session (tests) or a short-lived session.
        if db is not None:
            snapshot = await get_order_by_id(db, redis, actor, order_id)
        else:
            sf = get_session_factory()
            async with sf() as snapshot_db:
                snapshot = await get_order_by_id(snapshot_db, redis, actor, order_id)
            # snapshot_db is now CLOSED before entering the long-lived stream loop.

        yield format_sse("snapshot", snapshot.model_dump(mode="json"))

        if max_events == 1:
            return

        emitted = 1
        while True:
            try:
                message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=keepalive_interval)
            except asyncio.CancelledError:
                break

            if message is None:
                yield ": keepalive\n\n"
                continue

            raw_data = message.get("data")
            if not raw_data:
                continue

            try:
                parsed = json.loads(raw_data) if isinstance(raw_data, str) else raw_data
                event_name = parsed.get("event", "update")
                payload = parsed.get("data", parsed)
            except (TypeError, json.JSONDecodeError):
                event_name = "update"
                payload = {"raw": str(raw_data)}

            if isinstance(payload, dict):
                payload = sanitize_batch_payload(payload, actor.role)

            yield format_sse(event_name, payload)
            emitted += 1
            if max_events is not None and emitted >= max_events:
                break
    finally:
        await pubsub.unsubscribe(channel)
        await pubsub.aclose()
