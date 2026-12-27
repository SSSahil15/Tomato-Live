from typing import Annotated

from fastapi import APIRouter, Depends, Header, Request
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_db
from app.rate_limit import enforce_rate_limit, extract_client_ip
from app.redis_client import get_redis
from app.schemas import PaymentWebhookResponse
from app.services.payments import process_payment_webhook

router = APIRouter(prefix="/api/payments", tags=["payments"])


@router.post("/webhook", response_model=PaymentWebhookResponse)
async def payment_webhook_endpoint(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis)],
    x_signature: Annotated[str | None, Header(alias="X-Signature")] = None,
) -> PaymentWebhookResponse:
    settings = get_settings()
    client_ip = extract_client_ip(request)
    await enforce_rate_limit(
        redis=redis,
        scope="payment_webhook",
        identifier=client_ip,
        limit=settings.rate_limit_payment_webhook,
        window_seconds=settings.rate_limit_webhook_window_seconds,
    )
    # Read EXACT raw bytes for HMAC-SHA256 verification; never re-serialize parsed JSON.
    raw_body = await request.body()
    return await process_payment_webhook(db, redis, raw_body, x_signature)
