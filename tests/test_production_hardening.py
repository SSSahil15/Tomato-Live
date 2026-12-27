import asyncio
import logging

from fastapi import APIRouter
from httpx import ASGITransport, AsyncClient
import pytest

from app.config import Settings, validate_production_security
from app.db import get_db
from app.main import create_app
from app.redis_client import ensure_stream_group, get_redis, worker_heartbeat_key
from app.worker import publish_worker_heartbeat, reclaim_stale_messages
from tests.conftest import create_signed_payment


def test_production_jwt_secret_validation():
    strong_wh = "whsec_live_" + "w" * 32
    strong_db = "postgresql+asyncpg://produser:S3cureDbPass!2026@db:5432/tomato_prod"
    strong_redis = "S3cureRedisPass!2026"
    # Development allows default secret
    dev = Settings(env="development", jwt_secret="change-me-in-production-super-secret-key-min-32-chars")
    validate_production_security(dev)

    # Production rejects empty, placeholder, and short secrets
    for bad_secret in (
        "",
        "short-secret",
        "change-me-in-production-super-secret-key-min-32-chars",
        "change-me-custom-value-that-is-over-32-characters-long",
    ):
        with pytest.raises(ValueError):
            validate_production_security(
                Settings(
                    env="production",
                    eval_mode=False,
                    jwt_secret=bad_secret,
                    payment_webhook_secret=strong_wh,
                    database_url=strong_db,
                    redis_password=strong_redis,
                )
            )

    # Production accepts strong secret (>=32 chars, non-placeholder)
    strong = Settings(
        env="production",
        eval_mode=False,
        jwt_secret="a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6q7r8s9t0",
        payment_webhook_secret=strong_wh,
        database_url=strong_db,
        redis_password=strong_redis,
    )
    validate_production_security(strong)


def test_cors_allowed_origins_parsing():
    cfg = Settings(allowed_origins="https://app.tomato.test, https://admin.tomato.test ")
    assert cfg.allowed_origins_list == ["https://app.tomato.test", "https://admin.tomato.test"]


@pytest.mark.asyncio
async def test_cors_does_not_combine_wildcard_with_credentials(monkeypatch):
    from app.config import get_settings

    monkeypatch.setenv("ALLOWED_ORIGINS", "*")
    get_settings.cache_clear()
    try:
        app = create_app()
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            res = await ac.get("/health", headers={"Origin": "https://evil.example"})
            assert res.status_code == 200
            assert res.headers.get("access-control-allow-credentials") != "true"
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_ready_endpoint_reports_ok_and_dependency_failures(client: AsyncClient, session_factory, fake_redis):
    # Healthy DB + Redis -> 200
    ok_res = await client.get("/ready")
    assert ok_res.status_code == 200
    assert ok_res.json() == {"status": "ready", "checks": {"database": "ok", "redis": "ok"}}

    # Simulate DB failure -> 503
    class FailingDB:
        async def execute(self, *_args, **_kwargs):
            raise RuntimeError("db down")

    app = create_app()

    async def override_bad_db():
        yield FailingDB()

    async def override_redis():
        return fake_redis

    app.dependency_overrides[get_db] = override_bad_db
    app.dependency_overrides[get_redis] = override_redis
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as ac:
        res = await ac.get("/ready")
        assert res.status_code == 503
        assert res.json()["checks"]["database"] == "unavailable"
        assert res.json()["checks"]["redis"] == "ok"

    # Simulate Redis failure -> 503
    class FailingRedis:
        async def ping(self):
            raise RuntimeError("redis down")

    app2 = create_app()

    async def override_good_db():
        async with session_factory() as session:
            yield session

    async def override_bad_redis():
        return FailingRedis()

    app2.dependency_overrides[get_db] = override_good_db
    app2.dependency_overrides[get_redis] = override_bad_redis
    async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://testserver") as ac:
        res = await ac.get("/ready")
        assert res.status_code == 503
        assert res.json()["checks"]["database"] == "ok"
        assert res.json()["checks"]["redis"] == "unavailable"


@pytest.mark.asyncio
async def test_unhandled_exception_logs_without_exposing_traceback(caplog):
    app = create_app()
    boom_router = APIRouter()

    @boom_router.get("/__test_boom")
    async def boom():
        raise RuntimeError("secret-internal-failure-details")

    app.include_router(boom_router)

    with caplog.at_level(logging.ERROR, logger="tomato.api.errors"):
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://testserver",
        ) as ac:
            res = await ac.get("/__test_boom")

    assert res.status_code == 500
    body = res.json()
    assert body["error"]["code"] == "INTERNAL_ERROR"
    assert "secret-internal-failure-details" not in res.text
    assert any("Unhandled exception" in rec.getMessage() for rec in caplog.records)


def test_worker_consumer_identity_resolution():
    default_cfg = Settings(dispatch_consumer=None)
    consumer = default_cfg.resolve_dispatch_consumer()
    assert consumer.startswith("worker-")
    assert len(consumer) > len("worker-")

    explicit_cfg = Settings(dispatch_consumer="worker-custom-9")
    assert explicit_cfg.resolve_dispatch_consumer() == "worker-custom-9"


@pytest.mark.asyncio
async def test_worker_heartbeat_written_with_ttl(fake_redis):
    await publish_worker_heartbeat(fake_redis, "worker-hb-test", ttl_seconds=30)
    key = worker_heartbeat_key("worker-hb-test")
    val = await fake_redis.get(key)
    ttl = await fake_redis.ttl(key)
    assert val is not None
    assert 1 <= ttl <= 30


@pytest.mark.asyncio
async def test_worker_reclaims_abandoned_pending_stream_message(client: AsyncClient, session_factory, fake_redis):
    # Create actors and a READY order
    actors = (
        await client.post(
            "/api/eval/actors",
            json={
                "riders": 1,
                "restaurants": 1,
                "customers": 1,
                "near": {"lat": 12.9716, "lng": 77.5946},
                "rider_capacity": 1,
            },
        )
    ).json()
    rider = actors["riders"][0]
    rest = actors["restaurants"][0]
    cust = actors["customers"][0]

    order = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "reclaim-ord-1"},
            json={
                "restaurant_id": rest["id"],
                "items": [{"name": "Idli", "quantity": 1, "unit_price": 100.0}],
                "delivery_lat": 12.98,
                "delivery_lng": 77.60,
            },
        )
    ).json()
    await create_signed_payment(client, order["id"], 100.0, event_id="evt_reclaim_1")
    await client.post(
        f"/api/orders/{order['id']}/status",
        headers={"Authorization": f"Bearer {rest['token']}"},
        json={"status": "ACCEPTED"},
    )
    await client.post(
        f"/api/orders/{order['id']}/status",
        headers={"Authorization": f"Bearer {rest['token']}"},
        json={"status": "READY"},
    )

    stream = "dispatch:orders:reclaim_test"
    group = "reclaim-group"
    await fake_redis.delete(stream)
    await ensure_stream_group(fake_redis, stream, group)
    await fake_redis.xadd(stream, {"order_id": order["id"], "reason": "READY"})

    # Simulate a crashed worker that read the message into PEL without calling XACK
    read_entries = await fake_redis.xreadgroup(group, "dead-worker", {stream: ">"}, count=1)
    assert len(read_entries) == 1

    await asyncio.sleep(0.05)

    # New healthy worker reclaims the abandoned message via XAUTOCLAIM
    reclaimed = await reclaim_stale_messages(
        redis=fake_redis,
        session_factory=session_factory,
        stream_name=stream,
        group_name=group,
        consumer_name="healthy-worker",
        min_idle_ms=10,
    )
    assert reclaimed == 1

    # Verify offer was actually created for the rider and PEL is now empty
    offers = await client.get(
        f"/api/riders/{rider['id']}/offers",
        headers={"Authorization": f"Bearer {rider['token']}"},
    )
    assert offers.status_code == 200
    assert any(o["order_id"] == order["id"] for o in offers.json()["offers"])

    pending = await fake_redis.xpending(stream, group)
    assert pending["pending"] == 0
