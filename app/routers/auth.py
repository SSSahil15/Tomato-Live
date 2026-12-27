from typing import Annotated

from fastapi import APIRouter, Depends, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.errors import AppError
from app.models import User
from app.schemas import LoginRequest, MeResponse, RegisterRequest, TokenResponse
from app.security import Actor, get_current_actor
from app.services.auth import login_user, register_user

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.post("/register", response_model=TokenResponse, status_code=status.HTTP_201_CREATED)
async def register(
    payload: RegisterRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> TokenResponse:
    return await register_user(db, payload)


@router.post("/token", response_model=TokenResponse)
async def token(
    payload: LoginRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> TokenResponse:
    return await login_user(db, payload)


@router.get("/me", response_model=MeResponse)
async def me(
    actor: Annotated[Actor, Depends(get_current_actor)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> MeResponse:
    result = await db.execute(select(User).where(User.id == actor.id))
    user = result.scalar_one_or_none()
    if user is None:
        raise AppError(status_code=404, code="NOT_FOUND", message="User not found")
    return MeResponse(
        id=user.id,
        email=user.email,
        name=user.name,
        role=user.role,
        rider_id=actor.rider_id,
        restaurant_id=actor.restaurant_id,
    )
