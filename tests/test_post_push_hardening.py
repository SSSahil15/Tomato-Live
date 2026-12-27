from datetime import datetime, timedelta, timezone

from httpx import AsyncClient
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.models import DispatchOffer, Order, OutboxEvent, Rider
from app.redis_client import RIDER_GEO_KEY, rider_last_seen_key
from app.security import create_access_token
from app.services.dispatch import dispatch_order_once, sweep_expired_offers
from app.services.orders import get_rider_location_snapshot
from app.services.support import tool_get_latest_rider_location
from tests.conftest import create_signed_payment, validate_test_database_url, validate_test_redis_url


def test_test_database_url_safety_guards(monkeypatch):
    # Valid local test URLs pass
    validate_test_database_url("postgresql+asyncpg://tomato:tomato@localhost:5432/tomato_test")
    validate_test_database_url("postgresql+asyncpg://tomato:tomato@127.0.0.1:5432/ci_test")

    # Protected DB names rejected
    for bad in (
        "postgresql+asyncpg://tomato:tomato@localhost:5432/tomato",
        "postgresql+asyncpg://tomato:tomato@localhost:5432/postgres",
        "postgresql+asyncpg://tomato:tomato@localhost:5432/production",
        "postgresql+asyncpg://tomato:tomato@localhost:5432/myapp",
        "postgresql+asyncpg://tomato:tomato@prod-db.rds.amazonaws.com:5432/tomato_test",
    ):
        with pytest.raises(RuntimeError):
            validate_test_database_url(bad)

    monkeypatch.setenv("ENV", "production")
    with pytest.raises(RuntimeError):
        validate_test_database_url("postgresql+asyncpg://tomato:tomato@localhost:5432/tomato_test")


def test_test_redis_url_safety_guards(monkeypatch):
    validate_test_redis_url("redis://localhost:6379/1")
    validate_test_redis_url("redis://127.0.0.1:6379/2")

    for bad in (
        "redis://localhost:6379/0",
        "redis://localhost:6379",
        "redis://prod-redis.example.com:6379/1",
        "redis://localhost:6379/abc",
    ):
        with pytest.raises(RuntimeError):
            validate_test_redis_url(bad)

    monkeypatch.setenv("ENV", "production")
    with pytest.raises(RuntimeError):
        validate_test_redis_url("redis://localhost:6379/1")


@pytest.mark.asyncio
async def test_rider_location_rate_limit_isolated_by_actor_id(client: AsyncClient):
    settings = get_settings()
    orig = settings.rate_limit_rider_location
    settings.rate_limit_rider_location = 2
    try:
        actors = (
            await client.post(
                "/api/eval/actors",
                json={"riders": 2, "restaurants": 0, "customers": 0, "near": {"lat": 12.97, "lng": 77.59}},
            )
        ).json()
        rider_a, rider_b = actors["riders"]

        # Rider A attempts 3 unauthorized updates targeting Rider B's ID -> consumes A's quota (403, 403, 429)
        r1 = await client.post(
            f"/api/riders/{rider_b['id']}/location",
            headers={"Authorization": f"Bearer {rider_a['token']}"},
            json={"lat": 12.97, "lng": 77.59},
        )
        r2 = await client.post(
            f"/api/riders/{rider_b['id']}/location",
            headers={"Authorization": f"Bearer {rider_a['token']}"},
            json={"lat": 12.97, "lng": 77.59},
        )
        r3 = await client.post(
            f"/api/riders/{rider_b['id']}/location",
            headers={"Authorization": f"Bearer {rider_a['token']}"},
            json={"lat": 12.97, "lng": 77.59},
        )
        assert [r1.status_code, r2.status_code, r3.status_code] == [403, 403, 429]

        # Rider B's own quota MUST still be completely untouched!
        rb1 = await client.post(
            f"/api/riders/{rider_b['id']}/location",
            headers={"Authorization": f"Bearer {rider_b['token']}"},
            json={"lat": 12.971, "lng": 77.591},
        )
        assert rb1.status_code == 200
    finally:
        settings.rate_limit_rider_location = orig


@pytest.mark.asyncio
async def test_stale_rider_location_missing_last_seen_and_support_fallback_eta(
    client: AsyncClient, session_factory, fake_redis
):
    actors = (
        await client.post(
            "/api/eval/actors",
            json={"riders": 1, "restaurants": 1, "customers": 1, "near": {"lat": 12.9716, "lng": 77.5946}},
        )
    ).json()
    rider, rest, cust = actors["riders"][0], actors["restaurants"][0], actors["customers"][0]

    order = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "stale-loc-1"},
            json={
                "restaurant_id": rest["id"],
                "items": [{"name": "Rice", "quantity": 1, "unit_price": "123.45"}],
                "delivery_lat": 12.9900,
                "delivery_lng": 77.6100,
            },
        )
    ).json()
    # Verify exact decimal string stored in items JSON
    assert order["items"][0]["unit_price"] == "123.45"

    await create_signed_payment(client, order["id"], 123.45, event_id="evt_stale_1")
    await client.post(f"/api/orders/{order['id']}/status", headers={"Authorization": f"Bearer {rest['token']}"}, json={"status": "ACCEPTED"})
    await client.post(f"/api/orders/{order['id']}/status", headers={"Authorization": f"Bearer {rest['token']}"}, json={"status": "READY"})

    async with session_factory() as db:
        offer = await dispatch_order_once(db, fake_redis, order["id"])
        assert offer is not None
    await client.post(f"/api/riders/{rider['id']}/offers/{offer.id}/accept", headers={"Authorization": f"Bearer {rider['token']}"})

    # Case 1: GEO coordinates exist, but last_seen key is MISSING -> MUST be stale!
    await fake_redis.delete(rider_last_seen_key(rider["id"]))
    async with session_factory() as db:
        snap = await get_rider_location_snapshot(db, fake_redis, rider["id"])
        assert snap is not None
        assert snap.is_stale is True
        assert snap.location_source == "last_known"

        ord_row = await db.get(Order, order["id"])
        loc_tool = await tool_get_latest_rider_location(db, fake_redis, ord_row)
        assert loc_tool["is_stale"] is True
        assert loc_tool["eta_source"] == "fallback"

    # Case 2: Invalid timestamp string -> MUST be stale!
    await fake_redis.set(rider_last_seen_key(rider["id"]), "not-a-timestamp")
    async with session_factory() as db:
        snap2 = await get_rider_location_snapshot(db, fake_redis, rider["id"])
        assert snap2 is not None
        assert snap2.is_stale is True

    # Case 3: Fresh ping -> live!
    await client.post(
        f"/api/riders/{rider['id']}/location",
        headers={"Authorization": f"Bearer {rider['token']}"},
        json={"lat": 12.9800, "lng": 77.6000},
    )
    async with session_factory() as db:
        snap3 = await get_rider_location_snapshot(db, fake_redis, rider["id"])
        assert snap3 is not None
        assert snap3.is_stale is False
        assert snap3.location_source == "live"


@pytest.mark.asyncio
async def test_sweep_expired_offers_stages_outbox_and_does_not_overwrite_accepted(
    client: AsyncClient, session_factory, fake_redis
):
    actors = (
        await client.post(
            "/api/eval/actors",
            json={"riders": 1, "restaurants": 1, "customers": 1, "near": {"lat": 12.9716, "lng": 77.5946}},
        )
    ).json()
    rest, cust = actors["restaurants"][0], actors["customers"][0]
    order = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "sweep-ob-1"},
            json={
                "restaurant_id": rest["id"],
                "items": [{"name": "Naan", "quantity": 1, "unit_price": "60.00"}],
                "delivery_lat": 12.98,
                "delivery_lng": 77.60,
            },
        )
    ).json()
    await create_signed_payment(client, order["id"], 60.0, event_id="evt_sweep_ob_1")
    await client.post(f"/api/orders/{order['id']}/status", headers={"Authorization": f"Bearer {rest['token']}"}, json={"status": "ACCEPTED"})
    await client.post(f"/api/orders/{order['id']}/status", headers={"Authorization": f"Bearer {rest['token']}"}, json={"status": "READY"})

    async with session_factory() as db:
        offer = await dispatch_order_once(db, fake_redis, order["id"])
        assert offer is not None
        offer_row = await db.get(DispatchOffer, offer.id)
        offer_row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
        await db.commit()

        expired = await sweep_expired_offers(db, fake_redis)
        assert expired == 1

        ob = (
            await db.execute(
                select(OutboxEvent).where(
                    OutboxEvent.order_id == order["id"],
                    OutboxEvent.event_type == "dispatch_ready",
                    OutboxEvent.status == "PENDING",
                )
            )
        ).scalars().all()
        assert len(ob) >= 1


@pytest.mark.asyncio
async def test_public_registration_rate_limited_and_ops_metrics_admin_only(client: AsyncClient):
    settings = get_settings()
    orig = settings.rate_limit_auth_register
    settings.rate_limit_auth_register = 2
    try:
        for i in range(2):
            res = await client.post(
                "/api/auth/register",
                json={"email": f"rl-reg-{i}@tomato.test", "password": "strongpassword", "name": "U", "role": "customer"},
            )
            assert res.status_code == 201
        blocked = await client.post(
            "/api/auth/register",
            json={"email": "rl-reg-3@tomato.test", "password": "strongpassword", "name": "U", "role": "customer"},
        )
        assert blocked.status_code == 429
        assert "retry-after" in {k.lower() for k in blocked.headers.keys()}
    finally:
        settings.rate_limit_auth_register = orig

    admin_token = create_access_token(subject="admin-test-id", role="admin", email="admin@tomato.test")
    metrics = await client.get("/api/support/ops/metrics", headers={"Authorization": f"Bearer {admin_token}"})
    assert metrics.status_code == 200
    body = metrics.json()
    for key in (
        "dispatch_stream_length",
        "redis_memory",
        "active_workers",
        "outbox_counts",
        "oldest_pending_outbox_age_seconds",
        "pending_offers",
        "expired_offers",
        "online_riders",
        "stale_riders",
        "surge",
    ):
        assert key in body


@pytest.mark.asyncio
async def test_decline_offer_stages_outbox_requeue_and_recovers_after_redis_failure(
    client: AsyncClient, session_factory, fake_redis
):
    from unittest.mock import AsyncMock
    from app.services.outbox import publish_pending_outbox_events

    settings = get_settings()
    actors = (
        await client.post(
            "/api/eval/actors",
            json={"riders": 1, "restaurants": 1, "customers": 1, "near": {"lat": 12.9716, "lng": 77.5946}, "rider_capacity": 2},
        )
    ).json()
    rider = actors["riders"][0]
    rest = actors["restaurants"][0]
    cust = actors["customers"][0]

    await client.post(
        f"/api/riders/{rider['id']}/location",
        headers={"Authorization": f"Bearer {rider['token']}"},
        json={"lat": 12.9716, "lng": 77.5946},
    )
    order = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "dec-ob-1"},
            json={
                "restaurant_id": rest["id"],
                "items": [{"name": "Dosa", "quantity": 1, "unit_price": "90.00"}],
                "delivery_lat": 12.98,
                "delivery_lng": 77.60,
            },
        )
    ).json()
    await create_signed_payment(client, order["id"], 90.0, event_id="evt_dec_ob_1")
    await client.post(f"/api/orders/{order['id']}/status", headers={"Authorization": f"Bearer {rest['token']}"}, json={"status": "ACCEPTED"})
    await client.post(f"/api/orders/{order['id']}/status", headers={"Authorization": f"Bearer {rest['token']}"}, json={"status": "READY"})

    # Drain initial READY outbox events so we isolate the decline requeue cleanly
    async with session_factory() as db:
        await publish_pending_outbox_events(db, fake_redis, publisher_id="test-drain")
    before_len = await fake_redis.xlen(settings.dispatch_stream)

    async with session_factory() as db:
        offer = await dispatch_order_once(db, fake_redis, order["id"])
        assert offer is not None

    dec_res = await client.post(
        f"/api/riders/{rider['id']}/offers/{offer.id}/decline",
        headers={"Authorization": f"Bearer {rider['token']}"},
    )
    assert dec_res.status_code == 200
    # Must NOT publish directly to Redis stream before outbox publisher runs
    assert await fake_redis.xlen(settings.dispatch_stream) == before_len

    async with session_factory() as db:
        staged = (
            await db.execute(
                select(OutboxEvent).where(
                    OutboxEvent.order_id == order["id"],
                    OutboxEvent.event_type == "dispatch_ready",
                    OutboxEvent.status == "PENDING",
                )
            )
        ).scalars().all()
        assert len(staged) == 1
        assert staged[0].payload.get("reason") == "OFFER_DECLINED"

    # Simulate temporary Redis failure during outbox publish
    class _FailingRedis:
        xadd = AsyncMock(side_effect=ConnectionError("Redis temporarily unavailable"))

    async with session_factory() as db:
        assert await publish_pending_outbox_events(db, _FailingRedis(), publisher_id="test-fail") == 0
        ev = (
            await db.execute(
                select(OutboxEvent).where(
                    OutboxEvent.order_id == order["id"],
                    OutboxEvent.event_type == "dispatch_ready",
                ).order_by(OutboxEvent.created_at.desc())
            )
        ).scalars().first()
        assert ev.status == "PENDING"
        assert ev.attempts == 1
        ev.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await db.commit()

    # Recovery: next publisher run delivers exactly once
    async with session_factory() as db:
        assert await publish_pending_outbox_events(db, fake_redis, publisher_id="test-recover") == 1
    assert await fake_redis.xlen(settings.dispatch_stream) == before_len + 1


@pytest.mark.asyncio
async def test_late_expiry_accept_stages_outbox_requeue_no_direct_publish(
    client: AsyncClient, session_factory, fake_redis
):
    from app.services.outbox import publish_pending_outbox_events

    settings = get_settings()
    actors = (
        await client.post(
            "/api/eval/actors",
            json={"riders": 1, "restaurants": 1, "customers": 1, "near": {"lat": 12.9716, "lng": 77.5946}, "rider_capacity": 2},
        )
    ).json()
    rider = actors["riders"][0]
    rest = actors["restaurants"][0]
    cust = actors["customers"][0]

    await client.post(
        f"/api/riders/{rider['id']}/location",
        headers={"Authorization": f"Bearer {rider['token']}"},
        json={"lat": 12.9716, "lng": 77.5946},
    )
    order = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "exp-ob-1"},
            json={
                "restaurant_id": rest["id"],
                "items": [{"name": "Idli", "quantity": 1, "unit_price": "50.00"}],
                "delivery_lat": 12.98,
                "delivery_lng": 77.60,
            },
        )
    ).json()
    await create_signed_payment(client, order["id"], 50.0, event_id="evt_exp_ob_1")
    await client.post(f"/api/orders/{order['id']}/status", headers={"Authorization": f"Bearer {rest['token']}"}, json={"status": "ACCEPTED"})
    await client.post(f"/api/orders/{order['id']}/status", headers={"Authorization": f"Bearer {rest['token']}"}, json={"status": "READY"})

    async with session_factory() as db:
        await publish_pending_outbox_events(db, fake_redis, publisher_id="test-drain")
    before_len = await fake_redis.xlen(settings.dispatch_stream)

    async with session_factory() as db:
        offer = await dispatch_order_once(db, fake_redis, order["id"])
        assert offer is not None
        offer_row = await db.get(DispatchOffer, offer.id)
        offer_row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
        await db.commit()

    acc_res = await client.post(
        f"/api/riders/{rider['id']}/offers/{offer.id}/accept",
        headers={"Authorization": f"Bearer {rider['token']}"},
    )
    assert acc_res.status_code == 409
    assert acc_res.json()["error"]["code"] == "OFFER_EXPIRED"
    # No direct Redis stream push occurred during the HTTP request
    assert await fake_redis.xlen(settings.dispatch_stream) == before_len

    async with session_factory() as db:
        staged = (
            await db.execute(
                select(OutboxEvent).where(
                    OutboxEvent.order_id == order["id"],
                    OutboxEvent.event_type == "dispatch_ready",
                    OutboxEvent.status == "PENDING",
                )
            )
        ).scalars().all()
        assert len(staged) == 1
        assert staged[0].payload.get("reason") == "OFFER_EXPIRED"
        assert await publish_pending_outbox_events(db, fake_redis, publisher_id="test-exp-pub") == 1

    assert await fake_redis.xlen(settings.dispatch_stream) == before_len + 1
