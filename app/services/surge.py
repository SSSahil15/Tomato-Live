"""Surge-aware demand detection and dispatch priority scoring.

Important: Surge mode ONLY affects dispatch prioritization (balancing load
across nearby available riders during demand spikes). It never changes
customer order totals, pricing, capacity limits, or locking guarantees.
"""
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import json
import logging

from redis.asyncio import Redis
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import DispatchOffer, Order, Rider
from app.state_machine import OfferStatus, OrderStatus

logger = logging.getLogger("tomato.surge")

SURGE_CACHE_KEY = "dispatch:surge_snapshot"
_last_surge_state: bool | None = None


@dataclass(frozen=True)
class SurgeSnapshot:
    surge_active: bool
    ready_unassigned_orders: int
    available_online_riders: int
    demand_supply_ratio: float
    surge_multiplier: float
    demand_window_seconds: int
    computed_at: str

    def to_dict(self) -> dict:
        return asdict(self)


def compute_candidate_priority_score(
    distance_km: float,
    reserved_load: int,
    capacity: int,
    surge: SurgeSnapshot,
    distance_penalty_km: float,
) -> float:
    """Compute candidate rider dispatch score (lower is better).

    - Normal demand: strictly ``distance_km`` (preserves nearest-rider selection).
    - Surge active: adds a bounded utilization penalty scaled by ``surge_multiplier``
      so high-demand spikes balance orders across nearby free riders without
      bypassing distance, online status, or capacity limits.
    """
    if not surge.surge_active or capacity <= 0:
        return distance_km
    utilization_ratio = min(1.0, max(0.0, reserved_load / capacity))
    surge_factor = max(0.0, surge.surge_multiplier - 1.0)
    return distance_km + (distance_penalty_km * utilization_ratio * surge_factor)


async def get_surge_snapshot(
    db: AsyncSession,
    redis: Redis,
    use_cache: bool = True,
) -> SurgeSnapshot:
    """Compute (or return cached) real-time demand-to-supply surge snapshot."""
    global _last_surge_state
    settings = get_settings()
    now = datetime.now(timezone.utc)

    if use_cache and settings.surge_cache_ttl_seconds > 0:
        try:
            cached = await redis.get(SURGE_CACHE_KEY)
            if cached:
                data = json.loads(cached)
                return SurgeSnapshot(**data)
        except Exception:
            pass

    if not settings.surge_enabled:
        snap = SurgeSnapshot(
            surge_active=False,
            ready_unassigned_orders=0,
            available_online_riders=0,
            demand_supply_ratio=0.0,
            surge_multiplier=1.0,
            demand_window_seconds=settings.surge_demand_window_seconds,
            computed_at=now.isoformat(),
        )
        return snap

    window_cutoff = now - timedelta(seconds=settings.surge_demand_window_seconds)
    offline_cutoff = now - timedelta(seconds=settings.rider_offline_after_seconds)

    # Production surge excludes simulation orders so load tests do not distort real demand.
    ready_count = int(
        (
            await db.execute(
                select(func.count(Order.id)).where(
                    Order.status == OrderStatus.READY.value,
                    Order.assigned_rider_id.is_(None),
                    Order.simulation_run_id.is_(None),
                    or_(Order.ready_at.is_(None), Order.ready_at >= window_cutoff),
                )
            )
        ).scalar_one()
        or 0
    )

    # Subtract active unexpired PENDING offer reservations from each rider's remaining capacity.
    pending_subq = (
        select(
            DispatchOffer.rider_id.label("rider_id"),
            func.count(DispatchOffer.id).label("pending_cnt"),
        )
        .where(
            DispatchOffer.status == OfferStatus.PENDING.value,
            DispatchOffer.expires_at > now,
        )
        .group_by(DispatchOffer.rider_id)
        .subquery()
    )
    avail_riders = int(
        (
            await db.execute(
                select(func.count(Rider.id))
                .outerjoin(pending_subq, Rider.id == pending_subq.c.rider_id)
                .where(
                    and_(
                        Rider.is_online.is_(True),
                        Rider.last_seen_at >= offline_cutoff,
                        (Rider.active_load + func.coalesce(pending_subq.c.pending_cnt, 0)) < Rider.capacity,
                    )
                )
            )
        ).scalar_one()
        or 0
    )

    if avail_riders == 0:
        ratio = float(ready_count) if ready_count > 0 else 0.0
    else:
        ratio = round(ready_count / avail_riders, 3)

    surge_active = (
        ready_count >= settings.surge_min_ready_orders
        and ratio >= settings.surge_ratio_threshold
    )

    if surge_active:
        excess = max(0.0, ratio - settings.surge_ratio_threshold)
        multiplier = round(
            min(1.0 + excess * 0.5, max(1.0, settings.surge_max_multiplier)),
            3,
        )
    else:
        multiplier = 1.0

    snap = SurgeSnapshot(
        surge_active=surge_active,
        ready_unassigned_orders=ready_count,
        available_online_riders=avail_riders,
        demand_supply_ratio=ratio,
        surge_multiplier=multiplier,
        demand_window_seconds=settings.surge_demand_window_seconds,
        computed_at=now.isoformat(),
    )

    if _last_surge_state is None or _last_surge_state != surge_active:
        logger.info(
            "Surge mode %s: ready=%d available_riders=%d ratio=%.2f multiplier=%.2f",
            "ACTIVATED" if surge_active else "NORMAL",
            ready_count,
            avail_riders,
            ratio,
            multiplier,
        )
        _last_surge_state = surge_active

    if settings.surge_cache_ttl_seconds > 0:
        try:
            await redis.set(SURGE_CACHE_KEY, json.dumps(snap.to_dict()), ex=settings.surge_cache_ttl_seconds)
        except Exception:
            pass

    return snap
