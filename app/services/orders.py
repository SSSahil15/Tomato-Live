from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json

from redis.asyncio import Redis
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.errors import AppError
from app.geo import compute_order_eta_seconds
from app.models import DispatchOffer, Order, OrderEvent, Restaurant, Rider
from app.redis_client import order_track_channel, rider_last_seen_key
from app.schemas import CreateOrderRequest, OrderResponse, OrderStatusUpdateRequest, RiderLocationSnapshot
from app.security import Actor
from app.services.auth import ensure_utc
from app.services.outbox import enqueue_outbox_event
from app.state_machine import OfferStatus, OrderStatus, UserRole, validate_transition


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _compute_order_total(payload: CreateOrderRequest) -> Decimal:
    total = Decimal("0.00")
    for item in payload.items:
        total += Decimal(str(item.quantity)) * item.unit_price
    return total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def compute_idempotency_fingerprint(payload: CreateOrderRequest) -> str:
    """Deterministic SHA-256 fingerprint of an order creation request."""
    canonical = {
        "restaurant_id": payload.restaurant_id,
        "currency": payload.currency.upper(),
        "delivery_lat": payload.delivery_lat,
        "delivery_lng": payload.delivery_lng,
        "delivery_address": payload.delivery_address,
        "notes": payload.notes,
        "simulation_run_id": payload.simulation_run_id,
        "items": [
            {
                "name": item.name,
                "quantity": item.quantity,
                "unit_price": str(item.unit_price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
            }
            for item in payload.items
        ],
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


async def get_rider_location_snapshot(
    db: AsyncSession,
    redis: Redis,
    rider_id: str | None,
) -> RiderLocationSnapshot | None:
    if not rider_id:
        return None
    settings = get_settings()
    cutoff = utcnow() - timedelta(seconds=settings.rider_offline_after_seconds)

    pos = await redis.geopos("riders:geo", rider_id)
    last_seen = await redis.get(rider_last_seen_key(rider_id))
    if pos and pos[0] is not None:
        lng, lat = pos[0]
        # Missing or unparseable last_seen must NEVER be treated as a live location.
        is_stale = True
        if last_seen:
            try:
                ls_dt = ensure_utc(datetime.fromisoformat(last_seen.replace("Z", "+00:00")))
                is_stale = ls_dt is None or ls_dt < cutoff
            except ValueError:
                is_stale = True
        return RiderLocationSnapshot(
            rider_id=rider_id,
            lat=float(lat),
            lng=float(lng),
            last_seen_at=last_seen,
            is_stale=is_stale,
            location_source="last_known" if is_stale else "live",
        )

    rider = await db.get(Rider, rider_id)
    if rider and rider.last_lat is not None and rider.last_lng is not None:
        ls_dt = ensure_utc(rider.last_seen_at)
        is_stale = not rider.is_online or ls_dt is None or ls_dt < cutoff
        return RiderLocationSnapshot(
            rider_id=rider.id,
            lat=float(rider.last_lat),
            lng=float(rider.last_lng),
            last_seen_at=ls_dt.isoformat() if ls_dt else None,
            is_stale=is_stale,
            location_source="last_known" if is_stale else "live",
        )
    return None


async def build_order_response(db: AsyncSession, redis: Redis, order: Order) -> OrderResponse:
    settings = get_settings()
    rider_loc = await get_rider_location_snapshot(db, redis, order.assigned_rider_id)
    # Never treat stale/last-known coordinates as current live position for ETA
    rider_coords = (rider_loc.lat, rider_loc.lng) if (rider_loc and not rider_loc.is_stale) else None
    eta = compute_order_eta_seconds(
        status=order.status,
        restaurant_coords=(order.restaurant_lat, order.restaurant_lng),
        customer_coords=(order.delivery_lat, order.delivery_lng),
        rider_coords=rider_coords,
        speed_kmh=settings.rider_assumed_speed_kmh,
        prep_buffer_minutes=settings.prep_buffer_minutes,
    )
    return OrderResponse(
        id=order.id,
        customer_id=order.customer_id,
        restaurant_id=order.restaurant_id,
        assigned_rider_id=order.assigned_rider_id,
        status=order.status,
        payment_status=order.payment_status,
        total=float(order.total),
        currency=order.currency,
        items=order.items,
        delivery_address=order.delivery_address,
        delivery_lat=order.delivery_lat,
        delivery_lng=order.delivery_lng,
        restaurant_lat=order.restaurant_lat,
        restaurant_lng=order.restaurant_lng,
        eta_seconds=eta,
        rider_location=rider_loc,
        dispatch_attempts=order.dispatch_attempts,
        batch_id=order.batch_id,
        batch_sequence=order.batch_sequence,
        batch_route_stops=order.batch_route_stops,
        simulation_run_id=order.simulation_run_id,
        created_at=order.created_at,
        updated_at=order.updated_at,
        paid_at=order.paid_at,
        accepted_at=order.accepted_at,
        ready_at=order.ready_at,
        assigned_at=order.assigned_at,
        picked_up_at=order.picked_up_at,
        delivered_at=order.delivered_at,
        cancelled_at=order.cancelled_at,
    )


async def _ensure_order_access(db: AsyncSession, order: Order, actor: Actor) -> None:
    if actor.role == UserRole.ADMIN.value:
        return
    if actor.role == UserRole.CUSTOMER.value and order.customer_id == actor.id:
        return
    if actor.role == UserRole.RESTAURANT.value:
        restaurant = await db.get(Restaurant, order.restaurant_id)
        if restaurant and restaurant.owner_user_id == actor.id:
            return
    if actor.role == UserRole.RIDER.value:
        rider = await db.execute(select(Rider.id).where(Rider.user_id == actor.id))
        rider_id = rider.scalar_one_or_none()
        if rider_id and (order.assigned_rider_id == rider_id or actor.rider_id == order.assigned_rider_id):
            return
    raise AppError(status_code=403, code="FORBIDDEN", message="You do not have access to this order")


def _validate_idempotency_match(existing_order: Order, fingerprint: str) -> None:
    if existing_order.idempotency_fingerprint and existing_order.idempotency_fingerprint != fingerprint:
        raise AppError(
            status_code=409,
            code="IDEMPOTENCY_KEY_REUSED",
            message="Idempotency-Key was already used with a different request payload",
        )


async def create_order(
    db: AsyncSession,
    redis: Redis,
    actor: Actor,
    payload: CreateOrderRequest,
    idempotency_key: str,
) -> tuple[OrderResponse, bool]:
    key = idempotency_key.strip()
    if not key:
        raise AppError(status_code=400, code="MISSING_IDEMPOTENCY_KEY", message="Idempotency-Key header is required")

    fingerprint = compute_idempotency_fingerprint(payload)

    # Fast-path idempotency check
    existing = await db.execute(
        select(Order).where(
            Order.customer_id == actor.id,
            Order.idempotency_key == key,
        )
    )
    existing_order = existing.scalar_one_or_none()
    if existing_order is not None:
        _validate_idempotency_match(existing_order, fingerprint)
        return await build_order_response(db, redis, existing_order), False

    restaurant = await db.get(Restaurant, payload.restaurant_id)
    if restaurant is None:
        raise AppError(status_code=404, code="NOT_FOUND", message="Restaurant not found")
    if not restaurant.is_open:
        raise AppError(status_code=409, code="RESTAURANT_CLOSED", message="Restaurant is currently closed")

    items_json = [
        {
            "name": item.name,
            "quantity": item.quantity,
            "unit_price": str(item.unit_price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
        }
        for item in payload.items
    ]
    total = _compute_order_total(payload)

    order = Order(
        customer_id=actor.id,
        restaurant_id=restaurant.id,
        idempotency_key=key,
        idempotency_fingerprint=fingerprint,
        status=OrderStatus.PLACED.value,
        payment_status="PENDING",
        items=items_json,
        total=total,
        currency=payload.currency.upper(),
        delivery_address=payload.delivery_address,
        delivery_lat=payload.delivery_lat,
        delivery_lng=payload.delivery_lng,
        restaurant_lat=restaurant.lat,
        restaurant_lng=restaurant.lng,
        notes=payload.notes,
        simulation_run_id=payload.simulation_run_id,
    )
    db.add(order)
    await db.flush()
    db.add(
        OrderEvent(
            order_id=order.id,
            event_type="ORDER_CREATED",
            from_status=None,
            to_status=OrderStatus.PLACED.value,
            actor_id=actor.id,
            actor_role=actor.role,
            details={"total": str(total), "idempotency_key": key},
        )
    )
    enqueue_outbox_event(
        db,
        event_type="status_update",
        target_kind="pubsub",
        target_name=order_track_channel(order.id),
        order_id=order.id,
        payload={
            "order_id": order.id,
            "status": order.status,
            "payment_status": order.payment_status,
        },
    )

    try:
        await db.commit()
        await db.refresh(order)
    except IntegrityError:
        await db.rollback()
        existing = await db.execute(
            select(Order).where(
                Order.customer_id == actor.id,
                Order.idempotency_key == key,
            )
        )
        existing_order = existing.scalar_one_or_none()
        if existing_order is not None:
            _validate_idempotency_match(existing_order, fingerprint)
            return await build_order_response(db, redis, existing_order), False
        raise

    # Transactional outbox row is the single reliable publisher for order_created status_update.
    return await build_order_response(db, redis, order), True


async def get_order_by_id(
    db: AsyncSession,
    redis: Redis,
    actor: Actor,
    order_id: str,
) -> OrderResponse:
    order = await db.get(Order, order_id)
    if order is None:
        raise AppError(status_code=404, code="NOT_FOUND", message="Order not found")
    await _ensure_order_access(db, order, actor)
    return await build_order_response(db, redis, order)


async def update_order_status(
    db: AsyncSession,
    redis: Redis,
    actor: Actor,
    order_id: str,
    payload: OrderStatusUpdateRequest,
) -> OrderResponse:
    settings = get_settings()

    # Pre-read any related batch IDs & sibling order IDs WITHOUT acquiring row locks so that
    # when cancelling a batched order we always lock:
    #   1. All affected Orders (sorted by id ASC)
    #   2. All affected Riders (sorted by id ASC)
    #   3. All affected DispatchOffers in one query (sorted by id ASC)
    batch_ids_hint: set[str] = set()
    affected_order_ids: set[str] = {order_id}
    if payload.status == OrderStatus.CANCELLED.value:
        meta_offers = await db.execute(
            select(DispatchOffer.batch_id).where(
                DispatchOffer.order_id == order_id,
                DispatchOffer.status == OfferStatus.PENDING.value,
                DispatchOffer.batch_id.is_not(None),
            )
        )
        batch_ids_hint = {str(b) for b in meta_offers.scalars().all() if b is not None}
        if batch_ids_hint:
            sib_ids_res = await db.execute(
                select(DispatchOffer.order_id).where(
                    DispatchOffer.batch_id.in_(batch_ids_hint),
                    DispatchOffer.status == OfferStatus.PENDING.value,
                )
            )
            affected_order_ids.update(str(oid) for oid in sib_ids_res.scalars().all())

    sorted_order_ids = sorted(affected_order_ids)
    locked_orders_res = await db.execute(
        select(Order)
        .where(Order.id.in_(sorted_order_ids))
        .order_by(Order.id.asc())
        .with_for_update()
    )
    locked_orders_by_id = {o.id: o for o in locked_orders_res.scalars().all()}
    order = locked_orders_by_id.get(order_id)
    if order is None:
        await db.rollback()
        raise AppError(status_code=404, code="NOT_FOUND", message="Order not found")

    effective_actor_id = actor.id
    if actor.role == UserRole.RESTAURANT.value:
        restaurant = await db.get(Restaurant, order.restaurant_id)
        if restaurant is None or restaurant.owner_user_id != actor.id:
            raise AppError(status_code=403, code="FORBIDDEN", message="You can only manage orders for your own restaurant")
    elif actor.role == UserRole.CUSTOMER.value:
        if order.customer_id != actor.id:
            raise AppError(status_code=403, code="FORBIDDEN", message="You can only manage your own orders")
    elif actor.role == UserRole.RIDER.value:
        rider_res = await db.execute(select(Rider.id).where(Rider.user_id == actor.id))
        rider_id = rider_res.scalar_one_or_none()
        if rider_id is None:
            raise AppError(status_code=403, code="FORBIDDEN", message="Rider profile not found")
        effective_actor_id = rider_id

    from_status = order.status
    to_status = payload.status

    validate_transition(
        current_status=from_status,
        target_status=to_status,
        actor_role=actor.role,
        payment_status=order.payment_status,
        actor_id=effective_actor_id,
        assigned_rider_id=order.assigned_rider_id,
    )

    now = utcnow()
    order.status = to_status
    order.updated_at = now

    if to_status == OrderStatus.ACCEPTED.value:
        order.accepted_at = now
    elif to_status == OrderStatus.READY.value:
        order.ready_at = now
        order.next_dispatch_retry_at = None
        order.dispatch_retry_count = 0
        if order.assigned_rider_id is None:
            enqueue_outbox_event(
                db,
                event_type="dispatch_ready",
                target_kind="stream",
                target_name=settings.dispatch_stream,
                order_id=order.id,
                payload={"order_id": order.id, "reason": "READY"},
            )
    elif to_status == OrderStatus.PICKED_UP.value:
        order.picked_up_at = now
    elif to_status == OrderStatus.DELIVERED.value:
        order.delivered_at = now
        if order.assigned_rider_id:
            r_res = await db.execute(select(Rider).where(Rider.id == order.assigned_rider_id).with_for_update())
            rider = r_res.scalar_one_or_none()
            if rider and rider.active_load > 0:
                rider.active_load -= 1
                rider.updated_at = now
                from app.services.dispatch import reset_waiting_orders_retry_cooldown

                await reset_waiting_orders_retry_cooldown(db)
    elif to_status == OrderStatus.CANCELLED.value:
        order.cancelled_at = now

        # Step 2: Lock Rider (if freeing capacity) strictly after Orders and before Offers.
        if order.assigned_rider_id and from_status == OrderStatus.READY.value:
            r_res = await db.execute(select(Rider).where(Rider.id == order.assigned_rider_id).with_for_update())
            rider = r_res.scalar_one_or_none()
            if rider and rider.active_load > 0:
                rider.active_load -= 1
                rider.updated_at = now
                from app.services.dispatch import reset_waiting_orders_retry_cooldown

                await reset_waiting_orders_retry_cooldown(db)

        # Step 3: Lock ALL affected pending DispatchOffers in ONE query ordered by id ASC.
        offer_filter = DispatchOffer.order_id == order.id
        if batch_ids_hint:
            offer_filter = or_(offer_filter, DispatchOffer.batch_id.in_(batch_ids_hint))

        offers_res = await db.execute(
            select(DispatchOffer)
            .where(offer_filter, DispatchOffer.status == OfferStatus.PENDING.value)
            .order_by(DispatchOffer.id.asc())
            .with_for_update()
        )
        all_offers_to_supersede = offers_res.scalars().all()

        surviving_sibling_ids: set[str] = set()
        for off in all_offers_to_supersede:
            off.status = OfferStatus.SUPERSEDED.value
            off.responded_at = now
            if off.order_id != order.id:
                surviving_sibling_ids.add(off.order_id)

        # Requeue surviving READY unassigned batch sibling(s) strictly via transactional outbox.
        for sib_id in sorted(surviving_sibling_ids):
            sib_order = locked_orders_by_id.get(sib_id)
            if sib_order and sib_order.status == OrderStatus.READY.value and sib_order.assigned_rider_id is None:
                sib_order.next_dispatch_retry_at = None
                sib_order.dispatch_retry_count = 0
                enqueue_outbox_event(
                    db,
                    event_type="dispatch_ready",
                    target_kind="stream",
                    target_name=settings.dispatch_stream,
                    order_id=sib_id,
                    payload={"order_id": sib_id, "reason": "BATCH_SIBLING_CANCELLED"},
                )
                db.add(
                    OrderEvent(
                        order_id=sib_id,
                        event_type="BATCH_OFFER_CANCELLED",
                        actor_id=effective_actor_id,
                        actor_role=actor.role,
                        details={"cancelled_order_id": order.id},
                    )
                )

    db.add(
        OrderEvent(
            order_id=order.id,
            event_type="STATUS_CHANGED",
            from_status=from_status,
            to_status=to_status,
            actor_id=effective_actor_id,
            actor_role=actor.role,
            details={"reason": payload.reason} if payload.reason else {},
        )
    )

    status_outbox_payload = {
        "order_id": order.id,
        "status": order.status,
        "from_status": from_status,
        "assigned_rider_id": order.assigned_rider_id,
    }
    enqueue_outbox_event(
        db,
        event_type="status_update",
        target_kind="pubsub",
        target_name=order_track_channel(order.id),
        order_id=order.id,
        payload=status_outbox_payload,
    )

    await db.commit()
    await db.refresh(order)

    # Transactional outbox is the single reliable publisher for dispatch_ready & status_update.
    return await build_order_response(db, redis, order)
