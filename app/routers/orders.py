from typing import Annotated

from fastapi import APIRouter, Depends, Header, Response, status
from fastapi.responses import StreamingResponse
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_db
from app.errors import AppError
from app.rate_limit import enforce_rate_limit
from app.redis_client import get_redis
from app.schemas import CreateOrderRequest, OrderResponse, OrderStatusUpdateRequest
from app.security import Actor, get_current_actor, get_sse_actor, require_roles
from app.services.orders import create_order, get_order_by_id, update_order_status
from app.services.tracking import stream_order_tracking

router = APIRouter(prefix="/api/orders", tags=["orders"])


@router.post("", response_model=OrderResponse, status_code=status.HTTP_201_CREATED)
async def create_order_endpoint(
    payload: CreateOrderRequest,
    response: Response,
    actor: Annotated[Actor, Depends(require_roles("customer", "admin"))],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> OrderResponse:
    if not idempotency_key:
        raise AppError(
            status_code=400,
            code="MISSING_IDEMPOTENCY_KEY",
            message="Idempotency-Key header is required",
        )
    settings = get_settings()
    await enforce_rate_limit(
        redis=redis,
        scope="orders_create",
        identifier=actor.id,
        limit=settings.rate_limit_orders_create,
        window_seconds=settings.rate_limit_orders_window_seconds,
    )
    order_resp, created = await create_order(db, redis, actor, payload, idempotency_key)
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    return order_resp


@router.get("/{order_id}", response_model=OrderResponse)
async def get_order_endpoint(
    order_id: str,
    actor: Annotated[Actor, Depends(get_current_actor)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis)],
) -> OrderResponse:
    return await get_order_by_id(db, redis, actor, order_id)


@router.post("/{order_id}/status", response_model=OrderResponse)
async def update_order_status_endpoint(
    order_id: str,
    payload: OrderStatusUpdateRequest,
    actor: Annotated[Actor, Depends(get_current_actor)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis)],
) -> OrderResponse:
    return await update_order_status(db, redis, actor, order_id, payload)


@router.get("/{order_id}/track")
async def track_order_sse_endpoint(
    order_id: str,
    actor: Annotated[Actor, Depends(get_sse_actor)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis)],
) -> StreamingResponse:
    # Verify access using the request-scoped DB session, then close it before streaming.
    await get_order_by_id(db, redis, actor, order_id)
    await db.close()
    generator = stream_order_tracking(None, redis, actor, order_id)
    return StreamingResponse(
        generator,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
