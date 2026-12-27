from datetime import datetime, timedelta, timezone
import logging

from redis.asyncio import Redis
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.errors import AppError
from app.geo import compute_order_eta_seconds, haversine_km
from app.models import DispatchOffer, Order, OrderEvent, Rider
from app.redis_client import (
    RIDER_GEO_KEY,
    enqueue_dispatch_order,
    publish_order_event,
    rider_last_seen_key,
    rider_meta_key,
)
from app.schemas import AcceptOfferResponse, OfferItem, RiderOffersResponse
from app.security import Actor
from app.services.auth import ensure_utc
from app.state_machine import OfferStatus, OrderStatus, UserRole

logger = logging.getLogger(__name__)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def _find_nearest_candidates(
    redis: Redis,
    lat: float,
    lng: float,
    radius_km: float,
    count: int,
) -> list[tuple[str, float]]:
    """Query Redis GEO for nearest riders within radius_km, ascending by distance."""
    results = await redis.geosearch(
        name=RIDER_GEO_KEY,
        longitude=lng,
        latitude=lat,
        radius=radius_km,
        unit="km",
        sort="ASC",
        count=count,
        withdist=True,
    )
    candidates: list[tuple[str, float]] = []
    for item in results:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            candidates.append((str(item[0]), float(item[1])))
        else:
            candidates.append((str(item), 0.0))
    return candidates


async def _count_unexpired_pending_offers(
    db: AsyncSession,
    rider_id: str,
    now: datetime,
) -> int:
    """Count active (unexpired) PENDING dispatch offers reserving capacity for a rider."""
    res = await db.execute(
        select(func.count(DispatchOffer.id)).where(
            DispatchOffer.rider_id == rider_id,
            DispatchOffer.status == OfferStatus.PENDING.value,
            DispatchOffer.expires_at > now,
        )
    )
    return int(res.scalar_one() or 0)


async def _rider_has_reserved_capacity(
    db: AsyncSession,
    rider: Rider,
    now: datetime,
) -> bool:
    """Check whether rider has remaining capacity after accounting for active pending offers."""
    pending_count = await _count_unexpired_pending_offers(db, rider.id, now)
    reserved_load = rider.active_load + pending_count
    return reserved_load < rider.capacity


def _compute_retry_cooldown_seconds(retry_count: int) -> int:
    """Compute bounded exponential backoff cooldown in seconds."""
    settings = get_settings()
    base = max(1, settings.dispatch_retry_base_seconds)
    cap = max(base, settings.dispatch_retry_max_seconds)
    exponent = max(0, min(retry_count - 1, 10))
    return min(base * (2 ** exponent), cap)


async def reset_waiting_orders_retry_cooldown(db: AsyncSession) -> int:
    """Wake up unassigned READY orders waiting on retry backoff when rider availability improves."""
    res = await db.execute(
        update(Order)
        .where(
            Order.status == OrderStatus.READY.value,
            Order.assigned_rider_id.is_(None),
            Order.next_dispatch_retry_at.is_not(None),
        )
        .values(next_dispatch_retry_at=None)
        .execution_options(synchronize_session=False)
    )
    return int(res.rowcount or 0)


async def dispatch_order_once(
    db: AsyncSession,
    redis: Redis,
    order_id: str,
) -> DispatchOffer | None:
    """Attempt to create a single PENDING DispatchOffer for the nearest eligible rider."""
    settings = get_settings()
    now = utcnow()
    offline_cutoff = now - timedelta(seconds=settings.rider_offline_after_seconds)

    order_res = await db.execute(select(Order).where(Order.id == order_id).with_for_update())
    order = order_res.scalar_one_or_none()
    if order is None:
        return None
    if order.status != OrderStatus.READY.value or order.assigned_rider_id is not None:
        return None

    # Check if there is already an active (non-expired) pending offer
    pending_res = await db.execute(
        select(DispatchOffer).where(
            DispatchOffer.order_id == order.id,
            DispatchOffer.status == OfferStatus.PENDING.value,
        )
    )
    for existing in pending_res.scalars().all():
        exp = ensure_utc(existing.expires_at)
        if exp is not None and exp > now:
            return existing
        # Stale pending offer: expire it immediately so we can re-offer
        existing.status = OfferStatus.EXPIRED.value
        existing.responded_at = now
        db.add(
            OrderEvent(
                order_id=order.id,
                event_type="OFFER_EXPIRED",
                from_status=order.status,
                to_status=order.status,
                actor_id=existing.rider_id,
                actor_role="system_worker",
                details={"offer_id": existing.id},
            )
        )

    # Exclude riders who already received an offer for this order in prior attempts
    tried_res = await db.execute(
        select(DispatchOffer.rider_id).where(
            DispatchOffer.order_id == order.id,
            DispatchOffer.status.in_([
                OfferStatus.DECLINED.value,
                OfferStatus.EXPIRED.value,
                OfferStatus.PENDING.value,
            ]),
        )
    )
    excluded_rider_ids = set(tried_res.scalars().all())

    geo_candidates = await _find_nearest_candidates(
        redis=redis,
        lat=order.restaurant_lat,
        lng=order.restaurant_lng,
        radius_km=settings.dispatch_search_radius_km,
        count=settings.dispatch_max_candidates,
    )

    chosen_rider: Rider | None = None
    chosen_distance_km: float | None = None

    for rider_id, dist_km in geo_candidates:
        if rider_id in excluded_rider_ids:
            continue

        # Check Redis last_seen freshness (60s offline threshold)
        meta_ts = await redis.hget(rider_meta_key(rider_id), "last_seen_ts")
        if meta_ts is not None:
            try:
                last_seen_dt = datetime.fromtimestamp(float(meta_ts), tz=timezone.utc)
            except ValueError:
                last_seen_dt = None
            if last_seen_dt is None or last_seen_dt < offline_cutoff:
                await redis.zrem(RIDER_GEO_KEY, rider_id)
                continue
        else:
            last_seen_str = await redis.get(rider_last_seen_key(rider_id))
            if not last_seen_str:
                await redis.zrem(RIDER_GEO_KEY, rider_id)
                continue

        rider_res = await db.execute(select(Rider).where(Rider.id == rider_id).with_for_update())
        rider = rider_res.scalar_one_or_none()
        if rider is None:
            await redis.zrem(RIDER_GEO_KEY, rider_id)
            continue

        rider_last_seen = ensure_utc(rider.last_seen_at)
        if not rider.is_online or rider_last_seen is None or rider_last_seen < offline_cutoff:
            rider.is_online = False
            await redis.zrem(RIDER_GEO_KEY, rider.id)
            continue

        # Capacity reservation check while holding the rider row lock (Order -> Rider order).
        if not await _rider_has_reserved_capacity(db, rider, now):
            continue

        chosen_rider = rider
        chosen_distance_km = dist_km
        break

    # Fallback: if Redis GEO had no match (e.g. cold cache after restart), check DB online riders
    if chosen_rider is None:
        db_riders_res = await db.execute(
            select(Rider.id, Rider.last_lat, Rider.last_lng).where(
                and_(
                    Rider.is_online.is_(True),
                    Rider.last_seen_at >= offline_cutoff,
                    Rider.active_load < Rider.capacity,
                )
            )
        )
        fallback_candidates: list[tuple[float, str]] = []
        for cand_id, cand_lat, cand_lng in db_riders_res.all():
            if cand_id in excluded_rider_ids:
                continue
            if cand_lat is None or cand_lng is None:
                continue
            dist = haversine_km(order.restaurant_lat, order.restaurant_lng, cand_lat, cand_lng)
            if dist <= settings.dispatch_search_radius_km:
                fallback_candidates.append((dist, cand_id))
        fallback_candidates.sort(key=lambda pair: pair[0])

        for dist, cand_id in fallback_candidates:
            # Lock the rider row before checking reserved load and creating the offer.
            rider_res = await db.execute(select(Rider).where(Rider.id == cand_id).with_for_update())
            rider = rider_res.scalar_one_or_none()
            if rider is None:
                continue
            rider_last_seen = ensure_utc(rider.last_seen_at)
            if not rider.is_online or rider_last_seen is None or rider_last_seen < offline_cutoff:
                rider.is_online = False
                continue
            if not await _rider_has_reserved_capacity(db, rider, now):
                continue
            chosen_distance_km = dist
            chosen_rider = rider
            break

    order.dispatch_attempts += 1
    order.updated_at = now

    if chosen_rider is None:
        order.dispatch_retry_count = (order.dispatch_retry_count or 0) + 1
        cooldown_seconds = _compute_retry_cooldown_seconds(order.dispatch_retry_count)
        order.next_dispatch_retry_at = now + timedelta(seconds=cooldown_seconds)
        order.last_dispatch_error = "No eligible online riders within search radius"
        await db.commit()
        return None

    expires_at = now + timedelta(seconds=settings.dispatch_offer_ttl_seconds)
    offer = DispatchOffer(
        order_id=order.id,
        rider_id=chosen_rider.id,
        status=OfferStatus.PENDING.value,
        distance_km=round(chosen_distance_km, 3) if chosen_distance_km is not None else None,
        expires_at=expires_at,
    )
    order.last_dispatch_error = None
    order.dispatch_retry_count = 0
    order.next_dispatch_retry_at = None
    db.add(offer)
    await db.flush()
    db.add(
        OrderEvent(
            order_id=order.id,
            event_type="OFFER_CREATED",
            from_status=order.status,
            to_status=order.status,
            actor_id=chosen_rider.id,
            actor_role="system_worker",
            details={
                "offer_id": offer.id,
                "rider_id": chosen_rider.id,
                "distance_km": offer.distance_km,
                "expires_at": expires_at.isoformat(),
            },
        )
    )

    try:
        await db.commit()
        await db.refresh(offer)
    except IntegrityError:
        await db.rollback()
        return None

    await publish_order_event(
        redis,
        order.id,
        "dispatch_offer",
        {
            "order_id": order.id,
            "offer_id": offer.id,
            "rider_id": chosen_rider.id,
            "distance_km": offer.distance_km,
            "expires_at": expires_at.isoformat(),
        },
    )
    return offer


async def get_rider_offers(
    db: AsyncSession,
    rider_id: str,
    actor: Actor,
) -> RiderOffersResponse:
    rider = await db.get(Rider, rider_id)
    if rider is None:
        raise AppError(status_code=404, code="NOT_FOUND", message="Rider not found")

    if actor.role != UserRole.ADMIN.value and rider.user_id != actor.id:
        raise AppError(status_code=403, code="FORBIDDEN", message="You can only view your own offers")

    now = utcnow()
    res = await db.execute(
        select(DispatchOffer)
        .where(
            DispatchOffer.rider_id == rider.id,
            DispatchOffer.status == OfferStatus.PENDING.value,
        )
        .order_by(DispatchOffer.created_at.desc())
    )
    active_offers: list[OfferItem] = []
    for offer in res.scalars().all():
        exp = ensure_utc(offer.expires_at)
        if exp is not None and exp > now:
            active_offers.append(
                OfferItem(
                    offer_id=offer.id,
                    order_id=offer.order_id,
                    status=offer.status,
                    distance_km=offer.distance_km,
                    expires_at=exp,
                )
            )
    return RiderOffersResponse(offers=active_offers)


async def accept_offer(
    db: AsyncSession,
    redis: Redis,
    rider_id: str,
    offer_id: str,
    actor: Actor,
) -> AcceptOfferResponse:
    settings = get_settings()
    now = utcnow()

    # Step 1: Resolve offer metadata without holding locks yet so we can acquire locks in a
    # strict, deadlock-free global order: Order -> Rider -> DispatchOffer.
    meta_res = await db.execute(
        select(DispatchOffer.id, DispatchOffer.order_id, DispatchOffer.rider_id).where(DispatchOffer.id == offer_id)
    )
    meta = meta_res.first()
    if meta is None:
        raise AppError(status_code=404, code="NOT_FOUND", message="Dispatch offer not found")

    _, order_id, offer_rider_id = meta
    if offer_rider_id != rider_id:
        raise AppError(status_code=403, code="FORBIDDEN", message="Offer does not belong to this rider")

    # Step 2: Acquire row locks in strict deterministic order: Order -> Rider -> Offer
    order_res = await db.execute(select(Order).where(Order.id == order_id).with_for_update())
    order = order_res.scalar_one_or_none()
    if order is None:
        raise AppError(status_code=404, code="NOT_FOUND", message="Order not found")

    rider_res = await db.execute(select(Rider).where(Rider.id == rider_id).with_for_update())
    rider = rider_res.scalar_one_or_none()
    if rider is None:
        raise AppError(status_code=404, code="NOT_FOUND", message="Rider not found")

    if actor.role != UserRole.ADMIN.value and rider.user_id != actor.id:
        raise AppError(status_code=403, code="FORBIDDEN", message="You can only accept your own offers")

    offer_res = await db.execute(select(DispatchOffer).where(DispatchOffer.id == offer_id).with_for_update())
    offer = offer_res.scalar_one_or_none()
    if offer is None:
        raise AppError(status_code=404, code="NOT_FOUND", message="Dispatch offer not found")

    # Step 3: Validate offer state and timeout strictly inside the transaction
    exp = ensure_utc(offer.expires_at)
    if offer.status != OfferStatus.PENDING.value:
        raise AppError(
            status_code=409,
            code="OFFER_NOT_PENDING",
            message=f"Offer is no longer pending (status: {offer.status})",
            details={"offer_status": offer.status},
        )

    if exp is None or exp <= now:
        offer.status = OfferStatus.EXPIRED.value
        offer.responded_at = now
        db.add(
            OrderEvent(
                order_id=order.id,
                event_type="OFFER_EXPIRED",
                from_status=order.status,
                to_status=order.status,
                actor_id=rider.id,
                actor_role=actor.role,
                details={"offer_id": offer.id, "reason": "late_accept_rejected"},
            )
        )
        await db.commit()
        if order.status == OrderStatus.READY.value and order.assigned_rider_id is None:
            await enqueue_dispatch_order(redis, order.id, reason="OFFER_EXPIRED")
        raise AppError(
            status_code=409,
            code="OFFER_EXPIRED",
            message="Offer has expired and can no longer be accepted",
            details={"expired_at": exp.isoformat() if exp else None},
        )

    # Step 4: Guarantee no double assignment
    if order.assigned_rider_id is not None:
        offer.status = OfferStatus.SUPERSEDED.value
        offer.responded_at = now
        await db.commit()
        raise AppError(
            status_code=409,
            code="ORDER_ALREADY_ASSIGNED",
            message="Order has already been assigned to another rider",
            details={"assigned_rider_id": order.assigned_rider_id},
        )

    if order.status != OrderStatus.READY.value:
        offer.status = OfferStatus.SUPERSEDED.value
        offer.responded_at = now
        await db.commit()
        raise AppError(
            status_code=409,
            code="ORDER_NOT_READY",
            message=f"Order is not ready for assignment (status: {order.status})",
        )

    # Step 5: Guarantee rider capacity constraint
    if rider.active_load >= rider.capacity:
        raise AppError(
            status_code=409,
            code="RIDER_AT_CAPACITY",
            message="Rider has reached maximum concurrent order capacity",
            details={"active_load": rider.active_load, "capacity": rider.capacity},
        )

    # Step 6: Atomic conditional assignment + capacity reservation.
    # On PostgreSQL, the row locks above already serialize access; conditional UPDATEs
    # with rowcount checks guarantee zero double-assignment and zero over-capacity even
    # under weaker isolation or on engines without row-level FOR UPDATE (e.g. SQLite).
    current_active_load = rider.active_load
    current_capacity = rider.capacity

    order_upd = await db.execute(
        update(Order)
        .where(
            Order.id == order.id,
            Order.status == OrderStatus.READY.value,
            Order.assigned_rider_id.is_(None),
        )
        .values(assigned_rider_id=rider.id, assigned_at=now, updated_at=now)
        .execution_options(synchronize_session=False)
    )
    if order_upd.rowcount != 1:
        await db.rollback()
        raise AppError(
            status_code=409,
            code="ORDER_ALREADY_ASSIGNED",
            message="Order has already been assigned to another rider",
        )

    rider_upd = await db.execute(
        update(Rider)
        .where(
            Rider.id == rider.id,
            Rider.active_load < Rider.capacity,
        )
        .values(active_load=Rider.active_load + 1, updated_at=now)
        .execution_options(synchronize_session=False)
    )
    if rider_upd.rowcount != 1:
        await db.rollback()
        raise AppError(
            status_code=409,
            code="RIDER_AT_CAPACITY",
            message="Rider has reached maximum concurrent order capacity",
            details={"active_load": current_active_load, "capacity": current_capacity},
        )

    offer_upd = await db.execute(
        update(DispatchOffer)
        .where(
            DispatchOffer.id == offer.id,
            DispatchOffer.status == OfferStatus.PENDING.value,
        )
        .values(status=OfferStatus.ACCEPTED.value, responded_at=now)
        .execution_options(synchronize_session=False)
    )
    if offer_upd.rowcount != 1:
        await db.rollback()
        raise AppError(
            status_code=409,
            code="OFFER_NOT_PENDING",
            message="Offer is no longer pending",
        )

    try:
        await db.execute(
            update(DispatchOffer)
            .where(
                DispatchOffer.order_id == order.id,
                DispatchOffer.id != offer.id,
                DispatchOffer.status == OfferStatus.PENDING.value,
            )
            .values(status=OfferStatus.SUPERSEDED.value, responded_at=now)
            .execution_options(synchronize_session=False)
        )

        db.add(
            OrderEvent(
                order_id=order.id,
                event_type="RIDER_ASSIGNED",
                from_status=order.status,
                to_status=order.status,
                actor_id=rider.id,
                actor_role=actor.role,
                details={"offer_id": offer.id, "rider_id": rider.id},
            )
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise AppError(
            status_code=409,
            code="ASSIGNMENT_CONFLICT",
            message="Concurrent assignment conflict detected; order was not assigned",
        ) from exc

    await db.refresh(order)
    await db.refresh(rider)
    await db.refresh(offer)

    rider_coords = (rider.last_lat, rider.last_lng) if rider.last_lat is not None and rider.last_lng is not None else None
    eta = compute_order_eta_seconds(
        status=order.status,
        restaurant_coords=(order.restaurant_lat, order.restaurant_lng),
        customer_coords=(order.delivery_lat, order.delivery_lng),
        rider_coords=rider_coords,
        speed_kmh=settings.rider_assumed_speed_kmh,
        prep_buffer_minutes=settings.prep_buffer_minutes,
    )

    await publish_order_event(
        redis,
        order.id,
        "rider_assigned",
        {
            "order_id": order.id,
            "status": order.status,
            "assigned_rider_id": rider.id,
            "offer_id": offer.id,
            "eta_seconds": eta,
            "rider_location": (
                {"rider_id": rider.id, "lat": rider.last_lat, "lng": rider.last_lng}
                if rider_coords
                else None
            ),
        },
    )

    return AcceptOfferResponse(
        offer_id=offer.id,
        order_id=order.id,
        rider_id=rider.id,
        status="ACCEPTED",
        rider_active_load=rider.active_load,
        rider_capacity=rider.capacity,
    )


async def decline_offer(
    db: AsyncSession,
    redis: Redis,
    rider_id: str,
    offer_id: str,
    actor: Actor,
) -> dict:
    now = utcnow()
    offer_res = await db.execute(select(DispatchOffer).where(DispatchOffer.id == offer_id).with_for_update())
    offer = offer_res.scalar_one_or_none()
    if offer is None:
        raise AppError(status_code=404, code="NOT_FOUND", message="Dispatch offer not found")
    if offer.rider_id != rider_id:
        raise AppError(status_code=403, code="FORBIDDEN", message="Offer does not belong to this rider")

    rider = await db.get(Rider, rider_id)
    if rider is None:
        raise AppError(status_code=404, code="NOT_FOUND", message="Rider not found")
    if actor.role != UserRole.ADMIN.value and rider.user_id != actor.id:
        raise AppError(status_code=403, code="FORBIDDEN", message="You can only decline your own offers")

    if offer.status != OfferStatus.PENDING.value:
        raise AppError(status_code=409, code="OFFER_NOT_PENDING", message=f"Offer status is already {offer.status}")

    offer.status = OfferStatus.DECLINED.value
    offer.responded_at = now
    await db.execute(
        update(Order)
        .where(Order.id == offer.order_id, Order.assigned_rider_id.is_(None))
        .values(next_dispatch_retry_at=None, dispatch_retry_count=0)
        .execution_options(synchronize_session=False)
    )
    db.add(
        OrderEvent(
            order_id=offer.order_id,
            event_type="OFFER_DECLINED",
            actor_id=rider.id,
            actor_role=actor.role,
            details={"offer_id": offer.id},
        )
    )
    await db.commit()

    await enqueue_dispatch_order(redis, offer.order_id, reason="OFFER_DECLINED")
    return {"offer_id": offer.id, "status": "DECLINED"}


async def sweep_expired_offers(db: AsyncSession, redis: Redis) -> int:
    """Expire PENDING offers past expires_at and re-enqueue their orders for the next rider."""
    now = utcnow()
    res = await db.execute(
        select(DispatchOffer).where(
            DispatchOffer.status == OfferStatus.PENDING.value,
            DispatchOffer.expires_at <= now,
        )
    )
    expired_offers = res.scalars().all()
    if not expired_offers:
        return 0

    order_ids_to_redispatch: set[str] = set()
    for offer in expired_offers:
        offer.status = OfferStatus.EXPIRED.value
        offer.responded_at = now
        db.add(
            OrderEvent(
                order_id=offer.order_id,
                event_type="OFFER_EXPIRED",
                actor_id=offer.rider_id,
                actor_role="system_worker",
                details={"offer_id": offer.id},
            )
        )
        order_ids_to_redispatch.add(offer.order_id)

    for order_id in order_ids_to_redispatch:
        await db.execute(
            update(Order)
            .where(Order.id == order_id, Order.assigned_rider_id.is_(None))
            .values(next_dispatch_retry_at=None, dispatch_retry_count=0)
            .execution_options(synchronize_session=False)
        )

    await db.commit()

    for order_id in order_ids_to_redispatch:
        order = await db.get(Order, order_id)
        if order and order.status == OrderStatus.READY.value and order.assigned_rider_id is None:
            await enqueue_dispatch_order(redis, order_id, reason="OFFER_EXPIRED")

    return len(expired_offers)


async def sweep_offline_riders(db: AsyncSession, redis: Redis) -> int:
    """Mark riders silent for > RIDER_OFFLINE_AFTER_SECONDS as offline and remove from Redis GEO."""
    settings = get_settings()
    cutoff = utcnow() - timedelta(seconds=settings.rider_offline_after_seconds)
    res = await db.execute(
        select(Rider).where(
            Rider.is_online.is_(True),
            Rider.last_seen_at < cutoff,
        )
    )
    stale_riders = res.scalars().all()
    if not stale_riders:
        return 0

    for rider in stale_riders:
        rider.is_online = False
        await redis.zrem(RIDER_GEO_KEY, rider.id)

    await db.commit()
    return len(stale_riders)


async def retry_unassigned_ready_orders(db: AsyncSession, redis: Redis) -> int:
    """Safety net: re-enqueue READY unassigned orders whose retry cooldown has elapsed.

    Uses persistent ``orders.next_dispatch_retry_at`` so retries survive worker restarts
    and never flood Redis Streams when no riders are eligible.
    """
    settings = get_settings()
    now = utcnow()
    lease_until = now + timedelta(seconds=max(1, settings.dispatch_retry_base_seconds))

    orders_res = await db.execute(
        select(Order).where(
            Order.status == OrderStatus.READY.value,
            Order.assigned_rider_id.is_(None),
            or_(
                Order.next_dispatch_retry_at.is_(None),
                Order.next_dispatch_retry_at <= now,
            ),
        )
    )
    candidates = orders_res.scalars().all()
    if not candidates:
        return 0

    to_enqueue: list[str] = []
    for order in candidates:
        pending_res = await db.execute(
            select(DispatchOffer.id).where(
                DispatchOffer.order_id == order.id,
                DispatchOffer.status == OfferStatus.PENDING.value,
                DispatchOffer.expires_at > now,
            )
        )
        if pending_res.first() is not None:
            continue

        # Claim a short retry lease before enqueuing so repeated sweeper ticks or
        # concurrent workers do not push duplicate stream entries for the same order.
        claim = await db.execute(
            update(Order)
            .where(
                Order.id == order.id,
                Order.status == OrderStatus.READY.value,
                Order.assigned_rider_id.is_(None),
                or_(
                    Order.next_dispatch_retry_at.is_(None),
                    Order.next_dispatch_retry_at <= now,
                ),
            )
            .values(next_dispatch_retry_at=lease_until, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        if claim.rowcount == 1:
            to_enqueue.append(order.id)

    if to_enqueue:
        await db.commit()
        for order_id in to_enqueue:
            await enqueue_dispatch_order(redis, order_id, reason="RETRY")

    return len(to_enqueue)
