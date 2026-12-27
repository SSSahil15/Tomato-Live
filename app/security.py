from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import secrets
from typing import Annotated

from fastapi import Depends, HTTPException, Query, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
import jwt

from app.config import get_settings
from app.errors import AppError

bearer_scheme = HTTPBearer(auto_error=False)


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
    return f"pbkdf2_sha256${salt}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        scheme, salt, expected_hex = stored_hash.split("$", 2)
        if scheme != "pbkdf2_sha256":
            return False
    except ValueError:
        return False
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
    return hmac.compare_digest(dk.hex(), expected_hex)


@dataclass(frozen=True)
class Actor:
    id: str
    role: str
    email: str | None = None
    rider_id: str | None = None
    restaurant_id: str | None = None


def create_access_token(
    subject: str,
    role: str,
    email: str | None = None,
    rider_id: str | None = None,
    restaurant_id: str | None = None,
    expires_minutes: int | None = None,
) -> str:
    settings = get_settings()
    expire_mins = expires_minutes if expires_minutes is not None else settings.jwt_expire_minutes
    now = datetime.now(timezone.utc)
    payload: dict = {
        "sub": subject,
        "role": role,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=expire_mins)).timestamp()),
    }
    if email is not None:
        payload["email"] = email
    if rider_id is not None:
        payload["rider_id"] = rider_id
    if restaurant_id is not None:
        payload["restaurant_id"] = restaurant_id
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def decode_access_token(token: str) -> Actor:
    settings = get_settings()
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
    except jwt.ExpiredSignatureError as exc:
        raise AppError(status_code=401, code="TOKEN_EXPIRED", message="Authentication token has expired") from exc
    except jwt.PyJWTError as exc:
        raise AppError(status_code=401, code="INVALID_TOKEN", message="Invalid authentication token") from exc

    sub = payload.get("sub")
    role = payload.get("role")
    if not sub or not role:
        raise AppError(status_code=401, code="INVALID_TOKEN", message="Token missing required claims")

    return Actor(
        id=str(sub),
        role=str(role),
        email=payload.get("email"),
        rider_id=payload.get("rider_id"),
        restaurant_id=payload.get("restaurant_id"),
    )


async def get_current_actor(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
) -> Actor:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise AppError(status_code=401, code="UNAUTHORIZED", message="Missing or invalid Authorization header")
    return decode_access_token(credentials.credentials)


async def get_sse_actor(
    request: Request,
    token: str | None = Query(default=None, description="JWT token for EventSource clients"),
) -> Actor:
    auth_header = request.headers.get("Authorization")
    if auth_header and auth_header.lower().startswith("bearer "):
        raw_token = auth_header.split(" ", 1)[1].strip()
        if raw_token:
            return decode_access_token(raw_token)
    if token:
        return decode_access_token(token)
    raise HTTPException(status_code=401, detail="Missing authentication token")


def require_roles(*roles: str):
    allowed = set(roles)

    async def dependency(actor: Annotated[Actor, Depends(get_current_actor)]) -> Actor:
        if actor.role not in allowed:
            raise AppError(
                status_code=403,
                code="FORBIDDEN",
                message=f"Role '{actor.role}' cannot access this resource",
                details={"allowed_roles": sorted(allowed)},
            )
        return actor

    return dependency
