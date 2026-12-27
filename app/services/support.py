"""Deterministic tool-calling AI support and delay-reason classifier.

All answers are grounded strictly in real database/Redis tool results.
No order status, rider location, or ETA is ever fabricated.
"""
from datetime import datetime, timezone
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.errors import AppError
from app.geo import compute_order_eta_seconds, haversine_km
from app.models import DispatchOffer, Order, OrderEvent, Restaurant, Rider
from app.schemas import DelayClassification, SupportAskResponse, SupportToolCall
from app.security import Actor
from app.services.auth import ensure_utc
from app.services.orders import _ensure_order_access, get_rider_location_snapshot, sanitize_batch_payload
from app.state_machine import OrderStatus, PaymentStatus


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _seconds_between(start: datetime | None, end: datetime | None) -> int:
    s = ensure_utc(start)
    e = ensure_utc(end)
    if s is None or e is None:
        return 0
    return max(0, int((e - s).total_seconds()))


async def tool_get_order_details(db: AsyncSession, order: Order) -> dict[str, Any]:
    return {
        "order_id": order.id,
        "status": order.status,
        "payment_status": order.payment_status,
        "total": float(order.total),
        "currency": order.currency,
        "assigned_rider_id": order.assigned_rider_id,
        "dispatch_attempts": order.dispatch_attempts,
        "last_dispatch_error": order.last_dispatch_error,
        "created_at": order.created_at.isoformat() if order.created_at else None,
        "paid_at": order.paid_at.isoformat() if order.paid_at else None,
        "accepted_at": order.accepted_at.isoformat() if order.accepted_at else None,
        "ready_at": order.ready_at.isoformat() if order.ready_at else None,
        "assigned_at": order.assigned_at.isoformat() if order.assigned_at else None,
        "picked_up_at": order.picked_up_at.isoformat() if order.picked_up_at else None,
        "delivered_at": order.delivered_at.isoformat() if order.delivered_at else None,
        "cancelled_at": order.cancelled_at.isoformat() if order.cancelled_at else None,
    }


async def tool_get_order_timeline(
    db: AsyncSession,
    order_id: str,
    limit: int = 50,
    actor_role: str | None = None,
) -> dict[str, Any]:
    res = await db.execute(
        select(OrderEvent)
        .where(OrderEvent.order_id == order_id)
        .order_by(OrderEvent.created_at.asc())
        .limit(limit)
    )
    events = [
        {
            "event_type": ev.event_type,
            "from_status": ev.from_status,
            "to_status": ev.to_status,
            "actor_role": ev.actor_role,
            "created_at": ev.created_at.isoformat() if ev.created_at else None,
            "details": sanitize_batch_payload(ev.details, actor_role) if isinstance(ev.details, dict) else ev.details,
        }
        for ev in res.scalars().all()
    ]
    return {"event_count": len(events), "events": events}


async def tool_get_dispatch_attempts(db: AsyncSession, order_id: str, limit: int = 50) -> dict[str, Any]:
    res = await db.execute(
        select(DispatchOffer)
        .where(DispatchOffer.order_id == order_id)
        .order_by(DispatchOffer.created_at.asc())
        .limit(limit)
    )
    offers = res.scalars().all()
    status_counts: dict[str, int] = {}
    for offer in offers:
        status_counts[offer.status] = status_counts.get(offer.status, 0) + 1
    return {
        "total_offers": len(offers),
        "status_counts": status_counts,
        "offers": [
            {
                "offer_id": o.id,
                "rider_id": o.rider_id,
                "status": o.status,
                "distance_km": o.distance_km,
                "expires_at": o.expires_at.isoformat() if o.expires_at else None,
                "responded_at": o.responded_at.isoformat() if o.responded_at else None,
            }
            for o in offers
        ],
    }


async def tool_get_latest_rider_location(
    db: AsyncSession,
    redis: Redis,
    order: Order,
) -> dict[str, Any]:
    settings = get_settings()
    snap = await get_rider_location_snapshot(db, redis, order.assigned_rider_id)
    if snap is None:
        return {
            "has_rider": order.assigned_rider_id is not None,
            "rider_id": order.assigned_rider_id,
            "location": None,
            "distance_to_customer_km": None,
            "eta_seconds": compute_order_eta_seconds(
                status=order.status,
                restaurant_coords=(order.restaurant_lat, order.restaurant_lng),
                customer_coords=(order.delivery_lat, order.delivery_lng),
                rider_coords=None,
                speed_kmh=settings.rider_assumed_speed_kmh,
                prep_buffer_minutes=settings.prep_buffer_minutes,
            ),
        }

    dist_to_cust = haversine_km(snap.lat, snap.lng, order.delivery_lat, order.delivery_lng)
    rider_row = await db.get(Rider, snap.rider_id)
    last_seen_dt = ensure_utc(rider_row.last_seen_at) if rider_row else None
    stale_seconds = _seconds_between(last_seen_dt, utcnow()) if last_seen_dt else None
    # Never calculate a live rider ETA from stale or last-known coordinates.
    live_coords = None if snap.is_stale else (snap.lat, snap.lng)
    eta = compute_order_eta_seconds(
        status=order.status,
        restaurant_coords=(order.restaurant_lat, order.restaurant_lng),
        customer_coords=(order.delivery_lat, order.delivery_lng),
        rider_coords=live_coords,
        speed_kmh=settings.rider_assumed_speed_kmh,
        prep_buffer_minutes=settings.prep_buffer_minutes,
    )
    return {
        "has_rider": True,
        "rider_id": snap.rider_id,
        "location": {
            "lat": snap.lat,
            "lng": snap.lng,
            "last_seen_at": snap.last_seen_at,
            "is_stale": snap.is_stale,
            "location_source": snap.location_source,
        },
        "is_stale": snap.is_stale,
        "location_source": snap.location_source,
        "distance_to_customer_km": round(dist_to_cust, 2),
        "seconds_since_last_ping": stale_seconds,
        "eta_seconds": eta,
        "eta_source": "fallback" if snap.is_stale else "live",
    }


def tool_classify_delay_reason(
    order: Order,
    dispatch_info: dict[str, Any],
    location_info: dict[str, Any],
) -> DelayClassification:
    settings = get_settings()
    now = utcnow()
    reasons: list[str] = []
    details: dict[str, Any] = {}

    end_ref = order.delivered_at or order.cancelled_at or now
    elapsed = _seconds_between(order.created_at, end_ref)

    if order.status == OrderStatus.CANCELLED.value:
        return DelayClassification(
            is_delayed=False,
            primary_reason="ORDER_CANCELLED",
            reasons=["ORDER_CANCELLED"],
            severity="none",
            elapsed_seconds=elapsed,
            details={"cancelled_at": order.cancelled_at.isoformat() if order.cancelled_at else None},
        )

    if order.status == OrderStatus.DELIVERED.value:
        return DelayClassification(
            is_delayed=False,
            primary_reason="DELIVERED",
            reasons=[],
            severity="none",
            elapsed_seconds=elapsed,
            details={"delivered_at": order.delivered_at.isoformat() if order.delivered_at else None},
        )

    # Distinguish payment failed, payment pending within grace period, and delayed pending payment
    if order.status == OrderStatus.PLACED.value and order.payment_status == PaymentStatus.FAILED.value:
        reasons.append("PAYMENT_FAILED")
        details["payment_wait_seconds"] = _seconds_between(order.created_at, now)
    elif order.status == OrderStatus.PLACED.value and order.payment_status == PaymentStatus.PENDING.value:
        wait = _seconds_between(order.created_at, now)
        if wait >= settings.delay_payment_grace_seconds:
            reasons.append("PAYMENT_PENDING")
            details["payment_wait_seconds"] = wait

    # Check restaurant acceptance wait
    if order.status == OrderStatus.PLACED.value and order.payment_status == PaymentStatus.SUCCEEDED.value:
        wait = _seconds_between(order.paid_at or order.created_at, now)
        if wait >= settings.delay_accept_threshold_seconds:
            reasons.append("RESTAURANT_ACCEPTANCE_DELAY")
            details["restaurant_accept_wait_seconds"] = wait

    # Check restaurant preparation delay
    if order.status == OrderStatus.ACCEPTED.value:
        prep = _seconds_between(order.accepted_at or order.created_at, now)
        if prep >= settings.delay_ready_threshold_seconds:
            reasons.append("RESTAURANT_PREP_DELAY")
            details["prep_elapsed_seconds"] = prep

    # Check rider dispatch delay
    if order.status == OrderStatus.READY.value and order.assigned_rider_id is None:
        wait = _seconds_between(order.ready_at or order.created_at, now)
        status_counts = dispatch_info.get("status_counts", {})
        if status_counts.get("EXPIRED", 0) > 0:
            reasons.append("RIDER_OFFER_TIMEOUT")
            details["expired_offers"] = status_counts.get("EXPIRED", 0)
        if status_counts.get("DECLINED", 0) > 0:
            reasons.append("RIDER_DECLINED_OFFERS")
            details["declined_offers"] = status_counts.get("DECLINED", 0)
        if order.last_dispatch_error:
            reasons.append("NO_AVAILABLE_RIDERS")
            details["last_dispatch_error"] = order.last_dispatch_error
        elif wait >= settings.delay_dispatch_threshold_seconds and not reasons:
            reasons.append("RIDER_ASSIGNMENT_DELAY")
        details["dispatch_wait_seconds"] = wait

    # Check rider pickup/transit delay or silent rider
    if order.assigned_rider_id is not None and order.status in (OrderStatus.READY.value, OrderStatus.PICKED_UP.value):
        stale = location_info.get("seconds_since_last_ping")
        if stale is not None and stale > settings.rider_offline_after_seconds:
            reasons.append("RIDER_SIGNAL_LOST")
            details["seconds_since_last_ping"] = stale
        if order.status == OrderStatus.PICKED_UP.value:
            transit = _seconds_between(order.picked_up_at or order.assigned_at, now)
            if transit >= settings.delay_delivery_threshold_seconds:
                reasons.append("TRANSIT_DELAY")
                details["transit_elapsed_seconds"] = transit

    if not reasons:
        return DelayClassification(
            is_delayed=False,
            primary_reason="ON_TRACK",
            reasons=[],
            severity="none",
            elapsed_seconds=elapsed,
            details=details,
        )

    severity = "low"
    if any(r in ("NO_AVAILABLE_RIDERS", "RIDER_SIGNAL_LOST", "TRANSIT_DELAY") for r in reasons):
        severity = "high"
    elif any(r in ("RIDER_OFFER_TIMEOUT", "RESTAURANT_PREP_DELAY", "RESTAURANT_ACCEPTANCE_DELAY") for r in reasons):
        severity = "medium"

    return DelayClassification(
        is_delayed=True,
        primary_reason=reasons[0],
        reasons=reasons,
        severity=severity,
        elapsed_seconds=elapsed,
        details=details,
    )


def _format_eta(eta_seconds: int | None) -> str:
    if eta_seconds is None:
        return "currently unavailable"
    if eta_seconds <= 0:
        return "0 minutes"
    mins = max(1, round(eta_seconds / 60))
    return f"approximately {mins} minute{'s' if mins != 1 else ''}"


def _build_grounded_answer(
    question: str,
    order_details: dict[str, Any],
    location_info: dict[str, Any],
    delay: DelayClassification,
) -> str:
    status = order_details["status"]
    payment_status = order_details["payment_status"]
    eta_text = _format_eta(location_info.get("eta_seconds"))
    q = question.lower()

    reason_explanations = {
        "PAYMENT_FAILED": "Payment failed; please retry payment so the restaurant can accept the order.",
        "PAYMENT_PENDING": f"Payment status is {payment_status}; the restaurant can accept the order only after payment succeeds.",
        "RESTAURANT_ACCEPTANCE_DELAY": "The restaurant has not yet accepted the order after payment succeeded.",
        "RESTAURANT_PREP_DELAY": "The order is still being prepared by the restaurant beyond the expected prep window.",
        "RIDER_OFFER_TIMEOUT": "Previous rider dispatch offer(s) expired before acceptance, so dispatch is moving to the next eligible rider.",
        "RIDER_DECLINED_OFFERS": "One or more offered riders declined the order, so dispatch is searching for another rider.",
        "NO_AVAILABLE_RIDERS": "No eligible online riders with free capacity were found within the search radius.",
        "RIDER_ASSIGNMENT_DELAY": "The order is READY and waiting for a nearby rider to accept the dispatch offer.",
        "RIDER_SIGNAL_LOST": "The assigned rider has not sent a location update recently (silent past the 60s threshold).",
        "TRANSIT_DELAY": "The order has been in transit longer than the expected delivery window.",
        "ORDER_CANCELLED": "This order has been cancelled.",
        "DELIVERED": "This order has already been delivered.",
        "ON_TRACK": "No delay is currently detected based on recorded order timestamps.",
    }

    parts = [f"Order {order_details['order_id']} is currently in status {status} (payment: {payment_status})."]

    if status == OrderStatus.PICKED_UP.value and location_info.get("location"):
        loc = location_info["location"]
        dist = location_info.get("distance_to_customer_km")
        freshness = "last-known (stale)" if location_info.get("is_stale") else "last seen"
        parts.append(
            f"Rider {location_info['rider_id']} was {freshness} at ({loc['lat']:.5f}, {loc['lng']:.5f}), "
            f"{dist} km from the delivery address. Estimated arrival is {eta_text}."
        )
    elif status == OrderStatus.READY.value:
        if location_info.get("has_rider"):
            parts.append(f"Rider {location_info['rider_id']} is assigned and heading to pickup. Estimated arrival is {eta_text}.")
        else:
            parts.append("No rider is assigned yet; the dispatch worker is assigning the nearest available rider.")
    elif status in (OrderStatus.PLACED.value, OrderStatus.ACCEPTED.value):
        parts.append(f"Estimated arrival is {eta_text}.")
    elif status == OrderStatus.DELIVERED.value:
        parts.append(f"Delivered at {order_details.get('delivered_at')}.")
    elif status == OrderStatus.CANCELLED.value:
        parts.append(f"Cancelled at {order_details.get('cancelled_at')}.")

    # Include delay explanation if asked or if delayed
    if any(kw in q for kw in ("late", "delay", "slow", "why", "taking", "wait")) or delay.is_delayed:
        explanation = reason_explanations.get(delay.primary_reason, delay.primary_reason)
        parts.append(f"Delay classification: {delay.primary_reason} (severity: {delay.severity}). {explanation}")

    return " ".join(parts)


async def answer_support_question(
    db: AsyncSession,
    redis: Redis,
    actor: Actor,
    order_id: str,
    question: str,
) -> SupportAskResponse:
    order = await db.get(Order, order_id)
    if order is None:
        raise AppError(status_code=404, code="NOT_FOUND", message="Order not found")

    await _ensure_order_access(db, order, actor)

    tool_calls: list[SupportToolCall] = []

    details = await tool_get_order_details(db, order)
    tool_calls.append(SupportToolCall(tool="get_order_details", arguments={"order_id": order.id}, result=details))

    timeline = await tool_get_order_timeline(db, order.id, actor_role=actor.role)
    tool_calls.append(SupportToolCall(tool="get_order_timeline", arguments={"order_id": order.id}, result=timeline))

    dispatch_info = await tool_get_dispatch_attempts(db, order.id)
    tool_calls.append(SupportToolCall(tool="get_dispatch_attempts", arguments={"order_id": order.id}, result=dispatch_info))

    location_info = await tool_get_latest_rider_location(db, redis, order)
    tool_calls.append(SupportToolCall(tool="get_latest_rider_location", arguments={"order_id": order.id}, result=location_info))

    delay = tool_classify_delay_reason(order, dispatch_info, location_info)
    tool_calls.append(
        SupportToolCall(
            tool="classify_delay_reason",
            arguments={"order_id": order.id},
            result=delay.model_dump(),
        )
    )

    answer = _build_grounded_answer(question, details, location_info, delay)

    return SupportAskResponse(
        order_id=order.id,
        question=question,
        answer=answer,
        grounded=True,
        delay_classification=delay,
        tool_calls=tool_calls,
    )


async def list_delayed_orders_for_ops(
    db: AsyncSession,
    redis: Redis,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Query delayed active orders directly via SQL time thresholds and error flags (no N+1)."""
    from datetime import timedelta
    from sqlalchemy import and_, case, func, or_

    settings = get_settings()
    now = utcnow()
    pay_cutoff = now - timedelta(seconds=settings.delay_payment_grace_seconds)
    accept_cutoff = now - timedelta(seconds=settings.delay_accept_threshold_seconds)
    ready_cutoff = now - timedelta(seconds=settings.delay_ready_threshold_seconds)
    dispatch_cutoff = now - timedelta(seconds=settings.delay_dispatch_threshold_seconds)
    delivery_cutoff = now - timedelta(seconds=settings.delay_delivery_threshold_seconds)
    offline_cutoff = now - timedelta(seconds=settings.rider_offline_after_seconds)

    # Subqueries avoid loading arbitrary ON_TRACK orders ahead of genuinely delayed ones.
    orders_with_failed_offers = (
        select(DispatchOffer.order_id)
        .where(DispatchOffer.status.in_(["EXPIRED", "DECLINED"]))
        .scalar_subquery()
    )
    stale_rider_ids = (
        select(Rider.id)
        .where(Rider.last_seen_at.is_not(None), Rider.last_seen_at < offline_cutoff)
        .scalar_subquery()
    )

    delay_candidate_filter = or_(
        and_(Order.status == OrderStatus.PLACED.value, Order.payment_status == PaymentStatus.FAILED.value),
        and_(
            Order.status == OrderStatus.PLACED.value,
            Order.payment_status == PaymentStatus.PENDING.value,
            Order.created_at <= pay_cutoff,
        ),
        and_(
            Order.status == OrderStatus.PLACED.value,
            Order.payment_status == PaymentStatus.SUCCEEDED.value,
            func.coalesce(Order.paid_at, Order.created_at) <= accept_cutoff,
        ),
        and_(
            Order.status == OrderStatus.ACCEPTED.value,
            func.coalesce(Order.accepted_at, Order.created_at) <= ready_cutoff,
        ),
        and_(
            Order.status == OrderStatus.READY.value,
            Order.assigned_rider_id.is_(None),
            or_(
                Order.last_dispatch_error.is_not(None),
                func.coalesce(Order.ready_at, Order.created_at) <= dispatch_cutoff,
                Order.id.in_(orders_with_failed_offers),
            ),
        ),
        and_(
            Order.assigned_rider_id.is_not(None),
            Order.status.in_([OrderStatus.READY.value, OrderStatus.PICKED_UP.value]),
            or_(
                Order.assigned_rider_id.in_(stale_rider_ids),
                and_(
                    Order.status == OrderStatus.PICKED_UP.value,
                    func.coalesce(Order.picked_up_at, Order.assigned_at) <= delivery_cutoff,
                ),
            ),
        ),
    )

    priority_expr = case(
        (
            or_(
                Order.payment_status == PaymentStatus.FAILED.value,
                Order.last_dispatch_error.is_not(None),
            ),
            0,
        ),
        else_=1,
    )

    res = await db.execute(
        select(Order)
        .where(
            Order.status.notin_([OrderStatus.DELIVERED.value, OrderStatus.CANCELLED.value]),
            delay_candidate_filter,
        )
        .order_by(priority_expr.asc(), Order.created_at.asc())
        .limit(limit)
    )
    orders = res.scalars().all()
    if not orders:
        return []

    order_ids = [o.id for o in orders]
    rider_ids = sorted({o.assigned_rider_id for o in orders if o.assigned_rider_id})

    # Bulk offer status counts
    counts_res = await db.execute(
        select(DispatchOffer.order_id, DispatchOffer.status, func.count(DispatchOffer.id))
        .where(DispatchOffer.order_id.in_(order_ids))
        .group_by(DispatchOffer.order_id, DispatchOffer.status)
    )
    offer_counts_by_order: dict[str, dict[str, int]] = {}
    for oid, status_val, cnt in counts_res.all():
        offer_counts_by_order.setdefault(str(oid), {})[str(status_val)] = int(cnt)

    # Bulk rider last_seen fetch
    riders_by_id: dict[str, Rider] = {}
    if rider_ids:
        r_res = await db.execute(select(Rider).where(Rider.id.in_(rider_ids)))
        riders_by_id = {r.id: r for r in r_res.scalars().all()}

    now = utcnow()
    items: list[dict[str, Any]] = []
    for order in orders:
        dispatch_info = {"status_counts": offer_counts_by_order.get(order.id, {})}
        rider_row = riders_by_id.get(order.assigned_rider_id) if order.assigned_rider_id else None
        stale_seconds = (
            _seconds_between(ensure_utc(rider_row.last_seen_at), now)
            if rider_row and rider_row.last_seen_at
            else None
        )
        location_info = {
            "has_rider": order.assigned_rider_id is not None,
            "rider_id": order.assigned_rider_id,
            "seconds_since_last_ping": stale_seconds,
        }
        delay = tool_classify_delay_reason(order, dispatch_info, location_info)
        if delay.is_delayed:
            items.append(
                {
                    "order_id": order.id,
                    "status": order.status,
                    "payment_status": order.payment_status,
                    "assigned_rider_id": order.assigned_rider_id,
                    "delay_classification": delay.model_dump(),
                }
            )
    severity_rank = {"high": 0, "medium": 1, "low": 2, "none": 3}
    items.sort(
        key=lambda item: (
            severity_rank.get(item["delay_classification"]["severity"], 3),
            -item["delay_classification"]["elapsed_seconds"],
        )
    )
    return items[:limit]
