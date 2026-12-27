from datetime import datetime, timezone
import time

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.errors import AppError
from app.geo import compute_order_eta_seconds
from app.models import Order, Rider
from app.redis_client import (
    RIDER_GEO_KEY,
    publish_order_event,
    rider_last_seen_key,
    rider_meta_key,
)
from app.schemas import RiderLocationUpdateRequest, RiderLocationUpdateResponse
from app.security import Actor
from app.state_machine import OrderStatus, UserRole


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def record_rider_location(
    db: AsyncSession,
    redis: Redis,
    rider_id: str,
    payload: RiderLocationUpdateRequest,
    actor: Actor | None = None,
    enforce_auth: bool = True,
) -> RiderLocationUpdateResponse:
    settings = get_settings()
    rider = await db.get(Rider, rider_id)
    if rider is None:
        raise AppError(status_code=404, code="NOT_FOUND", message="Rider not found")

    if enforce_auth and actor is not None:
        if actor.role != UserRole.ADMIN.value and rider.user_id != actor.id:
            raise AppError(status_code=403, code="FORBIDDEN", message="You can only update your own location")

    now = utcnow()
    now_iso = now.isoformat()
    now_ts = time.time()

    # 1. High-frequency write path to Redis GEO + last_seen + metadata hash
    # Note: Redis GEOADD expects (longitude, latitude, member)
    ttl_seconds = max(settings.rider_offline_after_seconds * 2, 120)
    pipe = redis.pipeline(transaction=False)
    pipe.geoadd(RIDER_GEO_KEY, (payload.lng, payload.lat, rider.id))
    pipe.set(rider_last_seen_key(rider.id), now_iso, ex=ttl_seconds)
    meta = {
        "lat": str(payload.lat),
        "lng": str(payload.lng),
        "last_seen_ts": str(now_ts),
        "last_seen_at": now_iso,
    }
    if payload.heading is not None:
        meta["heading"] = str(payload.heading)
    if payload.speed_mps is not None:
        meta["speed_mps"] = str(payload.speed_mps)
    pipe.hset(rider_meta_key(rider.id), mapping=meta)
    pipe.expire(rider_meta_key(rider.id), ttl_seconds)
    await pipe.execute()

    # 2. Persist latest snapshot in PostgreSQL for durability & offline sweeps
    was_offline = not rider.is_online
    rider.last_lat = payload.lat
    rider.last_lng = payload.lng
    rider.last_seen_at = now
    rider.is_online = True
    rider.updated_at = now
    if was_offline:
        from app.services.dispatch import reset_waiting_orders_retry_cooldown

        await reset_waiting_orders_retry_cooldown(db)
    await db.commit()

    # 3. Notify live tracking SSE subscribers for all active orders assigned to this rider
    active_orders_res = await db.execute(
        select(Order).where(
            Order.assigned_rider_id == rider.id,
            Order.status.in_([OrderStatus.READY.value, OrderStatus.PICKED_UP.value]),
        )
    )
    active_orders = active_orders_res.scalars().all()

    notified = 0
    for order in active_orders:
        eta = compute_order_eta_seconds(
            status=order.status,
            restaurant_coords=(order.restaurant_lat, order.restaurant_lng),
            customer_coords=(order.delivery_lat, order.delivery_lng),
            rider_coords=(payload.lat, payload.lng),
            speed_kmh=settings.rider_assumed_speed_kmh,
            prep_buffer_minutes=settings.prep_buffer_minutes,
        )
        await publish_order_event(
            redis,
            order.id,
            "location_update",
            {
                "order_id": order.id,
                "status": order.status,
                "rider_id": rider.id,
                "lat": payload.lat,
                "lng": payload.lng,
                "heading": payload.heading,
                "speed_mps": payload.speed_mps,
                "last_seen_at": now_iso,
                "eta_seconds": eta,
            },
        )
        notified += 1

    return RiderLocationUpdateResponse(
        rider_id=rider.id,
        lat=payload.lat,
        lng=payload.lng,
        is_online=True,
        last_seen_at=now_iso,
        active_orders_notified=notified,
    )
