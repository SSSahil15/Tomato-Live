from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import AppError
from app.models import Restaurant, Rider, User
from app.schemas import LoginRequest, RegisterRequest, TokenResponse
from app.security import create_access_token, hash_password, verify_password


def ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


async def register_user(db: AsyncSession, payload: RegisterRequest) -> TokenResponse:
    if payload.role == "admin":
        raise AppError(
            status_code=403,
            code="FORBIDDEN",
            message="Public registration cannot create administrator accounts",
        )

    existing = await db.execute(select(User).where(User.email == payload.email))
    if existing.scalar_one_or_none() is not None:
        raise AppError(status_code=409, code="EMAIL_EXISTS", message="An account with this email already exists")

    user = User(
        email=payload.email,
        name=payload.name,
        role=payload.role,
        password_hash=hash_password(payload.password),
    )
    db.add(user)
    await db.flush()

    rider_id: str | None = None
    restaurant_id: str | None = None

    if payload.role == "restaurant":
        restaurant = Restaurant(
            owner_user_id=user.id,
            name=payload.restaurant_name or payload.name,
            lat=payload.lat if payload.lat is not None else 12.9716,
            lng=payload.lng if payload.lng is not None else 77.5946,
        )
        db.add(restaurant)
        await db.flush()
        restaurant_id = restaurant.id
    elif payload.role == "rider":
        rider = Rider(
            user_id=user.id,
            name=payload.name,
            capacity=payload.rider_capacity,
            active_load=0,
            is_online=False,
        )
        db.add(rider)
        await db.flush()
        rider_id = rider.id

    await db.commit()

    token = create_access_token(
        subject=user.id,
        role=user.role,
        email=user.email,
        rider_id=rider_id,
        restaurant_id=restaurant_id,
    )
    return TokenResponse(
        access_token=token,
        user_id=user.id,
        role=user.role,
        rider_id=rider_id,
        restaurant_id=restaurant_id,
    )


async def login_user(db: AsyncSession, payload: LoginRequest) -> TokenResponse:
    email = payload.email.strip().lower()
    result = await db.execute(select(User).where(User.email == email))
    user = result.scalar_one_or_none()
    if user is None or not verify_password(payload.password, user.password_hash):
        raise AppError(status_code=401, code="INVALID_CREDENTIALS", message="Invalid email or password")

    if not user.is_active:
        raise AppError(status_code=403, code="ACCOUNT_DISABLED", message="User account is disabled")

    rider_id: str | None = None
    restaurant_id: str | None = None

    if user.role == "rider":
        r = await db.execute(select(Rider.id).where(Rider.user_id == user.id))
        rider_id = r.scalar_one_or_none()
    elif user.role == "restaurant":
        rest = await db.execute(select(Restaurant.id).where(Restaurant.owner_user_id == user.id))
        restaurant_id = rest.scalar_one_or_none()

    token = create_access_token(
        subject=user.id,
        role=user.role,
        email=user.email,
        rider_id=rider_id,
        restaurant_id=restaurant_id,
    )
    return TokenResponse(
        access_token=token,
        user_id=user.id,
        role=user.role,
        rider_id=rider_id,
        restaurant_id=restaurant_id,
    )
