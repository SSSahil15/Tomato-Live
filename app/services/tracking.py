import asyncio
from collections.abc import AsyncGenerator
import json

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.redis_client import order_track_channel
from app.security import Actor
from app.services.orders import get_order_by_id


def format_sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


async def stream_order_tracking(
    db: AsyncSession,
    redis: Redis,
    actor: Actor,
    order_id: str,
    max_events: int | None = None,
) -> AsyncGenerator[str, None]:
    settings = get_settings()
    # Authenticate & verify access, and send immediate initial snapshot
    snapshot = await get_order_by_id(db, redis, actor, order_id)
    yield format_sse("snapshot", snapshot.model_dump(mode="json"))

    if max_events == 1:
        return

    emitted = 1
    channel = order_track_channel(order_id)
    pubsub = redis.pubsub()
    await pubsub.subscribe(channel)
    keepalive_interval = max(1, settings.sse_keepalive_seconds)

    try:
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

            yield format_sse(event_name, payload)
            emitted += 1
            if max_events is not None and emitted >= max_events:
                break
    finally:
        await pubsub.unsubscribe(channel)
        await pubsub.aclose()
