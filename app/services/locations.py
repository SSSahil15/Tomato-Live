from datetime import datetime, timezone
import logging

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.errors import AppError
from app.geo import compute_order_eta_seconds
from app.models import Order, Rider
from app.redis_client import (
    atomic_update_rider_location,
    publish_order_event,
)
from app.schemas import RiderLocationUpdateRequest, RiderLocationUpdateResponse
from app.security import Actor
from app.services.auth import ensure_utc
from app.state_machine import OrderStatus, UserRole

logger = logging.getLogger("tomato.locations")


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
    rider_res = await db.execute(select(Rider).where(Rider.id == rider_id).with_for_update())
    rider = rider_res.scalar_one_or_none()
    if rider is None:
        raise AppError(status_code=404, code="NOT_FOUND", message="Rider not found")

    if enforce_auth and actor is not None:
        if actor.role != UserRole.ADMIN.value and rider.user_id != actor.id:
            raise AppError(status_code=403, code="FORBIDDEN", message="You can only update your own location")

    server_now = utcnow()
    incoming_dt = ensure_utc(payload.recorded_at) if payload.recorded_at is not None else server_now
    # Reject implausibly far-future client timestamps (> 60s ahead of server clock)
    if (incoming_dt - server_now).total_seconds() > 60:
        raise AppError(status_code=422, code="INVALID_TIMESTAMP", message="recorded_at cannot be in the future")

    existing_last_seen = ensure_utc(rider.last_seen_at)
    # Out-of-order protection: ignore older versions or older timestamps
    is_stale_version = (
        payload.version is not None
        and rider.last_location_version > 0
        and payload.version <= rider.last_location_version
    )
    is_stale_timestamp = (
        payload.recorded_at is not None
        and existing_last_seen is not None
        and incoming_dt < existing_last_seen
    )
    if is_stale_version or is_stale_timestamp:
        saved_rider_id = rider.id
        saved_lat = float(rider.last_lat) if rider.last_lat is not None else payload.lat
        saved_lng = float(rider.last_lng) if rider.last_lng is not None else payload.lng
        saved_online = bool(rider.is_online)
        saved_last_seen = existing_last_seen.isoformat() if existing_last_seen else server_now.isoformat()
        await db.rollback()
        return RiderLocationUpdateResponse(
            rider_id=saved_rider_id,
            lat=saved_lat,
            lng=saved_lng,
            is_online=saved_online,
            last_seen_at=saved_last_seen,
            active_orders_notified=0,
            ignored_out_of_order=True,
        )

    effective_iso = incoming_dt.isoformat()
    effective_ts = incoming_dt.timestamp()
    new_version = payload.version if payload.version is not None else (rider.last_location_version + 1)

    # 1. Persist latest snapshot in PostgreSQL with monotonic version & timestamp.
    # Commit BEFORE resetting waiting-order cooldowns so we never hold Rider -> Order locks.
    was_offline = not rider.is_online
    rider.last_lat = payload.lat
    rider.last_lng = payload.lng
    rider.last_seen_at = incoming_dt
    rider.last_location_version = new_version
    rider.is_online = True
    rider.updated_at = server_now
    await db.commit()

    # Reset waiting orders' retry cooldown in its own short transaction (no rider lock held).
    if was_offline:
        from app.services.dispatch import reset_waiting_orders_retry_cooldown

        await reset_waiting_orders_retry_cooldown(db)
        await db.commit()

    # 2. Atomic Redis GEO + last_seen + metadata update (Lua script prevents out-of-order overwrite).
    # Redis outages must never corrupt or fail the already-committed durable PostgreSQL update.
    ttl_seconds = max(settings.rider_offline_after_seconds * 2, 120)
    redis_updated = False
    try:
        redis_updated = await atomic_update_rider_location(
            redis,
            rider_id=rider.id,
            lat=payload.lat,
            lng=payload.lng,
            effective_ts=effective_ts,
            effective_iso=effective_iso,
            version=new_version,
            ttl_seconds=ttl_seconds,
            heading=payload.heading,
            speed_mps=payload.speed_mps,
        )
    except Exception as exc:
        logger.warning("Redis location update failed for rider=%s (DB committed): %s", rider.id, exc)

    # 3. Notify live tracking SSE subscribers for all active orders assigned to this rider
    notified = 0
    if redis_updated:
        active_orders_res = await db.execute(
            select(Order).where(
                Order.assigned_rider_id == rider.id,
                Order.status.in_([OrderStatus.READY.value, OrderStatus.PICKED_UP.value]),
            )
        )
        active_orders = active_orders_res.scalars().all()

        for order in active_orders:
            eta = compute_order_eta_seconds(
                status=order.status,
                restaurant_coords=(order.restaurant_lat, order.restaurant_lng),
                customer_coords=(order.delivery_lat, order.delivery_lng),
                rider_coords=(payload.lat, payload.lng),
                speed_kmh=settings.rider_assumed_speed_kmh,
                prep_buffer_minutes=settings.prep_buffer_minutes,
            )
            try:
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
                        "last_seen_at": effective_iso,
                        "is_stale": False,
                        "location_source": "live",
                        "eta_seconds": eta,
                    },
                )
                notified += 1
            except Exception as exc:
                logger.warning("Failed publishing location_update for order=%s: %s", order.id, exc)

    return RiderLocationUpdateResponse(
        rider_id=rider.id,
        lat=payload.lat,
        lng=payload.lng,
        is_online=True,
        last_seen_at=effective_iso,
        active_orders_notified=notified,
        ignored_out_of_order=False,
    )
