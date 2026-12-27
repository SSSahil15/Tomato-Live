from typing import Annotated

from fastapi import APIRouter, Depends
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_db
from app.rate_limit import enforce_rate_limit
from app.redis_client import get_redis
from app.schemas import (
    AcceptOfferResponse,
    RiderLocationUpdateRequest,
    RiderLocationUpdateResponse,
    RiderOffersResponse,
)
from app.security import Actor, require_roles
from app.services.dispatch import accept_offer, decline_offer, get_rider_offers
from app.services.locations import record_rider_location

router = APIRouter(prefix="/api/riders", tags=["riders"])


@router.post("/{rider_id}/location", response_model=RiderLocationUpdateResponse)
async def update_rider_location_endpoint(
    rider_id: str,
    payload: RiderLocationUpdateRequest,
    actor: Annotated[Actor, Depends(require_roles("rider", "admin"))],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis)],
) -> RiderLocationUpdateResponse:
    settings = get_settings()
    # Key by authenticated caller identity (actor.id) so one rider cannot exhaust
    # another rider's rate-limit bucket by targeting their rider_id.
    await enforce_rate_limit(
        redis=redis,
        scope="rider_location",
        identifier=actor.id,
        limit=settings.rate_limit_rider_location,
        window_seconds=settings.rate_limit_rider_location_window_seconds,
    )
    return await record_rider_location(db, redis, rider_id, payload, actor=actor, enforce_auth=True)


@router.get("/{rider_id}/offers", response_model=RiderOffersResponse)
async def list_rider_offers_endpoint(
    rider_id: str,
    actor: Annotated[Actor, Depends(require_roles("rider", "admin"))],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> RiderOffersResponse:
    return await get_rider_offers(db, rider_id, actor)


@router.post("/{rider_id}/offers/{offer_id}/accept", response_model=AcceptOfferResponse)
async def accept_offer_endpoint(
    rider_id: str,
    offer_id: str,
    actor: Annotated[Actor, Depends(require_roles("rider", "admin"))],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis)],
) -> AcceptOfferResponse:
    return await accept_offer(db, redis, rider_id, offer_id, actor)


@router.post("/{rider_id}/offers/{offer_id}/decline")
async def decline_offer_endpoint(
    rider_id: str,
    offer_id: str,
    actor: Annotated[Actor, Depends(require_roles("rider", "admin"))],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis)],
) -> dict:
    return await decline_offer(db, redis, rider_id, offer_id, actor)
