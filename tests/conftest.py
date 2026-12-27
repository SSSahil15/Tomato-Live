import hashlib
import hmac
import json
import os
import time

import fakeredis.aioredis
from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

# Configure test settings BEFORE importing app modules
os.environ["EVAL_MODE"] = "true"
os.environ["PAYMENT_WEBHOOK_SECRET"] = "whsec_aiopen_r2_test"
os.environ["PAYMENT_WEBHOOK_TOLERANCE_SECONDS"] = "300"
os.environ["JWT_SECRET"] = "test-jwt-secret-key-at-least-32-chars-long"
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
os.environ["DISPATCH_OFFER_TTL_SECONDS"] = "30"
os.environ["RIDER_OFFLINE_AFTER_SECONDS"] = "60"

from app.config import get_settings
from app.db import Base, get_db
from app.main import create_app
import app.models  # noqa: F401
from app.redis_client import get_redis, set_redis_client


def sign_webhook(raw_body: bytes, secret: str = "whsec_aiopen_r2_test", timestamp: int | None = None) -> str:
    ts = int(timestamp if timestamp is not None else time.time())
    signed = f"{ts}.".encode("utf-8") + raw_body
    sig = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


@pytest_asyncio.fixture()
async def db_engine(tmp_path):
    get_settings.cache_clear()
    db_file = tmp_path / "tomato_test.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_file}",
        connect_args={"timeout": 15},
        future=True,
    )
    async with engine.begin() as conn:
        await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
        await conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest_asyncio.fixture()
async def session_factory(db_engine):
    return async_sessionmaker(db_engine, expire_on_commit=False, class_=AsyncSession)


@pytest_asyncio.fixture()
async def db_session(session_factory):
    async with session_factory() as session:
        yield session


@pytest_asyncio.fixture()
async def fake_redis():
    client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    set_redis_client(client)
    yield client
    set_redis_client(None)
    await client.aclose()


@pytest_asyncio.fixture()
async def client(session_factory, fake_redis):
    app = create_app()

    async def override_get_db():
        async with session_factory() as session:
            yield session

    async def override_get_redis():
        return fake_redis

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_redis] = override_get_redis

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


async def create_signed_payment(client: AsyncClient, order_id: str, amount: float, event_id: str | None = None):
    payload = {
        "id": event_id or f"evt_{order_id}_{int(time.time() * 1000)}",
        "type": "payment.succeeded",
        "data": {"order_id": order_id, "amount": amount},
    }
    raw_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    sig = sign_webhook(raw_body)
    return await client.post(
        "/api/payments/webhook",
        content=raw_body,
        headers={"Content-Type": "application/json", "X-Signature": sig},
    )
