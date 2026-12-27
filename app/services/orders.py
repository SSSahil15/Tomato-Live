from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.errors import AppError
from app.geo import compute_order_eta_seconds
from app.models import DispatchOffer, Order, OrderEvent, Restaurant, Rider
from app.redis_client import enqueue_dispatch_order, publish_order_event, rider_last_seen_key
from app.schemas import CreateOrderRequest, OrderResponse, OrderStatusUpdateRequest, RiderLocationSnapshot
from app.security import Actor
from app.state_machine import OfferStatus, OrderStatus, UserRole, validate_transition


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _round_money(value: float) -> float:
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


async def get_rider_location_snapshot(
    db: AsyncSession,
    redis: Redis,
    rider_id: str | None,
) -> RiderLocationSnapshot | None:
    if not rider_id:
        return None
    pos = await redis.geopos("riders:geo", rider_id)
    last_seen = await redis.get(rider_last_seen_key(rider_id))
    if pos and pos[0] is not None:
        lng, lat = pos[0]
        return RiderLocationSnapshot(
            rider_id=rider_id,
            lat=float(lat),
            lng=float(lng),
            last_seen_at=last_seen,
        )
    rider = await db.get(Rider, rider_id)
    if rider and rider.last_lat is not None and rider.last_lng is not None:
        return RiderLocationSnapshot(
            rider_id=rider.id,
            lat=float(rider.last_lat),
            lng=float(rider.last_lng),
            last_seen_at=rider.last_seen_at.isoformat() if rider.last_seen_at else None,
        )
    return None


async def build_order_response(db: AsyncSession, redis: Redis, order: Order) -> OrderResponse:
    settings = get_settings()
    rider_loc = await get_rider_location_snapshot(db, redis, order.assigned_rider_id)
    rider_coords = (rider_loc.lat, rider_loc.lng) if rider_loc else None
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

    # Fast-path idempotency check
    existing = await db.execute(
        select(Order).where(
            Order.customer_id == actor.id,
            Order.idempotency_key == key,
        )
    )
    existing_order = existing.scalar_one_or_none()
    if existing_order is not None:
        return await build_order_response(db, redis, existing_order), False

    restaurant = await db.get(Restaurant, payload.restaurant_id)
    if restaurant is None:
        raise AppError(status_code=404, code="NOT_FOUND", message="Restaurant not found")
    if not restaurant.is_open:
        raise AppError(status_code=409, code="RESTAURANT_CLOSED", message="Restaurant is currently closed")

    items_json = [item.model_dump() for item in payload.items]
    raw_total = sum(item.quantity * item.unit_price for item in payload.items)
    total = _round_money(raw_total)

    order = Order(
        customer_id=actor.id,
        restaurant_id=restaurant.id,
        idempotency_key=key,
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
            details={"total": total, "idempotency_key": key},
        )
    )

    try:
        await db.commit()
        await db.refresh(order)
    except IntegrityError:
        # Handle concurrent duplicate POST with same (customer_id, idempotency_key)
        await db.rollback()
        existing = await db.execute(
            select(Order).where(
                Order.customer_id == actor.id,
                Order.idempotency_key == key,
            )
        )
        existing_order = existing.scalar_one_or_none()
        if existing_order is not None:
            return await build_order_response(db, redis, existing_order), False
        raise

    response = await build_order_response(db, redis, order)
    await publish_order_event(
        redis,
        order.id,
        "status_update",
        {
            "status": order.status,
            "payment_status": order.payment_status,
            "eta_seconds": response.eta_seconds,
        },
    )
    return response, True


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
    # Lock order row for safe concurrent state transitions
    result = await db.execute(select(Order).where(Order.id == order_id).with_for_update())
    order = result.scalar_one_or_none()
    if order is None:
        raise AppError(status_code=404, code="NOT_FOUND", message="Order not found")

    # Resolve acting entity id for ownership checks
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
        # Expire any pending dispatch offers
        offers_res = await db.execute(
            select(DispatchOffer).where(
                DispatchOffer.order_id == order.id,
                DispatchOffer.status == OfferStatus.PENDING.value,
            )
        )
        for offer in offers_res.scalars().all():
            offer.status = OfferStatus.SUPERSEDED.value
            offer.responded_at = now
        # Release rider capacity if assigned prior to pickup
        if order.assigned_rider_id and from_status == OrderStatus.READY.value:
            r_res = await db.execute(select(Rider).where(Rider.id == order.assigned_rider_id).with_for_update())
            rider = r_res.scalar_one_or_none()
            if rider and rider.active_load > 0:
                rider.active_load -= 1
                rider.updated_at = now
                from app.services.dispatch import reset_waiting_orders_retry_cooldown

                await reset_waiting_orders_retry_cooldown(db)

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

    await db.commit()
    await db.refresh(order)

    # IMPORTANT: Never dispatch synchronously in the HTTP request.
    # Enqueue to Redis Streams so the standalone async dispatch worker handles assignment.
    if to_status == OrderStatus.READY.value and order.assigned_rider_id is None:
        await enqueue_dispatch_order(redis, order.id, reason="READY")

    response = await build_order_response(db, redis, order)
    await publish_order_event(
        redis,
        order.id,
        "status_update",
        {
            "status": order.status,
            "from_status": from_status,
            "assigned_rider_id": order.assigned_rider_id,
            "eta_seconds": response.eta_seconds,
            "rider_location": response.rider_location.model_dump() if response.rider_location else None,
        },
    )
    return response
