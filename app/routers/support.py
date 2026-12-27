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
    return await answer_support_question(db, redis, actor, payload.order_id, payload.question)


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
