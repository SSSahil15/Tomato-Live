from typing import Annotated

from fastapi import APIRouter, Depends, Query
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_db
from app.rate_limit import enforce_rate_limit
from app.redis_client import get_redis
from app.schemas import SupportAskRequest, SupportAskResponse
from app.security import Actor, get_current_actor, require_roles
from app.services.support import answer_support_question, list_delayed_orders_for_ops
from app.services.surge import get_surge_snapshot

router = APIRouter(prefix="/api/support", tags=["support"])


@router.post("/ask", response_model=SupportAskResponse)
async def ask_support_endpoint(
    payload: SupportAskRequest,
    actor: Annotated[Actor, Depends(get_current_actor)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis)],
) -> SupportAskResponse:
    settings = get_settings()
    await enforce_rate_limit(
        redis=redis,
        scope="support_ask",
        identifier=actor.id,
        limit=settings.rate_limit_support_ask,
        window_seconds=settings.rate_limit_support_window_seconds,
    )
    return await answer_support_question(
        db,
        redis,
        actor,
        payload.order_id,
        payload.question,
        history=[m.model_dump() for m in payload.history],
    )


@router.get("/ops/delays")
async def ops_delays_endpoint(
    _: Annotated[Actor, Depends(require_roles("admin"))],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis)],
    limit: int = Query(default=100, ge=1, le=500),
) -> dict:
    delays = await list_delayed_orders_for_ops(db, redis, limit=limit)
    return {"count": len(delays), "orders": delays}


@router.get("/ops/surge")
async def ops_surge_endpoint(
    _: Annotated[Actor, Depends(require_roles("admin"))],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis)],
) -> dict:
    snap = await get_surge_snapshot(db, redis, use_cache=True)
    return snap.to_dict()


@router.get("/ops/metrics")
async def ops_metrics_endpoint(
    _: Annotated[Actor, Depends(require_roles("admin"))],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis)],
) -> dict:
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import func, select
    from app.models import DispatchOffer, OutboxEvent, Rider
    from app.redis_client import WORKER_HEARTBEAT_PREFIX
    from app.services.auth import ensure_utc

    settings = get_settings()
    now = datetime.now(timezone.utc)
    offline_cutoff = now - timedelta(seconds=settings.rider_offline_after_seconds)

    try:
        stream_length = int(await redis.xlen(settings.dispatch_stream))
    except Exception:
        stream_length = -1

    try:
        dlq_length = int(await redis.xlen(settings.dispatch_dlq_stream))
    except Exception:
        dlq_length = -1

    # Distinguish total stream length (XLEN) from real consumer-group pending count & lag.
    stream_pending: int | None = None
    stream_lag: int | None = None
    try:
        groups = await redis.xinfo_groups(settings.dispatch_stream)
        for grp in groups or []:
            grp_name = grp.get("name") if isinstance(grp, dict) else None
            if grp_name == settings.dispatch_group:
                if "pending" in grp and grp["pending"] is not None:
                    stream_pending = int(grp["pending"])
                if "lag" in grp and grp["lag"] is not None:
                    stream_lag = int(grp["lag"])
                break
    except Exception:
        pass

    if stream_pending is None:
        try:
            pend = await redis.xpending(settings.dispatch_stream, settings.dispatch_group)
            if isinstance(pend, dict) and pend.get("pending") is not None:
                stream_pending = int(pend["pending"])
        except Exception:
            pass

    redis_memory: dict[str, int | float | None] = {
        "used_memory_bytes": None,
        "maxmemory_bytes": None,
        "memory_utilization_ratio": None,
    }
    try:
        mem_info = await redis.info("memory")
        used = int(mem_info.get("used_memory", 0))
        max_mem = int(mem_info.get("maxmemory", 0))
        redis_memory = {
            "used_memory_bytes": used,
            "maxmemory_bytes": max_mem,
            "memory_utilization_ratio": round(used / max_mem, 4) if max_mem > 0 else None,
        }
    except Exception:
        pass

    worker_keys: list[str] = []
    try:
        async for key in redis.scan_iter(match=f"{WORKER_HEARTBEAT_PREFIX}*", count=50):
            worker_keys.append(str(key))
    except Exception:
        pass

    outbox_res = await db.execute(
        select(OutboxEvent.status, func.count(OutboxEvent.id)).group_by(OutboxEvent.status)
    )
    outbox_counts = {str(s): int(c) for s, c in outbox_res.all()}

    oldest_pending = (
        await db.execute(
            select(func.min(OutboxEvent.created_at)).where(OutboxEvent.status == "PENDING")
        )
    ).scalar_one_or_none()
    oldest_dt = ensure_utc(oldest_pending)
    oldest_age_seconds = max(0, int((now - oldest_dt).total_seconds())) if oldest_dt else 0

    stale_proc_cutoff = now - timedelta(seconds=settings.outbox_claim_timeout_seconds)
    oldest_processing = (
        await db.execute(
            select(func.min(func.coalesce(OutboxEvent.locked_at, OutboxEvent.created_at))).where(
                OutboxEvent.status == "PROCESSING"
            )
        )
    ).scalar_one_or_none()
    oldest_proc_dt = ensure_utc(oldest_processing)
    oldest_proc_age_seconds = max(0, int((now - oldest_proc_dt).total_seconds())) if oldest_proc_dt else 0

    stale_processing_count = int(
        (
            await db.execute(
                select(func.count(OutboxEvent.id)).where(
                    OutboxEvent.status == "PROCESSING",
                    func.coalesce(OutboxEvent.locked_at, OutboxEvent.created_at) <= stale_proc_cutoff,
                )
            )
        ).scalar_one()
        or 0
    )

    offer_counts_res = await db.execute(
        select(DispatchOffer.status, func.count(DispatchOffer.id)).group_by(DispatchOffer.status)
    )
    offer_counts = {str(s): int(c) for s, c in offer_counts_res.all()}

    online_riders = int(
        (
            await db.execute(
                select(func.count(Rider.id)).where(
                    Rider.is_online.is_(True),
                    Rider.last_seen_at >= offline_cutoff,
                )
            )
        ).scalar_one()
        or 0
    )
    stale_riders = int(
        (
            await db.execute(
                select(func.count(Rider.id)).where(
                    Rider.is_online.is_(True),
                    Rider.last_seen_at < offline_cutoff,
                )
            )
        ).scalar_one()
        or 0
    )

    surge = await get_surge_snapshot(db, redis, use_cache=True)

    return {
        "dispatch_stream_length": stream_length,
        "dispatch_stream_pending": stream_pending,
        "dispatch_stream_lag": stream_lag,
        "dispatch_dlq_length": dlq_length,
        "redis_memory": redis_memory,
        "active_workers": len(worker_keys),
        "worker_heartbeats": worker_keys,
        "outbox_counts": outbox_counts,
        "oldest_pending_outbox_age_seconds": oldest_age_seconds,
        "oldest_processing_outbox_age_seconds": oldest_proc_age_seconds,
        "stale_processing_outbox_count": stale_processing_count,
        "pending_offers": offer_counts.get("PENDING", 0),
        "expired_offers": offer_counts.get("EXPIRED", 0),
        "online_riders": online_riders,
        "stale_riders": stale_riders,
        "support_engine": (
            "groq"
            if settings.llm_provider.strip().lower() == "groq" and bool(settings.llm_api_key.strip())
            else "deterministic_rules"
        ),
        "surge": surge.to_dict(),
    }
