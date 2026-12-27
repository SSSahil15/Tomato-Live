from datetime import datetime, timedelta, timezone
import logging
import uuid

from redis.asyncio import Redis
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.errors import AppError
from app.geo import compute_order_eta_seconds, evaluate_two_order_batch, haversine_km
from app.models import DispatchOffer, Order, OrderEvent, Rider
from app.redis_client import (
    RIDER_GEO_KEY,
    publish_order_event,
    rider_last_seen_key,
    rider_meta_key,
)
from app.schemas import AcceptOfferResponse, OfferItem, RiderOffersResponse
from app.security import Actor
from app.services.auth import ensure_utc
from app.services.outbox import enqueue_outbox_event
from app.services.surge import compute_candidate_priority_score, get_surge_snapshot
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


async def _get_rider_reserved_load(
    db: AsyncSession,
    rider: Rider,
    now: datetime,
) -> int:
    pending_count = await _count_unexpired_pending_offers(db, rider.id, now)
    return rider.active_load + pending_count


def _compute_retry_cooldown_seconds(retry_count: int) -> int:
    """Compute bounded exponential backoff cooldown in seconds."""
    settings = get_settings()
    base = max(1, settings.dispatch_retry_base_seconds)
    cap = max(base, settings.dispatch_retry_max_seconds)
    exponent = max(0, min(retry_count - 1, 10))
    return min(base * (2 ** exponent), cap)


async def reset_waiting_orders_retry_cooldown(db: AsyncSession) -> int:
    """Wake up unassigned READY orders waiting on retry backoff when rider availability improves.

    Locks eligible order IDs in deterministic ascending order (skipping already-locked rows)
    so concurrent cooldown resets never deadlock.
    """
    ids_res = await db.execute(
        select(Order.id)
        .where(
            Order.status == OrderStatus.READY.value,
            Order.assigned_rider_id.is_(None),
            Order.next_dispatch_retry_at.is_not(None),
        )
        .order_by(Order.id.asc())
        .with_for_update(skip_locked=True)
    )
    target_ids = [str(oid) for oid in ids_res.scalars().all()]
    if not target_ids:
        return 0
    res = await db.execute(
        update(Order)
        .where(Order.id.in_(target_ids))
        .values(next_dispatch_retry_at=None)
        .execution_options(synchronize_session=False)
    )
    return int(res.rowcount or 0)


async def _expire_stale_pending_for_order(db: AsyncSession, order: Order, now: datetime) -> DispatchOffer | None:
    """Return an active non-expired PENDING offer for order if present, expiring stale ones."""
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
                details={"offer_id": existing.id, "batch_id": existing.batch_id},
            )
        )
    return None


async def _bulk_count_unexpired_pending_offers(
    db: AsyncSession,
    rider_ids: list[str],
    now: datetime,
) -> dict[str, int]:
    """Bulk-aggregate active unexpired PENDING dispatch offer counts for candidate riders."""
    if not rider_ids:
        return {}
    res = await db.execute(
        select(DispatchOffer.rider_id, func.count(DispatchOffer.id))
        .where(
            DispatchOffer.rider_id.in_(rider_ids),
            DispatchOffer.status == OfferStatus.PENDING.value,
            DispatchOffer.expires_at > now,
        )
        .group_by(DispatchOffer.rider_id)
    )
    return {str(rid): int(cnt) for rid, cnt in res.all()}


async def _find_compatible_batch_partner(
    db: AsyncSession,
    primary_order: Order,
    rider_id: str,
    now: datetime,
):
    """Find a compatible READY unassigned second order for two-order route batching."""
    settings = get_settings()
    if not settings.batching_enabled:
        return None, None

    # Gather candidate READY unassigned orders with no active unexpired PENDING offer
    subq = (
        select(DispatchOffer.order_id)
        .where(
            DispatchOffer.status == OfferStatus.PENDING.value,
            DispatchOffer.expires_at > now,
        )
    )
    tried_by_rider_subq = (
        select(DispatchOffer.order_id)
        .where(
            DispatchOffer.rider_id == rider_id,
            DispatchOffer.status.in_([
                OfferStatus.DECLINED.value,
                OfferStatus.EXPIRED.value,
                OfferStatus.PENDING.value,
            ]),
        )
    )
    run_filter = (
        Order.simulation_run_id.is_(None)
        if primary_order.simulation_run_id is None
        else Order.simulation_run_id == primary_order.simulation_run_id
    )
    res = await db.execute(
        select(Order)
        .where(
            Order.id != primary_order.id,
            Order.status == OrderStatus.READY.value,
            Order.assigned_rider_id.is_(None),
            run_filter,
            Order.id.notin_(subq),
            Order.id.notin_(tried_by_rider_subq),
        )
        .order_by(Order.ready_at.asc(), Order.created_at.asc())
        .limit(settings.batch_candidate_limit)
    )
    best_partner: Order | None = None
    best_eval = None

    for cand in res.scalars().all():
        route_eval = evaluate_two_order_batch(
            a_pickup=(primary_order.restaurant_lat, primary_order.restaurant_lng),
            a_dropoff=(primary_order.delivery_lat, primary_order.delivery_lng),
            b_pickup=(cand.restaurant_lat, cand.restaurant_lng),
            b_dropoff=(cand.delivery_lat, cand.delivery_lng),
            max_pickup_distance_km=settings.batch_max_pickup_distance_km,
            max_delivery_detour_km=settings.batch_max_delivery_detour_km,
            order_a_id=primary_order.id,
            order_b_id=cand.id,
        )
        if not route_eval.compatible:
            continue
        if best_eval is None or route_eval.total_detour_km < best_eval.total_detour_km:
            best_partner = cand
            best_eval = route_eval

    return best_partner, best_eval


async def dispatch_order_once(
    db: AsyncSession,
    redis: Redis,
    order_id: str,
) -> DispatchOffer | None:
    """Attempt to dispatch an order (or compatible 2-order batch) to the best eligible rider.

    Preserves strict deadlock-free lock ordering: Order(s) in sorted ID order -> Rider.
    """
    settings = get_settings()
    now = utcnow()
    offline_cutoff = now - timedelta(seconds=settings.rider_offline_after_seconds)

    # Lock primary order first
    order_res = await db.execute(select(Order).where(Order.id == order_id).with_for_update())
    order = order_res.scalar_one_or_none()
    if order is None:
        return None
    if order.status != OrderStatus.READY.value or order.assigned_rider_id is not None:
        return None

    active_existing = await _expire_stale_pending_for_order(db, order, now)
    if active_existing is not None:
        return active_existing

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

    # Cached surge snapshot (never modifies order price; priority scoring only)
    surge = await get_surge_snapshot(db, redis, use_cache=True)

    # Progressively expand the Redis GEOSEARCH window so high-density clusters can
    # discover farther eligible riders when the nearest candidates are full/offline,
    # while keeping queries strictly bounded by dispatch_candidate_hard_limit.
    initial_limit = max(1, settings.dispatch_max_candidates)
    hard_limit = max(initial_limit, settings.dispatch_candidate_hard_limit)

    best_rider: Rider | None = None
    best_distance_km: float | None = None
    best_score: float | None = None
    best_reserved_load: int = 0

    seen_rider_ids: set[str] = set()
    used_geo_any = False
    current_limit = initial_limit

    while True:
        geo_candidates = await _find_nearest_candidates(
            redis=redis,
            lat=order.restaurant_lat,
            lng=order.restaurant_lng,
            radius_km=settings.dispatch_search_radius_km,
            count=current_limit,
        )
        if geo_candidates:
            used_geo_any = True

        batch_to_check: list[tuple[str, float]] = []
        for rider_id, dist_km in geo_candidates:
            if rider_id in seen_rider_ids:
                continue
            seen_rider_ids.add(rider_id)
            if rider_id in excluded_rider_ids:
                continue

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
            batch_to_check.append((rider_id, dist_km))

        # Bulk-fetch and lock candidate rider rows in sorted ID order + bulk pending counts
        # to eliminate N+1 DB queries while staying strictly deadlock-free.
        if batch_to_check:
            cand_ids_sorted = sorted({rid for rid, _ in batch_to_check})
            riders_res = await db.execute(
                select(Rider)
                .where(Rider.id.in_(cand_ids_sorted))
                .order_by(Rider.id.asc())
                .with_for_update()
            )
            riders_by_id = {r.id: r for r in riders_res.scalars().all()}
            pending_counts = await _bulk_count_unexpired_pending_offers(db, cand_ids_sorted, now)

            for rider_id, dist_km in batch_to_check:
                if not surge.surge_active and best_rider is not None:
                    break

                rider = riders_by_id.get(rider_id)
                if rider is None:
                    await redis.zrem(RIDER_GEO_KEY, rider_id)
                    continue

                rider_last_seen = ensure_utc(rider.last_seen_at)
                if not rider.is_online or rider_last_seen is None or rider_last_seen < offline_cutoff:
                    rider.is_online = False
                    await redis.zrem(RIDER_GEO_KEY, rider.id)
                    continue

                reserved_load = rider.active_load + pending_counts.get(rider.id, 0)
                if reserved_load >= rider.capacity:
                    continue

                score = compute_candidate_priority_score(
                    distance_km=dist_km,
                    reserved_load=reserved_load,
                    capacity=rider.capacity,
                    surge=surge,
                    distance_penalty_km=settings.surge_distance_penalty_km,
                )
                if best_score is None or score < best_score:
                    best_rider = rider
                    best_distance_km = dist_km
                    best_score = score
                    best_reserved_load = reserved_load

        if best_rider is not None:
            break
        if len(geo_candidates) < current_limit or current_limit >= hard_limit:
            break
        current_limit = min(current_limit * 2, hard_limit)
        logger.debug("Expanding GEOSEARCH candidate window to %d for order=%s", current_limit, order.id)

    # Fallback: if Redis GEO returned no riders at all (cold cache), query online riders from PostgreSQL
    if best_rider is None and not used_geo_any:
        db_riders_res = await db.execute(
            select(Rider.id, Rider.last_lat, Rider.last_lng)
            .where(
                and_(
                    Rider.is_online.is_(True),
                    Rider.last_seen_at >= offline_cutoff,
                    Rider.active_load < Rider.capacity,
                )
            )
            .limit(hard_limit)
        )
        fallback: list[tuple[float, str]] = []
        for cand_id, cand_lat, cand_lng in db_riders_res.all():
            if cand_id in excluded_rider_ids or cand_lat is None or cand_lng is None:
                continue
            dist = haversine_km(order.restaurant_lat, order.restaurant_lng, cand_lat, cand_lng)
            if dist <= settings.dispatch_search_radius_km:
                fallback.append((dist, cand_id))
        fallback.sort(key=lambda pair: pair[0])

        # Lock fallback candidate riders in deterministic sorted ID order (preventing deadlocks),
        # bulk-count unexpired pending offers, then select best candidate by distance/surge score.
        if fallback:
            fallback_ids_sorted = sorted({cid for _, cid in fallback})
            fb_riders_res = await db.execute(
                select(Rider)
                .where(Rider.id.in_(fallback_ids_sorted))
                .order_by(Rider.id.asc())
                .with_for_update()
            )
            fb_riders_by_id = {r.id: r for r in fb_riders_res.scalars().all()}
            fb_pending_counts = await _bulk_count_unexpired_pending_offers(db, fallback_ids_sorted, now)

            for cand_id, dist_km in [(cid, d) for d, cid in fallback]:
                if not surge.surge_active and best_rider is not None:
                    break
                rider = fb_riders_by_id.get(cand_id)
                if rider is None:
                    continue
                rider_last_seen = ensure_utc(rider.last_seen_at)
                if not rider.is_online or rider_last_seen is None or rider_last_seen < offline_cutoff:
                    rider.is_online = False
                    continue
                reserved_load = rider.active_load + fb_pending_counts.get(rider.id, 0)
                if reserved_load >= rider.capacity:
                    continue
                score = compute_candidate_priority_score(
                    distance_km=dist_km,
                    reserved_load=reserved_load,
                    capacity=rider.capacity,
                    surge=surge,
                    distance_penalty_km=settings.surge_distance_penalty_km,
                )
                if best_score is None or score < best_score:
                    best_rider = rider
                    best_distance_km = dist_km
                    best_score = score
                    best_reserved_load = reserved_load

    order.dispatch_attempts += 1
    order.updated_at = now

    if best_rider is None:
        order.dispatch_retry_count = (order.dispatch_retry_count or 0) + 1
        cooldown_seconds = _compute_retry_cooldown_seconds(order.dispatch_retry_count)
        order.next_dispatch_retry_at = now + timedelta(seconds=cooldown_seconds)
        order.last_dispatch_error = "No eligible online riders within search radius"
        await db.commit()
        return None

    # Check if we can form a genuine compatible 2-order route batch.
    available_slots = best_rider.capacity - best_reserved_load
    partner_order = None
    route_eval = None
    batch_id: str | None = None

    if settings.batching_enabled and available_slots >= 2:
        cand_partner, cand_eval = await _find_compatible_batch_partner(db, order, best_rider.id, now)
        if cand_partner is not None and cand_eval is not None:
            # Lock the partner order safely to prevent concurrent batch/cancel races.
            # If cand_partner.id < order.id, use NOWAIT/SKIP LOCKED-style safety: re-query
            # with FOR UPDATE only if it wouldn't risk reversing lock order against another worker
            # holding cand_partner -> order.
            try:
                p_res = await db.execute(
                    select(Order)
                    .where(
                        Order.id == cand_partner.id,
                        Order.status == OrderStatus.READY.value,
                        Order.assigned_rider_id.is_(None),
                    )
                    .with_for_update(skip_locked=True)
                )
                locked_partner = p_res.scalar_one_or_none()
            except Exception:
                locked_partner = None

            if locked_partner is not None:
                # Re-check that partner still has no active PENDING offer after locking
                partner_active = await _expire_stale_pending_for_order(db, locked_partner, now)
                if partner_active is None:
                    partner_order = locked_partner
                    route_eval = cand_eval
                    batch_id = str(uuid.uuid4())

    expires_at = now + timedelta(seconds=settings.dispatch_offer_ttl_seconds)
    distance_rounded = round(best_distance_km, 3) if best_distance_km is not None else None
    batch_stops = route_eval.stops if (batch_id and route_eval) else None

    offer = DispatchOffer(
        order_id=order.id,
        rider_id=best_rider.id,
        batch_id=batch_id,
        batch_route_stops=batch_stops,
        status=OfferStatus.PENDING.value,
        distance_km=distance_rounded,
        expires_at=expires_at,
    )
    order.last_dispatch_error = None
    order.dispatch_retry_count = 0
    order.next_dispatch_retry_at = None
    db.add(offer)

    partner_offer: DispatchOffer | None = None
    if partner_order is not None and batch_id is not None and route_eval is not None:
        partner_order.dispatch_attempts += 1
        partner_order.last_dispatch_error = None
        partner_order.dispatch_retry_count = 0
        partner_order.next_dispatch_retry_at = None
        partner_order.updated_at = now
        partner_offer = DispatchOffer(
            order_id=partner_order.id,
            rider_id=best_rider.id,
            batch_id=batch_id,
            batch_route_stops=batch_stops,
            status=OfferStatus.PENDING.value,
            distance_km=distance_rounded,
            expires_at=expires_at,
        )
        db.add(partner_offer)

    await db.flush()

    event_details = {
        "offer_id": offer.id,
        "rider_id": best_rider.id,
        "distance_km": offer.distance_km,
        "expires_at": expires_at.isoformat(),
        "surge_active": surge.surge_active,
        "surge_multiplier": surge.surge_multiplier,
        "priority_score": round(best_score, 3) if best_score is not None else None,
    }
    if batch_id and partner_order and route_eval:
        event_details.update({
            "batch_id": batch_id,
            "batched_order_id": partner_order.id,
            "best_route": route_eval.best_route,
            "pickup_distance_km": route_eval.pickup_distance_km,
            "total_detour_km": route_eval.total_detour_km,
        })

    db.add(
        OrderEvent(
            order_id=order.id,
            event_type="OFFER_CREATED",
            from_status=order.status,
            to_status=order.status,
            actor_id=best_rider.id,
            actor_role="system_worker",
            details=event_details,
        )
    )
    if partner_order is not None and partner_offer is not None and batch_id is not None and route_eval is not None:
        db.add(
            OrderEvent(
                order_id=partner_order.id,
                event_type="OFFER_CREATED",
                from_status=partner_order.status,
                to_status=partner_order.status,
                actor_id=best_rider.id,
                actor_role="system_worker",
                details={
                    **event_details,
                    "offer_id": partner_offer.id,
                    "batched_order_id": order.id,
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
            "rider_id": best_rider.id,
            "batch_id": batch_id,
            "distance_km": offer.distance_km,
            "expires_at": expires_at.isoformat(),
            "surge_active": surge.surge_active,
        },
    )
    if partner_order is not None and partner_offer is not None:
        await publish_order_event(
            redis,
            partner_order.id,
            "dispatch_offer",
            {
                "order_id": partner_order.id,
                "offer_id": partner_offer.id,
                "rider_id": best_rider.id,
                "batch_id": batch_id,
                "distance_km": partner_offer.distance_km,
                "expires_at": expires_at.isoformat(),
                "surge_active": surge.surge_active,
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
                    batch_id=offer.batch_id,
                    batch_route_stops=offer.batch_route_stops,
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
    """Atomically accept a single-order offer or a linked 2-order batch offer.

    Strictly preserves deadlock-free lock order:
    Order(s) sorted by id -> Rider -> DispatchOffer(s) sorted by id.
    A batch either assigns ALL orders together or NONE (never partial).
    """
    settings = get_settings()
    now = utcnow()

    meta_res = await db.execute(
        select(DispatchOffer.id, DispatchOffer.order_id, DispatchOffer.rider_id, DispatchOffer.batch_id)
        .where(DispatchOffer.id == offer_id)
    )
    meta = meta_res.first()
    if meta is None:
        raise AppError(status_code=404, code="NOT_FOUND", message="Dispatch offer not found")

    _, primary_order_id, offer_rider_id, batch_id = meta
    if offer_rider_id != rider_id:
        raise AppError(status_code=403, code="FORBIDDEN", message="Offer does not belong to this rider")

    # Resolve all offers in this batch (or just the single offer)
    if batch_id is not None:
        b_res = await db.execute(
            select(DispatchOffer.id, DispatchOffer.order_id, DispatchOffer.rider_id)
            .where(DispatchOffer.batch_id == batch_id)
        )
        offer_meta_list = b_res.all()
        if any(r_id != rider_id for _, _, r_id in offer_meta_list):
            raise AppError(status_code=403, code="FORBIDDEN", message="Batch offer does not belong solely to this rider")
    else:
        offer_meta_list = [(offer_id, primary_order_id, offer_rider_id)]

    sorted_order_ids = sorted({o_id for _, o_id, _ in offer_meta_list})
    sorted_offer_ids = sorted({of_id for of_id, _, _ in offer_meta_list})

    # Lock Order(s) in deterministic sorted order
    locked_orders: dict[str, Order] = {}
    for oid in sorted_order_ids:
        o_res = await db.execute(select(Order).where(Order.id == oid).with_for_update())
        ord_row = o_res.scalar_one_or_none()
        if ord_row is None:
            await db.rollback()
            raise AppError(status_code=404, code="NOT_FOUND", message="Order not found")
        locked_orders[oid] = ord_row

    # Lock Rider
    rider_res = await db.execute(select(Rider).where(Rider.id == rider_id).with_for_update())
    rider = rider_res.scalar_one_or_none()
    if rider is None:
        await db.rollback()
        raise AppError(status_code=404, code="NOT_FOUND", message="Rider not found")

    if actor.role != UserRole.ADMIN.value and rider.user_id != actor.id:
        await db.rollback()
        raise AppError(status_code=403, code="FORBIDDEN", message="You can only accept your own offers")

    # Lock Offer(s) in deterministic sorted order
    locked_offers: list[DispatchOffer] = []
    for of_id in sorted_offer_ids:
        of_res = await db.execute(select(DispatchOffer).where(DispatchOffer.id == of_id).with_for_update())
        of_row = of_res.scalar_one_or_none()
        if of_row is None:
            await db.rollback()
            raise AppError(status_code=404, code="NOT_FOUND", message="Dispatch offer not found")
        locked_offers.append(of_row)

    # Validate every offer is PENDING and unexpired
    for of_row in locked_offers:
        if of_row.status != OfferStatus.PENDING.value:
            of_status = of_row.status
            of_id = of_row.id
            await db.rollback()
            raise AppError(
                status_code=409,
                code="OFFER_NOT_PENDING",
                message=f"Offer is no longer pending (status: {of_status})",
                details={"offer_status": of_status, "offer_id": of_id},
            )

    expired_any = [of_row for of_row in locked_offers if (ensure_utc(of_row.expires_at) is None or ensure_utc(of_row.expires_at) <= now)]
    if expired_any:
        first_exp = ensure_utc(expired_any[0].expires_at)
        for of_row in locked_offers:
            if of_row.status == OfferStatus.PENDING.value:
                of_row.status = OfferStatus.EXPIRED.value
                of_row.responded_at = now
                db.add(
                    OrderEvent(
                        order_id=of_row.order_id,
                        event_type="OFFER_EXPIRED",
                        actor_id=rider.id,
                        actor_role=actor.role,
                        details={"offer_id": of_row.id, "batch_id": batch_id, "reason": "late_accept_rejected"},
                    )
                )
        retry_ids = [
            oid
            for oid in sorted_order_ids
            if locked_orders[oid].status == OrderStatus.READY.value and locked_orders[oid].assigned_rider_id is None
        ]
        for oid in retry_ids:
            locked_orders[oid].next_dispatch_retry_at = None
            locked_orders[oid].dispatch_retry_count = 0
            enqueue_outbox_event(
                db,
                event_type="dispatch_ready",
                target_kind="stream",
                target_name=settings.dispatch_stream,
                order_id=oid,
                payload={"order_id": oid, "reason": "OFFER_EXPIRED"},
            )
        await db.commit()
        raise AppError(
            status_code=409,
            code="OFFER_EXPIRED",
            message="Offer has expired and can no longer be accepted",
            details={"expired_at": first_exp.isoformat() if first_exp else None},
        )

    # Validate every order in the batch is still READY and unassigned
    for oid in sorted_order_ids:
        ord_row = locked_orders[oid]
        if ord_row.assigned_rider_id is not None:
            assigned_to = ord_row.assigned_rider_id
            for of_row in locked_offers:
                of_row.status = OfferStatus.SUPERSEDED.value
                of_row.responded_at = now
            await db.commit()
            raise AppError(
                status_code=409,
                code="ORDER_ALREADY_ASSIGNED",
                message="Order has already been assigned to another rider",
                details={"order_id": oid, "assigned_rider_id": assigned_to},
            )
        if ord_row.status != OrderStatus.READY.value:
            ord_status = ord_row.status
            for of_row in locked_offers:
                of_row.status = OfferStatus.SUPERSEDED.value
                of_row.responded_at = now
            await db.commit()
            raise AppError(
                status_code=409,
                code="ORDER_NOT_READY",
                message=f"Order is not ready for assignment (status: {ord_status})",
                details={"order_id": oid, "status": ord_status},
            )

    batch_size = len(sorted_order_ids)
    current_active_load = rider.active_load
    current_capacity = rider.capacity
    if current_active_load + batch_size > current_capacity:
        await db.rollback()
        raise AppError(
            status_code=409,
            code="RIDER_AT_CAPACITY",
            message="Rider does not have enough capacity for this offer",
            details={"active_load": current_active_load, "capacity": current_capacity, "required_slots": batch_size},
        )

    # Atomic conditional updates inside ONE transaction (all-or-nothing)
    batch_stops = locked_offers[0].batch_route_stops if batch_id else None
    try:
        for seq_idx, oid in enumerate(sorted_order_ids, start=1):
            # Derive sequence from actual route stop order when available
            route_seq = seq_idx
            if batch_stops:
                for st in batch_stops:
                    if st.get("order_id") == oid and st.get("type") == "pickup":
                        route_seq = int(st.get("seq", seq_idx))
                        break
            order_upd = await db.execute(
                update(Order)
                .where(
                    Order.id == oid,
                    Order.status == OrderStatus.READY.value,
                    Order.assigned_rider_id.is_(None),
                )
                .values(
                    assigned_rider_id=rider.id,
                    assigned_at=now,
                    batch_id=batch_id,
                    batch_sequence=route_seq if batch_id else None,
                    batch_route_stops=batch_stops if batch_id else None,
                    updated_at=now,
                )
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
                Rider.active_load + batch_size <= Rider.capacity,
            )
            .values(active_load=Rider.active_load + batch_size, updated_at=now)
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

        for of_row in locked_offers:
            offer_upd = await db.execute(
                update(DispatchOffer)
                .where(
                    DispatchOffer.id == of_row.id,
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

        for of_row in locked_offers:
            await db.execute(
                update(DispatchOffer)
                .where(
                    DispatchOffer.order_id == of_row.order_id,
                    DispatchOffer.id != of_row.id,
                    DispatchOffer.status == OfferStatus.PENDING.value,
                )
                .values(status=OfferStatus.SUPERSEDED.value, responded_at=now)
                .execution_options(synchronize_session=False)
            )
            db.add(
                OrderEvent(
                    order_id=of_row.order_id,
                    event_type="RIDER_ASSIGNED",
                    from_status=OrderStatus.READY.value,
                    to_status=OrderStatus.READY.value,
                    actor_id=rider.id,
                    actor_role=actor.role,
                    details={
                        "offer_id": of_row.id,
                        "rider_id": rider.id,
                        "batch_id": batch_id,
                    },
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

    await db.refresh(rider)
    rider_coords = (rider.last_lat, rider.last_lng) if rider.last_lat is not None and rider.last_lng is not None else None

    for of_row in locked_offers:
        ord_row = locked_orders[of_row.order_id]
        eta = compute_order_eta_seconds(
            status=ord_row.status,
            restaurant_coords=(ord_row.restaurant_lat, ord_row.restaurant_lng),
            customer_coords=(ord_row.delivery_lat, ord_row.delivery_lng),
            rider_coords=rider_coords,
            speed_kmh=settings.rider_assumed_speed_kmh,
            prep_buffer_minutes=settings.prep_buffer_minutes,
        )
        await publish_order_event(
            redis,
            ord_row.id,
            "rider_assigned",
            {
                "order_id": ord_row.id,
                "status": ord_row.status,
                "assigned_rider_id": rider.id,
                "offer_id": of_row.id,
                "batch_id": batch_id,
                "eta_seconds": eta,
                "rider_location": (
                    {"rider_id": rider.id, "lat": rider.last_lat, "lng": rider.last_lng}
                    if rider_coords
                    else None
                ),
            },
        )

    return AcceptOfferResponse(
        offer_id=offer_id,
        order_id=primary_order_id,
        rider_id=rider.id,
        status="ACCEPTED",
        batch_id=batch_id,
        batched_order_ids=sorted_order_ids if batch_id else None,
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
    """Decline an offer (or linked batch) using the global lock order: Orders -> Rider -> Offers."""
    now = utcnow()
    meta_res = await db.execute(
        select(DispatchOffer.id, DispatchOffer.order_id, DispatchOffer.rider_id, DispatchOffer.batch_id)
        .where(DispatchOffer.id == offer_id)
    )
    meta = meta_res.first()
    if meta is None:
        raise AppError(status_code=404, code="NOT_FOUND", message="Dispatch offer not found")
    _, primary_order_id, offer_rider_id, batch_id = meta
    if offer_rider_id != rider_id:
        raise AppError(status_code=403, code="FORBIDDEN", message="Offer does not belong to this rider")

    if batch_id is not None:
        b_res = await db.execute(
            select(DispatchOffer.id, DispatchOffer.order_id)
            .where(DispatchOffer.batch_id == batch_id)
        )
        offer_meta_list = b_res.all()
    else:
        offer_meta_list = [(offer_id, primary_order_id)]

    sorted_order_ids = sorted({oid for _, oid in offer_meta_list})
    sorted_offer_ids = sorted({ofid for ofid, _ in offer_meta_list})

    # 1. Lock Orders (sorted)
    locked_orders_by_id: dict[str, Order] = {}
    for oid in sorted_order_ids:
        o_res = await db.execute(select(Order).where(Order.id == oid).with_for_update())
        ord_row = o_res.scalar_one_or_none()
        if ord_row is not None:
            locked_orders_by_id[oid] = ord_row

    # 2. Lock Rider
    rider_res = await db.execute(select(Rider).where(Rider.id == rider_id).with_for_update())
    rider = rider_res.scalar_one_or_none()
    if rider is None:
        await db.rollback()
        raise AppError(status_code=404, code="NOT_FOUND", message="Rider not found")
    if actor.role != UserRole.ADMIN.value and rider.user_id != actor.id:
        await db.rollback()
        raise AppError(status_code=403, code="FORBIDDEN", message="You can only decline your own offers")

    # 3. Lock Offers (sorted)
    of_res = await db.execute(
        select(DispatchOffer)
        .where(DispatchOffer.id.in_(sorted_offer_ids))
        .order_by(DispatchOffer.id.asc())
        .with_for_update()
    )
    offers = of_res.scalars().all()
    target = next((o for o in offers if o.id == offer_id), None)
    if target is None:
        await db.rollback()
        raise AppError(status_code=404, code="NOT_FOUND", message="Dispatch offer not found")
    if target.status != OfferStatus.PENDING.value:
        status_val = target.status
        await db.rollback()
        raise AppError(status_code=409, code="OFFER_NOT_PENDING", message=f"Offer status is already {status_val}")

    offers_to_decline = [o for o in offers if o.status == OfferStatus.PENDING.value]

    settings = get_settings()
    for of_row in offers_to_decline:
        of_row.status = OfferStatus.DECLINED.value
        of_row.responded_at = now
        ord_row = locked_orders_by_id.get(of_row.order_id)
        if ord_row and ord_row.status == OrderStatus.READY.value and ord_row.assigned_rider_id is None:
            ord_row.next_dispatch_retry_at = None
            ord_row.dispatch_retry_count = 0
            enqueue_outbox_event(
                db,
                event_type="dispatch_ready",
                target_kind="stream",
                target_name=settings.dispatch_stream,
                order_id=of_row.order_id,
                payload={"order_id": of_row.order_id, "reason": "OFFER_DECLINED"},
            )
        db.add(
            OrderEvent(
                order_id=of_row.order_id,
                event_type="OFFER_DECLINED",
                actor_id=rider.id,
                actor_role=actor.role,
                details={"offer_id": of_row.id, "batch_id": batch_id},
            )
        )
    await db.commit()
    return {"offer_id": offer_id, "status": "DECLINED", "batch_id": batch_id}


async def sweep_expired_offers(db: AsyncSession, redis: Redis) -> int:
    """Expire PENDING offers past expires_at (including batch siblings) safely.

    Follows the global lock order strictly (Orders sorted -> DispatchOffers sorted)
    so concurrent accepts or cancellations cannot deadlock or have an ACCEPTED offer
    overwritten as EXPIRED. Requeues surviving READY unassigned orders via outbox.
    """
    settings = get_settings()
    now = utcnow()

    # Step 1: Pre-read candidate expired offer metadata WITHOUT acquiring row locks.
    meta_res = await db.execute(
        select(DispatchOffer.id, DispatchOffer.order_id, DispatchOffer.batch_id)
        .where(
            DispatchOffer.status == OfferStatus.PENDING.value,
            DispatchOffer.expires_at <= now,
        )
        .order_by(DispatchOffer.expires_at.asc())
        .limit(200)
    )
    expired_meta = meta_res.all()
    if not expired_meta:
        return 0

    offer_ids: set[str] = {str(of_id) for of_id, _, _ in expired_meta}
    order_ids: set[str] = {str(o_id) for _, o_id, _ in expired_meta}
    batch_ids: set[str] = {str(b_id) for _, _, b_id in expired_meta if b_id is not None}

    if batch_ids:
        sib_res = await db.execute(
            select(DispatchOffer.id, DispatchOffer.order_id).where(
                DispatchOffer.batch_id.in_(batch_ids),
                DispatchOffer.status == OfferStatus.PENDING.value,
            )
        )
        for sib_of_id, sib_o_id in sib_res.all():
            offer_ids.add(str(sib_of_id))
            order_ids.add(str(sib_o_id))

    sorted_order_ids = sorted(order_ids)
    sorted_offer_ids = sorted(offer_ids)

    # Step 2: Lock affected Orders in sorted ID order.
    orders_res = await db.execute(
        select(Order)
        .where(Order.id.in_(sorted_order_ids))
        .order_by(Order.id.asc())
        .with_for_update()
    )
    orders_by_id = {o.id: o for o in orders_res.scalars().all()}

    # Step 3: Lock affected DispatchOffers in sorted ID order.
    offers_res = await db.execute(
        select(DispatchOffer)
        .where(DispatchOffer.id.in_(sorted_offer_ids))
        .order_by(DispatchOffer.id.asc())
        .with_for_update()
    )
    locked_offers = offers_res.scalars().all()

    # Re-verify status == PENDING under lock (never overwrite an ACCEPTED/DECLINED/SUPERSEDED offer).
    expired_count = 0
    order_ids_to_redispatch: set[str] = set()
    for offer in locked_offers:
        if offer.status != OfferStatus.PENDING.value:
            continue
        offer.status = OfferStatus.EXPIRED.value
        offer.responded_at = now
        expired_count += 1
        db.add(
            OrderEvent(
                order_id=offer.order_id,
                event_type="OFFER_EXPIRED",
                actor_id=offer.rider_id,
                actor_role="system_worker",
                details={"offer_id": offer.id, "batch_id": offer.batch_id},
            )
        )
        order_ids_to_redispatch.add(offer.order_id)

    if expired_count == 0:
        await db.rollback()
        return 0

    for order_id in sorted(order_ids_to_redispatch):
        ord_row = orders_by_id.get(order_id)
        if ord_row and ord_row.status == OrderStatus.READY.value and ord_row.assigned_rider_id is None:
            ord_row.next_dispatch_retry_at = None
            ord_row.dispatch_retry_count = 0
            enqueue_outbox_event(
                db,
                event_type="dispatch_ready",
                target_kind="stream",
                target_name=settings.dispatch_stream,
                order_id=order_id,
                payload={"order_id": order_id, "reason": "OFFER_EXPIRED"},
            )

    await db.commit()
    return expired_count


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
        select(Order)
        .where(
            Order.status == OrderStatus.READY.value,
            Order.assigned_rider_id.is_(None),
            or_(
                Order.next_dispatch_retry_at.is_(None),
                Order.next_dispatch_retry_at <= now,
            ),
        )
        .order_by(Order.next_dispatch_retry_at.asc().nullsfirst(), Order.ready_at.asc())
        .limit(100)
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
            enqueue_outbox_event(
                db,
                event_type="dispatch_ready",
                target_kind="stream",
                target_name=settings.dispatch_stream,
                order_id=order.id,
                payload={"order_id": order.id, "reason": "RETRY"},
            )
            to_enqueue.append(order.id)

    if to_enqueue:
        await db.commit()

    return len(to_enqueue)
