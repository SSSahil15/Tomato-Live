from datetime import datetime, timezone
import time
from typing import Annotated
import uuid

from fastapi import APIRouter, Depends
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_db
from app.errors import AppError
from app.models import Restaurant, Rider, User
from app.redis_client import RIDER_GEO_KEY, get_redis, rider_last_seen_key, rider_meta_key
from app.schemas import EvalActorOut, EvalActorsRequest, EvalActorsResponse, EvalRiderOut
from app.security import create_access_token, hash_password

router = APIRouter(prefix="/api/eval", tags=["eval"])


@router.post("/actors", response_model=EvalActorsResponse)
async def create_eval_actors(
    payload: EvalActorsRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis)],
) -> EvalActorsResponse:
    settings = get_settings()
    if not settings.eval_mode:
        raise AppError(status_code=404, code="NOT_FOUND", message="Evaluation endpoint is disabled")

    batch_tag = uuid.uuid4().hex[:8]
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    now_ts = time.time()
    ttl_seconds = max(settings.rider_offline_after_seconds * 2, 120)

    # Precompute password hash once per eval call to stay fast under large batches (e.g. 100 riders)
    default_pw_hash = hash_password(f"eval-{batch_tag}")

    riders_out: list[EvalRiderOut] = []
    restaurants_out: list[EvalActorOut] = []
    customers_out: list[EvalActorOut] = []

    pipe = redis.pipeline(transaction=False)

    for i in range(payload.riders):
        user = User(
            email=f"eval-rider-{batch_tag}-{i}@tomato.test",
            name=f"Eval Rider {i + 1}",
            role="rider",
            password_hash=default_pw_hash,
        )
        db.add(user)
        await db.flush()

        # Small deterministic offset near the requested coordinate
        offset_lat = ((i % 10) - 5) * 0.0005
        offset_lng = ((i // 10) % 10 - 5) * 0.0005
        lat = payload.near.lat + offset_lat
        lng = payload.near.lng + offset_lng

        rider = Rider(
            user_id=user.id,
            name=user.name,
            capacity=payload.rider_capacity,
            active_load=0,
            is_online=True,
            last_lat=lat,
            last_lng=lng,
            last_seen_at=now,
        )
        db.add(rider)
        await db.flush()

        pipe.geoadd(RIDER_GEO_KEY, (lng, lat, rider.id))
        pipe.set(rider_last_seen_key(rider.id), now_iso, ex=ttl_seconds)
        pipe.hset(
            rider_meta_key(rider.id),
            mapping={
                "lat": str(lat),
                "lng": str(lng),
                "last_seen_ts": str(now_ts),
                "last_seen_at": now_iso,
            },
        )
        pipe.expire(rider_meta_key(rider.id), ttl_seconds)

        token = create_access_token(
            subject=user.id,
            role="rider",
            email=user.email,
            rider_id=rider.id,
        )
        riders_out.append(EvalRiderOut(id=rider.id, token=token, capacity=rider.capacity))

    for i in range(payload.restaurants):
        user = User(
            email=f"eval-rest-{batch_tag}-{i}@tomato.test",
            name=f"Eval Restaurant Owner {i + 1}",
            role="restaurant",
            password_hash=default_pw_hash,
        )
        db.add(user)
        await db.flush()

        restaurant = Restaurant(
            owner_user_id=user.id,
            name=f"Eval Restaurant {i + 1}",
            lat=payload.near.lat + (i % 5) * 0.0004,
            lng=payload.near.lng + (i // 5) * 0.0004,
            is_open=True,
        )
        db.add(restaurant)
        await db.flush()

        token = create_access_token(
            subject=user.id,
            role="restaurant",
            email=user.email,
            restaurant_id=restaurant.id,
        )
        restaurants_out.append(EvalActorOut(id=restaurant.id, token=token))

    for i in range(payload.customers):
        user = User(
            email=f"eval-cust-{batch_tag}-{i}@tomato.test",
            name=f"Eval Customer {i + 1}",
            role="customer",
            password_hash=default_pw_hash,
        )
        db.add(user)
        await db.flush()

        token = create_access_token(
            subject=user.id,
            role="customer",
            email=user.email,
        )
        customers_out.append(EvalActorOut(id=user.id, token=token))

    await db.commit()
    await pipe.execute()

    return EvalActorsResponse(
        riders=riders_out,
        restaurants=restaurants_out,
        customers=customers_out,
    )
