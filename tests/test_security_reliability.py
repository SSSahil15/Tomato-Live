import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import time

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from app.config import Settings, get_settings, validate_production_security
from app.models import DispatchOffer, Order, OutboxEvent, User
from app.services.dispatch import dispatch_order_once
from app.services.outbox import enqueue_outbox_event, publish_pending_outbox_events
from app.services.support import list_delayed_orders_for_ops, tool_classify_delay_reason
from app.services.surge import get_surge_snapshot
from tests.conftest import create_signed_payment, sign_webhook


# --- Phase 1: Auth, Webhook & Eval Security ---


@pytest.mark.asyncio
async def test_public_admin_registration_rejected_and_other_roles_succeed(client: AsyncClient, session_factory):
    # Admin registration MUST fail (422) and not create a DB user
    bad = await client.post(
        "/api/auth/register",
        json={"email": "hacker@tomato.test", "password": "strongpassword", "name": "Hacker", "role": "admin"},
    )
    assert bad.status_code == 422

    async with session_factory() as db:
        found = (await db.execute(select(User).where(User.email == "hacker@tomato.test"))).scalar_one_or_none()
        assert found is None

    # Customer, restaurant, and rider succeed
    for role in ("customer", "restaurant", "rider"):
        ok = await client.post(
            "/api/auth/register",
            json={"email": f"{role}@tomato.test", "password": "strongpassword", "name": role.title(), "role": role},
        )
        assert ok.status_code == 201
        assert ok.json()["role"] == role


def test_production_security_validation_eval_jwt_and_webhook():
    strong_jwt = "j" * 40
    strong_wh = "whsec_live_" + "w" * 32
    strong_db = "postgresql+asyncpg://produser:S3cureDbPass!2026@db:5432/tomato_prod"
    strong_redis = "S3cureRedisPass!2026"

    # EVAL_MODE=true forbidden in production (even for worker!)
    with pytest.raises(ValueError, match="EVAL_MODE"):
        validate_production_security(
            Settings(
                env="production",
                eval_mode=True,
                jwt_secret=strong_jwt,
                payment_webhook_secret=strong_wh,
                database_url=strong_db,
                redis_password=strong_redis,
            )
        )
    with pytest.raises(ValueError, match="EVAL_MODE"):
        validate_production_security(
            Settings(env="production", eval_mode=True, database_url=strong_db, redis_password=strong_redis),
            require_jwt=False,
            require_webhook=False,
        )

    # Worker in production does NOT require JWT or webhook secrets
    validate_production_security(
        Settings(
            env="production",
            eval_mode=False,
            jwt_secret="",
            payment_webhook_secret="",
            database_url=strong_db,
            redis_password=strong_redis,
        ),
        require_jwt=False,
        require_webhook=False,
    )

    # API rejects missing/eval/placeholder/short webhook secrets in production
    for bad_wh in ("", "whsec_aiopen_r2_test", "whsec_test", "short", "change-me-" + "x" * 25):
        with pytest.raises(ValueError, match="PAYMENT_WEBHOOK_SECRET"):
            validate_production_security(
                Settings(
                    env="production",
                    eval_mode=False,
                    jwt_secret=strong_jwt,
                    payment_webhook_secret=bad_wh,
                    database_url=strong_db,
                    redis_password=strong_redis,
                )
            )

    # Valid production config passes
    validate_production_security(
        Settings(
            env="production",
            eval_mode=False,
            jwt_secret=strong_jwt,
            payment_webhook_secret=strong_wh,
            database_url=strong_db,
            redis_password=strong_redis,
        )
    )


# --- Phase 2: Payment Decimal & Amount Validation ---


@pytest.mark.asyncio
async def test_payment_webhook_requires_exact_positive_decimal_amount(client: AsyncClient):
    actors = (
        await client.post(
            "/api/eval/actors",
            json={"riders": 0, "restaurants": 1, "customers": 1, "near": {"lat": 12.97, "lng": 77.59}},
        )
    ).json()
    rest, cust = actors["restaurants"][0], actors["customers"][0]
    order = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "pay-dec-1"},
            json={
                "restaurant_id": rest["id"],
                "items": [{"name": "Thali", "quantity": 1, "unit_price": "199.95"}],
                "delivery_lat": 12.98,
                "delivery_lng": 77.60,
            },
        )
    ).json()

    async def post_wh(body_dict: dict):
        raw = json.dumps(body_dict, separators=(",", ":")).encode()
        return await client.post(
            "/api/payments/webhook",
            content=raw,
            headers={"Content-Type": "application/json", "X-Signature": sign_webhook(raw)},
        )

    # Missing amount rejected
    r_missing = await post_wh({"id": "evt_miss", "type": "payment.succeeded", "data": {"order_id": order["id"]}})
    assert r_missing.status_code == 400
    assert r_missing.json()["error"]["code"] == "MISSING_AMOUNT"

    # Negative amount rejected
    r_neg = await post_wh({"id": "evt_neg", "type": "payment.succeeded", "data": {"order_id": order["id"], "amount": -10}})
    assert r_neg.status_code == 400
    assert r_neg.json()["error"]["code"] == "INVALID_AMOUNT"

    # Zero amount rejected
    r_zero = await post_wh({"id": "evt_zero", "type": "payment.succeeded", "data": {"order_id": order["id"], "amount": 0}})
    assert r_zero.status_code == 400
    assert r_zero.json()["error"]["code"] == "INVALID_AMOUNT"

    # Wrong amount rejected
    r_bad = await post_wh({"id": "evt_bad", "type": "payment.succeeded", "data": {"order_id": order["id"], "amount": "199.94"}})
    assert r_bad.status_code == 400
    assert r_bad.json()["error"]["code"] == "AMOUNT_MISMATCH"

    # Concurrent exact duplicate webhooks: processed once, zero double-processing
    raw_ok = json.dumps(
        {"id": "evt_ok_dup", "type": "payment.succeeded", "data": {"order_id": order["id"], "amount": "199.95"}},
        separators=(",", ":"),
    ).encode()
    sig_ok = sign_webhook(raw_ok)
    c1, c2 = await asyncio.gather(
        client.post("/api/payments/webhook", content=raw_ok, headers={"Content-Type": "application/json", "X-Signature": sig_ok}),
        client.post("/api/payments/webhook", content=raw_ok, headers={"Content-Type": "application/json", "X-Signature": sig_ok}),
    )
    assert sorted([c1.status_code, c2.status_code]) == [200, 200]
    dups = sorted([c1.json()["duplicate"], c2.json()["duplicate"]])
    assert dups == [False, True]


# --- Phase 3: Idempotency Fingerprint & Batch Cancellation ---


@pytest.mark.asyncio
async def test_idempotency_key_conflict_returns_409_on_different_payload(client: AsyncClient):
    actors = (
        await client.post(
            "/api/eval/actors",
            json={"riders": 0, "restaurants": 1, "customers": 1, "near": {"lat": 12.97, "lng": 77.59}},
        )
    ).json()
    rest, cust = actors["restaurants"][0], actors["customers"][0]

    body1 = {
        "restaurant_id": rest["id"],
        "items": [{"name": "Dosa", "quantity": 1, "unit_price": "100.00"}],
        "delivery_lat": 12.98,
        "delivery_lng": 77.60,
    }
    body2 = {
        "restaurant_id": rest["id"],
        "items": [{"name": "Biryani", "quantity": 2, "unit_price": "250.00"}],
        "delivery_lat": 12.98,
        "delivery_lng": 77.60,
    }

    r1 = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "fp-key-1"},
        json=body1,
    )
    assert r1.status_code == 201
    # Same key + same payload -> 200 same order
    r1_repeat = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "fp-key-1"},
        json=body1,
    )
    assert r1_repeat.status_code == 200
    assert r1_repeat.json()["id"] == r1.json()["id"]
    assert "idempotency_fingerprint" not in r1.json()

    # Same key + different payload -> 409 IDEMPOTENCY_KEY_REUSED
    r_conflict = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "fp-key-1"},
        json=body2,
    )
    assert r_conflict.status_code == 409
    assert r_conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"


@pytest.mark.asyncio
async def test_batch_cancellation_supersedes_sibling_offer_and_requeues_survivor(
    client: AsyncClient, session_factory, fake_redis
):
    actors = (
        await client.post(
            "/api/eval/actors",
            json={"riders": 1, "restaurants": 1, "customers": 1, "near": {"lat": 12.9716, "lng": 77.5946}, "rider_capacity": 2},
        )
    ).json()
    rider, rest, cust = actors["riders"][0], actors["restaurants"][0], actors["customers"][0]

    async def ready_ord(key: str, dlat: float):
        o = (
            await client.post(
                "/api/orders",
                headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": key},
                json={
                    "restaurant_id": rest["id"],
                    "items": [{"name": "Item", "quantity": 1, "unit_price": "150.00"}],
                    "delivery_lat": dlat,
                    "delivery_lng": 77.5950,
                },
            )
        ).json()
        await create_signed_payment(client, o["id"], 150.0, event_id=f"evt_{key}")
        await client.post(f"/api/orders/{o['id']}/status", headers={"Authorization": f"Bearer {rest['token']}"}, json={"status": "ACCEPTED"})
        await client.post(f"/api/orders/{o['id']}/status", headers={"Authorization": f"Bearer {rest['token']}"}, json={"status": "READY"})
        return o

    ord1 = await ready_ord("bcanc-1", 12.9810)
    ord2 = await ready_ord("bcanc-2", 12.9830)

    async with session_factory() as db:
        offer = await dispatch_order_once(db, fake_redis, ord1["id"])
        assert offer is not None and offer.batch_id is not None
        assert offer.batch_route_stops is not None and len(offer.batch_route_stops) == 4

    # Cancel ord1 -> BOTH pending offers in batch must be SUPERSEDED, ord2 still READY
    res = await client.post(
        f"/api/orders/{ord1['id']}/status",
        headers={"Authorization": f"Bearer {rest['token']}"},
        json={"status": "CANCELLED"},
    )
    assert res.status_code == 200

    async with session_factory() as db:
        pending_cnt = (
            await db.execute(
                select(func.count(DispatchOffer.id)).where(
                    DispatchOffer.batch_id == offer.batch_id,
                    DispatchOffer.status == "PENDING",
                )
            )
        ).scalar_one()
        assert pending_cnt == 0
        surviving = await db.get(Order, ord2["id"])
        assert surviving.status == "READY"
        assert surviving.assigned_rider_id is None


# --- Phase 4: Transactional Outbox ---


@pytest.mark.asyncio
async def test_transactional_outbox_publish_and_retry_recovery(session_factory, fake_redis):
    async with session_factory() as db:
        ev = enqueue_outbox_event(
            db,
            event_type="dispatch_ready",
            target_kind="stream",
            target_name="dispatch:orders:outbox_test",
            order_id="ord-outbox-1",
            payload={"order_id": "ord-outbox-1", "reason": "READY"},
        )
        await db.commit()
        ev_id = ev.id

    class FailingRedis:
        async def xadd(self, *_args, **_kwargs):
            raise ConnectionError("redis down")

    # Publish fails -> stays PENDING with next_retry_at set
    async with session_factory() as db:
        published = await publish_pending_outbox_events(db, FailingRedis(), publisher_id="pub-1")
        assert published == 0
        row = await db.get(OutboxEvent, ev_id)
        assert row.status == "PENDING"
        assert row.attempts == 1
        assert row.next_retry_at is not None

        # Simulate cooldown elapsed
        row.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await db.commit()

    # Redis recovers -> publishes to stream and marks PUBLISHED
    async with session_factory() as db:
        published_ok = await publish_pending_outbox_events(db, fake_redis, publisher_id="pub-2")
        assert published_ok == 1
        row = await db.get(OutboxEvent, ev_id)
        assert row.status == "PUBLISHED"
        assert row.published_at is not None

    assert await fake_redis.xlen("dispatch:orders:outbox_test") == 1


# --- Phase 5: Out-of-order Rider Location & Request ID ---


@pytest.mark.asyncio
async def test_out_of_order_location_pings_ignored(client: AsyncClient):
    actors = (
        await client.post(
            "/api/eval/actors",
            json={"riders": 1, "restaurants": 0, "customers": 0, "near": {"lat": 12.97, "lng": 77.59}},
        )
    ).json()
    rider = actors["riders"][0]
    now = datetime.now(timezone.utc)

    # Send newer ping (version 5)
    r_new = await client.post(
        f"/api/riders/{rider['id']}/location",
        headers={"Authorization": f"Bearer {rider['token']}"},
        json={"lat": 12.9800, "lng": 77.6000, "recorded_at": now.isoformat(), "version": 5},
    )
    assert r_new.status_code == 200
    assert r_new.json()["ignored_out_of_order"] is False

    # Send older ping (version 4) -> ignored, coords preserved
    r_old = await client.post(
        f"/api/riders/{rider['id']}/location",
        headers={"Authorization": f"Bearer {rider['token']}"},
        json={
            "lat": 12.9000,
            "lng": 77.5000,
            "recorded_at": (now - timedelta(seconds=10)).isoformat(),
            "version": 4,
        },
    )
    assert r_old.status_code == 200
    assert r_old.json()["ignored_out_of_order"] is True
    assert r_old.json()["lat"] == 12.9800


@pytest.mark.asyncio
async def test_request_id_header_echoed_and_support_payment_grace(client: AsyncClient, session_factory, fake_redis):
    res = await client.get("/health", headers={"X-Request-ID": "req-custom-123"})
    assert res.status_code == 200
    assert res.headers.get("x-request-id") == "req-custom-123"

    # Newly placed PAYMENT_PENDING order within grace period is NOT flagged as delayed
    actors = (
        await client.post(
            "/api/eval/actors",
            json={"riders": 0, "restaurants": 1, "customers": 1, "near": {"lat": 12.97, "lng": 77.59}},
        )
    ).json()
    rest, cust = actors["restaurants"][0], actors["customers"][0]
    order = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "sup-grace-1"},
            json={
                "restaurant_id": rest["id"],
                "items": [{"name": "Tea", "quantity": 1, "unit_price": "50.00"}],
                "delivery_lat": 12.98,
                "delivery_lng": 77.60,
            },
        )
    ).json()

    async with session_factory() as db:
        ord_row = await db.get(Order, order["id"])
        delay = tool_classify_delay_reason(ord_row, {"status_counts": {}}, {})
        assert delay.is_delayed is False
        assert delay.primary_reason == "ON_TRACK"

        # PAYMENT_FAILED IS immediately flagged as delayed
        ord_row.payment_status = "FAILED"
        delay_fail = tool_classify_delay_reason(ord_row, {"status_counts": {}}, {})
        assert delay_fail.is_delayed is True
        assert delay_fail.primary_reason == "PAYMENT_FAILED"
        await db.commit()

        ops_list = await list_delayed_orders_for_ops(db, fake_redis, limit=10)
        assert any(item["order_id"] == order["id"] for item in ops_list)


@pytest.mark.asyncio
async def test_surge_excludes_simulation_orders(client: AsyncClient, session_factory, fake_redis):
    settings = get_settings()
    orig_min = settings.surge_min_ready_orders
    settings.surge_min_ready_orders = 2
    try:
        actors = (
            await client.post(
                "/api/eval/actors",
                json={"riders": 1, "restaurants": 1, "customers": 1, "near": {"lat": 12.97, "lng": 77.59}, "rider_capacity": 5},
            )
        ).json()
        rest, cust = actors["restaurants"][0], actors["customers"][0]
        # Create 3 simulation orders -> MUST NOT trigger production surge!
        for i in range(3):
            o = (
                await client.post(
                    "/api/orders",
                    headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": f"sim-surge-{i}"},
                    json={
                        "restaurant_id": rest["id"],
                        "items": [{"name": "Sim", "quantity": 1, "unit_price": "100.00"}],
                        "delivery_lat": 12.98,
                        "delivery_lng": 77.60,
                        "simulation_run_id": "sim-noise-run",
                    },
                )
            ).json()
            await create_signed_payment(client, o["id"], 100.0, event_id=f"evt_ss_{i}")
            await client.post(f"/api/orders/{o['id']}/status", headers={"Authorization": f"Bearer {rest['token']}"}, json={"status": "ACCEPTED"})
            await client.post(f"/api/orders/{o['id']}/status", headers={"Authorization": f"Bearer {rest['token']}"}, json={"status": "READY"})

        async with session_factory() as db:
            snap = await get_surge_snapshot(db, fake_redis, use_cache=False)
            assert snap.ready_unassigned_orders == 0
            assert snap.surge_active is False
    finally:
        settings.surge_min_ready_orders = orig_min


@pytest.mark.asyncio
async def test_no_duplicate_immediate_publish_when_outbox_handles_ready(
    client: AsyncClient, session_factory, fake_redis
):
    settings = get_settings()
    await fake_redis.delete(settings.dispatch_stream)

    actors = (
        await client.post(
            "/api/eval/actors",
            json={"riders": 0, "restaurants": 1, "customers": 1, "near": {"lat": 12.97, "lng": 77.59}},
        )
    ).json()
    rest, cust = actors["restaurants"][0], actors["customers"][0]
    order = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "no-dup-pub-1"},
            json={
                "restaurant_id": rest["id"],
                "items": [{"name": "Pulao", "quantity": 1, "unit_price": "180.00"}],
                "delivery_lat": 12.98,
                "delivery_lng": 77.60,
            },
        )
    ).json()
    await create_signed_payment(client, order["id"], 180.0, event_id="evt_nodup_1")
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

    # Stream MUST still be empty until the outbox publisher runs (no redundant immediate push)
    assert await fake_redis.xlen(settings.dispatch_stream) == 0

    async with session_factory() as db:
        pending_stream = (
            await db.execute(
                select(func.count(OutboxEvent.id)).where(
                    OutboxEvent.order_id == order["id"],
                    OutboxEvent.target_kind == "stream",
                    OutboxEvent.status == "PENDING",
                )
            )
        ).scalar_one()
        assert pending_stream == 1

        published = await publish_pending_outbox_events(db, fake_redis, publisher_id="pub-nodup")
        assert published >= 1

    # Exactly ONE dispatch stream entry published
    assert await fake_redis.xlen(settings.dispatch_stream) == 1


@pytest.mark.asyncio
async def test_outbox_commits_per_event_on_mid_batch_failure(session_factory, fake_redis):
    stream = "dispatch:orders:per_event_commit"
    await fake_redis.delete(stream)

    async with session_factory() as db:
        e1 = enqueue_outbox_event(
            db,
            event_type="dispatch_ready",
            target_kind="stream",
            target_name=stream,
            order_id="ord-pe-1",
            payload={"order_id": "ord-pe-1", "reason": "READY"},
        )
        e2 = enqueue_outbox_event(
            db,
            event_type="dispatch_ready",
            target_kind="stream",
            target_name=stream,
            order_id="ord-pe-2",
            payload={"order_id": "ord-pe-2", "reason": "READY"},
        )
        await db.commit()
        e1_id, e2_id = e1.id, e2.id

    class FailSecondRedis:
        def __init__(self, real):
            self.real = real
            self.calls = 0

        async def xadd(self, *args, **kwargs):
            self.calls += 1
            if self.calls == 2:
                raise ConnectionError("redis died mid-batch")
            return await self.real.xadd(*args, **kwargs)

    async with session_factory() as db:
        published = await publish_pending_outbox_events(db, FailSecondRedis(fake_redis), publisher_id="pub-crash")
        assert published == 1

    # e1 MUST already be committed as PUBLISHED; e2 MUST stay PENDING for retry
    async with session_factory() as db:
        r1 = await db.get(OutboxEvent, e1_id)
        r2 = await db.get(OutboxEvent, e2_id)
        assert r1.status == "PUBLISHED"
        assert r2.status == "PENDING"
        assert r2.attempts == 1
        r2.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await db.commit()

    # Recovery run publishes ONLY e2 (no duplicate publish of e1)
    async with session_factory() as db:
        published2 = await publish_pending_outbox_events(db, fake_redis, publisher_id="pub-recover")
        assert published2 == 1

    assert await fake_redis.xlen(stream) == 2


@pytest.mark.asyncio
async def test_concurrent_cancel_of_both_orders_in_batch_no_deadlock(
    client: AsyncClient, session_factory, fake_redis
):
    actors = (
        await client.post(
            "/api/eval/actors",
            json={"riders": 1, "restaurants": 1, "customers": 1, "near": {"lat": 12.9716, "lng": 77.5946}, "rider_capacity": 2},
        )
    ).json()
    rest, cust = actors["restaurants"][0], actors["customers"][0]

    async def ready_ord(key: str, dlat: float):
        o = (
            await client.post(
                "/api/orders",
                headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": key},
                json={
                    "restaurant_id": rest["id"],
                    "items": [{"name": "Item", "quantity": 1, "unit_price": "120.00"}],
                    "delivery_lat": dlat,
                    "delivery_lng": 77.5950,
                },
            )
        ).json()
        await create_signed_payment(client, o["id"], 120.0, event_id=f"evt_{key}")
        await client.post(f"/api/orders/{o['id']}/status", headers={"Authorization": f"Bearer {rest['token']}"}, json={"status": "ACCEPTED"})
        await client.post(f"/api/orders/{o['id']}/status", headers={"Authorization": f"Bearer {rest['token']}"}, json={"status": "READY"})
        return o

    ord1 = await ready_ord("ccanc-1", 12.9810)
    ord2 = await ready_ord("ccanc-2", 12.9830)

    async with session_factory() as db:
        offer = await dispatch_order_once(db, fake_redis, ord1["id"])
        assert offer is not None and offer.batch_id is not None

    r1, r2 = await asyncio.gather(
        client.post(
            f"/api/orders/{ord1['id']}/status",
            headers={"Authorization": f"Bearer {rest['token']}"},
            json={"status": "CANCELLED"},
        ),
        client.post(
            f"/api/orders/{ord2['id']}/status",
            headers={"Authorization": f"Bearer {rest['token']}"},
            json={"status": "CANCELLED"},
        ),
    )

    assert sorted([r1.status_code, r2.status_code]) == [200, 200]

    async with session_factory() as db:
        o1 = await db.get(Order, ord1["id"])
        o2 = await db.get(Order, ord2["id"])
        assert o1.status == "CANCELLED"
        assert o2.status == "CANCELLED"
        pending_offers = (
            await db.execute(
                select(func.count(DispatchOffer.id)).where(
                    DispatchOffer.batch_id == offer.batch_id,
                    DispatchOffer.status == "PENDING",
                )
            )
        ).scalar_one()
        assert pending_offers == 0
